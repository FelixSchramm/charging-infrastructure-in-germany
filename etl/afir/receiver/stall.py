"""Push stall watcher for the AFIR push receiver (#153).

The Mobilithek pauses a push subscription after a failed delivery (for example a
receiver restart) and drops packages during long pauses. The receiver itself
stays healthy, so nobody notices. :class:`StallWatcher` remembers, per push
subscription, when the last package was stored and reports a stall once the gap
exceeds ``AFIR_PUSH_STALL_MINUTES``: one WARNING per stall (optionally repeated
every ``AFIR_PUSH_STALL_REMIND_HOURS``), one INFO on recovery and, if configured,
a Telegram message for both.
"""

from __future__ import annotations

import json
import logging
import threading
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

from etl.afir.collector.config import Subscription

logger = logging.getLogger(__name__)

DEFAULT_STALL_MINUTES = 15.0
DEFAULT_REMIND_HOURS = 6.0
TELEGRAM_TIMEOUT_SECONDS = 10.0
RUNBOOK_HINT = "Im Portal Pull speichern, dann Push speichern (RUNBOOK 4.6)."

_NS_PER_MINUTE = 60 * 1_000_000_000

Notifier = Callable[[str], None]


def _iso_utc(ts_ns: int) -> str:
    """Format epoch nanoseconds as an ISO 8601 UTC timestamp (seconds).

    :param ts_ns: nanoseconds since the Unix epoch
    :return: e.g. ``2026-12-10T08:15:00+00:00``
    """
    dt = datetime.fromtimestamp(ts_ns // 1_000_000_000, tz=timezone.utc)
    return dt.isoformat(timespec="seconds")


def telegram_notifier(bot_token: str, chat_id: str) -> Notifier:
    """Build a notifier that sends a plain text message via the Telegram Bot API.

    Every error is logged and swallowed so alerting never disturbs the receiver.
    The bot token is never logged.

    :param bot_token: Telegram bot token
    :param chat_id: target chat id
    :return: callable taking the message text
    """
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"

    def _send(text: str) -> None:
        body = json.dumps({"chat_id": chat_id, "text": text}).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(
                request, timeout=TELEGRAM_TIMEOUT_SECONDS
            ) as response:
                response.read()
        except Exception as exc:  # noqa: BLE001 - alerting must never raise
            logger.warning(
                "Telegram-Benachrichtigung fehlgeschlagen: %s", type(exc).__name__
            )

    return _send


@dataclass
class _SubState:
    """Mutable watch state of one push subscription."""

    operator: str
    offer_id: str
    last_package_ns: int | None
    since_ns: int | None
    stalled: bool = False
    last_alert_ns: int = 0


class StallWatcher:
    """Track the last stored package per push subscription and report stalls.

    :param subscriptions: configured subscriptions; only ``mode == "push"`` are watched
    :param start_ns: process start time; the stall deadline counts from here until
        the first package arrives (a restart is the typical trigger). ``None``
        starts the deadline at the first :meth:`check` (the receiver runs one
        right after start)
    :param stall_minutes: minutes without packages before a stall is reported
    :param remind_hours: repeat the warning every N hours while stalled; ``0`` disables
    :param notifier: optional callable sending alert texts (e.g. Telegram)
    """

    def __init__(
        self,
        subscriptions: Sequence[Subscription],
        start_ns: int | None = None,
        *,
        stall_minutes: float = DEFAULT_STALL_MINUTES,
        remind_hours: float = DEFAULT_REMIND_HOURS,
        notifier: Notifier | None = None,
    ) -> None:
        self._stall_ns = int(stall_minutes * _NS_PER_MINUTE)
        self._remind_ns = int(remind_hours * 60 * _NS_PER_MINUTE)
        self._notifier = notifier
        self._lock = threading.Lock()
        self._subs: dict[str, _SubState] = {
            sub.offer_id: _SubState(
                operator=sub.operator,
                offer_id=sub.offer_id,
                last_package_ns=None,
                since_ns=start_ns,
            )
            for sub in sorted(subscriptions, key=lambda s: s.offer_id)
            if sub.mode == "push"
        }

    def record(self, offer_id: str, ts_ns: int) -> None:
        """Remember that a package for ``offer_id`` was stored at ``ts_ns``.

        Unknown or non-push offers are ignored. Test requests must not be passed.

        :param offer_id: offer identifier of the stored package
        :param ts_ns: storage time in epoch nanoseconds
        :return: ``None``
        """
        with self._lock:
            state = self._subs.get(offer_id)
            if state is not None:
                state.last_package_ns = ts_ns
                state.since_ns = ts_ns

    def _is_stalled(self, state: _SubState, now_ns: int) -> bool:
        if state.since_ns is None:
            return False
        return now_ns - state.since_ns > self._stall_ns

    def check(self, now_ns: int) -> list[str]:
        """Evaluate all subscriptions, log transitions and send alerts.

        :param now_ns: current time in epoch nanoseconds
        :return: alert texts emitted in this call (for tests and logging)
        """
        messages: list[str] = []
        with self._lock:
            for state in self._subs.values():
                if state.since_ns is None:
                    state.since_ns = now_ns
                stalled = self._is_stalled(state, now_ns)
                minutes = (now_ns - state.since_ns) // _NS_PER_MINUTE
                if stalled and not state.stalled:
                    state.stalled = True
                    state.last_alert_ns = now_ns
                    logger.warning(
                        "Push stall: %s (offer_id=%s) seit %d min ohne Pakete",
                        state.operator,
                        state.offer_id,
                        minutes,
                    )
                    messages.append(
                        f"AFIR-Push {state.operator} seit {minutes} min ohne Pakete. "
                        f"{RUNBOOK_HINT}"
                    )
                elif stalled and self._remind_ns > 0:
                    if now_ns - state.last_alert_ns >= self._remind_ns:
                        state.last_alert_ns = now_ns
                        hours = minutes / 60
                        logger.warning(
                            "Push stall: %s (offer_id=%s) weiterhin ohne Pakete "
                            "(%.1f h)",
                            state.operator,
                            state.offer_id,
                            hours,
                        )
                        messages.append(
                            f"AFIR-Push {state.operator} weiterhin ohne Pakete "
                            f"({hours:.1f} h). {RUNBOOK_HINT}"
                        )
                elif not stalled and state.stalled:
                    state.stalled = False
                    logger.info(
                        "Push recovered: %s (offer_id=%s) liefert wieder Pakete",
                        state.operator,
                        state.offer_id,
                    )
                    messages.append(
                        f"AFIR-Push {state.operator} liefert wieder Pakete."
                    )

        if self._notifier is not None:
            for text in messages:
                try:
                    self._notifier(text)
                except Exception as exc:  # noqa: BLE001 - alerting must never raise
                    logger.warning(
                        "Benachrichtigung fehlgeschlagen: %s", type(exc).__name__
                    )
        return messages

    def status(self, now_ns: int) -> list[dict[str, object]]:
        """Return the JSON-ready status of every watched push subscription.

        :param now_ns: current time in epoch nanoseconds
        :return: one dict per subscription with ``operator``, ``offer_id``,
            ``last_package_utc`` (``None`` before the first package) and ``stalled``
        """
        with self._lock:
            return [
                {
                    "operator": state.operator,
                    "offer_id": state.offer_id,
                    "last_package_utc": (
                        None
                        if state.last_package_ns is None
                        else _iso_utc(state.last_package_ns)
                    ),
                    "stalled": self._is_stalled(state, now_ns),
                }
                for state in self._subs.values()
            ]
