---
next_role: DONE
current_issue: null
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
- Issue **#133** closed after PR **#138** merged into `agents/afir` at
  `fc34327`. `parse_static` falls back to untyped `externalIdentifier` entries
  matching ISO 15118 / eMI3 (`^[A-Z]{2}\*?[A-Z0-9]{3}\*?E[A-Z0-9*]{1,31}$`,
  case-insensitive) while rejecting entries with any other `typeOfIdentifier`,
  and `normalize_evse_id()` normalizes EVSE-IDs to uppercase `CC*OOO*E<rest>`
  (preserving `*` inside `<rest>` for curated-partition compatibility). Added
  `evse_id_source` to `POINT_COLUMNS` and `SITES_SCHEMA` with pre-#133
  snapshot backfill in `_load_previous_sites`, star-insensitive EVSE matching in
  `sites.py`, `evse_id_fallback_pct` to `QUALITY_SCHEMA` and `build_quality()`,
  synthetic fixture `stat_gls_like.json`, tests, and updated
  `etl/afir/README.md`, `etl/afir/tests/fixtures/README.md`, and
  `04_documents/data-model.md`.
- All 616 tests, Ruff, and Black passed on
  `67fc2555ad9622ebb25acec1ce0e5f327e56b49f`.
  [PR review](https://github.com/FelixSchramm/charging-infrastructure-in-germany/pull/138#issuecomment-7405301230)
- Issue **#134** closed after PR **#139** merged into `agents/afir` at
  `70de938`. `parse_static` and `parse_dynamic` fall back to
  `COUNTRY_VAT_RATES` (`DEFAULT_COUNTRY_CODE = "DE"` = 19.0 % plus neighboring
  countries) when `taxIncluded` is `False` without `taxRate` (station -> site
  -> `DE`, never `publicationCreator.country`; unknown explicit country codes
  warn once per payload and leave gross `None`), and `tax_rate_assumed` (`bool`)
  propagates through `TARIFF_COLUMNS`, `STATUS_COLUMNS`, `events.py`, `state`,
  `prices.py`, and `afir_daily` with pre-#134 carry-in compatibility. Unsupported
  `priceType` entries are counted per offer and type without per-entry log spam
  and reported in `afir_quality` (`skipped_price_count`, `skipped_price_types`).
  Added synthetic fixture `stat_eclearing_like.json`, tests, and updated
  `04_documents/data-model.md`, `etl/afir/README.md`, and
  `etl/afir/tests/fixtures/README.md`.
- All 642 tests, Ruff, and Black passed on
  `eed9c92901fda590b62d13512903284d47fe13e4`.
  [PR review](https://github.com/FelixSchramm/charging-infrastructure-in-germany/pull/139#issuecomment-7405857983)

## In progress

- None.

## Next step

- None (all relay issues [130, 131, 132, 133, 134] are merged into `agents/afir` and closed).

## Open questions / decisions taken

- **Propagated `tax_rate_assumed` to `afir_daily` (#134):** `tariffs_df` and
  `status_df` exist only in memory during `build_day`, so propagating
  `tax_rate_assumed` (`bool`, non-nullable) through `afir_events` and
  `afir_state` into `afir_daily` makes assumed-VAT prices auditable on disk
  while staying backwards-compatible with pre-#134 carry-ins and DuckDB
  `serving.py` (`union_by_name=true`). Serving files stay unchanged.

## Known pitfalls

- Never force-push `agents/afir`.
- Issue PRs target `agents/afir`, not the default branch; the reviewer closes issues manually after merging.
