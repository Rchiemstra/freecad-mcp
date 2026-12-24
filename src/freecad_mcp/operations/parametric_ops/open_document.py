"""Public MCP adapter for typed ``open_document``."""

from __future__ import annotations

import json
from collections.abc import Mapping

from mcp.types import CallToolResult

from ..._shared.protocol.json_rpc_client import JsonRpcRemoteError
from ..._shared.protocol.open_document_contract import (
    PathName,
    _canonical_request_id,
    make_open_document_uncertain,
    parse_open_document_response,
)
from ...freecad_client import FreeCADConnection
from ...freecad_client_ops.rpc_invocation_error import RpcInvocationError
from ...responses.tool_results import tool_fail, tool_ok


def open_document_operation(
    freecad: FreeCADConnection, path: str, module: str | None = None,
    *, request_id: str | None = None,
) -> CallToolResult:
    try:
        kwargs = {"module": module} if module is not None else {}
        if request_id is not None:
            kwargs["request_id"] = request_id
        raw_result: object = freecad.open_document(PathName(path), **kwargs)
    except Exception as exc:
        raw_result = make_open_document_uncertain(
            "OPEN_DOCUMENT_TRANSPORT_UNCERTAIN",
            "open_document response unavailable. Document state requires reconciliation.",
            committed=None,
        )
        if isinstance(exc, RpcInvocationError):
            request_id = _canonical_request_id(exc.request_id)
            cause = exc.cause
            if (
                request_id is not None
                and isinstance(cause, JsonRpcRemoteError)
                and cause.semantic_code in {"REQUEST_IN_PROGRESS", "REQUEST_ID_REUSE"}
                and (
                    not isinstance(cause.data, Mapping)
                    or "request_id" not in cause.data
                    or _canonical_request_id(cause.data["request_id"]) == request_id
                )
            ):
                raw_result = make_open_document_uncertain(
                    cause.semantic_code, cause.message, committed=None,
                )
            if request_id is not None:
                raw_result["request_id"] = request_id
    result = parse_open_document_response(raw_result)
    structured = dict(result)
    if result["success"] is False:
        message = f"Failed to open document: {result['error']}"
        if result["error_code"] == "REQUEST_IN_PROGRESS":
            message += " Use get_request_status with this request ID."
        return tool_fail(
            message,
            structured=structured,
            error_code=result["error_code"],
        )
    return tool_ok(
        json.dumps(result, ensure_ascii=False, default=str),
        structured=structured,
    )

