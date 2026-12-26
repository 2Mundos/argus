import type { ArgusEvent, GoalSummary } from "./api";
import { workerEvent } from "./liveEvents";

/** `attention` needs a person; `working` moves on its own; `ready` can be completed. */
export type GoalTone = "attention" | "ready" | "working" | "idle";

const TONE_ORDER: GoalTone[] = ["attention", "ready", "working", "idle"];

export const goalHash = (project: string, goalId: string) =>
  `#projects/${encodeURIComponent(project)}/goals/${encodeURIComponent(goalId)}`;

/** Goal state changes on goal events, answered decisions and linked task transitions. */
export const goalEvent = (event: ArgusEvent) =>
  event.subject_type === "goal" ||
  event.subject_type === "decision" ||
  (event.subject_type === "task" && workerEvent(event));

export function budgetExhausted(goal: GoalSummary): boolean {
  return goal.mode === "automatic" && goal.cycles_used >= goal.cycle_budget;
}

/** One label for what a goal is doing, shared by the tray, the list and the detail page. */
export function goalStatus(goal: GoalSummary): { label: string; tone: GoalTone } {
  switch (goal.state) {
    case "draft":
      switch (goal.criteria_review_state) {
        case "running":
          return { label: "Reviewing criteria", tone: "working" };
        case "proposed":
          return { label: "Confirm criteria", tone: "attention" };
        case "failed":
          return { label: "Review failed", tone: "attention" };
      }
      return { label: "Draft", tone: "idle" };
    case "completed":
      return { label: "Completed", tone: "ready" };
    case "cancelled":
      return { label: "Cancelled", tone: "idle" };
    case "paused":
      return { label: budgetExhausted(goal) ? "Out of cycles" : "Paused", tone: "attention" };
  }
  if (goal.idle_reason === "blocked") return { label: "Blocked", tone: "attention" };
  // A live cycle has no outcome yet, so the API reports its state instead.
  if (goal.last_cycle_outcome === "reserved" || goal.last_cycle_outcome === "running")
    return { label: "Assessing", tone: "working" };
  if (goal.idle_reason === "waiting") return { label: "Waiting on tasks", tone: "working" };
  if (goal.spec_update_status === "failed")
    return { label: "Spec update failed", tone: "attention" };
  if (goal.spec_update_status === "required")
    return { label: "Spec update needed", tone: "attention" };
  if (goal.total_criteria > 0 && goal.verified_count === goal.total_criteria)
    return { label: "Ready to complete", tone: "ready" };
  if (goal.pending_assessment)
    return { label: goal.pending_retry_at ? "Retry queued" : "Queued", tone: "working" };
  if (goal.needs_review_count > 0) return { label: "Needs review", tone: "attention" };
  return { label: goal.mode === "automatic" ? "Idle" : "Tracking", tone: "idle" };
}

/** Goals under way (active, paused or having their criteria reviewed), the ones that need a person first. */
export function trayGoals(goals: GoalSummary[]): GoalSummary[] {
  const rank = (goal: GoalSummary) => TONE_ORDER.indexOf(goalStatus(goal).tone);
  return goals
    .filter(
      (goal) =>
        goal.state === "active" ||
        goal.state === "paused" ||
        ["running", "proposed", "failed"].includes(goal.criteria_review_state ?? ""),
    )
    .sort((a, b) => rank(a) - rank(b));
}
