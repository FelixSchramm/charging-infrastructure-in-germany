"""Tests for AFIR raw-data and event retention (``etl.afir.retention``)."""

from __future__ import annotations

import gzip
import logging
import os
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from etl.afir.collector.config import ConfigError
from etl.afir.output import DAILY_SCHEMA, write_daily
from etl.afir.retention import (
    LAST_BUILT_DAY_FILE,
    berlin_days_for_utc_day,
    cleanup_events,
    cleanup_raw,
    main,
    read_last_built_day,
    resolve_retention_days,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
_SAMPLE_LOG_BYTES = b"sample-payload"
_SAMPLE_RAW_GZ = gzip.compress(
    b'{"fetched_at":"2026-11-01T08:00:00.000+00:00","body":"{}"}\n',
    mtime=0,
)


def _write_last_built_day(data_dir: Path, value: str) -> Path:
    """Write ``value`` into ``<data_dir>/state/last_built_day``.

    :param data_dir: temporary pipeline data directory
    :param value: file content to write
    :return: path of the written marker file
    """
    path = data_dir / LAST_BUILT_DAY_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8")
    return path


def _make_raw_day(
    data_dir: Path,
    kind: str,
    utc_day: str,
    *,
    offer_id: str | None = None,
    files: dict[str, bytes] | None = None,
) -> Path:
    """Create a ``date=<utc_day>`` raw partition with optional files.

    :param data_dir: temporary pipeline data directory
    :param kind: ``"dyn"``, ``"stat"``, or ``"fetchlog"``
    :param utc_day: UTC date directory suffix (``YYYY-MM-DD``)
    :param offer_id: offer identifier for ``dyn`` and ``stat``
    :param files: mapping from filename to bytes; defaults to one sample file
    :return: created ``date=<utc_day>`` directory path
    """
    if kind == "fetchlog":
        day_dir = data_dir / "raw" / "afir" / "fetchlog" / f"date={utc_day}"
        default_name = "08Z.jsonl"
        default_bytes = _SAMPLE_LOG_BYTES
    else:
        assert offer_id is not None
        day_dir = (
            data_dir
            / "raw"
            / "afir"
            / kind
            / f"offer_id={offer_id}"
            / f"date={utc_day}"
        )
        default_name = "08Z.jsonl.gz"
        default_bytes = _SAMPLE_RAW_GZ

    day_dir.mkdir(parents=True, exist_ok=True)
    to_write = {default_name: default_bytes} if files is None else files
    for name, content in to_write.items():
        (day_dir / name).write_bytes(content)
    return day_dir


@pytest.mark.parametrize(
    ("utc_day", "expected"),
    [
        (date(2026, 1, 10), (date(2026, 1, 10), date(2026, 1, 11))),
        (date(2026, 3, 29), (date(2026, 3, 29), date(2026, 3, 30))),
        (date(2026, 7, 10), (date(2026, 7, 10), date(2026, 7, 11))),
        (date(2026, 10, 25), (date(2026, 10, 25), date(2026, 10, 26))),
    ],
)
def test_berlin_days_for_utc_day_across_dst(
    utc_day: date, expected: tuple[date, date]
) -> None:
    """Verify every UTC day touches both itself and the next Berlin calendar day.

    :param utc_day: UTC date under test
    :param expected: expected ``(first_berlin, last_berlin)`` tuple
    :return: ``None``
    """
    assert berlin_days_for_utc_day(utc_day) == expected


def test_cleanup_deletes_old_built_days_and_keeps_recent(tmp_path: Path) -> None:
    """Verify old built ``dyn``, ``stat``, and ``fetchlog`` days are deleted.

    :param tmp_path: temporary directory provided by pytest
    :return: ``None``
    """
    now = datetime(2026, 12, 15, 4, 0, 0, tzinfo=timezone.utc)
    _write_last_built_day(tmp_path, "2026-12-14\n")

    # Cutoff for 14 days is 2026-12-01: strictly older (<= 2026-11-30) is eligible.
    old_dyn = _make_raw_day(tmp_path, "dyn", "2026-11-30", offer_id="offer-a")
    boundary_dyn = _make_raw_day(tmp_path, "dyn", "2026-12-01", offer_id="offer-a")
    recent_dyn = _make_raw_day(tmp_path, "dyn", "2026-12-14", offer_id="offer-a")

    old_log = _make_raw_day(tmp_path, "fetchlog", "2026-11-29")
    boundary_log = _make_raw_day(tmp_path, "fetchlog", "2026-12-01")

    old_stat = _make_raw_day(tmp_path, "stat", "2026-11-20", offer_id="offer-a")
    recent_stat = _make_raw_day(tmp_path, "stat", "2026-12-10", offer_id="offer-a")

    result = cleanup_raw(tmp_path, retention_days=14, now=now)

    assert result.dry_run is False
    assert result.last_built_day == date(2026, 12, 14)
    assert result.cutoff_utc_day == date(2026, 12, 1)
    assert set(result.deleted) == {old_dyn, old_log, old_stat}
    assert result.kept == 4
    assert result.bytes_freed == 2 * len(_SAMPLE_RAW_GZ) + len(_SAMPLE_LOG_BYTES)

    assert not old_dyn.exists()
    assert not old_log.exists()
    assert not old_stat.exists()
    assert boundary_dyn.exists()
    assert recent_dyn.exists()
    assert boundary_log.exists()
    assert recent_stat.exists()


def test_cleanup_keeps_unbuilt_days_and_respects_berlin_overlap(
    tmp_path: Path,
) -> None:
    """Verify a UTC day is kept until the next Berlin day is also built.

    :param tmp_path: temporary directory provided by pytest
    :return: ``None``
    """
    now = datetime(2026, 12, 15, 4, 0, 0, tzinfo=timezone.utc)
    # 2026-11-10 is built, 2026-11-11 is not.
    _write_last_built_day(tmp_path, "2026-11-10")

    # UTC 2026-11-09 touches Berlin 2026-11-09 and 2026-11-10 -> fully built.
    built_utc = _make_raw_day(tmp_path, "dyn", "2026-11-09", offer_id="offer-a")
    # UTC 2026-11-10 touches Berlin 2026-11-10 and 2026-11-11 -> 11th unbuilt!
    overlap_utc = _make_raw_day(tmp_path, "dyn", "2026-11-10", offer_id="offer-a")
    unbuilt_utc = _make_raw_day(tmp_path, "dyn", "2026-11-11", offer_id="offer-a")

    result = cleanup_raw(tmp_path, retention_days=14, now=now)

    assert result.deleted == (built_utc,)
    assert result.kept == 2
    assert not built_utc.exists()
    assert overlap_utc.exists()
    assert unbuilt_utc.exists()


def test_cleanup_skips_everything_when_last_built_day_missing(tmp_path: Path) -> None:
    """Verify nothing is deleted if ``state/last_built_day`` does not exist.

    :param tmp_path: temporary directory provided by pytest
    :return: ``None``
    """
    now = datetime(2026, 12, 15, 4, 0, 0, tzinfo=timezone.utc)
    old_dyn = _make_raw_day(tmp_path, "dyn", "2026-10-01", offer_id="offer-a")

    result = cleanup_raw(tmp_path, retention_days=14, now=now)

    assert result.last_built_day is None
    assert result.deleted == ()
    assert result.kept == 1
    assert result.bytes_freed == 0
    assert old_dyn.exists()


@pytest.mark.parametrize(
    "content", ["", "   \n", "not-a-date", "2026-02-30", "20261130"]
)
def test_cleanup_skips_everything_when_last_built_day_malformed(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    content: str,
) -> None:
    """Verify malformed ``state/last_built_day`` logs a warning and deletes nothing.

    :param tmp_path: temporary directory provided by pytest
    :param caplog: pytest log capture fixture
    :param content: invalid marker content
    :return: ``None``
    """
    now = datetime(2026, 12, 15, 4, 0, 0, tzinfo=timezone.utc)
    _write_last_built_day(tmp_path, content)
    old_dyn = _make_raw_day(tmp_path, "dyn", "2026-10-01", offer_id="offer-a")

    with caplog.at_level(logging.WARNING, logger="etl.afir.retention"):
        result = cleanup_raw(tmp_path, retention_days=14, now=now)

    assert result.last_built_day is None
    assert result.deleted == ()
    assert old_dyn.exists()
    assert "skipping raw retention" in caplog.text


def test_cleanup_preserves_newest_static_package_per_offer(tmp_path: Path) -> None:
    """Verify each offer keeps its newest static partition even when old.

    :param tmp_path: temporary directory provided by pytest
    :return: ``None``
    """
    now = datetime(2026, 12, 15, 4, 0, 0, tzinfo=timezone.utc)
    _write_last_built_day(tmp_path, "2026-12-14")

    # Offer A: two old static days -> older deleted, newest kept.
    stat_a_old = _make_raw_day(tmp_path, "stat", "2026-10-01", offer_id="offer-a")
    stat_a_newest = _make_raw_day(tmp_path, "stat", "2026-10-15", offer_id="offer-a")

    # Offer B: single very old static day + newer empty directory -> file day kept,
    # empty newer directory deleted.
    stat_b_only = _make_raw_day(tmp_path, "stat", "2026-09-01", offer_id="offer-b")
    stat_b_empty = _make_raw_day(
        tmp_path, "stat", "2026-10-20", offer_id="offer-b", files={}
    )

    result = cleanup_raw(tmp_path, retention_days=14, now=now)

    assert set(result.deleted) == {stat_a_old, stat_b_empty}
    assert result.kept == 2
    assert not stat_a_old.exists()
    assert stat_a_newest.exists()
    assert stat_b_only.exists()
    assert not stat_b_empty.exists()


def test_cleanup_preserves_latest_built_static_when_newer_static_is_unbuilt(
    tmp_path: Path,
) -> None:
    """Verify an unbuilt newer static day keeps the latest built static day intact.

    :param tmp_path: temporary directory provided by pytest
    :return: ``None``
    """
    now = datetime(2026, 12, 15, 4, 0, 0, tzinfo=timezone.utc)
    _write_last_built_day(tmp_path, "2026-11-10")

    stat_built = _make_raw_day(tmp_path, "stat", "2026-11-01", offer_id="offer-a")
    stat_unbuilt = _make_raw_day(tmp_path, "stat", "2026-11-25", offer_id="offer-a")

    result = cleanup_raw(tmp_path, retention_days=14, now=now)

    assert result.deleted == ()
    assert result.kept == 2
    assert stat_built.exists()
    assert stat_unbuilt.exists()


def test_cleanup_skips_corrupt_or_empty_static_file_when_protecting_baseline(
    tmp_path: Path,
) -> None:
    """Verify empty or corrupt static files do not displace an older valid snapshot.

    :param tmp_path: temporary directory provided by pytest
    :return: ``None``
    """
    now = datetime(2026, 12, 15, 4, 0, 0, tzinfo=timezone.utc)
    _write_last_built_day(tmp_path, "2026-12-14")

    stat_valid = _make_raw_day(tmp_path, "stat", "2026-10-01", offer_id="offer-a")
    stat_zero = _make_raw_day(
        tmp_path, "stat", "2026-10-02", offer_id="offer-a", files={"08Z.jsonl.gz": b""}
    )
    stat_corrupt = _make_raw_day(
        tmp_path,
        "stat",
        "2026-10-03",
        offer_id="offer-a",
        files={"08Z.jsonl.gz": b"\x1f\x8btruncated"},
    )
    stat_empty_body = _make_raw_day(
        tmp_path,
        "stat",
        "2026-10-04",
        offer_id="offer-a",
        files={"08Z.jsonl.gz": gzip.compress(b'{"body": ""}\n', mtime=0)},
    )

    result = cleanup_raw(tmp_path, retention_days=14, now=now)

    assert set(result.deleted) == {stat_zero, stat_corrupt, stat_empty_body}
    assert result.kept == 1
    assert stat_valid.exists()
    assert not stat_zero.exists()
    assert not stat_corrupt.exists()
    assert not stat_empty_body.exists()


def test_dry_run_reports_deletions_without_removing_files(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify ``dry_run=True`` leaves all files untouched and reports them.

    :param tmp_path: temporary directory provided by pytest
    :param caplog: pytest log capture fixture
    :return: ``None``
    """
    now = datetime(2026, 12, 15, 4, 0, 0, tzinfo=timezone.utc)
    _write_last_built_day(tmp_path, "2026-12-14")

    old_dyn = _make_raw_day(
        tmp_path,
        "dyn",
        "2026-11-10",
        offer_id="offer-a",
        files={"00Z.jsonl.gz": b"12345", "01Z.jsonl.gz": b"67890"},
    )
    old_log = _make_raw_day(
        tmp_path, "fetchlog", "2026-11-10", files={"00Z.jsonl": b"abc"}
    )

    with caplog.at_level(logging.INFO, logger="etl.afir.retention"):
        result = cleanup_raw(tmp_path, retention_days=14, dry_run=True, now=now)

    assert result.dry_run is True
    assert set(result.deleted) == {old_dyn, old_log}
    assert result.bytes_freed == 13
    assert old_dyn.exists()
    assert (old_dyn / "00Z.jsonl.gz").exists()
    assert old_log.exists()
    assert "Dry run: would delete" in caplog.text


def test_cleanup_never_touches_curated_serving_state_or_non_date_dirs(
    tmp_path: Path,
) -> None:
    """Verify ``curated/``, ``serving/``, ``state/`` and stray dirs stay intact.

    :param tmp_path: temporary directory provided by pytest
    :return: ``None``
    """
    now = datetime(2026, 12, 15, 4, 0, 0, tzinfo=timezone.utc)
    _write_last_built_day(tmp_path, "2026-12-14")

    curated_dir = tmp_path / "curated" / "afir_daily" / "date=2020-01-01"
    serving_dir = tmp_path / "serving" / "date=2020-01-01"
    state_dir = tmp_path / "state" / "afir_state" / "date=2020-01-01"
    for protected in (curated_dir, serving_dir, state_dir):
        protected.mkdir(parents=True)
        (protected / "data.parquet").write_bytes(b"keep")

    stray_dir = tmp_path / "raw" / "afir" / "dyn" / "offer_id=a" / "date=not-a-date"
    invalid_cal = tmp_path / "raw" / "afir" / "fetchlog" / "date=2026-02-30"
    stray_dir.mkdir(parents=True)
    invalid_cal.mkdir(parents=True)

    result = cleanup_raw(tmp_path, retention_days=14, now=now)

    assert result.deleted == ()
    assert curated_dir.exists()
    assert serving_dir.exists()
    assert state_dir.exists()
    assert stray_dir.exists()
    assert invalid_cal.exists()


def test_cleanup_handles_empty_data_dir_and_rejects_naive_now(tmp_path: Path) -> None:
    """Verify missing ``raw/afir`` succeeds and naive ``now`` raises ``ValueError``.

    :param tmp_path: temporary directory provided by pytest
    :return: ``None``
    """
    _write_last_built_day(tmp_path, "2026-12-14")
    result = cleanup_raw(
        tmp_path,
        retention_days=14,
        now=datetime(2026, 12, 15, 4, 0, 0, tzinfo=timezone.utc),
    )
    assert result.deleted == ()
    assert result.kept == 0

    with pytest.raises(ValueError, match="no time zone"):
        cleanup_raw(tmp_path, now=datetime(2026, 12, 15, 4, 0, 0))


@pytest.mark.parametrize("value", ["0", "-5", "abc", "1.5"])
def test_resolve_retention_days_rejects_invalid_env(value: str) -> None:
    """Verify invalid ``AFIR_RAW_RETENTION_DAYS`` values raise ``ConfigError``.

    :param value: invalid environment variable string
    :return: ``None``
    """
    with pytest.raises(ConfigError, match="AFIR_RAW_RETENTION_DAYS"):
        resolve_retention_days({"AFIR_RAW_RETENTION_DAYS": value})


def test_resolve_retention_days_defaults_and_bool_rejected() -> None:
    """Verify default value is 14 and booleans are rejected as overrides.

    :return: ``None``
    """
    assert resolve_retention_days({}) == 14
    assert resolve_retention_days({"AFIR_RAW_RETENTION_DAYS": "  "}) == 14
    assert resolve_retention_days({"AFIR_RAW_RETENTION_DAYS": "7"}) == 7
    with pytest.raises(ConfigError, match="AFIR_RAW_RETENTION_DAYS"):
        resolve_retention_days(retention_days=True)


def test_read_last_built_day_handles_directory_path(tmp_path: Path) -> None:
    """Verify an unreadable ``state/last_built_day`` directory fails closed.

    :param tmp_path: temporary directory provided by pytest
    :return: ``None``
    """
    (tmp_path / LAST_BUILT_DAY_FILE).mkdir(parents=True)
    assert read_last_built_day(tmp_path) is None


def test_read_last_built_day_handles_invalid_utf8(tmp_path: Path) -> None:
    """Verify non-UTF-8 bytes in ``state/last_built_day`` fail closed.

    :param tmp_path: temporary directory provided by pytest
    :return: ``None``
    """
    marker = tmp_path / LAST_BUILT_DAY_FILE
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_bytes(b"\xff\xfe")
    old_dyn = _make_raw_day(tmp_path, "dyn", "2026-10-01", offer_id="offer-a")

    assert read_last_built_day(tmp_path) is None
    result = cleanup_raw(
        tmp_path,
        retention_days=14,
        now=datetime(2026, 12, 15, 4, 0, 0, tzinfo=timezone.utc),
    )
    assert result.deleted == ()
    assert old_dyn.exists()


def test_cli_dry_run_and_invalid_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify CLI ``--dry-run`` exits 0 without deleting and invalid env exits 2.

    :param tmp_path: temporary directory provided by pytest
    :param monkeypatch: pytest monkeypatch fixture
    :return: ``None``
    """
    _write_last_built_day(tmp_path, "2026-12-14")
    old_dyn = _make_raw_day(tmp_path, "dyn", "2026-11-01", offer_id="offer-a")
    now = datetime(2026, 12, 15, 4, 0, 0, tzinfo=timezone.utc)

    monkeypatch.setenv("AFIR_RAW_RETENTION_DAYS", "14")
    exit_code = main(["--dry-run", "--data-dir", str(tmp_path)], now=now)
    assert exit_code == 0
    assert old_dyn.exists()

    exit_code = main(["--data-dir", str(tmp_path)], now=now)
    assert exit_code == 0
    assert not old_dyn.exists()

    monkeypatch.setenv("AFIR_RAW_RETENTION_DAYS", "0")
    assert main(["--data-dir", str(tmp_path)], now=now) == 2


def _make_event_files(data_dir: Path, day: date) -> tuple[Path, Path]:
    """Write synthetic event files in both supported layouts.

    :param data_dir: temporary pipeline directory
    :param day: Berlin day represented by both files
    :return: files in the date and month partitions
    """
    root = data_dir / "curated" / "afir_events"
    month = root / f"year={day:%Y}" / f"month={day:%m}"
    paths = (
        root / f"date={day.isoformat()}" / "events.parquet",
        month / f"events_{day.isoformat()}.parquet",
    )
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"synthetic events")
    return paths


@pytest.mark.parametrize("setting", [None, "", "  "])
def test_event_retention_is_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setting: str | None
) -> None:
    """Unset or blank settings keep events even for an old day with daily output."""
    if setting is None:
        monkeypatch.delenv("AFIR_EVENTS_RETENTION_DAYS", raising=False)
    else:
        monkeypatch.setenv("AFIR_EVENTS_RETENTION_DAYS", setting)
    day = date(2026, 11, 1)
    write_daily(DAILY_SCHEMA.empty_table().to_pandas(), tmp_path, day)
    event_files = _make_event_files(tmp_path, day)

    cleanup_events(tmp_path, date(2026, 12, 4))

    assert all(path.is_file() for path in event_files)


def test_event_retention_deletes_only_expired_days_with_daily_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both layouts require an expired date and a matching daily Parquet file."""
    monkeypatch.setenv("AFIR_EVENTS_RETENTION_DAYS", "7")
    old = date(2026, 11, 26)
    boundary = date(2026, 11, 27)
    unbuilt = date(2026, 11, 25)
    daily = DAILY_SCHEMA.empty_table().to_pandas()
    old_daily = write_daily(daily, tmp_path, old)
    boundary_daily = write_daily(daily, tmp_path, boundary)
    (old_daily.parent.parent / f"date={unbuilt}").mkdir()
    old_partition_file, old_month_file = _make_event_files(tmp_path, old)
    boundary_files = _make_event_files(tmp_path, boundary)
    unbuilt_files = _make_event_files(tmp_path, unbuilt)
    serving_file = tmp_path / "serving" / "afir_kreis_day.parquet"
    serving_file.parent.mkdir()
    serving_file.write_bytes(b"keep")

    cleanup_events(tmp_path, date(2026, 12, 4))
    cleanup_events(tmp_path, date(2026, 12, 4))

    assert not old_partition_file.parent.exists()
    assert not old_month_file.exists()
    assert all(path.is_file() for path in (*boundary_files, *unbuilt_files))
    assert old_daily.is_file()
    assert boundary_daily.is_file()
    assert serving_file.read_bytes() == b"keep"


@pytest.mark.parametrize(
    ("linked_path", "month_layout"),
    [
        ("curated", False),
        ("curated/afir_daily/date=2026-11-26/daily.parquet", False),
        ("curated/afir_events", False),
        ("curated/afir_events/date=2026-11-26", False),
        ("curated/afir_events/year=2026", True),
        ("curated/afir_events/year=2026/month=11", True),
        ("curated/afir_events/year=2026/month=11/events_2026-11-26.parquet", True),
    ],
)
def test_event_retention_skips_symlinks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    linked_path: str,
    month_layout: bool,
) -> None:
    """Leave linked paths intact and require a regular file as proof of daily output."""
    monkeypatch.setenv("AFIR_EVENTS_RETENTION_DAYS", "7")
    day = date(2026, 11, 26)
    write_daily(DAILY_SCHEMA.empty_table().to_pandas(), tmp_path, day)
    date_file, month_file = _make_event_files(tmp_path, day)
    event_file = month_file if month_layout else date_file
    original = tmp_path / linked_path
    moved = original.rename(tmp_path / "outside-curated")
    original.symlink_to(moved, target_is_directory=moved.is_dir())

    cleanup_events(tmp_path, date(2026, 12, 4))

    assert original.is_symlink()
    assert event_file.read_bytes() == b"synthetic events"


def test_module_entrypoint_dry_run_subprocess(tmp_path: Path) -> None:
    """Verify ``python -m etl.afir.retention --dry-run`` works as a module CLI.

    :param tmp_path: temporary directory provided by pytest
    :return: ``None``
    """
    _write_last_built_day(tmp_path, "2020-01-10")
    old_dyn = _make_raw_day(tmp_path, "dyn", "2020-01-01", offer_id="offer-a")

    env = dict(os.environ)
    env["AFIR_DATA_DIR"] = str(tmp_path)
    env["AFIR_RAW_RETENTION_DAYS"] = "14"

    proc = subprocess.run(
        [sys.executable, "-m", "etl.afir.retention", "--dry-run"],
        capture_output=True,
        text=True,
        check=False,
        cwd=REPO_ROOT,
        env=env,
    )

    assert proc.returncode == 0
    assert "Dry run: would delete" in proc.stderr
    assert old_dyn.exists()
