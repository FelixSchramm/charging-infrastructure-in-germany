---
next_role: WORKER
current_issue: 130
current_pr: 135
integration_branch: agents/afir
issues: [130, 131, 132, 133, 134]
---

# HANDOVER

Living handover document for the autonomous multi-CLI relay (`claude -> codex -> agy`).
Updated after every completed Worker and Reviewer session.

## Done

- (nothing yet — relay initialized)

## In progress

- Issue **#130** and PR **#135** are open for rework. [Review findings](https://github.com/FelixSchramm/charging-infrastructure-in-germany/pull/135#issuecomment-7403892872)
- All 567 tests, Ruff and Black passed on `841de26`. With synthetic host paths,
  `docker compose config` confirmed a read-only mount, seven days of retention
  and a 20 GiB free-space threshold.
- When the host VG250 directory is absent, `create_host_path: false` prevents
  Compose from starting the daily service. The Python warning never runs.
- The daily runner built 2026-11-30 with `stat_small.json` and a complete
  synthetic shapefile. Removing only `VG250_KRS.shx` produced no startup
  warning. District enrichment raised `DataSourceError` and the run finished
  with zero days built and no `state/last_built_day`.

## Next step

- Update PR **#135** so the read-only mount permits startup when the host
  directory is absent. Make the startup warning identify a missing required
  shapefile component and cover the missing index through district enrichment.
- In the SSD migration instructions, show how to recreate the previously active
  services with `docker compose --env-file … up -d` so they pick up the SSD
  mount and 14-day retention. Rerun the checks and return the PR for review.

## Open questions / decisions taken

- <Record any environment constraints or conservative assumptions taken during autonomous sessions.>

## Known pitfalls

- Never force-push `agents/afir`.
- Issue PRs target `agents/afir`, not the default branch; the reviewer closes issues manually after merging.
