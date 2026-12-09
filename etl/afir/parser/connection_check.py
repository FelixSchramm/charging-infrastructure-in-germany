"""Detect the Mobilithek portal's "Verbindung testen" push package (#150).

The portal button sends a DATEX II v3 package whose fields all read
``testRequest`` (``_version``, ``commonGenericPublication.genericPublicationName``
and so on). It carries no status data and must never reach raw storage or the
daily aggregation. The helper uses only the standard library so the push
receiver stays free of pandas.
"""

from __future__ import annotations

from typing import Any

__all__ = ["TEST_REQUEST_MARKER", "is_mobilithek_test_request"]

TEST_REQUEST_MARKER = "testRequest"


def _payload_items(document: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect ``payload`` entries with or without a ``messageContainer``.

    :param document: parsed JSON object of one package
    :return: payload dictionaries (possibly empty)
    """
    container = document.get("messageContainer")
    root = container if isinstance(container, dict) else document
    raw = root.get("payload")
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    if isinstance(raw, dict):
        return [raw]
    return []


def is_mobilithek_test_request(document: Any) -> bool:
    """Return ``True`` if a parsed JSON package is the portal's test request.

    Matches when any payload entry has ``_version == "testRequest"`` or
    ``commonGenericPublication.genericPublicationName == "testRequest"``.

    :param document: parsed JSON value of one package
    :return: whether the package is a Mobilithek connection test
    """
    if not isinstance(document, dict):
        return False
    for item in _payload_items(document):
        if item.get("_version") == TEST_REQUEST_MARKER:
            return True
        generic = item.get("commonGenericPublication")
        if (
            isinstance(generic, dict)
            and generic.get("genericPublicationName") == TEST_REQUEST_MARKER
        ):
            return True
    return False
