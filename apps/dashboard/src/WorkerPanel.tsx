import { createContext, type ReactNode, useContext } from "react";
import { type Agent, api, call } from "./api";
import { shortId } from "./format";
import { useLiveData } from "./live";
import { workerEvent } from "./liveEvents";

export type WorkerKind =
  | "busy"
  | "idle"
  | "draining"
  | "quiet"
  | "paused"
  | "ended"
  | "unknown";

export function workerKind(agent: Agent | undefined): WorkerKind {
  if (!agent) return "unknown";
  if (agent.state === "lost" || agent.state === "gone") return "ended";
  if (agent.state === "draining") return "draining";
  // Ask/quota hold on a claimed task (session continuity 3.2); ahead of quiet.
  if (agent.paused_since) return "paused";
  if (agent.quiet_since) return "quiet";
  return agent.claimed_tasks > 0 ? "busy" : "idle";
}

export function agentIdFromActor(actor: string): string | null {
  const [kind, id] = actor.split(":", 2);
  return kind === "agent" && id ? id : null;
}

type WorkerPanelContextValue = {
  openWorker: (agentId: string) => void;
  selectedId: string | null;
  agents: Agent[] | undefined;
  agentsError: Error | undefined;
};

const WorkerPanelContext = createContext<WorkerPanelContextValue | null>(null);

export function WorkerPanelProvider({
  selectedId,
  openWorker,
  children,
}: {
  selectedId: string | null;
  openWorker: (agentId: string) => void;
  children: ReactNode;
}) {
  const { data: agents, error: agentsError } = useLiveData(
    (signal) => call(api.GET("/api/agents", { signal })),
    [],
    { accepts: workerEvent },
  );
  return (
    <WorkerPanelContext.Provider value={{ openWorker, selectedId, agents, agentsError }}>
      {children}
    </WorkerPanelContext.Provider>
  );
}

export function useWorkerPanel(): WorkerPanelContextValue {
  const ctx = useContext(WorkerPanelContext);
  if (!ctx) throw new Error("useWorkerPanel must be used within WorkerPanelProvider");
  return ctx;
}

/** Chip label: agent name (e.g. `atlas`), else a short id. */
export function workerLabel(agent: Agent | undefined, agentId: string): string {
  return agent?.name || shortId(agentId);
}
