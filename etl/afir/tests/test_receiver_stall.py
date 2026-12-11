"""Tests for the push stall watcher of the AFIR push receiver (#153)."""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import pytest

from etl.afir.collector.config import ConfigError
from etl.afir.receiver.app import ReceiverConfig, ReceiverServer, load_receiver_config
from etl.afir.receiver.stall import StallWatcher, telegram_notifier
from etl.afir.tests.test_receiver import (
    FIXTURES_DIR,
    SUB_ENBW,
    SUB_PULL,
    SUB_SNAPSHOT,
    TOKEN,
    _http_request,
)

MIN = 60 * 1_000_000_000
START = int(datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc).timestamp()) * 10**9


class _ManualClock:
    """Clock returning a settable epoch-nanosecond value."""

    def __init__(self, value: int) -> None:
        self.value = value

    def __call__(self) -> int:
        return self.value


def _watcher(**kwargs: object) -> StallWatcher:
    return StallWatcher([SUB_SNAPSHOT, SUB_ENBW, SUB_PULL], START, **kwargs)


def test_stall_warns_once_then_recovers(caplog: pytest.LogCaptureFixture) -> None:
    watcher = _watcher(stall_minutes=15, remind_hours=0)
    watcher.record(SUB_ENBW.offer_id, START + 5 * MIN)

    with caplog.at_level(logging.INFO):
        assert watcher.check(START + 15 * MIN) == []
        first = watcher.check(START + 16 * MIN)
        again = watcher.check(START + 120 * MIN)

    # The start counts as the last package, so the snapshot offer stalls first.
    assert len(first) == 1
    assert SUB_SNAPSHOT.operator in first[0] and "16 min" in first[0]
    assert "RUNBOOK 4.6" in first[0]
    assert len(again) == 1 and SUB_ENBW.operator in again[0]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2
    assert SUB_SNAPSHOT.offer_id in warnings[0].getMessage()

    status = {s["offer_id"]: s for s in watcher.status(START + 120 * MIN)}
    assert status[SUB_SNAPSHOT.offer_id]["stalled"] is True
    assert status[SUB_SNAPSHOT.offer_id]["last_package_utc"] is None
    assert status[SUB_ENBW.offer_id]["last_package_utc"] == "2026-12-10T08:05:00+00:00"
    assert SUB_PULL.offer_id not in status

    watcher.record(SUB_SNAPSHOT.offer_id, START + 121 * MIN)
    assert watcher.status(START + 121 * MIN)[0]["stalled"] is False
    with caplog.at_level(logging.INFO):
        recovered = watcher.check(START + 122 * MIN)
    assert recovered == [f"AFIR-Push {SUB_SNAPSHOT.operator} liefert wieder Pakete."]
    assert "Push recovered" in caplog.text


def test_reminder_repeats_after_remind_hours() -> None:
    watcher = StallWatcher([SUB_SNAPSHOT], START, stall_minutes=15, remind_hours=6)
    assert len(watcher.check(START + 16 * MIN)) == 1
    assert watcher.check(START + 5 * 60 * MIN) == []
    reminder = watcher.check(START + 16 * MIN + 6 * 60 * MIN)
    assert len(reminder) == 1 and "weiterhin" in reminder[0]


def test_deadline_starts_at_first_check_without_start_time() -> None:
    watcher = StallWatcher([SUB_SNAPSHOT], stall_minutes=15)
    assert watcher.status(START + 60 * MIN)[0]["stalled"] is False
    assert watcher.check(START) == []
    assert watcher.check(START + 15 * MIN) == []
    assert len(watcher.check(START + 16 * MIN)) == 1


def test_unknown_offer_is_ignored() -> None:
    watcher = StallWatcher([SUB_SNAPSHOT], START, stall_minutes=15)
    watcher.record("unknown", START + 10 * MIN)
    assert watcher.status(START)[0]["last_package_utc"] is None


def test_notifier_called_for_alerts_and_errors_do_not_propagate(
    caplog: pytest.LogCaptureFixture,
) -> None:
    notifier = mock.Mock(side_effect=RuntimeError("boom"))
    watcher = StallWatcher([SUB_SNAPSHOT], START, stall_minutes=15, notifier=notifier)
    with caplog.at_level(logging.WARNING):
        messages = watcher.check(START + 16 * MIN)
    notifier.assert_called_once_with(messages[0])
    assert "Benachrichtigung fehlgeschlagen" in caplog.text


def test_telegram_notifier_posts_and_swallows_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    send = telegram_notifier("123:secret", "42")
    with mock.patch("urllib.request.urlopen") as urlopen:
        send("hallo")
    (request,), kwargs = urlopen.call_args
    assert request.full_url == "https://api.telegram.org/bot123:secret/sendMessage"
    assert json.loads(request.data) == {"chat_id": "42", "text": "hallo"}
    assert kwargs["timeout"] > 0

    with (
        caplog.at_level(logging.WARNING),
        mock.patch("urllib.request.urlopen", side_effect=OSError("123:secret")),
    ):
        send("hallo")
    assert "Telegram-Benachrichtigung fehlgeschlagen" in caplog.text
    assert "secret" not in caplog.text


def test_config_reads_stall_and_telegram_settings() -> None:
    config = load_receiver_config(
        {
            "AFIR_PUSH_TOKEN": TOKEN,
            "AFIR_PUSH_STALL_MINUTES": "30",
            "AFIR_PUSH_STALL_REMIND_HOURS": "0",
            "AFIR_ALERT_TELEGRAM_BOT_TOKEN": "bot",
            "AFIR_ALERT_TELEGRAM_CHAT_ID": "chat",
        }
    )
    assert config.push_stall_minutes == 30
    assert config.push_stall_remind_hours == 0
    assert config.alert_telegram_bot_token == "bot"
    assert config.alert_telegram_chat_id == "chat"

    defaults = load_receiver_config({"AFIR_PUSH_TOKEN": TOKEN})
    assert defaults.push_stall_minutes == 15
    assert defaults.push_stall_remind_hours == 6
    assert defaults.alert_telegram_bot_token == ""

    for bad in ("0", "-1", "abc"):
        with pytest.raises(ConfigError):
            load_receiver_config(
                {"AFIR_PUSH_TOKEN": TOKEN, "AFIR_PUSH_STALL_MINUTES": bad}
            )


def _server(
    tmp_path: Path, clock: _ManualClock, **config_kwargs: object
) -> ReceiverServer:
    config = ReceiverConfig(
        data_dir=tmp_path,
        subscriptions_file=tmp_path / "subscriptions.json",
        push_token=TOKEN,
        host="127.0.0.1",
        port=0,
        **config_kwargs,
    )
    return ReceiverServer(config, [SUB_SNAPSHOT, SUB_ENBW, SUB_PULL], now_ns=clock)


def _serve(server: ReceiverServer) -> threading.Thread:
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    return thread


def test_status_endpoint_tracks_packages_ignores_test_requests_and_hides_token(
    tmp_path: Path,
) -> None:
    clock = _ManualClock(START)
    server = _server(tmp_path, clock)
    thread = _serve(server)
    port = int(server.server_address[1])
    headers = {"Content-Type": "application/json"}
    server.check_stalls()  # the heartbeat thread runs this right after start
    try:
        clock.value = START + 10 * MIN
        _http_request(
            port,
            "POST",
            f"/push/{TOKEN}/{SUB_SNAPSHOT.subscription_id}",
            body=(FIXTURES_DIR / "dyn_snapshot.json").read_bytes(),
            headers=headers,
        )
        clock.value = START + 20 * MIN
        _http_request(
            port,
            "POST",
            f"/push/{TOKEN}/{SUB_ENBW.subscription_id}",
            body=(FIXTURES_DIR / "push_test_request.json").read_bytes(),
            headers=headers,
        )
        status, resp_headers, body = _http_request(port, "GET", "/status")
        health_status, _, health_body = _http_request(port, "GET", "/health")
    finally:
        server.shutdown()
        thread.join(timeout=5.0)
        server.server_close()

    assert status == 200
    assert resp_headers["content-type"] == "application/json"
    assert TOKEN not in body.decode("utf-8")
    entries = {e["offer_id"]: e for e in json.loads(body)["push"]}
    assert set(entries) == {SUB_SNAPSHOT.offer_id, SUB_ENBW.offer_id}
    assert entries[SUB_SNAPSHOT.offer_id] == {
        "operator": SUB_SNAPSHOT.operator,
        "offer_id": SUB_SNAPSHOT.offer_id,
        "last_package_utc": "2026-12-10T08:10:00+00:00",
        "stalled": False,
    }
    # The portal test request does not count: EnBW is stalled since start.
    assert entries[SUB_ENBW.offer_id]["last_package_utc"] is None
    assert entries[SUB_ENBW.offer_id]["stalled"] is True
    assert health_status == 200 and json.loads(health_body) == {"status": "ok"}


def test_server_without_telegram_settings_makes_no_network_calls(
    tmp_path: Path,
) -> None:
    clock = _ManualClock(START)
    server = _server(tmp_path, clock)
    server.check_stalls()
    try:
        clock.value = START + 16 * MIN
        with mock.patch("urllib.request.urlopen") as urlopen:
            messages = server.check_stalls()
    finally:
        server.server_close()
    assert len(messages) == 2
    urlopen.assert_not_called()


def test_server_with_telegram_settings_sends_alert(tmp_path: Path) -> None:
    clock = _ManualClock(START)
    server = _server(
        tmp_path,
        clock,
        alert_telegram_bot_token="bot",
        alert_telegram_chat_id="chat",
    )
    server.check_stalls()
    try:
        clock.value = START + 16 * MIN
        with mock.patch("urllib.request.urlopen") as urlopen:
            server.check_stalls()
    finally:
        server.server_close()
    assert urlopen.call_count == 2
