// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { createRoot } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ProjectGoals } from "./ProjectGoals";
import { projectRoute } from "./Projects";

const mock = vi.hoisted(() => {
  const mock = {
    detail: {} as Record<string, unknown>,
    sent: [] as { url: string; body: unknown }[],
  };
  const Base = globalThis.Request;
  globalThis.Request = class extends Base {
    constructor(input: RequestInfo | URL, init?: RequestInit) {
      super(
        typeof input === "string" && input.startsWith("/") ? `http://localhost${input}` : input,
        init,
      );
    }
  } as typeof Request;

  const GOALS_LIST = {
    items: [
      {
        id: "goal-1",
        project: "demo",
        title: "Ship billing v2",
        state: "active",
        mode: "automatic",
        idle_reason: "blocked",
        version: 2,
        revision: 1,
        criteria_confirmed: true,
        verified_count: 1,
        needs_review_count: 0,
        open_count: 1,
        total_criteria: 2,
        cycles_used: 1,
        cycle_budget: 6,
        pause_reason: null,
        next_action: "Answer Inbox decision",
        latest_change: "Escalated criterion 2",
        origin_conversation_id: null,
        created_at: "2026-12-22T10:00:00Z",
        updated_at: "2026-12-22T11:00:00Z",
      },
    ],
  };

  const GOAL_DETAIL = {
    ...GOALS_LIST.items[0],
    source: {
      kind: "spec",
      path: "docs/specs/billing.spec.md",
      ref: "main",
      commit_sha: "abcdef1234567890abcdef1234567890abcdef12",
      section: "Requirements",
      excerpt: "## Requirements\n- Charge card",
      excluded_sections: ["Non-goals"],
      objective: null,
    },
    criteria: [
      {
        id: "c-1",
        goal_id: "goal-1",
        revision: 1,
        position: 0,
        outcome: "Charge card returns 200",
        evidence_requirement: "pytest artifact",
        source_ref: "Requirements",
        human_only: false,
        status: "verified",
        linked_task_ids: [],
      },
      {
        id: "c-2",
        goal_id: "goal-1",
        revision: 1,
        position: 1,
        outcome: "Invoice PDF matches brand",
        evidence_requirement: "Human check",
        source_ref: "Requirements",
        human_only: true,
        status: "open",
        linked_task_ids: [],
      },
    ],
    tasks: [],
    evidence: [],
    verdicts: [],
    revisions: [],
    open_decisions: [
      {
        id: "dec-1",
        question: "Approve invoice font?",
        state: "open",
        created_at: "2026-12-22T11:00:00Z",
      },
    ],
    blocking: {
      reason: "Waiting on human decision",
      decision_ids: ["dec-1"],
      blocking_task_ids: [],
    },
    final_report: null,
    created_by: "admin:1",
    activated_at: "2026-12-22T10:05:00Z",
    completed_at: null,
    cancelled_at: null,
  };

  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    if (input instanceof Request && input.method !== "GET")
      mock.sent.push({ url: new URL(url).pathname, body: await input.json() });
    const body = url.includes("/api/goals/goal-1")
      ? { ...GOAL_DETAIL, ...mock.detail }
      : GOALS_LIST;
    return new Response(JSON.stringify(body), {
      headers: { "Content-Type": "application/json" },
    });
  }) as typeof fetch;
  return mock;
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

afterEach(() => {
  cleanup();
  mock.detail = {};
  mock.sent = [];
});

describe("projectRoute goals routing", () => {
  it("parses goals list, goal detail, new goal, and graph goal_id filter", () => {
    expect(projectRoute("#projects/demo/goals")).toEqual({
      slug: "demo",
      section: "goals",
      goalId: null,
      newGoal: false,
      goalFilter: null,
      specPath: null,
    });
    expect(projectRoute("#projects/demo/goals/goal-1")).toEqual({
      slug: "demo",
      section: "goals",
      goalId: "goal-1",
      newGoal: false,
      goalFilter: null,
      specPath: null,
    });
    expect(projectRoute("#projects/demo/goals?new=1")).toEqual({
      slug: "demo",
      section: "goals",
      goalId: null,
      newGoal: true,
      goalFilter: null,
      specPath: null,
    });
    expect(projectRoute("#projects/demo/graph?goal_id=goal-1")).toEqual({
      slug: "demo",
      section: "graph",
      goalId: null,
      newGoal: false,
      goalFilter: "goal-1",
      specPath: null,
    });
    expect(projectRoute("#projects/demo/specs")).toEqual({
      slug: "demo",
      section: "specs",
      goalId: null,
      newGoal: false,
      goalFilter: null,
      specPath: null,
    });
    expect(projectRoute("#projects/demo/specs?path=docs%2Fspecs%2Fbilling.spec.md")).toEqual({
      slug: "demo",
      section: "specs",
      goalId: null,
      newGoal: false,
      goalFilter: null,
      specPath: "docs/specs/billing.spec.md",
    });
  });
});

describe("ProjectGoals", () => {
  it("renders goals list and goal detail with keyboard-accessible coverage strip", async () => {
    const { unmount } = render(<ProjectGoals project="demo" />);
    await waitFor(() => expect(screen.getByText("Ship billing v2")).toBeTruthy());
    expect(screen.getByText(/1 of 2 verified/)).toBeTruthy();
    expect(screen.getByText("Answer Inbox decision")).toBeTruthy();
    unmount();

    render(<ProjectGoals project="demo" goalId="goal-1" />);
    await waitFor(() => expect(screen.getByText("Ship billing v2")).toBeTruthy());
    expect(screen.getByText("Answer in Inbox").getAttribute("href")).toBe("#inbox");
    expect(screen.getByText("docs/specs/billing.spec.md").closest("a")?.getAttribute("href")).toBe(
      "#projects/demo/specs?path=docs%2Fspecs%2Fbilling.spec.md",
    );
    expect(screen.getByText("Work graph").getAttribute("href")).toBe(
      "#projects/demo/graph?goal_id=goal-1",
    );

    // The first criterion still to prove opens, not the verified one.
    const seg1 = screen.getByRole("button", { name: /Charge card returns 200: Verified/ });
    const seg2 = screen.getByRole("button", {
      name: /Invoice PDF matches brand: Open \(human only\)/,
    });
    expect(seg2.getAttribute("aria-pressed")).toBe("true");
    fireEvent.keyDown(seg2, { key: "ArrowRight" });
    await waitFor(() => expect(seg1.getAttribute("aria-pressed")).toBe("true"));
  });

  it("keeps a criterion chosen before the first effects ran", async () => {
    // Without act, React paints first and runs effects later, as in a browser.
    const env = globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean };
    const before = env.IS_REACT_ACT_ENVIRONMENT;
    env.IS_REACT_ACT_ENVIRONMENT = false;
    const host = document.body.appendChild(document.createElement("div"));
    const root = createRoot(host);
    try {
      const painted = new Promise<HTMLButtonElement>((resolve) => {
        new MutationObserver((_, observer) => {
          const segment = host.querySelector<HTMLButtonElement>(".goal-seg");
          if (!segment) return;
          observer.disconnect();
          segment.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true }));
          resolve(segment);
        }).observe(host, { childList: true, subtree: true });
      });
      root.render(<ProjectGoals project="demo" goalId="goal-1" />);
      const first = await painted;
      const second = host.querySelectorAll(".goal-seg")[1];
      await waitFor(() => expect(second?.getAttribute("aria-pressed")).toBe("true"));
      expect(first.getAttribute("aria-pressed")).toBe("false");
    } finally {
      root.unmount();
      host.remove();
      env.IS_REACT_ACT_ENVIRONMENT = before;
    }
  });

  it("verifies with the newest evidence whose task has succeeded", async () => {
    const evidence = (id: string, task_id: string | null) => ({
      id,
      goal_id: "goal-1",
      revision: 1,
      kind: task_id ? "task_delivery" : "external_check",
      criterion_ids: ["c-2"],
      task_id,
      summary: id,
      submitted_by: "admin:1",
      created_at: "2026-12-22T11:00:00Z",
    });
    const task = {
      task_id: "t-1",
      task_title: "Render invoice",
      task_state: "running",
      provenance: "launched_by_goal",
      criterion_ids: ["c-2"],
      linked_by: "admin:1",
      created_at: "2026-12-22T11:00:00Z",
    };
    // The API lists evidence newest first.
    mock.detail = {
      evidence: [evidence("in flight", "t-1"), evidence("newer", null), evidence("older", null)],
      tasks: [task],
    };
    render(<ProjectGoals project="demo" goalId="goal-1" />);
    fireEvent.click(await screen.findByRole("button", { name: "Verify" }));
    await waitFor(() => expect(mock.sent).toHaveLength(1));
    expect(mock.sent[0]).toMatchObject({
      url: "/api/goals/goal-1/criteria/c-2/verdict",
      body: { verdict: "verify", evidence_id: "newer" },
    });
  });

  it("asks for a higher cycle limit before resuming a goal that ran out", async () => {
    mock.detail = { state: "paused", idle_reason: null, cycles_used: 6, open_decisions: [] };
    render(<ProjectGoals project="demo" goalId="goal-1" />);
    fireEvent.click(await screen.findByRole("button", { name: "Resume" }));
    expect(mock.sent).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: "Raise limit and resume" }));
    await waitFor(() => expect(mock.sent).toHaveLength(1));
    expect(mock.sent[0]).toEqual({
      url: "/api/goals/goal-1/resume",
      body: { cycle_budget: 12, expected_version: 2 },
    });
  });

  it("confirms a reviewed proposal with the admin's edits", async () => {
    const met = { reference: "src/pay.py:4", summary: "Returns 200" };
    mock.detail = {
      state: "draft",
      criteria_confirmed: false,
      criteria_review_state: "proposed",
      open_decisions: [],
      blocking: null,
      criteria_review: {
        task_id: "t-review",
        state: "proposed",
        checked_commit: "abcdef1234567890abcdef1234567890abcdef12",
        summary: "One requirement is already met.",
        criteria: [
          {
            id: "c1",
            outcome: "Charge card returns 200",
            evidence_requirement: "pytest",
            source_ref: null,
            human_only: false,
            met_evidence: [met],
          },
        ],
        excluded_items: [
          { text: "Refund flow", source_ref: "L9", kind: "duplicate", reason: "In another spec" },
          { text: "No crypto", source_ref: "L12", kind: "non_goal", reason: "A non-goal" },
        ],
        requested_by: "admin:1",
        requested_at: "2026-12-26T10:00:00Z",
      },
    };
    render(<ProjectGoals project="demo" goalId="goal-1" />);
    await waitFor(() => expect(screen.getByText("src/pay.py:4")).toBeTruthy());
    expect((screen.getByRole("button", { name: "Activate" }) as HTMLButtonElement).disabled).toBe(
      true,
    );
    expect(screen.queryByRole("button", { name: "Verify" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Restore Refund flow" }));
    fireEvent.click(screen.getByRole("button", { name: "Confirm criteria" }));
    await waitFor(() => expect(mock.sent).toHaveLength(1));
    expect(mock.sent[0]).toMatchObject({
      url: "/api/goals/goal-1/confirm-criteria",
      body: {
        confirmed: true,
        expected_version: 2,
        criteria: [
          { id: "c1", met_evidence: [met] },
          { id: null, outcome: "Refund flow", met_evidence: [] },
        ],
        excluded_items: [{ text: "No crypto" }],
      },
    });
  });

  it("reopens confirmed criteria for editing", async () => {
    mock.detail = {
      state: "draft",
      criteria_confirmed: true,
      criteria_review_state: "confirmed",
      open_decisions: [],
      blocking: null,
    };
    const { unmount } = render(<ProjectGoals project="demo" goalId="goal-1" />);
    fireEvent.click(await screen.findByRole("button", { name: "Withdraw and edit" }));
    await waitFor(() => expect(mock.sent).toHaveLength(1));
    expect(mock.sent[0]).toMatchObject({ body: { confirmed: false } });
    unmount();

    mock.detail = { ...mock.detail, criteria_confirmed: false };
    render(<ProjectGoals project="demo" goalId="goal-1" />);
    fireEvent.click(await screen.findByRole("button", { name: "Remove criterion 2" }));
    fireEvent.click(screen.getByRole("button", { name: "Confirm criteria" }));
    await waitFor(() => expect(mock.sent).toHaveLength(3));
    expect(mock.sent[1]).toMatchObject({
      url: "/api/goals/goal-1",
      body: {
        criteria: [{ id: "c-1" }],
        source: { excluded_items: [{ text: "Invoice PDF matches brand", kind: "removed" }] },
      },
    });
    expect(mock.sent[2]).toMatchObject({ body: { confirmed: true, expected_version: 2 } });
  });

  it("sends New goal to the specs browser", async () => {
    render(<ProjectGoals project="demo" />);
    await waitFor(() => expect(screen.getByText("Ship billing v2")).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: "New goal" }));
    expect(window.location.hash).toBe("#projects/demo/specs");
  });
});
