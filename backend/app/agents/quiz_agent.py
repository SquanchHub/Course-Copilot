"""Quiz Agent (T6): an on-demand quiz from one free-text request.

Three steps, all inside the agent:

1. Parse. The free text ("Quiz me on unit 1 with 20 multiple choice
   questions") becomes {scope, count, format}. Parsing belongs to the agent,
   not the harness.
2. Resolve the scope. A named scope like "unit 1" means nothing on its own,
   so the model translates it into a lecture-number and/or date range using
   the upstream Deadline timeline and Concept Coverage topics. The range is
   then applied in code to each item's CURRENT `lecture_number` / `date`
   metadata, which the user can edit. Items with no such metadata can be
   picked by id.
3. Generate, check, regenerate. Questions are drawn only from the in-scope
   notes, slides and readings, and each cites its source with a verbatim
   excerpt. A cheap deterministic check (cited item in scope, excerpt really
   present, answer index valid, choices distinct) catches broken questions,
   and the agent asks once more for replacements. It never returns more than
   the requested count, and never pads: the harness's grounding verifier
   then drops anything unsupported, and the Quiz page reports how many of
   the requested questions were verified.

Each output item carries `topic` (what the quiz-attempt history aggregates
over) plus `requested_count` and `scope`, so the page can report the
requested-vs-verified count without any harness change.
"""

import re
from typing import Literal

from pydantic import BaseModel

from app.core.manifest import AgentContext, AgentManifest, ResourceItemView
from app.core.untrusted import UNTRUSTED_NOTICE, wrap_untrusted

MANIFEST = AgentManifest(
    agent_id="quiz_agent",
    display_name="Quiz",
    description=(
        "Builds a multiple-choice or true/false quiz from a free-text request, "
        "drawing every question from the notes, slides and readings in the "
        "requested scope and citing where it came from."
    ),
    required_resource_tags=["personal-notes", "slides", "reading"],
    optional_upstream_agents=["deadline_agent", "concept_coverage_agent"],
    output_archetype="qa_item",
    trigger="on_demand",
    cacheable=True,
    dashboard_widget=False,
)

DEFAULT_COUNT = 10
MAX_COUNT = 30
GENERATION_ROUNDS = 2  # first attempt + one regeneration for broken questions
ITEM_CHAR_LIMIT = 6_000
CATALOG_PREVIEW_CHARS = 160
TRUE_FALSE = ["True", "False"]
_ALL_SCOPES = {"", "all", "everything", "all content", "all material", "any"}


# ── LLM response schemas ─────────────────────────────────────────────────────


class _QuizRequest(BaseModel):
    scope: str
    count: int | None
    format: Literal["multiple_choice", "true_false"]


class _ScopeSelection(BaseModel):
    covers_everything: bool
    lecture_from: int | None
    lecture_to: int | None
    date_from: str | None
    date_to: str | None
    item_ids: list[int]
    explanation: str


class _SourceRef(BaseModel):
    resource_item_id: int
    excerpt: str


class _Question(BaseModel):
    question: str
    choices: list[str]
    correct_index: int
    topic: str
    source_ref: _SourceRef


class _Questions(BaseModel):
    questions: list[_Question]


# ── Prompts ──────────────────────────────────────────────────────────────────

_PARSE_PROMPT = """A student typed this request for a quiz:

{text}

Extract:
- scope: the part of the course to cover, in the student's words
  ("unit 1", "lectures 3-5", "recursion"). Use "all" if they name none.
- count: the number of questions asked for, or null if not stated.
- format: "true_false" only if they ask for true/false questions,
  otherwise "multiple_choice".
"""

_SCOPE_PROMPT = """A student asked for a quiz on: "{scope}"

Decide which course material that scope covers. Use the course timeline
and topic list to translate named units or topics into concrete lecture
numbers and/or dates.

COURSE TIMELINE (from the Deadline agent):
{timeline}

COURSE TOPICS (from Concept Coverage):
{topics}

AVAILABLE MATERIAL (id, title, lecture number, date, preview):
{catalog}

Answer with:
- covers_everything: true only if the scope means the whole course.
- lecture_from / lecture_to: the inclusive lecture-number range in scope,
  or null.
- date_from / date_to: the inclusive date range in scope (YYYY-MM-DD), or
  null.
- item_ids: ids of material WITHOUT a lecture number or date that clearly
  belongs to the scope by its title or preview. Leave it empty otherwise.
- explanation: one sentence on how you resolved the scope.
"""

_GENERATE_PROMPT = """Write {count} {format_text} quiz questions about "{scope}"
for a student, using ONLY the course material below.

Rules for every question:
- It must be answerable from the cited material alone.
- choices: {choice_rule}
- correct_index: the 0-based index of the correct choice.
- topic: a short topic name.{topic_hint}
- source_ref: the resource item id the question is drawn from, with a SHORT
  excerpt (at most 200 characters) copied VERBATIM from that item that
  establishes the correct answer.
{avoid}
{notice}

MATERIAL:
{materials}
"""


# ── Steps ────────────────────────────────────────────────────────────────────


def _request_text(ctx: AgentContext) -> str:
    text = str((ctx.request or {}).get("text", "")).strip()
    if not text:
        raise ValueError("quiz request is empty: send {'text': '<your request>'}")
    return text


def _parse_request(ctx: AgentContext, text: str) -> tuple[str, int, str]:
    parsed: _QuizRequest = ctx.llm.generate(
        _PARSE_PROMPT.format(text=text), response_schema=_QuizRequest
    ).parsed
    count = parsed.count if parsed.count and parsed.count > 0 else DEFAULT_COUNT
    return parsed.scope.strip() or "all", min(count, MAX_COUNT), parsed.format


def _candidates(ctx: AgentContext) -> list[ResourceItemView]:
    seen: dict[int, ResourceItemView] = {}
    for tag in MANIFEST.required_resource_tags:
        for item in ctx.resources.get(tag, []):
            if item.content.strip():
                seen.setdefault(item.id, item)
    return list(seen.values())


def _lecture_number(item: ResourceItemView) -> int | None:
    value = (item.meta or {}).get("lecture_number")
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _item_date(item: ResourceItemView) -> str | None:
    value = (item.meta or {}).get("date")
    if not value:
        return None
    match = re.match(r"\d{4}-\d{2}-\d{2}", str(value).strip())
    return match.group(0) if match else None


def _upstream_timeline(ctx: AgentContext) -> str:
    rows = [
        f"- {d.get('date')}: {d.get('title')} ({d.get('description', '')})"
        for d in ctx.upstream.get("deadline_agent", [])
    ]
    return "\n".join(rows) or "(none available)"


def _upstream_topics(ctx: AgentContext) -> list[str]:
    return [
        str(t.get("label"))
        for t in ctx.upstream.get("concept_coverage_agent", [])
        if t.get("label")
    ]


def _select(
    items: list[ResourceItemView], selection: _ScopeSelection
) -> list[ResourceItemView]:
    """Apply the model's range to each item's current metadata."""
    if selection.covers_everything:
        return items
    picked_ids = set(selection.item_ids)
    lo_lec, hi_lec = selection.lecture_from, selection.lecture_to
    lo_date, hi_date = selection.date_from, selection.date_to
    chosen = []
    for item in items:
        lecture = _lecture_number(item)
        day = _item_date(item)
        in_lectures = (
            lecture is not None
            and (lo_lec is not None or hi_lec is not None)
            and (lo_lec is None or lecture >= lo_lec)
            and (hi_lec is None or lecture <= hi_lec)
        )
        in_dates = (
            day is not None
            and (lo_date is not None or hi_date is not None)
            and (lo_date is None or day >= lo_date[:10])
            and (hi_date is None or day <= hi_date[:10])
        )
        if in_lectures or in_dates or item.id in picked_ids:
            chosen.append(item)
    return chosen


def _resolve_scope(
    ctx: AgentContext, scope: str, items: list[ResourceItemView]
) -> list[ResourceItemView]:
    if scope.lower() in _ALL_SCOPES:
        return items
    catalog = "\n".join(
        f"- id {i.id}: {i.title or i.path} | lecture {_lecture_number(i) or '-'} "
        f"| date {_item_date(i) or '-'} | "
        + " ".join(i.content[:CATALOG_PREVIEW_CHARS].split())
        for i in items
    )
    selection: _ScopeSelection = ctx.llm.generate(
        _SCOPE_PROMPT.format(
            scope=scope,
            timeline=_upstream_timeline(ctx),
            topics="\n".join(f"- {t}" for t in _upstream_topics(ctx))
            or "(none available)",
            catalog=wrap_untrusted(catalog, "material catalog"),
        ),
        response_schema=_ScopeSelection,
    ).parsed
    return _select(items, selection)


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text).lower().strip()


def _problem(q: _Question, by_id: dict[int, ResourceItemView], fmt: str) -> str | None:
    """A deterministic reason the question is broken, or None if it looks sound."""
    item = by_id.get(q.source_ref.resource_item_id)
    if item is None:
        return "cites material outside the quiz scope"
    excerpt = _normalize(q.source_ref.excerpt)
    if not excerpt or excerpt not in _normalize(item.content):
        return "excerpt is not copied verbatim from the cited material"
    if not q.question.strip():
        return "empty question"
    choices = [_normalize(c) for c in q.choices]
    if len(choices) < 2 or len(set(choices)) != len(choices) or not all(choices):
        return "needs at least two distinct, non-empty choices"
    if fmt == "true_false" and q.choices != TRUE_FALSE:
        return 'true/false questions must have choices ["True", "False"]'
    if not 0 <= q.correct_index < len(q.choices):
        return "correct_index is out of range"
    return None


def _generate(
    ctx: AgentContext,
    scope: str,
    count: int,
    fmt: str,
    materials: list[ResourceItemView],
) -> list[_Question]:
    by_id = {m.id: m for m in materials}
    block = "\n\n".join(
        wrap_untrusted(
            m.content[:ITEM_CHAR_LIMIT], f"resource item {m.id}: {m.title or m.path}"
        )
        for m in materials
    )
    topics = _upstream_topics(ctx)
    topic_hint = (
        " Prefer one of these course topics when it fits: " + ", ".join(topics)
        if topics
        else ""
    )
    if fmt == "true_false":
        format_text, choice_rule = "true/false", 'exactly ["True", "False"]'
    else:
        format_text = "multiple-choice"
        choice_rule = "four distinct options, exactly one of them correct"

    accepted: list[_Question] = []
    seen_questions: set[str] = set()
    rejected: list[str] = []
    for _ in range(GENERATION_ROUNDS):
        missing = count - len(accepted)
        if missing <= 0:
            break
        avoid = ""
        if accepted or rejected:
            avoid = "\nDo NOT repeat these questions:\n" + "\n".join(
                f"- {q.question}" for q in accepted
            )
            if rejected:
                avoid += "\nEarlier attempts were rejected because:\n" + "\n".join(
                    f"- {r}" for r in rejected
                )
        result: _Questions = ctx.llm.generate(
            _GENERATE_PROMPT.format(
                count=missing,
                format_text=format_text,
                scope=scope,
                choice_rule=choice_rule,
                topic_hint=topic_hint,
                avoid=avoid,
                notice=UNTRUSTED_NOTICE,
                materials=block,
            ),
            response_schema=_Questions,
        ).parsed
        for q in result.questions:
            if len(accepted) >= count:
                break
            key = _normalize(q.question)
            if key in seen_questions:
                continue
            problem = _problem(q, by_id, fmt)
            if problem is not None:
                rejected.append(f"{q.question[:80]!r}: {problem}")
                continue
            seen_questions.add(key)
            accepted.append(q)
    return accepted


def run(ctx: AgentContext) -> list[dict]:
    text = _request_text(ctx)
    items = _candidates(ctx)
    if not items:
        return []
    scope, count, fmt = _parse_request(ctx, text)
    materials = _resolve_scope(ctx, scope, items)
    if not materials:
        return []
    questions = _generate(ctx, scope, count, fmt, materials)
    return [
        {
            "question": q.question,
            "choices": q.choices,
            "correct_index": q.correct_index,
            "topic": q.topic,
            "scope": scope,
            "requested_count": count,
            "source_refs": [q.source_ref.model_dump()],
        }
        for q in questions
    ]
