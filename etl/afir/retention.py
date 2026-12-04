"""Raw-data and optional event retention for the AFIR pipeline.

Deletes UTC day directories under ``raw/afir/{dyn,stat,fetchlog}/.../date=<UTC>/``
strictly older than ``AFIR_RAW_RETENTION_DAYS`` (default 14), **only** when every
``Europe/Berlin`` calendar day touched by that UTC day has been built according
to ``state/last_built_day``.

The newest static package directory per offer is never deleted even when older
than the retention window, because master data changes rarely and is needed for
``refill_point_idg -> evse_id`` resolution on subsequent days.

Event retention applies ``AFIR_EVENTS_RETENTION_DAYS`` to Berlin days in
``curated/afir_events`` with a corresponding ``afir_daily`` output.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from etl.afir.collector.config import DEFAULT_DATA_DIR, ConfigError, _positive_int
from etl.afir.collector.raw import RAW_DIR, iter_raw
from etl.afir.output import _DAILY_FILE, _EVENTS_DIR, _events_file_path

__all__ = [
    "BERLIN_TZ",
    "DEFAULT_RETENTION_DAYS",
    "LAST_BUILT_DAY_FILE",
    "RAW_KINDS",
    "RetentionResult",
    "berlin_days_for_utc_day",
    "build_parser",
    "cleanup_events",
    "cleanup_raw",
    "main",
    "read_last_built_day",
    "resolve_events_retention_days",
    "resolve_retention_days",
]

logger = logging.getLogger(__name__)

BERLIN_TZ = ZoneInfo("Europe/Berlin")
DEFAULT_RETENTION_DAYS = 14
LAST_BUILT_DAY_FILE = Path("state") / "last_built_day"
RAW_KINDS = ("dyn", "stat", "fetchlog")

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATE_DIR_RE = re.compile(r"^date=(\d{4}-\d{2}-\d{2})$")


@dataclass(frozen=True)
class RetentionResult:
    """Summary of one raw-data retention run.

    :param deleted: sorted paths of ``date=<UTC>`` directories removed (or
        eligible for removal when ``dry_run`` is ``True``)
    :param kept: number of scanned ``date=<UTC>`` directories retained
    :param bytes_freed: summed size in bytes of files inside ``deleted``
        directories
    :param dry_run: ``True`` if nothing was deleted on disk
    :param last_built_day: latest built ``Europe/Berlin`` day read from
        ``state/last_built_day``, or ``None`` if absent or unreadable
    :param cutoff_utc_day: UTC date threshold; directories strictly older than
        this date are eligible by age
    """

    deleted: tuple[Path, ...]
    kept: int
    bytes_freed: int
    dry_run: bool
    last_built_day: date | None
    cutoff_utc_day: date


def berlin_days_for_utc_day(utc_day: date) -> tuple[date, date]:
    """Return the first and last ``Europe/Berlin`` calendar day touched by ``utc_day``.

    Because ``Europe/Berlin`` is always ahead of UTC (UTC+1 in CET, UTC+2 in
    CEST), the final one or two hours of ``utc_day`` already belong to the next
    Berlin calendar day.

    :param utc_day: UTC calendar day of a ``date=YYYY-MM-DD`` raw directory
    :return: ``(first_berlin_day, last_berlin_day)`` touched by ``utc_day``
    """
    start_utc = datetime(utc_day.year, utc_day.month, utc_day.day, tzinfo=timezone.utc)
    last_instant_utc = start_utc + timedelta(days=1) - timedelta(microseconds=1)
    return (
        start_utc.astimezone(BERLIN_TZ).date(),
        last_instant_utc.astimezone(BERLIN_TZ).date(),
    )


def resolve_retention_days(
    env: Mapping[str, str] | None = None,
    retention_days: int | None = None,
) -> int:
    """Resolve and validate the raw-data retention period in days.

    :param env: environment mapping; defaults to ``os.environ``
    :param retention_days: optional explicit override; wins over
        ``AFIR_RAW_RETENTION_DAYS``
    :return: positive integer number of days to retain (at least 1)
    :raises ConfigError: if the resolved value is not an integer >= 1
    """
    if retention_days is not None:
        if isinstance(retention_days, bool) or not isinstance(retention_days, int):
            raise ConfigError(
                f"AFIR_RAW_RETENTION_DAYS must be an integer, got {retention_days!r}"
            )
        if retention_days < 1:
            raise ConfigError(
                f"AFIR_RAW_RETENTION_DAYS must be at least 1, got {retention_days}"
            )
        return retention_days

    source = os.environ if env is None else env
    name = "AFIR_RAW_RETENTION_DAYS"
    raw = source.get(name, "").strip()
    if not raw:
        return DEFAULT_RETENTION_DAYS
    return _positive_int(raw, name)


def resolve_events_retention_days(env: Mapping[str, str] | None = None) -> int | None:
    """Read the optional retention period for curated events.

    :param env: environment mapping; defaults to ``os.environ``
    :return: positive number of days to retain, or ``None`` to keep all events
    :raises ConfigError: if a non-empty value is not an integer >= 1
    """
    source = os.environ if env is None else env
    name = "AFIR_EVENTS_RETENTION_DAYS"
    raw = source.get(name, "").strip()
    return _positive_int(raw, name) if raw else None


def read_last_built_day(data_dir: Path | str) -> date | None:
    """Read the latest built ``Europe/Berlin`` day from ``state/last_built_day``.

    Fails closed: a missing, empty, or malformed file returns ``None`` so
    retention never deletes unbuilt raw data.

    :param data_dir: pipeline data directory containing ``state/last_built_day``
    :return: parsed calendar date, or ``None`` if absent or invalid
    """
    path = Path(data_dir) / LAST_BUILT_DAY_FILE
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        logger.info(
            "State marker %s does not exist; skipping raw retention",
            path,
        )
        return None
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning(
            "Cannot read %s (%s); skipping raw retention",
            path,
            exc,
        )
        return None

    if not _ISO_DATE_RE.fullmatch(raw):
        logger.warning(
            "Invalid date %r in %s; skipping raw retention",
            raw,
            path,
        )
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        logger.warning(
            "Invalid calendar date %r in %s; skipping raw retention",
            raw,
            path,
        )
        return None


def _iter_date_dirs(parent: Path) -> list[tuple[date, Path]]:
    """List valid ``date=YYYY-MM-DD`` subdirectories directly under ``parent``.

    Symlinks and malformed names are ignored so unrelated paths are never
    touched.

    :param parent: directory expected to hold date partitions
    :return: list of ``(day, path)`` sorted by ``day``
    """
    if not parent.is_dir() or parent.is_symlink():
        return []
    found: list[tuple[date, Path]] = []
    with os.scandir(parent) as entries:
        for entry in entries:
            if not entry.is_dir(follow_symlinks=False):
                continue
            match = _DATE_DIR_RE.fullmatch(entry.name)
            if match is None:
                continue
            try:
                day = date.fromisoformat(match.group(1))
            except ValueError:
                logger.warning("Ignoring invalid date directory %s", entry.path)
                continue
            found.append((day, Path(entry.path)))
    found.sort(key=lambda item: item[0])
    return found


def _iter_offer_dirs(kind_dir: Path) -> list[Path]:
    """List ``offer_id=*`` subdirectories under a raw kind directory.

    :param kind_dir: ``raw/afir/dyn`` or ``raw/afir/stat``
    :return: sorted list of non-symlink ``offer_id=*`` directories
    """
    if not kind_dir.is_dir() or kind_dir.is_symlink():
        return []
    with os.scandir(kind_dir) as entries:
        offers = [
            Path(entry.path)
            for entry in entries
            if entry.name.startswith("offer_id=")
            and entry.is_dir(follow_symlinks=False)
        ]
    offers.sort()
    return offers


def _has_readable_raw_record(day_dir: Path) -> bool:
    """Return whether ``day_dir`` contains at least one readable raw package.

    :param day_dir: ``date=<UTC>`` directory to inspect
    :return: ``True`` if at least one ``.jsonl.gz`` file inside ``day_dir``
        yields a record with a non-empty ``body`` string
    """
    with os.scandir(day_dir) as entries:
        gz_paths = sorted(
            Path(entry.path)
            for entry in entries
            if entry.name.endswith(".jsonl.gz") and entry.is_file(follow_symlinks=False)
        )
    for path in gz_paths:
        try:
            for record in iter_raw(path):
                body = record.get("body")
                if isinstance(body, str) and body:
                    return True
        except OSError:
            continue
    return False


def _dir_size_bytes(day_dir: Path) -> int:
    """Compute total byte size of regular files inside ``day_dir``.

    :param day_dir: directory to measure
    :return: summed size in bytes (never follows symlinks)
    """
    total = 0
    for root, _dirs, files in os.walk(day_dir, followlinks=False):
        root_path = Path(root)
        for name in files:
            file_path = root_path / name
            try:
                if not file_path.is_symlink():
                    total += file_path.stat().st_size
            except OSError:
                continue
    return total


def _collect_candidates(
    data_dir: Path,
    last_built_day: date | None,
) -> tuple[list[tuple[date, Path]], set[Path]]:
    """Collect all raw ``date=<UTC>`` directories and protected static partitions.

    Only ``raw/afir/dyn/offer_id=*/date=*``, ``raw/afir/stat/offer_id=*/date=*``
    and ``raw/afir/fetchlog/date=*`` are scanned. For each static offer, the
    newest ``date=<UTC>`` directory containing at least one readable raw record
    whose Berlin days are already built is protected from deletion. Unbuilt
    partitions are already retained by the ``last_built_day`` guard, so this
    also preserves master data needed by catch-up runs of ``build_day`` (#84).

    :param data_dir: pipeline data directory
    :param last_built_day: latest built Berlin day, or ``None`` if unavailable
    :return: ``(candidates, protected_static_dirs)``
    """
    raw_root = data_dir / RAW_DIR
    candidates: list[tuple[date, Path]] = []
    protected_static: set[Path] = set()

    for offer_dir in _iter_offer_dirs(raw_root / "dyn"):
        candidates.extend(_iter_date_dirs(offer_dir))

    for offer_dir in _iter_offer_dirs(raw_root / "stat"):
        stat_days = _iter_date_dirs(offer_dir)
        candidates.extend(stat_days)
        if last_built_day is None:
            continue
        for utc_day, day_dir in reversed(stat_days):
            _first_berlin, last_berlin = berlin_days_for_utc_day(utc_day)
            if last_berlin <= last_built_day and _has_readable_raw_record(day_dir):
                protected_static.add(day_dir)
                break

    candidates.extend(_iter_date_dirs(raw_root / "fetchlog"))
    return candidates, protected_static


def cleanup_raw(
    data_dir: Path | str,
    *,
    retention_days: int | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
) -> RetentionResult:
    """Delete old, already-built UTC raw day directories under ``data_dir``.

    A ``date=<UTC>`` directory under ``raw/afir/{dyn,stat,fetchlog}`` is deleted
    only when all three conditions hold:

    1. It is strictly older than ``retention_days`` relative to ``now`` in UTC
       (``utc_day < now_utc.date() - timedelta(days=retention_days)``).
    2. Every ``Europe/Berlin`` calendar day touched by ``utc_day`` is less than
       or equal to ``state/last_built_day``.
    3. For ``raw/afir/stat``, it is not the newest partition containing a static
       package for its offer.

    :param data_dir: pipeline data directory
    :param retention_days: retention window in days; defaults to
        ``AFIR_RAW_RETENTION_DAYS`` (14)
    :param dry_run: if ``True``, report what would be deleted without removing
        anything
    :param now: timezone-aware reference timestamp; defaults to current UTC time
    :return: :class:`RetentionResult` with deleted paths, kept count and bytes
    :raises ConfigError: if ``retention_days`` / ``AFIR_RAW_RETENTION_DAYS`` is
        invalid
    :raises ValueError: if ``now`` has no time zone
    """
    base_dir = Path(data_dir)
    days_to_keep = resolve_retention_days(retention_days=retention_days)

    if now is None:
        now_utc = datetime.now(timezone.utc)
    else:
        if now.tzinfo is None:
            raise ValueError("now has no time zone")
        now_utc = now.astimezone(timezone.utc)

    cutoff_utc_day = now_utc.date() - timedelta(days=days_to_keep)
    last_built_day = read_last_built_day(base_dir)
    candidates, protected_static = _collect_candidates(base_dir, last_built_day)

    if last_built_day is None:
        return RetentionResult(
            deleted=(),
            kept=len(candidates),
            bytes_freed=0,
            dry_run=dry_run,
            last_built_day=None,
            cutoff_utc_day=cutoff_utc_day,
        )

    deleted: list[Path] = []
    kept = 0
    bytes_freed = 0

    for utc_day, day_dir in candidates:
        if day_dir in protected_static:
            kept += 1
            continue
        if utc_day >= cutoff_utc_day:
            kept += 1
            continue
        _first_berlin, last_berlin = berlin_days_for_utc_day(utc_day)
        if last_berlin > last_built_day:
            kept += 1
            continue

        size = _dir_size_bytes(day_dir)
        if dry_run:
            logger.info("Dry run: would delete %s (%d bytes)", day_dir, size)
        else:
            shutil.rmtree(day_dir)
            logger.info("Deleted raw partition %s (%d bytes)", day_dir, size)
        deleted.append(day_dir)
        bytes_freed += size

    deleted.sort()
    logger.info(
        "Raw retention finished (dry_run=%s, cutoff=%s, last_built_day=%s): "
        "deleted=%d kept=%d bytes_freed=%d",
        dry_run,
        cutoff_utc_day.isoformat(),
        last_built_day.isoformat(),
        len(deleted),
        kept,
        bytes_freed,
    )
    return RetentionResult(
        deleted=tuple(deleted),
        kept=kept,
        bytes_freed=bytes_freed,
        dry_run=dry_run,
        last_built_day=last_built_day,
        cutoff_utc_day=cutoff_utc_day,
    )


def cleanup_events(data_dir: Path, today: date) -> None:
    """Remove expired events for Berlin dates already present in ``afir_daily``.

    The atomically published ``daily.parquet`` is the evidence for that day.
    Delete only the matching date directory or the single file in its month.

    :param data_dir: pipeline data directory
    :param today: current calendar date in ``Europe/Berlin``
    :raises ConfigError: if ``AFIR_EVENTS_RETENTION_DAYS`` is invalid
    :raises OSError: if an event partition cannot be removed
    """
    retention_days = resolve_events_retention_days()
    if retention_days is None:
        return

    events_dir = data_dir / _EVENTS_DIR
    curated = events_dir.parent
    if curated.is_symlink() or events_dir.is_symlink() or not events_dir.is_dir():
        return

    for day, daily_dir in _iter_date_dirs(curated / "afir_daily"):
        daily_file = daily_dir / _DAILY_FILE
        if (
            (today - day).days <= retention_days
            or daily_file.is_symlink()
            or not daily_file.is_file()
        ):
            continue

        event_partition = events_dir / daily_dir.name
        if not event_partition.is_symlink() and event_partition.is_dir():
            shutil.rmtree(event_partition)
            logger.info("Deleted event partition %s", event_partition)

        event_file = _events_file_path(data_dir, day)
        month_dir = event_file.parent
        if (
            not month_dir.parent.is_symlink()
            and not month_dir.is_symlink()
            and not event_file.is_symlink()
            and event_file.is_file()
        ):
            event_file.unlink(missing_ok=True)
            logger.info("Deleted event file %s", event_file)


def build_parser() -> argparse.ArgumentParser:
    """Create the argument parser for the raw retention CLI.

    :return: configured ``ArgumentParser`` instance
    """
    parser = argparse.ArgumentParser(
        prog="python -m etl.afir.retention",
        description="Delete old, already-built AFIR raw data partitions.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Log and report partitions eligible for deletion without removing them.",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Pipeline data directory (overrides AFIR_DATA_DIR, default /data).",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    now: datetime | None = None,
) -> int:
    """Run the raw-data retention CLI.

    :param argv: optional argument list; defaults to ``sys.argv[1:]``
    :param now: optional timezone-aware timestamp for deterministic tests
    :return: process exit code (``0`` on success, ``2`` on invalid config)
    """
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    data_dir = args.data_dir or Path(
        os.environ.get("AFIR_DATA_DIR", "").strip() or str(DEFAULT_DATA_DIR)
    )
    try:
        retention_days = resolve_retention_days()
    except ConfigError as exc:
        logger.error("Invalid configuration: %s", exc)
        return 2

    cleanup_raw(
        data_dir,
        retention_days=retention_days,
        dry_run=args.dry_run,
        now=now,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
