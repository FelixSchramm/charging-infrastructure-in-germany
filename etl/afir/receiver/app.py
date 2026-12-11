"""HTTP push receiver for dynamic AFIR DATEX II v3 packages (#96).

Accepts gzip-compressed or plain DATEX II v3 packages pushed by the Mobilithek,
stores each payload unchanged via :func:`etl.afir.collector.raw.append_raw`
**before** acknowledging, and responds with a gzip-compressed XML
``putSnapshotDataOutput`` receipt (``returnStatus = ack``).

Uses the Python standard library :class:`http.server.ThreadingHTTPServer` so
the container needs no extra runtime dependencies; Tailscale Funnel (#95)
terminates TLS on the host and forwards the public ``/push`` path to the
receiver, which is published on the host loopback interface only.
"""

from __future__ import annotations

import argparse
import gzip
import hmac
import io
import json
import logging
import math
import os
import signal
import threading
import time
import xml.etree.ElementTree as ET
import zlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import FrameType
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

from etl.afir.collector.client import FetchResult
from etl.afir.collector.config import (
    DEFAULT_DATA_DIR,
    DEFAULT_SUBSCRIPTIONS_FILE,
    ConfigError,
    Subscription,
    load_subscriptions,
)
from etl.afir.collector.fetchlog import append_receiver_heartbeat
from etl.afir.collector.raw import RawWrite, append_raw
from etl.afir.parser.connection_check import (
    TEST_REQUEST_MARKER,
    is_mobilithek_test_request,
)
from etl.afir.receiver.stall import (
    DEFAULT_REMIND_HOURS,
    DEFAULT_STALL_MINUTES,
    StallWatcher,
    telegram_notifier,
)

logger = logging.getLogger(__name__)

DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8080
DEFAULT_MAX_BODY_BYTES = 50 * 1024 * 1024
DEFAULT_REQUEST_TIMEOUT_SECONDS = 30.0
DEFAULT_HEARTBEAT_SECONDS = 60.0
DEFAULT_CODED_EXCHANGE_PROTOCOL = "snapshotPush"
UNKNOWN_OFFER_ID = "unknown"

_GZIP_MAGIC = b"\x1f\x8b"
_READ_CHUNK_BYTES = 64 * 1024

NowNs = Callable[[], int]
RawAppender = Callable[..., RawWrite]


class _BadRequest(Exception):
    """Raised when an incoming HTTP request has malformed framing."""


class _PayloadTooLarge(Exception):
    """Raised when a raw or decompressed push body exceeds the size limit."""


@dataclass(frozen=True)
class ReceiverConfig:
    """Settings of the AFIR push receiver resolved from environment or CLI.

    :param data_dir: directory for raw data and fetch logs
    :param subscriptions_file: path of the private subscription list
    :param push_token: shared secret expected in ``/push/<token>``
    :param host: bind address for the HTTP server
    :param port: TCP port for the HTTP server (``0`` selects an ephemeral port)
    :param max_body_bytes: maximum allowed size for raw and decompressed bodies
    :param request_timeout_seconds: per-connection socket read/write timeout
    :param heartbeat_seconds: interval between fetchlog heartbeats in seconds
    :param push_stall_minutes: minutes without packages before a push stall is
        reported (#153)
    :param push_stall_remind_hours: repeat the stall warning every N hours;
        ``0`` disables reminders
    :param alert_telegram_bot_token: optional Telegram bot token for stall alerts
    :param alert_telegram_chat_id: optional Telegram chat id for stall alerts
    """

    data_dir: Path
    subscriptions_file: Path
    push_token: str
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES
    request_timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS
    heartbeat_seconds: float = DEFAULT_HEARTBEAT_SECONDS
    push_stall_minutes: float = DEFAULT_STALL_MINUTES
    push_stall_remind_hours: float = DEFAULT_REMIND_HOURS
    alert_telegram_bot_token: str = ""
    alert_telegram_chat_id: str = ""


@dataclass(frozen=True)
class _PayloadInfo:
    """Metadata extracted from a pushed DATEX II v3 payload.

    :param coded_exchange_protocol: exchange protocol echoed in the ack XML
    :param national_identifier: ``publicationCreator.nationalIdentifier`` if present
    :param table_references: ``tableReference`` ``idG``/``id`` values if present
    :param is_test_request: package is the portal's "Verbindung testen" request
    """

    coded_exchange_protocol: str = DEFAULT_CODED_EXCHANGE_PROTOCOL
    national_identifier: str | None = None
    table_references: tuple[str, ...] = ()
    is_test_request: bool = False


def _env_text(env: Mapping[str, str], name: str, default: str) -> str:
    """Read a stripped environment value; blank counts as unset.

    :param env: environment mapping
    :param name: variable name
    :param default: fallback when unset or blank
    :return: stripped value or ``default``
    """
    return env.get(name, "").strip() or default


def _env_non_negative_float(env: Mapping[str, str], name: str, default: float) -> float:
    """Read a non-negative float from the environment; blank counts as unset.

    :param env: environment mapping
    :param name: variable name
    :param default: fallback when unset or blank
    :return: parsed value
    :raises ConfigError: if the value is not a number or negative
    """
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from None
    if not math.isfinite(value) or value < 0:
        raise ConfigError(f"{name} must be a non-negative number, got {raw!r}")
    return value


def load_receiver_config(
    env: Mapping[str, str] | None = None,
    *,
    data_dir: Path | None = None,
    host: str | None = None,
    port: int | None = None,
) -> ReceiverConfig:
    """Resolve receiver settings from ``AFIR_*`` environment variables.

    ``AFIR_PUSH_TOKEN`` is mandatory so the service never starts unprotected.

    :param env: environment mapping; defaults to ``os.environ``
    :param data_dir: optional ``--data-dir`` CLI override
    :param host: optional ``--host`` CLI override
    :param port: optional ``--port`` CLI override
    :return: validated receiver configuration
    :raises ConfigError: if ``AFIR_PUSH_TOKEN`` is missing or the port is invalid
    """
    source = os.environ if env is None else env
    push_token = source.get("AFIR_PUSH_TOKEN", "").strip()
    if not push_token:
        raise ConfigError("AFIR_PUSH_TOKEN must be set and non-empty")

    if port is None:
        raw_port = _env_text(source, "AFIR_RECEIVER_PORT", str(DEFAULT_PORT))
        try:
            resolved_port = int(raw_port)
        except ValueError:
            raise ConfigError(
                f"AFIR_RECEIVER_PORT must be an integer, got {raw_port!r}"
            ) from None
    else:
        resolved_port = port
    if not (0 <= resolved_port <= 65535):
        raise ConfigError(
            f"AFIR_RECEIVER_PORT must be between 0 and 65535, got {resolved_port}"
        )

    stall_minutes = _env_non_negative_float(
        source, "AFIR_PUSH_STALL_MINUTES", DEFAULT_STALL_MINUTES
    )
    if stall_minutes <= 0:
        raise ConfigError("AFIR_PUSH_STALL_MINUTES must be greater than 0")

    return ReceiverConfig(
        data_dir=data_dir
        or Path(_env_text(source, "AFIR_DATA_DIR", str(DEFAULT_DATA_DIR))),
        subscriptions_file=Path(
            _env_text(
                source, "AFIR_SUBSCRIPTIONS_FILE", str(DEFAULT_SUBSCRIPTIONS_FILE)
            )
        ),
        push_token=push_token,
        host=host or _env_text(source, "AFIR_RECEIVER_HOST", DEFAULT_HOST),
        port=resolved_port,
        push_stall_minutes=stall_minutes,
        push_stall_remind_hours=_env_non_negative_float(
            source, "AFIR_PUSH_STALL_REMIND_HOURS", DEFAULT_REMIND_HOURS
        ),
        alert_telegram_bot_token=source.get(
            "AFIR_ALERT_TELEGRAM_BOT_TOKEN", ""
        ).strip(),
        alert_telegram_chat_id=source.get("AFIR_ALERT_TELEGRAM_CHAT_ID", "").strip(),
    )


def _format_received_at(ts_ns: int) -> tuple[datetime, str]:
    """Convert epoch nanoseconds to a UTC ``datetime`` and nanosecond ISO text.

    :param ts_ns: nanoseconds since the Unix epoch (UTC)
    :return: ``(dt_utc, iso_ns)`` where ``iso_ns`` has 9 fractional digits
    """
    seconds, nanos = divmod(ts_ns, 1_000_000_000)
    dt_utc = datetime.fromtimestamp(seconds, tz=timezone.utc).replace(
        microsecond=nanos // 1_000
    )
    iso_ns = f"{dt_utc:%Y-%m-%dT%H:%M:%S}.{nanos:09d}+00:00"
    return dt_utc, iso_ns


def _parse_push_path(raw_path: str, expected_token: str) -> tuple[bool, str | None]:
    """Validate ``/push/<token>`` or ``/push/<token>/<subscription_id>``.

    :param raw_path: raw HTTP request target (may contain a query string)
    :param expected_token: secret token from ``AFIR_PUSH_TOKEN``
    :return: ``(authorized, path_subscription_id)``
    """
    path = urlsplit(raw_path).path
    if len(path) > 1 and path.endswith("/"):
        path = path[:-1]
    parts = path.split("/")
    if len(parts) not in (3, 4) or parts[0] != "" or parts[1] != "push":
        return False, None
    token = parts[2]
    if not token or not hmac.compare_digest(
        token.encode("utf-8"), expected_token.encode("utf-8")
    ):
        return False, None
    if len(parts) == 4:
        sub_id = parts[3]
        if not sub_id:
            return False, None
        return True, sub_id
    return True, None


def _read_exact(stream: io.BufferedIOBase, length: int) -> bytes:
    """Read exactly ``length`` bytes from a socket stream.

    :param stream: readable HTTP body stream
    :param length: number of bytes expected
    :return: read bytes
    :raises _BadRequest: if the peer closes the connection early
    """
    chunks: list[bytes] = []
    remaining = length
    while remaining > 0:
        chunk = stream.read(min(remaining, _READ_CHUNK_BYTES))
        if not chunk:
            raise _BadRequest("truncated request body")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _read_chunked(stream: io.BufferedIOBase, max_body_bytes: int) -> bytes:
    """Read an HTTP/1.1 ``Transfer-Encoding: chunked`` body up to a byte limit.

    :param stream: readable HTTP body stream
    :param max_body_bytes: maximum total payload bytes allowed
    :return: assembled body bytes
    :raises _PayloadTooLarge: if cumulative bytes exceed ``max_body_bytes``
    :raises _BadRequest: if chunk framing is malformed
    """
    chunks: list[bytes] = []
    total = 0
    while True:
        size_line = stream.readline(1024)
        if not size_line or not size_line.endswith(b"\n"):
            raise _BadRequest("malformed chunked header")
        size_token = size_line.split(b";", 1)[0].strip()
        try:
            chunk_size = int(size_token, 16)
        except ValueError:
            raise _BadRequest("invalid chunk size") from None
        if chunk_size < 0:
            raise _BadRequest("negative chunk size")
        if chunk_size == 0:
            # Consume optional trailers up to the terminating blank line.
            while True:
                trailer = stream.readline(4096)
                if trailer in (b"", b"\r\n", b"\n"):
                    break
            return b"".join(chunks)
        total += chunk_size
        if total > max_body_bytes:
            raise _PayloadTooLarge("chunked request body exceeds size limit")
        chunks.append(_read_exact(stream, chunk_size))
        ending = stream.readline(4)
        if ending not in (b"\r\n", b"\n"):
            raise _BadRequest("missing chunk terminator")


def _read_body(
    stream: io.BufferedIOBase, headers: Mapping[str, str], max_body_bytes: int
) -> bytes:
    """Read the request body respecting ``max_body_bytes``.

    :param stream: readable HTTP body stream
    :param headers: incoming HTTP headers
    :param max_body_bytes: maximum allowed raw body size
    :return: raw request body bytes (possibly empty)
    :raises _PayloadTooLarge: if ``Content-Length`` or chunked stream exceeds limit
    :raises _BadRequest: if framing headers are invalid or body is truncated
    """
    transfer_encoding = headers.get("Transfer-Encoding", "")
    if "chunked" in transfer_encoding.lower():
        return _read_chunked(stream, max_body_bytes)

    raw_length = headers.get("Content-Length")
    if raw_length is None:
        return b""
    try:
        content_length = int(raw_length.strip())
    except ValueError:
        raise _BadRequest("invalid Content-Length header") from None
    if content_length < 0:
        raise _BadRequest("negative Content-Length header")
    if content_length > max_body_bytes:
        raise _PayloadTooLarge("request body exceeds size limit")
    if content_length == 0:
        return b""
    return _read_exact(stream, content_length)


def _maybe_gunzip(raw_body: bytes, content_encoding: str, max_body_bytes: int) -> bytes:
    """Decompress a gzip-encoded push body with zip-bomb protection.

    Detects gzip via ``Content-Encoding`` or the gzip magic bytes ``1f 8b``.
    If decompression fails on corrupt data, logs a warning and returns
    ``raw_body`` unchanged so raw bytes are still preserved.

    :param raw_body: raw request body bytes
    :param content_encoding: ``Content-Encoding`` header value
    :param max_body_bytes: maximum allowed decompressed size in bytes
    :return: decompressed bytes (or ``raw_body`` if plain or corrupt gzip)
    :raises _PayloadTooLarge: if decompressed bytes exceed ``max_body_bytes``
    """
    encodings = {
        part.strip().lower() for part in content_encoding.split(",") if part.strip()
    }
    is_gzip = bool(encodings & {"gzip", "x-gzip"}) or raw_body.startswith(_GZIP_MAGIC)
    if not is_gzip or not raw_body:
        return raw_body

    try:
        with gzip.GzipFile(fileobj=io.BytesIO(raw_body)) as gz:
            decompressed = gz.read(max_body_bytes + 1)
    except (OSError, EOFError, zlib.error) as exc:
        logger.warning(
            "Failed to gunzip push body (%s); storing raw bytes unchanged", exc
        )
        return raw_body

    if len(decompressed) > max_body_bytes:
        raise _PayloadTooLarge("decompressed body exceeds size limit")
    return decompressed


def _local_name(tag: str) -> str:
    """Strip an XML namespace prefix in ``{ns}local`` notation.

    :param tag: ElementTree tag string
    :return: local element name
    """
    return tag.rsplit("}", 1)[-1]


def _inspect_xml(body: bytes) -> _PayloadInfo:
    """Extract exchange protocol and offer hints from a DATEX II v3 XML body.

    :param body: raw XML bytes
    :return: extracted payload metadata (defaults on parse error)
    """
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        logger.warning(
            "Push XML payload is malformed (%s); storing raw body unchanged", exc
        )
        return _PayloadInfo()

    protocol = DEFAULT_CODED_EXCHANGE_PROTOCOL
    national_identifier: str | None = None
    table_refs: list[str] = []
    is_test_request = False

    for elem in root.iter():
        name = _local_name(elem.tag)
        if (
            name == "genericPublicationName"
            and (elem.text or "").strip() == TEST_REQUEST_MARKER
        ):
            is_test_request = True
        elif name == "codedExchangeProtocol":
            text = (elem.text or "").strip()
            if not text:
                for child in elem:
                    if _local_name(child.tag) == "value" and (child.text or "").strip():
                        text = (child.text or "").strip()
                        break
            if text:
                protocol = text
        elif name == "publicationCreator" and national_identifier is None:
            for child in elem:
                if _local_name(child.tag) == "nationalIdentifier":
                    text = (child.text or "").strip()
                    if text:
                        national_identifier = text
                        break
        elif name == "tableReference":
            ref = elem.attrib.get("idG") or elem.attrib.get("id")
            if not ref:
                for child in elem:
                    if _local_name(child.tag) in ("idG", "id"):
                        ref = (child.text or "").strip()
                        if ref:
                            break
            if ref and ref.strip():
                table_refs.append(ref.strip())

    return _PayloadInfo(
        coded_exchange_protocol=protocol,
        national_identifier=national_identifier,
        table_references=tuple(table_refs),
        is_test_request=is_test_request,
    )


def _inspect_json(body: bytes) -> _PayloadInfo:
    """Validate JSON and extract exchange protocol and offer hints.

    Malformed JSON logs a warning and returns defaults so the raw body is still
    stored and acknowledged ("Rohdaten sind die Wahrheit").

    :param body: UTF-8 JSON bytes
    :return: extracted payload metadata (defaults on invalid JSON)
    """
    try:
        data = json.loads(body.decode("utf-8"))
    except ValueError as exc:  # JSONDecodeError and UnicodeDecodeError
        logger.warning(
            "Push JSON payload is invalid (%s); storing raw body unchanged", exc
        )
        return _PayloadInfo()
    if not isinstance(data, dict):
        logger.warning(
            "Push JSON payload is not a JSON object; storing raw body unchanged"
        )
        return _PayloadInfo()

    if is_mobilithek_test_request(data):
        return _PayloadInfo(is_test_request=True)

    container = data.get("messageContainer")
    mc = container if isinstance(container, dict) else data

    protocol = DEFAULT_CODED_EXCHANGE_PROTOCOL
    exchange_info = mc.get("exchangeInformation")
    if isinstance(exchange_info, dict):
        context = exchange_info.get("exchangeContext")
        if isinstance(context, dict):
            raw_proto = context.get("codedExchangeProtocol")
            if isinstance(raw_proto, dict):
                raw_proto = raw_proto.get("value")
            if isinstance(raw_proto, str) and raw_proto.strip():
                protocol = raw_proto.strip()

    national_identifier: str | None = None
    table_refs: list[str] = []

    raw_payloads = mc.get("payload")
    payload_items: list[object]
    if isinstance(raw_payloads, list):
        payload_items = raw_payloads
    elif isinstance(raw_payloads, dict):
        payload_items = [raw_payloads]
    else:
        payload_items = []

    for item in payload_items:
        if not isinstance(item, dict):
            continue
        publications: list[dict[str, object]] = [item]
        for value in item.values():
            if isinstance(value, dict):
                publications.append(value)
        for pub in publications:
            if national_identifier is None:
                creator = pub.get("publicationCreator")
                if isinstance(creator, dict):
                    nid = creator.get("nationalIdentifier")
                    if isinstance(nid, str) and nid.strip():
                        national_identifier = nid.strip()
            refs = pub.get("tableReference")
            ref_list = (
                refs
                if isinstance(refs, list)
                else [refs] if isinstance(refs, dict) else []
            )
            for ref in ref_list:
                if isinstance(ref, dict):
                    ref_id = ref.get("idG") or ref.get("id")
                    if isinstance(ref_id, str) and ref_id.strip():
                        table_refs.append(ref_id.strip())

    return _PayloadInfo(
        coded_exchange_protocol=protocol,
        national_identifier=national_identifier,
        table_references=tuple(table_refs),
    )


def _inspect_payload(body: bytes, content_type: str) -> _PayloadInfo:
    """Inspect a pushed payload as XML or JSON depending on ``Content-Type``.

    :param body: decompressed payload bytes
    :param content_type: HTTP ``Content-Type`` header value
    :return: extracted exchange protocol and offer hints
    """
    media_type = content_type.split(";", 1)[0].strip().lower()
    if media_type in ("text/xml", "application/xml") or media_type.endswith("+xml"):
        return _inspect_xml(body)
    return _inspect_json(body)


def _match_unique(
    candidates: Sequence[Subscription],
    predicate: Callable[[Subscription], bool],
) -> Subscription | None:
    """Return the matching subscription only if the match is unambiguous.

    :param candidates: subscription pool to search
    :param predicate: match function for one subscription
    :return: the unique matching subscription, or ``None`` if 0 or >1 matched
    """
    matches = [sub for sub in candidates if predicate(sub)]
    return matches[0] if len(matches) == 1 else None


def resolve_subscription(
    subscriptions: Sequence[Subscription],
    path_subscription_id: str | None,
    info: _PayloadInfo,
) -> Subscription:
    """Map an incoming push package to a configured :class:`Subscription`.

    Resolution order:
    1. Explicit ``subscription_id`` in the URL path (``/push/<token>/<id>``).
    2. Unique match of ``tableReference`` against ``offer_id``.
    3. Unique match of ``publicationCreator.nationalIdentifier`` against
       ``offer_id`` or ``operator``.
    4. Fallback to ``offer_id="unknown"`` so no package is ever dropped.

    :param subscriptions: configured subscriptions loaded from ``subscriptions.json``
    :param path_subscription_id: optional subscription id from the request path
    :param info: metadata extracted from the package body
    :return: matched subscription or synthetic ``unknown`` subscription
    """
    if path_subscription_id is not None:
        for sub in subscriptions:
            if sub.subscription_id == path_subscription_id:
                return sub

    # Prefer push subscriptions first, then any dynamic subscription.
    pools: tuple[Sequence[Subscription], ...] = (
        [sub for sub in subscriptions if sub.mode == "push"],
        [sub for sub in subscriptions if sub.kind == "dyn"],
    )
    ref_set = {ref.lower() for ref in info.table_references}
    if ref_set:
        for pool in pools:
            matched = _match_unique(pool, lambda s: s.offer_id.lower() in ref_set)
            if matched is not None:
                return matched

    if info.national_identifier:
        nid_lower = info.national_identifier.lower()
        for pool in pools:
            matched = _match_unique(
                pool,
                lambda s: s.offer_id.lower() == nid_lower
                or s.operator.lower() == nid_lower,
            )
            if matched is not None:
                return matched

    logger.warning(
        "Could not map push package to a configured subscription; "
        "storing under offer_id=%s",
        UNKNOWN_OFFER_ID,
    )
    return Subscription(
        offer_id=UNKNOWN_OFFER_ID,
        subscription_id=path_subscription_id or UNKNOWN_OFFER_ID,
        kind="dyn",
        operator=UNKNOWN_OFFER_ID,
        mode="push",
    )


def build_ack_xml(coded_exchange_protocol: str, generated_at: datetime) -> bytes:
    """Build the DATEX II v3 ``putSnapshotDataOutput`` acknowledgment XML.

    :param coded_exchange_protocol: protocol value from the received package
    :param generated_at: UTC timestamp for ``messageGenerationTimestamp``
    :return: UTF-8 encoded XML document
    """
    ts = generated_at.astimezone(timezone.utc).isoformat(timespec="milliseconds")
    proto = escape(coded_exchange_protocol or DEFAULT_CODED_EXCHANGE_PROTOCOL)
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<ex:putSnapshotDataOutput "
        'xmlns:ex="http://datex2.eu/schema/3/exchangeInformation" '
        'xmlns:com="http://datex2.eu/schema/3/common" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
        'modelBaseVersion="3">'
        "<ex:exchangeContext>"
        f"<ex:codedExchangeProtocol>{proto}</ex:codedExchangeProtocol>"
        "<ex:exchangeSpecificationVersion>3.0</ex:exchangeSpecificationVersion>"
        "<ex:supplierOrCisRequester/>"
        "</ex:exchangeContext>"
        "<ex:dynamicInformation>"
        "<ex:exchangeStatus>online</ex:exchangeStatus>"
        f"<ex:messageGenerationTimestamp>{escape(ts)}</ex:messageGenerationTimestamp>"
        "<ex:returnInformation>"
        "<ex:returnStatus>ack</ex:returnStatus>"
        "</ex:returnInformation>"
        "</ex:dynamicInformation>"
        "</ex:putSnapshotDataOutput>\n"
    )
    return xml.encode("utf-8")


def _seconds_until_next_heartbeat(now_seconds: float, interval_seconds: float) -> float:
    """Compute delay until the next clock-aligned heartbeat boundary.

    :param now_seconds: current Unix timestamp in seconds
    :param interval_seconds: positive heartbeat interval in seconds
    :return: delay in ``(0, interval_seconds]``
    """
    next_tick = (math.floor(now_seconds / interval_seconds) + 1) * interval_seconds
    delay = next_tick - now_seconds
    return delay if delay > 0 else interval_seconds


class PushRequestHandler(BaseHTTPRequestHandler):
    """HTTP request handler for Mobilithek push deliveries and health checks."""

    protocol_version = "HTTP/1.1"
    server: ReceiverServer

    def setup(self) -> None:
        """Apply the per-connection socket timeout before reading requests.

        :return: ``None``
        """
        super().setup()
        self.connection.settimeout(self.server.config.request_timeout_seconds)

    def log_message(self, format: str, *args: object) -> None:
        """Suppress stdlib access logs so ``AFIR_PUSH_TOKEN`` is never logged.

        :param format: printf-style format string from ``BaseHTTPRequestHandler``
        :param args: format arguments (unused)
        :return: ``None``
        """
        return

    def _send_response_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        content_encoding: str | None = None,
        close: bool = False,
    ) -> None:
        """Write an HTTP response with explicit ``Content-Length``.

        :param status: HTTP status code
        :param body: response payload bytes
        :param content_type: ``Content-Type`` header value
        :param content_encoding: optional ``Content-Encoding`` header value
        :param close: if ``True``, send ``Connection: close`` and close socket
        :return: ``None``
        """
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if content_encoding:
            self.send_header("Content-Encoding", content_encoding)
        self.send_header("Content-Length", str(len(body)))
        if close:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self) -> None:
        """Handle ``GET /health`` and ``GET /status``; 404 for every other path.

        ``/health`` stays a plain liveness check (a restart would make a push
        pause worse); ``/status`` reports the push stall watcher (#153).

        :return: ``None``
        """
        path = urlsplit(self.path).path.rstrip("/") or "/"
        if path == "/health":
            self._send_response_bytes(200, b'{"status":"ok"}\n', "application/json")
            return
        if path == "/status":
            body = json.dumps(
                {"push": self.server.stall_watcher.status(self.server.now_ns())},
                ensure_ascii=False,
            )
            self._send_response_bytes(
                200, (body + "\n").encode("utf-8"), "application/json"
            )
            return
        self._send_response_bytes(404, b"not found\n", "text/plain", close=True)

    def do_POST(self) -> None:
        """Handle ``POST /push/<token>[/<subscription_id>]``.

        Rejects invalid tokens with 404 **without reading the request body**.
        Writes valid or malformed payloads to raw storage before returning the
        gzip-compressed XML ``putSnapshotDataOutput`` receipt.

        :return: ``None``
        """
        authorized, path_sub_id = _parse_push_path(
            self.path, self.server.config.push_token
        )
        if not authorized:
            # Never read self.rfile on unauthorized requests; close immediately.
            self._send_response_bytes(404, b"not found\n", "text/plain", close=True)
            return

        max_bytes = self.server.config.max_body_bytes
        try:
            raw_body = _read_body(self.rfile, self.headers, max_bytes)
            body = _maybe_gunzip(
                raw_body, self.headers.get("Content-Encoding", ""), max_bytes
            )
        except _PayloadTooLarge as exc:
            logger.warning("Rejected oversized push request: %s", exc)
            self._send_response_bytes(
                413, b"payload too large\n", "text/plain", close=True
            )
            return
        except _BadRequest as exc:
            logger.warning("Rejected malformed push request: %s", exc)
            self._send_response_bytes(400, b"bad request\n", "text/plain", close=True)
            return
        except TimeoutError:
            logger.warning("Timed out reading push request body")
            self._send_response_bytes(
                408, b"request timeout\n", "text/plain", close=True
            )
            return

        content_type = self.headers.get("Content-Type")
        info = _inspect_payload(body, content_type or "")
        if info.is_test_request:
            # Portal "Verbindung testen": ack so the test passes, but never
            # store it or count it, otherwise it reaches the daily aggregation.
            logger.info("Mobilithek-Testanfrage quittiert, nicht gespeichert")
            self._send_ack(info.coded_exchange_protocol)
            return
        sub = resolve_subscription(self.server.subscriptions, path_sub_id, info)

        seq, received_utc, received_at = self.server.next_sequence_and_time()
        result = FetchResult(
            "data",
            200,
            body=body,
            last_modified=self.headers.get("Last-Modified"),
            etag=self.headers.get("ETag"),
            content_type=content_type,
        )

        # Store before acknowledging; serialize writes per offer so parallel
        # pushes never interleave gzip members in the same hourly file.
        try:
            with self.server.write_lock_for(sub.offer_id):
                self.server.append_raw_fn(
                    self.server.config.data_dir,
                    sub,
                    result,
                    received_utc,
                    source="push",
                    received_at=received_at,
                    seq=seq,
                )
        except (OSError, ValueError) as exc:
            logger.error(
                "CRITICAL: Failed to store push package for offer_id=%s (seq=%d): "
                "%s: %s (Mobilithek does not retry failed pushes)",
                sub.offer_id,
                seq,
                type(exc).__name__,
                exc,
            )
            self._send_response_bytes(
                500, b"failed to store package\n", "text/plain", close=True
            )
            return

        self.server.record_package(sub.offer_id)
        self.server.stall_watcher.record(
            sub.offer_id, int(received_utc.timestamp()) * 1_000_000_000
        )
        self._send_ack(info.coded_exchange_protocol)

    def _send_ack(self, coded_exchange_protocol: str) -> None:
        """Send the gzip-compressed ``putSnapshotDataOutput`` receipt.

        :param coded_exchange_protocol: protocol echoed in the receipt
        :return: ``None``
        """
        ack_dt, _ = _format_received_at(self.server.now_ns())
        ack_xml = build_ack_xml(coded_exchange_protocol, ack_dt)
        ack_gzip = gzip.compress(ack_xml, mtime=0)
        self._send_response_bytes(
            200,
            ack_gzip,
            "text/xml",
            content_encoding="gzip",
        )


class ReceiverServer(ThreadingHTTPServer):
    """Multi-threaded HTTP server for AFIR push packages with heartbeat support."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        config: ReceiverConfig,
        subscriptions: Sequence[Subscription],
        *,
        now_ns: NowNs = time.time_ns,
        append_raw_fn: RawAppender = append_raw,
    ) -> None:
        """Create and bind the push receiver server.

        :param config: receiver settings
        :param subscriptions: validated subscriptions from ``subscriptions.json``
        :param now_ns: epoch-nanosecond clock; injectable for deterministic tests
        :param append_raw_fn: raw writer function; injectable for write-error tests
        """
        self.config = config
        self.subscriptions = tuple(subscriptions)
        self.now_ns = now_ns
        self.append_raw_fn = append_raw_fn

        self._seq = 0
        self._seq_lock = threading.Lock()
        self._write_locks_guard = threading.Lock()
        self._write_locks: dict[str, threading.Lock] = {}
        self._counts_lock = threading.Lock()
        self._counts: dict[str, int] = {}
        self._heartbeat_stop = threading.Event()
        self._heartbeat_thread: threading.Thread | None = None

        notifier = None
        if config.alert_telegram_bot_token and config.alert_telegram_chat_id:
            notifier = telegram_notifier(
                config.alert_telegram_bot_token, config.alert_telegram_chat_id
            )
        self.stall_watcher = StallWatcher(
            self.subscriptions,
            stall_minutes=config.push_stall_minutes,
            remind_hours=config.push_stall_remind_hours,
            notifier=notifier,
        )

        super().__init__((config.host, config.port), PushRequestHandler)

    def next_sequence_and_time(self) -> tuple[int, datetime, str]:
        """Allocate the next per-process sequence number and UTC timestamp.

        Capturing both under one lock ensures sequence order and nanosecond
        timestamps stay consistent across concurrent requests.

        :return: ``(seq, received_utc, received_at_ns_iso)``
        """
        with self._seq_lock:
            self._seq += 1
            seq = self._seq
            dt_utc, iso_ns = _format_received_at(self.now_ns())
        return seq, dt_utc, iso_ns

    def write_lock_for(self, offer_id: str) -> threading.Lock:
        """Return the per-offer lock serializing appends to one hourly raw file.

        :param offer_id: target offer identifier
        :return: lock dedicated to ``offer_id``
        """
        with self._write_locks_guard:
            lock = self._write_locks.get(offer_id)
            if lock is None:
                lock = threading.Lock()
                self._write_locks[offer_id] = lock
            return lock

    def record_package(self, offer_id: str) -> None:
        """Increment the received-package counter for the next heartbeat.

        :param offer_id: offer identifier of the stored package
        :return: ``None``
        """
        with self._counts_lock:
            self._counts[offer_id] = self._counts.get(offer_id, 0) + 1

    def flush_heartbeat(self, run_at: datetime | None = None) -> Path:
        """Write one receiver heartbeat line to the fetch log and reset counters.

        All configured ``push`` subscriptions are always listed (with ``0`` when
        no package arrived) so coverage processing (#78) knows the receiver was
        alive for every push offer during quiet minutes.

        :param run_at: optional timezone-aware timestamp; defaults to ``now_ns``
        :return: path of the hourly fetch log file written
        :raises OSError: if writing the fetch log fails
        """
        if run_at is None:
            run_at, _ = _format_received_at(self.now_ns())

        counts: dict[str, int] = {
            sub.offer_id: 0
            for sub in sorted(
                (s for s in self.subscriptions if s.mode == "push"),
                key=lambda s: s.offer_id,
            )
        }
        with self._counts_lock:
            for offer_id, count in sorted(self._counts.items()):
                counts[offer_id] = counts.get(offer_id, 0) + count
            self._counts.clear()

        return append_receiver_heartbeat(self.config.data_dir, run_at, counts)

    def check_stalls(self) -> list[str]:
        """Run the push stall watcher; never raises.

        :return: alert texts emitted in this call
        """
        try:
            return self.stall_watcher.check(self.now_ns())
        except Exception:  # noqa: BLE001 - the watcher must never stop heartbeats
            logger.exception("Push stall check failed")
            return []

    def _heartbeat_loop(self) -> None:
        """Emit an initial heartbeat and then one every ``heartbeat_seconds``.

        After every heartbeat the push stall watcher runs (#153).

        :return: ``None``
        """
        interval = self.config.heartbeat_seconds
        try:
            self.flush_heartbeat()
        except OSError as exc:
            logger.error("Failed to write receiver heartbeat: %s", exc)
        self.check_stalls()

        while not self._heartbeat_stop.is_set():
            delay = _seconds_until_next_heartbeat(
                self.now_ns() / 1_000_000_000, interval
            )
            if self._heartbeat_stop.wait(delay):
                break
            try:
                self.flush_heartbeat()
            except OSError as exc:
                logger.error("Failed to write receiver heartbeat: %s", exc)
            self.check_stalls()

    def start_heartbeat(self) -> None:
        """Start the background heartbeat thread if not already running.

        :return: ``None``
        """
        if self._heartbeat_thread is not None and self._heartbeat_thread.is_alive():
            return
        self._heartbeat_stop.clear()
        self._heartbeat_thread = threading.Thread(
            target=self._heartbeat_loop,
            name="afir-receiver-heartbeat",
            daemon=True,
        )
        self._heartbeat_thread.start()

    def stop_heartbeat(self) -> None:
        """Stop the background heartbeat thread and wait for it to finish.

        :return: ``None``
        """
        self._heartbeat_stop.set()
        if self._heartbeat_thread is not None:
            self._heartbeat_thread.join(timeout=5.0)
            self._heartbeat_thread = None


def build_parser() -> argparse.ArgumentParser:
    """Create the argument parser for the push receiver CLI.

    :return: configured ``ArgumentParser`` instance
    """
    parser = argparse.ArgumentParser(
        prog="python -m etl.afir.receiver.app",
        description="Receive AFIR dynamic DATEX II v3 push packages from Mobilithek.",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Directory for raw data and fetch logs (overrides AFIR_DATA_DIR).",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="Bind address for the HTTP server (overrides AFIR_RECEIVER_HOST).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="TCP port for the HTTP server (overrides AFIR_RECEIVER_PORT).",
    )
    return parser


def _install_signal_handlers(stop_event: threading.Event) -> dict[int, object]:
    """Register ``SIGTERM`` and ``SIGINT`` handlers when on the main thread.

    :param stop_event: event set when a termination signal arrives
    :return: previous handlers for :func:`_restore_signal_handlers`
    """
    if threading.current_thread() is not threading.main_thread():
        return {}

    def _handle_stop(signum: int, _frame: FrameType | None) -> None:
        stop_event.set()

    previous: dict[int, object] = {}
    for sig in (signal.SIGTERM, signal.SIGINT):
        previous[sig] = signal.getsignal(sig)
        signal.signal(sig, _handle_stop)
    return previous


def _restore_signal_handlers(previous: Mapping[int, object]) -> None:
    """Restore signal handlers saved by :func:`_install_signal_handlers`.

    :param previous: mapping from signal number to previous handler
    :return: ``None``
    """
    for sig, handler in previous.items():
        signal.signal(sig, handler)


def run_server(
    config: ReceiverConfig,
    subscriptions: Sequence[Subscription],
    *,
    stop_event: threading.Event | None = None,
    now_ns: NowNs = time.time_ns,
    append_raw_fn: RawAppender = append_raw,
) -> None:
    """Run the push receiver and heartbeat thread until ``stop_event`` is set.

    :param config: receiver settings
    :param subscriptions: validated subscriptions from ``subscriptions.json``
    :param stop_event: shutdown signal; a fresh event is created if omitted
    :param now_ns: epoch-nanosecond clock; injectable for tests
    :param append_raw_fn: raw writer function; injectable for tests
    :return: ``None``
    """
    stop = stop_event if stop_event is not None else threading.Event()
    server = ReceiverServer(
        config,
        subscriptions,
        now_ns=now_ns,
        append_raw_fn=append_raw_fn,
    )
    serve_thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.2},
        name="afir-receiver-http",
        daemon=True,
    )
    try:
        server.start_heartbeat()
        serve_thread.start()
        logger.info(
            "AFIR push receiver listening on %s:%d (data_dir=%s, push_subs=%d)",
            config.host,
            server.server_address[1],
            config.data_dir,
            sum(1 for sub in subscriptions if sub.mode == "push"),
        )
        stop.wait()
    finally:
        server.shutdown()
        serve_thread.join(timeout=5.0)
        server.stop_heartbeat()
        server.server_close()


def main(argv: Sequence[str] | None = None) -> int:
    """Run the AFIR push receiver CLI.

    :param argv: optional argument list; defaults to ``sys.argv[1:]``
    :return: process exit code (``0`` on clean exit, ``2`` on invalid config)
    """
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    try:
        config = load_receiver_config(
            data_dir=args.data_dir,
            host=args.host,
            port=args.port,
        )
        subscriptions = load_subscriptions(config.subscriptions_file)
    except ConfigError as exc:
        logger.error("Invalid configuration: %s", exc)
        return 2

    stop_event = threading.Event()
    previous_handlers = _install_signal_handlers(stop_event)
    try:
        run_server(config, subscriptions, stop_event=stop_event)
    finally:
        _restore_signal_handlers(previous_handlers)

    if stop_event.is_set():
        logger.info("AFIR push receiver stopped cleanly after shutdown signal")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
