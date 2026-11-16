# Individual Markdown Document (for Ryan Ruhland)

## Harness and Codebase Organization

The repo is basically a React frontend working with a FastAPI backend. Notes, schedules, and GitLab repos are ingested into resource items with tags. Agents declare their required tags and upstream agents in a manifest. The harness resolves those inputs, runs the agent, checks its output, and stores the results. Redis handles queued jobs. My work focused on T4 and T5: credentials, content boundaries, the tool loop, and Repo Progress / Assignment Tracker.

For one real Repo Progress check, I used our private project repository and a small test schedule. The harness ran the Deadline agent first, then resolved the `project-code` resource. Repo Progress refreshed the clone, used two tool calls to inspect it, and returned an assessment with tool results and a deadline citation as evidence. The verifier accepted it. This used real Vertex AI and temporary test data; it didn't test the browser page. In the app, Assignment Tracker requests a run, polls for the result, and displays verified assessments and the tool trace.

## Grounding and Verification

Repo Progress requires the model to name successful tool-call steps, then attaches those actual results and Deadline citations as evidence. The generic verifier checks the citations and asks an LLM judge if they support the claim. It retries a rejected judgment once, then drops the item and reports the drop. The retry helps with an inconsistent judgment, but it doesn't guarantee a correct one.

One example Vincent documented was a real quiz question asking which sorting algorithm was the *primary* topic of lecture 5. The quoted notes explained merge sort but didn't establish that it was the primary topic. The verifier rejected it twice, and Vincent found the reason in the run summary and item note ([his account](vzhou2.md#grounding-and-verification)). The quote was real, but the claim went further than the quote. The generic verifier also flags a non-verbatim excerpt for the judge instead of automatically rejecting it, so a citation alone isn't a guarantee of grounding.

## AI Tools Used

I used Codex to plan and implement my work, run tests, and prepare merge requests. The [credential storage](../ai_log/2026-11-10_16-53-45_01a1c77d.md) and [tool-loop](../ai_log/2026-11-10_17-51-28_01a1c77d.md) session logs show the work. I asked for independent reviewer subagents and had Codex make changes from their findings. That helped catch unsafe private-repo destinations and untrusted tool output, but I still needed to check the result. Mock tests passed, for example, but a real Gemini run failed because the tool loop wasn't carrying its thought signature into the next turn. We fixed that and reran it successfully.

I also used Gemini through the app for the real tracker check and grounding judgment. The successful run cost about $0.00479; the attempt that exposed the signature issue recorded about $0.0008. Mock mode is useful for development, but it didn't show that real-model problem. The `ai_log/` files record prompts and tool activity.

## Trust Boundaries

Course pages, notes, repo files, and MCP requests are untrusted inputs. A hijacked model could try to read outside the repo, access `.git`, call an unapproved tool, or keep calling tools indefinitely. The harness limits this with the manifest allowlist, path confinement, a step budget, and `wrap_untrusted` / `UNTRUSTED_NOTICE`. The MCP server mostly reads verified output; `request_quiz` can also queue a quiz. PATs are encrypted in the database, with the key in a separate volume, and private repo URLs are restricted to trusted HTTPS hosts.

One remaining risk is that the generic verifier includes cited text in its judge prompt without wrapping that evidence. A malicious source could try to influence the judge, and a wrong judgment could let an unsupported claim through. These boundaries reduce the risk, but I don't think any one of them makes the model fully trustworthy.

## Best Practices Learned

I got a better understanding of the difference between an agent workflow and a tool loop: the workflow controls the steps around the agent, while the loop lets the model choose what to inspect within limits. The independent reviews helped with credential and tool boundaries, but the real Gemini check showed why passing mocked tests isn't enough. Mock mode and caching help control cost, and run logs make the cost visible. I also think it's important to read the evidence and understand what the verifier can miss instead of assuming a verified label means the answer is right.
