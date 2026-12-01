---
next_role: REVIEWER
current_issue: 69
current_pr: 106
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
- #67 feat(afir): collector config and subscription list loader (`collector/config.py`: `load_config`, `load_subscriptions`, `Subscription`, `ConfigError`; `deploy/subscriptions.example.json`) — PR #104 merged into `agents/afir`, issue closed. No reviewer changes needed.
- #68 feat(afir): Mobilithek single-package fetch over mTLS (`collector/client.py`: `fetch_one(sub, cursor, config)`, `FetchResult`, `Cursor`; `requests` declared in `pyproject.toml`) — PR #105 merged into `agents/afir`, issue closed. No reviewer changes needed.

## In progress

- #69 is implemented and ready for review: PR #106 (`issue-69-collector-state` -> `agents/afir`), 137 tests green, ruff clean.

## Next step

- `REVIEWER`: review and merge PR #106 (`gh pr merge`), then close issue #69 manually. Check in particular the decisions listed under #69 below (`touch_cursor`, ETag-only cursor, `save_cursor` contract). Next issue after that: #70 (raw package storage); it must call `save_cursor` only after the package is written.

## Open questions / decisions taken

- #64: serving file names follow the issues (`afir_kreis_day`, `afir_operator_day`), not the German names in the test report section 2.2. `afir_events` re-runs rewrite the affected month partition (data-model idempotency rule).
- #65: "Je eine gzip-Variante" is read as one `.gz` for `dyn_snapshot.json` and one for `stat_small.json`. Four extra files (`stat_/dyn_tesla_like.json`, `stat_/dyn_enbw_like.json`) implement the issue's "Live-Befund" section; they are listed in the fixtures README. All fixtures were validated once against the official profile JSON schemas (0 errors, schemas not committed). `dyn_sequence/00_snapshot.json` is byte-identical to `dyn_snapshot.json` (the test enforces it). The README lists the unconfirmed assumptions (`snapshotPush`/`deltaPush` not modelled, time zone of price windows, `aegiRefillPointStatus` only for EnBW-like).
- #66: `etl/afir/deploy/.env.example` already contained all required Mobilithek and R2 (#94) variables without secrets and was left untouched. Added `etl/afir/deploy/Dockerfile.dockerignore` so the build context excludes `.venv`, `02_data`, tests, and any local `.env`/secret files. Set `afir-collector` limits to `1.0` CPU / `512M` RAM and `json-file` log rotation (`5 x 10m`), using UID `1000` (`afir`) for host bind-mount compatibility on Raspberry Pi OS. Review notes for later (not blocking): the image installs all dashboard dependencies (a dedicated dependency group could shrink it, #88/#91); `ghcr.io/astral-sh/uv:latest` is unpinned (pin at deploy, #91). `docker-compose.yml` passes `environment:` with `${VAR:-default}` instead of hardcoding `env_file: .env`, so both `etl/afir/deploy/.env` and external `--env-file` work; `afir-collector` does not mount/receive `AFIR_R2_*` credentials (reserved for `afir-daily` in #88/#94).
- #67: `subscription_id` is stored as a digit string (`101` and `"101"` are duplicates) and is left out of error messages. Unknown keys in an entry are rejected so a typo like `mdoe` cannot silently mean `pull`. The top-level file format is a plain JSON array. `operator` is free text, so #69 must sanitize it if it becomes part of a path. `load_config` is the single reader of `AFIR_*` collector variables; `main.resolve_data_dir` delegates to it and `main` exits with code 2 on a `ConfigError`. `main` does not load the subscription list yet, that is wired into the polling loop in #72. `AFIR_BASE_URL` is not required to be `https`, so offline tests can point at a local mock server. `AFIR_R2_*` variables are not read by the collector config (reserved for `afir-daily`, #88/#94). Reviewer note (not blocking): `"0101"` and `101` are not treated as duplicate ids; Mobilithek does not issue ids with leading zeros.
- #68: signature is `fetch_one(sub, cursor, config)` with the `CollectorConfig` from #67 instead of the issue's `(sub, cursor, cert, key)`, because `base_url` is needed too. `Cursor(last_modified, etag=None)` lives in `client.py` for now; #69 should reuse it in `state.py` instead of defining a second pointer type. `last_modified`/`etag` of a `data` result are `None` if the API omits the header, #69 must handle that (its issue text makes the ETag the primary pointer). Error messages never contain the URL and so never the `subscription_id` (only the exception class name for `requests` errors). A missing certificate file makes `requests` raise a bare `OSError` (checked locally), which `fetch_one` also returns as `error`, so one broken subscription cannot crash the loop (#72). A 200 with a valid media type but an empty body is `error`, not `data`. Content type is compared as exact media type (parameters like `;charset=UTF-8` are ignored), not with a bare prefix match. The call uses `requests.get` without a session as the issue specifies; the test report measured about 2.7 s per request for Tesla, so #72 may want a `requests.Session` to reuse the TLS connection (not blocking). Redirects are followed by `requests` defaults and not specially handled. Reminder for the next workers: `AGENTS.md` forbids AI-attribution lines in commits and PRs, which wins over any tool default. Reviewer (merged): `requests.RequestException` is caught before the bare `OSError` (it is a subclass), and the `OSError` text only carries requests' certificate/key path, never the subscription id. `AFIR_BASE_URL` has no query string, so `params=` does not duplicate `subscriptionID`.
- #69: state API is `load_cursor(sub, config, now=None) -> CursorLookup(cursor, reset)`, `save_cursor(sub, result, config, now=None) -> bool` and `touch_cursor(sub, config, now=None)` in `collector/state.py`; file `<data_dir>/state/cursor.json`, keyed by `subscription_id`. `Cursor.last_modified` is now optional (`Cursor(last_modified=None, etag=None)`), at least one of the two is required (`ValueError`); an ETag-only cursor sends only `If-None-Match`, which is unverified live (without `If-Modified-Since` the API may return the newest package, see test report section on pulls) and should be checked in the manual live test. New variable `AFIR_CURSOR_MAX_AGE_MIN` (default 60) is read in `config.py` (`CollectorConfig.cursor_max_age_min`), `.env.example` and `docker-compose.yml`. A stale cursor is deleted inside `load_cursor` and reported as `reset=True`; #72 must pass that to the fetch log (#71) as `reset`. A crash between the delete and the log entry loses the `reset` note, but the snapshot that follows still marks the break. `touch_cursor` is an addition beyond the issue text: it moves only `updated_at` after `not_modified`/`empty`, otherwise a quiet subscription would be reset every 60 minutes; #72 should call it for those two outcomes and never for `error`/`unavailable`. `save_cursor` raises `ValueError` for non-`data` results and returns `False` with a warning when a `data` result has neither header (old cursor stays, so #72 should not loop on it). The content-hash duplicate detection from the issue background is not in the task list and not implemented; it fits the raw storage (#70). Process note: I first added `Co-Authored-By` trailers to the commits (tool default), then removed them with a rebase and `--force-with-lease` on the unmerged feature branch before the PR existed, because `AGENTS.md` forbids attribution lines.

## Known pitfalls

- Never force-push `agents/afir`.
- Issue PRs target `agents/afir`, not the default branch; the reviewer closes issues manually after merging.
