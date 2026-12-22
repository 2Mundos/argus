import { useLayoutEffect, useMemo, useRef, useState } from "react";
import { api, call, type TaskState } from "../api";
import { useLiveData } from "../live";
import { MARK_STATES } from "../milestones";
import { stateLabel } from "../TaskStateBadge";
import { type GraphEdge, layers, lineage } from "../taskGraph";

const NODE_W = 190;
const NODE_H = 46;
const GAP_X = 70;
const GAP_Y = 14;
const MARK_R = 5;
const MARK_C = 2 * Math.PI * MARK_R;

/** Same glyphs as the task-card corner marks, drawn in the graph SVG. */
function GraphStateMark({ state, x, y }: { state: TaskState; x: number; y: number }) {
  if (!MARK_STATES.has(state)) return null;
  return (
    <g
      className={`tg-mark tg-mark-${state}`}
      transform={`translate(${x}, ${y})`}
      aria-hidden="true"
    >
      {state === "succeeded" ? (
        <>
          <circle className="mark-disc" cx="7" cy="7" r="6.5" />
          <path className="check" d="M3.2 7.2l2.6 2.6L11 4.5" />
        </>
      ) : state === "cancelled" ? (
        <>
          <circle className="track" cx="7" cy="7" r={MARK_R} />
          <path className="ban" d="M3.5 3.5l7 7" />
        </>
      ) : (
        <>
          <circle className="track" cx="7" cy="7" r={MARK_R} />
          <circle
            className="spinner"
            cx="7"
            cy="7"
            r={MARK_R}
            strokeDasharray={`${0.28 * MARK_C} ${MARK_C}`}
          />
        </>
      )}
    </g>
  );
}

function loadGraph(
  project: string,
  includeDone: boolean,
  goalId: string | null | undefined,
  signal: AbortSignal,
) {
  return call(
    api.GET("/api/projects/{name}/task-graph", {
      params: {
        path: { name: project },
        query: {
          include_done: includeDone,
          ...(goalId ? { goal_id: goalId } : {}),
        },
      },
      signal,
    }),
  );
}

const GROUPS = ["Active", "Failed", "Completed", "Cancelled"] as const;
type Group = (typeof GROUPS)[number];

function group(state: TaskState): Group {
  if (state === "succeeded") return "Completed";
  if (state === "failed") return "Failed";
  if (state === "cancelled") return "Cancelled";
  return "Active";
}

const rank: Record<TaskState, number> = {
  claimed: 0,
  ready: 1,
  in_review: 2,
  awaiting_approval: 3,
  blocked: 3,
  pending: 3,
  failed: 4,
  succeeded: 5,
  cancelled: 6,
};

function layout(data: Awaited<ReturnType<typeof loadGraph>>, shown: readonly Group[]) {
  const counts = { Active: 0, Failed: 0, Completed: 0, Cancelled: 0 };
  const nodes = data.nodes.filter((n) => {
    const key = group(n.state);
    counts[key]++;
    return shown.includes(key);
  });
  const ranks = new Map(nodes.map((n) => [n.id, rank[n.state]]));
  const edges = data.edges.filter((e) => ranks.has(e.from) && ranks.has(e.to));
  const { columns, column } = layers([...ranks.keys()], edges, (id) => ranks.get(id) ?? 0);
  const position = new Map<string, { x: number; y: number }>();
  columns.forEach((ids, c) => {
    ids.forEach((id, r) => {
      position.set(id, { x: c * (NODE_W + GAP_X), y: r * (NODE_H + GAP_Y) });
    });
  });
  const width = Math.max(1, columns.length) * (NODE_W + GAP_X) - GAP_X;
  const height = Math.max(1, ...columns.map((c) => c.length)) * (NODE_H + GAP_Y) - GAP_Y;
  return { nodes, edges, counts, position, column, width, height };
}

/** A project's task graph, read-only (task graph 3.2); the live task events refresh it. */
export function ProjectGraph({ project, goalId }: { project: string; goalId?: string | null }) {
  const [includeDone, setIncludeDone] = useState(false);
  const [hovered, setHovered] = useState<string | null>(null);
  const { data, error, reload } = useLiveData(
    (signal) => loadGraph(project, includeDone, goalId, signal),
    [project, includeDone, goalId],
  );

  const [shown, setShown] = useState<readonly Group[]>(GROUPS);
  const [zoom, setZoom] = useState(100);
  const viewport = useRef<HTMLDivElement>(null);
  const drag = useRef<{ x: number; y: number } | null>(null);
  const graph = useMemo(() => data && layout(data, shown), [data, shown]);
  const anchor = useRef<{ left: number; top: number } | null>(null);

  function changeZoom(next: number) {
    const el = viewport.current;
    if (el) {
      const scale = next / zoom;
      // Keep the origin visible until the user pans, then zoom around the viewport center.
      const offset = (start: number, size: number) =>
        start === 0 ? 0 : (start + size / 2) * scale - size / 2;
      anchor.current = {
        left: offset(el.scrollLeft, el.clientWidth),
        top: offset(el.scrollTop, el.clientHeight),
      };
    }
    setZoom(next);
  }

  useLayoutEffect(() => {
    if (anchor.current) viewport.current?.scrollTo?.(anchor.current);
    anchor.current = null;
  }, [zoom]);

  function filter(groups: readonly Group[]) {
    setShown(groups);
    setHovered(null);
    viewport.current?.scrollTo?.(0, 0);
  }

  if (error && !data) {
    return (
      <p className="error" role="alert">
        Could not load the task graph: {error.message}{" "}
        <button type="button" className="link" onClick={reload}>
          Retry
        </button>
      </p>
    );
  }
  if (!data || !graph) return <p className="muted">Loading task graph…</p>;

  const { nodes, edges, counts, position, column, width, height } = graph;
  const related = hovered && position.has(hovered) ? lineage(hovered, edges) : null;
  const activeOnly = shown.length === 1 && shown.includes("Active");
  const edgeOn = (e: GraphEdge) => related?.has(e.from) && related.has(e.to);

  return (
    <div className="task-graph">
      <div className="task-graph-bar">
        <div className="tg-filters" role="group" aria-label="Visible task states">
          {GROUPS.map((key) => (
            <button
              type="button"
              key={key}
              className="compact"
              aria-pressed={shown.includes(key)}
              onClick={() =>
                filter(shown.includes(key) ? shown.filter((g) => g !== key) : [...shown, key])
              }
            >
              {key} <span>{counts[key]}</span>
            </button>
          ))}
          <button
            type="button"
            className="link"
            onClick={() => filter(activeOnly || shown.length === 0 ? GROUPS : ["Active"])}
          >
            {activeOnly || shown.length === 0 ? "Show all" : "Active only"}
          </button>
        </div>
        <label className="check small">
          <input
            type="checkbox"
            checked={includeDone}
            onChange={(e) => {
              setIncludeDone(e.target.checked);
              filter(
                e.target.checked && !shown.includes("Completed") ? [...shown, "Completed"] : shown,
              );
            }}
          />
          Include completions older than 7 days
        </label>
        <div className="tg-zoom" role="group" aria-label="Graph view">
          <button
            type="button"
            className="compact"
            aria-label="Zoom out"
            disabled={zoom <= 25}
            onClick={() => changeZoom(zoom - 25)}
          >
            −
          </button>
          <span>{zoom}%</span>
          <button
            type="button"
            className="compact"
            aria-label="Zoom in"
            disabled={zoom >= 200}
            onClick={() => changeZoom(zoom + 25)}
          >
            +
          </button>
          <button
            type="button"
            className="compact"
            onClick={() => {
              setZoom(100);
              viewport.current?.scrollTo?.(0, 0);
            }}
          >
            Reset view
          </button>
        </div>
      </div>
      {goalId && (
        <p className="notice small" role="status">
          Showing tasks linked to goal <code>{goalId.slice(0, 8)}</code> and their dependencies.{" "}
          <a href={`#projects/${encodeURIComponent(project)}/goals/${encodeURIComponent(goalId)}`}>
            Back to goal
          </a>{" "}
          · <a href={`#projects/${encodeURIComponent(project)}/graph`}>Show full project graph</a>
        </p>
      )}
      <div className="tg-legend small muted">
        <strong>
          {nodes.length} of {data.nodes.length} tasks
        </strong>
        <span>Drag the background to pan</span>
        <span>Green outline · ready</span>
        <span>Red outline · stuck</span>
        <span>Dashed · other project</span>
        {goalId && <span>Muted · dependency outside goal</span>}
      </div>
      {data.truncated && (
        <p className="notice" role="status">
          Only the newest tasks (and what they depend on) are shown; older ones are left out.
        </p>
      )}
      {data.nodes.length === 0 ? (
        <p className="muted">This project has no tasks to draw.</p>
      ) : nodes.length === 0 ? (
        <p className="muted">
          No tasks match these filters.{" "}
          <button type="button" className="link" onClick={() => filter(GROUPS)}>
            Show all tasks
          </button>
        </p>
      ) : (
        <div
          className="task-graph-scroll"
          ref={viewport}
          onPointerDown={(e) => {
            if (e.pointerType !== "mouse" || e.button !== 0 || (e.target as Element).closest("a"))
              return;
            const el = e.currentTarget;
            drag.current = { x: e.clientX + el.scrollLeft, y: e.clientY + el.scrollTop };
            el.setPointerCapture(e.pointerId);
          }}
          onPointerMove={(e) => {
            if (!drag.current || !e.currentTarget.hasPointerCapture(e.pointerId)) return;
            e.currentTarget.scrollTo(drag.current.x - e.clientX, drag.current.y - e.clientY);
          }}
          onLostPointerCapture={() => {
            drag.current = null;
          }}
        >
          <svg
            role="group"
            aria-label={`Task graph of ${project}`}
            width={(width * zoom) / 100}
            height={(height * zoom) / 100}
            viewBox={`0 0 ${width} ${height}`}
          >
            {edges.map((e) => {
              const a = position.get(e.from);
              const b = position.get(e.to);
              if (!a || !b) return null;
              const x1 = a.x + NODE_W;
              const y1 = a.y + NODE_H / 2;
              const x2 = b.x;
              const y2 = b.y + NODE_H / 2;
              const mid = (x1 + x2) / 2;
              return (
                <path
                  key={`${e.from}>${e.to}`}
                  className={`tg-edge${related ? (edgeOn(e) ? " is-on" : " is-dim") : ""}`}
                  d={`M${x1},${y1} C${mid},${y1} ${mid},${y2} ${x2},${y2}`}
                />
              );
            })}
            {nodes.map((n) => {
              const at = position.get(n.id);
              if (!at) return null;
              const stuck = n.state === "pending" && n.failed_dependencies.length > 0;
              const marked = MARK_STATES.has(n.state);
              const label = stateLabel(n.state);
              const cls = [
                "tg-node",
                `tg-${n.state}`,
                stuck && "is-stuck",
                marked && "has-mark",
                n.project !== project && "is-foreign",
                n.in_goal === false && "is-goal-dep",
                related && (related.has(n.id) ? "is-on" : "is-dim"),
              ]
                .filter(Boolean)
                .join(" ");
              const titleMax = marked ? 24 : 26;
              return (
                <a
                  key={n.id}
                  href={`#tasks/${n.id}`}
                  className={cls}
                  data-column={column.get(n.id)}
                  onMouseEnter={() => {
                    if (!drag.current) setHovered(n.id);
                  }}
                  onMouseLeave={() => setHovered(null)}
                  onFocus={() => setHovered(n.id)}
                  onBlur={() => setHovered(null)}
                >
                  <title>
                    {n.title} — {label}
                    {stuck ? " (a dependency failed or was cancelled)" : ""}
                    {n.project !== project ? ` (project ${n.project})` : ""}
                  </title>
                  <rect x={at.x} y={at.y} width={NODE_W} height={NODE_H} rx={8} />
                  <text x={at.x + 10} y={at.y + (marked ? 27 : 19)}>
                    {n.title.length > titleMax ? `${n.title.slice(0, titleMax - 1)}…` : n.title}
                  </text>
                  {marked ? (
                    <GraphStateMark state={n.state} x={at.x + NODE_W - 22} y={at.y + 16} />
                  ) : (
                    <text className="tg-sub" x={at.x + 10} y={at.y + 36}>
                      {stuck ? "stuck · " : ""}
                      {label}
                    </text>
                  )}
                </a>
              );
            })}
          </svg>
        </div>
      )}
    </div>
  );
}
