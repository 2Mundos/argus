import { useState } from "react";
import {
  api,
  type GoalConfirmCriteria as Confirmation,
  call,
  type GoalDetail,
  type GoalExcludedItem,
  type ReviewedCriterion,
} from "../api";
import {
  CriteriaEditor,
  type CriteriaSplit,
  cleanGoalCriteria,
  criterionDraft,
  ExcludedItems,
  emptyCriterion,
  excludeCriterion,
  restoreItem,
} from "./GoalCriteria";

type Run = (label: string, fn: () => Promise<unknown>) => Promise<boolean>;

/** What a spec draft needs before it can start: an agent's review of its criteria,
 * then the admin's confirmation (goals spec 3.1.2). */
export function GoalReview({ goal, busy, run }: { goal: GoalDetail; busy: boolean; run: Run }) {
  const review = goal.criteria_review;
  const state = goal.criteria_review_state;
  const start = () =>
    run("Criteria review started.", () =>
      call(
        api.POST("/api/goals/{goal_id}/criteria-review", {
          params: { path: { goal_id: goal.id } },
          body: { expected_version: goal.version },
        }),
      ),
    );
  const taskLink = review && <a href={`#tasks/${review.task_id}`}>Open the review task</a>;

  const confirm = (body: Omit<Confirmation, "expected_version" | "confirmed">, version: number) =>
    call(
      api.POST("/api/goals/{goal_id}/confirm-criteria", {
        params: { path: { goal_id: goal.id } },
        body: { ...body, confirmed: true, expected_version: version },
      }),
    );

  if (state === "proposed" && review)
    // Edits belong to one proposal: a new review starts from its own lists.
    return (
      <ReviewedLists
        key={review.task_id}
        goal={goal}
        initial={{
          criteria: (review.criteria ?? []).map(criterionDraft),
          excluded: review.excluded_items ?? [],
        }}
        busy={busy}
        onReviewAgain={start}
        onConfirm={(criteria, excluded_items) =>
          run("Criteria confirmed.", () => confirm({ criteria, excluded_items }, goal.version))
        }
      />
    );
  if (state === "confirmed" && !goal.criteria_confirmed) {
    const criteria = (goal.criteria ?? []).map(criterionDraft);
    const excluded = goal.source.excluded_items ?? [];
    // Another edit to these lists reloads the form instead of being overwritten.
    const saved = JSON.stringify([criteria.map(({ key: _, ...c }) => c), excluded]);
    return (
      <ReviewedLists
        key={saved}
        goal={goal}
        initial={{ criteria, excluded }}
        busy={busy}
        onReviewAgain={start}
        onConfirm={(edits, excluded_items) =>
          run("Criteria confirmed.", async () => {
            const edited = await call(
              api.PATCH("/api/goals/{goal_id}", {
                params: { path: { goal_id: goal.id } },
                body: {
                  criteria: edits.map(({ met_evidence: _, ...c }) => c),
                  source: { ...goal.source, excluded_items },
                  expected_version: goal.version,
                },
              }),
            );
            return confirm({}, edited.version);
          })
        }
      />
    );
  }
  return (
    <section className="card goal-section" aria-label="Criteria review">
      <h4>Criteria review</h4>
      {state === "running" && review && (
        <p role="status">
          {review.task_state === "blocked"
            ? `The review is blocked: ${review.block_reason ?? "see its task"}.`
            : "An agent is checking the proposed criteria against the repository."}{" "}
          {taskLink}
        </p>
      )}
      {state === "failed" && review && (
        <p className="error" role="alert">
          The goal stays a draft: {review.error}. {taskLink}
        </p>
      )}
      {state === "confirmed" && (
        <>
          <p>The reviewed criteria are confirmed. Activate the goal, or change them first.</p>
          <div className="goal-inline-actions">
            <button type="button" disabled={busy} onClick={start}>
              Review again
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={() =>
                run("Confirmation withdrawn.", () =>
                  call(
                    api.POST("/api/goals/{goal_id}/confirm-criteria", {
                      params: { path: { goal_id: goal.id } },
                      body: { confirmed: false, expected_version: goal.version },
                    }),
                  ),
                )
              }
            >
              Withdraw and edit
            </button>
          </div>
        </>
      )}
      {(state === "required" || state === "failed") && (
        <>
          <p className="muted small">
            An agent sorts requirements from context and cites evidence for what the repository
            already does. It runs as a separate task on a subscription account, never on a paid API
            key. Nothing becomes pending until you confirm the result.
          </p>
          <button type="button" className="primary" disabled={busy} onClick={start}>
            {state === "failed" ? "Start the review again" : "Start criteria review"}
          </button>
        </>
      )}
    </section>
  );
}

/** The reviewed criteria and excluded items, editable until they are confirmed. */
function ReviewedLists({
  goal,
  initial,
  busy,
  onConfirm,
  onReviewAgain,
}: {
  goal: GoalDetail;
  initial: CriteriaSplit;
  busy: boolean;
  onConfirm: (criteria: ReviewedCriterion[], excluded: GoalExcludedItem[]) => void;
  onReviewAgain: () => void;
}) {
  const review = goal.criteria_review;
  const [split, setSplit] = useState(initial);
  const { criteria, excluded } = split;
  const stated = criteria.filter((c) => c.outcome.trim());
  const met = stated.filter((c) => c.met_evidence?.length).length;

  const confirm = () =>
    onConfirm(
      cleanGoalCriteria(stated).map((c, i) => ({
        ...c,
        id: stated[i]?.id ?? null,
        met_evidence: stated[i]?.met_evidence ?? [],
      })),
      excluded,
    );

  return (
    <section className="card goal-section" aria-label="Criteria review">
      <header className="goal-section-head">
        <h4>Reviewed criteria ({stated.length})</h4>
        {review && <a href={`#tasks/${review.task_id}`}>Open the review task</a>}
      </header>
      {review?.summary && <p>{review.summary}</p>}
      {goal.criteria_review_state === "proposed" ? (
        <p className="muted small">
          {met} already met, with cited evidence
          {review?.checked_commit && (
            <>
              {" "}
              at <code>{review.checked_commit.slice(0, 12)}</code>
            </>
          )}
          ; {stated.length - met} open. Edit, remove or restore items, then confirm. Items marked
          already met still need verification.
        </p>
      ) : (
        <p className="muted small">
          Edit, remove or restore items, then confirm again. Unchanged criteria keep their evidence.
        </p>
      )}
      <CriteriaEditor
        criteria={criteria}
        onUpdate={(index, patch) =>
          setSplit((prev) => ({
            ...prev,
            criteria: prev.criteria.map((c, i) => (i === index ? { ...c, ...patch } : c)),
          }))
        }
        onRemove={(index) => setSplit((prev) => excludeCriterion(prev, index))}
        onAdd={() =>
          setSplit((prev) => ({ ...prev, criteria: [...prev.criteria, emptyCriterion()] }))
        }
      />
      <ExcludedItems
        items={excluded}
        omitted={goal.source.omitted_items}
        onRestore={(index) => setSplit((prev) => restoreItem(prev, index))}
      />
      <div className="goal-inline-actions">
        <button type="button" disabled={busy} onClick={onReviewAgain}>
          Review again
        </button>
        <button
          type="button"
          className="primary"
          disabled={busy || stated.length === 0}
          onClick={confirm}
        >
          Confirm criteria
        </button>
      </div>
    </section>
  );
}
