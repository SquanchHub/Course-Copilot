"""Quiz agent (T6): parsing, scope resolution, regeneration, honest counts."""

import pytest

from app.agents import quiz_agent
from app.core import orchestrator
from app.core.llm import BoundLlm
from app.core.manifest import AgentContext, ResourceItemView
from app.models import AgentRun
from tests.conftest import FakeLlm, make_resource

RECURSION = "Lecture 1. Recursion: a function that calls itself needs a base case."
SORTING = "Lecture 5. Merge sort splits the list in half and merges sorted halves."
GLOSSARY = "Glossary. A base case stops the recursion."


def _q(item_id, excerpt, question="What does recursion need?", correct=1, topic="x"):
    return {
        "question": question,
        "choices": ["A loop", "A base case", "A list", "A class"],
        "correct_index": correct,
        "topic": topic,
        "source_ref": {"resource_item_id": item_id, "excerpt": excerpt},
    }


def _parse(scope="unit 1", count=2, fmt="multiple_choice"):
    return {"scope": scope, "count": count, "format": fmt}


def _scope(**kw):
    base = {
        "covers_everything": False,
        "lecture_from": None,
        "lecture_to": None,
        "date_from": None,
        "date_to": None,
        "item_ids": [],
        "explanation": "test",
    }
    return {**base, **kw}


def _view(item_id, content, meta=None, title=""):
    return ResourceItemView(
        id=item_id,
        resource_id=1,
        kind="file",
        locator="notes",
        path=f"{item_id}.md",
        title=title or f"item {item_id}",
        content=content,
        tags=["personal-notes"],
        meta=meta or {},
    )


def _ctx(db, llm, items, text="Quiz me on unit 1", upstream=None):
    run = AgentRun(agent_id="quiz_agent", status="running", trigger="on_demand")
    db.add(run)
    db.commit()
    return AgentContext(
        resources={"personal-notes": items, "slides": [], "reading": []},
        upstream=upstream or {},
        request={"text": text},
        llm=BoundLlm(client=llm, db=db, agent_run_id=run.id),
    )


def _prompt(llm, schema):
    return next(c["prompt"] for c in llm.calls if c["schema"] == schema)


def test_manifest_matches_the_t6_contract():
    m = quiz_agent.MANIFEST
    assert m.agent_id == "quiz_agent"
    assert m.output_archetype == "qa_item"
    assert m.trigger == "on_demand"
    assert m.cacheable is True
    assert set(m.optional_upstream_agents) == {
        "deadline_agent",
        "concept_coverage_agent",
    }


def test_parses_request_and_returns_cited_questions(db):
    items = [_view(1, RECURSION, {"lecture_number": 1})]
    llm = FakeLlm(
        {
            "_QuizRequest": _parse(count=1),
            "_ScopeSelection": _scope(lecture_from=1, lecture_to=3),
            "_Questions": {"questions": [_q(1, "needs a base case")]},
        }
    )
    out = quiz_agent.run(_ctx(db, llm, items, text="quiz me on unit 1, 1 question"))

    assert "quiz me on unit 1, 1 question" in _prompt(llm, "_QuizRequest")
    assert len(out) == 1
    assert out[0]["correct_index"] == 1
    assert out[0]["source_refs"] == [
        {"resource_item_id": 1, "excerpt": "needs a base case"}
    ]
    assert out[0]["requested_count"] == 1
    assert out[0]["scope"] == "unit 1"


def test_scope_uses_upstream_and_current_lecture_metadata(db):
    items = [
        _view(1, RECURSION, {"lecture_number": 1}),
        _view(2, SORTING, {"lecture_number": 5}),
        _view(3, GLOSSARY, {}, title="Recursion glossary"),
    ]
    upstream = {
        "deadline_agent": [
            {"date": "2026-10-01", "title": "Unit 1 exam", "description": "L1-L3"}
        ],
        "concept_coverage_agent": [{"label": "Recursion", "detail": "seen"}],
    }
    llm = FakeLlm(
        {
            "_QuizRequest": _parse(),
            "_ScopeSelection": _scope(lecture_from=1, lecture_to=3, item_ids=[3, 99]),
            "_Questions": {"questions": [_q(1, "needs a base case")]},
        }
    )
    quiz_agent.run(_ctx(db, llm, items, upstream=upstream))

    scope_prompt = _prompt(llm, "_ScopeSelection")
    assert "Unit 1 exam" in scope_prompt  # deadline timeline informs the range
    assert "Recursion" in scope_prompt  # so do Concept Coverage's topics
    generation = _prompt(llm, "_Questions")
    assert "resource item 1" in generation
    assert "resource item 3" in generation  # picked by id (no metadata)
    assert "resource item 2" not in generation  # lecture 5 is out of range
    assert "<untrusted_content" in generation


def test_dates_select_material_too(db):
    items = [
        _view(1, RECURSION, {"date": "2026-09-10"}),
        _view(2, SORTING, {"date": "2026-10-20"}),
    ]
    llm = FakeLlm(
        {
            "_QuizRequest": _parse(),
            "_ScopeSelection": _scope(date_from="2026-09-01", date_to="2026-10-01"),
            "_Questions": {"questions": []},
        }
    )
    quiz_agent.run(_ctx(db, llm, items))
    generation = _prompt(llm, "_Questions")
    assert "resource item 1" in generation
    assert "resource item 2" not in generation


def test_all_scope_skips_the_scope_call(db):
    items = [_view(1, RECURSION), _view(2, SORTING)]
    llm = FakeLlm(
        {
            "_QuizRequest": _parse(scope="all"),
            "_Questions": {"questions": [_q(1, "needs a base case")]},
        }
    )
    quiz_agent.run(_ctx(db, llm, items))
    assert "_ScopeSelection" not in [c["schema"] for c in llm.calls]


def test_broken_questions_are_regenerated_once(db):
    items = [_view(1, RECURSION)]
    good = _q(1, "needs a base case", question="Q1")
    fabricated = _q(1, "recursion is always fastest", question="Q2")
    replacement = _q(1, "a function that calls itself", question="Q3")
    llm = FakeLlm(
        {
            "_QuizRequest": _parse(scope="all", count=2),
            "_Questions": [
                {"questions": [good, fabricated]},
                {"questions": [replacement]},
            ],
        }
    )
    out = quiz_agent.run(_ctx(db, llm, items))

    assert [o["question"] for o in out] == ["Q1", "Q3"]
    retry = [c["prompt"] for c in llm.calls if c["schema"] == "_Questions"][1]
    assert "Write 1 multiple-choice" in retry
    assert "not copied verbatim" in retry
    assert "- Q1" in retry  # told not to repeat accepted questions


def test_never_pads_and_never_exceeds_the_requested_count(db):
    items = [_view(1, RECURSION)]
    bad = _q(1, "not in the source", question="Bad")
    llm = FakeLlm(
        {
            "_QuizRequest": _parse(scope="all", count=3),
            "_Questions": [
                {"questions": [_q(1, "needs a base case", question="Q1"), bad]},
                {"questions": [bad]},
            ],
        }
    )
    out = quiz_agent.run(_ctx(db, llm, items))
    assert [o["question"] for o in out] == ["Q1"]  # 1 of 3, honestly
    assert out[0]["requested_count"] == 3
    assert sum(c["schema"] == "_Questions" for c in llm.calls) == 2

    many = [_q(1, "needs a base case", question=f"Q{i}") for i in range(5)]
    llm = FakeLlm(
        {
            "_QuizRequest": _parse(scope="all", count=2),
            "_Questions": {"questions": many},
        }
    )
    assert len(quiz_agent.run(_ctx(db, llm, items))) == 2


def test_out_of_scope_and_malformed_questions_are_rejected(db):
    items = [_view(1, RECURSION)]
    out_of_scope = _q(7, "needs a base case", question="cites other item")
    dup_choices = {
        **_q(1, "needs a base case", question="dups"),
        "choices": ["A", "a", "B"],
    }
    bad_index = {**_q(1, "needs a base case", question="index"), "correct_index": 9}
    llm = FakeLlm(
        {
            "_QuizRequest": _parse(scope="all", count=3),
            "_Questions": {"questions": [out_of_scope, dup_choices, bad_index]},
        }
    )
    assert quiz_agent.run(_ctx(db, llm, items)) == []


def test_true_false_format(db):
    items = [_view(1, RECURSION)]
    tf = {
        **_q(1, "needs a base case", question="Recursion needs a base case."),
        "choices": ["True", "False"],
        "correct_index": 0,
    }
    llm = FakeLlm(
        {
            "_QuizRequest": _parse(scope="all", count=2, fmt="true_false"),
            "_Questions": {"questions": [tf, _q(1, "needs a base case", "MC one")]},
        }
    )
    out = quiz_agent.run(_ctx(db, llm, items, text="5 true/false questions"))
    assert [o["choices"] for o in out] == [["True", "False"]]
    assert 'exactly ["True", "False"]' in _prompt(llm, "_Questions")


def test_count_defaults_and_is_capped(db):
    items = [_view(1, RECURSION)]
    for asked, expected in [(None, 10), (0, 10), (500, quiz_agent.MAX_COUNT)]:
        llm = FakeLlm(
            {
                "_QuizRequest": _parse(scope="all", count=asked),
                "_Questions": {"questions": []},
            }
        )
        quiz_agent.run(_ctx(db, llm, items))
        assert f"Write {expected} multiple-choice" in _prompt(llm, "_Questions")


def test_no_material_in_scope_returns_nothing(db):
    items = [_view(2, SORTING, {"lecture_number": 5})]
    llm = FakeLlm(
        {
            "_QuizRequest": _parse(),
            "_ScopeSelection": _scope(lecture_from=1, lecture_to=3),
        }
    )
    assert quiz_agent.run(_ctx(db, llm, items)) == []
    assert "_Questions" not in [c["schema"] for c in llm.calls]
    assert quiz_agent.run(_ctx(db, FakeLlm(), [])) == []


def test_empty_request_fails_loudly(db):
    with pytest.raises(ValueError, match="empty"):
        quiz_agent.run(_ctx(db, FakeLlm(), [_view(1, RECURSION)], text="  "))


# ── through the harness ──────────────────────────────────────────────────────


def _notes(db):
    return make_resource(
        db,
        kind="file",
        locator="notes",
        items=[
            {
                "title": "L1 notes",
                "content": RECURSION,
                "tags": ["personal-notes"],
                "meta": {"lecture_number": 1},
            },
            {
                "title": "L5 notes",
                "content": SORTING,
                "tags": ["personal-notes"],
                "meta": {"lecture_number": 5},
            },
        ],
    )


def _harness_llm(item_id):
    return FakeLlm(
        {
            "_QuizRequest": _parse(count=1),
            "_ScopeSelection": _scope(lecture_from=1, lecture_to=3),
            "_Questions": {"questions": [_q(item_id, "needs a base case")]},
            "_JudgeResponse": {"supported": True, "reason": "excerpt says so"},
        }
    )


def test_end_to_end_run_is_verified(db, registry, enqueued):
    item = _notes(db).items[0]
    run = orchestrator.request_run(
        db, "quiz_agent", trigger="on_demand", request={"text": "unit 1, 1 q"}
    )
    run = orchestrator.execute_run(db, _harness_llm(item.id), run.id)

    assert run.status == "succeeded", run.error
    assert [i.verification_status for i in run.items] == ["verified"]
    assert run.items[0].payload["topic"] == "x"


def test_editing_lecture_metadata_invalidates_the_cached_quiz(db, registry, enqueued):
    resource = _notes(db)
    request = {"text": "unit 1, 1 q"}
    first = orchestrator.request_run(db, "quiz_agent", "on_demand", request)
    orchestrator.execute_run(db, _harness_llm(resource.items[0].id), first.id)

    same = orchestrator.request_run(db, "quiz_agent", "on_demand", request)
    assert same.from_cache is True  # unchanged inputs: served from cache

    # the student moves the L5 notes into lecture 2 — scope must see it
    resource.items[1].meta = {"lecture_number": 2}
    db.commit()
    again = orchestrator.request_run(db, "quiz_agent", "on_demand", request)
    assert again.from_cache is False
    assert again.status == "queued"
