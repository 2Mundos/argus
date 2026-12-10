import type { components } from "@argus/api-client";

// The same lines the worker sees (integrations/nanoclaw/delivery-process.mjs); both tests
// read packages/worker-tools/fixtures/delivery-process/.
export type DeliveryProcess = components["schemas"]["DeliveryProcess"];

const renderProcessReason = (reason: string): string =>
  reason.startsWith("merge_authorized_by_") ? `${reason} (allowed, not required)` : reason;

export function processLines(process: DeliveryProcess | null | undefined): string[] {
  if (!process) return ["Delivery process: not read yet."];
  const lines = [
    `Delivery process (policy ${process.policy.revision.slice(0, 12)}, head ${
      process.head_sha ? process.head_sha.slice(0, 7) : "none"
    }, refreshed ${process.refreshed_at}):`,
  ];
  process.steps.forEach((step, i) => {
    const label = step.required ? `required, ${step.status}` : "skipped";
    const current = step.kind === process.current_step ? " (current)" : "";
    lines.push(
      `  ${i + 1}. ${step.kind}: ${label}${current}${
        step.reason ? `: ${renderProcessReason(step.reason)}` : ""
      }`,
    );
  });
  if (process.invalidated?.length)
    lines.push(`  Invalidated by a moved head: ${process.invalidated.join(", ")}`);
  const next = process.next_action;
  const step = next.step ? ` on ${next.step}` : "";
  const progress = next.progress_kind ? ` [progress kind: ${next.progress_kind}]` : "";
  lines.push(
    `Next action: ${next.action} (${next.actor})${step}: ${renderProcessReason(next.reason)}${progress}`,
  );
  return lines;
}
