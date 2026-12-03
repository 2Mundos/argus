// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ArgusEvent } from "../api";
import { TaskWorkspacePreservations } from "./TaskWorkspacePreservations";

const mock = vi.hoisted(() => ({
  listing: [] as unknown,
  listFailure: undefined as { status: number; message: string } | undefined,
  postFailure: undefined as { status: number; message: string } | undefined,
  posts: [] as { path: string; body: unknown }[],
  reloads: 0,
  accepts: undefined as undefined | ((event: ArgusEvent) => boolean),
}));
vi.mock("../api", async (original) => {
  const actual = await original<typeof import("../api")>();
  return {
    ...actual,
    api: {
      GET: (path: string) => ({ method: "GET", path }),
      POST: (path: string, opts?: { body?: unknown }) => ({
        method: "POST",
        path,
        body: opts?.body,
      }),
    },
    call: async (req: { method: string; path: string; body?: unknown }) => {
      const failure = req.method === "GET" ? mock.listFailure : mock.postFailure;
      if (failure) throw new actual.ApiError(failure.status, "error", failure.message);
      if (req.method === "POST") {
        mock.posts.push({ path: req.path, body: req.body });
        return {};
      }
      return mock.listing;
    },
  };
});
vi.mock("../live", async () => {
  const React = await import("react");
  return {
    useLiveData: (
      load: (signal: AbortSignal) => Promise<unknown>,
      _deps: unknown[],
      options?: { accepts?: (event: ArgusEvent) => boolean },
    ) => {
      mock.accepts = options?.accepts;
      const [data, setData] = React.useState<unknown>();
      React.useEffect(() => {
        load(new AbortController().signal).then(setData);
      }, []);
      return {
        data,
        reload: () => {
          mock.reloads += 1;
        },
      };
    },
  };
});

const row = {
  preservation_id: "pres-1",
  verified: true,
  attempt: 2,
  agent_id: "agent-7",
  source_instance_id: "inst-9",
  preserved_at: "2026-12-03T12:00:00Z",
  has_wip: true,
  branch: "argus/task-1",
};

const show = async () => {
  await act(async () => {
    render(<TaskWorkspacePreservations taskId="t1" defaultAttempt={3} />);
  });
};

beforeEach(() => {
  mock.listing = [];
  mock.listFailure = undefined;
  mock.postFailure = undefined;
  mock.posts = [];
  mock.reloads = 0;
});
afterEach(cleanup);

describe("TaskWorkspacePreservations", () => {
  it("lists the summary fields", async () => {
    mock.listing = [row];
    await show();
    for (const text of ["pres-1", "#2", "agent-7", "inst-9", "argus/task-1"])
      expect(screen.getByText(text)).toBeTruthy();
    expect(screen.getAllByText("yes")).toHaveLength(2);
  });

  it("keeps the section visible when the list is empty", async () => {
    await show();
    expect(screen.getByText("Workspace preservations")).toBeTruthy();
    expect(screen.getByText(/No workspace has been preserved/)).toBeTruthy();
  });

  it("shows a muted unconfigured state on 422 and no preserve action", async () => {
    mock.listFailure = { status: 422, message: "not configured" };
    await show();
    expect(screen.getByText(/recovery is not configured/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Preserve workspace" })).toBeNull();
  });

  it("hides the section on 403", async () => {
    mock.listFailure = { status: 403, message: "forbidden" };
    await show();
    expect(screen.queryByText("Workspace preservations")).toBeNull();
  });

  it("shows other errors in place", async () => {
    mock.listFailure = { status: 500, message: "boom" };
    await show();
    expect(screen.getByRole("alert").textContent).toBe("boom");
  });

  it("reloads on events about the task only", async () => {
    await show();
    const event = (subject_id: string) =>
      ({
        id: 1,
        kind: "task.workspace_preserved",
        subject_id,
        subject_type: "task",
        actor: "admin",
        at: "",
        data: {},
      }) as ArgusEvent;
    expect(mock.accepts?.(event("t1"))).toBe(true);
    expect(mock.accepts?.(event("t2"))).toBe(false);
  });

  it("posts the attempt and optional instance, then reloads", async () => {
    await show();
    fireEvent.change(screen.getByLabelText(/^Attempt/), { target: { value: "2" } });
    fireEvent.change(screen.getByLabelText(/Source instance/), { target: { value: " inst-9 " } });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Preserve workspace" }));
    });
    expect(mock.posts).toEqual([
      {
        path: "/api/tasks/{task_id}/workspace-preservations",
        body: { attempt: 2, source_instance_id: "inst-9" },
      },
    ]);
    expect(mock.reloads).toBe(1);
  });

  it("defaults the attempt and omits a blank instance", async () => {
    await show();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Preserve workspace" }));
    });
    expect(mock.posts[0]?.body).toEqual({ attempt: 3 });
  });

  it("hides the action after a 403 and shows other failures", async () => {
    mock.postFailure = { status: 500, message: "disk full" };
    await show();
    const click = () =>
      act(async () => {
        fireEvent.click(screen.getByRole("button", { name: "Preserve workspace" }));
      });
    await click();
    expect(screen.getByRole("alert").textContent).toBe("disk full");
    mock.postFailure = { status: 403, message: "admin only" };
    await click();
    expect(screen.queryByRole("button", { name: "Preserve workspace" })).toBeNull();
    expect(mock.reloads).toBe(0);
  });
});
