import type { CriterionInput, GoalExcludedItem, MetEvidence } from "../api";

export interface CriterionDraft {
  key: string;
  /** Set on a reviewed criterion, so its id survives the admin's edits. */
  id?: string | null;
  outcome: string;
  evidence_requirement: string;
  source_ref: string;
  human_only: boolean;
  met_evidence?: MetEvidence[];
}

/** What an operator is sorting: criteria, and the spec items kept as context. */
export interface CriteriaSplit {
  criteria: CriterionDraft[];
  excluded: GoalExcludedItem[];
}

let nextKey = 0;
const newKey = () => `criterion-${nextKey++}`;

export function emptyCriterion(): CriterionDraft {
  return {
    key: newKey(),
    outcome: "",
    evidence_requirement: "",
    source_ref: "",
    human_only: false,
  };
}

export function criterionDraft(
  c: CriterionInput & { met_evidence?: MetEvidence[] },
): CriterionDraft {
  return {
    key: newKey(),
    id: c.id,
    outcome: c.outcome,
    evidence_requirement: c.evidence_requirement,
    source_ref: c.source_ref ?? "",
    human_only: Boolean(c.human_only),
    met_evidence: c.met_evidence,
  };
}

export function cleanGoalCriteria(criteria: CriterionDraft[]) {
  return criteria
    .map((c) => ({
      outcome: c.outcome.trim(),
      evidence_requirement: c.evidence_requirement.trim() || "Typed evidence confirming outcome",
      source_ref: c.source_ref.trim() || null,
      human_only: c.human_only,
    }))
    .filter((c) => c.outcome.length > 0);
}

/** Moves an excluded item back to the criteria. */
export function restoreItem({ criteria, excluded }: CriteriaSplit, index: number): CriteriaSplit {
  const item = excluded[index];
  if (!item) return { criteria, excluded };
  const restored = {
    ...emptyCriterion(),
    outcome: item.text,
    source_ref: item.source_ref ?? "",
  };
  return {
    criteria: [...criteria.filter((c) => c.outcome.trim()), restored],
    excluded: excluded.filter((_, i) => i !== index),
  };
}

/** Moves a criterion to the excluded items, so removing one never loses it. */
export function excludeCriterion(
  { criteria, excluded }: CriteriaSplit,
  index: number,
): CriteriaSplit {
  const removed = criteria[index];
  const text = removed?.outcome.trim();
  return {
    criteria: criteria.filter((_, i) => i !== index),
    excluded:
      removed && text
        ? [
            {
              text,
              source_ref: removed.source_ref || null,
              kind: "removed",
              reason: "Removed from the criteria by hand",
            },
            ...excluded,
          ]
        : excluded,
  };
}

export function CriteriaEditor({
  criteria,
  onUpdate,
  onRemove,
  onAdd,
}: {
  criteria: CriterionDraft[];
  onUpdate: (index: number, patch: Partial<CriterionDraft>) => void;
  onRemove: (index: number) => void;
  onAdd: () => void;
}) {
  return (
    <>
      <div className="goal-criteria-editor">
        {criteria.map((c, idx) => (
          <div key={c.key} className="goal-criterion-edit">
            <div className="goal-form-row">
              <label className="grow">
                Criterion {idx + 1} outcome
                <input
                  type="text"
                  value={c.outcome}
                  onChange={(e) => onUpdate(idx, { outcome: e.target.value })}
                  placeholder="Observable outcome that must be true"
                />
              </label>
              <label className="check small goal-human-toggle">
                <input
                  type="checkbox"
                  checked={c.human_only}
                  onChange={(e) => onUpdate(idx, { human_only: e.target.checked })}
                />
                Human only
              </label>
              {criteria.length > 1 && (
                <button
                  type="button"
                  className="link small"
                  aria-label={`Remove criterion ${idx + 1}`}
                  onClick={() => onRemove(idx)}
                >
                  Remove
                </button>
              )}
            </div>
            <div className="goal-form-row">
              <label className="grow">
                Evidence requirement
                <input
                  type="text"
                  value={c.evidence_requirement}
                  onChange={(e) => onUpdate(idx, { evidence_requirement: e.target.value })}
                  placeholder="e.g. pytest pass artifact or CI run URL"
                />
              </label>
              <label>
                Source ref (optional)
                <input
                  type="text"
                  value={c.source_ref}
                  onChange={(e) => onUpdate(idx, { source_ref: e.target.value })}
                  placeholder="e.g. Section 3.2"
                />
              </label>
            </div>
            {c.met_evidence && c.met_evidence.length > 0 && (
              <div className="small">
                <span className="goal-status goal-crit-needs_review">Already met</span> according to
                the review; confirming asks for verification.{" "}
                <button
                  type="button"
                  className="link small"
                  onClick={() => onUpdate(idx, { met_evidence: [] })}
                >
                  Treat as open
                </button>
                <ul className="goal-ev-list">
                  {c.met_evidence.map((ev) => (
                    <li key={`${ev.reference}-${ev.summary}`}>
                      <code>{ev.reference}</code> {ev.summary}
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </div>
        ))}
      </div>
      <button type="button" className="compact" onClick={onAdd}>
        + Add criterion
      </button>
    </>
  );
}

/** Spec items kept as context, each with its reason and, when editable, a way back. */
export function ExcludedItems({
  items,
  omitted = 0,
  onRestore,
}: {
  items: GoalExcludedItem[];
  omitted?: number;
  onRestore?: (index: number) => void;
}) {
  if (items.length === 0 && omitted === 0) return null;
  return (
    <details className="goal-disclosure" open={onRestore !== undefined}>
      <summary>Excluded from the criteria ({items.length})</summary>
      {omitted > 0 && (
        <p className="notice small" role="status">
          {omitted} more spec item{omitted === 1 ? "" : "s"} did not fit this list. The review reads
          the whole spec.
        </p>
      )}
      <ul className="goal-ev-list goal-excluded">
        {items.map((item, idx) => (
          <li key={`${item.source_ref}-${item.text}`} className="small">
            {item.text}{" "}
            <span className="muted">
              · {item.reason}
              {item.source_ref && ` · ${item.source_ref}`}
            </span>{" "}
            {onRestore && (
              <button
                type="button"
                className="link small"
                aria-label={`Restore ${item.text}`}
                onClick={() => onRestore(idx)}
              >
                Restore
              </button>
            )}
          </li>
        ))}
      </ul>
    </details>
  );
}
