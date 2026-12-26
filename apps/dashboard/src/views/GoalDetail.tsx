import { type KeyboardEvent, useState } from "react";
import {
  api,
  type CriterionStatus,
  call,
  type EvidenceKind,
  type GoalCriterion,
  type GoalDetail as GoalDetailModel,
  type GoalSpecCompareResponse,
  type TaskState,
  type VerdictKind,
} from "../api";
import { DateChip } from "../DateChip";
import { actor } from "../format";
import { GoalStatusLabel } from "../GoalStatus";
import { budgetExhausted } from "../goals";
import { useLiveData } from "../live";
import { Markdown } from "../Markdown";
import { TaskStateBadge } from "../TaskStateBadge";
import { ExcludedItems } from "./GoalCriteria";
import { GoalExecution, GoalExtendForm } from "./GoalExecution";
import { GoalHistory } from "./GoalHistory";
import { GoalReview } from "./GoalReview";
import { projectHash } from "./Projects";

const STATUS_LABELS: Record<CriterionStatus, string> = {
  verified: "Verified",
  needs_review: "Needs review",
  open: "Open",
  proposed: "Proposed",
};

const EVIDENCE_LABELS: Record<EvidenceKind, string> = {
  external_check: "External check",
  task_artifact: "Task artifact",
  task_delivery: "Task delivery",
  independent_review: "Independent review",
  human_observation: "Human observation",
};

const VERDICT_LABELS: Record<VerdictKind, string> = {
  verify: "Verified",
  reject: "Rejected",
  revoke: "Revoked",
};

type Panel = "pause" | "escalate" | "cancel" | "extend" | "reopen";

function CriterionCoverageStrip({
  criteria,
  selectedId,
  onSelect,
}: {
  criteria: GoalCriterion[];
  selectedId: string | null;
  onSelect: (id: string) => void;
}) {
  if (criteria.length === 0) return null;

  function onKeyDown(e: KeyboardEvent<HTMLButtonElement>, idx: number) {
    if (e.key === "ArrowRight") {
      e.preventDefault();
      const next = criteria[(idx + 1) % criteria.length];
      if (next) onSelect(next.id);
    } else if (e.key === "ArrowLeft") {
      e.preventDefault();
      const prev = criteria[(idx - 1 + criteria.length) % criteria.length];
      if (prev) onSelect(prev.id);
    }
  }

  return (
    <div className="goal-coverage" role="group" aria-label="Criteria verification coverage">
      {criteria.map((c, idx) => (
        <button
          key={c.id}
          type="button"
          className={`goal-seg goal-seg-${c.status}${c.id === selectedId ? " is-selected" : ""}`}
          aria-pressed={c.id === selectedId}
          aria-label={`${c.outcome}: ${STATUS_LABELS[c.status]}${c.human_only ? " (human only)" : ""}`}
          title={`${c.outcome} — ${STATUS_LABELS[c.status]}${c.human_only ? " (human only)" : ""}`}
          onClick={() => onSelect(c.id)}
          onKeyDown={(e) => onKeyDown(e, idx)}
        />
      ))}
    </div>
  );
}

export function GoalDetail({
  project,
  goalId,
  onBack,
}: {
  project: string;
  goalId: string;
  onBack: () => void;
}) {
  const {
    data: goal,
    error,
    reload,
  } = useLiveData(
    (signal) =>
      call(
        api.GET("/api/goals/{goal_id}", {
          params: { path: { goal_id: goalId } },
          signal,
        }),
      ),
    [goalId],
  );
  const [showHistory, setShowHistory] = useState(false);
  const { data: historyPage, reload: reloadHistory } = useLiveData(
    (signal) =>
      showHistory
        ? call(
            api.GET("/api/goals/{goal_id}/history", {
              params: { path: { goal_id: goalId } },
              signal,
            }),
          )
        : Promise.resolve(null),
    [goalId, showHistory],
  );
  const { data: settingsPage } = useLiveData(
    (signal) =>
      goal?.mode === "automatic" && goal.state === "active"
        ? call(api.GET("/api/settings", { signal })).catch(() => null)
        : Promise.resolve(null),
    [goal?.mode, goal?.state],
  );
  const builtinOrchestratorDisabled =
    settingsPage?.settings?.some((s) => s.key === "orchestrator.enabled" && s.value === false) ??
    false;

  const [selectedCriterionId, setSelectedCriterionId] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);

  const [compare, setCompare] = useState<GoalSpecCompareResponse | null>(null);
  const [pauseReason, setPauseReason] = useState("");
  const [panel, setPanel] = useState<Panel | null>(null);
  const [cancelReason, setCancelReason] = useState("");
  const [escalateQuestion, setEscalateQuestion] = useState("");
  const [reopenReason, setReopenReason] = useState("");
  const [reopenCriteria, setReopenCriteria] = useState<string[]>([]);
  const [linkTaskId, setLinkTaskId] = useState("");

  const [evKind, setEvKind] = useState<EvidenceKind>("external_check");
  const [evTaskId, setEvTaskId] = useState("");
  const [evArtifactId, setEvArtifactId] = useState("");
  const [evReference, setEvReference] = useState("");
  const [evTestedRevision, setEvTestedRevision] = useState("");
  const [evSummary, setEvSummary] = useState("");
  const [verdictRationale, setVerdictRationale] = useState("");

  const togglePanel = (next: Panel) => setPanel((open) => (open === next ? null : next));

  /** Resolves true on success, so forms keep what was typed when the API refuses. */
  async function runAction(label: string, fn: () => Promise<unknown>): Promise<boolean> {
    setActionError(null);
    setNotice(null);
    setBusy(true);
    try {
      await fn();
      setNotice(label);
      reload();
      if (showHistory) reloadHistory();
      setPanel(null);
      return true;
    } catch (err) {
      setActionError((err as Error).message);
      return false;
    } finally {
      setBusy(false);
    }
  }

  if (error && !goal) {
    return (
      <p className="error" role="alert">
        Could not load goal: {error.message}{" "}
        <button type="button" className="link" onClick={reload}>
          Retry
        </button>
      </p>
    );
  }
  if (!goal) return <p className="muted">Loading goal…</p>;

  const criteria = goal.criteria ?? [];
  const evidence = goal.evidence ?? [];
  const verdicts = goal.verdicts ?? [];
  const linkedTasks = goal.tasks ?? [];
  const excludedSections = goal.source.excluded_sections ?? [];

  const selectedCriterion =
    criteria.find((c) => c.id === selectedCriterionId) ??
    criteria.find((c) => c.status === "needs_review") ??
    criteria.find((c) => c.status === "open") ??
    criteria[0] ??
    null;
  const criterionEvidence = selectedCriterion
    ? evidence.filter((e) => e.criterion_ids.includes(selectedCriterion.id))
    : [];
  const criterionVerdicts = selectedCriterion
    ? verdicts.filter((v) => v.criterion_id === selectedCriterion.id)
    : [];

  const taskById = new Map(linkedTasks.map((t) => [t.task_id, t]));
  // Newest first. A linked task's evidence counts only once the task has succeeded.
  const citedEvidence = criterionEvidence.find((e) => {
    const state = e.task_id ? taskById.get(e.task_id)?.task_state : null;
    return !state || state === "succeeded";
  });
  const criterionTasks = (selectedCriterion?.linked_task_ids ?? []).flatMap(
    (id) => taskById.get(id) ?? [],
  );

  const nonTerminalLaunched = linkedTasks.filter(
    (t) =>
      t.provenance === "launched_by_goal" &&
      !["succeeded", "failed", "cancelled"].includes(t.task_state ?? ""),
  );
  const allVerified = criteria.length > 0 && criteria.every((c) => c.status === "verified");
  const readyForFinalStep =
    (goal.state === "active" || goal.state === "paused") &&
    allVerified &&
    nonTerminalLaunched.length === 0;

  async function submitEvidence(g: GoalDetailModel, criterionId: string) {
    const taskEvidence = evKind === "task_artifact" || evKind === "task_delivery";
    const saved = await runAction("Evidence attached.", () =>
      call(
        api.POST("/api/goals/{goal_id}/evidence", {
          params: { path: { goal_id: g.id } },
          body: {
            kind: evKind,
            criterion_ids: [criterionId],
            task_id: (taskEvidence && evTaskId) || null,
            artifact_id: (evKind === "task_artifact" && evArtifactId.trim()) || null,
            reference: (!taskEvidence && evReference.trim()) || null,
            tested_revision: (!taskEvidence && evTestedRevision.trim()) || null,
            summary: evSummary.trim(),
          },
        }),
      ),
    );
    if (!saved) return;
    setEvSummary("");
    setEvReference("");
    setEvArtifactId("");
  }

  async function recordVerdict(g: GoalDetailModel, criterionId: string, verdict: VerdictKind) {
    const saved = await runAction(`${VERDICT_LABELS[verdict]}.`, () =>
      call(
        api.POST("/api/goals/{goal_id}/criteria/{criterion_id}/verdict", {
          params: { path: { goal_id: g.id, criterion_id: criterionId } },
          body: {
            verdict,
            rationale: verdictRationale.trim() || `Marked ${verdict} from dashboard`,
            evidence_id: verdict === "verify" ? (citedEvidence?.id ?? null) : null,
          },
        }),
      ),
    );
    if (saved) setVerdictRationale("");
  }

  const specDraft = goal.state === "draft" && goal.source.kind === "spec";
  const readyToActivate =
    goal.state === "draft" &&
    (!specDraft || (goal.criteria_review_state === "confirmed" && goal.criteria_confirmed));
  // An unconfirmed spec draft holds proposals: nothing to prove or verify yet.
  // Its lists are edited in the review panel, which replaces the criteria view.
  const proposalOpen =
    specDraft &&
    (goal.criteria_review_state === "proposed" ||
      (goal.criteria_review_state === "confirmed" && !goal.criteria_confirmed));
  const closed = goal.state === "completed" || goal.state === "cancelled";
  const openDecisions = goal.open_decisions ?? [];
  const blockingTaskIds = goal.blocking?.blocking_task_ids ?? [];
  const outOfCycles = goal.state === "paused" && budgetExhausted(goal);

  const resume = (cycleBudget?: number) =>
    runAction("Goal resumed.", () =>
      call(
        api.POST("/api/goals/{goal_id}/resume", {
          params: { path: { goal_id: goal.id } },
          body: { cycle_budget: cycleBudget, expected_version: goal.version },
        }),
      ),
    );

  return (
    <div className="goal-detail">
      <header className="goal-detail-head">
        <div>
          <p className="muted small">
            <button type="button" className="link" onClick={onBack}>
              ← All goals
            </button>{" "}
            · rev {goal.revision} ·{" "}
            <a href={`${projectHash(project, "graph")}?goal_id=${encodeURIComponent(goal.id)}`}>
              Work graph
            </a>
          </p>
          <h3>{goal.title}</h3>
          <div className="goal-badges">
            <GoalStatusLabel goal={goal} />
            <span className="badge">{goal.mode === "track_only" ? "track only" : "automatic"}</span>
            {goal.criteria_confirmed && (
              <span className="badge" title="Admin-confirmed criteria">
                Criteria confirmed
              </span>
            )}
          </div>
        </div>
        <div className="goal-actions">
          {goal.state === "draft" && (
            <>
              <button
                type="button"
                className="primary"
                disabled={busy || !readyToActivate}
                title={readyToActivate ? undefined : "Confirm the reviewed criteria first"}
                onClick={() =>
                  runAction("Goal activated.", () =>
                    call(
                      api.POST("/api/goals/{goal_id}/activate", {
                        params: { path: { goal_id: goal.id } },
                        body: { expected_version: goal.version },
                      }),
                    ),
                  )
                }
              >
                Activate
              </button>
              {!specDraft && !goal.criteria_confirmed && (
                <button
                  type="button"
                  disabled={busy}
                  onClick={() =>
                    runAction("Criteria confirmed.", () =>
                      call(
                        api.POST("/api/goals/{goal_id}/confirm-criteria", {
                          params: { path: { goal_id: goal.id } },
                          body: { confirmed: true, expected_version: goal.version },
                        }),
                      ),
                    )
                  }
                >
                  Confirm criteria
                </button>
              )}
            </>
          )}
          {goal.state === "active" && (
            <>
              <button type="button" disabled={busy} onClick={() => togglePanel("pause")}>
                Pause
              </button>
              <button type="button" disabled={busy} onClick={() => togglePanel("escalate")}>
                Ask in Inbox
              </button>
            </>
          )}
          {goal.state === "paused" && (
            <button
              type="button"
              className="primary"
              disabled={busy}
              onClick={() => (outOfCycles ? togglePanel("extend") : resume())}
            >
              Resume
            </button>
          )}
          {readyForFinalStep &&
            goal.source.kind === "spec" &&
            (goal.spec_update_status === "required" || goal.spec_update_status === "failed") && (
              <button
                type="button"
                className="primary"
                disabled={busy}
                onClick={() =>
                  runAction("Source spec update dispatched.", () =>
                    call(
                      api.POST("/api/tasks", {
                        body: {
                          project: goal.project,
                          title: "Update source spec",
                          goal_id: goal.id,
                          goal_spec_update_version: goal.version,
                        },
                      }),
                    ),
                  )
                }
              >
                {goal.spec_update_status === "failed"
                  ? "Retry spec update"
                  : "Create spec update task"}{" "}
                (merged PR required)
              </button>
            )}
          {readyForFinalStep &&
            (goal.source.kind !== "spec" || goal.spec_update_status === "merged") && (
              <button
                type="button"
                className="primary"
                disabled={busy}
                onClick={() =>
                  runAction("Goal completed.", () =>
                    call(
                      api.POST("/api/goals/{goal_id}/complete", {
                        params: { path: { goal_id: goal.id } },
                        body: { expected_version: goal.version },
                      }),
                    ),
                  )
                }
              >
                Complete goal
              </button>
            )}
          {!closed && (
            <button type="button" disabled={busy} onClick={() => togglePanel("cancel")}>
              Cancel goal
            </button>
          )}
          {closed && (
            <button type="button" disabled={busy} onClick={() => togglePanel("reopen")}>
              Reopen
            </button>
          )}
        </div>
      </header>

      <dl className="goal-facts">
        <div className="goal-fact-next">
          <dt>Next</dt>
          <dd>{goal.next_action ?? (closed ? "Nothing — this goal is closed" : "—")}</dd>
        </div>
        <div>
          <dt>Verified</dt>
          <dd>
            {specDraft && !goal.criteria_confirmed
              ? "Nothing pending until the criteria are confirmed"
              : `${goal.verified_count} of ${goal.total_criteria}`}
          </dd>
        </div>
        {goal.mode === "automatic" && (
          <div>
            <dt>Cycles used</dt>
            <dd>
              {goal.cycles_used} of {goal.cycle_budget}
            </dd>
          </div>
        )}
        <div>
          <dt>Latest change</dt>
          <dd>
            {goal.latest_change} <DateChip at={goal.updated_at} />
          </dd>
        </div>
      </dl>

      {notice && (
        <p className="notice" role="status">
          {notice}
        </p>
      )}
      {actionError && (
        <p className="error" role="alert">
          {actionError}
        </p>
      )}

      {(openDecisions.length > 0 || blockingTaskIds.length > 0) && (
        <div className="goal-banner goal-banner-blocked" role="status">
          <strong>Blocked</strong>
          <ul className="goal-ev-list">
            {openDecisions.map((d) => (
              <li key={d.id}>
                {d.question} <a href="#inbox">Answer in Inbox</a>
              </li>
            ))}
            {blockingTaskIds.map((id) => (
              <li key={id}>
                Task needs attention:{" "}
                <a href={`#tasks/${id}`}>{taskById.get(id)?.task_title ?? id.slice(0, 8)}</a>
              </li>
            ))}
          </ul>
        </div>
      )}

      {goal.state === "active" && goal.mode === "automatic" && goal.pending_retry_at && (
        <p className="notice small" role="status">
          Previous cycle aborted before model spend; next retry scheduled at{" "}
          <DateChip at={goal.pending_retry_at} />.
        </p>
      )}

      {goal.state === "active" &&
        goal.mode === "automatic" &&
        goal.pending_assessment &&
        builtinOrchestratorDisabled && (
          <p className="notice small" role="status">
            The built-in orchestrator is disabled in <a href="#settings">Settings</a>. This
            Automatic goal is queued for an external MCP orchestrator (or enable the built-in
            orchestrator to run cycles automatically).
          </p>
        )}

      {panel === "pause" && (
        <div className="card goal-inline-form">
          <label>
            Pause reason (optional)
            <input
              type="text"
              value={pauseReason}
              onChange={(e) => setPauseReason(e.target.value)}
            />
          </label>
          <button
            type="button"
            className="primary"
            disabled={busy}
            onClick={() =>
              runAction("Goal paused.", () =>
                call(
                  api.POST("/api/goals/{goal_id}/pause", {
                    params: { path: { goal_id: goal.id } },
                    body: {
                      reason: pauseReason.trim() || null,
                      expected_version: goal.version,
                    },
                  }),
                ),
              ).then((ok) => ok && setPauseReason(""))
            }
          >
            Confirm pause
          </button>
        </div>
      )}

      {panel === "extend" && outOfCycles && (
        <GoalExtendForm goal={goal} busy={busy} onResume={resume} />
      )}

      {panel === "cancel" && !closed && (
        <div className="card goal-inline-form">
          <p className="small">
            Cancelling stops new work and closes open questions. Linked tasks keep running, and you
            can reopen the goal later.
          </p>
          <label>
            Reason (optional)
            <input
              type="text"
              value={cancelReason}
              onChange={(e) => setCancelReason(e.target.value)}
            />
          </label>
          <button
            type="button"
            className="danger"
            disabled={busy}
            onClick={() =>
              runAction("Goal cancelled.", () =>
                call(
                  api.POST("/api/goals/{goal_id}/cancel", {
                    params: { path: { goal_id: goal.id } },
                    body: {
                      reason: cancelReason.trim() || null,
                      expected_version: goal.version,
                    },
                  }),
                ),
              ).then((ok) => ok && setCancelReason(""))
            }
          >
            Confirm cancel
          </button>
        </div>
      )}

      {panel === "escalate" && (
        <div className="card goal-inline-form">
          <label>
            Question for human operator (sent to Inbox)
            <textarea
              rows={2}
              value={escalateQuestion}
              onChange={(e) => setEscalateQuestion(e.target.value)}
            />
          </label>
          <button
            type="button"
            className="primary"
            disabled={busy || !escalateQuestion.trim()}
            onClick={() =>
              runAction("Escalated to Inbox.", () =>
                call(
                  api.POST("/api/goals/{goal_id}/escalate", {
                    params: { path: { goal_id: goal.id } },
                    body: { question: escalateQuestion.trim() },
                  }),
                ),
              ).then((ok) => ok && setEscalateQuestion(""))
            }
          >
            Send to Inbox
          </button>
        </div>
      )}

      {panel === "reopen" && (
        <div className="card goal-inline-form">
          <label>
            Reason for reopening
            <input
              type="text"
              value={reopenReason}
              onChange={(e) => setReopenReason(e.target.value)}
              placeholder="Why is this goal being reopened?"
            />
          </label>
          {goal.state === "completed" && (
            <fieldset className="goal-fieldset">
              <legend>Select criteria to reset to open</legend>
              {criteria.map((c) => (
                <label key={c.id} className="check small">
                  <input
                    type="checkbox"
                    checked={reopenCriteria.includes(c.id)}
                    onChange={(e) =>
                      setReopenCriteria((prev) =>
                        e.target.checked ? [...prev, c.id] : prev.filter((x) => x !== c.id),
                      )
                    }
                  />
                  {c.outcome}
                </label>
              ))}
            </fieldset>
          )}
          <button
            type="button"
            className="primary"
            disabled={
              busy ||
              !reopenReason.trim() ||
              (goal.state === "completed" && reopenCriteria.length === 0)
            }
            onClick={() =>
              runAction("Goal reopened.", () =>
                call(
                  api.POST("/api/goals/{goal_id}/reopen", {
                    params: { path: { goal_id: goal.id } },
                    body: {
                      reason: reopenReason.trim(),
                      criterion_ids: reopenCriteria,
                      expected_version: goal.version,
                    },
                  }),
                ),
              ).then((ok) => {
                if (!ok) return;
                setReopenReason("");
                setReopenCriteria([]);
              })
            }
          >
            Confirm reopen
          </button>
        </div>
      )}

      {specDraft && <GoalReview goal={goal} busy={busy} run={runAction} />}

      {!proposalOpen && (
        <>
          <CriterionCoverageStrip
            criteria={criteria}
            selectedId={selectedCriterion?.id ?? null}
            onSelect={setSelectedCriterionId}
          />

          <div className="goal-split">
            <section className="card goal-criteria-list" aria-label="Acceptance criteria">
              <h4>Criteria ({criteria.length})</h4>
              <ul className="goal-crit-ul">
                {criteria.map((c) => (
                  <li key={c.id}>
                    <button
                      type="button"
                      className={`goal-crit-row${selectedCriterion?.id === c.id ? " is-selected" : ""}`}
                      onClick={() => setSelectedCriterionId(c.id)}
                    >
                      <span className={`goal-status goal-crit-${c.status}`}>
                        {STATUS_LABELS[c.status]}
                      </span>
                      <span className="goal-crit-title">{c.outcome}</span>
                      {c.human_only && <span className="muted small">human only</span>}
                    </button>
                  </li>
                ))}
              </ul>
            </section>

            {selectedCriterion && (
              <section className="card goal-criterion-pane" aria-label="Selected criterion details">
                <header className="goal-criterion-head">
                  <h4>{selectedCriterion.outcome}</h4>
                  <span className={`goal-status goal-crit-${selectedCriterion.status}`}>
                    {STATUS_LABELS[selectedCriterion.status]}
                  </span>
                </header>
                {selectedCriterion.evidence_requirement && (
                  <p className="muted small">
                    <strong>Required evidence:</strong> {selectedCriterion.evidence_requirement}
                  </p>
                )}
                {selectedCriterion.source_ref && (
                  <p className="muted small">
                    <strong>Source ref:</strong> {selectedCriterion.source_ref}
                  </p>
                )}
                {selectedCriterion.human_only && (
                  <p className="notice small">
                    This criterion is marked <strong>human only</strong> and can only be verified by
                    an admin.
                  </p>
                )}

                {criterionTasks.length > 0 && (
                  <>
                    <h5>Work ({criterionTasks.length})</h5>
                    <ul className="goal-task-ul">
                      {criterionTasks.map((t) => (
                        <li key={t.task_id} className="goal-task-row small">
                          <a href={`#tasks/${t.task_id}`}>
                            {t.task_title ?? t.task_id.slice(0, 8)}
                          </a>
                          {t.task_state && <TaskStateBadge state={t.task_state as TaskState} />}
                        </li>
                      ))}
                    </ul>
                  </>
                )}

                <h5>Evidence ({criterionEvidence.length})</h5>
                {criterionEvidence.length === 0 ? (
                  <p className="muted small">No evidence attached yet.</p>
                ) : (
                  <ul className="goal-ev-list">
                    {criterionEvidence.map((ev) => (
                      <li key={ev.id} className="small">
                        <span className="badge">{EVIDENCE_LABELS[ev.kind]}</span> {ev.summary}{" "}
                        {ev.task_id && (
                          <a href={`#tasks/${ev.task_id}`}>task {ev.task_id.slice(0, 8)}</a>
                        )}{" "}
                        {ev.reference && <code>{ev.reference}</code>}{" "}
                        <span className="muted">
                          · <DateChip at={ev.created_at} />
                        </span>
                      </li>
                    ))}
                  </ul>
                )}

                {!closed && selectedCriterion.status !== "proposed" && (
                  <details className="goal-disclosure">
                    <summary>Attach evidence</summary>
                    <div className="goal-inline-form">
                      <label>
                        Kind
                        <select
                          value={evKind}
                          onChange={(e) => setEvKind(e.target.value as EvidenceKind)}
                        >
                          <option value="external_check">
                            External check / pre-existing proof
                          </option>
                          <option value="task_artifact">Task artifact</option>
                          <option value="task_delivery">Task delivery</option>
                          <option value="independent_review">Independent review</option>
                          <option value="human_observation">Human observation (admin only)</option>
                        </select>
                      </label>
                      {(evKind === "task_artifact" || evKind === "task_delivery") && (
                        <div className="goal-form-row">
                          <label>
                            Linked task
                            <select value={evTaskId} onChange={(e) => setEvTaskId(e.target.value)}>
                              <option value="">Choose a task…</option>
                              {linkedTasks.map((t) => (
                                <option key={t.task_id} value={t.task_id}>
                                  {t.task_title ?? t.task_id.slice(0, 8)}
                                </option>
                              ))}
                            </select>
                          </label>
                          {evKind === "task_artifact" && (
                            <label>
                              Artifact ID
                              <input
                                type="text"
                                value={evArtifactId}
                                onChange={(e) => setEvArtifactId(e.target.value)}
                              />
                            </label>
                          )}
                        </div>
                      )}
                      {(evKind === "external_check" || evKind === "independent_review") && (
                        <div className="goal-form-row">
                          <label>
                            Reference (URL, commit SHA, or check ID)
                            <input
                              type="text"
                              value={evReference}
                              onChange={(e) => setEvReference(e.target.value)}
                            />
                          </label>
                          <label>
                            Tested revision (optional)
                            <input
                              type="text"
                              value={evTestedRevision}
                              onChange={(e) => setEvTestedRevision(e.target.value)}
                            />
                          </label>
                        </div>
                      )}
                      <label>
                        Summary
                        <textarea
                          rows={2}
                          value={evSummary}
                          onChange={(e) => setEvSummary(e.target.value)}
                          placeholder="What does this evidence prove?"
                        />
                      </label>
                      <button
                        type="button"
                        disabled={
                          busy ||
                          !evSummary.trim() ||
                          ((evKind === "task_artifact" || evKind === "task_delivery") && !evTaskId)
                        }
                        onClick={() => submitEvidence(goal, selectedCriterion.id)}
                      >
                        Submit evidence
                      </button>
                    </div>
                  </details>
                )}

                <h5>Verdicts ({criterionVerdicts.length})</h5>
                {criterionVerdicts.length > 0 && (
                  <ul className="goal-ev-list">
                    {criterionVerdicts.map((v) => (
                      <li key={v.id} className="small">
                        <span className="badge">{VERDICT_LABELS[v.verdict]}</span> {v.rationale}{" "}
                        <span className="muted">
                          · {actor(v.reviewer)} · <DateChip at={v.created_at} />
                        </span>
                      </li>
                    ))}
                  </ul>
                )}

                {!closed && selectedCriterion.status !== "proposed" && (
                  <div className="goal-verdict-box">
                    <p className="muted small">
                      {citedEvidence
                        ? `Verifying cites the newest usable evidence: ${citedEvidence.summary}`
                        : criterionEvidence.length > 0
                          ? "The evidence can verify this once its task has succeeded."
                          : "Attach evidence before verifying."}
                    </p>
                    <input
                      type="text"
                      aria-label="Verdict rationale"
                      value={verdictRationale}
                      onChange={(e) => setVerdictRationale(e.target.value)}
                      placeholder="Verdict rationale…"
                    />
                    <div className="goal-inline-actions">
                      <button
                        type="button"
                        className="primary compact"
                        disabled={busy || !citedEvidence}
                        onClick={() => recordVerdict(goal, selectedCriterion.id, "verify")}
                      >
                        Verify
                      </button>
                      {selectedCriterion.status === "needs_review" && (
                        <button
                          type="button"
                          className="compact"
                          disabled={busy}
                          onClick={() => recordVerdict(goal, selectedCriterion.id, "reject")}
                        >
                          Reject
                        </button>
                      )}
                      {selectedCriterion.status === "verified" && (
                        <button
                          type="button"
                          className="compact"
                          disabled={busy}
                          onClick={() => recordVerdict(goal, selectedCriterion.id, "revoke")}
                        >
                          Revoke
                        </button>
                      )}
                    </div>
                  </div>
                )}
              </section>
            )}
          </div>
        </>
      )}

      <section className="card goal-section">
        <header className="goal-section-head">
          <h4>Linked tasks ({linkedTasks.length})</h4>
          <a href={`${projectHash(project, "graph")}?goal_id=${encodeURIComponent(goal.id)}`}>
            Open in Graph
          </a>
        </header>
        {linkedTasks.length === 0 ? (
          <p className="muted small">No linked tasks yet.</p>
        ) : (
          <ul className="goal-task-ul">
            {linkedTasks.map((t) => (
              <li key={t.task_id} className="goal-task-row">
                <a href={`#tasks/${t.task_id}`}>{t.task_title ?? t.task_id.slice(0, 8)}</a>
                {t.task_state && <TaskStateBadge state={t.task_state as TaskState} />}
                <span className="muted small">
                  {t.provenance === "launched_by_goal" ? "created for this goal" : "linked"}
                </span>
                {!closed &&
                  (goal.spec_update_task_id !== t.task_id ||
                    goal.spec_update_status !== "pending") && (
                    <button
                      type="button"
                      className="link small"
                      disabled={busy}
                      onClick={() =>
                        runAction("Task unlinked.", () =>
                          call(
                            api.DELETE("/api/goals/{goal_id}/tasks/{task_id}", {
                              params: { path: { goal_id: goal.id, task_id: t.task_id } },
                            }),
                          ),
                        )
                      }
                    >
                      Unlink
                    </button>
                  )}
              </li>
            ))}
          </ul>
        )}
        {!closed && (
          <div className="goal-form-row">
            <input
              type="text"
              value={linkTaskId}
              onChange={(e) => setLinkTaskId(e.target.value)}
              placeholder="Existing task ID to link…"
            />
            <button
              type="button"
              className="compact"
              disabled={busy || !linkTaskId.trim()}
              onClick={() => {
                const id = linkTaskId.trim();
                runAction("Task linked.", () =>
                  call(
                    api.POST("/api/goals/{goal_id}/tasks", {
                      params: { path: { goal_id: goal.id } },
                      body: { task_id: id, criterion_ids: [] },
                    }),
                  ),
                ).then((ok) => ok && setLinkTaskId(""));
              }}
            >
              Link task
            </button>
          </div>
        )}
      </section>

      {!closed && (
        <GoalExecution
          key={`${goal.mode}-${goal.cycle_budget}`}
          goal={goal}
          busy={busy}
          onSave={(change) =>
            runAction("Execution updated.", () =>
              call(
                api.PATCH("/api/goals/{goal_id}/mode", {
                  params: { path: { goal_id: goal.id } },
                  body: { ...change, expected_version: goal.version },
                }),
              ),
            )
          }
        />
      )}

      <section className="card goal-section">
        <header className="goal-section-head">
          <h4>Source</h4>
          {goal.source.kind === "spec" && (
            <button
              type="button"
              className="compact"
              disabled={busy}
              onClick={async () => {
                setActionError(null);
                setBusy(true);
                try {
                  const res = await call(
                    api.GET("/api/goals/{goal_id}/compare", {
                      params: { path: { goal_id: goal.id } },
                    }),
                  );
                  setCompare(res);
                } catch (err) {
                  setActionError((err as Error).message);
                } finally {
                  setBusy(false);
                }
              }}
            >
              Compare with latest
            </button>
          )}
        </header>
        {goal.source.path && (
          <p className="small">
            {goal.source.kind === "spec" ? (
              <a
                href={`${projectHash(project, "specs")}?path=${encodeURIComponent(goal.source.path)}`}
              >
                <code>{goal.source.path}</code>
              </a>
            ) : (
              <code>{goal.source.path}</code>
            )}
            {goal.source.commit_sha && (
              <>
                {" "}
                @ <code>{goal.source.commit_sha.slice(0, 12)}</code>
              </>
            )}
            {goal.source.section && <> · Section {goal.source.section}</>}
          </p>
        )}
        {excludedSections.length > 0 && (
          <p className="muted small">Excluded sections: {excludedSections.join(", ")}</p>
        )}
        {!proposalOpen && (
          <ExcludedItems
            items={goal.source.excluded_items ?? []}
            omitted={goal.source.omitted_items}
          />
        )}
        {compare && (
          <div className="goal-compare">
            {compare.error ? (
              <p className="error small">{compare.error}</p>
            ) : (
              <>
                <p className="small">
                  {compare.changed
                    ? `Spec changed at ${compare.latest_commit?.slice(0, 12)}.`
                    : `Up to date with ${compare.latest_commit?.slice(0, 12)}.`}
                </p>
                {compare.diff && <pre className="goal-diff">{compare.diff}</pre>}
              </>
            )}
          </div>
        )}
        {goal.source.excerpt && (
          <details className="goal-disclosure">
            <summary>Pinned source text</summary>
            <div className="goal-source-body">
              <Markdown>{goal.source.excerpt}</Markdown>
            </div>
          </details>
        )}
        {!goal.source.excerpt && goal.source.objective && (
          <details className="goal-disclosure">
            <summary>Pinned source text</summary>
            <pre className="goal-source-body">{goal.source.objective}</pre>
          </details>
        )}
      </section>

      {goal.final_report && (
        <section className="card goal-section">
          <h4>Final report</h4>
          {goal.final_report.spec_update_task_id && (
            <a href={`#tasks/${goal.final_report.spec_update_task_id}`}>Source spec update</a>
          )}
          <p className="small">
            Completed by <strong>{goal.final_report.completed_by}</strong> on{" "}
            <DateChip at={goal.final_report.completed_at} /> (revision {goal.final_report.revision},{" "}
            {goal.final_report.criteria.length} verified criteria,{" "}
            {goal.final_report.evidence.length} evidence records).
          </p>
        </section>
      )}

      <section className="card goal-section">
        <details
          open={showHistory}
          onToggle={(e) => setShowHistory((e.target as HTMLDetailsElement).open)}
        >
          <summary>History</summary>
          {historyPage ? (
            <GoalHistory items={historyPage.items} criteria={criteria} />
          ) : (
            <p className="muted small">Loading history…</p>
          )}
        </details>
      </section>
    </div>
  );
}
