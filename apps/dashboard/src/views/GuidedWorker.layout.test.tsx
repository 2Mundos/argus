// @vitest-environment jsdom
// DOM structure and behaviour only. Real layout (widths, gaps, overflow) is CSS and
// is checked in a browser, see the layout report's fixture and screenshots.
import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { TemplateCatalog, WorkerTemplate } from "../api";
import { catalog } from "../catalogFixture";
import { initialState } from "../guided";
import { GuidedWorkerForm } from "./GuidedWorker";

afterEach(cleanup);

function warnedTemplate(ready: boolean): WorkerTemplate {
  return {
    id: "privileged-worker",
    name: "Privileged API worker",
    description: "Plain worker with host Docker socket access",
    runtime: "plain",
    notes: ["Runs directly on the host daemon."],
    warning: "Not sandboxed: root-equivalent on this Docker host.",
    setup: ["Opt in"],
    defaults: {
      name: "privileged-worker",
      quantity: 1,
      max_replicas: 3,
      capabilities: ["repository:write", "task-inputs"],
      extra_hosts: ["host.docker.internal:host-gateway"],
    },
    ready,
    readiness: [
      {
        node: "local",
        ready,
        checks: [{ name: "operator_opt_in", ok: ready, detail: "operator opt-in required" }],
        missing: ready ? [] : ["Enable ARGUS_PRIVILEGED_WORKER=true"],
        images: ready ? [{ image: "priv:1", capabilities: ["python"], source: "label" }] : [],
      },
    ],
  } as WorkerTemplate;
}

function catalogWithWarning(over: { worker?: boolean; warned?: boolean } = {}): TemplateCatalog {
  const base = catalog({ worker: over.worker ?? false });
  return {
    ...base,
    templates: [...base.templates, warnedTemplate(over.warned ?? true)],
  };
}

const form = (cat: TemplateCatalog = catalog()) =>
  render(<GuidedWorkerForm catalog={cat} onCreate={vi.fn(async () => {})} />);
const checked = () => screen.getAllByRole("radio").filter((r) => (r as HTMLInputElement).checked);
const create = () => screen.getByRole("button", { name: /Create/ }) as HTMLButtonElement;

describe("initial choice policy", () => {
  it("chooses nothing when no safe option is ready, and Create is disabled", () => {
    form(catalog({ worker: false }));
    expect(checked()).toHaveLength(0);
    expect(screen.getByText("Choose a worker type to continue.")).toBeTruthy();
    expect(create().disabled).toBe(true);
    expect(screen.queryByText(/Setup details/)).toBeNull(); // nothing chosen, nothing to explain
  });

  it("never preselects a warned template, even when it is the only ready one", () => {
    form(catalogWithWarning({ worker: false, warned: true }));
    expect((screen.getByLabelText(/Privileged API worker/) as HTMLInputElement).checked).toBe(
      false,
    );
    expect(screen.queryByRole("alert")).toBeNull();
    expect(create().disabled).toBe(true);
  });

  it("preselects the first safe ready template", () => {
    form(catalogWithWarning({ worker: true, warned: true }));
    expect(checked().map((r) => r.getAttribute("aria-labelledby"))).toHaveLength(1);
    expect((screen.getByLabelText(/Argus API worker/) as HTMLInputElement).checked).toBe(true);
  });

  it("the policy is a pure function of the catalog", () => {
    expect(initialState(catalogWithWarning({ worker: false, warned: true })).template).toBe("");
    expect(initialState(catalogWithWarning({ worker: true, warned: true })).template).toBe(
      "argus-worker",
    );
  });
});

describe("radio semantics, labels and keyboard", () => {
  it("is one named radio group inside a labelled fieldset, one radio per template", () => {
    form(catalog());
    const group = screen.getByRole("group", { name: /What kind of worker/ });
    const radios = within(group).getAllByRole("radio") as HTMLInputElement[];
    expect(radios).toHaveLength(2);
    expect(new Set(radios.map((r) => r.name))).toEqual(new Set(["template"]));
  });

  it("each radio is named by the template name and described by its description", () => {
    form(catalogWithWarning({ worker: true, warned: true }));
    const privileged = screen.getByRole("radio", { name: "Privileged API worker" });
    const described = privileged.getAttribute("aria-describedby") as string;
    expect(document.getElementById(described)?.textContent).toMatch(/Docker socket/);
    // The status badge is next to the name, inside the same row, not detached.
    const row = privileged.closest("label") as HTMLElement;
    expect(within(row).getByText("ready")).toBeTruthy();
    expect(within(row).getByText("not sandboxed")).toBeTruthy();
  });

  it("clicking the name or description selects the choice", async () => {
    form(catalog({ worker: false }));
    await userEvent.click(screen.getByText("An image that speaks the Argus API"));
    expect((screen.getByLabelText(/Argus API worker/) as HTMLInputElement).checked).toBe(true);
  });

  it("arrow keys move through the group and select (native radio behaviour)", async () => {
    form(catalog());
    const [first, second] = screen.getAllByRole("radio") as HTMLInputElement[];
    first?.focus();
    await userEvent.keyboard("{ArrowDown}");
    expect(second?.checked).toBe(true);
    expect(document.activeElement).toBe(second);
  });

  it("is operable by Tab to the group, Space to choose, then Create is still guarded", async () => {
    form(catalog({ worker: false }));
    await userEvent.tab(); // into the radio group (nothing checked: the first radio)
    await userEvent.keyboard(" ");
    expect(checked()).toHaveLength(1);
    expect(create().disabled).toBe(true);
  });
});

describe("disclosure and risk text", () => {
  it("keeps Advanced and Setup details collapsed initially", () => {
    form();
    const closed = Array.from(document.querySelectorAll("details")).map((d) => d.open);
    expect(closed.length).toBeGreaterThanOrEqual(2);
    expect(closed.every((open) => !open)).toBe(true);
  });

  it("puts the raw ARGUS_ names and the missing list only inside Setup details", async () => {
    form(catalogWithWarning({ worker: false, warned: false }));
    await userEvent.click(screen.getByLabelText(/Privileged API worker/));
    const setup = screen.getByText("Setup details").closest("details") as HTMLElement;
    expect(within(setup).getByText(/Enable ARGUS_PRIVILEGED_WORKER=true/)).toBeTruthy();
    const reason = screen.getByRole("status");
    expect(reason.textContent).toMatch(/Not ready: .*operator opt-in/);
    expect(reason.textContent).not.toMatch(/ARGUS_/); // concise, no env names
    expect(setup.contains(reason)).toBe(false);
  });

  it("shows the warning and acceptance before Create, outside any disclosure", async () => {
    form(catalogWithWarning({ worker: false, warned: true }));
    await userEvent.click(screen.getByLabelText(/Privileged API worker/));
    const alert = screen.getByRole("alert");
    expect(alert.textContent).toMatch(/root-equivalent/);
    expect(alert.closest("details")).toBeNull();
    const box = within(alert).getByLabelText(/I understand and accept/) as HTMLInputElement;
    expect(box.checked).toBe(false);
    // The warning precedes the Create button in document order.
    expect(alert.compareDocumentPosition(create()) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(create().disabled).toBe(true);
    await userEvent.click(box);
    expect(create().disabled).toBe(false);
  });

  it("keeps template notes visible, not folded away", async () => {
    form(catalogWithWarning({ worker: false, warned: true }));
    await userEvent.click(screen.getByLabelText(/Privileged API worker/));
    const note = screen.getByText("Runs directly on the host daemon.");
    expect(note.closest("details")).toBeNull();
  });

  it("keeps independent statuses across templates", () => {
    form(catalog({ worker: true }));
    const plain = screen.getByRole("radio", { name: "Argus API worker" });
    const native = screen.getByRole("radio", { name: "Native worker" });
    expect(within(plain.closest("label") as HTMLElement).getByText("ready")).toBeTruthy();
    expect(within(native.closest("label") as HTMLElement).getByText("not ready")).toBeTruthy();
  });

  it("keeps a name the user typed when switching between choices", async () => {
    form(catalogWithWarning({ worker: true, warned: true }));
    const name = screen.getByLabelText("Name") as HTMLInputElement;
    await userEvent.clear(name);
    await userEvent.type(name, "mine");
    await userEvent.click(screen.getByLabelText(/Privileged API worker/));
    expect((screen.getByLabelText("Name") as HTMLInputElement).value).toBe("mine");
  });
});
