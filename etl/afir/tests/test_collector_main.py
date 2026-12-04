"""Tests for the AFIR collector CLI and polling loop."""

from __future__ import annotations

import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from etl.afir.collector.client import Cursor, FetchResult
from etl.afir.collector.config import DEFAULT_DATA_DIR, CollectorConfig, Subscription
from etl.afir.collector.fetchlog import FETCHLOG_DIR, iter_fetchlog
from etl.afir.collector.main import (
    BYTES_PER_GB,
    _seconds_until_next_tick,
    drain_subscription,
    main,
    resolve_data_dir,
    run_loop,
)
from etl.afir.collector.raw import RAW_DIR, iter_raw
from etl.afir.collector.state import CURSOR_FILE, load_cursor, save_cursor

# ``python -m etl...`` resolves the package from the working directory.
REPO_ROOT = Path(__file__).resolve().parents[3]

_DiskUsage = namedtuple("usage", ["total", "used", "free"])


@pytest.fixture(autouse=True)
def _ample_disk_space(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mock plenty of free disk space so tests do not depend on host ``/tmp`` size.

    :param monkeypatch: pytest monkeypatch fixture
    :return: ``None``
    """
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda _path: _DiskUsage(
            total=100 * BYTES_PER_GB,
            used=50 * BYTES_PER_GB,
            free=50 * BYTES_PER_GB,
        ),
    )


class FakeClock:
    """Thread-safe deterministic UTC clock for offline loop tests.

    :param start: initial timezone-aware UTC timestamp
    """

    def __init__(self, start: datetime) -> None:
        self._now = start
        self._lock = threading.Lock()

    def __call__(self) -> datetime:
        """Return the current fake UTC timestamp.

        :return: timezone-aware UTC timestamp
        """
        with self._lock:
            return self._now

    def advance(self, seconds: float) -> datetime:
        """Move the fake clock forward by ``seconds``.

        :param seconds: elapsed seconds to add
        :return: updated timestamp
        """
        with self._lock:
            self._now += timedelta(seconds=seconds)
            return self._now


def _make_config(
    tmp_path: Path,
    *,
    poll_seconds: int = 30,
    max_packages_per_drain: int = 500,
    cursor_max_age_min: int = 60,
    min_free_gb: float = 10.0,
    subscriptions_file: Path | None = None,
) -> CollectorConfig:
    """Build a :class:`CollectorConfig` rooted in ``tmp_path``.

    :param tmp_path: temporary directory provided by pytest
    :param poll_seconds: poll interval in seconds
    :param max_packages_per_drain: drain cap per subscription and cycle
    :param cursor_max_age_min: stale cursor age threshold in minutes
    :param min_free_gb: minimum free disk space threshold in GiB
    :param subscriptions_file: optional path to subscriptions JSON
    :return: configured :class:`CollectorConfig`
    """
    return CollectorConfig(
        data_dir=tmp_path,
        subscriptions_file=subscriptions_file or (tmp_path / "subscriptions.json"),
        cert_file=tmp_path / "client.crt.pem",
        key_file=tmp_path / "client.key.pem",
        base_url="http://127.0.0.1:9/datexv3",
        poll_seconds=poll_seconds,
        max_packages_per_drain=max_packages_per_drain,
        cursor_max_age_min=cursor_max_age_min,
        min_free_gb=min_free_gb,
    )


def _make_sub(
    subscription_id: str = "101",
    *,
    offer_id: str = "offer-a",
    kind: str = "dyn",
    operator: str = "Operator A",
    mode: str = "pull",
) -> Subscription:
    """Create a synthetic :class:`Subscription`.

    :param subscription_id: numeric subscription id
    :param offer_id: offer identifier
    :param kind: ``dyn`` or ``stat``
    :param operator: operator display name
    :param mode: ``pull`` or ``push``
    :return: synthetic subscription
    """
    return Subscription(
        offer_id=offer_id,
        subscription_id=subscription_id,
        kind=kind,
        operator=operator,
        mode=mode,
    )


def _data_result(
    seq: int,
    *,
    body: bytes | None = None,
    last_modified: str | None = "default",
    etag: str | None = "default",
) -> FetchResult:
    """Build a synthetic ``data`` :class:`FetchResult`.

    :param seq: sequence number used to synthesize headers and payload
    :param body: optional payload bytes
    :param last_modified: header value, ``None`` to omit, ``"default"`` to generate
    :param etag: header value, ``None`` to omit, ``"default"`` to generate
    :return: ``data`` fetch result
    """
    payload = body if body is not None else f'{{"seq": {seq}}}'.encode()
    lm = (
        f"Mon, 30 Nov 2026 08:00:{seq:02d} GMT"
        if last_modified == "default"
        else last_modified
    )
    tag = f'"etag-{seq}"' if etag == "default" else etag
    return FetchResult(
        "data",
        http_status=200,
        body=payload,
        last_modified=lm,
        etag=tag,
        content_type="application/json",
    )


def _write_subscriptions(path: Path, entries: list[dict[str, object]]) -> Path:
    """Write a synthetic subscriptions JSON array to ``path``.

    :param path: destination file path
    :param entries: JSON-serializable subscription dictionaries
    :return: written path
    """
    path.write_text(json.dumps(entries), encoding="utf-8")
    return path


def _read_single_fetchlog(data_dir: Path, run_at: datetime) -> list[dict]:
    """Read all fetch log runs from the hourly file of ``run_at``.

    :param data_dir: collector data directory
    :param run_at: UTC timestamp identifying the hourly fetchlog file
    :return: list of decoded run records
    """
    run_utc = run_at.astimezone(timezone.utc)
    path = data_dir / FETCHLOG_DIR / f"date={run_utc:%Y-%m-%d}" / f"{run_utc:%H}Z.jsonl"
    return list(iter_fetchlog(path))


def _read_raw_records(data_dir: Path, sub: Subscription, when: datetime) -> list[dict]:
    """Read all raw records for ``sub`` from the hourly file of ``when``.

    :param data_dir: collector data directory
    :param sub: subscription whose raw file to read
    :param when: UTC timestamp identifying the hourly raw file
    :return: list of decoded raw package records
    """
    utc = when.astimezone(timezone.utc)
    path = (
        data_dir
        / RAW_DIR
        / sub.kind
        / f"offer_id={sub.offer_id}"
        / f"date={utc:%Y-%m-%d}"
        / f"{utc:%H}Z.jsonl.gz"
    )
    return list(iter_raw(path))


def test_drain_three_packages_then_304(tmp_path: Path) -> None:
    """Verify a subscription drains 3 packages until 304 and advances its cursor.

    :param tmp_path: temporary directory provided by pytest
    :return: ``None``
    """
    start = datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc)
    clock = FakeClock(start)
    config = _make_config(tmp_path)
    sub = _make_sub("101", offer_id="offer-a")

    pkg1, pkg2, pkg3 = _data_result(1), _data_result(2), _data_result(3)
    responses = [pkg1, pkg2, pkg3, FetchResult("not_modified", http_status=304)]
    seen_cursors: list[Cursor | None] = []

    def fake_fetch(
        s: Subscription, cursor: Cursor | None, cfg: CollectorConfig
    ) -> FetchResult:
        assert s == sub
        assert cfg == config
        seen_cursors.append(cursor)
        return responses.pop(0)

    cycles = run_loop(config, [sub], once=True, fetch_fn=fake_fetch, now=clock)

    assert cycles == 1
    assert seen_cursors == [
        None,
        Cursor(pkg1.last_modified, pkg1.etag),
        Cursor(pkg2.last_modified, pkg2.etag),
        Cursor(pkg3.last_modified, pkg3.etag),
    ]

    raw_records = _read_raw_records(tmp_path, sub, start)
    assert [json.loads(r["body"])["seq"] for r in raw_records] == [1, 2, 3]

    lookup = load_cursor(sub, config, now=clock())
    assert lookup.reset is False
    assert lookup.cursor == Cursor(pkg3.last_modified, pkg3.etag)

    runs = _read_single_fetchlog(tmp_path, start)
    assert len(runs) == 1
    entry = runs[0]["results"][0]
    assert entry == {
        "offer_id": "offer-a",
        "subscription_id": "101",
        "kind": "dyn",
        "final_outcome": "not_modified",
        "packages": 3,
        "reset": False,
        "http_status": 304,
        "last_modified": pkg3.last_modified,
        "bytes": len(pkg1.body) + len(pkg2.body) + len(pkg3.body),
        "error": None,
    }


def test_drain_stops_at_max_packages_per_drain(tmp_path: Path) -> None:
    """Verify ``AFIR_MAX_PACKAGES_PER_DRAIN`` stops draining with outcome ``limit``.

    :param tmp_path: temporary directory provided by pytest
    :return: ``None``
    """
    start = datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc)
    clock = FakeClock(start)
    config = _make_config(tmp_path, max_packages_per_drain=2)
    sub = _make_sub("101", offer_id="offer-limit")

    calls = 0

    def fake_fetch(
        _s: Subscription, _cursor: Cursor | None, _cfg: CollectorConfig
    ) -> FetchResult:
        nonlocal calls
        calls += 1
        return _data_result(calls)

    run_loop(config, [sub], once=True, fetch_fn=fake_fetch, now=clock)

    assert calls == 2
    raw_records = _read_raw_records(tmp_path, sub, start)
    assert len(raw_records) == 2

    lookup = load_cursor(sub, config, now=clock())
    assert lookup.cursor == Cursor(
        "Mon, 30 Nov 2026 08:00:02 GMT",
        '"etag-2"',
    )

    entry = _read_single_fetchlog(tmp_path, start)[0]["results"][0]
    assert entry["final_outcome"] == "limit"
    assert entry["packages"] == 2
    assert entry["http_status"] == 200
    assert entry["error"] is None


def test_404_backoff_preserves_cursor_recovers_and_warns_after_24h(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify 404 backoff (5..60 min), cursor preservation, 24h warning and recovery.

    :param tmp_path: temporary directory provided by pytest
    :param caplog: pytest log capture fixture
    :return: ``None``
    """
    start = datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)
    clock = FakeClock(start)
    config = _make_config(tmp_path, poll_seconds=30, cursor_max_age_min=10)
    sub = _make_sub("101", offer_id="offer-404", operator="Op404")

    # Seed an initial cursor before the 404 outage starts.
    initial_pkg = _data_result(1)
    assert save_cursor(sub, initial_pkg, config, now=start) is True

    # Simulate: 5m, 10m, 20m, 40m, 60m backoff, then sustain until >=24h, then recover.
    poll_times: list[datetime] = []
    seen_cursors: list[Cursor | None] = []
    stop_event = threading.Event()
    recover_after = start + timedelta(hours=25)

    def fake_fetch(
        _s: Subscription, cursor: Cursor | None, _cfg: CollectorConfig
    ) -> FetchResult:
        now_ts = clock()
        poll_times.append(now_ts)
        seen_cursors.append(cursor)
        if now_ts >= recover_after:
            return FetchResult("not_modified", http_status=304)
        return FetchResult(
            "unavailable",
            http_status=404,
            message="subscription unknown or access limit exceeded",
        )

    # Advance 5 minutes per cycle so we traverse >25 h quickly while checking skips.
    # Polls land at :15 after the 1h cap, so recovery happens at 25:15 and the
    # resumed poll at 25:20.
    def fake_wait(_delay: float) -> None:
        if clock() >= recover_after + timedelta(minutes=20):
            stop_event.set()
            return
        clock.advance(300)

    with caplog.at_level(logging.INFO, logger="etl.afir.collector.main"):
        run_loop(
            config,
            [sub],
            once=False,
            fetch_fn=fake_fetch,
            now=clock,
            wait=fake_wait,
            stop_event=stop_event,
        )

    # Intervals between consecutive 404 polls must be 5, 10, 20, 40, 60, 60... min.
    gaps_min = [
        int((poll_times[i] - poll_times[i - 1]).total_seconds() // 60)
        for i in range(1, 7)
    ]
    assert gaps_min == [5, 10, 20, 40, 60, 60]

    # On the first retry after 5 min (< cursor_max_age_min=10), cursor stays intact.
    assert seen_cursors[0] == Cursor(initial_pkg.last_modified, initial_pkg.etag)
    assert seen_cursors[1] == Cursor(initial_pkg.last_modified, initial_pkg.etag)

    # After recovery at >=25 h, the next 5-min tick polls again (backoff cleared).
    assert poll_times[-1] - poll_times[-2] == timedelta(minutes=5)

    assert "may have expired" in caplog.text
    assert "recovered from 404 pause" in caplog.text
    # Subscription id must never appear in Python log lines.
    assert "101" not in caplog.text


def test_static_subscriptions_polled_at_start_and_hourly(tmp_path: Path) -> None:
    """Verify static subscriptions poll at startup and hourly, dynamic every cycle.

    :param tmp_path: temporary directory provided by pytest
    :return: ``None``
    """
    start = datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc)
    clock = FakeClock(start)
    config = _make_config(tmp_path, poll_seconds=30)
    dyn_sub = _make_sub("101", offer_id="offer-dyn", kind="dyn")
    stat_sub = _make_sub("202", offer_id="offer-stat", kind="stat")
    push_sub = _make_sub("303", offer_id="offer-push", kind="dyn", mode="push")

    polled: list[tuple[datetime, str]] = []
    stop_event = threading.Event()
    # Steps: 08:00 (start), 08:30 (30m), 08:59 (59m), 09:00 (60m), 09:30 (90m)
    step_advances = [1800, 1740, 60, 1800]

    def fake_fetch(
        s: Subscription, _cursor: Cursor | None, _cfg: CollectorConfig
    ) -> FetchResult:
        polled.append((clock(), s.offer_id))
        return FetchResult("not_modified", http_status=304)

    def fake_wait(_delay: float) -> None:
        if not step_advances:
            stop_event.set()
            return
        clock.advance(step_advances.pop(0))

    cycles = run_loop(
        config,
        [dyn_sub, stat_sub, push_sub],
        once=False,
        fetch_fn=fake_fetch,
        now=clock,
        wait=fake_wait,
        stop_event=stop_event,
    )

    assert cycles == 5
    dyn_times = [ts for ts, offer in polled if offer == "offer-dyn"]
    stat_times = [ts for ts, offer in polled if offer == "offer-stat"]
    push_times = [ts for ts, offer in polled if offer == "offer-push"]

    assert len(dyn_times) == 5
    assert stat_times == [
        datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc),
        datetime(2026, 12, 1, 9, 0, 0, tzinfo=timezone.utc),
    ]
    assert push_times == []


def test_errors_are_isolated_per_subscription(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify HTTP, fetch and raw-write errors do not affect other subscriptions.

    :param tmp_path: temporary directory provided by pytest
    :param caplog: pytest log capture fixture
    :return: ``None``
    """
    start = datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc)
    clock = FakeClock(start)
    config = _make_config(tmp_path)

    sub_http_err = _make_sub("101", offer_id="offer-http-err", operator="ErrOp")
    sub_boom = _make_sub("102", offer_id="offer-boom", operator="BoomOp")
    sub_bad_path = _make_sub("103", offer_id="../escape", operator="BadPathOp")
    sub_ok = _make_sub("104", offer_id="offer-ok", operator="OkOp")

    ok_pkg = _data_result(1)
    ok_responses = [ok_pkg, FetchResult("not_modified", http_status=304)]

    def fake_fetch(
        s: Subscription, _cursor: Cursor | None, _cfg: CollectorConfig
    ) -> FetchResult:
        if s.subscription_id == "101":
            return FetchResult(
                "error", http_status=503, message="unexpected HTTP status 503"
            )
        if s.subscription_id == "102":
            raise RuntimeError("boom")
        if s.subscription_id == "103":
            return _data_result(9)
        return ok_responses.pop(0)

    with caplog.at_level(logging.ERROR, logger="etl.afir.collector.main"):
        run_loop(
            config,
            [sub_http_err, sub_boom, sub_bad_path, sub_ok],
            once=True,
            fetch_fn=fake_fetch,
            now=clock,
        )

    runs = _read_single_fetchlog(tmp_path, start)
    by_offer = {item["offer_id"]: item for item in runs[0]["results"]}

    assert by_offer["offer-http-err"]["final_outcome"] == "error"
    assert by_offer["offer-http-err"]["http_status"] == 503
    assert by_offer["offer-boom"]["final_outcome"] == "error"
    assert "RuntimeError: boom" in by_offer["offer-boom"]["error"]
    assert by_offer["../escape"]["final_outcome"] == "error"
    assert by_offer["../escape"]["packages"] == 0
    # Failed raw write must NOT have saved a cursor for sub_bad_path.
    assert load_cursor(sub_bad_path, config, now=clock()).cursor is None

    # Healthy subscription completed normally despite all failures above.
    assert by_offer["offer-ok"]["final_outcome"] == "not_modified"
    assert by_offer["offer-ok"]["packages"] == 1
    assert load_cursor(sub_ok, config, now=clock()).cursor == Cursor(
        ok_pkg.last_modified, ok_pkg.etag
    )
    assert len(_read_raw_records(tmp_path, sub_ok, start)) == 1
    # Never log subscription IDs.
    for sub_id in ("101", "102", "103", "104"):
        assert sub_id not in caplog.text


def test_raw_write_oserror_does_not_advance_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify ``save_cursor`` is not called when ``append_raw`` raises ``OSError``.

    :param tmp_path: temporary directory provided by pytest
    :param monkeypatch: pytest monkeypatch fixture
    :return: ``None``
    """
    start = datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc)
    clock = FakeClock(start)
    config = _make_config(tmp_path)
    sub = _make_sub("101", offer_id="offer-diskfull")

    def fail_append(*_args: object, **_kwargs: object) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr("etl.afir.collector.main.append_raw", fail_append)

    result = drain_subscription(
        sub,
        config,
        fetch_fn=lambda *_a: _data_result(1),
        now=clock,
    )

    assert result is not None
    assert result.final_outcome == "error"
    assert result.packages == 0
    assert load_cursor(sub, config, now=clock()).cursor is None


def test_missing_headers_stops_drain_without_looping(tmp_path: Path) -> None:
    """Verify a ``data`` package without ETag/Last-Modified stops the drain.

    :param tmp_path: temporary directory provided by pytest
    :return: ``None``
    """
    start = datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc)
    clock = FakeClock(start)
    config = _make_config(tmp_path, max_packages_per_drain=10)
    sub = _make_sub("101", offer_id="offer-no-headers")

    calls = 0

    def fake_fetch(
        _s: Subscription, _cursor: Cursor | None, _cfg: CollectorConfig
    ) -> FetchResult:
        nonlocal calls
        calls += 1
        return _data_result(calls, last_modified=None, etag=None)

    result = drain_subscription(sub, config, fetch_fn=fake_fetch, now=clock)

    assert calls == 1
    assert result is not None
    assert result.final_outcome == "error"
    assert result.packages == 1
    assert result.last_modified is None
    assert "cursor not updated" in (result.error or "")
    assert len(_read_raw_records(tmp_path, sub, start)) == 1


def test_not_modified_and_empty_touch_cursor_and_stale_reset_is_logged(
    tmp_path: Path,
) -> None:
    """Verify ``empty``/``not_modified`` touch cursors and stale reset is logged.

    :param tmp_path: temporary directory provided by pytest
    :return: ``None``
    """
    start = datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc)
    clock = FakeClock(start)
    config = _make_config(tmp_path, cursor_max_age_min=60)
    sub_quiet = _make_sub("101", offer_id="offer-quiet")
    sub_stale = _make_sub("102", offer_id="offer-stale")

    save_cursor(sub_quiet, _data_result(1), config, now=start)
    save_cursor(sub_stale, _data_result(2), config, now=start)

    # After 40 min, sub_quiet receives 204 empty -> touches cursor (valid at +80 min).
    clock.advance(40 * 60)
    res_empty = drain_subscription(
        sub_quiet,
        config,
        fetch_fn=lambda *_a: FetchResult("empty", http_status=204),
        now=clock,
    )
    assert res_empty is not None
    assert res_empty.final_outcome == "empty"
    assert res_empty.reset is False

    # At +80 min: sub_quiet is only 40 min old (kept), sub_stale is 80 min old (reset!).
    clock.advance(40 * 60)
    run_loop(
        config,
        [sub_quiet, sub_stale],
        once=True,
        fetch_fn=lambda *_a: FetchResult("not_modified", http_status=304),
        now=clock,
    )

    runs = _read_single_fetchlog(tmp_path, clock())
    by_offer = {item["offer_id"]: item for item in runs[0]["results"]}
    assert by_offer["offer-quiet"]["reset"] is False
    assert by_offer["offer-stale"]["reset"] is True


def test_clock_aligned_wait_prevents_drift(tmp_path: Path) -> None:
    """Verify polling aligns to clock boundaries without accumulating fetch delays.

    :param tmp_path: temporary directory provided by pytest
    :return: ``None``
    """
    # Start 4.5 s into a 30 s slot; each fetch takes 3.0 s.
    start = datetime(2026, 12, 1, 8, 0, 4, 500_000, tzinfo=timezone.utc)
    clock = FakeClock(start)
    config = _make_config(tmp_path, poll_seconds=30)
    sub = _make_sub("101", offer_id="offer-clock")

    waits: list[float] = []
    cycle_starts: list[datetime] = []
    stop_event = threading.Event()

    def fake_fetch(
        _s: Subscription, _cursor: Cursor | None, _cfg: CollectorConfig
    ) -> FetchResult:
        cycle_starts.append(clock())
        clock.advance(3.0)
        return FetchResult("not_modified", http_status=304)

    def fake_wait(delay: float) -> None:
        waits.append(delay)
        clock.advance(delay)
        if len(waits) >= 3:
            stop_event.set()

    cycles = run_loop(
        config,
        [sub],
        once=False,
        fetch_fn=fake_fetch,
        now=clock,
        wait=fake_wait,
        stop_event=stop_event,
    )

    assert cycles == 3
    # Cycle 1: 08:00:04.5 + 3s = 08:00:07.5 -> wait 22.5s -> 08:00:30.0
    # Cycle 2: 08:00:30.0 + 3s = 08:00:33.0 -> wait 27.0s -> 08:01:00.0
    # Cycle 3: 08:01:00.0 + 3s = 08:01:03.0 -> wait 27.0s -> stops
    assert waits == pytest.approx([22.5, 27.0, 27.0])
    assert cycle_starts == [
        datetime(2026, 12, 1, 8, 0, 4, 500_000, tzinfo=timezone.utc),
        datetime(2026, 12, 1, 8, 0, 30, 0, tzinfo=timezone.utc),
        datetime(2026, 12, 1, 8, 1, 0, 0, tzinfo=timezone.utc),
    ]


def test_seconds_until_next_tick_exact_boundary() -> None:
    """Verify exact multiples wait a full period without floating-point drift.

    :return: ``None``
    """
    exact = datetime(2026, 12, 1, 8, 0, 30, tzinfo=timezone.utc)
    assert _seconds_until_next_tick(exact, 30) == pytest.approx(30.0)
    multiple_of_7 = datetime.fromtimestamp(7 * 256_587_430, tz=timezone.utc)
    assert _seconds_until_next_tick(multiple_of_7, 7) == pytest.approx(7.0)


def test_parallel_workers_capped_at_four_and_cursor_file_safe(tmp_path: Path) -> None:
    """Verify <=4 subscriptions drain in parallel, each sequentially, with safe state.

    :param tmp_path: temporary directory provided by pytest
    :return: ``None``
    """
    start = datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc)
    clock = FakeClock(start)
    config = _make_config(tmp_path)
    subs = [_make_sub(str(100 + i), offer_id=f"offer-{i}") for i in range(6)]

    state_lock = threading.Lock()
    active_total = 0
    max_active_total = 0
    active_per_sub: dict[str, int] = {}
    counts: dict[str, int] = {sub.subscription_id: 0 for sub in subs}

    def fake_fetch(
        s: Subscription, _cursor: Cursor | None, _cfg: CollectorConfig
    ) -> FetchResult:
        nonlocal active_total, max_active_total
        with state_lock:
            active_total += 1
            max_active_total = max(max_active_total, active_total)
            active_per_sub[s.subscription_id] = (
                active_per_sub.get(s.subscription_id, 0) + 1
            )
            assert active_per_sub[s.subscription_id] == 1
        try:
            time.sleep(0.02)
            with state_lock:
                counts[s.subscription_id] += 1
                step = counts[s.subscription_id]
            if step <= 2:
                return _data_result(step)
            return FetchResult("not_modified", http_status=304)
        finally:
            with state_lock:
                active_per_sub[s.subscription_id] -= 1
                active_total -= 1

    run_loop(config, subs, once=True, fetch_fn=fake_fetch, now=clock)

    assert 1 < max_active_total <= 4
    stored = json.loads((tmp_path / CURSOR_FILE).read_text(encoding="utf-8"))
    assert set(stored) == {sub.subscription_id for sub in subs}
    for sub in subs:
        assert stored[sub.subscription_id]["etag"] == '"etag-2"'


def test_sigterm_stops_cleanly_after_current_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify ``SIGTERM`` finishes the in-flight package with consistent state.

    :param tmp_path: temporary directory provided by pytest
    :param monkeypatch: pytest monkeypatch fixture
    :return: ``None``
    """
    start = datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc)
    clock = FakeClock(start)
    subs_file = _write_subscriptions(
        tmp_path / "subscriptions.json",
        [
            {
                "offer_id": "offer-sig",
                "subscription_id": "101",
                "kind": "dyn",
                "operator": "SigOp",
            }
        ],
    )
    monkeypatch.setenv("AFIR_SUBSCRIPTIONS_FILE", str(subs_file))

    calls = 0

    def fake_fetch(
        _s: Subscription, _cursor: Cursor | None, _cfg: CollectorConfig
    ) -> FetchResult:
        nonlocal calls
        calls += 1
        if calls == 2:
            # Deliver SIGTERM while package 2 is in flight.
            os.kill(os.getpid(), signal.SIGTERM)
        return _data_result(calls)

    exit_code = main(
        ["--data-dir", str(tmp_path)],
        fetch_fn=fake_fetch,
        now=clock,
    )

    assert exit_code == 0
    assert calls == 2

    sub = _make_sub("101", offer_id="offer-sig")
    raw_records = _read_raw_records(tmp_path, sub, start)
    assert [json.loads(r["body"])["seq"] for r in raw_records] == [1, 2]

    config = _make_config(tmp_path)
    assert load_cursor(sub, config, now=clock()).cursor == Cursor(
        "Mon, 30 Nov 2026 08:00:02 GMT",
        '"etag-2"',
    )

    entry = _read_single_fetchlog(tmp_path, start)[0]["results"][0]
    assert entry["packages"] == 2
    assert entry["final_outcome"] == "limit"


def test_main_once_with_empty_subscriptions_writes_fetchlog_and_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify ``--once`` with empty subscriptions writes a fetchlog and exits cleanly.

    :param tmp_path: temporary directory provided by pytest
    :param monkeypatch: pytest monkeypatch fixture
    :param caplog: pytest log capture fixture
    :return: ``None``
    """
    start = datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc)
    subs_file = _write_subscriptions(tmp_path / "subscriptions.json", [])
    monkeypatch.setenv("AFIR_SUBSCRIPTIONS_FILE", str(subs_file))
    monkeypatch.setenv("AFIR_MAX_PACKAGES_PER_DRAIN", "40")
    monkeypatch.setenv("AFIR_REQUEST_TIMEOUT_SECONDS", "60")

    with caplog.at_level(logging.INFO, logger="etl.afir.collector.main"):
        exit_code = main(["--once", "--data-dir", str(tmp_path)], now=FakeClock(start))

    assert exit_code == 0
    assert f"once=True, data_dir={tmp_path}" in caplog.text
    assert "max_packages_per_drain=40, request_timeout_seconds=60)" in caplog.text
    assert "Cycle finished: polled=0" in caplog.text
    runs = _read_single_fetchlog(tmp_path, start)
    assert len(runs) == 1
    assert runs[0]["results"] == []


def test_main_once_uses_env_data_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify ``AFIR_DATA_DIR`` is used when ``--data-dir`` is omitted.

    :param tmp_path: temporary directory provided by pytest
    :param monkeypatch: pytest monkeypatch fixture
    :param caplog: pytest log capture fixture
    :return: ``None``
    """
    subs_file = _write_subscriptions(tmp_path / "subscriptions.json", [])
    monkeypatch.setenv("AFIR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AFIR_SUBSCRIPTIONS_FILE", str(subs_file))

    with caplog.at_level(logging.INFO, logger="etl.afir.collector.main"):
        exit_code = main(["--once"])

    assert exit_code == 0
    assert f"data_dir={tmp_path}" in caplog.text


def test_resolve_data_dir_falls_back_to_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify default ``/data`` path is returned when option and env are unset.

    :param monkeypatch: pytest monkeypatch fixture
    :return: ``None``
    """
    monkeypatch.delenv("AFIR_DATA_DIR", raising=False)
    assert resolve_data_dir(None) == DEFAULT_DATA_DIR


def test_resolve_data_dir_ignores_blank_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify whitespace-only ``AFIR_DATA_DIR`` falls back to the default path.

    :param monkeypatch: pytest monkeypatch fixture
    :return: ``None``
    """
    monkeypatch.setenv("AFIR_DATA_DIR", "   ")
    assert resolve_data_dir(None) == DEFAULT_DATA_DIR


def test_module_entrypoint_once_subprocess(tmp_path: Path) -> None:
    """Verify ``python -m etl.afir.collector.main --once`` runs as a module.

    :param tmp_path: temporary directory provided by pytest
    :return: ``None``
    """
    subs_file = _write_subscriptions(tmp_path / "subscriptions.json", [])
    env = dict(os.environ)
    env["AFIR_SUBSCRIPTIONS_FILE"] = str(subs_file)

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "etl.afir.collector.main",
            "--once",
            "--data-dir",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=REPO_ROOT,
        env=env,
    )

    assert result.returncode == 0
    assert f"once=True, data_dir={tmp_path}" in result.stderr
    assert "Cycle finished: polled=0" in result.stderr


def test_main_returns_2_on_invalid_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify an invalid ``AFIR_*`` value aborts with exit code 2 and a log line.

    :param tmp_path: temporary directory provided by pytest
    :param monkeypatch: pytest monkeypatch fixture
    :param caplog: pytest log capture fixture
    :return: ``None``
    """
    monkeypatch.setenv("AFIR_POLL_SECONDS", "abc")

    with caplog.at_level(logging.ERROR, logger="etl.afir.collector.main"):
        exit_code = main(["--once", "--data-dir", str(tmp_path)])

    assert exit_code == 2
    assert "AFIR_POLL_SECONDS" in caplog.text


def test_main_returns_2_on_missing_subscriptions_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify a missing subscriptions file aborts with exit code 2.

    :param tmp_path: temporary directory provided by pytest
    :param monkeypatch: pytest monkeypatch fixture
    :param caplog: pytest log capture fixture
    :return: ``None``
    """
    monkeypatch.setenv("AFIR_SUBSCRIPTIONS_FILE", str(tmp_path / "missing.json"))

    with caplog.at_level(logging.ERROR, logger="etl.afir.collector.main"):
        exit_code = main(["--once", "--data-dir", str(tmp_path)])

    assert exit_code == 2
    assert "Invalid configuration" in caplog.text


def test_drain_subscription_skips_when_stop_event_already_set(tmp_path: Path) -> None:
    """Verify a pre-set shutdown event skips polling without calling ``fetch_fn``.

    :param tmp_path: temporary directory provided by pytest
    :return: ``None``
    """
    stop_event = threading.Event()
    stop_event.set()
    called = False

    def fake_fetch(*_args: object) -> FetchResult:
        nonlocal called
        called = True
        return FetchResult("not_modified", http_status=304)

    result = drain_subscription(
        _make_sub(),
        _make_config(tmp_path),
        fetch_fn=fake_fetch,
        stop_event=stop_event,
    )

    assert result is None
    assert called is False


def test_fetchlog_write_error_is_logged_without_crashing_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify an ``OSError`` from ``append_fetchlog`` is logged without crashing.

    :param tmp_path: temporary directory provided by pytest
    :param monkeypatch: pytest monkeypatch fixture
    :param caplog: pytest log capture fixture
    :return: ``None``
    """
    start = datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc)
    config = _make_config(tmp_path)

    def fail_log(*_args: object, **_kwargs: object) -> None:
        raise OSError("read-only filesystem")

    monkeypatch.setattr("etl.afir.collector.main.append_fetchlog", fail_log)

    with caplog.at_level(logging.ERROR, logger="etl.afir.collector.main"):
        cycles = run_loop(
            config,
            [_make_sub()],
            once=True,
            fetch_fn=lambda *_a: FetchResult("not_modified", http_status=304),
            now=FakeClock(start),
        )

    assert cycles == 1
    assert "Failed to write fetch log" in caplog.text


def test_disk_guard_pauses_raw_and_cursor_but_writes_fetchlog_and_warns_each_cycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify low disk space stops raw writes and cursor updates while logging fetchlog.

    :param tmp_path: temporary directory provided by pytest
    :param monkeypatch: pytest monkeypatch fixture
    :param caplog: pytest log capture fixture
    :return: ``None``
    """
    start = datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc)
    config = _make_config(tmp_path, min_free_gb=10.0, cursor_max_age_min=60)
    sub = _make_sub("101", offer_id="offer-low")

    # Seed an already-stale cursor (> 60 min old) to prove the guard does not
    # even let ``load_cursor`` delete it while disk space is low.
    save_cursor(sub, _data_result(1), config, now=start - timedelta(hours=3))
    cursor_before = (tmp_path / CURSOR_FILE).read_text(encoding="utf-8")

    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda _path: _DiskUsage(
            total=64 * BYTES_PER_GB,
            used=55 * BYTES_PER_GB,
            free=9 * BYTES_PER_GB,
        ),
    )

    fetch_calls = 0

    def fail_if_called(
        _s: Subscription, _cursor: Cursor | None, _cfg: CollectorConfig
    ) -> FetchResult:
        nonlocal fetch_calls
        fetch_calls += 1
        return _data_result(2)

    clock = FakeClock(start)
    stop = threading.Event()
    waits = 0

    def fake_wait(delay: float) -> None:
        nonlocal waits
        waits += 1
        clock.advance(delay)
        if waits >= 2:
            stop.set()

    with caplog.at_level(logging.WARNING, logger="etl.afir.collector.main"):
        cycles = run_loop(
            config,
            [sub],
            fetch_fn=fail_if_called,
            now=clock,
            wait=fake_wait,
            stop_event=stop,
        )

    assert cycles == 2
    assert fetch_calls == 0
    assert (tmp_path / CURSOR_FILE).read_text(encoding="utf-8") == cursor_before
    assert not (tmp_path / RAW_DIR / "dyn").exists()

    warnings = [
        rec
        for rec in caplog.records
        if rec.levelno == logging.WARNING and "Low disk space" in rec.getMessage()
    ]
    assert len(warnings) == 2

    runs = _read_single_fetchlog(tmp_path, start)
    assert len(runs) == 2
    for run in runs:
        assert len(run["results"]) == 1
        entry = run["results"][0]
        assert entry["offer_id"] == "offer-low"
        assert entry["final_outcome"] == "error"
        assert entry["packages"] == 0
        assert "low disk space" in entry["error"]


def test_disk_guard_mid_drain_keeps_cursor_at_last_saved_package(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify a mid-drain disk drop leaves the unsaved package's cursor intact.

    :param tmp_path: temporary directory provided by pytest
    :param monkeypatch: pytest monkeypatch fixture
    :param caplog: pytest log capture fixture
    :return: ``None``
    """
    start = datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc)
    config = _make_config(tmp_path, min_free_gb=10.0)
    sub = _make_sub("101", offer_id="offer-mid")
    clock = FakeClock(start)

    # First check (drain start) and second check (before pkg 1) have plenty of
    # space; third check (before pkg 2) drops below 10 GiB.
    free_values = iter([20 * BYTES_PER_GB, 10 * BYTES_PER_GB, 5 * BYTES_PER_GB])
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda _path: _DiskUsage(
            total=64 * BYTES_PER_GB, used=0, free=next(free_values)
        ),
    )

    responses = iter([_data_result(1), _data_result(2)])
    with caplog.at_level(logging.WARNING, logger="etl.afir.collector.main"):
        outcome = drain_subscription(
            sub,
            config,
            fetch_fn=lambda *_a: next(responses),
            now=clock,
        )

    assert outcome is not None
    assert outcome.final_outcome == "error"
    assert outcome.packages == 1
    assert "low disk space" in (outcome.error or "")

    raw_records = _read_raw_records(tmp_path, sub, start)
    assert [json.loads(r["body"])["seq"] for r in raw_records] == [1]
    assert load_cursor(sub, config, now=clock()).cursor == Cursor(
        "Mon, 30 Nov 2026 08:00:01 GMT",
        '"etag-1"',
    )
    assert "Low disk space" in caplog.text


def test_disk_guard_resumes_when_space_recovers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify polling resumes automatically once free space is back at threshold.

    :param tmp_path: temporary directory provided by pytest
    :param monkeypatch: pytest monkeypatch fixture
    :return: ``None``
    """
    start = datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc)
    config = _make_config(tmp_path, min_free_gb=10.0)
    sub = _make_sub("101", offer_id="offer-rec")
    clock = FakeClock(start)
    stop = threading.Event()

    free_bytes = 2 * BYTES_PER_GB
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda _path: _DiskUsage(total=64 * BYTES_PER_GB, used=0, free=free_bytes),
    )

    responses = iter([_data_result(1), FetchResult("not_modified", http_status=304)])

    def fake_wait(delay: float) -> None:
        nonlocal free_bytes
        clock.advance(delay)
        if free_bytes < 10 * BYTES_PER_GB:
            # Exact boundary (10.0 GiB) must be allowed.
            free_bytes = 10 * BYTES_PER_GB
        else:
            stop.set()

    cycles = run_loop(
        config,
        [sub],
        fetch_fn=lambda *_a: next(responses),
        now=clock,
        wait=fake_wait,
        stop_event=stop,
    )

    assert cycles == 2
    raw_records = _read_raw_records(tmp_path, sub, start)
    assert len(raw_records) == 1
    assert load_cursor(sub, config, now=clock()).cursor == Cursor(
        "Mon, 30 Nov 2026 08:00:01 GMT",
        '"etag-1"',
    )


def test_disk_guard_handles_oserror_and_nonexistent_data_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify ``disk_usage`` ``OSError`` pauses safely and missing dirs use parent.

    :param tmp_path: temporary directory provided by pytest
    :param monkeypatch: pytest monkeypatch fixture
    :param caplog: pytest log capture fixture
    :return: ``None``
    """
    start = datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc)
    nested = tmp_path / "does" / "not" / "exist"
    config = _make_config(nested, min_free_gb=10.0)
    sub = _make_sub("101", offer_id="offer-err")

    seen_paths: list[Path] = []

    def fail_usage(path: Path) -> object:
        seen_paths.append(Path(path))
        raise OSError("stale mount")

    monkeypatch.setattr(shutil, "disk_usage", fail_usage)

    with caplog.at_level(logging.WARNING, logger="etl.afir.collector.main"):
        cycles = run_loop(
            config,
            [sub],
            once=True,
            fetch_fn=lambda *_a: _data_result(1),
            now=FakeClock(start),
        )

    assert cycles == 1
    assert seen_paths == [tmp_path]
    assert "Disk space check failed" in caplog.text
    runs = _read_single_fetchlog(nested, start)
    assert runs[0]["results"][0]["final_outcome"] == "error"
    assert "disk space check failed" in runs[0]["results"][0]["error"]
