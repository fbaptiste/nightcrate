"""Pin each HTTP request to one workspace and reject stale clients."""

from __future__ import annotations

import json
from urllib.parse import parse_qs

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from nightcrate.core.app_config import load_config
from nightcrate.db.session import (
    current_pin,
    lease_workspace,
    pin_workspace,
    reset_pin,
    workspace_identity,
)

WORKSPACE_HEADER = "x-nightcrate-workspace"
WORKSPACE_QUERY = "wsid"
EXEMPT_PATHS = (
    "/api/health",
    "/api/admin/database/activate",
    "/api/admin/database/setup",
    "/api/lan/",
)


def _workspace_name() -> str | None:
    config = load_config()
    if config.active_db is None:
        return None
    entry = config.databases.get(config.active_db)
    return entry.name if entry is not None else None


class WorkspacePinMiddleware:
    """Keep one workspace in force for an entire HTTP request."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        pin = current_pin()
        token = pin_workspace(pin)
        try:
            with lease_workspace(pin.identity):
                path = str(scope.get("path", ""))
                if not any(path.startswith(prefix) for prefix in EXEMPT_PATHS):
                    headers = dict(scope.get("headers", []))
                    supplied = headers.get(WORKSPACE_HEADER.encode())
                    client_identity = supplied.decode() if supplied else None
                    if client_identity is None:
                        values = parse_qs(
                            scope.get("query_string", b"").decode(), keep_blank_values=True
                        ).get(WORKSPACE_QUERY)
                        client_identity = values[0] if values else None
                    if client_identity is not None and client_identity != pin.identity:
                        body = json.dumps(
                            {
                                "detail": {
                                    "code": "workspace_changed",
                                    "workspace_name": _workspace_name(),
                                }
                            },
                            separators=(",", ":"),
                        ).encode()
                        await send(
                            {
                                "type": "http.response.start",
                                "status": 409,
                                "headers": [
                                    (b"content-type", b"application/json"),
                                    (b"content-length", str(len(body)).encode()),
                                    *(
                                        [(WORKSPACE_HEADER.encode(), pin.identity.encode())]
                                        if pin.identity is not None
                                        else []
                                    ),
                                ],
                            }
                        )
                        await send({"type": "http.response.body", "body": body})
                        return

                async def send_wrapper(message: Message) -> None:
                    if message["type"] == "http.response.start":
                        identity = workspace_identity()
                        if identity is not None:
                            message = dict(message)
                            headers: list[tuple[bytes, bytes]] = list(message.get("headers", []))
                            headers.append((WORKSPACE_HEADER.encode(), identity.encode()))
                            message["headers"] = headers
                    await send(message)

                await self.app(scope, receive, send_wrapper)
        finally:
            reset_pin(token)
