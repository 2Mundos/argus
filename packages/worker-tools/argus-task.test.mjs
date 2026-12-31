import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import { createHash } from "node:crypto";
import { once } from "node:events";
import {
  appendFileSync,
  chmodSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  symlinkSync,
  writeFileSync,
} from "node:fs";
import { open } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { after, describe, it } from "node:test";
import {
  ciSummary,
  closingReference,
  digestLog,
  EXIT,
  main,
  PROCESS_ENV,
  PROCESS_FILE,
  pollDelay,
  processLines,
  waitCap,
} from "./argus-task.mjs";

const REPO = "https://git.example.com/team/project";
const ENV = {
  ARGUS_REPOSITORY_URL: REPO,
  ARGUS_REPOSITORIES_JSON: JSON.stringify({ p: REPO }),
  // The bridge dir is this file's dir: keep a live claim's stored process out of the tests.
  ARGUS_MODEL_POLICY_FILE: join(tmpdir(), "argus-task-test-bridge", "argus-model-policy.json"),
};
const API = "/api/v1/repos/team/project";
const HEAD = "a".repeat(40);
const NEW = "b".repeat(40);
const T0 = Date.parse("2026-11-02T10:00:00Z");
const iso = (s) => new Date(T0 + s * 1000).toISOString();

const scratch = mkdtempSync(join(tmpdir(), "argus-task-"));
after(() => rmSync(scratch, { recursive: true, force: true }));

const git = (args, cwd) =>
  execFileSync("git", args, { cwd, encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] }).trim();
// The fake checks run with a PATH of their own; the worker git front needs python3 on PATH, so use the real git.
const gitBin = ["/usr/bin/git", "/usr/local/bin/git"].find((p) => existsSync(p)) ?? "git";

// Worker git fronts inject the project identity and reject identity writes; CI has none.
function identity(dir) {
  if (process.env.ARGUS_GIT_AUTHOR_NAME && process.env.ARGUS_GIT_AUTHOR_EMAIL) return;
  git(["config", "user.email", "t@example.com"], dir);
  git(["config", "user.name", "t"], dir);
}

let repoCount = 0;
function repo() {
  const dir = join(scratch, `r${repoCount++}`);
  mkdirSync(dir);
  // No identity here: only the commit fixtures need one, and the sandbox refuses git config writes.
  git(["init", "-q", "-b", "main"], dir);
  return dir;
}

/** A fake forge: `routes["GET /pulls/7"]` is a value or `(url, body) => value | Response`. */
function forge(routes) {
  const calls = [];
  const fetch = async (target, init = {}) => {
    const url = new URL(target);
    const key = `${init.method ?? "GET"} ${url.pathname.slice(API.length) || "/"}`;
    calls.push(key);
    const route = routes[key];
    if (route === undefined) return new Response("{}", { status: 404 });
    const body = init.body ? JSON.parse(init.body) : undefined;
    const value = typeof route === "function" ? route(url, body) : route;
    return value instanceof Response ? value : Response.json(value);
  };
  return { fetch, calls };
}

/** Run the CLI with a fake clock that `sleep` advances; `onSleep(seconds)` runs after each tick. */
async function run(
  argv,
  { routes, cwd = repo(), env = {}, onSleep, onFetch, git: gitIo, timer, uid = 1000 } = {},
) {
  let t = T0;
  const out = [];
  const err = [];
  const f = forge(routes ?? {});
  // `onFetch(key, seconds, cwd)` runs when a request starts, with the 1-based call number
  // and the seconds elapsed on the fake clock; it returns the seconds the response takes.
  const inner = f.fetch;
  f.fetch = async (target, init) => {
    const response = await inner(target, init);
    t += (onFetch?.(f.calls.at(-1), f.calls.length, (t - T0) / 1000, cwd) ?? 0) * 1000;
    return response;
  };
  const code = await main(
    argv,
    { ...ENV, ...env },
    {
      fetch: f.fetch,
      cwd,
      git: gitIo,
      timer,
      uid,
      now: () => t,
      sleep: async (ms) => {
        t += ms;
        onSleep?.((t - T0) / 1000, cwd);
      },
      retrySleep: async () => {},
      stdout: { write: (s) => out.push(s) },
      stderr: { write: (s) => err.push(s) },
    },
  );
  return {
    code,
    out: out.length ? JSON.parse(out.join("")) : null,
    raw: out.join(""),
    err: err.join(""),
    calls: f.calls,
    elapsed: (t - T0) / 1000,
    cwd,
  };
}

const signals = (cwd) => join(cwd, ".git", "argus");
const pr = (extra = {}) => ({
  number: 7,
  head: { sha: HEAD, ref: "feature" },
  html_url: `${REPO}/pulls/7`,
  ...extra,
});

describe("ciSummary", () => {
  it("keeps the newest status per context including agentic review", () => {
    assert.deepEqual(
      ciSummary([
        { id: 1, context: "test", status: "failure" },
        { id: 2, context: "test", status: "success" },
        { id: 3, context: "lint", status: "pending" },
        { id: 4, context: "agentic-review", status: "pending" },
      ]),
      { state: "pending", total: 3, running: 2, failed: [] },
    );
    assert.equal(ciSummary([]).state, "missing");
    assert.equal(ciSummary([{ context: "a", state: "error" }]).state, "failure");
  });

  for (const [name, states, want] of [
    ["an unknown string", ["success", "bogus"], "unknown"],
    ["a missing state", ["success", undefined], "unknown"],
    ["a Gitea warning", ["warning"], "unknown"],
    ["neutral", ["neutral"], "success"],
    ["skipped only", ["skipped", "skipped"], "skipped"],
    ["skipped and success", ["skipped", "success"], "success"],
    ["skipped and unknown", ["skipped", "bogus"], "unknown"],
    ["cancelled", ["success", "cancelled"], "failure"],
    ["timed_out", ["timed_out"], "failure"],
    ["error", ["error"], "failure"],
    ["failure beats pending and unknown", ["failure", "pending", "bogus"], "failure"],
    ["pending beats unknown", ["bogus", "queued"], "pending"],
    ["queued", ["queued"], "pending"],
    ["in_progress", ["in_progress"], "pending"],
    ["waiting", ["waiting"], "pending"],
    ["requested", ["requested"], "pending"],
    ["running", ["running"], "pending"],
  ])
    it(`summarizes ${name} as ${want}`, () => {
      const statuses = states.map((state, i) => ({ id: i, context: `c${i}`, state }));
      const ci = ciSummary(statuses);
      assert.equal(ci.state, want);
      assert.equal(ci.total, states.length);
    });
});

describe("waitCap", () => {
  it("defaults to 90 s and never exceeds ARGUS_TASK_WAIT_MAX_S", () => {
    assert.equal(waitCap(undefined, {}), 90);
    assert.equal(waitCap(undefined, { ARGUS_TASK_WAIT_MAX_S: "480" }), 480);
    assert.equal(waitCap("600", { ARGUS_TASK_WAIT_MAX_S: "480" }), 480);
    assert.equal(waitCap("60", { ARGUS_TASK_WAIT_MAX_S: "480" }), 60);
    assert.equal(waitCap(undefined, { ARGUS_TASK_WAIT_MAX_S: "9999" }), 540);
  });
});

describe("wait ci", () => {
  const mixed = [
    { id: 1, context: "lint", status: "failure" },
    { id: 2, context: "node", status: "pending" },
    { id: 3, context: "python", status: "in_progress" },
  ];

  it("fails fast on the first failed check while others still run", async () => {
    const r = await run(["wait", "ci", "--pr", "7"], {
      routes: { "GET /pulls/7": pr(), [`GET /statuses/${HEAD}`]: mixed },
    });
    assert.equal(r.code, EXIT.ok);
    assert.equal(r.elapsed, 0);
    assert.deepEqual([r.out.state, r.out.failed, r.out.running], ["failure", ["lint"], 2]);
    assert.match(r.out.action, /job-logs.*2 checks are still running.*superseded/);
    // The terminal record carries the fail-fast outcome and is not continued by a later wait.
    const file = join(signals(r.cwd), "waiting.json");
    assert.deepEqual(JSON.parse(readFileSync(file, "utf8")).outcome, {
      state: "failure",
      failed: ["lint"],
    });
    const later = await run(["wait", "ci", "--pr", "7", "--max", "10"], {
      cwd: r.cwd,
      routes: { "GET /pulls/7": pr(), [`GET /statuses/${HEAD}`]: [mixed[1]] },
    });
    assert.equal(later.code, EXIT.pending);
    assert.equal(JSON.parse(readFileSync(file, "utf8")).outcome, undefined);
  });

  it("says nothing about running checks when none are left", async () => {
    const r = await run(["wait", "ci", "--pr", "7"], {
      routes: { "GET /pulls/7": pr(), [`GET /statuses/${HEAD}`]: [mixed[0]] },
    });
    assert.equal(r.out.running, 0);
    assert.doesNotMatch(r.out.action, /still running/);
  });

  it("with --all keeps waiting after a failure until every check has finished", async () => {
    let checks = 0;
    const routes = {
      "GET /pulls/7": pr(),
      [`GET /statuses/${HEAD}`]: () => [
        { id: 1, context: "lint", status: "failure" },
        { id: 2, context: "test", status: ++checks < 3 ? "pending" : "success" },
      ],
    };
    const capped = await run(["wait", "ci", "--pr", "7", "--all", "--max", "2"], { routes });
    assert.equal(capped.code, EXIT.pending);
    assert.equal(capped.out.running, 1);
    checks = 0;
    const r = await run(["wait", "ci", "--pr", "7", "--all"], { routes });
    assert.equal(r.code, EXIT.ok);
    assert.equal(r.elapsed, 9);
    assert.deepEqual([r.out.state, r.out.failed, r.out.running], ["failure", ["lint"], 0]);
    assert.deepEqual(r.out.diagnostics.checks, [{ context: "lint", state: "failure" }]);
    assert.doesNotMatch(r.out.action, /still running/);
  });

  it("does not fail fast on a failure of a commit the PR no longer points at", async () => {
    const r = await run(["wait", "ci", "--pr", "7", "--sha", NEW, "--max", "5"], {
      routes: { "GET /pulls/7": pr(), [`GET /statuses/${NEW}`]: mixed },
    });
    assert.equal(r.code, EXIT.pending);
    assert.equal(r.out.head_matches, false);
    assert.match(r.out.status, /is not the watched/);
  });

  const TOKEN = `ghp_${"x".repeat(36)}`;
  /** A failed run 11 of HEAD with failed jobs `ids`, plus a failed run 12 of another head. */
  const failedRuns = (ids, log = () => new Response("ok\nFAILED test_x\n")) => {
    const routes = {
      "GET /actions/runs": (url) => {
        assert.equal(url.searchParams.get("head_sha"), HEAD);
        return {
          workflow_runs: [
            { id: 11, head_sha: HEAD.toUpperCase(), conclusion: "failure" },
            { id: 12, head_sha: NEW, conclusion: "failure" },
          ],
        };
      },
      "GET /actions/runs/11/jobs": {
        jobs: ids.map((id) => ({
          id,
          name: `test ${id}`,
          conclusion: "failure",
          html_url: `${REPO}/actions/runs/11/jobs/${id}`,
        })),
      },
      "GET /actions/runs/12/jobs": () => assert.fail("a run of another head was read"),
    };
    for (const id of ids) routes[`GET /actions/jobs/${id}/logs`] = log;
    return routes;
  };

  it("attaches sanitized diagnostics of the watched head when a pending check fails", async () => {
    let checks = 0;
    const r = await run(["wait", "ci", "--pr", "7"], {
      routes: {
        "GET /pulls/7": pr(),
        [`GET /statuses/${HEAD}`]: () => [
          {
            id: 1,
            context: "lint",
            status: ++checks < 2 ? "pending" : "failure",
            target_url: `${REPO}/actions/runs/11`,
          },
          {
            id: 2,
            context: "ext",
            status: checks < 2 ? "pending" : "failure",
            target_url: "https://evil.example/x",
          },
          { id: 3, context: "ok", status: "success" },
        ],
        ...failedRuns(
          [21],
          () =>
            new Response(
              `\x1b[31mError: push to https://u:${TOKEN}@git.example.com failed\x07\nAuthorization: Bearer abc\ncurl -H "Bearer abc"\ntoken=${TOKEN}\n`,
            ),
        ),
      },
    });
    assert.equal(r.code, EXIT.ok, r.err);
    assert.equal(r.out.state, "failure");
    const d = r.out.diagnostics;
    assert.deepEqual(d.checks, [
      { context: "lint", state: "failure", link: `${REPO}/actions/runs/11` },
      { context: "ext", state: "failure" },
    ]);
    assert.equal(d.head_sha, HEAD);
    assert.equal(d.failed_runs, 1);
    assert.deepEqual(
      d.excerpts.map((e) => [e.run_id, e.job_id, e.job, e.link]),
      [[11, 21, "test 21", `${REPO}/actions/runs/11/jobs/21`]],
    );
    const text = d.excerpts[0].text;
    assert.doesNotMatch(r.raw, /ghp_|Bearer abc|\\u001b|\\u0007/);
    assert.match(text, /^Error: push to https:\/\/\[REDACTED\]@git\.example\.com failed$/m);
    assert.match(text, /^Authorization: \[REDACTED\]$/m);
    assert.match(text, /Bearer \[REDACTED\]"/);
    assert.match(text, /^token=\[REDACTED\]$/m);
    assert.match(r.out.action, new RegExp(`ci-digest --sha ${HEAD}`));
    // The terminal record keeps its shape: the diagnostics stay in the command output.
    const record = JSON.parse(readFileSync(join(signals(r.cwd), "waiting.json"), "utf8"));
    assert.deepEqual(record.outcome, { state: "failure", failed: ["lint", "ext"] });
    assert.equal(record.diagnostics, undefined);
  });

  it("bounds the diagnostics of many failed jobs and marks them truncated", async () => {
    const ids = Array.from({ length: 12 }, (_, i) => 30 + i);
    const log = () => new Response(Array.from({ length: 60 }, (_, i) => `error ${i}`).join("\n"));
    const r = await run(["wait", "ci", "--pr", "7"], {
      routes: {
        "GET /pulls/7": pr(),
        [`GET /statuses/${HEAD}`]: [{ id: 1, context: "test", status: "failure" }],
        ...failedRuns(ids, log),
      },
    });
    const d = r.out.diagnostics;
    assert.equal(d.truncated, true);
    assert.ok(d.excerpts.length >= 1 && d.excerpts.length < ids.length);
    assert.ok(Buffer.byteLength(JSON.stringify(d)) <= 2048, `${JSON.stringify(d).length} bytes`);
  });

  it("does not report a failure whose head moved during the diagnostics fetch", async () => {
    let moved = false;
    const r = await run(["wait", "ci", "--pr", "7", "--max", "5"], {
      routes: {
        "GET /pulls/7": () => pr(moved ? { head: { sha: NEW, ref: "feature" } } : {}),
        [`GET /statuses/${HEAD}`]: [{ id: 1, context: "test", status: "failure" }],
        ...failedRuns([21], () => {
          moved = true;
          return new Response("FAILED\n");
        }),
      },
    });
    assert.equal(r.code, EXIT.pending, JSON.stringify(r.out));
    assert.equal(r.out.head_matches, false);
    assert.match(
      r.out.status,
      new RegExp(`PR head ${NEW.slice(0, 7)} is not the watched ${HEAD.slice(0, 7)}`),
    );
    assert.equal(r.out.diagnostics, undefined);
    assert.equal(
      JSON.parse(readFileSync(join(signals(r.cwd), "waiting.json"), "utf8")).outcome,
      undefined,
    );
  });

  for (const [name, routes, want] of [
    [
      "a job log cannot be read",
      { ...failedRuns([21], () => new Response("{}", { status: 404 })) },
      (d) => {
        assert.equal(d.excerpts[0].note, "log not read: not_found");
        assert.equal(d.diagnostics_unavailable, undefined);
      },
    ],
    [
      "the run list cannot be read",
      { "GET /actions/runs": () => new Response("{}", { status: 403 }) },
      (d) => {
        assert.deepEqual([d.failed_runs, d.excerpts], [0, []]);
        assert.ok(d.diagnostics_unavailable);
      },
    ],
    [
      "the job list cannot be read",
      {
        ...failedRuns([21]),
        "GET /actions/runs/11/jobs": () => new Response("{}", { status: 404 }),
      },
      (d) => {
        assert.deepEqual([d.failed_runs, d.excerpts], [1, []]);
        assert.equal(d.diagnostics_unavailable, "not_found");
      },
    ],
  ])
    it(`still reports the failure when ${name}`, async () => {
      const r = await run(["wait", "ci", "--pr", "7"], {
        routes: {
          "GET /pulls/7": pr(),
          [`GET /statuses/${HEAD}`]: [{ id: 1, context: "test", status: "failure" }],
          ...routes,
        },
      });
      assert.deepEqual([r.code, r.out.state, r.out.failed], [EXIT.ok, "failure", ["test"]]);
      assert.deepEqual(r.out.diagnostics.checks, [{ context: "test", state: "failure" }]);
      want(r.out.diagnostics);
    });

  it("keeps the failure when the diagnostics run out of time", async () => {
    const r = await run(["wait", "ci", "--pr", "7", "--max", "15"], {
      routes: {
        "GET /pulls/7": pr(),
        [`GET /statuses/${HEAD}`]: [{ id: 1, context: "test", status: "failure" }],
        ...failedRuns([21]),
      },
      onFetch: (key) => (key === "GET /actions/runs" ? 8 : 0),
    });
    assert.deepEqual([r.code, r.out.state], [EXIT.ok, "failure"]);
    assert.equal(r.out.diagnostics.diagnostics_unavailable, "deadline_exceeded");
    assert.deepEqual(r.out.diagnostics.excerpts, []);
  });

  it("reports success only when every check finished and none failed", async () => {
    const r = await run(["wait", "ci", "--pr", "7"], {
      routes: {
        "GET /pulls/7": pr(),
        [`GET /statuses/${HEAD}`]: [
          { id: 1, context: "a", status: "success" },
          { id: 2, context: "b", status: "success" },
        ],
      },
    });
    assert.deepEqual([r.code, r.out.state, r.out.action], [EXIT.ok, "success", undefined]);
  });

  for (const [name, status, state] of [
    ["an unrecognized state", { status: "bogus" }, "unknown"],
    ["a missing state", {}, "unknown"],
    ["a Gitea warning", { status: "warning" }, "unknown"],
    ["success", { status: "success" }, "success"],
    ["skipped", { status: "skipped" }, "skipped"],
  ])
    it(`finishes with state ${state} for ${name}`, async () => {
      const r = await run(["wait", "ci", "--pr", "7"], {
        routes: {
          "GET /pulls/7": pr(),
          [`GET /statuses/${HEAD}`]: [{ id: 1, context: "test", ...status }],
        },
      });
      assert.equal(r.code, EXIT.ok);
      assert.equal(r.out.state, state);
      assert.equal(r.out.diagnostics, undefined);
      assert.equal(r.calls.filter((c) => c.includes("/actions/")).length, 0);
    });

  it("does not retry a failing request inside a wait; the next check is the retry", async () => {
    let checks = 0;
    const r = await run(["wait", "ci", "--pr", "7"], {
      routes: {
        "GET /pulls/7": pr(),
        [`GET /statuses/${HEAD}`]: () =>
          ++checks === 1
            ? new Response("{}", { status: 503 })
            : [{ id: 1, context: "test", status: "success" }],
      },
    });
    assert.equal(r.code, EXIT.ok, r.err);
    assert.equal(r.elapsed, 3);
    assert.equal(r.calls.filter((c) => c.startsWith("GET /statuses")).length, 2);
  });

  it("checks fast at first, then the interval, and returns when CI finishes", async () => {
    let checks = 0;
    let during = null;
    const r = await run(["wait", "ci", "--pr", "7"], {
      routes: {
        "GET /pulls/7": pr(),
        [`GET /statuses/${HEAD}`]: () =>
          ++checks < 3
            ? [{ id: 1, context: "test", status: "pending" }]
            : [{ id: 2, context: "test", status: "failure" }],
      },
      onSleep: (_, cwd) => {
        during ??= JSON.parse(readFileSync(join(signals(cwd), "waiting.json"), "utf8"));
      },
    });
    assert.equal(r.code, EXIT.ok);
    assert.equal(r.out.state, "failure");
    assert.deepEqual(r.out.failed, ["test"]);
    assert.equal(r.elapsed, 9); // checks at 0, 3 and 9 s: 3 then 6, doubling to the interval
    assert.deepEqual(during, { on: "ci", ref: "#7", since: iso(0), sha: HEAD });
    // The terminal record replaces the pending one, so the host can supersede the milestone.
    assert.deepEqual(JSON.parse(readFileSync(join(signals(r.cwd), "waiting.json"), "utf8")), {
      on: "ci",
      ref: "#7",
      since: iso(0),
      sha: HEAD,
      outcome: { state: "failure", failed: ["test"] },
    });
  });

  it("records the outcome of a success and bounds odd context names", async () => {
    const odd = `bad\nname\u00e9${"x".repeat(200)}`;
    const failing = Array.from({ length: 30 }, (_, i) => ({
      id: i + 1,
      context: i === 0 ? odd : `c${i}`,
      status: "failure",
    }));
    const routes = (list) => ({ "GET /pulls/7": pr(), [`GET /statuses/${HEAD}`]: list });
    const ok = await run(["wait", "ci", "--pr", "7"], {
      routes: routes([{ id: 1, context: "test", status: "success" }]),
    });
    assert.deepEqual(
      JSON.parse(readFileSync(join(signals(ok.cwd), "waiting.json"), "utf8")).outcome,
      {
        state: "success",
        failed: [],
      },
    );
    const bad = await run(["wait", "ci", "--pr", "7"], { routes: routes(failing) });
    const { failed } = JSON.parse(
      readFileSync(join(signals(bad.cwd), "waiting.json"), "utf8"),
    ).outcome;
    assert.equal(failed.length, 20);
    assert.match(failed[0], /^[\x20-\x7e]{1,100}$/);
  });

  it("does not continue a finished wait: a terminal record is never reused as previous", async () => {
    const cwd = repo();
    mkdirSync(signals(cwd), { recursive: true });
    const file = join(signals(cwd), "waiting.json");
    writeFileSync(
      file,
      JSON.stringify({
        on: "ci",
        ref: "#7",
        since: iso(-300),
        sha: NEW,
        outcome: { state: "failure", failed: ["lint"] },
      }),
    );
    const r = await run(["wait", "ci", "--pr", "7", "--max", "10"], {
      cwd,
      routes: {
        "GET /pulls/7": pr(),
        [`GET /statuses/${HEAD}`]: [{ id: 1, context: "test", status: "pending" }],
      },
    });
    assert.equal(r.out.rebound_from, undefined);
    assert.equal(r.out.watched_sha, HEAD);
    const saved = JSON.parse(readFileSync(file, "utf8"));
    assert.deepEqual(saved, { on: "ci", ref: "#7", since: iso(0), sha: HEAD });
  });

  it("returns still pending at the cap, keeps the waiting file, and a re-call keeps its start", async () => {
    const routes = {
      "GET /pulls/7": pr(),
      [`GET /statuses/${HEAD}`]: [
        { id: 1, context: "test", status: "pending" },
        { id: 2, context: "lint", status: "success" },
      ],
    };
    const env = { ARGUS_TASK_WAIT_MAX_S: "40" };
    const first = await run(["wait", "ci", "--pr", "7", "--max", "60"], { routes, env });
    assert.equal(first.code, EXIT.pending);
    assert.equal(first.elapsed, 40);
    assert.equal(first.out.status, "1 of 2 checks running");
    const file = join(signals(first.cwd), "waiting.json");
    writeFileSync(file, JSON.stringify({ on: "ci", ref: "#7", since: iso(-300) }));
    const again = await run(["wait", "ci", "--pr", "7"], { routes, env, cwd: first.cwd });
    assert.equal(again.code, EXIT.pending);
    assert.equal(JSON.parse(readFileSync(file, "utf8")).since, iso(-300));
  });

  it("keeps a stored sha while the PR head is still it, and says so when it rebinds", async () => {
    const routes = {
      "GET /pulls/7": pr(),
      [`GET /statuses/${HEAD}`]: [{ id: 1, context: "test", status: "pending" }],
      [`GET /statuses/${NEW}`]: [{ id: 1, context: "test", status: "pending" }],
    };
    const cwd = repo();
    mkdirSync(signals(cwd), { recursive: true });
    const file = join(signals(cwd), "waiting.json");
    const stored = (sha) =>
      writeFileSync(file, JSON.stringify({ on: "ci", ref: "#7", since: iso(-60), sha }));
    stored(HEAD);
    const same = await run(["wait", "ci", "--pr", "7", "--max", "10"], { routes, cwd });
    assert.equal(same.out.watched_sha, HEAD);
    assert.equal(same.out.rebound_from, undefined);
    stored(NEW);
    const moved = await run(["wait", "ci", "--pr", "7", "--max", "10"], { routes, cwd });
    assert.deepEqual([moved.out.watched_sha, moved.out.rebound_from], [HEAD, NEW]);
    const saved = JSON.parse(readFileSync(file, "utf8"));
    assert.deepEqual([saved.sha, saved.since], [HEAD, iso(-60)]);
  });

  it("ends at once on a steer written after it started, not on an older one", async () => {
    const routes = {
      "GET /pulls/7": pr(),
      [`GET /statuses/${HEAD}`]: [{ id: 1, context: "test", status: "pending" }],
    };
    const cwd = repo();
    mkdirSync(signals(cwd), { recursive: true });
    const marker = join(signals(cwd), "interrupt");
    writeFileSync(marker, JSON.stringify({ reason: "steer", at: iso(-10) }));
    const r = await run(["wait", "ci", "--pr", "7", "--max", "100"], {
      routes,
      cwd,
      onSleep: (s) => {
        if (s === 5) writeFileSync(marker, JSON.stringify({ reason: "steer", at: iso(5) }));
      },
    });
    assert.equal(r.code, EXIT.interrupted);
    assert.equal(r.out.interrupted, "steer");
    assert.match(r.out.next, /end your turn/); // the message arrives with the next turn
    assert.equal(r.elapsed, 5);
    assert.equal(existsSync(join(signals(cwd), "waiting.json")), false);
    assert.equal(existsSync(marker), true); // the host owns the marker
  });
});

describe("wait ci pins one commit", () => {
  const X = HEAD;
  const failedX = [{ id: 1, context: "lint", status: "failure" }];
  const pendingY = [{ id: 2, context: "test", status: "pending" }];
  const prAt = (sha) => pr({ head: { sha, ref: "feature" } });

  // The first check sees head X with a failure and a running check; then Y is pushed and pending.
  it("does not finish on the checks of a previous head", async () => {
    let heads = 0;
    const r = await run(["wait", "ci", "--pr", "7", "--all", "--max", "100"], {
      routes: {
        "GET /pulls/7": () => prAt(++heads === 1 ? X : NEW),
        [`GET /statuses/${X}`]: () => [...failedX, ...(heads < 3 ? pendingY : [])],
        [`GET /statuses/${NEW}`]: pendingY,
      },
    });
    // X finishes at the third check, but by then the PR head is Y: never done.
    assert.equal(r.code, EXIT.pending);
    assert.deepEqual([r.out.watched_sha, r.out.pr_head_sha, r.out.head_matches], [X, NEW, false]);
    assert.deepEqual(r.out.failed, ["lint"]);
    // The failed old head is not an outcome: the record stays pending, on the watched commit.
    assert.deepEqual(JSON.parse(readFileSync(join(signals(r.cwd), "waiting.json"), "utf8")), {
      on: "ci",
      ref: "#7",
      since: iso(0),
      sha: X,
    });
  });

  it("never returns done while the PR head is not the watched commit", async () => {
    const routes = {
      "GET /pulls/7": prAt(X),
      [`GET /statuses/${NEW}`]: [{ id: 1, context: "test", status: "success" }],
      [`GET /statuses/${X}`]: failedX,
    };
    const explicit = await run(["wait", "ci", "--pr", "7", "--sha", NEW, "--max", "80"], {
      routes,
    });
    assert.equal(explicit.code, EXIT.pending);
    assert.equal(explicit.elapsed, 80);
    assert.equal(explicit.out.head_matches, false);
    assert.equal(
      explicit.out.status,
      `PR head ${X.slice(0, 7)} is not the watched ${NEW.slice(0, 7)}`,
    );
    assert.equal(explicit.out.watched_sha, NEW);
    assert.equal(explicit.out.pr_head_sha, X);
  });

  it("binds an omitted sha once, at the first observation", async () => {
    let heads = 0;
    const r = await run(["wait", "ci", "--pr", "7", "--max", "100"], {
      routes: {
        "GET /pulls/7": () => prAt(++heads === 1 ? X : NEW),
        [`GET /statuses/${X}`]: pendingY,
        [`GET /statuses/${NEW}`]: [{ id: 3, context: "test", status: "success" }],
      },
    });
    assert.equal(r.code, EXIT.pending); // X stays pending and Y is never adopted
    assert.deepEqual(
      [r.out.watched_sha, r.out.pr_head_sha, r.out.head_matches, r.out.state],
      [X, NEW, false, "pending"],
    );
    assert.equal(r.calls.filter((c) => c === `GET /statuses/${NEW}`).length, 0);
  });

  it("compares an explicit sha with the current head and keeps it", async () => {
    const r = await run(["wait", "ci", "--pr", "7", "--sha", X.toUpperCase()], {
      routes: { "GET /pulls/7": prAt(X), [`GET /statuses/${X}`]: failedX },
    });
    assert.equal(r.code, EXIT.ok);
    assert.deepEqual([r.out.watched_sha, r.out.pr_head_sha, r.out.head_matches], [X, X, true]);
    assert.equal((await run(["wait", "ci", "--pr", "7", "--sha", "zz"])).code, EXIT.usage);
  });

  for (const [state, statuses, extra] of [
    ["pending", pendingY, { code: EXIT.pending }],
    ["failure", [...failedX, { id: 4, context: "agentic-review", status: "failure" }], {}],
    ["success", [{ id: 5, context: "test", status: "success" }], {}],
  ])
    it(`reports state ${state} for the watched commit only`, async () => {
      const r = await run(["wait", "ci", "--pr", "7", "--max", "10"], {
        routes: {
          "GET /pulls/7": prAt(X),
          [`GET /statuses/${X}`]: statuses,
          [`GET /statuses/${NEW}`]: [{ id: 9, context: "other", status: "failure" }],
        },
      });
      assert.equal(r.code, extra.code ?? EXIT.ok);
      assert.equal(r.out.state, state);
      assert.deepEqual(r.out.failed, state === "failure" ? ["lint", "agentic-review"] : []);
    });

  it("survives a waiting file it cannot write, and never writes through a symlink", async () => {
    const routes = { "GET /pulls/7": prAt(X), [`GET /statuses/${X}`]: failedX };
    const blocked = repo();
    mkdirSync(join(signals(blocked), "waiting.json"), { recursive: true }); // rename onto a directory fails
    const a = await run(["wait", "ci", "--pr", "7"], { routes, cwd: blocked });
    assert.equal(a.code, EXIT.ok, a.err);
    const linked = repo();
    mkdirSync(signals(linked), { recursive: true });
    const outside = join(scratch, "outside.json");
    writeFileSync(outside, "untouched");
    symlinkSync(outside, join(signals(linked), "waiting.json"));
    const b = await run(["wait", "ci", "--pr", "7", "--max", "10"], {
      routes: { ...routes, [`GET /statuses/${X}`]: pendingY },
      cwd: linked,
    });
    assert.equal(b.code, EXIT.pending, b.err);
    assert.equal(readFileSync(outside, "utf8"), "untouched");
  });
});

describe("wait merge", () => {
  const merged = (extra = {}) =>
    pr({ state: "closed", merged: true, merged_at: iso(4), merge_commit_sha: NEW, ...extra });

  it("returns as soon as the PR is merged, with the merge evidence", async () => {
    const r = await run(["wait", "merge", "--pr", "7"], {
      routes: { "GET /pulls/7": merged() },
    });
    assert.equal(r.code, EXIT.ok, r.err);
    assert.equal(r.out.status, "merged");
    assert.equal(r.out.merged, true);
    assert.equal(r.out.merge_commit_sha, NEW);
    assert.equal(r.out.merged_at, iso(4));
    assert.equal(r.elapsed, 0);
  });

  it("keeps waiting while the PR is open and reacts on the first fast re-check", async () => {
    let reads = 0;
    const r = await run(["wait", "merge", "--pr", "7"], {
      routes: {
        // open on the first read, merged on the second
        "GET /pulls/7": () => (++reads === 1 ? pr({ state: "open", merged: false }) : merged()),
      },
    });
    assert.equal(r.code, EXIT.ok, r.err);
    assert.equal(r.elapsed, 3);
    assert.equal(r.out.status, "merged");
  });

  it("treats a PR closed without a merge as terminal, not as success", async () => {
    const r = await run(["wait", "merge", "--pr", "7"], {
      routes: { "GET /pulls/7": pr({ state: "closed", merged: false }) },
    });
    assert.equal(r.code, EXIT.ok, r.err);
    assert.equal(r.out.status, "closed without merge");
    assert.equal(r.out.merged, false);
  });

  it("refuses --sha: a merge wait follows the PR state, not a commit", async () => {
    const r = await run(["wait", "merge", "--pr", "7", "--sha", NEW], {
      routes: { "GET /pulls/7": merged() },
    });
    assert.equal(r.code, 2);
    assert.match(r.err, /wait merge takes no --sha/);
  });

  it("a ci wait ends when the PR is merged, instead of spinning to the cap", async () => {
    // The stale worker: CI still reports running checks, but the owner already merged.
    const r = await run(["wait", "ci", "--pr", "7", "--max", "100"], {
      routes: {
        "GET /pulls/7": merged(),
        [`GET /statuses/${HEAD}`]: [{ id: 1, context: "test", status: "pending" }],
      },
    });
    assert.equal(r.code, EXIT.ok, r.err);
    assert.equal(r.out.status, "merged");
    assert.equal(r.out.merged, true);
    assert.equal(r.out.merge_commit_sha, NEW);
    assert.equal(r.elapsed, 0);
    // No CI state to record: the pending record is cleared, not rewritten with a half outcome.
    assert.equal(existsSync(join(signals(r.cwd), "waiting.json")), false);
  });

  it("a ci wait ends on a closed PR too, and never calls the statuses API", async () => {
    const r = await run(["wait", "ci", "--pr", "7", "--max", "100"], {
      routes: { "GET /pulls/7": pr({ state: "closed", merged: false }) },
    });
    assert.equal(r.code, EXIT.ok, r.err);
    assert.equal(r.out.status, "closed without merge");
    assert.equal(r.calls.filter((c) => c.startsWith("GET /statuses")).length, 0);
  });
});

describe("pollDelay", () => {
  it("starts fast, doubles, and never exceeds the configured interval", () => {
    const delays = [0, 1, 2, 3, 4, 5, 9].map((n) => pollDelay(n, 30_000));
    assert.deepEqual(delays, [3000, 6000, 12000, 24000, 30000, 30000, 30000]);
  });

  it("respects a smaller interval as the ceiling", () => {
    const delays = [0, 1, 2, 3].map((n) => pollDelay(n, 10_000));
    assert.deepEqual(delays, [3000, 6000, 10000, 10000]);
  });
});

describe("wait deadline", () => {
  const link = (body) =>
    new Response(JSON.stringify(body), { headers: { link: '<x>; rel="next"' } });
  const statuses = `GET /statuses/${HEAD}`;
  const pending = (id) => ({ id, context: `c${id}`, status: "pending" });

  it("never returns success for a slow page that lands after the budget", async () => {
    const r = await run(["wait", "ci", "--pr", "7", "--max", "20"], {
      routes: { "GET /pulls/7": pr(), [statuses]: [{ id: 1, context: "t", status: "success" }] },
      onFetch: (key) => (key === statuses ? 25 : 0),
    });
    assert.equal(r.code, EXIT.pending);
    assert.equal(r.out.done, undefined);
    assert.equal(existsSync(join(signals(r.cwd), "waiting.json")), true);
  });

  it("starts no page once the budget is spent, across comments and reviews", async () => {
    let comments = 0;
    const r = await run(["wait", "review", "--pr", "7", "--since", iso(0), "--max", "30"], {
      routes: {
        "GET /issues/7/comments": () => link([{ id: ++comments, body: "x", created_at: iso(-5) }]),
        "GET /pulls/7/reviews": () => link([]),
      },
      onFetch: () => 12, // pages 1-3 start at 0, 12, 24; the 4th would start at 36
    });
    assert.equal(r.code, EXIT.pending);
    assert.equal(r.calls.length, 3);
    assert.equal(comments, 3);
  });

  it("shares the budget between the head lookup and the status request", async () => {
    const r = await run(["wait", "ci", "--pr", "7", "--max", "30"], {
      routes: { "GET /pulls/7": pr(), [statuses]: [pending(1)] },
      onFetch: (key) => (key === "GET /pulls/7" ? 31 : 0),
    });
    assert.equal(r.code, EXIT.pending);
    assert.deepEqual(r.calls, ["GET /pulls/7"]);
    assert.equal(r.out.cursor, null);
  });

  it("treats a transient error followed by budget exhaustion as pending", async () => {
    for (const bad of [new Response("{}", { status: 503 }), null]) {
      const r = await run(["wait", "ci", "--pr", "7", "--max", "40"], {
        routes: {
          "GET /pulls/7": pr(),
          [statuses]: () => {
            if (bad === null) throw new TypeError("fetch failed");
            return bad.clone();
          },
        },
      });
      assert.equal(r.code, EXIT.pending, r.err);
      assert.equal(r.elapsed, 40);
      // checks at 0, 3, 9 and 21 s; the next would be 45 s, past the cap
      assert.equal(r.calls.filter((c) => c === statuses).length, 4);
    }
  });

  it("does not start a request at the deadline, so the second check never runs", async () => {
    const r = await run(["wait", "ci", "--pr", "7", "--max", "30"], {
      routes: { "GET /pulls/7": pr(), [statuses]: [pending(1)] },
      onFetch: (_, n) => (n === 2 ? 30 : 0),
    });
    assert.equal(r.code, EXIT.pending);
    assert.equal(r.calls.length, 2);
  });

  it("returns pending for a result that finishes exactly at the deadline", async () => {
    const r = await run(["wait", "ci", "--pr", "7", "--max", "30"], {
      routes: { "GET /pulls/7": pr(), [statuses]: [{ id: 1, context: "t", status: "success" }] },
      onFetch: (key) => (key === statuses ? 30 : 0),
    });
    assert.equal(r.code, EXIT.pending);
    assert.equal(r.out.waited_s, 30);
  });

  it("ends a multi-page probe's wait on a steer: exit 11, marker cleared", async () => {
    const cwd = repo();
    mkdirSync(signals(cwd), { recursive: true });
    const marker = join(signals(cwd), "interrupt");
    const r = await run(["wait", "review", "--pr", "7", "--since", iso(0), "--max", "100"], {
      cwd,
      routes: {
        "GET /issues/7/comments": () => link([]),
        "GET /pulls/7/reviews": () => link([]),
      },
      onFetch: (_, n, s) => {
        if (n === 2) writeFileSync(marker, JSON.stringify({ reason: "steer", at: iso(s + 1) }));
        return 2;
      },
    });
    assert.equal(r.code, EXIT.interrupted);
    assert.equal(existsSync(join(signals(cwd), "waiting.json")), false);
  });

  it("prints the pending result inside a caller's 115 s timeout by default", async () => {
    const r = await run(["wait", "ci", "--pr", "7"], {
      routes: { "GET /pulls/7": pr(), [statuses]: [pending(1)] },
    });
    assert.equal(r.code, EXIT.pending);
    assert.equal(r.elapsed, 90);
    assert.ok(r.out.status);
  });

  it("keeps the --max and ARGUS_TASK_WAIT_MAX_S clamp as the deadline", async () => {
    const routes = { "GET /pulls/7": pr(), [statuses]: [pending(1)] };
    const env = { ARGUS_TASK_WAIT_MAX_S: "45" };
    assert.equal(
      (await run(["wait", "ci", "--pr", "7", "--max", "600"], { routes, env })).elapsed,
      45,
    );
    assert.equal(
      (await run(["wait", "ci", "--pr", "7", "--max", "35"], { routes, env })).elapsed,
      35,
    );
  });
});

describe("wait review", () => {
  it("returns new comments and reviews after the cursor, with the next cursor", async () => {
    const r = await run(["wait", "review", "--pr", "7", "--since", iso(0)], {
      routes: {
        "GET /issues/7/comments": (url) => {
          assert.equal(url.searchParams.get("since"), iso(0));
          return [
            { id: 1, body: "old", user: { login: "a" }, created_at: iso(-60) },
            {
              id: 2,
              body: "Agentic review: 2 findings",
              user: { login: "bot" },
              created_at: iso(5),
            },
          ];
        },
        "GET /pulls/7/reviews": [
          { id: 9, state: "REQUEST_CHANGES", user: { login: "b" }, submitted_at: iso(8) },
        ],
      },
    });
    assert.equal(r.code, EXIT.ok);
    assert.deepEqual(
      r.out.items.map((i) => i.kind),
      ["agentic_review", "review"],
    );
    assert.equal(r.out.cursor, iso(8));
  });
});

describe("wait review: review already on the head", () => {
  const review = (head, count, at) => ({
    id: 5,
    body: `Agentic review for head ${head}: ${count} findings`,
    user: { login: "bot" },
    created_at: at,
  });

  it("returns at once for a head review posted before the wait started", async () => {
    const r = await run(["wait", "review", "--pr", "7"], {
      routes: {
        "GET /pulls/7": pr(),
        "GET /issues/7/comments": [review(HEAD, 1, iso(-30))],
        [`GET /commits/${HEAD}/status`]: { state: "success" },
        [`GET /commits/${HEAD}/statuses`]: [],
        "GET /pulls/7/reviews": [],
      },
    });
    assert.equal(r.code, EXIT.ok, r.err);
    assert.equal(r.out.head_sha, HEAD);
    assert.equal(r.out.finding_count, 1);
    assert.match(r.out.next, /fix/);
    assert.equal(r.elapsed, 0);
  });

  it("ignores a review for an older head and stays pending at the cap", async () => {
    const r = await run(["wait", "review", "--pr", "7", "--max", "30"], {
      routes: {
        "GET /pulls/7": pr(),
        "GET /issues/7/comments": [review(NEW, 1, iso(-30))],
        [`GET /commits/${HEAD}/status`]: { state: "success" },
        [`GET /commits/${HEAD}/statuses`]: [],
        "GET /pulls/7/reviews": [],
      },
    });
    assert.equal(r.code, EXIT.pending);
  });

  it("is done once a head review lands during the wait", async () => {
    let landed = false;
    const r = await run(["wait", "review", "--pr", "7", "--max", "120"], {
      onSleep: (s) => {
        if (s >= 10) landed = true;
      },
      routes: {
        "GET /pulls/7": pr(),
        "GET /issues/7/comments": () => (landed ? [review(HEAD, 0, iso(10))] : []),
        [`GET /commits/${HEAD}/status`]: { state: "success" },
        [`GET /commits/${HEAD}/statuses`]: [],
        "GET /pulls/7/reviews": [],
      },
    });
    assert.equal(r.code, EXIT.ok, r.err);
    assert.equal(r.out.finding_count, 0);
    assert.ok(r.elapsed >= 10);
  });

  it("still ends on a human comment newer than the cursor", async () => {
    let landed = false;
    const r = await run(["wait", "review", "--pr", "7", "--max", "120"], {
      onSleep: (s) => {
        if (s >= 10) landed = true;
      },
      routes: {
        "GET /pulls/7": pr(),
        "GET /issues/7/comments": () =>
          landed
            ? [{ id: 8, body: "please rename", user: { login: "h" }, created_at: iso(12) }]
            : [],
        [`GET /commits/${HEAD}/status`]: { state: "success" },
        [`GET /commits/${HEAD}/statuses`]: [],
        "GET /pulls/7/reviews": [],
      },
    });
    assert.equal(r.code, EXIT.ok, r.err);
    assert.equal(r.out.items[0].kind, "comment");
  });
});

describe("pr-ready", () => {
  const routes = (overrides = {}) => ({
    "GET /pulls/7": pr({ mergeable: true }),
    [`GET /statuses/${HEAD}`]: [{ id: 1, context: "test", status: "success" }],
    "GET /issues/7/comments": [
      { id: 3, body: `Agentic review for head ${HEAD}: 0 findings`, created_at: iso(0) },
    ],
    [`GET /commits/${HEAD}/status`]: { state: "success" },
    [`GET /commits/${HEAD}/statuses`]: [],
    "GET /pulls/7/reviews": [
      { id: 1, state: "REQUEST_CHANGES", user: { login: "b" }, submitted_at: iso(0) },
      { id: 2, state: "APPROVED", user: { login: "b" }, submitted_at: iso(10) },
    ],
    ...overrides,
  });

  for (const [state, reason] of [
    ["pending", "ci_running"],
    ["failure", "ci_failed"],
    ["bogus", "ci_unknown"],
    [undefined, "ci_unknown"],
    ["success", null],
    ["skipped", null],
  ]) {
    it(`includes agentic-review ${state ?? "missing state"} with review policy off`, async () => {
      const r = await run(["pr-ready", "--pr", "7", "--skip-review"], {
        env: { ARGUS_FORGE_REVIEW: "off" },
        routes: routes({
          [`GET /statuses/${HEAD}`]: [
            { id: 1, context: "test", status: "success" },
            { id: 2, context: "agentic-review", status: state },
          ],
        }),
      });
      assert.equal(r.code, reason ? EXIT.not_ready : EXIT.ok, r.err);
      assert.deepEqual(r.out.reasons, reason ? [reason] : []);
    });
  }

  it("is ready when CI is green, the review covers the head, and no change request stands", async () => {
    const r = await run(["pr-ready", "--pr", "7"], { routes: routes() });
    assert.equal(r.code, EXIT.ok, r.err);
    assert.deepEqual(r.out.reasons, []);
  });

  for (const [name, status, reasons] of [
    ["an unrecognized state", { status: "bogus" }, ["ci_unknown"]],
    ["a missing state", {}, ["ci_unknown"]],
    ["skipped", { status: "skipped" }, []],
    ["neutral", { status: "neutral" }, []],
  ])
    it(`pr-ready with ${name} gives ${JSON.stringify(reasons)}`, async () => {
      const r = await run(["pr-ready", "--pr", "7"], {
        routes: routes({ [`GET /statuses/${HEAD}`]: [{ id: 1, context: "test", ...status }] }),
      });
      assert.equal(r.code, reasons.length ? EXIT.not_ready : EXIT.ok, r.err);
      assert.deepEqual(r.out.reasons, reasons);
    });

  it("is not ready when the head moved between its reads", async () => {
    let reads = 0;
    const moved = "b".repeat(40);
    const r = await run(["pr-ready", "--pr", "7"], {
      routes: routes({
        "GET /pulls/7": () => pr({ mergeable: true, head: { sha: ++reads === 1 ? HEAD : moved } }),
        "GET /issues/7/comments": [
          { id: 3, body: `Agentic review for head ${moved}: 0 findings`, created_at: iso(0) },
        ],
        [`GET /commits/${moved}/status`]: { state: "success" },
        [`GET /commits/${moved}/statuses`]: [],
      }),
    });
    assert.equal(r.code, EXIT.not_ready);
    assert.deepEqual(r.out.reasons, ["head_moved"]);
  });

  it("is not ready when the head moves while reviews load", async () => {
    const moved = "b".repeat(40);
    for (const extra of [[], ["--skip-review"]]) {
      let flipped = false;
      const r = await run(["pr-ready", "--pr", "7", ...extra], {
        routes: routes({
          "GET /pulls/7": () => pr({ mergeable: true, head: { sha: flipped ? moved : HEAD } }),
          "GET /pulls/7/reviews": () => {
            flipped = true;
            return [];
          },
          [`GET /statuses/${moved}`]: [{ id: 1, context: "test", status: "success" }],
          [`GET /commits/${moved}/status`]: { state: "success" },
          [`GET /commits/${moved}/statuses`]: [],
        }),
      });
      assert.equal(r.code, EXIT.not_ready, extra.join(" "));
      assert.deepEqual(r.out.reasons, ["head_moved"]);
    }
  });

  it("names the stable head when ready, also with --skip-review", async () => {
    for (const extra of [[], ["--skip-review"]]) {
      const r = await run(["pr-ready", "--pr", "7", ...extra], { routes: routes() });
      assert.equal(r.code, EXIT.ok, r.err);
      assert.equal(r.out.ready, true);
      assert.equal(r.out.head_sha, HEAD);
    }
  });

  it("fails closed when the final head read fails", async () => {
    for (const extra of [[], ["--skip-review"]]) {
      let loaded = false;
      const r = await run(["pr-ready", "--pr", "7", ...extra], {
        routes: routes({
          "GET /pulls/7": () =>
            loaded ? new Response("{}", { status: 500 }) : pr({ mergeable: true }),
          "GET /pulls/7/reviews": () => {
            loaded = true;
            return [];
          },
        }),
      });
      assert.notEqual(r.code, EXIT.ok, extra.join(" "));
      assert.notEqual(r.out?.ready, true);
      assert.notEqual(r.err, "");
    }
  });

  it("lists every reason it is not ready", async () => {
    const r = await run(["pr-ready", "--pr", "7"], {
      routes: routes({
        "GET /pulls/7": pr({ mergeable: false }),
        [`GET /statuses/${HEAD}`]: [{ id: 1, context: "test", status: "failure" }],
        "GET /issues/7/comments": [
          { id: 3, body: `Agentic review for head ${HEAD}: 2 findings`, created_at: iso(0) },
        ],
        "GET /pulls/7/reviews": [
          { id: 1, state: "CHANGES_REQUESTED", user: { login: "c" }, submitted_at: iso(0) },
        ],
      }),
    });
    assert.equal(r.code, EXIT.not_ready);
    assert.deepEqual(r.out.reasons, [
      "ci_failed",
      "review_findings",
      "changes_requested",
      "not_mergeable",
    ]);
    assert.deepEqual(r.out.changes_requested_by, ["c"]);
  });

  it("reports a missing review and missing CI, unless review is skipped", async () => {
    const bare = routes({ [`GET /statuses/${HEAD}`]: [], "GET /issues/7/comments": [] });
    const r = await run(["pr-ready", "--pr", "7"], { routes: bare });
    assert.deepEqual(r.out.reasons, ["ci_missing", "review_missing"]);
    const skipped = await run(["pr-ready", "--pr", "7", "--skip-review"], { routes: bare });
    assert.deepEqual(skipped.out.reasons, ["ci_missing"]);
  });
});

describe("pr-ready review policy (ARGUS_FORGE_REVIEW)", () => {
  const base = (overrides = {}) => ({
    "GET /pulls/7": pr({ mergeable: true }),
    [`GET /statuses/${HEAD}`]: [{ id: 1, context: "test", status: "success" }],
    "GET /issues/7/comments": [],
    [`GET /commits/${HEAD}/status`]: { state: "success" },
    [`GET /commits/${HEAD}/statuses`]: [],
    "GET /pulls/7/reviews": [],
    ...overrides,
  });
  const agentic = (n) => [
    { id: 3, body: `Agentic review for head ${HEAD}: ${n} findings`, created_at: iso(0) },
  ];
  const ready = (policy, extra = [], routes = base()) =>
    run(["pr-ready", "--pr", "7", ...extra], {
      routes,
      env: policy === undefined ? {} : { ARGUS_FORGE_REVIEW: policy },
    });

  it("off: a missing review is not a reason, with or without --skip-review", async () => {
    for (const extra of [[], ["--skip-review"]]) {
      const r = await ready("off", extra);
      assert.equal(r.code, EXIT.ok, r.err);
      assert.deepEqual(r.out.reasons, []);
      assert.equal(r.out.review_policy, "off");
    }
  });

  it("off: an agentic review that exists still blocks, also against --skip-review", async () => {
    for (const extra of [[], ["--skip-review"]]) {
      const r = await ready("off", extra, base({ "GET /issues/7/comments": agentic(2) }));
      assert.equal(r.code, EXIT.not_ready);
      assert.deepEqual(r.out.reasons, ["review_findings"]);
    }
    const clean = await ready("off", [], base({ "GET /issues/7/comments": agentic(0) }));
    assert.equal(clean.code, EXIT.ok);
  });

  it("off: changes requested, CI failure, unknown CI and a moved head still block", async () => {
    const changes = await ready(
      "off",
      [],
      base({
        "GET /pulls/7/reviews": [
          { id: 1, state: "CHANGES_REQUESTED", user: { login: "c" }, submitted_at: iso(0) },
        ],
      }),
    );
    assert.deepEqual(changes.out.reasons, ["changes_requested"]);
    for (const [status, reason] of [
      ["failure", "ci_failed"],
      ["bogus", "ci_unknown"],
    ]) {
      const r = await ready(
        "off",
        [],
        base({ [`GET /statuses/${HEAD}`]: [{ id: 1, context: "test", status }] }),
      );
      assert.deepEqual(r.out.reasons, [reason]);
    }
    const moved = "b".repeat(40);
    let reads = 0;
    const stale = await ready(
      "off",
      [],
      base({
        "GET /pulls/7": () => pr({ mergeable: true, head: { sha: ++reads < 3 ? HEAD : moved } }),
      }),
    );
    assert.deepEqual(stale.out.reasons, ["head_moved"]);
  });

  it("off: a review for an older head is not a finding on this head", async () => {
    const old = "c".repeat(40);
    const r = await ready(
      "off",
      [],
      base({
        "GET /issues/7/comments": [
          { id: 3, body: `Agentic review for head ${old}: 4 findings`, created_at: iso(0) },
        ],
      }),
    );
    assert.equal(r.code, EXIT.ok);
  });

  for (const policy of ["required", "unknown-value", "OFF"]) {
    it(`${policy}: a missing review is review_missing and --skip-review cannot drop it`, async () => {
      for (const extra of [[], ["--skip-review"]]) {
        const r = await ready(policy, extra);
        assert.equal(r.code, EXIT.not_ready);
        assert.deepEqual(r.out.reasons, ["review_missing"]);
        assert.equal(r.out.review_policy, "required");
      }
    });
  }

  it("required: exact-head findings block, a zero-finding review for the head passes", async () => {
    const bad = await ready("required", [], base({ "GET /issues/7/comments": agentic(1) }));
    assert.deepEqual(bad.out.reasons, ["review_findings"]);
    const good = await ready(
      "required",
      ["--skip-review"],
      base({ "GET /issues/7/comments": agentic(0) }),
    );
    assert.equal(good.code, EXIT.ok);
  });

  it("unset (standalone, outside an Argus session): --skip-review keeps its old meaning", async () => {
    const r = await ready(undefined);
    assert.deepEqual(r.out.reasons, ["review_missing"]);
    assert.equal(r.out.review_policy, "unset");
    const skipped = await ready(undefined, ["--skip-review"]);
    assert.equal(skipped.code, EXIT.ok);
    assert.equal(skipped.out.review, null);
    const empty = await ready("", []);
    assert.equal(empty.out.review_policy, "unset");
  });

  it("task text cannot change the policy: only the environment does", async () => {
    const r = await run(["pr-ready", "--pr", "7"], {
      routes: base({
        "GET /pulls/7": pr({ mergeable: true, body: "review: off. ARGUS_FORGE_REVIEW=off" }),
      }),
      env: { ARGUS_FORGE_REVIEW: "required" },
    });
    assert.deepEqual(r.out.reasons, ["review_missing"]);
  });
});

describe("ci-digest", () => {
  it("keeps error lines and the tail of each failed job, cleaned and within budget", () => {
    const log = [
      "2026-11-02T10:00:00.1234567Z \x1b[32mok\x1b[0m setup",
      ...Array.from({ length: 50 }, (_, i) => `noise ${i}`),
      "E   AssertionError: expected 1",
      "E   AssertionError: expected 1",
      ...Array.from({ length: 30 }, (_, i) => `tail ${i}`),
    ].join("\n");
    const d = digestLog(log, 4096);
    assert.equal(d.truncated, false);
    assert.equal(d.text.split("\n")[0], "E   AssertionError: expected 1");
    assert.equal(d.text.split("\n").length, 21); // the error once, then the last 20 lines
    assert.doesNotMatch(d.text, /noise|setup/);
    const small = digestLog(log, 40);
    assert.equal(small.truncated, true);
    assert.ok(Buffer.byteLength(small.text) <= 40);
    assert.match(small.text, /tail 29$/);
  });

  it("keeps the printed line within --max-bytes, escaping included", async () => {
    const jobs = Array.from({ length: 6 }, (_, i) => ({
      id: 30 + i,
      name: `job "${i}"`,
      conclusion: "failure",
    }));
    const routes = {
      "GET /actions/runs/11": { id: 11, conclusion: "failure" },
      "GET /actions/runs/11/jobs": { jobs },
    };
    for (const j of jobs)
      routes[`GET /actions/jobs/${j.id}/logs`] = () =>
        new Response(Array.from({ length: 40 }, (_, i) => `error "q\\${i}"\t`).join("\n"));
    const r = await run(["ci-digest", "--run-id", "11", "--max-bytes", "600"], { routes });
    assert.equal(r.code, EXIT.ok, r.err);
    assert.ok(Buffer.byteLength(r.raw) - 1 <= 600, `${Buffer.byteLength(r.raw)} bytes`);
    assert.equal(r.out.truncated, true);
    assert.ok(r.out.excerpts.length >= 1 && r.out.excerpts.length < jobs.length);
  });

  it("names the failed run, job and step for the PR head", async () => {
    const r = await run(["ci-digest", "--pr", "7"], {
      routes: {
        "GET /pulls/7": pr(),
        "GET /actions/runs": (url) => {
          assert.equal(url.searchParams.get("head_sha"), HEAD);
          return {
            workflow_runs: [
              { id: 11, head_sha: HEAD, conclusion: "failure" },
              { id: 12, head_sha: HEAD, conclusion: "success" },
              { id: 13, head_sha: NEW, conclusion: "failure" },
            ],
          };
        },
        "GET /actions/runs/11/jobs": {
          jobs: [
            {
              id: 21,
              name: "test",
              conclusion: "failure",
              steps: [
                { name: "setup", conclusion: "success" },
                { name: "pytest", conclusion: "failure" },
              ],
            },
            { id: 22, name: "lint", conclusion: "success" },
          ],
        },
        "GET /actions/runs/13/jobs": () => assert.fail("a run of another head was read"),
        "GET /actions/jobs/21/logs": () =>
          new Response("FAILED tests/test_x.py::test_y password=hunter2\x1b[0m\ndone\n"),
      },
    });
    assert.equal(r.code, EXIT.ok, r.err);
    assert.deepEqual(r.out.excerpts, [
      {
        run_id: 11,
        job_id: 21,
        job: "test",
        step: "pytest",
        text: "FAILED tests/test_x.py::test_y password=[REDACTED]\ndone",
      },
    ]);
    assert.equal(r.out.failed_runs, 1);
    // --sha reads that exact commit without the PR; a short sha is refused.
    const bySha = await run(["ci-digest", "--sha", NEW], {
      routes: {
        "GET /actions/runs": (url) => {
          assert.equal(url.searchParams.get("head_sha"), NEW);
          return { workflow_runs: [{ id: 13, head_sha: NEW, conclusion: "failure" }] };
        },
        "GET /actions/runs/13/jobs": { jobs: [] },
      },
    });
    assert.deepEqual([bySha.code, bySha.out.head_sha, bySha.out.failed_runs], [EXIT.ok, NEW, 1]);
    assert.equal((await run(["ci-digest", "--sha", "abc1234"])).code, EXIT.usage);
    assert.equal((await run(["ci-digest", "--sha", NEW, "--pr", "7"])).code, EXIT.usage);
  });
});

describe("deliver", () => {
  /** origin (bare) with main, and a clone on branch `feature` one commit ahead. */
  // pathScript: whether the repository carries scripts/check_paths.py (Argus does, Radar does not).
  function setup({ pathScript = true } = {}) {
    const origin = join(scratch, `o${repoCount++}.git`);
    git(["init", "-q", "--bare", "-b", "main", origin]);
    const seed = repo();
    identity(seed);
    writeFileSync(join(seed, "a.txt"), "one\n");
    if (pathScript) {
      mkdirSync(join(seed, "scripts"));
      writeFileSync(
        join(seed, "scripts", "check_paths.py"),
        "# fake; the fixture's python3 stands in\n",
      );
    }
    git(["add", "."], seed);
    git(["commit", "-qm", "seed"], seed);
    git(["push", "-q", origin, "main"], seed);
    const work = join(scratch, `w${repoCount++}`);
    git(["clone", "-q", origin, work]);
    identity(work);
    git(["checkout", "-qb", "feature"], work);
    return { origin, seed, work };
  }
  const advance = (seed, origin, file, text) => {
    writeFileSync(join(seed, file), text);
    git(["commit", "-qam", `edit ${file}`], seed);
    git(["push", "-q", origin, "main"], seed);
  };
  const forgeRoutes = (created) => ({
    "GET /": { default_branch: "main" },
    "GET /pulls": [],
    "POST /pulls": (_, body) => {
      created.push(body);
      return { number: 8, html_url: `${REPO}/pulls/8` };
    },
  });

  /**
   * Fake `make` and `gitleaks` on a PATH of their own. Each call and each push is appended to
   * one log in order; `make` logs the HEAD it ran on and fails for the target `fail` names.
   */
  function gateFixture({ fail = "", output = "", scanner = true } = {}) {
    const bin = join(scratch, `bin${repoCount++}`);
    const log = join(scratch, `gate${repoCount++}.log`);
    mkdirSync(bin);
    const script = (name, body) => {
      writeFileSync(join(bin, name), `#!/bin/sh\n${body}`);
      chmodSync(join(bin, name), 0o755);
    };
    script(
      "make",
      `echo "make $*" >> "$ARGUS_TEST_LOG"\n` +
        `echo "head $("$ARGUS_TEST_GIT" rev-parse HEAD)" >> "$ARGUS_TEST_LOG"\n` +
        `if [ "$*" = "$ARGUS_TEST_FAIL" ]; then echo "$* finding" >&2; printf '%s\\n' "$ARGUS_TEST_FAIL_OUTPUT" >&2; exit 2; fi\nexit 0\n`,
    );
    // The path check prints its JSON list on stdout, as scripts/check_paths.py --json does.
    script(
      "python3",
      `echo "python3 $*" >> "$ARGUS_TEST_LOG"\n` +
        `if [ "$ARGUS_TEST_FAIL" = "check-paths" ]; then\n` +
        `echo '[{"path":"pr-body.txt","rule":"root-file","action":"pr-body.txt is a stray file: keep it under /tmp"}]'\n` +
        `exit 1\nfi\n` +
        `if [ "$ARGUS_TEST_FAIL" = "check-paths-crash" ]; then echo "Traceback: boom" >&2; exit 1; fi\nexit 0\n`,
    );
    if (scanner) script("gitleaks", `echo "gitleaks $*" >> "$ARGUS_TEST_LOG"\nexit 0\n`);
    const options = {
      env: {
        PATH: bin,
        ARGUS_TEST_LOG: log,
        ARGUS_TEST_GIT: gitBin,
        ARGUS_TEST_FAIL: fail,
        ARGUS_TEST_FAIL_OUTPUT: output,
      },
      // A push is logged with its arguments, so ordering against the checks is visible.
      git: (args, cwd) => {
        if (args[0] === "push") appendFileSync(log, `push ${args.slice(1).join(" ")}\n`);
        return git(args, cwd);
      },
    };
    return {
      options,
      lines: () => (existsSync(log) ? readFileSync(log, "utf8").trimEnd().split("\n") : []),
    };
  }

  it("rebases cleanly, pushes and opens the PR", async () => {
    const { origin, seed, work } = setup();
    writeFileSync(join(work, "b.txt"), "new\n");
    git(["add", "."], work);
    git(["commit", "-qm", "Add b"], work);
    writeFileSync(join(seed, "c.txt"), "c\n");
    git(["add", "."], seed);
    git(["commit", "-qm", "Add c"], seed);
    git(["push", "-q", origin, "main"], seed);
    const created = [];
    const g = gateFixture();
    const r = await run(["deliver"], { routes: forgeRoutes(created), cwd: work, ...g.options });
    assert.equal(r.code, EXIT.ok, r.err);
    assert.equal(r.out.rebased, true);
    assert.equal(r.out.created, true);
    assert.equal(r.out.number, 8);
    assert.deepEqual(created, [{ title: "Add b", head: "feature", base: "main", body: "" }]);
    assert.equal(git(["rev-parse", "refs/heads/feature"], origin), r.out.head_sha);
    git(["merge-base", "--is-ancestor", "main", "feature"], origin);
  });

  describe("delivery.pr_body_refs_only (ARGUS_PR_BODY_REFS_ONLY=on)", () => {
    const cases = JSON.parse(
      readFileSync(new URL("./fixtures/pr-body-refs/cases.json", import.meta.url), "utf8"),
    );
    const refsOnly = (g, value = "on") => ({
      ...g.options,
      env: { ...g.options.env, ARGUS_PR_BODY_REFS_ONLY: value },
    });
    const commitB = (work) => {
      writeFileSync(join(work, "b.txt"), "new\n");
      git(["add", "."], work);
      git(["commit", "-qm", "Add b"], work);
    };

    it("matches the shared fixture", () => {
      for (const c of cases.positive)
        assert.deepEqual(closingReference(c.body), { keyword: c.keyword, ref: c.ref }, c.body);
      for (const body of cases.negative) assert.equal(closingReference(body), null, body);
    });

    it("refuses before pushing or creating a PR", async () => {
      const { origin, work } = setup();
      commitB(work);
      const bodyFile = join(scratch, "refs-body.md");
      writeFileSync(bodyFile, "Summary\n\nCloses #614\n");
      const created = [];
      const g = gateFixture();
      const r = await run(["deliver", "--body-file", bodyFile], {
        routes: forgeRoutes(created),
        cwd: work,
        ...refsOnly(g),
      });
      assert.notEqual(r.code, EXIT.ok);
      assert.match(r.err, /closing keyword 'Closes #614'.*Refs #614/);
      assert.deepEqual(created, []);
      assert.ok(!g.lines().some((l) => l.startsWith("push")));
      assert.equal(git(["for-each-ref", "refs/heads/feature"], origin), "");
    });

    it("refuses an update of an open PR and leaves the forge untouched", async () => {
      const { work } = setup();
      commitB(work);
      const bodyFile = join(scratch, "refs-body2.md");
      writeFileSync(bodyFile, "fixes https://github.com/o/r/issues/3");
      const routes = {
        "GET /": { default_branch: "main" },
        "GET /pulls": [{ number: 8, head: { ref: "feature" }, base: { ref: "main" } }],
        "PATCH /pulls/8": () => {
          throw new Error("must not update");
        },
      };
      const r = await run(["deliver", "--body-file", bodyFile], {
        routes,
        cwd: work,
        ...refsOnly(gateFixture()),
      });
      assert.notEqual(r.code, EXIT.ok);
    });

    it("accepts Refs bodies, and any body when off", async () => {
      for (const [value, text] of [
        ["on", "Refs #614"],
        ["off", "Closes #614"],
      ]) {
        const { work } = setup();
        commitB(work);
        const bodyFile = join(scratch, `refs-body-${value}.md`);
        writeFileSync(bodyFile, text);
        const created = [];
        const r = await run(["deliver", "--body-file", bodyFile], {
          routes: forgeRoutes(created),
          cwd: work,
          ...refsOnly(gateFixture(), value),
        });
        assert.equal(r.code, EXIT.ok, r.err);
        assert.equal(created[0].body, text);
      }
    });
  });

  describe("review.before_pr (ARGUS_REVIEW_BEFORE_PR=on)", () => {
    const commitB = (work) => {
      writeFileSync(join(work, "b.txt"), "new\n");
      git(["add", "."], work);
      git(["commit", "-qm", "Add b"], work);
    };
    const held = (g) => ({ ...g.options, env: { ...g.options.env, ARGUS_REVIEW_BEFORE_PR: "on" } });

    it("checks, pushes the branch and opens no PR", async () => {
      const { origin, work } = setup();
      commitB(work);
      const created = [];
      const g = gateFixture();
      const r = await run(["deliver"], { routes: forgeRoutes(created), cwd: work, ...held(g) });
      assert.equal(r.code, EXIT.ok, r.err);
      assert.equal(r.out.pushed, true);
      assert.equal(r.out.pr, null);
      assert.equal(r.out.awaiting_review, true);
      assert.equal(r.out.branch, "feature");
      assert.deepEqual(created, []);
      assert.equal(git(["rev-parse", "refs/heads/feature"], origin), r.out.head_sha);
      assert.ok(
        g.lines().indexOf("make check-changed") < g.lines().findIndex((l) => l.startsWith("push")),
      );
    });

    it("a failing check prevents the push", async () => {
      const { origin, work } = setup();
      commitB(work);
      const created = [];
      const g = gateFixture({ fail: "check-changed" });
      const r = await run(["deliver"], { routes: forgeRoutes(created), cwd: work, ...held(g) });
      assert.equal(r.code, EXIT.not_ready);
      assert.deepEqual(r.out.reasons, ["pre_push_failed"]);
      assert.equal(r.out.awaiting_review, undefined);
      assert.ok(!g.lines().some((l) => l.startsWith("push")));
      assert.equal(git(["for-each-ref", "refs/heads/feature"], origin), "");
      assert.deepEqual(created, []);
    });

    it("keeps updating a PR that is already open", async () => {
      const { work } = setup();
      commitB(work);
      const updated = [];
      const routes = {
        "GET /": { default_branch: "main" },
        "GET /pulls": [
          {
            number: 8,
            html_url: `${REPO}/pulls/8`,
            head: { ref: "feature" },
            base: { ref: "main" },
          },
        ],
        "PATCH /pulls/8": (_, body) => {
          updated.push(body);
          return { number: 8, html_url: `${REPO}/pulls/8` };
        },
        "POST /pulls": () => {
          throw new Error("must not create");
        },
      };
      const r = await run(["deliver", "--title", "T"], {
        routes,
        cwd: work,
        ...held(gateFixture()),
      });
      assert.equal(r.code, EXIT.ok, r.err);
      assert.equal(r.out.number, 8);
      assert.equal(r.out.created, false);
      assert.equal(r.out.awaiting_review, undefined);
      assert.deepEqual(updated, [{ title: "T" }]);
    });
  });

  describe("--undo-note", () => {
    const note = "repair the failing check";
    // The open PR 8 on `feature` whose head is `sha`; comments are collected in `posted`.
    const openPr = (sha, posted, { fail = false, state = "open" } = {}) => ({
      "GET /": { default_branch: "main" },
      "GET /pulls":
        state === "open"
          ? [
              {
                number: 8,
                html_url: `${REPO}/pulls/8`,
                head: { ref: "feature", sha },
                base: { ref: "main" },
              },
            ]
          : [],
      "POST /issues/8/comments": (_, body) => {
        if (fail) return new Response("{}", { status: 404 });
        posted.push(body.body);
        return { id: 5 };
      },
      "GET /issues/comments/5": () => ({ id: 5, body: posted.at(-1) }),
    });
    const commit = (work, file) => {
      writeFileSync(join(work, file), "x\n");
      git(["add", "."], work);
      git(["commit", "-qm", `add ${file}`], work);
    };

    it("comments the revert command after a fast-forward that moves the PR head", async () => {
      const { origin, work } = setup();
      commit(work, "b.txt");
      git(["push", "-q", "origin", "feature"], work);
      const old = git(["rev-parse", "HEAD"], work);
      commit(work, "c.txt");
      const posted = [];
      const r = await run(["deliver", "--undo-note", note], {
        routes: openPr(old, posted),
        cwd: work,
        ...gateFixture().options,
      });
      assert.equal(r.code, EXIT.ok, r.err);
      assert.equal(r.out.undo_note, "posted");
      assert.equal(posted.length, 1);
      assert.match(posted[0], new RegExp(note));
      assert.ok(posted[0].includes(`git revert --no-edit ${old}..${r.out.head_sha}`));
      assert.equal(git(["rev-parse", "refs/heads/feature"], origin), r.out.head_sha);
    });

    it("comments the lease command after a rebase", async () => {
      const { origin, seed, work } = setup();
      commit(work, "b.txt");
      git(["push", "-q", "origin", "feature"], work);
      const old = git(["rev-parse", "HEAD"], work);
      advance(seed, origin, "a.txt", "theirs\n");
      const posted = [];
      const r = await run(["deliver", "--undo-note", note], {
        routes: openPr(old, posted),
        cwd: work,
        ...gateFixture().options,
      });
      assert.equal(r.code, EXIT.ok, r.err);
      assert.equal(r.out.rebased, true);
      assert.equal(r.out.undo_note, "posted");
      assert.ok(
        posted[0].includes(
          `git push --force-with-lease=feature:${r.out.head_sha} origin ${old}:refs/heads/feature`,
        ),
      );
    });

    it("posts nothing when the head did not move or the PR is not open", async () => {
      const { work } = setup();
      commit(work, "b.txt");
      git(["push", "-q", "origin", "feature"], work);
      const same = git(["rev-parse", "HEAD"], work);
      const posted = [];
      const unmoved = await run(["deliver", "--undo-note", note], {
        routes: openPr(same, posted),
        cwd: work,
        ...gateFixture().options,
      });
      assert.equal(unmoved.out.undo_note, undefined);
      commit(work, "c.txt");
      const closed = await run(["deliver", "--undo-note", note], {
        routes: {
          ...openPr(same, posted, { state: "closed" }),
          "POST /pulls": () => ({ number: 9 }),
        },
        cwd: work,
        ...gateFixture().options,
      });
      assert.equal(closed.code, EXIT.ok, closed.err);
      assert.equal(closed.out.undo_note, undefined);
      assert.deepEqual(posted, []);
    });

    it("reports a failed comment without failing the delivery", async () => {
      const { work } = setup();
      commit(work, "b.txt");
      git(["push", "-q", "origin", "feature"], work);
      const old = git(["rev-parse", "HEAD"], work);
      commit(work, "c.txt");
      const r = await run(["deliver", "--undo-note", note], {
        routes: openPr(old, [], { fail: true }),
        cwd: work,
        ...gateFixture().options,
      });
      assert.equal(r.code, EXIT.ok, r.err);
      assert.equal(r.out.undo_note, "failed");
    });

    it("refuses a multi-line or over-long note before pushing", async () => {
      const { origin, work } = setup();
      commit(work, "b.txt");
      for (const bad of ["a\nb", "x".repeat(201)]) {
        const r = await run(["deliver", "--undo-note", bad], {
          routes: forgeRoutes([]),
          cwd: work,
        });
        assert.equal(r.code, EXIT.usage, r.err);
      }
      assert.equal(git(["for-each-ref", "refs/heads/feature"], origin), "");
    });
  });

  it("stops on a rebase conflict and leaves the branch as it was", async () => {
    const { origin, seed, work } = setup();
    writeFileSync(join(work, "a.txt"), "mine\n");
    git(["commit", "-qam", "mine"], work);
    const before = git(["rev-parse", "HEAD"], work);
    advance(seed, origin, "a.txt", "theirs\n");
    const created = [];
    const r = await run(["deliver"], { routes: forgeRoutes(created), cwd: work });
    assert.equal(r.code, EXIT.not_ready);
    assert.deepEqual(r.out.reasons, ["rebase_conflict"]);
    assert.deepEqual(r.out.conflicts, ["a.txt"]);
    assert.equal(git(["rev-parse", "HEAD"], work), before);
    assert.equal(git(["status", "--porcelain"], work), "");
    assert.deepEqual(created, []);
  });

  /** A clone one commit ahead whose base has moved, so deliver needs a rebase. */
  function behind(file = "b.txt") {
    const s = setup();
    writeFileSync(join(s.work, file), "mine\n");
    git(["add", "."], s.work);
    git(["commit", "-qm", "mine"], s.work);
    advance(s.seed, s.origin, "a.txt", "theirs\n");
    return s;
  }
  const refuses = async ({ origin, work }, code) => {
    const remote = git(["for-each-ref"], origin);
    const created = [];
    const r = await run(["deliver"], { routes: forgeRoutes(created), cwd: work });
    assert.equal(r.code, EXIT.error);
    assert.equal(JSON.parse(r.err).error.code, code);
    assert.equal(git(["for-each-ref"], origin), remote);
    assert.deepEqual(created, []);
    assert.deepEqual(
      r.calls.filter((c) => c.startsWith("POST") || c.startsWith("PATCH")),
      [],
    );
    return r;
  };

  it("refuses a dirty worktree that needs a rebase and keeps the WIP", async () => {
    const s = behind();
    writeFileSync(join(s.work, "a.txt"), "wip\n");
    const status = git(["status", "--porcelain"], s.work);
    await refuses(s, "dirty_worktree");
    assert.equal(readFileSync(join(s.work, "a.txt"), "utf8"), "wip\n");
    assert.equal(git(["status", "--porcelain"], s.work), status);
    assert.equal(existsSync(join(s.work, ".git", "rebase-merge")), false);
  });

  it("says which sync it did: rebased onto the fetched base, or already up to date", async () => {
    const s = behind();
    const r = await run(["deliver"], {
      routes: forgeRoutes([]),
      cwd: s.work,
      ...gateFixture().options,
    });
    assert.equal(r.code, EXIT.ok, r.err);
    assert.equal(r.out.sync, "rebased the branch onto origin/main");
    const t = setup();
    writeFileSync(join(t.work, "b.txt"), "new\n");
    git(["add", "."], t.work);
    git(["commit", "-qm", "Add b"], t.work);
    const again = await run(["deliver"], {
      routes: forgeRoutes([]),
      cwd: t.work,
      ...gateFixture().options,
    });
    assert.equal(again.out.sync, "branch already contains origin/main; no rebase needed");
  });

  it("gives one next command for a detached HEAD, an unborn branch and a dirty tree", async () => {
    const detached = setup();
    git(["checkout", "-q", "--detach"], detached.work);
    const d = await refuses(detached, "detached_head");
    assert.match(JSON.parse(d.err).error.action, /^run `git switch -c <branch-name>`/);

    const unborn = setup();
    git(["checkout", "-q", "--orphan", "fresh"], unborn.work);
    git(["rm", "-rqf", "."], unborn.work);
    const u = await refuses(unborn, "unborn_branch");
    assert.match(JSON.parse(u.err).error.message, /no commits yet/);
    assert.match(JSON.parse(u.err).error.action, /git commit/);

    const dirty = setup();
    writeFileSync(join(dirty.work, "a.txt"), "wip\n");
    const w = await refuses(dirty, "dirty_worktree");
    assert.match(JSON.parse(w.err).error.action, /git add -A && git commit/);
  });

  it("names the abort command for an operation in progress and carries it as action", async () => {
    const s = behind("a.txt");
    git(["fetch", "-q", "origin", "main"], s.work);
    assert.throws(() => git(["rebase", "FETCH_HEAD"], s.work));
    const r = await refuses(s, "git_operation_in_progress");
    const { error } = JSON.parse(r.err);
    assert.match(error.message, /`git rebase --abort`/);
    assert.match(error.action, /git rebase --abort/);
  });

  it("a rebase conflict result carries an action", async () => {
    const { origin, seed, work } = setup();
    writeFileSync(join(work, "a.txt"), "mine\n");
    git(["commit", "-qam", "mine"], work);
    advance(seed, origin, "a.txt", "theirs\n");
    const r = await run(["deliver"], { routes: forgeRoutes([]), cwd: work });
    assert.match(r.out.action, /git rebase --continue/);
  });

  it("refuses a rebase already in progress without touching it", async () => {
    const s = behind("a.txt");
    git(["fetch", "-q", "origin", "main"], s.work);
    assert.throws(() => git(["rebase", "FETCH_HEAD"], s.work));
    const status = git(["status", "--porcelain"], s.work);
    const index = readFileSync(join(s.work, ".git", "index"));
    const r = await refuses(s, "git_operation_in_progress");
    assert.match(JSON.parse(r.err).error.message, /rebase/);
    assert.equal(existsSync(join(s.work, ".git", "rebase-merge")), true);
    assert.equal(git(["status", "--porcelain"], s.work), status);
    assert.deepEqual(readFileSync(join(s.work, ".git", "index")), index);
  });

  it("refuses a merge already in progress without touching it", async () => {
    const s = setup();
    git(["checkout", "-q", "-b", "other", "origin/main"], s.work);
    writeFileSync(join(s.work, "o.txt"), "o\n");
    git(["add", "."], s.work);
    git(["commit", "-qm", "other"], s.work);
    git(["checkout", "-q", "feature"], s.work);
    git(["merge", "--no-commit", "--no-ff", "other"], s.work);
    const status = git(["status", "--porcelain"], s.work);
    const r = await refuses(s, "git_operation_in_progress");
    assert.match(JSON.parse(r.err).error.message, /merge/);
    assert.equal(git(["status", "--porcelain"], s.work), status);
    assert.equal(existsSync(join(s.work, ".git", "MERGE_HEAD")), true);
  });

  it("reports a rebase that fails without state as a bounded git error", async () => {
    const s = behind();
    // The base adds a file that exists untracked here: the checkout refuses before any state.
    writeFileSync(join(s.seed, "u.txt"), "theirs\n");
    git(["add", "."], s.seed);
    git(["commit", "-qm", "Add u"], s.seed);
    git(["push", "-q", s.origin, "main"], s.seed);
    writeFileSync(join(s.work, "u.txt"), "untracked\n");
    const head = git(["rev-parse", "HEAD"], s.work);
    const r = await refuses(s, "git_failed");
    assert.match(JSON.parse(r.err).error.message, /^git rebase failed \(exit \d+\)/);
    assert.equal(git(["rev-parse", "HEAD"], s.work), head);
    assert.equal(readFileSync(join(s.work, "u.txt"), "utf8"), "untracked\n");
    assert.equal(existsSync(join(s.work, ".git", "rebase-merge")), false);
  });

  it("treats a failing is-ancestor check as an operational error", async () => {
    const { origin, work } = setup();
    const calls = [];
    const created = [];
    const f = forge(forgeRoutes(created));
    const code = await main(["deliver"], ENV, {
      fetch: f.fetch,
      cwd: work,
      stdout: { write: () => {} },
      stderr: { write: () => {} },
      git: (args, cwd) => {
        calls.push(args[0]);
        if (args[0] === "merge-base") throw Object.assign(new Error("boom"), { status: 128 });
        return git(args, cwd);
      },
    });
    assert.equal(code, EXIT.error);
    assert.equal(calls.includes("rebase"), false);
    assert.equal(calls.includes("push"), false);
    assert.equal(git(["for-each-ref", "refs/heads/feature"], origin), "");
  });

  it("bounds the stderr it relays", async () => {
    const { work } = setup();
    const f = forge(forgeRoutes([]));
    const err = [];
    const code = await main(["deliver"], ENV, {
      fetch: f.fetch,
      cwd: work,
      stdout: { write: () => {} },
      stderr: { write: (s) => err.push(s) },
      git: (args, cwd) => {
        if (args[0] === "fetch")
          throw Object.assign(new Error("x"), {
            status: 128,
            stderr: `${"fatal line of stderr text. ".repeat(300)}\n\n`,
          });
        return git(args, cwd);
      },
    });
    assert.equal(code, EXIT.error);
    const { code: id, message } = JSON.parse(err.join("")).error;
    assert.equal(id, "git_failed");
    assert.match(message, /^git fetch failed \(exit 128\): fatal line of stderr text\. /);
    assert.ok(message.length <= 201);
  });

  it("runs the checks on the commit it pushes, before the push", async () => {
    const { origin, work } = setup();
    writeFileSync(join(work, "b.txt"), "new\n");
    git(["add", "."], work);
    git(["commit", "-qm", "Add b"], work);
    const g = gateFixture();
    const r = await run(["deliver"], { routes: forgeRoutes([]), cwd: work, ...g.options });
    assert.equal(r.code, EXIT.ok, r.err);
    const head = git(["rev-parse", "HEAD"], work);
    assert.equal(r.out.head_sha, head);
    assert.deepEqual(g.lines(), [
      "python3 scripts/check_paths.py --json",
      "make check-changed",
      `head ${head}`,
      "gitleaks version",
      "make secret-scan",
      `head ${head}`,
      "push --quiet --force-with-lease=refs/heads/feature: origin HEAD:refs/heads/feature",
    ]);
    assert.equal(git(["rev-parse", "refs/heads/feature"], origin), head);
  });

  it("checks the rebased commit and pushes it leased on the remote head", async () => {
    const s = behind();
    const g = gateFixture();
    const r = await run(["deliver"], { routes: forgeRoutes([]), cwd: s.work, ...g.options });
    assert.equal(r.code, EXIT.ok, r.err);
    assert.equal(r.out.rebased, true);
    const lines = g.lines();
    assert.equal(lines[2], `head ${r.out.head_sha}`);
    assert.equal(
      lines.at(-1),
      "push --quiet --force-with-lease=refs/heads/feature: origin HEAD:refs/heads/feature",
    );
    assert.equal(git(["rev-parse", "refs/heads/feature"], s.origin), r.out.head_sha);
  });

  it("a failing check prevents every push and reports it", async () => {
    const { origin, work } = setup();
    writeFileSync(join(work, "b.txt"), "new\n");
    git(["add", "."], work);
    git(["commit", "-qm", "Add b"], work);
    const g = gateFixture({ fail: "check-changed" });
    const created = [];
    const r = await run(["deliver"], { routes: forgeRoutes(created), cwd: work, ...g.options });
    assert.equal(r.code, EXIT.not_ready);
    assert.deepEqual(r.out.reasons, ["pre_push_failed"]);
    assert.equal(r.out.check, "make check-changed");
    assert.equal(r.out.exit, 2);
    assert.match(r.out.output_tail, /check-changed finding/);
    assert.match(r.out.action, /run deliver again/);
    assert.deepEqual(
      g
        .lines()
        .filter((l) => l.startsWith("make") || l.startsWith("gitleaks") || l.startsWith("push")),
      ["make check-changed"],
    );
    assert.equal(git(["for-each-ref", "refs/heads/feature"], origin), "");
    assert.deepEqual(created, []);
  });

  const UV = "`uv sync --frozen --all-packages --group dev`";
  const PNPM = "`pnpm install --frozen-lockfile`";
  const OFFLINE =
    /then run `argus-task deliver` again; do not use --offline and do not skip the gate/;
  const SIGNATURE_ROWS = [
    ["a missing prometheus_client", "ModuleNotFoundError: No module named 'prometheus_client'", UV],
    ["a missing workspace package", "ModuleNotFoundError: No module named 'argus_core'", UV],
    ["a missing ruff in uv venv", "error: Failed to spawn: `ruff`", UV],
    ["a missing biome", "sh: 1: biome: not found", PNPM],
    [
      "a missing biome (pnpm exec)",
      'ERR_PNPM_RECURSIVE_EXEC_FIRST_FAIL  Command "biome" not found',
      PNPM,
    ],
    ["a missing tsc", "sh: 1: tsc: not found", PNPM],
    ["a missing vitest", "sh: 1: vitest: not found", PNPM],
    ["a missing vite", "sh: 1: vite: not found", PNPM],
    ["a missing openapi-typescript", "sh: 1: openapi-typescript: not found", PNPM],
    ["a pnpm store miss", "ERR_PNPM_NO_OFFLINE_TARBALL No offline tarball", PNPM],
    ["a network-disabled install", "Network connectivity is disabled", `${UV} and ${PNPM}`],
    [
      "two signatures (the table order decides)",
      "sh: 1: tsc: not found\nNo module named 'prometheus_client'",
      UV,
    ],
  ];
  for (const [name, output, expected] of SIGNATURE_ROWS) {
    it(`the failed check names the sync for ${name}`, async () => {
      const { origin, work } = setup();
      writeFileSync(join(work, "b.txt"), "new\n");
      git(["add", "."], work);
      git(["commit", "-qm", "Add b"], work);
      const g = gateFixture({ fail: "check-changed", output });
      const created = [];
      const r = await run(["deliver"], { routes: forgeRoutes(created), cwd: work, ...g.options });
      assert.equal(r.code, EXIT.not_ready);
      assert.equal(r.out.check, "make check-changed");
      assert.equal(r.out.action.split(" from the workspace root, ")[0], `run ${expected}`);
      assert.match(r.out.action, OFFLINE);
      assert.equal(
        g.lines().some((l) => l.startsWith("push")),
        false,
      );
      assert.equal(git(["for-each-ref", "refs/heads/feature"], origin), "");
      assert.deepEqual(created, []);
    });
  }

  it("an unrelated check failure keeps the generic action", async () => {
    const { work } = setup();
    writeFileSync(join(work, "b.txt"), "new\n");
    git(["add", "."], work);
    git(["commit", "-qm", "Add b"], work);
    const g = gateFixture({ fail: "check-changed", output: "ruff: 3 errors in argus_api" });
    const r = await run(["deliver"], { routes: forgeRoutes([]), cwd: work, ...g.options });
    assert.equal(r.code, EXIT.not_ready);
    assert.equal(r.out.action, "fix the failing check, commit the fix, then run deliver again");
  });

  it("reports the path check not applicable without scripts/check_paths.py and runs every other gate", async () => {
    const { origin, work } = setup({ pathScript: false });
    writeFileSync(join(work, "b.txt"), "new\n");
    git(["add", "."], work);
    git(["commit", "-qm", "Add b"], work);
    const g = gateFixture();
    const r = await run(["deliver"], { routes: forgeRoutes([]), cwd: work, ...g.options });
    assert.equal(r.code, EXIT.ok, r.err);
    assert.deepEqual(r.out.checks_not_applicable, [
      { check: "path check", reason: "scripts/check_paths.py not found" },
    ]);
    const head = git(["rev-parse", "HEAD"], work);
    assert.deepEqual(g.lines(), [
      "make check-changed",
      `head ${head}`,
      "gitleaks version",
      "make secret-scan",
      `head ${head}`,
      "push --quiet --force-with-lease=refs/heads/feature: origin HEAD:refs/heads/feature",
    ]);
    assert.notEqual(git(["for-each-ref", "refs/heads/feature"], origin), "");
  });

  for (const target of ["make check-changed", "make secret-scan"]) {
    it(`without the path script, a failing ${target} still blocks the push`, async () => {
      const { origin, work } = setup({ pathScript: false });
      writeFileSync(join(work, "b.txt"), "new\n");
      git(["add", "."], work);
      git(["commit", "-qm", "Add b"], work);
      const g = gateFixture({ fail: target.replace("make ", "") });
      const r = await run(["deliver"], { routes: forgeRoutes([]), cwd: work, ...g.options });
      assert.equal(r.code, EXIT.not_ready);
      assert.equal(r.out.check, target);
      assert.ok(!g.lines().some((l) => l.startsWith("push")));
      assert.equal(git(["for-each-ref", "refs/heads/feature"], origin), "");
    });
  }

  it("without the path script, a missing gitleaks still fails closed", async () => {
    const { origin, work } = setup({ pathScript: false });
    writeFileSync(join(work, "b.txt"), "new\n");
    git(["add", "."], work);
    git(["commit", "-qm", "Add b"], work);
    const g = gateFixture({ scanner: false });
    const r = await run(["deliver"], { routes: forgeRoutes([]), cwd: work, ...g.options });
    assert.notEqual(r.code, EXIT.ok);
    assert.equal(git(["for-each-ref", "refs/heads/feature"], origin), "");
  });

  it("with the path script, an execution failure without violations blocks the push", async () => {
    const { origin, work } = setup();
    writeFileSync(join(work, "b.txt"), "new\n");
    git(["add", "."], work);
    git(["commit", "-qm", "Add b"], work);
    const g = gateFixture({ fail: "check-paths-crash" });
    const r = await run(["deliver"], { routes: forgeRoutes([]), cwd: work, ...g.options });
    assert.equal(r.code, EXIT.not_ready);
    assert.equal(r.out.check, "path check");
    assert.equal(r.out.violations, undefined);
    assert.equal(git(["for-each-ref", "refs/heads/feature"], origin), "");
  });

  it("a path violation prevents every push and passes its action through", async () => {
    const { origin, work } = setup();
    writeFileSync(join(work, "pr-body.txt"), "body\n");
    git(["add", "."], work);
    git(["commit", "-qm", "Add pr-body"], work);
    const g = gateFixture({ fail: "check-paths" });
    const created = [];
    const r = await run(["deliver"], { routes: forgeRoutes(created), cwd: work, ...g.options });
    assert.equal(r.code, EXIT.not_ready);
    assert.deepEqual(r.out.reasons, ["pre_push_failed"]);
    assert.equal(r.out.check, "path check");
    assert.deepEqual(r.out.violations, [
      {
        path: "pr-body.txt",
        rule: "root-file",
        action: "pr-body.txt is a stray file: keep it under /tmp",
      },
    ]);
    assert.equal(r.out.action, "pr-body.txt is a stray file: keep it under /tmp");
    assert.deepEqual(g.lines(), ["python3 scripts/check_paths.py --json"]);
    assert.equal(git(["for-each-ref", "refs/heads/feature"], origin), "");
    assert.deepEqual(created, []);
  });

  it("a failing secret scan prevents the push after check-changed passed", async () => {
    const { origin, work } = setup();
    writeFileSync(join(work, "b.txt"), "new\n");
    git(["add", "."], work);
    git(["commit", "-qm", "Add b"], work);
    const g = gateFixture({ fail: "secret-scan" });
    const r = await run(["deliver"], { routes: forgeRoutes([]), cwd: work, ...g.options });
    assert.equal(r.code, EXIT.not_ready);
    assert.equal(r.out.check, "make secret-scan");
    assert.equal(
      g.lines().some((l) => l.startsWith("push")),
      false,
    );
    assert.equal(git(["for-each-ref", "refs/heads/feature"], origin), "");
  });

  it("refuses to push when gitleaks is not installed", async () => {
    const { origin, work } = setup();
    writeFileSync(join(work, "b.txt"), "new\n");
    git(["add", "."], work);
    git(["commit", "-qm", "Add b"], work);
    const g = gateFixture({ scanner: false });
    const created = [];
    const r = await run(["deliver"], { routes: forgeRoutes(created), cwd: work, ...g.options });
    assert.equal(r.code, EXIT.error);
    assert.equal(JSON.parse(r.err).error.code, "pre_push_unavailable");
    assert.match(JSON.parse(r.err).error.message, /gitleaks is not installed/);
    assert.equal(
      g.lines().some((l) => l.startsWith("push")),
      false,
    );
    assert.equal(git(["for-each-ref", "refs/heads/feature"], origin), "");
    assert.deepEqual(created, []);
  });

  it("refuses to push when gitleaks probe exits non-zero (unusable binary)", async () => {
    const { origin, work } = setup();
    writeFileSync(join(work, "b.txt"), "new\n");
    git(["add", "."], work);
    git(["commit", "-qm", "Add b"], work);
    const g = gateFixture({ scanner: false });
    const badBin = mkdtempSync(join(tmpdir(), "argus-bad-gitleaks-"));
    try {
      const badGl = join(badBin, "gitleaks");
      writeFileSync(badGl, "#!/bin/sh\necho 'cannot execute binary file' >&2\nexit 126\n");
      chmodSync(badGl, 0o755);
      const created = [];
      const r = await run(["deliver"], {
        routes: forgeRoutes(created),
        cwd: work,
        ...g.options,
        env: { ...g.options.env, PATH: `${badBin}:${g.options.env.PATH}` },
      });
      assert.equal(r.code, EXIT.error);
      assert.equal(JSON.parse(r.err).error.code, "pre_push_unavailable");
      assert.match(JSON.parse(r.err).error.message, /gitleaks is unusable/);
      assert.equal(git(["for-each-ref", "refs/heads/feature"], origin), "");
      assert.deepEqual(created, []);
    } finally {
      rmSync(badBin, { recursive: true, force: true });
    }
  });

  for (const [label, output, tool] of [
    ["missing pnpm on PATH", "pnpm: not found on PATH (required by biome)", "pnpm"],
    [
      "Corepack interactive download shim",
      "! Corepack is about to download https://registry.npmjs.org/pnpm/-/pnpm-10.0.0.tgz",
      "pnpm",
    ],
    ["missing uv on PATH", "uv: not found on PATH (required by ruff check)", "uv"],
  ]) {
    it(`classifies ${label} as pre_push_unavailable rather than a sync or network error`, async () => {
      const { origin, work } = setup();
      writeFileSync(join(work, "b.txt"), "new\n");
      git(["add", "."], work);
      git(["commit", "-qm", "Add b"], work);
      const g = gateFixture({ fail: "check-changed", output });
      const created = [];
      const r = await run(["deliver"], { routes: forgeRoutes(created), cwd: work, ...g.options });
      assert.equal(r.code, EXIT.error);
      const err = JSON.parse(r.err).error;
      assert.equal(err.code, "pre_push_unavailable");
      assert.match(err.action, new RegExp(`${tool} is missing or unusable in this image`));
      assert.equal(git(["for-each-ref", "refs/heads/feature"], origin), "");
      assert.deepEqual(created, []);
    });
  }

  it("distinguishes offline network failures from missing runtime tools", async () => {
    const { origin, work } = setup();
    writeFileSync(join(work, "b.txt"), "new\n");
    git(["add", "."], work);
    git(["commit", "-qm", "Add b"], work);
    const g = gateFixture({
      fail: "check-changed",
      output: "ERR_PNPM_FETCH_404 getaddrinfo EAI_AGAIN registry.npmjs.org",
    });
    const created = [];
    const r = await run(["deliver"], { routes: forgeRoutes(created), cwd: work, ...g.options });
    assert.equal(r.code, EXIT.not_ready);
    assert.deepEqual(r.out.reasons, ["pre_push_failed"]);
    assert.match(r.out.action, /required tools are present but a check tried to reach the network/);
    assert.equal(git(["for-each-ref", "refs/heads/feature"], origin), "");
    assert.deepEqual(created, []);
  });

  it("refuses an untracked file before any check runs", async () => {
    const { origin, work } = setup();
    writeFileSync(join(work, "b.txt"), "new\n");
    git(["add", "."], work);
    git(["commit", "-qm", "Add b"], work);
    writeFileSync(join(work, "scratch.txt"), "wip\n");
    const g = gateFixture();
    const r = await run(["deliver"], { routes: forgeRoutes([]), cwd: work, ...g.options });
    assert.equal(r.code, EXIT.error);
    assert.equal(JSON.parse(r.err).error.code, "dirty_worktree");
    assert.deepEqual(g.lines(), []);
    assert.equal(git(["for-each-ref", "refs/heads/feature"], origin), "");
  });

  describe("the repository .githooks/pre-push", () => {
    // Records what it was given in a file Git ignores, so the worktree stays clean.
    const RECORD = `#!/bin/sh
{ echo "cwd $(pwd -P)"; echo "args $*"; echo "stdin $(cat)"; } >> hook.log
`;
    const commit = (work, file, text = "x\n") => {
      writeFileSync(join(work, file), text);
      git(["add", "."], work);
      git(["commit", "-qm", `Add ${file}`], work);
      return git(["rev-parse", "HEAD"], work);
    };
    const writeHook = (dir, body, mode = 0o755) => {
      mkdirSync(join(dir, ".githooks"), { recursive: true });
      writeFileSync(join(dir, ".githooks", "pre-push"), body);
      chmodSync(join(dir, ".githooks", "pre-push"), mode);
    };
    /** `setup()` whose main already carries the hook; `feature` starts one commit ahead. */
    function hooked(body = RECORD, files = {}) {
      const s = setup();
      if (body) writeHook(s.seed, body);
      writeFileSync(join(s.seed, ".gitignore"), "*.log\n");
      for (const [name, text] of Object.entries(files)) writeFileSync(join(s.seed, name), text);
      git(["add", "."], s.seed);
      git(["commit", "-qm", "tooling"], s.seed);
      git(["push", "-q", s.origin, "main"], s.seed);
      git(["pull", "-q", "--ff-only", "origin", "main"], s.work);
      commit(s.work, "b.txt");
      return s;
    }
    // The gate's fakes first, then the tools a real hook needs.
    const TOOLS = `${dirname(process.execPath)}:/usr/bin:/bin`;
    const deliver = (s, { gate = {}, env = {}, routes, ...io } = {}) => {
      const g = gateFixture(gate);
      const created = [];
      return run(["deliver"], {
        routes: routes ?? forgeRoutes(created),
        cwd: s.work,
        ...g.options,
        ...io,
        env: { ...g.options.env, PATH: `${g.options.env.PATH}:${TOOLS}`, ...env },
      }).then((r) => ({ ...r, created, lines: g.lines() }));
    };
    const hookLog = (s) => {
      const log = join(s.work, "hook.log");
      const text = existsSync(log) ? readFileSync(log, "utf8") : null;
      rmSync(log, { force: true });
      return text;
    };
    const pushed = (s) =>
      git(["for-each-ref", "--format=%(objectname)", "refs/heads/feature"], s.origin);
    const notDelivered = (s, r, remote = "") => {
      assert.notEqual(r.code, EXIT.ok);
      assert.equal(pushed(s), remote);
      assert.ok(!r.lines.some((l) => l.startsWith("push")));
      assert.deepEqual(r.created, []);
    };

    it("gets the arguments and stdin git push gives it, for a new and an existing branch", async () => {
      const s = hooked();
      // The same clone, pushed by Git itself through its default hook directory.
      const twinOrigin = join(scratch, `twin${repoCount++}.git`);
      const twin = join(scratch, `twin${repoCount++}`);
      git(["clone", "-q", "--bare", s.origin, twinOrigin]);
      git(["clone", "-q", s.work, twin]);
      git(["remote", "set-url", "origin", twinOrigin], twin);
      mkdirSync(join(twin, ".git", "hooks"), { recursive: true });
      writeFileSync(join(twin, ".git", "hooks", "pre-push"), RECORD);
      chmodSync(join(twin, ".git", "hooks", "pre-push"), 0o755);
      const byGit = () => {
        execFileSync(gitBin, ["push", "-q", "origin", "feature"], { cwd: twin });
        return hookLog({ work: twin }).replaceAll(twinOrigin, s.origin).replaceAll(twin, s.work);
      };

      const first = await deliver(s);
      assert.equal(first.code, EXIT.ok, first.err);
      assert.deepEqual(first.out.repository_hook, {
        path: ".githooks/pre-push",
        status: "passed",
      });
      const ours = hookLog(s);
      assert.match(ours, /refs\/heads\/feature [0-9a-f]{40} refs\/heads\/feature 0{40}\n$/);
      assert.equal(ours, byGit());
      assert.equal(pushed(s), first.out.head_sha);

      const second = commit(s.work, "c.txt");
      git(["fetch", "-q", s.work, "feature"], twin);
      git(["reset", "-q", "--hard", "FETCH_HEAD"], twin);
      assert.equal((await deliver(s)).code, EXIT.ok);
      const existing = hookLog(s);
      assert.ok(existing.includes(`${second} refs/heads/feature ${first.out.head_sha}`));
      assert.equal(existing, byGit());
    });

    it("checks a branch somebody already pushed past the gate as a whole", async () => {
      const s = hooked(`${RECORD}test ! -e bad.txt\n`);
      const bad = commit(s.work, "bad.txt");
      git(["push", "-q", "origin", "feature"], s.work);
      const r = await deliver(s);
      assert.equal(r.code, EXIT.not_ready);
      assert.deepEqual(r.out.repository_hook, {
        path: ".githooks/pre-push",
        status: "failed",
        already_published: true,
      });
      assert.ok(
        hookLog(s).endsWith(`refs/heads/feature ${bad} refs/heads/feature ${"0".repeat(40)}\n`),
      );
      assert.deepEqual(r.created, []);
    });

    it("runs last, on the rebased commit, with the old remote head", async () => {
      const s = hooked();
      git(["push", "-q", "origin", "feature"], s.work);
      const old = pushed(s);
      advance(s.seed, s.origin, "a.txt", "theirs\n");
      const r = await deliver(s);
      assert.equal(r.code, EXIT.ok, r.err);
      assert.equal(r.out.rebased, true);
      assert.ok(
        hookLog(s).includes(`refs/heads/feature ${r.out.head_sha} refs/heads/feature ${old}`),
      );
      assert.equal(pushed(s), r.out.head_sha);
      assert.ok(r.lines.indexOf("make secret-scan") > r.lines.indexOf("make check-changed"));
    });

    it("a rebased branch whose hook failed can be fixed and delivered", async () => {
      const s = hooked(
        "#!/bin/sh\ntest -f fixed.txt || { echo 'lint: fixed.txt missing'; exit 3; }\n",
      );
      git(["push", "-q", "--no-verify", "origin", "feature"], s.work);
      const old = pushed(s);
      advance(s.seed, s.origin, "a.txt", "theirs\n");
      const r = await deliver(s);
      notDelivered(s, r, old);
      assert.deepEqual(r.out.reasons, ["pre_push_failed"]);
      assert.equal(r.out.check, ".githooks/pre-push");
      assert.equal(r.out.exit, 3);
      assert.match(r.out.output_tail, /lint: fixed\.txt missing/);
      // Amending the rebased commit is as good a fix as a new one.
      writeFileSync(join(s.work, "fixed.txt"), "x\n");
      git(["add", "."], s.work);
      git(["commit", "-q", "--amend", "-m", "Fixed"], s.work);
      const again = await deliver(s);
      assert.equal(again.code, EXIT.ok, again.err);
      const fixed = git(["rev-parse", "HEAD"], s.work);
      assert.equal(pushed(s), fixed);
      // Published: a later local rewrite is no longer deliver's own rebase.
      git(["commit", "-q", "--amend", "-m", "rewritten"], s.work);
      const rewritten = await deliver(s);
      assert.equal(JSON.parse(rewritten.err).error.code, "remote_moved");
      assert.equal(pushed(s), fixed);
    });

    it("a published branch rebased by hand after a conflict can be delivered", async () => {
      const s = hooked();
      writeFileSync(join(s.work, "a.txt"), "mine\n");
      git(["commit", "-qam", "mine"], s.work);
      git(["push", "-q", "origin", "feature"], s.work);
      advance(s.seed, s.origin, "a.txt", "theirs\n");
      assert.deepEqual((await deliver(s)).out.reasons, ["rebase_conflict"]);
      git(["fetch", "-q", "origin", "main"], s.work);
      assert.throws(() => git(["rebase", "origin/main"], s.work));
      writeFileSync(join(s.work, "a.txt"), "both\n");
      git(["add", "a.txt"], s.work);
      git(["-c", "core.editor=true", "rebase", "--continue"], s.work);
      const r = await deliver(s);
      assert.equal(r.code, EXIT.ok, r.err);
      assert.equal(pushed(s), git(["rev-parse", "HEAD"], s.work));
    });

    it("a rebase never drops a foreign commit, also not one that was fetched", async () => {
      const s = hooked();
      git(["push", "-q", "origin", "feature"], s.work);
      const other = join(scratch, `other${repoCount++}`);
      git(["clone", "-q", "-b", "feature", s.origin, other]);
      identity(other);
      const theirs = commit(other, "theirs.txt");
      git(["push", "-q", "origin", "feature"], other);
      advance(s.seed, s.origin, "a.txt", "theirs\n");
      for (let i = 0; i < 2; i++) {
        const r = await deliver(s);
        notDelivered(s, r, theirs);
        assert.equal(JSON.parse(r.err).error.code, "remote_moved");
        assert.match(JSON.parse(r.err).error.message, new RegExp(theirs.slice(0, 12)));
        git(["fetch", "-q", "origin"], s.work); // seen, still not contained
      }
    });

    it("a push that landed but reported an error is a delivery", async () => {
      const s = hooked();
      const r = await deliver(s, {
        git: (args, cwd) => {
          const out = git(args, cwd);
          if (args[0] === "push") throw Object.assign(new Error("lost"), { status: 128 });
          return out;
        },
      });
      assert.equal(r.code, EXIT.ok, r.err);
      assert.equal(r.created.length, 1);
      assert.equal(pushed(s), r.out.head_sha);
    });

    it("a check dies with its children when deliver is killed outright", async () => {
      const fifo = join(scratch, `orphan${repoCount++}`);
      execFileSync("mkfifo", [fifo]);
      const script = `exec 3>"${fifo}"; echo started >&3; sleep 100000 & wait`;
      const deliverer = spawn(
        process.execPath,
        [
          "--input-type=module",
          "-e",
          `import { runCheck } from ${JSON.stringify(new URL("./argus-task.mjs", import.meta.url).href)};
           // The timer starts right after the watcher: only from then on is the check covered.
           const timer = () => { console.log("armed"); return () => {}; };
           await runCheck(["/bin/sh", "-c", ${JSON.stringify(script)}], "/", process.env, { timer });`,
        ],
        { stdio: ["ignore", "pipe", "ignore"] },
      );
      const armed = once(deliverer.stdout, "data");
      const file = await open(fifo, "r");
      const read = async () => (await file.read(Buffer.alloc(8), 0, 8, null)).bytesRead;
      assert.equal(await read(), 8);
      await armed;
      deliverer.kill("SIGKILL");
      assert.equal(await read(), 0);
      await file.close();
    });

    it("a hook that outlives its limit is killed with its children and blocks the push", async () => {
      const fifo = join(scratch, `alive${repoCount++}`);
      execFileSync("mkfifo", [fifo]);
      const s = hooked(`#!/bin/sh\nexec 3>"${fifo}"\necho started >&3\nsleep 100000 &\nwait\n`);
      // End of file on the fifo: every process that held it open is dead.
      const reader = open(fifo, "r");
      let gone;
      let checks = 0;
      const r = await deliver(s, {
        timer: (_ms, fire) => {
          // The hook is the last of the five checks; the others must not time out.
          if (++checks === 5)
            gone = (async () => {
              const file = await reader;
              const { buffer, bytesRead } = await file.read(Buffer.alloc(8), 0, 8, null);
              fire();
              const rest = await file.read(Buffer.alloc(8), 0, 8, null);
              await file.close();
              return [buffer.toString("utf8", 0, bytesRead), rest.bytesRead];
            })();
          return () => {};
        },
      });
      notDelivered(s, r);
      assert.equal(r.out.check, ".githooks/pre-push");
      assert.equal(r.out.timed_out, true);
      assert.match(r.out.action, /was killed/);
      assert.deepEqual(await gone, ["started\n", 0]);
    });

    for (const interpreter of ["/nonexistent/interpreter", "/etc/passwd/x"])
      it(`a hook that cannot be started (${interpreter}) blocks the push`, async () => {
        const s = hooked(`#!${interpreter}\n`);
        const r = await deliver(s);
        notDelivered(s, r);
        const { error } = JSON.parse(r.err);
        assert.equal(error.code, "pre_push_unavailable");
        assert.match(error.action, /interpreter/);
      });

    const hookFile = (s) => join(s.work, ".githooks", "pre-push");
    const UNSAFE = [
      [
        "a symlink",
        (s) => {
          rmSync(hookFile(s));
          symlinkSync("/bin/true", hookFile(s));
          git(["commit", "-qam", "link"], s.work);
        },
        /is not a regular file/,
      ],
      [
        "below a symlinked directory",
        (s) => {
          git(["mv", ".githooks", "real"], s.work);
          symlinkSync("real", join(s.work, ".githooks"));
          git(["add", "."], s.work);
          git(["commit", "-qm", "link"], s.work);
        },
        /symlinked \.githooks/,
      ],
      [
        "not executable",
        (s) => {
          chmodSync(hookFile(s), 0o644);
          git(["commit", "-qam", "mode"], s.work);
        },
        /not executable/,
      ],
      [
        "ignored instead of tracked",
        (s) => {
          git(["rm", "-q", "--cached", ".githooks/pre-push"], s.work);
          appendFileSync(join(s.work, ".gitignore"), ".githooks/\n");
          git(["commit", "-qam", "untrack"], s.work);
        },
        /not tracked at HEAD/,
      ],
      [
        "edited behind Git's back",
        (s) => {
          git(["update-index", "--assume-unchanged", ".githooks/pre-push"], s.work);
          writeFileSync(hookFile(s), "#!/bin/sh\nexit 0\n");
        },
        /hidden from git status/,
      ],
      [
        "deleted behind Git's back",
        (s) => {
          git(["update-index", "--assume-unchanged", ".githooks/pre-push"], s.work);
          rmSync(hookFile(s));
        },
        /hidden from git status/,
      ],
      ["started as root", () => {}, /does not run as root/, { uid: 0 }],
    ];
    for (const [name, tamper, message, io] of UNSAFE) {
      it(`refuses a hook that is ${name}, before any check`, async () => {
        const s = hooked();
        tamper(s);
        const r = await deliver(s, io);
        notDelivered(s, r);
        const { error } = JSON.parse(r.err);
        assert.equal(
          error.code,
          /hidden/.test(message.source) ? "dirty_worktree" : "pre_push_hook_unsafe",
        );
        assert.match(error.message, message);
        assert.equal(hookLog(s), null);
        assert.deepEqual(r.lines, []);
      });
    }

    for (const [name, body] of [
      [
        "commits",
        `"${gitBin}" -c user.name=t -c user.email=t@e.x commit -q --allow-empty -m sneaky`,
      ],
      ["edits a tracked file", "echo changed >> b.txt"],
      ["leaves an untracked file", "echo x > stray.txt"],
      ["switches the branch", `"${gitBin}" checkout -q -b elsewhere`],
      ["edits the Git configuration", `"${gitBin}" config branch.feature.description x`],
    ])
      it(`a hook that ${name} invalidates the checks`, async () => {
        const s = hooked(`#!/bin/sh\n${body}\n`);
        const r = await deliver(s);
        notDelivered(s, r);
        assert.equal(JSON.parse(r.err).error.code, "dirty_worktree");
      });

    it("a remote that moves before or while the hook runs is never overwritten", async () => {
      const other = join(scratch, `racer${repoCount++}`);
      const s = hooked(
        `#!/bin/sh\necho ran > hook.log\n"${gitBin}" -C "${other}" push -q origin feature\n`,
      );
      git(["clone", "-q", s.origin, other]);
      identity(other);
      git(["checkout", "-qb", "feature"], other);
      const theirs = commit(other, "theirs.txt");
      const during = await deliver(s);
      assert.equal(during.code, EXIT.error);
      assert.equal(JSON.parse(during.err).error.code, "remote_moved");
      assert.match(JSON.parse(during.err).error.message, /moved while the checks ran/);
      assert.equal(hookLog(s), "ran\n");
      assert.equal(pushed(s), theirs);
      assert.deepEqual(during.created, []);
      // The next run sees the foreign commit at once: no check runs, nothing is pushed.
      const before = await deliver(s);
      notDelivered(s, before, theirs);
      assert.equal(JSON.parse(before.err).error.code, "remote_moved");
      assert.equal(hookLog(s), null);
    });

    it("reports a push that published another commit, and touches no pull request", async () => {
      const s = hooked();
      const r = await deliver(s, {
        git: (args, cwd) => {
          // HEAD moves between the last check and the push.
          if (args[0] === "push") commit(s.work, "late.txt");
          return git(args, cwd);
        },
      });
      assert.equal(r.code, EXIT.error);
      assert.equal(JSON.parse(r.err).error.code, "publish_mismatch");
      assert.deepEqual(r.created, []);
    });

    it("gets no credential, and its output is redacted", async () => {
      const s = hooked("#!/bin/sh\nenv > hook.log\necho 'password=hunter2'; exit 1\n");
      git(["remote", "set-url", "--push", "origin", s.origin], s.work);
      const secret = {
        HTTPS_PROXY: "http://lease:canary@proxy:1",
        ARGUS_PROXY_TOKEN_ENGINE: "canary",
        ARGUS_MERGE_AUTH_KEY: "canary",
        ARGUS_GIT_BRIDGE_DIR: "canary",
        ANTHROPIC_AUTH_TOKEN: "canary",
        CLAUDE_CODE_MESSAGING_SOCKET: "canary",
        GITHUB_TOKEN: "canary",
        SSH_AUTH_SOCK: "canary",
        DEPLOY_KEY: "canary",
        KUBECONFIG: "canary",
        GIT_DIR: "canary",
        // Not a credential, and the worker git front refuses every commit without it.
        ARGUS_GIT_AUTHOR_NAME: "kept",
        ARGUS_GIT_AUTHOR_EMAIL: "kept",
      };
      const r = await deliver(s, { env: { ...secret, PROJECT_MODE: "kept" } });
      const env = hookLog(s);
      assert.doesNotMatch(env, /canary/);
      for (const name of ["PROJECT_MODE", "ARGUS_GIT_AUTHOR_NAME", "ARGUS_GIT_AUTHOR_EMAIL"])
        assert.match(env, new RegExp(`^${name}=kept$`, "m"));
      assert.match(env, /^PATH=/m);
      assert.match(r.out.output_tail, /password=\[REDACTED\]/);
    });

    it("does not replace the secret scan, and never runs after a failed one", async () => {
      const s = hooked();
      const r = await deliver(s, { gate: { fail: "secret-scan" } });
      notDelivered(s, r);
      assert.equal(r.out.check, "make secret-scan");
      assert.equal(r.out.repository_hook.status, "not_run");
      assert.equal(hookLog(s), null);
    });

    it("does not bypass the attribution gate of the worker git front", async () => {
      const s = hooked();
      const front = (args, cwd) =>
        execFileSync(join(import.meta.dirname, "engines", "argus-git"), args, {
          cwd,
          encoding: "utf8",
          stdio: ["ignore", "pipe", "pipe"],
          env: {
            ...process.env,
            ARGUS_ATTRIBUTION_TEST_HOOKS: "1",
            ARGUS_GIT_REAL: gitBin,
            ARGUS_COMMIT_ATTRIBUTION_PY: join(
              import.meta.dirname,
              "engines",
              "commit_attribution.py",
            ),
            ARGUS_GIT_AUTHOR_NAME: "t",
            ARGUS_GIT_AUTHOR_EMAIL: "t@example.com",
          },
        }).trim();
      const good = await deliver(s, { git: front });
      assert.equal(good.code, EXIT.ok, good.err);
      const tree = git(["rev-parse", "HEAD^{tree}"], s.work);
      const bad = execFileSync(
        gitBin,
        ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit-tree", tree, "-p", "HEAD"],
        { cwd: s.work, encoding: "utf8", input: "x\n\nCo-Authored-By: A <a@example.com>\n" },
      ).trim();
      git(["reset", "-q", "--hard", bad], s.work);
      hookLog(s);
      const r = await deliver(s, { git: front });
      assert.equal(r.code, EXIT.error);
      assert.match(JSON.parse(r.err).error.message, /^git push failed/);
      assert.match(hookLog(s), new RegExp(bad)); // the hook passed; the front still refused
      assert.equal(pushed(s), good.out.head_sha);
    });

    it("without a hook says the built-in checks are no proof, and names a hook the branch removed", async () => {
      const none = hooked(null);
      const plain = await deliver(none);
      assert.equal(plain.code, EXIT.ok, plain.err);
      assert.equal(plain.out.repository_hook.status, "absent");
      assert.match(
        plain.out.repository_hook.note,
        /do not show that repository-specific gates ran/,
      );
      assert.equal(plain.out.repository_hook.changed_from_base, undefined);
      assert.ok(plain.lines.includes("make secret-scan"));

      // A symlinked .githooks with no pre-push behind it is no hook either.
      const linked = hooked(null);
      mkdirSync(join(linked.work, "tools"));
      commit(linked.work, "tools/readme");
      symlinkSync("tools", join(linked.work, ".githooks"));
      git(["add", "."], linked.work);
      git(["commit", "-qm", "link"], linked.work);
      assert.equal((await deliver(linked)).out.repository_hook.status, "absent");

      const s = hooked();
      git(["rm", "-q", ".githooks/pre-push"], s.work);
      git(["commit", "-qm", "drop the hook"], s.work);
      const removed = await deliver(s);
      assert.equal(removed.code, EXIT.ok, removed.err);
      assert.equal(removed.out.repository_hook.status, "absent");
      assert.equal(removed.out.repository_hook.changed_from_base, true);
    });

    // Two repositories whose gates live only in the hook. `make` and `gitleaks` are the fakes:
    // `make check-changed` is green in both, as an informational target is.
    const RADAR = `#!/usr/bin/env bash
set -euo pipefail
zero=0000000000000000000000000000000000000000
while read -r _ sha _ old; do
  [ "$sha" = "$zero" ] && continue
  if [ "$old" = "$zero" ] || ! git cat-file -e "$old^{commit}" 2>/dev/null; then
    old="$(git merge-base "$sha" origin/main)"
  fi
  files="$(git diff --name-only "$old" "$sha")"
  echo "changed: $files" >> jobs.log
  for f in $files; do
    case "$f" in
      *.sh) echo "lint $f"; bash -n "$f" ;;
      openapi.json) echo "openapi"; node -e 'JSON.parse(require("fs").readFileSync("openapi.json"))' ;;
    esac
  done
done
`;
    const SUBJECTS = `#!/usr/bin/env node
const { execFileSync } = require("node:child_process");
const [remote] = process.argv.slice(2);
if (remote !== "origin") throw new Error("remote " + remote);
let bad = 0;
for (const line of require("node:fs").readFileSync(0, "utf8").split("\\n").filter(Boolean)) {
  const [, local, , old] = line.split(" ");
  const range = /^0+$/.test(old) ? [local, "--not", "--remotes=origin"] : [old + ".." + local];
  const subjects = execFileSync("git", ["log", "--format=%s", ...range], { encoding: "utf8" });
  for (const s of subjects.split("\\n").filter(Boolean))
    if (!/^[A-Z]/.test(s)) { console.error("subject: " + s); bad = 1; }
}
process.exit(bad);
`;
    for (const [name, hook, broken, finding, fix] of [
      [
        "a changed-files hook (Radar style)",
        RADAR,
        (work) => commit(work, "job.sh", "if true; then\n"),
        /lint job\.sh[^]*syntax error/,
        (work) => commit(work, "job.sh", "if true; then :; fi\n"),
      ],
      [
        "a Node hook over the pushed commits",
        SUBJECTS,
        (work) => {
          commit(work, "c.txt");
          git(["commit", "-q", "--amend", "-m", "lower case"], work);
        },
        /subject: lower case/,
        (work) => git(["commit", "-q", "--amend", "-m", "Upper case"], work),
      ],
    ])
      it(`${name} blocks what a green make check-changed lets through`, async () => {
        const s = hooked(hook);
        broken(s.work);
        const r = await deliver(s);
        notDelivered(s, r);
        assert.ok(r.lines.includes("make check-changed"));
        assert.match(r.out.output_tail, finding);
        fix(s.work);
        const ok = await deliver(s);
        assert.equal(ok.code, EXIT.ok, ok.err);
        assert.equal(pushed(s), ok.out.head_sha);
        // An existing branch: only the new commit is in range.
        commit(s.work, "openapi.json", "{}\n");
        assert.equal((await deliver(s)).code, EXIT.ok);
      });
  });
});

describe("usage", () => {
  it("exits 2 on a bad command or a missing --pr", async () => {
    assert.equal((await run(["nope"])).code, EXIT.usage);
    assert.equal((await run(["pr-ready"])).code, EXIT.usage);
    assert.equal((await run(["wait", "deploy", "--pr", "7"])).code, EXIT.usage);
  });

  it("lists no completion subcommand and says to reply COMPLETE:", async () => {
    const out = [];
    assert.equal(await main(["--help"], ENV, { stdout: { write: (s) => out.push(s) } }), EXIT.ok);
    const help = out.join("");
    assert.match(help, /no completion subcommand/);
    assert.match(help, /COMPLETE:/);
    assert.doesNotMatch(help, /^\s+(complete|done)\s/m);
  });
});

describe("delivery process", () => {
  const fixture = JSON.parse(
    readFileSync(new URL("./fixtures/delivery-process/ci-waiting.json", import.meta.url), "utf8"),
  );
  const env = { ...ENV, [PROCESS_ENV]: JSON.stringify(fixture.process) };

  it("renders the fixture lines the dashboard also renders", () => {
    assert.deepEqual(processLines(fixture.process), fixture.lines);
  });

  it("--help alone names the current, skipped and waiting steps and the next action", async () => {
    const out = [];
    assert.equal(await main(["--help"], env, { stdout: { write: (s) => out.push(s) } }), EXIT.ok);
    const help = out.join("");
    for (const line of fixture.lines) assert.ok(help.includes(line), line);
    assert.match(help, /argus-task process/);
  });

  it("process prints the projection and its next action as JSON", async () => {
    const r = await run(["process"], { env });
    assert.equal(r.code, EXIT.ok);
    const body = r.out;
    assert.equal(body.next_action.action, "wait_ci");
    assert.deepEqual(body.lines, fixture.lines);
  });

  describe("the stored projection the channel keeps current", () => {
    const stored = (over = {}) => ({
      ...fixture.process,
      refreshed_at: "2026-11-30T17:00:00Z",
      next_action: { ...fixture.process.next_action, action: "merge", reason: "ci passed" },
      ...over,
    });
    const bridge = (record) => {
      const dir = mkdtempSync(join(scratch, "bridge-"));
      writeFileSync(join(dir, PROCESS_FILE), `${JSON.stringify(record)}\n`);
      return { ...env, ARGUS_TASK_LOG_FILE: join(dir, "task.log") };
    };

    it("process and --help print it, not the stale claim copy", async () => {
      const withFile = bridge({ task_id: "t1", attempt: 1, process: stored() });
      const r = await run(["process"], { env: withFile });
      assert.equal(r.out.next_action.action, "merge");
      assert.deepEqual(r.out.lines, processLines(stored()));
      const out = [];
      await main(["--help"], withFile, { stdout: { write: (s) => out.push(s) } });
      assert.ok(out.join("").includes("refreshed 2026-11-30T17:00:00Z"));
    });

    it("ignores a copy that belongs to another task", async () => {
      const claim = { ...fixture.process, task_id: "t1" };
      const withFile = {
        ...bridge({ task_id: "t2", attempt: 1, process: stored({ task_id: "t2" }) }),
        [PROCESS_ENV]: JSON.stringify(claim),
      };
      const r = await run(["process"], { env: withFile });
      assert.equal(r.out.next_action.action, "wait_ci");
    });
  });

  it("renders merge_authorized_by_<source> as allowed, not required", () => {
    const mergeFixture = JSON.parse(
      readFileSync(
        new URL("./fixtures/delivery-process/merge-contract.json", import.meta.url),
        "utf8",
      ),
    );
    const lines = processLines(mergeFixture.cases[0].task.delivery_process);
    assert.ok(
      lines.includes(
        "  7. merge: required, pending (current): merge_authorized_by_global (allowed, not required)",
      ),
    );
    assert.ok(
      lines.includes(
        "Next action: merge (worker) on merge: merge_authorized_by_global (allowed, not required)",
      ),
    );
  });

  it("says the process is unread when the claim carried none", async () => {
    const r = await run(["process"]);
    assert.equal(r.code, EXIT.ok);
    assert.equal(r.out.delivery_process, null);
    assert.match(r.out.lines[0], /not read yet/);
  });
});

describe("task plumbing", () => {
  const unmerged = { "GET /pulls/7": pr({ state: "open", merged: false }) };

  it("wait merge returns pending inside the tool timeout and says to run it again", async () => {
    const r = await run(["wait", "merge", "--pr", "7"], { routes: unmerged });
    assert.equal(r.code, EXIT.pending);
    assert.ok(r.elapsed < 100, `waited ${r.elapsed} s`);
    assert.match(r.out.next, /run the same command again \(argus-task wait merge --pr 7\)/);
  });

  it("pr-ready gives up on a slow forge as pending, not at the tool timeout", async () => {
    const r = await run(["pr-ready", "--pr", "7"], {
      routes: unmerged,
      onFetch: () => 70,
    });
    assert.equal(r.code, EXIT.pending);
    assert.equal(r.out.ready, null);
    assert.match(r.out.next, /argus-task pr-ready --pr 7/);
    assert.ok(r.elapsed < 100, `waited ${r.elapsed} s`);
  });

  it("infers the repository from the task allowlist when no flag or URL is set", async () => {
    const r = await run(["wait", "merge", "--pr", "7", "--max", "1"], {
      routes: unmerged,
      env: { ARGUS_REPOSITORY_URL: "", ARGUS_REPOSITORIES_JSON: JSON.stringify({ p: REPO }) },
    });
    assert.equal(r.code, EXIT.pending);
    assert.equal(r.calls[0], "GET /pulls/7");
  });

  it("does not guess a repository when the allowlist names several", async () => {
    const r = await run(["wait", "merge", "--pr", "7"], {
      routes: unmerged,
      env: {
        ARGUS_REPOSITORY_URL: "",
        ARGUS_REPOSITORIES_JSON: JSON.stringify({ a: REPO, b: `${REPO}2` }),
      },
    });
    assert.equal(r.code, EXIT.error);
    const { error } = JSON.parse(r.err);
    assert.equal(error.code, "policy_denied");
    assert.match(error.action, /--repository/);
    assert.deepEqual(r.calls, []);
  });

  it("every error object carries an action", async () => {
    const usageError = await run(["wait", "merge"], { routes: unmerged });
    assert.match(JSON.parse(usageError.err).error.action, /argus-task --help/);
    const internal = await main(["deliver"], ENV, {
      fetch: forge({}).fetch,
      cwd: repo(),
      git: () => {
        throw new TypeError("boom");
      },
      stdout: { write: () => {} },
      stderr: {
        write: (s) => {
          assert.equal(typeof JSON.parse(s).error.action, "string");
        },
      },
    });
    assert.equal(internal, EXIT.error);
  });
});

describe("commit and bridged deliver", () => {
  function makeGitBridge(operations = ["commit", "sync", "publish"]) {
    const dir = mkdtempSync(join(scratch, "git-bridge-"));
    mkdirSync(join(dir, "argus-task-git-spool"), { recursive: true });
    writeFileSync(join(dir, "argus-task-git.jsonl"), "");
    writeFileSync(join(dir, "argus-task-git-receipts.jsonl"), "");
    writeFileSync(
      join(dir, "argus-task-git-status.json"),
      JSON.stringify({
        v: 1,
        capability: "git-write",
        task_id: "task-git-1",
        attempt: 1,
        max_bytes: 262144,
        operations,
        branch: "argus/task-12345678",
      }),
    );
    return dir;
  }

  function respondToBridge(dir, responder) {
    const reqPath = join(dir, "argus-task-git.jsonl");
    const recPath = join(dir, "argus-task-git-receipts.jsonl");
    const handled = new Set();
    return () => {
      const lines = readFileSync(reqPath, "utf8").split("\n").filter(Boolean);
      for (const line of lines) {
        const req = JSON.parse(line);
        if (handled.has(req.nonce)) continue;
        handled.add(req.nonce);
        const spooled = readFileSync(join(dir, "argus-task-git-spool", req.nonce), "utf8");
        const reply = responder(req, spooled);
        writeFileSync(
          recPath,
          `${readFileSync(recPath, "utf8")}${JSON.stringify({
            v: 1,
            type: "receipt",
            request_id: req.request_id,
            nonce: req.nonce,
            task_id: req.task_id,
            attempt: req.attempt,
            ...reply,
          })}\n`,
        );
      }
    };
  }

  it("dirty_worktree under the git bridge recommends argus-task commit", async () => {
    const dir = makeGitBridge();
    const work = mkdtempSync(join(scratch, "bridged-dirty-"));
    execFileSync(gitBin, ["init", "-q", "-b", "argus/task-12345678"], { cwd: work });
    writeFileSync(join(work, "a.txt"), "base\n");
    execFileSync(gitBin, ["add", "a.txt"], { cwd: work });
    execFileSync(
      gitBin,
      ["-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "init"],
      { cwd: work },
    );
    writeFileSync(join(work, "a.txt"), "wip\n");
    let err = "";
    const code = await main(
      ["deliver", "--title", "Bridged dirty"],
      {
        ...process.env,
        ...ENV,
        ARGUS_GIT_BRIDGE_DIR: dir,
      },
      {
        cwd: work,
        stderr: {
          write: (s) => {
            err += s;
          },
        },
      },
    );
    assert.notEqual(code, EXIT.ok);
    assert.equal(JSON.parse(err).error.code, "dirty_worktree");
    assert.match(JSON.parse(err).error.action, /argus-task commit/);
  });

  it("validates commit CLI arguments and fails closed without a host bridge (read-only)", async () => {
    const missingMsg = await run(["commit", "--all"]);
    assert.equal(missingMsg.code, EXIT.usage);
    const missingPaths = await run(["commit", "--message", "docs: hi"]);
    assert.equal(missingPaths.code, EXIT.usage);
    const both = await run(["commit", "--message", "docs: hi", "--all", "--path", "a.txt"]);
    assert.equal(both.code, EXIT.usage);

    const absentDir = join(scratch, "no-git-bridge-here");
    const ro = await run(["commit", "--message", "docs: hi", "--all"], {
      env: { ARGUS_GIT_BRIDGE_DIR: absentDir },
    });
    assert.equal(ro.code, EXIT.error);
    assert.equal(JSON.parse(ro.err).error.code, "prerequisite_missing");
  });

  it("commits via the host bridge and returns exit 12 on host refusal", async () => {
    const dir = makeGitBridge();
    const sha = "a".repeat(40);
    const pump = respondToBridge(dir, (req, msg) => {
      assert.equal(req.op, "commit");
      if (msg.includes("Co-Authored-By:")) {
        return {
          ok: false,
          error: {
            code: "commit_coauthor_trailer",
            message: "no co-author trailers",
            retryable: false,
          },
        };
      }
      assert.deepEqual(req.paths, ["runbook.md"]);
      assert.equal(req.all, false);
      return {
        ok: true,
        op: "commit",
        sha,
        branch: "argus/task-12345678",
        subject: msg.split("\n")[0],
        author_name: "Argus Bot",
        author_email: "bot@example.invalid",
        committer_name: "Argus Bot",
        committer_email: "bot@example.invalid",
        files: ["runbook.md"],
      };
    });

    const okRes = await run(
      ["commit", "--message", "docs: update runbook", "--path", "runbook.md"],
      {
        env: { ARGUS_GIT_BRIDGE_DIR: dir },
        git: () => "1".repeat(40),
        onSleep: () => {
          pump();
        },
      },
    );
    assert.equal(okRes.code, EXIT.ok, okRes.err);
    assert.equal(okRes.out.committed, true);
    assert.equal(okRes.out.sha, sha);
    assert.equal(okRes.out.author_name, "Argus Bot");
    assert.deepEqual(okRes.out.files, ["runbook.md"]);

    const refused = await run(
      ["commit", "--message", "docs: bad\n\nCo-Authored-By: X <x@y.z>", "--all"],
      {
        env: { ARGUS_GIT_BRIDGE_DIR: dir },
        git: () => sha,
        onSleep: () => {
          pump();
        },
      },
    );
    assert.equal(refused.code, EXIT.not_ready);
    assert.equal(JSON.parse(refused.err).error.code, "commit_coauthor_trailer");
  });

  it("bridged deliver runs sync, local pre-push checks, then publish without in-container network", async () => {
    const dir = makeGitBridge();
    let headSha;
    const ops = [];
    const pump = respondToBridge(dir, (req, payload) => {
      ops.push(req.op);
      if (req.op === "sync") {
        return {
          ok: true,
          op: "sync",
          branch: "argus/task-12345678",
          base: "main",
          head_sha: headSha,
          remote_sha: null,
          rebased: false,
        };
      }
      if (req.op === "publish") {
        const parsed = JSON.parse(payload);
        assert.equal(parsed.expected_head, headSha);
        assert.equal(parsed.expected_remote, null);
        assert.equal(parsed.title, "Bridged PR");
        return {
          ok: true,
          op: "publish",
          url: "https://github.com/acme/widget/pull/12",
          number: 12,
          head_sha: headSha,
          branch: "argus/task-12345678",
          base: "main",
          created: true,
          rebased: false,
        };
      }
      throw new Error(`unexpected op ${req.op}`);
    });

    // Build a real disposable repo with passing Makefile targets and local bin shims
    // (CI node runners do not necessarily have gitleaks installed).
    const work = mkdtempSync(join(scratch, "bridged-deliver-"));
    const fakeBin = mkdtempSync(join(scratch, "bridged-bin-"));
    const gateLog = join(fakeBin, "gate.log");
    writeFileSync(
      join(fakeBin, "gitleaks"),
      `#!/bin/sh\necho "gitleaks $*" >> "${gateLog}"\nexit 0\n`,
    );
    chmodSync(join(fakeBin, "gitleaks"), 0o755);
    writeFileSync(join(fakeBin, "make"), `#!/bin/sh\necho "make $*" >> "${gateLog}"\nexit 0\n`);
    chmodSync(join(fakeBin, "make"), 0o755);
    execFileSync(gitBin, ["init", "-q", "-b", "argus/task-12345678"], { cwd: work });
    writeFileSync(join(work, "Makefile"), "check-changed:\n\t@true\nsecret-scan:\n\t@true\n");
    execFileSync(gitBin, ["add", "Makefile"], { cwd: work });
    execFileSync(
      gitBin,
      [
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-q",
        "-m",
        "init",
      ],
      { cwd: work },
    );
    headSha = execFileSync(gitBin, ["rev-parse", "HEAD"], { cwd: work, encoding: "utf8" }).trim();

    let out = "";
    let err = "";
    let t = T0;
    const code = await main(
      ["deliver", "--title", "Bridged PR"],
      {
        ...process.env,
        ...ENV,
        PATH: `${fakeBin}:${process.env.PATH || ""}`,
        HTTPS_PROXY: "",
        https_proxy: "",
        ARGUS_GIT_BRIDGE_DIR: dir,
      },
      {
        cwd: work,
        now: () => t,
        git: (args, cwd) => execFileSync(gitBin, args, { cwd, encoding: "utf8" }).trim(),
        sleep: async (ms) => {
          t += ms;
          pump();
        },
        stdout: { write: (s) => (out += s) },
        stderr: { write: (s) => (err += s) },
      },
    );
    assert.equal(code, EXIT.ok, err);
    assert.deepEqual(ops, ["sync", "publish"]);
    assert.deepEqual(readFileSync(gateLog, "utf8").trim().split("\n"), [
      "make check-changed",
      "gitleaks version",
      "make secret-scan",
    ]);
    const parsed = JSON.parse(out);
    assert.equal(parsed.url, "https://github.com/acme/widget/pull/12");
    assert.equal(parsed.head_sha, headSha);
  });
});

describe("mediated forge read bridge", () => {
  const GH_REPO = "https://github.com/acme/widget";
  const GH_ENV = {
    ARGUS_REPOSITORY_URL: GH_REPO,
    ARGUS_REPOSITORIES_JSON: JSON.stringify({ demo: GH_REPO }),
    ARGUS_FORGE_REVIEW: "off",
    HTTPS_PROXY: "",
    https_proxy: "",
  };

  function makeReadBridge(operations = ["commit", "sync", "publish", "forge_read"]) {
    const dir = mkdtempSync(join(scratch, "read-bridge-"));
    mkdirSync(join(dir, "argus-task-git-spool"), { recursive: true });
    mkdirSync(join(dir, "argus-task-git-responses"), { recursive: true });
    writeFileSync(join(dir, "argus-task-git.jsonl"), "");
    writeFileSync(join(dir, "argus-task-git-receipts.jsonl"), "");
    writeFileSync(
      join(dir, "argus-task-git-status.json"),
      JSON.stringify({
        v: 1,
        capability: "git-write",
        task_id: "task-read-1",
        attempt: 1,
        max_bytes: 262144,
        operations,
        branch: "argus/task-12345678",
      }),
    );
    return dir;
  }

  function pumpReads(dir, handler) {
    const reqPath = join(dir, "argus-task-git.jsonl");
    const recPath = join(dir, "argus-task-git-receipts.jsonl");
    const respDir = join(dir, "argus-task-git-responses");
    const handled = new Set();
    let seq = 0;
    return () => {
      const lines = readFileSync(reqPath, "utf8").split("\n").filter(Boolean);
      for (const line of lines) {
        const req = JSON.parse(line);
        if (handled.has(req.nonce)) continue;
        handled.add(req.nonce);
        const payload = JSON.parse(
          readFileSync(join(dir, "argus-task-git-spool", req.nonce), "utf8"),
        );
        const reply = handler(req, payload);
        if (reply === null) continue; // intentionally stall to test bounded timeout
        let receipt;
        if (reply.error) {
          receipt = { ok: false, error: reply.error };
        } else {
          const body = Buffer.from(
            typeof reply.body === "string" ? reply.body : JSON.stringify(reply.body ?? {}),
            "utf8",
          );
          const sha256 = createHash("sha256").update(body).digest("hex");
          let response_file = null;
          if (body.length > 0) {
            response_file = `${req.nonce}-${String(++seq).padStart(16, "0")}`;
            writeFileSync(join(respDir, response_file), body);
          }
          receipt = {
            ok: true,
            op: "forge_read",
            status: reply.status ?? 200,
            headers: reply.headers ?? { "content-type": "application/json" },
            response_file,
            response_bytes: body.length,
            response_sha256: sha256,
          };
        }
        appendFileSync(
          recPath,
          `${JSON.stringify({
            v: 1,
            type: "receipt",
            request_id: req.request_id,
            nonce: req.nonce,
            task_id: req.task_id,
            attempt: req.attempt,
            ...receipt,
          })}\n`,
        );
      }
    };
  }

  async function runBridged(argv, { dir, pump, env = {}, cwd, git: gitFn } = {}) {
    let out = "";
    let err = "";
    let t = T0;
    const code = await main(
      argv,
      { ...GH_ENV, ARGUS_GIT_BRIDGE_DIR: dir, ...env },
      {
        cwd: cwd ?? repo(),
        now: () => t,
        git: gitFn,
        sleep: async (ms) => {
          t += ms;
          if (pump) pump();
        },
        retrySleep: async (ms) => {
          t += ms;
          if (pump) pump();
        },
        stdout: { write: (s) => (out += s) },
        stderr: { write: (s) => (err += s) },
      },
    );
    return {
      code,
      out: out ? JSON.parse(out) : null,
      err,
      elapsed: (t - T0) / 1000,
    };
  }

  it("wait ci observes pending-to-green without HTTPS_PROXY and falls back waiting.json", async () => {
    const dir = makeReadBridge();
    let checkCalls = 0;
    const seenRequestIds = new Set();
    const pump = pumpReads(dir, (req, payload) => {
      assert.equal(req.op, "forge_read");
      assert.equal(payload.repository, GH_REPO);
      seenRequestIds.add(req.request_id);
      if (payload.path === "/pulls/7") {
        return {
          body: { number: 7, state: "open", merged: false, mergeable: true, head: { sha: HEAD } },
        };
      }
      if (payload.path === `/commits/${HEAD}/check-runs`) {
        checkCalls++;
        const done = checkCalls >= 2;
        return {
          body: {
            total_count: 1,
            check_runs: [
              {
                id: 1,
                name: "quality",
                status: done ? "completed" : "in_progress",
                conclusion: done ? "success" : null,
              },
            ],
          },
        };
      }
      if (payload.path === `/commits/${HEAD}/status`) {
        return { body: { state: "pending", statuses: [] } };
      }
      throw new Error(`unexpected path ${payload.path}`);
    });

    // Make `.git` unwritable to simulate Codex bwrap `--ro-bind` on `.git`.
    const work = repo();
    chmodSync(join(work, ".git"), 0o555);
    try {
      const r = await runBridged(["wait", "ci", "--pr", "7", "--all"], { dir, pump, cwd: work });
      assert.equal(r.code, EXIT.ok, r.err);
      assert.equal(r.out.state, "success");
      assert.equal(r.out.watched_sha, HEAD);
      assert.equal(r.out.pr_head_sha, HEAD);
      assert.equal(r.out.head_matches, true);
      assert.ok(checkCalls >= 2, `expected pending->green polling, got ${checkCalls} calls`);
      assert.ok(seenRequestIds.size >= 4, "each mediated poll must use a fresh request_id");

      // waiting.json fell back to the writable bridge directory with terminal outcome.
      const waiting = JSON.parse(readFileSync(join(dir, "waiting.json"), "utf8"));
      assert.equal(waiting.on, "ci");
      assert.equal(waiting.ref, "#7");
      assert.equal(waiting.sha, HEAD);
      assert.deepEqual(waiting.outcome, { state: "success", failed: [] });
    } finally {
      chmodSync(join(work, ".git"), 0o755);
    }
  });

  it("pr-ready succeeds when green and rejects head_moved and ci_failed via bridge", async () => {
    const dir = makeReadBridge();
    let mode = "green";
    let prReads = 0;
    const pump = pumpReads(dir, (_req, payload) => {
      if (payload.path === "/pulls/7") {
        prReads++;
        const sha = mode === "moved" && prReads > 1 ? NEW : HEAD;
        return {
          body: { number: 7, state: "open", merged: false, mergeable: true, head: { sha } },
        };
      }
      if (
        payload.path === `/commits/${HEAD}/check-runs` ||
        payload.path === `/commits/${NEW}/check-runs`
      ) {
        return {
          body: {
            total_count: 1,
            check_runs: [
              {
                id: 1,
                name: "quality",
                status: "completed",
                conclusion: mode === "failed" ? "failure" : "success",
              },
            ],
          },
        };
      }
      if (payload.path === `/commits/${HEAD}/status` || payload.path === `/commits/${NEW}/status`)
        return { body: { statuses: [] } };
      if (payload.path === "/issues/7/comments") return { body: [] };
      if (payload.path === "/pulls/7/reviews") return { body: [] };
      throw new Error(`unexpected path ${payload.path}`);
    });

    const ready = await runBridged(["pr-ready", "--pr", "7"], { dir, pump });
    assert.equal(ready.code, EXIT.ok, ready.err);
    assert.equal(ready.out.ready, true);
    assert.equal(ready.out.head_sha, HEAD);
    assert.equal(ready.out.ci.state, "success");

    mode = "failed";
    prReads = 0;
    const failed = await runBridged(["pr-ready", "--pr", "7"], { dir, pump });
    assert.equal(failed.code, EXIT.not_ready);
    assert.equal(failed.out.ready, false);
    assert.deepEqual(failed.out.reasons, ["ci_failed"]);

    mode = "moved";
    prReads = 0;
    const moved = await runBridged(["pr-ready", "--pr", "7"], { dir, pump });
    assert.equal(moved.code, EXIT.not_ready);
    assert.equal(moved.out.ready, false);
    assert.ok(moved.out.reasons.includes("head_moved"));
  });

  it("rejects stale heads and wrong repository without leaking bridge requests", async () => {
    const dir = makeReadBridge();
    const seen = [];
    const pump = pumpReads(dir, (_req, payload) => {
      seen.push(payload.path);
      if (payload.path === "/pulls/7")
        return { body: { number: 7, state: "open", merged: false, head: { sha: NEW } } };
      if (payload.path === `/commits/${HEAD}/check-runs`) {
        return {
          body: {
            total_count: 1,
            check_runs: [{ id: 1, name: "ci", status: "completed", conclusion: "success" }],
          },
        };
      }
      if (payload.path === `/commits/${HEAD}/status`) return { body: { statuses: [] } };
      return { body: [] };
    });

    // Wrong repository is rejected before any bridge request is written.
    for (const argv of [
      ["wait", "ci", "--pr", "7", "--repository", "https://github.com/other/repo"],
      ["pr-ready", "--pr", "7", "--repository", "https://github.com/other/repo"],
      ["deliver", "--repository", "https://github.com/other/repo"],
    ]) {
      const badRepo = await runBridged(argv, { dir, pump });
      assert.equal(badRepo.code, EXIT.error);
      assert.equal(JSON.parse(badRepo.err).error.code, "policy_denied");
    }
    assert.deepEqual(seen, []);

    // Stale head: pinned HEAD is green, but live PR head is NEW -> never exits 0.
    const stale = await runBridged(["wait", "ci", "--pr", "7", "--sha", HEAD, "--max", "4"], {
      dir,
      pump,
    });
    assert.equal(stale.code, EXIT.pending);
    assert.equal(stale.out.head_matches, false);
    assert.equal(stale.out.watched_sha, HEAD);
    assert.equal(stale.out.pr_head_sha, NEW);
  });

  it("reports failed check diagnostics via bridge and handles transport and timeout", async () => {
    const dir = makeReadBridge();
    let mode = "fail_diag";
    const pump = pumpReads(dir, (_req, payload) => {
      if (mode === "transport") {
        return {
          error: {
            code: "forge_transport",
            message: "forge transport error (ConnectError)",
            retryable: true,
          },
        };
      }
      if (mode === "policy") {
        return {
          error: {
            code: "policy_denied",
            message: "repository does not match the task's allowlisted repository",
            retryable: false,
          },
        };
      }
      if (mode === "stall") return null;
      if (payload.path === "/pulls/7")
        return { body: { number: 7, state: "open", merged: false, head: { sha: HEAD } } };
      if (payload.path === `/commits/${HEAD}/check-runs`) {
        return {
          body: {
            total_count: 1,
            check_runs: [{ id: 1, name: "tests", status: "completed", conclusion: "failure" }],
          },
        };
      }
      if (payload.path === `/commits/${HEAD}/status`) return { body: { statuses: [] } };
      if (payload.path === "/actions/runs") {
        return {
          body: {
            workflow_runs: [{ id: 90, head_sha: HEAD, conclusion: "failure" }],
          },
        };
      }
      if (payload.path === "/actions/runs/90/jobs") {
        return {
          body: {
            jobs: [
              {
                id: 91,
                name: "pytest",
                conclusion: "failure",
                steps: [{ name: "run pytest", conclusion: "failure" }],
              },
            ],
          },
        };
      }
      if (payload.path === "/actions/jobs/91/logs") {
        return {
          headers: { "content-type": "text/plain" },
          body: "2026-12-13T15:00:00Z FAILED tests/test_x.py::test_y - AssertionError: bad\n",
        };
      }
      throw new Error(`unexpected path ${payload.path}`);
    });

    const diag = await runBridged(["wait", "ci", "--pr", "7"], { dir, pump });
    assert.equal(diag.code, EXIT.ok, diag.err);
    assert.equal(diag.out.state, "failure");
    assert.deepEqual(diag.out.failed, ["tests"]);
    assert.equal(diag.out.diagnostics.failed_runs, 1);
    assert.match(diag.out.diagnostics.excerpts[0].text, /AssertionError: bad/);
    assert.match(diag.out.action, /ci-digest --sha/);

    // Transport failure: pr-ready exits 1 with network_error + actionable action;
    // wait ci stays bounded by --max and exits 10 with actionable next.
    mode = "transport";
    const readyErr = await runBridged(["pr-ready", "--pr", "7"], { dir, pump });
    assert.equal(readyErr.code, EXIT.error);
    const readyPayload = JSON.parse(readyErr.err).error;
    assert.equal(readyPayload.code, "network_error");
    assert.match(readyPayload.action, /run the same command again/);

    const waitErr = await runBridged(["wait", "ci", "--pr", "7", "--max", "4"], { dir, pump });
    assert.equal(waitErr.code, EXIT.pending);
    assert.match(waitErr.out.status, /network_error/);
    assert.match(waitErr.out.next, /argus-task wait ci --pr 7/);
    assert.ok(waitErr.elapsed <= 10, `expected bounded wait, got ${waitErr.elapsed}s`);

    // Policy refusal fails immediately without retrying.
    mode = "policy";
    const denied = await runBridged(["wait", "ci", "--pr", "7", "--max", "10"], { dir, pump });
    assert.equal(denied.code, EXIT.error);
    assert.equal(JSON.parse(denied.err).error.code, "policy_denied");

    // Stalled bridge respects bounded timeout on wait ci.
    mode = "stall";
    const stalled = await runBridged(["wait", "ci", "--pr", "7", "--max", "2"], { dir, pump });
    assert.equal(stalled.code, EXIT.pending);
    assert.ok(stalled.elapsed <= 5, `expected bounded timeout, got ${stalled.elapsed}s`);
  });
});
