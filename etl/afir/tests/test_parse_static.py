"""Tests for the static DATEX II v3 parser (etl/afir/parser/parse_static.py)."""

from __future__ import annotations

import copy
import gzip
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from etl.afir.collector.client import FetchResult
from etl.afir.collector.config import Subscription
from etl.afir.collector.raw import append_raw, iter_raw
from etl.afir.parser.parse_static import (
    EVSE_ID_SOURCE_EXPLICIT,
    EVSE_ID_SOURCE_FALLBACK,
    EVSE_ID_SOURCE_IDG,
    POINT_COLUMNS,
    TARIFF_COLUMNS,
    load_payload,
    normalize_evse_id,
    parse_static,
)

FIXTURES = Path(__file__).parent / "fixtures"


def _wrap_point(
    point: dict[str, Any],
    station_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a minimal static DATEX II payload around one charging point.

    :param point: ``aegiElectricChargingPoint`` dict
    :param station_extra: optional extra fields merged into the station dict
    :return: minimal static publication dict
    """
    station: dict[str, Any] = {
        "idG": "st1",
        "refillPoint": [{"aegiElectricChargingPoint": point}],
    }
    if station_extra:
        station.update(station_extra)
    return {
        "payload": {
            "aegiEnergyInfrastructureTablePublication": {
                "energyInfrastructureTable": [
                    {
                        "energyInfrastructureSite": [
                            {
                                "idG": "s1",
                                "energyInfrastructureStation": [station],
                            }
                        ]
                    }
                ]
            }
        }
    }


# ---------------------------------------------------------------------------
# load_payload
# ---------------------------------------------------------------------------


def test_load_payload_json_path_and_str():
    """Load plain JSON via Path and str path.

    :return: None
    """
    path = FIXTURES / "stat_small.json"
    from_path = load_payload(path)
    from_str = load_payload(str(path))
    assert from_path == from_str
    assert "payload" in from_path


def test_load_payload_gzip_path():
    """Load gzip-compressed JSON fixture and verify equality with plain JSON.

    :return: None
    """
    plain = load_payload(FIXTURES / "stat_small.json")
    compressed = load_payload(FIXTURES / "stat_small.json.gz")
    assert compressed == plain


def test_load_payload_plain_and_gzip_bytes():
    """Load plain JSON bytes, UTF-8 BOM bytes, and gzipped bytes.

    :return: None
    """
    raw = (FIXTURES / "stat_small.json").read_bytes()
    expected = load_payload(FIXTURES / "stat_small.json")
    assert load_payload(raw) == expected
    assert load_payload(b"\xef\xbb\xbf" + raw) == expected
    assert load_payload(gzip.compress(raw)) == expected


def test_load_payload_from_raw_storage_roundtrip(tmp_path):
    """Load a static payload stored via ``append_raw`` and read via ``iter_raw``.

    :param tmp_path: pytest temporary directory
    :return: None
    """
    raw_bytes = (FIXTURES / "stat_small.json").read_bytes()
    sub = Subscription(
        offer_id="offer-stat",
        subscription_id="101",
        kind="stat",
        operator="Test",
    )
    result = FetchResult(
        outcome="data",
        http_status=200,
        body=raw_bytes,
        last_modified="Mon, 30 Nov 2026 06:00:00 GMT",
        etag='"etag-1"',
        content_type="application/json",
    )
    written = append_raw(
        tmp_path, sub, result, datetime(2026, 11, 30, 6, 0, tzinfo=timezone.utc)
    )
    records = list(iter_raw(written.path))
    assert len(records) == 1
    body_bytes = records[0]["body"].encode("utf-8", "surrogateescape")
    doc = load_payload(body_bytes)
    points_df, tariffs_df = parse_static(doc, offer_id="offer-stat")
    assert len(points_df) == 4
    assert len(tariffs_df) == 4


def test_load_payload_errors(tmp_path):
    """Reject non-object JSON, invalid JSON, bad gzip, and unsupported types.

    :param tmp_path: pytest temporary directory
    :return: None
    """
    with pytest.raises(TypeError):
        load_payload(123)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        load_payload(b"[1, 2, 3]")
    with pytest.raises(ValueError):
        load_payload(b"<xml/>")
    bad_gz = tmp_path / "broken.json.gz"
    bad_gz.write_bytes(b"not-gzip-data")
    with pytest.raises(OSError):
        load_payload(bad_gz)


# ---------------------------------------------------------------------------
# Fixture: stat_small.json
# ---------------------------------------------------------------------------


def test_parse_static_stat_small(caplog):
    """Parse ``stat_small.json`` including site coordinate fallback and missing EVSE-ID.

    :param caplog: pytest log capture fixture
    :return: None
    """
    doc = load_payload(FIXTURES / "stat_small.json")
    with caplog.at_level(logging.INFO, logger="etl.afir.parser.parse_static"):
        points_df, tariffs_df = parse_static(doc, offer_id="offer-small")

    assert list(points_df.columns) == POINT_COLUMNS
    assert list(tariffs_df.columns) == TARIFF_COLUMNS
    assert len(points_df) == 4
    assert len(tariffs_df) == 4
    assert "modelBaseVersionG=3" in caplog.text
    assert "profileVersionG=01-00-00" in caplog.text

    by_id = points_df.set_index("refill_point_idg")
    assert set(points_df["offer_id"]) == {"offer-small"}

    # Point 1: AC 22 kW in Berlin
    p1 = by_id.loc["a3000000-0000-4000-8000-000000000001"]
    assert p1["site_idg"] == "a1000000-0000-4000-8000-000000000001"
    assert p1["station_idg"] == "a2000000-0000-4000-8000-000000000001"
    assert p1["refill_point_version"] == "1"
    assert p1["evse_id"] == "DE*SYA*E1001*1"
    assert p1["station_id_bnetza"] == "9900001"
    assert p1["operator_id"] == "DE*SYA"
    assert p1["latitude"] == pytest.approx(52.52008)
    assert p1["longitude"] == pytest.approx(13.4049)
    assert p1["postcode"] == "10115"
    assert p1["max_power_kw"] == pytest.approx(22.0)
    assert p1["connector_types"] == "iec62196T2"
    assert p1["last_updated"] == pd.Timestamp("2026-11-30T05:00:00Z")

    # Point 3: missing evseId (UUID in idG) is preserved with evse_id=None
    p3 = by_id.loc["a3000000-0000-4000-8000-000000000003"]
    assert p3["evse_id"] is None
    assert p3["station_id_bnetza"] == "9900002"
    assert p3["max_power_kw"] == pytest.approx(300.0)

    # Point 4: station has no coordinates -> falls back to site coordinates
    p4 = by_id.loc["a3000000-0000-4000-8000-000000000004"]
    assert p4["evse_id"] == "DE*SYB*E2001*1"
    assert p4["station_id_bnetza"] == "9900003"
    assert p4["operator_id"] == "DE*SYB"
    assert p4["latitude"] == pytest.approx(48.13743)
    assert p4["longitude"] == pytest.approx(11.57549)
    assert p4["postcode"] == "80331"
    assert p4["max_power_kw"] == pytest.approx(11.0)

    # Tariffs: 4 ad-hoc EUR kWh tariffs
    t_by_point = tariffs_df.set_index("refill_point_idg")
    assert t_by_point.loc["a3000000-0000-4000-8000-000000000001", "price_kwh"] == (
        pytest.approx(0.45)
    )
    assert t_by_point.loc["a3000000-0000-4000-8000-000000000002", "price_kwh"] == (
        pytest.approx(0.55)
    )
    assert t_by_point.loc["a3000000-0000-4000-8000-000000000003", "price_kwh"] == (
        pytest.approx(0.59)
    )
    assert t_by_point.loc["a3000000-0000-4000-8000-000000000004", "price_kwh"] == (
        pytest.approx(0.49)
    )
    assert list(tariffs_df["rate_policy"]) == ["adHoc"] * 4
    assert list(tariffs_df["currency"]) == ["EUR"] * 4
    assert list(tariffs_df["position"]) == [0, 0, 0, 0]
    assert not tariffs_df["is_free"].any()


# ---------------------------------------------------------------------------
# Fixture: stat_tesla_like.json
# ---------------------------------------------------------------------------


def test_parse_static_tesla_like(caplog):
    """Parse ``stat_tesla_like.json``: EVSE in idG, station tariffs, time windows.

    :param caplog: pytest log capture fixture
    :return: None
    """
    doc = load_payload(FIXTURES / "stat_tesla_like.json")
    with caplog.at_level(logging.INFO, logger="etl.afir.parser.parse_static"):
        points_df, tariffs_df = parse_static(doc, offer_id="offer-tesla")

    # Profile version 3.6 / 01-00-00G is logged and accepted without error.
    assert "modelBaseVersionG=3.6" in caplog.text
    assert "profileVersionG=01-00-00G" in caplog.text

    assert len(points_df) == 3
    expected_evses = ["DE*SYT*E0P16X1", "DE*SYT*E0P16X2", "DE*SYT*E0P16X3"]
    assert list(points_df["refill_point_idg"]) == expected_evses
    assert list(points_df["evse_id"]) == expected_evses
    assert points_df["station_id_bnetza"].isna().all()
    assert set(points_df["operator_id"]) == {"DE*SYT"}
    assert set(points_df["max_power_kw"]) == {250.0}

    # Station-level tariff with 2 time windows applies to all 3 charging points.
    assert len(tariffs_df) == 6
    assert (
        tariffs_df[["refill_point_idg", "energy_rate_idg", "position"]]
        .drop_duplicates()
        .shape[0]
        == 6
    )
    p1_tariffs = tariffs_df[tariffs_df["refill_point_idg"] == "DE*SYT*E0P16X1"]
    assert list(p1_tariffs["position"]) == [0, 1]
    assert list(p1_tariffs["price_kwh"]) == [pytest.approx(0.31), pytest.approx(0.51)]
    assert list(p1_tariffs["valid_from_time"]) == [
        "00:00:00+01:00",
        "04:00:00+01:00",
    ]
    assert list(p1_tariffs["valid_to_time"]) == [
        "04:00:00+01:00",
        "23:59:59+01:00",
    ]


# ---------------------------------------------------------------------------
# Fixture: stat_enbw_like.json
# ---------------------------------------------------------------------------


def test_parse_static_enbw_like():
    """Parse ``stat_enbw_like.json``: numeric station ID, net->gross, duplicate idG.

    :return: None
    """
    doc = load_payload(FIXTURES / "stat_enbw_like.json")
    points_df, tariffs_df = parse_static(doc, offer_id="offer-enbw")

    assert len(points_df) == 2
    by_id = points_df.set_index("refill_point_idg")

    # EVSE-ID from idG, station_id_bnetza from numeric station operatorIdBNetzA.
    dc = by_id.loc["DE*SYE*E915110*1"]
    assert dc["evse_id"] == "DE*SYE*E915110*1"
    assert dc["station_id_bnetza"] == "9900123"
    assert dc["operator_id"] == "SXE"
    assert dc["max_power_kw"] == pytest.approx(300.0)
    assert dc["connector_types"] == "iec62196T2COMBO,chademo"

    ac = by_id.loc["DE*SYE*E915110*2"]
    assert ac["evse_id"] == "DE*SYE*E915110*2"
    assert ac["station_id_bnetza"] == "9900123"
    assert ac["max_power_kw"] == pytest.approx(22.0)
    assert ac["connector_types"] == "iec62196T2"

    # 2 identical tariff entries on DC point + 1 on AC point = 3 rows, all idG="adHoc".
    assert len(tariffs_df) == 3
    assert set(tariffs_df["energy_rate_idg"]) == {"adHoc"}
    assert (
        tariffs_df[["refill_point_idg", "energy_rate_idg", "position"]]
        .drop_duplicates()
        .shape[0]
        == 3
    )

    dc_tariffs = tariffs_df[tariffs_df["refill_point_idg"] == "DE*SYE*E915110*1"]
    assert list(dc_tariffs["position"]) == [0, 1]
    assert list(dc_tariffs["price_kwh"]) == [pytest.approx(0.79), pytest.approx(0.79)]
    assert list(dc_tariffs["price_kwh_raw"]) == [
        pytest.approx(0.66386555),
        pytest.approx(0.66386555),
    ]
    assert list(dc_tariffs["price_minute"]) == [
        pytest.approx(0.24),
        pytest.approx(0.24),
    ]
    assert list(dc_tariffs["price_minute_raw"]) == [
        pytest.approx(0.20168067),
        pytest.approx(0.20168067),
    ]
    assert list(dc_tariffs["tax_included"]) == [False, False]
    assert list(dc_tariffs["tax_rate"]) == [pytest.approx(19.0), pytest.approx(19.0)]
    assert list(dc_tariffs["from_minute"]) == [30, 30]
    assert list(dc_tariffs["to_minute"]) == [0, 0]

    ac_tariff = tariffs_df[tariffs_df["refill_point_idg"] == "DE*SYE*E915110*2"].iloc[0]
    assert ac_tariff["position"] == 0
    assert ac_tariff["price_kwh"] == pytest.approx(0.70)
    assert ac_tariff["price_kwh_raw"] == pytest.approx(0.58823529)
    assert ac_tariff["price_minute"] == pytest.approx(0.12)
    assert ac_tariff["price_minute_raw"] == pytest.approx(0.100840336)
    assert ac_tariff["from_minute"] == 120
    assert ac_tariff["to_minute"] == 0


# ---------------------------------------------------------------------------
# Edge cases & branches
# ---------------------------------------------------------------------------


def test_missing_coordinates_on_both_station_and_site():
    """Keep points with missing coordinates on both station and site as NaN.

    :return: None
    """
    doc = copy.deepcopy(load_payload(FIXTURES / "stat_small.json"))
    site2 = doc["payload"]["aegiEnergyInfrastructureTablePublication"][
        "energyInfrastructureTable"
    ][0]["energyInfrastructureSite"][1]
    del site2["locationReference"]["locAreaLocation"]["coordinatesForDisplay"]

    points_df, _ = parse_static(doc, offer_id="offer-nocoords")
    p4 = points_df.set_index("refill_point_idg").loc[
        "a3000000-0000-4000-8000-000000000004"
    ]
    assert pd.isna(p4["latitude"])
    assert pd.isna(p4["longitude"])
    assert p4["postcode"] == "80331"


def test_multiple_connectors_deduplicated_and_max_power():
    """Deduplicate connector types in order and pick maximum socket power.

    :return: None
    """
    point = {
        "idG": "DE*TST*E1",
        "connector": [
            {"connectorType": {"value": "iec62196T2"}, "maxPowerAtSocket": 22000},
            {
                "connectorType": {"value": "iec62196T2COMBO"},
                "maxPowerAtSocket": 150000,
            },
            {"connectorType": {"value": "iec62196T2"}, "maxPowerAtSocket": 11000},
        ],
    }
    points_df, _ = parse_static(_wrap_point(point), offer_id="offer-conn")
    row = points_df.iloc[0]
    assert row["connector_types"] == "iec62196T2,iec62196T2COMBO"
    assert row["max_power_kw"] == pytest.approx(150.0)


def test_only_adhoc_tariffs_kept():
    """Ignore contract, subscription, and missing ratePolicy tariffs.

    :return: None
    """
    rates = [
        {
            "idG": "r-contract",
            "ratePolicy": {"value": "contract"},
            "applicableCurrency": ["EUR"],
            "energyPrice": [{"priceType": {"value": "pricePerKWh"}, "value": 0.39}],
        },
        {
            "idG": "r-sub",
            "ratePolicy": {"value": "subscription"},
            "energyPrice": [{"priceType": {"value": "pricePerKWh"}, "value": 0.35}],
        },
        {
            "idG": "r-missing",
            "energyPrice": [{"priceType": {"value": "pricePerKWh"}, "value": 0.99}],
        },
        {
            "idG": "r-adhoc",
            "ratePolicy": {"value": "adHoc"},
            "applicableCurrency": ["EUR"],
            "energyPrice": [{"priceType": {"value": "pricePerKWh"}, "value": 0.59}],
        },
    ]
    doc = _wrap_point({"idG": "DE*TST*E1", "electricEnergy": [{"energyRate": rates}]})
    _, tariffs_df = parse_static(doc, offer_id="offer-policy")
    assert len(tariffs_df) == 1
    assert tariffs_df.iloc[0]["energy_rate_idg"] == "r-adhoc"
    assert tariffs_df.iloc[0]["rate_policy"] == "adHoc"
    assert tariffs_df.iloc[0]["price_kwh"] == pytest.approx(0.59)


def test_session_prices_and_free_tariff():
    """Map ``basePrice``/``flatRate`` to ``price_session`` and ``free`` to zeros.

    :return: None
    """
    rates = [
        {
            "idG": "r-base",
            "ratePolicy": {"value": "adHoc"},
            "applicableCurrency": ["EUR"],
            "energyPrice": [
                {
                    "priceType": {"value": "basePrice"},
                    "value": 1.0,
                    "taxIncluded": False,
                    "taxRate": 19,
                }
            ],
        },
        {
            "idG": "r-flat",
            "ratePolicy": {"value": "adHoc"},
            "applicableCurrency": ["EUR"],
            "energyPrice": [
                {
                    "priceType": {"value": "flatRate"},
                    "value": 5.0,
                    "taxIncluded": True,
                }
            ],
        },
        {
            "idG": "r-free",
            "ratePolicy": {"value": "adHoc"},
            "energyPrice": [{"priceType": {"value": "free"}}],
        },
    ]
    doc = _wrap_point({"idG": "DE*TST*E1", "electricEnergy": [{"energyRate": rates}]})
    _, tariffs_df = parse_static(doc, offer_id="offer-prices")
    by_rate = tariffs_df.set_index("energy_rate_idg")

    assert by_rate.loc["r-base", "price_session"] == pytest.approx(1.19)
    assert by_rate.loc["r-base", "price_session_raw"] == pytest.approx(1.0)
    assert bool(by_rate.loc["r-base", "is_free"]) is False

    assert by_rate.loc["r-flat", "price_session"] == pytest.approx(5.0)
    assert bool(by_rate.loc["r-flat", "is_free"]) is False

    assert bool(by_rate.loc["r-free", "is_free"]) is True
    assert by_rate.loc["r-free", "price_kwh"] == 0.0
    assert by_rate.loc["r-free", "price_minute"] == 0.0
    assert by_rate.loc["r-free", "price_session"] == 0.0


def test_net_price_without_tax_rate_assumes_country_vat(caplog):
    """Assume default DE (19 %) VAT when ``taxIncluded=False`` lacks ``taxRate``.

    :param caplog: pytest log capture fixture
    :return: None
    """
    rates = [
        {
            "idG": "r1",
            "ratePolicy": {"value": "adHoc"},
            "energyPrice": [
                {
                    "priceType": {"value": "pricePerKWh"},
                    "value": 0.50,
                    "taxIncluded": False,
                }
            ],
        }
    ]
    doc = _wrap_point({"idG": "DE*TST*E1", "electricEnergy": [{"energyRate": rates}]})
    with caplog.at_level(logging.INFO, logger="etl.afir.parser.parse_static"):
        _, tariffs_df = parse_static(doc, offer_id="offer-notax")

    assert "Assumed fallback VAT rate" in caplog.text
    row = tariffs_df.iloc[0]
    assert row["price_kwh"] == pytest.approx(0.595)
    assert row["price_kwh_raw"] == pytest.approx(0.50)
    assert bool(row["tax_included"]) is False
    assert row["tax_rate"] == pytest.approx(19.0)
    assert bool(row["tax_rate_assumed"]) is True


def test_non_numeric_station_operator_id_bnetza_ignored():
    """Ignore non-numeric ``operatorIdBNetzA`` on the station object.

    :return: None
    """
    station_extra = {
        "externalIdentifier": [
            {
                "identifier": "ENB",
                "typeOfIdentifier": {
                    "value": "extendedG",
                    "extendedValueG": "operatorIdBNetzA",
                },
            }
        ]
    }
    doc = _wrap_point({"idG": "uuid-no-evse"}, station_extra=station_extra)
    points_df, tariffs_df = parse_static(doc, offer_id="offer-min")
    assert len(points_df) == 1
    assert points_df.iloc[0]["station_id_bnetza"] is None
    assert points_df.iloc[0]["evse_id"] is None
    assert points_df.iloc[0]["operator_id"] is None
    assert points_df.iloc[0]["postcode"] is None
    assert points_df.iloc[0]["connector_types"] is None
    assert pd.isna(points_df.iloc[0]["max_power_kw"])
    assert pd.isna(points_df.iloc[0]["last_updated"])
    assert tariffs_df.empty
    assert list(tariffs_df.columns) == TARIFF_COLUMNS


def test_empty_or_missing_root_and_message_container(caplog):
    """Handle missing root gracefully and accept ``messageContainer`` wrapper.

    :param caplog: pytest log capture fixture
    :return: None
    """
    with caplog.at_level(logging.WARNING, logger="etl.afir.parser.parse_static"):
        points_df, tariffs_df = parse_static({}, offer_id="offer-empty")
    assert "No static payload root" in caplog.text
    assert points_df.empty and list(points_df.columns) == POINT_COLUMNS
    assert tariffs_df.empty and list(tariffs_df.columns) == TARIFF_COLUMNS

    caplog.clear()
    dyn = load_payload(FIXTURES / "dyn_snapshot.json")
    with caplog.at_level(logging.WARNING, logger="etl.afir.parser.parse_static"):
        dyn_points, dyn_tariffs = parse_static(dyn, offer_id="offer-dyn")
    assert "No static payload root" in caplog.text
    assert dyn_points.empty and list(dyn_points.columns) == POINT_COLUMNS
    assert dyn_tariffs.empty and list(dyn_tariffs.columns) == TARIFF_COLUMNS

    small = load_payload(FIXTURES / "stat_small.json")
    wrapped = {"messageContainer": {"payload": [small["payload"]]}}
    p_wrapped, t_wrapped = parse_static(wrapped, offer_id="offer-wrapped")
    assert len(p_wrapped) == 4
    assert len(t_wrapped) == 4

    with pytest.raises(TypeError):
        parse_static(json.dumps(small), offer_id="offer-bad")  # type: ignore[arg-type]


def test_mixed_iso8601_timestamps_parsed_to_utc():
    """Parse mixed fractional and whole-second ISO-8601 timestamps cleanly to UTC.

    :return: None
    """
    doc = copy.deepcopy(load_payload(FIXTURES / "stat_small.json"))
    station1 = doc["payload"]["aegiEnergyInfrastructureTablePublication"][
        "energyInfrastructureTable"
    ][0]["energyInfrastructureSite"][0]["energyInfrastructureStation"][0]
    station1["refillPoint"][0]["aegiElectricChargingPoint"][
        "lastUpdated"
    ] = "2026-11-30T06:00:00.250+01:00"
    station1["refillPoint"][1]["aegiElectricChargingPoint"][
        "lastUpdated"
    ] = "2026-11-30T05:00:00Z"

    points_df, _ = parse_static(doc, offer_id="offer-ts")
    by_id = points_df.set_index("refill_point_idg")
    assert by_id.loc["a3000000-0000-4000-8000-000000000001", "last_updated"] == (
        pd.Timestamp("2026-11-30T05:00:00.250Z")
    )
    assert by_id.loc["a3000000-0000-4000-8000-000000000002", "last_updated"] == (
        pd.Timestamp("2026-11-30T05:00:00Z")
    )


def test_zero_price_empty_price_and_unknown_price_type(caplog):
    """Handle zero kWh price, empty energyPrice list, and unknown priceType.

    :param caplog: pytest log capture fixture
    :return: None
    """
    rates = [
        {
            "idG": "r-zero",
            "ratePolicy": {"value": "adHoc"},
            "applicableCurrency": ["EUR"],
            "energyPrice": [{"priceType": {"value": "pricePerKWh"}, "value": 0.0}],
        },
        {
            "idG": "r-empty",
            "ratePolicy": {"value": "adHoc"},
            "applicableCurrency": ["EUR"],
            "energyPrice": [],
        },
        {
            "idG": "r-unknown",
            "ratePolicy": {"value": "adHoc"},
            "energyPrice": [{"priceType": {"value": "parkingFee"}, "value": 2.0}],
        },
    ]
    doc = _wrap_point({"idG": "DE*TST*E1", "electricEnergy": [{"energyRate": rates}]})
    with caplog.at_level(logging.WARNING, logger="etl.afir.parser.parse_static"):
        _, tariffs_df = parse_static(doc, offer_id="offer-misc")

    assert "parkingFee=1" in caplog.text
    assert tariffs_df.attrs["skipped_price_types"] == {"parkingFee": 1}
    by_rate = tariffs_df.set_index("energy_rate_idg")
    assert len(tariffs_df) == 2
    assert bool(by_rate.loc["r-zero", "is_free"]) is True
    assert by_rate.loc["r-zero", "price_kwh"] == 0.0
    assert pd.isna(by_rate.loc["r-zero", "price_minute"])
    assert bool(by_rate.loc["r-empty", "is_free"]) is False
    assert pd.isna(by_rate.loc["r-empty", "price_kwh"])


def test_point_adhoc_overrides_station_tariff_while_contract_inherits():
    """Use point ad-hoc tariff when present, otherwise fall back to station ad-hoc.

    :return: None
    """
    doc = copy.deepcopy(load_payload(FIXTURES / "stat_tesla_like.json"))
    station = doc["payload"]["aegiEnergyInfrastructureTablePublication"][
        "energyInfrastructureTable"
    ][0]["energyInfrastructureSite"][0]["energyInfrastructureStation"][0]
    # Point 1 overrides with its own ad-hoc tariff.
    station["refillPoint"][0]["aegiElectricChargingPoint"]["electricEnergy"] = [
        {
            "energyRate": [
                {
                    "idG": "point-adhoc",
                    "ratePolicy": {"value": "adHoc"},
                    "applicableCurrency": ["EUR"],
                    "energyPrice": [
                        {"priceType": {"value": "pricePerKWh"}, "value": 0.44}
                    ],
                }
            ]
        }
    ]
    # Point 2 only declares a contract tariff -> still inherits station ad-hoc tariff.
    station["refillPoint"][1]["aegiElectricChargingPoint"]["electricEnergy"] = [
        {
            "energyRate": [
                {
                    "idG": "point-contract",
                    "ratePolicy": {"value": "contract"},
                    "energyPrice": [
                        {"priceType": {"value": "pricePerKWh"}, "value": 0.29}
                    ],
                }
            ]
        }
    ]

    _, tariffs_df = parse_static(doc, offer_id="offer-override")
    p1 = tariffs_df[tariffs_df["refill_point_idg"] == "DE*SYT*E0P16X1"]
    p2 = tariffs_df[tariffs_df["refill_point_idg"] == "DE*SYT*E0P16X2"]
    assert len(p1) == 1
    assert p1.iloc[0]["energy_rate_idg"] == "point-adhoc"
    assert p1.iloc[0]["price_kwh"] == pytest.approx(0.44)
    assert len(p2) == 2
    assert set(p2["energy_rate_idg"]) == {"b4000000-0000-4000-8000-000000000001"}


def test_zero_kwh_with_unpriced_net_minute_not_marked_free(caplog):
    """Do not infer ``is_free`` when a non-zero net price lacks ``taxRate``.

    Covers both the default DE VAT fallback (gross becomes non-zero) and an
    unknown country code (gross remains NaN while raw is non-zero).

    :param caplog: pytest log capture fixture
    :return: None
    """
    rates = [
        {
            "idG": "r-mixed",
            "ratePolicy": {"value": "adHoc"},
            "applicableCurrency": ["EUR"],
            "energyPrice": [
                {"priceType": {"value": "pricePerKWh"}, "value": 0.0},
                {
                    "priceType": {"value": "pricePerMinute"},
                    "value": 0.20,
                    "taxIncluded": False,
                },
            ],
        }
    ]
    doc = _wrap_point({"idG": "DE*TST*E1", "electricEnergy": [{"energyRate": rates}]})
    _, tariffs_df = parse_static(doc, offer_id="offer-mixed")

    row = tariffs_df.iloc[0]
    assert bool(row["is_free"]) is False
    assert row["price_kwh"] == 0.0
    assert row["price_minute"] == pytest.approx(0.238)
    assert row["price_minute_raw"] == pytest.approx(0.20)
    assert bool(row["tax_rate_assumed"]) is True

    # Unknown country leaves gross NaN, and still must not mark the tariff free.
    unknown_station = {
        "locationReference": {
            "locPointLocation": {
                "locLocationExtensionG": {
                    "FacilityLocation": {"address": {"countryCode": "XX"}}
                }
            }
        }
    }
    doc_unknown = _wrap_point(
        {"idG": "XX*TST*E1", "electricEnergy": [{"energyRate": rates}]},
        station_extra=unknown_station,
    )
    with caplog.at_level(logging.WARNING, logger="etl.afir.parser.parse_static"):
        _, tariffs_unknown = parse_static(doc_unknown, offer_id="offer-unknown-cc")

    assert "unknown country_code='XX'" in caplog.text
    row_unknown = tariffs_unknown.iloc[0]
    assert bool(row_unknown["is_free"]) is False
    assert row_unknown["price_kwh"] == 0.0
    assert pd.isna(row_unknown["price_minute"])
    assert row_unknown["price_minute_raw"] == pytest.approx(0.20)
    assert bool(row_unknown["tax_rate_assumed"]) is False


# ---------------------------------------------------------------------------
# Fixture: stat_gls_like.json & EVSE-ID fallback / normalization (#133)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("DEXXXE0000001", "DE*XXX*E0000001"),
        ("DE*XXX*E0000001", "DE*XXX*E0000001"),
        ("dexxxe0000001", "DE*XXX*E0000001"),
        ("de*xxx*e0000001", "DE*XXX*E0000001"),
        ("DE*XXXE0000001", "DE*XXX*E0000001"),
        ("DEXXX*E0000001", "DE*XXX*E0000001"),
        ("  de*sya*e1001*1  ", "DE*SYA*E1001*1"),
        ("DE*SYE*E915110*1", "DE*SYE*E915110*1"),
        ("DE*SYT*E0P16X1", "DE*SYT*E0P16X1"),
        ("DE*1A2*E" + "9" * 31, "DE*1A2*E" + "9" * 31),
        ("NON-STANDARD-ID", "NON-STANDARD-ID"),
        ("", None),
        ("   ", None),
        (None, None),
    ],
)
def test_normalize_evse_id(raw, expected):
    """Normalize eMI3 EVSE-IDs with or without ``*`` to uppercase ``CC*OOO*E<rest>``.

    :param raw: input identifier string or ``None``
    :param expected: expected normalized value
    :return: None
    """
    assert normalize_evse_id(raw) == expected


def test_parse_static_gls_like_fixture():
    """Parse ``stat_gls_like.json``: untyped EVSE-IDs, normalization, and rejections.

    :return: None
    """
    doc = load_payload(FIXTURES / "stat_gls_like.json")
    points_df, tariffs_df = parse_static(doc, offer_id="offer-gls")

    assert list(points_df.columns) == POINT_COLUMNS
    assert len(points_df) == 5
    assert points_df["station_id_bnetza"].isna().all()
    assert len(tariffs_df) == 3

    by_id = points_df.set_index("refill_point_idg")

    # Point 1: untyped EVSE-ID without '*' -> normalized with '*' and marked as fallback
    p1 = by_id.loc["d3000000-0000-4000-8000-000000000001"]
    assert p1["evse_id"] == "DE*SYG*E0000001"
    assert p1["evse_id_source"] == EVSE_ID_SOURCE_FALLBACK

    # Point 2: untyped lowercase EVSE-ID with '*' -> uppercased and marked as fallback
    p2 = by_id.loc["d3000000-0000-4000-8000-000000000002"]
    assert p2["evse_id"] == "DE*SYG*E0000002"
    assert p2["evse_id_source"] == EVSE_ID_SOURCE_FALLBACK

    # Point 3: explicit typeOfIdentifier == evseId
    p3 = by_id.loc["d3000000-0000-4000-8000-000000000003"]
    assert p3["evse_id"] == "DE*SYG*E0000003"
    assert p3["evse_id_source"] == EVSE_ID_SOURCE_EXPLICIT

    # Point 4: untyped but invalid format -> rejected
    p4 = by_id.loc["d3000000-0000-4000-8000-000000000004"]
    assert p4["evse_id"] is None
    assert p4["evse_id_source"] is None

    # Point 5: valid EVSE-ID string, but set to another typeOfIdentifier -> rejected
    p5 = by_id.loc["d3000000-0000-4000-8000-000000000005"]
    assert p5["evse_id"] is None
    assert p5["evse_id_source"] is None


def test_evse_id_source_for_existing_fixtures():
    """Verify ``evse_id_source`` across profile, Tesla-like, and EnBW-like fixtures.

    :return: None
    """
    small_points, _ = parse_static(
        load_payload(FIXTURES / "stat_small.json"), offer_id="offer-small"
    )
    assert small_points["evse_id_source"].tolist() == [
        EVSE_ID_SOURCE_EXPLICIT,
        EVSE_ID_SOURCE_EXPLICIT,
        None,
        EVSE_ID_SOURCE_EXPLICIT,
    ]

    tesla_points, _ = parse_static(
        load_payload(FIXTURES / "stat_tesla_like.json"), offer_id="offer-tesla"
    )
    assert tesla_points["evse_id_source"].tolist() == [EVSE_ID_SOURCE_IDG] * 3

    enbw_points, _ = parse_static(
        load_payload(FIXTURES / "stat_enbw_like.json"), offer_id="offer-enbw"
    )
    assert enbw_points["evse_id_source"].tolist() == [EVSE_ID_SOURCE_IDG] * 2


def test_evse_id_explicit_beats_untyped_and_rejects_other_types_and_bad_lengths():
    """Explicit ``evseId`` wins over untyped; other types and bad lengths are ignored.

    :return: None
    """
    # Explicit evseId listed after an untyped candidate still wins and normalizes.
    point_explicit = {
        "idG": "u1",
        "externalIdentifier": [
            {"identifier": "DESYGE0000001"},
            {
                "identifier": "desyge0009999",
                "typeOfIdentifier": {
                    "value": "extendedG",
                    "extendedValueG": "evseId",
                },
            },
        ],
    }
    df_exp, _ = parse_static(_wrap_point(point_explicit), offer_id="o1")
    assert df_exp.iloc[0]["evse_id"] == "DE*SYG*E0009999"
    assert df_exp.iloc[0]["evse_id_source"] == EVSE_ID_SOURCE_EXPLICIT

    # Invalid untyped and other-typed entries are skipped until a valid untyped entry.
    point_skip = {
        "idG": "u2",
        "externalIdentifier": [
            {"identifier": "123456"},
            {
                "identifier": "DESYGE0000001",
                "typeOfIdentifier": {"value": "otherType"},
            },
            {
                "identifier": "DESYGE0000002",
                "typeOfIdentifier": {"value": "extendedG"},
            },
            {
                "identifier": "DESYGE0000003",
                "typeOfIdentifier": "plainType",
            },
            {"identifier": "DESYGE0000004", "typeOfIdentifier": None},
        ],
    }
    df_skip, _ = parse_static(_wrap_point(point_skip), offer_id="o1")
    assert df_skip.iloc[0]["evse_id"] == "DE*SYG*E0000004"
    assert df_skip.iloc[0]["evse_id_source"] == EVSE_ID_SOURCE_FALLBACK

    # Boundary lengths: 1 char after E is valid, 0 chars or 32 chars are invalid.
    for candidate, expected in [
        ("DEXXXE1", "DE*XXX*E1"),
        ("DEXXXE" + "A" * 31, "DE*XXX*E" + "A" * 31),
        ("DEXXXE", None),
        ("DEXXXE" + "A" * 32, None),
        ("DEXXXA12345", None),
        ("12XXXE12345", None),
    ]:
        df_len, _ = parse_static(
            _wrap_point(
                {"idG": "u3", "externalIdentifier": [{"identifier": candidate}]}
            ),
            offer_id="o1",
        )
        assert df_len.iloc[0]["evse_id"] == expected


# ---------------------------------------------------------------------------
# Fixture: stat_eclearing_like.json & VAT fallback / skipped price types (#134)
# ---------------------------------------------------------------------------


def test_parse_static_eclearing_like_fixture(caplog):
    """Parse ``stat_eclearing_like.json``: DE 19 % fallback and skipped price types.

    :param caplog: pytest log capture fixture
    :return: None
    """
    doc = load_payload(FIXTURES / "stat_eclearing_like.json")
    with caplog.at_level(logging.INFO, logger="etl.afir.parser.parse_static"):
        points_df, tariffs_df = parse_static(doc, offer_id="offer-eclearing")

    assert list(tariffs_df.columns) == TARIFF_COLUMNS
    assert len(points_df) == 2
    assert len(tariffs_df) == 2
    assert tariffs_df["tax_rate_assumed"].tolist() == [True, True]
    assert tariffs_df["tax_rate"].tolist() == [pytest.approx(19.0), pytest.approx(19.0)]

    by_point = tariffs_df.set_index("refill_point_idg")
    p1 = by_point.loc["e3000000-0000-4000-8000-000000000001"]
    assert p1["price_kwh"] == pytest.approx(0.595)
    assert p1["price_minute"] == pytest.approx(0.119)
    assert p1["price_session"] == pytest.approx(1.19)
    assert p1["price_kwh_raw"] == pytest.approx(0.5)
    assert p1["price_minute_raw"] == pytest.approx(0.1)
    assert p1["price_session_raw"] == pytest.approx(1.0)
    assert bool(p1["tax_rate_assumed"]) is True

    p2 = by_point.loc["e3000000-0000-4000-8000-000000000002"]
    assert p2["price_kwh"] == pytest.approx(0.476)
    assert pd.isna(p2["price_minute"])
    assert pd.isna(p2["price_session"])
    assert bool(p2["tax_rate_assumed"]) is True

    # Skipped price types are counted once per entry, summarized in one warning.
    assert tariffs_df.attrs["skipped_price_types"] == {"other": 2, "parkingFee": 1}
    skip_warnings = [
        rec for rec in caplog.records if "Skipped unsupported priceType" in rec.message
    ]
    assert len(skip_warnings) == 1
    assert "other=2" in skip_warnings[0].message
    assert "parkingFee=1" in skip_warnings[0].message


@pytest.mark.parametrize(
    ("tax_included", "tax_rate", "country", "expected_gross", "expected_assumed"),
    [
        (True, None, "DE", 0.50, False),
        (True, 19, "DE", 0.50, False),
        (None, None, "DE", 0.50, False),
        (None, 19, "DE", 0.50, False),
        (False, 19, "DE", 0.595, False),
        (False, 7, "DE", 0.535, False),
        (False, None, "DE", 0.595, True),
        (False, None, "AT", 0.60, True),
        (False, None, "ch", 0.5405, True),
        (False, None, None, 0.595, True),
    ],
)
def test_static_tax_combinations_and_country_lookup(
    tax_included, tax_rate, country, expected_gross, expected_assumed
):
    """Cover ``taxIncluded`` true/false/missing, explicit ``taxRate``, and countries.

    :param tax_included: ``taxIncluded`` JSON value, or ``None`` to omit
    :param tax_rate: ``taxRate`` JSON value, or ``None`` to omit
    :param country: station ``countryCode``, or ``None`` to omit
    :param expected_gross: expected gross kWh price
    :param expected_assumed: expected ``tax_rate_assumed`` boolean
    :return: None
    """
    price: dict[str, Any] = {"priceType": {"value": "pricePerKWh"}, "value": 0.50}
    if tax_included is not None:
        price["taxIncluded"] = tax_included
    if tax_rate is not None:
        price["taxRate"] = tax_rate

    station_extra = None
    if country is not None:
        station_extra = {
            "locationReference": {
                "locPointLocation": {
                    "locLocationExtensionG": {
                        "FacilityLocation": {"address": {"countryCode": country}}
                    }
                }
            }
        }
    doc = _wrap_point(
        {
            "idG": "DE*TST*E1",
            "electricEnergy": [
                {
                    "energyRate": [
                        {
                            "idG": "r1",
                            "ratePolicy": {"value": "adHoc"},
                            "applicableCurrency": ["EUR"],
                            "energyPrice": [price],
                        }
                    ]
                }
            ],
        },
        station_extra=station_extra,
    )

    _, tariffs_df = parse_static(doc, offer_id="offer-tax-matrix")
    row = tariffs_df.iloc[0]
    assert row["price_kwh"] == pytest.approx(expected_gross)
    assert bool(row["tax_rate_assumed"]) is expected_assumed
    assert tariffs_df.attrs["skipped_price_types"] == {}


def test_static_site_country_fallback_and_multiwindow_skipped_counted_once():
    """Fall back to site ``countryCode`` and count multi-window skipped types once.

    :return: None
    """
    doc = _wrap_point(
        {
            "idG": "AT*TST*E1",
            "electricEnergy": [
                {
                    "energyRate": [
                        {
                            "idG": "r1",
                            "ratePolicy": {"value": "adHoc"},
                            "applicableCurrency": ["EUR"],
                            "energyPrice": [
                                {
                                    "priceType": {"value": "pricePerKWh"},
                                    "value": 0.50,
                                    "taxIncluded": False,
                                },
                                {
                                    "priceType": {"value": "other"},
                                    "value": 1.0,
                                    "overallPeriod": {
                                        "validPeriod": [
                                            {
                                                "recurringTimePeriodOfDay": [
                                                    {
                                                        "startTimeOfPeriod": "00:00:00",
                                                        "endTimeOfPeriod": "06:00:00",
                                                    },
                                                    {
                                                        "startTimeOfPeriod": "06:00:00",
                                                        "endTimeOfPeriod": "24:00:00",
                                                    },
                                                ]
                                            }
                                        ]
                                    },
                                },
                                {"value": 2.0},
                            ],
                        }
                    ]
                }
            ],
        }
    )
    site = doc["payload"]["aegiEnergyInfrastructureTablePublication"][
        "energyInfrastructureTable"
    ][0]["energyInfrastructureSite"][0]
    site["locationReference"] = {
        "locAreaLocation": {
            "locLocationExtensionG": {
                "FacilityLocation": {"address": {"countryCode": "AT"}}
            }
        }
    }

    _, tariffs_df = parse_static(doc, offer_id="offer-site-at")
    row = tariffs_df.iloc[0]
    assert row["price_kwh"] == pytest.approx(0.60)
    assert row["tax_rate"] == pytest.approx(20.0)
    assert bool(row["tax_rate_assumed"]) is True
    assert tariffs_df.attrs["skipped_price_types"] == {"missing": 1, "other": 1}
