"""Flashcards API (T8): decks, honest counts, Leitner reviews, due cards."""

from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.database import get_db
from app.main import app
from app.models import AgentRun, FlashcardReview, OutputItem
from app.routers import flashcards
from tests.conftest import make_resource

NOW = datetime(2026, 11, 14, 12, 0, 0)


@pytest.fixture
def client(db, enqueued, registry, monkeypatch):
    monkeypatch.setattr(flashcards, "_now", lambda: NOW)
    app.dependency_overrides[get_db] = lambda: db
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def _payload(front, lecture=1, max_cards=2, topic=None):
    payload = {
        "front": front,
        "back": f"{front} back",
        "lecture_number": lecture,
        "max_cards": max_cards,
        "source_refs": [{"resource_item_id": 1, "excerpt": f"{front} evidence"}],
    }
    if topic:
        payload["topic"] = topic
    return payload


@pytest.fixture
def deck(db):
    """3 verified + 1 dropped card; the student asked for 2."""
    run = AgentRun(
        agent_id="flashcard_agent",
        status="succeeded",
        trigger="on_demand",
        request_payload={"lecture_number": 1, "max_cards": 2},
    )
    db.add(run)
    db.flush()
    for pos, (front, status) in enumerate(
        [("C1", "verified"), ("Bad", "dropped"), ("C2", "verified"), ("C3", "verified")]
    ):
        db.add(
            OutputItem(
                agent_run_id=run.id,
                archetype="card_item",
                position=pos,
                payload=_payload(front, topic="Recursion" if front == "C1" else None),
                verification_status=status,
            )
        )
    db.commit()
    return run


def _ids(client, run_id):
    return [
        c["output_item_id"]
        for c in client.get(f"/api/flashcards/runs/{run_id}").json()["cards"]
    ]


def test_start_deck_queues_an_on_demand_run(client, db, enqueued):
    response = client.post(
        "/api/flashcards/runs", json={"lecture_number": 3, "max_cards": 8}
    )
    assert response.status_code == 202
    run = db.get(AgentRun, response.json()["id"])
    assert run.agent_id == "flashcard_agent"
    assert run.trigger == "on_demand"
    assert run.request_payload == {"lecture_number": 3, "max_cards": 8}
    assert len(enqueued) == 1


def test_start_deck_validates_max_cards(client, enqueued):
    for bad in (0, 26):
        response = client.post(
            "/api/flashcards/runs", json={"lecture_number": 1, "max_cards": bad}
        )
        assert response.status_code == 422
    assert enqueued == []


def test_deck_serves_the_first_max_cards_verified_cards(client, deck):
    body = client.get(f"/api/flashcards/runs/{deck.id}").json()

    assert [c["front"] for c in body["cards"]] == ["C1", "C2"]  # never C3 or Bad
    assert body["requested_count"] == 2
    assert body["verified_count"] == 2
    assert body["dropped_count"] == 1
    assert body["lecture_number"] == 1
    first = body["cards"][0]
    assert first["topic"] == "Recursion"
    assert first["source_refs"][0]["excerpt"] == "C1 evidence"
    assert first["box"] is None and first["is_due"] is True  # new card


def test_short_deck_reports_how_many_were_verified(client, db, deck):
    for item in deck.items:
        if item.payload["front"] in ("C2", "C3"):
            item.verification_status = "dropped"
    db.commit()
    body = client.get(f"/api/flashcards/runs/{deck.id}").json()
    assert (body["verified_count"], body["requested_count"]) == (1, 2)
    assert body["dropped_count"] == 3


def test_cache_hit_resolves_to_the_reused_deck(client, db, deck):
    hit = AgentRun(
        agent_id="flashcard_agent",
        status="succeeded",
        trigger="on_demand",
        from_cache=True,
        reused_run_id=deck.id,
        request_payload={"lecture_number": 1, "max_cards": 2},
    )
    db.add(hit)
    db.commit()
    body = client.get(f"/api/flashcards/runs/{hit.id}").json()
    assert body["output_run_id"] == deck.id
    assert [c["front"] for c in body["cards"]] == ["C1", "C2"]


def test_pending_deck_has_no_cards_and_other_agents_are_404(client, db):
    pending = AgentRun(
        agent_id="flashcard_agent",
        status="queued",
        trigger="on_demand",
        request_payload={"lecture_number": 2, "max_cards": 5},
    )
    other = AgentRun(agent_id="quiz_agent", status="succeeded", trigger="x")
    db.add_all([pending, other])
    db.commit()
    body = client.get(f"/api/flashcards/runs/{pending.id}").json()
    assert body["cards"] == []
    assert (body["requested_count"], body["lecture_number"]) == (5, 2)
    assert client.get(f"/api/flashcards/runs/{other.id}").status_code == 404


def test_grading_schedules_the_card_and_persists_it(client, db, deck):
    c1 = _ids(client, deck.id)[0]
    body = client.post(
        "/api/flashcards/reviews", json={"output_item_id": c1, "grade": "good"}
    ).json()
    assert body["box"] == 2
    assert body["review_count"] == 1
    assert body["last_grade"] == "good"
    assert body["is_due"] is False
    assert body["due_at"].startswith(str((NOW + timedelta(days=2)).date()))

    row = db.query(FlashcardReview).one()
    assert row.card_payload["front"] == "C1"
    assert row.lecture_number == 1

    body = client.post(
        "/api/flashcards/reviews", json={"output_item_id": c1, "grade": "again"}
    ).json()
    assert (body["box"], body["review_count"], body["is_due"]) == (1, 2, True)
    assert db.query(FlashcardReview).count() == 1

    deck_view = client.get(f"/api/flashcards/runs/{deck.id}").json()
    assert deck_view["cards"][0]["review_count"] == 2


def test_review_state_follows_the_card_into_a_regenerated_deck(client, db, deck):
    c1 = _ids(client, deck.id)[0]
    client.post("/api/flashcards/reviews", json={"output_item_id": c1, "grade": "easy"})

    regenerated = AgentRun(
        agent_id="flashcard_agent",
        status="succeeded",
        trigger="on_demand",
        request_payload={"lecture_number": 1, "max_cards": 2},
    )
    db.add(regenerated)
    db.flush()
    db.add(
        OutputItem(
            agent_run_id=regenerated.id,
            archetype="card_item",
            position=0,
            payload=_payload(" c1 "),  # same card text, new item
            verification_status="verified",
        )
    )
    db.commit()
    card = client.get(f"/api/flashcards/runs/{regenerated.id}").json()["cards"][0]
    assert card["box"] == 3 and card["review_count"] == 1


def test_only_verified_flashcards_can_be_graded(client, db, deck):
    dropped = next(i for i in deck.items if i.verification_status == "dropped")
    response = client.post(
        "/api/flashcards/reviews", json={"output_item_id": dropped.id, "grade": "good"}
    )
    assert response.status_code == 422

    quiz_run = AgentRun(agent_id="quiz_agent", status="succeeded", trigger="x")
    db.add(quiz_run)
    db.flush()
    foreign = OutputItem(
        agent_run_id=quiz_run.id,
        archetype="qa_item",
        position=0,
        payload={},
        verification_status="verified",
    )
    db.add(foreign)
    db.commit()
    for item_id in (foreign.id, 9999):
        response = client.post(
            "/api/flashcards/reviews", json={"output_item_id": item_id, "grade": "good"}
        )
        assert response.status_code == 404
    bad_grade = client.post(
        "/api/flashcards/reviews",
        json={"output_item_id": _ids(client, deck.id)[0], "grade": "meh"},
    )
    assert bad_grade.status_code == 422
    assert db.query(FlashcardReview).count() == 0


def test_due_lists_cards_whose_review_has_come_round(client, db, deck):
    c1, c2 = _ids(client, deck.id)
    client.post(
        "/api/flashcards/reviews", json={"output_item_id": c1, "grade": "again"}
    )
    client.post("/api/flashcards/reviews", json={"output_item_id": c2, "grade": "good"})

    due = client.get("/api/flashcards/due").json()
    assert [c["front"] for c in due] == ["C1"]
    assert due[0]["output_item_id"] == c1
    assert client.get("/api/flashcards/due?lecture_number=2").json() == []

    later = NOW + timedelta(days=3)
    flashcards_now = flashcards._now
    try:
        flashcards._now = lambda: later
        due = client.get("/api/flashcards/due?lecture_number=1").json()
    finally:
        flashcards._now = flashcards_now
    assert [c["front"] for c in due] == ["C1", "C2"]


def test_lectures_lists_numbers_from_current_metadata(client, db):
    make_resource(
        db,
        kind="file",
        locator="notes",
        items=[
            {"content": "a", "tags": ["slides"], "meta": {"lecture_number": 3}},
            {
                "content": "b",
                "tags": ["personal-notes"],
                "meta": {"lecture_number": "1"},
            },
            {"content": "c", "tags": ["reading"], "meta": {"lecture_number": 3}},
            {"content": "d", "tags": ["syllabus"], "meta": {"lecture_number": 9}},
            {"content": "e", "tags": ["activity"], "meta": {"lecture_number": "n/a"}},
            {"content": "f", "tags": ["slides"], "meta": {}},
        ],
    )
    assert client.get("/api/flashcards/lectures").json() == [1, 3]
