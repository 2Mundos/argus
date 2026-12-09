/**
 * Task WIP checkpoints (task checkpoint spec): when an attempt ends without success,
 * the unpublished work of its task workspace (local commits, staged, unstaged and
 * untracked files) is written to a node-local store, hash-verified; the next attempt
 * restores it into its own instance before any model starts, or the task is blocked
 * with a typed reason; a checkpoint a published commit provably covers is superseded.
 * Nothing here deletes or overwrites unpublished work, touches the network or handles
 * a credential. The store is on one node: a checkpoint carries its
 * node id and is refused anywhere else.
 */
import { execFile } from "node:child_process";
import { createHash, randomBytes } from "node:crypto";
import { constants, type Dirent } from "node:fs";
import {
  chmod,
  copyFile,
  link,
  lstat,
  mkdir,
  mkdtemp,
  open,
  readdir,
  readFile,
  readlink,
  realpath,
  rename,
  rm,
  stat,
  symlink,
  unlink,
  writeFile,
} from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { promisify } from "node:util";
import { sameRepositoryRemote } from "./argus-accounts.js";
import {
  defaultGit,
  findNonInertGitConfig,
  type GitRunner,
  hasCredentials,
  TASK_WORKSPACES_DIR,
  taskBranch,
  taskWorkspacePath,
  WORKER_GIT_HOOKS_PATH,
} from "./argus-workspace.js";

const run = promisify(execFile);
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const CKPT_ID = /^[0-9]{14}-[0-9a-f]{12}$/;
const SHA256 = /^[0-9a-f]{64}$/;
/** Current manifest format: patches carry full-length object ids. Format 1 is still verifiable. */
const FORMAT = 2;
const LEGACY_FORMAT = 1;
/** The resolution record's own format, independent of the manifest's (its digest is pinned). */
const RESOLUTION_FORMAT = 1;
const DEFAULT_MAX_BYTES = 256 * 1024 * 1024;
const MAX_UNTRACKED_FILES = 5000;
const MAX_NAMES = 5000;
const KEEP_PER_TASK = 3;
const LEASE_TTL_MS = 120_000;
const LEASE_FILE = ".lease";
const MANIFEST = "manifest.json";
const RESOLUTION = "resolution.json";
const SUPERSESSION = "supersession.json";
const SUPERSESSION_FORMAT = 1;

export type CheckpointFailureReason =
  | "env_checkpoint_unavailable" // expected, but absent, incomplete, or from another node
  | "env_checkpoint_invalid" // fails integrity, identity or safety checks
  | "env_checkpoint_conflict" // the destination already holds different work
  | "env_checkpoint_busy" // another holder owns the task's checkpoint lease
  | "env_checkpoint_limit"; // the work exceeds the size or file limits

export type CheckpointFailure = { ok: false; reason: CheckpointFailureReason; error: string };

export interface CheckpointFile {
  name: string; // file inside the checkpoint directory
  bytes: number;
  sha256: string;
}
export interface UntrackedEntry {
  path: string;
  type: "file" | "symlink";
  mode: number;
  stored?: string; // name of the copy (files)
  bytes?: number;
  sha256?: string;
  target?: string; // symlinks
}
export interface CheckpointManifest {
  format: number;
  task_id: string;
  checkpoint_id: string;
  attempt: number;
  node_id: string;
  repository_url: string;
  branch: string;
  head: string | null;
  created_at: string;
  files: CheckpointFile[];
  staged: string[];
  unstaged: string[];
  untracked: UntrackedEntry[];
  skipped_sensitive: string[];
  skipped_nested?: string[]; // nested repositories, by directory
  sensitive_in_commits: string[];
}

export type CheckpointResult =
  | { ok: true; empty: true }
  | { ok: true; empty: false; id: string; manifestSha256: string; ref: string; bytes: number }
  | CheckpointFailure;

/** Evidence that restore verified the workspace equals one checkpoint (manifest + content). */
export type RestoreProof = {
  taskId: string;
  repositoryUrl: string;
  nodeId: string;
  checkpointId: string;
  manifestSha256: string;
  manifestAttempt: number;
  /**
   * Attempts of other complete checkpoints in this node's store whose verified manifest holds
   * exactly the same work (task, repository, node, head, file digests, change sets): saved
   * by a later attempt after it restored this one. Never includes different or newer work.
   */
  equivalentAttempts: number[];
  /**
   * Attempts of older checkpoints in this node's store that an audited supersession record
   * (`supersedeOlderCheckpoint`) binds to this checkpoint, directly or through a chain of
   * such records: each one still verifies with the recorded digest, so its bytes are on
   * disk. Never inferred from order, and never includes newer work.
   */
  supersededAttempts?: number[];
  verified: "restored" | "already_present";
};

export type RestoreResult =
  | { ok: true; restored: false; reason: "none" }
  | { ok: true; restored: false; reason: "already_present"; proof: RestoreProof }
  | {
      ok: true;
      restored: true;
      id: string;
      manifestSha256: string;
      head: string | null;
      proof: RestoreProof;
    }
  | CheckpointFailure;

function restoreProof(
  m: CheckpointManifest,
  manifestSha256: string,
  verified: RestoreProof["verified"],
  equivalentAttempts: number[],
  supersededAttempts: number[],
): RestoreProof {
  return {
    taskId: m.task_id,
    repositoryUrl: m.repository_url,
    nodeId: m.node_id,
    checkpointId: m.checkpoint_id,
    manifestSha256,
    manifestAttempt: m.attempt,
    equivalentAttempts,
    supersededAttempts,
    verified,
  };
}

const fail = (reason: CheckpointFailureReason, error: string): CheckpointFailure => ({
  ok: false,
  reason,
  error,
});

class Failure extends Error {
  constructor(
    readonly reason: CheckpointFailureReason,
    message: string,
  ) {
    super(message);
  }
}

/** A name the node can be told apart by; tests pass distinct ids to simulate two nodes. */
export function defaultNodeId(): string {
  return process.env.ARGUS_NODE_ID || os.hostname();
}

export function maxCheckpointBytesFromEnv(): number {
  const n = Number(process.env.ARGUS_CHECKPOINT_MAX_BYTES);
  return Number.isInteger(n) && n > 0 ? n : DEFAULT_MAX_BYTES;
}

/** `checkpoint:<id>:<sha256 of manifest.json>`, the reference reported to Argus. */
export function checkpointRef(id: string, manifestSha256: string): string {
  return `checkpoint:${id}:${manifestSha256}`;
}

export function parseCheckpointRef(
  ref: string | null | undefined,
): { id: string; sha256: string } | null {
  const m = /^checkpoint:([0-9]{14}-[0-9a-f]{12}):([0-9a-f]{64})$/.exec(ref ?? "");
  return m ? { id: m[1], sha256: m[2] } : null;
}

/** `preservation:<id>:<sha256 of manifest.json>`, the wip ref recorded after a channel restore. */
export function preservationRef(id: string, manifestSha256: string): string {
  return `preservation:${id}:${manifestSha256}`;
}

export function parsePreservationRef(
  ref: string | null | undefined,
): { id: string; sha256: string } | null {
  const m = /^preservation:([0-9]{14}-[0-9a-f]{12}):([0-9a-f]{64})$/.exec(ref ?? "");
  return m ? { id: m[1], sha256: m[2] } : null;
}

const SENSITIVE_DIRS = [".ssh", ".aws", ".gnupg", ".config/gh", ".docker", "secrets"];
const SENSITIVE_FILES = [
  /^\.env/,
  /\.pem$/,
  /\.key$/,
  /^id_/,
  /^\.netrc$/,
  /^\.git-credentials$/,
  /^auth\.json$/,
  /^credentials/,
  /^\.credentials\.json$/,
];

export function isSensitive(rel: string): boolean {
  const parts = rel.split("/");
  const joined = `/${parts.join("/")}/`;
  if (SENSITIVE_DIRS.some((d) => joined.includes(`/${d}/`))) return true;
  const last = parts[parts.length - 1];
  return SENSITIVE_FILES.some((re) => re.test(last));
}

function safeRel(p: string): boolean {
  return (
    p.length > 0 &&
    !p.startsWith("/") &&
    !p.includes("\0") &&
    !p.split("/").some((s) => s === ".." || s === "." || s === "") &&
    p.split("/")[0] !== ".git"
  );
}

const sha256Of = (buf: Buffer | string) => createHash("sha256").update(buf).digest("hex");

async function hashFile(file: string): Promise<{ sha256: string; bytes: number }> {
  const fh = await open(file, constants.O_RDONLY | constants.O_NOFOLLOW);
  try {
    const h = createHash("sha256");
    let bytes = 0;
    for await (const chunk of fh.createReadStream({ autoClose: false })) {
      h.update(chunk as Buffer);
      bytes += (chunk as Buffer).length;
    }
    return { sha256: h.digest("hex"), bytes };
  } finally {
    await fh.close();
  }
}

/** Every git step's time limit (task-checkpoint spec 3.6); a step past it is env_checkpoint_limit. */
export const GIT_STEP_TIMEOUT_MS = 30_000;

/** Raw git output (patches may be binary and need their final newline) straight to a file. */
async function gitToFile(
  args: string[],
  cwd: string,
  ceiling: string,
  file: string,
): Promise<void> {
  const env: NodeJS.ProcessEnv = {};
  for (const [k, v] of Object.entries(process.env)) if (!k.startsWith("GIT_")) env[k] = v;
  Object.assign(env, {
    GIT_CEILING_DIRECTORIES: ceiling,
    GIT_CONFIG_NOSYSTEM: "1",
    GIT_TERMINAL_PROMPT: "0",
    LC_ALL: "C",
  });
  const { stdout } = await run(
    "git",
    ["-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", ...args],
    { cwd, env, timeout: GIT_STEP_TIMEOUT_MS, encoding: "buffer", maxBuffer: 1024 * 1024 * 1024 },
  );
  await writeFile(file, stdout, { mode: 0o600, flag: "wx" });
}

/** The store root must be a real directory, owned by us, closed to other users. */
async function checkStore(root: string): Promise<string> {
  await mkdir(root, { recursive: true, mode: 0o700 });
  const st = await lstat(root);
  if (st.isSymbolicLink() || !st.isDirectory())
    throw new Failure("env_checkpoint_invalid", "the checkpoint store is not a real directory");
  if (typeof process.getuid === "function" && st.uid !== process.getuid())
    throw new Failure("env_checkpoint_invalid", "the checkpoint store belongs to another user");
  if ((st.mode & 0o077) !== 0)
    throw new Failure("env_checkpoint_invalid", "the checkpoint store is open to other users");
  return realpath(root);
}

async function taskDir(root: string, taskId: string, create: boolean): Promise<string | null> {
  if (!UUID.test(taskId)) throw new Failure("env_checkpoint_invalid", "malformed task id");
  const real = await checkStore(root);
  const dir = path.join(real, taskId);
  let st = await lstat(dir).catch(() => null);
  if (!st) {
    if (!create) return null;
    try {
      await mkdir(dir, { mode: 0o700 });
      return dir;
    } catch (err) {
      // A concurrent holder created it first: validate theirs like any existing directory.
      if ((err as NodeJS.ErrnoException).code !== "EEXIST") throw err;
      st = await lstat(dir);
    }
  }
  if (st.isSymbolicLink() || !st.isDirectory() || (st.mode & 0o077) !== 0)
    throw new Failure("env_checkpoint_invalid", "the task checkpoint directory is not private");
  return dir;
}

interface LeaseBody {
  owner: string;
  nonce: string;
  expires_at: number;
}

/**
 * A lease on the task's checkpoint directory: created exclusively, expires after a TTL.
 * An expired one is taken over by whoever first creates the takeover token named after
 * it, and replaced by an atomic rename: the lease file never goes missing, so neither a
 * late taker nor a newcomer can slip in. `beforeTakeover` lets tests interleave racers.
 */
export async function acquireLease(
  dir: string,
  owner: string,
  now: () => number,
  ttlMs: number,
  beforeTakeover?: () => Promise<void>,
): Promise<() => Promise<void>> {
  const file = path.join(dir, LEASE_FILE);
  const body: LeaseBody = {
    owner,
    nonce: randomBytes(8).toString("hex"),
    expires_at: now() + ttlMs,
  };
  const text = JSON.stringify(body);
  const tmp = path.join(dir, `.lease-${body.nonce}`);
  await writeFile(tmp, text, { mode: 0o600, flag: "wx" });
  try {
    try {
      await link(tmp, file); // fails with EEXIST when another holder exists
    } catch (err) {
      if ((err as NodeJS.ErrnoException).code !== "EEXIST") throw err;
      const expired = (s: string | null) => {
        try {
          return s !== null && (JSON.parse(s) as LeaseBody).expires_at <= now();
        } catch {
          return false; // unreadable: fail closed
        }
      };
      const seen = await readFile(file, "utf8").catch(() => null);
      if (!expired(seen))
        throw new Failure("env_checkpoint_busy", "another holder has the task's checkpoint lease");
      await beforeTakeover?.();
      // A token left by a taker that died is expired too, and taken over the same way.
      const dead: string[] = [];
      let token = path.join(dir, `.lease-takeover-${sha256Of(seen as string).slice(0, 16)}`);
      for (;;) {
        try {
          await writeFile(token, text, { mode: 0o600, flag: "wx" });
          break;
        } catch (e) {
          if ((e as NodeJS.ErrnoException).code !== "EEXIST") throw e;
          const held = await readFile(token, "utf8").catch(() => null);
          if (dead.length >= 3 || !expired(held))
            throw new Failure(
              "env_checkpoint_busy",
              "another holder is taking over the expired lease",
            );
          dead.push(token);
          token = `${token}-${sha256Of(held as string).slice(0, 8)}`;
        }
      }
      try {
        if ((await readFile(file, "utf8").catch(() => null)) !== seen)
          throw new Failure(
            "env_checkpoint_busy",
            "the checkpoint lease changed while taking it over",
          );
        await rename(tmp, file);
      } finally {
        // Every token here names the lease just replaced (or changed): none guards anything now.
        for (const t of [token, ...dead]) await unlink(t).catch(() => undefined);
      }
    }
  } finally {
    await unlink(tmp).catch(() => undefined);
  }
  return async () => {
    const cur = await readFile(file, "utf8").catch(() => null);
    if (cur === text) await unlink(file).catch(() => undefined);
  };
}

interface WorkspaceCtx {
  ws: string;
  ceiling: string;
  branch: string;
}

/** Identity checks of a source workspace, read-only: real directory, our origin, our branch. */
async function openWorkspace(
  groupDir: string,
  taskId: string,
  repositoryUrl: string,
  git: GitRunner,
): Promise<WorkspaceCtx | null> {
  const ws = taskWorkspacePath(groupDir, taskId);
  const st = await lstat(ws).catch(() => null);
  if (!st) return null;
  if (st.isSymbolicLink() || !st.isDirectory())
    throw new Failure("env_checkpoint_invalid", "the workspace is not a real directory");
  const ceiling = path.dirname(await realpath(ws));
  const dotGit = await lstat(path.join(ws, ".git")).catch(() => null);
  if (!dotGit?.isDirectory() || dotGit.isSymbolicLink())
    throw new Failure("env_checkpoint_invalid", "the workspace is not a git repository");
  const origin = (
    await git(
      ["config", "--file", path.join(ws, ".git", "config"), "--get-all", "remote.origin.url"],
      ws,
      ceiling,
    ).catch(() => "")
  )
    .split("\n")
    .filter(Boolean);
  if (origin.length !== 1 || !sameRepositoryRemote(origin[0]!, repositoryUrl))
    throw new Failure(
      "env_checkpoint_invalid",
      "the workspace origin does not match the task repository",
    );
  const head = await git(["symbolic-ref", "-q", "HEAD"], ws, ceiling).catch(() => "");
  if (head !== `refs/heads/${taskBranch(taskId)}`)
    throw new Failure("env_checkpoint_invalid", "the workspace is not on the task branch");
  return { ws, ceiling, branch: taskBranch(taskId) };
}

/** Fails closed unless the workspace's git setup can neither run a program nor read elsewhere. */
async function assertInertGit(ctx: WorkspaceCtx, git: GitRunner): Promise<void> {
  const err = await findNonInertGitConfig(ctx.ws, ctx.ceiling, git);
  if (err) throw new Failure("env_checkpoint_invalid", err);
}

const z = (s: string) => s.split("\0").filter(Boolean);

interface Observed {
  head: string | null;
  staged: string[];
  unstaged: string[];
  untracked: string[];
  localCommits: number;
  sensitiveInCommits: string[];
}

/** The task branch and the stash: the only refs a checkpoint's own work rests on. */
async function ownRefs(ctx: WorkspaceCtx, git: GitRunner): Promise<string[]> {
  const stash = await git(["rev-parse", "--verify", "-q", "refs/stash"], ctx.ws, ctx.ceiling).catch(
    () => "",
  );
  return [`refs/heads/${ctx.branch}`, ...(stash ? ["refs/stash"] : [])];
}

async function observe(ctx: WorkspaceCtx, git: GitRunner): Promise<Observed> {
  const { ws, ceiling } = ctx;
  const own = await ownRefs(ctx, git);
  const head =
    (await git(["rev-parse", "--verify", "-q", "HEAD"], ws, ceiling).catch(() => "")) || null;
  const diff = ["diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z"];
  const staged = z(await git([...diff, "--cached"], ws, ceiling));
  const unstaged = z(await git(diff, ws, ceiling));
  const untracked = z(await git(["ls-files", "--others", "--exclude-standard", "-z"], ws, ceiling));
  let localCommits = 0;
  let sensitiveInCommits: string[] = [];
  if (head) {
    localCommits = Number(
      (await git(["rev-list", "--count", ...own, "--not", "--remotes"], ws, ceiling)) || 0,
    );
    if (localCommits > 0)
      sensitiveInCommits = [
        ...new Set(
          z(
            await git(
              ["log", ...own, "--not", "--remotes", "--name-only", "-z", "--format="],
              ws,
              ceiling,
            ),
          ).filter(isSensitive),
        ),
      ].sort();
  }
  return { head, staged, unstaged, untracked, localCommits, sensitiveInCommits };
}

function pathspecExcludes(): string[] {
  return [
    ...SENSITIVE_DIRS.map((d) => `:(exclude,glob)**/${d}/**`),
    ":(exclude,glob)**/.env*",
    ":(exclude,glob)**/*.pem",
    ":(exclude,glob)**/*.key",
    ":(exclude,glob)**/id_*",
    ":(exclude,glob)**/.netrc",
    ":(exclude,glob)**/.git-credentials",
    ":(exclude,glob)**/auth.json",
    ":(exclude,glob)**/credentials*",
    ":(exclude,glob)**/.credentials.json",
  ];
}

const stamp = (d: Date) => d.toISOString().replace(/[-:T]/g, "").slice(0, 14);

export interface CheckpointOpts {
  groupDir: string | null;
  storeRoot: string | null;
  taskId: string;
  attempt: number;
  repositoryUrl: string | null | undefined;
  nodeId?: string;
  maxBytes?: number;
  git?: GitRunner;
  now?: () => number;
  leaseTtlMs?: number;
}

/**
 * Write a verified checkpoint of the task workspace. `empty` when nothing is
 * unpublished (or no workspace exists). Never modifies the workspace.
 */
export async function checkpointTaskWorkspace(opts: CheckpointOpts): Promise<CheckpointResult> {
  const { groupDir, storeRoot, taskId, repositoryUrl } = opts;
  const git = opts.git ?? defaultGit;
  const now = opts.now ?? Date.now;
  if (!groupDir || !storeRoot || !repositoryUrl)
    return fail(
      "env_checkpoint_unavailable",
      "the group directory, store or repository is not configured",
    );
  if (hasCredentials(repositoryUrl))
    return fail("env_checkpoint_invalid", "the repository URL carries credentials");
  const maxBytes = opts.maxBytes ?? maxCheckpointBytesFromEnv();
  let release: (() => Promise<void>) | null = null;
  let tmp: string | null = null;
  try {
    const ctx = await openWorkspace(groupDir, taskId, repositoryUrl, git);
    if (!ctx) return { ok: true, empty: true };
    await assertInertGit(ctx, git);
    const seen = await observe(ctx, git);
    if (
      !seen.localCommits &&
      !seen.staged.length &&
      !seen.unstaged.length &&
      !seen.untracked.length
    )
      return { ok: true, empty: true };
    if (
      seen.untracked.length > MAX_UNTRACKED_FILES ||
      seen.staged.length + seen.unstaged.length > MAX_NAMES
    )
      throw new Failure("env_checkpoint_limit", "the workspace has too many changed files");
    const dir = (await taskDir(storeRoot, taskId, true)) as string;
    release = await acquireLease(
      dir,
      `checkpoint:${opts.attempt}`,
      now,
      opts.leaseTtlMs ?? LEASE_TTL_MS,
    );
    const created = new Date(now());
    const id = `${stamp(created)}-${randomBytes(6).toString("hex")}`;
    tmp = path.join(dir, `.tmp-${id}`);
    await mkdir(tmp, { mode: 0o700 });
    const files: CheckpointFile[] = [];
    let total = 0;
    const record = async (name: string) => {
      const h = await hashFile(path.join(tmp as string, name));
      total += h.bytes;
      if (total > maxBytes)
        throw new Failure("env_checkpoint_limit", "the work exceeds the checkpoint size limit");
      files.push({ name, ...h });
      return h;
    };
    if (seen.head) {
      await git(
        ["bundle", "create", path.join(tmp, "work.bundle"), ...(await ownRefs(ctx, git))],
        ctx.ws,
        ctx.ceiling,
      );
      await git(["bundle", "verify", "-q", path.join(tmp, "work.bundle")], ctx.ws, ctx.ceiling);
      await chmod(path.join(tmp, "work.bundle"), 0o600);
      await record("work.bundle");
    }
    const patch = PATCH_ARGS;
    const staged = seen.staged.filter((p) => !isSensitive(p));
    const unstaged = seen.unstaged.filter((p) => !isSensitive(p));
    for (const [label, extra, names] of [
      ["staged", ["--cached"], staged],
      ["unstaged", [], unstaged],
    ] as const) {
      if (!names.length) continue;
      await gitToFile(
        [...patch, ...extra, "--", ".", ...pathspecExcludes()],
        ctx.ws,
        ctx.ceiling,
        path.join(tmp, `${label}.patch`),
      );
      await record(`${label}.patch`);
    }
    const skipped = new Set(
      [...seen.staged, ...seen.unstaged, ...seen.untracked].filter(isSensitive),
    );
    const untracked: UntrackedEntry[] = [];
    const nested: string[] = [];
    let n = 0;
    for (const rel of seen.untracked) {
      if (isSensitive(rel)) continue;
      if (rel.endsWith("/")) {
        nested.push(rel); // git lists a nested repository as its directory: named, not copied
        continue;
      }
      if (!safeRel(rel)) throw new Failure("env_checkpoint_invalid", "an untracked path is unsafe");
      const full = path.join(ctx.ws, rel);
      const st = await lstat(full);
      if (st.isSymbolicLink()) {
        const target = await readlink(full);
        if (path.isAbsolute(target) || !safeLinkTarget(rel, target))
          throw new Failure(
            "env_checkpoint_invalid",
            "an untracked symlink points outside the workspace",
          );
        untracked.push({ path: rel, type: "symlink", mode: st.mode & 0o777, target });
        continue;
      }
      if (!st.isFile()) continue; // special files are not copied
      const stored = `untracked-${n++}`;
      await copyFile(full, path.join(tmp, stored), constants.COPYFILE_EXCL);
      await chmod(path.join(tmp, stored), 0o600);
      const h = await record(stored);
      untracked.push({
        path: rel,
        type: "file",
        mode: st.mode & 0o777,
        stored,
        bytes: h.bytes,
        sha256: h.sha256,
      });
    }
    const manifest: CheckpointManifest = {
      format: FORMAT,
      task_id: taskId,
      checkpoint_id: id,
      attempt: opts.attempt,
      node_id: opts.nodeId ?? defaultNodeId(),
      repository_url: repositoryUrl,
      branch: taskBranch(taskId),
      head: seen.head,
      created_at: created.toISOString(),
      files,
      staged,
      unstaged,
      untracked,
      skipped_sensitive: [...skipped].sort(),
      skipped_nested: nested.sort(),
      sensitive_in_commits: seen.sensitiveInCommits,
    };
    const text = JSON.stringify(manifest, null, 2);
    await writeFile(path.join(tmp, MANIFEST), text, { mode: 0o600, flag: "wx" });
    const final = path.join(dir, id);
    await rename(tmp, final); // complete only once the manifest is in place
    tmp = null;
    const manifestSha256 = sha256Of(text);
    await prune(dir, id);
    return {
      ok: true,
      empty: false,
      id,
      manifestSha256,
      ref: checkpointRef(id, manifestSha256),
      bytes: total,
    };
  } catch (err) {
    return toFailure(err, "env_checkpoint_invalid");
  } finally {
    if (tmp) await rm(tmp, { recursive: true, force: true });
    if (release) await release();
  }
}

function toFailure(err: unknown, fallback: CheckpointFailureReason): CheckpointFailure {
  if (err instanceof Failure) return fail(err.reason, err.message);
  const e = err as (NodeJS.ErrnoException & { killed?: boolean }) | null;
  if (e?.code === "ENOSPC" || e?.code === "EDQUOT")
    return fail("env_checkpoint_limit", `no space: ${e.code}`);
  // A git step past its timeout (a large history to bundle) or its output bound.
  if (e?.killed || e?.code === "ERR_CHILD_PROCESS_STDIO_MAXBUFFER")
    return fail("env_checkpoint_limit", "a git step exceeded its time or output limit");
  return fail(fallback, String(err instanceof Error ? err.message : err).slice(0, 300));
}

function safeLinkTarget(rel: string, target: string): boolean {
  const resolved = path.posix.normalize(path.posix.join(path.posix.dirname(rel), target));
  return (
    !resolved.startsWith("..") &&
    resolved !== "." &&
    !path.posix.isAbsolute(resolved) &&
    resolved.split("/")[0] !== ".git"
  );
}

/**
 * Keep the newest KEEP_PER_TASK complete checkpoints; only this task's, never the one just
 * written. A superseded checkpoint is kept and not counted: its bytes are the evidence that
 * reconciles its attempt (3.4.2), and supersessions are bounded by the task's attempts.
 */
async function prune(dir: string, keep: string): Promise<void> {
  const ids: string[] = [];
  for (const id of (await completeIds(dir)).sort())
    if (!(await supersessionOf(path.join(dir, id)))) ids.push(id);
  for (const id of ids.slice(0, Math.max(0, ids.length - KEEP_PER_TASK))) {
    if (id !== keep) await rm(path.join(dir, id), { recursive: true, force: true });
  }
}

async function completeIds(dir: string): Promise<string[]> {
  const entries: Dirent[] = await readdir(dir, { withFileTypes: true });
  const out: string[] = [];
  for (const e of entries) {
    if (!CKPT_ID.test(e.name) || !e.isDirectory()) continue;
    if (
      await stat(path.join(dir, e.name, MANIFEST)).then(
        () => true,
        () => false,
      )
    )
      out.push(e.name);
  }
  return out;
}

/** The work a manifest holds, without its identity (id, attempt, time) or repository spelling. */
function workOf(m: CheckpointManifest): string {
  const {
    checkpoint_id: _id,
    attempt: _attempt,
    created_at: _at,
    repository_url: _url,
    ...work
  } = m;
  return JSON.stringify({
    ...work,
    files: [...m.files].sort((a, b) => a.name.localeCompare(b.name)),
    staged: [...m.staged].sort(),
    unstaged: [...m.unstaged].sort(),
    untracked: [...m.untracked].sort((a, b) => a.path.localeCompare(b.path)),
  });
}

/**
 * Attempts of the other complete checkpoints of the task that verify (same task, repository
 * and node, intact files) and hold byte-identical work to `m`. A checkpoint that fails any
 * check, or differs in any byte, is skipped: it stays unreconciled.
 */
async function equivalentAttempts(
  dir: string,
  ids: string[],
  chosen: string,
  m: CheckpointManifest,
  expect: { taskId: string; repositoryUrl: string; nodeId: string },
): Promise<Array<{ id: string; sha256: string; attempt: number }>> {
  const out: Array<{ id: string; sha256: string; attempt: number }> = [];
  for (const id of ids) {
    if (id === chosen) continue;
    const other = await loadVerified(dir, id, expect).catch(() => null);
    if (other && workOf(other.manifest) === workOf(m))
      out.push({ id, sha256: other.manifestSha256, attempt: other.manifest.attempt });
  }
  return out;
}

/**
 * Attempts of the other checkpoints whose supersession record binds them, directly or
 * through other such checkpoints, to one in `covered` (the chosen checkpoint and its
 * byte-equal ones, by id and manifest digest). Each superseded checkpoint must still verify
 * with the digest its record names and be older than its successor; a missing, damaged,
 * rewritten or unbound one is not listed, so its row keeps blocking.
 */
async function supersededAttempts(
  dir: string,
  ids: string[],
  covered: Map<string, string>,
  expect: { taskId: string; repositoryUrl: string; nodeId: string },
): Promise<number[]> {
  const out: number[] = [];
  const pending = new Set(ids.filter((id) => !covered.has(id)));
  for (let grew = true; grew; ) {
    grew = false;
    for (const id of pending) {
      const s = await supersessionOf(path.join(dir, id));
      if (!s) {
        pending.delete(id);
        continue;
      }
      if (covered.get(s.superseded_by.checkpoint_id) !== s.superseded_by.manifest_sha256) continue;
      pending.delete(id);
      const v = await loadVerified(dir, id, { ...expect, sha256: s.manifest_sha256 }).catch(
        () => null,
      );
      if (
        !v ||
        s.checkpoint_id !== id ||
        s.task_id !== expect.taskId ||
        s.node_id !== expect.nodeId ||
        s.attempt !== v.manifest.attempt ||
        !(s.superseded_by.attempt > v.manifest.attempt)
      )
        continue;
      covered.set(id, v.manifestSha256);
      out.push(v.manifest.attempt);
      grew = true;
    }
  }
  return out;
}

/** Reads and verifies one checkpoint; throws Failure on any mismatch. */
async function loadVerified(
  dir: string,
  id: string,
  expect: { taskId: string; repositoryUrl: string; nodeId: string; sha256?: string },
): Promise<{ manifest: CheckpointManifest; manifestSha256: string; dir: string }> {
  const cdir = path.join(dir, id);
  const st = await lstat(cdir).catch(() => null);
  if (!st || st.isSymbolicLink() || !st.isDirectory() || (st.mode & 0o077) !== 0)
    throw new Failure("env_checkpoint_invalid", "the checkpoint directory is not private");
  const mfile = path.join(cdir, MANIFEST);
  const mst = await lstat(mfile).catch(() => null);
  if (!mst)
    throw new Failure("env_checkpoint_unavailable", "the checkpoint is incomplete (no manifest)");
  if (!mst.isFile())
    throw new Failure("env_checkpoint_invalid", "the manifest is not a regular file");
  const raw = await readFile(mfile, "utf8");
  const manifestSha256 = sha256Of(raw);
  if (expect.sha256 && manifestSha256 !== expect.sha256)
    throw new Failure(
      "env_checkpoint_invalid",
      "the manifest digest differs from the expected reference",
    );
  let m: CheckpointManifest;
  try {
    m = JSON.parse(raw) as CheckpointManifest;
  } catch {
    throw new Failure("env_checkpoint_invalid", "the manifest is not valid JSON");
  }
  if (m.format !== FORMAT && m.format !== LEGACY_FORMAT)
    throw new Failure("env_checkpoint_invalid", "unsupported checkpoint format");
  if (
    m.task_id !== expect.taskId ||
    m.checkpoint_id !== id ||
    m.branch !== taskBranch(expect.taskId)
  )
    throw new Failure("env_checkpoint_invalid", "the checkpoint belongs to another task or branch");
  if (
    typeof m.repository_url !== "string" ||
    !sameRepositoryRemote(m.repository_url, expect.repositoryUrl)
  )
    throw new Failure("env_checkpoint_invalid", "the checkpoint belongs to another repository");
  if (m.node_id !== expect.nodeId)
    throw new Failure(
      "env_checkpoint_unavailable",
      `the checkpoint was written on node ${m.node_id}; there is no proven transport to ${expect.nodeId}`,
    );
  if (
    !Array.isArray(m.files) ||
    !Array.isArray(m.untracked) ||
    !Array.isArray(m.staged) ||
    !Array.isArray(m.unstaged)
  )
    throw new Failure("env_checkpoint_invalid", "the manifest is malformed");
  if (m.head !== null && !/^[0-9a-f]{40}([0-9a-f]{24})?$/.test(m.head))
    throw new Failure("env_checkpoint_invalid", "the manifest head is malformed");
  const names = new Set<string>();
  for (const f of m.files) {
    if (
      !/^[A-Za-z0-9._-]+$/.test(f.name ?? "") ||
      f.name === MANIFEST ||
      !SHA256.test(f.sha256 ?? "")
    )
      throw new Failure("env_checkpoint_invalid", "the manifest names an unsafe file");
    const fst = await lstat(path.join(cdir, f.name)).catch(() => null);
    if (!fst)
      throw new Failure(
        "env_checkpoint_unavailable",
        `the checkpoint is incomplete (${f.name} is missing)`,
      );
    if (!fst.isFile() || fst.size !== f.bytes)
      throw new Failure("env_checkpoint_invalid", `${f.name} has the wrong size`);
    const h = await hashFile(path.join(cdir, f.name));
    if (h.sha256 !== f.sha256)
      throw new Failure("env_checkpoint_invalid", `${f.name} fails its hash`);
    names.add(f.name);
  }
  for (const u of m.untracked) {
    if (!safeRel(u.path))
      throw new Failure("env_checkpoint_invalid", "an untracked path is unsafe");
    if (u.type === "file") {
      const f = m.files.find((x) => x.name === u.stored);
      if (!f || f.sha256 !== u.sha256 || !names.has(u.stored as string))
        throw new Failure(
          "env_checkpoint_invalid",
          "an untracked file is not covered by the manifest",
        );
    } else if (
      u.type !== "symlink" ||
      typeof u.target !== "string" ||
      path.isAbsolute(u.target) ||
      !safeLinkTarget(u.path, u.target)
    ) {
      throw new Failure("env_checkpoint_invalid", "an untracked entry is unsafe");
    }
  }
  if (
    (m.head !== null) !== names.has("work.bundle") &&
    (m.head !== null || names.has("work.bundle"))
  )
    throw new Failure("env_checkpoint_unavailable", "the checkpoint is incomplete (bundle)");
  if (
    m.staged.length > 0 !== names.has("staged.patch") ||
    m.unstaged.length > 0 !== names.has("unstaged.patch")
  )
    throw new Failure("env_checkpoint_unavailable", "the checkpoint is incomplete (patch)");
  return { manifest: m, manifestSha256, dir: cdir };
}

export interface RestoreOpts {
  groupDir: string | null;
  storeRoot: string | null;
  taskId: string;
  repositoryUrl: string | null | undefined;
  /** From the task's continuation WIP reference: that exact checkpoint is required. */
  expected?: { id: string; sha256: string } | null;
  attempt: number;
  nodeId?: string;
  git?: GitRunner;
  now?: () => number;
  leaseTtlMs?: number;
}

/**
 * Restore the latest verified checkpoint of the task into its workspace, before any
 * model starts. `none` when no checkpoint exists and none was expected. Existing work
 * in the destination is never replaced: it must be absent, clean at the checkpoint's base
 * (no local commits, no staged, unstaged or untracked changes, HEAD at or behind the
 * checkpoint's head), or already equal.
 */
export async function restoreTaskWorkspace(opts: RestoreOpts): Promise<RestoreResult> {
  const { groupDir, storeRoot, taskId, repositoryUrl } = opts;
  const git = opts.git ?? defaultGit;
  const now = opts.now ?? Date.now;
  const nodeId = opts.nodeId ?? defaultNodeId();
  if (!groupDir || !storeRoot || !repositoryUrl)
    return fail(
      "env_checkpoint_unavailable",
      "the group directory, store or repository is not configured",
    );
  if (hasCredentials(repositoryUrl))
    return fail("env_checkpoint_invalid", "the repository URL carries credentials");
  let release: (() => Promise<void>) | null = null;
  let tmp: string | null = null;
  try {
    const dir = await taskDir(storeRoot, taskId, false);
    if (!dir) {
      if (opts.expected)
        throw new Failure(
          "env_checkpoint_unavailable",
          "the expected checkpoint is not in this node's store",
        );
      return { ok: true, restored: false, reason: "none" };
    }
    release = await acquireLease(
      dir,
      `restore:${opts.attempt}`,
      now,
      opts.leaseTtlMs ?? LEASE_TTL_MS,
    );
    // A resolved checkpoint's work is published: it is never restored again.
    const ids: string[] = [];
    for (const c of (await completeIds(dir)).sort())
      if (!(await resolutionOf(path.join(dir, c)))) ids.push(c);
    let id: string;
    if (opts.expected) {
      if (!ids.includes(opts.expected.id))
        throw new Failure(
          "env_checkpoint_unavailable",
          "the expected checkpoint is not in this node's store",
        );
      id = opts.expected.id;
    } else if (ids.length) {
      id = ids[ids.length - 1];
    } else {
      return { ok: true, restored: false, reason: "none" };
    }
    // Only the chosen checkpoint is validated: a damaged older one does not block a good newer one.
    const { manifest: m, manifestSha256 } = await loadVerified(dir, id, {
      taskId,
      repositoryUrl,
      nodeId,
      sha256: opts.expected?.sha256,
    });
    const cdir = path.join(dir, id);
    const equal = await equivalentAttempts(dir, ids, id, m, { taskId, repositoryUrl, nodeId });
    const same = equal.map((e) => e.attempt);
    const covered = new Map([[id, manifestSha256], ...equal.map((e) => [e.id, e.sha256] as const)]);
    const older = await supersededAttempts(dir, ids, covered, { taskId, repositoryUrl, nodeId });
    const ws = taskWorkspacePath(groupDir, taskId);
    const root = path.dirname(ws);
    await mkdir(root, { recursive: true, mode: 0o700 });
    const rst = await lstat(root);
    if (rst.isSymbolicLink() || !rst.isDirectory())
      throw new Failure("env_checkpoint_invalid", "the workspaces root is not a real directory");
    const realRoot = await realpath(root);
    if (realRoot !== path.join(await realpath(groupDir), TASK_WORKSPACES_DIR))
      throw new Failure("env_checkpoint_invalid", "the workspaces root resolves outside the group");

    const existing = await lstat(ws).catch(() => null);
    let leftoverHead: string | null = null;
    if (existing) {
      const ctx = await openWorkspace(groupDir, taskId, repositoryUrl, git).catch((err) => {
        throw err instanceof Failure ? new Failure("env_checkpoint_conflict", err.message) : err;
      });
      await assertInertGit(ctx as WorkspaceCtx, git);
      const here = await observe(ctx as WorkspaceCtx, git);
      if (
        matchesManifest(here, m, await localHeadsMatch(ctx as WorkspaceCtx, git, m)) &&
        (await contentMatches(ctx as WorkspaceCtx, m, realRoot, cdir))
      )
        return {
          ok: true,
          restored: false,
          reason: "already_present",
          proof: restoreProof(m, manifestSha256, "already_present", same, older),
        };
      if (here.localCommits || here.staged.length || here.unstaged.length || here.untracked.length)
        throw new Failure(
          "env_checkpoint_conflict",
          "the workspace already holds different work; nothing was replaced",
        );
      // A clean checkout may be replaced only when its HEAD is behind the checkpoint's:
      // checked below, in the rebuilt repository that holds the bundle's objects.
      leftoverHead = here.head;
    }

    tmp = path.join(realRoot, `.tmp-restore-${taskId}-${randomBytes(4).toString("hex")}`);
    await mkdir(tmp, { mode: 0o700 });
    await rebuild(tmp, realRoot, cdir, m, repositoryUrl, git);
    const after = await observe({ ws: tmp, ceiling: realRoot, branch: m.branch }, git);
    if (
      !matchesManifest(after, m, true) ||
      !(await contentMatches({ ws: tmp, ceiling: realRoot, branch: m.branch }, m, realRoot, cdir))
    )
      throw new Failure(
        "env_checkpoint_invalid",
        "the restored workspace differs from the manifest",
      );
    if (existing) {
      if (leftoverHead && leftoverHead !== m.head) {
        const behind =
          !!m.head &&
          (await git(["merge-base", "--is-ancestor", leftoverHead, m.head], tmp, realRoot).then(
            () => true,
            () => false,
          ));
        if (!behind)
          throw new Failure(
            "env_checkpoint_conflict",
            "the workspace already holds different work; nothing was replaced",
          );
      }
      // Verified clean above (no work, HEAD at or behind the checkpoint): move it aside, swap, then drop it.
      const aside = path.join(
        realRoot,
        `.tmp-leftover-${taskId}-${randomBytes(4).toString("hex")}`,
      );
      await rename(ws, aside);
      try {
        await rename(tmp, ws);
      } catch (err) {
        await rename(aside, ws).catch(() => undefined);
        throw err;
      }
      await rm(aside, { recursive: true, force: true });
    } else {
      await rename(tmp, ws);
    }
    tmp = null;
    return {
      ok: true,
      restored: true,
      id,
      manifestSha256,
      head: m.head,
      proof: restoreProof(m, manifestSha256, "restored", same, older),
    };
  } catch (err) {
    return toFailure(err, "env_checkpoint_invalid");
  } finally {
    if (tmp) await rm(tmp, { recursive: true, force: true });
    if (release) await release();
  }
}

/** Rebuild a checkpoint's repository in the empty directory `tmp`: its refs, index and tree. */
async function rebuild(
  tmp: string,
  ceiling: string,
  cdir: string,
  m: CheckpointManifest,
  repositoryUrl: string,
  git: GitRunner,
): Promise<void> {
  const g = (args: string[]) => git(args, tmp, ceiling);
  await git(["init", "-q", "--template=", tmp], ceiling, ceiling);
  await g(["symbolic-ref", "HEAD", `refs/heads/${m.branch}`]);
  await g(["remote", "add", "origin", repositoryUrl]);
  if (m.head) {
    await g(["fetch", "-q", "--update-head-ok", path.join(cdir, "work.bundle"), "refs/*:refs/*"]);
    await g(["reset", "-q", "--hard", m.head]);
    const got = await g(["rev-parse", "--verify", "HEAD"]);
    if (got !== m.head)
      throw new Failure("env_checkpoint_invalid", "the restored head differs from the manifest");
  }
  if (m.staged.length) await g(["apply", "--index", "--binary", path.join(cdir, "staged.patch")]);
  if (m.unstaged.length) await g(["apply", "--binary", path.join(cdir, "unstaged.patch")]);
  for (const u of m.untracked) await restoreUntracked(tmp, cdir, u);
}

/** The task's work as a host-side forge read reported it published: branch head `sha`. */
export interface PublicationProof {
  repositoryUrl: string;
  taskId: string;
  branch: string;
  nodeId?: string;
  sha: string;
}

export interface SupersedeOpts {
  groupDir: string | null;
  storeRoot: string | null;
  taskId: string;
  attempt: number;
  repositoryUrl: string | null | undefined;
  published: PublicationProof | null | undefined;
  nodeId?: string;
  git?: GitRunner;
  now?: () => number;
  leaseTtlMs?: number;
}

export type SupersedeResult =
  | { ok: true; superseded: string[]; retained: Array<{ id: string; reason: string }> }
  | CheckpointFailure;

const OID = /^[0-9a-f]{40}([0-9a-f]{24})?$/;
const TOMBSTONE = ".superseded-";

/**
 * Remove the task's checkpoints whose work the published commit provably holds, so a
 * stale one no longer conflicts with the workspace after the work was pushed. Under the
 * task's lease, the workspace must be clean, hold nothing unpublished and sit at the
 * proof's commit; each checkpoint is then judged on its own: every ref in its bundle is
 * an ancestor of that commit, and every staged, unstaged and untracked path has, in both
 * its rebuilt index and tree, the published entry (mode and blob, or absence). Anything
 * unverifiable or not covered is retained. Never touches the workspace or the network.
 */
export async function supersedeCheckpoints(opts: SupersedeOpts): Promise<SupersedeResult> {
  const { groupDir, storeRoot, taskId, repositoryUrl, published } = opts;
  const git = opts.git ?? defaultGit;
  const now = opts.now ?? Date.now;
  const nodeId = opts.nodeId ?? defaultNodeId();
  if (!groupDir || !storeRoot || !repositoryUrl)
    return fail(
      "env_checkpoint_unavailable",
      "the group directory, store or repository is not configured",
    );
  if (hasCredentials(repositoryUrl))
    return fail("env_checkpoint_invalid", "the repository URL carries credentials");
  if (!published) return fail("env_checkpoint_unavailable", "no publication proof");
  let release: (() => Promise<void>) | null = null;
  try {
    if (
      published.taskId !== taskId ||
      published.repositoryUrl !== repositoryUrl ||
      published.branch !== taskBranch(taskId) ||
      (published.nodeId !== undefined && published.nodeId !== nodeId) ||
      !OID.test(published.sha)
    )
      throw new Failure("env_checkpoint_invalid", "the publication proof is for another task");
    const dir = await taskDir(storeRoot, taskId, false);
    if (!dir) return { ok: true, superseded: [], retained: [] };
    release = await acquireLease(
      dir,
      `supersede:${opts.attempt}`,
      now,
      opts.leaseTtlMs ?? LEASE_TTL_MS,
    );
    for (const e of await readdir(dir))
      if (e.startsWith(TOMBSTONE)) await rm(path.join(dir, e), { recursive: true, force: true });
    const ctx = await openWorkspace(groupDir, taskId, repositoryUrl, git);
    if (!ctx) throw new Failure("env_checkpoint_unavailable", "the task has no workspace");
    await assertInertGit(ctx, git);
    const here = await observe(ctx, git);
    if (
      here.head !== published.sha ||
      here.localCommits ||
      here.staged.length ||
      here.unstaged.length ||
      here.untracked.length
    )
      throw new Failure(
        "env_checkpoint_conflict",
        "the workspace is not clean at the published commit; nothing was superseded",
      );
    const superseded: string[] = [];
    const retained: Array<{ id: string; reason: string }> = [];
    for (const id of (await completeIds(dir)).sort()) {
      let why: string | null;
      try {
        const { manifest } = await loadVerified(dir, id, { taskId, repositoryUrl, nodeId });
        // Its bytes reconcile its attempt's row (3.4.2): removing them would block it again.
        if (await supersessionOf(path.join(dir, id))) {
          retained.push({ id, reason: "the checkpoint is superseded; its bytes are kept" });
          continue;
        }
        why = await uncovered(ctx, dir, path.join(dir, id), manifest, published.sha, git);
      } catch (err) {
        const f = toFailure(err, "env_checkpoint_invalid");
        why = `${f.reason}: ${f.error}`;
      }
      if (why) {
        retained.push({ id, reason: why });
        continue;
      }
      // Hidden by an atomic rename first: a crash before the removal leaves no checkpoint.
      const tomb = path.join(dir, `${TOMBSTONE}${id}`);
      await rename(path.join(dir, id), tomb);
      await rm(tomb, { recursive: true, force: true });
      superseded.push(id);
    }
    return { ok: true, superseded, retained };
  } catch (err) {
    return toFailure(err, "env_checkpoint_invalid");
  } finally {
    if (release) await release();
  }
}

/** The audited record that one checkpoint's work is published; bytes stay in the store. */
export interface CheckpointResolution {
  format: number;
  task_id: string;
  repository_url: string;
  node_id: string;
  checkpoint_id: string;
  manifest_sha256: string;
  published_sha: string;
  branch: string;
  actor: string;
  reason: string;
  resolved_at: string;
}

/**
 * What the node hands the operator to post to Argus's attest route: the six identifying
 * fields of the resolution (never the actor or reason, which are asserted, not verified)
 * and the sha256 of their canonical JSON (sorted keys, no whitespace), which the API
 * recomputes. It lets Argus check the record names the saved checkpoint and published
 * commit; Argus cannot read the bytes, so the record is not proof on its own: Argus also
 * requires its own forge observation of the merge.
 */
export interface ResolutionEvidence {
  record: {
    checkpoint_id: string;
    manifest_sha256: string;
    node_id: string;
    published_sha: string;
    repository_url: string;
    task_id: string;
  };
  digest: string;
}

export function resolutionEvidence(r: CheckpointResolution): ResolutionEvidence {
  const record = {
    checkpoint_id: r.checkpoint_id,
    manifest_sha256: r.manifest_sha256,
    node_id: r.node_id,
    published_sha: r.published_sha,
    repository_url: r.repository_url,
    task_id: r.task_id,
  };
  return { record, digest: sha256Of(JSON.stringify(record)) };
}

export type ResolveResult =
  | {
      ok: true;
      resolution: CheckpointResolution;
      evidence: ResolutionEvidence;
      already: boolean;
    }
  | CheckpointFailure;

async function resolutionOf(cdir: string): Promise<CheckpointResolution | null> {
  const raw = await readFile(path.join(cdir, RESOLUTION), "utf8").catch(() => null);
  if (raw === null) return null;
  try {
    return JSON.parse(raw) as CheckpointResolution;
  } catch {
    // Unreadable is not a resolution: the checkpoint keeps blocking.
    return null;
  }
}

export interface ResolveOpts {
  groupDir: string | null;
  storeRoot: string | null;
  taskId: string;
  attempt: number;
  repositoryUrl: string | null | undefined;
  /** The exact checkpoint to resolve (the `checkpoint:` reference the attempt reported). */
  checkpoint: { id: string; sha256: string };
  /** A host-side forge read: the published commit (branch head, or the PR's merge commit). */
  published: PublicationProof | null | undefined;
  /** Who decided and why: recorded, never evidence. */
  actor: string;
  reason: string;
  nodeId?: string;
  git?: GitRunner;
  now?: () => number;
  leaseTtlMs?: number;
}

/**
 * Operator path for a stale `saved` checkpoint: record that its work is published, only on
 * positive evidence, so the fence no longer treats it as unpublished work. On the node that
 * wrote it and under the task's lease, the checkpoint must verify (manifest pin, files,
 * task, repository, node), the proof's commit must be in the task workspace's history, and
 * that commit must hold all of the manifest's work: every bundled ref an ancestor of it and
 * every changed path byte-equal to the published entry (the same check as supersession).
 * Any miss keeps the fence closed. The reason and actor are recorded, never accepted as
 * evidence. Writes `resolution.json` beside the manifest and deletes nothing; restore then
 * skips the checkpoint. Never touches the workspace or the network.
 */
export async function resolveStaleCheckpoint(opts: ResolveOpts): Promise<ResolveResult> {
  const { groupDir, storeRoot, taskId, repositoryUrl, published, checkpoint } = opts;
  const git = opts.git ?? defaultGit;
  const now = opts.now ?? Date.now;
  const nodeId = opts.nodeId ?? defaultNodeId();
  if (!groupDir || !storeRoot || !repositoryUrl)
    return fail(
      "env_checkpoint_unavailable",
      "the group directory, store or repository is not configured",
    );
  if (hasCredentials(repositoryUrl))
    return fail("env_checkpoint_invalid", "the repository URL carries credentials");
  if (!published) return fail("env_checkpoint_unavailable", "no publication proof");
  const actor = opts.actor.trim();
  const reason = opts.reason.trim();
  if (!actor || !reason)
    return fail("env_checkpoint_invalid", "an actor and a reason are required");
  let release: (() => Promise<void>) | null = null;
  try {
    if (
      published.taskId !== taskId ||
      published.repositoryUrl !== repositoryUrl ||
      published.branch !== taskBranch(taskId) ||
      (published.nodeId !== undefined && published.nodeId !== nodeId) ||
      !OID.test(published.sha)
    )
      throw new Failure("env_checkpoint_invalid", "the publication proof is for another task");
    if (!CKPT_ID.test(checkpoint.id) || !SHA256.test(checkpoint.sha256))
      throw new Failure("env_checkpoint_invalid", "the checkpoint reference is malformed");
    const dir = await taskDir(storeRoot, taskId, false);
    if (!dir)
      throw new Failure("env_checkpoint_unavailable", "this node's store has no such checkpoint");
    release = await acquireLease(
      dir,
      `resolve:${opts.attempt}`,
      now,
      opts.leaseTtlMs ?? LEASE_TTL_MS,
    );
    const { manifest, manifestSha256 } = await loadVerified(dir, checkpoint.id, {
      taskId,
      repositoryUrl,
      nodeId,
      sha256: checkpoint.sha256,
    });
    const cdir = path.join(dir, checkpoint.id);
    const prior = await resolutionOf(cdir);
    if (prior?.manifest_sha256 === manifestSha256 && prior.published_sha === published.sha)
      return {
        ok: true,
        resolution: prior,
        evidence: resolutionEvidence(prior),
        already: true,
      };
    const ctx = await openWorkspace(groupDir, taskId, repositoryUrl, git);
    if (!ctx) throw new Failure("env_checkpoint_unavailable", "the task has no workspace");
    await assertInertGit(ctx, git);
    const known = await git(
      ["cat-file", "-t", `${published.sha}^{commit}`],
      ctx.ws,
      ctx.ceiling,
    ).catch(() => "");
    if (known !== "commit")
      throw new Failure(
        "env_checkpoint_unavailable",
        "the published commit is not in the task workspace; fetch it first",
      );
    const why = await uncovered(ctx, dir, cdir, manifest, published.sha, git);
    if (why) throw new Failure("env_checkpoint_conflict", `the work is not published: ${why}`);
    const resolution: CheckpointResolution = {
      format: RESOLUTION_FORMAT,
      task_id: taskId,
      repository_url: manifest.repository_url,
      node_id: nodeId,
      checkpoint_id: checkpoint.id,
      manifest_sha256: manifestSha256,
      published_sha: published.sha,
      branch: manifest.branch,
      actor,
      reason: reason.slice(0, 500),
      resolved_at: new Date(now()).toISOString(),
    };
    await writeFile(path.join(cdir, RESOLUTION), `${JSON.stringify(resolution, null, 2)}\n`, {
      mode: 0o600,
      flag: prior ? "w" : "wx",
    });
    return { ok: true, resolution, evidence: resolutionEvidence(resolution), already: false };
  } catch (err) {
    return toFailure(err, "env_checkpoint_invalid");
  } finally {
    if (release) await release();
  }
}

/**
 * The audited record that an older checkpoint was superseded by a newer one at the published
 * head (3.4.2). Distinct from a resolution: the older work need not be in the published
 * commit; its bytes stay in the store and must keep verifying for the record to count.
 */
export interface CheckpointSupersession {
  format: number;
  task_id: string;
  repository_url: string;
  node_id: string;
  checkpoint_id: string;
  manifest_sha256: string;
  attempt: number;
  superseded_by: { checkpoint_id: string; manifest_sha256: string; attempt: number; head: string };
  published_sha: string;
  branch: string;
  /** `published` when the commit holds all of the older work, else the first path it replaced. */
  content: string;
  actor: string;
  reason: string;
  superseded_at: string;
}

export type SupersedeOlderResult =
  | { ok: true; supersession: CheckpointSupersession; already: boolean }
  | CheckpointFailure;

async function supersessionOf(cdir: string): Promise<CheckpointSupersession | null> {
  const raw = await readFile(path.join(cdir, SUPERSESSION), "utf8").catch(() => null);
  if (raw === null) return null;
  try {
    const s = JSON.parse(raw) as CheckpointSupersession;
    // Unreadable or malformed is not a supersession: the checkpoint keeps blocking.
    if (
      s?.format !== SUPERSESSION_FORMAT ||
      typeof s.superseded_by?.checkpoint_id !== "string" ||
      typeof s.superseded_by.manifest_sha256 !== "string" ||
      typeof s.superseded_by.attempt !== "number"
    )
      return null;
    return s;
  } catch {
    return null;
  }
}

export interface SupersedeOlderOpts {
  groupDir: string | null;
  storeRoot: string | null;
  taskId: string;
  attempt: number;
  repositoryUrl: string | null | undefined;
  /** The older `saved` checkpoint, by its exact `checkpoint:` reference. */
  older: { id: string; sha256: string };
  /** The newer `saved` checkpoint whose head is the published commit. */
  newer: { id: string; sha256: string };
  /** A host-side forge read of the task branch's head. */
  published: PublicationProof | null | undefined;
  /** Who decided and why: recorded, never evidence. */
  actor: string;
  reason: string;
  nodeId?: string;
  git?: GitRunner;
  now?: () => number;
  leaseTtlMs?: number;
}

/**
 * Operator path for an older `saved` checkpoint once a newer one of the same task is saved
 * at the published head (3.4.2). On the node that wrote both and under the task's lease:
 * both checkpoints verify by their exact references, the older one is from an earlier
 * attempt and was written first, the newer one's head is the proof's commit, that commit
 * is in the task workspace's history, and every own ref of the older bundle (task branch,
 * stash) is that commit or its ancestor. Its staged, unstaged and untracked content may
 * differ from the published tree (a whole-tree snapshot on an older base): it is recorded,
 * not judged, and the bytes stay on disk. A missing, damaged or foreign older checkpoint is
 * `env_checkpoint_unavailable`/`invalid`, and an unpublished own ref (the only copy of a
 * commit) is `env_checkpoint_conflict`. Writes `supersession.json` beside the older manifest
 * and deletes nothing. Never touches the workspace or the network.
 */
export async function supersedeOlderCheckpoint(
  opts: SupersedeOlderOpts,
): Promise<SupersedeOlderResult> {
  const { groupDir, storeRoot, taskId, repositoryUrl, published, older, newer } = opts;
  const git = opts.git ?? defaultGit;
  const now = opts.now ?? Date.now;
  const nodeId = opts.nodeId ?? defaultNodeId();
  if (!groupDir || !storeRoot || !repositoryUrl)
    return fail(
      "env_checkpoint_unavailable",
      "the group directory, store or repository is not configured",
    );
  if (hasCredentials(repositoryUrl))
    return fail("env_checkpoint_invalid", "the repository URL carries credentials");
  if (!published) return fail("env_checkpoint_unavailable", "no publication proof");
  const actor = opts.actor.trim();
  const reason = opts.reason.trim();
  if (!actor || !reason)
    return fail("env_checkpoint_invalid", "an actor and a reason are required");
  let release: (() => Promise<void>) | null = null;
  try {
    if (
      published.taskId !== taskId ||
      published.repositoryUrl !== repositoryUrl ||
      published.branch !== taskBranch(taskId) ||
      (published.nodeId !== undefined && published.nodeId !== nodeId) ||
      !OID.test(published.sha)
    )
      throw new Failure("env_checkpoint_invalid", "the publication proof is for another task");
    for (const ref of [older, newer])
      if (!CKPT_ID.test(ref.id) || !SHA256.test(ref.sha256))
        throw new Failure("env_checkpoint_invalid", "a checkpoint reference is malformed");
    if (older.id === newer.id)
      throw new Failure("env_checkpoint_invalid", "a checkpoint cannot supersede itself");
    const dir = await taskDir(storeRoot, taskId, false);
    if (!dir)
      throw new Failure("env_checkpoint_unavailable", "this node's store has no such checkpoint");
    release = await acquireLease(
      dir,
      `supersede-older:${opts.attempt}`,
      now,
      opts.leaseTtlMs ?? LEASE_TTL_MS,
    );
    const expect = { taskId, repositoryUrl, nodeId };
    const n = await loadVerified(dir, newer.id, { ...expect, sha256: newer.sha256 });
    if (n.manifest.head !== published.sha)
      throw new Failure(
        "env_checkpoint_conflict",
        "the newer checkpoint's head is not the published commit",
      );
    // Fails closed when the older bytes are gone: then it may be the only copy of the work.
    if (!(await lstat(path.join(dir, older.id)).catch(() => null)))
      throw new Failure(
        "env_checkpoint_unavailable",
        "the older checkpoint is not in this node's store; nothing proves its work survives",
      );
    const o = await loadVerified(dir, older.id, { ...expect, sha256: older.sha256 });
    if (
      !(o.manifest.attempt < n.manifest.attempt) ||
      !(older.id < newer.id) ||
      !(Date.parse(o.manifest.created_at) < Date.parse(n.manifest.created_at))
    )
      throw new Failure(
        "env_checkpoint_invalid",
        "the older checkpoint is not from an earlier attempt than the newer one",
      );
    const cdir = path.join(dir, older.id);
    const prior = await supersessionOf(cdir);
    if (
      prior?.manifest_sha256 === o.manifestSha256 &&
      prior.superseded_by.checkpoint_id === newer.id &&
      prior.superseded_by.manifest_sha256 === n.manifestSha256 &&
      prior.published_sha === published.sha
    )
      return { ok: true, supersession: prior, already: true };
    const ctx = await openWorkspace(groupDir, taskId, repositoryUrl, git);
    if (!ctx) throw new Failure("env_checkpoint_unavailable", "the task has no workspace");
    await assertInertGit(ctx, git);
    const known = await git(
      ["cat-file", "-t", `${published.sha}^{commit}`],
      ctx.ws,
      ctx.ceiling,
    ).catch(() => "");
    if (known !== "commit")
      throw new Failure(
        "env_checkpoint_unavailable",
        "the published commit is not in the task workspace; fetch it first",
      );
    const refs = await ownRefsUnpublished(ctx, cdir, o.manifest, published.sha, git);
    if (refs)
      throw new Failure(
        "env_checkpoint_conflict",
        `the older checkpoint holds unpublished commits: ${refs}`,
      );
    const content =
      (await uncovered(ctx, dir, cdir, o.manifest, published.sha, git)) ?? "published";
    const supersession: CheckpointSupersession = {
      format: SUPERSESSION_FORMAT,
      task_id: taskId,
      repository_url: o.manifest.repository_url,
      node_id: nodeId,
      checkpoint_id: older.id,
      manifest_sha256: o.manifestSha256,
      attempt: o.manifest.attempt,
      superseded_by: {
        checkpoint_id: newer.id,
        manifest_sha256: n.manifestSha256,
        attempt: n.manifest.attempt,
        head: published.sha,
      },
      published_sha: published.sha,
      branch: o.manifest.branch,
      content: content.slice(0, 500),
      actor,
      reason: reason.slice(0, 500),
      superseded_at: new Date(now()).toISOString(),
    };
    await writeFile(path.join(cdir, SUPERSESSION), `${JSON.stringify(supersession, null, 2)}\n`, {
      mode: 0o600,
      flag: prior ? "w" : "wx",
    });
    return { ok: true, supersession, already: false };
  } catch (err) {
    return toFailure(err, "env_checkpoint_invalid");
  } finally {
    if (release) await release();
  }
}

/** Null when the published commit holds all of the checkpoint's work, else why not. */
async function uncovered(
  ctx: WorkspaceCtx,
  dir: string,
  cdir: string,
  m: CheckpointManifest,
  sha: string,
  git: GitRunner,
): Promise<string | null> {
  // Skipped sensitive files and nested repositories were never saved, so removing the
  // checkpoint loses none of them: only what it holds is judged.
  const w = (args: string[]) => git(args, ctx.ws, ctx.ceiling);
  const refs = await ownRefsUnpublished(ctx, cdir, m, sha, git);
  if (refs) return refs;
  const paths = [...new Set([...m.staged, ...m.unstaged, ...m.untracked.map((u) => u.path)])];
  if (!paths.length) return null;
  if (!paths.every(safeRel)) return "the manifest names an unsafe path";
  const entries = (out: string, field: (rec: string) => [string, string] | null) =>
    new Map(
      z(out)
        .map(field)
        .filter((e): e is [string, string] => e !== null),
    );
  const literal = ["--literal-pathspecs"];
  // `<mode> <type> <oid>\t<path>`
  const published = entries(
    await w([...literal, "ls-tree", "-r", "-z", "--full-tree", sha, "--", ...paths]),
    (rec) => {
      const tab = rec.indexOf("\t");
      const [mode, , oid] = rec.slice(0, tab).split(" ");
      return [rec.slice(tab + 1), `${mode} ${oid}`];
    },
  );
  const scratch = await mkdtemp(path.join(dir, ".tmp-supersede-"));
  try {
    const repo = path.join(scratch, "repo");
    await mkdir(repo, { mode: 0o700 });
    await rebuild(repo, dir, cdir, m, m.repository_url, git);
    // `<mode> <oid> <stage>\t<path>`
    const index = entries(
      m.staged.length
        ? await git([...literal, "ls-files", "-s", "-z", "--", ...m.staged], repo, dir)
        : "",
      (rec) => {
        const tab = rec.indexOf("\t");
        const [mode, oid] = rec.slice(0, tab).split(" ");
        return [rec.slice(tab + 1), `${mode} ${oid}`];
      },
    );
    const algo = sha.length === 64 ? "sha256" : "sha1";
    for (const p of paths) {
      const want = published.get(p);
      // A staged path's index is work too; an unstaged-only one indexes the bundled head.
      if (m.staged.includes(p) && index.get(p) !== want)
        return `the staged ${p} differs from the published commit`;
      if ((await treeEntry(path.join(repo, p), algo)) !== want)
        return `${p} differs from the published commit`;
    }
    return null;
  } finally {
    await rm(scratch, { recursive: true, force: true });
  }
}

/**
 * Null when every own ref of the checkpoint's bundle (its task branch, which must be the
 * manifest head, and the stash) is the published commit or its ancestor, else why not.
 * Other refs an older bundle carries (remote-tracking branches of other tasks) are not its
 * work. An unborn checkpoint has no refs.
 */
async function ownRefsUnpublished(
  ctx: WorkspaceCtx,
  cdir: string,
  m: CheckpointManifest,
  sha: string,
  git: GitRunner,
): Promise<string | null> {
  if (!m.head) return null;
  const w = (args: string[]) => git(args, ctx.ws, ctx.ceiling);
  const heads = (await w(["bundle", "list-heads", path.join(cdir, "work.bundle")]))
    .split("\n")
    .filter(Boolean);
  const mine = new Map<string, string>();
  for (const line of heads) {
    const [oid, ref] = line.split(" ", 2);
    if (ref === `refs/heads/${m.branch}` || ref === "refs/stash") mine.set(ref, oid);
  }
  const branchRef = `refs/heads/${m.branch}`;
  if (mine.get(branchRef) === undefined) return `${branchRef} is not in the checkpoint bundle`;
  if (mine.get(branchRef) !== m.head) return `${branchRef} is not the checkpoint's head`;
  for (const [ref, oid] of mine) {
    const ok = await w(["merge-base", "--is-ancestor", oid, sha]).then(
      () => true,
      () => false,
    );
    if (!ok) return `${ref} is not in the published commit`;
  }
  return null;
}

/** A path as git would record it, `<mode> <blob id>`; undefined when absent. */
async function treeEntry(file: string, algo: "sha1" | "sha256"): Promise<string | undefined> {
  const st = await lstat(file).catch(() => null);
  if (!st) return undefined;
  const blob = (body: Buffer) =>
    createHash(algo).update(`blob ${body.length}\0`).update(body).digest("hex");
  if (st.isSymbolicLink()) return `120000 ${blob(Buffer.from(await readlink(file)))}`;
  if (!st.isFile()) return "other";
  return `${st.mode & 0o100 ? "100755" : "100644"} ${blob(await readFile(file))}`; // as git does
}

async function localHeadsMatch(
  ctx: WorkspaceCtx,
  git: GitRunner,
  m: CheckpointManifest,
): Promise<boolean> {
  if (!m.head) return true;
  const head = await git(["rev-parse", "--verify", "-q", "HEAD"], ctx.ws, ctx.ceiling).catch(
    () => "",
  );
  return head === m.head;
}

function sameSet(a: string[], b: string[]): boolean {
  return a.length === b.length && [...a].sort().every((v, i) => v === [...b].sort()[i]);
}

const PATCH_ARGS = [
  "diff",
  "--binary",
  "--no-ext-diff",
  "--no-textconv",
  "--no-color",
  "--no-renames",
  "--full-index",
  "--src-prefix=a/",
  "--dst-prefix=b/",
];

/**
 * Format 1 patches were written with git's auto-abbreviated object ids, whose length depends on
 * the object count of the repository that produced them. Dropping the ids from the `index`
 * lines (keeping the mode) leaves every path, mode, hunk and binary payload to compare.
 */
function dropObjectIds(buf: Buffer): string {
  return buf.toString("latin1").replace(/^index [0-9a-f]+\.\.[0-9a-f]+/gm, "index");
}

/**
 * True when the workspace content equals the manifest: the staged and unstaged patches
 * regenerate to the recorded hashes and every untracked file or link is identical.
 * Names alone are not enough: the same paths can hold different bytes.
 */
async function contentMatches(
  ctx: WorkspaceCtx,
  m: CheckpointManifest,
  scratchRoot: string,
  cdir: string,
): Promise<boolean> {
  const scratch = await mkdtemp(path.join(scratchRoot, ".tmp-compare-"));
  try {
    for (const [label, extra] of [
      ["staged", ["--cached"]],
      ["unstaged", []],
    ] as const) {
      if (!m[label].length) continue;
      const want = m.files.find((f) => f.name === `${label}.patch`)?.sha256;
      const file = path.join(scratch, `${label}.patch`);
      await gitToFile(
        [...PATCH_ARGS, ...extra, "--", ".", ...pathspecExcludes()],
        ctx.ws,
        ctx.ceiling,
        file,
      );
      if (m.format === LEGACY_FORMAT) {
        // The stored patch was already verified against the manifest hash when it was loaded.
        const [recorded, now] = await Promise.all([
          readFile(path.join(cdir, `${label}.patch`)),
          readFile(file),
        ]);
        if (dropObjectIds(recorded) !== dropObjectIds(now)) return false;
      } else if ((await hashFile(file)).sha256 !== want) return false;
    }
    for (const u of m.untracked) {
      const full = path.join(ctx.ws, u.path);
      const st = await lstat(full).catch(() => null);
      if (!st) return false;
      if (u.type === "symlink") {
        if (!st.isSymbolicLink() || (await readlink(full)) !== u.target) return false;
      } else if (!st.isFile() || (await hashFile(full)).sha256 !== u.sha256) {
        return false;
      }
    }
    return true;
  } finally {
    await rm(scratch, { recursive: true, force: true });
  }
}

/** True when the observed workspace is exactly the checkpointed work (names and HEAD only). */
function matchesManifest(o: Observed, m: CheckpointManifest, headOk: boolean): boolean {
  if (!headOk || o.head !== m.head) return false;
  const tracked = (names: string[]) => names.filter((p) => !isSensitive(p));
  return (
    sameSet(tracked(o.staged), m.staged) &&
    sameSet(tracked(o.unstaged), m.unstaged) &&
    sameSet(
      o.untracked.filter((p) => !isSensitive(p) && !p.endsWith("/")),
      m.untracked.map((u) => u.path),
    )
  );
}

async function restoreUntracked(tmp: string, cdir: string, u: UntrackedEntry): Promise<void> {
  const parts = u.path.split("/");
  let parent = tmp;
  for (const part of parts.slice(0, -1)) {
    parent = path.join(parent, part);
    const st = await lstat(parent).catch(() => null);
    if (st?.isSymbolicLink())
      throw new Failure("env_checkpoint_invalid", "a restored path crosses a symlink");
    if (!st) await mkdir(parent, { mode: 0o755 });
  }
  const target = path.join(parent, parts[parts.length - 1]);
  if (await lstat(target).catch(() => null))
    throw new Failure("env_checkpoint_invalid", "a restored untracked path already exists");
  if (u.type === "symlink") {
    await symlink(u.target as string, target);
    return;
  }
  await copyFile(path.join(cdir, u.stored as string), target, constants.COPYFILE_EXCL);
  await chmod(target, u.mode & 0o777);
  const h = await hashFile(target);
  if (h.sha256 !== u.sha256)
    throw new Failure("env_checkpoint_invalid", "a restored file fails its hash");
}
