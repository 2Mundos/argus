import { useState } from "react";
import type { GoalDetail, GoalMode } from "../api";

const MAX_CYCLES = 50;

/** Mode and cycle limit, saved together so Automatic never starts without a confirmed limit. */
export function GoalExecution({
  goal,
  busy,
  onSave,
}: {
  goal: GoalDetail;
  busy: boolean;
  onSave: (change: { mode?: GoalMode; cycle_budget?: number }) => void;
}) {
  const [mode, setMode] = useState<GoalMode>(goal.mode);
  const [budget, setBudget] = useState(goal.cycle_budget);
  const modeLocked = goal.state === "active";
  const changed = mode !== goal.mode || budget !== goal.cycle_budget;
  const valid = Number.isInteger(budget) && budget >= 1 && budget <= MAX_CYCLES;

  return (
    <section className="card goal-section" aria-label="Execution">
      <h4>Execution</h4>
      <div className="goal-form-row">
        <label>
          Mode
          <select
            value={mode}
            disabled={busy || modeLocked}
            onChange={(e) => setMode(e.target.value as GoalMode)}
          >
            <option value="track_only">Track only</option>
            <option value="automatic">Automatic</option>
          </select>
        </label>
        {mode === "automatic" && (
          <label>
            Cycle limit (1–{MAX_CYCLES})
            <input
              type="number"
              min={1}
              max={MAX_CYCLES}
              value={budget}
              disabled={busy}
              onChange={(e) => setBudget(e.target.valueAsNumber)}
            />
          </label>
        )}
        <button
          type="button"
          disabled={busy || !changed || !valid}
          onClick={() =>
            onSave({
              ...(mode !== goal.mode ? { mode } : {}),
              ...(budget !== goal.cycle_budget ? { cycle_budget: budget } : {}),
            })
          }
        >
          Save
        </button>
      </div>
      <p className="muted small">
        {modeLocked
          ? "Pause the goal to switch mode. "
          : "Automatic lets an orchestrator assess evidence and create tasks. "}
        {mode === "automatic" && `${goal.cycles_used} of ${goal.cycle_budget} cycles used.`}
      </p>
    </section>
  );
}

/** Resuming with no cycles left needs a higher limit (goals spec 3.4). */
export function GoalExtendForm({
  goal,
  busy,
  onResume,
}: {
  goal: GoalDetail;
  busy: boolean;
  onResume: (cycleBudget: number) => void;
}) {
  const [budget, setBudget] = useState(Math.min(MAX_CYCLES, goal.cycles_used + 6));
  if (goal.cycles_used >= MAX_CYCLES) {
    return (
      <p className="card small">
        This goal has used all {MAX_CYCLES} cycles it can have. Switch it to Track only under
        Execution to continue it yourself.
      </p>
    );
  }
  const valid = Number.isInteger(budget) && budget > goal.cycles_used && budget <= MAX_CYCLES;
  return (
    <div className="card goal-inline-form">
      <p className="small">
        {goal.cycles_used} of {goal.cycle_budget} cycles used. Raise the limit to resume this goal.
      </p>
      <div className="goal-form-row">
        <label>
          New cycle limit ({goal.cycles_used + 1}–{MAX_CYCLES})
          <input
            type="number"
            min={goal.cycles_used + 1}
            max={MAX_CYCLES}
            value={budget}
            onChange={(e) => setBudget(e.target.valueAsNumber)}
          />
        </label>
        <button
          type="button"
          className="primary"
          disabled={busy || !valid}
          onClick={() => onResume(budget)}
        >
          Raise limit and resume
        </button>
      </div>
    </div>
  );
}
