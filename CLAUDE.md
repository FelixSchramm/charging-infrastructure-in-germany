# CLAUDE.md

Compact project context for Claude Code. Keep this short and current.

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
- `etl/afir/` — Mobilithek pipeline, public templates, synthetic fixtures and field reports. Keep private runtime data outside the checkout.
- `etl/obelis/process_obelis_ladevorgaenge.py` — aggregates manually downloaded OBELIS sessions.
- R2 object `bnetza/combined_ladestation_ladepunkt.parquet` — main data (~8 MB), data date
  as object metadata `datenstand`.
- R2 object `kba/kba_ev_bestand.parquet` — KBA EV stock.
- `02_data/02_meta_data/…/VG250_KRS.shp` — district shapefile for spatial join.

## Data pipeline (GitHub Actions)
- `.github/workflows/update_data_api.yml` — daily (07:20 UTC), official BNetzA
  API, overwrites the charging parquet in R2. Also re-enables all cron workflows
  so GitHub does not disable them after 60 days without commits.
- `.github/workflows/update_data.yml` — monthly (5th, 06:00 UTC), XLSX fallback,
  overwrites the same object.
- `.github/workflows/update_kba_data.yml` — yearly (May 5, 06:00 UTC), overwrites the KBA parquet.
- Data is **not** in the repo. Secrets `R2_*` in GitHub (read/write token) and
  Streamlit Cloud (read-only token).

## Conventions
- App reads parquet from R2 (`_read_r2_parquet` in `data_loading.py`); the shapefile
  stays in the repo and is read via a path relative to the repo root.
- `@st.cache_data(ttl=3600)` on the loaders — refreshes hourly.
- Commit messages / PRs: no AI-attribution lines.
# AI Coding Instructions

## General Coding Standards
- Write code in English, as easy as possible and do not use emojis.
- Follow PEP 8 coding style for Python
- Variable and function names: use snake_case
- Use reStructuredText (reST) format for all Python docstrings.
- Format: Use `:param name: description` and `:return: description`.
- Python code needs to be formatted with `black`
- sql files needs to be formatted with `sqlfluff` using the "standard" style.
- sql is used with AWS Athena and Redshift, so ensure compatibility with these systems.


## Commit & Branching Conventions
- Use conventional commits (https://www.conventionalcommits.org/)
- Branch names must include Jira ticket numbers: Format "NLL-XXX-description"
- Always work with feature branches
- Pull requests must include:
  * Description with data source, background, request/results links
  * Complexity level
  * Priority/Urgency

## Documentation Requirements
- Every code needs a Markdown file
- Every function needs a docstring
- Inline comments: Focus on WHY, not WHAT

## Plans
- Implementierungs-/Ausführpläne werden **immer** im Ordner `plans/` abgelegt.
- `plans/` ist **nicht** in `.gitignore` und wird ins Repo committet (nicht nur lokal).
- Dateiname-Format: `YYYY-MM-DD_name.md` (aktuelles Datum + kurzer Slug),
  z. B. `2026-06-25_api-anbindung.md`.
- Vollständig umgesetzte Pläne wandern nach `plans/umgesetzt/` (mit kurzem
  Status-Header oben im Dokument); offene und nur teilweise umgesetzte Pläne
  bleiben direkt in `plans/`.

# Behavioral Guidelines

Behavioral guidelines to reduce common LLM coding mistakes. Also maintained
globally in `~/.claude/CLAUDE.md` (applies to all projects); duplicated here
for visibility when working in this repo.

**Tradeoff:** These guidelines bias toward caution over speed. For trivial tasks, use judgment.

## 1. Think Before Coding

**Don't assume. Don't hide confusion. Surface tradeoffs.**

Before implementing:
- State your assumptions explicitly. If uncertain, ask.
- If multiple interpretations exist, present them - don't pick silently.
- If a simpler approach exists, say so. Push back when warranted.
- If something is unclear, stop. Name what's confusing. Ask.

## 2. Simplicity First

**Minimum code that solves the problem. Nothing speculative.**

- No features beyond what was asked.
- No abstractions for single-use code.
- No "flexibility" or "configurability" that wasn't requested.
- No error handling for impossible scenarios.
- If you write 200 lines and it could be 50, rewrite it.

Ask yourself: "Would a senior engineer say this is overcomplicated?" If yes, simplify.

## 3. Surgical Changes

**Touch only what you must. Clean up only your own mess.**

When editing existing code:
- Don't "improve" adjacent code, comments, or formatting.
- Don't refactor things that aren't broken.
- Match existing style, even if you'd do it differently.
- If you notice unrelated dead code, mention it - don't delete it.

When your changes create orphans:
- Remove imports/variables/functions that YOUR changes made unused.
- Don't remove pre-existing dead code unless asked.

The test: Every changed line should trace directly to the user's request.

## 4. Goal-Driven Execution

**Define success criteria. Loop until verified.**

Transform tasks into verifiable goals:
- "Add validation" → "Write tests for invalid inputs, then make them pass"
- "Fix the bug" → "Write a test that reproduces it, then make it pass"
- "Refactor X" → "Ensure tests pass before and after"

For multi-step tasks, state a brief plan:
```
1. [Step] → verify: [check]
2. [Step] → verify: [check]
3. [Step] → verify: [check]
```

Strong success criteria let you loop independently. Weak criteria ("make it work") require constant clarification.

---

**These guidelines are working if:** fewer unnecessary changes in diffs, fewer rewrites due to overcomplication, and clarifying questions come before implementation rather than after mistakes.

