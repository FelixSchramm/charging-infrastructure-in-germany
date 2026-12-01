"""Exercise event reconstruction with synthetic DATEX II packages."""

from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from etl.afir.coverage import gaps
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
    return [parse_dynamic(load_payload(path), OFFER, FETCHED_AT) for path in paths]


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
    recovery = (delta_rows, dict(snap_info, publication_time=recovery_time))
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


def test_gap_uses_arrival_time_for_a_repeated_snapshot(master_data, sequence):
    """A late snapshot from a new chain can have the same provider timestamps."""
    rows, info = sequence[0]
    gap_start = pd.Timestamp("2026-11-30 22:35:00Z")
    resumed_at = pd.Timestamp("2026-11-30 22:40:00Z")
    gaps_df = pd.DataFrame(
        [{"offer_id": OFFER, "gap_start": gap_start, "gap_end": gap_start}]
    )
    packages = [sequence[0], (rows, dict(info, fetched_at=resumed_at.isoformat()))]
    events, carry = build_events(packages, *master_data, None, gaps=gaps_df)

    assert (
        events["source"].tolist() == ["snapshot"] * 4 + ["gap"] * 4 + ["snapshot"] * 4
    )
    assert events["ts"].tail(4).tolist() == [resumed_at] * 4
    assert carry["valid"].all()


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


def test_raw_status_change_within_same_class_only_updates_carry(master_data, sequence):
    """A different raw status within a class leaves the event stream unchanged."""
    rows, info = sequence[1]
    raw_only = (rows.iloc[:1].assign(raw_status="reserved"), info)
    events, carry = build_events([*sequence[:2], raw_only], *master_data, None)

    assert "reserved" not in events["raw_status"].tolist()
    assert carry.set_index("refill_point_idg").loc[POINT_1, "raw_status"] == "reserved"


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
