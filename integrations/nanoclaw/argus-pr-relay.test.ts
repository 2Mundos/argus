/**
 * Channel-level PR relay (argus.ts relayPullRequests): the adapter against a fake Argus
 * API and OneCLI gateway, no network, no model.
 */
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, expect, it, vi } from "vitest";
import type { ChannelSetup } from "./adapter.js";
import { createArgusAdapter } from "./argus.js";
import { type AccountLease, OneCliClient } from "./argus-accounts.js";
import { until } from "./argus-test-until.js";

// NanoClaw's own database and container runtime are not under test.
vi.mock("../db/messaging-groups.js", () => ({
  getMessagingGroupByPlatform: async () => ({ id: "mg-1" }),
  getMessagingGroupAgents: async () => [{ agent_group_id: "group-1" }],
}));
vi.mock("../db/agent-groups.js", () => ({
  getAgentGroup: async (id: string) => ({ id, name: "argus worker", folder: "argus-worker" }),
}));
vi.mock("../db/sessions.js", () => ({
  getSessionsByAgentGroup: async () => [],
  findSessionForAgent: async () => undefined,
  updateSession: async () => undefined,
}));
vi.mock("./argus-local-forward.js", () => ({ syncLocalStrataForward: async () => undefined }));

const tmp: string[] = [];
afterEach(() => {
  for (const d of tmp.splice(0)) rmSync(d, { recursive: true, force: true });
});
const tempDir = () => {
  const d = mkdtempSync(path.join(os.tmpdir(), "argus-pr-relay-"));
  tmp.push(d);
  return d;
};

/** A queued repository lease as the forge credential route answers it. */
function forgeAnswer(l: any) {
  return {
    kind: "forge",
    integration_id: l.account_id ?? l.lease_id,
    name: l.name ?? "forge",
    provider: l.provider,
    host: "forge.test",
    username: l.credential?.username ?? null,
    access: "read_write",
    token: l.credential?.token ?? l.credential?.access_token,
    secret_version: 1,
    config_version: 1,
  };
}
// -- end to end: the adapter against a fake Argus API and OneCLI gateway --------------

type Call = { method: string; path: string; body: any };
const REPO_ID = "5e1f0c2a-7b3d-4e8f-9a6b-1c2d3e4f5a6b";
const REPOSITORY = "https://git.example.test/org/repo";
const PR = `${REPOSITORY}/pulls/7`;

const lease = (name: string, over: Partial<AccountLease> = {}): AccountLease => ({
  lease_id: `l-${name}`,
  account_id: `a-${name}`,
  name,
  provider: "anthropic",
  kind: "api_key",
  credential: { api_key: "dummy-key" },
  ...over,
});
const executorLease = () => lease("claude-2", { role: "executor" });
const repoLease = () =>
  lease("repo", {
    provider: "gitea",
    role: "repository",
    credential: { username: "service-user", token: "dummy-gitea-token" },
  });

const claim = (over: object = {}) => ({
  id: REPO_ID,
  title: "Fix the parser",
  spec: "Do it.",
  project: "global",
  required_capabilities: ["repository:write"],
  attempt: 1,
  acceptance: [],
  knowledge_refs: [],
  ...over,
});

/** Argus and OneCLI in one fetch. `progress` and `heartbeat` answers can change mid-run. */
function world(opts: { leases: AccountLease[]; task: object }) {
  const calls: Call[] = [];
  const leases = [...opts.leases];
  let task: object | undefined = opts.task;
  const state = { rejectHeartbeat: false, progressStatus: 200, refuseComplete: 0 };
  const agents: any[] = [];
  const secrets: any[] = [];
  const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status });
  const fetchImpl = (async (url: string, init: RequestInit) => {
    const u = new URL(url);
    // Artifact uploads are bytes, everything else JSON.
    const body = typeof init.body === "string" ? JSON.parse(init.body) : undefined;
    const method = init.method ?? "GET";
    const p = u.pathname.replace(/^\/api/, "");
    if (u.hostname === "127.0.0.1") {
      if (method === "GET" && p === "/agents") return json(200, agents);
      if (method === "GET" && p === "/secrets") return json(200, secrets);
      if (method === "POST" && p === "/agents") {
        const a = { id: `ag-${agents.length}`, secretMode: "all", secrets: [], ...body };
        agents.push(a);
        return json(200, a);
      }
      if (method === "POST" && p === "/secrets") {
        const s = { id: `sec-${secrets.length}`, ...body };
        secrets.push(s);
        return json(200, s);
      }
      let m = /^\/agents\/([^/]+)\/secrets$/.exec(p);
      if (m && method === "GET")
        return json(200, agents.find((a) => a.id === m![1])?.secrets ?? []);
      if (m && method === "PUT") {
        agents.find((a) => a.id === m![1])!.secrets = body.secretIds;
        return json(200, { success: true });
      }
      m = /^\/agents\/([^/]+)\/secret-mode$/.exec(p);
      if (m && method === "PATCH") {
        agents.find((a) => a.id === m![1])!.secretMode = body.mode;
        return json(200, { success: true });
      }
      m = /^\/secrets\/([^/]+)$/.exec(p);
      if (m && method === "PATCH") {
        Object.assign(
          secrets.find((s) => s.id === m![1]),
          body,
        );
        return json(200, { success: true });
      }
      return json(404, { error: "unknown" });
    }
    calls.push({ method, path: p, body });
    if (p === "/agents/register")
      return json(201, { token: "t", agent: { id: "ag" }, heartbeat_interval_s: 1 });
    if (p === "/agents/me/heartbeat")
      return json(200, {
        state: "active",
        renewed: [],
        rejected: state.rejectHeartbeat
          ? [{ task_id: REPO_ID, attempt: 1, code: "not_claimed" }]
          : [],
      });
    if (/^\/tasks\/[^/]+\/repository\/credential$/.test(p)) {
      const i = leases.findIndex((l) => l.role === "repository");
      if (i < 0) return json(409, { detail: { code: "forge_missing", message: "none" } });
      return json(200, forgeAnswer(leases.splice(i, 1)[0]));
    }
    if (p === "/accounts/lease") {
      const role = body?.role ?? "engine";
      const i = leases.findIndex((l) => (l.role ?? "engine") === role);
      if (i < 0) return json(409, { detail: { code: "no_account", message: "no usable account" } });
      return json(200, leases.splice(i, 1)[0]);
    }
    if (p === "/tasks/claim") {
      const t = task;
      task = undefined;
      if (t) return json(200, t);
      return new Promise<Response>((_, reject) =>
        init.signal?.addEventListener("abort", () =>
          reject(new DOMException("aborted", "AbortError")),
        ),
      );
    }
    if (p === `/tasks/${REPO_ID}/artifacts` && method === "POST")
      return json(201, { id: `art-${calls.length}` });
    if (p === `/tasks/${REPO_ID}/progress` && state.progressStatus !== 200)
      return json(state.progressStatus, {
        detail: { code: "stale_attempt", message: "the attempt is no longer current" },
      });
    if (p === `/tasks/${REPO_ID}/complete` && state.refuseComplete > 0) {
      state.refuseComplete -= 1;
      return json(422, {
        detail: { code: "deliverable_missing", message: "deliverable pr_merged is not met" },
      });
    }
    return json(200, {});
  }) as unknown as typeof fetch;
  return { calls, fetchImpl, state };
}


const live: Array<{ teardown: () => Promise<void> }> = [];
afterEach(async () => {
  for (const a of live.splice(0)) await a.teardown();
});

/** One claim on the default (delegated) path. */
async function run() {
  const w = world({ leases: [lease("claude-1"), executorLease(), repoLease()], task: claim() });
  const recycleRuntime = vi.fn(async () => undefined);
  const inbound: any[] = [];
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
  const groupDir = tempDir();
  const adapter = createArgusAdapter({
    url: "http://argus.test",
    bootstrapToken: "boot",
    capabilities: [],
    name: "w",
    fetch: w.fetchImpl,
    claimWaitS: 1,
    heartbeatMs: 50,
    probeRepository: async () => {},
    workspaceRoot: async () => groupDir,
    // A claude lease must see the guard hook in the session's image, not on this host
    // (argus-guard.ts): the stub image carries the shipped managed settings.
    sessionImage: async () => "argus-nanoclaw-agent:test",
    readImageFile: async (image, file) => {
      expect([image, file]).toEqual([
        "argus-nanoclaw-agent:test",
        "/etc/claude-code/managed-settings.json",
      ]);
      return readFileSync(
        new URL("./engines/claude-managed-settings.json", import.meta.url),
        "utf8",
      );
    },
    accounts: {
      models: true,
      onecli: new OneCliClient("http://127.0.0.1:10254", w.fetchImpl),
      resolveTarget: async () => ({ identifier: "ag-group-1", name: "Worker" }),
      repositories: { global: REPOSITORY },
      recycleRuntime,
    },
  });
  live.push(adapter);
  await adapter.setup(setup);
  await until(() => inbound.length > 0, 8000, "the task prompt");
  const say = (text: string) =>
    adapter.deliver("local", thread, { kind: "chat", content: { text } } as never);
  const posts = (suffix: string) => w.calls.filter((c) => c.path === `/tasks/${REPO_ID}${suffix}`);
  return { w, say, posts, recycleRuntime };
}

it("relays a PR URL named in a reply as pr_opened, once per attempt", async () => {
  const r = await run();
  await r.say(`PROGRESS: pushed and opened ${PR}`);
  await r.say(`COMPLETE: done, ${PR}`);
  await until(() => r.posts("/complete").length > 0, 8000, "complete");
  const prOpened = r.posts("/progress").filter((c) => c.body.kind === "pr_opened");
  expect(prOpened.map((c) => c.body)).toEqual([
    {
      attempt: 1,
      message: `Pull request opened: ${PR}`,
      kind: "pr_opened",
      data: { number: 7, url: PR },
    },
  ]);
});

it("a PR named again after a deliverable_missing refusal is reported again", async () => {
  // Task da371c5d: Argus did not take the first pr_opened, so the refusal tells the
  // worker to name the PR again; a channel that remembered it as relayed sent nothing.
  const r = await run();
  r.w.state.refuseComplete = 1;
  await r.say(`COMPLETE: done, ${PR}`);
  await until(() => r.posts("/complete").length > 0, 8000, "the refused complete");
  await r.say(`COMPLETE: done, ${PR}`);
  await until(() => r.posts("/complete").length > 1, 8000, "the second complete");
  const prOpened = r.posts("/progress").filter((c) => c.body.kind === "pr_opened");
  expect(prOpened.map((c) => c.body.data)).toEqual([
    { number: 7, url: PR },
    { number: 7, url: PR },
  ]);
});

it("a stale lease on pr_opened abandons the attempt and drops what follows", async () => {
  const r = await run();
  r.w.state.progressStatus = 409;
  await r.say(`PROGRESS: opened ${PR}`);
  await until(() => r.recycleRuntime.mock.calls.length > 0, 8000, "the session stops");
  await r.say("COMPLETE: done");
  await r.say("FAIL: broke");
  expect(r.posts("/complete")).toHaveLength(0);
  expect(r.posts("/fail")).toHaveLength(0);
});
