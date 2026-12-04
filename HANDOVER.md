---
next_role: REVIEWER
current_issue: 132
current_pr: 137
integration_branch: agents/afir
issues: [130, 131, 132, 133, 134]
---

# HANDOVER

Living handover document for the autonomous multi-CLI relay (`claude -> codex -> agy`).
Updated after every completed Worker and Reviewer session.

## Done

- Issue **#130** closed after PR **#135** merged into `agents/afir` at
  `2547f57`. The daily service mounts VG250 read-only and logs the path of
  the first unreadable component. The runbook covers seven days of raw data
  and a 20 GiB free-space threshold on microSD, then 14 days on SSD.
- All 569 tests, Ruff and Black passed on
  `4ebb86c939ae290e2d97a880885f06ea5fe1535a`. The synthetic district join
  produced AGS `11000`. Removing the index triggered a startup warning and
  left the failed day eligible for retry. `docker compose config` verified
  both storage configurations with a missing VG250 source directory.
  Container startup on hal is a manual deploy check.
  [PR review](https://github.com/FelixSchramm/charging-infrastructure-in-germany/pull/135#issuecomment-7404135969)
- Issue **#131** closed after PR **#136** merged into `agents/afir` at
  `866dba3`. `daily_runner` reuses the collector's `AFIR_MIN_FREE_GB` guard
  before each `build_day` and still runs upload and retention when builds are
  deferred. `AFIR_EVENTS_RETENTION_DAYS` enables opt-in cleanup of expired
  Berlin event days that already have a `daily.parquet` across both `date=*`
  and `year=*/month=*/events_*.parquet` layouts; Compose, `.env.example`,
  README, and runbook are updated.
- All 587 tests, Ruff, Black, and `docker compose config` checks passed on
  `f55e9b3ceb8a90d379e4cae4a44b7740d8983ef7`.
  [PR review](https://github.com/FelixSchramm/charging-infrastructure-in-germany/pull/136#issuecomment-7404555410)

## In progress

- Issue **#132** implemented on branch `issue-132-no-message-container` (commit `e042577`), PR **#137** open against `agents/afir`:
  `parse_dynamic` treats dynamic status publications without `messageContainer` as `exchange_kind="snapshot"` (`package_info["without_message_container"] = True`) with a one-time `INFO` log per offer and run while keeping packages with `messageContainer` and unknown/missing protocol as `unknown`. `QUALITY_SCHEMA` adds non-nullable `int32` column `snapshots_without_container` (tracked alongside `snapshot_count` in `build_day` / `stream_facts`). Added synthetic fixture `dyn_gpjoule_like.json`, tests (593 passed, Ruff and Black clean), and updated `etl/afir/README.md` and `etl/afir/tests/fixtures/README.md`.
  [PR #137](https://github.com/FelixSchramm/charging-infrastructure-in-germany/pull/137)

## Next step

- Review and merge PR **#137** for issue **#132** into `agents/afir`, then close issue **#132**.
  [PR #137](https://github.com/FelixSchramm/charging-infrastructure-in-germany/pull/137) · [Issue #132](https://github.com/FelixSchramm/charging-infrastructure-in-germany/issues/132)

## Open questions / decisions taken

- Added `snapshots_without_container` (`int32`, non-nullable, subset of `snapshot_count`) to `QUALITY_SCHEMA` rather than altering the existing `snapshot_count`/`delta_count` integer fields; `stream_facts` and `build_quality` default it to `0` for backward compatibility.
- Cleared `parse_dynamic._logged_without_container` at the start of `build_day` so long-running `daily_runner` processes log once per offer and day run (not once per package, and not silenced permanently across days).

## Known pitfalls

- Never force-push `agents/afir`.
- Issue PRs target `agents/afir`, not the default branch; the reviewer closes issues manually after merging.
