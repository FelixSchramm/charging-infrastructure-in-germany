"""Exercise event reconstruction with synthetic DATEX II packages."""

import copy
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from etl.afir.collector.client import FetchResult
from etl.afir.collector.config import Subscription
from etl.afir.collector.raw import append_raw, iter_raw
from etl.afir.coverage import day_bounds_utc, gaps
from etl.afir.events import EVENT_COLUMNS, STATE_COLUMNS, build_events
from etl.afir.parser.parse_dynamic import parse_dynamic
from etl.afir.parser.parse_static import load_payload, parse_static

FIXTURES = Path(__file__).parent / "fixtures"
OFFER = "dynamic"
FETCHED_AT = datetime(2026, 12, 1, tzinfo=timezone.utc)
POINT_1 = "a3000000-0000-4000-8000-000000000001"
POINT_2 = "a3000000-0000-4000-8000-000000000002"
POINT_3 = "a3000000-0000-4000-8000-000000000003"
POINT_4 = "a3000000-0000-4000-8000-000000000004"


@pytest.fixture
def master_data():
    """Return the static fixtures under a separate offer ID."""
    return parse_static(load_payload(FIXTURES / "stat_small.json"), "static")


@pytest.fixture
def sequence():
    """Parse the dynamic fixtures in their numbered arrival order."""
    paths = sorted((FIXTURES / "dyn_sequence").glob("*.json"))
    packages = []
    for path in paths:
        doc = load_payload(path)
        exchange = doc["messageContainer"]["exchangeInformation"]
        fetched_at = pd.Timestamp(
            exchange["dynamicInformation"]["messageGenerationTimestamp"]
        ) + pd.Timedelta(seconds=1)
        packages.append(parse_dynamic(doc, OFFER, fetched_at))
    return packages


def _reset_at(gap_start: pd.Timestamp) -> pd.DataFrame:
    """Return a cursor-reset marker for the fixture's dynamic offer.

    :param gap_start: UTC time of the reset
    :return: gap table with one cursor reset
    """
    return pd.DataFrame(
        [{"offer_id": OFFER, "gap_start": gap_start, "gap_end": gap_start}]
    )


def test_snapshot_seeds_the_state_and_applies_price_override(master_data, sequence):
    """A first snapshot links points, loads the tariffs, and validates each point."""
    events, carry = build_events(sequence[:1], *master_data, None)

    assert list(events.columns) == EVENT_COLUMNS
    assert list(carry.columns) == STATE_COLUMNS
    assert str(events["ts"].dtype) == str(carry["ts"].dtype) == "datetime64[ns, UTC]"
    assert events["source"].tolist() == ["snapshot"] * 4
    assert events["status_class"].tolist() == [
        "available",
        "occupied",
        "out_of_order",
        "unknown",
    ]
    assert events["price_kwh"].tolist() == [0.45, 0.57, 0.59, 0.49]
    assert events["currency"].tolist() == ["EUR"] * 4
    assert events.iloc[2]["refill_point_idg"] == POINT_3
    assert events.iloc[2]["evse_id"] is None
    assert events.iloc[0]["evse_id"] == "DE*SYA*E1001*1"
    assert carry["valid"].tolist() == [True] * 4


def test_delta_updates_only_reported_points_and_carries_state(master_data, sequence):
    """The output is directly reusable when the next day starts with a delta."""
    _, carry_in = build_events(sequence[:1], *master_data, None)
    events, carry_out = build_events(sequence[1:2], *master_data, carry_in)

    assert events["refill_point_idg"].tolist() == [POINT_1, POINT_4]
    assert events["status_class"].tolist() == ["occupied", "available"]
    assert events["ts"].iloc[0] == pd.Timestamp("2026-11-30 22:40:08Z")
    assert carry_out["valid"].all()
    untouched = [POINT_2, POINT_3]
    pd.testing.assert_frame_equal(
        carry_out.set_index("refill_point_idg").loc[untouched],
        carry_in.set_index("refill_point_idg").loc[untouched],
    )


def test_duplicate_packages_cannot_undo_newer_updates(master_data, sequence):
    """Repeated snapshots and deltas yield the same result as a single pass."""
    packages = [*sequence[:4], sequence[2], sequence[3], sequence[0]]
    actual = build_events(iter(packages), *master_data, None)
    expected = build_events(sequence[:4], *master_data, None)

    for actual_frame, expected_frame in zip(actual, expected, strict=True):
        pd.testing.assert_frame_equal(actual_frame, expected_frame)
    fourth_point = actual[0].query("refill_point_idg == @POINT_4")
    assert fourth_point["status_class"].tolist() == [
        "unknown",
        "available",
        "occupied",
        "available",
    ]


@pytest.mark.parametrize("split_days", [False, True])
@pytest.mark.parametrize("provider_timestamps", [False, True])
def test_repeated_payload_cannot_undo_a_newer_delta(
    master_data, sequence, tmp_path, split_days, provider_timestamps
):
    """Replays preserve the newer status even with a different receipt time."""
    doc = load_payload(FIXTURES / "dyn_sequence" / "02_delta.json")
    if not provider_timestamps:
        publication = doc["messageContainer"]["payload"][0][
            "aegiEnergyInfrastructureStatusPublication"
        ]
        site = publication["energyInfrastructureSiteStatus"][0]
        station = site["energyInfrastructureStationStatus"][0]
        point = station["refillPointStatus"][0]["aegiElectricChargingPointStatus"]
        publication.pop("publicationTime")
        station.pop("lastUpdated")
        point.pop("lastUpdated")

    first = parse_dynamic(doc, OFFER, pd.Timestamp("2026-11-30 22:44:21Z"))
    packages = [sequence[0], first, sequence[3]]
    day_start, _ = day_bounds_utc("2026-12-01")
    replay_at = (
        day_start + pd.Timedelta(minutes=2)
        if split_days
        else pd.Timestamp("2026-11-30 22:45:00Z")
    )
    replay = parse_dynamic(doc, OFFER, replay_at)
    expected_events, expected_carry = build_events(packages, *master_data, None)

    if split_days:
        state_path = tmp_path / "carry.parquet"
        expected_carry.to_parquet(state_path)
        events, carry = build_events(
            [replay], *master_data, pd.read_parquet(state_path)
        )
        assert events.empty
    else:
        events, carry = build_events([*packages, replay], *master_data, None)
        pd.testing.assert_frame_equal(events, expected_events)
    pd.testing.assert_frame_equal(carry, expected_carry)
    assert carry.set_index("refill_point_idg").loc[POINT_4, "raw_status"] == "available"


def test_replay_history_is_limited_to_the_previous_run(master_data, sequence):
    """Gap-free days carry only their own hashes, so the carry stays bounded."""
    _, carry = build_events(sequence[:1], *master_data, None)
    _, carry = build_events(sequence[1:2], *master_data, carry)
    _, carry = build_events(sequence[2:3], *master_data, carry)

    hashes = carry.attrs["afir_events"]["payload_hashes"][OFFER]
    assert hashes == [sequence[2][1]["payload_hash"]]


def test_timestamps_do_not_reorder_packages(master_data, sequence):
    """Even decreasing observed and publication times leave raw order intact."""
    earlier_rows, earlier_meta = sequence[2]
    earlier = (
        earlier_rows,
        dict(earlier_meta, publication_time=pd.Timestamp("2026-11-30 22:44:01Z")),
    )
    events, carry = build_events(
        [sequence[0], sequence[3], earlier], *master_data, None
    )

    assert events["raw_status"].tolist()[-2:] == ["available", "charging"]
    assert events["ts"].iloc[-2] > events["ts"].iloc[-1]
    assert carry.set_index("refill_point_idg").loc[POINT_4, "raw_status"] == "charging"


@pytest.mark.parametrize("has_publication_time", [True, False])
def test_price_only_uses_publication_time(master_data, sequence, has_publication_time):
    """A price change can follow a status observation without revising its time."""
    _, carry = build_events(sequence[:1], *master_data, None)
    rows, info = sequence[4]
    publication_time = info["publication_time"] if has_publication_time else None
    events, _ = build_events(
        [(rows, dict(info, publication_time=publication_time))], *master_data, carry
    )

    assert events["refill_point_idg"].tolist() == [POINT_2]
    assert events["raw_status"].tolist() == ["charging"]
    assert events["price_kwh"].tolist() == [0.62]
    assert events["ts"].iloc[0] == (publication_time or rows["observed_at"].iloc[0])


def test_only_the_selected_tariff_changes_prices(master_data, sequence):
    """Coalesce sparse updates to the matching tariff and retain known fields."""
    sites, rates = master_data
    other_tariff = rates.query("refill_point_idg == @POINT_2").assign(
        energy_rate_idg="other"
    )
    rates = pd.concat([rates, other_tariff], ignore_index=True)
    _, carry_in = build_events(sequence[:1], sites, rates, None)
    price_rows, info = sequence[4]
    info = dict(info, payload_hash=None)
    minute = price_rows.assign(price_kwh=float("nan"), price_minute=0.2)
    unrelated = price_rows.assign(energy_rate_idg="other", price_kwh=9.0)
    rows = pd.concat([price_rows, minute, unrelated], ignore_index=True).assign(
        raw_status=None
    )
    events, carry = build_events([(rows, info)], sites, rates, carry_in)

    assert events[
        ["raw_status", "price_kwh", "price_minute", "currency"]
    ].values.tolist() == [["charging", 0.62, 0.2, "EUR"]]

    currency_update = price_rows.assign(currency="CHF")
    events, _ = build_events([(currency_update, info)], sites, rates, carry)
    assert events["currency"].tolist() == ["CHF"]
    assert events["price_kwh"].tolist() == [0.62]
    assert events["price_minute"].isna().all()


def test_price_update_matches_tariff_id_regardless_of_static_row_order(
    master_data, sequence
):
    """A different first ad-hoc tariff cannot mask a referenced price update."""
    sites, rates = master_data
    another_tariff = rates.query("refill_point_idg == @POINT_2").assign(
        energy_rate_idg="other"
    )
    rates = pd.concat([another_tariff, rates], ignore_index=True)
    events, carry = build_events([sequence[0], sequence[4]], sites, rates, None)

    assert events.query("refill_point_idg == @POINT_2")["price_kwh"].tolist() == [
        0.57,
        0.62,
    ]
    assert carry.set_index("refill_point_idg").loc[POINT_2, "price_kwh"] == 0.62


def test_delta_seeds_the_price_on_first_master_data_match(master_data, sequence):
    """A point carried from a day without its master data gets the known price."""
    sites, rates = master_data
    _, carry_in = build_events(
        sequence[:1], sites.query("refill_point_idg != @POINT_1"), rates, None
    )
    assert pd.isna(carry_in.set_index("refill_point_idg").loc[POINT_1, "price_kwh"])

    events, carry = build_events(sequence[1:2], sites, rates, carry_in)

    assert events.query("refill_point_idg == @POINT_1")["price_kwh"].tolist() == [0.45]
    assert carry.set_index("refill_point_idg").loc[POINT_1, "price_kwh"] == 0.45


def test_distinct_static_windows_leave_the_varying_price_unknown():
    """A single point price cannot stand in for conflicting time windows."""
    sites, rates = parse_static(
        load_payload(FIXTURES / "stat_tesla_like.json"), "static"
    )
    package = parse_dynamic(
        load_payload(FIXTURES / "dyn_tesla_like.json"), OFFER, FETCHED_AT
    )
    events, _ = build_events([package], sites, rates, None)

    assert len(events) == 3
    assert events["price_kwh"].isna().all()
    assert events["currency"].tolist() == ["EUR"] * 3


def test_reused_tariff_ids_are_scoped_to_the_point():
    """Duplicate tariff rows agree within a point, while point prices can differ."""
    sites, rates = parse_static(
        load_payload(FIXTURES / "stat_enbw_like.json"), "static"
    )
    package = parse_dynamic(
        load_payload(FIXTURES / "dyn_enbw_like.json"), OFFER, FETCHED_AT
    )
    events, _ = build_events([package], sites, rates, None)

    assert events["price_kwh"].tolist() == [0.79, 0.70]
    assert events["price_minute"].tolist() == [0.24, 0.12]


def test_gap_invalidates_only_its_offer_until_a_snapshot(master_data, sequence):
    """A partial recovery validates only points named by the next snapshot."""
    gap_start = pd.Timestamp("2026-11-30 22:41:00Z")
    fetchlog = [
        {
            "run_at": gap_start,
            "results": [
                {
                    "offer_id": OFFER,
                    "kind": "dyn",
                    "final_outcome": "not_modified",
                    "reset": True,
                }
            ],
        }
    ]
    gaps_df = gaps(fetchlog, "2026-11-30", cursor_max_age_min=1440)
    snapshot, snap_info = sequence[0]
    other_offer = (snapshot.assign(offer_id="other"), snap_info)
    packages = [other_offer, *sequence[:3]]
    _, after_delta = build_events(packages, *master_data, None, gaps=gaps_df)
    assert not after_delta.query("offer_id == @OFFER")["valid"].any()

    delta_rows, _ = sequence[2]
    recovery_time = pd.Timestamp("2026-11-30 22:50:00Z")
    recovery = (
        delta_rows,
        dict(snap_info, publication_time=recovery_time, fetched_at=recovery_time),
    )
    events, carry = build_events(
        [*packages, recovery], *master_data, None, gaps=gaps_df
    )

    gap_events = events.query("source == 'gap'")
    assert gap_events["offer_id"].tolist() == [OFFER] * 4
    assert gap_events["status_class"].tolist() == ["unknown"] * 4
    assert gap_events["ts"].tolist() == [gap_start] * 4
    assert gap_events["price_kwh"].tolist() == [0.45, 0.57, 0.59, 0.49]
    assert events.iloc[-1][
        ["refill_point_idg", "status_class", "source", "ts"]
    ].tolist() == [
        POINT_4,
        "occupied",
        "snapshot",
        recovery_time,
    ]
    assert carry.query("offer_id == @OFFER")["valid"].tolist() == [
        False,
        False,
        False,
        True,
    ]
    assert carry.query("offer_id == 'other'")["valid"].all()


def test_gap_uses_receipt_time_from_raw_storage(master_data, tmp_path):
    """A repeated snapshot received after a reset can restore the chain."""
    gap_start = pd.Timestamp("2026-11-30 22:35:00Z")
    resumed_at = pd.Timestamp("2026-11-30 22:40:00Z")
    sub = Subscription(
        offer_id=OFFER, subscription_id="202", kind="dyn", operator="Test"
    )
    result = FetchResult(
        outcome="data",
        body=(FIXTURES / "dyn_sequence" / "00_snapshot.json").read_bytes(),
    )
    append_raw(tmp_path, sub, result, pd.Timestamp("2026-11-30 22:32:00Z"))
    written = append_raw(tmp_path, sub, result, resumed_at)
    packages = (
        parse_dynamic(
            load_payload(record["body"].encode("utf-8")),
            OFFER,
            pd.Timestamp(record["fetched_at"]),
        )
        for record in iter_raw(written.path)
    )
    events, carry = build_events(
        packages, *master_data, None, gaps=_reset_at(gap_start)
    )

    assert (
        events["source"].tolist() == ["snapshot"] * 4 + ["gap"] * 4 + ["snapshot"] * 4
    )
    assert events["ts"].tail(4).tolist() == [resumed_at] * 4
    assert carry["valid"].all()


def test_recovery_snapshot_restores_static_price(master_data, sequence):
    """A snapshot without a rate update restores the price from static data."""
    rows = (
        sequence[0][0]
        .query("refill_point_idg == @POINT_2")
        .assign(energy_rate_idg=None, price_kwh=float("nan"))
    )
    gap_start = pd.Timestamp("2026-12-01 00:01:00Z")
    recovery = (
        rows,
        {"exchange_kind": "snapshot", "fetched_at": FETCHED_AT.replace(minute=2)},
    )
    events, carry = build_events(
        [sequence[0], sequence[4], recovery],
        *master_data,
        None,
        gaps=_reset_at(gap_start),
    )

    assert events.query("refill_point_idg == @POINT_2")["price_kwh"].tolist() == [
        0.57,
        0.62,
        0.62,
        0.55,
    ]
    assert carry.set_index("refill_point_idg").loc[POINT_2, "valid"]


def test_stale_delta_after_a_gap_cannot_predate_the_invalidation(master_data, sequence):
    """Use receipt time for a post-gap observation with an older timestamp."""
    rows, info = sequence[1]
    gap_start = pd.Timestamp("2026-11-30 22:41:00Z")
    fetched_at = pd.Timestamp("2026-11-30 22:45:00Z")
    gaps_df = pd.DataFrame(
        [{"offer_id": OFFER, "gap_start": gap_start, "gap_end": fetched_at}]
    )
    packages = [sequence[0], (rows, dict(info, fetched_at=fetched_at))]
    events, carry = build_events(packages, *master_data, None, gaps=gaps_df)

    assert events.query("source == 'delta'")["ts"].tolist() == [fetched_at] * 2
    assert not carry["valid"].any()


def test_gap_start_survives_berlin_midnight(master_data, sequence, tmp_path):
    """Splitting the stream at midnight preserves a stale delta's event time."""
    day_start, _ = day_bounds_utc("2026-12-01")
    gap_start = pd.Timestamp(day_start - pd.Timedelta(minutes=1))
    fetched_at = pd.Timestamp(day_start + pd.Timedelta(minutes=2))
    rows, info = sequence[1]
    late = (rows, dict(info, fetched_at=fetched_at))
    gaps_df = _reset_at(gap_start)
    _, carry_in = build_events(sequence[:1], *master_data, None, gaps=gaps_df)
    state_path = tmp_path / "carry.parquet"
    carry_in.to_parquet(state_path)

    events, carry = build_events([late], *master_data, pd.read_parquet(state_path))
    uninterrupted, _ = build_events(
        [sequence[0], late], *master_data, None, gaps=gaps_df
    )

    assert events["ts"].tolist() == [fetched_at] * 2
    pd.testing.assert_frame_equal(
        events, uninterrupted.query("source == 'delta'").reset_index(drop=True)
    )
    assert not carry["valid"].any()


@pytest.mark.parametrize("carry_over", [False, True])
def test_gap_covers_all_points_in_referenced_static_table(
    master_data, sequence, carry_over
):
    """Invalidate the referenced table, even when only one point was observed."""
    sites, rates = master_data
    other_sites, other_rates = parse_static(
        load_payload(FIXTURES / "stat_tesla_like.json"), "static"
    )
    sites = pd.concat([sites, other_sites], ignore_index=True)
    rates = pd.concat([rates, other_rates], ignore_index=True)
    packages = sequence[2:3]
    carry_in = None
    gap_start = pd.Timestamp("2026-11-30 22:50:00Z")
    if carry_over:
        _, carry_in = build_events(packages, sites, rates, None)
        packages = []
        gap_start = pd.Timestamp("2026-12-01 00:50:00Z")

    events, carry = build_events(
        packages, sites, rates, carry_in, gaps=_reset_at(gap_start)
    )

    gap_events = events.query("source == 'gap'")
    assert sorted(gap_events["refill_point_idg"]) == [
        POINT_1,
        POINT_2,
        POINT_3,
        POINT_4,
    ]
    assert gap_events["offer_id"].tolist() == [OFFER] * 4
    assert gap_events["ts"].tolist() == [gap_start] * 4
    assert not carry["valid"].any()


def test_trailing_gap_covers_unobserved_points_with_known_offer(master_data, sequence):
    """Even an offer with zero packages can lose its state on a gap."""
    sites, rates = master_data
    _, carry_in = build_events(sequence[:1], sites, rates, None)
    gap_start = pd.Timestamp("2026-11-30 22:41:00Z")
    gaps_df = pd.DataFrame(
        [{"offer_id": OFFER, "gap_start": gap_start, "gap_end": gap_start}]
    )
    events, carry = build_events(
        [],
        sites.assign(offer_id=OFFER),
        rates.assign(offer_id=OFFER),
        carry_in.iloc[:1],
        gaps=gaps_df,
    )

    assert events["refill_point_idg"].tolist() == [POINT_1, POINT_2, POINT_3, POINT_4]
    assert events["source"].tolist() == ["gap"] * 4
    assert not carry["valid"].any()


def test_quiet_day_preserves_carry_with_missing_static_point(master_data, sequence):
    """A missing static row cannot erase an untouched point's identifier."""
    sites, rates = master_data
    _, carry_in = build_events(sequence[:1], sites, rates, None)
    events, carry = build_events(
        [], sites.query("refill_point_idg != @POINT_1"), rates, carry_in
    )

    assert events.empty
    pd.testing.assert_frame_equal(carry, carry_in)


def test_delta_before_first_snapshot_is_applied_but_invalid(master_data, sequence):
    """A delta changes the included points without establishing a valid chain."""
    delta_rows, delta_info = sequence[2]
    events, carry_in = build_events([(delta_rows, delta_info)], *master_data, None)
    assert events["refill_point_idg"].tolist() == [POINT_4]
    assert events["status_class"].tolist() == ["occupied"]
    assert not carry_in["valid"].any()

    rows, info = sequence[0]
    partial = (rows.query("refill_point_idg == @POINT_1"), info)
    _, carry = build_events([partial], *master_data, carry_in)
    assert carry.set_index("refill_point_idg")["valid"].to_dict() == {
        POINT_4: False,
        POINT_1: True,
    }


def test_raw_status_change_within_same_class_is_an_event(master_data, sequence):
    """``charging`` -> ``reserved`` keeps the class but is an event (#80)."""
    rows, info = sequence[1]
    raw_only = (
        rows.iloc[:1].assign(raw_status="reserved"),
        dict(info, payload_hash=None),
    )
    before, _ = build_events(sequence[:2], *master_data, None)
    events, carry = build_events([*sequence[:2], raw_only], *master_data, None)

    added = events.iloc[len(before) :]
    assert added["raw_status"].tolist() == ["reserved"]
    assert added["status_class"].tolist() == ["occupied"]
    assert carry.set_index("refill_point_idg").loc[POINT_1, "raw_status"] == "reserved"

    again = (raw_only[0], dict(info, payload_hash=None))
    repeated, _ = build_events([*sequence[:2], raw_only, again], *master_data, None)
    assert len(repeated) == len(events)


def test_raw_status_change_with_a_new_price_keeps_the_observation_time(
    master_data, sequence
):
    """``charging`` -> ``reserved`` plus a price is a status change, not price-only."""
    _, carry = build_events(sequence[:1], *master_data, None)
    rows, info = sequence[4]
    events, _ = build_events(
        [(rows.assign(raw_status="reserved"), info)], *master_data, carry
    )

    assert events["raw_status"].tolist() == ["reserved"]
    assert events["price_kwh"].tolist() == [0.62]
    assert info["publication_time"] != rows["observed_at"].iloc[0]
    assert events["ts"].iloc[0] == rows["observed_at"].iloc[0]


def test_unmatched_points_are_retained_and_counted_once(master_data, sequence, caplog):
    """A missing static match preserves point and offer IDs with a null EVSE ID."""
    sites, rates = master_data
    sites = sites.query("refill_point_idg != @POINT_1")
    events, _ = build_events(sequence[:2], sites, rates, None)

    unmatched = events.query("refill_point_idg == @POINT_1")
    assert unmatched["offer_id"].tolist() == [OFFER, OFFER]
    assert unmatched["evse_id"].tolist() == [None, None]
    assert caplog.messages == [
        f"1 charging points without static master data for offer_id={OFFER}"
    ]


def test_missing_point_id_cannot_be_used_as_state_key(master_data, sequence, caplog):
    """Skip unidentifiable observations while keeping the rest of the snapshot."""
    rows, info = sequence[0]
    rows = rows.copy()
    rows.loc[0, "refill_point_idg"] = None
    events, carry = build_events([(rows, info)], *master_data, None)

    assert events["refill_point_idg"].tolist() == [POINT_2, POINT_3, POINT_4]
    assert len(carry) == 3
    assert "Skipped 1 observations without refill_point_idg" in caplog.text


def test_ambiguous_point_id_requires_matching_offer(master_data, sequence):
    """Resolve reused IDs by offer when the static offer can be identified."""
    sites, rates = master_data
    conflict = sites.iloc[:1].assign(offer_id=OFFER, evse_id="DE*SYB*EX99")
    sites = pd.concat([sites, conflict], ignore_index=True)
    rows, info = sequence[0]
    first_point = rows.iloc[:1]
    packages = [(first_point, info), (first_point.assign(offer_id="third"), info)]
    events, _ = build_events(packages, sites, rates, None)

    assert events["evse_id"].tolist() == ["DE*SYB*EX99", None]


def test_empty_and_unknown_packages_yield_typed_empty_frames(master_data, sequence):
    """Only parsed snapshots and deltas can create state and events."""
    rows, info = sequence[0]
    packages = [(rows.iloc[:0], info), (rows, dict(info, exchange_kind="unknown"))]
    events, carry = build_events(
        packages, *master_data, pd.DataFrame(), gaps=pd.DataFrame()
    )

    assert events.empty and carry.empty
    assert list(events.columns) == EVENT_COLUMNS
    assert list(carry.columns) == STATE_COLUMNS
    assert str(events["ts"].dtype) == "datetime64[ns, UTC]"
    assert str(carry["valid"].dtype) == "bool"


def test_snapshot_without_message_container_builds_events_and_handles_missing_points(
    master_data,
):
    """Containerless snapshots behave like standard snapshots in state tracking."""
    first_doc = load_payload(FIXTURES / "dyn_gpjoule_like.json")
    first_pkg = parse_dynamic(first_doc, OFFER, pd.Timestamp("2026-11-30T22:30:01Z"))
    assert first_pkg[1]["exchange_kind"] == "snapshot"

    events, carry = build_events([first_pkg], *master_data, None)
    assert events["source"].tolist() == ["snapshot"] * 4
    assert events["refill_point_idg"].tolist() == [POINT_1, POINT_2, POINT_3, POINT_4]
    assert events["evse_id"].tolist() == [
        "DE*SYA*E1001*1",
        "DE*SYA*E1001*2",
        None,
        "DE*SYB*E2001*1",
    ]
    assert events["price_kwh"].tolist() == [0.45, 0.55, 0.59, 0.49]
    assert carry["valid"].tolist() == [True] * 4

    # Follow-up containerless snapshot updates POINT_1 and omits POINT_4.
    second_doc = copy.deepcopy(first_doc)
    pub = second_doc["payload"]["aegiEnergyInfrastructureStatusPublication"]
    pub["publicationTime"] = "2026-11-30T23:40:00.000+01:00"
    pub["energyInfrastructureSiteStatus"] = pub["energyInfrastructureSiteStatus"][:1]
    pt1 = pub["energyInfrastructureSiteStatus"][0]["energyInfrastructureStationStatus"][
        0
    ]["refillPointStatus"][0]["aegiElectricChargingPointStatus"]
    pt1["status"]["value"] = "charging"
    pt1["lastUpdated"] = "2026-11-30T23:39:00+01:00"
    second_pkg = parse_dynamic(second_doc, OFFER, pd.Timestamp("2026-11-30T22:40:01Z"))

    events2, carry2 = build_events([second_pkg], *master_data, carry)
    assert events2["refill_point_idg"].tolist() == [POINT_1]
    assert events2["raw_status"].tolist() == ["charging"]
    assert events2["source"].tolist() == ["snapshot"]
    # Missing POINT_4 keeps its carried state, identical to standard snapshots.
    p4_state = carry2.set_index("refill_point_idg").loc[POINT_4]
    assert p4_state["raw_status"] == "available"
    assert bool(p4_state["valid"]) is True

    # After a gap, a partial containerless snapshot revalidates only listed points.
    gap_start = pd.Timestamp("2026-11-30T22:35:00Z")
    _, carry_after_gap = build_events(
        [first_pkg, second_pkg], *master_data, None, gaps=_reset_at(gap_start)
    )
    valid_by_point = carry_after_gap.set_index("refill_point_idg")["valid"].to_dict()
    assert valid_by_point == {
        POINT_1: True,
        POINT_2: True,
        POINT_3: True,
        POINT_4: False,
    }


def test_tax_rate_assumed_propagates_and_handles_legacy_carry_in():
    """Assumed VAT flag flows from static/dynamic tariffs into events and carry-out."""
    sites, rates = parse_static(
        load_payload(FIXTURES / "stat_eclearing_like.json"), "stat-ec"
    )
    snapshot = {
        "messageContainer": {
            "exchangeInformation": {
                "exchangeContext": {"codedExchangeProtocol": {"value": "snapshotPull"}}
            },
            "payload": [
                {
                    "aegiEnergyInfrastructureStatusPublication": {
                        "publicationTime": "2026-12-04T07:00:00+01:00",
                        "energyInfrastructureSiteStatus": [
                            {
                                "energyInfrastructureStationStatus": [
                                    {
                                        "refillPointStatus": [
                                            {
                                                "aegiElectricChargingPointStatus": {
                                                    "reference": {
                                                        "idG": (
                                                            "e3000000-0000-4000-8000-"
                                                            "000000000001"
                                                        )
                                                    },
                                                    "lastUpdated": (
                                                        "2026-12-04T07:00:00+01:00"
                                                    ),
                                                    "status": {"value": "available"},
                                                }
                                            },
                                            {
                                                "aegiElectricChargingPointStatus": {
                                                    "reference": {
                                                        "idG": (
                                                            "e3000000-0000-4000-8000-"
                                                            "000000000002"
                                                        )
                                                    },
                                                    "lastUpdated": (
                                                        "2026-12-04T07:00:00+01:00"
                                                    ),
                                                    "status": {"value": "available"},
                                                }
                                            },
                                        ]
                                    }
                                ]
                            }
                        ],
                    }
                }
            ],
        }
    }
    pkg = parse_dynamic(snapshot, "dyn-ec", pd.Timestamp("2026-12-04T06:00:01Z"))
    events, carry = build_events([pkg], sites, rates, None)
    assert events["tax_rate_assumed"].tolist() == [True, True]
    assert carry["tax_rate_assumed"].tolist() == [True, True]
    assert events["price_kwh"].tolist() == [pytest.approx(0.595), pytest.approx(0.476)]

    # Dynamic override with explicit taxRate on point 2 clears tax_rate_assumed,
    # while a partial update on point 1 (leaving minute/session assumed) keeps True.
    delta = copy.deepcopy(snapshot)
    delta["messageContainer"]["exchangeInformation"]["exchangeContext"][
        "codedExchangeProtocol"
    ]["value"] = "deltaPull"
    delta_pub = delta["messageContainer"]["payload"][0][
        "aegiEnergyInfrastructureStatusPublication"
    ]
    delta_pub["publicationTime"] = "2026-12-04T08:00:00+01:00"
    pts = delta_pub["energyInfrastructureSiteStatus"][0][
        "energyInfrastructureStationStatus"
    ][0]["refillPointStatus"]
    pts[0]["aegiElectricChargingPointStatus"]["energyRateUpdate"] = [
        {
            "energyRateReference": {"idG": "e4000000-0000-4000-8000-000000000001"},
            "applicableCurrency": ["EUR"],
            "energyPrice": [
                {
                    "priceType": {"value": "pricePerKWh"},
                    "value": 0.60,
                    "taxIncluded": True,
                }
            ],
        }
    ]
    pts[1]["aegiElectricChargingPointStatus"]["energyRateUpdate"] = [
        {
            "energyRateReference": {"idG": "e4000000-0000-4000-8000-000000000002"},
            "applicableCurrency": ["EUR"],
            "energyPrice": [
                {
                    "priceType": {"value": "pricePerKWh"},
                    "value": 0.45,
                    "taxIncluded": False,
                    "taxRate": 19,
                }
            ],
        }
    ]
    pkg2 = parse_dynamic(delta, "dyn-ec", pd.Timestamp("2026-12-04T07:00:01Z"))
    events2, carry2 = build_events([pkg2], sites, rates, carry)
    by_pt = carry2.set_index("refill_point_idg")
    assert bool(by_pt.loc["e3000000-0000-4000-8000-000000000001", "tax_rate_assumed"])
    assert not bool(
        by_pt.loc["e3000000-0000-4000-8000-000000000002", "tax_rate_assumed"]
    )
    assert len(events2) == 2

    # Pre-#134 carry-in without tax_rate_assumed loads cleanly as False.
    legacy_carry = carry.drop(columns=["tax_rate_assumed"])
    _, carry_from_legacy = build_events([], sites, rates, legacy_carry)
    assert carry_from_legacy["tax_rate_assumed"].tolist() == [False, False]
