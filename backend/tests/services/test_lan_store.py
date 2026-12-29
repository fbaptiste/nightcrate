from __future__ import annotations

import logging
import os
from datetime import UTC, datetime, timedelta

import pytest

from nightcrate.core import app_config
from nightcrate.services.lan.store import (
    DevicesFile,
    ForgottenDevice,
    LanSettings,
    load_devices,
    load_settings,
    save_devices,
    save_settings,
    write_private,
)


def test_settings_defaults_and_round_trip(tmp_path, monkeypatch):
    monkeypatch.setattr(app_config, "APP_DIR", tmp_path)
    assert load_settings() == LanSettings()

    expected = LanSettings(enabled=True, https_port=9443, setup_port=9080)
    save_settings(expected)

    assert load_settings() == expected


def test_corrupt_devices_file_reads_empty_and_warns(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(app_config, "APP_DIR", tmp_path)
    directory = tmp_path / "lan"
    directory.mkdir()
    (directory / "devices.json").write_text("{broken", encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        assert load_devices(datetime.now(UTC)) == DevicesFile()

    assert "[lan]" in caplog.text


def test_forgotten_older_than_90_days_dropped(tmp_path, monkeypatch):
    monkeypatch.setattr(app_config, "APP_DIR", tmp_path)
    now = datetime(2026, 11, 22, tzinfo=UTC)
    save_devices(
        DevicesFile(
            forgotten=[
                ForgottenDevice(id="old", name="old", forgotten_at=now - timedelta(days=91)),
                ForgottenDevice(id="new", name="new", forgotten_at=now - timedelta(days=89)),
            ]
        )
    )

    assert [item.id for item in load_devices(now).forgotten] == ["new"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_private_files_mode_0600(tmp_path):
    path = tmp_path / "secret"
    write_private(path, b"first")
    assert path.stat().st_mode & 0o777 == 0o600

    path.chmod(0o644)
    write_private(path, b"second")
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.read_bytes() == b"second"
