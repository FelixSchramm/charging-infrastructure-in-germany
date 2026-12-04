"""Tests for the AFIR collector configuration and subscription list."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from etl.afir.collector.config import (
    DEFAULT_BASE_URL,
    DEFAULT_DATA_DIR,
    DEFAULT_REQUEST_TIMEOUT_SECONDS,
    ConfigError,
    Subscription,
    load_config,
    load_subscriptions,
    resolve_daily_min_free_gb,
)

EXAMPLE_FILE = (
    Path(__file__).resolve().parents[1] / "deploy" / ("subscriptions.example.json")
)


def _entry(**overrides: object) -> dict[str, object]:
    """Build one valid synthetic subscription entry.

    :param overrides: fields to replace; a value of ``None`` removes the field
    :return: subscription object as it appears in the JSON file
    """
    entry: dict[str, object] = {
        "offer_id": "offer-1",
        "subscription_id": 101,
        "kind": "dyn",
        "operator": "operator-a",
    }
    entry.update(overrides)
    return {key: value for key, value in entry.items() if value is not None}


def _write(tmp_path: Path, content: object) -> Path:
    """Write ``content`` as JSON into a temporary subscription file.

    :param tmp_path: temporary directory provided by pytest
    :param content: JSON-serialisable value
    :return: path of the written file
    """
    path = tmp_path / "subscriptions.json"
    path.write_text(json.dumps(content), encoding="utf-8")
    return path


def test_load_valid_list_with_default_mode(tmp_path: Path) -> None:
    """Verify a valid list is parsed in order and ``mode`` defaults to pull.

    :param tmp_path: temporary directory provided by pytest
    :return: None
    """
    path = _write(
        tmp_path,
        [
            _entry(),
            _entry(subscription_id="102", kind="stat", operator="operator-b"),
            _entry(subscription_id=103, mode="push"),
        ],
    )

    assert load_subscriptions(path) == [
        Subscription("offer-1", "101", "dyn", "operator-a", "pull"),
        Subscription("offer-1", "102", "stat", "operator-b", "pull"),
        Subscription("offer-1", "103", "dyn", "operator-a", "push"),
    ]


def test_example_file_is_valid() -> None:
    """Verify the public template parses and covers all three variants.

    :return: None
    """
    subscriptions = load_subscriptions(EXAMPLE_FILE)

    assert len(subscriptions) == 3
    assert {(s.kind, s.mode) for s in subscriptions} == {
        ("stat", "pull"),
        ("dyn", "pull"),
        ("dyn", "push"),
    }


def test_load_empty_list(tmp_path: Path) -> None:
    """Verify an empty array is valid and yields no subscriptions.

    :param tmp_path: temporary directory provided by pytest
    :return: None
    """
    assert load_subscriptions(_write(tmp_path, [])) == []


def test_broken_json(tmp_path: Path) -> None:
    """Verify malformed JSON raises a clear ``ConfigError``.

    :param tmp_path: temporary directory provided by pytest
    :return: None
    """
    path = tmp_path / "subscriptions.json"
    path.write_text('[{"offer_id": ', encoding="utf-8")

    with pytest.raises(ConfigError, match="not valid JSON"):
        load_subscriptions(path)


def test_missing_file(tmp_path: Path) -> None:
    """Verify a missing file raises ``ConfigError`` instead of ``OSError``.

    :param tmp_path: temporary directory provided by pytest
    :return: None
    """
    with pytest.raises(ConfigError, match="cannot read"):
        load_subscriptions(tmp_path / "absent.json")


@pytest.mark.parametrize("content", [{"subscriptions": []}, "text", 5])
def test_top_level_must_be_array(tmp_path: Path, content: object) -> None:
    """Verify anything but a JSON array at the top level is rejected.

    :param tmp_path: temporary directory provided by pytest
    :param content: invalid top-level JSON value
    :return: None
    """
    with pytest.raises(ConfigError, match="JSON array"):
        load_subscriptions(_write(tmp_path, content))


def test_entry_must_be_object(tmp_path: Path) -> None:
    """Verify a non-object list element is rejected with its position.

    :param tmp_path: temporary directory provided by pytest
    :return: None
    """
    with pytest.raises(ConfigError, match=r"subscriptions\[1\]: must be a JSON object"):
        load_subscriptions(_write(tmp_path, [_entry(), "oops"]))


@pytest.mark.parametrize("field", ["offer_id", "subscription_id", "kind", "operator"])
def test_missing_required_field(tmp_path: Path, field: str) -> None:
    """Verify each required field is reported by name when missing.

    :param tmp_path: temporary directory provided by pytest
    :param field: required field to drop
    :return: None
    """
    path = _write(tmp_path, [_entry(**{field: None})])

    with pytest.raises(ConfigError, match=f"missing field '{field}'"):
        load_subscriptions(path)


@pytest.mark.parametrize("field", ["offer_id", "operator"])
@pytest.mark.parametrize("value", ["", "   ", [], True])
def test_blank_or_wrong_type_text_field(
    tmp_path: Path, field: str, value: object
) -> None:
    """Verify empty or non-text values are rejected for free-text fields.

    :param tmp_path: temporary directory provided by pytest
    :param field: free-text field under test
    :param value: invalid value
    :return: None
    """
    path = _write(tmp_path, [_entry(**{field: value})])

    with pytest.raises(ConfigError, match=f"'{field}' must be a non-empty string"):
        load_subscriptions(path)


def test_unknown_field(tmp_path: Path) -> None:
    """Verify a misspelled field such as ``mdoe`` is not silently ignored.

    :param tmp_path: temporary directory provided by pytest
    :return: None
    """
    with pytest.raises(ConfigError, match="unknown fields.*mdoe"):
        load_subscriptions(_write(tmp_path, [_entry(mdoe="push")]))


@pytest.mark.parametrize("value", ["abc", "12a", "-1", "1.5", "", True, 1.5])
def test_non_numeric_subscription_id(tmp_path: Path, value: object) -> None:
    """Verify non-numeric ids fail and the id value is not echoed.

    :param tmp_path: temporary directory provided by pytest
    :param value: invalid subscription id
    :return: None
    """
    path = _write(tmp_path, [_entry(subscription_id=value)])

    with pytest.raises(ConfigError) as excinfo:
        load_subscriptions(path)

    assert "subscription_id" in str(excinfo.value)
    assert repr(value) not in str(excinfo.value)


def test_unknown_kind(tmp_path: Path) -> None:
    """Verify an unknown ``kind`` names the bad value and the allowed ones.

    :param tmp_path: temporary directory provided by pytest
    :return: None
    """
    with pytest.raises(ConfigError, match="unknown kind 'static'"):
        load_subscriptions(_write(tmp_path, [_entry(kind="static")]))


def test_unknown_mode(tmp_path: Path) -> None:
    """Verify an unknown ``mode`` names the bad value and the allowed ones.

    :param tmp_path: temporary directory provided by pytest
    :return: None
    """
    with pytest.raises(ConfigError, match="unknown mode 'stream'"):
        load_subscriptions(_write(tmp_path, [_entry(mode="stream")]))


def test_push_only_for_dyn(tmp_path: Path) -> None:
    """Verify ``push`` combined with ``stat`` is rejected.

    :param tmp_path: temporary directory provided by pytest
    :return: None
    """
    path = _write(tmp_path, [_entry(kind="stat", mode="push")])

    with pytest.raises(ConfigError, match="only allowed for kind 'dyn'"):
        load_subscriptions(path)


@pytest.mark.parametrize("second_id", [101, "101"])
def test_duplicate_subscription_id(tmp_path: Path, second_id: object) -> None:
    """Verify a repeated id fails whether written as number or string.

    :param tmp_path: temporary directory provided by pytest
    :param second_id: second occurrence of id 101
    :return: None
    """
    path = _write(tmp_path, [_entry(), _entry(subscription_id=second_id)])

    with pytest.raises(
        ConfigError, match=r"subscriptions\[1\]: duplicate .*subscriptions\[0\]"
    ):
        load_subscriptions(path)


def test_config_defaults() -> None:
    """Verify an empty environment yields the documented defaults.

    :return: None
    """
    config = load_config({})

    assert config.data_dir == DEFAULT_DATA_DIR
    assert config.subscriptions_file == Path("/secrets/subscriptions.json")
    assert config.cert_file == Path("/secrets/client.crt.pem")
    assert config.key_file == Path("/secrets/client.key.pem")
    assert config.base_url == DEFAULT_BASE_URL
    assert config.poll_seconds == 30
    assert config.max_packages_per_drain == 500
    assert config.cursor_max_age_min == 60
    assert config.min_free_gb == 10.0
    assert config.request_timeout_seconds == DEFAULT_REQUEST_TIMEOUT_SECONDS


def test_config_from_environment() -> None:
    """Verify every ``AFIR_*`` variable is picked up and stripped.

    :return: None
    """
    config = load_config(
        {
            "AFIR_DATA_DIR": "/var/afir",
            "AFIR_SUBSCRIPTIONS_FILE": " /etc/subs.json ",
            "AFIR_CERT_FILE": "/etc/c.pem",
            "AFIR_KEY_FILE": "/etc/k.pem",
            "AFIR_BASE_URL": "http://127.0.0.1:9/api",
            "AFIR_POLL_SECONDS": "5",
            "AFIR_MAX_PACKAGES_PER_DRAIN": "7",
            "AFIR_CURSOR_MAX_AGE_MIN": "15",
            "AFIR_MIN_FREE_GB": "2.5",
            "AFIR_REQUEST_TIMEOUT_SECONDS": "45.5",
        }
    )

    assert config.data_dir == Path("/var/afir")
    assert config.subscriptions_file == Path("/etc/subs.json")
    assert config.cert_file == Path("/etc/c.pem")
    assert config.key_file == Path("/etc/k.pem")
    assert config.base_url == "http://127.0.0.1:9/api"
    assert config.poll_seconds == 5
    assert config.max_packages_per_drain == 7
    assert config.cursor_max_age_min == 15
    assert config.min_free_gb == 2.5
    assert config.request_timeout_seconds == 45.5


def test_config_blank_values_use_defaults() -> None:
    """Verify blank variables count as unset, as docker compose may pass them.

    :return: None
    """
    config = load_config(
        {
            "AFIR_DATA_DIR": "  ",
            "AFIR_BASE_URL": "",
            "AFIR_POLL_SECONDS": " ",
            "AFIR_MIN_FREE_GB": " ",
            "AFIR_REQUEST_TIMEOUT_SECONDS": " ",
        }
    )

    assert config.data_dir == DEFAULT_DATA_DIR
    assert config.base_url == DEFAULT_BASE_URL
    assert config.poll_seconds == 30
    assert config.min_free_gb == 10.0
    assert config.request_timeout_seconds == DEFAULT_REQUEST_TIMEOUT_SECONDS


def test_config_cli_data_dir_wins(tmp_path: Path) -> None:
    """Verify the ``--data-dir`` override beats ``AFIR_DATA_DIR``.

    :param tmp_path: temporary directory provided by pytest
    :return: None
    """
    config = load_config({"AFIR_DATA_DIR": "/var/afir"}, data_dir=tmp_path)

    assert config.data_dir == tmp_path


@pytest.mark.parametrize(
    "name",
    ["AFIR_POLL_SECONDS", "AFIR_MAX_PACKAGES_PER_DRAIN", "AFIR_CURSOR_MAX_AGE_MIN"],
)
@pytest.mark.parametrize("value", ["abc", "1.5", "0", "-3"])
def test_config_invalid_numbers(name: str, value: str) -> None:
    """Verify non-integer and non-positive numbers name the variable.

    :param name: numeric environment variable
    :param value: invalid value
    :return: None
    """
    with pytest.raises(ConfigError, match=name):
        load_config({name: value})


@pytest.mark.parametrize("value", ["abc", "0", "-3", "nan", "inf", "-inf"])
def test_config_invalid_min_free_gb(value: str) -> None:
    """Verify invalid ``AFIR_MIN_FREE_GB`` values raise ``ConfigError``.

    :param value: invalid threshold value
    :return: None
    """
    with pytest.raises(ConfigError, match="AFIR_MIN_FREE_GB"):
        load_config({"AFIR_MIN_FREE_GB": value})


@pytest.mark.parametrize("value", ["abc", "0", "-3", "nan", "inf", "-inf"])
def test_config_invalid_request_timeout(value: str) -> None:
    """Verify invalid ``AFIR_REQUEST_TIMEOUT_SECONDS`` values raise ``ConfigError``.

    :param value: invalid timeout value
    :return: None
    """
    with pytest.raises(ConfigError, match="AFIR_REQUEST_TIMEOUT_SECONDS"):
        load_config({"AFIR_REQUEST_TIMEOUT_SECONDS": value})


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, 5.0),
        ({"AFIR_DAILY_MIN_FREE_GB": " "}, 5.0),
        ({"AFIR_DAILY_MIN_FREE_GB": "2.5"}, 2.5),
        ({"AFIR_MIN_FREE_GB": "20"}, 5.0),
    ],
)
def test_resolve_daily_min_free_gb(env: dict[str, str], expected: float) -> None:
    """Verify ``AFIR_DAILY_MIN_FREE_GB`` defaults to 5 GiB, apart from the collector.

    :param env: environment mapping
    :param expected: resolved threshold in GiB
    :return: None
    """
    assert resolve_daily_min_free_gb(env) == expected


@pytest.mark.parametrize("value", ["abc", "0", "-3", "nan", "inf"])
def test_resolve_daily_min_free_gb_invalid(value: str) -> None:
    """Verify invalid ``AFIR_DAILY_MIN_FREE_GB`` values raise ``ConfigError``.

    :param value: invalid threshold value
    :return: None
    """
    with pytest.raises(ConfigError, match="AFIR_DAILY_MIN_FREE_GB"):
        resolve_daily_min_free_gb({"AFIR_DAILY_MIN_FREE_GB": value})
