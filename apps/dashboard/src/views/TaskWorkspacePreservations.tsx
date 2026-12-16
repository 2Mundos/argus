import type { components } from "@argus/api-client";
import { useState } from "react";
import { ActionButton, useAction } from "../ActionButton";
import { ApiError, api, call } from "../api";
import { DateChip } from "../DateChip";
import { useLiveData } from "../live";

type Preservation = components["schemas"]["WorkspacePreservationSummary"];

type Listing =
  | { kind: "ok"; items: Preservation[] }
  | { kind: "unconfigured" }
  | { kind: "hidden" }
  | { kind: "error"; message: string };

async function load(taskId: string, signal: AbortSignal): Promise<Listing> {
  try {
    const items = await call(
      api.GET("/api/tasks/{task_id}/workspace-preservations", {
        params: { path: { task_id: taskId } },
        signal,
      }),
    );
    return { kind: "ok", items };
  } catch (error) {
    if (signal.aborted) throw error;
    if (error instanceof ApiError) {
      if (error.status === 403) return { kind: "hidden" };
      if (error.status === 422) return { kind: "unconfigured" };
    }
    return {
      kind: "error",
      message: error instanceof Error ? error.message : "The preservations could not be loaded.",
    };
  }
}

/**
 * The task's verified workspace preservations on this node's recovery store (task
 * workspace recovery spec 3.3, 3.7): metadata only. Admins can preserve one attempt's
 * workspace; the list reloads on any event about the task, including
 * `task.workspace_preserved`. Hidden for a caller who cannot list.
 */
export function TaskWorkspacePreservations({
  taskId,
  defaultAttempt,
}: {
  taskId: string;
  defaultAttempt: number;
}) {
  const { data, reload } = useLiveData((signal) => load(taskId, signal), [taskId], {
    accepts: (event) => event.subject_id === taskId,
  });
  const [attempt, setAttempt] = useState<string>();
  const [instance, setInstance] = useState("");
  const [error, setError] = useState<string>();
  const [denied, setDenied] = useState(false);
  const action = useAction();
  if (!data || data.kind === "hidden") return null;

  const chosen = attempt ?? String(Math.max(defaultAttempt, 1));
  const valid = /^[1-9]\d*$/.test(chosen);

  async function preserve() {
    await action.run(async () => {
      setError(undefined);
      try {
        await call(
          api.POST("/api/tasks/{task_id}/workspace-preservations", {
            params: { path: { task_id: taskId } },
            body: {
              attempt: Number(chosen),
              ...(instance.trim() ? { source_instance_id: instance.trim() } : {}),
            },
          }),
        );
        reload();
      } catch (e) {
        if (e instanceof ApiError && (e.status === 401 || e.status === 403)) setDenied(true);
        else setError(e instanceof Error ? e.message : "The workspace could not be preserved.");
      }
    });
  }

  return (
    <section className="task-preservations" aria-label="Workspace preservations">
      <header className="task-section-label">Workspace preservations</header>
      {data.kind === "unconfigured" && (
        <p className="muted small">
          Workspace recovery is not configured for this task's pool, or the task has no compatible
          worker pool.
        </p>
      )}
      {data.kind === "error" && (
        <p className="error" role="alert">
          {data.message}
        </p>
      )}
      {data.kind === "ok" &&
        (data.items.length === 0 ? (
          <p className="muted small">No workspace has been preserved for this task.</p>
        ) : (
          <table>
            <thead>
              <tr>
                <th>Preservation</th>
                <th>Verified</th>
                <th>Attempt</th>
                <th>Agent</th>
                <th>Source instance</th>
                <th>Preserved</th>
                <th>Work in progress</th>
                <th>Branch</th>
              </tr>
            </thead>
            <tbody>
              {data.items.map((p) => (
                <tr key={p.preservation_id}>
                  <td>{p.preservation_id}</td>
                  <td>{p.verified ? "yes" : "no"}</td>
                  <td>{p.attempt != null ? `#${p.attempt}` : "—"}</td>
                  <td>{p.agent_id ?? "—"}</td>
                  <td>{p.source_instance_id ?? "—"}</td>
                  <td>
                    <DateChip at={p.preserved_at} />
                  </td>
                  <td>{p.has_wip ? "yes" : "no"}</td>
                  <td>{p.branch ?? "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        ))}
      {data.kind !== "unconfigured" && !denied && (
        <div className="actions left">
          <label>
            Attempt{" "}
            <input
              type="number"
              min={1}
              value={chosen}
              disabled={action.busy}
              onChange={(e) => setAttempt(e.target.value)}
            />
          </label>
          <label>
            Source instance (optional){" "}
            <input
              type="text"
              value={instance}
              disabled={action.busy}
              onChange={(e) => setInstance(e.target.value)}
            />
          </label>
          <ActionButton
            pending={action.busy}
            disabled={action.busy || !valid}
            action={preserve}
            pendingLabel="Preserving…"
          >
            Preserve workspace
          </ActionButton>
        </div>
      )}
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
    </section>
  );
}
