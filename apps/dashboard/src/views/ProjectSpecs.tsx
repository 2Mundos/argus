import { useEffect, useMemo, useRef, useState } from "react";
import { api, call, type GoalMode, type GoalSpecPreviewResponse } from "../api";
import { useLiveData } from "../live";
import { Markdown } from "../Markdown";
import { type CriterionDraft, emptyCriterion } from "./GoalDraftForm";
import {
  addEmptyCriterion,
  clampCycleBudget,
  cleanGoalCriteria,
  GoalStartEditor,
  validateGoalStartCommon,
} from "./GoalStartEditor";
import { projectHash } from "./Projects";

function titleFromPath(path: string): string {
  const base =
    path
      .split("/")
      .pop()
      ?.replace(/\.spec\.md$|\.md$/i, "") ?? "";
  return base.replace(/[-_]/g, " ");
}

export function ProjectSpecs({
  project,
  initialPath,
}: {
  project: string;
  initialPath?: string | null;
}) {
  const [refInput, setRefInput] = useState("");
  const [appliedRef, setAppliedRef] = useState("");
  const [search, setSearch] = useState("");
  const [selectedPath, setSelectedPath] = useState<string | null>(initialPath ?? null);
  const [sectionInput, setSectionInput] = useState("");
  const [appliedSection, setAppliedSection] = useState<string | null>(null);
  const [preview, setPreview] = useState<GoalSpecPreviewResponse | null>(null);
  const [previewing, setPreviewing] = useState(false);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const [inspectionTaskId, setInspectionTaskId] = useState<string | null>(null);

  const [showStart, setShowStart] = useState(false);
  const [title, setTitle] = useState("");
  const titleForPath = useRef<string | null>(null);
  const [criteria, setCriteria] = useState<CriterionDraft[]>([emptyCriterion(0)]);
  const criteriaForPath = useRef<string | null>(null);
  const [mode, setMode] = useState<GoalMode>("track_only");
  const [cycleBudget, setCycleBudget] = useState(6);
  const [confirmCriteria, setConfirmCriteria] = useState(false);
  const [autoConfirmed, setAutoConfirmed] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [createdDraftId, setCreatedDraftId] = useState<string | null>(null);

  const {
    data,
    error: listError,
    reload,
  } = useLiveData(
    (signal) =>
      call(
        api.GET("/api/projects/{slug}/specs", {
          params: {
            path: { slug: project },
            query: { ref: appliedRef.trim() || null },
          },
          signal,
        }),
      ),
    [project, appliedRef],
  );

  const items = useMemo(() => {
    const needle = search.trim().toLowerCase();
    return (data?.items ?? []).filter(
      (item) => !needle || item.path.toLowerCase().includes(needle),
    );
  }, [data, search]);

  const selectedItem = (data?.items ?? []).find((item) => item.path === selectedPath);

  function specsHash(path: string): string {
    return `${projectHash(project, "specs")}?path=${encodeURIComponent(path)}`;
  }

  function selectPath(path: string) {
    setSelectedPath(path);
    setSectionInput("");
    setAppliedSection(null);
    setPreview(null);
    setPreviewError(null);
    setInspectionTaskId(null);
    setShowStart(false);
    setError(null);
    setCreatedDraftId(null);
    setAutoConfirmed(false);
    titleForPath.current = null;
    criteriaForPath.current = null;
    history.replaceState(null, "", specsHash(path));
  }

  // Open on the first spec so the preview answers immediately.
  useEffect(() => {
    if (selectedPath || !data?.ok || !(data.items?.length || 0)) return;
    const first = data.items?.[0];
    if (first) selectPath(first.path);
  }, [data, selectedPath]);

  useEffect(() => {
    if (!selectedPath) {
      setPreview(null);
      return;
    }
    let cancelled = false;
    setPreviewing(true);
    setPreviewError(null);
    call(
      api.POST("/api/projects/{slug}/goals/preview-spec", {
        params: { path: { slug: project } },
        body: {
          path: selectedPath,
          ref: appliedRef.trim() || null,
          section: appliedSection,
        },
      }),
    )
      .then((res) => {
        if (cancelled) return;
        setPreview(res);
        if (res.ok) {
          if (titleForPath.current !== selectedPath) {
            titleForPath.current = selectedPath;
            setTitle(titleFromPath(selectedPath));
          }
          const criteriaKey = `${selectedPath}::${appliedSection ?? ""}`;
          if (criteriaForPath.current !== criteriaKey) {
            criteriaForPath.current = criteriaKey;
            const proposed = res.proposed_criteria ?? [];
            setCriteria(
              proposed.length > 0
                ? proposed.map((c, idx) => ({
                    key: `p-${Date.now()}-${idx}`,
                    outcome: c.outcome,
                    evidence_requirement: c.evidence_requirement,
                    source_ref: c.source_ref ?? "",
                    human_only: Boolean(c.human_only),
                  }))
                : [emptyCriterion(0)],
            );
          }
        }
      })
      .catch((err: unknown) => {
        if (!cancelled) setPreviewError((err as Error).message);
      })
      .finally(() => {
        if (!cancelled) setPreviewing(false);
      });
    return () => {
      cancelled = true;
    };
  }, [project, selectedPath, appliedRef, appliedSection]);

  async function createInspectionTask() {
    if (!selectedPath) return;
    setPreviewError(null);
    setPreviewing(true);
    try {
      const res = await call(
        api.POST("/api/projects/{slug}/goals/inspection-task", {
          params: { path: { slug: project } },
          body: {
            path: selectedPath,
            ref: appliedRef.trim() || null,
            section: appliedSection,
          },
        }),
      );
      setInspectionTaskId(res.id);
    } catch (err) {
      setPreviewError((err as Error).message);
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
    setCreatedDraftId(null);
    if (!selectedPath || !preview?.ok) {
      setError("Preview this spec first so its commit is pinned.");
      return;
    }
    const commonError = validateGoalStartCommon(title, criteria, andActivate, mode, autoConfirmed);
    if (commonError) {
      setError(commonError);
      return;
    }
    const cleaned = cleanGoalCriteria(criteria);
    if (!preview.commit_sha) {
      setError("Preview the spec file first so the commit SHA is pinned.");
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
              kind: "spec",
              path: selectedPath,
              ref: preview.ref ?? (appliedRef.trim() || null),
              commit_sha: preview.commit_sha,
              section: preview.section ?? appliedSection,
              excerpt: preview.excerpt ?? null,
              excluded_sections: preview.excluded_sections ?? [],
              objective: null,
            },
            criteria: cleaned,
            mode,
            cycle_budget: clampCycleBudget(cycleBudget),
            confirm_criteria: confirmCriteria,
          },
        }),
      );
      if (!andActivate) {
        window.location.hash = `${projectHash(project, "goals")}/${encodeURIComponent(created.id)}`;
        return;
      }
      try {
        const active = await call(
          api.POST("/api/goals/{goal_id}/activate", {
            params: { path: { goal_id: created.id } },
            body: { expected_version: created.version },
          }),
        );
        window.location.hash = `${projectHash(project, "goals")}/${encodeURIComponent(active.id)}`;
      } catch (err) {
        // The draft exists and stays editable; offer the way out to it.
        setCreatedDraftId(created.id);
        setError(`Goal draft created, but activation failed: ${(err as Error).message}`);
      }
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setSaving(false);
    }
  }

  const noRepository = Boolean(
    data && !data.ok && data.error?.includes("no configured repository"),
  );

  return (
    <div className="project-specs">
      <div className="card specs-panel">
        <header className="specs-head">
          <h3>Repository specs</h3>
          <form
            className="specs-ref-form"
            onSubmit={(e) => {
              e.preventDefault();
              setAppliedRef(refInput.trim());
            }}
          >
            <label>
              Ref (optional)
              <input
                type="text"
                value={refInput}
                onChange={(e) => setRefInput(e.target.value)}
                placeholder="default branch or commit"
              />
            </label>
            <button type="submit" className="compact">
              Load
            </button>
          </form>
        </header>
        {data?.ok && data.commit_sha && (
          <p className="muted small" role="status">
            At commit <code>{data.commit_sha.slice(0, 12)}</code>
            {data.ref && (
              <>
                {" "}
                on <code>{data.ref}</code>
              </>
            )}
            {data.truncated && " · listing truncated by the forge or the item cap"}
          </p>
        )}
        {listError && (
          <p className="error" role="alert">
            Could not load specs: {listError.message}{" "}
            <button type="button" className="link" onClick={reload}>
              Retry
            </button>
          </p>
        )}
        {!data && !listError && <p className="muted">Loading specs…</p>}
        {data && !data.ok && (
          <div role="status">
            <p className="error">{data.error}</p>
            {noRepository && (
              <p className="small">
                <a href={projectHash(project)}>Set a repository</a> on the project overview, then
                reload this tab.
              </p>
            )}
          </div>
        )}
        {data?.ok && (
          <>
            <label>
              Search specs
              <input
                type="search"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder="Filter by path…"
              />
            </label>
            {(data.items ?? []).length === 0 ? (
              <p className="muted">
                No Markdown files found in this repository at the selected ref.
              </p>
            ) : items.length === 0 ? (
              <p className="muted">No specs match the search.</p>
            ) : (
              <div className="specs-grid">
                <ul className="specs-list">
                  {items.map((item) => (
                    <li key={item.path}>
                      <button
                        type="button"
                        className={`specs-item${item.path === selectedPath ? " is-selected" : ""}`}
                        aria-pressed={item.path === selectedPath}
                        onClick={() => selectPath(item.path)}
                      >
                        <code>{item.path}</code>
                        {(item.goals ?? []).length > 0 && (
                          <span className="badge">
                            {(item.goals ?? []).length} goal
                            {(item.goals ?? []).length === 1 ? "" : "s"}
                          </span>
                        )}
                      </button>
                    </li>
                  ))}
                </ul>
                <section className="specs-preview" aria-label="Spec preview">
                  {!selectedPath && <p className="muted">Select a spec to preview it.</p>}
                  {selectedPath && (
                    <>
                      <header className="specs-preview-head">
                        <code>{selectedPath}</code>
                        {preview?.commit_sha && (
                          <span className="muted small">
                            @ <code>{preview.commit_sha.slice(0, 12)}</code>
                          </span>
                        )}
                      </header>
                      {selectedItem && (selectedItem.goals ?? []).length > 0 && (
                        <p className="small">
                          Already pursued by{" "}
                          {(selectedItem.goals ?? []).map((g, idx) => (
                            <span key={g.id}>
                              {idx > 0 && ", "}
                              <a
                                href={`${projectHash(project, "goals")}/${encodeURIComponent(g.id)}`}
                              >
                                {g.title} ({g.state})
                              </a>
                            </span>
                          ))}
                          .
                        </p>
                      )}
                      <form
                        className="goal-form-row"
                        onSubmit={(e) => {
                          e.preventDefault();
                          setAppliedSection(sectionInput.trim() || null);
                        }}
                      >
                        <label className="grow">
                          Section heading (optional)
                          <input
                            type="text"
                            value={sectionInput}
                            onChange={(e) => setSectionInput(e.target.value)}
                            placeholder="e.g. Functional requirements"
                          />
                        </label>
                        <button type="submit" className="compact" disabled={previewing}>
                          Preview section
                        </button>
                      </form>
                      {previewing && <p className="muted small">Reading spec…</p>}
                      {previewError && (
                        <p className="error" role="alert">
                          {previewError}
                        </p>
                      )}
                      {preview && !preview.ok && (
                        <div className="goal-fallback" role="status">
                          <p className="small">
                            Could not read spec directly from forge: {preview.error}
                          </p>
                          {preview.can_request_inspection_task && (
                            <button
                              type="button"
                              disabled={previewing}
                              onClick={createInspectionTask}
                            >
                              Create inspection task
                            </button>
                          )}
                          {inspectionTaskId && (
                            <p className="notice small">
                              Inspection task created:{" "}
                              <a href={`#tasks/${inspectionTaskId}`}>
                                {inspectionTaskId.slice(0, 8)}
                              </a>
                            </p>
                          )}
                        </div>
                      )}
                      {preview?.ok && (
                        <>
                          <p className="notice small" role="status">
                            {(preview.proposed_criteria ?? []).length} proposed criteria
                            {preview.excluded_sections && preview.excluded_sections.length > 0 && (
                              <> · excluded: {preview.excluded_sections.join(", ")}</>
                            )}
                          </p>
                          {preview.excerpt && (
                            <div className="specs-excerpt">
                              <Markdown>{preview.excerpt}</Markdown>
                            </div>
                          )}
                          {error && (
                            <p className="error" role="alert">
                              {error}{" "}
                              {createdDraftId && (
                                <a
                                  href={`${projectHash(project, "goals")}/${encodeURIComponent(createdDraftId)}`}
                                >
                                  Open the draft goal
                                </a>
                              )}
                            </p>
                          )}
                          {!showStart ? (
                            <button
                              type="button"
                              className="primary"
                              onClick={() => setShowStart(true)}
                            >
                              Start goal from this spec
                            </button>
                          ) : (
                            <fieldset className="goal-fieldset">
                              <legend>Start goal</legend>
                              <GoalStartEditor
                                title={title}
                                onTitleChange={setTitle}
                                criteria={criteria}
                                onUpdateCriterion={updateCriterion}
                                onRemoveCriterion={removeCriterion}
                                onAddCriterion={() =>
                                  setCriteria((prev) => addEmptyCriterion(prev))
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
                                activateLabel="Create & activate goal"
                                wrapCriteriaFieldset={false}
                              />
                            </fieldset>
                          )}
                        </>
                      )}
                    </>
                  )}
                </section>
              </div>
            )}
          </>
        )}
      </div>
    </div>
  );
}
