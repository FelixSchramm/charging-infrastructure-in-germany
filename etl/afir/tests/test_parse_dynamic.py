"""Tests for the dynamic DATEX II v3 parser (etl/afir/parser/parse_dynamic.py)."""

from __future__ import annotations

import copy
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from etl.afir.collector.client import FetchResult
from etl.afir.collector.config import Subscription
from etl.afir.collector.raw import append_raw, iter_raw
from etl.afir.parser import parse_dynamic as parse_dynamic_mod
from etl.afir.parser.parse_dynamic import STATUS_COLUMNS, load_payload, parse_dynamic

FIXTURES = Path(__file__).parent / "fixtures"
FETCHED_AT = datetime(2026, 12, 1, 0, 5, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _reset_dynamic_log_caches():
    """Clear dynamic parser one-time log caches around every test.

    :return: None
    """
    parse_dynamic_mod._reset_log_caches()
    yield
    parse_dynamic_mod._reset_log_caches()


def _wrap_status(
    point_status: dict[str, Any],
    *,
    protocol: str | None = "deltaPull",
    publication_time: str | None = "2026-11-30T23:30:00+01:00",
    station_last_updated: str | None = "2026-11-30T23:25:00+01:00",
    wrapper_key: str = "aegiElectricChargingPointStatus",
) -> dict[str, Any]:
    """Build a minimal dynamic DATEX II payload around one charging-point status.

    :param point_status: charging point status dict
    :param protocol: ``codedExchangeProtocol.value``, or ``None`` to omit
    :param publication_time: ``publicationTime`` string, or ``None`` to omit
    :param station_last_updated: station ``lastUpdated`` string, or ``None`` to omit
    :param wrapper_key: key wrapping the point status dict
    :return: minimal dynamic DATEX II payload dict
    """
    station: dict[str, Any] = {
        "reference": {"idG": "st-1", "versionG": "1"},
        "refillPointStatus": [{wrapper_key: point_status}],
    }
    if station_last_updated is not None:
        station["lastUpdated"] = station_last_updated

    publication: dict[str, Any] = {
        "energyInfrastructureSiteStatus": [
            {
                "reference": {"idG": "site-1", "versionG": "1"},
                "energyInfrastructureStationStatus": [station],
            }
        ]
    }
    if publication_time is not None:
        publication["publicationTime"] = publication_time

    mc: dict[str, Any] = {
        "payload": [
            {
                "modelBaseVersionG": "3",
                "profileVersionG": "01-00-00",
                "aegiEnergyInfrastructureStatusPublication": publication,
            }
        ]
    }
    if protocol is not None:
        mc["exchangeInformation"] = {
            "exchangeContext": {
                "codedExchangeProtocol": {"value": protocol},
            }
        }
    return {"messageContainer": mc}


# ---------------------------------------------------------------------------
# Fixtures: dyn_snapshot.json, dyn_snapshot.json.gz, dyn_sequence/*
# ---------------------------------------------------------------------------


def test_parse_dynamic_snapshot_fixture(caplog):
    """Parse ``dyn_snapshot.json`` including price update and ignoring planned status.

    :param caplog: pytest log capture fixture
    :return: None
    """
    doc = load_payload(FIXTURES / "dyn_snapshot.json")
    with caplog.at_level(logging.INFO, logger="etl.afir.parser.parse_dynamic"):
        df, info = parse_dynamic(doc, offer_id="offer-dyn", fetched_at=FETCHED_AT)

    assert list(df.columns) == STATUS_COLUMNS
    assert "evse_id" not in df.columns
    assert len(df) == 4
    assert info["exchange_kind"] == "snapshot"
    assert info["without_message_container"] is False
    assert info["publication_time"] == pd.Timestamp("2026-11-30T22:30:00Z")
    assert info["table_references"] == ("a0000000-0000-4000-8000-000000000001",)
    assert "modelBaseVersionG=3" in caplog.text
    assert "profileVersionG=01-00-00" in caplog.text

    by_id = df.set_index("refill_point_idg")
    assert set(df["offer_id"]) == {"offer-dyn"}

    # Point 1: available, no price update.
    p1 = by_id.loc["a3000000-0000-4000-8000-000000000001"]
    assert p1["refill_point_version"] == "1"
    assert p1["raw_status"] == "available"
    assert p1["observed_at"] == pd.Timestamp("2026-11-30T22:10:00Z")
    assert p1["energy_rate_idg"] is None
    assert pd.isna(p1["price_kwh"])
    assert pd.isna(p1["price_minute"])
    assert pd.isna(p1["price_session"])
    assert p1["currency"] is None

    # Point 2: charging (plannedRefillPointStatus=reserved must be ignored) + price.
    p2 = by_id.loc["a3000000-0000-4000-8000-000000000002"]
    assert p2["raw_status"] == "charging"
    assert p2["observed_at"] == pd.Timestamp("2026-11-30T22:20:00Z")
    assert p2["energy_rate_idg"] == "a4000000-0000-4000-8000-000000000002"
    assert p2["price_kwh"] == pytest.approx(0.57)
    assert pd.isna(p2["price_minute"])
    assert pd.isna(p2["price_session"])
    assert p2["currency"] is None

    # Point 3 & 4: outOfOrder and unknown, without prices.
    assert by_id.loc["a3000000-0000-4000-8000-000000000003", "raw_status"] == (
        "outOfOrder"
    )
    assert by_id.loc["a3000000-0000-4000-8000-000000000004", "raw_status"] == "unknown"


def test_parse_dynamic_snapshot_gzip_matches_plain():
    """Parse ``dyn_snapshot.json.gz`` via ``load_payload`` and verify equality.

    :return: None
    """
    plain_df, plain_info = parse_dynamic(
        load_payload(FIXTURES / "dyn_snapshot.json"),
        offer_id="offer-dyn",
        fetched_at=FETCHED_AT,
    )
    gz_df, gz_info = parse_dynamic(
        load_payload(FIXTURES / "dyn_snapshot.json.gz"),
        offer_id="offer-dyn",
        fetched_at=FETCHED_AT,
    )
    pd.testing.assert_frame_equal(gz_df, plain_df)
    assert gz_info == plain_info


def test_parse_dynamic_sequence_deltas():
    """Parse ``dyn_sequence/`` deltas including price-only and midnight UTC conversion.

    :return: None
    """
    # 01_delta.json: 2 changed points
    df1, info1 = parse_dynamic(
        load_payload(FIXTURES / "dyn_sequence" / "01_delta.json"),
        offer_id="offer-seq",
        fetched_at=FETCHED_AT,
    )
    assert info1["exchange_kind"] == "delta"
    assert info1["publication_time"] == pd.Timestamp("2026-11-30T22:40:10Z")
    assert len(df1) == 2
    by_id1 = df1.set_index("refill_point_idg")
    assert by_id1.loc["a3000000-0000-4000-8000-000000000001", "raw_status"] == (
        "charging"
    )
    assert by_id1.loc["a3000000-0000-4000-8000-000000000001", "observed_at"] == (
        pd.Timestamp("2026-11-30T22:40:08Z")
    )
    assert by_id1.loc["a3000000-0000-4000-8000-000000000004", "raw_status"] == (
        "available"
    )
    assert by_id1.loc["a3000000-0000-4000-8000-000000000004", "observed_at"] == (
        pd.Timestamp("2026-11-30T22:40:05Z")
    )

    # 04_delta.json: price update (0.62) with unchanged point lastUpdated
    df4, info4 = parse_dynamic(
        load_payload(FIXTURES / "dyn_sequence" / "04_delta.json"),
        offer_id="offer-seq",
        fetched_at=FETCHED_AT,
    )
    assert info4["exchange_kind"] == "delta"
    assert len(df4) == 1
    row4 = df4.iloc[0]
    assert row4["refill_point_idg"] == "a3000000-0000-4000-8000-000000000002"
    assert row4["raw_status"] == "charging"
    assert row4["observed_at"] == pd.Timestamp("2026-11-30T22:20:00Z")
    assert row4["energy_rate_idg"] == "a4000000-0000-4000-8000-000000000002"
    assert row4["price_kwh"] == pytest.approx(0.62)

    # 05_delta.json: across Berlin midnight (+01:00 -> UTC)
    df5, info5 = parse_dynamic(
        load_payload(FIXTURES / "dyn_sequence" / "05_delta.json"),
        offer_id="offer-seq",
        fetched_at=FETCHED_AT,
    )
    assert info5["exchange_kind"] == "delta"
    assert info5["publication_time"] == pd.Timestamp("2026-11-30T23:00:12Z")
    by_id5 = df5.set_index("refill_point_idg")
    assert by_id5.loc["a3000000-0000-4000-8000-000000000001", "observed_at"] == (
        pd.Timestamp("2026-11-30T23:00:05Z")
    )
    assert by_id5.loc["a3000000-0000-4000-8000-000000000004", "observed_at"] == (
        pd.Timestamp("2026-11-30T22:59:58Z")
    )


# ---------------------------------------------------------------------------
# Live-variant fixtures: Tesla-like & EnBW-like
# ---------------------------------------------------------------------------


def test_parse_dynamic_tesla_and_enbw_fixtures(caplog):
    """Parse ``dyn_tesla_like.json`` and ``dyn_enbw_like.json`` live variants.

    :param caplog: pytest log capture fixture
    :return: None
    """
    tesla_doc = load_payload(FIXTURES / "dyn_tesla_like.json")
    with caplog.at_level(logging.INFO, logger="etl.afir.parser.parse_dynamic"):
        t_df, t_info = parse_dynamic(
            tesla_doc, offer_id="offer-tesla", fetched_at=FETCHED_AT
        )

    assert t_info["exchange_kind"] == "snapshot"
    assert t_info["publication_time"] == pd.Timestamp("2026-11-30T08:00:17.148Z")
    assert "modelBaseVersionG=3.6" in caplog.text
    assert "profileVersionG=01-00-00G" in caplog.text
    assert len(t_df) == 3
    t_by_id = t_df.set_index("refill_point_idg")
    assert t_by_id.loc["DE*SYT*E0P16X1", "raw_status"] == "available"
    assert t_by_id.loc["DE*SYT*E0P16X2", "raw_status"] == "occupied"
    assert t_by_id.loc["DE*SYT*E0P16X3", "raw_status"] == "unknown"
    assert t_by_id.loc["DE*SYT*E0P16X3", "observed_at"] == pd.Timestamp(
        "2026-11-30T08:00:17.148Z"
    )

    enbw_doc = load_payload(FIXTURES / "dyn_enbw_like.json")
    e_df, e_info = parse_dynamic(enbw_doc, offer_id="offer-enbw", fetched_at=FETCHED_AT)
    assert e_info["exchange_kind"] == "delta"
    assert e_info["publication_time"] == pd.Timestamp("2026-11-30T18:05:00Z")
    assert len(e_df) == 2
    e_by_id = e_df.set_index("refill_point_idg")
    assert e_by_id.loc["DE*SYE*E915110*1", "raw_status"] == "charging"
    assert e_by_id.loc["DE*SYE*E915110*1", "observed_at"] == pd.Timestamp(
        "2026-11-30T18:04:58Z"
    )
    assert e_by_id.loc["DE*SYE*E915110*2", "raw_status"] == "available"
    assert e_by_id.loc["DE*SYE*E915110*2", "observed_at"] == pd.Timestamp(
        "2026-11-30T00:06:21Z"
    )


def test_parse_dynamic_raw_storage_roundtrip(tmp_path):
    """Load and parse a dynamic package stored via ``append_raw`` and ``iter_raw``.

    :param tmp_path: pytest temporary directory
    :return: None
    """
    raw_bytes = (FIXTURES / "dyn_snapshot.json").read_bytes()
    sub = Subscription(
        offer_id="offer-dyn",
        subscription_id="202",
        kind="dyn",
        operator="Test",
    )
    result = FetchResult(
        outcome="data",
        http_status=200,
        body=raw_bytes,
        last_modified="Mon, 30 Nov 2026 22:30:00 GMT",
        etag='"etag-dyn-1"',
        content_type="application/json",
    )
    written = append_raw(tmp_path, sub, result, FETCHED_AT)
    records = list(iter_raw(written.path))
    assert len(records) == 1
    body_bytes = records[0]["body"].encode("utf-8", "surrogateescape")
    fetched_at = pd.Timestamp(records[0]["fetched_at"])
    df, info = parse_dynamic(
        load_payload(body_bytes), offer_id="offer-dyn", fetched_at=fetched_at
    )
    assert len(df) == 4
    assert info["exchange_kind"] == "snapshot"
    assert info["fetched_at"] == fetched_at


# ---------------------------------------------------------------------------
# Timestamp fallback chain
# ---------------------------------------------------------------------------


def test_observed_at_fallback_chain(caplog):
    """Fall back point -> station -> publicationTime -> fetched_at (UTC).

    :param caplog: pytest log capture fixture
    :return: None
    """
    fetched_plus2 = datetime(2026, 12, 1, 2, 0, 0, tzinfo=timezone(timedelta(hours=2)))
    point_base = {
        "reference": {"idG": "rp-1", "versionG": "1"},
        "status": {"value": "available"},
    }

    # 1. Missing point.lastUpdated -> falls back to station.lastUpdated
    doc_station = _wrap_status(
        copy.deepcopy(point_base),
        station_last_updated="2026-11-30T23:25:00+01:00",
        publication_time="2026-11-30T23:30:00+01:00",
    )
    df, _ = parse_dynamic(doc_station, offer_id="o1", fetched_at=fetched_plus2)
    assert df.iloc[0]["observed_at"] == pd.Timestamp("2026-11-30T22:25:00Z")

    # 2. Missing point & station lastUpdated -> falls back to publicationTime
    doc_pub = _wrap_status(
        copy.deepcopy(point_base),
        station_last_updated=None,
        publication_time="2026-11-30T23:30:00+01:00",
    )
    df, _ = parse_dynamic(doc_pub, offer_id="o1", fetched_at=fetched_plus2)
    assert df.iloc[0]["observed_at"] == pd.Timestamp("2026-11-30T22:30:00Z")

    # 3. Missing point, station, and publicationTime -> falls back to fetched_at (UTC)
    doc_fetched = _wrap_status(
        copy.deepcopy(point_base),
        station_last_updated=None,
        publication_time=None,
    )
    df, info = parse_dynamic(doc_fetched, offer_id="o1", fetched_at=fetched_plus2)
    assert info["publication_time"] is None
    assert df.iloc[0]["observed_at"] == pd.Timestamp("2026-12-01T00:00:00Z")

    # 4. Invalid point.lastUpdated -> warns and falls back to station.lastUpdated
    bad_point = {**point_base, "lastUpdated": "not-a-timestamp"}
    doc_bad_ts = _wrap_status(
        bad_point,
        station_last_updated="2026-11-30T23:25:00+01:00",
    )
    with caplog.at_level(logging.WARNING, logger="etl.afir.parser.parse_dynamic"):
        df, _ = parse_dynamic(doc_bad_ts, offer_id="o1", fetched_at=fetched_plus2)
    assert "Invalid ISO-8601 timestamp" in caplog.text
    assert df.iloc[0]["observed_at"] == pd.Timestamp("2026-11-30T22:25:00Z")


# ---------------------------------------------------------------------------
# codedExchangeProtocol & extendedG status
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("protocol", "expected_kind"),
    [
        ("snapshotPull", "snapshot"),
        ("snapshotPush", "snapshot"),
        ("deltaPull", "delta"),
        ("deltaPush", "delta"),
    ],
)
def test_exchange_protocol_known_values(protocol, expected_kind, caplog):
    """Recognize snapshot/delta pull and push protocols without warnings.

    :param protocol: ``codedExchangeProtocol.value``
    :param expected_kind: expected ``exchange_kind``
    :param caplog: pytest log capture fixture
    :return: None
    """
    doc = _wrap_status(
        {"reference": {"idG": "rp-1"}, "status": {"value": "available"}},
        protocol=protocol,
    )
    with caplog.at_level(logging.WARNING, logger="etl.afir.parser.parse_dynamic"):
        _, info = parse_dynamic(doc, offer_id="o1", fetched_at=FETCHED_AT)
    assert info["exchange_kind"] == expected_kind
    assert caplog.text == ""


def test_exchange_protocol_unknown_and_missing_warns(caplog):
    """Unknown or missing ``codedExchangeProtocol`` yields ``'unknown'`` with warning.

    :param caplog: pytest log capture fixture
    :return: None
    """
    doc_unknown = _wrap_status(
        {"reference": {"idG": "rp-1"}, "status": {"value": "available"}},
        protocol="simpleCis",
    )
    with caplog.at_level(logging.WARNING, logger="etl.afir.parser.parse_dynamic"):
        _, info = parse_dynamic(doc_unknown, offer_id="o1", fetched_at=FETCHED_AT)
    assert info["exchange_kind"] == "unknown"
    assert info["without_message_container"] is False
    assert "codedExchangeProtocol='simpleCis'" in caplog.text

    caplog.clear()
    doc_missing = _wrap_status(
        {"reference": {"idG": "rp-1"}, "status": {"value": "available"}},
        protocol=None,
    )
    with caplog.at_level(logging.WARNING, logger="etl.afir.parser.parse_dynamic"):
        _, info_missing = parse_dynamic(
            doc_missing, offer_id="o1", fetched_at=FETCHED_AT
        )
    assert info_missing["exchange_kind"] == "unknown"
    assert info_missing["without_message_container"] is False
    assert "codedExchangeProtocol=None" in caplog.text


def test_parse_dynamic_without_message_container_treated_as_snapshot(caplog):
    """Treat status packages without ``messageContainer`` as snapshots (log once).

    :param caplog: pytest log capture fixture
    :return: None
    """
    doc = load_payload(FIXTURES / "dyn_gpjoule_like.json")
    with caplog.at_level(logging.INFO, logger="etl.afir.parser.parse_dynamic"):
        df1, info1 = parse_dynamic(doc, offer_id="offer-gp", fetched_at=FETCHED_AT)
        df2, info2 = parse_dynamic(doc, offer_id="offer-gp", fetched_at=FETCHED_AT)
        _, info_other = parse_dynamic(
            doc, offer_id="offer-other", fetched_at=FETCHED_AT
        )

    assert len(df1) == 4
    pd.testing.assert_frame_equal(df1, df2)
    assert info1["exchange_kind"] == "snapshot"
    assert info1["without_message_container"] is True
    assert info2["exchange_kind"] == "snapshot"
    assert info2["without_message_container"] is True
    assert info_other["exchange_kind"] == "snapshot"
    assert info_other["without_message_container"] is True
    assert info1["publication_time"] == pd.Timestamp("2026-11-30T22:30:00Z")
    assert info1["table_references"] == ("a0000000-0000-4000-8000-000000000001",)

    warnings = [rec for rec in caplog.records if rec.levelno >= logging.WARNING]
    assert warnings == []
    notices = [
        rec.getMessage()
        for rec in caplog.records
        if "without messageContainer" in rec.getMessage()
    ]
    assert len(notices) == 2
    assert "offer_id=offer-gp" in notices[0]
    assert "offer_id=offer-other" in notices[1]

    by_id = df1.set_index("refill_point_idg")
    assert by_id.loc["a3000000-0000-4000-8000-000000000001", "raw_status"] == (
        "available"
    )
    assert by_id.loc["a3000000-0000-4000-8000-000000000002", "raw_status"] == (
        "charging"
    )
    assert by_id.loc["a3000000-0000-4000-8000-000000000003", "raw_status"] == (
        "outOfOrder"
    )
    assert by_id.loc["a3000000-0000-4000-8000-000000000004", "raw_status"] == (
        "available"
    )


def test_extended_status_value():
    """Extract ``extendedValueG`` when ``status.value == 'extendedG'``.

    :return: None
    """
    doc = _wrap_status(
        {
            "reference": {"idG": "rp-ext", "versionG": "2"},
            "status": {"value": "extendedG", "extendedValueG": "inMaintenance"},
        }
    )
    df, _ = parse_dynamic(doc, offer_id="o1", fetched_at=FETCHED_AT)
    assert df.iloc[0]["raw_status"] == "inMaintenance"
    assert df.iloc[0]["refill_point_version"] == "2"


# ---------------------------------------------------------------------------
# energyRateUpdate branches
# ---------------------------------------------------------------------------


def test_energy_rate_update_all_price_types_and_net_conversion(caplog):
    """Parse kWh, minute, session, net->gross, free, multiple updates, and unknown type.

    :param caplog: pytest log capture fixture
    :return: None
    """
    point = {
        "reference": {"idG": "rp-prices", "versionG": "1"},
        "status": {"value": "available"},
        "energyRateUpdate": [
            {
                "energyRateReference": {"idG": "rate-net"},
                "applicableCurrency": ["EUR"],
                "energyPrice": [
                    {
                        "priceType": {"value": "pricePerKWh"},
                        "value": 0.66386555,
                        "taxIncluded": False,
                        "taxRate": 19,
                    },
                    {
                        "priceType": {"value": "pricePerMinute"},
                        "value": 0.20168067,
                        "taxIncluded": False,
                        "taxRate": 19,
                    },
                    {
                        "priceType": {"value": "basePrice"},
                        "value": 1.0,
                        "taxIncluded": True,
                    },
                    {
                        "priceType": {"value": "parkingFee"},
                        "value": 2.0,
                    },
                ],
            },
            {
                "energyRateReference": {"idG": "rate-free"},
                "currency": "EUR",
                "energyPrice": [{"priceType": {"value": "free"}}],
            },
            {
                "energyRateReference": {"idG": "rate-notax"},
                "applicableCurrency": ["EUR"],
                "energyPrice": [
                    {
                        "priceType": {"value": "flatRate"},
                        "value": 3.0,
                        "taxIncluded": False,
                    }
                ],
            },
        ],
    }
    doc = _wrap_status(point)
    with caplog.at_level(logging.INFO, logger="etl.afir.parser"):
        df, info = parse_dynamic(doc, offer_id="o-price", fetched_at=FETCHED_AT)

    assert "Ignoring unsupported priceType='parkingFee'" in caplog.text
    assert "Assumed default DE VAT rate" in caplog.text
    assert info["skipped_price_types"] == {"parkingFee": 1}
    assert len(df) == 3

    by_rate = df.set_index("energy_rate_idg")
    r_net = by_rate.loc["rate-net"]
    assert r_net["price_kwh"] == pytest.approx(0.79)
    assert r_net["price_minute"] == pytest.approx(0.24)
    assert r_net["price_session"] == pytest.approx(1.0)
    assert r_net["currency"] == "EUR"
    assert bool(r_net["tax_rate_assumed"]) is False

    r_free = by_rate.loc["rate-free"]
    assert r_free["price_kwh"] == 0.0
    assert r_free["price_minute"] == 0.0
    assert r_free["price_session"] == 0.0
    assert r_free["currency"] == "EUR"
    assert bool(r_free["tax_rate_assumed"]) is False

    r_notax = by_rate.loc["rate-notax"]
    assert r_notax["price_session"] == pytest.approx(3.57)
    assert r_notax["currency"] == "EUR"
    assert bool(r_notax["tax_rate_assumed"]) is True


@pytest.mark.parametrize(
    ("tax_included", "tax_rate", "expected_gross", "expected_assumed"),
    [
        (True, None, 0.50, False),
        (True, 19, 0.50, False),
        (None, None, 0.50, False),
        (None, 19, 0.50, False),
        (False, 19, 0.595, False),
        (False, 7, 0.535, False),
        (False, None, 0.595, True),
    ],
)
def test_dynamic_tax_combinations_and_skipped_price_counts(
    tax_included, tax_rate, expected_gross, expected_assumed
):
    """Cover dynamic ``taxIncluded`` true/false/missing, ``taxRate``, and skipped types.

    :param tax_included: ``taxIncluded`` JSON value, or ``None`` to omit
    :param tax_rate: ``taxRate`` JSON value, or ``None`` to omit
    :param expected_gross: expected gross kWh price
    :param expected_assumed: expected ``tax_rate_assumed`` boolean
    :return: None
    """
    price: dict[str, Any] = {"priceType": {"value": "pricePerKWh"}, "value": 0.50}
    if tax_included is not None:
        price["taxIncluded"] = tax_included
    if tax_rate is not None:
        price["taxRate"] = tax_rate

    point = {
        "reference": {"idG": "rp-1", "versionG": "1"},
        "status": {"value": "available"},
        "energyRateUpdate": [
            {
                "energyRateReference": {"idG": "rate-1"},
                "applicableCurrency": ["EUR"],
                "energyPrice": [
                    price,
                    {"priceType": {"value": "other"}, "value": 0.25},
                    {"priceType": {"value": "other"}, "value": 0.30},
                    {"value": 1.0},
                ],
            }
        ],
    }
    df, info = parse_dynamic(
        _wrap_status(point), offer_id="o-matrix", fetched_at=FETCHED_AT
    )
    row = df.iloc[0]
    assert row["price_kwh"] == pytest.approx(expected_gross)
    assert bool(row["tax_rate_assumed"]) is expected_assumed
    assert info["skipped_price_types"] == {"missing": 1, "other": 2}


# ---------------------------------------------------------------------------
# Missing fields, empty/wrong roots, and input validation
# ---------------------------------------------------------------------------


def test_missing_optional_fields_never_raise_keyerror():
    """Handle completely sparse charging-point status dicts without ``KeyError``.

    :return: None
    """
    doc = _wrap_status({}, station_last_updated=None, publication_time=None)
    df, info = parse_dynamic(doc, offer_id="o-sparse", fetched_at=FETCHED_AT)
    assert len(df) == 1
    row = df.iloc[0]
    assert row["offer_id"] == "o-sparse"
    assert row["refill_point_idg"] is None
    assert row["refill_point_version"] is None
    assert row["raw_status"] is None
    assert row["observed_at"] == pd.Timestamp(FETCHED_AT)
    assert row["energy_rate_idg"] is None
    assert pd.isna(row["price_kwh"])
    assert pd.isna(row["price_minute"])
    assert pd.isna(row["price_session"])
    assert row["currency"] is None
    assert info["publication_time"] is None


def test_empty_or_static_payload_returns_empty_df_with_schema(caplog):
    """Return an empty schema-valid DataFrame and warn when no dynamic root exists.

    :param caplog: pytest log capture fixture
    :return: None
    """
    with caplog.at_level(logging.WARNING, logger="etl.afir.parser.parse_dynamic"):
        df_empty, info_empty = parse_dynamic(
            {}, offer_id="o-empty", fetched_at=FETCHED_AT
        )
    assert "No dynamic payload root" in caplog.text
    assert df_empty.empty
    assert list(df_empty.columns) == STATUS_COLUMNS
    assert df_empty["price_kwh"].dtype == "float64"
    assert str(df_empty["observed_at"].dtype) == "datetime64[ns, UTC]"
    assert info_empty["exchange_kind"] == "unknown"
    assert info_empty["without_message_container"] is False
    assert info_empty["publication_time"] is None
    assert info_empty["fetched_at"] == FETCHED_AT

    caplog.clear()
    stat_doc = load_payload(FIXTURES / "stat_small.json")
    with caplog.at_level(logging.WARNING, logger="etl.afir.parser.parse_dynamic"):
        df_stat, info_stat = parse_dynamic(
            stat_doc, offer_id="o-stat", fetched_at=FETCHED_AT
        )
    assert "No dynamic payload root" in caplog.text
    assert df_stat.empty
    assert list(df_stat.columns) == STATUS_COLUMNS
    assert info_stat["exchange_kind"] == "unknown"
    assert info_stat["without_message_container"] is False


def test_input_validation_errors():
    """Reject non-dict payloads, non-datetime fetched_at, and naive fetched_at.

    :return: None
    """
    with pytest.raises(TypeError):
        parse_dynamic("not-a-dict", offer_id="o1", fetched_at=FETCHED_AT)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        parse_dynamic({}, offer_id="o1", fetched_at="2026-12-01T00:00:00Z")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        parse_dynamic({}, offer_id="o1", fetched_at=datetime(2026, 12, 1, 0, 0, 0))


def test_empty_sites_unknown_wrapper_and_fallback_shapes(caplog):
    """Cover empty site lists, unknown point wrappers, and fallback input shapes.

    :param caplog: pytest log capture fixture
    :return: None
    """
    # 1. Valid dynamic root with empty site status list preserves package_info.
    doc_empty_sites = {
        "messageContainer": {
            "exchangeInformation": {
                "exchangeContext": {"codedExchangeProtocol": {"value": "deltaPush"}}
            },
            "payload": [
                {
                    "aegiEnergyInfrastructureStatusPublication": {
                        "publicationTime": "2026-11-30T23:30:00+01:00",
                        "energyInfrastructureSiteStatus": [],
                    }
                }
            ],
        }
    }
    df_empty, info_empty = parse_dynamic(
        doc_empty_sites, offer_id="o-empty-sites", fetched_at=FETCHED_AT
    )
    assert df_empty.empty
    assert list(df_empty.columns) == STATUS_COLUMNS
    assert df_empty["price_kwh"].dtype == "float64"
    assert str(df_empty["observed_at"].dtype) == "datetime64[ns, UTC]"
    assert info_empty["exchange_kind"] == "delta"
    assert info_empty["publication_time"] == pd.Timestamp("2026-11-30T22:30:00Z")

    # 2. Unrecognized refillPointStatus wrapper is skipped while valid sibling parses.
    doc_mixed_wrappers = _wrap_status(
        {"reference": {"idG": "rp-valid"}, "status": {"value": "available"}}
    )
    doc_mixed_wrappers["messageContainer"]["payload"][0][
        "aegiEnergyInfrastructureStatusPublication"
    ]["energyInfrastructureSiteStatus"][0]["energyInfrastructureStationStatus"][0][
        "refillPointStatus"
    ].insert(
        0, {"otherRefillPointStatus": {"reference": {"idG": "rp-skip"}}}
    )
    df_mixed, _ = parse_dynamic(
        doc_mixed_wrappers, offer_id="o-wrap", fetched_at=FETCHED_AT
    )
    assert list(df_mixed["refill_point_idg"]) == ["rp-valid"]

    # 3. Top-level payload wrapper + energyRateUpdate direct idG and currency list.
    doc_top_payload = {
        "payload": {
            "aegiEnergyInfrastructureStatusPublication": {
                "publicationTime": "2026-11-30T22:00:00Z",
                "energyInfrastructureSiteStatus": [
                    {
                        "energyInfrastructureStationStatus": [
                            {
                                "refillPointStatus": [
                                    {
                                        "aegiElectricChargingPointStatus": {
                                            "reference": {"idG": "rp-top"},
                                            "status": {"value": "available"},
                                            "energyRateUpdate": [
                                                {
                                                    "idG": "rate-direct",
                                                    "currency": ["EUR", "CHF"],
                                                    "energyPrice": [
                                                        {
                                                            "priceType": {
                                                                "value": "pricePerKWh"
                                                            },
                                                            "value": 0.5,
                                                        }
                                                    ],
                                                }
                                            ],
                                        }
                                    }
                                ]
                            }
                        ]
                    }
                ],
            }
        }
    }
    with caplog.at_level(logging.WARNING, logger="etl.afir.parser"):
        df_top, info_top = parse_dynamic(
            doc_top_payload, offer_id="o-top", fetched_at=FETCHED_AT
        )
    assert info_top["exchange_kind"] == "snapshot"
    assert info_top["without_message_container"] is True
    assert "Multiple currencies" in caplog.text
    assert len(df_top) == 1
    row = df_top.iloc[0]
    assert row["energy_rate_idg"] == "rate-direct"
    assert row["currency"] == "EUR"
    assert row["price_kwh"] == pytest.approx(0.5)


def test_portal_test_request_yields_no_rows_and_no_warning(caplog):
    payload = load_payload(FIXTURES / "push_test_request.json")
    fetched_at = datetime(2026, 12, 9, 9, 0, tzinfo=timezone.utc)

    with caplog.at_level(logging.INFO):
        df, info = parse_dynamic(payload, "offer-test", fetched_at)

    assert df.empty
    assert list(df.columns) == STATUS_COLUMNS
    assert info["test_request"] is True
    assert info["exchange_kind"] == "unknown"
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert "Skipping Mobilithek test request" in caplog.text


def test_regular_packages_are_not_flagged_as_test_request():
    payload = load_payload(FIXTURES / "dyn_snapshot.json")
    _, info = parse_dynamic(
        payload, "offer-a", datetime(2026, 12, 9, tzinfo=timezone.utc)
    )
    assert info["test_request"] is False
