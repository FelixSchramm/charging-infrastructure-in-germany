"""Exercise the daily minutes per status class (etl/afir/daily.py)."""

from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import pytest

from etl.afir.coverage import alive_minutes, day_bounds_utc
from etl.afir.daily import DAILY_COLUMNS, DAILY_MINUTE_COLUMNS, state_minutes
from etl.afir.events import build_events
from etl.afir.parser.parse_dynamic import parse_dynamic
from etl.afir.parser.parse_static import load_payload, parse_static
from etl.afir.status import STATUS_CLASSES, to_status_class

FIXTURES = Path(__file__).parent / "fixtures"
OFFER = "offer-a"
EVSE = "DE*ABC*E1"
DAY = date(2026, 12, 1)  # CET: 1440 minutes
MINUTE_COLUMNS = DAILY_MINUTE_COLUMNS[2:6]
# Raw status that stands for a status class when a test names only the class.
DEFAULT_RAW = {
    "occupied": "charging",
    "available": "available",
    "out_of_order": "outOfOrder",
    "unknown": "unknown",
}


def _status(value: str) -> tuple[str, str]:
    """Split a test status into status class and raw status.

    :param value: a status class, or a raw DATEX II status such as ``reserved``
    :return: ``(status_class, raw_status)``
    """
    if value in STATUS_CLASSES:
        return value, DEFAULT_RAW[value]
    return to_status_class(value), value


def _at(day: date, hours: float = 0) -> pd.Timestamp:
    """Return a UTC instant a number of hours after the start of a Berlin day.

    :param day: Berlin calendar day
    :param hours: hours after local midnight (real elapsed time)
    :return: UTC timestamp
    """
    return pd.Timestamp(day_bounds_utc(day)[0]) + pd.Timedelta(hours=hours)


def _events(*rows: tuple, offer: str = OFFER, evse: str | None = EVSE) -> pd.DataFrame:
    """Build an event table from ``(ts, status, source)`` rows.

    :param rows: events in arrival order; the status is a class or a raw status
    :param offer: offer of all events
    :param evse: EVSE ID of all events
    :return: events with the columns that ``state_minutes`` reads
    """
    frame = pd.DataFrame(rows, columns=["ts", "status", "source"])
    frame["ts"] = pd.to_datetime(frame["ts"], utc=True).astype("datetime64[ns, UTC]")
    statuses = [_status(value) for value in frame.pop("status")]
    frame["status_class"] = [status_class for status_class, _ in statuses]
    frame["raw_status"] = [raw for _, raw in statuses]
    return frame.assign(offer_id=offer, evse_id=evse)


def _carry(status: str, valid: bool = True, evse: str | None = EVSE) -> pd.DataFrame:
    """Build a one-row carry-in.

    :param status: status class or raw status at the end of the previous day
    :param valid: whether the delta chain was valid
    :param evse: EVSE ID of the point
    :return: carry-in with the columns that ``state_minutes`` reads
    """
    status_class, raw_status = _status(status)
    return pd.DataFrame(
        [
            {
                "offer_id": OFFER,
                "evse_id": evse,
                "status_class": status_class,
                "raw_status": raw_status,
                "valid": valid,
            }
        ]
    )


def _alive(day: date = DAY, down: tuple[tuple[float, float], ...] = ()) -> pd.DataFrame:
    """Build an all-day alive table with outages.

    :param day: Berlin calendar day
    :param down: ``(from_hour, to_hour)`` pairs after local midnight
    :return: ``alive_minutes``-shaped table for ``OFFER``
    """
    start, end = (pd.Timestamp(t) for t in day_bounds_utc(day))
    minutes = pd.date_range(start, end, freq="1min", inclusive="left")
    flags = pd.Series(True, index=minutes)
    for first, last in down:
        flags[_at(day, first) : _at(day, last) - pd.Timedelta(minutes=1)] = False
    return pd.DataFrame(
        {"offer_id": OFFER, "minute": minutes, "alive": flags.to_numpy()}
    )


def _row(result: pd.DataFrame, evse: str = EVSE, offer: str = OFFER) -> dict:
    """Return the one result row of a point as a dict.

    :param result: ``state_minutes`` result
    :param evse: EVSE ID
    :param offer: offer ID
    :return: column values of the row
    """
    rows = result[(result["evse_id"] == evse) & (result["offer_id"] == offer)]
    assert len(rows) == 1
    return rows.iloc[0].to_dict()


def _minutes(row: dict) -> list[int]:
    """Return occupied, available, out of order and unknown minutes.

    :param row: result row
    :return: the four minute values
    """
    return [row[column] for column in MINUTE_COLUMNS]


def test_whole_day_available_from_carry_in():
    """A valid carry-in without events fills the day with its status."""
    result = state_minutes(_events(), _carry("available"), _alive(), DAY)

    assert list(result.columns) == DAILY_COLUMNS
    row = _row(result)
    assert _minutes(row) == [0, 1440, 0, 0]
    assert row["coverage_pct"] == 100


def test_change_splits_the_day_and_next_day_continues_over_midnight():
    """A state is cut at midnight and the carry-out starts the next day."""
    next_day = DAY + timedelta(days=1)
    events = _events((_at(DAY, 22), "occupied", "delta"))

    first = state_minutes(events, _carry("available"), _alive(DAY), DAY)
    second = state_minutes(_events(), _carry("occupied"), _alive(next_day), next_day)

    assert _minutes(_row(first)) == [120, 1320, 0, 0]
    assert _minutes(_row(second)) == [1440, 0, 0, 0]


def test_event_at_start_of_day_replaces_the_carry_in():
    """An event exactly at midnight wins over the carry-in state."""
    events = _events((_at(DAY), "out_of_order", "delta"))

    result = state_minutes(events, _carry("available"), _alive(), DAY)

    assert _minutes(_row(result)) == [0, 0, 1440, 0]


def test_short_feed_outage_counts_as_unknown():
    """Minutes without a live feed are unknown, also inside a known state.

    Silences up to ``cursor_max_age_min`` are bridged by ``alive_minutes``,
    so the outage here is longer than that (90 min > 60 min).
    """
    fetchlog = [
        {
            "run_at": (_at(DAY) + pd.Timedelta(minutes=minute)).isoformat(),
            "results": [
                {"offer_id": OFFER, "kind": "dyn", "final_outcome": "not_modified"}
            ],
        }
        for minute in range(1440)
        if not 600 <= minute < 690
    ]

    result = state_minutes(
        _events(),
        _carry("available"),
        alive_minutes(fetchlog, DAY, cursor_max_age_min=60),
        DAY,
    )

    row = _row(result)
    assert _minutes(row) == [0, 1350, 0, 90]
    assert row["coverage_pct"] == pytest.approx(100 * 1350 / 1440)


def test_offer_missing_from_alive_is_never_alive():
    """Without any fetch log record the whole day is unknown."""
    alive = _alive().iloc[:0]

    result = state_minutes(_events(), _carry("available"), alive, DAY)

    assert _minutes(_row(result)) == [0, 0, 0, 1440]


def test_chain_break_is_unknown_until_the_next_snapshot():
    """After a gap, deltas are ignored until a snapshot restores the chain."""
    events = _events(
        (_at(DAY, 10), "unknown", "gap"),
        (_at(DAY, 11), "occupied", "delta"),
        (_at(DAY, 12), "available", "snapshot"),
        (_at(DAY, 13), "occupied", "delta"),
    )

    result = state_minutes(events, _carry("available"), _alive(), DAY)

    # Available 10 h before the gap and 1 h after the snapshot.
    assert _minutes(_row(result)) == [660, 660, 0, 120]


def test_invalid_carry_in_is_unknown_until_the_first_snapshot():
    """An invalid carry-in is not trusted and early deltas do not restore it."""
    events = _events(
        (_at(DAY, 3), "available", "delta"),
        (_at(DAY, 6), "occupied", "snapshot"),
    )

    result = state_minutes(events, _carry("available", valid=False), _alive(), DAY)

    assert _minutes(_row(result)) == [1080, 0, 0, 360]


def test_point_without_carry_in_starts_unknown_and_needs_a_snapshot():
    """A first delta without carry-in cannot be trusted either."""
    events = _events(
        (_at(DAY, 2), "available", "delta"),
        (_at(DAY, 5), "available", "snapshot"),
    )

    result = state_minutes(events, None, _alive(), DAY)

    assert _minutes(_row(result)) == [0, 1140, 0, 300]


def test_points_without_events_or_without_a_valid_state_are_unknown_all_day():
    """Carry-in-only and gap-only points are unknown for the whole day."""
    carry = pd.concat(
        [_carry("available", valid=False, evse="DE*ABC*E2"), _carry("available")]
    )
    events = _events((_at(DAY, 8), "unknown", "gap"), evse="DE*ABC*E3")

    result = state_minutes(events, carry, _alive(), DAY)

    assert _minutes(_row(result, "DE*ABC*E2")) == [0, 0, 0, 1440]
    assert _minutes(_row(result, "DE*ABC*E3")) == [0, 0, 0, 1440]
    assert _row(result, "DE*ABC*E3")["coverage_pct"] == 0
    assert _minutes(_row(result)) == [0, 1440, 0, 0]


def test_events_without_evse_and_after_the_day_are_ignored():
    """Only points with an EVSE ID count and no events after the day."""
    events = pd.concat(
        [
            _events((_at(DAY, 1), "occupied", "snapshot"), evse=None),
            _events((_at(DAY, 24), "occupied", "delta")),
        ]
    )

    result = state_minutes(events, _carry("available"), _alive(), DAY)

    assert result["evse_id"].tolist() == [EVSE]
    assert _minutes(_row(result)) == [0, 1440, 0, 0]


def _package(kind: str, observed_at: pd.Timestamp, fetched_at: pd.Timestamp, status):
    """Build one parsed dynamic package for point ``P1``.

    :param kind: ``snapshot`` or ``delta``
    :param observed_at: the point's ``lastUpdated``
    :param fetched_at: receipt time of the package
    :param status: raw DATEX II status
    :return: ``(rows, package_info)`` like ``parse_dynamic``
    """
    rows = pd.DataFrame(
        [
            {
                "offer_id": OFFER,
                "refill_point_idg": "P1",
                "raw_status": status,
                "observed_at": observed_at,
            }
        ]
    )
    info = {
        "exchange_kind": kind,
        "fetched_at": fetched_at,
        "payload_hash": f"{kind}-{fetched_at.isoformat()}",
    }
    return rows, info


def _available_since_yesterday() -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Return master data for point ``P1`` and a ``build_events`` carry-in.

    :return: ``(sites, rates, carry)``; the carry is ``available`` and valid
        since 20:00 on the previous day
    """
    sites = pd.DataFrame(
        [{"offer_id": OFFER, "refill_point_idg": "P1", "evse_id": EVSE}]
    )
    rates = pd.DataFrame(columns=["offer_id", "refill_point_idg", "energy_rate_idg"])
    evening = _at(DAY, -4)
    snapshot = _package("snapshot", evening, evening, "available")
    _, carry = build_events([snapshot], sites, rates, None)
    return sites, rates, carry


def test_change_from_before_midnight_fetched_after_it_counts_from_midnight():
    """A delta fetched after midnight that reports an earlier change is not lost.

    The previous day never saw the package, so the change sets the start state
    and the day ends in the carry-out state.
    """
    sites, rates, carry = _available_since_yesterday()
    late = _package(
        "delta",
        _at(DAY) - pd.Timedelta(seconds=10),
        _at(DAY) + pd.Timedelta(seconds=30),
        "charging",
    )
    events, carry_out = build_events([late], sites, rates, carry)

    result = state_minutes(events, carry, _alive(), DAY)

    assert carry_out["status_class"].tolist() == ["occupied"]
    assert _minutes(_row(result)) == [1440, 0, 0, 0]


def test_older_event_after_a_snapshot_keeps_the_event_order():
    """A delta with an older ``ts`` than the snapshot before it still wins.

    ``build_events`` moves a revalidating snapshot to its receipt time, so the
    next delta can carry an earlier ``lastUpdated``.
    """
    sites, rates, carry = _available_since_yesterday()
    gaps = pd.DataFrame(
        {"offer_id": [OFFER], "gap_start": [_at(DAY, 8)], "gap_end": [_at(DAY, 9)]}
    )
    second = pd.Timedelta(seconds=1)
    packages = [
        _package("snapshot", _at(DAY, 7), _at(DAY, 9) + 5 * second, "available"),
        _package("delta", _at(DAY, 9) + second, _at(DAY, 9) + 10 * second, "charging"),
    ]
    events, carry_out = build_events(packages, sites, rates, carry, gaps=gaps)

    result = state_minutes(events, carry, _alive(), DAY)

    assert events["ts"].is_monotonic_increasing is False
    assert carry_out["status_class"].tolist() == ["occupied"]
    # Available until the gap at 08:00, unknown until the snapshot at
    # 09:00:05, occupied from then on.
    assert _minutes(_row(result)) == [900, 480, 0, 60]


def test_same_evse_in_two_offers_gets_a_row_per_offer():
    """Alive time and chain are tracked per offer."""
    events = pd.concat(
        [
            _events((_at(DAY, 12), "occupied", "snapshot")),
            _events((_at(DAY, 12), "occupied", "snapshot"), offer="offer-b"),
        ]
    )

    result = state_minutes(events, None, _alive(), DAY)

    assert _minutes(_row(result)) == [720, 0, 0, 720]
    assert _minutes(_row(result, offer="offer-b")) == [0, 0, 0, 1440]


@pytest.mark.parametrize(
    ("day", "minutes", "change_hours"),
    [(date(2026, 3, 29), 1380, 1), (date(2026, 10, 25), 1500, 3)],
)
def test_day_length_follows_the_clock_change(day, minutes, change_hours):
    """Spring and autumn days have 1380 and 1500 minutes."""
    events = _events((_at(day, change_hours), "occupied", "delta"))

    result = state_minutes(events, _carry("available"), _alive(day), day)

    row = _row(result)
    assert _minutes(row) == [minutes - 60 * change_hours, 60 * change_hours, 0, 0]
    assert sum(_minutes(row)) == minutes


def test_rounding_happens_last_and_keeps_the_sum():
    """Sub-minute states do not round away or add up to a wrong day length."""
    events = _events(
        (_at(DAY) + pd.Timedelta(seconds=20), "available", "delta"),
        (_at(DAY) + pd.Timedelta(seconds=40), "out_of_order", "delta"),
    )

    row = _row(state_minutes(events, _carry("occupied"), _alive(), DAY))

    assert sum(_minutes(row)) == 1440
    assert _minutes(row) == [1, 0, 1439, 0]


def test_minute_split_uses_exact_seconds():
    """A change inside a minute is split by seconds, not by whole minutes."""
    events = _events((_at(DAY, 10) + pd.Timedelta(seconds=45), "occupied", "delta"))

    row = _row(state_minutes(events, _carry("available"), _alive(), DAY))

    # 600.75 available and 839.25 occupied minutes.
    assert _minutes(row) == [839, 601, 0, 0]


def test_empty_inputs_give_an_empty_table():
    """No events and no carry-in yield no rows but the full set of columns."""
    events, _ = build_events([], pd.DataFrame(), pd.DataFrame(), None)

    result = state_minutes(events, None, _alive(), DAY)

    assert result.empty
    assert list(result.columns) == DAILY_COLUMNS


def test_accepts_the_output_of_build_events():
    """Events from #77 flow into the daily minutes unchanged."""
    day = date(2026, 11, 30)  # the fixture packages arrive 23:10-00:00 Berlin time
    sites, rates = parse_static(load_payload(FIXTURES / "stat_small.json"), "static")
    packages = []
    for path in sorted((FIXTURES / "dyn_sequence").glob("*.json")):
        document = load_payload(path)
        exchange = document["messageContainer"]["exchangeInformation"]
        generated = exchange["dynamicInformation"]["messageGenerationTimestamp"]
        fetched_at = pd.Timestamp(generated) + pd.Timedelta(seconds=1)
        packages.append(parse_dynamic(document, "dynamic", fetched_at))
    events, _ = build_events(packages, sites, rates, None)

    result = state_minutes(events, None, _alive(day).assign(offer_id="dynamic"), day)

    # The point without an EVSE ID and the delta after midnight do not count.
    assert result["evse_id"].tolist() == [
        "DE*SYA*E1001*1",
        "DE*SYA*E1001*2",
        "DE*SYB*E2001*1",
    ]
    assert result[MINUTE_COLUMNS].sum(axis=1).eq(1440).all()
    # Nothing is known before each point's first snapshot observation.
    assert result[MINUTE_COLUMNS].to_numpy().tolist() == [
        [20, 30, 0, 1390],
        [40, 0, 0, 1400],
        [0, 20, 0, 1420],
    ]


def _count(result: pd.DataFrame, evse: str = EVSE) -> int:
    """Return the ``occupancy_count`` of a point.

    :param result: ``state_minutes`` result
    :param evse: EVSE ID
    :return: sessions that started on the day
    """
    return _row(result, evse)["occupancy_count"]


def test_short_charging_under_30_seconds_does_not_count():
    """Charging counts from 30 seconds on; the occupied minutes stay."""
    second = pd.Timedelta(seconds=1)
    events = pd.concat(
        [
            _events(
                (_at(DAY, 10), "charging", "delta"),
                (_at(DAY, 10) + 29 * second, "available", "delta"),
            ),
            _events(
                (_at(DAY, 10), "charging", "delta"),
                (_at(DAY, 10) + 30 * second, "available", "delta"),
                evse="DE*ABC*E2",
            ),
        ]
    )
    carry = pd.concat([_carry("available"), _carry("available", evse="DE*ABC*E2")])

    result = state_minutes(events, carry, _alive(), DAY)

    assert _count(result) == 0
    assert _count(result, "DE*ABC*E2") == 1


def test_charging_past_22_is_cut_in_the_evening_utilization():
    """The 06-22 utilization stops at 22:00, the daily one does not."""
    events = _events(
        (_at(DAY, 21), "charging", "delta"), (_at(DAY, 23), "available", "delta")
    )

    row = _row(state_minutes(events, _carry("available"), _alive(), DAY))

    assert _minutes(row) == [120, 1320, 0, 0]
    assert row["utilization_pct"] == pytest.approx(100 * 120 / 1440)
    # 60 of 960 minutes between 06:00 and 22:00.
    assert row["utilization_0622_pct"] == pytest.approx(100 * 60 / 960)
    assert row["occupancy_count"] == 1


def test_charging_before_06_is_cut_in_the_morning_utilization():
    """Night charging that ends at 07:00 counts one hour in the window."""
    events = _events(
        (_at(DAY, 5), "charging", "delta"), (_at(DAY, 7), "available", "delta")
    )

    row = _row(state_minutes(events, _carry("available"), _alive(), DAY))

    assert row["utilization_0622_pct"] == pytest.approx(100 * 60 / 960)


@pytest.mark.parametrize(
    ("day", "from_hour", "to_hour"),
    [(date(2026, 3, 29), 5, 21), (date(2026, 10, 25), 7, 23)],
)
def test_daytime_window_is_local_time_on_clock_change_days(day, from_hour, to_hour):
    """The window is 06:00-22:00 Berlin time, not a fixed offset from midnight."""
    # Charging from 06:00 to 22:00 local time; the clock change shifts these
    # instants to 5-21 h (spring) and 7-23 h (autumn) after midnight.
    events = _events(
        (_at(day, from_hour), "charging", "delta"),
        (_at(day, to_hour), "available", "delta"),
    )

    row = _row(state_minutes(events, _carry("available"), _alive(day), day))

    assert row["utilization_0622_pct"] == pytest.approx(100)


def test_reserved_then_charging_counts_once_and_reserved_alone_never():
    """Only the change to ``charging`` is an occupancy, not the reservation."""
    events = pd.concat(
        [
            _events(
                (_at(DAY, 10), "reserved", "delta"),
                (_at(DAY, 10.5), "charging", "delta"),
                (_at(DAY, 11), "available", "delta"),
            ),
            _events(
                (_at(DAY, 10), "reserved", "delta"),
                (_at(DAY, 11), "blocked", "delta"),
                (_at(DAY, 12), "available", "delta"),
                evse="DE*ABC*E2",
            ),
        ]
    )
    carry = pd.concat([_carry("available"), _carry("available", evse="DE*ABC*E2")])

    result = state_minutes(events, carry, _alive(), DAY)

    assert _count(result) == 1
    assert _minutes(_row(result)) == [60, 1380, 0, 0]
    assert _count(result, "DE*ABC*E2") == 0
    assert _minutes(_row(result, "DE*ABC*E2")) == [120, 1320, 0, 0]


def test_reserved_then_charging_from_build_events_counts():
    """The change inside the class ``occupied`` reaches the daily count."""
    sites, rates, carry = _available_since_yesterday()
    packages = [
        _package("delta", _at(DAY, 10), _at(DAY, 10), "reserved"),
        _package("delta", _at(DAY, 10.5), _at(DAY, 10.5), "charging"),
        _package("delta", _at(DAY, 11), _at(DAY, 11), "available"),
    ]
    events, _ = build_events(packages, sites, rates, carry)

    row = _row(state_minutes(events, carry, _alive(), DAY))

    assert row["occupancy_count"] == 1
    assert _minutes(row) == [60, 1380, 0, 0]


def test_gap_while_charging_is_one_session_unless_the_state_changed():
    """``charging`` -> gap -> ``charging`` is not counted twice."""
    same = _events(
        (_at(DAY, 10), "charging", "delta"),
        (_at(DAY, 11), "unknown", "gap"),
        (_at(DAY, 12), "charging", "snapshot"),
        (_at(DAY, 13), "available", "delta"),
    )
    changed = _events(
        (_at(DAY, 10), "charging", "delta"),
        (_at(DAY, 11), "unknown", "gap"),
        (_at(DAY, 12), "available", "snapshot"),
        (_at(DAY, 13), "charging", "delta"),
        (_at(DAY, 14), "available", "delta"),
        evse="DE*ABC*E2",
    )
    carry = pd.concat([_carry("available"), _carry("available", evse="DE*ABC*E2")])

    result = state_minutes(pd.concat([same, changed]), carry, _alive(), DAY)

    assert _count(result) == 1
    assert _count(result, "DE*ABC*E2") == 2
    # Charging 10-11 and 12-13, unknown during the gap from 11 to 12.
    assert _minutes(_row(result)) == [120, 1260, 0, 60]


def test_short_charging_parts_around_a_gap_add_up_to_one_session():
    """The 30 seconds apply to the session, not to each part of it."""
    second = pd.Timedelta(seconds=1)
    events = _events(
        (_at(DAY, 10), "charging", "delta"),
        (_at(DAY, 10) + 20 * second, "unknown", "gap"),
        (_at(DAY, 11), "charging", "snapshot"),
        (_at(DAY, 11) + 20 * second, "available", "delta"),
    )

    assert _count(state_minutes(events, _carry("available"), _alive(), DAY)) == 1


def test_price_event_inside_a_session_does_not_split_it():
    """A second ``charging`` row (price change) continues the same session."""
    second = pd.Timedelta(seconds=1)
    events = _events(
        (_at(DAY, 10), "charging", "delta"),
        (_at(DAY, 10) + 20 * second, "charging", "delta"),
        (_at(DAY, 10) + 40 * second, "available", "delta"),
    )

    assert _count(state_minutes(events, _carry("available"), _alive(), DAY)) == 1


def test_session_over_midnight_counts_only_on_the_day_it_starts():
    """The carry-in session is a continuation and never a new occupancy."""
    next_day = DAY + timedelta(days=1)
    first = state_minutes(
        _events((_at(DAY, 23), "charging", "delta")), _carry("available"), _alive(), DAY
    )
    second = state_minutes(
        _events((_at(next_day, 1), "available", "delta")),
        _carry("charging"),
        _alive(next_day),
        next_day,
    )

    assert _count(first) == 1
    assert _count(second) == 0
    assert _minutes(_row(second))[0] == 60


def test_charging_after_unknown_time_only_is_no_observed_change():
    """Without a known earlier state the first charging is not a change."""
    events = _events(
        (_at(DAY, 10), "charging", "snapshot"), (_at(DAY, 11), "available", "delta")
    )

    result = state_minutes(events, _carry("available", valid=False), _alive(), DAY)

    assert _count(result) == 0
    assert _minutes(_row(result)) == [60, 780, 0, 600]


def test_tesla_occupied_counts_as_charging():
    """Tesla reports the raw status ``occupied`` while a car charges."""
    events = _events(
        (_at(DAY, 10), "occupied", "delta"), (_at(DAY, 11), "available", "delta")
    ).assign(
        raw_status=lambda frame: frame["raw_status"].replace("charging", "occupied")
    )

    assert _count(state_minutes(events, _carry("available"), _alive(), DAY)) == 1


def test_day_without_known_minutes_has_no_utilization_and_no_count():
    """Utilization is ``NaN`` without occupied or available time."""
    carry = pd.concat(
        [
            _carry("available", valid=False),
            _carry("out_of_order", evse="DE*ABC*E2"),
        ]
    )

    result = state_minutes(_events(evse=None), carry, _alive(), DAY)

    for evse in (EVSE, "DE*ABC*E2"):
        row = _row(result, evse)
        assert pd.isna(row["utilization_pct"])
        assert pd.isna(row["utilization_0622_pct"])
        assert row["occupancy_count"] == 0
    assert _minutes(_row(result, "DE*ABC*E2")) == [0, 0, 1440, 0]


def test_utilization_ignores_unknown_and_out_of_order_time():
    """Only occupied and available minutes form the denominator."""
    events = _events(
        (_at(DAY, 6), "charging", "delta"),
        (_at(DAY, 8), "out_of_order", "delta"),
        (_at(DAY, 12), "available", "delta"),
    )

    row = _row(state_minutes(events, _carry("available"), _alive(), DAY))

    # Occupied 120, available 360 + 720 = 1080 minutes of the whole day.
    assert row["utilization_pct"] == pytest.approx(100 * 120 / 1200)
    # In 06-22: 120 occupied, 600 available (12:00-22:00) and 240 out of order.
    assert row["utilization_0622_pct"] == pytest.approx(100 * 120 / 720)
