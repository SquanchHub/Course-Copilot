"""Flashcard agent (T8): a study deck for one lecture, every card cited.

Design: docs/custom-agent.md.

1. Scope. The request is {"lecture_number": int | null, "max_cards": int}.
   With a lecture number, only items whose CURRENT `meta.lecture_number`
   matches are used, so the student's metadata edits count (and, because
   item metadata is in the input fingerprint, invalidate the cached deck).
   With null, every item carrying one of the agent's tags is used.
2. Topics. If Concept Coverage is installed, its verified topics label each
   card (`topic`, an extra field `card_item` allows) and its `upcoming`
   topics are excluded. Without it, cards simply carry no label.
3. Generate, check, regenerate. The model writes front/back cards, each
   citing a short verbatim excerpt. A deterministic check (cited item in
   scope, excerpt really present, non-empty sides, no duplicate fronts, no
   upcoming topic) rejects broken cards and the agent asks once more. It
   asks for MORE than `max_cards`: the harness verifier then drops anything
   unsupported and the Flashcards API serves the first `max_cards` verified
   cards, so a shortfall is reported honestly and the deck is never padded.
"""

import math
import re

from pydantic import BaseModel

from app.core.manifest import AgentContext, AgentManifest, ResourceItemView
from app.core.untrusted import UNTRUSTED_NOTICE, wrap_untrusted

MANIFEST = AgentManifest(
    agent_id="flashcard_agent",
    display_name="Flashcards",
    description=(
        "Builds a deck of study flashcards for one lecture from its slides, "
        "activities, readings and the student's notes; each card cites the "
        "passage it was drawn from."
    ),
    required_resource_tags=["slides", "activity", "reading", "personal-notes"],
    optional_upstream_agents=["concept_coverage_agent"],
    output_archetype="card_item",
    trigger="on_demand",
    cacheable=True,
    dashboard_widget=False,
)

DEFAULT_CARDS = 12
MAX_CARDS = 25
GENERATION_ROUNDS = 2  # first attempt + one regeneration for broken cards
ITEM_CHAR_LIMIT = 6_000


def cards_to_ask_for(max_cards: int) -> int:
    """Over-ask so verifier drops still leave a full deck when possible."""
    return max_cards + max(2, math.ceil(max_cards / 3))


# ── LLM response schemas ─────────────────────────────────────────────────────


class _SourceRef(BaseModel):
    resource_item_id: int
    excerpt: str


class _Card(BaseModel):
    front: str
    back: str
    topic: str | None
    source_ref: _SourceRef


class _Cards(BaseModel):
    cards: list[_Card]


_GENERATE_PROMPT = """Write {count} flashcards for a student studying {scope},
using ONLY the course material below.

Each card is one of:
- term/definition: front names a term, back defines it;
- concept/explanation: front asks about a concept, back explains it briefly.

Rules for every card:
- The back must restate what the cited excerpt says. Add nothing the
  material does not establish.
- Keep both sides short (front one line, back at most two sentences).
- source_ref: the resource item id the card is drawn from, with a SHORT
  excerpt (at most 200 characters) copied VERBATIM from that item that
  establishes the back.
- topic: {topic_rule}
{avoid}
{notice}

MATERIAL:
{materials}
"""


# ── Steps ────────────────────────────────────────────────────────────────────


def _int_or_none(value) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _parse_request(request: dict | None) -> tuple[int | None, int]:
    request = request or {}
    raw_lecture = request.get("lecture_number")
    lecture = _int_or_none(raw_lecture)
    if raw_lecture not in (None, "") and lecture is None:
        raise ValueError(
            f"lecture_number must be a whole number or null, got {raw_lecture!r}"
        )
    max_cards = _int_or_none(request.get("max_cards"))
    if not max_cards or max_cards < 1:
        max_cards = DEFAULT_CARDS
    return lecture, min(max_cards, MAX_CARDS)


def _materials(ctx: AgentContext, lecture: int | None) -> list[ResourceItemView]:
    seen: dict[int, ResourceItemView] = {}
    for tag in MANIFEST.required_resource_tags:
        for item in ctx.resources.get(tag, []):
            if not item.content.strip():
                continue
            if (
                lecture is not None
                and _int_or_none((item.meta or {}).get("lecture_number")) != lecture
            ):
                continue
            seen.setdefault(item.id, item)
    return [seen[k] for k in sorted(seen)]


def _topics(ctx: AgentContext) -> tuple[dict[str, str], set[str]]:
    """(covered: normalized -> canonical label, upcoming: normalized labels)."""
    covered: dict[str, str] = {}
    upcoming: set[str] = set()
    for topic in ctx.upstream.get("concept_coverage_agent", []):
        label = str(topic.get("label") or "").strip()
        if not label:
            continue
        if topic.get("state") == "upcoming":
            upcoming.add(_normalize(label))
        else:
            covered[_normalize(label)] = label
    return covered, upcoming


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text).lower().strip()


def _problem(
    card: _Card, by_id: dict[int, ResourceItemView], upcoming: set[str]
) -> str | None:
    """A deterministic reason the card is broken, or None if it looks sound."""
    item = by_id.get(card.source_ref.resource_item_id)
    if item is None:
        return "cites material outside this lecture"
    excerpt = _normalize(card.source_ref.excerpt)
    if not excerpt or excerpt not in _normalize(item.content):
        return "excerpt is not copied verbatim from the cited material"
    if not card.front.strip() or not card.back.strip():
        return "front and back must both be non-empty"
    if card.topic and _normalize(card.topic) in upcoming:
        return "is about a topic the course has not covered yet"
    return None


def _generate(
    ctx: AgentContext,
    scope: str,
    count: int,
    materials: list[ResourceItemView],
    covered: dict[str, str],
    upcoming: set[str],
) -> list[_Card]:
    by_id = {m.id: m for m in materials}
    block = "\n\n".join(
        wrap_untrusted(
            m.content[:ITEM_CHAR_LIMIT], f"resource item {m.id}: {m.title or m.path}"
        )
        for m in materials
    )
    if covered:
        topic_rule = "the best fit from these course topics, or null: " + ", ".join(
            covered.values()
        )
    else:
        topic_rule = "null"
    skip = ""
    if upcoming:
        labels = [
            str(t.get("label"))
            for t in ctx.upstream.get("concept_coverage_agent", [])
            if _normalize(str(t.get("label") or "")) in upcoming
        ]
        skip = "\nDo NOT write cards about these topics (not covered yet): " + (
            ", ".join(labels)
        )

    accepted: list[_Card] = []
    seen_fronts: set[str] = set()
    rejected: list[str] = []
    for _ in range(GENERATION_ROUNDS):
        missing = count - len(accepted)
        if missing <= 0:
            break
        avoid = skip
        if accepted:
            avoid += "\nDo NOT repeat these cards:\n" + "\n".join(
                f"- {c.front}" for c in accepted
            )
        if rejected:
            avoid += "\nEarlier cards were rejected because:\n" + "\n".join(
                f"- {r}" for r in rejected
            )
        result: _Cards = ctx.llm.generate(
            _GENERATE_PROMPT.format(
                count=missing,
                scope=scope,
                topic_rule=topic_rule,
                avoid=avoid,
                notice=UNTRUSTED_NOTICE,
                materials=block,
            ),
            response_schema=_Cards,
        ).parsed
        for card in result.cards:
            if len(accepted) >= count:
                break
            key = _normalize(card.front)
            if key in seen_fronts:
                continue
            problem = _problem(card, by_id, upcoming)
            if problem is not None:
                rejected.append(f"{card.front[:80]!r}: {problem}")
                continue
            seen_fronts.add(key)
            accepted.append(card)
    return accepted


def run(ctx: AgentContext) -> list[dict]:
    lecture, max_cards = _parse_request(ctx.request)
    materials = _materials(ctx, lecture)
    if not materials:
        return []
    covered, upcoming = _topics(ctx)
    scope = f"lecture {lecture}" if lecture is not None else "the course so far"
    cards = _generate(
        ctx, scope, cards_to_ask_for(max_cards), materials, covered, upcoming
    )
    output = []
    for card in cards:
        payload = {
            "front": card.front.strip(),
            "back": card.back.strip(),
            "lecture_number": lecture,
            "max_cards": max_cards,
            "source_refs": [card.source_ref.model_dump()],
        }
        label = covered.get(_normalize(card.topic or ""))
        if label:
            payload["topic"] = label
        output.append(payload)
    return output
