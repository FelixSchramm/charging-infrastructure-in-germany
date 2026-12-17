"""Tests for the daily AFIR processing service (etl/afir/daily_runner.py)."""

from __future__ import annotations

import logging
import shutil
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from etl.afir import daily_runner
from etl.afir.collector.config import ConfigError
from etl.afir.collector.main import BYTES_PER_GB
from etl.afir.daily_runner import (
    _seconds_until_next_run,
    main,
    run_loop,
    run_once,
)
from etl.afir.retention import BERLIN_TZ, LAST_BUILT_DAY_FILE, read_last_built_day

TODAY = datetime(2026, 12, 2, 3, 30, tzinfo=BERLIN_TZ)
YESTERDAY = date(2026, 12, 1)
HOUR = 3600


def _write_marker(data_dir: Path, day: date | str) -> None:
    """Write ``state/last_built_day`` like ``build_day`` does.

    :param data_dir: pipeline data directory
    :param day: marker content
    """
    marker = data_dir / LAST_BUILT_DAY_FILE
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(f"{day}\n", encoding="utf-8")


class Recorder:
    """Fake ``build_day``, ``publish_serving`` and ``cleanup_raw`` in one place."""

    def __init__(self, data_dir: Path) -> None:
        """Create a recorder that advances the marker like the real builder.

        :param data_dir: pipeline data directory holding the marker
        """
        self.data_dir = data_dir
        self.built: list[date] = []
        self.publishes: list[Path] = []
        self.cleanups: list[Path] = []
        self.fail_on: date | None = None
        self.publish_error: Exception | None = None
        self.curated: list[Path] = []
        self.curated_error: Exception | None = None
        self.cleanup_error: Exception | None = None

    def build(self, day: date, data_dir: Path) -> None:
        """Record a build and advance the marker, or fail on ``fail_on``.

        :param day: Berlin day to build
        :param data_dir: pipeline data directory
        :raises RuntimeError: if ``day`` equals ``fail_on``
        """
        assert data_dir == self.data_dir
        if day == self.fail_on:
            raise RuntimeError("boom")
        self.built.append(day)
        _write_marker(self.data_dir, day)

    def publish(self, serving_dir: Path) -> list[str]:
        """Record an upload or raise the configured error.

        :param serving_dir: serving directory passed by the runner
        :return: fake list of uploaded keys
        """
        self.publishes.append(serving_dir)
        if self.publish_error is not None:
            raise self.publish_error
        return ["afir/afir_kreis_day.parquet"]

    def publish_curated(self, data_dir: Path) -> list[str]:
        """Record a curated upload or raise the configured error.

        :param data_dir: pipeline data directory passed by the runner
        :return: fake list of uploaded keys
        """
        self.curated.append(data_dir)
        if self.curated_error is not None:
            raise self.curated_error
        return ["afir/afir_sites.parquet"]

    def cleanup(self, data_dir: Path) -> None:
        """Record a retention run or raise the configured error.

        :param data_dir: pipeline data directory
        """
        self.cleanups.append(data_dir)
        if self.cleanup_error is not None:
            raise self.cleanup_error

    def run(self, now: datetime = TODAY) -> list[date]:
        """Call :func:`run_once` with the fakes.

        :param now: current time handed to the runner
        :return: days built in this run
        """
        return run_once(
            self.data_dir,
            now,
            build_fn=self.build,
            publish_fn=self.publish,
            publish_curated_fn=self.publish_curated,
            cleanup_fn=self.cleanup,
        )


@pytest.fixture
def rec(tmp_path: Path) -> Recorder:
    """Return a recorder bound to an empty data directory.

    :param tmp_path: pytest temporary directory
    :return: fresh :class:`Recorder`
    """
    return Recorder(tmp_path)


@pytest.fixture(autouse=True)
def mock_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use the default storage settings and a fixed disk capacity in runner tests.

    :param monkeypatch: fixture for temporary environment and disk-usage changes
    """
    monkeypatch.delenv("AFIR_MIN_FREE_GB", raising=False)
    monkeypatch.delenv("AFIR_DAILY_MIN_FREE_GB", raising=False)
    monkeypatch.delenv("AFIR_EVENTS_RETENTION_DAYS", raising=False)
    monkeypatch.setattr(
        shutil, "disk_usage", lambda _path: SimpleNamespace(free=50 * BYTES_PER_GB)
    )


def test_nothing_to_do_still_publishes_and_cleans_up(rec: Recorder) -> None:
    """An up-to-date marker builds nothing but still uploads and cleans up once."""
    _write_marker(rec.data_dir, YESTERDAY)

    assert rec.run() == []

    assert rec.built == []
    assert rec.publishes == [rec.data_dir / "serving"]
    assert rec.cleanups == [rec.data_dir]


def test_one_missing_day_is_built(rec: Recorder) -> None:
    """One missing day is built, uploaded once and advances the marker."""
    _write_marker(rec.data_dir, YESTERDAY - timedelta(days=1))

    assert rec.run() == [YESTERDAY]

    assert len(rec.publishes) == 1
    assert read_last_built_day(rec.data_dir) == YESTERDAY


def test_three_missing_days_are_built_in_order_with_one_upload(rec: Recorder) -> None:
    """Three missing days are built oldest first with a single upload."""
    _write_marker(rec.data_dir, YESTERDAY - timedelta(days=3))

    built = rec.run()

    assert built == [YESTERDAY - timedelta(days=n) for n in (2, 1, 0)]
    assert rec.built == built
    assert len(rec.publishes) == 1
    assert len(rec.cleanups) == 1


@pytest.mark.parametrize(("setting", "threshold"), [(None, 5), ("2.5", 2.5)])
def test_disk_check_pauses_catch_up_and_retries(
    rec: Recorder,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    setting: str | None,
    threshold: float,
) -> None:
    """Each day checks free space, and the next run retries the deferred day."""
    if setting is not None:
        monkeypatch.setenv("AFIR_DAILY_MIN_FREE_GB", setting)
    # The collector threshold must not affect the daily runner.
    monkeypatch.setenv("AFIR_MIN_FREE_GB", "20")
    first = YESTERDAY - timedelta(days=2)
    _write_marker(rec.data_dir, first - timedelta(days=1))
    disk_usage = Mock(
        side_effect=[
            SimpleNamespace(free=int(free_gib * BYTES_PER_GB))
            for free_gib in (threshold, threshold - 1, threshold, threshold)
        ]
    )
    monkeypatch.setattr(shutil, "disk_usage", disk_usage)

    assert rec.run() == [first]
    assert disk_usage.call_args_list == [call(rec.data_dir), call(rec.data_dir)]
    assert read_last_built_day(rec.data_dir) == first
    assert rec.publishes == [rec.data_dir / "serving"]
    assert rec.cleanups == [rec.data_dir]
    assert "Low disk space" in caplog.text
    assert "below AFIR_DAILY_MIN_FREE_GB" in caplog.text
    assert f"deferring build of {first + timedelta(days=1)}" in caplog.text

    assert rec.run() == [first + timedelta(days=1), YESTERDAY]
    assert read_last_built_day(rec.data_dir) == YESTERDAY


def test_disk_check_failure_runs_upload_and_both_retention_steps(
    rec: Recorder, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An unreadable filesystem defers the first build and still runs cleanup."""
    marker = YESTERDAY - timedelta(days=1)
    _write_marker(rec.data_dir, marker)
    monkeypatch.setattr(shutil, "disk_usage", Mock(side_effect=OSError("stale mount")))
    events_cleanup = Mock()
    monkeypatch.setattr(daily_runner, "cleanup_events", events_cleanup)

    assert rec.run() == []
    assert rec.built == []
    assert read_last_built_day(rec.data_dir) == marker
    assert rec.publishes == [rec.data_dir / "serving"]
    assert rec.cleanups == [rec.data_dir]
    events_cleanup.assert_called_once_with(rec.data_dir, TODAY.date())
    assert "Disk space check failed" in caplog.text
    assert f"deferring build of {YESTERDAY}" in caplog.text


def test_failed_day_stops_catch_up_and_is_retried(
    rec: Recorder, caplog: pytest.LogCaptureFixture
) -> None:
    """A failing day stops the catch-up and is the first day of the next run."""
    first = YESTERDAY - timedelta(days=2)
    _write_marker(rec.data_dir, first - timedelta(days=1))
    rec.fail_on = first + timedelta(days=1)

    with caplog.at_level(logging.ERROR):
        built = rec.run()

    assert built == [first]
    assert read_last_built_day(rec.data_dir) == first
    assert "Build of 2026-11-30 failed" in caplog.text
    # The day after the failing one is not attempted, so nothing is skipped.
    assert rec.built == [first]
    assert len(rec.publishes) == 1
    assert len(rec.cleanups) == 1

    rec.fail_on = None
    assert rec.run() == [first + timedelta(days=1), YESTERDAY]


@pytest.mark.parametrize(
    "error",
    [
        ValueError("leer"),
        ConfigError("Missing R2 variables: AFIR_R2_ENDPOINT"),
        FileNotFoundError("afir_kreis_day.parquet"),
    ],
    ids=lambda error: type(error).__name__,
)
def test_failed_upload_does_not_stop_the_run_and_is_retried(
    rec: Recorder, caplog: pytest.LogCaptureFixture, error: Exception
) -> None:
    """An upload error is logged, keeps the marker and is retried next run."""
    _write_marker(rec.data_dir, YESTERDAY - timedelta(days=1))
    rec.publish_error = error

    with caplog.at_level(logging.ERROR):
        built = rec.run()

    assert built == [YESTERDAY]
    assert read_last_built_day(rec.data_dir) == YESTERDAY
    assert f"{type(error).__name__}: {error}" in caplog.text
    assert len(rec.cleanups) == 1

    # The next day builds the new day and tries the upload again.
    rec.publish_error = None
    assert rec.run(TODAY + timedelta(days=1)) == [date(2026, 12, 2)]
    assert len(rec.publishes) == 2


def test_failed_retention_is_logged_and_does_not_raise(
    rec: Recorder, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both retention steps run and report failures independently."""
    _write_marker(rec.data_dir, YESTERDAY)
    rec.cleanup_error = OSError("disk")
    monkeypatch.setattr(
        daily_runner, "cleanup_events", Mock(side_effect=OSError("events"))
    )

    with caplog.at_level(logging.ERROR):
        assert rec.run() == []

    assert "Raw retention failed: OSError: disk" in caplog.text
    assert "Event retention failed: OSError: events" in caplog.text


def test_first_start_without_marker_builds_only_yesterday(rec: Recorder) -> None:
    """Without a marker only yesterday is built."""
    assert rec.run() == [YESTERDAY]


@pytest.mark.parametrize("content", ["", "not-a-date", "2026-13-40"])
def test_unreadable_marker_builds_nothing(
    rec: Recorder, caplog: pytest.LogCaptureFixture, content: str
) -> None:
    """A marker that exists but cannot be parsed builds nothing."""
    _write_marker(rec.data_dir, content)

    with caplog.at_level(logging.ERROR):
        assert rec.run() == []

    assert "Cannot read" in caplog.text
    assert rec.built == []
    assert len(rec.publishes) == 1


def test_marker_ahead_of_yesterday_builds_nothing(rec: Recorder) -> None:
    """A marker newer than yesterday leaves nothing to build."""
    _write_marker(rec.data_dir, TODAY.date() + timedelta(days=5))

    assert rec.run() == []


def test_yesterday_is_taken_in_berlin_time(rec: Recorder) -> None:
    """Yesterday is derived from the Berlin date, not the UTC date."""
    # 23:30 UTC on 1 December is already 00:30 on 2 December in Berlin.
    now = datetime(2026, 12, 1, 23, 30, tzinfo=timezone.utc)
    _write_marker(rec.data_dir, date(2026, 11, 29))

    assert rec.run(now) == [date(2026, 11, 30), YESTERDAY]


def test_curated_upload_runs_after_serving_and_survives_errors(
    rec: Recorder, caplog: pytest.LogCaptureFixture
) -> None:
    """The curated upload gets the data dir, runs even if serving failed,
    and its own failure neither stops retention nor the service."""
    _write_marker(rec.data_dir, YESTERDAY)
    rec.publish_error = ValueError("serving shrunk")
    rec.curated_error = ValueError("daily shrunk")

    with caplog.at_level(logging.ERROR):
        assert rec.run() == []

    assert rec.curated == [rec.data_dir]
    assert rec.cleanups == [rec.data_dir]
    assert "Curated upload failed, retrying at the next run" in caplog.text

    rec.curated_error = None
    rec.run()
    assert rec.curated == [rec.data_dir, rec.data_dir]


def test_default_publish_and_cleanup_run_without_r2_and_raw_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real upload and retention are no-ops without R2 and raw data."""
    monkeypatch.delenv("AFIR_R2_BUCKET", raising=False)
    _write_marker(tmp_path, YESTERDAY)

    assert run_once(tmp_path, TODAY) == []


@pytest.mark.parametrize(
    ("current", "expected_hours"),
    [
        (datetime(2026, 12, 2, 0, 0, tzinfo=BERLIN_TZ), 3.5),
        (datetime(2026, 12, 2, 3, 29, 59, tzinfo=BERLIN_TZ), 1 / HOUR),
        (datetime(2026, 12, 2, 3, 30, tzinfo=BERLIN_TZ), 24),
        (datetime(2026, 12, 2, 12, 0, tzinfo=BERLIN_TZ), 15.5),
        # UTC input gives the same answer as the Berlin wall clock.
        (datetime(2026, 12, 2, 2, 30, tzinfo=timezone.utc), 24),
        # Clocks go forward on 2026-03-29, so the day is 23 hours long.
        (datetime(2026, 3, 28, 3, 30, tzinfo=BERLIN_TZ), 23),
        (datetime(2026, 3, 29, 1, 0, tzinfo=BERLIN_TZ), 1.5),
        (datetime(2026, 3, 29, 3, 30, tzinfo=BERLIN_TZ), 24),
        # Clocks go back on 2026-10-25, so the day is 25 hours long.
        (datetime(2026, 10, 24, 3, 30, tzinfo=BERLIN_TZ), 25),
        (datetime(2026, 10, 25, 3, 30, tzinfo=BERLIN_TZ), 24),
    ],
)
def test_seconds_until_next_run(current: datetime, expected_hours: float) -> None:
    """The wait until 03:30 Berlin is computed in UTC, incl. DST days."""
    assert _seconds_until_next_run(current) == pytest.approx(expected_hours * HOUR)


def _loop_with_fake_clock(
    start: datetime, runs: int
) -> tuple[list[datetime], list[float]]:
    """Drive :func:`run_loop` on a fake clock that jumps by every requested wait.

    :param start: first value of the clock
    :param runs: number of runs after which the shutdown signal is set
    :return: clock values at each run and the delays the loop asked for
    """
    clock = [start.astimezone(timezone.utc)]
    stop = threading.Event()
    run_times: list[datetime] = []
    delays: list[float] = []

    def run_fn(_data_dir: Path | str, current: datetime) -> None:
        run_times.append(current)
        if len(run_times) == runs:
            stop.set()

    def wait(delay: float) -> bool:
        delays.append(delay)
        clock[0] += timedelta(seconds=delay)
        return stop.is_set()

    run_loop(
        "data",
        now=lambda: clock[0],
        wait=wait,
        stop_event=stop,
        run_fn=run_fn,
    )
    return run_times, delays


def test_loop_runs_at_start_then_at_0330_across_dst_switch() -> None:
    """The loop runs at start and then at 03:30 across the spring switch."""
    start = datetime(2026, 3, 28, 12, 0, tzinfo=BERLIN_TZ)

    run_times, delays = _loop_with_fake_clock(start, runs=3)

    local = [moment.astimezone(BERLIN_TZ) for moment in run_times]
    assert [moment.isoformat() for moment in local] == [
        "2026-03-28T12:00:00+01:00",
        "2026-03-29T03:30:00+02:00",
        "2026-03-30T03:30:00+02:00",
    ]
    # 12:00 CET to 03:30 CEST is 14.5 hours of real time, not 15.5.
    assert delays == [14.5 * HOUR, 24 * HOUR]


def test_loop_stops_after_a_shutdown_signal_during_the_run() -> None:
    """A shutdown signal during a run ends the loop without waiting."""
    run_times, delays = _loop_with_fake_clock(TODAY, runs=1)

    assert len(run_times) == 1
    assert delays == []


def test_loop_uses_stop_event_wait_by_default() -> None:
    """Without ``wait`` the loop sleeps on the stop event."""
    stop = threading.Event()
    calls: list[datetime] = []

    def run_fn(_data_dir: Path | str, current: datetime) -> None:
        calls.append(current)
        stop.set()

    run_loop("data", stop_event=stop, run_fn=run_fn)

    assert len(calls) == 1


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("AFIR_RAW_RETENTION_DAYS", "0"),
        ("AFIR_EVENTS_RETENTION_DAYS", "0"),
        ("AFIR_EVENTS_RETENTION_DAYS", "-3"),
        ("AFIR_EVENTS_RETENTION_DAYS", "1.5"),
        ("AFIR_MIN_FREE_GB", "nan"),
        ("AFIR_DAILY_MIN_FREE_GB", "0"),
        ("AFIR_DAILY_MIN_FREE_GB", "-1"),
        ("AFIR_DAILY_MIN_FREE_GB", "abc"),
        ("AFIR_DAILY_MIN_FREE_GB", "inf"),
    ],
)
def test_main_rejects_invalid_storage_settings(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    variable: str,
    value: str,
) -> None:
    """``main`` exits with 2 for invalid storage settings."""
    monkeypatch.setenv(variable, value)

    with caplog.at_level(logging.ERROR):
        assert main(["--data-dir", str(tmp_path)]) == 2

    assert variable in caplog.text


@pytest.mark.parametrize("shapefile_type", ["file", "missing", "directory"])
def test_main_checks_district_shapefile_and_runs_loop(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    shapefile_type: str,
) -> None:
    """Only a failed shapefile check warns, and the runner still enters the loop."""
    shapefile = tmp_path / "VG250_KRS.shp"
    if shapefile_type == "file":
        for suffix in (".shp", ".shx", ".dbf", ".prj", ".cpg"):
            shapefile.with_suffix(suffix).write_bytes(b"shapefile fixture")
    elif shapefile_type == "directory":
        shapefile.mkdir()
    monkeypatch.setattr(daily_runner.bnetza_update, "SHAPEFILE", shapefile)

    seen: list[Path] = []
    monkeypatch.delenv("AFIR_RAW_RETENTION_DAYS", raising=False)
    monkeypatch.setenv("AFIR_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(
        daily_runner, "run_loop", lambda data_dir, **_kwargs: seen.append(data_dir)
    )

    with caplog.at_level(logging.WARNING):
        assert main([]) == 0

    assert seen == [tmp_path]
    warning = f"Cannot read district shapefile {shapefile}"
    warned = any(
        level == logging.WARNING and warning in message
        for _, level, message in caplog.record_tuples
    )
    assert warned == (shapefile_type != "file")


@pytest.mark.parametrize(
    ("collector", "daily", "warns"),
    [
        (None, None, False),
        ("20", "5", False),
        ("20", "20", True),
        ("10", "12.5", True),
        (None, "10", True),
    ],
)
def test_main_warns_when_daily_threshold_is_not_below_collector(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    collector: str | None,
    daily: str | None,
    warns: bool,
) -> None:
    """A daily threshold at or above the collector threshold warns but still runs."""
    for variable, value in (
        ("AFIR_MIN_FREE_GB", collector),
        ("AFIR_DAILY_MIN_FREE_GB", daily),
    ):
        if value is not None:
            monkeypatch.setenv(variable, value)
    monkeypatch.delenv("AFIR_RAW_RETENTION_DAYS", raising=False)
    seen: list[Path] = []
    monkeypatch.setattr(
        daily_runner, "run_loop", lambda data_dir, **_kwargs: seen.append(data_dir)
    )

    with caplog.at_level(logging.WARNING):
        assert main(["--data-dir", str(tmp_path)]) == 0

    assert seen == [tmp_path]
    warned = any(
        level == logging.WARNING and "AFIR_DAILY_MIN_FREE_GB" in message
        for _, level, message in caplog.record_tuples
    )
    assert warned == warns
