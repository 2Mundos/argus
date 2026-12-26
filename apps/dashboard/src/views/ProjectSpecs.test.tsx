// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ProjectSpecs } from "./ProjectSpecs";

const h = vi.hoisted(() => ({
  calls: [] as string[],
  created: null as Record<string, unknown> | null,
  reviewFails: false,
  mode: "repo" as string,
  incomplete: false,
}));

vi.hoisted(() => {
  const Base = globalThis.Request;
  globalThis.Request = class extends Base {
    constructor(input: RequestInfo | URL, init?: RequestInit) {
      super(
        typeof input === "string" && input.startsWith("/") ? `http://localhost${input}` : input,
        init,
      );
    }
  } as typeof Request;

  const SPECS = {
    ok: true,
    project: "demo",
    ref: "main",
    commit_sha: "a".repeat(40),
    truncated: false,
    error: null,
    indexed_at: "2026-12-22T12:00:00Z",
    cache_hit: true,
    statuses_complete: true,
    items: [
      {
        path: "docs/specs/payments.spec.md",
        size: 42,
        goals: [{ id: "goal-9", title: "Payments v1", state: "active" }],
        status: "implemented",
        status_created: "2026-12-01",
        status_updated: "2026-12-22",
      },
      { path: "README.md", size: 10, goals: [], status: null },
    ],
  };
  const NO_REPO = {
    ok: false,
    project: "demo",
    ref: null,
    commit_sha: null,
    truncated: false,
    error: "this project has no configured repository; configure a repository to browse specs",
    items: [],
  };
  const PREVIEW = {
    ok: true,
    path: "docs/specs/payments.spec.md",
    ref: "main",
    commit_sha: "a".repeat(40),
    section: "Functional requirements",
    excerpt: "## Functional requirements\n- [ ] Charge card via Stripe\n",
    excluded_sections: ["Non-goals"],
    status: "implemented",
    status_created: "2026-12-01",
    status_updated: "2026-12-22",
    proposed_criteria: [
      {
        outcome: "Charge card via Stripe",
        evidence_requirement: "pytest artifact",
        source_ref: "Functional requirements",
        human_only: false,
      },
      {
        outcome: "Record ledger row",
        evidence_requirement: "Database check",
        source_ref: "Functional requirements",
        human_only: false,
      },
    ],
    excluded_items: [
      {
        text: "Crypto payouts",
        source_ref: "Non-goals (L9)",
        kind: "non_goal",
        reason: "Listed as a non-goal or out of scope",
      },
    ],
    omitted_items: 0,
    error: null,
    can_request_inspection_task: false,
  };

  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    const method = init?.method ?? (input instanceof Request ? input.method : "GET");
    h.calls.push(`${method} ${url}`);
    let body: unknown = SPECS;
    if (url.includes("/goals/preview-spec")) body = PREVIEW;
    else if (url.includes("/criteria-review")) {
      if (h.reviewFails)
        return new Response(
          JSON.stringify({ detail: { code: "x", message: "no subscription account" } }),
          { status: 409, headers: { "Content-Type": "application/json" } },
        );
      body = { id: "goal-new", version: 2 };
    } else if (method === "POST" && url.includes("/api/projects/demo/goals")) {
      h.created = await (input as Request).json();
      body = { id: "goal-new", version: 1 };
    } else if (url.includes("/specs")) {
      body =
        h.mode === "repo"
          ? h.incomplete
            ? { ...SPECS, statuses_complete: false, cache_hit: false }
            : SPECS
          : NO_REPO;
    }
    return new Response(JSON.stringify(body), {
      headers: { "Content-Type": "application/json" },
    });
  }) as typeof fetch;
});

vi.mock("../live", async () => {
  const { useEffect, useState } = await import("react");
  return {
    useLiveData: <T,>(load: (signal: AbortSignal) => Promise<T>, deps: unknown[] = []) => {
      const [data, setData] = useState<T>();
      useEffect(() => {
        load(new AbortController().signal).then(setData);
      }, deps);
      return { data, error: undefined, reload: () => {} };
    },
  };
});

beforeEach(() => {
  h.calls.length = 0;
  h.mode = "repo";
  h.incomplete = false;
  h.created = null;
  h.reviewFails = false;
  window.location.hash = "#projects/demo/specs";
});

afterEach(cleanup);

describe("ProjectSpecs", () => {
  it("previews a spec, restores an excluded item and starts the criteria review", async () => {
    render(<ProjectSpecs project="demo" />);
    await waitFor(() => expect(screen.getByText("docs/specs/payments.spec.md")).toBeTruthy());
    expect(screen.getByText("README.md")).toBeTruthy();
    expect(screen.getAllByLabelText("Status: implemented").length).toBeGreaterThan(0);
    expect(screen.getByText(/from cache/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Load ref" })).toBeTruthy();
    // The already-linked goal is shown on the preview.
    await waitFor(() => expect(screen.getByText(/Payments v1 \(active\)/)).toBeTruthy());
    await waitFor(() => expect(screen.getByText(/2 proposed criteria/)).toBeTruthy());

    fireEvent.click(screen.getByRole("button", { name: /Start goal from this spec/ }));
    const title = (await screen.findByPlaceholderText("Concise goal title")) as HTMLInputElement;
    expect(title.value).toBe("payments");
    const firstCriterion = screen.getAllByPlaceholderText(
      "Observable outcome that must be true",
    )[0] as HTMLInputElement;
    expect(firstCriterion.value).toBe("Charge card via Stripe");

    // Excluded items say why, can be restored, and take what the operator removes.
    expect(screen.getByText(/Listed as a non-goal or out of scope/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Restore Crypto payouts" }));
    fireEvent.click(screen.getByRole("button", { name: "Remove criterion 2" }));
    expect(screen.getByRole("button", { name: "Restore Record ledger row" })).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Create draft & start review" }));
    await waitFor(() => expect(window.location.hash).toBe("#projects/demo/goals/goal-new"));
    expect(h.calls.some((c) => c.startsWith("POST") && c.includes("/goals/preview-spec"))).toBe(
      true,
    );
    expect(
      h.calls.some((c) => c.startsWith("POST") && c.endsWith("/api/projects/demo/goals")),
    ).toBe(true);
    expect(h.calls.some((c) => c.includes("/api/goals/goal-new/criteria-review"))).toBe(true);
    expect(h.created).toMatchObject({
      criteria: [{ outcome: "Charge card via Stripe" }, { outcome: "Crypto payouts" }],
      source: { excluded_items: [{ text: "Record ledger row", kind: "removed" }] },
    });
  });

  it("says why the review could not start and links the draft", async () => {
    h.reviewFails = true;
    render(<ProjectSpecs project="demo" />);
    fireEvent.click(await screen.findByRole("button", { name: /Start goal from this spec/ }));
    fireEvent.click(screen.getByRole("button", { name: "Create draft & start review" }));
    await waitFor(() => expect(screen.getByText(/no subscription account/)).toBeTruthy());
    expect(screen.getByText("Open the draft goal").getAttribute("href")).toBe(
      "#projects/demo/goals/goal-new",
    );
  });

  it("explains a missing repository and links to the project overview", async () => {
    h.mode = "norepo";
    render(<ProjectSpecs project="demo" />);
    await waitFor(() => expect(screen.getByText(/no configured repository/)).toBeTruthy());
    expect(screen.getByText("Set a repository").getAttribute("href")).toBe("#projects/demo");
  });

  it("filters by status, warns when indexing is incomplete, and refreshes", async () => {
    h.incomplete = true;
    render(<ProjectSpecs project="demo" />);
    await waitFor(() =>
      expect(screen.getByText(/Some spec statuses could not be read/)).toBeTruthy(),
    );
    fireEvent.click(screen.getByRole("button", { name: /Other Markdown 1/ }));
    expect(screen.getByRole("button", { name: /README\.md/ })).toBeTruthy();
    expect(screen.queryByRole("button", { name: /docs\/specs\/payments\.spec\.md/ })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() =>
      expect(h.calls.some((c) => c.includes("/specs") && c.includes("refresh=true"))).toBe(true),
    );
  });
});
