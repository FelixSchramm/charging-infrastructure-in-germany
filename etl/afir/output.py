"""Daily AFIR table and end state as Parquet on hal (#82).

The last step of the daily aggregation: join the minutes from
:mod:`etl.afir.daily` (#79, #80) and the prices from :mod:`etl.afir.prices`
(#81) into the ``afir_daily`` row of each charging point, and write it and the
end state of :func:`etl.afir.events.build_events` (#77) into the private data
directory. A re-run replaces the day's partition.
"""

from __future__ import annotations

import os
from contextlib import suppress
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from etl.afir.coverage import BERLIN_TZ, day_bounds_utc

__all__ = [
    "DAILY_SCHEMA",
    "STATE_SCHEMA",
    "merge_daily",
    "write_daily",
    "write_state",
]

_KEY = ["offer_id", "evse_id"]
_DAILY_FILE = "daily.parquet"
_STATE_FILE = "state.parquet"

# The date and the key identify each daily row.
DAILY_SCHEMA = pa.schema(
    [
        pa.field("date", pa.date32(), nullable=False),
        pa.field("evse_id", pa.string(), nullable=False),
        pa.field("offer_id", pa.string(), nullable=False),
        pa.field("occupied_min", pa.int32()),
        pa.field("available_min", pa.int32()),
        pa.field("out_of_order_min", pa.int32()),
        pa.field("unknown_min", pa.int32()),
        pa.field("coverage_pct", pa.float64()),
        pa.field("utilization_pct", pa.float64()),
        pa.field("utilization_0622_pct", pa.float64()),
        pa.field("occupancy_count", pa.int32()),
        pa.field("price_kwh_min", pa.float64()),
        pa.field("price_kwh_max", pa.float64()),
        pa.field("price_kwh_time_weighted", pa.float64()),
        pa.field("price_minute", pa.float64()),
        pa.field("price_session", pa.float64()),
        pa.field("currency", pa.string()),
        pa.field("price_change_count", pa.int32()),
    ]
)

# ``evse_id`` can be null: a point without master data keeps its state, so the
# next day's ``build_events`` can still match its deltas by the refill point ID.
STATE_SCHEMA = pa.schema(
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
        pa.field("valid", pa.bool_(), nullable=False),
        pa.field("energy_rate_idg", pa.string()),
    ]
)


def _as_date(day: date | str) -> date:
    """Return the Berlin calendar day as a date.

    :param day: calendar date in ``Europe/Berlin`` (``date`` or ISO string)
    :return: the same day as a ``date``, so that an input string can never
        change the partition path
    :raises TypeError: if ``day`` is a ``datetime`` or neither ``date`` nor ``str``
    :raises ValueError: if a string ``day`` is not a valid ISO calendar date
    """
    # day_bounds_utc validates the input; its start is Berlin midnight.
    return day_bounds_utc(day)[0].astimezone(BERLIN_TZ).date()


def merge_daily(
    minutes: pd.DataFrame, prices: pd.DataFrame, day: date | str
) -> pd.DataFrame:
    """Join the minutes and the prices of one day into ``afir_daily`` rows.

    Both inputs build their rows from the same events and carry-in, so they
    hold the same ``(offer_id, evse_id)`` points and nothing is lost or added.

    :param minutes: :func:`etl.afir.daily.state_minutes` result
    :param prices: :func:`etl.afir.prices.daily_prices` result for the same
        events, carry-in and day
    :param day: calendar date in ``Europe/Berlin`` (``date`` or ISO string)
    :return: one row per point with the columns of :data:`DAILY_SCHEMA`,
        sorted by ``offer_id`` and ``evse_id``
    :raises ValueError: if the two tables do not hold the same points, which
        would mean that they were built from different inputs
    """
    merged = minutes.merge(
        prices, on=_KEY, how="outer", validate="one_to_one", indicator=True
    )
    if (merged["_merge"] != "both").any():
        raise ValueError("minutes and prices do not hold the same charging points")
    merged["date"] = _as_date(day)
    return merged.sort_values(_KEY, ignore_index=True)[DAILY_SCHEMA.names]


def _replace_file(table: pa.Table, partition: Path, filename: str) -> Path:
    """Replace the partition with one complete Parquet file.

    Write outside the partition so concurrent runs can stage their files
    independently. Publish the completed file with an atomic rename, then
    clear older entries from the partition.

    :param table: complete new content
    :param partition: partition directory, created if missing
    :param filename: name of the Parquet file in the partition
    :return: path of the written file
    :raises OSError: if the file cannot be written
    """
    partition.parent.mkdir(parents=True, exist_ok=True)
    target = partition / filename
    with TemporaryDirectory(dir=partition.parent, prefix=".write-") as temp_dir:
        staging = Path(temp_dir)
        pending = staging / filename
        with pending.open("wb") as handle:
            pq.write_table(table, handle, compression="zstd")
            handle.flush()
            os.fsync(handle.fileno())
        partition.mkdir(exist_ok=True)
        pending.replace(target)
        for stale in partition.iterdir():
            if stale != target:
                # Another writer may already have cleared this entry.
                with suppress(FileNotFoundError):
                    stale.replace(staging / stale.name)
    return target


def write_daily(df: pd.DataFrame, base_path: Path | str, day: date | str) -> Path:
    """Write the ``afir_daily`` partition of one day, replacing an earlier one.

    The file is ``<base_path>/curated/afir_daily/date=YYYY-MM-DD/daily.parquet``
    (ZSTD, columns and types as in :data:`DAILY_SCHEMA`). A second call for the
    same day leaves exactly one file with the new rows.

    :param df: :func:`merge_daily` result; an empty table is written as an
        empty partition
    :param base_path: private data directory (``AFIR_DATA_DIR``)
    :param day: calendar date in ``Europe/Berlin`` (``date`` or ISO string)
    :return: path of the written file
    :raises ValueError: if a row has another ``date`` than ``day``, because it
        would replace the wrong partition on a re-run
    :raises KeyError: if a column of :data:`DAILY_SCHEMA` is missing
    :raises OSError: if the file cannot be written
    """
    partition_day = _as_date(day)
    table = pa.Table.from_pandas(
        df[DAILY_SCHEMA.names], schema=DAILY_SCHEMA, preserve_index=False
    )
    if not set(pc.unique(table["date"]).to_pylist()) <= {partition_day}:
        raise ValueError(f"rows of another day than {partition_day} in afir_daily")
    partition = (
        Path(base_path) / "curated" / "afir_daily" / f"date={partition_day.isoformat()}"
    )
    return _replace_file(table, partition, _DAILY_FILE)


def write_state(df: pd.DataFrame, base_path: Path | str, day: date | str) -> Path:
    """Write the end state of one day as the carry-in of the next day.

    The file is
    ``<base_path>/state/afir_state/date=YYYY-MM-DD/state.parquet`` (ZSTD,
    columns and types as in :data:`STATE_SCHEMA`); ``day`` is the day that
    ended, so the run of the following day reads this partition. The
    ``attrs`` of the frame (``afir_events`` with the gap times, replay hashes
    and table references per offer) are stored in the Parquet metadata, and
    ``pandas.read_parquet`` restores them. A second call for the same day
    replaces the file.

    :param df: ``carry_out`` of :func:`etl.afir.events.build_events`
    :param base_path: private data directory (``AFIR_DATA_DIR``)
    :param day: calendar date in ``Europe/Berlin`` (``date`` or ISO string)
    :return: path of the written file
    :raises KeyError: if a column of :data:`STATE_SCHEMA` is missing
    :raises OSError: if the file cannot be written
    """
    partition_day = _as_date(day)
    table = pa.Table.from_pandas(
        df[STATE_SCHEMA.names], schema=STATE_SCHEMA, preserve_index=False
    )
    partition = (
        Path(base_path) / "state" / "afir_state" / f"date={partition_day.isoformat()}"
    )
    return _replace_file(table, partition, _STATE_FILE)
