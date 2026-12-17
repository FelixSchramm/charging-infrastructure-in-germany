"""Daily AFIR processing service for hal (#88).

CLI entry point (the ``afir-daily`` Compose service runs it without arguments):

.. code-block:: bash

    uv run python -m etl.afir.daily_runner [--data-dir /data]

Runs until it receives ``SIGTERM`` or ``SIGINT``. At start and then every day at
03:30 ``Europe/Berlin`` it does four things in order:

1. Build every ``Europe/Berlin`` day from ``state/last_built_day`` + 1 up to
   yesterday with :func:`etl.afir.build_day.build_day`, oldest first. Free
   space below ``AFIR_DAILY_MIN_FREE_GB``, unknown disk space and build errors
   stop catch-up for this run.
2. Upload the serving files to R2 once with
   :func:`etl.afir.publish.publish_serving`. A failed upload never stops the
   service and never touches ``state/last_built_day``; the next run retries it.
3. Upload ``afir_daily`` (missing or rebuilt days) and the newest
   ``afir_sites`` snapshot with :func:`etl.afir.publish.publish_curated`,
   with the same error handling as step 2.
4. Delete eligible raw data and, if configured, curated events.
"""

from __future__ import annotations

import argparse
import logging
import os
import threading
from collections.abc import Callable, Sequence
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

from etl.afir.build_day import build_day
from etl.afir.collector.config import (
    DEFAULT_DATA_DIR,
    ConfigError,
    resolve_daily_min_free_gb,
    resolve_min_free_gb,
)
from etl.afir.collector.main import (
    _install_signal_handlers,
    _restore_signal_handlers,
    _utc_now,
    low_disk_error,
)
from etl.afir.publish import publish_curated, publish_serving
from etl.afir.retention import (
    BERLIN_TZ,
    LAST_BUILT_DAY_FILE,
    cleanup_events,
    cleanup_raw,
    read_last_built_day,
    resolve_events_retention_days,
    resolve_retention_days,
)
from etl.afir.serving import SERVING_DIR
from etl.bnetza import update_data as bnetza_update

__all__ = ["RUN_TIME", "build_parser", "main", "run_loop", "run_once"]

logger = logging.getLogger(__name__)

# 03:30 exists on every day in Europe/Berlin (the DST switch happens at 02:00/03:00).
RUN_TIME = time(3, 30)

Clock = Callable[[], datetime]
Waiter = Callable[[float], object]


def _seconds_until_next_run(current: datetime) -> float:
    """Return the seconds from ``current`` until the next ``RUN_TIME`` in Berlin.

    :param current: timezone-aware current time
    :return: seconds to wait; the next day's slot if today's has already passed
    """
    local = current.astimezone(BERLIN_TZ)
    target = datetime.combine(local.date(), RUN_TIME, tzinfo=BERLIN_TZ)
    if target <= local:
        target = datetime.combine(
            local.date() + timedelta(days=1), RUN_TIME, tzinfo=BERLIN_TZ
        )
    # Subtract in UTC: two datetimes with the same tzinfo would be subtracted as
    # wall-clock times, which is an hour off across a DST switch.
    return (
        target.astimezone(timezone.utc) - local.astimezone(timezone.utc)
    ).total_seconds()


def _days_to_build(data_dir: Path, yesterday: date) -> list[date]:
    """List the Berlin days that still need a build, oldest first.

    Without ``state/last_built_day`` only ``yesterday`` is built, because the
    start of the raw data is unknown; older days can be built by hand with
    ``python -m etl.afir.build_day``. A marker file that exists but cannot be
    read yields no days, so a damaged file never hides a gap.

    :param data_dir: pipeline data directory
    :param yesterday: last Berlin day that is complete
    :return: consecutive days from the marker + 1 to ``yesterday``; may be empty
    """
    last = read_last_built_day(data_dir)
    if last is None:
        if (data_dir / LAST_BUILT_DAY_FILE).exists():
            logger.error(
                "Cannot read %s; building nothing until it is fixed or removed",
                data_dir / LAST_BUILT_DAY_FILE,
            )
            return []
        logger.info("No %s yet; building only %s", LAST_BUILT_DAY_FILE, yesterday)
        return [yesterday]
    count = (yesterday - last).days
    return [last + timedelta(days=offset) for offset in range(1, count + 1)]


def run_once(
    data_dir: Path | str,
    current: datetime,
    *,
    build_fn: Callable[[date, Path], object] = build_day,
    publish_fn: Callable[[Path], object] = publish_serving,
    publish_curated_fn: Callable[[Path], object] = publish_curated,
    cleanup_fn: Callable[[Path], object] = cleanup_raw,
) -> list[date]:
    """Catch up missing days, upload serving and curated files once, apply retention.

    The upload and the retention run even when no day was built or a day
    failed, so an upload that failed last time is retried at every run.
    ``build_day`` already rebuilds the serving files after each day, so they
    are not recomputed here.

    :param data_dir: private pipeline data directory (``AFIR_DATA_DIR``)
    :param current: timezone-aware current time; yesterday is taken in Berlin time
    :param build_fn: day builder; injectable for offline tests
    :param publish_fn: serving upload taking the ``serving`` directory
    :param publish_curated_fn: ``afir_daily``/``afir_sites`` upload taking the
        data directory
    :param cleanup_fn: raw retention taking the data directory
    :return: days built in this run, oldest first
    """
    base = Path(data_dir)
    today = current.astimezone(BERLIN_TZ).date()
    yesterday = today - timedelta(days=1)
    min_free_gb = resolve_daily_min_free_gb()
    built: list[date] = []
    for day in _days_to_build(base, yesterday):
        if low_disk_error(
            base,
            min_free_gb,
            skipped=f"deferring build of {day}",
            setting="AFIR_DAILY_MIN_FREE_GB",
        ):
            break
        try:
            build_fn(day, base)
        except Exception:  # keep the service alive; retry at the next run
            logger.exception("Build of %s failed; stopping catch-up", day)
            break
        built.append(day)

    try:
        uploaded = publish_fn(base / SERVING_DIR)
    except Exception as exc:  # incl. ValueError for empty or shrunk serving files
        logger.error(
            "Serving upload failed, retrying at the next run: %s: %s",
            type(exc).__name__,
            exc,
        )
    else:
        logger.info("Serving upload finished: %s", uploaded or "nothing uploaded")

    try:
        curated = publish_curated_fn(base)
    except Exception as exc:  # incl. ValueError for an empty or shrunk file
        logger.error(
            "Curated upload failed, retrying at the next run: %s: %s",
            type(exc).__name__,
            exc,
        )
    else:
        logger.info(
            "Curated upload finished: %s",
            f"{len(curated)} file(s)" if curated else "nothing uploaded",
        )

    try:
        cleanup_fn(base)
    except Exception as exc:
        logger.error("Raw retention failed: %s: %s", type(exc).__name__, exc)

    try:
        cleanup_events(base, today)
    except Exception as exc:
        logger.error("Event retention failed: %s: %s", type(exc).__name__, exc)

    logger.info("Daily run finished: built %d day(s) %s", len(built), built)
    return built


def run_loop(
    data_dir: Path | str,
    *,
    now: Clock = _utc_now,
    wait: Waiter | None = None,
    stop_event: threading.Event | None = None,
    run_fn: Callable[[Path | str, datetime], object] = run_once,
) -> None:
    """Run :func:`run_once` at start and then every day at ``RUN_TIME`` Berlin time.

    :param data_dir: private pipeline data directory
    :param now: timezone-aware clock; injectable for deterministic tests
    :param wait: sleep callable receiving the delay in seconds; defaults to
        ``stop_event.wait`` so a shutdown signal wakes the sleep immediately
    :param stop_event: shutdown signal; a fresh event is created if omitted
    :param run_fn: one daily run; injectable for offline tests
    """
    stop = stop_event if stop_event is not None else threading.Event()
    waiter = wait if wait is not None else stop.wait
    while not stop.is_set():
        run_fn(data_dir, now())
        if stop.is_set():
            break
        waiter(_seconds_until_next_run(now()))


def build_parser() -> argparse.ArgumentParser:
    """Create the argument parser for the ``daily_runner`` CLI.

    :return: configured ``ArgumentParser`` instance
    """
    parser = argparse.ArgumentParser(
        prog="python -m etl.afir.daily_runner",
        description="Build the AFIR days daily, upload to R2 and apply retention.",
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
    now: Clock = _utc_now,
    wait: Waiter | None = None,
) -> int:
    """Run the ``daily_runner`` service.

    :param argv: optional argument list; defaults to ``sys.argv[1:]``
    :param now: timezone-aware clock; injectable for deterministic tests
    :param wait: sleep callable; injectable for deterministic tests
    :return: process exit code (``0`` after a shutdown signal, ``2`` on invalid
        configuration)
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
        # Reject invalid storage settings at startup.
        collector_min_free_gb = resolve_min_free_gb()
        daily_min_free_gb = resolve_daily_min_free_gb()
        resolve_retention_days()
        resolve_events_retention_days()
    except ConfigError as exc:
        logger.error("Invalid configuration: %s", exc)
        return 2
    if daily_min_free_gb >= collector_min_free_gb:
        # Retention only frees built days, so both services would stop for good.
        logger.warning(
            "AFIR_DAILY_MIN_FREE_GB (%g GiB) is not below AFIR_MIN_FREE_GB (%g GiB); "
            "on low disk space the daily runner stops together with the collector "
            "and raw retention cannot free space",
            daily_min_free_gb,
            collector_min_free_gb,
        )

    logger.info("AFIR daily runner started (data_dir=%s)", data_dir)
    shapefile = bnetza_update.SHAPEFILE
    for suffix in (".shp", ".shx", ".dbf", ".prj", ".cpg"):
        component = shapefile.with_suffix(suffix)
        try:
            with component.open("rb") as source:
                source.read(1)
        except OSError as exc:
            logger.warning(
                "Cannot read district shapefile %s: %s. "
                "Check the VG250 bind mount and file permissions.",
                component,
                exc,
            )
            break

    stop_event = threading.Event()
    previous_handlers = _install_signal_handlers(stop_event)
    try:
        run_loop(data_dir, now=now, wait=wait, stop_event=stop_event)
    finally:
        _restore_signal_handlers(previous_handlers)
    logger.info("AFIR daily runner stopped cleanly after shutdown signal")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
