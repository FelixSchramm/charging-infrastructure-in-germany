"""CLI entry point for the AFIR Mobilithek collector.

Scaffold only: parses command-line options and logs the resolved settings.
Subscription loading and the polling loop are added in subsequent issues.
"""

from __future__ import annotations

import argparse
import logging
import os
from collections.abc import Sequence
from pathlib import Path

DEFAULT_DATA_DIR = Path("/data")

logger = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    """Create the argument parser for the collector CLI.

    :return: configured ``ArgumentParser`` instance
    """
    parser = argparse.ArgumentParser(
        prog="python -m etl.afir.collector.main",
        description="Collect AFIR charging infrastructure packages from Mobilithek.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single collection cycle and exit.",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Directory for raw data, state and logs (overrides AFIR_DATA_DIR).",
    )
    return parser


def resolve_data_dir(cli_data_dir: Path | None) -> Path:
    """Resolve the collector data directory from CLI option or environment.

    :param cli_data_dir: value passed via ``--data-dir``, or ``None``
    :return: resolved data directory path
    """
    if cli_data_dir is not None:
        return cli_data_dir
    env_value = os.environ.get("AFIR_DATA_DIR", "").strip()
    if env_value:
        return Path(env_value)
    return DEFAULT_DATA_DIR


def main(argv: Sequence[str] | None = None) -> int:
    """Run the collector CLI scaffold.

    :param argv: optional argument list; defaults to ``sys.argv[1:]``
    :return: process exit code (``0`` on success)
    """
    args = build_parser().parse_args(argv)
    # Configure logging only when no root handlers exist so pytest caplog works.
    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )

    data_dir = resolve_data_dir(args.data_dir)
    logger.info(
        "AFIR collector scaffold started (once=%s, data_dir=%s)",
        args.once,
        data_dir,
    )
    logger.info(
        "No subscriptions configured yet; scaffold exiting without fetching.",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
