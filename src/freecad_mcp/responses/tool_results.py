import json
import re
import time
from collections.abc import Mapping
from typing import Any

from mcp.types import CallToolResult, ImageContent, TextContent

from ..outcomes import OutcomeStatus, extract_error_code, status_from_error_code
from .constants import _ERROR_STATUSES
from .envelope import build_envelope, status_for_success_data


def _text_item(message: str) -> TextContent:
    return TextContent(type="text", text=message)


def text_response(message: str) -> CallToolResult:
    return tool_ok(message)


def json_response(
    data: object,
    *,
    status: OutcomeStatus | str | None = None,
    message: str | None = None,
) -> CallToolResult:
    readable = (
        message
        if message is not None
        # Keep the compatibility text as one complete JSON line. Several
        # existing clients intentionally scan mixed FreeCAD output from the end
        # for the last JSON object, while structuredContent remains the
        # authoritative machine representation.
        else json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str)
    )
    structured = data if isinstance(data, Mapping) else {"value": data}
    chosen = status or status_for_success_data(structured)
    envelope = build_envelope(
        message=readable if message is None else message,
        structured=structured,
        status=chosen,
    )
    return tool_ok(readable, structured=envelope)


def tool_ok(
    message: str,
    *,
    screenshot: str | None = None,
    screenshots: list[str] | None = None,
    only_text_feedback: bool = False,
    structured: dict[str, Any] | None = None,
    status: OutcomeStatus | str | None = None,
) -> CallToolResult:
    chosen = status or status_for_success_data(structured)
    envelope = build_envelope(
        message=message,
        structured=structured,
        status=chosen,
    )
    content: list[TextContent | ImageContent] = [_text_item(message)]
    if not only_text_feedback:
        images = list(screenshots or [])
        if screenshot:
            images.insert(0, screenshot)
        for image in images:
            if image:
                content.append(ImageContent(type="image", data=image, mimeType="image/png"))
    return CallToolResult(
        content=content,
        structuredContent=envelope,
        isError=str(envelope["status"]) in _ERROR_STATUSES,
    )


_POLLABLE_REQUEST_ID = re.compile(
    r"request_id=([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
)


def _surface_pollable_request_id(message: str, structured: dict[str, Any]) -> None:
    """Copy a lost-request id into the tool payload when the text names one."""

    if structured.get("request_id"):
        return
    if "get_request_status" not in message and "outcome is uncertain" not in message:
        return
    match = _POLLABLE_REQUEST_ID.search(message)
    if match:
        structured["request_id"] = match.group(1)


def tool_fail(
    message: str,
    *,
    structured: dict[str, Any] | None = None,
    error_code: str | None = None,
    status: OutcomeStatus | str | None = None,
    transport_status: str | None = None,
) -> CallToolResult:
    payload = dict(structured or {})
    _surface_pollable_request_id(message, payload)
    code = error_code or extract_error_code(payload)
    chosen = status or status_from_error_code(code)
    envelope = build_envelope(
        message=message,
        structured=payload,
        status=chosen,
        error=message,
        error_code=code,
    )
    if transport_status is not None:
        envelope.setdefault("layers", {})["transport_status"] = transport_status
    return CallToolResult(
        content=[_text_item(message)],
        structuredContent=envelope,
        isError=str(envelope["status"]) in _ERROR_STATUSES,
    )


def add_screenshot_if_available(
    response: CallToolResult,
    screenshot: str | dict[str, Any] | None,
    only_text_feedback: bool,
) -> CallToolResult:
    if only_text_feedback or not isinstance(screenshot, str) or not screenshot or response.isError:
        return response
    content = list(response.content)
    content.append(ImageContent(type="image", data=screenshot, mimeType="image/png"))
    return CallToolResult(
        content=content,
        structuredContent=response.structuredContent,
        isError=response.isError,
    )


def screenshot_error_message(screenshot: dict[str, Any]) -> str:
    error = screenshot.get("error")
    if isinstance(error, Mapping):
        error = error.get("message")
    return str(error or screenshot.get("message") or "Screenshot capture failed")


def capture_read_screenshot(
    freecad: Any,
    structured: dict[str, Any],
    *,
    only_text_feedback: bool,
    **screenshot_args: Any,
) -> str | None:
    """Best-effort view capture for a read that already has its data.

    A blank view or a capture error is reported on ``screenshot_warning`` and
    does not fail the read.
    """

    if only_text_feedback:
        return None
    try:
        screenshot = freecad.get_active_screenshot(**screenshot_args)
    except Exception as exc:
        structured["screenshot_warning"] = f"Screenshot unavailable: {exc}"
        return None
    if isinstance(screenshot, str) and screenshot:
        return screenshot
    reason = (
        screenshot_error_message(screenshot)
        if isinstance(screenshot, dict)
        else "the view did not return an image"
    )
    structured["screenshot_warning"] = f"Screenshot unavailable: {reason}"
    return None


def capture_committed_screenshot(
    freecad: Any,
    structured: dict[str, Any],
    *,
    only_text_feedback: bool,
    document: str | None = None,
) -> str | None:
    """Best-effort view capture after a mutation has already committed.

    Pass the changed *document*: otherwise the GUI's active document is
    captured, which may be another one.
    """

    if only_text_feedback:
        return None
    started = time.monotonic()
    try:
        screenshot = (
            freecad.get_active_screenshot(document=document)
            if document
            else freecad.get_active_screenshot()
        )
    except Exception as exc:
        structured["screenshot_ms"] = round((time.monotonic() - started) * 1000.0, 3)
        structured["presentation_warning"] = f"Screenshot capture failed: {exc}"
        return None
    structured["screenshot_ms"] = round((time.monotonic() - started) * 1000.0, 3)
    if isinstance(screenshot, str) and screenshot:
        return screenshot
    message = (
        f"Screenshot capture failed: {screenshot_error_message(screenshot)}"
        if isinstance(screenshot, dict)
        else "Screenshot capture returned no image after the feature committed."
    )
    structured.setdefault("presentation_warning", message)
    return None
