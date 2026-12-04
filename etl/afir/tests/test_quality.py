"""Tests for the AFIR quality report per offer and day (etl/afir/quality.py)."""

from __future__ import annotations

import json
import logging
from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd
import pyarrow.parquet as pq
import pytest

from etl.afir.parser.parse_static import (
    EVSE_ID_SOURCE_EXPLICIT,
    EVSE_ID_SOURCE_FALLBACK,
    EVSE_ID_SOURCE_IDG,
)
from etl.afir.quality import (
    QUALITY_SCHEMA,
    WORST_OFFER_COUNT,
    build_quality,
    log_worst_offers,
    stream_facts,
    write_quality,
)

DAY = date(2026, 12, 1)
# Berlin day 2026-12-01 is 2026-11-30T23:00Z up to 2026-12-01T23:00Z.
DAY_END = "2026-12-01T23:00:00+00:00"


def _facts(**overrides: Any) -> dict[str, Any]:
    """Create stream facts with zero counts unless overridden.

    :param overrides: values replacing the defaults
    :return: dictionary shaped like :func:`stream_facts`
    """
    return {
        "event_count": 0,
        "planned_points": 0,
        "removed_points": 0,
        "snapshot_count": 0,
        "delta_count": 0,
        "snapshots_without_container": 0,
        "skipped_price_types": {},
        **overrides,
    }


def _daily(rows: list[tuple]) -> pd.DataFrame:
    """Create ``afir_daily`` rows with the columns the report reads.

    :param rows: tuples ``(offer_id, evse_id, occupied, available, out_of_order,
        unknown, coverage_pct, price_kwh, price_minute, price_session)``
    :return: DataFrame
    """
    return pd.DataFrame(
        rows,
        columns=[
            "offer_id",
            "evse_id",
            "occupied_min",
            "available_min",
            "out_of_order_min",
            "unknown_min",
            "coverage_pct",
            "price_kwh_time_weighted",
            "price_minute",
            "price_session",
        ],
    )


def _state(points: dict[str, list[str]]) -> pd.DataFrame:
    """Create an end state with one row per point.

    :param points: ``offer_id -> refill_point_idg`` list
    :return: DataFrame with ``offer_id`` and ``refill_point_idg``
    """
    return pd.DataFrame(
        [(offer, point) for offer, ids in points.items() for point in ids],
        columns=["offer_id", "refill_point_idg"],
    )


def _sites(rows: list[tuple]) -> pd.DataFrame:
    """Create ``afir_sites`` rows with the columns the report reads.

    :param rows: tuples ``(offer_id, refill_point_idg, evse_id, match_method)``
    :return: DataFrame
    """
    return pd.DataFrame(
        rows, columns=["offer_id", "refill_point_idg", "evse_id", "match_method"]
    )


def _run(offer_id: str, outcome: str, packages: int, at: str, kind: str = "dyn"):
    """Create a fetch log line with one result.

    :param offer_id: offer of the result
    :param outcome: ``final_outcome``
    :param packages: stored packages
    :param at: UTC ``run_at``
    :param kind: ``dyn`` or ``stat``
    :return: fetch log record
    """
    return {
        "run_at": at,
        "results": [
            {
                "offer_id": offer_id,
                "kind": kind,
                "final_outcome": outcome,
                "packages": packages,
            }
        ],
    }


def test_stream_facts_counts_distinct_planned_and_removed_points():
    """Events and carry-in both count; a repeated point counts once."""
    events = pd.DataFrame(
        {
            "refill_point_idg": ["p1", "p1", "p2", "p3"],
            "raw_status": ["planned", "planned", "removed", "available"],
        }
    )
    carry_in = pd.DataFrame(
        {"refill_point_idg": ["p1", "p4"], "raw_status": ["planned", "planned"]}
    )

    assert stream_facts(events, carry_in, 3, 7) == {
        "event_count": 4,
        "planned_points": 2,
        "removed_points": 1,
        "snapshot_count": 3,
        "delta_count": 7,
        "snapshots_without_container": 0,
        "skipped_price_types": {},
    }
    assert stream_facts(events, carry_in, 3, 7, 2)["snapshots_without_container"] == 2
    assert stream_facts(
        events, carry_in, 3, 7, 0, {"other": 4, "zero": 0, "parkingFee": 1}
    )["skipped_price_types"] == {"other": 4, "parkingFee": 1}
    assert stream_facts(events, None, 0, 0)["planned_points"] == 1


def test_build_quality_row_values():
    """One offer with every metric: daily, master data, feed and stream counts."""
    daily = _daily(
        [
            ("dyn-a", "E1", 0, 1440, 0, 0, 100.0, 0.5, None, None),
            ("dyn-a", "E2", 0, 0, 0, 1440, 50.0, None, None, None),
            ("dyn-a", "E3", 720, 0, 0, 720, 0.0, None, None, 1.0),
            ("dyn-other", "E9", 0, 1440, 0, 0, 100.0, 0.4, None, None),
        ]
    )
    state = _state({"dyn-a": ["p1", "p2", "p3", "p4", "p5"], "dyn-other": ["p9"]})
    sites = _sites(
        [
            ("stat-a", "p1", "E1", "station_id"),
            ("stat-a", "p2", None, "coords"),
            ("stat-a", "p3", "E3", "none"),
            # p4 is defined by two other offers and cannot be told apart.
            ("stat-a", "p4", "E4", "station_id"),
            ("stat-b", "p4", "E4", "station_id"),
        ]
    )
    fetchlog = [
        _run("dyn-a", "not_modified", 3, "2026-12-01T08:00:00+00:00"),
        _run("dyn-a", "limit", 500, "2026-12-01T09:00:30+00:00"),
        _run("dyn-a", "unavailable", 0, "2026-12-01T10:00:00+00:00"),
        _run("dyn-a", "not_modified", 0, "2026-12-01T11:00:00+00:00"),
        # Static results, other days and broken lines do not count.
        _run("dyn-a", "not_modified", 1, "2026-12-01T20:00:00+00:00", kind="stat"),
        _run("dyn-a", "not_modified", 4, "2026-12-01T23:30:00+00:00"),
        _run("dyn-a", "error", 4, "2026-11-30T22:59:00+00:00"),
        "not a record",
        {"run_at": "yesterday", "results": []},
        {"run_at": "2026-12-01T12:00:00+00:00", "results": "none"},
    ]

    quality = build_quality(
        DAY,
        {
            "dyn-a": _facts(
                event_count=12,
                planned_points=2,
                snapshot_count=4,
                snapshots_without_container=2,
            )
        },
        daily,
        state,
        sites,
        fetchlog,
    )

    assert quality.columns.tolist() == QUALITY_SCHEMA.names
    row = quality.iloc[0]
    assert row["date"] == DAY
    assert row["offer_id"] == "dyn-a"
    assert row["evse_count"] == 3
    assert row["mean_coverage_pct"] == pytest.approx(50.0)
    assert row["unknown_pct"] == pytest.approx(50.0)
    assert row["points_without_price"] == 1
    assert row["skipped_price_count"] == 0
    assert pd.isna(row["skipped_price_types"])
    assert row["status_without_master"] == 2
    assert row["points_without_evse_id"] == 1
    assert pd.isna(row["evse_id_fallback_pct"])
    assert row["station_id_bnetza_pct"] == pytest.approx(100.0 / 3)
    assert row["event_count"] == 12
    assert row["planned_points"] == 2
    assert row["removed_points"] == 0
    assert row["snapshot_count"] == 4
    assert row["delta_count"] == 0
    assert row["snapshots_without_container"] == 2
    assert row["limit_unavailable_pct"] == pytest.approx(50.0)
    # Last data at 09:00:30Z, the day ends at 23:00Z.
    assert row["minutes_since_data"] == 839


def test_build_quality_own_offer_beats_ambiguous_point_ids():
    """A row of the offer itself wins even if other offers define the point."""
    sites = _sites(
        [
            ("dyn-b", "p4", "E4", "station_id"),
            ("stat-a", "p4", None, "none"),
            ("stat-b", "p4", None, "none"),
            # Unique in another offer: still a master-data hit.
            ("stat-a", "p5", "E5", "coords"),
        ]
    )

    quality = build_quality(
        DAY,
        {"dyn-b": _facts()},
        _daily([]),
        _state({"dyn-b": ["p4", "p5"]}),
        sites,
        [],
    )

    row = quality.iloc[0]
    assert row["status_without_master"] == 0
    assert row["points_without_evse_id"] == 0
    assert row["station_id_bnetza_pct"] == pytest.approx(50.0)


def test_build_quality_offer_without_data_has_empty_metrics():
    """An offer without points, feed log or register has null shares, not zero."""
    sites = _sites([("stat-a", "p1", "E1", None)])
    # Legacy facts dicts without newer optional keys default to 0 / empty.
    legacy_facts = _facts()
    legacy_facts.pop("snapshots_without_container")
    legacy_facts.pop("skipped_price_types")
    facts = {"dyn-c": legacy_facts, "dyn-d": _facts()}

    quality = build_quality(
        DAY,
        facts,
        _daily([("dyn-d", "E1", 0, 1440, 0, 0, 100.0, None, None, None)]),
        _state({"dyn-d": ["p1"]}),
        sites,
        # Push heartbeat of dyn-d without packages: alive, but no data.
        [
            {
                "run_at": "2026-12-01T12:00:00+00:00",
                "source": "receiver",
                "alive": True,
                "packages": {"dyn-d": 0},
            }
        ],
    )

    empty, no_register = quality.iloc[0], quality.iloc[1]
    assert empty["offer_id"] == "dyn-c"
    assert empty["evse_count"] == 0
    assert empty["snapshots_without_container"] == 0
    assert pd.isna(empty["mean_coverage_pct"])
    assert pd.isna(empty["unknown_pct"])
    assert pd.isna(empty["station_id_bnetza_pct"])
    assert pd.isna(empty["limit_unavailable_pct"])
    assert pd.isna(empty["minutes_since_data"])
    assert no_register["offer_id"] == "dyn-d"
    assert no_register["points_without_price"] == 1
    assert pd.isna(no_register["station_id_bnetza_pct"])
    assert pd.isna(no_register["minutes_since_data"])


def test_build_quality_push_heartbeat_with_packages_counts_as_data():
    """A receiver heartbeat that stored packages sets the last data time."""
    heartbeat = {
        "run_at": "2026-12-01T12:00:00+00:00",
        "source": "receiver",
        "alive": True,
        "packages": {"dyn-b": 2, "dyn-a": 0, "": 1, 7: 1},
    }

    quality = build_quality(
        DAY,
        {"dyn-b": _facts()},
        _daily([]),
        _state({}),
        _sites([]),
        [heartbeat],
    )

    # 12:00Z to 23:00Z; heartbeats are no collector runs.
    assert quality.iloc[0]["minutes_since_data"] == 660
    assert pd.isna(quality.iloc[0]["limit_unavailable_pct"])


def test_build_quality_without_offers_is_an_empty_table():
    """No dynamic offers give an empty table that can still be written."""
    quality = build_quality(DAY, {}, _daily([]), _state({}), _sites([]), [])

    assert quality.empty
    assert quality.columns.tolist() == QUALITY_SCHEMA.names


def test_write_quality_schema_replacement_and_nulls(tmp_path: Path):
    """The partition has the schema, replaces an earlier file and keeps nulls."""
    quality = build_quality(
        DAY,
        {"dyn-c": _facts(event_count=1), "dyn-d": _facts()},
        _daily([]),
        _state({}),
        _sites([]),
        [_run("dyn-d", "not_modified", 1, "2026-12-01T22:00:00+00:00")],
    )

    path = write_quality(quality, tmp_path, DAY)
    path = write_quality(quality, tmp_path, "2026-12-01")

    assert path == (
        tmp_path / "curated" / "afir_quality" / "date=2026-12-01" / "quality.parquet"
    )
    assert list(path.parent.iterdir()) == [path]
    assert pq.read_schema(path).equals(QUALITY_SCHEMA)
    assert pq.ParquetFile(path).metadata.row_group(0).column(0).compression == "ZSTD"
    written = pd.read_parquet(path).set_index("offer_id")
    assert pd.isna(written.loc["dyn-c", "minutes_since_data"])
    assert written.loc["dyn-d", "minutes_since_data"] == 60
    assert written.loc["dyn-c", "event_count"] == 1


def test_write_quality_accepts_empty_table_and_rejects_other_day(tmp_path: Path):
    """An empty report is written as an empty partition; a wrong date raises."""
    empty = build_quality(DAY, {}, _daily([]), _state({}), _sites([]), [])
    path = write_quality(empty, tmp_path, DAY)
    assert pq.ParquetFile(path).metadata.num_rows == 0

    quality = build_quality(
        DAY, {"dyn-a": _facts()}, _daily([]), _state({}), _sites([]), []
    )
    with pytest.raises(ValueError, match="another day"):
        write_quality(quality, tmp_path, date(2026, 12, 2))
    assert not (tmp_path / "curated" / "afir_quality" / "date=2026-12-02").exists()


def test_log_worst_offers_names_the_lowest_coverage_first(
    caplog: pytest.LogCaptureFixture,
):
    """The log names at most five offers, offers without points first."""
    coverage = {"o1": 90.0, "o2": 10.0, "o3": 55.5, "o4": 70.0, "o5": 99.0}
    rows = [
        ("dyn-" + name, "E" + name, 0, 1440, 0, 0, value, None, None, None)
        for name, value in coverage.items()
    ]
    quality = build_quality(
        DAY,
        {f"dyn-{name}": _facts() for name in [*coverage, "none"]},
        _daily(rows),
        _state({}),
        _sites([]),
        [],
    )

    with caplog.at_level(logging.INFO, logger="etl.afir.quality"):
        log_worst_offers(quality)

    assert WORST_OFFER_COUNT == 5
    messages = [rec.getMessage() for rec in caplog.records]
    assert messages == [
        "Worst AFIR coverage on 2026-12-01: dyn-none=n/a (evse=0), "
        "dyn-o2=10.00% (evse=1), dyn-o3=55.50% (evse=1), "
        "dyn-o4=70.00% (evse=1), dyn-o1=90.00% (evse=1)"
    ]


def test_build_quality_evse_id_fallback_pct():
    """Fallback share counts only untyped externalIdentifier EVSE-IDs."""
    sites = pd.DataFrame(
        [
            ("stat-gls", "p1", "DE*SYG*E1", EVSE_ID_SOURCE_FALLBACK, None),
            ("stat-gls", "p2", "DE*SYG*E2", EVSE_ID_SOURCE_FALLBACK, None),
            ("stat-gls", "p3", "DE*SYG*E3", EVSE_ID_SOURCE_EXPLICIT, None),
            ("stat-gls", "p4", "DE*SYG*E4", EVSE_ID_SOURCE_IDG, None),
            ("stat-gls", "p5", None, None, None),
            ("stat-std", "s1", "DE*SYA*E1", EVSE_ID_SOURCE_EXPLICIT, None),
            ("stat-old", "o1", "DE*OLD*E1", None, None),
        ],
        columns=[
            "offer_id",
            "refill_point_idg",
            "evse_id",
            "evse_id_source",
            "match_method",
        ],
    )
    state = _state(
        {
            "dyn-gls": ["p1", "p2", "p3", "p4", "p5"],
            "dyn-std": ["s1"],
            "dyn-old": ["o1"],
        }
    )

    quality = build_quality(
        DAY,
        {"dyn-gls": _facts(), "dyn-std": _facts(), "dyn-old": _facts()},
        _daily([]),
        state,
        sites,
        [],
    ).set_index("offer_id")

    # 2 of 4 resolved EVSE-IDs came from untyped externalIdentifier (not idg).
    assert quality.loc["dyn-gls", "points_without_evse_id"] == 1
    assert quality.loc["dyn-gls", "evse_id_fallback_pct"] == pytest.approx(50.0)
    assert quality.loc["dyn-std", "evse_id_fallback_pct"] == pytest.approx(0.0)
    # Pre-#133 snapshot rows without evse_id_source produce NaN, not 0%.
    assert pd.isna(quality.loc["dyn-old", "evse_id_fallback_pct"])


def test_log_worst_offers_is_silent_without_offers(caplog: pytest.LogCaptureFixture):
    """An empty report logs nothing."""
    empty = build_quality(DAY, {}, _daily([]), _state({}), _sites([]), [])

    with caplog.at_level(logging.INFO, logger="etl.afir.quality"):
        log_worst_offers(empty)

    assert caplog.records == []


def test_build_quality_combines_static_and_dynamic_skipped_price_types(tmp_path: Path):
    """Static and dynamic skipped price counts merge per offer and serialize cleanly."""
    sites = _sites(
        [
            ("stat-ec", "p1", "DE*SYC*E1", None),
            ("stat-clean", "p2", "DE*SYA*E1", None),
        ]
    )
    state = _state({"dyn-ec": ["p1"], "dyn-clean": ["p2"], "same-offer": []})
    facts = {
        "dyn-ec": _facts(skipped_price_types={"other": 3, "reservationFee": 1}),
        "dyn-clean": _facts(),
        "same-offer": _facts(),
    }
    static_skipped = {
        "stat-ec": {"other": 10, "parkingFee": 2},
        "same-offer": {"other": 5},
    }

    quality = build_quality(
        DAY,
        facts,
        _daily([]),
        state,
        sites,
        [],
        static_skipped_price_types=static_skipped,
    )
    path = write_quality(quality, tmp_path, DAY)
    assert pq.read_schema(path).equals(QUALITY_SCHEMA)
    written = pd.read_parquet(path).set_index("offer_id")

    assert written.loc["dyn-ec", "skipped_price_count"] == 16
    assert json.loads(written.loc["dyn-ec", "skipped_price_types"]) == {
        "other": 13,
        "parkingFee": 2,
        "reservationFee": 1,
    }
    assert written.loc["dyn-clean", "skipped_price_count"] == 0
    assert pd.isna(written.loc["dyn-clean", "skipped_price_types"])
    assert written.loc["same-offer", "skipped_price_count"] == 5
    assert json.loads(written.loc["same-offer", "skipped_price_types"]) == {"other": 5}
