"""Daily ad-hoc prices per charging point (#81).

The price side of the daily AFIR aggregation: turn the price columns of the
state changes from :mod:`etl.afir.events` (#77) into the price range and the
time-weighted prices of each charging point on one ``Europe/Berlin`` calendar
day, next to the minutes of :mod:`etl.afir.daily`.
"""

from __future__ import annotations

import logging
from datetime import date

import pandas as pd

from etl.afir.coverage import day_bounds_utc

logger = logging.getLogger(__name__)

__all__ = ["DAILY_PRICE_COLUMNS", "daily_prices"]

_KEY = ["offer_id", "evse_id"]
_AMOUNTS = ["price_kwh", "price_minute", "price_session"]
_PRICES = [*_AMOUNTS, "currency"]
_NS_PER_SECOND = 10**9
_OUTPUT_AMOUNTS = [
    "price_kwh_min",
    "price_kwh_max",
    "price_kwh_time_weighted",
    "price_minute",
    "price_session",
]
DAILY_PRICE_COLUMNS = [
    "evse_id",
    "offer_id",
    *_OUTPUT_AMOUNTS,
    "currency",
    "price_change_count",
    "tax_rate_assumed",
]
# Gross prices from parse_static / parse_dynamic have four decimals; rounding
# the weighted mean to the same precision only removes floating-point noise.
_DECIMALS = 4


def _timeline(
    events: pd.DataFrame,
    carry_in: pd.DataFrame | None,
    start: pd.Timestamp,
    end: pd.Timestamp,
) -> pd.DataFrame:
    """Create the price states of every point on the day.

    Works like the timeline of :func:`etl.afir.daily.state_minutes`: the
    carry-in is the state at the start of the day, each point keeps its event
    order, and an event with an older ``ts`` than its predecessor starts when
    the predecessor did (one from before the day starts at midnight).

    :param events: ``build_events`` events with the price columns
    :param carry_in: end state of the previous day, or ``None``
    :param start: UTC start of the day
    :param end: UTC end of the day
    :return: one row per state with the key, the price columns, ``t`` and
        ``end`` (nanoseconds since the start of the day) and ``inside``
        (the event itself happened on the day)
    """
    day_ns = int((end - start).total_seconds()) * _NS_PER_SECOND
    price_cols = [*_PRICES, "tax_rate_assumed"]
    if carry_in is None:
        carry_in = pd.DataFrame(columns=[*_KEY, *price_cols])
    else:
        carry_in = carry_in.copy()
        if "tax_rate_assumed" not in carry_in.columns:
            carry_in["tax_rate_assumed"] = False
    carried = carry_in.loc[carry_in["evse_id"].notna(), [*_KEY, *price_cols]].copy()
    # A missing carry-in is built without dtypes; concat needs matching floats.
    carried = carried.astype(dict.fromkeys(_AMOUNTS, "float64"))
    carried["tax_rate_assumed"] = carried["tax_rate_assumed"].eq(True)
    # Earlier events stay: a package fetched after midnight can report a price
    # change from before it, and only this day's run sees that package.
    event_rows = events
    if "tax_rate_assumed" not in event_rows.columns:
        event_rows = event_rows.assign(tax_rate_assumed=False)
    changes = event_rows.loc[
        event_rows["evse_id"].notna() & (event_rows["ts"] < end),
        [*_KEY, *price_cols, "ts"],
    ].copy()
    changes["tax_rate_assumed"] = changes["tax_rate_assumed"].eq(True)
    keys = pd.concat([changes[_KEY], carried[_KEY]]).drop_duplicates()

    initial = keys.merge(carried, on=_KEY, how="left").assign(t=0, inside=False)
    initial["tax_rate_assumed"] = initial["tax_rate_assumed"].eq(True)
    changes = changes.assign(
        t=(changes["ts"] - start).astype("timedelta64[ns]").astype("int64"),
        inside=changes["ts"] >= start,
    ).drop(columns="ts")
    timeline = pd.concat([initial, changes], ignore_index=True)
    # The stable sort keeps each point's carry-in row in front of its events.
    timeline = timeline.sort_values(_KEY, kind="stable", ignore_index=True)
    timeline["t"] = timeline.groupby(_KEY, sort=False)["t"].cummax()
    timeline["end"] = (
        timeline.groupby(_KEY, sort=False)["t"].shift(-1).fillna(day_ns).astype("int64")
    )
    return timeline


def _change_count(timeline: pd.DataFrame) -> pd.Series:
    """Count the price changes that happened on the day.

    A change is a new value of an amount or of the currency that differs from
    the last known value before it, also across a state without that value. A
    price that only becomes known (first snapshot, first tariff) is no change,
    and neither is an event from before the day or one that repeats the price.

    :param timeline: sorted states from :func:`_timeline`
    :return: changes per point
    """
    # Compare with the last known value, so 0.50 -> unknown -> 0.60 is a change
    # and min/max cannot differ on a day without changes.
    last_known = timeline.groupby(_KEY, sort=False)[_PRICES].ffill()
    previous = last_known.groupby(
        [timeline["offer_id"], timeline["evse_id"]], sort=False
    ).shift()
    current = timeline[_PRICES]
    differs = (previous.notna() & current.notna() & previous.ne(current)).any(axis=1)
    counted = differs & timeline["inside"]
    return counted.groupby([timeline["offer_id"], timeline["evse_id"]]).sum()


def daily_prices(
    events: pd.DataFrame,
    carry_in: pd.DataFrame | None,
    day: date | str,
) -> pd.DataFrame:
    """Summarize the ad-hoc prices of each point on one day.

    The day is the ``Europe/Berlin`` calendar day. A price holds from the event
    that reports it until the next event of the same point, a state over
    midnight is split between the days, and the carry-in is the price at the
    start of the day. Gap events keep the last price, so a feed outage does not
    end it. Time without any known price for an amount (before the first
    snapshot or tariff) is left out of its minimum, maximum and weighting; a
    price that held for no time (an older event that was superseded at the same
    instant) is left out of the minimum and maximum too.

    ``price_kwh_time_weighted``, ``price_minute`` and ``price_session`` are the
    means of the amounts weighted with the duration in which each price held,
    rounded to four decimals. The price types of the schema are mapped by the
    parsers: ``pricePerKWh`` to the kWh price, ``pricePerMinute`` to the minute
    price, ``basePrice`` and ``flatRate`` to the session price, and ``free``
    sets all prices to 0. If the prices of a point were in more than one
    currency, a warning is logged and the currency and all amounts are
    ``None``, because amounts in different currencies cannot be compared.

    :param events: ``build_events`` events with ``offer_id``, ``evse_id``,
        ``ts`` and the columns ``price_kwh``, ``price_minute``,
        ``price_session`` and ``currency``
    :param carry_in: end state of the previous day (``build_events`` carry-out
        with the same price columns), or ``None``
    :param day: calendar date in ``Europe/Berlin`` (``date`` or ISO string)
    :return: one row per offer and ``evse_id`` with
        :data:`DAILY_PRICE_COLUMNS`; ``price_change_count`` counts the price
        changes on the day, see :func:`_change_count`. A point appears if it
        has an event or a carry-in row, also without any price.
    """
    start_utc, end_utc = day_bounds_utc(day)
    start, end = pd.Timestamp(start_utc), pd.Timestamp(end_utc)
    timeline = _timeline(events, carry_in, start, end)

    duration = timeline["end"] - timeline["t"]
    by_point = [timeline["offer_id"], timeline["evse_id"]]
    # Amounts weighted with the nanoseconds in which they were known.
    known = timeline[_AMOUNTS].notna().mul(duration, axis=0).groupby(by_point).sum()
    weighted = (
        timeline[_AMOUNTS].fillna(0).mul(duration, axis=0).groupby(by_point).sum()
    )
    means = (weighted / known.where(known > 0)).round(_DECIMALS)
    kwh = timeline["price_kwh"].where(duration > 0).groupby(by_point)

    result = pd.DataFrame(
        {
            "price_kwh_min": kwh.min(),
            "price_kwh_max": kwh.max(),
            "price_kwh_time_weighted": means["price_kwh"],
            "price_minute": means["price_minute"],
            "price_session": means["price_session"],
        }
    )
    currencies = timeline.loc[duration > 0].groupby(_KEY)["currency"]
    result["currency"] = currencies.first().astype(object)
    has_price = timeline[_AMOUNTS].notna().any(axis=1)
    assumed_active = (duration > 0) & has_price & timeline["tax_rate_assumed"].eq(True)
    result["tax_rate_assumed"] = assumed_active.groupby(by_point).any().astype("bool")
    mixed = currencies.nunique() > 1
    if mixed.any():
        logger.warning(
            "%d charging points with mixed currencies on %s, e.g. evse_id=%s",
            mixed.sum(),
            day,
            mixed[mixed].index.get_level_values("evse_id")[0],
        )
        result.loc[mixed, _OUTPUT_AMOUNTS] = float("nan")
        result.loc[mixed, "currency"] = None
        result.loc[mixed, "tax_rate_assumed"] = False
    result["price_change_count"] = _change_count(timeline).astype("int64")
    return result.reset_index()[DAILY_PRICE_COLUMNS]
