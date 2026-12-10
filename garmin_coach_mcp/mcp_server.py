"""Minimal, stateless MCP (Streamable HTTP, JSON responses) for serverless hosts.

Implements only what a tools-only server needs: initialize, ping,
tools/list, tools/call and the initialized notification. No sessions, no SSE
stream, so it runs on Vercel functions without long-lived connections.
"""

from __future__ import annotations

import json
import logging
import traceback
from typing import Any

from . import __version__
from .fit_parse import FitParseError
from .garmin import GarminConfigError, GarminPersonalApiError, GarminService, HttpError
from .tools import TOOLS_BY_NAME, ToolInputError, public_tool_list

LOG = logging.getLogger("garmin_coach_mcp")

SUPPORTED_PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

INSTRUCTIONS = (
    "Garmin Coach MCP: อ่านอย่างเดียวจาก Garmin Connect Personal API. "
    "ขั้นตอนปกติ: list_runs หา activity_id → analyze_run สำหรับวิเคราะห์หลังวิ่ง, "
    "get_run_plan สำหรับ target ของ workout, compare_runs เทียบครั้งก่อนๆ, "
    "get_readiness ก่อนวิ่ง. ตัวเลขทั้งหมดคำนวณจาก .FIT รายวินาที; "
    "เวลาที่รายงานเป็น timer time (mm:ss)."
)

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

_service = GarminService()


def _error(id_: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


def _result(id_: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": id_, "result": result}


def _tool_error(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": True}


def call_tool(name: str, arguments: dict[str, Any], service: GarminService | None = None) -> dict[str, Any]:
    tool = TOOLS_BY_NAME.get(name)
    if tool is None:
        raise KeyError(name)
    svc = service or _service
    try:
        data = tool["handler"](svc, arguments)
    except ToolInputError as exc:
        return _tool_error(f"Invalid arguments: {exc}")
    except GarminConfigError as exc:
        return _tool_error(f"Server configuration: {exc}")
    except HttpError as exc:
        hint = {
            401: "Personal API key หมดอายุหรือถูกลบ — สร้าง key ใหม่แล้วอัปเดต env ใน Vercel",
            403: "Garmin ปฏิเสธสิทธิ์สำหรับ endpoint นี้",
            404: "ไม่พบข้อมูล (activity_id หรือวันที่ไม่มีข้อมูล)",
            429: "ถูก rate limit จาก Garmin — รอสักครู่แล้วลองใหม่",
        }.get(exc.status_code, "")
        return _tool_error(f"Garmin API HTTP {exc.status_code}. {hint}".strip())
    except FitParseError as exc:
        return _tool_error(f"อ่านไฟล์ FIT ไม่ได้: {exc}")
    except GarminPersonalApiError as exc:
        return _tool_error(f"Garmin API error: {exc}")
    except Exception:  # noqa: BLE001 — never leak a stack trace to the client
        LOG.error("tool %s failed:\n%s", name, traceback.format_exc())
        return _tool_error("Internal error while running the tool (ดู log ใน Vercel)")
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str)
    return {"content": [{"type": "text", "text": text}], "isError": False}


def handle_message(msg: Any) -> dict[str, Any] | None:
    """Handle one JSON-RPC message. Returns None for notifications/responses."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return _error(None, INVALID_REQUEST, "Invalid JSON-RPC message")
    method = msg.get("method")
    id_ = msg.get("id")
    is_notification = "id" not in msg
    if method is None:
        return None  # a response from the client; nothing to do
    params = msg.get("params") or {}
    if not isinstance(params, dict):
        return None if is_notification else _error(id_, INVALID_PARAMS, "params must be an object")

    if is_notification:
        return None

    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
        return _result(
            id_,
            {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "garmin-coach-mcp", "title": "Garmin Coach", "version": __version__},
                "instructions": INSTRUCTIONS,
            },
        )
    if method == "ping":
        return _result(id_, {})
    if method == "tools/list":
        return _result(id_, {"tools": public_tool_list()})
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if not isinstance(name, str) or not isinstance(args, dict):
            return _error(id_, INVALID_PARAMS, "tools/call needs name (string) and arguments (object)")
        try:
            return _result(id_, call_tool(name, args))
        except KeyError:
            return _error(id_, INVALID_PARAMS, f"Unknown tool: {name}")
    return _error(id_, METHOD_NOT_FOUND, f"Method not found: {method}")


def handle_body(body: bytes) -> tuple[int, Any]:
    """Return (http_status, json_payload_or_None) for a POST body."""
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return 400, _error(None, PARSE_ERROR, "Parse error")
    if isinstance(payload, list):
        if not payload:
            return 400, _error(None, INVALID_REQUEST, "Empty batch")
        responses = [r for r in (handle_message(m) for m in payload) if r is not None]
        return (200, responses) if responses else (202, None)
    response = handle_message(payload)
    return (200, response) if response is not None else (202, None)
