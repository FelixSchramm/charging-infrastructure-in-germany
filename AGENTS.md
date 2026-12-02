# AGENTS.md

Compact project context for every coding agent (Claude Code, Codex, Antigravity). Keep this short and current. Coding rules: `CODING_RULES.md`.

## What this is
Streamlit dashboard visualizing Germany's public charging infrastructure
(BNetzA Ladesäulenregister + KBA EV stock). Live: https://ladeinfrastruktur-in-deutschland.streamlit.app/

## Stack & tooling
- Python >=3.12, package manager: **uv** (`uv sync`, `uv run …`). Venv: `.venv/`.
- Key deps: streamlit==1.54.0, pandas, geopandas, plotly, folium, pyarrow, boto3.

## Run
```bash
uv run --env-file .env streamlit run 01_app/app.py
```
`.env` holds the R2 credentials (see `etl/r2_storage.md`).

## Layout
- `01_app/app.py` — schlanker Entry-Point, orchestriert nur die Abschnitte.
- `01_app/config.py` — Seiteneinstellung, Farben, Konstanten.
- `01_app/data_loading.py` — Loader (mit `@st.cache_data`).
- `01_app/filters.py` — Seitenleisten-Filter + Anwendung auf die Daten.
- `01_app/sections/` — je ein Modul pro Abschnitt (header, kpis, timeseries,
  analyses, map_view, info).
- `etl/bnetza/update_data.py` — downloads BNetzA xlsx, writes the parquet to R2. Shared
  helpers (`add_ags`, `save_output`, paths) are imported by the script below.
- `etl/bnetza/update_data_official.py` — alternative source: BNetzA's official daily
  JSON API, same output schema. Run daily by `update_data_api.yml`.
  Explained in `etl/bnetza/update_data_official.md`.
- `etl/kba/update_kba_data.py` — updates the KBA EV-stock parquet in R2.
- `etl/r2_storage.py` — read/overwrite parquet objects in Cloudflare R2 with a
  plausibility check before every overwrite. Explained in `etl/r2_storage.md`.
  Shared by the BNetzA and KBA pipelines; `scripts/` only holds thin
  compatibility shims.
- `etl/afir/` — AFIR pipeline for the Mobilithek (collector, push receiver, DATEX II parsers,
  daily processing, serving upload), synthetic fixtures, field reports. Runs on the Raspberry Pi
  "hal", not in GitHub Actions. Package docs: `etl/afir/README.md`. Keep private runtime data
  outside the checkout.
- `etl/afir/deploy/` — Dockerfile, Compose file, `.env.example`, `subscriptions.example.json` and
  `RUNBOOK.md` for hal (services `afir-collector`, `afir-receiver`, `afir-daily`).
- `etl/obelis/process_obelis_ladevorgaenge.py` — aggregates manually downloaded OBELIS sessions.
- R2 object `bnetza/combined_ladestation_ladepunkt.parquet` — main data (~8 MB), data date
  as object metadata `datenstand`.
- R2 object `kba/kba_ev_bestand.parquet` — KBA EV stock.
- R2 objects `afir/afir_kreis_day.parquet`, `afir/afir_operator_day.parquet` — AFIR serving
  files (full history), overwritten daily by the `afir-daily` service on hal (#94).
- `02_data/02_meta_data/…/VG250_KRS.shp` — district shapefile for spatial join.

## Data pipeline (GitHub Actions)
- `.github/workflows/update_data_api.yml` — daily (07:20 UTC), official BNetzA
  API, overwrites the charging parquet in R2. Also re-enables all cron workflows
  so GitHub does not disable them after 60 days without commits.
- `.github/workflows/update_data.yml` — monthly (5th, 06:00 UTC), XLSX fallback,
  overwrites the same object.
- `.github/workflows/update_kba_data.yml` — yearly (May 5, 06:00 UTC), overwrites the KBA parquet.
- AFIR (not a workflow): the `afir-daily` Compose service on hal builds the daily values at
  03:30 Europe/Berlin and uploads the two serving files to R2 `afir/` (#94, credentials
  `AFIR_R2_*` in the private env file on hal, not the workflow secrets). Raw data and `curated/`
  stay on hal. See `etl/afir/deploy/RUNBOOK.md`.
- Data is **not** in the repo. Secrets `R2_*` in GitHub (read/write token) and
  Streamlit Cloud (read-only token).

## Conventions
- App reads parquet from R2 (`_read_r2_parquet` in `data_loading.py`); the shapefile
  stays in the repo and is read via a path relative to the repo root.
- `@st.cache_data(ttl=3600)` on the loaders — refreshes hourly.
- Commit messages / PRs: no AI-attribution lines.
- Lint/format: `uv run ruff check .` (scope: `etl/afir/` only, see `pyproject.toml`), format with `black`. Tests: `uv run pytest` (collects `tests/` and `etl/afir/tests/`).

## AFIR relay (epic #60)
The AFIR pipeline is built issue by issue by the external orchestrator
`~/code/agent-relay` on hal. It runs one fresh session per step (worker or
reviewer, `claude` -> `codex` -> `agy`) in its own git worktree. Integration
branch `agents/afir`, state in `HANDOVER.md` (YAML frontmatter is owned by the
relay prompt), archive in `docs/handovers/`. Work plan and order: epic #60.

**Where things go** (issue texts may still say otherwise in places; this wins):

| What | Path |
|---|---|
| Package docs (one section per module) | `etl/afir/README.md` |
| Collector (pull), CLI `python -m etl.afir.collector.main` | `etl/afir/collector/` |
| Push receiver (#96) | `etl/afir/receiver/` |
| DATEX II parsers (`parse_static.py`, `parse_dynamic.py`) | `etl/afir/parser/` |
| Daily processing (status, events, coverage, prices, output, daily, retention, publish, daily_runner) | `etl/afir/*.py` |
| Tests | `etl/afir/tests/test_*.py` |
| Synthetic fixtures | `etl/afir/tests/fixtures/` |
| Docker, Compose, `.env.example`, `subscriptions.example.json`, `RUNBOOK.md` | `etl/afir/deploy/` |
| Shared helpers to reuse, never copy | `etl/r2_storage.py`, `add_ags` in `etl/bnetza/update_data.py` |

**Read before the parser, state and matching issues (#65, #74-#77, #81, #86):**
`etl/afir/docs/afir-testbericht-2026-11-30.md` and
`etl/afir/docs/afir-enbw-datenfelder-2026-12-01.md`. Key live findings:
EVSE-ID often only in `idG` (Tesla, EnBW); Tesla tariffs sit on the station,
some time-dependent; EnBW prices are net (`taxIncluded = false`); EnBW's BNetzA
station id is the numeric `operatorIdBNetzA` on the station object; Tesla uses
`occupied` instead of `charging`; cursor is the ETag (several deltas share one
`Last-Modified` second); high-traffic dynamic offers need push (#96).

**Hard rules for relay sessions**
- Never read or list anything under `~/docker/afir/` (machine certificate,
  keys, subscription list, R2 keys) and never call the Mobilithek. Everything
  runs offline against fixtures and mocks; deploy and live tests are manual
  (label `manual`).
- Never commit real operator packages or subscription ids: the repo is public.
- Write Dockerfiles and Compose files, but do not build or run containers.
- Never touch `02_data/**` or `01_app/_data_version.py`.
- Only change what the current issue asks for. Open the PR right after the
  first push and do not leave it as draft at handover (the reviewer merges with
  `gh pr merge`).
