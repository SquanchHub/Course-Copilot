"""The MCP server (T7), called in-process through the SDK's Client."""

import json
from contextlib import contextmanager
from datetime import date

import anyio
import pytest
from mcp import Client

from app import mcp_server
from app.models import AgentRun, OutputItem
from tests.conftest import make_resource


@pytest.fixture
def server(db, registry, monkeypatch):
    """The real MCP server, reading the test database."""

    @contextmanager
    def test_session():
        yield db

    monkeypatch.setattr(mcp_server, "_session", test_session)
    monkeypatch.setattr(mcp_server, "_today", lambda: date(2026, 11, 14))
    return mcp_server.mcp


def call(server, tool, args=None):
    async def go():
        async with Client(server) as client:
            return await client.call_tool(tool, args or {})

    return anyio.run(go)


def read(server, uri):
    async def go():
        async with Client(server) as client:
            return await client.read_resource(uri)

    return anyio.run(go)


def list_tools(server):
    async def go():
        async with Client(server) as client:
            return (await client.list_tools()).tools

    return anyio.run(go)


def _store_run(db, agent_id, archetype, items, *, from_cache=False, reused=None):
    """A succeeded run with (payload, verification_status) output items."""
    run = AgentRun(
        agent_id=agent_id,
        status="succeeded",
        trigger="on_demand",
        from_cache=from_cache,
        reused_run_id=reused,
    )
    db.add(run)
    db.flush()
    for position, (payload, status) in enumerate(items):
        db.add(
            OutputItem(
                agent_run_id=run.id,
                archetype=archetype,
                position=position,
                payload=payload,
                verification_status=status,
            )
        )
    db.commit()
    return run


def _deadline(item_id, day, title, excerpt):
    return {
        "date": day,
        "title": title,
        "description": f"{title} details",
        "source_refs": [{"resource_item_id": item_id, "excerpt": excerpt}],
    }


@pytest.fixture
def deadlines(db):
    resource = make_resource(
        db,
        locator="https://example.edu/schedule.html",
        items=[{"title": "Schedule", "content": "P3 due Nov 3. P4 due Nov 17."}],
    )
    item_id = resource.items[0].id
    return _store_run(
        db,
        "deadline_agent",
        "timeline_item",
        [
            (
                _deadline(item_id, "2026-12-15", "Final exam", "Final Dec 15"),
                "verified",
            ),
            (_deadline(item_id, "2026-11-17", "P4 due", "P4 due Nov 17"), "verified"),
            (_deadline(item_id, "2026-11-03", "P3 due", "P3 due Nov 3"), "verified"),
            (_deadline(item_id, "2026-11-20", "Made up", "not in source"), "dropped"),
        ],
    )


def test_list_deadlines_returns_upcoming_verified_items_with_citations(
    server, deadlines
):
    result = call(server, "list_deadlines")

    assert result.is_error is False
    rows = result.structured_content["result"]
    # past (P3) and dropped (Made up) items are excluded; soonest first
    assert [r["title"] for r in rows] == ["P4 due", "Final exam"]
    p4 = rows[0]
    assert p4["date"] == "2026-11-17"
    assert p4["citations"] == [
        {
            "resource_item_id": deadlines.items[0].payload["source_refs"][0][
                "resource_item_id"
            ],
            "source_title": "Schedule",
            "excerpt": "P4 due Nov 17",
        }
    ]


def test_list_deadlines_with_no_deadline_output_is_empty(server):
    result = call(server, "list_deadlines")
    assert result.is_error is False
    assert result.structured_content["result"] == []


def test_get_agent_output_returns_only_verified_items(server, deadlines):
    result = call(server, "get_agent_output", {"agent_id": "deadline_agent"})

    assert result.is_error is False
    body = result.structured_content
    assert body["agent_id"] == "deadline_agent"
    assert body["run_id"] == deadlines.id
    titles = [i["payload"]["title"] for i in body["items"]]
    assert titles == ["Final exam", "P4 due", "P3 due"]
    assert all(i["verification_status"] == "verified" for i in body["items"])


def test_get_agent_output_resolves_cache_hits_like_the_api(server, db, deadlines):
    _store_run(
        db, "deadline_agent", "timeline_item", [], from_cache=True, reused=deadlines.id
    )
    result = call(server, "get_agent_output", {"agent_id": "deadline_agent"})
    assert result.structured_content["run_id"] == deadlines.id
    assert len(result.structured_content["items"]) == 3


def test_get_agent_output_for_agent_that_never_ran(server):
    result = call(server, "get_agent_output", {"agent_id": "concept_coverage_agent"})
    assert result.is_error is False
    assert result.structured_content["run_id"] is None
    assert result.structured_content["items"] == []


def test_unknown_agent_id_is_a_clear_tool_error(server):
    result = call(server, "get_agent_output", {"agent_id": "nope"})

    assert result.is_error is True
    message = result.content[0].text
    assert "nope" in message
    assert "deadline_agent" in message  # tells the caller what does exist


def test_output_resource_matches_the_tool(server, deadlines):
    result = read(server, "copilot://agents/deadline_agent/output")

    body = json.loads(result.contents[0].text)
    assert body["run_id"] == deadlines.id
    assert [i["payload"]["title"] for i in body["items"]] == [
        "Final exam",
        "P4 due",
        "P3 due",
    ]


def test_output_resource_for_unknown_agent_is_an_error(server):
    from mcp.shared.exceptions import MCPError

    async def go():
        async with Client(server) as client:
            with pytest.raises(MCPError, match="Unknown agent_id 'nope'"):
                await client.read_resource("copilot://agents/nope/output")

    anyio.run(go)


def test_request_quiz_without_a_quiz_agent_is_a_clear_tool_error(
    server, registry, enqueued
):
    registry._agents.pop(mcp_server.QUIZ_AGENT_ID, None)
    result = call(server, "request_quiz", {"text": "quiz me on unit 1"})

    assert result.is_error is True
    assert "quiz" in result.content[0].text.lower()
    assert enqueued == []


def test_request_quiz_starts_an_on_demand_run(server, db, registry, enqueued):
    from app.core.manifest import AgentManifest
    from app.core.registry import RegisteredAgent

    manifest = AgentManifest(
        agent_id=mcp_server.QUIZ_AGENT_ID,
        display_name="Quiz",
        description="test stand-in",
        required_resource_tags=["reading"],
        output_archetype="qa_item",
        trigger="on_demand",
        cacheable=True,
        dashboard_widget=False,
    )
    registry._agents[manifest.agent_id] = RegisteredAgent(manifest, None)

    result = call(server, "request_quiz", {"text": "Quiz me on unit 1, 5 questions"})

    assert result.is_error is False
    body = result.structured_content
    assert body["status"] == "queued"
    run = db.get(AgentRun, body["run_id"])
    assert run.agent_id == mcp_server.QUIZ_AGENT_ID
    assert run.trigger == "on_demand"
    assert run.request_payload == {"text": "Quiz me on unit 1, 5 questions"}
    assert len(enqueued) == 1


def test_request_quiz_rejects_blank_text(server, enqueued):
    result = call(server, "request_quiz", {"text": "   "})
    assert result.is_error is True
    assert enqueued == []


def test_only_request_quiz_is_marked_as_writing(server):
    tools = {t.name: t for t in list_tools(server)}

    assert set(tools) == {"list_deadlines", "get_agent_output", "request_quiz"}
    for name in ("list_deadlines", "get_agent_output"):
        assert tools[name].annotations.read_only_hint is True
    assert tools["request_quiz"].annotations.read_only_hint is False
    assert all(t.description for t in tools.values())
