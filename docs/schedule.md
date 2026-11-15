# Project Schedule

## Team

| Name | NetID |
|---|---|
| Vincent Zhou | vzhou2 |
| Ryan Ruhland | rruhland2 |

## Timeline

| Milestone | Tasks | Owner | Target date |
|---|---|---|---|
| Custom agent idea chosen and `docs/custom-agent.md` signed off | T8 | all | 2026-11-04 |
| Harness resolves upstream dependencies in topological order with cycle rejection | T3 | vzhou2 | 2026-11-06 |
| Upstream update propagation and staleness through chains, with tests | T3 | vzhou2 | 2026-11-08 |
| `resolve_inside` and `wrap_untrusted` implemented with tests | T4 | rruhland2 | 2026-11-06 |
| Encrypted `SecretStore`, PAT entry UI, and no-token error | T4 | rruhland2 | 2026-11-08 |
| Tool loop with allowlist, step budget, and trace rows, with tests | T5 | rruhland2 | 2026-11-10 |
| Repo Progress agent and Assignment Tracker page | T5 | rruhland2 | 2026-11-13 |
| Quiz agent parses free text, resolves scope, and returns verified questions | T6 | vzhou2 | 2026-11-11 |
| Quiz page with answering, scoring, review, and attempt persistence | T6 | vzhou2 | 2026-11-13 |
| MCP server tools and resource, with in-process test and Inspector check | T7 | vzhou2 | 2026-11-14 |
| Custom agent backend registered and verified | T8 | vzhou2 | 2026-11-14 |
| Custom agent UI surface | T8 | vzhou2 | 2026-11-16 |
| Individual documents `docs/vzhou2.md` and `docs/rruhland2.md` | T9 | all | 2026-11-16 |

## Check-ins

| Date | What we will review |
|---|---|
| 2026-11-08 | Progress against the timeline; move dates that have slipped |
| 2026-11-12 | Progress against the timeline; integration of tool loop, quiz, and harness work |
| 2026-11-15 | What is left before the deadline; MR reviews and CI status |

## Changes

| Date | Change | Why |
|---|---|---|
| 2026-11-14 | Custom agent backend moved from rruhland2 to vzhou2; UI surface moved from 11-15 to 11-16 | Backend had not started by its due date; vzhou2 took it on after finishing T6 and T7, which pushes the UI back a day |
