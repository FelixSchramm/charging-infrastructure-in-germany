"""Configuration and subscription list for the AFIR Mobilithek collector.

All ``AFIR_*`` environment variables of the collector are read here and
nowhere else. The private subscription list (JSON file outside the public
repository) is loaded and validated by :func:`load_subscriptions`.
"""

from __future__ import annotations

import json
import math
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

DEFAULT_DATA_DIR = Path("/data")
DEFAULT_CERT_FILE = Path("/secrets/client.crt.pem")
DEFAULT_KEY_FILE = Path("/secrets/client.key.pem")
DEFAULT_SUBSCRIPTIONS_FILE = Path("/secrets/subscriptions.json")
DEFAULT_BASE_URL = (
    "https://mobilithek.info:8443/mobilithek/api/v1.0/subscription/datexv3"
)
DEFAULT_POLL_SECONDS = 30
# With a 60 s timeout, continuously delivering offers no longer end their drain
# early; 500 stretched one cycle to 79 min on hal. 40 keeps a cycle around
# 10 min so every offer is polled well within AFIR_CURSOR_MAX_AGE_MIN.
DEFAULT_MAX_PACKAGES_PER_DRAIN = 40
DEFAULT_CURSOR_MAX_AGE_MIN = 60
# 2-4 % of Mobilithek requests take 20-33 s; with 20 s about half of all
# dynamic drains ended in a timeout. 60 s leaves headroom above that (#143).
DEFAULT_REQUEST_TIMEOUT_SECONDS = 60.0
DEFAULT_MIN_FREE_GB = 10.0
# Lower than the collector default so retention can still free space (see below).
DEFAULT_DAILY_MIN_FREE_GB = 5.0

KINDS = ("dyn", "stat")
MODES = ("pull", "push")
DEFAULT_MODE = "pull"

_REQUIRED_FIELDS = ("offer_id", "subscription_id", "kind", "operator")
_ALLOWED_FIELDS = (*_REQUIRED_FIELDS, "mode")


class ConfigError(ValueError):
    """Raised when the environment or the subscription list is invalid."""


@dataclass(frozen=True)
class Subscription:
    """One Mobilithek subscription of the collector.

    :param offer_id: Mobilithek offer identifier
    :param subscription_id: numeric subscription id (the API answers 400 otherwise)
    :param kind: ``"dyn"`` (dynamic status) or ``"stat"`` (static master data)
    :param operator: operator label, free text
    :param mode: ``"pull"`` (collector polls) or ``"push"`` (receiver #96, ``dyn`` only)
    """

    offer_id: str
    subscription_id: str
    kind: str
    operator: str
    mode: str = DEFAULT_MODE


@dataclass(frozen=True)
class CollectorConfig:
    """Collector settings resolved from the environment.

    :param data_dir: directory for raw data, state and logs
    :param subscriptions_file: path of the private subscription list
    :param cert_file: client certificate (PEM) for mTLS
    :param key_file: private key (PEM) for mTLS
    :param base_url: Mobilithek subscription endpoint without query string
    :param poll_seconds: pause between two pull cycles
    :param max_packages_per_drain: package limit per subscription and cycle
    :param cursor_max_age_min: a stored cursor older than this many minutes is
        reset because buffered packages may have expired (#69)
    :param min_free_gb: minimum free disk space in GiB required before writing
        raw data; below this threshold raw writes pause and cursors stay
        unchanged (#83)
    :param request_timeout_seconds: timeout in seconds of one Mobilithek
        request (connect and read)
    """

    data_dir: Path
    subscriptions_file: Path
    cert_file: Path
    key_file: Path
    base_url: str
    poll_seconds: int
    max_packages_per_drain: int
    cursor_max_age_min: int
    min_free_gb: float = DEFAULT_MIN_FREE_GB
    request_timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS


def _env_text(env: Mapping[str, str], name: str, default: str) -> str:
    """Read a stripped environment value; blank counts as unset.

    :param env: environment mapping
    :param name: variable name
    :param default: value used when the variable is unset or blank
    :return: stripped value or ``default``
    """
    return env.get(name, "").strip() or default


def _env_positive_int(env: Mapping[str, str], name: str, default: int) -> int:
    """Read a positive integer environment value.

    :param env: environment mapping
    :param name: variable name
    :param default: value used when the variable is unset or blank
    :return: parsed integer, at least 1
    :raises ConfigError: if the value is not an integer or smaller than 1
    """
    return _positive_int(_env_text(env, name, str(default)), name)


def _positive_int(raw: str, name: str) -> int:
    """Validate a positive integer configuration value.

    :param raw: value to parse
    :param name: setting name for errors
    :return: parsed integer, at least 1
    :raises ConfigError: if the value is not an integer or smaller than 1
    """
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from None
    if value < 1:
        raise ConfigError(f"{name} must be at least 1, got {value}")
    return value


def _env_positive_float(env: Mapping[str, str], name: str, default: float) -> float:
    """Read a positive finite float environment value.

    :param env: environment mapping
    :param name: variable name
    :param default: value used when the variable is unset or blank
    :return: parsed finite float strictly greater than 0
    :raises ConfigError: if the value is not a finite number > 0
    """
    raw = _env_text(env, name, str(default))
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from None
    if not math.isfinite(value) or value <= 0:
        raise ConfigError(f"{name} must be greater than 0, got {raw!r}")
    return value


def resolve_min_free_gb(env: Mapping[str, str] | None = None) -> float:
    """Read the minimum free disk space the collector needs to write raw data.

    :param env: environment mapping; defaults to ``os.environ``
    :return: minimum free space in GiB
    :raises ConfigError: if ``AFIR_MIN_FREE_GB`` is invalid
    """
    source = os.environ if env is None else env
    return _env_positive_float(source, "AFIR_MIN_FREE_GB", DEFAULT_MIN_FREE_GB)


def resolve_daily_min_free_gb(env: Mapping[str, str] | None = None) -> float:
    """Read the minimum free disk space the daily runner needs to build a day.

    It must stay below ``AFIR_MIN_FREE_GB``: raw retention only frees days that
    are already built, so a daily runner that stops together with the
    collector would leave both stuck until manual cleanup.

    :param env: environment mapping; defaults to ``os.environ``
    :return: minimum free space in GiB
    :raises ConfigError: if ``AFIR_DAILY_MIN_FREE_GB`` is invalid
    """
    source = os.environ if env is None else env
    return _env_positive_float(
        source, "AFIR_DAILY_MIN_FREE_GB", DEFAULT_DAILY_MIN_FREE_GB
    )


def load_config(
    env: Mapping[str, str] | None = None, data_dir: Path | None = None
) -> CollectorConfig:
    """Resolve the collector settings from ``AFIR_*`` environment variables.

    Unset or blank variables fall back to the defaults, which match
    ``etl/afir/deploy/.env.example``. Paths are not checked for existence here.

    :param env: environment mapping; defaults to ``os.environ``
    :param data_dir: value of the ``--data-dir`` CLI option, wins over the environment
    :return: resolved settings
    :raises ConfigError: if a numeric variable is invalid
    """
    env = os.environ if env is None else env
    return CollectorConfig(
        data_dir=data_dir
        or Path(_env_text(env, "AFIR_DATA_DIR", str(DEFAULT_DATA_DIR))),
        subscriptions_file=Path(
            _env_text(env, "AFIR_SUBSCRIPTIONS_FILE", str(DEFAULT_SUBSCRIPTIONS_FILE))
        ),
        cert_file=Path(_env_text(env, "AFIR_CERT_FILE", str(DEFAULT_CERT_FILE))),
        key_file=Path(_env_text(env, "AFIR_KEY_FILE", str(DEFAULT_KEY_FILE))),
        base_url=_env_text(env, "AFIR_BASE_URL", DEFAULT_BASE_URL),
        poll_seconds=_env_positive_int(env, "AFIR_POLL_SECONDS", DEFAULT_POLL_SECONDS),
        max_packages_per_drain=_env_positive_int(
            env, "AFIR_MAX_PACKAGES_PER_DRAIN", DEFAULT_MAX_PACKAGES_PER_DRAIN
        ),
        cursor_max_age_min=_env_positive_int(
            env, "AFIR_CURSOR_MAX_AGE_MIN", DEFAULT_CURSOR_MAX_AGE_MIN
        ),
        min_free_gb=resolve_min_free_gb(env),
        request_timeout_seconds=_env_positive_float(
            env, "AFIR_REQUEST_TIMEOUT_SECONDS", DEFAULT_REQUEST_TIMEOUT_SECONDS
        ),
    )


def _entry_text(entry: Mapping[str, object], field: str, where: str) -> str:
    """Read a required, non-empty text field; plain integers are accepted.

    :param entry: one subscription object from the JSON file
    :param field: field name
    :param where: position label for error messages, e.g. ``subscriptions[2]``
    :return: stripped text
    :raises ConfigError: if the field is missing, empty or not text/integer
    """
    if field not in entry:
        raise ConfigError(f"{where}: missing field {field!r}")
    value = entry[field]
    # bool is an int subclass; ``true`` must not pass as an id.
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}: field {field!r} must be a non-empty string")
    return value.strip()


def _parse_subscription(entry: object, where: str) -> Subscription:
    """Validate one JSON entry and build a :class:`Subscription`.

    :param entry: decoded JSON value of one list element
    :param where: position label for error messages, e.g. ``subscriptions[2]``
    :return: validated subscription
    :raises ConfigError: on missing or unknown fields and invalid values
    """
    if not isinstance(entry, dict):
        raise ConfigError(f"{where}: must be a JSON object")
    # Reject unknown keys so a typo such as "mdoe" cannot silently mean "pull".
    unknown = sorted(set(entry) - set(_ALLOWED_FIELDS))
    if unknown:
        raise ConfigError(f"{where}: unknown fields {unknown}")

    # The id value is deliberately left out of the messages: logs may be shared.
    subscription_id = _entry_text(entry, "subscription_id", where)
    if not (subscription_id.isascii() and subscription_id.isdigit()):
        raise ConfigError(f"{where}: field 'subscription_id' must be numeric")

    kind = _entry_text(entry, "kind", where)
    if kind not in KINDS:
        raise ConfigError(f"{where}: unknown kind {kind!r}, expected one of {KINDS}")
    mode = _entry_text(entry, "mode", where) if "mode" in entry else DEFAULT_MODE
    if mode not in MODES:
        raise ConfigError(f"{where}: unknown mode {mode!r}, expected one of {MODES}")
    if mode == "push" and kind != "dyn":
        raise ConfigError(f"{where}: mode 'push' is only allowed for kind 'dyn'")

    return Subscription(
        offer_id=_entry_text(entry, "offer_id", where),
        subscription_id=subscription_id,
        kind=kind,
        operator=_entry_text(entry, "operator", where),
        mode=mode,
    )


def load_subscriptions(path: Path) -> list[Subscription]:
    """Load and validate the subscription list from a JSON file.

    The file holds a JSON array of objects with the fields ``offer_id``,
    ``subscription_id``, ``kind``, ``operator`` and optionally ``mode``.
    An empty array is valid and returns an empty list.

    :param path: path of the private subscription list
    :return: validated subscriptions in file order
    :raises ConfigError: if the file is unreadable, not valid JSON, not an array,
        contains an invalid entry or repeats a ``subscription_id``
    """
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"cannot read subscriptions file {path}: {exc}") from exc
    except ValueError as exc:  # JSONDecodeError and UnicodeDecodeError
        raise ConfigError(
            f"subscriptions file {path} is not valid JSON: {exc}"
        ) from exc
    if not isinstance(raw, list):
        raise ConfigError(f"subscriptions file {path} must contain a JSON array")

    subscriptions: list[Subscription] = []
    first_seen: dict[str, int] = {}
    for index, entry in enumerate(raw):
        where = f"subscriptions[{index}]"
        subscription = _parse_subscription(entry, where)
        earlier = first_seen.get(subscription.subscription_id)
        if earlier is not None:
            raise ConfigError(
                f"{where}: duplicate subscription_id, "
                f"already used by subscriptions[{earlier}]"
            )
        first_seen[subscription.subscription_id] = index
        subscriptions.append(subscription)
    return subscriptions
