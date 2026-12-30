#!/usr/bin/env node
import { spawn, spawnSync } from "node:child_process";
// Non-interactive delegation to a specialist CLI (docs/specs/engines.spec.md).
//
//   argus-delegate EXECUTOR [--cwd DIR] [--timeout SECONDS] [--prompt-file F]
//                  [--out DIR] [--model M] [--read-only]
//                  [--review SHA [--review-base REF]]   (read-only; review-target.mjs)
//                  [--model-attempt N --fallback-reason REASON]
//   argus-delegate EXECUTOR --auth-probe [--result-file F]
//   argus-delegate EXECUTOR --transport-check [--result-file F]   (operator-run; see below)
//   argus-delegate --probe-matrix   (static proven/mocked-only/unprobed table; no request)
//
// EXECUTOR is claude | codex | opencode | agent | copilot | agy | dsh | muse. The prompt comes from stdin or
// --prompt-file. The last line on stdout is one JSON object: the identity of the
// engine that delegated and the executor that did the work, how it ended, and
// the artifacts, and the run's token usage (`usage`, `run_key`, `usage_report`; see
// usage.mjs). Exit codes: 0 ok, 1 executor failed, 64 usage, 77 cwd not
// allowed, 78 no credentials (nothing was run, nothing else was tried), 124
// timeout, 127 executor not installed. `--auth-probe` runs the credential and install
// gates (no prompt, no model, no CLI call beyond `--version`), then one authenticated
// metadata request to the provider (`GET .../models`, no model run). It uses the same
// 0/78/127 and adds 79 (the provider answered 401 or 403: credential rejected).
// `--transport-check` makes the same request once and prints a secret-free receipt of how it
// travelled (authenticated CONNECT, TLS from the gateway CA, status): 0 provider accepted,
// 79 provider rejected, 69 the transport did not reach the provider through the gateway
// (anonymous or refused CONNECT, no tunnel, TLS not from the gateway, gateway denial), 75
// inconclusive; a failed pre-run gate keeps its own code (78, 127) and sends nothing
// (docs/specs/failure-classes.spec.md 3.3.1).
//
// Model retries follow a pinned policy; it never switches executor or provider, and it never reads the
// content of a credential: it only checks that one is present.
import { randomUUID } from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import https from "node:https";
import os from "node:os";
import path from "node:path";
import tls from "node:tls";
import { fileURLToPath, pathToFileURL } from "node:url";
import {
  CUSTOM_KEY_ENV,
  CUSTOM_PROVIDER_ID,
  parseAccountSettings,
  settingsSupport,
} from "./account-settings.mjs";
import {
  anthropicRedirectRejection,
  CUSTOM_HARNESS_AUTH_TOKEN,
  LOCAL_HARNESS_AUTH_TOKEN,
} from "./anthropic-redirect.mjs";
import { CHANGES_FILE, startChanges } from "./changes.mjs";
import { createFileRelay, envSecrets, RELAY_FILE, startLiveLog } from "./livelog.mjs";
import {
  createSink,
  createTracker,
  gitHead,
  MILESTONE_RELAY_FILE,
  waitingInput,
} from "./milestones.mjs";
import { executionEffort, implementationScope, loadPolicy, selectModel } from "./model-policy.mjs";
import { OPENCODE_GATEWAY_SENTINEL, opencodeGatewayProblem } from "./opencode-gateway.mjs";
import { prepareReview, ReviewTargetError } from "./review-target.mjs";
import {
  appendAuthRejectedRecord,
  appendUsageRecord,
  PROVISIONAL_RELAY_FILE,
  parseClaudeInitModel,
  parseUsage,
  runKey,
  runKeyHash,
  startProvisionalUsage,
  USAGE_RELAY_FILE,
} from "./usage.mjs";

export const EXECUTORS = ["claude", "codex", "opencode", "agent", "copilot", "agy", "dsh", "muse"];

/**
 * Not a credential: the value the NanoClaw host gives the worker when every Copilot
 * secret is assigned in the vault (argus-copilot-stub.ts, keep in step). The gateway
 * swaps in the real token on the wire; any other value here is refused (fail closed).
 */
export const COPILOT_SENTINEL_TOKEN =
  "github_pat_ARGUS_ONECLI_SENTINEL_not_a_credential_0000000000000000000000000000000000";

/**
 * Not credentials: the values the NanoClaw host gives the worker when a Google
 * Antigravity secret set is assigned in the vault (argus-agy-stub.ts, keep in step).
 */
export const AGY_SENTINEL_API_KEY = "AIzaSyARGUS_ONECLI_SENTINEL_not_a_credential_00000";
export const AGY_SENTINEL_OAUTH_TOKEN = "ya29.ARGUS_ONECLI_SENTINEL_not_a_credential";

/**
 * Not a credential: the value the NanoClaw host gives the worker when the Muse
 * secret is assigned in the vault (argus-muse-stub.ts, keep in step). The gateway
 * swaps in the real leased value on the wire; any other value here is refused
 * (fail closed): only the sentinel authenticates a run.
 */
export const MUSE_SENTINEL_API_KEY = "ARGUS-MUSE-SENTINEL-not-a-credential";

const AGY_AUTH_MESSAGE_RE =
  /^⚠\uFE0F?\s*(?:\[[^\]]*\]\s*)?UNAUTHENTICATED\b[\s\S]*?(?:invalid authentication credentials|Expected OAuth 2 access token)/;

export function isAgyAuthRejected(message) {
  if (typeof message !== "string") return false;
  const text = message.trim();
  return text.length <= 800 && AGY_AUTH_MESSAGE_RE.test(text);
}

/**
 * Did the Antigravity CLI (`agy 1.5.12`) reject its credential? Reads structured
 * `AGY_ERROR` stderr lines, `result.error` lines, and the short `UNAUTHENTICATED`
 * response notice observed on HTTP 401/403; free text never counts.
 */
export function agyAuthRejected(text) {
  if (/\bproxy_credential_expired\b/.test(String(text ?? ""))) return true;
  for (const raw of String(text ?? "").split("\n")) {
    const line = raw.trim();
    if (!line) continue;
    if (line.startsWith("AGY_ERROR:")) {
      try {
        const err = JSON.parse(line.slice("AGY_ERROR:".length).trim());
        if (
          err?.status === "UNAUTHENTICATED" ||
          err?.error_code === 401 ||
          err?.error_code === 403
        ) {
          return true;
        }
      } catch {
        /* ignore malformed diagnostic line */
      }
      continue;
    }
    if (
      /^error:\s*Eligibility check failed:\s*UNAUTHENTICATED\s*\(code 401\)/i.test(line) ||
      /^error:.*\bError (?:401|403)\b.*(?:API key not valid|UNAUTHENTICATED|PERMISSION_DENIED)/i.test(
        line,
      )
    ) {
      return true;
    }
    if (line.startsWith("{")) {
      try {
        const ev = JSON.parse(line);
        if (ev?.event === "result" && ev?.result?.status === "SUCCESS") {
          if (isAgyAuthRejected(ev.result.response)) return true;
        }
        const msg =
          ev?.event === "result" && ev?.result?.status === "ERROR" ? ev?.result?.error : "";
        if (
          typeof msg === "string" &&
          (/(?:Eligibility check failed:\s*)?UNAUTHENTICATED\s*\(code 401\)/i.test(msg) ||
            /\bError (?:401|403)\b.*(?:API key not valid|UNAUTHENTICATED|PERMISSION_DENIED)/i.test(
              msg,
            ))
        ) {
          return true;
        }
      } catch {
        /* ignore non-JSON */
      }
    }
  }
  return false;
}

/** Exact lines the pinned CLI (1.0.105) prints when it rejects a credential (exit 1). */
export const COPILOT_AUTH_REJECTED = [
  "Error: Authentication failed",
  "Error: Authentication token found but could not be validated.",
  "Error: No authentication information found.",
  "Classic Personal Access Tokens (ghp_) are not supported by Copilot.",
];

/** Did the Copilot CLI reject its credential? Exact known lines only; free text never counts. */
export function copilotAuthRejected(text) {
  const lines = String(text ?? "")
    .split("\n")
    .map((l) => l.trim());
  return lines.some((l) => COPILOT_AUTH_REJECTED.some((m) => l === m || l.startsWith(`${m} `)));
}
/**
 * Exact text Muse 1.4.25 prints (stderr, exit 1) for a rejected META_API_KEY,
 * observed with a deliberately invalid key.
 */
export const MUSE_AUTH_REJECTED =
  "authentication failed: your API key from META_API_KEY was rejected";

/** Did the Muse CLI reject its credential? Exact known text only; free text never counts. */
export function museAuthRejected(text) {
  return String(text ?? "")
    .split("\n")
    .some((l) => l.trim().includes(MUSE_AUTH_REJECTED));
}
const KILL_GRACE_MS = 5000;
const TAIL_CHARS = 2000;
const OUTPUT_SCAN_BYTES = 1_000_000;

const readTail = (file) => {
  try {
    const size = fs.statSync(file).size;
    const fd = fs.openSync(file, "r");
    try {
      const buf = Buffer.alloc(Math.min(size, OUTPUT_SCAN_BYTES));
      fs.readSync(fd, buf, 0, buf.length, size - buf.length);
      return buf.toString("utf8");
    } finally {
      fs.closeSync(fd);
    }
  } catch {
    return "";
  }
};

/** The credential-free forge client for the task repository, or undefined when not configured. */
async function forgeClient(e) {
  const repository = (e.ARGUS_REPOSITORY_URL ?? "").trim();
  if (!repository || !e.ARGUS_REPOSITORIES_JSON) return undefined;
  try {
    const here = path.dirname(fileURLToPath(import.meta.url));
    const mod = await import(
      pathToFileURL(
        [path.join(here, "github-api.mjs"), path.join(here, "..", "github-api.mjs")].find((f) =>
          fs.existsSync(f),
        ),
      ).href
    );
    const allowlist = Object.values(JSON.parse(e.ARGUS_REPOSITORIES_JSON));
    return mod.repositoryClient(repository, allowlist);
  } catch {
    return undefined;
  }
}

/** CI statuses for a commit through the credential-free forge client, or undefined when not configured. */
export async function giteaCiProbe(e) {
  const api = await forgeClient(e);
  return api && ((sha) => api.ciStatuses(sha));
}

/** A pull request's head branch and creation time through the same client, or undefined when not configured. */
export async function pullRequestProbe(e) {
  const api = await forgeClient(e);
  return (
    api &&
    (async ({ number }) => {
      const pr = await api.getPullRequest(number);
      return pr?.head?.ref && pr.created_at
        ? { branch: pr.head.ref, createdAt: pr.created_at }
        : null;
    })
  );
}
const USAGE_POST_TIMEOUT_MS = 5000;

/** Prepended in --read-only mode; CLIs differ in real enforcement (see report field). */
export const READ_ONLY_PROMPT_PREFIX =
  "STATIC REVIEW ONLY (read-only delegation): Do not modify, create, or delete files. " +
  "Do not run shell commands, tests, builds, or other gates. Text analysis only.";

/** Every delegated run: commit messages carry no attribution trailers (harness rule). */
export const COMMIT_ATTRIBUTION_RULE =
  "A commit message you create must not contain a Co-Authored-By: trailer, or any " +
  "other co-author or attribution trailer. Do not add one yourself, and do not ask a " +
  "delegated executor to add one. This covers new commits only: never rewrite history " +
  "or strip trailers from existing commits, and keep the project's configured git " +
  "author and committer unchanged.";

/**
 * Prefix every delegated prompt with the commit-attribution rule, then the
 * read-only prefix when requested, then the body (blank-line separated).
 */
export function preparePrompt(prompt, { readOnly = false } = {}) {
  const parts = [COMMIT_ATTRIBUTION_RULE];
  if (readOnly) parts.push(READ_ONLY_PROMPT_PREFIX);
  parts.push(prompt);
  return parts.join("\n\n");
}

/** Claude acceptEdits blocks Bash unless explicitly allowed (headless gate pitfall). */
const CLAUDE_WORKSPACE_TOOLS = "Bash,Edit,Write,Read,Glob,Grep";

/** What decides where Claude Code sends its API calls: `ROUTE_ENV` of the native worker's
 * `sessions/claude.py`; a test keeps the two equal. */
const CLAUDE_ROUTE_ENV = [
  "ANTHROPIC_BASE_URL",
  "ANTHROPIC_UNIX_SOCKET",
  "CLAUDE_CODE_USE_ANTHROPIC_AWS",
  "CLAUDE_CODE_USE_BEDROCK",
  "CLAUDE_CODE_USE_FOUNDRY",
  "CLAUDE_CODE_USE_GATEWAY",
  "CLAUDE_CODE_USE_VERTEX",
  "ALL_PROXY",
  "HTTPS_PROXY",
  "HTTP_PROXY",
  "NO_PROXY",
  "all_proxy",
  "https_proxy",
  "http_proxy",
  "no_proxy",
];

/** `--settings` pinning the API route to `e`: a repository's settings `env` beats the
 * process environment, and this beats both. An unset name is pinned empty. */
function claudeRouteSettings(e) {
  const env = Object.fromEntries(CLAUDE_ROUTE_ENV.map((name) => [name, e[name] ?? ""]));
  return JSON.stringify({ env });
}

export { CUSTOM_KEY_ENV, CUSTOM_PROVIDER_ID, parseAccountSettings, settingsSupport };

/**
 * Model precedence: explicit --model, the task's pin, the account's model, the policy
 * chain, the native default (null). Returns the model and where it came from.
 */
export function effectiveModel({ override, taskModel, settings, policyModel }) {
  if (override) return { model: override, source: "cli" };
  if (taskModel) return { model: taskModel, source: "task" };
  if (settings?.model) return { model: settings.model, source: "account" };
  if (policyModel) return { model: policyModel, source: "policy" };
  return { model: null, source: "native_default" };
}

const present = (p) => {
  try {
    return fs.statSync(p).size > 2; // "{}" or an empty stub is not a credential
  } catch {
    return false;
  }
};
const env = (e, ...names) => names.some((n) => (e[n] ?? "").trim() !== "");

/** The model the pinned task names for this executor (task models spec), if any. */
export function pinnedModel(snapshot, executor) {
  const pin = snapshot?.context?.executor_model;
  return pin?.executor === executor ? pin.model : undefined;
}

const DSH_NEED_KEY = `${CUSTOM_KEY_ENV} (the provider key for dsh, from the lease)`;

/** Is a credential present for this executor? Presence only, never content. */
export function authStatus(executor, e = process.env, home = os.homedir(), settings = null) {
  const gatewayProblem = opencodeGatewayProblem(executor, e, settings);
  if (gatewayProblem) return { ok: false, need: gatewayProblem };
  if (settings && settingsSupport(executor).length) {
    return env(e, CUSTOM_KEY_ENV)
      ? { ok: true }
      : executor === "dsh"
        ? { ok: false, need: DSH_NEED_KEY, code: "dsh_provider_credential_missing" }
        : { ok: false, need: `${CUSTOM_KEY_ENV} (the custom account's key, from the lease)` };
  }
  const xdg = e.XDG_CONFIG_HOME || path.join(home, ".config");
  const data = e.XDG_DATA_HOME || path.join(home, ".local/share");
  switch (executor) {
    case "claude": {
      const redirectReject = anthropicRedirectRejection(
        e,
        e.ARGUS_ALLOWED_ANTHROPIC_BASE_URL ?? "",
      );
      if (redirectReject) {
        return { ok: false, need: `Anthropic API redirect not allowed (${redirectReject})` };
      }
      return env(e, "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN") ||
        present(path.join(e.CLAUDE_CONFIG_DIR || path.join(home, ".claude"), ".credentials.json"))
        ? { ok: true }
        : { ok: false, need: "ANTHROPIC_API_KEY, CLAUDE_CODE_OAUTH_TOKEN, or `claude login`" };
    }
    case "codex":
      return env(e, "OPENAI_API_KEY") ||
        present(path.join(e.CODEX_HOME || path.join(home, ".codex"), "auth.json"))
        ? { ok: true }
        : { ok: false, need: "`codex login --device-auth` in this worker, or OPENAI_API_KEY" };
    case "opencode":
      return present(path.join(data, "opencode", "auth.json")) || env(e, "ARGUS_OPENCODE_ATTACH")
        ? { ok: true }
        : {
            ok: false,
            need: "`opencode auth login`, or ARGUS_OPENCODE_ATTACH=<your opencode server>",
          };
    case "agent":
      return present(path.join(xdg, "cursor", "auth.json"))
        ? { ok: true }
        : { ok: false, need: "a Cursor auth.json stub (from the gateway; not CURSOR_API_KEY)" };
    case "copilot":
      // Only the gateway sentinel: a real token in the container is refused, never used.
      return e.COPILOT_GITHUB_TOKEN === COPILOT_SENTINEL_TOKEN
        ? { ok: true }
        : {
            ok: false,
            need: "no usable copilot account: the copilot provider has no executor lease for this task (the gateway's COPILOT_GITHUB_TOKEN sentinel is absent); Argus leases copilot only for an executor pin to copilot",
          };
    case "agy": {
      if (e.GEMINI_API_KEY === AGY_SENTINEL_API_KEY) return { ok: true, mode: "api_key" };
      const oauthStub =
        e.ARGUS_AGY_OAUTH_STUB ||
        path.join(e.HOME || home, ".gemini", "antigravity-cli", "antigravity-oauth-token");
      if (present(oauthStub)) return { ok: true, mode: "oauth" };
      return {
        ok: false,
        need: "no usable google account: the google provider has no executor lease for this task (neither the gateway's GEMINI_API_KEY sentinel nor antigravity-oauth-token stub is present)",
      };
    }
    case "dsh":
      return env(e, CUSTOM_KEY_ENV)
        ? { ok: true }
        : { ok: false, need: DSH_NEED_KEY, code: "dsh_provider_credential_missing" };
    case "muse":
      // Only the gateway sentinel: a real key in the container is refused, never used.
      return e.META_API_KEY === MUSE_SENTINEL_API_KEY
        ? { ok: true }
        : {
            ok: false,
            need: "no usable muse account: the muse provider has no lease for this task (the gateway's META_API_KEY sentinel is absent); Argus leases muse for a harness or an executor pin to muse",
          };
    default:
      return { ok: false, need: "unknown executor" };
  }
}

/**
 * Is this the harness of a local lease (Strata)? The local model serves only the
 * NanoClaw harness: a Claude Code executor started here would inherit its
 * ANTHROPIC_BASE_URL and run the implementation on the small local context.
 */
export function localHarnessRefusal(executor, e = process.env) {
  if (executor !== "claude") return null;
  const local =
    e.ARGUS_LOCAL_HARNESS === "1" ||
    ((e.ANTHROPIC_BASE_URL ?? "").trim() !== "" &&
      (e.ANTHROPIC_AUTH_TOKEN ?? "").trim() === LOCAL_HARNESS_AUTH_TOKEN);
  return local
    ? "the local model does not run Claude Code as executor; delegate with EXECUTOR agent (Cursor), opencode, or codex"
    : null;
}

/**
 * Is this the harness of a custom lease (OpenRouter through the host bridge)? The
 * custom account serves only the harness (custom harness spec).
 */
export function customHarnessActive(e = process.env) {
  return (
    e.ARGUS_CUSTOM_HARNESS === "1" ||
    ((e.ANTHROPIC_BASE_URL ?? "").trim() !== "" &&
      (e.ANTHROPIC_AUTH_TOKEN ?? "").trim() === CUSTOM_HARNESS_AUTH_TOKEN)
  );
}

/** The bridge coordinates a custom harness env carries; no executor may inherit them. */
export const CUSTOM_HARNESS_ENV = [
  "ANTHROPIC_BASE_URL",
  "ANTHROPIC_AUTH_TOKEN",
  "ARGUS_ALLOWED_ANTHROPIC_BASE_URL",
  "ANTHROPIC_MODEL",
  "ANTHROPIC_CUSTOM_HEADERS",
  "ARGUS_CUSTOM_HARNESS",
];

/** `e` without the custom harness's bridge variables. */
export function withoutCustomHarness(e) {
  const out = { ...e };
  for (const name of CUSTOM_HARNESS_ENV) delete out[name];
  return out;
}

/**
 * What the worker leased for this executor (native-worker 3.15), or null: the variables in
 * its own file, never in the harness's env. A lease for another executor does not count.
 */
export function leasedExecutorEnv(executor, e = process.env) {
  if (!e.ARGUS_EXECUTOR_ENV_FILE) return null;
  try {
    const lease = JSON.parse(fs.readFileSync(e.ARGUS_EXECUTOR_ENV_FILE, "utf8"));
    return lease.executor === executor && lease.env ? lease.env : null;
  } catch {
    return null; // no usable lease: the auth check says which credential is missing
  }
}

/** `e` with the leased account in place of the harness's: its Claude endpoint and credential,
 * and a local harness's account settings and key. */
export function withExecutorLease(e, leased) {
  const out = withoutCustomHarness(e);
  for (const name of ["ANTHROPIC_API_KEY", CLAUDE_OAUTH, CUSTOM_KEY_ENV, "ARGUS_ACCOUNT_SETTINGS"])
    delete out[name];
  return { ...out, ...leased };
}

/** Where the trusted host mounts the gateway stub (argus-claude-stub.ts); never configurable. */
export const CLAUDE_GATEWAY_STUB = "/home/node/.config/argus/claude-gateway.json";
const CLAUDE_OAUTH = "CLAUDE_CODE_OAUTH_TOKEN";
const SENTINEL_MARKER = /placeholder|sentinel|managed|gateway|onecli/i;

/** Can `v` be a gateway placeholder (not shaped like a real credential)? Mirrors argus-claude-stub.ts. */
export function isGatewaySentinel(v) {
  if (typeof v !== "string" || v.length < 8 || v.length > 256) return false;
  if (!/^[A-Za-z0-9._~+/=-]+$/.test(v)) return false;
  if (v.startsWith("sk-ant-") && !SENTINEL_MARKER.test(v)) return false;
  if (v.length > 120 && !SENTINEL_MARKER.test(v)) return false;
  return true;
}

const proxyAddress = (raw) => {
  try {
    const u = new URL(raw);
    if ((u.protocol !== "http:" && u.protocol !== "https:") || !u.hostname) return null;
    return `${u.hostname.toLowerCase()}:${u.port || (u.protocol === "https:" ? "443" : "80")}`;
  } catch {
    return null;
  }
};

/**
 * Claude Code removes CLAUDE_CODE_OAUTH_TOKEN from every process its Bash tool starts,
 * so a delegate started from there sees no credential even though the gateway
 * serves the worker an Anthropic account. When (and only when) the trusted host
 * mounted its stub, and the process runs through that very gateway, restore the
 * sentinel for the `claude` child. Everything is checked; any doubt keeps the
 * environment as it is and `authStatus` keeps failing closed. Returns the
 * environment, how it got its credential, and (when a stub exists but was not
 * used) a reason code that never contains a value.
 */
export function restoreClaudeGatewayAuth(e, stubPath = CLAUDE_GATEWAY_STUB) {
  const redirectReject = anthropicRedirectRejection(e, e.ARGUS_ALLOWED_ANTHROPIC_BASE_URL ?? "");
  if (redirectReject) return { env: e, source: null, stub: `rejected:${redirectReject}` };
  if ((e.ANTHROPIC_BASE_URL ?? "").trim()) return { env: e, source: "local_harness" };
  if (env(e, "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", CLAUDE_OAUTH))
    return { env: e, source: "env" };
  let st;
  try {
    st = fs.lstatSync(stubPath);
  } catch {
    return { env: e, source: null, stub: "absent" };
  }
  const reject = (reason) => ({ env: e, source: null, stub: `rejected:${reason}` });
  if (!st.isFile() || st.size > 4096) return reject("not_a_small_regular_file");
  if (st.mode & 0o022) return reject("writable_by_others");
  let doc;
  try {
    doc = JSON.parse(fs.readFileSync(stubPath, "utf8"));
  } catch {
    return reject("malformed");
  }
  const keys = ["version", "provider", "variable", "sentinel", "proxy", "ca"];
  if (
    !doc ||
    typeof doc !== "object" ||
    Array.isArray(doc) ||
    Object.keys(doc).sort().join() !== [...keys].sort().join() ||
    doc.version !== 1 ||
    doc.provider !== "anthropic" ||
    doc.variable !== CLAUDE_OAUTH
  )
    return reject("malformed");
  if (!isGatewaySentinel(doc.sentinel)) return reject("not_a_sentinel");
  // The sentinel is only ever sent to the gateway the host recorded (never a local redirect).
  if (anthropicRedirectRejection(e, "") === "api_redirected") return reject("api_redirected");
  const proxy = proxyAddress(e.HTTPS_PROXY ?? e.https_proxy ?? "");
  if (!proxy || proxy !== doc.proxy) return reject("proxy_mismatch");
  if (typeof doc.ca !== "string" || !path.isAbsolute(doc.ca) || !present(doc.ca))
    return reject("ca_missing");
  const trusted = [e.NODE_EXTRA_CA_CERTS, e.SSL_CERT_FILE].filter(Boolean);
  if (!trusted.some((f) => present(f))) return reject("ca_not_in_environment");
  return { env: { ...e, [CLAUDE_OAUTH]: doc.sentinel }, source: "gateway_sentinel" };
}

/** Codex `-c` overrides for a custom provider; the key is named by env var, never passed. */
function codexProviderArgs(settings) {
  const q = (v) => JSON.stringify(v);
  const k = `model_providers.${CUSTOM_PROVIDER_ID}`;
  return [
    "-c",
    `model_provider=${q(CUSTOM_PROVIDER_ID)}`,
    "-c",
    `${k}.name=${q(settings.label || CUSTOM_PROVIDER_ID)}`,
    "-c",
    `${k}.base_url=${q(settings.base_url)}`,
    "-c",
    `${k}.env_key=${q(CUSTOM_KEY_ENV)}`,
  ];
}

/**
 * The environment for an executor on a custom account. OpenCode gets an inline config
 * (OPENCODE_CONFIG_CONTENT) whose key is the reference `{env:ARGUS_ACCOUNT_API_KEY}`, so the
 * value is neither in argv nor in a file. Codex has no equivalent for the body `provider`.
 */
export function applySettingsEnv(executor, e, settings, model) {
  if (!settings || executor !== "opencode") return e;
  const entry = {
    npm: "@ai-sdk/openai-compatible",
    name: settings.label || CUSTOM_PROVIDER_ID,
    options: { baseURL: settings.base_url, apiKey: `{env:${CUSTOM_KEY_ENV}}` },
    models: model
      ? { [model]: settings.provider ? { options: { provider: settings.provider } } : {} }
      : {},
  };
  return {
    ...e,
    OPENCODE_CONFIG_CONTENT: JSON.stringify({
      $schema: "https://opencode.ai/config.json",
      provider: { [CUSTOM_PROVIDER_ID]: entry },
    }),
  };
}

/**
 * dsh reads its provider from a profile overlay, not from env: the custom account's
 * base URL and model, with the key named by env var only (it never enters the file).
 */
export function dshOverlay(settings, model) {
  const yaml = (v) => JSON.stringify(v);
  return [
    "- id: llm-pi-ai",
    "  config:",
    "    providers:",
    `      ${CUSTOM_PROVIDER_ID}:`,
    "        displayName: custom",
    `        apiKeyEnv: ${CUSTOM_KEY_ENV}`,
    "        api: openai-completions",
    `        baseURL: ${yaml(settings.base_url)}`,
    "        models:",
    `          - id: ${yaml(model)}`,
    "- id: agent-default-model",
    "  config:",
    `    provider: ${CUSTOM_PROVIDER_ID}`,
    `    model: ${yaml(model)}`,
    "",
  ].join("\n");
}

const DSH_AUTH_CODES = new Set(["MISSING_CREDENTIAL", "INVALID_CREDENTIAL"]);

/**
 * What a dsh `--json` run says: its `final` event is the answer, a failed `final` or an
 * `error` event is a failure, unknown events are ignored. The structured stderr line
 * `dsh: <CODE>: <message>` carries the error code; an auth code keeps it (`auth`).
 */
export function dshOutcome(stdoutText, stderrText = "") {
  let final = null;
  let error = null;
  for (const row of stdoutText.split("\n")) {
    let ev;
    try {
      ev = JSON.parse(row);
    } catch {
      continue;
    }
    if (ev?.type === "final") final = ev;
    else if (ev?.type === "error") error = ev;
  }
  const line = /^dsh: ([A-Z][A-Z_]*): (.*)$/m.exec(stderrText);
  const code = line?.[1] ?? final?.reason?.error?.code ?? null;
  const summary = typeof final?.text === "string" ? final.text : "";
  let failure = null;
  if (final && final.reason?.kind !== "completed")
    failure = {
      kind: "dsh_error",
      detail: String(final.reason?.error?.message ?? line?.[2] ?? "dsh run failed"),
    };
  else if (error) failure = { kind: "dsh_error", detail: String(error.message ?? "dsh error") };
  else if (!final)
    failure = { kind: "no_final", detail: line?.[2] ?? "dsh emitted no final event" };
  if (failure && code) failure.code = code;
  return { summary, failure, auth: Boolean(code && DSH_AUTH_CODES.has(code)), code };
}

/**
 * The argus-task wait cap the executor's shell can hold (task-helpers spec 3.8). Claude's
 * comes from its managed settings (480 s); every other executor gets the helper's default
 * (90 s), not the harness's value it would otherwise inherit.
 */
export function waitCapEnv(executor, e) {
  if (executor === "claude") return e;
  const { ARGUS_TASK_WAIT_MAX_S: _, ...rest } = e;
  return rest;
}

const BG_SHELL_TIMEOUT_S = 120;

/** ARGUS_AGENT_BG_SHELL_TIMEOUT_S when it is a whole number of seconds >= 1, else the default. */
function backgroundShellTimeoutS(e) {
  const n = Number(e.ARGUS_AGENT_BG_SHELL_TIMEOUT_S);
  return Number.isInteger(n) && n >= 1 ? n : BG_SHELL_TIMEOUT_S;
}

/**
 * The exact argv for one non-interactive run. `prompt` is passed on stdin or as an argument.
 * `effort` is the execution route's configured reasoning effort (execution-chains spec 3.8);
 * an executor without an effort flag refuses one rather than dropping it.
 */
export function buildCommand(
  executor,
  { cwd, model, readOnly, lastMessageFile, settings = null, overlayFile = null, effort = null },
  e = process.env,
) {
  if (effort !== null && !["claude", "codex", "copilot", "agy", "muse"].includes(executor))
    throw new Error(`${executor} has no reasoning effort interface`);
  switch (executor) {
    case "claude":
      return {
        bin: "claude",
        args: [
          "-p",
          "--output-format",
          "stream-json",
          "--verbose",
          "--no-session-persistence",
          "--permission-mode",
          readOnly ? "plan" : "acceptEdits",
          ...(readOnly ? [] : ["--allowed-tools", CLAUDE_WORKSPACE_TOOLS]),
          "--settings",
          claudeRouteSettings(e),
          ...(model ? ["--model", model] : []),
          ...(effort ? ["--effort", effort] : []),
        ],
        promptVia: "stdin",
        readOnlyEnforcement: readOnly ? "prompt_and_plan_mode" : "acceptEdits_plus_tool_allowlist",
      };
    case "codex":
      return {
        bin: "codex",
        args: [
          "exec",
          "--json",
          "--skip-git-repo-check",
          "--ephemeral",
          "-C",
          cwd,
          "-s",
          readOnly ? "read-only" : "workspace-write",
          "-o",
          lastMessageFile,
          ...(settings ? codexProviderArgs(settings) : []),
          ...(model ? ["-m", model] : []),
          ...(effort ? ["-c", `model_reasoning_effort="${effort}"`] : []),
          "-",
        ],
        promptVia: "stdin",
        readOnlyEnforcement: readOnly ? "codex_sandbox_read_only" : "codex_sandbox_workspace_write",
      };
    case "opencode":
      return {
        bin: "opencode",
        args: [
          "run",
          "--format",
          "json",
          "--dir",
          cwd,
          ...(e.ARGUS_OPENCODE_ATTACH ? ["--attach", e.ARGUS_OPENCODE_ATTACH] : []),
          ...(model ? ["-m", settings ? `${CUSTOM_PROVIDER_ID}/${model}` : model] : []),
        ],
        promptVia: "argv",
        readOnlyEnforcement: "prompt_only",
      };
    case "agent":
      return {
        bin: "agent",
        args: [
          "-p",
          // stream-json prints events as they happen; plain json prints nothing until the end.
          "--output-format",
          "stream-json",
          "--workspace",
          cwd,
          "--trust",
          // It would unpack its newest release (over 500 MB) into HOME, a small tmpfs.
          "--disable-auto-update",
          // After the final turn the CLI waits for running background shells before it prints
          // its result; without a bound a forgotten `sleep`/server holds the run open.
          "--background-shell-timeout",
          String(backgroundShellTimeoutS(e)),
          ...(readOnly ? [] : ["--force"]),
          ...(model ? ["--model", model] : []),
        ],
        promptVia: "stdin",
        readOnlyEnforcement: readOnly ? "prompt_only" : "force_flag",
      };
    case "copilot":
      if (!model) throw new Error("copilot needs an explicit model");
      return {
        bin: "copilot",
        args: [
          "--model",
          model,
          "-s",
          "--no-ask-user",
          "--disable-builtin-mcps",
          "--disable-client-telemetry",
          "--no-auto-update",
          // Never --allow-all-tools, --allow-url, --share or --share-gist. Read tools need
          // no grant; write mode allows file edits only, so shell commands stay denied.
          ...(readOnly
            ? ["--deny-tool", "write", "--deny-tool", "shell"]
            : ["--allow-tool", "write"]),
          ...(effort ? ["--reasoning-effort", effort] : []),
          "-p",
        ],
        promptVia: "argv",
        readOnlyEnforcement: readOnly ? "copilot_deny_write_and_shell" : "copilot_allow_write_only",
      };
    case "agy": {
      const apiKeyMode = e.GEMINI_API_KEY === AGY_SENTINEL_API_KEY;
      return {
        bin: "agy",
        args: [
          ...(apiKeyMode ? ["--settings", '{"modelProvider":"gemini"}'] : []),
          "--output-format",
          "stream-json",
          // --mode plan is ineffective when --disable-slash-commands is set (verified on agy 1.5.12).
          ...(readOnly
            ? ["--mode", "plan"]
            : ["--dangerously-skip-permissions", "--disable-slash-commands"]),
          ...(model ? ["--model", model] : []),
          ...(effort ? ["--effort", effort] : []),
        ],
        // Without -p, agy runs its print mode on the prompt it reads from stdin.
        promptVia: "stdin",
        readOnlyEnforcement: readOnly ? "agy_plan_mode" : "agy_skip_permissions",
      };
    }
    case "dsh":
      // --patch is a launcher flag: it goes before the profile's own arguments.
      return {
        bin: "dsh",
        args: ["--profile", "headless", "--patch", overlayFile, "--json", "-"],
        promptVia: "stdin",
        readOnlyEnforcement: "prompt_only",
      };
    case "muse": {
      if (!model) throw new Error("muse needs an explicit model");
      return {
        bin: "muse",
        args: [
          "exec",
          "--json",
          "--workspace",
          cwd,
          ...(model ? ["--model", model] : []),
          // Never --yolo, --disable-approval or --disable-sandbox: the workspace
          // sandbox stays on. Read-only delegation denies writes and shell.
          ...(readOnly ? ["--disable-write", "--disable-shell"] : []),
          // Headless: never wait on an interactive question, fail the tool instead.
          "--disable-request-user-input",
          ...(effort ? ["--reasoning-effort", effort] : []),
        ],
        promptVia: "file",
        readOnlyEnforcement: readOnly ? "muse_disable_write_and_shell" : "muse_sandbox_only",
      };
    }
    default:
      throw new Error(`unknown executor ${executor}`);
  }
}

function readCliConfig(cfgPath) {
  try {
    if (!fs.existsSync(cfgPath)) return null;
    const parsed = JSON.parse(fs.readFileSync(cfgPath, "utf8"));
    return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : null;
  } catch {
    return null;
  }
}

function http1Enabled(doc) {
  return doc?.network?.useHttp1ForAgent === true;
}

/** True when the path (or its parent for a missing file) allows creating/overwriting. */
function pathIsWritable(filePath) {
  const dir = path.dirname(filePath);
  try {
    fs.accessSync(dir, fs.constants.W_OK);
    if (fs.existsSync(filePath)) fs.accessSync(filePath, fs.constants.W_OK);
    return true;
  } catch {
    return false;
  }
}

function writeCliConfig(cfgPath, doc) {
  const out = {
    ...doc,
    version: doc.version ?? 1,
    network: {
      ...(doc.network && typeof doc.network === "object" ? doc.network : {}),
      useHttp1ForAgent: true,
    },
  };
  fs.writeFileSync(cfgPath, `${JSON.stringify(out, null, 2)}\n`);
  return out;
}

/** Native CLI atomically rewrites cli-config via temp files in CURSOR_CONFIG_DIR. */
export function cursorConfigDirAllowsCliWrites(configDir) {
  const probe = path.join(configDir, `.argus-write-probe-${randomUUID()}`);
  try {
    fs.writeFileSync(probe, "");
    fs.unlinkSync(probe);
    return true;
  } catch {
    return false;
  }
}

/** Copy sentinel stub auth + HTTP/1.1 cli-config into a per-run writable tree (no host secrets). */
export function materializePrivateCursorConfig(stubDir, runtimeRoot) {
  const privateDir = path.join(runtimeRoot, "cursor-config");
  fs.mkdirSync(privateDir, { recursive: true });
  const authSrc = path.join(stubDir, "auth.json");
  if (present(authSrc)) {
    fs.writeFileSync(path.join(privateDir, "auth.json"), fs.readFileSync(authSrc));
  }
  const injected = readCliConfig(path.join(stubDir, "cli-config.json"));
  writeCliConfig(path.join(privateDir, "cli-config.json"), injected ?? { version: 1, network: {} });
  return privateDir;
}

/**
 * Copilot CLI runtime: only the sentinel may authenticate, so every other credential
 * source the CLI reads (GH_TOKEN, GITHUB_TOKEN, a `gh` login, BYOK providers) is
 * scrubbed, and HOME/COPILOT_HOME are a fresh private tree under the authorized cwd,
 * removed when the delegate exits: nothing the CLI writes outlives the run.
 */
export function prepareCopilotEnv(e, runtimeRoot) {
  const out = {};
  for (const [k, v] of Object.entries(e)) {
    if (k === "GH_TOKEN" || k === "GITHUB_TOKEN" || k.startsWith("GH_")) continue;
    if (k.startsWith("COPILOT_PROVIDER_")) continue;
    out[k] = v;
  }
  const home = path.join(runtimeRoot, "copilot-home", randomUUID());
  fs.mkdirSync(path.join(home, "gh"), { recursive: true, mode: 0o700 });
  fs.chmodSync(home, 0o700);
  process.once("exit", () => fs.rmSync(home, { recursive: true, force: true }));
  return {
    ...out,
    HOME: home,
    COPILOT_HOME: home,
    GH_CONFIG_DIR: path.join(home, "gh"),
    COPILOT_AUTO_UPDATE: "false",
  };
}

/**
 * Antigravity CLI (`agy`) runtime: isolate HOME in a per-run private directory under the
 * authorized cwd (removed on exit) so logs, SQLite summaries and state never mutate read-only
 * mounts or persist across tasks. In OAuth mode, copy the read-only sentinel stub into the
 * private HOME and scrub GEMINI_API_KEY; in API key mode, keep only the sentinel GEMINI_API_KEY.
 */
export function prepareAgyEnv(e, runtimeRoot) {
  const apiKeyMode = e.GEMINI_API_KEY === AGY_SENTINEL_API_KEY;
  const origHome = e.HOME || os.homedir();
  const oauthStub =
    e.ARGUS_AGY_OAUTH_STUB ||
    path.join(origHome, ".gemini", "antigravity-cli", "antigravity-oauth-token");
  const hasOauth = !apiKeyMode && present(oauthStub);
  if (!apiKeyMode && !hasOauth) return e;

  const home = path.join(runtimeRoot, "agy-home", randomUUID());
  const cliDir = path.join(home, ".gemini", "antigravity-cli");
  fs.mkdirSync(cliDir, { recursive: true, mode: 0o700 });
  fs.chmodSync(home, 0o700);
  process.once("exit", () => fs.rmSync(home, { recursive: true, force: true }));

  const out = { ...e, HOME: home, NO_BROWSER: "1" };
  if (apiKeyMode) {
    delete out.ARGUS_AGY_OAUTH_STUB;
    return out;
  }
  delete out.GEMINI_API_KEY;
  const dest = path.join(cliDir, "antigravity-oauth-token");
  fs.copyFileSync(oauthStub, dest);
  fs.chmodSync(dest, 0o600);
  out.ARGUS_AGY_OAUTH_STUB = dest;
  return out;
}

/** dsh writes sessions under DSH_HOME: a fresh private tree, removed when the delegate exits. */
export function prepareDshEnv(e, runtimeRoot) {
  const home = path.join(runtimeRoot, "dsh-home", randomUUID());
  fs.mkdirSync(home, { recursive: true, mode: 0o700 });
  process.once("exit", () => fs.rmSync(home, { recursive: true, force: true }));
  return { ...e, DSH_HOME: home };
}

/**
 * Muse runtime: only the sentinel may authenticate, so HOME is a fresh private
 * tree under the authorized cwd (removed on exit): session logs, indexes and
 * state never mutate a shared home or persist across tasks. No credential file
 * is materialized: the key stays in META_API_KEY for the gateway to swap.
 */
export function prepareMuseEnv(e, runtimeRoot) {
  const home = path.join(runtimeRoot, "muse-home", randomUUID());
  fs.mkdirSync(home, { recursive: true, mode: 0o700 });
  fs.chmodSync(home, 0o700);
  process.once("exit", () => fs.rmSync(home, { recursive: true, force: true }));
  return { ...e, HOME: home };
}

/**
 * Cursor CLI runtime: gateway stubs stay read-only mounts; the native CLI needs a
 * writable CURSOR_CONFIG_DIR for atomic cli-config updates even when HTTP/1.1 is preset.
 */
export function prepareExecutorEnv(
  executor,
  e = process.env,
  runtimeRoot = "/tmp/argus-cursor-runtime",
) {
  if (executor === "copilot") return prepareCopilotEnv(e, runtimeRoot);
  if (executor === "agy") return prepareAgyEnv(e, runtimeRoot);
  if (executor === "dsh") return prepareDshEnv(e, runtimeRoot);
  if (executor === "muse") return prepareMuseEnv(e, runtimeRoot);
  if (executor !== "agent") return e;
  const home = e.HOME || os.homedir();
  const xdg = e.XDG_CONFIG_HOME || path.join(home, ".config");
  const stubDir = e.CURSOR_CONFIG_DIR || path.join(xdg, "cursor");
  if (
    !present(path.join(xdg, "cursor", "auth.json")) &&
    !present(path.join(stubDir, "auth.json"))
  ) {
    return e;
  }

  if (!cursorConfigDirAllowsCliWrites(stubDir)) {
    const privateDir = materializePrivateCursorConfig(stubDir, runtimeRoot);
    return { ...e, CURSOR_CONFIG_DIR: privateDir };
  }

  const mountedCfg = path.join(stubDir, "cli-config.json");
  const injected = readCliConfig(mountedCfg);
  const baseDoc = injected ?? { version: 1, network: {} };
  if (injected && http1Enabled(injected)) {
    return { ...e, CURSOR_CONFIG_DIR: stubDir };
  }
  if (pathIsWritable(mountedCfg)) {
    fs.mkdirSync(path.dirname(mountedCfg), { recursive: true });
    writeCliConfig(mountedCfg, baseDoc);
    return { ...e, CURSOR_CONFIG_DIR: stubDir };
  }

  const privateDir = materializePrivateCursorConfig(stubDir, runtimeRoot);
  return { ...e, CURSOR_CONFIG_DIR: privateDir };
}

/** Add the image's CLI-tool dir (normally /pnpm) to PATH before resolving executors. */
export function withCliToolsPath(e = process.env, dirs = ["/pnpm"]) {
  const parts = (e.PATH || "").split(":").filter(Boolean);
  const present = dirs.filter((d) => fs.existsSync(d) && fs.readdirSync(d).length > 0);
  const missing = present.filter((d) => !parts.includes(d));
  return missing.length ? { ...e, PATH: [...missing, ...parts].join(":") } : e;
}

/** Where the channel installs each attempt's integration kubeconfig
 * (docs/specs/integrations.spec.md 3.6); mirrors `TASK_INTEGRATIONS_DIR`. */
export const TASK_INTEGRATIONS_ROOT = "/workspace/agent/task-integrations";

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

/** The kubeconfig the channel installed for this policy's task attempt, or null.
 * Only a regular file in `<root>/<task>/<attempt>-<id>/` counts: never a symlink. */
export function attemptKubeconfig(context, root = TASK_INTEGRATIONS_ROOT) {
  const taskId = context?.task_id;
  const attempt = Number(context?.attempt);
  if (typeof taskId !== "string" || !UUID_RE.test(taskId)) return null;
  if (!Number.isInteger(attempt) || attempt < 1) return null;
  const taskDir = path.join(root, taskId);
  let names;
  try {
    if (!fs.lstatSync(taskDir).isDirectory()) return null;
    names = fs.readdirSync(taskDir);
  } catch {
    return null;
  }
  for (const name of names) {
    if (!name.startsWith(`${attempt}-`)) continue;
    const dir = path.join(taskDir, name);
    const file = path.join(dir, "kubeconfig");
    try {
      if (fs.lstatSync(dir).isDirectory() && fs.lstatSync(file).isFile()) return file;
    } catch {}
  }
  return null;
}

/** An executor never inherits a KUBECONFIG; a Claude executor gets the attempt's.
 * Any other executor with an installed kubeconfig is refused: Argus cannot confine
 * its session (spec 3.6 engine matrix). Returns `{ env, refused }`. */
export function scopeKubeconfig(executor, e, kubeconfig) {
  const { KUBECONFIG: _inherited, ...rest } = e;
  if (!kubeconfig) return { env: rest, refused: false };
  if (executor !== "claude") return { env: rest, refused: true };
  return { env: { ...rest, KUBECONFIG: kubeconfig }, refused: false };
}

/** `cwd` must resolve (symlinks included) inside one of the allowed roots. */
export function authorizedCwd(cwd, roots) {
  let real;
  try {
    real = fs.realpathSync(cwd);
  } catch {
    return null;
  }
  for (const root of roots) {
    let r;
    try {
      r = fs.realpathSync(root);
    } catch {
      continue;
    }
    if (real === r || real.startsWith(r + path.sep)) return real;
  }
  return null;
}

function versionOf(bin, e, timeout = 15000) {
  const r = spawnSync(bin, ["--version"], { env: e, encoding: "utf8", timeout });
  if (r.error || r.status !== 0) return null;
  return (r.stdout || r.stderr).trim().split("\n")[0].slice(0, 120);
}

/** `--version` for the probe: a CLI that hangs is `timeout` (unknown), not `missing`. */
function cliState(bin, e, timeout) {
  const r = spawnSync(bin, ["--version"], { env: e, encoding: "utf8", timeout });
  if (r.error?.code === "ETIMEDOUT") return "timeout";
  return r.error || r.status !== 0 ? "missing" : "present";
}

function parseArgs(argv) {
  const opts = { readOnly: false, timeout: 900 };
  const rest = [];
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    const val = () => argv[++i];
    if (a === "--cwd") opts.cwd = val();
    else if (a === "--timeout") opts.timeout = Number(val());
    else if (a === "--prompt-file") opts.promptFile = val();
    else if (a === "--out") opts.out = val();
    else if (a === "--model") opts.model = val();
    else if (a === "--model-attempt") opts.modelAttempt = Number(val());
    else if (a === "--fallback-reason") opts.fallbackReason = val();
    else if (a === "--read-only") opts.readOnly = true;
    else if (a === "--review") {
      opts.review = val() ?? "";
      opts.readOnly = true;
    } else if (a === "--review-base") opts.reviewBase = val();
    else if (a === "--auth-probe") opts.authProbe = true;
    else if (a === "--transport-check") opts.transportCheck = true;
    else if (a === "--result-file") opts.resultFile = val();
    else if (a.startsWith("--")) throw new Error(`unknown option ${a}`);
    else rest.push(a);
  }
  if (rest.length !== 1) throw new Error("exactly one EXECUTOR is required");
  if (!Number.isFinite(opts.timeout) || opts.timeout <= 0)
    throw new Error("--timeout must be a positive number of seconds");
  return { executor: rest[0], opts };
}

function readStdin() {
  return new Promise((resolve) => {
    const chunks = [];
    process.stdin.on("data", (c) => chunks.push(c));
    process.stdin.on("end", () => resolve(Buffer.concat(chunks).toString("utf8")));
  });
}

function finish(code, report, resultFile) {
  if (resultFile) {
    try {
      fs.writeFileSync(resultFile, `${JSON.stringify(report)}\n`);
    } catch {
      /* the exit code still says how it ended */
    }
  }
  process.stdout.write(`${JSON.stringify(report)}\n`);
  process.exit(code);
}

const DEFAULT_MODEL_POLICY_FILE = "/workspace/agent/argus-model-policy.json";

/**
 * The model policy snapshot the delegate reads; its directory also holds the relay files.
 * In a task session that default holds the live task context, so a test run (the Node test
 * runner, or ARGUS_DELEGATE_TEST=1 from the tests) must name its own file and is refused otherwise.
 */
function modelPolicyFile(e) {
  if (e.ARGUS_MODEL_POLICY_FILE) return e.ARGUS_MODEL_POLICY_FILE;
  if (e.NODE_TEST_CONTEXT || e.ARGUS_DELEGATE_TEST === "1") {
    process.stderr.write(
      `refused: ARGUS_MODEL_POLICY_FILE is not set; a test run must not use ${DEFAULT_MODEL_POLICY_FILE}\n`,
    );
    process.exit(2);
  }
  return DEFAULT_MODEL_POLICY_FILE;
}

/** Append a model-observability record to the live-log relay (spec 3.6). Never throws. */
function appendModelRelay(e, { taskId, attempt, executions, selections = [], usage = null }) {
  if (!taskId || !Number.isSafeInteger(attempt) || attempt < 1) return;
  const relayFile =
    e.ARGUS_TASK_LOG_FILE || path.join(path.dirname(modelPolicyFile(e)), RELAY_FILE);
  try {
    fs.appendFileSync(
      relayFile,
      `${JSON.stringify({
        v: 1,
        task_id: taskId,
        attempt,
        at: new Date().toISOString(),
        models: { executions, selections },
        ...(usage ? { usage } : {}),
      })}\n`,
    );
  } catch {
    /* model reporting must never change the CLI result */
  }
}

/** A run blocked before the CLI started: failed, no started_at (spec 3.6). */
function reportBlocked(e, snapshot, selection, executor, errorCode) {
  const taskId = snapshot.context?.task_id ?? null;
  const attempt = Number(snapshot.context?.attempt);
  const accountId = snapshot.context?.executor_account_id ?? null;
  const ended = new Date().toISOString();
  const key = `dlg:blocked:${errorCode}:${ended}`;
  appendModelRelay(e, {
    taskId,
    attempt,
    executions: [
      {
        key,
        layer: "delegate",
        runtime: "argus-delegate",
        executor,
        state: "failed",
        provider: snapshot.context?.executor_account_provider ?? null,
        requested_model: selection?.requested_model ?? null,
        configured_model: selection?.configured_model ?? null,
        evidence: "not_reported",
        evidence_reason: "run_not_started",
        account_id: accountId,
        policy_revision: selection?.policy_revision ?? null,
        started_at: null,
        ended_at: ended,
        error_code: errorCode,
      },
    ],
    selections: selection
      ? [
          {
            key: `${key}:selection`,
            layer: "delegate",
            kind: selection.model_attempt > 1 ? "model_switch" : "initial",
            reason_code: selection.model_attempt > 1 ? "error" : "policy",
            from_model: selection.model_attempt > 1 ? (selection.previous_model ?? null) : null,
            to_model: selection.configured_model ?? null,
            to_executor: executor,
            to_account_id: accountId,
            execution_key: key,
            policy_revision: selection.policy_revision ?? null,
            outcome: "failed",
          },
        ]
      : [],
  });
}

/** The agent stream echoes the prompt as a `user` event; its URLs are not progress. */
function scannable(executor, text) {
  if (executor !== "agent") return text;
  return text
    .split("\n")
    .filter((r) => !/^\{\s*"type"\s*:\s*"(?:user|thinking)"/.test(r))
    .join("\n");
}

/** Exit 0 with is_error in JSON is still a failure (quota/auth/etc.). */
export function executorJsonFailure(executor, stdoutText) {
  const trimmed = stdoutText.trim();
  if (!trimmed) return { kind: "empty_stdout", detail: "executor produced no stdout" };
  let parsed;
  try {
    const rows = trimmed.split("\n").filter(Boolean);
    // A stream's answer is its `result` event; a system line may follow it.
    const resultRow =
      executor === "agent"
        ? rows.findLast((r) => /^\{\s*"type"\s*:\s*"result"/.test(r))
        : executor === "agy"
          ? rows.findLast((r) => /^\{\s*"event"\s*:\s*"result"/.test(r))
          : null;
    parsed = JSON.parse(resultRow ?? rows.at(-1) ?? trimmed);
  } catch {
    return null;
  }
  if (executor === "agy" && parsed?.event === "result") {
    const res = parsed.result;
    if (res?.status === "ERROR") {
      return {
        kind: "is_error",
        detail: String(res.error ?? res.finished_reason ?? "agy reported error"),
      };
    }
    if (isAgyAuthRejected(res?.response)) {
      return {
        kind: "auth_rejected",
        detail: "Google Antigravity rejected the credential",
      };
    }
    if (typeof res?.response === "string" && !res.response.trim()) {
      return { kind: "empty_result", detail: "executor JSON had an empty final answer" };
    }
    return null;
  }
  if (parsed && parsed.is_error === true) {
    return {
      kind: "is_error",
      detail: String(parsed.result ?? parsed.error ?? "executor reported is_error"),
    };
  }
  if (executor === "agent" && parsed && parsed.type === "result" && parsed.is_error === true) {
    return { kind: "is_error", detail: String(parsed.result ?? "agent is_error") };
  }
  const answer =
    typeof parsed?.result === "string"
      ? parsed.result
      : typeof parsed?.message?.content === "string"
        ? parsed.message.content
        : null;
  if (answer !== null && !answer.trim()) {
    return { kind: "empty_result", detail: "executor JSON had an empty final answer" };
  }
  return null;
}

/**
 * The settings a probe session carries, or null. Only `ARGUS_ACCOUNT_SETTINGS` in the
 * environment counts: the pinned task's `executor_settings` live in the policy context,
 * which a probe session does not see. A malformed document or an executor that cannot
 * take settings is ignored here (the run itself still refuses it).
 */
function probeSettings(executor, e) {
  if (!settingsSupport(executor).length) return null;
  try {
    const settings = parseAccountSettings(e.ARGUS_ACCOUNT_SETTINGS);
    if (settings?.label === "local" && !env(e, CUSTOM_KEY_ENV))
      e = { ...e, [CUSTOM_KEY_ENV]: "argus-local-harness" };
    return settings && { settings, env: e };
  } catch {
    return null;
  }
}

/**
 * The credential and install gates of a run, without running anything: what `main` checks
 * before it reads the prompt. Presence of a credential and an installed CLI only; it never
 * contacts the provider (`authProbeWithProvider` adds that). A CLI whose `--version` does
 * not answer in time is inconclusive (124, `inconclusive`), never `ok`.
 */
export function authProbe(executor, e = process.env, opts = {}) {
  return probeGates(executor, e, opts).result;
}

function probeGates(
  executor,
  e,
  { claudeStub = CLAUDE_GATEWAY_STUB, versionTimeoutMs = 15000 } = {},
) {
  let identity = { engine: e.ARGUS_ENGINE || "unknown", executor, probe: "auth_present" };
  if (executor === "claude") {
    const restored = restoreClaudeGatewayAuth(e, claudeStub);
    e = restored.env;
    if (restored.source) identity = { ...identity, auth_source: restored.source };
  }
  e = prepareExecutorEnv(executor, e, path.join(os.tmpdir(), "argus-auth-probe"));
  e = withCliToolsPath(e);
  const withSettings = probeSettings(executor, e);
  const settings = withSettings?.settings ?? null;
  if (withSettings) e = withSettings.env;
  const done = (result) => ({ result, env: e, identity, settings });
  const auth = authStatus(executor, e, os.homedir(), settings);
  if (!auth.ok)
    return done({
      code: 78,
      report: {
        ...identity,
        blocked: "auth_missing",
        need: auth.need,
        ...(auth.code ? { code: auth.code } : {}),
      },
    });
  const cli = cliState(executor, e, versionTimeoutMs);
  if (cli === "timeout")
    return done({ code: 124, report: { ...identity, inconclusive: "version_timeout" } });
  if (cli === "missing")
    return done({
      code: 127,
      report: {
        ...identity,
        blocked: "not_installed",
        ...(executor === "dsh" ? { code: "dsh_not_installed" } : {}),
      },
    });
  return done({ code: 0, report: { ...identity, ok: true } });
}

const PROVIDER_TIMEOUT_MS = 10_000;

/**
 * The one metadata request that asks a provider whether it accepts this executor's
 * credential, or `{ unproven }` with a fixed reason code when no safe request exists.
 * Audit (docs/specs/failure-classes.spec.md 3.3.1):
 *   claude   GET api.anthropic.com/v1/models; the credential comes from an env var
 *            (API key, or the gateway sentinel). A `.credentials.json` login is never read.
 *   codex    GET api.openai.com/v1/models with OPENAI_API_KEY. A ChatGPT login lives only in
 *            auth.json (never read) and its host differs: unproven. With account settings,
 *            GET <base_url>/models with the account key.
 *   agent    unproven: the gateway injects only on the gRPC paths /agent.v1.* and
 *            /aiserver.v1.*; there is no read-only call there that is safe to make.
 *   opencode with account settings, GET <base_url>/models; otherwise the credential is in
 *            auth.json or an attached server (never read): unproven.
 *   copilot  GET api.individual.githubcopilot.com/models, a path the gateway injects on,
 *            with the sentinel the host placed in COPILOT_GITHUB_TOKEN.
 *   muse     unproven: no verified read-only endpoint on the Meta API host yet.
 *   dsh      with account settings, GET <base_url>/models.
 * The credential value goes only into the header of the request to the provider's own host
 * (or the account's base URL); it is never printed, logged or reported.
 */
export function providerRequest(executor, e, settings) {
  const key = (e[CUSTOM_KEY_ENV] ?? "").trim();
  if (settings) {
    if (!key) return { unproven: "no_env_credential" };
    return {
      url: `${settings.base_url}/models`,
      headers: { authorization: `Bearer ${key}`, accept: "application/json" },
    };
  }
  switch (executor) {
    case "claude": {
      if ((e.ANTHROPIC_BASE_URL ?? "").trim()) return { unproven: "base_url_redirected" };
      const headers = { "anthropic-version": "2023-06-01", accept: "application/json" };
      const apiKey = (e.ANTHROPIC_API_KEY ?? "").trim();
      const bearer = (e.ANTHROPIC_AUTH_TOKEN ?? e.CLAUDE_CODE_OAUTH_TOKEN ?? "").trim();
      if (apiKey) headers["x-api-key"] = apiKey;
      else if (bearer) {
        headers.authorization = `Bearer ${bearer}`;
        headers["anthropic-beta"] = "oauth-2025-04-20";
      } else return { unproven: "credential_not_in_env" };
      return { url: "https://api.anthropic.com/v1/models?limit=1", headers };
    }
    case "codex": {
      const apiKey = (e.OPENAI_API_KEY ?? "").trim();
      if (!apiKey) return { unproven: "credential_not_in_env" };
      return {
        url: "https://api.openai.com/v1/models",
        headers: { authorization: `Bearer ${apiKey}`, accept: "application/json" },
      };
    }
    case "copilot":
      return {
        url: "https://api.individual.githubcopilot.com/models",
        headers: {
          authorization: `Bearer ${e.COPILOT_GITHUB_TOKEN}`,
          "copilot-integration-id": "copilot-developer-cli",
          accept: "application/json",
        },
      };
    case "agy": {
      if (e.GEMINI_API_KEY === AGY_SENTINEL_API_KEY) {
        return {
          url: "https://generativelanguage.googleapis.com/v1beta/models",
          headers: {
            "x-goog-api-key": e.GEMINI_API_KEY,
            accept: "application/json",
          },
        };
      }
      const oauthStub =
        e.ARGUS_AGY_OAUTH_STUB ||
        path.join(e.HOME || os.homedir(), ".gemini", "antigravity-cli", "antigravity-oauth-token");
      if (present(oauthStub)) {
        return {
          url: "https://www.googleapis.com/oauth2/v2/userinfo",
          headers: {
            authorization: `Bearer ${AGY_SENTINEL_OAUTH_TOKEN}`,
            accept: "application/json",
          },
        };
      }
      return { unproven: "credential_not_in_env" };
    }
    case "agent":
      return { unproven: "no_read_only_endpoint" };
    case "muse":
      return { unproven: "no_verified_read_only_endpoint" };
    default:
      return { unproven: "credential_not_in_env" };
  }
}

/**
 * What is known about each probe route (docs/specs/failure-classes.spec.md 3.3.1). `proven`
 * means a 401/403/2xx was observed from the real gateway; `mocked-only` means the request and
 * its classification are tested against mocks and local sockets only; `unprobed` means no
 * request is made, so a pass says nothing about the credential. Nothing is `proven` yet: the
 * real gateway has not been measured from a worker. Edit an entry only with such evidence.
 */
export const PROBE_EVIDENCE = Object.freeze({
  claude: { status: "mocked-only", route: "GET api.anthropic.com/v1/models (env credential)" },
  "claude-login-file": { status: "unprobed", route: "credential in .credentials.json, never read" },
  codex: { status: "mocked-only", route: "GET api.openai.com/v1/models (OPENAI_API_KEY)" },
  "codex-chatgpt-login": { status: "unprobed", route: "credential in auth.json, never read" },
  copilot: { status: "mocked-only", route: "GET api.individual.githubcopilot.com/models" },
  agent: { status: "unprobed", route: "no read-only endpoint" },
  agy: { status: "mocked-only", route: "GET generativelanguage.googleapis.com or oauth2 userinfo" },
  muse: { status: "unprobed", route: "no verified read-only endpoint" },
  opencode: {
    status: "mocked-only",
    route: "GET <base_url>/models (custom/OpenRouter account only)",
  },
  "opencode-native": { status: "unprobed", route: "auth.json or attached server, never read" },
  custom: { status: "mocked-only", route: "GET <base_url>/models (account settings)" },
  local: { status: "unprobed", route: "server ignores the token; worker-only settings" },
});

/** Evidence behind one probe answer: an unproven answer is always `unprobed`, never a pass. */
export function probeEvidence(executor, state, settings) {
  if (state === "unproven") return "unprobed";
  const key = settings ? "custom" : executor;
  return (PROBE_EVIDENCE[key] ?? { status: "unprobed" }).status;
}

const noProxy = (u, e) =>
  (e.NO_PROXY ?? e.no_proxy ?? "")
    .split(",")
    .map((h) =>
      h
        .trim()
        .toLowerCase()
        .replace(/^\*?\./, ""),
    )
    .some((h) => h && (u.hostname === h || u.hostname.endsWith(`.${h}`) || h === "*"));

/** Trust the gateway CA: NODE_EXTRA_CA_CERTS is merged by Node; a lone SSL_CERT_FILE is passed in. */
function gatewayCa(e) {
  if (e.NODE_EXTRA_CA_CERTS || !e.SSL_CERT_FILE) return undefined;
  try {
    return fs.readFileSync(e.SSL_CERT_FILE);
  } catch {
    return undefined;
  }
}

/**
 * The proxy URL's userinfo as a Basic `Proxy-Authorization` header, none without a username.
 * The gateway injects the credential only into an authenticated CONNECT.
 */
function proxyAuthorization(proxy) {
  if (!proxy.username) return {};
  const userPass = `${decodeURIComponent(proxy.username)}:${decodeURIComponent(proxy.password)}`;
  return { "proxy-authorization": `Basic ${Buffer.from(userPass).toString("base64")}` };
}

/**
 * GET `url` through the gateway proxy the session environment names (HTTPS via CONNECT, the
 * gateway terminates TLS with its CA and injects the credential), directly for a NO_PROXY
 * host. The proxy URL's userinfo authenticates to the proxy. Resolves the HTTP status; the
 * body is discarded unread, redirects are not followed. Rejects on a network error or
 * `timeoutMs`.
 */
export function httpStatus(url, headers, e = process.env, timeoutMs = PROVIDER_TIMEOUT_MS) {
  return new Promise((resolve, reject) => {
    const u = new URL(url);
    const secure = u.protocol === "https:";
    let proxy = null;
    try {
      const raw = secure ? (e.HTTPS_PROXY ?? e.https_proxy) : (e.HTTP_PROXY ?? e.http_proxy);
      if (raw && !noProxy(u, e)) proxy = new URL(raw);
    } catch {
      proxy = null;
    }
    // Before the timer: a malformed percent-escape rejects here and leaves nothing running.
    const auth = proxy ? proxyAuthorization(proxy) : {};
    const timer = setTimeout(() => done(new Error("timeout")), timeoutMs);
    let live = [];
    const done = (err, status) => {
      clearTimeout(timer);
      for (const x of live) x.destroy();
      if (err) reject(err);
      else resolve(status);
    };
    // `agent: false` keeps Node's own env-proxy support (NODE_USE_ENV_PROXY) out of the way:
    // this function decides the route.
    const get = (options) => {
      const req = (secure ? https : http).request({ agent: false, ...options }, (res) => {
        res.resume();
        done(null, res.statusCode);
      });
      live.push(req);
      req.on("error", done);
      req.end();
    };
    const port = Number(u.port) || (secure ? 443 : 80);
    if (!proxy)
      return get({ hostname: u.hostname, port, path: `${u.pathname}${u.search}`, headers });
    const proxyPort = Number(proxy.port) || (proxy.protocol === "https:" ? 443 : 80);
    if (!secure)
      return get({
        hostname: proxy.hostname,
        port: proxyPort,
        path: url,
        headers: { ...headers, host: u.host, ...auth },
      });
    const connect = http.request({
      hostname: proxy.hostname,
      port: proxyPort,
      method: "CONNECT",
      path: `${u.hostname}:${port}`,
      headers: auth,
      agent: false,
    });
    live.push(connect);
    connect.on("error", done);
    connect.on("connect", (res, socket) => {
      live.push(socket);
      if (res.statusCode !== 200) return done(new Error("proxy_refused"));
      // No agent here: an Agent opens its own connection and ignores `createConnection`, so
      // the GET would dial the provider directly instead of speaking TLS inside the tunnel.
      // Without one Node assumes port 80; `defaultPort` keeps `:443` out of the Host header.
      get({
        agent: undefined,
        defaultPort: 443,
        hostname: u.hostname,
        port,
        path: `${u.pathname}${u.search}`,
        headers,
        createConnection: () => tls.connect({ socket, servername: u.hostname, ca: gatewayCa(e) }),
      });
    });
    connect.end();
  });
}

/**
 * Ask the provider whether it accepts the credential: 2xx accepted, 401/403 rejected, anything
 * else (another status, a network error, a timeout, no safe endpoint) unproven.
 */
export async function providerAcceptance(
  executor,
  e,
  settings,
  { request = httpStatus, timeoutMs = PROVIDER_TIMEOUT_MS } = {},
) {
  const req = providerRequest(executor, e, settings);
  if (req.unproven) return { state: "unproven", reason: req.unproven };
  let status;
  try {
    status = await request(req.url, req.headers, e, timeoutMs);
  } catch {
    return { state: "unproven", reason: "request_failed" };
  }
  if (status >= 200 && status < 300) return { state: "accepted", status };
  if (status === 401 || status === 403) return { state: "rejected", status };
  return { state: "unproven", reason: "unexpected_status", status };
}

/**
 * `authProbe` plus the provider's answer when the gates pass: accepted keeps exit 0 and says
 * so, rejected is exit 79 (`blocked: "auth_rejected"`), unproven stays exit 0 with the reason.
 */
export async function authProbeWithProvider(executor, e = process.env, opts = {}) {
  const gates = probeGates(executor, e, opts);
  if (gates.result.code !== 0) return gates.result;
  const answer = await providerAcceptance(executor, gates.env, gates.settings, opts);
  const provider = {
    provider: answer.state,
    ...(answer.status ? { provider_status: answer.status } : {}),
    ...(answer.reason ? { provider_reason: answer.reason } : {}),
    evidence: probeEvidence(executor, answer.state, gates.settings),
  };
  if (answer.state === "rejected")
    return { code: 79, report: { ...gates.identity, blocked: "auth_rejected", ...provider } };
  return {
    code: 0,
    report: {
      ...gates.identity,
      ...(answer.state === "accepted" ? { probe: "provider_accepted" } : {}),
      ok: true,
      ...provider,
    },
  };
}

// Gateway refusals seen in authentic output (fixtures/transcripts/codex/failure-unauth): the
// gateway itself answered, so the provider never judged the credential.
const GATEWAY_ERRORS = new Set(["access_restricted", "app_not_connected"]);
const GATEWAY_BODY_BYTES = 4096;

/** Exit code per transport outcome (`--transport-check`). */
export const TRANSPORT_EXIT = Object.freeze({
  provider_accepted: 0,
  provider_rejected: 79,
  connect_unauthenticated: 69,
  connect_refused: 69,
  not_tunneled: 69,
  tls_not_gateway: 69,
  gateway_denied: 69,
  inconclusive: 75,
});

/**
 * The gateway CA alone, to tell a gateway-terminated tunnel from one spliced to the real
 * provider: NODE_EXTRA_CA_CERTS, else an SSL_CERT_FILE holding exactly one certificate (a
 * combined bundle also trusts public roots, so it cannot tell).
 */
function gatewayOnlyCa(e) {
  for (const [source, file, single] of [
    ["NODE_EXTRA_CA_CERTS", e.NODE_EXTRA_CA_CERTS, false],
    ["SSL_CERT_FILE", e.SSL_CERT_FILE, true],
  ]) {
    if (!file) continue;
    let pem;
    try {
      pem = fs.readFileSync(file, "utf8");
    } catch {
      continue;
    }
    const certs = pem.match(/-----BEGIN CERTIFICATE-----/g)?.length ?? 0;
    if (certs === 0 || (single && certs !== 1)) continue;
    return { source, pem };
  }
  return null;
}

// OpenSSL verification failures (and Node's name check) as error codes.
const TLS_VERIFY_ERROR = /CERT|SIGNATURE|ALTNAME/;

/**
 * One measured request to `url` and what its transport proved (failure-classes spec 3.3.1).
 * The credential only counts as judged by the provider when the HTTPS request went through an
 * authenticated CONNECT and TLS inside the tunnel chained to the gateway CA alone. Nothing is
 * sent when the route is direct, the CONNECT is anonymous or refused, or TLS ends anywhere
 * but the gateway. The receipt holds no header, body, credential or proxy userinfo: only the
 * route, statuses, a TLS verdict, fixed reason tokens and timings.
 */
export function measureTransport(url, headers, e = process.env, timeoutMs = PROVIDER_TIMEOUT_MS) {
  const started = Date.now();
  const u = new URL(url);
  const receipt = {
    target: `${u.hostname}${u.pathname}`,
    route: "direct",
    connect_authenticated: false,
    connect_status: null,
    tls_gateway_ca: null,
    ca_source: null,
    http_status: null,
  };
  const end = (outcome, reason) => ({
    ...receipt,
    outcome,
    ...(reason ? { reason } : {}),
    duration_ms: Date.now() - started,
  });
  if (u.protocol !== "https:") return Promise.resolve(end("inconclusive", "not_https"));
  let proxy = null;
  try {
    const raw = e.HTTPS_PROXY ?? e.https_proxy;
    if (raw && noProxy(u, e)) receipt.route = "no_proxy_bypass";
    else if (raw) proxy = new URL(raw);
  } catch {
    return Promise.resolve(end("inconclusive", "proxy_url_invalid"));
  }
  if (!proxy) return Promise.resolve(end("not_tunneled", receipt.route));
  receipt.route = "connect";
  let auth;
  try {
    auth = proxyAuthorization(proxy);
  } catch {
    return Promise.resolve(end("inconclusive", "proxy_userinfo_invalid"));
  }
  receipt.connect_authenticated = "proxy-authorization" in auth;
  // An anonymous CONNECT is spliced as a plain tunnel: whatever answers is not the gateway.
  if (!receipt.connect_authenticated)
    return Promise.resolve(end("connect_unauthenticated", "no_proxy_userinfo"));
  const ca = gatewayOnlyCa(e);
  receipt.ca_source = ca?.source ?? null;
  if (!ca) return Promise.resolve(end("inconclusive", "gateway_ca_unknown"));
  return new Promise((resolve) => {
    const live = [];
    const timer = setTimeout(() => done("inconclusive", "timeout"), timeoutMs);
    let settled = false;
    const done = (outcome, reason) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      // Innermost first: the TLS socket before the tunnel socket it wraps.
      for (const x of live.reverse()) x.destroy();
      resolve(end(outcome, reason));
    };
    const port = Number(u.port) || 443;
    const connect = http.request({
      hostname: proxy.hostname,
      port: Number(proxy.port) || (proxy.protocol === "https:" ? 443 : 80),
      method: "CONNECT",
      path: `${u.hostname}:${port}`,
      headers: auth,
      agent: false,
    });
    live.push(connect);
    connect.on("error", (err) => done("inconclusive", err.code ?? "proxy_error"));
    connect.on("connect", (res, socket) => {
      live.push(socket);
      receipt.connect_status = res.statusCode;
      if (res.statusCode !== 200) return done("connect_refused", `connect_${res.statusCode}`);
      // Verified against the gateway CA alone: a chain or name that fails aborts the handshake.
      const secure = tls.connect({ socket, servername: u.hostname, ca: ca.pem });
      live.push(secure);
      secure.on("error", (err) => {
        if (!TLS_VERIFY_ERROR.test(err.code ?? ""))
          return done("inconclusive", err.code ?? "tls_error");
        receipt.tls_gateway_ca = false;
        done("tls_not_gateway", err.code);
      });
      secure.on("secureConnect", () => {
        receipt.tls_gateway_ca = true;
        const req = https.request(
          {
            agent: undefined,
            defaultPort: 443,
            hostname: u.hostname,
            port,
            path: `${u.pathname}${u.search}`,
            headers,
            createConnection: () => secure,
          },
          (res) => {
            receipt.http_status = res.statusCode;
            const status = res.statusCode;
            if (status >= 200 && status < 300) return done("provider_accepted");
            if (status !== 401 && status !== 403) return done("inconclusive", "unexpected_status");
            // Only the gateway's own error token is read from a bounded body, never echoed.
            const chunks = [];
            let size = 0;
            const judge = () => {
              let code;
              try {
                code = JSON.parse(Buffer.concat(chunks).toString("utf8")).error;
              } catch {
                code = undefined;
              }
              if (GATEWAY_ERRORS.has(code)) done("gateway_denied", code);
              else done("provider_rejected");
            };
            res.on("data", (c) => {
              chunks.push(c);
              size += c.length;
              if (size >= GATEWAY_BODY_BYTES) judge();
            });
            res.on("end", judge);
            res.on("error", judge);
          },
        );
        live.push(req);
        req.on("error", (err) => done("inconclusive", err.code ?? "request_error"));
        req.end();
      });
    });
    connect.end();
  });
}

/**
 * `--transport-check`: the probe gates, then one `measureTransport` of the executor's probe
 * request. A secret-free receipt with the outcome; exit per TRANSPORT_EXIT (gates: 78, 124, 127).
 * A receipt is evidence about this session's gateway only.
 */
export async function transportCheck(executor, e = process.env, opts = {}) {
  const measured_at = new Date().toISOString();
  const gates = probeGates(executor, e, opts);
  const base = { transport_check: 1, executor, measured_at };
  if (gates.result.code !== 0)
    return {
      code: gates.result.code,
      report: { ...base, outcome: "inconclusive", reason: "probe_gate", gate: gates.result.report },
    };
  const req = providerRequest(executor, gates.env, gates.settings);
  if (req.unproven)
    return { code: 75, report: { ...base, outcome: "inconclusive", reason: req.unproven } };
  const receipt = await (opts.measure ?? measureTransport)(
    req.url,
    req.headers,
    gates.env,
    opts.timeoutMs ?? PROVIDER_TIMEOUT_MS,
  );
  return { code: TRANSPORT_EXIT[receipt.outcome], report: { ...base, ...receipt } };
}

export async function main(argv, e = process.env, { claudeStub = CLAUDE_GATEWAY_STUB } = {}) {
  // Read-only: prints the static evidence matrix; reads no credential, makes no request.
  if (argv.includes("--probe-matrix")) finish(0, { probe_matrix: PROBE_EVIDENCE });
  let parsed;
  try {
    parsed = parseArgs(argv);
  } catch (err) {
    finish(64, { error: "usage", detail: String(err.message), executors: EXECUTORS });
  }
  const { executor, opts } = parsed;
  let identity = { engine: e.ARGUS_ENGINE || "unknown", executor };
  if (!EXECUTORS.includes(executor))
    finish(64, { ...identity, error: "usage", detail: "unknown executor", executors: EXECUTORS });
  // Both describe the harness, so they are read before the executor's lease replaces its env.
  const customHarness = customHarnessActive(e);
  const localRefusal = localHarnessRefusal(executor, e);
  const leased = leasedExecutorEnv(executor, e);
  if (leased) e = withExecutorLease(e, leased);
  if (opts.transportCheck) {
    const checked = await transportCheck(executor, e, { claudeStub });
    finish(checked.code, checked.report, opts.resultFile);
  }
  if (opts.authProbe) {
    const probed = await authProbeWithProvider(executor, e, { claudeStub });
    finish(probed.code, probed.report, opts.resultFile);
  }

  let snapshot;
  let selection;
  let settings = null;
  try {
    snapshot = loadPolicy(e, modelPolicyFile(e));
    // The pinned task context names the engine/account the channel leased; it
    // fills the identity when the process environment does not.
    if (!e.ARGUS_ENGINE && snapshot.context?.engine)
      identity = { ...identity, engine: snapshot.context.engine };
    if (snapshot.context?.account_provider)
      identity = { ...identity, account_provider: snapshot.context.account_provider };
    // Policy never switches executor (no silent fallback): it reports whether the
    // caller's choice is the one the leased accounts' priority prefers.
    if (snapshot.context?.preferred_executor)
      identity = {
        ...identity,
        preferred_executor: snapshot.context.preferred_executor,
        matches_preferred: snapshot.context.preferred_executor === executor,
      };
    // A lease names the proxy route its token is for; the snapshot, the account's own URL.
    settings = parseAccountSettings(
      leased?.ARGUS_ACCOUNT_SETTINGS ??
        snapshot.context?.executor_settings ??
        e.ARGUS_ACCOUNT_SETTINGS,
    );
    if (settings) {
      if (!settingsSupport(executor).length)
        throw new Error(`executor ${executor} cannot use a custom account`);
      identity = {
        ...identity,
        account_label: settings.label,
        account_base_url: settings.base_url,
      };
      // Local Strata ignores the token: fill the OpenCode env reference when the
      // channel did not already inject a key (local harness / local executor).
      if (settings.label === "local" && !env(e, CUSTOM_KEY_ENV))
        e = { ...e, [CUSTOM_KEY_ENV]: "argus-local-harness" };
    }
    const execution = snapshot.context?.execution;
    if (
      execution &&
      (execution.version !== 1 ||
        execution.alternative.mode !== "paired" ||
        execution.executor?.selector.adapter !== executor ||
        (opts.model && opts.model !== execution.executor.model))
    )
      throw new Error("executor/model not authorized by the complete execution alternative");
    const effort = executionEffort(execution, "executor");
    // --model, then the task's pin and the account's model (fixed choices: no chain),
    // then the policy chain.
    selection = selectModel(
      snapshot,
      implementationScope(snapshot, executor),
      executor,
      opts.modelAttempt ?? 1,
      opts.fallbackReason,
      execution?.executor?.model ||
        opts.model ||
        pinnedModel(snapshot, executor) ||
        settings?.model ||
        undefined,
    );
    // Configured, never observed: no executor reports the effort it applied.
    if (effort) selection = { ...selection, configured_effort: effort, observed_effort: null };
  } catch (err) {
    finish(64, { ...identity, error: "model_policy_invalid", detail: err.message });
  }
  // A custom task pin cannot fall through to a native login, local placeholder or
  // harness-only bridge when its independently leased executor is unavailable.
  if (
    snapshot.context?.executor_model?.account_provider === "custom" &&
    ((executor !== "opencode" && executor !== "dsh") ||
      snapshot.context.executor_model.executor !== executor ||
      snapshot.context.executor_account_provider !== "custom" ||
      !snapshot.context.executor_settings ||
      (!leased && e[CUSTOM_KEY_ENV] !== OPENCODE_GATEWAY_SENTINEL))
  )
    finish(78, {
      ...identity,
      blocked: "auth_missing",
      ...(executor === "dsh" ? { code: "dsh_provider_credential_missing" } : {}),
      need: `custom ${executor === "dsh" ? "dsh" : "OpenCode"} executor requires its own lease settings and scoped gateway sentinel`,
    });
  if (
    executor === "dsh" &&
    snapshot.context?.executor_model?.account_provider === "local" &&
    (snapshot.context.executor_account_provider !== "local" || !snapshot.context.executor_settings)
  )
    finish(78, {
      ...identity,
      blocked: "auth_missing",
      code: "dsh_provider_unconfigured",
      need: "local dsh executor requires its own local lease settings",
    });
  // The Copilot CLI's own default model is never used: no model, no run.
  if (executor === "copilot" && !selection.configured_model)
    finish(64, {
      ...identity,
      error: "usage",
      detail: "copilot needs an explicit model (--model, a task pin or the model policy)",
    });
  // The Muse CLI's own default model is never used: no model, no run.
  if (executor === "muse" && !selection.configured_model)
    finish(64, {
      ...identity,
      error: "usage",
      detail: "muse needs an explicit model (--model, a task pin or the model policy)",
    });

  const roots = (e.ARGUS_DELEGATE_ROOTS || "/workspace").split(":").filter(Boolean);
  const cwd = authorizedCwd(opts.cwd || process.cwd(), roots);
  if (!cwd) {
    reportBlocked(e, snapshot, selection, executor, "cwd_not_allowed");
    finish(77, {
      ...identity,
      blocked: "cwd_not_allowed",
      cwd: opts.cwd || process.cwd(),
      allowed_roots: roots,
    });
  }

  // A custom harness's bridge serves only the harness: no executor inherits it.
  if (customHarness) {
    if (!leased) e = withoutCustomHarness(e);
    identity = { ...identity, harness: "custom" };
  }
  if (localRefusal) {
    reportBlocked(e, snapshot, selection, executor, "auth_missing");
    finish(78, {
      ...identity,
      blocked: "auth_missing",
      reason: "local_harness_engine_only",
      need: localRefusal,
    });
  }
  const leasedClaude = executor === "claude" && leased && env(e, "ANTHROPIC_API_KEY", CLAUDE_OAUTH);
  if (leasedClaude) identity = { ...identity, auth_source: "executor_lease" };
  else if (executor === "claude") {
    const restored = restoreClaudeGatewayAuth(e, claudeStub);
    e = restored.env;
    if (restored.source) identity = { ...identity, auth_source: restored.source };
    if (restored.stub) identity = { ...identity, gateway_stub: restored.stub };
    // On a custom harness Claude Code runs only on a real Anthropic account, through
    // the gateway (an Anthropic executor lease); never on the custom account.
    if (customHarness && restored.source !== "gateway_sentinel") {
      reportBlocked(e, snapshot, selection, executor, "auth_missing");
      finish(78, {
        ...identity,
        blocked: "auth_missing",
        reason: "custom_harness_engine_only",
        need: "the custom account serves only the harness; delegate with EXECUTOR agent (Cursor), or lease an Anthropic executor account",
      });
    }
  }
  e = prepareExecutorEnv(executor, e, path.join(cwd, ".argus-delegate-runtime"));
  e = withCliToolsPath(e);
  const kube = scopeKubeconfig(
    executor,
    e,
    attemptKubeconfig(snapshot.context, e.ARGUS_TASK_INTEGRATIONS_ROOT || TASK_INTEGRATIONS_ROOT),
  );
  e = kube.env;
  if (kube.refused) {
    reportBlocked(e, snapshot, selection, executor, "integration_engine_unsupported");
    finish(78, {
      ...identity,
      blocked: "integration_engine_unsupported",
      need: "this task's Kubernetes integration is available to the claude executor only",
    });
  }

  // Auth first: a missing credential blocks, it never reroutes.
  // A leased Claude's base URL is the proxy route of that lease, not a redirect.
  const auth = leasedClaude ? { ok: true } : authStatus(executor, e, os.homedir(), settings);
  if (!auth.ok) {
    reportBlocked(e, snapshot, selection, executor, auth.code ?? "auth_missing");
    finish(78, {
      ...identity,
      blocked: "auth_missing",
      need: auth.need,
      ...(auth.code ? { code: auth.code } : {}),
    });
  }
  // dsh has no provider of its own: the account's base URL and a model are required.
  if (executor === "dsh" && (!settings || !selection.configured_model)) {
    reportBlocked(e, snapshot, selection, executor, "dsh_provider_unconfigured");
    finish(78, {
      ...identity,
      blocked: "auth_missing",
      code: "dsh_provider_unconfigured",
      need: "custom account settings with base_url and model (ARGUS_ACCOUNT_SETTINGS)",
    });
  }

  const version = versionOf(executor === "agent" ? "agent" : executor, e);
  if (version === null) {
    reportBlocked(e, snapshot, selection, executor, "not_installed");
    finish(127, {
      ...identity,
      blocked: "not_installed",
      ...(executor === "dsh" ? { code: "dsh_not_installed" } : {}),
    });
  }

  let prompt = opts.promptFile ? fs.readFileSync(opts.promptFile, "utf8") : await readStdin();
  if (!prompt.trim()) finish(64, { ...identity, error: "usage", detail: "empty prompt" });
  if (opts.review !== undefined) {
    try {
      const {
        prompt: target,
        restore,
        ...review
      } = prepareReview(cwd, opts.review, {
        out: path.resolve(opts.out || path.join(cwd, ".argus-delegate")),
        base: opts.reviewBase,
      });
      process.once("exit", restore);
      identity = { ...identity, review };
      prompt = `${prompt}\n\n${target}`;
    } catch (err) {
      if (!(err instanceof ReviewTargetError)) throw err;
      finish(64, { ...identity, error: "review_target", detail: err.message });
    }
  }
  prompt = preparePrompt(prompt, { readOnly: opts.readOnly });

  const deadline = Date.now() + opts.timeout * 1000;
  // Session continuity 3.6: one executor process per attempt; sequential calls
  // must keep the frozen executor and model.
  const releaseAttempt = holdAttempt(cwd, snapshot.context, executor, selection.configured_model);
  const attempts = [];
  let outcome;
  try {
    do {
      outcome = await runAttempt(
        executor,
        opts,
        e,
        identity,
        version,
        cwd,
        prompt,
        snapshot,
        selection,
        deadline,
        settings,
      );
      attempts.push(outcome.report);
      if (
        outcome.exit === 0 ||
        !selection.has_next ||
        outcome.report.timed_out ||
        outcome.report.signal ||
        outcome.report.interrupted ||
        outcome.report.exit_code === 127 ||
        outcome.report.blocked ||
        /quota|rate.?limit|out of credits|unauthori[sz]ed|authentication|invalid.?api.?key|insufficient.*(credit|balance)/i.test(
          outcome.report.tail + " " + outcome.report.stderr_tail,
        )
      )
        break;
      const previous = selection;
      selection = selectModel(
        snapshot,
        selection.scope,
        executor,
        selection.model_attempt + 1,
        outcome.report.executor_error?.kind || "executor_failed",
      );
      selection.previous_model = previous.configured_model;
      if (previous.configured_effort)
        Object.assign(selection, {
          configured_effort: previous.configured_effort,
          observed_effort: null,
        });
    } while (Date.now() < deadline);
    const code = outcome.exit;
    const report = { ...outcome.report, attempts };
    releaseAttempt();
    finish(code, report);
  } finally {
    releaseAttempt();
  }
}

/** Refuse a concurrent second executor for the same attempt, and refuse a
 * mid-attempt executor/model switch (session continuity 3.6). Sequential calls
 * with the same pin are allowed. */
function holdAttempt(cwd, context, executor, model) {
  const taskId = context?.task_id;
  const attempt = Number(context?.attempt);
  if (!taskId || !Number.isSafeInteger(attempt) || attempt < 1) return () => {};
  // Outside the task worktree: checkpoints/commits must not pick these up, and
  // check_paths would reject `.argus-delegate/` under the repo (session continuity 3.6).
  const dir = path.join(os.tmpdir(), "argus-delegate-attempts");
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  const base = path.join(dir, `attempt-${taskId}-${attempt}`);
  const lockPath = `${base}.pid`;
  const pinPath = `${base}.pin`;
  const pin = `${executor}\n${model || ""}`;
  if (fs.existsSync(lockPath)) {
    const pid = Number(fs.readFileSync(lockPath, "utf8").trim());
    if (Number.isSafeInteger(pid) && pid > 0) {
      try {
        process.kill(pid, 0);
        finish(64, {
          error: "concurrent_executor",
          detail: `attempt ${taskId}#${attempt} already has executor pid ${pid}`,
        });
      } catch {
        // stale lock from a dead process
      }
    }
  }
  if (fs.existsSync(pinPath)) {
    const previous = fs.readFileSync(pinPath, "utf8");
    if (previous !== pin)
      finish(64, {
        error: "frozen_alternative",
        detail: `executor/model switch mid-attempt refused (was ${JSON.stringify(previous)}, now ${JSON.stringify(pin)})`,
      });
  } else {
    fs.writeFileSync(pinPath, pin, { mode: 0o600 });
  }
  fs.writeFileSync(lockPath, String(process.pid), { mode: 0o600 });
  let released = false;
  return () => {
    if (released) return;
    released = true;
    try {
      if (fs.readFileSync(lockPath, "utf8").trim() === String(process.pid)) fs.unlinkSync(lockPath);
    } catch {
      /* ignore */
    }
    // Keep the pin for sequential calls on this attempt; it lives outside the worktree.
  };
}

/** The body of POST /api/accounts/{id}/usage: identifiers and figures only, never a credential. */
export function usagePayload({ taskId, attempt, model, engine, role, usage, key }) {
  const measured = usage.measurement === "measured";
  const attemptN = Number(attempt);
  return {
    task_id: taskId ?? null,
    ...(Number.isSafeInteger(attemptN) && attemptN >= 1 ? { attempt: attemptN } : {}),
    model: model ? String(model).slice(0, 100) : null,
    engine: engine ? String(engine).slice(0, 50) : null,
    role,
    measurement: usage.measurement,
    input_tokens: measured ? usage.input_tokens : null,
    output_tokens: measured ? usage.output_tokens : null,
    cached_input_tokens: measured ? usage.cached_input_tokens : null,
    cost_usd: measured ? usage.cost_usd : null,
    reason: measured ? null : (usage.reason ?? "unknown"),
    run_key: key,
  };
}

/**
 * Best-effort report to Argus. Never throws, never changes the exit code; the reason is
 * a short code (HTTP status or error name), never a message that could echo a header.
 */
export async function reportUsage({ e, accountId, payload, fetchImpl = fetch }) {
  const base = (e.ARGUS_URL ?? "").trim();
  const token = (e.ARGUS_AGENT_TOKEN ?? "").trim();
  if (!accountId) return { status: "skipped", reason: "no_account_id" };
  if (!base || !token) return { status: "skipped", reason: "no_api_env" };
  try {
    const res = await fetchImpl(
      new URL(`/api/accounts/${encodeURIComponent(accountId)}/usage`, base),
      {
        method: "POST",
        headers: { "content-type": "application/json", authorization: `Bearer ${token}` },
        body: JSON.stringify(payload),
        signal: AbortSignal.timeout(USAGE_POST_TIMEOUT_MS),
      },
    );
    if (res.ok) return { status: "sent", reason: res.status === 204 ? "recorded" : "ok" };
    process.stderr.write(`argus-delegate: usage report failed (http_${res.status})\n`);
    return { status: "failed", reason: `http_${res.status}` };
  } catch (err) {
    const reason = String(err?.name || "error").replace(/[^A-Za-z0-9_]/g, "_");
    process.stderr.write(`argus-delegate: usage report failed (${reason})\n`);
    return { status: "failed", reason };
  }
}

async function runAttempt(
  executor,
  opts,
  e,
  identity,
  version,
  cwd,
  prompt,
  snapshot,
  selection,
  deadline,
  settings = null,
) {
  const modelChoice = effectiveModel({
    override: opts.model,
    taskModel: pinnedModel(snapshot, executor),
    settings,
    policyModel: selection.configured_model,
  });
  const stamp = new Date().toISOString().replace(/[:.]/g, "-");
  const out = path.resolve(opts.out || path.join(cwd, ".argus-delegate"));
  fs.mkdirSync(out, { recursive: true });
  const base = path.join(out, `${executor}-${stamp}-${randomUUID().slice(0, 8)}`);
  const reportFile = `${base}.json`;
  const evidence = { ...selection, task: snapshot.context, policy: snapshot.policy };
  fs.writeFileSync(reportFile, JSON.stringify({ ...evidence, status: "started" }) + "\n");
  const lastMessageFile = `${base}.last-message.txt`;
  const overlayFile = `${base}.dsh-overlay.yml`;
  if (executor === "dsh")
    fs.writeFileSync(overlayFile, dshOverlay(settings, selection.configured_model));
  const cmd = buildCommand(
    executor,
    {
      cwd,
      model: selection.configured_model,
      readOnly: opts.readOnly,
      lastMessageFile,
      settings,
      overlayFile,
      effort: selection.configured_effort ?? null,
    },
    e,
  );
  e = applySettingsEnv(executor, e, settings, selection.configured_model);
  e = waitCapEnv(executor, e);
  // A prompt file has no single-argument size limit and stays out of the process list.
  const promptFile = cmd.promptVia === "file" ? `${base}.prompt.txt` : null;
  if (promptFile) fs.writeFileSync(promptFile, prompt, { mode: 0o600 });
  const args =
    cmd.promptVia === "argv"
      ? [...cmd.args, prompt]
      : promptFile
        ? [...cmd.args, "--prompt-file", promptFile]
        : cmd.args;

  const stdoutFile = `${base}.out`;
  const stderrFile = `${base}.err`;
  const outFd = fs.openSync(stdoutFile, "w");
  const errFd = fs.openSync(stderrFile, "w");
  const started = Date.now();
  const startedAt = new Date(started).toISOString();
  const taskIdEarly = snapshot.context?.task_id ?? null;
  const attemptEarly = Number(snapshot.context?.attempt);
  const accountIdEarly = snapshot.context?.executor_account_id ?? null;
  const runKeyEarly = runKey({
    taskId: taskIdEarly,
    agentId: e.ARGUS_AGENT_ID || os.hostname(),
    engine: identity.engine,
    executor,
    startedAt,
  });
  const execKey = `dlg:${runKeyHash(runKeyEarly)}`;
  const selectionKind = selection.model_attempt > 1 ? "model_switch" : "initial";
  const selectionRecord = {
    key: `${execKey}:selection`,
    layer: "delegate",
    kind: selectionKind,
    reason_code: selection.model_attempt > 1 ? "error" : "policy",
    from_model: selection.model_attempt > 1 ? (selection.previous_model ?? null) : null,
    to_model: selection.configured_model ?? null,
    to_executor: executor,
    to_account_id: accountIdEarly,
    execution_key: execKey,
    policy_revision: selection.policy_revision ?? null,
    outcome: "unknown",
  };
  appendModelRelay(e, {
    taskId: taskIdEarly,
    attempt: attemptEarly,
    executions: [
      {
        key: execKey,
        layer: "delegate",
        runtime: "argus-delegate",
        executor,
        state: "running",
        provider: snapshot.context?.executor_account_provider ?? null,
        requested_model: selection.requested_model ?? null,
        configured_model: selection.configured_model ?? null,
        evidence: "not_reported",
        account_id: accountIdEarly,
        delegation_id: path.basename(reportFile, ".json"),
        run_key: runKeyEarly,
        policy_revision: selection.policy_revision ?? null,
        started_at: startedAt,
        ended_at: null,
      },
    ],
    selections: [selectionRecord],
  });
  // The repeat guard hook (Claude only) appends its `looping` line to the milestone relay
  // file; it needs the run's identity and the file. No token, no network.
  const milestoneRelayFile =
    e.ARGUS_MILESTONE_RELAY_FILE ||
    path.join(path.dirname(modelPolicyFile(e)), MILESTONE_RELAY_FILE);
  const childEnv =
    executor === "claude" && taskIdEarly && Number.isSafeInteger(attemptEarly) && attemptEarly >= 1
      ? {
          ...e,
          ARGUS_TASK_ID: taskIdEarly,
          ARGUS_ATTEMPT: String(attemptEarly),
          ARGUS_RUN_KEY: runKeyEarly,
          ARGUS_MILESTONE_RELAY_FILE: milestoneRelayFile,
        }
      : e;
  // Own process group: one signal ends the CLI and everything it started.
  const child = spawn(cmd.bin, args, {
    cwd,
    env: childEnv,
    detached: true,
    stdio: ["pipe", outFd, errFd],
  });
  child.stdin.on("error", () => {});
  child.stdin.end(cmd.promptVia === "stdin" ? prompt : "");

  // The live log: readable lines for the host's relay file. No token, no network;
  // the host (argus.ts) posts them. A failure here never touches the run.
  let live = null;
  try {
    const taskId = snapshot.context?.task_id;
    const attempt = Number(snapshot.context?.attempt);
    if (taskId && Number.isSafeInteger(attempt) && attempt >= 1) {
      const relayFile =
        e.ARGUS_TASK_LOG_FILE || path.join(path.dirname(modelPolicyFile(e)), RELAY_FILE);
      const seconds = (v) => (Number(v) > 0 ? Number(v) * 1000 : undefined);
      live = startLiveLog({
        stdoutFile,
        executor,
        send: createFileRelay({ file: relayFile, taskId, attempt }),
        secrets: [e[CUSTOM_KEY_ENV]?.trim(), ...envSecrets(e)],
        flushMs: seconds(e.ARGUS_LIVELOG_FLUSH_S),
        keepaliveMs: seconds(e.ARGUS_LIVELOG_KEEPALIVE_S),
        intervalMs: seconds(e.ARGUS_LIVELOG_TICK_S),
      });
    }
  } catch {
    live = null;
  }

  // Task changes: the workspace diff, computed here because git must never read the
  // worker's .git on the host. No token, no network; the host puts the snapshot.
  let changes = null;
  try {
    const taskId = snapshot.context?.task_id;
    const attempt = Number(snapshot.context?.attempt);
    if (taskId && Number.isSafeInteger(attempt) && attempt >= 1) {
      const file =
        e.ARGUS_TASK_CHANGES_FILE || path.join(path.dirname(modelPolicyFile(e)), CHANGES_FILE);
      const ms =
        Number(e.ARGUS_CHANGES_TICK_S) > 0 ? Number(e.ARGUS_CHANGES_TICK_S) * 1000 : undefined;
      changes = startChanges({
        cwd,
        file,
        taskId,
        attempt,
        secrets: [e[CUSTOM_KEY_ENV]?.trim(), ...envSecrets(e)],
        intervalMs: ms,
      });
    }
  } catch {
    changes = null;
  }

  // Milestones come from real state, polled while the executor runs and once after it.
  const milestoneRelay =
    taskIdEarly && Number.isSafeInteger(attemptEarly) && attemptEarly >= 1
      ? {
          file: milestoneRelayFile,
          taskId: taskIdEarly,
          attempt: attemptEarly,
          runKey: runKeyEarly,
        }
      : undefined;
  const sink = createSink({ e, out, relay: milestoneRelay });
  const pending = [];
  const tracker = createTracker({
    repository: (e.ARGUS_REPOSITORY_URL ?? "").trim() || undefined,
    probes: {
      head: () => gitHead(cwd),
      output: () => `${scannable(executor, readTail(stdoutFile))}\n${readTail(stderrFile)}`,
      ci: await giteaCiProbe(e),
      pr: await pullRequestProbe(e),
    },
    emit: (m) => pending.push(sink(m)),
  });
  await tracker.start();
  // Running usage of a claude run for the host to post; other executors stay unmeasured
  // until they end (task cost spec 3.8).
  const provisional =
    executor === "claude" && milestoneRelay && accountIdEarly
      ? startProvisionalUsage({
          file:
            e.ARGUS_USAGE_PROVISIONAL_RELAY_FILE ||
            path.join(path.dirname(modelPolicyFile(e)), PROVISIONAL_RELAY_FILE),
          stdoutFile,
          identity: {
            task_id: taskIdEarly,
            attempt: attemptEarly,
            account_id: accountIdEarly,
            run_key: runKeyEarly,
            engine: executor,
          },
        })
      : null;
  const pollSeconds = Number(e.ARGUS_MILESTONE_POLL_S) > 0 ? Number(e.ARGUS_MILESTONE_POLL_S) : 15;
  let polling = Promise.resolve();
  const poller = setInterval(() => {
    provisional?.poll();
    polling = polling.then(() => tracker.poll());
  }, pollSeconds * 1000);

  const killTree = (sig) => {
    try {
      process.kill(-child.pid, sig);
    } catch {
      /* already gone */
    }
  };
  let timedOut = false;
  let interrupted = false;
  let hardKill;
  const stop = () => {
    killTree("SIGTERM");
    hardKill = setTimeout(() => killTree("SIGKILL"), KILL_GRACE_MS);
  };
  const timer = setTimeout(
    () => {
      timedOut = true;
      stop();
    },
    Math.max(1, deadline - Date.now()),
  );
  const interrupt = () => {
    interrupted = true;
    stop();
  };
  for (const sig of ["SIGTERM", "SIGINT"]) process.on(sig, interrupt);

  const { code, signal } = await new Promise((resolve) => {
    child.on("error", (err) => resolve({ code: 127, signal: String(err.code || err.message) }));
    child.on("close", (c, s) => resolve({ code: c, signal: s }));
  });
  for (const sig of ["SIGTERM", "SIGINT"]) process.off(sig, interrupt);
  clearTimeout(timer);
  clearTimeout(hardKill);
  killTree("SIGKILL"); // grandchildren that outlived the CLI
  fs.closeSync(outFd);
  fs.closeSync(errFd);
  live?.stop();
  changes?.stop();
  clearInterval(poller);
  provisional?.poll(); // before the final row, which replaces it
  await polling;
  await tracker.poll();
  if (waitingInput(fs.readFileSync(stdoutFile, "utf8"))) tracker.once("waiting_input", {});
  await Promise.all(pending);

  const artifacts = [stdoutFile, stderrFile];
  if (fs.existsSync(lastMessageFile)) artifacts.push(lastMessageFile);
  const stdoutText = fs.readFileSync(stdoutFile, "utf8");
  // dsh's answer is its final event: it becomes the last message, like Codex's -o file.
  const dsh =
    executor === "dsh" ? dshOutcome(stdoutText, fs.readFileSync(stderrFile, "utf8")) : null;
  if (dsh?.summary) fs.writeFileSync(lastMessageFile, dsh.summary);
  const tailSource = fs.existsSync(lastMessageFile) ? lastMessageFile : stdoutFile;
  const secrets = [e[CUSTOM_KEY_ENV], e.COPILOT_GITHUB_TOKEN, e.META_API_KEY]
    .map((v) => (v ?? "").trim())
    .filter(Boolean);
  const redact = (text) => secrets.reduce((t, s) => t.split(s).join("[redacted]"), text);
  const tail = redact(fs.readFileSync(tailSource, "utf8")).slice(-TAIL_CHARS);
  const stderrText = fs.readFileSync(stderrFile, "utf8");
  const jsonFail =
    dsh && !timedOut && !interrupted
      ? code === 0 || dsh.failure
        ? dsh.failure
        : { kind: "dsh_error", detail: `dsh exited ${code}` }
      : !timedOut && code === 0
        ? executorJsonFailure(executor, stdoutText)
        : executor === "copilot" &&
            !timedOut &&
            !interrupted &&
            copilotAuthRejected(`${stdoutText}\n${stderrText}`)
          ? { kind: "auth_rejected", detail: "GitHub Copilot rejected the credential" }
          : executor === "agy" &&
              !timedOut &&
              !interrupted &&
              agyAuthRejected(`${stdoutText}\n${stderrText}`)
            ? { kind: "auth_rejected", detail: "Google Antigravity rejected the credential" }
            : executor === "muse" &&
                !timedOut &&
                !interrupted &&
                museAuthRejected(`${stdoutText}\n${stderrText}`)
              ? { kind: "auth_rejected", detail: "Muse rejected the credential" }
              : null;
  const dshBlocked = dsh?.auth && !timedOut && !interrupted;
  const exit = timedOut ? 124 : dshBlocked ? 78 : interrupted || jsonFail || code !== 0 ? 1 : 0;
  const taskId = taskIdEarly;
  const usage = parseUsage(executor, stdoutText);
  // Only what the CLI printed: Claude's init model, else the dominant modelUsage entry.
  // Other executors print no verified served model, whatever their usage carries.
  const observedModel =
    executor === "claude" ? (parseClaudeInitModel(stdoutText) ?? usage.model ?? null) : null;
  const key = runKeyEarly;
  // The delegate always runs as the executor role: it reports against the executor account.
  const accountId = accountIdEarly;
  const payload = usagePayload({
    taskId,
    attempt: attemptEarly,
    model: usage.model ?? selection.configured_model,
    engine: executor,
    role: "executor",
    usage,
    key,
  });
  const spoolFile = path.join(out, `usage-${runKeyHash(key)}.json`);
  fs.writeFileSync(spoolFile, JSON.stringify({ account_id: accountId, payload }, null, 2) + "\n");
  let usageReport = await reportUsage({ e, accountId, payload });
  // Inside the worker container there is no Argus token (and there must not be): the NanoClaw
  // host reads this file and posts with its own, after checking the task, attempt and account.
  if (accountId && taskId && usageReport.status !== "sent") {
    const usageRelayFile =
      e.ARGUS_USAGE_RELAY_FILE || path.join(path.dirname(modelPolicyFile(e)), USAGE_RELAY_FILE);
    const queued = appendUsageRecord(usageRelayFile, {
      source: "delegate",
      role: "executor",
      task_id: taskId,
      attempt: snapshot.context?.attempt ?? null,
      account_id: accountId,
      payload,
    });
    if (queued) usageReport = { status: "queued", reason: "host_relay", direct: usageReport };
  }
  // The host exhausts the executor account with a fixed reason (copilot accounts spec 3).
  if (jsonFail?.kind === "auth_rejected" && accountId && taskId) {
    appendAuthRejectedRecord(
      e.ARGUS_USAGE_RELAY_FILE || path.join(path.dirname(modelPolicyFile(e)), USAGE_RELAY_FILE),
      { task_id: taskId, attempt: snapshot.context?.attempt ?? null, account_id: accountId },
    );
  }
  const report = {
    ...identity,
    ...evidence,
    report_file: reportFile,
    status: "finished",
    version,
    model: selection.configured_model,
    model_source: modelChoice.source,
    policy_map: selection.scope,
    model_switch: snapshot.context?.model_switch ?? null,
    provider_block_applied:
      Boolean(settings?.provider) && settingsSupport(executor).includes("provider"),
    cwd,
    read_only: opts.readOnly,
    read_only_enforcement: cmd.readOnlyEnforcement ?? "unknown",
    exit_code: code,
    signal,
    timed_out: timedOut,
    interrupted,
    duration_ms: Date.now() - started,
    artifacts,
    usage,
    run_key: key,
    usage_spool: spoolFile,
    usage_report: usageReport,
    tail,
    stderr_tail: redact(stderrText).slice(-TAIL_CHARS),
    ...(jsonFail ? { executor_error: { ...jsonFail, detail: redact(jsonFail.detail) } } : {}),
    ...(dshBlocked
      ? { blocked: "auth_missing", code: dsh.code, need: redact(jsonFail?.detail ?? "") }
      : {}),
    ...(dsh ? { dsh_version: version } : {}),
  };
  fs.writeFileSync(reportFile, JSON.stringify(report, null, 2) + "\n");
  // Terminal update for the same execution key (fills gaps / advances state).
  const terminalState =
    exit === 0 ? "succeeded" : interrupted ? "cancelled" : timedOut ? "failed" : "failed";
  appendModelRelay(e, {
    taskId,
    attempt: attemptEarly,
    executions: [
      {
        key: execKey,
        layer: "delegate",
        runtime: "argus-delegate",
        executor,
        state: terminalState,
        provider: snapshot.context?.executor_account_provider ?? null,
        requested_model: selection.requested_model ?? null,
        configured_model: selection.configured_model ?? null,
        observed_model: observedModel,
        evidence: observedModel ? "cli_output" : "not_reported",
        // Only Claude prints a served model: for it a missing one is the output's gap.
        evidence_reason: observedModel
          ? null
          : executor === "claude"
            ? "engine_output_has_no_model"
            : "executor_not_verified",
        account_id: accountId,
        delegation_id: path.basename(reportFile, ".json"),
        run_key: key,
        policy_revision: selection.policy_revision ?? null,
        started_at: startedAt,
        ended_at: new Date().toISOString(),
        error_code:
          exit === 0
            ? null
            : timedOut
              ? "timeout"
              : interrupted
                ? "cancelled"
                : jsonFail?.kind || (code != null ? `exit_${code}` : "executor_failed"),
      },
    ],
    selections: [
      {
        ...selectionRecord,
        outcome: exit === 0 ? "succeeded" : "failed",
      },
    ],
    usage: accountId ? { account_id: accountId, payload } : null,
  });
  return { exit, report };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main(process.argv.slice(2));
}
