import { useState } from "react";
import { api, call, ENDED_STATES, type Project } from "../api";
import { DateChip } from "../DateChip";
import { useLiveData } from "../live";
import { PageHeader } from "../PageHeader";
import { fetchSettings } from "../settings";
import { useHash } from "../unsaved";
import { GitIdentityEditor } from "./GitIdentityEditor";
import { MergeQueue } from "./MergeQueue";
import { ProjectGoals } from "./ProjectGoals";
import { ProjectGraph } from "./ProjectGraph";
import { ProjectRepositoryDialog } from "./ProjectRepositoryDialog";
import { ProjectSpecs } from "./ProjectSpecs";
import { Settings, settingsHash } from "./Settings";
import { TaskDefaultsEditor } from "./TaskDefaultsEditor";
import { Tasks } from "./Tasks";

type Stats = Awaited<ReturnType<typeof loadStats>>[number];

function loadStats(signal: AbortSignal) {
  return call(api.GET("/api/projects/stats", { signal }));
}

const STATE_ORDER = [
  "ready",
  "claimed",
  "blocked",
  "awaiting_approval",
  "in_review",
  "pending",
  "succeeded",
  "failed",
  "cancelled",
];

/** Task counts in a stable order; states the API reports beyond the known ones follow. */
export function taskCounts(tasks: Record<string, number>): [string, number][] {
  const known = STATE_ORDER.filter((s) => (tasks[s] ?? 0) > 0).map((s): [string, number] => [
    s,
    tasks[s] ?? 0,
  ]);
  const extra = Object.entries(tasks)
    .filter(([s, n]) => n > 0 && !STATE_ORDER.includes(s))
    .sort(([a], [b]) => a.localeCompare(b));
  return [...known, ...extra];
}

const SECTIONS = {
  overview: "Overview",
  specs: "Specs",
  goals: "Goals",
  tasks: "Tasks",
  graph: "Graph",
  "merge-queue": "Merge queue",
  settings: "Settings",
  "task-defaults": "Task defaults",
} as const;
type Section = keyof typeof SECTIONS;

/** `#projects` lists every project; `#projects/<slug>[/<section>[/<id>][?query]]` opens one. */
export function projectRoute(hash: string): {
  slug: string | null;
  section: Section;
  goalId: string | null;
  newGoal: boolean;
  goalFilter: string | null;
  specPath: string | null;
} {
  const [pathPart = "", queryPart] = hash.replace(/^#/, "").split("?");
  const [, slug, section, subId] = pathPart.split("/");
  const params = new URLSearchParams(queryPart ?? "");
  const resolvedSection: Section =
    section && section in SECTIONS ? (section as Section) : "overview";
  return {
    slug: slug ? decodeURIComponent(slug) : null,
    section: resolvedSection,
    goalId: resolvedSection === "goals" && subId ? decodeURIComponent(subId) : null,
    newGoal: resolvedSection === "goals" && params.get("new") === "1",
    goalFilter: resolvedSection === "graph" ? params.get("goal_id") : null,
    specPath: resolvedSection === "specs" ? params.get("path") : null,
  };
}

export const projectHash = (slug: string, section: Section = "overview") =>
  `#projects/${encodeURIComponent(slug)}${section === "overview" ? "" : `/${section}`}`;

export function Projects() {
  const route = projectRoute(useHash());
  const {
    data: projects,
    error: projectsError,
    reload: reloadProjects,
  } = useLiveData((signal) => call(api.GET("/api/projects", { signal })), []);
  const { data: stats, error: statsError, reload: reloadStats } = useLiveData(loadStats, []);
  const [editing, setEditing] = useState<string | null>(null);
  const [notice, setNotice] = useState<string>();

  const byslug = new Map((stats ?? []).map((s) => [s.slug, s]));

  function saved(p: Project) {
    setEditing(null);
    setNotice(
      p.repository_url ? `Repository for ${p.name} saved.` : `Repository for ${p.name} cleared.`,
    );
    reloadProjects();
    reloadStats();
  }

  const selected = route.slug ? projects?.find((p) => p.slug === route.slug) : undefined;
  const workspaceProjects = (projects ?? []).filter((p) => p.slug !== "global");

  return (
    <section className="projects">
      {route.slug === null ? (
        <PageHeader title="Projects" />
      ) : (
        <PageHeader title={selected?.name ?? route.slug} lead={selected?.description || undefined}>
          <label>
            Project{" "}
            <select
              aria-label="Project"
              value={route.slug}
              onChange={(e) => {
                window.location.hash = projectHash(e.target.value, route.section);
              }}
            >
              {!selected && <option value={route.slug}>{route.slug}</option>}
              {workspaceProjects.map((p) => (
                <option key={p.slug} value={p.slug}>
                  {p.name}
                </option>
              ))}
            </select>
          </label>
          <a href="#projects">All projects</a>
        </PageHeader>
      )}
      {selected &&
        selected.slug !== "global" &&
        (route.section === "overview" || route.section === "task-defaults") && (
          <p className="muted small">
            An admin token is required to change the repository or task defaults.
          </p>
        )}
      {route.slug && notice && (
        <p className="notice" role="status">
          {notice}
        </p>
      )}
      {projectsError && (
        <p className="error" role="alert">
          Could not load projects: {projectsError.message}{" "}
          <button type="button" className="link" onClick={reloadProjects}>
            Retry
          </button>
        </p>
      )}
      {statsError && (
        <p className="error" role="alert">
          Project statistics are unavailable: {statsError.message}.{" "}
          {route.slug && "Repository information may be incomplete. "}
          <button type="button" className="link" onClick={reloadStats}>
            Retry
          </button>
        </p>
      )}
      {projects === undefined && !projectsError && <p className="muted">Loading projects…</p>}
      {route.slug === null ? (
        <>
          {projects?.length === 0 && <p className="muted">No projects yet.</p>}
          {projects && projects.length > 0 && (
            <ul className="project-list">
              {projects.map((project) => (
                <li key={project.slug}>
                  <ProjectRow project={project} stats={byslug.get(project.slug)} />
                </li>
              ))}
            </ul>
          )}
        </>
      ) : (
        projects !== undefined &&
        (route.slug === "global" ? (
          <p className="muted">
            The global scope has no repository or tasks of its own; its task defaults are the{" "}
            <a href={settingsHash("global")}>global settings</a>.
          </p>
        ) : !selected ? (
          <p className="error" role="alert">
            There is no project <code>{route.slug}</code>. <a href="#projects">All projects</a>
          </p>
        ) : (
          <>
            <nav className="subtabs" aria-label="Project sections">
              {(Object.keys(SECTIONS) as Section[]).map((section) => (
                <a
                  key={section}
                  href={projectHash(selected.slug, section)}
                  aria-current={section === route.section ? "page" : undefined}
                >
                  {SECTIONS[section]}
                </a>
              ))}
              <a href={settingsHash(selected.slug)}>Other settings</a>
            </nav>
            {route.section === "specs" ? (
              <ProjectSpecs
                key={`${selected.slug}:${route.specPath ?? ""}`}
                project={selected.slug}
                initialPath={route.specPath}
              />
            ) : route.section === "goals" ? (
              <ProjectGoals
                key={`${selected.slug}:${route.goalId ?? ""}:${route.newGoal ? "new" : ""}`}
                project={selected.slug}
                goalId={route.goalId}
                startNew={route.newGoal}
              />
            ) : route.section === "tasks" ? (
              <Tasks project={selected.slug} showHeader={false} />
            ) : route.section === "merge-queue" ? (
              <MergeQueue key={selected.slug} project={selected.slug} />
            ) : route.section === "settings" ? (
              <Settings scope={selected.slug} showHeader={false} />
            ) : route.section === "task-defaults" ? (
              <div className="card">
                <TaskDefaultsEditor key={selected.slug} project={selected.slug} />
              </div>
            ) : route.section === "graph" ? (
              <ProjectGraph
                key={`${selected.slug}:${route.goalFilter ?? ""}`}
                project={selected.slug}
                goalId={route.goalFilter}
              />
            ) : (
              <ProjectCard
                key={selected.slug}
                project={selected}
                stats={byslug.get(selected.slug)}
                statsUnknown={stats === undefined}
                onEdit={() => {
                  setNotice(undefined);
                  setEditing(selected.slug);
                }}
              />
            )}
          </>
        ))
      )}
      {editing && (
        <ProjectRepositoryDialog slug={editing} onCancel={() => setEditing(null)} onSaved={saved} />
      )}
    </section>
  );
}

function ProjectRow({ project, stats }: { project: Project; stats: Stats | undefined }) {
  const open =
    stats &&
    Object.entries(stats.tasks).reduce(
      (total, [state, n]) => (ENDED_STATES.some((ended) => ended === state) ? total : total + n),
      0,
    );
  const blocked = stats?.tasks.blocked ?? 0;
  const summaryId = `project-status-${project.slug}`;
  return (
    <a
      className="project-row"
      href={projectHash(project.slug)}
      aria-label={project.name}
      aria-describedby={summaryId}
    >
      <strong>{project.name}</strong>
      <span className="project-summary" id={summaryId}>
        {stats &&
          (project.slug === "global" ? (
            <span>
              {stats.knowledge_pages} knowledge {stats.knowledge_pages === 1 ? "page" : "pages"}
            </span>
          ) : (
            <>
              <span>{open} open</span>
              <span className={blocked ? "warn" : undefined}>{blocked} blocked</span>
            </>
          ))}
      </span>
      <span aria-hidden="true">›</span>
    </a>
  );
}

function ProjectCard({
  project,
  stats,
  statsUnknown,
  onEdit,
}: {
  project: Project;
  stats: Stats | undefined;
  statsUnknown: boolean;
  onEdit: () => void;
}) {
  return (
    <article className="card project-card">
      <dl className="facts">
        <dt>Project ID</dt>
        <dd>
          <code>{project.slug}</code>
        </dd>
        <dt>Repository</dt>
        <dd>
          <Repository project={project} stats={stats} statsUnknown={statsUnknown} />
        </dd>
        {stats && (
          <>
            <dt>Tasks</dt>
            <dd>
              {taskCounts(stats.tasks).length === 0 ? (
                <span className="muted">none</span>
              ) : (
                taskCounts(stats.tasks).map(([state, n]) => (
                  <span key={state} className={`badge state-${state}`}>
                    {n} {state.replace("_", " ")}
                  </span>
                ))
              )}
              {stats.archived_tasks > 0 && (
                <span className="muted small"> · {stats.archived_tasks} archived</span>
              )}
            </dd>
            <dt>Last task activity</dt>
            <dd>
              {stats.last_task_activity_at ? (
                <DateChip at={stats.last_task_activity_at} />
              ) : (
                <span className="muted">no tasks yet</span>
              )}
            </dd>
            <dt>Knowledge pages</dt>
            <dd>{stats.knowledge_pages}</dd>
          </>
        )}
      </dl>
      <div className="actions left">
        <button type="button" onClick={onEdit}>
          {project.repository_url ? "Edit repository" : "Set repository"}
        </button>
      </div>
      <ProjectGitIdentity slug={project.slug} />
    </article>
  );
}

function Repository({
  project,
  stats,
  statsUnknown,
}: {
  project: Project;
  stats: Stats | undefined;
  statsUnknown: boolean;
}) {
  if (stats?.repository_source === "invalid") {
    return (
      <>
        <code>{project.repository_url}</code>
        <span className="muted small"> is stored but cannot be used; set a valid repository.</span>
      </>
    );
  }
  if (stats?.repository_source === "conflict") {
    return (
      <span className="muted">
        The pools name different repositories for this project, so Argus cannot pick one. Set it
        here to make every worker agree.
      </span>
    );
  }
  if (stats?.repository_source === "pools" && stats.repository_url) {
    return (
      <>
        <code>{stats.repository_url}</code>
        <span className="muted small">
          {" "}
          from the pools' allowlists
          {project.repository_url ? "; the stored value is not usable" : "; not set on the project"}
        </span>
      </>
    );
  }
  if (project.repository_url) {
    return <code>{project.repository_url}</code>;
  }
  if (statsUnknown) {
    return <span className="muted">Not set on the project; pool allowlists not checked.</span>;
  }
  return <span className="muted">Not configured. Tasks that push code will block.</span>;
}

/** Whether the project inherits the global git identity or overrides it (settings.spec.md 3.8). */
function ProjectGitIdentity({ slug }: { slug: string }) {
  const { data, error, reload } = useLiveData((signal) => fetchSettings(slug, signal), [slug]);
  const setting = (data?.settings ?? []).find((s) => s.key === "git.identity");
  return (
    <div>
      <h4>Git author</h4>
      {error && (
        <p className="error" role="alert">
          Could not load the git author: {error.message}
        </p>
      )}
      {data && <GitIdentityEditor project={slug} setting={setting} onChanged={reload} />}
    </div>
  );
}
