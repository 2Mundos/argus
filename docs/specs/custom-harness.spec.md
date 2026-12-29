---
status: implemented
created: 2026-10-21
updated: 2026-12-29
---

# Custom OpenAI-compatible harness

Builds on [custom accounts](custom-accounts.spec.md), [local Strata harness](local-harness.spec.md),
[engines](engines.spec.md) and [global account selection](account-selection.spec.md).

# 1. Purpose and Scope

Run the **Claude Code** harness against a leased `custom` account (OpenRouter or Google AI
Studio). Claude Code speaks the Anthropic Messages API only, so a loopback **bridge** in the
session container translates Messages ↔ Chat Completions and forwards to the [credential
proxy](credential-proxy.spec.md), which adds the account's API key and calls its configured
`base_url`.

# 2. Non-Goals

- Codex as the harness on a custom account (Claude Code is the supported harness).
- A Claude Code executor on the bridge.
- Storing the API key in container files, env, prompts or logs.
- Calling any host other than the account's configured `base_url` (no redirects followed).
- Relaxing SSRF rules for cloud Anthropic traffic.

# 3. Decisions Made

- **Lease `settings`.** A custom engine lease carries `settings` (`base_url`, `label`,
  `model`, `provider` block) from Argus. The worker copies the engine role's settings into
  the pinned model-policy context as `engine_settings` and the executor role's as
  `executor_settings`. Secrets never appear in either field.
- **Bridge.** `BridgeClaudeEngine("custom")` (`apps/worker/src/argus_worker/sessions/bridge.py`)
  starts `anthropic-openai-bridge.mjs` in the session container before the first turn. It
  listens on the container's loopback only; its upstream is `/proxy/custom/<lease_id>` with
  the lease's opaque token, so the provider key is never in the container. Requests use the
  configured `model` and the OpenRouter `provider` block in the JSON body when present
  (`chat_body` rule in core). A bridge that does not start fails the attempt as an
  environment failure.
- **Provider tool metadata** that must return on the next request (Gemini 3 thought
  signatures) is carried in the Anthropic `tool_use.id` across the client's tool round trip
  and restored as `extra_content` before the upstream call; the id the provider issued is
  what it sees again.
- **Bridge key.** Each bridge has a random key: requests without `x-argus-bridge-key` get
  401. A request the bridge cannot translate is HTTP 400; only its own validation error (no
  model configured) is echoed, any other failure returns `invalid request`.
- **Redirect guard.** `anthropic-redirect.mjs` allows only loopback /
  `host.docker.internal` bases that equal `ARGUS_ALLOWED_ANTHROPIC_BASE_URL`, with no cloud
  credential env present.
- **Model precedence.** The bridge always sends the account's role `model` from settings
  when set; otherwise the model from the incoming Anthropic request.
- **Quota and auth.** HTTP 402/429 from the upstream match the `custom` quota patterns
  (`quota-notices.json`); an invalid key (401) is an auth failure of the account. Network
  errors are ordinary task failures, not quota.
- **Harness orchestrates only; the executor never rides the bridge.** The custom harness env
  carries `ARGUS_CUSTOM_HARNESS=1`. `argus-delegate` removes the bridge variables
  (`ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN`, `ARGUS_ALLOWED_ANTHROPIC_BASE_URL`,
  `ANTHROPIC_MODEL`, `ANTHROPIC_CUSTOM_HEADERS`, `ARGUS_CUSTOM_HARNESS`) from every
  executor's environment. `argus-delegate claude` there runs only on its own Anthropic
  executor lease (`auth_source: executor_lease`, [native worker](native-worker.spec.md)
  3.15); otherwise it refuses (`auth_missing`, reason `custom_harness_engine_only`).

# 4. Open Questions

- Whether to record bridge-reported upstream model ids on harness executions when the
  provider returns them (model observability spec).
- Hard-task policy pinning cloud-only engines when a custom account is cheapest.

# 5. Constraints

- Single-node spec; the bridge is a process in the session container, not a new required
  service.
- `check_base_url` / URL rule from custom accounts: bridge outbound URL must match the
  leased `base_url` host and path prefix `/v1`.
- Spec-first: behaviour changes update this file and [custom accounts](custom-accounts.spec.md).

# 6. Implementation Consequences

- `packages/worker-tools/engines/anthropic-openai-bridge.mjs` and tests.
- `apps/worker/src/argus_worker/sessions/bridge.py` and `sessions/wiring.py`.
- `packages/core/tests/fixtures/quota-notices.json` custom rows.

## Verification boundary

- Commands:
  - `node --test packages/worker-tools/engines/anthropic-openai-bridge.test.mjs packages/worker-tools/engines/argus-delegate.test.mjs`
    - `uv run pytest -q -p no:cacheprovider apps/worker/tests/sessions/test_bridge.py`
  - `make test` runs the whole Python and Node suite.
- Verified: unit level for the message translation, the delegate and the bridge wiring.
- Not verified: Claude Code through the bridge against the real OpenRouter or Google AI
  Studio API, and the translation of real tool-use traffic; any production node.
