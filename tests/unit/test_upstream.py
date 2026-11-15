"""Upstream dependencies (T3): ordering, cycles, optionality, staleness,
and on_upstream_update propagation.

Test agents are installed straight into the fresh registry (the same
RegisteredAgent objects directory discovery builds), so each test can shape
its own dependency graph without writing modules into app/agents/.
"""

import types

import pytest

from app.core import orchestrator
from app.core.ingestion.extract import content_hash
from app.core.manifest import AgentManifest
from app.core.registry import RegisteredAgent
from app.models import AgentRun
from tests.conftest import FakeLlm, make_resource

READING_TEXT = "Topological sort orders a DAG so every edge points forward."


@pytest.fixture
def reading(db):
    return make_resource(
        db,
        locator="https://example.edu/reading.html",
        items=[{"title": "Reading", "content": READING_TEXT, "tags": ["reading"]}],
    )


@pytest.fixture
def llm():
    return FakeLlm({"_JudgeResponse": {"supported": True, "reason": "ok"}})


@pytest.fixture
def ran():
    """Execution log: (agent_id, ctx.upstream) per agent.run call, in order."""
    return []


def install(
    registry,
    ran,
    agent_id,
    upstream=(),
    *,
    trigger="on_demand",
    cacheable=True,
    fail=False,
):
    manifest = AgentManifest(
        agent_id=agent_id,
        display_name=agent_id,
        description=f"test agent {agent_id}",
        required_resource_tags=["reading"],
        optional_upstream_agents=list(upstream),
        output_archetype="text_block",
        trigger=trigger,
        cacheable=cacheable,
        dashboard_widget=False,
    )

    def run(ctx):
        ran.append((agent_id, dict(ctx.upstream)))
        if fail:
            raise RuntimeError(f"{agent_id} exploded")
        item = ctx.all_items()[0]
        return [
            {
                "heading": agent_id,
                "body": item.content[:30],
                "source_refs": [
                    {"resource_item_id": item.id, "excerpt": item.content[:30]}
                ],
            }
        ]

    module = types.ModuleType(f"test_agent_{agent_id}")
    module.MANIFEST = manifest
    module.run = run
    registry._agents[agent_id] = RegisteredAgent(manifest, module)
    return manifest


def run_now(db, llm, agent_id, **kwargs):
    run = orchestrator.request_run(db, agent_id, trigger="on_demand", **kwargs)
    return orchestrator.execute_run(db, llm, run.id)


def order_of(ran):
    return [agent_id for agent_id, _ in ran]


# ── Ordering ────────────────────────────────────────────────────────────────


def test_dependency_order_is_topological_for_a_deep_chain(registry, ran):
    install(registry, ran, "a")
    for parent, child in [("a", "b"), ("b", "c"), ("c", "d"), ("d", "e")]:
        install(registry, ran, child, [parent])
    assert orchestrator.dependency_order("e") == ["a", "b", "c", "d"]
    assert orchestrator.dependency_order("a") == []


def test_dependency_order_visits_shared_upstream_once(registry, ran):
    install(registry, ran, "a")
    install(registry, ran, "b", ["a"])
    install(registry, ran, "c", ["a"])
    install(registry, ran, "d", ["b", "c"])
    order = orchestrator.dependency_order("d")
    assert sorted(order) == ["a", "b", "c"]
    assert order[0] == "a"


def test_missing_upstreams_run_first_in_topological_order(
    db, registry, reading, llm, ran, enqueued
):
    install(registry, ran, "a")
    install(registry, ran, "b", ["a"])
    install(registry, ran, "c", ["b"])

    run = run_now(db, llm, "c")

    assert run.status == "succeeded", run.error
    assert order_of(ran) == ["a", "b", "c"]
    # every agent in the chain now has materialized output
    for agent_id in ("a", "b", "c"):
        assert orchestrator.latest_output_run(db, agent_id) is not None


def test_diamond_runs_shared_upstream_once(db, registry, reading, llm, ran, enqueued):
    install(registry, ran, "a")
    install(registry, ran, "b", ["a"])
    install(registry, ran, "c", ["a"])
    install(registry, ran, "d", ["b", "c"])

    run_now(db, llm, "d")

    assert order_of(ran).count("a") == 1
    assert order_of(ran)[-1] == "d"


def test_downstream_receives_verified_upstream_payloads(
    db, registry, reading, llm, ran, enqueued
):
    install(registry, ran, "a")
    install(registry, ran, "b", ["a"])

    run_now(db, llm, "b")

    _, upstream = ran[-1]
    assert list(upstream) == ["a"]
    assert upstream["a"][0]["heading"] == "a"
    assert upstream["a"][0]["source_refs"][0]["resource_item_id"] == (
        reading.items[0].id
    )


def test_dropped_upstream_items_are_not_passed_downstream(
    db, registry, reading, ran, enqueued
):
    install(registry, ran, "a")
    install(registry, ran, "b", ["a"])
    # a's single item fails verification twice (dropped); b's passes
    llm = FakeLlm(
        {
            "_JudgeResponse": [
                {"supported": False, "reason": "no"},
                {"supported": False, "reason": "still no"},
                {"supported": True, "reason": "ok"},
            ]
        }
    )

    run_now(db, llm, "b")

    _, upstream = ran[-1]
    assert upstream == {"a": []}


def test_fresh_upstream_is_reused_not_rerun(db, registry, reading, llm, ran, enqueued):
    install(registry, ran, "a")
    install(registry, ran, "b", ["a"])
    run_now(db, llm, "a")
    a_run = orchestrator.latest_output_run(db, "a")

    run_now(db, llm, "b", force=True)

    assert order_of(ran) == ["a", "b"]
    b_run = orchestrator.latest_output_run(db, "b")
    expected = orchestrator.compute_fingerprint(
        registry.get("b").manifest,
        orchestrator.resolve_resources(db, registry.get("b").manifest),
        {"a": a_run.id},
        None,
    )
    assert b_run.input_fingerprint == expected


# ── Optionality ─────────────────────────────────────────────────────────────


def test_uninstalled_upstream_resolves_to_no_output(
    db, registry, reading, llm, ran, enqueued
):
    install(registry, ran, "b", ["not_installed"])

    run = run_now(db, llm, "b")

    assert run.status == "succeeded", run.error
    assert ran == [("b", {"not_installed": []})]
    assert orchestrator.dependency_order("b") == []


# ── Cycles ──────────────────────────────────────────────────────────────────


def test_cycle_is_rejected_with_a_clear_error(registry, ran):
    install(registry, ran, "a", ["c"])
    install(registry, ran, "b", ["a"])
    install(registry, ran, "c", ["b"])

    with pytest.raises(orchestrator.DependencyCycleError) as exc:
        orchestrator.dependency_order("c")
    message = str(exc.value)
    assert "cycle" in message
    assert "a -> c -> b -> a" in message or "c -> b -> a -> c" in message


def test_self_dependency_is_a_cycle(registry, ran):
    install(registry, ran, "a", ["a"])
    with pytest.raises(orchestrator.DependencyCycleError, match="a -> a"):
        orchestrator.dependency_order("a")


def test_cycle_upstream_of_the_requested_agent_is_rejected(registry, ran):
    install(registry, ran, "a", ["b"])
    install(registry, ran, "b", ["a"])
    install(registry, ran, "c", ["a"])
    with pytest.raises(orchestrator.DependencyCycleError):
        orchestrator.dependency_order("c")


def test_request_run_rejects_a_cycle_without_queueing(
    db, registry, reading, ran, enqueued
):
    install(registry, ran, "a", ["b"])
    install(registry, ran, "b", ["a"])

    with pytest.raises(orchestrator.DependencyCycleError):
        orchestrator.request_run(db, "a", trigger="on_demand")
    assert enqueued == []
    assert ran == []


def test_cyclic_run_fails_cleanly_and_never_hangs(
    db, registry, reading, llm, ran, enqueued
):
    install(registry, ran, "a", ["b"])
    install(registry, ran, "b", ["a"])
    # a run row that was queued before the cycle existed (e.g. a stale job)
    run = AgentRun(agent_id="a", status="queued", trigger="on_demand")
    db.add(run)
    db.commit()

    run = orchestrator.execute_run(db, llm, run.id)

    assert run.status == "failed"
    assert "cycle" in run.error
    assert ran == []


def test_cycle_makes_agents_stale_not_crash_the_dashboard(db, registry, ran):
    install(registry, ran, "a", ["b"])
    install(registry, ran, "b", ["a"])
    assert orchestrator.is_stale(db, "a") is True


def test_resource_change_event_skips_cyclic_agents(
    db, registry, reading, ran, enqueued
):
    install(registry, ran, "a", ["b"], trigger="on_resource_change")
    install(registry, ran, "b", ["a"], trigger="on_resource_change")
    install(registry, ran, "ok", trigger="on_resource_change")

    runs = orchestrator.resource_change_event(db, {"reading"})

    test_agents = {"a", "b", "ok"}
    assert [r.agent_id for r in runs if r.agent_id in test_agents] == ["ok"]


# ── Upstream failure ────────────────────────────────────────────────────────


def test_failed_upstream_fails_downstream_with_clear_error(
    db, registry, reading, llm, ran, enqueued
):
    install(registry, ran, "a", fail=True)
    install(registry, ran, "b", ["a"])

    run = run_now(db, llm, "b")

    assert run.status == "failed"
    assert "upstream 'a'" in run.error
    assert order_of(ran) == ["a"]


# ── Staleness and caching through a chain ───────────────────────────────────


def _edit_reading(db, reading, text):
    item = reading.items[0]
    item.content_text = text
    item.content_hash = content_hash(text)
    db.commit()


def test_unchanged_chain_is_served_from_cache(
    db, registry, reading, llm, ran, enqueued
):
    install(registry, ran, "a")
    install(registry, ran, "b", ["a"])
    install(registry, ran, "c", ["b"])
    first = run_now(db, llm, "c")

    for agent_id in ("a", "b", "c"):
        assert orchestrator.is_stale(db, agent_id) is False
    again = orchestrator.request_run(db, "c", trigger="on_demand")

    assert again.from_cache is True
    assert again.reused_run_id == first.id


def test_upstream_change_makes_the_whole_chain_stale(
    db, registry, reading, llm, ran, enqueued
):
    install(registry, ran, "a")
    install(registry, ran, "b", ["a"])
    install(registry, ran, "c", ["b"])
    run_now(db, llm, "c")

    # No resource changes: a forced re-run of `a` alone gives it new output
    # (a new run id), so the upstream chain is the only staleness signal.
    run_now(db, llm, "a", force=True)

    assert orchestrator.is_stale(db, "a") is False
    assert orchestrator.is_stale(db, "b") is True
    assert orchestrator.is_stale(db, "c") is True  # transitively
    again = orchestrator.request_run(db, "c", trigger="on_demand")
    assert again.from_cache is False


def test_stale_upstream_reruns_before_downstream(
    db, registry, reading, llm, ran, enqueued
):
    install(registry, ran, "a")
    install(registry, ran, "b", ["a"])
    install(registry, ran, "c", ["b"])
    run_now(db, llm, "c")
    ran.clear()

    _edit_reading(db, reading, READING_TEXT + " Cycles have no such order.")
    run = run_now(db, llm, "c")

    assert run.status == "succeeded", run.error
    assert order_of(ran) == ["a", "b", "c"]
    # c consumed the NEW b output, which consumed the NEW a output
    a_run = orchestrator.latest_output_run(db, "a")
    b_run = orchestrator.latest_output_run(db, "b")
    b_manifest = registry.get("b").manifest
    assert b_run.input_fingerprint == orchestrator.compute_fingerprint(
        b_manifest,
        orchestrator.resolve_resources(db, b_manifest),
        {"a": a_run.id},
        None,
    )
    for agent_id in ("a", "b", "c"):
        assert orchestrator.is_stale(db, agent_id) is False


# ── on_upstream_update propagation ──────────────────────────────────────────


def test_new_upstream_output_enqueues_on_upstream_update_dependents(
    db, registry, reading, llm, ran, enqueued
):
    install(registry, ran, "a")
    install(registry, ran, "b", ["a"], trigger="on_upstream_update")
    install(registry, ran, "c", ["a"])  # on_demand: never auto-triggered

    run_now(db, llm, "a")

    triggered = db.query(AgentRun).filter(AgentRun.trigger == "upstream_update").all()
    assert [r.agent_id for r in triggered] == ["b"]
    assert triggered[0].status == "queued"
    assert ("agents", "run_agent_job", (triggered[0].id,)) in enqueued


def test_propagation_continues_down_a_chain(db, registry, reading, llm, ran, enqueued):
    install(registry, ran, "a")
    install(registry, ran, "b", ["a"], trigger="on_upstream_update")
    install(registry, ran, "c", ["b"], trigger="on_upstream_update")

    run_now(db, llm, "a")
    b_run = db.query(AgentRun).filter_by(agent_id="b").one()
    orchestrator.execute_run(db, llm, b_run.id)

    c_runs = db.query(AgentRun).filter_by(agent_id="c").all()
    assert [r.trigger for r in c_runs] == ["upstream_update"]


def test_cache_hit_does_not_propagate(db, registry, reading, llm, ran, enqueued):
    install(registry, ran, "a")
    install(registry, ran, "b", ["a"], trigger="on_upstream_update")
    run_now(db, llm, "a")
    b_run = db.query(AgentRun).filter_by(agent_id="b").one()
    orchestrator.execute_run(db, llm, b_run.id)
    queued_before = len(enqueued)

    hit = orchestrator.request_run(db, "a", trigger="on_demand")

    assert hit.from_cache is True
    assert len(enqueued) == queued_before


def test_inline_upstream_run_does_not_requeue_the_running_dependent(
    db, registry, reading, llm, ran, enqueued
):
    install(registry, ran, "a")
    install(registry, ran, "b", ["a"], trigger="on_upstream_update")

    run_now(db, llm, "b")  # a is missing, so it runs inline first

    assert order_of(ran) == ["a", "b"]
    assert db.query(AgentRun).filter_by(agent_id="b").count() == 1
