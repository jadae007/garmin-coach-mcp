"""ASGI entry point: auth + routing in front of the MCP JSON-RPC handler.

Routes
    POST /mcp            auth via  Authorization: Bearer <MCP_AUTH_TOKEN>  or  X-API-Key
    POST /mcp/<token>    auth via the URL (for clients that cannot send headers,
                         e.g. claude.ai custom connectors without request-header support)
    GET  /health         liveness, no secrets

The server fails closed: if MCP_AUTH_TOKEN is unset or shorter than 32 chars,
every /mcp request gets 503.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
from typing import Any, Awaitable, Callable

from . import __version__
from .garmin import KEY_ENV
from .mcp_server import handle_body

LOG = logging.getLogger("garmin_coach_mcp")
AUTH_ENV = "MCP_AUTH_TOKEN"
MAX_BODY = 1_000_000

Scope = dict[str, Any]
Receive = Callable[[], Awaitable[dict[str, Any]]]
Send = Callable[[dict[str, Any]], Awaitable[None]]


def _expected_token() -> str | None:
    token = os.environ.get(AUTH_ENV, "").strip()
    return token if len(token) >= 32 else None


def _matches(given: str | None, expected: str) -> bool:
    return bool(given) and hmac.compare_digest(given.encode(), expected.encode())


def _headers(scope: Scope) -> dict[str, str]:
    return {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}


def _route(path: str) -> tuple[str, str | None]:
    """Return (route, path_token). Tolerates Vercel's /api/index prefix."""
    parts = [p for p in path.split("/") if p]
    if parts[:2] == ["api", "index"]:
        parts = parts[2:]
    if not parts:
        return "root", None
    if parts[0] == "mcp" and len(parts) <= 2:
        return "mcp", parts[1] if len(parts) == 2 else None
    if parts == ["health"]:
        return "health", None
    return "notfound", None


async def _send_json(send: Send, status: int, payload: Any, extra: list[tuple[bytes, bytes]] | None = None) -> None:
    body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode()
    headers = [(b"cache-control", b"no-store")]
    if payload is not None:
        headers.append((b"content-type", b"application/json; charset=utf-8"))
    headers += extra or []
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


async def _read_body(receive: Receive) -> bytes | None:
    chunks: list[bytes] = []
    size = 0
    while True:
        msg = await receive()
        if msg["type"] == "http.disconnect":
            return None
        chunk = msg.get("body", b"")
        size += len(chunk)
        if size > MAX_BODY:
            return None
        chunks.append(chunk)
        if not msg.get("more_body"):
            return b"".join(chunks)


async def app(scope: Scope, receive: Receive, send: Send) -> None:
    if scope["type"] == "lifespan":
        while True:
            msg = await receive()
            if msg["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif msg["type"] == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
                return
    if scope["type"] != "http":
        return

    route, path_token = _route(scope.get("path", "/"))
    method = scope.get("method", "GET").upper()

    if route == "health":
        await _send_json(send, 200, {
            "ok": True,
            "version": __version__,
            "auth_configured": _expected_token() is not None,
            "garmin_key_configured": bool(os.environ.get(KEY_ENV, "").strip()),
        })
        return
    if route in ("root", "notfound"):
        await _send_json(send, 404, {"error": "not found"})
        return

    expected = _expected_token()
    if expected is None:
        await _send_json(send, 503, {"error": f"{AUTH_ENV} is not configured (min 32 chars)"})
        return
    headers = _headers(scope)
    bearer = headers.get("authorization", "")
    bearer = bearer[7:].strip() if bearer.lower().startswith("bearer ") else None
    if not (_matches(bearer, expected) or _matches(headers.get("x-api-key"), expected)
            or _matches(path_token, expected)):
        await _send_json(send, 401, {"error": "unauthorized"},
                         [(b"www-authenticate", b'Bearer realm="garmin-coach-mcp"')])
        return

    if method != "POST":
        # Stateless server: no SSE stream (GET) and no sessions to DELETE.
        await _send_json(send, 405, {"error": "method not allowed"}, [(b"allow", b"POST")])
        return

    body = await _read_body(receive)
    if body is None:
        await _send_json(send, 413, {"error": "request body too large"})
        return
    status, payload = handle_body(body)
    await _send_json(send, status, payload)
