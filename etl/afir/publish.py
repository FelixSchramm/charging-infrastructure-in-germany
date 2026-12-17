"""Upload the AFIR serving files from hal to Cloudflare R2 (#94).

CLI entry point:

.. code-block:: bash

    uv run python -m etl.afir.publish [--dry-run] [--data-dir /data]

Three datasets leave hal, all under the ``afir/`` prefix:

- the two serving files under ``<data_dir>/serving/`` (#87), overwritten daily;
- ``curated/afir_daily/``, one object per Berlin day at
  ``afir/daily/date=YYYY-MM-DD/daily.parquet``; only days missing in R2 or
  rebuilt on hal since their upload are sent;
- the newest ``curated/afir_sites/`` snapshot as ``afir/afir_sites.parquet``,
  so daily rows can be joined to location, power and the BNetzA register.

Raw data, events, state and the quality report stay on hal. Upload, plausibility
check and ``datenstand`` metadata reuse :mod:`etl.r2_storage`, driven by the
separate ``AFIR_R2_*`` credentials so the GitHub workflows' ``R2_*`` set is
never involved.
"""

from __future__ import annotations

import argparse
import logging
import os
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

from etl.afir.collector.config import DEFAULT_DATA_DIR, ConfigError
from etl.afir.output import _DAILY_FILE, _SITES_FILE
from etl.afir.serving import (
    _DAILY_PART_RE,
    _SITES_PART_RE,
    KREIS_DAY_FILENAME,
    OPERATOR_DAY_FILENAME,
    SERVING_DIR,
    _discover_parquet_partitions,
)
from etl.r2_storage import check_plausible, list_objects, read_parquet, write_parquet

__all__ = [
    "DAILY_DIR",
    "DEFAULT_PREFIX",
    "ENV_PREFIX",
    "SITES_KEY",
    "build_parser",
    "main",
    "publish_curated",
    "publish_serving",
]

logger = logging.getLogger(__name__)

ENV_PREFIX = "AFIR_R2"
DEFAULT_PREFIX = "afir/"

_ENV_NAMES = tuple(
    f"{ENV_PREFIX}_{suffix}"
    for suffix in ("ENDPOINT", "BUCKET", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY")
)
# File name and the entity column that is compared next to the days.
_SERVING_FILES = ((KREIS_DAY_FILENAME, "ags"), (OPERATOR_DAY_FILENAME, "operator_id"))
_DAY_COLUMN = "date"
# Key parts below the prefix for the curated uploads.
DAILY_DIR = "daily/"
SITES_KEY = "afir_sites.parquet"
_POINT_COLUMN = "evse_id"
# R2 keeps LastModified in whole seconds; a little slack stops a file written in
# the same second as its upload from being sent again every night.
_MTIME_SLACK = timedelta(seconds=2)


def _r2_configured() -> bool:
    """Tell whether the AFIR upload is switched on.

    :return: ``False`` while ``AFIR_R2_BUCKET`` is unset or blank
    :raises ConfigError: if the bucket is set but another ``AFIR_R2_*``
        variable is missing
    """
    if not os.environ.get(f"{ENV_PREFIX}_BUCKET", "").strip():
        return False
    missing = [name for name in _ENV_NAMES if not os.environ.get(name, "").strip()]
    if missing:
        raise ConfigError(f"Missing R2 variables: {', '.join(missing)}")
    return True


def publish_serving(
    serving_dir: Path | str, prefix: str = DEFAULT_PREFIX, *, dry_run: bool = False
) -> list[str]:
    """Upload both serving files to R2 under fixed object keys.

    Does nothing (log hint, no error) while ``AFIR_R2_BUCKET`` is unset or
    blank, so tests and the operation before go-live need no R2. Both files
    are checked against their current R2 objects before either is uploaded:
    a new file must not be empty and must not contain fewer days or fewer
    districts (operators) than the old one. The object metadata ``datenstand``
    is the last day in the file.

    :param serving_dir: directory with ``afir_kreis_day.parquet`` and
        ``afir_operator_day.parquet`` (``<AFIR_DATA_DIR>/serving``)
    :param prefix: key prefix in the bucket, including the trailing slash
    :param dry_run: read and check, but do not upload anything
    :return: object keys that were uploaded; empty when skipped or in a dry run
    :raises ConfigError: if the bucket is set but another ``AFIR_R2_*``
        variable is missing
    :raises FileNotFoundError: if a serving file does not exist
    :raises ValueError: if a plausibility check fails (nothing is uploaded)
    """
    if not _r2_configured():
        logger.info("%s_BUCKET is not set; skipping serving upload", ENV_PREFIX)
        return []

    pending = []
    for filename, entity_column in _SERVING_FILES:
        key = f"{prefix}{filename}"
        new = pd.read_parquet(Path(serving_dir) / filename)
        previous = read_parquet(key, env_prefix=ENV_PREFIX)
        # Full-history files only grow, so any shrinkage means lost data.
        for column in (_DAY_COLUMN, entity_column):
            check_plausible(new, key, previous, column, min_keep_ratio=1.0)
        pending.append((key, new, previous, entity_column))

    uploaded = []
    for key, new, previous, entity_column in pending:
        datenstand = pd.Timestamp(new[_DAY_COLUMN].max()).date().isoformat()
        if dry_run:
            logger.info(
                "Dry run: would upload %s (%d rows, datenstand %s)",
                key,
                len(new),
                datenstand,
            )
            continue
        write_parquet(
            new, key, previous, entity_column, datenstand, env_prefix=ENV_PREFIX
        )
        uploaded.append(key)
    return uploaded


def _upload(
    df: pd.DataFrame,
    key: str,
    previous: pd.DataFrame | None,
    datenstand: str,
    dry_run: bool,
) -> bool:
    """Check one curated file against its R2 object and upload it.

    :param df: new content
    :param key: object key
    :param previous: current content of the object, or ``None`` if it is new
    :param datenstand: ``datenstand`` metadata (ISO day)
    :param dry_run: check only, upload nothing
    :return: ``True`` if the object was uploaded
    :raises ValueError: if the new file is empty or has under 90 % of the
        previous charging points
    """
    check_plausible(df, key, previous, _POINT_COLUMN)
    if dry_run:
        logger.info(
            "Dry run: would upload %s (%d rows, datenstand %s)",
            key,
            len(df),
            datenstand,
        )
        return False
    write_parquet(df, key, previous, _POINT_COLUMN, datenstand, env_prefix=ENV_PREFIX)
    return True


def _is_current(path: Path, key: str, remote: dict) -> bool:
    """Tell whether the R2 object was uploaded after the local file was written.

    :param path: local Parquet file
    :param key: object key
    :param remote: key -> ``LastModified`` from :func:`etl.r2_storage.list_objects`
    :return: ``True`` if the object exists and is not older than the file
    """
    local_time = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    return key in remote and remote[key] >= local_time - _MTIME_SLACK


def _publish_daily(data_dir: Path, prefix: str, dry_run: bool) -> list[str]:
    """Upload every ``afir_daily`` day that is missing in R2 or newer on hal.

    A day counts as newer when its local file was written after the object's
    ``LastModified``, e.g. after a manual rebuild with ``build_day``. Days are
    sent oldest first; the first failing day stops the run, the next run
    retries it because it is still missing or newer. An empty day that is not
    in R2 yet (e.g. the day before the first subscription delivered) is
    skipped with a warning; an empty file never replaces an existing object.

    :param data_dir: private AFIR data directory
    :param prefix: key prefix in the bucket, including the trailing slash
    :param dry_run: check only, upload nothing
    :return: uploaded object keys
    """
    files = _discover_parquet_partitions(
        data_dir / "curated" / "afir_daily", _DAILY_PART_RE, _DAILY_FILE
    )
    remote = list_objects(f"{prefix}{DAILY_DIR}", env_prefix=ENV_PREFIX)
    uploaded = []
    for path in files:
        partition = path.parent.name
        key = f"{prefix}{DAILY_DIR}{partition}/{_DAILY_FILE}"
        if _is_current(path, key, remote):
            continue
        previous = read_parquet(key, env_prefix=ENV_PREFIX) if key in remote else None
        day = _DAILY_PART_RE.fullmatch(partition).group(1)
        df = pd.read_parquet(path)
        if df.empty and key not in remote:
            logger.warning("%s is empty; not uploading %s", path, key)
            continue
        if _upload(df, key, previous, day, dry_run):
            uploaded.append(key)
    return uploaded


def _publish_sites(data_dir: Path, prefix: str, dry_run: bool) -> list[str]:
    """Overwrite ``afir_sites.parquet`` in R2 with the newest local snapshot.

    Skipped when the object was uploaded after the snapshot was written.

    :param data_dir: private AFIR data directory
    :param prefix: key prefix in the bucket, including the trailing slash
    :param dry_run: check only, upload nothing
    :return: uploaded object key, or an empty list
    """
    files = _discover_parquet_partitions(
        data_dir / "curated" / "afir_sites", _SITES_PART_RE, _SITES_FILE
    )
    if not files:
        logger.info("No afir_sites snapshot yet; skipping sites upload")
        return []
    newest = files[-1]
    key = f"{prefix}{SITES_KEY}"
    if _is_current(newest, key, list_objects(key, env_prefix=ENV_PREFIX)):
        return []
    snapshot_day = _SITES_PART_RE.fullmatch(newest.parent.name).group(1)
    previous = read_parquet(key, env_prefix=ENV_PREFIX)
    if _upload(pd.read_parquet(newest), key, previous, snapshot_day, dry_run):
        return [key]
    return []


def publish_curated(
    data_dir: Path | str, prefix: str = DEFAULT_PREFIX, *, dry_run: bool = False
) -> list[str]:
    """Upload ``afir_daily`` per day and the newest ``afir_sites`` snapshot to R2.

    Does nothing (log hint, no error) while ``AFIR_R2_BUCKET`` is unset or
    blank. Each object must not be empty and must keep at least 90 % of the
    charging points (``evse_id``) of the object it replaces.

    :param data_dir: private AFIR data directory (``AFIR_DATA_DIR``)
    :param prefix: key prefix in the bucket, including the trailing slash
    :param dry_run: read and check, but do not upload anything
    :return: object keys that were uploaded, daily days first, then the sites
    :raises ConfigError: if the bucket is set but another ``AFIR_R2_*``
        variable is missing
    :raises ValueError: if a plausibility check fails (that object and, for
        daily files, all later days stay unsent)
    """
    if not _r2_configured():
        logger.info("%s_BUCKET is not set; skipping curated upload", ENV_PREFIX)
        return []
    base = Path(data_dir)
    return _publish_daily(base, prefix, dry_run) + _publish_sites(base, prefix, dry_run)


def build_parser() -> argparse.ArgumentParser:
    """Create the argument parser for the ``publish`` CLI.

    :return: configured ``ArgumentParser`` instance
    """
    parser = argparse.ArgumentParser(
        prog="python -m etl.afir.publish",
        description="Upload the AFIR serving files to Cloudflare R2.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run all checks against R2, but do not upload anything.",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Pipeline data directory (overrides AFIR_DATA_DIR, default /data).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the ``publish`` CLI.

    :param argv: optional argument list; defaults to ``sys.argv[1:]``
    :return: process exit code (``0`` on success or skipped upload, ``1`` if a
        check or the upload failed, ``2`` on invalid configuration)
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
        steps = (
            (
                "Serving",
                lambda: publish_serving(data_dir / SERVING_DIR, dry_run=args.dry_run),
            ),
            ("Curated", lambda: publish_curated(data_dir, dry_run=args.dry_run)),
        )
        uploaded: list[str] = []
        failed = False
        for name, step in steps:
            try:
                uploaded += step()
            except ConfigError:
                raise
            except Exception as exc:  # one log line per step, then the next step
                logger.error("%s upload failed: %s: %s", name, type(exc).__name__, exc)
                failed = True
    except ConfigError as exc:
        logger.error("Invalid configuration: %s", exc)
        return 2
    if failed:
        return 1
    if uploaded:
        logger.info("Uploaded %d file(s): %s", len(uploaded), ", ".join(uploaded))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
