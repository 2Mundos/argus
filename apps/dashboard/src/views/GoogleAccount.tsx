import { type FormEvent, useState } from "react";
import { ActionButton, useAction } from "../ActionButton";
import { api, call } from "../api";
import { GoogleSignIn } from "./GoogleSignIn";

type Path = "key" | "login";

/** Register a Google account for the Antigravity (`agy`) harness: a Gemini API
 * key, or a dedicated Google sign-in (docs/specs/google-accounts.spec.md). */
export function GoogleAccount({ onClose, onDone }: { onClose: () => void; onDone: () => void }) {
  const [path, setPath] = useState<Path>("key");
  const [name, setName] = useState("Google AI Studio");
  const [key, setKey] = useState("");
  const [error, setError] = useState<string>();
  const action = useAction();
  const tab = (id: Path, label: string) => (
    <button
      type="button"
      role="tab"
      aria-selected={path === id}
      className={path === id ? "primary" : ""}
      onClick={() => setPath(id)}
    >
      {label}
    </button>
  );

  async function submit(e: FormEvent) {
    e.preventDefault();
    setError(undefined);
    await action.run(async () => {
      try {
        await call(
          api.POST("/api/accounts", {
            body: {
              name,
              provider: "google",
              kind: "api_key",
              credential: { api_key: key.trim() },
            },
          }),
        );
        setKey(""); // the key does not stay in the page
        onDone();
      } catch (err) {
        setError((err as Error).message);
      }
    });
  }

  return (
    <div className="overlay">
      <div className="dialog" role="dialog" aria-label="Add Google account">
        <h2>Add Google account</h2>
        <p className="muted small">
          Antigravity runs on a Google sign-in or a Gemini API key. The credential is stored
          encrypted and is never shown again. For an OpenAI-compatible endpoint choose Custom
          provider instead.
        </p>
        <div className="row" role="tablist">
          {tab("key", "Use a Gemini API key")}
          {tab("login", "Sign in with Google")}
        </div>
        {path === "login" && <GoogleSignIn embedded onClose={onClose} onDone={onDone} />}
        {path === "key" && (
          <form onSubmit={submit}>
            <label>
              Name
              <input
                value={name}
                onChange={(e) => setName(e.target.value)}
                required
                maxLength={100}
              />
            </label>
            <label>
              Gemini API key
              <input
                type="password"
                autoComplete="off"
                value={key}
                onChange={(e) => setKey(e.target.value)}
                required
              />
            </label>
            {error && (
              <p role="alert" className="error">
                {error}
              </p>
            )}
            <div className="row">
              <ActionButton
                type="submit"
                className="primary"
                pending={action.busy}
                pendingLabel="Saving…"
              >
                Add
              </ActionButton>
              <button type="button" disabled={action.busy} onClick={onClose}>
                Cancel
              </button>
            </div>
          </form>
        )}
      </div>
    </div>
  );
}
