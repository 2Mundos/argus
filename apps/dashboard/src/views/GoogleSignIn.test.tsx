// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { StrictMode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Account } from "../api";
import { GoogleSignIn } from "./GoogleSignIn";

const CODE = "4/0AFAKE-code";

const mock = vi.hoisted(() => ({
  posts: [] as Array<{ path: string; body: unknown }>,
  deletes: [] as string[],
  states: [] as Array<Record<string, unknown>>,
  startResult: undefined as Record<string, unknown> | undefined,
}));

const pending = (over: Record<string, unknown> = {}) => ({
  login_id: "L1",
  state: "pending",
  phase: "waiting_for_code",
  url: "https://accounts.google.com/o/oauth2/auth?state=S",
  expires_in_s: 840,
  account_id: null,
  error: null,
  ...over,
});

vi.mock("../api", () => ({
  api: {
    GET: (path: string) => `get:${path}`,
    POST: (path: string, init?: { body?: unknown }) => {
      mock.posts.push({ path, body: init?.body });
      return `post:${path}`;
    },
    DELETE: (path: string) => {
      mock.deletes.push(path);
      return `delete:${path}`;
    },
  },
  call: async (key: string) => {
    if (key === "post:/api/accounts/google-login") return mock.startResult ?? pending();
    if (key === "post:/api/accounts/google-login/{login_id}/code") {
      return pending({ phase: "finishing", url: null });
    }
    if (key.startsWith("get:")) return mock.states.shift() ?? pending();
    if (key.startsWith("delete:")) return pending({ state: "cancelled", url: null, phase: null });
    return {};
  },
}));

const existing = {
  id: "acc-g",
  name: "agy-oauth",
  provider: "google",
  kind: "subscription",
} as Account;

beforeEach(() => {
  mock.posts = [];
  mock.deletes = [];
  mock.states = [];
  mock.startResult = undefined;
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("Google sign-in", () => {
  it("starts a new login with the given name", async () => {
    render(<GoogleSignIn onClose={vi.fn()} onDone={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Start login" }));
    await screen.findByLabelText("Code or address from the sign-in page");
    expect(mock.posts).toEqual([
      { path: "/api/accounts/google-login", body: { name: "Google (subscription login)" } },
    ]);
  });

  it("starts renewing at once, including under Strict Mode", async () => {
    render(
      <StrictMode>
        <GoogleSignIn renew={existing} onClose={vi.fn()} onDone={vi.fn()} />
      </StrictMode>,
    );
    const link = await screen.findByRole("link", { name: "the Google sign-in page" });
    expect(link.getAttribute("href")).toBe("https://accounts.google.com/o/oauth2/auth?state=S");
    expect(screen.queryByRole("alert")).toBeNull();
    expect(mock.posts.some((p) => p.path === "/api/accounts/google-login")).toBe(true);
    expect(
      mock.posts
        .filter((p) => p.path === "/api/accounts/google-login")
        .every((p) => {
          const body = p.body as { renew_account_id?: string };
          return body.renew_account_id === "acc-g";
        }),
    ).toBe(true);
  });

  it("shows the link, forwards the code, polls and finishes", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const onDone = vi.fn();
    render(<GoogleSignIn renew={existing} onClose={vi.fn()} onDone={onDone} />);
    await screen.findByLabelText("Code or address from the sign-in page");
    const input = screen.getByLabelText(
      "Code or address from the sign-in page",
    ) as HTMLInputElement;
    expect(input.type).toBe("password");
    fireEvent.change(input, { target: { value: `  ${CODE}\n` } });
    fireEvent.click(screen.getByRole("button", { name: "Send code" }));
    await screen.findByText(/Code sent, finishing sign-in/);
    expect(mock.posts.at(-1)).toEqual({
      path: "/api/accounts/google-login/{login_id}/code",
      body: { code: CODE },
    });
    mock.states = [pending({ state: "completed", url: null, phase: null, account_id: "acc-g" })];
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2100);
    });
    await waitFor(() => expect(onDone).toHaveBeenCalledTimes(1));
    expect(document.body.textContent).not.toContain(CODE);
  });

  it("cancels a pending login on the server, once", async () => {
    const onClose = vi.fn();
    const view = render(<GoogleSignIn renew={existing} onClose={onClose} onDone={vi.fn()} />);
    await screen.findByLabelText("Code or address from the sign-in page");
    fireEvent.click(screen.getByRole("button", { name: "Cancel sign-in" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    view.unmount();
    expect(mock.deletes).toEqual(["/api/accounts/google-login/{login_id}"]);
  });

  it("never links a foreign URL", async () => {
    mock.startResult = pending({ url: "https://evil.example/oauth" });
    render(<GoogleSignIn renew={existing} onClose={vi.fn()} onDone={vi.fn()} />);
    await screen.findByText(/no link yet/);
    expect(screen.queryByRole("link")).toBeNull();
  });
});
