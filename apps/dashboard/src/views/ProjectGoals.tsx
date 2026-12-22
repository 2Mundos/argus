import { useEffect, useState } from "react";
import { api, call } from "../api";
import { DateChip } from "../DateChip";
import { useLiveData } from "../live";
import { GoalDetail } from "./GoalDetail";
import { consumeGoalPrefill, GoalDraftForm, type GoalDraftPrefill } from "./GoalDraftForm";
import { projectHash } from "./Projects";

export function ProjectGoals({
  project,
  goalId,
  startNew,
}: {
  project: string;
  goalId?: string | null;
  startNew?: boolean;
}) {
  const [includeClosed, setIncludeClosed] = useState(false);
  const [creating, setCreating] = useState(Boolean(startNew));
  const [prefill, setPrefill] = useState<GoalDraftPrefill | null>(null);
  const [preferText, setPreferText] = useState(false);

  useEffect(() => {
    if (startNew) {
      setPrefill(consumeGoalPrefill());
      setCreating(true);
    }
  }, [startNew]);

  const { data, error, reload } = useLiveData(
    (signal) =>
      goalId
        ? Promise.resolve(null)
        : call(
            api.GET("/api/projects/{slug}/goals", {
              params: {
                path: { slug: project },
                query: { include_closed: includeClosed },
              },
              signal,
            }),
          ),
    [project, includeClosed, goalId],
  );

  if (goalId) {
    return (
      <GoalDetail
        project={project}
        goalId={goalId}
        onBack={() => {
          window.location.hash = projectHash(project, "goals");
        }}
      />
    );
  }

  if (creating) {
    return (
      <GoalDraftForm
        project={project}
        initialPrefill={prefill}
        defaultSourceKind={preferText ? "text" : undefined}
        onCancel={() => {
          setCreating(false);
          setPrefill(null);
          setPreferText(false);
          if (startNew) window.location.hash = projectHash(project, "goals");
        }}
        onCreated={(g) => {
          setCreating(false);
          setPrefill(null);
          setPreferText(false);
          window.location.hash = `${projectHash(project, "goals")}/${encodeURIComponent(g.id)}`;
        }}
      />
    );
  }

  return (
    <div className="project-goals">
      <div className="goals-toolbar">
        <label className="check small">
          <input
            type="checkbox"
            checked={includeClosed}
            onChange={(e) => setIncludeClosed(e.target.checked)}
          />
          Show completed and cancelled
        </label>
        <button
          type="button"
          onClick={() => {
            setPrefill(null);
            setPreferText(true);
            setCreating(true);
          }}
        >
          Text goal
        </button>
        <button
          type="button"
          className="primary"
          onClick={() => {
            setPrefill(null);
            setPreferText(false);
            setCreating(false);
            window.location.hash = projectHash(project, "specs");
          }}
        >
          New goal
        </button>
      </div>

      {error && (
        <p className="error" role="alert">
          Could not load goals: {error.message}{" "}
          <button type="button" className="link" onClick={reload}>
            Retry
          </button>
        </p>
      )}
      {!data && !error && <p className="muted">Loading goals…</p>}
      {data && data.items.length === 0 && (
        <p className="muted">
          No {includeClosed ? "" : "open "}goals yet. Create one from a{" "}
          <a href={projectHash(project, "specs")}>repository spec</a>, from text, or a chat message.
        </p>
      )}
      {data && data.items.length > 0 && (
        <ul className="goals-list">
          {data.items.map((g) => (
            <li key={g.id}>
              <a
                className="card goal-row"
                href={`${projectHash(project, "goals")}/${encodeURIComponent(g.id)}`}
              >
                <div className="goal-row-main">
                  <strong>{g.title}</strong>
                  <div className="goal-badges">
                    <span className={`badge goal-state-${g.state}`}>{g.state}</span>
                    <span className="badge">
                      {g.mode === "track_only" ? "track only" : "automatic"}
                    </span>
                    <span className="muted small">
                      {g.verified_count} / {g.total_criteria} verified
                    </span>
                    {g.idle_reason && (
                      <span className={`badge goal-idle-${g.idle_reason}`}>{g.idle_reason}</span>
                    )}
                  </div>
                </div>
                <div className="goal-row-meta small muted">
                  <span>
                    {g.source_kind === "spec" && g.source_path && (
                      <>
                        <a
                          href={`${projectHash(project, "specs")}?path=${encodeURIComponent(g.source_path)}`}
                        >
                          <code>{g.source_path}</code>
                        </a>{" "}
                        ·{" "}
                      </>
                    )}
                    {g.next_action ?? ""}
                  </span>
                  <span>
                    {g.latest_change ? `${g.latest_change} · ` : ""}
                    <DateChip at={g.updated_at} />
                  </span>
                </div>
              </a>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
