# Public Charging Infrastructure in Germany: Data Analysis & Dashboard

This project is an interactive dashboard application that visualizes the current state of public charging infrastructure in Germany. It was developed as a take-home task for a data analyst position at NOW GmbH.

🔗 **Link to the live application:** [https://ladeinfrastruktur-in-deutschland.streamlit.app/](https://ladeinfrastruktur-in-deutschland.streamlit.app/)

## Data Used

This project utilizes three main datasets:

1.  **Charging Infrastructure Data:** The Federal Network Agency's (BNetzA) public charging station register (*Ladesäulenregister*). The automated pipeline downloads the current XLSX directly from the [BNetzA download page](https://www.bundesnetzagentur.de/DE/Fachthemen/ElektrizitaetundGas/E-Mobilitaet/DownloadundKontakt.html) and transforms it into one row per charging point (coordinates, operator, address, charging power, connector types). The original take-home version used the `ladestationFactTable.csv` / `ladepunktFactTable.csv` exports from the Mobilithek platform ([offer 842113170303512576](https://mobilithek.info/offers/842113170303512576)), which are still kept in `02_data/01_original_data/`.

2.  **EV Stock Data (KBA):** Electric-vehicle stock figures from the Federal Motor Transport Authority (Kraftfahrt-Bundesamt, KBA), used to relate charging infrastructure to the number of registered EVs.

3.  **Geospatial Data:** A Shapefile (`VG250_KRS.shp`) from the Federal Agency for Cartography and Geodesy (BKG). This data was used to visualize the German district boundaries and spatially join the charging infrastructure data for a map-based analysis.

## What Was Done

1.  **Data Integration:** The provided CSV files were processed and merged using Python and Pandas, joining them on a common `ladestation_id`.
2.  **Geospatial Join:** The aggregated charging infrastructure data was joined with the district boundary data to enable a visual representation of charging station density on a map.
3.  **Dashboard Development:** An interactive dashboard was built using Streamlit and Plotly. It allows users to visualize the charging infrastructure at the district level and apply filters (e.g., by state or charging type).

## Project Structure

The project follows a clear and professional folder structure for organization and reproducibility:
```
├── 01_app/
│   ├── app.py                     # Entry point (orchestrates the sections)
│   ├── config.py                  # Page config, colours, constants
│   ├── data_loading.py            # Cached data loaders
│   ├── filters.py                 # Sidebar filters + application
│   └── sections/                  # One module per dashboard section
├── 02_data/
│   ├── 01_original_data/          # Original take-home CSVs from the charging register
│   │   ├── ladestationFactTable.csv
│   │   └── ladepunktFactTable.csv
│   ├── 02_meta_data/              # Geospatial data and other metadata (VG250_KRS Shapefile)
│   └── 03_computed_data/          # Local scratch only; the app reads from Cloudflare R2
│       ├── combined_ladestation_ladepunkt.parquet
│       └── kba_ev_bestand.parquet
├── etl/
│   ├── afir/                     # Mobilithek pipeline and provider field reports
│   ├── bnetza/                   # Daily API, monthly XLSX and source measurement
│   ├── kba/                      # EV-stock pipeline
│   ├── obelis/                   # Charging-session aggregation
│   └── r2_storage.py             # Shared R2 read/overwrite helper
├── scripts/                       # Compatibility entry points for existing commands
├── 03_notebooks/                  # Optional: For initial data analysis and prototyping
├── 04_documents/                  # Optional: For documentation or reports
├── .github/workflows/             # GitHub Actions data-update pipelines
├── .gitignore                     # Git configuration to ignore unwanted files
├── README.md                      # This file
├── pyproject.toml                 # Project metadata and dependencies (managed by uv)
├── uv.lock                        # Locked dependency versions
└── .streamlit/
    └── config.toml                # Streamlit configuration for app layout
```

## Automated Data Pipeline

| Source | Entry point | Schedule |
| --- | --- | --- |
| BNetzA charging register (JSON API) | [`etl/bnetza/update_data_official.py`](etl/bnetza/update_data_official.py) | [Daily at 07:20 UTC](.github/workflows/update_data_api.yml) |
| BNetzA charging register (XLSX fallback) | [`etl/bnetza/update_data.py`](etl/bnetza/update_data.py) | [5th of each month at 06:00 UTC](.github/workflows/update_data.yml) |
| KBA EV stock | [`etl/kba/update_kba_data.py`](etl/kba/update_kba_data.py) | [5 May at 06:00 UTC](.github/workflows/update_kba_data.yml) |
| OBELIS charging sessions | [`etl/obelis/process_obelis_ladevorgaenge.py`](etl/obelis/process_obelis_ladevorgaenge.py) | Local run after placing the download in `02_data/01_original_data/` |

The [AFIR pipeline](etl/afir/README.md) fetches and processes the Mobilithek data on a Raspberry Pi. Its field reports, public deployment templates and [runbook](etl/afir/deploy/RUNBOOK.md) live alongside the source.

Both BNetzA pipelines assign district codes (AGS) via the VG250 shapefile and
overwrite `bnetza/combined_ladestation_ladepunkt.parquet` in the Cloudflare R2 bucket `charging-infrastructure`, with
the data date as object metadata. KBA overwrites `kba/kba_ev_bestand.parquet` there. `afir/` is where the AFIR pipeline on the Raspberry Pi uploads its two serving files (`afir_kreis_day.parquet`, `afir_operator_day.parquet`) once a day (epic #60).
An upload only happens if the new data passes the plausibility checks (see
[`etl/r2_storage.md`](etl/r2_storage.md)).

The scheduled workflows can also be started in **GitHub Actions → Run workflow**.
To run a pipeline locally, use `uv run python <entry-point>` from the repository
root. The [Measure source workflow](.github/workflows/measure_source.yml) profiles
a source on demand.

## Where the data lives

The parquet files are **not** stored in Git. The ETL scripts overwrite them in a
**Cloudflare R2** bucket under fixed object names, and the dashboard reads them from there
(`boto3`, cached for one hour). Nothing accumulates: each upload replaces the previous file,
and an upload only happens after the plausibility checks pass, so a broken run never replaces
good data. Details, credentials and the overwrite concept: [`etl/r2_storage.md`](etl/r2_storage.md).

Because the workflows no longer commit, the daily workflow re-enables the scheduled workflows
via the GitHub API, so GitHub does not disable them after 60 days without repository activity.

The longer-term target (layered `raw/` → `curated/` → `serving/`, DuckDB drill-down) is in
[`ARCHITECTURE.md`](ARCHITECTURE.md) and
[`04_documents/adr/0001-data-storage-and-query-layer.md`](04_documents/adr/0001-data-storage-and-query-layer.md).

## How to Run the Project

This project uses [**uv**](https://docs.astral.sh/uv/) for dependency management (Python >= 3.12). To run the dashboard locally:

1.  **Clone the repository:**
    `git clone https://github.com/YourUsername/Charging_Infrastructure_in_Germany.git`
    `cd Charging_Infrastructure_in_Germany`

2.  **Install dependencies** (uv creates the `.venv/` automatically from `pyproject.toml` / `uv.lock`):
    `uv sync`

3.  **Add R2 credentials:** create a `.env` with `R2_ENDPOINT`, `R2_BUCKET`, `R2_ACCESS_KEY_ID`
    and `R2_SECRET_ACCESS_KEY` (see [`etl/r2_storage.md`](etl/r2_storage.md)).

4.  **Start the dashboard:**
    `uv run --env-file .env streamlit run 01_app/app.py`
