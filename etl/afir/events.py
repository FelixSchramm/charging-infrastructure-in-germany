"""Reconstruct per-offer charging-point state from AFIR snapshots and deltas."""

from __future__ import annotations

import logging
from collections import Counter, defaultdict, deque
from collections.abc import Iterable, Iterator
from hashlib import sha256
from itertools import groupby
from typing import Any, NamedTuple

import pandas as pd

from etl.afir.status import to_status_class

logger = logging.getLogger(__name__)

_PRICE_COLUMNS = ["price_kwh", "price_minute", "price_session", "currency"]
_POINT_COLUMNS = [
    "evse_id",
    "refill_point_idg",
    "offer_id",
    "ts",
    "status_class",
    "raw_status",
    *_PRICE_COLUMNS,
]
EVENT_COLUMNS = [*_POINT_COLUMNS, "source"]
STATE_COLUMNS = [*_POINT_COLUMNS, "valid"]


class _Prices(NamedTuple):
    """Keep missing values comparable across static, dynamic, and carry-in rows."""

    price_kwh: float | None = None
    price_minute: float | None = None
    price_session: float | None = None
    currency: str | None = None


class _StaticPoint(NamedTuple):
    """Store the EVSE identifier and the selected ad-hoc tariff for a point."""

    evse_id: str | None = None
    rate_id: str | None = None
    prices: _Prices = _Prices()


class _State(NamedTuple):
    """Store the last observation and chain validity for a charging point."""

    evse_id: str | None
    ts: pd.Timestamp
    status_class: str
    raw_status: str | None
    prices: _Prices
    valid: bool


def _read_prices(row: Any) -> _Prices:
    """Read the four price fields, normalizing pandas nulls to ``None``.

    :param row: a static tariff, dynamic rate update, or carry-in row
    :return: comparable price fields
    """
    values = (row.price_kwh, row.price_minute, row.price_session, row.currency)
    return _Prices(*(value if pd.notna(value) else None for value in values))


def _static_points(
    sites: pd.DataFrame, rates: pd.DataFrame
) -> tuple[dict[str, dict[str, _StaticPoint]], dict[str, _StaticPoint | None]]:
    """Index points by static offer and by unambiguous point identifier.

    The output has one price per component. Repeated rows of the first ad-hoc
    tariff (for example connectors or price windows) only seed a field when
    they agree on its value.

    :param sites: parsed static charging points
    :param rates: parsed static ad-hoc tariffs
    :return: points by static offer and points by ID across static offers
    """
    tariffs: dict[tuple[str, str], tuple[str | None, _Prices]] = {}
    for row in rates.itertuples(index=False):
        if pd.isna(row.refill_point_idg):
            continue
        key = (row.offer_id, row.refill_point_idg)
        rate_id = row.energy_rate_idg if pd.notna(row.energy_rate_idg) else None
        prices = _read_prices(row)
        first_id, first_prices = tariffs.setdefault(key, (rate_id, prices))
        if rate_id == first_id and first_prices != prices:
            tariffs[key] = (
                first_id,
                _Prices(
                    *(
                        initial if initial == candidate else None
                        for initial, candidate in zip(first_prices, prices, strict=True)
                    )
                ),
            )

    by_offer: dict[str, dict[str, _StaticPoint]] = defaultdict(dict)
    by_id: dict[str, _StaticPoint | None] = {}
    for row in sites.itertuples(index=False):
        point_id = row.refill_point_idg
        if pd.isna(point_id) or point_id in by_offer[row.offer_id]:
            continue
        rate_id, prices = tariffs.get((row.offer_id, point_id), (None, _Prices()))
        point = _StaticPoint(
            row.evse_id if pd.notna(row.evse_id) else None, rate_id, prices
        )
        by_offer[row.offer_id][point_id] = point
        by_id[point_id] = point if point_id not in by_id else None
    return by_offer, by_id


def _merge_prices(previous: _Prices, update: _Prices) -> _Prices:
    """Apply a sparse price update while keeping all amounts in one currency.

    :param previous: current price fields
    :param update: supplied fields of the matching ad-hoc tariff update
    :return: effective price fields after the update
    """
    if previous.currency and update.currency and previous.currency != update.currency:
        return update
    return _Prices(
        *(
            new if new is not None else old
            for old, new in zip(previous, update, strict=True)
        )
    )


def _timeline(
    packages: Iterable[tuple[pd.DataFrame, dict[str, Any]]],
    gaps: pd.DataFrame | None,
) -> Iterator[tuple[str, str, pd.Timestamp, pd.Timestamp | None, pd.DataFrame | None]]:
    """Insert gap starts into each offer's package stream in arrival order.

    :param packages: parsed packages in raw input order
    :param gaps: gap intervals from :mod:`etl.afir.coverage`
    :return: items with offer, source, arrival time, publication time, and rows
    """
    pending: dict[str, deque[pd.Timestamp]] = defaultdict(deque)
    if gaps is not None and not gaps.empty:
        for gap in gaps.sort_values("gap_start").itertuples(index=False):
            pending[gap.offer_id].append(gap.gap_start)

    for rows, info in packages:
        source = info["exchange_kind"]
        if rows.empty or source not in ("snapshot", "delta"):
            continue
        offer_id = rows["offer_id"].iat[0]
        published_at = info.get("publication_time")
        # Fetchlog gaps are on the collector clock. The parser's metadata alone
        # can place a package only approximately if the feed is backlogged.
        arrived_at = info.get("fetched_at") or published_at or rows["observed_at"].max()
        arrived_at = pd.to_datetime(arrived_at, utc=True)
        offer_gaps = pending[offer_id]
        while offer_gaps and offer_gaps[0] <= arrived_at:
            yield offer_id, "gap", offer_gaps.popleft(), None, None
        yield offer_id, source, arrived_at, published_at, rows

    for offer_id, offer_gaps in pending.items():
        for gap_start in offer_gaps:
            yield offer_id, "gap", gap_start, None, None


def _output_row(offer_id: str, point_id: str, state: _State) -> tuple:
    """Build the shared event and carry-out columns from one point's state.

    :param offer_id: dynamic offer identifier
    :param point_id: internal charging point ID
    :param state: point state at the event or at the end of the stream
    :return: row values before the source or validity column
    """
    return (
        state.evse_id,
        point_id,
        offer_id,
        state.ts,
        state.status_class,
        state.raw_status,
        *state.prices,
    )


def _frame(rows: Iterable[tuple], columns: list[str]) -> pd.DataFrame:
    """Create a typed output frame, including for an empty stream.

    :param rows: event or state row values
    :param columns: event or state column names
    :return: frame with UTC timestamps and nullable price values
    """
    frame = pd.DataFrame(rows, columns=columns, dtype=object)
    frame["ts"] = pd.to_datetime(frame["ts"], utc=True).astype("datetime64[ns, UTC]")
    types = dict.fromkeys(_PRICE_COLUMNS[:-1], "float64")
    if "valid" in columns:
        types["valid"] = "bool"
    return frame.astype(types)


def build_events(
    packages: Iterable[tuple[pd.DataFrame, dict[str, Any]]],
    sites: pd.DataFrame,
    rates: pd.DataFrame,
    carry_in: pd.DataFrame | None,
    *,
    gaps: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Build state changes and the final state per dynamic offer and point.

    :param packages: ``parse_dynamic`` results in raw input order, optionally
        with a raw record's ``fetched_at`` in the package metadata
    :param sites: static charging points from ``parse_static``
    :param rates: static ad-hoc tariffs from ``parse_static``
    :param carry_in: previous final state, or ``None`` on the first day
    :param gaps: optional gap intervals from ``coverage.gaps``
    :return: ``(events, carry_out)`` with :data:`EVENT_COLUMNS` and
        :data:`STATE_COLUMNS` respectively
    """
    by_offer, by_id = _static_points(sites, rates)
    states: dict[str, dict[str, _State]] = defaultdict(dict)
    events: list[tuple] = []
    last_gap: dict[str, pd.Timestamp] = {}
    seen: dict[str, set[bytes]] = defaultdict(set)
    unmatched: dict[str, set[str]] = defaultdict(set)
    missing_id: Counter[str] = Counter()

    if carry_in is not None:
        for row in carry_in.itertuples(index=False):
            point = by_offer.get(row.offer_id, {}).get(
                row.refill_point_idg, by_id.get(row.refill_point_idg)
            )
            states[row.offer_id][row.refill_point_idg] = _State(
                point.evse_id if point else None,
                row.ts,
                row.status_class,
                row.raw_status if pd.notna(row.raw_status) else None,
                _read_prices(row),
                row.valid,
            )

    for offer_id, source, arrived_at, published_at, rows in _timeline(packages, gaps):
        offer_state = states[offer_id]
        offer_sites = by_offer.get(offer_id, {})
        if rows is None:
            last_gap[offer_id] = arrived_at
            seen[offer_id].clear()
            for point_id in dict.fromkeys([*offer_state, *offer_sites]):
                previous = offer_state.get(point_id)
                point = offer_sites.get(point_id, by_id.get(point_id)) or _StaticPoint()
                state = _State(
                    point.evse_id,
                    arrived_at,
                    "unknown",
                    "unknown",
                    previous.prices if previous else point.prices,
                    False,
                )
                offer_state[point_id] = state
                events.append((*_output_row(offer_id, point_id, state), source))
            continue

        observations = list(rows.itertuples(index=False))
        # Keep a compact signature so a later repeat cannot undo a newer delta.
        signature = sha256(repr((source, published_at, observations)).encode()).digest()
        if signature in seen[offer_id]:
            continue
        seen[offer_id].add(signature)

        for (point_id, raw_status, observed_at), updates in groupby(
            observations,
            key=lambda row: (
                row.refill_point_idg,
                row.raw_status if pd.notna(row.raw_status) else None,
                row.observed_at,
            ),
        ):
            if pd.isna(point_id):
                missing_id[offer_id] += 1
                continue
            point = offer_sites.get(point_id, by_id.get(point_id))
            if point is None:
                unmatched[offer_id].add(point_id)
                point = _StaticPoint()

            previous = offer_state.get(point_id)
            prices = previous.prices if previous else point.prices
            for update in updates:
                rate_id = update.energy_rate_idg
                if pd.notna(rate_id) and rate_id == point.rate_id:
                    prices = _merge_prices(prices, _read_prices(update))

            if raw_status is None and previous is not None and source == "delta":
                raw_status = previous.raw_status
            status_class = to_status_class(raw_status)
            valid = source == "snapshot" or (previous is not None and previous.valid)
            status_changed = previous is None or previous.status_class != status_class
            prices_changed = previous is not None and previous.prices != prices
            revalidated = valid and previous is not None and not previous.valid

            ts = observed_at
            if revalidated:
                ts = max(observed_at, arrived_at, previous.ts)
            elif prices_changed and not status_changed:
                ts = published_at or observed_at
            gap_start = last_gap.get(offer_id)
            if gap_start is not None and ts < gap_start:
                ts = max(arrived_at, gap_start)
            changed = status_changed or prices_changed or revalidated
            if not changed and previous.raw_status == raw_status:
                ts = max(ts, previous.ts)
            state = _State(point.evse_id, ts, status_class, raw_status, prices, valid)
            offer_state[point_id] = state
            if changed:
                events.append((*_output_row(offer_id, point_id, state), source))

    for offer_id, point_ids in unmatched.items():
        logger.warning(
            "%d charging points without static master data for offer_id=%s",
            len(point_ids),
            offer_id,
        )
    for offer_id, count in missing_id.items():
        logger.warning(
            "Skipped %d observations without refill_point_idg for offer_id=%s",
            count,
            offer_id,
        )

    carry_out = (
        (*_output_row(offer_id, point_id, state), state.valid)
        for offer_id, points in states.items()
        for point_id, state in points.items()
    )
    return _frame(events, EVENT_COLUMNS), _frame(carry_out, STATE_COLUMNS)
