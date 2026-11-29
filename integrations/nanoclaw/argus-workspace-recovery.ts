/**
 * Cross-instance task workspace preservation restore (task-workspace-recovery.spec.md).
 * Pure TypeScript: the NanoClaw host image has no Python. Runs after checkpoint
 * restore and before the prior-workspace fence when a shared recovery store is mounted.
 */
import { execFile } from "node:child_process";
import { createHash, randomBytes } from "node:crypto";
import { lstat, mkdir, readdir, readFile, realpath, rename, rm, stat } from "node:fs/promises";
import path from "node:path";
import { promisify } from "node:util";
import { sameRepositoryRemote } from "./argus-accounts.js";
import {
  type PreservationProof,
  TASK_WORKSPACES_DIR,
  taskBranch,
  taskWorkspacePath,
} from "./argus-workspace.js";

const run = promisify(execFile);
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const GIT_TIMEOUT_MS = 30_000;

export type PreservationRestoreResult =
  | {
      ok: true;
      restored: boolean;
      preservationId?: string;
      proof?: PreservationProof;
    }
  | { ok: false; reason: "env_workspace_prior_unavailable"; error: string };

type Artifact = { name: string; bytes: number; sha256: string };
type RepoManifest = {
  rel?: string;
  head?: string | null;
  branch?: string | null;
  artifacts?: Artifact[];
};
type Manifest = {
  kind?: string;
  repository_url?: string;
  branch?: string;
  has_wip?: boolean;
  provenance?: { task_id?: string; attempt?: number };
  repos?: RepoManifest[];
};

function refuse(error: string): PreservationRestoreResult {
  return { ok: false, reason: "env_workspace_prior_unavailable", error };
}

/** Host git hardened like `defaultGit` / checkpoint restore. */
async function git(args: string[], cwd: string, ceiling: string): Promise<string> {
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
    { cwd, env, timeout: GIT_TIMEOUT_MS },
  );
  return stdout.trim();
}

async function sha256File(file: string): Promise<string> {
  const h = createHash("sha256");
  h.update(await readFile(file));
  return h.digest("hex");
}

async function verifyArchive(archiveDir: string): Promise<{ manifest: Manifest; digest: string }> {
  let text: string;
  try {
    text = await readFile(path.join(archiveDir, "manifest.json"), "utf8");
  } catch {
    throw new Error("manifest unreadable");
  }
  let manifest: Manifest;
  try {
    manifest = JSON.parse(text) as Manifest;
  } catch {
    throw new Error("manifest invalid");
  }
  if (manifest.kind !== "task_workspace_preservation") throw new Error("not a preservation");
  const digestPath = path.join(archiveDir, "manifest.sha256");
  let expected: string;
  try {
    expected = (await readFile(digestPath, "utf8")).trim();
  } catch {
    throw new Error("manifest digest missing");
  }
  const digest = createHash("sha256").update(text, "utf8").digest("hex");
  if (digest !== expected) throw new Error("manifest digest mismatch");
  const taskId = manifest.provenance?.task_id;
  if (!taskId || !UUID.test(taskId)) throw new Error("invalid provenance task id");
  const arts = manifest.repos?.[0]?.artifacts ?? [];
  for (const a of arts) {
    const p = path.join(archiveDir, a.name);
    const st = await stat(p);
    if (st.size !== a.bytes) throw new Error(`size mismatch on ${a.name}`);
    if ((await sha256File(p)) !== a.sha256) throw new Error(`hash mismatch on ${a.name}`);
  }
  return { manifest, digest };
}

async function listVerified(
  recoveryRoot: string,
  taskId: string,
): Promise<Array<{ id: string; dir: string; manifest: Manifest; digest: string }>> {
  const base = path.join(recoveryRoot, taskId);
  let entries: string[];
  try {
    entries = await readdir(base);
  } catch {
    return [];
  }
  const out: Array<{ id: string; dir: string; manifest: Manifest; digest: string }> = [];
  for (const id of entries
    .filter((e) => !e.startsWith("."))
    .sort()
    .reverse()) {
    const dir = path.join(base, id);
    try {
      const st = await lstat(dir);
      if (!st.isDirectory()) continue;
      const { manifest, digest } = await verifyArchive(dir);
      out.push({ id, dir, manifest, digest });
    } catch {
      continue;
    }
  }
  return out;
}

function artifactMap(repo: RepoManifest | undefined): Map<string, string> {
  const map = new Map<string, string>();
  for (const a of repo?.artifacts ?? []) {
    const parts = a.name.split(".");
    // repo-0.bundle → bundle; repo-0.staged.patch → staged.patch; etc.
    const key = parts.slice(1).join(".");
    map.set(key, a.name);
  }
  return map;
}

async function validateTarMembers(tarPath: string): Promise<string[]> {
  let stdout: string;
  try {
    ({ stdout } = await run("tar", ["-tf", tarPath, "--"], { timeout: GIT_TIMEOUT_MS }));
  } catch (err) {
    const msg = String(err);
    if (msg.includes("ENOENT") || msg.includes("tar")) throw new Error("tar unavailable");
    throw new Error("untracked archive unreadable");
  }
  const names = stdout.split("\n").filter(Boolean);
  for (const name of names) {
    const parts = name.split("/");
    // A leading "-" would be read as a tar option when the name is passed as argv below.
    if (name.startsWith("/") || name.startsWith("-") || parts.includes("..") || parts.includes(""))
      throw new Error("unsafe untracked path");
  }
  return names;
}

async function extractTar(tarPath: string, dest: string): Promise<void> {
  const names = await validateTarMembers(tarPath);
  // List then extract only regular files and symlinks via tar -x with validated names.
  // Refuse non-regular members by inspecting with tar -tv.
  let listing: string;
  try {
    ({ stdout: listing } = await run("tar", ["-tvf", tarPath, "--"], { timeout: GIT_TIMEOUT_MS }));
  } catch {
    throw new Error("untracked archive unreadable");
  }
  for (const line of listing.split("\n").filter(Boolean)) {
    const type = line[0];
    if (type !== "-" && type !== "l") throw new Error("unsafe untracked member type");
  }
  if (names.length === 0) return;
  // `--` ends option parsing: no member name is ever read as a tar option.
  await run("tar", ["-xf", tarPath, "-C", dest, "--", ...names], { timeout: GIT_TIMEOUT_MS });
}

async function rebuild(
  tmp: string,
  ceiling: string,
  archiveDir: string,
  manifest: Manifest,
): Promise<void> {
  const repo = manifest.repos?.[0];
  const arts = artifactMap(repo);
  const branch = manifest.branch || repo?.branch || null;
  const head = repo?.head ?? null;

  await git(["init", "-q", "--template="], tmp, ceiling);
  if (branch) await git(["symbolic-ref", "HEAD", `refs/heads/${branch}`], tmp, ceiling);

  const bundle = arts.get("bundle");
  if (bundle) {
    await git(
      ["fetch", "--update-head-ok", path.join(archiveDir, bundle), "refs/*:refs/*"],
      tmp,
      ceiling,
    );
  }
  if (head) {
    await git(["reset", "-q", "--hard"], tmp, ceiling);
    const got = await git(["rev-parse", "HEAD"], tmp, ceiling);
    if (got !== head) throw new Error("restored HEAD does not match the preservation");
    const diff = ["diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z"];
    const staged = await git([...diff, "--cached"], tmp, ceiling);
    const unstaged = await git(diff, tmp, ceiling);
    if (staged || unstaged) throw new Error("restored tree is dirty against HEAD");
  }

  const stagedPatch = arts.get("staged.patch");
  if (stagedPatch) {
    await git(["apply", "--index", "--binary", path.join(archiveDir, stagedPatch)], tmp, ceiling);
  }
  const unstagedPatch = arts.get("unstaged.patch");
  if (unstagedPatch) {
    await git(["apply", "--binary", path.join(archiveDir, unstagedPatch)], tmp, ceiling);
  }
  const untracked = arts.get("untracked.tar");
  if (untracked) await extractTar(path.join(archiveDir, untracked), tmp);

  if (head) {
    const got = await git(["rev-parse", "HEAD"], tmp, ceiling);
    if (got !== head) throw new Error("restored HEAD does not match the preservation");
  }
}

function claimRefusal(
  manifest: Manifest,
  opts: { taskId: string; repositoryUrl: string; attempt: number },
): string | null {
  const prov = manifest.provenance ?? {};
  if (prov.task_id !== opts.taskId) return "preservation task id does not match this claim";
  if (
    !manifest.repository_url ||
    !sameRepositoryRemote(manifest.repository_url, opts.repositoryUrl)
  )
    return "a preservation exists for another repository URL";
  const branch = manifest.branch;
  if (branch && branch !== taskBranch(opts.taskId))
    return "a preservation exists for another branch";
  const attempt = prov.attempt;
  if (typeof attempt !== "number" || attempt >= opts.attempt)
    return "preservation attempt is not older than this claim";
  return null;
}

export async function restoreWorkspacePreservation(opts: {
  groupDir: string;
  recoveryRoot: string;
  taskId: string;
  repositoryUrl: string;
  attempt: number;
}): Promise<PreservationRestoreResult> {
  const { groupDir, recoveryRoot, taskId, repositoryUrl, attempt } = opts;
  if (!recoveryRoot?.trim()) return { ok: true, restored: false };
  if (!UUID.test(taskId)) return refuse("task id must be a canonical lowercase UUID");

  let candidates: Array<{ id: string; dir: string; manifest: Manifest; digest: string }>;
  try {
    candidates = await listVerified(recoveryRoot.trim(), taskId);
  } catch {
    return { ok: true, restored: false };
  }

  // Newest verified first. Corrupt dirs are already omitted by listVerified. The
  // first verified entry must match this claim or the restore refuses (fail closed).
  const chosen = candidates[0];
  if (!chosen) return { ok: true, restored: false };
  {
    const bad = claimRefusal(chosen.manifest, { taskId, repositoryUrl, attempt });
    if (bad) return refuse(bad);
  }

  const ws = taskWorkspacePath(groupDir, taskId);
  const root = path.dirname(ws);
  try {
    await mkdir(root, { recursive: true, mode: 0o700 });
  } catch (err) {
    return refuse(`workspaces root unavailable: ${String(err).slice(0, 120)}`);
  }
  let realRoot: string;
  try {
    realRoot = await realpath(root);
    const groupReal = await realpath(groupDir);
    if (realRoot !== path.join(groupReal, TASK_WORKSPACES_DIR))
      return refuse("the workspace root resolves outside task-workspaces");
  } catch (err) {
    return refuse(`workspace path check failed: ${String(err).slice(0, 120)}`);
  }

  try {
    await lstat(ws);
    return refuse("the task workspace already exists; a preservation was not applied");
  } catch {
    // absent — restore
  }

  const tmp = path.join(realRoot, `.tmp-restore-${taskId}-${randomBytes(4).toString("hex")}`);
  try {
    await mkdir(tmp, { mode: 0o700 });
    // Re-verify immediately before apply.
    const { manifest, digest } = await verifyArchive(chosen.dir);
    if (manifest.provenance?.task_id !== taskId)
      return refuse("preservation task id does not match this claim");
    const bad = claimRefusal(manifest, { taskId, repositoryUrl, attempt });
    if (bad) return refuse(bad);
    await rebuild(tmp, realRoot, chosen.dir, manifest);
    await rename(tmp, ws);
    const proof: PreservationProof = {
      taskId,
      attempt: manifest.provenance!.attempt!,
      preservationId: chosen.id,
      manifestSha256: digest,
      repositoryUrl: manifest.repository_url!,
      branch: manifest.branch || taskBranch(taskId),
    };
    return { ok: true, restored: true, preservationId: chosen.id, proof };
  } catch (err) {
    await rm(tmp, { recursive: true, force: true }).catch(() => undefined);
    return refuse(`preservation restore failed: ${String(err).slice(0, 200)}`);
  }
}
