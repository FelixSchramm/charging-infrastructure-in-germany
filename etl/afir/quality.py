"""Quality report per offer and day (#89).

Shows which operators deliver usable data: how many charging points an offer
reports, how well the feed covered the day, how much of the data lacks master
data, an EVSE-ID or a price, and how healthy the feed was at the end of the
day. :func:`build_day` collects the per-offer stream counts while it
processes the offers, calls :func:`build_quality` once all outputs of the day
exist, writes the result with :func:`write_quality` and logs the weakest
offers with :func:`log_worst_offers`. A re-run replaces the day's partition.
"""

from __future__ import annotations

import json
import logging
from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pandas as pd
import pyarrow as pa

from etl.afir.coverage import _parse_run_at, day_bounds_utc
from etl.afir.output import _as_date, _replace_partition
from etl.afir.parser.parse_static import EVSE_ID_SOURCE_FALLBACK
from etl.afir.status import STATUS_CLASSES

__all__ = [
    "QUALITY_SCHEMA",
    "WORST_OFFER_COUNT",
    "build_quality",
    "log_worst_offers",
    "stream_facts",
    "write_quality",
]

logger = logging.getLogger(__name__)

_QUALITY_FILE = "quality.parquet"
# Number of offers named in the log line at the end of a day.
WORST_OFFER_COUNT = 5
_MINUTE_COLUMNS = [f"{status}_min" for status in STATUS_CLASSES]
_PRICE_AMOUNTS = ["price_kwh_time_weighted", "price_minute", "price_session"]
# Runs that did not drain the feed cleanly (backlog, or offer not available).
_TROUBLED_OUTCOMES = frozenset({"limit", "unavailable"})

# One row per dynamic offer and day. Counts of charging points are distinct
# points; ``*_pct`` columns are percentages from 0 to 100 like in ``afir_daily``.
QUALITY_SCHEMA = pa.schema(
    [
        pa.field("date", pa.date32(), nullable=False),
        pa.field("offer_id", pa.string(), nullable=False),
        pa.field("evse_count", pa.int32(), nullable=False),
        pa.field("mean_coverage_pct", pa.float64()),
        pa.field("unknown_pct", pa.float64()),
        pa.field("event_count", pa.int64(), nullable=False),
        pa.field("points_without_price", pa.int32(), nullable=False),
        pa.field("skipped_price_count", pa.int64(), nullable=False),
        pa.field("skipped_price_types", pa.string()),
        pa.field("status_without_master", pa.int32(), nullable=False),
        pa.field("points_without_evse_id", pa.int32(), nullable=False),
        pa.field("evse_id_fallback_pct", pa.float64()),
        pa.field("station_id_bnetza_pct", pa.float64()),
        pa.field("planned_points", pa.int32(), nullable=False),
        pa.field("removed_points", pa.int32(), nullable=False),
        pa.field("snapshot_count", pa.int32(), nullable=False),
        pa.field("delta_count", pa.int32(), nullable=False),
        pa.field("snapshots_without_container", pa.int32(), nullable=False),
        pa.field("limit_unavailable_pct", pa.float64()),
        pa.field("minutes_since_data", pa.int32()),
    ]
)


def _points_with_status(frames: Iterable[pd.DataFrame], status: str) -> int:
    """Count the distinct points that reported ``status`` in any of ``frames``.

    :param frames: tables with ``refill_point_idg`` and ``raw_status``
    :param status: raw DATEX II status value, for example ``planned``
    :return: number of distinct ``refill_point_idg`` values
    """
    point_ids: set[str] = set()
    for frame in frames:
        point_ids.update(frame.loc[frame["raw_status"] == status, "refill_point_idg"])
    return len(point_ids)


def stream_facts(
    events: pd.DataFrame,
    carry_in: pd.DataFrame | None,
    snapshots: int,
    deltas: int,
    snapshots_without_container: int = 0,
    skipped_price_types: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """Collect the quality counts that only exist while one offer is streamed.

    The events of an offer are dropped after it was processed to keep memory
    bounded, so :func:`build_day` calls this once per offer and keeps the few
    numbers. A point counts as ``planned`` or ``removed`` if it reported that
    status in an event of the day or in the carry-in, so a point that stays
    ``planned`` all day without a new event is still seen.

    :param events: ``build_events`` events of the offer
    :param carry_in: end state of the previous day for the offer, or ``None``
    :param snapshots: number of parsed snapshot packages of the offer
    :param deltas: number of parsed delta packages of the offer
    :param snapshots_without_container: subset of ``snapshots`` parsed from
        dynamic packages without a ``messageContainer``
    :param skipped_price_types: optional mapping ``price_type -> count`` of
        unsupported price entries skipped while parsing dynamic packages
    :return: ``event_count``, ``planned_points``, ``removed_points``,
        ``snapshot_count``, ``delta_count``, ``snapshots_without_container``
        and ``skipped_price_types``
    """
    frames = [events] if carry_in is None else [events, carry_in]
    cleaned_skipped = {
        str(price_type): int(count)
        for price_type, count in sorted((skipped_price_types or {}).items())
        if int(count) > 0
    }
    return {
        "event_count": len(events),
        "planned_points": _points_with_status(frames, "planned"),
        "removed_points": _points_with_status(frames, "removed"),
        "snapshot_count": snapshots,
        "delta_count": deltas,
        "snapshots_without_container": snapshots_without_container,
        "skipped_price_types": cleaned_skipped,
    }


def _feed_stats(
    fetchlog: Iterable[Mapping[str, Any]], start_utc: datetime, end_utc: datetime
) -> dict[str, dict[str, Any]]:
    """Scan the fetch log once for the health of each dynamic feed.

    Counts the collector runs of each offer and those that ended with ``limit``
    or ``unavailable``, and finds the last run (or push heartbeat) that stored
    packages. Static subscriptions and records outside the day are ignored,
    as in :mod:`etl.afir.coverage`.

    :param fetchlog: iterable of fetch log record mappings
    :param start_utc: inclusive UTC start of the Berlin day
    :param end_utc: exclusive UTC end of the Berlin day
    :return: ``{offer_id: {"runs", "troubled", "last_data"}}`` where
        ``last_data`` is a UTC ``datetime`` or ``None``
    """
    runs: Counter[str] = Counter()
    troubled: Counter[str] = Counter()
    last_data: dict[str, datetime] = {}

    def note_data(offer_id: str, packages: object, run_at: datetime) -> None:
        """Remember ``run_at`` as the latest data time if packages were stored."""
        if isinstance(packages, int) and packages > 0:
            last_data[offer_id] = max(run_at, last_data.get(offer_id, run_at))

    for record in fetchlog:
        if not isinstance(record, Mapping):
            continue
        run_at = _parse_run_at(record.get("run_at"))
        if run_at is None or not (start_utc <= run_at < end_utc):
            continue

        if record.get("source") == "receiver":
            heartbeat = record.get("packages")
            if isinstance(heartbeat, Mapping):
                for offer_id, packages in heartbeat.items():
                    if isinstance(offer_id, str) and offer_id.strip():
                        note_data(offer_id.strip(), packages, run_at)
            continue

        results = record.get("results")
        if not isinstance(results, list):
            continue
        for entry in results:
            if not isinstance(entry, Mapping) or entry.get("kind") == "stat":
                continue
            offer_id = entry.get("offer_id")
            if not isinstance(offer_id, str) or not offer_id.strip():
                continue
            offer_id = offer_id.strip()
            runs[offer_id] += 1
            if entry.get("final_outcome") in _TROUBLED_OUTCOMES:
                troubled[offer_id] += 1
            note_data(offer_id, entry.get("packages"), run_at)

    return {
        offer_id: {
            "runs": runs[offer_id],
            "troubled": troubled[offer_id],
            "last_data": last_data.get(offer_id),
        }
        for offer_id in set(runs) | set(last_data)
    }


def _master_rows(
    sites: pd.DataFrame, offer_id: str, point_ids: pd.Series
) -> pd.DataFrame:
    """Find the master-data row of each point of a dynamic offer.

    Resolves a point like :func:`etl.afir.events.build_events` does: a row of
    the offer itself wins, otherwise the point ID must be defined by exactly
    one static offer. Dynamic and static data usually come from different
    offers, so this is the only link between them.

    :param sites: ``afir_sites`` rows of all static offers
    :param offer_id: dynamic offer identifier
    :param point_ids: ``refill_point_idg`` values of the points of the offer
    :return: at most one ``sites`` row per point ID
    """
    found = sites.loc[sites["refill_point_idg"].isin(point_ids)].copy()
    found["own"] = found["offer_id"] == offer_id
    defined_by = found.groupby("refill_point_idg")["offer_id"].transform("nunique")
    found = found.loc[found["own"] | (defined_by == 1)]
    return found.sort_values("own", ascending=False, kind="stable").drop_duplicates(
        "refill_point_idg"
    )


def _percent(part: float, whole: float) -> float | None:
    """Return ``part`` as a percentage of ``whole``.

    :param part: numerator
    :param whole: denominator
    :return: percentage, or ``None`` if ``whole`` is zero
    """
    return 100.0 * part / whole if whole else None


def build_quality(
    day: date | str,
    facts: Mapping[str, Mapping[str, Any]],
    daily: pd.DataFrame,
    state: pd.DataFrame,
    sites: pd.DataFrame,
    fetchlog: Iterable[Mapping[str, Any]],
    *,
    static_skipped_price_types: Mapping[str, Mapping[str, int]] | None = None,
) -> pd.DataFrame:
    """Compute the quality row of each dynamic offer for one Berlin day.

    - ``evse_count``, ``mean_coverage_pct``, ``unknown_pct`` (share of all
      minutes of the offer's points spent ``unknown``) and
      ``points_without_price`` (no kWh, minute or session price) come from the
      ``afir_daily`` rows of the offer.
    - ``skipped_price_count`` and ``skipped_price_types`` (JSON object mapping
      unsupported ``priceType`` to count, or ``None`` when zero) combine the
      skipped dynamic ``energyRateUpdate`` price entries from
      :func:`stream_facts` with the skipped static tariff price entries of the
      offer's linked static offer(s).
    - ``status_without_master`` counts the points of the offer's end state
      without a master-data row, ``points_without_evse_id`` those with a row
      but no EVSE-ID, ``evse_id_fallback_pct`` the share of resolved EVSE-IDs
      obtained from the untyped ``externalIdentifier`` fallback (``None``
      without resolved EVSE-IDs or provenance metadata), and
      ``station_id_bnetza_pct`` the share of the matched points whose
      ``station_id_bnetza`` was found in the BNetzA register (``None`` without
      register or master data).
    - ``event_count``, ``planned_points``, ``removed_points``,
      ``snapshot_count``, ``delta_count`` and ``snapshots_without_container``
      come from :func:`stream_facts`.
    - ``limit_unavailable_pct`` is the share of the day's collector runs that
      ended with ``limit`` or ``unavailable``, ``minutes_since_data`` the time
      from the last run (or push heartbeat) that stored packages to the end of
      the day. Both are ``None`` without a fetch log entry or data.

    :param day: calendar date in ``Europe/Berlin`` (``date`` or ISO string)
    :param facts: :func:`stream_facts` result per dynamic offer; its keys are
        the offers of the report
    :param daily: ``afir_daily`` rows of the day, all offers
    :param state: end state of the day (``carry_out`` of all offers)
    :param sites: enriched ``afir_sites`` snapshot of the day
    :param fetchlog: fetch log records of the day (:func:`load_fetchlog`)
    :param static_skipped_price_types: optional mapping
        ``static_offer_id -> {price_type: count}`` collected while parsing
        static master data
    :return: one row per offer with the columns of :data:`QUALITY_SCHEMA`,
        sorted by ``offer_id``
    """
    partition_day = _as_date(day)
    start_utc, end_utc = day_bounds_utc(partition_day)
    feed = _feed_stats(fetchlog, start_utc, end_utc)

    rows: list[dict[str, Any]] = []
    for offer_id in sorted(facts):
        offer_daily = daily.loc[daily["offer_id"] == offer_id]
        minutes = offer_daily[_MINUTE_COLUMNS].sum()
        coverage = offer_daily["coverage_pct"].mean()
        priced = offer_daily[_PRICE_AMOUNTS].notna().any(axis=1)

        point_ids = state.loc[state["offer_id"] == offer_id, "refill_point_idg"]
        master = _master_rows(sites, offer_id, point_ids)
        matched = master["match_method"]
        station_hits = int((matched == "station_id").sum())
        if "evse_id_source" in master.columns:
            evse_sources = master.loc[
                master["evse_id"].notna(), "evse_id_source"
            ].dropna()
            fallback_hits = int((evse_sources == EVSE_ID_SOURCE_FALLBACK).sum())
            evse_id_fallback_pct = _percent(fallback_hits, len(evse_sources))
        else:
            evse_id_fallback_pct = None

        skipped: Counter[str] = Counter()
        dyn_skipped = facts[offer_id].get("skipped_price_types")
        if isinstance(dyn_skipped, Mapping):
            for price_type, count in dyn_skipped.items():
                if int(count) > 0:
                    skipped[str(price_type)] += int(count)
        if static_skipped_price_types:
            linked_static = set(master["offer_id"].dropna().astype(str))
            if offer_id in static_skipped_price_types:
                linked_static.add(offer_id)
            for stat_offer_id in sorted(linked_static):
                stat_counts = static_skipped_price_types.get(stat_offer_id)
                if isinstance(stat_counts, Mapping):
                    for price_type, count in stat_counts.items():
                        if int(count) > 0:
                            skipped[str(price_type)] += int(count)
        skipped_price_count = int(sum(skipped.values()))
        skipped_price_types_json = (
            json.dumps(dict(sorted(skipped.items())), separators=(",", ":"))
            if skipped_price_count > 0
            else None
        )

        offer_feed = feed.get(offer_id, {})
        last_data = offer_feed.get("last_data")
        rows.append(
            {
                "date": partition_day,
                "offer_id": offer_id,
                "evse_count": len(offer_daily),
                "mean_coverage_pct": None if pd.isna(coverage) else float(coverage),
                "unknown_pct": _percent(minutes["unknown_min"], minutes.sum()),
                "snapshots_without_container": 0,
                **facts[offer_id],
                "points_without_price": int((~priced).sum()),
                "skipped_price_count": skipped_price_count,
                "skipped_price_types": skipped_price_types_json,
                "status_without_master": point_ids.nunique() - len(master),
                "points_without_evse_id": int(master["evse_id"].isna().sum()),
                "evse_id_fallback_pct": evse_id_fallback_pct,
                # An offline run leaves match_method empty: no register, no share.
                "station_id_bnetza_pct": (
                    _percent(station_hits, len(master))
                    if matched.notna().any()
                    else None
                ),
                "limit_unavailable_pct": _percent(
                    offer_feed.get("troubled", 0), offer_feed.get("runs", 0)
                ),
                "minutes_since_data": (
                    None
                    if last_data is None
                    else int((end_utc - last_data).total_seconds() // 60)
                ),
            }
        )

    if not rows:
        return QUALITY_SCHEMA.empty_table().to_pandas()
    return pd.DataFrame(rows, columns=QUALITY_SCHEMA.names)


def write_quality(df: pd.DataFrame, base_path: Path | str, day: date | str) -> Path:
    """Write the ``afir_quality`` partition of one day, replacing an earlier one.

    The file is
    ``<base_path>/curated/afir_quality/date=YYYY-MM-DD/quality.parquet`` (ZSTD,
    columns and types as in :data:`QUALITY_SCHEMA`). A second call for the same
    day leaves exactly one file with the new rows.

    :param df: :func:`build_quality` result; an empty table is written as an
        empty partition
    :param base_path: private data directory (``AFIR_DATA_DIR``)
    :param day: calendar date in ``Europe/Berlin`` (``date`` or ISO string)
    :return: path of the written file
    :raises ValueError: if a row has another ``date`` than ``day``, because it
        would replace the wrong partition on a re-run
    :raises KeyError: if a column of :data:`QUALITY_SCHEMA` is missing
    :raises OSError: if the file cannot be written
    """
    partition_day = _as_date(day)
    table = pa.Table.from_pandas(
        df[QUALITY_SCHEMA.names], schema=QUALITY_SCHEMA, preserve_index=False
    )
    if not set(table["date"].to_pylist()) <= {partition_day}:
        raise ValueError(f"rows of another day than {partition_day} in afir_quality")
    base = Path(base_path)
    partition = base / "curated" / "afir_quality" / f"date={partition_day.isoformat()}"
    return _replace_partition(table, base, partition, _QUALITY_FILE)


def log_worst_offers(quality: pd.DataFrame, count: int = WORST_OFFER_COUNT) -> None:
    """Log the offers with the lowest mean coverage of the day.

    An offer without any charging point row has no coverage and counts as the
    worst, because it delivered nothing usable.

    :param quality: :func:`build_quality` result of one day
    :param count: number of offers to name
    """
    if quality.empty:
        return
    worst = quality.sort_values(
        "mean_coverage_pct", na_position="first", kind="stable"
    ).head(count)
    parts = [
        "{}={} (evse={})".format(
            row.offer_id,
            (
                "n/a"
                if pd.isna(row.mean_coverage_pct)
                else f"{row.mean_coverage_pct:.2f}%"
            ),
            row.evse_count,
        )
        for row in worst.itertuples(index=False)
    ]
    logger.info(
        "Worst AFIR coverage on %s: %s", quality["date"].iloc[0], ", ".join(parts)
    )
