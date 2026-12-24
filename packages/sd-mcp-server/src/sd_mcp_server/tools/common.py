from __future__ import annotations

import json
import uuid
from typing import Any, Callable

from mcp.types import CallToolResult, ImageContent, TextContent

from ..protocol import BridgeRPCError


def json_text(payload: dict[str, Any]) -> TextContent:
    return TextContent(
        type="text",
        text=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
    )


def ok_result(payload: dict[str, Any]) -> CallToolResult:
    return CallToolResult(content=[json_text(payload)], structured_content=payload, is_error=False)


def error_result(err: BridgeRPCError) -> CallToolResult:
    return CallToolResult(content=[json_text(err.to_payload())], is_error=True)


def run_bridge_tool(fn: Callable[[], dict[str, Any]]) -> CallToolResult:
    try:
        data = fn()
        return ok_result(data)
    except BridgeRPCError as err:
        return error_result(err)
    except Exception as exc:
        return CallToolResult(
            content=[
                json_text(
                    {
                        "ok": False,
                        "error_type": "INTERNAL_ERROR",
                        "message": str(exc),
                    }
                )
            ],
            is_error=True,
        )


def image_and_text_result(b64_png: str, metadata: dict[str, Any]) -> CallToolResult:
    return CallToolResult(
        content=[
            ImageContent(type="image", data=b64_png, mime_type="image/png"),
            json_text(metadata),
        ],
        structured_content=metadata,
        is_error=False,
    )


def ensure_operation_id(operation_id: str | None, prefix: str = "op") -> str:
    if operation_id and operation_id.strip():
        return operation_id.strip()
    return f"{prefix}_{uuid.uuid4().hex[:12]}"
