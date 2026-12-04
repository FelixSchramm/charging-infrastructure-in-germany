---
next_role: REVIEWER
current_issue: 131
current_pr: 136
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

## In progress

- Issue **#131** is ready for review at `f55e9b3`. The daily service checks
  `AFIR_MIN_FREE_GB` before each build and runs upload and retention even when
  it defers a build. `AFIR_EVENTS_RETENTION_DAYS` enables cleanup for expired
  event days with a matching daily Parquet file.
  [PR #136](https://github.com/FelixSchramm/charging-infrastructure-in-germany/pull/136)
- All 587 tests passed. Ruff, Black for the changed Python files, and Compose
  configuration checks passed with the default and microSD settings.

## Next step

- Review PR **#136** against the requirements for issue **#131**.
  [Issue #131](https://github.com/FelixSchramm/charging-infrastructure-in-germany/issues/131)

## Open questions / decisions taken

- Event cleanup handles the `date=*` directories specified in #131 and the
  daily event Parquet files under `year=*/month=*/` that `build_day` writes.
  Both layouts use the Berlin date of the published `afir_daily` partition.

## Known pitfalls

- Never force-push `agents/afir`.
- Issue PRs target `agents/afir`, not the default branch; the reviewer closes issues manually after merging.
