// @vitest-environment jsdom
import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterAll, afterEach, beforeEach, expect, it, vi } from "vitest";
import type { MergeQueueEntry } from "../api";
import { LiveProvider } from "../live";
import { MergeQueue } from "./MergeQueue";

const mock = vi.hoisted(() => {
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  return { fetch };
});
vi.mock("../api", async (original) => {
  const actual = await original<typeof import("../api")>();
  const { createArgusClient } = await import("@argus/api-client");
  return { ...actual, api: createArgusClient({ baseUrl: "http://argus.test" }) };
});
vi.mock("../sse", () => ({ followEvents: vi.fn() }));

const json = (data: unknown, status = 200) =>
  new Response(JSON.stringify(data), { status, headers: { "Content-Type": "application/json" } });

const entry = (id: number, over: Partial<MergeQueueEntry> = {}): MergeQueueEntry => ({
  id,
  project: "demo",
  pr: `https://github.com/o/r/pull/${id}`,
  pr_number: id,
  head_sha: "a".repeat(40),
  base_sha: null,
  state: "done",
  verdict: "passed",
  reason: null,
  checks: [],
  cause: null,
  cause_note: null,
  retried: false,
  can_retry: false,
  task_id: null,
  landed_sha: null,
  created_at: "2026-12-29T12:00:00Z",
  started_at: "2026-12-29T12:00:00Z",
  finished_at: "2026-12-29T12:03:44Z",
  ...over,
});

let page: Record<string, unknown>;
let landing: { on: boolean; missing: string[]; unmet: string[] };
let writes: [string, unknown][];
let refuse: boolean;

beforeEach(() => {
  writes = [];
  refuse = false;
  landing = { on: false, missing: [], unmet: [] };
  page = {
    mode: "shadow",
    base: "main",
    halt: null,
    active: [entry(4, { state: "waiting", verdict: null, finished_at: null, started_at: null })],
    items: [
      entry(3, {
        verdict: "failed",
        can_retry: true,
        checks: [{ name: "tests", exit_code: 2, duration_s: 134.7 }],
      }),
      entry(2),
    ],
    evidence: {
      verified: 2,
      verified_needed: 20,
      rejected: 1,
      without_cause: 1,
      caused_by_verifier: 0,
      infra_errors: 0,
      infra_window: 2,
      met: false,
    },
    total: 2,
    has_more: false,
    next_cursor: null,
    omitted: [],
  };
  mock.fetch.mockReset().mockImplementation(async (request: Request | string) => {
    if (typeof request === "string") {
      if (request.endsWith("/entries/3/logs/tests")) return new Response("<b>79 failed</b>");
      throw new Error(`Unexpected request: ${request}`);
    }
    const path = new URL(request.url).pathname;
    if (request.method === "GET" && path === "/api/projects/demo/merge-queue") return json(page);
    if (request.method === "GET" && path.endsWith("/merge-queue/landing")) return json(landing);
    if (refuse) return json({ detail: { code: "conflict", message: "has a newer entry" } }, 409);
    writes.push([
      `${request.method} ${path.split("/merge-queue/")[1]}`,
      request.method === "PUT" || path.endsWith("/landing")
        ? await request.json().catch(() => null)
        : null,
    ]);
    return json(entry(3));
  });
});
afterEach(cleanup);
afterAll(() => vi.unstubAllGlobals());

const mount = () =>
  render(
    <LiveProvider token={() => null} onUnauthorized={() => {}}>
      <MergeQueue project="demo" />
    </LiveProvider>,
  );
const row = async (n: number) =>
  within(await screen.findByRole("listitem", { name: `Pull request ${n}` }));

it("shows what the queue merged, and a halt until an admin resumes it", async () => {
  page.mode = "land";
  page.halt = {
    entry_id: 3,
    reason: "#3 was merged on another base than the one tested",
    halted_at: "2026-12-29T12:00:00Z",
  };
  page.items = [entry(3, { task_id: "t", landed_sha: "f".repeat(40) })];
  mount();
  expect((await row(3)).getByText("fffffffff")).toBeTruthy();
  const halted = within(screen.getByRole("region", { name: "Halted" }));
  expect(halted.getByText(/merged on another base/)).toBeTruthy();
  await userEvent.click(halted.getByRole("button", { name: "Resume merging" }));
  expect(writes.map(([what]) => what)).toEqual(["POST resume"]);
});

it("cancels a waiting entry and verifies a rejected one again", async () => {
  mount();
  await userEvent.click((await row(4)).getByRole("button", { name: "Cancel" }));
  await userEvent.click((await row(3)).getByRole("button", { name: "Verify again" }));
  expect(writes.map(([what]) => what)).toEqual(["POST entries/4/cancel", "POST entries/3/retry"]);
  expect((await row(2)).queryByRole("button")).toBeNull();
  refuse = true;
  await userEvent.click((await row(3)).getByRole("button", { name: "Verify again" }));
  expect((await row(3)).getByRole("alert").textContent).toContain("has a newer entry");
});

it("records the cause of a rejection", async () => {
  mount();
  const failed = await row(3);
  await userEvent.click(failed.getByRole("button", { name: "Record cause" }));
  await userEvent.selectOptions(failed.getByLabelText("Cause"), "The verifier");
  await userEvent.type(failed.getByLabelText("Note"), "no network");
  await userEvent.click(failed.getByRole("button", { name: "Save cause" }));
  expect(writes).toEqual([["PUT entries/3/cause", { cause: "verifier", note: "no network" }]]);
});

it("shows a log as text, never as markup", async () => {
  mount();
  const failed = await row(3);
  await userEvent.click(failed.getByRole("button", { name: "Show the log of tests" }));
  expect(await failed.findByText("<b>79 failed</b>")).toBeTruthy();
});

it("turns landing on only with nothing missing, and with a reason for what is unmet", async () => {
  landing = { on: false, missing: ["the credential proxy is off"], unmet: ["2 of 20 verified"] };
  mount();
  const card = within(await screen.findByRole("region", { name: "Landing" }));
  expect(card.getByText("the credential proxy is off")).toBeTruthy();
  expect(card.getByRole("button", { name: "Turn landing on" })).toHaveProperty("disabled", true);
  cleanup();

  landing.missing = [];
  mount();
  const ready = within(await screen.findByRole("region", { name: "Landing" }));
  const button = ready.getByRole("button", { name: "Turn landing on" }) as HTMLButtonElement;
  expect(button.disabled).toBe(true);
  await userEvent.type(ready.getByLabelText(/Reason/), "Known-bad ones were rejected");
  landing = { on: true, missing: [], unmet: [] };
  await userEvent.click(button);
  await userEvent.click(await ready.findByRole("button", { name: "Back to shadow" }));
  expect(writes).toEqual([
    ["POST landing", { reason: "Known-bad ones were rejected" }],
    ["DELETE landing", null],
  ]);
});
