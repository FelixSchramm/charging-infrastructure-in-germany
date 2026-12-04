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

- Issue **#130** is ready for review.
  The daily service mounts the VG250 directory read-only and warns at startup
  if it cannot read the district shapefile. The deployment template uses seven
  days of retention and a 20 GiB free-space threshold for the microSD.
  The runbook covers the SSD transition.
  [PR #135](https://github.com/FelixSchramm/charging-infrastructure-in-germany/pull/135)
- All 567 tests passed. Ruff, Black, and `docker compose config` with
  placeholder host paths passed as well.

## Next step

- Review PR **#135** for issue **#130** as `REVIEWER`.

## Open questions / decisions taken

- <Record any environment constraints or conservative assumptions taken during autonomous sessions.>

## Known pitfalls

- Never force-push `agents/afir`.
- Issue PRs target `agents/afir`, not the default branch; the reviewer closes issues manually after merging.
