import { useCallback, useEffect, useRef, useState } from "react";
import { SourceRefs } from "../archetypes/SourceRefs";
import {
  api,
  type QuizAttempt,
  type QuizAttemptSummary,
  type QuizRun,
} from "../lib/api";

type Phase =
  | { kind: "idle" }
  | { kind: "generating"; runId: number; status: string }
  | { kind: "failed"; message: string }
  | { kind: "answering"; quiz: QuizRun }
  | { kind: "review"; attempt: QuizAttempt };

const POLL_MS = 1500;

function letter(i: number) {
  return String.fromCharCode(65 + i);
}

function CountNotice({ quiz }: { quiz: QuizRun }) {
  const requested = quiz.requested_count;
  const verified = quiz.verified_count;
  const dropped = quiz.run.verification_summary?.items_dropped ?? 0;
  const short = requested !== null && verified < requested;
  return (
    <div
      className={`rounded border p-3 text-sm ${
        short
          ? "border-amber-200 bg-amber-50 text-amber-800 dark:border-amber-900 dark:bg-amber-950/40 dark:text-amber-300"
          : "border-slate-200 bg-white text-slate-600 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-300"
      }`}
    >
      {requested !== null ? (
        <>
          <strong>
            {verified} of {requested}
          </strong>{" "}
          requested questions could be verified
        </>
      ) : (
        <>
          <strong>{verified}</strong> verified questions
        </>
      )}
      {quiz.scope && <> · scope: {quiz.scope}</>}
      {dropped > 0 && (
        <> · {dropped} generated question{dropped === 1 ? "" : "s"} failed the source check and were left out</>
      )}
      {quiz.run.from_cache && <> · same request as before, served from cache</>}
    </div>
  );
}

function AnswerForm({
  quiz,
  onSubmitted,
}: {
  quiz: QuizRun;
  onSubmitted: (attempt: QuizAttempt) => void;
}) {
  const [answers, setAnswers] = useState<Record<number, number>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const unanswered = quiz.questions.length - Object.keys(answers).length;

  async function submit() {
    if (unanswered > 0 && !confirm(`${unanswered} question(s) unanswered. Submit anyway?`)) return;
    setBusy(true);
    setError(null);
    try {
      onSubmitted(await api.submitQuizAttempt(quiz.run.id, answers));
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="space-y-4">
      {quiz.questions.map((q, n) => (
        <fieldset
          key={q.output_item_id}
          className="rounded-lg border border-slate-200 bg-white p-4 dark:border-slate-800 dark:bg-slate-900"
        >
          <legend className="sr-only">Question {n + 1}</legend>
          <div className="mb-1 text-xs uppercase tracking-wide text-slate-400">
            {n + 1}. {q.topic}
          </div>
          <div className="mb-2 font-medium">{q.question}</div>
          <div className="space-y-1">
            {q.choices.map((choice, i) => (
              <label
                key={i}
                className={`flex cursor-pointer items-start gap-2 rounded px-2 py-1 text-sm ${
                  answers[q.output_item_id] === i
                    ? "bg-blue-50 dark:bg-blue-950/50"
                    : "hover:bg-slate-50 dark:hover:bg-slate-800"
                }`}
              >
                <input
                  type="radio"
                  name={`q-${q.output_item_id}`}
                  checked={answers[q.output_item_id] === i}
                  onChange={() => setAnswers((a) => ({ ...a, [q.output_item_id]: i }))}
                  className="mt-0.5"
                />
                <span>
                  {letter(i)}. {choice}
                </span>
              </label>
            ))}
          </div>
        </fieldset>
      ))}
      {error && <div className="text-sm text-red-600 dark:text-red-400">{error}</div>}
      <button
        onClick={submit}
        disabled={busy}
        className="rounded-md bg-slate-900 px-4 py-2 text-sm text-white disabled:opacity-50 dark:bg-white dark:text-slate-900"
      >
        {busy ? "Scoring…" : "Submit answers"}
      </button>
    </div>
  );
}

function Review({ attempt }: { attempt: QuizAttempt }) {
  const [onlyWrong, setOnlyWrong] = useState(false);
  const shown = attempt.questions.filter((q) => !onlyWrong || !q.is_correct);
  const scope = attempt.resolved_scope;
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-200 bg-white p-4 dark:border-slate-800 dark:bg-slate-900">
        <div>
          <div className="text-2xl font-semibold">
            {attempt.score ?? 0} / {attempt.total}
          </div>
          <div className="text-sm text-slate-500 dark:text-slate-400">
            “{attempt.raw_request}”
            {scope?.requested_count != null &&
              ` · ${scope.verified_count ?? attempt.total} of ${scope.requested_count} requested questions verified`}
          </div>
        </div>
        <label className="flex items-center gap-2 text-sm">
          <input type="checkbox" checked={onlyWrong} onChange={(e) => setOnlyWrong(e.target.checked)} />
          Only wrong answers
        </label>
      </div>
      {shown.length === 0 && (
        <div className="text-sm text-slate-500 dark:text-slate-400">No wrong answers. Nice work.</div>
      )}
      {shown.map((q) => (
        <div
          key={q.id}
          className={`rounded-lg border bg-white p-4 dark:bg-slate-900 ${
            q.is_correct
              ? "border-emerald-200 dark:border-emerald-900"
              : "border-red-200 dark:border-red-900"
          }`}
        >
          <div className="mb-1 flex items-center gap-2 text-xs uppercase tracking-wide">
            <span className={q.is_correct ? "text-emerald-600" : "text-red-600"}>
              {q.is_correct ? "Correct" : q.student_answer_index === null ? "Unanswered" : "Wrong"}
            </span>
            <span className="text-slate-400">{q.topic}</span>
          </div>
          <div className="mb-2 font-medium">{q.question}</div>
          <ol className="space-y-0.5">
            {q.choices.map((choice, i) => {
              const isCorrect = i === q.correct_index;
              const picked = i === q.student_answer_index;
              return (
                <li
                  key={i}
                  className={`rounded px-2 py-0.5 text-sm ${
                    isCorrect
                      ? "bg-emerald-100 text-emerald-800 dark:bg-emerald-900/50 dark:text-emerald-300"
                      : picked
                        ? "bg-red-100 text-red-800 dark:bg-red-900/50 dark:text-red-300"
                        : "text-slate-600 dark:text-slate-300"
                  }`}
                >
                  {letter(i)}. {choice}
                  {picked && " ← your answer"}
                </li>
              );
            })}
          </ol>
          {!q.is_correct && (
            <div className="mt-2 text-xs text-slate-500 dark:text-slate-400">
              Review the source this question came from:
            </div>
          )}
          <SourceRefs refs={q.source_refs} />
        </div>
      ))}
    </div>
  );
}

export function Quiz() {
  const [text, setText] = useState("");
  const [fresh, setFresh] = useState(false);
  const [phase, setPhase] = useState<Phase>({ kind: "idle" });
  const [history, setHistory] = useState<QuizAttemptSummary[]>([]);
  const timer = useRef<number | null>(null);

  const loadHistory = useCallback(async () => {
    try {
      setHistory(await api.quizAttempts());
    } catch {
      // history is a convenience; the quiz still works without it
    }
  }, []);

  useEffect(() => {
    loadHistory();
    return () => {
      if (timer.current !== null) clearTimeout(timer.current);
    };
  }, [loadHistory]);

  const poll = useCallback(async (runId: number) => {
    try {
      const quiz = await api.quiz(runId);
      const status = quiz.run.status;
      if (status === "succeeded") {
        setPhase({ kind: "answering", quiz });
      } else if (status === "failed") {
        setPhase({ kind: "failed", message: quiz.run.error ?? "The quiz run failed." });
      } else {
        setPhase({ kind: "generating", runId, status });
        timer.current = window.setTimeout(() => poll(runId), POLL_MS);
      }
    } catch (e) {
      setPhase({ kind: "failed", message: String(e) });
    }
  }, []);

  async function start() {
    const request = text.trim();
    if (!request) return;
    if (timer.current !== null) clearTimeout(timer.current);
    try {
      const run = await api.startQuiz(request, fresh);
      setPhase({ kind: "generating", runId: run.id, status: run.status });
      poll(run.id);
    } catch (e) {
      setPhase({ kind: "failed", message: String(e) });
    }
  }

  async function openAttempt(id: number) {
    try {
      setPhase({ kind: "review", attempt: await api.quizAttempt(id) });
    } catch (e) {
      setPhase({ kind: "failed", message: String(e) });
    }
  }

  const generating = phase.kind === "generating";

  return (
    <div className="grid gap-6 lg:grid-cols-[1fr_16rem]">
      <div className="space-y-4">
        <h1 className="text-2xl font-semibold">Quiz</h1>
        <div className="space-y-2">
          <textarea
            value={text}
            onChange={(e) => setText(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) start();
            }}
            rows={3}
            maxLength={2000}
            placeholder="e.g. Quiz me on all content in unit 1 with 10 multiple choice questions"
            className="w-full rounded-md border border-slate-300 bg-white p-2 text-sm dark:border-slate-700 dark:bg-slate-900"
          />
          <div className="flex flex-wrap items-center gap-4">
            <button
              onClick={start}
              disabled={generating || !text.trim()}
              className="rounded-md bg-slate-900 px-4 py-2 text-sm text-white disabled:opacity-50 dark:bg-white dark:text-slate-900"
            >
              {generating ? "Generating…" : "Make my quiz"}
            </button>
            <label className="flex items-center gap-2 text-sm text-slate-600 dark:text-slate-300">
              <input type="checkbox" checked={fresh} onChange={(e) => setFresh(e.target.checked)} />
              New questions even if I asked this before
            </label>
          </div>
        </div>

        {phase.kind === "generating" && (
          <div className="text-sm text-slate-500 dark:text-slate-400">
            Run #{phase.runId}: {phase.status}… questions are written, then each one is checked
            against its source.
          </div>
        )}
        {phase.kind === "failed" && (
          <div className="rounded border border-red-200 bg-red-50 p-3 text-sm text-red-700 dark:border-red-900 dark:bg-red-950/40 dark:text-red-300">
            {phase.message}
          </div>
        )}
        {phase.kind === "answering" && (
          <>
            <CountNotice quiz={phase.quiz} />
            {phase.quiz.questions.length === 0 ? (
              <div className="text-sm text-slate-500 dark:text-slate-400">
                No questions could be verified for that request. Check that notes, slides or
                readings in that scope are tagged, or try a broader request.
              </div>
            ) : (
              <AnswerForm
                quiz={phase.quiz}
                onSubmitted={(attempt) => {
                  setPhase({ kind: "review", attempt });
                  loadHistory();
                }}
              />
            )}
          </>
        )}
        {phase.kind === "review" && <Review attempt={phase.attempt} />}
      </div>

      <aside className="space-y-2">
        <h2 className="text-sm font-semibold text-slate-500 dark:text-slate-400">Past attempts</h2>
        {history.length === 0 && (
          <div className="text-sm text-slate-400 dark:text-slate-500">None yet.</div>
        )}
        <ul className="space-y-1">
          {history.map((a) => (
            <li key={a.id}>
              <button
                onClick={() => openAttempt(a.id)}
                className="w-full rounded px-2 py-1 text-left text-sm hover:bg-slate-100 dark:hover:bg-slate-800"
              >
                <span className="font-medium">
                  {a.score ?? 0}/{a.total}
                </span>{" "}
                <span className="text-slate-500 dark:text-slate-400">{a.raw_request}</span>
              </button>
            </li>
          ))}
        </ul>
      </aside>
    </div>
  );
}
