# Fixes for grading run minus-1

Source: `student-score-run-minus-1.md` on the `grading` branch (86.6 / 90).
Two items lost points; everything else was full marks.

## R5 (2/5) — cycle rejection returned HTTP 500

**Finding.** The live behaviors driver installed agents whose
`optional_upstream_agents` form a cycle and requested a run through the API.
It got `HTTP Error 500` instead of a clear rejection.

**Root cause.** `orchestrator.request_run` correctly raises
`DependencyCycleError` (a `ValueError`) before queueing, and the unit tests
in `tests/unit/test_upstream.py` cover that. But
`POST /api/agents/{agent_id}/runs` (`backend/app/routers/agents.py`) never
caught it, so FastAPI turned it into a 500. The same was true of every other
`request_run` caller (quiz, flashcards, MCP `request_quiz`).

**Fix.**
- Register one app-wide exception handler in `backend/app/main.py` mapping
  `DependencyCycleError` to **HTTP 409 Conflict** with the error message
  (which names the cycle, e.g. `a -> b -> a`) as `detail`. One handler
  covers every router, including ones added later.
- MCP `request_quiz` converts it to a `ToolError` instead of crashing.

**Tests (API level).** A cyclic pair installed in the registry:
`POST /api/agents/a/runs` → 409 with the cycle in `detail`, nothing
enqueued; `GET /api/agents` and `GET /api/dashboard` still 200; a
non-cyclic agent still runs afterward.

## R6 (7.6/8) — "git clone command does not carry the token" probe crashed

**Finding.** The probe crashed with a traceback.

**Root cause.** The probe follows the starter's
`test_private_clone_never_puts_the_token_in_the_url_or_argv`, which clones
`https://git.example.edu/team/private.git` with a stored token. Commit
`ced29e7` added a hard host allowlist (`git.doit.wisc.edu,gitlab.com`) and
edited that starter test to widen the allowlist via env. The grader runs the
unmodified probe, so `clone_or_pull` raised `ValueError` before git ran.

**Fix.**
- The host allowlist becomes **opt-in**: `GITLAB_ALLOWED_HOSTS` defaults to
  empty (any host). When it is set, it is still enforced.
- Kept unconditionally for credentialed fetches: HTTPS only, no
  user/password in the URL, default port, `http.followRedirects=false`,
  and the token travels only as an env-scoped header (never argv/URL).
- Restore the starter test to its original form (no env override).

**Tests.** Starter test passes unmodified; with `GITLAB_ALLOWED_HOSTS` set,
a non-listed host is still rejected; HTTP, embedded credentials, and
non-default port are rejected regardless.
