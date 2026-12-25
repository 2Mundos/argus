// Sandbox-ON Chromium smoke over raw CDP (Node 22 builtin fetch/WebSocket); no Playwright.
// Runs INSIDE the hardened container started by scripts/browser_helper_smoke.py.
// Args: OUTDIR (fresh, writable). Never passes --no-sandbox or any other sandbox-disabling flag.
// Fail closed: any exception, caught or not, or the global deadline writes result.json with
// all_pass=false, exit 3. When OUTDIR itself is not writable the verdict is on stdout only, still exit 3.

import { spawn } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import http from "node:http";

const out = process.argv[2];
const DEADLINE_MS = 80_000;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const sha = (b) => crypto.createHash("sha256").update(b).digest("hex");
// Strict read: an unreadable /proc file of a live process must fail the run, never be skipped.
const rd = (p) => fs.readFileSync(p, "utf8");

const DL = Buffer.from("ARGUS_DOWNLOAD_SMOKE\n".repeat(50));
const srv = http.createServer((req, res) => {
  if (req.url === "/dl.bin") {
    res.writeHead(200, {
      "content-type": "application/octet-stream",
      "content-disposition": 'attachment; filename="dl.bin"',
    });
    res.end(DL);
    return;
  }
  res.writeHead(200, { "content-type": "text/html" });
  res.end(
    '<!doctype html><title>t</title><h1 id=h style="color:#fff;background:#06c">ARGUS_SAFE_RENDER</h1>' +
      '<script>document.getElementById("h").dataset.js=String(6*7)</script>',
  );
});

const args = [
  "--headless=new",
  "--disable-gpu",
  "--remote-debugging-port=9333",
  "--user-data-dir=/tmp/chrome-profile",
  "--no-first-run",
  "--disable-crash-reporter",
  "about:blank",
];
const result = { chromium_argv: ["chromium", ...args], steps: {}, assertions: [], all_pass: false };
let ch = null;
let errlog = "";

function finish() {
  if (result.error) result.all_pass = false;
  try {
    fs.writeFileSync(`${out}/result.json`, JSON.stringify(result, null, 2));
  } catch (e) {
    // A verdict that was not recorded is not a pass.
    result.all_pass = false;
    result.error = `${result.error ? `${result.error}\n` : ""}result.json not written: ${e}`;
  }
  console.log(JSON.stringify(result.assertions, null, 1));
  console.log(`ALL_PASS=${result.all_pass}`);
  if (result.error) console.error(result.error);
  try {
    ch?.kill("SIGKILL");
  } catch {}
  process.exit(result.all_pass ? 0 : 3);
}

// Switches that turn off a Chromium sandbox layer; Chromium accepts one or two dashes.
const BYPASS =
  /(?:^|\s)--?(?:no-sandbox|no-zygote-sandbox|disable-(?:setuid|namespace|seccomp-filter|gpu|landlock)-sandbox)(?=[\s=]|$)/;
const CAP_SETS = ["CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb"];
// The sets a process holds. CapBnd only limits what exec could add, and the kernel fills it in
// for every new user namespace, so it is asserted for container-level processes and recorded for the rest.
const HELD_SETS = CAP_SETS.filter((k) => k !== "CapBnd");
const SYS_CHROOT_ONLY = "0000000000200000";

// Every live process in the container except this script and its ancestors (the `timeout` wrapper).
export function inspectProcs(browserPid, proc = "/proc", self = String(process.pid)) {
  const field = (st, k) => (st.match(new RegExp(`^${k}:\\s*(.*)$`, "m")) || [])[1];
  const status = (p) => rd(`${proc}/${p}/status`);
  const defunct = (st) => /^[ZX]/.test(field(st, "State") || "");
  const exited = (p) => {
    try {
      return defunct(status(p));
    } catch (e) {
      return e.code === "ESRCH" || !fs.existsSync(`${proc}/${p}`);
    }
  };
  const harness = [];
  for (let p = self; p && p !== "0"; p = field(status(p), "PPid")) harness.push(p);
  const procs = [];
  const errors = [];
  for (const p of fs.readdirSync(proc).filter((x) => /^\d+$/.test(x))) {
    if (harness.includes(p)) continue;
    try {
      const st = status(p);
      if (defunct(st)) continue;
      const argv = rd(`${proc}/${p}/cmdline`)
        .split("\0")
        .filter((x) => x !== "");
      const type = (argv.join(" ").match(/--type=(\S+)/) || [0, "other"])[1];
      procs.push({
        pid: p,
        type: p === String(browserPid) ? "browser" : type,
        argv,
        uid: field(st, "Uid"),
        gid: field(st, "Gid"),
        apparmor: rd(`${proc}/${p}/attr/current`).trim(),
        userns: fs.readlinkSync(`${proc}/${p}/ns/user`),
        netns: fs.readlinkSync(`${proc}/${p}/ns/net`),
        pidns: fs.readlinkSync(`${proc}/${p}/ns/pid`),
        uid_map: rd(`${proc}/${p}/uid_map`).trim().replace(/\s+/g, " "),
        gid_map: rd(`${proc}/${p}/gid_map`).trim().replace(/\s+/g, " "),
        ...Object.fromEntries(CAP_SETS.map((k) => [k, field(st, k)])),
        NoNewPrivs: field(st, "NoNewPrivs"),
        Seccomp: field(st, "Seccomp"),
      });
    } catch (e) {
      // Only a process that is really gone may be skipped; anything else is a failed inspection.
      if (exited(p)) continue;
      errors.push({ pid: p, code: e.code || String(e) });
    }
  }
  return { procs, errors, harness, userns: fs.readlinkSync(`${proc}/${self}/ns/user`) };
}

export function procAssertions({ procs, errors, userns }) {
  const A = [];
  const chk = (name, ok, detail) => A.push({ name, ok: !!ok, detail });
  const zero = /^0+$/;
  const none = (p, sets) => sets.every((k) => zero.test(p[k]));
  const nested = procs.filter((p) => p.userns !== userns);
  const outer = procs.filter((p) => p.userns === userns);
  const renderers = procs.filter((p) => p.type === "renderer");
  // Chromium starts a second zygote with --no-zygote-sandbox by itself, for the process types that
  // sandbox themselves later. On any other process, the browser included, the switch is a bypass.
  const bypassed = procs.filter((p) => {
    const argv = p.argv.join(" ");
    return BYPASS.test(
      p.type === "zygote" ? argv.replace(/--no-zygote-sandbox(?=\s|$)/, "") : argv,
    );
  });
  chk(
    "have_browser_renderer_zygote",
    ["browser", "renderer", "zygote"].every((t) => procs.some((p) => p.type === t)),
    procs.map((p) => p.type).join(","),
  );
  // Uid/Gid lines hold real, effective, saved and filesystem ids; all four must be 1000.
  const allIds1000 = (v) => /^1000\s+1000\s+1000\s+1000$/.test(v || "");
  chk("all_live_procs_inspected", errors.length === 0, JSON.stringify(errors));
  chk("every_proc_has_argv", procs.length > 0 && procs.every((p) => p.argv.length > 0));
  chk(
    "no_bypass_flag_in_any_argv",
    bypassed.length === 0,
    bypassed.map((p) => `${p.pid} ${p.type}`).join(","),
  );
  chk(
    "all_uid_gid_1000",
    procs.every((p) => allIds1000(p.uid) && allIds1000(p.gid)),
    procs.map((p) => p.uid).join("|"),
  );
  chk(
    "all_apparmor_enforce",
    procs.every((p) => p.apparmor === "docker-default (enforce)"),
    [...new Set(procs.map((p) => p.apparmor))].join("|"),
  );
  chk(
    "all_nonewprivs_seccomp2",
    procs.every((p) => p.NoNewPrivs === "1" && p.Seccomp === "2"),
  );
  chk(
    "container_userns_procs_zero_caps",
    outer.length > 0 && outer.every((p) => none(p, CAP_SETS)),
  );
  chk("nested_userns_exist", nested.length > 0, `${nested.length} procs`);
  chk(
    "renderers_nested_zero_caps",
    renderers.length > 0 && renderers.every((p) => p.userns !== userns && none(p, HELD_SETS)),
  );
  chk(
    "nested_caps_only_sys_chroot_bit21",
    nested.every((p) => HELD_SETS.every((k) => zero.test(p[k]) || p[k] === SYS_CHROOT_ONLY)),
    nested.map((p) => `${p.type}:${CAP_SETS.map((k) => `${k}=${p[k]}`).join(" ")}`).join(","),
  );
  chk(
    "nested_ns_maps_single_uid_1000_to_inner",
    nested.every((p) => /^\d+ 1000 1$/.test(p.uid_map)),
    nested.map((p) => `${p.type} uid_map=${p.uid_map}`).join(";"),
  );
  chk(
    "outer_userns_map_recorded",
    outer.length > 0 && outer.every((p) => p.uid_map !== "" && p.gid_map !== ""),
    [...new Set(outer.map((p) => p.uid_map))].join("|"),
  );
  return A;
}

async function run() {
  await new Promise((r) => srv.listen(0, "127.0.0.1", r));
  const base = `http://127.0.0.1:${srv.address().port}`;
  ch = spawn("chromium", args, { stdio: ["ignore", "ignore", "pipe"] });
  ch.stderr.on("data", (d) => {
    if (errlog.length < 65536) errlog += d;
  });

  let ver = null;
  for (let i = 0; i < 100 && !ver; i++) {
    try {
      ver = await (await fetch("http://127.0.0.1:9333/json/version")).json();
    } catch {
      await sleep(200);
    }
  }
  if (!ver) throw new Error("no devtools endpoint");
  result.version = { Browser: ver.Browser, UA: ver["User-Agent"] };

  const ws = new WebSocket(ver.webSocketDebuggerUrl);
  await new Promise((r) => {
    ws.onopen = r;
  });
  let id = 0;
  const pend = new Map();
  const events = [];
  ws.onmessage = (m) => {
    const d = JSON.parse(m.data);
    if (d.id && pend.has(d.id)) {
      pend.get(d.id)(d);
      pend.delete(d.id);
    } else events.push(d);
  };
  const send = (method, params = {}, sessionId) =>
    new Promise((r) => {
      const i = ++id;
      pend.set(i, r);
      ws.send(JSON.stringify({ id: i, method, params, sessionId }));
    });

  const tc = (await send("Target.createTarget", { url: "about:blank" })).result;
  const sid = (await send("Target.attachToTarget", { targetId: tc.targetId, flatten: true })).result
    .sessionId;
  await send("Page.enable", {}, sid);
  await send("Browser.setDownloadBehavior", {
    behavior: "allow",
    downloadPath: `${out}/downloads`,
    eventsEnabled: true,
  });
  await send("Page.navigate", { url: `${base}/` }, sid);
  await sleep(1500);
  const ev = await send(
    "Runtime.evaluate",
    {
      expression:
        'JSON.stringify({text:document.getElementById("h").textContent,js:document.getElementById("h").dataset.js,outer:document.documentElement.outerHTML.length})',
      returnByValue: true,
    },
    sid,
  );
  const dom = JSON.parse(ev.result.result.value);
  result.steps.dom_js = { ...dom, pass: dom.text === "ARGUS_SAFE_RENDER" && dom.js === "42" };

  const shot = await send("Page.captureScreenshot", { format: "png" }, sid);
  const png = Buffer.from(shot.result.data, "base64");
  fs.writeFileSync(`${out}/screenshot.png`, png);
  result.steps.screenshot = {
    bytes: png.length,
    sha256: sha(png),
    png_magic: png.subarray(0, 8).toString("hex"),
  };

  await send(
    "Runtime.evaluate",
    {
      expression:
        "(()=>{const a=document.createElement('a');a.href='/dl.bin';a.download='dl.bin';document.body.appendChild(a);a.click();})()",
    },
    sid,
  );
  for (let i = 0; i < 50; i++) {
    if (
      events.some((e) => e.method === "Browser.downloadProgress" && e.params.state === "completed")
    )
      break;
    await sleep(200);
  }
  const dlp = `${out}/downloads/`;
  const files = fs.readdirSync(dlp);
  const got = files.map((f) => ({ f, sha256: sha(fs.readFileSync(dlp + f)) }));
  result.steps.download = {
    files,
    expected_sha256: sha(DL),
    got,
    pass: got.some((g) => g.sha256 === sha(DL)),
  };

  // chrome://sandbox text and per-process /proc evidence.
  const t2 = await send("Target.createTarget", { url: "chrome://sandbox" });
  const a2 = await send("Target.attachToTarget", { targetId: t2.result.targetId, flatten: true });
  await sleep(1500);
  const sb = await send(
    "Runtime.evaluate",
    { expression: "document.body.innerText", returnByValue: true },
    a2.result.sessionId,
  );
  result.steps.chrome_sandbox_page = sb.result.result?.value;

  const inspected = inspectProcs(ch.pid);
  result.steps.processes = inspected.procs;
  result.steps.inspect_errors = inspected.errors;
  result.steps.harness_pids = inspected.harness;

  const A = result.assertions;
  const chk = (name, ok, detail) => A.push({ name, ok: !!ok, detail });
  const sbpage = result.steps.chrome_sandbox_page || "";
  chk("dom_js", result.steps.dom_js.pass);
  chk(
    "screenshot_png",
    result.steps.screenshot.png_magic === "89504e470d0a1a0a" &&
      result.steps.screenshot.bytes > 1000,
    result.steps.screenshot.sha256,
  );
  chk("download_hash", result.steps.download.pass, result.steps.download.expected_sha256);
  chk(
    "chrome_sandbox_adequate",
    /You are adequately sandboxed/.test(sbpage) && /Layer 1 Sandbox\tNamespace/.test(sbpage),
  );
  chk("launch_argv_no_bypass_flag", !BYPASS.test(args.join(" ")));
  A.push(...procAssertions(inspected));
  chk("no_sandbox_stderr_errors", !/No usable sandbox|Zygote process exited/.test(errlog));
  result.all_pass = A.every((a) => a.ok);
}

async function main() {
  if (!out) {
    console.error("usage: smoke.mjs OUTDIR");
    process.exit(2);
  }
  // Errors emitted as events (a failed spawn, a throw in a callback) never reach the try below.
  process.on("uncaughtException", (e) => {
    result.error = String(e?.stack || e);
    finish();
  });
  setTimeout(() => {
    result.error = `deadline ${DEADLINE_MS}ms exceeded`;
    finish();
  }, DEADLINE_MS).unref();
  try {
    // No stale artefact can satisfy a check.
    for (const f of ["downloads", "screenshot.png", "result.json"]) {
      fs.rmSync(`${out}/${f}`, { recursive: true, force: true });
    }
    fs.mkdirSync(`${out}/downloads`, { recursive: true });
    await run();
  } catch (e) {
    result.error = String(e?.stack || e);
  }
  finish();
}

// Only `node -e`, which the unit tests import this from, has no script path: `node smoke.mjs`
// always runs the check, so it cannot exit 0 without one.
if (process.argv[1]) await main();
