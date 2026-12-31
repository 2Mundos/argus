// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { ThemePicker } from "./ThemePicker";

afterEach(() => {
  cleanup();
  delete document.documentElement.dataset.theme;
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  localStorage.clear();
});

it("follows the device until an override is saved and resumes when cleared", () => {
  const media = Object.assign(new EventTarget(), { matches: false });
  vi.stubGlobal("matchMedia", () => media);
  const theme = () => document.documentElement.dataset.theme;
  const choose = (value: string) =>
    fireEvent.change(screen.getByRole("combobox"), { target: { value } });
  render(<ThemePicker />);
  expect(theme()).toBe("dark");
  media.matches = true;
  act(() => {
    media.dispatchEvent(new Event("change"));
  });
  expect(theme()).toBe("light");
  choose("dark");
  cleanup();
  render(<ThemePicker />);
  expect(theme()).toBe("dark");
  choose("system");
  expect(theme()).toBe("light");
});

it("can switch even when storage access is blocked", () => {
  vi.spyOn(window, "localStorage", "get").mockImplementation(() => {
    throw new Error("blocked");
  });
  render(<ThemePicker />);
  fireEvent.change(screen.getByRole("combobox"), { target: { value: "light" } });
  expect(document.documentElement.dataset.theme).toBe("light");
});
