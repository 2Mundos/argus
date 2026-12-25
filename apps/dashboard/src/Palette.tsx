import { Fragment, type KeyboardEvent as ReactKey, useEffect, useRef, useState } from "react";
import { api, call, searchErrorMessage, type TaskState } from "./api";
import { useLiveData } from "./live";
import { Icon, iconFor, SEARCH_ICON, SIGN_OUT_ICON } from "./PrimaryNav";
import {
  isPaletteKey,
  isTyping,
  letterShortcuts,
  matchRows,
  modKey,
  pageRows,
  type Row,
} from "./palette";
import { stateLabel, TaskStateBadge } from "./TaskStateBadge";
import { NEW_TASK_HASH, tasksHash } from "./taskRoute";
import { useWorkerPanel, workerKind } from "./WorkerPanel";

const LETTERS_KEY = "argus.letter-shortcuts";
const PLUS_ICON = "M12 5v14M5 12h14";
const KEYBOARD_ICON = "M3 6h18v12H3zM7 10h.01M12 10h.01M17 10h.01M8 14h8";
const TASK_LIMIT = 8;
const TASK_ID = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;

function storedLetters(): boolean {
  try {
    return localStorage.getItem(LETTERS_KEY) !== "off";
  } catch {
    return true;
  }
}

/** Opens the palette on its shortcut and follows the letter shortcuts, for the whole app. */
export function usePaletteKeys({
  orchestrator,
  goTo,
}: {
  orchestrator: boolean;
  goTo: (hash: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const [letters, setLetters] = useState(storedLetters);
  const follow = useRef(letterShortcuts());
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.isComposing) return;
      const covered = document.querySelector(".overlay, .onboarding-overlay") !== null;
      if (isPaletteKey(event)) {
        event.preventDefault();
        if (!event.repeat) setOpen((value) => !value && !covered);
        return;
      }
      if (!letters || covered || isTyping(event.target)) return;
      const hash = follow.current(event, orchestrator);
      if (hash === null) return;
      event.preventDefault();
      goTo(hash);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [letters, orchestrator, goTo]);
  return {
    open,
    setOpen,
    letters,
    setLetters: (on: boolean) => {
      setLetters(on);
      try {
        localStorage.setItem(LETTERS_KEY, on ? "on" : "off");
      } catch {
        // Private mode or a full store: the choice still holds until reload.
      }
    },
  };
}

type TaskHit = { id: string; title: string; state: TaskState };
type TaskHits = { q: string; items: TaskHit[]; total: number; error?: string };

/** The server's matches for `q`; undefined while they are on their way. */
function useTaskHits(q: string, enabled: boolean): TaskHits | undefined {
  const [hits, setHits] = useState<TaskHits>();
  useEffect(() => {
    if (!enabled) return;
    const controller = new AbortController();
    const { signal } = controller;
    const timer = setTimeout(() => {
      const query = TASK_ID.test(q)
        ? { ids: q }
        : { q, limit: TASK_LIMIT, view: "compact" as const };
      call(api.GET("/api/tasks", { params: { query }, signal })).then(
        (page) => {
          if (!signal.aborted) setHits({ q, items: page.items, total: page.total });
        },
        (err: unknown) => {
          if (signal.aborted) return;
          const error = searchErrorMessage(err instanceof Error ? err : new Error(String(err)));
          setHits({ q, items: [], total: 0, error: error.text });
        },
      );
    }, 150);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [q, enabled]);
  return hits?.q === q ? hits : undefined;
}

const optionId = (row: Row) => `palette-${row.id}`;

export function Palette({
  orchestrator,
  letters,
  onLetters,
  goTo,
  openWorker,
  onSignOut,
  onClose,
}: {
  orchestrator: boolean;
  letters: boolean;
  onLetters: (on: boolean) => void;
  goTo: (hash: string) => void;
  openWorker: (id: string) => void;
  onSignOut: () => void;
  onClose: () => void;
}) {
  const [text, setText] = useState("");
  const [activeId, setActiveId] = useState<string>();
  const input = useRef<HTMLInputElement>(null);
  const { agents } = useWorkerPanel();
  const { data: projects } = useLiveData(
    (signal) => call(api.GET("/api/projects", { signal })),
    [],
    { accepts: (event) => event.subject_type === "project" },
  );
  const q = text.trim();
  const searching = q.length >= 2;
  const hits = useTaskHits(q, searching);

  useEffect(() => {
    const before = document.activeElement;
    input.current?.focus();
    return () => {
      if (before instanceof HTMLElement) before.focus();
    };
  }, []);

  const rows: Row[] = [
    ...matchRows(
      [
        ...pageRows(orchestrator, goTo),
        {
          id: "action:new-task",
          group: "Actions",
          label: "New task",
          keys: "N",
          run: () => goTo(NEW_TASK_HASH),
        },
        {
          id: "action:letters",
          group: "Actions",
          label: `Turn ${letters ? "off" : "on"} letter shortcuts`,
          run: () => onLetters(!letters),
        },
        { id: "action:sign-out", group: "Actions", label: "Sign out", run: onSignOut },
        ...(projects ?? []).map(
          (project): Row => ({
            id: `project:${project.slug}`,
            group: "Projects",
            label: project.name,
            hint: project.slug === project.name.toLowerCase() ? undefined : project.slug,
            icon: "#projects",
            run: () => goTo(`#projects/${encodeURIComponent(project.slug)}`),
          }),
        ),
        ...(agents ?? [])
          .filter((agent) => workerKind(agent) !== "ended")
          .map(
            (agent): Row => ({
              id: `worker:${agent.id}`,
              group: "Workers",
              label: agent.name,
              hint: workerKind(agent),
              icon: "#workers",
              run: () => openWorker(agent.id),
            }),
          ),
      ],
      q,
    ),
    ...(searching ? (hits?.items ?? []) : []).map(
      (task): Row => ({
        id: `task:${task.id}`,
        group: "Tasks",
        label: task.title,
        icon: "#tasks",
        state: task.state,
        run: () => goTo(`#tasks/${task.id}`),
      }),
    ),
  ];
  if (searching && hits && hits.total > hits.items.length) {
    rows.push({
      id: "tasks:all",
      group: "Tasks",
      label: `See all ${hits.total} matching tasks`,
      run: () => goTo(tasksHash({ q })),
    });
  }
  const status = !searching
    ? undefined
    : hits === undefined
      ? "Searching tasks…"
      : hits.error
        ? undefined
        : hits.items.length === 0
          ? `No tasks match “${q}”.`
          : undefined;

  const active = rows.find((row) => row.id === activeId) ?? rows[0];
  const activeOption = active && optionId(active);
  useEffect(() => {
    if (activeOption) document.getElementById(activeOption)?.scrollIntoView?.({ block: "nearest" });
  }, [activeOption]);

  function choose(row: Row) {
    onClose();
    row.run();
  }

  function onKeyDown(event: ReactKey) {
    if (event.nativeEvent.isComposing) return;
    if (event.key === "Escape") {
      // The worker panel and the status bar also close on Escape.
      event.stopPropagation();
      onClose();
    } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (!active) return;
      const step = event.key === "ArrowDown" ? 1 : -1;
      const next = (rows.indexOf(active) + step + rows.length) % rows.length;
      setActiveId(rows[next]?.id);
    } else if (event.key === "Enter") {
      event.preventDefault();
      if (active) choose(active);
    } else if (event.key === "Tab") {
      // The field is the only stop: rows are reached with the arrows.
      event.preventDefault();
    }
  }

  const icon = (row: Row) =>
    row.icon
      ? iconFor(row.icon)
      : row.id === "action:sign-out"
        ? SIGN_OUT_ICON
        : row.id === "action:letters"
          ? KEYBOARD_ICON
          : row.id === "action:new-task"
            ? PLUS_ICON
            : SEARCH_ICON;

  return (
    <div
      className="overlay palette-overlay"
      onKeyDown={onKeyDown}
      onClick={(event) => event.target === event.currentTarget && onClose()}
    >
      <div className="palette" role="dialog" aria-modal="true" aria-label="Search and commands">
        <div className="palette-field">
          <Icon d={SEARCH_ICON} />
          <input
            ref={input}
            type="text"
            role="combobox"
            aria-label="Search pages, projects, workers and tasks"
            aria-expanded="true"
            aria-controls="palette-list"
            aria-autocomplete="list"
            aria-activedescendant={activeOption}
            autoComplete="off"
            spellCheck={false}
            placeholder="Search or jump to…"
            value={text}
            onChange={(event) => {
              setText(event.target.value);
              setActiveId(undefined);
            }}
          />
        </div>
        <div id="palette-list" className="palette-list" role="listbox" aria-label="Results">
          {rows.map((row, i) => (
            <Fragment key={row.id}>
              {row.group !== rows[i - 1]?.group && (
                <p className="palette-group" role="presentation">
                  {row.group}
                </p>
              )}
              <div
                id={optionId(row)}
                className="palette-row"
                role="option"
                tabIndex={-1}
                aria-selected={row === active}
                aria-label={[row.label, row.hint, row.state && stateLabel(row.state)]
                  .filter(Boolean)
                  .join(", ")}
                onMouseMove={() => setActiveId(row.id)}
                onMouseDown={(event) => event.preventDefault()}
                onClick={() => choose(row)}
                onKeyDown={() => {}}
              >
                <Icon d={icon(row)} />
                <span className="palette-label">{row.label}</span>
                {row.hint && <span className="muted small">{row.hint}</span>}
                {row.state && <TaskStateBadge state={row.state} />}
                {row.keys && letters && <kbd>{row.keys}</kbd>}
              </div>
            </Fragment>
          ))}
        </div>
        {hits?.error && searching && (
          <p className="error palette-status" role="alert">
            {hits.error}
          </p>
        )}
        <p className="muted small palette-status" role="status">
          {status}
        </p>
        <p className="palette-help muted small" aria-hidden="true">
          <kbd>↑</kbd> <kbd>↓</kbd> move <kbd>Enter</kbd> open <kbd>Esc</kbd> close{" "}
          <kbd>{modKey()} K</kbd> toggle
        </p>
      </div>
    </div>
  );
}
