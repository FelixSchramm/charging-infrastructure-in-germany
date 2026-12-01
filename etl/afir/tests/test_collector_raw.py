"""Tests for the raw package storage (files live in ``tmp_path``)."""

from __future__ import annotations

import gzip
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from etl.afir.collector.client import FetchResult
from etl.afir.collector.config import Subscription
from etl.afir.collector.raw import RawWrite, append_raw, iter_raw

LAST_MODIFIED = "Mon, 30 Nov 2026 08:00:17 GMT"
ETAG = '"Mon, 30 Nov 2026 08:00:17.148 GMT"'
NOW = datetime(2026, 12, 1, 8, 15, 30, 250000, tzinfo=timezone.utc)

SUB = Subscription("offer-a", "101", "dyn", "operator-a")


def _data(
    body: bytes = b'{"n": 1}',
    etag: str | None = ETAG,
    content_type: str = "application/json",
) -> FetchResult:
    """Build a ``data`` fetch result.

    :param body: package bytes
    :param etag: ``ETag`` header, ``None`` for none
    :param content_type: ``Content-Type`` header
    :return: result with outcome ``data``
    """
    return FetchResult(
        "data",
        200,
        body=body,
        last_modified=LAST_MODIFIED,
        etag=etag,
        content_type=content_type,
    )


def _bodies(path: Path) -> list[str]:
    """Read all bodies of an hourly file.

    :param path: hourly file
    :return: ``body`` of each record in file order
    """
    return [record["body"] for record in iter_raw(path)]


def test_path_format_and_record_content(tmp_path: Path) -> None:
    written = append_raw(tmp_path, SUB, _data(), NOW)

    assert written.path == (
        tmp_path / "raw/afir/dyn/offer_id=offer-a/date=2026-12-01/08Z.jsonl.gz"
    )
    # The gzip member is the only content of a new file.
    assert written == RawWrite(written.path, written.path.stat().st_size)
    assert list(iter_raw(written.path)) == [
        {
            "fetched_at": "2026-12-01T08:15:30.250+00:00",
            "subscription_id": "101",
            "last_modified": LAST_MODIFIED,
            "etag": ETAG,
            "content_type": "application/json",
            "body": '{"n": 1}',
        }
    ]


def test_stat_kind_gets_its_own_directory(tmp_path: Path) -> None:
    sub = Subscription("offer-s", "202", "stat", "operator-s")

    written = append_raw(tmp_path, sub, _data(), NOW)

    assert written.path.relative_to(tmp_path).parts[:4] == (
        "raw",
        "afir",
        "stat",
        "offer_id=offer-s",
    )


def test_file_name_uses_utc_not_the_given_offset(tmp_path: Path) -> None:
    berlin = timezone(timedelta(hours=1))
    # 00:30 in Berlin is 23:30 UTC of the previous day.
    fetched_at = datetime(2026, 12, 1, 0, 30, tzinfo=berlin)

    written = append_raw(tmp_path, SUB, _data(), fetched_at)

    assert written.path.parts[-2:] == ("date=2026-11-30", "23Z.jsonl.gz")
    record = next(iter_raw(written.path))
    assert record["fetched_at"] == "2026-11-30T23:30:00.000+00:00"


def test_hour_change_starts_a_new_file(tmp_path: Path) -> None:
    first = append_raw(tmp_path, SUB, _data(b"a"), NOW.replace(minute=59))
    second = append_raw(
        tmp_path, SUB, _data(b"b"), NOW + timedelta(hours=1, minutes=-15)
    )

    assert first.path.name == "08Z.jsonl.gz"
    assert second.path.name == "09Z.jsonl.gz"
    assert _bodies(first.path) == ["a"]
    assert _bodies(second.path) == ["b"]


def test_packages_of_the_same_second_keep_their_order(tmp_path: Path) -> None:
    written = [
        append_raw(tmp_path, SUB, _data(f"package {i}".encode()), NOW) for i in range(5)
    ]

    assert {w.path for w in written} == {written[0].path}
    assert _bodies(written[0].path) == [f"package {i}" for i in range(5)]
    assert sum(w.bytes_written for w in written) == written[0].path.stat().st_size


def test_offers_are_stored_separately(tmp_path: Path) -> None:
    other = Subscription("offer-b", "303", "dyn", "operator-b")

    first = append_raw(tmp_path, SUB, _data(b"a"), NOW)
    second = append_raw(tmp_path, other, _data(b"b"), NOW)

    assert first.path != second.path
    assert _bodies(first.path) == ["a"]
    assert _bodies(second.path) == ["b"]


def test_file_is_a_plain_multi_member_gzip(tmp_path: Path) -> None:
    append_raw(tmp_path, SUB, _data(b"a"), NOW)
    written = append_raw(tmp_path, SUB, _data(b"b"), NOW)

    # The normal gzip reader sees both members as one text stream.
    lines = gzip.decompress(written.path.read_bytes()).decode("utf-8").splitlines()
    assert len(lines) == 2


@pytest.mark.parametrize(
    "body, content_type",
    [
        (b'{"a": "M\xc3\xbcnchen", "b": "line\\nbreak"}', "application/json"),
        (
            b'<?xml version="1.0"?>\n<d>\n  <x a="1"/>\r\n</d>\n',
            "text/xml;charset=UTF-8",
        ),
        # ISO-8859-1 umlaut: not valid UTF-8, must still come back byte-identical.
        (b'<?xml version="1.0" encoding="ISO-8859-1"?><d>M\xfcnchen</d>', "text/xml"),
    ],
)
def test_body_reads_back_identical(
    tmp_path: Path, body: bytes, content_type: str
) -> None:
    written = append_raw(tmp_path, SUB, _data(body, content_type=content_type), NOW)

    (record,) = iter_raw(written.path)
    assert record["body"].encode("utf-8", "surrogateescape") == body
    assert record["content_type"] == content_type


def test_missing_headers_are_stored_as_null(tmp_path: Path) -> None:
    result = FetchResult("data", 200, body=b"x", content_type="application/json")

    written = append_raw(tmp_path, SUB, result, NOW)

    (record,) = iter_raw(written.path)
    assert record["etag"] is None
    assert record["last_modified"] is None


@pytest.mark.parametrize(
    "result",
    [
        FetchResult("not_modified", 304),
        FetchResult("empty", 204),
        FetchResult("error", message="boom"),
        FetchResult("data", 200),  # no body
    ],
)
def test_only_data_with_body_is_written(tmp_path: Path, result: FetchResult) -> None:
    with pytest.raises(ValueError, match="only outcome 'data'"):
        append_raw(tmp_path, SUB, result, NOW)

    assert not (tmp_path / "raw").exists()


def test_naive_fetch_time_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="time zone"):
        append_raw(tmp_path, SUB, _data(), NOW.replace(tzinfo=None))

    assert not (tmp_path / "raw").exists()


@pytest.mark.parametrize(
    "kind, offer_id",
    [
        ("dyn", "../escape"),
        ("dyn", "a/b"),
        ("dyn", ".."),
        ("dyn", ".hidden"),
        ("dyn", "with space"),
        ("../dyn", "offer-a"),
        ("dyn", "umlaut-ü"),
    ],
)
def test_unsafe_directory_names_are_rejected(
    tmp_path: Path, kind: str, offer_id: str
) -> None:
    sub = Subscription(offer_id, "101", kind, "operator-a")

    with pytest.raises(ValueError, match="not usable as a directory name"):
        append_raw(tmp_path, sub, _data(), NOW)

    assert not (tmp_path / "raw").exists()


def test_numeric_and_dotted_offer_ids_are_accepted(tmp_path: Path) -> None:
    sub = Subscription("840234022.v2_x-1", "101", "dyn", "operator-a")

    written = append_raw(tmp_path, sub, _data(), NOW)

    assert written.path.parent.parent.name == "offer_id=840234022.v2_x-1"


def test_truncated_last_member_is_skipped(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    append_raw(tmp_path, SUB, _data(b"first"), NOW)
    append_raw(tmp_path, SUB, _data(b"second"), NOW)
    last = append_raw(tmp_path, SUB, _data(b"third" * 50), NOW)
    path = last.path
    # Power cut in the middle of the last write.
    path.write_bytes(path.read_bytes()[: -last.bytes_written // 2])

    with caplog.at_level(logging.WARNING):
        bodies = _bodies(path)

    assert bodies == ["first", "second"]
    assert "damaged data" in caplog.text


def test_every_cut_in_the_last_member_keeps_the_earlier_records(
    tmp_path: Path,
) -> None:
    append_raw(tmp_path, SUB, _data(b"first"), NOW)
    last = append_raw(tmp_path, SUB, _data(b"second"), NOW)
    complete = last.path.read_bytes()
    first_member_size = len(complete) - last.bytes_written

    # A cut inside the second member must never abort the read or lose "first".
    for cut in range(first_member_size + 1, len(complete)):
        last.path.write_bytes(complete[:cut])
        bodies = _bodies(last.path)
        assert bodies[0] == "first"
        assert bodies in (["first"], ["first", "second"])


def test_damage_in_the_middle_ends_the_read_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    first = append_raw(tmp_path, SUB, _data(b"first"), NOW)
    torn = append_raw(tmp_path, SUB, _data(b"second" * 50), NOW)
    path = first.path
    path.write_bytes(path.read_bytes()[: -torn.bytes_written // 2])
    # The collector restarted and appended to the same hour.
    append_raw(tmp_path, SUB, _data(b"third"), NOW)

    with caplog.at_level(logging.WARNING):
        bodies = _bodies(path)

    assert bodies == ["first"]
    assert "damaged data" in caplog.text


def test_invalid_complete_lines_are_skipped(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    written = append_raw(tmp_path, SUB, _data(b"first"), NOW)
    with written.path.open("ab") as handle:
        handle.write(gzip.compress(b"not json\n"))
        handle.write(gzip.compress(b"[1, 2]\n"))
    append_raw(tmp_path, SUB, _data(b"second"), NOW)

    with caplog.at_level(logging.WARNING):
        bodies = _bodies(written.path)

    assert bodies == ["first", "second"]
    assert caplog.text.count("truncated or invalid line") == 2


def test_push_metadata_fields_are_stored_when_provided(tmp_path: Path) -> None:
    written = append_raw(
        tmp_path,
        SUB,
        _data(),
        NOW,
        source="push",
        received_at="2026-12-01T08:15:30.250123456+00:00",
        seq=7,
    )

    (record,) = iter_raw(written.path)
    assert record["source"] == "push"
    assert record["received_at"] == "2026-12-01T08:15:30.250123456+00:00"
    assert record["seq"] == 7
