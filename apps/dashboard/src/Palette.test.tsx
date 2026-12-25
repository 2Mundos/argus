// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "./api";
import { Palette, usePaletteKeys } from "./Palette";

type Query = { q?: string; ids?: string };
const net = vi.hoisted(() => ({
  tasks: (_query: Query): Promise<unknown> => Promise.resolve({ items: [], total: 0 }),
}));

vi.mock("./api", async (original) => ({
  ...(await original<typeof import("./api")>()),
  api: { GET: (_path: string, init: { params: { query: Query } }) => init.params.query },
  call: (query: Query) => net.tasks(query),
}));
vi.mock("./live", () => ({
  useLiveData: () => ({ data: [{ slug: "shop", name: "Storefront" }] }),
}));
vi.mock("./WorkerPanel", async (original) => ({
  ...(await original<typeof import("./WorkerPanel")>()),
  useWorkerPanel: () => ({
    agents: [
      { id: "a1", name: "atlas", state: "active", claimed_tasks: 1 },
      { id: "a2", name: "atlas-old", state: "gone", claimed_tasks: 0 },
    ],
  }),
}));

const goTo = vi.fn();
const openWorker = vi.fn();

function Shell() {
  const palette = usePaletteKeys({ orchestrator: false, goTo });
  return (
    <>
      <button type="button">Before</button>
      <textarea aria-label="Note" />
      {palette.open && (
        <Palette
          orchestrator={false}
          letters={palette.letters}
          onLetters={palette.setLetters}
          goTo={goTo}
          openWorker={openWorker}
          onSignOut={() => {}}
          onClose={() => palette.setOpen(false)}
        />
      )}
    </>
  );
}

const page = (titles: string[], total = titles.length) => ({
  items: titles.map((title) => ({ id: `id-${title}`, title, state: "ready" })),
  total,
});
const selected = () => screen.getByRole("option", { selected: true }).textContent;

beforeEach(() => {
  net.tasks = async () => page([]);
  localStorage.clear();
  goTo.mockClear();
  openWorker.mockClear();
});
afterEach(cleanup);

describe("Palette", () => {
  it("opens from a field, runs the active row and gives focus back", async () => {
    const user = userEvent.setup();
    render(<Shell />);
    const note = screen.getByLabelText("Note");
    note.focus();
    await user.keyboard("{Control>}k{/Control}");
    expect(document.activeElement).toBe(screen.getByRole("combobox"));
    expect(selected()).toContain("Dashboard");
    await user.keyboard("{ArrowUp}");
    expect(selected()).toContain("Sign out");
    await user.keyboard("{ArrowDown}{Enter}");
    expect(goTo).toHaveBeenCalledExactlyOnceWith("#dashboard");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(document.activeElement).toBe(note);
  });

  it("finds live workers only, and projects by slug", async () => {
    const user = userEvent.setup();
    render(<Shell />);
    await user.keyboard("{Control>}k{/Control}atlas");
    expect(screen.queryByText("atlas-old")).toBeNull();
    await user.keyboard("{Enter}");
    expect(openWorker).toHaveBeenCalledExactlyOnceWith("a1");
    await user.keyboard("{Control>}k{/Control}shop{Enter}");
    expect(goTo).toHaveBeenCalledExactlyOnceWith("#projects/shop");
  });

  it("shows only the answer to the text in the field", async () => {
    let answerOld = (_: unknown) => {};
    net.tasks = ({ q }) =>
      q === "retry"
        ? new Promise((resolve) => {
            answerOld = resolve;
          })
        : Promise.resolve(page(["Retry loop fix"], 12));
    const asked = vi.spyOn(net, "tasks");
    render(<Shell />);
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    const field = screen.getByRole("combobox");
    fireEvent.change(field, { target: { value: "retry" } });
    await vi.waitFor(() => expect(asked).toHaveBeenCalledTimes(1));
    fireEvent.change(field, { target: { value: "retry loop" } });
    expect(screen.getByRole("status").textContent).toBe("Searching tasks…");
    await screen.findByText("Retry loop fix");
    answerOld(page(["Stale"]));
    await Promise.resolve();
    expect(screen.queryByText("Stale")).toBeNull();
    fireEvent.click(screen.getByText("See all 12 matching tasks"));
    expect(goTo).toHaveBeenCalledExactlyOnceWith("#tasks?q=retry+loop");
  });

  it("tells a failed search from an empty one", async () => {
    render(<Shell />);
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    const field = screen.getByRole("combobox");
    fireEvent.change(field, { target: { value: "nothing" } });
    await screen.findByText("No tasks match “nothing”.");
    net.tasks = async () => {
      throw new ApiError(500, "internal", "boom");
    };
    fireEvent.change(field, { target: { value: "shop" } });
    expect((await screen.findByRole("alert")).textContent).toContain("Could not load tasks");
    expect(screen.queryByText(/No tasks match/)).toBeNull();
    expect(screen.getByText("Storefront")).toBeTruthy();
  });

  it("keeps Escape from the panel behind it", async () => {
    const user = userEvent.setup();
    const behind = vi.fn();
    window.addEventListener("keydown", behind);
    render(<Shell />);
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    behind.mockClear();
    await user.keyboard("{Escape}");
    window.removeEventListener("keydown", behind);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(behind).not.toHaveBeenCalled();
  });

  it("leaves letters alone in a field, under a dialog and once turned off", async () => {
    const user = userEvent.setup();
    const { rerender } = render(<Shell />);
    await user.type(screen.getByLabelText("Note"), "n");
    rerender(
      <>
        <Shell />
        <div className="overlay" />
      </>,
    );
    fireEvent.keyDown(document.body, { key: "n" });
    fireEvent.keyDown(document.body, { key: "k", ctrlKey: true });
    expect(screen.queryByRole("dialog")).toBeNull();
    rerender(<Shell />);
    expect(goTo).not.toHaveBeenCalled();

    fireEvent.keyDown(document.body, { key: "n" });
    expect(goTo).toHaveBeenCalledExactlyOnceWith("#tasks?new=1");
    fireEvent.keyDown(document.body, { key: "k", ctrlKey: true });
    fireEvent.click(screen.getByText("Turn off letter shortcuts"));
    cleanup();
    render(<Shell />);
    fireEvent.keyDown(document.body, { key: "n" });
    expect(goTo).toHaveBeenCalledTimes(1);
  });
});
