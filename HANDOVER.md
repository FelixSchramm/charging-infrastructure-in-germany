---
next_role: WORKER
current_issue: 133
current_pr: null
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
- Issue **#132** closed after PR **#137** merged into `agents/afir` at
  `48ddb1b`. `parse_dynamic` treats dynamic status publications without
  `messageContainer` as `exchange_kind="snapshot"` (`without_message_container=True`)
  with a one-time `INFO` log per offer and run (reset in `build_day`), while
  keeping packages with `messageContainer` and unknown/missing protocol as
  `unknown`. `QUALITY_SCHEMA` adds non-nullable `int32` column
  `snapshots_without_container` (defaulting to `0` in `stream_facts` /
  `build_quality`). Added synthetic fixture `dyn_gpjoule_like.json`, tests
  covering parser, `events.py`, `quality.py`, `status.py`, and `build_day`,
  and updated `etl/afir/README.md`, `etl/afir/tests/fixtures/README.md`, and
  (in reviewer commit `f366c3a`) `04_documents/data-model.md`.
- All 593 tests, Ruff, and Black passed on
  `f366c3a20333e452304cc4006a3d5ca30bab6ba3`.
  [PR review](https://github.com/FelixSchramm/charging-infrastructure-in-germany/pull/137#issuecomment-7404881188)

## In progress

- None — ready to start issue **#133**.

## Next step

- `WORKER`: Implement issue **#133** (`fix(afir): EVSE-ID ohne typeOfIdentifier erkennen (GLS Mobility)`) on a feature branch from `agents/afir` and open a non-draft PR against `agents/afir`.
  [Issue #133](https://github.com/FelixSchramm/charging-infrastructure-in-germany/issues/133)

## Open questions / decisions taken

- None.

## Known pitfalls

- Never force-push `agents/afir`.
- Issue PRs target `agents/afir`, not the default branch; the reviewer closes issues manually after merging.
