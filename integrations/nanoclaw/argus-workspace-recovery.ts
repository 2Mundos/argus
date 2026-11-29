/**
 * Cross-instance task workspace preservation restore (task-workspace-recovery.spec.md).
 * Runs before the prior-workspace fence when a shared recovery store is mounted.
 */
import { execFile } from "node:child_process";
import { createHash } from "node:crypto";
import { readdir, readFile, stat } from "node:fs/promises";
import path from "node:path";
import { promisify } from "node:util";
import { taskBranch, taskWorkspacePath } from "./argus-workspace.js";

const run = promisify(execFile);

export type PreservationRestoreResult =
  | { ok: true; restored: boolean; preservationId?: string }
  | { ok: false; reason: "env_workspace_prior_unavailable"; error: string };

type Manifest = {
  kind?: string;
  repository_url?: string;
  branch?: string;
  provenance?: { task_id?: string };
  repos?: Array<{ artifacts?: Array<{ name: string; bytes: number; sha256: string }> }>;
};

async function sha256File(file: string): Promise<string> {
  const h = createHash("sha256");
  const buf = await readFile(file);
  h.update(buf);
  return h.digest("hex");
}

async function verifyArchive(archiveDir: string): Promise<Manifest> {
  const text = await readFile(path.join(archiveDir, "manifest.json"), "utf8");
  const manifest = JSON.parse(text) as Manifest;
  if (manifest.kind !== "task_workspace_preservation")
    throw new Error("not a task workspace preservation");
  const arts = manifest.repos?.[0]?.artifacts ?? [];
  for (const a of arts) {
    const p = path.join(archiveDir, a.name);
    const st = await stat(p);
    if (st.size !== a.bytes) throw new Error(`size mismatch on ${a.name}`);
    if ((await sha256File(p)) !== a.sha256) throw new Error(`hash mismatch on ${a.name}`);
  }
  return manifest;
}

async function latestPreservation(
  recoveryRoot: string,
  taskId: string,
): Promise<{ id: string; manifest: Manifest } | null> {
  const base = path.join(recoveryRoot, taskId);
  let entries: string[];
  try {
    entries = await readdir(base);
  } catch {
    return null;
  }
  const ids = entries.filter((e) => !e.startsWith(".")).sort().reverse();
  for (const id of ids) {
    const dir = path.join(base, id);
    try {
      const manifest = await verifyArchive(dir);
      if (manifest.provenance?.task_id === taskId) return { id, manifest };
    } catch {
      continue;
    }
  }
  return null;
}

export async function restoreWorkspacePreservation(opts: {
  groupDir: string;
  recoveryRoot: string;
  taskId: string;
  repositoryUrl: string;
  attempt: number;
}): Promise<PreservationRestoreResult> {
  const { groupDir, recoveryRoot, taskId, repositoryUrl } = opts;
  if (!recoveryRoot?.trim()) return { ok: true, restored: false };
  const branch = taskBranch(taskId);
  const found = await latestPreservation(recoveryRoot.trim(), taskId);
  if (!found) return { ok: true, restored: false };
  const { manifest, id } = found;
  if (manifest.repository_url !== repositoryUrl)
    return {
      ok: false,
      reason: "env_workspace_prior_unavailable",
      error: "a preservation exists for another repository URL",
    };
  if (manifest.branch && manifest.branch !== branch)
    return {
      ok: false,
      reason: "env_workspace_prior_unavailable",
      error: "a preservation exists for another branch",
    };
  const ws = taskWorkspacePath(groupDir, taskId);
  try {
    await stat(ws);
    return { ok: true, restored: false };
  } catch {
    // absent — restore
  }
  const archiveDir = path.join(recoveryRoot, taskId, id);
  const py = process.env.ARGUS_API_PYTHON ?? "python3";
  const src = process.env.ARGUS_API_SRC ?? path.join(process.cwd(), "apps", "api", "src");
  try {
    await run(
      py,
      [
        "-m",
        "argus_api.fleet.task_workspace_recovery",
        "restore",
        archiveDir,
        ws,
      ],
      { env: { ...process.env, PYTHONPATH: src } },
    );
    return { ok: true, restored: true, preservationId: id };
  } catch (err) {
    return {
      ok: false,
      reason: "env_workspace_prior_unavailable",
      error: `preservation restore failed: ${String(err).slice(0, 200)}`,
    };
  }
}