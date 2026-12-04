"""Tests for DATEX II status-class mapping (etl/afir/status.py)."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path

import pytest

from etl.afir import status
from etl.afir.parser.parse_dynamic import load_payload, parse_dynamic
from etl.afir.status import STATUS_CLASS_MAP, STATUS_CLASSES, to_status_class

FIXTURES = Path(__file__).parent / "fixtures"
FETCHED_AT = datetime(2026, 12, 1, 0, 5, 0, tzinfo=timezone.utc)

EXPECTED_MAPPING = [
    ("available", "available"),
    ("charging", "occupied"),
    ("reserved", "occupied"),
    ("blocked", "occupied"),
    ("occupied", "occupied"),
    ("faulted", "out_of_order"),
    ("outOfOrder", "out_of_order"),
    ("unavailable", "out_of_order"),
    ("outOfStock", "out_of_order"),
    ("inoperative", "out_of_order"),
    ("planned", "out_of_order"),
    ("removed", "out_of_order"),
    ("unknown", "unknown"),
    ("extendedG", "unknown"),
]


@pytest.fixture(autouse=True)
def _reset_warned_unknown():
    """Clear the warned-unknown cache around every test for isolation.

    :return: None
    """
    status._warned_unknown.clear()
    yield
    status._warned_unknown.clear()


def test_status_class_map_covers_all_profile_entries_and_is_read_only():
    """Verify the constant table matches the issue specification and is immutable.

    :return: None
    """
    assert dict(STATUS_CLASS_MAP) == dict(EXPECTED_MAPPING)
    assert set(STATUS_CLASS_MAP.values()) == set(STATUS_CLASSES)
    assert len(STATUS_CLASSES) == 4
    with pytest.raises(TypeError):
        STATUS_CLASS_MAP["newStatus"] = "unknown"  # type: ignore[index]


@pytest.mark.parametrize(("raw_status", "expected_class"), EXPECTED_MAPPING)
def test_to_status_class_maps_every_known_value_without_warning(
    raw_status: str,
    expected_class: str,
    caplog: pytest.LogCaptureFixture,
):
    """Map every known DATEX II value to its class without logging a warning.

    :param raw_status: known DATEX II status string
    :param expected_class: expected AFIR status class
    :param caplog: pytest log capture fixture
    :return: None
    """
    with caplog.at_level(logging.WARNING, logger="etl.afir.status"):
        result = to_status_class(raw_status)

    assert result == expected_class
    assert caplog.records == []


def test_to_status_class_unknown_value_warns_once_per_value(
    caplog: pytest.LogCaptureFixture,
):
    """Map unknown strings to ``unknown`` and log one warning per distinct value.

    :param caplog: pytest log capture fixture
    :return: None
    """
    with caplog.at_level(logging.WARNING, logger="etl.afir.status"):
        assert to_status_class("maintenance") == "unknown"
        assert to_status_class("maintenance") == "unknown"
        assert to_status_class("Available") == "unknown"
        assert to_status_class("") == "unknown"
        assert to_status_class("") == "unknown"

    warnings = [r.getMessage() for r in caplog.records]
    assert len(warnings) == 3
    assert "'maintenance'" in warnings[0]
    assert "'Available'" in warnings[1]
    assert "''" in warnings[2]


def test_to_status_class_missing_values_warn_once(caplog: pytest.LogCaptureFixture):
    """Treat ``None`` and ``NaN`` as missing values with a single warning.

    :param caplog: pytest log capture fixture
    :return: None
    """
    with caplog.at_level(logging.WARNING, logger="etl.afir.status"):
        assert to_status_class(None) == "unknown"
        assert to_status_class(None) == "unknown"
        assert to_status_class(float("nan")) == "unknown"  # type: ignore[arg-type]

    assert len(caplog.records) == 1
    assert "None" in caplog.records[0].getMessage()


@pytest.mark.parametrize(
    "fixture_name",
    [
        "dyn_snapshot.json",
        "dyn_tesla_like.json",
        "dyn_enbw_like.json",
        "dyn_gpjoule_like.json",
    ],
)
def test_to_status_class_with_dynamic_fixtures(
    fixture_name: str,
    caplog: pytest.LogCaptureFixture,
):
    """Map all ``raw_status`` values parsed from the synthetic dynamic fixtures.

    :param fixture_name: fixture file name under ``etl/afir/tests/fixtures``
    :param caplog: pytest log capture fixture
    :return: None
    """
    df, _ = parse_dynamic(
        load_payload(FIXTURES / fixture_name),
        offer_id="offer-test",
        fetched_at=FETCHED_AT,
    )
    with caplog.at_level(logging.WARNING, logger="etl.afir.status"):
        classes = df["raw_status"].map(to_status_class)

    assert set(classes).issubset(set(STATUS_CLASSES))
    assert caplog.records == []
