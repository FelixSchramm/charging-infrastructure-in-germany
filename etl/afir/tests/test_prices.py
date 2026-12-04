"""Exercise the daily ad-hoc prices per charging point (etl/afir/prices.py)."""

import logging
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from etl.afir.coverage import day_bounds_utc
from etl.afir.events import build_events
from etl.afir.parser.parse_dynamic import parse_dynamic
from etl.afir.parser.parse_static import load_payload, parse_static
from etl.afir.prices import DAILY_PRICE_COLUMNS, daily_prices

FIXTURES = Path(__file__).parent / "fixtures"
OFFER = "offer-a"
EVSE = "DE*ABC*E1"
DAY = date(2026, 12, 1)  # CET: 1440 minutes
AMOUNTS = ["price_kwh", "price_minute", "price_session"]


def _price(
    kwh: float | None = None,
    minute: float | None = None,
    session: float | None = None,
    currency: str | None = "EUR",
) -> dict:
    """Name the price fields of a state.

    :param kwh: price per kWh
    :param minute: price per minute
    :param session: price per session (base price or flat rate)
    :param currency: currency of the amounts
    :return: the four price columns
    """
    return {
        "price_kwh": kwh,
        "price_minute": minute,
        "price_session": session,
        "currency": currency,
    }


def _at(day: date, hours: float = 0) -> pd.Timestamp:
    """Return a UTC instant a number of hours after the start of a Berlin day.

    :param day: Berlin calendar day
    :param hours: hours after local midnight (real elapsed time)
    :return: UTC timestamp
    """
    return pd.Timestamp(day_bounds_utc(day)[0]) + pd.Timedelta(hours=hours)


def _events(*rows: tuple, offer: str = OFFER, evse: str | None = EVSE) -> pd.DataFrame:
    """Build an event table from ``(ts, price)`` rows.

    :param rows: events in arrival order with the output of :func:`_price`
    :param offer: offer of all events
    :param evse: EVSE ID of all events
    :return: events with the columns that ``daily_prices`` reads
    """
    frame = pd.DataFrame(
        [{"ts": ts, **price} for ts, price in rows],
        columns=["ts", *AMOUNTS, "currency"],
    )
    frame["ts"] = pd.to_datetime(frame["ts"], utc=True).astype("datetime64[ns, UTC]")
    frame[AMOUNTS] = frame[AMOUNTS].astype("float64")
    return frame.assign(offer_id=offer, evse_id=evse)


def _carry(price: dict, evse: str | None = EVSE, offer: str = OFFER) -> pd.DataFrame:
    """Build a one-row carry-in.

    :param price: price at the end of the previous day, from :func:`_price`
    :param evse: EVSE ID of the point
    :param offer: offer of the point
    :return: carry-in with the columns that ``daily_prices`` reads
    """
    frame = pd.DataFrame([{"offer_id": offer, "evse_id": evse, **price}])
    frame[AMOUNTS] = frame[AMOUNTS].astype("float64")
    return frame


def _row(result: pd.DataFrame, evse: str = EVSE, offer: str = OFFER) -> dict:
    """Return the one result row of a point as a dict.

    :param result: ``daily_prices`` result
    :param evse: EVSE ID
    :param offer: offer ID
    :return: column values of the row
    """
    rows = result[(result["evse_id"] == evse) & (result["offer_id"] == offer)]
    assert len(rows) == 1
    return rows.iloc[0].to_dict()


def test_price_from_the_master_data_holds_all_day():
    """A carried price without any event is the price of the whole day."""
    result = daily_prices(_events(), _carry(_price(kwh=0.55, minute=0.1)), DAY)

    assert list(result.columns) == DAILY_PRICE_COLUMNS
    row = _row(result)
    assert row["price_kwh_min"] == row["price_kwh_max"] == 0.55
    assert row["price_kwh_time_weighted"] == 0.55
    assert row["price_minute"] == 0.1
    assert pd.isna(row["price_session"])
    assert row["currency"] == "EUR"
    assert row["price_change_count"] == 0


def test_change_weights_each_price_with_its_duration():
    """A change at 06:00 lets the new price count for three quarters of the day."""
    events = _events((_at(DAY, 6), _price(kwh=0.60)))

    result = daily_prices(events, _carry(_price(kwh=0.40)), DAY)

    row = _row(result)
    assert row["price_kwh_min"] == 0.40
    assert row["price_kwh_max"] == 0.60
    # The plain mean of the two prices would be 0.50.
    assert row["price_kwh_time_weighted"] == pytest.approx(0.55)
    assert row["price_change_count"] == 1


def test_change_at_noon_and_back_counts_two_changes():
    """Every change of the amount counts, also one back to the old price."""
    events = _events(
        (_at(DAY, 12), _price(kwh=0.60)),
        (_at(DAY, 18), _price(kwh=0.40)),
    )

    result = daily_prices(events, _carry(_price(kwh=0.40)), DAY)

    row = _row(result)
    assert row["price_kwh_time_weighted"] == pytest.approx(0.40 + 0.20 * 6 / 24)
    assert row["price_change_count"] == 2


def test_point_without_a_price_has_no_values():
    """Events without a price give a row with empty prices and no changes."""
    events = _events((_at(DAY, 3), _price(currency=None)))

    result = daily_prices(events, None, DAY)

    row = _row(result)
    assert all(pd.isna(row[column]) for column in DAILY_PRICE_COLUMNS[2:-2])
    assert row["price_change_count"] == 0
    assert bool(row["tax_rate_assumed"]) is False
    assert result["price_change_count"].dtype == "int64"
    assert result["tax_rate_assumed"].dtype == "bool"


def test_price_known_only_from_the_afternoon_ignores_the_time_before():
    """The hours without a known price are not weighted as zero."""
    events = _events(
        (_at(DAY, 14), _price(kwh=0.50)),
        (_at(DAY, 18), _price(kwh=0.70)),
    )

    result = daily_prices(events, None, DAY)

    row = _row(result)
    assert row["price_kwh_min"] == 0.50
    assert row["price_kwh_max"] == 0.70
    assert row["price_kwh_time_weighted"] == pytest.approx((0.5 * 4 + 0.7 * 6) / 10)
    # Becoming known is no change; the move to 0.70 is.
    assert row["price_change_count"] == 1


def test_free_is_a_price_of_zero_not_a_missing_one():
    """A free point has the price 0 in every amount, also next to a price."""
    free = _price(kwh=0.0, minute=0.0, session=0.0)
    all_day = daily_prices(_events(), _carry(free), DAY)

    row = _row(all_day)
    assert row["price_kwh_min"] == row["price_kwh_max"] == 0
    assert row["price_kwh_time_weighted"] == 0
    assert row["price_minute"] == 0
    assert row["price_session"] == 0
    assert row["price_change_count"] == 0

    # Free from noon on: the second half of the day pulls the weighted mean down.
    events = _events((_at(DAY, 12), free))
    result = daily_prices(events, _carry(_price(kwh=0.50, minute=0.10)), DAY)

    row = _row(result)
    assert row["price_kwh_min"] == 0
    assert row["price_kwh_max"] == 0.50
    assert row["price_kwh_time_weighted"] == pytest.approx(0.25)
    assert row["price_minute"] == pytest.approx(0.05)
    # The session price is only known after noon, and it is 0.
    assert row["price_session"] == 0
    assert row["price_change_count"] == 1


def test_minute_and_session_prices_are_weighted_over_the_time_they_are_known():
    """Each amount has its own known time and its own weighting."""
    events = _events((_at(DAY, 12), _price(kwh=0.50, minute=0.20, session=3.0)))

    result = daily_prices(events, _carry(_price(kwh=0.50, session=2.0)), DAY)

    row = _row(result)
    # The minute price is known for the second half only.
    assert row["price_minute"] == pytest.approx(0.20)
    assert row["price_session"] == pytest.approx(2.5)
    assert row["price_kwh_time_weighted"] == pytest.approx(0.50)
    # A newly known amount is no change; the session price is.
    assert row["price_change_count"] == 1


def test_events_that_repeat_the_price_are_no_change():
    """Status events and gap events keep the price and do not count."""
    price = _price(kwh=0.50)
    events = _events((_at(DAY, 4), price), (_at(DAY, 9), price), (_at(DAY, 20), price))

    result = daily_prices(events, _carry(price), DAY)

    assert _row(result)["price_change_count"] == 0


def test_change_across_an_unknown_price_counts():
    """A price that is unknown for a while still changes from its last value."""
    events = _events(
        (_at(DAY, 8), _price()),
        (_at(DAY, 16), _price(kwh=0.60)),
        (_at(DAY, 20), _price()),
        (_at(DAY, 22), _price(kwh=0.60)),
    )

    result = daily_prices(events, _carry(_price(kwh=0.50)), DAY)

    row = _row(result)
    assert row["price_kwh_min"] == 0.50
    assert row["price_kwh_max"] == 0.60
    # 0.50 -> unknown -> 0.60 is one change; 0.60 -> unknown -> 0.60 is none.
    assert row["price_change_count"] == 1


def test_mixed_currencies_warn_and_give_no_value(caplog):
    """Amounts in two currencies cannot be compared, so nothing is reported."""
    events = pd.concat(
        [
            _events((_at(DAY, 12), _price(kwh=0.60, currency="CHF"))),
            _events((_at(DAY, 12), _price(kwh=0.60)), evse="DE*ABC*E2"),
        ]
    )
    carry = pd.concat(
        [_carry(_price(kwh=0.50)), _carry(_price(kwh=0.50), evse="DE*ABC*E2")]
    )

    with caplog.at_level(logging.WARNING, logger="etl.afir.prices"):
        result = daily_prices(events, carry, DAY)

    mixed = _row(result)
    assert mixed["currency"] is None
    assert all(pd.isna(mixed[column]) for column in DAILY_PRICE_COLUMNS[2:5])
    assert mixed["price_change_count"] == 1
    assert "1 charging points with mixed currencies" in caplog.text
    assert EVSE in caplog.text
    # The other point is not affected.
    other = _row(result, evse="DE*ABC*E2")
    assert other["currency"] == "EUR"
    assert other["price_kwh_time_weighted"] == pytest.approx(0.55)


def test_one_currency_next_to_a_missing_one_is_no_mix():
    """A state without a currency does not make the currency ambiguous."""
    events = _events((_at(DAY, 12), _price(kwh=0.60, currency=None)))

    result = daily_prices(events, _carry(_price(kwh=0.50)), DAY)

    assert _row(result)["currency"] == "EUR"


def test_event_at_the_start_of_the_day_replaces_the_carry_in():
    """A price that held for no time is not in the range."""
    events = _events((_at(DAY), _price(kwh=0.60)))

    result = daily_prices(events, _carry(_price(kwh=0.50)), DAY)

    row = _row(result)
    assert row["price_kwh_min"] == row["price_kwh_max"] == 0.60
    assert row["price_kwh_time_weighted"] == 0.60
    assert row["price_change_count"] == 1


def test_change_from_before_midnight_counts_from_midnight_but_not_as_change():
    """A package fetched after midnight can report a price from the day before."""
    events = _events((_at(DAY, -0.5), _price(kwh=0.60)))

    result = daily_prices(events, _carry(_price(kwh=0.50)), DAY)

    row = _row(result)
    assert row["price_kwh_min"] == row["price_kwh_max"] == 0.60
    # The change belongs to the day before.
    assert row["price_change_count"] == 0


def test_older_event_after_a_snapshot_keeps_the_event_order():
    """The day ends at the price of the last event, as in the carry-out."""
    events = _events(
        (_at(DAY, 10), _price(kwh=0.60)),
        (_at(DAY, 9), _price(kwh=0.50)),
    )

    result = daily_prices(events, _carry(_price(kwh=0.40)), DAY)

    row = _row(result)
    # 0.60 held for no time: the older event starts when the snapshot did.
    assert row["price_kwh_max"] == 0.50
    assert row["price_kwh_time_weighted"] == pytest.approx(
        (0.4 * 10 + 0.5 * 14) / 24, abs=1e-4
    )


def test_events_without_evse_and_after_the_day_are_ignored():
    """Only points with an EVSE ID count, and only events up to the day end."""
    events = pd.concat(
        [
            _events((_at(DAY, 1), _price(kwh=0.60)), evse=None),
            _events((_at(DAY, 24), _price(kwh=0.90))),
        ]
    )

    result = daily_prices(events, _carry(_price(kwh=0.50), evse=None), DAY)

    assert result.empty


def test_same_evse_in_two_offers_gets_a_row_per_offer():
    """The key is the offer and the EVSE ID."""
    events = pd.concat(
        [
            _events((_at(DAY, 12), _price(kwh=0.60))),
            _events((_at(DAY, 12), _price(kwh=0.80)), offer="offer-b"),
        ]
    )

    result = daily_prices(events, None, DAY)

    assert len(result) == 2
    assert _row(result)["price_kwh_max"] == 0.60
    assert _row(result, offer="offer-b")["price_kwh_max"] == 0.80


def test_day_length_follows_the_clock_change():
    """On a 23-hour day a change after 5.75 hours is one quarter of the day."""
    day = date(2026, 3, 29)
    events = _events((_at(day, 5.75), _price(kwh=0.60)))

    result = daily_prices(events, _carry(_price(kwh=0.40)), day)

    assert _row(result)["price_kwh_time_weighted"] == pytest.approx(0.55)


def test_empty_inputs_give_an_empty_table():
    """No events and no carry-in yield no rows but the full set of columns."""
    events, _ = build_events([], pd.DataFrame(), pd.DataFrame(), None)

    result = daily_prices(events, None, DAY)

    assert result.empty
    assert list(result.columns) == DAILY_PRICE_COLUMNS


def test_accepts_the_output_of_build_events():
    """Events from #77 flow into the prices unchanged."""
    day = date(2026, 11, 30)  # the fixture packages arrive 23:10-00:00 Berlin time
    sites, rates = parse_static(load_payload(FIXTURES / "stat_small.json"), "static")
    packages = []
    for path in sorted((FIXTURES / "dyn_sequence").glob("*.json")):
        document = load_payload(path)
        exchange = document["messageContainer"]["exchangeInformation"]
        generated = exchange["dynamicInformation"]["messageGenerationTimestamp"]
        fetched_at = pd.Timestamp(generated) + pd.Timedelta(seconds=1)
        packages.append(parse_dynamic(document, "dynamic", fetched_at))
    events, carry_out = build_events(packages, sites, rates, None)

    result = daily_prices(events, None, day)

    assert result["evse_id"].tolist() == [
        "DE*SYA*E1001*1",
        "DE*SYA*E1001*2",
        "DE*SYB*E2001*1",
    ]
    # The first point only has the tariff of the master data.
    first = _row(result, "DE*SYA*E1001*1", "dynamic")
    assert first["price_kwh_min"] == first["price_kwh_max"] == 0.45
    assert first["price_change_count"] == 0
    # The second has 0.57 from its snapshot until 10 s before the end of the
    # day, then 0.62 (update 04_delta.json).
    second = _row(result, "DE*SYA*E1001*2", "dynamic")
    assert second["price_kwh_min"] == 0.57
    assert second["price_kwh_max"] == 0.62
    assert second["price_kwh_time_weighted"] == pytest.approx(
        (0.57 * 2390 + 0.62 * 10) / 2400, abs=1e-4
    )
    assert second["price_change_count"] == 1
    assert result["currency"].eq("EUR").all()
    # The next day starts from the carry-out and keeps the last price.
    next_day = daily_prices(events.iloc[:0], carry_out, date(2026, 12, 1))
    assert _row(next_day, "DE*SYA*E1001*2", "dynamic")["price_kwh_min"] == 0.62


def test_tax_rate_assumed_flag_propagates_to_daily_prices():
    """Daily row sets ``tax_rate_assumed`` when any active price used VAT fallback."""
    assumed_events = _events(
        (_at(DAY, 6), _price(kwh=0.595)),
        (_at(DAY, 18), _price(kwh=0.595)),
    )
    assumed_events["tax_rate_assumed"] = [True, False]
    result = daily_prices(assumed_events, None, DAY)
    row = _row(result)
    assert row["price_kwh_time_weighted"] == pytest.approx(0.595)
    # Flipping tax_rate_assumed at identical gross price is not a price change.
    assert row["price_change_count"] == 0
    assert bool(row["tax_rate_assumed"]) is True

    # Superseded zero-duration assumed price before midnight does not taint the day.
    zero_dur = _events(
        (_at(DAY, -1), _price(kwh=0.595)),
        (_at(DAY, 0), _price(kwh=0.60)),
    )
    zero_dur["tax_rate_assumed"] = [True, False]
    row_clean = _row(daily_prices(zero_dur, None, DAY))
    assert row_clean["price_kwh_time_weighted"] == pytest.approx(0.60)
    assert bool(row_clean["tax_rate_assumed"]) is False

    # Mixed currencies clear amounts and reset tax_rate_assumed to False.
    mixed = _events((_at(DAY, 12), _price(kwh=0.60, currency="CHF")))
    mixed["tax_rate_assumed"] = [True]
    carry_assumed = _carry(_price(kwh=0.595)).assign(tax_rate_assumed=True)
    row_mixed = _row(daily_prices(mixed, carry_assumed, DAY))
    assert pd.isna(row_mixed["price_kwh_time_weighted"])
    assert bool(row_mixed["tax_rate_assumed"]) is False
