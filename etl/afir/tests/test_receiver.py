"""Tests for the AFIR HTTP push receiver (local ``127.0.0.1`` server + fixtures)."""

from __future__ import annotations

import errno
import gzip
import http.client
import json
import logging
import socket
import threading
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import pytest

from etl.afir.collector.config import ConfigError, Subscription
from etl.afir.collector.fetchlog import iter_fetchlog
from etl.afir.collector.raw import RawWrite, iter_raw
from etl.afir.receiver.app import (
    ReceiverConfig,
    ReceiverServer,
    _read_body,
    load_receiver_config,
    main,
    run_server,
)

FIXTURES_DIR = Path(__file__).parent / "fixtures"
TOKEN = "test-secret-token-0123456789abcdef"

EX_NS = "{http://datex2.eu/schema/3/exchangeInformation}"

SUB_SNAPSHOT = Subscription(
    offer_id="a0000000-0000-4000-8000-000000000001",
    subscription_id="1000001",
    kind="dyn",
    operator="example-operator-a",
    mode="push",
)
SUB_ENBW = Subscription(
    offer_id="offer-enbw-dyn",
    subscription_id="1000002",
    kind="dyn",
    operator="DE-ENBW-TEST",
    mode="push",
)
SUB_PULL = Subscription(
    offer_id="offer-stat-pull",
    subscription_id="1000003",
    kind="stat",
    operator="example-operator-s",
    mode="pull",
)


class _StepClockNs:
    """Deterministic nanosecond clock advancing by 1000 ns on every call."""

    def __init__(self, start_utc: datetime) -> None:
        self._current = int(start_utc.timestamp() * 1_000_000_000) + 123_456_789
        self._lock = threading.Lock()

    def __call__(self) -> int:
        with self._lock:
            value = self._current
            self._current += 1_000
            return value


@contextmanager
def _running_server(
    tmp_path: Path,
    subscriptions: list[Subscription] | None = None,
    *,
    max_body_bytes: int = 50 * 1024 * 1024,
    request_timeout_seconds: float = 5.0,
    heartbeat_seconds: float = 60.0,
    now_ns: _StepClockNs | None = None,
    append_raw_fn=None,
) -> Iterator[tuple[ReceiverServer, int]]:
    """Start a :class:`ReceiverServer` on an ephemeral ``127.0.0.1`` port.

    :param tmp_path: temporary data directory
    :param subscriptions: subscription list; defaults to ``[SUB_SNAPSHOT, SUB_ENBW]``
    :param max_body_bytes: body size limit for the test server
    :param request_timeout_seconds: per-connection socket timeout in seconds
    :param heartbeat_seconds: heartbeat interval in seconds
    :param now_ns: optional deterministic clock
    :param append_raw_fn: optional replacement raw writer
    :return: ``(server, port)`` tuple
    """
    subs = (
        [SUB_SNAPSHOT, SUB_ENBW, SUB_PULL] if subscriptions is None else subscriptions
    )
    clock = now_ns or _StepClockNs(
        datetime(2026, 12, 1, 8, 15, 30, tzinfo=timezone.utc)
    )
    config = ReceiverConfig(
        data_dir=tmp_path,
        subscriptions_file=tmp_path / "subscriptions.json",
        push_token=TOKEN,
        host="127.0.0.1",
        port=0,
        max_body_bytes=max_body_bytes,
        request_timeout_seconds=request_timeout_seconds,
        heartbeat_seconds=heartbeat_seconds,
    )
    kwargs: dict[str, object] = {"now_ns": clock}
    if append_raw_fn is not None:
        kwargs["append_raw_fn"] = append_raw_fn
    server = ReceiverServer(config, subs, **kwargs)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    try:
        yield server, int(server.server_address[1])
    finally:
        server.shutdown()
        thread.join(timeout=5.0)
        server.stop_heartbeat()
        server.server_close()


def _http_request(
    port: int,
    method: str,
    path: str,
    *,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """Perform one raw HTTP request against ``127.0.0.1:<port>``.

    Uses :mod:`http.client` so gzip-compressed responses are not auto-decoded
    and tests can verify both ``Content-Encoding: gzip`` and the compressed bytes.

    :param port: local TCP port
    :param method: HTTP method
    :param path: request path
    :param body: optional request body
    :param headers: optional request headers
    :return: ``(status, lowercased_headers, raw_body_bytes)``
    """
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        raw = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, raw
    finally:
        conn.close()


def _parse_ack(status: int, headers: dict[str, str], raw_body: bytes) -> ET.Element:
    """Assert HTTP 200 gzipped XML receipt and return the parsed XML root.

    :param status: HTTP status code
    :param headers: lowercased response headers
    :param raw_body: raw HTTP response body bytes
    :return: parsed root element of ``putSnapshotDataOutput``
    """
    assert status == 200
    assert headers["content-type"] == "text/xml"
    assert headers["content-encoding"] == "gzip"
    xml_bytes = gzip.decompress(raw_body)
    root = ET.fromstring(xml_bytes)
    assert root.tag == f"{EX_NS}putSnapshotDataOutput"
    return_status = root.find(f".//{EX_NS}returnStatus")
    assert return_status is not None and return_status.text == "ack"
    return root


def test_load_receiver_config_requires_token() -> None:
    with pytest.raises(ConfigError, match="AFIR_PUSH_TOKEN"):
        load_receiver_config({})
    with pytest.raises(ConfigError, match="AFIR_PUSH_TOKEN"):
        load_receiver_config({"AFIR_PUSH_TOKEN": "   "})


def test_load_receiver_config_rejects_invalid_port() -> None:
    with pytest.raises(ConfigError, match="AFIR_RECEIVER_PORT"):
        load_receiver_config({"AFIR_PUSH_TOKEN": TOKEN, "AFIR_RECEIVER_PORT": "abc"})
    with pytest.raises(ConfigError, match="AFIR_RECEIVER_PORT"):
        load_receiver_config({"AFIR_PUSH_TOKEN": TOKEN, "AFIR_RECEIVER_PORT": "70000"})


def test_main_returns_2_when_token_is_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("AFIR_PUSH_TOKEN", raising=False)
    subs_file = tmp_path / "subs.json"
    subs_file.write_text("[]", encoding="utf-8")
    monkeypatch.setenv("AFIR_SUBSCRIPTIONS_FILE", str(subs_file))

    assert main(["--data-dir", str(tmp_path)]) == 2


def test_health_endpoint_returns_200_and_unknown_get_returns_404(
    tmp_path: Path,
) -> None:
    with _running_server(tmp_path) as (_server, port):
        status, headers, body = _http_request(port, "GET", "/health")
        assert status == 200
        assert headers["content-type"] == "application/json"
        assert json.loads(body) == {"status": "ok"}

        status_404, _, _ = _http_request(port, "GET", "/not-found")
        assert status_404 == 404


@pytest.mark.parametrize(
    "fixture_name, content_encoding",
    [
        ("dyn_snapshot.json", None),
        ("dyn_snapshot.json.gz", "gzip"),
        ("dyn_snapshot.json.gz", None),
    ],
)
def test_valid_push_ungzip_and_gzip_stores_raw_and_returns_valid_ack(
    tmp_path: Path,
    fixture_name: str,
    content_encoding: str | None,
) -> None:
    payload = (FIXTURES_DIR / fixture_name).read_bytes()
    expected_plain = (FIXTURES_DIR / "dyn_snapshot.json").read_bytes()
    headers = {"Content-Type": "application/json"}
    if content_encoding:
        headers["Content-Encoding"] = content_encoding

    with _running_server(tmp_path) as (_server, port):
        status, resp_headers, raw_resp = _http_request(
            port, "POST", f"/push/{TOKEN}", body=payload, headers=headers
        )

    root = _parse_ack(status, resp_headers, raw_resp)
    proto = root.find(f".//{EX_NS}codedExchangeProtocol")
    ts = root.find(f".//{EX_NS}messageGenerationTimestamp")
    assert proto is not None and proto.text == "snapshotPull"
    assert ts is not None and ts.text == "2026-12-01T08:15:30.123+00:00"

    raw_file = (
        tmp_path
        / "raw/afir/dyn"
        / f"offer_id={SUB_SNAPSHOT.offer_id}"
        / "date=2026-12-01/08Z.jsonl.gz"
    )
    (record,) = iter_raw(raw_file)
    assert record["source"] == "push"
    assert record["seq"] == 1
    assert record["received_at"] == "2026-12-01T08:15:30.123456789+00:00"
    assert record["subscription_id"] == SUB_SNAPSHOT.subscription_id
    assert record["body"].encode("utf-8", "surrogateescape") == expected_plain


def test_path_subscription_id_maps_to_subscription_and_echoes_delta_protocol(
    tmp_path: Path,
) -> None:
    payload = (FIXTURES_DIR / "dyn_enbw_like.json").read_bytes()

    with _running_server(tmp_path) as (_server, port):
        status, resp_headers, raw_resp = _http_request(
            port,
            "POST",
            f"/push/{TOKEN}/{SUB_ENBW.subscription_id}",
            body=payload,
            headers={"Content-Type": "application/json"},
        )

    root = _parse_ack(status, resp_headers, raw_resp)
    proto = root.find(f".//{EX_NS}codedExchangeProtocol")
    assert proto is not None and proto.text == "deltaPull"

    raw_file = (
        tmp_path
        / "raw/afir/dyn"
        / f"offer_id={SUB_ENBW.offer_id}"
        / "date=2026-12-01/08Z.jsonl.gz"
    )
    (record,) = iter_raw(raw_file)
    assert record["subscription_id"] == SUB_ENBW.subscription_id
    assert record["source"] == "push"


def test_unknown_offer_is_stored_under_unknown_not_discarded(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    payload = (FIXTURES_DIR / "dyn_tesla_like.json").read_bytes()

    with caplog.at_level(logging.WARNING), _running_server(tmp_path) as (_server, port):
        status, resp_headers, raw_resp = _http_request(
            port,
            "POST",
            f"/push/{TOKEN}",
            body=payload,
            headers={"Content-Type": "application/json"},
        )

    _parse_ack(status, resp_headers, raw_resp)
    raw_file = tmp_path / "raw/afir/dyn/offer_id=unknown/date=2026-12-01/08Z.jsonl.gz"
    (record,) = iter_raw(raw_file)
    assert record["body"].encode("utf-8", "surrogateescape") == payload
    assert "offer_id=unknown" in caplog.text


def test_national_identifier_matches_unique_subscription_and_rejects_ambiguous(
    tmp_path: Path,
) -> None:
    doc = json.loads((FIXTURES_DIR / "dyn_enbw_like.json").read_text(encoding="utf-8"))
    pub = doc["messageContainer"]["payload"][0][
        "aegiEnergyInfrastructureStatusPublication"
    ]
    pub["publicationCreator"]["nationalIdentifier"] = "DE-ENBW-TEST"
    payload = json.dumps(doc).encode("utf-8")

    with _running_server(tmp_path) as (_server, port):
        status, resp_headers, raw_resp = _http_request(
            port,
            "POST",
            f"/push/{TOKEN}",
            body=payload,
            headers={"Content-Type": "application/json"},
        )

    _parse_ack(status, resp_headers, raw_resp)
    raw_file = (
        tmp_path
        / "raw/afir/dyn"
        / f"offer_id={SUB_ENBW.offer_id}"
        / "date=2026-12-01/08Z.jsonl.gz"
    )
    assert len(list(iter_raw(raw_file))) == 1

    # Two push subscriptions with the same operator -> ambiguous, falls back to unknown.
    dup_a = Subscription("offer-dup-a", "2000001", "dyn", "DE-ENBW-TEST", "push")
    dup_b = Subscription("offer-dup-b", "2000002", "dyn", "DE-ENBW-TEST", "push")
    ambiguous_dir = tmp_path / "ambiguous"
    with _running_server(ambiguous_dir, [dup_a, dup_b]) as (_server, port):
        status, resp_headers, raw_resp = _http_request(
            port,
            "POST",
            f"/push/{TOKEN}",
            body=payload,
            headers={"Content-Type": "application/json"},
        )

    _parse_ack(status, resp_headers, raw_resp)
    unknown_file = (
        ambiguous_dir / "raw/afir/dyn/offer_id=unknown/date=2026-12-01/08Z.jsonl.gz"
    )
    assert len(list(iter_raw(unknown_file))) == 1


def test_xml_payload_is_stored_as_text_and_protocol_echoed(tmp_path: Path) -> None:
    xml_body = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<mc:messageContainer xmlns:mc="http://datex2.eu/schema/3/messageContainer" '
        b'xmlns:ex="http://datex2.eu/schema/3/exchangeInformation">'
        b"<mc:payload><pub>"
        b"<publicationCreator><nationalIdentifier>DE-ENBW-TEST</nationalIdentifier>"
        b"</publicationCreator>"
        b"</pub></mc:payload>"
        b"<ex:exchangeInformation><ex:exchangeContext>"
        b"<ex:codedExchangeProtocol>deltaPush</ex:codedExchangeProtocol>"
        b"</ex:exchangeContext></ex:exchangeInformation>"
        b"</mc:messageContainer>"
    )

    with _running_server(tmp_path) as (_server, port):
        status, resp_headers, raw_resp = _http_request(
            port,
            "POST",
            f"/push/{TOKEN}",
            body=gzip.compress(xml_body),
            headers={"Content-Type": "text/xml", "Content-Encoding": "gzip"},
        )

    root = _parse_ack(status, resp_headers, raw_resp)
    proto = root.find(f".//{EX_NS}codedExchangeProtocol")
    assert proto is not None and proto.text == "deltaPush"

    raw_file = (
        tmp_path
        / "raw/afir/dyn"
        / f"offer_id={SUB_ENBW.offer_id}"
        / "date=2026-12-01/08Z.jsonl.gz"
    )
    (record,) = iter_raw(raw_file)
    assert record["content_type"] == "text/xml"
    assert record["body"].encode("utf-8") == xml_body


@pytest.mark.parametrize(
    "bad_path",
    [
        "/push/wrong-token",
        "/push/wrong-token/1000001",
        "/push/",
        "/push",
        "/push//1000001",
        f"/push/{TOKEN}/1000001/extra",
        "/other",
    ],
)
def test_wrong_or_missing_token_returns_404_without_reading_body(
    tmp_path: Path, bad_path: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG), _running_server(tmp_path) as (_server, port):
        # Advertise a 10 GB body and send zero bytes: if the server tried to
        # read the body before rejecting the token, this request would hang.
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2.0)
        try:
            conn.putrequest("POST", bad_path)
            conn.putheader("Content-Length", str(10 * 1024 * 1024 * 1024))
            conn.endheaders()
            resp = conn.getresponse()
            resp.read()
            assert resp.status == 404
        finally:
            conn.close()

    assert not (tmp_path / "raw").exists()
    assert TOKEN not in caplog.text


def test_broken_json_is_still_stored_acked_and_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    broken = b'{"messageContainer": [unterminated'

    with caplog.at_level(logging.WARNING), _running_server(tmp_path) as (_server, port):
        status, resp_headers, raw_resp = _http_request(
            port,
            "POST",
            f"/push/{TOKEN}/{SUB_ENBW.subscription_id}",
            body=broken,
            headers={"Content-Type": "application/json"},
        )

    root = _parse_ack(status, resp_headers, raw_resp)
    proto = root.find(f".//{EX_NS}codedExchangeProtocol")
    assert proto is not None and proto.text == "snapshotPush"

    raw_file = (
        tmp_path
        / "raw/afir/dyn"
        / f"offer_id={SUB_ENBW.offer_id}"
        / "date=2026-12-01/08Z.jsonl.gz"
    )
    (record,) = iter_raw(raw_file)
    assert record["body"] == broken.decode("utf-8")
    assert "invalid" in caplog.text.lower()


def test_write_error_returns_500_logs_loudly_and_does_not_increment_heartbeat(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    def _disk_full(*_args, **_kwargs) -> RawWrite:
        raise OSError(errno.ENOSPC, "No space left on device")

    payload = (FIXTURES_DIR / "dyn_snapshot.json").read_bytes()

    with (
        caplog.at_level(logging.ERROR),
        _running_server(tmp_path, append_raw_fn=_disk_full) as (server, port),
    ):
        status, _, _ = _http_request(
            port,
            "POST",
            f"/push/{TOKEN}/{SUB_SNAPSHOT.subscription_id}",
            body=payload,
            headers={"Content-Type": "application/json"},
        )
        hb_path = server.flush_heartbeat()

    assert status == 500
    assert "No space left on device" in caplog.text
    assert TOKEN not in caplog.text
    assert SUB_SNAPSHOT.subscription_id not in caplog.text
    (hb_line,) = iter_fetchlog(hb_path)
    assert hb_line["packages"][SUB_SNAPSHOT.offer_id] == 0


def test_body_size_limit_rejects_raw_and_gzip_bomb_with_413(tmp_path: Path) -> None:
    limit = 1024
    oversized_plain = b"x" * (limit + 1)
    # Highly compressible payload: small on the wire, exceeds limit after gunzip.
    gzip_bomb = gzip.compress(b"a" * (limit * 10))
    assert len(gzip_bomb) < limit

    with _running_server(tmp_path, max_body_bytes=limit) as (_server, port):
        status_raw, _, _ = _http_request(
            port,
            "POST",
            f"/push/{TOKEN}/{SUB_ENBW.subscription_id}",
            body=oversized_plain,
            headers={"Content-Type": "application/json"},
        )
        status_bomb, _, _ = _http_request(
            port,
            "POST",
            f"/push/{TOKEN}/{SUB_ENBW.subscription_id}",
            body=gzip_bomb,
            headers={"Content-Type": "application/json", "Content-Encoding": "gzip"},
        )

    assert status_raw == 413
    assert status_bomb == 413
    assert not (tmp_path / "raw").exists()


def test_chunked_transfer_encoding_is_accepted_and_bounded(tmp_path: Path) -> None:
    payload = (FIXTURES_DIR / "dyn_enbw_like.json").read_bytes()
    mid = len(payload) // 2
    chunked = (
        f"{mid:x}\r\n".encode("ascii")
        + payload[:mid]
        + b"\r\n"
        + f"{len(payload) - mid:x}\r\n".encode("ascii")
        + payload[mid:]
        + b"\r\n0\r\n\r\n"
    )

    with _running_server(tmp_path) as (_server, port):
        status, resp_headers, raw_resp = _http_request(
            port,
            "POST",
            f"/push/{TOKEN}/{SUB_ENBW.subscription_id}",
            body=chunked,
            headers={
                "Content-Type": "application/json",
                "Transfer-Encoding": "chunked",
            },
        )

    _parse_ack(status, resp_headers, raw_resp)
    raw_file = (
        tmp_path
        / "raw/afir/dyn"
        / f"offer_id={SUB_ENBW.offer_id}"
        / "date=2026-12-01/08Z.jsonl.gz"
    )
    (record,) = iter_raw(raw_file)
    assert record["body"].encode("utf-8", "surrogateescape") == payload


def test_invalid_content_length_returns_400() -> None:
    import io

    with pytest.raises(Exception, match="Content-Length"):
        _read_body(io.BytesIO(b""), {"Content-Length": "not-a-number"}, 1024)


def test_parallel_pushes_get_unique_sequences_and_intact_gzip(tmp_path: Path) -> None:
    payload = (FIXTURES_DIR / "dyn_enbw_like.json").read_bytes()
    total_requests = 16

    with _running_server(tmp_path) as (_server, port):

        def _send(_idx: int) -> int:
            status, resp_headers, raw_resp = _http_request(
                port,
                "POST",
                f"/push/{TOKEN}/{SUB_ENBW.subscription_id}",
                body=payload,
                headers={"Content-Type": "application/json"},
            )
            _parse_ack(status, resp_headers, raw_resp)
            return status

        with ThreadPoolExecutor(max_workers=8) as pool:
            statuses = list(pool.map(_send, range(total_requests)))

    assert statuses == [200] * total_requests
    raw_file = (
        tmp_path
        / "raw/afir/dyn"
        / f"offer_id={SUB_ENBW.offer_id}"
        / "date=2026-12-01/08Z.jsonl.gz"
    )
    records = list(iter_raw(raw_file))
    assert len(records) == total_requests
    assert {r["seq"] for r in records} == set(range(1, total_requests + 1))
    # Every received_at timestamp must carry 9 nanosecond digits in UTC.
    for rec in records:
        frac = rec["received_at"].split(".")[1].split("+")[0]
        assert len(frac) == 9 and frac.isdigit()


def test_heartbeat_reports_counts_and_resets_every_minute(tmp_path: Path) -> None:
    payload = (FIXTURES_DIR / "dyn_enbw_like.json").read_bytes()

    with _running_server(tmp_path) as (server, port):
        for _ in range(2):
            status, resp_headers, raw_resp = _http_request(
                port,
                "POST",
                f"/push/{TOKEN}/{SUB_ENBW.subscription_id}",
                body=payload,
                headers={"Content-Type": "application/json"},
            )
            _parse_ack(status, resp_headers, raw_resp)

        t1 = datetime(2026, 12, 1, 8, 16, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 12, 1, 8, 17, 0, tzinfo=timezone.utc)
        hb1 = server.flush_heartbeat(t1)
        hb2 = server.flush_heartbeat(t2)

    assert hb1 == hb2 == tmp_path / "raw/afir/fetchlog/date=2026-12-01/08Z.jsonl"
    lines = list(iter_fetchlog(hb1))
    assert lines == [
        {
            "run_at": "2026-12-01T08:16:00.000+00:00",
            "source": "receiver",
            "alive": True,
            "packages": {
                SUB_SNAPSHOT.offer_id: 0,
                SUB_ENBW.offer_id: 2,
            },
        },
        {
            "run_at": "2026-12-01T08:17:00.000+00:00",
            "source": "receiver",
            "alive": True,
            "packages": {
                SUB_SNAPSHOT.offer_id: 0,
                SUB_ENBW.offer_id: 0,
            },
        },
    ]


def test_run_server_emits_background_heartbeat_and_stops_cleanly(
    tmp_path: Path,
) -> None:
    config = ReceiverConfig(
        data_dir=tmp_path,
        subscriptions_file=tmp_path / "subscriptions.json",
        push_token=TOKEN,
        host="127.0.0.1",
        port=0,
        heartbeat_seconds=0.05,
    )
    stop_event = threading.Event()
    server_thread = threading.Thread(
        target=run_server,
        args=(config, [SUB_ENBW]),
        kwargs={"stop_event": stop_event},
        daemon=True,
    )
    server_thread.start()
    try:
        # Wait briefly for at least two heartbeat lines to be written.
        deadline = threading.Event()
        deadline.wait(0.2)
    finally:
        stop_event.set()
        server_thread.join(timeout=5.0)

    assert not server_thread.is_alive()
    fetchlog_files = sorted((tmp_path / "raw/afir/fetchlog").rglob("*.jsonl"))
    assert len(fetchlog_files) >= 1
    lines = [line for path in fetchlog_files for line in iter_fetchlog(path)]
    assert len(lines) >= 2
    assert all(
        line["source"] == "receiver"
        and line["alive"] is True
        and line["packages"] == {SUB_ENBW.offer_id: 0}
        for line in lines
    )


def test_corrupt_gzip_is_stored_raw_with_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    corrupt = b"\x1f\x8bnot-actually-gzip"

    with caplog.at_level(logging.WARNING), _running_server(tmp_path) as (_server, port):
        status, resp_headers, raw_resp = _http_request(
            port,
            "POST",
            f"/push/{TOKEN}/{SUB_ENBW.subscription_id}",
            body=corrupt,
            headers={"Content-Type": "application/json", "Content-Encoding": "gzip"},
        )

    _parse_ack(status, resp_headers, raw_resp)
    raw_file = (
        tmp_path
        / "raw/afir/dyn"
        / f"offer_id={SUB_ENBW.offer_id}"
        / "date=2026-12-01/08Z.jsonl.gz"
    )
    (record,) = iter_raw(raw_file)
    assert record["body"].encode("utf-8", "surrogateescape") == corrupt
    assert "gunzip" in caplog.text.lower()


def test_oversized_chunked_body_returns_413(tmp_path: Path) -> None:
    limit = 64
    chunk = b"x" * (limit + 1)
    chunked = f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n0\r\n\r\n"

    with _running_server(tmp_path, max_body_bytes=limit) as (_server, port):
        status, _, _ = _http_request(
            port,
            "POST",
            f"/push/{TOKEN}/{SUB_ENBW.subscription_id}",
            body=chunked,
            headers={
                "Content-Type": "application/json",
                "Transfer-Encoding": "chunked",
            },
        )

    assert status == 413
    assert not (tmp_path / "raw").exists()


def test_dynamic_push_does_not_route_to_static_subscription(tmp_path: Path) -> None:
    doc = json.loads((FIXTURES_DIR / "dyn_enbw_like.json").read_text(encoding="utf-8"))
    pub = doc["messageContainer"]["payload"][0][
        "aegiEnergyInfrastructureStatusPublication"
    ]
    pub["publicationCreator"]["nationalIdentifier"] = SUB_PULL.operator
    payload = json.dumps(doc).encode("utf-8")

    with _running_server(tmp_path) as (_server, port):
        status, resp_headers, raw_resp = _http_request(
            port,
            "POST",
            f"/push/{TOKEN}",
            body=payload,
            headers={"Content-Type": "application/json"},
        )

    _parse_ack(status, resp_headers, raw_resp)
    assert not (tmp_path / "raw/afir/stat").exists()
    raw_file = tmp_path / "raw/afir/dyn/offer_id=unknown/date=2026-12-01/08Z.jsonl.gz"
    assert len(list(iter_raw(raw_file))) == 1


def test_malformed_xml_is_stored_raw_and_xml_table_reference_resolves_offer(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    broken_xml = b"<broken"
    valid_xml = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b"<messageContainer>"
        b"<payload><pub>"
        + f'<tableReference id="{SUB_SNAPSHOT.offer_id}"/>'.encode("ascii")
        + b"</pub></payload>"
        b"</messageContainer>"
    )

    with caplog.at_level(logging.WARNING), _running_server(tmp_path) as (_server, port):
        status_bad, headers_bad, resp_bad = _http_request(
            port,
            "POST",
            f"/push/{TOKEN}/{SUB_ENBW.subscription_id}",
            body=broken_xml,
            headers={"Content-Type": "text/xml"},
        )
        status_ok, headers_ok, resp_ok = _http_request(
            port,
            "POST",
            f"/push/{TOKEN}",
            body=valid_xml,
            headers={"Content-Type": "text/xml"},
        )

    root_bad = _parse_ack(status_bad, headers_bad, resp_bad)
    proto_bad = root_bad.find(f".//{EX_NS}codedExchangeProtocol")
    assert proto_bad is not None and proto_bad.text == "snapshotPush"
    assert "xml payload is malformed" in caplog.text.lower()

    _parse_ack(status_ok, headers_ok, resp_ok)

    enbw_raw = (
        tmp_path
        / "raw/afir/dyn"
        / f"offer_id={SUB_ENBW.offer_id}"
        / "date=2026-12-01/08Z.jsonl.gz"
    )
    (bad_record,) = iter_raw(enbw_raw)
    assert bad_record["body"].encode("utf-8", "surrogateescape") == broken_xml

    snapshot_raw = (
        tmp_path
        / "raw/afir/dyn"
        / f"offer_id={SUB_SNAPSHOT.offer_id}"
        / "date=2026-12-01/08Z.jsonl.gz"
    )
    (ok_record,) = iter_raw(snapshot_raw)
    assert ok_record["subscription_id"] == SUB_SNAPSHOT.subscription_id


def test_request_timeout_returns_408(tmp_path: Path) -> None:
    with _running_server(tmp_path, request_timeout_seconds=0.1) as (_server, port):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2.0)
        try:
            conn.putrequest("POST", f"/push/{TOKEN}")
            conn.putheader("Content-Length", "100")
            conn.endheaders()
            resp = conn.getresponse()
            resp.read()
            assert resp.status == 408
        finally:
            conn.close()

    assert not (tmp_path / "raw").exists()


def test_missing_content_type_stored_as_none(tmp_path: Path) -> None:
    payload = (FIXTURES_DIR / "dyn_enbw_like.json").read_bytes()

    with _running_server(tmp_path) as (_server, port):
        status, resp_headers, raw_resp = _http_request(
            port,
            "POST",
            f"/push/{TOKEN}/{SUB_ENBW.subscription_id}",
            body=payload,
            headers={},
        )

    _parse_ack(status, resp_headers, raw_resp)
    raw_file = (
        tmp_path
        / "raw/afir/dyn"
        / f"offer_id={SUB_ENBW.offer_id}"
        / "date=2026-12-01/08Z.jsonl.gz"
    )
    (record,) = iter_raw(raw_file)
    assert record["content_type"] is None


def test_non_ascii_token_returns_404(tmp_path: Path) -> None:
    with _running_server(tmp_path) as (_server, port):
        with socket.create_connection(("127.0.0.1", port), timeout=2.0) as sock:
            sock.sendall(
                b"POST /push/\xfc HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Length: 10737418240\r\n\r\n"
            )
            status_line = sock.recv(1024).split(b"\r\n", 1)[0]

    assert status_line == b"HTTP/1.1 404 Not Found"
    assert not (tmp_path / "raw").exists()


@pytest.mark.parametrize("content_encoding", [None, "gzip"])
def test_portal_test_request_is_acked_but_not_stored_or_counted(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    content_encoding: str | None,
) -> None:
    payload = (FIXTURES_DIR / "push_test_request.json").read_bytes()
    headers = {"Content-Type": "application/json"}
    if content_encoding:
        payload = gzip.compress(payload, mtime=0)
        headers["Content-Encoding"] = content_encoding

    with caplog.at_level(logging.INFO), _running_server(tmp_path) as (server, port):
        status, resp_headers, raw_resp = _http_request(
            port,
            "POST",
            f"/push/{TOKEN}/{SUB_SNAPSHOT.subscription_id}",
            body=payload,
            headers=headers,
        )
        heartbeat_path = server.flush_heartbeat(
            datetime(2026, 12, 1, 8, 16, tzinfo=timezone.utc)
        )

    _parse_ack(status, resp_headers, raw_resp)
    assert not (tmp_path / "raw/afir/dyn").exists()
    (line,) = iter_fetchlog(heartbeat_path)
    assert line["packages"] == {SUB_SNAPSHOT.offer_id: 0, SUB_ENBW.offer_id: 0}
    assert "Mobilithek-Testanfrage quittiert, nicht gespeichert" in caplog.text
    assert TOKEN not in caplog.text
    assert SUB_SNAPSHOT.subscription_id not in caplog.text
