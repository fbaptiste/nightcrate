"""Persistent LAN settings and paired-device records."""

from __future__ import annotations

import json
import logging
import os
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

from nightcrate.core import app_config

logger = logging.getLogger(__name__)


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
        return model.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValidationError, ValueError, json.JSONDecodeError) as exc:
        logger.warning("[lan] ignoring invalid %s: %s", path.name, exc)
        return default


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
    return _load(lan_dir() / "settings.json", LanSettings, LanSettings())


def save_settings(settings: LanSettings) -> None:
    write_atomic(
        lan_dir() / "settings.json",
        (settings.model_dump_json(indent=2) + "\n").encode(),
    )


def load_devices(now: datetime) -> DevicesFile:
    loaded = _load(lan_dir() / "devices.json", DevicesFile, DevicesFile())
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
