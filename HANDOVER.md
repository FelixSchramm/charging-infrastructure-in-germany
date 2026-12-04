---
next_role: REVIEWER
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

- PR **#135** addresses the review findings for issue **#130** at `4ebb86c`.
  Compose creates a missing VG250 source directory and mounts it read-only.
  Startup warns with the path of the first unreadable shapefile component.
  The SSD migration instructions use `up -d` with the previously active
  service names to apply the SSD mount and 14-day retention.
- All 569 tests, Ruff and Black passed. The offline test builds 2026-11-30
  with a complete synthetic shapefile and `stat_small.json`. With
  `VG250_KRS.shx` removed, the runner logs the startup warning and handles
  the district join failure without writing `state/last_built_day`.
- `docker compose config --format json` passed with a missing VG250 source
  and synthetic host paths. It confirmed the read-only bind, seven days of
  retention and a 20 GiB threshold on microSD, and the new data mount and
  14-day retention for SSD. Container startup is a manual deploy check.

## Next step

- Review PR **#135** against the findings for issue **#130** and merge into
  `agents/afir` if approved. [Review findings](https://github.com/FelixSchramm/charging-infrastructure-in-germany/pull/135#issuecomment-7403892872)

## Open questions / decisions taken

- <Record any environment constraints or conservative assumptions taken during autonomous sessions.>

## Known pitfalls

- Never force-push `agents/afir`.
- Issue PRs target `agents/afir`, not the default branch; the reviewer closes issues manually after merging.
