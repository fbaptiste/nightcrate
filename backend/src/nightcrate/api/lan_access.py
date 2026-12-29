"""Access controls applied only to the encrypted LAN door."""

from __future__ import annotations

from starlette.datastructures import Headers
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from nightcrate.api import lan as lan_api
from nightcrate.core import runtime as core_runtime
from nightcrate.services.lan import runtime

_MUTATING = {"POST", "PUT", "PATCH", "DELETE"}
_PUBLIC_API = {
    "/api/health",
    "/api/lan/pair",
    "/api/lan/device-status",
    "/api/lan/trust-check",
}


def _cookie_header(value: str) -> bytes:
    return (
        "nightcrate_device="
        + value
        + "; HttpOnly; Max-Age=34560000; Path=/; SameSite=Strict; Secure"
    ).encode()


class LanAccessMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get(runtime.DOOR_SCOPE_KEY) != "lan" or scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        host = headers.get("host", "").lower().encode()
        if host not in runtime.allowed_https_hosts():
            await PlainTextResponse("Invalid host header", status_code=400)(scope, receive, send)
            return

        method = scope.get("method", "GET").upper()
        if method in _MUTATING and headers.get("origin") != f"https://{host.decode()}":
            await JSONResponse({"detail": {"code": "bad_origin"}}, status_code=403)(
                scope, receive, send
            )
            return

        path = scope.get("path", "")
        is_application_page = not path.startswith(("/api/", "/docs", "/redoc", "/openapi.json"))
        is_public = is_application_page or path in _PUBLIC_API
        host_only = (
            (path.startswith("/api/lan/") and path not in _PUBLIC_API)
            or (path.startswith("/api/updates/") and method != "GET")
            or path.startswith("/api/app/install-")
        )
        cookie = headers.get("cookie")
        cookie_value = None
        if cookie:
            for item in cookie.split(";"):
                name, separator, value = item.strip().partition("=")
                if separator and name == "nightcrate_device":
                    cookie_value = value
                    break
        found, refreshed = await lan_api.lookup_and_touch(
            cookie_value,
            core_runtime.utcnow(),
            touch=not host_only,
        )
        if not is_public and found.state != "paired":
            await JSONResponse({"detail": {"code": found.state}}, status_code=401)(
                scope, receive, send
            )
            return
        if path == "/api/health" and found.state != "paired":
            await JSONResponse({"status": "ok"})(scope, receive, send)
            return

        if host_only:
            await JSONResponse({"detail": {"code": "host_only"}}, status_code=403)(
                scope, receive, send
            )
            return

        async def send_with_cookie(message: Message) -> None:
            if refreshed and cookie_value and message["type"] == "http.response.start":
                message["headers"] = [
                    *message.get("headers", []),
                    (b"set-cookie", _cookie_header(cookie_value)),
                ]
            await send(message)

        await self.app(scope, receive, send_with_cookie)
