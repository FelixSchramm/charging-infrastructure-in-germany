"""Tests for the single-request Mobilithek client (``requests.get`` is mocked)."""

from __future__ import annotations

from unittest import mock

import pytest
import requests
from requests.structures import CaseInsensitiveDict

from etl.afir.collector.client import (
    FIRST_FETCH_MODIFIED_SINCE,
    Cursor,
    fetch_one,
)
from etl.afir.collector.config import Subscription, load_config

SUBSCRIPTION_ID = "424242"
LAST_MODIFIED = "Mon, 30 Nov 2026 08:00:17 GMT"
ETAG = '"Mon, 30 Nov 2026 08:00:17.148 GMT"'
BODY = b'{"payload": "synthetic"}'

SUB = Subscription(
    offer_id="offer-1",
    subscription_id=SUBSCRIPTION_ID,
    kind="dyn",
    operator="operator-a",
)
CONFIG = load_config(
    env={
        "AFIR_BASE_URL": "https://mobilithek.test:8443/api/datexv3",
        "AFIR_CERT_FILE": "/secrets/test.crt.pem",
        "AFIR_KEY_FILE": "/secrets/test.key.pem",
    }
)


def _response(
    status: int = 200,
    content_type: str | None = "application/json",
    body: bytes = BODY,
    **headers: str,
) -> mock.Mock:
    """Build a fake ``requests`` response.

    :param status: HTTP status code
    :param content_type: ``Content-Type`` header, ``None`` to omit it
    :param body: decompressed body bytes
    :param headers: further headers, e.g. ``ETag``
    :return: mock with ``status_code``, ``headers`` and ``content``
    """
    all_headers = CaseInsensitiveDict(headers)
    if content_type is not None:
        all_headers["Content-Type"] = content_type
    return mock.Mock(status_code=status, headers=all_headers, content=body)


def _fetch(
    response: mock.Mock | Exception, cursor: Cursor | None = None
) -> tuple[object, mock.Mock]:
    """Run ``fetch_one`` against a mocked ``requests.get``.

    :param response: fake response, or an exception that ``get`` raises
    :param cursor: pointer passed to ``fetch_one``
    :return: result and the ``requests.get`` mock
    """
    kwargs = (
        {"side_effect": response}
        if isinstance(response, Exception)
        else {"return_value": response}
    )
    with mock.patch("etl.afir.collector.client.requests.get", **kwargs) as get:
        return fetch_one(SUB, cursor, CONFIG), get


def test_data_with_last_modified_and_etag() -> None:
    result, get = _fetch(_response(**{"Last-Modified": LAST_MODIFIED, "ETag": ETAG}))

    assert result.outcome == "data"
    assert result.body == BODY
    assert result.last_modified == LAST_MODIFIED
    assert result.etag == ETAG
    assert result.content_type == "application/json"
    assert result.http_status == 200
    get.assert_called_once_with(
        "https://mobilithek.test:8443/api/datexv3",
        params={"subscriptionID": SUBSCRIPTION_ID},
        headers={
            "Accept-Encoding": "gzip",
            "If-Modified-Since": FIRST_FETCH_MODIFIED_SINCE,
        },
        cert=("/secrets/test.crt.pem", "/secrets/test.key.pem"),
        timeout=CONFIG.request_timeout_seconds,
    )


def test_data_without_etag() -> None:
    result, _ = _fetch(_response(**{"Last-Modified": LAST_MODIFIED}))

    assert result.outcome == "data"
    assert result.last_modified == LAST_MODIFIED
    assert result.etag is None


@pytest.mark.parametrize(
    "content_type",
    [
        "application/json;charset=UTF-8",
        "Application/JSON",
        "text/xml",
        "application/xml; charset=utf-8",
    ],
)
def test_data_accepts_json_and_xml_content_types(content_type: str) -> None:
    result, _ = _fetch(_response(content_type=content_type))

    assert result.outcome == "data"
    assert result.content_type == content_type


@pytest.mark.parametrize(
    "content_type", ["text/html", "text/html; charset=utf-8", None]
)
def test_status_200_with_other_content_type_is_error(content_type: str | None) -> None:
    # The portal answers a wrong path with its HTML start page and status 200.
    result, _ = _fetch(_response(content_type=content_type, body=b"<html></html>"))

    assert result.outcome == "error"
    assert result.http_status == 200
    assert result.body is None
    assert "content type" in result.message


def test_status_200_with_empty_body_is_error() -> None:
    result, _ = _fetch(_response(body=b""))

    assert result.outcome == "error"
    assert result.http_status == 200
    assert "empty" in result.message


def test_not_modified() -> None:
    result, _ = _fetch(_response(304, content_type=None, body=b""))

    assert (result.outcome, result.http_status) == ("not_modified", 304)
    assert result.body is None


def test_empty() -> None:
    result, _ = _fetch(_response(204, content_type=None, body=b""))

    assert (result.outcome, result.http_status) == ("empty", 204)
    assert result.body is None


def test_unavailable_on_404() -> None:
    result, _ = _fetch(_response(404, content_type=None, body=b""))

    assert (result.outcome, result.http_status) == ("unavailable", 404)
    assert result.message


@pytest.mark.parametrize("status", [400, 403, 406, 503])
def test_other_status_is_error(status: int) -> None:
    result, _ = _fetch(_response(status, content_type="text/plain", body=b"nope"))

    assert result.outcome == "error"
    assert result.http_status == status
    assert str(status) in result.message


def test_timeout_is_error_without_response() -> None:
    result, _ = _fetch(requests.ConnectTimeout(f"timed out for {SUBSCRIPTION_ID}"))

    assert result.outcome == "error"
    assert result.http_status is None
    assert "timed out" in result.message
    assert SUBSCRIPTION_ID not in result.message


def test_timeout_comes_from_config() -> None:
    config = load_config(env={"AFIR_REQUEST_TIMEOUT_SECONDS": "90"})
    with mock.patch(
        "etl.afir.collector.client.requests.get",
        side_effect=requests.ReadTimeout("read timed out"),
    ) as get:
        result = fetch_one(SUB, None, config)

    assert get.call_args.kwargs["timeout"] == 90.0
    assert result.message == "request timed out after 90 s"


def test_network_error_message_hides_subscription_id() -> None:
    url = f"https://mobilithek.test:8443/api?subscriptionID={SUBSCRIPTION_ID}"
    result, _ = _fetch(requests.ConnectionError(f"cannot connect to {url}"))

    assert result.outcome == "error"
    assert result.http_status is None
    assert "ConnectionError" in result.message
    assert SUBSCRIPTION_ID not in result.message


def test_missing_certificate_file_is_error() -> None:
    # requests raises a bare OSError for an invalid certificate path.
    result, _ = _fetch(OSError("Could not find the TLS certificate file"))

    assert result.outcome == "error"
    assert result.http_status is None
    assert "certificate file" in result.message


def test_first_fetch_without_cursor_asks_for_the_snapshot() -> None:
    _, get = _fetch(_response(204, content_type=None, body=b""))

    headers = get.call_args.kwargs["headers"]
    assert headers["If-Modified-Since"] == "Thu, 01 Jan 1970 00:00:00 GMT"
    assert "If-None-Match" not in headers
    assert headers["Accept-Encoding"] == "gzip"


def test_cursor_with_etag_sends_both_conditional_headers() -> None:
    _, get = _fetch(
        _response(304, content_type=None, body=b""), Cursor(LAST_MODIFIED, ETAG)
    )

    assert get.call_args.kwargs["headers"] == {
        "Accept-Encoding": "gzip",
        "If-Modified-Since": LAST_MODIFIED,
        "If-None-Match": ETAG,
    }


def test_cursor_without_etag_sends_only_if_modified_since() -> None:
    _, get = _fetch(_response(304, content_type=None, body=b""), Cursor(LAST_MODIFIED))

    assert get.call_args.kwargs["headers"] == {
        "Accept-Encoding": "gzip",
        "If-Modified-Since": LAST_MODIFIED,
    }


def test_cursor_with_etag_only_sends_only_if_none_match() -> None:
    _, get = _fetch(_response(304, content_type=None, body=b""), Cursor(etag=ETAG))

    assert get.call_args.kwargs["headers"] == {
        "Accept-Encoding": "gzip",
        "If-None-Match": ETAG,
    }


@pytest.mark.parametrize("empty", [None, ""])
def test_cursor_without_any_pointer_is_rejected(empty: str | None) -> None:
    with pytest.raises(ValueError, match="last_modified or an etag"):
        Cursor(last_modified=empty, etag=empty)
