// Acceptance run of an INSTALLED NanoClaw Codex provider consuming a session's integration
// MCP servers (docs/specs/integrations.spec.md 3.6, Verification boundary): the provider's
// own config renderer, app-server spawn and turn, against a dummy local Responses provider
// that asks for one MCP tool call. The MCP servers are the session config the channel wrote
// (its grant URLs on the Argus broker), so the call goes Codex -> broker -> upstream.
// Run (apps/api/tests/test_integration_mcp_e2e.py does, with the session's proxy env):
//   bun tests/e2e/installed-codex-mcp-e2e.ts <runner-root> <session-mcp.json> <tool> \
//     '<json arguments>' [--out receipt.json]
// <runner-root> is container/agent-runner of an installed NanoClaw, never the live /app.
// HTTP(S)_PROXY and NO_PROXY are the caller's: the run proves the session reaches the
// broker under them. No credentials (a dummy key for the local provider), temp HOME and
// CODEX_HOME. The receipt never holds a grant URL. Exit: 0 passed, 1 failed, 2 usage.
import { type ChildProcess, spawn, spawnSync } from "child_process";
import crypto from "crypto";
import fs from "fs";
import os from "os";
import path from "path";
import { createInterface } from "readline";
import { EXIT_FAILED, EXIT_PASSED, EXIT_USAGE, providerPath } from "./installed-provider-preflight";

const args = process.argv.slice(2);
const outIndex = args.indexOf("--out");
const outFile = outIndex >= 0 ? args[outIndex + 1] : undefined;
const positional = args.filter(
  (a, i) => !a.startsWith("--") && (outIndex < 0 || i !== outIndex + 1),
);
const [runnerRoot, sessionFile, tool, toolArgs] = positional;
if (!runnerRoot || !sessionFile || !tool || !toolArgs || (outIndex >= 0 && !outFile)) {
  console.error(
    "usage: installed-codex-mcp-e2e.ts <runner-root> <session-mcp.json> <tool> '<json args>' [--out receipt.json]",
  );
  process.exit(EXIT_USAGE);
}

interface ToolCall {
  server: string;
  tool: string;
  status: string | null;
  error: string | null;
  result: string | null;
}

interface Receipt {
  status: "passed" | "failed";
  reasons: string[];
  proof: "installed-client";
  provider: { path: string; sha256: string | null };
  runtime: { exe: string | null; version: string | null } | null;
  /** Server name -> transport and broker host:port; never the grant path. */
  servers: Record<string, { type: string; host: string }>;
  proxy: { httpsProxySet: boolean; noProxy: string[] };
  toolCalls: ToolCall[];
  turnStatus: string | null;
}

function sha256(file: string): string | null {
  try {
    return `sha256:${crypto.createHash("sha256").update(fs.readFileSync(file)).digest("hex")}`;
  } catch {
    return null;
  }
}

const realRoot = fs.existsSync(runnerRoot) ? fs.realpathSync(runnerRoot) : null;
const src = realRoot ? providerPath(realRoot) : null;
if (!src || !fs.existsSync(src)) {
  console.error(`${runnerRoot}: not an installed runner root with the Codex provider`);
  process.exit(EXIT_USAGE);
}
// The session's MCP config as the channel stored it: name -> { type, url }.
const servers = JSON.parse(fs.readFileSync(sessionFile, "utf8")) as Record<
  string,
  { type: "http" | "sse"; url: string }
>;
const grants = Object.values(servers).map((s) => s.url);
const redact = (text: string) => grants.reduce((t, g) => t.split(g).join("<grant>"), text);
const noProxy = (process.env.NO_PROXY ?? process.env.no_proxy ?? "").split(",").filter(Boolean);
const receipt: Receipt = {
  status: "failed",
  reasons: [],
  proof: "installed-client",
  provider: { path: src, sha256: sha256(src) },
  runtime: null,
  servers: Object.fromEntries(
    Object.entries(servers).map(([name, s]) => [name, { type: s.type, host: new URL(s.url).host }]),
  ),
  proxy: { httpsProxySet: Boolean(process.env.HTTPS_PROXY || process.env.https_proxy), noProxy },
  toolCalls: [],
  turnStatus: null,
};

function finish(): never {
  const json = redact(`${JSON.stringify(receipt, null, 2)}\n`);
  if (outFile) fs.writeFileSync(outFile, json);
  process.stdout.write(json);
  process.exit(receipt.status === "passed" ? EXIT_PASSED : EXIT_FAILED);
}

const [server] = Object.keys(servers);
const namespace = `mcp__${(server ?? "").replace(/[^A-Za-z0-9_]/g, "_")}`;
const root = fs.mkdtempSync(path.join(os.tmpdir(), "installed-codex-mcp-e2e-"));
const ws = path.join(root, "ws");
const codexHome = path.join(root, ".codex");
fs.mkdirSync(ws);
fs.mkdirSync(codexHome);

let mock: ChildProcess | undefined;
let app: unknown;
// `any`: the provider module and its notification frames are loaded from a path given at
// run time, so they have no static types (a throwaway acceptance script).
let codex: any;
try {
  if (!server) throw new Error("the session has no MCP server");
  mock = spawn(
    "python3",
    [
      path.join(import.meta.dir, "mock_responses_provider.py"),
      JSON.stringify([JSON.parse(toolArgs)]),
      "1",
      `${namespace}__${tool}`,
      "0",
    ],
    { stdio: ["ignore", "pipe", "ignore"] },
  );
  const port = await new Promise<string>((resolve, reject) => {
    mock?.on("exit", () => reject(new Error("mock provider exited")));
    createInterface({ input: mock?.stdout ?? process.stdin }).once("line", (l) =>
      resolve(l.replace(/^ready /, "")),
    );
  });
  codex = await import(src);
  // The provider's own rendering of the session's MCP servers, then the dummy provider.
  const toml = codex.renderCodexConfigToml(codex.buildCodexConfigPlan(servers, { model: "mock" }));
  fs.writeFileSync(
    path.join(codexHome, "config.toml"),
    `model_provider="mock"\n${toml}\n[model_providers.mock]\nname="mock"\nbase_url="http://127.0.0.1:${port}/v1"\nwire_api="responses"\n`,
  );
  fs.writeFileSync(path.join(codexHome, "auth.json"), '{"OPENAI_API_KEY":"dummy-local-provider"}');
  const hooksPath = path.join(codexHome, "hooks.json");
  fs.writeFileSync(
    hooksPath,
    codex.reconcileCodexHooksJson(
      "",
      { command: "true", legacyCommands: [], sources: ["startup"] },
      hooksPath,
      false,
    ),
  );
  Object.assign(process.env, { HOME: root, CODEX_HOME: codexHome });
  process.chdir(ws);

  // `codex` as the provider's child resolves it on PATH.
  const childPath = codex.buildCodexProcessEnv(process.env).PATH as string | undefined;
  const which = (cmd: string) =>
    spawnSync("sh", ["-c", cmd], {
      encoding: "utf8",
      env: { PATH: childPath ?? "" },
    }).stdout.trim();
  const selected = which("command -v codex");
  receipt.runtime = {
    exe: selected ? fs.realpathSync(selected) : null,
    version: (selected && which("codex --version")) || null,
  };
  const s = codex.spawnCodexAppServer();
  app = s;
  // The turn ends, or the app server does: no timer. Listen from the spawn on.
  const exited = new Promise<string>((r) =>
    s.process.once("exit", (code: number | null) => r(`app server exited ${code}`)),
  );
  let turnDone: (status: string) => void = () => {};
  const turnCompleted = new Promise<string>((r) => (turnDone = r));
  s.notificationHandlers.push((n: { method: string; params?: any }) => {
    const item = n.params?.item;
    if (n.method === "item/completed" && item?.type === "mcpToolCall") {
      const text = (item.result?.content ?? [])
        .map((c: { text?: string }) => c.text ?? "")
        .join("");
      receipt.toolCalls.push({
        server: String(item.server),
        tool: String(item.tool),
        status: item.status ?? null,
        error: item.error ? redact(JSON.stringify(item.error)) : null,
        result: text || null,
      });
    }
    if (n.method === "turn/completed") turnDone(String(n.params?.turn?.status ?? "completed"));
  });
  codex.attachCodexAutoApproval(s);
  await codex.initializeCodexAppServer(s);
  const threadId = await codex.startOrResumeCodexThread(s, undefined, { cwd: ws, model: "mock" });
  await codex.startCodexTurn(s, { threadId, inputText: "go", cwd: ws });
  receipt.turnStatus = await Promise.race([turnCompleted, exited]);
  const ok = receipt.toolCalls.find(
    (c) => c.server === server && c.tool === tool && c.status === "completed" && !c.error,
  );
  if (!ok) receipt.reasons.push(`no completed ${tool} call on ${server}`);
  if (receipt.turnStatus !== "completed") receipt.reasons.push(`turn ${receipt.turnStatus}`);
  receipt.status = receipt.reasons.length === 0 ? "passed" : "failed";
} catch (error) {
  receipt.reasons.push(redact((error as Error).message));
} finally {
  if (app && codex) codex.killCodexAppServer(app);
  mock?.kill();
  fs.rmSync(root, { recursive: true, force: true });
}
finish();
