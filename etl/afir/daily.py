"""Daily minutes, utilization and occupancy per charging point (#79, #80).

The core of the daily AFIR aggregation: turn the state changes from
:mod:`etl.afir.events` (#77) and the feed availability from
:mod:`etl.afir.coverage` (#78) into the minutes each charging point spent in
each status class on one ``Europe/Berlin`` calendar day, plus the utilization
and the number of charging sessions (comparable with the OBELIS aggregate).
"""

from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd

from etl.afir.coverage import BERLIN_TZ, day_bounds_utc
from etl.afir.status import STATUS_CLASSES

__all__ = [
    "CHARGING_STATUSES",
    "DAILY_COLUMNS",
    "DAILY_MINUTE_COLUMNS",
    "state_minutes",
]

_KEY = ["offer_id", "evse_id"]
_NS_PER_MIN = 60 * 10**9
# "unknown" is the last status class; it is what remains after the known ones.
_KNOWN_CLASSES = STATUS_CLASSES[:-1]
_MINUTE_COLUMNS = [f"{status}_min" for status in STATUS_CLASSES]
DAILY_MINUTE_COLUMNS = ["evse_id", "offer_id", *_MINUTE_COLUMNS, "coverage_pct"]
DAILY_COLUMNS = [
    *DAILY_MINUTE_COLUMNS,
    "utilization_pct",
    "utilization_0622_pct",
    "occupancy_count",
]
# Raw statuses that mean a car is charging. ``reserved`` and ``blocked`` are in
# the class ``occupied`` but nobody charges. Tesla reports ``occupied`` instead
# of ``charging`` (see :mod:`etl.afir.status`).
CHARGING_STATUSES = frozenset({"charging", "occupied"})
_MIN_CHARGING_NS = 30 * 10**9
_DAYTIME_HOURS = (6, 22)


def _initial_rows(keys: pd.DataFrame, carried: pd.DataFrame) -> pd.DataFrame:
    """Create the day-start state of every charging point.

    The last state of the previous day counts only if its delta chain was
    valid. A point without carry-in starts ``unknown`` and invalid, so it
    stays ``unknown`` until its first snapshot.

    :param keys: unique ``offer_id`` / ``evse_id`` pairs of the day
    :param carried: previous end state with ``status_class``, ``raw_status``
        and ``valid``
    :return: one row per pair with ``t`` = 0, ``status_class``, ``raw_status``
        and ``valid``
    """
    initial = keys.merge(
        carried[[*_KEY, "status_class", "raw_status", "valid"]], on=_KEY, how="left"
    )
    initial["status_class"] = initial["status_class"].fillna("unknown")
    initial["valid"] = initial["valid"].eq(True)
    return initial.assign(t=0)


def _alive_ns(
    timeline: pd.DataFrame, alive: pd.DataFrame, start: pd.Timestamp, n_minutes: int
) -> np.ndarray:
    """Measure how long the offer was alive during each state.

    :param timeline: states with their ``t`` and ``end`` in nanoseconds since
        the start of the day
    :param alive: ``alive_minutes`` result with ``offer_id``, ``minute``, ``alive``
    :param start: UTC start of the day
    :param n_minutes: length of the day in minutes
    :return: alive nanoseconds per timeline row; offers missing from ``alive``
        count as never alive
    """
    boundaries = np.arange(n_minutes + 1) * _NS_PER_MIN
    result = np.zeros(len(timeline), dtype="int64")
    up = alive.loc[alive["alive"].astype(bool)]
    index = (up["minute"] - start) // pd.Timedelta(minutes=1)
    for offer_id, minutes in index.groupby(up["offer_id"]):
        flags = np.zeros(n_minutes, dtype="int64")
        flags[minutes[(minutes >= 0) & (minutes < n_minutes)].to_numpy()] = 1
        # Alive time up to every instant; piecewise linear between the minute
        # boundaries, so state changes inside a minute are counted exactly.
        alive_until = np.concatenate(([0], flags.cumsum())) * _NS_PER_MIN
        rows = (timeline["offer_id"] == offer_id).to_numpy()
        result[rows] = np.rint(
            np.interp(timeline["end"].to_numpy()[rows], boundaries, alive_until)
            - np.interp(timeline["t"].to_numpy()[rows], boundaries, alive_until)
        )
    return result


def _round_to_minutes(nanoseconds: np.ndarray, day_minutes: int) -> np.ndarray:
    """Round each row to whole minutes so that it still sums to the day.

    Uses the largest-remainder method, so independent rounding cannot make a
    row one minute too long or too short.

    :param nanoseconds: ``(n, 4)`` time per status class, each row summing to
        the length of the day
    :param day_minutes: length of the day in minutes
    :return: whole minutes of the same shape, each row summing to ``day_minutes``
    """
    minutes = nanoseconds // _NS_PER_MIN
    missing = day_minutes - minutes.sum(axis=1)
    by_remainder = np.argsort(-(nanoseconds % _NS_PER_MIN), axis=1, kind="stable")
    rank = np.argsort(by_remainder, axis=1)
    return minutes + (rank < missing[:, None])


def _utilization_pct(
    timeline: pd.DataFrame, status: pd.Series, counted: pd.Series
) -> pd.Series:
    """Share of the known time in which a point was occupied.

    :param timeline: states with ``offer_id`` and ``evse_id``
    :param status: effective status class of each timeline row
    :param counted: alive nanoseconds of each row (0 for unknown rows)
    :return: ``occupied / (occupied + available) * 100`` per point; ``NaN``
        without any occupied or available time
    """
    parts = pd.DataFrame(
        {
            "occupied": counted.where(status == "occupied", 0),
            "available": counted.where(status == "available", 0),
        }
    )
    totals = parts.groupby([timeline["offer_id"], timeline["evse_id"]]).sum()
    known = totals["occupied"] + totals["available"]
    return (100 * totals["occupied"] / known).where(known > 0)


def _occupancy_count(timeline: pd.DataFrame, status: pd.Series) -> pd.Series:
    """Count the charging sessions that start on the day.

    A session is a run of charging states of one point. Time without a known
    state (gap, invalid chain) does not end it, so ``charging`` -> ``unknown``
    -> ``charging`` is one session. It counts when it starts with an observed
    change from a known state other than charging and charges for at least
    30 seconds (within the day). A session that continues from the carry-in, or
    that follows only unknown time, is not a change and does not count.

    :param timeline: sorted states with ``offer_id``, ``evse_id``,
        ``raw_status``, ``t`` and ``end``
    :param status: effective status class of each timeline row
    :return: sessions per point
    """
    charging = status.eq("occupied") & timeline["raw_status"].isin(CHARGING_STATUSES)
    keys = [timeline["offer_id"], timeline["evse_id"]]
    # 1 = charging, 0 = another known state, NaN = unknown; the state before
    # each row is the last known one, so unknown time is skipped.
    state = charging.astype(float).where(status != "unknown")
    previous = state.groupby(keys).ffill().groupby(keys).shift()
    session = (charging & (previous != 1)).groupby(keys).cumsum()
    charged = (timeline["end"] - timeline["t"]).where(charging, 0)
    length = charged.groupby([*keys, session]).transform("sum")
    counted = charging & (previous == 0) & (length >= _MIN_CHARGING_NS)
    return counted.groupby(keys).sum()


def state_minutes(
    events: pd.DataFrame,
    carry_in: pd.DataFrame | None,
    alive: pd.DataFrame,
    day: date | str,
) -> pd.DataFrame:
    """Count minutes, utilization and charging sessions of each point on one day.

    The day is the ``Europe/Berlin`` calendar day (1380, 1440, or 1500
    minutes). All calculation runs in UTC on exact timestamps and is rounded
    to minutes only at the end. A state lasts until the next event of the same
    point, so a state over midnight is split between the days. Time is
    ``unknown`` when

    - the point has no state yet: no valid carry-in and no snapshot so far,
    - a ``gap`` event broke the delta chain and no snapshot restored it (deltas
      in between are ignored), or
    - the offer was not alive in that minute (#78).

    Events of a point apply in their order in ``events``; one with an older
    ``ts`` than its predecessor starts when the predecessor did, and one from
    before the day sets the state at the start of the day. Only points with an
    ``evse_id`` count and events after the day are ignored. A point appears if
    it has an event or a carry-in row; a point known to neither has no row. A
    point is one ``evse_id`` of one offer.

    ``utilization_pct`` is ``occupied / (occupied + available) * 100`` and
    ``utilization_0622_pct`` the same for 06:00-22:00 local time (``NaN``
    without occupied or available time); both use the exact seconds before
    rounding. ``occupancy_count`` counts the sessions of the raw status
    ``charging`` (``occupied`` for Tesla) that start on the day and last at
    least 30 seconds, see :func:`_occupancy_count`.

    :param events: ``build_events`` events with ``offer_id``, ``evse_id``,
        ``ts``, ``status_class``, ``raw_status`` and ``source``
    :param carry_in: end state of the previous day (``build_events`` carry-out
        with ``raw_status`` and ``valid``), or ``None``
    :param alive: ``coverage.alive_minutes`` result; an offer missing from it
        was never alive
    :param day: calendar date in ``Europe/Berlin`` (``date`` or ISO string)
    :return: one row per offer and ``evse_id`` with :data:`DAILY_COLUMNS`;
        the four minute columns sum to the length of the day and
        ``coverage_pct`` is the share of minutes that are not ``unknown``
    """
    start_utc, end_utc = day_bounds_utc(day)
    start = pd.Timestamp(start_utc)
    day_minutes = int((end_utc - start_utc).total_seconds()) // 60
    day_ns = day_minutes * _NS_PER_MIN

    if carry_in is None:
        carry_in = pd.DataFrame(columns=[*_KEY, "status_class", "raw_status", "valid"])
    carried = carry_in[carry_in["evse_id"].notna()]
    # Earlier events stay: a package fetched after midnight can report a change
    # from before it, and only this day's run sees that package.
    changes = events.loc[
        events["evse_id"].notna() & (events["ts"] < pd.Timestamp(end_utc))
    ]
    keys = pd.concat([changes[_KEY], carried[_KEY]]).drop_duplicates()

    changes = pd.DataFrame(
        {
            **{
                column: changes[column]
                for column in [*_KEY, "status_class", "raw_status"]
            },
            "t": (changes["ts"] - start).astype("timedelta64[ns]").astype("int64"),
            # Only a snapshot restores and only a gap breaks the chain; a delta
            # keeps the validity it finds.
            "valid": changes["source"].map({"snapshot": True, "gap": False}),
        }
    )
    timeline = pd.concat([_initial_rows(keys, carried), changes], ignore_index=True)
    timeline["valid"] = timeline["valid"].astype("boolean")
    # Keep the event order of each point, as build_events applied it: an event
    # with an older ``ts`` (e.g. after a revalidating snapshot) starts when its
    # predecessor did, and one from before the day starts at midnight. So the
    # day ends in the same state as the carry-out.
    timeline = timeline.sort_values(_KEY, kind="stable", ignore_index=True)
    timeline["t"] = timeline.groupby(_KEY, sort=False)["t"].cummax()
    by_point = timeline.groupby(_KEY, sort=False)
    timeline["valid"] = by_point["valid"].ffill().astype(bool)
    timeline["end"] = by_point["t"].shift(-1).fillna(day_ns).astype("int64")

    status = timeline["status_class"].where(
        timeline["valid"] & timeline["status_class"].isin(STATUS_CLASSES), "unknown"
    )
    duration = timeline["end"] - timeline["t"]
    # A known state only counts while the offer was alive; the rest is unknown.
    counted = pd.Series(_alive_ns(timeline, alive, start, day_minutes), timeline.index)
    counted = counted.where(status != "unknown", 0)
    for name in _KNOWN_CLASSES:
        timeline[f"{name}_min"] = counted.where(status == name, 0)
    timeline["unknown_min"] = duration - counted

    totals = timeline.groupby(_KEY)[_MINUTE_COLUMNS].sum()
    minutes = _round_to_minutes(totals.to_numpy(dtype="int64"), day_minutes)
    result = pd.DataFrame(minutes, columns=_MINUTE_COLUMNS, index=totals.index)
    result["coverage_pct"] = 100 * (1 - result["unknown_min"] / day_minutes)
    result["utilization_pct"] = _utilization_pct(timeline, status, counted)

    # The same states cut to 06:00-22:00; the clock changes at night, so the
    # window is 16 hours on every day.
    midnight = start.tz_convert(BERLIN_TZ)
    low, high = ((midnight.replace(hour=h) - start).value for h in _DAYTIME_HOURS)
    daytime = timeline.assign(
        t=timeline["t"].clip(low, high), end=timeline["end"].clip(low, high)
    )
    counted_daytime = pd.Series(
        _alive_ns(daytime, alive, start, day_minutes), timeline.index
    ).where(status != "unknown", 0)
    result["utilization_0622_pct"] = _utilization_pct(timeline, status, counted_daytime)
    result["occupancy_count"] = _occupancy_count(timeline, status)
    return result.reset_index()[DAILY_COLUMNS]
