"""The generic orchestrator (spec §7) — the harness's execution engine.

Shipped working and proven against the two starter agents (Deadline, Concept
Coverage), which are deliberately leaf nodes: multi-tag resolution,
triggering, verification, caching/staleness, and assembly all work end to
end. Extended (T3) for `optional_upstream_agents`:

  * resolve_upstream_outputs runs missing/stale upstreams first, inline, in
    topological order (dependency_order), and hands the downstream their
    verified payloads; upstreams that aren't installed resolve to [].
  * a dependency cycle raises DependencyCycleError naming the cycle — at
    request time (nothing is queued) and at execution time (run fails).
  * the fingerprint includes the consumed upstream run ids, and is_stale /
    the cache check look transitively up the graph.
  * propagate_upstream_update requests `on_upstream_update` dependents
    after new output; each of those propagates in turn down a chain.

Staff-authored mystery agents with real dependencies are dropped into
`app/agents/` at grading time and must work with ZERO changes to this file.
"""

import hashlib
import json
import logging
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.archetypes import validate_payload
from app.core.llm import BoundLlm, LlmClient
from app.core.manifest import AgentContext, AgentManifest, ResourceItemView
from app.core.registry import get_registry
from app.core.verifier import DEFAULT_POLICY, verify_item
from app.models import AgentRun, OutputItem, ResourceItem, ResourceItemTag

logger = logging.getLogger(__name__)


# ── Resource resolution ──────────────────────────────────────────────────────


def resolve_resources(
    db: Session, manifest: AgentManifest
) -> dict[str, list[ResourceItem]]:
    """Map each required tag to the resource items CURRENTLY carrying it.

    Resolution always runs against live tag state — user tag edits and
    classifier output are indistinguishable here, by design. A tag nobody
    carries maps to an empty list; agents must degrade gracefully.
    """
    resolved: dict[str, list[ResourceItem]] = {}
    for tag in manifest.required_resource_tags:
        rows = db.scalars(
            select(ResourceItem)
            .join(ResourceItemTag)
            .where(ResourceItemTag.tag == tag)
            .order_by(ResourceItem.id)
        ).all()
        resolved[tag] = list(rows)
    return resolved


def _to_view(item: ResourceItem) -> ResourceItemView:
    return ResourceItemView(
        id=item.id,
        resource_id=item.resource_id,
        kind=item.resource.kind,
        locator=item.resource.locator,
        path=item.path,
        title=item.title,
        content=item.content_text,
        tags=item.tags,
        meta=item.meta or {},
    )


# ── Caching / staleness ──────────────────────────────────────────────────────


def compute_fingerprint(
    manifest: AgentManifest,
    resolved: dict[str, list[ResourceItem]],
    upstream_run_ids: dict[str, int],
    request: dict | None,
) -> str:
    """Hash of everything a run's output depends on.

    Two runs with equal fingerprints saw identical inputs, so a `cacheable`
    agent may serve the earlier verified result. Membership changes (a
    resource added, removed, or re-tagged), content changes, and edits to
    an item's metadata (agents see `meta`, and the user can edit it — e.g.
    the lecture number a quiz scope resolves against) all alter the
    fingerprint; so does a different on_demand request payload.
    """
    state = {
        "agent_id": manifest.agent_id,
        "items": sorted(
            (item.id, item.content_hash, json.dumps(item.meta or {}, sort_keys=True))
            for items in resolved.values()
            for item in items
        ),
        "upstream": sorted(upstream_run_ids.items()),
        "request": request,
    }
    encoded = json.dumps(state, sort_keys=True, default=str)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _latest_materialized_run(db: Session, agent_id: str) -> AgentRun | None:
    """Latest succeeded run that actually holds output items (not a cache hit)."""
    return db.scalars(
        select(AgentRun)
        .where(
            AgentRun.agent_id == agent_id,
            AgentRun.status == "succeeded",
            AgentRun.from_cache.is_(False),
        )
        .order_by(AgentRun.id.desc())
        .limit(1)
    ).first()


def latest_output_run(db: Session, agent_id: str) -> AgentRun | None:
    """The run whose output the UI should display (resolving cache hits)."""
    latest = db.scalars(
        select(AgentRun)
        .where(AgentRun.agent_id == agent_id, AgentRun.status == "succeeded")
        .order_by(AgentRun.id.desc())
        .limit(1)
    ).first()
    if latest is None:
        return None
    if latest.from_cache and latest.reused_run_id is not None:
        return db.get(AgentRun, latest.reused_run_id)
    return latest


def _self_stale(db: Session, manifest: AgentManifest) -> bool:
    """Own-input staleness: resources, request and consumed upstream run ids.

    Does not look further up the graph; `is_stale` adds that.
    """
    last = _latest_materialized_run(db, manifest.agent_id)
    if last is None:
        return True
    fingerprint = compute_fingerprint(
        manifest,
        resolve_resources(db, manifest),
        current_upstream_run_ids(db, manifest),
        last.request_payload,
    )
    return fingerprint != last.input_fingerprint


def is_stale(db: Session, agent_id: str) -> bool:
    """True when the latest materialized output no longer matches current inputs.

    Staleness propagates down the dependency graph: an agent is stale when
    its own inputs changed, when an upstream produced output it has not
    consumed, or when any (transitive) upstream is itself stale — because
    running it would first refresh that upstream. An agent caught in a
    dependency cycle can never be fresh, so it reports stale instead of
    raising (the dashboard calls this for every agent).
    """
    registry = get_registry()
    try:
        order = dependency_order(agent_id) + [agent_id]
    except DependencyCycleError:
        return True
    stale: dict[str, bool] = {}
    for current in order:  # upstreams first, so stale[] is filled for them
        manifest = registry.get(current).manifest
        stale[current] = _self_stale(db, manifest) or any(
            stale[up] for up in _installed_upstreams(manifest)
        )
    return stale[agent_id]


# ── Upstream dependencies ────────────────────────────────────────────────────


class DependencyCycleError(ValueError):
    """The agents' declared upstream dependencies form a cycle."""


def _installed_upstreams(manifest: AgentManifest) -> list[str]:
    """Declared upstreams that exist in this installation, in declared order.

    An upstream that is not installed is simply absent here — "optional"
    means it resolves to no output, never an error.
    """
    registry = get_registry()
    installed = {a.manifest.agent_id for a in registry.all()}
    seen: set[str] = set()
    out: list[str] = []
    for upstream_id in manifest.optional_upstream_agents:
        if upstream_id in installed and upstream_id not in seen:
            seen.add(upstream_id)
            out.append(upstream_id)
    return out


def dependency_order(agent_id: str) -> list[str]:
    """Every installed transitive upstream of `agent_id`, dependencies first.

    Depth-first topological sort over the declared graph. A shared upstream
    (diamond) appears once. Raises DependencyCycleError naming the cycle,
    e.g. "a -> b -> a", if the graph reachable from `agent_id` has one —
    including a cycle among its upstreams that does not pass through it.
    Iterative, so arbitrarily deep chains cannot hit Python's recursion
    limit; every node is finished at most once, so it always terminates.
    """
    return _dependency_order_for(get_registry().get(agent_id).manifest)


def _dependency_order_for(manifest: AgentManifest) -> list[str]:
    """dependency_order for a manifest (which need not be registered itself)."""
    registry = get_registry()
    agent_id = manifest.agent_id
    order: list[str] = []
    done: set[str] = set()
    # Explicit DFS stack of (node, iterator over its upstreams); `path`
    # mirrors the nodes currently on the stack, for cycle detection/reporting.
    stack = [(agent_id, iter(_installed_upstreams(manifest)))]
    path = [agent_id]
    on_path = {agent_id}
    while stack:
        node, upstreams = stack[-1]
        next_up = next(upstreams, None)
        if next_up is None:
            stack.pop()
            path.pop()
            on_path.discard(node)
            done.add(node)
            order.append(node)
            continue
        if next_up in done:
            continue
        if next_up in on_path:
            cycle = path[path.index(next_up) :] + [next_up]
            raise DependencyCycleError(
                f"dependency cycle among agents: {' -> '.join(cycle)}. "
                "Remove one of these optional_upstream_agents entries."
            )
        stack.append(
            (next_up, iter(_installed_upstreams(registry.get(next_up).manifest)))
        )
        path.append(next_up)
        on_path.add(next_up)
    order.pop()  # the requested agent itself finishes last
    return order


def current_upstream_run_ids(db: Session, manifest: AgentManifest) -> dict[str, int]:
    """The run ids whose output this agent would consume right now.

    Upstreams with no materialized output yet are left out. This is the
    upstream part of the fingerprint: a new upstream run => new fingerprint.
    """
    ids: dict[str, int] = {}
    for upstream_id in _installed_upstreams(manifest):
        last = _latest_materialized_run(db, upstream_id)
        if last is not None:
            ids[upstream_id] = last.id
    return ids


def _verified_payloads(run: AgentRun) -> list[dict]:
    return [i.payload for i in run.items if i.verification_status == "verified"]


def resolve_upstream_outputs(
    db: Session, manifest: AgentManifest, llm: LlmClient | None = None
) -> tuple[dict[str, list[dict]], dict[str, int]]:
    """Resolve the outputs this agent's `optional_upstream_agents` provide.

    1. Topologically order every installed transitive upstream (rejecting a
       cycle with DependencyCycleError before anything runs).
    2. Walk that order, dependencies first; any upstream that is missing or
       stale is executed synchronously, inside this job, so the downstream
       never consumes out-of-date output. Its own fingerprint is re-checked
       after its upstreams refresh, so fresh agents are reused, not re-run.
    3. Return ({upstream_id: [verified payloads]}, {upstream_id: run_id})
       for the DIRECT upstreams. A declared upstream that isn't installed
       maps to [] and is absent from the run ids.

    An upstream run that fails makes this raise (and so fails the
    downstream run with a clear error) rather than silently feeding the
    downstream old or missing data. `llm` is required only when something
    actually has to run.
    """
    order = _dependency_order_for(manifest)
    registry = get_registry()
    for upstream_id in order:
        upstream_manifest = registry.get(upstream_id).manifest
        if not _self_stale(db, upstream_manifest):
            continue
        if llm is None:
            raise RuntimeError(
                f"upstream {upstream_id!r} of {manifest.agent_id!r} is missing "
                "or stale and no LLM client was provided to run it"
            )
        previous = _latest_materialized_run(db, upstream_id)
        upstream_run = AgentRun(
            agent_id=upstream_id,
            status="queued",
            trigger="upstream_update",
            request_payload=previous.request_payload if previous else None,
        )
        db.add(upstream_run)
        db.commit()
        # Dependents are not propagated to here: the downstream that needed
        # this output is already running and consumes it directly.
        upstream_run = execute_run(db, llm, upstream_run.id, propagate=False)
        if upstream_run.status != "succeeded":
            raise RuntimeError(
                f"upstream {upstream_id!r} failed while running before "
                f"{manifest.agent_id!r}: {upstream_run.error}"
            )

    outputs: dict[str, list[dict]] = {}
    run_ids: dict[str, int] = {}
    installed = set(_installed_upstreams(manifest))
    for upstream_id in manifest.optional_upstream_agents:
        if upstream_id not in installed:
            outputs[upstream_id] = []
            continue
        last = _latest_materialized_run(db, upstream_id)
        if last is None:  # unreachable after the loop above; defensive
            outputs[upstream_id] = []
            continue
        outputs[upstream_id] = _verified_payloads(last)
        run_ids[upstream_id] = last.id
    return outputs, run_ids


def propagate_upstream_update(db: Session, agent_id: str) -> list[AgentRun]:
    """Re-run dependents after this agent produced new output.

    Every installed agent with trigger="on_upstream_update" that declares
    `agent_id` upstream gets a normal (non-forced) run request, reusing its
    last request payload. The fingerprint now includes the new upstream run
    id, so request_run enqueues it; when that run finishes it propagates in
    turn, carrying the update down a chain one level per job. A dependent
    caught in a cycle is skipped with a log line, not raised: the upstream's
    own run already succeeded.
    """
    runs: list[AgentRun] = []
    for agent in get_registry().all():
        manifest = agent.manifest
        if manifest.trigger != "on_upstream_update":
            continue
        if agent_id not in manifest.optional_upstream_agents:
            continue
        previous = _latest_materialized_run(db, manifest.agent_id)
        try:
            runs.append(
                request_run(
                    db,
                    manifest.agent_id,
                    trigger="upstream_update",
                    request=previous.request_payload if previous else None,
                )
            )
        except DependencyCycleError:
            logger.exception(
                "Not propagating %s's update to %s", agent_id, manifest.agent_id
            )
    return runs


# ── Triggering ───────────────────────────────────────────────────────────────


def resource_change_event(db: Session, changed_tags: set[str]) -> list[AgentRun]:
    """A resource was added, edited, re-tagged, or removed.

    Deterministic tag matching only — NO LLM call. This fires on every
    resource edit, so it has to stay cheap; the fingerprint check inside
    request_run() then decides whether anything actually needs to run.
    """
    runs: list[AgentRun] = []
    for agent in get_registry().all():
        manifest = agent.manifest
        if manifest.trigger != "on_resource_change":
            continue
        if changed_tags & set(manifest.required_resource_tags):
            try:
                runs.append(
                    request_run(db, manifest.agent_id, trigger="resource_change")
                )
            except DependencyCycleError:
                # One misconfigured agent must not block the others.
                logger.exception("Skipping %s on resource change", manifest.agent_id)
    return runs


# ── Run lifecycle ────────────────────────────────────────────────────────────


def request_run(
    db: Session,
    agent_id: str,
    trigger: str,
    request: dict | None = None,
    force: bool = False,
) -> AgentRun:
    """Entry point for all run requests (any trigger path).

    Applies the caching policy synchronously: a `cacheable` agent whose
    current input fingerprint matches its last verified run is served from
    cache (recorded as an AgentRun with from_cache=True — the §13 report
    counts these). Otherwise the run is enqueued for the worker.

    `force=True` skips the cache check and always regenerates — the
    semantics of an explicit user "run/check now" button. Automatic
    triggers (resource-change events) never force, so caching still does
    its §13 job there.

    A dependency cycle is rejected here with DependencyCycleError, before
    anything is queued. For an agent with upstreams, a cache hit also
    requires every transitive upstream to be fresh: otherwise the run would
    have refreshed that upstream and consumed different output.
    """
    from app import worker  # local import: worker imports this module too

    manifest = get_registry().get(agent_id).manifest
    upstream_order = dependency_order(agent_id)  # raises on a cycle

    if manifest.cacheable and not force:
        last = _latest_materialized_run(db, agent_id)
        upstream_fresh = not any(is_stale(db, up) for up in upstream_order)
        if last is not None and upstream_fresh:
            resolved = resolve_resources(db, manifest)
            fingerprint = compute_fingerprint(
                manifest, resolved, current_upstream_run_ids(db, manifest), request
            )
            if fingerprint == last.input_fingerprint:
                hit = AgentRun(
                    agent_id=agent_id,
                    status="succeeded",
                    trigger=trigger,
                    input_fingerprint=fingerprint,
                    from_cache=True,
                    reused_run_id=last.id,
                    request_payload=request,
                    verification_summary=last.verification_summary,
                    finished_at=datetime.utcnow(),
                )
                db.add(hit)
                db.commit()
                return hit

    run = AgentRun(
        agent_id=agent_id,
        status="queued",
        trigger=trigger,
        request_payload=request,
    )
    db.add(run)
    db.commit()

    from app.core.queue import enqueue

    enqueue("agents", worker.run_agent_job, run.id)
    return run


def execute_run(
    db: Session, llm: LlmClient, run_id: int, propagate: bool = True
) -> AgentRun:
    """Execute one queued agent run: resolve → run → validate → verify → store.

    Missing or stale upstreams run first, inline (resolve_upstream_outputs).
    On success, `on_upstream_update` dependents are requested unless
    `propagate` is False — used for those inline upstream runs, whose
    waiting dependent consumes the new output directly.
    """
    run = db.get(AgentRun, run_id)
    if run is None:
        raise KeyError(f"no AgentRun with id {run_id}")
    agent = get_registry().get(run.agent_id)
    manifest = agent.manifest

    run.status = "running"
    run.started_at = datetime.utcnow()
    db.commit()

    try:
        # Upstreams first: running them can't change this agent's resources,
        # and the fingerprint must name the upstream runs actually consumed.
        upstream_outputs, upstream_run_ids = resolve_upstream_outputs(db, manifest, llm)
        resolved = resolve_resources(db, manifest)
        run.input_fingerprint = compute_fingerprint(
            manifest, resolved, upstream_run_ids, run.request_payload
        )

        ctx = AgentContext(
            resources={
                tag: [_to_view(i) for i in items] for tag, items in resolved.items()
            },
            upstream=upstream_outputs,
            request=run.request_payload,
            llm=BoundLlm(client=llm, db=db, agent_run_id=run.id),
            allowed_tools=list(manifest.tools),
        )
        drafts = agent.run(ctx)

        # Structural validation: archetype conformance + source_refs present.
        # A malformed item is an agent bug, not a grounding failure — fail
        # the run loudly rather than dropping quietly.
        payloads = [validate_payload(manifest.output_archetype, d) for d in drafts]

        run.status = "verifying"
        db.commit()

        dropped_notes: list[str] = []
        for position, payload in enumerate(payloads):
            verdict = verify_item(db, llm, payload, run.id, DEFAULT_POLICY)
            db.add(
                OutputItem(
                    agent_run_id=run.id,
                    archetype=manifest.output_archetype,
                    position=position,
                    payload=payload,
                    verification_status=verdict.status,
                    verification_attempts=verdict.attempts,
                    verifier_note=verdict.note,
                )
            )
            if verdict.status == "dropped":
                dropped_notes.append(verdict.note or "unsupported")

        run.verification_summary = {
            "items_total": len(payloads),
            "items_dropped": len(dropped_notes),
            "notes": dropped_notes,
        }
        run.status = "succeeded"
        run.finished_at = datetime.utcnow()
        db.commit()
    except Exception as exc:
        db.rollback()
        run.status = "failed"
        run.error = str(exc)
        run.finished_at = datetime.utcnow()
        db.commit()
        logger.exception("Agent run %s (%s) failed", run.id, run.agent_id)
        return run

    # Outside the try: this run's output is committed and stays succeeded
    # even if requesting a dependent fails.
    if propagate:
        try:
            propagate_upstream_update(db, run.agent_id)
        except Exception:
            logger.exception("Propagating %s's update failed", run.agent_id)
    return run
