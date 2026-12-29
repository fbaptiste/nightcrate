"""Host controls and public pairing endpoints for LAN access."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Literal

import segno
from fastapi import APIRouter, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator, model_validator

from nightcrate.core import runtime as core_runtime
from nightcrate.services.lan import runtime
from nightcrate.services.lan.addresses import NetworkNames, primary_address
from nightcrate.services.lan.pairing import (
    DeviceLookup,
    add_device,
    cookie_value,
    forget,
    format_code,
    hash_secret,
    is_old_address,
    lookup,
    new_device_secret,
)
from nightcrate.services.lan.store import (
    AddressChange,
    DevicesFile,
    LanSettings,
    load_devices,
    load_settings,
    save_devices,
    save_settings,
)

router = APIRouter(prefix="/api/lan", tags=["LAN"])
devices_lock = asyncio.Lock()


class DeviceRow(BaseModel):
    id: str
    name: str
    address: str
    paired_at: datetime
    last_used_at: datetime
    old_address: bool


class LanStatus(BaseModel):
    available: bool
    enabled: bool
    doors_open: bool
    restart_needed: bool
    problems: dict[str, str]
    https_port: int
    setup_port: int
    name: str | None
    numbers: list[str]
    setup_url: str | None
    address_change: AddressChange | None
    devices: list[DeviceRow]


class LanSettingsPatch(BaseModel):
    enabled: bool | None = None
    https_port: int | None = Field(default=None, ge=1024, le=65535)
    setup_port: int | None = Field(default=None, ge=1024, le=65535)

    @model_validator(mode="after")
    def distinct_ports(self):
        if (
            self.https_port is not None
            and self.setup_port is not None
            and self.https_port == self.setup_port
        ):
            raise ValueError("HTTPS and setup ports must be different")
        return self


class PairRequest(BaseModel):
    code: str
    name: str = Field(min_length=1, max_length=40)

    @field_validator("name", mode="before")
    @classmethod
    def trim_name(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        value = value.strip()
        if not value:
            raise ValueError("device name cannot be blank")
        return value


class DeviceStatus(BaseModel):
    state: Literal["host", "paired", "not_paired", "forgotten"]
    name: str | None = None


async def read_devices(now: datetime | None = None) -> DevicesFile:
    now = now or core_runtime.utcnow()
    async with devices_lock:
        return await asyncio.to_thread(load_devices, now)


async def change_devices(
    change: Callable[[DevicesFile], DevicesFile], now: datetime | None = None
) -> DevicesFile:
    now = now or core_runtime.utcnow()
    async with devices_lock:
        devices = await asyncio.to_thread(load_devices, now)
        changed = change(devices)
        await asyncio.to_thread(save_devices, changed)
        return changed


async def lookup_device(cookie: str | None, now: datetime | None = None) -> DeviceLookup:
    return lookup(await read_devices(now), cookie)


async def lookup_and_touch(
    cookie: str | None,
    now: datetime | None = None,
    *,
    touch: bool = True,
) -> tuple[DeviceLookup, bool]:
    now = now or core_runtime.utcnow()
    async with devices_lock:
        devices = await asyncio.to_thread(load_devices, now)
        found = lookup(devices, cookie)
        if (
            not touch
            or found.state != "paired"
            or found.device is None
            or now - found.device.last_used_at < timedelta(hours=1)
        ):
            return found, False
        updated_device = found.device.model_copy(update={"last_used_at": now})
        updated = devices.model_copy(
            update={
                "devices": [
                    updated_device if item.id == updated_device.id else item
                    for item in devices.devices
                ]
            }
        )
        await asyncio.to_thread(save_devices, updated)
        return DeviceLookup("paired", updated_device), True


def _network_names() -> NetworkNames:
    return runtime.names or NetworkNames((), ())


def _setup_url(settings: LanSettings, names: NetworkNames) -> str | None:
    number = primary_address(names.ips)
    return f"http://{number}:{settings.setup_port}" if number is not None else None


async def _lan_status() -> LanStatus:
    settings, devices = await asyncio.gather(asyncio.to_thread(load_settings), read_devices())
    names = _network_names()
    primary = primary_address(names.ips)
    ordered_numbers = ([primary] if primary is not None else []) + [
        value for value in names.ips if value != primary
    ]
    rows = [
        DeviceRow(
            id=device.id,
            name=device.name,
            address=device.address,
            paired_at=device.paired_at,
            last_used_at=device.last_used_at,
            old_address=is_old_address(device, names),
        )
        for device in devices.devices
    ]
    address_change = (
        settings.last_address_change
        if settings.last_address_change is not None and any(row.old_address for row in rows)
        else None
    )
    current_ports = (runtime.https_port, runtime.setup_port)
    requested_ports = (settings.https_port, settings.setup_port)
    restart_needed = runtime.available and (
        settings.enabled != runtime.doors_open
        or (runtime.doors_open and current_ports != requested_ports)
    )
    return LanStatus(
        available=runtime.available,
        enabled=settings.enabled,
        doors_open=runtime.doors_open,
        restart_needed=restart_needed,
        problems=dict(runtime.door_problems),
        https_port=settings.https_port,
        setup_port=settings.setup_port,
        name=names.dns[0] if names.dns else None,
        numbers=[str(value) for value in ordered_numbers],
        setup_url=_setup_url(settings, names) if settings.enabled else None,
        address_change=address_change,
        devices=rows,
    )


@router.get("/status", response_model=LanStatus)
async def get_status() -> LanStatus:
    return await _lan_status()


@router.patch("/settings", response_model=LanStatus)
async def patch_settings(request: LanSettingsPatch) -> LanStatus:
    if not runtime.available:
        raise HTTPException(status_code=409, detail="LAN mode is unavailable in this run.")
    settings = await asyncio.to_thread(load_settings)
    values = request.model_dump(exclude_none=True)
    updated = settings.model_copy(update=values)
    if updated.https_port == updated.setup_port:
        raise HTTPException(status_code=422, detail="HTTPS and setup ports must be different.")
    await asyncio.to_thread(save_settings, updated)
    return await _lan_status()


@router.post("/pairing-code")
async def pairing_code() -> dict:
    if not runtime.doors_open:
        raise HTTPException(status_code=409, detail="LAN doors are not open.")
    settings = await asyncio.to_thread(load_settings)
    setup_url = _setup_url(settings, _network_names())
    if setup_url is None:
        raise HTTPException(status_code=409, detail="No private network address is available.")
    issued = runtime.pairing_codes.new_code(core_runtime.utcnow())
    qr = segno.make(setup_url, error="m")
    return {
        "code": format_code(issued.code),
        "expires_at": issued.expires_at,
        "setup_url": setup_url,
        "qr_svg": str(qr.svg_inline(scale=4, dark="#111111", light="#ffffff")),
    }


@router.delete("/devices/{device_id}", status_code=status.HTTP_204_NO_CONTENT)
async def forget_device(device_id: str) -> Response:
    now = core_runtime.utcnow()
    await change_devices(lambda devices: forget(devices, device_id, now), now)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/pair")
async def pair(request: Request, body: PairRequest) -> Response:
    if request.scope.get(runtime.DOOR_SCOPE_KEY) != "lan":
        return JSONResponse(status_code=403, content={"detail": {"code": "lan_only"}})
    result = runtime.pairing_codes.check(body.code, core_runtime.utcnow())
    if result != "ok":
        return JSONResponse(status_code=400, content={"detail": {"code": result}})
    device_id, secret = new_device_secret()
    now = core_runtime.utcnow()
    address = request.url.hostname or ""
    await change_devices(
        lambda devices: add_device(
            devices,
            id=device_id,
            name=body.name,
            address=address,
            secret_sha256=hash_secret(secret),
            now=now,
            current=_network_names(),
        ),
        now,
    )
    response = JSONResponse({"name": body.name})
    response.set_cookie(
        "nightcrate_device",
        cookie_value(device_id, secret),
        max_age=34_560_000,
        path="/",
        secure=True,
        httponly=True,
        samesite="strict",
    )
    return response


@router.get("/device-status", response_model=DeviceStatus)
async def device_status(request: Request) -> DeviceStatus:
    if request.scope.get(runtime.DOOR_SCOPE_KEY) != "lan":
        return DeviceStatus(state="host")
    found = await lookup_device(request.cookies.get("nightcrate_device"))
    return DeviceStatus(
        state=found.state,
        name=found.device.name if found.device is not None else found.forgotten_name,
    )


@router.get("/trust-check")
async def trust_check(request: Request) -> Response:
    response = JSONResponse({"ok": True})
    origin = request.headers.get("origin")
    if origin and origin.startswith("http://"):
        host = origin.removeprefix("http://").lower().encode()
        if host in runtime.allowed_setup_hosts():
            response.headers["Access-Control-Allow-Origin"] = origin
    return response
