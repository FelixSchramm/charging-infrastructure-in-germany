"""Tests for the cursor state per subscription (files live in ``tmp_path``)."""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import pytest

from etl.afir.collector.client import Cursor, FetchResult
from etl.afir.collector.config import CollectorConfig, Subscription, load_config
from etl.afir.collector.state import (
    CURSOR_FILE,
    CursorLookup,
    load_cursor,
    save_cursor,
    touch_cursor,
)

LAST_MODIFIED = "Mon, 30 Nov 2026 08:00:17 GMT"
ETAG = '"Mon, 30 Nov 2026 08:00:17.148 GMT"'
NOW = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)

SUB_A = Subscription("offer-a", "101", "dyn", "operator-a")
SUB_B = Subscription("offer-b", "202", "stat", "operator-b")


@pytest.fixture
def config(tmp_path: Path) -> CollectorConfig:
    """Build a config with the default max age of 60 minutes.

    :param tmp_path: temporary directory provided by pytest
    :return: config whose data directory is ``tmp_path``
    """
    return load_config(env={}, data_dir=tmp_path)


def _data(etag: str | None = ETAG, last_modified: str | None = LAST_MODIFIED):
    """Build a ``data`` fetch result.

    :param etag: ``ETag`` header, ``None`` for none
    :param last_modified: ``Last-Modified`` header, ``None`` for none
    :return: result with outcome ``data``
    """
    return FetchResult("data", 200, body=b"{}", last_modified=last_modified, etag=etag)


def _stored(config: CollectorConfig) -> dict:
    """Read the cursor file as plain JSON.

    :param config: collector settings
    :return: decoded file content
    """
    return json.loads((config.data_dir / CURSOR_FILE).read_text(encoding="utf-8"))


def test_missing_file_is_empty_state(config: CollectorConfig) -> None:
    assert load_cursor(SUB_A, config, NOW) == CursorLookup(None, reset=False)
    assert not (config.data_dir / CURSOR_FILE).exists()


def test_save_with_etag_and_last_modified_survives_restart(
    config: CollectorConfig,
) -> None:
    assert save_cursor(SUB_A, _data(), config, NOW) is True

    assert _stored(config) == {
        "101": {
            "last_modified": LAST_MODIFIED,
            "etag": ETAG,
            "updated_at": "2026-12-01T08:00:00+00:00",
        }
    }
    # A fresh load, as after a container restart, reads the same pointer.
    assert load_cursor(SUB_A, config, NOW + timedelta(minutes=5)) == CursorLookup(
        Cursor(LAST_MODIFIED, ETAG)
    )


def test_save_without_etag_keeps_last_modified_only(config: CollectorConfig) -> None:
    save_cursor(SUB_A, _data(etag=None), config, NOW)

    assert _stored(config)["101"]["etag"] is None
    assert load_cursor(SUB_A, config, NOW).cursor == Cursor(LAST_MODIFIED)


def test_save_without_last_modified_keeps_etag_only(config: CollectorConfig) -> None:
    save_cursor(SUB_A, _data(last_modified=None), config, NOW)

    assert load_cursor(SUB_A, config, NOW).cursor == Cursor(etag=ETAG)


def test_save_overwrites_and_keeps_other_subscriptions(
    config: CollectorConfig,
) -> None:
    save_cursor(SUB_A, _data(etag='"one"'), config, NOW)
    save_cursor(SUB_B, _data(etag='"other"'), config, NOW)
    save_cursor(SUB_A, _data(etag='"two"'), config, NOW + timedelta(minutes=1))

    assert load_cursor(SUB_A, config, NOW).cursor.etag == '"two"'
    assert load_cursor(SUB_B, config, NOW).cursor.etag == '"other"'


def test_save_without_any_pointer_warns_and_keeps_old_cursor(
    config: CollectorConfig, caplog: pytest.LogCaptureFixture
) -> None:
    save_cursor(SUB_A, _data(), config, NOW)

    with caplog.at_level(logging.WARNING):
        saved = save_cursor(SUB_A, _data(etag=None, last_modified=None), config, NOW)

    assert saved is False
    assert "neither ETag nor Last-Modified" in caplog.text
    assert not any("101" in message for message in caplog.messages)
    assert load_cursor(SUB_A, config, NOW).cursor == Cursor(LAST_MODIFIED, ETAG)


@pytest.mark.parametrize("outcome", ["not_modified", "empty", "unavailable", "error"])
def test_save_only_follows_data(config: CollectorConfig, outcome: str) -> None:
    with pytest.raises(ValueError, match="only follows outcome 'data'"):
        save_cursor(SUB_A, FetchResult(outcome), config, NOW)
    assert not (config.data_dir / CURSOR_FILE).exists()


def test_write_is_atomic_and_leaves_no_temporary_file(
    config: CollectorConfig,
) -> None:
    save_cursor(SUB_A, _data(), config, NOW)

    state_dir = config.data_dir / CURSOR_FILE.parent
    assert [p.name for p in state_dir.iterdir()] == ["cursor.json"]


def test_failed_write_keeps_the_previous_file(config: CollectorConfig) -> None:
    save_cursor(SUB_A, _data(etag='"old"'), config, NOW)
    before = (config.data_dir / CURSOR_FILE).read_text(encoding="utf-8")

    with mock.patch("etl.afir.collector.state.os.replace", side_effect=OSError("boom")):
        with pytest.raises(OSError):
            save_cursor(SUB_A, _data(etag='"new"'), config, NOW)

    assert (config.data_dir / CURSOR_FILE).read_text(encoding="utf-8") == before


def test_data_is_flushed_before_the_replace(config: CollectorConfig) -> None:
    order: list[str] = []
    real_fsync, real_replace = os.fsync, os.replace
    with (
        mock.patch(
            "etl.afir.collector.state.os.fsync",
            side_effect=lambda fd: (order.append("fsync"), real_fsync(fd))[1],
        ),
        mock.patch(
            "etl.afir.collector.state.os.replace",
            side_effect=lambda a, b: (order.append("replace"), real_replace(a, b))[1],
        ),
    ):
        save_cursor(SUB_A, _data(), config, NOW)

    assert order == ["fsync", "replace"]


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        "[]",
        '"text"',
        "",
        b"\xff\xfe\x00",
    ],
)
def test_broken_file_is_empty_state_with_warning(
    config: CollectorConfig, caplog: pytest.LogCaptureFixture, content: str | bytes
) -> None:
    path = config.data_dir / CURSOR_FILE
    path.parent.mkdir(parents=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        lookup = load_cursor(SUB_A, config, NOW)

    assert lookup == CursorLookup(None, reset=False)
    assert "Cursor file" in caplog.text

    # The next save replaces the broken file with a valid one.
    save_cursor(SUB_A, _data(), config, NOW)
    assert load_cursor(SUB_A, config, NOW).cursor == Cursor(LAST_MODIFIED, ETAG)


@pytest.mark.parametrize(
    "entry",
    [
        "text",
        {"etag": ETAG},
        {"etag": ETAG, "updated_at": "yesterday"},
        {"etag": ETAG, "updated_at": "2026-12-01T08:00:00"},
        {"etag": ETAG, "updated_at": 5},
        {"updated_at": "2026-12-01T08:00:00+00:00"},
        {"etag": "", "updated_at": "2026-12-01T08:00:00+00:00"},
        {"etag": 7, "updated_at": "2026-12-01T08:00:00+00:00"},
    ],
)
def test_invalid_entry_is_dropped_and_valid_one_kept(
    config: CollectorConfig, caplog: pytest.LogCaptureFixture, entry: object
) -> None:
    path = config.data_dir / CURSOR_FILE
    path.parent.mkdir(parents=True)
    good = {"etag": ETAG, "updated_at": "2026-12-01T08:00:00+00:00"}
    path.write_text(json.dumps({"101": entry, "202": good}), encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        assert load_cursor(SUB_A, config, NOW) == CursorLookup(None, reset=False)
        assert load_cursor(SUB_B, config, NOW).cursor == Cursor(etag=ETAG)

    assert "Dropped 1 invalid cursor entries" in caplog.text


def test_stale_cursor_is_reset_and_deleted(
    config: CollectorConfig, caplog: pytest.LogCaptureFixture
) -> None:
    save_cursor(SUB_A, _data(), config, NOW)
    save_cursor(SUB_B, _data(), config, NOW + timedelta(minutes=30))

    with caplog.at_level(logging.INFO):
        lookup = load_cursor(SUB_A, config, NOW + timedelta(minutes=61))

    assert lookup == CursorLookup(None, reset=True)
    assert not any("101" in message for message in caplog.messages)
    # The pointer is gone from the file, the other subscription is untouched.
    assert list(_stored(config)) == ["202"]
    # A second look does not report the same reset again.
    assert load_cursor(SUB_A, config, NOW + timedelta(minutes=62)) == CursorLookup(None)


def test_cursor_exactly_at_max_age_is_kept(config: CollectorConfig) -> None:
    save_cursor(SUB_A, _data(), config, NOW)

    lookup = load_cursor(SUB_A, config, NOW + timedelta(minutes=60))

    assert lookup == CursorLookup(Cursor(LAST_MODIFIED, ETAG), reset=False)


def test_max_age_comes_from_the_config(tmp_path: Path) -> None:
    config = load_config(env={"AFIR_CURSOR_MAX_AGE_MIN": "5"}, data_dir=tmp_path)
    save_cursor(SUB_A, _data(), config, NOW)

    assert load_cursor(SUB_A, config, NOW + timedelta(minutes=6)).reset is True


def test_touch_moves_updated_at_but_not_the_pointer(config: CollectorConfig) -> None:
    save_cursor(SUB_A, _data(), config, NOW)

    touch_cursor(SUB_A, config, NOW + timedelta(minutes=50))

    assert _stored(config)["101"]["updated_at"] == "2026-12-01T08:50:00+00:00"
    # 61 min after the data, but only 11 min after the last confirmation.
    lookup = load_cursor(SUB_A, config, NOW + timedelta(minutes=61))
    assert lookup == CursorLookup(Cursor(LAST_MODIFIED, ETAG), reset=False)


def test_touch_without_cursor_does_nothing(config: CollectorConfig) -> None:
    touch_cursor(SUB_A, config, NOW)

    assert not (config.data_dir / CURSOR_FILE).exists()
