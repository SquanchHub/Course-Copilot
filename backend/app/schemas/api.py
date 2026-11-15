"""Pydantic schemas for the HTTP API."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ResourceCreate(BaseModel):
    kind: str  # file | url | repo
    locator: str
    title: str = ""
    credential_ref: str | None = None


class ResourceUpdate(BaseModel):
    title: str | None = None
    locator: str | None = None


class ItemTagsUpdate(BaseModel):
    tags: list[str]
    meta: dict | None = None


class BulkTagsUpdate(BaseModel):
    # Empty prefix means every item of the resource; otherwise all items at
    # or under this sub-path (e.g. a repo's "slides" folder).
    path_prefix: str = ""
    tags: list[str]


class ResourceItemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    path: str
    title: str
    tags: list[str]
    meta: dict
    content_preview: str = ""


class ResourceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    kind: str
    locator: str
    title: str
    discovered_from_id: int | None
    credential_ref: str | None
    ingest_status: str
    ingest_error: str | None
    created_at: datetime
    items: list[ResourceItemOut] = []


class RunRequest(BaseModel):
    payload: dict | None = None
    # Skip the cache and regenerate even if inputs are unchanged (the
    # explicit "run/check now" button semantics).
    force: bool = False


class OutputItemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    archetype: str
    position: int
    payload: dict
    verification_status: str
    verifier_note: str | None


class AgentRunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    agent_id: str
    status: str
    trigger: str
    from_cache: bool
    reused_run_id: int | None
    verification_summary: dict | None
    error: str | None
    created_at: datetime
    finished_at: datetime | None


class ManifestOut(BaseModel):
    agent_id: str
    display_name: str
    description: str
    required_resource_tags: list[str]
    optional_upstream_agents: list[str]
    output_archetype: str
    trigger: str
    cacheable: bool
    dashboard_widget: bool
    tools: list[str] = []


class ToolCallOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    step: int
    name: str
    args: dict
    status: str
    result_preview: str
    created_at: datetime


class AgentOut(BaseModel):
    manifest: ManifestOut
    latest_run: AgentRunOut | None
    stale: bool


class DashboardCard(BaseModel):
    manifest: ManifestOut
    run: AgentRunOut | None
    items: list[OutputItemOut] = []
    stale: bool


class SourceRefResolved(BaseModel):
    resource_item_id: int
    resource_id: int | None
    title: str | None
    locator: str | None


class CostByAgent(BaseModel):
    agent_id: str
    calls: int
    input_tokens: int
    output_tokens: int
    cost_usd: float


class CostSummary(BaseModel):
    total_cost_usd: float
    total_calls: int
    by_purpose: dict[str, float]
    by_agent: list[CostByAgent]
    runs_requested: int
    runs_from_cache: int


# ── Quiz (T6) ────────────────────────────────────────────────────────────────


class QuizRequest(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    # A fresh set of questions even if the same request was asked before.
    force: bool = False


class QuizQuestionOut(BaseModel):
    """A question as presented for answering: no answer, no citation yet."""

    output_item_id: int
    question: str
    choices: list[str]
    topic: str


class QuizRunOut(BaseModel):
    run: AgentRunOut
    # The run holding the questions (differs from run.id on a cache hit).
    output_run_id: int | None
    scope: str | None
    requested_count: int | None
    verified_count: int
    questions: list[QuizQuestionOut]


class QuizAttemptCreate(BaseModel):
    run_id: int
    # output_item_id -> chosen choice index (null/absent = unanswered)
    answers: dict[int, int | None]


class QuizAttemptQuestionOut(BaseModel):
    id: int
    question: str
    choices: list[str]
    correct_index: int
    student_answer_index: int | None
    is_correct: bool
    topic: str
    source_refs: list[dict]


class QuizAttemptOut(BaseModel):
    id: int
    raw_request: str
    resolved_scope: dict | None
    agent_run_id: int | None
    score: int | None
    total: int
    created_at: datetime
    completed_at: datetime | None
    questions: list[QuizAttemptQuestionOut]


class QuizAttemptSummary(BaseModel):
    id: int
    raw_request: str
    score: int | None
    total: int
    created_at: datetime


# ── Flashcards (T8) ──────────────────────────────────────────────────────────


class FlashcardRequest(BaseModel):
    # null: every lecture's material.
    lecture_number: int | None = None
    max_cards: int = Field(default=12, ge=1, le=25)
    # A fresh deck even if this lecture's material has not changed.
    force: bool = False


class FlashcardOut(BaseModel):
    # The output item to grade against; null for a due card whose deck has
    # since been regenerated without it.
    output_item_id: int | None
    card_key: str
    front: str
    back: str
    topic: str | None
    lecture_number: int | None
    source_refs: list[dict]
    # Review state; box/due_at are null for a card never reviewed.
    box: int | None
    review_count: int
    last_grade: str | None
    due_at: datetime | None
    is_due: bool


class FlashcardDeckOut(BaseModel):
    run: AgentRunOut
    # The run holding the cards (differs from run.id on a cache hit).
    output_run_id: int | None
    lecture_number: int | None
    requested_count: int
    verified_count: int
    dropped_count: int
    cards: list[FlashcardOut]


class FlashcardReviewCreate(BaseModel):
    output_item_id: int
    grade: Literal["again", "hard", "good", "easy"]
