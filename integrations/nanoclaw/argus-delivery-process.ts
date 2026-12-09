// The channel's rendering of a task's delivery process (docs/specs/task-delivery-process.spec.md
// 3.8). `argus-task.mjs` ships standalone in worker images and the dashboard has its own copy;
// all three read fixtures/delivery-process/ in their tests, so the lines cannot drift apart.

import { rename, rm, writeFile } from "node:fs/promises";
import path from "node:path";
import process_ from "node:process";

/** Env var carrying the claim's projection to `argus-task` for the attempt. */
export const PROCESS_ENV = "ARGUS_DELIVERY_PROCESS";
/** The stored projection as Argus has it now, in the bridge dir; the helper prefers it to the env. */
export const PROCESS_FILE = "argus-task-process.json";

/** Replace the bridge copy of the stored projection (atomic; the helper only reads it). */
export async function writeProcessFile(
  dir: string,
  task: { id: string; attempt: number },
  process: Record<string, unknown>,
): Promise<void> {
  const file = path.join(dir, PROCESS_FILE);
  const temp = `${file}.${process_.pid}.tmp`;
  await rm(temp, { force: true });
  await writeFile(
    temp,
    `${JSON.stringify({ task_id: task.id, attempt: task.attempt, process })}\n`,
    {
      flag: "wx",
      mode: 0o644,
    },
  );
  await rename(temp, file);
}

export async function clearProcessFile(dir: string): Promise<void> {
  await rm(path.join(dir, PROCESS_FILE), { force: true });
}

interface Step {
  kind: string;
  required: boolean;
  status: string;
  reason?: string;
}

interface Process {
  refreshed_at: string;
  policy?: { revision?: string };
  head_sha?: string | null;
  steps: Step[];
  current_step?: string | null;
  invalidated?: string[];
  next_action?: {
    action: string;
    actor: string;
    step?: string | null;
    reason: string;
    progress_kind?: string | null;
  };
}

const renderProcessReason = (reason: string): string =>
  reason.startsWith("merge_authorized_by_") ? `${reason} (allowed, not required)` : reason;

export function processLines(process: Record<string, unknown> | null | undefined): string[] {
  const p = process as unknown as Process | null | undefined;
  if (!p || !Array.isArray(p.steps)) {
    return [
      "Delivery process: not read yet. Ask Argus for it (MCP get_task_process, GET /api/tasks/{id}/process); until then follow the task's deliverable.",
    ];
  }
  const lines = [
    `Delivery process (policy ${String(p.policy?.revision ?? "").slice(0, 12)}, head ${
      p.head_sha ? p.head_sha.slice(0, 7) : "none"
    }, refreshed ${p.refreshed_at}):`,
  ];
  p.steps.forEach((step, i) => {
    const label = step.required ? `required, ${step.status}` : "skipped";
    const current = step.kind === p.current_step ? " (current)" : "";
    const reason = step.reason ? `: ${renderProcessReason(step.reason)}` : "";
    lines.push(`  ${i + 1}. ${step.kind}: ${label}${current}${reason}`);
  });
  if (p.invalidated?.length)
    lines.push(`  Invalidated by a moved head: ${p.invalidated.join(", ")}`);
  const next = p.next_action;
  if (next) {
    const step = next.step ? ` on ${next.step}` : "";
    const progress = next.progress_kind ? ` [progress kind: ${next.progress_kind}]` : "";
    lines.push(
      `Next action: ${next.action} (${next.actor})${step}: ${renderProcessReason(next.reason)}${progress}`,
    );
  }
  return lines;
}
