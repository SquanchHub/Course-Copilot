import { useCallback, useEffect, useState } from "react";
import { api, type AgentInfo, type AgentRun, type OutputItem, type SourceRef, type ToolCall } from "../lib/api";
import { SourceRefs } from "../archetypes/SourceRefs";

const agentId = "repo_progress_agent";

export function AssignmentTracker() {
  const [agent, setAgent] = useState<AgentInfo | null>(null);
  const [outputRun, setOutputRun] = useState<AgentRun | null>(null);
  const [items, setItems] = useState<OutputItem[]>([]);
  const [trace, setTrace] = useState<ToolCall[]>([]);
  const [outputTrace, setOutputTrace] = useState<ToolCall[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [starting, setStarting] = useState(false);

  const refresh = useCallback(async () => {
    try {
      const [agents, output] = await Promise.all([api.agents(), api.agentOutput(agentId)]);
      const info = agents.find((entry) => entry.manifest.agent_id === agentId) ?? null;
      const runId = info?.latest_run?.id;
      const calls = runId ? await api.toolCalls(runId) : [];
      const outputCalls = output.run?.id === runId ? calls : output.run ? await api.toolCalls(output.run.id) : [];
      setOutputTrace(outputCalls);
      setAgent(info);
      setOutputRun(output.run);
      setItems(output.items);
      setTrace(calls);
      setError(null);
    } catch (e) {
      setError(String(e));
    }
  }, []);

  useEffect(() => {
    refresh();
    const timer = setInterval(refresh, 5000);
    return () => clearInterval(timer);
  }, [refresh]);

  async function checkNow() {
    setStarting(true);
    try {
      await api.triggerRun(agentId, undefined, true);
      await refresh();
    } catch (e) {
      setError(String(e));
    } finally {
      setStarting(false);
    }
  }

  const latest = agent?.latest_run;
  const running = starting || latest?.status === "queued" || latest?.status === "running" || latest?.status === "verifying";
  const showingPrevious = Boolean(outputRun && latest && outputRun.id !== latest.id);
  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="text-2xl font-semibold">Assignment Tracker</h1>
          <p className="mt-1 text-sm text-slate-500 dark:text-slate-400">Check progress using your project repositories and course deadlines.</p>
        </div>
        <button onClick={checkNow} disabled={running} className="rounded bg-blue-600 px-4 py-2 text-sm text-white hover:bg-blue-700 disabled:opacity-50">
          {running ? "Checking..." : "Check now"}
        </button>
      </div>
      {error && <p role="alert" className="rounded bg-red-50 p-3 text-sm text-red-700 dark:bg-red-950/40 dark:text-red-300">{error}</p>}
      {latest && <p className="text-sm text-slate-500 dark:text-slate-400">Latest check: {latest.status}{agent?.stale ? ": results may be out of date" : ""}</p>}
      {latest?.status === "failed" && <p role="alert" className="rounded bg-red-50 p-3 text-sm text-red-700 dark:bg-red-950/40 dark:text-red-300">Check failed: {latest.error}</p>}
      {showingPrevious && <p className="text-sm text-amber-700 dark:text-amber-300">Showing results from the previous successful check.</p>}
      {outputRun?.verification_summary && outputRun.verification_summary.items_dropped > 0 && <p className="text-sm text-amber-700 dark:text-amber-300">{outputRun.verification_summary.items_dropped} assessments could not be verified and were omitted.</p>}
      {items.length === 0 && <p className="rounded-xl border border-slate-200 bg-white p-5 text-sm text-slate-500 dark:border-slate-800 dark:bg-slate-900">No verified assessments yet. Add and ingest a project repository tagged project-code, then select Check now.</p>}
      {items.map((item) => (
        <details key={item.id} className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm dark:border-slate-800 dark:bg-slate-900">
          <summary className="cursor-pointer font-semibold">{String(item.payload.label ?? "Assignment")} <span className="ml-2 text-xs font-normal text-slate-500">{String(item.payload.state ?? "")}</span></summary>
          <p className="mt-3 whitespace-pre-wrap text-sm">{String(item.payload.detail ?? "")}</p>
          <SourceRefs refs={item.payload.source_refs as SourceRef[]} />
          <h3 className="mt-4 text-sm font-semibold">Tool-call trace for these results</h3>
          {outputTrace.length ? <ol className="mt-2 space-y-1 text-xs text-slate-600 dark:text-slate-300">{outputTrace.map((call) => <li key={call.id}>Step {call.step}: {call.name} - {call.status}. {call.result_preview}</li>)}</ol> : <p className="mt-2 text-xs text-slate-500">No tool calls recorded for this check.</p>}
        </details>
      ))}
      {(items.length === 0 || showingPrevious) && trace.length > 0 && <details className="rounded-xl border border-slate-200 p-4 dark:border-slate-800"><summary className="cursor-pointer font-semibold">Latest tool-call trace</summary><ol className="mt-2 space-y-1 text-xs">{trace.map((call) => <li key={call.id}>Step {call.step}: {call.name} - {call.status}. {call.result_preview}</li>)}</ol></details>}
    </div>
  );
}
