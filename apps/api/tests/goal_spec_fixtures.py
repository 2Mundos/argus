"""Specs shaped like the two that produced bad goals: a resource-optimization draft
and a governance-plugin spec. The content is invented; the structure is what matters
(context sections as bullet lists, and requirements after the 25th bullet)."""

RESOURCE_PLAN = """\
# App resource optimization

## 1. Context

- The API pod requests 2 GiB and uses 700 MiB at peak.
- Workers run with no memory limit.

## 2. Current State

- Three replicas run in every environment.
- Image builds take eleven minutes.

## 3. Goals

- Size API requests and limits from the measured p95 usage.
- Scale the worker deployment to zero when its queue is empty,
  and back to one within thirty seconds.

## 4. Non-Goals

- Changing the cloud provider.
- Rewriting the worker in another language.

## 5. Constraints

- Production must keep two replicas during a deploy.
- No new paid monitoring service.

## 6. Plan

### 6.1 Images

- Build the API image from a slim base and keep it under 300 MiB.
- [Rationale](https://example.com/images): smaller images start faster.

### 6.2 Alternatives considered

- Move batch work to serverless functions.

### 6.3 Budgets

- Alert when a namespace passes 80% of its memory quota.
- Should staging use spot nodes?

## 7. Open Questions

- Who owns the monthly cost review?
"""

_TERMS = "\n".join(
    f"- **Term {n}** is a word the policy documents use." for n in range(1, 13)
)
_NON_GOALS = "\n".join(
    f"- No support for legacy policy format {n}." for n in range(1, 10)
)
_WHY = "\n".join(f"- Reviewers asked for clearer finding {n}." for n in range(1, 9))

GOVERNANCE_SPEC = f"""\
# 1. Purpose and Scope

The plugin checks repository changes against the governance policies.

# 2. Glossary

{_TERMS}

# 3. Non-Goals

{_NON_GOALS}

# 4. Decisions Made

## 4.1 Rationale

{_WHY}

## 4.2 Policy loading

- The plugin loads every policy file under `governance/` at start.
- An invalid policy file fails the check and names the file and line.

## 4.3 Reporting

Constraints:

- Reports stay under 64 KiB.

The plugin reports:

- Each violation is reported with its policy id, file and line.

# 5. Open Questions

- Should waivers expire?

# 6. Implementation Consequences

1. Add a `governance check` command that exits non-zero on a violation.
2. Run the check in CI for every pull request.

# 7. Waivers

A maintainer can waive one violation with a signed comment.
"""
