"""End-to-end and unit tests for the AFIR build_day CLI (etl/afir/build_day.py)."""

from __future__ import annotations

import copy
import json
import logging
import shutil
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import geopandas as gpd
import pandas as pd
import pyarrow.parquet as pq
import pytest
from shapely.geometry import box

from etl.afir import build_day as build_day_mod
from etl.afir import daily_runner
from etl.afir.build_day import EVENT_SCHEMA, build_day, build_range, main
from etl.afir.collector.client import FetchResult
from etl.afir.collector.config import Subscription
from etl.afir.collector.fetchlog import FetchLogResult, append_fetchlog
from etl.afir.collector.main import BYTES_PER_GB
from etl.afir.collector.raw import append_raw
from etl.afir.coverage import day_bounds_utc
from etl.afir.events import EVENT_COLUMNS
from etl.afir.output import DAILY_SCHEMA, SITES_SCHEMA, STATE_SCHEMA
from etl.afir.quality import QUALITY_SCHEMA
from etl.afir.retention import read_last_built_day
from etl.afir.serving import KREIS_DAY_SCHEMA, OPERATOR_DAY_SCHEMA

REPO_ROOT = Path(__file__).resolve().parents[3]
FIXTURES = Path(__file__).parent / "fixtures"

DAY1 = date(2026, 11, 30)
DAY2 = date(2026, 12, 1)
DAY3 = date(2026, 12, 2)

STAT_OFFER = "stat-fiktiv"
DYN_OFFER = "dyn-fiktiv"

EVSE_1 = "DE*SYA*E1001*1"
EVSE_2 = "DE*SYA*E1001*2"
EVSE_4 = "DE*SYB*E2001*1"


@pytest.fixture(autouse=True)
def _stub_bnetza_register(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep ``build_day`` tests offline even when ``R2_*`` env vars are set."""
    monkeypatch.setattr(build_day_mod, "load_bnetza_register", lambda: None)


def _sub(offer_id: str, kind: str, sub_id: str = "101") -> Subscription:
    """Build a synthetic :class:`Subscription` for test raw writes.

    :param offer_id: offer identifier
    :param kind: ``"dyn"`` or ``"stat"``
    :param sub_id: numeric subscription id
    :return: validated subscription
    """
    return Subscription(
        offer_id=offer_id,
        subscription_id=sub_id,
        kind=kind,
        operator="Fiktiv",
    )


def _write_raw_bytes(
    data_dir: Path,
    sub: Subscription,
    body: bytes,
    fetched_at: datetime,
    *,
    source: str | None = None,
    received_at: str | None = None,
    seq: int | None = None,
) -> Path:
    """Append one raw package in #70 format.

    :param data_dir: test data directory
    :param sub: subscription metadata
    :param body: raw payload bytes
    :param fetched_at: timezone-aware arrival timestamp
    :param source: optional push source tag
    :param received_at: optional nanosecond UTC timestamp string
    :param seq: optional push sequence number
    :return: written hourly file path
    """
    result = FetchResult(
        outcome="data",
        body=body,
        http_status=200,
        content_type="application/json",
    )
    return append_raw(
        data_dir,
        sub,
        result,
        fetched_at,
        source=source,
        received_at=received_at,
        seq=seq,
    ).path


def _write_alive_fetchlog(
    data_dir: Path,
    day: date,
    offer_ids: list[str],
    *,
    skip_minutes: set[int] | None = None,
    reset_minutes: set[int] | None = None,
) -> None:
    """Write minute-level #71 fetchlog entries covering one Berlin day.

    :param data_dir: test data directory
    :param day: ``Europe/Berlin`` calendar day
    :param offer_ids: dynamic offer IDs to record
    :param skip_minutes: minute offsets from Berlin midnight to omit (outage)
    :param reset_minutes: minute offsets where ``reset=True`` is logged
    """
    start_utc, end_utc = day_bounds_utc(day)
    n_minutes = int((end_utc - start_utc).total_seconds()) // 60
    skipped = skip_minutes or set()
    resets = reset_minutes or set()

    for idx in range(n_minutes):
        if idx in skipped:
            continue
        run_at = start_utc + timedelta(minutes=idx, seconds=10)
        results = [
            FetchLogResult(
                offer_id=offer_id,
                subscription_id=str(100 + pos),
                kind="dyn",
                final_outcome="not_modified",
                packages=0,
                reset=(idx in resets),
                http_status=304,
            )
            for pos, offer_id in enumerate(offer_ids, start=1)
        ]
        append_fetchlog(data_dir, run_at, results)


def _seed_two_day_fixtures(data_dir: Path) -> None:
    """Populate a mini data directory from the synthetic fixtures for two Berlin days.

    Day 1 (``2026-11-30``): ``stat_small.json`` and ``00_snapshot.json`` through
    ``04_delta.json`` arriving 23:30-23:50 CET (22:30-22:50 UTC).
    Day 2 (``2026-12-01``): ``05_delta.json`` arriving 00:00:13 CET
    (``2026-11-30 23:00:13 UTC``, UTC day ``d - 1``).

    :param data_dir: test data directory
    """
    stat_sub = _sub(STAT_OFFER, "stat", "100")
    dyn_sub = _sub(DYN_OFFER, "dyn", "101")

    _write_raw_bytes(
        data_dir,
        stat_sub,
        (FIXTURES / "stat_small.json").read_bytes(),
        datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc),
    )

    for path in sorted((FIXTURES / "dyn_sequence").glob("*.json")):
        raw_bytes = path.read_bytes()
        doc = json.loads(raw_bytes)
        gen_ts = doc["messageContainer"]["exchangeInformation"]["dynamicInformation"][
            "messageGenerationTimestamp"
        ]
        fetched_at = datetime.fromisoformat(gen_ts) + timedelta(seconds=1)
        _write_raw_bytes(data_dir, dyn_sub, raw_bytes, fetched_at)

    _write_alive_fetchlog(data_dir, DAY1, [DYN_OFFER])
    _write_alive_fetchlog(data_dir, DAY2, [DYN_OFFER])


def _make_snapshot_payload(
    *,
    pub_time: str,
    point_status: dict[str, tuple[str, str]],
    protocol: str = "snapshotPull",
) -> bytes:
    """Create a minimal valid DATEX II v3 payload based on ``dyn_snapshot.json``.

    :param pub_time: ISO-8601 ``publicationTime`` string
    :param point_status: mapping ``refill_point_idg -> (raw_status, lastUpdated)``
    :param protocol: ``codedExchangeProtocol`` value (``snapshotPull``/``deltaPull``)
    :return: UTF-8 JSON bytes
    """
    doc = json.loads((FIXTURES / "dyn_snapshot.json").read_text(encoding="utf-8"))
    doc["messageContainer"]["exchangeInformation"]["exchangeContext"][
        "codedExchangeProtocol"
    ]["value"] = protocol
    doc["messageContainer"]["exchangeInformation"]["dynamicInformation"][
        "messageGenerationTimestamp"
    ] = pub_time

    pub = doc["messageContainer"]["payload"][0][
        "aegiEnergyInfrastructureStatusPublication"
    ]
    pub["publicationTime"] = pub_time

    new_sites = []
    for site in pub["energyInfrastructureSiteStatus"]:
        new_stations = []
        for station in site["energyInfrastructureStationStatus"]:
            new_points = []
            for wrapper in station["refillPointStatus"]:
                pt = wrapper["aegiElectricChargingPointStatus"]
                point_id = pt["reference"]["idG"]
                if point_id in point_status:
                    status_val, updated_ts = point_status[point_id]
                    pt = copy.deepcopy(pt)
                    pt["status"]["value"] = status_val
                    pt["lastUpdated"] = updated_ts
                    pt.pop("energyRateUpdate", None)
                    new_points.append({"aegiElectricChargingPointStatus": pt})
            if new_points:
                station_copy = copy.deepcopy(station)
                station_copy["lastUpdated"] = pub_time
                station_copy["refillPointStatus"] = new_points
                new_stations.append(station_copy)
        if new_stations:
            site_copy = copy.deepcopy(site)
            site_copy["lastUpdated"] = pub_time
            site_copy["energyInfrastructureStationStatus"] = new_stations
            new_sites.append(site_copy)
    pub["energyInfrastructureSiteStatus"] = new_sites
    return json.dumps(doc).encode("utf-8")


def test_event_schema_matches_events_module():
    """``EVENT_SCHEMA`` must stay aligned with ``events.EVENT_COLUMNS``."""
    assert EVENT_SCHEMA.names == EVENT_COLUMNS


def test_end_to_end_two_consecutive_days_with_carry_in_and_idempotency(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    """Build two consecutive Berlin days from fixtures; check carry-in and reruns."""
    _seed_two_day_fixtures(tmp_path)

    with caplog.at_level(logging.INFO, logger="etl.afir.build_day"):
        summaries = build_range(DAY1, DAY2, tmp_path)

    assert [s.day for s in summaries] == [DAY1, DAY2]

    # --- Day 1 (2026-11-30, no carry-in) ---
    s1 = summaries[0]
    assert s1.evse_count == 3
    assert s1.packages_total == 5
    assert s1.snapshots == 1
    assert s1.deltas == 4
    assert s1.events_count > 0
    assert s1.mean_coverage_pct is not None and s1.mean_coverage_pct > 0
    assert s1.events_path == (
        tmp_path
        / "curated"
        / "afir_events"
        / "year=2026"
        / "month=11"
        / "events_2026-11-30.parquet"
    )
    assert s1.daily_path == (
        tmp_path / "curated" / "afir_daily" / "date=2026-11-30" / "daily.parquet"
    )
    assert s1.state_path == (
        tmp_path / "state" / "afir_state" / "date=2026-11-30" / "state.parquet"
    )
    assert s1.sites_path == (
        tmp_path
        / "curated"
        / "afir_sites"
        / "snapshot_date=2026-11-30"
        / "sites.parquet"
    )

    assert pq.read_schema(s1.events_path).equals(EVENT_SCHEMA)
    assert pq.read_schema(s1.daily_path).equals(DAILY_SCHEMA)
    assert pq.read_schema(s1.state_path).equals(STATE_SCHEMA)
    assert pq.read_schema(s1.sites_path).equals(SITES_SCHEMA)
    events_meta = pq.ParquetFile(s1.events_path).metadata
    assert events_meta.row_group(0).column(0).compression == "ZSTD"
    sites1 = pd.read_parquet(s1.sites_path)
    assert list(sites1.columns) == SITES_SCHEMA.names
    assert len(sites1) == 4
    assert set(sites1["evse_id"].dropna()) == {EVSE_1, EVSE_2, EVSE_4}

    daily1 = pd.read_parquet(s1.daily_path).set_index("evse_id")
    # Point 1: available 23:10-23:40:08, charging 23:40:08-24:00 (1 session)
    assert daily1.loc[EVSE_1, "occupancy_count"] == 1
    assert daily1.loc[EVSE_1, "occupied_min"] == 20
    assert daily1.loc[EVSE_1, "available_min"] == 30
    assert daily1.loc[EVSE_1, "unknown_min"] == 1390
    # Point 2: price changed 0.57 -> 0.62
    assert daily1.loc[EVSE_2, "price_kwh_min"] == pytest.approx(0.57)
    assert daily1.loc[EVSE_2, "price_kwh_max"] == pytest.approx(0.62)
    assert daily1.loc[EVSE_2, "price_change_count"] == 1
    # Point 4: charging only 20 s (< 30 s) -> 0 sessions
    assert daily1.loc[EVSE_4, "occupancy_count"] == 0
    # Point 3 without EVSE-ID is preserved in state, omitted from daily
    state1 = pd.read_parquet(s1.state_path)
    assert len(state1) == 4
    assert state1["evse_id"].isna().sum() == 1

    # --- Day 2 (2026-12-01, carry-in from Day 1 + 05_delta in UTC day d-1 23Z) ---
    s2 = summaries[1]
    assert s2.evse_count == 3
    assert s2.packages_total == 1
    assert s2.snapshots == 0
    assert s2.deltas == 1
    assert s2.events_count == 2
    assert s2.mean_coverage_pct == pytest.approx(100.0)
    assert s2.events_path == (
        tmp_path
        / "curated"
        / "afir_events"
        / "year=2026"
        / "month=12"
        / "events_2026-12-01.parquet"
    )
    assert s2.sites_path == (
        tmp_path
        / "curated"
        / "afir_sites"
        / "snapshot_date=2026-12-01"
        / "sites.parquet"
    )
    pd.testing.assert_frame_equal(pd.read_parquet(s2.sites_path), sites1)
    assert read_last_built_day(tmp_path) == DAY2

    daily2 = pd.read_parquet(s2.daily_path).set_index("evse_id")
    # Point 1 carried in charging across midnight, freed at 00:00:05 (not a new session)
    assert daily2.loc[EVSE_1, "occupancy_count"] == 0
    assert daily2.loc[EVSE_1, "available_min"] == 1440
    assert daily2.loc[EVSE_1, "unknown_min"] == 0
    assert daily2.loc[EVSE_1, "coverage_pct"] == pytest.approx(100.0)
    # Point 2 stayed charging with 0.62 EUR/kWh purely from carry-in (no Day 2 delta)
    assert daily2.loc[EVSE_2, "occupied_min"] == 1440
    assert daily2.loc[EVSE_2, "price_kwh_min"] == pytest.approx(0.62)
    assert daily2.loc[EVSE_2, "price_kwh_max"] == pytest.approx(0.62)
    assert daily2.loc[EVSE_2, "price_change_count"] == 0
    # Point 4 received reserved (lastUpdated 23:59:58, applied from 00:00)
    assert daily2.loc[EVSE_4, "occupied_min"] == 1440
    assert daily2.loc[EVSE_4, "occupancy_count"] == 0

    # Summary log lines must contain EVSE, packages (snapshots/deltas), events,
    # mean coverage, and duration.
    summary_logs = [
        rec.getMessage()
        for rec in caplog.records
        if rec.getMessage().startswith("Built AFIR day")
    ]
    assert len(summary_logs) == 2
    assert "evse=3" in summary_logs[0]
    assert "packages=5 (snapshots=1, deltas=4)" in summary_logs[0]
    assert "events=" in summary_logs[0]
    assert "mean_coverage=" in summary_logs[0]
    assert "duration=" in summary_logs[0]

    # --- Re-running Day 2 changes nothing ---
    before_events = pd.read_parquet(s2.events_path)
    before_daily = pd.read_parquet(s2.daily_path)
    before_state = pd.read_parquet(s2.state_path)
    before_sites = pd.read_parquet(s2.sites_path)

    s2_rerun = build_day(DAY2, tmp_path)
    assert s2_rerun.events_count == s2.events_count
    assert list(s2.events_path.parent.iterdir()) == [s2.events_path]
    assert list(s2.daily_path.parent.iterdir()) == [s2.daily_path]
    assert list(s2.state_path.parent.iterdir()) == [s2.state_path]
    assert list(s2.sites_path.parent.iterdir()) == [s2.sites_path]
    pd.testing.assert_frame_equal(pd.read_parquet(s2.events_path), before_events)
    pd.testing.assert_frame_equal(pd.read_parquet(s2.daily_path), before_daily)
    pd.testing.assert_frame_equal(pd.read_parquet(s2.sites_path), before_sites)
    after_state = pd.read_parquet(s2.state_path)
    pd.testing.assert_frame_equal(after_state, before_state)
    assert after_state.attrs == before_state.attrs

    # Recomputing an earlier day must not move state/last_built_day backwards.
    build_day(DAY1, tmp_path)
    assert read_last_built_day(tmp_path) == DAY2


def test_day_with_chain_break_marks_unknown_until_next_snapshot(tmp_path: Path):
    """A fetchlog gap invalidates the delta chain until a snapshot restores it."""
    _seed_two_day_fixtures(tmp_path)
    build_day(DAY1, tmp_path)

    # Day 3 scenario on DAY2: replace DAY2 fetchlog with a 90-minute outage
    # (02:00-03:30 Berlin, minutes 120..209) plus a cursor reset at 03:30 Berlin.
    for path in (tmp_path / "raw" / "afir" / "fetchlog").rglob("*.jsonl"):
        path.unlink()
    _write_alive_fetchlog(tmp_path, DAY1, [DYN_OFFER])
    _write_alive_fetchlog(
        tmp_path,
        DAY2,
        [DYN_OFFER],
        skip_minutes=set(range(120, 210)),
        reset_minutes={210},
    )

    dyn_sub = _sub(DYN_OFFER, "dyn", "101")
    # Delta during/right after gap (03:35 CET = 02:35 UTC): must stay unknown
    delta_after_gap = _make_snapshot_payload(
        pub_time="2026-12-01T03:35:00+01:00",
        point_status={
            "a3000000-0000-4000-8000-000000000001": (
                "charging",
                "2026-12-01T03:35:00+01:00",
            )
        },
        protocol="deltaPull",
    )
    _write_raw_bytes(
        tmp_path,
        dyn_sub,
        delta_after_gap,
        datetime(2026, 12, 1, 2, 35, 1, tzinfo=timezone.utc),
    )

    # Revalidating snapshot at 06:00 CET (05:00 UTC) restores valid=True
    reval_snapshot = _make_snapshot_payload(
        pub_time="2026-12-01T06:00:00+01:00",
        point_status={
            "a3000000-0000-4000-8000-000000000001": (
                "available",
                "2026-12-01T06:00:00+01:00",
            ),
            "a3000000-0000-4000-8000-000000000002": (
                "charging",
                "2026-12-01T06:00:00+01:00",
            ),
        },
        protocol="snapshotPull",
    )
    _write_raw_bytes(
        tmp_path,
        dyn_sub,
        reval_snapshot,
        datetime(2026, 12, 1, 5, 0, 1, tzinfo=timezone.utc),
    )

    summary = build_day(DAY2, tmp_path)
    assert summary.snapshots == 1
    assert summary.deltas == 2

    events2 = pd.read_parquet(summary.events_path)
    assert (events2["source"] == "gap").any()

    daily2 = pd.read_parquet(summary.daily_path).set_index("evse_id")
    # Point 1: known 00:00-02:00 (120 min) + 06:00-24:00 (1080 min); gap+invalid
    # delta 02:00-06:00 = 240 unknown min.
    assert daily2.loc[EVSE_1, "unknown_min"] == 240
    assert daily2.loc[EVSE_1, "available_min"] == 1200
    assert daily2.loc[EVSE_1, "coverage_pct"] == pytest.approx(100 * 1200 / 1440)
    # Point 4 was absent from the revalidating snapshot -> stays unknown 02:00-24:00
    assert daily2.loc[EVSE_4, "unknown_min"] == 1320

    state2 = pd.read_parquet(summary.state_path)
    assert DYN_OFFER in state2.attrs["afir_events"]["last_gap"]
    p4_valid = state2.loc[state2["evse_id"] == EVSE_4, "valid"].item()
    p1_valid = state2.loc[state2["evse_id"] == EVSE_1, "valid"].item()
    assert p4_valid is False
    assert p1_valid is True


def test_latest_static_selection_respects_day_end_and_skips_corrupt(tmp_path: Path):
    """Latest static package before day end wins; future and corrupt ones skip."""
    stat_sub = _sub(STAT_OFFER, "stat", "100")
    dyn_sub = _sub(DYN_OFFER, "dyn", "101")

    stat_v1 = json.loads((FIXTURES / "stat_small.json").read_text(encoding="utf-8"))
    # Set price of point 1 to 0.41 in older static package (2 days earlier)
    pt1_rate = stat_v1["payload"]["aegiEnergyInfrastructureTablePublication"][
        "energyInfrastructureTable"
    ][0]["energyInfrastructureSite"][0]["energyInfrastructureStation"][0][
        "refillPoint"
    ][
        0
    ][
        "aegiElectricChargingPoint"
    ][
        "electricEnergy"
    ][
        0
    ][
        "energyRate"
    ][
        0
    ][
        "energyPrice"
    ][
        0
    ]
    pt1_rate["value"] = 0.41
    _write_raw_bytes(
        tmp_path,
        stat_sub,
        json.dumps(stat_v1).encode("utf-8"),
        datetime(2026, 11, 28, 10, 0, 0, tzinfo=timezone.utc),
    )

    # Newer valid package on DAY1 morning (0.49 EUR/kWh) + corrupt record in same hour
    stat_v2 = copy.deepcopy(stat_v1)
    stat_v2["payload"]["aegiEnergyInfrastructureTablePublication"][
        "energyInfrastructureTable"
    ][0]["energyInfrastructureSite"][0]["energyInfrastructureStation"][0][
        "refillPoint"
    ][
        0
    ][
        "aegiElectricChargingPoint"
    ][
        "electricEnergy"
    ][
        0
    ][
        "energyRate"
    ][
        0
    ][
        "energyPrice"
    ][
        0
    ][
        "value"
    ] = 0.49
    _write_raw_bytes(
        tmp_path,
        stat_sub,
        json.dumps(stat_v2).encode("utf-8"),
        datetime(2026, 11, 30, 8, 10, 0, tzinfo=timezone.utc),
    )
    _write_raw_bytes(
        tmp_path,
        stat_sub,
        b"<xml>not-json</xml>",
        datetime(2026, 11, 30, 8, 20, 0, tzinfo=timezone.utc),
    )

    # Future static package at 23:10 UTC (= 2026-12-01 00:10 CET -> belongs to DAY2!)
    stat_v3 = copy.deepcopy(stat_v1)
    stat_v3["payload"]["aegiEnergyInfrastructureTablePublication"][
        "energyInfrastructureTable"
    ][0]["energyInfrastructureSite"][0]["energyInfrastructureStation"][0][
        "refillPoint"
    ][
        0
    ][
        "aegiElectricChargingPoint"
    ][
        "electricEnergy"
    ][
        0
    ][
        "energyRate"
    ][
        0
    ][
        "energyPrice"
    ][
        0
    ][
        "value"
    ] = 0.77
    _write_raw_bytes(
        tmp_path,
        stat_sub,
        json.dumps(stat_v3).encode("utf-8"),
        datetime(2026, 11, 30, 23, 10, 0, tzinfo=timezone.utc),
    )

    # Dynamic snapshot on DAY1
    _write_raw_bytes(
        tmp_path,
        dyn_sub,
        (FIXTURES / "dyn_snapshot.json").read_bytes(),
        datetime(2026, 11, 30, 22, 31, 0, tzinfo=timezone.utc),
    )
    _write_alive_fetchlog(tmp_path, DAY1, [DYN_OFFER])

    summary = build_day(DAY1, tmp_path)
    daily1 = pd.read_parquet(summary.daily_path).set_index("evse_id")
    assert daily1.loc[EVSE_1, "price_kwh_min"] == pytest.approx(0.49)


def test_multiple_offers_with_quiet_carry_in_day_and_push_nanoseconds(tmp_path: Path):
    """Per-offer processing handles multiple offers, push timestamps, quiet days."""
    _write_raw_bytes(
        tmp_path,
        _sub("stat-a", "stat", "100"),
        (FIXTURES / "stat_small.json").read_bytes(),
        datetime(2026, 11, 30, 10, 0, 0, tzinfo=timezone.utc),
    )
    _write_raw_bytes(
        tmp_path,
        _sub("stat-tesla", "stat", "101"),
        (FIXTURES / "stat_tesla_like.json").read_bytes(),
        datetime(2026, 11, 30, 10, 0, 0, tzinfo=timezone.utc),
    )

    _write_raw_bytes(
        tmp_path,
        _sub("dyn-a", "dyn", "200"),
        (FIXTURES / "dyn_snapshot.json").read_bytes(),
        datetime(2026, 11, 30, 22, 31, 0, tzinfo=timezone.utc),
        source="push",
        received_at="2026-11-30T22:31:00.123456789+00:00",
        seq=1,
    )
    _write_raw_bytes(
        tmp_path,
        _sub("dyn-tesla", "dyn", "201"),
        (FIXTURES / "dyn_tesla_like.json").read_bytes(),
        datetime(2026, 11, 30, 14, 0, 1, tzinfo=timezone.utc),
    )
    _write_alive_fetchlog(tmp_path, DAY1, ["dyn-a", "dyn-tesla"])
    # Day 2: zero raw files for both offers, still alive -> carry-in fills rows
    _write_alive_fetchlog(tmp_path, DAY2, ["dyn-a", "dyn-tesla"])

    s1, s2 = build_range(DAY1, DAY2, tmp_path)
    daily1 = pd.read_parquet(s1.daily_path)
    daily2 = pd.read_parquet(s2.daily_path)

    assert set(daily1["offer_id"]) == {"dyn-a", "dyn-tesla"}
    assert set(daily2["offer_id"]) == {"dyn-a", "dyn-tesla"}
    assert len(daily2) == len(daily1)
    assert s2.packages_total == 0
    assert s2.events_count == 0
    # Known points (available/occupied) carry full 100% coverage across the quiet day,
    # while points whose snapshot status was "unknown" remain at 0%.
    known_day2 = daily2[daily2["evse_id"].isin([EVSE_1, EVSE_2])]
    assert known_day2["coverage_pct"].tolist() == pytest.approx([100.0, 100.0])
    tesla_day2 = daily2[daily2["offer_id"] == "dyn-tesla"]
    assert (tesla_day2["occupied_min"] == 1440).any()


def test_corrupt_dynamic_record_is_skipped_and_empty_day_writes_valid_files(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    """Corrupt dynamic bodies are skipped with warnings; an empty day still succeeds."""
    dyn_sub = _sub(DYN_OFFER, "dyn", "101")
    _write_raw_bytes(
        tmp_path,
        dyn_sub,
        b"not valid json {{{",
        datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc),
    )

    with caplog.at_level(logging.WARNING, logger="etl.afir.build_day"):
        summary = build_day(DAY1, tmp_path)

    assert any(
        "Skipping unreadable raw payload" in r.getMessage() for r in caplog.records
    )
    assert summary.evse_count == 0
    assert summary.packages_total == 0
    assert summary.events_count == 0
    assert summary.mean_coverage_pct is None
    assert pq.ParquetFile(summary.events_path).read().num_rows == 0
    assert pq.ParquetFile(summary.daily_path).read().num_rows == 0
    assert pq.ParquetFile(summary.state_path).read().num_rows == 0
    assert pq.ParquetFile(summary.sites_path).read().num_rows == 0
    assert pq.read_schema(summary.sites_path).equals(SITES_SCHEMA)
    # The offer with only a corrupt package still gets a row: nothing usable.
    quality = pd.read_parquet(summary.quality_path)
    assert quality["offer_id"].tolist() == [DYN_OFFER]
    assert quality.loc[0, "evse_count"] == 0
    assert pd.isna(quality.loc[0, "mean_coverage_pct"])
    assert read_last_built_day(tmp_path) == DAY1


def test_dst_spring_and_autumn_days_cover_exact_berlin_hours(tmp_path: Path):
    """DST transition days (23 h and 25 h) read the exact UTC boundary hours."""
    stat_sub = _sub(STAT_OFFER, "stat", "100")
    dyn_sub = _sub(DYN_OFFER, "dyn", "101")
    _write_raw_bytes(
        tmp_path,
        stat_sub,
        (FIXTURES / "stat_small.json").read_bytes(),
        datetime(2026, 3, 28, 12, 0, 0, tzinfo=timezone.utc),
    )

    # Spring forward: 2026-03-29 Europe/Berlin = [23:00Z, 22:00Z) (23 h = 1380 min)
    spring_day = date(2026, 3, 29)
    spring_snap = _make_snapshot_payload(
        pub_time="2026-03-29T00:05:00+01:00",
        point_status={
            "a3000000-0000-4000-8000-000000000001": (
                "available",
                "2026-03-28T23:00:00+00:00",
            )
        },
    )
    _write_raw_bytes(
        tmp_path,
        dyn_sub,
        spring_snap,
        datetime(2026, 3, 28, 23, 5, 0, tzinfo=timezone.utc),
    )
    _write_alive_fetchlog(tmp_path, spring_day, [DYN_OFFER])

    s_spring = build_day(spring_day, tmp_path)
    daily_spring = pd.read_parquet(s_spring.daily_path).set_index("evse_id")
    assert daily_spring.loc[EVSE_1, "available_min"] == 1380

    # Fall back: 2026-10-25 Europe/Berlin = [22:00Z, 23:00Z) (25 h = 1500 min)
    autumn_day = date(2026, 10, 25)
    autumn_snap = _make_snapshot_payload(
        pub_time="2026-10-25T00:05:00+02:00",
        point_status={
            "a3000000-0000-4000-8000-000000000001": (
                "available",
                "2026-10-24T22:00:00+00:00",
            )
        },
    )
    _write_raw_bytes(
        tmp_path,
        dyn_sub,
        autumn_snap,
        datetime(2026, 10, 24, 22, 5, 0, tzinfo=timezone.utc),
    )
    _write_alive_fetchlog(tmp_path, autumn_day, [DYN_OFFER])

    s_autumn = build_day(autumn_day, tmp_path)
    daily_autumn = pd.read_parquet(s_autumn.daily_path).set_index("evse_id")
    assert daily_autumn.loc[EVSE_1, "available_min"] == 1500


def test_last_built_day_not_updated_when_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A failed state write must leave ``state/last_built_day`` untouched."""
    _seed_two_day_fixtures(tmp_path)

    def fail_write_state(*args, **kwargs):
        """Simulate a disk failure when writing the end state."""
        raise OSError("disk full")

    monkeypatch.setattr(build_day_mod, "write_state", fail_write_state)
    with pytest.raises(OSError, match="disk full"):
        build_day(DAY1, tmp_path)

    assert read_last_built_day(tmp_path) is None


def test_cli_range_validation_and_env_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """CLI handles valid runs, AFIR_DATA_DIR fallback, and invalid arguments."""
    _seed_two_day_fixtures(tmp_path)

    # Invalid date formats and reversed range return exit code 2
    assert main(["--date", "20261130", "--data-dir", str(tmp_path)]) == 2
    assert main(["--date", "2026-13-01", "--data-dir", str(tmp_path)]) == 2
    assert (
        main(
            [
                "--date",
                "2026-12-02",
                "--until",
                "2026-12-01",
                "--data-dir",
                str(tmp_path),
            ]
        )
        == 2
    )

    # Invalid AFIR_CURSOR_MAX_AGE_MIN yields ConfigError -> exit code 2
    monkeypatch.setenv("AFIR_CURSOR_MAX_AGE_MIN", "0")
    assert main(["--date", "2026-11-30", "--data-dir", str(tmp_path)]) == 2
    monkeypatch.delenv("AFIR_CURSOR_MAX_AGE_MIN")

    # AFIR_DATA_DIR fallback without --data-dir
    monkeypatch.setenv("AFIR_DATA_DIR", str(tmp_path))
    assert main(["--date", "2026-11-30", "--until", "2026-12-01"]) == 0
    assert read_last_built_day(tmp_path) == DAY2


def test_cli_module_invocation_smoke(tmp_path: Path):
    """Running ``python -m etl.afir.build_day`` as a subprocess succeeds."""
    _seed_two_day_fixtures(tmp_path)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "etl.afir.build_day",
            "--date",
            DAY1.isoformat(),
            "--until",
            DAY2.isoformat(),
            "--data-dir",
            str(tmp_path),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert read_last_built_day(tmp_path) == DAY2
    assert (
        tmp_path / "curated" / "afir_daily" / "date=2026-12-01" / "daily.parquet"
    ).is_file()


def test_last_built_day_does_not_jump_across_unbuilt_days(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    """Skipping earlier days must not advance ``state/last_built_day``."""
    _seed_two_day_fixtures(tmp_path)

    build_day(DAY1, tmp_path)
    assert read_last_built_day(tmp_path) == DAY1

    with caplog.at_level(logging.WARNING, logger="etl.afir.build_day"):
        build_day(DAY3, tmp_path)

    assert read_last_built_day(tmp_path) == DAY1
    assert any("across unbuilt day(s)" in r.getMessage() for r in caplog.records)

    build_day(DAY2, tmp_path)
    assert read_last_built_day(tmp_path) == DAY2

    build_day(DAY3, tmp_path)
    assert read_last_built_day(tmp_path) == DAY3


def test_missing_fetchlog_invalidates_carried_state(tmp_path: Path):
    """A carried offer with no fetchlog entries for a full day gets invalidated."""
    _seed_two_day_fixtures(tmp_path)
    build_day(DAY1, tmp_path)

    # Remove all DAY2 fetchlog files so DYN_OFFER has zero fetchlog records on DAY2.
    for path in (tmp_path / "raw" / "afir" / "fetchlog" / "date=2026-11-30").glob(
        "23Z.jsonl"
    ):
        path.unlink()
    day2_log_dir = tmp_path / "raw" / "afir" / "fetchlog" / "date=2026-12-01"
    for path in day2_log_dir.glob("*.jsonl"):
        if path.name != "23Z.jsonl":
            path.unlink()

    s2 = build_day(DAY2, tmp_path)
    events2 = pd.read_parquet(s2.events_path)
    gap_rows = events2[events2["source"] == "gap"]
    assert not gap_rows.empty
    assert (gap_rows["ts"] == pd.Timestamp(day_bounds_utc(DAY2)[0])).all()

    daily2 = pd.read_parquet(s2.daily_path)
    assert (daily2["unknown_min"] == 1440).all()

    state2 = pd.read_parquet(s2.state_path)
    assert not state2["valid"].any()

    # A delta on DAY3 (with alive fetchlog) must not revalidate without a snapshot.
    dyn_sub = _sub(DYN_OFFER, "dyn", "101")
    delta_day3 = _make_snapshot_payload(
        pub_time="2026-12-02T08:00:00+01:00",
        point_status={
            "a3000000-0000-4000-8000-000000000001": (
                "available",
                "2026-12-02T08:00:00+01:00",
            )
        },
        protocol="deltaPull",
    )
    _write_raw_bytes(
        tmp_path,
        dyn_sub,
        delta_day3,
        datetime(2026, 12, 2, 7, 0, 1, tzinfo=timezone.utc),
    )
    _write_alive_fetchlog(tmp_path, DAY3, [DYN_OFFER])

    s3 = build_day(DAY3, tmp_path)
    daily3 = pd.read_parquet(s3.daily_path)
    assert (daily3["unknown_min"] == 1440).all()
    state3 = pd.read_parquet(s3.state_path)
    assert not state3["valid"].any()


def test_raw_read_oserror_aborts_day_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Real disk-read OSErrors on raw files must abort the build."""
    _seed_two_day_fixtures(tmp_path)
    build_day(DAY1, tmp_path)

    real_iter_raw = build_day_mod.iter_raw

    def fail_on_dyn_read(path: Path):
        """Raise OSError when reading the DAY2 dynamic raw file."""
        if "dyn" in path.parts and "23Z.jsonl.gz" in path.name:
            raise OSError("disk read error")
        return real_iter_raw(path)

    monkeypatch.setattr(build_day_mod, "iter_raw", fail_on_dyn_read)
    with pytest.raises(OSError, match="disk read error"):
        build_day(DAY2, tmp_path)

    assert not (
        tmp_path
        / "curated"
        / "afir_events"
        / "year=2026"
        / "month=12"
        / "events_2026-12-01.parquet"
    ).exists()
    assert not (
        tmp_path / "curated" / "afir_daily" / "date=2026-12-01" / "daily.parquet"
    ).exists()
    assert not (
        tmp_path / "state" / "afir_state" / "date=2026-12-01" / "state.parquet"
    ).exists()
    assert not (
        tmp_path
        / "curated"
        / "afir_sites"
        / "snapshot_date=2026-12-01"
        / "sites.parquet"
    ).exists()
    assert read_last_built_day(tmp_path) == DAY1


def test_corrupt_gzip_body_is_skipped_with_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    """Corrupt gzipped bodies (as preserved by push receiver) skip with a warning."""
    dyn_sub = _sub(DYN_OFFER, "dyn", "101")
    _write_raw_bytes(
        tmp_path,
        dyn_sub,
        b"\x1f\x8b\x08\x00truncated",
        datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc),
    )

    with caplog.at_level(logging.WARNING, logger="etl.afir.build_day"):
        summary = build_day(DAY1, tmp_path)

    assert any(
        "Skipping unreadable raw payload" in r.getMessage() for r in caplog.records
    )
    assert summary.packages_total == 0
    assert summary.events_count == 0
    assert read_last_built_day(tmp_path) == DAY1


def test_sites_snapshot_merges_offers_updates_and_carries_forward_for_events(
    tmp_path: Path,
):
    """Multi-offer snapshot updates fresh offers and carries forward quiet ones.

    Also verifies that a carried-forward snapshot (after raw files are gone)
    still serves as the ``refill_point_idg -> evse_id`` lookup table for #77.
    """
    enbw_doc = json.loads(
        (FIXTURES / "stat_enbw_like.json").read_text(encoding="utf-8")
    )
    tesla_bytes = (FIXTURES / "stat_tesla_like.json").read_bytes()

    _write_raw_bytes(
        tmp_path,
        _sub("stat-enbw", "stat", "100"),
        json.dumps(enbw_doc).encode("utf-8"),
        datetime(2026, 11, 30, 8, 0, 0, tzinfo=timezone.utc),
    )
    _write_raw_bytes(
        tmp_path,
        _sub("stat-tesla", "stat", "101"),
        tesla_bytes,
        datetime(2026, 11, 30, 9, 0, 0, tzinfo=timezone.utc),
    )

    s1 = build_day(DAY1, tmp_path)
    sites1 = pd.read_parquet(s1.sites_path)
    assert list(sites1.columns) == SITES_SCHEMA.names
    assert set(sites1["offer_id"]) == {"stat-enbw", "stat-tesla"}
    enbw1 = sites1[sites1["offer_id"] == "stat-enbw"]
    tesla1 = sites1[sites1["offer_id"] == "stat-tesla"]
    assert enbw1["station_id_bnetza"].notna().all()
    assert enbw1["postcode"].eq("70173").all()
    assert tesla1["evse_id"].notna().all()
    assert tesla1["station_id_bnetza"].isna().all()

    # Day 2: remove stat-tesla raw files completely so it must come from the
    # Day 1 snapshot; update stat-enbw with a new package at 23:10 UTC on
    # 2026-11-30 (= 00:10 CET on 2026-12-01, belonging to Day 2).
    shutil.rmtree(tmp_path / "raw" / "afir" / "stat" / "offer_id=stat-tesla")
    enbw_v2 = json.loads(
        json.dumps(enbw_doc).replace('"postcode": "70173"', '"postcode": "70174"')
    )
    _write_raw_bytes(
        tmp_path,
        _sub("stat-enbw", "stat", "100"),
        json.dumps(enbw_v2).encode("utf-8"),
        datetime(2026, 11, 30, 23, 10, 0, tzinfo=timezone.utc),
    )

    # Dynamic snapshot for Tesla arrives on Day 2 with no raw stat-tesla on disk.
    _write_raw_bytes(
        tmp_path,
        _sub("dyn-tesla", "dyn", "201"),
        (FIXTURES / "dyn_tesla_like.json").read_bytes(),
        datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc),
    )
    _write_alive_fetchlog(tmp_path, DAY2, ["dyn-tesla"])

    s2 = build_day(DAY2, tmp_path)
    sites2 = pd.read_parquet(s2.sites_path)
    assert set(sites2["offer_id"]) == {"stat-enbw", "stat-tesla"}
    enbw2 = sites2[sites2["offer_id"] == "stat-enbw"].reset_index(drop=True)
    tesla2 = sites2[sites2["offer_id"] == "stat-tesla"].reset_index(drop=True)
    assert enbw2["postcode"].eq("70174").all()
    pd.testing.assert_frame_equal(tesla2, tesla1.reset_index(drop=True))

    # Carried-forward snapshot resolved Tesla's refill_point_idg -> evse_id in #77.
    daily2 = pd.read_parquet(s2.daily_path)
    assert set(daily2["evse_id"]) == set(tesla1["evse_id"].dropna())


def test_sites_snapshot_respects_day_end_backfill_and_sparse_history(tmp_path: Path):
    """Latest package before day end wins; backfills ignore future snapshots."""
    stat_sub = _sub(STAT_OFFER, "stat", "100")
    base_text = (FIXTURES / "stat_small.json").read_text(encoding="utf-8")

    def with_postcode(postcode: str) -> bytes:
        """Clone ``stat_small.json`` with a custom Berlin station postcode."""
        return base_text.replace(
            '"postcode": "10115"', f'"postcode": "{postcode}"'
        ).encode("utf-8")

    # Day 1 morning (10115), Day 1 afternoon (10117), Day 2 at 23:10 UTC (10119)
    _write_raw_bytes(
        tmp_path,
        stat_sub,
        with_postcode("10115"),
        datetime(2026, 11, 30, 8, 0, 0, tzinfo=timezone.utc),
    )
    _write_raw_bytes(
        tmp_path,
        stat_sub,
        with_postcode("10117"),
        datetime(2026, 11, 30, 15, 0, 0, tzinfo=timezone.utc),
    )
    _write_raw_bytes(
        tmp_path,
        stat_sub,
        with_postcode("10119"),
        datetime(2026, 11, 30, 23, 10, 0, tzinfo=timezone.utc),
    )

    s1 = build_day(DAY1, tmp_path)
    s2 = build_day(DAY2, tmp_path)
    assert (
        pd.read_parquet(s1.sites_path)
        .loc[lambda d: d["evse_id"] == EVSE_1, "postcode"]
        .item()
        == "10117"
    )
    assert (
        pd.read_parquet(s2.sites_path)
        .loc[lambda d: d["evse_id"] == EVSE_1, "postcode"]
        .item()
        == "10119"
    )

    # Backfilling Day 1 after Day 2 exists must not pull in Day 2's snapshot.
    s1_backfill = build_day(DAY1, tmp_path)
    assert (
        pd.read_parquet(s1_backfill.sites_path)
        .loc[lambda d: d["evse_id"] == EVSE_1, "postcode"]
        .item()
        == "10117"
    )

    # Remove raw and Day 2's file (leaving an empty Day 2 dir + junk dir) -> Day 3
    # still finds Day 1's snapshot strictly before Day 3.
    shutil.rmtree(tmp_path / "raw" / "afir" / "stat")
    s2.sites_path.unlink()
    (tmp_path / "curated" / "afir_sites" / "not-a-partition").mkdir()
    (tmp_path / "curated" / "afir_sites" / "snapshot_date=2026-02-30").mkdir()

    s3 = build_day(DAY3, tmp_path)
    assert (
        pd.read_parquet(s3.sites_path)
        .loc[lambda d: d["evse_id"] == EVSE_1, "postcode"]
        .item()
        == "10117"
    )


def test_sites_snapshot_carry_forward_beats_older_raw_on_quiet_day(tmp_path: Path):
    """When today has no static package, the previous snapshot wins over stale raw."""
    stat_sub = _sub(STAT_OFFER, "stat", "100")
    base_text = (FIXTURES / "stat_small.json").read_text(encoding="utf-8")

    def with_postcode(postcode: str) -> bytes:
        """Clone ``stat_small.json`` with a custom Berlin station postcode."""
        return base_text.replace(
            '"postcode": "10115"', f'"postcode": "{postcode}"'
        ).encode("utf-8")

    # Day 0 raw (old) and Day 1 raw (current)
    _write_raw_bytes(
        tmp_path,
        stat_sub,
        with_postcode("10000"),
        datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc),
    )
    day1_raw = _write_raw_bytes(
        tmp_path,
        stat_sub,
        with_postcode("10117"),
        datetime(2026, 11, 30, 10, 0, 0, tzinfo=timezone.utc),
    )

    build_day(DAY1, tmp_path)
    # Remove Day 1 raw while leaving Day 0 raw on disk; Day 2 has no new raw.
    day1_raw.unlink()

    s2 = build_day(DAY2, tmp_path)
    assert (
        pd.read_parquet(s2.sites_path)
        .loc[lambda d: d["evse_id"] == EVSE_1, "postcode"]
        .item()
        == "10117"
    )


def test_sites_snapshot_applies_static_update_after_skipped_day(tmp_path: Path):
    """A static update on a skipped day must beat an older carried snapshot."""
    stat_sub = _sub(STAT_OFFER, "stat", "100")
    base_text = (FIXTURES / "stat_small.json").read_text(encoding="utf-8")

    def with_postcode(postcode: str) -> bytes:
        """Clone ``stat_small.json`` with a custom Berlin station postcode."""
        return base_text.replace(
            '"postcode": "10115"', f'"postcode": "{postcode}"'
        ).encode("utf-8")

    _write_raw_bytes(
        tmp_path,
        stat_sub,
        with_postcode("10115"),
        datetime(2026, 11, 30, 10, 0, 0, tzinfo=timezone.utc),
    )
    _write_raw_bytes(
        tmp_path,
        _sub("stat-tesla", "stat", "101"),
        (FIXTURES / "stat_tesla_like.json").read_bytes(),
        datetime(2026, 11, 30, 10, 0, 0, tzinfo=timezone.utc),
    )
    s1 = build_day(DAY1, tmp_path)
    tesla1 = (
        pd.read_parquet(s1.sites_path)
        .loc[lambda d: d["offer_id"] == "stat-tesla"]
        .reset_index(drop=True)
    )

    # Day 2 gets a newer raw package for STAT_OFFER, while DAY2 itself is never built,
    # and stat-tesla's raw files are removed before building DAY3.
    _write_raw_bytes(
        tmp_path,
        stat_sub,
        with_postcode("10117"),
        datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc),
    )
    shutil.rmtree(tmp_path / "raw" / "afir" / "stat" / "offer_id=stat-tesla")

    s3 = build_day(DAY3, tmp_path)
    sites3 = pd.read_parquet(s3.sites_path)
    assert sites3.loc[lambda d: d["evse_id"] == EVSE_1, "postcode"].item() == "10117"
    tesla3 = sites3.loc[lambda d: d["offer_id"] == "stat-tesla"].reset_index(drop=True)
    pd.testing.assert_frame_equal(tesla3, tesla1)


def test_last_built_day_not_updated_when_write_sites_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A failed ``afir_sites`` write must leave ``state/last_built_day`` untouched."""
    _seed_two_day_fixtures(tmp_path)

    def fail_write_sites(*args, **kwargs):
        """Simulate a disk failure when writing the static snapshot."""
        raise OSError("disk full")

    monkeypatch.setattr(build_day_mod, "write_sites", fail_write_sites)
    with pytest.raises(OSError, match="disk full"):
        build_day(DAY1, tmp_path)

    assert read_last_built_day(tmp_path) is None


def test_build_day_enriches_sites_with_ags_and_bnetza_register(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """``build_day`` enriches ``afir_sites`` with AGS and BNetzA register links."""
    _write_raw_bytes(
        tmp_path,
        _sub("stat-enbw", "stat", "100"),
        (FIXTURES / "stat_enbw_like.json").read_bytes(),
        datetime(2026, 11, 30, 8, 0, 0, tzinfo=timezone.utc),
    )
    tesla_text = (FIXTURES / "stat_tesla_like.json").read_text(encoding="utf-8")
    _write_raw_bytes(
        tmp_path,
        _sub("stat-tesla", "stat", "101"),
        tesla_text.replace("DE*SYT", "DE*TSL").encode("utf-8"),
        datetime(2026, 11, 30, 9, 0, 0, tzinfo=timezone.utc),
    )

    register = pd.DataFrame(
        [
            {
                "ladestation_id": 9900123,
                "ladepunkt_id": "9900123-0#CCS",
                "BetreiberBereinigt": "EnBW mobility+ AG und Co. KG",
                "Breitengrad": 48.77845,
                "Laengengrad": 9.18001,
                "PLZ": "70173",
                "LadeleistungInKW": 300.0,
            },
            {
                "ladestation_id": 9900123,
                "ladepunkt_id": "9900123-1#Typ2",
                "BetreiberBereinigt": "EnBW mobility+ AG und Co. KG",
                "Breitengrad": 48.77845,
                "Laengengrad": 9.18001,
                "PLZ": "70173",
                "LadeleistungInKW": 22.0,
            },
            {
                "ladestation_id": 500777,
                "ladepunkt_id": "500777-0#CCS",
                "BetreiberBereinigt": "Tesla Germany GmbH",
                "Breitengrad": 53.55118,
                "Laengengrad": 9.99368,
                "PLZ": "20095",
                "LadeleistungInKW": 250.0,
            },
            {
                "ladestation_id": 500777,
                "ladepunkt_id": "500777-1#CCS",
                "BetreiberBereinigt": "Tesla Germany GmbH",
                "Breitengrad": 53.55118,
                "Laengengrad": 9.99368,
                "PLZ": "20095",
                "LadeleistungInKW": 250.0,
            },
            {
                "ladestation_id": 500777,
                "ladepunkt_id": "500777-2#CCS",
                "BetreiberBereinigt": "Tesla Germany GmbH",
                "Breitengrad": 53.55118,
                "Laengengrad": 9.99368,
                "PLZ": "20095",
                "LadeleistungInKW": 250.0,
            },
        ]
    )
    monkeypatch.setattr(build_day_mod, "load_bnetza_register", lambda: register)

    summary = build_day(DAY1, tmp_path)
    sites = pd.read_parquet(summary.sites_path)

    enbw = sites[sites["offer_id"] == "stat-enbw"]
    assert (enbw["ags"] == "08111").all()
    assert (enbw["kreis"] == "Stuttgart").all()
    assert (enbw["bundesland"] == "Baden-Württemberg").all()
    assert (enbw["match_method"] == "station_id").all()
    assert (enbw["bnetza_ladestation_id"] == "9900123").all()
    assert set(enbw["bnetza_ladepunkt_id"]) == {"9900123-0#CCS", "9900123-1#Typ2"}

    tesla = sites[sites["offer_id"] == "stat-tesla"]
    assert (tesla["ags"] == "02000").all()
    assert (tesla["kreis"] == "Hamburg").all()
    assert (tesla["bundesland"] == "Hamburg").all()
    assert (tesla["match_method"] == "coords").all()
    assert (tesla["bnetza_ladestation_id"] == "500777").all()
    assert tesla["bnetza_ladepunkt_id"].isna().all()
    assert (tesla["match_distance_m"] < 20.0).all()


def test_build_day_continues_with_ags_when_r2_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Unreachable R2 keeps BNetzA columns None while still populating AGS."""
    _write_raw_bytes(
        tmp_path,
        _sub("stat-enbw", "stat", "100"),
        (FIXTURES / "stat_enbw_like.json").read_bytes(),
        datetime(2026, 11, 30, 8, 0, 0, tzinfo=timezone.utc),
    )
    monkeypatch.setattr(build_day_mod, "load_bnetza_register", lambda: None)

    summary = build_day(DAY1, tmp_path)
    sites = pd.read_parquet(summary.sites_path)

    assert (sites["ags"] == "08111").all()
    assert (sites["bundesland"] == "Baden-Württemberg").all()
    assert sites["bnetza_ladestation_id"].isna().all()
    assert sites["bnetza_ladepunkt_id"].isna().all()
    assert sites["match_method"].isna().all()
    assert sites["match_distance_m"].isna().all()


@pytest.mark.parametrize("missing_index", [False, True], ids=["complete", "no-shx"])
def test_daily_runner_checks_shapefile_index_before_district_enrichment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    missing_index: bool,
) -> None:
    """A missing index warns at startup and blocks the real district join."""
    shapefile = tmp_path / "VG250_KRS.shp"
    gpd.GeoDataFrame(
        {"AGS": ["11000"], "GEN": ["Synthetic district"]},
        geometry=[box(13.3, 52.4, 13.5, 52.6)],
        crs="EPSG:4326",
    ).to_file(shapefile, encoding="UTF-8")
    index = shapefile.with_suffix(".shx")
    if missing_index:
        index.unlink()
    monkeypatch.setattr(daily_runner.bnetza_update, "SHAPEFILE", shapefile)
    monkeypatch.delenv("AFIR_R2_BUCKET", raising=False)
    monkeypatch.delenv("AFIR_RAW_RETENTION_DAYS", raising=False)
    monkeypatch.delenv("AFIR_MIN_FREE_GB", raising=False)
    monkeypatch.delenv("AFIR_DAILY_MIN_FREE_GB", raising=False)
    monkeypatch.delenv("AFIR_EVENTS_RETENTION_DAYS", raising=False)
    monkeypatch.setattr(
        shutil, "disk_usage", lambda _path: SimpleNamespace(free=50 * BYTES_PER_GB)
    )
    _write_raw_bytes(
        tmp_path,
        _sub(STAT_OFFER, "stat"),
        (FIXTURES / "stat_small.json").read_bytes(),
        datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc),
    )
    monkeypatch.setattr(
        daily_runner,
        "run_loop",
        lambda data_dir, now, **_kwargs: daily_runner.run_once(data_dir, now()),
    )

    now = datetime.combine(DAY2, daily_runner.RUN_TIME, tzinfo=daily_runner.BERLIN_TZ)
    with caplog.at_level(logging.WARNING):
        assert daily_runner.main(["--data-dir", str(tmp_path)], now=lambda: now) == 0

    warnings = [
        message
        for name, level, message in caplog.record_tuples
        if name == daily_runner.__name__ and level == logging.WARNING
    ]
    if missing_index:
        assert any(f"Cannot read district shapefile {index}" in msg for msg in warnings)
        assert f"Build of {DAY1} failed" in caplog.text
        assert read_last_built_day(tmp_path) is None
    else:
        assert not warnings
        assert read_last_built_day(tmp_path) == DAY1
        sites = pd.read_parquet(tmp_path / "curated" / "afir_sites")
        assert set(sites["ags"].dropna()) == {"11000"}


def test_build_day_writes_serving_files_and_protects_last_built_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """``build_day`` updates serving aggregates and aborts watermark on failure."""
    _seed_two_day_fixtures(tmp_path)

    s1 = build_day(DAY1, tmp_path)
    assert s1.kreis_serving_path == tmp_path / "serving" / "afir_kreis_day.parquet"
    assert (
        s1.operator_serving_path == tmp_path / "serving" / "afir_operator_day.parquet"
    )
    assert pq.read_schema(s1.kreis_serving_path).equals(KREIS_DAY_SCHEMA)
    assert pq.read_schema(s1.operator_serving_path).equals(OPERATOR_DAY_SCHEMA)

    def fail_build_serving(*args, **kwargs):
        """Simulate a disk failure while rebuilding serving files."""
        raise OSError("serving disk full")

    monkeypatch.setattr(build_day_mod, "build_serving", fail_build_serving)
    with pytest.raises(OSError, match="serving disk full"):
        build_day(DAY2, tmp_path)

    assert read_last_built_day(tmp_path) == DAY1


def test_build_day_writes_quality_report_and_logs_worst_offers(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    """``build_day`` writes ``afir_quality`` per day and logs the worst offers."""
    _seed_two_day_fixtures(tmp_path)
    # A collector run that stored a package at 10:00 UTC on day 2.
    append_fetchlog(
        tmp_path,
        datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc),
        [
            FetchLogResult(
                offer_id=DYN_OFFER,
                subscription_id="101",
                kind="dyn",
                final_outcome="limit",
                packages=1,
            )
        ],
    )

    with caplog.at_level(logging.INFO, logger="etl.afir.quality"):
        s1, s2 = build_range(DAY1, DAY2, tmp_path)

    assert s1.quality_path == (
        tmp_path / "curated" / "afir_quality" / "date=2026-11-30" / "quality.parquet"
    )
    assert pq.read_schema(s1.quality_path).equals(QUALITY_SCHEMA)

    day1 = pd.read_parquet(s1.quality_path)
    assert day1["offer_id"].tolist() == [DYN_OFFER]
    row1 = day1.iloc[0]
    assert row1["evse_count"] == 3
    assert row1["mean_coverage_pct"] == pytest.approx(s1.mean_coverage_pct)
    assert row1["event_count"] == s1.events_count
    assert row1["snapshot_count"] == 1
    assert row1["delta_count"] == 4
    assert row1["snapshots_without_container"] == 0
    # Static master data has an offer of its own; the dynamic point without an
    # EVSE-ID is still found there by its point ID.
    assert row1["status_without_master"] == 0
    assert row1["points_without_evse_id"] == 1
    assert row1["evse_id_fallback_pct"] == pytest.approx(0.0)
    assert row1["limit_unavailable_pct"] == 0.0
    assert pd.isna(row1["minutes_since_data"])

    row2 = pd.read_parquet(s2.quality_path).iloc[0]
    assert row2["snapshot_count"] == 0
    assert row2["delta_count"] == 1
    assert row2["mean_coverage_pct"] == pytest.approx(100.0)
    assert row2["limit_unavailable_pct"] == pytest.approx(100.0 / 1441)
    assert row2["minutes_since_data"] == 780

    worst = [
        rec.getMessage()
        for rec in caplog.records
        if rec.getMessage().startswith("Worst AFIR coverage")
    ]
    assert worst == [
        f"Worst AFIR coverage on 2026-11-30: {DYN_OFFER}=2.55% (evse=3)",
        f"Worst AFIR coverage on 2026-12-01: {DYN_OFFER}=100.00% (evse=3)",
    ]

    # A re-run replaces the partition.
    build_day(DAY2, tmp_path)
    assert list(s2.quality_path.parent.iterdir()) == [s2.quality_path]
    pd.testing.assert_frame_equal(
        pd.read_parquet(s2.quality_path), pd.DataFrame([row2]).reset_index(drop=True)
    )


def test_last_built_day_not_updated_when_write_quality_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A failed ``afir_quality`` write must leave ``state/last_built_day`` untouched."""
    _seed_two_day_fixtures(tmp_path)

    def fail_write_quality(*args, **kwargs):
        """Simulate a disk failure when writing the quality report."""
        raise OSError("quality disk full")

    monkeypatch.setattr(build_day_mod, "write_quality", fail_write_quality)
    with pytest.raises(OSError, match="quality disk full"):
        build_day(DAY1, tmp_path)

    assert read_last_built_day(tmp_path) is None


def test_build_day_processes_snapshots_without_message_container(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    """Packages without ``messageContainer`` produce events, daily rows, and quality."""
    stat_sub = _sub(STAT_OFFER, "stat", "100")
    dyn_sub = _sub(DYN_OFFER, "dyn", "101")

    _write_raw_bytes(
        tmp_path,
        stat_sub,
        (FIXTURES / "stat_small.json").read_bytes(),
        datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc),
    )

    first_doc = json.loads((FIXTURES / "dyn_gpjoule_like.json").read_text("utf-8"))
    second_doc = copy.deepcopy(first_doc)
    pub2 = second_doc["payload"]["aegiEnergyInfrastructureStatusPublication"]
    pub2["publicationTime"] = "2026-11-30T23:40:00.000+01:00"
    pt1 = pub2["energyInfrastructureSiteStatus"][0][
        "energyInfrastructureStationStatus"
    ][0]["refillPointStatus"][0]["aegiElectricChargingPointStatus"]
    pt1["status"]["value"] = "charging"
    pt1["lastUpdated"] = "2026-11-30T23:40:00+01:00"

    _write_raw_bytes(
        tmp_path,
        dyn_sub,
        json.dumps(first_doc).encode("utf-8"),
        datetime(2026, 11, 30, 22, 30, 1, tzinfo=timezone.utc),
    )
    _write_raw_bytes(
        tmp_path,
        dyn_sub,
        json.dumps(second_doc).encode("utf-8"),
        datetime(2026, 11, 30, 22, 40, 1, tzinfo=timezone.utc),
    )
    _write_alive_fetchlog(tmp_path, DAY1, [DYN_OFFER])

    with caplog.at_level(logging.INFO, logger="etl.afir.parser.parse_dynamic"):
        summary = build_day(DAY1, tmp_path)

    assert summary.packages_total == 2
    assert summary.snapshots == 2
    assert summary.deltas == 0
    assert summary.evse_count == 3
    assert summary.events_count == 5

    events = pd.read_parquet(summary.events_path)
    assert len(events) == 5
    assert events["source"].tolist() == ["snapshot"] * 5

    daily = pd.read_parquet(summary.daily_path).set_index("evse_id")
    assert set(daily.index) == {EVSE_1, EVSE_2, EVSE_4}
    assert daily.loc[EVSE_1, "available_min"] == 30
    assert daily.loc[EVSE_1, "occupied_min"] == 20
    assert daily.loc[EVSE_1, "occupancy_count"] == 1
    assert daily.loc[EVSE_1, "price_kwh_time_weighted"] == pytest.approx(0.45)

    quality = pd.read_parquet(summary.quality_path)
    assert pq.read_schema(summary.quality_path).equals(QUALITY_SCHEMA)
    qrow = quality.iloc[0]
    assert qrow["offer_id"] == DYN_OFFER
    assert qrow["evse_count"] == 3
    assert qrow["event_count"] == 5
    assert qrow["snapshot_count"] == 2
    assert qrow["delta_count"] == 0
    assert qrow["snapshots_without_container"] == 2

    # Logged once per offer in the run, not once per package, and with no warnings.
    warnings = [rec for rec in caplog.records if rec.levelno >= logging.WARNING]
    assert warnings == []
    notices = [
        rec.getMessage()
        for rec in caplog.records
        if "without messageContainer" in rec.getMessage()
    ]
    assert len(notices) == 1
    assert f"offer_id={DYN_OFFER}" in notices[0]

    # A second build_day run logs the notice once again for the new run.
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="etl.afir.parser.parse_dynamic"):
        build_day(DAY1, tmp_path)
    rerun_notices = [
        rec.getMessage()
        for rec in caplog.records
        if "without messageContainer" in rec.getMessage()
    ]
    assert len(rerun_notices) == 1


def test_build_day_gls_like_untyped_evse_ids_and_carry_forward(tmp_path: Path):
    """GLS-like untyped EVSE-IDs appear in daily rows and report fallback share."""
    stat_sub = _sub("stat-gls", "stat", "200")
    dyn_sub = _sub("dyn-gls", "dyn", "201")

    _write_raw_bytes(
        tmp_path,
        stat_sub,
        (FIXTURES / "stat_gls_like.json").read_bytes(),
        datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc),
    )

    point_ids = [f"d3000000-0000-4000-8000-00000000000{i}" for i in range(1, 6)]
    snapshot = {
        "messageContainer": {
            "exchangeInformation": {
                "exchangeContext": {"codedExchangeProtocol": {"value": "snapshotPull"}}
            },
            "payload": [
                {
                    "modelBaseVersionG": "3",
                    "profileVersionG": "01-00-00",
                    "aegiEnergyInfrastructureStatusPublication": {
                        "publicationTime": "2026-11-30T23:30:00+01:00",
                        "tableReference": [
                            {"idG": "d0000000-0000-4000-8000-000000000001"}
                        ],
                        "energyInfrastructureSiteStatus": [
                            {
                                "reference": {
                                    "idG": "d1000000-0000-4000-8000-000000000001"
                                },
                                "energyInfrastructureStationStatus": [
                                    {
                                        "reference": {
                                            "idG": (
                                                "d2000000-0000-4000-8000-000000000001"
                                            )
                                        },
                                        "refillPointStatus": [
                                            {
                                                "aegiElectricChargingPointStatus": {
                                                    "reference": {
                                                        "idG": pid,
                                                        "versionG": "1",
                                                    },
                                                    "lastUpdated": (
                                                        "2026-11-30T23:30:00+01:00"
                                                    ),
                                                    "status": {"value": "available"},
                                                }
                                            }
                                            for pid in point_ids
                                        ],
                                    }
                                ],
                            }
                        ],
                    },
                }
            ],
        }
    }
    delta = copy.deepcopy(snapshot)
    delta["messageContainer"]["exchangeInformation"]["exchangeContext"][
        "codedExchangeProtocol"
    ]["value"] = "deltaPull"
    delta_pub = delta["messageContainer"]["payload"][0][
        "aegiEnergyInfrastructureStatusPublication"
    ]
    delta_pub["publicationTime"] = "2026-11-30T23:40:00+01:00"
    delta_pub["energyInfrastructureSiteStatus"][0]["energyInfrastructureStationStatus"][
        0
    ]["refillPointStatus"] = [
        {
            "aegiElectricChargingPointStatus": {
                "reference": {"idG": point_ids[0], "versionG": "1"},
                "lastUpdated": "2026-11-30T23:40:00+01:00",
                "status": {"value": "charging"},
            }
        }
    ]

    _write_raw_bytes(
        tmp_path,
        dyn_sub,
        json.dumps(snapshot).encode("utf-8"),
        datetime(2026, 11, 30, 22, 30, 1, tzinfo=timezone.utc),
    )
    _write_raw_bytes(
        tmp_path,
        dyn_sub,
        json.dumps(delta).encode("utf-8"),
        datetime(2026, 11, 30, 22, 40, 1, tzinfo=timezone.utc),
    )
    _write_alive_fetchlog(tmp_path, DAY1, ["dyn-gls"])
    _write_alive_fetchlog(tmp_path, DAY2, ["dyn-gls"])

    s1, s2 = build_range(DAY1, DAY2, tmp_path)

    daily1 = pd.read_parquet(s1.daily_path).set_index("evse_id")
    assert set(daily1.index) == {
        "DE*SYG*E0000001",
        "DE*SYG*E0000002",
        "DE*SYG*E0000003",
    }
    assert daily1.loc["DE*SYG*E0000001", "occupied_min"] == 20
    assert daily1.loc["DE*SYG*E0000001", "occupancy_count"] == 1
    assert daily1.loc["DE*SYG*E0000001", "price_kwh_time_weighted"] == pytest.approx(
        0.49
    )

    sites1 = pd.read_parquet(s1.sites_path)
    assert pq.read_schema(s1.sites_path).equals(SITES_SCHEMA)
    assert set(sites1["ags"].dropna()) == {"08111"}

    q1 = pd.read_parquet(s1.quality_path).iloc[0]
    assert pq.read_schema(s1.quality_path).equals(QUALITY_SCHEMA)
    assert q1["evse_count"] == 3
    assert q1["points_without_evse_id"] == 2
    assert q1["evse_id_fallback_pct"] == pytest.approx(200.0 / 3)

    # Day 2 carries sites forward from day 1 without a new static package.
    q2 = pd.read_parquet(s2.quality_path).iloc[0]
    assert q2["evse_count"] == 3
    assert q2["evse_id_fallback_pct"] == pytest.approx(200.0 / 3)


def test_build_day_handles_legacy_previous_sites_without_evse_id_source(tmp_path: Path):
    """Pre-#133 ``afir_sites`` snapshots without ``evse_id_source`` load cleanly."""
    _seed_two_day_fixtures(tmp_path)
    s1 = build_day(DAY1, tmp_path)

    # Rewrite day 1 sites.parquet without evse_id_source to simulate a pre-#133 file.
    legacy_sites = pd.read_parquet(s1.sites_path).drop(columns=["evse_id_source"])
    legacy_sites.to_parquet(s1.sites_path, index=False)

    s2 = build_day(DAY2, tmp_path)
    sites2 = pd.read_parquet(s2.sites_path)
    assert pq.read_schema(s2.sites_path).equals(SITES_SCHEMA)
    assert sites2["evse_id_source"].isna().all()
    q2 = pd.read_parquet(s2.quality_path).iloc[0]
    assert pd.isna(q2["evse_id_fallback_pct"])


def test_build_day_eclearing_like_assumed_vat_and_skipped_price_types(tmp_path: Path):
    """e-clearing tariffs get gross prices, ``tax_rate_assumed``, and skip counts."""
    stat_sub = _sub("stat-ec", "stat", "300")
    dyn_sub = _sub("dyn-ec", "dyn", "301")

    _write_raw_bytes(
        tmp_path,
        stat_sub,
        (FIXTURES / "stat_eclearing_like.json").read_bytes(),
        datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc),
    )

    p1_id = "e3000000-0000-4000-8000-000000000001"
    p2_id = "e3000000-0000-4000-8000-000000000002"
    snapshot = {
        "messageContainer": {
            "exchangeInformation": {
                "exchangeContext": {"codedExchangeProtocol": {"value": "snapshotPull"}}
            },
            "payload": [
                {
                    "modelBaseVersionG": "3",
                    "profileVersionG": "01-00-00",
                    "aegiEnergyInfrastructureStatusPublication": {
                        "publicationTime": "2026-11-30T23:30:00+01:00",
                        "tableReference": [
                            {"idG": "e0000000-0000-4000-8000-000000000001"}
                        ],
                        "energyInfrastructureSiteStatus": [
                            {
                                "reference": {
                                    "idG": "e1000000-0000-4000-8000-000000000001"
                                },
                                "energyInfrastructureStationStatus": [
                                    {
                                        "reference": {
                                            "idG": (
                                                "e2000000-0000-4000-8000-000000000001"
                                            )
                                        },
                                        "refillPointStatus": [
                                            {
                                                "aegiElectricChargingPointStatus": {
                                                    "reference": {
                                                        "idG": p1_id,
                                                        "versionG": "1",
                                                    },
                                                    "lastUpdated": (
                                                        "2026-11-30T23:30:00+01:00"
                                                    ),
                                                    "status": {"value": "available"},
                                                }
                                            },
                                            {
                                                "aegiElectricChargingPointStatus": {
                                                    "reference": {
                                                        "idG": p2_id,
                                                        "versionG": "1",
                                                    },
                                                    "lastUpdated": (
                                                        "2026-11-30T23:30:00+01:00"
                                                    ),
                                                    "status": {"value": "available"},
                                                }
                                            },
                                        ],
                                    }
                                ],
                            }
                        ],
                    },
                }
            ],
        }
    }
    delta = copy.deepcopy(snapshot)
    delta["messageContainer"]["exchangeInformation"]["exchangeContext"][
        "codedExchangeProtocol"
    ]["value"] = "deltaPull"
    delta_pub = delta["messageContainer"]["payload"][0][
        "aegiEnergyInfrastructureStatusPublication"
    ]
    delta_pub["publicationTime"] = "2026-11-30T23:45:00+01:00"
    delta_pub["energyInfrastructureSiteStatus"][0]["energyInfrastructureStationStatus"][
        0
    ]["refillPointStatus"] = [
        {
            "aegiElectricChargingPointStatus": {
                "reference": {"idG": p2_id, "versionG": "1"},
                "lastUpdated": "2026-11-30T23:30:00+01:00",
                "status": {"value": "available"},
                "energyRateUpdate": [
                    {
                        "energyRateReference": {
                            "idG": "e4000000-0000-4000-8000-000000000002"
                        },
                        "applicableCurrency": ["EUR"],
                        "energyPrice": [
                            {
                                "priceType": {"value": "pricePerKWh"},
                                "value": 0.50,
                                "taxIncluded": False,
                            },
                            {
                                "priceType": {"value": "other"},
                                "value": 0.10,
                            },
                            {
                                "priceType": {"value": "reservationFee"},
                                "value": 1.0,
                            },
                        ],
                    }
                ],
            }
        }
    ]

    _write_raw_bytes(
        tmp_path,
        dyn_sub,
        json.dumps(snapshot).encode("utf-8"),
        datetime(2026, 11, 30, 22, 30, 1, tzinfo=timezone.utc),
    )
    _write_raw_bytes(
        tmp_path,
        dyn_sub,
        json.dumps(delta).encode("utf-8"),
        datetime(2026, 11, 30, 22, 45, 1, tzinfo=timezone.utc),
    )
    _write_alive_fetchlog(tmp_path, DAY1, ["dyn-ec"])

    s1 = build_day(DAY1, tmp_path)

    daily = pd.read_parquet(s1.daily_path).set_index("evse_id")
    assert pq.read_schema(s1.daily_path).equals(DAILY_SCHEMA)
    assert pq.read_schema(s1.events_path).equals(EVENT_SCHEMA)
    assert pq.read_schema(s1.state_path).equals(STATE_SCHEMA)
    assert daily.loc["DE*SYC*E0001*1", "price_kwh_time_weighted"] == pytest.approx(
        0.595
    )
    assert daily.loc["DE*SYC*E0001*1", "price_minute"] == pytest.approx(0.119)
    assert daily.loc["DE*SYC*E0001*1", "price_session"] == pytest.approx(1.19)
    assert bool(daily.loc["DE*SYC*E0001*1", "tax_rate_assumed"]) is True
    # Point 2: 15 min at 0.476, 15 min at 0.595 -> weighted mean 0.5355
    assert daily.loc["DE*SYC*E0001*2", "price_kwh_min"] == pytest.approx(0.476)
    assert daily.loc["DE*SYC*E0001*2", "price_kwh_max"] == pytest.approx(0.595)
    assert daily.loc["DE*SYC*E0001*2", "price_kwh_time_weighted"] == pytest.approx(
        0.5355
    )
    assert bool(daily.loc["DE*SYC*E0001*2", "tax_rate_assumed"]) is True

    quality = pd.read_parquet(s1.quality_path)
    assert pq.read_schema(s1.quality_path).equals(QUALITY_SCHEMA)
    qrow = quality.iloc[0]
    assert qrow["offer_id"] == "dyn-ec"
    assert qrow["points_without_price"] == 0
    # Static (other=2, parkingFee=1) + dynamic (other=1, reservationFee=1) = 5
    assert qrow["skipped_price_count"] == 5
    assert json.loads(qrow["skipped_price_types"]) == {
        "other": 3,
        "parkingFee": 1,
        "reservationFee": 1,
    }


def test_build_day_handles_legacy_state_without_tax_rate_assumed(tmp_path: Path):
    """Pre-#134 ``afir_state`` carry-in without ``tax_rate_assumed`` loads cleanly."""
    _seed_two_day_fixtures(tmp_path)
    s1 = build_day(DAY1, tmp_path)

    legacy_state = pd.read_parquet(s1.state_path).drop(columns=["tax_rate_assumed"])
    legacy_state.to_parquet(s1.state_path, index=False)

    s2 = build_day(DAY2, tmp_path)
    daily2 = pd.read_parquet(s2.daily_path)
    state2 = pd.read_parquet(s2.state_path)
    assert pq.read_schema(s2.daily_path).equals(DAILY_SCHEMA)
    assert pq.read_schema(s2.state_path).equals(STATE_SCHEMA)
    assert not daily2["tax_rate_assumed"].any()
    assert not state2["tax_rate_assumed"].any()
