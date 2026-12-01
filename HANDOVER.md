---
next_role: REVIEWER
current_issue: 65
current_pr: 102
integration_branch: agents/afir
issues: [64, 65, 66, 67, 68, 69, 70, 71, 72, 96, 73, 75, 74, 76, 78, 77, 79, 80, 81, 82, 83, 84, 85, 86, 87, 94, 88, 89, 90]
---

# HANDOVER

Living handover document for the autonomous multi-CLI relay (`claude -> codex -> agy`).
Updated after every completed Worker and Reviewer session.

## Done

- #64 docs(afir): AFIR datasets, state model, paths, ADR deviation — PR #101 merged into `agents/afir`, issue closed.

## In progress

- #65 synthetic DATEX II v3 fixtures: PR #102 (`issue-65-afir-fixtures` -> `agents/afir`) is open and ready for review. `uv run pytest` (23 passed) and `uv run ruff check .` are green.

## Next step

- `REVIEWER`: review PR #102 for issue #65. Check the files against the issue (`etl/afir/tests/fixtures/`, README per file, `etl/afir/tests/test_fixtures.py`), then merge with `gh pr merge` and close #65 manually.

## Open questions / decisions taken

- #64: serving file names follow the issues (`afir_kreis_day`, `afir_operator_day`), not the German names in the test report section 2.2. `afir_events` re-runs rewrite the affected month partition (data-model idempotency rule).
- #65: "Je eine gzip-Variante" is read as one `.gz` for `dyn_snapshot.json` and one for `stat_small.json`. Four extra files (`stat_/dyn_tesla_like.json`, `stat_/dyn_enbw_like.json`) implement the issue's "Live-Befund" section; they are listed in the fixtures README. All fixtures were validated once against the official profile JSON schemas (0 errors, schemas not committed). `dyn_sequence/00_snapshot.json` is byte-identical to `dyn_snapshot.json` (the test enforces it). The README lists the unconfirmed assumptions (`snapshotPush`/`deltaPush` not modelled, time zone of price windows, `aegiRefillPointStatus` only for EnBW-like).

## Known pitfalls

- Never force-push `agents/afir`.
- Issue PRs target `agents/afir`, not the default branch; the reviewer closes issues manually after merging.
