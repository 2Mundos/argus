// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ArgusEvent, MergeQueueStatus } from "../api";
import { WorkerPanelProvider } from "../WorkerPanel";
import { LiveStatusBar, type LiveStatusBarProps } from "./LiveStatusBar";

type Listener = (event: ArgusEvent) => void;

const mock = vi.hoisted(() => {
  const listeners = new Set<Listener>();
  const openWorker = vi.fn();
  return {
    history: [] as ArgusEvent[],
    queues: [] as MergeQueueStatus[],
    listeners,
    openWorker,
    status: "live" as "live" | "connecting" | "offline",
    // Stable identity so LiveStatusBar's effect does not re-run every render.
    subscribe: (listener: Listener) => {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
  };
});

vi.mock("../api", () => ({
  api: { GET: (path: string) => path },
  // Snapshot history at call time so a later afterEach clear cannot empty a pending seed.
  call: async (path: string) => {
    if (path === "/api/events") return [...mock.history];
    if (path === "/api/agents") return [];
    if (path === "/api/merge-queues") return mock.queues;
    throw new Error(`unexpected ${path}`);
  },
}));

vi.mock("../live", async () => {
  const { useEffect, useState } = await import("react");
  return {
    useLive: () => ({
      status: mock.status,
      version: 0,
      connection: 0,
      subscribe: mock.subscribe,
    }),
    useLiveData: <T,>(load: (signal: AbortSignal) => Promise<T>) => {
      const [data, setData] = useState<T>();
      useEffect(() => {
        const controller = new AbortController();
        load(controller.signal).then(setData);
        return () => controller.abort();
      }, []);
      return { data, error: undefined, reload: () => {} };
    },
  };
});

vi.mock("./Activity", () => ({
  useNow: () => Date.parse("2026-10-29T15:00:00Z"),
}));

function event(over: Partial<ArgusEvent> & Pick<ArgusEvent, "id" | "kind">): ArgusEvent {
  return {
    at: "2026-10-29T14:59:00Z",
    actor: "agent:w1",
    subject_type: "task",
    subject_id: "task-abcd1234",
    data: {},
    ...over,
  };
}

function push(e: ArgusEvent) {
  for (const listener of mock.listeners) listener(e);
}

async function stripMatching(re: RegExp) {
  const strip = await screen.findByRole("button", { name: "Live status" });
  await waitFor(() => {
    expect(strip.textContent).toMatch(re);
  });
  return strip;
}

function renderBar(props?: LiveStatusBarProps) {
  return render(
    <WorkerPanelProvider selectedId={null} openWorker={mock.openWorker}>
      <LiveStatusBar {...props} />
    </WorkerPanelProvider>,
  );
}

function systemFacts(
  over: Partial<NonNullable<LiveStatusBarProps["system"]>> = {},
): NonNullable<LiveStatusBarProps["system"]> {
  return {
    readiness: { status: "ready", checks: { database: { status: "ok" } } },
    disk_guard: {
      enabled: true,
      claim_admission: "admitted",
      warn_episode: false,
      measurement: "measured",
      free_bytes: 0,
      roots: [],
    },
    decisions_open: 0,
    oldest_ready_age_s: 0,
    ...over,
  };
}

afterEach(() => {
  cleanup();
  mock.history = [];
  mock.queues = [];
  mock.listeners.clear();
  mock.openWorker.mockClear();
  mock.status = "live";
});

describe("LiveStatusBar", () => {
  it("seeds from history and expands on click", async () => {
    mock.history = [event({ id: 1, kind: "task.claim", data: { from: "ready", to: "claimed" } })];
    renderBar();
    const strip = await stripMatching(/task\.claim/);
    expect(strip.getAttribute("aria-expanded")).toBe("false");
    expect(strip.textContent).toMatch(/ready → claimed/);
    expect(strip.textContent).toMatch(/live/);

    fireEvent.click(strip);
    expect(strip.getAttribute("aria-expanded")).toBe("true");
    expect(screen.getByRole("region", { name: "Recent events" })).toBeTruthy();
    expect(screen.getByRole("link", { name: "All events" }).getAttribute("href")).toBe(
      "#setup/events",
    );
    expect(document.querySelector(".live-status.open")).toBeTruthy();
  });

  it("collapses on Escape", async () => {
    mock.history = [event({ id: 10, kind: "task.created", data: { to: "pending" } })];
    renderBar();
    const strip = await stripMatching(/task\.created/);
    fireEvent.click(strip);
    expect(strip.getAttribute("aria-expanded")).toBe("true");
    fireEvent.keyDown(window, { key: "Escape" });
    expect(strip.getAttribute("aria-expanded")).toBe("false");
  });

  it("collapses from the feed header button", async () => {
    mock.history = [event({ id: 11, kind: "task.created", data: { to: "pending" } })];
    renderBar();
    const strip = await stripMatching(/task\.created/);
    fireEvent.click(strip);
    expect(strip.getAttribute("aria-expanded")).toBe("true");
    fireEvent.click(screen.getByRole("button", { name: "Collapse recent events" }));
    expect(strip.getAttribute("aria-expanded")).toBe("false");
    expect(document.querySelector(".live-status.open")).toBeNull();
  });

  it("collapses when All events is clicked", async () => {
    mock.history = [event({ id: 12, kind: "task.created", data: { to: "pending" } })];
    renderBar();
    const strip = await stripMatching(/task\.created/);
    fireEvent.click(strip);
    fireEvent.click(screen.getByRole("link", { name: "All events" }));
    expect(strip.getAttribute("aria-expanded")).toBe("false");
  });

  it("collapses when a worker chip in the feed is clicked", async () => {
    mock.history = [event({ id: 13, kind: "task.claim", actor: "agent:agent-w1" })];
    renderBar();
    const strip = await stripMatching(/task\.claim/);
    fireEvent.click(strip);
    fireEvent.click(await screen.findByRole("button", { name: /Open worker agent-w1/i }));
    expect(strip.getAttribute("aria-expanded")).toBe("false");
    expect(mock.openWorker).toHaveBeenCalledWith("agent-w1");
  });

  it("ignores task.log when seeding and when live", async () => {
    mock.history = [
      event({ id: 2, kind: "task.log", data: { lines: ["noise"] } }),
      event({ id: 3, kind: "task.progress", data: { message: "running tests" } }),
    ];
    renderBar();
    const strip = await stripMatching(/running tests/);
    expect(strip.textContent).not.toMatch(/noise/);

    await act(() => {
      push(event({ id: 4, kind: "task.log", data: { lines: ["more noise"] } }));
    });
    expect(strip.textContent).toMatch(/running tests/);
    expect(screen.queryByText(/more noise/)).toBeNull();
  });

  it("updates when a non-transient event arrives on the stream", async () => {
    mock.history = [event({ id: 5, kind: "task.created", data: { to: "pending" } })];
    renderBar();
    const strip = await stripMatching(/task\.created/);

    await act(() => {
      push(
        event({
          id: 6,
          kind: "agent.heartbeat",
          subject_type: "agent",
          subject_id: "agent-xyz",
          data: { reason: "lease renewed" },
        }),
      );
    });
    expect(strip.textContent).toMatch(/agent\.heartbeat/);
    expect(strip.textContent).toMatch(/lease renewed/);
    expect(strip.textContent).not.toMatch(/task\.created/);
  });

  it("keeps earlier events in the expanded feed", async () => {
    mock.history = [
      event({ id: 7, kind: "task.complete", data: { to: "done" } }),
      event({ id: 8, kind: "task.created", data: { to: "pending" } }),
    ];
    renderBar();
    const strip = await stripMatching(/task\.complete/);
    fireEvent.click(strip);
    const feed = screen.getByRole("region", { name: "Recent events" });
    expect(feed.textContent).toMatch(/complete/);
    expect(feed.textContent).toMatch(/created/);
  });

  it("shows a quiet placeholder when nothing has arrived", async () => {
    mock.history = [];
    renderBar();
    expect(await screen.findByText("Waiting for events…")).toBeTruthy();
  });

  it("shows claimed, ready, oldest-ready and decision facts from its props", async () => {
    mock.history = [event({ id: 20, kind: "task.created", data: { to: "pending" } })];
    renderBar({
      system: systemFacts({ decisions_open: 2, oldest_ready_age_s: 7200 }),
      overview: { tasks: { claimed: 3, ready: 2 } },
    });
    const strip = await stripMatching(/3 claimed/);
    expect(strip.textContent).toMatch(/2 ready/);
    expect(strip.textContent).toMatch(/oldest ready 2h/);
    expect(strip.textContent).toMatch(/2 decisions open/);
    expect(strip.textContent).not.toMatch(/server failing/);
    expect(strip.textContent).not.toMatch(/claims refused/);
  });

  it("names failing checks and refused claim admission", async () => {
    mock.history = [event({ id: 21, kind: "task.created", data: { to: "pending" } })];
    renderBar({
      system: systemFacts({
        readiness: {
          status: "unready",
          checks: {
            database: { status: "ok" },
            disk: { status: "failing", detail: "1 MiB free" },
            reaper: { status: "degraded" },
          },
        },
        disk_guard: {
          enabled: true,
          claim_admission: "refused",
          warn_episode: true,
          measurement: "measured",
          free_bytes: 0,
          roots: [],
        },
      }),
      overview: { tasks: { claimed: 0, ready: 5 } },
    });
    const strip = await stripMatching(/server failing: disk, reaper/);
    expect(strip.textContent).toMatch(/claims refused/);
    expect(strip.textContent).toMatch(/5 ready/);
    expect(strip.textContent).not.toMatch(/claimed/);
  });

  it("shows no trouble facts on a healthy quiet node", async () => {
    mock.history = [event({ id: 22, kind: "task.created", data: { to: "pending" } })];
    renderBar({
      system: systemFacts(),
      overview: { tasks: { claimed: 0, ready: 0 } },
    });
    const strip = await stripMatching(/task\.created/);
    expect(strip.textContent).not.toMatch(/claimed/);
    expect(strip.textContent).not.toMatch(/server/);
    expect(strip.textContent).not.toMatch(/decisions open/);
    expect(strip.textContent).not.toMatch(/oldest ready/);
  });

  it("links each merge queue with what it is doing, and says when it is idle", async () => {
    const quiet = {
      mode: "land",
      halted: false,
      running: null,
      waiting: 0,
      not_queued: 0,
    } as const;
    mock.queues = [
      { ...quiet, project: "a" },
      {
        ...quiet,
        project: "b",
        running: { pr_number: 7, started_at: "2026-10-29T14:56:00Z" },
        waiting: 1,
      },
      { ...quiet, project: "c", halted: true, waiting: 2 },
      { ...quiet, project: "d", not_queued: 2 },
    ];
    renderBar();
    const nav = await screen.findByRole("navigation", { name: "Merge queues" });
    const links = [...nav.querySelectorAll("a")];
    expect(links.map((a) => [a.textContent, a.dataset.tone])).toEqual([
      ["c: halted · 2 waiting", "halted"],
      ["d: 2 not queued", "attention"],
      ["b: #7 running 4m · 1 waiting", "active"],
      ["a: idle", "idle"],
    ]);
    const strip = screen.getByRole("button", { name: "Live status" });
    fireEvent.click(screen.getByRole("button", { name: "Show all 4 merge queues" }));
    expect(strip.getAttribute("aria-expanded")).toBe("true");
    const running = screen.getByRole("link", { name: /#7 running/ });
    expect(running.getAttribute("href")).toBe("#projects/b/merge-queue");
    fireEvent.click(running);
    expect(strip.getAttribute("aria-expanded")).toBe("false");
  });

  it("floors the oldest ready age instead of showing 60m", async () => {
    mock.history = [event({ id: 23, kind: "task.created", data: { to: "pending" } })];
    renderBar({
      system: systemFacts({ oldest_ready_age_s: 3599 }),
      overview: { tasks: { claimed: 1, ready: 1 } },
    });
    const strip = await stripMatching(/oldest ready 59m/);
    expect(strip.textContent).not.toMatch(/60m/);
  });
});
