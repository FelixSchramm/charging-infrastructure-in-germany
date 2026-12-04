"""Daily AFIR tables and end state as Parquet on hal (#82, #85, #86).

The last step of the daily aggregation: join the minutes from
:mod:`etl.afir.daily` (#79, #80) and the prices from :mod:`etl.afir.prices`
(#81) into the ``afir_daily`` row of each charging point, and write it, the
end state of :func:`etl.afir.events.build_events` (#77), and the enriched
daily static master-data snapshot ``afir_sites`` (#85, #86) into the private
data directory. A re-run replaces the day's partition.
"""

from __future__ import annotations

import ctypes
import errno
import fcntl
import os
import shutil
import sys
from contextlib import contextmanager, suppress
from datetime import date
from pathlib import Path
from tempfile import mkdtemp

import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from etl.afir.coverage import BERLIN_TZ, day_bounds_utc

__all__ = [
    "DAILY_SCHEMA",
    "SITES_SCHEMA",
    "STATE_SCHEMA",
    "merge_daily",
    "write_daily",
    "write_sites",
    "write_state",
]

_KEY = ["offer_id", "evse_id"]
_DAILY_FILE = "daily.parquet"
_EVENTS_DIR = Path("curated") / "afir_events"
_STATE_FILE = "state.parquet"
_SITES_FILE = "sites.parquet"
_STAGING_DIR = ".staging"
_CLEANUP_LOCK = ".cleanup.lock"
_RUN_PREFIX = "write-"
_RUN_LOCK = ".lock"
_AT_FDCWD = -100
_RENAME_EXCHANGE = 2


def _load_renameat2():
    """Return the Linux ``renameat2`` libc function, or ``None`` if absent.

    :return: configured ``ctypes`` function or ``None``
    """
    if sys.platform != "linux":
        return None
    libc = ctypes.CDLL(None, use_errno=True)
    fn = getattr(libc, "renameat2", None)
    if fn is None:
        return None
    fn.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    fn.restype = ctypes.c_int
    return fn


_RENAMEAT2 = _load_renameat2()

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
        pa.field("tax_rate_assumed", pa.bool_(), nullable=False),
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
        pa.field("tax_rate_assumed", pa.bool_(), nullable=False),
        pa.field("valid", pa.bool_(), nullable=False),
        pa.field("energy_rate_idg", pa.string()),
    ]
)

# Mirrors ``parse_static.POINT_COLUMNS`` (#75) plus district (AGS) and BNetzA
# register link columns (#86); all columns except ``offer_id`` stay nullable so
# incomplete upstream records and offline/unmatched runs are never dropped.
SITES_SCHEMA = pa.schema(
    [
        pa.field("offer_id", pa.string(), nullable=False),
        pa.field("table_idg", pa.string()),
        pa.field("site_idg", pa.string()),
        pa.field("station_idg", pa.string()),
        pa.field("refill_point_idg", pa.string()),
        pa.field("refill_point_version", pa.string()),
        pa.field("evse_id", pa.string()),
        pa.field("evse_id_source", pa.string()),
        pa.field("station_id_bnetza", pa.string()),
        pa.field("operator_id", pa.string()),
        pa.field("latitude", pa.float64()),
        pa.field("longitude", pa.float64()),
        pa.field("postcode", pa.string()),
        pa.field("max_power_kw", pa.float64()),
        pa.field("connector_types", pa.string()),
        pa.field("last_updated", pa.timestamp("ns", tz="UTC")),
        pa.field("ags", pa.string()),
        pa.field("kreis", pa.string()),
        pa.field("bundesland", pa.string()),
        pa.field("bnetza_ladestation_id", pa.string()),
        pa.field("bnetza_ladepunkt_id", pa.string()),
        pa.field("match_method", pa.string()),
        pa.field("match_distance_m", pa.float64()),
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


@contextmanager
def _exclusive_lock(lock_path: Path):
    """Hold an exclusive ``flock`` on ``lock_path`` for the block duration.

    :param lock_path: path to the lock file (created if absent)
    :return: context holding the exclusive file lock
    """
    with lock_path.open("a+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            with suppress(OSError):
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _sweep_orphans(staging_root: Path) -> None:
    """Remove staging directories left behind by terminated writers.

    Must run under the staging root's cleanup lock so no live writer can be
    between creating its directory and locking ``.lock``.

    :param staging_root: directory holding per-write staging folders
    """
    for entry in staging_root.iterdir():
        if (
            not entry.name.startswith(_RUN_PREFIX)
            or entry.is_symlink()
            or not entry.is_dir()
        ):
            continue
        lock_file = entry / _RUN_LOCK
        if not lock_file.exists():
            shutil.rmtree(entry, ignore_errors=True)
            continue
        with lock_file.open("a+b") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                # Active writer still holds this staging directory.
                continue
            try:
                shutil.rmtree(entry, ignore_errors=True)
            finally:
                with suppress(OSError):
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def _staging_dir(base_path: Path):
    """Create a locked per-write staging directory outside the datasets.

    Cleans up orphaned staging directories from crashed runs on entry without
    disturbing active writers, and removes this run's directory on exit.

    :param base_path: private AFIR data directory (``AFIR_DATA_DIR``)
    :return: context yielding the per-write staging directory path
    """
    staging_root = base_path / _STAGING_DIR
    staging_root.mkdir(parents=True, exist_ok=True)
    cleanup_lock = staging_root / _CLEANUP_LOCK

    with _exclusive_lock(cleanup_lock):
        _sweep_orphans(staging_root)
        run_dir = Path(mkdtemp(dir=staging_root, prefix=_RUN_PREFIX))
        run_lock_handle = (run_dir / _RUN_LOCK).open("a+b")
        try:
            fcntl.flock(run_lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except Exception:
            run_lock_handle.close()
            shutil.rmtree(run_dir, ignore_errors=True)
            raise

    try:
        yield run_dir
    finally:
        try:
            with _exclusive_lock(cleanup_lock):
                shutil.rmtree(run_dir, ignore_errors=True)
        finally:
            with suppress(OSError):
                fcntl.flock(run_lock_handle.fileno(), fcntl.LOCK_UN)
            run_lock_handle.close()


def _fsync_dir(path: Path) -> None:
    """Flush directory entries to disk.

    :param path: existing directory to synchronize
    """
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _exchange_paths(source: Path, target: Path) -> None:
    """Atomically swap ``source`` and ``target`` via Linux ``renameat2``.

    :param source: staged partition directory
    :param target: existing partition directory to replace
    :raises OSError: if ``renameat2`` fails or is unavailable
    """
    if _RENAMEAT2 is None:
        raise OSError(errno.ENOSYS, "renameat2 is not available on this platform")
    ctypes.set_errno(0)
    rc = _RENAMEAT2(
        _AT_FDCWD,
        os.fsencode(source),
        _AT_FDCWD,
        os.fsencode(target),
        _RENAME_EXCHANGE,
    )
    if rc != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), str(source), None, str(target))


def _publish_partition(staged_dir: Path, partition: Path) -> None:
    """Publish ``staged_dir`` at ``partition`` without mixing old and new files.

    Uses ``os.rename`` when ``partition`` does not yet exist (or is empty) and
    atomically exchanges both directories via ``RENAME_EXCHANGE`` when
    ``partition`` already contains files, moving the replaced directory back
    into staging for cleanup.

    :param staged_dir: completed partition directory inside staging
    :param partition: destination partition path
    :raises OSError: if the partition cannot be published
    """
    for _ in range(3):
        try:
            os.rename(staged_dir, partition)
            return
        except OSError as exc:
            if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                raise
        try:
            _exchange_paths(staged_dir, partition)
            return
        except FileNotFoundError:
            # Partition was removed between rename and exchange; retry create.
            continue
    os.rename(staged_dir, partition)


def _replace_partition(
    table: pa.Table, base_path: Path, partition: Path, filename: str
) -> Path:
    """Replace ``partition`` atomically with one complete Parquet file.

    Stages the new partition directory under ``<base_path>/.staging/`` so
    dataset scans never see in-progress or crashed writes, then publishes the
    entire directory in one atomic rename or directory exchange.

    :param table: complete new content
    :param base_path: private AFIR data directory (``AFIR_DATA_DIR``)
    :param partition: partition directory, created if missing
    :param filename: name of the Parquet file in the partition
    :return: path of the written file
    :raises OSError: if the file or partition cannot be written
    """
    with _staging_dir(base_path) as run_dir:
        staged_partition = run_dir / "partition"
        staged_partition.mkdir()
        pending = staged_partition / filename
        with pending.open("wb") as handle:
            pq.write_table(table, handle, compression="zstd")
            handle.flush()
            os.fsync(handle.fileno())
        _fsync_dir(staged_partition)
        partition.parent.mkdir(parents=True, exist_ok=True)
        _publish_partition(staged_partition, partition)
        _fsync_dir(partition.parent)
    return partition / filename


def _events_file_path(data_dir: Path, day: date) -> Path:
    """Return the ``afir_events`` Parquet file path for one Berlin day.

    :param data_dir: pipeline data directory
    :param day: ``Europe/Berlin`` calendar day
    :return: path under ``curated/afir_events/year=YYYY/month=MM/``
    """
    return (
        data_dir
        / _EVENTS_DIR
        / f"year={day:%Y}"
        / f"month={day:%m}"
        / f"events_{day.isoformat()}.parquet"
    )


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
    base = Path(base_path)
    partition = base / "curated" / "afir_daily" / f"date={partition_day.isoformat()}"
    return _replace_partition(table, base, partition, _DAILY_FILE)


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
    base = Path(base_path)
    partition = base / "state" / "afir_state" / f"date={partition_day.isoformat()}"
    return _replace_partition(table, base, partition, _STATE_FILE)


def write_sites(df: pd.DataFrame, base_path: Path | str, day: date | str) -> Path:
    """Write the daily static master-data snapshot ``afir_sites``.

    The file is
    ``<base_path>/curated/afir_sites/snapshot_date=YYYY-MM-DD/sites.parquet``
    (ZSTD, columns and types as in :data:`SITES_SCHEMA`). A second call for the
    same day replaces the partition atomically.

    :param df: static charging-point rows combining all static offers for the
        day; an empty table is written as an empty partition
    :param base_path: private data directory (``AFIR_DATA_DIR``)
    :param day: snapshot calendar date in ``Europe/Berlin`` (``date`` or ISO
        string)
    :return: path of the written file
    :raises KeyError: if a column of :data:`SITES_SCHEMA` is missing
    :raises OSError: if the file cannot be written
    """
    partition_day = _as_date(day)
    table = pa.Table.from_pandas(
        df[SITES_SCHEMA.names], schema=SITES_SCHEMA, preserve_index=False
    )
    base = Path(base_path)
    partition = (
        base / "curated" / "afir_sites" / f"snapshot_date={partition_day.isoformat()}"
    )
    return _replace_partition(table, base, partition, _SITES_FILE)
