// API client + shared types (mirrors backend/app/schemas/api.py)

export interface SourceRef {
  resource_item_id: number;
  excerpt?: string;
  evidence?: Record<string, unknown>;
}

// Archetype payloads all carry source_refs plus their own fields; extra
// fields (like status_item's optional `state`) are allowed by design.
export interface ItemPayload {
  source_refs: SourceRef[];
  [key: string]: unknown;
}

export interface OutputItem {
  id: number;
  archetype: string;
  position: number;
  payload: ItemPayload;
  verification_status: string;
  verifier_note: string | null;
}

export interface Manifest {
  agent_id: string;
  display_name: string;
  description: string;
  required_resource_tags: string[];
  optional_upstream_agents: string[];
  output_archetype: string;
  trigger: string;
  cacheable: boolean;
  dashboard_widget: boolean;
}

export interface AgentRun {
  id: number;
  agent_id: string;
  status: string;
  trigger: string;
  from_cache: boolean;
  reused_run_id: number | null;
  verification_summary: {
    items_total: number;
    items_dropped: number;
    notes: string[];
  } | null;
  error: string | null;
  created_at: string;
  finished_at: string | null;
}

export interface AgentInfo {
  manifest: Manifest;
  latest_run: AgentRun | null;
  stale: boolean;
}

export interface ToolCall {
  id: number;
  step: number;
  name: string;
  args: Record<string, unknown>;
  status: string;
  result_preview: string;
}

export interface DashboardCard {
  manifest: Manifest;
  run: AgentRun | null;
  items: OutputItem[];
  stale: boolean;
}

export interface ResourceItem {
  id: number;
  path: string;
  title: string;
  tags: string[];
  meta: Record<string, unknown>;
  content_preview: string;
}

export interface Resource {
  id: number;
  kind: string;
  locator: string;
  title: string;
  discovered_from_id: number | null;
  credential_ref: string | null;
  ingest_status: string;
  ingest_error: string | null;
  created_at: string;
  items: ResourceItem[];
}

export interface CostSummary {
  total_cost_usd: number;
  total_calls: number;
  by_purpose: Record<string, number>;
  by_agent: {
    agent_id: string;
    calls: number;
    input_tokens: number;
    output_tokens: number;
    cost_usd: number;
  }[];
  runs_requested: number;
  runs_from_cache: number;
}

export interface ResourceItemFull {
  id: number;
  resource_id: number;
  title: string;
  path: string;
  locator: string;
  kind: string;
  tags: string[];
  meta: Record<string, unknown>;
  content: string;
}

export interface QuizQuestion {
  output_item_id: number;
  question: string;
  choices: string[];
  topic: string;
}

export interface QuizRun {
  run: AgentRun;
  output_run_id: number | null;
  scope: string | null;
  requested_count: number | null;
  verified_count: number;
  questions: QuizQuestion[];
}

export interface QuizAttemptQuestion {
  id: number;
  question: string;
  choices: string[];
  correct_index: number;
  student_answer_index: number | null;
  is_correct: boolean;
  topic: string;
  source_refs: SourceRef[];
}

export interface QuizAttempt {
  id: number;
  raw_request: string;
  resolved_scope: { scope?: string; requested_count?: number; verified_count?: number } | null;
  agent_run_id: number | null;
  score: number | null;
  total: number;
  created_at: string;
  completed_at: string | null;
  questions: QuizAttemptQuestion[];
}

export interface QuizAttemptSummary {
  id: number;
  raw_request: string;
  score: number | null;
  total: number;
  created_at: string;
}

export type FlashcardGrade = "again" | "hard" | "good" | "easy";

export interface Flashcard {
  // null for a due card whose deck was regenerated without it (not gradeable)
  output_item_id: number | null;
  card_key: string;
  front: string;
  back: string;
  topic: string | null;
  lecture_number: number | null;
  source_refs: SourceRef[];
  box: number | null;
  review_count: number;
  last_grade: FlashcardGrade | null;
  due_at: string | null;
  is_due: boolean;
}

export interface FlashcardDeck {
  run: AgentRun;
  output_run_id: number | null;
  lecture_number: number | null;
  requested_count: number;
  verified_count: number;
  dropped_count: number;
  cards: Flashcard[];
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...init,
  });
  if (!response.ok) {
    const body = await response.text();
    throw new Error(`${response.status} ${response.statusText}: ${body}`);
  }
  if (response.status === 204) return undefined as T;
  return response.json() as Promise<T>;
}

export const api = {
  saveGitlabToken: (token: string) =>
    request<void>("/api/credentials/gitlab", { method: "PUT", body: JSON.stringify({ token }) }),
  tags: () => request<string[]>("/api/tags"),
  resources: () => request<Resource[]>("/api/resources"),
  createResource: (body: {
    kind: string;
    locator: string;
    title?: string;
    credential_ref?: string;
  }) => request<Resource>("/api/resources", { method: "POST", body: JSON.stringify(body) }),
  // File-picker path: uploads picked files (or a whole picked folder) and
  // registers them as one `file` resource.
  uploadResource: async (files: File[], title: string) => {
    const form = new FormData();
    for (const file of files) form.append("files", file);
    form.append(
      "relative_paths",
      JSON.stringify(
        files.map((f) => (f as File & { webkitRelativePath?: string }).webkitRelativePath || f.name),
      ),
    );
    form.append("title", title);
    const response = await fetch("/api/resources/upload", { method: "POST", body: form });
    if (!response.ok) {
      throw new Error(`${response.status} ${response.statusText}: ${await response.text()}`);
    }
    return response.json() as Promise<Resource>;
  },
  deleteResource: (id: number) =>
    request<void>(`/api/resources/${id}`, { method: "DELETE" }),
  reingestResource: (id: number) =>
    request<Resource>(`/api/resources/${id}/reingest`, { method: "POST" }),
  bulkUpdateTags: (resourceId: number, pathPrefix: string, tags: string[]) =>
    request<Resource>(`/api/resources/${resourceId}/bulk-tags`, {
      method: "PUT",
      body: JSON.stringify({ path_prefix: pathPrefix, tags }),
    }),
  updateItemTags: (itemId: number, tags: string[]) =>
    request<ResourceItem>(`/api/resource-items/${itemId}/tags`, {
      method: "PUT",
      body: JSON.stringify({ tags }),
    }),
  resourceItem: (id: number) => request<ResourceItemFull>(`/api/resource-items/${id}`),
  dashboard: () => request<DashboardCard[]>("/api/dashboard"),
  agents: () => request<AgentInfo[]>("/api/agents"),
  agentOutput: (agentId: string) => request<{run: AgentRun | null; items: OutputItem[]}>(`/api/agents/${agentId}/output`),
  toolCalls: (runId: number) => request<ToolCall[]>(`/api/runs/${runId}/tool-calls`),
  triggerRun: (agentId: string, payload?: Record<string, unknown>, force = false) =>
    request<AgentRun>(`/api/agents/${agentId}/runs`, {
      method: "POST",
      body: JSON.stringify({ payload: payload ?? null, force }),
    }),
  costs: () => request<CostSummary>("/api/costs/summary"),
  startQuiz: (text: string, force = false) =>
    request<AgentRun>("/api/quiz/runs", { method: "POST", body: JSON.stringify({ text, force }) }),
  quiz: (runId: number) => request<QuizRun>(`/api/quiz/runs/${runId}`),
  submitQuizAttempt: (runId: number, answers: Record<number, number | null>) =>
    request<QuizAttempt>("/api/quiz/attempts", {
      method: "POST",
      body: JSON.stringify({ run_id: runId, answers }),
    }),
  quizAttempts: () => request<QuizAttemptSummary[]>("/api/quiz/attempts"),
  quizAttempt: (id: number) => request<QuizAttempt>(`/api/quiz/attempts/${id}`),
  flashcardLectures: () => request<number[]>("/api/flashcards/lectures"),
  startDeck: (lectureNumber: number | null, maxCards: number, force = false) =>
    request<AgentRun>("/api/flashcards/runs", {
      method: "POST",
      body: JSON.stringify({ lecture_number: lectureNumber, max_cards: maxCards, force }),
    }),
  deck: (runId: number) => request<FlashcardDeck>(`/api/flashcards/runs/${runId}`),
  gradeCard: (outputItemId: number, grade: FlashcardGrade) =>
    request<Flashcard>("/api/flashcards/reviews", {
      method: "POST",
      body: JSON.stringify({ output_item_id: outputItemId, grade }),
    }),
  dueCards: (lectureNumber: number | null) =>
    request<Flashcard[]>(
      lectureNumber === null
        ? "/api/flashcards/due"
        : `/api/flashcards/due?lecture_number=${lectureNumber}`,
    ),
};
