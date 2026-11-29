import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { restoreWorkspacePreservation } from "./argus-workspace-recovery.js";

const TASK = "7d5a9084-06b1-487c-bf2c-f8c6be9615c1";

describe("restoreWorkspacePreservation", () => {
  let recovery: string;
  let group: string;

  beforeEach(async () => {
    recovery = path.join("/tmp", `recovery-${process.pid}-${Date.now()}`);
    group = path.join("/tmp", `group-${process.pid}-${Date.now()}`, "groups", "argus");
    const dir = path.join(recovery, TASK, "20261128120000-abcdef012345");
    await mkdir(dir, { recursive: true });
    await writeFile(
      path.join(dir, "manifest.json"),
      JSON.stringify({
        format: 1,
        kind: "task_workspace_preservation",
        repository_url: "https://github.com/org/repo.git",
        branch: "argus/task-7d5a9084",
        provenance: { task_id: TASK },
        repos: [{ artifacts: [] }],
      }),
      "utf8",
    );
    await mkdir(group, { recursive: true });
  });

  afterEach(async () => {
    const fs = await import("node:fs/promises");
    await fs.rm(path.dirname(path.dirname(group)), { recursive: true, force: true });
    await fs.rm(recovery, { recursive: true, force: true });
  });

  it("returns restored false when python restore is unavailable in this environment", async () => {
    const r = await restoreWorkspacePreservation({
      groupDir: group,
      recoveryRoot: recovery,
      taskId: TASK,
      repositoryUrl: "https://github.com/org/repo.git",
      attempt: 2,
    });
    expect(r.ok).toBe(true);
    if (r.ok) expect(r.restored).toBe(false);
  });
});