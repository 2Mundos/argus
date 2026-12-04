// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Settings } from "./Settings";

const m = vi.hoisted(() => ({
  fetchSettings: vi.fn(),
  putSetting: vi.fn(),
  resetSetting: vi.fn(),
}));
vi.mock("../settings", async (orig) => ({ ...(await orig<object>()), ...m }));
vi.mock("./TaskDefaultsEditor", () => ({ TaskDefaultsEditor: () => null }));
vi.mock("./ExecutionChains", () => ({ ExecutionChains: () => null }));
vi.mock("./GitIdentityEditor", () => ({ GitIdentityEditor: () => null }));
vi.mock("./ModelPreferences", () => ({
  ModelPreferences: () => null,
  ModelPreferencesEditor: () => null,
}));
vi.mock("./OrchestratorModel", () => ({ OrchestratorModelPicker: () => null }));
vi.mock("./ReviewPolicy", () => ({ ReviewPolicySection: () => null }));
vi.mock("../live", async () => {
  const { useEffect, useState } = await import("react");
  return {
    useLiveData: <T,>(load: (s: AbortSignal) => Promise<T>, deps: unknown[]) => {
      const [data, setData] = useState<T>();
      useEffect(() => {
        load(new AbortController().signal).then(setData);
      }, deps);
      return { data, error: undefined, reload: () => {} };
    },
  };
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const settings = [
  { key: "workspace_recovery.max_preservations", value: 3, source: "default" },
  { key: "workspace_recovery.retain_days", value: 9, source: "global" },
  { key: "task_workspace.retain_days", value: 7, source: "default" },
];

describe("Settings workspace preservations", () => {
  it("edits and resets the global-only integer fields", async () => {
    m.fetchSettings.mockResolvedValue({ scope: "global", settings });
    m.putSetting.mockResolvedValue({});
    m.resetSetting.mockResolvedValue({});
    render(<Settings scope="global" showHeader={false} />);

    fireEvent.click(await screen.findByRole("tab", { name: "Tasks" }));
    const kept = (await screen.findByLabelText("Preservations kept per task")) as HTMLInputElement;
    const days = screen.getByLabelText("Days kept after a task is terminal") as HTMLInputElement;
    expect(kept.value).toBe("3");
    expect(days.value).toBe("9");

    fireEvent.change(kept, { target: { value: "51" } });
    const save = screen.getAllByRole("button", { name: "Save" })[0] as HTMLButtonElement;
    expect(save.disabled).toBe(true);
    fireEvent.change(kept, { target: { value: "5" } });
    fireEvent.click(save);
    await waitFor(() =>
      expect(m.putSetting).toHaveBeenCalledWith("workspace_recovery.max_preservations", 5, null),
    );

    const resets = screen.getAllByRole("button", { name: "Reset to default" });
    expect((resets[0] as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(resets[1] as HTMLButtonElement);
    await waitFor(() =>
      expect(m.resetSetting).toHaveBeenCalledWith("workspace_recovery.retain_days", null),
    );
  });

  it("edits the live-workspace TTL in its own card", async () => {
    m.fetchSettings.mockResolvedValue({ scope: "global", settings });
    m.putSetting.mockResolvedValue({});
    render(<Settings scope="global" showHeader={false} />);

    fireEvent.click(await screen.findByRole("tab", { name: "Tasks" }));
    screen.getByRole("heading", { name: "Task workspaces" });
    const ttl = (await screen.findByLabelText(
      "Days a finished task's workspace is kept",
    )) as HTMLInputElement;
    expect(ttl.value).toBe("7");
    fireEvent.change(ttl, { target: { value: "366" } });
    const saves = screen.getAllByRole("button", { name: "Save" }) as HTMLButtonElement[];
    expect(saves[2]?.disabled).toBe(true);
    fireEvent.change(ttl, { target: { value: "14" } });
    fireEvent.click(saves[2] as HTMLButtonElement);
    await waitFor(() =>
      expect(m.putSetting).toHaveBeenCalledWith("task_workspace.retain_days", 14, null),
    );
  });

  it("is absent at project scope", async () => {
    m.fetchSettings.mockResolvedValue({ scope: "demo", settings: [] });
    render(<Settings scope="demo" showHeader={false} />);
    await screen.findByText("Task defaults");
    expect(screen.queryByLabelText("Preservations kept per task")).toBeNull();
    expect(screen.queryByLabelText("Days a finished task's workspace is kept")).toBeNull();
  });
});
