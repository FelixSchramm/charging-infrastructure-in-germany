"""Parser for dynamic DATEX II v3 AFIR publications (status snapshots and deltas).

Dynamic publications carry charging-point availability statuses and optional
``energyRateUpdate`` price overrides referenced by internal ``idG`` values.
Mapping ``refill_point_idg`` to ``evse_id`` happens downstream in #77 via the
static master data (#75).
"""

from __future__ import annotations

import json
import logging
from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
from typing import Any

import pandas as pd

from etl.afir.parser.connection_check import is_mobilithek_test_request
from etl.afir.parser.parse_static import (
    _MISSING_PRICE_TYPE,
    DEFAULT_COUNTRY_CODE,
    _as_dict,
    _as_list,
    _enum_value,
    _extract_currency,
    _non_empty_str,
    _to_float,
    _to_gross_price,
    load_payload,
)

__all__ = ["STATUS_COLUMNS", "load_payload", "parse_dynamic"]

logger = logging.getLogger(__name__)

STATUS_COLUMNS = [
    "offer_id",
    "refill_point_idg",
    "refill_point_version",
    "raw_status",
    "observed_at",
    "energy_rate_idg",
    "price_kwh",
    "price_minute",
    "price_session",
    "currency",
    "tax_rate_assumed",
]

_EXCHANGE_PROTOCOL_MAP: dict[str, str] = {
    "snapshotPull": "snapshot",
    "snapshotPush": "snapshot",
    "deltaPull": "delta",
    "deltaPush": "delta",
}

_logged_without_container: set[str] = set()
_logged_test_request: set[str] = set()
_logged_assumed_vat: set[str] = set()
_logged_skipped_price_types: set[tuple[str, str]] = set()


def _reset_log_caches() -> None:
    """Clear per-run one-time log caches for dynamic parsing."""
    _logged_without_container.clear()
    _logged_test_request.clear()
    _logged_assumed_vat.clear()
    _logged_skipped_price_types.clear()


def _parse_utc_timestamp(
    value: Any,
    *,
    field: str,
    offer_id: str,
) -> pd.Timestamp | None:
    """Parse an ISO-8601 timestamp value to a UTC :class:`pandas.Timestamp`.

    :param value: raw JSON value (expected ISO-8601 string)
    :param field: field name for warning logs
    :param offer_id: offer identifier for warning logs
    :return: UTC timestamp, or ``None`` if absent or unparseable
    """
    text = _non_empty_str(value)
    if text is None:
        return None
    ts = pd.to_datetime(text, format="ISO8601", utc=True, errors="coerce")
    if pd.isna(ts):
        logger.warning(
            "Invalid ISO-8601 timestamp in %s=%r for offer_id=%s",
            field,
            text,
            offer_id,
        )
        return None
    return ts


def _extract_exchange_kind(
    payload: dict[str, Any],
    offer_id: str,
    *,
    has_status_payload: bool,
) -> tuple[str, bool]:
    """Classify the package exchange kind from ``codedExchangeProtocol``.

    Dynamic status packages without a ``messageContainer`` (publication
    directly under ``payload``) lack ``codedExchangeProtocol`` and are treated
    as snapshots with a one-time info log per offer and run. Packages that do
    carry a ``messageContainer`` with a missing or unknown protocol remain
    ``"unknown"``.

    :param payload: parsed dynamic DATEX II JSON dictionary
    :param offer_id: offer identifier for log messages
    :param has_status_payload: whether a dynamic status publication root was
        found in ``payload``
    :return: tuple ``(exchange_kind, without_message_container)`` where
        ``exchange_kind`` is ``"snapshot"``, ``"delta"``, or ``"unknown"``
    """
    raw_mc = payload.get("messageContainer")
    if raw_mc is None and has_status_payload:
        # Some operators (e.g. GP JOULE Connect) publish full status snapshots
        # directly under ``payload`` without a ``messageContainer`` envelope.
        if offer_id not in _logged_without_container:
            _logged_without_container.add(offer_id)
            logger.info(
                "Dynamic package without messageContainer for offer_id=%s; "
                "treating as exchange_kind='snapshot'",
                offer_id,
            )
        return "snapshot", True

    mc = _as_dict(raw_mc)
    exchange_info = _as_dict(mc.get("exchangeInformation"))
    context = _as_dict(exchange_info.get("exchangeContext"))
    protocol = _enum_value(context.get("codedExchangeProtocol"))
    kind = _EXCHANGE_PROTOCOL_MAP.get(protocol) if protocol is not None else None
    if kind is not None:
        return kind, False
    logger.warning(
        "Unknown or missing codedExchangeProtocol=%r for offer_id=%s; "
        "using exchange_kind='unknown'",
        protocol,
        offer_id,
    )
    return "unknown", False


def _iter_status_payload_objects(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Locate dynamic DATEX II payload dicts in a parsed JSON document.

    Supports ``messageContainer.payload[]`` (standard dynamic pull/push) as
    well as top-level ``payload`` wrappers.

    :param payload: parsed JSON object
    :return: list of payload dicts with ``aegiEnergyInfrastructureStatusPublication``
    """
    candidates: list[dict[str, Any]] = []
    mc = _as_dict(payload.get("messageContainer"))
    mc_payload = mc.get("payload")
    if isinstance(mc_payload, list):
        candidates = [item for item in mc_payload if isinstance(item, dict)]
    elif isinstance(mc_payload, dict):
        candidates = [mc_payload]
    elif isinstance(payload.get("payload"), dict):
        candidates = [payload["payload"]]
    elif isinstance(payload.get("aegiEnergyInfrastructureStatusPublication"), dict):
        candidates = [payload]

    return [
        item
        for item in candidates
        if isinstance(item.get("aegiEnergyInfrastructureStatusPublication"), dict)
    ]


def _extract_status_dict(wrapper: Any) -> dict[str, Any] | None:
    """Unwrap a ``refillPointStatus`` entry into its charging-point status dict.

    Supports both the profile's ``aegiElectricChargingPointStatus`` and EnBW's
    ``aegiRefillPointStatus``.

    :param wrapper: element of ``station_status["refillPointStatus"]``
    :return: charging point status dict, or ``None`` if not recognized
    """
    entry = _as_dict(wrapper)
    for key in ("aegiElectricChargingPointStatus", "aegiRefillPointStatus"):
        if isinstance(entry.get(key), dict):
            return entry[key]
    return None


def _extract_update_currency(update: dict[str, Any]) -> str | None:
    """Extract currency from an ``energyRateUpdate`` dict.

    Checks ``applicableCurrency`` (DATEX II standard) and falls back to
    ``currency`` if present.

    :param update: ``energyRateUpdate`` dict
    :return: ISO currency code, or ``None``
    """
    currency = _extract_currency(update)
    if currency is not None:
        return currency
    fallback = update.get("currency")
    if fallback is None:
        return None
    return _extract_currency({"applicableCurrency": fallback, "idG": update.get("idG")})


def _parse_rate_update(
    update: dict[str, Any],
    offer_id: str,
    *,
    skipped_price_types: Counter[str] | None = None,
) -> dict[str, Any]:
    """Extract rate reference and gross prices from one ``energyRateUpdate``.

    Dynamic status publications do not carry station addresses, so net prices
    without ``taxRate`` fall back to :data:`DEFAULT_COUNTRY_CODE` (``"DE"``,
    19 %) and set ``tax_rate_assumed = True``.

    :param update: ``energyRateUpdate`` dict
    :param offer_id: offer identifier for warning logs
    :param skipped_price_types: optional counter incremented for each skipped
        unsupported ``priceType``
    :return: dict with ``energy_rate_idg``, ``price_kwh``, ``price_minute``,
        ``price_session``, ``currency``, and ``tax_rate_assumed``
    """
    rate_ref = _as_dict(update.get("energyRateReference"))
    energy_rate_idg = _non_empty_str(rate_ref.get("idG")) or _non_empty_str(
        update.get("idG")
    )
    currency = _extract_update_currency(update)

    price_kwh: float | None = None
    price_minute: float | None = None
    price_session: float | None = None
    tax_rate_assumed = False
    is_free = False

    for price in _as_list(update.get("energyPrice")):
        if not isinstance(price, dict):
            continue
        price_type = _enum_value(price.get("priceType"))
        raw_value = _to_float(price.get("value"))
        tax_included_raw = price.get("taxIncluded")
        tax_included = tax_included_raw if isinstance(tax_included_raw, bool) else None
        tax_rate = _to_float(price.get("taxRate"))

        if price_type == "pricePerKWh":
            price_kwh, _, assumed = _to_gross_price(
                raw_value,
                tax_included,
                tax_rate,
                offer_id,
                country_code=DEFAULT_COUNTRY_CODE,
            )
            tax_rate_assumed = tax_rate_assumed or assumed
        elif price_type == "pricePerMinute":
            price_minute, _, assumed = _to_gross_price(
                raw_value,
                tax_included,
                tax_rate,
                offer_id,
                country_code=DEFAULT_COUNTRY_CODE,
            )
            tax_rate_assumed = tax_rate_assumed or assumed
        elif price_type in ("basePrice", "flatRate"):
            price_session, _, assumed = _to_gross_price(
                raw_value,
                tax_included,
                tax_rate,
                offer_id,
                country_code=DEFAULT_COUNTRY_CODE,
            )
            tax_rate_assumed = tax_rate_assumed or assumed
        elif price_type == "free":
            is_free = True
        else:
            key = price_type if price_type is not None else _MISSING_PRICE_TYPE
            if skipped_price_types is not None:
                skipped_price_types[key] += 1
            if (offer_id, key) not in _logged_skipped_price_types:
                _logged_skipped_price_types.add((offer_id, key))
                logger.warning(
                    "Ignoring unsupported priceType=%r for offer_id=%s",
                    price_type,
                    offer_id,
                )

    if tax_rate_assumed and offer_id not in _logged_assumed_vat:
        _logged_assumed_vat.add(offer_id)
        logger.info(
            "Assumed default %s VAT rate for net dynamic price(s) without taxRate "
            "for offer_id=%s",
            DEFAULT_COUNTRY_CODE,
            offer_id,
        )

    if is_free:
        if price_kwh is None:
            price_kwh = 0.0
        if price_minute is None:
            price_minute = 0.0
        if price_session is None:
            price_session = 0.0

    return {
        "energy_rate_idg": energy_rate_idg,
        "price_kwh": price_kwh,
        "price_minute": price_minute,
        "price_session": price_session,
        "currency": currency,
        "tax_rate_assumed": tax_rate_assumed,
    }


def _empty_status_df() -> pd.DataFrame:
    """Create an empty dynamic-status DataFrame with the full schema.

    :return: empty DataFrame with :data:`STATUS_COLUMNS`
    """
    df = pd.DataFrame(columns=STATUS_COLUMNS)
    df["observed_at"] = pd.to_datetime(df["observed_at"], utc=True)
    for col in ("price_kwh", "price_minute", "price_session"):
        df[col] = df[col].astype("float64")
    df["tax_rate_assumed"] = df["tax_rate_assumed"].astype("bool")
    return df


def parse_dynamic(
    payload: dict[str, Any],
    offer_id: str,
    fetched_at: datetime,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Parse a dynamic DATEX II v3 status package (snapshot or delta).

    Profile versions (``modelBaseVersionG``, ``profileVersionG``) are logged
    without validation. Only ``status`` on the charging point is read;
    ``plannedRefillPointStatus`` is ignored because it does not describe the
    current state. EVSE-IDs are not resolved here (joined from static master
    data in #77).

    :param payload: parsed dynamic DATEX II JSON dictionary
    :param offer_id: offer identifier attached to every output row
    :param fetched_at: timezone-aware fetch or receive timestamp from the raw
        record, also used as the last fallback for ``observed_at``
    :return: tuple ``(status_df, package_info)`` where ``package_info`` has
        ``exchange_kind`` (``"snapshot"``, ``"delta"``, or ``"unknown"``),
        ``without_message_container`` (``bool``), ``publication_time`` (UTC
        :class:`pandas.Timestamp` or ``None``), ``fetched_at`` (UTC),
        ``payload_hash``, ``table_references`` (IDs),
        ``skipped_price_types`` (dict mapping unsupported ``priceType`` to count)
        and ``test_request`` (``True`` for the Mobilithek portal's connection
        test, which yields no rows, #150)
    :raises TypeError: if ``payload`` is not a dict or ``fetched_at`` is not a
        :class:`datetime.datetime`
    :raises ValueError: if ``fetched_at`` is timezone-naive
    """
    if not isinstance(payload, dict):
        raise TypeError(f"payload must be a dict, got {type(payload).__name__}")
    if not isinstance(fetched_at, datetime):
        raise TypeError(
            f"fetched_at must be a datetime, got {type(fetched_at).__name__}"
        )
    if fetched_at.tzinfo is None or fetched_at.utcoffset() is None:
        raise ValueError("fetched_at must be timezone-aware")

    fetched_utc = pd.Timestamp(fetched_at.astimezone(timezone.utc))
    # Hash the payload before adding receipt time to any observations.
    payload_json = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    package_info: dict[str, Any] = {
        "exchange_kind": "unknown",
        "without_message_container": False,
        "publication_time": None,
        "fetched_at": fetched_utc,
        "payload_hash": sha256(payload_json.encode()).hexdigest(),
        "table_references": (),
        "skipped_price_types": {},
        "test_request": False,
    }

    if is_mobilithek_test_request(payload):
        # Stored before #150 by the push receiver; carries no status data.
        package_info["test_request"] = True
        if offer_id not in _logged_test_request:
            _logged_test_request.add(offer_id)
            logger.info(
                "Skipping Mobilithek test request package for offer_id=%s",
                offer_id,
            )
        return _empty_status_df(), package_info

    payload_objs = _iter_status_payload_objects(payload)
    exchange_kind, without_message_container = _extract_exchange_kind(
        payload, offer_id, has_status_payload=bool(payload_objs)
    )
    package_info["exchange_kind"] = exchange_kind
    package_info["without_message_container"] = without_message_container
    publication_time: pd.Timestamp | None = None

    if not payload_objs:
        logger.warning("No dynamic payload root found for offer_id=%s", offer_id)
        return _empty_status_df(), package_info

    rows: list[dict[str, Any]] = []
    table_references: set[str] = set()
    skipped_price_types: Counter[str] = Counter()

    for payload_obj in payload_objs:
        logger.info(
            "Parsing dynamic payload for offer_id=%s "
            "(modelBaseVersionG=%s, profileVersionG=%s)",
            offer_id,
            payload_obj.get("modelBaseVersionG"),
            payload_obj.get("profileVersionG"),
        )
        publication = _as_dict(
            payload_obj.get("aegiEnergyInfrastructureStatusPublication")
        )
        pub_time = _parse_utc_timestamp(
            publication.get("publicationTime"),
            field="publicationTime",
            offer_id=offer_id,
        )
        if publication_time is None and pub_time is not None:
            publication_time = pub_time
        for reference in _as_list(publication.get("tableReference")):
            table_id = _non_empty_str(_as_dict(reference).get("idG"))
            if table_id is not None:
                table_references.add(table_id)

        for site in _as_list(publication.get("energyInfrastructureSiteStatus")):
            site_dict = _as_dict(site)
            for station in _as_list(site_dict.get("energyInfrastructureStationStatus")):
                station_dict = _as_dict(station)
                station_updated = _parse_utc_timestamp(
                    station_dict.get("lastUpdated"),
                    field="station.lastUpdated",
                    offer_id=offer_id,
                )

                for wrapper in _as_list(station_dict.get("refillPointStatus")):
                    point_status = _extract_status_dict(wrapper)
                    if point_status is None:
                        continue

                    ref = _as_dict(point_status.get("reference"))
                    refill_point_idg = _non_empty_str(ref.get("idG"))
                    refill_point_version = _non_empty_str(ref.get("versionG"))
                    raw_status = _enum_value(point_status.get("status"))

                    point_updated = _parse_utc_timestamp(
                        point_status.get("lastUpdated"),
                        field="point.lastUpdated",
                        offer_id=offer_id,
                    )
                    if point_updated is not None:
                        observed_at = point_updated
                    elif station_updated is not None:
                        observed_at = station_updated
                    elif pub_time is not None:
                        observed_at = pub_time
                    else:
                        observed_at = fetched_utc

                    base_row = {
                        "offer_id": offer_id,
                        "refill_point_idg": refill_point_idg,
                        "refill_point_version": refill_point_version,
                        "raw_status": raw_status,
                        "observed_at": observed_at,
                    }

                    rate_updates = [
                        u
                        for u in _as_list(point_status.get("energyRateUpdate"))
                        if isinstance(u, dict)
                    ]
                    if rate_updates:
                        for update in rate_updates:
                            price_fields = _parse_rate_update(
                                update,
                                offer_id,
                                skipped_price_types=skipped_price_types,
                            )
                            rows.append({**base_row, **price_fields})
                    else:
                        rows.append(
                            {
                                **base_row,
                                "energy_rate_idg": None,
                                "price_kwh": None,
                                "price_minute": None,
                                "price_session": None,
                                "currency": None,
                                "tax_rate_assumed": False,
                            }
                        )

    if rows:
        df = pd.DataFrame(rows, columns=STATUS_COLUMNS)
        df["observed_at"] = pd.to_datetime(df["observed_at"], utc=True)
        for col in ("price_kwh", "price_minute", "price_session"):
            df[col] = pd.to_numeric(df[col], errors="coerce").astype("float64")
        df["tax_rate_assumed"] = df["tax_rate_assumed"].astype("bool")
    else:
        df = _empty_status_df()

    package_info["publication_time"] = publication_time
    package_info["table_references"] = tuple(sorted(table_references))
    package_info["skipped_price_types"] = dict(sorted(skipped_price_types.items()))
    return df, package_info
