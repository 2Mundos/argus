// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Agent } from "./api";
import styles from "./styles.css?raw";
import { WorkerPanelProvider } from "./WorkerPanel";
import { WorkersSidebar } from "./WorkersSidebar";

const calls = vi.hoisted(() => ({
  paths: [] as string[],
  agents: undefined as Agent[] | undefined,
}));
const openWorker = vi.hoisted(() => vi.fn());

vi.mock("./api", () => ({
  api: { GET: (path: string) => path },
  call: async (path: string) => {
    calls.paths.push(path);
    if (path === "/api/agents") return calls.agents ?? [liveWorker];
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
  name: "nanoclaw-socket-abc12345",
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

afterEach(() => {
  cleanup();
  calls.paths = [];
  calls.agents = undefined;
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
      screen.getByRole("button", { name: /Open worker nanoclaw-socket-abc12345 \(running\)/i }),
    ).toBeTruthy();
    expect(screen.queryByText("Live log")).toBeNull();
    expect(document.querySelector(".rail-log")).toBeNull();
    // The rail and the chips share the provider's read.
    expect(calls.paths.filter((p) => p === "/api/agents")).toHaveLength(1);
  });

  it("collapses the rail and remembers it", async () => {
    renderRail();
    fireEvent.click(await screen.findByRole("button", { name: "Collapse workers" }));
    const icon = screen.getByRole("button", { name: "Open worker nanoclaw-socket-abc12345" });
    expect(icon.getAttribute("title")).toBe("nanoclaw-socket-abc12345");
    expect(screen.queryByText("1")).toBeNull();
    expect(localStorage.getItem("argus.workers-rail")).toBe("collapsed");

    cleanup();
    renderRail();
    expect(
      await screen.findByRole("button", { name: "Open worker nanoclaw-socket-abc12345" }),
    ).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Expand workers" }));
    expect(
      await screen.findByRole("button", {
        name: /Open worker nanoclaw-socket-abc12345 \(running\)/i,
      }),
    ).toBeTruthy();
    expect(localStorage.getItem("argus.workers-rail")).toBe("open");
  });

  it("opens the worker panel from a rail chip", async () => {
    renderRail();
    fireEvent.click(
      await screen.findByRole("button", {
        name: /Open worker nanoclaw-socket-abc12345 \(running\)/i,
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
      name: /Open worker nanoclaw-socket-abc12345 \(quiet\)/i,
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
      name: /Open worker nanoclaw-socket-abc12345 \(paused\)/i,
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
    await screen.findByRole("button", { name: /Open worker nanoclaw-socket-abc12345/i });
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
      name: /Open worker nanoclaw-socket-abc12345 \(running\)/i,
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
    await screen.findByRole("button", { name: /Open worker nanoclaw-socket-abc12345/i });
    expect(document.querySelector(".worker-chip-meta")).toBeNull();
  });
});

describe("workers rail styles", () => {
  it("drops obsolete rail-log selectors from styles.css", () => {
    expect(styles).not.toMatch(/\.rail-log\b/);
    expect(styles).not.toMatch(/rail-log-head/);
  });
});
