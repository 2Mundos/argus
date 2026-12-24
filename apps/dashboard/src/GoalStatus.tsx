import type { GoalSummary } from "./api";
import { goalStatus } from "./goals";

export function GoalStatusLabel({ goal }: { goal: GoalSummary }) {
  const { label, tone } = goalStatus(goal);
  return <span className={`goal-status goal-tone-${tone}`}>{label}</span>;
}

/** Criteria by status, one segment each; the detail page has the selectable version. */
export function GoalMeter({ goal }: { goal: GoalSummary }) {
  const parts = [
    { status: "verified", count: goal.verified_count },
    { status: "needs_review", count: goal.needs_review_count },
    { status: "open", count: goal.open_count },
  ].filter((part) => part.count > 0);
  const review = goal.needs_review_count > 0 ? `, ${goal.needs_review_count} to review` : "";
  return (
    <span
      className="goal-meter"
      role="img"
      aria-label={`${goal.verified_count} of ${goal.total_criteria} criteria verified${review}`}
    >
      {parts.map((part) => (
        <span
          key={part.status}
          className={`goal-seg-${part.status}`}
          style={{ flexGrow: part.count }}
        />
      ))}
    </span>
  );
}
