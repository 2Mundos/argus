import type { GoalMode } from "../api";
import { type CriterionDraft, emptyCriterion } from "./GoalDraftForm";

export type CleanedGoalCriterion = {
  outcome: string;
  evidence_requirement: string;
  source_ref: string | null;
  human_only: boolean;
};

export function cleanGoalCriteria(criteria: CriterionDraft[]): CleanedGoalCriterion[] {
  return criteria
    .map((c) => ({
      outcome: c.outcome.trim(),
      evidence_requirement: c.evidence_requirement.trim() || "Typed evidence confirming outcome",
      source_ref: c.source_ref.trim() || null,
      human_only: c.human_only,
    }))
    .filter((c) => c.outcome.length > 0);
}

/** Shared validation before create / activate (source-specific checks stay in callers). */
export function validateGoalStartCommon(
  title: string,
  criteria: CriterionDraft[],
  andActivate: boolean,
  mode: GoalMode,
  autoConfirmed: boolean,
): string | null {
  if (!title.trim()) {
    return "Goal title is required.";
  }
  if (cleanGoalCriteria(criteria).length === 0) {
    return "Add at least one acceptance criterion.";
  }
  if (andActivate && mode === "automatic" && !autoConfirmed) {
    return "Confirm automatic continuation mode and cycle budget before activating.";
  }
  return null;
}

export function clampCycleBudget(raw: number): number {
  return Math.max(1, Math.min(50, Number(raw) || 6));
}

export function GoalStartEditor({
  title,
  onTitleChange,
  criteria,
  onUpdateCriterion,
  onRemoveCriterion,
  onAddCriterion,
  mode,
  onModeChange,
  cycleBudget,
  onCycleBudgetChange,
  confirmCriteria,
  onConfirmCriteriaChange,
  autoConfirmed,
  onAutoConfirmedChange,
  saving,
  onSaveDraft,
  onActivate,
  activateLabel = "Create & activate",
  wrapCriteriaFieldset = true,
}: {
  title: string;
  onTitleChange: (value: string) => void;
  criteria: CriterionDraft[];
  onUpdateCriterion: (index: number, patch: Partial<CriterionDraft>) => void;
  onRemoveCriterion: (index: number) => void;
  onAddCriterion: () => void;
  mode: GoalMode;
  onModeChange: (mode: GoalMode) => void;
  cycleBudget: number;
  onCycleBudgetChange: (value: number) => void;
  confirmCriteria: boolean;
  onConfirmCriteriaChange: (value: boolean) => void;
  autoConfirmed: boolean;
  onAutoConfirmedChange: (value: boolean) => void;
  saving: boolean;
  onSaveDraft: () => void;
  onActivate: () => void;
  activateLabel?: string;
  /** When false, criteria render inline (e.g. inside another fieldset). */
  wrapCriteriaFieldset?: boolean;
}) {
  const criteriaEditor = (
    <>
      <p className="muted small">
        Define verifiable outcomes here. In Automatic mode the orchestrator groups related outcomes
        and plans tasks by dependency.
      </p>
      <div className="goal-criteria-editor">
        {criteria.map((c, idx) => (
          <div key={c.key} className="goal-criterion-edit">
            <div className="goal-form-row">
              <label className="grow">
                Criterion {idx + 1} outcome
                <input
                  type="text"
                  value={c.outcome}
                  onChange={(e) => onUpdateCriterion(idx, { outcome: e.target.value })}
                  placeholder="Observable outcome that must be true"
                />
              </label>
              <label className="check small goal-human-toggle">
                <input
                  type="checkbox"
                  checked={c.human_only}
                  onChange={(e) => onUpdateCriterion(idx, { human_only: e.target.checked })}
                />
                Human only
              </label>
              {criteria.length > 1 && (
                <button type="button" className="link small" onClick={() => onRemoveCriterion(idx)}>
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
                  onChange={(e) => onUpdateCriterion(idx, { evidence_requirement: e.target.value })}
                  placeholder="e.g. pytest pass artifact or CI run URL"
                />
              </label>
              <label>
                Source ref (optional)
                <input
                  type="text"
                  value={c.source_ref}
                  onChange={(e) => onUpdateCriterion(idx, { source_ref: e.target.value })}
                  placeholder="e.g. Section 3.2"
                />
              </label>
            </div>
          </div>
        ))}
      </div>
      <button type="button" className="compact" onClick={onAddCriterion}>
        + Add criterion
      </button>
    </>
  );

  return (
    <>
      <label>
        Title
        <input
          type="text"
          value={title}
          onChange={(e) => onTitleChange(e.target.value)}
          placeholder="Concise goal title"
        />
      </label>

      {wrapCriteriaFieldset ? (
        <fieldset className="goal-fieldset">
          <legend>Acceptance criteria ({criteria.length})</legend>
          {criteriaEditor}
        </fieldset>
      ) : (
        criteriaEditor
      )}

      <div className="goal-form-row">
        <label>
          Execution mode
          <select value={mode} onChange={(e) => onModeChange(e.target.value as GoalMode)}>
            <option value="track_only">Track only (operator-driven)</option>
            <option value="automatic">Automatic (bounded orchestrator cycles)</option>
          </select>
        </label>
        <label>
          Cycle budget (1–50)
          <input
            type="number"
            min={1}
            max={50}
            value={cycleBudget}
            onChange={(e) => onCycleBudgetChange(Number(e.target.value))}
          />
        </label>
      </div>

      <label className="check small">
        <input
          type="checkbox"
          checked={confirmCriteria}
          onChange={(e) => onConfirmCriteriaChange(e.target.checked)}
        />
        Confirm criteria as trusted admin requirements (admin token required)
      </label>

      {mode === "automatic" && (
        <label className="check small">
          <input
            type="checkbox"
            checked={autoConfirmed}
            onChange={(e) => onAutoConfirmedChange(e.target.checked)}
          />
          I confirm automatic continuation may run up to {cycleBudget} orchestrator assessment
          cycles and dispatch bounded tasks (via the built-in or an external orchestrator) under
          this project&apos;s budget.
        </label>
      )}

      <div className="goal-inline-actions">
        <button type="button" disabled={saving} onClick={onSaveDraft}>
          {saving ? "Saving…" : "Save draft"}
        </button>
        <button type="button" className="primary" disabled={saving} onClick={onActivate}>
          {saving ? "Activating…" : activateLabel}
        </button>
      </div>
    </>
  );
}

export function addEmptyCriterion(prev: CriterionDraft[]): CriterionDraft[] {
  return [...prev, emptyCriterion(prev.length)];
}
