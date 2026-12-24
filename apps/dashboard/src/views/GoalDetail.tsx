import { type KeyboardEvent, useState } from "react";
import {
  api,
  type CriterionStatus,
  call,
  type EvidenceKind,
  type GoalCriterion,
  type GoalDetail as GoalDetailModel,
  type GoalMode,
  type GoalSpecCompareResponse,
  type TaskState,
  type VerdictKind,
} from "../api";
import { DateChip } from "../DateChip";
import { useLiveData } from "../live";
import { Markdown } from "../Markdown";
import { TaskStateBadge } from "../TaskStateBadge";
import { projectHash } from "./Projects";

const STATUS_LABELS: Record<CriterionStatus, string> = {
  verified: "Verified",
  needs_review: "Needs review",
  open: "Open",
};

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
  const [showPause, setShowPause] = useState(false);
  const [showEscalate, setShowEscalate] = useState(false);
  const [escalateQuestion, setEscalateQuestion] = useState("");
  const [showReopen, setShowReopen] = useState(false);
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

  async function runAction(label: string, fn: () => Promise<unknown>) {
    setActionError(null);
    setNotice(null);
    setBusy(true);
    try {
      await fn();
      setNotice(label);
      reload();
      if (showHistory) reloadHistory();
    } catch (err) {
      setActionError((err as Error).message);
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
    criteria.find((c) => c.id === selectedCriterionId) ?? criteria[0] ?? null;
  const criterionEvidence = selectedCriterion
    ? evidence.filter((e) => e.criterion_ids.includes(selectedCriterion.id))
    : [];
  const criterionVerdicts = selectedCriterion
    ? verdicts.filter((v) => v.criterion_id === selectedCriterion.id)
    : [];

  const nonTerminalLaunched = linkedTasks.filter(
    (t) =>
      t.provenance === "launched_by_goal" &&
      !["succeeded", "failed", "cancelled"].includes(t.task_state ?? ""),
  );
  const allVerified = criteria.length > 0 && criteria.every((c) => c.status === "verified");
  const canComplete =
    (goal.state === "active" || goal.state === "paused") &&
    allVerified &&
    nonTerminalLaunched.length === 0;

  async function submitEvidence(g: GoalDetailModel, criterionId: string) {
    await runAction("Evidence attached.", () =>
      call(
        api.POST("/api/goals/{goal_id}/evidence", {
          params: { path: { goal_id: g.id } },
          body: {
            kind: evKind,
            criterion_ids: [criterionId],
            task_id: evTaskId.trim() || null,
            artifact_id: evArtifactId.trim() || null,
            reference: evReference.trim() || null,
            tested_revision: evTestedRevision.trim() || null,
            summary: evSummary.trim(),
          },
        }),
      ),
    );
    setEvSummary("");
    setEvReference("");
    setEvArtifactId("");
  }

  async function recordVerdict(g: GoalDetailModel, criterionId: string, verdict: VerdictKind) {
    const latestEv = evidence.filter((e) => e.criterion_ids.includes(criterionId)).at(-1);
    await runAction(`Recorded verdict: ${verdict}.`, () =>
      call(
        api.POST("/api/goals/{goal_id}/criteria/{criterion_id}/verdict", {
          params: { path: { goal_id: g.id, criterion_id: criterionId } },
          body: {
            verdict,
            rationale: verdictRationale.trim() || `Marked ${verdict} from dashboard`,
            evidence_id: verdict === "verify" ? (latestEv?.id ?? null) : null,
          },
        }),
      ),
    );
    setVerdictRationale("");
  }

  const blockingDecisionId = goal.blocking?.decision_ids?.[0];
  const blockingTaskId = goal.blocking?.blocking_task_ids?.[0];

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
            <span className={`badge goal-state-${goal.state}`}>{goal.state}</span>
            <span className="badge">{goal.mode === "track_only" ? "track only" : "automatic"}</span>
            <span className="muted small">
              {goal.verified_count} of {goal.total_criteria} verified
            </span>
            <span className="muted small">
              Cycles: {goal.cycles_used} / {goal.cycle_budget}
            </span>
            {goal.last_cycle_outcome && (
              <span className="muted small">Last cycle: {goal.last_cycle_outcome}</span>
            )}
            {goal.pending_assessment && (
              <span className="badge" title="Pending orchestrator assessment">
                {goal.pending_retry_at ? "Retry queued" : "Assessment queued"}
              </span>
            )}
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
                disabled={busy}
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
              {!goal.criteria_confirmed && (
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
              <button type="button" disabled={busy} onClick={() => setShowPause((v) => !v)}>
                Pause
              </button>
              <button type="button" disabled={busy} onClick={() => setShowEscalate((v) => !v)}>
                Escalate
              </button>
            </>
          )}
          {goal.state === "paused" && (
            <button
              type="button"
              className="primary"
              disabled={busy}
              onClick={() =>
                runAction("Goal resumed.", () =>
                  call(
                    api.POST("/api/goals/{goal_id}/resume", {
                      params: { path: { goal_id: goal.id } },
                      body: { expected_version: goal.version },
                    }),
                  ),
                )
              }
            >
              Resume
            </button>
          )}
          {canComplete && (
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
          {(goal.state === "draft" || goal.state === "active" || goal.state === "paused") && (
            <button
              type="button"
              disabled={busy}
              onClick={() =>
                runAction("Goal cancelled.", () =>
                  call(
                    api.POST("/api/goals/{goal_id}/cancel", {
                      params: { path: { goal_id: goal.id } },
                      body: {
                        reason: "Cancelled from dashboard",
                        expected_version: goal.version,
                      },
                    }),
                  ),
                )
              }
            >
              Cancel
            </button>
          )}
          {(goal.state === "completed" || goal.state === "cancelled") && (
            <button type="button" disabled={busy} onClick={() => setShowReopen((v) => !v)}>
              Reopen
            </button>
          )}
          {(goal.state === "draft" || goal.state === "active" || goal.state === "paused") && (
            <select
              aria-label="Execution mode"
              value={goal.mode}
              disabled={busy}
              onChange={(e) => {
                const nextMode = e.target.value as GoalMode;
                runAction(`Mode switched to ${nextMode}.`, () =>
                  call(
                    api.PATCH("/api/goals/{goal_id}/mode", {
                      params: { path: { goal_id: goal.id } },
                      body: { mode: nextMode, expected_version: goal.version },
                    }),
                  ),
                );
              }}
            >
              <option value="track_only">Track only</option>
              <option value="automatic">Automatic</option>
            </select>
          )}
        </div>
      </header>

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

      {goal.idle_reason && goal.blocking && (
        <div className={`goal-banner goal-banner-${goal.idle_reason}`} role="status">
          <strong>{goal.idle_reason === "blocked" ? "Blocked:" : "Waiting:"}</strong>{" "}
          {goal.blocking.reason} {blockingDecisionId && <a href="#inbox">Answer in Inbox</a>}
          {blockingTaskId && (
            <>
              {" "}
              <a href={`#tasks/${blockingTaskId}`}>Open task {blockingTaskId.slice(0, 8)}</a>
            </>
          )}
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

      {goal.state === "paused" && goal.pause_reason && (
        <p className="notice small" role="status">
          Paused: {goal.pause_reason}
        </p>
      )}

      {showPause && (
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
            onClick={() => {
              setShowPause(false);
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
              );
            }}
          >
            Confirm pause
          </button>
        </div>
      )}

      {showEscalate && (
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
            onClick={() => {
              setShowEscalate(false);
              runAction("Escalated to Inbox.", () =>
                call(
                  api.POST("/api/goals/{goal_id}/escalate", {
                    params: { path: { goal_id: goal.id } },
                    body: { question: escalateQuestion.trim() },
                  }),
                ),
              );
              setEscalateQuestion("");
            }}
          >
            Send to Inbox
          </button>
        </div>
      )}

      {showReopen && (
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
            onClick={() => {
              setShowReopen(false);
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
              );
              setReopenReason("");
              setReopenCriteria([]);
            }}
          >
            Confirm reopen
          </button>
        </div>
      )}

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
                  <span className={`badge goal-crit-${c.status}`}>{STATUS_LABELS[c.status]}</span>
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
              <span className={`badge goal-crit-${selectedCriterion.status}`}>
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
                This criterion is marked <strong>human only</strong> and can only be verified by an
                admin.
              </p>
            )}

            <h5>Evidence ({criterionEvidence.length})</h5>
            {criterionEvidence.length === 0 ? (
              <p className="muted small">No typed evidence attached yet.</p>
            ) : (
              <ul className="goal-ev-list">
                {criterionEvidence.map((ev) => (
                  <li key={ev.id} className="small">
                    <span className="badge">{ev.kind}</span> {ev.summary}{" "}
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

            {goal.state !== "completed" && goal.state !== "cancelled" && (
              <details className="goal-disclosure">
                <summary>Attach typed evidence</summary>
                <div className="goal-inline-form">
                  <label>
                    Kind
                    <select
                      value={evKind}
                      onChange={(e) => setEvKind(e.target.value as EvidenceKind)}
                    >
                      <option value="external_check">External check / pre-existing proof</option>
                      <option value="task_artifact">Task artifact</option>
                      <option value="task_delivery">Task delivery</option>
                      <option value="independent_review">Independent review</option>
                      <option value="human_observation">Human observation (admin only)</option>
                    </select>
                  </label>
                  {(evKind === "task_artifact" || evKind === "task_delivery") && (
                    <div className="goal-form-row">
                      <label>
                        Task ID
                        <input
                          type="text"
                          value={evTaskId}
                          onChange={(e) => setEvTaskId(e.target.value)}
                        />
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
                    disabled={busy || !evSummary.trim()}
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
                    <span className="badge">{v.verdict}</span> {v.rationale}{" "}
                    <span className="muted">
                      · {v.reviewer} · <DateChip at={v.created_at} />
                    </span>
                  </li>
                ))}
              </ul>
            )}

            {goal.state !== "completed" && goal.state !== "cancelled" && (
              <div className="goal-verdict-box">
                <input
                  type="text"
                  value={verdictRationale}
                  onChange={(e) => setVerdictRationale(e.target.value)}
                  placeholder="Verdict rationale…"
                />
                <div className="goal-inline-actions">
                  <button
                    type="button"
                    className="primary compact"
                    disabled={busy}
                    onClick={() => recordVerdict(goal, selectedCriterion.id, "verify")}
                  >
                    Verify
                  </button>
                  <button
                    type="button"
                    className="compact"
                    disabled={busy}
                    onClick={() => recordVerdict(goal, selectedCriterion.id, "reject")}
                  >
                    Reject
                  </button>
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

      <section className="card goal-section">
        <header className="goal-section-head">
          <h4>Source ({goal.source.kind})</h4>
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
                <span className="muted small">{t.provenance.replace("_", " ")}</span>
                {goal.state !== "completed" && goal.state !== "cancelled" && (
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
        {goal.state !== "completed" && goal.state !== "cancelled" && (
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
                setLinkTaskId("");
                runAction("Task linked.", () =>
                  call(
                    api.POST("/api/goals/{goal_id}/tasks", {
                      params: { path: { goal_id: goal.id } },
                      body: { task_id: id, criterion_ids: [] },
                    }),
                  ),
                );
              }}
            >
              Link task
            </button>
          </div>
        )}
      </section>

      {goal.final_report && (
        <section className="card goal-section">
          <h4>Final report</h4>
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
          <summary>History &amp; audit trail</summary>
          {historyPage ? (
            <ul className="goal-ev-list">
              {historyPage.items.map((h) => (
                <li key={h.id} className="small">
                  <code>{h.kind}</code> · {h.actor} · <DateChip at={h.at} />
                </li>
              ))}
            </ul>
          ) : (
            <p className="muted small">Loading history…</p>
          )}
        </details>
      </section>
    </div>
  );
}
