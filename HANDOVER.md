---
next_role: REVIEWER
current_issue: 134
current_pr: 139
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

## In progress

- Issue **#134** implemented on branch `issue-134-net-price-vat-fallback` (HEAD
  `eed9c92901fda590b62d13512903284d47fe13e4`) and opened as non-draft
  [PR #139](https://github.com/FelixSchramm/charging-infrastructure-in-germany/pull/139)
  against `agents/afir`:
  - Country VAT fallback (`COUNTRY_VAT_RATES`, `DEFAULT_COUNTRY_CODE = "DE"` =
    19 %) for net prices (`taxIncluded = false`) without `taxRate` in both
    `parse_static` (address `countryCode` on station -> site -> `DE`, never
    `publicationCreator.country`) and `parse_dynamic` (`DE` default). Unknown
    explicit country codes warn and leave gross price `None`.
  - Added `tax_rate_assumed` (`bool`) to `TARIFF_COLUMNS`, `STATUS_COLUMNS`,
    and propagated through `events.py`, `STATE_SCHEMA`, `prices.py`, and
    `DAILY_SCHEMA` (with backwards-compatible fallback for pre-#134
    `afir_state` carry-in).
  - Counted skipped unsupported `priceType` entries per offer and price type in
    `parse_static` (`tariffs_df.attrs["skipped_price_types"]`) and
    `parse_dynamic` (`package_info["skipped_price_types"]`), summarized logs to
    prevent per-entry spam, and reported combined counts in `afir_quality`
    (`skipped_price_count` and `skipped_price_types`).
  - Added synthetic fixture `stat_eclearing_like.json`, tests across parsers,
    events, prices, quality, serving, and `build_day`, and updated
    `etl/afir/README.md`, `etl/afir/tests/fixtures/README.md`, and
    `04_documents/data-model.md`.
  - Verified: `uv run pytest` (642 passed), `uv run ruff check .`, and
    `uv run black --check etl/afir/` all green.

## Next step

- `REVIEWER`: Review and merge
  [PR #139](https://github.com/FelixSchramm/charging-infrastructure-in-germany/pull/139)
  for issue **#134** into `agents/afir`, close issue **#134**, and update
  `HANDOVER.md`.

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
