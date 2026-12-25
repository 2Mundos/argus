// @vitest-environment jsdom
import { describe, expect, it } from "vitest";
import { letterShortcuts, matchRows, pageRows, type Row } from "./palette";

const row = (group: Row["group"], label: string, hint?: string): Row => ({
  id: `${group}:${label}`,
  group,
  label,
  hint,
  run: () => {},
});
const labels = (rows: Row[]) => rows.map((r) => r.label);

describe("matchRows", () => {
  it("needs every word, ranks by where the text starts and keeps the group order", () => {
    const rows = [
      row("Workers", "pool-runner"),
      row("Projects", "Carpool"),
      row("Projects", "Big pool"),
      row("Projects", "Pool party"),
      row("Pages", "Pools", "Workers"),
    ];
    expect(labels(matchRows(rows, "POOL"))).toEqual([
      "Pools",
      "Pool party",
      "Big pool",
      "Carpool",
      "pool-runner",
    ]);
    expect(labels(matchRows(rows, "workers pool"))).toEqual(["Pools"]);
  });

  it("lists only menu pages and actions before anything is typed, and caps long groups", () => {
    const projects = Array.from({ length: 9 }, (_, i) => row("Projects", `Shop ${i}`));
    const rows = [
      ...projects,
      row("Actions", "New task"),
      row("Pages", "Tasks"),
      row("Pages", "Pools", "Workers"),
    ];
    expect(labels(matchRows(rows, " "))).toEqual(["Tasks", "New task"]);
    expect(matchRows(rows, "shop")).toHaveLength(6);
  });

  it("lists Chat only with the orchestrator on", () => {
    expect(labels(pageRows(true, () => {}))).toContain("Chat");
    expect(labels(pageRows(false, () => {}))).not.toContain("Chat");
  });
});

describe("letterShortcuts", () => {
  /** Feeds `[key, time, modifiers]` presses and returns what each one asked for. */
  const press = (keys: [string, number, KeyboardEventInit?][], orchestrator = true) => {
    const follow = letterShortcuts();
    return keys.map(([key, at, init]) => {
      const event = new KeyboardEvent("keydown", { key, ...init });
      Object.defineProperty(event, "timeStamp", { value: at });
      return follow(event, orchestrator);
    });
  };

  it.each([
    [
      "a jump",
      [
        ["g", 0],
        ["t", 900],
      ],
      [null, "#tasks"],
    ],
    [
      "a jump that came too late",
      [
        ["g", 0],
        ["t", 1600],
      ],
      [null, null],
    ],
    [
      "a letter with no page, which ends the jump",
      [
        ["g", 0],
        ["x", 1],
        ["t", 2],
      ],
      [null, null, null],
    ],
    [
      "n as a jump letter, not New task",
      [
        ["g", 0],
        ["n", 1],
      ],
      [null, null],
    ],
    ["New task", [["n", 0]], ["#tasks?new=1"]],
    ["a modifier", [["n", 0, { ctrlKey: true }]], [null]],
  ] as [string, [string, number, KeyboardEventInit?][], (string | null)[]][])(
    "handles %s",
    (_, keys, expected) => {
      expect(press(keys)).toEqual(expected);
    },
  );

  it("does not jump to Chat without the orchestrator", () => {
    expect(
      press(
        [
          ["g", 0],
          ["c", 1],
        ],
        false,
      ),
    ).toEqual([null, null]);
  });
});
