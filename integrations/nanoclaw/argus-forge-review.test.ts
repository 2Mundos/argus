import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import {
  closingReference,
  forgeReviewLines,
  forgeReviewPolicy,
  prBodyRefsOnlyLines,
  reviewBeforePrLines,
  scopeForgeReview,
  scopePrBodyRefsOnly,
  scopeReviewBeforePr,
} from "./argus-forge-review.js";

const CASES = JSON.parse(
  readFileSync(new URL("./fixtures/merge-decision/cases.json", import.meta.url), "utf8"),
);

describe("forge review policy", () => {
  it("matches the decision cases the API shows on the task read", () => {
    for (const c of CASES.review) {
      expect(
        forgeReviewPolicy({ forge_agentic_review_required: c.forge_agentic_review_required }),
      ).toBe(c.policy);
    }
  });

  it("is off only for an explicit false; an absent or odd value is required", () => {
    expect(forgeReviewPolicy({ forge_agentic_review_required: false })).toBe("off");
    for (const value of [true, undefined, null, "false", 0]) {
      expect(forgeReviewPolicy({ forge_agentic_review_required: value })).toBe("required");
    }
    expect(forgeReviewPolicy({})).toBe("required");
  });

  it("sets the env for the attempt and removes it after", () => {
    const env: NodeJS.ProcessEnv = { ARGUS_FORGE_REVIEW: "off" };
    scopeForgeReview(env, { forge_agentic_review_required: true });
    expect(env.ARGUS_FORGE_REVIEW).toBe("required");
    scopeForgeReview(env, { forge_agentic_review_required: false });
    expect(env.ARGUS_FORGE_REVIEW).toBe("off");
    scopeForgeReview(env, {});
    expect(env.ARGUS_FORGE_REVIEW).toBe("required");
    scopeForgeReview(env, undefined);
    expect("ARGUS_FORGE_REVIEW" in env).toBe(false);
  });

  it("tells the model when review applies instead of to wait blindly", () => {
    const off = forgeReviewLines({ forge_agentic_review_required: false }).join("\n");
    expect(off).toContain("not required");
    expect(off).toContain("Do not wait for one");
    expect(off).toContain("changes-requested");
    expect(off).toContain("--skip-review does not remove them");
    expect(off).toContain("never ask for a forge comment");
    const required = forgeReviewLines({ forge_agentic_review_required: true }).join("\n");
    expect(required).toContain("required by this project's policy");
    expect(required).toContain("argus-task wait review");
    expect(required).toContain("--skip-review does not apply");
    expect(forgeReviewLines({}).join("\n")).toBe(required);
  });

  it("holds the PR only for an explicit review_before_pr and clears it between tasks", () => {
    const env: NodeJS.ProcessEnv = {};
    scopeReviewBeforePr(env, { review_before_pr: true });
    expect(env.ARGUS_REVIEW_BEFORE_PR).toBe("on");
    for (const value of [false, undefined, "true", 1]) {
      scopeReviewBeforePr(env, { review_before_pr: value });
      expect(env.ARGUS_REVIEW_BEFORE_PR).toBe("off");
    }
    scopeReviewBeforePr(env, undefined);
    expect("ARGUS_REVIEW_BEFORE_PR" in env).toBe(false);
    expect(reviewBeforePrLines({ review_before_pr: true }).join("\n")).toContain("opens no PR");
    expect(reviewBeforePrLines({})).toEqual([]);
  });

  it("forbids closing keywords only for an explicit pr_body_refs_only and clears it between tasks", () => {
    const env: NodeJS.ProcessEnv = {};
    scopePrBodyRefsOnly(env, { pr_body_refs_only: true });
    expect(env.ARGUS_PR_BODY_REFS_ONLY).toBe("on");
    for (const value of [false, undefined, "true", 1]) {
      scopePrBodyRefsOnly(env, { pr_body_refs_only: value });
      expect(env.ARGUS_PR_BODY_REFS_ONLY).toBe("off");
    }
    scopePrBodyRefsOnly(env, undefined);
    expect("ARGUS_PR_BODY_REFS_ONLY" in env).toBe(false);
    expect(prBodyRefsOnlyLines({ pr_body_refs_only: true }).join("\n")).toContain("Refs-only");
    expect(prBodyRefsOnlyLines({})).toEqual([]);
  });

  it("matches closing keywords like argus-task (shared fixture is tested there)", () => {
    for (const kw of [
      "close",
      "closes",
      "closed",
      "fix",
      "fixes",
      "fixed",
      "resolve",
      "resolves",
      "resolved",
    ])
      expect(closingReference(`${kw.toUpperCase()}: #12`)).toEqual({
        keyword: kw.toUpperCase(),
        ref: "#12",
      });
    expect(closingReference("- Fixes o/r#5")?.ref).toBe("o/r#5");
    expect(closingReference("> closes https://github.com/o/r/pull/9")?.ref).toBe(
      "https://github.com/o/r/pull/9",
    );
    for (const body of ["Refs #12", "prefix #3", "bare #12", "close the loop", ""])
      expect(closingReference(body)).toBeNull();
  });
});
