"""View refusals retain their real cause across both RPC paths."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from mcp.types import ImageContent

from freecad_mcp._shared.protocol.json_rpc_client import JsonRpcRemoteError
from freecad_mcp.generated.capabilities.connection_methods.connection_view_ops import (
    get_active_screenshot,
)
from freecad_mcp.operations.core_ops.execute_ops import get_view_operation
from freecad_mcp.responses.tool_results import (
    add_screenshot_if_available,
    capture_committed_screenshot,
    capture_read_screenshot,
    tool_ok,
)


pytestmark = pytest.mark.unit


def connection(routed, plain=None):
    server = SimpleNamespace(get_active_screenshot=MagicMock(return_value=plain))
    facade = SimpleNamespace(_invoke_mutation_v2=MagicMock(return_value=routed), server=server)
    return SimpleNamespace(
        get_active_screenshot=lambda *args, **kwargs: get_active_screenshot(facade, *args, **kwargs),
        get_gui_state=MagicMock(),
        server=server,
        route=facade._invoke_mutation_v2,
    )


@pytest.mark.parametrize("v2", [False, True], ids=["plain-rpc", "v2"])
def test_get_view_surfaces_refusal_and_code(v2):
    failure = {"success": False, "error": "authenticated RPC v2 required",
               "error_code": "LEASE_PROTOCOL_REQUIRED"}
    conn = connection(failure if v2 else None, failure)
    response = get_view_operation(conn, "Isometric")
    assert response.isError
    assert "authenticated RPC v2 required" in response.content[0].text
    assert response.structuredContent["error_code"] == "LEASE_PROTOCOL_REQUIRED"
    conn.get_gui_state.assert_not_called()
    if v2:
        conn.server.get_active_screenshot.assert_not_called()
    else:
        conn.server.get_active_screenshot.assert_called_once()


@pytest.mark.parametrize("v2", [False, True], ids=["plain-rpc", "v2"])
def test_get_view_surfaces_structured_rpc_exception(v2):
    conn = connection(None)
    call = conn.route if v2 else conn.server.get_active_screenshot
    call.side_effect = JsonRpcRemoteError(
        -32000, "sign in required", data={"error_code": "RPC_AUTHENTICATION_REQUIRED"}
    )
    response = get_view_operation(conn, "Isometric")
    assert response.isError
    assert "sign in required" in response.content[0].text
    assert response.structuredContent["error_code"] == "RPC_AUTHENTICATION_REQUIRED"
    if v2:
        conn.server.get_active_screenshot.assert_not_called()


def test_optional_screenshot_does_not_embed_error_as_image():
    response = add_screenshot_if_available(
        tool_ok("operation completed"), {"success": False, "error": "refused"}, False
    )
    assert not response.isError
    assert not any(isinstance(item, ImageContent) for item in response.content)


def test_get_view_keeps_techdraw_diagnostic():
    conn = connection({"ok": False, "error": "TechDraw pages are not in the 3D view: Page"})
    response = get_view_operation(conn, "Isometric")
    assert response.isError
    assert "TechDraw pages are not in the 3D view: Page" in response.content[0].text
    assert not any(isinstance(item, ImageContent) for item in response.content)
    conn.server.get_active_screenshot.assert_not_called()


def test_nested_v2_refusal_keeps_message_and_code():
    conn = connection({"result": {"ok": False, "error": {
        "message": "Sign in required", "code": "RPC_AUTHENTICATION_REQUIRED",
    }}})
    response = get_view_operation(conn, "Isometric")
    assert response.isError
    assert "Sign in required" in response.content[0].text
    assert response.structuredContent["error_code"] == "RPC_AUTHENTICATION_REQUIRED"
    conn.server.get_active_screenshot.assert_not_called()


def test_optional_screenshot_keeps_structured_warning():
    conn = connection({"ok": False, "error": "view unavailable"})
    read = {}
    committed = {}
    assert capture_read_screenshot(conn, read, only_text_feedback=False) is None
    assert "view unavailable" in read["screenshot_warning"]
    assert capture_committed_screenshot(conn, committed, only_text_feedback=False) is None
    assert "view unavailable" in committed["presentation_warning"]
