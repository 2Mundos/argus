import { execFileSync } from "node:child_process";
import { createHash, randomUUID } from "node:crypto";
import {
  chmodSync,
  existsSync,
  lstatSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  readlinkSync,
  renameSync,
  rmSync,
  statSync,
  symlinkSync,
  writeFileSync,
} from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import {
  acquireLease,
  type CheckpointSupersession,
  checkpointRef,
  checkpointTaskWorkspace,
  GIT_STEP_TIMEOUT_MS,
  type PublicationProof,
  parseCheckpointRef,
  parsePreservationRef,
  preservationRef,
  resolutionEvidence,
  resolveStaleCheckpoint,
  restoreTaskWorkspace,
  supersedeCheckpoints,
  supersedeOlderCheckpoint,
} from "./argus-checkpoint.js";
import {
  defaultGit,
  fencePriorWorkspaces,
  type GitRunner,
  type PriorWorkspace,
  prepareTaskWorkspace,
  TASK_WORKSPACES_DIR,
  taskWorkspacePath,
  WORKER_GIT_HOOKS_PATH,
} from "./argus-workspace.js";

// Patch steps (gitToFile) run git directly, not through the injected runner: observe them at
// the process boundary. They are the only callers that ask for a buffer.
const patchSteps = vi.hoisted(() => ({
  seen: [] as { timeout?: number }[],
  kill: false,
}));
vi.mock("node:child_process", async (importOriginal) => {
  const actual = await importOriginal<typeof import("node:child_process")>();
  const { promisify: p } = await import("node:util");
  const real = p(actual.execFile) as (...a: unknown[]) => Promise<unknown>;
  const execFile = Object.assign(actual.execFile.bind(actual), {
    [p.custom]: (file: string, args: string[], opts: { encoding?: string; timeout?: number }) => {
      if (opts?.encoding === "buffer") {
        patchSteps.seen.push({ timeout: opts.timeout });
        if (patchSteps.kill)
          return Promise.reject(
            Object.assign(new Error("Command failed: git diff"), {
              killed: true,
              signal: "SIGTERM",
              code: null,
            }),
          );
      }
      return real(file, args, opts);
    },
  });
  return { ...actual, execFile };
});
afterEach(() => {
  patchSteps.seen.length = 0;
  patchSteps.kill = false;
});

const REPO = "https://git.example.test/org/repo.git";
const NODE = "node-a";

const saved = { HOME: process.env.HOME, XDG_CONFIG_HOME: process.env.XDG_CONFIG_HOME };
let home = "";
beforeAll(() => {
  home = mkdtempSync(path.join(os.tmpdir(), "argus-ckpt-home-"));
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

/** Every entry under `dir` outside .git: content hashes, link targets, modes. */
function snapshot(dir: string, skipGit = true): Record<string, string> {
  const out: Record<string, string> = {};
  const walk = (p: string) => {
    const st = lstatSync(p);
    const rel = path.relative(dir, p) || ".";
    if (skipGit && rel === ".git") return;
    if (st.isSymbolicLink()) out[rel] = `link:${readlinkSync(p)}`;
    else if (st.isDirectory()) {
      out[rel] = "dir";
      for (const name of readdirSync(p)) walk(path.join(p, name));
    } else {
      const sha = createHash("sha256").update(readFileSync(p)).digest("hex");
      out[rel] = `file:${(st.mode & 0o777).toString(8)}:${sha}`;
    }
  };
  walk(dir);
  return out;
}

const dirs: string[] = [];
afterEach(() => {
  for (const d of dirs.splice(0)) rmSync(d, { recursive: true, force: true });
});
const tmp = (prefix: string) => {
  const d = mkdtempSync(path.join(os.tmpdir(), prefix));
  dirs.push(d);
  return d;
};

interface World {
  taskId: string;
  store: string;
  groupA: string; // instance A (interrupted)
  groupB: string; // instance B (resumes), isolated from A
  wsA: string;
}

/** Instance A holds: published base, 2 unpublished commits, staged, unstaged, untracked work. */
async function world(repositoryUrl = REPO): Promise<World> {
  const taskId = randomUUID();
  const root = tmp("argus-ckpt-");
  const store = path.join(root, "store");
  const groupA = path.join(root, "instance-a", "groups", "argus");
  const groupB = path.join(root, "instance-b", "groups", "argus");
  mkdirSync(groupA, { recursive: true });
  mkdirSync(groupB, { recursive: true });
  const prepared = await prepareTaskWorkspace({ groupDir: groupA, taskId, repositoryUrl });
  if (!prepared.ok) throw new Error(prepared.error);
  const ws = prepared.path;
  writeFileSync(path.join(ws, "base.txt"), "base\n");
  writeFileSync(path.join(ws, "tracked.txt"), "one\n");
  writeFileSync(path.join(ws, ".gitignore"), "ignored.log\n");
  git(ws, "add", ".");
  git(ws, "commit", "-q", "-m", "base");
  git(ws, "update-ref", "refs/remotes/origin/main", "HEAD"); // published
  writeFileSync(path.join(ws, "unpublished-1.txt"), "u1\n");
  git(ws, "add", ".");
  git(ws, "commit", "-q", "-m", "unpublished 1");
  writeFileSync(path.join(ws, "tracked.txt"), "one\ntwo\n");
  git(ws, "commit", "-q", "-am", "unpublished 2");
  // staged: new file + modification; unstaged: another modification; binary too
  writeFileSync(path.join(ws, "staged-new.txt"), "staged\n");
  writeFileSync(path.join(ws, "base.txt"), "base\nstaged edit\n");
  writeFileSync(path.join(ws, "blob.bin"), Buffer.from([0, 1, 2, 255, 254, 0]));
  git(ws, "add", "staged-new.txt", "base.txt", "blob.bin");
  writeFileSync(path.join(ws, "tracked.txt"), "one\ntwo\nunstaged edit\n");
  // untracked: nested file, executable, relative symlink, ignored file, a secret
  mkdirSync(path.join(ws, "src", "deep"), { recursive: true });
  writeFileSync(path.join(ws, "src", "deep", "new.ts"), "export const x = 1;\n");
  writeFileSync(path.join(ws, "run.sh"), "#!/bin/sh\n", { mode: 0o755 });
  chmodSync(path.join(ws, "run.sh"), 0o755);
  symlinkSync("src/deep/new.ts", path.join(ws, "link.ts"));
  writeFileSync(path.join(ws, "ignored.log"), "noise\n");
  writeFileSync(path.join(ws, ".env"), "TOKEN=super-secret-value\n");
  return { taskId, store, groupA, groupB, wsA: ws };
}

const ckpt = (w: World, over: Partial<Parameters<typeof checkpointTaskWorkspace>[0]> = {}) =>
  checkpointTaskWorkspace({
    groupDir: w.groupA,
    storeRoot: w.store,
    taskId: w.taskId,
    attempt: 1,
    repositoryUrl: REPO,
    nodeId: NODE,
    ...over,
  });
const restore = (w: World, over: Partial<Parameters<typeof restoreTaskWorkspace>[0]> = {}) =>
  restoreTaskWorkspace({
    groupDir: w.groupB,
    storeRoot: w.store,
    taskId: w.taskId,
    repositoryUrl: REPO,
    attempt: 2,
    nodeId: NODE,
    ...over,
  });
const taskStore = (w: World) => path.join(w.store, w.taskId);
const checkpointDir = (w: World) =>
  path.join(
    taskStore(w),
    readdirSync(taskStore(w))
      .filter((n) => /^\d{14}-/.test(n))
      .sort()
      .pop() as string,
  );
const wsB = (w: World) => taskWorkspacePath(w.groupB, w.taskId);

describe("checkpoint and restore across two isolated instances", () => {
  it("restores commits, staged, unstaged and untracked work with identical hashes", async () => {
    const w = await world();
    const before = snapshot(w.wsA);
    const headA = git(w.wsA, "rev-parse", "HEAD");
    const statusA = git(w.wsA, "status", "--porcelain=v1");
    const stagedDiffA = git(w.wsA, "diff", "--cached", "--binary");
    const unstagedDiffA = git(w.wsA, "diff", "--binary");
    const logA = git(w.wsA, "log", "--format=%H %s");

    const c = await ckpt(w);
    expect(c).toMatchObject({ ok: true, empty: false });
    // the source is never modified by a checkpoint
    expect(snapshot(w.wsA)).toEqual(before);
    expect(git(w.wsA, "rev-parse", "HEAD")).toBe(headA);

    // "interrupted": instance A is gone for B's purposes; B shares nothing but the store
    expect(existsSync(wsB(w))).toBe(false);
    const r = await restore(w);
    expect(r).toMatchObject({ ok: true, restored: true, head: headA });
    if (!r.ok || !r.restored || !c.ok || c.empty) throw new Error("unreachable");
    expect(r.manifestSha256).toBe(c.manifestSha256);

    const ws = wsB(w);
    expect(git(ws, "rev-parse", "HEAD")).toBe(headA);
    expect(git(ws, "log", "--format=%H %s")).toBe(logA);
    expect(git(ws, "symbolic-ref", "HEAD")).toBe(`refs/heads/argus/task-${w.taskId.slice(0, 8)}`);
    expect(git(ws, "config", "--get-all", "remote.origin.url")).toBe(REPO);
    expect(git(ws, "diff", "--cached", "--binary")).toBe(stagedDiffA);
    expect(git(ws, "diff", "--binary")).toBe(unstagedDiffA);

    // everything but the ignored file and the secret is byte-identical, modes included
    const after = snapshot(ws);
    const expected = { ...before };
    delete expected["ignored.log"];
    delete expected[".env"];
    expect(after).toEqual(expected);
    expect(git(ws, "status", "--porcelain=v1")).toBe(
      statusA
        .split("\n")
        .filter((l) => !l.endsWith(".env"))
        .join("\n"),
    );
    expect(readlinkSync(path.join(ws, "link.ts"))).toBe("src/deep/new.ts");

    // the restored workspace is what the next attempt's preflight expects
    const again = await prepareTaskWorkspace({
      groupDir: w.groupB,
      taskId: w.taskId,
      repositoryUrl: REPO,
    });
    expect(again).toMatchObject({ ok: true, created: false });
    // A kept its own work too: a restore never reads or moves it
    expect(snapshot(w.wsA)).toEqual(before);
  });

  it("leaves nothing for a clean or missing workspace", async () => {
    const w = await world();
    expect(await ckpt(w, { groupDir: w.groupB })).toEqual({ ok: true, empty: true }); // no workspace
    git(w.wsA, "add", "-A", "--", ".", ":!.env");
    git(w.wsA, "commit", "-q", "-m", "all in");
    git(w.wsA, "update-ref", "refs/remotes/origin/main", "HEAD"); // now published
    rmSync(path.join(w.wsA, ".env"));
    expect(await ckpt(w)).toEqual({ ok: true, empty: true });
    expect(existsSync(taskStore(w))).toBe(false);
    expect(await restore(w)).toEqual({ ok: true, restored: false, reason: "none" });
  });

  it("restores an unborn branch with only untracked and staged work", async () => {
    const taskId = randomUUID();
    const root = tmp("argus-ckpt-unborn-");
    const groupA = path.join(root, "a");
    const groupB = path.join(root, "b");
    mkdirSync(groupA);
    mkdirSync(groupB);
    const p = await prepareTaskWorkspace({ groupDir: groupA, taskId, repositoryUrl: REPO });
    if (!p.ok) throw new Error(p.error);
    writeFileSync(path.join(p.path, "a.txt"), "a\n");
    writeFileSync(path.join(p.path, "b.txt"), "b\n");
    git(p.path, "add", "a.txt");
    const w: World = { taskId, store: path.join(root, "store"), groupA, groupB, wsA: p.path };
    expect(await ckpt(w)).toMatchObject({ ok: true, empty: false });
    expect(await restore(w)).toMatchObject({ ok: true, restored: true, head: null });
    expect(git(wsB(w), "status", "--porcelain=v1")).toBe("A  a.txt\n?? b.txt");
  });

  it("saves the rest of the work around a nested repository, which it names but does not copy", async () => {
    const w = await world();
    const nested = path.join(w.wsA, "vendor", "lib");
    mkdirSync(nested, { recursive: true });
    git(nested, "init", "-q");
    writeFileSync(path.join(nested, "lib.txt"), "nested work\n");
    const c = await ckpt(w);
    expect(c).toMatchObject({ ok: true, empty: false });
    const m = JSON.parse(readFileSync(path.join(checkpointDir(w), "manifest.json"), "utf8"));
    expect(m.skipped_nested).toEqual(["vendor/lib/"]);
    expect(m.untracked.map((u: { path: string }) => u.path)).not.toContain("vendor/lib/");
    expect(await restore(w)).toMatchObject({ ok: true, restored: true });
    expect(existsSync(path.join(wsB(w), "vendor"))).toBe(false);
    expect(readFileSync(path.join(wsB(w), "staged-new.txt"), "utf8")).toBe("staged\n");
  });
});

describe("restore verifies content, not git's auto-abbreviated object names", () => {
  /** A whole-tree staged workspace with no commit, as captured on the measured node. */
  async function wholeTree(manyObjects = false) {
    const taskId = randomUUID();
    const root = tmp("argus-ckpt-abbrev-");
    const groupA = path.join(root, "a");
    const groupB = path.join(root, "b");
    mkdirSync(groupA);
    mkdirSync(groupB);
    const p = await prepareTaskWorkspace({ groupDir: groupA, taskId, repositoryUrl: REPO });
    if (!p.ok) throw new Error(p.error);
    if (manyObjects) {
      // enough loose objects that git abbreviates ids to 8 hex here and 7 in a fresh repository
      const names = Array.from({ length: 17000 }, (_x, i) => {
        const f = path.join(root, `o${i}`);
        writeFileSync(f, `object ${i}\n`);
        return f;
      });
      execFileSync("git", ["hash-object", "-w", "--stdin-paths"], {
        cwd: p.path,
        env: gitEnv(),
        input: names.join("\n"),
        stdio: ["pipe", "ignore", "inherit"],
      });
    }
    mkdirSync(path.join(p.path, "tree"));
    for (let i = 0; i < 300; i++)
      writeFileSync(path.join(p.path, "tree", `f${i}.txt`), `file ${i}\n`.repeat(20));
    writeFileSync(path.join(p.path, "tree", "blob.bin"), Buffer.from([0, 1, 2, 255, 0, 9]));
    writeFileSync(path.join(p.path, "tree", "run.sh"), "#!/bin/sh\n", { mode: 0o755 });
    chmodSync(path.join(p.path, "tree", "run.sh"), 0o755);
    git(p.path, "add", "tree");
    const w: World = { taskId, store: path.join(root, "store"), groupA, groupB, wsA: p.path };
    return w;
  }

  /** Rewrites a saved checkpoint as format 1 with 8-hex abbreviated ids and fixed-up hashes. */
  function asLegacy(w: World, abbrev: number) {
    const dir = checkpointDir(w);
    const mfile = path.join(dir, "manifest.json");
    const m = JSON.parse(readFileSync(mfile, "utf8"));
    m.format = 1;
    for (const f of m.files as { name: string; bytes: number; sha256: string }[]) {
      if (!f.name.endsWith(".patch")) continue;
      const file = path.join(dir, f.name);
      const text = readFileSync(file)
        .toString("latin1")
        .replace(
          // git keeps full ids on binary hunks, which cannot be applied otherwise
          /^index ([0-9a-f]+)\.\.([0-9a-f]+)(?=[^\n]*\n(?!GIT binary patch))/gm,
          (_x, a: string, b: string) => `index ${a.slice(0, abbrev)}..${b.slice(0, abbrev)}`,
        );
      chmodSync(file, 0o600);
      writeFileSync(file, Buffer.from(text, "latin1"));
      f.bytes = statSync(file).size;
      f.sha256 = createHash("sha256").update(readFileSync(file)).digest("hex");
    }
    chmodSync(mfile, 0o600);
    writeFileSync(mfile, JSON.stringify(m, null, 2));
  }

  it("restores a whole-tree, head-null checkpoint captured with longer object ids", async () => {
    const w = await wholeTree(true);
    expect(await ckpt(w)).toMatchObject({ ok: true, empty: false });
    const patch = readFileSync(path.join(checkpointDir(w), "staged.patch"), "latin1");
    expect(patch).toMatch(/^index 0{40}\.\.[0-9a-f]{40}/m); // stable, full-length ids
    const r = await restore(w);
    expect(r).toMatchObject({ ok: true, restored: true, head: null });
    if (!r.ok || !r.restored) throw new Error("unreachable");
    expect(r.proof).toBeTruthy();
    expect(git(wsB(w), "diff", "--cached", "--name-only").split("\n")).toHaveLength(302);
    expect(snapshot(wsB(w))).toEqual(snapshot(w.wsA));
  });

  it("still restores a format 1 checkpoint recorded with shorter, differently sized ids", async () => {
    // asLegacy writes 8-hex ids; the fresh restore repository abbreviates to 7. No bulk objects needed.
    const w = await wholeTree();
    expect(await ckpt(w)).toMatchObject({ ok: true });
    asLegacy(w, 8);
    expect(
      JSON.parse(readFileSync(path.join(checkpointDir(w), "manifest.json"), "utf8")).format,
    ).toBe(1);
    expect(await restore(w)).toMatchObject({ ok: true, restored: true, head: null });
    expect(snapshot(wsB(w))).toEqual(snapshot(w.wsA));
  });

  it("fails closed when a recorded object id lies about the content", async () => {
    const w = await wholeTree();
    expect(await ckpt(w)).toMatchObject({ ok: true });
    const dir = checkpointDir(w);
    const mfile = path.join(dir, "manifest.json");
    const m = JSON.parse(readFileSync(mfile, "utf8"));
    const f = m.files.find((x: { name: string }) => x.name === "staged.patch");
    const file = path.join(dir, "staged.patch");
    const text = readFileSync(file, "latin1").replace(
      /^(index 0{40}\.\.)[0-9a-f]/m,
      (_x, a: string) => `${a}${_x.endsWith("f") ? "0" : "f"}`,
    );
    chmodSync(file, 0o600);
    writeFileSync(file, Buffer.from(text, "latin1"));
    f.bytes = statSync(file).size;
    f.sha256 = createHash("sha256").update(readFileSync(file)).digest("hex");
    chmodSync(mfile, 0o600);
    writeFileSync(mfile, JSON.stringify(m, null, 2));
    expect(await restore(w)).toMatchObject({ ok: false, reason: "env_checkpoint_invalid" });
    expect(existsSync(wsB(w))).toBe(false);
  });

  for (const legacy of [false, true]) {
    it(`does not report already_present after a one-byte change (format ${legacy ? 1 : 2})`, async () => {
      const w = await wholeTree();
      expect(await ckpt(w)).toMatchObject({ ok: true });
      if (legacy) asLegacy(w, 8);
      expect(await restore(w)).toMatchObject({ ok: true, restored: true });
      expect(await restore(w)).toMatchObject({
        ok: true,
        restored: false,
        reason: "already_present",
      });
      const f = path.join(wsB(w), "tree", "f7.txt");
      writeFileSync(f, readFileSync(f, "utf8").replace("file 7", "file 8"));
      git(wsB(w), "add", "tree/f7.txt"); // same names, one byte different
      expect(await restore(w)).toMatchObject({ ok: false, reason: "env_checkpoint_conflict" });
      git(wsB(w), "reset", "-q", "--hard");
    });
  }

  it("does not report already_present after a mode change or a missing file", async () => {
    const w = await wholeTree();
    expect(await ckpt(w)).toMatchObject({ ok: true });
    expect(await restore(w)).toMatchObject({ ok: true, restored: true });
    chmodSync(path.join(wsB(w), "tree", "run.sh"), 0o644);
    git(wsB(w), "add", "tree/run.sh");
    expect(await restore(w)).toMatchObject({ ok: false, reason: "env_checkpoint_conflict" });
    git(wsB(w), "rm", "-q", "-f", "tree/f1.txt");
    expect(await restore(w)).toMatchObject({ ok: false, reason: "env_checkpoint_conflict" });
  });
});

describe("a GitHub repository spelled in another letter case", () => {
  const CONFIGURED = "https://github.com/org/repo.git";
  const CANONICAL = "https://github.com/Org/Repo.git";
  const origins = (ws: string) => git(ws, "config", "--get-all", "remote.origin.url");

  it.each([
    ["the canonical task URL", CONFIGURED, CANONICAL],
    ["the configured task URL", CANONICAL, CONFIGURED],
    ["an origin without .git", "https://github.com/ORG/REPO", CANONICAL],
  ])("saves under %s and never rewrites origin", async (_, origin, taskUrl) => {
    const w = await world(CONFIGURED);
    git(w.wsA, "remote", "set-url", "origin", origin);
    const c = await ckpt(w, { repositoryUrl: taskUrl });
    expect(c).toMatchObject({ ok: true, empty: false });
    expect(origins(w.wsA)).toBe(origin);
  });

  it("restores a checkpoint stored under the configured spelling once the task URL is canonical", async () => {
    const w = await world(CONFIGURED);
    const c = await ckpt(w, { repositoryUrl: CONFIGURED });
    if (!c.ok || c.empty) throw new Error("no checkpoint");
    const manifest = path.join(checkpointDir(w), "manifest.json");
    expect(JSON.parse(readFileSync(manifest, "utf8")).repository_url).toBe(CONFIGURED);
    expect(await restore(w, { repositoryUrl: CANONICAL })).toMatchObject({
      ok: true,
      restored: true,
    });
    expect(origins(wsB(w))).toBe(CANONICAL);
    // the restored workspace, read under the other spelling: a no-op, origin untouched
    expect(await restore(w, { repositoryUrl: CONFIGURED })).toMatchObject({
      ok: true,
      reason: "already_present",
    });
    expect(origins(wsB(w))).toBe(CANONICAL);
    expect(JSON.parse(readFileSync(manifest, "utf8")).repository_url).toBe(CONFIGURED);
  });

  it("restores into a pristine workspace whose origin has the other spelling", async () => {
    const w = await world(CONFIGURED);
    const c = await ckpt(w, { repositoryUrl: CONFIGURED });
    if (!c.ok || c.empty) throw new Error("no checkpoint");
    const p = await prepareTaskWorkspace({
      groupDir: w.groupB,
      taskId: w.taskId,
      repositoryUrl: CONFIGURED,
    });
    if (!p.ok) throw new Error(p.error);
    expect(await restore(w, { repositoryUrl: CANONICAL })).toMatchObject({
      ok: true,
      restored: true,
    });
  });

  it("still refuses another repository, a Gitea case mismatch and two origins", async () => {
    const w = await world(CONFIGURED);
    git(w.wsA, "remote", "set-url", "origin", "https://github.com/Org/Other.git");
    expect(await ckpt(w, { repositoryUrl: CONFIGURED })).toMatchObject({
      ok: false,
      reason: "env_checkpoint_invalid",
    });
    git(w.wsA, "remote", "set-url", "origin", CANONICAL);
    git(w.wsA, "config", "--add", "remote.origin.url", CONFIGURED);
    expect(await ckpt(w, { repositoryUrl: CONFIGURED })).toMatchObject({
      ok: false,
      reason: "env_checkpoint_invalid",
    });
    git(w.wsA, "config", "--unset", "remote.origin.url", "^https://github.com/org/repo.git$");
    const c = await ckpt(w, { repositoryUrl: CANONICAL });
    if (!c.ok || c.empty) throw new Error("no checkpoint");
    for (const repositoryUrl of [
      "https://github.com/org/other.git",
      "https://github.com/org/repo.git/",
      "http://github.com/org/repo.git",
    ])
      expect(await restore(w, { repositoryUrl })).toMatchObject({
        ok: false,
        reason: "env_checkpoint_invalid",
      });
    expect(existsSync(wsB(w))).toBe(false);

    const g = await world();
    const gitea = "https://git.example.test/Org/Repo.git";
    expect(await ckpt(g, { repositoryUrl: gitea })).toMatchObject({
      ok: false,
      reason: "env_checkpoint_invalid",
    });
    expect(origins(g.wsA)).toBe(REPO);
    const gc = await ckpt(g);
    if (!gc.ok || gc.empty) throw new Error("no checkpoint");
    expect(await restore(g, { repositoryUrl: gitea })).toMatchObject({
      ok: false,
      reason: "env_checkpoint_invalid",
    });
    expect(existsSync(wsB(g))).toBe(false);
  });
});

describe("a checkpoint that cannot be trusted blocks the resume and never discards work", () => {
  async function ready() {
    const w = await world();
    const c = await ckpt(w);
    if (!c.ok || c.empty) throw new Error("no checkpoint");
    return { w, c };
  }
  const nothingRestored = (w: World) => expect(existsSync(wsB(w))).toBe(false);

  it("rejects a file whose hash changed", async () => {
    const { w } = await ready();
    const dir = checkpointDir(w);
    chmodSync(path.join(dir, "unstaged.patch"), 0o600);
    writeFileSync(path.join(dir, "unstaged.patch"), "tampered\n");
    const r = await restore(w);
    expect(r).toMatchObject({ ok: false, reason: "env_checkpoint_invalid" });
    nothingRestored(w);
    expect(existsSync(path.join(dir, "manifest.json"))).toBe(true); // kept for forensics
  });

  it("rejects a truncated bundle and a missing file", async () => {
    const { w } = await ready();
    const dir = checkpointDir(w);
    const bundle = path.join(dir, "work.bundle");
    writeFileSync(bundle, readFileSync(bundle).subarray(0, 40));
    expect(await restore(w)).toMatchObject({ ok: false, reason: "env_checkpoint_invalid" });
    rmSync(bundle);
    expect(await restore(w)).toMatchObject({ ok: false, reason: "env_checkpoint_unavailable" });
    nothingRestored(w);
  });

  it("ignores an incomplete write (no manifest) but requires an expected checkpoint to exist", async () => {
    const { w, c } = await ready();
    // a half-written checkpoint of a crashed writer is hidden and never chosen
    mkdirSync(path.join(taskStore(w), ".tmp-20990101000000-aaaaaaaaaaaa"), { mode: 0o700 });
    mkdirSync(path.join(taskStore(w), "20990101000000-bbbbbbbbbbbb"), { mode: 0o700 });
    expect(await restore(w, { expected: { id: c.id, sha256: c.manifestSha256 } })).toMatchObject({
      ok: true,
      restored: true,
    });
    rmSync(wsB(w), { recursive: true });
    const r = await restore(w, {
      expected: { id: "20990101000000-bbbbbbbbbbbb", sha256: "0".repeat(64) },
    });
    expect(r).toMatchObject({ ok: false, reason: "env_checkpoint_unavailable" });
    nothingRestored(w);
  });

  it("requires the expected manifest digest", async () => {
    const { w, c } = await ready();
    expect(await restore(w, { expected: { id: c.id, sha256: "f".repeat(64) } })).toMatchObject({
      ok: false,
      reason: "env_checkpoint_invalid",
    });
    nothingRestored(w);
  });

  it("fails closed when the expected checkpoint is not in this node's store", async () => {
    const w = await world();
    const missing = { id: "20260101000000-aaaaaaaaaaaa", sha256: "a".repeat(64) };
    expect(await restore(w, { expected: missing })).toMatchObject({
      ok: false,
      reason: "env_checkpoint_unavailable",
    });
    nothingRestored(w);
  });

  it("refuses another node: no transport is proven", async () => {
    const { w } = await ready();
    const r = await restore(w, { nodeId: "node-b" });
    expect(r).toMatchObject({ ok: false, reason: "env_checkpoint_unavailable" });
    expect((r as { error: string }).error).toMatch(/no proven transport/);
    nothingRestored(w);
  });

  it("refuses another repository and another task", async () => {
    const { w } = await ready();
    expect(
      await restore(w, { repositoryUrl: "https://git.example.test/org/other.git" }),
    ).toMatchObject({
      ok: false,
      reason: "env_checkpoint_invalid",
    });
    // the same bytes filed under a different task id are not that task's checkpoint
    const other = randomUUID();
    mkdirSync(path.join(w.store, other), { mode: 0o700 });
    const id = path.basename(checkpointDir(w));
    execFileSync("cp", ["-a", checkpointDir(w), path.join(w.store, other, id)]);
    const r = await restore(w, { taskId: other });
    expect(r).toMatchObject({ ok: false, reason: "env_checkpoint_invalid" });
    expect(await restore(w, { taskId: "../escape" })).toMatchObject({
      ok: false,
      reason: "env_checkpoint_invalid",
    });
    expect(
      await restore(w, { repositoryUrl: "https://user:pw@git.example.test/org/repo.git" }),
    ).toMatchObject({
      ok: false,
    });
  });

  it("refuses a store or task directory open to other users, or replaced by a symlink", async () => {
    const { w } = await ready();
    chmodSync(w.store, 0o755);
    expect(await restore(w)).toMatchObject({ ok: false, reason: "env_checkpoint_invalid" });
    chmodSync(w.store, 0o700);
    chmodSync(taskStore(w), 0o755);
    expect(await restore(w)).toMatchObject({ ok: false, reason: "env_checkpoint_invalid" });
    chmodSync(taskStore(w), 0o700);
    const moved = `${taskStore(w)}-real`;
    renameSync(taskStore(w), moved);
    symlinkSync(moved, taskStore(w));
    expect(await restore(w)).toMatchObject({ ok: false, reason: "env_checkpoint_invalid" });
    nothingRestored(w);
  });

  it("rejects a manifest that points outside the checkpoint or at an unsafe path", async () => {
    const { w } = await ready();
    const mfile = path.join(checkpointDir(w), "manifest.json");
    const m = JSON.parse(readFileSync(mfile, "utf8"));
    m.untracked[0].path = "../../escape.txt";
    chmodSync(mfile, 0o600);
    writeFileSync(mfile, JSON.stringify(m));
    expect(await restore(w)).toMatchObject({ ok: false, reason: "env_checkpoint_invalid" });
    const m2 = JSON.parse(readFileSync(mfile, "utf8"));
    m2.untracked[0].path = "ok.txt";
    m2.files[0].name = "../../etc/passwd";
    writeFileSync(mfile, JSON.stringify(m2));
    expect(await restore(w)).toMatchObject({ ok: false, reason: "env_checkpoint_invalid" });
    nothingRestored(w);
    expect(existsSync(path.join(w.store, "..", "escape.txt"))).toBe(false);
  });

  it("never replaces different work in the destination", async () => {
    const { w } = await ready();
    const p = await prepareTaskWorkspace({
      groupDir: w.groupB,
      taskId: w.taskId,
      repositoryUrl: REPO,
    });
    if (!p.ok) throw new Error(p.error);
    writeFileSync(path.join(p.path, "other-work.txt"), "mine\n");
    const before = snapshot(p.path, false);
    const r = await restore(w);
    expect(r).toMatchObject({ ok: false, reason: "env_checkpoint_conflict" });
    expect(snapshot(p.path, false)).toEqual(before);
  });

  it("does not use the wrong branch: a destination on another branch is a conflict", async () => {
    const { w } = await ready();
    const p = await prepareTaskWorkspace({
      groupDir: w.groupB,
      taskId: w.taskId,
      repositoryUrl: REPO,
    });
    if (!p.ok) throw new Error(p.error);
    git(p.path, "symbolic-ref", "HEAD", "refs/heads/main");
    expect(await restore(w)).toMatchObject({ ok: false, reason: "env_checkpoint_conflict" });
    expect(git(p.path, "symbolic-ref", "HEAD")).toBe("refs/heads/main");
  });

  it("is idempotent, and swaps in over a pristine bootstrap workspace", async () => {
    const { w } = await ready();
    const p = await prepareTaskWorkspace({
      groupDir: w.groupB,
      taskId: w.taskId,
      repositoryUrl: REPO,
    });
    if (!p.ok) throw new Error(p.error);
    expect(await restore(w)).toMatchObject({ ok: true, restored: true });
    const snap = snapshot(p.path, false);
    const noop = await restore(w);
    expect(noop).toMatchObject({ ok: true, restored: false, reason: "already_present" });
    if (noop.ok && noop.restored === false && noop.reason === "already_present")
      expect(noop.proof.manifestSha256).toHaveLength(64);
    expect(snapshot(p.path, false)).toEqual(snap);
    expect(readdirSync(path.dirname(p.path)).filter((n) => n.startsWith("."))).toEqual([]);
  });

  it.each([
    ["an untracked file", "src/deep/new.ts", "export const x = 2;\n"],
    ["an unstaged edit", "tracked.txt", "one\ntwo\nOTHER edit\n"],
    ["a staged-only file", "staged-new.txt", "stagEd\n"],
  ])(
    "does not call same paths with different contents already present (%s)",
    async (_n, rel, body) => {
      const { w } = await ready();
      expect(await restore(w)).toMatchObject({ ok: true, restored: true });
      writeFileSync(path.join(wsB(w), rel), body);
      const snap = snapshot(wsB(w), false);
      expect(await restore(w)).toMatchObject({ ok: false, reason: "env_checkpoint_conflict" });
      expect(snapshot(wsB(w), false)).toEqual(snap); // the diverging work is kept
    },
  );
});

describe("restore over a leftover workspace", () => {
  /** Restore once into B, then turn B into a clean checkout at `at` (published, so no local commit). */
  async function leftover(w: World, at: "head" | "base"): Promise<string> {
    expect(await restore(w)).toMatchObject({ ok: true, restored: true });
    const ws = wsB(w);
    const target = git(ws, "rev-parse", at === "head" ? "HEAD" : "HEAD~2");
    git(ws, "reset", "-q", "--hard", target);
    git(ws, "clean", "-qfdx");
    git(ws, "update-ref", "refs/remotes/origin/main", target);
    writeFileSync(path.join(ws, ".git", "leftover-marker"), "old\n");
    return ws;
  }
  const restoredWorkspace = (w: World, c: Awaited<ReturnType<typeof ckpt>>, before: string) => {
    if (!c.ok || c.empty) throw new Error("unreachable");
    expect(git(wsB(w), "rev-parse", "HEAD")).toBe(before);
    expect(existsSync(path.join(wsB(w), ".git", "leftover-marker"))).toBe(false); // the old directory is gone
    expect(git(wsB(w), "diff", "--cached", "--name-only")).toContain("staged-new.txt");
    expect(readdirSync(path.dirname(wsB(w))).filter((n) => n.startsWith("."))).toEqual([]);
  };

  it.each(["head", "base"] as const)("replaces a clean leftover at the %s", async (at) => {
    const w = await world();
    const headA = git(w.wsA, "rev-parse", "HEAD");
    const c = await ckpt(w);
    await leftover(w, at);
    const r = await restore(w);
    expect(r).toMatchObject({ ok: true, restored: true, head: headA });
    restoredWorkspace(w, c, headA);
    expect(snapshot(wsB(w))).toEqual(
      Object.fromEntries(
        Object.entries(snapshot(w.wsA)).filter(([k]) => !["ignored.log", ".env"].includes(k)),
      ),
    );
  });

  it("still reports already_present for a leftover equal to the checkpoint", async () => {
    const w = await world();
    await ckpt(w);
    expect(await restore(w)).toMatchObject({ ok: true, restored: true });
    expect(await restore(w)).toMatchObject({
      ok: true,
      restored: false,
      reason: "already_present",
    });
  });

  it.each([
    [
      "a local commit",
      (ws: string) => {
        writeFileSync(path.join(ws, "mine.txt"), "m\n");
        git(ws, "add", "mine.txt");
        git(ws, "commit", "-q", "-m", "mine");
      },
    ],
    [
      "a staged change",
      (ws: string) => {
        writeFileSync(path.join(ws, "mine.txt"), "m\n");
        git(ws, "add", "mine.txt");
      },
    ],
    ["an unstaged change", (ws: string) => writeFileSync(path.join(ws, "base.txt"), "edited\n")],
    ["an untracked file", (ws: string) => writeFileSync(path.join(ws, "mine.txt"), "m\n")],
    [
      "a stash",
      (ws: string) => {
        writeFileSync(path.join(ws, "base.txt"), "edited\n");
        git(ws, "stash", "-q");
      },
    ],
    ["another branch", (ws: string) => git(ws, "symbolic-ref", "HEAD", "refs/heads/main")],
    [
      "a head that is not an ancestor",
      (ws: string) => {
        writeFileSync(path.join(ws, "mine.txt"), "m\n");
        git(ws, "add", "mine.txt");
        git(ws, "commit", "-q", "-m", "elsewhere");
        git(ws, "update-ref", "refs/remotes/origin/main", "HEAD"); // published: no local commit
      },
    ],
  ])("keeps a leftover with %s: conflict, nothing replaced", async (_n, mutate) => {
    const w = await world();
    await ckpt(w);
    const ws = await leftover(w, "base");
    mutate(ws);
    const before = snapshot(ws, false);
    expect(await restore(w)).toMatchObject({ ok: false, reason: "env_checkpoint_conflict" });
    expect(snapshot(ws, false)).toEqual(before);
    expect(readdirSync(path.dirname(ws)).filter((n) => n.startsWith("."))).toEqual([]);
  });

  it("keeps the old workspace when the restore itself fails", async () => {
    const w = await world();
    await ckpt(w);
    const ws = await leftover(w, "base");
    const before = snapshot(ws, false);
    const failing: GitRunner = (args, cwd, ceiling) =>
      args[0] === "apply"
        ? Promise.reject(new Error("apply failed"))
        : defaultGit(args, cwd, ceiling);
    expect(await restore(w, { git: failing })).toMatchObject({ ok: false });
    expect(snapshot(ws, false)).toEqual(before);
    expect(readdirSync(path.dirname(ws)).filter((n) => n.startsWith("."))).toEqual([]);
  });
});

describe("leases, concurrency and limits", () => {
  it("blocks while another holder has the task's lease, and takes over an expired one", async () => {
    const w = await world();
    mkdirSync(taskStore(w), { recursive: true, mode: 0o700 });
    const lease = path.join(taskStore(w), ".lease");
    const body = (expires_at: number) => JSON.stringify({ owner: "x", nonce: "n", expires_at });
    writeFileSync(lease, body(Date.now() + 60_000), { mode: 0o600 });
    expect(await ckpt(w)).toMatchObject({ ok: false, reason: "env_checkpoint_busy" });
    expect(await restore(w)).toMatchObject({ ok: false, reason: "env_checkpoint_busy" });
    writeFileSync(lease, body(Date.now() - 1));
    expect(await ckpt(w)).toMatchObject({ ok: true, empty: false });
    expect(existsSync(lease)).toBe(false); // released
    writeFileSync(lease, "not json"); // unreadable: fail closed, never taken over
    expect(await restore(w)).toMatchObject({ ok: false, reason: "env_checkpoint_busy" });
  });

  it("serialises concurrent checkpoints and restores: no torn state, work intact", async () => {
    const w = await world();
    const results = await Promise.all([
      ckpt(w, { attempt: 1 }),
      ckpt(w, { attempt: 2 }),
      ckpt(w, { attempt: 3 }),
    ]);
    for (const r of results) {
      expect(r.ok ? true : r.reason).toSatisfy((v) => v === true || v === "env_checkpoint_busy");
    }
    expect(results.some((r) => r.ok)).toBe(true);
    const names = readdirSync(taskStore(w));
    expect(names.filter((n) => n.startsWith(".tmp-"))).toEqual([]);
    const both = await Promise.all([restore(w), restore(w)]);
    expect(both.some((r) => r.ok && r.restored)).toBe(true);
    for (const r of both)
      expect(r.ok ? true : r.reason).toSatisfy((v) => v === true || v === "env_checkpoint_busy");
    expect(git(wsB(w), "rev-parse", "HEAD")).toBe(git(w.wsA, "rev-parse", "HEAD"));
  });

  it("lets exactly one of three racers take over an expired lease, never emptying the slot", async () => {
    const w = await world();
    const dir = taskStore(w);
    mkdirSync(dir, { recursive: true, mode: 0o700 });
    const lease = path.join(dir, ".lease");
    const stale = JSON.stringify({ owner: "x", nonce: "n", expires_at: Date.now() - 1 });
    writeFileSync(lease, stale, { mode: 0o600 });
    // All three read the expired lease, then are released one by one.
    const gates = [0, 1, 2].map(() => {
      let open = () => {};
      const opened = new Promise<void>((r) => (open = r));
      let reached = () => {};
      const arrived = new Promise<void>((r) => (reached = r));
      return { open, opened, reached, arrived };
    });
    const racers = gates.map((g, i) =>
      acquireLease(dir, `racer-${i}`, Date.now, 60_000, async () => {
        g.reached();
        await g.opened;
      }).then(
        (release) => ({ ok: true as const, release }),
        (err) => ({ ok: false as const, reason: (err as { reason?: string }).reason }),
      ),
    );
    await Promise.all(gates.map((g) => g.arrived));
    const outcomes = [];
    for (const [i, g] of gates.entries()) {
      g.open();
      outcomes.push(await racers[i]);
      expect(existsSync(lease)).toBe(true); // a late taker never moves the live lease aside
      // a newcomer in between finds the slot taken
      expect(await restore(w)).toMatchObject({ ok: false, reason: "env_checkpoint_busy" });
    }
    expect(outcomes.map((o) => o.ok)).toEqual([true, false, false]);
    expect(outcomes.slice(1).map((o) => (o.ok ? null : o.reason))).toEqual([
      "env_checkpoint_busy",
      "env_checkpoint_busy",
    ]);
    expect(JSON.parse(readFileSync(lease, "utf8")).owner).toBe("racer-0");
    if (outcomes[0].ok) await outcomes[0].release();
    expect(existsSync(lease)).toBe(false);
    expect(readdirSync(dir).filter((n) => n.startsWith(".lease"))).toEqual([]);
  });

  it("takes over an expired lease whose earlier taker died mid-takeover", async () => {
    const w = await world();
    const dir = taskStore(w);
    mkdirSync(dir, { recursive: true, mode: 0o700 });
    const stale = JSON.stringify({ owner: "x", nonce: "n", expires_at: Date.now() - 2 });
    writeFileSync(path.join(dir, ".lease"), stale, { mode: 0o600 });
    // The dead taker's token: created, never removed, now expired itself.
    const token = `.lease-takeover-${createHash("sha256").update(stale).digest("hex").slice(0, 16)}`;
    const dead = JSON.stringify({ owner: "dead", nonce: "d", expires_at: Date.now() - 1 });
    writeFileSync(path.join(dir, token), dead, { mode: 0o600 });
    const live = JSON.stringify({ owner: "y", nonce: "l", expires_at: Date.now() + 60_000 });
    // A token whose taker is still live keeps others out.
    writeFileSync(path.join(dir, token), live, { mode: 0o600 });
    await expect(acquireLease(dir, "z", Date.now, 60_000)).rejects.toMatchObject({
      reason: "env_checkpoint_busy",
    });
    writeFileSync(path.join(dir, token), dead, { mode: 0o600 });
    const release = await acquireLease(dir, "z", Date.now, 60_000);
    expect(JSON.parse(readFileSync(path.join(dir, ".lease"), "utf8")).owner).toBe("z");
    await release();
    expect(readdirSync(dir).filter((n) => n.startsWith(".lease"))).toEqual([]);
  });

  it("reports a git step past its time limit as a limit, leaving no partial checkpoint", async () => {
    const w = await world();
    const timedOut: GitRunner = async (args, cwd, ceiling) => {
      if (args[0] === "bundle")
        throw Object.assign(new Error("Command failed: git bundle"), {
          killed: true,
          signal: "SIGTERM",
          code: null,
        });
      return defaultGit(args, cwd, ceiling);
    };
    expect(await ckpt(w, { git: timedOut })).toMatchObject({
      ok: false,
      reason: "env_checkpoint_limit",
    });
    expect(readdirSync(taskStore(w))).toEqual([]);
  });

  it("gives the patch steps the spec's 30 s git limit", async () => {
    expect(GIT_STEP_TIMEOUT_MS).toBe(30_000);
    const w = await world();
    expect(await ckpt(w)).toMatchObject({ ok: true, empty: false });
    expect(patchSteps.seen).toEqual([
      { timeout: GIT_STEP_TIMEOUT_MS },
      { timeout: GIT_STEP_TIMEOUT_MS },
    ]);
  });

  it("reports a patch step past its time limit as a limit, leaving no partial checkpoint", async () => {
    const w = await world();
    patchSteps.kill = true;
    expect(await ckpt(w)).toMatchObject({ ok: false, reason: "env_checkpoint_limit" });
    expect(patchSteps.seen.length).toBeGreaterThan(0);
    expect(readdirSync(taskStore(w))).toEqual([]);
  });

  it("reports a restore-time patch comparison past its time limit as a limit", async () => {
    const w = await world();
    expect(await ckpt(w)).toMatchObject({ ok: true, empty: false });
    patchSteps.kill = true;
    expect(await restore(w)).toMatchObject({ ok: false, reason: "env_checkpoint_limit" });
    expect(existsSync(wsB(w))).toBe(false);
  });

  it("keeps the newest three checkpoints of a task and only that task's", async () => {
    const w = await world();
    const otherId = randomUUID();
    mkdirSync(path.join(w.store, otherId), { recursive: true, mode: 0o700 });
    writeFileSync(path.join(w.store, otherId, "sentinel"), "x");
    let t = Date.parse("2026-10-29T00:00:00Z");
    for (let i = 1; i <= 5; i++) {
      writeFileSync(path.join(w.wsA, "untracked-grow.txt"), `v${i}\n`);
      expect(await ckpt(w, { attempt: i, now: () => (t += 1000) })).toMatchObject({
        ok: true,
        empty: false,
      });
    }
    expect(readdirSync(taskStore(w)).filter((n) => /^\d{14}-/.test(n))).toHaveLength(3);
    expect(existsSync(path.join(w.store, otherId, "sentinel"))).toBe(true);
  });

  it("refuses work over the size limit and leaves no partial checkpoint", async () => {
    const w = await world();
    const r = await ckpt(w, { maxBytes: 100 });
    expect(r).toMatchObject({ ok: false, reason: "env_checkpoint_limit" });
    expect(readdirSync(taskStore(w)).filter((n) => n !== ".lease")).toEqual([]);
  });

  it("refuses to checkpoint a workspace on another branch, with another origin, or a symlink", async () => {
    const w = await world();
    git(w.wsA, "remote", "set-url", "origin", "https://git.example.test/org/other.git");
    expect(await ckpt(w)).toMatchObject({ ok: false, reason: "env_checkpoint_invalid" });
    git(w.wsA, "remote", "set-url", "origin", REPO);
    git(w.wsA, "symbolic-ref", "HEAD", "refs/heads/elsewhere");
    expect(await ckpt(w)).toMatchObject({ ok: false, reason: "env_checkpoint_invalid" });
    git(w.wsA, "symbolic-ref", "HEAD", `refs/heads/argus/task-${w.taskId.slice(0, 8)}`);
    writeFileSync(path.join(w.wsA, "evil"), "x");
    rmSync(path.join(w.wsA, "evil"));
    symlinkSync("/etc/passwd", path.join(w.wsA, "abs-link"));
    expect(await ckpt(w)).toMatchObject({ ok: false, reason: "env_checkpoint_invalid" });
    expect(
      existsSync(taskStore(w)) ? readdirSync(taskStore(w)).filter((n) => /^\d{14}-/.test(n)) : [],
    ).toEqual([]);
  });
});

describe("confidentiality", () => {
  it("keeps secrets out of the store, lists their names only, and uses private modes", async () => {
    const w = await world();
    writeFileSync(path.join(w.wsA, "tracked.txt"), "one\ntwo\nunstaged\n");
    const c = await ckpt(w);
    expect(c).toMatchObject({ ok: true, empty: false });
    const dir = checkpointDir(w);
    for (const name of readdirSync(dir)) {
      expect(readFileSync(path.join(dir, name)).includes("super-secret-value")).toBe(false);
      expect(statSync(path.join(dir, name)).mode & 0o077).toBe(0);
    }
    expect(statSync(dir).mode & 0o077).toBe(0);
    expect(statSync(taskStore(w)).mode & 0o077).toBe(0);
    const m = JSON.parse(readFileSync(path.join(dir, "manifest.json"), "utf8"));
    expect(m.skipped_sensitive).toEqual([".env"]);
    expect(JSON.stringify(m)).not.toContain("super-secret-value");
    await restore(w);
    expect(existsSync(path.join(wsB(w), ".env"))).toBe(false);
    // the store holds no credential and sits outside every instance directory
    expect(path.relative(w.groupA, w.store).startsWith("..")).toBe(true);
    expect(w.store.includes(TASK_WORKSPACES_DIR)).toBe(false);
  });

  it("excludes every name the spec lists, staged, unstaged or untracked, at any depth", async () => {
    const w = await world();
    const names = [
      ".env.local",
      "cert.pem",
      "server.key",
      "id_ed25519",
      ".netrc",
      ".git-credentials",
      "auth.json",
      "credentials.yml",
      ".credentials.json",
      ".ssh/config",
      ".aws/config",
      ".gnupg/pubring.kbx",
      ".config/gh/hosts.yml",
      ".docker/config.json",
      "secrets/token.txt",
      "sub/dir/.env",
      "sub/secrets/b.txt",
      "sub/id_rsa",
    ];
    const at = (rel: string, text: string) => {
      mkdirSync(path.dirname(path.join(w.wsA, rel)), { recursive: true });
      writeFileSync(path.join(w.wsA, rel), text);
    };
    // A third tracked and changed, a third staged new, a third untracked.
    const tracked = names.filter((_, i) => i % 3 === 0);
    for (const rel of tracked) at(rel, "placeholder\n");
    git(w.wsA, "add", "-f", ...tracked);
    git(w.wsA, "commit", "-q", "-m", "placeholders");
    names.forEach((rel, i) => at(rel, `canary-${i}\n`));
    git(w.wsA, "add", "-f", ...names.filter((_, i) => i % 3 === 1));
    const c = await ckpt(w);
    expect(c).toMatchObject({ ok: true, empty: false });
    const dir = checkpointDir(w);
    for (const name of readdirSync(dir).filter((n) => n !== "work.bundle"))
      expect(readFileSync(path.join(dir, name), "utf8"), name).not.toContain("canary-");
    const m = JSON.parse(readFileSync(path.join(dir, "manifest.json"), "utf8"));
    expect(m.skipped_sensitive).toEqual(expect.arrayContaining(names));
    // Committed names travel in the bundle (spec 3.8) and are reported by name.
    expect(m.sensitive_in_commits).toEqual([...tracked].sort());
  });
});

describe("git config written by the worker never runs on the host", () => {
  const marker = (w: World) => path.join(w.store, "..", "host-ran-it");
  const tracked = (w: World) => git(w.wsA, "rev-parse", "HEAD");

  it("refuses a clean filter, a signature program, a worktree or a redirect", async () => {
    const w = await world();
    writeFileSync(path.join(w.wsA, ".gitattributes"), "* filter=x\n");
    const hostile: Array<[string, string]> = [
      ["filter.x.clean", `sh -c 'touch ${marker(w)}; cat'`],
      ["filter.x.process", `sh -c 'touch ${marker(w)}'`],
      ["gpg.program", `sh -c 'touch ${marker(w)}'`],
      ["core.hooksPath", "/tmp/untrusted-hooks"],
      ["log.showSignature", "true"],
      ["core.worktree", "/etc"],
      ["core.pager", `sh -c 'touch ${marker(w)}'`],
      ["include.path", "/etc/gitconfig"],
      ["extensions.worktreeConfig", "true"],
      ["remote.origin.promisor", "true"],
    ];
    for (const [key, value] of hostile) {
      git(w.wsA, "config", key, value);
      const r = await ckpt(w);
      expect(r, key).toMatchObject({ ok: false, reason: "env_checkpoint_invalid" });
      expect(r.ok ? "" : r.error, key).toContain(key.toLowerCase().replace(/\.[^.]*$/, ""));
      git(w.wsA, "config", "--unset-all", key);
    }
    git(w.wsA, "config", "core.hooksPath", WORKER_GIT_HOOKS_PATH);
    expect(existsSync(marker(w))).toBe(false);
    for (const redirect of ["commondir", "objects/info/alternates"]) {
      writeFileSync(path.join(w.wsA, ".git", redirect), "/elsewhere\n");
      expect(await ckpt(w), redirect).toMatchObject({
        ok: false,
        reason: "env_checkpoint_invalid",
      });
      rmSync(path.join(w.wsA, ".git", redirect));
    }
    expect(existsSync(taskStore(w)) ? readdirSync(taskStore(w)) : []).toEqual([]);
    // ordinary settings a worker makes are accepted
    git(w.wsA, "config", "user.email", "worker@example.invalid");
    git(w.wsA, "config", "pull.rebase", "true");
    git(w.wsA, "config", "branch.main.remote", "origin");
    expect(await ckpt(w)).toMatchObject({ ok: true, empty: false });
    expect(tracked(w)).toMatch(/^[0-9a-f]{40}$/);
  });

  it("refuses to inspect a destination whose config would run a program", async () => {
    const w = await world();
    expect(await ckpt(w)).toMatchObject({ ok: true, empty: false });
    const p = await prepareTaskWorkspace({
      groupDir: w.groupB,
      taskId: w.taskId,
      repositoryUrl: REPO,
    });
    if (!p.ok) throw new Error(p.error);
    // A tracked file with a change: inspecting it runs the clean filter.
    writeFileSync(path.join(p.path, ".gitattributes"), "* filter=x\n");
    writeFileSync(path.join(p.path, "a.txt"), "one\n");
    git(p.path, "add", ".");
    git(p.path, "commit", "-q", "-m", "local");
    writeFileSync(path.join(p.path, "a.txt"), "two\n");
    git(p.path, "config", "filter.x.clean", `sh -c 'touch ${marker(w)}; cat'`);
    const before = snapshot(p.path, false);
    const r = await restore(w);
    expect(existsSync(marker(w))).toBe(false);
    expect(r).toMatchObject({ ok: false, reason: "env_checkpoint_invalid" });
    expect(snapshot(p.path, false)).toEqual(before);
  });
});

const REMOTE = (w: World) => path.join(w.store, "..", "remote.git");
const BRANCH = (w: World) => `argus/task-${w.taskId.slice(0, 8)}`;

/** Commit whatever the workspace holds and push it to a bare remote standing in for origin. */
function push(w: World): string {
  git(w.wsA, "add", "-A");
  git(w.wsA, "commit", "-q", "--allow-empty", "-m", "publish");
  if (!existsSync(REMOTE(w))) git(path.dirname(REMOTE(w)), "init", "-q", "--bare", REMOTE(w));
  git(w.wsA, "push", "-q", "-f", REMOTE(w), `HEAD:refs/heads/${BRANCH(w)}`);
  git(w.wsA, "update-ref", `refs/remotes/origin/${BRANCH(w)}`, "HEAD"); // what a push records
  return git(REMOTE(w), "rev-parse", `refs/heads/${BRANCH(w)}`); // what the forge reports
}

/** Attempt 2 publishes all of the world's work (the secret is never committed). */
function publish(w: World): string {
  rmSync(path.join(w.wsA, ".env"));
  return push(w);
}

const proof = (w: World, sha: string, over: Partial<PublicationProof> = {}): PublicationProof => ({
  repositoryUrl: REPO,
  taskId: w.taskId,
  branch: BRANCH(w),
  nodeId: NODE,
  sha,
  ...over,
});
const supersede = (
  w: World,
  published: PublicationProof | null,
  over: Partial<Parameters<typeof supersedeCheckpoints>[0]> = {},
) =>
  supersedeCheckpoints({
    groupDir: w.groupA,
    storeRoot: w.store,
    taskId: w.taskId,
    attempt: 2,
    repositoryUrl: REPO,
    published,
    nodeId: NODE,
    ...over,
  });
const ids = (w: World) =>
  readdirSync(taskStore(w))
    .filter((n) => /^\d{14}-/.test(n))
    .sort();
const savedId = (c: Awaited<ReturnType<typeof ckpt>>) => {
  if (!c.ok || c.empty) throw new Error("expected a checkpoint");
  return c.id;
};

/** A world whose earlier work is all published, then `change` made and checkpointed. */
async function single(change: (ws: string) => void): Promise<World> {
  const w = await world();
  publish(w);
  change(w.wsA);
  savedId(await ckpt(w));
  return w;
}

describe("supersession of checkpoints by published work", () => {
  it("a checkpoint whose work was published no longer blocks a later attempt", async () => {
    const w = await world();
    const id = savedId(await ckpt(w, { attempt: 1 }));
    const sha = publish(w);
    expect(await ckpt(w, { attempt: 2 })).toEqual({ ok: true, empty: true });
    expect(ids(w)).toEqual([id]); // a clean save supersedes nothing by itself
    const before = snapshot(w.wsA, false);
    expect(await supersede(w, proof(w, sha))).toEqual({ ok: true, superseded: [id], retained: [] });
    expect(snapshot(w.wsA, false)).toEqual(before); // the workspace is never touched
    expect(readdirSync(taskStore(w))).toEqual([]); // no tombstone, no lease left behind
    const r = await restore(w, { groupDir: w.groupA, attempt: 3 });
    expect(r).toEqual({ ok: true, restored: false, reason: "none" });
    expect(await restore(w, { attempt: 3 })).toEqual({ ok: true, restored: false, reason: "none" });
    // Replay finds nothing left to do.
    expect(await supersede(w, proof(w, sha))).toEqual({ ok: true, superseded: [], retained: [] });
  });

  it("supersedes nothing without a proof: a clean tree alone is none", async () => {
    const w = await world();
    savedId(await ckpt(w));
    publish(w);
    expect(await ckpt(w, { attempt: 2 })).toEqual({ ok: true, empty: true });
    for (const none of [null, undefined])
      expect(await supersede(w, none as null)).toMatchObject({
        ok: false,
        reason: "env_checkpoint_unavailable",
      });
    expect(ids(w)).toHaveLength(1);
    expect(await restore(w, { groupDir: w.groupA, attempt: 3 })).toMatchObject({
      ok: false,
      reason: "env_checkpoint_conflict",
    });
  });

  it("refuses a proof for another task, repository, branch or node, or a malformed sha", async () => {
    const w = await world();
    savedId(await ckpt(w));
    const sha = publish(w);
    const other = randomUUID();
    const otherRepo = "https://git.example.test/org/other.git";
    for (const bad of [
      { taskId: other },
      { repositoryUrl: otherRepo },
      { branch: `argus/task-${other.slice(0, 8)}` },
      { nodeId: "node-b" },
      { sha: sha.slice(0, 12) },
      { sha: sha.toUpperCase() },
    ])
      expect(await supersede(w, proof(w, sha, bad))).toMatchObject({
        ok: false,
        reason: "env_checkpoint_invalid",
      });
    // Matching options for another repository: the workspace identity check refuses them.
    expect(
      await supersede(w, proof(w, sha, { repositoryUrl: otherRepo }), {
        repositoryUrl: otherRepo,
      }),
    ).toMatchObject({ ok: false, reason: "env_checkpoint_invalid" });
    expect(ids(w)).toHaveLength(1);
  });

  it("removes nothing unless the workspace is clean at the proof's commit", async () => {
    const w = await world();
    savedId(await ckpt(w));
    const sha = publish(w);
    const conflict = { ok: false, reason: "env_checkpoint_conflict" };
    const base = git(w.wsA, "rev-parse", "refs/remotes/origin/main");
    expect(await supersede(w, proof(w, base))).toMatchObject(conflict);
    writeFileSync(path.join(w.wsA, "later.txt"), "later\n"); // untracked
    expect(await supersede(w, proof(w, sha))).toMatchObject(conflict);
    rmSync(path.join(w.wsA, "later.txt"));
    writeFileSync(path.join(w.wsA, "tracked.txt"), "dirty\n"); // unstaged
    expect(await supersede(w, proof(w, sha))).toMatchObject(conflict);
    git(w.wsA, "add", "tracked.txt"); // staged
    expect(await supersede(w, proof(w, sha))).toMatchObject(conflict);
    git(w.wsA, "commit", "-q", "-m", "local"); // committed, not pushed
    expect(await supersede(w, proof(w, sha))).toMatchObject(conflict);
    expect(ids(w)).toHaveLength(1);
  });

  it("retains a checkpoint whose commits the proof does not contain", async () => {
    const w = await world();
    const id = savedId(await ckpt(w));
    git(w.wsA, "reset", "-q", "--hard", "refs/remotes/origin/main");
    git(w.wsA, "clean", "-q", "-fdx");
    writeFileSync(path.join(w.wsA, "other.txt"), "a different line of work\n");
    const s = await supersede(w, proof(w, push(w)));
    expect(s).toEqual({
      ok: true,
      superseded: [],
      retained: [{ id, reason: expect.stringMatching(/is not in the published commit/) }],
    });
  });

  it.each([
    [
      "staged",
      (ws: string) => {
        writeFileSync(path.join(ws, "new.txt"), "staged\n");
        git(ws, "add", "new.txt");
      },
      (ws: string) => writeFileSync(path.join(ws, "new.txt"), "published instead\n"),
    ],
    [
      "unstaged",
      (ws: string) => writeFileSync(path.join(ws, "tracked.txt"), "unstaged\n"),
      (ws: string) => writeFileSync(path.join(ws, "tracked.txt"), "published instead\n"),
    ],
    [
      "staged then edited again (only the edit published)",
      (ws: string) => {
        writeFileSync(path.join(ws, "tracked.txt"), "staged\n");
        git(ws, "add", "tracked.txt");
        writeFileSync(path.join(ws, "tracked.txt"), "worktree\n");
      },
      (ws: string) => writeFileSync(path.join(ws, "tracked.txt"), "worktree\n"),
    ],
    [
      "untracked",
      (ws: string) => writeFileSync(path.join(ws, "notes.txt"), "never published\n"),
      (ws: string) => rmSync(path.join(ws, "notes.txt")),
    ],
    [
      "binary",
      (ws: string) => {
        writeFileSync(path.join(ws, "blob.bin"), Buffer.from([0, 9, 9, 255]));
        git(ws, "add", "blob.bin");
      },
      (ws: string) => writeFileSync(path.join(ws, "blob.bin"), Buffer.from([0, 9, 8, 255])),
    ],
    [
      "executable bit",
      (ws: string) => chmodSync(path.join(ws, "run.sh"), 0o644),
      (ws: string) => chmodSync(path.join(ws, "run.sh"), 0o755),
    ],
    [
      "symlink target",
      (ws: string) => {
        rmSync(path.join(ws, "link.ts"));
        symlinkSync("run.sh", path.join(ws, "link.ts"));
      },
      (ws: string) => {
        rmSync(path.join(ws, "link.ts"));
        symlinkSync("base.txt", path.join(ws, "link.ts"));
      },
    ],
  ])("retains %s work the published commit does not hold", async (_name, change, instead) => {
    const w = await single(change);
    const [id] = ids(w);
    instead(w.wsA);
    expect(await supersede(w, proof(w, push(w)))).toEqual({
      ok: true,
      superseded: [],
      retained: [{ id, reason: expect.stringMatching(/differs from the published commit/) }],
    });
    expect(ids(w)).toEqual([id]);
  });

  it("supersedes staged, unstaged and untracked work, deletions and modes included", async () => {
    const w = await single((ws) => {
      git(ws, "rm", "-q", "tracked.txt"); // staged deletion
      rmSync(path.join(ws, "base.txt")); // unstaged deletion
      writeFileSync(path.join(ws, "blob.bin"), Buffer.from([7, 0, 7, 255]));
      git(ws, "add", "blob.bin"); // staged binary
      writeFileSync(path.join(ws, "staged-new.txt"), "edited later\n"); // unstaged
      writeFileSync(path.join(ws, "fresh.bin"), Buffer.from([0, 0, 1])); // untracked binary
      symlinkSync("fresh.bin", path.join(ws, "fresh.link")); // untracked symlink
      chmodSync(path.join(ws, "run.sh"), 0o644); // mode only
    });
    const [id] = ids(w);
    expect(await supersede(w, proof(w, push(w)))).toEqual({
      ok: true,
      superseded: [id],
      retained: [],
    });
    expect(ids(w)).toEqual([]);
  });

  it("retains a checkpoint holding a stash", async () => {
    const w = await single((ws) => {
      writeFileSync(path.join(ws, "tracked.txt"), "stashed\n");
      git(ws, "stash", "-q");
    });
    const [id] = ids(w);
    git(w.wsA, "stash", "drop", "-q");
    expect(await supersede(w, proof(w, push(w)))).toEqual({
      ok: true,
      superseded: [],
      retained: [{ id, reason: expect.stringMatching(/refs\/stash/) }],
    });
  });

  it("judges each checkpoint on its own: foreign, invalid and newer uncovered ones stay", async () => {
    const w = await world();
    const t0 = Date.now();
    const covered = savedId(await ckpt(w, { now: () => t0 }));
    const foreign = savedId(await ckpt(w, { nodeId: "node-b", now: () => t0 + 1000 }));
    const sha = publish(w);
    // A concurrent writer's newer checkpoint holds work published nowhere.
    writeFileSync(path.join(w.wsA, "newer.txt"), "newer\n");
    const newer = savedId(await ckpt(w, { attempt: 3, now: () => t0 + 2000 }));
    rmSync(path.join(w.wsA, "newer.txt"));
    expect(await supersede(w, proof(w, sha))).toEqual({
      ok: true,
      superseded: [covered],
      retained: [
        { id: foreign, reason: expect.stringMatching(/^env_checkpoint_unavailable: /) },
        { id: newer, reason: expect.stringMatching(/newer\.txt/) },
      ],
    });
    // A tampered manifest is unverifiable, so it stays too.
    const m = path.join(taskStore(w), newer, "manifest.json");
    writeFileSync(m, readFileSync(m, "utf8").replace(REPO, "https://git.example.test/x.git"));
    expect(await supersede(w, proof(w, sha))).toEqual({
      ok: true,
      superseded: [],
      retained: [
        { id: foreign, reason: expect.stringMatching(/^env_checkpoint_unavailable: /) },
        { id: newer, reason: expect.stringMatching(/^env_checkpoint_invalid: /) },
      ],
    });
  });

  it("blocks while another holder has the lease, and takes over an expired one", async () => {
    const w = await world();
    const id = savedId(await ckpt(w));
    const sha = publish(w);
    const lease = path.join(taskStore(w), ".lease");
    const body = (expires_at: number) => JSON.stringify({ owner: "x", nonce: "n", expires_at });
    writeFileSync(lease, body(Date.now() + 60_000), { mode: 0o600 });
    expect(await supersede(w, proof(w, sha))).toMatchObject({
      ok: false,
      reason: "env_checkpoint_busy",
    });
    expect(ids(w)).toEqual([id]);
    writeFileSync(lease, body(Date.now() - 1));
    expect(await supersede(w, proof(w, sha))).toEqual({ ok: true, superseded: [id], retained: [] });
    expect(readdirSync(taskStore(w))).toEqual([]);
  });

  it("finishes a removal interrupted after its rename", async () => {
    const w = await world();
    const id = savedId(await ckpt(w));
    const sha = publish(w);
    renameSync(path.join(taskStore(w), id), path.join(taskStore(w), `.superseded-${id}`));
    expect(await restore(w, { groupDir: w.groupA, attempt: 3 })).toMatchObject({
      reason: "none",
    });
    expect(await supersede(w, proof(w, sha))).toEqual({ ok: true, superseded: [], retained: [] });
    expect(readdirSync(taskStore(w))).toEqual([]);
  });
});

describe("checkpoint references", () => {
  it("round-trips and rejects anything else", () => {
    const id = "20261029125500-0123456789ab";
    const sha = "c".repeat(64);
    expect(parseCheckpointRef(checkpointRef(id, sha))).toEqual({ id, sha256: sha });
    for (const bad of [
      "",
      null,
      undefined,
      "/workspace/x",
      `checkpoint:../x:${sha}`,
      `checkpoint:${id}:zz`,
    ])
      expect(parseCheckpointRef(bad)).toBeNull();
    // The preservation family is distinct: neither parser accepts the other's references.
    expect(parsePreservationRef(preservationRef(id, sha))).toEqual({ id, sha256: sha });
    expect(parseCheckpointRef(preservationRef(id, sha))).toBeNull();
    expect(parsePreservationRef(checkpointRef(id, sha))).toBeNull();
  });
});

describe("operator resolution of a stale saved checkpoint", () => {
  const saveOne = async (w: World) => {
    const c = await ckpt(w);
    if (!c.ok || c.empty) throw new Error("expected a checkpoint");
    return { id: c.id, sha256: c.manifestSha256 };
  };
  const resolve = (
    w: World,
    checkpoint: { id: string; sha256: string },
    published: PublicationProof | null,
    over: Partial<Parameters<typeof resolveStaleCheckpoint>[0]> = {},
  ) =>
    resolveStaleCheckpoint({
      groupDir: w.groupA,
      storeRoot: w.store,
      taskId: w.taskId,
      attempt: 3,
      repositoryUrl: REPO,
      checkpoint,
      published,
      actor: "admin",
      reason: "work merged",
      nodeId: NODE,
      ...over,
    });
  const resolutionFile = (w: World, id: string) => path.join(taskStore(w), id, "resolution.json");

  it("computes the digest the API recomputes (pinned in test_task_finalization.py)", () => {
    const { digest } = resolutionEvidence({
      format: 1,
      task_id: "t",
      repository_url: "https://h/o/r",
      node_id: "n",
      checkpoint_id: "20261129010203-0123456789ab",
      manifest_sha256: "a".repeat(64),
      published_sha: "b".repeat(40),
      branch: "x",
      actor: "ignored",
      reason: "ignored",
      resolved_at: "2026-11-29T00:00:00.000Z",
    });
    expect(digest).toBe("bb1228e42c913d6bbd34411ceea500b825d0556604a8d5cf414ab980338e779a");
  });

  it("records a resolution once the published commit covers the bytes, and keeps them", async () => {
    const w = await world();
    const ref = await saveOne(w);
    const sha = publish(w);
    const before = snapshot(w.wsA, false);
    const r = await resolve(w, ref, proof(w, sha));
    expect(r).toMatchObject({
      ok: true,
      already: false,
      resolution: {
        checkpoint_id: ref.id,
        manifest_sha256: ref.sha256,
        published_sha: sha,
        actor: "admin",
        reason: "work merged",
        node_id: NODE,
      },
    });
    expect(JSON.parse(readFileSync(resolutionFile(w, ref.id), "utf8")).published_sha).toBe(sha);
    // The operator posts this record and digest to the attest route; the API recomputes it.
    if (!r.ok) throw new Error("unreachable");
    expect(r.evidence).toEqual(resolutionEvidence(r.resolution));
    expect(r.evidence.record).toEqual({
      checkpoint_id: ref.id,
      manifest_sha256: ref.sha256,
      node_id: NODE,
      published_sha: sha,
      repository_url: r.resolution.repository_url,
      task_id: w.taskId,
    });
    expect(r.evidence.digest).toBe(
      createHash("sha256").update(JSON.stringify(r.evidence.record)).digest("hex"),
    );
    expect(existsSync(path.join(taskStore(w), ref.id, "manifest.json"))).toBe(true); // bytes kept
    expect(snapshot(w.wsA, false)).toEqual(before);
    // Idempotent, and a resolved checkpoint is never restored again.
    expect(await resolve(w, ref, proof(w, sha))).toMatchObject({ ok: true, already: true });
    expect(await restore(w, { attempt: 4 })).toEqual({ ok: true, restored: false, reason: "none" });
  });

  it("fails closed and records nothing for every missing or unverifiable piece of evidence", async () => {
    const w = await world();
    const ref = await saveOne(w);
    const sha = publish(w);
    const refused = async (
      label: string,
      reason: string,
      run: () => ReturnType<typeof resolve>,
    ) => {
      expect(await run(), label).toMatchObject({ ok: false, reason });
      expect(existsSync(resolutionFile(w, ref.id)), label).toBe(false);
    };
    // A reason or flag alone is never evidence.
    await refused("no proof", "env_checkpoint_unavailable", () => resolve(w, ref, null));
    await refused("flag alone", "env_checkpoint_unavailable", () =>
      resolve(
        w,
        ref,
        undefined as unknown as null,
        { override: true, reason: "trust me" } as never,
      ),
    );
    await refused("blank reason", "env_checkpoint_invalid", () =>
      resolve(w, ref, proof(w, sha), { reason: "  " }),
    );
    // Unpublished work: the proof's commit predates the checkpoint's work.
    const base = git(w.wsA, "rev-parse", "refs/remotes/origin/main");
    await refused("unpublished", "env_checkpoint_conflict", () => resolve(w, ref, proof(w, base)));
    // A commit the workspace has never seen cannot be compared.
    await refused("unknown commit", "env_checkpoint_unavailable", () =>
      resolve(w, ref, proof(w, "a".repeat(40))),
    );
    // Foreign task, repository or node on the proof; wrong pin.
    await refused("proof for another task", "env_checkpoint_invalid", () =>
      resolve(w, ref, proof(w, sha, { taskId: randomUUID() })),
    );
    await refused("foreign node (proof)", "env_checkpoint_invalid", () =>
      resolve(w, ref, proof(w, sha, { nodeId: "node-b" })),
    );
    await refused("foreign node (store)", "env_checkpoint_unavailable", () =>
      resolve(w, ref, proof(w, sha, { nodeId: "node-b" }), { nodeId: "node-b" }),
    );
    const other = "https://git.example.test/org/other.git";
    await refused("foreign repository", "env_checkpoint_invalid", () =>
      resolve(w, ref, proof(w, sha, { repositoryUrl: other }), { repositoryUrl: other }),
    );
    await refused("wrong manifest pin", "env_checkpoint_invalid", () =>
      resolve(w, { id: ref.id, sha256: "0".repeat(64) }, proof(w, sha)),
    );
    // Unverifiable bytes: a stored file no longer matches its hash.
    const bundle = path.join(taskStore(w), ref.id, "work.bundle");
    const good = readFileSync(bundle);
    writeFileSync(bundle, Buffer.concat([good, Buffer.from("x")]));
    await refused("tampered bytes", "env_checkpoint_invalid", () => resolve(w, ref, proof(w, sha)));
    writeFileSync(bundle, good);
    // Corrupt, then missing manifest.
    const manifest = path.join(taskStore(w), ref.id, "manifest.json");
    const text = readFileSync(manifest);
    writeFileSync(manifest, "{ not json");
    await refused("corrupt manifest", "env_checkpoint_invalid", () =>
      resolve(
        w,
        { id: ref.id, sha256: createHash("sha256").update("{ not json").digest("hex") },
        proof(w, sha),
      ),
    );
    rmSync(manifest);
    await refused("missing manifest", "env_checkpoint_unavailable", () =>
      resolve(w, ref, proof(w, sha)),
    );
    writeFileSync(manifest, text);
    // Control: the intact checkpoint still resolves.
    expect(await resolve(w, ref, proof(w, sha))).toMatchObject({ ok: true });
  });

  it("a checkpoint with no store on this node cannot be resolved", async () => {
    const w = await world();
    const ref = await saveOne(w);
    const sha = publish(w);
    expect(
      await resolve(w, ref, proof(w, sha), { storeRoot: tmp("argus-ckpt-empty-") }),
    ).toMatchObject({
      ok: false,
      reason: "env_checkpoint_unavailable",
    });
  });
});

describe("a checkpoint carries and proves only its own refs", () => {
  /** Other tasks' branches in the clone: a remote-tracking and a local one, with their own commits. */
  const addForeignBranches = (w: World) => {
    const tree = git(w.wsA, "rev-parse", "refs/remotes/origin/main^{tree}");
    for (const [ref, msg] of [
      ["refs/remotes/origin/argus/task-02badd64", "another task"],
      ["refs/heads/other-local", "another local branch"],
    ] as const) {
      const c = git(w.wsA, "commit-tree", tree, "-m", msg);
      git(w.wsA, "update-ref", ref, c);
    }
  };
  /** The capture of earlier versions: every ref of the clone. */
  const bundlesAll: GitRunner = (args, cwd, ceiling) =>
    defaultGit(
      args[0] === "bundle" && args[1] === "create" ? [...args.slice(0, 3), "--all"] : args,
      cwd,
      ceiling,
    );
  const heads = (w: World) =>
    git(w.wsA, "bundle", "list-heads", path.join(checkpointDir(w), "work.bundle"))
      .split("\n")
      .map((l) => l.split(" ")[1])
      .sort();
  const resolveWith = (w: World, c: Awaited<ReturnType<typeof ckpt>>, sha: string) => {
    if (!c.ok || c.empty) throw new Error("expected a checkpoint");
    return resolveStaleCheckpoint({
      groupDir: w.groupA,
      storeRoot: w.store,
      taskId: w.taskId,
      attempt: 3,
      repositoryUrl: REPO,
      checkpoint: { id: c.id, sha256: c.manifestSha256 },
      published: proof(w, sha),
      actor: "admin",
      reason: "work merged",
      nodeId: NODE,
    });
  };

  it("bundles the task branch (and a stash), never other branches of the clone", async () => {
    const w = await world();
    addForeignBranches(w);
    savedId(await ckpt(w));
    expect(heads(w)).toEqual([`refs/heads/${BRANCH(w)}`]);
    git(w.wsA, "stash", "push", "-q", "-m", "wip");
    savedId(await ckpt(w, { now: () => Date.now() + 60_000 })); // ids sort by second
    expect(heads(w)).toEqual([`refs/heads/${BRANCH(w)}`, "refs/stash"]);
    // The bundle still restores everything.
    expect(await restore(w)).toMatchObject({ ok: true, restored: true });
  });

  it("resolves a legacy checkpoint with foreign refs once its own work is published", async () => {
    const w = await world();
    addForeignBranches(w);
    const c = await ckpt(w, { git: bundlesAll });
    expect(heads(w).length).toBeGreaterThan(2);
    const sha = publish(w);
    expect(await resolveWith(w, c, sha)).toMatchObject({ ok: true, already: false });
  });

  it("still fails closed when the checkpoint's own branch or paths are not published", async () => {
    const w = await world();
    addForeignBranches(w);
    const c = await ckpt(w, { git: bundlesAll });
    const base = git(w.wsA, "rev-parse", "refs/remotes/origin/main");
    expect(await resolveWith(w, c, base)).toMatchObject({
      ok: false,
      reason: "env_checkpoint_conflict",
      error: expect.stringContaining(`refs/heads/${BRANCH(w)} is not in the published commit`),
    });
    // Commits published, but a staged path differs from what was published.
    publish(w);
    writeFileSync(path.join(w.wsA, "staged-new.txt"), "changed after the checkpoint\n");
    git(w.wsA, "commit", "-q", "-am", "diverge");
    expect(await resolveWith(w, c, git(w.wsA, "rev-parse", "HEAD"))).toMatchObject({
      ok: false,
      reason: "env_checkpoint_conflict",
      error: expect.stringContaining("staged-new.txt differs from the published commit"),
    });
  });

  it("states that the store keeps one workspace per task: older attempts take the newer proof", async () => {
    const w = await world();
    savedId(await ckpt(w, { attempt: 1 }));
    expect(await restore(w, { attempt: 2 })).toMatchObject({ ok: true, restored: true });
    // Ids are stamped to the second: a later clock keeps attempt 2 the newest.
    savedId(await ckpt(w, { attempt: 2, now: () => Date.now() + 60_000 }));
    const again = await restore(w, { attempt: 1 });
    // The proof names the newest attempt that wrote the workspace; an older attempt's row is
    // never matched to it by order alone, only by byte-equal work (equivalentAttempts).
    expect(again).toMatchObject({
      ok: true,
      restored: false,
      reason: "already_present",
      proof: { manifestAttempt: 2 },
    });
  });
});

describe("an older saved checkpoint superseded by a newer one at the published head", () => {
  const later = (s: number) => () => Date.now() + s * 1000; // ids are stamped to the second
  const ref = (c: Awaited<ReturnType<typeof ckpt>>) => {
    if (!c.ok || c.empty) throw new Error("expected a checkpoint");
    return { id: c.id, sha256: c.manifestSha256 };
  };
  const supersedeOlder = (
    w: World,
    older: { id: string; sha256: string },
    newer: { id: string; sha256: string },
    published: PublicationProof | null,
    over: Partial<Parameters<typeof supersedeOlderCheckpoint>[0]> = {},
  ) =>
    supersedeOlderCheckpoint({
      groupDir: w.groupA,
      storeRoot: w.store,
      taskId: w.taskId,
      attempt: 6,
      repositoryUrl: REPO,
      older,
      newer,
      published,
      actor: "admin",
      reason: "newer checkpoint at the published head",
      nodeId: NODE,
      ...over,
    });
  const record = (w: World, id: string) => path.join(taskStore(w), id, "supersession.json");
  /** Both saved rows ran on another instance of this node; attempt 6 claims here. */
  const row = (attempt: number): PriorWorkspace => ({
    attempt,
    owner_agent_id: "agent-a",
    owner_node_id: NODE,
    owner_status: "ended",
    checkpoint_state: "saved",
  });
  const fence = async (w: World, rows: number[]) => {
    const r = await restore(w, { attempt: 6 });
    if (!r.ok || !("proof" in r)) throw new Error(`no restore proof: ${JSON.stringify(r)}`);
    return {
      proof: r.proof,
      refusal: fencePriorWorkspaces({
        attempt: 6,
        selfAgentId: "agent-b",
        prior: rows.map(row),
        restoreProof: r.proof,
        taskId: w.taskId,
        repositoryUrl: REPO,
        selfNodeId: NODE,
      }),
    };
  };

  /**
   * Task 5fed5438: attempt 1 saved an unborn branch with the whole worker baseline staged
   * plus the implementation; the work was then published on a moved main (so the staged
   * snapshot differs from the published tree), and attempt 5 saved 5 files beyond it.
   */
  async function caseA() {
    const taskId = randomUUID();
    const root = tmp("argus-ckpt-");
    const w: World = {
      taskId,
      store: path.join(root, "store"),
      groupA: path.join(root, "instance-a", "groups", "argus"),
      groupB: path.join(root, "instance-b", "groups", "argus"),
      wsA: "",
    };
    mkdirSync(w.groupA, { recursive: true });
    mkdirSync(w.groupB, { recursive: true });
    const prepared = await prepareTaskWorkspace({
      groupDir: w.groupA,
      taskId,
      repositoryUrl: REPO,
    });
    if (!prepared.ok) throw new Error(prepared.error);
    w.wsA = prepared.path;
    mkdirSync(path.join(w.wsA, "apps"), { recursive: true });
    for (let i = 0; i < 40; i++) writeFileSync(path.join(w.wsA, "apps", `m${i}.py`), `m = ${i}\n`);
    writeFileSync(path.join(w.wsA, "mcp_server.py"), "baseline\nimplementation\n");
    git(w.wsA, "add", "-A");
    const older = ref(await ckpt(w, { attempt: 1 }));
    // Published on a moved main: the same file now holds main's change too.
    writeFileSync(path.join(w.wsA, "mcp_server.py"), "baseline\nmain moved\nimplementation\n");
    const sha = push(w);
    for (let i = 0; i < 5; i++) writeFileSync(path.join(w.wsA, "apps", `m${i}.py`), `m = -${i}\n`);
    const newer = ref(await ckpt(w, { attempt: 5, now: later(60) }));
    return { w, older, newer, sha };
  }

  /**
   * Task e16d485e: the older checkpoint holds commits that never merged; what was published
   * is different work on the base, and the newer checkpoint sits on that.
   */
  async function caseB() {
    const w = await world();
    const older = ref(await ckpt(w, { attempt: 1 }));
    git(w.wsA, "reset", "-q", "--hard", "refs/remotes/origin/main");
    git(w.wsA, "clean", "-fdq");
    writeFileSync(path.join(w.wsA, "tracked.txt"), "what merged instead\n");
    const sha = push(w);
    writeFileSync(path.join(w.wsA, "base.txt"), "later work\n");
    const newer = ref(await ckpt(w, { attempt: 2, now: later(60) }));
    return { w, older, newer, sha };
  }

  it("case A (5fed5438): unblocks the fence once superseded, keeping the older bytes", async () => {
    const { w, older, newer, sha } = await caseA();
    // As measured: the older row never gets its own proof, and resolution refuses its content.
    const blocked = await fence(w, [1, 5]);
    expect(blocked.proof).toMatchObject({ manifestAttempt: 5, supersededAttempts: [] });
    expect(blocked.refusal?.reason).toBe("env_workspace_prior_unavailable");
    expect(
      await resolveStaleCheckpoint({
        groupDir: w.groupA,
        storeRoot: w.store,
        taskId: w.taskId,
        attempt: 6,
        repositoryUrl: REPO,
        checkpoint: older,
        published: proof(w, sha),
        actor: "admin",
        reason: "work merged",
        nodeId: NODE,
      }),
    ).toMatchObject({ ok: false, reason: "env_checkpoint_conflict" });

    const before = snapshot(w.wsA, false);
    const r = await supersedeOlder(w, older, newer, proof(w, sha));
    expect(r).toMatchObject({
      ok: true,
      already: false,
      supersession: {
        checkpoint_id: older.id,
        manifest_sha256: older.sha256,
        attempt: 1,
        superseded_by: {
          checkpoint_id: newer.id,
          manifest_sha256: newer.sha256,
          attempt: 5,
          head: sha,
        },
        published_sha: sha,
        content: expect.stringContaining("mcp_server.py differs from the published commit"),
        actor: "admin",
      },
    });
    expect(JSON.parse(readFileSync(record(w, older.id), "utf8")).superseded_by.head).toBe(sha);
    expect(existsSync(path.join(taskStore(w), older.id, "work.bundle"))).toBe(false); // unborn
    expect(existsSync(path.join(taskStore(w), older.id, "manifest.json"))).toBe(true); // kept
    expect(snapshot(w.wsA, false)).toEqual(before);
    expect(await supersedeOlder(w, older, newer, proof(w, sha))).toMatchObject({
      ok: true,
      already: true,
    });

    const open = await fence(w, [1, 5]);
    expect(open.proof).toMatchObject({ manifestAttempt: 5, supersededAttempts: [1] });
    expect(open.refusal).toBeNull();
    // Superseded is not resolved: the bytes stay restorable by their exact reference.
    expect(existsSync(path.join(taskStore(w), older.id, "resolution.json"))).toBe(false);
    // Retention keeps the superseded checkpoint while newer ones come and go.
    for (const s of [120, 180, 240]) savedId(await ckpt(w, { attempt: 5, now: later(s) }));
    expect(existsSync(path.join(taskStore(w), older.id, "manifest.json"))).toBe(true);
  });

  it("case B (e16d485e): stays blocked while the older checkpoint holds commits that never merged", async () => {
    const { w, older, newer, sha } = await caseB();
    expect(await supersedeOlder(w, older, newer, proof(w, sha))).toMatchObject({
      ok: false,
      reason: "env_checkpoint_conflict",
      error: expect.stringContaining(`refs/heads/${BRANCH(w)} is not in the published commit`),
    });
    expect(existsSync(record(w, older.id))).toBe(false);
    const { proof: p, refusal } = await fence(w, [1, 2]);
    expect(p).toMatchObject({ manifestAttempt: 2, supersededAttempts: [] });
    expect(refusal?.reason).toBe("env_workspace_prior_unavailable");
  });

  it("never supersedes by order alone: needs the newer checkpoint at the published commit", async () => {
    const { w, older, newer, sha } = await caseA();
    const refused = async (
      label: string,
      reason: string,
      run: () => ReturnType<typeof supersedeOlder>,
    ) => {
      expect(await run(), label).toMatchObject({ ok: false, reason });
      expect(existsSync(record(w, older.id)), label).toBe(false);
    };
    await refused("no proof", "env_checkpoint_unavailable", () =>
      supersedeOlder(w, older, newer, null),
    );
    await refused("blank reason", "env_checkpoint_invalid", () =>
      supersedeOlder(w, older, newer, proof(w, sha), { reason: " " }),
    );
    await refused("another task's proof", "env_checkpoint_invalid", () =>
      supersedeOlder(w, older, newer, proof(w, sha, { taskId: randomUUID() })),
    );
    // The newer checkpoint is not at the published head: a later commit, or an unknown one.
    const moved = git(w.wsA, "commit-tree", `${sha}^{tree}`, "-p", sha, "-m", "published later");
    await refused("newer head is not the proof", "env_checkpoint_conflict", () =>
      supersedeOlder(w, older, newer, proof(w, moved)),
    );
    await refused("unknown commit", "env_checkpoint_conflict", () =>
      supersedeOlder(w, older, newer, proof(w, "a".repeat(40))),
    );
    // Order reversed (the "newer" one is not at the head), a checkpoint superseding itself,
    // or a later-written checkpoint from an earlier attempt.
    await refused("reversed", "env_checkpoint_conflict", () =>
      supersedeOlder(w, newer, older, proof(w, sha)),
    );
    const earlierAttempt = ref(await ckpt(w, { attempt: 3, now: later(120) }));
    await refused("earlier attempt", "env_checkpoint_invalid", () =>
      supersedeOlder(w, newer, earlierAttempt, proof(w, sha)),
    );
    rmSync(path.join(taskStore(w), earlierAttempt.id), { recursive: true, force: true });
    await refused("itself", "env_checkpoint_invalid", () =>
      supersedeOlder(w, newer, newer, proof(w, sha)),
    );
    // A wrong pin on either side.
    await refused("older pin", "env_checkpoint_invalid", () =>
      supersedeOlder(w, { ...older, sha256: "f".repeat(64) }, newer, proof(w, sha)),
    );
    await refused("newer pin", "env_checkpoint_invalid", () =>
      supersedeOlder(w, older, { ...newer, sha256: "f".repeat(64) }, proof(w, sha)),
    );
    // Without a record, the fence never reconciles the older row (the order alone proves nothing).
    expect((await fence(w, [1, 5])).refusal?.reason).toBe("env_workspace_prior_unavailable");
  });

  it("still blocks when the older checkpoint is the only copy of unpublished work", async () => {
    const { w, older, newer, sha } = await caseA();
    // Its bytes are gone before the transition: nothing proves the work survives.
    const aside = path.join(w.store, "aside");
    renameSync(path.join(taskStore(w), older.id), aside);
    expect(await supersedeOlder(w, older, newer, proof(w, sha))).toMatchObject({
      ok: false,
      reason: "env_checkpoint_unavailable",
    });
    renameSync(aside, path.join(taskStore(w), older.id));
    expect(await supersedeOlder(w, older, newer, proof(w, sha))).toMatchObject({ ok: true });
    expect((await fence(w, [1, 5])).refusal).toBeNull();
    // Damaged after the record: the record no longer counts and the row blocks again.
    const odir = path.join(taskStore(w), older.id);
    const first = JSON.parse(readFileSync(path.join(odir, "manifest.json"), "utf8")).files[0].name;
    writeFileSync(path.join(odir, first), "tampered\n");
    const damaged = await fence(w, [1, 5]);
    expect(damaged.proof.supersededAttempts).toEqual([]);
    expect(damaged.refusal?.reason).toBe("env_workspace_prior_unavailable");
    // Removed after the record: the same.
    rmSync(path.join(taskStore(w), older.id), { recursive: true, force: true });
    expect((await fence(w, [1, 5])).refusal?.reason).toBe("env_workspace_prior_unavailable");
  });

  it("counts a record only when it binds the restored checkpoint, digest and order", async () => {
    const { w, older, newer, sha } = await caseA();
    expect(await supersedeOlder(w, older, newer, proof(w, sha))).toMatchObject({ ok: true });
    const file = record(w, older.id);
    const good = readFileSync(file, "utf8");
    const edit = (f: (r: CheckpointSupersession) => void) => {
      const r = JSON.parse(good) as CheckpointSupersession;
      f(r);
      writeFileSync(file, JSON.stringify(r));
    };
    for (const [label, change] of [
      ["another successor", (r) => (r.superseded_by.checkpoint_id = "20200101000000-000000000000")],
      ["another digest", (r) => (r.superseded_by.manifest_sha256 = "e".repeat(64))],
      ["another older digest", (r) => (r.manifest_sha256 = "e".repeat(64))],
      ["a newer attempt", (r) => (r.superseded_by.attempt = 1)],
      ["unknown format", (r) => (r.format = 99)],
    ] as Array<[string, (r: CheckpointSupersession) => void]>) {
      edit(change);
      expect((await fence(w, [1, 5])).proof.supersededAttempts, label).toEqual([]);
    }
    writeFileSync(file, good);
    expect((await fence(w, [1, 5])).proof.supersededAttempts).toEqual([1]);
  });
});
