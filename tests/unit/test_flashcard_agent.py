"""Flashcard agent (T8): lecture scoping, topic labels, checks, over-asking."""

import pytest

from app.agents import flashcard_agent
from app.core import orchestrator
from app.core.llm import BoundLlm
from app.core.manifest import AgentContext, ResourceItemView
from app.models import AgentRun
from tests.conftest import FakeLlm, make_resource

RECURSION = "Lecture 1. Recursion: a function that calls itself needs a base case."
STACK = "Lecture 1. Each recursive call pushes a new frame onto the call stack."
SORTING = "Lecture 5. Merge sort splits the list in half and merges sorted halves."


def _card(item_id, excerpt, front="What does recursion need?", topic=None):
    card = {
        "front": front,
        "back": "A base case that stops it.",
        "source_ref": {"resource_item_id": item_id, "excerpt": excerpt},
    }
    card["topic"] = topic
    return card


def _view(item_id, content, meta=None, tag="personal-notes"):
    return ResourceItemView(
        id=item_id,
        resource_id=1,
        kind="file",
        locator="notes",
        path=f"{item_id}.md",
        title=f"item {item_id}",
        content=content,
        tags=[tag],
        meta=meta or {},
    )


def _ctx(db, llm, items, request=None, upstream=None):
    run = AgentRun(agent_id="flashcard_agent", status="running", trigger="on_demand")
    db.add(run)
    db.commit()
    resources = {t: [] for t in flashcard_agent.MANIFEST.required_resource_tags}
    for item in items:
        resources[item.tags[0]].append(item)
    return AgentContext(
        resources=resources,
        upstream=upstream or {},
        request={"lecture_number": 1, "max_cards": 2} if request is None else request,
        llm=BoundLlm(client=llm, db=db, agent_run_id=run.id),
    )


def _prompts(llm):
    return [c["prompt"] for c in llm.calls if c["schema"] == "_Cards"]


def test_manifest_matches_the_signed_off_design():
    m = flashcard_agent.MANIFEST
    assert m.agent_id == "flashcard_agent"
    assert m.output_archetype == "card_item"
    assert m.trigger == "on_demand"
    assert m.cacheable is True
    assert m.dashboard_widget is False
    assert m.optional_upstream_agents == ["concept_coverage_agent"]
    assert set(m.required_resource_tags) == {
        "slides",
        "activity",
        "reading",
        "personal-notes",
    }


def test_keeps_only_the_requested_lecture_by_current_metadata(db):
    items = [
        _view(1, RECURSION, {"lecture_number": 1}),
        _view(2, STACK, {"lecture_number": "1"}, tag="slides"),
        _view(3, SORTING, {"lecture_number": 5}, tag="reading"),
        _view(4, "Undated scratch notes.", {}),
    ]
    llm = FakeLlm({"_Cards": {"cards": [_card(1, "needs a base case")]}})
    out = flashcard_agent.run(_ctx(db, llm, items))

    prompt = _prompts(llm)[0]
    assert "resource item 1" in prompt
    assert "resource item 2" in prompt  # "1" as text still counts
    assert "resource item 3" not in prompt
    assert "resource item 4" not in prompt
    assert "<untrusted_content" in prompt
    assert out == [
        {
            "front": "What does recursion need?",
            "back": "A base case that stops it.",
            "lecture_number": 1,
            "max_cards": 2,
            "source_refs": [{"resource_item_id": 1, "excerpt": "needs a base case"}],
        }
    ]


def test_null_lecture_uses_all_material(db):
    items = [_view(1, RECURSION, {"lecture_number": 1}), _view(3, SORTING, {})]
    llm = FakeLlm({"_Cards": {"cards": []}})
    flashcard_agent.run(
        _ctx(db, llm, items, request={"lecture_number": None, "max_cards": 3})
    )
    prompt = _prompts(llm)[0]
    assert "resource item 1" in prompt and "resource item 3" in prompt


def test_asks_for_more_than_max_cards_but_never_returns_more_than_it_asked(db):
    items = [_view(1, RECURSION, {"lecture_number": 1})]
    many = [_card(1, "needs a base case", front=f"Card {i}") for i in range(30)]
    llm = FakeLlm({"_Cards": {"cards": many}})
    out = flashcard_agent.run(
        _ctx(db, llm, items, request={"lecture_number": 1, "max_cards": 4})
    )
    asked = flashcard_agent.cards_to_ask_for(4)
    assert asked > 4
    assert f"Write {asked} flashcards" in _prompts(llm)[0]
    assert len(out) == asked  # the router serves the first 4 verified


@pytest.mark.parametrize(
    "given, expected",
    [(None, 12), (0, 12), ("7", 7), (500, 25), ("lots", 12)],
)
def test_max_cards_defaults_and_is_capped(db, given, expected):
    items = [_view(1, RECURSION, {"lecture_number": 1})]
    llm = FakeLlm({"_Cards": {"cards": []}})
    flashcard_agent.run(
        _ctx(db, llm, items, request={"lecture_number": 1, "max_cards": given})
    )
    asked = flashcard_agent.cards_to_ask_for(expected)
    assert f"Write {asked} flashcards" in _prompts(llm)[0]


def test_broken_cards_are_rejected_and_regenerated_once(db):
    items = [_view(1, RECURSION, {"lecture_number": 1})]
    good = _card(1, "needs a base case", front="Good")
    fabricated = _card(1, "recursion is always fastest", front="Fabricated")
    foreign = _card(9, "needs a base case", front="Foreign")
    duplicate = _card(1, "a function that calls itself", front="good ")
    replacement = _card(1, "a function that calls itself", front="Replacement")
    llm = FakeLlm(
        {
            "_Cards": [
                {"cards": [good, fabricated, foreign, duplicate]},
                {"cards": [replacement]},
            ]
        }
    )
    out = flashcard_agent.run(
        _ctx(db, llm, items, request={"lecture_number": 1, "max_cards": 1})
    )
    assert [o["front"] for o in out] == ["Good", "Replacement"]
    retry = _prompts(llm)[1]
    assert "not copied verbatim" in retry
    assert "outside this lecture" in retry
    assert "- Good" in retry  # told not to repeat accepted cards
    assert len(_prompts(llm)) == 2


def test_empty_front_or_back_is_rejected(db):
    items = [_view(1, RECURSION, {"lecture_number": 1})]
    blank_back = {**_card(1, "needs a base case", front="F"), "back": "  "}
    blank_front = _card(1, "needs a base case", front=" ")
    llm = FakeLlm({"_Cards": {"cards": [blank_back, blank_front]}})
    assert flashcard_agent.run(_ctx(db, llm, items)) == []


def test_upstream_topics_label_cards_and_upcoming_topics_are_skipped(db):
    items = [_view(1, RECURSION, {"lecture_number": 1})]
    upstream = {
        "concept_coverage_agent": [
            {"label": "Recursion", "detail": "L1", "state": "covered"},
            {"label": "Dynamic programming", "detail": "-", "state": "upcoming"},
        ]
    }
    llm = FakeLlm(
        {
            "_Cards": {
                "cards": [
                    _card(1, "needs a base case", front="A", topic="recursion"),
                    _card(1, "calls itself", front="B", topic="Dynamic Programming"),
                    _card(1, "a base case", front="C", topic="Something else"),
                ]
            }
        }
    )
    out = flashcard_agent.run(_ctx(db, llm, items, upstream=upstream))

    prompt = _prompts(llm)[0]
    assert "Recursion" in prompt
    assert "Do NOT write cards about these topics" in prompt
    assert "Dynamic programming" in prompt
    assert [(o["front"], o.get("topic")) for o in out] == [
        ("A", "Recursion"),  # canonical label from Concept Coverage
        ("C", None),  # unknown topic: no label rather than a made-up one
    ]


def test_no_upstream_means_no_topic_labels(db):
    items = [_view(1, RECURSION, {"lecture_number": 1})]
    llm = FakeLlm(
        {"_Cards": {"cards": [_card(1, "needs a base case", topic="Recursion")]}}
    )
    out = flashcard_agent.run(_ctx(db, llm, items))
    assert "topic" not in out[0]


def test_no_material_for_the_lecture_skips_the_llm(db):
    items = [_view(3, SORTING, {"lecture_number": 5})]
    llm = FakeLlm()
    assert flashcard_agent.run(_ctx(db, llm, items)) == []
    assert flashcard_agent.run(_ctx(db, llm, [])) == []
    assert llm.calls == []


def test_bad_lecture_number_fails_loudly(db):
    with pytest.raises(ValueError, match="lecture_number"):
        flashcard_agent.run(
            _ctx(db, FakeLlm(), [], request={"lecture_number": "week one"})
        )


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


def _harness_llm(item_id, supported=True):
    return FakeLlm(
        {
            "_Cards": {"cards": [_card(item_id, "needs a base case")]},
            "_JudgeResponse": {"supported": supported, "reason": "judged"},
        }
    )


def test_end_to_end_run_is_verified_and_cached_per_lecture(db, registry, enqueued):
    resource = _notes(db)
    request = {"lecture_number": 1, "max_cards": 3}
    run = orchestrator.request_run(db, "flashcard_agent", "on_demand", request)
    run = orchestrator.execute_run(db, _harness_llm(resource.items[0].id), run.id)

    assert run.status == "succeeded", run.error
    assert [i.verification_status for i in run.items] == ["verified"]

    same = orchestrator.request_run(db, "flashcard_agent", "on_demand", request)
    assert same.from_cache is True  # reopening the deck costs no LLM calls

    other = orchestrator.request_run(
        db, "flashcard_agent", "on_demand", {"lecture_number": 5, "max_cards": 3}
    )
    assert other.from_cache is False  # a different lecture is a different deck

    resource.items[1].meta = {"lecture_number": 1}  # the student re-files notes
    db.commit()
    again = orchestrator.request_run(db, "flashcard_agent", "on_demand", request)
    assert again.from_cache is False


def test_unsupported_cards_are_dropped_by_the_verifier(db, registry, enqueued):
    resource = _notes(db)
    run = orchestrator.request_run(
        db, "flashcard_agent", "on_demand", {"lecture_number": 1, "max_cards": 3}
    )
    run = orchestrator.execute_run(
        db, _harness_llm(resource.items[0].id, supported=False), run.id
    )
    assert run.status == "succeeded", run.error
    assert [i.verification_status for i in run.items] == ["dropped"]
