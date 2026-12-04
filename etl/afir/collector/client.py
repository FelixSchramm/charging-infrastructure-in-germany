"""Single Mobilithek request for one subscription (mTLS, conditional GET).

:func:`fetch_one` wraps exactly one request. The loop that drains all buffered
packages of a subscription lives in the collector main loop (#72).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import requests

from etl.afir.collector.config import CollectorConfig, Subscription

# Without any pointer the API returns the newest package. A date far in the past
# makes it return the oldest buffered package, i.e. the snapshot.
FIRST_FETCH_MODIFIED_SINCE = "Thu, 01 Jan 1970 00:00:00 GMT"
# Anything else (e.g. the HTML start page the portal serves with status 200 on a
# wrong path) is not a DATEX II package.
DATA_MEDIA_TYPES = ("application/json", "text/xml", "application/xml")

Outcome = Literal["data", "not_modified", "empty", "unavailable", "error"]


@dataclass(frozen=True)
class Cursor:
    """Pointer to the last package already stored for a subscription.

    The ETag is the primary pointer (several deltas can share one
    ``Last-Modified`` second); ``last_modified`` is the fallback for providers
    without ETag. At least one of the two must be set.

    :param last_modified: ``Last-Modified`` header of that package (HTTP date),
        ``None`` if the API sent none
    :param etag: ``ETag`` header of that package, ``None`` if the API sent none
    :raises ValueError: if both are empty, such a cursor points nowhere
    """

    last_modified: str | None = None
    etag: str | None = None

    def __post_init__(self) -> None:
        """Reject a cursor without any pointer.

        :raises ValueError: if ``last_modified`` and ``etag`` are both empty
        """
        if not self.last_modified and not self.etag:
            raise ValueError("a cursor needs a last_modified or an etag")


@dataclass(frozen=True)
class FetchResult:
    """Result of one request.

    ``body``, ``last_modified``, ``etag`` and ``content_type`` are only set for
    outcome ``data``; ``last_modified`` and ``etag`` stay ``None`` if the API
    did not send the header.

    :param outcome: ``data`` (200 with a DATEX II body), ``not_modified`` (304),
        ``empty`` (204), ``unavailable`` (404) or ``error`` (everything else)
    :param http_status: HTTP status, ``None`` if there was no response
    :param message: short reason for ``unavailable`` and ``error``; never
        contains the URL because it carries the subscription id
    :param body: decompressed package bytes
    :param last_modified: ``Last-Modified`` response header
    :param etag: ``ETag`` response header
    :param content_type: ``Content-Type`` response header
    """

    outcome: Outcome
    http_status: int | None = None
    message: str = ""
    body: bytes | None = None
    last_modified: str | None = None
    etag: str | None = None
    content_type: str | None = None


def _request_headers(cursor: Cursor | None) -> dict[str, str]:
    """Build the request headers from the cursor.

    :param cursor: pointer of the subscription, ``None`` for the first fetch
    :return: header mapping; ``Accept-Encoding: gzip`` is mandatory (else 406)
    """
    headers = {"Accept-Encoding": "gzip"}
    if cursor is None:
        headers["If-Modified-Since"] = FIRST_FETCH_MODIFIED_SINCE
        return headers
    if cursor.last_modified:
        headers["If-Modified-Since"] = cursor.last_modified
    if cursor.etag:
        headers["If-None-Match"] = cursor.etag
    return headers


def _classify(response: requests.Response) -> FetchResult:
    """Map an HTTP response to a :class:`FetchResult`.

    :param response: response of the subscription endpoint
    :return: result with the outcome described on :class:`FetchResult`
    """
    status = response.status_code
    if status == 304:
        return FetchResult("not_modified", status)
    if status == 204:
        return FetchResult("empty", status)
    if status == 404:
        # Unknown subscription and exceeded access limit look the same.
        return FetchResult(
            "unavailable", status, "subscription unknown or access limit exceeded"
        )
    if status != 200:
        return FetchResult("error", status, f"unexpected HTTP status {status}")

    content_type = response.headers.get("Content-Type", "")
    media_type = content_type.split(";")[0].strip().lower()
    if media_type not in DATA_MEDIA_TYPES:
        return FetchResult("error", status, f"unexpected content type {content_type!r}")
    if not response.content:
        return FetchResult("error", status, "empty response body")
    return FetchResult(
        "data",
        status,
        body=response.content,
        last_modified=response.headers.get("Last-Modified"),
        etag=response.headers.get("ETag"),
        content_type=content_type,
    )


def fetch_one(
    sub: Subscription, cursor: Cursor | None, config: CollectorConfig
) -> FetchResult:
    """Request the next package of one subscription.

    Never raises for network problems: they are returned as outcome ``error``.

    :param sub: subscription to read
    :param cursor: pointer from the last stored package, ``None`` for the first
        fetch (returns the oldest buffered package, the snapshot)
    :param config: collector settings; ``base_url``, ``cert_file``,
        ``key_file`` and ``request_timeout_seconds`` are used
    :return: result of this single request
    """
    try:
        response = requests.get(
            config.base_url,
            params={"subscriptionID": sub.subscription_id},
            headers=_request_headers(cursor),
            cert=(str(config.cert_file), str(config.key_file)),
            timeout=config.request_timeout_seconds,
        )
    except requests.Timeout:
        return FetchResult(
            "error",
            message=f"request timed out after {config.request_timeout_seconds:g} s",
        )
    except requests.RequestException as exc:
        # str(exc) contains the URL and with it the subscription id.
        return FetchResult("error", message=f"request failed: {type(exc).__name__}")
    except OSError as exc:
        # requests does not wrap an unreadable or missing certificate file.
        return FetchResult("error", message=f"request failed: {exc}")
    return _classify(response)
