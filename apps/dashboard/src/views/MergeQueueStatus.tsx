import { type ArgusEvent, api, call, type MergeQueueStatus as Status } from "../api";
import { useLiveData } from "../live";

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

function tone({ halted, running, waiting, not_queued }: Status): string {
  if (halted) return "halted";
  if (not_queued > 0) return "attention";
  return running || waiting > 0 ? "active" : "idle";
}

/** Each merge queue that is on, in the live status bar (merge queue spec 3.6). */
export function MergeQueueStatus({ now }: { now: number }) {
  const { data } = useLiveData((signal) => call(api.GET("/api/merge-queues", { signal })), [], {
    accepts,
  });
  if (!data?.length) return null;
  return (
    <nav className="merge-queue-status" aria-label="Merge queues">
      {data.map((queue) => (
        <a
          key={queue.project}
          href={`#projects/${encodeURIComponent(queue.project)}/merge-queue`}
          data-tone={tone(queue)}
          title={
            queue.not_queued > 0
              ? "Not queued: approved work that waits for its merge outside the queue"
              : `Merge queue of ${queue.project} (${queue.mode})`
          }
        >
          {data.length > 1 ? queue.project : "Merge queue"}: {facts(queue, now)}
        </a>
      ))}
    </nav>
  );
}
