"""Flashcards page API (T8): build a lecture's deck, review it, see what's due.

Only verified card_item output is ever served or graded, the same rule as
every other view. A deck shows the first `max_cards` verified cards (the
agent over-asks so verifier drops still leave a full deck when possible)
and reports how many were verified against how many were asked for.
Review state lives in flashcard_reviews, keyed by the card's text, so a
card keeps its Leitner schedule across regenerated decks.
"""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.orchestrator import request_run
from app.core.registry import get_registry
from app.database import get_db
from app.flashcard_schedule import card_key, next_review
from app.models import (
    AgentRun,
    FlashcardReview,
    OutputItem,
    ResourceItem,
    ResourceItemTag,
)
from app.schemas.api import (
    AgentRunOut,
    FlashcardDeckOut,
    FlashcardOut,
    FlashcardRequest,
    FlashcardReviewCreate,
)

FLASHCARD_AGENT_ID = "flashcard_agent"
DEFAULT_CARDS = 12

router = APIRouter(prefix="/api/flashcards", tags=["flashcards"])


def _now() -> datetime:
    return datetime.utcnow()


def _int_or_none(value) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _deck_run(db: Session, run_id: int) -> AgentRun:
    run = db.get(AgentRun, run_id)
    if run is None or run.agent_id != FLASHCARD_AGENT_ID:
        raise HTTPException(404, "flashcard deck not found")
    return run


def _output_run(db: Session, run: AgentRun) -> AgentRun | None:
    """The run that holds the cards (a cache hit points at another)."""
    if run.status != "succeeded":
        return None
    if run.from_cache and run.reused_run_id is not None:
        return db.get(AgentRun, run.reused_run_id)
    return run


def _card_out(
    payload: dict,
    review: FlashcardReview | None,
    output_item_id: int | None,
    now: datetime,
) -> FlashcardOut:
    return FlashcardOut(
        output_item_id=output_item_id,
        card_key=card_key(payload["front"], payload["back"]),
        front=payload["front"],
        back=payload["back"],
        topic=payload.get("topic"),
        lecture_number=_int_or_none(payload.get("lecture_number")),
        source_refs=payload.get("source_refs", []),
        box=review.box if review else None,
        review_count=review.review_count if review else 0,
        last_grade=review.last_grade if review else None,
        due_at=review.due_at if review else None,
        is_due=review is None or review.due_at <= now,
    )


def _reviews_by_key(db: Session, keys: list[str]) -> dict[str, FlashcardReview]:
    if not keys:
        return {}
    rows = db.scalars(
        select(FlashcardReview).where(FlashcardReview.card_key.in_(keys))
    ).all()
    return {r.card_key: r for r in rows}


@router.post("/runs", status_code=202)
def start_deck(body: FlashcardRequest, db: Session = Depends(get_db)) -> AgentRunOut:
    try:
        get_registry().get(FLASHCARD_AGENT_ID)
    except KeyError:
        raise HTTPException(404, "the flashcard agent is not installed") from None
    run = request_run(
        db,
        FLASHCARD_AGENT_ID,
        trigger="on_demand",
        request={"lecture_number": body.lecture_number, "max_cards": body.max_cards},
        force=body.force,
    )
    return AgentRunOut.model_validate(run)


@router.get("/runs/{run_id}")
def get_deck(run_id: int, db: Session = Depends(get_db)) -> FlashcardDeckOut:
    run = _deck_run(db, run_id)
    request = run.request_payload or {}
    max_cards = _int_or_none(request.get("max_cards")) or DEFAULT_CARDS
    output = _output_run(db, run)
    items = sorted(output.items, key=lambda i: i.position) if output else []
    verified = [i for i in items if i.verification_status == "verified"]
    shown = verified[:max_cards]

    keys = [card_key(i.payload["front"], i.payload["back"]) for i in shown]
    reviews = _reviews_by_key(db, keys)
    now = _now()
    return FlashcardDeckOut(
        run=AgentRunOut.model_validate(run),
        output_run_id=output.id if output is not None else None,
        lecture_number=_int_or_none(request.get("lecture_number")),
        requested_count=max_cards,
        verified_count=len(shown),
        dropped_count=sum(i.verification_status == "dropped" for i in items),
        cards=[
            _card_out(i.payload, reviews.get(k), i.id, now)
            for i, k in zip(shown, keys, strict=True)
        ],
    )


@router.post("/reviews")
def grade_card(
    body: FlashcardReviewCreate, db: Session = Depends(get_db)
) -> FlashcardOut:
    item = db.get(OutputItem, body.output_item_id)
    if item is None or item.run.agent_id != FLASHCARD_AGENT_ID:
        raise HTTPException(404, "flashcard not found")
    if item.verification_status != "verified":
        raise HTTPException(422, "only verified flashcards can be reviewed")

    payload = item.payload
    key = card_key(payload["front"], payload["back"])
    review = db.scalars(
        select(FlashcardReview).where(FlashcardReview.card_key == key)
    ).first()
    now = _now()
    if review is None:
        review = FlashcardReview(card_key=key, box=1, review_count=0, due_at=now)
        db.add(review)
    review.box, review.due_at = next_review(review.box, body.grade, now)
    review.review_count += 1
    review.last_grade = body.grade
    review.last_reviewed_at = now
    review.card_payload = payload
    review.output_item_id = item.id
    review.lecture_number = _int_or_none(payload.get("lecture_number"))
    db.commit()
    return _card_out(payload, review, item.id, now)


@router.get("/due")
def due_cards(
    lecture_number: int | None = None, db: Session = Depends(get_db)
) -> list[FlashcardOut]:
    now = _now()
    query = select(FlashcardReview).where(FlashcardReview.due_at <= now)
    if lecture_number is not None:
        query = query.where(FlashcardReview.lecture_number == lecture_number)
    rows = db.scalars(query.order_by(FlashcardReview.due_at, FlashcardReview.id)).all()
    out = []
    for review in rows:
        item = (
            db.get(OutputItem, review.output_item_id) if review.output_item_id else None
        )
        gradeable = item is not None and item.verification_status == "verified"
        out.append(
            _card_out(review.card_payload, review, item.id if gradeable else None, now)
        )
    return out


@router.get("/lectures")
def lectures(db: Session = Depends(get_db)) -> list[int]:
    """Lecture numbers on the material the agent reads, from current metadata."""
    try:
        manifest = get_registry().get(FLASHCARD_AGENT_ID).manifest
    except KeyError:
        return []
    tags = manifest.required_resource_tags
    items = db.scalars(
        select(ResourceItem)
        .join(ResourceItemTag, ResourceItemTag.resource_item_id == ResourceItem.id)
        .where(ResourceItemTag.tag.in_(tags))
        .distinct()
    ).all()
    numbers = {_int_or_none((i.meta or {}).get("lecture_number")) for i in items}
    return sorted(n for n in numbers if n is not None)
