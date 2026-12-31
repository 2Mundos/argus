// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Home } from "./Home";

const mock = vi.hoisted(() => ({
  items: [] as unknown[],
  post: vi.fn(),
  overview: undefined as unknown,
  overviewError: undefined as Error | undefined,
}));

vi.mock("../api", () => ({
  api: { GET: (path: string) => path, POST: mock.post },
  call: async (path: string) => {
    if (path === "/api/inbox") return { items: mock.items };
    if (path === "/api/tasks") return { items: [] };
    if (path === "/api/overview") {
      if (mock.overviewError) throw mock.overviewError;
      return mock.overview;
    }
    if (path === "/api/system") {
      return {
        version: "0.0.0+dev",
        uptime_s: 5,
        readiness: { status: "ready", checks: { database: { status: "ok" } } },
        loops: {},
        tasks: {},
        oldest_ready_age_s: null,
        decisions_open: 0,
        events_total: 0,
        agents: {},
        pools: [],
        database: { main_bytes: 0, wal_bytes: 0 },
        disk_free_bytes: 0,
        disk_guard: {
          enabled: true,
          claim_admission: "admitted",
          warn_episode: false,
          measurement: "measured",
          free_bytes: 0,
          roots: [],
        },
      };
    }
    return [];
  },
}));

vi.mock("../live", async () => {
  const { useEffect, useState } = await import("react");
  return {
    useLive: () => ({ status: "live", version: 0 }),
    useLiveData: <T,>(load: () => Promise<T>) => {
      const [data, setData] = useState<T>();
      const [error, setError] = useState<Error>();
      useEffect(() => {
        load().then(setData, setError);
      }, []);
      return { data, error, reload: () => {} };
    },
  };
});

afterEach(cleanup);

const zeros = (...keys: string[]) => Object.fromEntries(keys.map((k) => [k, 0]));

describe("Home", () => {
  it("shows measured zeros and all states, not an error", async () => {
    mock.overviewError = undefined;
    mock.overview = {
      as_of: "2026-10-16T00:00:00Z",
      tasks: zeros(
        "awaiting_approval",
        "pending",
        "ready",
        "claimed",
        "blocked",
        "in_review",
        "succeeded",
        "failed",
        "cancelled",
      ),
      agents: {
        by_state: zeros("active", "draining", "gone", "lost"),
        by_role: {},
        holding_claims: 0,
        lost_on_unfinished_instance: 0,
        lost_holding_claims: 0,
        lost_spike: {
          window_hours: 24,
          current: 0,
          previous: 0,
          min_count: 5,
          factor: 2,
          triggered: false,
        },
        hygiene_by_pool: {},
      },
      pools: {
        by_status: zeros("ok"),
        total: 0,
        desired: 0,
        max: 0,
        live: 0,
        running: 0,
        items: [],
      },
      instances: { by_state: zeros("running"), draining: 0 },
      accounts: {
        by_state: zeros("available"),
        total: 0,
        by_provider: {},
        next_reset_at: null,
        awaiting_quota: false,
        quota_measured: false,
      },
      decisions: { by_state: zeros("open"), open_by_kind: {}, open_by_audience: {} },
      knowledge: { pages_by_state: {}, proposals_by_state: zeros("open") },
    };
    render(<Home onOpenSetup={() => {}} />);
    expect(screen.getByRole("heading", { name: "Today" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Set up" })).toBeTruthy();
    fireEvent.click(screen.getByRole("tab", { name: "Overview" }));
    expect(await screen.findByText("Awaiting approval")).toBeTruthy();
    expect(screen.getByText("Quota is not measured by Argus.")).toBeTruthy();
    expect(screen.queryByText("All states")).toBeNull();
    fireEvent.click(screen.getByRole("tab", { name: "System" }));
    expect(screen.getByText("All states")).toBeTruthy();
    expect(screen.queryByText("Nothing needs attention right now.")).toBeNull();
  });

  it("answers the selected decision with its own draft after switching rows", async () => {
    mock.overviewError = new Error("unavailable");
    mock.items = ["east", "west"].map((id) => ({
      subject_type: "task",
      subject_id: id,
      title: id,
      age_s: 90,
      decision_id: id,
      impact: 1,
      blocks: [{ id: "next-" + id, title: "Deploy " + id }],
      decision: {
        id,
        kind: "question",
        question: "Region for " + id + "?",
        subject_type: "task",
        subject_id: id,
        requested_by: "admin",
        created_at: "2026-12-01T00:00:00Z",
      },
    }));
    render(<Home />);
    const answer = await screen.findByRole("textbox");
    fireEvent.change(answer, { target: { value: "Europe" } });
    fireEvent.click(screen.getByRole("button", { name: /west/ }));
    expect((screen.getByRole("textbox") as HTMLTextAreaElement).value).toBe("");
    fireEvent.click(screen.getByRole("button", { name: /east/ }));
    expect(screen.getByRole("link", { name: "Deploy east" }).getAttribute("href")).toBe(
      "#tasks/next-east",
    );
    fireEvent.click(screen.getByRole("button", { name: "Send answer" }));
    expect(await screen.findByRole("status")).toBeTruthy();
    expect(mock.post).toHaveBeenCalledWith(
      "/api/decisions/{decision_id}/answer",
      expect.objectContaining({
        params: { path: { decision_id: "east" } },
        body: expect.objectContaining({ text: "Europe" }),
      }),
    );
    expect(screen.queryByRole("button", { name: /east/ })).toBeNull();
  });

  it("does not claim all-clear or show zeros when totals fail", async () => {
    mock.overviewError = new Error("boom");
    render(<Home />);
    fireEvent.click(screen.getByRole("tab", { name: "Overview" }));
    expect(await screen.findByText("Totals unavailable.")).toBeTruthy();
    expect(screen.getByText(/Totals failed to load: boom/)).toBeTruthy();
    expect(screen.queryByText("Nothing needs attention right now.")).toBeNull();
    expect(screen.getByText("Not an all-clear: some sources could not be read.")).toBeTruthy();
  });
});
