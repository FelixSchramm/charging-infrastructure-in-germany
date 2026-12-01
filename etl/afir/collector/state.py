"""Cursor state per subscription, kept in ``<data_dir>/state/cursor.json``.

The cursor points to the last package that is already stored, so every package
is fetched exactly once, also after a container restart. The file maps the
``subscription_id`` to ``last_modified``, ``etag`` and ``updated_at`` (UTC time
of the confirming fetch).

Ordering contract for the collector loop (#72): call :func:`save_cursor` only
**after** the package is in the raw data (#70). A crash in between then
re-fetches the package instead of losing it.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from etl.afir.collector.client import Cursor, FetchResult
from etl.afir.collector.config import CollectorConfig, Subscription

logger = logging.getLogger(__name__)

CURSOR_FILE = Path("state") / "cursor.json"

# Entry of the file: the pointer and the time it was last confirmed.
_Entries = dict[str, tuple[Cursor, datetime]]


@dataclass(frozen=True)
class CursorLookup:
    """Result of :func:`load_cursor`.

    :param cursor: pointer to continue from, ``None`` if the next fetch has to
        start at the snapshot
    :param reset: ``True`` if a stored cursor was dropped because it was older
        than ``AFIR_CURSOR_MAX_AGE_MIN``; the chain of packages is then
        interrupted and the fetch log (#71) must record a ``reset``
    """

    cursor: Cursor | None
    reset: bool = False


def _optional_text(raw: dict, field: str) -> str | None:
    """Read an optional text field of a stored entry.

    :param raw: stored entry
    :param field: field name
    :return: the text, ``None`` if the field is absent or ``null``
    :raises ValueError: if the value is neither ``null`` nor a non-empty string
    """
    value = raw.get(field)
    if value is None:
        return None
    if isinstance(value, str) and value:
        return value
    raise ValueError(f"field {field!r} must be a non-empty string or null")


def _parse_entry(raw: object) -> tuple[Cursor, datetime]:
    """Validate one stored entry.

    :param raw: decoded JSON value of one subscription
    :return: cursor and the time it was last confirmed (timezone-aware)
    :raises ValueError: if the entry is malformed
    """
    if not isinstance(raw, dict):
        raise ValueError("entry is not an object")
    updated_at = raw.get("updated_at")
    if not isinstance(updated_at, str):
        raise ValueError("field 'updated_at' must be a string")
    parsed = datetime.fromisoformat(updated_at)
    if parsed.tzinfo is None:
        # A naive time cannot be compared with the aware "now".
        raise ValueError("field 'updated_at' has no time zone")
    cursor = Cursor(_optional_text(raw, "last_modified"), _optional_text(raw, "etag"))
    return cursor, parsed


def _read_entries(path: Path) -> _Entries:
    """Read the cursor file; a missing or broken file is an empty state.

    A broken file must not stop the collector: the affected subscriptions start
    again at the snapshot. Messages carry the path but never a subscription id.

    :param path: cursor file
    :return: valid entries by ``subscription_id``
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:  # ValueError: bad JSON or encoding
        logger.warning("Cursor file %s is unreadable (%s); starting empty", path, exc)
        return {}
    if not isinstance(raw, dict):
        logger.warning("Cursor file %s is not a JSON object; starting empty", path)
        return {}

    entries: _Entries = {}
    dropped = 0
    for subscription_id, value in raw.items():
        try:
            entries[subscription_id] = _parse_entry(value)
        except ValueError:
            dropped += 1
    if dropped:
        logger.warning("Dropped %d invalid cursor entries from %s", dropped, path)
    return entries


def _write_entries(path: Path, entries: _Entries) -> None:
    """Replace the cursor file atomically.

    The data goes to a temporary file in the same directory and is flushed to
    disk before :func:`os.replace`, so a power cut leaves the old or the new
    file, never a half-written one.

    :param path: cursor file
    :param entries: complete new content
    :raises OSError: if the file cannot be written
    """
    payload = {
        subscription_id: {
            "last_modified": cursor.last_modified,
            "etag": cursor.etag,
            "updated_at": updated_at.astimezone(timezone.utc).isoformat(
                timespec="seconds"
            ),
        }
        for subscription_id, (cursor, updated_at) in entries.items()
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(path.name + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp_path, path)


def load_cursor(
    sub: Subscription, config: CollectorConfig, now: datetime | None = None
) -> CursorLookup:
    """Return the stored cursor of a subscription, resetting a stale one.

    A cursor older than ``config.cursor_max_age_min`` is deleted from the file:
    buffered packages may have expired, so the chain is broken and the next
    fetch has to start at the snapshot.

    :param sub: subscription to look up
    :param config: collector settings; ``data_dir`` and ``cursor_max_age_min``
    :param now: current time (timezone-aware), defaults to the real UTC time
    :return: the cursor, or ``None`` with ``reset`` telling whether one was dropped
    :raises OSError: if a stale entry cannot be removed from the file
    """
    path = config.data_dir / CURSOR_FILE
    entries = _read_entries(path)
    entry = entries.get(sub.subscription_id)
    if entry is None:
        return CursorLookup(None)

    cursor, updated_at = entry
    now = now or datetime.now(timezone.utc)
    if now - updated_at <= timedelta(minutes=config.cursor_max_age_min):
        return CursorLookup(cursor)

    del entries[sub.subscription_id]
    _write_entries(path, entries)
    logger.info(
        "Cursor of subscription %r older than %d min, reset to snapshot",
        sub.operator,
        config.cursor_max_age_min,
    )
    return CursorLookup(None, reset=True)


def save_cursor(
    sub: Subscription,
    result: FetchResult,
    config: CollectorConfig,
    now: datetime | None = None,
) -> bool:
    """Store the pointer of a ``data`` result; call it after the raw write (#70).

    :param sub: subscription the result belongs to
    :param result: result of :func:`etl.afir.collector.client.fetch_one`
    :param config: collector settings; ``data_dir`` is used
    :param now: fetch time (timezone-aware), defaults to the real UTC time
    :return: ``True`` if the cursor was stored, ``False`` if the API sent neither
        ``ETag`` nor ``Last-Modified``; the old cursor stays and a warning is logged
    :raises ValueError: if ``result`` is not outcome ``data``
    :raises OSError: if the file cannot be written
    """
    if result.outcome != "data":
        raise ValueError(f"cursor only follows outcome 'data', got {result.outcome!r}")
    if not result.etag and not result.last_modified:
        logger.warning(
            "Package of subscription %r has neither ETag nor Last-Modified; "
            "cursor not updated",
            sub.operator,
        )
        return False

    path = config.data_dir / CURSOR_FILE
    entries = _read_entries(path)
    entries[sub.subscription_id] = (
        Cursor(result.last_modified, result.etag),
        now or datetime.now(timezone.utc),
    )
    _write_entries(path, entries)
    return True


def touch_cursor(
    sub: Subscription, config: CollectorConfig, now: datetime | None = None
) -> None:
    """Confirm the stored cursor after ``not_modified`` or ``empty``.

    The pointer stays, only ``updated_at`` moves. Without it a quiet
    subscription would be reset after ``AFIR_CURSOR_MAX_AGE_MIN`` although the
    last poll confirmed that nothing newer exists. Do not call it for
    ``error`` or ``unavailable``: then the chain is not confirmed.

    :param sub: subscription that was polled successfully
    :param config: collector settings; ``data_dir`` is used
    :param now: poll time (timezone-aware), defaults to the real UTC time
    :raises OSError: if the file cannot be written
    """
    path = config.data_dir / CURSOR_FILE
    entries = _read_entries(path)
    entry = entries.get(sub.subscription_id)
    if entry is None:
        return
    entries[sub.subscription_id] = (entry[0], now or datetime.now(timezone.utc))
    _write_entries(path, entries)
