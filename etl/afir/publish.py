"""Upload the AFIR serving files from hal to Cloudflare R2 (#94).

CLI entry point:

.. code-block:: bash

    uv run python -m etl.afir.publish [--dry-run] [--data-dir /data]

Only the two small files under ``<data_dir>/serving/`` (#87) leave hal; raw
data and ``curated/`` stay private. Upload, plausibility check and ``datenstand``
metadata reuse :mod:`etl.r2_storage`, driven by the separate ``AFIR_R2_*``
credentials so the GitHub workflows' ``R2_*`` set is never involved.
"""

from __future__ import annotations

import argparse
import logging
import os
from collections.abc import Sequence
from pathlib import Path

import pandas as pd

from etl.afir.collector.config import DEFAULT_DATA_DIR, ConfigError
from etl.afir.serving import KREIS_DAY_FILENAME, OPERATOR_DAY_FILENAME, SERVING_DIR
from etl.r2_storage import check_plausible, read_parquet, write_parquet

__all__ = ["DEFAULT_PREFIX", "ENV_PREFIX", "build_parser", "main", "publish_serving"]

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
    if not os.environ.get(f"{ENV_PREFIX}_BUCKET", "").strip():
        logger.info("%s_BUCKET is not set; skipping serving upload", ENV_PREFIX)
        return []
    missing = [name for name in _ENV_NAMES if not os.environ.get(name, "").strip()]
    if missing:
        raise ConfigError(f"Missing R2 variables: {', '.join(missing)}")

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
        uploaded = publish_serving(data_dir / SERVING_DIR, dry_run=args.dry_run)
    except ConfigError as exc:
        logger.error("Invalid configuration: %s", exc)
        return 2
    except Exception as exc:  # any failure gets one log line and exit code 1
        logger.error("Serving upload failed: %s: %s", type(exc).__name__, exc)
        return 1
    if uploaded:
        logger.info(
            "Uploaded %d serving file(s): %s", len(uploaded), ", ".join(uploaded)
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
