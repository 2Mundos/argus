import { useState } from "react";
import { ActionButton, useAction } from "../ActionButton";
import { AuthFacts } from "../AuthFacts";
import { type Account, api, call } from "../api";
import { DateChip } from "../DateChip";
import { relative } from "../format";
import { useLiveData } from "../live";
import {
  hasModelUsage,
  NOT_MEASURED,
  notMeasured,
  probeNote,
  reasonsNote,
  refreshText,
  roleSplit,
  tokensOrDash,
  totalTokens,
  unmeasuredNote,
  viewerTimeZone,
  WINDOWS,
  type WindowId,
  windowQuery,
} from "../usage";
import { CreditMeter, QuotaMeter, QuotaStatusView, StackedBars } from "./charts";
import { ProviderMark, StateIcon } from "./providerIcons";

/** One account: quota per window and tokens over a chosen time window
 * (account usage spec 3.6). */
export function AccountDetail(props: {
  account: Account;
  onClose: () => void;
  onRefreshed?: () => void;
}) {
  const { account: a, onClose, onRefreshed } = props;
  const [win, setWin] = useState<WindowId>("7d");
  const [refreshNote, setRefreshNote] = useState<string>();
  const action = useAction();
  const tz = viewerTimeZone();
  const model = hasModelUsage(a.provider);
  const { data, error } = useLiveData(
    (signal) =>
      call(
        api.GET("/api/accounts/usage", {
          params: {
            query: { ...windowQuery(win, new Date(), a.created_at), tz, account_id: a.id },
          },
          signal,
        }),
      ),
    [win, a.id],
  );
  const usage = data?.accounts?.[0];

  async function refreshQuota() {
    await action.run(async () => {
      try {
        const r = await call(
          api.POST("/api/accounts/{account_id}/quota/refresh", {
            params: { path: { account_id: a.id } },
          }),
        );
        setRefreshNote(refreshText(r));
        onRefreshed?.(); // the probe outcome may change without a figure changing
      } catch (err) {
        setRefreshNote((err as Error).message);
      }
    });
  }

  return (
    <div className="overlay" onClick={onClose} onKeyDown={(e) => e.key === "Escape" && onClose()}>
      <aside
        className="drawer account-detail"
        aria-label={`Account ${a.name}`}
        onClick={(e) => e.stopPropagation()}
        onKeyDown={() => {}}
      >
        <div className="toolbar">
          <h2>
            <ProviderMark provider={a.provider} /> {a.name}
          </h2>
          <span className={`badge account-${a.state}`}>
            <StateIcon state={a.state} /> {a.state}
          </span>
          {(a.notices ?? []).map((n) => (
            <span key={n.code} className="badge" title={n.message}>
              Ends with NanoClaw (Phase 6)
            </span>
          ))}
          <button type="button" className="link" onClick={onClose}>
            Close
          </button>
        </div>
        {(a.notices ?? []).map((n) => (
          <p key={n.code} className="small muted" role="note">
            {n.message}
          </p>
        ))}
        <p className="muted small">
          {a.provider} · {a.kind.replace("_", " ")} · created <DateChip at={a.created_at} />
          {a.state === "exhausted" && (
            <>
              {" · resets "}
              <DateChip at={a.exhausted_until} />
            </>
          )}
        </p>

        <p className="muted small">
          Credential: {a.secret_ref ? "stored" : "not stored"} (write-only, never shown).
        </p>

        <AuthFacts account={a} />

        {!model ? (
          <p className="muted">Repository account: no model tokens or quota.</p>
        ) : (
          <>
            <h3>Quota left</h3>
            <p className="muted small">
              The provider's figures, with where they came from and when.
            </p>
            {(a.quota ?? []).length > 0 && (
              <div className="quota-list">
                {(a.quota ?? []).map((q) => (
                  <QuotaMeter key={q.window} q={q} />
                ))}
              </div>
            )}
            {a.quota_status.credit && <CreditMeter credit={a.quota_status.credit} />}
            {a.quota_status.state === "stale" && (
              <p className="small stale">
                Stale: the figures above are older than an hour or their window has reset. They are
                shown for reference only.
              </p>
            )}
            {((a.quota ?? []).length === 0 || (a.quota_status.windows ?? []).length > 0) && (
              <QuotaStatusView status={a.quota_status} provider={a.provider} />
            )}
            {probeNote(a.quota_status.last_probe, relative(a.quota_status.last_probe?.at)) && (
              <p className="muted small">
                {probeNote(a.quota_status.last_probe, relative(a.quota_status.last_probe?.at))}
              </p>
            )}
            <p className="small">
              <ActionButton
                type="button"
                pending={action.busy}
                pendingLabel="Reading…"
                action={() => void refreshQuota()}
              >
                Refresh quota
              </ActionButton>{" "}
              {refreshNote && <span className="muted">{refreshNote}</span>}
            </p>

            <div className="toolbar">
              <h3>Tokens</h3>
              <div className="segmented" role="group" aria-label="Time window">
                {WINDOWS.map((w) => (
                  <button
                    key={w.id}
                    type="button"
                    className={w.id === win ? "active" : ""}
                    aria-pressed={w.id === win}
                    onClick={() => setWin(w.id)}
                  >
                    {w.label}
                  </button>
                ))}
              </div>
            </div>
            <p className="muted small">Counted by Argus from what workers report. Times in {tz}.</p>
            {error && <p className="error">{error.message}</p>}
            {usage && !usage.reported && (
              <p className="muted">Not reported: no worker has reported usage for this account.</p>
            )}
            {usage?.reported && data && (
              <>
                <dl className="stats">
                  <div className="stat">
                    <dt>Total</dt>
                    <dd className="n">{tokensOrDash(usage.totals, totalTokens(usage.totals))}</dd>
                  </div>
                  <div className="stat">
                    <dt>Input</dt>
                    <dd className="n">{tokensOrDash(usage.totals, usage.totals.input_tokens)}</dd>
                  </div>
                  <div className="stat">
                    <dt>Cached input</dt>
                    <dd className="n">
                      {tokensOrDash(usage.totals, usage.totals.cached_input_tokens ?? 0)}
                    </dd>
                  </div>
                  <div className="stat">
                    <dt>Output</dt>
                    <dd className="n">{tokensOrDash(usage.totals, usage.totals.output_tokens)}</dd>
                  </div>
                  <div className="stat">
                    <dt>Runs</dt>
                    <dd className="n">{usage.totals.runs ?? 0}</dd>
                  </div>
                  {a.kind === "api_key" && (
                    <div className="stat">
                      <dt>Reported cost</dt>
                      <dd className="n">
                        {notMeasured(usage.totals) ? "—" : `$${usage.totals.cost_usd.toFixed(2)}`}
                      </dd>
                    </div>
                  )}
                </dl>
                {roleSplit(usage.totals.runs_by_role) && (
                  <p className="muted small">Runs: {roleSplit(usage.totals.runs_by_role)}</p>
                )}
                {notMeasured(usage.totals) && (
                  <p className="muted small">
                    {NOT_MEASURED}: no run gave figures
                    {reasonsNote(usage.totals.unmeasured_reasons)
                      ? ` (${reasonsNote(usage.totals.unmeasured_reasons)})`
                      : ""}
                    . Tokens are shown as — rather than 0.
                  </p>
                )}
                {!notMeasured(usage.totals) && unmeasuredNote(usage.totals.unmeasured_runs) && (
                  <p className="muted small">
                    {unmeasuredNote(usage.totals.unmeasured_runs)}
                    {reasonsNote(usage.totals.unmeasured_reasons)
                      ? ` (${reasonsNote(usage.totals.unmeasured_reasons)})`
                      : ""}
                    : the engine gave no figures, so they are not counted in the tokens above.
                  </p>
                )}
                <StackedBars buckets={usage.buckets} bucket={data.bucket} tz={tz} />
              </>
            )}
          </>
        )}
      </aside>
    </div>
  );
}
