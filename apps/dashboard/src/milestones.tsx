import type { Task, TaskState } from "./api";
import { DateChip } from "./DateChip";
import { shortId } from "./format";

// Progress milestones (docs/specs/progress-milestones.spec.md 3.4).

/** Minutes without any progress signal after which a claimed task is shown as quiet. */
export function parseNoSignalMinutes(raw: string | undefined): number {
  const n = Number(raw);
  return raw?.trim() && Number.isFinite(n) && n > 0 ? n : 10;
}
export const NO_SIGNAL_MINUTES = parseNoSignalMinutes(import.meta.env.VITE_NO_SIGNAL_MINUTES);

const LABELS: Record<string, string> = {
  commit_created: "Commit created",
  pr_opened: "PR opened",
  ci_running: "CI running",
  ci_passed: "CI passed",
  ci_failed: "CI failed",
  gate_failed: "Gate failed",
  waiting_input: "Waiting for input",
  looping: "Looping",
};

export type Signal = Pick<
  Task,
  | "state"
  | "progress_message"
  | "progress_percent"
  | "progress_at"
  | "progress_kind"
  | "progress_data"
> & { output_at?: string | null };

/**
 * Whole minutes of silence on a claimed task, or null while it is within `threshold`.
 * Silence is counted from the latest of the last progress note and the last log output.
 */
export function noSignalMinutes(
  task: Pick<Task, "state" | "progress_at"> & { output_at?: string | null },
  now: number,
  threshold = NO_SIGNAL_MINUTES,
): number | null {
  const last = Math.max(
    task.progress_at ? Date.parse(task.progress_at) : Number.NEGATIVE_INFINITY,
    task.output_at ? Date.parse(task.output_at) : Number.NEGATIVE_INFINITY,
  );
  if (task.state !== "claimed" || !Number.isFinite(last)) return null;
  const minutes = (now - last) / 60_000;
  return minutes > threshold ? Math.floor(minutes) : null;
}

const text = (v: unknown): string | null => (typeof v === "string" && v ? v : null);

const WAITING_ON: Record<string, string> = { ci: "Waiting on CI", review: "Waiting on review" };

/** "Waiting on CI for #412 · 6 min" (task-helpers spec 3.7); null for any other kind. */
function waitingText(data: Record<string, unknown>, now: number): string | null {
  const on = typeof data.on === "string" ? WAITING_ON[data.on] : undefined;
  if (!on) return null;
  const since = typeof data.since === "string" ? Date.parse(data.since) : Number.NaN;
  const ref = text(data.ref);
  const minutes = Number.isFinite(since) ? Math.max(0, Math.floor((now - since) / 60_000)) : null;
  return `${on}${ref ? ` for ${ref}` : ""}${minutes == null ? "" : ` · ${minutes} min`}`;
}

/**
 * Milestone label, short SHA, PR link and when it happened; nothing for a task without a
 * kind. `compact` (board cards) moves the SHA to the tooltip and shortens the time.
 */
export function MilestoneLine({
  task,
  now,
  compact = false,
}: {
  task: Signal;
  now: number;
  compact?: boolean;
}) {
  if (!task.progress_kind) return null;
  const data = (task.progress_data ?? {}) as Record<string, unknown>;
  const sha = text(data.sha);
  const shortSha = sha && shortId(sha).slice(0, 7);
  const url = text(data.url);
  const number = typeof data.number === "number" ? data.number : null;
  const at = text(data.at) ?? task.progress_at;
  const link = url && /^https?:\/\//i.test(url) ? url : null;
  const waiting = task.progress_kind === "waiting" ? waitingText(data, now) : null;
  if (waiting)
    return (
      <span className="milestone small">
        <strong>{waiting}</strong>
      </span>
    );
  return (
    <span className="milestone small">
      <strong title={(compact && shortSha) || undefined}>
        {LABELS[task.progress_kind] ?? task.progress_kind}
      </strong>
      {shortSha && !compact && <code> {shortSha}</code>}
      {text(data.gate) && <> · {text(data.gate)}</>}
      {link && number != null && (
        <>
          {" "}
          <a
            href={link}
            target="_blank"
            rel="noopener noreferrer"
            // The card is a button: keep the click from opening the drawer, and open the
            // link ourselves because browsers differ on anchors inside buttons.
            onClick={(e) => {
              e.stopPropagation();
              e.preventDefault();
              window.open(link, "_blank", "noopener,noreferrer");
            }}
          >
            #{number}
          </a>
        </>
      )}
      {at && (
        <span className="muted">
          {" · "}
          <DateChip at={at} now={now} short={compact} />
        </span>
      )}
    </span>
  );
}

const PIE_RADIUS = 6;
const PIE_CIRCUMFERENCE = 2 * Math.PI * PIE_RADIUS;

/** States whose chip lives inside the card's corner mark instead of the meta row. */
export const MARK_STATES = new Set<TaskState>(["claimed", "succeeded", "cancelled"]);

function clampPercent(percent: number): number {
  return Math.min(100, Math.max(0, Math.round(percent)));
}

/** The last reported overall progress: a small pie with its percentage. */
export function ProgressPie({ percent }: { percent: number }) {
  const value = clampPercent(percent);
  return (
    <span className="progress-pie" role="img" aria-label={`${value}% complete`}>
      <svg viewBox="0 0 16 16" aria-hidden="true" className={value === 100 ? "done" : undefined}>
        {value === 100 ? (
          <path className="check" d="M3 8.5l3.2 3.2L13 4.8" />
        ) : (
          <>
            <circle className="track" cx="8" cy="8" r={PIE_RADIUS} />
            <circle
              className="value"
              cx="8"
              cy="8"
              r={PIE_RADIUS}
              strokeDasharray={`${(value / 100) * PIE_CIRCUMFERENCE} ${PIE_CIRCUMFERENCE}`}
            />
          </>
        )}
      </svg>
      <span>{value}%</span>
    </span>
  );
}

/**
 * Card corner mark: progress pie fused with claimed / succeeded / cancelled so the
 * meta row does not repeat those chips. Other states show a plain pie once there is progress.
 */
export function TaskCardMark({
  state,
  percent,
}: {
  state: TaskState;
  percent: number | null | undefined;
}) {
  if (state === "succeeded") {
    return (
      <span
        className="progress-pie task-mark state-succeeded"
        role="img"
        aria-label="succeeded"
        title="succeeded"
      >
        <svg viewBox="0 0 16 16" aria-hidden="true" className="done">
          <circle className="mark-disc" cx="8" cy="8" r="7" />
          <path className="check" d="M3.4 8.4l3.1 3.1L12.8 4.7" />
        </svg>
      </span>
    );
  }
  if (state === "cancelled") {
    return (
      <span
        className="progress-pie task-mark state-cancelled"
        role="img"
        aria-label="cancelled"
        title="cancelled"
      >
        <svg viewBox="0 0 16 16" aria-hidden="true" className="done">
          <circle className="track" cx="8" cy="8" r={PIE_RADIUS} />
          <path className="ban" d="M4.1 4.1l7.8 7.8" />
        </svg>
      </span>
    );
  }
  const value = clampPercent(percent ?? 0);
  if (state === "claimed") {
    const label = `in progress · ${value}%`;
    return (
      <span
        className="progress-pie task-mark state-claimed is-live"
        role="img"
        aria-label={label}
        title={label}
      >
        <svg viewBox="0 0 16 16" aria-hidden="true">
          <circle className="track" cx="8" cy="8" r={PIE_RADIUS} />
          {value > 0 ? (
            <>
              <circle
                className="value"
                cx="8"
                cy="8"
                r={PIE_RADIUS}
                strokeDasharray={`${(value / 100) * PIE_CIRCUMFERENCE} ${PIE_CIRCUMFERENCE}`}
              />
              <circle
                className="orbit"
                cx="8"
                cy="8"
                r={PIE_RADIUS}
                strokeDasharray={`${0.12 * PIE_CIRCUMFERENCE} ${PIE_CIRCUMFERENCE}`}
              />
            </>
          ) : (
            <circle
              className="spinner"
              cx="8"
              cy="8"
              r={PIE_RADIUS}
              strokeDasharray={`${0.28 * PIE_CIRCUMFERENCE} ${PIE_CIRCUMFERENCE}`}
            />
          )}
        </svg>
      </span>
    );
  }
  return value > 0 ? <ProgressPie percent={value} /> : null;
}

/** The quiet-agent warning for a claimed task, or nothing. */
export function NoSignal({ task, now }: { task: Signal; now: number }) {
  const minutes = noSignalMinutes(task, now);
  if (minutes == null) return null;
  return (
    <span className="no-signal small" role="status">
      No signal for {minutes} min
    </span>
  );
}

/**
 * What a claimed task card shows for progress: the overall pie, the milestone (if any),
 * a note newer than it, and the no-signal warning, with the last note marked stale when
 * quiet.
 */
export function TaskSignal({ task, now }: { task: Signal; now: number }) {
  const quiet = noSignalMinutes(task, now) != null;
  const at = (task.progress_data as { at?: string } | null)?.at;
  const newerNote =
    !task.progress_kind ||
    (at && task.progress_at && Date.parse(task.progress_at) - Date.parse(at) > 1000);
  const note = task.progress_message && newerNote;
  return (
    <>
      <NoSignal task={task} now={now} />
      <MilestoneLine task={task} now={now} compact />
      {note && (
        <span className={quiet ? "progress stale" : "progress"}>
          <span className="small" title={task.progress_message ?? undefined}>
            {quiet && "Last note: "}
            {task.progress_message}
          </span>
        </span>
      )}
    </>
  );
}
