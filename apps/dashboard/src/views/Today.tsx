import { useEffect, useState } from "react";
import { api, call, type InboxItem, type TaskState, type TaskSummary } from "../api";
import { blockReasonText } from "../blockCopy";
import { DateChip } from "../DateChip";
import { useLiveData } from "../live";
import { Markdown } from "../Markdown";
import { Icon } from "../PrimaryNav";
import { dur } from "../stall";
import { humanizeProject } from "../TaskLabel";
import { stateLabel } from "../TaskStateBadge";
import { NEW_TASK_HASH, tasksHash } from "../taskRoute";
import { DecisionCard } from "./DecisionCard";
import type { Draft } from "./InboxBatch";

const ACTIVE: TaskState[] = ["claimed", "in_review"];
const DONE: TaskState[] = ["succeeded"];
const LIMIT = 5;

function useTasks(state: TaskState[]) {
  return useLiveData(
    async (signal) => {
      const page = await call(
        api.GET("/api/tasks", {
          params: {
            query: {
              state,
              view: "summary",
              limit: LIMIT,
              archived: false,
              hide_review_children: true,
            },
          },
          signal,
        }),
      );
      // The generated union also covers compact and detail views.
      return page.items as TaskSummary[];
    },
    [],
    { accepts: (event) => event.subject_type === "task" },
  );
}

type Row = InboxItem | TaskSummary;
function key(row: Row) {
  return "subject_id" in row
    ? (row.decision_id ?? row.subject_type + ":" + row.subject_id)
    : row.id;
}

function RowLabel({ row }: { row: Row }) {
  const inbox = "subject_id" in row;
  const tone = inbox ? "waiting" : row.state;
  const title = row.title || (inbox && row.question) || "Untitled";
  const status = inbox ? (row.decision_kind ?? "Needs attention") : stateLabel(row.state);
  return (
    <>
      <span className={`today-mark today-${tone}`}>
        <Icon
          d={
            inbox
              ? "M12 8v5m0 3v.1M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0"
              : row.state === "succeeded"
                ? "M7 12l3 3 7-7M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0"
                : "M12 2a10 10 0 1 0 10 10M12 6v6l4 2"
          }
        />
      </span>
      <span>
        <strong title={title}>{title}</strong>
        <span className="muted small">
          {humanizeProject(row.project)} · {status}
          {inbox && row.impact > 0 && ` · blocks ${row.impact}`}
          {inbox && ` · ${dur(row.age_s)}`}
        </span>
      </span>
    </>
  );
}

function TaskPreview({ row }: { row: TaskSummary }) {
  const { data, error } = useLiveData(
    (signal) =>
      call(api.GET("/api/tasks/{task_id}", { params: { path: { task_id: row.id } }, signal })),
    [row.id],
    { accepts: (event) => event.subject_id === row.id },
  );
  return (
    <>
      <span className="muted">
        {humanizeProject(row.project)} · {stateLabel(row.state)} · Attempt {row.attempt}
      </span>
      <h2>{row.title}</h2>
      {error && <p className="error">Task details unavailable.</p>}
      {data?.result?.summary ? (
        <Markdown>{data.result.summary}</Markdown>
      ) : row.progress_message ? (
        <p>
          {row.progress_message} <DateChip at={row.progress_at} />
        </p>
      ) : (
        data?.spec && <Markdown>{data.spec}</Markdown>
      )}
      <a href={`#tasks/${row.id}`}>Open task →</a>
    </>
  );
}

function InboxPreview({
  item,
  draft,
  onDraft,
  onAnswered,
}: {
  item: InboxItem;
  draft: Draft;
  onDraft: (draft: Draft) => void;
  onAnswered: () => void;
}) {
  const reason = blockReasonText(item.task?.block_reason);
  return (
    <>
      {item.decision ? (
        <DecisionCard
          item={item}
          decision={item.decision}
          draft={draft}
          onDraft={onDraft}
          onAnswered={onAnswered}
        />
      ) : (
        <>
          <span className="muted">
            {humanizeProject(item.project)} ·{" "}
            {item.state ? stateLabel(item.state) : "Needs attention"}
          </span>
          <h2>{item.title}</h2>
          {reason && <p>Blocked because {reason}.</p>}
          {item.failed_dependencies.length > 0 && (
            <p>Waiting on failed or cancelled prerequisites.</p>
          )}
          {item.state === "claimed" && (
            <p>{item.task?.pause_reason === "quota" ? "Paused for quota." : "Worker is quiet."}</p>
          )}
        </>
      )}
      {item.blocks.length > 0 && (
        <section className="today-blocks">
          <h3>Waiting on this · {item.impact}</h3>
          {item.blocks.map((b) => (
            <a key={b.id} href={`#tasks/${b.id}`}>
              <Icon d="M4 5v7a3 3 0 0 0 3 3h13m-5-5 5 5-5 5" />
              {b.title}
            </a>
          ))}
        </section>
      )}
      {item.subject_type === "task" && !item.blocks.some((b) => b.id === item.subject_id) && (
        <a href={`#tasks/${item.subject_id}`}>Open task →</a>
      )}
      {item.subject_type === "merge_queue" && (
        <a href={`#projects/${encodeURIComponent(item.subject_id)}/merge-queue`}>
          Open merge queue →
        </a>
      )}
    </>
  );
}

export function Today() {
  const inbox = useLiveData(
    (signal) =>
      call(
        api.GET("/api/inbox", {
          params: { query: { view: "detail", limit: LIMIT, order: "impact" } },
          signal,
        }),
      ),
    [],
  );
  const active = useTasks(ACTIVE);
  const done = useTasks(DONE);
  const [picked, setPicked] = useState<string>();
  const [reading, setReading] = useState(false);
  const [drafts, setDrafts] = useState<Record<string, Draft>>({});
  const [answered, setAnswered] = useState<string[]>([]);
  const waiting = (inbox.data?.items ?? []).filter(
    (i) => !i.decision_id || !answered.includes(i.decision_id),
  );
  const seen = new Set(waiting.filter((i) => i.subject_type === "task").map((i) => i.subject_id));
  const groups = [
    { name: "Needs you", href: "#inbox", source: inbox, rows: waiting },
    {
      name: "In progress",
      href: tasksHash({ states: ACTIVE }),
      source: active,
      rows: (active.data ?? []).filter((t) => !seen.has(t.id)),
    },
    { name: "Completed", href: tasksHash({ states: DONE }), source: done, rows: done.data ?? [] },
  ];
  const rows: Row[] = groups.flatMap<Row>((g) => g.rows);
  const current = rows.find((r) => key(r) === picked) ?? rows[0];
  // Pin the first decision once visible so a live reorder cannot change the answer target.
  const decision = current && "subject_id" in current ? current.decision_id : null;
  useEffect(() => {
    if (decision) setPicked(decision);
  }, [decision]);
  return (
    <div className={`today${reading && current ? " reading" : ""}${!current ? " empty" : ""}`}>
      {answered.length > 0 && (
        <p className="today-sent" role="status">
          {answered.length === 1 ? "Answer sent." : `${answered.length} answers sent.`}
        </p>
      )}
      <div className="today-list">
        {groups.map(({ name, href, source, rows }) => (
          <section key={name}>
            <header>
              <h3>{name}</h3>
              <a href={href} aria-label={`View all · ${name}`}>
                View all
              </a>
            </header>
            {source.error ? (
              <p className="error">
                Could not refresh.{" "}
                <button className="link" type="button" onClick={source.reload}>
                  Retry
                </button>
              </p>
            ) : !source.data ? (
              <p>Loading…</p>
            ) : (
              !rows.length && (
                <p>{name === "Needs you" ? "No items waiting." : "No other tasks to show."}</p>
              )
            )}
            {rows.map((row) => (
              <button
                key={key(row)}
                type="button"
                className="today-row"
                aria-pressed={row === current}
                onClick={() => {
                  setPicked(key(row));
                  setReading(true);
                }}
              >
                <RowLabel row={row} />
              </button>
            ))}
          </section>
        ))}
      </div>
      <section className="today-reader" aria-label="Selected work">
        <button type="button" className="link today-back" onClick={() => setReading(false)}>
          ← All work
        </button>

        {current ? (
          "subject_id" in current ? (
            <InboxPreview
              key={key(current)}
              item={current}
              draft={drafts[key(current)] ?? { choice: null, text: "" }}
              onDraft={(value) => setDrafts((prev) => ({ ...prev, [key(current)]: value }))}
              onAnswered={() => {
                setAnswered((prev) => [...prev, key(current)]);
                setReading(false);
                inbox.reload();
              }}
            />
          ) : (
            <TaskPreview key={current.id} row={current} />
          )
        ) : (
          groups.every((g) => g.source.data && !g.source.error) && (
            <>
              <h2>Start a task</h2>
              <a href={NEW_TASK_HASH}>Create a task →</a>
            </>
          )
        )}
      </section>
    </div>
  );
}
