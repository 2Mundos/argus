import type { GoalCriterion, GoalHistoryEntry } from "../api";
import { DateChip } from "../DateChip";
import { actor } from "../format";

const LABELS: Record<string, string> = {
  "goal.activated": "Activated",
  "goal.assessment_queued": "Assessment queued",
  "goal.cancelled": "Cancelled",
  "goal.completed": "Completed",
  "goal.created": "Created",
  "goal.criteria_confirmed": "Criteria confirmed",
  "goal.criteria_review_failed": "Criteria review failed",
  "goal.criteria_review_proposed": "Criteria review ready",
  "goal.criteria_review_requested": "Criteria review started",
  "goal.criteria_unconfirmed": "Criteria confirmation withdrawn",
  "goal.criterion_rejected": "Evidence rejected",
  "goal.criterion_revoked": "Verification revoked",
  "goal.criterion_verified": "Criterion verified",
  "goal.cycle_finished": "Cycle finished",
  "goal.cycle_released": "Cycle released",
  "goal.cycle_started": "Cycle started",
  "goal.decision_answered": "Decision answered",
  "goal.draft_edited": "Draft edited",
  "goal.escalated": "Question sent to Inbox",
  "goal.evidence_submitted": "Evidence attached",
  "goal.mode_updated": "Execution changed",
  "goal.paused": "Paused",
  "goal.reopened": "Reopened",
  "goal.resumed": "Resumed",
  "goal.revised": "New revision adopted",
  "goal.task_linked": "Task linked",
  "goal.task_unlinked": "Task unlinked",
};

function historyDetail(entry: GoalHistoryEntry, criteria: GoalCriterion[]): string {
  const data = entry.data ?? {};
  const criterion = criteria.find((c) => c.id === data.criterion_id)?.outcome;
  // An assessment's reason is a wake key such as `evidence:<id>`, not prose.
  if (entry.kind === "goal.assessment_queued") return "";
  const text = [data.summary, data.reason, data.question, data.rationale, data.error].find(
    (value): value is string => typeof value === "string" && value !== "",
  );
  return [criterion, text].filter(Boolean).join(" — ");
}

export function GoalHistory({
  items,
  criteria,
}: {
  items: GoalHistoryEntry[];
  criteria: GoalCriterion[];
}) {
  return (
    <ul className="goal-ev-list">
      {items.map((entry) => {
        const detail = historyDetail(entry, criteria);
        return (
          <li key={entry.id} className="small">
            <strong>{LABELS[entry.kind] ?? entry.kind}</strong>
            {detail && <> {detail}</>}{" "}
            <span className="muted">
              · {actor(entry.actor)} · <DateChip at={entry.at} />
            </span>
          </li>
        );
      })}
    </ul>
  );
}
