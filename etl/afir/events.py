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

_PRICE_AMOUNT_COLUMNS = ["price_kwh", "price_minute", "price_session"]
_PRICE_COLUMNS = [*_PRICE_AMOUNT_COLUMNS, "currency", "tax_rate_assumed"]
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
STATE_COLUMNS = [*_POINT_COLUMNS, "valid", "energy_rate_idg"]
_CARRY_ATTR = "afir_events"


class _Prices(NamedTuple):
    """Keep missing values comparable across static, dynamic, and carry-in rows."""

    price_kwh: float | None = None
    price_minute: float | None = None
    price_session: float | None = None
    currency: str | None = None
    tax_rate_assumed: bool = False


class _StaticPoint(NamedTuple):
    """Store the EVSE identifier and ad-hoc prices by tariff ID for a point."""

    evse_id: str | None
    rates: dict[str | None, _Prices]

    @property
    def default_rate_id(self) -> str | None:
        """Return the ID of the first ad-hoc tariff, if it has one."""
        return next(iter(self.rates), None)


_EMPTY_STATIC_POINT = _StaticPoint(None, {})


class _State(NamedTuple):
    """Store the last observation and chain validity for a charging point."""

    evse_id: str | None
    ts: pd.Timestamp
    status_class: str
    raw_status: str | None
    prices: _Prices
    valid: bool
    rate_id: str | None


def _read_prices(row: Any) -> _Prices:
    """Read the price fields and VAT-fallback flag, normalizing nulls to ``None``.

    Missing ``tax_rate_assumed`` (such as in pre-#134 carry-in files) defaults
    to ``False``.

    :param row: a static tariff, dynamic rate update, or carry-in row
    :return: comparable price fields
    """
    values = (row.price_kwh, row.price_minute, row.price_session, row.currency)
    raw_assumed = getattr(row, "tax_rate_assumed", False)
    assumed = bool(raw_assumed) if pd.notna(raw_assumed) else False
    return _Prices(*(value if pd.notna(value) else None for value in values), assumed)


def _static_points(sites: pd.DataFrame, rates: pd.DataFrame) -> tuple[
    dict[str, dict[str, _StaticPoint]],
    dict[str, _StaticPoint | None],
    dict[str, dict[str, _StaticPoint]],
]:
    """Index points for offer matching, point ID matching, and gap coverage.

    Repeated rows of one ad-hoc tariff (for example price windows) only seed
    a component when they agree on its value.

    :param sites: parsed static charging points
    :param rates: parsed static ad-hoc tariffs
    :return: points by static offer, by unambiguous point ID, and by table ID
    """
    tariffs: dict[tuple[str, str], dict[str | None, _Prices]] = defaultdict(dict)
    for row in rates.itertuples(index=False):
        if pd.isna(row.refill_point_idg):
            continue
        point_rates = tariffs[row.offer_id, row.refill_point_idg]
        rate_id = row.energy_rate_idg if pd.notna(row.energy_rate_idg) else None
        prices = _read_prices(row)
        existing = point_rates.setdefault(rate_id, prices)
        if existing != prices:
            merged = tuple(
                initial if initial == candidate else None
                for initial, candidate in zip(existing[:4], prices[:4], strict=True)
            )
            has_amount = any(v is not None for v in merged[:3])
            assumed = (
                (existing.tax_rate_assumed or prices.tax_rate_assumed)
                if has_amount
                else False
            )
            point_rates[rate_id] = _Prices(*merged, assumed)

    by_offer: dict[str, dict[str, _StaticPoint]] = defaultdict(dict)
    by_id: dict[str, _StaticPoint | None] = {}
    by_table: dict[str, dict[str, _StaticPoint]] = defaultdict(dict)
    for row in sites.itertuples(index=False):
        point_id = row.refill_point_idg
        if pd.isna(point_id):
            continue
        offer_points = by_offer[row.offer_id]
        point = offer_points.get(point_id)
        if point is None:
            point = _StaticPoint(
                row.evse_id if pd.notna(row.evse_id) else None,
                tariffs.get((row.offer_id, point_id), {}),
            )
            offer_points[point_id] = point
            by_id[point_id] = point if point_id not in by_id else None
        table_id = getattr(row, "table_idg", None)
        if pd.notna(table_id):
            by_table[table_id].setdefault(point_id, point)
    return by_offer, by_id, by_table


def _merge_prices(previous: _Prices, update: _Prices) -> _Prices:
    """Apply a sparse price update while keeping all amounts in one currency.

    :param previous: current price fields
    :param update: supplied fields of the matching ad-hoc tariff update
    :return: effective price fields after the update
    """
    if previous.currency and update.currency and previous.currency != update.currency:
        return update
    merged = tuple(
        new if new is not None else old
        for old, new in zip(previous[:4], update[:4], strict=True)
    )
    update_has_amount = any(v is not None for v in update[:3])
    if not update_has_amount:
        assumed = previous.tax_rate_assumed
    elif update.tax_rate_assumed:
        assumed = True
    elif all(
        new is not None or merged_val is None
        for new, merged_val in zip(update[:3], merged[:3], strict=True)
    ):
        assumed = False
    else:
        assumed = previous.tax_rate_assumed
    return _Prices(*merged, assumed)


def _update_point_prices(
    point: _StaticPoint,
    previous: _State | None,
    revalidated: bool,
    updates: Iterable[Any],
) -> tuple[str | None, _Prices]:
    """Select a tariff and apply its referenced price updates.

    :param point: static point with its ad-hoc tariffs
    :param previous: state of the point before this package, if available
    :param revalidated: whether a snapshot is restoring validity
    :param updates: dynamic rows for this point and observation
    :return: active tariff ID and effective prices
    """
    previous_rate = previous.rate_id if previous else None
    previous_prices = previous.prices if previous else _Prices()
    if not point.rates:
        return previous_rate, previous_prices

    rate_id = previous_rate
    if revalidated or rate_id not in point.rates:
        rate_id = point.default_rate_id
    matching = [
        row
        for row in updates
        if pd.notna(row.energy_rate_idg) and row.energy_rate_idg in point.rates
    ]
    # Each point has one effective price. Keep its selected tariff if the
    # package updates it, otherwise let the first matching reference select it.
    if matching and all(row.energy_rate_idg != rate_id for row in matching):
        rate_id = matching[0].energy_rate_idg

    prices = previous_prices
    if revalidated or rate_id != previous_rate or prices == _Prices():
        prices = point.rates[rate_id]
    for row in matching:
        if row.energy_rate_idg == rate_id:
            prices = _merge_prices(prices, _read_prices(row))
    return rate_id, prices


def _timeline(
    packages: Iterable[tuple[pd.DataFrame, dict[str, Any]]],
    gaps: pd.DataFrame | None,
) -> Iterator[tuple[str, str, pd.Timestamp, dict[str, Any], pd.DataFrame | None]]:
    """Insert gap starts into each offer's package stream in arrival order.

    :param packages: parsed packages in raw input order
    :param gaps: gap intervals from :mod:`etl.afir.coverage`
    :return: items with offer, source, arrival time, package metadata, and rows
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
        # Older parsed packages may only carry provider timestamps.
        arrived_at = info.get("fetched_at") or published_at or rows["observed_at"].max()
        arrived_at = pd.to_datetime(arrived_at, utc=True)
        offer_gaps = pending[offer_id]
        while offer_gaps and offer_gaps[0] <= arrived_at:
            yield offer_id, "gap", offer_gaps.popleft(), info, None
        yield offer_id, source, arrived_at, info, rows

    for offer_id, offer_gaps in pending.items():
        for gap_start in offer_gaps:
            yield offer_id, "gap", gap_start, {}, None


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
    types: dict[str, str] = {
        **dict.fromkeys(_PRICE_AMOUNT_COLUMNS, "float64"),
        "tax_rate_assumed": "bool",
    }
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

    :param packages: ``parse_dynamic`` results in raw input order
    :param sites: static charging points from ``parse_static``
    :param rates: static ad-hoc tariffs from ``parse_static``
    :param carry_in: previous final state, including its per-offer metadata,
        or ``None`` on the first day
    :param gaps: optional gap intervals from ``coverage.gaps``
    :return: ``(events, carry_out)`` with :data:`EVENT_COLUMNS` and
        :data:`STATE_COLUMNS` respectively
    """
    by_offer, by_id, by_table = _static_points(sites, rates)
    states: dict[str, dict[str, _State]] = defaultdict(dict)
    events: list[tuple] = []
    carry_metadata = carry_in.attrs.get(_CARRY_ATTR, {}) if carry_in is not None else {}
    last_gap = {
        offer_id: pd.Timestamp(ts)
        for offer_id, ts in carry_metadata.get("last_gap", {}).items()
    }
    # Replays are checked against the previous run only, and only this run's
    # hashes are carried on, so gap-free offers cannot grow the carry daily.
    carried_hashes = {
        offer_id: set(hashes)
        for offer_id, hashes in carry_metadata.get("payload_hashes", {}).items()
    }
    seen: dict[str, set[str]] = defaultdict(set)
    offer_tables = dict(carry_metadata.get("table_references", {}))
    unmatched: dict[str, set[str]] = defaultdict(set)
    missing_id: Counter[str] = Counter()

    if carry_in is not None:
        legacy_carry = "energy_rate_idg" not in carry_in.columns
        for row in carry_in.itertuples(index=False):
            rate_id = getattr(row, "energy_rate_idg", None)
            if legacy_carry:
                point = by_offer.get(row.offer_id, {}).get(
                    row.refill_point_idg, by_id.get(row.refill_point_idg)
                )
                rate_id = point.default_rate_id if point else None
            states[row.offer_id][row.refill_point_idg] = _State(
                row.evse_id if pd.notna(row.evse_id) else None,
                row.ts,
                row.status_class,
                row.raw_status if pd.notna(row.raw_status) else None,
                _read_prices(row),
                row.valid,
                rate_id if pd.notna(rate_id) else None,
            )

    for offer_id, source, arrived_at, info, rows in _timeline(packages, gaps):
        offer_state = states[offer_id]
        offer_sites = by_offer.get(offer_id, {})
        table_references = info.get("table_references", ())
        if rows is None:
            last_gap[offer_id] = arrived_at
            seen[offer_id].clear()
            carried_hashes.pop(offer_id, None)
            # A leading gap can use the next package if the offer's table is
            # still unknown. A trailing gap uses the last recorded reference.
            gap_sites = {
                point_id: point
                for table_id in offer_tables.get(offer_id, table_references)
                for point_id, point in by_table.get(table_id, {}).items()
            } or offer_sites
            for point_id in dict.fromkeys([*offer_state, *gap_sites]):
                previous = offer_state.get(point_id)
                point = (
                    gap_sites.get(point_id)
                    or offer_sites.get(point_id, by_id.get(point_id))
                    or _EMPTY_STATIC_POINT
                )
                evse_id = point.evse_id
                rate_id = point.default_rate_id
                prices = point.rates.get(rate_id, _Prices())
                if previous is not None:
                    evse_id = evse_id or previous.evse_id
                    rate_id = previous.rate_id
                    prices = previous.prices
                state = _State(
                    evse_id, arrived_at, "unknown", "unknown", prices, False, rate_id
                )
                offer_state[point_id] = state
                events.append((*_output_row(offer_id, point_id, state), source))
            continue

        published_at = info.get("publication_time")
        observations = list(rows.itertuples(index=False))
        signature = info.get("payload_hash")
        if signature is None:
            signature = sha256(
                repr((source, published_at, observations)).encode()
            ).hexdigest()
        if signature in seen[offer_id] or signature in carried_hashes.get(offer_id, ()):
            continue
        seen[offer_id].add(signature)
        if table_references:
            offer_tables[offer_id] = list(table_references)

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
                point = _EMPTY_STATIC_POINT

            previous = offer_state.get(point_id)
            if raw_status is None and previous is not None and source == "delta":
                raw_status = previous.raw_status
            status_class = to_status_class(raw_status)
            valid = source == "snapshot" or (previous is not None and previous.valid)
            revalidated = valid and previous is not None and not previous.valid
            rate_id, prices = _update_point_prices(
                point, previous, revalidated, updates
            )
            # Compare the raw status, not the class: a change within a class
            # (reserved -> charging) is a status change too, which the daily
            # occupancy count (#80) needs.
            status_changed = previous is None or previous.raw_status != raw_status
            prices_changed = previous is not None and previous.prices != prices

            ts = observed_at
            if revalidated:
                ts = max(observed_at, arrived_at, previous.ts)
            elif prices_changed and not status_changed:
                ts = published_at or observed_at
            gap_start = last_gap.get(offer_id)
            if gap_start is not None and ts < gap_start:
                ts = max(arrived_at, gap_start)
            changed = status_changed or prices_changed or revalidated
            if not changed:
                ts = max(ts, previous.ts)
            state = _State(
                point.evse_id, ts, status_class, raw_status, prices, valid, rate_id
            )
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

    carry_out = _frame(
        (
            (*_output_row(offer_id, point_id, state), state.valid, state.rate_id)
            for offer_id, points in states.items()
            for point_id, state in points.items()
        ),
        STATE_COLUMNS,
    )
    # Keep one copy per offer in JSON-compatible Parquet metadata.
    carry_out.attrs[_CARRY_ATTR] = {
        "last_gap": {offer_id: ts.isoformat() for offer_id, ts in last_gap.items()},
        "payload_hashes": {
            offer_id: sorted(hashes) for offer_id, hashes in seen.items()
        },
        "table_references": offer_tables,
    }
    return _frame(events, EVENT_COLUMNS), carry_out
