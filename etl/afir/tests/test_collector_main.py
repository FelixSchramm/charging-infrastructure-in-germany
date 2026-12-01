"""Smoke tests for the AFIR collector CLI scaffold."""

from __future__ import annotations

import logging
import subprocess
import sys
from pathlib import Path

import pytest

from etl.afir.collector.config import DEFAULT_DATA_DIR
from etl.afir.collector.main import main, resolve_data_dir

# ``python -m etl...`` resolves the package from the working directory.
REPO_ROOT = Path(__file__).resolve().parents[3]


def test_main_once_with_data_dir(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify ``--once`` with ``--data-dir`` logs settings and exits cleanly.

    :param tmp_path: temporary directory provided by pytest
    :param caplog: pytest log capture fixture
    :return: None
    """
    with caplog.at_level(logging.INFO, logger="etl.afir.collector.main"):
        exit_code = main(["--once", "--data-dir", str(tmp_path)])

    assert exit_code == 0
    assert f"once=True, data_dir={tmp_path}" in caplog.text
    assert "No subscriptions configured yet" in caplog.text


def test_main_once_uses_env_data_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify ``AFIR_DATA_DIR`` is used when ``--data-dir`` is omitted.

    :param tmp_path: temporary directory provided by pytest
    :param monkeypatch: pytest monkeypatch fixture
    :param caplog: pytest log capture fixture
    :return: None
    """
    monkeypatch.setenv("AFIR_DATA_DIR", str(tmp_path))

    with caplog.at_level(logging.INFO, logger="etl.afir.collector.main"):
        exit_code = main(["--once"])

    assert exit_code == 0
    assert f"data_dir={tmp_path}" in caplog.text


def test_resolve_data_dir_falls_back_to_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify default ``/data`` path is returned when option and env are unset.

    :param monkeypatch: pytest monkeypatch fixture
    :return: None
    """
    monkeypatch.delenv("AFIR_DATA_DIR", raising=False)
    assert resolve_data_dir(None) == DEFAULT_DATA_DIR


def test_resolve_data_dir_ignores_blank_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify whitespace-only ``AFIR_DATA_DIR`` falls back to the default path.

    :param monkeypatch: pytest monkeypatch fixture
    :return: None
    """
    monkeypatch.setenv("AFIR_DATA_DIR", "   ")
    assert resolve_data_dir(None) == DEFAULT_DATA_DIR


def test_main_without_once_exits_cleanly(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify scaffold invocation without ``--once`` logs and exits cleanly.

    :param tmp_path: temporary directory provided by pytest
    :param caplog: pytest log capture fixture
    :return: None
    """
    with caplog.at_level(logging.INFO, logger="etl.afir.collector.main"):
        exit_code = main(["--data-dir", str(tmp_path)])

    assert exit_code == 0
    assert f"once=False, data_dir={tmp_path}" in caplog.text


def test_module_entrypoint_once_subprocess(tmp_path: Path) -> None:
    """Verify ``python -m etl.afir.collector.main --once`` runs as a module.

    :param tmp_path: temporary directory provided by pytest
    :return: None
    """
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "etl.afir.collector.main",
            "--once",
            "--data-dir",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=REPO_ROOT,
    )

    assert result.returncode == 0
    assert f"once=True, data_dir={tmp_path}" in result.stderr


def test_main_returns_2_on_invalid_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify an invalid ``AFIR_*`` value aborts with exit code 2 and a log line.

    :param tmp_path: temporary directory provided by pytest
    :param monkeypatch: pytest monkeypatch fixture
    :param caplog: pytest log capture fixture
    :return: None
    """
    monkeypatch.setenv("AFIR_POLL_SECONDS", "abc")

    with caplog.at_level(logging.ERROR, logger="etl.afir.collector.main"):
        exit_code = main(["--once", "--data-dir", str(tmp_path)])

    assert exit_code == 2
    assert "AFIR_POLL_SECONDS" in caplog.text
