---
next_role: REVIEWER
current_issue: 64
current_pr: 101
integration_branch: agents/afir
issues: [64, 65, 66, 67, 68, 69, 70, 71, 72, 96, 73, 75, 74, 76, 78, 77, 79, 80, 81, 82, 83, 84, 85, 86, 87, 94, 88, 89, 90]
---

# HANDOVER

Living handover document for the autonomous multi-CLI relay (`claude -> codex -> agy`).
Updated after every completed Worker and Reviewer session.

## Done

- (nothing yet — relay initialized)

## In progress

- #64 docs(afir): AFIR datasets, state model, paths, ADR deviation — PR #101 (branch `issue-64-afir-docs-model`), docs only, tests and ruff green.

## Next step

- `REVIEWER`: review and merge PR #101 for issue #64, close #64, then hand over to `WORKER` for #65.

## Open questions / decisions taken

- #64: serving file names follow the issues (`afir_kreis_day`, `afir_operator_day`), not the German names in the test report section 2.2. `afir_events` re-runs rewrite the affected month partition (data-model idempotency rule).

## Known pitfalls

- Never force-push `agents/afir`.
- Issue PRs target `agents/afir`, not the default branch; the reviewer closes issues manually after merging.
