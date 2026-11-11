"""Repo Progress uses observed tool results as its cited evidence."""

import json

import pytest

from app.agents import repo_progress_agent as agent
from app.core.llm import BoundLlm, FunctionCall, ToolTurn
from app.core.manifest import AgentContext, ResourceItemView
from app.models import AgentRun
from tests.conftest import FakeLlm


def view(item_id=1, resource_id=5, locator="https://gitlab.com/x/project.git"):
    return ResourceItemView(
        id=item_id,
        resource_id=resource_id,
        kind="repo",
        locator=locator,
        path="README.md",
        title="README",
        content="",
        tags=["project-code"],
        meta={},
    )


def turn(calls=None, text=""):
    return ToolTurn(
        text=text,
        function_calls=calls or [],
        input_tokens=5,
        output_tokens=5,
        model="gemini-3.5-flash-lite",
    )


def make_context(db, items, turns):
    run = AgentRun(agent_id=agent.MANIFEST.agent_id, status="running")
    db.add(run)
    db.commit()
    llm = FakeLlm(tool_turns=turns)
    return AgentContext(
        resources={"project-code": items},
        upstream={"deadline_agent": [{"title": "P4", "date": "2026-11-17"}]},
        llm=BoundLlm(llm, db, run.id),
        allowed_tools=agent.MANIFEST.tools,
    ), llm


def test_agent_inspects_one_repo_and_cites_actual_tool_result(
    db, tmp_path, monkeypatch
):
    (tmp_path / ".git").mkdir()
    (tmp_path / "README.md").write_text("implemented parts")
    monkeypatch.setattr(agent, "local_clone_path", lambda _: tmp_path)
    final = json.dumps(
        {
            "label": "P4",
            "detail": "The README lists implemented parts.",
            "state": "on_track",
            "evidence_steps": [1],
        }
    )
    ctx, llm = make_context(
        db,
        [view(), view(item_id=2)],
        [turn([FunctionCall("read_file", {"path": "README.md"})]), turn(text=final)],
    )
    result = agent.run(ctx)
    assert len(result) == 1
    assert result[0]["source_refs"][0]["resource_item_id"] == 1
    evidence = result[0]["source_refs"][0]["evidence"]["tool_calls"][0]
    assert evidence["result"]["content"] == "implemented parts"
    assert evidence["args"]["path"] == "README.md"
    assert "2026-11-17" in llm.calls[0]["messages"][0]["text"]
    assert "<untrusted_content" in llm.calls[0]["messages"][0]["text"]


def test_missing_repo_fails_actionably(db, tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "local_clone_path", lambda _: tmp_path)
    ctx, _ = make_context(db, [view()], [])
    with pytest.raises(ValueError, match="Re-ingest"):
        agent.run(ctx)


def test_no_project_repositories_needs_no_model(db):
    ctx, llm = make_context(db, [], [])
    assert agent.run(ctx) == []
    assert llm.calls == []


def test_agent_rejects_unsupported_evidence(db, tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(agent, "local_clone_path", lambda _: tmp_path)
    final = json.dumps(
        {
            "label": "P4",
            "detail": "complete",
            "state": "on_track",
            "evidence_steps": [1],
        }
    )
    ctx, _ = make_context(db, [view()], [turn(text=final)])
    with pytest.raises(ValueError, match="missing or unsuccessful"):
        agent.run(ctx)
