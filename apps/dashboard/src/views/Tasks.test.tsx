// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Tasks } from "./Tasks";

const mock = vi.hoisted(() => ({
  items: [] as unknown[],
  loading: false,
  calls: [] as unknown[],
}));
vi.mock("../api", () => ({
  api: { GET: () => ({}), POST: () => ({}) },
  call: async () => ({}),
  ENDED_STATES: ["succeeded", "failed", "cancelled"],
  boardTasks: async (_archived: boolean, opts?: { states?: string[] }) => {
    mock.calls.push(opts?.states);
    return { items: mock.items, total: mock.items.length, loading: mock.loading };
  },
}));
vi.mock("../live", async () => {
  const React = await import("react");
  return {
    useLiveData: (load: () => Promise<unknown>) => {
      const [data, setData] = React.useState<unknown>();
      React.useEffect(() => {
        load().then(setData);
      }, []);
      return { data, error: undefined };
    },
  };
});
vi.mock("../WorkerPanel", async (original) => ({
  ...(await original<typeof import("../WorkerPanel")>()),
  useWorkerPanel: () => ({ openWorker: () => {}, selectedId: null, agents: [] }),
}));
vi.mock("./TaskDetail", () => ({ TaskDetail: () => null }));
vi.mock("./ArchiveTasks", () => ({ ArchiveTasks: () => null }));

afterEach(() => {
  cleanup();
  mock.items = [];
  mock.loading = false;
  mock.calls = [];
});

describe("Tasks model chips", () => {
  it("shows observed and configured models only on tasks with model usage", async () => {
    mock.items = [
      {
        id: "1",
        title: "Observed",
        project: "global",
        state: "ready",
        kind: "generic",
        priority: 0,
        attempt: 1,
        models: { used: [{ layer: "harness", tool: "codex", model: "gpt-6", observed: true }] },
      },
      {
        id: "2",
        title: "Configured",
        project: "global",
        state: "ready",
        kind: "generic",
        priority: 0,
        attempt: 1,
        models: { used: [{ layer: "delegate", tool: "claude", model: "sonnet", observed: false }] },
      },
      {
        id: "3",
        title: "No model",
        project: "global",
        state: "ready",
        kind: "generic",
        priority: 0,
        attempt: 1,
        models: { used: [] },
      },
    ];
    render(<Tasks />);
    expect(await screen.findByText("gpt-6")).toBeTruthy();
    expect(screen.getByTitle("codex · gpt-6")).toBeTruthy();
    expect(screen.getByText("sonnet")).toBeTruthy();
    expect(screen.getByTitle("claude · sonnet · configured")).toBeTruthy();
    expect(screen.getByLabelText("configured")).toBeTruthy();
    expect(screen.getByLabelText("OpenAI")).toBeTruthy();
    expect(screen.getByLabelText("Anthropic")).toBeTruthy();
    const card = screen.getByRole("button", { name: /No model/ });
    expect(card.querySelector('[aria-label="Models used"]')).toBeNull();
  });

  it("shows a running task's worker and milestone, without lease or SHA text", async () => {
    mock.items = [
      {
        id: "1",
        title: "Ship it",
        project: "global",
        state: "claimed",
        kind: "generic",
        deliverable: "pr_merged",
        priority: 0,
        attempt: 1,
        assignee_agent_id: "a1",
        lease_expires_at: new Date(Date.now() + 900_000).toISOString(),
        progress_kind: "commit_created",
        progress_data: {
          sha: "0123456789abcdef",
          at: new Date(Date.now() - 7_200_000).toISOString(),
        },
        progress_at: new Date().toISOString(),
      },
    ];
    render(<Tasks />);
    const card = await screen.findByRole("button", { name: /Ship it/ });
    expect(card.querySelector('[aria-label^="Open worker"]')).not.toBeNull();
    expect(screen.getByRole("img", { name: "Delivers: A pull request merged" })).toBeTruthy();
    expect(screen.getByText("Commit created").title).toBe("0123456");
    expect(card.querySelectorAll("time")).toHaveLength(1);
    expect(card.querySelector("time")?.textContent).toBe("2h");
  });
});

describe("Tasks board while the ended tasks load", () => {
  it("shows ended columns as unknown, not empty, and hides the totals notice", async () => {
    mock.loading = true;
    mock.items = [
      {
        id: "1",
        title: "Active",
        project: "global",
        state: "ready",
        kind: "generic",
        priority: 0,
        attempt: 1,
      },
    ];
    render(<Tasks />);
    expect(await screen.findByRole("button", { name: /Active/ })).toBeTruthy();
    expect(screen.getByLabelText("Done: …")).toBeTruthy();
    expect(screen.getByLabelText("Failed / cancelled: …")).toBeTruthy();
    // Active columns are real: an empty one is a plain zero.
    expect(screen.getByLabelText("Running: 0")).toBeTruthy();
    expect(screen.queryByText(/Showing the newest/)).toBeNull();
  });
});

describe("Tasks state filter", () => {
  it("requests the filtered states, shows the chip and Clear, and hides other columns", async () => {
    mock.items = [
      {
        id: "1",
        title: "Stuck",
        project: "global",
        state: "blocked",
        kind: "generic",
        priority: 0,
        attempt: 1,
      },
    ];
    render(<Tasks filter={{ states: ["blocked"], q: "" }} />);
    expect(await screen.findByRole("button", { name: /Stuck/ })).toBeTruthy();
    expect(mock.calls).toEqual([["blocked"]]);
    expect(screen.getByTestId("task-filter").textContent).toContain("blocked");
    expect(screen.getByRole("link", { name: "Clear" }).getAttribute("href")).toBe("#tasks");
    expect(screen.queryByLabelText(/^Done:/)).toBeNull();
  });

  it("shows no filter control when unfiltered", async () => {
    render(<Tasks />);
    await screen.findByLabelText("Running: 0");
    expect(mock.calls).toEqual([[]]);
    expect(screen.queryByTestId("task-filter")).toBeNull();
  });
});

describe("Tasks review badge", () => {
  it("shows the newest round and verdict on the parent card", async () => {
    mock.items = [
      {
        id: "p",
        title: "Parent work",
        project: "global",
        state: "in_review",
        kind: "generic",
        priority: 0,
        attempt: 1,
        review_badge: { round: 3, verdict: "request_changes", state: "succeeded" },
      },
      {
        id: "q",
        title: "Approved work",
        project: "global",
        state: "in_review",
        kind: "generic",
        priority: 0,
        attempt: 1,
        review_badge: { round: 2, verdict: "approve", state: "succeeded" },
      },
    ];
    render(<Tasks />);
    expect(await screen.findByText(/review 3 · changes requested/)).toBeTruthy();
    expect(screen.getByText(/review 2 · approved/)).toBeTruthy();
  });
});
