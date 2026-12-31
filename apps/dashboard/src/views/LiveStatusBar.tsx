import { type MouseEvent, useEffect, useId, useState } from "react";
import { type ArgusEvent, api, call, type Overview, type SystemSummary } from "../api";
import { DateChip } from "../DateChip";
import { describeEvent, isTransientEvent } from "../eventLine";
import { shortId } from "../format";
import { useLive } from "../live";
import { verdict } from "../overview";
import { useNow } from "./Activity";
import { EventList } from "./EventList";
import { MergeQueueStatus } from "./MergeQueueStatus";

const SEED_LIMIT = 100;
const MAX = 100;

/** The shell's existing loads, narrowed to what the strip shows (spec 3.4). */
export interface LiveStatusBarProps {
  system?: Pick<
    SystemSummary,
    "readiness" | "disk_guard" | "decisions_open" | "oldest_ready_age_s"
  >;
  overview?: Pick<Overview, "tasks">;
}

function ageShort(seconds: number): string {
  return seconds < 3600 ? `${Math.floor(seconds / 60)}m` : `${Math.floor(seconds / 3600)}h`;
}

/** Compact strip facts; a fact is absent while its source is loading or unremarkable. */
function stripFacts(props: LiveStatusBarProps): string[] {
  const facts: string[] = [];
  const { system, overview } = props;
  if (system) {
    const tone = verdict(system);
    if (tone === "failing" || tone === "degraded") {
      const bad = Object.entries(system.readiness.checks)
        .filter(([, check]) => check.status !== "ok")
        .map(([name]) => name);
      if (bad.length > 0) facts.push(`server ${tone}: ${bad.join(", ")}`);
    }
    if (system.disk_guard.claim_admission === "refused") facts.push("claims refused");
  }
  const counts: string[] = [];
  const claimed = overview?.tasks.claimed;
  if (typeof claimed === "number" && claimed > 0) counts.push(`${claimed} claimed`);
  const ready = overview?.tasks.ready;
  if (typeof ready === "number" && ready > 0) counts.push(`${ready} ready`);
  if (counts.length > 0) facts.push(counts.join(" · "));
  if (system) {
    const oldest = system.oldest_ready_age_s;
    if (typeof oldest === "number" && oldest >= 900) {
      facts.push(`oldest ready ${ageShort(oldest)}`);
    }
    if (system.decisions_open > 0) {
      facts.push(`${system.decisions_open} decision${system.decisions_open === 1 ? "" : "s"} open`);
    }
  }
  return facts;
}

/**
 * Fixed live status (live work spec 3.4): stream health + latest event on the
 * strip; click expands to a half-viewport scrollable feed.
 */
export function LiveStatusBar(props: LiveStatusBarProps) {
  const { status, subscribe } = useLive();
  const now = useNow();
  const feedId = useId();
  const [events, setEvents] = useState<ArgusEvent[]>([]);
  const [open, setOpen] = useState(false);

  useEffect(() => {
    let cancelled = false;
    let seeded = false;
    const early: ArgusEvent[] = [];

    const take = (next: ArgusEvent) => {
      if (isTransientEvent(next)) return;
      if (!seeded) {
        early.push(next);
        return;
      }
      setEvents((list) => [next, ...list].slice(0, MAX));
    };

    const unsubscribe = subscribe(take);
    call(api.GET("/api/events", { params: { query: { limit: SEED_LIMIT } } })).then(
      (history) => {
        if (cancelled) return;
        const clean = history.filter((e) => !isTransientEvent(e));
        const seen = new Set(clean.map((e) => e.id));
        const fromStream = early.filter((e) => !isTransientEvent(e) && !seen.has(e.id));
        setEvents([...fromStream.reverse(), ...clean].slice(0, MAX));
        seeded = true;
      },
      () => {
        if (cancelled) return;
        seeded = true;
        const fromStream = early.filter((e) => !isTransientEvent(e));
        if (fromStream.length) setEvents(fromStream.reverse().slice(0, MAX));
      },
    );

    return () => {
      cancelled = true;
      unsubscribe();
    };
  }, [subscribe]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open]);

  const facts = stripFacts(props);
  const latest = events[0];
  const latestSummary = latest ? describeEvent(latest) : "";
  const detail = latest ? (
    <>
      <DateChip at={latest.at} now={now} />
      {" · "}
      {latest.kind}
      {" · "}
      {latest.subject_type} {shortId(latest.subject_id)}
      {latestSummary ? ` · ${latestSummary}` : ""}
    </>
  ) : (
    "Waiting for events…"
  );

  function collapseFeedOnAction(e: MouseEvent) {
    if (!open) return;
    const target = e.target as HTMLElement;
    if (target.closest("button, a[href]")) setOpen(false);
  }

  return (
    <div className={`live-status${open ? " open" : ""}`}>
      <div
        id={feedId}
        className="live-status-feed"
        role="region"
        aria-label="Recent events"
        aria-hidden={!open}
        inert={open ? undefined : true}
        onClickCapture={collapseFeedOnAction}
      >
        <div className="live-status-feed-head">
          <span className="small">Recent events</span>
          <div className="live-status-feed-actions">
            <a href="#setup/events" className="small">
              All events
            </a>
            <button
              type="button"
              className="live-status-collapse"
              aria-label="Collapse recent events"
            >
              <svg viewBox="0 0 16 16" width={14} height={14} aria-hidden="true">
                <path
                  d="M4 6l4 4 4-4"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="1.75"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                />
              </svg>
              Collapse
            </button>
          </div>
        </div>
        <EventList events={events} />
      </div>
      <div className="live-status-row">
        <button
          type="button"
          className="live-status-strip"
          aria-label="Live status"
          aria-expanded={open}
          aria-controls={feedId}
          onClick={() => setOpen((v) => !v)}
        >
          <span className={`status status-${status}`} title={`Event stream: ${status}`}>
            {status}
          </span>
          <span className="live-status-line">{detail}</span>
          {facts.length > 0 && <span className="live-status-facts">{facts.join(" · ")}</span>}
        </button>
        <MergeQueueStatus now={now} setOpen={setOpen} />
      </div>
    </div>
  );
}
