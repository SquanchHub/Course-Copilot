import { useCallback, useEffect, useRef, useState } from "react";
import { SourceRefs } from "../archetypes/SourceRefs";
import { api, type Flashcard, type FlashcardDeck, type FlashcardGrade } from "../lib/api";

type Phase =
  | { kind: "idle" }
  | { kind: "generating"; runId: number; status: string }
  | { kind: "failed"; message: string }
  | { kind: "deck"; deck: FlashcardDeck }
  | { kind: "due"; cards: Flashcard[] };

const POLL_MS = 1500;
const DEFAULT_CARDS = 12;
const MAX_CARDS = 25;

const GRADES: { grade: FlashcardGrade; label: string; key: string; hint: string; className: string }[] = [
  {
    grade: "again",
    label: "Again",
    key: "1",
    hint: "back to box 1, shown again this session",
    className: "border-red-300 text-red-700 hover:bg-red-50 dark:border-red-900 dark:text-red-300 dark:hover:bg-red-950/40",
  },
  {
    grade: "hard",
    label: "Hard",
    key: "2",
    hint: "same box, due tomorrow",
    className: "border-amber-300 text-amber-700 hover:bg-amber-50 dark:border-amber-900 dark:text-amber-300 dark:hover:bg-amber-950/40",
  },
  {
    grade: "good",
    label: "Good",
    key: "3",
    hint: "up one box",
    className: "border-emerald-300 text-emerald-700 hover:bg-emerald-50 dark:border-emerald-900 dark:text-emerald-300 dark:hover:bg-emerald-950/40",
  },
  {
    grade: "easy",
    label: "Easy",
    key: "4",
    hint: "up two boxes",
    className: "border-blue-300 text-blue-700 hover:bg-blue-50 dark:border-blue-900 dark:text-blue-300 dark:hover:bg-blue-950/40",
  },
];

function lectureLabel(n: number | null) {
  return n === null ? "all lectures" : `lecture ${n}`;
}

// The backend stores naive UTC datetimes; read them as UTC.
function parseUtc(iso: string) {
  return new Date(/[zZ]|[+-]\d\d:\d\d$/.test(iso) ? iso : `${iso}Z`);
}

function dueIn(card: Flashcard) {
  if (card.is_due || card.due_at === null) return "due now";
  const days = Math.round((parseUtc(card.due_at).getTime() - Date.now()) / 86_400_000);
  if (days <= 0) return "due later today";
  if (days === 1) return "due tomorrow";
  return `due in ${days} days`;
}

function DeckNotice({ deck }: { deck: FlashcardDeck }) {
  const short = deck.verified_count < deck.requested_count;
  return (
    <div
      className={`rounded border p-3 text-sm ${
        short
          ? "border-amber-200 bg-amber-50 text-amber-800 dark:border-amber-900 dark:bg-amber-950/40 dark:text-amber-300"
          : "border-slate-200 bg-white text-slate-600 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-300"
      }`}
    >
      <strong>
        {deck.verified_count} of {deck.requested_count}
      </strong>{" "}
      requested cards could be verified · {lectureLabel(deck.lecture_number)}
      {deck.dropped_count > 0 && (
        <>
          {" "}
          · {deck.dropped_count} generated card{deck.dropped_count === 1 ? "" : "s"} failed the
          source check and {deck.dropped_count === 1 ? "was" : "were"} left out
        </>
      )}
      {deck.run.from_cache && <> · material unchanged since last time, served from cache</>}
    </div>
  );
}

/** One card at a time: flip, grade, next. "Again" puts the card back at the end. */
function Study({ cards, onDone }: { cards: Flashcard[]; onDone: () => void }) {
  const [queue, setQueue] = useState<Flashcard[]>(cards);
  const [flipped, setFlipped] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [results, setResults] = useState<Record<string, Flashcard>>({});
  const [reviews, setReviews] = useState(0);
  const card = queue[0];
  const finished = queue.length === 0;

  const grade = useCallback(
    async (g: FlashcardGrade) => {
      if (!card || card.output_item_id === null || busy) return;
      setBusy(true);
      setError(null);
      try {
        const updated = await api.gradeCard(card.output_item_id, g);
        setResults((r) => ({ ...r, [card.card_key]: updated }));
        setReviews((n) => n + 1);
        const rest = queue.slice(1);
        const next = g === "again" ? [...rest, updated] : rest;
        setQueue(next);
        setFlipped(false);
        if (next.length === 0) onDone();
      } catch (e) {
        setError(String(e));
      } finally {
        setBusy(false);
      }
    },
    [card, busy, queue, onDone],
  );

  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      const target = e.target as HTMLElement | null;
      if (target && ["INPUT", "TEXTAREA", "SELECT"].includes(target.tagName)) return;
      if (finished) return;
      if (e.key === " " || e.key === "Enter") {
        e.preventDefault();
        setFlipped((f) => !f);
      } else if (flipped) {
        const match = GRADES.find((x) => x.key === e.key);
        if (match) grade(match.grade);
      }
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [finished, flipped, grade]);

  if (finished) {
    const done = Object.values(results);
    const counts = GRADES.map(({ grade: g, label }) => ({
      label,
      n: done.filter((c) => c.last_grade === g).length,
    }));
    return (
      <div className="rounded-lg border border-slate-200 bg-white p-4 dark:border-slate-800 dark:bg-slate-900">
        <div className="text-lg font-semibold">Session done</div>
        <div className="text-sm text-slate-500 dark:text-slate-400">
          {done.length} card{done.length === 1 ? "" : "s"}, {reviews} review
          {reviews === 1 ? "" : "s"} · final grades:{" "}
          {counts
            .filter((c) => c.n > 0)
            .map((c) => `${c.n} ${c.label}`)
            .join(", ")}
        </div>
        <ul className="mt-3 space-y-1 text-sm">
          {done.map((c) => (
            <li key={c.card_key} className="flex justify-between gap-4">
              <span className="truncate">{c.front}</span>
              <span className="shrink-0 text-slate-500 dark:text-slate-400">
                box {c.box} · {dueIn(c)}
              </span>
            </li>
          ))}
        </ul>
      </div>
    );
  }

  const position = Object.keys(results).length + 1;
  return (
    <div className="space-y-3">
      <div className="flex items-center justify-between text-xs text-slate-500 dark:text-slate-400">
        <span>
          {queue.length} card{queue.length === 1 ? "" : "s"} left
          {position > 1 && <> · {Object.keys(results).length} reviewed</>}
        </span>
        <span>
          {card.topic && <>{card.topic} · </>}
          {card.box === null ? "new card" : `box ${card.box} of 5`}
        </span>
      </div>
      <button
        onClick={() => setFlipped((f) => !f)}
        className="flex min-h-48 w-full flex-col rounded-lg border border-slate-200 bg-white p-6 text-left shadow-sm hover:border-slate-300 dark:border-slate-800 dark:bg-slate-900 dark:hover:border-slate-700"
      >
        <span className="text-xs uppercase tracking-wide text-slate-400 dark:text-slate-500">
          {flipped ? "Back" : "Front"} · space to flip
        </span>
        <span className="mt-3 whitespace-pre-wrap text-lg">{flipped ? card.back : card.front}</span>
      </button>
      {flipped ? (
        <>
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
            {GRADES.map((g) => (
              <button
                key={g.grade}
                onClick={() => grade(g.grade)}
                disabled={busy}
                title={g.hint}
                className={`rounded-md border bg-white px-3 py-2 text-sm disabled:opacity-50 dark:bg-slate-900 ${g.className}`}
              >
                {g.label} <span className="text-xs opacity-60">({g.key})</span>
              </button>
            ))}
          </div>
          <div className="text-xs text-slate-500 dark:text-slate-400">Where this card came from:</div>
          <SourceRefs refs={card.source_refs} />
        </>
      ) : (
        <button
          onClick={() => setFlipped(true)}
          className="rounded-md bg-slate-900 px-4 py-2 text-sm text-white dark:bg-white dark:text-slate-900"
        >
          Show answer
        </button>
      )}
      {error && <div className="text-sm text-red-600 dark:text-red-400">{error}</div>}
    </div>
  );
}

export function Flashcards() {
  const [lectures, setLectures] = useState<number[]>([]);
  const [lecture, setLecture] = useState<number | null>(null);
  const [maxCards, setMaxCards] = useState(DEFAULT_CARDS);
  const [fresh, setFresh] = useState(false);
  const [phase, setPhase] = useState<Phase>({ kind: "idle" });
  const [due, setDue] = useState<Flashcard[]>([]);
  const [session, setSession] = useState(0);
  const timer = useRef<number | null>(null);

  const loadDue = useCallback(async () => {
    try {
      setDue(await api.dueCards(lecture));
    } catch {
      // the due list is a convenience; building a deck still works without it
    }
  }, [lecture]);

  useEffect(() => {
    api.flashcardLectures().then(setLectures).catch(() => setLectures([]));
    return () => {
      if (timer.current !== null) clearTimeout(timer.current);
    };
  }, []);

  useEffect(() => {
    loadDue();
  }, [loadDue]);

  const poll = useCallback(async (runId: number) => {
    try {
      const deck = await api.deck(runId);
      const status = deck.run.status;
      if (status === "succeeded") {
        setSession((s) => s + 1);
        setPhase({ kind: "deck", deck });
      } else if (status === "failed") {
        setPhase({ kind: "failed", message: deck.run.error ?? "The flashcard run failed." });
      } else {
        setPhase({ kind: "generating", runId, status });
        timer.current = window.setTimeout(() => poll(runId), POLL_MS);
      }
    } catch (e) {
      setPhase({ kind: "failed", message: String(e) });
    }
  }, []);

  async function start() {
    if (timer.current !== null) clearTimeout(timer.current);
    try {
      const run = await api.startDeck(lecture, maxCards, fresh);
      setPhase({ kind: "generating", runId: run.id, status: run.status });
      poll(run.id);
    } catch (e) {
      setPhase({ kind: "failed", message: String(e) });
    }
  }

  function reviewDue() {
    setSession((s) => s + 1);
    setPhase({ kind: "due", cards: due.filter((c) => c.output_item_id !== null) });
  }

  const generating = phase.kind === "generating";
  const gradeable = due.filter((c) => c.output_item_id !== null);
  const stranded = due.length - gradeable.length;

  return (
    <div className="grid gap-6 lg:grid-cols-[1fr_16rem]">
      <div className="space-y-4">
        <h1 className="text-2xl font-semibold">Flashcards</h1>
        <div className="flex flex-wrap items-end gap-4">
          <label className="text-sm">
            <span className="mb-1 block text-slate-500 dark:text-slate-400">Lecture</span>
            <select
              value={lecture ?? ""}
              onChange={(e) => setLecture(e.target.value === "" ? null : Number(e.target.value))}
              className="rounded-md border border-slate-300 bg-white px-2 py-1.5 dark:border-slate-700 dark:bg-slate-900"
            >
              <option value="">All lectures</option>
              {lectures.map((n) => (
                <option key={n} value={n}>
                  Lecture {n}
                </option>
              ))}
            </select>
          </label>
          <label className="text-sm">
            <span className="mb-1 block text-slate-500 dark:text-slate-400">Cards</span>
            <input
              type="number"
              min={1}
              max={MAX_CARDS}
              value={maxCards}
              onChange={(e) =>
                setMaxCards(Math.min(MAX_CARDS, Math.max(1, Number(e.target.value) || DEFAULT_CARDS)))
              }
              className="w-20 rounded-md border border-slate-300 bg-white px-2 py-1.5 dark:border-slate-700 dark:bg-slate-900"
            />
          </label>
          <button
            onClick={start}
            disabled={generating}
            className="rounded-md bg-slate-900 px-4 py-2 text-sm text-white disabled:opacity-50 dark:bg-white dark:text-slate-900"
          >
            {generating ? "Generating…" : "Make deck"}
          </button>
          <label className="flex items-center gap-2 pb-2 text-sm text-slate-600 dark:text-slate-300">
            <input type="checkbox" checked={fresh} onChange={(e) => setFresh(e.target.checked)} />
            New cards even if the material hasn't changed
          </label>
        </div>
        {lectures.length === 0 && (
          <div className="text-xs text-slate-500 dark:text-slate-400">
            No lecture numbers found on slides, activities, readings or notes yet, so decks use
            all tagged material.
          </div>
        )}

        {phase.kind === "generating" && (
          <div className="text-sm text-slate-500 dark:text-slate-400">
            Run #{phase.runId}: {phase.status}… cards are written, then each one is checked against
            its source.
          </div>
        )}
        {phase.kind === "failed" && (
          <div className="rounded border border-red-200 bg-red-50 p-3 text-sm text-red-700 dark:border-red-900 dark:bg-red-950/40 dark:text-red-300">
            {phase.message}
          </div>
        )}
        {phase.kind === "deck" && (
          <>
            <DeckNotice deck={phase.deck} />
            {phase.deck.cards.length === 0 ? (
              <div className="text-sm text-slate-500 dark:text-slate-400">
                No cards could be verified for {lectureLabel(phase.deck.lecture_number)}. Check that
                its slides, activities, readings or notes are tagged and carry that lecture number.
              </div>
            ) : (
              <Study key={session} cards={phase.deck.cards} onDone={loadDue} />
            )}
          </>
        )}
        {phase.kind === "due" && (
          <>
            <div className="rounded border border-slate-200 bg-white p-3 text-sm text-slate-600 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-300">
              Reviewing <strong>{phase.cards.length}</strong> due card
              {phase.cards.length === 1 ? "" : "s"} · {lectureLabel(lecture)}
            </div>
            <Study key={session} cards={phase.cards} onDone={loadDue} />
          </>
        )}
      </div>

      <aside className="space-y-2">
        <h2 className="text-sm font-semibold text-slate-500 dark:text-slate-400">
          Due for review · {lectureLabel(lecture)}
        </h2>
        {due.length === 0 ? (
          <div className="text-sm text-slate-400 dark:text-slate-500">Nothing due.</div>
        ) : (
          <>
            {gradeable.length > 0 && (
              <button
                onClick={reviewDue}
                className="w-full rounded-md border border-slate-300 px-3 py-1.5 text-sm hover:bg-slate-100 dark:border-slate-700 dark:hover:bg-slate-800"
              >
                Review {gradeable.length} due card{gradeable.length === 1 ? "" : "s"}
              </button>
            )}
            {stranded > 0 && (
              <div className="text-xs text-slate-500 dark:text-slate-400">
                {stranded} due card{stranded === 1 ? " is" : "s are"} no longer in a current deck.
                Make that lecture's deck again to review {stranded === 1 ? "it" : "them"}.
              </div>
            )}
            <ul className="space-y-1">
              {due.map((c) => (
                <li
                  key={c.card_key}
                  className={`truncate rounded px-2 py-1 text-sm ${
                    c.output_item_id === null ? "text-slate-400 dark:text-slate-500" : ""
                  }`}
                  title={c.front}
                >
                  {c.lecture_number !== null && (
                    <span className="mr-1 text-xs text-slate-400">L{c.lecture_number}</span>
                  )}
                  {c.front}
                </li>
              ))}
            </ul>
          </>
        )}
      </aside>
    </div>
  );
}
