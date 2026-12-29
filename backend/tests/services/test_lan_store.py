from __future__ import annotations

import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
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
    update_devices,
    update_settings,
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


def test_unreadable_file_blocks_a_change(tmp_path, monkeypatch):
    monkeypatch.setattr(app_config, "APP_DIR", tmp_path)
    # A folder in the file's place fails to read on every system.
    (tmp_path / "lan" / "devices.json").mkdir(parents=True)
    (tmp_path / "lan" / "settings.json").mkdir()

    with pytest.raises(OSError):
        update_devices(lambda devices: devices, datetime.now(UTC))
    with pytest.raises(OSError):
        update_settings(lambda settings: settings)


def test_brief_lock_is_retried(tmp_path, monkeypatch):
    monkeypatch.setattr(app_config, "APP_DIR", tmp_path)
    save_settings(LanSettings(enabled=True))
    real = type(tmp_path).read_text
    failures = iter([PermissionError("locked"), PermissionError("locked")])

    def read_text(self, *args, **kwargs):
        error = next(failures, None)
        if error is not None:
            raise error
        return real(self, *args, **kwargs)

    monkeypatch.setattr(type(tmp_path), "read_text", read_text)
    assert update_settings(lambda settings: settings).enabled is True


def test_damaged_file_is_kept_aside_before_a_change(tmp_path, monkeypatch):
    monkeypatch.setattr(app_config, "APP_DIR", tmp_path)
    directory = tmp_path / "lan"
    directory.mkdir()
    (directory / "devices.json").write_text("{broken", encoding="utf-8")

    def pair(devices):
        assert devices == DevicesFile()
        return devices.model_copy()

    assert update_devices(pair, datetime.now(UTC)) == DevicesFile()

    kept = list(directory.glob("devices.unreadable-*.json"))
    assert [item.read_text(encoding="utf-8") for item in kept] == ["{broken"]


def test_refused_change_leaves_a_damaged_file_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(app_config, "APP_DIR", tmp_path)
    directory = tmp_path / "lan"
    directory.mkdir()
    (directory / "settings.json").write_text("{broken", encoding="utf-8")

    def refuse(_settings):
        raise RuntimeError("refused")

    with pytest.raises(RuntimeError, match="refused"):
        update_settings(refuse)

    assert [item.name for item in directory.iterdir()] == ["settings.json"]
    assert (directory / "settings.json").read_text(encoding="utf-8") == "{broken"


def test_missing_files_start_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(app_config, "APP_DIR", tmp_path)
    assert update_devices(lambda devices: devices, datetime.now(UTC)) == DevicesFile()
    assert update_settings(lambda settings: settings) == LanSettings()


def test_overlapping_changes_are_both_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(app_config, "APP_DIR", tmp_path)
    save_settings(LanSettings(enabled=True))
    first_has_read, release = threading.Event(), threading.Event()

    def slow(settings):
        first_has_read.set()
        assert release.wait(5)
        return settings.model_copy(update={"https_port": 9443})

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(update_settings, slow)
        assert first_has_read.wait(5)
        second = pool.submit(
            update_settings, lambda settings: settings.model_copy(update={"enabled": False})
        )
        with pytest.raises(TimeoutError):
            second.result(timeout=0.2)
        release.set()
        first.result(5)
        second.result(5)

    assert load_settings() == LanSettings(enabled=False, https_port=9443)
