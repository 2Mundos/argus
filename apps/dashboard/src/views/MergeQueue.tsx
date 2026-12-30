import { useState } from "react";
import { ActionButton } from "../ActionButton";
import {
  type ArgusEvent,
  api,
  call,
  download,
  fetchText,
  type MergeQueueEntry,
  type MergeQueueEvidence,
  type MergeQueueHalt,
} from "../api";
import { DateChip } from "../DateChip";
import { useLiveData } from "../live";
import { projectHash } from "./Projects";

type Cause = NonNullable<MergeQueueEntry["cause"]>;

const PAGE = 25;
/** Characters of a log on screen; the download has the rest. */
const LOG_SHOWN = 200_000;

const CAUSES: Record<Cause, string> = {
  pull_request: "The pull request",
  base_combination: "Bad combination with the base",
  flaky_test: "Flaky test",
  verifier: "The verifier",
};

const VERDICTS: Record<NonNullable<MergeQueueEntry["verdict"]>, [label: string, badge: string]> = {
  passed: ["passed", "state-succeeded"],
  failed: ["failed", "state-failed"],
  timed_out: ["timed out", "state-failed"],
  conflict: ["conflict", "state-failed"],
  infra_error: ["infrastructure error", "state-blocked"],
  cancelled: ["cancelled", "state-ready"],
};

const rejected = (e: MergeQueueEntry) =>
  e.verdict === "failed" || e.verdict === "timed_out" || e.verdict === "conflict";

function duration(seconds: number): string {
  if (seconds < 60) return `${Math.round(seconds)}s`;
  const whole = Math.round(seconds);
  return `${Math.floor(whole / 60)}m ${whole % 60}s`;
}

function Verdict({ entry }: { entry: MergeQueueEntry }) {
  const [label, badge] = entry.verdict
    ? VERDICTS[entry.verdict]
    : entry.state === "running"
      ? ["running", "state-claimed"]
      : ["waiting", "state-ready"];
  return <span className={`badge ${badge}`}>{label}</span>;
}

/** The pull request's output, as text only: it is not trusted. */
function CheckLog({ entry, check }: { entry: MergeQueueEntry; check: string }) {
  const [log, setLog] = useState<string>();
  const [failure, setFailure] = useState<string>();
  const path = `/api/projects/${encodeURIComponent(entry.project)}/merge-queue/entries/${entry.id}/logs/${check}`;

  async function show() {
    setFailure(undefined);
    try {
      setLog(await fetchText(path));
    } catch (err) {
      setFailure(`Could not load the log: ${(err as Error).message}`);
    }
  }

  return (
    <>
      {log === undefined ? (
        <ActionButton className="link" action={show} aria-label={`Show the log of ${check}`}>
          Log
        </ActionButton>
      ) : (
        <button
          type="button"
          className="link"
          aria-label={`Hide the log of ${check}`}
          onClick={() => setLog(undefined)}
        >
          Hide log
        </button>
      )}
      {failure && (
        <p className="error" role="alert">
          {failure}
        </p>
      )}
      {log !== undefined && (
        <div className="merge-queue-log">
          <p className="muted small">
            {log.length > LOG_SHOWN && "Only the end of the log is shown. "}
            <ActionButton
              className="link"
              action={async () => {
                try {
                  await download(path, `merge-queue-${entry.id}-${check}.log`);
                } catch (err) {
                  setFailure(`Could not download the log: ${(err as Error).message}`);
                }
              }}
            >
              Download
            </ActionButton>
          </p>
          <pre>{log.slice(-LOG_SHOWN) || "(no output)"}</pre>
        </div>
      )}
    </>
  );
}

function CauseEditor({ entry, onChanged }: { entry: MergeQueueEntry; onChanged: () => void }) {
  const [editing, setEditing] = useState(false);
  const [cause, setCause] = useState<Cause | "">("");
  const [note, setNote] = useState("");
  const [failure, setFailure] = useState<string>();

  async function save() {
    setFailure(undefined);
    try {
      await call(
        api.PUT("/api/projects/{slug}/merge-queue/entries/{entry_id}/cause", {
          params: { path: { slug: entry.project, entry_id: entry.id } },
          body: { cause: cause || null, note: note.trim() || null },
        }),
      );
      setEditing(false);
      onChanged();
    } catch (err) {
      setFailure((err as Error).message);
    }
  }

  if (!editing)
    return (
      <p className="small">
        {entry.cause ? (
          <>
            Cause: <strong>{CAUSES[entry.cause]}</strong>
            {entry.cause_note && <> · {entry.cause_note}</>}{" "}
          </>
        ) : (
          <span className="warn">No cause recorded. </span>
        )}
        <button
          type="button"
          className="link"
          onClick={() => {
            setCause(entry.cause ?? "");
            setNote(entry.cause_note ?? "");
            setEditing(true);
          }}
        >
          {entry.cause ? "Edit cause" : "Record cause"}
        </button>
      </p>
    );
  return (
    <div className="merge-queue-cause">
      <label>
        Cause{" "}
        <select value={cause} onChange={(e) => setCause(e.target.value as Cause | "")}>
          <option value="">Not recorded</option>
          {Object.entries(CAUSES).map(([value, label]) => (
            <option key={value} value={value}>
              {label}
            </option>
          ))}
        </select>
      </label>
      <label>
        Note{" "}
        <input
          value={note}
          maxLength={1000}
          disabled={!cause}
          onChange={(e) => setNote(e.target.value)}
        />
      </label>
      <ActionButton className="primary" action={save}>
        Save cause
      </ActionButton>
      <button type="button" onClick={() => setEditing(false)}>
        Close
      </button>
      {failure && (
        <p className="error" role="alert">
          {failure}
        </p>
      )}
    </div>
  );
}

function Entry({ entry, onChanged }: { entry: MergeQueueEntry; onChanged: () => void }) {
  const [failure, setFailure] = useState<string>();
  const params = { path: { slug: entry.project, entry_id: entry.id } };

  async function act(request: () => Promise<unknown>) {
    setFailure(undefined);
    try {
      await request();
      onChanged();
    } catch (err) {
      setFailure((err as Error).message);
    }
  }

  return (
    <li className="card merge-queue-entry" aria-label={`Pull request ${entry.pr_number}`}>
      <div className="merge-queue-head">
        <a href={entry.pr} target="_blank" rel="noreferrer">
          #{entry.pr_number}
        </a>
        <Verdict entry={entry} />
        <code title={entry.head_sha}>{entry.head_sha.slice(0, 9)}</code>
        {entry.landed_sha ? (
          <span className="small">
            merged by the queue as{" "}
            <code title={entry.landed_sha}>{entry.landed_sha.slice(0, 9)}</code>
          </span>
        ) : (
          entry.task_id && <span className="muted small">to be merged</span>
        )}
        {entry.retried && <span className="muted small">verified again later</span>}
        <span className="muted small">
          {entry.started_at && entry.finished_at && (
            <>
              took {duration(
                (Date.parse(entry.finished_at) - Date.parse(entry.started_at)) / 1000,
              )}{" "}
            </>
          )}
          <DateChip at={entry.finished_at ?? entry.started_at ?? entry.created_at} />
        </span>
        <span className="merge-queue-actions">
          {entry.state !== "done" && (
            <ActionButton
              action={() =>
                act(() =>
                  call(
                    api.POST("/api/projects/{slug}/merge-queue/entries/{entry_id}/cancel", {
                      params,
                    }),
                  ),
                )
              }
            >
              Cancel
            </ActionButton>
          )}
          {entry.can_retry && (
            <ActionButton
              action={() =>
                act(() =>
                  call(
                    api.POST("/api/projects/{slug}/merge-queue/entries/{entry_id}/retry", {
                      params,
                    }),
                  ),
                )
              }
            >
              Verify again
            </ActionButton>
          )}
        </span>
      </div>
      {failure && (
        <p className="error" role="alert">
          {failure}
        </p>
      )}
      {entry.reason && <p className="small merge-queue-reason">{entry.reason}</p>}
      {entry.checks.length > 0 && (
        <ul className="plain small">
          {entry.checks.map((c) => (
            <li key={c.name}>
              <code>{c.name}</code>{" "}
              <span className={c.exit_code === 0 ? "muted" : "warn"}>
                {c.exit_code === 0
                  ? "passed"
                  : c.exit_code === null
                    ? "timed out"
                    : `exit code ${c.exit_code}`}
              </span>{" "}
              <span className="muted">{duration(c.duration_s)}</span>{" "}
              <CheckLog entry={entry} check={c.name} />
            </li>
          ))}
        </ul>
      )}
      {rejected(entry) && <CauseEditor entry={entry} onChanged={onChanged} />}
    </li>
  );
}

function Evidence({ evidence }: { evidence: MergeQueueEvidence }) {
  const share = evidence.infra_window
    ? `${Math.round((evidence.infra_errors / evidence.infra_window) * 100)}%`
    : "none";
  return (
    <section className="card" aria-label="Progress towards landing">
      <h3>Progress towards landing</h3>
      <dl className="facts">
        <dt>Verified with the current checks</dt>
        <dd>
          {evidence.verified} of {evidence.verified_needed}
        </dd>
        <dt>Rejected, of the last {evidence.verified_needed}</dt>
        <dd>
          {evidence.rejected} ({evidence.without_cause} without a cause,{" "}
          {evidence.caused_by_verifier} caused by the verifier)
        </dd>
        <dt>Infrastructure errors</dt>
        <dd>
          {share} of the last {evidence.infra_window} (needs under 5%)
        </dd>
      </dl>
      <p className="muted small">
        {evidence.met ? "These numbers are met. " : "These numbers are not met yet. "}A person still
        checks that the queue runs the test suite and rejects pull requests broken on purpose.
      </p>
    </section>
  );
}

function Halt({
  project,
  halt,
  onChanged,
}: {
  project: string;
  halt: MergeQueueHalt;
  onChanged: () => void;
}) {
  const [failure, setFailure] = useState<string>();
  async function resume() {
    setFailure(undefined);
    try {
      await call(
        api.POST("/api/projects/{slug}/merge-queue/resume", {
          params: { path: { slug: project } },
        }),
      );
      onChanged();
    } catch (err) {
      setFailure((err as Error).message);
    }
  }
  return (
    <section className="card" aria-label="Halted">
      <p>
        <strong>The queue is halted and merges nothing:</strong> {halt.reason}.{" "}
        <DateChip at={halt.halted_at} />
      </p>
      <p className="muted small">Check the base branch before you resume it.</p>
      {failure && (
        <p className="error" role="alert">
          {failure}
        </p>
      )}
      <ActionButton action={resume}>Resume merging</ActionButton>
    </section>
  );
}

/** Turning landing on, and back to shadow. */
function Landing({
  project,
  base,
  onChanged,
}: {
  project: string;
  base: string | null;
  onChanged: () => void;
}) {
  const [reason, setReason] = useState("");
  const [failure, setFailure] = useState<string>();
  const params = { path: { slug: project } };
  const { data, error, reload } = useLiveData(
    (signal) => call(api.GET("/api/projects/{slug}/merge-queue/landing", { params, signal })),
    [project],
    { accepts: queueEvent(project) },
  );

  async function act(request: () => Promise<unknown>) {
    setFailure(undefined);
    try {
      await request();
      setReason("");
      reload();
      onChanged();
    } catch (err) {
      setFailure((err as Error).message);
    }
  }

  if (!data)
    return error ? (
      <p className="error" role="alert">
        Could not load the landing state: {error.message}
      </p>
    ) : null;
  return (
    <section className="card" aria-label="Landing">
      <h3>Landing</h3>
      {data.on ? (
        <>
          <p>The queue merges approved pull requests into {base}.</p>
          <ActionButton
            action={() =>
              act(() => call(api.DELETE("/api/projects/{slug}/merge-queue/landing", { params })))
            }
          >
            Back to shadow
          </ActionButton>
        </>
      ) : (
        <>
          <p className="muted small">
            When landing is on, the queue merges approved pull requests into {base} by itself. The
            forge must first require the status <code>argus/merge-queue</code> instead of the checks
            the queue replaces.
          </p>
          <Conditions title="Needed first" items={data.missing} />
          <Conditions title="Not shown by shadow yet" items={data.unmet} />
          {data.missing.length === 0 && data.unmet.length > 0 && (
            <label>
              Reason to turn it on anyway{" "}
              <input value={reason} maxLength={1000} onChange={(e) => setReason(e.target.value)} />
            </label>
          )}
          <ActionButton
            disabled={data.missing.length > 0 || (data.unmet.length > 0 && !reason.trim())}
            action={() =>
              act(() =>
                call(
                  api.POST("/api/projects/{slug}/merge-queue/landing", {
                    params,
                    body: { reason: reason.trim() || null },
                  }),
                ),
              )
            }
          >
            Turn landing on
          </ActionButton>
        </>
      )}
      {failure && (
        <p className="error" role="alert">
          {failure}
        </p>
      )}
    </section>
  );
}

function Conditions({ title, items }: { title: string; items: string[] }) {
  if (items.length === 0) return null;
  return (
    <>
      <p className="small">{title}:</p>
      <ul className="small">
        {items.map((item) => (
          <li key={item}>{item}</li>
        ))}
      </ul>
    </>
  );
}

const queueEvent = (project: string) => (event: ArgusEvent) =>
  event.subject_type === "settings" ||
  (event.subject_type === "project" &&
    event.subject_id === project &&
    event.kind.startsWith("merge_queue."));

/** A project's merge queue (docs/specs/merge-queue.spec.md 3.6, 3.7). */
export function MergeQueue({ project }: { project: string }) {
  const [limit, setLimit] = useState(PAGE);
  const { data, error, reload } = useLiveData(
    (signal) =>
      call(
        api.GET("/api/projects/{slug}/merge-queue", {
          params: { path: { slug: project }, query: { limit } },
          signal,
        }),
      ),
    [project],
    { accepts: queueEvent(project) },
  );

  return (
    <div className="merge-queue">
      {error && (
        <p className="error" role="alert">
          Could not load the merge queue: {error.message}{" "}
          <button type="button" className="link" onClick={reload}>
            Retry
          </button>
        </p>
      )}
      {!data && !error && <p className="muted">Loading the merge queue…</p>}
      {data && (
        <>
          <p className="muted">
            {data.mode === "off"
              ? "The merge queue is off for this project."
              : data.mode === "land"
                ? `Land mode: the queue merges a task's pull request into ${data.base} once it passes there. A person merges the others.`
                : `Shadow mode: each open pull request is merged with ${data.base} and checked. Nothing is merged or blocked.`}
          </p>
          {data.halt && <Halt project={project} halt={data.halt} onChanged={reload} />}
          {data.evidence && <Evidence evidence={data.evidence} />}
          {data.mode !== "off" && <Landing project={project} base={data.base} onChanged={reload} />}
          {(data.mode !== "off" || data.active.length > 0) && (
            <section aria-label="In the queue">
              <h3>In the queue</h3>
              {data.active.length === 0 ? (
                <p className="muted">Nothing is waiting.</p>
              ) : (
                <ul className="plain merge-queue-list">
                  {data.active.map((e) => (
                    <Entry key={e.id} entry={e} onChanged={reload} />
                  ))}
                </ul>
              )}
            </section>
          )}
          <section aria-label="Finished">
            <h3>Finished</h3>
            {data.items.length === 0 ? (
              <p className="muted">Nothing has finished yet.</p>
            ) : (
              <ul className="plain merge-queue-list">
                {data.items.map((e) => (
                  <Entry key={e.id} entry={e} onChanged={reload} />
                ))}
              </ul>
            )}
            {data.has_more &&
              (limit < 100 ? (
                <button
                  type="button"
                  onClick={() => {
                    setLimit(100);
                    reload();
                  }}
                >
                  Show more
                </button>
              ) : (
                <p className="muted small">
                  Showing the newest {data.items.length} of {data.total}.
                </p>
              ))}
          </section>
        </>
      )}
    </div>
  );
}

/** The newest queue entry of the task's pull request; nothing when there is none. */
export function TaskMergeQueue({ taskId, project }: { taskId: string; project: string }) {
  const { data } = useLiveData(
    (signal) =>
      call(
        api.GET("/api/tasks/{task_id}/merge-queue", {
          params: { path: { task_id: taskId } },
          signal,
        }),
      ).catch(() => null),
    [taskId],
    {
      accepts: (event) =>
        queueEvent(project)(event) ||
        (event.subject_type === "task" && event.subject_id === taskId),
    },
  );
  const entry = data?.[0];
  if (!entry) return null;
  return (
    <section aria-label="Merge queue">
      <header className="task-section-label">Merge queue</header>
      <p className="small">
        <a href={entry.pr} target="_blank" rel="noreferrer">
          #{entry.pr_number}
        </a>{" "}
        <Verdict entry={entry} /> <code>{entry.head_sha.slice(0, 9)}</code>{" "}
        <DateChip at={entry.finished_at ?? entry.started_at ?? entry.created_at} /> ·{" "}
        <a href={projectHash(project, "merge-queue")}>Open the queue</a>
      </p>
    </section>
  );
}
