import { type ArgusEvent, api, call, type MergeQueueStatus as Status } from "../api";
import { useLiveData } from "../live";
import { Icon } from "../PrimaryNav";

const accepts = (event: ArgusEvent) =>
  event.subject_type === "settings" ||
  event.kind.startsWith("merge_queue.") ||
  // A task that starts or stops waiting for its merge.
  event.kind.startsWith("review.") ||
  (event.subject_type === "task" && "to" in event.data);

function elapsed(since: string, now: number): string {
  const minutes = Math.floor((now - Date.parse(since)) / 60_000);
  return minutes < 1 ? "<1m" : minutes < 60 ? `${minutes}m` : `${Math.floor(minutes / 60)}h`;
}

function facts(queue: Status, now: number): string {
  const { halted, running, waiting, not_queued } = queue;
  const parts = [
    halted && "halted",
    running && `#${running.pr_number} running ${elapsed(running.started_at, now)}`,
    waiting > 0 && `${waiting} waiting`,
    not_queued > 0 && `${not_queued} not queued`,
  ].filter(Boolean);
  return parts.join(" · ") || "idle";
}

const priority = { halted: 0, attention: 1, active: 2, idle: 3 };

function tone({ halted, running, waiting, not_queued }: Status): keyof typeof priority {
  if (halted) return "halted";
  if (not_queued > 0) return "attention";
  return running || waiting > 0 ? "active" : "idle";
}

/** Each merge queue that is on, in the live status bar (merge queue spec 3.6). */
export function MergeQueueStatus({
  now,
  setOpen,
}: {
  now: number;
  setOpen: (open: boolean) => void;
}) {
  const { data } = useLiveData((signal) => call(api.GET("/api/merge-queues", { signal })), [], {
    accepts,
  });
  if (!data?.length) return null;
  const queues = [...data].sort((a, b) => priority[tone(a)] - priority[tone(b)]);
  return (
    <nav className="merge-queue-status" aria-label="Merge queues">
      {queues.map((queue) => (
        <a
          key={queue.project}
          href={`#projects/${encodeURIComponent(queue.project)}/merge-queue`}
          data-tone={tone(queue)}
          onClick={() => setOpen(false)}
          title={
            queue.not_queued > 0
              ? "Not queued: approved work that waits for its merge outside the queue"
              : `Merge queue of ${queue.project} (${queue.mode})`
          }
        >
          <Icon d="M6 8a3 3 0 1 0 0-6 3 3 0 0 0 0 6Zm0 0v13m0-13c0 6 6 9 10 9m6 0a3 3 0 1 0-6 0 3 3 0 0 0 6 0Z" />
          <span>
            <strong>{queues.length > 1 ? queue.project : "Merge queue"}</strong>:{" "}
            {facts(queue, now)}
          </span>
        </a>
      ))}
      {queues.length > 1 && (
        <button
          type="button"
          className="queue-more"
          aria-label={`Show all ${queues.length} merge queues`}
          onClick={(event) => {
            setOpen(true);
            event.currentTarget.parentElement?.querySelector("a")?.focus();
          }}
        >
          +{queues.length - 1}
        </button>
      )}
    </nav>
  );
}
