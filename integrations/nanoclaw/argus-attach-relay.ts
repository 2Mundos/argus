/**
 * Host side of `argus-task attach` (docs/specs/task-helpers.spec.md 3.10).
 *
 * The worker holds no Argus credential. `argus-task attach` (in the session container)
 * copies the file into a spool directory in the agent group's directory, appends a request
 * line to a file there, and waits for a receipt. This module reads those requests for the
 * claimed task and attempt, hands the spooled bytes to `store` (the channel's upload with the
 * host's token), and appends a durable receipt. The host never opens a path the worker names,
 * only `<spool>/<nonce>`, and never trusts the worker's size or hash: it hashes what it read.
 *
 * Every file here is untrusted input in a directory the container can write: plain files
 * only, no links, and the receipt is rebuilt field by field from host-held values. The
 * engine is argus-spool-relay.ts; this file is what is specific to attaching.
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
export const ATTACH_REQUESTS_FILE = "argus-task-attach.jsonl";
export const ATTACH_RECEIPTS_FILE = "argus-task-attach-receipts.jsonl";
export const ATTACH_STATUS_FILE = "argus-task-attach-status.json";
export const ATTACH_SPOOL_DIR = "argus-task-attach-spool";
export const ATTACH_PROTOCOL = 1;
export const ATTACH_CAPABILITY = "artifact-attach";
/** Below the API's artifact_max_bytes (100 MiB): the host holds the bytes in memory to upload. */
export const ATTACH_MAX_BYTES = 25 * 1024 * 1024;
/** The roles the API accepts (ArtifactRole in artifacts/service.py). */
export const ATTACH_ROLES = ["report", "delegate_report", "policy_snapshot", "qa_receipt", "other"];

const BRIDGE: Bridge = {
  label: "Attach",
  requestType: "attach",
  capability: ATTACH_CAPABILITY,
  protocol: ATTACH_PROTOCOL,
  requestsFile: ATTACH_REQUESTS_FILE,
  receiptsFile: ATTACH_RECEIPTS_FILE,
  statusFile: ATTACH_STATUS_FILE,
  spoolDir: ATTACH_SPOOL_DIR,
  maxRequests: 50,
  lineMax: 4096,
};

export type AttachTask = SpoolTask;

export interface AttachRequest extends SpoolRequest {
  name: string;
  role: string | null;
}

interface AttachFields {
  artifact_id: string;
  name: string;
  role: string | null;
  bytes: number;
  sha256: string;
  duplicate: boolean;
  renamed: boolean;
}

/** What the channel recorded for a request; `ok: false` leaves nothing recorded. */
export type AttachStored = Stored<AttachFields>;

const build: Build<AttachRequest> = (rec, base): AttachRequest | Refusal => {
  if (typeof rec.name !== "string" || !rec.name || rec.name.length > 255)
    return refuse("invalid_request", "name must be a string of 1 to 255 characters");
  const role = rec.role ?? null;
  if (role !== null && (typeof role !== "string" || !ATTACH_ROLES.includes(role)))
    return refuse("invalid_request", `role must be one of ${ATTACH_ROLES.join(", ")}`);
  return { ...base, name: rec.name, role };
};

/** The request a line carries, or the reason it cannot be served (see parseSpoolRequest). */
export function parseAttachRequest(
  raw: string,
  task: AttachTask,
  maxBytes = ATTACH_MAX_BYTES,
): Parsed<AttachRequest> {
  return parseSpoolRequest(raw, BRIDGE, task, maxBytes, build);
}

/** Create the spool directory empty (anything the last attempt left is removed). */
export const resetAttachSpool = (dir: string): Promise<string> => resetSpool(dir, ATTACH_SPOOL_DIR);

/**
 * Serves attach requests for the claimed task and attempt. `store` records the artifact
 * (and maps the API's errors to a refusal); `active` says whether the claim is still the
 * one in flight, so a late request never reaches the next one.
 */
export function createAttachRelay(opts: {
  dir: string;
  task: AttachTask;
  active: () => boolean;
  store: (req: AttachRequest & { data: Buffer }) => Promise<AttachStored>;
  maxBytes?: number;
  now?: () => number;
  /** Where to say what was refused (the channel passes its logger); never gets file bytes. */
  warn?: (message: string, fields: Record<string, unknown>) => void;
}) {
  return createSpoolRelay<AttachRequest, AttachFields>({
    bridge: BRIDGE,
    dir: opts.dir,
    task: opts.task,
    active: opts.active,
    maxBytes: opts.maxBytes ?? ATTACH_MAX_BYTES,
    build,
    store: opts.store,
    receiptFields: (s) => ({
      artifact_id: s.artifact_id,
      name: s.name,
      role: s.role,
      bytes: s.bytes,
      sha256: s.sha256,
      duplicate: s.duplicate,
      renamed: s.renamed,
    }),
    offer: () => ({ roles: ATTACH_ROLES }),
    now: opts.now,
    warn: opts.warn,
  });
}
