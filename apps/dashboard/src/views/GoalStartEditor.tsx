import type { GoalMode } from "../api";
import { CriteriaEditor, type CriterionDraft, cleanGoalCriteria } from "./GoalCriteria";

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
  confirmCriteria = false,
  onConfirmCriteriaChange,
  autoConfirmed,
  onAutoConfirmedChange,
  saving,
  onSaveDraft,
  onActivate,
  needsReview = false,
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
  /** Text goals only: a spec goal is confirmed after its review. */
  confirmCriteria?: boolean;
  onConfirmCriteriaChange?: (value: boolean) => void;
  autoConfirmed: boolean;
  onAutoConfirmedChange: (value: boolean) => void;
  saving: boolean;
  onSaveDraft: () => void;
  onActivate: () => void;
  /** A spec goal: an agent reviews the criteria before they can be confirmed. */
  needsReview?: boolean;
  /** When false, criteria render inline (e.g. inside another fieldset). */
  wrapCriteriaFieldset?: boolean;
}) {
  const criteriaEditor = (
    <>
      <p className="muted small">
        Define verifiable outcomes here. In Automatic mode the orchestrator groups related outcomes
        and plans tasks by dependency.
      </p>
      {needsReview && (
        <p className="muted small">
          These are proposals. An agent on a subscription account checks them against the repository
          as a separate task, then you confirm the result before the goal can start.
        </p>
      )}
      <CriteriaEditor
        criteria={criteria}
        onUpdate={onUpdateCriterion}
        onRemove={onRemoveCriterion}
        onAdd={onAddCriterion}
      />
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

      {!needsReview && (
        <label className="check small">
          <input
            type="checkbox"
            checked={confirmCriteria}
            onChange={(e) => onConfirmCriteriaChange?.(e.target.checked)}
          />
          Confirm criteria as trusted admin requirements (admin token required)
        </label>
      )}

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
          {saving ? "Working…" : needsReview ? "Create draft & start review" : "Create & activate"}
        </button>
      </div>
    </>
  );
}
