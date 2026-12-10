"""Tests for AFIR feed coverage and delta-chain gap detection (etl/afir/coverage.py)."""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from etl.afir.collector.config import ConfigError
from etl.afir.collector.fetchlog import (
    FetchLogResult,
    append_fetchlog,
    append_receiver_heartbeat,
)
from etl.afir.coverage import (
    ALIVE_COLUMNS,
    GAP_COLUMNS,
    alive_minutes,
    day_bounds_utc,
    gaps,
    load_fetchlog,
)

WINTER_DAY = date(2026, 12, 1)  # CET (UTC+1): 1440 min
SUMMER_DAY = date(2026, 7, 1)  # CEST (UTC+2): 1440 min
DST_SPRING_DAY = date(2026, 3, 29)  # CET -> CEST: 1380 min
DST_AUTUMN_DAY = date(2026, 10, 25)  # CEST -> CET: 1500 min


def _pull_record(
    run_at: datetime,
    offer_id: str = "offer-a",
    final_outcome: str = "not_modified",
    *,
    kind: str = "dyn",
    reset: bool = False,
    http_status: int | None = 304,
) -> dict[str, Any]:
    """Build one synthetic pull fetchlog record in the #71 JSON format.

    :param run_at: timezone-aware run timestamp
    :param offer_id: offer identifier
    :param final_outcome: drain outcome
    :param kind: ``"dyn"`` or ``"stat"``
    :param reset: whether the cursor was reset before this run
    :param http_status: HTTP status code of the last request
    :return: fetchlog record dict
    """
    return {
        "run_at": run_at.astimezone(timezone.utc).isoformat(timespec="milliseconds"),
        "results": [
            {
                "offer_id": offer_id,
                "subscription_id": "101",
                "kind": kind,
                "packages": 1 if final_outcome in ("not_modified", "limit") else 0,
                "final_outcome": final_outcome,
                "reset": reset,
                "http_status": http_status,
                "last_modified": None,
                "bytes": 0,
                "error": None,
            }
        ],
    }


def _build_minute_records(
    day: date,
    *,
    offer_id: str = "offer-a",
    skip_minutes: set[int] | None = None,
    outcome_by_minute: dict[int, str] | None = None,
    reset_minutes: set[int] | None = None,
    default_outcome: str = "not_modified",
) -> list[dict[str, Any]]:
    """Generate one synthetic pull record per minute for a Berlin day.

    :param day: calendar date in ``Europe/Berlin``
    :param offer_id: offer identifier
    :param skip_minutes: 0-based minute offsets omitted from the log
    :param outcome_by_minute: per-minute overrides for ``final_outcome``
    :param reset_minutes: 0-based minute offsets with ``reset = True``
    :param default_outcome: outcome for all other minutes
    :return: list of synthetic fetchlog records
    """
    start_utc, end_utc = day_bounds_utc(day)
    n_minutes = int((end_utc - start_utc).total_seconds()) // 60
    skipped = skip_minutes or set()
    overrides = outcome_by_minute or {}
    resets = reset_minutes or set()

    records: list[dict[str, Any]] = []
    for idx in range(n_minutes):
        if idx in skipped:
            continue
        outcome = overrides.get(idx, default_outcome)
        run_at = start_utc + timedelta(minutes=idx, seconds=15)
        records.append(
            _pull_record(
                run_at,
                offer_id=offer_id,
                final_outcome=outcome,
                reset=idx in resets,
                http_status=204 if outcome == "empty" else 304,
            )
        )
    return records


def test_continuously_alive_with_not_modified_and_limit() -> None:
    """Verify a continuously alive day has 1440 alive minutes and zero gaps.

    :return: ``None``
    """
    records = _build_minute_records(
        WINTER_DAY,
        outcome_by_minute={10: "limit", 500: "limit", 1439: "limit"},
    )

    alive_df = alive_minutes(records, WINTER_DAY)
    gaps_df = gaps(records, WINTER_DAY)

    assert list(alive_df.columns) == ALIVE_COLUMNS
    assert len(alive_df) == 1440
    assert alive_df["alive"].dtype == bool
    assert str(alive_df["minute"].dtype) == "datetime64[ns, UTC]"
    assert alive_df["alive"].all()
    assert alive_df["minute"].iloc[0] == pd.Timestamp("2026-11-30T23:00:00Z")
    assert alive_df["minute"].iloc[-1] == pd.Timestamp("2026-12-01T22:59:00Z")

    assert list(gaps_df.columns) == GAP_COLUMNS
    assert gaps_df.empty
    assert str(gaps_df["gap_start"].dtype) == "datetime64[ns, UTC]"
    assert str(gaps_df["gap_end"].dtype) == "datetime64[ns, UTC]"


def test_ten_minute_silence_is_bridged_without_chain_break() -> None:
    """Minutes between two successful drains up to 60 min apart stay alive.

    :return: ``None``
    """
    outage = set(range(120, 130))  # 10 consecutive minutes without a record
    records = _build_minute_records(WINTER_DAY, skip_minutes=outage)

    alive_df = alive_minutes(records, WINTER_DAY)
    gaps_df = gaps(records, WINTER_DAY)

    assert len(alive_df) == 1440
    assert alive_df["alive"].all()
    assert gaps_df.empty


def test_pull_cycle_every_nine_minutes_counts_as_full_coverage() -> None:
    """One drain per ~9-minute cycle covers the day (live finding 09.12.2026).

    :return: ``None``
    """
    start_utc, _ = day_bounds_utc(WINTER_DAY)
    records = [
        _pull_record(start_utc + timedelta(minutes=m, seconds=20))
        for m in range(0, 1440, 9)
    ]

    alive_df = alive_minutes(records, WINTER_DAY)

    # Last drain at minute 1439 - (1439 % 9) = 1431; minutes after it have no
    # following drain inside the log and stay unknown.
    assert int(alive_df["alive"].sum()) == 1432
    assert not alive_df.iloc[1432:]["alive"].any()


def test_silence_longer_than_cursor_max_age_is_not_bridged() -> None:
    """A silence above ``cursor_max_age_min`` stays an outage and a gap.

    :return: ``None``
    """
    start_utc, _ = day_bounds_utc(WINTER_DAY)
    records = [
        _pull_record(start_utc + timedelta(minutes=100)),
        _pull_record(start_utc + timedelta(minutes=120)),
        _pull_record(start_utc + timedelta(minutes=141)),
    ]

    alive_df = alive_minutes(records, WINTER_DAY, cursor_max_age_min=20)

    assert alive_df.iloc[100:121]["alive"].all()
    assert not alive_df.iloc[121:141]["alive"].any()
    assert alive_df.iloc[141]["alive"]


def test_failed_drain_and_reset_block_bridging() -> None:
    """``error`` and ``reset`` runs end the bridgeable interval.

    :return: ``None``
    """
    start_utc, _ = day_bounds_utc(WINTER_DAY)
    records = [
        _pull_record(start_utc + timedelta(minutes=10)),
        _pull_record(start_utc + timedelta(minutes=15), final_outcome="error"),
        _pull_record(start_utc + timedelta(minutes=20)),
        _pull_record(start_utc + timedelta(minutes=30), reset=True),
        _pull_record(start_utc + timedelta(minutes=40)),
    ]

    alive = alive_minutes(records, WINTER_DAY)["alive"].tolist()

    assert alive[10] and alive[20] and alive[30] and alive[40]
    assert not any(alive[11:20])  # error at 15 splits 10..20
    assert not any(alive[21:30])  # reset at 30: data before it is lost
    assert all(alive[31:40])  # the reset run itself starts a new interval


def test_records_of_neighbour_days_bridge_midnight(tmp_path: Path) -> None:
    """``load_fetchlog`` margin reads the previous day's last drains.

    :param tmp_path: temporary data directory
    :return: ``None``
    """
    start_utc, end_utc = day_bounds_utc(WINTER_DAY)
    for run_at in (
        start_utc - timedelta(minutes=5),
        start_utc + timedelta(minutes=4),
        end_utc - timedelta(minutes=3),
        end_utc + timedelta(minutes=6),
    ):
        append_fetchlog(
            tmp_path,
            run_at,
            [
                FetchLogResult(
                    offer_id="offer-a",
                    subscription_id="101",
                    kind="dyn",
                    packages=1,
                    final_outcome="not_modified",
                    reset=False,
                    http_status=304,
                    last_modified=None,
                    bytes=0,
                    error=None,
                )
            ],
        )

    assert len(load_fetchlog(tmp_path, WINTER_DAY)) == 2
    records = load_fetchlog(tmp_path, WINTER_DAY, margin_minutes=60)
    assert len(records) == 4

    alive = alive_minutes(records, WINTER_DAY)["alive"].tolist()

    assert len(alive) == 1440
    # Previous day's drain (-5 min) bridges to the drain at minute 4 and the
    # drain at minute 1437 bridges to the next day's drain (+6 min).
    assert all(alive[:5])
    assert all(alive[1437:])
    # Minute 4 -> 1437 is far beyond 60 min and stays an outage.
    assert not any(alive[5:1437])


def test_two_hour_outage_triggers_chain_break_gap() -> None:
    """A 2-hour outage (> 60 min) emits one exact UTC gap interval.

    :return: ``None``
    """
    start_utc, _ = day_bounds_utc(WINTER_DAY)
    outage = set(range(600, 720))  # 120 minutes
    records = _build_minute_records(WINTER_DAY, skip_minutes=outage)

    alive_df = alive_minutes(records, WINTER_DAY)
    gaps_df = gaps(records, WINTER_DAY)

    assert int(alive_df["alive"].sum()) == 1320
    assert len(gaps_df) == 1
    row = gaps_df.iloc[0]
    assert row["offer_id"] == "offer-a"
    assert row["gap_start"] == pd.Timestamp(start_utc + timedelta(minutes=600))
    assert row["gap_end"] == pd.Timestamp(start_utc + timedelta(minutes=720))
    assert row["gap_end"] - row["gap_start"] == pd.Timedelta(hours=2)


def test_outage_threshold_is_strictly_greater_than_cursor_max_age(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify exact ``AFIR_CURSOR_MAX_AGE_MIN`` boundary and env override.

    :param monkeypatch: pytest monkeypatch fixture
    :return: ``None``
    """
    monkeypatch.delenv("AFIR_CURSOR_MAX_AGE_MIN", raising=False)
    exact_60 = _build_minute_records(WINTER_DAY, skip_minutes=set(range(100, 160)))
    over_60 = _build_minute_records(WINTER_DAY, skip_minutes=set(range(100, 161)))

    assert gaps(exact_60, WINTER_DAY).empty
    over_gaps = gaps(over_60, WINTER_DAY)
    assert len(over_gaps) == 1
    assert over_gaps.iloc[0]["gap_end"] - over_gaps.iloc[0]["gap_start"] == (
        pd.Timedelta(minutes=61)
    )

    # Lower threshold via AFIR_CURSOR_MAX_AGE_MIN makes a 60-min outage a gap.
    monkeypatch.setenv("AFIR_CURSOR_MAX_AGE_MIN", "30")
    assert len(gaps(exact_60, WINTER_DAY)) == 1
    assert gaps(exact_60, WINTER_DAY, cursor_max_age_min=60).empty


def test_reset_true_emits_gap_and_merges_with_adjacent_long_outage() -> None:
    """A ``reset = True`` run always marks a chain break and merges cleanly.

    :return: ``None``
    """
    start_utc, _ = day_bounds_utc(WINTER_DAY)

    # Case 1: standalone reset during an otherwise alive day.
    standalone = _build_minute_records(WINTER_DAY, reset_minutes={300})
    standalone_gaps = gaps(standalone, WINTER_DAY)
    expected_ts = pd.Timestamp(start_utc + timedelta(minutes=300, seconds=15))
    assert len(standalone_gaps) == 1
    assert standalone_gaps.iloc[0]["gap_start"] == expected_ts
    assert standalone_gaps.iloc[0]["gap_end"] == expected_ts

    # Case 2: reset at the exact recovery timestamp (second 0) of a 2h outage.
    outage_with_reset = _build_minute_records(
        WINTER_DAY, skip_minutes=set(range(100, 221))
    )
    recovery_at = start_utc + timedelta(minutes=220)
    outage_with_reset.append(
        _pull_record(recovery_at, final_outcome="not_modified", reset=True)
    )
    merged_gaps = gaps(outage_with_reset, WINTER_DAY)
    assert len(merged_gaps) == 1
    assert merged_gaps.iloc[0]["gap_start"] == pd.Timestamp(
        start_utc + timedelta(minutes=100)
    )
    assert merged_gaps.iloc[0]["gap_end"] == pd.Timestamp(recovery_at)


def test_only_204_empty_counts_as_full_day_outage_and_gap() -> None:
    """A day with only HTTP 204 (``empty``) is completely not alive and one gap.

    :return: ``None``
    """
    start_utc, end_utc = day_bounds_utc(WINTER_DAY)
    records = _build_minute_records(WINTER_DAY, default_outcome="empty")

    alive_df = alive_minutes(records, WINTER_DAY)
    gaps_df = gaps(records, WINTER_DAY)

    assert len(alive_df) == 1440
    assert not alive_df["alive"].any()
    assert len(gaps_df) == 1
    assert gaps_df.iloc[0]["gap_start"] == pd.Timestamp(start_utc)
    assert gaps_df.iloc[0]["gap_end"] == pd.Timestamp(end_utc)


def test_unavailable_and_error_outcomes_count_as_outage_unless_minute_recovers() -> (
    None
):
    """Verify outage outcomes and OR semantics when two runs share a minute.

    :return: ``None``
    """
    start_utc, _ = day_bounds_utc(WINTER_DAY)
    records = _build_minute_records(
        WINTER_DAY,
        outcome_by_minute={
            5: "unavailable",
            6: "error",
            7: "error",
        },
    )
    # Second run in minute 7 succeeds -> minute 7 is alive.
    records.append(
        _pull_record(
            start_utc + timedelta(minutes=7, seconds=45),
            final_outcome="not_modified",
        )
    )

    alive_df = alive_minutes(records, WINTER_DAY)
    assert not alive_df.iloc[5]["alive"]
    assert not alive_df.iloc[6]["alive"]
    assert alive_df.iloc[7]["alive"]
    assert int(alive_df["alive"].sum()) == 1438


@pytest.mark.parametrize(
    ("day", "expected_minutes", "expected_start", "expected_end"),
    [
        (
            DST_SPRING_DAY,
            1380,
            "2026-03-28T23:00:00Z",
            "2026-03-29T22:00:00Z",
        ),
        (
            DST_AUTUMN_DAY,
            1500,
            "2026-10-24T22:00:00Z",
            "2026-10-25T23:00:00Z",
        ),
        (
            SUMMER_DAY,
            1440,
            "2026-06-30T22:00:00Z",
            "2026-07-01T22:00:00Z",
        ),
    ],
)
def test_dst_transitions_and_summer_day_minute_counts(
    day: date,
    expected_minutes: int,
    expected_start: str,
    expected_end: str,
) -> None:
    """Verify Europe/Berlin day length on DST spring-forward, fall-back, and summer.

    :param day: Berlin calendar date
    :param expected_minutes: expected minute count (1380, 1500, or 1440)
    :param expected_start: expected UTC start timestamp ISO string
    :param expected_end: expected UTC exclusive end timestamp ISO string
    :return: ``None``
    """
    records = _build_minute_records(day)

    alive_df = alive_minutes(records, day)
    gaps_df = gaps(records, day)

    assert len(alive_df) == expected_minutes
    assert alive_df["alive"].all()
    assert alive_df["minute"].iloc[0] == pd.Timestamp(expected_start)
    assert alive_df["minute"].iloc[-1] == pd.Timestamp(expected_end) - pd.Timedelta(
        minutes=1
    )
    assert gaps_df.empty


def test_load_fetchlog_crosses_utc_date_boundary_and_skips_missing_hours(
    tmp_path: Path,
) -> None:
    """Load the exact 23/24/25 UTC hourly files spanning a Europe/Berlin day.

    :param tmp_path: temporary data directory
    :return: ``None``
    """
    # For 2026-12-01 Berlin (CET = UTC+1): [2026-11-30 23:00Z, 2026-12-01 23:00Z).
    before_day = datetime(2026, 11, 30, 22, 59, 30, tzinfo=timezone.utc)
    first_hour = datetime(2026, 11, 30, 23, 0, 30, tzinfo=timezone.utc)
    mid_day = datetime(2026, 12, 1, 12, 15, 0, tzinfo=timezone.utc)
    last_hour = datetime(2026, 12, 1, 22, 59, 0, tzinfo=timezone.utc)
    after_day = datetime(2026, 12, 1, 23, 0, 0, tzinfo=timezone.utc)

    res = [FetchLogResult("offer-pull", "101", "dyn", "not_modified", http_status=304)]
    append_fetchlog(tmp_path, before_day, res)
    append_fetchlog(tmp_path, first_hour, res)
    append_receiver_heartbeat(tmp_path, mid_day, {"offer-push": 2})
    append_fetchlog(tmp_path, last_hour, res)
    append_fetchlog(tmp_path, after_day, res)

    loaded = load_fetchlog(tmp_path, "2026-12-01")
    assert len(loaded) == 3

    alive_df = alive_minutes(loaded, "2026-12-01")
    assert sorted(alive_df["offer_id"].unique()) == ["offer-pull", "offer-push"]

    pull_alive = alive_df[alive_df["offer_id"] == "offer-pull"]
    assert int(pull_alive["alive"].sum()) == 2
    assert pull_alive.iloc[0]["alive"]
    assert pull_alive.iloc[-1]["alive"]

    push_alive = alive_df[alive_df["offer_id"] == "offer-push"]
    assert int(push_alive["alive"].sum()) == 1


def test_receiver_heartbeat_with_packages_marks_push_offers_alive() -> None:
    """Push receiver heartbeats with packages drive alive minutes and gaps (#96).

    :return: ``None``
    """
    start_utc, end_utc = day_bounds_utc(WINTER_DAY)
    n_minutes = int((end_utc - start_utc).total_seconds()) // 60
    outage = set(range(200, 290))  # 90 minutes -> chain break

    records: list[dict[str, Any]] = []
    for idx in range(n_minutes):
        if idx in outage:
            continue
        run_at = start_utc + timedelta(minutes=idx)
        records.append(
            {
                "run_at": run_at.isoformat(timespec="milliseconds"),
                "source": "receiver",
                "alive": idx != 50,
                "packages": {"offer-push": 1},
            }
        )

    alive_df = alive_minutes(records, WINTER_DAY)
    gaps_df = gaps(records, WINTER_DAY)

    assert len(alive_df) == 1440
    assert not alive_df.iloc[50]["alive"]
    assert int(alive_df["alive"].sum()) == 1440 - 90 - 1
    assert len(gaps_df) == 1
    assert gaps_df.iloc[0]["offer_id"] == "offer-push"
    assert gaps_df.iloc[0]["gap_start"] == pd.Timestamp(
        start_utc + timedelta(minutes=200)
    )
    assert gaps_df.iloc[0]["gap_end"] == pd.Timestamp(
        start_utc + timedelta(minutes=290)
    )


def test_receiver_heartbeat_without_packages_is_bridged_only_briefly() -> None:
    """Quiet push minutes are bridged up to the cursor age, a pause is an outage.

    The Mobilithek pauses a push subscription after a failed delivery while
    the receiver keeps writing ``alive`` heartbeats with ``0`` packages.

    :return: ``None``
    """
    start_utc, end_utc = day_bounds_utc(WINTER_DAY)
    n_minutes = int((end_utc - start_utc).total_seconds()) // 60
    quiet = set(range(100, 130))  # 30 minutes without packages -> bridged
    paused_from = 1000  # paused until midnight -> outage and gap

    records: list[dict[str, Any]] = []
    for idx in range(n_minutes):
        count = 0 if idx in quiet or idx >= paused_from else 3
        records.append(
            {
                "run_at": (start_utc + timedelta(minutes=idx)).isoformat(
                    timespec="milliseconds"
                ),
                "source": "receiver",
                "alive": True,
                "packages": {"offer-push": count, "offer-idle": 0},
            }
        )

    alive_df = alive_minutes(records, WINTER_DAY, cursor_max_age_min=60)
    gaps_df = gaps(records, WINTER_DAY, cursor_max_age_min=60)

    push = alive_df[alive_df["offer_id"] == "offer-push"].reset_index(drop=True)
    assert push.loc[100:129, "alive"].all()
    assert not push.loc[paused_from:, "alive"].any()
    assert int(push["alive"].sum()) == paused_from

    idle = alive_df[alive_df["offer_id"] == "offer-idle"]
    assert len(idle) == 1440
    assert not idle["alive"].any()

    push_gaps = gaps_df[gaps_df["offer_id"] == "offer-push"]
    assert len(push_gaps) == 1
    assert push_gaps.iloc[0]["gap_start"] == pd.Timestamp(
        start_utc + timedelta(minutes=paused_from)
    )
    assert push_gaps.iloc[0]["gap_end"] == pd.Timestamp(end_utc)


def test_static_entries_ignored_and_multiple_offers_isolated() -> None:
    """Static polls (``kind == 'stat'``) are ignored; offers do not interfere.

    :return: ``None``
    """
    start_utc, _ = day_bounds_utc(WINTER_DAY)
    records = [
        {
            "run_at": (start_utc + timedelta(minutes=5)).isoformat(),
            "results": [
                {
                    "offer_id": "offer-stat",
                    "subscription_id": "201",
                    "kind": "stat",
                    "final_outcome": "not_modified",
                    "reset": True,
                },
                {
                    "offer_id": "offer-dyn",
                    "subscription_id": "202",
                    "kind": "dyn",
                    "final_outcome": "not_modified",
                    "reset": False,
                },
            ],
        }
    ]

    alive_df = alive_minutes(iter(records), WINTER_DAY)
    gaps_df = gaps(iter(records), WINTER_DAY)

    assert list(alive_df["offer_id"].unique()) == ["offer-dyn"]
    assert list(gaps_df["offer_id"].unique()) == ["offer-dyn"]


def test_empty_fetchlog_and_malformed_timestamps(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Empty directories yield typed empty frames; bad timestamps warn and skip.

    :param tmp_path: temporary empty data directory
    :param caplog: pytest log capture fixture
    :return: ``None``
    """
    loaded = load_fetchlog(tmp_path, WINTER_DAY)
    assert loaded == []
    assert alive_minutes(loaded, WINTER_DAY).empty
    assert gaps(loaded, WINTER_DAY).empty

    bad_records: list[dict[str, Any]] = [
        {"run_at": None, "results": []},
        {"run_at": "not-a-timestamp", "results": []},
        {"run_at": "2026-12-01T10:00:00", "results": []},  # naive
    ]
    with caplog.at_level(logging.WARNING, logger="etl.afir.coverage"):
        assert alive_minutes(bad_records, WINTER_DAY).empty

    assert len(caplog.records) == 3


def test_validation_rejects_invalid_day_and_threshold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject ``datetime`` as ``day`` and invalid ``cursor_max_age_min`` values.

    :param monkeypatch: pytest monkeypatch fixture
    :return: ``None``
    """
    with pytest.raises(TypeError, match="datetime.date"):
        day_bounds_utc(datetime(2026, 12, 1, tzinfo=timezone.utc))  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        day_bounds_utc("2026-12-01T00:00:00")

    with pytest.raises(ValueError, match="cursor_max_age_min"):
        gaps([], WINTER_DAY, cursor_max_age_min=0)

    with pytest.raises(ValueError, match="cursor_max_age_min"):
        gaps([], WINTER_DAY, cursor_max_age_min=True)  # type: ignore[arg-type]

    monkeypatch.setenv("AFIR_CURSOR_MAX_AGE_MIN", "invalid")
    with pytest.raises(ConfigError):
        gaps([], WINTER_DAY)


def test_gaps_disjoint_intervals_multiple_offers_and_utc_dtypes() -> None:
    """Disjoint gaps and multi-offer outputs are sorted with UTC dtypes.

    :return: ``None``
    """
    start_utc, _ = day_bounds_utc(WINTER_DAY)
    offer_b = _build_minute_records(
        WINTER_DAY, offer_id="offer-b", skip_minutes=set(range(300, 390))
    )
    offer_a = _build_minute_records(
        WINTER_DAY,
        offer_id="offer-a",
        skip_minutes=set(range(60, 130)),
        reset_minutes={500},
    )

    gaps_df = gaps(offer_b + offer_a, WINTER_DAY)

    assert list(gaps_df.columns) == GAP_COLUMNS
    assert str(gaps_df["gap_start"].dtype) == "datetime64[ns, UTC]"
    assert str(gaps_df["gap_end"].dtype) == "datetime64[ns, UTC]"
    assert list(gaps_df["offer_id"]) == ["offer-a", "offer-a", "offer-b"]

    reset_ts = pd.Timestamp(start_utc + timedelta(minutes=500, seconds=15))
    assert gaps_df.iloc[0]["gap_start"] == pd.Timestamp(
        start_utc + timedelta(minutes=60)
    )
    assert gaps_df.iloc[0]["gap_end"] == pd.Timestamp(
        start_utc + timedelta(minutes=130)
    )
    assert gaps_df.iloc[1]["gap_start"] == reset_ts
    assert gaps_df.iloc[1]["gap_end"] == reset_ts
    assert gaps_df.iloc[2]["gap_start"] == pd.Timestamp(
        start_utc + timedelta(minutes=300)
    )
    assert gaps_df.iloc[2]["gap_end"] == pd.Timestamp(
        start_utc + timedelta(minutes=390)
    )


def test_out_of_day_bounds_non_utc_offset_and_datetime_run_at() -> None:
    """Enforce half-open Berlin bounds and support non-UTC strings and datetimes.

    :return: ``None``
    """
    records: list[dict[str, Any]] = [
        # Before [2026-11-30T23:00Z, 2026-12-01T23:00Z) -> ignored.
        {
            "run_at": "2026-11-30T22:59:59+00:00",
            "results": [
                {
                    "offer_id": "offer-a",
                    "subscription_id": "101",
                    "kind": "dyn",
                    "final_outcome": "not_modified",
                    "reset": True,
                }
            ],
        },
        # Exact exclusive end_utc -> ignored.
        {
            "run_at": "2026-12-01T23:00:00+00:00",
            "results": [
                {
                    "offer_id": "offer-a",
                    "subscription_id": "101",
                    "kind": "dyn",
                    "final_outcome": "not_modified",
                    "reset": True,
                }
            ],
        },
        # Berlin offset string -> 2026-11-30T23:05:00Z (minute index 5).
        {
            "run_at": "2026-12-01T00:05:00+01:00",
            "results": [
                {
                    "offer_id": "offer-a",
                    "subscription_id": "101",
                    "kind": "dyn",
                    "final_outcome": "not_modified",
                    "reset": False,
                }
            ],
        },
        # Timezone-aware datetime object -> minute index 1439.
        {
            "run_at": datetime(2026, 12, 1, 22, 59, 30, tzinfo=timezone.utc),
            "results": [
                {
                    "offer_id": "offer-a",
                    "subscription_id": "101",
                    "kind": "dyn",
                    "final_outcome": "limit",
                    "reset": False,
                }
            ],
        },
    ]

    # The record one second before the day lies inside the bridging margin:
    # it is not a minute of the day itself, but bridges minutes 0..4 up to the
    # drain at minute 5 (a reset there only blocks bridging *into* it).
    alive_df = alive_minutes(records, WINTER_DAY)
    assert len(alive_df) == 1440
    assert int(alive_df["alive"].sum()) == 7
    assert alive_df.iloc[:6]["alive"].all()
    assert not alive_df.iloc[6:1439]["alive"].any()
    assert alive_df.iloc[1439]["alive"]
