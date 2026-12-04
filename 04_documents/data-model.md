# Data model

Per-dataset catalogue: source, cadence, write pattern, partitioning. This is the document that
prevents the 5 GB session dataset from being rewritten every night.

Fill in the `TODO` fields once the measurement run (`measure_sources.yml`) has produced real
numbers.

Rollout progress per dataset (raw/curated/serving) is tracked in
[architecture-status.md](architecture-status.md), Phase 2 — update it there once a dataset's
pipeline is live.

## Conventions

- **Format:** parquet, ZSTD compression, dictionary encoding for low-cardinality strings.
- **Target file size:** 128-256 MB per file. Many small files multiply HTTP requests and
  defeat DuckDB's range-request efficiency.
- **Partitioning:** Hive style (`key=value/`), chosen to match the dashboard's dominant filter.
- **Naming:** `snake_case`, English column names, ISO-8601 dates, `AGS` as the join key for
  everything spatial.
- **Timezone:** all timestamps stored as UTC; converted for display only.
- **Idempotency:** writes replace a whole partition, never append rows into an existing file.

## Datasets

### `charging_points` — BNetzA charging point register

| | |
| --- | --- |
| Source | BNetzA public REST API (spec received by e-mail). Previously: XLSX scraped from the BNetzA download page (~26 MB) |
| Cadence | daily |
| Write pattern | **full replace** |
| Partitioning | `snapshot_date=YYYY-MM-DD` (keep a rolling window; the app reads the latest) |
| Size | ~10-20 MB parquet expected — TODO: measure |
| Records | order of 100,000 charging facilities — TODO: confirm |
| Notes | Nested response (station → charging point → connector type); flatten to one row per charging point, as the current pipeline already does. AGS assigned via spatial join with VG250. |

### `sessions` — charging sessions (*Ladevorgänge*)

| | |
| --- | --- |
| Source | TODO |
| Cadence | TODO — daily delta expected |
| Write pattern | **append-only** — never rewrite history |
| Partitioning | `year=YYYY/month=MM` |
| Size | ~5 GB raw; TODO: measure slim-layer size after column selection |
| Notes | **The critical dataset.** Keep only the columns the dashboard needs — typically timestamp, duration, energy, charging-point ID, power — out of a much wider source. If the source revises past data, rewrite the affected month completely; parquet has no UPDATE. Blocked on OQ-2 (is the source archive complete or rolling?). |

### `truck_charging` — truck charging infrastructure

| | |
| --- | --- |
| Source | TODO |
| Cadence | TODO |
| Write pattern | full replace |
| Partitioning | `snapshot_date=YYYY-MM-DD` |
| Size | small |

### `weather` — DWD weather data

| | |
| --- | --- |
| Source | DWD Open Data |
| Cadence | daily |
| Write pattern | append-only |
| Partitioning | `year=YYYY/month=MM` |
| Notes | The only dataset that grows without bound. Curate to the resolution the dashboard actually shows (e.g. daily means per district, not hourly values per station) — decide this before the first import, not after. |

### `municipalities` — AGS, districts, geometries

| | |
| --- | --- |
| Source | BKG VG250 (`VG250_KRS.shp`), currently in `02_data/02_meta_data/` |
| Cadence | on territorial change (roughly yearly) |
| Write pattern | slowly changing dimension |
| Partitioning | `valid_from=YYYY-MM-DD` |
| Notes | **Second hidden memory risk after the sessions.** Unsimplified geometries expand to a multiple of their file size in a GeoDataFrame. Store simplified geometries (topology-preserving, e.g. mapshaper/topojson) as a separate serving file, split from the attribute data. |

### `ev_stock` — KBA electric vehicle stock

| | |
| --- | --- |
| Source | Kraftfahrt-Bundesamt |
| Cadence | monthly |
| Write pattern | append-only by reporting month |
| Partitioning | none needed (~14 KB) |
| Notes | Different cadence from the BNetzA data — belongs in its own workflow, not the daily one. Join key: AGS. |

### AFIR datasets (Mobilithek, processed on hal)

AFIR dynamic and static data are fetched and processed on the Raspberry Pi 5 "hal", not in
GitHub Actions (see [ADR 0001, "Deviation: AFIR on the Raspberry Pi"](adr/0001-data-storage-and-query-layer.md#deviation-afir-on-the-raspberry-pi)).
`raw/`, `curated/` and `state/` stay on hal; only the serving files go to R2. The day boundary
for all daily AFIR values is **Europe/Berlin**; timestamps inside the files stay UTC.

#### `afir_events` — status and price changes

| | |
| --- | --- |
| Source | Mobilithek DATEX II v3 dynamic offers (snapshots + deltas), joined with `afir_sites` |
| Cadence | daily (one run per Berlin day) |
| Write pattern | **append-only** — one file `events_YYYY-MM-DD.parquet` per Berlin day inside the month partition; a re-run replaces that day's file (written via `.staging/`, then `os.replace`) |
| Partitioning | `year=YYYY/month=MM` |
| Location | `curated/afir_events/` on hal |
| Size | TODO: measure (#92) |
| Notes | One row per real change of status class or price field per charging point (`evse_id`, `refill_point_idg`, `offer_id`, `ts`, `status_class`, `raw_status`, prices, `currency`, `tax_rate_assumed`, `source` = `snapshot|delta|gap`). Built from the state model below. |

#### `afir_daily` — one row per charging point and day

| | |
| --- | --- |
| Source | `afir_events` plus the carry-in state of the previous day |
| Cadence | daily |
| Write pattern | full replace of the day's partition |
| Partitioning | `date=YYYY-MM-DD` (Berlin day) |
| Location | `curated/afir_daily/` on hal |
| Size | TODO: measure (#92) |
| Notes | Schema (from #82, extended in #134): `date`, `evse_id`, `offer_id`, `occupied_min`, `available_min`, `out_of_order_min`, `unknown_min`, `coverage_pct`, `utilization_pct`, `utilization_0622_pct`, `occupancy_count`, `price_kwh_min`, `price_kwh_max`, `price_kwh_time_weighted`, `price_minute`, `price_session`, `currency`, `price_change_count`, `tax_rate_assumed` (`bool`, `True` if any active price during the day used the country VAT fallback for a net price without `taxRate`). |

#### `afir_sites` — static master data

| | |
| --- | --- |
| Source | Mobilithek DATEX II v3 static offers |
| Cadence | daily snapshot (static offers change rarely; conditional GET returns 304 otherwise) |
| Write pattern | full replace per snapshot |
| Partitioning | `snapshot_date=YYYY-MM-DD` |
| Location | `curated/afir_sites/` on hal |
| Size | TODO: measure (#92) |
| Notes | Maps the internal charging point UUID (`refill_point_idg`) to the normalized `evse_id` (`CC*OOO*E<rest>`, uppercase, with `evse_id_source` tracking `evse_id`, `untyped_external_id`, or `idg`) and the BNetzA station id (`stationIdBNetzA`, or the numeric `operatorIdBNetzA` on the station object). Without it the dynamic data cannot be evaluated: deltas only reference the UUID. Columns: the 16 parser columns (`offer_id`, `table_idg`, `site_idg`, `station_idg`, `refill_point_idg`, `refill_point_version`, `evse_id`, `evse_id_source`, `station_id_bnetza`, `operator_id`, `latitude`, `longitude`, `postcode`, `max_power_kw`, `connector_types`, `last_updated`) plus the enrichment from #86: `ags`, `kreis`, `bundesland` (spatial join with VG250) and `bnetza_ladestation_id`, `bnetza_ladepunkt_id`, `match_method` (`station_id`, `coords`, `none`), `match_distance_m` (link to the BNetzA register; empty while the register is not readable on hal). |

#### `afir_quality` — data quality per offer and day

| | |
| --- | --- |
| Source | `afir_daily`, end state, `afir_sites` and the fetch log of the day |
| Cadence | daily |
| Write pattern | full replace of the day's partition |
| Partitioning | `date=YYYY-MM-DD` (Berlin day) |
| Location | `curated/afir_quality/` on hal, **not uploaded to R2** |
| Size | TODO: measure (#92) |
| Notes | One row per dynamic offer (#89): `date`, `offer_id`, `evse_count`, `mean_coverage_pct`, `unknown_pct`, `event_count`, `points_without_price`, `skipped_price_count`, `skipped_price_types` (JSON object mapping skipped unsupported `priceType` to count across linked static and dynamic packages, or `NULL` when zero, #134), `status_without_master`, `points_without_evse_id`, `evse_id_fallback_pct`, `station_id_bnetza_pct`, `planned_points`, `removed_points`, `snapshot_count`, `delta_count`, `snapshots_without_container`, `limit_unavailable_pct`, `minutes_since_data`. Shows which operators deliver usable data; the five worst offers by coverage are also logged. |

#### AFIR serving files in R2

`serving/afir_kreis_day.parquet` (per `date`, `ags`, power class) and
`serving/afir_operator_day.parquet` (per `date`, `operator_id`) hold the full history, are
recomputed daily and uploaded as a whole to the R2 objects `afir/afir_kreis_day.parquet` and
`afir/afir_operator_day.parquet`. Size: TODO: measure (#92); a few MB per year expected.

- `afir_kreis_day` columns: `date`, `ags`, `max_power_class` (`AC`, `DC`, `HPC`), `evse_count`,
  `utilization_pct`, `utilization_0622_pct`, `occupancy_count`, `median_price_kwh`,
  `mean_coverage_pct`.
- `afir_operator_day` columns: `date`, `operator_id`, `evse_count`, `utilization_pct`,
  `out_of_order_pct`, `median_price_kwh`, `mean_coverage_pct`.
- Only charging points with `coverage_pct >= 80` enter utilization and median price; the
  link to `afir_sites` runs over `evse_id` and the latest snapshot on or before the day.
- Before every upload the new file is checked against the R2 object: it must not be empty and
  must not contain fewer days or fewer districts/operators than the old one (`publish.py`).

#### State model: snapshot + deltas

The dynamic offers deliver a full snapshot (at the latest after 3,500 deltas or 6 hours) and in
between only deltas with the changed charging points. The Mobilithek buffers the packages in
arrival order; a new snapshot clears the buffer, and expired packages cannot be fetched again
(Mobilithek profile, chapter 2.2; Technische Schnittstellenbeschreibung 1.3.2, chapters 4.3 and
4.8). The status of a charging point is therefore only known by carrying the last state forward:

- A **snapshot** sets the state of every contained charging point and marks the chain valid.
- A **delta** changes only the contained charging points; all others keep their last state.
- Each day starts from the end state of the previous day (`state/afir_state/`).
- After a **gap** (collector outage, restart, lost packages) every charging point of the offer is
  `unknown` until the next snapshot. Unknown minutes reduce `coverage_pct` instead of being
  guessed.
- Packages are processed in arrival order, not sorted by timestamp.

#### Paths under `AFIR_DATA_DIR` (on hal)

| Path | Content |
| --- | --- |
| `raw/afir/{dyn\|stat}/offer_id=<id>/date=<UTC>/<HH>Z.jsonl.gz` | packages exactly as received, one line per package, hourly files by UTC |
| `raw/afir/fetchlog/date=<UTC>/<HH>Z.jsonl` | one line per collector pass (per offer: outcome, HTTP status, `Last-Modified`, package and byte counts, cursor reset) and one heartbeat per minute of the push receiver |
| `curated/afir_events/year=YYYY/month=MM/events_YYYY-MM-DD.parquet` | `afir_events` |
| `curated/afir_daily/date=YYYY-MM-DD/` | `afir_daily` |
| `curated/afir_sites/snapshot_date=YYYY-MM-DD/` | `afir_sites` |
| `curated/afir_quality/date=YYYY-MM-DD/` | `afir_quality` |
| `serving/afir_kreis_day.parquet`, `serving/afir_operator_day.parquet` | files uploaded to R2 |
| `state/cursor.json` | fetch cursor (ETag) per subscription |
| `state/afir_state/date=YYYY-MM-DD/state.parquet` | end state per charging point as carry-in for the next day |
| `state/last_built_day` | last Berlin day built without a gap (`YYYY-MM-DD`); the daily service resumes after it and the raw retention never deletes raw data of unbuilt days |
| `.staging/` | temporary write area on the same filesystem; outputs are built here and moved into place atomically |

Raw data are kept for `AFIR_RAW_RETENTION_DAYS` (default 14) and only after the day is built;
`curated/`, `serving/` and `state/` are never deleted automatically. Raw size per day: TODO:
measure (#92); the planning value is about 0.2 GB per day.

## Serving artefacts

Derived from `curated/`, rebuilt on every ingest run.

| File | Content | Target size |
| --- | --- | --- |
| `kpi_municipality_month.parquet` | charging points, power, sessions, energy, EV stock per AGS and month | 10-30 MB |
| `geometries_simplified.parquet` | simplified district/municipality geometries, keyed by AGS | TODO |

Roughly 11,000 municipalities x 60 months x a handful of measures is a few hundred thousand
rows — comfortably inside the app's memory budget.

## Cadence summary

Three different update frequencies converge here. Splitting them into separate workflows avoids
pulling unchanged sources every night:

| Workflow | Datasets | Schedule |
| --- | --- | --- |
| `update_daily` | charging points, sessions, weather | daily |
| `update_monthly` | EV stock (KBA) | monthly |
| `update_reference` | municipalities / geometries | manual / on change |
| AFIR daily service on hal (Docker Compose, no workflow) | `afir_events`, `afir_daily`, `afir_sites`, `afir_quality`, AFIR serving files | continuous fetch, daily processing at 03:30 Europe/Berlin |
