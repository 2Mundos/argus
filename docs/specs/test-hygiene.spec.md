---
status: implemented
created: 2026-11-05
updated: 2026-12-31
---

# Test hygiene checks

# 1. Purpose and Scope

Tests that wait on wall time are slow and flaky under `pytest -n auto`, and skips
or lint suppressions used to land without a reason. `scripts/check_tests.py`
checks the test rules in AGENTS.md. It runs strict (`--strict`) in `make lint` and
in CI for Python and for the TS/JS tests. Promoted from the 2026-10-31
test-hygiene-lint draft.

# 2. Non-Goals

- Not a ruff plugin or a pytest plugin: a standalone script.
- Real-process integration scripts (`scripts/*-e2e.sh`) are not scanned.
- Fake scripts written as strings inside tests are not test code and are not scanned.

# 3. Decisions Made

## 3.1 Python rules (AST)

Scanned: `apps/api`, `packages/core`, `scripts`. Each hit names its rule:

| Rule | Hit |
| --- | --- |
| `sleep` | `time.sleep` / `asyncio.sleep` with a non-zero argument in test code |
| `poll-loop` | a loop that checks a condition and sleeps between checks |
| `elapsed-time` | assertions on `time.time()`, `time.monotonic()`, `perf_counter()` or `datetime.now()` deltas |
| `timeout-retry` | per-test timeout or retry/flaky/rerun markers |
| `skip-reason` | `skip` / `skipif` / `xfail` without `reason=` |
| `suppress-reason` | `# noqa`, `# type: ignore` or `biome-ignore` without a written reason |
| `tx-clock` | in application code, a clock read inside a function that receives a `Tx` (use `tx.now`) |

## 3.2 TS/JS rules (line scan)

Scanned: `*.test.ts`, `*.test.tsx`, `*.test.mjs` under `apps/dashboard/src` (`scripts/check_tests.py`): fixed-delay `setTimeout(resolve, N)` waits (a zero delay is
fine) and `timeout:` / `retry:` options. 

## 3.3 Exceptions

One comment on the line above names the rule and the reason:
`# check-tests: allow sleep — fake CLI must outlive the poll` (`//` in TS). A
directive with no reason suppresses nothing. Without `--strict` the script only
reports.

## 3.4 A stuck test ends and is named

`faulthandler_timeout` with `faulthandler_exit_on_timeout` in `pyproject.toml` bounds
every pytest run, local or CI: a test still running after 300 s (setup and teardown
included) dumps all thread stacks and its process exits. Under `pytest -n` xdist then
reports `worker crashed while running <test>`, replaces the worker and finishes the
rest. It is a backstop for hangs, not a per-test budget. Each job of
`quality.yaml` and `operational-assurance.yaml` also has `timeout-minutes: 30`.
`node --test` has no such backstop, so the `pnpm test` step of the `node` job, which takes
about a minute, has `timeout-minutes: 5`.

Worker tests accept the directories above pytest's base temp directory as trusted
(`apps/worker/tests/conftest.py`): the dependency cache refuses a store below a
directory others can write, such as `/tmp`.

## 3.5 CI runs the Python suite in shards

The `pytest` job of `quality.yaml` is a matrix of three runners. `pytest-split` deals
the collected tests out one by one, with no recorded durations to maintain, so every
test runs in exactly one shard and a new test needs no registration. The shard count is
the length of the matrix list. `make test` runs the whole suite on one machine. Each
shard prints its 15 slowest tests. One test cannot be split across processes: keep
independent scenarios in separate tests.

# 4. Open Questions

- Whether `tx-clock` should cover every module under `argus_api`, not only
  functions that receive a `Tx`.

# 5. Constraints

- Standard library only (`ast`, `tokenize`); no parser for TS/JS.
- Must stay fast enough for `make lint` and pre-push.

# 6. Implementation Consequences

- `scripts/check_tests.py`; `make lint` and `.github/workflows/quality.yaml` run it with `--strict`.
- `.github/workflows/quality.yaml`: the `pytest` matrix (3.5).
- Tests: `scripts/test_check_tests.py`.

## Verification boundary

- Commands: `uv run python scripts/check_tests.py --strict`; `uv run pytest scripts/test_check_tests.py`.
- Verified: each rule and the allow directive at unit level; the repo has 0 hits on main.
- Not verified: hits in dynamically built test code.
