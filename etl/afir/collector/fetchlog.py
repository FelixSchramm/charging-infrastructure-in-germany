"""Fetch log: one JSON line per collector run, appended to an hourly file.

The processing needs the log to tell an outage (power, internet, Mobilithek) from
"free" (coverage) and to spot breaks in the delta chain (``reset``, ``limit``).
Each run of the collector loop (#72) appends one line to
``raw/afir/fetchlog/date=<YYYY-MM-DD>/<HH>Z.jsonl`` (run time in UTC). A period
without any line (Pi switched off) counts as an outage in the processing.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from etl.afir.collector.raw import _parse_line

FETCHLOG_DIR = Path("raw") / "afir" / "fetchlog"

# ``limit``: AFIR_MAX_PACKAGES_PER_DRAIN was reached before a 304 came, so
# packages are still waiting in the Mobilithek buffer (backlog).
FINAL_OUTCOMES = ("not_modified", "empty", "unavailable", "error", "limit")


@dataclass(frozen=True)
class FetchLogResult:
    """Outcome of one subscription in one run (one entry of ``results``).

    :param offer_id: ``offer_id`` of the subscription
    :param subscription_id: ``subscription_id`` of the subscription (the log
        stays in the private data directory)
    :param kind: ``dyn`` or ``stat``
    :param final_outcome: how the drain of this run ended, one of
        :data:`FINAL_OUTCOMES`
    :param packages: number of ``data`` packages stored in this run
    :param reset: ``True`` if the stored cursor was dropped before this run
        (``reset`` of :func:`etl.afir.collector.state.load_cursor`)
    :param http_status: HTTP status of the last request, ``None`` without response
    :param last_modified: ``Last-Modified`` of the last stored package, ``None``
        if none was stored
    :param bytes: summed size of the stored packages (``len(result.body)``)
    :param error: short reason for ``unavailable`` and ``error`` (never the URL),
        ``None`` otherwise
    :raises ValueError: if ``final_outcome`` is not in :data:`FINAL_OUTCOMES`
    """

    offer_id: str
    subscription_id: str
    kind: str
    final_outcome: str
    packages: int = 0
    reset: bool = False
    http_status: int | None = None
    last_modified: str | None = None
    bytes: int = 0
    error: str | None = None

    def __post_init__(self) -> None:
        """Reject an outcome the processing does not know.

        :raises ValueError: if ``final_outcome`` is not in :data:`FINAL_OUTCOMES`
        """
        if self.final_outcome not in FINAL_OUTCOMES:
            raise ValueError(f"unknown final_outcome {self.final_outcome!r}")


def _append_line(
    data_dir: Path, run_at: datetime, payload: Mapping[str, object]
) -> Path:
    """Append one JSON object line to the hourly fetch log.

    :param data_dir: data directory of the pipeline
    :param run_at: event time (timezone-aware); the file name uses it in UTC
    :param payload: JSON-serializable record written as one line
    :return: path of the hourly file the line was appended to
    :raises ValueError: if ``run_at`` has no time zone
    :raises OSError: if the file cannot be written
    """
    if run_at.tzinfo is None:
        # astimezone() would read a naive time as local time and shift the hour.
        raise ValueError("run_at has no time zone")
    run_utc = run_at.astimezone(timezone.utc)
    path = data_dir / FETCHLOG_DIR / f"date={run_utc:%Y-%m-%d}" / f"{run_utc:%H}Z.jsonl"

    line = {"run_at": run_utc.isoformat(timespec="milliseconds"), **payload}
    # json.dumps escapes newlines and non-ASCII text, so the entry is one ASCII line.
    data = (json.dumps(line) + "\n").encode("ascii")

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    return path


def append_fetchlog(
    data_dir: Path, run_at: datetime, results: Iterable[FetchLogResult]
) -> Path:
    """Append the line of one run to the hourly fetch log.

    The line is written with a single call, then flushed and synced to disk, so
    a power cut leaves at most a torn last line (skipped by
    :func:`iter_fetchlog`). A run without subscriptions writes an empty
    ``results`` list: the collector was running, there was just nothing to ask.
    Write errors are not swallowed.

    :param data_dir: data directory of the collector
    :param run_at: start of the run (timezone-aware); the file name uses it in UTC
    :param results: one entry per subscription polled in this run
    :return: path of the hourly file the line was appended to
    :raises ValueError: if ``run_at`` has no time zone
    :raises OSError: if the file cannot be written
    """
    return _append_line(
        data_dir, run_at, {"results": [asdict(result) for result in results]}
    )


def append_receiver_heartbeat(
    data_dir: Path, run_at: datetime, packages: Mapping[str, int]
) -> Path:
    """Append one minute heartbeat of the push receiver (#96) to the fetch log.

    Push subscriptions only deliver packages on status changes, so zero
    packages in a minute is normal. This heartbeat lets coverage processing
    (#78) distinguish a quiet minute from an outage of the receiver.

    :param data_dir: data directory of the pipeline
    :param run_at: heartbeat timestamp (timezone-aware); the file name uses UTC
    :param packages: mapping from ``offer_id`` to number of push packages
        received since the previous heartbeat
    :return: path of the hourly file the line was appended to
    :raises ValueError: if ``run_at`` has no time zone
    :raises OSError: if the file cannot be written
    """
    return _append_line(
        data_dir,
        run_at,
        {
            "source": "receiver",
            "alive": True,
            "packages": {
                str(offer_id): int(count) for offer_id, count in packages.items()
            },
        },
    )


def iter_fetchlog(path: Path) -> Iterator[dict]:
    """Read the runs of one hourly fetch log file in write order.

    A torn line (power cut) or a line that is not a JSON object is skipped with
    a warning; the lines after it are still read. A run lost this way counts as
    an outage in the processing, which is the safe reading.

    :param path: hourly file written by :func:`append_fetchlog`
    :return: iterator of runs with the keys ``run_at`` and ``results`` (list of
        dictionaries with the fields of :class:`FetchLogResult`)
    :raises OSError: if the file cannot be opened
    """
    with path.open("rb") as handle:
        for line in handle:
            record = _parse_line(line, path)
            if record is not None:
                yield record
