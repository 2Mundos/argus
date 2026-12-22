import { useEffect, useState } from "react";
import {
  api,
  call,
  type GoalDetail,
  type GoalMode,
  type GoalSourceKind,
  type GoalSpecPreviewResponse,
} from "../api";

export const GOAL_DRAFT_PREFILL_KEY = "argus.goalDraftPrefill";

export interface GoalDraftPrefill {
  title?: string;
  body: string;
  origin_conversation_id?: string | null;
  origin_message_id?: string | null;
}

interface CriterionDraft {
  key: string;
  outcome: string;
  evidence_requirement: string;
  source_ref: string;
  human_only: boolean;
}

function emptyCriterion(index: number): CriterionDraft {
  return {
    key: `c-${Date.now()}-${index}`,
    outcome: "",
    evidence_requirement: "",
    source_ref: "",
    human_only: false,
  };
}

export function consumeGoalPrefill(): GoalDraftPrefill | null {
  try {
    const raw = sessionStorage.getItem(GOAL_DRAFT_PREFILL_KEY);
    if (!raw) return null;
    sessionStorage.removeItem(GOAL_DRAFT_PREFILL_KEY);
    return JSON.parse(raw) as GoalDraftPrefill;
  } catch {
    return null;
  }
}

export function GoalDraftForm({
  project,
  initialPrefill,
  onCancel,
  onCreated,
}: {
  project: string;
  initialPrefill?: GoalDraftPrefill | null;
  onCancel: () => void;
  onCreated: (goal: GoalDetail) => void;
}) {
  const [sourceKind, setSourceKind] = useState<GoalSourceKind>(initialPrefill ? "text" : "spec");
  const [title, setTitle] = useState(initialPrefill?.title ?? "");
  const [specPath, setSpecPath] = useState("");
  const [specRef, setSpecRef] = useState("");
  const [specSection, setSpecSection] = useState("");
  const [objective, setObjective] = useState(initialPrefill?.body ?? "");
  const [excerpt, setExcerpt] = useState<string | null>(null);
  const [commitSha, setCommitSha] = useState<string | null>(null);
  const [excludedSections, setExcludedSections] = useState<string[]>([]);
  const [preview, setPreview] = useState<GoalSpecPreviewResponse | null>(null);
  const [previewing, setPreviewing] = useState(false);
  const [inspectionTaskId, setInspectionTaskId] = useState<string | null>(null);

  const [criteria, setCriteria] = useState<CriterionDraft[]>([emptyCriterion(0)]);
  const [mode, setMode] = useState<GoalMode>("track_only");
  const [cycleBudget, setCycleBudget] = useState(6);
  const [confirmCriteria, setConfirmCriteria] = useState(false);
  const [autoConfirmed, setAutoConfirmed] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (sourceKind !== "spec") {
      setPreview(null);
      setInspectionTaskId(null);
    }
  }, [sourceKind]);

  async function runPreview() {
    setError(null);
    setInspectionTaskId(null);
    if (!specPath.trim()) {
      setError("Enter a relative Markdown spec path (e.g. docs/specs/example.spec.md).");
      return;
    }
    setPreviewing(true);
    try {
      const res = await call(
        api.POST("/api/projects/{slug}/goals/preview-spec", {
          params: { path: { slug: project } },
          body: {
            path: specPath.trim(),
            ref: specRef.trim() || null,
            section: specSection.trim() || null,
          },
        }),
      );
      setPreview(res);
      if (res.ok) {
        setExcerpt(res.excerpt ?? null);
        setCommitSha(res.commit_sha ?? null);
        setExcludedSections(res.excluded_sections ?? []);
        if (!title.trim()) {
          const base =
            specPath
              .trim()
              .split("/")
              .pop()
              ?.replace(/\.spec\.md$|\.md$/i, "") ?? "";
          if (base) setTitle(base.replace(/[-_]/g, " "));
        }
        const proposed = res.proposed_criteria ?? [];
        if (proposed.length > 0) {
          setCriteria(
            proposed.map((c, idx) => ({
              key: `p-${Date.now()}-${idx}`,
              outcome: c.outcome,
              evidence_requirement: c.evidence_requirement,
              source_ref: c.source_ref ?? "",
              human_only: Boolean(c.human_only),
            })),
          );
        }
      }
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setPreviewing(false);
    }
  }

  async function createInspectionTask() {
    setError(null);
    setPreviewing(true);
    try {
      const res = await call(
        api.POST("/api/projects/{slug}/goals/inspection-task", {
          params: { path: { slug: project } },
          body: {
            path: specPath.trim(),
            ref: specRef.trim() || null,
            section: specSection.trim() || null,
          },
        }),
      );
      setInspectionTaskId(res.id);
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setPreviewing(false);
    }
  }

  function updateCriterion(index: number, patch: Partial<CriterionDraft>) {
    setCriteria((prev) => prev.map((c, i) => (i === index ? { ...c, ...patch } : c)));
  }

  function removeCriterion(index: number) {
    setCriteria((prev) => (prev.length > 1 ? prev.filter((_, i) => i !== index) : prev));
  }

  async function submit(andActivate: boolean) {
    setError(null);
    const cleaned = criteria
      .map((c) => ({
        outcome: c.outcome.trim(),
        evidence_requirement: c.evidence_requirement.trim() || "Typed evidence confirming outcome",
        source_ref: c.source_ref.trim() || null,
        human_only: c.human_only,
      }))
      .filter((c) => c.outcome.length > 0);
    if (!title.trim()) {
      setError("Goal title is required.");
      return;
    }
    if (cleaned.length === 0) {
      setError("Add at least one acceptance criterion.");
      return;
    }
    if (sourceKind === "spec" && !commitSha) {
      setError("Preview the spec file first so the commit SHA is pinned, or switch to text.");
      return;
    }
    if (sourceKind === "text" && !objective.trim()) {
      setError("Goal objective text is required.");
      return;
    }
    if (andActivate && mode === "automatic" && !autoConfirmed) {
      setError("Confirm automatic continuation mode and cycle budget before activating.");
      return;
    }
    setSaving(true);
    try {
      const created = await call(
        api.POST("/api/projects/{slug}/goals", {
          params: { path: { slug: project } },
          body: {
            title: title.trim(),
            source: {
              kind: sourceKind,
              path: sourceKind === "spec" ? specPath.trim() : null,
              ref: sourceKind === "spec" ? specRef.trim() || null : null,
              commit_sha: sourceKind === "spec" ? commitSha : null,
              section: sourceKind === "spec" ? specSection.trim() || null : null,
              excerpt: sourceKind === "spec" ? excerpt : null,
              excluded_sections: sourceKind === "spec" ? excludedSections : [],
              objective: sourceKind === "text" ? objective.trim() : null,
            },
            criteria: cleaned,
            mode,
            cycle_budget: Math.max(1, Math.min(50, Number(cycleBudget) || 6)),
            confirm_criteria: confirmCriteria,
            origin_conversation_id: initialPrefill?.origin_conversation_id ?? null,
            origin_message_id: initialPrefill?.origin_message_id ?? null,
          },
        }),
      );
      if (andActivate) {
        const active = await call(
          api.POST("/api/goals/{goal_id}/activate", {
            params: { path: { goal_id: created.id } },
            body: { expected_version: created.version },
          }),
        );
        onCreated(active);
      } else {
        onCreated(created);
      }
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="card goal-draft">
      <header className="goal-draft-head">
        <h3>New goal</h3>
        <button type="button" className="link" onClick={onCancel}>
          Cancel
        </button>
      </header>
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
      <div className="goal-source-tabs" role="group" aria-label="Goal source">
        <button
          type="button"
          className="compact"
          aria-pressed={sourceKind === "spec"}
          onClick={() => setSourceKind("spec")}
        >
          Spec file
        </button>
        <button
          type="button"
          className="compact"
          aria-pressed={sourceKind === "text"}
          onClick={() => setSourceKind("text")}
        >
          {initialPrefill?.origin_conversation_id ? "Chat text" : "Freeform text"}
        </button>
      </div>

      {sourceKind === "spec" ? (
        <fieldset className="goal-fieldset">
          <legend>Repository spec source</legend>
          <div className="goal-form-row">
            <label>
              Markdown path
              <input
                type="text"
                placeholder="docs/specs/feature.spec.md"
                value={specPath}
                onChange={(e) => {
                  setSpecPath(e.target.value);
                  setCommitSha(null);
                }}
              />
            </label>
            <label>
              Ref (optional)
              <input
                type="text"
                placeholder="default branch or commit SHA"
                value={specRef}
                onChange={(e) => {
                  setSpecRef(e.target.value);
                  setCommitSha(null);
                }}
              />
            </label>
          </div>
          <label>
            Section heading (optional)
            <input
              type="text"
              placeholder="e.g. Functional requirements"
              value={specSection}
              onChange={(e) => setSpecSection(e.target.value)}
            />
          </label>
          <div className="goal-inline-actions">
            <button type="button" className="primary" disabled={previewing} onClick={runPreview}>
              {previewing ? "Reading spec…" : "Preview spec"}
            </button>
            <button type="button" className="link" onClick={() => setSourceKind("text")}>
              Use text instead
            </button>
          </div>
          {preview?.ok && (
            <p className="notice small" role="status">
              Pinned commit <code>{preview.commit_sha?.slice(0, 12)}</code> ·{" "}
              {(preview.proposed_criteria ?? []).length} proposed criteria
              {excludedSections.length > 0 && <> · {excludedSections.length} excluded section(s)</>}
            </p>
          )}
          {preview && !preview.ok && (
            <div className="goal-fallback" role="status">
              <p className="small">Could not read spec directly from forge: {preview.error}</p>
              <div className="goal-inline-actions">
                {preview.can_request_inspection_task && (
                  <button type="button" disabled={previewing} onClick={createInspectionTask}>
                    Create inspection task
                  </button>
                )}
                <button type="button" className="link" onClick={() => setSourceKind("text")}>
                  Use text instead
                </button>
              </div>
              {inspectionTaskId && (
                <p className="notice small">
                  Inspection task created:{" "}
                  <a href={`#tasks/${inspectionTaskId}`}>{inspectionTaskId.slice(0, 8)}</a>
                </p>
              )}
            </div>
          )}
        </fieldset>
      ) : (
        <label>
          Goal objective
          <textarea
            rows={6}
            value={objective}
            onChange={(e) => setObjective(e.target.value)}
            placeholder="Describe what must be delivered and verified…"
          />
        </label>
      )}

      <label>
        Title
        <input
          type="text"
          value={title}
          onChange={(e) => setTitle(e.target.value)}
          placeholder="Concise goal title"
        />
      </label>

      <fieldset className="goal-fieldset">
        <legend>Acceptance criteria ({criteria.length})</legend>
        <div className="goal-criteria-editor">
          {criteria.map((c, idx) => (
            <div key={c.key} className="goal-criterion-edit">
              <div className="goal-form-row">
                <label className="grow">
                  Criterion {idx + 1} outcome
                  <input
                    type="text"
                    value={c.outcome}
                    onChange={(e) => updateCriterion(idx, { outcome: e.target.value })}
                    placeholder="Observable outcome that must be true"
                  />
                </label>
                <label className="check small goal-human-toggle">
                  <input
                    type="checkbox"
                    checked={c.human_only}
                    onChange={(e) => updateCriterion(idx, { human_only: e.target.checked })}
                  />
                  Human only
                </label>
                {criteria.length > 1 && (
                  <button type="button" className="link small" onClick={() => removeCriterion(idx)}>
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
                    onChange={(e) => updateCriterion(idx, { evidence_requirement: e.target.value })}
                    placeholder="e.g. pytest pass artifact or CI run URL"
                  />
                </label>
                <label>
                  Source ref (optional)
                  <input
                    type="text"
                    value={c.source_ref}
                    onChange={(e) => updateCriterion(idx, { source_ref: e.target.value })}
                    placeholder="e.g. Section 3.2"
                  />
                </label>
              </div>
            </div>
          ))}
        </div>
        <button
          type="button"
          className="compact"
          onClick={() => setCriteria((prev) => [...prev, emptyCriterion(prev.length)])}
        >
          + Add criterion
        </button>
      </fieldset>

      <div className="goal-form-row">
        <label>
          Execution mode
          <select value={mode} onChange={(e) => setMode(e.target.value as GoalMode)}>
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
            onChange={(e) => setCycleBudget(Number(e.target.value))}
          />
        </label>
      </div>

      <label className="check small">
        <input
          type="checkbox"
          checked={confirmCriteria}
          onChange={(e) => setConfirmCriteria(e.target.checked)}
        />
        Confirm criteria as trusted admin requirements (admin token required)
      </label>

      {mode === "automatic" && (
        <label className="check small">
          <input
            type="checkbox"
            checked={autoConfirmed}
            onChange={(e) => setAutoConfirmed(e.target.checked)}
          />
          I confirm automatic continuation may run up to {cycleBudget} orchestrator assessment
          cycles and dispatch bounded tasks under this project&apos;s budget.
        </label>
      )}

      <div className="goal-inline-actions">
        <button type="button" disabled={saving} onClick={() => submit(false)}>
          {saving ? "Saving…" : "Save draft"}
        </button>
        <button type="button" className="primary" disabled={saving} onClick={() => submit(true)}>
          {saving ? "Activating…" : "Create & activate"}
        </button>
      </div>
    </div>
  );
}
