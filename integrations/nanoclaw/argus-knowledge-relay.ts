/**
 * Host side of `argus-task knowledge write` (docs/specs/task-helpers.spec.md 3.11): the file
 * bridge in argus-spool-relay.ts with the knowledge API's page create as its `store`.
 *
 * The page is written with the worker's own credentials, so Argus records `agent:<id>` as its
 * author, which is what the `knowledge` deliverable gate looks for. The page body is the
 * spooled file; the other fields ride in the request line, bounded here.
 * Mirrors apps/worker/src/argus_worker/relays/knowledge.py; keep the two in step.
 */
import {
  type Bridge,
  type Build,
  createSpoolRelay,
  type Parsed,
  parseSpoolRequest,
  type Refusal,
  refuse,
  resetSpool,
  type SpoolRequest,
  type SpoolTask,
  type Stored,
} from "./argus-spool-relay.js";

/** Bridge files in the group directory; keep in step with argus-task.mjs. */
export const KNOWLEDGE_REQUESTS_FILE = "argus-task-knowledge.jsonl";
export const KNOWLEDGE_RECEIPTS_FILE = "argus-task-knowledge-receipts.jsonl";
export const KNOWLEDGE_STATUS_FILE = "argus-task-knowledge-status.json";
export const KNOWLEDGE_SPOOL_DIR = "argus-task-knowledge-spool";
export const KNOWLEDGE_PROTOCOL = 1;
export const KNOWLEDGE_CAPABILITY = "knowledge-write";
/** The API's page body limit (PageContent.body, 200 000 characters): bytes bound characters. */
export const KNOWLEDGE_MAX_BYTES = 200_000;
export const KNOWLEDGE_MAX_TAGS = 20;
export const KNOWLEDGE_MAX_TAG_LENGTH = 64;
const PROJECT = /^[a-z0-9][a-z0-9_-]{0,63}$/;

const BRIDGE: Bridge = {
  label: "Knowledge",
  requestType: "knowledge",
  capability: KNOWLEDGE_CAPABILITY,
  protocol: KNOWLEDGE_PROTOCOL,
  requestsFile: KNOWLEDGE_REQUESTS_FILE,
  receiptsFile: KNOWLEDGE_RECEIPTS_FILE,
  statusFile: KNOWLEDGE_STATUS_FILE,
  spoolDir: KNOWLEDGE_SPOOL_DIR,
  maxRequests: 20,
  lineMax: 16 * 1024, // title, summary, tags and reason can fill several KiB
};

export type KnowledgeTask = SpoolTask;

export interface KnowledgeRequest extends SpoolRequest {
  title: string;
  summary: string;
  tags: string[];
  reason: string;
  project: string | null;
}

interface KnowledgeFields {
  status: "published" | "proposed";
  page_id: string | null;
  proposal_id: string | null;
  revision: number | null;
  project: string;
  slug: string;
  title: string;
  bytes: number;
  sha256: string;
}

/** What the API recorded for a request; `ok: false` leaves nothing recorded. */
export type KnowledgeStored = Stored<KnowledgeFields>;

const text = (rec: Record<string, unknown>, key: string, limit: number): string | Refusal => {
  const value = rec[key] ?? "";
  if (typeof value !== "string" || value.length > limit)
    return refuse("invalid_request", `${key} must be a string of at most ${limit} characters`);
  return value;
};

const isRefusal = (x: unknown): x is Refusal => typeof x === "object" && x !== null;

const build: Build<KnowledgeRequest> = (rec, base) => {
  const title = rec.title;
  if (typeof title !== "string" || !title.trim() || title.length > 200)
    return refuse("invalid_request", "title must be a string of 1 to 200 characters");
  const summary = text(rec, "summary", 500);
  if (isRefusal(summary)) return summary;
  const reason = text(rec, "reason", 2000);
  if (isRefusal(reason)) return reason;
  const tags = rec.tags ?? [];
  if (
    !Array.isArray(tags) ||
    tags.length > KNOWLEDGE_MAX_TAGS ||
    !tags.every(
      (t) => typeof t === "string" && t.length > 0 && t.length <= KNOWLEDGE_MAX_TAG_LENGTH,
    )
  )
    return refuse(
      "invalid_request",
      `tags must be at most ${KNOWLEDGE_MAX_TAGS} strings of 1 to ${KNOWLEDGE_MAX_TAG_LENGTH} characters`,
    );
  const project = rec.project ?? null;
  if (project !== null && (typeof project !== "string" || !PROJECT.test(project)))
    return refuse("invalid_request", "project must be a project slug");
  return { ...base, title, summary, tags: tags as string[], reason, project };
};

/** The request a line carries, or the reason it cannot be served (see parseSpoolRequest). */
export function parseKnowledgeRequest(
  raw: string,
  task: KnowledgeTask,
  maxBytes = KNOWLEDGE_MAX_BYTES,
): Parsed<KnowledgeRequest> {
  return parseSpoolRequest(raw, BRIDGE, task, maxBytes, build);
}

/** Create the spool directory empty (anything the last attempt left is removed). */
export const resetKnowledgeSpool = (dir: string): Promise<string> =>
  resetSpool(dir, KNOWLEDGE_SPOOL_DIR);

/**
 * Serves knowledge write requests for the claimed task and attempt. `store` gets the request
 * plus `body` (the spooled text) and returns what the API recorded, or a refusal.
 */
export function createKnowledgeRelay(opts: {
  dir: string;
  task: KnowledgeTask;
  active: () => boolean;
  store: (req: KnowledgeRequest & { body: string }) => Promise<KnowledgeStored>;
  maxBytes?: number;
  now?: () => number;
  /** Where to say what was refused (the channel passes its logger); never gets the body. */
  warn?: (message: string, fields: Record<string, unknown>) => void;
}) {
  const decoder = new TextDecoder("utf-8", { fatal: true });
  return createSpoolRelay<KnowledgeRequest, KnowledgeFields>({
    bridge: BRIDGE,
    dir: opts.dir,
    task: opts.task,
    active: opts.active,
    maxBytes: opts.maxBytes ?? KNOWLEDGE_MAX_BYTES,
    build,
    store: async ({ data, ...req }) => {
      let body: string;
      try {
        body = decoder.decode(data);
      } catch {
        return {
          ok: false,
          code: "invalid_request",
          message: "the body must be UTF-8 text",
          retryable: false,
        };
      }
      return opts.store({ ...req, body });
    },
    receiptFields: (s) => ({
      status: s.status,
      page_id: s.page_id,
      proposal_id: s.proposal_id,
      revision: s.revision,
      project: s.project,
      slug: s.slug,
      title: s.title,
      bytes: s.bytes,
      sha256: s.sha256,
    }),
    offer: () => ({ max_tags: KNOWLEDGE_MAX_TAGS, max_tag_length: KNOWLEDGE_MAX_TAG_LENGTH }),
    now: opts.now,
    warn: opts.warn,
  });
}
