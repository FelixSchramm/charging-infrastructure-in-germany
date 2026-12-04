---
next_role: REVIEWER
current_issue: 133
current_pr: 138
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

- Issue **#133** implemented in PR **#138** on branch
  `issue-133-evse-id-without-type` (head `67fc255`).
  - `parse_static` falls back to `externalIdentifier` entries without
    `typeOfIdentifier` matching ISO 15118 / eMI3
    (`^[A-Z]{2}\*?[A-Z0-9]{3}\*?E[A-Z0-9*]{1,31}$`, case-insensitive),
    rejecting entries with any other set `typeOfIdentifier`.
  - Added `normalize_evse_id()` (normal form `CC*OOO*E<rest>`, uppercase),
    `evse_id_source` in `POINT_COLUMNS` / `SITES_SCHEMA` (with backfill for
    pre-#133 `afir_sites` snapshots in `build_day`), and star-insensitive
    EVSE matching in `sites.py`.
  - Added `evse_id_fallback_pct` to `QUALITY_SCHEMA` and `build_quality()`
    in `etl/afir/quality.py`.
  - Added synthetic fixture `etl/afir/tests/fixtures/stat_gls_like.json`,
    unit/end-to-end tests, and updated `etl/afir/README.md`,
    `etl/afir/tests/fixtures/README.md`, and `04_documents/data-model.md`.
  - Verification: 616 tests (`uv run pytest`), `uv run ruff check .`, and
    `uv run black --check etl/afir/` all passed on `67fc255`.
  [PR #138](https://github.com/FelixSchramm/charging-infrastructure-in-germany/pull/138)

## Next step

- `REVIEWER`: Review PR **#138** for issue **#133** against `agents/afir`,
  merge if approved, close issue **#133**, and hand over issue **#134** to
  `WORKER`.
  [PR #138](https://github.com/FelixSchramm/charging-infrastructure-in-germany/pull/138) ·
  [Issue #133](https://github.com/FelixSchramm/charging-infrastructure-in-germany/issues/133)

## Open questions / decisions taken

- **EVSE-ID normal form (#133):** Chosen canonical eMI3 form
  `CC*OOO*E<rest>` (uppercase, inserting `*` after country code and
  3-character operator ID while preserving any `*` inside `<rest>`, e.g.
  `DEXXXE0000001` -> `DE*XXX*E0000001`, `DE*SYA*E1001*1` unchanged) so
  existing `afir_sites`, `afir_daily`, and `afir_state` partitions on `hal`
  stay backwards-compatible. Point-level BNetzA matching in `sites.py`
  compares EVSE-IDs with `*` stripped so internal `*` differences also
  match.
- **`evse_id_fallback_pct` scope (#133):** Counts the share (0–100%) of
  resolved EVSE-IDs per dynamic offer originating from the untyped
  `externalIdentifier` fallback (`evse_id_source == "untyped_external_id"`),
  excluding pre-existing `idG` matches (Tesla/EnBW); returns `None` when no
  EVSE-IDs or provenance metadata are present.

## Known pitfalls

- Never force-push `agents/afir`.
- Issue PRs target `agents/afir`, not the default branch; the reviewer closes issues manually after merging.
