"""Persistent LAN settings and paired-device records."""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

from nightcrate.core import app_config

logger = logging.getLogger(__name__)

# Held in the worker thread for a whole read or read-change-save, so writers
# can't undo each other, even when the request that started one is cancelled.
_settings_lock = threading.Lock()
_devices_lock = threading.Lock()


class AddressChange(BaseModel):
    previous: list[str]
    current: list[str]
    at: datetime


class LanSettings(BaseModel):
    enabled: bool = False
    https_port: int = 8790
    setup_port: int = 8791
    last_address_change: AddressChange | None = None


class PairedDevice(BaseModel):
    id: str
    name: str
    address: str
    paired_at: datetime
    last_used_at: datetime
    secret_sha256: str


class ForgottenDevice(BaseModel):
    id: str
    name: str
    forgotten_at: datetime


class DevicesFile(BaseModel):
    devices: list[PairedDevice] = Field(default_factory=list)
    forgotten: list[ForgottenDevice] = Field(default_factory=list)


def lan_dir() -> Path:
    """Return the LAN data folder, reading the configured app dir at call time."""
    return app_config.APP_DIR / "lan"


def _load[ModelT: BaseModel](path: Path, model: type[ModelT], default: ModelT) -> ModelT:
    if not path.exists():
        return default
    try:
        return model.model_validate_json(_read_text(path))
    except (OSError, ValidationError, ValueError, json.JSONDecodeError) as exc:
        logger.warning("[lan] ignoring invalid %s: %s", path.name, exc)
        return default


def _read_text(path: Path) -> str:
    """Read a file, waiting out a brief lock by another program."""
    for delay in (0.05, 0.2):
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise
        except OSError:
            time.sleep(delay)
    return path.read_text(encoding="utf-8")


def _load_for_change[ModelT: BaseModel](
    path: Path, model: type[ModelT], default: ModelT
) -> tuple[ModelT, bool]:
    """Load a file that is about to be rewritten, and say whether it is damaged.

    A file that can't be read raises OSError, so it is never overwritten.
    """
    try:
        return model.model_validate_json(_read_text(path)), False
    except FileNotFoundError:
        return default, False
    except ValueError as exc:
        logger.warning("[lan] %s is damaged: %s", path.name, exc)
        return default, True


def _keep_damaged(path: Path) -> None:
    kept = path.with_name(f"{path.stem}.unreadable-{time.time_ns()}{path.suffix}")
    shutil.copy2(path, kept)
    logger.warning("[lan] kept damaged %s as %s", path.name, kept.name)


def _write_atomic(path: Path, data: bytes, *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    temp = Path(temp_name)
    try:
        if mode is not None:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        if mode is not None:
            os.chmod(path, mode)
    finally:
        temp.unlink(missing_ok=True)


def write_atomic(path: Path, data: bytes) -> None:
    """Atomically write a non-secret LAN file."""
    _write_atomic(path, data)


def write_private(path: Path, data: bytes) -> None:
    """Atomically write a private LAN file with owner-only permissions."""
    _write_atomic(path, data, mode=0o600)


def load_settings() -> LanSettings:
    with _settings_lock:
        return _load(lan_dir() / "settings.json", LanSettings, LanSettings())


def update_settings(change: Callable[[LanSettings], LanSettings]) -> LanSettings:
    """Change the stored settings as one step. OSError means nothing changed."""
    path = lan_dir() / "settings.json"
    with _settings_lock:
        current, damaged = _load_for_change(path, LanSettings, LanSettings())
        changed = change(current)
        if damaged:
            _keep_damaged(path)
        save_settings(changed)
        return changed


def save_settings(settings: LanSettings) -> None:
    write_atomic(
        lan_dir() / "settings.json",
        (settings.model_dump_json(indent=2) + "\n").encode(),
    )


def load_devices(now: datetime) -> DevicesFile:
    with _devices_lock:
        return _recent(_load(lan_dir() / "devices.json", DevicesFile, DevicesFile()), now)


def update_devices(change: Callable[[DevicesFile], DevicesFile], now: datetime) -> DevicesFile:
    """Change the paired devices as one step. OSError means nothing changed.

    A `change` that returns what it was given saves nothing.
    """
    path = lan_dir() / "devices.json"
    with _devices_lock:
        loaded, damaged = _load_for_change(path, DevicesFile, DevicesFile())
        current = _recent(loaded, now)
        changed = change(current)
        if changed is current:
            return current
        if damaged:
            _keep_damaged(path)
        save_devices(changed)
        return changed


def _recent(loaded: DevicesFile, now: datetime) -> DevicesFile:
    cutoff = now.astimezone(UTC) - timedelta(days=90)
    return loaded.model_copy(
        update={
            "forgotten": [
                item for item in loaded.forgotten if item.forgotten_at.astimezone(UTC) >= cutoff
            ]
        }
    )


def save_devices(devices: DevicesFile) -> None:
    write_private(
        lan_dir() / "devices.json",
        (devices.model_dump_json(indent=2) + "\n").encode(),
    )
