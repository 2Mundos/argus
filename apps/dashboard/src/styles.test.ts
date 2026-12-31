import { describe, expect, it } from "vitest";
import indexHtml from "../index.html?raw";
import manifestRaw from "../public/site.webmanifest?raw";
import styles from "./styles.css?raw";

// Rules from docs/specs/dashboard-visual.spec.md.
const end = styles.indexOf("\n}\n");
const root = styles.slice(0, end);
const lightEnd = styles.indexOf("\n}\n", end + 1);
const light = styles.slice(end, lightEnd);
const rules = styles.slice(lightEnd);

function token(name: string, overrides = ""): string {
  const value = (overrides + root).match(new RegExp(`--${name}: (#[0-9a-f]{6});`))?.[1];
  if (!value) throw new Error(`--${name} is not a hex colour in :root`);
  return value;
}

function luminance(hex: string): number {
  const [r = 0, g = 0, b = 0] = [1, 3, 5].map((i) => {
    const c = Number.parseInt(hex.slice(i, i + 2), 16) / 255;
    return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

function contrast(a: string, b: string, overrides: string): number {
  const [hi = 0, lo = 0] = [luminance(token(a, overrides)), luminance(token(b, overrides))].sort(
    (x, y) => y - x,
  );
  return (hi + 0.05) / (lo + 0.05);
}

describe("visual tokens", () => {
  it("keeps literal colours and font sizes in :root", () => {
    expect(rules.match(/#[0-9a-f]{3,8}\b(?=[^{}]*;)/gi)).toBeNull();
    expect(rules.match(/font-size: [^;]*\d(px|rem)/g)).toBeNull();
  });

  it.each([
    ["primary-text", "primary-bg"],
    ["primary-text", "primary-bg-hover"],
    ["text", "btn-hover-bg"],
    ["muted", "surface-2"],
    ["accent", "surface-2"],
    ["review", "surface-2"],
    ["ok", "surface-2"],
    ["warn", "surface-2"],
    ["danger", "surface-2"],
    ["term-muted", "term-bg"],
    ["ansi-blue", "term-bg"],
  ])("%s on %s is readable", (text, surface) => {
    expect(contrast(text, surface, "")).toBeGreaterThanOrEqual(4.5);
    expect(contrast(text, surface, light)).toBeGreaterThanOrEqual(4.5);
  });

  it("gives the browser bar and the installed app the page colour", () => {
    const manifest = JSON.parse(manifestRaw);
    expect(indexHtml).toContain(`<meta name="theme-color" content="${token("bg")}" />`);
    expect(manifest.theme_color).toBe(token("bg"));
    expect(manifest.background_color).toBe(token("bg"));
  });
});
