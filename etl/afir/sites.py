"""District (AGS) assignment and BNetzA register matching for ``afir_sites`` (#86).

Enriches static AFIR charging-point rows (:mod:`etl.afir.parser.parse_static`)
with:

1. Administrative region columns (``ags``, ``kreis``, ``bundesland``) by
   reusing :func:`etl.bnetza.update_data.add_ags` against the VG250 district
   shapefile. Points without coordinates or outside Germany are kept with
   ``None``.
2. Links to the BNetzA charging-point register read from Cloudflare R2 via
   :func:`etl.r2_storage.read_parquet` (``CHARGING_KEY``):
   ``bnetza_ladestation_id``, ``bnetza_ladepunkt_id``, ``match_method``
   (``station_id|coords|none``), and ``match_distance_m``. When R2 is
   unreachable or the register is missing, the BNetzA columns remain ``None``
   and processing continues.
"""

from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from types import MappingProxyType
from typing import Any

import geopandas as gpd
import numpy as np
import pandas as pd

from etl.afir.parser.parse_static import EVSE_ID_PATTERN, normalize_evse_id
from etl.bnetza import update_data as bnetza_update
from etl.r2_storage import CHARGING_KEY, read_parquet

__all__ = [
    "BUNDESLAND_BY_SN_L",
    "COORDS_MATCH_RADIUS_M",
    "HPC_THRESHOLD_KW",
    "MATCH_METHODS",
    "OPERATOR_CODE_ALIASES",
    "OPERATOR_FUZZY_MIN_LEN",
    "OPERATOR_MIN_SIMILARITY",
    "POWER_MATCH_ABS_TOL_KW",
    "POWER_MATCH_REL_TOL",
    "SCHNELL_THRESHOLD_KW",
    "SITE_ENRICHMENT_COLUMNS",
    "STATION_ID_FORMAT_RE",
    "enrich_ags",
    "enrich_sites",
    "load_bnetza_register",
    "match_bnetza",
    "match_summary",
    "operators_match",
    "power_class",
]

logger = logging.getLogger(__name__)

# Matching radii, power-class thresholds, and fuzzy operator rules as constants.
COORDS_MATCH_RADIUS_M = 50.0
EARTH_RADIUS_M = 6_371_000.0
_METERS_PER_DEG_LAT = 111_320.0

# Same power-class boundaries as the Streamlit dashboard (01_app/config.py).
HPC_THRESHOLD_KW = 150.0
SCHNELL_THRESHOLD_KW = 22.0

# Charging-point power tolerance within a matched station: max(1 kW, 5%).
POWER_MATCH_ABS_TOL_KW = 1.0
POWER_MATCH_REL_TOL = 0.05

# Fuzzy operator matching thresholds against ``BetreiberBereinigt``.
OPERATOR_MIN_SIMILARITY = 0.75
OPERATOR_FUZZY_MIN_LEN = 5
OPERATOR_TOKEN_MIN_LEN = 3

# Canonical numeric BNetzA station ID format (``ladestation_id``).
STATION_ID_FORMAT_RE = re.compile(r"^[0-9]+$")
_EVSE_ID_RE = re.compile(r"^[A-Z]{2}\*")
_COUNTRY_CODE_PREFIX_RE = re.compile(r"^[a-z]{2}[*\-_]")
_DOT_ABBREV_RE = re.compile(r"\b([a-z])\.([a-z]+)\b")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")

MATCH_METHODS = ("station_id", "coords", "none")

AGS_COLUMNS = ["ags", "kreis", "bundesland"]
BNETZA_MATCH_COLUMNS = [
    "bnetza_ladestation_id",
    "bnetza_ladepunkt_id",
    "match_method",
    "match_distance_m",
]
SITE_ENRICHMENT_COLUMNS = [*AGS_COLUMNS, *BNETZA_MATCH_COLUMNS]

# Official two-digit Destatis state codes (``SN_L`` = first two digits of AGS).
BUNDESLAND_BY_SN_L: MappingProxyType[str, str] = MappingProxyType(
    {
        "01": "Schleswig-Holstein",
        "02": "Hamburg",
        "03": "Niedersachsen",
        "04": "Bremen",
        "05": "Nordrhein-Westfalen",
        "06": "Hessen",
        "07": "Rheinland-Pfalz",
        "08": "Baden-Württemberg",
        "09": "Bayern",
        "10": "Saarland",
        "11": "Berlin",
        "12": "Brandenburg",
        "13": "Mecklenburg-Vorpommern",
        "14": "Sachsen",
        "15": "Sachsen-Anhalt",
        "16": "Thüringen",
    }
)

# Legal forms and country words removed before comparing operator names.
_LEGAL_STOP_WORDS = frozenset(
    {
        "ag",
        "aktiengesellschaft",
        "bv",
        "co",
        "deutschland",
        "ev",
        "gbr",
        "germany",
        "gesellschaft",
        "gmbh",
        "inc",
        "kg",
        "ltd",
        "mbh",
        "nv",
        "ohg",
        "se",
        "ug",
        "und",
    }
)

# Common German CPO/EMP codes (without ``DE*`` prefix) mapped to operator stems.
OPERATOR_CODE_ALIASES: MappingProxyType[str, str] = MappingProxyType(
    {
        "ald": "aldi",
        "alg": "allego",
        "arl": "aral",
        "ebw": "enbw",
        "enb": "enbw",
        "eon": "eon",
        "ewe": "ewe",
        "fnl": "fastned",
        "ion": "ionity",
        "kfl": "kaufland",
        "ldl": "lidl",
        "mer": "mer",
        "pfw": "pfalzwerke",
        "shl": "shell",
        "tsl": "tesla",
        "vtn": "vattenfall",
    }
)

_UMLAUT_TABLE = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})

_REQUIRED_REGISTER_COLUMNS = (
    "ladestation_id",
    "ladepunkt_id",
    "Breitengrad",
    "Laengengrad",
    "LadeleistungInKW",
)

# Process-local cache for the VG250 AGS -> GEN attribute map keyed on path/mtime.
_kreis_lookup_cache: tuple[Path, int, dict[str, str]] | None = None


@dataclass(frozen=True)
class _RegisterPoint:
    """One aggregated physical charging point inside a BNetzA register station."""

    ladepunkt_id: str | None
    power_kw: float | None
    evse_id: str | None


@dataclass(frozen=True)
class _RegisterStation:
    """One BNetzA register station indexed for Stage 1 and Stage 2 matching."""

    station_id: str
    lat: float | None
    lon: float | None
    operator_raw: str | None
    postcode: str | None
    power_class: str | None
    points: tuple[_RegisterPoint, ...]


@dataclass(frozen=True)
class _RegisterIndex:
    """Lookup structures built once from the BNetzA register DataFrame."""

    by_id: dict[str, _RegisterStation]
    has_numeric_ids: bool
    sorted_lats: np.ndarray
    sorted_lons: np.ndarray
    sorted_stations: tuple[_RegisterStation, ...]


def _load_kreis_lookup(shapefile: Path) -> dict[str, str]:
    """Read the 5-digit ``AGS -> GEN`` district name mapping from ``shapefile``.

    Reads only the attribute table (``ignore_geometry=True``) and caches the
    result per ``(path, mtime_ns)`` so repeated daily builds avoid re-reading
    the DBF file.

    :param shapefile: path to ``VG250_KRS.shp``
    :return: mapping of 5-digit ``AGS`` string to ``GEN`` district name, or
        empty dict if the shapefile does not exist
    """
    global _kreis_lookup_cache
    if not shapefile.exists():
        return {}
    mtime_ns = shapefile.stat().st_mtime_ns
    if (
        _kreis_lookup_cache is not None
        and _kreis_lookup_cache[0] == shapefile
        and _kreis_lookup_cache[1] == mtime_ns
    ):
        return _kreis_lookup_cache[2]

    attrs = gpd.read_file(shapefile, ignore_geometry=True)[["AGS", "GEN"]]
    lookup: dict[str, str] = {}
    for ags_raw, gen_raw in zip(attrs["AGS"], attrs["GEN"], strict=True):
        if pd.isna(ags_raw) or pd.isna(gen_raw):
            continue
        ags = str(ags_raw).strip().zfill(5)
        gen = str(gen_raw).strip()
        if ags and gen and ags not in lookup:
            lookup[ags] = gen

    _kreis_lookup_cache = (shapefile, mtime_ns, lookup)
    return lookup


def _finite_float(value: Any) -> float | None:
    """Convert ``value`` to a finite Python ``float``, or ``None``.

    :param value: numeric scalar or missing value
    :return: finite ``float``, or ``None`` if missing or non-finite
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        if pd.isna(value):
            return None
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _normalize_station_id(value: Any) -> str | None:
    """Normalize a BNetzA station identifier to a canonical stripped string.

    Handles both string IDs (XLSX register / AFIR ``station_id_bnetza``) and
    integer/whole-float IDs (official BNetzA JSON API).

    :param value: raw station identifier
    :return: stripped identifier string, or ``None`` if empty or invalid
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, np.integer)):
        return str(int(value))
    if isinstance(value, (float, np.floating)):
        if not math.isfinite(float(value)) or not float(value).is_integer():
            return None
        return str(int(value))
    if pd.isna(value):
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith(".0") and text[:-2].isdigit():
        text = text[:-2]
    return text


def _normalize_postcode(value: Any) -> str | None:
    """Normalize a German postal code to a stripped (5-digit when numeric) string.

    :param value: raw postcode value
    :return: normalized postcode string, or ``None`` if missing
    """
    norm = _normalize_station_id(value)
    if norm is None:
        return None
    if norm.isdigit() and len(norm) <= 5:
        return norm.zfill(5)
    return norm


def _normalize_operator_tokens(value: str) -> tuple[str, ...]:
    """Normalize an operator string to lowercase tokens without legal forms.

    :param value: raw operator name or identifier
    :return: tuple of normalized alphanumeric tokens
    """
    cleaned = value.strip().lower().translate(_UMLAUT_TABLE)
    cleaned = _DOT_ABBREV_RE.sub(r"\1\2", cleaned)
    cleaned = _NON_ALNUM_RE.sub(" ", cleaned).strip()
    if not cleaned:
        return ()
    tokens = tuple(t for t in cleaned.split() if t not in _LEGAL_STOP_WORDS)
    return tokens


def _operator_candidates(afir_operator: str) -> list[tuple[str, tuple[str, ...]]]:
    """Build normalized candidate representations for an AFIR operator ID.

    Includes the normalized text itself, the CPO code stripped of an ISO
    country prefix (e.g. ``DE*TSL`` -> ``tsl``), and any alias from
    :data:`OPERATOR_CODE_ALIASES`.

    :param afir_operator: AFIR ``operator_id`` string
    :return: deduplicated list of ``(joined_text, tokens)`` candidates
    """
    raw = afir_operator.strip().lower()
    candidates: list[tuple[str, tuple[str, ...]]] = []
    seen: set[str] = set()

    def _add(text: str) -> None:
        tokens = _normalize_operator_tokens(text)
        joined = " ".join(tokens)
        if joined and joined not in seen:
            seen.add(joined)
            candidates.append((joined, tokens))

    stripped_code = _COUNTRY_CODE_PREFIX_RE.sub("", raw).strip()
    if stripped_code in OPERATOR_CODE_ALIASES:
        _add(OPERATOR_CODE_ALIASES[stripped_code])
    if raw in OPERATOR_CODE_ALIASES:
        _add(OPERATOR_CODE_ALIASES[raw])
    if stripped_code and stripped_code != raw:
        _add(stripped_code)
    _add(raw)
    return candidates


def operators_match(afir_operator: Any, register_operator: Any) -> bool:
    """Check whether an AFIR operator matches a BNetzA ``BetreiberBereinigt``.

    Applies legal-form stripping, umlaut folding, known CPO code aliases
    (e.g. ``DE*TSL`` -> ``tesla``), exact token containment, and fuzzy
    ``SequenceMatcher`` similarity (for strings of at least
    :data:`OPERATOR_FUZZY_MIN_LEN` characters so short 3-letter codes such as
    ``SYA`` and ``SYB`` are never conflated).

    :param afir_operator: ``operator_id`` value from ``afir_sites``
    :param register_operator: ``BetreiberBereinigt`` value from the register
    :return: ``True`` if both refer to the same operator
    """
    if (
        afir_operator is None
        or register_operator is None
        or pd.isna(afir_operator)
        or pd.isna(register_operator)
    ):
        return False
    afir_str = str(afir_operator).strip()
    reg_str = str(register_operator).strip()
    if not afir_str or not reg_str:
        return False

    reg_tokens = _normalize_operator_tokens(reg_str)
    if not reg_tokens:
        return False
    reg_joined = " ".join(reg_tokens)
    reg_set = set(reg_tokens)

    for cand_joined, cand_tokens in _operator_candidates(afir_str):
        if cand_joined == reg_joined:
            return True
        cand_set = set(cand_tokens)
        if cand_set and reg_set:
            if len(cand_tokens) == 1 and len(cand_tokens[0]) >= OPERATOR_TOKEN_MIN_LEN:
                if cand_tokens[0] in reg_set:
                    return True
            if len(reg_tokens) == 1 and len(reg_tokens[0]) >= OPERATOR_TOKEN_MIN_LEN:
                if reg_tokens[0] in cand_set:
                    return True
            if len(cand_tokens) > 1 and len(reg_tokens) > 1:
                if cand_set <= reg_set or reg_set <= cand_set:
                    return True
        if (
            len(cand_joined) >= OPERATOR_FUZZY_MIN_LEN
            and len(reg_joined) >= OPERATOR_FUZZY_MIN_LEN
        ):
            if (
                SequenceMatcher(None, cand_joined, reg_joined).ratio()
                >= OPERATOR_MIN_SIMILARITY
            ):
                return True
    return False


def power_class(power_kw: Any) -> str | None:
    """Classify a charging power in kW into the dashboard's three classes.

    :param power_kw: charging power in kW
    :return: ``"hpc"`` (``>= 150 kW``), ``"fast"`` (``> 22 kW``),
        ``"normal"`` (``<= 22 kW``), or ``None`` if missing/non-positive
    """
    kw = _finite_float(power_kw)
    if kw is None or kw <= 0.0:
        return None
    if kw >= HPC_THRESHOLD_KW:
        return "hpc"
    if kw > SCHNELL_THRESHOLD_KW:
        return "fast"
    return "normal"


def _power_classes_match(afir_class: str | None, reg_class: str | None) -> bool:
    """Check whether two station power classes are compatible.

    :param afir_class: AFIR station power class (``hpc``, ``fast``, ``normal``)
    :param reg_class: register station power class (or ``fast_or_hpc`` fallback
        from ``ArtLadeeinrichtung``)
    :return: ``True`` if both are known and compatible
    """
    if afir_class is None or reg_class is None:
        return False
    if afir_class == reg_class:
        return True
    return reg_class == "fast_or_hpc" and afir_class in ("fast", "hpc")


def _powers_match(power_a: float | None, power_b: float | None) -> bool:
    """Return whether two charging-point powers agree within tolerance.

    :param power_a: AFIR charging-point power in kW
    :param power_b: register charging-point power in kW
    :return: ``True`` if both are finite and within
        ``max(POWER_MATCH_ABS_TOL_KW, POWER_MATCH_REL_TOL * max(a, b))``
    """
    if power_a is None or power_b is None:
        return False
    tol = max(POWER_MATCH_ABS_TOL_KW, POWER_MATCH_REL_TOL * max(power_a, power_b))
    return abs(power_a - power_b) <= tol


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute great-circle distance in meters between two WGS84 points.

    :param lat1: latitude of first point in degrees
    :param lon1: longitude of first point in degrees
    :param lat2: latitude of second point in degrees
    :param lon2: longitude of second point in degrees
    :return: distance in meters
    """
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2.0) ** 2
    )
    return 2.0 * EARTH_RADIUS_M * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def enrich_ags(sites: pd.DataFrame) -> pd.DataFrame:
    """Assign ``ags``, ``kreis``, and ``bundesland`` to ``afir_sites``.

    Reuses :func:`etl.bnetza.update_data.add_ags` directly against the VG250
    district shapefile. Charging points without valid coordinates or outside
    Germany keep their rows with ``None`` in all three columns.

    :param sites: static charging-point DataFrame with ``latitude`` and
        ``longitude`` columns
    :return: copy of ``sites`` with ``ags``, ``kreis``, and ``bundesland``
        columns populated
    """
    result = sites.copy()
    if result.empty:
        for col in AGS_COLUMNS:
            result[col] = pd.Series(dtype="object")
        return result

    lat_arr = pd.to_numeric(result["latitude"], errors="coerce").to_numpy(
        dtype="float64", na_value=np.nan
    )
    lon_arr = pd.to_numeric(result["longitude"], errors="coerce").to_numpy(
        dtype="float64", na_value=np.nan
    )
    valid_mask = np.isfinite(lat_arr) & np.isfinite(lon_arr)

    if not valid_mask.any():
        for col in AGS_COLUMNS:
            result[col] = None
        return result

    coords_df = pd.DataFrame(
        {
            "Breitengrad": np.where(valid_mask, lat_arr, np.nan),
            "Laengengrad": np.where(valid_mask, lon_arr, np.nan),
        }
    )
    joined = bnetza_update.add_ags(coords_df)

    kreis_lookup = _load_kreis_lookup(bnetza_update.SHAPEFILE)
    ags_values: list[str | None] = []
    kreis_values: list[str | None] = []
    bundesland_values: list[str | None] = []

    for raw_ars in joined["ARS"]:
        if raw_ars is None or pd.isna(raw_ars):
            ags_values.append(None)
            kreis_values.append(None)
            bundesland_values.append(None)
            continue
        raw_str = str(raw_ars).strip()
        if not raw_str:
            ags_values.append(None)
            kreis_values.append(None)
            bundesland_values.append(None)
            continue
        ags = raw_str.zfill(5)
        ags_values.append(ags)
        kreis_values.append(kreis_lookup.get(ags))
        bundesland_values.append(BUNDESLAND_BY_SN_L.get(ags[:2]))

    result["ags"] = pd.Series(ags_values, index=result.index, dtype="object")
    result["kreis"] = pd.Series(kreis_values, index=result.index, dtype="object")
    result["bundesland"] = pd.Series(
        bundesland_values, index=result.index, dtype="object"
    )
    return result


def load_bnetza_register() -> pd.DataFrame | None:
    """Read the BNetzA charging-point register from R2, degrading gracefully.

    Uses :func:`etl.r2_storage.read_parquet` with :data:`CHARGING_KEY`. If R2
    credentials are missing, R2 is unreachable, or the object does not exist,
    logs a warning and returns ``None`` so daily processing continues without
    BNetzA links.

    :return: BNetzA register DataFrame, or ``None`` if unavailable
    """
    try:
        df = read_parquet(CHARGING_KEY)
    except Exception as exc:
        logger.warning(
            "BNetzA register unavailable from R2 (%s: %s); "
            "leaving BNetzA match columns as None",
            type(exc).__name__,
            exc,
        )
        return None

    if df is None:
        logger.warning(
            "BNetzA register %s not found in R2; leaving BNetzA match columns as None",
            CHARGING_KEY,
        )
        return None
    if df.empty:
        logger.warning(
            "BNetzA register %s is empty; leaving BNetzA match columns as None",
            CHARGING_KEY,
        )
        return None
    return df


def _fallback_register_power_class(group: pd.DataFrame) -> str | None:
    """Derive a register station power class when connector powers are missing.

    :param group: register rows belonging to one station
    :return: ``"hpc"``, ``"fast"``, ``"normal"``, ``"fast_or_hpc"``, or ``None``
    """
    if "InstallierteLadeleistungNLL" in group.columns:
        station_powers = [
            p
            for p in (_finite_float(v) for v in group["InstallierteLadeleistungNLL"])
            if p is not None and p > 0.0
        ]
        if station_powers:
            return power_class(max(station_powers))
    if "ArtLadeeinrichtung" in group.columns:
        for raw_art in group["ArtLadeeinrichtung"]:
            if raw_art is None or pd.isna(raw_art):
                continue
            art = str(raw_art).strip().lower()
            if "schnell" in art:
                return "fast_or_hpc"
            if "normal" in art:
                return "normal"
    return None


def _build_register_index(register: pd.DataFrame) -> _RegisterIndex:
    """Index the BNetzA register by station ID and sorted coordinates.

    Collapses connector-level rows sharing ``(ladestation_id, evse_key)`` (the
    part of ``ladepunkt_id`` before ``#``, as in ``01_app/data_loading.py``)
    into one physical charging point per EVSE with its maximum connector power.

    :param register: BNetzA register DataFrame
    :return: :class:`_RegisterIndex` ready for Stage 1 and Stage 2 lookups
    :raises KeyError: if any required register column is missing
    """
    missing = [col for col in _REQUIRED_REGISTER_COLUMNS if col not in register.columns]
    if missing:
        raise KeyError(
            f"BNetzA register is missing required column(s): {', '.join(missing)}"
        )

    op_col = (
        "BetreiberBereinigt"
        if "BetreiberBereinigt" in register.columns
        else ("Betreiber" if "Betreiber" in register.columns else None)
    )
    has_plz = "PLZ" in register.columns

    norm_ids = [_normalize_station_id(v) for v in register["ladestation_id"]]
    work = register.copy()
    work["_norm_station_id"] = norm_ids
    work = work.loc[work["_norm_station_id"].notna()]

    by_id: dict[str, _RegisterStation] = {}
    geo_stations: list[_RegisterStation] = []
    has_numeric_ids = False

    for station_id, group in work.groupby("_norm_station_id", sort=False):
        station_id_str = str(station_id)
        if STATION_ID_FORMAT_RE.fullmatch(station_id_str):
            has_numeric_ids = True

        # Aggregate connector rows to physical charging points (EVSEs).
        evse_map: dict[str, tuple[str | None, float | None, str | None]] = {}
        anon_points: list[_RegisterPoint] = []
        for raw_lp, raw_kw in zip(
            group["ladepunkt_id"], group["LadeleistungInKW"], strict=True
        ):
            kw = _finite_float(raw_kw)
            lp_str = _normalize_station_id(raw_lp)
            if lp_str is None:
                anon_points.append(_RegisterPoint(None, kw, None))
                continue
            evse_key = lp_str.split("#", 1)[0].strip()
            evse_id = (
                normalize_evse_id(evse_key)
                if (EVSE_ID_PATTERN.fullmatch(evse_key) or _EVSE_ID_RE.match(evse_key))
                else None
            )
            existing = evse_map.get(evse_key)
            if existing is None:
                evse_map[evse_key] = (lp_str, kw, evse_id)
            else:
                prev_lp, prev_kw, prev_evse = existing
                if kw is not None and (prev_kw is None or kw > prev_kw):
                    evse_map[evse_key] = (lp_str, kw, prev_evse or evse_id)

        points = tuple(
            [
                _RegisterPoint(lp_id, kw, evse_id)
                for lp_id, kw, evse_id in evse_map.values()
            ]
            + anon_points
        )

        lat = next(
            (
                v
                for v in (_finite_float(x) for x in group["Breitengrad"])
                if v is not None
            ),
            None,
        )
        lon = next(
            (
                v
                for v in (_finite_float(x) for x in group["Laengengrad"])
                if v is not None
            ),
            None,
        )
        operator_raw: str | None = None
        if op_col is not None:
            for val in group[op_col]:
                if val is not None and not pd.isna(val) and str(val).strip():
                    operator_raw = str(val).strip()
                    break
        postcode: str | None = None
        if has_plz:
            for val in group["PLZ"]:
                postcode = _normalize_postcode(val)
                if postcode is not None:
                    break

        point_powers = [
            p.power_kw for p in points if p.power_kw is not None and p.power_kw > 0.0
        ]
        reg_power_class = (
            power_class(max(point_powers))
            if point_powers
            else _fallback_register_power_class(group)
        )

        station = _RegisterStation(
            station_id=station_id_str,
            lat=lat,
            lon=lon,
            operator_raw=operator_raw,
            postcode=postcode,
            power_class=reg_power_class,
            points=points,
        )
        by_id[station_id_str] = station
        if lat is not None and lon is not None:
            geo_stations.append(station)

    geo_stations.sort(key=lambda s: (s.lat, s.lon, s.station_id))  # type: ignore[arg-type]
    sorted_lats = np.array([s.lat for s in geo_stations], dtype="float64")
    sorted_lons = np.array([s.lon for s in geo_stations], dtype="float64")
    return _RegisterIndex(
        by_id=by_id,
        has_numeric_ids=has_numeric_ids,
        sorted_lats=sorted_lats,
        sorted_lons=sorted_lons,
        sorted_stations=tuple(geo_stations),
    )


def _find_coords_match(
    index: _RegisterIndex,
    lat: float | None,
    lon: float | None,
    afir_operator: Any,
    afir_power_class: str | None,
    afir_postcode: str | None,
    afir_point_count: int,
) -> tuple[_RegisterStation, float] | None:
    """Find the best Stage 2 register station within :data:`COORDS_MATCH_RADIUS_M`.

    Filters candidates within radius by fuzzy operator match against
    ``BetreiberBereinigt`` and compatible power class. When multiple candidates
    remain, narrows by matching ``PLZ`` first (if any match) and then picks the
    nearest station.

    :param index: indexed BNetzA register
    :param lat: AFIR station latitude
    :param lon: AFIR station longitude
    :param afir_operator: AFIR ``operator_id``
    :param afir_power_class: AFIR station power class
    :param afir_postcode: normalized AFIR postcode, or ``None``
    :param afir_point_count: number of AFIR charging points at this station
    :return: ``(matched_station, distance_m)``, or ``None`` if no match
    """
    if lat is None or lon is None or len(index.sorted_lats) == 0:
        return None
    if afir_power_class is None:
        return None

    # Bounding-box pre-filter in degrees with a small safety factor (1.05x).
    lat_delta = (COORDS_MATCH_RADIUS_M / _METERS_PER_DEG_LAT) * 1.05
    cos_lat = max(math.cos(math.radians(lat)), 0.1)
    lon_delta = lat_delta / cos_lat

    lo = int(np.searchsorted(index.sorted_lats, lat - lat_delta, side="left"))
    hi = int(np.searchsorted(index.sorted_lats, lat + lat_delta, side="right"))
    if lo >= hi:
        return None

    candidates: list[tuple[float, _RegisterStation]] = []
    for pos in range(lo, hi):
        if abs(float(index.sorted_lons[pos]) - lon) > lon_delta:
            continue
        station = index.sorted_stations[pos]
        if not _power_classes_match(afir_power_class, station.power_class):
            continue
        if not operators_match(afir_operator, station.operator_raw):
            continue
        dist = _haversine_m(lat, lon, station.lat, station.lon)  # type: ignore[arg-type]
        if dist <= COORDS_MATCH_RADIUS_M:
            candidates.append((dist, station))

    if not candidates:
        return None
    if len(candidates) > 1 and afir_postcode is not None:
        plz_matches = [c for c in candidates if c[1].postcode == afir_postcode]
        if plz_matches:
            candidates = plz_matches

    candidates.sort(
        key=lambda item: (
            item[0],
            abs(len(item[1].points) - afir_point_count),
            item[1].station_id,
        )
    )
    best_dist, best_station = candidates[0]
    return best_station, best_dist


def _match_station_points(
    afir_points: list[tuple[int, str | None, float | None]],
    reg_points: tuple[_RegisterPoint, ...],
) -> dict[int, str]:
    """Assign ``bnetza_ladepunkt_id`` to charging points of one matched station.

    First resolves unique exact ``evse_id`` matches (when the register carries
    EVSE IDs inside ``ladepunkt_id``). For remaining points, requires equal
    remaining count and assigns a point only when its power matches a unique
    register point (and vice versa) within tolerance; ambiguous points stay
    station-only.

    :param afir_points: list of ``(row_pos, evse_id, max_power_kw)``
    :param reg_points: physical charging points of the matched register station
    :return: mapping ``row_pos -> bnetza_ladepunkt_id`` for unambiguous matches
    """
    assigned: dict[int, str] = {}
    used_afir: set[int] = set()
    used_reg: set[int] = set()

    # Step 1: exact EVSE-ID match when unique on both sides (ignoring ``*``
    # separators so e.g. ``DE*EBW*E100*1`` matches ``DEEBWE1001``).
    def _evse_cmp_key(evse_id: str | None) -> str | None:
        return evse_id.replace("*", "").upper() if evse_id else None

    afir_by_evse: dict[str, list[int]] = {}
    for a_idx, (_, evse_id, _) in enumerate(afir_points):
        cmp_key = _evse_cmp_key(evse_id)
        if cmp_key:
            afir_by_evse.setdefault(cmp_key, []).append(a_idx)
    reg_by_evse: dict[str, list[int]] = {}
    for r_idx, reg_pt in enumerate(reg_points):
        cmp_key = _evse_cmp_key(reg_pt.evse_id)
        if cmp_key:
            reg_by_evse.setdefault(cmp_key, []).append(r_idx)

    for evse_key, a_indices in afir_by_evse.items():
        r_indices = reg_by_evse.get(evse_key)
        if r_indices is not None and len(a_indices) == 1 and len(r_indices) == 1:
            a_idx = a_indices[0]
            r_idx = r_indices[0]
            lp_id = reg_points[r_idx].ladepunkt_id
            if lp_id is not None:
                assigned[afir_points[a_idx][0]] = lp_id
                used_afir.add(a_idx)
                used_reg.add(r_idx)

    # Step 2: count + unique power matching for remaining points.
    rem_afir = [i for i in range(len(afir_points)) if i not in used_afir]
    rem_reg = [i for i in range(len(reg_points)) if i not in used_reg]
    if not rem_afir or len(rem_afir) != len(rem_reg):
        return assigned

    afir_matches: dict[int, list[int]] = {i: [] for i in rem_afir}
    reg_matches: dict[int, list[int]] = {j: [] for j in rem_reg}
    for a_idx in rem_afir:
        _, a_evse, p_a = afir_points[a_idx]
        a_key = _evse_cmp_key(a_evse)
        for r_idx in rem_reg:
            r_key = _evse_cmp_key(reg_points[r_idx].evse_id)
            if a_key is not None and r_key is not None and a_key != r_key:
                continue
            if _powers_match(p_a, reg_points[r_idx].power_kw):
                afir_matches[a_idx].append(r_idx)
                reg_matches[r_idx].append(a_idx)

    for a_idx in rem_afir:
        r_candidates = afir_matches[a_idx]
        if len(r_candidates) == 1:
            r_idx = r_candidates[0]
            if len(reg_matches[r_idx]) == 1:
                lp_id = reg_points[r_idx].ladepunkt_id
                if lp_id is not None:
                    assigned[afir_points[a_idx][0]] = lp_id

    return assigned


def match_summary(sites: pd.DataFrame) -> pd.DataFrame:
    """Compute per-offer BNetzA matching rates by method and charging-point level.

    :param sites: enriched ``afir_sites`` DataFrame containing ``offer_id``,
        ``match_method``, and ``bnetza_ladepunkt_id``
    :return: DataFrame with one row per ``offer_id`` sorted ascending
    """
    columns = [
        "offer_id",
        "total_points",
        "station_id_count",
        "coords_count",
        "none_count",
        "station_id_pct",
        "coords_pct",
        "matched_pct",
        "point_matched_count",
        "point_matched_pct",
    ]
    if sites.empty:
        return pd.DataFrame(columns=columns)

    rows: list[dict[str, Any]] = []
    for offer_id, group in sites.groupby("offer_id", sort=True):
        total = len(group)
        methods = group["match_method"]
        sid_n = int((methods == "station_id").sum())
        coords_n = int((methods == "coords").sum())
        none_n = int((methods == "none").sum())
        point_n = int(group["bnetza_ladepunkt_id"].notna().sum())
        rows.append(
            {
                "offer_id": str(offer_id),
                "total_points": total,
                "station_id_count": sid_n,
                "coords_count": coords_n,
                "none_count": none_n,
                "station_id_pct": 100.0 * sid_n / total if total else 0.0,
                "coords_pct": 100.0 * coords_n / total if total else 0.0,
                "matched_pct": 100.0 * (sid_n + coords_n) / total if total else 0.0,
                "point_matched_count": point_n,
                "point_matched_pct": 100.0 * point_n / total if total else 0.0,
            }
        )
    return pd.DataFrame(rows, columns=columns)


def match_bnetza(sites: pd.DataFrame, register: pd.DataFrame | None) -> pd.DataFrame:
    """Link AFIR charging points in ``sites`` to the BNetzA register.

    - When ``register`` is ``None`` (for example when R2 is unreachable),
      adds the four BNetzA columns with ``None``/``NaN`` and returns.
    - Stage 1 matches ``station_id_bnetza`` against ``ladestation_id`` after
      checking format compatibility (:data:`STATION_ID_FORMAT_RE`).
    - Stage 2 runs when ``station_id_bnetza`` is missing (or fails the format
      check): selects the nearest register station within
      :data:`COORDS_MATCH_RADIUS_M` matching operator (fuzzy against
      ``BetreiberBereinigt``) and power class, using ``PLZ`` to narrow multiple
      candidates.
    - Charging-point level assigns ``bnetza_ladepunkt_id`` within each matched
      station via exact EVSE-ID or equal count + unique power; ambiguous points
      keep only ``bnetza_ladestation_id``.

    :param sites: static charging-point DataFrame (``parse_static`` columns)
    :param register: BNetzA register DataFrame from R2, or ``None``
    :return: copy of ``sites`` with ``bnetza_ladestation_id``,
        ``bnetza_ladepunkt_id``, ``match_method``, and ``match_distance_m``
    :raises KeyError: if ``register`` is provided without required columns
    """
    result = sites.copy()
    if result.empty:
        result["bnetza_ladestation_id"] = pd.Series(dtype="object")
        result["bnetza_ladepunkt_id"] = pd.Series(dtype="object")
        result["match_method"] = pd.Series(dtype="object")
        result["match_distance_m"] = pd.Series(dtype="float64")
        return result

    if register is None:
        result["bnetza_ladestation_id"] = None
        result["bnetza_ladepunkt_id"] = None
        result["match_method"] = None
        result["match_distance_m"] = np.nan
        return result

    index = _build_register_index(register)
    if index.by_id and not index.has_numeric_ids:
        logger.warning(
            "BNetzA register ladestation_id values do not match numeric format; "
            "skipping Stage 1 ID matching"
        )
    n_rows = len(result)
    out_station: list[str | None] = [None] * n_rows
    out_point: list[str | None] = [None] * n_rows
    out_method: list[str | None] = ["none"] * n_rows
    out_dist: list[float] = [float("nan")] * n_rows

    # Group charging points by AFIR station (rows without station_idg stay isolated).
    groups: dict[tuple[str, str, int], list[int]] = {}
    for pos, (offer_val, station_val) in enumerate(
        zip(result["offer_id"], result["station_idg"], strict=True)
    ):
        offer_str = str(offer_val)
        if (
            station_val is not None
            and not pd.isna(station_val)
            and str(station_val).strip()
        ):
            key = (offer_str, str(station_val).strip(), -1)
        else:
            key = (offer_str, "", pos)
        groups.setdefault(key, []).append(pos)

    station_id_bnetza_col = result["station_id_bnetza"].tolist()
    operator_col = result["operator_id"].tolist()
    lat_col = result["latitude"].tolist()
    lon_col = result["longitude"].tolist()
    postcode_col = result["postcode"].tolist()
    evse_col = result["evse_id"].tolist()
    power_col = result["max_power_kw"].tolist()

    format_mismatches_by_offer: dict[str, int] = {}

    for (offer_str, _, _), positions in groups.items():
        raw_sid = next(
            (
                v
                for v in (
                    _normalize_station_id(station_id_bnetza_col[p]) for p in positions
                )
                if v is not None
            ),
            None,
        )
        afir_op = next(
            (
                operator_col[p]
                for p in positions
                if operator_col[p] is not None
                and not pd.isna(operator_col[p])
                and str(operator_col[p]).strip()
            ),
            None,
        )
        afir_lat = next(
            (
                v
                for v in (_finite_float(lat_col[p]) for p in positions)
                if v is not None
            ),
            None,
        )
        afir_lon = next(
            (
                v
                for v in (_finite_float(lon_col[p]) for p in positions)
                if v is not None
            ),
            None,
        )
        afir_plz = next(
            (
                v
                for v in (_normalize_postcode(postcode_col[p]) for p in positions)
                if v is not None
            ),
            None,
        )

        afir_points: list[tuple[int, str | None, float | None]] = []
        valid_powers: list[float] = []
        for p in positions:
            evse_val = evse_col[p]
            evse_str = (
                normalize_evse_id(str(evse_val))
                if evse_val is not None and not pd.isna(evse_val)
                else None
            )
            p_kw = _finite_float(power_col[p])
            if p_kw is not None and p_kw > 0.0:
                valid_powers.append(p_kw)
            afir_points.append((p, evse_str, p_kw))

        afir_power_cls = power_class(max(valid_powers)) if valid_powers else None

        matched_station: _RegisterStation | None = None
        method = "none"
        distance_m = float("nan")

        use_stage2 = raw_sid is None
        if raw_sid is not None:
            if not STATION_ID_FORMAT_RE.fullmatch(raw_sid):
                format_mismatches_by_offer[offer_str] = (
                    format_mismatches_by_offer.get(offer_str, 0) + 1
                )
                use_stage2 = True
            elif not index.has_numeric_ids:
                use_stage2 = True
            else:
                reg_station = index.by_id.get(raw_sid)
                if reg_station is not None:
                    matched_station = reg_station
                    method = "station_id"
                    if (
                        afir_lat is not None
                        and afir_lon is not None
                        and reg_station.lat is not None
                        and reg_station.lon is not None
                    ):
                        distance_m = _haversine_m(
                            afir_lat, afir_lon, reg_station.lat, reg_station.lon
                        )

        if matched_station is None and use_stage2:
            stage2 = _find_coords_match(
                index,
                afir_lat,
                afir_lon,
                afir_op,
                afir_power_cls,
                afir_plz,
                len(afir_points),
            )
            if stage2 is not None:
                matched_station, distance_m = stage2
                method = "coords"

        if matched_station is not None:
            point_links = _match_station_points(afir_points, matched_station.points)
            for p in positions:
                out_station[p] = matched_station.station_id
                out_point[p] = point_links.get(p)
                out_method[p] = method
                out_dist[p] = distance_m

    for offer_str, count in sorted(format_mismatches_by_offer.items()):
        logger.warning(
            "offer_id=%s has %d station(s) with non-numeric station_id_bnetza; "
            "fell back to coordinate matching",
            offer_str,
            count,
        )

    result["bnetza_ladestation_id"] = pd.Series(
        out_station, index=result.index, dtype="object"
    )
    result["bnetza_ladepunkt_id"] = pd.Series(
        out_point, index=result.index, dtype="object"
    )
    result["match_method"] = pd.Series(out_method, index=result.index, dtype="object")
    result["match_distance_m"] = pd.Series(
        out_dist, index=result.index, dtype="float64"
    )

    summary = match_summary(result)
    for row in summary.itertuples(index=False):
        logger.info(
            "BNetzA match offer_id=%s: total=%d station_id=%d (%.1f%%) "
            "coords=%d (%.1f%%) none=%d (%.1f%%) point_matched=%d (%.1f%%)",
            row.offer_id,
            row.total_points,
            row.station_id_count,
            row.station_id_pct,
            row.coords_count,
            row.coords_pct,
            row.none_count,
            100.0 * row.none_count / row.total_points if row.total_points else 0.0,
            row.point_matched_count,
            row.point_matched_pct,
        )

    return result


def enrich_sites(
    sites: pd.DataFrame, register: pd.DataFrame | None = None
) -> pd.DataFrame:
    """Apply AGS district assignment and BNetzA register matching to ``afir_sites``.

    :param sites: static charging-point DataFrame (``parse_static`` columns)
    :param register: BNetzA register DataFrame from R2, or ``None`` if R2 is
        unavailable
    :return: enriched copy of ``sites`` with all :data:`SITE_ENRICHMENT_COLUMNS`
    """
    with_ags = enrich_ags(sites)
    return match_bnetza(with_ags, register)
