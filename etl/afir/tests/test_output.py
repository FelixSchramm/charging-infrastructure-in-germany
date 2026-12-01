"""Exercise the daily table and end state writer (etl/afir/output.py)."""

from datetime import date, datetime
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq
import pytest

from etl.afir import output
from etl.afir.coverage import day_bounds_utc
from etl.afir.daily import DAILY_COLUMNS, state_minutes
from etl.afir.events import STATE_COLUMNS, build_events
from etl.afir.output import (
    DAILY_SCHEMA,
    STATE_SCHEMA,
    merge_daily,
    write_daily,
    write_state,
)
from etl.afir.parser.parse_dynamic import parse_dynamic
from etl.afir.parser.parse_static import load_payload, parse_static
from etl.afir.prices import DAILY_PRICE_COLUMNS, daily_prices

FIXTURES = Path(__file__).parent / "fixtures"
OFFER = "dynamic"
DAY = date(2026, 11, 30)  # the fixture packages arrive 23:10-00:00 Berlin time
NEXT_DAY = date(2026, 12, 1)
FIRST = "DE*SYA*E1001*1"
SECOND = "DE*SYA*E1001*2"


@pytest.fixture(scope="module")
def pipeline():
    """Run the fixtures through the parsers, ``build_events`` and both tables.

    :return: dict with ``sites``, ``rates``, ``events``, ``carry_out``,
        ``minutes`` and ``prices`` of :data:`DAY`
    """
    sites, rates = parse_static(load_payload(FIXTURES / "stat_small.json"), "static")
    packages = []
    for path in sorted((FIXTURES / "dyn_sequence").glob("*.json")):
        document = load_payload(path)
        exchange = document["messageContainer"]["exchangeInformation"]
        generated = exchange["dynamicInformation"]["messageGenerationTimestamp"]
        fetched_at = pd.Timestamp(generated) + pd.Timedelta(seconds=1)
        packages.append(parse_dynamic(document, OFFER, fetched_at))
    events, carry_out = build_events(packages, sites, rates, None)
    start, end = (pd.Timestamp(t) for t in day_bounds_utc(DAY))
    minutes_of_day = pd.date_range(start, end, freq="1min", inclusive="left")
    alive = pd.DataFrame({"offer_id": OFFER, "minute": minutes_of_day, "alive": True})
    return {
        "sites": sites,
        "rates": rates,
        "events": events,
        "carry_out": carry_out,
        "minutes": state_minutes(events, None, alive, DAY),
        "prices": daily_prices(events, None, DAY),
    }


@pytest.fixture
def merged(pipeline):
    """Return the ``afir_daily`` rows of :data:`DAY`."""
    return merge_daily(pipeline["minutes"], pipeline["prices"], DAY)


def _partition(base: Path, dataset: str, day: str = "2026-11-30") -> Path:
    """Return the partition directory of a day.

    :param base: data directory
    :param dataset: ``curated/afir_daily`` or ``state/afir_state``
    :param day: ISO date of the partition
    :return: the ``date=`` directory
    """
    return base / dataset / f"date={day}"


def test_schemas_follow_the_modules_that_build_the_tables():
    """A column added to the daily or state tables must be added to the schemas."""
    assert DAILY_SCHEMA.names == ["date", *DAILY_COLUMNS, *DAILY_PRICE_COLUMNS[2:]]
    assert STATE_SCHEMA.names == STATE_COLUMNS


def test_merge_joins_minutes_and_prices_of_the_same_points(pipeline, merged):
    """One row per point has the minutes of #79/#80, the prices of #81 and the day."""
    minutes, prices = pipeline["minutes"], pipeline["prices"]

    assert list(merged.columns) == DAILY_SCHEMA.names
    assert len(merged) == len(minutes) == len(prices) == 3
    assert merged["date"].eq(DAY).all()
    # Sorted by offer and EVSE, so a re-run writes the same file.
    assert merged["evse_id"].tolist() == [FIRST, SECOND, "DE*SYB*E2001*1"]
    second = merged[merged["evse_id"] == SECOND].iloc[0]
    assert second["price_kwh_max"] == 0.62
    assert second["price_change_count"] == 1
    minute_columns = [c for c in DAILY_COLUMNS if c.endswith("_min")]
    assert second[minute_columns].sum() == 1440


def test_merge_rejects_tables_of_different_points(pipeline):
    """Minutes and prices built from different inputs must not be joined."""
    with pytest.raises(ValueError, match="same charging points"):
        merge_daily(pipeline["minutes"], pipeline["prices"].iloc[1:], DAY)
    with pytest.raises(ValueError, match="same charging points"):
        merge_daily(pipeline["minutes"].iloc[1:], pipeline["prices"], DAY)


def test_merge_keeps_the_same_evse_in_different_offers(pipeline):
    """The offer ID directs each price to the matching minutes row."""
    minutes = pipeline["minutes"].iloc[:1]
    prices = pipeline["prices"].iloc[:1]
    merged = merge_daily(
        pd.concat([minutes, minutes.assign(offer_id="other")]),
        pd.concat([prices.assign(offer_id="other", price_kwh_min=1.0), prices]),
        DAY,
    )

    assert merged["evse_id"].nunique() == 1
    assert merged.set_index("offer_id")["price_kwh_min"].to_dict() == {
        OFFER: prices["price_kwh_min"].item(),
        "other": 1.0,
    }


def test_merge_rejects_duplicate_point_keys(pipeline):
    """Duplicate keys would violate the daily table's row grain."""
    minutes = pipeline["minutes"]
    with pytest.raises(pd.errors.MergeError):
        merge_daily(pd.concat([minutes, minutes.iloc[:1]]), pipeline["prices"], DAY)


@pytest.mark.parametrize("day", [DAY, "2026-11-30"])
def test_write_daily_writes_schema_and_zstd(tmp_path, merged, day):
    """The file sits in the day's partition, with the schema's types, in ZSTD."""
    path = write_daily(merged, tmp_path, day)

    assert path == _partition(tmp_path, "curated/afir_daily") / "daily.parquet"
    assert pq.read_schema(path).equals(DAILY_SCHEMA)
    metadata = pq.ParquetFile(path).metadata
    assert metadata.num_rows == 3
    row_group = metadata.row_group(0)
    assert {row_group.column(i).compression for i in range(row_group.num_columns)} == {
        "ZSTD"
    }
    # The frame survives a round trip, missing values included.
    back = pd.read_parquet(path)
    pd.testing.assert_frame_equal(back, merged, check_dtype=False)
    assert back["currency"].tolist() == ["EUR", "EUR", "EUR"]


def test_write_daily_twice_leaves_no_duplicates(tmp_path, merged):
    """A re-run for the same day replaces the file instead of adding rows."""
    write_daily(merged, tmp_path, DAY)
    path = write_daily(merged, tmp_path, DAY)

    assert list(path.parent.iterdir()) == [path]
    back = pd.read_parquet(path)
    pd.testing.assert_frame_equal(back, merged, check_dtype=False)
    assert not back.duplicated(["date", "offer_id", "evse_id"]).any()


def test_write_daily_replaces_the_whole_partition(tmp_path, merged):
    """A correction drops rows and files of the earlier run, other days stay."""
    other_day = write_daily(merged.assign(date=NEXT_DAY), tmp_path, NEXT_DAY)
    write_daily(merged, tmp_path, DAY)
    partition = _partition(tmp_path, "curated/afir_daily")
    (partition / "part-0.parquet").write_bytes(b"left over of an older layout")
    (partition / ".daily.parquet.tmp").write_bytes(b"left over of a crash")
    (partition / "old").mkdir()
    (partition / "old" / "part-1.parquet").touch()

    path = write_daily(merged.iloc[:1], tmp_path, DAY)

    assert list(partition.iterdir()) == [path]
    assert pq.ParquetFile(path).read().num_rows == 1
    assert pq.ParquetFile(other_day).read().num_rows == len(merged)
    both_days = pd.read_parquet(partition.parent, partitioning=None)
    assert both_days["date"].value_counts().to_dict() == {DAY: 1, NEXT_DAY: len(merged)}


def test_write_daily_failure_keeps_the_old_partition(tmp_path, merged, monkeypatch):
    """A write that fails midway leaves the earlier file readable and complete."""
    path = write_daily(merged, tmp_path, DAY)

    def fail(*args, **kwargs):
        """Simulate a write error during Parquet serialization."""
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(output.pq, "write_table", fail)
        with pytest.raises(OSError, match="disk full"):
            write_daily(merged.iloc[:1], tmp_path, DAY)

    assert list(path.parent.parent.iterdir()) == [path.parent]
    assert pq.ParquetFile(path).read().num_rows == len(merged)
    write_daily(merged.iloc[:1], tmp_path, DAY)
    assert list(path.parent.iterdir()) == [path]
    assert pq.ParquetFile(path).read().num_rows == 1


def test_overlapping_writes_keep_staging_files_separate(tmp_path, merged, monkeypatch):
    """Each writer can publish its own complete file for the same day."""
    write_table = pq.write_table

    def write_with_overlap(table, handle, **kwargs):
        """Publish a second write while the first has an open staging file.

        :param table: rows prepared by the first writer
        :param handle: open staging file of the first writer
        :param kwargs: Parquet write options
        """
        with monkeypatch.context() as patch:
            patch.setattr(output.pq, "write_table", write_table)
            competing = write_daily(merged.iloc[:2], tmp_path, DAY)
        assert pq.ParquetFile(competing).read().num_rows == 2
        write_table(table, handle, **kwargs)

    monkeypatch.setattr(output.pq, "write_table", write_with_overlap)
    path = write_daily(merged.iloc[:1], tmp_path, DAY)

    assert list(path.parent.iterdir()) == [path]
    assert pq.ParquetFile(path).read().num_rows == 1


def test_a_stale_entry_removed_by_another_writer_is_ignored(
    tmp_path, merged, monkeypatch
):
    """A second cleanup can finish even if the first already moved an entry."""
    path = write_daily(merged, tmp_path, DAY)
    stale = path.with_name("part-0.parquet")
    stale.touch()
    replace = Path.replace

    def replace_after_cleanup(source, target):
        """Remove the stale file just before the rename.

        :param source: path to rename
        :param target: new location
        :return: renamed path if still present
        """
        if source == stale:
            stale.unlink()
        return replace(source, target)

    monkeypatch.setattr(Path, "replace", replace_after_cleanup)
    write_daily(merged.iloc[:1], tmp_path, DAY)

    assert list(path.parent.iterdir()) == [path]
    assert pq.ParquetFile(path).read().num_rows == 1


def test_write_daily_rejects_rows_of_another_day(tmp_path, merged):
    """Rows dated another day would be replaced by the wrong day's re-run."""
    with pytest.raises(ValueError, match="another day"):
        write_daily(merged, tmp_path, NEXT_DAY)

    assert not (tmp_path / "curated").exists()


def test_write_daily_writes_an_empty_partition(tmp_path, pipeline):
    """A day without points still marks its partition, with the full schema."""
    merged = merge_daily(pipeline["minutes"].iloc[:0], pipeline["prices"].iloc[:0], DAY)
    path = write_daily(merged, tmp_path, DAY)

    table = pq.ParquetFile(path).read()
    assert table.num_rows == 0
    assert table.schema.equals(DAILY_SCHEMA)


def test_write_daily_rejects_a_missing_key(tmp_path, merged):
    """A row without ``evse_id`` cannot be told apart from another one."""
    broken = merged.copy()
    broken["evse_id"] = broken["evse_id"].astype(object)
    broken.loc[0, "evse_id"] = None

    with pytest.raises(ValueError, match="non-nullable"):
        write_daily(broken, tmp_path, DAY)
    with pytest.raises(KeyError):
        write_daily(merged.drop(columns="currency"), tmp_path, DAY)


def test_write_state_round_trips_the_end_state(tmp_path, pipeline):
    """The carry-out comes back with its types, ``valid`` and the #77 metadata."""
    carry_out = pipeline["carry_out"].copy()
    carry_out.loc[carry_out["evse_id"] == FIRST, "valid"] = False

    path = write_state(carry_out, tmp_path, DAY)

    assert path == _partition(tmp_path, "state/afir_state") / "state.parquet"
    assert pq.read_schema(path).equals(STATE_SCHEMA)
    assert pq.ParquetFile(path).metadata.row_group(0).column(0).compression == "ZSTD"
    back = pd.read_parquet(path)
    pd.testing.assert_frame_equal(back, carry_out)
    assert back["valid"].dtype == bool
    assert back["valid"].tolist().count(False) == 1
    # A point without master data keeps its row, only the EVSE ID is missing.
    assert back["evse_id"].isna().sum() == 1
    assert back.attrs == carry_out.attrs
    assert back.attrs["afir_events"]["payload_hashes"][OFFER]


def test_write_state_twice_replaces_the_file(tmp_path, pipeline):
    """A re-run for the same day leaves the new state as the only file."""
    carry_out = pipeline["carry_out"]
    write_state(carry_out, tmp_path, DAY)
    path = write_state(carry_out.iloc[:1], tmp_path, DAY)

    assert [p.name for p in path.parent.iterdir()] == ["state.parquet"]
    assert len(pd.read_parquet(path)) == 1


def test_written_state_is_a_valid_carry_in_for_the_next_day(tmp_path, pipeline):
    """A quiet next day started from the file ends in the same state."""
    write_state(pipeline["carry_out"], tmp_path, DAY)
    carry_in = pd.read_parquet(
        _partition(tmp_path, "state/afir_state") / "state.parquet"
    )

    _, carry_out = build_events([], pipeline["sites"], pipeline["rates"], carry_in)
    prices = daily_prices(pipeline["events"].iloc[:0], carry_in, NEXT_DAY)

    pd.testing.assert_frame_equal(carry_out, pipeline["carry_out"])
    assert prices.loc[prices["evse_id"] == SECOND, "price_kwh_min"].item() == 0.62


def test_write_state_rejects_a_missing_key(tmp_path, pipeline):
    """A state row needs its refill point ID and a ``valid`` flag."""
    broken = pipeline["carry_out"].copy()
    broken.loc[0, "refill_point_idg"] = None

    with pytest.raises(ValueError, match="non-nullable"):
        write_state(broken, tmp_path, DAY)
    with pytest.raises(KeyError):
        write_state(pipeline["carry_out"].drop(columns="valid"), tmp_path, DAY)


@pytest.mark.parametrize("writer", ["daily", "state"])
@pytest.mark.parametrize(
    ("day", "error"),
    [
        ("../../outside", ValueError),
        ("2026-13-01", ValueError),
        (datetime(2026, 11, 30), TypeError),
        (20261130, TypeError),
    ],
)
def test_writers_reject_a_day_that_is_no_calendar_date(
    tmp_path, merged, pipeline, writer, day, error
):
    """The day becomes a directory name, so only real dates are accepted."""
    with pytest.raises(error):
        if writer == "daily":
            write_daily(merged, tmp_path, day)
        else:
            write_state(pipeline["carry_out"], tmp_path, day)

    assert list(tmp_path.iterdir()) == []
