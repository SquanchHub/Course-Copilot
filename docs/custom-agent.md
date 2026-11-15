# Custom Agent: Flashcard Review

## What it does and for whom

For a student who wants to keep up with one course week by week rather than
cram before an exam. The **Flashcard agent** turns one lecture's material
(slides, activities, assigned readings and the student's own notes) into a
small deck of term/definition and concept/explanation cards. Each card quotes
the passage it came from. The **Flashcards page** is where the student
studies the deck. They flip each card, grade themselves (Again / Hard /
Good / Easy), and a Leitner-style schedule decides when each card is due
again. The deck stays tied to the sources: every card back has a citation
chip that opens the excerpt in context. If the student edits their notes or
re-tags a resource, the next run reflects the change.

## Manifest

```python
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
```

- **Request payload:** `{"lecture_number": int | null, "max_cards": int}`
  (default 12, capped at 25). With a lecture number, the agent keeps items
  whose `meta.lecture_number` matches, using the metadata as it stands at
  run time, so user edits count. With `null` it uses every covered topic.
- **Upstream:** if Concept Coverage is installed, the agent uses its
  verified topics to label each card (`topic`, an extra field allowed by
  `card_item`) and to skip topics still marked `upcoming`. If it is not
  installed, cards have no topic label. That is not an error.
- **Output item:** `{front, back, topic?, source_refs: [{resource_item_id,
  excerpt}]}`. All resource text goes into the prompt through
  `wrap_untrusted`, with `UNTRUSTED_NOTICE` in the prompt.
- **Caching:** the fingerprint covers the resolved item hashes, the upstream
  run ids and the request. Reopening the same lecture's deck costs no LLM
  calls until its material changes.
- **Zero core changes:** the agent is one module in `backend/app/agents/`.
  Review state lives in a new `flashcard_reviews` table (Alembic migration
  003) with a small `/api/flashcards` router. Neither touches `app/core/`.

## API and review state (as built)

`backend/app/routers/flashcards.py`:

| Endpoint | Behavior |
|---|---|
| `POST /api/flashcards/runs` | `{lecture_number, max_cards (1-25), force}`; queues an on-demand run (202). |
| `GET /api/flashcards/runs/{id}` | The first `max_cards` verified cards with their review state, plus `requested_count`, `verified_count` and `dropped_count`. A cache hit resolves to the reused run. |
| `POST /api/flashcards/reviews` | `{output_item_id, grade}` with grade `again`/`hard`/`good`/`easy`. Only verified flashcard items can be graded. |
| `GET /api/flashcards/due?lecture_number=` | Reviewed cards whose due time has come, oldest first. |
| `GET /api/flashcards/lectures` | Lecture numbers on the agent's material, from current metadata (for the lecture picker). |

Scheduling (`backend/app/flashcard_schedule.py`), five Leitner boxes with
intervals of 1, 2, 4, 8 and 16 days:

- **Again:** back to box 1, due now.
- **Hard:** same box, due tomorrow.
- **Good:** up one box.
- **Easy:** up two boxes.

A card's state is keyed by a SHA-256 of its normalized front and back.
Cards never reviewed have no row and count as due.

## Why the output is groundable

A flashcard makes a positive claim that a passage either states or does not:
"*term X* means *Y*", "*concept X* is *Y*". The generation prompt requires
the back to be a paraphrase of a short verbatim excerpt (at most 200
characters) from a cited resource item. The generic verifier then checks
two things: that the excerpt is really in the source, and that the excerpt
supports the front/back pair. A card the judge rejects is dropped and
reported in the verification summary. The agent asks for more cards than
`max_cards` and keeps the first verified ones, so a shortfall shows up as
"9 of 12 cards verified" and the deck is never padded. Review grades and
due dates are the student's own data, not model output, so they need no
grounding.

## What we considered and rejected

- **A notes-gap finder** (what the slides cover that your notes miss). We
  rejected it because a claim that something is *absent* from the notes
  can't be backed by an excerpt. The verifier only judges cited text, so
  those items would be unverifiable by design.
- **A weak-topic finder from quiz history.** Quiz attempts are rows in the
  database, not tagged resources or upstream output, so citing them breaks
  the `source_ref` contract. It also depends on the Quiz agent (T6) being
  finished before we could start.
- **Multiple-choice cards.** We rejected them because they overlap with the
  Quiz agent. Free-recall flip cards plus self-grading are a different
  study mode, and they use the unused `card_item` archetype.
- **`on_resource_change` trigger.** Rejected because any note edit would
  regenerate every deck and spend tokens on lectures the student isn't
  studying. On demand with caching per lecture is cheaper.
- **Keeping review state in localStorage.** Rejected because it is lost
  when the browser data is cleared and the backend can't see it. A table
  keyed by a hash of the card's text keeps a card's schedule when a
  regenerated deck contains the same card.
- **A new archetype.** Not needed. `card_item` already fits, and adding one
  would put the five shipped archetypes at risk for no gain.
