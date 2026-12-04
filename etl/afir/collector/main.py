"""CLI entry point and polling loop for the AFIR Mobilithek collector.

Runs continuously (or for one cycle with ``--once``), polling every ``pull``
subscription on a clock-aligned interval. Within each subscription requests run
strictly sequentially until Mobilithek reports no newer data or
``AFIR_MAX_PACKAGES_PER_DRAIN`` is reached; up to four subscriptions are drained
in parallel via :class:`concurrent.futures.ThreadPoolExecutor`.
"""

from __future__ import annotations

import argparse
import logging
import math
import shutil
import signal
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import FrameType

from etl.afir.collector.client import Cursor, FetchResult, fetch_one
from etl.afir.collector.config import (
    CollectorConfig,
    ConfigError,
    Subscription,
    load_config,
    load_subscriptions,
)
from etl.afir.collector.fetchlog import FetchLogResult, append_fetchlog
from etl.afir.collector.raw import append_raw
from etl.afir.collector.state import load_cursor, save_cursor, touch_cursor

logger = logging.getLogger(__name__)

MAX_WORKERS = 4
STATIC_POLL_INTERVAL = timedelta(hours=1)
BACKOFF_INITIAL_MINUTES = 5
BACKOFF_MAX_MINUTES = 60
UNAVAILABLE_WARN_AFTER = timedelta(hours=24)
BYTES_PER_GB = 1024**3

Clock = Callable[[], datetime]
Fetcher = Callable[[Subscription, Cursor | None, CollectorConfig], FetchResult]
Waiter = Callable[[float], object]


@dataclass
class _BackoffState:
    """In-memory 404 backoff state for one subscription.

    :param first_unavailable_at: start of the current continuous 404 streak
    :param pause_until: UTC time before which the subscription is skipped
    :param pause_minutes: duration of the current pause in minutes
    """

    first_unavailable_at: datetime
    pause_until: datetime
    pause_minutes: int


def _utc_now() -> datetime:
    """Return the current UTC time.

    :return: timezone-aware current UTC timestamp
    """
    return datetime.now(timezone.utc)


def build_parser() -> argparse.ArgumentParser:
    """Create the argument parser for the collector CLI.

    :return: configured ``ArgumentParser`` instance
    """
    parser = argparse.ArgumentParser(
        prog="python -m etl.afir.collector.main",
        description="Collect AFIR charging infrastructure packages from Mobilithek.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single collection cycle and exit.",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Directory for raw data, state and logs (overrides AFIR_DATA_DIR).",
    )
    return parser


def resolve_data_dir(cli_data_dir: Path | None) -> Path:
    """Resolve the collector data directory from CLI option or environment.

    :param cli_data_dir: value passed via ``--data-dir``, or ``None``
    :return: resolved data directory path
    """
    return load_config(data_dir=cli_data_dir).data_dir


def _seconds_until_next_tick(current: datetime, poll_seconds: int) -> float:
    """Compute seconds until the next clock-aligned poll boundary.

    Using integer floor division avoids float-division rounding near multiples
    and prevents cumulative drift across cycles.

    :param current: current timezone-aware timestamp
    :param poll_seconds: polling period in seconds (at least 1)
    :return: positive delay in seconds, in ``(0, poll_seconds]``
    """
    ts = current.timestamp()
    next_tick = (math.floor(ts) // poll_seconds + 1) * poll_seconds
    return next_tick - ts


def _is_due(
    sub: Subscription,
    run_at: datetime,
    backoffs: Mapping[str, _BackoffState],
    last_static_poll: Mapping[str, datetime],
) -> bool:
    """Return whether a pull subscription should be polled in this cycle.

    :param sub: pull subscription to check
    :param run_at: start time of the current cycle (timezone-aware)
    :param backoffs: active 404 backoff states keyed by ``subscription_id``
    :param last_static_poll: last poll time of static subscriptions
    :return: ``True`` if the subscription is due now
    """
    backoff = backoffs.get(sub.subscription_id)
    if backoff is not None and run_at < backoff.pause_until:
        return False
    if sub.kind == "stat":
        last_run = last_static_poll.get(sub.subscription_id)
        if last_run is not None and run_at - last_run < STATIC_POLL_INTERVAL:
            return False
    return True


def _update_backoff(
    sub: Subscription,
    outcome: str,
    run_at: datetime,
    backoffs: dict[str, _BackoffState],
) -> None:
    """Update the 404 backoff state of one subscription after a cycle.

    On ``unavailable`` (404), pauses exponentially: 5, 10, 20, 40, 60 min
    (capped at 60 min). Logs an expiry warning after 24 h of continuous 404s.
    Any other outcome clears an active backoff.

    :param sub: subscription that was polled
    :param outcome: ``final_outcome`` of the drain
    :param run_at: start time of the cycle
    :param backoffs: mutable backoff table keyed by ``subscription_id``
    :return: ``None``
    """
    if outcome != "unavailable":
        if backoffs.pop(sub.subscription_id, None) is not None:
            logger.info(
                "Subscription %r (offer_id=%s) recovered from 404 pause",
                sub.operator,
                sub.offer_id,
            )
        return

    previous = backoffs.get(sub.subscription_id)
    if previous is None:
        first_unavailable_at = run_at
        pause_minutes = BACKOFF_INITIAL_MINUTES
    else:
        first_unavailable_at = previous.first_unavailable_at
        pause_minutes = min(previous.pause_minutes * 2, BACKOFF_MAX_MINUTES)

    pause_until = run_at + timedelta(minutes=pause_minutes)
    backoffs[sub.subscription_id] = _BackoffState(
        first_unavailable_at=first_unavailable_at,
        pause_until=pause_until,
        pause_minutes=pause_minutes,
    )

    elapsed = run_at - first_unavailable_at
    if elapsed >= UNAVAILABLE_WARN_AFTER:
        logger.warning(
            "Subscription %r (offer_id=%s) returned 404 continuously for %.1f h; "
            "subscription may have expired (pausing %d min)",
            sub.operator,
            sub.offer_id,
            elapsed.total_seconds() / 3600,
            pause_minutes,
        )
    else:
        logger.warning(
            "Subscription %r (offer_id=%s) unavailable (404); pausing for %d min",
            sub.operator,
            sub.offer_id,
            pause_minutes,
        )


def _disk_usage_target(path: Path) -> Path:
    """Return ``path`` or its nearest existing ancestor for ``shutil.disk_usage``.

    :param path: configured data directory
    :return: existing path on the target filesystem
    """
    candidate = path
    while not candidate.exists() and candidate.parent != candidate:
        candidate = candidate.parent
    return candidate


def low_disk_error(
    data_dir: Path,
    min_free_gb: float,
    *,
    skipped: str,
    setting: str = "AFIR_MIN_FREE_GB",
) -> str | None:
    """Check whether free space on ``data_dir`` is below ``min_free_gb``.

    Logs a clear warning whenever free space is below the configured threshold
    (or cannot be determined) so operators spot storage pressure on every cycle.

    :param data_dir: configured data directory
    :param min_free_gb: minimum free space in GiB
    :param skipped: description of the action being skipped for the warning
    :param setting: name of the threshold variable shown in the warning
    :return: short error string when space is too low or unknown, otherwise ``None``
    """
    try:
        target = _disk_usage_target(data_dir)
        free_bytes = shutil.disk_usage(target).free
    except OSError as exc:
        logger.warning(
            "Disk space check failed for %s (%s); %s",
            data_dir,
            exc,
            skipped,
        )
        return f"disk space check failed: {type(exc).__name__}"

    if free_bytes >= min_free_gb * BYTES_PER_GB:
        return None

    free_gb = free_bytes / BYTES_PER_GB
    logger.warning(
        "Low disk space on %s: %.2f GiB free, below %s (%.2f GiB); %s",
        data_dir,
        free_gb,
        setting,
        min_free_gb,
        skipped,
    )
    return f"low disk space ({free_gb:.2f} GiB free < {min_free_gb:g} GiB)"


def _low_disk_error(config: CollectorConfig) -> str | None:
    """Check disk space before the collector writes raw data or updates cursors.

    :param config: collector settings
    :return: short error string for the fetch log, or ``None`` if writes can proceed
    """
    return low_disk_error(
        config.data_dir,
        config.min_free_gb,
        skipped="skipping raw writes and keeping cursors unchanged",
    )


def drain_subscription(
    sub: Subscription,
    config: CollectorConfig,
    *,
    fetch_fn: Fetcher = fetch_one,
    now: Clock = _utc_now,
    cursor_lock: threading.Lock | None = None,
    stop_event: threading.Event | None = None,
) -> FetchLogResult | None:
    """Drain all buffered packages of one subscription sequentially.

    Follows the cursor ordering contract: each ``data`` package is written to
    raw storage before its cursor is saved. Errors are caught and returned as
    ``final_outcome="error"`` so one failing subscription never aborts others.

    :param sub: subscription to drain
    :param config: collector settings
    :param fetch_fn: single-request function; injectable for offline tests
    :param now: UTC clock callable; injectable for deterministic tests
    :param cursor_lock: lock serializing access to ``cursor.json`` across
        worker threads; a fresh lock is created if omitted
    :param stop_event: shutdown signal; stops cleanly after finishing the
        in-flight package
    :return: fetch log entry for this subscription, or ``None`` if shutdown was
        already requested before starting
    """
    if stop_event is not None and stop_event.is_set():
        return None

    lock = cursor_lock if cursor_lock is not None else threading.Lock()
    reset = False
    packages = 0
    total_bytes = 0
    last_modified: str | None = None
    http_status: int | None = None

    def _entry(final_outcome: str, error: str | None = None) -> FetchLogResult:
        return FetchLogResult(
            offer_id=sub.offer_id,
            subscription_id=sub.subscription_id,
            kind=sub.kind,
            final_outcome=final_outcome,
            packages=packages,
            reset=reset,
            http_status=http_status,
            last_modified=last_modified,
            bytes=total_bytes,
            error=error,
        )

    try:
        # Check disk space before touching cursors: ``load_cursor`` would drop
        # an expired cursor even if raw writes are paused.
        disk_error = _low_disk_error(config)
        if disk_error is not None:
            return _entry("error", disk_error)

        with lock:
            lookup = load_cursor(sub, config, now=now())
        cursor = lookup.cursor
        reset = lookup.reset

        while True:
            result = fetch_fn(sub, cursor, config)
            http_status = result.http_status

            if result.outcome == "data":
                disk_error = _low_disk_error(config)
                if disk_error is not None:
                    return _entry("error", disk_error)
                fetched_at = now()
                append_raw(config.data_dir, sub, result, fetched_at)
                packages += 1
                total_bytes += len(result.body or b"")
                last_modified = result.last_modified

                with lock:
                    saved = save_cursor(sub, result, config, now=fetched_at)
                if not saved:
                    # Without an updated cursor the next request would repeat
                    # the same package up to max_packages_per_drain times.
                    return _entry(
                        "error",
                        "missing ETag and Last-Modified headers; cursor not updated",
                    )
                cursor = Cursor(result.last_modified, result.etag)
                if packages >= config.max_packages_per_drain or (
                    stop_event is not None and stop_event.is_set()
                ):
                    return _entry("limit")
                continue

            if result.outcome in ("not_modified", "empty"):
                with lock:
                    touch_cursor(sub, config, now=now())
                return _entry(result.outcome)

            # unavailable (404) or error: preserve the existing cursor untouched.
            return _entry(result.outcome, result.message or None)
    except Exception as exc:
        logger.error(
            "Failed to drain subscription %r (offer_id=%s): %s: %s",
            sub.operator,
            sub.offer_id,
            type(exc).__name__,
            exc,
        )
        return _entry("error", f"{type(exc).__name__}: {exc}")


def _log_cycle_summary(results: Sequence[FetchLogResult], skipped: int) -> None:
    """Emit one summary log line with counters for a completed cycle.

    :param results: fetch log entries produced in the cycle
    :param skipped: number of pull subscriptions skipped (static interval,
        404 backoff or shutdown)
    :return: ``None``
    """
    packages = sum(item.packages for item in results)
    total_bytes = sum(item.bytes for item in results)
    errors = sum(1 for item in results if item.final_outcome == "error")
    unavailable = sum(1 for item in results if item.final_outcome == "unavailable")
    limits = sum(1 for item in results if item.final_outcome == "limit")
    resets = sum(1 for item in results if item.reset)
    logger.info(
        "Cycle finished: polled=%d skipped=%d packages=%d bytes=%d "
        "errors=%d unavailable=%d limit=%d resets=%d",
        len(results),
        skipped,
        packages,
        total_bytes,
        errors,
        unavailable,
        limits,
        resets,
    )


def run_loop(
    config: CollectorConfig,
    subscriptions: Sequence[Subscription],
    *,
    once: bool = False,
    fetch_fn: Fetcher = fetch_one,
    now: Clock = _utc_now,
    wait: Waiter | None = None,
    stop_event: threading.Event | None = None,
    max_workers: int = MAX_WORKERS,
) -> int:
    """Run the collector polling loop until ``stop_event`` is set or once.

    Skips ``push`` subscriptions (handled by receiver #96). Dynamic ``pull``
    subscriptions run every cycle; static ``pull`` subscriptions run at start
    and then at most once per hour. Writes one fetch log line and logs one
    counter summary at the end of every cycle.

    :param config: collector settings
    :param subscriptions: validated subscriptions (``push`` entries are ignored)
    :param once: if ``True``, execute exactly one cycle and return
    :param fetch_fn: single-request function; injectable for offline tests
    :param now: UTC clock callable; injectable for deterministic tests
    :param wait: sleep callable receiving the delay in seconds; defaults to
        ``stop_event.wait`` so shutdown wakes the sleep immediately
    :param stop_event: shutdown signal; a fresh event is created if omitted
    :param max_workers: maximum number of subscriptions drained in parallel
    :return: number of completed cycles
    """
    pull_subs = [sub for sub in subscriptions if sub.mode == "pull"]
    stop = stop_event if stop_event is not None else threading.Event()
    waiter = wait if wait is not None else stop.wait
    cursor_lock = threading.Lock()
    backoffs: dict[str, _BackoffState] = {}
    last_static_poll: dict[str, datetime] = {}
    cycles = 0

    with ThreadPoolExecutor(max_workers=max(1, max_workers)) as executor:
        while not stop.is_set():
            run_at = now()
            due = [
                sub
                for sub in pull_subs
                if _is_due(sub, run_at, backoffs, last_static_poll)
            ]

            disk_error = _low_disk_error(config)
            if disk_error is not None:
                results = [
                    FetchLogResult(
                        offer_id=sub.offer_id,
                        subscription_id=sub.subscription_id,
                        kind=sub.kind,
                        final_outcome="error",
                        error=disk_error,
                    )
                    for sub in due
                ]
            else:
                futures = [
                    (
                        sub,
                        executor.submit(
                            drain_subscription,
                            sub,
                            config,
                            fetch_fn=fetch_fn,
                            now=now,
                            cursor_lock=cursor_lock,
                            stop_event=stop,
                        ),
                    )
                    for sub in due
                ]

                results = []
                for sub, future in futures:
                    outcome = future.result()
                    if outcome is None:
                        continue
                    results.append(outcome)
                    if sub.kind == "stat":
                        last_static_poll[sub.subscription_id] = run_at
                    _update_backoff(sub, outcome.final_outcome, run_at, backoffs)

            try:
                append_fetchlog(config.data_dir, run_at, results)
            except OSError as exc:
                logger.error("Failed to write fetch log: %s", exc)

            _log_cycle_summary(results, skipped=len(pull_subs) - len(results))
            cycles += 1

            if once or stop.is_set():
                break

            delay = _seconds_until_next_tick(now(), config.poll_seconds)
            waiter(delay)

    return cycles


def _install_signal_handlers(
    stop_event: threading.Event,
) -> dict[int, object]:
    """Register ``SIGTERM`` and ``SIGINT`` handlers when on the main thread.

    The handler only sets ``stop_event`` (avoiding logging inside signal
    context, which could deadlock on logging locks).

    :param stop_event: event set when a termination signal arrives
    :return: previous handlers to pass to :func:`_restore_signal_handlers`
    """
    if threading.current_thread() is not threading.main_thread():
        return {}

    def _handle_stop(signum: int, _frame: FrameType | None) -> None:
        stop_event.set()

    previous: dict[int, object] = {}
    for sig in (signal.SIGTERM, signal.SIGINT):
        previous[sig] = signal.getsignal(sig)
        signal.signal(sig, _handle_stop)
    return previous


def _restore_signal_handlers(previous: Mapping[int, object]) -> None:
    """Restore signal handlers saved by :func:`_install_signal_handlers`.

    :param previous: mapping from signal number to previous handler
    :return: ``None``
    """
    for sig, handler in previous.items():
        signal.signal(sig, handler)


def main(
    argv: Sequence[str] | None = None,
    *,
    fetch_fn: Fetcher = fetch_one,
    now: Clock = _utc_now,
    wait: Waiter | None = None,
) -> int:
    """Run the AFIR Mobilithek pull collector CLI.

    :param argv: optional argument list; defaults to ``sys.argv[1:]``
    :param fetch_fn: single-request function; injectable for offline tests
    :param now: UTC clock callable; injectable for deterministic tests
    :param wait: sleep callable; injectable for deterministic tests
    :return: process exit code (``0`` on clean exit, ``2`` on invalid config)
    """
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    try:
        config = load_config(data_dir=args.data_dir)
        subscriptions = load_subscriptions(config.subscriptions_file)
    except ConfigError as exc:
        logger.error("Invalid configuration: %s", exc)
        return 2

    pull_count = sum(1 for sub in subscriptions if sub.mode == "pull")
    push_count = len(subscriptions) - pull_count
    logger.info(
        "AFIR collector started (once=%s, data_dir=%s, pull=%d, push_skipped=%d, "
        "poll_seconds=%d, max_packages_per_drain=%d, request_timeout_seconds=%g)",
        args.once,
        config.data_dir,
        pull_count,
        push_count,
        config.poll_seconds,
        config.max_packages_per_drain,
        config.request_timeout_seconds,
    )

    stop_event = threading.Event()
    previous_handlers = _install_signal_handlers(stop_event)
    try:
        run_loop(
            config,
            subscriptions,
            once=args.once,
            fetch_fn=fetch_fn,
            now=now,
            wait=wait,
            stop_event=stop_event,
        )
    finally:
        _restore_signal_handlers(previous_handlers)

    if stop_event.is_set():
        logger.info("AFIR collector stopped cleanly after shutdown signal")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
