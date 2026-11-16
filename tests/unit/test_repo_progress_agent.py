"""Repo Progress uses observed tool results as its cited evidence."""

import json

import pytest

from app.agents import repo_progress_agent as agent
from app.core.llm import BoundLlm, FunctionCall, ToolTurn
from app.core.manifest import AgentContext, ResourceItemView
from app.models import AgentRun, Resource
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
    for item in items:
        if item.kind == "repo" and db.get(Resource, item.resource_id) is None:
            db.add(Resource(id=item.resource_id, kind="repo", locator=item.locator))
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
    monkeypatch.setattr(
        agent, "refresh_resource_repo", lambda llm, resource_id: tmp_path
    )
    final = json.dumps(
        {
            "assignments": [
                {
                    "label": "P4",
                    "detail": "The README lists implemented parts.",
                    "state": "on_track",
                    "evidence_steps": [1],
                }
            ]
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
    ctx, _ = make_context(db, [view()], [])
    db.delete(db.get(Resource, 5))
    db.commit()
    with pytest.raises(ValueError, match="Re-ingest"):
        agent.run(ctx)


def test_no_project_repositories_needs_no_model(db):
    ctx, llm = make_context(db, [], [])
    assert agent.run(ctx) == []
    assert llm.calls == []


def test_agent_rejects_unsupported_evidence(db, tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(
        agent, "refresh_resource_repo", lambda llm, resource_id: tmp_path
    )
    final = json.dumps(
        {
            "assignments": [
                {
                    "label": "P4",
                    "detail": "complete",
                    "state": "on_track",
                    "evidence_steps": [1],
                }
            ]
        }
    )
    ctx, _ = make_context(db, [view()], [turn(text=final)])
    with pytest.raises(ValueError, match="missing or unsuccessful"):
        agent.run(ctx)


def test_run_lifecycle_verifies_and_serves_progress_and_trace(
    db, tmp_path, monkeypatch, registry, enqueued
):
    from fastapi.testclient import TestClient
    from app.core import orchestrator
    from app.database import get_db
    from app.main import app
    from tests.conftest import make_resource

    (tmp_path / ".git").mkdir()
    (tmp_path / "README.md").write_text("Project implementation underway")
    monkeypatch.setattr(
        agent, "refresh_resource_repo", lambda llm, resource_id: tmp_path
    )
    resource = make_resource(
        db,
        kind="repo",
        locator="https://gitlab.com/team/project.git",
        items=[
            {
                "path": "README.md",
                "content": "Project implementation underway",
                "tags": ["project-code"],
            }
        ],
    )
    schedule = make_resource(
        db,
        kind="url",
        locator="https://example.edu/schedule",
        items=[{"content": "Project due November 17.", "tags": ["schedule"]}],
    )
    answer = json.dumps(
        {
            "assignments": [
                {
                    "label": "Project",
                    "detail": "Implementation is underway.",
                    "state": "on_track",
                    "evidence_steps": [1],
                }
            ]
        }
    )
    llm = FakeLlm(
        {
            "_JudgeResponse": {"supported": True, "reason": "supported"},
            "_Deadlines": {
                "deadlines": [
                    {
                        "date": "2026-11-17",
                        "title": "Project due",
                        "description": "Project due November 17.",
                        "source_refs": [
                            {
                                "resource_item_id": schedule.items[0].id,
                                "excerpt": "Project due November 17.",
                            }
                        ],
                    }
                ]
            },
        },
        tool_turns=[
            turn([FunctionCall("read_file", {"path": "README.md"})]),
            turn(text=answer),
        ],
    )
    run = orchestrator.request_run(db, agent.MANIFEST.agent_id, "on_demand", force=True)
    orchestrator.execute_run(db, llm, run.id)
    assert run.status == "succeeded", run.error
    assert (
        db.query(AgentRun)
        .filter_by(agent_id="deadline_agent", status="succeeded")
        .count()
        == 1
    )
    app.dependency_overrides[get_db] = lambda: db
    try:
        with TestClient(app) as client:
            result = client.get(f"/api/agents/{agent.MANIFEST.agent_id}/output").json()
            trace = client.get(f"/api/runs/{run.id}/tool-calls").json()
        assert (
            result["items"][0]["payload"]["source_refs"][0]["resource_item_id"]
            == resource.items[0].id
        )
        assert (
            result["items"][0]["payload"]["source_refs"][1]["resource_item_id"]
            == schedule.items[0].id
        )
        assert trace[0]["name"] == "read_file" and trace[0]["status"] == "ok"
    finally:
        app.dependency_overrides.clear()


def test_multiple_repos_and_assignments_use_distinct_trace_steps(
    db, tmp_path, monkeypatch
):
    (tmp_path / "README.md").write_text("project work")
    calls = []

    def fetch(llm, resource_id):
        calls.append(resource_id)
        return tmp_path

    monkeypatch.setattr(agent, "refresh_resource_repo", fetch)

    def answer(labels, step):
        return json.dumps(
            {
                "assignments": [
                    {
                        "label": label,
                        "detail": "work found",
                        "state": "on_track",
                        "evidence_steps": [step],
                    }
                    for label in labels
                ]
            }
        )

    ctx, llm = make_context(
        db,
        [
            view(),
            view(item_id=2, resource_id=6, locator="https://gitlab.com/x/other.git"),
        ],
        [
            turn([FunctionCall("read_file", {"path": "README.md"})]),
            turn(text=answer(["Assignment 1", "Assignment 2"], 1)),
            turn([FunctionCall("read_file", {"path": "README.md"})]),
            turn(text=answer(["Assignment 3"], 2)),
        ],
    )
    output = agent.run(ctx)
    assert [item["label"] for item in output] == [
        "Assignment 1",
        "Assignment 2",
        "Assignment 3",
    ]
    assert len(calls) == 2
    assert output[-1]["source_refs"][0]["evidence"]["tool_calls"][0]["step"] == 2
    assert llm.calls[-1]["messages"][-1]["response"]["step"] == 2


def test_empty_assignments_and_deadline_citations(db, tmp_path, monkeypatch):
    (tmp_path / "README.md").write_text("progress")
    monkeypatch.setattr(
        agent, "refresh_resource_repo", lambda llm, resource_id: tmp_path
    )
    ctx, _ = make_context(db, [view()], [turn(text=json.dumps({"assignments": []}))])
    assert agent.run(ctx) == []
    answer = json.dumps(
        {
            "assignments": [
                {
                    "label": "P4",
                    "detail": "Work underway",
                    "state": "on_track",
                    "evidence_steps": [1],
                }
            ]
        }
    )
    ctx, _ = make_context(
        db,
        [view()],
        [turn([FunctionCall("read_file", {"path": "README.md"})]), turn(text=answer)],
    )
    ctx.upstream["deadline_agent"] = [
        {
            "title": "P4",
            "date": "2026-11-17",
            "source_refs": [{"resource_item_id": 9, "excerpt": "P4 due Nov 17"}],
        }
    ]
    refs = agent.run(ctx)[0]["source_refs"]
    assert refs[1] == {"resource_item_id": 9, "excerpt": "P4 due Nov 17"}


def test_refresh_uses_stored_credential_reference(db, tmp_path, monkeypatch):
    from app.core.ingestion import repo_fetch

    db.add(
        Resource(
            id=5,
            kind="repo",
            locator="https://gitlab.com/team/private.git",
            credential_ref="gitlab-pat",
        )
    )
    db.commit()
    seen = []

    def clone(session, locator, credential_ref):
        seen.append((locator, credential_ref))
        return tmp_path

    monkeypatch.setattr(repo_fetch, "clone_or_pull", clone)
    ctx, _ = make_context(db, [view()], [])
    assert repo_fetch.refresh_resource_repo(ctx.llm, 5) == tmp_path
    assert seen == [("https://gitlab.com/team/private.git", "gitlab-pat")]
