import { type ReactNode, useEffect, useState } from "react";
import { ActionButton, useAction } from "../ActionButton";
import { ApiError } from "../api";
import { DeprecationNotice } from "../DeprecationNotice";
import { useLiveData } from "../live";
import { compactDraft, type Draft, emptyChains, toDraft } from "../models";
import { PageHeader } from "../PageHeader";
import {
  DEFAULT_DIFFICULTY_EXECUTORS,
  type DifficultyExecutor,
  type DifficultyLevel,
  fetchModelsOverride,
  fetchProjects,
  fetchSettings,
  type IndependentReview,
  putSetting,
  type ReviewMode,
  resetSetting,
  type SettingValue,
  sourceLabel,
} from "../settings";
import { useHash } from "../unsaved";
import { ExecutionChains } from "./ExecutionChains";
import { GitIdentityEditor } from "./GitIdentityEditor";
import { InstanceExport } from "./InstanceExport";
import { ModelPreferences, ModelPreferencesEditor } from "./ModelPreferences";
import { OrchestratorModelPicker } from "./OrchestratorModel";
import { ReviewPolicySection } from "./ReviewPolicy";
import { TaskDefaultsEditor } from "./TaskDefaultsEditor";

/** `#setup/settings/<slug>` scopes the page to a project; the scope stays in the URL. */
export function settingsScope(hash: string): string {
  const slug = hash.match(/^#setup\/settings\/([^/]+)/)?.[1];
  return slug ? decodeURIComponent(slug) : "global";
}

export const settingsHash = (scope: string) =>
  scope === "global" ? "#setup/settings" : `#setup/settings/${encodeURIComponent(scope)}`;

const SETTINGS_SECTIONS = {
  orchestrator: "Orchestrator",
  tasks: "Tasks",
  execution: "Execution",
  review: "Review",
  instance: "Instance",
} as const;
type SettingsSection = keyof typeof SETTINGS_SECTIONS;

/** Global settings with per-project overrides (docs/specs/settings.spec.md). */
export function Settings({
  scope: propScope,
  showHeader = true,
}: {
  scope?: string;
  showHeader?: boolean;
} = {}) {
  // Embedded mode (showHeader={false}) locks the scope, so it needs no project list.
  const { data: projects } = useLiveData(
    (signal) => (showHeader ? fetchProjects(signal) : Promise.resolve([])),
    [showHeader],
  );
  const hashScope = settingsScope(useHash());
  const scope = propScope ?? hashScope;
  const project = scope === "global" ? null : scope;
  const { data, error, reload } = useLiveData((signal) => fetchSettings(project, signal), [scope]);
  const [section, setSection] = useState<SettingsSection>(() =>
    project === null ? "orchestrator" : "tasks",
  );
  const sections = (Object.keys(SETTINGS_SECTIONS) as SettingsSection[]).filter(
    (id) => (id !== "orchestrator" && id !== "instance") || project === null,
  );
  const active: SettingsSection =
    (section === "orchestrator" || section === "instance") && project !== null ? "tasks" : section;

  const byKey = new Map((data?.settings ?? []).map((s) => [s.key, s]));
  const review = byKey.get("review.independent");
  const models = byKey.get("models");
  const difficultyExecutors = byKey.get("difficulty.executors");
  const gitIdentity = byKey.get("git.identity");
  const autoMerge = byKey.get("delivery.auto_merge");
  const acceptance = byKey.get("review.acceptance");
  const forgeAgentic = byKey.get("review.forge_agentic");
  const reviewPolicy = byKey.get("review.policy");
  const orchestratorEnabled = byKey.get("orchestrator.enabled");
  const orchestratorRuntime = byKey.get("orchestrator.runtime");
  const orchestratorModel = byKey.get("orchestrator.model");

  return (
    <section className="settings-page">
      {showHeader && (
        <PageHeader
          title="Settings"
          lead="Operator choices with per-project overrides, grouped by topic. An override replaces the global value for that project; Reset restores inheritance."
        >
          <label>
            Scope{" "}
            <select
              aria-label="settings scope"
              value={scope}
              onChange={(e) => {
                window.location.hash = settingsHash(e.target.value);
              }}
            >
              <option value="global">Global</option>
              {(projects ?? [])
                .filter((p) => p.slug !== "global")
                .map((p) => (
                  <option key={p.slug} value={p.slug}>
                    {p.name} ({p.slug})
                  </option>
                ))}
            </select>
          </label>
          <button type="button" onClick={() => reload()}>
            Reload
          </button>
        </PageHeader>
      )}
      <nav className="subtabs" role="tablist" aria-label="Settings sections">
        {sections.map((id) => (
          <button
            key={id}
            type="button"
            role="tab"
            id={`settings-tab-${id}`}
            aria-selected={active === id}
            aria-controls={`settings-panel-${id}`}
            onClick={() => setSection(id)}
          >
            {SETTINGS_SECTIONS[id]}
          </button>
        ))}
      </nav>
      {error && <p className="error">{error.message}</p>}
      {!data && !error && <p className="muted">Loading…</p>}
      {data && (
        <>
          {/* Hidden (not unmounted) so unsaved drafts survive tab switches. */}
          {project === null && (
            <div
              className="settings-panel"
              role="tabpanel"
              id="settings-panel-orchestrator"
              aria-labelledby="settings-tab-orchestrator"
              hidden={active !== "orchestrator"}
            >
              <div className="card">
                <OrchestratorSection
                  enabled={orchestratorEnabled?.value === true}
                  runtime={(orchestratorRuntime?.value as Runtime | undefined) ?? "auto"}
                  notice={orchestratorRuntime?.notice}
                  onChanged={() => reload()}
                />
                <OrchestratorModelPicker
                  value={orchestratorModel?.value}
                  onChanged={() => reload()}
                />
              </div>
            </div>
          )}
          <div
            className="settings-panel"
            role="tabpanel"
            id="settings-panel-tasks"
            aria-labelledby="settings-tab-tasks"
            hidden={active !== "tasks"}
          >
            <div className="card">
              <h3>Task defaults</h3>
              <TaskDefaultsEditor key={scope} project={project} />
            </div>
            {project === null && (
              <div className="card">
                <h3>Workspace preservations</h3>
                <p className="muted small">
                  Global only. Verified preservations kept per task (newest first), and days after a
                  task is terminal before all of its preservations are deleted.
                </p>
                <IntegerSetting
                  label="Preservations kept per task"
                  settingKey="workspace_recovery.max_preservations"
                  min={1}
                  max={50}
                  setting={byKey.get("workspace_recovery.max_preservations")}
                  onChanged={() => reload()}
                />
                <IntegerSetting
                  label="Days kept after a task is terminal"
                  settingKey="workspace_recovery.retain_days"
                  min={1}
                  max={365}
                  setting={byKey.get("workspace_recovery.retain_days")}
                  onChanged={() => reload()}
                />
              </div>
            )}
            {project === null && (
              <div className="card">
                <h3>Task workspaces</h3>
                <p className="muted small">
                  Global only. Days after a task is terminal before its live workspace on the worker
                  is removed. Unpublished work is preserved first; a workspace that cannot be
                  preserved is left in place. 0 keeps every workspace.
                </p>
                <IntegerSetting
                  label="Days a finished task's workspace is kept"
                  settingKey="task_workspace.retain_days"
                  min={0}
                  max={365}
                  setting={byKey.get("task_workspace.retain_days")}
                  onChanged={() => reload()}
                />
              </div>
            )}
            <div className="card">
              <ModelsSection project={project} setting={models} onChanged={() => reload()} />
            </div>
            <div className="card">
              <h3>Git author identity</h3>
              <p className="muted small">
                Author and committer for worker commits. A project override replaces the global
                value for that project's tasks; workers refuse to commit while neither is set.
              </p>
              <GitIdentityEditor
                key={scope}
                project={project}
                setting={gitIdentity}
                onChanged={() => reload()}
              />
            </div>
          </div>
          <div
            className="settings-panel"
            role="tabpanel"
            id="settings-panel-execution"
            aria-labelledby="settings-tab-execution"
            hidden={active !== "execution"}
          >
            <ExecutionChains
              key={scope}
              project={project}
              setting={byKey.get("execution.chains")}
              legacyExecutors={{
                ...DEFAULT_DIFFICULTY_EXECUTORS,
                ...((difficultyExecutors?.value ?? {}) as Partial<
                  Record<DifficultyLevel, DifficultyExecutor[]>
                >),
              }}
              legacyNotice={difficultyExecutors?.notice ?? undefined}
              onChanged={() => reload()}
            />
          </div>
          <div
            className="settings-panel"
            role="tabpanel"
            id="settings-panel-review"
            aria-labelledby="settings-tab-review"
            hidden={active !== "review"}
          >
            <div className="card">
              <ToggleSection
                title="Auto-merge"
                settingKey="delivery.auto_merge"
                project={project}
                setting={autoMerge}
                onChanged={() => reload()}
              >
                Workers merge their own pull request for tasks whose deliverable is a merged PR, and
                those tasks succeed only once the forge shows it merged.
              </ToggleSection>
            </div>
            <div className="card">
              <ToggleSection
                title="Acceptance"
                settingKey="review.acceptance"
                project={project}
                setting={acceptance}
                onChanged={() => reload()}
              >
                Completed tasks wait in review for acceptance. Off, they succeed directly; a green
                or merged PR deliverable still needs the forge to confirm it.
              </ToggleSection>
            </div>
            <div className="card">
              <ToggleSection
                title="Forge agentic review"
                settingKey="review.forge_agentic"
                project={project}
                setting={forgeAgentic}
                onChanged={() => reload()}
              >
                This repository's forge posts an agentic review on pull requests. On, a worker waits
                for it and may not call a PR ready or merge without one for the exact head. Off, a
                missing review is not a blocker; findings and requested changes that exist still
                are. Separate from the review by a different model below.
              </ToggleSection>
            </div>
            <div className="card" id={REVIEW_GATE_ID}>
              <IndependentReviewSection
                project={project}
                setting={review}
                onChanged={() => reload()}
              />
            </div>
            <div className="card">
              <ReviewPolicySection
                project={project}
                setting={reviewPolicy}
                onChanged={() => reload()}
              />
            </div>
          </div>
          {project === null && (
            <div
              className="settings-panel"
              role="tabpanel"
              id="settings-panel-instance"
              aria-labelledby="settings-tab-instance"
              hidden={active !== "instance"}
            >
              <div className="card">
                <InstanceExport />
              </div>
            </div>
          )}
        </>
      )}
    </section>
  );
}

const REVIEW_GATE_ID = "settings-independent-review";

/** In-page link; the hash is the router's, so scroll instead of navigating. */
function JumpTo({ target, children }: { target: string; children: ReactNode }) {
  return (
    <button
      type="button"
      className="link"
      onClick={() => document.getElementById(target)?.scrollIntoView({ behavior: "smooth" })}
    >
      {children}
    </button>
  );
}

type Runtime = "auto" | "builtin" | "nanoclaw";
const RUNTIMES: { value: Runtime; label: string }[] = [
  { value: "auto", label: "Automatic" },
  { value: "builtin", label: "Built-in (inside Argus)" },
  { value: "nanoclaw", label: "NanoClaw (container)" },
];

/** The internal orchestrator's switch and runtime (builtin-orchestrator spec 3.14). */
function OrchestratorSection(props: {
  enabled: boolean;
  runtime: Runtime;
  notice?: string | null;
  onChanged: () => void;
}) {
  const { enabled, runtime, notice, onChanged } = props;
  const action = useAction();
  const [failure, setFailure] = useState<{ message: string; running: boolean }>();

  async function write(key: string, value: unknown, pendingKey: string) {
    await action.run(async () => {
      setFailure(undefined);
      try {
        await putSetting(key, value, null);
        onChanged();
      } catch (e) {
        const running = e instanceof ApiError && e.code === "orchestrator_running";
        const details =
          e instanceof ApiError && e.details.length ? `: ${e.details.join("; ")}` : "";
        setFailure({ message: `${e instanceof Error ? e.message : String(e)}${details}`, running });
      }
    }, pendingKey);
  }

  return (
    <section>
      <div className="toolbar">
        <h3>Internal orchestrator</h3>
      </div>
      <p className="muted small">
        {enabled ? "Enabled." : "Disabled."} The runtime applies when it is enabled: Built-in runs
        inside Argus on an API-key, custom or local account; NanoClaw runs a container. Automatic
        picks Built-in when such an account exists. Changing it needs a stopped orchestrator.
      </p>
      <DeprecationNotice message={notice} />
      <div className="toolbar">
        <label>
          Runtime{" "}
          <select
            aria-label="orchestrator runtime"
            value={runtime}
            disabled={action.busy}
            onChange={(e) => void write("orchestrator.runtime", e.target.value, "runtime")}
          >
            {RUNTIMES.map((r) => (
              <option key={r.value} value={r.value}>
                {r.label}
              </option>
            ))}
          </select>
        </label>
        <ActionButton
          pending={action.is("enabled")}
          disabled={action.busy}
          action={() => write("orchestrator.enabled", !enabled, "enabled")}
        >
          {enabled ? "Disable" : "Enable"}
        </ActionButton>
      </div>
      {failure && (
        <p className="error" role="alert">
          {failure.message}
          {failure.running && enabled && (
            <>
              {" "}
              <button
                type="button"
                className="link"
                onClick={() => void write("orchestrator.enabled", false, "enabled")}
              >
                Disable
              </button>
            </>
          )}
        </p>
      )}
    </section>
  );
}

function ModelsSection(props: {
  project: string | null;
  setting?: SettingValue;
  onChanged: () => void;
}) {
  const { project, setting, onChanged } = props;
  if (project === null) {
    return (
      <>
        {setting?.notice && (
          <p className="error" role="alert">
            {setting.notice}
          </p>
        )}
        <ModelPreferences />
      </>
    );
  }
  return <ProjectModelsEditor project={project} setting={setting} onChanged={onChanged} />;
}

function ProjectModelsEditor(props: {
  project: string;
  setting?: SettingValue;
  onChanged: () => void;
}) {
  const { project, setting, onChanged } = props;
  const [draft, setDraft] = useState<Draft>({ harness: {}, implementation: {} });
  const [failure, setFailure] = useState<string>();
  const [done, setDone] = useState<string>();
  const action = useAction();
  const inherited = setting?.source !== "project";

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const override = await fetchModelsOverride(project);
        if (cancelled) return;
        if (override.value && typeof override.value === "object") {
          setDraft(toDraft(override.value as Parameters<typeof toDraft>[0]));
        } else {
          setDraft({ harness: {}, implementation: {} });
        }
      } catch (e) {
        if (!cancelled) setFailure(e instanceof Error ? e.message : String(e));
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [project, setting?.updated_at]);

  async function save() {
    await action.run(async () => {
      setFailure(undefined);
      setDone(undefined);
      try {
        await putSetting("models", compactDraft(draft), project);
        setDone("Saved project model override.");
        onChanged();
      } catch (e) {
        setFailure(e instanceof Error ? e.message : String(e));
      }
    }, "save");
  }

  async function reset() {
    await action.run(async () => {
      setFailure(undefined);
      setDone(undefined);
      try {
        await resetSetting("models", project);
        setDraft({ harness: {}, implementation: {} });
        setDone("Reset to inherited.");
        onChanged();
      } catch (e) {
        setFailure(e instanceof Error ? e.message : String(e));
      }
    }, "reset");
  }

  return (
    <section className="model-preferences">
      <div className="toolbar">
        <h3>Model preferences</h3>
      </div>
      <p className="muted small">
        Project override: only the chains you set here replace the global ones for this project.
        Leave a map empty to inherit it. Effective source:{" "}
        <strong>{setting ? sourceLabel(setting.source) : "…"}</strong>
        {setting?.revision && (
          <>
            {" "}
            · revision <code title={setting.revision}>{setting.revision.slice(0, 8)}</code>
          </>
        )}
      </p>
      <ModelPreferencesEditor draft={draft} onChange={setDraft} empties={emptyChains(draft)} />
      <div className="toolbar model-actions">
        <ActionButton
          type="button"
          disabled={action.busy}
          pending={action.is("save")}
          action={() => void save()}
        >
          Save override
        </ActionButton>
        <ActionButton
          type="button"
          disabled={action.busy || inherited}
          pending={action.is("reset")}
          action={() => void reset()}
        >
          Reset to inherited
        </ActionButton>
      </div>
      {failure && (
        <p className="error" role="alert">
          {failure}
        </p>
      )}
      {done && <p className="small">{done}</p>}
    </section>
  );
}

function IndependentReviewSection(props: {
  project: string | null;
  setting?: SettingValue;
  onChanged: () => void;
}) {
  const { project, setting, onChanged } = props;
  const value = (setting?.value ?? { mode: "off", max_rounds: 3 }) as IndependentReview;
  const [mode, setMode] = useState<ReviewMode>(value.mode);
  const [rounds, setRounds] = useState(value.max_rounds);
  const [repairs, setRepairs] = useState(value.max_repairs ?? 0);
  const action = useAction();
  const [failure, setFailure] = useState<string>();
  const [done, setDone] = useState<string>();
  const inherited =
    setting?.source === "default" ||
    (project !== null && setting?.source !== "project") ||
    (project === null && setting?.source !== "global");

  useEffect(() => {
    setMode(value.mode);
    setRounds(value.max_rounds);
    setRepairs(value.max_repairs ?? 0);
  }, [value.mode, value.max_rounds, value.max_repairs, setting?.updated_at]);

  async function save() {
    await action.run(async () => {
      setFailure(undefined);
      setDone(undefined);
      try {
        await putSetting(
          "review.independent",
          { ...value, mode, max_rounds: rounds, max_repairs: repairs },
          project,
        );
        setDone("Saved.");
        onChanged();
      } catch (e) {
        setFailure(e instanceof Error ? e.message : String(e));
      }
    }, "save");
  }

  async function reset() {
    await action.run(async () => {
      setFailure(undefined);
      setDone(undefined);
      try {
        await resetSetting("review.independent", project);
        setDone("Reset to inherited.");
        onChanged();
      } catch (e) {
        setFailure(e instanceof Error ? e.message : String(e));
      }
    }, "reset");
  }

  return (
    <section>
      <div className="toolbar">
        <h3>Independent code review</h3>
      </div>
      <p className="muted small">
        Require review by a different model before a code task succeeds. Stored setting:{" "}
        <strong>{setting ? sourceLabel(setting.source) : "…"}</strong>. The reviewer is the first
        model in the execution chains that differs from the author's in model and model vendor.
      </p>
      <div className="review-fields">
        <label>
          Mode
          <select
            aria-label="independent review mode"
            value={mode}
            onChange={(e) => setMode(e.target.value as ReviewMode)}
          >
            <option value="off">Off</option>
            <option value="different_model">Require review by a different model</option>
            <option value="different_provider">
              Require review by a different model from a different provider
            </option>
          </select>
        </label>
        <label>
          Max rounds
          <input
            aria-label="independent review max rounds"
            type="number"
            min={1}
            max={20}
            value={rounds}
            onChange={(e) => setRounds(Number(e.target.value) || 1)}
          />
        </label>
        <label>
          Repair an approved PR that breaks (attempts)
          <input
            aria-label="independent review max repairs"
            type="number"
            min={0}
            max={3}
            value={repairs}
            onChange={(e) => setRepairs(Math.min(3, Math.max(0, Number(e.target.value) || 0)))}
          />
        </label>
      </div>
      <div className="toolbar model-actions">
        <ActionButton
          type="button"
          disabled={action.busy}
          pending={action.is("save")}
          action={() => void save()}
        >
          Save
        </ActionButton>
        <ActionButton
          type="button"
          disabled={action.busy || inherited}
          pending={action.is("reset")}
          action={() => void reset()}
        >
          Reset to inherited
        </ActionButton>
      </div>
      {failure && (
        <p className="error" role="alert">
          {failure}
        </p>
      )}
      {done && <p className="small">{done}</p>}
    </section>
  );
}

/** A global-only integer setting: number input, Save and Reset to default. */
function IntegerSetting(props: {
  label: string;
  settingKey: string;
  min: number;
  max: number;
  setting?: SettingValue;
  onChanged: () => void;
}) {
  const { label, settingKey, min, max, setting, onChanged } = props;
  const current = typeof setting?.value === "number" ? setting.value : undefined;
  const [draft, setDraft] = useState<string>();
  const action = useAction();
  const [failure, setFailure] = useState<string>();
  const text = draft ?? (current === undefined ? "" : String(current));
  const value = Number(text);
  const valid = text.trim() !== "" && Number.isInteger(value) && value >= min && value <= max;

  async function write(change: () => Promise<unknown>, key: string) {
    await action.run(async () => {
      setFailure(undefined);
      try {
        await change();
        setDraft(undefined);
        onChanged();
      } catch (e) {
        setFailure(e instanceof Error ? e.message : String(e));
      }
    }, key);
  }

  return (
    <div className="toolbar model-actions">
      <label>
        {label}
        <input
          type="number"
          min={min}
          max={max}
          step={1}
          value={text}
          onChange={(e) => setDraft(e.target.value)}
        />
      </label>
      <span className="muted small">({setting ? sourceLabel(setting.source) : "…"})</span>
      <ActionButton
        type="button"
        disabled={action.busy || !valid || value === current}
        pending={action.is("save")}
        action={() => write(() => putSetting(settingKey, value, null), "save")}
      >
        Save
      </ActionButton>
      <ActionButton
        type="button"
        disabled={action.busy || setting?.source !== "global"}
        pending={action.is("reset")}
        action={() => write(() => resetSetting(settingKey, null), "reset")}
      >
        Reset to default
      </ActionButton>
      {failure && (
        <p className="error" role="alert">
          {failure}
        </p>
      )}
    </div>
  );
}

function ToggleSection(props: {
  title: string;
  settingKey: string;
  children: string;
  project: string | null;
  setting?: SettingValue;
  onChanged: () => void;
}) {
  const { title, settingKey, children, project, setting, onChanged } = props;
  const enabled = setting?.value === true;
  const action = useAction();
  const [failure, setFailure] = useState<string>();
  const overridden = setting?.source === (project === null ? "global" : "project");

  async function write(change: () => Promise<unknown>, key: string) {
    await action.run(async () => {
      setFailure(undefined);
      try {
        await change();
        onChanged();
      } catch (e) {
        setFailure(e instanceof Error ? e.message : String(e));
      }
    }, key);
  }

  return (
    <section>
      <div className="toolbar">
        <h3>{title}</h3>
      </div>
      <p className="muted small">
        {children} Currently <strong>{enabled ? "on" : "off"}</strong> (
        {setting ? sourceLabel(setting.source) : "…"}).
      </p>
      <div className="toolbar model-actions">
        <ActionButton
          type="button"
          disabled={action.busy}
          pending={action.is("toggle")}
          action={() => write(() => putSetting(settingKey, !enabled, project), "toggle")}
        >
          {enabled ? "Turn off" : "Turn on"}
        </ActionButton>
        <ActionButton
          type="button"
          disabled={action.busy || !overridden}
          pending={action.is("reset")}
          action={() => write(() => resetSetting(settingKey, project), "reset")}
        >
          Reset to inherited
        </ActionButton>
      </div>
      {failure && (
        <p className="error" role="alert">
          {failure}
        </p>
      )}
    </section>
  );
}
