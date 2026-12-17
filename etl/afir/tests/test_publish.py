"""Tests for the R2 upload of the AFIR serving files (etl/afir/publish.py)."""

from __future__ import annotations

import logging
import os
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from botocore.exceptions import ClientError

from etl import r2_storage
from etl.afir import publish as publish_mod
from etl.afir.collector.config import ConfigError
from etl.afir.publish import main, publish_curated, publish_serving
from etl.afir.serving import (
    KREIS_DAY_FILENAME,
    KREIS_DAY_SCHEMA,
    OPERATOR_DAY_FILENAME,
    OPERATOR_DAY_SCHEMA,
)

KREIS_KEY = "afir/afir_kreis_day.parquet"
OPERATOR_KEY = "afir/afir_operator_day.parquet"
FIRST_DAY = date(2026, 11, 28)


class FakeS3:
    """In-memory stand-in for the boto3 S3 client used by ``etl.r2_storage``."""

    def __init__(self) -> None:
        """Create an empty bucket."""
        self.objects: dict[str, dict] = {}
        self.puts: list[str] = []

    def seed(self, key: str, df: pd.DataFrame) -> None:
        """Put a parquet object into the bucket without counting it as upload.

        :param key: object key
        :param df: content of the object
        """
        buffer = BytesIO()
        df.to_parquet(buffer, index=False)
        self.objects[key] = {
            "Body": buffer.getvalue(),
            "Metadata": {},
            "LastModified": datetime.now(timezone.utc),
        }

    def get_object(self, Bucket: str, Key: str) -> dict:  # noqa: N803 - boto3 API
        """Return an object like boto3, or raise ``NoSuchKey``.

        :param Bucket: bucket name (ignored)
        :param Key: object key
        :return: dict with a readable ``Body``
        """
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": BytesIO(self.objects[Key]["Body"])}

    def put_object(
        self, Bucket: str, Key: str, Body: bytes, Metadata: dict  # noqa: N803
    ) -> None:
        """Store an uploaded object.

        :param Bucket: bucket name (ignored)
        :param Key: object key
        :param Body: parquet bytes
        :param Metadata: object metadata
        """
        self.objects[Key] = {
            "Body": Body,
            "Metadata": Metadata,
            "LastModified": datetime.now(timezone.utc),
        }
        self.puts.append(Key)

    def list_objects_v2(self, Bucket: str, Prefix: str, **kwargs) -> dict:  # noqa: N803
        """List objects under a prefix in one page, like boto3.

        :param Bucket: bucket name (ignored)
        :param Prefix: key prefix
        :return: dict with ``Contents`` and ``IsTruncated``
        """
        contents = [
            {"Key": key, "LastModified": obj["LastModified"]}
            for key, obj in sorted(self.objects.items())
            if key.startswith(Prefix)
        ]
        return {"Contents": contents, "IsTruncated": False}


@pytest.fixture
def s3(monkeypatch: pytest.MonkeyPatch) -> FakeS3:
    """Configure the ``AFIR_R2_*`` variables and route boto3 to a fake bucket.

    :param monkeypatch: pytest monkeypatch fixture
    :return: the fake S3 client shared by all calls
    """
    fake = FakeS3()
    monkeypatch.setenv("AFIR_R2_ENDPOINT", "https://example.invalid")
    monkeypatch.setenv("AFIR_R2_BUCKET", "afir-test")
    monkeypatch.setenv("AFIR_R2_ACCESS_KEY_ID", "key-id")
    monkeypatch.setenv("AFIR_R2_SECRET_ACCESS_KEY", "secret")
    monkeypatch.setattr(r2_storage.boto3, "client", lambda *a, **kw: fake)
    return fake


def _kreis_rows(days: int, districts: int) -> list[dict]:
    """Build ``afir_kreis_day`` rows: one HPC row per day and district.

    :param days: number of consecutive days starting at ``FIRST_DAY``
    :param districts: number of distinct ``ags`` values
    :return: row dicts matching ``KREIS_DAY_SCHEMA``
    """
    return [
        {
            "date": FIRST_DAY + timedelta(days=d),
            "ags": f"{11000 + k:05d}",
            "max_power_class": "HPC",
            "evse_count": 4,
            "utilization_pct": 12.5,
            "utilization_0622_pct": 15.0,
            "occupancy_count": 7,
            "median_price_kwh": 0.59,
            "mean_coverage_pct": 99.0,
        }
        for d in range(days)
        for k in range(districts)
    ]


def _operator_rows(days: int, operators: int) -> list[dict]:
    """Build ``afir_operator_day`` rows: one row per day and operator.

    :param days: number of consecutive days starting at ``FIRST_DAY``
    :param operators: number of distinct ``operator_id`` values
    :return: row dicts matching ``OPERATOR_DAY_SCHEMA``
    """
    return [
        {
            "date": FIRST_DAY + timedelta(days=d),
            "operator_id": f"op-{k}",
            "evse_count": 6,
            "utilization_pct": 10.0,
            "out_of_order_pct": 1.0,
            "median_price_kwh": 0.49,
            "mean_coverage_pct": 98.0,
        }
        for d in range(days)
        for k in range(operators)
    ]


def _write_serving(serving_dir: Path, kreis: list[dict], operator: list[dict]) -> Path:
    """Write both serving files with their fixed schemas.

    :param serving_dir: target directory (created)
    :param kreis: rows for ``afir_kreis_day.parquet``
    :param operator: rows for ``afir_operator_day.parquet``
    :return: ``serving_dir``
    """
    serving_dir.mkdir(parents=True, exist_ok=True)
    for name, rows, schema in (
        (KREIS_DAY_FILENAME, kreis, KREIS_DAY_SCHEMA),
        (OPERATOR_DAY_FILENAME, operator, OPERATOR_DAY_SCHEMA),
    ):
        pq.write_table(
            pa.Table.from_pylist(rows, schema=schema),
            serving_dir / name,
            compression="zstd",
        )
    return serving_dir


def _seed_previous(s3: FakeS3, days: int, districts: int, operators: int) -> None:
    """Put an older upload into the fake bucket.

    :param s3: fake bucket
    :param days: days in the old files
    :param districts: districts in the old kreis file
    :param operators: operators in the old operator file
    """
    s3.seed(KREIS_KEY, pd.DataFrame(_kreis_rows(days, districts)))
    s3.seed(OPERATOR_KEY, pd.DataFrame(_operator_rows(days, operators)))


def test_first_upload_sets_keys_and_datenstand(tmp_path: Path, s3: FakeS3) -> None:
    """Without older objects both files are uploaded with the last day as datenstand."""
    serving = _write_serving(tmp_path, _kreis_rows(3, 2), _operator_rows(3, 2))

    uploaded = publish_serving(serving)

    assert uploaded == [KREIS_KEY, OPERATOR_KEY]
    assert s3.puts == [KREIS_KEY, OPERATOR_KEY]
    last_day = (FIRST_DAY + timedelta(days=2)).isoformat()
    assert s3.objects[KREIS_KEY]["Metadata"] == {"datenstand": last_day}
    assert s3.objects[OPERATOR_KEY]["Metadata"] == {"datenstand": last_day}
    uploaded_df = pd.read_parquet(BytesIO(s3.objects[KREIS_KEY]["Body"]))
    assert len(uploaded_df) == 6
    assert set(uploaded_df["ags"]) == {"11000", "11001"}


def test_upload_overwrites_when_more_days(tmp_path: Path, s3: FakeS3) -> None:
    """A file with more days than the old one replaces it."""
    _seed_previous(s3, days=2, districts=2, operators=2)
    serving = _write_serving(tmp_path, _kreis_rows(3, 2), _operator_rows(3, 2))

    assert publish_serving(serving) == [KREIS_KEY, OPERATOR_KEY]
    uploaded_df = pd.read_parquet(BytesIO(s3.objects[OPERATOR_KEY]["Body"]))
    assert uploaded_df["date"].nunique() == 3


def test_custom_prefix(tmp_path: Path, s3: FakeS3) -> None:
    """The prefix is put in front of the fixed file names."""
    serving = _write_serving(tmp_path, _kreis_rows(1, 1), _operator_rows(1, 1))

    assert publish_serving(serving, prefix="test/") == [
        "test/afir_kreis_day.parquet",
        "test/afir_operator_day.parquet",
    ]


@pytest.mark.parametrize(
    ("kreis", "operator"),
    [
        pytest.param(_kreis_rows(2, 2), _operator_rows(3, 2), id="fewer-days-kreis"),
        pytest.param(_kreis_rows(3, 1), _operator_rows(3, 2), id="fewer-districts"),
        pytest.param(_kreis_rows(3, 2), _operator_rows(2, 2), id="fewer-days-operator"),
        pytest.param(_kreis_rows(3, 2), _operator_rows(3, 1), id="fewer-operators"),
    ],
)
def test_check_failure_uploads_nothing(
    tmp_path: Path, s3: FakeS3, kreis: list[dict], operator: list[dict]
) -> None:
    """One shrunken file aborts the run before either object is replaced."""
    _seed_previous(s3, days=3, districts=2, operators=2)
    old_bodies = {key: obj["Body"] for key, obj in s3.objects.items()}
    serving = _write_serving(tmp_path, kreis, operator)

    with pytest.raises(ValueError, match="Abbruch, alte Datei bleibt"):
        publish_serving(serving)

    assert s3.puts == []
    assert {key: obj["Body"] for key, obj in s3.objects.items()} == old_bodies


def test_empty_file_uploads_nothing(tmp_path: Path, s3: FakeS3) -> None:
    """Empty serving files are refused, even when no old object exists."""
    serving = _write_serving(tmp_path, [], [])

    with pytest.raises(ValueError, match="leer"):
        publish_serving(serving)

    assert s3.puts == []


@pytest.mark.parametrize("bucket", [None, "", "  "])
def test_bucket_not_set_skips_upload(
    tmp_path: Path,
    s3: FakeS3,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    bucket: str | None,
) -> None:
    """A missing or blank bucket skips with a log hint, no error, no files needed."""
    if bucket is None:
        monkeypatch.delenv("AFIR_R2_BUCKET")
    else:
        monkeypatch.setenv("AFIR_R2_BUCKET", bucket)

    with caplog.at_level(logging.INFO, logger=publish_mod.logger.name):
        uploaded = publish_serving(tmp_path / "does-not-exist")

    assert uploaded == []
    assert s3.puts == []
    assert "AFIR_R2_BUCKET is not set" in caplog.text


def test_missing_credentials_raise_config_error(
    tmp_path: Path, s3: FakeS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A set bucket with a blank key is a configuration error naming the variable."""
    monkeypatch.setenv("AFIR_R2_SECRET_ACCESS_KEY", "")
    serving = _write_serving(tmp_path, _kreis_rows(1, 1), _operator_rows(1, 1))

    with pytest.raises(ConfigError, match="AFIR_R2_SECRET_ACCESS_KEY"):
        publish_serving(serving)


def test_missing_serving_file_raises(tmp_path: Path, s3: FakeS3) -> None:
    """A serving directory without the files is an error, not a silent skip."""
    with pytest.raises(FileNotFoundError):
        publish_serving(tmp_path)

    assert s3.puts == []


def test_dry_run_checks_but_does_not_upload(
    tmp_path: Path, s3: FakeS3, caplog: pytest.LogCaptureFixture
) -> None:
    """A dry run reads the old objects and logs the plan, but writes nothing."""
    serving = _write_serving(tmp_path, _kreis_rows(3, 2), _operator_rows(3, 2))

    with caplog.at_level(logging.INFO, logger=publish_mod.logger.name):
        uploaded = publish_serving(serving, dry_run=True)

    assert uploaded == []
    assert s3.puts == []
    assert s3.objects == {}
    assert f"Dry run: would upload {KREIS_KEY}" in caplog.text


def test_dry_run_still_runs_the_check(tmp_path: Path, s3: FakeS3) -> None:
    """A dry run reports a failing check instead of hiding it."""
    _seed_previous(s3, days=3, districts=2, operators=2)
    serving = _write_serving(tmp_path, _kreis_rows(2, 2), _operator_rows(3, 2))

    with pytest.raises(ValueError, match="Abbruch"):
        publish_serving(serving, dry_run=True)


def test_cli_exit_codes(
    tmp_path: Path, s3: FakeS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The CLI returns 0 on success, 1 on a failed check and 2 on bad configuration."""
    _write_serving(tmp_path / "serving", _kreis_rows(3, 2), _operator_rows(3, 2))
    args = ["--data-dir", str(tmp_path)]

    assert main([*args, "--dry-run"]) == 0
    assert s3.puts == []
    assert main(args) == 0
    assert s3.puts == [KREIS_KEY, OPERATOR_KEY]

    _write_serving(tmp_path / "serving", _kreis_rows(1, 2), _operator_rows(1, 2))
    assert main(args) == 1

    monkeypatch.setenv("AFIR_R2_ENDPOINT", "")
    assert main(args) == 2


def test_cli_reads_data_dir_from_environment(
    tmp_path: Path, s3: FakeS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without ``--data-dir`` the CLI uses ``AFIR_DATA_DIR``."""
    _write_serving(tmp_path / "serving", _kreis_rows(1, 1), _operator_rows(1, 1))
    monkeypatch.setenv("AFIR_DATA_DIR", str(tmp_path))

    assert main([]) == 0
    assert s3.puts == [KREIS_KEY, OPERATOR_KEY]


def test_default_prefix_still_uses_r2_variables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Existing callers keep reading ``R2_*``; ``AFIR_R2_*`` is only used on request."""
    seen: dict[str, str] = {}

    def fake_client(service: str, **kwargs: str) -> object:
        seen.update(kwargs)
        return object()

    monkeypatch.setattr(r2_storage.boto3, "client", fake_client)
    monkeypatch.setenv("R2_ENDPOINT", "https://default.invalid")
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "default-id")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "default-secret")
    monkeypatch.setenv("AFIR_R2_ENDPOINT", "https://afir.invalid")
    monkeypatch.setenv("AFIR_R2_ACCESS_KEY_ID", "afir-id")
    monkeypatch.setenv("AFIR_R2_SECRET_ACCESS_KEY", "afir-secret")

    r2_storage._client()
    assert seen["endpoint_url"] == "https://default.invalid"
    assert seen["aws_access_key_id"] == "default-id"

    r2_storage._client("AFIR_R2")
    assert seen["endpoint_url"] == "https://afir.invalid"
    assert seen["aws_secret_access_key"] == "afir-secret"


DAILY_KEY = "afir/daily/date={day}/daily.parquet"
SITES_KEY = "afir/afir_sites.parquet"


def _write_daily(data_dir: Path, day: date, points: int) -> Path:
    """Write one ``curated/afir_daily`` partition with ``points`` charging points.

    :param data_dir: pipeline data directory
    :param day: Berlin day of the partition
    :param points: number of distinct ``evse_id`` rows
    :return: path of the written file
    """
    path = data_dir / "curated" / "afir_daily" / f"date={day}" / "daily.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "date": [day] * points,
            "evse_id": [f"DE*ABC*E{k:05d}" for k in range(points)],
            "offer_id": ["1"] * points,
            "occupied_min": [60] * points,
        }
    ).to_parquet(path, index=False)
    return path


def _write_sites(data_dir: Path, day: date, points: int) -> Path:
    """Write one ``curated/afir_sites`` snapshot with ``points`` charging points.

    :param data_dir: pipeline data directory
    :param day: snapshot day
    :param points: number of distinct ``evse_id`` rows
    :return: path of the written file
    """
    path = (
        data_dir / "curated" / "afir_sites" / f"snapshot_date={day}" / "sites.parquet"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "evse_id": [f"DE*ABC*E{k:05d}" for k in range(points)],
            "ags": ["11000"] * points,
            "max_power_kw": [150.0] * points,
        }
    ).to_parquet(path, index=False)
    return path


def _touch_later(path: Path) -> None:
    """Move the file's mtime one hour into the future, like a rebuild after upload.

    :param path: local file
    """
    later = datetime.now(timezone.utc).timestamp() + 3600
    os.utime(path, (later, later))


def test_curated_first_upload(tmp_path: Path, s3: FakeS3) -> None:
    """All daily days (oldest first) and the newest sites snapshot are uploaded."""
    for offset in (1, 0):
        _write_daily(tmp_path, FIRST_DAY + timedelta(days=offset), 3)
    _write_sites(tmp_path, FIRST_DAY, 2)
    _write_sites(tmp_path, FIRST_DAY + timedelta(days=1), 3)

    uploaded = publish_curated(tmp_path)

    first, second = FIRST_DAY, FIRST_DAY + timedelta(days=1)
    assert uploaded == [
        DAILY_KEY.format(day=first),
        DAILY_KEY.format(day=second),
        SITES_KEY,
    ]
    assert s3.objects[DAILY_KEY.format(day=first)]["Metadata"] == {
        "datenstand": first.isoformat()
    }
    assert s3.objects[SITES_KEY]["Metadata"] == {"datenstand": second.isoformat()}
    sites = pd.read_parquet(BytesIO(s3.objects[SITES_KEY]["Body"]))
    assert len(sites) == 3


def test_curated_second_run_uploads_only_new_or_rebuilt(
    tmp_path: Path, s3: FakeS3
) -> None:
    """Unchanged days and an unchanged snapshot are skipped; rebuilt or new
    days are sent again."""
    old = _write_daily(tmp_path, FIRST_DAY, 3)
    rebuilt = _write_daily(tmp_path, FIRST_DAY + timedelta(days=1), 3)
    _write_sites(tmp_path, FIRST_DAY, 3)
    publish_curated(tmp_path)
    s3.puts.clear()

    assert publish_curated(tmp_path) == []

    _write_daily(tmp_path, FIRST_DAY + timedelta(days=1), 3)
    _touch_later(rebuilt)
    new_day = FIRST_DAY + timedelta(days=2)
    _write_daily(tmp_path, new_day, 3)
    _touch_later(
        tmp_path / "curated" / "afir_daily" / f"date={new_day}" / "daily.parquet"
    )

    assert publish_curated(tmp_path) == [
        DAILY_KEY.format(day=FIRST_DAY + timedelta(days=1)),
        DAILY_KEY.format(day=new_day),
    ]
    assert DAILY_KEY.format(day=FIRST_DAY) not in s3.puts
    assert old.is_file()


def test_curated_shrunk_day_is_refused(tmp_path: Path, s3: FakeS3) -> None:
    """A rebuilt day with far fewer charging points keeps the old object and
    stops the later days."""
    shrunk = _write_daily(tmp_path, FIRST_DAY, 10)
    publish_curated(tmp_path)
    old_body = s3.objects[DAILY_KEY.format(day=FIRST_DAY)]["Body"]
    s3.puts.clear()

    _write_daily(tmp_path, FIRST_DAY, 5)
    _touch_later(shrunk)
    _write_daily(tmp_path, FIRST_DAY + timedelta(days=1), 10)

    with pytest.raises(ValueError, match="Abbruch, alte Datei bleibt"):
        publish_curated(tmp_path)

    assert s3.puts == []
    assert s3.objects[DAILY_KEY.format(day=FIRST_DAY)]["Body"] == old_body


def test_curated_empty_new_day_is_skipped(
    tmp_path: Path, s3: FakeS3, caplog: pytest.LogCaptureFixture
) -> None:
    """An empty day not yet in R2 is skipped with a warning; later days still go."""
    _write_daily(tmp_path, FIRST_DAY, 0)
    _write_daily(tmp_path, FIRST_DAY + timedelta(days=1), 3)

    with caplog.at_level(logging.WARNING, logger=publish_mod.logger.name):
        uploaded = publish_curated(tmp_path)

    assert uploaded == [DAILY_KEY.format(day=FIRST_DAY + timedelta(days=1))]
    assert "is empty; not uploading" in caplog.text


def test_curated_empty_file_never_replaces_object(tmp_path: Path, s3: FakeS3) -> None:
    """A rebuilt day that came out empty keeps the uploaded object."""
    path = _write_daily(tmp_path, FIRST_DAY, 3)
    publish_curated(tmp_path)
    s3.puts.clear()
    _write_daily(tmp_path, FIRST_DAY, 0)
    _touch_later(path)

    with pytest.raises(ValueError, match="leer"):
        publish_curated(tmp_path)

    assert s3.puts == []


def test_curated_without_bucket_or_data_is_a_noop(
    tmp_path: Path, s3: FakeS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No bucket skips everything; an empty data directory uploads nothing."""
    assert publish_curated(tmp_path) == []

    _write_daily(tmp_path, FIRST_DAY, 3)
    monkeypatch.delenv("AFIR_R2_BUCKET")
    assert publish_curated(tmp_path) == []
    assert s3.puts == []


def test_curated_dry_run_uploads_nothing(
    tmp_path: Path, s3: FakeS3, caplog: pytest.LogCaptureFixture
) -> None:
    """A dry run checks and logs, but writes nothing."""
    _write_daily(tmp_path, FIRST_DAY, 3)
    _write_sites(tmp_path, FIRST_DAY, 3)

    with caplog.at_level(logging.INFO, logger=publish_mod.logger.name):
        assert publish_curated(tmp_path, dry_run=True) == []

    assert s3.puts == []
    assert f"Dry run: would upload {SITES_KEY}" in caplog.text


def test_cli_curated_runs_even_if_serving_fails(
    tmp_path: Path, s3: FakeS3, caplog: pytest.LogCaptureFixture
) -> None:
    """A failing serving check still lets the curated upload run; exit code 1."""
    _write_serving(tmp_path / "serving", [], [])
    _write_daily(tmp_path, FIRST_DAY, 3)

    with caplog.at_level(logging.ERROR, logger=publish_mod.logger.name):
        assert main(["--data-dir", str(tmp_path)]) == 1

    assert s3.puts == [DAILY_KEY.format(day=FIRST_DAY)]
    assert "Serving upload failed" in caplog.text


def test_cli_uploads_serving_and_curated(tmp_path: Path, s3: FakeS3) -> None:
    """The CLI sends the serving files and then the curated files."""
    _write_serving(tmp_path / "serving", _kreis_rows(1, 1), _operator_rows(1, 1))
    _write_daily(tmp_path, FIRST_DAY, 3)
    _write_sites(tmp_path, FIRST_DAY, 3)

    assert main(["--data-dir", str(tmp_path)]) == 0
    assert s3.puts == [
        KREIS_KEY,
        OPERATOR_KEY,
        DAILY_KEY.format(day=FIRST_DAY),
        SITES_KEY,
    ]
