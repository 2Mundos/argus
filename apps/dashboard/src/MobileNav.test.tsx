// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Route } from "./App";
import { MobileNav } from "./MobileNav";

afterEach(cleanup);

function renderNav(route: Route, orchestrator = true) {
  const onSignOut = vi.fn();
  render(
    <MobileNav route={route} orchestrator={orchestrator} openDecisions={2} onSignOut={onSignOut} />,
  );
  return { onSignOut, more: screen.getByRole("button", { name: "More" }) };
}
const links = (el: HTMLElement) =>
  within(el)
    .getAllByRole("link")
    .map((a) => a.getAttribute("href"));

describe("MobileNav", () => {
  it.each([
    [true, "#chat", ["#projects", "#knowledge", "#routines", "#workers", "#setup"]],
    [false, "#workers", ["#projects", "#knowledge", "#routines", "#setup"]],
  ])("reaches every page once with the orchestrator %s", (orchestrator, fourth, rest) => {
    const { more } = renderNav({ tab: "dashboard" }, orchestrator);
    expect(links(screen.getByRole("navigation", { name: "Tabs" }))).toEqual([
      "#dashboard",
      "#tasks",
      "#inbox",
      fourth,
    ]);
    fireEvent.click(more);
    expect(links(screen.getByRole("dialog")).sort()).toEqual([...rest].sort());
  });

  it("marks More current on a page only the sheet reaches", () => {
    expect(renderNav({ tab: "knowledge" } as Route).more.getAttribute("aria-current")).toBe("page");
    cleanup();
    expect(renderNav({ tab: "inbox" }).more.getAttribute("aria-current")).toBeNull();
  });

  it("moves focus into the sheet and back, and closes on a choice", () => {
    const { more, onSignOut } = renderNav({ tab: "dashboard" });
    fireEvent.click(more);
    const sheet = screen.getByRole("dialog");
    expect(sheet.contains(document.activeElement)).toBe(true);
    fireEvent.keyDown(sheet, { key: "Escape" });
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(document.activeElement).toBe(more);

    fireEvent.click(more);
    fireEvent.click(screen.getByRole("link", { name: "Projects" }));
    expect(screen.queryByRole("dialog")).toBeNull();

    fireEvent.click(more);
    fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
    expect(onSignOut).toHaveBeenCalledOnce();
  });
});
