"""Parser for static DATEX II v3 AFIR publications (master data).

Static publications hold charging-point metadata (EVSE-ID, BNetzA station ID,
coordinates, connector power) and ad-hoc tariffs. Dynamic status packages only
reference the internal ``idG`` UUIDs, so static data must be parsed first.
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import re
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pandas as pd

logger = logging.getLogger(__name__)

_GZIP_MAGIC = b"\x1f\x8b"
_EVSE_ID_RE = re.compile(r"^[A-Z]{2}\*")
EVSE_ID_PATTERN = re.compile(
    r"^([A-Z]{2})\*?([A-Z0-9]{3})\*?E([A-Z0-9*]{1,31})$", re.IGNORECASE
)
_NUMERIC_RE = re.compile(r"[0-9]+")

EVSE_ID_SOURCE_EXPLICIT = "evse_id"
EVSE_ID_SOURCE_FALLBACK = "untyped_external_id"
EVSE_ID_SOURCE_IDG = "idg"

DEFAULT_COUNTRY_CODE = "DE"
# Standard VAT rates (%) by ISO 3166-1 alpha-2 country code for Germany and
# neighboring countries, used when a net price omits ``taxRate`` (#134).
COUNTRY_VAT_RATES: Mapping[str, float] = MappingProxyType(
    {
        "AT": 20.0,
        "BE": 21.0,
        "CH": 8.1,
        "CZ": 21.0,
        "DE": 19.0,
        "DK": 25.0,
        "FR": 20.0,
        "LU": 17.0,
        "NL": 21.0,
        "PL": 23.0,
    }
)
DEFAULT_VAT_RATE = COUNTRY_VAT_RATES[DEFAULT_COUNTRY_CODE]
_MISSING_PRICE_TYPE = "missing"

POINT_COLUMNS = [
    "offer_id",
    "table_idg",
    "site_idg",
    "station_idg",
    "refill_point_idg",
    "refill_point_version",
    "evse_id",
    "evse_id_source",
    "station_id_bnetza",
    "operator_id",
    "latitude",
    "longitude",
    "postcode",
    "max_power_kw",
    "connector_types",
    "last_updated",
]

TARIFF_COLUMNS = [
    "offer_id",
    "refill_point_idg",
    "energy_rate_idg",
    "position",
    "rate_policy",
    "currency",
    "price_kwh",
    "price_minute",
    "price_session",
    "price_kwh_raw",
    "price_minute_raw",
    "price_session_raw",
    "tax_included",
    "tax_rate",
    "tax_rate_assumed",
    "from_minute",
    "to_minute",
    "valid_from_time",
    "valid_to_time",
    "is_free",
]


def load_payload(
    path_or_bytes: str | os.PathLike[str] | bytes | bytearray | memoryview,
) -> dict[str, Any]:
    """Load a DATEX II JSON payload from a file path or raw bytes.

    Supports plain ``.json``, gzip-compressed ``.json.gz``, and plain or
    gzip-compressed raw bytes (for example from
    :func:`etl.afir.collector.raw.iter_raw`).

    :param path_or_bytes: file path (``str`` or :class:`pathlib.Path`) or raw
        JSON/gzipped-JSON bytes
    :return: parsed JSON object
    :raises TypeError: if ``path_or_bytes`` is neither a path nor bytes-like
    :raises ValueError: if the payload is not valid UTF-8 JSON or not a JSON object
    :raises OSError: if a file cannot be read or gzip decompression fails
    """
    if isinstance(path_or_bytes, (bytes, bytearray, memoryview)):
        raw = bytes(path_or_bytes)
        is_gzip = raw.startswith(_GZIP_MAGIC)
    elif isinstance(path_or_bytes, (str, os.PathLike)):
        path = Path(path_or_bytes)
        raw = path.read_bytes()
        is_gzip = path.suffix.lower() == ".gz" or raw.startswith(_GZIP_MAGIC)
    else:
        type_name = type(path_or_bytes).__name__
        raise TypeError(f"path_or_bytes must be a path or bytes-like, got {type_name}")

    if is_gzip:
        raw = gzip.decompress(raw)

    doc = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(doc, dict):
        raise ValueError(f"Expected JSON object payload, got {type(doc).__name__}")
    return doc


def _as_dict(value: Any) -> dict[str, Any]:
    """Return ``value`` if it is a dict, otherwise an empty dict.

    :param value: arbitrary JSON value
    :return: dict representation
    """
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    """Return ``value`` if it is a list, otherwise an empty list.

    :param value: arbitrary JSON value
    :return: list representation
    """
    return value if isinstance(value, list) else []


def _non_empty_str(value: Any) -> str | None:
    """Return a stripped non-empty string, or ``None``.

    :param value: arbitrary JSON value
    :return: stripped string if ``value`` is a non-blank ``str``, else ``None``
    """
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _to_float(value: Any) -> float | None:
    """Convert a numeric JSON value to ``float``, rejecting booleans.

    :param value: arbitrary JSON value
    :return: float value, or ``None`` if not numeric
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _to_int(value: Any) -> int | None:
    """Convert an integer JSON value to ``int``, rejecting booleans.

    :param value: arbitrary JSON value
    :return: integer value, or ``None`` if not an integer
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    return None


def _enum_value(obj: Any) -> str | None:
    """Extract the string value of a DATEX II enum object.

    When ``value`` is ``"extendedG"``, ``extendedValueG`` carries the actual
    enum label.

    :param obj: DATEX II enum dict (e.g. ``{"value": "adHoc"}``)
    :return: enum label string, or ``None``
    """
    data = _as_dict(obj)
    val = _non_empty_str(data.get("value"))
    if val == "extendedG":
        return _non_empty_str(data.get("extendedValueG"))
    return val


def _find_external_id(identifiers: Any, kind: str) -> str | None:
    """Find the first non-empty external identifier of a given type.

    :param identifiers: ``externalIdentifier`` list from a DATEX II object
    :param kind: expected ``extendedValueG`` (or ``value``) of ``typeOfIdentifier``
    :return: matched identifier string, or ``None``
    """
    for entry in _as_list(identifiers):
        entry_dict = _as_dict(entry)
        id_type = _enum_value(entry_dict.get("typeOfIdentifier"))
        if id_type == kind:
            identifier = _non_empty_str(entry_dict.get("identifier"))
            if identifier is not None:
                return identifier
    return None


def normalize_evse_id(value: str | None) -> str | None:
    """Normalize an EVSE-ID to canonical eMI3 form ``CC*OOO*E<rest>`` (uppercase).

    Inserts ``*`` separators after the 2-letter country code and 3-character
    operator ID and uppercases the identifier so representations with and
    without ``*`` (for example ``DEXXXE0000001`` and ``DE*XXX*E0000001``)
    compare equal, while keeping any ``*`` inside the power-outlet suffix
    (such as ``DE*SYA*E1001*1``) intact for compatibility with existing curated
    tables and BNetzA IDs. Values that do not match :data:`EVSE_ID_PATTERN` are
    returned stripped unchanged.

    :param value: raw EVSE-ID string, or ``None``
    :return: normalized EVSE-ID string, or ``None`` if blank or ``None``
    """
    text = _non_empty_str(value)
    if text is None:
        return None
    match = EVSE_ID_PATTERN.fullmatch(text)
    if match is None:
        return text
    country, operator, rest = match.groups()
    return f"{country}*{operator}*E{rest}".upper()


def _has_identifier_type(entry: dict[str, Any]) -> bool:
    """Return whether an ``externalIdentifier`` entry specifies a ``typeOfIdentifier``.

    :param entry: single dict from ``externalIdentifier``
    :return: ``True`` if ``typeOfIdentifier`` is present and non-empty
    """
    raw_type = entry.get("typeOfIdentifier")
    if raw_type is None:
        return False
    if isinstance(raw_type, dict):
        return any(_non_empty_str(val) is not None for val in raw_type.values())
    return _non_empty_str(raw_type) is not None


def _extract_evse_id(point: dict[str, Any]) -> tuple[str | None, str | None]:
    """Extract and normalize the EVSE-ID of a charging point and its source.

    Selection order:
    1. ``externalIdentifier`` entry with ``typeOfIdentifier == "evseId"``
       (source ``"evse_id"``).
    2. Fallback: ``externalIdentifier`` entry **without** ``typeOfIdentifier``
       whose ``identifier`` matches :data:`EVSE_ID_PATTERN` (GLS Mobility
       live convention; source ``"untyped_external_id"``). Entries with any
       other set ``typeOfIdentifier`` are never used as EVSE-IDs.
    3. Fallback: ``idG`` starting with a two-letter country code and ``*``
       (Tesla and EnBW live convention; source ``"idg"``).

    :param point: ``aegiElectricChargingPoint`` dict
    :return: tuple ``(evse_id, evse_id_source)``, or ``(None, None)``
    """
    ext_ids = point.get("externalIdentifier")
    evse_id = _find_external_id(ext_ids, "evseId")
    if evse_id is not None:
        return normalize_evse_id(evse_id), EVSE_ID_SOURCE_EXPLICIT

    for entry in _as_list(ext_ids):
        entry_dict = _as_dict(entry)
        if _has_identifier_type(entry_dict):
            continue
        candidate = _non_empty_str(entry_dict.get("identifier"))
        if candidate is not None and EVSE_ID_PATTERN.fullmatch(candidate):
            return normalize_evse_id(candidate), EVSE_ID_SOURCE_FALLBACK

    idg = _non_empty_str(point.get("idG"))
    if idg is not None and _EVSE_ID_RE.match(idg):
        return normalize_evse_id(idg), EVSE_ID_SOURCE_IDG
    return None, None


def _extract_station_id_bnetza(station: dict[str, Any]) -> str | None:
    """Extract the BNetzA station ID directly from the station object.

    Prefers ``stationIdBNetzA``. Falls back to a purely numeric
    ``operatorIdBNetzA`` on the station itself (EnBW live convention). The
    short code under ``operator`` is ignored because it identifies the operator,
    not the station.

    :param station: ``energyInfrastructureStation`` dict
    :return: BNetzA station ID string, or ``None``
    """
    ext_ids = _as_list(station.get("externalIdentifier"))
    station_id = _find_external_id(ext_ids, "stationIdBNetzA")
    if station_id is not None:
        return station_id
    for entry in ext_ids:
        entry_dict = _as_dict(entry)
        if _enum_value(entry_dict.get("typeOfIdentifier")) == "operatorIdBNetzA":
            candidate = _non_empty_str(entry_dict.get("identifier"))
            if candidate is not None and _NUMERIC_RE.fullmatch(candidate):
                return candidate
    return None


def _extract_operator_id(obj: dict[str, Any]) -> str | None:
    """Extract ``operatorId`` from the ``operator`` sub-object of a station or site.

    :param obj: station or site dict
    :return: operator identifier string, or ``None``
    """
    operator = _as_dict(obj.get("operator"))
    org = _as_dict(operator.get("afacAnOrganisation"))
    if not org:
        # Handle alternative organisation wrappers or direct externalIdentifier.
        if "externalIdentifier" in operator:
            org = operator
        else:
            for val in operator.values():
                if isinstance(val, dict) and "externalIdentifier" in val:
                    org = val
                    break
    return _find_external_id(org.get("externalIdentifier"), "operatorId")


def _iter_locations(obj: dict[str, Any]) -> list[dict[str, Any]]:
    """Return DATEX II location containers from an object's ``locationReference``.

    :param obj: station or site dict
    :return: list of location dicts (point location before area location)
    """
    loc_ref = _as_dict(obj.get("locationReference"))
    locations: list[dict[str, Any]] = []
    for key in ("locPointLocation", "locAreaLocation"):
        loc = loc_ref.get(key)
        if isinstance(loc, dict):
            locations.append(loc)
    return locations


def _extract_coords(obj: dict[str, Any]) -> tuple[float | None, float | None]:
    """Extract ``(latitude, longitude)`` from a station or site.

    :param obj: station or site dict
    :return: ``(latitude, longitude)`` if both are present, else ``(None, None)``
    """
    for loc in _iter_locations(obj):
        coords = _as_dict(loc.get("coordinatesForDisplay"))
        lat = _to_float(coords.get("latitude"))
        lon = _to_float(coords.get("longitude"))
        if lat is not None and lon is not None:
            return lat, lon
    return None, None


def _extract_postcode(obj: dict[str, Any]) -> str | None:
    """Extract ``postcode`` from a station or site address.

    :param obj: station or site dict
    :return: postcode string, or ``None``
    """
    for loc in _iter_locations(obj):
        ext = _as_dict(loc.get("locLocationExtensionG"))
        facility = _as_dict(ext.get("FacilityLocation"))
        address = _as_dict(facility.get("address"))
        postcode = _non_empty_str(address.get("postcode"))
        if postcode is not None:
            return postcode
    return None


def _extract_country_code(obj: dict[str, Any]) -> str | None:
    """Extract uppercased ``countryCode`` from a station or site address.

    :param obj: station or site dict
    :return: uppercase ISO country code (e.g. ``"DE"``), or ``None``
    """
    for loc in _iter_locations(obj):
        ext = _as_dict(loc.get("locLocationExtensionG"))
        facility = _as_dict(ext.get("FacilityLocation"))
        address = _as_dict(facility.get("address"))
        country = _non_empty_str(address.get("countryCode"))
        if country is not None:
            return country.upper()
    return None


def _extract_connectors(point: dict[str, Any]) -> tuple[float | None, str | None]:
    """Extract maximum connector power (kW) and comma-separated connector types.

    :param point: ``aegiElectricChargingPoint`` dict
    :return: tuple ``(max_power_kw, connector_types)``
    """
    powers_w: list[float] = []
    types: list[str] = []
    for conn in _as_list(point.get("connector")):
        conn_dict = _as_dict(conn)
        ctype = _enum_value(conn_dict.get("connectorType"))
        if ctype is not None:
            types.append(ctype)
        power_w = _to_float(conn_dict.get("maxPowerAtSocket"))
        if power_w is not None and power_w >= 0:
            powers_w.append(power_w)

    max_power_kw = max(powers_w) / 1000.0 if powers_w else None
    connector_types = ",".join(dict.fromkeys(types)) if types else None
    return max_power_kw, connector_types


def _extract_time_windows(price: dict[str, Any]) -> list[tuple[str | None, str | None]]:
    """Extract recurring time-of-day windows from ``overallPeriod.validPeriod``.

    :param price: ``energyPrice`` dict
    :return: list of ``(valid_from_time, valid_to_time)`` tuples; ``[(None, None)]``
        when the price is not restricted to time windows
    """
    overall = _as_dict(price.get("overallPeriod"))
    windows: list[tuple[str | None, str | None]] = []
    for valid_period in _as_list(overall.get("validPeriod")):
        vp_dict = _as_dict(valid_period)
        for recurring in _as_list(vp_dict.get("recurringTimePeriodOfDay")):
            rec_dict = _as_dict(recurring)
            start = _non_empty_str(rec_dict.get("startTimeOfPeriod"))
            end = _non_empty_str(rec_dict.get("endTimeOfPeriod"))
            if start is not None or end is not None:
                windows.append((start, end))
    return windows or [(None, None)]


def _to_gross_price(
    raw_value: float | None,
    tax_included: bool | None,
    tax_rate: float | None,
    offer_id: str,
    *,
    country_code: str | None = None,
    warn_unknown_country: bool = True,
) -> tuple[float | None, float | None, bool]:
    """Convert a raw price value to gross using ``taxIncluded`` and ``taxRate``.

    When ``taxIncluded`` is ``False``, the gross price is computed as
    ``round(raw_value * (1 + effective_tax_rate / 100), 4)``. Missing
    ``taxIncluded`` is treated as already gross. If ``taxIncluded`` is ``False``
    without a ``taxRate``, falls back to :data:`COUNTRY_VAT_RATES` for
    ``country_code`` (defaulting to :data:`DEFAULT_COUNTRY_CODE`, ``"DE"`` =
    19 %) and marks ``tax_rate_assumed = True``. If ``country_code`` is
    explicitly set to a country absent from :data:`COUNTRY_VAT_RATES`, returns
    ``(None, None, False)`` instead of guessing a foreign VAT rate.

    :param raw_value: raw numeric price from the payload
    :param tax_included: ``taxIncluded`` boolean, or ``None`` if omitted
    :param tax_rate: VAT percentage (e.g. ``19``), or ``None`` if omitted
    :param offer_id: offer identifier for warning logs
    :param country_code: ISO alpha-2 country code from the station/site address,
        or ``None`` to default to :data:`DEFAULT_COUNTRY_CODE`
    :param warn_unknown_country: whether to log a warning for an unknown country
    :return: tuple ``(gross_price, effective_tax_rate, tax_rate_assumed)``
    """
    if raw_value is None:
        return None, tax_rate, False
    if tax_included is False:
        if tax_rate is not None:
            return round(raw_value * (1.0 + tax_rate / 100.0), 4), tax_rate, False
        resolved_country = (
            _non_empty_str(country_code) or DEFAULT_COUNTRY_CODE
        ).upper()
        fallback_rate = COUNTRY_VAT_RATES.get(resolved_country)
        if fallback_rate is None:
            if warn_unknown_country:
                logger.warning(
                    "Net price without taxRate for offer_id=%s and unknown "
                    "country_code=%r; leaving gross price None",
                    offer_id,
                    resolved_country,
                )
            return None, None, False
        return (
            round(raw_value * (1.0 + fallback_rate / 100.0), 4),
            fallback_rate,
            True,
        )
    return raw_value, tax_rate, False


def _extract_energy_rates(obj: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect all ``energyRate`` dicts from an object's ``electricEnergy`` list.

    :param obj: charging point or station dict
    :return: list of ``energyRate`` dicts in document order
    """
    rates: list[dict[str, Any]] = []
    for energy in _as_list(obj.get("electricEnergy")):
        for rate in _as_list(_as_dict(energy).get("energyRate")):
            if isinstance(rate, dict):
                rates.append(rate)
    return rates


def _extract_currency(rate: dict[str, Any]) -> str | None:
    """Extract the currency code from ``energyRate.applicableCurrency``.

    :param rate: ``energyRate`` dict
    :return: currency string (e.g. ``"EUR"``), or ``None``
    """
    currencies = rate.get("applicableCurrency")
    if isinstance(currencies, str):
        return _non_empty_str(currencies)
    values = [_non_empty_str(c) for c in _as_list(currencies)]
    non_empty = [c for c in values if c is not None]
    if len(non_empty) > 1:
        logger.warning(
            "Multiple currencies in energyRate idG=%s: %s; using first",
            rate.get("idG"),
            non_empty,
        )
    return non_empty[0] if non_empty else None


def _new_tariff_row(
    offer_id: str,
    refill_point_idg: str | None,
    energy_rate_idg: str | None,
    position: int,
    rate_policy: str,
    currency: str | None,
    valid_from_time: str | None,
    valid_to_time: str | None,
) -> dict[str, Any]:
    """Build an empty tariff row dict with all expected columns.

    :param offer_id: offer identifier
    :param refill_point_idg: charging point ``idG``
    :param energy_rate_idg: ``energyRate.idG``
    :param position: 0-based position within ``(refill_point_idg, energy_rate_idg)``
    :param rate_policy: tariff rate policy (e.g. ``"adHoc"``)
    :param currency: ISO currency code, or ``None``
    :param valid_from_time: time window start, or ``None``
    :param valid_to_time: time window end, or ``None``
    :return: initialized tariff row dictionary
    """
    return {
        "offer_id": offer_id,
        "refill_point_idg": refill_point_idg,
        "energy_rate_idg": energy_rate_idg,
        "position": position,
        "rate_policy": rate_policy,
        "currency": currency,
        "price_kwh": None,
        "price_minute": None,
        "price_session": None,
        "price_kwh_raw": None,
        "price_minute_raw": None,
        "price_session_raw": None,
        "tax_included": None,
        "tax_rate": None,
        "tax_rate_assumed": False,
        "from_minute": None,
        "to_minute": None,
        "valid_from_time": valid_from_time,
        "valid_to_time": valid_to_time,
        "is_free": False,
    }


def _apply_tax_meta(
    row: dict[str, Any],
    tax_included: bool | None,
    tax_rate: float | None,
    tax_rate_assumed: bool,
    offer_id: str,
) -> None:
    """Record ``tax_included``, ``tax_rate``, and ``tax_rate_assumed`` on a row.

    :param row: tariff row dictionary being populated
    :param tax_included: ``taxIncluded`` from the current ``energyPrice``
    :param tax_rate: effective ``taxRate`` (explicit or assumed)
    :param tax_rate_assumed: whether ``tax_rate`` came from the country fallback
    :param offer_id: offer identifier for warning logs
    :return: None
    """
    if tax_included is not None:
        if row["tax_included"] is None:
            row["tax_included"] = tax_included
        elif row["tax_included"] != tax_included:
            logger.warning(
                "Conflicting taxIncluded values within one tariff row for offer_id=%s",
                offer_id,
            )
    if tax_rate is not None:
        if row["tax_rate"] is None:
            row["tax_rate"] = tax_rate
        elif row["tax_rate"] != tax_rate:
            logger.warning(
                "Conflicting taxRate values within one tariff row for offer_id=%s",
                offer_id,
            )
    if tax_rate_assumed:
        row["tax_rate_assumed"] = True


def _parse_rate_rows(
    rate: dict[str, Any],
    offer_id: str,
    refill_point_idg: str | None,
    position_counter: dict[str | None, int],
    *,
    country_code: str | None = None,
    skipped_price_types: Counter[str] | None = None,
    assumed_vat_countries: Counter[str] | None = None,
    unknown_vat_countries: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Expand one ad-hoc ``energyRate`` into one or more flat tariff rows.

    Prices sharing the same time window (such as ``pricePerKWh`` and
    ``pricePerMinute`` in EnBW) are merged into one row; distinct time windows
    (such as Tesla's off-peak/peak periods) produce separate rows.

    :param rate: ``energyRate`` dict
    :param offer_id: offer identifier
    :param refill_point_idg: charging point ``idG``
    :param position_counter: mutable per-``energy_rate_idg`` counter for the point
    :param country_code: ISO alpha-2 country code from the station/site address,
        or ``None`` to default to :data:`DEFAULT_COUNTRY_CODE`
    :param skipped_price_types: optional counter incremented once per skipped
        ``energyPrice`` entry
    :param assumed_vat_countries: optional counter of prices converted with a
        fallback VAT rate, keyed by resolved country code
    :param unknown_vat_countries: optional set tracking unknown country codes
        already warned for this payload
    :return: list of tariff row dicts (empty if ``ratePolicy`` is not ``"adHoc"``)
    """
    rate_policy = _enum_value(rate.get("ratePolicy"))
    if rate_policy != "adHoc":
        return []

    energy_rate_idg = _non_empty_str(rate.get("idG"))
    currency = _extract_currency(rate)
    prices = [p for p in _as_list(rate.get("energyPrice")) if isinstance(p, dict)]

    def next_pos() -> int:
        pos = position_counter.get(energy_rate_idg, 0)
        position_counter[energy_rate_idg] = pos + 1
        return pos

    if not prices:
        return [
            _new_tariff_row(
                offer_id=offer_id,
                refill_point_idg=refill_point_idg,
                energy_rate_idg=energy_rate_idg,
                position=next_pos(),
                rate_policy=rate_policy,
                currency=currency,
                valid_from_time=None,
                valid_to_time=None,
            )
        ]

    # Map each time window to the list of rows created for that window so two
    # prices of the same type in the same window do not overwrite each other.
    rows_by_window: dict[tuple[str | None, str | None], list[dict[str, Any]]] = {}
    ordered_rows: list[dict[str, Any]] = []

    def target_row(
        window: tuple[str | None, str | None],
        slot_field: str | None,
    ) -> dict[str, Any]:
        candidates = rows_by_window.setdefault(window, [])
        if candidates and (slot_field is None or candidates[-1][slot_field] is None):
            return candidates[-1]
        row = _new_tariff_row(
            offer_id=offer_id,
            refill_point_idg=refill_point_idg,
            energy_rate_idg=energy_rate_idg,
            position=next_pos(),
            rate_policy=rate_policy,
            currency=currency,
            valid_from_time=window[0],
            valid_to_time=window[1],
        )
        candidates.append(row)
        ordered_rows.append(row)
        return row

    resolved_country = (_non_empty_str(country_code) or DEFAULT_COUNTRY_CODE).upper()

    for price in prices:
        price_type = _enum_value(price.get("priceType"))
        if price_type not in (
            "pricePerKWh",
            "pricePerMinute",
            "basePrice",
            "flatRate",
            "free",
        ):
            key = price_type if price_type is not None else _MISSING_PRICE_TYPE
            if skipped_price_types is not None:
                skipped_price_types[key] += 1
            else:
                logger.warning(
                    "Ignoring unsupported priceType=%r for offer_id=%s",
                    price_type,
                    offer_id,
                )
            continue

        raw_value = _to_float(price.get("value"))
        tax_included_raw = price.get("taxIncluded")
        tax_included = tax_included_raw if isinstance(tax_included_raw, bool) else None
        tax_rate = _to_float(price.get("taxRate"))
        windows = _extract_time_windows(price)

        if price_type == "free":
            for window in windows:
                row = target_row(window, None)
                row["is_free"] = True
            continue

        should_warn_unknown = True
        if (
            unknown_vat_countries is not None
            and raw_value is not None
            and tax_included is False
            and tax_rate is None
            and resolved_country not in COUNTRY_VAT_RATES
        ):
            should_warn_unknown = resolved_country not in unknown_vat_countries
            unknown_vat_countries.add(resolved_country)

        gross, effective_tax_rate, assumed = _to_gross_price(
            raw_value,
            tax_included,
            tax_rate,
            offer_id,
            country_code=resolved_country,
            warn_unknown_country=should_warn_unknown,
        )
        if assumed and assumed_vat_countries is not None:
            assumed_vat_countries[resolved_country] += 1

        for window in windows:
            if price_type == "pricePerKWh":
                row = target_row(window, "price_kwh_raw")
                row["price_kwh_raw"] = raw_value
                row["price_kwh"] = gross
                _apply_tax_meta(
                    row, tax_included, effective_tax_rate, assumed, offer_id
                )
            elif price_type == "pricePerMinute":
                row = target_row(window, "price_minute_raw")
                row["price_minute_raw"] = raw_value
                row["price_minute"] = gross
                tba = _as_dict(price.get("timeBasedApplicability"))
                row["from_minute"] = _to_int(tba.get("fromMinute"))
                row["to_minute"] = _to_int(tba.get("toMinute"))
                _apply_tax_meta(
                    row, tax_included, effective_tax_rate, assumed, offer_id
                )
            elif price_type in ("basePrice", "flatRate"):
                row = target_row(window, "price_session_raw")
                row["price_session_raw"] = raw_value
                row["price_session"] = gross
                _apply_tax_meta(
                    row, tax_included, effective_tax_rate, assumed, offer_id
                )

    for row in ordered_rows:
        if row["is_free"]:
            for key in ("price_kwh", "price_minute", "price_session"):
                if row[key] is None:
                    row[key] = 0.0
        else:
            present_prices = [
                row[k]
                for k in ("price_kwh", "price_minute", "price_session")
                if row[k] is not None
            ]
            present_raw = [
                row[k]
                for k in ("price_kwh_raw", "price_minute_raw", "price_session_raw")
                if row[k] is not None
            ]
            if (
                present_prices
                and all(p == 0.0 for p in present_prices)
                and all(r == 0.0 for r in present_raw)
            ):
                row["is_free"] = True

    return ordered_rows


def _iter_payload_objects(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Locate static DATEX II payload dicts in a parsed JSON document.

    Supports both top-level ``{"payload": {...}}`` (standard static pull) and
    ``messageContainer.payload[]`` wrappers.

    :param payload: parsed JSON object
    :return: list of payload dicts with ``aegiEnergyInfrastructureTablePublication``
    """
    candidates: list[dict[str, Any]] = []
    if isinstance(payload.get("payload"), dict):
        candidates = [payload["payload"]]
    else:
        mc = _as_dict(payload.get("messageContainer"))
        mc_payload = mc.get("payload")
        if isinstance(mc_payload, list):
            candidates = [item for item in mc_payload if isinstance(item, dict)]
        elif isinstance(mc_payload, dict):
            candidates = [mc_payload]
        elif isinstance(payload.get("aegiEnergyInfrastructureTablePublication"), dict):
            candidates = [payload]
    return [
        item
        for item in candidates
        if isinstance(item.get("aegiEnergyInfrastructureTablePublication"), dict)
    ]


def _extract_point_dict(wrapper: Any) -> dict[str, Any] | None:
    """Unwrap a ``refillPoint`` entry into its charging-point dict.

    :param wrapper: element of ``station["refillPoint"]``
    :return: charging point dict, or ``None`` if not an electric charging point
    """
    entry = _as_dict(wrapper)
    for key in ("aegiElectricChargingPoint", "aegiRefillPoint"):
        if isinstance(entry.get(key), dict):
            return entry[key]
    return None


def _empty_points_df() -> pd.DataFrame:
    """Create an empty charging-points DataFrame with the full schema.

    :return: empty DataFrame with :data:`POINT_COLUMNS`
    """
    df = pd.DataFrame(columns=POINT_COLUMNS)
    df["latitude"] = df["latitude"].astype("float64")
    df["longitude"] = df["longitude"].astype("float64")
    df["max_power_kw"] = df["max_power_kw"].astype("float64")
    df["last_updated"] = pd.to_datetime(df["last_updated"], utc=True)
    return df


def _empty_tariffs_df() -> pd.DataFrame:
    """Create an empty tariffs DataFrame with the full schema.

    :return: empty DataFrame with :data:`TARIFF_COLUMNS`
    """
    df = pd.DataFrame(columns=TARIFF_COLUMNS)
    df["position"] = df["position"].astype("int64")
    for col in (
        "price_kwh",
        "price_minute",
        "price_session",
        "price_kwh_raw",
        "price_minute_raw",
        "price_session_raw",
        "tax_rate",
    ):
        df[col] = df[col].astype("float64")
    df["tax_rate_assumed"] = df["tax_rate_assumed"].astype("bool")
    df["is_free"] = df["is_free"].astype("bool")
    df.attrs["skipped_price_types"] = {}
    return df


def parse_static(
    payload: dict[str, Any], offer_id: str
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Parse a static DATEX II v3 publication into charging points and tariffs.

    Profile versions (``modelBaseVersionG``, ``profileVersionG``) are logged
    without validation so provider variants (e.g. Tesla ``3.6``/``01-00-00G``)
    are accepted. Only ``adHoc`` tariffs are emitted; net prices are converted
    to gross while preserving raw values and tax metadata (assuming the
    station/site country VAT rate, defaulting to Germany 19 %, when
    ``taxIncluded`` is ``False`` without ``taxRate``). Unsupported price types
    are skipped and counted in ``tariffs_df.attrs["skipped_price_types"]``.

    :param payload: parsed static DATEX II JSON dictionary
    :param offer_id: offer identifier attached to every output row
    :return: tuple ``(points_df, tariffs_df)``, with table IDs on the point rows
    """
    if not isinstance(payload, dict):
        raise TypeError(f"payload must be a dict, got {type(payload).__name__}")

    point_rows: list[dict[str, Any]] = []
    tariff_rows: list[dict[str, Any]] = []
    skipped_price_types: Counter[str] = Counter()
    assumed_vat_countries: Counter[str] = Counter()
    unknown_vat_countries: set[str] = set()

    payload_objs = _iter_payload_objects(payload)
    if not payload_objs:
        logger.warning("No static payload root found for offer_id=%s", offer_id)
        return _empty_points_df(), _empty_tariffs_df()

    for payload_obj in payload_objs:
        logger.info(
            "Parsing static payload for offer_id=%s "
            "(modelBaseVersionG=%s, profileVersionG=%s)",
            offer_id,
            payload_obj.get("modelBaseVersionG"),
            payload_obj.get("profileVersionG"),
        )
        publication = _as_dict(
            payload_obj.get("aegiEnergyInfrastructureTablePublication")
        )
        for table in _as_list(publication.get("energyInfrastructureTable")):
            table_dict = _as_dict(table)
            table_idg = _non_empty_str(table_dict.get("idG"))
            for site in _as_list(table_dict.get("energyInfrastructureSite")):
                site_dict = _as_dict(site)
                site_idg = _non_empty_str(site_dict.get("idG"))
                site_coords = _extract_coords(site_dict)
                site_postcode = _extract_postcode(site_dict)
                site_country = _extract_country_code(site_dict)
                site_operator_id = _extract_operator_id(site_dict)
                site_updated = _non_empty_str(site_dict.get("lastUpdated"))

                for station in _as_list(site_dict.get("energyInfrastructureStation")):
                    station_dict = _as_dict(station)
                    station_idg = _non_empty_str(station_dict.get("idG"))
                    station_id_bnetza = _extract_station_id_bnetza(station_dict)
                    operator_id = _extract_operator_id(station_dict) or site_operator_id
                    lat, lon = _extract_coords(station_dict)
                    if lat is None or lon is None:
                        lat, lon = site_coords
                    postcode = _extract_postcode(station_dict) or site_postcode
                    country_code = (
                        _extract_country_code(station_dict)
                        or site_country
                        or DEFAULT_COUNTRY_CODE
                    )
                    station_updated = (
                        _non_empty_str(station_dict.get("lastUpdated")) or site_updated
                    )
                    station_rates = _extract_energy_rates(station_dict)

                    for wrapper in _as_list(station_dict.get("refillPoint")):
                        point = _extract_point_dict(wrapper)
                        if point is None:
                            continue

                        refill_point_idg = _non_empty_str(point.get("idG"))
                        evse_id, evse_id_source = _extract_evse_id(point)
                        max_power_kw, connector_types = _extract_connectors(point)
                        last_updated = (
                            _non_empty_str(point.get("lastUpdated")) or station_updated
                        )

                        point_rows.append(
                            {
                                "offer_id": offer_id,
                                "table_idg": table_idg,
                                "site_idg": site_idg,
                                "station_idg": station_idg,
                                "refill_point_idg": refill_point_idg,
                                "refill_point_version": _non_empty_str(
                                    point.get("versionG")
                                ),
                                "evse_id": evse_id,
                                "evse_id_source": evse_id_source,
                                "station_id_bnetza": station_id_bnetza,
                                "operator_id": operator_id,
                                "latitude": lat,
                                "longitude": lon,
                                "postcode": postcode,
                                "max_power_kw": max_power_kw,
                                "connector_types": connector_types,
                                "last_updated": last_updated,
                            }
                        )

                        # Tariffs live on the charging point for most providers,
                        # or on the station for Tesla (shared by all its points).
                        point_rates = [
                            r
                            for r in _extract_energy_rates(point)
                            if _enum_value(r.get("ratePolicy")) == "adHoc"
                        ]
                        effective_rates = point_rates if point_rates else station_rates
                        position_counter: dict[str | None, int] = {}
                        for rate in effective_rates:
                            tariff_rows.extend(
                                _parse_rate_rows(
                                    rate,
                                    offer_id=offer_id,
                                    refill_point_idg=refill_point_idg,
                                    position_counter=position_counter,
                                    country_code=country_code,
                                    skipped_price_types=skipped_price_types,
                                    assumed_vat_countries=assumed_vat_countries,
                                    unknown_vat_countries=unknown_vat_countries,
                                )
                            )

    if assumed_vat_countries:
        summary = ", ".join(
            f"{code}={count}" for code, count in sorted(assumed_vat_countries.items())
        )
        logger.info(
            "Assumed fallback VAT rate for net prices without taxRate "
            "for offer_id=%s: %s",
            offer_id,
            summary,
        )
    if skipped_price_types:
        summary = ", ".join(
            f"{ptype}={count}" for ptype, count in sorted(skipped_price_types.items())
        )
        logger.warning(
            "Skipped unsupported priceType values for offer_id=%s: %s",
            offer_id,
            summary,
        )

    if point_rows:
        points_df = pd.DataFrame(point_rows, columns=POINT_COLUMNS)
        points_df["latitude"] = pd.to_numeric(points_df["latitude"], errors="coerce")
        points_df["longitude"] = pd.to_numeric(points_df["longitude"], errors="coerce")
        points_df["max_power_kw"] = pd.to_numeric(
            points_df["max_power_kw"], errors="coerce"
        )
        points_df["last_updated"] = pd.to_datetime(
            points_df["last_updated"], format="ISO8601", utc=True, errors="coerce"
        )
    else:
        points_df = _empty_points_df()

    if tariff_rows:
        tariffs_df = pd.DataFrame(tariff_rows, columns=TARIFF_COLUMNS)
        tariffs_df["position"] = tariffs_df["position"].astype("int64")
        for col in (
            "price_kwh",
            "price_minute",
            "price_session",
            "price_kwh_raw",
            "price_minute_raw",
            "price_session_raw",
            "tax_rate",
        ):
            tariffs_df[col] = pd.to_numeric(tariffs_df[col], errors="coerce")
        tariffs_df["tax_rate_assumed"] = tariffs_df["tax_rate_assumed"].astype("bool")
        tariffs_df["is_free"] = tariffs_df["is_free"].astype("bool")
    else:
        tariffs_df = _empty_tariffs_df()

    tariffs_df.attrs["skipped_price_types"] = dict(sorted(skipped_price_types.items()))
    return points_df, tariffs_df
