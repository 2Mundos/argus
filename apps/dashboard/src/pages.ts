/** Page names, shared by routing, the tabs and the command palette. */
export const TABS = {
  chat: "Chat",
  dashboard: "Dashboard",
  inbox: "Inbox",
  tasks: "Tasks",
  projects: "Projects",
  workers: "Workers",
  knowledge: "Knowledge",
  routines: "Routines",
  setup: "Setup",
} as const;
export type Tab = keyof typeof TABS;

export const WORKERS_SUB = {
  agents: "Agents",
  pools: "Pools",
  fleet: "Fleet",
} as const;
export type WorkersSub = keyof typeof WORKERS_SUB;

export const SETUP_SUB = {
  settings: "Settings",
  accounts: "Accounts",
  integrations: "Integrations",
  engines: "Engines",
  cost: "Cost",
  events: "Events",
} as const;
export type SetupSub = keyof typeof SETUP_SUB;

/** The letter pressed after G, and the page it opens. */
export const JUMPS: Record<string, Tab> = {
  c: "chat",
  d: "dashboard",
  t: "tasks",
  i: "inbox",
  p: "projects",
  k: "knowledge",
  r: "routines",
  w: "workers",
  s: "setup",
};
