## Your Team

- Ryan Ruhland (rruhland2@wisc.edu)
- Vincent Zhou (vzhou2@wisc.edu)

Reach your partner directly by emailing the address above — it's their @wisc.edu NetID email.
---

# Course Copilot — P4 Starter

A local, single-user, single-course study assistant. You point it at your
own course's resources — local notes, the course's public schedule/syllabus
pages, your GitLab lecture and project repos — and a society of AI agents,
coordinated by a harness, turns them into always-current views: what's due,
what's been covered, on-demand quizzes, and whether your project repo is on
track.

Everything runs on your machine. Nothing is deployed.

## What the starter ships (working)

- **The generic orchestrator** (`backend/app/core/orchestrator.py`):
  resource-tag resolution, `on_resource_change` / `on_demand` triggering,
  fingerprint-based caching/staleness, generic grounding verification, and
  manifest-driven dashboard assembly — proven end-to-end against the two
  shipped agents.
- **Two shipped agents** (`backend/app/agents/`): the **Deadline Agent**
  (schedule/project-spec → timeline) and the **Concept Coverage Tracker**
  (syllabus topics → covered/upcoming). Both are deliberately leaf nodes.
- **Resource ingestion**: LLM classification onto the fixed 11-tag
  vocabulary, with schedule/syllabus **crawling** that registers each
  discovered link (readings, videos, project specs) as its own resource.
- **Token/cost accounting**: every LLM call is logged per run; the
  Dashboard's cost panel shows cumulative spend and cache savings.
- **Frontend** (React + TS): Resource List with editable tag chips, and the
  "This Week" Dashboard with a generic, registry-based archetype renderer.

## What is deliberately NOT implemented (your work)

Search the backend for `STUDENT WORK`. Highlights: upstream dependency
resolution (topological ordering, cycle rejection, staleness propagation),
`SecretStore` (encrypted PAT storage — *private* repo resources error until
it exists; public repos clone anonymously and work today), path
confinement and untrusted-content marking, the Quiz and Repo
Progress agents and their pages, the MCP server, and your own
student-designed agent + UI. See `docs/harness.md`.

## Getting started

```bash
cp .env.template .env
# edit .env: set MySQL passwords, GOOGLE_CLOUD_PROJECT and GCLOUD_CONFIG_DIR
docker compose up --build
```

- Frontend: http://localhost:5173
- API: http://localhost:8000/docs

The LLM is Google Cloud Vertex AI via the `google-genai` SDK, billed to your
$50 Google Cloud education credit. The default model in
`.env.template` (`gemini-3.5-flash-lite`) is the low-cost model the
lectures use; you can point individual call purposes
(classification / generation / verification) at other models via the
optional `LLM_MODEL_*` overrides.

### Signing in to Google Cloud (no API key)

wisc.edu's Google Cloud blocks API keys, so P4 signs in the same way as the
Lecture 15 activity: with **Application Default Credentials (ADC)**. You run
`gcloud auth application-default login` once; gcloud saves your sign-in to a
file in your home folder, outside every repo, and the SDK finds it there.

> **Setup guide:** [Gemini API Setup for P4](https://handouts-1a578e.pages.doit.wisc.edu/gemini-api-setup.html) walks through claiming
> the credit, creating a project, turning on the Agent Platform API, signing
> in, and testing the sign-in with the Lecture 15 activity.

Already set up for Lecture 15? Copy its two lines into this project's `.env`.
You do not sign in again:

```bash
GOOGLE_CLOUD_PROJECT=your-project-id      # the project ID, not its name; not a secret
GCLOUD_CONFIG_DIR=~/.config/gcloud        # Windows: ~/AppData/Roaming/gcloud
```

Docker Compose mounts that folder read-only into the backend and worker
containers. Each teammate signs in with their own account and uses their own
credit. The sign-in file is a secret: never copy it into the repo, an issue,
or a chat. If it leaks, run `gcloud auth application-default revoke`, then
sign in again.

**What it costs.** Every real call bills your own $50 education credit, the
same credit P3's VM used. P3's guide budgeted about $20 for P4 and the Final
Project, provided you stopped and then deleted the VM. At
`gemini-3.5-flash-lite` prices ($0.30 per million input tokens, $2.50 per
million output tokens, thinking included), our estimate per student for the
whole project is:

| How you work | Real agent runs | Cost |
|---|---|---|
| Mostly mock mode, real calls to check | about 85 | about $3 |
| Typical | about 170 | about $5 |
| Heavy (many forced re-runs and re-ingests) | about 500 | about $15 |

One full ingestion of a schedule, syllabus, crawled pages and your lecture
repo costs about $0.20; one agent run costs $0.02–0.04. The Dashboard's cost
panel shows exactly what you've spent. To stay well inside the credit:

- Develop against the keyless **mock mode** below, and run the tests (they
  never call Google). Use real calls to check behavior, not to iterate.
- Let caching work: press **run** only when inputs changed; force a fresh run
  only to test.
- Keep the tool loop's step budget small (6–8), and don't point Course
  Copilot at folders of large PDFs you don't need.
- In the Google Cloud console, **Billing → Budgets & alerts**: keep the $50
  budget alert from P3 (50% and 90%). Check **Billing → Reports** weekly.
- Make sure your P3 VM is deleted (P3 guide, Part 10). A forgotten VM costs
  more in two days than P4's calls do in a week.

### Keyless mode: the mock LLM

You can run the entire stack without a Google sign-in by routing LLM
traffic to the local mock service instead:

```bash
# in .env:  LLM_BASE_URL=http://mock-llm:9000  (no Google sign-in needed)
docker compose --profile mock up --build
```

The mock (`mock_llm/main.py`) speaks the Vertex `generateContent` shape.
By default it fabricates minimal valid JSON for whatever response schema a
call declares — so expect placeholder output, not intelligence: every
classified resource gets the first vocabulary tag (`schedule`) as its
suggestion, and generation calls return empty item lists. Fix tags up with
each item's "edit tags" button (which is the point — classifier output is
only ever a suggestion), or script exact responses through the `/control`
API, which is also how deterministic end-to-end tests (and grading)
control the model. For example, to make the next classification call tag a
resource as lecture-5 notes:

```bash
curl -X POST http://localhost:9000/control/enqueue \
  -H 'Content-Type: application/json' \
  -d '{"match": "You classify one resource",
       "json": {"tags": ["personal-notes"], "lecture_number": 5,
                "date": null, "reasoning": "scripted"}}'
```

Scripted responses are consumed one per matching request
(`GET /control/requests` shows what the app asked).

Agent generation calls fabricate **empty item lists** by default (a
fabricated item would cite a nonexistent resource and be dropped by the
verifier), so dashboard cards in mock mode show "No items" until you
script output. To see a real timeline item appear end-to-end: grab one of
your ingested resource item ids, queue a deadline response citing it, then
press the card's **run** button (which always forces a fresh run — a
repeat run with unchanged inputs would otherwise be served from cache):

```bash
ITEM=$(curl -s http://localhost:8000/api/resources | jq '.[0].items[0].id')
curl -X POST http://localhost:9000/control/enqueue \
  -H 'Content-Type: application/json' \
  -d "{\"match\": \"Extract every dated event\",
       \"json\": {\"deadlines\": [{\"date\": \"2026-11-17\", \"title\": \"P4 due\",
                  \"description\": \"Course Copilot due at 11:59 PM\",
                  \"source_refs\": [{\"resource_item_id\": $ITEM,
                                     \"excerpt\": \"scripted excerpt\"}]}]}}"
```

The mock's default verifier verdict is `supported: true`, so the item
passes grounding verification and renders with a clickable citation. The
same pattern works for any agent — match on a stable phrase from its
prompt (concept coverage: `"list the main topics"`). **Graded contract:** your app must
keep honoring `LLM_BASE_URL` and `LLM_MODEL` from the environment; grading
runs your containers against a mock endpoint with scripted responses, so
hardcoding models or bypassing `app/core/llm.py` will fail visibly.

**Try it:** open Resources, add your course's schedule URL
(e.g. `https://aicoding.cs.wisc.edu/fa26/schedule.html`), and watch the
crawler register the readings/specs it links to; then add notes with the
file picker — a single file or a whole folder (a folder becomes one
resource with a taggable item per file; each readable file gets its own
classification call, so mind the size of what you point it at). Public
GitLab repos can be added as `repo` resources. For a private repo, enter a
GitLab personal access token on the Resources page before adding it. The
app stores the token encrypted in the database and keeps its encryption key
in a separate Docker volume (`credential_key`), shared by the backend and
worker. Protect and back up that volume separately from the database: anyone
with both can decrypt the token. If the key is lost, save the token again.
After saving or replacing a token, re-ingest any failed private repo. Public
repos clone anonymously. Private repo URLs must use HTTPS on
`git.doit.wisc.edu` or `gitlab.com`; set `GITLAB_ALLOWED_HOSTS` to a
comma-separated list to use other trusted GitLab hosts. The Dashboard's two cards
populate as the agents run — every item cites its source; click a citation
chip to see the excerpt in context.

File-picker uploads are copied into the `uploads` Docker volume
(`/data/uploads`) so the worker can ingest them. Advanced: files already
mounted into the containers (like `/data/sample_resources/…`) can still be
registered by path via `POST /api/resources` with `kind: "file"` — a
directory path works too.

### Assignment Tracker

Add and ingest each GitLab project repository on Resources, with at least one
item tagged `project-code`. Open Assignment Tracker and select **Check now**
to refresh the repository and request verified, evidence-backed assessments.
Expand a card to inspect its supporting sources and the run's tool-call trace.
Private repositories use the saved GitLab token. Tool trace argument values
are redacted; cited evidence is available through the source links.

The tracker declares the Deadline agent as an upstream dependency. Until the
team's T3 upstream-resolution work is merged, a tracker run will report the
existing upstream-resolution error; this page does not bypass that dependency.

## Development

The app itself runs in Docker (above), where compose loads `.env` into the
containers. For running tests and linters on your host, set up a Python
virtual environment once:

```bash
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r backend/requirements.txt
```

then (with the venv active):

```bash
# backend tests + lint (same as CI)
pytest tests/ -q
ruff check backend/ tests/ mock_llm/
ruff format --check backend/ tests/ mock_llm/

# frontend typecheck
cd frontend && npm install && npx tsc --noEmit
```

Note that activating the venv only selects the interpreter and packages —
it does **not** load `.env`. You don't need it to: the test suite
configures itself (in-memory SQLite, a fake LLM, recorded job queue — see
`tests/conftest.py`), so `pytest` works on a fresh clone with no `.env`,
no MySQL/Redis, no Google sign-in, and no tokens spent. `.env` is only read when
the app actually runs: by docker compose (`env_file`) and by
pydantic-settings in `backend/app/config.py`. If you ever run the backend
directly on your host instead of in compose, run it from the repo root so
pydantic-settings finds `.env`, and point `DATABASE_URL`/`REDIS_URL` at
localhost instead of the compose hostnames.

## Repository layout

```
backend/
  app/core/          the harness: orchestrator, verifier, LLM layer,
                     manifest contract, registry, SecretStore stub
  app/core/ingestion classifier, schedule/syllabus crawler, repo fetch
  app/agents/        agent plug-in directory (drop a module in = registered)
  app/routers/       HTTP API
  app/migrations/    Alembic schema (includes quiz_attempts + credentials,
                     shipped empty, for the student-built agents)
frontend/
  src/archetypes/    the generic output renderer registry (extension point)
  src/pages/         Dashboard, Resources
mock_llm/            controllable Vertex stand-in (compose profile "mock")
tests/
  fixtures/          snapshots of the real course schedule/syllabus pages
sample_resources/    demo notes files (mounted at /data/sample_resources)
docs/harness.md      the contract + extension-point reference — read first
```
