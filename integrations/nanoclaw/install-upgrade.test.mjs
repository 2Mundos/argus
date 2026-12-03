// install.sh over an existing checkout: files a retired module left behind must not survive the
// upgrade, since tsc compiles every file under src/. provision.sh check runs this with
// ARGUS_TEST_NANOCLAW_SOURCE set to the checkout it just installed and built.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));

test("install.sh removes the retired single-layer module and the upgraded checkout builds", (t) => {
  const source = process.env.ARGUS_TEST_NANOCLAW_SOURCE;
  if (!source) return t.skip("requires the built NanoClaw checkout that provision.sh check passes");
  const target = fs.mkdtempSync(path.join(os.tmpdir(), "argus-upgrade-"));
  t.after(() => fs.rmSync(target, { recursive: true, force: true }));
  const skip = new Set(["node_modules", "dist", ".git"].map((d) => path.join(source, d)));
  fs.cpSync(source, target, { recursive: true, filter: (p) => !skip.has(p) });
  fs.symlinkSync(path.join(source, "node_modules"), path.join(target, "node_modules"));

  // What an install from before the removal leaves: the module, its test and their build output.
  // The stale pair imports an export argus.ts no longer has, so a leftover file fails the build.
  const src = path.join(target, "src/channels");
  const dist = path.join(target, "dist/channels");
  fs.mkdirSync(dist, { recursive: true });
  fs.writeFileSync(
    path.join(src, "argus-single-layer.ts"),
    'export { singleLayerFromEnv } from "./argus.js";\n',
  );
  fs.writeFileSync(
    path.join(src, "argus-single-layer.test.ts"),
    'import { singleLayerFromEnv } from "./argus-single-layer.js";\nsingleLayerFromEnv();\n',
  );
  const stale = ["argus-single-layer", "argus-single-layer.test"].flatMap((m) =>
    [".js", ".js.map", ".d.ts", ".d.ts.map"].map((ext) => path.join(dist, m + ext)),
  );
  for (const f of stale) fs.writeFileSync(f, "// stale build output\n");

  const install = spawnSync("bash", [path.join(here, "install.sh"), target], { encoding: "utf8" });
  assert.equal(install.status, 0, install.stderr);
  for (const f of [
    path.join(src, "argus-single-layer.ts"),
    path.join(src, "argus-single-layer.test.ts"),
    ...stale,
  ])
    assert.ok(!fs.existsSync(f), `${f} survived the upgrade`);
  for (const f of [
    "argus.ts",
    "argus-pr-urls.ts",
    "argus-pr-urls.test.ts",
    "argus-pr-relay.test.ts",
    "argus-milestone-relay.ts",
  ])
    assert.ok(
      fs.readFileSync(path.join(src, f)).equals(fs.readFileSync(path.join(here, f))),
      `${f} installed`,
    );

  const build = spawnSync("pnpm", ["run", "build"], { cwd: target, encoding: "utf8" });
  assert.equal(build.status, 0, build.stdout + build.stderr);
  for (const f of ["argus.js", "argus-pr-urls.js", "argus-milestone-relay.js"])
    assert.ok(fs.existsSync(path.join(dist, f)), `${f} built`);
});
