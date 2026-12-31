import { type components, createArgusClient } from "@argus/api-client";

export type Task = components["schemas"]["Task"];
export type TaskRead = components["schemas"]["TaskRead"];
export type TaskChanges = components["schemas"]["Changes"];
export type TaskSummary = components["schemas"]["TaskSummary"];
export type TaskState = components["schemas"]["TaskState"];
export type Delivery = components["schemas"]["Delivery"];
export type Agent = components["schemas"]["Agent"];
export type Decision = components["schemas"]["Decision"];
export type InboxItem = components["schemas"]["InboxItem"];
export type InboxGroup = components["schemas"]["InboxGroup"];
export type DecisionDetail = components["schemas"]["DecisionDetail"];
export type ArgusEvent = components["schemas"]["EventOut"];
export type Artifact = components["schemas"]["Artifact"];
export type TaskKind = components["schemas"]["TaskKind"];
export type Project = components["schemas"]["Project"];
export type ProjectStats = components["schemas"]["ProjectStats"];
export type Page = components["schemas"]["Page"];
export type PageListItem = components["schemas"]["PageListItem"];
export type Revision = components["schemas"]["Revision"];
export type Proposal = components["schemas"]["Proposal"];
export type SearchHit = components["schemas"]["SearchHit"];
export type Account = components["schemas"]["Account"];
export type ClaudeLogin = components["schemas"]["ClaudeLogin"];
export type GoogleLogin = components["schemas"]["GoogleLogin"];
export type Pool = components["schemas"]["Pool"];
export type PoolPatch = components["schemas"]["PoolPatch"];
export type PoolUpsert = components["schemas"]["PoolUpsert"];
export type SystemSummary = components["schemas"]["SystemSummary"];
export type Instance = components["schemas"]["Instance"];
export type FleetCapabilities = components["schemas"]["FleetCapabilities"];
export type FleetHealth = components["schemas"]["FleetHealth"];
export type WorkspaceCleanupSummary = components["schemas"]["WorkspaceCleanupSummary"];
export type Overview = components["schemas"]["Overview"];
export type OnboardingStatus = components["schemas"]["OnboardingStatus"];
export type LocalDetection = components["schemas"]["LocalDetection"];
export type LocalCandidate = components["schemas"]["LocalCandidate"];
export type LocalAccountView = components["schemas"]["LocalAccountView"];
export type LocalCheck = components["schemas"]["LocalCheck"];
export type LocalTestResult = components["schemas"]["LocalTestResult"];
export type Conversation = components["schemas"]["Conversation"];
export type Message = components["schemas"]["Message"];
export type ChatAttachment = components["schemas"]["ChatAttachment"];
export type AgentHygiene = components["schemas"]["AgentHygiene"];
export type EngineCatalog = components["schemas"]["EngineCatalog"];
export type ModelPolicy = components["schemas"]["ModelPolicy"];
export type TemplateCatalog = components["schemas"]["TemplateCatalog"];
export type WorkerTemplate = components["schemas"]["WorkerTemplate"];
export type CreateWorkerRequest = components["schemas"]["CreateWorkerRequest"];
export type PoolCapability = components["schemas"]["PoolCapability"];
export type ImportReport = components["schemas"]["ImportReport"];
export type ExportRequest = components["schemas"]["ExportRequest"];
export type GoalSummary = components["schemas"]["GoalSummary"];
export type GoalDetail = components["schemas"]["GoalDetail"];
export type GoalList = components["schemas"]["GoalList"];
export type GoalCriteriaReview = components["schemas"]["GoalCriteriaReview"];
export type CriterionInput = components["schemas"]["CriterionInput"];
export type GoalConfirmCriteria = components["schemas"]["GoalConfirmCriteria"];
export type ReviewedCriterion = components["schemas"]["ReviewedCriterion"];
export type GoalExcludedItem = components["schemas"]["GoalExcludedItem"];
export type MetEvidence = components["schemas"]["MetEvidence"];
export type GoalCriterion = components["schemas"]["GoalCriterion"];
export type GoalTaskLink = components["schemas"]["GoalTaskLink"];
export type GoalEvidence = components["schemas"]["GoalEvidence"];
export type GoalVerdict = components["schemas"]["GoalVerdict"];
export type GoalRevision = components["schemas"]["GoalRevision"];
export type GoalHistoryEntry = components["schemas"]["GoalHistoryEntry"];
export type GoalMode = components["schemas"]["GoalMode"];
export type GoalState = components["schemas"]["GoalState"];
export type GoalSourceKind = components["schemas"]["GoalSourceKind"];
export type CriterionStatus = components["schemas"]["CriterionStatus"];
export type EvidenceKind = components["schemas"]["EvidenceKind"];
export type VerdictKind = components["schemas"]["VerdictKind"];
export type GoalSpecPreviewResponse = components["schemas"]["GoalSpecPreviewResponse"];
export type ProjectSpecItem = components["schemas"]["ProjectSpecItem"];
export type ProjectSpecStatus = components["schemas"]["ProjectSpecStatus"];
export type ProjectSpecsResponse = components["schemas"]["ProjectSpecsResponse"];
export type GoalSpecCompareResponse = components["schemas"]["GoalSpecCompareResponse"];
export type MergeQueueEntry = components["schemas"]["MergeQueueEntry"];
export type MergeQueueEvidence = components["schemas"]["MergeQueueEvidence"];
export type MergeQueueHalt = components["schemas"]["MergeQueueHalt"];
export type MergeQueueStatus = components["schemas"]["MergeQueueStatus"];
export type MergeQueueLanding = components["schemas"]["MergeQueueLanding"];
export type TaskGoalLink = components["schemas"]["TaskGoalLink"];

const TOKEN_KEY = "argus.token";

/** Prefer sessionStorage; migrate a leftover localStorage value once on read. */
export function loadToken(): string | null {
  try {
    const fromSession = sessionStorage.getItem(TOKEN_KEY);
    if (fromSession) return fromSession;
    const fromLocal = localStorage.getItem(TOKEN_KEY);
    if (fromLocal) {
      sessionStorage.setItem(TOKEN_KEY, fromLocal);
      localStorage.removeItem(TOKEN_KEY);
      return fromLocal;
    }
    return null;
  } catch {
    return null;
  }
}

export function saveToken(token: string | null): void {
  try {
    localStorage.removeItem(TOKEN_KEY);
    if (token) sessionStorage.setItem(TOKEN_KEY, token);
    else sessionStorage.removeItem(TOKEN_KEY);
  } catch {
    // Storage unavailable (private mode): the token lives for this page only.
  }
}

let currentToken = loadToken();
let onUnauthorized: () => void = () => {};

export function setToken(token: string | null): void {
  currentToken = token;
  saveToken(token);
}

export function handleUnauthorized(callback: () => void): void {
  onUnauthorized = callback;
}

export const api = createArgusClient({ token: () => currentToken });

export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    message: string,
    readonly details: string[] = [],
  ) {
    super(message);
  }
}

interface ErrorBody {
  detail?:
    | { code?: string; message?: string; details?: string[] }
    | { loc?: (string | number)[]; msg?: string }[]
    | string;
}

/** Unwrap an openapi-fetch result: return data or throw an ApiError. */
export async function call<T>(
  request: Promise<{ data?: T; error?: unknown; response: Response }>,
): Promise<T> {
  const { data, error, response } = await request;
  if (response.status === 401) onUnauthorized();
  if (error !== undefined || !response.ok) {
    const detail = (error as ErrorBody | undefined)?.detail;
    if (Array.isArray(detail)) {
      // FastAPI's own 422: one `<field path>: <why>` detail per rejected field.
      const details = detail.map(
        (d) => `${(d.loc ?? []).filter((x) => x !== "body").join(".")}: ${d.msg ?? "invalid"}`,
      );
      throw new ApiError(response.status, "validation_error", "The request was rejected", details);
    }
    if (typeof detail === "object" && detail !== null) {
      throw new ApiError(
        response.status,
        detail.code ?? "error",
        detail.message ?? response.statusText,
        detail.details,
      );
    }
    throw new ApiError(response.status, "error", String(detail ?? response.statusText));
  }
  return data as T;
}

/** A failed raw fetch (blob or multipart) becomes the same ApiError `call` throws. */
async function rawFailure(response: Response): Promise<ApiError> {
  if (response.status === 401) onUnauthorized();
  const body = (await response.json().catch(() => ({}))) as ErrorBody;
  const detail = body.detail;
  if (typeof detail === "object" && detail !== null && !Array.isArray(detail)) {
    return new ApiError(
      response.status,
      detail.code ?? "error",
      detail.message ?? response.statusText,
      detail.details,
    );
  }
  return new ApiError(response.status, "error", response.statusText);
}

function authHeaders(): Record<string, string> {
  return currentToken ? { Authorization: `Bearer ${currentToken}` } : {};
}

/** The export zip as a blob plus the file name the server chose. */
export async function downloadInstanceExport(
  body: ExportRequest,
): Promise<{ blob: Blob; filename: string }> {
  const response = await fetch("/api/admin/export", {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify(body),
  });
  if (!response.ok) throw await rawFailure(response);
  const disposition = response.headers.get("content-disposition") ?? "";
  const filename = /filename="?([^";]+)"?/.exec(disposition)?.[1] ?? "argus-export.zip";
  return { blob: await response.blob(), filename };
}

/** Upload an export zip; `dryRun` runs every check and writes nothing. */
export async function uploadInstanceImport(
  file: File,
  passphrase: string,
  dryRun: boolean,
): Promise<ImportReport> {
  const form = new FormData();
  form.append("file", file);
  if (passphrase) form.append("passphrase", passphrase);
  const response = await fetch(`/api/admin/import?dry_run=${dryRun}`, {
    method: "POST",
    headers: authHeaders(),
    body: form,
  });
  if (!response.ok) throw await rawFailure(response);
  return (await response.json()) as ImportReport;
}

/**
 * The newest tasks, following the API's cursor for up to `pages` pages of 100.
 * Archived tasks are left out unless `archived` asks for exactly those. `states`
 * keeps only tasks in those states.
 */
export async function newestTasks(
  pages = 5,
  archived = false,
  opts?: {
    signal?: AbortSignal;
    states?: TaskState[];
    project?: string;
    /** Literal text search over title and spec, applied by the server on every page. */
    q?: string;
    /** Leave out `code_review` children (the server also badges their parents). */
    hideReviewChildren?: boolean;
    onPage?: (page: { items: TaskSummary[]; total: number }) => void;
  },
): Promise<{ items: TaskSummary[]; total: number }> {
  const items: TaskSummary[] = [];
  let cursor: string | undefined;
  let total = 0;
  for (let n = 0; n < pages; n++) {
    const page = await call(
      api.GET("/api/tasks", {
        params: {
          query: {
            limit: 100,
            cursor,
            archived,
            state: opts?.states,
            q: opts?.q,
            project: opts?.project,
            hide_review_children: opts?.hideReviewChildren || undefined,
          },
        },
        signal: opts?.signal,
      }),
    );
    // The default view is summary; only view=compact rows lack these fields.
    items.push(...(page.items as TaskSummary[]));
    total = page.total;
    opts?.onPage?.({ items: items.slice(), total });
    if (!page.next_cursor) break;
    cursor = page.next_cursor;
  }
  return { items, total };
}

/** States a task leaves only by finishing; the rest still need someone's attention. */
export const ENDED_STATES: TaskState[] = ["succeeded", "failed", "cancelled"];
const ACTIVE_STATES: TaskState[] = [
  "awaiting_approval",
  "pending",
  "blocked",
  "ready",
  "claimed",
  "in_review",
];

/** `loading` while the ended tasks have not arrived: their totals are not known yet. */
export type TaskBoard = { items: TaskSummary[]; total: number; loading?: boolean };

/**
 * The tasks board: the newest tasks of the active and of the ended states, read as two
 * cursor chains in parallel. `onPage` first fires once the active tasks (few, and the
 * ones that matter) are in, so the board paints after one round trip rather than
 * after the first page of everything. With `states` only those states are requested; with
 * `q` the server filters too. Either way one cursor chain reads the board, and a failed read
 * throws and is never returned as an empty board.
 */
export async function boardTasks(
  archived = false,
  opts?: {
    signal?: AbortSignal;
    states?: TaskState[];
    project?: string;
    q?: string;
    onPage?: (board: TaskBoard) => void;
  },
): Promise<TaskBoard> {
  // An empty query is no query: the board stays hidden-review and the full split applies.
  const q = opts?.q || undefined;
  // A state or text filter is one chain; the active/ended split is for the full board.
  if (opts && (opts.states?.length || q !== undefined)) {
    const found = await newestTasks(5, archived, {
      signal: opts.signal,
      states: opts.states?.length ? opts.states : undefined,
      project: opts.project,
      q,
      // Search stays literal: it still finds review children.
      hideReviewChildren: q === undefined,
      onPage: (page) => opts.onPage?.({ ...page, loading: false }),
    });
    return { ...found, loading: false };
  }
  type Loaded = { items: TaskSummary[]; total: number };
  let active: Loaded | undefined;
  let ended: Loaded | undefined;
  const merged = (): TaskBoard => ({
    items: [...(active?.items ?? []), ...(ended?.items ?? [])],
    total: (active?.total ?? 0) + (ended?.total ?? 0),
    loading: ended === undefined,
  });
  const chain = (states: TaskState[], keep: (page: Loaded) => void) =>
    newestTasks(5, archived, {
      signal: opts?.signal,
      states,
      project: opts?.project,
      hideReviewChildren: true,
      onPage: (page) => {
        keep(page);
        if (active) opts?.onPage?.(merged());
      },
    });
  await Promise.all([
    chain(ACTIVE_STATES, (page) => {
      active = page;
    }),
    chain(ENDED_STATES, (page) => {
      ended = page;
    }),
  ]);
  return { ...merged(), loading: false };
}

/** Upload a file onto a conversation; pass the returned id when posting the message. */
export async function uploadConversationFile(
  conversationId: string,
  file: File,
): Promise<ChatAttachment> {
  const params = new URLSearchParams({ filename: file.name });
  const res = await fetch(`/api/conversations/${conversationId}/attachments?${params}`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${currentToken}`,
      "Content-Type": file.type || "application/octet-stream",
    },
    body: file,
  });
  if (res.status === 401) onUnauthorized();
  if (!res.ok) {
    let message = res.statusText;
    try {
      const err = (await res.json()) as ErrorBody;
      const detail = err.detail;
      if (typeof detail === "object" && detail !== null && "message" in detail) {
        message = String(detail.message ?? message);
      }
    } catch {
      // keep statusText
    }
    throw new ApiError(res.status, "error", message);
  }
  return res.json() as Promise<ChatAttachment>;
}

/** Fetch an authenticated file (artifacts) and trigger a download. */
export async function download(path: string, filename: string): Promise<void> {
  const res = await fetch(path, { headers: { Authorization: `Bearer ${currentToken}` } });
  if (!res.ok) throw new ApiError(res.status, "error", res.statusText);
  const url = URL.createObjectURL(await res.blob());
  const a = Object.assign(document.createElement("a"), { href: url, download: filename });
  a.click();
  URL.revokeObjectURL(url);
}

/** GET a plain-text endpoint with auth (e.g. container logs). */
export async function fetchText(path: string): Promise<string> {
  const res = await fetch(path, { headers: { Authorization: `Bearer ${currentToken}` } });
  if (res.status === 401) onUnauthorized();
  if (!res.ok) throw new ApiError(res.status, "error", await res.text());
  return res.text();
}

export function token(): string | null {
  return currentToken;
}

/** Codes of the 422s the server returns for a search it will not run. */
const SEARCH_VALIDATION: Record<string, string> = {
  query_empty: "Enter a word to search for.",
  query_too_broad: "Use at most 8 words, each at most 64 characters.",
};

/** What the board says about a failed read: a rejected search apart from a failed request. */
export function searchErrorMessage(err: Error): { kind: "validation" | "failure"; text: string } {
  if (err instanceof ApiError && err.status === 422 && err.code in SEARCH_VALIDATION) {
    return { kind: "validation", text: SEARCH_VALIDATION[err.code] as string };
  }
  return { kind: "failure", text: `Could not load tasks: ${err.message}` };
}
