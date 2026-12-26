import { useEffect, useState } from "react";
import {
  api,
  call,
  type GoalDetail,
  type GoalMode,
  type GoalSourceKind,
  type GoalSpecPreviewResponse,
} from "../api";
import { Markdown } from "../Markdown";
import {
  type CriteriaSplit,
  type CriterionDraft,
  cleanGoalCriteria,
  criterionDraft,
  ExcludedItems,
  emptyCriterion,
  excludeCriterion,
  restoreItem,
} from "./GoalCriteria";
import { clampCycleBudget, GoalStartEditor, validateGoalStartCommon } from "./GoalStartEditor";
import { projectHash } from "./Projects";

export const GOAL_DRAFT_PREFILL_KEY = "argus.goalDraftPrefill";

export interface GoalDraftPrefill {
  title?: string;
  body: string;
  origin_conversation_id?: string | null;
  origin_message_id?: string | null;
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
  defaultSourceKind,
  onCancel,
  onCreated,
}: {
  project: string;
  initialPrefill?: GoalDraftPrefill | null;
  defaultSourceKind?: GoalSourceKind;
  onCancel: () => void;
  onCreated: (goal: GoalDetail) => void;
}) {
  const [sourceKind, setSourceKind] = useState<GoalSourceKind>(
    initialPrefill ? "text" : (defaultSourceKind ?? "spec"),
  );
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

  const [split, setSplit] = useState<CriteriaSplit>(() => ({
    criteria: [emptyCriterion()],
    excluded: [],
  }));
  const { criteria, excluded } = split;
  const [createdDraft, setCreatedDraft] = useState<GoalDetail | null>(null);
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
        const proposed = (res.proposed_criteria ?? []).map(criterionDraft);
        setSplit({
          criteria: proposed.length > 0 ? proposed : [emptyCriterion()],
          excluded: res.excluded_items ?? [],
        });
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
    setSplit((prev) => ({
      ...prev,
      criteria: prev.criteria.map((c, i) => (i === index ? { ...c, ...patch } : c)),
    }));
  }

  async function submit(andActivate: boolean) {
    setError(null);
    const commonError = validateGoalStartCommon(title, criteria, andActivate, mode, autoConfirmed);
    if (commonError) {
      setError(commonError);
      return;
    }
    const cleaned = cleanGoalCriteria(criteria);
    if (sourceKind === "spec" && !commitSha) {
      setError("Preview the spec file first so the commit SHA is pinned, or switch to text.");
      return;
    }
    if (sourceKind === "text" && !objective.trim()) {
      setError("Goal objective text is required.");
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
              excluded_items: sourceKind === "spec" ? excluded : [],
              omitted_items: sourceKind === "spec" ? (preview?.omitted_items ?? 0) : 0,
              objective: sourceKind === "text" ? objective.trim() : null,
            },
            criteria: cleaned,
            mode,
            cycle_budget: clampCycleBudget(cycleBudget),
            confirm_criteria: sourceKind === "text" && confirmCriteria,
            origin_conversation_id: initialPrefill?.origin_conversation_id ?? null,
            origin_message_id: initialPrefill?.origin_message_id ?? null,
          },
        }),
      );
      if (!andActivate) {
        onCreated(created);
        return;
      }
      const next =
        sourceKind === "spec"
          ? "/api/goals/{goal_id}/criteria-review"
          : "/api/goals/{goal_id}/activate";
      try {
        onCreated(
          await call(
            api.POST(next, {
              params: { path: { goal_id: created.id } },
              body: { expected_version: created.version },
            }),
          ),
        );
      } catch (err) {
        // The draft exists and stays editable; offer the way to it.
        setCreatedDraft(created);
        setError(`Goal draft created, but it could not continue: ${(err as Error).message}`);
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
          {error}{" "}
          {createdDraft && (
            <button type="button" className="link" onClick={() => onCreated(createdDraft)}>
              Open the draft goal
            </button>
          )}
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
          <p className="small">
            <a href={projectHash(project, "specs")}>Browse repository specs</a> to pick a file and
            pin its commit, or enter a path:
          </p>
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
            <>
              <p className="notice small" role="status">
                Pinned commit <code>{preview.commit_sha?.slice(0, 12)}</code> ·{" "}
                {(preview.proposed_criteria ?? []).length} proposed criteria
                {excludedSections.length > 0 && (
                  <> · {excludedSections.length} excluded section(s)</>
                )}
              </p>
              {excludedSections.length > 0 && (
                <p className="muted small">Excluded sections: {excludedSections.join(", ")}</p>
              )}
              {excerpt && (
                <details className="goal-disclosure">
                  <summary>Pinned excerpt</summary>
                  <div className="goal-source-body">
                    <Markdown>{excerpt}</Markdown>
                  </div>
                </details>
              )}
            </>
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

      {sourceKind === "spec" && (
        <ExcludedItems
          items={excluded}
          omitted={preview?.omitted_items}
          onRestore={(index) => setSplit((prev) => restoreItem(prev, index))}
        />
      )}

      <GoalStartEditor
        title={title}
        onTitleChange={setTitle}
        criteria={criteria}
        onUpdateCriterion={updateCriterion}
        onRemoveCriterion={(index) => setSplit((prev) => excludeCriterion(prev, index))}
        onAddCriterion={() =>
          setSplit((prev) => ({ ...prev, criteria: [...prev.criteria, emptyCriterion()] }))
        }
        mode={mode}
        onModeChange={setMode}
        cycleBudget={cycleBudget}
        onCycleBudgetChange={setCycleBudget}
        confirmCriteria={confirmCriteria}
        onConfirmCriteriaChange={setConfirmCriteria}
        autoConfirmed={autoConfirmed}
        onAutoConfirmedChange={setAutoConfirmed}
        saving={saving}
        onSaveDraft={() => void submit(false)}
        onActivate={() => void submit(true)}
        needsReview={sourceKind === "spec"}
      />
    </div>
  );
}
