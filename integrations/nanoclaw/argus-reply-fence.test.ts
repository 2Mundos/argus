/**
 * Reply fencing: output of an earlier task must never apply to the task claimed next.
 *
 * Incident: task A asked for assistance, the same worker claimed unrelated task B, and A's
 * delayed `COMPLETE:` (with A's checklist ids) was posted as B's result because `deliver`
 * judged every reply against whatever was claimed at that moment. Each attempt now runs on
 * its own thread (`argus:<task>:<attempt>`), and only replies on the claim's thread count.
 * These tests replay that sequence against the real channel with a scripted Argus; no live
 * task is touched.
 */
import fs from "node:fs";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it, vi } from "vitest";
import { log } from "../log.js";
import type { ChannelSetup } from "./adapter.js";
import {
  type ArgusConfig,
  type ArgusTask,
  createArgusAdapter,
  foreignChecklistIds,
  parseReply,
  readReplyEnvelope,
} from "./argus.js";
import { until } from "./argus-test-until.js";

const base: ArgusTask = JSON.parse(
  fs.readFileSync(
    fileURLToPath(new URL("./fixtures/continuation/ca2-resume.json", import.meta.url)),
    "utf8",
  ),
);

function mk(id: string, itemId: string): ArgusTask {
  return {
    ...base,
    id,
    attempt: 1,
    title: `work of ${id}`,
    continuation: {
      ...base.continuation!,
      artifacts: [],
      wip: null,
      interruption: null,
      checklist: [{ id: itemId, text: `criterion of ${id}`, status: "pending", evidence: null }],
      pending: [itemId],
    },
  };
}

const A = mk("task-a", "ac-a1");
const B = mk("task-b", "ac-b1");

type Call = { path: string; body: any };

function fakeArgus(
  queue: ArgusTask[],
  opts: { rejectHeartbeatFor?: () => string | null; routes?: Record<string, () => Response> } = {},
) {
  const calls: Call[] = [];
  const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status });
  const fetchImpl = (async (url: string, init: RequestInit) => {
    const path = new URL(url).pathname.replace(/^\/api/, "");
    // Artifact uploads send raw bytes, not JSON.
    const isBytes = path.endsWith("/artifacts") && init.method === "POST";
    const body = !isBytes && init.body ? JSON.parse(init.body as string) : undefined;
    calls.push({ path, body });
    if (opts.routes?.[path]) return opts.routes[path]!();
    if (path === "/agents/register")
      return json(201, { token: "t", agent: { id: "ag" }, heartbeat_interval_s: 1 });
    if (path === "/agents/me/heartbeat") {
      const lost = opts.rejectHeartbeatFor?.();
      return json(200, {
        state: "active",
        renewed: [],
        rejected: lost ? [{ task_id: lost }] : [],
      });
    }
    if (path === "/agents/me/leave") return json(200, {});
    if (path === "/tasks/claim") {
      const next = queue.shift();
      if (next) return json(200, next);
      return new Promise<Response>((_, reject) =>
        init.signal?.addEventListener("abort", () =>
          reject(new DOMException("aborted", "AbortError")),
        ),
      );
    }
    if (/\/artifacts/.test(path)) return json(201, { id: "art-1" });
    return json(200, {});
  }) as unknown as typeof fetch;
  return { calls, fetchImpl };
}

function harness(fake: ReturnType<typeof fakeArgus>, over: Partial<ArgusConfig> = {}) {
  const inbound: any[] = [];
  // The attempt's thread: replies go back on it, as the session's do.
  let thread: string | null = null;
  const setup = {
    onInbound: vi.fn(async (_p: string, t: string | null, m: any) => {
      thread = t;
      inbound.push(m);
    }),
    onInboundEvent: vi.fn(),
    onMetadata: vi.fn(),
    onAction: vi.fn(),
  } as unknown as ChannelSetup;
  const adapter = createArgusAdapter({
    url: "http://argus.test",
    bootstrapToken: "boot",
    capabilities: ["python"],
    name: "worker",
    fetch: fake.fetchImpl,
    claimWaitS: 1,
    observe: async () => ({ artifacts: [] }),
    progressIntervalMs: 0,
    ...over,
  });
  return { adapter, setup, inbound, thread: () => thread };
}

const live: Array<{ teardown: () => Promise<void> }> = [];
afterEach(async () => {
  for (const a of live.splice(0)) await a.teardown();
});

const reply = (text: string, extra: Record<string, unknown> = {}) =>
  ({ kind: "chat", content: { text }, ...extra }) as any;
const paths = (f: ReturnType<typeof fakeArgus>) => f.calls.map((c) => c.path);
/** What would change B's record from a leaked reply: task writes except the claim's own
 * preflight observation and model-trace lifecycle posts (phase 2 harness reports). */
const writesTo = (f: ReturnType<typeof fakeArgus>, id: string) =>
  paths(f).filter(
    (p) => p.startsWith(`/tasks/${id}/`) && !p.endsWith("/observations") && !p.endsWith("/models"),
  );
/** Where A's session sends its late output. */
const A_THREAD = "argus:task-a:1";
const staleResult = JSON.stringify({
  summary: "PR101 reconciliation prepared",
  checklist: [{ id: "ac-a1", status: "done", evidence: "PR 101 head 1565536" }],
});

/** A asks for assistance, the worker is given B; returns once B has been injected. */
async function switchToB(over: Partial<ArgusConfig> = {}) {
  const fake = fakeArgus([A, B]);
  const h = harness(fake, over);
  live.push(h.adapter);
  await h.adapter.setup(h.setup);
  await until(() => h.inbound.length === 1);
  await h.adapter.deliver("local", h.thread(), reply("ASSIST: prometheus_client: not installed"));
  expect(paths(fake)).toContain("/tasks/task-a/ask");
  await until(() => h.inbound.some((m) => m.id === "argus-task-b-1"));
  return { fake, h };
}

describe("a delayed result of task A after task B was claimed", () => {
  it("is not applied to B (the incident sequence)", async () => {
    const { fake, h } = await switchToB();
    expect(h.thread()).toBe("argus:task-b:1");
    await h.adapter.deliver("local", A_THREAD, reply(`COMPLETE: ${staleResult}`));
    expect(writesTo(fake, "task-b")).toEqual([]);
    // Nothing completed A either: its claim had ended with the question.
    expect(paths(fake)).not.toContain("/tasks/task-a/complete");
    // B's session is not bothered: the last message it got is its task.
    expect(h.inbound.at(-1).id).toBe("argus-task-b-1");
  });

  it("is not applied to B when it names A explicitly", async () => {
    const { fake, h } = await switchToB();
    await h.adapter.deliver("local", A_THREAD, reply(`COMPLETE on task-a: ${staleResult}`));
    expect(writesTo(fake, "task-b")).toEqual([]);
    expect(paths(fake)).not.toContain("/tasks/task-a/complete");
  });

  it("does not leak progress, failure or questions of A into B either", async () => {
    const { fake, h } = await switchToB();
    for (const text of [
      "Still preparing the PR 101 branch",
      "FAIL: could not push",
      "ASK: which base branch?",
      "ASSIST: bridge: fetch failed",
      "PROGRESS on task-a: 90%",
    ])
      await h.adapter.deliver("local", A_THREAD, reply(text));
    expect(writesTo(fake, "task-b")).toEqual([]);
  });

  it("drops a reply from the old shared session or another attempt of B", async () => {
    const { fake, h } = await switchToB();
    for (const thread of [null, "argus:task-b:2", "argus:task-b"])
      await h.adapter.deliver("local", thread, reply(`COMPLETE on task-b: ${staleResult}`));
    expect(writesTo(fake, "task-b")).toEqual([]);
  });
});

describe("B's own replies after the switch", () => {
  it("complete B when scoped to it, with B's checklist ids", async () => {
    const { fake, h } = await switchToB();
    const own = JSON.stringify({
      summary: "B done",
      checklist: [{ id: "ac-b1", status: "done", evidence: "receipt" }],
    });
    await h.adapter.deliver("local", h.thread(), reply(`COMPLETE on task-b: ${own}`));
    const done = fake.calls.find((c) => c.path === "/tasks/task-b/complete")!;
    expect(done.body).toMatchObject({
      attempt: 1,
      result: { summary: "B done", checklist: [{ id: "ac-b1" }] },
    });
  });

  it("send progress when scoped to B", async () => {
    const { fake, h } = await switchToB();
    await h.adapter.deliver("local", h.thread(), reply("PROGRESS on task-b: checking the ledger"));
    await until(() => paths(fake).includes("/tasks/task-b/progress"));
    expect(fake.calls.find((c) => c.path === "/tasks/task-b/progress")!.body.message).toBe(
      "checking the ledger",
    );
  });

  it("are rejected when scoped to B but carrying A's checklist ids", async () => {
    const { fake, h } = await switchToB();
    await h.adapter.deliver("local", h.thread(), reply(`COMPLETE on task-b: ${staleResult}`));
    expect(paths(fake)).not.toContain("/tasks/task-b/complete");
    expect(h.inbound.at(-1).content.text).toContain("ac-a1 do not belong to task task-b");
    // The claim is intact: a corrected completion goes through.
    await h.adapter.deliver(
      "local",
      h.thread(),
      reply(
        `COMPLETE on task-b: ${JSON.stringify({ summary: "ok", checklist: [{ id: "ac-b1", status: "done", evidence: "e" }] })}`,
      ),
    );
    expect(paths(fake)).toContain("/tasks/task-b/complete");
  });

  it("the server's checklist_mismatch does not fail the attempt", async () => {
    const fake = fakeArgus([A], {
      routes: {
        "/tasks/task-a/complete": () =>
          new Response(
            JSON.stringify({ detail: { code: "checklist_mismatch", message: "not yours" } }),
            { status: 422 },
          ),
      },
    });
    const h = harness(fake);
    live.push(h.adapter);
    await h.adapter.setup(h.setup);
    await until(() => h.inbound.length === 1);
    await h.adapter.deliver(
      "local",
      h.thread(),
      reply(
        'COMPLETE: {"summary":"x","checklist":[{"id":"ac-a1","status":"done","evidence":"e"}]}',
      ),
    );
    expect(paths(fake)).toContain("/tasks/task-a/complete");
    expect(paths(fake)).not.toContain("/tasks/task-a/fail");
  });
});

describe("a rejected COMPLETE nudges the worker", () => {
  async function rejected(code: string) {
    const fake = fakeArgus([A], {
      routes: {
        "/tasks/task-a/complete": () =>
          new Response(JSON.stringify({ detail: { code, message: "refused" } }), { status: 422 }),
      },
    });
    const h = harness(fake);
    live.push(h.adapter);
    await h.adapter.setup(h.setup);
    await until(() => h.inbound.length === 1);
    await h.adapter.deliver(
      "local",
      h.thread(),
      reply(
        'COMPLETE: {"summary":"x","checklist":[{"id":"ac-a1","status":"done","evidence":"e"}]}',
      ),
    );
    expect(paths(fake)).not.toContain("/tasks/task-a/fail");
    return h.inbound.at(-1).content.text as string;
  }

  it("acceptance_unmet names the open ids and the checklist shape", async () => {
    const text = await rejected("acceptance_unmet");
    expect(text).toContain("[Argus] Your COMPLETE was rejected: refused.");
    expect(text).toContain("ac-a1");
    expect(text).toContain("checklist: [{id, status, evidence}]");
    expect(text).toContain("same attempt");
  });

  it("checklist_mismatch keeps its wording", async () => {
    expect(await rejected("checklist_mismatch")).toBe(
      "[Argus] Your COMPLETE was rejected: refused. Report only the checklist ids of this task.",
    );
  });
});

describe("a COMPLETE that a domain 422 validation_failed refuses", () => {
  const field = "findings/0: 'description' is a required property";
  async function rejectedWith(message: string, details: string[]) {
    const fake = fakeArgus([A], {
      routes: {
        "/tasks/task-a/complete": () =>
          new Response(
            JSON.stringify({ detail: { code: "validation_failed", message, details } }),
            { status: 422 },
          ),
      },
    });
    const h = harness(fake);
    live.push(h.adapter);
    await h.adapter.setup(h.setup);
    await until(() => h.inbound.length === 1);
    return { fake, h };
  }
  const schemaRejected = () =>
    rejectedWith("result.data does not match its kind's schema", [field]);

  it("shows the worker the fields, keeps the result, and allows one corrected delivery", async () => {
    const { fake, h } = await schemaRejected();
    await h.adapter.deliver(
      "local",
      h.thread(),
      reply(
        'COMPLETE: {"summary":"verdict","checklist":[{"id":"ac-a1","status":"done","evidence":"e"}]}',
      ),
    );
    const nudge = h.inbound.at(-1).content.text as string;
    expect(nudge).toContain(field);
    expect(nudge).toContain("artifact art-1");
    expect(paths(fake)).toContain("/tasks/task-a/artifacts");
    expect(paths(fake)).not.toContain("/tasks/task-a/fail");
  });

  it("retries a different domain 422 that carries details too, not only a schema one", async () => {
    // `check_findings` (a repeated finding id) and `_check_artifacts` (an artifact the
    // reply lists but never uploaded) are domain 422s with `detail.details` as well.
    const missing = "art-9";
    const { fake, h } = await rejectedWith(
      "result lists artifacts that were not uploaded for this task",
      [missing],
    );
    await h.adapter.deliver(
      "local",
      h.thread(),
      reply(
        'COMPLETE: {"summary":"verdict","checklist":[{"id":"ac-a1","status":"done","evidence":"e"}]}',
      ),
    );
    const nudge = h.inbound.at(-1).content.text as string;
    expect(nudge).toContain(missing);
    expect(nudge).toContain("artifact art-1");
    expect(paths(fake)).not.toContain("/tasks/task-a/fail");
  });

  it("fails the attempt with the details when the second delivery is rejected too", async () => {
    const { fake, h } = await schemaRejected();
    await h.adapter.deliver(
      "local",
      h.thread(),
      reply(
        'COMPLETE: {"summary":"verdict","checklist":[{"id":"ac-a1","status":"done","evidence":"e"}]}',
      ),
    );
    await h.adapter.deliver(
      "local",
      h.thread(),
      reply(
        'COMPLETE: {"summary":"verdict","checklist":[{"id":"ac-a1","status":"done","evidence":"e"}]}',
      ),
    );
    const fail = fake.calls.find((c) => c.path === "/tasks/task-a/fail")!;
    expect(fail.body.reason).toBe("channel_error");
    expect(fail.body.details).toEqual([field]);
  });
});

describe("a task switch by release", () => {
  it("fences the next claim after Argus ended the previous one", async () => {
    let lost: string | null = null;
    const fake = fakeArgus([A, B], { rejectHeartbeatFor: () => lost });
    const h = harness(fake);
    live.push(h.adapter);
    await h.adapter.setup(h.setup);
    await until(() => h.inbound.length === 1);
    lost = "task-a"; // heartbeat: A's lease is gone
    await until(() => h.inbound.some((m) => m.id === "argus-task-b-1"), 5000);
    lost = null;
    await h.adapter.deliver("local", A_THREAD, reply(`COMPLETE: ${staleResult}`));
    expect(writesTo(fake, "task-b")).toEqual([]);
  }, 10_000);
});

describe("normal continuation of one task", () => {
  it("accepts unscoped replies on the attempt's thread", async () => {
    const fake = fakeArgus([A]);
    const h = harness(fake);
    live.push(h.adapter);
    await h.adapter.setup(h.setup);
    await until(() => h.inbound.length === 1);
    await h.adapter.deliver("local", h.thread(), reply("working on it"));
    await until(() => paths(fake).includes("/tasks/task-a/progress"));
    await h.adapter.deliver("local", h.thread(), reply(`COMPLETE: ${staleResult}`));
    expect(paths(fake)).toContain("/tasks/task-a/complete");
  });

  it("asks no later task to scope its replies", async () => {
    const { fake, h } = await switchToB();
    const text = h.inbound.find((m) => m.id === "argus-task-b-1").content.text as string;
    expect(text).not.toContain("COMPLETE on task-b:");
    await h.adapter.deliver("local", h.thread(), reply("ASK: which ledger?"));
    expect(fake.calls.find((c) => c.path === "/tasks/task-b/ask")!.body.question).toBe(
      "which ledger?",
    );
  });
});

describe("parseReply and foreignChecklistIds", () => {
  it("parses PROGRESS as a scoped progress note only for the claimed id", () => {
    expect(parseReply("PROGRESS on task-b: 50%", "task-b")).toEqual({
      kind: "progress",
      text: "50%",
    });
    expect(parseReply("PROGRESS on task-a: 50%", "task-b").text).toBe("PROGRESS on task-a: 50%");
  });
  it("flags checklist ids the claim does not hold", () => {
    expect(foreignChecklistIds(B, [{ id: "ac-a1", status: "done" }])).toEqual(["ac-a1"]);
    expect(foreignChecklistIds(B, [{ id: "ac-b1", status: "done" }])).toEqual([]);
    expect(foreignChecklistIds({ continuation: null }, [{ id: "x", status: "done" }])).toEqual([]);
  });
});

describe('the NanoClaw <message to="argus"> envelope', () => {
  const env = (inner: string, to = "argus") => `<message to="${to}">${inner}</message>`;
  const own = JSON.stringify({
    summary: "done",
    checklist: [{ id: "ac-a1", status: "done", evidence: "receipt" }],
  });
  async function claimed() {
    const fake = fakeArgus([A]);
    const h = harness(fake);
    live.push(h.adapter);
    await h.adapter.setup(h.setup);
    await until(() => h.inbound.length === 1);
    return { fake, h };
  }
  const completion = (f: ReturnType<typeof fakeArgus>) =>
    f.calls.find((c) => c.path === "/tasks/task-a/complete")?.body;

  it("completes exactly like the bare form, summary and checklist intact", async () => {
    const bare = await claimed();
    await bare.h.adapter.deliver("local", bare.h.thread(), reply(`COMPLETE: ${own}`));
    await bare.h.adapter.teardown();
    const wrapped = await claimed();
    await wrapped.h.adapter.deliver(
      "local",
      wrapped.h.thread(),
      reply(`\n ${env(`COMPLETE: ${own}`)}\n`),
    );
    expect(completion(wrapped.fake)).toEqual(completion(bare.fake));
    expect(completion(wrapped.fake)).toMatchObject({
      attempt: 1,
      result: { summary: "done", checklist: [{ id: "ac-a1", status: "done" }] },
    });
  });

  it("rejects foreign checklist ids inside the envelope", async () => {
    const { fake, h } = await claimed();
    const foreign = JSON.stringify({
      summary: "x",
      checklist: [{ id: "ac-b1", status: "done", evidence: "e" }],
    });
    await h.adapter.deliver("local", h.thread(), reply(env(`COMPLETE: ${foreign}`)));
    expect(completion(fake)).toBeUndefined();
    expect(h.inbound.at(-1).content.text).toContain("ac-b1 do not belong to task task-a");
  });

  it("does not complete from stale threads or another task's scoped form", async () => {
    const { fake, h } = await claimed();
    await h.adapter.deliver("local", "argus:task-a:2", reply(env(`COMPLETE: ${own}`)));
    await h.adapter.deliver("local", h.thread(), reply(env(`COMPLETE on task-b: ${own}`)));
    expect(completion(fake)).toBeUndefined();
  });

  it.each([
    ["another recipient", env(`COMPLETE: ${own}`, "main"), "other_recipient"],
    ["an unclosed body", `<message to="argus">COMPLETE: ${own}`, "malformed_envelope"],
    ["text outside", `${env(`COMPLETE: ${own}`)} thanks`, "malformed_envelope"],
    [
      "an extra attribute",
      `<message to="argus" id="1">COMPLETE: ${own}</message>`,
      "malformed_envelope",
    ],
    ["single quotes", `<message to='argus'>COMPLETE: ${own}</message>`, "other_recipient"],
    ["a nested envelope", env(env(`COMPLETE: ${own}`)), "nested_envelope"],
  ])(
    "answers %s with a correction and a diagnostic, and completes nothing",
    async (_n, text, reason) => {
      const { fake, h } = await claimed();
      const warn = vi.spyOn(log, "warn");
      try {
        await h.adapter.deliver("local", h.thread(), reply(text));
        expect(completion(fake)).toBeUndefined();
        expect(paths(fake)).not.toContain("/tasks/task-a/progress");
        expect(h.inbound.at(-1).content.text).toContain("[Argus] Your reply was not recognized");
        const call = warn.mock.calls.find((c) => /did not recognize/.test(String(c[0])));
        expect(call?.[1]).toMatchObject({ task: "task-a", attempt: 1, reason });
        expect(JSON.stringify(call?.[1])).not.toContain("summary");
      } finally {
        warn.mockRestore();
      }
    },
  );

  it("leaves quoted examples and plain mentions as progress", () => {
    for (const text of [
      `Example:\n\`\`\`\n${env("COMPLETE: {}")}\n\`\`\``,
      `> ${env("COMPLETE: {}")}`,
      `I will send ${env("COMPLETE: {}")} later`,
      '<message to="main">status update, nothing to report</message>',
      "COMPLETE soon, still working",
    ])
      expect(readReplyEnvelope(text).kind).toBe("plain");
    expect(readReplyEnvelope(env("COMPLETE: {}"))).toEqual({
      kind: "unwrapped",
      text: "COMPLETE: {}",
    });
  });
});
