import type { TaskState } from "./api";
import { JUMPS, SETUP_SUB, TABS, type Tab, WORKERS_SUB } from "./pages";
import { NEW_TASK_HASH } from "./taskRoute";

/** The command palette's rows and keys (docs/specs/command-palette.spec.md). */
export const GROUPS = ["Pages", "Actions", "Projects", "Workers", "Tasks"] as const;
export type Group = (typeof GROUPS)[number];

export type Row = {
  id: string;
  group: Group;
  label: string;
  /** Muted text after the label; it is searched too. */
  hint?: string;
  /** Shortcut shown at the end of the row. */
  keys?: string;
  /** The menu entry whose icon the row uses. */
  icon?: string;
  state?: TaskState;
  run: () => void;
};

const GROUP_LIMIT = 6;

const words = (text: string) => text.toLowerCase().split(/\s+/).filter(Boolean);

/** 0 starts with the query, 1 has a word starting with it, 2 contains every term, else null. */
function rank(row: Row, query: string): number | null {
  const text = `${row.label} ${row.hint ?? ""}`.toLowerCase();
  const terms = words(query);
  if (!terms.every((term) => text.includes(term))) return null;
  const whole = terms.join(" ");
  if (text.startsWith(whole)) return 0;
  return words(text).some((word) => word.startsWith(terms[0] ?? "")) ? 1 : 2;
}

/** The rows that match, by group and then by how well they match. */
export function matchRows(rows: Row[], query: string): Row[] {
  const empty = words(query).length === 0;
  return GROUPS.flatMap((group) => {
    const own = rows.filter((row) => row.group === group);
    // A page with a hint is a tab of another page: left out so the actions stay in view.
    if (empty)
      return group === "Pages" ? own.filter((r) => !r.hint) : group === "Actions" ? own : [];
    const matched = own
      .map((row) => ({ row, score: rank(row, query) }))
      .filter((m): m is { row: Row; score: number } => m.score !== null)
      .sort((a, b) => a.score - b.score)
      .map((m) => m.row);
    return group === "Projects" || group === "Workers" ? matched.slice(0, GROUP_LIMIT) : matched;
  });
}

export function pageRows(orchestrator: boolean, goTo: (hash: string) => void): Row[] {
  const keyOf = (tab: Tab) => Object.entries(JUMPS).find(([, t]) => t === tab)?.[0];
  const subs = (tab: Tab, items: Record<string, string>): Row[] =>
    Object.entries(items).map(([id, label]) => ({
      id: `page:${tab}/${id}`,
      group: "Pages",
      label,
      hint: TABS[tab],
      icon: `#${tab}`,
      run: () => goTo(`#${tab}/${id}`),
    }));
  return (Object.keys(TABS) as Tab[])
    .filter((tab) => tab !== "chat" || orchestrator)
    .flatMap((tab) => [
      {
        id: `page:${tab}`,
        group: "Pages" as const,
        label: TABS[tab],
        keys: `G ${keyOf(tab)?.toUpperCase()}`,
        icon: `#${tab}`,
        run: () => goTo(`#${tab}`),
      },
      ...(tab === "workers" ? subs(tab, WORKERS_SUB) : []),
      ...(tab === "setup" ? subs(tab, SETUP_SUB) : []),
    ]);
}

const isApple = () => /Mac|iPhone|iPad/.test(navigator.platform);

export const modKey = () => (isApple() ? "⌘" : "Ctrl");

/** Ctrl+K, or Cmd+K on Apple devices, where Ctrl+K deletes to the end of the line. */
export function isPaletteKey(event: KeyboardEvent): boolean {
  const mod = isApple() ? event.metaKey && !event.ctrlKey : event.ctrlKey && !event.metaKey;
  return mod && !event.altKey && !event.shiftKey && event.key.toLowerCase() === "k";
}

const SEQUENCE_MS = 1500;

/**
 * Follows the letter shortcuts across key presses and returns the hash one asks for.
 * The caller has already ruled out fields, dialogs and the off switch.
 */
export function letterShortcuts(): (event: KeyboardEvent, orchestrator: boolean) => string | null {
  let startedAt: number | null = null;
  return (event, orchestrator) => {
    const started = startedAt;
    startedAt = null;
    if (event.ctrlKey || event.metaKey || event.altKey || event.shiftKey || event.repeat) {
      return null;
    }
    const key = event.key.toLowerCase();
    if (started !== null && event.timeStamp - started <= SEQUENCE_MS) {
      const tab = Object.hasOwn(JUMPS, key) ? JUMPS[key] : undefined;
      return tab && (tab !== "chat" || orchestrator) ? `#${tab}` : null;
    }
    if (key === "g") startedAt = event.timeStamp;
    return key === "n" ? NEW_TASK_HASH : null;
  };
}

/** True when a key press belongs to a field the user is typing in. */
export function isTyping(target: EventTarget | null): boolean {
  return (
    target instanceof HTMLElement &&
    (target.isContentEditable || target.closest("input, textarea, select") !== null)
  );
}
