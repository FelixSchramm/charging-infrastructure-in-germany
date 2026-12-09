"""Build daily AFIR curated tables and end state for one Berlin day or a range.

CLI entry point:

.. code-block:: bash

    uv run python -m etl.afir.build_day --date 2026-12-01 \
        [--until 2026-12-07] [--data-dir /data]

For each ``Europe/Berlin`` calendar day, processes dynamic offers one at a time
while streaming raw packages from ``raw/afir/`` so memory stays bounded on a
Raspberry Pi:

1. Read and parse the latest static package per static offer up to the end of
   the Berlin day (#75), carrying forward offers without a static package on
   that day from the latest previous ``afir_sites`` snapshot (#85).
2. Load the fetch log for the Berlin day and compute per-offer alive minutes
   and delta-chain gaps (#78).
3. Load the previous Berlin day's end state from ``state/afir_state/`` as
   carry-in (optional on the first day).
4. For each dynamic offer, stream raw packages in arrival order (#70, #74),
   reconstruct events and end state (#77), stream events into
   ``curated/afir_events/year=YYYY/month=MM/events_YYYY-MM-DD.parquet``, and
   compute daily minutes, occupancy, and prices (#79-#81).
5. Enrich ``afir_sites`` with district (AGS) and BNetzA register links (#86),
   write ``curated/afir_events/``, ``curated/afir_daily/``,
   ``curated/afir_sites/`` (#85), ``curated/afir_quality/`` (#89), and
   ``state/afir_state/`` (#82), rebuild ``serving/afir_kreis_day.parquet`` and
   ``serving/afir_operator_day.parquet`` (#87), then advance
   ``state/last_built_day`` only after every output has been written and log
   the offers with the worst coverage.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import tempfile
import time
import zlib
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from etl.afir.collector.config import DEFAULT_DATA_DIR, ConfigError, load_config
from etl.afir.collector.raw import RAW_DIR, iter_raw
from etl.afir.coverage import (
    BERLIN_TZ,
    alive_minutes,
    day_bounds_utc,
    gaps,
    load_fetchlog,
)
from etl.afir.daily import state_minutes
from etl.afir.events import build_events
from etl.afir.output import (
    _SITES_FILE,
    DAILY_SCHEMA,
    STATE_SCHEMA,
    _events_file_path,
    _fsync_dir,
    _staging_dir,
    merge_daily,
    write_daily,
    write_sites,
    write_state,
)
from etl.afir.parser.parse_dynamic import _reset_log_caches, parse_dynamic
from etl.afir.parser.parse_static import (
    POINT_COLUMNS,
    _empty_points_df,
    _empty_tariffs_df,
    load_payload,
    parse_static,
)
from etl.afir.prices import daily_prices
from etl.afir.quality import (
    build_quality,
    log_worst_offers,
    stream_facts,
    write_quality,
)
from etl.afir.retention import (
    LAST_BUILT_DAY_FILE,
    _iter_date_dirs,
    _iter_offer_dirs,
    read_last_built_day,
)
from etl.afir.serving import build_serving
from etl.afir.sites import enrich_sites, load_bnetza_register

__all__ = [
    "DaySummary",
    "EVENT_SCHEMA",
    "build_day",
    "build_parser",
    "build_range",
    "main",
]

logger = logging.getLogger(__name__)

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SNAPSHOT_DATE_RE = re.compile(r"^snapshot_date=(\d{4}-\d{2}-\d{2})$")
_HOUR_FILE_RE = re.compile(r"^(\d{2})Z\.jsonl\.gz$")
_CARRY_ATTR = "afir_events"

EVENT_SCHEMA = pa.schema(
    [
        pa.field("evse_id", pa.string()),
        pa.field("refill_point_idg", pa.string(), nullable=False),
        pa.field("offer_id", pa.string(), nullable=False),
        pa.field("ts", pa.timestamp("ns", tz="UTC")),
        pa.field("status_class", pa.string()),
        pa.field("raw_status", pa.string()),
        pa.field("price_kwh", pa.float64()),
        pa.field("price_minute", pa.float64()),
        pa.field("price_session", pa.float64()),
        pa.field("currency", pa.string()),
        pa.field("tax_rate_assumed", pa.bool_(), nullable=False),
        pa.field("source", pa.string(), nullable=False),
    ]
)


@dataclass(frozen=True)
class DaySummary:
    """Summary metrics and output paths for one built ``Europe/Berlin`` day.

    :param day: built ``Europe/Berlin`` calendar date
    :param evse_count: number of ``(offer_id, evse_id)`` rows in ``afir_daily``
    :param packages_total: total parsed dynamic raw packages
    :param snapshots: number of parsed dynamic snapshot packages
    :param deltas: number of parsed dynamic delta packages
    :param events_count: number of rows written to ``afir_events``
    :param mean_coverage_pct: mean ``coverage_pct`` across ``afir_daily`` rows,
        or ``None`` when no daily rows exist
    :param duration_seconds: wall-clock runtime of the day build in seconds
    :param events_path: written ``afir_events`` Parquet file path
    :param daily_path: written ``afir_daily`` Parquet file path
    :param state_path: written ``afir_state`` Parquet file path
    :param sites_path: written ``afir_sites`` Parquet file path
    :param kreis_serving_path: written ``serving/afir_kreis_day.parquet`` path
    :param operator_serving_path: written ``serving/afir_operator_day.parquet``
        path
    :param quality_path: written ``afir_quality`` Parquet file path
    """

    day: date
    evse_count: int
    packages_total: int
    snapshots: int
    deltas: int
    events_count: int
    mean_coverage_pct: float | None
    duration_seconds: float
    events_path: Path
    daily_path: Path
    state_path: Path
    sites_path: Path
    kreis_serving_path: Path
    operator_serving_path: Path
    quality_path: Path


@dataclass
class _PackageStats:
    """Mutable counters updated while streaming one day's dynamic packages."""

    total: int = 0
    snapshots: int = 0
    deltas: int = 0
    snapshots_without_container: int = 0
    skipped_price_types: Counter[str] = field(default_factory=Counter)


def _parse_iso_day(value: date | str) -> date:
    """Validate and convert a Berlin day argument to :class:`datetime.date`.

    :param value: ``date`` or strict ISO ``YYYY-MM-DD`` string
    :return: validated calendar date
    :raises TypeError: if ``value`` is a ``datetime`` or neither ``date`` nor ``str``
    :raises ValueError: if a string is not a valid ``YYYY-MM-DD`` calendar date
    """
    if isinstance(value, str):
        text = value.strip()
        if not _ISO_DATE_RE.fullmatch(text):
            raise ValueError(f"Expected ISO date YYYY-MM-DD, got {value!r}")
        return date.fromisoformat(text)
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    raise TypeError(
        "day must be a datetime.date or ISO YYYY-MM-DD string, "
        f"got {type(value).__name__}"
    )


def _record_timestamp(record: Mapping[str, Any], path: Path) -> pd.Timestamp | None:
    """Extract the UTC arrival timestamp of a raw package record.

    Prefers ``received_at`` (nanosecond precision for push packages) and falls
    back to ``fetched_at`` (millisecond precision for pull packages).

    :param record: decoded JSON line from :func:`iter_raw`
    :param path: source file path for warning logs
    :return: UTC :class:`pandas.Timestamp`, or ``None`` if missing or invalid
    """
    raw_ts = record.get("received_at") or record.get("fetched_at")
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        logger.warning("Skipping raw record without arrival timestamp in %s", path)
        return None
    try:
        parsed = pd.Timestamp(raw_ts.strip())
    except ValueError:
        logger.warning(
            "Skipping raw record with invalid timestamp %r in %s", raw_ts, path
        )
        return None
    if pd.isna(parsed) or parsed.tzinfo is None:
        logger.warning(
            "Skipping raw record with naive timestamp %r in %s", raw_ts, path
        )
        return None
    return parsed.tz_convert("UTC")


def _decode_raw_payload(record: Mapping[str, Any], path: Path) -> dict[str, Any] | None:
    """Decode the ``body`` text of a raw record into a DATEX II JSON dict.

    :param record: decoded JSON line from :func:`iter_raw`
    :param path: source file path for warning logs
    :return: parsed JSON object, or ``None`` with a warning if invalid
    """
    body = record.get("body")
    if not isinstance(body, str) or not body:
        logger.warning("Skipping raw record with empty body in %s", path)
        return None
    try:
        raw_bytes = body.encode("utf-8", errors="surrogateescape")
        return load_payload(raw_bytes)
    except (ValueError, OSError, EOFError, zlib.error) as exc:
        logger.warning("Skipping unreadable raw payload in %s (%s)", path, exc)
        return None


def _iter_hour_files_desc(day_dir: Path) -> list[tuple[int, Path]]:
    """List valid ``<HH>Z.jsonl.gz`` files inside ``day_dir`` in reverse hour order.

    :param day_dir: ``date=<UTC>`` directory
    :return: list of ``(hour, path)`` sorted from ``23`` down to ``00``
    """
    found: list[tuple[int, Path]] = []
    with os.scandir(day_dir) as entries:
        for entry in entries:
            if not entry.is_file(follow_symlinks=False):
                continue
            match = _HOUR_FILE_RE.fullmatch(entry.name)
            if match is None:
                continue
            hour = int(match.group(1))
            if 0 <= hour <= 23:
                found.append((hour, Path(entry.path)))
    found.sort(key=lambda item: item[0], reverse=True)
    return found


def _find_latest_static_payload(
    offer_dir: Path, end_utc: datetime
) -> tuple[dict[str, Any], pd.Timestamp] | None:
    """Find the newest decodable static JSON payload before ``end_utc``.

    Scans ``date=<UTC>`` and ``<HH>Z.jsonl.gz`` files newest-first so older
    static partitions are never read once a valid package is found.

    :param offer_dir: ``raw/afir/stat/offer_id=<offer_id>`` directory
    :param end_utc: exclusive UTC end of the Berlin day
    :return: ``(payload, arrived_at)`` of the newest decodable static package,
        or ``None`` if none found
    """
    end_ts = pd.Timestamp(end_utc)
    end_utc_date = end_utc.date()
    stat_days = _iter_date_dirs(offer_dir)

    for utc_day, day_dir in reversed(stat_days):
        if utc_day > end_utc_date:
            continue
        for hour, path in _iter_hour_files_desc(day_dir):
            hour_start = datetime(
                utc_day.year, utc_day.month, utc_day.day, hour, tzinfo=timezone.utc
            )
            if hour_start >= end_utc:
                continue
            latest: tuple[dict[str, Any], pd.Timestamp] | None = None
            for record in iter_raw(path):
                arrived_at = _record_timestamp(record, path)
                if arrived_at is None or arrived_at >= end_ts:
                    continue
                payload = _decode_raw_payload(record, path)
                if payload is not None:
                    latest = (payload, arrived_at)
            if latest is not None:
                return latest
    return None


def _load_previous_sites(data_dir: Path, day: date) -> tuple[date, pd.DataFrame] | None:
    """Load the latest ``afir_sites`` snapshot strictly before ``day``.

    Only partitions with ``snapshot_date < day`` are considered so re-runs are
    idempotent and backfills never leak newer snapshots into earlier days.

    :param data_dir: pipeline data directory
    :param day: current ``Europe/Berlin`` calendar day
    :return: ``(snapshot_date, DataFrame)`` with :data:`POINT_COLUMNS`,
        or ``None`` if no earlier snapshot exists
    """
    sites_root = data_dir / "curated" / "afir_sites"
    if not sites_root.is_dir() or sites_root.is_symlink():
        return None

    candidates: list[tuple[date, Path]] = []
    with os.scandir(sites_root) as entries:
        for entry in entries:
            if not entry.is_dir(follow_symlinks=False):
                continue
            match = _SNAPSHOT_DATE_RE.fullmatch(entry.name)
            if match is None:
                continue
            try:
                snap_day = date.fromisoformat(match.group(1))
            except ValueError:
                continue
            if snap_day < day:
                candidates.append((snap_day, Path(entry.path)))

    candidates.sort(key=lambda item: item[0], reverse=True)
    for snap_day, snap_dir in candidates:
        sites_file = snap_dir / _SITES_FILE
        if sites_file.is_file() and not sites_file.is_symlink():
            prev_df = pd.read_parquet(sites_file)
            for col in POINT_COLUMNS:
                if col not in prev_df.columns:
                    prev_df[col] = None
            return snap_day, prev_df[POINT_COLUMNS]
    return None


def _load_static_master_data(
    data_dir: Path,
    end_utc: datetime,
    prev_snapshot: tuple[date, pd.DataFrame] | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Load the latest static points and ad-hoc tariffs across all static offers.

    Uses the newest static raw package received before ``end_utc`` per offer.
    When ``prev_snapshot`` is available and an offer's newest raw package
    arrived before the previous snapshot day's UTC end (i.e. no newer static
    package arrived since that snapshot), its charging-point rows are carried
    forward from ``prev_snapshot`` while older raw tariffs are still loaded for
    :func:`build_events`.

    :param data_dir: pipeline data directory
    :param end_utc: exclusive UTC end of the Berlin day
    :param prev_snapshot: ``(snapshot_date, DataFrame)`` of the latest
        ``afir_sites`` snapshot strictly before the current day, or ``None``
    :return: ``(sites_df, rates_df)`` combined across all static offers
    """
    stat_root = data_dir / RAW_DIR / "stat"
    prev_by_offer: dict[str, pd.DataFrame] = {}
    prev_cutoff_ts: pd.Timestamp | None = None
    if prev_snapshot is not None:
        prev_day, prev_sites = prev_snapshot
        prev_cutoff_ts = pd.Timestamp(day_bounds_utc(prev_day)[1])
        if not prev_sites.empty:
            for offer_id, group in prev_sites.groupby("offer_id", sort=False):
                prev_by_offer[str(offer_id)] = group

    point_frames: list[pd.DataFrame] = []
    tariff_frames: list[pd.DataFrame] = []
    static_skipped_by_offer: dict[str, dict[str, int]] = {}
    handled_offers: set[str] = set()

    for offer_dir in _iter_offer_dirs(stat_root):
        offer_id = offer_dir.name.removeprefix("offer_id=")
        found = _find_latest_static_payload(offer_dir, end_utc)
        if found is None:
            continue
        payload, arrived_at = found
        sites, rates = parse_static(payload, offer_id)
        offer_skipped = rates.attrs.get("skipped_price_types")
        if offer_skipped:
            static_skipped_by_offer[offer_id] = dict(offer_skipped)
        if not rates.empty:
            tariff_frames.append(rates)

        handled_offers.add(offer_id)
        if (
            prev_cutoff_ts is None
            or arrived_at >= prev_cutoff_ts
            or offer_id not in prev_by_offer
        ):
            if not sites.empty:
                point_frames.append(sites)
        else:
            point_frames.append(prev_by_offer[offer_id])

    for offer_id, group in prev_by_offer.items():
        if offer_id not in handled_offers:
            point_frames.append(group)

    sites_df = (
        pd.concat(point_frames, ignore_index=True).sort_values(
            ["offer_id", "refill_point_idg"],
            kind="mergesort",
            na_position="last",
            ignore_index=True,
        )[POINT_COLUMNS]
        if point_frames
        else _empty_points_df()
    )
    rates_df = (
        pd.concat(tariff_frames, ignore_index=True)
        if tariff_frames
        else _empty_tariffs_df()
    )
    rates_df.attrs["skipped_price_types_by_offer"] = static_skipped_by_offer
    return sites_df, rates_df


def _dynamic_hour_files(
    data_dir: Path, offer_id: str, start_utc: datetime, end_utc: datetime
) -> list[Path]:
    """Return existing UTC hourly raw files for ``offer_id`` in the day window.

    :param data_dir: pipeline data directory
    :param offer_id: dynamic offer identifier
    :param start_utc: inclusive UTC start of the Berlin day
    :param end_utc: exclusive UTC end of the Berlin day
    :return: chronological list of existing hourly ``.jsonl.gz`` file paths
    """
    offer_dir = data_dir / RAW_DIR / "dyn" / f"offer_id={offer_id}"
    if not offer_dir.is_dir() or offer_dir.is_symlink():
        return []
    paths: list[Path] = []
    hour = start_utc
    while hour < end_utc:
        path = offer_dir / f"date={hour:%Y-%m-%d}" / f"{hour:%H}Z.jsonl.gz"
        if path.is_file() and not path.is_symlink():
            paths.append(path)
        hour += timedelta(hours=1)
    return paths


def _iter_dynamic_packages(
    paths: Sequence[Path],
    offer_id: str,
    start_utc: datetime,
    end_utc: datetime,
    stats: _PackageStats,
) -> Iterator[tuple[pd.DataFrame, dict[str, Any]]]:
    """Stream parsed dynamic packages in raw arrival order for one offer.

    :param paths: chronological hourly ``.jsonl.gz`` paths covering the Berlin day
    :param offer_id: dynamic offer identifier
    :param start_utc: inclusive UTC start of the Berlin day
    :param end_utc: exclusive UTC end of the Berlin day
    :param stats: package counters updated for each parsed package
    :return: iterator of ``(status_df, package_info)`` tuples from ``parse_dynamic``
    """
    start_ts = pd.Timestamp(start_utc)
    end_ts = pd.Timestamp(end_utc)

    for path in paths:
        for record in iter_raw(path):
            arrived_at = _record_timestamp(record, path)
            if arrived_at is None or not (start_ts <= arrived_at < end_ts):
                continue
            payload = _decode_raw_payload(record, path)
            if payload is None:
                continue
            status_df, package_info = parse_dynamic(payload, offer_id, arrived_at)
            if package_info.get("test_request"):
                continue
            stats.total += 1
            kind = package_info.get("exchange_kind")
            if kind == "snapshot":
                stats.snapshots += 1
                if package_info.get("without_message_container"):
                    stats.snapshots_without_container += 1
            elif kind == "delta":
                stats.deltas += 1
            pkg_skipped = package_info.get("skipped_price_types")
            if pkg_skipped:
                stats.skipped_price_types.update(pkg_skipped)
            yield status_df, package_info


def _load_carry_in(data_dir: Path, day: date) -> pd.DataFrame | None:
    """Load the previous Berlin day's end state if present.

    :param data_dir: pipeline data directory
    :param day: current ``Europe/Berlin`` calendar day
    :return: carry-in DataFrame with ``attrs["afir_events"]``, or ``None`` if
        no state partition exists for ``day - 1``
    """
    prev_day = day - timedelta(days=1)
    state_path = (
        data_dir
        / "state"
        / "afir_state"
        / f"date={prev_day.isoformat()}"
        / "state.parquet"
    )
    if not state_path.is_file():
        logger.info(
            "No carry-in state for %s (%s missing); starting day %s without carry-in",
            prev_day.isoformat(),
            state_path,
            day.isoformat(),
        )
        return None
    return pd.read_parquet(state_path)


def _slice_carry_in(
    carry_in: pd.DataFrame | None, offer_id: str
) -> pd.DataFrame | None:
    """Extract the carry-in rows and ``afir_events`` metadata of one offer.

    :param carry_in: combined carry-in DataFrame from the previous day, or ``None``
    :param offer_id: dynamic offer identifier
    :return: single-offer carry-in DataFrame, or ``None`` if the offer has
        neither rows nor metadata
    """
    if carry_in is None:
        return None

    rows = carry_in.loc[carry_in["offer_id"] == offer_id].copy()
    carry_meta = carry_in.attrs.get(_CARRY_ATTR, {})
    offer_meta: dict[str, dict[str, Any]] = {}
    for key in ("last_gap", "payload_hashes", "table_references"):
        section = carry_meta.get(key)
        if isinstance(section, Mapping) and offer_id in section:
            value = section[offer_id]
            offer_meta[key] = {
                offer_id: list(value) if isinstance(value, list) else value
            }

    if rows.empty and not offer_meta:
        return None
    rows.attrs = {_CARRY_ATTR: offer_meta}
    return rows


def _discover_dynamic_offers(
    data_dir: Path,
    start_utc: datetime,
    end_utc: datetime,
    carry_in: pd.DataFrame | None,
    alive_df: pd.DataFrame,
    gaps_df: pd.DataFrame,
) -> dict[str, list[Path]]:
    """Collect all dynamic offers to process for the day and their hourly files.

    Includes offers with raw files in ``[start_utc, end_utc)``, offers present
    in ``carry_in`` (rows or metadata), and offers seen in the fetch log.

    :param data_dir: pipeline data directory
    :param start_utc: inclusive UTC start of the Berlin day
    :param end_utc: exclusive UTC end of the Berlin day
    :param carry_in: carry-in state from the previous day, or ``None``
    :param alive_df: :func:`etl.afir.coverage.alive_minutes` result
    :param gaps_df: :func:`etl.afir.coverage.gaps` result
    :return: ordered mapping ``offer_id -> list[Path]`` sorted by ``offer_id``
    """
    files_by_offer: dict[str, list[Path]] = {}
    for offer_dir in _iter_offer_dirs(data_dir / RAW_DIR / "dyn"):
        offer_id = offer_dir.name.removeprefix("offer_id=")
        paths = _dynamic_hour_files(data_dir, offer_id, start_utc, end_utc)
        if paths:
            files_by_offer[offer_id] = paths

    offer_ids = set(files_by_offer)
    if carry_in is not None:
        offer_ids.update(carry_in["offer_id"].dropna().astype(str).tolist())
        carry_meta = carry_in.attrs.get(_CARRY_ATTR, {})
        for key in ("last_gap", "payload_hashes", "table_references"):
            section = carry_meta.get(key)
            if isinstance(section, Mapping):
                offer_ids.update(str(k) for k in section)
    if not alive_df.empty:
        offer_ids.update(alive_df["offer_id"].dropna().astype(str).tolist())
    if not gaps_df.empty:
        offer_ids.update(gaps_df["offer_id"].dropna().astype(str).tolist())

    return {
        offer_id: files_by_offer.get(offer_id, []) for offer_id in sorted(offer_ids)
    }


def _write_last_built_day(data_dir: Path, day: date) -> None:
    """Atomically advance ``state/last_built_day`` across contiguous built days.

    Recomputing an already-built day leaves a newer watermark intact. Jumping
    past unbuilt days logs a warning and leaves ``state/last_built_day``
    unchanged so raw retention cannot delete unbuilt days.

    :param data_dir: pipeline data directory
    :param day: newly completed ``Europe/Berlin`` calendar day
    """
    existing = read_last_built_day(data_dir)
    if existing is not None:
        if day <= existing:
            return
        if day > existing + timedelta(days=1):
            logger.warning(
                "Not advancing %s from %s to %s across unbuilt day(s)",
                LAST_BUILT_DAY_FILE,
                existing.isoformat(),
                day.isoformat(),
            )
            return

    target = data_dir / LAST_BUILT_DAY_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=".last_built_day.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(f"{day.isoformat()}\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
        _fsync_dir(target.parent)
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass


def build_day(day: date | str, data_dir: Path | str) -> DaySummary:
    """Run the full AFIR daily processing pipeline for one Berlin calendar day.

    Processes dynamic offers one by one while streaming raw packages and event
    row groups to disk, then publishes ``afir_events``, ``afir_daily``,
    ``afir_state``, ``afir_sites``, ``afir_quality`` (#89), the full-history
    serving tables (#87), and finally ``state/last_built_day``.

    :param day: ``Europe/Berlin`` calendar day (``date`` or ISO ``YYYY-MM-DD``)
    :param data_dir: private pipeline data directory (``AFIR_DATA_DIR``)
    :return: :class:`DaySummary` with counts, mean coverage, runtime, and
        written output paths
    :raises TypeError: if ``day`` is not a ``date`` or ``str``
    :raises ValueError: if ``day`` is not a valid ISO calendar date
    :raises OSError: if an output file cannot be written
    """
    started = time.monotonic()
    _reset_log_caches()
    partition_day = _parse_iso_day(day)
    base_dir = Path(data_dir)
    start_utc, end_utc = day_bounds_utc(partition_day)
    # Sanity-check Berlin date consistency via day_bounds_utc.
    assert start_utc.astimezone(BERLIN_TZ).date() == partition_day

    max_age_min = load_config().cursor_max_age_min
    prev_snapshot = _load_previous_sites(base_dir, partition_day)
    sites_df, rates_df = _load_static_master_data(base_dir, end_utc, prev_snapshot)
    fetchlog = load_fetchlog(base_dir, partition_day, margin_minutes=max_age_min)
    alive_df = alive_minutes(fetchlog, partition_day, cursor_max_age_min=max_age_min)
    gaps_df = gaps(fetchlog, partition_day, cursor_max_age_min=max_age_min)
    carry_in = _load_carry_in(base_dir, partition_day)

    offers = _discover_dynamic_offers(
        base_dir, start_utc, end_utc, carry_in, alive_df, gaps_df
    )
    day_minutes = int((end_utc - start_utc).total_seconds()) // 60
    fetchlog_offers = set(alive_df["offer_id"]) if not alive_df.empty else set()

    stats_by_offer: dict[str, _PackageStats] = {}
    quality_facts: dict[str, dict[str, Any]] = {}
    events_count = 0
    daily_frames: list[pd.DataFrame] = []
    carry_frames: list[pd.DataFrame] = []
    merged_last_gap: dict[str, str] = {}
    merged_hashes: dict[str, list[str]] = {}
    merged_tables: dict[str, list[str]] = {}

    events_target = _events_file_path(base_dir, partition_day)

    with _staging_dir(base_dir) as run_dir:
        staged_events = run_dir / events_target.name
        with pq.ParquetWriter(
            staged_events, EVENT_SCHEMA, compression="zstd"
        ) as writer:
            for offer_id, hour_files in offers.items():
                offer_carry_in = _slice_carry_in(carry_in, offer_id)
                offer_alive = alive_df.loc[alive_df["offer_id"] == offer_id]
                if offer_id not in fetchlog_offers and day_minutes > max_age_min:
                    offer_gaps = pd.DataFrame(
                        {
                            "offer_id": pd.Series([offer_id], dtype="object"),
                            "gap_start": pd.DatetimeIndex([start_utc], tz="UTC"),
                            "gap_end": pd.DatetimeIndex([end_utc], tz="UTC"),
                        }
                    )
                else:
                    offer_gaps = gaps_df.loc[gaps_df["offer_id"] == offer_id]

                offer_stats = stats_by_offer[offer_id] = _PackageStats()
                packages = _iter_dynamic_packages(
                    hour_files, offer_id, start_utc, end_utc, offer_stats
                )
                offer_events, offer_carry_out = build_events(
                    packages,
                    sites_df,
                    rates_df,
                    offer_carry_in,
                    gaps=offer_gaps,
                )

                if not offer_events.empty:
                    events_table = pa.Table.from_pandas(
                        offer_events[EVENT_SCHEMA.names],
                        schema=EVENT_SCHEMA,
                        preserve_index=False,
                    )
                    writer.write_table(events_table)
                    events_count += len(offer_events)

                quality_facts[offer_id] = stream_facts(
                    offer_events,
                    offer_carry_in,
                    offer_stats.snapshots,
                    offer_stats.deltas,
                    offer_stats.snapshots_without_container,
                    offer_stats.skipped_price_types,
                )

                offer_minutes = state_minutes(
                    offer_events, offer_carry_in, offer_alive, partition_day
                )
                offer_prices = daily_prices(offer_events, offer_carry_in, partition_day)
                offer_daily = merge_daily(offer_minutes, offer_prices, partition_day)

                if not offer_daily.empty:
                    daily_frames.append(offer_daily)
                if not offer_carry_out.empty:
                    carry_frames.append(offer_carry_out)

                carry_meta = offer_carry_out.attrs.get(_CARRY_ATTR, {})
                merged_last_gap.update(carry_meta.get("last_gap", {}))
                merged_hashes.update(carry_meta.get("payload_hashes", {}))
                merged_tables.update(carry_meta.get("table_references", {}))

        with staged_events.open("r+b") as handle:
            os.fsync(handle.fileno())

        all_daily = (
            pd.concat(daily_frames, ignore_index=True).sort_values(
                ["offer_id", "evse_id"], ignore_index=True
            )[DAILY_SCHEMA.names]
            if daily_frames
            else DAILY_SCHEMA.empty_table().to_pandas()
        )
        all_carry_out = (
            pd.concat(carry_frames, ignore_index=True).sort_values(
                ["offer_id", "refill_point_idg"], ignore_index=True
            )[STATE_SCHEMA.names]
            if carry_frames
            else STATE_SCHEMA.empty_table().to_pandas()
        )
        all_carry_out.attrs = {
            _CARRY_ATTR: {
                "last_gap": merged_last_gap,
                "payload_hashes": merged_hashes,
                "table_references": merged_tables,
            }
        }

        events_target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(staged_events, events_target)
        _fsync_dir(events_target.parent)

    register_df = load_bnetza_register() if not sites_df.empty else None
    enriched_sites = enrich_sites(sites_df, register_df)

    daily_path = write_daily(all_daily, base_dir, partition_day)
    state_path = write_state(all_carry_out, base_dir, partition_day)
    sites_path = write_sites(enriched_sites, base_dir, partition_day)
    quality = build_quality(
        partition_day,
        quality_facts,
        all_daily,
        all_carry_out,
        enriched_sites,
        fetchlog,
        static_skipped_price_types=rates_df.attrs.get("skipped_price_types_by_offer"),
    )
    quality_path = write_quality(quality, base_dir, partition_day)
    serving_result = build_serving(base_dir)
    _write_last_built_day(base_dir, partition_day)

    mean_coverage = (
        float(all_daily["coverage_pct"].mean()) if not all_daily.empty else None
    )
    duration = time.monotonic() - started
    summary = DaySummary(
        day=partition_day,
        evse_count=len(all_daily),
        packages_total=sum(item.total for item in stats_by_offer.values()),
        snapshots=sum(item.snapshots for item in stats_by_offer.values()),
        deltas=sum(item.deltas for item in stats_by_offer.values()),
        events_count=events_count,
        mean_coverage_pct=mean_coverage,
        duration_seconds=duration,
        events_path=events_target,
        daily_path=daily_path,
        state_path=state_path,
        sites_path=sites_path,
        kreis_serving_path=serving_result.kreis_path,
        operator_serving_path=serving_result.operator_path,
        quality_path=quality_path,
    )
    coverage_text = f"{mean_coverage:.2f}%" if mean_coverage is not None else "n/a"
    logger.info(
        "Built AFIR day %s: evse=%d sites=%d packages=%d (snapshots=%d, deltas=%d) "
        "events=%d mean_coverage=%s duration=%.2fs",
        partition_day.isoformat(),
        summary.evse_count,
        len(sites_df),
        summary.packages_total,
        summary.snapshots,
        summary.deltas,
        summary.events_count,
        coverage_text,
        summary.duration_seconds,
    )
    log_worst_offers(quality)
    return summary


def build_range(
    start_day: date | str,
    until_day: date | str | None,
    data_dir: Path | str,
) -> list[DaySummary]:
    """Build one Berlin day or an inclusive range of consecutive Berlin days.

    :param start_day: first ``Europe/Berlin`` calendar day to build
    :param until_day: optional inclusive last ``Europe/Berlin`` day; defaults
        to ``start_day``
    :param data_dir: private pipeline data directory (``AFIR_DATA_DIR``)
    :return: list of :class:`DaySummary` objects in chronological order
    :raises ValueError: if either date is invalid or ``until_day < start_day``
    """
    first = _parse_iso_day(start_day)
    last = first if until_day is None else _parse_iso_day(until_day)
    if last < first:
        raise ValueError(
            f"--until ({last.isoformat()}) must not be earlier than "
            f"--date ({first.isoformat()})"
        )

    summaries: list[DaySummary] = []
    current = first
    while current <= last:
        summaries.append(build_day(current, data_dir))
        current += timedelta(days=1)
    return summaries


def build_parser() -> argparse.ArgumentParser:
    """Create the argument parser for the ``build_day`` CLI.

    :return: configured ``ArgumentParser`` instance
    """
    parser = argparse.ArgumentParser(
        prog="python -m etl.afir.build_day",
        description=(
            "Build AFIR curated events, daily metrics, and end state for one "
            "Europe/Berlin day or an inclusive date range."
        ),
    )
    parser.add_argument(
        "--date",
        required=True,
        help="First Europe/Berlin calendar day to build (YYYY-MM-DD).",
    )
    parser.add_argument(
        "--until",
        default=None,
        help="Optional inclusive last Europe/Berlin calendar day (YYYY-MM-DD).",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Pipeline data directory (overrides AFIR_DATA_DIR, default /data).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the ``build_day`` CLI.

    :param argv: optional argument list; defaults to ``sys.argv[1:]``
    :return: process exit code (``0`` on success, ``2`` on invalid arguments
        or configuration)
    """
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    data_dir = args.data_dir or Path(
        os.environ.get("AFIR_DATA_DIR", "").strip() or str(DEFAULT_DATA_DIR)
    )
    try:
        start_day = _parse_iso_day(args.date)
        until_day = start_day if args.until is None else _parse_iso_day(args.until)
        if until_day < start_day:
            raise ValueError(
                f"--until ({until_day.isoformat()}) must not be earlier than "
                f"--date ({start_day.isoformat()})"
            )
    except ValueError as exc:
        logger.error("Invalid arguments: %s", exc)
        return 2

    try:
        build_range(start_day, until_day, data_dir)
    except ConfigError as exc:
        logger.error("Invalid configuration: %s", exc)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
