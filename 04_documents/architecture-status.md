# Architecture rollout status

Tracks implementation progress of the target architecture described in
[ARCHITECTURE.md](../ARCHITECTURE.md) and decided in
[ADR 0001](adr/0001-data-storage-and-query-layer.md). This is the single place to check
"how far are we" — and the single place to update when a step lands.

**Update this file whenever a step below is completed.** That is what keeps it authoritative.
Don't duplicate research results here — link to [open-questions.md](open-questions.md) instead.

- **Last updated:** 2026-12-02
- **Overall status:** Interim step — parquet files moved from Git to R2 (flat object keys,
  overwrite on every run, see `etl/r2_storage.md`). The layered model is not started for the
  GitHub-Actions datasets. The AFIR pipeline is the exception: code complete on hal, but not yet
  running live (see [AFIR pipeline](#afir-pipeline-epic-60)).

## Definition of done

The architecture counts as implemented when all of these hold:

- [ ] Every dataset in [data-model.md](data-model.md) is written through the
      `raw/` → `curated/` → `serving/` pipeline on Cloudflare R2.
- [ ] The app loads `serving/` fully (fast path) and queries `curated/` via DuckDB httpfs for
      drill-down (slow path) — no dataset below is read from a parquet file committed to Git
      anymore.
- [ ] `02_data/manifest.json` drives the Streamlit redeploy and the `@st.cache_data` key.
- [ ] ADR 0001 status changed from "Proposed" to "Accepted".
- [ ] The "Status: target state, not yet implemented" line in ARCHITECTURE.md is removed.
- [ ] README.md's data-pipeline section reflects the new pipeline (OQ-6).

## Phase 0 — Blocking research

Detail, "done when" criteria and labels live in [open-questions.md](open-questions.md) — update
status there, mirror the checkbox here.

- [ ] OQ-1 — measure BNetzA REST API response size/shape
- [ ] OQ-2 — charging-session archive: complete or rolling?
- [ ] OQ-3 — DuckDB httpfs verified against R2
- [ ] OQ-4 — Polars vs. DuckDB for the transform step
- [ ] OQ-5 — Cloudflare account + payment method

## Phase 1 — Infrastructure

- [ ] R2 bucket created
- [ ] Write token issued, stored as GitHub Actions secret
- [ ] Read-only token issued, stored as Streamlit secret
- [ ] Billing alert configured (OQ-5)

## Phase 2 — Ingest pipeline, per dataset

A row counts as done once `raw/`, `curated/` and `serving/` are all written for that dataset and
the write pattern matches [data-model.md](data-model.md).

| Dataset | raw/ | curated/ | serving/ | Notes |
| --- | --- | --- | --- | --- |
| `charging_points` | [ ] | [ ] | [ ] | daily BNetzA API fetch live since 2026-08; since 2026-11-30 one flat R2 object instead of Git (not yet `serving/`) |
| `sessions` | [ ] | [ ] | [ ] | blocked on OQ-2 |
| `truck_charging` | [ ] | [ ] | [ ] | |
| `weather` | [ ] | [ ] | [ ] | |
| `municipalities` | [ ] | [ ] | [ ] | |
| `ev_stock` | [ ] | [ ] | [ ] | since 2026-11-30 one flat R2 object instead of Git |
| `afir` | [ ] | [ ] | [ ] | on hal, not R2: `raw/` and `curated/` stay local, only serving files go to R2 `afir/` ([ADR deviation](adr/0001-data-storage-and-query-layer.md#deviation-afir-on-the-raspberry-pi)); code for all three layers is merged (epic #60, offline tests only), boxes stay open until the first live day is verified (#91, #92) |

## AFIR pipeline (epic #60)

Status of the pipeline on the Raspberry Pi "hal" (see [data-model.md](data-model.md) for the
datasets and `etl/afir/README.md` for the modules). The relay built and tested everything
offline against synthetic fixtures; the remaining steps need hal, the Mobilithek or R2 and are
done by hand (label `manual`).

- [x] Collector (pull), push receiver, DATEX II parsers, status classes, coverage, events,
      daily values, prices, sites, quality report, serving files, upload to R2, raw
      retention, daily service and runbook — merged on `agents/afir` (issues #64-#90, #94, #96)
- [ ] Collector and daily service deployed on hal, first live test (#91)
- [ ] Public HTTPS address for push and push test with one dynamic subscription (#95)
- [ ] First daily aggregation checked, real sizes entered in [data-model.md](data-model.md) (#92)
- [ ] 14 days of gap-free `curated/afir_daily/` on hal, backup of `curated/` and `state/`
      restored once (epic #60, definition of done)
- [ ] Dashboard section reading the `afir/` objects from R2 — no issue yet; the app does not
      read them today

## Phase 3 — App changes

- [ ] App reads `serving/` from R2 (fast path)
- [ ] DuckDB httpfs slow path wired up for drill-down queries against `curated/`
- [ ] `@st.cache_data` keyed on manifest hash instead of TTL only
- [ ] Manifest commit triggers redeploy, verified end-to-end

## Phase 4 — Cutover & decommission

- [ ] Decision recorded: keep, freeze, or remove `etl/bnetza/update_data.py` /
      `etl/kba/update_kba_data.py` (the parquet-in-Git path)
- [ ] `.github/workflows/update_data.yml` / `update_kba_data.yml` updated or retired
- [ ] README.md data section rewritten (OQ-6)
- [ ] CLAUDE.md paths/conventions updated to match

## Phase 5 — Verification

- [ ] Idempotency verified: re-running the same day's ingest does not duplicate partitions
- [ ] Streamlit memory usage checked against the ~1 GB budget
- [ ] One month of R2 usage observed and compared against free-tier limits (OQ-8)

## Related, separate workstream

[plans/umgesetzt/2026-06-26_offizielle-api-implementierung.md](../plans/umgesetzt/2026-06-26_offizielle-api-implementierung.md)
integrates the daily BNetzA REST API but still writes to the *existing* parquet-in-Git pipeline,
not to R2. It went live in 2026-08 (`etl/bnetza/update_data_official.py`, daily cron in
`.github/workflows/update_data_api.yml`) and now provides the `fetch` step feeding the
`charging_points` row in Phase 2 above. The `raw/`/`curated/`/`serving/` boxes there stay
unchecked: they track the R2 write pattern from [data-model.md](data-model.md), which this
pipeline does not yet implement.
