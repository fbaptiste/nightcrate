"""Small, isolated HTTP app used only to install the LAN authority."""

from __future__ import annotations

import html
import importlib.resources

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from nightcrate.core import runtime as core_runtime
from nightcrate.services.lan import runtime
from nightcrate.services.lan.addresses import primary_address
from nightcrate.services.lan.certs import (
    authority_der,
    ios_profile,
    load_or_create_authority,
)
from nightcrate.services.lan.store import lan_dir


def _values() -> dict[str, str]:
    names = runtime.names
    name = names.dns[0] if names and names.dns else ""
    number = primary_address(names.ips) if names else None
    computer = name.removesuffix(".local") or "this computer"
    return {
        "name": name,
        "number": str(number or ""),
        "https_port": str(runtime.https_port or 8790),
        "setup_port": str(runtime.setup_port or 8791),
        "computer": computer,
    }


def _authority():
    values = _values()
    return load_or_create_authority(lan_dir(), values["computer"], core_runtime.utcnow())


class _SetupHostMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            host = next(
                (value.lower() for key, value in scope["headers"] if key == b"host"),
                b"",
            )
            if host not in runtime.allowed_setup_hosts():
                await PlainTextResponse("Invalid host header", status_code=400)(
                    scope, receive, send
                )
                return
        await self.app(scope, receive, send)


async def _page(_request: Request) -> Response:
    template = (
        importlib.resources.files("nightcrate.api")
        .joinpath("lan_setup_page.html")
        .read_text(encoding="utf-8")
    )
    for key, value in _values().items():
        template = template.replace("{" + key + "}", html.escape(value, quote=True))
    return Response(template, media_type="text/html")


async def _name_check(request: Request) -> Response:
    response = JSONResponse({"ok": True})
    origin = request.headers.get("origin")
    names = runtime.names
    port = runtime.setup_port or 8791
    allowed: set[str] = set()
    if names is not None:
        for value in names.ips:
            host = f"[{value}]" if value.version == 6 else str(value)
            allowed.add(f"http://{host}:{port}")
    if origin in allowed:
        response.headers["Access-Control-Allow-Origin"] = origin
    return response


async def _certificate(_request: Request) -> Response:
    return Response(
        authority_der(_authority()),
        media_type="application/x-x509-ca-cert",
        headers={"Content-Disposition": 'attachment; filename="nightcrate.crt"'},
    )


async def _mobileconfig(_request: Request) -> Response:
    values = _values()
    display_name = f"NightCrate on {values['computer']}"
    return Response(
        ios_profile(_authority(), display_name),
        media_type="application/x-apple-aspen-config",
        headers={"Content-Disposition": 'attachment; filename="nightcrate.mobileconfig"'},
    )


async def _continue(request: Request) -> Response:
    values = _values()
    via = request.query_params.get("via")
    if via not in {"name", "number"}:
        return PlainTextResponse("via must be name or number", status_code=400)
    chosen = values[via]
    if not chosen:
        return PlainTextResponse("That address is unavailable", status_code=409)
    return RedirectResponse(f"https://{chosen}:{values['https_port']}/pair", status_code=302)


def build_setup_app() -> Starlette:
    app = Starlette(
        routes=[
            Route("/", _page, methods=["GET"]),
            Route("/name-check", _name_check, methods=["GET"]),
            Route("/nightcrate.crt", _certificate, methods=["GET"]),
            Route("/nightcrate.mobileconfig", _mobileconfig, methods=["GET"]),
            Route("/continue", _continue, methods=["GET"]),
        ]
    )
    app.add_middleware(_SetupHostMiddleware)
    return app
