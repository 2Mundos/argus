import { useLayoutEffect, useState } from "react";
import { Icon } from "./PrimaryNav";

const KEY = "argus.theme";
const themes = {
  system: "M3 4h18v13H3zM8 21h8M12 17v4",
  light:
    "M17 12a5 5 0 1 1-10 0 5 5 0 0 1 10 0M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5",
  dark: "M21 13a9 9 0 1 1-10-10A7.5 7.5 0 0 0 21 13Z",
};
type Theme = keyof typeof themes;

function readTheme(): Theme {
  try {
    const value = localStorage.getItem(KEY);
    if (value === "light" || value === "dark") return value;
  } catch {
    // Storage can be disabled.
  }
  return "system";
}

export function ThemePicker() {
  const [theme, setTheme] = useState(readTheme);
  useLayoutEffect(() => {
    const media = window.matchMedia?.("(prefers-color-scheme: light)");
    const apply = () => {
      const root = document.documentElement;
      root.dataset.theme = theme === "system" ? (media?.matches ? "light" : "dark") : theme;
      const meta = document.querySelector<HTMLMetaElement>('meta[name="theme-color"]');
      if (meta) meta.content = getComputedStyle(root).getPropertyValue("--bg").trim();
    };
    apply();
    if (theme !== "system") return;
    media?.addEventListener("change", apply);
    return () => media?.removeEventListener("change", apply);
  }, [theme]);

  function choose(value: Theme) {
    setTheme(value);
    try {
      localStorage.setItem(KEY, value);
    } catch {
      // Keep the in-memory choice even when persistence is unavailable.
    }
  }

  return (
    <label className="theme-picker">
      <Icon d={themes[theme]} />
      <span>Theme</span>
      <select aria-label="Theme" value={theme} onChange={(e) => choose(e.target.value as Theme)}>
        <option value="system">System</option>
        <option value="light">Light</option>
        <option value="dark">Dark</option>
      </select>
    </label>
  );
}
