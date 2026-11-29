/**
 * Pure-TypeScript preservation restore (task-workspace-recovery.spec.md).
 * Hand-builds archives with a real git bundle + patches + untracked tar.
 */
import { execFileSync } from "node:child_process";
import { createHash, randomUUID } from "node:crypto";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterAll, afterEach, beforeAll, describe, expect, it } from "vitest";
import { taskBranch, taskWorkspacePath } from "./argus-workspace.js";
import { restoreWorkspacePreservation } from "./argus-workspace-recovery.js";

const REPO = "https://github.com/example/o.git";
const TASK = "7d5a9084-06b1-487c-bf2c-f8c6be9615c1";
const OTHER = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee";

const saved = { HOME: process.env.HOME, XDG_CONFIG_HOME: process.env.XDG_CONFIG_HOME };
let home = "";
beforeAll(() => {
  home = mkdtempSync(path.join(os.tmpdir(), "argus-wsr-home-"));
  process.env.HOME = home;
  process.env.XDG_CONFIG_HOME = home;
});
afterAll(() => {
  for (const [k, v] of Object.entries(saved)) {
    if (v === undefined) delete process.env[k];
    else process.env[k] = v;
  }
  rmSync(home, { recursive: true, force: true });
});

function gitEnv(): NodeJS.ProcessEnv {
  const env: NodeJS.ProcessEnv = {};
  for (const [k, v] of Object.entries(process.env)) if (!k.startsWith("GIT_")) env[k] = v;
  return {
    ...env,
    GIT_CONFIG_GLOBAL: "/dev/null",
    GIT_CONFIG_SYSTEM: "/dev/null",
    GIT_AUTHOR_NAME: "Argus Test",
    GIT_AUTHOR_EMAIL: "test@example.invalid",
    GIT_COMMITTER_NAME: "Argus Test",
    GIT_COMMITTER_EMAIL: "test@example.invalid",
    GIT_TERMINAL_PROMPT: "0",
  };
}

const git = (cwd: string, ...args: string[]) =>
  execFileSync("git", ["-c", "core.hooksPath=/dev/null", ...args], {
    cwd,
    env: gitEnv(),
    encoding: "utf8",
  }).trim();

const dirs: string[] = [];
afterEach(() => {
  for (const d of dirs.splice(0)) rmSync(d, { recursive: true, force: true });
});

function tmp(prefix: string): string {
  const d = mkdtempSync(path.join(os.tmpdir(), prefix));
  dirs.push(d);
  return d;
}

/** Match Python `json.dumps(..., indent=2, sort_keys=True)`. */
function stableStringify(value: unknown): string {
  const sort = (v: unknown): unknown => {
    if (Array.isArray(v)) return v.map(sort);
    if (v && typeof v === "object") {
      return Object.fromEntries(
        Object.keys(v as object)
          .sort()
          .map((k) => [k, sort((v as Record<string, unknown>)[k])]),
      );
    }
    return v;
  };
  return `${JSON.stringify(sort(value), null, 2)}`;
}

function writeManifest(dir: string, manifest: object): string {
  const body = stableStringify(manifest);
  writeFileSync(path.join(dir, "manifest.json"), body);
  const digest = createHash("sha256").update(body, "utf8").digest("hex");
  writeFileSync(path.join(dir, "manifest.sha256"), `${digest}\n`, { mode: 0o600 });
  return digest;
}

function buildPreservation(opts: {
  recovery: string;
  taskId: string;
  attempt: number;
  repositoryUrl?: string;
  branch?: string;
  id?: string;
  provenanceTaskId?: string;
}): { id: string; dir: string; head: string } {
  const id = opts.id ?? `20261129120000-${randomUUID().replace(/-/g, "").slice(0, 12)}`;
  const branch = opts.branch ?? taskBranch(opts.taskId);
  const group = tmp("wsr-src-");
  const ws = path.join(group, "task-workspaces", opts.taskId);
  mkdirSync(ws, { recursive: true });
  git(ws, "init", "-q", "-b", branch);
  git(ws, "remote", "add", "origin", opts.repositoryUrl ?? REPO);
  writeFileSync(path.join(ws, "tracked.txt"), "committed\n");
  git(ws, "add", "tracked.txt");
  git(ws, "commit", "-q", "-m", "local");
  writeFileSync(path.join(ws, "staged.txt"), "staged\n");
  git(ws, "add", "staged.txt");
  writeFileSync(path.join(ws, "tracked.txt"), "committed\nunstaged\n");
  writeFileSync(path.join(ws, "untracked.txt"), "loose\n");
  const head = git(ws, "rev-parse", "HEAD");

  const dir = path.join(opts.recovery, opts.taskId, id);
  mkdirSync(dir, { recursive: true, mode: 0o700 });
  const bundle = path.join(dir, "repo-0.bundle");
  git(ws, "bundle", "create", bundle, "--all");
  writeFileSync(
    path.join(dir, "repo-0.staged.patch"),
    execFileSync(
      "git",
      [
        "-c",
        "core.hooksPath=/dev/null",
        "diff",
        "--binary",
        "--cached",
        "--no-ext-diff",
        "--no-textconv",
        "--no-color",
      ],
      { cwd: ws, env: gitEnv(), encoding: "buffer" },
    ),
  );
  writeFileSync(
    path.join(dir, "repo-0.unstaged.patch"),
    execFileSync(
      "git",
      [
        "-c",
        "core.hooksPath=/dev/null",
        "diff",
        "--binary",
        "--no-ext-diff",
        "--no-textconv",
        "--no-color",
      ],
      { cwd: ws, env: gitEnv(), encoding: "buffer" },
    ),
  );
  execFileSync("tar", ["-cf", path.join(dir, "repo-0.untracked.tar"), "untracked.txt"], {
    cwd: ws,
  });

  const artifact = (name: string) => {
    const buf = readFileSync(path.join(dir, name));
    return {
      name,
      bytes: buf.length,
      sha256: createHash("sha256").update(buf).digest("hex"),
    };
  };
  const provenance = {
    task_id: opts.provenanceTaskId ?? opts.taskId,
    attempt: opts.attempt,
    claim_id: 1,
    agent_id: "agent-a",
    source_instance_id: "inst-a",
    repository_url: opts.repositoryUrl ?? REPO,
    branch,
    preserved_at: "2026-11-29T12:00:00+00:00",
    preserved_by: "test",
  };
  writeManifest(dir, {
    branch,
    created_at: provenance.preserved_at,
    format: 1,
    has_wip: true,
    instance_id: opts.taskId,
    kind: "task_workspace_preservation",
    provenance,
    repos: [
      {
        artifacts: [
          artifact("repo-0.bundle"),
          artifact("repo-0.staged.patch"),
          artifact("repo-0.unstaged.patch"),
          artifact("repo-0.untracked.tar"),
        ],
        branch,
        has_wip: true,
        head,
        kind: "worktree",
        local_commits: 1,
        rel: ".",
        remote_refs: {},
        sensitive_in_commits: [],
        skipped_sensitive: [],
        staged_count: 1,
        unstaged_count: 1,
        untracked_bytes: 6,
        untracked_count: 1,
      },
    ],
    repository_url: opts.repositoryUrl ?? REPO,
    run_id: id,
  });
  return { id, dir, head };
}

describe("restoreWorkspacePreservation", () => {
  it("round-trips bundle + staged + unstaged + untracked", async () => {
    const recovery = tmp("wsr-rec-");
    const group = tmp("wsr-g-");
    mkdirSync(group, { recursive: true });
    const { id, head } = buildPreservation({ recovery, taskId: TASK, attempt: 1 });
    const r = await restoreWorkspacePreservation({
      groupDir: group,
      recoveryRoot: recovery,
      taskId: TASK,
      repositoryUrl: REPO,
      attempt: 2,
    });
    expect(r).toMatchObject({ ok: true, restored: true, preservationId: id });
    if (!r.ok || !r.restored) return;
    const ws = taskWorkspacePath(group, TASK);
    expect(readFileSync(path.join(ws, "tracked.txt"), "utf8")).toBe("committed\nunstaged\n");
    expect(readFileSync(path.join(ws, "staged.txt"), "utf8")).toBe("staged\n");
    expect(readFileSync(path.join(ws, "untracked.txt"), "utf8")).toBe("loose\n");
    expect(git(ws, "rev-parse", "HEAD")).toBe(head);
    expect(r.proof?.manifestSha256).toMatch(/^[0-9a-f]{64}$/);
    expect(r.proof?.attempt).toBe(1);
  });

  it("refuses a corrupt artifact hash and leaves the destination absent", async () => {
    const recovery = tmp("wsr-rec-");
    const group = tmp("wsr-g-");
    mkdirSync(group, { recursive: true });
    const { dir } = buildPreservation({ recovery, taskId: TASK, attempt: 1 });
    const bundle = path.join(dir, "repo-0.bundle");
    writeFileSync(bundle, Buffer.concat([readFileSync(bundle), Buffer.from("x")]));
    const r = await restoreWorkspacePreservation({
      groupDir: group,
      recoveryRoot: recovery,
      taskId: TASK,
      repositoryUrl: REPO,
      attempt: 2,
    });
    expect(r.ok === true ? r.restored : false).toBe(false);
    expect(existsSync(taskWorkspacePath(group, TASK))).toBe(false);
  });

  it("refuses task id, branch, and too-new attempt mismatches", async () => {
    const recovery = tmp("wsr-rec-");
    const group = tmp("wsr-g-");
    mkdirSync(group, { recursive: true });

    buildPreservation({
      recovery,
      taskId: TASK,
      attempt: 1,
      provenanceTaskId: OTHER,
      id: "20261129120000-aaaaaaaaaaaa",
    });
    let r = await restoreWorkspacePreservation({
      groupDir: group,
      recoveryRoot: recovery,
      taskId: TASK,
      repositoryUrl: REPO,
      attempt: 2,
    });
    expect(r).toMatchObject({ ok: false, reason: "env_workspace_prior_unavailable" });

    rmSync(path.join(recovery, TASK), { recursive: true, force: true });
    buildPreservation({
      recovery,
      taskId: TASK,
      attempt: 1,
      branch: "argus/task-deadbeef",
      id: "20261129120000-bbbbbbbbbbbb",
    });
    r = await restoreWorkspacePreservation({
      groupDir: group,
      recoveryRoot: recovery,
      taskId: TASK,
      repositoryUrl: REPO,
      attempt: 2,
    });
    expect(r).toMatchObject({ ok: false, reason: "env_workspace_prior_unavailable" });

    rmSync(path.join(recovery, TASK), { recursive: true, force: true });
    buildPreservation({
      recovery,
      taskId: TASK,
      attempt: 5,
      id: "20261129120000-cccccccccccc",
    });
    r = await restoreWorkspacePreservation({
      groupDir: group,
      recoveryRoot: recovery,
      taskId: TASK,
      repositoryUrl: REPO,
      attempt: 2,
    });
    expect(r).toMatchObject({ ok: false, reason: "env_workspace_prior_unavailable" });
  });

  it("refuses when the destination already exists and leaves it untouched", async () => {
    const recovery = tmp("wsr-rec-");
    const group = tmp("wsr-g-");
    mkdirSync(group, { recursive: true });
    buildPreservation({ recovery, taskId: TASK, attempt: 1 });
    const ws = taskWorkspacePath(group, TASK);
    mkdirSync(ws, { recursive: true });
    writeFileSync(path.join(ws, "keep.txt"), "original\n");
    const r = await restoreWorkspacePreservation({
      groupDir: group,
      recoveryRoot: recovery,
      taskId: TASK,
      repositoryUrl: REPO,
      attempt: 2,
    });
    expect(r).toMatchObject({ ok: false, reason: "env_workspace_prior_unavailable" });
    expect(readFileSync(path.join(ws, "keep.txt"), "utf8")).toBe("original\n");
  });

  it("skips a corrupt newest preservation and restores an older verified one", async () => {
    const recovery = tmp("wsr-rec-");
    const group = tmp("wsr-g-");
    mkdirSync(group, { recursive: true });
    const older = buildPreservation({
      recovery,
      taskId: TASK,
      attempt: 1,
      id: "20261129110000-aaaaaaaaaaaa",
    });
    const newer = buildPreservation({
      recovery,
      taskId: TASK,
      attempt: 1,
      id: "20261129120000-bbbbbbbbbbbb",
    });
    const bundle = path.join(newer.dir, "repo-0.bundle");
    writeFileSync(bundle, Buffer.concat([readFileSync(bundle), Buffer.from("corrupt")]));
    const r = await restoreWorkspacePreservation({
      groupDir: group,
      recoveryRoot: recovery,
      taskId: TASK,
      repositoryUrl: REPO,
      attempt: 2,
    });
    expect(r).toMatchObject({ ok: true, restored: true, preservationId: older.id });
    expect(git(taskWorkspacePath(group, TASK), "rev-parse", "HEAD")).toBe(older.head);
  });

  it("refuses an untracked member whose name would parse as a tar option", async () => {
    const recovery = tmp("wsr-rec-");
    const group = tmp("wsr-g-");
    mkdirSync(group, { recursive: true });
    const built = buildPreservation({ recovery, taskId: TASK, attempt: 1 });
    // Replace the untracked archive with one holding a hostile option-like name.
    const tarPath = path.join(built.dir, "repo-0.untracked.tar");
    const hostileDir = tmp("wsr-hostile-");
    writeFileSync(path.join(hostileDir, "--checkpoint-action=exec=sh pwned.sh"), "x\n");
    execFileSync("tar", [
      "-cf",
      tarPath,
      "-C",
      hostileDir,
      "--",
      "--checkpoint-action=exec=sh pwned.sh",
    ]);
    const buf = readFileSync(tarPath);
    const manifest = JSON.parse(readFileSync(path.join(built.dir, "manifest.json"), "utf8"));
    manifest.repos[0].artifacts = manifest.repos[0].artifacts.map((a: { name: string }) =>
      a.name === "repo-0.untracked.tar"
        ? {
            name: a.name,
            bytes: buf.length,
            sha256: createHash("sha256").update(buf).digest("hex"),
          }
        : a,
    );
    writeManifest(built.dir, manifest);
    const r = await restoreWorkspacePreservation({
      groupDir: group,
      recoveryRoot: recovery,
      taskId: TASK,
      repositoryUrl: REPO,
      attempt: 2,
    });
    expect(r).toMatchObject({ ok: false, reason: "env_workspace_prior_unavailable" });
    expect(() => taskWorkspacePath(group, TASK)).not.toThrow();
    expect(existsSync(taskWorkspacePath(group, TASK))).toBe(false);
  });
});
