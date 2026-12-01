"""Mapping of DATEX II v3 charging-point statuses onto four status classes.

Daily AFIR metrics operate on four classes: ``occupied``, ``available``,
``out_of_order``, and ``unknown``. The mapping follows the Mobilithek AFIR
profile (section 2.3, table 1) plus live-test findings:

- Tesla reports ``occupied`` instead of ``charging``; both map to ``occupied``
  and count as occupancy in #80.
- ``planned`` and ``removed`` map to ``out_of_order`` here so non-operational
  points are not treated as available, while #89 counts them separately to
  avoid distorting the fault rate.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from types import MappingProxyType

__all__ = ["STATUS_CLASSES", "STATUS_CLASS_MAP", "to_status_class"]

logger = logging.getLogger(__name__)

STATUS_CLASSES: tuple[str, ...] = (
    "occupied",
    "available",
    "out_of_order",
    "unknown",
)

STATUS_CLASS_MAP: Mapping[str, str] = MappingProxyType(
    {
        "available": "available",
        "charging": "occupied",
        "reserved": "occupied",
        "blocked": "occupied",
        "occupied": "occupied",
        "faulted": "out_of_order",
        "outOfOrder": "out_of_order",
        "unavailable": "out_of_order",
        "outOfStock": "out_of_order",
        "inoperative": "out_of_order",
        "planned": "out_of_order",
        "removed": "out_of_order",
        "unknown": "unknown",
        "extendedG": "unknown",
    }
)

_warned_unknown: set[object] = set()


def to_status_class(raw_status: str | None) -> str:
    """Map a DATEX II status value onto one of the four AFIR status classes.

    Known values from :data:`STATUS_CLASS_MAP` are returned without logging.
    Any unknown or missing value maps to ``"unknown"`` and logs a ``WARNING``
    once per distinct value.

    :param raw_status: raw DATEX II status value (e.g. ``"charging"``), or
        ``None`` when missing
    :return: one of ``"occupied"``, ``"available"``, ``"out_of_order"``, or
        ``"unknown"``
    """
    if isinstance(raw_status, str):
        mapped = STATUS_CLASS_MAP.get(raw_status)
        if mapped is not None:
            return mapped

    # Collapse None and NaN to the same key because float('nan') != float('nan')
    # would otherwise log a warning on every missing value.
    warn_key: object = (
        None
        if raw_status is None
        or (isinstance(raw_status, float) and math.isnan(raw_status))
        else raw_status
    )
    if warn_key not in _warned_unknown:
        _warned_unknown.add(warn_key)
        logger.warning(
            "Unknown DATEX II status value %r; mapping to 'unknown'",
            warn_key,
        )
    return "unknown"
