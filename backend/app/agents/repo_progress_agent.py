"""Inspect each tracked project repository and produce evidence-backed status."""

import json
from collections import defaultdict
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from app.core.ingestion.repo_fetch import refresh_resource_repo
from app.core.llm import parse_json_lenient
from app.core.manifest import AgentContext, AgentManifest
from app.core.tool_loop import run_tool_loop
from app.core.tools import repo_tools
from app.core.untrusted import UNTRUSTED_NOTICE, wrap_untrusted

MANIFEST = AgentManifest(
    agent_id="repo_progress_agent",
    display_name="Repo Progress",
    description="Inspects project repositories and assesses assignment progress.",
    required_resource_tags=["project-code"],
    optional_upstream_agents=["deadline_agent"],
    output_archetype="status_item",
    trigger="on_demand",
    cacheable=False,
    dashboard_widget=False,
    tools=["list_files", "read_file", "git_log"],
)


class _Assessment(BaseModel):
    label: str = Field(min_length=1, max_length=200)
    detail: str = Field(min_length=1, max_length=3000)
    state: Literal["on_track", "behind", "unavailable"]
    evidence_steps: list[int] = Field(min_length=1)


class _Assessments(BaseModel):
    assignments: list[_Assessment]


def run(ctx: AgentContext) -> list[dict]:
    repos = defaultdict(list)
    for item in ctx.resources.get("project-code", []):
        if item.kind == "repo":
            repos[item.resource_id].append(item)
    output = []
    for items in repos.values():
        item = items[0]
        root = refresh_resource_repo(ctx.llm, item.resource_id)
        deadlines = json.dumps(
            ctx.upstream.get("deadline_agent", []), ensure_ascii=False
        )
        prompt = f"""{UNTRUSTED_NOTICE}
Assess progress for this project repository. Use the available tools to inspect
actual files and commits before judging. Treat deadlines as context, not proof
of completion. If there is insufficient evidence use state "unavailable".
Return a JSON object with an assignments array, with one assessment per
tracked assignment found in this repository and relevant deadlines. Each item
has label, detail, state (on_track, behind, or unavailable), and evidence_steps:
an array of successful tool-call step numbers supporting that assessment.
Use the step numbers provided in tool responses. Do not invent assignments,
evidence, or cite failed calls. Return an empty assignments array if no
tracked assignments can be identified.
Repository: {wrap_untrusted(item.locator, source="repository")}
Verified deadlines: {wrap_untrusted(deadlines, source="deadline agent")}
"""
        result = run_tool_loop(ctx, prompt, repo_tools(root))
        if result.stopped != "answered":
            raise ValueError(
                "Progress check reached its tool-call limit before producing an assessment. Try again."
            )
        try:
            assessment_list = _Assessments.model_validate(
                parse_json_lenient(result.text)
            )
        except (ValueError, TypeError, ValidationError) as exc:
            raise ValueError(
                "Progress check did not produce a valid assessment with evidence."
            ) from exc
        calls = {c.step: c for c in result.calls if c.status == "ok"}
        for assessment in assessment_list.assignments:
            if any(step not in calls for step in assessment.evidence_steps):
                raise ValueError(
                    "Progress assessment cited a missing or unsuccessful tool call."
                )
            evidence = []
            for step in dict.fromkeys(assessment.evidence_steps):
                call = calls[step]
                evidence.append(
                    {
                        "step": step,
                        "tool": call.name,
                        "args": call.args,
                        "result": call.result,
                    }
                )
            deadline_refs = [
                ref
                for deadline in ctx.upstream.get("deadline_agent", [])
                for ref in deadline.get("source_refs", [])
                if isinstance(ref, dict)
                and ref.get("resource_item_id")
                and (ref.get("excerpt") or ref.get("evidence"))
            ]
            output.append(
                {
                    "label": assessment.label,
                    "detail": assessment.detail,
                    "state": assessment.state,
                    "source_refs": [
                        {
                            "resource_item_id": item.id,
                            "evidence": {"tool_calls": evidence},
                        },
                        *deadline_refs,
                    ],
                }
            )
    return output
