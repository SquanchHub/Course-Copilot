"""Quiz page API (T6): start a quiz, answer it, review past attempts.

Questions are served WITHOUT their answers or citations; both come back
only after an attempt is submitted and scored here on the server. Only
verified output items are ever served or scored — the same rule as every
other view. Attempts persist to the shipped quiz_attempts tables, with the
topic of every question, so a later agent can build on the history.
"""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.orchestrator import request_run
from app.core.registry import get_registry
from app.database import get_db
from app.models import AgentRun, OutputItem, QuizAttempt, QuizAttemptQuestion
from app.schemas.api import (
    AgentRunOut,
    QuizAttemptCreate,
    QuizAttemptOut,
    QuizAttemptQuestionOut,
    QuizAttemptSummary,
    QuizQuestionOut,
    QuizRequest,
    QuizRunOut,
)

QUIZ_AGENT_ID = "quiz_agent"

router = APIRouter(prefix="/api/quiz", tags=["quiz"])


def _quiz_run(db: Session, run_id: int) -> AgentRun:
    run = db.get(AgentRun, run_id)
    if run is None or run.agent_id != QUIZ_AGENT_ID:
        raise HTTPException(404, "quiz run not found")
    return run


def _output_run(db: Session, run: AgentRun) -> AgentRun | None:
    """The run that holds the questions (a cache hit points at another)."""
    if run.status != "succeeded":
        return None
    if run.from_cache and run.reused_run_id is not None:
        return db.get(AgentRun, run.reused_run_id)
    return run


def _verified(run: AgentRun | None) -> list[OutputItem]:
    if run is None:
        return []
    return sorted(
        (i for i in run.items if i.verification_status == "verified"),
        key=lambda i: i.position,
    )


@router.post("/runs", status_code=202)
def start_quiz(body: QuizRequest, db: Session = Depends(get_db)) -> AgentRunOut:
    text = body.text.strip()
    if not text:
        raise HTTPException(422, "describe the quiz you want")
    try:
        get_registry().get(QUIZ_AGENT_ID)
    except KeyError:
        raise HTTPException(404, "the quiz agent is not installed") from None
    run = request_run(
        db, QUIZ_AGENT_ID, trigger="on_demand", request={"text": text}, force=body.force
    )
    return AgentRunOut.model_validate(run)


@router.get("/runs/{run_id}")
def get_quiz(run_id: int, db: Session = Depends(get_db)) -> QuizRunOut:
    run = _quiz_run(db, run_id)
    output = _output_run(db, run)
    items = _verified(output)
    first = output.items[0].payload if output is not None and output.items else {}
    return QuizRunOut(
        run=AgentRunOut.model_validate(run),
        output_run_id=output.id if output is not None else None,
        scope=first.get("scope"),
        requested_count=first.get("requested_count"),
        verified_count=len(items),
        questions=[
            QuizQuestionOut(
                output_item_id=i.id,
                question=i.payload["question"],
                choices=i.payload["choices"],
                topic=i.payload.get("topic", ""),
            )
            for i in items
        ],
    )


def _attempt_out(attempt: QuizAttempt) -> QuizAttemptOut:
    questions = sorted(attempt.questions, key=lambda q: q.id)
    return QuizAttemptOut(
        id=attempt.id,
        raw_request=attempt.raw_request,
        resolved_scope=attempt.resolved_scope,
        agent_run_id=attempt.agent_run_id,
        score=attempt.score,
        total=len(questions),
        created_at=attempt.created_at,
        completed_at=attempt.completed_at,
        questions=[
            QuizAttemptQuestionOut(
                id=q.id,
                question=q.question_payload["question"],
                choices=q.question_payload["choices"],
                correct_index=q.question_payload["correct_index"],
                student_answer_index=q.student_answer_index,
                is_correct=bool(q.is_correct),
                topic=q.topic,
                source_refs=q.question_payload.get("source_refs", []),
            )
            for q in questions
        ],
    )


@router.post("/attempts", status_code=201)
def submit_attempt(
    body: QuizAttemptCreate, db: Session = Depends(get_db)
) -> QuizAttemptOut:
    run = _quiz_run(db, body.run_id)
    output = _output_run(db, run)
    items = _verified(output)
    if output is None or not items:
        raise HTTPException(409, "this quiz has no verified questions to answer")

    by_id = {i.id: i for i in items}
    unknown = sorted(set(body.answers) - set(by_id))
    if unknown:
        raise HTTPException(422, f"answers name questions not in this quiz: {unknown}")
    for item_id, answer in body.answers.items():
        if answer is not None and not 0 <= answer < len(
            by_id[item_id].payload["choices"]
        ):
            raise HTTPException(422, f"answer for question {item_id} is out of range")

    first = output.items[0].payload
    attempt = QuizAttempt(
        raw_request=(run.request_payload or {}).get("text", ""),
        resolved_scope={
            "scope": first.get("scope"),
            "requested_count": first.get("requested_count"),
            "verified_count": len(items),
        },
        agent_run_id=output.id,
        completed_at=datetime.utcnow(),
    )
    db.add(attempt)
    db.flush()

    score = 0
    for item in items:
        payload = item.payload
        answer = body.answers.get(item.id)
        correct = answer is not None and answer == payload["correct_index"]
        score += correct
        db.add(
            QuizAttemptQuestion(
                quiz_attempt_id=attempt.id,
                question_payload={**payload, "output_item_id": item.id},
                topic=str(payload.get("topic", ""))[:255],
                student_answer_index=answer,
                is_correct=correct,
            )
        )
    attempt.score = score
    db.commit()
    db.refresh(attempt)
    return _attempt_out(attempt)


@router.get("/attempts")
def list_attempts(db: Session = Depends(get_db)) -> list[QuizAttemptSummary]:
    attempts = db.scalars(select(QuizAttempt).order_by(QuizAttempt.id.desc())).all()
    return [
        QuizAttemptSummary(
            id=a.id,
            raw_request=a.raw_request,
            score=a.score,
            total=len(a.questions),
            created_at=a.created_at,
        )
        for a in attempts
    ]


@router.get("/attempts/{attempt_id}")
def get_attempt(attempt_id: int, db: Session = Depends(get_db)) -> QuizAttemptOut:
    attempt = db.get(QuizAttempt, attempt_id)
    if attempt is None:
        raise HTTPException(404, "attempt not found")
    return _attempt_out(attempt)
