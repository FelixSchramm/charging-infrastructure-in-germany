"""Dashboard serving aggregates computed with DuckDB over curated AFIR tables (#87).

Rebuilds the full-history serving Parquet files under ``<data_dir>/serving/``
from ``curated/afir_daily/`` and ``curated/afir_sites/``:

- ``serving/afir_kreis_day.parquet``: daily district metrics per
  ``(date, ags, max_power_class)`` using the dashboard power classes
  (``AC``, ``DC``, ``HPC``).
- ``serving/afir_operator_day.parquet``: daily operator metrics per
  ``(date, operator_id)``.

Only charging points with ``coverage_pct >= MIN_COVERAGE_PCT`` (80%) enter
utilization and median price calculations; all points in a group contribute
to point counts, session counts, ``out_of_order`` shares, and mean coverage.
"""

from __future__ import annotations

import logging
import math
import os
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from etl.afir.output import _DAILY_FILE, _SITES_FILE, _fsync_dir, _staging_dir
from etl.afir.sites import HPC_THRESHOLD_KW, SCHNELL_THRESHOLD_KW

__all__ = [
    "KREIS_DAY_FILENAME",
    "KREIS_DAY_SCHEMA",
    "MIN_COVERAGE_PCT",
    "OPERATOR_DAY_FILENAME",
    "OPERATOR_DAY_SCHEMA",
    "POWER_CLASSES",
    "SERVING_DIR",
    "ServingResult",
    "build_serving",
]

logger = logging.getLogger(__name__)

# Minimum daily coverage (%) required for a point to enter utilization & price metrics.
MIN_COVERAGE_PCT = 80.0

POWER_CLASSES = ("AC", "DC", "HPC")
SERVING_DIR = "serving"
KREIS_DAY_FILENAME = "afir_kreis_day.parquet"
OPERATOR_DAY_FILENAME = "afir_operator_day.parquet"

_DAILY_PART_RE = re.compile(r"^date=(\d{4}-\d{2}-\d{2})$")
_SITES_PART_RE = re.compile(r"^snapshot_date=(\d{4}-\d{2}-\d{2})$")

KREIS_DAY_SCHEMA = pa.schema(
    [
        pa.field("date", pa.date32(), nullable=False),
        pa.field("ags", pa.string(), nullable=False),
        pa.field("max_power_class", pa.string(), nullable=False),
        pa.field("evse_count", pa.int32(), nullable=False),
        pa.field("utilization_pct", pa.float64()),
        pa.field("utilization_0622_pct", pa.float64()),
        pa.field("occupancy_count", pa.int64(), nullable=False),
        pa.field("median_price_kwh", pa.float64()),
        pa.field("mean_coverage_pct", pa.float64()),
    ]
)

OPERATOR_DAY_SCHEMA = pa.schema(
    [
        pa.field("date", pa.date32(), nullable=False),
        pa.field("operator_id", pa.string(), nullable=False),
        pa.field("evse_count", pa.int32(), nullable=False),
        pa.field("utilization_pct", pa.float64()),
        pa.field("out_of_order_pct", pa.float64()),
        pa.field("median_price_kwh", pa.float64()),
        pa.field("mean_coverage_pct", pa.float64()),
    ]
)

# Shared CTE joining each curated daily row to the latest static snapshot on or
# before that day. Matching by ``evse_id`` bridges separate static and dynamic
# Mobilithek offers; exact ``offer_id`` matches break ties deterministically so
# duplicate static rows never fan out counts or sums. ``union_by_name`` keeps
# partitions written before a schema extension readable (missing columns are
# NULL) instead of failing the whole scan.
_JOINED_CTE = """
WITH daily_raw AS (
    SELECT
        date,
        offer_id,
        evse_id,
        occupied_min,
        available_min,
        out_of_order_min,
        unknown_min,
        coverage_pct,
        utilization_pct,
        utilization_0622_pct,
        occupancy_count,
        price_kwh_time_weighted
    FROM read_parquet($daily_files, hive_partitioning=false, union_by_name=true)
),
sites_raw AS (
    SELECT
        snapshot_date,
        offer_id,
        refill_point_idg,
        evse_id,
        NULLIF(TRIM(operator_id), '') AS operator_id,
        max_power_kw,
        NULLIF(TRIM(ags), '') AS ags
    FROM read_parquet(
        $sites_files,
        hive_partitioning=true,
        hive_types={'snapshot_date': 'DATE'},
        union_by_name=true
    )
    WHERE evse_id IS NOT NULL
),
day_snapshot AS (
    SELECT
        d.date,
        MAX(sd.snapshot_date) AS snapshot_date
    FROM (SELECT DISTINCT date FROM daily_raw) AS d
    LEFT JOIN (SELECT DISTINCT snapshot_date FROM sites_raw) AS sd
        ON sd.snapshot_date <= d.date
    GROUP BY d.date
),
joined AS (
    SELECT
        d.date,
        d.offer_id,
        d.evse_id,
        d.occupied_min,
        d.available_min,
        d.out_of_order_min,
        d.unknown_min,
        d.coverage_pct,
        d.utilization_pct,
        d.utilization_0622_pct,
        d.occupancy_count,
        d.price_kwh_time_weighted,
        s.ags,
        s.operator_id,
        CASE
            WHEN s.max_power_kw IS NULL
                OR NOT isfinite(s.max_power_kw)
                OR s.max_power_kw <= 0 THEN NULL
            WHEN s.max_power_kw >= $hpc_kw THEN 'HPC'
            WHEN s.max_power_kw > $schnell_kw THEN 'DC'
            ELSE 'AC'
        END AS max_power_class,
        CAST(
            COALESCE(d.occupied_min, 0) + COALESCE(d.available_min, 0) AS DOUBLE
        ) AS util_weight_min,
        CAST(
            COALESCE(d.occupied_min, 0)
            + COALESCE(d.available_min, 0)
            + COALESCE(d.out_of_order_min, 0)
            AS DOUBLE
        ) AS known_min,
        (
            d.coverage_pct IS NOT NULL
            AND isfinite(d.coverage_pct)
            AND d.coverage_pct >= $min_coverage_pct
        ) AS meets_coverage
    FROM daily_raw AS d
    LEFT JOIN day_snapshot AS ds
        ON ds.date = d.date
    LEFT JOIN sites_raw AS s
        ON s.snapshot_date = ds.snapshot_date
        AND s.evse_id = d.evse_id
    QUALIFY ROW_NUMBER() OVER (
        PARTITION BY d.date, d.offer_id, d.evse_id
        ORDER BY
            CASE WHEN s.offer_id = d.offer_id THEN 0 ELSE 1 END,
            s.offer_id NULLS LAST,
            s.refill_point_idg NULLS LAST
    ) = 1
)
"""

_KREIS_DAY_SQL = _JOINED_CTE + """
SELECT
    date,
    ags,
    max_power_class,
    CAST(COUNT(*) AS INTEGER) AS evse_count,
    SUM(utilization_pct * util_weight_min) FILTER (
        WHERE meets_coverage
            AND utilization_pct IS NOT NULL
            AND isfinite(utilization_pct)
            AND util_weight_min > 0
    ) / NULLIF(
        SUM(util_weight_min) FILTER (
            WHERE meets_coverage
                AND utilization_pct IS NOT NULL
                AND isfinite(utilization_pct)
                AND util_weight_min > 0
        ),
        0.0
    ) AS utilization_pct,
    SUM(utilization_0622_pct * util_weight_min) FILTER (
        WHERE meets_coverage
            AND utilization_0622_pct IS NOT NULL
            AND isfinite(utilization_0622_pct)
            AND util_weight_min > 0
    ) / NULLIF(
        SUM(util_weight_min) FILTER (
            WHERE meets_coverage
                AND utilization_0622_pct IS NOT NULL
                AND isfinite(utilization_0622_pct)
                AND util_weight_min > 0
        ),
        0.0
    ) AS utilization_0622_pct,
    CAST(COALESCE(SUM(occupancy_count), 0) AS BIGINT) AS occupancy_count,
    CAST(
        MEDIAN(price_kwh_time_weighted) FILTER (
            WHERE meets_coverage
                AND price_kwh_time_weighted IS NOT NULL
                AND isfinite(price_kwh_time_weighted)
        ) AS DOUBLE
    ) AS median_price_kwh,
    AVG(coverage_pct) FILTER (
        WHERE coverage_pct IS NOT NULL AND isfinite(coverage_pct)
    ) AS mean_coverage_pct
FROM joined
WHERE ags IS NOT NULL
    AND max_power_class IS NOT NULL
GROUP BY date, ags, max_power_class
ORDER BY date, ags, max_power_class
"""

_OPERATOR_DAY_SQL = _JOINED_CTE + """
SELECT
    date,
    operator_id,
    CAST(COUNT(*) AS INTEGER) AS evse_count,
    SUM(utilization_pct * util_weight_min) FILTER (
        WHERE meets_coverage
            AND utilization_pct IS NOT NULL
            AND isfinite(utilization_pct)
            AND util_weight_min > 0
    ) / NULLIF(
        SUM(util_weight_min) FILTER (
            WHERE meets_coverage
                AND utilization_pct IS NOT NULL
                AND isfinite(utilization_pct)
                AND util_weight_min > 0
        ),
        0.0
    ) AS utilization_pct,
    SUM(CAST(COALESCE(out_of_order_min, 0) AS DOUBLE)) * 100.0
        / NULLIF(SUM(known_min), 0.0) AS out_of_order_pct,
    CAST(
        MEDIAN(price_kwh_time_weighted) FILTER (
            WHERE meets_coverage
                AND price_kwh_time_weighted IS NOT NULL
                AND isfinite(price_kwh_time_weighted)
        ) AS DOUBLE
    ) AS median_price_kwh,
    AVG(coverage_pct) FILTER (
        WHERE coverage_pct IS NOT NULL AND isfinite(coverage_pct)
    ) AS mean_coverage_pct
FROM joined
WHERE operator_id IS NOT NULL
GROUP BY date, operator_id
ORDER BY date, operator_id
"""


@dataclass(frozen=True)
class ServingResult:
    """Output paths and row counts from one :func:`build_serving` run.

    :param kreis_path: written ``serving/afir_kreis_day.parquet`` path
    :param operator_path: written ``serving/afir_operator_day.parquet`` path
    :param kreis_rows: number of rows written to ``afir_kreis_day.parquet``
    :param operator_rows: number of rows written to ``afir_operator_day.parquet``
    """

    kreis_path: Path
    operator_path: Path
    kreis_rows: int
    operator_rows: int


def _validate_min_coverage(min_coverage_pct: float) -> float:
    """Validate that ``min_coverage_pct`` is a finite percentage in ``[0, 100]``.

    :param min_coverage_pct: coverage threshold in percent
    :return: validated threshold as ``float``
    :raises ValueError: if the threshold is non-numeric, boolean, non-finite,
        or outside ``[0, 100]``
    """
    if (
        isinstance(min_coverage_pct, bool)
        or not isinstance(min_coverage_pct, (int, float))
        or not math.isfinite(min_coverage_pct)
        or not (0.0 <= float(min_coverage_pct) <= 100.0)
    ):
        raise ValueError(
            "min_coverage_pct must be a finite number in [0, 100], "
            f"got {min_coverage_pct!r}"
        )
    return float(min_coverage_pct)


def _discover_parquet_partitions(
    root: Path, pattern: re.Pattern[str], filename: str
) -> list[Path]:
    """List valid Hive-partitioned Parquet files under ``root`` chronologically.

    Ignores symlinks, unrelated directories, invalid ISO dates, and partitions
    missing ``filename`` so sparse or partially cleaned directories never break
    DuckDB scans.

    :param root: curated dataset root (e.g. ``curated/afir_daily``)
    :param pattern: regex with group 1 capturing an ISO ``YYYY-MM-DD`` date
    :param filename: expected Parquet filename inside each partition directory
    :return: sorted list of existing Parquet file paths
    """
    if not root.is_dir() or root.is_symlink():
        return []

    found: list[tuple[date, Path]] = []
    with os.scandir(root) as entries:
        for entry in entries:
            if not entry.is_dir(follow_symlinks=False):
                continue
            match = pattern.fullmatch(entry.name)
            if match is None:
                continue
            try:
                part_day = date.fromisoformat(match.group(1))
            except ValueError:
                continue
            parquet_path = Path(entry.path) / filename
            if parquet_path.is_file() and not parquet_path.is_symlink():
                found.append((part_day, parquet_path))

    found.sort(key=lambda item: item[0])
    return [path for _, path in found]


def _write_serving_table(
    table: pa.Table, schema: pa.Schema, base_dir: Path, filename: str
) -> Path:
    """Atomically write one ZSTD serving Parquet file under ``serving/``.

    Stages under ``<base_dir>/.staging/`` (reusing :func:`_staging_dir`),
    flushes and ``fsync``s the file, then replaces ``serving/<filename>`` via
    ``os.replace`` so concurrent readers or uploaders never see a partial file.

    :param table: aggregated Arrow table matching ``schema``
    :param schema: target PyArrow schema enforcing exact types and nullability
    :param base_dir: private AFIR data directory (``AFIR_DATA_DIR``)
    :param filename: target file name inside ``serving/``
    :return: path of the written Parquet file
    :raises OSError: if the file cannot be written or replaced
    """
    typed_table = table.select(schema.names).cast(schema)
    target = base_dir / SERVING_DIR / filename

    with _staging_dir(base_dir) as run_dir:
        staged = run_dir / filename
        with staged.open("wb") as handle:
            pq.write_table(typed_table, handle, compression="zstd")
            handle.flush()
            os.fsync(handle.fileno())
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(staged, target)
        _fsync_dir(target.parent)
    return target


def build_serving(
    data_dir: Path | str, *, min_coverage_pct: float = MIN_COVERAGE_PCT
) -> ServingResult:
    """Recompute the full-history AFIR serving Parquet files via DuckDB.

    Reads all valid partitions in ``curated/afir_daily/`` and
    ``curated/afir_sites/``, computes the district-day and operator-day
    aggregates in DuckDB SQL, and atomically replaces
    ``serving/afir_kreis_day.parquet`` and ``serving/afir_operator_day.parquet``.

    :param data_dir: private AFIR data directory (``AFIR_DATA_DIR``)
    :param min_coverage_pct: minimum ``coverage_pct`` required for a charging
        point to enter utilization and median price aggregates (defaults to
        :data:`MIN_COVERAGE_PCT` = ``80.0``)
    :return: :class:`ServingResult` with written file paths and row counts
    :raises ValueError: if ``min_coverage_pct`` is outside ``[0, 100]`` or
        non-finite
    :raises OSError: if an output file cannot be written
    """
    threshold = _validate_min_coverage(min_coverage_pct)
    base_dir = Path(data_dir)

    daily_files = _discover_parquet_partitions(
        base_dir / "curated" / "afir_daily", _DAILY_PART_RE, _DAILY_FILE
    )
    sites_files = _discover_parquet_partitions(
        base_dir / "curated" / "afir_sites", _SITES_PART_RE, _SITES_FILE
    )

    if not daily_files or not sites_files:
        kreis_table = KREIS_DAY_SCHEMA.empty_table()
        operator_table = OPERATOR_DAY_SCHEMA.empty_table()
    else:
        params = {
            "daily_files": [str(path) for path in daily_files],
            "sites_files": [str(path) for path in sites_files],
            "hpc_kw": float(HPC_THRESHOLD_KW),
            "schnell_kw": float(SCHNELL_THRESHOLD_KW),
            "min_coverage_pct": threshold,
        }
        # DuckDB spills to ``./.tmp`` by default; the container's CWD is not
        # writable, so spill below the data directory's staging area instead.
        with (
            _staging_dir(base_dir) as run_dir,
            duckdb.connect(
                config={"temp_directory": str(run_dir / "duckdb_tmp")}
            ) as con,
        ):
            kreis_table = con.execute(_KREIS_DAY_SQL, params).to_arrow_table()
            operator_table = con.execute(_OPERATOR_DAY_SQL, params).to_arrow_table()

    kreis_path = _write_serving_table(
        kreis_table, KREIS_DAY_SCHEMA, base_dir, KREIS_DAY_FILENAME
    )
    operator_path = _write_serving_table(
        operator_table, OPERATOR_DAY_SCHEMA, base_dir, OPERATOR_DAY_FILENAME
    )

    result = ServingResult(
        kreis_path=kreis_path,
        operator_path=operator_path,
        kreis_rows=kreis_table.num_rows,
        operator_rows=operator_table.num_rows,
    )
    logger.info(
        "Built AFIR serving tables: kreis_rows=%d operator_rows=%d "
        "(daily_partitions=%d, sites_partitions=%d, min_coverage_pct=%.1f)",
        result.kreis_rows,
        result.operator_rows,
        len(daily_files),
        len(sites_files),
        threshold,
    )
    return result
