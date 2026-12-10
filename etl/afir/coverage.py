"""Feed coverage and delta-chain gap detection from the AFIR fetch log.

Outages of the collector, push receiver, or Mobilithek feed must not be counted
as ``available`` in daily metrics (#79), and breaks in the delta chain must be
flagged for event reconstruction (#77).

All calendar days are bounded in ``Europe/Berlin`` (yielding 1380, 1440, or
1500 minutes on DST transition and normal days), while all returned timestamps
are normalized to UTC.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from etl.afir.collector.config import load_config
from etl.afir.collector.fetchlog import FETCHLOG_DIR, iter_fetchlog

__all__ = [
    "ALIVE_COLUMNS",
    "ALIVE_OUTCOMES",
    "FAILED_OUTCOMES",
    "BERLIN_TZ",
    "GAP_COLUMNS",
    "alive_minutes",
    "day_bounds_utc",
    "gaps",
    "load_fetchlog",
]

logger = logging.getLogger(__name__)

BERLIN_TZ = ZoneInfo("Europe/Berlin")

ALIVE_COLUMNS = ["offer_id", "minute", "alive"]
GAP_COLUMNS = ["offer_id", "gap_start", "gap_end"]

# Outcomes proving the collector drained or actively processed the feed.
ALIVE_OUTCOMES = frozenset({"not_modified", "limit"})
# Outcomes of a failed drain; filling never bridges a minute with one of these.
FAILED_OUTCOMES = frozenset({"empty", "unavailable", "error"})


def day_bounds_utc(day: date | str) -> tuple[datetime, datetime]:
    """Return the half-open UTC interval ``[start_utc, end_utc)`` for a Berlin day.

    :param day: calendar date in ``Europe/Berlin`` (``date`` or ISO ``YYYY-MM-DD``)
    :return: ``(start_utc, end_utc)`` in UTC; spans 23, 24, or 25 hours
    :raises TypeError: if ``day`` is a ``datetime`` or neither ``date`` nor ``str``
    :raises ValueError: if a string ``day`` is not a valid ISO calendar date
    """
    if isinstance(day, str):
        parsed = date.fromisoformat(day)
    elif isinstance(day, date) and not isinstance(day, datetime):
        parsed = day
    else:
        raise TypeError(
            "day must be a datetime.date or ISO YYYY-MM-DD string, "
            f"got {type(day).__name__}"
        )

    next_day = parsed + timedelta(days=1)
    start_local = datetime(parsed.year, parsed.month, parsed.day, tzinfo=BERLIN_TZ)
    end_local = datetime(next_day.year, next_day.month, next_day.day, tzinfo=BERLIN_TZ)
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


def load_fetchlog(
    data_dir: Path | str, day: date | str, margin_minutes: int = 0
) -> list[dict[str, Any]]:
    """Load all fetch log records covering one ``Europe/Berlin`` calendar day.

    Iterates every UTC hourly file ``raw/afir/fetchlog/date=YYYY-MM-DD/HHZ.jsonl``
    whose hour falls in the Berlin day (23, 24, or 25 files across the UTC date
    boundary). Missing hourly files are skipped quietly and treated as outages
    by :func:`alive_minutes` and :func:`gaps`. With ``margin_minutes`` the
    hourly files of that many minutes before and after the day are read too,
    so :func:`alive_minutes` can bridge pull intervals across midnight; all
    other consumers filter records to the day bounds themselves.

    :param data_dir: pipeline data directory containing ``raw/afir/fetchlog``
    :param day: calendar date in ``Europe/Berlin`` (``date`` or ISO ``YYYY-MM-DD``)
    :param margin_minutes: extra minutes to read before and after the day
    :return: list of decoded fetch log records in chronological file/write order
    :raises ValueError: if ``margin_minutes`` is negative
    """
    if margin_minutes < 0:
        raise ValueError(f"margin_minutes must be >= 0, got {margin_minutes}")
    start_utc, end_utc = day_bounds_utc(day)
    margin = timedelta(minutes=margin_minutes)
    start_utc -= margin
    end_utc += margin
    base_dir = Path(data_dir) / FETCHLOG_DIR
    records: list[dict[str, Any]] = []

    hour = start_utc.replace(minute=0, second=0, microsecond=0)
    while hour < end_utc:
        path = base_dir / f"date={hour:%Y-%m-%d}" / f"{hour:%H}Z.jsonl"
        if path.is_file():
            records.extend(iter_fetchlog(path))
        hour += timedelta(hours=1)
    return records


def _parse_run_at(raw_value: object) -> datetime | None:
    """Parse a timezone-aware ``run_at`` timestamp into UTC.

    :param raw_value: ISO-8601 string or timezone-aware ``datetime``
    :return: UTC ``datetime``, or ``None`` with a warning if invalid or naive
    """
    if isinstance(raw_value, datetime):
        parsed = raw_value
    elif isinstance(raw_value, str) and raw_value.strip():
        try:
            parsed = datetime.fromisoformat(raw_value.strip())
        except ValueError:
            logger.warning("Skipping fetchlog record with invalid run_at=%r", raw_value)
            return None
    else:
        logger.warning("Skipping fetchlog record with missing run_at=%r", raw_value)
        return None

    if parsed.tzinfo is None:
        logger.warning("Skipping fetchlog record with naive run_at=%r", raw_value)
        return None
    return parsed.astimezone(timezone.utc)


def _mark_minute(
    seen_minutes: dict[str, set[int]] | None,
    failed_by_offer: dict[str, list[bool]] | None,
    offer_id: str,
    minute_idx: int,
    n_minutes: int,
    *,
    failed: bool,
) -> None:
    """Record that an offer appears in a minute and whether that minute failed.

    :param seen_minutes: optional per-offer set of minute indexes, updated in place
    :param failed_by_offer: optional per-offer failed-minute grid, updated in place
    :param offer_id: offer identifier
    :param minute_idx: minute index inside the scanned window
    :param n_minutes: length of the scanned window in minutes
    :param failed: whether the minute must not be bridged
    :return: ``None``
    """
    if seen_minutes is not None:
        seen_minutes.setdefault(offer_id, set()).add(minute_idx)
    if failed and failed_by_offer is not None:
        failed_by_offer.setdefault(offer_id, [False] * n_minutes)[minute_idx] = True


def _collect_day_state(
    fetchlog: Iterable[Mapping[str, Any]],
    start_utc: datetime,
    end_utc: datetime,
    failed_by_offer: dict[str, list[bool]] | None = None,
    seen_minutes: dict[str, set[int]] | None = None,
    quiet_push_alive: bool = False,
) -> tuple[dict[str, list[bool]], dict[str, list[datetime]]]:
    """Scan fetch log records once into per-offer alive grids and reset times.

    Static subscriptions (``kind == "stat"``) are polled hourly and have no
    status stream, so they are ignored here. Push receiver heartbeats
    (``source == "receiver"``) mark a listed offer alive for that minute when
    ``alive`` is ``True`` and at least one package of the offer was stored.
    Minutes without packages are quiet, not alive: the Mobilithek pauses a
    push subscription after a failed delivery while the receiver stays up, so
    only :func:`_fill_pull_intervals` may bridge them, like the minutes
    between two pull drains. :func:`gaps` passes ``quiet_push_alive=True``:
    a push pause is no chain break, because after it the Mobilithek either
    delivers the whole buffer or starts again with a snapshot.

    :param fetchlog: iterable of fetch log record mappings
    :param start_utc: inclusive UTC start of the scanned window
    :param end_utc: exclusive UTC end of the scanned window
    :param failed_by_offer: optional dict filled in place with a per-minute
        grid per offer of failed pull drains (:data:`FAILED_OUTCOMES`),
        heartbeats with ``alive != True`` and cursor resets; filling never
        bridges into such a minute
    :param seen_minutes: optional dict filled in place with the minute indexes
        at which each offer appears in the log
    :param quiet_push_alive: whether an ``alive`` heartbeat with ``0``
        packages still marks the offer alive
    :return: ``(alive_by_offer, resets_by_offer)`` for all dynamic offers seen
        within ``[start_utc, end_utc)``
    """
    n_minutes = int((end_utc - start_utc).total_seconds()) // 60
    alive_by_offer: defaultdict[str, list[bool]] = defaultdict(
        lambda: [False] * n_minutes
    )
    resets_by_offer: defaultdict[str, list[datetime]] = defaultdict(list)

    for record in fetchlog:
        if not isinstance(record, Mapping):
            continue
        run_utc = _parse_run_at(record.get("run_at"))
        if run_utc is None or not (start_utc <= run_utc < end_utc):
            continue

        minute_idx = int((run_utc - start_utc).total_seconds()) // 60

        if record.get("source") == "receiver":
            packages = record.get("packages")
            if not isinstance(packages, Mapping):
                continue
            is_alive = record.get("alive") is True
            for raw_offer_id, count in packages.items():
                if not isinstance(raw_offer_id, str) or not raw_offer_id.strip():
                    continue
                offer_id = raw_offer_id.strip()
                flags = alive_by_offer[offer_id]
                has_packages = (
                    isinstance(count, int) and not isinstance(count, bool) and count > 0
                )
                if is_alive and (has_packages or quiet_push_alive):
                    flags[minute_idx] = True
                _mark_minute(
                    seen_minutes,
                    failed_by_offer,
                    offer_id,
                    minute_idx,
                    n_minutes,
                    failed=not is_alive,
                )
            continue

        results = record.get("results")
        if not isinstance(results, list):
            continue
        for entry in results:
            if not isinstance(entry, Mapping):
                continue
            # Static feeds are only polled hourly and do not carry status deltas.
            if entry.get("kind") == "stat":
                continue
            raw_offer_id = entry.get("offer_id")
            if not isinstance(raw_offer_id, str) or not raw_offer_id.strip():
                continue
            offer_id = raw_offer_id.strip()
            flags = alive_by_offer[offer_id]
            outcome = entry.get("final_outcome")
            if outcome in ALIVE_OUTCOMES:
                flags[minute_idx] = True
            _mark_minute(
                seen_minutes,
                failed_by_offer,
                offer_id,
                minute_idx,
                n_minutes,
                failed=outcome in FAILED_OUTCOMES or entry.get("reset") is True,
            )
            if entry.get("reset") is True:
                resets_by_offer[offer_id].append(run_utc)

    return dict(alive_by_offer), dict(resets_by_offer)


def _fill_pull_intervals(
    flags: list[bool], failed: list[bool] | None, max_interval_min: int
) -> list[bool]:
    """Mark minutes between two alive minutes as alive if the interval is short.

    A pull cycle over all subscriptions takes several minutes, so a feed is
    only logged once per cycle. As long as two successful drains are at most
    ``max_interval_min`` minutes apart, the Mobilithek buffers every package in
    between and the delta chain stays intact (see :func:`gaps`), so the status
    of every minute in between is known. Intervals containing a failed drain
    (:data:`FAILED_OUTCOMES`), a heartbeat with ``alive != True`` or a cursor
    reset are not bridged.

    :param flags: per-minute alive flags from the fetch log
    :param failed: per-minute failed-drain flags, or ``None``
    :param max_interval_min: longest bridged distance between two alive minutes
    :return: new list of filled alive flags
    """
    filled = list(flags)
    previous: int | None = None
    for idx, is_alive in enumerate(flags):
        if failed is not None and failed[idx]:
            # A failed drain or a cursor reset ends the bridgeable interval;
            # an alive minute with a reset can still start the next one.
            previous = idx if is_alive else None
            continue
        if not is_alive:
            continue
        if previous is not None and 1 < idx - previous <= max_interval_min:
            for between in range(previous + 1, idx):
                filled[between] = True
        previous = idx
    return filled


def alive_minutes(
    fetchlog: Iterable[Mapping[str, Any]],
    day: date | str,
    cursor_max_age_min: int | None = None,
) -> pd.DataFrame:
    """Compute minute-level feed availability per offer for one Berlin day.

    A minute is ``alive = True`` for an offer if at least one collector run in
    that UTC minute ended with ``final_outcome`` in ``{"not_modified", "limit"}``,
    or if a push receiver heartbeat with ``alive = True`` counted at least one
    package of the offer in that minute. Minutes between two such alive minutes
    are alive too when the
    two are at most ``AFIR_CURSOR_MAX_AGE_MIN`` minutes apart and no failed
    drain (``empty``, ``unavailable``, ``error``) lies in between: a pull cycle
    takes several minutes, and the Mobilithek buffers packages meanwhile, so
    the delta chain is intact (#78 follow-up). Minutes of failed drains, longer
    silences and minutes without any log record are ``alive = False``.

    Records from up to ``AFIR_CURSOR_MAX_AGE_MIN`` minutes before and after the
    day (see ``margin_minutes`` of :func:`load_fetchlog`) bridge intervals
    across midnight; only offers with a record inside the day are returned.

    :param fetchlog: iterable of fetch log records (e.g. from :func:`load_fetchlog`)
    :param day: calendar date in ``Europe/Berlin`` (``date`` or ISO ``YYYY-MM-DD``)
    :param cursor_max_age_min: optional override for ``AFIR_CURSOR_MAX_AGE_MIN``
    :return: DataFrame with columns ``offer_id``, ``minute`` (UTC
        ``datetime64[ns, UTC]``), and ``alive`` (``bool``), sorted by
        ``offer_id`` and ``minute``
    :raises ValueError: if ``cursor_max_age_min`` is invalid
    """
    max_age_min = _resolve_max_gap_minutes(cursor_max_age_min)
    start_utc, end_utc = day_bounds_utc(day)
    n_day = int((end_utc - start_utc).total_seconds()) // 60
    margin = timedelta(minutes=max_age_min)
    failed_ext: dict[str, list[bool]] = {}
    seen: dict[str, set[int]] = {}
    alive_ext, _ = _collect_day_state(
        fetchlog, start_utc - margin, end_utc + margin, failed_ext, seen
    )
    alive_by_offer: dict[str, list[bool]] = {}
    for offer_id, flags in alive_ext.items():
        if not any(max_age_min <= idx < max_age_min + n_day for idx in seen[offer_id]):
            continue
        filled = _fill_pull_intervals(flags, failed_ext.get(offer_id), max_age_min)
        alive_by_offer[offer_id] = filled[max_age_min : max_age_min + n_day]

    if not alive_by_offer:
        return pd.DataFrame(
            {
                "offer_id": pd.Series(dtype="object"),
                "minute": pd.Series(dtype="datetime64[ns, UTC]"),
                "alive": pd.Series(dtype="bool"),
            }
        )

    minutes = pd.date_range(start_utc, end_utc, freq="1min", inclusive="left")
    n_minutes = len(minutes)
    offer_ids = sorted(alive_by_offer)

    offers_col: list[str] = []
    alive_col: list[bool] = []
    for offer_id in offer_ids:
        offers_col.extend([offer_id] * n_minutes)
        alive_col.extend(alive_by_offer[offer_id])

    return pd.DataFrame(
        {
            "offer_id": pd.Series(offers_col, dtype="object"),
            "minute": pd.DatetimeIndex(
                minutes.tolist() * len(offer_ids),
                tz="UTC",
            ),
            "alive": pd.Series(alive_col, dtype="bool"),
        }
    )


def _resolve_max_gap_minutes(cursor_max_age_min: int | None) -> int:
    """Resolve and validate the outage threshold in minutes.

    :param cursor_max_age_min: explicit threshold in minutes, or ``None`` to
        read ``AFIR_CURSOR_MAX_AGE_MIN`` via :func:`load_config`
    :return: positive integer threshold in minutes
    :raises ValueError: if ``cursor_max_age_min`` is not an integer >= 1
    """
    if cursor_max_age_min is None:
        return load_config().cursor_max_age_min
    if isinstance(cursor_max_age_min, bool) or not isinstance(cursor_max_age_min, int):
        raise ValueError(
            "cursor_max_age_min must be a positive integer, "
            f"got {cursor_max_age_min!r}"
        )
    if cursor_max_age_min < 1:
        raise ValueError(
            f"cursor_max_age_min must be at least 1, got {cursor_max_age_min}"
        )
    return cursor_max_age_min


def _merge_intervals(
    intervals: list[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
    """Sort and merge overlapping or touching ``[start, end]`` intervals.

    :param intervals: list of ``(start, end)`` UTC datetime tuples
    :return: sorted list of disjoint intervals
    """
    if not intervals:
        return []
    ordered = sorted(intervals)
    merged: list[tuple[datetime, datetime]] = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def gaps(
    fetchlog: Iterable[Mapping[str, Any]],
    day: date | str,
    cursor_max_age_min: int | None = None,
) -> pd.DataFrame:
    """Detect delta-chain gaps per offer for one ``Europe/Berlin`` calendar day.

    A gap is emitted for:

    - every contiguous outage (consecutive minutes with ``alive = False``)
      strictly longer than ``AFIR_CURSOR_MAX_AGE_MIN`` (default 60 minutes),
      as ``[first_outage_minute, last_outage_minute + 1 min]``, and
    - every collector run with ``reset = True``, as ``[run_at, run_at]``.

    Overlapping or touching intervals for the same offer are merged (for
    example, a cursor reset logged at the exact recovery minute of a long
    outage).

    :param fetchlog: iterable of fetch log records (e.g. from :func:`load_fetchlog`)
    :param day: calendar date in ``Europe/Berlin`` (``date`` or ISO ``YYYY-MM-DD``)
    :param cursor_max_age_min: optional override for ``AFIR_CURSOR_MAX_AGE_MIN``
    :return: DataFrame with columns ``offer_id``, ``gap_start`` (UTC), and
        ``gap_end`` (UTC), sorted by ``offer_id``, ``gap_start``, ``gap_end``
    :raises ValueError: if ``cursor_max_age_min`` is invalid
    """
    max_age_min = _resolve_max_gap_minutes(cursor_max_age_min)
    start_utc, end_utc = day_bounds_utc(day)
    alive_by_offer, resets_by_offer = _collect_day_state(
        fetchlog, start_utc, end_utc, quiet_push_alive=True
    )

    offer_col: list[str] = []
    start_col: list[datetime] = []
    end_col: list[datetime] = []

    for offer_id in sorted(alive_by_offer):
        flags = alive_by_offer[offer_id]
        n_minutes = len(flags)
        intervals: list[tuple[datetime, datetime]] = []

        idx = 0
        while idx < n_minutes:
            if flags[idx]:
                idx += 1
                continue
            run_start = idx
            while idx < n_minutes and not flags[idx]:
                idx += 1
            if idx - run_start > max_age_min:
                intervals.append(
                    (
                        start_utc + timedelta(minutes=run_start),
                        start_utc + timedelta(minutes=idx),
                    )
                )

        for reset_at in resets_by_offer.get(offer_id, ()):
            intervals.append((reset_at, reset_at))

        for gap_start, gap_end in _merge_intervals(intervals):
            offer_col.append(offer_id)
            start_col.append(gap_start)
            end_col.append(gap_end)

    if not offer_col:
        return pd.DataFrame(
            {
                "offer_id": pd.Series(dtype="object"),
                "gap_start": pd.Series(dtype="datetime64[ns, UTC]"),
                "gap_end": pd.Series(dtype="datetime64[ns, UTC]"),
            }
        )

    return pd.DataFrame(
        {
            "offer_id": pd.Series(offer_col, dtype="object"),
            "gap_start": pd.DatetimeIndex(start_col, tz="UTC"),
            "gap_end": pd.DatetimeIndex(end_col, tz="UTC"),
        }
    )
