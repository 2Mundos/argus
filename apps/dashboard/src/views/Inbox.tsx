import { useRef, useState } from "react";
import { ActionButton, useAction } from "../ActionButton";
import { api, call, type InboxGroup, type InboxItem } from "../api";
import { blockReasonText } from "../blockCopy";
import { shortId } from "../format";
import { useLiveData } from "../live";
import { PageHeader } from "../PageHeader";
import { dur, quietFacts } from "../stall";
import { TaskLabel } from "../TaskLabel";
import { BudgetBlockAction } from "./BudgetBlockAction";
import { DecisionCard } from "./DecisionCard";
import { BatchPanel, type Draft, type Entry, isAnswerable, MAX_BATCH } from "./InboxBatch";
import { projectHash } from "./Projects";
import { RepositoryBlockAction } from "./RepositoryBlockAction";
import { TaskDetail } from "./TaskDetail";
import { TaskSteers } from "./TaskSteers";

const KIND_ORDER = ["question", "approval", "review", "knowledge", "policy", "none"] as const;

function itemKind(item: InboxItem): string {
  return item.decision_kind ?? "none";
}

function kindLabel(kind: string): string {
  if (kind === "none") return "No decision";
  return kind.charAt(0).toUpperCase() + kind.slice(1);
}

function kindSections(
  groups: InboxGroup[],
  byGroup: Map<string, InboxItem[]>,
  totals: Record<string, number> | undefined,
) {
  const byKind = new Map<string, Map<string, InboxGroup[]>>();
  for (const group of groups) {
    const present = new Set((byGroup.get(group.key) ?? []).map(itemKind));
    for (const kind of present) {
      const projects = byKind.get(kind) ?? new Map<string, InboxGroup[]>();
      const name = group.project ?? "Pools";
      const list = projects.get(name) ?? [];
      list.push(group);
      projects.set(name, list);
      byKind.set(kind, projects);
    }
  }
  const rank = new Map<string, number>(KIND_ORDER.map((kind, index) => [kind, index]));
  return [...byKind.keys()]
    .sort((a, b) => (rank.get(a) ?? 99) - (rank.get(b) ?? 99) || a.localeCompare(b))
    .map((kind) => ({
      kind,
      count:
        totals?.[kind] ??
        [...byGroup.values()].flat().filter((item) => itemKind(item) === kind).length,
      projects: [...(byKind.get(kind) ?? [])],
    }));
}

export function Inbox() {
  const [order, setOrder] = useState<"age" | "impact">("age");
  const [blockingOnly, setBlockingOnly] = useState(false);
  const [drafts, setDrafts] = useState<Record<string, Draft>>({});
  const [selected, setSelected] = useState<string[]>([]);
  // The entries under confirmation, frozen when the step opens so results stay listed.
  const [batch, setBatch] = useState<Entry[] | null>(null);
  const confirming = batch !== null;
  const [taskDrawer, setTaskDrawer] = useState<string | null>(null);
  const requestIds = useRef(new Map<string, string>());
  const { data: page, error } = useLiveData(
    (signal) =>
      call(
        api.GET("/api/inbox", {
          params: { query: { view: "detail", limit: 100, order, blocking_only: blockingOnly } },
          signal,
        }),
      ),
    [order, blockingOnly],
  );
  const draftOf = (id: string): Draft => drafts[id] ?? { choice: null, text: "" };
  const byGroup = new Map<string, InboxItem[]>();
  for (const item of page?.items ?? [])
    byGroup.set(item.group, [...(byGroup.get(item.group) ?? []), item]);
  const entries: Entry[] = selected.flatMap((id) => {
    const decision = page?.items.find((i) => i.decision?.id === id)?.decision;
    return decision ? [{ decision, draft: draftOf(id) }] : [];
  });
  const ready = entries.length > 0 && entries.every(isAnswerable);
  const kinds = kindSections(page?.groups ?? [], byGroup, page?.totals_by_decision_kind);
  if (taskDrawer) {
    return (
      <section className="task-panel-page">
        <TaskDetail taskId={taskDrawer} variant="panel" onClose={() => setTaskDrawer(null)} />
      </section>
    );
  }
  return (
    <section>
      <PageHeader title="Inbox" lead="Decisions waiting for an answer.">
        <label>
          Sort
          <select value={order} onChange={(e) => setOrder(e.target.value as "age" | "impact")}>
            <option value="age">Oldest first</option>
            <option value="impact">Most blocked tasks first</option>
          </select>
        </label>
        <label className="check">
          <input
            type="checkbox"
            checked={blockingOnly}
            onChange={(e) => setBlockingOnly(e.target.checked)}
          />
          Blocking only
        </label>
      </PageHeader>
      {error && <p className="error">{error.message}</p>}
      {page?.items.length === 0 &&
        !error &&
        (blockingOnly ? (
          <p className="muted empty-state">Nothing matches the blocking-only filter.</p>
        ) : (
          <p className="muted empty-state">Nothing waiting for a decision.</p>
        ))}
      {page && page.total > page.items.length && (
        <p className="muted small">
          Showing the first {page.items.length} of {page.total} rows.
        </p>
      )}
      {confirming ? (
        <BatchPanel
          entries={batch}
          requestIds={requestIds.current}
          onResolved={(ids) => {
            for (const id of ids) requestIds.current.delete(id);
            setSelected((prev) => prev.filter((id) => !ids.includes(id)));
          }}
          onClose={() => setBatch(null)}
        />
      ) : (
        selected.length > 0 && (
          <div className="card batch-bar">
            {selected.length} selected (max {MAX_BATCH}){" "}
            <button
              type="button"
              className="primary"
              disabled={!ready}
              onClick={() => setBatch(entries)}
            >
              Review {selected.length} answer{selected.length === 1 ? "" : "s"}
            </button>
            {!ready && (
              <span className="muted small"> Every selected decision needs its own answer.</span>
            )}
          </div>
        )
      )}
      {kinds.map(({ kind, count, projects: kindProjects }) => (
        <div key={kind} className="inbox-kind">
          <h3>
            {kindLabel(kind)} <span className="nav-count">{count}</span>
          </h3>
          {kindProjects.map(([project, groups]) => (
            <div key={project} className="inbox-project">
              <h3>{project}</h3>
              {groups.map((g) => (
                <div key={g.key} className="inbox-group">
                  <h4>
                    {g.title ?? g.subject_type.replace("knowledge_", "")}{" "}
                    <span className="muted small">
                      {g.open_decisions} open · oldest {dur(g.oldest_age_s)} · {g.stalled_tasks}{" "}
                      stalled task{g.stalled_tasks === 1 ? "" : "s"}
                    </span>
                  </h4>
                  {(byGroup.get(g.key) ?? [])
                    .filter((item) => itemKind(item) === kind)
                    .map((item) =>
                      item.decision ? (
                        <DecisionCard
                          key={item.decision.id}
                          decision={item.decision}
                          item={item}
                          draft={draftOf(item.decision.id)}
                          onDraft={(d) =>
                            setDrafts((prev) => ({ ...prev, [item.decision!.id]: d }))
                          }
                          selected={selected.includes(item.decision.id)}
                          canSelect={selected.length < MAX_BATCH && !confirming}
                          onSelect={(on) => {
                            const id = item.decision!.id;
                            setSelected((prev) =>
                              on ? [...prev, id] : prev.filter((x) => x !== id),
                            );
                          }}
                        />
                      ) : item.subject_type === "merge_queue" ? (
                        <p key={item.subject_id} className="card">
                          {item.title}.{" "}
                          <a href={projectHash(item.subject_id, "merge-queue")}>Open the queue</a>
                        </p>
                      ) : item.state === "claimed" ? (
                        <QuietClaimCard
                          key={item.subject_id}
                          item={item}
                          onOpenTask={() => setTaskDrawer(item.subject_id)}
                        />
                      ) : item.failed_dependencies.length > 0 ? (
                        <p key={item.subject_id} className="muted small">
                          {item.title ?? shortId(item.subject_id)} is stalled behind{" "}
                          {item.failed_dependencies.map(shortId).join(", ")}.
                        </p>
                      ) : (
                        <BlockedCard
                          key={item.subject_id}
                          item={item}
                          onOpenTask={() => setTaskDrawer(item.subject_id)}
                        />
                      ),
                    )}
                </div>
              ))}
            </div>
          ))}
        </div>
      ))}
    </section>
  );
}

function BlockedCard({ item, onOpenTask }: { item: InboxItem; onOpenTask: () => void }) {
  const reason = blockReasonText(item.task?.block_reason);
  return (
    <article className="card">
      <p>
        <TaskLabel title={item.title ?? shortId(item.subject_id)} project={item.project} /> is
        blocked{reason ? `: ${reason}` : ""}.
      </p>
      {item.task?.error && <p className="small">{item.task.error}</p>}
      {item.task?.block_reason === "env_repository_unconfigured" && item.project && (
        <RepositoryBlockAction taskId={item.subject_id} project={item.project} />
      )}
      {item.task?.block_reason === "budget_exhausted" && <BudgetBlockAction task={item.task} />}
      <div className="actions left">
        <button type="button" className="link" onClick={onOpenTask}>
          Open task
        </button>
      </div>
    </article>
  );
}

/** What the worker host last saw for a quiet claim (stall visibility 3.7). */
function QuietClaimCard({ item, onOpenTask }: { item: InboxItem; onOpenTask: () => void }) {
  const [steerOpen, setSteerOpen] = useState(false);
  const [error, setError] = useState<string>();
  const action = useAction();
  const task = item.task;
  const attempt = item.attempt ?? task?.attempt ?? 1;
  const assigneeId = task?.assignee_agent_id ?? null;

  const quietLine = quietFacts({
    age_s: item.age_s,
    last_signal_at: item.last_signal_at,
    last_signal_source: item.last_signal_source,
    stall_cause: item.stall_cause,
  });
  const quietSentence = quietLine.charAt(0).toUpperCase() + quietLine.slice(1);

  async function release() {
    await action.run(async () => {
      setError(undefined);
      try {
        await call(
          api.POST("/api/tasks/{task_id}/release", {
            params: { path: { task_id: item.subject_id } },
            body: { reason: "quiet in inbox", attempt: item.attempt ?? undefined },
          }),
        );
      } catch (err) {
        setError((err as Error).message);
      }
    });
  }

  return (
    <article className="card quiet-claim">
      <p>
        <TaskLabel title={item.title ?? shortId(item.subject_id)} project={item.project} />:{" "}
        {quietSentence}
      </p>
      {error && <p className="error">{error}</p>}
      <div className="actions left">
        <button type="button" className="link" onClick={onOpenTask}>
          Open task
        </button>
        <ActionButton type="button" pending={action.busy} action={() => void release()}>
          Release
        </ActionButton>
        <button type="button" disabled={action.busy} onClick={() => setSteerOpen((o) => !o)}>
          {steerOpen ? "Close steer" : "Steer"}
        </button>
      </div>
      <TaskSteers
        taskId={item.subject_id}
        attempt={attempt}
        claimed={true}
        assigneeId={assigneeId}
        composerOpen={steerOpen}
        onComposerOpenChange={setSteerOpen}
      />
    </article>
  );
}
