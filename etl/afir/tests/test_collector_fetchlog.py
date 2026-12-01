"""Tests for the fetch log (files live in ``tmp_path``)."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from etl.afir.collector.fetchlog import (
    FetchLogResult,
    append_fetchlog,
    append_receiver_heartbeat,
    iter_fetchlog,
)

LAST_MODIFIED = "Mon, 30 Nov 2026 08:00:17 GMT"
RUN_AT = datetime(2026, 12, 1, 8, 15, 30, 250000, tzinfo=timezone.utc)


def _result(final_outcome: str = "not_modified", **fields) -> FetchLogResult:
    """Build an entry for offer ``offer-a``.

    :param final_outcome: how the drain ended
    :param fields: further fields of :class:`FetchLogResult`
    :return: the entry
    """
    return FetchLogResult("offer-a", "101", "dyn", final_outcome, **fields)


def test_path_format_and_line_content(tmp_path: Path) -> None:
    results = [_result(packages=3, http_status=304, last_modified=LAST_MODIFIED)]

    path = append_fetchlog(tmp_path, RUN_AT, results)

    assert path == tmp_path / "raw/afir/fetchlog/date=2026-12-01/08Z.jsonl"
    assert list(iter_fetchlog(path)) == [
        {
            "run_at": "2026-12-01T08:15:30.250+00:00",
            "results": [
                {
                    "offer_id": "offer-a",
                    "subscription_id": "101",
                    "kind": "dyn",
                    "packages": 3,
                    "final_outcome": "not_modified",
                    "reset": False,
                    "http_status": 304,
                    "last_modified": LAST_MODIFIED,
                    "bytes": 0,
                    "error": None,
                }
            ],
        }
    ]


def test_mixed_results_keep_their_order_and_fields(tmp_path: Path) -> None:
    results = [
        _result("not_modified", packages=2, http_status=304, bytes=1500),
        FetchLogResult("offer-b", "202", "stat", "empty", http_status=204),
        FetchLogResult(
            "offer-c", "303", "dyn", "unavailable", http_status=404, error="HTTP 404"
        ),
        FetchLogResult("offer-d", "404", "dyn", "error", error="ConnectTimeout"),
    ]

    path = append_fetchlog(tmp_path, RUN_AT, results)

    (run,) = iter_fetchlog(path)
    assert [r["offer_id"] for r in run["results"]] == [
        "offer-a",
        "offer-b",
        "offer-c",
        "offer-d",
    ]
    assert [r["final_outcome"] for r in run["results"]] == [
        "not_modified",
        "empty",
        "unavailable",
        "error",
    ]
    assert [r["kind"] for r in run["results"]] == ["dyn", "stat", "dyn", "dyn"]
    assert run["results"][0]["packages"] == 2
    assert run["results"][0]["bytes"] == 1500
    assert run["results"][2]["error"] == "HTTP 404"
    # No response, so no status.
    assert run["results"][3]["http_status"] is None


def test_reset_and_limit_are_recorded(tmp_path: Path) -> None:
    results = [
        _result("not_modified", packages=1, reset=True),
        FetchLogResult("offer-b", "202", "dyn", "limit", packages=500),
    ]

    path = append_fetchlog(tmp_path, RUN_AT, results)

    (run,) = iter_fetchlog(path)
    assert [
        (r["final_outcome"], r["reset"], r["packages"]) for r in run["results"]
    ] == [
        ("not_modified", True, 1),
        ("limit", False, 500),
    ]


def test_run_without_subscriptions_still_writes_a_line(tmp_path: Path) -> None:
    # The line proves the collector ran, so the period is not an outage.
    path = append_fetchlog(tmp_path, RUN_AT, [])

    assert list(iter_fetchlog(path)) == [
        {"run_at": "2026-12-01T08:15:30.250+00:00", "results": []}
    ]


def test_runs_of_one_hour_are_appended_in_order(tmp_path: Path) -> None:
    first = append_fetchlog(tmp_path, RUN_AT, [_result()])
    second = append_fetchlog(
        tmp_path, RUN_AT + timedelta(seconds=30), [_result("empty")]
    )

    assert first == second
    assert [run["run_at"] for run in iter_fetchlog(first)] == [
        "2026-12-01T08:15:30.250+00:00",
        "2026-12-01T08:16:00.250+00:00",
    ]


def test_hour_change_starts_a_new_file(tmp_path: Path) -> None:
    first = append_fetchlog(tmp_path, RUN_AT.replace(minute=59), [_result()])
    second = append_fetchlog(tmp_path, RUN_AT + timedelta(minutes=45), [_result()])

    assert first.name == "08Z.jsonl"
    assert second.name == "09Z.jsonl"


def test_file_name_uses_utc_not_the_given_offset(tmp_path: Path) -> None:
    berlin = timezone(timedelta(hours=1))
    # 00:30 in Berlin is 23:30 UTC of the previous day.
    run_at = datetime(2026, 12, 1, 0, 30, tzinfo=berlin)

    path = append_fetchlog(tmp_path, run_at, [_result()])

    assert path.parts[-2:] == ("date=2026-11-30", "23Z.jsonl")
    assert next(iter_fetchlog(path))["run_at"] == "2026-11-30T23:30:00.000+00:00"


def test_naive_run_at_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="time zone"):
        append_fetchlog(tmp_path, datetime(2026, 12, 1, 8, 15), [_result()])

    assert not (tmp_path / "raw").exists()


def test_unknown_final_outcome_is_rejected() -> None:
    # "data" is not a final outcome: a drain ends with 304, 204, 404, an error or
    # the limit.
    with pytest.raises(ValueError, match="final_outcome"):
        _result("data")


def test_non_ascii_error_text_stays_one_line(tmp_path: Path) -> None:
    path = append_fetchlog(tmp_path, RUN_AT, [_result("error", error="Fehler\näö")])

    assert len(path.read_bytes().splitlines()) == 1
    (run,) = iter_fetchlog(path)
    assert run["results"][0]["error"] == "Fehler\näö"


def test_torn_last_line_is_skipped_with_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = append_fetchlog(tmp_path, RUN_AT, [_result()])
    with path.open("ab") as handle:
        handle.write(b'{"run_at": "2026-12-01T08:16:00.250+00:00", "resu')

    with caplog.at_level(logging.WARNING):
        runs = list(iter_fetchlog(path))

    assert [run["run_at"] for run in runs] == ["2026-12-01T08:15:30.250+00:00"]
    assert "truncated or invalid line" in caplog.text


def test_invalid_line_in_the_middle_does_not_hide_later_runs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = append_fetchlog(tmp_path, RUN_AT, [_result()])
    with path.open("ab") as handle:
        # Not JSON, a JSON array and bytes that are no UTF-8.
        handle.write(b"garbage\n[1, 2]\n\xff\xfe\n")
    append_fetchlog(tmp_path, RUN_AT + timedelta(seconds=30), [_result()])

    with caplog.at_level(logging.WARNING):
        runs = list(iter_fetchlog(path))

    assert len(runs) == 2
    assert caplog.text.count("truncated or invalid line") == 3


def test_missing_file_raises_oserror(tmp_path: Path) -> None:
    with pytest.raises(OSError):
        list(iter_fetchlog(tmp_path / "missing.jsonl"))


def test_first_run_after_a_torn_line_is_lost_with_it(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # The torn line has no line break, so the next append continues it. Both
    # runs are lost (counted as outage); the run after them reads normally.
    path = append_fetchlog(tmp_path, RUN_AT, [_result()])
    with path.open("ab") as handle:
        handle.write(b'{"run_at": "2026-12-01T08:16:00.250+00:00", "resu')
    append_fetchlog(tmp_path, RUN_AT + timedelta(seconds=60), [_result()])
    append_fetchlog(tmp_path, RUN_AT + timedelta(seconds=90), [_result()])

    with caplog.at_level(logging.WARNING):
        runs = list(iter_fetchlog(path))

    assert [run["run_at"] for run in runs] == [
        "2026-12-01T08:15:30.250+00:00",
        "2026-12-01T08:17:00.250+00:00",
    ]
    assert caplog.text.count("truncated or invalid line") == 1


def test_receiver_heartbeat_writes_source_alive_and_packages(tmp_path: Path) -> None:
    path = append_receiver_heartbeat(tmp_path, RUN_AT, {"offer-c": 4, "offer-d": 0})

    assert path == tmp_path / "raw/afir/fetchlog/date=2026-12-01/08Z.jsonl"
    assert list(iter_fetchlog(path)) == [
        {
            "run_at": "2026-12-01T08:15:30.250+00:00",
            "source": "receiver",
            "alive": True,
            "packages": {"offer-c": 4, "offer-d": 0},
        }
    ]


def test_receiver_heartbeat_rejects_naive_timestamp(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="time zone"):
        append_receiver_heartbeat(tmp_path, datetime(2026, 12, 1, 8, 15), {})
