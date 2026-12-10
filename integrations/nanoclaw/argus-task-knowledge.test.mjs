// `argus-task knowledge write` (task-helpers spec 3.11): the real CLI against the real host
// bridge (argus-knowledge-relay.ts) in a temp directory, with a fake store that keeps the pages.
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import {
  appendFileSync,
  chmodSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  symlinkSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, describe, it } from "node:test";
import { EXIT, main } from "../../packages/worker-tools/argus-task.mjs";

await import("./ts-resolve.mjs");
const {
  KNOWLEDGE_CAPABILITY,
  KNOWLEDGE_RECEIPTS_FILE,
  KNOWLEDGE_REQUESTS_FILE,
  KNOWLEDGE_SPOOL_DIR,
  KNOWLEDGE_STATUS_FILE,
  createKnowledgeRelay,
  parseKnowledgeRequest,
  resetKnowledgeSpool,
} = await import("./argus-knowledge-relay.ts");

const scratch = mkdtempSync(join(tmpdir(), "argus-knowledge-"));
after(() => rmSync(scratch, { recursive: true, force: true }));

const T0 = Date.parse("2026-12-10T10:00:00Z");
const sha = (data) => createHash("sha256").update(data).digest("hex");
const lines = (file) =>
  readFileSync(file, "utf8")
    .split("\n")
    .filter(Boolean)
    .map((l) => JSON.parse(l));

let count = 0;
/** A bridge directory, a workspace root, a relay for task t1 attempt 2 and a fake page store. */
async function bridge({ store, task = { id: "t1", attempt: 2 }, active = () => true } = {}) {
  const base = join(scratch, `b${count++}`);
  const dir = join(base, "agent");
  const root = join(base, "workspace");
  mkdirSync(dir, { recursive: true });
  mkdirSync(root);
  for (const f of [KNOWLEDGE_REQUESTS_FILE, KNOWLEDGE_RECEIPTS_FILE]) {
    writeFileSync(join(dir, f), "", { mode: 0o666 });
    chmodSync(join(dir, f), 0o666);
  }
  await resetKnowledgeSpool(dir);
  const pages = []; // what the API would hold
  const fake = async (req) => {
    pages.push(req);
    return {
      ok: true,
      status: "published",
      page_id: `pg${pages.length}`,
      proposal_id: null,
      revision: 1,
      project: req.project ?? "global",
      slug: req.title.toLowerCase().replace(/[^a-z0-9]+/g, "-"),
      title: req.title,
      bytes: req.bytes,
      sha256: req.sha256,
    };
  };
  const relay = createKnowledgeRelay({
    dir,
    task,
    active,
    store: store ?? fake,
    now: () => T0,
    warn: () => {},
  });
  await relay.open();
  const env = { ARGUS_TASK_LOG_FILE: join(dir, "argus-task.log"), ARGUS_TASK_ATTACH_ROOTS: root };
  return { dir, root, relay, pages, env };
}

/** Run the CLI; `host` simulates the channel's poll on every injected sleep tick. */
async function write(b, argv, { host = true, stdin, onSleep } = {}) {
  let t = T0;
  const out = [];
  const err = [];
  const code = await main(["knowledge", "write", ...argv], b.env, {
    now: () => t,
    cwd: b.root,
    readStdin: stdin === undefined ? undefined : () => stdin,
    sleep: async (ms) => {
      t += ms;
      if (host) await b.relay.poll();
      await onSleep?.(t);
    },
    stdout: { write: (s) => out.push(s) },
    stderr: { write: (s) => err.push(s) },
  });
  return {
    code,
    out: out.length ? JSON.parse(out.join("")) : null,
    err: err.length ? JSON.parse(err.join("")).error : null,
    waited: (t - T0) / 1000,
  };
}

const body = (b, name, data) => {
  const path = join(b.root, name);
  writeFileSync(path, data);
  return path;
};

describe("argus-task knowledge write: receipts", () => {
  it("prints a receipt only after the host wrote the page", async () => {
    const b = await bridge();
    const path = body(b, "page.md", "# Retries\n");
    const r = await write(b, [
      "--title",
      "Retry policy",
      "--summary",
      "How retries work",
      "--tag",
      "ops",
      "--tag",
      "retries",
      "--reason",
      "found while debugging",
      "--project",
      "argus",
      "--body-file",
      path,
    ]);
    assert.equal(r.code, EXIT.ok);
    assert.deepEqual(r.out, {
      stored: true,
      status: "published",
      task_id: "t1",
      attempt: 2,
      page_id: "pg1",
      proposal_id: null,
      revision: 1,
      project: "argus",
      slug: "retry-policy",
      title: "Retry policy",
      bytes: 10,
      sha256: sha("# Retries\n"),
      request_id: r.out.request_id,
    });
    assert.equal(b.pages.length, 1);
    assert.equal(b.pages[0].body, "# Retries\n");
    assert.equal(b.pages[0].summary, "How retries work");
    assert.deepEqual(b.pages[0].tags, ["ops", "retries"]);
    assert.equal(b.pages[0].reason, "found while debugging");
    assert.equal(b.pages[0].project, "argus");
  });

  it("takes the body from stdin and does not leave spool files behind", async () => {
    const b = await bridge();
    const r = await write(b, ["--title", "From stdin", "--body-stdin"], { stdin: "text\n" });
    assert.equal(r.code, EXIT.ok);
    assert.equal(b.pages[0].body, "text\n");
    assert.equal(b.pages[0].project, null);
    assert.deepEqual(readdirSync(join(b.dir, KNOWLEDGE_SPOOL_DIR)), []);
  });

  it("returns the existing receipt for the same request and queues nothing twice", async () => {
    const b = await bridge();
    const path = body(b, "p.md", "same");
    const first = await write(b, ["--title", "T", "--body-file", path]);
    const second = await write(b, ["--title", "T", "--body-file", path]);
    assert.equal(second.code, EXIT.ok);
    assert.equal(second.out.page_id, first.out.page_id);
    assert.equal(b.pages.length, 1);
    assert.equal(lines(join(b.dir, KNOWLEDGE_REQUESTS_FILE)).length, 1);
  });

  it("reports a proposal as proposed, with its own id and no page", async () => {
    const b = await bridge({
      store: async (req) => ({
        ok: true,
        status: "proposed",
        page_id: null,
        proposal_id: "pr1",
        revision: null,
        project: "global",
        slug: "t",
        title: req.title,
        bytes: req.bytes,
        sha256: req.sha256,
      }),
    });
    const r = await write(b, ["--title", "T", "--body-stdin"], { stdin: "x" });
    assert.equal(r.code, EXIT.ok);
    assert.equal(r.out.status, "proposed");
    assert.equal(r.out.proposal_id, "pr1");
    assert.equal(r.out.page_id, null);
    assert.match(r.out.note, /reviewer/);
  });

  it("exits 10 with no receipt while the host has not answered, then adopts the pending request", async () => {
    const b = await bridge();
    const path = body(b, "p.md", "later");
    const argv = ["--title", "T", "--body-file", path, "--max", "2"];
    const first = await write(b, argv, { host: false });
    assert.equal(first.code, EXIT.pending);
    assert.equal(first.out.stored, false);
    assert.equal(first.out.title, "T");
    const second = await write(b, argv);
    assert.equal(second.code, EXIT.ok);
    assert.equal(lines(join(b.dir, KNOWLEDGE_REQUESTS_FILE)).length, 1);
    assert.equal(b.pages.length, 1);
  });
});

describe("argus-task knowledge write: input", () => {
  it("refuses a missing title, no body, both bodies, and bad tags or project before any request", async () => {
    const b = await bridge();
    const path = body(b, "p.md", "x");
    for (const argv of [
      ["--body-file", path],
      ["--title", "T"],
      ["--title", "T", "--body-file", path, "--body-stdin"],
      ["--title", "T", "--body-file", path, "--tag", ""],
      ["--title", "T", "--body-file", path, "--tag", "x".repeat(65)],
      ["--title", "T", "--body-file", path, "--project", "Not A Slug"],
      ["--title", "x".repeat(201), "--body-file", path],
    ]) {
      const r = await write(b, argv, { stdin: "x" });
      assert.equal(r.code, EXIT.usage, argv.join(" "));
    }
    assert.equal(lines(join(b.dir, KNOWLEDGE_REQUESTS_FILE)).length, 0);
  });

  it("refuses an empty or over-limit body, a link and a file outside the roots", async () => {
    const b = await bridge();
    const empty = await write(b, ["--title", "T", "--body-stdin"], { stdin: "" });
    assert.equal(empty.code, EXIT.not_ready);
    assert.equal(empty.err.code, "empty_file");
    const big = await write(b, ["--title", "T", "--body-stdin"], { stdin: "x".repeat(200_001) });
    assert.equal(big.code, EXIT.not_ready);
    assert.equal(big.err.code, "too_large");
    const real = body(b, "real.md", "x");
    symlinkSync(real, join(b.root, "link.md"));
    const link = await write(b, ["--title", "T", "--body-file", join(b.root, "link.md")]);
    assert.equal(link.err.code, "symlink");
    const outside = join(scratch, "outside.md");
    writeFileSync(outside, "x");
    const out = await write(b, ["--title", "T", "--body-file", outside]);
    assert.equal(out.err.code, "outside_roots");
    assert.equal(lines(join(b.dir, KNOWLEDGE_REQUESTS_FILE)).length, 0);
    assert.equal(b.pages.length, 0);
  });

  it("refuses to send the bridge's own files", async () => {
    const b = await bridge();
    const r = await write(
      b,
      ["--title", "T", "--body-file", join(b.dir, KNOWLEDGE_RECEIPTS_FILE)],
      { stdin: "x" },
    );
    assert.notEqual(r.code, EXIT.ok);
    assert.equal(b.pages.length, 0);
  });

  it("fails as unsupported when the channel offers no knowledge capability", async () => {
    const b = await bridge();
    rmSync(join(b.dir, KNOWLEDGE_STATUS_FILE));
    const r = await write(b, ["--title", "T", "--body-stdin"], { stdin: "x" });
    assert.equal(r.code, EXIT.error);
    assert.equal(r.err.code, "prerequisite_missing");
    assert.equal(r.err.capability, KNOWLEDGE_CAPABILITY);
  });

  it("prints its help for `knowledge --help` and `knowledge write --help`", async () => {
    for (const argv of [
      ["knowledge", "--help"],
      ["knowledge", "write", "--help"],
    ]) {
      const out = [];
      const code = await main(argv, {}, { stdout: { write: (s) => out.push(s) } });
      assert.equal(code, EXIT.ok);
      assert.match(out.join(""), /argus-task knowledge write --title/);
    }
  });
});

describe("knowledge relay: what the host accepts", () => {
  const task = { id: "t1", attempt: 2 };
  const ids = { request_id: "a".repeat(32), nonce: "b".repeat(32) };
  const line = (over = {}) =>
    JSON.stringify({
      v: 1,
      type: "knowledge",
      ...ids,
      task_id: "t1",
      attempt: 2,
      title: "T",
      bytes: 3,
      sha256: sha("abc"),
      ...over,
    });

  it("parses a good request and refuses bad fields with a correlated refusal", () => {
    const good = parseKnowledgeRequest(line({ tags: ["a"], project: "argus" }), task);
    assert.equal(good.request.title, "T");
    assert.deepEqual(good.request.tags, ["a"]);
    for (const [over, code] of [
      [{ task_id: "other" }, "wrong_task"],
      [{ attempt: 1 }, "stale_attempt"],
      [{ v: 9 }, "unsupported_protocol"],
      [{ title: " " }, "invalid_request"],
      [{ title: "x".repeat(201) }, "invalid_request"],
      [{ summary: "x".repeat(501) }, "invalid_request"],
      [{ reason: "x".repeat(2001) }, "invalid_request"],
      [{ tags: "a" }, "invalid_request"],
      [{ tags: Array(21).fill("a") }, "invalid_request"],
      [{ tags: [""] }, "invalid_request"],
      [{ project: "../x" }, "invalid_request"],
      [{ bytes: 0 }, "invalid_request"],
      [{ bytes: 200_001 }, "too_large"],
      [{ sha256: "nope" }, "invalid_request"],
    ]) {
      const r = parseKnowledgeRequest(line(over), task);
      assert.equal(r.refusal?.code, code, JSON.stringify(over));
      assert.deepEqual(r.ids, ids);
    }
    assert.equal(parseKnowledgeRequest(line({ type: "attach" }), task), null);
    assert.equal(parseKnowledgeRequest("{torn", task), null);
  });

  it("answers a body that is not UTF-8, a swapped spool and a request for another attempt", async () => {
    const b = await bridge();
    const spool = join(b.dir, KNOWLEDGE_SPOOL_DIR);
    const send = (nonce, data, over = {}) => {
      writeFileSync(join(spool, nonce), data);
      appendFileSync(
        join(b.dir, KNOWLEDGE_REQUESTS_FILE),
        `${line({ request_id: nonce, nonce, bytes: data.length, sha256: sha(data), ...over })}\n`,
      );
    };
    send("1".repeat(32), Buffer.from([0xff, 0xfe, 0xfd]));
    send("2".repeat(32), Buffer.from("abc"), { sha256: sha("xyz") });
    send("3".repeat(32), Buffer.from("abc"), { attempt: 1 });
    await b.relay.poll();
    const receipts = lines(join(b.dir, KNOWLEDGE_RECEIPTS_FILE));
    assert.deepEqual(
      receipts.map((r) => r.error.code),
      ["invalid_request", "integrity_mismatch", "stale_attempt"],
    );
    assert.equal(b.pages.length, 0);
  });

  it("does not use up the allowance on a retryable failure, and stops at the cap otherwise", async () => {
    let fail = true;
    const b = await bridge({
      store: async (req) =>
        fail
          ? { ok: false, code: "upload_failed", message: "later", retryable: true }
          : {
              ok: true,
              status: "published",
              page_id: "pg",
              proposal_id: null,
              revision: 1,
              project: "global",
              slug: "t",
              title: req.title,
              bytes: req.bytes,
              sha256: req.sha256,
            },
    });
    const path = body(b, "p.md", "x");
    const argv = ["--title", "T", "--body-file", path, "--max", "1"];
    const failed = await write(b, argv);
    assert.equal(failed.code, EXIT.error);
    assert.equal(failed.err.retryable, true);
    fail = false;
    const again = await write(b, argv);
    assert.equal(again.code, EXIT.ok);
  });

  it("refuses a request once the attempt is no longer active", async () => {
    let active = true;
    const b = await bridge({ active: () => active });
    active = false;
    const path = body(b, "p.md", "x");
    const r = await write(b, ["--title", "T", "--body-file", path]);
    assert.equal(r.code, EXIT.not_ready);
    assert.equal(r.err.code, "no_active_attempt");
    assert.equal(b.pages.length, 0);
  });
});
