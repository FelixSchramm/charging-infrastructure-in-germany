"""Raw package storage: one gzip JSON-lines file per offer and UTC hour.

Every ``data`` package is stored unchanged because the raw data is the source of
every later recomputation. Delta offers deliver up to one package per second, so
a file per package would mean up to 86,400 files per day and offer (bad for the
microSD). Instead each package is one JSON line, appended as its own gzip member
to ``raw/afir/<kind>/offer_id=<offer_id>/date=<YYYY-MM-DD>/<HH>Z.jsonl.gz``
(fetch time in UTC). A gzip file with several members reads like one stream.

Ordering contract for the collector loop (#72): call
:func:`etl.afir.collector.state.save_cursor` only **after** :func:`append_raw`
returned.
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import re
import zlib
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

from etl.afir.collector.client import FetchResult
from etl.afir.collector.config import Subscription

logger = logging.getLogger(__name__)

RAW_DIR = Path("raw") / "afir"

# ``kind`` and ``offer_id`` become directory names. ``offer_id`` is free text from
# the private subscription list, so separators and a leading dot (``..``) must
# not get through.
_SAFE_SEGMENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")


class RawWrite(NamedTuple):
    """Result of :func:`append_raw`.

    :param path: hourly file the package was appended to
    :param bytes_written: size of the appended gzip member (compressed bytes
        added to the file)
    """

    path: Path
    bytes_written: int


def _safe_segment(value: str, field: str) -> str:
    """Check that a value can be used as one directory name.

    :param value: value to check
    :param field: field name for the error message
    :return: ``value`` unchanged
    :raises ValueError: if it contains anything but letters, digits, ``_``, ``.``
        and ``-`` or starts with a dot
    """
    if not _SAFE_SEGMENT.fullmatch(value):
        raise ValueError(f"{field} {value!r} is not usable as a directory name")
    return value


def _raw_path(data_dir: Path, sub: Subscription, fetched_utc: datetime) -> Path:
    """Build the hourly file path of a package.

    :param data_dir: data directory of the collector
    :param sub: subscription the package belongs to
    :param fetched_utc: fetch time in UTC
    :return: ``<data_dir>/raw/afir/<kind>/offer_id=<id>/date=<date>/<HH>Z.jsonl.gz``
    :raises ValueError: if ``kind`` or ``offer_id`` is not a safe directory name
    """
    return (
        data_dir
        / RAW_DIR
        / _safe_segment(sub.kind, "kind")
        / f"offer_id={_safe_segment(sub.offer_id, 'offer_id')}"
        / f"date={fetched_utc:%Y-%m-%d}"
        / f"{fetched_utc:%H}Z.jsonl.gz"
    )


def append_raw(
    data_dir: Path,
    sub: Subscription,
    result: FetchResult,
    fetched_at: datetime,
    *,
    source: str | None = None,
    received_at: str | None = None,
    seq: int | None = None,
) -> RawWrite:
    """Append a ``data`` package to the hourly file of its offer.

    The line is compressed in memory and written with a single call, then
    flushed and synced to disk, so a power cut leaves at most a torn last member
    (see :func:`iter_raw`). Write errors are not swallowed: the caller must not
    save the cursor then, the package is fetched again.

    :param data_dir: data directory of the collector
    :param sub: subscription the package belongs to
    :param result: result of :func:`etl.afir.collector.client.fetch_one` (or a
        push receiver payload wrapped in :class:`FetchResult`)
    :param fetched_at: fetch or receive time (timezone-aware); the file name
        uses it in UTC
    :param source: optional ingestion source label, e.g. ``"push"`` (#96);
        omitted from the JSON record when ``None``
    :param received_at: optional UTC timestamp string with nanosecond precision
        for parallel push ordering (#96); omitted when ``None``
    :param seq: optional per-process sequence number for push ordering (#96);
        omitted when ``None``
    :return: path of the hourly file and number of bytes appended to it
    :raises ValueError: if ``result`` is not a ``data`` result with a body,
        ``fetched_at`` has no time zone or ``kind``/``offer_id`` is not a safe
        directory name
    :raises OSError: if the file cannot be written
    """
    if result.outcome != "data" or result.body is None:
        raise ValueError(
            f"only outcome 'data' with a body is stored, got {result.outcome!r}"
        )
    if fetched_at.tzinfo is None:
        # astimezone() would read a naive time as local time and shift the hour.
        raise ValueError("fetched_at has no time zone")
    fetched_utc = fetched_at.astimezone(timezone.utc)
    path = _raw_path(data_dir, sub, fetched_utc)

    record: dict[str, object] = {
        "fetched_at": fetched_utc.isoformat(timespec="milliseconds"),
        "subscription_id": sub.subscription_id,
        "last_modified": result.last_modified,
        "etag": result.etag,
        "content_type": result.content_type,
        # surrogateescape keeps bytes that are not valid UTF-8 (e.g. XML in
        # ISO-8859-1) lossless; json.dumps escapes them as \udcXX.
        "body": result.body.decode("utf-8", errors="surrogateescape"),
    }
    if source is not None:
        record["source"] = source
    if received_at is not None:
        record["received_at"] = received_at
    if seq is not None:
        record["seq"] = seq
    # json.dumps escapes newlines, so the record is exactly one line.
    member = gzip.compress((json.dumps(record) + "\n").encode("ascii"), mtime=0)

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab") as handle:
        handle.write(member)
        handle.flush()
        os.fsync(handle.fileno())
    return RawWrite(path, len(member))


def _parse_line(line: bytes, path: Path) -> dict | None:
    """Decode one stored line.

    :param line: line of the decompressed file
    :param path: file the line comes from, for the warning
    :return: the record, ``None`` (with a warning) if the line is cut off or not
        a JSON object
    """
    try:
        record = json.loads(line)
    except ValueError:  # JSONDecodeError and UnicodeDecodeError
        record = None
    if not isinstance(record, dict):
        logger.warning("Skipped a truncated or invalid line in %s", path)
        return None
    return record


def iter_raw(path: Path) -> Iterator[dict]:
    """Read the stored packages of one hourly file in write order.

    A power cut can leave the last gzip member torn. The readable records before
    it are still returned, the damaged rest is skipped with a warning instead of
    aborting. Damage in the middle of the file (a torn member that later
    appends followed) ends the read at that point, the records after it cannot
    be decoded.

    :param path: hourly file written by :func:`append_raw`
    :return: iterator of records with the keys ``fetched_at``,
        ``subscription_id``, ``last_modified``, ``etag``, ``content_type`` and
        ``body`` (text; ``body.encode("utf-8", "surrogateescape")`` restores the
        original bytes)
    :raises OSError: if the file cannot be opened
    """
    with gzip.open(path, "rb") as handle:
        try:
            for line in handle:
                record = _parse_line(line, path)
                if record is not None:
                    yield record
        except (EOFError, gzip.BadGzipFile, zlib.error) as exc:
            # EOFError: cut-off member; BadGzipFile: CRC or header damage. Other
            # OSErrors (disk read errors) are real problems and propagate.
            logger.warning("Stopped reading %s at damaged data (%s)", path, exc)
