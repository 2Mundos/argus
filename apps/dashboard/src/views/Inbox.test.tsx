// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Inbox } from "./Inbox";

type InboxEnvelope = {
  items: unknown[];
  groups: unknown[];
  total: number;
  has_more: boolean;
  totals_by_decision_kind: {};
};

// The controlled-read fields are intentionally loose: tests assign them on demand,
// and the shape is validated by the envelope() / seed() helpers below.
type Net = {
  inbox: unknown;
  inboxQueries: string[];
  posts: { answers: Record<string, unknown>[] }[];
  replies: unknown[];
  taskWrites: { method: string; path: string; body: unknown }[];
  patchedState: string;
  inboxLoadPromise: Promise<any>;
  inboxLoading: boolean;
  inboxLoadValue: {} | undefined;
  inboxLoadReject: {} | undefined;
  inboxLoadingDeferred: Promise<unknown>;
};

const net: Net = vi.hoisted(() => {
  const net = {
    inbox: {} as unknown,
    inboxQueries: [] as string[],
    posts: [] as { answers: Record<string, unknown>[] }[],
    replies: [] as unknown[],
    taskWrites: [] as { method: string; path: string; body: unknown }[],
    patchedState: "ready",
    // Controlled load: tests set these so the Inbox read finishes on demand
    // (loading, empty, error) or stays pending, deterministically, without sleeps.
    inboxLoadPromise: Promise.resolve(),
    inboxLoading: false,
    // Undefined unless a test sets it: the load resolves with net.inbox when this
    // is unset, so tests that seed the envelope via seed() see that data.
    inboxLoadValue: undefined,
    inboxLoadReject: undefined,
    inboxLoadingDeferred: Promise.resolve(),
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
  globalThis.fetch = (async (input: Request) => {
    const url = new URL(input.url);
    let body: unknown = [];
    if (url.pathname === "/api/inbox") {
      net.inboxQueries.push(url.search);
      body = net.inbox;
    } else if (url.pathname === "/api/decisions/answers") {
      net.posts.push(await input.json());
      body = net.replies.shift();
    } else if (url.pathname.startsWith("/api/tasks/") && input.method !== "GET") {
      const text = await input.text();
      net.taskWrites.push({
        method: input.method,
        path: url.pathname,
        body: text ? JSON.parse(text) : null,
      });
      body = { id: "task-b2", state: input.method === "PATCH" ? net.patchedState : "cancelled" };
    } else if (url.pathname.startsWith("/api/tasks/")) {
      body = { title: "Deploy", project: "alpha" };
    }
    return new Response(JSON.stringify(body), { headers: { "Content-Type": "application/json" } });
  }) as typeof fetch;
  return net;
});

vi.mock("../live", async () => {
  const { useEffect, useState } = await import("react");
  return {
    useLiveData: <T,>(load: () => Promise<T>, deps: unknown[]) => {
      const [data, setData] = useState<T>();
      const [error, setError] = useState<unknown>();
      // biome-ignore lint/correctness/useExhaustiveDependencies: deps are the caller's
      useEffect(() => {
        // Store the load so tests can resolve it on demand (loading, empty, error).
        // The test sets inboxLoading / inboxLoadValue / inboxLoadReject instead of
        // resolving the call's own response, so the states can be asserted on
        // mount without sleeps or polling.
        net.inboxLoadingDeferred = new Promise(() => {}) as Promise<unknown>;
        // Issue the read so the component's fetch (and its query recording)
        // still runs, then resolve it from the test-controlled flags below so
        // each state is deterministic without sleeps or polling.
        load();
        const promise = net.inboxLoading
          ? net.inboxLoadingDeferred
          : net.inboxLoadReject !== undefined
            ? Promise.reject(net.inboxLoadReject)
            : Promise.resolve(net.inboxLoadValue !== undefined ? net.inboxLoadValue : net.inbox);
        net.inboxLoadPromise = promise as Promise<unknown>;
        promise.then(setData as (value: unknown) => void).catch((err) => setError(err));
      }, deps);
      return { data, error, reload: () => {} };
    },
  };
});

afterEach(() => {
  cleanup();
  net.posts.length = 0;
  net.inboxQueries.length = 0;
  net.taskWrites.length = 0;
  net.patchedState = "ready";
  net.inboxLoading = false;
  net.inboxLoadValue = undefined;
  net.inboxLoadReject = undefined;
});

function sent(i: number) {
  const post = net.posts[i];
  if (!post) throw new Error(`no POST #${i}`);
  return post.answers;
}

function decision(id: string, kind: string, question: string, options: string[] | null) {
  return {
    id,
    kind,
    question,
    options,
    audience: "any",
    subject_type: "task",
    subject_id: `task-${id}`,
    subject_title: "Deploy",
    requested_by: "agent:abcdef123456",
    created_at: new Date().toISOString(),
    truncated: {},
  };
}

function item(id: string, kind: string, question: string, options: string[] | null, impact = 0) {
  return {
    subject_type: "task",
    subject_id: `task-${id}`,
    title: `Task ${id}`,
    project: "alpha",
    state: "blocked",
    decision_id: id,
    decision_kind: kind,
    audience: "any",
    age_s: 120,
    group: `task:task-${id}`,
    blocks: Array.from({ length: impact }, (_, i) => ({
      id: `dep-${i}`,
      title: `Dependent ${i}`,
      state: "pending",
    })),
    impact,
    artifact_ids: [],
    failed_dependencies: [],
    decision: decision(id, kind, question, options),
  };
}

function group(id: string, stalled: number) {
  return {
    key: `task:task-${id}`,
    project: "alpha",
    subject_type: "task",
    subject_id: `task-${id}`,
    title: `Task ${id}`,
    open_decisions: 1,
    oldest_age_s: 7200,
    stalled_tasks: stalled,
  };
}

function envelope() {
  return {
    items: [],
    groups: [],
    total: 0,
    has_more: false,
    totals_by_decision_kind: {},
  };
}

function seed() {
  const env: InboxEnvelope = {
    items: [
      item("d1", "approval", "Ship it?", ["approve", "reject"], 2),
      item("d2", "question", "Which region?", null),
    ],
    groups: [group("d1", 2), group("d2", 0)],
    total: 2,
    has_more: false,
    totals_by_decision_kind: {},
  };
  net.inbox = env;
  return env;
}

describe("Inbox groups", () => {
  it("shows project, task group, count, oldest age, type and impact; passes filters", async () => {
    seed();
    render(<Inbox />);
    expect(await screen.findByRole("heading", { name: /Approval/ })).toBeTruthy();
    expect(screen.getAllByRole("heading", { name: "alpha" })).toHaveLength(2);
    expect(screen.getByRole("heading", { name: /Question/ })).toBeTruthy();
    expect(screen.getByText(/1 open · oldest 2h · 2 stalled tasks/)).toBeTruthy();
    expect(screen.getByText(/Blocks 2 tasks: Dependent 0, Dependent 1/)).toBeTruthy();
    expect(screen.getByText("Blocks no tasks")).toBeTruthy();
    fireEvent.click(screen.getByLabelText("Blocking only"));
    fireEvent.change(screen.getByLabelText("Sort"), { target: { value: "impact" } });
    await waitFor(() => expect(net.inboxQueries.at(-1)).toContain("blocking_only=true"));
    expect(net.inboxQueries.at(-1)).toContain("order=impact");
  });
});

describe("Inbox blocked tasks", () => {
  it("says why a worker blocked a task and shows its error", async () => {
    const { decision: _, ...base } = item("b1", "question", "", null);
    net.inbox = {
      items: [
        {
          ...base,
          decision_id: null,
          decision_kind: null,
          task: { block_reason: "env_executor_auth", error: "codex: not logged in" },
        },
      ],
      groups: [group("b1", 1)],
      total: 1,
      has_more: false,
    };
    render(<Inbox />);
    expect(await screen.findByText(/is\s+blocked: the executor could not log in/)).toBeTruthy();
    expect(screen.getByText("codex: not logged in")).toBeTruthy();
  });

  function spent() {
    const { decision: _, ...base } = item("b2", "question", "", null);
    net.inbox = {
      items: [
        {
          ...base,
          decision_id: null,
          decision_kind: null,
          task: {
            id: "task-b2",
            block_reason: "budget_exhausted",
            version: "v3",
            budget_usd: 2,
            progress_message: "budget of $2.00 is spent (estimate $2.40); raise the budget",
          },
        },
      ],
      groups: [group("b2", 1)],
      total: 1,
      has_more: false,
    };
    render(<Inbox />);
  }

  it("raises a spent budget, offering twice the old one", async () => {
    spent();
    expect(await screen.findByText(/blocked: its budget is spent/)).toBeTruthy();
    expect(
      screen.getByText("Budget of $2.00 is spent (estimate $2.40); raise the budget."),
    ).toBeTruthy();
    const input = screen.getByLabelText(/New budget/) as HTMLInputElement;
    expect(input.value).toBe("4");
    net.patchedState = "blocked";
    fireEvent.click(screen.getByRole("button", { name: "Raise budget" }));
    expect((await screen.findByRole("alert")).textContent).toMatch(/raise it further/);
    net.patchedState = "ready";
    fireEvent.change(input, { target: { value: "10" } });
    fireEvent.click(screen.getByRole("button", { name: "Raise budget" }));
    expect((await screen.findByRole("status")).textContent).toMatch(/Budget raised/);
    expect(net.taskWrites).toEqual([
      {
        method: "PATCH",
        path: "/api/tasks/task-b2",
        body: { expected_version: "v3", changes: { budget_usd: 4 } },
      },
      {
        method: "PATCH",
        path: "/api/tasks/task-b2",
        body: { expected_version: "v3", changes: { budget_usd: 10 } },
      },
    ]);
  });

  it("cancels a task whose budget is spent, and refuses a bad amount locally", async () => {
    spent();
    const input = (await screen.findByLabelText(/New budget/)) as HTMLInputElement;
    fireEvent.change(input, { target: { value: "0" } });
    fireEvent.click(screen.getByRole("button", { name: "Raise budget" }));
    expect((await screen.findByRole("alert")).textContent).toMatch(/above 0/);
    fireEvent.click(screen.getByRole("button", { name: "Cancel task" }));
    await waitFor(() => expect(screen.getByRole("status").textContent).toBe("Cancelled."));
    expect(net.taskWrites).toEqual([
      { method: "POST", path: "/api/tasks/task-b2/cancel", body: null },
    ]);
  });
});

describe("Inbox quiet claims", () => {
  function quiet(id: string, stall_cause: string | null) {
    const { decision: _, ...base } = item(id, "question", "", null);
    return {
      ...base,
      title: `Task ${id}`,
      state: "claimed",
      decision_id: null,
      decision_kind: null,
      age_s: 1500,
      last_signal_at: null,
      last_signal_source: null,
      stall_cause,
    };
  }

  it("names the likely stall cause, and nothing when it is unknown", async () => {
    net.inbox = {
      items: [quiet("q1", "workspace_missing"), quiet("q2", "unknown")],
      groups: [group("q1", 0), group("q2", 0)],
      total: 2,
      has_more: false,
    };
    render(<Inbox />);
    expect(
      await screen.findByText(/Quiet for 25m; likely cause: workspace missing on the host\./),
    ).toBeTruthy();
    const rows = [...document.querySelectorAll("article.quiet-claim > p:first-child")];
    expect(rows.map((p) => p.textContent?.replace(/\s+/g, " "))).toEqual([
      "Alpha Task q1: Quiet for 25m; likely cause: workspace missing on the host.",
      "Alpha Task q2: Quiet for 25m.",
    ]);
  });
});

describe("Inbox batch answers", () => {
  it("confirms each answer, shows per-item results and retries with the same request_id", async () => {
    seed();
    render(<Inbox />);
    await screen.findByText("Ship it?");
    const [first, second] = screen.getAllByLabelText("Add to batch") as [HTMLElement, HTMLElement];
    fireEvent.click(first);
    fireEvent.click(second);
    // Nothing is answerable yet: each decision needs its own answer.
    const review = screen.getByRole("button", { name: /Review 2 answers/ }) as HTMLButtonElement;
    expect(review.disabled).toBe(true);
    fireEvent.change(screen.getByLabelText(/Batch answer for Ship it\?/), {
      target: { value: "approve" },
    });
    fireEvent.change(screen.getByRole("textbox", { name: "Answer" }), {
      target: { value: "eu-west" },
    });
    expect(review.disabled).toBe(false);

    fireEvent.click(review);
    const panel = screen.getByRole("region", { name: "Confirm batch answers" });
    expect(within(panel).getByText("Ship it?")).toBeTruthy();
    expect(within(panel).getByText("approve")).toBeTruthy();
    expect(within(panel).getByText("eu-west")).toBeTruthy();
    expect(net.posts).toHaveLength(0); // never auto-answers

    net.replies = [
      {
        results: [
          { decision_id: "d1", ok: true, replayed: false },
          { decision_id: "d2", ok: false, error: { message: "decision is not open" } },
        ],
      },
      { results: [{ decision_id: "d2", ok: true, replayed: false }] },
    ];
    fireEvent.click(within(panel).getByRole("button", { name: /Send 2 answers/ }));
    expect(await within(panel).findByText("Error: decision is not open")).toBeTruthy();
    expect(within(panel).getByText("ok")).toBeTruthy();
    expect(sent(0)).toEqual([
      { decision_id: "d2", choice: null, text: "eu-west", request_id: expect.any(String) },
      { decision_id: "d1", choice: "approve", text: "", request_id: expect.any(String) },
    ]);
    expect(sent(0)[0]?.request_id).not.toBe(sent(0)[1]?.request_id);

    fireEvent.click(within(panel).getByRole("button", { name: "Retry 1 failed" }));
    await waitFor(() => expect(net.posts).toHaveLength(2));
    expect(sent(1)).toEqual([
      {
        decision_id: "d2",
        choice: null,
        text: "eu-west",
        request_id: sent(0)[0]?.request_id,
      },
    ]);
  });

  it("caps the batch at 20 selected decisions", async () => {
    const ids = Array.from({ length: 21 }, (_, i) => `x${i}`);
    net.inbox = {
      items: ids.map((id) => item(id, "approval", `Q ${id}`, ["approve"])),
      groups: ids.map((id) => group(id, 0)),
      total: 21,
      has_more: false,
    };
    render(<Inbox />);
    await screen.findByText("Q x0");
    for (const box of screen.getAllByLabelText("Add to batch").slice(0, 20)) fireEvent.click(box);
    const boxes = screen.getAllByLabelText("Add to batch") as HTMLInputElement[];
    expect(boxes[20]?.disabled).toBe(true);
  });
});

describe("Inbox empty states", () => {
  function emptyEnvelope() {
    return {
      items: [],
      groups: [],
      total: 0,
      has_more: false,
      totals_by_decision_kind: {},
    };
  }

  it("shows the unfiltered empty state on a completed read with no rows", async () => {
    net.inboxLoadValue = emptyEnvelope();
    render(<Inbox />);
    expect(await screen.findByText("Nothing waiting for a decision.")).toBeTruthy();
  });

  it("shows the blocking-only empty state on a completed read with no rows", async () => {
    net.inboxLoadValue = emptyEnvelope();
    render(<Inbox />);
    fireEvent.click(screen.getByLabelText("Blocking only"));
    expect(await screen.findByText("Nothing matches the blocking-only filter.")).toBeTruthy();
  });

  it("shows no empty state or row counts while the read is still loading", async () => {
    net.inboxLoading = true;
    render(<Inbox />);
    expect(screen.queryByText(/Showing the first/i)).toBeNull();
    expect(screen.queryByText(/Nothing waiting for a decision\./)).toBeNull();
    fireEvent.click(screen.getByLabelText("Blocking only"));
    expect(screen.queryByText(/Nothing matches the blocking-only filter\./)).toBeNull();
  });

  it("does not show the empty state when the read fails", async () => {
    net.inboxLoadReject = new Error("boom");
    render(<Inbox />);
    expect(await screen.findByText("boom")).toBeTruthy();
    expect(screen.queryByText(/Nothing waiting for a decision\./)).toBeNull();
    expect(screen.queryByText(/Nothing matches the blocking-only filter\./)).toBeNull();
  });

  it("shows rows when the read is nonempty, so no empty state claims the queue", async () => {
    seed();
    net.inboxLoadValue = seed();
    render(<Inbox />);
    expect(await screen.findByText("Ship it?")).toBeTruthy();
    expect(screen.queryByText(/Nothing waiting for a decision\./)).toBeNull();
    expect(screen.queryByText(/Nothing matches the blocking-only filter\./)).toBeNull();
  });
});
