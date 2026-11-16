"""Tool calling: the LLM plumbing, tool declarations and trace endpoint ship working.

Containment (resolve_inside, wrap_untrusted, run_tool_loop) is student work and
is exercised by the team's own tests and by grading."""

import subprocess

import pytest

from app.core.llm import FunctionCall, ToolTurn
from app.core.manifest import AgentManifest
from app.core.tools import KNOWN_TOOLS, ToolRefused, repo_tools, resolve_inside
from app.models import AgentRun, LlmCall, ToolCall
from tests.conftest import FakeLlm


@pytest.mark.parametrize("relative", ["", ".", "src/../README.md", "src/new.py"])
def test_resolve_inside_accepts_repo_paths(tmp_path, relative):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "src").mkdir()
    assert resolve_inside(root, relative) == (root / relative).resolve()
    assert not (root / "src/new.py").exists()


@pytest.mark.parametrize(
    "relative",
    [
        "/etc/passwd",
        "C:/Windows/win.ini",
        "C:secret.txt",
        r"\Windows\win.ini",
        r"\\server\share\secret.txt",
        "../outside.txt",
        "src/../../outside.txt",
        "../repo/README.md",
        ".git",
        ".git/config",
        "src/../.git/config",
        "src/.git/config",
        ".GIT/config",
        "bad\x00path",
    ],
)
def test_resolve_inside_refuses_unsafe_paths(tmp_path, relative):
    root = tmp_path / "repo"
    root.mkdir()
    with pytest.raises(ToolRefused):
        resolve_inside(root, relative)


def _symlink(link, target):
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        # Directory junctions exercise resolution without Windows symlink privileges.
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            check=True,
        )


@pytest.mark.parametrize("target_name", ["outside", "repo/.git"])
def test_resolve_inside_refuses_symlink_escape_and_metadata(tmp_path, target_name):
    root = tmp_path / "repo"
    root.mkdir()
    target = tmp_path / target_name
    target.mkdir()
    (target / "secret.txt").write_text("secret")
    _symlink(root / "link", target)
    with pytest.raises(ToolRefused):
        resolve_inside(root, "link/secret.txt")


def test_resolve_inside_allows_symlinks_to_course_content(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "notes").mkdir()
    notes = root / "notes/lecture.txt"
    notes.write_text("course notes")
    _symlink(root / "link", root / "notes")
    assert resolve_inside(root, "link/lecture.txt") == notes.resolve()


def test_repo_path_tools_enforce_confinement(tmp_path):
    (tmp_path / "README.md").write_text("course notes")
    tools = {tool.name: tool for tool in repo_tools(tmp_path)}
    assert tools["read_file"].handler({"path": "README.md"}) == {
        "path": "README.md",
        "content": "course notes",
        "truncated": False,
    }
    assert tools["list_files"].handler({})["files"] == ["README.md"]
    for name in ("read_file", "list_files"):
        for path in ("../outside", ".git/config"):
            with pytest.raises(ToolRefused):
                tools[name].handler({"path": path})


def test_repo_tools_declare_only_what_the_model_needs(tmp_path):
    tools = repo_tools(tmp_path)
    assert {t.name for t in tools} == KNOWN_TOOLS
    for tool in tools:
        assert set(tool.declaration()) == {"name", "description", "parameters"}
        assert tool.parameters["type"] == "object"
        assert not tool.changes_state


def test_manifest_tools_must_be_known():
    base = dict(
        agent_id="a",
        display_name="A",
        description="d",
        required_resource_tags=["project-code"],
        output_archetype="status_item",
        trigger="on_demand",
        cacheable=False,
        dashboard_widget=False,
    )
    assert AgentManifest(**base).tools == []
    assert AgentManifest(**base, tools=["read_file"]).tools == ["read_file"]
    with pytest.raises(ValueError, match="unknown tools"):
        AgentManifest(**base, tools=["delete_repo"])


def test_generate_with_tools_logs_cost_and_returns_calls(db):
    turn = ToolTurn(
        text="",
        function_calls=[FunctionCall(name="read_file", args={"path": "README.md"})],
        input_tokens=120,
        output_tokens=30,
        model="gemini-3.5-flash-lite",
    )
    llm = FakeLlm(tool_turns=[turn])
    got = llm.generate_with_tools(
        db,
        purpose="generation",
        messages=[{"role": "user", "text": "hi"}],
        tools=[t.declaration() for t in repo_tools(".")],
    )
    assert got.function_calls[0].name == "read_file"
    row = db.query(LlmCall).one()
    assert (row.input_tokens, row.output_tokens) == (120, 30)
    assert row.cost_usd > 0


def test_tool_call_trace_endpoint(db, enqueued, registry):
    from fastapi.testclient import TestClient

    from app.database import get_db
    from app.main import app

    run = AgentRun(agent_id="probe", status="succeeded")
    db.add(run)
    db.flush()
    db.add_all(
        [
            ToolCall(
                agent_run_id=run.id,
                step=2,
                name="read_file",
                args={"path": "../x"},
                status="refused",
                result_preview="escapes",
            ),
            ToolCall(
                agent_run_id=run.id,
                step=1,
                name="delete_repo",
                args={},
                status="not_allowed",
                result_preview="",
            ),
        ]
    )
    db.commit()
    app.dependency_overrides[get_db] = lambda: db
    try:
        with TestClient(app) as client:
            body = client.get(f"/api/runs/{run.id}/tool-calls").json()
            assert [c["name"] for c in body] == ["delete_repo", "read_file"]
            assert body[1]["status"] == "refused"
            assert client.get("/api/runs/999999/tool-calls").status_code == 404
    finally:
        app.dependency_overrides.clear()


def test_gemini_tool_call_preserves_thought_signature(monkeypatch):
    from types import SimpleNamespace
    from google.genai import types
    from app.core.llm import LlmClient, _to_sdk_contents

    part = types.Part(
        function_call=types.FunctionCall(name="read_file", args={"path": "README.md"}),
        thought_signature=b"opaque-signature",
    )
    response = SimpleNamespace(
        candidates=[SimpleNamespace(content=SimpleNamespace(parts=[part]))],
        usage_metadata=SimpleNamespace(
            prompt_token_count=1, candidates_token_count=1, thoughts_token_count=0
        ),
    )
    client = LlmClient()
    monkeypatch.setattr(
        client,
        "_get_client",
        lambda: SimpleNamespace(
            models=SimpleNamespace(generate_content=lambda **kwargs: response)
        ),
    )
    turn = client._call_api_tools("model", [{"role": "user", "text": "inspect"}], [])
    assert turn.function_calls[0].thought_signature == b"opaque-signature"
    contents = _to_sdk_contents(
        [{"role": "model", "function_calls": turn.function_calls}]
    )
    assert contents[0].parts[0].thought_signature == b"opaque-signature"
    assert contents[0].parts[0].function_call.args == {"path": "README.md"}
