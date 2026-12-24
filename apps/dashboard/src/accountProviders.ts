import type { EngineCatalog } from "./api";

/** UI-only: never sent to the API. */
export const PROVIDER_PICK_CUSTOM = "__custom__";

type AccountProviderOption = {
  id: string;
  label: string;
  authMethods: string[];
};

/**
 * Forge tokens are project integrations, not accounts (forge integrations spec 3.1);
 * an account of one of these was moved and is kept disabled until deleted.
 */
export const FORGE_PROVIDERS: ReadonlySet<string> = new Set(["gitea", "github"]);
/** Executor-only subscription account: a token the operator already owns. */
export const COPILOT_PROVIDER = "copilot";
/** Harness and executor Google Antigravity account: Gemini API key or imported OAuth login. */
export const GOOGLE_PROVIDER = "google";
/** Harness and executor Muse account: Meta API key or imported muse login. */
export const MUSE_PROVIDER = "muse";

const PROVIDER_ID = /^[a-z0-9_-]{1,50}$/;

/** HTML `pattern` for custom provider id (hyphen escaped for Unicode Sets / Chrome). */
export const CUSTOM_PROVIDER_PATTERN = "[a-z0-9_\\-]{1,50}";

export function providerOptionsFromCatalog(catalog: EngineCatalog): AccountProviderOption[] {
  const seen = new Set<string>();
  const out: AccountProviderOption[] = [];
  for (const e of catalog.engines) {
    const id = e.axes.account_provider;
    if (!id || seen.has(id)) continue;
    seen.add(id);
    const auth = e.auth_methods.length > 0 ? e.auth_methods.join(", ") : "see engine notes";
    out.push({
      id,
      label: `${id} (${e.axes.model_provider}) — ${auth}`,
      authMethods: e.auth_methods,
    });
  }
  if (!seen.has(COPILOT_PROVIDER)) {
    out.push({
      id: COPILOT_PROVIDER,
      label: "copilot (delegated CLI) — operator-owned token",
      authMethods: ["token"],
    });
  }
  return out.sort((a, b) => a.id.localeCompare(b.id));
}

export function validateProviderId(id: string): string | null {
  if (!id || id === PROVIDER_PICK_CUSTOM) return "choose a provider id";
  if (!PROVIDER_ID.test(id)) {
    return "Provider must match [a-z0-9_-]+ and be 1–50 characters.";
  }
  return null;
}

/** Argus JSON account ≠ native CLI login (Codex device-auth, etc.). */
export function nativeAuthNotice(providerId: string): string | undefined {
  if (providerId === "openai") {
    return (
      "A Codex account is an auth.json (ChatGPT login or API key). Use “Add Codex account” " +
      "to import one or generate it with a dedicated login; workers get it through the vault."
    );
  }
  if (providerId === "anthropic") {
    return (
      "This JSON account is for Argus task leasing. Use “Add Claude account” to import a " +
      "credential or sign in with a dedicated login, and “Renew credential” on an existing " +
      "account. A Claude Code login inside a worker is separate."
    );
  }
  if (providerId === COPILOT_PROVIDER) return copilotTokenNotice();
  if (providerId === GOOGLE_PROVIDER) return googleCredentialNotice();
  if (providerId === MUSE_PROVIDER) return museCredentialNotice();
  return undefined;
}

const COPILOT_PREFIXES = ["github_pat_", "gho_", "ghu_"];

/** Accepted Muse credential shapes, as the import form states them. */
export function museCredentialNotice(): string {
  return (
    'A Muse account accepts a Meta API key ({"api_key": "…"}) or an imported muse login ' +
    '(an OAuth token as {"oauth_token": "…"} or a pasted muse auth file with ' +
    "providers.meta.access_token). The account kind (api_key or subscription) is derived " +
    "from the credential. It runs as a harness and as an executor (muse), and is write-only."
  );
}

/** Accepted Google/Antigravity credential shapes, as the import form states them. */
export function googleCredentialNotice(): string {
  return (
    'A Google (Antigravity) account accepts either a Gemini API key ({"api_key": "…"}) ' +
    "or an imported agy OAuth login file (antigravity-oauth-token or antigravity-oauth-token-unified JSON with access_token). " +
    "The account kind (api_key or subscription) is derived from the credential. " +
    "It runs as a harness and as an executor (agy), and is write-only."
  );
}

/** Why a Copilot account is flagged (native-worker spec 3.6); the API sends the same text. */
export const COPILOT_ENDS_WITH_NANOCLAW =
  "Ends with NanoClaw (Phase 6): Copilot has no native engine, so this account stops working " +
  "when NanoClaw is removed. It stays stored but is never leased.";

/** Accepted and rejected Copilot token types, as the import form states them. */
export function copilotTokenNotice(): string {
  return (
    'A Copilot account is a token you already own, stored as {"token": …} with kind ' +
    "subscription. Accepted: a fine-grained personal access token (github_pat_, with the " +
    "Copilot Requests permission), an OAuth token from copilot login (gho_), or a GitHub App " +
    "user-to-server token (ghu_). A classic personal access token (ghp_) is rejected: the " +
    "Copilot CLI ignores it. It is used only as an executor, never as an engine, and is " +
    "write-only: it is never shown again."
  );
}

/**
 * UX hint only; the API is authoritative. Names the rule, never the value.
 * Returns an error message, or null when the prefix looks acceptable.
 */
export function validateCopilotToken(token: string): string | null {
  const value = token.trim();
  if (!value) return "Enter a token.";
  if (value.startsWith("ghp_")) {
    return "Classic personal access tokens (ghp_) are not accepted. Use a fine-grained token (github_pat_), an OAuth token (gho_) or a GitHub App user-to-server token (ghu_).";
  }
  if (!COPILOT_PREFIXES.some((p) => value.startsWith(p))) {
    return "The token must start with github_pat_, gho_ or ghu_.";
  }
  return null;
}

/** Drops a submitted secret from a message before it is shown. */
export function withoutSecret(message: string, secret: string): string {
  const value = secret.trim();
  return value ? message.split(value).join("[redacted]") : message;
}

export function localBrokerNotice(): string {
  return (
    "The local model is reached through Argus (run_local / broker), not an API " +
    "provider account. Do not create a fake local account here."
  );
}
