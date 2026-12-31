// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Agent, GoalSummary } from "./api";
import styles from "./styles.css?raw";
import { WorkerPanelProvider } from "./WorkerPanel";
import { WorkersSidebar } from "./WorkersSidebar";

const calls = vi.hoisted(() => ({
  paths: [] as string[],
  agents: undefined as Agent[] | undefined,
  goals: [] as GoalSummary[],
}));
const openWorker = vi.hoisted(() => vi.fn());

vi.mock("./api", () => ({
  api: { GET: (path: string) => path },
  call: async (path: string) => {
    calls.paths.push(path);
    if (path === "/api/agents") return calls.agents ?? [liveWorker];
    if (path === "/api/goals") return { items: calls.goals };
    throw new Error(`unexpected ${path}`);
  },
}));

vi.mock("./live", async () => {
  const { useEffect, useState } = await import("react");
  return {
    useLiveData: <T,>(load: (signal: AbortSignal) => Promise<T>) => {
      const [data, setData] = useState<T>();
      const [error, setError] = useState<Error>();
      useEffect(() => {
        const controller = new AbortController();
        load(controller.signal).then(setData, setError);
        return () => controller.abort();
      }, []);
      return { data, error, reload: () => {} };
    },
  };
});

vi.mock("./views/Activity", () => ({
  useNow: () => Date.parse("2026-10-29T15:00:00Z"),
}));

const liveWorker: Agent = {
  id: "agent-w1",
  name: "native-worker-abc12345",
  role: "worker",
  state: "active",
  capabilities: [],
  claimed_tasks: 1,
  last_heartbeat_at: "2026-10-29T14:59:50Z",
  quiet_since: null,
  paused_since: null,
  ended_at: null,
  end_reason: null,
  runtime: { engine: "cursor" },
  instance_id: null,
  created_at: "2026-10-29T12:00:00Z",
};

function renderRail(selectedId: string | null = null) {
  return render(
    <WorkerPanelProvider selectedId={selectedId} openWorker={openWorker}>
      <WorkersSidebar selectedId={selectedId} />
    </WorkerPanelProvider>,
  );
}

beforeEach(() => localStorage.setItem("argus.workers-rail", "open"));

afterEach(() => {
  cleanup();
  calls.paths = [];
  calls.agents = undefined;
  calls.goals = [];
  openWorker.mockClear();
  localStorage.clear();
  window.location.hash = "";
});

describe("WorkersSidebar", () => {
  it("shows the worker rail without a right-rail live log block", async () => {
    renderRail();
    expect(await screen.findByRole("complementary", { name: "Active workers" })).toBeTruthy();
    expect(screen.getByText("Workers")).toBeTruthy();
    expect(
      await screen.findByRole("button", {
        name: /Open worker native-worker-abc12345 \(running\)/i,
      }),
    ).toBeTruthy();
    expect(screen.queryByText("Live log")).toBeNull();
    expect(document.querySelector(".rail-log")).toBeNull();
    // The rail and the chips share the provider's read.
    expect(calls.paths.filter((p) => p === "/api/agents")).toHaveLength(1);
  });

  it("starts compact and remembers an explicit choice", async () => {
    localStorage.clear();
    renderRail();
    fireEvent.click(await screen.findByRole("button", { name: "Expand workers" }));
    cleanup();
    renderRail();
    fireEvent.click(await screen.findByRole("button", { name: "Collapse workers" }));
    const icon = screen.getByRole("button", { name: "Open worker native-worker-abc12345" });
    expect(icon.getAttribute("title")).toBe("native-worker-abc12345");
    expect(screen.queryByText("1")).toBeNull();
    expect(localStorage.getItem("argus.workers-rail")).toBe("collapsed");

    cleanup();
    renderRail();
    expect(
      await screen.findByRole("button", { name: "Open worker native-worker-abc12345" }),
    ).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Expand workers" }));
    expect(
      await screen.findByRole("button", {
        name: /Open worker native-worker-abc12345 \(running\)/i,
      }),
    ).toBeTruthy();
    expect(localStorage.getItem("argus.workers-rail")).toBe("open");
  });

  it("opens the worker panel from a rail chip", async () => {
    renderRail();
    fireEvent.click(
      await screen.findByRole("button", {
        name: /Open worker native-worker-abc12345 \(running\)/i,
      }),
    );
    expect(openWorker).toHaveBeenCalledWith("agent-w1");
  });
});

describe("WorkersSidebar quiet and paused workers", () => {
  it("shows state quiet with the age of quiet_since, not the heartbeat age", async () => {
    calls.agents = [{ ...liveWorker, quiet_since: "2026-10-29T14:35:00Z" }];
    renderRail();
    const chip = await screen.findByRole("button", {
      name: /Open worker native-worker-abc12345 \(quiet\)/i,
    });
    expect(chip.getAttribute("title")).toContain("quiet");
    expect(chip.querySelector(".worker-age")?.textContent).toBe("25m");
    expect(chip.textContent).not.toContain("10s");
  });

  it("shows state paused with the age of paused_since ahead of quiet", async () => {
    calls.agents = [
      {
        ...liveWorker,
        paused_since: "2026-10-29T14:50:00Z",
        quiet_since: "2026-10-29T14:35:00Z",
      },
    ];
    renderRail();
    const chip = await screen.findByRole("button", {
      name: /Open worker native-worker-abc12345 \(paused\)/i,
    });
    expect(chip.getAttribute("title")).toContain("paused");
    expect(chip.querySelector(".worker-age")?.textContent).toBe("10m");
    expect(screen.getByText(/1 paused/)).toBeTruthy();
  });

  it("hides draining and ended workers, listing active ones only", async () => {
    calls.agents = [
      liveWorker,
      { ...liveWorker, id: "agent-d1", name: "draining-1", state: "draining" },
      {
        ...liveWorker,
        id: "agent-e1",
        name: "ended-1",
        state: "lost",
        ended_at: "2026-10-29T14:00:00Z",
        end_reason: "heartbeat timeout",
      },
      {
        ...liveWorker,
        id: "agent-g1",
        name: "gone-1",
        state: "gone",
        ended_at: "2026-10-29T13:00:00Z",
        end_reason: "left",
      },
    ];
    renderRail();
    await screen.findByRole("button", { name: /Open worker native-worker-abc12345/i });
    expect(screen.queryByRole("button", { name: /draining-1/i })).toBeNull();
    expect(screen.queryByRole("button", { name: /ended-1/i })).toBeNull();
    expect(screen.queryByRole("button", { name: /gone-1/i })).toBeNull();
    expect(screen.getByText(/1 active/)).toBeTruthy();
  });

  it("shows None active when only draining or ended workers exist", async () => {
    calls.agents = [{ ...liveWorker, state: "draining" }];
    renderRail();
    expect(await screen.findByText("None active")).toBeTruthy();
  });

  it("shows project and provider/model chips on the rail card", async () => {
    calls.agents = [
      {
        ...liveWorker,
        current_project: "radar-web",
        provider: "anthropic",
        model: "claude-sonnet-4-5",
        model_observed: true,
      },
    ];
    renderRail();
    const chip = await screen.findByRole("button", {
      name: /Open worker native-worker-abc12345 \(running\)/i,
    });
    const card = chip.closest(".worker-chip-card");
    expect(card).toBeTruthy();
    const link = screen.getByRole("link", { name: "Open Radar Web task graph" });
    expect(link.getAttribute("href")).toBe("#projects/radar-web/graph");
    const badge = card?.querySelector(".badge.model-chip");
    // Provider is icon-only; the visible text is the model name alone.
    expect(badge?.textContent).not.toContain("anthropic");
    expect(badge?.textContent).toContain("Sonnet 4.5");
    expect(badge?.getAttribute("title")).toBe("anthropic · claude-sonnet-4-5");
    expect(card?.querySelector(".configured-icon")).toBeNull();
    // The project link navigates without opening the worker panel.
    fireEvent.click(link);
    expect(openWorker).not.toHaveBeenCalled();
    expect(window.location.hash).toBe("#projects/radar-web/graph");
  });

  it("marks a configured-only model on the rail chip", async () => {
    calls.agents = [
      { ...liveWorker, provider: "openai", model: "gpt-5-codex", model_observed: false },
    ];
    renderRail();
    await screen.findByRole("button", { name: /Open worker/i });
    const badge = document.querySelector(".badge.model-chip");
    expect(badge?.getAttribute("title")).toContain("configured");
    expect(badge?.querySelector(".configured-icon")).toBeTruthy();
  });

  it("omits the meta row when no project or model is reported", async () => {
    renderRail();
    await screen.findByRole("button", { name: /Open worker native-worker-abc12345/i });
    expect(document.querySelector(".worker-chip-meta")).toBeNull();
  });
});

describe("goal tray", () => {
  const goal = (id: string, over: Partial<GoalSummary>): GoalSummary => ({
    id,
    project: "radar-web",
    title: id,
    state: "active",
    mode: "automatic",
    version: 1,
    revision: 1,
    criteria_confirmed: true,
    verified_count: 1,
    needs_review_count: 0,
    open_count: 2,
    total_criteria: 3,
    cycles_used: 1,
    cycle_budget: 6,
    pending_assessment: false,
    created_at: "2026-10-29T12:00:00Z",
    updated_at: "2026-10-29T12:00:00Z",
    ...over,
  });

  it("lists goals under way under the workers, those that need a person first", async () => {
    calls.goals = [
      goal("waiting", { idle_reason: "waiting" }),
      goal("assessing", { last_cycle_outcome: "running" }),
      goal("proved", { verified_count: 3, open_count: 0 }),
      goal("blocked", { idle_reason: "blocked", next_action: "Answer in Inbox" }),
      goal("exhausted", { state: "paused", cycles_used: 6 }),
      goal("draft", { state: "draft" }),
    ];
    renderRail();
    const tray = await screen.findByRole("region", { name: "Goals" });
    const rows = [...tray.querySelectorAll("a")];
    expect(rows.map((row) => [row.title, row.querySelector(".goal-status")?.textContent])).toEqual([
      ["blocked", "Blocked"],
      ["exhausted", "Out of cycles"],
      ["proved", "Ready to complete"],
      ["waiting", "Waiting on tasks"],
      ["assessing", "Assessing"],
    ]);
    expect(rows[0]?.getAttribute("href")).toBe("#projects/radar-web/goals/blocked");
    expect(rows[0]?.textContent).toContain("Answer in Inbox");
    expect(tray.textContent).toContain("5 under way · 2 need you");

    fireEvent.click(screen.getByRole("button", { name: "Collapse workers" }));
    expect(screen.getByRole("link", { name: "blocked: Blocked, 1/3 verified" })).toBeTruthy();
  });

  it("stays out of the rail when no goal is under way", async () => {
    calls.goals = [goal("draft", { state: "draft" })];
    renderRail();
    await screen.findByRole("button", { name: /Open worker/i });
    expect(screen.queryByRole("region", { name: "Goals" })).toBeNull();
  });
});

describe("workers rail styles", () => {
  it("drops obsolete rail-log selectors from styles.css", () => {
    expect(styles).not.toMatch(/\.rail-log\b/);
    expect(styles).not.toMatch(/rail-log-head/);
  });
});
