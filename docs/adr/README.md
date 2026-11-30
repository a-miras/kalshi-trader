# Architecture decision records

An ADR records one significant decision: what was decided, why, and what it costs. Write one before changing a shared contract (event schemas, database tables, plugin interfaces), and for any non-obvious design choice.

- File name: `NNNN-short-title.md`, numbered in order (`0001-use-redis-streams.md`).
- Status: `Proposed` → `Accepted` (or `Rejected`). A later ADR can mark an earlier one `Superseded by NNNN`.
- Don't rewrite accepted ADRs. Write a new one that supersedes it.

## Template

```markdown
# NNNN. Title

- Status: Proposed
- Date: YYYY-MM-DD

## Context
What problem or force makes this decision necessary?

## Decision
What we will do.

## Consequences
What becomes easier, what becomes harder, and what every consumer must change.
```
