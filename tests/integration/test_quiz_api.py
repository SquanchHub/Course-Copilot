"""Quiz page API (T6): start, answer without leaking answers, persist attempts."""

import pytest
from fastapi.testclient import TestClient

from app.database import get_db
from app.main import app
from app.models import AgentRun, OutputItem, QuizAttempt


@pytest.fixture
def client(db, enqueued, registry):
    app.dependency_overrides[get_db] = lambda: db
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def _payload(question, correct, topic):
    return {
        "question": question,
        "choices": ["A", "B", "C", "D"],
        "correct_index": correct,
        "topic": topic,
        "scope": "unit 1",
        "requested_count": 4,
        "source_refs": [{"resource_item_id": 1, "excerpt": f"{question} evidence"}],
    }


@pytest.fixture
def quiz_run(db):
    run = AgentRun(
        agent_id="quiz_agent",
        status="succeeded",
        trigger="on_demand",
        request_payload={"text": "Quiz me on unit 1 with 4 questions"},
        verification_summary={"items_total": 3, "items_dropped": 1, "notes": ["x"]},
    )
    db.add(run)
    db.flush()
    for pos, (q, correct, topic, status) in enumerate(
        [
            ("Q1", 0, "Recursion", "verified"),
            ("Q2", 2, "Sorting", "verified"),
            ("Q3", 1, "Sorting", "dropped"),
        ]
    ):
        db.add(
            OutputItem(
                agent_run_id=run.id,
                archetype="qa_item",
                position=pos,
                payload=_payload(q, correct, topic),
                verification_status=status,
            )
        )
    db.commit()
    return run


def test_start_quiz_queues_an_on_demand_run(client, db, enqueued):
    response = client.post("/api/quiz/runs", json={"text": "  quiz me on unit 1 "})
    assert response.status_code == 202
    run = db.get(AgentRun, response.json()["id"])
    assert run.agent_id == "quiz_agent"
    assert run.trigger == "on_demand"
    assert run.request_payload == {"text": "quiz me on unit 1"}
    assert len(enqueued) == 1


def test_start_quiz_rejects_blank_text(client, enqueued):
    assert client.post("/api/quiz/runs", json={"text": "   "}).status_code == 422
    assert client.post("/api/quiz/runs", json={"text": ""}).status_code == 422
    assert enqueued == []


def test_quiz_serves_verified_questions_without_answers(client, quiz_run):
    body = client.get(f"/api/quiz/runs/{quiz_run.id}").json()

    assert body["verified_count"] == 2
    assert body["requested_count"] == 4  # "2 of 4 could be verified"
    assert body["scope"] == "unit 1"
    assert [q["question"] for q in body["questions"]] == ["Q1", "Q2"]
    for q in body["questions"]:
        assert "correct_index" not in q
        assert "source_refs" not in q


def test_quiz_resolves_a_cache_hit_to_the_reused_run(client, db, quiz_run):
    hit = AgentRun(
        agent_id="quiz_agent",
        status="succeeded",
        trigger="on_demand",
        from_cache=True,
        reused_run_id=quiz_run.id,
    )
    db.add(hit)
    db.commit()
    body = client.get(f"/api/quiz/runs/{hit.id}").json()
    assert body["output_run_id"] == quiz_run.id
    assert body["verified_count"] == 2


def test_pending_quiz_has_no_questions_yet(client, db):
    run = AgentRun(agent_id="quiz_agent", status="queued", trigger="on_demand")
    db.add(run)
    db.commit()
    body = client.get(f"/api/quiz/runs/{run.id}").json()
    assert body["run"]["status"] == "queued"
    assert body["questions"] == []


def test_other_agents_runs_are_not_quizzes(client, db):
    run = AgentRun(agent_id="deadline_agent", status="succeeded", trigger="x")
    db.add(run)
    db.commit()
    assert client.get(f"/api/quiz/runs/{run.id}").status_code == 404


def test_submitting_scores_and_persists_the_attempt(client, db, quiz_run):
    ids = [
        q["output_item_id"]
        for q in client.get(f"/api/quiz/runs/{quiz_run.id}").json()["questions"]
    ]
    response = client.post(
        "/api/quiz/attempts",
        json={"run_id": quiz_run.id, "answers": {str(ids[0]): 0, str(ids[1]): 1}},
    )
    assert response.status_code == 201
    body = response.json()

    assert body["score"] == 1
    assert body["total"] == 2
    q1, q2 = body["questions"]
    assert (q1["is_correct"], q2["is_correct"]) == (True, False)
    assert q2["correct_index"] == 2 and q2["student_answer_index"] == 1
    assert q2["source_refs"][0]["excerpt"] == "Q2 evidence"  # for review

    attempt = db.get(QuizAttempt, body["id"])
    assert attempt.raw_request == "Quiz me on unit 1 with 4 questions"
    assert attempt.agent_run_id == quiz_run.id
    assert attempt.resolved_scope == {
        "scope": "unit 1",
        "requested_count": 4,
        "verified_count": 2,
    }
    rows = sorted(attempt.questions, key=lambda q: q.id)
    assert [r.topic for r in rows] == ["Recursion", "Sorting"]
    assert [r.is_correct for r in rows] == [True, False]
    assert rows[0].question_payload["question"] == "Q1"


def test_unanswered_questions_count_as_wrong(client, quiz_run):
    body = client.post(
        "/api/quiz/attempts", json={"run_id": quiz_run.id, "answers": {}}
    ).json()
    assert body["score"] == 0
    assert [q["student_answer_index"] for q in body["questions"]] == [None, None]


def test_dropped_or_foreign_questions_cannot_be_answered(client, db, quiz_run):
    dropped = next(i for i in quiz_run.items if i.verification_status == "dropped")
    response = client.post(
        "/api/quiz/attempts",
        json={"run_id": quiz_run.id, "answers": {str(dropped.id): 1}},
    )
    assert response.status_code == 422
    assert db.query(QuizAttempt).count() == 0


def test_out_of_range_answer_is_rejected(client, db, quiz_run):
    first = quiz_run.items[0]
    response = client.post(
        "/api/quiz/attempts",
        json={"run_id": quiz_run.id, "answers": {str(first.id): 9}},
    )
    assert response.status_code == 422
    assert db.query(QuizAttempt).count() == 0


def test_attempt_history_lists_and_reopens_attempts(client, quiz_run):
    first = client.post(
        "/api/quiz/attempts", json={"run_id": quiz_run.id, "answers": {}}
    ).json()
    listed = client.get("/api/quiz/attempts").json()
    assert [(a["id"], a["score"], a["total"]) for a in listed] == [(first["id"], 0, 2)]
    again = client.get(f"/api/quiz/attempts/{first['id']}").json()
    assert again["questions"] == first["questions"]
    assert client.get("/api/quiz/attempts/999").status_code == 404
