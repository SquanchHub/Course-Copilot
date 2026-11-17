"""Course Copilot as an MCP server, so any MCP client can use it.

Any MCP client (the MCP Inspector, an IDE, another agent) can ask Course
Copilot "what's due this week?" the same way it calls its own tools. The
server runs locally over stdio, inside the backend container, started by
the client on demand:

    docker compose exec -T backend python -m app.mcp_server

stdio means the protocol owns this process's stdout: never print() here.
Logging goes to stderr.

It reads through the same models and helpers as the API
(`latest_output_run`, the verified-only filter, the agent registry), so an
MCP client sees exactly what the UI shows. Least privilege:

- every tool is read-only except `request_quiz`, which only queues an
  on_demand quiz run, the same as the Quiz page;
- only VERIFIED output items leave this process. Nothing here reads the
  `credentials` table, the SecretStore, or a repo clone on disk, so no
  tool or resource can return a credential, the PAT, or raw repo files.
"""

import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ResourceError, ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.orchestrator import (
    DependencyCycleError,
    latest_output_run,
    request_run,
)
from app.core.registry import get_registry
from app.models import ResourceItem

logger = logging.getLogger("app.mcp_server")

DEADLINE_AGENT_ID = "deadline_agent"
QUIZ_AGENT_ID = "quiz_agent"
MAX_QUIZ_TEXT = 2000

mcp = MCPServer(
    "course-copilot",
    instructions=(
        "Course Copilot is a study assistant for one course. Its agents turn "
        "course resources into grounded output; every item returned here passed "
        "a grounding check and cites its source."
    ),
)

_READ_ONLY = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True
)
_QUEUES_A_RUN = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=False,
)


class Citation(BaseModel):
    resource_item_id: int | None
    source_title: str | None
    excerpt: str | None


class Deadline(BaseModel):
    date: str | None
    title: str | None
    description: str | None
    citations: list[Citation]


class AgentOutputItem(BaseModel):
    archetype: str
    position: int
    payload: dict
    verification_status: str


class AgentOutput(BaseModel):
    agent_id: str
    run_id: int | None
    finished_at: str | None
    items: list[AgentOutputItem]


class QuizRun(BaseModel):
    run_id: int
    status: str
    from_cache: bool


@contextmanager
def _session() -> Iterator[Session]:
    """A database session for one tool call (tests swap this out)."""
    from app.database import SessionLocal

    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _today() -> date:
    return date.today()


def _known_agent_ids() -> list[str]:
    return sorted(a.manifest.agent_id for a in get_registry().all())


def _require_agent(agent_id: str) -> None:
    try:
        get_registry().get(agent_id)
    except KeyError:
        known = ", ".join(_known_agent_ids()) or "none"
        raise ToolError(
            f"Unknown agent_id {agent_id!r}. Registered agents: {known}."
        ) from None


def _verified_output(db: Session, agent_id: str) -> AgentOutput:
    """The latest verified output of one agent, shaped like the API's."""
    run = latest_output_run(db, agent_id)
    if run is None:
        return AgentOutput(agent_id=agent_id, run_id=None, finished_at=None, items=[])
    items = [
        AgentOutputItem(
            archetype=item.archetype,
            position=item.position,
            payload=item.payload,
            verification_status=item.verification_status,
        )
        for item in sorted(run.items, key=lambda i: i.position)
        if item.verification_status == "verified"
    ]
    return AgentOutput(
        agent_id=agent_id,
        run_id=run.id,
        finished_at=run.finished_at.isoformat() if run.finished_at else None,
        items=items,
    )


def _citations(db: Session, payload: dict) -> list[Citation]:
    citations = []
    for ref in payload.get("source_refs", []):
        item_id = ref.get("resource_item_id")
        item = db.get(ResourceItem, item_id) if item_id is not None else None
        citations.append(
            Citation(
                resource_item_id=item_id,
                source_title=item.title if item is not None else None,
                excerpt=ref.get("excerpt"),
            )
        )
    return citations


def _parse_date(value: object) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


@mcp.tool(annotations=_READ_ONLY)
def list_deadlines() -> list[Deadline]:
    """List upcoming course deadlines, soonest first.

    Reads the Deadline agent's latest verified output; it does not start a
    run. Each deadline has its date (YYYY-MM-DD), title, description, and
    the citations (source title and excerpt) that support it. Deadlines
    before today are left out. Returns an empty list if the Deadline agent
    has not produced output yet.
    """
    today = _today()
    with _session() as db:
        output = _verified_output(db, DEADLINE_AGENT_ID)
        rows = []
        for item in output.items:
            payload = item.payload
            due = _parse_date(payload.get("date"))
            if due is not None and due < today:
                continue
            rows.append(
                Deadline(
                    date=payload.get("date"),
                    title=payload.get("title"),
                    description=payload.get("description"),
                    citations=_citations(db, payload),
                )
            )
    rows.sort(key=lambda r: (_parse_date(r.date) or date.max, r.title or ""))
    return rows


@mcp.tool(annotations=_READ_ONLY)
def get_agent_output(agent_id: str) -> AgentOutput:
    """Get the latest verified output items of one Course Copilot agent.

    Read-only; it does not start a run. `agent_id` is a registered agent
    such as "deadline_agent" or "concept_coverage_agent"; an unknown id is
    an error that lists the registered ids. Each item has its archetype and
    payload, and every payload carries `source_refs` citing its evidence.
    Items that failed verification are never included. `run_id` is null if
    the agent has not produced output yet.
    """
    _require_agent(agent_id)
    with _session() as db:
        return _verified_output(db, agent_id)


@mcp.tool(annotations=_QUEUES_A_RUN)
def request_quiz(text: str) -> QuizRun:
    """Start a quiz run from a free-text request, as the Quiz page does.

    `text` is the request in plain words, for example "Quiz me on unit 1
    with 10 multiple choice questions". This queues an on_demand run of the
    Quiz agent and returns its `run_id` and `status` ("queued", or
    "succeeded" when an identical earlier request is served from cache).
    The questions appear later in get_agent_output("quiz_agent").
    """
    text = text.strip()
    if not text:
        raise ToolError("text is empty: describe the quiz you want.")
    if len(text) > MAX_QUIZ_TEXT:
        raise ToolError(f"text is too long (max {MAX_QUIZ_TEXT} characters).")
    try:
        get_registry().get(QUIZ_AGENT_ID)
    except KeyError:
        raise ToolError(
            f"The Quiz agent ({QUIZ_AGENT_ID!r}) is not installed, so no quiz "
            "can be started."
        ) from None
    with _session() as db:
        try:
            run = request_run(
                db, QUIZ_AGENT_ID, trigger="on_demand", request={"text": text}
            )
        except DependencyCycleError as exc:
            raise ToolError(f"The quiz cannot run: {exc}") from None
        logger.info("request_quiz queued run %s (status %s)", run.id, run.status)
        return QuizRun(run_id=run.id, status=run.status, from_cache=run.from_cache)


@mcp.resource(
    "copilot://agents/{agent_id}/output",
    name="agent_output",
    description=(
        "The latest verified output of one Course Copilot agent, as JSON "
        "(same content as the get_agent_output tool)."
    ),
    mime_type="application/json",
)
def agent_output_resource(agent_id: str) -> str:
    try:
        _require_agent(agent_id)
    except ToolError as exc:
        raise ResourceError(str(exc)) from None
    with _session() as db:
        return _verified_output(db, agent_id).model_dump_json()


def main() -> None:
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    mcp.run()


if __name__ == "__main__":
    main()
