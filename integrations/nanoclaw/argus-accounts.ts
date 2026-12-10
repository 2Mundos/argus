/**
 * Account switching for the Argus channel.
 *
 * Argus owns the pool of provider accounts and leases one to this agent. The
 * credential never goes to the agent container: it is written into the OneCLI
 * vault, which injects it into the agent's API calls at the network boundary.
 * Replacing the secret's value switches the account for a running agent with no
 * restart (verified against OneCLI 1.42; docs/research/…nanoclaw-integration).
 *
 * One OneCLI secret per agent group (`argus-<agent group id>`), assigned to that
 * group's OneCLI agent in selective mode so it is the only secret the agent can
 * use; a switch is a `PATCH` of its value.
 */

import { localCredentialProblem } from "./argus-local-harness.js";
import {
  type ApiErrorFact,
  boundTail,
  describeApiError,
  STDERR_TAIL_INLINE_BYTES,
} from "./argus-stderr-tail.js";
import { OPENCODE_GATEWAY_PATHS, openRouterExecutorSettings } from "./engines/opencode-gateway.mjs";

export interface CustomLeaseSettings {
  base_url: string;
  label: string | null;
  model: string | null;
  provider: Record<string, unknown> | null;
}

export interface AccountLease {
  lease_id: string;
  account_id: string;
  name: string;
  provider: string;
  kind: string;
  credential: Record<string, unknown>;
  /**
   * `engine` (default): the harness's account; `executor`: a delegated CLI's;
   * `repository`: the project's forge integration, held in this shape for OneCLI.
   */
  role?: "engine" | "executor" | "repository";
  /** Custom accounts: where and how to call for this role (no secret). */
  settings?: CustomLeaseSettings | null;
  /** Internal orchestrator: the `orchestrator.model` harness model, on its provider. */
  model?: string | null;
}

/** `POST /tasks/{id}/repository/credential`: the project's forge integration. */
export interface ForgeCredential {
  kind: "forge";
  integration_id: string;
  name: string;
  provider: "gitea" | "github";
  host: string;
  username: string | null;
  access: "read_only" | "read_write";
  token: string;
  secret_version: number;
  config_version: number;
}

/** The forge credential in the lease shape `applyRepositoryLease` applies. */
export function repositoryLeaseFromForge(cred: ForgeCredential): AccountLease {
  return {
    lease_id: cred.integration_id,
    account_id: cred.integration_id,
    name: cred.name,
    provider: cred.provider,
    kind: "api_key",
    credential: {
      token: cred.token,
      ...(cred.username ? { username: cred.username } : {}),
    },
    role: "repository",
  };
}

/** How a provider's account becomes a OneCLI secret. */
interface ProviderMapping {
  type: string;
  /** The host the secret is injected for; may depend on the credential (API key vs login). */
  host: string | ((credential: Record<string, unknown>) => string);
  /** NanoClaw provider (the harness) that runs on this provider's accounts. */
  engine: string;
  /** Appended to the OneCLI secret name; empty for the first provider. */
  secretSuffix: string;
  /** The secret value out of an Argus credential document. */
  pick(credential: Record<string, unknown>): string | null;
  /** True when the credential is known to be past its own expiry (never logs a value). */
  expired?(credential: Record<string, unknown>, now: number): boolean;
  /** True when the picked value cannot be this provider's token (never logs a value). */
  malformed?(credential: Record<string, unknown>): boolean;
  /**
   * A reason, naming fields and never values, why the document cannot be applied
   * (wrong shape, expired). Checked before `pick`, with the time of the check.
   */
  problem?(credential: Record<string, unknown>, now: number): string | null;
  /**
   * The secret value when the document is not itself a usable token (an API key
   * is traded for an access token here, on the trusted host, so the worker's CLI
   * never makes the trade and never holds what it returns).
   */
  exchange?(credential: Record<string, unknown>, fetchImpl: typeof fetch): Promise<string | null>;
  /** No NanoClaw harness runs on this provider: only a delegated CLI uses it. */
  executorOnly?: boolean;
  /** Engine lease env is applied on the host (local Strata); no OneCLI secret row. */
  harnessEnvOnly?: boolean;
  /**
   * Inject with a generic header secret, one per endpoint (host + path pattern),
   * instead of a typed secret. A request that matches no endpoint is forwarded
   * untouched, so the credential cannot be used on any other path. An endpoint
   * names its own host when the provider spans several; otherwise `host` applies.
   */
  generic?: {
    headerName: string;
    valueFormat: string;
    endpoints: Array<{ suffix: string; pathPattern: string; host?: string }>;
  };
}

const text = (v: unknown): string | null => (typeof v === "string" && v.trim() ? v.trim() : null);

function customCredentialProblem(credential: Record<string, unknown>): string | null {
  const keys = new Set(Object.keys(credential));
  if (keys.size !== 1 || !keys.has("api_key")) return "custom credential must be exactly {api_key}";
  const key = text(credential.api_key);
  if (!key) return "custom credential needs a non-empty api_key string";
  if (/\s|[\r\n\u0000]/.test(key))
    return "api_key must not contain whitespace or control characters";
  return null;
}

export interface NormalizedRepositoryUrl {
  /** github.com is GitHub; every other host is Gitea (GitHub repositories spec 3.1). */
  provider: "gitea" | "github";
  origin: string;
  host: string;
  owner: string;
  repo: string;
  /** Host of the REST API: the forge itself for Gitea, api.github.com for GitHub. */
  apiHost: string;
  apiPath: string;
  gitPathPattern: string;
  cloneUrl: string;
}

/** Normalize repo and repo.git URLs to one API identity and one Git remote. */
export function normalizeRepositoryUrl(raw: string): NormalizedRepositoryUrl {
  let url: URL;
  try {
    url = new URL(raw);
  } catch {
    throw new Error("repository URL is invalid");
  }
  if (
    url.protocol !== "https:" ||
    url.username ||
    url.password ||
    url.search ||
    url.hash ||
    url.pathname.endsWith("/")
  )
    throw new Error("repository URL must be a plain HTTPS repository URL");
  const parts = url.pathname.split("/").filter(Boolean);
  if (parts.length !== 2 || !parts.every((part) => /^[A-Za-z0-9_.-]+$/.test(part)))
    throw new Error("repository URL must identify exactly owner/repository");
  const [owner, rawRepo] = parts;
  const repo = rawRepo.endsWith(".git") ? rawRepo.slice(0, -4) : rawRepo;
  if (!repo) throw new Error("repository name must not be empty");
  const github = url.host === "github.com";
  const apiPath = github ? `/repos/${owner}/${repo}` : `/api/v1/repos/${owner}/${repo}`;
  const gitPath = `/${owner}/${repo}.git`;
  return {
    provider: github ? "github" : "gitea",
    origin: url.origin,
    host: url.host,
    owner,
    repo,
    apiHost: github ? "api.github.com" : url.host,
    apiPath,
    gitPathPattern: `${gitPath}/*`,
    cloneUrl: `${url.origin}${gitPath}`,
  };
}

/** `raw` parsed only when it is written exactly as `origin/owner/repo` or its clone URL. */
function strictRepositoryUrl(raw: string): NormalizedRepositoryUrl | null {
  try {
    const n = normalizeRepositoryUrl(raw);
    return raw === n.cloneUrl || raw === `${n.origin}/${n.owner}/${n.repo}` ? n : null;
  } catch {
    return null;
  }
}

/**
 * Whether a remote names the expected repository: the same text, or, for github.com only,
 * the same origin with owner and repository differing in letter case (and an optional
 * `.git`). Both URLs must be written plainly; nothing is lowercased or rewritten.
 */
export function sameRepositoryRemote(actual: string, expected: string): boolean {
  if (actual === expected) return true;
  const a = strictRepositoryUrl(actual);
  const e = strictRepositoryUrl(expected);
  return (
    !!a &&
    !!e &&
    e.provider === "github" &&
    a.origin === e.origin &&
    a.owner.toLowerCase() === e.owner.toLowerCase() &&
    a.repo.toLowerCase() === e.repo.toLowerCase()
  );
}

/**
 * GitHub's own spelling of the configured repository, from its authenticated repository
 * answer (`full_name`, `clone_url`), or null. Only a plain `https://github.com/owner/repo.git`
 * of the same repository, agreeing with `full_name`, is accepted (GitHub repositories spec 3.2).
 */
export function verifiedCanonicalRepositoryUrl(
  configuredUrl: string,
  reported: unknown,
): string | null {
  let configured: NormalizedRepositoryUrl;
  try {
    configured = normalizeRepositoryUrl(configuredUrl);
  } catch {
    return null;
  }
  if (configured.provider !== "github" || !reported || typeof reported !== "object") return null;
  const { full_name: fullName, clone_url: cloneUrl } = reported as Record<string, unknown>;
  if (typeof fullName !== "string" || typeof cloneUrl !== "string") return null;
  const n = strictRepositoryUrl(cloneUrl);
  if (!n || cloneUrl !== n.cloneUrl || fullName !== `${n.owner}/${n.repo}`) return null;
  return sameRepositoryRemote(n.cloneUrl, configured.cloneUrl) ? n.cloneUrl : null;
}

/** Claude Code's own credentials file: `{ claudeAiOauth: { accessToken, expiresAt, … } }`. */
function claudeAiOauth(
  c: Record<string, unknown>,
): { accessToken?: unknown; expiresAt?: unknown } | null {
  const o = c.claudeAiOauth;
  return o && typeof o === "object" ? (o as Record<string, unknown>) : null;
}

/** Epoch milliseconds or an ISO date, whichever the document holds; null if neither. */
function expiryMs(v: unknown): number | null {
  if (typeof v === "number" && Number.isFinite(v)) return v;
  if (typeof v === "string" && v.trim()) {
    const t = /^\d+$/.test(v.trim()) ? Number(v) : Date.parse(v);
    return Number.isFinite(t) ? t : null;
  }
  return null;
}

/** Codex `auth.json` of a ChatGPT login: a token set. */
function chatgptLogin(c: Record<string, unknown>): boolean {
  const t = c.tokens;
  return (
    c.auth_mode === "chatgpt" &&
    !!t &&
    typeof t === "object" &&
    ["id_token", "access_token", "refresh_token"].every((k) =>
      text((t as Record<string, unknown>)[k]),
    )
  );
}

/** `exp` of a JWT-shaped token in epoch ms, read without checking the signature; null if none. */
export function jwtExpiryMs(token: string): number | null {
  const parts = token.split(".");
  if (parts.length !== 3) return null;
  try {
    const claims = JSON.parse(Buffer.from(parts[1]!, "base64url").toString("utf8"));
    const exp = claims?.exp;
    return typeof exp === "number" && Number.isFinite(exp) ? exp * 1000 : null;
  } catch {
    return null;
  }
}

/** The Cursor CLI treats an access token with under five minutes left as expiring. */
export const CURSOR_EXPIRY_MARGIN_MS = 300_000;
const CURSOR_HOST = "api2.cursor.sh";

/**
 * Why a Cursor document cannot be applied, or null. Two shapes, never mixed: an
 * `api_key`, or an imported login (`accessToken` + `refreshToken`). Only the
 * access token ever reaches the vault; a CLI settings file holds neither.
 */
function cursorProblem(c: Record<string, unknown>, now: number): string | null {
  const hasKey = "api_key" in c;
  const hasLogin = "accessToken" in c;
  if (hasKey && hasLogin) return "give only one of: api_key, accessToken";
  if (!hasKey && !hasLogin)
    return "has neither api_key nor accessToken with refreshToken (a Cursor settings file is not a credential)";
  if (hasKey) {
    const key = text(c.api_key);
    if (!key || /\s/.test(key)) return "api_key must be a non-empty string without whitespace";
    if (jwtExpiryMs(key) !== null)
      return "api_key holds a login token (a JWT); it belongs in accessToken with refreshToken";
    return null;
  }
  const access = text(c.accessToken);
  const missing = [access ? null : "accessToken", text(c.refreshToken) ? null : "refreshToken"];
  if (missing.some(Boolean))
    return `login credential is missing: ${missing.filter(Boolean).join(", ")}`;
  const exp = jwtExpiryMs(access!);
  if (exp === null) return "accessToken is not a JWT with an exp claim";
  if (exp <= now + CURSOR_EXPIRY_MARGIN_MS)
    return "accessToken is expired or about to expire (the channel does not refresh logins)";
  return null;
}

/**
 * Trade a Cursor API key for its access token, the way the CLI does
 * (`POST /auth/exchange_user_api_key`, key as bearer, observed on 2026.10.16),
 * but here on the trusted host. The refresh token in the answer is dropped.
 */
export async function exchangeCursorApiKey(
  apiKey: string,
  fetchImpl: typeof fetch = fetch,
): Promise<string> {
  let res: Response;
  try {
    res = await fetchImpl(`https://${CURSOR_HOST}/auth/exchange_user_api_key`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${apiKey}` },
      body: "{}",
      signal: AbortSignal.timeout(15_000),
    });
  } catch {
    throw new Error("the Cursor API key could not be exchanged (network error)");
  }
  if (!res.ok) throw new Error(`the Cursor API key was not accepted (HTTP ${res.status})`);
  let access: unknown;
  try {
    access = ((await res.json()) as { accessToken?: unknown }).accessToken;
  } catch {
    access = undefined;
  }
  const token = text(access);
  const exp = token ? jwtExpiryMs(token) : null;
  if (!token || exp === null || exp <= Date.now())
    throw new Error("the Cursor API key exchange returned no usable accessToken");
  return token;
}

/** Token prefixes the pinned Copilot CLI accepts (probed on 1.0.105, copilot accounts spec 4). */
const COPILOT_PREFIXES = ["github_pat_", "gho_", "ghu_"];

/**
 * Why a Copilot document cannot be applied, or null: exactly `{token}`, a
 * fine-grained PAT, OAuth or GitHub App user token. Mirrors the core validation
 * on the prefix only; never echoes the value.
 */
export function copilotProblem(c: Record<string, unknown>): string | null {
  const extra = Object.keys(c).filter((k) => k !== "token");
  if (extra.length) return `unexpected fields: ${extra.sort().join(", ")} (only token)`;
  const token = typeof c.token === "string" ? c.token : null;
  if (!token || !token.trim() || /\s/.test(token))
    return "token must be a non-empty string without whitespace";
  if (token.startsWith("ghp_"))
    return "token is a classic personal access token (ghp_), which Copilot does not accept";
  if (!COPILOT_PREFIXES.some((p) => token.startsWith(p) && token.length > p.length))
    return `token must start with one of: ${COPILOT_PREFIXES.join(", ")}`;
  return null;
}

/**
 * Where the pinned Antigravity CLI (`agy 1.5.12`) sends credentials in each mode
 * (verified by offline proxy probe; google accounts spec 3).
 * - API key mode: `x-goog-api-key` on generativelanguage.googleapis.com `/v1beta/models*`.
 * - OAuth subscription mode: `Authorization: Bearer` on userinfo and Cloud Code endpoints.
 */
const GOOGLE_GEMINI_HOST = "generativelanguage.googleapis.com";
export const GOOGLE_GEMINI_ENDPOINTS = [
  { suffix: "-gemini", host: GOOGLE_GEMINI_HOST, pathPattern: "/v1beta/models*" },
];
export const GOOGLE_OAUTH_ENDPOINTS = [
  { suffix: "-userinfo", host: "www.googleapis.com", pathPattern: "/oauth2/v2/userinfo" },
  {
    suffix: "-cloudcode-daily",
    host: "daily-cloudcode-pa.googleapis.com",
    pathPattern: "/v1internal*",
  },
  { suffix: "-cloudcode", host: "cloudcode-pa.googleapis.com", pathPattern: "/v1internal*" },
];

/**
 * Where the Muse CLI (`muse`) sends its credential: `META_API_KEY` takes
 * priority over the account login, so the leased value is delivered as that
 * variable and the gateway injects it as a bearer token on the Meta API host
 * (host observed in the shipped binary's strings; exact API paths are still
 * unprobed, so v1 scopes by host until a proxy probe narrows the paths —
 * muse accounts spec 4).
 */
export const MUSE_API_HOST = "api.meta.ai";
export const MUSE_ENDPOINTS = [{ suffix: "-api", host: MUSE_API_HOST, pathPattern: "/*" }];

/** The access token of a pasted `muse login` auth file (`providers.meta`), or null. */
export function nativeMuseAccessToken(c: Record<string, unknown>): string | null {
  const providers =
    c.providers && typeof c.providers === "object" && !Array.isArray(c.providers)
      ? (c.providers as Record<string, unknown>)
      : null;
  const meta =
    providers?.meta && typeof providers.meta === "object" && !Array.isArray(providers.meta)
      ? (providers.meta as Record<string, unknown>)
      : null;
  return text(meta?.access_token);
}

/** Validate a Muse credential before OneCLI apply; names fields only. */
export function museProblem(c: Record<string, unknown>): string | null {
  const shapes = ["api_key" in c, "oauth_token" in c, nativeMuseAccessToken(c) !== null].filter(
    Boolean,
  ).length;
  if (shapes === 0) return "muse credential needs api_key, oauth_token, or a muse auth file";
  if (shapes > 1)
    return "muse credential must give only one of api_key, oauth_token, or a muse auth file";
  const value = text(c.api_key) ?? text(c.oauth_token) ?? nativeMuseAccessToken(c);
  if (!value) return "muse credential must be a non-empty string";
  return null;
}

const GOOGLE_EXPIRY_MARGIN_MS = 5 * 60 * 1000;

function googleOauthFields(c: Record<string, unknown>): Record<string, unknown> | null {
  if (c.token && typeof c.token === "object" && !Array.isArray(c.token)) {
    return c.token as Record<string, unknown>;
  }
  if ("access_token" in c) return c;
  return null;
}

export function googleCredentialMode(c: Record<string, unknown>): "api_key" | "oauth" | null {
  if ("api_key" in c) return "api_key";
  if ("token" in c || "access_token" in c) return "oauth";
  return null;
}

export function googleOauthAccessToken(c: Record<string, unknown>): string | null {
  const fields = googleOauthFields(c);
  return fields ? text(fields.access_token) : null;
}

export function googleOauthExpiryMs(c: Record<string, unknown>): number | null {
  const fields = googleOauthFields(c);
  if (!fields || typeof fields.expiry !== "string") return null;
  const ms = Date.parse(fields.expiry);
  return Number.isFinite(ms) ? ms : null;
}

/** Validate a Google (Antigravity) credential before OneCLI apply; names fields only. */
export function googleProblem(c: Record<string, unknown>, now = Date.now()): string | null {
  const hasKey = "api_key" in c;
  const hasOauth = "token" in c || "access_token" in c;
  if (!hasKey && !hasOauth) {
    return "google credential needs api_key or an OAuth login document with access_token";
  }
  if (hasKey && hasOauth) {
    return "google credential must give only one of api_key or an OAuth login document";
  }
  if (hasKey) {
    const key = text(c.api_key);
    if (!key) return "google api_key must be a non-empty string";
    if (key.startsWith("ya29.") || key.startsWith("1//")) {
      return "google api_key holds an OAuth token; import it as an OAuth login document";
    }
    return null;
  }
  const fields = googleOauthFields(c);
  if (!fields) return "google token must be a JSON object";
  const access = text(fields.access_token);
  if (!access) return "google OAuth credential is missing access_token";
  if (access.startsWith("AIza")) {
    return "google access_token holds an API key; put it in api_key instead";
  }
  if (fields.expiry !== undefined && fields.expiry !== null) {
    const exp = googleOauthExpiryMs(c);
    if (exp === null) return "google OAuth expiry must be a valid ISO-8601 timestamp";
    if (exp <= now + GOOGLE_EXPIRY_MARGIN_MS) {
      return "google OAuth access_token is expired or within 5m of expiry; renew it in Argus";
    }
  }
  return null;
}

/**
 * Where the pinned Copilot CLI (1.0.105) sends its bearer token for an individual
 * seat, from the fake-credential probe (fixtures/copilot-cli): token validation on
 * api.github.com and model calls on api.individual.githubcopilot.com. Exact paths
 * only; repository secrets on api.github.com keep their own patterns. GAP: the
 * Business and Enterprise hosts (api.business. / api.enterprise.githubcopilot.com)
 * are not probed, so those seats get no injection (copilot accounts spec 4).
 */
const COPILOT_API_HOST = "api.individual.githubcopilot.com";
export const COPILOT_ENDPOINTS = [
  { suffix: "-user", host: "api.github.com", pathPattern: "/copilot_internal/user" },
  { suffix: "-models", host: COPILOT_API_HOST, pathPattern: "/models" },
  { suffix: "-responses", host: COPILOT_API_HOST, pathPattern: "/responses" },
  { suffix: "-chat", host: COPILOT_API_HOST, pathPattern: "/chat/completions" },
  { suffix: "-messages", host: COPILOT_API_HOST, pathPattern: "/v1/messages" },
];

export const PROVIDERS: Record<string, ProviderMapping> = {
  // An API key, or a subscription's OAuth token; OneCLI tells them apart.
  anthropic: {
    type: "anthropic",
    host: "api.anthropic.com",
    engine: "claude",
    secretSuffix: "",
    pick: (c) =>
      text(c.api_key) ??
      text(c.oauth_token) ??
      text(c.token) ??
      text(claudeAiOauth(c)?.accessToken),
    // Only the Claude Code access token expires on its own: never apply one that has.
    expired: (c, now) => {
      if (text(c.api_key) ?? text(c.oauth_token) ?? text(c.token)) return false;
      const at = expiryMs(claudeAiOauth(c)?.expiresAt);
      return at !== null && at <= now;
    },
    // A subscription token is `sk-ant-oat…`; anything else there (say, the sign-in
    // page's `code#state`) would only surface as a 401 in the middle of a run.
    malformed: (c) => {
      if (text(c.api_key)) return false;
      const token = text(c.oauth_token) ?? text(c.token);
      return token !== null && !token.startsWith("sk-ant-oat");
    },
  },
  // Codex: a ChatGPT login (the whole auth.json, which OneCLI keeps fresh and
  // serves to the container as a sentinel file) or an API key.
  openai: {
    type: "openai",
    host: (c) => (chatgptLogin(c) ? "chatgpt.com" : "api.openai.com"),
    engine: "codex",
    secretSuffix: "-openai",
    pick: (c) =>
      chatgptLogin(c)
        ? JSON.stringify(c)
        : c.auth_mode === "apikey"
          ? text(c.OPENAI_API_KEY)
          : null,
  },
  // Cursor: the CLI sends `Authorization: Bearer <token>` to api2.cursor.sh. The
  // container holds a sentinel token; the gateway swaps in the real access token
  // for exactly the paths below, over HTTP/1.1 (it does not negotiate h2). Observed
  // with the shipped CLI against a mock and the real gateway (cursor accounts spec).
  local: {
    type: "generic",
    host: "local",
    engine: "claude",
    secretSuffix: "-local",
    harnessEnvOnly: true,
    problem: (c) => localCredentialProblem(c),
    pick: (c) => JSON.stringify(c),
  },
  custom: {
    type: "openai",
    host: "custom-harness",
    engine: "claude",
    secretSuffix: "-custom",
    harnessEnvOnly: true,
    problem: (c) => customCredentialProblem(c),
    pick: (c) => text(c.api_key),
  },
  cursor: {
    type: "generic",
    host: CURSOR_HOST,
    engine: "",
    executorOnly: true,
    secretSuffix: "-cursor",
    generic: {
      headerName: "Authorization",
      valueFormat: "Bearer {value}",
      endpoints: [
        { suffix: "-agent", pathPattern: "/agent.v1.*" },
        { suffix: "-aiserver", pathPattern: "/aiserver.v1.*" },
      ],
    },
    problem: cursorProblem,
    pick: (c) => text(c.accessToken),
    exchange: async (c, fetchImpl) => {
      const key = text(c.api_key);
      return key ? exchangeCursorApiKey(key, fetchImpl) : null;
    },
  },
  // Muse: the worker holds `META_API_KEY` (the CLI's priority variable, so no
  // other login in the container can supply a different credential); the
  // gateway swaps in the leased value on the Meta API host.
  muse: {
    type: "generic",
    host: MUSE_API_HOST,
    engine: "muse",
    secretSuffix: "-muse",
    generic: {
      headerName: "Authorization",
      valueFormat: "Bearer {value}",
      endpoints: MUSE_ENDPOINTS,
    },
    problem: (c) => museProblem(c),
    pick: (c) => text(c.api_key) ?? text(c.oauth_token) ?? nativeMuseAccessToken(c),
  },
  // GitHub Copilot: the delegated CLI holds a sentinel `COPILOT_GITHUB_TOKEN`; the
  // gateway swaps in the real token for exactly the endpoints above.
  copilot: {
    type: "generic",
    host: COPILOT_API_HOST,
    engine: "",
    executorOnly: true,
    secretSuffix: "-copilot",
    generic: {
      headerName: "Authorization",
      valueFormat: "Bearer {value}",
      endpoints: COPILOT_ENDPOINTS,
    },
    problem: (c) => copilotProblem(c),
    pick: (c) => text(c.token),
  },
  // Google Antigravity (`agy`): API key (`x-goog-api-key` on Gemini API) or imported
  // OAuth subscription (`Authorization: Bearer` on userinfo + Cloud Code). `mappingForLease`
  // picks the mode's secret set from the credential shape; real credentials never enter the worker.
  google: {
    type: "generic",
    host: GOOGLE_GEMINI_HOST,
    engine: "agy",
    secretSuffix: "-google",
    generic: {
      headerName: "x-goog-api-key",
      valueFormat: "{value}",
      endpoints: GOOGLE_GEMINI_ENDPOINTS,
    },
    problem: googleProblem,
    pick: (c) => text(c.api_key) ?? googleOauthAccessToken(c),
  },
};

/**
 * Providers this runtime can technically apply for a lease role: capability of the
 * installed code (a mapping exists, a harness exists for an engine), never an
 * operator preference or order. Argus ranks the accounts of these globally.
 */
export function runtimeProviders(role: "engine" | "executor"): string[] {
  return Object.entries(PROVIDERS)
    .filter(([, mapping]) => role === "executor" || !mapping.executorOnly)
    .map(([provider]) => provider);
}

/** Provider to delegate CLI (`argus-delegate EXECUTOR`); the one table both directions derive from. */
const EXECUTOR_BY_PROVIDER: Record<string, string> = {
  anthropic: "claude",
  openai: "codex",
  cursor: "agent",
  copilot: "copilot",
  google: "agy",
  muse: "muse",
  local: "opencode",
  custom: "opencode",
};

/** The delegate CLI (`argus-delegate EXECUTOR`) that runs on a provider's account. */
export function executorFor(provider: string): string | null {
  return EXECUTOR_BY_PROVIDER[provider] ?? null;
}

/** The provider whose account a named executor runs on (task models 3.1); null when unknown. */
export function providerForExecutor(
  executor: string,
  accountProvider?: string | null,
): string | null {
  if (executor === "opencode" && accountProvider === "custom") return "custom";
  if (executor === "dsh") {
    return accountProvider === "custom" || accountProvider === "local" ? accountProvider : null;
  }
  return Object.entries(EXECUTOR_BY_PROVIDER).find(([, name]) => name === executor)?.[0] ?? null;
}

/** Custom engine bridges never authorize a CLI: only an explicit executor lease does. */
function mappingForLease(lease: AccountLease): ProviderMapping | undefined {
  if (lease.provider === "google") {
    const mode = googleCredentialMode(lease.credential);
    if (mode === "oauth") {
      return {
        ...PROVIDERS.google!,
        host: "daily-cloudcode-pa.googleapis.com",
        generic: {
          headerName: "Authorization",
          valueFormat: "Bearer {value}",
          endpoints: GOOGLE_OAUTH_ENDPOINTS,
        },
      };
    }
    return PROVIDERS.google;
  }
  if (lease.provider !== "custom" || lease.role !== "executor") return PROVIDERS[lease.provider];
  if (!openRouterExecutorSettings(lease.settings) || !lease.settings?.model)
    throw new Error("custom executor requires OpenRouter settings and an executor model");
  return {
    ...PROVIDERS.custom!,
    host: "openrouter.ai",
    secretSuffix: "-custom-executor",
    harnessEnvOnly: false,
    generic: {
      headerName: "Authorization",
      valueFormat: "Bearer {value}",
      endpoints: OPENCODE_GATEWAY_PATHS.map((pathPattern, i) => ({ suffix: `-${i}`, pathPattern })),
    },
  };
}

/**
 * Recommended delegated CLI: that of the executor lease actually held, otherwise the
 * engine's own. A local or custom engine serves only the harness by default (Cursor is
 * leased first); with no executor leased the answer is null: never an unleased Cursor
 * or OpenCode. Claude Code never runs on the local model (the delegate refuses it), so
 * it is not recommended there. A `local` executor lease recommends OpenCode.
 */
export function preferredExecutorForLease(
  engine: Pick<AccountLease, "provider"> | null,
  executor: Pick<AccountLease, "provider"> | null,
): string | null {
  if (executor) {
    return engine?.provider === "local" && executor.provider === "anthropic"
      ? null
      : executorFor(executor.provider);
  }
  // Engine alone: local/custom have no native CLI to recommend without an executor lease.
  if (!engine || engine.provider === "local" || engine.provider === "custom") return null;
  return executorFor(engine.provider);
}

/**
 * The executor provider leased first on a harness that only orchestrates: Cursor on a
 * local (Strata) or custom (bridge) engine lease, so `agent` has its stub (local and
 * custom harness specs). Null: the ordinary executor lease across providers.
 */
export function executorFirst(engineProvider: string | null | undefined): string | null {
  return engineProvider === "local" || engineProvider === "custom" ? "cursor" : null;
}

export class OneCliError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
  }
}

const ONECLI_HTTP_HOSTS = new Set([
  "localhost",
  "127.0.0.1",
  "::1",
  "[::1]",
  "host.docker.internal",
]);

/** Private Docker DNS for the OneCLI admin service (e.g. on `onecli-control`). */
const ONECLI_DOCKER_SERVICE_HOST = "onecli";
const ONECLI_DOCKER_SERVICE_PORT = 10254;
const DOCKER_BUILTIN_NETWORKS = new Set(["bridge", "default", "host", "none"]);

export type OneCliUrlContext = {
  /** User-defined Docker network name (mirrors pool `docker.network` / `ARGUS_NANOCLAW_NETWORK`). */
  dockerNetwork?: string | null;
};

function dockerUserDefinedNetworkOk(network: string | null | undefined): boolean {
  const name = (network ?? "").trim();
  if (!name) return false;
  return !DOCKER_BUILTIN_NETWORKS.has(name.toLowerCase());
}

function onecliPrivateDockerServiceHttpOk(parsed: URL): boolean {
  if (parsed.protocol !== "http:") return false;
  if (parsed.username || parsed.password) return false;
  if (parsed.hostname.toLowerCase() !== ONECLI_DOCKER_SERVICE_HOST) return false;
  const port = parsed.port === "" ? 80 : Number(parsed.port);
  if (port !== ONECLI_DOCKER_SERVICE_PORT) return false;
  const path = parsed.pathname;
  if (path !== "/" && path !== "") return false;
  if (parsed.search || parsed.hash) return false;
  return true;
}

/** Mirror of Argus `NanoclawOptions.onecli_url` (security-hardening spec). */
export function assertOneCliUrl(url: string, context?: OneCliUrlContext): string {
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    throw new Error(`invalid OneCLI URL: ${url}`);
  }
  if (parsed.username || parsed.password) {
    throw new Error("OneCLI URL must not embed credentials");
  }
  const host = parsed.hostname.toLowerCase();
  if (parsed.protocol === "https:") {
    if (!host) throw new Error("OneCLI URL needs a host");
    return url;
  }
  if (parsed.protocol === "http:" && ONECLI_HTTP_HOSTS.has(host)) {
    return url;
  }
  if (onecliPrivateDockerServiceHttpOk(parsed)) {
    const network = context?.dockerNetwork ?? process.env.ARGUS_NANOCLAW_NETWORK;
    if (!dockerUserDefinedNetworkOk(network)) {
      throw new Error(
        "http://onecli:10254 requires ARGUS_NANOCLAW_NETWORK to be a user-defined Docker network (not bridge, default, host, or none; e.g. onecli-control)",
      );
    }
    return url;
  }
  throw new Error(
    "OneCLI URL must be https://, or http:// to localhost / 127.0.0.1 / host.docker.internal / http://onecli:10254 on a private Docker network",
  );
}

export class OneCliClient {
  constructor(
    private readonly baseUrl: string,
    private readonly fetchImpl: typeof fetch = fetch,
    private readonly apiKey?: string,
  ) {
    assertOneCliUrl(baseUrl, { dockerNetwork: process.env.ARGUS_NANOCLAW_NETWORK });
  }

  async call(method: string, path: string, body?: unknown): Promise<any> {
    const res = await this.fetchImpl(this.baseUrl.replace(/\/$/, "") + "/api" + path, {
      method,
      headers: {
        "Content-Type": "application/json",
        ...(this.apiKey ? { Authorization: `Bearer ${this.apiKey}` } : {}),
      },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const raw = await res.text();
    const data = raw ? JSON.parse(raw) : null;
    if (res.status >= 400) {
      // Never echo a response body by default: it can hold secrets or PII.
      const debug = process.env.ARGUS_ONECLI_DEBUG_BODY === "1";
      let code = "error";
      if (data && typeof data === "object" && "error" in data) {
        const err = (data as { error?: unknown }).error;
        if (typeof err === "string" && err.length <= 64) code = err;
        else if (err && typeof err === "object" && "code" in err) {
          const c = (err as { code?: unknown }).code;
          if (typeof c === "string" && c.length <= 64) code = c;
        }
      }
      const detail = debug ? ` ${raw.slice(0, 200)}` : ` ${code}`;
      throw new OneCliError(res.status, `OneCLI ${method} ${path} failed: ${res.status}${detail}`);
    }
    return data;
  }
}

/** The scopes of one spelling of a repository: its REST API and its Git remote. */
function repositoryScopes(repository: NormalizedRepositoryUrl) {
  return {
    rest: { host: repository.apiHost, path: `${repository.apiPath}/*` },
    git: { host: repository.host, path: repository.gitPathPattern },
  };
}

/**
 * The second spelling of a GitHub repository, or null when there is none. It must be the
 * same github.com repository as `repository`, differing in letter case only.
 */
function repositoryAlias(
  repository: NormalizedRepositoryUrl,
  aliasUrl: string | undefined,
): NormalizedRepositoryUrl | null {
  if (aliasUrl === undefined) return null;
  const alias = strictRepositoryUrl(aliasUrl);
  if (!alias || !sameRepositoryRemote(alias.cloneUrl, repository.cloneUrl))
    throw new Error("repository alias must be the same github.com repository in another case");
  return alias.cloneUrl === repository.cloneUrl ? null : alias;
}

const repositorySecretNames = (identifier: string, alias: boolean) => [
  `argus-${identifier}-repository-rest`,
  `argus-${identifier}-repository-git`,
  ...(alias
    ? [`argus-${identifier}-repository-rest-alias`, `argus-${identifier}-repository-git-alias`]
    : []),
];

/**
 * Apply only a repository credential; never return it to the task/agent. `aliasUrl` is the
 * configured spelling of a GitHub repository whose verified canonical spelling is
 * `repositoryUrl`: both get exact REST and Git scopes. Without it, an earlier alias is
 * unassigned.
 */
export async function applyRepositoryLease(
  onecli: OneCliClient,
  target: ApplyTarget,
  lease: AccountLease,
  repositoryUrl: string,
  allowedRepositories: string[],
  activeLeases: AccountLease[],
  aliasUrl?: string,
): Promise<void> {
  const repository = normalizeRepositoryUrl(repositoryUrl);
  const alias = repositoryAlias(repository, aliasUrl);
  if (lease.role !== "repository" || lease.provider !== repository.provider)
    throw new Error(
      `repository lease must use the ${repository.provider} provider and repository role`,
    );
  // GitHub owner and repo names are case-insensitive; other hosts compare as written.
  const allowKey = (r: NormalizedRepositoryUrl) => {
    const k = `${r.origin}/${r.owner}/${r.repo}`;
    return r.provider === "github" ? k.toLowerCase() : k;
  };
  const key = allowKey(repository);
  const allowed = allowedRepositories.some((raw) => {
    try {
      return allowKey(normalizeRepositoryUrl(raw)) === key;
    } catch {
      return false;
    }
  });
  if (!allowed) throw new Error("repository URL is not in the configured allowlist");
  const token = text(lease.credential.token) ?? text(lease.credential.access_token);
  if (!token) throw new Error(`${repository.provider} account has no token field`);
  // GitHub takes any Git username with a token; x-access-token is the documented one.
  const username =
    repository.provider === "github" ? "x-access-token" : text(lease.credential.username);
  if (!username || /[:\r\n]/.test(username) || /[\r\n]/.test(token))
    throw new Error(`${repository.provider} account requires a valid username and token`);
  try {
    const agents: Array<{ id: string; identifier: string }> = await onecli.call("GET", "/agents");
    let agent = agents.find((a) => a.identifier === target.identifier);
    agent ??= await onecli.call("POST", "/agents", {
      name: target.name,
      identifier: target.identifier,
    });
    const secrets: Array<{ id: string; name: string }> = await onecli.call("GET", "/secrets");
    // Smart-HTTP uses Basic auth on both forges. Build this only in the trusted host;
    // OneCLI persists it in its encrypted secret store.
    const basic = Buffer.from(`${username}:${token}`, "utf8").toString("base64");
    const names = repositorySecretNames(target.identifier, !!alias);
    const secretBodies = [repository, ...(alias ? [alias] : [])].flatMap((spelling, i) => {
      const scopes = repositoryScopes(spelling);
      return [
        {
          name: names[2 * i]!,
          value: token,
          hostPattern: scopes.rest.host,
          pathPattern: scopes.rest.path,
          injectionConfig: {
            headerName: "Authorization",
            valueFormat: repository.provider === "github" ? "Bearer {value}" : "token {value}",
          },
        },
        {
          name: names[2 * i + 1]!,
          value: basic,
          hostPattern: scopes.git.host,
          pathPattern: scopes.git.path,
          injectionConfig: { headerName: "Authorization", valueFormat: "Basic {value}" },
        },
      ];
    });
    for (const secretBody of secretBodies) {
      let secret = secrets.find((s) => s.name === secretBody.name);
      if (secret) {
        await onecli.call("PATCH", `/secrets/${secret.id}`, { type: "generic", ...secretBody });
      } else {
        secret = await onecli.call("POST", "/secrets", { type: "generic", ...secretBody });
      }
    }
    await reconcileSecretAssignments(
      onecli,
      agent!.id,
      target.identifier,
      [...activeLeases, lease],
      names,
    );
  } catch {
    // OneCLI error responses can contain request details. Never propagate them
    // where a caller might log the repository credential.
    throw new Error("could not apply repository credential to OneCLI");
  }
}

/** One repository secret's state for the lease's agent, in closed values. */
export interface RepositorySecretCheck {
  state: "assigned" | "unassigned" | "missing";
  /** `unlisted` when OneCLI's secret listing does not include the patterns. */
  scope: "match" | "mismatch" | "unlisted";
}

/** The OneCLI side of a repository lease, read without writing (failure-classes 3.3.1). */
export interface RepositoryAssignmentCheck {
  agent: "found" | "missing";
  secretMode: "selective" | "all" | "unknown";
  rest: RepositorySecretCheck;
  git: RepositorySecretCheck;
  /**
   * The alias secrets of a second GitHub spelling: present when one is expected, or when
   * one is assigned that was not (then with scope `mismatch`).
   */
  alias?: { rest: RepositorySecretCheck; git: RepositorySecretCheck };
  /** The scopes the secrets must have: hosts and path patterns derived on the host. */
  scopes: {
    rest: { host: string; path: string };
    git: { host: string; path: string };
    alias?: { rest: { host: string; path: string }; git: { host: string; path: string } };
  };
}

export function assignmentConfirmed(check: RepositoryAssignmentCheck): boolean {
  const ok = (s: RepositorySecretCheck) => s.state === "assigned" && s.scope !== "mismatch";
  return (
    check.agent === "found" &&
    ok(check.rest) &&
    ok(check.git) &&
    (!check.alias || (ok(check.alias.rest) && ok(check.alias.git)))
  );
}

/**
 * Confirm, with admin reads only, that the agent has every repository secret assigned
 * and scoped to this repository: both spellings when `aliasUrl` is given, and no alias
 * otherwise. Throws a fixed message when OneCLI cannot be read.
 */
export async function verifyRepositoryAssignment(
  onecli: OneCliClient,
  target: Pick<ApplyTarget, "identifier">,
  repositoryUrl: string,
  aliasUrl?: string,
): Promise<RepositoryAssignmentCheck> {
  const repository = normalizeRepositoryUrl(repositoryUrl);
  const alias = repositoryAlias(repository, aliasUrl);
  const scopes = {
    ...repositoryScopes(repository),
    ...(alias ? { alias: repositoryScopes(alias) } : {}),
  };
  const absent: RepositorySecretCheck = { state: "missing", scope: "unlisted" };
  try {
    const agents: Array<{ id: string; identifier: string; secretMode?: unknown }> =
      await onecli.call("GET", "/agents");
    const agent = agents.find((a) => a.identifier === target.identifier);
    if (!agent)
      return { agent: "missing", secretMode: "unknown", rest: absent, git: absent, scopes };
    const secrets: Array<{
      id: string;
      name: string;
      hostPattern?: unknown;
      pathPattern?: unknown;
    }> = await onecli.call("GET", "/secrets");
    const assigned: unknown = await onecli.call("GET", `/agents/${agent.id}/secrets`);
    const ids = new Set(
      Array.isArray(assigned) ? assigned.filter((id) => typeof id === "string") : [],
    );
    const check = (name: string, scope: { host: string; path: string }): RepositorySecretCheck => {
      const secret = secrets.find((s) => s.name === name);
      if (!secret) return absent;
      const listed =
        typeof secret.hostPattern === "string" && typeof secret.pathPattern === "string";
      return {
        state: ids.has(secret.id) ? "assigned" : "unassigned",
        scope: !listed
          ? "unlisted"
          : secret.hostPattern === scope.host && secret.pathPattern === scope.path
            ? "match"
            : "mismatch",
      };
    };
    const mode = agent.secretMode;
    const [restName, gitName, aliasRest, aliasGit] = repositorySecretNames(target.identifier, true);
    let aliasCheck: RepositoryAssignmentCheck["alias"];
    if (scopes.alias) {
      aliasCheck = {
        rest: check(aliasRest!, scopes.alias.rest),
        git: check(aliasGit!, scopes.alias.git),
      };
    } else {
      // An alias nobody expects still widens the lease while it is assigned.
      const stale = (name: string): RepositorySecretCheck => {
        const secret = secrets.find((s) => s.name === name);
        return secret && ids.has(secret.id)
          ? { state: "assigned", scope: "mismatch" }
          : { state: "missing", scope: "unlisted" };
      };
      const rest = stale(aliasRest!);
      const git = stale(aliasGit!);
      if (rest.state === "assigned" || git.state === "assigned") aliasCheck = { rest, git };
    }
    return {
      agent: "found",
      secretMode: mode === "selective" || mode === "all" ? mode : "unknown",
      rest: check(restName!, scopes.rest),
      git: check(gitName!, scopes.git),
      ...(aliasCheck ? { alias: aliasCheck } : {}),
      scopes,
    };
  } catch {
    throw new Error("could not read the OneCLI repository assignment");
  }
}

/** Unassign the repository secret so a released lease is no longer usable. */
export async function releaseRepositoryLease(
  onecli: OneCliClient,
  target: ApplyTarget,
  activeLeases: AccountLease[],
): Promise<void> {
  const agents: Array<{ id: string; identifier: string }> = await onecli.call("GET", "/agents");
  const agent = agents.find((a) => a.identifier === target.identifier);
  if (!agent) return;
  await reconcileSecretAssignments(onecli, agent.id, target.identifier, activeLeases);
}

/** Reconcile the complete currently-held lease set; GET /agents has no assignments. */
async function reconcileSecretAssignments(
  onecli: OneCliClient,
  agentId: string,
  identifier: string,
  leases: AccountLease[],
  repositoryNames: string[] = [],
): Promise<void> {
  const secrets: Array<{ id: string; name: string }> = await onecli.call("GET", "/secrets");
  const names = new Set<string>();
  for (const lease of leases) {
    if (lease.role === "repository") continue;
    const mapping = mappingForLease(lease);
    if (!mapping) throw new Error("unsupported active lease provider");
    // A harness-env-only account (local Strata) has no OneCLI secret.
    if (mapping.harnessEnvOnly) continue;
    secretNames(identifier, mapping).forEach((name) => names.add(name));
  }
  // Every repository secret not named here, alias included, ends up unassigned.
  repositoryNames.forEach((name) => names.add(name));
  const secretIds = [...names].map((name) => secrets.find((secret) => secret.name === name)?.id);
  if (secretIds.some((id) => !id)) throw new Error("active lease secret is missing from OneCLI");
  const mcp = secrets.find((secret) => secret.name === argusMcpSecretName(identifier));
  if (mcp) secretIds.push(mcp.id);
  await onecli.call("PUT", `/agents/${agentId}/secrets`, { secretIds });
  await onecli.call("PATCH", `/agents/${agentId}/secret-mode`, { mode: "selective" });
}

export interface ApplyTarget {
  /** The OneCLI agent identifier NanoClaw uses: the agent group id. */
  identifier: string;
  /** Display name for the OneCLI agent if it has to be created. */
  name: string;
}

/** The OneCLI secret names a provider's account occupies for one agent group. */
function secretNames(identifier: string, mapping: ProviderMapping): string[] {
  const base = `argus-${identifier}${mapping.secretSuffix}`;
  return mapping.generic ? mapping.generic.endpoints.map((e) => `${base}${e.suffix}`) : [base];
}

export type LeaseApplyFailureReason = "auth_expired" | "auth_missing" | "provider_unavailable";

/** Structured credential-application error so execution chains classify role and cause. */
export class LeaseApplyError extends Error {
  readonly role: "harness" | "executor";
  readonly reason: LeaseApplyFailureReason;

  constructor(message: string, role: "harness" | "executor", reason: LeaseApplyFailureReason) {
    super(message);
    this.name = "LeaseApplyError";
    this.role = role;
    this.reason = reason;
  }
}

function classifyCredentialProblem(problem: string): LeaseApplyFailureReason {
  if (
    /\bexpired\b|about to expire|not accepted \(HTTP (?:401|403)\)|no usable accessToken/i.test(
      problem,
    )
  ) {
    return "auth_expired";
  }
  if (/\bmissing\b|\bneither\b|needs api_key|must be a non-empty|holds an? /i.test(problem)) {
    return "auth_missing";
  }
  return "provider_unavailable";
}

/** Validate a lease and turn its credential into what OneCLI stores. */
async function secretFor(
  lease: AccountLease,
  fetchImpl: typeof fetch,
): Promise<{ mapping: ProviderMapping; value: string; host: string }> {
  const role: "harness" | "executor" = lease.role === "executor" ? "executor" : "harness";
  const mapping = mappingForLease(lease);
  if (!mapping) {
    throw new LeaseApplyError(
      `provider ${JSON.stringify(lease.provider)} cannot be applied to OneCLI (known: ${Object.keys(PROVIDERS).join(", ")})`,
      role,
      "provider_unavailable",
    );
  }
  const problem = mapping.problem?.(lease.credential, Date.now());
  if (problem) {
    throw new LeaseApplyError(
      `account ${lease.name} (${lease.provider}): ${problem}`,
      role,
      classifyCredentialProblem(problem),
    );
  }
  if (mapping.expired?.(lease.credential, Date.now())) {
    throw new LeaseApplyError(
      `account ${lease.name} has an expired ${lease.provider} access token: renew it in Argus (the channel does not refresh OAuth tokens)`,
      role,
      "auth_expired",
    );
  }
  if (mapping.malformed?.(lease.credential)) {
    throw new LeaseApplyError(
      `account ${lease.name} holds an ${lease.provider} credential that is not a token (expected sk-ant-oat…): renew it in Argus with the token from \`claude setup-token\``,
      role,
      "auth_expired",
    );
  }
  let value: string | null | undefined;
  try {
    value =
      mapping.pick(lease.credential) ?? (await mapping.exchange?.(lease.credential, fetchImpl));
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    throw new LeaseApplyError(msg, role, classifyCredentialProblem(msg));
  }
  if (!value) {
    throw new LeaseApplyError(
      `account ${lease.name} has no usable credential field for ${lease.provider}`,
      role,
      "auth_missing",
    );
  }
  const host = typeof mapping.host === "function" ? mapping.host(lease.credential) : mapping.host;
  return { mapping, value, host };
}

export interface AppliedLeases {
  /** The NanoClaw provider (engine) that runs on the first lease's account. */
  engine: string;
  /** When the value injected for the `executor` lease stops working (epoch ms), if it says. */
  executorExpiresAt: number | null;
}

/**
 * Write one lease secret: PATCH the vault entry when it exists, else create it
 * (`create`; a refresh only updates what the lease apply made). Returns its id.
 * Shared by the lease apply and the mid-lease refresh so the naming and the body
 * stay one thing.
 */
async function writeSecret(
  onecli: OneCliClient,
  secrets: Array<{ id: string; name: string }>,
  mapping: ProviderMapping,
  index: number,
  secretName: string,
  value: string,
  host: string,
  create: boolean,
): Promise<string> {
  const endpoint = mapping.generic?.endpoints[index];
  const body = endpoint
    ? {
        name: secretName,
        type: "generic",
        value,
        hostPattern: endpoint.host ?? host,
        pathPattern: endpoint.pathPattern,
        injectionConfig: {
          headerName: mapping.generic!.headerName,
          valueFormat: mapping.generic!.valueFormat,
        },
      }
    : { name: secretName, type: mapping.type, value, hostPattern: host };
  let secret = secrets.find((s) => s.name === secretName);
  if (secret) {
    // A credential-dependent host (API key vs login) may change with the value;
    // a generic secret is always sent whole so its host, path and header are ours.
    await onecli.call(
      "PATCH",
      `/secrets/${secret.id}`,
      endpoint
        ? body
        : typeof mapping.host === "function"
          ? { value, hostPattern: host }
          : { value },
    );
  } else if (create) {
    secret = await onecli.call("POST", "/secrets", body);
  } else {
    throw new Error(`vault secret ${secretName} is missing; the lease must be applied again`);
  }
  return secret!.id;
}

/**
 * Make `leases` exactly the credentials this agent group can use (first lease =
 * the engine's). Idempotent. A secret of an earlier lease that is not in the
 * list is unassigned, so a released lease leaves no usable residual secret.
 */
export async function applyLeasesDetailed(
  onecli: OneCliClient,
  target: ApplyTarget,
  leases: AccountLease[],
  fetchImpl: typeof fetch = fetch,
): Promise<AppliedLeases> {
  try {
    return await applyLeasesPrepared(onecli, target, leases, fetchImpl);
  } catch (err) {
    if (leases.some((l) => l.provider === "custom" && l.role === "executor"))
      throw new LeaseApplyError(
        "could not apply the custom executor lease to OneCLI",
        "executor",
        "provider_unavailable",
      );
    throw err;
  }
}

async function applyLeasesPrepared(
  onecli: OneCliClient,
  target: ApplyTarget,
  leases: AccountLease[],
  fetchImpl: typeof fetch = fetch,
): Promise<AppliedLeases> {
  if (leases.length === 0) throw new Error("applyLeases needs at least one lease");
  const prepared = [];
  for (const lease of leases.filter((l) => l.role !== "repository")) {
    prepared.push({ lease, ...(await secretFor(lease, fetchImpl)) });
  }
  if (prepared[0]?.mapping.executorOnly)
    throw new Error(`provider ${prepared[0].lease.provider} is an executor, not an engine`);

  const agents: Array<{ id: string; identifier: string }> = await onecli.call("GET", "/agents");
  let agent = agents.find((a) => a.identifier === target.identifier);
  agent ??= await onecli.call("POST", "/agents", {
    name: target.name,
    identifier: target.identifier,
  });

  const secrets: Array<{ id: string; name: string }> = await onecli.call("GET", "/secrets");
  const ids: string[] = [];
  const done = new Set<string>();
  let executorExpiresAt: number | null = null;
  for (const { lease, mapping, value, host } of prepared) {
    const names = secretNames(target.identifier, mapping);
    if (done.has(names[0]!)) continue; // one account per provider: the first lease wins
    done.add(names[0]!);
    if (mapping.harnessEnvOnly) continue;
    if (lease.role === "executor") {
      executorExpiresAt =
        jwtExpiryMs(value) ??
        (lease.provider === "google" ? googleOauthExpiryMs(lease.credential) : null);
    }
    for (const [index, secretName] of names.entries()) {
      ids.push(await writeSecret(onecli, secrets, mapping, index, secretName, value, host, true));
    }
  }
  if (leases.some((lease) => lease.role === "repository")) {
    for (const suffix of ["rest", "git"]) {
      const name = `argus-${target.identifier}-repository-${suffix}`;
      const secret = secrets.find((item) => item.name === name);
      if (!secret) throw new Error("active repository lease secret is missing from OneCLI");
      ids.push(secret.id);
    }
  }
  // The orchestrator's Argus MCP token stays assigned beside its accounts.
  const mcp = secrets.find((s) => s.name === argusMcpSecretName(target.identifier));
  if (mcp) ids.push(mcp.id);
  await onecli.call("PUT", `/agents/${agent!.id}/secrets`, { secretIds: ids });
  await onecli.call("PATCH", `/agents/${agent!.id}/secret-mode`, { mode: "selective" });
  return { engine: prepared[0]!.mapping.engine, executorExpiresAt };
}

/** `applyLeasesDetailed`, returning only the engine (the NanoClaw provider to run). */
export async function applyLeases(
  onecli: OneCliClient,
  target: ApplyTarget,
  leases: AccountLease[],
  fetchImpl: typeof fetch = fetch,
): Promise<string> {
  return (await applyLeasesDetailed(onecli, target, leases, fetchImpl)).engine;
}

/** The single-lease form of `applyLeases`. */
export const applyLease = (
  onecli: OneCliClient,
  target: ApplyTarget,
  lease: AccountLease,
): Promise<string> => applyLeases(onecli, target, [lease]);

/**
 * Update the vault secrets of an applied Google lease with its refreshed credential
 * (docs/specs/google-accounts.spec.md, "Mid-lease credential refresh"). The three
 * secrets are the ones `applyLeasesDetailed` wrote and the agent already holds, so
 * only their values change; a missing one means the lease must be applied again.
 * Returns when the written token stops working (epoch ms), if the credential says.
 */
export async function refreshGoogleSecrets(
  onecli: OneCliClient,
  target: ApplyTarget,
  lease: AccountLease,
  fetchImpl: typeof fetch = fetch,
): Promise<number | null> {
  if (lease.provider !== "google") throw new Error("only a google lease has refreshable secrets");
  const { mapping, value, host } = await secretFor(lease, fetchImpl);
  const secrets: Array<{ id: string; name: string }> = await onecli.call("GET", "/secrets");
  for (const [index, name] of secretNames(target.identifier, mapping).entries()) {
    await writeSecret(onecli, secrets, mapping, index, name, value, host, false);
  }
  return googleOauthExpiryMs(lease.credential);
}

/** Re-apply this long before the delivered Google token expires. */
export const GOOGLE_REFRESH_MARGIN_MS = 8 * 60_000;
/** The refresh period when the credential does not say when its token expires. */
export const GOOGLE_REFRESH_FALLBACK_MS = 40 * 60_000;
/** The server allows one provider attempt per account per 60 s; wait a little longer. */
export const GOOGLE_REFRESH_RETRY_MS = 65_000;
/** Transient answers retried per cycle before the token's expiry. */
export const GOOGLE_REFRESH_MAX_RETRIES = 4;

export type GoogleRefreshRole = "engine" | "executor";
/** `rejected`: the refresh token is refused (renew the account); `gone`: the lease or claim ended. */
export type GoogleRefreshOutcome = "refreshed" | "rejected" | "gone" | "unavailable";

export interface GoogleRefreshTask {
  id: string;
  attempt: number;
}

export interface GoogleRefresherDeps {
  now: () => number;
  /** Schedule `fn` after `ms`; the result cancels it. */
  setTimer: (fn: () => void, ms: number) => () => void;
  /** `POST /accounts/{id}/credential/refresh`; throws the server's `{status, code}` error. */
  refresh: (
    lease: AccountLease,
    body: { task_id: string; attempt: number; role: GoogleRefreshRole; force: boolean },
  ) => Promise<AccountLease>;
  /** Write the refreshed credential into the vault (`refreshGoogleSecrets`); returns its expiry. */
  apply: (lease: AccountLease) => Promise<number | null>;
  /** The server refused the refresh token for good: fail the attempt. Never throws into the timer. */
  onRejected: (role: GoogleRefreshRole, lease: AccountLease) => void | Promise<void>;
  /** Non-secret facts only. */
  log: (level: "info" | "warn", message: string, fields: Record<string, unknown>) => void;
}

interface Held {
  lease: AccountLease;
  task: GoogleRefreshTask;
  cancel: (() => void) | null;
  /** Bumped by every stop and restart: a refresh that finishes under an older one is dropped. */
  epoch: number;
}

/**
 * Keeps the vault copy of a leased Google account's token fresh. The lease apply
 * writes a snapshot; this re-applies it before the token expires (one timer per
 * role), and `recover` forces a refresh when agy still saw a 401. No timer outlives
 * its lease: `stop`/`stopAll` cancel it and an in-flight refresh that finishes after
 * a stop writes nothing. Never logs a token, a refresh token or a message.
 */
export class GoogleCredentialRefresher {
  private readonly held = new Map<GoogleRefreshRole, Held>();

  constructor(private readonly deps: GoogleRefresherDeps) {}

  /** Hold `lease` for `role` (replacing any earlier one) and schedule its refresh. */
  start(role: GoogleRefreshRole, lease: AccountLease, task: GoogleRefreshTask): void {
    this.stop(role);
    if (lease.provider !== "google") return;
    const entry: Held = { lease, task, cancel: null, epoch: (this.held.get(role)?.epoch ?? 0) + 1 };
    this.held.set(role, entry);
    const expiry = googleOauthExpiryMs(lease.credential);
    const wait =
      expiry === null
        ? GOOGLE_REFRESH_FALLBACK_MS
        : Math.max(expiry - GOOGLE_REFRESH_MARGIN_MS - this.deps.now(), GOOGLE_REFRESH_RETRY_MS);
    this.schedule(role, entry, wait, 0);
  }

  stop(role: GoogleRefreshRole): void {
    const entry = this.held.get(role);
    if (!entry) return;
    entry.cancel?.();
    entry.epoch += 1;
    this.held.delete(role);
  }

  stopAll(): void {
    for (const role of [...this.held.keys()]) this.stop(role);
  }

  /** Whether a timer is armed for `role` (tests and diagnostics). */
  has(role: GoogleRefreshRole): boolean {
    return this.held.has(role);
  }

  /**
   * Refresh now, forced, and re-apply: the recovery for a provider 401. Does not call
   * `onRejected`; the caller fails the attempt on `rejected`.
   */
  async recover(role: GoogleRefreshRole): Promise<GoogleRefreshOutcome> {
    const entry = this.held.get(role);
    if (!entry) return "gone";
    entry.cancel?.();
    entry.cancel = null;
    const outcome = await this.once(role, entry, true);
    if (outcome === "refreshed" || outcome === "unavailable") {
      if (this.held.get(role) === entry) this.schedule(role, entry, this.nextWait(entry), 0);
    }
    return outcome;
  }

  private nextWait(entry: Held): number {
    const expiry = googleOauthExpiryMs(entry.lease.credential);
    return expiry === null
      ? GOOGLE_REFRESH_FALLBACK_MS
      : Math.max(expiry - GOOGLE_REFRESH_MARGIN_MS - this.deps.now(), GOOGLE_REFRESH_RETRY_MS);
  }

  private schedule(role: GoogleRefreshRole, entry: Held, ms: number, retries: number): void {
    entry.cancel = this.deps.setTimer(() => {
      entry.cancel = null;
      void this.fire(role, entry, retries);
    }, ms);
  }

  private async fire(role: GoogleRefreshRole, entry: Held, retries: number): Promise<void> {
    if (this.held.get(role) !== entry) return;
    const outcome = await this.once(role, entry, false);
    if (this.held.get(role) !== entry) return;
    if (outcome === "refreshed") {
      this.schedule(role, entry, this.nextWait(entry), 0);
    } else if (outcome === "unavailable") {
      const expiry = googleOauthExpiryMs(entry.lease.credential);
      const next = this.deps.now() + GOOGLE_REFRESH_RETRY_MS;
      if (retries < GOOGLE_REFRESH_MAX_RETRIES && (expiry === null || next < expiry)) {
        this.schedule(role, entry, GOOGLE_REFRESH_RETRY_MS, retries + 1);
      } else {
        this.deps.log("warn", "Google credential refresh gave up before the token expiry", {
          role,
          account: entry.lease.name,
          retries,
        });
        this.stop(role);
      }
    } else if (outcome === "rejected") {
      this.stop(role);
      try {
        await this.deps.onRejected(role, entry.lease);
      } catch (err) {
        this.deps.log("warn", "Could not fail the attempt after a rejected credential refresh", {
          role,
          err: err instanceof Error ? err.name : "error",
        });
      }
    } else {
      this.stop(role);
    }
  }

  /** One refresh and re-apply. On success `entry.lease` becomes the refreshed lease. */
  private async once(
    role: GoogleRefreshRole,
    entry: Held,
    force: boolean,
  ): Promise<GoogleRefreshOutcome> {
    const epoch = entry.epoch;
    let refreshed: AccountLease;
    try {
      refreshed = await this.deps.refresh(entry.lease, {
        task_id: entry.task.id,
        attempt: entry.task.attempt,
        role,
        force,
      });
    } catch (err) {
      const { status, code } = err as { status?: unknown; code?: unknown };
      if (entry.epoch !== epoch) return "gone";
      if (status === 409 && code === "credential_refresh_rejected") return "rejected";
      // A conflict (`not_leased`, a stale attempt, a missing credential) or a missing
      // claim means the lease is over; a 503 or a transport error is worth another try.
      if (status === 409 || status === 404 || status === 403) {
        this.deps.log("info", "Google credential refresh stopped: the lease is gone", {
          role,
          code: typeof code === "string" ? code : null,
        });
        return "gone";
      }
      this.deps.log("warn", "Google credential refresh did not succeed", {
        role,
        account: entry.lease.name,
        status: typeof status === "number" ? status : null,
        code: typeof code === "string" ? code : null,
      });
      return "unavailable";
    }
    if (entry.epoch !== epoch) return "gone";
    try {
      await this.deps.apply({ ...refreshed, role });
    } catch {
      // The vault write failed (names nothing secret); the token is not delivered yet.
      this.deps.log("warn", "Google credential could not be written to the vault", {
        role,
        account: entry.lease.name,
      });
      return "unavailable";
    }
    if (entry.epoch !== epoch) return "gone";
    entry.lease = { ...refreshed, role };
    this.deps.log("info", "Google credential re-applied to the vault", {
      role,
      account: refreshed.name,
    });
    return "refreshed";
  }
}

/** `stated`: the provider gave a time with a zone; `ambiguous`: it named one we cannot place; `absent`: none. */
export type ResetStatus = "stated" | "ambiguous" | "absent";
export type QuotaCode = "quota_exhausted" | "auth_expired";
export type FailureSource = "structured" | "notice" | "log";

export type FailureKind =
  | {
      kind: "exhausted";
      reason: string;
      until?: string;
      code?: QuotaCode;
      resetStatus?: ResetStatus;
      /** The provider's own words about the reset, bounded; never a guessed time. */
      resetText?: string;
      source?: FailureSource;
    }
  | {
      kind: "auth_rejected";
      reason: string;
      source?: FailureSource;
    }
  | { kind: "failed"; reason: string };

/** Control characters folded to spaces, whitespace collapsed: the text classified (URLs and all, so a JSON envelope still parses). */
function foldNotice(notice: string): string {
  return notice
    .replace(/[\x00-\x1f\x7f]+/g, " ")
    .replace(/\s{2,}/g, " ")
    .trim();
}

const SANITIZE_INPUT_FACTOR = 8;

/** Drop a `?`/`#` suffix when at least one path character precedes it. */
function stripUrlQuery(url: string): string {
  const restAt = url.indexOf("://") + 3;
  const cut = url.slice(restAt).search(/[?#]/);
  return cut <= 0 ? url : url.slice(0, restAt + cut);
}

/**
 * One line of provider text: control characters to spaces, bearer-like tokens and
 * URL query strings removed, bounded. Never a prompt or a credential. Mirrors
 * `argus_core.quota.sanitize_notice` (both are tested on one shared fixture).
 */
export function sanitizeNotice(notice: string, limit = 500): string {
  return foldNotice(notice)
    .slice(0, limit * SANITIZE_INPUT_FACTOR)
    .replace(/\b(?:bearer\s+|sk-|eyJ)[A-Za-z0-9._~+/=-]{8,}/gi, "[redacted]")
    .replace(/https?:\/\/[^\s)]+/g, stripUrlQuery)
    .replace(/\s{2,}/g, " ")
    .trim()
    .slice(0, limit);
}

/** Structured Codex error codes that mean "this account's quota is spent". */
const STRUCTURED_QUOTA_CODES = new Set([
  "usagelimitexceeded",
  "usage_limit_exceeded",
  "usage_limit_reached",
  "insufficient_quota",
  "resource_exhausted",
]);

const NOTICE_PREFIX =
  /^(?:(?:codex |claude )?error:\s*|turn failed:\s*|reconnecting\.{3}\s*\d+\/\d+:\s*)/i;

/** A structured Codex error as the text its code or message would have been. */
function unwrapStructured(body: string): string {
  if (!body.startsWith("{")) return body;
  let doc: unknown;
  try {
    doc = JSON.parse(body);
  } catch {
    return body;
  }
  if (typeof doc !== "object" || doc === null || Array.isArray(doc)) return body;
  const top = doc as Record<string, unknown>;
  const err = "error" in top ? top.error : top;
  if (typeof err === "string") return err;
  if (typeof err !== "object" || err === null || Array.isArray(err)) return body;
  const fields = err as Record<string, unknown>;
  const message = typeof fields.message === "string" ? fields.message : undefined;
  for (const key of ["codexErrorInfo", "code", "type", "status"]) {
    const value = fields[key];
    if (typeof value === "string" && STRUCTURED_QUOTA_CODES.has(value.toLowerCase())) {
      return message !== undefined ? `${value}: ${message}` : value;
    }
  }
  return message ?? body;
}

/** The text of a notice with the runner's own prefixes (and a JSON wrapper) removed. */
function noticeBody(sanitized: string): string {
  return unwrapStructured(sanitized.replace(NOTICE_PREFIX, "")).replace(NOTICE_PREFIX, "");
}

/**
 * Quota messages by the provider whose run they end. Matching is anchored at
 * the start of the notice (after the runner's own "Reconnecting… n/m:" or
 * "Error:" prefix): a model that merely talks about limits never counts.
 */
const QUOTA_NOTICES: Array<{ provider: string; pattern: RegExp }> = [
  // Claude Code: "Rate limit [five_hour] (resets …)", "Out of credits",
  // "You've hit your session limit · resets 11:50pm (UTC)", "Usage limit reached".
  {
    provider: "anthropic",
    pattern:
      /^(rate limit|out of credits|usage limit reached|you(?:'|\u2019)ve hit your (?:\w+ )?limit|you have hit your (?:\w+ )?limit)\b/i,
  },
  // Codex / ChatGPT: the error code, or the app's own sentence.
  {
    provider: "openai",
    pattern:
      /^(usage_limit_(?:reached|exceeded)|usagelimitexceeded|insufficient_quota|you(?:'|\u2019)ve (?:hit|reached) your usage limit|you have (?:hit|reached) your usage limit|you exceeded your current quota)/i,
  },
  {
    provider: "custom",
    pattern: /^(?:http\s*)?(?:402|429)\b|^(?:insufficient credits|payment required|rate limit)/i,
  },
  // Google / Antigravity (`agy`): HTTP 402 (prepayment credits depleted) and
  // 429 / RESOURCE_EXHAUSTED (capacity / quota / rate limit), and agy's own
  // "Individual quota reached. ... Resets in 74h28m41s."
  {
    provider: "google",
    pattern:
      /^(?:http\s*)?(?:402|429)\b|^resource_exhausted\b|^individual quota reached\b|^(?:prepayment credits are depleted|out of credits|quota exceeded|you have exhausted your capacity|exhausted your capacity|rate limit)\b/i,
  },
];

/** Engine auth expiry (401/token_expired): treated as an exhausted account so Argus leases another one. */
const AUTH_EXPIRED_PATTERN =
  /^(?:error:\s*)?(?:http\s*)?401\b.*token_expired|^(?:error:\s*)?token_expired\b|^(?:error:\s*)?(?:http\s*)?401\b.*(?:authentication|unauthori[sz]ed)/i;

const AUTH_EXPIRED_NOTICES: Array<{ provider: string; pattern: RegExp }> = [
  { provider: "openai", pattern: AUTH_EXPIRED_PATTERN },
  { provider: "custom", pattern: AUTH_EXPIRED_PATTERN },
];

/**
 * A credential the engine's backend refused outright (the Codex 401 "Could not parse your
 * authentication token", its `unauthorized_unknown` code, the routing discovery 401). Specific
 * phrases, so the work's own words about auth never match; the account is recorded as
 * rejected and the attempt moves on, never an implementation failure.
 */
const AUTH_REJECTED_PATTERN =
  /could not parse your authentication token|\bunauthorized_unknown\b|workspace routing discovery unauthorized \(401\)/i;
/** A Codex log line that is itself a 401 report, not text that merely quotes the words. */
const CODEX_AUTH_LINE =
  /^(?:unexpected status 401\b|workspace routing discovery unauthorized \(401\))/i;
const AUTH_REJECTED_NOTICES: Array<{ provider: string; pattern: RegExp }> = [
  { provider: "openai", pattern: AUTH_REJECTED_PATTERN },
];

const RESET_MARKER = /\(resets |\bresets? (?:at |on )?|try again (?:at|in) /i;

/** An ISO time counts only with a zone (`Z` or an offset); a bare one is the provider's local time. */
function parseZonedIso(text: string): string | undefined {
  const t = text.trim();
  if (!/(?:Z|[+-]\d{2}:?\d{2})$/i.test(t)) return undefined;
  const when = new Date(t);
  return Number.isNaN(when.getTime()) ? undefined : when.toISOString();
}

const MAX_RELATIVE_RESET_MS = 30 * 86_400_000;
const RELATIVE_UNIT_MS: Record<string, number> = {
  d: 86_400_000,
  h: 3_600_000,
  m: 60_000,
  s: 1000,
};

/**
 * "Resets in 74h28m41s" (any of d/h/m/s, each at most once): `now` plus the duration.
 * Undefined for a zero or over-30-day duration or any other wording, never a guess.
 */
function parseRelativeReset(body: string, now: Date): string | undefined {
  const m = /\bresets\s+in\s+((?:\d{1,6} ?[dhms] ?){1,4})(?!\w)/i.exec(body);
  if (!m) return undefined;
  const seen = new Set<string>();
  let ms = 0;
  for (const part of m[1]!.matchAll(/(\d{1,6}) ?([dhms])/gi)) {
    const unit = part[2]!.toLowerCase();
    if (seen.has(unit)) return undefined;
    seen.add(unit);
    ms += Number(part[1]) * RELATIVE_UNIT_MS[unit]!;
  }
  if (ms <= 0 || ms > MAX_RELATIVE_RESET_MS) return undefined;
  return new Date(now.getTime() + ms).toISOString();
}

/**
 * When a quota notice says the limit resets: "(resets <ISO with zone>)" or a UTC
 * clock time ("resets 11:50pm (UTC)", the next such time strictly after `now`).
 * Undefined when absent, zoneless or unparsable.
 */
function parseResetTime(body: string, now: Date): string | undefined {
  const relative = parseRelativeReset(body, now);
  if (relative) return relative;
  const iso = /\(resets ([^()]{1,64})\)/i.exec(body);
  if (iso) {
    const when = parseZonedIso(iso[1]!);
    if (when) return when;
  }
  const clock = /\bresets\s+(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\.?\s*\(UTC\)/i.exec(body);
  if (!clock) return undefined;
  const hour12 = Number(clock[1]);
  const minute = Number(clock[2] ?? "0");
  if (hour12 < 1 || hour12 > 12 || minute > 59) return undefined;
  const hour = (hour12 % 12) + (clock[3]!.toLowerCase() === "p" ? 12 : 0);
  const at = new Date(
    Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate(), hour, minute),
  );
  if (at.getTime() <= now.getTime()) at.setUTCDate(at.getUTCDate() + 1);
  return at.toISOString();
}

interface ResetInfo {
  until?: string;
  resetStatus: ResetStatus;
  resetText?: string;
}

/** The reset a notice states: its time only with a zone, else the provider's words (`ambiguous`) or nothing (`absent`). */
function parseReset(body: string, now: Date): ResetInfo {
  const until = parseResetTime(body, now);
  const marker = RESET_MARKER.exec(body);
  let resetText: string | undefined;
  if (marker) {
    let rest = body.slice(marker.index + marker[0].length).split("\n")[0]!;
    if (marker[0].startsWith("(")) rest = rest.split(")")[0]!;
    rest = rest.split(/\.(?:\s|$)/)[0]!;
    resetText = sanitizeNotice(rest, 80).replace(/\.+$/, "") || undefined;
  }
  if (until) return { until, resetStatus: "stated", resetText };
  return { resetStatus: resetText ? "ambiguous" : "absent", resetText };
}

/**
 * Classify the text of an agent failure notice. NanoClaw's runner puts the
 * provider's own message there when a run was blocked; anything else is a plain
 * failure. With `provider` (the engine account's), only that provider's quota
 * messages count, so a limit of another provider's account (a delegated
 * executor's, say) never exhausts the engine lease.
 */
export function classifyFailure(
  noticeText: string,
  provider?: string,
  now: Date = new Date(),
): FailureKind {
  const t = sanitizeNotice(noticeText);
  const body = noticeBody(foldNotice(noticeText));
  const authHit = AUTH_EXPIRED_NOTICES.find(
    (q) => q.pattern.test(body) && (!provider || q.provider === provider),
  );
  if (authHit) {
    return {
      kind: "exhausted",
      reason: t,
      code: "auth_expired",
      resetStatus: "absent",
      source: "notice",
    };
  }
  if (
    AUTH_REJECTED_NOTICES.some(
      (q) => q.pattern.test(body) && (!provider || q.provider === provider),
    )
  ) {
    return { kind: "auth_rejected", reason: t, source: "notice" };
  }
  const hit = QUOTA_NOTICES.find(
    (q) => q.pattern.test(body) && (!provider || q.provider === provider),
  );
  if (hit) {
    return {
      kind: "exhausted",
      reason: t,
      code: "quota_exhausted",
      source: "notice",
      ...parseReset(body, now),
    };
  }
  return { kind: "failed", reason: sanitizeNotice(noticeText, 1000) || "the agent run failed" };
}

/**
 * What a run that ended with only the generic placeholder said last: the final
 * non-empty lines of the (already redacted) agent log, sanitized and bounded, or
 * null when the log holds nothing.
 */
export function describeLogTail(logTail: string, lines = 3, limit = 300): string | null {
  const last = logTail
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean)
    .slice(-lines)
    .join(" | ");
  const text = sanitizeNotice(last, limit);
  return text || null;
}

/** Fixed, non-sensitive reason for a structured auth expiry; never the notice or log text. */
const STRUCTURED_AUTH_EXPIRED_REASON = "OpenAI/Codex authentication expired";
const STRUCTURED_CLAUDE_AUTH_REASON = "Claude authentication failed";
const STRUCTURED_CODEX_LIMIT_REASON = "Codex usage limit reached";
const STRUCTURED_AGY_LIMIT_REASON = "Antigravity (agy) individual quota reached";
/** Fixed text for an agy 401 that survived the credential refresh; not account evidence. */
export const STRUCTURED_AGY_AUTH_REASON =
  "Antigravity (agy) rejected the Google credential and the refreshed one";

/** The runner's placeholder when the provider's own message did not reach the notice. */
export function isGenericFailureNotice(noticeText: string): boolean {
  return /^the agent run failed\b/i.test(noticeText.trim());
}

/** `Rate limit reached`, plus the reset when it is a valid timestamp. Starts like Claude Code's own notice so Argus's server-side patterns match it too. */
function rateLimitReason(resetsAt: unknown): {
  reason: string;
  until?: string;
  resetStatus: ResetStatus;
} {
  const when = typeof resetsAt === "string" ? new Date(resetsAt) : null;
  if (!when || Number.isNaN(when.getTime())) {
    return { reason: "Rate limit reached", resetStatus: "absent" };
  }
  const until = when.toISOString();
  return { reason: `Rate limit reached (resets ${until})`, until, resetStatus: "stated" };
}

/**
 * The structured `content.providerFailure` of a NanoClaw failure notice
 * (docs/specs/codex-accounts.spec.md §3, account-selection.spec.md 3.6).
 * `{provider:"codex", kind:"auth_expired"}` and `{provider:"codex",
 * kind:"rate_limit", notice?, reset_text?, resets_at?}` against a held `openai`
 * account, and `{provider:"claude", kind:"rate_limit", resets_at?}` against a held
 * `anthropic` account exhaust it (`codex`/`claude` are the NanoClaw engines; Argus
 * names the accounts by their vendor). `{provider:"claude", kind:"auth_expired"}`
 * against a held `anthropic` account is `auth_rejected`, never an exhaustion: the
 * runner sends it only for a turn the SDK marked `authentication_failed`
 * (overlays/claude-rate-limit.ts), so billing, rate-limit, organization or on-hold
 * errors and any notice or log text never qualify; the channel records the
 * rejection with the fixed reason and fails the attempt as usual.
 * `{provider:"agy", kind:"auth_expired"}` against a held `google` account is a plain
 * `failed` with a fixed reason, never `auth_rejected` (overlays/agy-provider.ts; only
 * `409 credential_refresh_rejected` is permanent).
 * `{provider:"agy", kind:"rate_limit", notice?, reset_text?}` against a held `google`
 * account is agy's "Individual quota reached" notice: exhausted until the parsed reset
 * (absolute or relative; else `ambiguous` with its words).
 * Anything else (unknown value, other account provider, bad shape) is not a decision: null. The
 * reason is the sanitized notice when given, else a fixed text; a reset counts only
 * with a zone.
 */
export function classifyProviderFailure(
  value: unknown,
  accountProvider?: string,
  now: Date = new Date(),
): FailureKind | null {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return null;
  const { provider, kind, resets_at, notice, reset_text } = value as {
    provider?: unknown;
    kind?: unknown;
    resets_at?: unknown;
    notice?: unknown;
    reset_text?: unknown;
  };
  if (accountProvider === "anthropic" && provider === "claude" && kind === "auth_expired") {
    return {
      kind: "auth_rejected",
      reason: STRUCTURED_CLAUDE_AUTH_REASON,
      source: "structured",
    };
  }
  // A 401 alone is never proof the account is bad (the vault copy may only be stale): a
  // plain failure with a fixed reason, never `auth_rejected`. The channel force-refreshes
  // and retries once before it treats it as a failure at all (argus.ts).
  if (accountProvider === "google" && provider === "agy" && kind === "auth_expired") {
    return { kind: "failed", reason: STRUCTURED_AGY_AUTH_REASON };
  }
  if (accountProvider === "openai" && provider === "codex" && kind === "auth_expired") {
    return {
      kind: "exhausted",
      reason: STRUCTURED_AUTH_EXPIRED_REASON,
      until: undefined,
      code: "auth_expired",
      resetStatus: "absent",
      source: "structured",
    };
  }
  if (accountProvider === "openai" && provider === "codex" && kind === "rate_limit") {
    const text = typeof notice === "string" ? sanitizeNotice(notice) : "";
    let reset: ResetInfo = { resetStatus: "absent" };
    const at = typeof resets_at === "string" ? parseZonedIso(resets_at) : undefined;
    if (at) reset = { until: at, resetStatus: "stated" };
    else if (text) reset = parseReset(noticeBody(text), now);
    if (!reset.resetText && typeof reset_text === "string") {
      const words = sanitizeNotice(reset_text, 80);
      if (words) {
        reset = { ...reset, resetText: words };
        if (reset.resetStatus === "absent") reset.resetStatus = "ambiguous";
      }
    }
    return {
      kind: "exhausted",
      reason: text || STRUCTURED_CODEX_LIMIT_REASON,
      code: "quota_exhausted",
      source: "structured",
      ...reset,
    };
  }
  if (accountProvider === "google" && provider === "agy" && kind === "rate_limit") {
    const text = typeof notice === "string" ? sanitizeNotice(notice, 200) : "";
    let reset: ResetInfo = text ? parseReset(noticeBody(text), now) : { resetStatus: "absent" };
    if (!reset.resetText && typeof reset_text === "string") {
      const words = sanitizeNotice(reset_text, 80);
      if (words) reset = { ...reset, resetText: words, resetStatus: "ambiguous" };
    }
    return {
      kind: "exhausted",
      reason: text || STRUCTURED_AGY_LIMIT_REASON,
      code: "quota_exhausted",
      source: "structured",
      ...reset,
    };
  }
  if (accountProvider === "anthropic" && provider === "claude" && kind === "rate_limit") {
    return {
      kind: "exhausted",
      code: "quota_exhausted",
      source: "structured",
      ...rateLimitReason(resets_at),
    };
  }
  return null;
}

/** Timestamp and `[level]` tags a log line may open with, before the error text. */
const LOG_LINE_LEAD = /^(?:\[[^\]]*\]\s*|\d{4}-\d\d-\d\d[T ]\S+\s+)+/;

const AGY_QUOTA_LINE = /^individual quota reached(?:[.!]|$)/i;

/**
 * The provider's own limit line in the agent log tail, for runs whose notice is
 * only the generic placeholder. Claude Code: `Rate limit [window] (resets <ISO>)` or
 * `You've hit your session|usage|weekly limit · resets 2am (UTC)` (the next such UTC
 * time after `now`). Codex: an error line (or structured error) carrying the usage-limit sentence or code. Google: agy's "Individual quota reached" line. The last
 * occurrence wins; only the held account's own provider is affected. The reason is
 * rebuilt from the parsed reset (Claude) or sanitized (Codex), never the raw log.
 */
export function classifyLogTail(
  logTail: string,
  accountProvider?: string,
  now: Date = new Date(),
): FailureKind | null {
  if (accountProvider === "openai") {
    // Only a line that is itself a Codex error ("Error: …", "Turn failed: …", a
    // structured error envelope): the same words in a prompt or tool output never count.
    for (const line of logTail.split("\n").reverse()) {
      const text = line.trim().replace(LOG_LINE_LEAD, "");
      const envelope = text.startsWith("{") && /^\{\s*"error"\s*:|"codexErrorInfo"/.test(text);
      if (!envelope && !NOTICE_PREFIX.test(text) && !CODEX_AUTH_LINE.test(text)) continue;
      const found = classifyFailure(text, "openai", now);
      if (found.kind === "exhausted" || found.kind === "auth_rejected")
        return { ...found, source: "log" };
    }
    return null;
  }
  if (accountProvider === "google") {
    // agy's own notice as a log line of its own (possibly in the runner's undelivered wrapper).
    for (const line of logTail.split("\n").reverse()) {
      const text = line
        .trim()
        .replace(LOG_LINE_LEAD, "")
        .replace(/^<undelivered_(?:text|message)\b[^>]*>\s*/i, "");
      if (!AGY_QUOTA_LINE.test(text)) continue;
      const found = classifyFailure(text, "google", now);
      if (found.kind === "exhausted") return { ...found, source: "log" };
    }
    return null;
  }
  if (accountProvider !== "anthropic") return null;
  const hits = [
    ...logTail.matchAll(
      /Rate limit \[[^\]\n]*\](?: \(resets ([^)\n]+)\))?|You(?:'|\u2019)ve hit your (?:session|usage|weekly) limit · (resets [^\n"]+)/gi,
    ),
  ];
  const last = hits.at(-1);
  if (!last) return null;
  return {
    kind: "exhausted",
    code: "quota_exhausted",
    source: "log",
    ...rateLimitReason(last[2] ? parseResetTime(last[2], now) : last[1]),
  };
}

/**
 * A failed run whose notice is only the generic placeholder, refined by its session
 * tail: the provider's limit line in the last 2 KiB (the window the quota patterns had
 * before 3.12.1), else the reason extended with the provider's API error or, without
 * one, what the log last said. `lastApiError` is asked only when no limit matched.
 */
export async function classifyGenericFailureTail(
  failure: FailureKind,
  tailText: string,
  accountProvider?: string,
  lastApiError?: () => Promise<ApiErrorFact | null>,
  now: Date = new Date(),
): Promise<FailureKind> {
  const quota = classifyLogTail(
    boundTail(tailText, STDERR_TAIL_INLINE_BYTES).text,
    accountProvider,
    now,
  );
  if (quota) return quota;
  const api = await lastApiError?.().catch(() => null);
  const cause = api ? describeApiError(api) : describeLogTail(tailText);
  if (!cause) return failure;
  return {
    ...failure,
    reason: `${failure.reason} (${api ? "api" : "log"}: ${cause})`.slice(0, 1000),
  };
}

/** The OneCLI secret that carries the orchestrator's Argus agent token to `/mcp`. */
export function argusMcpSecretName(identifier: string): string {
  return `argus-${identifier}-mcp`;
}

/**
 * The Argus MCP endpoint the sessions call, or null when NanoClaw would refuse it
 * (plain HTTP to anything but loopback or `host.docker.internal`).
 */
export function argusMcpUrl(argusUrl: string): URL | null {
  let url: URL;
  try {
    url = new URL(argusUrl);
  } catch {
    return null;
  }
  const loopback = ["localhost", "127.0.0.1", "[::1]", "host.docker.internal"].includes(
    url.hostname,
  );
  if (url.protocol !== "https:" && !(url.protocol === "http:" && loopback)) return null;
  url.pathname = `${url.pathname.replace(/\/+$/, "")}/mcp`;
  url.search = "";
  url.hash = "";
  return url;
}

/**
 * Store the orchestrator's agent token as a OneCLI generic secret for exactly the
 * Argus `/mcp` endpoint and assign it to the agent group, so the gateway adds the
 * bearer and the token never enters a session (internal orchestrator spec 3.1).
 * Before any lease the group holds only this secret; leases keep it assigned.
 */
export async function applyArgusMcpSecret(
  onecli: OneCliClient,
  target: ApplyTarget,
  token: string,
  mcpUrl: URL,
): Promise<void> {
  if (!token || /[\r\n]/.test(token)) throw new Error("no usable Argus agent token");
  try {
    const agents: Array<{ id: string; identifier: string }> = await onecli.call("GET", "/agents");
    let agent = agents.find((a) => a.identifier === target.identifier);
    agent ??= await onecli.call("POST", "/agents", {
      name: target.name,
      identifier: target.identifier,
    });
    const secrets: Array<{ id: string; name: string }> = await onecli.call("GET", "/secrets");
    const body = {
      type: "generic",
      name: argusMcpSecretName(target.identifier),
      value: token,
      hostPattern: mcpUrl.host,
      pathPattern: mcpUrl.pathname,
      injectionConfig: { headerName: "Authorization", valueFormat: "Bearer {value}" },
    };
    let secret = secrets.find((s) => s.name === body.name);
    if (secret) await onecli.call("PATCH", `/secrets/${secret.id}`, body);
    else secret = await onecli.call("POST", "/secrets", body);
    const assigned: string[] = (await onecli.call("GET", `/agents/${agent!.id}/secrets`)) ?? [];
    if (!assigned.includes(secret!.id)) {
      await onecli.call("PUT", `/agents/${agent!.id}/secrets`, {
        secretIds: [...assigned, secret!.id],
      });
    }
    await onecli.call("PATCH", `/agents/${agent!.id}/secret-mode`, { mode: "selective" });
  } catch {
    // OneCLI error bodies can echo the request: never let the token reach a log.
    throw new Error("could not apply the Argus MCP credential to OneCLI");
  }
}
