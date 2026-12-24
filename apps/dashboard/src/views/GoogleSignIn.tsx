import { type FormEvent, useCallback, useEffect, useRef, useState } from "react";
import { ActionButton, useAction } from "../ActionButton";
import { type Account, api, call, type GoogleLogin } from "../api";

const POLL_MS = 2000;

/** Serializes auto-starts so a Strict Mode remount waits for the previous
 * attempt to cancel before opening a new login. */
let startChain: Promise<unknown> = Promise.resolve();

/** Only a Google sign-in page is ever linked. */
function safeGoogleUrl(url: string | null | undefined): string | undefined {
  try {
    const u = new URL(url ?? "");
    return u.protocol === "https:" && u.hostname === "accounts.google.com" ? u.href : undefined;
  } catch {
    return undefined;
  }
}

function reason(code: string): string {
  if (code === "login_rejected") return "Google refused the code. Start a new sign-in.";
  if (code === "token_not_found" || code === "token_format")
    return "The sign-in finished but gave no usable credential.";
  if (code === "expired") return "The sign-in took too long.";
  if (code === "no_token") return "The sign-in did not finish after the code was sent.";
  if (code === "client_exited" || code === "no_url" || code === "start_timeout")
    return "The sign-in client stopped before it was ready.";
  if (code === "url_not_allowed")
    return "The client printed a link that is not a Google sign-in page.";
  if (code === "output_too_large") return "The sign-in client produced too much output.";
  return code;
}

/** Sign in with Google for the Antigravity (`agy`) harness (docs/specs/google-accounts.spec.md):
 * Argus runs `agy login`, shows the link here, and takes the code back. With `renew` it replaces
 * that account's credential and keeps its settings. Renewing starts at once: opened because a
 * credential was rejected, there is nothing to configure first. */
export function GoogleSignIn({
  renew,
  embedded,
  onClose,
  onDone,
}: {
  renew?: Account;
  embedded?: boolean;
  onClose: () => void;
  onDone: () => void;
}) {
  const [name, setName] = useState("Google (subscription login)");
  const [login, setLogin] = useState<GoogleLogin>();
  const [code, setCode] = useState("");
  const [error, setError] = useState<string>();
  const [starting, setStarting] = useState(Boolean(renew));
  const action = useAction();
  const live = useRef<GoogleLogin>(undefined);
  const done = useRef(onDone);
  done.current = onDone;

  const track = useCallback((next: GoogleLogin | undefined) => {
    live.current = next;
    setLogin(next);
  }, []);

  const start = useCallback(
    async (alive: () => boolean) => {
      setError(undefined);
      setStarting(true);
      try {
        const next = await call(
          api.POST("/api/accounts/google-login", {
            body: renew ? { renew_account_id: renew.id } : { name },
          }),
        );
        if (!alive()) {
          void api.DELETE("/api/accounts/google-login/{login_id}", {
            params: { path: { login_id: next.login_id } },
          });
          return;
        }
        track(next);
      } catch (err) {
        if (alive()) setError((err as Error).message);
      } finally {
        if (alive()) setStarting(false);
      }
    },
    [name, renew, track],
  );

  useEffect(() => {
    if (!renew) return;
    let alive = true;
    const run = startChain.then(() => start(() => alive));
    startChain = run.then(
      () => undefined,
      () => undefined,
    );
    return () => {
      alive = false;
    };
  }, [renew, start]);

  const id = login?.state === "pending" ? login.login_id : undefined;
  useEffect(() => {
    if (!id) return;
    const timer = setInterval(async () => {
      try {
        const next = await call(
          api.GET("/api/accounts/google-login/{login_id}", { params: { path: { login_id: id } } }),
        );
        track(next);
        if (next.state === "completed") done.current();
      } catch (err) {
        setError((err as Error).message);
      }
    }, POLL_MS);
    return () => clearInterval(timer);
  }, [id, track]);

  // Closing the dialog never leaves a client waiting.
  useEffect(
    () => () => {
      const l = live.current;
      if (l?.state !== "pending") return;
      live.current = undefined;
      void api.DELETE("/api/accounts/google-login/{login_id}", {
        params: { path: { login_id: l.login_id } },
      });
    },
    [],
  );

  async function sendCode(e: FormEvent) {
    e.preventDefault();
    if (!login) return;
    setError(undefined);
    await action.run(async () => {
      try {
        track(
          await call(
            api.POST("/api/accounts/google-login/{login_id}/code", {
              params: { path: { login_id: login.login_id } },
              body: { code: code.trim() },
            }),
          ),
        );
        setCode("");
      } catch (err) {
        setError((err as Error).message);
      }
    });
  }

  async function cancel() {
    const l = live.current;
    if (l?.state === "pending") {
      try {
        track(
          await call(
            api.DELETE("/api/accounts/google-login/{login_id}", {
              params: { path: { login_id: l.login_id } },
            }),
          ),
        );
      } catch (err) {
        setError((err as Error).message);
        return;
      }
    }
    onClose();
  }

  async function retry() {
    const l = live.current;
    if (l?.state === "pending") {
      try {
        await call(
          api.DELETE("/api/accounts/google-login/{login_id}", {
            params: { path: { login_id: l.login_id } },
          }),
        );
      } catch (err) {
        setError((err as Error).message);
        return;
      }
    }
    track(undefined);
    await start(() => true);
  }

  const link = safeGoogleUrl(login?.url);
  const pending = login?.state === "pending";
  const finishing = login?.phase === "finishing";
  const body = (
    <>
      <h2>{renew ? `Sign in again: ${renew.name}` : "Sign in with Google"}</h2>
      {!renew && !login && (
        <form
          onSubmit={(e) => {
            e.preventDefault();
            void start(() => true);
          }}
        >
          <p className="muted small">
            Argus runs the official Google sign-in (<code>agy login</code>) for this account only.
            You open a link, sign in, and paste the code Google shows you back here. The credential
            is stored encrypted and is never shown again.
          </p>
          <label>
            Name
            <input
              value={name}
              onChange={(e) => setName(e.target.value)}
              required
              maxLength={100}
            />
          </label>
          {starting && (
            <p className="muted small" role="status">
              Starting… The first sign-in on this install may download the Antigravity client, which
              can take a minute.
            </p>
          )}
          {error && (
            <p className="error" role="alert">
              {error}
            </p>
          )}
          <div className="actions">
            <button type="button" disabled={starting} onClick={onClose}>
              Cancel
            </button>
            <ActionButton type="submit" className="primary" pending={starting}>
              Start login
            </ActionButton>
          </div>
        </form>
      )}
      {renew && !login && !error && (
        <p className="muted small" role="status">
          Starting the sign-in… The first time, this may download the Antigravity client.
        </p>
      )}
      {pending && (
        <>
          <ol className="small">
            <li>
              Open{" "}
              {link ? (
                <a href={link} target="_blank" rel="noopener noreferrer">
                  the Google sign-in page
                </a>
              ) : (
                "the sign-in page (no link yet)"
              )}{" "}
              and sign in.
            </li>
            <li>
              Google then shows an error page or a code. Copy the code, or the whole address of that
              page, and paste it below.
            </li>
          </ol>
          {!finishing && (
            <form onSubmit={sendCode}>
              <label>
                Code or address from the sign-in page
                <input
                  type="password"
                  aria-label="Code or address from the sign-in page"
                  value={code}
                  onChange={(e) => setCode(e.target.value)}
                  autoComplete="off"
                  spellCheck={false}
                />
              </label>
              <ActionButton
                type="submit"
                className="primary"
                disabled={!code.trim()}
                pending={action.busy}
              >
                Send code
              </ActionButton>
            </form>
          )}
          <p className="muted small" role="status">
            {finishing ? "Code sent, finishing sign-in…" : "Waiting for the code…"} Expires in{" "}
            {Math.ceil(login.expires_in_s / 60)} min.
          </p>
        </>
      )}
      {login?.state === "completed" && (
        <p role="status">{renew ? "The credential was renewed." : "The account was added."}</p>
      )}
      {login && !pending && login.state !== "completed" && (
        <p className="error" role="alert">
          Sign-in {login.state}
          {login.error ? `: ${reason(login.error)}` : ""} Nothing was stored.
        </p>
      )}
      {error && (login || renew) && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
      {(login || renew) && (
        <div className="actions">
          {(!pending && (error || (login && login.state !== "completed"))) ||
          (renew && error && !login) ? (
            <button type="button" onClick={() => void retry()}>
              Try again
            </button>
          ) : null}
          <button type="button" onClick={() => void cancel()}>
            {pending ? "Cancel sign-in" : "Close"}
          </button>
        </div>
      )}
    </>
  );

  if (embedded) return body;
  return (
    <div className="overlay">
      <div className="dialog" role="dialog" aria-label="Sign in with Google">
        {body}
      </div>
    </div>
  );
}
