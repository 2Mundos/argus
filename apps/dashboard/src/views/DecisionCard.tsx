import { useState } from "react";
import { ActionButton, useAction } from "../ActionButton";
import { api, call, type DecisionDetail, type InboxItem } from "../api";
import { DateChip } from "../DateChip";
import { actor, shortId } from "../format";
import { useLiveData } from "../live";
import { Markdown } from "../Markdown";
import { TaskLabel } from "../TaskLabel";
import type { Draft } from "./InboxBatch";

/** Task subjects get "<Project> - <title>"; goal subjects link straight to the goal. */
function DecisionSubject({
  decision,
  project,
}: {
  decision: DecisionDetail;
  project?: string | null;
}) {
  const isTask = decision.subject_type === "task" && decision.subject_title != null;
  const { data: task } = useLiveData(
    (signal) =>
      isTask
        ? call(
            api.GET("/api/tasks/{task_id}", {
              params: { path: { task_id: decision.subject_id } },
              signal,
            }),
          )
        : Promise.resolve(null),
    [decision.subject_id],
  );
  if (isTask && task) return <TaskLabel title={task.title} project={task.project} />;
  if (decision.subject_type === "goal" && project) {
    return (
      <a
        href={`#projects/${encodeURIComponent(project)}/goals/${encodeURIComponent(decision.subject_id)}`}
      >
        {decision.subject_title ?? shortId(decision.subject_id)}
      </a>
    );
  }
  return <>{decision.subject_title ?? shortId(decision.subject_id)}</>;
}

export function DecisionCard(props: {
  decision: DecisionDetail;
  item: InboxItem;
  draft: Draft;
  onDraft: (draft: Draft) => void;
  selected?: boolean;
  canSelect?: boolean;
  onSelect?: (on: boolean) => void;
  onAnswered?: () => void;
}) {
  const { decision, item, draft, selected } = props;
  const text = draft.text;
  const setText = (value: string) => props.onDraft({ ...draft, text: value });
  const [saveTo, setSaveTo] = useState<string | null>(null); // null: don't save; "": new page
  const [error, setError] = useState<string>();
  const action = useAction();

  const canPromote =
    decision.kind === "approval" &&
    Array.isArray(decision.payload?.promote) &&
    decision.payload.promote.includes("pr");

  async function answer(choice?: string, promote?: "pr") {
    await action.run(
      async () => {
        setError(undefined);
        try {
          await call(
            api.POST("/api/decisions/{decision_id}/answer", {
              params: { path: { decision_id: decision.id } },
              body: {
                choice: choice ?? null,
                text,
                promote: promote ?? null,
                save_to_knowledge:
                  saveTo === null ? null : saveTo === "" ? {} : { page_id: saveTo },
              },
            }),
          );
          props.onAnswered?.();
        } catch (err) {
          setError((err as Error).message);
        }
      },
      promote ? "approve-pr" : (choice ?? "answer"),
    );
  }

  const textLabel =
    decision.kind === "question" ? "Answer" : decision.kind === "review" ? "Notes" : "Reason";
  const fields = (
    <>
      <label>
        {textLabel} {decision.options ? "(optional)" : ""}
        <textarea rows={2} value={text} onChange={(e) => setText(e.target.value)} />
      </label>
      {decision.kind === "question" && !selected && (
        <SaveToKnowledge value={saveTo} onChange={setSaveTo} />
      )}
    </>
  );
  return (
    <article className="card decision">
      <header>
        <span className="badge">{decision.kind}</span>
        <span className="muted small">
          {decision.audience !== "any" && <>for {decision.audience} · </>}
          {decision.subject_type.replace("knowledge_", "")}{" "}
          <strong>
            {item.task && decision.subject_type === "task" ? (
              <TaskLabel title={item.task.title} project={item.task.project} />
            ) : (
              <DecisionSubject decision={decision} project={item.project} />
            )}
          </strong>{" "}
          · <DateChip at={decision.created_at} /> by {actor(decision.requested_by)}
        </span>
      </header>
      {props.onSelect && (
        <p className="muted small">
          {item.impact > 0
            ? `Blocks ${item.impact} task${item.impact === 1 ? "" : "s"}: ${item.blocks.map((b) => b.title).join(", ")}`
            : "Blocks no tasks"}
        </p>
      )}
      <p className="question">{decision.question}</p>
      {decision.kind === "knowledge" && <ProposalPreview proposalId={decision.subject_id} />}
      {!props.onSelect && decision.options ? (
        <details className="today-note" open={Boolean(text) || saveTo !== null}>
          <summary>
            {decision.kind === "question" ? "Add a note or save to knowledge" : "Add a note"}
          </summary>
          {fields}
        </details>
      ) : (
        fields
      )}
      {props.onSelect && (
        <div className="row">
          <label className="check">
            <input
              type="checkbox"
              checked={selected}
              disabled={!selected && !props.canSelect}
              onChange={(e) => props.onSelect?.(e.target.checked)}
            />
            Add to batch
          </label>
          {selected && decision.options && (
            <select
              aria-label={`Batch answer for ${decision.question}`}
              value={draft.choice ?? ""}
              onChange={(e) => props.onDraft({ ...draft, choice: e.target.value || null })}
            >
              <option value="">Choose an answer…</option>
              {decision.options.map((o) => (
                <option key={o} value={o}>
                  {o}
                </option>
              ))}
            </select>
          )}
        </div>
      )}
      {error && <p className="error">{error}</p>}
      <div className="actions left">
        {decision.options ? (
          decision.options.map((option) => (
            <ActionButton
              type="button"
              key={option}
              pending={action.is(option)}
              disabled={action.busy}
              className={option === "reject" ? "danger" : "primary"}
              action={() => answer(option)}
            >
              {canPromote && option === "approve" ? "approve as investigation" : option}
            </ActionButton>
          ))
        ) : (
          <ActionButton
            type="button"
            className="primary"
            pending={action.is("answer")}
            disabled={action.busy || !text.trim()}
            action={() => answer()}
          >
            Send answer
          </ActionButton>
        )}
        {canPromote && (
          <ActionButton
            type="button"
            pending={action.is("approve-pr")}
            disabled={action.busy}
            className="primary"
            action={() => answer("approve", "pr")}
          >
            approve with PR (pr_merged, done on merge)
          </ActionButton>
        )}
      </div>
    </article>
  );
}

function ProposalPreview({ proposalId }: { proposalId: string }) {
  const { data: proposal } = useLiveData(
    (signal) =>
      call(
        api.GET("/api/knowledge/proposals/{proposal_id}", {
          params: { path: { proposal_id: proposalId } },
          signal,
        }),
      ),
    [proposalId],
  );
  if (!proposal) return null;
  return (
    <details className="proposal">
      <summary>
        Proposed {proposal.page_id ? "revision" : "page"}: <strong>{proposal.title}</strong>{" "}
        <span className="muted small">in {proposal.project}</span>
      </summary>
      {proposal.summary && <p className="summary">{proposal.summary}</p>}
      <Markdown>{proposal.body || "_Empty._"}</Markdown>
    </details>
  );
}

function SaveToKnowledge(props: { value: string | null; onChange: (v: string | null) => void }) {
  const { data: pages } = useLiveData(
    (signal) => call(api.GET("/api/knowledge/pages", { signal })),
    [],
  );
  return (
    <div className="row">
      <label className="check">
        <input
          type="checkbox"
          checked={props.value !== null}
          onChange={(e) => props.onChange(e.target.checked ? "" : null)}
        />
        Also save the answer to knowledge
      </label>
      {props.value !== null && (
        <select value={props.value} onChange={(e) => props.onChange(e.target.value)}>
          <option value="">as a new page (in the task's project)</option>
          {(pages ?? []).map((p) => (
            <option key={p.id} value={p.id}>
              append to: {p.title} ({p.project})
            </option>
          ))}
        </select>
      )}
    </div>
  );
}
