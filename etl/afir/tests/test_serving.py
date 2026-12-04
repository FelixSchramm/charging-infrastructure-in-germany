"""Unit and integration tests for AFIR serving aggregates (etl/afir/serving.py)."""

from __future__ import annotations

import logging
import shutil
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from etl.afir import build_day as build_day_mod
from etl.afir import serving as serving_mod
from etl.afir.build_day import build_day, build_range
from etl.afir.collector.client import FetchResult
from etl.afir.collector.config import Subscription
from etl.afir.collector.fetchlog import FetchLogResult, append_fetchlog
from etl.afir.collector.raw import append_raw
from etl.afir.coverage import day_bounds_utc
from etl.afir.output import DAILY_SCHEMA, SITES_SCHEMA, write_daily, write_sites
from etl.afir.parser.parse_static import POINT_COLUMNS
from etl.afir.serving import (
    KREIS_DAY_FILENAME,
    KREIS_DAY_SCHEMA,
    MIN_COVERAGE_PCT,
    OPERATOR_DAY_FILENAME,
    OPERATOR_DAY_SCHEMA,
    POWER_CLASSES,
    SERVING_DIR,
    build_serving,
)

FIXTURES = Path(__file__).parent / "fixtures"

DAY1 = date(2026, 11, 30)
DAY2 = date(2026, 12, 1)
DAY3 = date(2026, 12, 2)


def _daily_row(
    day: date,
    evse_id: str,
    *,
    offer_id: str = "dyn-a",
    occupied_min: int = 0,
    available_min: int = 1440,
    out_of_order_min: int = 0,
    unknown_min: int = 0,
    coverage_pct: float | None = 100.0,
    utilization_pct: float | None = 0.0,
    utilization_0622_pct: float | None = 0.0,
    occupancy_count: int = 0,
    price_kwh_time_weighted: float | None = 0.50,
) -> dict[str, object]:
    """Build one ``afir_daily`` row dict matching :data:`DAILY_SCHEMA`.

    :param day: Berlin calendar date
    :param evse_id: EVSE identifier
    :param offer_id: dynamic offer identifier
    :param occupied_min: occupied minutes
    :param available_min: available minutes
    :param out_of_order_min: out-of-order minutes
    :param unknown_min: unknown minutes
    :param coverage_pct: daily coverage percentage
    :param utilization_pct: daily utilization percentage
    :param utilization_0622_pct: 06-22 local time utilization percentage
    :param occupancy_count: charging session count
    :param price_kwh_time_weighted: time-weighted kWh price
    :return: row mapping covering all columns of :data:`DAILY_SCHEMA`
    """
    return {
        "date": day,
        "evse_id": evse_id,
        "offer_id": offer_id,
        "occupied_min": occupied_min,
        "available_min": available_min,
        "out_of_order_min": out_of_order_min,
        "unknown_min": unknown_min,
        "coverage_pct": coverage_pct,
        "utilization_pct": utilization_pct,
        "utilization_0622_pct": utilization_0622_pct,
        "occupancy_count": occupancy_count,
        "price_kwh_min": price_kwh_time_weighted,
        "price_kwh_max": price_kwh_time_weighted,
        "price_kwh_time_weighted": price_kwh_time_weighted,
        "price_minute": None,
        "price_session": None,
        "currency": "EUR" if price_kwh_time_weighted is not None else None,
        "price_change_count": 0,
        "tax_rate_assumed": False,
    }


def _site_row(
    evse_id: str | None,
    *,
    offer_id: str = "stat-a",
    refill_point_idg: str | None = None,
    operator_id: str | None = "DE*OPA",
    max_power_kw: float | None = 150.0,
    ags: str | None = "11000",
) -> dict[str, object]:
    """Build one ``afir_sites`` row dict matching :data:`SITES_SCHEMA`.

    :param evse_id: EVSE identifier (or ``None``)
    :param offer_id: static offer identifier
    :param refill_point_idg: static point UUID (defaults to ``evse_id``)
    :param operator_id: CPO operator identifier
    :param max_power_kw: maximum charging power in kW
    :param ags: 5-digit district AGS code
    :return: row mapping covering all columns of :data:`SITES_SCHEMA`
    """
    return {
        "offer_id": offer_id,
        "table_idg": "table-1",
        "site_idg": "site-1",
        "station_idg": "station-1",
        "refill_point_idg": refill_point_idg or evse_id or "anon-point",
        "refill_point_version": "1",
        "evse_id": evse_id,
        "evse_id_source": None,
        "station_id_bnetza": None,
        "operator_id": operator_id,
        "latitude": 52.52,
        "longitude": 13.40,
        "postcode": "10115",
        "max_power_kw": max_power_kw,
        "connector_types": "iec62196T2COMBO",
        "last_updated": pd.Timestamp("2026-12-01T00:00:00Z"),
        "ags": ags,
        "kreis": "Berlin" if ags == "11000" else None,
        "bundesland": "Berlin" if ags == "11000" else None,
        "bnetza_ladestation_id": None,
        "bnetza_ladepunkt_id": None,
        "match_method": None,
        "match_distance_m": None,
    }


def _write_curated_day(
    data_dir: Path,
    day: date,
    daily_rows: list[dict[str, object]],
    site_rows: list[dict[str, object]] | None = None,
) -> None:
    """Write ``afir_daily`` and optionally ``afir_sites`` for ``day``.

    :param data_dir: test AFIR data directory
    :param day: Berlin calendar date
    :param daily_rows: daily charging-point rows
    :param site_rows: optional static master-data rows; ``None`` skips writing
        ``afir_sites`` for ``day``
    """
    daily_df = (
        pd.DataFrame(daily_rows)
        if daily_rows
        else DAILY_SCHEMA.empty_table().to_pandas()
    )
    write_daily(daily_df, data_dir, day)
    if site_rows is not None:
        sites_df = (
            pd.DataFrame(site_rows)
            if site_rows
            else SITES_SCHEMA.empty_table().to_pandas()
        )
        write_sites(sites_df, data_dir, day)


def test_kreis_and_operator_hand_calculated_weighting_and_threshold(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    """Verify valid-minute weighting, 80% threshold, median price, and OOO share."""
    assert MIN_COVERAGE_PCT == 80.0
    assert POWER_CLASSES == ("AC", "DC", "HPC")

    sites = [
        _site_row("DE*OPA*E1", max_power_kw=300.0, ags="11000", operator_id="DE*OPA"),
        _site_row("DE*OPA*E2", max_power_kw=150.0, ags="11000", operator_id="DE*OPA"),
        _site_row("DE*OPA*E3", max_power_kw=250.0, ags="11000", operator_id="DE*OPA"),
        _site_row("DE*OPA*E4", max_power_kw=200.0, ags="11000", operator_id="DE*OPA"),
    ]
    daily = [
        # Weight = 600 + 600 = 1200; meets coverage (83.3333 >= 80)
        _daily_row(
            DAY2,
            "DE*OPA*E1",
            occupied_min=600,
            available_min=600,
            out_of_order_min=0,
            unknown_min=240,
            coverage_pct=83.3333,
            utilization_pct=50.0,
            utilization_0622_pct=60.0,
            occupancy_count=4,
            price_kwh_time_weighted=0.50,
        ),
        # Weight = 300 + 100 = 400 (out_of_order=1040 must NOT inflate util weight);
        # meets coverage (100 >= 80)
        _daily_row(
            DAY2,
            "DE*OPA*E2",
            occupied_min=300,
            available_min=100,
            out_of_order_min=1040,
            unknown_min=0,
            coverage_pct=100.0,
            utilization_pct=75.0,
            utilization_0622_pct=80.0,
            occupancy_count=2,
            price_kwh_time_weighted=0.70,
        ),
        # Weight = 100 + 100 = 200; exact 80.0% boundary -> included;
        # utilization_0622_pct=None -> excluded from 06-22 denominator;
        # free price 0.0 -> included in median
        _daily_row(
            DAY2,
            "DE*OPA*E3",
            occupied_min=100,
            available_min=100,
            out_of_order_min=952,
            unknown_min=288,
            coverage_pct=80.0,
            utilization_pct=50.0,
            utilization_0622_pct=None,
            occupancy_count=1,
            price_kwh_time_weighted=0.0,
        ),
        # Coverage 79.99% (< 80%) -> excluded from utilization and median price,
        # still counted in evse_count, occupancy_count, mean_coverage_pct, OOO share
        _daily_row(
            DAY2,
            "DE*OPA*E4",
            occupied_min=1150,
            available_min=0,
            out_of_order_min=0,
            unknown_min=290,
            coverage_pct=79.99,
            utilization_pct=100.0,
            utilization_0622_pct=100.0,
            occupancy_count=5,
            price_kwh_time_weighted=9.99,
        ),
    ]
    _write_curated_day(tmp_path, DAY2, daily, sites)

    with caplog.at_level(logging.INFO, logger="etl.afir.serving"):
        result = build_serving(tmp_path)

    assert result.kreis_path == tmp_path / SERVING_DIR / KREIS_DAY_FILENAME
    assert result.operator_path == tmp_path / SERVING_DIR / OPERATOR_DAY_FILENAME
    assert result.kreis_rows == 1
    assert result.operator_rows == 1

    # Verify exact Arrow schemas and ZSTD compression.
    assert pq.read_schema(result.kreis_path).equals(KREIS_DAY_SCHEMA)
    assert pq.read_schema(result.operator_path).equals(OPERATOR_DAY_SCHEMA)
    assert (
        pq.ParquetFile(result.kreis_path).metadata.row_group(0).column(0).compression
        == "ZSTD"
    )
    assert (
        pq.ParquetFile(result.operator_path).metadata.row_group(0).column(0).compression
        == "ZSTD"
    )

    kreis_df = pd.read_parquet(result.kreis_path)
    op_df = pd.read_parquet(result.operator_path)

    # Hand-calculated expectations:
    # util = (50*1200 + 75*400 + 50*200) / (1200 + 400 + 200) = 100000 / 1800
    expected_util = 100_000.0 / 1_800.0
    # util_0622 = (60*1200 + 80*400) / (1200 + 400) = 104000 / 1600 = 65.0
    expected_util_0622 = 65.0
    # median([0.0, 0.50, 0.70]) = 0.50 (79.99% point's 9.99 excluded)
    expected_median_price = 0.50
    expected_mean_cov = (83.3333 + 100.0 + 80.0 + 79.99) / 4.0
    # out_of_order_pct = (0 + 1040 + 952 + 0) * 100 / (1200 + 1440 + 1152 + 1150)
    expected_ooo_pct = (1992.0 * 100.0) / 4942.0

    k_row = kreis_df.iloc[0]
    assert k_row["date"] == DAY2
    assert k_row["ags"] == "11000"
    assert k_row["max_power_class"] == "HPC"
    assert k_row["evse_count"] == 4
    assert k_row["utilization_pct"] == pytest.approx(expected_util)
    assert k_row["utilization_0622_pct"] == pytest.approx(expected_util_0622)
    assert k_row["occupancy_count"] == 12
    assert k_row["median_price_kwh"] == pytest.approx(expected_median_price)
    assert k_row["mean_coverage_pct"] == pytest.approx(expected_mean_cov)

    o_row = op_df.iloc[0]
    assert o_row["date"] == DAY2
    assert o_row["operator_id"] == "DE*OPA"
    assert o_row["evse_count"] == 4
    assert o_row["utilization_pct"] == pytest.approx(expected_util)
    assert o_row["out_of_order_pct"] == pytest.approx(expected_ooo_pct)
    assert o_row["median_price_kwh"] == pytest.approx(expected_median_price)
    assert o_row["mean_coverage_pct"] == pytest.approx(expected_mean_cov)

    assert any("Built AFIR serving tables" in r.getMessage() for r in caplog.records)


def test_median_even_count_and_all_below_threshold_yields_nulls(tmp_path: Path):
    """Even-count median averages middle pair; low-coverage groups keep NULL metrics."""
    sites = [
        _site_row("DE*OPA*E1", max_power_kw=22.0, ags="11000", operator_id="DE*OPA"),
        _site_row("DE*OPA*E2", max_power_kw=11.0, ags="11000", operator_id="DE*OPA"),
        _site_row("DE*OPB*E1", max_power_kw=50.0, ags="09162", operator_id="DE*OPB"),
        _site_row("DE*OPC*E1", max_power_kw=50.0, ags="02000", operator_id="DE*OPC"),
    ]
    daily = [
        _daily_row(
            DAY2,
            "DE*OPA*E1",
            occupied_min=720,
            available_min=720,
            coverage_pct=100.0,
            utilization_pct=50.0,
            utilization_0622_pct=50.0,
            occupancy_count=3,
            price_kwh_time_weighted=0.40,
        ),
        _daily_row(
            DAY2,
            "DE*OPA*E2",
            occupied_min=720,
            available_min=720,
            coverage_pct=100.0,
            utilization_pct=50.0,
            utilization_0622_pct=50.0,
            occupancy_count=1,
            price_kwh_time_weighted=0.60,
        ),
        # Below 80% coverage: row still emitted, utilization and price stay NULL
        _daily_row(
            DAY2,
            "DE*OPB*E1",
            occupied_min=300,
            available_min=300,
            out_of_order_min=120,
            unknown_min=720,
            coverage_pct=50.0,
            utilization_pct=50.0,
            utilization_0622_pct=50.0,
            occupancy_count=2,
            price_kwh_time_weighted=0.55,
        ),
        # 100% unknown (known_min == 0): out_of_order_pct must be NULL, not ZeroDivision
        _daily_row(
            DAY2,
            "DE*OPC*E1",
            occupied_min=0,
            available_min=0,
            out_of_order_min=0,
            unknown_min=1440,
            coverage_pct=0.0,
            utilization_pct=None,
            utilization_0622_pct=None,
            occupancy_count=0,
            price_kwh_time_weighted=None,
        ),
    ]
    _write_curated_day(tmp_path, DAY2, daily, sites)

    result = build_serving(tmp_path)
    kreis_df = pd.read_parquet(result.kreis_path).set_index(["ags", "max_power_class"])
    op_df = pd.read_parquet(result.operator_path).set_index("operator_id")

    assert kreis_df.loc[("11000", "AC"), "median_price_kwh"] == pytest.approx(0.50)
    assert op_df.loc["DE*OPA", "median_price_kwh"] == pytest.approx(0.50)

    opb_k = kreis_df.loc[("09162", "DC")]
    assert opb_k["evse_count"] == 1
    assert opb_k["occupancy_count"] == 2
    assert opb_k["mean_coverage_pct"] == pytest.approx(50.0)
    assert pd.isna(opb_k["utilization_pct"])
    assert pd.isna(opb_k["utilization_0622_pct"])
    assert pd.isna(opb_k["median_price_kwh"])

    assert op_df.loc["DE*OPB", "out_of_order_pct"] == pytest.approx(
        120.0 * 100.0 / 720.0
    )
    assert pd.isna(op_df.loc["DE*OPC", "out_of_order_pct"])
    assert op_df.loc["DE*OPC", "evse_count"] == 1
    assert op_df.loc["DE*OPC", "mean_coverage_pct"] == pytest.approx(0.0)


def test_power_classes_and_null_key_filtering(tmp_path: Path):
    """Test AC/DC/HPC boundaries and exclusion of missing/invalid keys per table."""
    sites = [
        _site_row("DE*P*AC1", max_power_kw=11.0, ags="11000", operator_id="DE*OP"),
        _site_row("DE*P*AC2", max_power_kw=22.0, ags="11000", operator_id="DE*OP"),
        _site_row("DE*P*DC1", max_power_kw=22.1, ags="11000", operator_id="DE*OP"),
        _site_row("DE*P*DC2", max_power_kw=149.9, ags="11000", operator_id="DE*OP"),
        _site_row("DE*P*HPC1", max_power_kw=150.0, ags="11000", operator_id="DE*OP"),
        # Invalid powers -> omitted from kreis, kept in operator
        _site_row("DE*P*ZERO", max_power_kw=0.0, ags="11000", operator_id="DE*OP"),
        _site_row("DE*P*NEG", max_power_kw=-5.0, ags="11000", operator_id="DE*OP"),
        _site_row("DE*P*NONE", max_power_kw=None, ags="11000", operator_id="DE*OP"),
        _site_row(
            "DE*P*INF", max_power_kw=float("inf"), ags="11000", operator_id="DE*OP"
        ),
        # Blank/NULL ags -> omitted from kreis, kept in operator
        _site_row("DE*P*NOAGS", max_power_kw=50.0, ags="   ", operator_id="DE*OP"),
        # Blank/NULL operator_id -> kept in kreis, omitted from operator
        _site_row("DE*P*NOOP", max_power_kw=150.0, ags="11000", operator_id="  "),
    ]
    daily = [_daily_row(DAY2, str(s["evse_id"])) for s in sites]
    _write_curated_day(tmp_path, DAY2, daily, sites)

    result = build_serving(tmp_path)
    kreis_df = pd.read_parquet(result.kreis_path).set_index("max_power_class")
    op_df = pd.read_parquet(result.operator_path)

    assert set(kreis_df.index) == {"AC", "DC", "HPC"}
    assert kreis_df.loc["AC", "evse_count"] == 2
    assert kreis_df.loc["DC", "evse_count"] == 2
    assert kreis_df.loc["HPC", "evse_count"] == 2  # HPC1 + NOOP
    assert list(op_df["operator_id"]) == ["DE*OP"]
    assert op_df.loc[0, "evse_count"] == 10  # all except NOOP


def test_join_bridges_offer_ids_and_prevents_duplicate_fanout(tmp_path: Path):
    """Join works across distinct stat/dyn offers and deduplicates repeated EVSEs."""
    sites = [
        # Exact offer_id match must win over another static offer for the same EVSE
        _site_row(
            "DE*DUP*1",
            offer_id="offer-other",
            refill_point_idg="uuid-other",
            ags="09162",
            max_power_kw=11.0,
            operator_id="DE*WRONG",
        ),
        _site_row(
            "DE*DUP*1",
            offer_id="offer-same",
            refill_point_idg="uuid-same",
            ags="11000",
            max_power_kw=300.0,
            operator_id="DE*RIGHT",
        ),
        # Normal cross-offer match (stat-enbw <-> dyn-enbw) with duplicate refill point
        _site_row(
            "DE*ENB*1",
            offer_id="stat-enbw",
            refill_point_idg="uuid-a",
            ags="08111",
            max_power_kw=150.0,
            operator_id="DE*ENB",
        ),
        _site_row(
            "DE*ENB*1",
            offer_id="stat-enbw",
            refill_point_idg="uuid-b",
            ags="08111",
            max_power_kw=150.0,
            operator_id="DE*ENB",
        ),
    ]
    daily = [
        _daily_row(DAY2, "DE*DUP*1", offer_id="offer-same", occupancy_count=7),
        _daily_row(DAY2, "DE*ENB*1", offer_id="dyn-enbw", occupancy_count=3),
    ]
    _write_curated_day(tmp_path, DAY2, daily, sites)

    result = build_serving(tmp_path)
    kreis_df = pd.read_parquet(result.kreis_path).set_index("ags")
    op_df = pd.read_parquet(result.operator_path).set_index("operator_id")

    assert list(kreis_df.index) == ["08111", "11000"]
    assert kreis_df.loc["11000", "max_power_class"] == "HPC"
    assert kreis_df.loc["11000", "evse_count"] == 1
    assert kreis_df.loc["11000", "occupancy_count"] == 7
    assert kreis_df.loc["08111", "evse_count"] == 1
    assert kreis_df.loc["08111", "occupancy_count"] == 3
    assert set(op_df.index) == {"DE*ENB", "DE*RIGHT"}


def test_full_history_temporal_snapshots_and_full_replace(tmp_path: Path):
    """Each day joins latest snapshot_date <= date and recompute replaces history."""
    # Day 1: EVSE is 22 kW (AC) in snapshot_date=DAY1
    _write_curated_day(
        tmp_path,
        DAY1,
        [_daily_row(DAY1, "DE*T*1", occupancy_count=1)],
        [_site_row("DE*T*1", max_power_kw=22.0, ags="11000", operator_id="DE*T")],
    )
    # Day 2: no snapshot on DAY2 -> falls back to snapshot_date=DAY1 (AC)
    _write_curated_day(
        tmp_path,
        DAY2,
        [_daily_row(DAY2, "DE*T*1", occupancy_count=2)],
        site_rows=None,
    )
    # Day 3: upgraded to 150 kW (HPC) in snapshot_date=DAY3
    _write_curated_day(
        tmp_path,
        DAY3,
        [_daily_row(DAY3, "DE*T*1", occupancy_count=3)],
        [_site_row("DE*T*1", max_power_kw=150.0, ags="11000", operator_id="DE*T")],
    )

    res1 = build_serving(tmp_path)
    k1 = pd.read_parquet(res1.kreis_path)
    assert list(k1["date"]) == [DAY1, DAY2, DAY3]
    assert list(k1["max_power_class"]) == ["AC", "AC", "HPC"]
    assert list(k1["occupancy_count"]) == [1, 2, 3]

    # Removing Day 1 daily partition and recomputing replaces serving files cleanly.
    shutil.rmtree(tmp_path / "curated" / "afir_daily" / f"date={DAY1.isoformat()}")
    res2 = build_serving(tmp_path)
    k2 = pd.read_parquet(res2.kreis_path)
    o2 = pd.read_parquet(res2.operator_path)
    assert list(k2["date"]) == [DAY2, DAY3]
    assert list(o2["date"]) == [DAY2, DAY3]
    assert res2.kreis_rows == 2
    assert res2.operator_rows == 2


def test_empty_missing_dirs_junk_partitions_and_validation(tmp_path: Path):
    """Missing/empty curated dirs, junk folders, special paths, and threshold checks."""
    # Missing curated directory -> valid empty ZSTD Parquet files with exact schemas
    empty_dir = tmp_path / "data[0] special"
    res_empty = build_serving(empty_dir)
    assert res_empty.kreis_rows == 0
    assert res_empty.operator_rows == 0
    assert pq.read_schema(res_empty.kreis_path).equals(KREIS_DAY_SCHEMA)
    assert pq.read_schema(res_empty.operator_path).equals(OPERATOR_DAY_SCHEMA)

    # Empty partitions plus junk dirs and symlinks do not crash DuckDB scans
    _write_curated_day(empty_dir, DAY1, [], [])
    (empty_dir / "curated" / "afir_daily" / "not-a-date").mkdir()
    (empty_dir / "curated" / "afir_daily" / "date=2026-02-30").mkdir()
    (empty_dir / "curated" / "afir_sites" / "snapshot_date=2026-02-30").mkdir()
    res_zero = build_serving(empty_dir)
    assert res_zero.kreis_rows == 0
    assert res_zero.operator_rows == 0

    # Custom min_coverage_pct works and invalid thresholds raise ValueError
    _write_curated_day(
        empty_dir,
        DAY2,
        [
            _daily_row(
                DAY2,
                "DE*C*1",
                occupied_min=500,
                available_min=500,
                unknown_min=440,
                coverage_pct=69.44,
                utilization_pct=50.0,
                utilization_0622_pct=50.0,
                price_kwh_time_weighted=0.45,
            )
        ],
        [_site_row("DE*C*1", max_power_kw=150.0, ags="11000", operator_id="DE*C")],
    )
    res_custom = build_serving(empty_dir, min_coverage_pct=60.0)
    k_custom = pd.read_parquet(res_custom.kreis_path)
    assert k_custom.loc[0, "utilization_pct"] == pytest.approx(50.0)
    assert k_custom.loc[0, "median_price_kwh"] == pytest.approx(0.45)

    for bad_threshold in (-0.1, 100.1, float("nan"), float("inf"), True):
        with pytest.raises(ValueError, match="min_coverage_pct"):
            build_serving(empty_dir, min_coverage_pct=bad_threshold)


def test_end_to_end_mini_data_dir_serving_via_build_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Run ``build_range`` on synthetic raw fixtures and verify serving aggregates."""
    monkeypatch.setattr(build_day_mod, "load_bnetza_register", lambda: None)

    stat_sub = Subscription(
        offer_id="stat-fiktiv", subscription_id="100", kind="stat", operator="Fiktiv"
    )
    dyn_sub = Subscription(
        offer_id="dyn-fiktiv", subscription_id="101", kind="dyn", operator="Fiktiv"
    )
    append_raw(
        tmp_path,
        stat_sub,
        FetchResult(
            outcome="data",
            body=(FIXTURES / "stat_small.json").read_bytes(),
            http_status=200,
            content_type="application/json",
        ),
        datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc),
    )

    # Seed Day 1 snapshot at 00:05 CET (2026-11-29 23:05 UTC) so Day 1 & Day 2 both
    # reach >= 80% coverage, enabling utilization & price verification end to end.
    snap_text = (FIXTURES / "dyn_snapshot.json").read_text(encoding="utf-8")
    snap_bytes = (
        snap_text.replace("2026-11-30T22:30:00+00:00", "2026-11-29T23:05:00+00:00")
        .replace("2026-11-30T22:10:00+00:00", "2026-11-29T23:00:00+00:00")
        .replace("2026-11-30T22:20:00+00:00", "2026-11-29T23:00:00+00:00")
        .replace("2026-11-30T22:25:00+00:00", "2026-11-29T23:00:00+00:00")
        .encode("utf-8")
    )
    append_raw(
        tmp_path,
        dyn_sub,
        FetchResult(
            outcome="data",
            body=snap_bytes,
            http_status=200,
            content_type="application/json",
        ),
        datetime(2026, 11, 29, 23, 5, 1, tzinfo=timezone.utc),
    )

    for day in (DAY1, DAY2):
        start_utc, end_utc = day_bounds_utc(day)
        n_minutes = int((end_utc - start_utc).total_seconds()) // 60
        for idx in range(n_minutes):
            append_fetchlog(
                tmp_path,
                start_utc + pd.Timedelta(minutes=idx, seconds=10),
                [
                    FetchLogResult(
                        offer_id="dyn-fiktiv",
                        subscription_id="101",
                        kind="dyn",
                        final_outcome="not_modified",
                        http_status=304,
                    )
                ],
            )

    summaries = build_range(DAY1, DAY2, tmp_path)
    assert len(summaries) == 2

    kreis_df = pd.read_parquet(summaries[-1].kreis_serving_path)
    op_df = pd.read_parquet(summaries[-1].operator_serving_path)

    # stat_small.json + dyn_snapshot.json has 3 points with evse_id:
    # - DE*SYA*E1001*1: Berlin (11000), 22 kW -> AC, available (0% util, 0.45 EUR)
    # - DE*SYA*E1001*2: Berlin (11000), 150 kW -> HPC, charging (100% util, 0.57 EUR)
    # - DE*SYB*E2001*1: Munich (09162), 11 kW -> AC, unknown (0% coverage -> NaN util)
    assert set(kreis_df["date"]) == {DAY1, DAY2}
    assert set(op_df["date"]) == {DAY1, DAY2}

    k_day2 = kreis_df[kreis_df["date"] == DAY2].set_index(["ags", "max_power_class"])
    assert k_day2.loc[("11000", "AC"), "evse_count"] == 1
    assert k_day2.loc[("11000", "AC"), "utilization_pct"] == pytest.approx(0.0)
    assert k_day2.loc[("11000", "AC"), "median_price_kwh"] == pytest.approx(0.45)
    assert k_day2.loc[("11000", "HPC"), "evse_count"] == 1
    assert k_day2.loc[("11000", "HPC"), "utilization_pct"] == pytest.approx(100.0)
    assert k_day2.loc[("11000", "HPC"), "median_price_kwh"] == pytest.approx(0.57)
    assert k_day2.loc[("09162", "AC"), "evse_count"] == 1
    assert k_day2.loc[("09162", "AC"), "mean_coverage_pct"] == pytest.approx(0.0)
    assert pd.isna(k_day2.loc[("09162", "AC"), "utilization_pct"])
    assert pd.isna(k_day2.loc[("09162", "AC"), "median_price_kwh"])

    o_day2 = op_df[op_df["date"] == DAY2].set_index("operator_id")
    # DE*SYA has 1 available (1440 min, 0.45 EUR) and 1 charging (1440 min, 0.57 EUR)
    assert o_day2.loc["DE*SYA", "evse_count"] == 2
    assert o_day2.loc["DE*SYA", "utilization_pct"] == pytest.approx(50.0)
    assert o_day2.loc["DE*SYA", "out_of_order_pct"] == pytest.approx(0.0)
    assert o_day2.loc["DE*SYA", "median_price_kwh"] == pytest.approx(0.51)
    assert o_day2.loc["DE*SYA", "mean_coverage_pct"] == pytest.approx(100.0)
    assert o_day2.loc["DE*SYB", "evse_count"] == 1
    assert o_day2.loc["DE*SYB", "mean_coverage_pct"] == pytest.approx(0.0)
    assert pd.isna(o_day2.loc["DE*SYB", "utilization_pct"])
    assert pd.isna(o_day2.loc["DE*SYB", "out_of_order_pct"])

    # Re-running build_day on DAY2 is idempotent and keeps both days in serving/.
    summary_rerun = build_day(DAY2, tmp_path)
    pd.testing.assert_frame_equal(
        pd.read_parquet(summary_rerun.kreis_serving_path), kreis_df
    )
    pd.testing.assert_frame_equal(
        pd.read_parquet(summary_rerun.operator_serving_path), op_df
    )


def test_serving_handles_ieee_nan_values_in_parquet(tmp_path: Path):
    """IEEE NaN floats written directly into Parquet must not corrupt aggregates."""
    sites_base = pa.Table.from_pandas(
        pd.DataFrame(
            [
                _site_row("DE*N*1", max_power_kw=1.0, ags="11000", operator_id="DE*N"),
                _site_row(
                    "DE*N*2", max_power_kw=150.0, ags="11000", operator_id="DE*N"
                ),
            ]
        )[SITES_SCHEMA.names],
        schema=SITES_SCHEMA,
        preserve_index=False,
    )
    # Use from_pandas=False so Parquet actually stores an IEEE NaN (not SQL NULL).
    sites_table = sites_base.set_column(
        SITES_SCHEMA.get_field_index("max_power_kw"),
        "max_power_kw",
        pa.array([float("nan"), 150.0], type=pa.float64(), from_pandas=False),
    )
    sites_dir = (
        tmp_path / "curated" / "afir_sites" / f"snapshot_date={DAY2.isoformat()}"
    )
    sites_dir.mkdir(parents=True)
    pq.write_table(sites_table, sites_dir / "sites.parquet")

    daily_base = pa.Table.from_pandas(
        pd.DataFrame(
            [
                _daily_row(
                    DAY2,
                    "DE*N*1",
                    occupied_min=720,
                    available_min=720,
                    coverage_pct=100.0,
                    utilization_pct=50.0,
                    utilization_0622_pct=50.0,
                    price_kwh_time_weighted=0.55,
                ),
                _daily_row(
                    DAY2,
                    "DE*N*2",
                    occupied_min=720,
                    available_min=720,
                    coverage_pct=100.0,
                    utilization_pct=50.0,
                    utilization_0622_pct=50.0,
                    price_kwh_time_weighted=0.55,
                ),
            ]
        )[DAILY_SCHEMA.names],
        schema=DAILY_SCHEMA,
        preserve_index=False,
    )
    daily_table = daily_base
    for col, good_val in (
        ("coverage_pct", 100.0),
        ("utilization_pct", 50.0),
        ("utilization_0622_pct", 50.0),
        ("price_kwh_time_weighted", 0.55),
    ):
        daily_table = daily_table.set_column(
            DAILY_SCHEMA.get_field_index(col),
            col,
            pa.array([float("nan"), good_val], type=pa.float64(), from_pandas=False),
        )
    daily_dir = tmp_path / "curated" / "afir_daily" / f"date={DAY2.isoformat()}"
    daily_dir.mkdir(parents=True)
    pq.write_table(daily_table, daily_dir / "daily.parquet")

    result = build_serving(tmp_path)
    kreis_df = pd.read_parquet(result.kreis_path)
    op_df = pd.read_parquet(result.operator_path)

    # DE*N*1 has NaN max_power_kw -> excluded from kreis (must NOT become HPC!)
    assert len(kreis_df) == 1
    assert kreis_df.loc[0, "max_power_class"] == "HPC"
    assert kreis_df.loc[0, "evse_count"] == 1
    assert kreis_df.loc[0, "utilization_pct"] == pytest.approx(50.0)
    # Both points appear under DE*N; NaN coverage/util/price ignored cleanly
    assert op_df.loc[0, "evse_count"] == 2
    assert op_df.loc[0, "utilization_pct"] == pytest.approx(50.0)
    assert op_df.loc[0, "median_price_kwh"] == pytest.approx(0.55)
    assert op_df.loc[0, "mean_coverage_pct"] == pytest.approx(100.0)


def test_serving_reads_partitions_written_with_an_older_schema(tmp_path: Path):
    """Partitions written before a schema extension must not break the scan.

    ``afir_sites`` gained the district/register columns in #86. Without
    ``union_by_name`` DuckDB binds the first file's columns and fails on the
    other files, which would abort ``build_day`` before ``last_built_day``.
    """
    old_sites = pa.Table.from_pandas(
        pd.DataFrame([_site_row("DE*OLD*1", operator_id="DE*OLD")])[POINT_COLUMNS],
        schema=pa.schema([SITES_SCHEMA.field(name) for name in POINT_COLUMNS]),
        preserve_index=False,
    )
    old_dir = tmp_path / "curated" / "afir_sites" / f"snapshot_date={DAY1.isoformat()}"
    old_dir.mkdir(parents=True)
    pq.write_table(old_sites, old_dir / "sites.parquet")
    write_daily(pd.DataFrame([_daily_row(DAY1, "DE*OLD*1")]), tmp_path, DAY1)
    _write_curated_day(
        tmp_path,
        DAY2,
        [_daily_row(DAY2, "DE*OLD*1")],
        [_site_row("DE*OLD*1", operator_id="DE*OLD")],
    )

    result = build_serving(tmp_path)
    kreis_df = pd.read_parquet(result.kreis_path)
    op_df = pd.read_parquet(result.operator_path)

    # The old snapshot has no ``ags``: DAY1 is missing from the district table
    # but still counted per operator.
    assert list(kreis_df["date"]) == [DAY2]
    assert list(op_df["date"]) == [DAY1, DAY2]


def test_duckdb_spills_inside_the_data_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """DuckDB must spill below ``<data_dir>/.staging``, not into the CWD.

    The container runs as ``afir`` in the root-owned ``/app``; DuckDB's default
    spill directory ``./.tmp`` would fail there once its memory limit is hit.
    """
    _write_curated_day(
        tmp_path, DAY2, [_daily_row(DAY2, "DE*S*1")], [_site_row("DE*S*1")]
    )
    real_connect = serving_mod.duckdb.connect
    temp_dirs: list[Path] = []

    def recording_connect(*args, **kwargs):
        """Record the spill directory DuckDB actually uses."""
        con = real_connect(*args, **kwargs)
        setting = con.execute("SELECT current_setting('temp_directory')").fetchone()
        temp_dirs.append(Path(setting[0]))
        return con

    monkeypatch.setattr(serving_mod.duckdb, "connect", recording_connect)
    build_serving(tmp_path)

    assert len(temp_dirs) == 1
    assert temp_dirs[0].is_relative_to(tmp_path / ".staging")
    assert not temp_dirs[0].exists()
