// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError, type ImportReport } from "../api";
import { InstanceExport } from "./InstanceExport";

const m = vi.hoisted(() => ({ downloadInstanceExport: vi.fn(), uploadInstanceImport: vi.fn() }));
vi.mock("../api", async (orig) => ({ ...(await orig<object>()), ...m }));

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const report = (dry_run: boolean): ImportReport => ({
  dry_run,
  source: { argus_version: "1", schema_version: 105, created_at: null },
  counts: { tasks: 3 },
  secret_entries: 1,
  warnings: ["1 claimed tasks were requeued as ready"],
  requeued_tasks: ["t1"],
  activate: [{ kind: "pool", id: "workers", detail: "desired_replicas 2" }],
  model_policy: "absent",
  restart_required: false,
});

describe("InstanceExport", () => {
  it("keeps Export off until the passphrase is long enough", () => {
    render(<InstanceExport />);
    const button = screen.getByRole("button", { name: "Export" });
    expect((button as HTMLButtonElement).disabled).toBe(true);
    fireEvent.change(screen.getByLabelText("export passphrase"), {
      target: { value: "twelve chars!" },
    });
    expect((button as HTMLButtonElement).disabled).toBe(false);
  });

  it("sends the chosen options and clears the passphrase", async () => {
    m.downloadInstanceExport.mockResolvedValue({ blob: new Blob(["z"]), filename: "a.zip" });
    URL.createObjectURL = vi.fn(() => "blob:x");
    URL.revokeObjectURL = vi.fn();
    render(<InstanceExport />);
    fireEvent.click(screen.getByLabelText(/Include artifact files/));
    fireEvent.change(screen.getByLabelText("export passphrase"), {
      target: { value: "twelve chars!" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Export" }));
    await waitFor(() => expect(m.downloadInstanceExport).toHaveBeenCalled());
    expect(m.downloadInstanceExport).toHaveBeenCalledWith({
      history: true,
      bytes: true,
      secrets: { mode: "passphrase", passphrase: "twelve chars!" },
    });
    await waitFor(() =>
      expect((screen.getByLabelText("export passphrase") as HTMLInputElement).value).toBe(""),
    );
  });

  it("runs the dry run first and imports only after confirmation", async () => {
    m.uploadInstanceImport.mockResolvedValueOnce(report(true)).mockResolvedValueOnce(report(false));
    render(<InstanceExport />);
    const file = new File(["z"], "a.zip", { type: "application/zip" });
    fireEvent.change(screen.getByLabelText("export file"), { target: { files: [file] } });
    fireEvent.change(screen.getByLabelText("import passphrase"), { target: { value: "pw" } });
    fireEvent.click(screen.getByRole("button", { name: "Check file" }));
    await screen.findByText(/Check passed/);
    expect(m.uploadInstanceImport).toHaveBeenCalledTimes(1);
    expect(m.uploadInstanceImport).toHaveBeenLastCalledWith(file, "pw", true);
    expect(screen.getByText(/desired_replicas 2/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Import into this instance" }));
    await screen.findByText(/Imported:/);
    expect(m.uploadInstanceImport).toHaveBeenLastCalledWith(file, "pw", false);
    expect(screen.queryByRole("button", { name: "Import into this instance" })).toBeNull();
  });

  it("shows the server's refusal", async () => {
    m.uploadInstanceImport.mockRejectedValue(
      new ApiError(409, "target_not_empty", "the target already has data"),
    );
    render(<InstanceExport />);
    fireEvent.change(screen.getByLabelText("export file"), {
      target: { files: [new File(["z"], "a.zip")] },
    });
    fireEvent.click(screen.getByRole("button", { name: "Check file" }));
    expect((await screen.findByRole("alert")).textContent).toMatch(/already has data/);
  });
});
