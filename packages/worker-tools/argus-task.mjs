#!/usr/bin/env node
// Deterministic task helpers for workers (argus-task). Spec: docs/specs/task-helpers.spec.md.
// Built on the forge clients (argus-gitea-api / argus-github-api): no token, no HTTP
// client of its own. Each command prints one JSON line and exits with a code from EXIT.
import { execFileSync, spawn, spawnSync } from "node:child_process";
import { createHash, randomBytes } from "node:crypto";
import {
  accessSync,
  closeSync,
  existsSync,
  constants as fsc,
  fstatSync,
  lstatSync,
  mkdirSync,
  mkdtempSync,
  openSync,
  readFileSync,
  readSync,
  realpathSync,
  renameSync,
  rmSync,
  writeFileSync,
  writeSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { basename, dirname, isAbsolute, join, relative, resolve } from "node:path";
import {
  allowlistedRepository,
  createGatewayFetch,
  errorPayload,
  GiteaError,
  internals,
  isAgenticReviewComment,
  parseArgs,
} from "./gitea-api.mjs";
import { repositoryClient } from "./github-api.mjs";

const {
  usage,
  policy,
  positiveNumber,
  plainText,
  timestamp,
  commitSha,
  token,
  requireMergeAuthorization,
} = internals;

export const EXIT = Object.freeze({
  ok: 0,
  error: 1,
  usage: 2,
  pending: 10,
  interrupted: 11,
  not_ready: 12,
});

const DEFAULT_INTERVAL_S = 30;
const MIN_INTERVAL_S = 10;
// A merged PR or a finished CI is noticed in seconds, not after one full interval: the first
// re-checks run at 3, 6, 12, 24 s and then settle on the interval, which stays the ceiling.
const FAST_POLL_MS = 3000;
const MAX_DOUBLINGS = 4; // 3, 6, 12, 24, then the interval
const DEFAULT_MAX_S = 90; // well under the shortest engine shell timeout we know of, 120 s (spec 3.8)
const PR_READY_MAX_S = 60; // pr-ready is one read pass; a slow forge ends it here, not at the tool timeout
const CEILING_MAX_S = 540;
const MARKER_TICK_MS = 1000;
const PROBE_REQUEST_MS = 10_000; // per forge request inside a wait
const TRANSIENT = new Set(["network_error", "server_error", "rate_limited", "ambiguous"]);
const DIGEST_BYTES = 2048;
const MIN_EXCERPT_BYTES = 64;
const TAIL_LINES = 20;
const LOG_BYTES = 20 * 1024 * 1024;
const ERROR_LINE =
  /\b(?:errors?|failed|failure|fail|traceback|panic)\b|[a-z](?:Error|Exception)\b|\bassert|exit (?:code|status) [1-9]/i;
const ANSI = /\x1b\[[0-9;]*[A-Za-z]/g;
const CONTROL = /[\x00-\x08\x0b-\x1f\x7f-\x9f]/g; // keeps tab and newline
const TIMESTAMP = /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z\s?/;
const LINK_CHARS = 300;
// Secret-looking values in forge output; each match keeps its label and loses the value.
const SECRETS = [
  [/\b(https?:\/\/)[^\s/@:]+:[^\s/@]+@/gi, "$1[REDACTED]@"],
  [/\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,})/g, "[REDACTED]"],
  [/\b(?:AKIA|ASIA)[0-9A-Z]{16}\b/g, "[REDACTED]"],
  [/(\bAuthorization\s*[:=]\s*)[^\n]*/gi, "$1[REDACTED]"],
  [/(\bBearer\s+)[A-Za-z0-9._~+/=-]+/gi, "$1[REDACTED]"],
  [
    /([A-Za-z0-9_]*(?:password|passwd|token|secret|api[_-]?key)\s*[=:]\s*)(["']?)[^\s"'&,;]+/gi,
    "$1$2[REDACTED]",
  ],
];

// ---- git and the .git/argus/ file channel ----

function defaultGit(args, cwd) {
  return execFileSync("git", args, {
    cwd,
    encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
    maxBuffer: 64 * 1024 * 1024,
  }).trim();
}

/** `<git dir>/argus`, where the host and the helper exchange signals; null outside a repository. */
export function signalDir(git, cwd) {
  try {
    return join(git(["rev-parse", "--absolute-git-dir"], cwd), "argus");
  } catch {
    return null;
  }
}

function readJson(file) {
  try {
    if (lstatSync(file).isSymbolicLink()) return null;
    return JSON.parse(readFileSync(file, "utf8"));
  } catch {
    return null;
  }
}

/** Atomic write that refuses a symlink at the target or the temp file; throws on any failure. */
function writeJson(file, value) {
  try {
    if (lstatSync(file).isSymbolicLink())
      throw new Error(`refusing to write through a symlink: ${file}`);
  } catch (error) {
    if (error?.code !== "ENOENT") throw error;
  }
  const temp = `${file}.${process.pid}.tmp`;
  rmSync(temp, { force: true });
  const fd = openSync(temp, fsc.O_WRONLY | fsc.O_CREAT | fsc.O_EXCL | fsc.O_NOFOLLOW, 0o644);
  try {
    writeSync(fd, `${JSON.stringify(value)}\n`);
  } finally {
    closeSync(fd);
  }
  renameSync(temp, file);
}

/** What the agent does on exit 11: the host hands it the message only between turns. */
const STEER_NEXT =
  "an operator message is waiting and reaches you when this turn ends: end your turn now with a one-line status; you continue in the next turn";

/** A steer the host wrote after `sinceMs`, or null. */
function interruptAfter(dir, sinceMs) {
  const marker = dir ? readJson(join(dir, "interrupt")) : null;
  const at = Date.parse(marker?.at ?? "");
  return Number.isFinite(at) && at > sinceMs ? { reason: "steer", at: marker.at } : null;
}

/** `waiting.json` paths: `<git dir>/argus` first, then the git bridge dir when `.git` is RO. */
function waitingPaths(ctx) {
  const paths = [];
  if (ctx.dir) paths.push(join(ctx.dir, "waiting.json"));
  const bridge = ctx.env?.[GIT_BRIDGE_ENV];
  if (bridge) paths.push(join(bridge, "waiting.json"));
  return paths;
}

function readWaitingRecord(ctx) {
  for (const file of waitingPaths(ctx)) {
    const rec = readJson(file);
    if (rec) return rec;
  }
  return null;
}

function writeWaitingRecord(ctx, value) {
  for (const file of waitingPaths(ctx)) {
    try {
      mkdirSync(dirname(file), { recursive: true });
      writeJson(file, value);
      return true;
    } catch {
      // `.git/argus` is read-only inside Codex bwrap; fall back to the writable bridge dir.
    }
  }
  return false;
}

function clearWaitingRecords(ctx) {
  for (const file of waitingPaths(ctx)) {
    try {
      rmSync(file, { force: true });
    } catch {
      // best effort
    }
  }
}

// ---- CI ----

const FAILED_STATES = new Set(["failure", "error", "cancelled", "timed_out"]);
const PENDING_STATES = new Set([
  "pending",
  "queued",
  "in_progress",
  "waiting",
  "requested",
  "running",
]);

/** One of failure, pending, success, skipped or unknown; anything unrecognized is unknown. */
function canonicalState(state) {
  if (typeof state !== "string") return "unknown";
  if (FAILED_STATES.has(state)) return "failure";
  if (PENDING_STATES.has(state)) return "pending";
  if (state === "success" || state === "neutral") return "success";
  return state === "skipped" ? "skipped" : "unknown";
}

function latestPerContext(statuses) {
  const latest = new Map();
  for (const s of Array.isArray(statuses) ? statuses : []) {
    const prev = latest.get(s.context);
    if (!prev || (s.id ?? 0) > (prev.id ?? 0)) latest.set(s.context, s);
  }
  return [...latest.values()];
}

/** Newest status per context, including review jobs that are also CI checks. */
export function ciSummary(statuses) {
  const checks = latestPerContext(statuses).map((s) => ({
    context: String(s.context ?? "ci").slice(0, 200),
    state: canonicalState(s.status ?? s.state),
  }));
  const failed = checks.filter((c) => c.state === "failure").map((c) => c.context);
  const running = checks.filter((c) => c.state === "pending").length;
  const has = (state) => checks.some((c) => c.state === state);
  // failure > pending > unknown > success > skipped; skipped only when every check is.
  const state = !checks.length
    ? "missing"
    : failed.length
      ? "failure"
      : running
        ? "pending"
        : has("unknown")
          ? "unknown"
          : has("success")
            ? "success"
            : "skipped";
  return { state, total: checks.length, running, failed };
}

/** A compact PR head read shared by the waits: both fields must be present or the forge is lying. */
function prHead(pr) {
  if (typeof pr?.head?.sha !== "string")
    throw new GiteaError("bad_response", "PR response has no head SHA");
  return pr.head.sha.toLowerCase();
}

/** Whether a PR can never change again: merged, or closed without a merge. */
function prTerminal(pr) {
  const state = String(pr?.state ?? "").toLowerCase();
  return pr?.merged === true ? "merged" : state === "closed" ? "closed without merge" : null;
}

async function headSha(api, number) {
  return prHead(await api.getPullRequest(number));
}

// ---- wait ----

function seconds(value, name, fallback, min, max) {
  if (value === undefined) return fallback;
  const n = Number(value);
  if (!Number.isInteger(n) || n < min) throw usage(`--${name} must be a whole number >= ${min}`);
  return Math.min(n, max);
}

/** The cap for this call: --max, never above ARGUS_TASK_WAIT_MAX_S (or the default). */
export function waitCap(option, env) {
  const configured = seconds(
    env.ARGUS_TASK_WAIT_MAX_S || undefined,
    "max",
    DEFAULT_MAX_S,
    1,
    CEILING_MAX_S,
  );
  return seconds(option, "max", configured, 1, configured);
}

/**
 * How long to wait before the next check: 3, 6, 12, 24 s and then the configured interval, which
 * is the ceiling. A merge or a finished CI arrives in seconds instead of after a full interval,
 * and a long wait still settles at the cheap rate.
 */
export function pollDelay(attempt, capMs) {
  return Math.min(capMs, FAST_POLL_MS * 2 ** Math.min(attempt, MAX_DOUBLINGS));
}

const SHA = /^[0-9a-f]{7,64}$/i;
const MAX_FAILED = 20; // the host accepts at most this many contexts of 100 printable ASCII
const contextName = (name) =>
  String(name)
    .replace(/[^\x20-\x7e]/g, "?")
    .slice(0, 100) || "?";
const short = (sha) => sha.slice(0, 7);

/**
 * One CI observation of the watched commit. `watch` pins the commit for the whole call: an
 * explicit --sha as given, else the stored one while the PR head still is it, else the PR head
 * at the first observation. The PR head is read afresh on every check; the wait is done only
 * when the checks on the watched commit have finished, or one has failed unless `--all`, and the
 * PR head still is that commit.
 */
async function checkCi(api, o, watch) {
  const pr = await api.getPullRequest(o.number);
  const head = prHead(pr);
  // A merged or closed PR can never produce another check: waiting on it would spin to the cap and
  // leave the worker stale exactly when the owner merged. Report it as a final state instead.
  const terminal = prTerminal(pr);
  if (terminal) {
    if (!watch.bound) {
      watch.bound = true;
      watch.sha ??= head;
    }
    return {
      done: true,
      status: terminal,
      sha: watch.sha,
      watched_sha: watch.sha,
      pr_head_sha: head,
      head_matches: head.startsWith(watch.sha),
      merged: pr.merged === true,
      pr_state: String(pr.state ?? "").toLowerCase(),
      ...(pr.merged_at ? { merged_at: pr.merged_at } : {}),
      ...(pr.merge_commit_sha ? { merge_commit_sha: pr.merge_commit_sha } : {}),
    };
  }
  if (!watch.bound) {
    watch.bound = true;
    if (watch.sha && !watch.explicit && !head.startsWith(watch.sha)) {
      watch.reboundFrom = watch.sha;
      watch.sha = null;
    }
    watch.sha ??= head;
  }
  const sha = watch.sha;
  watch.statuses = await api.ciStatuses(sha);
  const ci = ciSummary(watch.statuses);
  const headMatches = head.startsWith(sha); // an abbreviated --sha matches by prefix
  const evidence = {
    sha,
    watched_sha: sha,
    pr_head_sha: head,
    head_matches: headMatches,
    ...(watch.reboundFrom ? { rebound_from: watch.reboundFrom } : {}),
    ...ci,
  };
  if (!headMatches)
    return {
      done: false,
      status: `PR head ${short(head)} is not the watched ${short(sha)}`,
      ...evidence,
    };
  // Fail fast: the first failed check ends the wait unless --all asks for the whole run (spec 3.3).
  if (ci.failed.length && !o.all) return { done: true, ...evidence };
  if (ci.state !== "missing" && ci.running === 0) return { done: true, ...evidence };
  const failedSoFar = ci.failed.length ? `, ${ci.failed.length} failed` : "";
  const status =
    ci.state === "missing"
      ? "no checks reported yet"
      : `${ci.running} of ${ci.total} checks running${failedSoFar}`;
  return { done: false, status, ...evidence };
}

/**
 * `failureDiagnostics` stopped early enough that one more PR head read fits before `deadline`:
 * one request timeout, or half the time left when less remains.
 */
async function diagnose(api, sha, statuses, deadline, now) {
  const reserve = Math.min(PROBE_REQUEST_MS, (deadline - now()) / 2);
  api.deadline = { at: deadline - reserve, now };
  try {
    return await failureDiagnostics(api, sha, { statuses });
  } finally {
    api.deadline = { at: deadline, now };
  }
}

/**
 * A failed ci result made actionable in the same call: the failed checks and the bounded,
 * sanitized job-log excerpts of the watched commit, then one more PR head read. A push during
 * the fetch makes the failure an old head's: it is no outcome and the wait goes on (spec 3.3).
 * Out of time, the diagnostics are unavailable and the observed failure stands.
 */
async function ciFailure(api, o, check, watch, deadline, now) {
  // The PR head matched the watched (maybe abbreviated) sha: it is the full commit to filter by.
  const diagnostics = await diagnose(api, check.pr_head_sha, watch.statuses, deadline, now);
  const head = await headSha(api, o.number);
  if (!head.startsWith(check.sha)) {
    const { done: _, ...evidence } = check;
    return {
      done: false,
      status: `PR head ${short(head)} is not the watched ${short(check.sha)}`,
      ...evidence,
      pr_head_sha: head,
      head_matches: false,
    };
  }
  const running = check.running
    ? `; ${check.running} checks are still running on this commit and will be superseded by the new push`
    : "";
  return {
    ...check,
    diagnostics,
    action: `diagnostics holds the failed jobs' error lines for ${short(check.sha)}; for more, run argus-task ci-digest --sha ${check.sha} or the forge helper's job-logs; fix, push, then run wait ci again${running}`,
  };
}

const reviewTime = (r) => r.submitted_at ?? r.updated_at ?? r.created_at ?? null;

/** `wait merge`: done the moment the PR is merged; a closed PR is terminal too, without a merge. */
async function checkMerge(api, o) {
  const pr = await api.getPullRequest(o.number);
  const head = prHead(pr);
  const terminal = prTerminal(pr);
  return {
    done: terminal !== null,
    status: terminal ?? "not merged yet",
    sha: head,
    pr_head_sha: head,
    merged: pr.merged === true,
    pr_state: String(pr.state ?? "").toLowerCase(),
    ...(pr.merged_at ? { merged_at: pr.merged_at } : {}),
    ...(pr.merge_commit_sha ? { merge_commit_sha: pr.merge_commit_sha } : {}),
  };
}

/**
 * An agentic review already posted for the PR's current head ends a `wait review` at once: it
 * predates the wait's cursor in the normal case (wait ci returned after the bot commented).
 * A review for another head, or one without a parsable finding count, does not count.
 */
async function existingHeadReview(api, o) {
  const review = await api.reviewFindings(o.number);
  if (!review?.matches_head || typeof review.finding_count !== "number") return null;
  const count = review.finding_count;
  return {
    done: true,
    status: "agentic review already posted for the current head",
    kind: "agentic_review",
    comment_id: review.comment_id ?? null,
    head_sha: review.head_sha,
    finding_count: count,
    next:
      count > 0
        ? `fix the ${count} finding(s) in the review, push, then run wait ci again`
        : "the review has no findings: continue (argus-task pr-ready, then merge)",
  };
}

async function checkReview(api, o, since, { headReview = false } = {}) {
  if (headReview) {
    const existing = await existingHeadReview(api, o);
    if (existing) return existing;
  }
  const sinceMs = Date.parse(since);
  const comments = (await api.listComments(o.number, { since, all: true, limit: 50 })).items;
  const reviews = (await api.listReviews(o.number, { all: true, limit: 50 })).items;
  const items = [
    ...comments.map((c) => ({
      kind: isAgenticReviewComment(c.body) ? "agentic_review" : "comment",
      comment_id: c.id,
      author: c.user?.login ?? null,
      at: c.updated_at ?? c.created_at ?? null,
    })),
    ...reviews.map((r) => ({
      kind: "review",
      review_id: r.id,
      state: r.state ?? null,
      author: r.user?.login ?? null,
      at: reviewTime(r),
    })),
  ].filter((i) => Date.parse(i.at ?? "") > sinceMs);
  if (!items.length) return { done: false, status: "no new reviews or comments" };
  const cursor = items.reduce((max, i) => (i.at > max ? i.at : max), since);
  return { done: true, items, cursor };
}

async function wait(api, o, ctx) {
  const on = o.on;
  if (on !== "ci" && on !== "review" && on !== "merge")
    throw usage("wait takes ci, review or merge");
  if (on === "merge" && o.sha !== undefined) throw usage("wait merge takes no --sha");
  positiveNumber(o.number);
  const intervalMs =
    seconds(o.interval, "interval", DEFAULT_INTERVAL_S, MIN_INTERVAL_S, CEILING_MAX_S) * 1000;
  const capMs = waitCap(o.max, ctx.env) * 1000;
  const start = ctx.now();
  const ref = `#${o.number}`;
  const hasWaitingSink = waitingPaths(ctx).length > 0;
  // A re-call for the same condition keeps the original start, so the dashboard's
  // timer and the review cursor survive the cap.
  const previous = hasWaitingSink ? readWaitingRecord(ctx) : null;
  // A record with an outcome is a finished wait: only a pending one is continued.
  const same = previous?.on === on && previous?.ref === ref && !previous?.outcome;
  const since = same ? previous.since : new Date(start).toISOString();
  const cursor =
    on === "review" ? (o.since === undefined ? since : timestamp(o.since, "since")) : null;
  // Only a ci wait has a watched commit; a merge wait follows the PR state alone.
  const stored =
    on === "ci" && same && typeof previous.sha === "string" && SHA.test(previous.sha)
      ? previous.sha.toLowerCase()
      : null;
  const watch =
    on === "ci"
      ? {
          sha: o.sha === undefined ? stored : internals.commitSha(o.sha),
          explicit: o.sha !== undefined,
          bound: false,
          reboundFrom: null,
        }
      : null;
  // The waiting file is best effort: a failed write (or a symlink in the way) is skipped and
  // the wait goes on, the result being the same; the milestone is only lost.
  let published = null;
  const publish = () => {
    if (!hasWaitingSink) return;
    const sha = watch?.sha ?? null;
    if (published && published.sha === sha) return;
    if (writeWaitingRecord(ctx, { on, ref, since, ...(sha ? { sha } : {}) })) {
      published = { sha };
    }
  };
  // A finished ci wait leaves a terminal record: the same fields plus the outcome, so the host
  // can supersede the waiting milestone (spec 3.4). Best effort like the pending record.
  const finish = (check) => {
    if (!hasWaitingSink || on !== "ci" || !watch?.sha) return clear();
    // A merged or closed PR ends the wait without a CI state: there is no outcome to record, and
    // the terminal record's shape (3.4) must not gain a half-filled one.
    if (typeof check.state !== "string") return clear();
    const failed = check.failed.slice(0, MAX_FAILED).map(contextName);
    if (
      !writeWaitingRecord(ctx, {
        on,
        ref,
        since,
        sha: watch.sha,
        outcome: { state: check.state, failed },
      })
    ) {
      clear();
    }
  };
  const clear = () => {
    if (hasWaitingSink) clearWaitingRecords(ctx);
  };
  publish();
  // One deadline bounds the whole wait: every exchange (each page, the head lookup) checks it
  // before it starts and is cut to the time left. No retries inside a wait (the next check is
  // the retry), so there is no backoff to bound either.
  const deadline = start + capMs;
  // The first re-checks are fast (a merge or a finished CI is worth noticing in seconds); the
  // configured interval is the ceiling they settle on, never a floor.
  let attempt = 0;
  api.maxRetries = 0;
  api.timeoutMs = PROBE_REQUEST_MS;
  api.deadline = { at: deadline, now: ctx.now };
  const pending = (check) => {
    // The waiting file stays: the agent is expected to call again.
    const { done: _, ...rest } = check;
    return {
      code: EXIT.pending,
      result: {
        on,
        ref,
        waited_s: (ctx.now() - start) / 1000,
        cursor,
        ...rest,
        next: `still pending, nothing is lost: run the same command again (argus-task wait ${on} --pr ${o.number})`,
      },
    };
  };
  try {
    for (;;) {
      const steer = interruptAfter(ctx.dir, start);
      if (steer) {
        clear();
        return {
          code: EXIT.interrupted,
          result: { on, ref, interrupted: steer.reason, next: STEER_NEXT },
        };
      }
      let check;
      try {
        check =
          on === "ci"
            ? await checkCi(api, o, watch)
            : on === "merge"
              ? await checkMerge(api, o)
              : await checkReview(api, o, cursor, { headReview: o.since === undefined });
        // A check that finished after the budget is late: report pending, never success.
        if (check.done && ctx.now() >= deadline)
          check = { done: false, status: "wait budget spent" };
        else if (check.done && check.state === "failure")
          check = await ciFailure(api, o, check, watch, deadline, ctx.now);
      } catch (error) {
        if (!(error instanceof GiteaError)) throw error;
        if (error.code === "deadline_exceeded") return pending({ status: "wait budget spent" });
        if (!TRANSIENT.has(error.code)) throw error;
        check = { done: false, status: `forge not answering (${error.code}); will check again` };
      }
      publish();
      if (check.done) {
        finish(check);
        return {
          code: EXIT.ok,
          result: { on, ref, waited_s: (ctx.now() - start) / 1000, ...check },
        };
      }
      const nextCheck = ctx.now() + pollDelay(attempt++, intervalMs);
      for (;;) {
        if (ctx.now() >= deadline) return pending(check);
        if (ctx.now() >= nextCheck || interruptAfter(ctx.dir, start)) break;
        await ctx.sleep(MARKER_TICK_MS);
      }
    }
  } catch (error) {
    clear();
    throw error;
  } finally {
    api.deadline = null;
  }
}

// ---- pr-ready ----

const CHANGES_REQUESTED = new Set(["REQUEST_CHANGES", "CHANGES_REQUESTED"]);

/**
 * The forge agentic-review policy the Argus channel put in ARGUS_FORGE_REVIEW from the claim
 * (settings 3.12): "required" | "off". Unset means a standalone helper outside an Argus
 * session (legacy: --skip-review still applies). Anything else is unknown and fails closed
 * as required, and --skip-review never relaxes a delivered policy.
 */
export function reviewPolicy(env) {
  const v = env.ARGUS_FORGE_REVIEW;
  if (v === undefined || v === "") return "unset";
  return v === "off" ? "off" : "required";
}

/** Logins whose latest non-comment, non-dismissed review requests changes. */
async function changeRequesters(api, number) {
  const latest = new Map();
  const reviews = (await api.listReviews(number, { all: true, limit: 50 })).items;
  for (const r of reviews) {
    if (r.dismissed || !r.user?.login || r.state === "COMMENTED" || r.state === "COMMENT") continue;
    const prev = latest.get(r.user.login);
    if (!prev || (reviewTime(r) ?? "") >= (reviewTime(prev) ?? "")) latest.set(r.user.login, r);
  }
  return [...latest.values()]
    .filter((r) => CHANGES_REQUESTED.has(r.state))
    .map((r) => r.user.login);
}

async function prReady(api, o, ctx) {
  const policy = reviewPolicy(ctx.env);
  // Missing review is a reason only when policy requires one; an existing review is always read.
  const needsReview = policy === "required" || (policy === "unset" && !o["skip-review"]);
  const readsReview = policy !== "unset" || !o["skip-review"];
  // One bounded pass: a slow forge ends the call as pending instead of hitting the tool timeout.
  const start = ctx.now();
  api.timeoutMs = PROBE_REQUEST_MS;
  api.deadline = { at: start + PR_READY_MAX_S * 1000, now: ctx.now };
  try {
    return await prReadyPass(api, o, ctx, { policy, needsReview, readsReview });
  } catch (error) {
    if (error instanceof GiteaError && error.code === "deadline_exceeded")
      return {
        code: EXIT.pending,
        result: {
          number: o.number,
          ready: null,
          next: `the forge did not answer within ${PR_READY_MAX_S} s; run the same command again (argus-task pr-ready --pr ${o.number})`,
        },
      };
    throw error;
  } finally {
    api.deadline = null;
  }
}

async function prReadyPass(api, o, ctx, { policy, needsReview, readsReview }) {
  const pr = await api.getPullRequest(o.number);
  const head = pr?.head?.sha;
  if (typeof head !== "string") throw new GiteaError("bad_response", "PR response has no head SHA");
  const reasons = [];
  const ci = ciSummary(await api.ciStatuses(head));
  if (ci.state === "pending") reasons.push("ci_running");
  if (ci.state === "failure") reasons.push("ci_failed");
  if (ci.state === "unknown") reasons.push("ci_unknown");
  if (ci.state === "missing") reasons.push("ci_missing");
  let review = null;
  if (readsReview) {
    review = await api.reviewFindings(pr.number);
    // reviewFindings reads the PR again: a push in between would mix two heads' evidence.
    if (review.head_sha !== head) reasons.push("head_moved");
    else if (review.matches_head && review.finding_count > 0) reasons.push("review_findings");
    else if (needsReview && (!review.matches_head || review.finding_count === null))
      reasons.push("review_missing");
  }
  const requesters = await changeRequesters(api, pr.number);
  if (requesters.length) reasons.push("changes_requested");
  if (pr.mergeable === false) reasons.push("not_mergeable");
  // A push during any read above leaves evidence for an old head: check the head once more.
  // A failed or head-less read propagates, so the result never claims a head it did not confirm.
  const final = (await api.getPullRequest(o.number))?.head?.sha;
  if (typeof final !== "string")
    throw new GiteaError("bad_response", "PR response has no head SHA");
  if (final !== head && !reasons.includes("head_moved")) reasons.push("head_moved");
  return {
    code: reasons.length ? EXIT.not_ready : EXIT.ok,
    result: {
      number: pr.number,
      head_sha: head,
      ready: !reasons.length,
      reasons,
      review_policy: policy,
      ci,
      review: review && {
        matches_head: review.matches_head,
        finding_count: review.finding_count,
        reason: review.reason,
      },
      changes_requested_by: requesters,
    },
  };
}

// ---- merge ----

const MERGEABLE_STATES = new Set(["clean", "has_hooks"]);
// GitHub's mergeable_state values that no wait can fix: the author or a reviewer must act.
const MERGE_BLOCKED = {
  blocked:
    "branch protection or required reviews block the merge; satisfy them, then run merge again",
  behind:
    "the branch is behind its base; run argus-task deliver to rebase and push, then merge again",
  dirty: "the branch conflicts with its base; run argus-task deliver to rebase, then merge again",
  draft: "the pull request is a draft; mark it ready, then run merge again",
};

/**
 * CI states of the head with contradictory check runs reconciled. A check run that is not
 * `completed` but already carries a conclusion (PR 428: in_progress, success, completed_at) is
 * believed only when its own workflow run, read from the forge, is completed and successful for
 * this exact head. Anything else stays `unknown`, never success.
 */
async function authoritativeCi(api, sha, statuses) {
  const runs = new Map();
  const resolved = [];
  for (const s of Array.isArray(statuses) ? statuses : []) {
    if (!s?.contradictory) {
      resolved.push(s);
      continue;
    }
    let ok = false;
    if (s.run_id) {
      if (!runs.has(s.run_id)) runs.set(s.run_id, await api.getRun(s.run_id));
      const run = runs.get(s.run_id);
      ok =
        run?.status === "completed" &&
        run.conclusion === "success" &&
        typeof run.head_sha === "string" &&
        run.head_sha.toLowerCase() === sha.toLowerCase();
    }
    resolved.push({ ...s, state: ok ? "success" : "unknown", contradictory: !ok });
  }
  return {
    ...ciSummary(resolved),
    contradictory: resolved.filter((s) => s.contradictory).map((s) => contextName(s.context)),
  };
}

/** One look at the PR head: `blockers` end the call, `waiting` keeps it going, none means merge. */
async function mergeGates(api, pr, head, { needsReview }) {
  const blockers = [];
  const waiting = [];
  const statuses = await api.ciStatuses(head);
  const ci = await authoritativeCi(api, head, statuses);
  if (ci.state === "failure") blockers.push("ci_failed");
  else if (ci.state === "skipped") blockers.push("ci_not_executed");
  else if (ci.state === "pending") waiting.push("ci_running");
  else if (ci.state === "missing") waiting.push("ci_missing");
  else if (ci.state === "unknown")
    waiting.push(ci.contradictory.length ? "ci_contradictory" : "ci_unknown");
  const evidence = { ci };
  if (blockers.length) return { blockers, waiting, evidence, statuses };
  const review = await api.reviewFindings(pr.number);
  evidence.review = {
    matches_head: review.matches_head,
    finding_count: review.finding_count,
    reason: review.reason,
  };
  if (review.head_sha !== head) waiting.push("head_moved");
  else if (review.matches_head && review.finding_count > 0) blockers.push("review_findings");
  else if (needsReview && (!review.matches_head || review.finding_count === null))
    waiting.push("review_missing");
  const requesters = await changeRequesters(api, pr.number);
  if (requesters.length) {
    blockers.push("changes_requested");
    evidence.changes_requested_by = requesters;
  }
  if (blockers.length || waiting.length) return { blockers, waiting, evidence };
  // Branch rules last: GitHub reports `blocked` while checks or reviews are still outstanding.
  const state = typeof pr.mergeable_state === "string" ? pr.mergeable_state : null;
  evidence.mergeable_state = state;
  if (state !== null && Object.hasOwn(MERGE_BLOCKED, state)) blockers.push(`merge_${state}`);
  else if (pr.mergeable === false) blockers.push("not_mergeable");
  else if (state !== null ? !MERGEABLE_STATES.has(state) : pr.mergeable !== true)
    waiting.push("mergeability_unknown");
  return { blockers, waiting, evidence };
}

const BLOCKER_ACTION = {
  ci_not_executed: "every check was skipped, which is not execution; make the required checks run",
  review_findings: "resolve the agentic review findings for this head, push, then run merge again",
  changes_requested: "address the standing changes-requested review, push, then run merge again",
  not_mergeable: "the forge reports the PR as not mergeable; fix it, then run merge again",
};
const ciFailedAction = (head) =>
  `diagnostics holds the failed jobs' error lines for ${short(head)}; for more, run argus-task ci-digest --sha ${head}; fix, push with argus-task deliver, then run merge again`;

/**
 * `merge`: wait for the exact head's checks, apply the review policy and the forge's branch rules,
 * merge once at that head and read the forge back. It only acts on the channel's per-attempt
 * merge authorization (argus-merge-auth.ts), checked before any request; `wait merge` stays an
 * observation. A merged PR is reported as it is, so a re-run after a cap, a steer or an ambiguous
 * PUT never merges twice.
 */
async function mergePr(api, o, ctx) {
  const number = positiveNumber(o.number);
  const method = token(o["merge-method"] ?? "merge", "merge-method", /^(merge|squash|rebase)$/);
  const pinned = o.sha === undefined ? null : commitSha(o.sha).toLowerCase();
  requireMergeAuthorization(ctx.env, { number });
  const approvedSha = (ctx.env.ARGUS_MERGE_APPROVED_SHA ?? "").trim().toLowerCase() || null;
  // An unset or unknown forge review policy counts as required: it never drops a gate.
  const needsReview = reviewPolicy(ctx.env) !== "off";
  const intervalMs =
    seconds(o.interval, "interval", DEFAULT_INTERVAL_S, MIN_INTERVAL_S, CEILING_MAX_S) * 1000;
  const start = ctx.now();
  const deadline = start + waitCap(o.max, ctx.env) * 1000;
  const ref = `#${number}`;
  const hasWaitingSink = waitingPaths(ctx).length > 0;
  const previous = hasWaitingSink ? readWaitingRecord(ctx) : null;
  const since =
    previous?.on === "merge" && previous?.ref === ref && !previous?.outcome
      ? previous.since
      : new Date(start).toISOString();
  const note = (write) => {
    if (!hasWaitingSink) return;
    if (write) writeWaitingRecord(ctx, { on: "merge", ref, since });
    else clearWaitingRecords(ctx);
  };
  const base = () => ({ on: "merge", ref, waited_s: (ctx.now() - start) / 1000 });
  const done = (pr, extra) => {
    note(false);
    return {
      code: EXIT.ok,
      result: {
        ...base(),
        merged: true,
        pr_head_sha: pr.head?.sha ?? null,
        merge_commit_sha: pr.merge_commit_sha ?? null,
        ...(pr.merged_at ? { merged_at: pr.merged_at } : {}),
        ...extra,
      },
    };
  };
  const stop = (code, result) => {
    note(code === EXIT.pending);
    return { code, result: { ...base(), merged: false, ...result } };
  };
  api.maxRetries = 0;
  api.timeoutMs = PROBE_REQUEST_MS;
  api.deadline = { at: deadline, now: ctx.now };
  note(true);
  let attempt = 0;
  let status = "starting";
  try {
    for (;;) {
      if (interruptAfter(ctx.dir, start)) {
        note(false);
        return {
          code: EXIT.interrupted,
          result: { on: "merge", ref, merged: false, interrupted: "steer", next: STEER_NEXT },
        };
      }
      let observation = null;
      let gatedHead = null;
      let merging = false;
      try {
        const pr = await api.getPullRequest(number);
        const head = prHead(pr);
        const terminal = prTerminal(pr);
        if (terminal === "merged") {
          if (!pr.merge_commit_sha)
            throw new GiteaError("bad_response", "merged PR has no merge commit SHA");
          return done(pr, { already_merged: true });
        }
        if (terminal)
          return stop(EXIT.not_ready, {
            blocked: ["pr_closed"],
            pr_head_sha: head,
            action:
              "the PR was closed without a merge; do not recreate it, report it to the orchestrator",
          });
        if (pinned && !head.startsWith(pinned))
          return stop(EXIT.not_ready, {
            blocked: ["head_moved"],
            pr_head_sha: head,
            action: `the PR head is no longer ${short(pinned)}; re-run the gates on the new head and call merge without --sha`,
          });
        if (approvedSha && head.toLowerCase() !== approvedSha)
          return stop(EXIT.not_ready, {
            blocked: ["independent_review_head_mismatch"],
            pr_head_sha: head,
            approved_head_sha: approvedSha,
            action: `independent review approved ${short(approvedSha)}, not ${short(head)}; run independent review on the live head before merging`,
          });
        gatedHead = head;
        const gates = await mergeGates(api, pr, head, { needsReview });
        let diagnostics;
        if (gates.blockers[0] === "ci_failed") {
          // Same diagnostics and head re-read as a failed wait ci (spec 3.3): a push during the
          // fetch makes it an old head's failure, and the new head is gated instead.
          diagnostics = await diagnose(api, head, gates.statuses, deadline, ctx.now);
          const now = await headSha(api, number);
          if (now !== head) observation = { waiting: ["head_moved"], pr_head_sha: now };
        }
        if (observation) {
          // the head moved under a failed check: re-gate it at the next check
        } else if (gates.blockers.length)
          return stop(EXIT.not_ready, {
            blocked: gates.blockers,
            pr_head_sha: head,
            ...gates.evidence,
            ...(diagnostics ? { diagnostics } : {}),
            action:
              gates.blockers[0] === "ci_failed"
                ? ciFailedAction(head)
                : (BLOCKER_ACTION[gates.blockers[0]] ??
                  MERGE_BLOCKED[gates.evidence.mergeable_state]),
          });
        else if (gates.waiting.length) {
          observation = { waiting: gates.waiting, pr_head_sha: head, ...gates.evidence };
        } else {
          // Every gate holds for `head`; merge only if it still is the head and time is left.
          const confirmed = await api.getPullRequest(number);
          if (confirmed.head?.sha !== head || prTerminal(confirmed)) {
            observation = { waiting: ["head_moved"], pr_head_sha: prHead(confirmed) };
          } else if (interruptAfter(ctx.dir, start) || ctx.now() >= deadline) {
            observation = { waiting: ["budget_spent"], pr_head_sha: head };
          } else {
            api.deadline = { at: ctx.now() + 30_000, now: ctx.now };
            requireMergeAuthorization(ctx.env, { number, sha: head });
            merging = true;
            const readback = await api.mergePullRequest(number, {
              sha: head,
              merge_method: method,
            });
            return done(readback, {
              merged_this_call: true,
              merge_method: method,
              ...gates.evidence,
            });
          }
        }
      } catch (error) {
        if (!(error instanceof GiteaError)) throw error;
        if (error.code === "deadline_exceeded") observation = { waiting: ["budget_spent"] };
        else if (TRANSIENT.has(error.code)) observation = { waiting: [`forge_${error.code}`] };
        else if (error.code === "merge_queue_only")
          return stop(EXIT.not_ready, {
            blocked: ["merge_queue_only"],
            pr_head_sha: gatedHead,
            action:
              "the project's merge queue merges this PR, not you: do not retry or ask; complete the task with the PR open and Argus hands this head to the queue",
          });
        else if (merging) {
          // The forge refused the PUT or the PR changed under it: read it before deciding.
          api.deadline = { at: ctx.now() + PROBE_REQUEST_MS, now: ctx.now };
          const now = await api.getPullRequest(number);
          if (now.merged === true && now.merge_commit_sha)
            return done(now, { already_merged: true });
          const moved = prTerminal(now) === null && gatedHead !== null && prHead(now) !== gatedHead;
          if (!moved)
            return stop(EXIT.not_ready, {
              blocked: ["merge_refused"],
              error: errorPayload(error),
              action:
                "the forge refused the merge at this head; read the PR, re-run the gates, then run merge again",
            });
          observation = { waiting: ["head_moved"], pr_head_sha: prHead(now) };
        } else throw error;
      }
      status = observation.waiting.join(", ");
      if (ctx.now() >= deadline)
        return stop(EXIT.pending, {
          ...observation,
          status,
          next: `still pending, nothing is lost: run the same command again (argus-task merge --pr ${number})`,
        });
      api.deadline = { at: deadline, now: ctx.now };
      const nextCheck = ctx.now() + pollDelay(attempt++, intervalMs);
      for (;;) {
        if (ctx.now() >= deadline)
          return stop(EXIT.pending, {
            ...observation,
            status,
            next: `still pending, nothing is lost: run the same command again (argus-task merge --pr ${number})`,
          });
        if (ctx.now() >= nextCheck || interruptAfter(ctx.dir, start)) break;
        await ctx.sleep(MARKER_TICK_MS);
      }
    }
  } catch (error) {
    note(false);
    throw error;
  } finally {
    api.deadline = null;
  }
}

// ---- ci-digest ----

/** Error-looking lines plus the tail, cleaned and deduplicated, newest kept within `budget`. */
export function digestLog(text, budget) {
  const lines = text
    .split(/\r?\n/)
    .map((l) => l.replace(ANSI, "").replace(TIMESTAMP, "").trimEnd())
    .filter(Boolean);
  const picked = new Set();
  lines.forEach((l, i) => {
    if (ERROR_LINE.test(l) || i >= lines.length - TAIL_LINES) picked.add(l);
  });
  const kept = [];
  let bytes = 0;
  for (const line of [...picked].reverse()) {
    const size = Buffer.byteLength(line) + 1;
    if (bytes + size > budget) return { text: kept.reverse().join("\n"), truncated: true };
    kept.push(line);
    bytes += size;
  }
  return { text: kept.reverse().join("\n"), truncated: false };
}

const failed = (x) => FAILED_STATES.has(x.conclusion ?? x.status);

/** Forge text made safe to print: no escape or control sequences, secret-looking values redacted. */
export function sanitize(text) {
  let s = String(text).replace(ANSI, "").replace(CONTROL, "");
  for (const [pattern, replacement] of SECRETS) s = s.replace(pattern, replacement);
  return s;
}

const oneLine = (v) =>
  typeof v === "string" ? sanitize(v.replace(/\s+/g, " ")).slice(0, 200) : null;

/** `url` when it is a short https link on the forge's own host, else undefined. */
function safeLink(api, url) {
  if (typeof url !== "string" || url.length > LINK_CHARS || sanitize(url) !== url) return undefined;
  let u;
  try {
    u = new URL(url);
  } catch {
    return undefined;
  }
  const hosts = new Set();
  for (const base of [api.repository?.origin, api.base])
    try {
      hosts.add(new URL(base).host);
    } catch {}
  return u.protocol === "https:" && !u.username && !u.password && hosts.has(u.host)
    ? url
    : undefined;
}

/**
 * Bounded, sanitized evidence of why CI failed on exactly `sha`: an excerpt of every failed job
 * of the failed runs for that head, and, given `statuses`, the failed checks with a forge link.
 * Runs for any other head are ignored. A forge error never throws: an unreadable log is a note
 * on its excerpt, an unreadable run or job list is `diagnostics_unavailable`.
 */
export async function failureDiagnostics(
  api,
  sha,
  { budget = DIGEST_BYTES, statuses, runId } = {},
) {
  const head = sha ? sha.toLowerCase() : null;
  const out = { head_sha: head, failed_runs: 0, excerpts: [], truncated: false };
  if (statuses)
    out.checks = latestPerContext(statuses)
      .filter((s) => canonicalState(s.status ?? s.state) === "failure")
      .slice(0, MAX_FAILED)
      .map((s) => {
        const link = safeLink(api, s.target_url);
        return {
          context: contextName(sanitize(s.context ?? "ci")),
          state: "failure",
          ...(link ? { link } : {}),
        };
      });
  const unavailable = (error) => {
    if (!(error instanceof GiteaError)) throw error;
    out.diagnostics_unavailable ??= error.code;
  };
  let runs = [];
  try {
    runs =
      runId !== undefined
        ? [await api.getRun(runId)]
        : (await api.listRuns({ headSha: head, all: true, limit: 50 })).items;
  } catch (error) {
    unavailable(error);
  }
  if (head)
    runs = runs.filter((r) => typeof r?.head_sha === "string" && r.head_sha.toLowerCase() === head);
  runs = runs.filter(failed);
  out.failed_runs = runs.length;
  const jobs = [];
  for (const run of runs)
    try {
      for (const job of (await api.listJobs(run.id, { all: true, limit: 50 })).items.filter(failed))
        jobs.push({ run, job });
    } catch (error) {
      unavailable(error);
    }
  const excerpts = out.excerpts;
  const size = (v) => Buffer.byteLength(JSON.stringify(v));
  // The budget bounds the printed value: the envelope, every excerpt's fields and the
  // escaped text all count.
  let left = budget - size({ ...out, truncated: true });
  let truncated = false;
  for (const { run, job } of jobs) {
    const link = safeLink(api, job.html_url) ?? safeLink(api, run.html_url);
    const excerpt = {
      run_id: run.id,
      job_id: job.id,
      job: oneLine(job.name),
      step: oneLine((job.steps ?? []).find(failed)?.name),
      ...(link ? { link } : {}),
      text: "",
    };
    const room = left - size(excerpt) - (excerpts.length ? 1 : 0);
    if (room < MIN_EXCERPT_BYTES) {
      truncated = true;
      break;
    }
    const chunks = [];
    try {
      await api.jobLogs(job.id, { maxBytes: LOG_BYTES, sink: (c) => chunks.push(Buffer.from(c)) });
      const log = sanitize(Buffer.concat(chunks).toString("utf8"));
      // JSON escaping can grow the text; shrink the raw budget until the escaped text fits.
      for (let raw = room; raw > 0; raw -= Math.max(16, size(excerpt.text) - 2 - room)) {
        const d = digestLog(log, raw);
        excerpt.text = d.text;
        truncated ||= d.truncated;
        if (size(excerpt.text) - 2 <= room) break;
      }
    } catch (error) {
      if (!(error instanceof GiteaError)) throw error;
      excerpt.note = `log not read: ${error.code}`;
    }
    if (size(excerpt) + (excerpts.length ? 1 : 0) > left) {
      truncated = true;
      break;
    }
    excerpts.push(excerpt);
    left -= size(excerpt) + (excerpts.length > 1 ? 1 : 0);
  }
  out.truncated = truncated;
  return out;
}

const FULL_SHA = /^(?:[0-9a-f]{40}|[0-9a-f]{64})$/i;

async function ciDigest(api, o) {
  const targets = [o.number, o["run-id"], o.sha].filter((v) => v !== undefined);
  if (targets.length !== 1) throw usage("ci-digest takes one of --pr N, --sha SHA or --run-id ID");
  if (o.sha !== undefined && !FULL_SHA.test(o.sha)) throw usage("--sha must be a full commit SHA");
  const budget = seconds(o["max-bytes"], "max-bytes", DIGEST_BYTES, 256, 64 * 1024);
  const sha = o["run-id"] !== undefined ? null : (o.sha ?? (await headSha(api, o.number)));
  const result = await failureDiagnostics(api, sha, { budget, runId: o["run-id"] });
  return { code: EXIT.ok, result };
}

// ---- deliver ----

const GIT_STDERR_BYTES = 160;
const GIT_OPERATIONS = [
  ["rebase-merge", "rebase"],
  ["rebase-apply", "rebase"],
  ["MERGE_HEAD", "merge"],
  ["CHERRY_PICK_HEAD", "cherry-pick"],
  ["REVERT_HEAD", "revert"],
];

const CLOSING_REF =
  /\b(close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b(?::[ \t]*|[ \t]+)((?:[\w.-]+\/[\w.-]+)?#\d+|https?:\/\/[^\s/]+\/[\w.-]+\/[\w.-]+\/(?:issues|pulls?)\/\d+)/i;

/**
 * The first GitHub closing keyword followed by an issue or PR reference in a PR body
 * (`delivery.pr_body_refs_only`, settings 3.17), or null. Matches anywhere, including code
 * fences. Keep in step with `argus_api.tasks.pr_body.closing_reference`; both read
 * fixtures/pr-body-refs/cases.json.
 */
export function closingReference(body) {
  const m = CLOSING_REF.exec(body);
  return m ? { keyword: m[1], ref: m[2] } : null;
}

/** A GiteaError that carries the one command to run next, emitted as `action`. */
function failure(code, message, action) {
  const error = new GiteaError(code, message);
  error.action = action;
  return error;
}

const OPERATION_ABORT = {
  rebase: "git rebase --abort",
  merge: "git merge --abort",
  "cherry-pick": "git cherry-pick --abort",
  revert: "git revert --abort",
};
const COMMIT_ACTION =
  'run `git add -A && git commit -m "<message>"`, then run `argus-task deliver` again';
const BRIDGE_COMMIT_ACTION =
  'run `argus-task commit --message "<message>" --all` (or `--path <file>`), then run `argus-task deliver` again';

function commitActionFor(env) {
  return hasDeliverBridge(env) ? BRIDGE_COMMIT_ACTION : COMMIT_ACTION;
}

/** The next step for an error with no specific one, by code; emitted as `action`. */
function defaultAction(error, env = process.env) {
  if (typeof error?.action === "string") return error.action;
  switch (error?.code) {
    case "usage":
      return "fix the arguments (see `argus-task --help`) and run the command again";
    case "policy_denied":
      return "pass --repository URL for the task's repository, or set ARGUS_REPOSITORY_URL, then run the command again";
    case "git_failed":
      return "run `git status` and `git fetch origin`, fix what they report, then run `argus-task deliver` again";
    case "dirty_worktree":
      return commitActionFor(env);
    case "network_error":
    case "server_error":
    case "rate_limited":
    case "ambiguous":
      return "run the same command again in a few seconds";
    default:
      return "run the same command again; if it fails again, report the error message in your reply";
  }
}

/** A git failure as a thrown error: stable code, subcommand, exit status, bounded stderr. */
function gitError(args, error) {
  const status = typeof error?.status === "number" ? error.status : null;
  const stderr = String(error?.stderr ?? "")
    .trimEnd()
    .slice(0, GIT_STDERR_BYTES);
  return new GiteaError(
    "git_failed",
    `git ${args[0]} failed (exit ${status ?? "unknown"})${stderr ? `: ${stderr}` : ""}`,
  );
}

function gitStep(git, args, cwd) {
  try {
    return git(args, cwd);
  } catch (error) {
    throw gitError(args, error);
  }
}

/** The merge, rebase, cherry-pick or revert already in progress in this worktree, or null. */
function operationInProgress(git, cwd, only) {
  for (const [name, operation] of GIT_OPERATIONS) {
    if (only && operation !== only) continue;
    const path = gitStep(git, ["rev-parse", "--git-path", name], cwd);
    if (existsSync(resolve(cwd, path))) return operation;
  }
  return null;
}

// ---- pre-push checks ----
// Before deliver publishes a branch it runs these checks, then the repository's own
// .githooks/pre-push, on the exact commit it is about to push. Worker checkouts do not enable
// that hook in Git (their core.hooksPath is the Argus commit hook), so the gate lives here.
// The scan is never left to the hook: a scanner that is not installed means a required check
// cannot run, and deliver fails closed.
const PRE_PUSH_CHECKS = [
  // First and cheap: a stray or misplaced file is named with its fix, not buried in check-changed output.
  {
    name: "path check",
    argv: ["python3", "scripts/check_paths.py", "--json"],
    violations: true,
    // Argus-specific: a repository without the script has no path policy, so the check is
    // reported as not applicable. A script that is present always runs and fails closed.
    onlyIfPresent: "scripts/check_paths.py",
  },
  { name: "make check-changed", argv: ["make", "check-changed"] },
  { name: "gitleaks", argv: ["gitleaks", "version"], probe: true },
  { name: "make secret-scan", argv: ["make", "secret-scan"] },
];
const PRE_PUSH_TIMEOUT_MS = 40 * 60_000;
const PRE_PUSH_OUTPUT_BYTES = 2048;
const PRE_PUSH_READ_BYTES = 64 * 1024 * 1024;
// A fresh task checkout has no installed dependencies, so a check fails on a missing module or tool.
// The first matching signature names the sync to run; nothing runs it, and the online install is
// the fix (never --offline).
const UV_SYNC = "uv sync --frozen --all-packages --group dev";
const PNPM_INSTALL = "pnpm install --frozen-lockfile";
const SYNC_SIGNATURES = [
  { pattern: /No module named 'prometheus_client'/, commands: [UV_SYNC] },
  { pattern: /ModuleNotFoundError: No module named 'argus_\w+'/, commands: [UV_SYNC] },
  { pattern: /Failed to spawn: `(?:ruff|ty|pytest)`/, commands: [UV_SYNC] },
  {
    pattern: /\b(?:biome: not found|Command "biome" not found)/,
    commands: [PNPM_INSTALL],
  },
  {
    pattern: /\b(?:tsc: not found|Command "tsc" not found)/,
    commands: [PNPM_INSTALL],
  },
  {
    pattern: /\b(?:vitest: not found|Command "vitest" not found)/,
    commands: [PNPM_INSTALL],
  },
  {
    pattern: /\b(?:vite: not found|Command "vite" not found)/,
    commands: [PNPM_INSTALL],
  },
  {
    pattern: /\b(?:openapi-typescript: not found|Command "openapi-typescript" not found)/,
    commands: [PNPM_INSTALL],
  },
  { pattern: /ERR_PNPM_NO_OFFLINE_TARBALL/, commands: [PNPM_INSTALL] },
  { pattern: /Network connectivity is disabled/, commands: [UV_SYNC, PNPM_INSTALL] },
];
// System/runtime binaries that belong in the base or project runtime image, never a workspace sync.
const MISSING_TOOL_SIGNATURES = [
  {
    pattern:
      /\b(pnpm|uv|node|python3|make|gitleaks|git): (?:not found on PATH|command not found|not found)\b/,
    tool: (m) => m[1],
    reason: (tool) => `${tool} is not installed on PATH`,
  },
  {
    pattern: /Corepack is about to download\b[^\n]*\bpnpm\b/i,
    tool: () => "pnpm",
    reason: () => "pnpm is a Corepack download shim rather than a pre-installed standalone binary",
  },
];
// Network/DNS failures inside an offline sandbox (e.g. Codex --unshare-net) when tools ARE installed.
const NETWORK_FAILURE_PATTERNS = [
  /\bERR_PNPM_FETCH\b/,
  /\b(?:ENOTFOUND|EAI_AGAIN|ECONNREFUSED|ETIMEDOUT)\b/,
  /Temporary failure in name resolution/,
  /Failed to download `[^`]+`/,
  /error sending request for url\b/i,
];

/** Missing runtime tool named in a check's output, or null when the failure is not a missing image tool. */
function missingRuntimeTool(output) {
  for (const sig of MISSING_TOOL_SIGNATURES) {
    const m = sig.pattern.exec(output);
    if (m) {
      const tool = sig.tool(m);
      return { tool, reason: sig.reason(tool) };
    }
  }
  return null;
}

/** The action that names the sync for a failed check's output, or undefined when no signature matches. */
function syncAction(output) {
  const signature = SYNC_SIGNATURES.find((s) => s.pattern.test(output));
  if (signature) {
    const commands = signature.commands.map((c) => `\`${c}\``).join(" and ");
    return `run ${commands} from the workspace root, then run \`argus-task deliver\` again; do not use --offline and do not skip the gate`;
  }
  if (NETWORK_FAILURE_PATTERNS.some((p) => p.test(output))) {
    return "required tools are present but a check tried to reach the network (offline sandbox or unsynced dependencies); sync dependencies where network is permitted or fix the offline dependency issue, then run `argus-task deliver` again";
  }
  return undefined;
}

/** Real timer; returns its cancel. Tests inject one to fire the check timeout on demand. */
const startTimer = (ms, fire) => {
  const timer = setTimeout(fire, ms);
  return () => clearTimeout(timer);
};

/** The last `max` bytes of a file as text. */
function fileTail(path, max) {
  const fd = openSync(path, "r");
  try {
    const { size } = fstatSync(fd);
    const buf = Buffer.alloc(Math.min(size, max));
    readSync(fd, buf, 0, buf.length, size - buf.length);
    return buf.toString("utf8");
  } finally {
    closeSync(fd);
  }
}

// Holds the read end of a pipe from deliver and kills the check's group when it closes: deliver
// can be killed outright (a tool timeout), and the check is outside its process group. A shell,
// not Node: the Codex sandbox forbids the socket calls Node makes on a piped stdin.
const WATCHER = 'read -r _; kill -s KILL -- "-$1"';

/**
 * Run one check in `cwd`: `{status, output, timedOut}`, or `{startError}` when it cannot start.
 * It gets its own process group, killed whole when the check ends, times out or deliver itself
 * ends in any way; only a child that starts a session of its own escapes that. Output goes to a
 * file: a pipe would stay open for as long as any stray child holds it. Input comes from a file:
 * Node's pipes are sockets, and in the Codex sandbox a Node hook reads those as empty.
 */
export async function runCheck(argv, cwd, env, { input, timer = startTimer } = {}) {
  // The hook unsets the git variables a hook inherits; a check's own git must act on this worktree.
  const childEnv = Object.fromEntries(
    Object.entries(env).filter(([key]) => !key.startsWith("GIT_")),
  );
  const dir = mkdtempSync(join(tmpdir(), "argus-check-"));
  const log = join(dir, "output");
  const out = openSync(log, "wx", 0o600);
  writeFileSync(join(dir, "input"), input ?? "", { flag: "wx", mode: 0o600 });
  const stdin = openSync(join(dir, "input"), "r");
  try {
    let child;
    try {
      child = spawn(argv[0], argv.slice(1), {
        cwd,
        env: childEnv,
        detached: true,
        stdio: [stdin, out, out],
      });
    } catch (error) {
      return { startError: error.code ?? error.message }; // some failures throw instead of emitting
    }
    const done = new Promise((settle) => {
      child.once("error", (error) => settle({ startError: error.code ?? error.message }));
      child.once("exit", (status) => settle({ status }));
    });
    if (child.pid === undefined) return await done;
    const killGroup = () => {
      try {
        process.kill(-child.pid, "SIGKILL");
      } catch {} // the group is gone
    };
    const watcher = spawn("/bin/sh", ["-c", WATCHER, "sh", String(child.pid)], {
      env: {},
      detached: true,
      stdio: ["pipe", "ignore", "ignore"],
    });
    watcher.on("error", () => {});
    watcher.stdin.on("error", () => {});
    let timedOut = false;
    const cancel = timer(PRE_PUSH_TIMEOUT_MS, () => {
      timedOut = true;
      killGroup();
    });
    const { status } = await done;
    cancel();
    killGroup();
    watcher.kill("SIGKILL");
    return { status, timedOut, output: fileTail(log, PRE_PUSH_READ_BYTES) };
  } finally {
    closeSync(stdin);
    closeSync(out);
    rmSync(dir, { recursive: true, force: true });
  }
}

/** True when anything, even a dangling symlink, is at the path: only a clear absence is "not applicable". */
function pathExists(path) {
  try {
    lstatSync(path);
    return true;
  } catch (e) {
    return e?.code !== "ENOENT" && e?.code !== "ENOTDIR";
  }
}

/** The `[{path, rule, action}]` list `check_paths.py --json` prints, or null when the output is not that. */
function parseViolations(output) {
  try {
    const list = JSON.parse(output.slice(output.indexOf("[")));
    return Array.isArray(list) ? list : null;
  } catch {
    return null;
  }
}

const HOOK_PATH = ".githooks/pre-push";
// Session variables a repository hook has no use for: Git's own, Argus's (proxy lease, merge
// authorization, bridge), the engines', and anything named like a credential (spec 3.14).
const HOOK_ENV_DROPPED =
  /^(?:GIT_|ARGUS_|CLAUDE|CODEX|ANTHROPIC_|OPENAI_|KUBECONFIG$)|TOKEN|SECRET|PASSW|CREDENTIAL|COOKIE|AUTH|API_?KEY|(?:^|_)KEY$/i;
const URL_USERINFO = /:\/\/[^\s/@]*@/;

// The worker git front refuses a commit, also one a hook makes in a repository of its own, without.
const HOOK_ENV_KEPT = new Set(["ARGUS_GIT_AUTHOR_NAME", "ARGUS_GIT_AUTHOR_EMAIL"]);

function hookEnv(env) {
  return Object.fromEntries(
    Object.entries(env).filter(
      ([key, value]) =>
        HOOK_ENV_KEPT.has(key) || (!HOOK_ENV_DROPPED.test(key) && !URL_USERINFO.test(value ?? "")),
    ),
  );
}

/** `{mode, oid}` of the hook in commit `rev`, or null when that commit has none. */
function hookEntry(git, top, rev) {
  const line = gitStep(git, ["ls-tree", rev, "--", HOOK_PATH], top);
  const [mode, , oid] = line.split(/\s/);
  return line ? { mode, oid } : null;
}

/**
 * The repository pre-push hook as a check, or null when there is none. The worktree is known to
 * be HEAD; a hook that is not HEAD's regular executable file is refused, never skipped (spec 3.14).
 */
function repositoryHook(git, top, ctx, push, report) {
  const entry = hookEntry(git, top, push.head);
  let base;
  try {
    base = hookEntry(git, top, "FETCH_HEAD");
  } catch {} // no fetched base to compare with
  const changed =
    base !== undefined && (base?.oid !== entry?.oid || base?.mode !== entry?.mode)
      ? { changed_from_base: true }
      : {};
  const file = join(top, HOOK_PATH);
  const refuse = (reason, fix = "make it a regular executable file or remove it") => {
    const action = `${fix}; ${commitActionFor(ctx.env)}`;
    throw failure(
      "pre_push_hook_unsafe",
      `${HOOK_PATH} ${reason}; it was not run and nothing was pushed`,
      action,
    );
  };
  const stat = (path) => {
    try {
      return lstatSync(path);
    } catch (error) {
      if (error?.code === "ENOENT" || error?.code === "ENOTDIR") return null;
      throw error;
    }
  };
  const onDisk = stat(file);
  if (!entry && !onDisk) {
    report.repository_hook = {
      path: HOOK_PATH,
      status: "absent",
      ...changed,
      note: "only the built-in checks ran; they do not show that repository-specific gates ran",
    };
    return null;
  }
  if (stat(dirname(file))?.isSymbolicLink()) refuse("is below a symlinked .githooks");
  if (!entry) refuse("is not tracked at HEAD", "commit it or delete it");
  if (!onDisk?.isFile()) refuse("is not a regular file");
  let executable = entry.mode === "100755";
  try {
    accessSync(file, fsc.X_OK);
  } catch {
    executable = false;
  }
  if (!executable)
    refuse(
      "is not executable, so Git would silently skip it",
      `run \`chmod +x ${HOOK_PATH}\`, or remove it`,
    );
  if (ctx.uid === 0) refuse("does not run as root", "run argus-task as the unprivileged task user");
  // What Git gives the hook of `git push origin <branch>`. For a branch already at HEAD Git lists
  // no ref; nothing says that push was checked, so the whole branch is, as if it were new.
  const ref = `refs/heads/${push.branch}`;
  const published = push.remoteSha === push.head;
  const old = push.remoteSha === null || published ? "0".repeat(push.head.length) : push.remoteSha;
  const url = gitStep(git, ["remote", "get-url", "--push", "origin"], top);
  report.repository_hook = {
    path: HOOK_PATH,
    status: "not_run",
    ...(published ? { already_published: true } : {}),
    ...changed,
  };
  return {
    name: HOOK_PATH,
    argv: [file, "origin", url.replace(/^(https?:\/\/)[^/@]*@/i, "$1")],
    env: hookEnv(ctx.env),
    input: `${ref} ${push.head} ${ref} ${old}\n`,
  };
}

/**
 * Run the pre-push checks, the repository hook last, on HEAD, the commit deliver is about to
 * push. `push` is `{branch, remoteSha, head?}`: the remote head read after the sync (null for a
 * new branch) and, when the host synced, the head it reported. Returns `{head}` when every check
 * passed, or `{failed}`. What was skipped and what the hook did go to `report`. Throws when the
 * tree is not clean at HEAD, a check cannot run, or HEAD, the branch, the tree or the Git
 * configuration changed while the checks ran (they would not describe the pushed commit).
 */
async function prePushChecks(git, cwd, ctx, push, report) {
  const commitAction = commitActionFor(ctx.env);
  const top = gitStep(git, ["rev-parse", "--show-toplevel"], cwd);
  const clean = () =>
    gitStep(git, ["status", "--porcelain", "--untracked-files=normal"], top) === "";
  const state = () => ({
    HEAD: gitStep(git, ["rev-parse", "HEAD"], top),
    "the branch": gitStep(git, ["symbolic-ref", "HEAD"], top),
    "the Git configuration": gitStep(git, ["config", "--list", "-z"], top),
  });
  const head = gitStep(git, ["rev-parse", "HEAD"], top);
  if (!clean())
    throw failure(
      "dirty_worktree",
      `the worktree has changes or untracked files; the pre-push checks need the exact commit; ${commitAction}`,
      commitAction,
    );
  const moved = (message) =>
    failure(
      "dirty_worktree",
      `${message}; nothing was pushed, run \`argus-task deliver\` again`,
      "run `argus-task deliver` again without editing files while it runs",
    );
  // Lower case is assume-unchanged, S is skip-worktree: status says nothing about these files.
  const hidden = gitStep(git, ["ls-files", "-v"], top)
    .split("\n")
    .find((line) => /^[a-zS] /.test(line));
  if (hidden) {
    const file = hidden.slice(2);
    const action = `run \`git update-index --no-assume-unchanged --no-skip-worktree ${file}\`, commit or restore what then shows as changed, and run \`argus-task deliver\` again`;
    throw failure(
      "dirty_worktree",
      `${file} is hidden from git status, so the checks may not see the commit; ${action}`,
      action,
    );
  }
  if (push.head !== undefined && push.head !== head)
    throw moved("HEAD is not the commit the host synced");
  const before = state();
  // Judged before the slow checks, so an unusable hook is reported at once.
  const hook = repositoryHook(git, top, ctx, { ...push, head }, report);
  for (const check of [...PRE_PUSH_CHECKS, ...(hook ? [hook] : [])]) {
    if (check.onlyIfPresent && !pathExists(resolve(top, check.onlyIfPresent))) {
      report.checks_not_applicable = [
        { check: check.name, reason: `${check.onlyIfPresent} not found` },
      ];
      continue;
    }
    if (check === hook) report.repository_hook.status = "failed"; // until it passed
    const r = await runCheck(check.argv, top, check.env ?? ctx.env, {
      input: check.input,
      timer: ctx.timer,
    });
    if (r.startError) {
      const missing = r.startError === "ENOENT" && check !== hook;
      throw failure(
        "pre_push_unavailable",
        missing
          ? `${check.argv[0]} is not installed, so ${check.name} cannot run; nothing was pushed`
          : `${check.name} cannot be started (${r.startError}); nothing was pushed`,
        check === hook
          ? `check that the interpreter on the first line of ${HOOK_PATH} exists in this image; do not push by other means`
          : `${check.argv[0]} is missing from this image: do not push by other means; report it in your reply as a blocker`,
      );
    }
    if (r.timedOut)
      return {
        failed: {
          check: check.name,
          exit: null,
          timed_out: true,
          output_tail: sanitize(r.output).slice(-PRE_PUSH_OUTPUT_BYTES),
          action: `${check.name} did not finish in ${PRE_PUSH_TIMEOUT_MS / 60_000} minutes and was killed; find what it waits for (a hook has no network), then run \`argus-task deliver\` again`,
        },
      };
    if (check.probe) {
      if (r.status !== 0)
        throw failure(
          "pre_push_unavailable",
          `${check.argv[0]} is unusable (exit ${r.status ?? "error"}), so ${check.name} cannot run; nothing was pushed`,
          `${check.argv[0]} failed its runtime probe in this image: do not push by other means; report it in your reply as a blocker`,
        );
      continue;
    }
    if (r.status !== 0) {
      const missingTool = missingRuntimeTool(r.output);
      if (missingTool)
        throw failure(
          "pre_push_unavailable",
          `${missingTool.reason}, so ${check.name} cannot run; nothing was pushed`,
          `${missingTool.tool} is missing or unusable in this image: do not push by other means; report it in your reply as a blocker`,
        );
      const failed = {
        check: check.name,
        exit: r.status,
        output_tail: sanitize(r.output).slice(-PRE_PUSH_OUTPUT_BYTES),
      };
      const violations = check.violations ? parseViolations(r.output) : null;
      if (violations?.length)
        return {
          failed: { ...failed, violations, action: violations.map((v) => v.action).join("; ") },
        };
      const sync = syncAction(r.output);
      return { failed: sync ? { ...failed, action: sync } : failed };
    }
  }
  const now = state();
  const changed = Object.keys(before).filter((what) => now[what] !== before[what]);
  if (!clean()) changed.push("the worktree");
  if (changed.length) throw moved(`${changed.join(" and ")} changed during the pre-push checks`);
  if (hook) report.repository_hook.status = "passed";
  return { head };
}

/** The head of `branch` on the remote right now, or null when the remote has no such branch. */
function remoteHead(git, cwd, branch) {
  const ref = `refs/heads/${branch}`;
  const line = gitStep(git, ["ls-remote", "origin", ref], cwd)
    .split("\n")
    .find((l) => l.split("\t")[1] === ref);
  return line ? line.split("\t")[0] : null;
}

const remoteMoved = (branch, detail) =>
  failure(
    "remote_moved",
    `origin/${branch} ${detail}; nothing was pushed`,
    "run `git fetch origin`, look at the commits on the remote branch, bring them into yours if they belong there, then run `argus-task deliver` again",
  );

const isAncestor = (git, cwd, sha, head) => {
  try {
    git(["merge-base", "--is-ancestor", sha, head], cwd);
    return true;
  } catch {
    return false; // also an object this clone does not have
  }
};

// The heads deliver replaced by a rebase and has not published yet, one ref each. A failed check
// in between must not leave a rewritten branch no later run may push. Same refs as the host bridge
// (relays/git_bridge.py), so a later attempt on either path sees them.
const replacedRefs = (branch) => `refs/argus/replaced/${branch}/`;

function replacedHeads(git, cwd, branch) {
  return gitStep(git, ["for-each-ref", "--format=%(objectname)", replacedRefs(branch)], cwd)
    .split("\n")
    .filter(Boolean);
}

/**
 * Refuse a push that would drop commits: the remote head must be in HEAD, or in what this branch
 * was before deliver rebased it. A fetched remote head proves neither. Returns whether the push
 * rewrites the remote branch.
 */
function checkRemoteHead(git, cwd, branch, remoteSha) {
  if (remoteSha === null || isAncestor(git, cwd, remoteSha, "HEAD")) return false;
  if (replacedHeads(git, cwd, branch).some((old) => isAncestor(git, cwd, remoteSha, old)))
    return true;
  throw remoteMoved(
    branch,
    `is at ${remoteSha.slice(0, 12)}, a commit this branch does not contain`,
  );
}

/** One line, at most 200 characters (PR steward spec 3.4). */
function undoNoteText(value) {
  const text = typeof value === "string" ? value.trim() : "";
  if (!text || text.length > 200 || /[\r\n]/.test(text))
    throw usage("--undo-note must be one non-empty line of at most 200 characters");
  return text;
}

/** Comment how to restore the old head after a push moved an open PR; never fails delivery. */
async function postUndoNote(api, number, reason, branch, oldHead, newHead, rebased) {
  const restore = rebased
    ? `git push --force-with-lease=${branch}:${newHead} origin ${oldHead}:refs/heads/${branch}`
    : `git revert --no-edit ${oldHead}..${newHead}`;
  const how = rebased
    ? "Restore the old head (the branch was rebased and pushed with lease):"
    : "Undo this push (fast-forward), then push:";
  const text = [
    `Automated push to \`${branch}\`: ${reason}`,
    "",
    `Old head: \`${oldHead}\``,
    `New head: \`${newHead}\``,
    "",
    how,
    "",
    "```",
    restore,
    "```",
  ].join("\n");
  try {
    await api.createComment(number, text);
    return "posted";
  } catch {
    return "failed";
  }
}

async function deliver(api, o, ctx) {
  if (!api && hasDeliverBridge(ctx.env)) return deliverViaBridge(o, ctx);
  const { git, cwd } = ctx;
  const commitAction = commitActionFor(ctx.env);
  const undoNote = o["undo-note"] === undefined ? undefined : undoNoteText(o["undo-note"]);
  // Before the branch check: a rebase in progress detaches HEAD, and we must not touch it.
  const pending = operationInProgress(git, cwd);
  if (pending)
    throw failure(
      "git_operation_in_progress",
      `a ${pending} is already in progress in this worktree; run \`${OPERATION_ABORT[pending]}\`, then run \`argus-task deliver\` again`,
      `run \`${OPERATION_ABORT[pending]}\`, then run \`argus-task deliver\` again`,
    );
  let branch = "";
  try {
    branch = git(["symbolic-ref", "-q", "--short", "HEAD"], cwd);
  } catch {
    // detached HEAD: symbolic-ref exits 1
  }
  if (!branch) {
    const action =
      "run `git switch -c <branch-name>` to keep the current commit on a branch, then run `argus-task deliver` again";
    throw failure(
      "detached_head",
      `deliver needs a checked-out branch but HEAD is detached; ${action}`,
      action,
    );
  }
  try {
    git(["rev-parse", "--verify", "-q", "HEAD"], cwd);
  } catch {
    throw failure(
      "unborn_branch",
      `branch ${branch} has no commits yet; ${commitAction}`,
      commitAction,
    );
  }
  if (gitStep(git, ["status", "--porcelain", "--untracked-files=no"], cwd) !== "")
    throw failure(
      "dirty_worktree",
      `the worktree has uncommitted or untracked changes; ${commitAction}`,
      commitAction,
    );
  // `delivery.pr_body_refs_only` (settings 3.17): refuse a closing keyword before anything
  // is pushed, created or updated. A PR body this call does not change is not read.
  const body = o["body-file"] === undefined ? undefined : readFileSync(o["body-file"], "utf8");
  const closing = ctx.env?.ARGUS_PR_BODY_REFS_ONLY === "on" ? closingReference(body ?? "") : null;
  if (closing) {
    const action = `replace it with 'Refs ${closing.ref}' in the body file and run argus-task deliver again`;
    throw failure(
      "pr_body_closing_keyword",
      `PR body uses the closing keyword '${closing.keyword} ${closing.ref}'; this project requires Refs-only PR bodies. Replace it with 'Refs ${closing.ref}' and run argus-task deliver again. Nothing was pushed or changed.`,
      action,
    );
  }
  const base =
    o.base === undefined
      ? (await api.getRepository()).default_branch
      : plainText(o.base, "base", 250);
  if (typeof base !== "string" || !base)
    throw new GiteaError("bad_response", "repository has no default branch");
  if (branch === base) throw usage(`deliver refuses to push the base branch ${base}`);
  gitStep(git, ["fetch", "--quiet", "origin", base], cwd);
  let rebased = false;
  let ancestor = true;
  try {
    git(["merge-base", "--is-ancestor", "FETCH_HEAD", "HEAD"], cwd);
  } catch (error) {
    if (error?.status !== 1) throw gitError(["merge-base"], error);
    ancestor = false;
  }
  if (!ancestor) {
    const changed = gitStep(git, ["status", "--porcelain", "--untracked-files=no"], cwd)
      .split("\n")
      .filter(Boolean)
      .map((line) => line.slice(3));
    if (changed.length)
      throw failure(
        "dirty_worktree",
        `${changed.length} changed path(s) block the rebase: ${changed.slice(0, 5).join(", ")}; ${commitAction}`,
        commitAction,
      );
    // Before the rebase: a rewritten branch must never exist without this record. On a conflict the
    // worker is asked to do the same rebase by hand.
    const old = gitStep(git, ["rev-parse", "HEAD"], cwd);
    gitStep(git, ["update-ref", `${replacedRefs(branch)}${old}`, old], cwd);
    try {
      git(["rebase", "--quiet", "FETCH_HEAD"], cwd);
    } catch (error) {
      // Only a rebase this invocation started (none existed before) is ours to abort.
      if (!operationInProgress(git, cwd, "rebase")) throw gitError(["rebase"], error);
      let conflicts = [];
      let failure = null;
      try {
        conflicts = git(["diff", "--name-only", "--diff-filter=U"], cwd)
          .split("\n")
          .filter(Boolean);
      } catch (diffError) {
        failure = gitError(["diff"], diffError);
      }
      try {
        git(["rebase", "--abort"], cwd);
      } catch (abortError) {
        throw gitError(["rebase --abort"], abortError);
      }
      if (failure) throw failure;
      if (!conflicts.length) throw gitError(["rebase"], error);
      return {
        code: EXIT.not_ready,
        result: {
          branch,
          base,
          reasons: ["rebase_conflict"],
          conflicts,
          action: `run \`git fetch origin && git rebase origin/${base}\`, resolve the conflicts in the listed files, \`git add\` them, run \`git rebase --continue\`, then run \`argus-task deliver\` again`,
        },
      };
    }
    rebased = true;
  }
  // After any rebase, so the checks run on the commit that is pushed.
  const remoteSha = remoteHead(git, cwd, branch);
  const rewritten = checkRemoteHead(git, cwd, branch, remoteSha);
  const report = {};
  const { failed, head } = await prePushChecks(git, cwd, ctx, { branch, remoteSha }, report);
  if (failed)
    return {
      code: EXIT.not_ready,
      result: {
        branch,
        base,
        reasons: ["pre_push_failed"],
        action: "fix the failing check, commit the fix, then run deliver again",
        ...report,
        ...failed,
      },
    };
  // The head the open PR had before this push; only read when an undo note may be needed.
  const before = undoNote === undefined ? undefined : await api.findOpenPullRequest(branch, base);
  // The lease is the remote head the checks were given. HEAD, not its SHA: the worker git front
  // accepts only branch sources, so the branch is read back to prove what was published.
  if (gitStep(git, ["rev-parse", "HEAD"], cwd) !== head)
    throw failure(
      "dirty_worktree",
      "HEAD changed after the pre-push checks; nothing was pushed",
      "run `argus-task deliver` again without committing while it runs",
    );
  const lease = `--force-with-lease=refs/heads/${branch}:${remoteSha ?? ""}`;
  try {
    git(["push", "--quiet", lease, "origin", `HEAD:refs/heads/${branch}`], cwd);
  } catch (error) {
    const now = remoteHead(git, cwd, branch);
    // The push can land and still report an error, such as a lost connection.
    if (now !== head) {
      if (now !== remoteSha) throw remoteMoved(branch, "moved while the checks ran");
      throw gitError(["push"], error);
    }
  }
  for (const old of replacedHeads(git, cwd, branch))
    gitStep(git, ["update-ref", "-d", `${replacedRefs(branch)}${old}`], cwd);
  const published = remoteHead(git, cwd, branch);
  if (published !== head)
    throw failure(
      "publish_mismatch",
      `origin/${branch} is at ${published?.slice(0, 12) ?? "no commit"} after the push, not at the verified commit ${head.slice(0, 12)}; no pull request was created or updated`,
      "run `argus-task deliver` again without committing or pushing while it runs",
    );
  const existing = before ?? (await api.findOpenPullRequest(branch, base));
  // `review.before_pr` (settings 3.14): the branch is pushed and Argus opens the PR once
  // independent review approves this exact head. A PR that already exists is kept current.
  if (!existing && ctx.env?.ARGUS_REVIEW_BEFORE_PR === "on")
    return {
      code: EXIT.ok,
      result: {
        pushed: true,
        pr: null,
        awaiting_review: true,
        head_sha: head,
        branch,
        base,
        rebased,
        ...report,
        sync: rebased
          ? `rebased the branch onto origin/${base}`
          : `branch already contains origin/${base}; no rebase needed`,
        next: "reply COMPLETE with this head_sha; Argus opens the PR after independent review approves it",
      },
    };
  let pr = existing;
  if (existing) {
    const update = {};
    if (o.title !== undefined) update.title = o.title;
    if (body !== undefined) update.body = body;
    if (Object.keys(update).length) pr = await api.updatePullRequest(existing.number, update);
  } else {
    const title = o.title ?? gitStep(git, ["log", "-1", "--format=%s"], cwd);
    pr = await api.createPullRequest({ title, head: branch, base, body: body ?? "" });
  }
  const oldHead = before?.head?.sha;
  const undo =
    undoNote !== undefined && oldHead && oldHead !== head
      ? await postUndoNote(api, before.number, undoNote, branch, oldHead, head, rewritten)
      : undefined;
  return {
    code: EXIT.ok,
    result: {
      url: pr.html_url ?? pr.url ?? null,
      number: pr.number,
      head_sha: head,
      branch,
      base,
      created: !existing,
      rebased,
      ...(undo ? { undo_note: undo } : {}),
      ...report,
      sync: rebased
        ? `rebased the branch onto origin/${base}`
        : `branch already contains origin/${base}; no rebase needed`,
    },
  };
}

// ---- attach and knowledge write ----
// The worker holds no Argus credential. `attach` copies the file into the bridge's spool
// directory, appends a request line, and waits for the receipt the Argus channel (host)
// writes after it stored and verified the bytes (spec 3.10). `knowledge write` does the same
// with a page body (spec 3.12). Keep the file names and the record shapes in step with
// argus-attach-relay.ts and argus-knowledge-relay.ts.

const ATTACH_PROTOCOL = 1;
const ATTACH_CAPABILITY = "artifact-attach";
const ATTACH_REQUESTS_FILE = "argus-task-attach.jsonl";
const ATTACH_RECEIPTS_FILE = "argus-task-attach-receipts.jsonl";
const ATTACH_STATUS_FILE = "argus-task-attach-status.json";
const ATTACH_SPOOL_DIR = "argus-task-attach-spool";
const ATTACH_ROLES = ["report", "delegate_report", "policy_snapshot", "qa_receipt", "other"];
const KNOWLEDGE_PROTOCOL = 1;
const KNOWLEDGE_CAPABILITY = "knowledge-write";
const KNOWLEDGE_REQUESTS_FILE = "argus-task-knowledge.jsonl";
const KNOWLEDGE_RECEIPTS_FILE = "argus-task-knowledge-receipts.jsonl";
const KNOWLEDGE_STATUS_FILE = "argus-task-knowledge-status.json";
const KNOWLEDGE_SPOOL_DIR = "argus-task-knowledge-spool";
const KNOWLEDGE_PROJECT = /^[a-z0-9][a-z0-9_-]{0,63}$/;
const GIT_BRIDGE_PROTOCOL = 1;
const GIT_BRIDGE_CAPABILITY = "git-write";
const GIT_BRIDGE_ENV = "ARGUS_GIT_BRIDGE_DIR";
const GIT_BRIDGE_DIR_NAME = "argus-task-git-bridge";
const GIT_REQUESTS_FILE = "argus-task-git.jsonl";
const GIT_RECEIPTS_FILE = "argus-task-git-receipts.jsonl";
const GIT_STATUS_FILE = "argus-task-git-status.json";
const GIT_SPOOL_DIR = "argus-task-git-spool";
const GIT_RESPONSES_DIR = "argus-task-git-responses";
const FORGE_READ_POLL_MS = 50;
const FORGE_READ_COMMANDS = new Set(["wait", "pr-ready", "ci-digest"]);
const RESPONSE_FILE_RE = /^[0-9a-f]{32}-[0-9a-f]{16}$/;
const SHA40 = /^[0-9a-f]{40}$/;
const ATTACH_BRIDGE = {
  type: "attach",
  capability: ATTACH_CAPABILITY,
  protocol: ATTACH_PROTOCOL,
  requests: ATTACH_REQUESTS_FILE,
  receipts: ATTACH_RECEIPTS_FILE,
  status: ATTACH_STATUS_FILE,
  spool: ATTACH_SPOOL_DIR,
  what: "file",
};
const KNOWLEDGE_BRIDGE = {
  type: "knowledge",
  capability: KNOWLEDGE_CAPABILITY,
  protocol: KNOWLEDGE_PROTOCOL,
  requests: KNOWLEDGE_REQUESTS_FILE,
  receipts: KNOWLEDGE_RECEIPTS_FILE,
  status: KNOWLEDGE_STATUS_FILE,
  spool: KNOWLEDGE_SPOOL_DIR,
  what: "page",
};
const GIT_BRIDGE = {
  type: "git",
  capability: GIT_BRIDGE_CAPABILITY,
  protocol: GIT_BRIDGE_PROTOCOL,
  requests: GIT_REQUESTS_FILE,
  receipts: GIT_RECEIPTS_FILE,
  status: GIT_STATUS_FILE,
  spool: GIT_SPOOL_DIR,
  what: "git operation",
};
const ATTACH_DEFAULT_WAIT_S = 20;
const ATTACH_POLL_MS = 500;
const ATTACH_CHUNK = 1024 * 1024;
const ARTIFACT_NAME = /^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$/;
const ARTIFACT_ID = /^[A-Za-z0-9_-]{1,64}$/;
const HEX32 = /^[0-9a-f]{32}$/;
const HEX64 = /^[0-9a-f]{64}$/;
const RECORD_ID = /^[A-Za-z0-9_-]{1,64}$/;
/** Error codes that mean "refused by policy or state": exit 12, not worth retrying unchanged. */
const BRIDGE_REFUSED = new Set([
  "symlink",
  "not_regular",
  "outside_roots",
  "bridge_file",
  "empty_file",
  "too_large",
  "stale_attempt",
  "wrong_task",
  "no_active_attempt",
  "attempt_ended",
  "attempt_completed",
  "invalid_request",
  "unsupported_protocol",
  "too_many",
  "read_only_task",
  "policy_denied",
  "commit_coauthor_trailer",
  "git_identity_missing",
  "protected_git_config",
  "branch_mismatch",
  "invalid_path",
  "protected_path",
  "outside_workspace",
  "nothing_to_commit",
  "dirty_worktree",
  "unborn_branch",
  "rebase_conflict",
  "head_mismatch",
  "remote_moved",
  "publish_mismatch",
  "pr_body_closing_keyword",
  "push_outgoing_trailer",
  "git_operation_in_progress",
  "workspace_invalid",
]);

class BridgeError extends Error {
  constructor(code, message, extra = {}) {
    super(message);
    this.code = code;
    this.extra = extra;
  }
}

/** An Argus artifact name from a file name; keep in step with artifactName() in argus.ts. */
export function artifactName(filename) {
  const base = filename.split(/[\\/]/).pop() ?? "";
  const clean = base
    .normalize("NFKD")
    .replace(/\p{M}+/gu, "")
    .replace(/[^A-Za-z0-9._-]+/g, "-")
    .replace(/^[._-]+/, "");
  if (clean.length <= 200) return clean || "attachment";
  const dot = clean.lastIndexOf(".");
  const ext = dot > 0 && clean.length - dot <= 20 ? clean.slice(dot) : "";
  const stem = ext ? clean.slice(0, dot) : clean;
  return stem.slice(0, 200 - ext.length) + ext;
}

/** The directory the host and this helper share (where argus-delegate writes its relay files). */
export function bridgeDir(env) {
  if (env.ARGUS_TASK_BRIDGE_DIR) return env.ARGUS_TASK_BRIDGE_DIR;
  if (env.ARGUS_TASK_LOG_FILE) return dirname(env.ARGUS_TASK_LOG_FILE);
  return dirname(env.ARGUS_MODEL_POLICY_FILE || "/workspace/agent/argus-model-policy.json");
}

/** Narrow per-attempt host git bridge directory (never `.git` or another workspace). */
export function gitBridgeDir(env) {
  if (env?.[GIT_BRIDGE_ENV]) return env[GIT_BRIDGE_ENV];
  return join(bridgeDir(env ?? {}), GIT_BRIDGE_DIR_NAME);
}

/** True when the host explicitly offered the git write bridge with sync + publish. */
function hasDeliverBridge(env) {
  const dir = env?.[GIT_BRIDGE_ENV];
  if (!dir) return false;
  const status = readJson(join(dir, GIT_STATUS_FILE));
  return Boolean(
    status &&
      status.v === GIT_BRIDGE_PROTOCOL &&
      status.capability === GIT_BRIDGE_CAPABILITY &&
      Array.isArray(status.operations) &&
      status.operations.includes("sync") &&
      status.operations.includes("publish"),
  );
}

/** True when the host explicitly offered strictly read-only mediated forge reads. */
function hasForgeReadBridge(env) {
  const dir = env?.[GIT_BRIDGE_ENV];
  if (!dir) return false;
  const status = readJson(join(dir, GIT_STATUS_FILE));
  return Boolean(
    status &&
      status.v === GIT_BRIDGE_PROTOCOL &&
      status.capability === GIT_BRIDGE_CAPABILITY &&
      Array.isArray(status.operations) &&
      status.operations.includes("forge_read"),
  );
}

async function sleepWithSignal(sleepFn, ms, signal) {
  if (!signal) return sleepFn(ms);
  if (signal.aborted) return;
  let onAbort;
  const aborted = new Promise((done) => {
    onAbort = () => done();
    signal.addEventListener("abort", onAbort, { once: true });
  });
  try {
    await Promise.race([sleepFn(ms), aborted]);
  } finally {
    signal.removeEventListener("abort", onAbort);
  }
}

function readBridgeResponseFile(dir, file, expectedBytes, expectedSha) {
  if (expectedBytes === 0) {
    if (expectedSha !== createHash("sha256").update(Buffer.alloc(0)).digest("hex"))
      throw new GiteaError("bad_response", "mediated forge response checksum mismatch");
    return Buffer.alloc(0);
  }
  if (typeof file !== "string" || !RESPONSE_FILE_RE.test(file))
    throw new GiteaError("bad_response", "mediated forge response file name is invalid");
  const full = join(dir, GIT_RESPONSES_DIR, file);
  let fd;
  try {
    fd = openSync(full, fsc.O_RDONLY | fsc.O_NOFOLLOW | fsc.O_NONBLOCK);
  } catch {
    throw new GiteaError("bad_response", "mediated forge response file is unreadable");
  }
  let buf;
  try {
    const st = fstatSync(fd);
    if (!st.isFile() || st.size !== expectedBytes)
      throw new GiteaError("bad_response", "mediated forge response size mismatch");
    buf = Buffer.alloc(expectedBytes);
    let offset = 0;
    while (offset < expectedBytes) {
      const n = readSync(fd, buf, offset, expectedBytes - offset, offset);
      if (n === 0) break;
      offset += n;
    }
    if (offset !== expectedBytes)
      throw new GiteaError("bad_response", "mediated forge response was cut short");
  } finally {
    closeSync(fd);
    try {
      rmSync(full, { force: true });
    } catch {
      // best effort cleanup
    }
  }
  const actualSha = createHash("sha256").update(buf).digest("hex");
  if (actualSha !== expectedSha)
    throw new GiteaError("bad_response", "mediated forge response checksum mismatch");
  return buf;
}

function mapForgeReadError(code, message, deadline) {
  const msg = String(message || "mediated forge read failed").slice(0, 300);
  if (deadline && deadline.now() >= deadline.at)
    return new GiteaError("deadline_exceeded", "deadline reached during mediated forge read");
  if (code === "forge_timeout") return Object.assign(new Error(msg), { name: "TimeoutError" });
  if (code === "forge_transport") return new GiteaError("network_error", msg);
  if (
    code === "policy_denied" ||
    code === "read_only_task" ||
    code === "wrong_task" ||
    code === "stale_attempt" ||
    code === "no_active_attempt"
  )
    return new GiteaError("policy_denied", msg);
  if (code === "limit_exceeded") return new GiteaError("limit_exceeded", msg);
  if (code === "too_many") return new GiteaError("rate_limited", msg);
  return new GiteaError("bad_response", msg);
}

/**
 * Mediated read-only fetch adapter over `ARGUS_GIT_BRIDGE_DIR` (`forge_read`).
 * Never opens sockets inside the sandbox; sends only GET paths inside the configured
 * repository to the host `GitBridgeRelay`, which executes them over the attempt's
 * Credential Proxy.
 */
function createBridgeFetch({ env, repository, now, sleep, getBase, getDeadline }) {
  const dir = gitBridgeDir(env);
  const spool = join(dir, GIT_SPOOL_DIR);
  const requestsFile = join(dir, GIT_REQUESTS_FILE);
  const receiptsFile = join(dir, GIT_RECEIPTS_FILE);
  return async (url, init = {}) => {
    const method = String(init?.method ?? "GET").toUpperCase();
    if (method !== "GET") throw policy("mediated forge read bridge allows GET only");
    const base = getBase();
    if (!base) throw policy("mediated forge read repository base is not configured");
    let targetUrl;
    let baseUrl;
    try {
      targetUrl = new URL(url);
      baseUrl = new URL(base);
    } catch {
      throw policy("API path must stay inside the configured repository");
    }
    if (
      targetUrl.protocol !== "https:" ||
      targetUrl.origin !== baseUrl.origin ||
      !targetUrl.pathname.startsWith(baseUrl.pathname)
    )
      throw policy("API path must stay inside the configured repository");
    const apiPath = targetUrl.pathname.slice(baseUrl.pathname.length);
    const query = Object.fromEntries(targetUrl.searchParams.entries());
    const signal = init?.signal;
    const deadline = getDeadline();
    if (deadline && deadline.now() >= deadline.at)
      throw new GiteaError("deadline_exceeded", "deadline reached before the request");
    if (signal?.aborted) {
      throw Object.assign(new Error("request timed out"), { name: "TimeoutError" });
    }

    let status;
    try {
      status = readGitBridgeStatus(dir, "forge_read");
    } catch (err) {
      throw new GiteaError(
        "policy_denied",
        err instanceof Error ? err.message : "mediated forge read bridge is unavailable",
      );
    }

    const start = now();
    const leftMs = deadline ? deadline.at - start : null;
    const reqTimeoutMs = Math.max(
      500,
      Math.min(PROBE_REQUEST_MS, leftMs !== null ? Math.floor(leftMs) : PROBE_REQUEST_MS),
    );
    const waitCapMs = leftMs !== null ? Math.max(1, leftMs) : reqTimeoutMs + 5000;

    const payload = { path: apiPath, query, repository, timeout_ms: reqTimeoutMs };
    const buf = Buffer.from(JSON.stringify(payload), "utf8");
    const { temp, bytes, sha256 } = writeSpoolBuffer(dir, buf, status.max_bytes);
    // Fresh request_id per call: polling must never return a cached earlier receipt.
    const request_id = randomBytes(16).toString("hex");
    const nonce = randomBytes(16).toString("hex");
    renameSync(temp, join(spool, nonce));
    let handle;
    try {
      handle = openSync(requestsFile, fsc.O_WRONLY | fsc.O_APPEND | fsc.O_NOFOLLOW);
    } catch {
      rmSync(join(spool, nonce), { force: true });
      throw new GiteaError("network_error", "mediated forge read request channel is not writable");
    }
    try {
      writeSync(
        handle,
        `${JSON.stringify({
          v: GIT_BRIDGE.protocol,
          type: GIT_BRIDGE.type,
          request_id,
          nonce,
          task_id: status.task_id,
          attempt: status.attempt,
          op: "forge_read",
          bytes,
          sha256,
          at: new Date(start).toISOString(),
        })}\n`,
      );
    } finally {
      closeSync(handle);
    }

    for (;;) {
      const mine = jsonLines(receiptsFile).find(
        (r) =>
          r.v === GIT_BRIDGE.protocol &&
          r.type === "receipt" &&
          r.nonce === nonce &&
          r.request_id === request_id,
      );
      if (mine) {
        if (mine.task_id !== status.task_id || mine.attempt !== status.attempt)
          throw new GiteaError("bad_response", "mediated forge receipt is for another attempt");
        if (mine.ok === false) {
          const e = mine.error ?? {};
          throw mapForgeReadError(e.code, e.message, deadline);
        }
        if (
          mine.ok !== true ||
          mine.op !== "forge_read" ||
          !Number.isInteger(mine.status) ||
          mine.status < 100 ||
          mine.status > 599 ||
          !Number.isSafeInteger(mine.response_bytes) ||
          mine.response_bytes < 0 ||
          typeof mine.response_sha256 !== "string" ||
          !HEX64.test(mine.response_sha256)
        )
          throw new GiteaError("bad_response", "mediated forge receipt is malformed");
        const bodyBytes = readBridgeResponseFile(
          dir,
          mine.response_file,
          mine.response_bytes,
          mine.response_sha256,
        );
        const headers =
          mine.headers && typeof mine.headers === "object" && !Array.isArray(mine.headers)
            ? mine.headers
            : {};
        const noBodyStatus = mine.status === 204 || mine.status === 304;
        return new Response(noBodyStatus ? null : bodyBytes, {
          status: mine.status,
          headers,
        });
      }
      const current = readJson(join(dir, GIT_STATUS_FILE));
      if (current?.task_id !== status.task_id || current?.attempt !== status.attempt)
        throw new GiteaError("policy_denied", "the attempt ended before the forge read completed");
      const elapsed = now() - start;
      if (deadline && deadline.now() >= deadline.at)
        throw new GiteaError(
          "deadline_exceeded",
          "deadline reached waiting for mediated forge read",
        );
      if (signal?.aborted || elapsed >= waitCapMs)
        throw Object.assign(new Error("request timed out"), { name: "TimeoutError" });
      const remaining = waitCapMs - elapsed;
      await sleepWithSignal(sleep, Math.min(FORGE_READ_POLL_MS, remaining), signal);
    }
  };
}

function allowedRoots(env) {
  const roots = (env.ARGUS_TASK_ATTACH_ROOTS || env.ARGUS_DELEGATE_ROOTS || "/workspace")
    .split(":")
    .filter(Boolean);
  const real = [];
  for (const root of roots) {
    try {
      real.push(realpathSync(root));
    } catch {
      // a root that does not exist allows nothing
    }
  }
  return real;
}

const inside = (root, file) => {
  const rel = relative(root, file);
  return rel !== "" && !rel.startsWith("..") && !isAbsolute(rel);
};

function readBridgeStatus(dir, bridge) {
  const missing = (why) =>
    new BridgeError(
      "prerequisite_missing",
      `capability ${bridge.capability} is not available: ${why}. The Argus channel must offer it for the active attempt (${join(dir, bridge.status)}); this image or channel may be too old, or no attempt is active. Nothing was stored; do not ask the orchestrator to read worker-local files.`,
      { capability: bridge.capability },
    );
  const status = readJson(join(dir, bridge.status));
  if (!status) throw missing("the channel's status file is absent or unreadable");
  if (status.capability !== bridge.capability)
    throw missing("the channel offers another capability");
  if (status.v !== bridge.protocol)
    throw missing(
      `${bridge.type} protocol ${status.v} is not supported (this helper speaks ${bridge.protocol})`,
    );
  if (
    typeof status.task_id !== "string" ||
    !status.task_id ||
    !Number.isSafeInteger(status.attempt) ||
    !Number.isSafeInteger(status.max_bytes)
  )
    throw missing("the channel's status file is malformed");
  return status;
}

function jsonLines(file) {
  let text;
  try {
    text = readFileSync(file, "utf8");
  } catch {
    return [];
  }
  const out = [];
  for (const line of text.split("\n")) {
    try {
      const rec = JSON.parse(line);
      if (rec && typeof rec === "object" && !Array.isArray(rec)) out.push(rec);
    } catch {
      // a torn or foreign line
    }
  }
  return out;
}

/** Open the file without following a final link, and check it is a plain file under a root. */
function openSource(file, roots, dir, maxBytes, bridgeSpec) {
  let linkStat;
  try {
    linkStat = lstatSync(file);
  } catch {
    throw new BridgeError("not_found", `no such file: ${file}`);
  }
  if (linkStat.isSymbolicLink())
    throw new BridgeError("symlink", "the path is a symbolic link; use the real file");
  let real;
  try {
    real = realpathSync(file);
  } catch {
    throw new BridgeError("not_found", `no such file: ${file}`);
  }
  if (!roots.some((root) => inside(root, real)))
    throw new BridgeError(
      "outside_roots",
      `the file is outside the allowed roots (${roots.join(", ") || "none"}); copy it under /workspace first`,
    );
  let bridge;
  try {
    bridge = realpathSync(dir);
  } catch {
    bridge = dir;
  }
  if (
    [bridgeSpec.requests, bridgeSpec.receipts, bridgeSpec.status].some(
      (n) => real === join(bridge, n),
    ) ||
    inside(join(bridge, bridgeSpec.spool), real)
  )
    throw new BridgeError("bridge_file", "the bridge's own files cannot be sent");
  let fd;
  try {
    fd = openSync(real, fsc.O_RDONLY | fsc.O_NOFOLLOW | fsc.O_NONBLOCK);
  } catch {
    throw new BridgeError("not_regular", "the file cannot be opened as a plain file");
  }
  const st = fstatSync(fd);
  if (!st.isFile()) {
    closeSync(fd);
    throw new BridgeError("not_regular", "the path is not a regular file");
  }
  if (st.size === 0) {
    closeSync(fd);
    throw new BridgeError("empty_file", "the file is empty; nothing to send");
  }
  if (st.size > maxBytes) {
    closeSync(fd);
    throw new BridgeError("too_large", `the file is ${st.size} bytes; the limit is ${maxBytes}`);
  }
  return { fd, st };
}

/** Copy the open file into a new spool file, hashing what was copied; the file must not change. */
function spoolCopy(fd, st, dest) {
  const out = openSync(dest, "wx", 0o644);
  const hash = createHash("sha256");
  const buf = Buffer.alloc(ATTACH_CHUNK);
  let total = 0;
  try {
    for (;;) {
      const n = readSync(fd, buf, 0, buf.length, total);
      if (n === 0) break;
      hash.update(buf.subarray(0, n));
      writeSync(out, buf, 0, n);
      total += n;
      if (total > st.size) break;
    }
  } finally {
    closeSync(out);
  }
  const after = fstatSync(fd);
  if (total !== st.size || after.size !== st.size || after.mtimeMs !== st.mtimeMs) {
    rmSync(dest, { force: true });
    throw new BridgeError(
      "file_changed",
      "the file changed while it was being read; retry once it is final",
    );
  }
  return hash.digest("hex");
}

/**
 * The worker-side check of a host receipt for this very request: nothing else is success.
 * Returns nothing for a valid success header; the caller checks its own fields.
 */
function checkReceiptHeader(rec, want, bridge) {
  const bad = (why) =>
    new BridgeError("invalid_receipt", `the channel's receipt is not valid: ${why}`);
  if (rec.v !== bridge.protocol || rec.type !== "receipt") throw bad("wrong record type");
  if (rec.task_id !== want.task_id || rec.attempt !== want.attempt)
    throw bad("it is for another task or attempt");
  if (rec.request_id !== want.request_id) throw bad("it is for another request");
  if (rec.ok === false) {
    const e = rec.error ?? {};
    const code = typeof e.code === "string" && /^[a-z_]{1,40}$/.test(e.code) ? e.code : "refused";
    throw new BridgeError(
      code,
      String(e.message ?? `the channel refused the ${bridge.what}`).slice(0, 300),
      { retryable: e.retryable === true, request_id: want.request_id },
    );
  }
  if (rec.ok !== true) throw bad("ok is missing");
  return bad;
}

function checkReceipt(rec, want) {
  const bad = checkReceiptHeader(rec, want, ATTACH_BRIDGE);
  if (typeof rec.artifact_id !== "string" || !ARTIFACT_ID.test(rec.artifact_id))
    throw bad("artifact_id is missing");
  if (typeof rec.name !== "string" || !ARTIFACT_NAME.test(rec.name)) throw bad("name is invalid");
  if (rec.bytes !== want.bytes) throw bad("bytes differ from the file");
  if (rec.sha256 !== want.sha256) throw bad("sha256 differs from the file");
  return {
    stored: true,
    task_id: rec.task_id,
    attempt: rec.attempt,
    artifact_id: rec.artifact_id,
    name: rec.name,
    role: ATTACH_ROLES.includes(rec.role) ? rec.role : null,
    bytes: rec.bytes,
    sha256: rec.sha256,
    duplicate: rec.duplicate === true,
    renamed: rec.renamed === true,
    request_id: want.request_id,
  };
}

function checkKnowledgeReceipt(rec, want) {
  const bad = checkReceiptHeader(rec, want, KNOWLEDGE_BRIDGE);
  const id = (v) => typeof v === "string" && RECORD_ID.test(v);
  if (rec.status !== "published" && rec.status !== "proposed") throw bad("status is invalid");
  if (rec.status === "published" ? !id(rec.page_id) : !id(rec.proposal_id))
    throw bad(rec.status === "published" ? "page_id is missing" : "proposal_id is missing");
  for (const key of ["project", "slug", "title"])
    if (typeof rec[key] !== "string" || !rec[key]) throw bad(`${key} is missing`);
  if (rec.bytes !== want.bytes) throw bad("bytes differ from the body");
  if (rec.sha256 !== want.sha256) throw bad("sha256 differs from the body");
  const published = rec.status === "published";
  return {
    stored: true,
    status: rec.status,
    task_id: rec.task_id,
    attempt: rec.attempt,
    page_id: published ? rec.page_id : null,
    proposal_id: published ? null : rec.proposal_id,
    revision: Number.isSafeInteger(rec.revision) ? rec.revision : null,
    project: rec.project,
    slug: rec.slug,
    title: rec.title,
    bytes: rec.bytes,
    sha256: rec.sha256,
    request_id: want.request_id,
    ...(published
      ? {}
      : { note: "proposed: the page is published when a reviewer accepts the proposal" }),
  };
}

/** A bridge failure the caller can retry or fix: the capability or a bridge file is unusable. */
const notAvailable = (bridge, why) =>
  new BridgeError(
    "prerequisite_missing",
    `capability ${bridge.capability} is not available: ${why}`,
    {
      capability: bridge.capability,
    },
  );

/**
 * Hand one spooled payload to the host and wait for its receipt. `temp` is the spooled copy
 * (already written, `want.sha256` its hash); `fields` ride in the request line; `check`
 * validates the receipt; `pending` is what is printed when the wait runs out.
 */
async function exchange(ctx, dir, bridge, { temp, want, fields, check, pending, capS, start }) {
  const spool = join(dir, bridge.spool);
  const receiptsFile = join(dir, bridge.receipts);
  const requestsFile = join(dir, bridge.requests);
  const receipts = () => jsonLines(receiptsFile).filter((r) => HEX32.test(r.request_id ?? ""));
  const done = receipts().find((r) => r.request_id === want.request_id && r.ok === true);
  if (done) {
    rmSync(temp, { force: true });
    return { code: EXIT.ok, result: check(done, want) };
  }
  // The same request already waiting for the host: wait for it, do not queue a second.
  const waiting = jsonLines(requestsFile).find(
    (r) =>
      r.type === bridge.type &&
      r.request_id === want.request_id &&
      HEX32.test(r.nonce ?? "") &&
      !receipts().some((x) => x.nonce === r.nonce),
  );
  let nonce;
  if (waiting) {
    rmSync(temp, { force: true });
    nonce = waiting.nonce;
  } else {
    nonce = randomBytes(16).toString("hex");
    renameSync(temp, join(spool, nonce));
    let handle;
    try {
      handle = openSync(requestsFile, fsc.O_WRONLY | fsc.O_APPEND | fsc.O_NOFOLLOW);
    } catch {
      rmSync(join(spool, nonce), { force: true });
      throw notAvailable(bridge, `the request file ${requestsFile} cannot be appended to`);
    }
    try {
      writeSync(
        handle,
        `${JSON.stringify({
          v: bridge.protocol,
          type: bridge.type,
          request_id: want.request_id,
          nonce,
          task_id: want.task_id,
          attempt: want.attempt,
          ...fields,
          bytes: want.bytes,
          sha256: want.sha256,
          at: new Date(ctx.now()).toISOString(),
        })}\n`,
      );
    } finally {
      closeSync(handle);
    }
  }
  for (;;) {
    const mine = receipts().find(
      (r) => r.nonce === nonce || (r.request_id === want.request_id && r.ok === true),
    );
    if (mine) return { code: EXIT.ok, result: check(mine, want) };
    const current = readJson(join(dir, bridge.status));
    if (current?.task_id !== want.task_id || current?.attempt !== want.attempt) {
      throw new BridgeError(
        "attempt_ended",
        `the attempt ended before the channel stored the ${bridge.what}`,
        { request_id: want.request_id },
      );
    }
    if (ctx.now() - start >= capS * 1000) {
      return {
        code: EXIT.pending,
        result: {
          stored: false,
          pending: true,
          task_id: want.task_id,
          attempt: want.attempt,
          ...pending,
          bytes: want.bytes,
          sha256: want.sha256,
          request_id: want.request_id,
          waited_s: (ctx.now() - start) / 1000,
          note: "no receipt yet: not stored until a receipt is printed; run the same command again",
        },
      };
    }
    await ctx.sleep(ATTACH_POLL_MS);
  }
}

const requestId = (...parts) =>
  createHash("sha256").update(parts.join("\n")).digest("hex").slice(0, 32);

/**
 * `attach --diff REF`: the diff of the working tree against REF (`git diff --binary`),
 * written into the spool directory and opened as the source. Nothing the worker names is
 * read, so the allowed roots do not apply; the bridge's own limits do.
 */
function diffSource(ref, spool, maxBytes) {
  if (!/^[A-Za-z0-9._/@^~+-]+$/.test(ref) || ref.startsWith("-"))
    throw usage("--diff must be a git ref such as origin/main");
  const raw = join(spool, `.diff-${randomBytes(8).toString("hex")}`);
  let out;
  try {
    out = openSync(raw, "wx", 0o600);
  } catch {
    throw new BridgeError("prerequisite_missing", `the spool directory ${spool} is not writable`);
  }
  try {
    const r = spawnSync("git", ["diff", "--binary", ref, "--"], {
      stdio: ["ignore", out, "pipe"],
      encoding: "utf8",
    });
    if (r.status !== 0)
      throw new BridgeError(
        "git_failed",
        `git diff ${ref} failed: ${String(r.stderr || r.error || "")
          .trim()
          .slice(0, 300)}`,
      );
  } catch (error) {
    closeSync(out);
    rmSync(raw, { force: true });
    throw error;
  }
  closeSync(out);
  const fd = openSync(raw, fsc.O_RDONLY | fsc.O_NOFOLLOW);
  rmSync(raw, { force: true });
  const st = fstatSync(fd);
  if (st.size === 0) {
    closeSync(fd);
    throw new BridgeError("empty_file", `no tracked changes against ${ref}; nothing to send`);
  }
  if (st.size > maxBytes) {
    closeSync(fd);
    throw new BridgeError("too_large", `the diff is ${st.size} bytes; the limit is ${maxBytes}`);
  }
  return { fd, st };
}

async function attach(_api, o, ctx) {
  if (o.diff !== undefined && o.file !== undefined)
    throw usage("attach takes --file or --diff, not both");
  if (o.file === undefined && o.diff === undefined)
    throw usage("attach requires --file ABSOLUTE_PATH or --diff REF");
  if (o.file !== undefined && !isAbsolute(o.file)) throw usage("--file must be an absolute path");
  if (o.role !== undefined && !ATTACH_ROLES.includes(o.role))
    throw usage(`--role must be one of ${ATTACH_ROLES.join(", ")}`);
  const capS =
    o.max === undefined
      ? Math.min(ATTACH_DEFAULT_WAIT_S, waitCap(undefined, ctx.env))
      : waitCap(o.max, ctx.env);
  const dir = bridgeDir(ctx.env);
  const status = readBridgeStatus(dir, ATTACH_BRIDGE);
  const name = artifactName(o.name ?? (o.diff !== undefined ? "changes.diff" : basename(o.file)));
  const role = o.role ?? null;
  const start = ctx.now();
  const spool = join(dir, ATTACH_SPOOL_DIR);
  const { fd, st } =
    o.diff !== undefined
      ? diffSource(o.diff, spool, status.max_bytes)
      : openSource(o.file, allowedRoots(ctx.env), dir, status.max_bytes, ATTACH_BRIDGE);
  const temp = join(spool, `.tmp-${randomBytes(8).toString("hex")}`);
  let sha;
  try {
    sha = spoolCopy(fd, st, temp);
  } catch (error) {
    if (error instanceof BridgeError) throw error;
    rmSync(temp, { force: true });
    throw notAvailable(ATTACH_BRIDGE, `the spool directory ${spool} is not writable`);
  } finally {
    closeSync(fd);
  }
  const want = {
    task_id: status.task_id,
    attempt: status.attempt,
    request_id: requestId(status.task_id, status.attempt, name, role ?? "", sha),
    bytes: st.size,
    sha256: sha,
  };
  return exchange(ctx, dir, ATTACH_BRIDGE, {
    temp,
    want,
    fields: { name, role },
    check: checkReceipt,
    pending: { name },
    capS,
    start,
  });
}

/** The page body from stdin, at most `max` bytes (one more is read to tell it is too long). */
function readStdinBody(ctx, max) {
  if (ctx.readStdin) return Buffer.from(ctx.readStdin());
  const chunks = [];
  let total = 0;
  const buf = Buffer.alloc(64 * 1024);
  while (total <= max) {
    let n;
    try {
      n = readSync(0, buf, 0, buf.length, null);
    } catch (error) {
      if (error.code === "EOF") break;
      if (error.code === "EAGAIN") continue;
      throw usage(`cannot read the body from stdin: ${error.code ?? error.message}`);
    }
    if (n === 0) break;
    chunks.push(Buffer.from(buf.subarray(0, n)));
    total += n;
  }
  return Buffer.concat(chunks);
}

async function knowledge(_api, o, ctx) {
  if (o.action !== "write")
    throw usage("knowledge needs an action: write (argus-task knowledge write --help)");
  const title = (o.title ?? "").trim();
  if (!title || title.length > 200) throw usage("--title is required (1 to 200 characters)");
  const summary = o.summary ?? "";
  if (summary.length > 500) throw usage("--summary is at most 500 characters");
  const reason = o.reason ?? "";
  if (reason.length > 2000) throw usage("--reason is at most 2000 characters");
  if (o.project !== undefined && !KNOWLEDGE_PROJECT.test(o.project))
    throw usage("--project must be a project slug (lowercase letters, digits, - and _)");
  if ((o["body-file"] === undefined) === (o["body-stdin"] !== true))
    throw usage("pass exactly one of --body-file PATH and --body-stdin");
  const capS =
    o.max === undefined
      ? Math.min(ATTACH_DEFAULT_WAIT_S, waitCap(undefined, ctx.env))
      : waitCap(o.max, ctx.env);
  const dir = bridgeDir(ctx.env);
  const status = readBridgeStatus(dir, KNOWLEDGE_BRIDGE);
  const tags = o.tag ?? [];
  const maxTags = Number.isSafeInteger(status.max_tags) ? status.max_tags : 20;
  const maxTag = Number.isSafeInteger(status.max_tag_length) ? status.max_tag_length : 64;
  if (tags.length > maxTags || tags.some((t) => !t || t.length > maxTag))
    throw usage(`--tag: at most ${maxTags} tags of 1 to ${maxTag} characters`);
  const start = ctx.now();
  const spool = join(dir, KNOWLEDGE_SPOOL_DIR);
  const temp = join(spool, `.tmp-${randomBytes(8).toString("hex")}`);
  let sha;
  let size;
  try {
    if (o["body-file"] !== undefined) {
      const { fd, st } = openSource(
        resolve(ctx.cwd, o["body-file"]),
        allowedRoots(ctx.env),
        dir,
        status.max_bytes,
        KNOWLEDGE_BRIDGE,
      );
      try {
        sha = spoolCopy(fd, st, temp);
        size = st.size;
      } finally {
        closeSync(fd);
      }
    } else {
      const body = readStdinBody(ctx, status.max_bytes);
      if (body.length === 0)
        throw new BridgeError("empty_file", "the body is empty; nothing to send");
      if (body.length > status.max_bytes)
        throw new BridgeError(
          "too_large",
          `the body is over ${status.max_bytes} bytes; the limit is ${status.max_bytes}`,
        );
      writeFileSync(temp, body, { flag: "wx", mode: 0o644 });
      sha = createHash("sha256").update(body).digest("hex");
      size = body.length;
    }
  } catch (error) {
    if (error instanceof BridgeError) throw error;
    rmSync(temp, { force: true });
    throw notAvailable(KNOWLEDGE_BRIDGE, `the spool directory ${spool} is not writable`);
  }
  const project = o.project ?? null;
  const want = {
    task_id: status.task_id,
    attempt: status.attempt,
    request_id: requestId(
      status.task_id,
      status.attempt,
      "knowledge",
      title,
      summary,
      tags.join("\u0000"),
      reason,
      project ?? "",
      sha,
    ),
    bytes: size,
    sha256: sha,
  };
  return exchange(ctx, dir, KNOWLEDGE_BRIDGE, {
    temp,
    want,
    fields: { title, summary, tags, reason, project },
    check: checkKnowledgeReceipt,
    pending: { title },
    capS,
    start,
  });
}

function readGitBridgeStatus(dir, op) {
  const status = readBridgeStatus(dir, GIT_BRIDGE);
  if (!Array.isArray(status.operations) || !status.operations.includes(op)) {
    throw notAvailable(GIT_BRIDGE, `operation ${op} is not offered for this attempt`);
  }
  return status;
}

function writeSpoolBuffer(dir, buf, maxBytes) {
  if (buf.length === 0) throw new BridgeError("empty_file", "payload is empty");
  if (buf.length > maxBytes)
    throw new BridgeError("too_large", `payload exceeds ${maxBytes} bytes`);
  const spool = join(dir, GIT_SPOOL_DIR);
  const temp = join(spool, `.tmp-${randomBytes(8).toString("hex")}`);
  try {
    writeFileSync(temp, buf, { flag: "wx", mode: 0o644 });
  } catch {
    rmSync(temp, { force: true });
    throw notAvailable(GIT_BRIDGE, `the spool directory ${spool} is not writable`);
  }
  return {
    temp,
    bytes: buf.length,
    sha256: createHash("sha256").update(buf).digest("hex"),
  };
}

function checkCommitReceipt(rec, want) {
  const bad = checkReceiptHeader(rec, want, GIT_BRIDGE);
  if (rec.op !== "commit") throw bad("op is not commit");
  if (typeof rec.sha !== "string" || !SHA40.test(rec.sha)) throw bad("sha is invalid");
  if (typeof rec.branch !== "string" || !rec.branch) throw bad("branch is missing");
  if (typeof rec.author_name !== "string" || typeof rec.author_email !== "string")
    throw bad("author attribution is missing");
  return {
    committed: true,
    task_id: rec.task_id,
    attempt: rec.attempt,
    sha: rec.sha,
    branch: rec.branch,
    subject: typeof rec.subject === "string" ? rec.subject : "",
    author_name: rec.author_name,
    author_email: rec.author_email,
    committer_name: typeof rec.committer_name === "string" ? rec.committer_name : rec.author_name,
    committer_email:
      typeof rec.committer_email === "string" ? rec.committer_email : rec.author_email,
    files: Array.isArray(rec.files) ? rec.files : [],
    request_id: want.request_id,
  };
}

function checkSyncReceipt(rec, want) {
  const bad = checkReceiptHeader(rec, want, GIT_BRIDGE);
  if (rec.op !== "sync") throw bad("op is not sync");
  if (typeof rec.head_sha !== "string" || !SHA40.test(rec.head_sha))
    throw bad("head_sha is invalid");
  if (rec.remote_sha !== null && !SHA40.test(rec.remote_sha ?? ""))
    throw bad("remote_sha is invalid");
  if (typeof rec.branch !== "string" || !rec.branch) throw bad("branch is missing");
  if (typeof rec.base !== "string" || !rec.base) throw bad("base is missing");
  return {
    branch: rec.branch,
    base: rec.base,
    head_sha: rec.head_sha,
    remote_sha: rec.remote_sha,
    rebased: rec.rebased === true,
  };
}

function checkPublishReceipt(rec, want) {
  const bad = checkReceiptHeader(rec, want, GIT_BRIDGE);
  if (rec.op !== "publish") throw bad("op is not publish");
  if (typeof rec.head_sha !== "string" || !SHA40.test(rec.head_sha))
    throw bad("head_sha is invalid");
  if (typeof rec.branch !== "string" || !rec.branch) throw bad("branch is missing");
  if (typeof rec.base !== "string" || !rec.base) throw bad("base is missing");
  const rebased = rec.rebased === true;
  if (rec.awaiting_review === true) {
    return {
      pushed: true,
      pr: null,
      awaiting_review: true,
      head_sha: rec.head_sha,
      branch: rec.branch,
      base: rec.base,
      rebased,
      sync: rebased
        ? `rebased the branch onto origin/${rec.base}`
        : `branch already contains origin/${rec.base}; no rebase needed`,
      next: "reply COMPLETE with this head_sha; Argus opens the PR after independent review approves it",
    };
  }
  return {
    url: rec.url ?? null,
    number: rec.number ?? null,
    head_sha: rec.head_sha,
    branch: rec.branch,
    base: rec.base,
    created: rec.created === true,
    rebased,
    ...(rec.undo_note ? { undo_note: rec.undo_note } : {}),
    sync: rebased
      ? `rebased the branch onto origin/${rec.base}`
      : `branch already contains origin/${rec.base}; no rebase needed`,
  };
}

async function commitCommand(_api, o, ctx) {
  const sources = [
    o.message !== undefined,
    o["message-file"] !== undefined,
    o["message-stdin"] === true,
  ].filter(Boolean).length;
  if (sources !== 1)
    throw usage(
      "commit requires exactly one of --message TEXT, --message-file PATH, --message-stdin",
    );
  const stageAll = o.all === true;
  const paths = o.path ?? [];
  if (stageAll && paths.length > 0) throw usage("pass either --all or --path PATH, not both");
  if (!stageAll && paths.length === 0)
    throw usage("commit requires --all or at least one --path PATH");
  const capS =
    o.max === undefined
      ? Math.min(ATTACH_DEFAULT_WAIT_S, waitCap(undefined, ctx.env))
      : waitCap(o.max, ctx.env);
  const dir = gitBridgeDir(ctx.env);
  const status = readGitBridgeStatus(dir, "commit");
  const start = ctx.now();
  let msgBuf;
  if (o.message !== undefined) {
    msgBuf = Buffer.from(o.message, "utf8");
  } else if (o["message-file"] !== undefined) {
    try {
      msgBuf = readFileSync(resolve(ctx.cwd, o["message-file"]));
    } catch {
      throw new BridgeError("not_found", `cannot read --message-file ${o["message-file"]}`);
    }
  } else {
    msgBuf = readStdinBody(ctx, status.max_bytes);
  }
  const { temp, bytes, sha256 } = writeSpoolBuffer(dir, msgBuf, status.max_bytes);
  let headBefore = "";
  try {
    headBefore = ctx.git(["rev-parse", "-q", "HEAD"], ctx.cwd);
  } catch {
    // unborn or unavailable
  }
  const want = {
    task_id: status.task_id,
    attempt: status.attempt,
    request_id: requestId(
      status.task_id,
      status.attempt,
      "commit",
      headBefore,
      stageAll ? "1" : "0",
      paths.join("\u0000"),
      sha256,
    ),
    bytes,
    sha256,
  };
  return exchange(ctx, dir, GIT_BRIDGE, {
    temp,
    want,
    fields: { op: "commit", all: stageAll, paths },
    check: checkCommitReceipt,
    pending: { op: "commit" },
    capS,
    start,
  });
}

async function deliverViaBridge(o, ctx) {
  const { git, cwd } = ctx;
  const commitAction = commitActionFor(ctx.env);
  const undoNote = o["undo-note"] === undefined ? undefined : undoNoteText(o["undo-note"]);
  const pending = operationInProgress(git, cwd);
  if (pending)
    throw failure(
      "git_operation_in_progress",
      `a ${pending} is already in progress in this worktree; run \`${OPERATION_ABORT[pending]}\`, then run \`argus-task deliver\` again`,
      `run \`${OPERATION_ABORT[pending]}\`, then run \`argus-task deliver\` again`,
    );
  let branch = "";
  try {
    branch = git(["symbolic-ref", "-q", "--short", "HEAD"], cwd);
  } catch {
    // detached HEAD
  }
  if (!branch) {
    const action =
      "run `git switch -c <branch-name>` to keep the current commit on a branch, then run `argus-task deliver` again";
    throw failure(
      "detached_head",
      `deliver needs a checked-out branch but HEAD is detached; ${action}`,
      action,
    );
  }
  try {
    git(["rev-parse", "--verify", "-q", "HEAD"], cwd);
  } catch {
    throw failure(
      "unborn_branch",
      `branch ${branch} has no commits yet; ${commitAction}`,
      commitAction,
    );
  }
  if (gitStep(git, ["status", "--porcelain", "--untracked-files=no"], cwd) !== "")
    throw failure(
      "dirty_worktree",
      `the worktree has uncommitted or untracked changes; ${commitAction}`,
      commitAction,
    );
  const body = o["body-file"] === undefined ? undefined : readFileSync(o["body-file"], "utf8");
  const closing = ctx.env?.ARGUS_PR_BODY_REFS_ONLY === "on" ? closingReference(body ?? "") : null;
  if (closing) {
    const action = `replace it with 'Refs ${closing.ref}' in the body file and run argus-task deliver again`;
    throw failure(
      "pr_body_closing_keyword",
      `PR body uses the closing keyword '${closing.keyword} ${closing.ref}'; this project requires Refs-only PR bodies. Replace it with 'Refs ${closing.ref}' and run argus-task deliver again. Nothing was pushed or changed.`,
      action,
    );
  }
  const reqBase = o.base === undefined ? null : plainText(o.base, "base", 250);
  if (reqBase && branch === reqBase)
    throw usage(`deliver refuses to push the base branch ${reqBase}`);
  const dir = gitBridgeDir(ctx.env);
  const status = readGitBridgeStatus(dir, "sync");
  readGitBridgeStatus(dir, "publish");
  const capS = waitCap(undefined, ctx.env);

  // Phase 1: host fetches origin/<base> and cleanly rebases if behind.
  // Both requests use a fresh id: HEAD alone does not say what the remote or the base look like
  // now, so an earlier receipt must never answer for this run.
  const syncBuf = Buffer.from(JSON.stringify({ base: reqBase }), "utf8");
  const syncSpool = writeSpoolBuffer(dir, syncBuf, status.max_bytes);
  const syncWant = {
    task_id: status.task_id,
    attempt: status.attempt,
    request_id: randomBytes(16).toString("hex"),
    bytes: syncSpool.bytes,
    sha256: syncSpool.sha256,
  };
  let synced;
  try {
    const res = await exchange(ctx, dir, GIT_BRIDGE, {
      temp: syncSpool.temp,
      want: syncWant,
      fields: { op: "sync" },
      check: checkSyncReceipt,
      pending: { op: "sync" },
      capS,
      start: ctx.now(),
    });
    if (res.code !== EXIT.ok) return res;
    synced = res.result;
  } catch (error) {
    if (error instanceof BridgeError && error.code === "rebase_conflict") {
      return {
        code: EXIT.not_ready,
        result: {
          branch,
          base: reqBase,
          reasons: ["rebase_conflict"],
          message: error.message,
          action:
            "resolve the merge conflicts with the base branch, commit the result, then run `argus-task deliver` again",
        },
      };
    }
    throw error;
  }

  // Phase 2: pre-push checks run inside the sandboxed container on the exact synced HEAD.
  const report = {};
  const { failed } = await prePushChecks(
    git,
    cwd,
    ctx,
    { branch: synced.branch, remoteSha: synced.remote_sha, head: synced.head_sha },
    report,
  );
  if (failed)
    return {
      code: EXIT.not_ready,
      result: {
        branch: synced.branch,
        base: synced.base,
        reasons: ["pre_push_failed"],
        action: "fix the failing check, commit the fix, then run deliver again",
        ...report,
        ...failed,
      },
    };

  // Phase 3: host verifies exact HEAD + clean tree + attribution, pushes, opens/updates PR.
  const pubPayload = {
    expected_head: synced.head_sha,
    expected_remote: synced.remote_sha,
    base: synced.base,
    title: o.title ?? null,
    body: body ?? null,
    undo_note: undoNote ?? null,
  };
  const pubBuf = Buffer.from(JSON.stringify(pubPayload), "utf8");
  const pubSpool = writeSpoolBuffer(dir, pubBuf, status.max_bytes);
  const pubWant = {
    task_id: status.task_id,
    attempt: status.attempt,
    request_id: randomBytes(16).toString("hex"),
    bytes: pubSpool.bytes,
    sha256: pubSpool.sha256,
  };
  const pubRes = await exchange(ctx, dir, GIT_BRIDGE, {
    temp: pubSpool.temp,
    want: pubWant,
    fields: { op: "publish" },
    check: checkPublishReceipt,
    pending: { op: "publish" },
    capS,
    start: ctx.now(),
  });
  if (pubRes.code !== EXIT.ok) return pubRes;
  return {
    code: EXIT.ok,
    result: {
      ...report,
      ...pubRes.result,
    },
  };
}

const COMMIT_HELP = `usage: argus-task commit (--message TEXT | --message-file PATH | --message-stdin)
         (--all | --path PATH...) [--max SECONDS]

Stage and commit changes in the task workspace through the host-validated git bridge.
Use this when .git is mounted read-only inside the sandbox (such as Codex workspace-write).
Read-only tasks are refused; protected git config, hooks, branch restrictions, and commit
attribution rules are enforced on the host.

  --message        commit message text
  --message-file   path to a file containing the commit message
  --message-stdin  read the commit message from stdin
  --all            stage all working tree changes (cannot be combined with --path)
  --path           relative path inside the workspace to stage (repeatable)
  --max            seconds to wait for the receipt (default ${ATTACH_DEFAULT_WAIT_S}, at most ARGUS_TASK_WAIT_MAX_S)

Examples:
  argus-task commit --message "docs: update runbook" --path docs/runbook.md
  argus-task commit --message "feat: add regression test" --all

Exit codes: 0 committed (receipt printed), 10 no receipt yet (run it again), 12 refused
(read-only task, attribution trailer, protected path/config, branch mismatch, nothing to
commit), 1 error (no host bridge support or git failure), 2 usage.
`;

// ---- CLI ----

const ATTACH_HELP = `usage: argus-task attach (--file ABSOLUTE_PATH | --diff REF) [--name NAME] [--role ROLE] [--max SECONDS]

Store a file as a task artifact of the attempt you are running. Do this BEFORE you reply
COMPLETE: the artifacts are fixed when the attempt ends, and an unattached file is lost.

  --file   absolute path of a regular file under /workspace (no symbolic link; at most the
           size the channel offers, 25 MiB by default; not empty)
  --diff   instead of a file, the tracked changes of the working tree against REF
           (git diff --binary REF, for example origin/main), the hand-off for a task that
           cannot push; untracked files are not in it; use --file for those
  --name   artifact name (default: the file name, or changes.diff); sanitized to [A-Za-z0-9._-]
  --role   ${ATTACH_ROLES.join(" | ")} (default: none)
  --max    seconds to wait for the receipt (default ${ATTACH_DEFAULT_WAIT_S}, at most ARGUS_TASK_WAIT_MAX_S)

The channel stores the file, reads it back and writes a receipt. Success is only the JSON line
{"stored":true,"task_id":...,"attempt":...,"artifact_id":...,"name":...,"bytes":...,"sha256":...};
that is your proof. COMPLETE then lists every artifact you attached; do not paste IDs yourself.
The same file, name and role again returns the same receipt (no duplicate). The same name with
other bytes is stored under a hashed name ("renamed":true). The native worker has no send_file tool.

Examples:
  argus-task attach --file /workspace/agent/report.md --name report.md --role report
  argus-task attach --file /workspace/project/.argus-delegate/report.md --role delegate_report
  argus-task attach --diff origin/main --name fix.patch

Exit codes: 0 stored (receipt printed), 10 no receipt yet (run it again; nothing duplicates),
12 refused (symlink, not a regular file, outside /workspace, empty, too large, stale or ended
attempt), 1 error (no channel support, file changed while read, storage failed, bad receipt;
the error JSON on stderr says retryable), 2 usage.
`;

const KNOWLEDGE_HELP = `usage: argus-task knowledge write --title TITLE (--body-file PATH | --body-stdin)
         [--summary S] [--tag TAG]... [--reason R] [--project SLUG] [--max SECONDS]

Write a knowledge page as this agent. Do this BEFORE you reply COMPLETE when the task's
deliverable is "knowledge": only a page (or proposal) you wrote counts, never one written by
someone else.

  --title       page title, 1 to 200 characters (required)
  --body-file   file with the page body (Markdown), under /workspace, not a link, not empty,
                at most the size the channel offers (200000 bytes); a relative path is
                resolved from the current directory
  --body-stdin  read the body from stdin instead
  --summary     one line, at most 500 characters
  --tag         a tag (repeat for more; at most 20, 64 characters each)
  --reason      why the page is written, at most 2000 characters (default: names the task)
  --project     project slug (default: the task's project)
  --max         seconds to wait for the receipt (default ${ATTACH_DEFAULT_WAIT_S}, at most ARGUS_TASK_WAIT_MAX_S)

The channel writes the page with your credentials and writes a receipt. Success is only the
JSON line {"stored":true,"status":"published"|"proposed","page_id":...,"proposal_id":...,
"title":...,"bytes":...,"sha256":...}; that is your proof. "proposed" means a reviewer must
accept the page first. The same request again returns the same receipt (no duplicate page).

Examples:
  argus-task knowledge write --title "Retry policy" --summary "How retries work" --tag ops --body-file /workspace/agent/page.md
  printf '%s\n' "# Notes" | argus-task knowledge write --title Notes --body-stdin

Exit codes: 0 stored (receipt printed), 10 no receipt yet (run it again; nothing duplicates),
12 refused (invalid title or tags, body empty or too large, stale or ended attempt), 1 error
(no channel support, storage failed, bad receipt; the error JSON on stderr says retryable),
2 usage.
`;

// One text rendering of a task's delivery process (docs/specs/task-delivery-process.spec.md).
// `argus-task process` and `argus-task --help` print these lines. The task prompt
// (argus-delivery-process.ts) and the dashboard (apps/dashboard/src/deliveryProcess.ts) keep
// their own copies; all three tests read fixtures/delivery-process/ so they cannot drift apart.
/** Env var carrying the claim's projection to `argus-task` for the attempt. */
export const PROCESS_ENV = "ARGUS_DELIVERY_PROCESS";
/** The stored projection the channel keeps current in the bridge dir (heartbeat); preferred to the env. */
export const PROCESS_FILE = "argus-task-process.json";

const shortSha = (sha) => (sha ? String(sha).slice(0, 7) : "none");
const renderProcessReason = (reason) =>
  reason.startsWith("merge_authorized_by_") ? `${reason} (allowed, not required)` : reason;

/** The lines for a `DeliveryProcess`, or the unread notice for a missing one. */
export function processLines(process) {
  if (!process || !Array.isArray(process.steps)) {
    return [
      "Delivery process: not read yet. Ask Argus for it (MCP get_task_process, GET /api/tasks/{id}/process); until then follow the task's deliverable.",
    ];
  }
  const lines = [
    `Delivery process (policy ${String(process.policy?.revision ?? "").slice(0, 12)}, head ${shortSha(process.head_sha)}, refreshed ${process.refreshed_at}):`,
  ];
  process.steps.forEach((step, i) => {
    const label = step.required ? `required, ${step.status}` : "skipped";
    const current = step.kind === process.current_step ? " (current)" : "";
    const reason = step.reason ? `: ${renderProcessReason(step.reason)}` : "";
    lines.push(`  ${i + 1}. ${step.kind}: ${label}${current}${reason}`);
  });
  if (process.invalidated?.length)
    lines.push(`  Invalidated by a moved head: ${process.invalidated.join(", ")}`);
  const next = process.next_action;
  if (next) {
    const step = next.step ? ` on ${next.step}` : "";
    const progress = next.progress_kind ? ` [progress kind: ${next.progress_kind}]` : "";
    lines.push(
      `Next action: ${next.action} (${next.actor})${step}: ${renderProcessReason(next.reason)}${progress}`,
    );
  }
  return lines;
}

function envProcess(env) {
  const raw = env?.[PROCESS_ENV];
  if (!raw) return null;
  try {
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : null;
  } catch {
    return null;
  }
}

/**
 * The projection `argus-task` should print: the stored one the channel last read from Argus
 * (bridge file), else the claim's env copy; null when neither. The file is ignored when it
 * belongs to another task than the claim's, so a stale copy never outlives its task.
 */
export function processFromEnv(env) {
  const claimed = envProcess(env);
  const stored = readJson(join(bridgeDir(env ?? {}), PROCESS_FILE))?.process;
  if (stored && typeof stored === "object" && Array.isArray(stored.steps)) {
    if (!claimed || claimed.task_id === stored.task_id) return stored;
  }
  return claimed;
}

async function processCommand(_api, _o, ctx) {
  const process = processFromEnv(ctx.env);
  const next = process?.next_action ?? null;
  return {
    code: EXIT.ok,
    result: {
      delivery_process: process,
      next_action: next,
      lines: processLines(process),
    },
  };
}

const COMMANDS = {
  process: {
    summary:
      "process: the task's delivery process from the claim: every step required, current, skipped or waiting with its reason, and the next action (action, actor, reason, progress kind). Start here; run it again after each step",
    options: {},
    local: true,
    run: processCommand,
  },
  attach: {
    summary:
      "attach (--file PATH | --diff REF) [--name N] [--role R]: store a report, delegate output or the diff against REF as an artifact before COMPLETE; exits 0 only with the channel's receipt",
    options: { file: "string", diff: "string", name: "string", role: "string", max: "int" },
    local: true,
    help: ATTACH_HELP,
    run: attach,
  },
  knowledge: {
    summary:
      "knowledge write --title T (--body-file PATH | --body-stdin) [--summary S] [--tag X]... [--reason R] [--project P]: write a knowledge page as this agent before COMPLETE (the knowledge deliverable); exits 0 only with the channel's receipt",
    options: {
      title: "string",
      summary: "string",
      tag: "list",
      "body-file": "string",
      "body-stdin": "bool",
      reason: "string",
      project: "string",
      max: "int",
    },
    positional: "action",
    local: true,
    help: KNOWLEDGE_HELP,
    run: knowledge,
  },
  wait: {
    summary:
      "wait ci|review|merge --pr N: block until CI on the head SHA finishes or its first check fails (--all: wait for every check), a new review/comment lands (a review already posted for the current head ends a review wait at once), or the PR is merged or closed; exits 10 at the cap, 11 on a steer. First checks are 3 s apart, settling on --interval (default 30 s)",
    options: { sha: "string", since: "string", interval: "int", max: "int", all: "bool" },
    positional: "on",
    run: wait,
  },
  merge: {
    summary:
      "merge --pr N [--sha S] [--merge-method M] [--max S]: only with the attempt's merge authorization; waits for the head's checks, review policy and branch rules, merges once at that head and reads the forge back; 0 merged, 12 blocked (the result names why), 10 pending (run it again), 11 steer",
    options: { sha: "string", "merge-method": "string", interval: "int", max: "int" },
    run: mergePr,
  },
  "pr-ready": {
    summary:
      "--pr N: ready (0) or not (12) with reasons; never merges; returns within 60 s (10 = run it again). Review per ARGUS_FORGE_REVIEW (required|off, from the Argus claim); --skip-review only when it is unset",
    options: { "skip-review": "bool" },
    run: prReady,
  },
  "ci-digest": {
    summary:
      "--pr N | --sha SHA | --run-id ID: failed jobs and steps with error lines, at most --max-bytes (2048)",
    options: { sha: "string", "run-id": "string", "max-bytes": "int" },
    optionalPr: true,
    run: ciDigest,
  },
  commit: {
    summary:
      "commit (--message TEXT | --message-file PATH | --message-stdin) (--all | --path PATH...): stage and commit changes through the host-validated git bridge (required when .git is read-only inside the sandbox); exits 0 only with the host receipt",
    options: {
      message: "string",
      "message-file": "string",
      "message-stdin": "bool",
      all: "bool",
      path: "list",
      max: "int",
    },
    local: true,
    help: COMMIT_HELP,
    run: commitCommand,
  },
  deliver: {
    summary:
      'the one delivery step after you commit: fetch the base, rebase onto it when behind, run the pre-push checks and any .githooks/pre-push, push, create or update the PR (with ARGUS_REVIEW_BEFORE_PR=on and no open PR, only push: Argus opens it after review approves the head) (with ARGUS_PR_BODY_REFS_ONLY=on a --body-file with a closing keyword before an issue or PR reference is refused before the push: use Refs) (--undo-note "<reason>" leaves an undo comment when the push moves an open PR\'s head); exits 12 on a rebase conflict or failed check. Every error carries an `action`',
    options: { title: "string", "body-file": "string", base: "string", "undo-note": "string" },
    noPr: true,
    run: deliver,
  },
};

function usageText(env = {}) {
  const lines = Object.entries(COMMANDS).map(([name, c]) => `  ${name.padEnd(10)} ${c.summary}`);
  return `usage: argus-task COMMAND [options]

${lines.join("\n")}

${processLines(processFromEnv(env)).join("\n")}
Next required action: the "Next action" line above (run \`argus-task process\` for it as JSON). The actor says who moves:
worker means you, argus or reviewer means wait (\`argus-task wait ...\`), owner means ask. COMPLETE is your handoff, not the end
of delivery: send it when the next action is send_complete (or wait_review once the review child runs), never as a way to skip a
required step; Argus accepts the task only after the forge shows the deliverable (a merged PR when merge is required).

Global options: --repository URL (default ARGUS_REPOSITORY_URL, else the task's only allowed repository).
Delivery path, no raw git push: commit, then \`argus-task deliver\`, then, when the task carries a merge grant (pr_merged
with merge=yes), \`argus-task merge --pr N\` (exit 10: run it again); otherwise \`argus-task wait merge --pr N\`, which only observes
and never merges.
Nothing to change: when the task allows a no-op (allow_noop) and the correct result is no change, open no empty PR and push
no branch; end your final reply with one JSON object {"summary":"...","data":{"outcome":"noop","reason":"...",
"evidence":["<command and what it showed>"]}}. Both reason and evidence are required, and it is refused when a PR, a pushed
branch, or uncommitted or unpublished work exists.
\`wait\` returns after at most the cap with exit 10: that is not a failure, run the same command again.
There is no completion subcommand: your final reply is the completion, starting with COMPLETE:
(plain text, then the JSON object when the task asks for one). There is no send_message or send_file tool. Do not run
argus-task to complete.
Output: one JSON line on stdout. Exit codes: 0 done/ready/stored, 10 still pending,
11 interrupted by a steer, 12 not ready, rebase conflict or attach/knowledge refused, 1 error, 2 usage.
Run argus-task attach --help for storing a report or delegate output as an artifact.
Run argus-task knowledge --help for writing a knowledge page (the knowledge deliverable).
Wait cap: --max seconds, clamped to ARGUS_TASK_WAIT_MAX_S (default ${DEFAULT_MAX_S}).
`;
}

function allowlistFrom(env) {
  try {
    const parsed = JSON.parse(env.ARGUS_REPOSITORIES_JSON ?? "{}");
    return Object.values(parsed ?? {}).filter((v) => typeof v === "string");
  } catch {
    throw policy("ARGUS_REPOSITORIES_JSON is not valid JSON");
  }
}

/** CLI entry point; injectable for tests. Returns the exit code. */
export async function main(argv, env = process.env, io = {}) {
  const stdout = io.stdout ?? process.stdout;
  const stderr = io.stderr ?? process.stderr;
  try {
    let [command, ...rest] = argv;
    if (!command || ["help", "--help", "-h"].includes(command)) {
      stdout.write(usageText(env));
      return EXIT.ok;
    }
    const definition = Object.hasOwn(COMMANDS, command) ? COMMANDS[command] : null;
    if (!definition) throw usage("unknown command; run argus-task --help");
    const helpWords = ["--help", "-h", "help"];
    if (
      definition.help &&
      (helpWords.includes(rest[0]) || (definition.positional && helpWords.includes(rest[1])))
    ) {
      stdout.write(definition.help);
      return EXIT.ok;
    }
    let positional;
    if (definition.positional) [positional, ...rest] = rest;
    const options = parseArgs(
      rest,
      definition.local
        ? definition.options
        : {
            repository: "string",
            ...(definition.noPr ? {} : { number: "string" }),
            ...definition.options,
          },
    );
    if (definition.positional) options[definition.positional] = positional;
    if (
      !definition.local &&
      !definition.noPr &&
      !definition.optionalPr &&
      options.number === undefined
    )
      throw usage(`${command} requires --pr`);
    // A local command talks to the Argus channel's files, not to the forge.
    // `deliver` also uses the host git bridge when explicitly offered (read-only .git /
    // network-isolated Codex sandbox), skipping the in-container gateway client.
    const bridgedDeliver = command === "deliver" && !io.fetch && hasDeliverBridge(env);
    const now = io.now ?? Date.now;
    const sleep = io.sleep ?? ((ms) => new Promise((done) => setTimeout(done, ms)));
    if (bridgedDeliver && options.repository !== undefined) {
      const allowed = allowlistFrom(env);
      allowlistedRepository(options.repository, allowed);
    }
    let api = null;
    if (!definition.local && !bridgedDeliver) {
      // The task's own repository: the flag, ARGUS_REPOSITORY_URL, else the only one the task
      // allowlist names. Never a guess from a git remote.
      const allowed = allowlistFrom(env);
      const repository =
        options.repository ??
        (env.ARGUS_REPOSITORY_URL || undefined) ??
        (allowed.length === 1 ? allowed[0] : undefined);
      if (!repository)
        throw policy("no repository: pass --repository URL or set ARGUS_REPOSITORY_URL");
      const bridgedRead = !io.fetch && FORGE_READ_COMMANDS.has(command) && hasForgeReadBridge(env);
      const fetchImpl =
        io.fetch ??
        (bridgedRead
          ? createBridgeFetch({
              env,
              repository,
              now,
              sleep,
              getBase: () => api?.base ?? null,
              getDeadline: () => api?.deadline ?? null,
            })
          : createGatewayFetch({ proxy: env.HTTPS_PROXY ?? env.https_proxy ?? "" }));
      api = repositoryClient(repository, allowed, fetchImpl, {
        sleep: io.retrySleep,
      });
    }
    const git = io.git ?? defaultGit;
    const cwd = io.cwd ?? process.cwd();
    const ctx = {
      env,
      git,
      cwd,
      timer: io.timer,
      uid: io.uid ?? process.getuid?.(),
      dir: definition.local ? null : signalDir(git, cwd),
      now,
      readStdin: io.readStdin,
      sleep,
    };
    const { code, result } = await definition.run(api, options, ctx);
    stdout.write(`${JSON.stringify(result)}\n`);
    return code;
  } catch (error) {
    if (error instanceof BridgeError) {
      stderr.write(
        `${JSON.stringify({ error: { code: error.code, message: error.message, ...error.extra } })}\n`,
      );
      return BRIDGE_REFUSED.has(error.code) ? EXIT.not_ready : EXIT.error;
    }
    stderr.write(
      `${JSON.stringify({ error: { ...errorPayload(error), action: defaultAction(error, env) } })}\n`,
    );
    return error instanceof GiteaError && error.code === "usage" ? EXIT.usage : EXIT.error;
  }
}

if (import.meta.url === `file://${process.argv[1]}`) {
  main(process.argv.slice(2)).then((code) => {
    process.exitCode = code;
  });
}
