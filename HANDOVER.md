---
next_role: REVIEWER
current_issue: 67
current_pr: 104
integration_branch: agents/afir
issues: [64, 65, 66, 67, 68, 69, 70, 71, 72, 96, 73, 75, 74, 76, 78, 77, 79, 80, 81, 82, 83, 84, 85, 86, 87, 94, 88, 89, 90]
---

# HANDOVER

Living handover document for the autonomous multi-CLI relay (`claude -> codex -> agy`).
Updated after every completed Worker and Reviewer session.

## Done

- #64 docs(afir): AFIR datasets, state model, paths, ADR deviation — PR #101 merged into `agents/afir`, issue closed.
- #65 test(afir): synthetic DATEX II v3 fixtures — PR #102 merged into `agents/afir`, issue closed.
- #66 feat(afir): collector scaffold (`collector/main.py`, Dockerfile, Compose, smoke test) — PR #103 merged into `agents/afir`, issue closed. Reviewer fixes: subprocess smoke test now runs from the repo root (`cwd=REPO_ROOT`), redundant root-handler check removed, README keeps the env file outside the checkout (`--env-file`).

## In progress

- #67 feat(afir): collector config and subscription list loader — PR #104 (`issue-67-collector-config` -> `agents/afir`) is ready for review. `uv run pytest` (76 passed), `ruff` and `black --check` are green.

## Next step

- `REVIEWER`: review and merge PR #104 (#67) into `agents/afir` with `gh pr merge`, close issue #67, then hand over to `WORKER` for #68. Check in the review: `etl/afir/collector/config.py` (`load_config`, `load_subscriptions`), the small `main.py` change (delegation to `load_config`, exit code 2 on `ConfigError`), the README section and `deploy/subscriptions.example.json`.

## Open questions / decisions taken

- #64: serving file names follow the issues (`afir_kreis_day`, `afir_operator_day`), not the German names in the test report section 2.2. `afir_events` re-runs rewrite the affected month partition (data-model idempotency rule).
- #65: "Je eine gzip-Variante" is read as one `.gz` for `dyn_snapshot.json` and one for `stat_small.json`. Four extra files (`stat_/dyn_tesla_like.json`, `stat_/dyn_enbw_like.json`) implement the issue's "Live-Befund" section; they are listed in the fixtures README. All fixtures were validated once against the official profile JSON schemas (0 errors, schemas not committed). `dyn_sequence/00_snapshot.json` is byte-identical to `dyn_snapshot.json` (the test enforces it). The README lists the unconfirmed assumptions (`snapshotPush`/`deltaPush` not modelled, time zone of price windows, `aegiRefillPointStatus` only for EnBW-like).
- #66: `etl/afir/deploy/.env.example` already contained all required Mobilithek and R2 (#94) variables without secrets and was left untouched. Added `etl/afir/deploy/Dockerfile.dockerignore` so the build context excludes `.venv`, `02_data`, tests, and any local `.env`/secret files. Set `afir-collector` limits to `1.0` CPU / `512M` RAM and `json-file` log rotation (`5 x 10m`), using UID `1000` (`afir`) for host bind-mount compatibility on Raspberry Pi OS. Review notes for later (not blocking): the image installs all dashboard dependencies (a dedicated dependency group could shrink it, #88/#91); `ghcr.io/astral-sh/uv:latest` is unpinned (pin at deploy, #91). `docker-compose.yml` passes `environment:` with `${VAR:-default}` instead of hardcoding `env_file: .env`, so both `etl/afir/deploy/.env` and external `--env-file` work; `afir-collector` does not mount/receive `AFIR_R2_*` credentials (reserved for `afir-daily` in #88/#94).
- #67: `subscription_id` is stored as a digit string (`101` and `"101"` are duplicates) and is left out of error messages. Unknown keys in an entry are rejected so a typo like `mdoe` cannot silently mean `pull`. The top-level file format is a plain JSON array. `operator` is free text, so #69 must sanitize it if it becomes part of a path. `load_config` is the single reader of `AFIR_*` collector variables; `main.resolve_data_dir` delegates to it and `main` exits with code 2 on a `ConfigError`. `main` does not load the subscription list yet, that is wired into the polling loop in #72. `AFIR_BASE_URL` is not required to be `https`, so offline tests can point at a local mock server. `AFIR_R2_*` variables are not read by the collector config (reserved for `afir-daily`, #88/#94).

## Known pitfalls

- Never force-push `agents/afir`.
- Issue PRs target `agents/afir`, not the default branch; the reviewer closes issues manually after merging.
