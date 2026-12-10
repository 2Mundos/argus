/**
 * The file-bridge engine behind `argus-task attach` and `argus-task knowledge write`
 * (docs/specs/task-helpers.spec.md 3.10, 3.11).
 *
 * The worker holds no Argus credential. The CLI (in the session container) copies a payload
 * into a spool directory in the agent group's directory, appends a request line to a file there,
 * and waits for a receipt. This engine reads those requests for the claimed task and attempt,
 * hands the spooled bytes to `store` (the channel's call with the host's token), and appends a
 * durable receipt. The host never opens a path the worker names, only `<spool>/<nonce>`, and
 * never trusts the worker's size or hash: it hashes what it read.
 *
 * Every file here is untrusted input in a directory the container can write: plain files
 * only, no links, and the receipt is rebuilt field by field from host-held values.
 * Mirrors apps/worker/src/argus_worker/relays/spool.py; keep the two in step.
 */
import { createHash } from "node:crypto";
import { constants as fsc } from "node:fs";
import { chmod, lstat, mkdir, open, rename, rm, unlink } from "node:fs/promises";
import path from "node:path";

const READ_MAX = 256 * 1024; // of the request file per poll
const HEX32 = /^[0-9a-f]{32}$/;
const HEX64 = /^[0-9a-f]{64}$/;

export interface SpoolTask {
  id: string;
  attempt: number;
}

export interface Bridge {
  /** Said in log lines ("Attach", "Knowledge"). */
  label: string;
  /** The `type` of a request line. */
  requestType: string;
  capability: string;
  protocol: number;
  requestsFile: string;
  receiptsFile: string;
  statusFile: string;
  spoolDir: string;
  /** Requests served per attempt; a retryable failure does not use one up. */
  maxRequests: number;
  /** Longest request line read. */
  lineMax: number;
}

/** The fields every request carries; a bridge adds its own. */
export interface SpoolRequest {
  request_id: string;
  nonce: string;
  bytes: number;
  sha256: string;
}

export type Refusal = { code: string; message: string; retryable: boolean };
export const refuse = (code: string, message: string, retryable = false): Refusal => ({
  code,
  message,
  retryable,
});

export type Parsed<R extends SpoolRequest> =
  | { request: R }
  | { ids: Partial<SpoolRequest>; refusal: Refusal }
  | null;

/** A bridge's own checks of a request that passed the common ones. */
export type Build<R extends SpoolRequest> = (
  rec: Record<string, unknown>,
  base: SpoolRequest,
) => R | Refusal;

/** What the channel recorded for a request; `ok: false` leaves nothing recorded. */
export type Stored<F> = ({ ok: true } & F) | ({ ok: false } & Refusal);

export const isObject = (x: unknown): x is Record<string, unknown> =>
  x !== null && typeof x === "object" && !Array.isArray(x);

const isRefusal = (x: unknown): x is Refusal =>
  isObject(x) && typeof x.code === "string" && typeof x.message === "string";

/**
 * The request a line carries, or the reason it cannot be served. `ids` is whatever of
 * `request_id` / `nonce` is well formed, so a refusal can still be correlated.
 */
export function parseSpoolRequest<R extends SpoolRequest>(
  raw: string,
  bridge: Bridge,
  task: SpoolTask,
  maxBytes: number,
  build: Build<R>,
): Parsed<R> {
  let rec: unknown;
  try {
    rec = JSON.parse(raw);
  } catch {
    return null; // torn or foreign
  }
  if (!isObject(rec) || rec.type !== bridge.requestType) return null;
  const ids: Partial<SpoolRequest> = {};
  if (typeof rec.request_id === "string" && HEX32.test(rec.request_id))
    ids.request_id = rec.request_id;
  if (typeof rec.nonce === "string" && HEX32.test(rec.nonce)) ids.nonce = rec.nonce;
  if (!ids.request_id || !ids.nonce) return null; // nothing to correlate a receipt with
  const bad = (code: string, message: string) => ({ ids, refusal: refuse(code, message) });
  if (rec.v !== bridge.protocol)
    return bad("unsupported_protocol", `unknown ${bridge.requestType} protocol`);
  if (rec.task_id !== task.id)
    return bad("wrong_task", "the request names a task this channel is not running");
  if (rec.attempt !== task.attempt)
    return bad("stale_attempt", "the request is for an attempt that is not the active one");
  if (!Number.isSafeInteger(rec.bytes) || (rec.bytes as number) < 1)
    return bad("invalid_request", "bytes must be a positive integer (an empty payload is refused)");
  if ((rec.bytes as number) > maxBytes)
    return bad("too_large", `the payload is larger than the ${maxBytes} byte limit`);
  if (typeof rec.sha256 !== "string" || !HEX64.test(rec.sha256))
    return bad("invalid_request", "sha256 must be 64 lowercase hex characters");
  const base: SpoolRequest = {
    request_id: ids.request_id,
    nonce: ids.nonce,
    bytes: rec.bytes as number,
    sha256: rec.sha256,
  };
  const built = build(rec, base);
  if (isRefusal(built)) return { ids, refusal: built };
  return { request: built };
}

async function assertRealDir(dir: string): Promise<void> {
  if (!(await lstat(dir)).isDirectory())
    throw new Error("bridge directory is not a plain directory");
}

/** Create the spool directory empty (anything the last attempt left is removed). */
export async function resetSpool(dir: string, spoolDir: string): Promise<string> {
  await assertRealDir(dir);
  const spool = path.join(dir, spoolDir);
  await rm(spool, { recursive: true, force: true }); // removes a link itself, never its target
  await mkdir(spool, { mode: 0o777 });
  await chmod(spool, 0o777); // the container user writes here
  return spool;
}

/** The spooled bytes for `nonce`, or why they cannot be used. Reads only a plain file. */
async function readSpooled(
  spool: string,
  req: SpoolRequest,
): Promise<{ data: Buffer } | { refusal: Refusal }> {
  const file = path.join(spool, req.nonce);
  let handle: Awaited<ReturnType<typeof open>>;
  try {
    handle = await open(file, fsc.O_RDONLY | fsc.O_NOFOLLOW | fsc.O_NONBLOCK);
  } catch (err) {
    const code = (err as NodeJS.ErrnoException)?.code;
    if (code === "ENOENT")
      return { refusal: refuse("spool_missing", "the spooled copy of the payload is missing") };
    return { refusal: refuse("unsafe_spool", "the spooled copy is not a plain file") };
  }
  try {
    const st = await handle.stat();
    if (!st.isFile() || st.nlink !== 1)
      return { refusal: refuse("unsafe_spool", "the spooled copy is not a plain file") };
    if (st.size !== req.bytes)
      return {
        refusal: refuse("integrity_mismatch", "the spooled size differs from the request"),
      };
    const data = Buffer.alloc(st.size);
    const { bytesRead } = await handle.read(data, 0, data.length, 0);
    if (bytesRead !== data.length)
      return { refusal: refuse("integrity_mismatch", "the spooled copy was cut short") };
    if (createHash("sha256").update(data).digest("hex") !== req.sha256)
      return { refusal: refuse("integrity_mismatch", "the spooled bytes do not match sha256") };
    return { data };
  } finally {
    await handle.close();
  }
}

/**
 * Serves one bridge's requests for the claimed task and attempt. `store` records the result
 * (and maps the API's errors to a refusal); `active` says whether the claim is still the
 * one in flight, so a late request never reaches the next one. `receiptFields` rebuilds the
 * receipt's own fields from what `store` returned; `offer` adds to the status file.
 */
export function createSpoolRelay<R extends SpoolRequest, F>(opts: {
  bridge: Bridge;
  dir: string;
  task: SpoolTask;
  active: () => boolean;
  maxBytes: number;
  build: Build<R>;
  store: (req: R & { data: Buffer }) => Promise<Stored<F>>;
  receiptFields: (stored: F) => Record<string, unknown>;
  offer: () => Record<string, unknown>;
  now?: () => number;
  /** Where to say what was refused (the channel passes its logger); never gets payload bytes. */
  warn?: (message: string, fields: Record<string, unknown>) => void;
}) {
  const { bridge } = opts;
  const now = opts.now ?? Date.now;
  const warn = opts.warn ?? (() => {});
  const requestsFile = path.join(opts.dir, bridge.requestsFile);
  const receiptsFile = path.join(opts.dir, bridge.receiptsFile);
  const statusFile = path.join(opts.dir, bridge.statusFile);
  const spool = path.join(opts.dir, bridge.spoolDir);
  let offset = 0;
  let served = 0;
  let stopped = false;
  let busy = false;

  async function writeReceipt(
    ids: Partial<SpoolRequest>,
    body: { ok: true; fields: Record<string, unknown> } | { ok: false; refusal: Refusal },
  ): Promise<void> {
    const base = {
      v: bridge.protocol,
      type: "receipt",
      request_id: ids.request_id,
      nonce: ids.nonce,
      task_id: opts.task.id,
      attempt: opts.task.attempt,
      at: new Date(now()).toISOString(),
    };
    const rec = body.ok
      ? { ...base, ok: true, ...body.fields }
      : {
          ...base,
          ok: false,
          error: {
            code: body.refusal.code,
            message: body.refusal.message.slice(0, 300),
            retryable: body.refusal.retryable,
          },
        };
    await assertRealDir(opts.dir);
    const handle = await open(
      receiptsFile,
      fsc.O_WRONLY | fsc.O_APPEND | fsc.O_CREAT | fsc.O_NOFOLLOW,
      0o666,
    );
    try {
      const st = await handle.stat();
      if (!st.isFile() || st.nlink !== 1) throw new Error("receipts file is not a plain file");
      await handle.write(`${JSON.stringify(rec)}\n`);
    } finally {
      await handle.close();
    }
  }

  async function serve(raw: string): Promise<void> {
    const parsed = parseSpoolRequest(raw, bridge, opts.task, opts.maxBytes, opts.build);
    if (!parsed) return;
    if ("refusal" in parsed) {
      await writeReceipt(parsed.ids, { ok: false, refusal: parsed.refusal });
      return;
    }
    const { request } = parsed;
    const fail = async (refusal: Refusal) => {
      warn(`${bridge.label} request refused`, { task: opts.task.id, code: refusal.code });
      await writeReceipt(request, { ok: false, refusal });
    };
    if (!opts.active()) return fail(refuse("no_active_attempt", "the attempt is no longer active"));
    if (served >= bridge.maxRequests)
      return fail(
        refuse(
          "too_many",
          `at most ${bridge.maxRequests} ${bridge.requestType} requests per attempt`,
        ),
      );
    served += 1;
    const spooled = await readSpooled(spool, request);
    await rm(path.join(spool, request.nonce), { force: true }).catch(() => {});
    if ("refusal" in spooled) return fail(spooled.refusal);
    let stored: Stored<F>;
    try {
      stored = await opts.store({ ...request, data: spooled.data });
    } catch (err) {
      warn(`${bridge.label} store failed`, { task: opts.task.id, err: String(err).slice(0, 200) });
      stored = {
        ok: false,
        code: "upload_failed",
        message: "the request failed; retry",
        retryable: true,
      };
    }
    if (!stored.ok) {
      if (stored.retryable) served -= 1; // a retryable failure does not use up the allowance
      return fail(refuse(stored.code, stored.message, stored.retryable));
    }
    await writeReceipt(request, { ok: true, fields: opts.receiptFields(stored) });
  }

  /** Complete new lines of the request file, from the offset. */
  async function newLines(): Promise<string[]> {
    const notPlain = () => {
      stopped = true;
      warn(`${bridge.label} request file is not a plain file; relay stopped`, {
        task: opts.task.id,
      });
      return [];
    };
    let handle: Awaited<ReturnType<typeof open>>;
    try {
      handle = await open(requestsFile, fsc.O_RDONLY | fsc.O_NOFOLLOW | fsc.O_NONBLOCK);
    } catch (err) {
      if ((err as NodeJS.ErrnoException)?.code === "ENOENT") return [];
      return notPlain();
    }
    try {
      const st = await handle.stat();
      if (!st.isFile() || st.nlink !== 1) return notPlain();
      if (st.size < offset) offset = 0; // truncated by the worker: read what is there
      const want = Math.min(st.size - offset, READ_MAX);
      if (want <= 0) return [];
      const buf = Buffer.alloc(want);
      const { bytesRead } = await handle.read(buf, 0, want, offset);
      const text = buf.subarray(0, bytesRead).toString("utf8");
      const end = text.lastIndexOf("\n");
      if (end === -1) {
        if (bytesRead >= bridge.lineMax * 4) offset += bytesRead; // a runaway line: skip it
        return [];
      }
      offset += Buffer.byteLength(text.slice(0, end + 1));
      return text
        .slice(0, end)
        .split("\n")
        .filter((l) => l.trim() && l.length <= bridge.lineMax);
    } finally {
      await handle.close();
    }
  }

  async function step(): Promise<number> {
    if (stopped || busy) return 0;
    busy = true;
    try {
      const lines = await newLines();
      for (const line of lines) {
        if (stopped) break;
        await serve(line);
      }
      return lines.length;
    } catch (err) {
      warn(`${bridge.label} relay failed (will retry)`, { err: String(err).slice(0, 200) });
      return 0;
    } finally {
      busy = false;
    }
  }

  return {
    get stopped(): boolean {
      return stopped;
    },
    /** Tell the worker the capability is on offer for this attempt (atomic replace). */
    async open(): Promise<void> {
      const temp = `${statusFile}.${process.pid}.tmp`;
      await unlink(temp).catch(() => {});
      const handle = await open(
        temp,
        fsc.O_WRONLY | fsc.O_CREAT | fsc.O_EXCL | fsc.O_NOFOLLOW,
        0o644,
      );
      try {
        await handle.write(
          `${JSON.stringify({
            v: bridge.protocol,
            capability: bridge.capability,
            task_id: opts.task.id,
            attempt: opts.task.attempt,
            max_bytes: opts.maxBytes,
            ...opts.offer(),
          })}\n`,
        );
      } finally {
        await handle.close();
      }
      await rename(temp, statusFile);
    },
    /** Serve the requests written so far. Never throws. */
    poll: async (): Promise<void> => void (await step()),
    /** Before the attempt's result is built: serve what the worker already wrote. */
    async drain(): Promise<void> {
      for (let i = 0; i < 5 && (await step()) > 0; i++);
    },
    /** Stop serving and withdraw the offer, so a late request fails as unsupported. */
    stop(): Promise<void> {
      stopped = true;
      return unlink(statusFile).catch(() => {});
    },
  };
}
