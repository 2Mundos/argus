/**
 * The forge agentic-review policy of a claim (settings spec 3.12).
 *
 * Argus resolves `review.forge_agentic` (project over global) and sends it in the claim as
 * `forge_agentic_review_required`. The channel puts it in its own environment for the attempt
 * (`ARGUS_FORGE_REVIEW=required|off`), which the session spawn forwards to `argus-task`, and
 * words the task prompt from it. Nothing here reads task text. Only an explicit `false` means
 * "off": a claim without the field (an older API) is `required`, so an unknown policy never
 * drops a gate. It is distinct from `review.independent`, Argus's own `code_review` child.
 */
export type ForgeReviewPolicy = "required" | "off";

const ENV = "ARGUS_FORGE_REVIEW";

export function forgeReviewPolicy(task: {
  forge_agentic_review_required?: unknown;
}): ForgeReviewPolicy {
  return task.forge_agentic_review_required === false ? "off" : "required";
}

/** Sets the policy for the attempt; `undefined` (between tasks) removes it, so a standalone helper sees none. */
export function scopeForgeReview(env: NodeJS.ProcessEnv, task: object | undefined): void {
  if (task) env[ENV] = forgeReviewPolicy(task);
  else delete env[ENV];
}

/** Trusted prompt lines for a repository task that may open or ready a PR. */
export function forgeReviewLines(task: { forge_agentic_review_required?: unknown }): string[] {
  const standing =
    "Whatever the policy, a reviewer's standing changes-requested review, or P1–P3 findings in an agentic review that exists for the current head, still block ready and merge; --skip-review does not remove them and is not a workaround.";
  const internal =
    "Any review by a different model that Argus requires runs inside Argus after COMPLETE; never ask for a forge comment for it.";
  if (forgeReviewPolicy(task) === "off")
    return [
      "Forge agentic review: not required by this project's policy. Do not wait for one, request one, or treat its absence as a blocker; argus-task pr-ready does not require one. Required CI on the exact head, mergeability and branch protection still apply.",
      standing,
      internal,
    ];
  return [
    "Forge agentic review: required by this project's policy (or the policy was not delivered, which counts as required). Wait for an agentic review of the exact head with argus-task wait review, resolve its P1–P3 findings, and do not call the PR ready or merge it until review-findings shows a finding count for that head. --skip-review does not apply.",
    standing,
    internal,
  ];
}

/**
 * `review.before_pr` (settings 3.14), sent in the claim as `review_before_pr` only when
 * independent review is also required. The channel puts it in `ARGUS_REVIEW_BEFORE_PR=on|off`
 * for the attempt; `argus-task deliver` then pushes the branch and leaves the PR to Argus.
 * Only an explicit `true` holds the PR.
 */
const BEFORE_PR_ENV = "ARGUS_REVIEW_BEFORE_PR";

export function reviewBeforePr(task: { review_before_pr?: unknown }): boolean {
  return task.review_before_pr === true;
}

/** Sets the flag for the attempt; `undefined` (between tasks) removes it. */
export function scopeReviewBeforePr(env: NodeJS.ProcessEnv, task: object | undefined): void {
  if (task) env[BEFORE_PR_ENV] = reviewBeforePr(task) ? "on" : "off";
  else delete env[BEFORE_PR_ENV];
}

/** Trusted prompt line for a task whose PR waits for independent review. */
export function reviewBeforePrLines(task: { review_before_pr?: unknown }): string[] {
  if (!reviewBeforePr(task)) return [];
  return [
    "This project holds the pull request until independent review approves: argus-task deliver pushes your branch and opens no PR (it reports awaiting_review: true). Do not open one yourself. Reply COMPLETE with the head_sha deliver printed; Argus opens the PR once the review approves that exact head.",
  ];
}

/**
 * `delivery.pr_body_refs_only` (settings 3.17), sent in the claim as `pr_body_refs_only`
 * only when true. The channel puts it in `ARGUS_PR_BODY_REFS_ONLY=on|off` for the attempt;
 * `argus-task deliver` then refuses a PR body with a closing keyword.
 */
const REFS_ONLY_ENV = "ARGUS_PR_BODY_REFS_ONLY";

export function prBodyRefsOnly(task: { pr_body_refs_only?: unknown }): boolean {
  return task.pr_body_refs_only === true;
}

/** Sets the flag for the attempt; `undefined` (between tasks) removes it. */
export function scopePrBodyRefsOnly(env: NodeJS.ProcessEnv, task: object | undefined): void {
  if (task) env[REFS_ONLY_ENV] = prBodyRefsOnly(task) ? "on" : "off";
  else delete env[REFS_ONLY_ENV];
}

/** Trusted prompt line for a project that requires Refs-only PR bodies. */
export function prBodyRefsOnlyLines(task: { pr_body_refs_only?: unknown }): string[] {
  if (!prBodyRefsOnly(task)) return [];
  return [
    "This project requires Refs-only PR bodies: write 'Refs #N' and never a closing keyword (close/fix/resolve) before an issue or PR reference; argus-task deliver refuses such bodies.",
  ];
}

const CLOSING_REF =
  /\b(close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b(?::[ \t]*|[ \t]+)((?:[\w.-]+\/[\w.-]+)?#\d+|https?:\/\/[^\s/]+\/[\w.-]+\/[\w.-]+\/(?:issues|pulls?)\/\d+)/i;

/** Keep in step with `closingReference` in packages/worker-tools/argus-task.mjs (shared fixture). */
export function closingReference(body: string): { keyword: string; ref: string } | null {
  const m = CLOSING_REF.exec(body);
  return m ? { keyword: m[1] as string, ref: m[2] as string } : null;
}
