import { useState } from "react";
import type { Agent } from "./api";
import { GoalTray } from "./GoalTray";
import { useNow } from "./views/Activity";
import { WorkerChip } from "./WorkerChip";
import { useWorkerPanel } from "./WorkerPanel";

const RAIL_KEY = "argus.workers-rail";

function storedCollapsed(): boolean {
  try {
    return localStorage.getItem(RAIL_KEY) === "collapsed";
  } catch {
    return false;
  }
}

function rememberCollapsed(collapsed: boolean): void {
  try {
    localStorage.setItem(RAIL_KEY, collapsed ? "collapsed" : "open");
  } catch {
    // Private mode or a full store: the toggle still works for this view.
  }
}

/** The rail lists active workers only: draining and ended ones stay out. */
function activeWorkers(agents: Agent[] | undefined): Agent[] {
  return (agents ?? []).filter((a) => a.role === "worker" && a.state === "active");
}

function RailChevron({ collapsed }: { collapsed: boolean }) {
  return (
    <svg viewBox="0 0 16 16" width={14} height={14} aria-hidden="true">
      <path
        d={collapsed ? "M10 3 5 8l5 5" : "M6 3l5 5-5 5"}
        fill="none"
        stroke="currentColor"
        strokeWidth="1.75"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

/** Full-height rail: active workers, whose selection drives the main panel, then goals. */
export function WorkersSidebar({ selectedId }: { selectedId: string | null }) {
  const now = useNow(5000);
  const [collapsed, setCollapsed] = useState(storedCollapsed);
  const { agents, agentsError: error } = useWorkerPanel();
  const workers = activeWorkers(agents);
  const paused = workers.filter((a) => a.paused_since).length;
  const busy = workers.filter((a) => a.claimed_tasks > 0 && !a.paused_since).length;
  const quiet = workers.filter((a) => a.quiet_since && !a.paused_since).length;
  const summary =
    agents === undefined
      ? ""
      : `${workers.length} active${busy > 0 ? ` · ${busy} busy` : ""}${
          paused > 0 ? ` · ${paused} paused` : ""
        }${quiet > 0 ? ` · ${quiet} quiet` : ""}`;

  function toggleCollapsed() {
    setCollapsed((value) => {
      rememberCollapsed(!value);
      return !value;
    });
  }

  return (
    <aside className={`workers-rail${collapsed ? " collapsed" : ""}`} aria-label="Active workers">
      <header className="workers-rail-head">
        <div className="rail-title">
          {!collapsed && <p className="workers-rail-label">Workers</p>}
          {!collapsed && <a href="#workers/agents">View all</a>}
          <button
            type="button"
            className="workers-rail-toggle"
            aria-expanded={!collapsed}
            aria-controls="workers-rail-list"
            aria-label={collapsed ? "Expand workers" : "Collapse workers"}
            title={collapsed ? "Expand workers" : "Collapse workers"}
            onClick={toggleCollapsed}
          >
            <RailChevron collapsed={collapsed} />
          </button>
        </div>
        {!collapsed && summary && <p className="workers-rail-summary muted small">{summary}</p>}
      </header>
      {collapsed && workers.length > 0 && (
        <ul className="workers-rail-icons">
          {workers.map((a) => (
            <li key={a.id}>
              <WorkerChip agentId={a.id} agent={a} layout="icon" selected={a.id === selectedId} />
            </li>
          ))}
        </ul>
      )}
      <div id="workers-rail-list" hidden={collapsed}>
        {agents === undefined ? (
          <p className="workers-rail-empty muted small">{error ? "—" : "…"}</p>
        ) : workers.length === 0 ? (
          <p className="workers-rail-empty muted small">None active</p>
        ) : (
          <ul className="workers-list">
            {workers.map((a) => (
              <li key={a.id}>
                <WorkerChip
                  agentId={a.id}
                  agent={a}
                  layout="rail"
                  now={now}
                  selected={a.id === selectedId}
                />
              </li>
            ))}
          </ul>
        )}
      </div>
      <GoalTray collapsed={collapsed} />
    </aside>
  );
}
