"""Agent-to-FreeCAD wire contract for the ``open_document`` MCP operation."""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from freecad_mcp._shared.protocol.json_rpc_client import (
    JSON_RPC_HTTP_PATH,
    JSON_RPC_PROTOCOL_HEADER,
    JSON_RPC_PROTOCOL_VALUE,
)
from freecad_mcp.freecad_client import FreeCADConnection
from freecad_mcp.freecad_client_ops.connection_methods.connection_headers_ops import (
    configure_rpc_session,
)
from freecad_mcp.generated.capabilities.register_modules import tools_gui_document_a
from freecad_mcp.instrumented_server import InstrumentedFastMCP
from freecad_mcp.instrumented_server_ops.facade_bindings import (
    bind_instrumented_fast_mcp,
)
from freecad_mcp.rpc_session import RpcAuthenticationSession
from freecad_mcp.telemetry import writer as telemetry_writer
from freecad_mcp.telemetry.context import bind_context

pytestmark = pytest.mark.unit
_DEFAULT_RESPONSE = object()


class _RecordingFreeCADTransport:
    def __init__(self, response_result=_DEFAULT_RESPONSE) -> None:
        self.requests: list[tuple[str, dict, dict[str, str]]] = []
        self.closed = False
        self.response_result = response_result

    def request(self, path, payload, headers):
        request = json.loads(payload)
        self.requests.append((path, request, dict(headers)))
        envelope = request["params"][0]
        body_result = self.response_result
        if body_result is _DEFAULT_RESPONSE:
            body_result = {
                "contract_version": 1,
                "success": True,
                "ok": True,
                "outcome": "verified",
                "retry_safe": False,
            }
            extra = {"document_name": "part", "path": envelope["params"]["path"]}
            body_result.update(extra)
        response = {
            "jsonrpc": "2.0",
            "id": request["id"],
            "result": {
                "ok": True,
                "request_id": envelope["request_id"],
                "result": body_result,
            },
        }
        return (
            200,
            {JSON_RPC_PROTOCOL_HEADER.lower(): (JSON_RPC_PROTOCOL_VALUE,)},
            json.dumps(response).encode(),
        )

    def close(self) -> None:
        self.closed = True


def _invoke_registered(monkeypatch, transport, arguments):
    connection = FreeCADConnection(
        host="127.0.0.1",
        port=9875,
        mcp_instance_id="c0deface-1111-4111-8111-000000000001",
    )
    session = RpcAuthenticationSession()
    session.mark_connected(
        "test-session-token",
        session_id="test-session",
        expires_at="2099-01-01T00:00:00Z",
    )
    configure_rpc_session(connection, session)
    connection.server.transport.close()
    connection.server.transport = transport
    monkeypatch.setattr(tools_gui_document_a, "server_connection", lambda: connection)
    if hasattr(tools_gui_document_a, "server_state"):
        monkeypatch.setattr(
            tools_gui_document_a,
            "server_state",
            lambda: SimpleNamespace(only_text_feedback=True),
        )
    bind_instrumented_fast_mcp(InstrumentedFastMCP)
    mcp = InstrumentedFastMCP("open_document-contract")
    exports = {}
    tools_gui_document_a._register_open_document(mcp, dependencies=object(), exports=exports)

    async def invoke():
        async with create_connected_server_and_client_session(mcp._mcp_server) as client:
            listing = await client.list_tools()
            tool = next(tool for tool in listing.tools if tool.name == "open_document")
            assert set(tool.inputSchema["required"]) == {'path'}
            return await client.call_tool("open_document", arguments)

    try:
        return asyncio.run(invoke())
    finally:
        connection.disconnect()


def test_open_document_sends_exact_authenticated_json_rpc_values_to_freecad(monkeypatch):
    transport = _RecordingFreeCADTransport()
    result = _invoke_registered(monkeypatch, transport, {'path': 'C:/models/part.FCStd'})

    assert result.isError is False
    assert len(transport.requests) == 1
    path, request, headers = transport.requests[0]
    assert path == JSON_RPC_HTTP_PATH
    assert request["jsonrpc"] == "2.0"
    assert request["method"] == "invoke_v2"
    envelope = request["params"][0]
    assert uuid.UUID(envelope["request_id"]).version == 5
    assert result.structuredContent["request_id"] == envelope["request_id"]
    assert result.structuredContent["data"]["request_id"] == envelope["request_id"]
    assert envelope["protocol_version"] == 2
    assert envelope["session_token"] == "test-session-token"
    assert envelope["method"] == "open_document"
    assert envelope["params"] == {'path': 'C:/models/part.FCStd'}
    assert envelope["operation"] == {"name": 'Open document'}
    assert headers["X-MCP-Instance-Id"] == "c0deface-1111-4111-8111-000000000001"
    assert headers[JSON_RPC_PROTOCOL_HEADER] == JSON_RPC_PROTOCOL_VALUE
    assert transport.closed is True


def test_public_route_never_turns_rejection_into_success(monkeypatch):
    arguments = dict({'path': 'C:/models/part.FCStd'})
    if "path" in arguments and isinstance(arguments["path"], str):
        arguments["path"] = ""
    transport = _RecordingFreeCADTransport(
        {
            "contract_version": 1,
            "success": False,
            "ok": False,
            "outcome": "rejected",
            "committed": False,
            "retry_safe": True,
            "error_code": "INVALID_ARGUMENT",
            "error": "invalid",
        }
    )
    result = _invoke_registered(monkeypatch, transport, arguments)
    assert result.isError is True
    assert result.structuredContent["error_code"] == "INVALID_ARGUMENT"
    assert result.structuredContent["data"]["committed"] is False


def test_public_route_marks_committed_but_invalid_response_non_retryable(monkeypatch):
    payload = {
        "contract_version": 1,
        "success": True,
        "ok": True,
        "outcome": "verified",
        "retry_safe": False,
    }
    transport = _RecordingFreeCADTransport(payload)
    result = _invoke_registered(monkeypatch, transport, {'path': 'C:/models/part.FCStd'})
    assert result.isError is True
    assert result.structuredContent["error_code"] == 'INVALID_OPEN_DOCUMENT_RESPONSE'
    assert result.structuredContent["data"]["outcome"] == "uncertain"
    assert result.structuredContent["data"].get("committed") is None
    assert result.structuredContent["data"]["retry_safe"] is False


def test_mcp_schema_rejects_non_string_before_json_rpc(monkeypatch):
    transport = _RecordingFreeCADTransport()
    arguments = dict({'path': 'C:/models/part.FCStd'})
    arguments['path'] = None
    result = _invoke_registered(monkeypatch, transport, arguments)
    assert result.isError is True
    assert transport.requests == []


def test_gui_timeout_preserves_envelope_request_id(monkeypatch):
    transport = _RecordingFreeCADTransport({
        "success": False,
        "error_code": "GUI_TIMEOUT_DURING_EXECUTION",
        "error": "The GUI call timed out",
        "execution_started": True,
        "completion_uncertain": True,
        "timeout_stage": "during_execution",
    })
    result = _invoke_registered(monkeypatch, transport, {"path": "C:/models/part.FCStd"})
    envelope_id = transport.requests[0][1]["params"][0]["request_id"]
    assert result.isError
    assert result.structuredContent["request_id"] == envelope_id
    assert result.structuredContent["data"]["request_id"] == envelope_id
    assert result.structuredContent["data"]["outcome"] == "uncertain"
    assert result.structuredContent["data"]["retry_safe"] is False



@pytest.mark.parametrize("kind", ["lost", "malformed", "remote", "inner", "outer"])
def test_transport_failure_or_mismatch_keeps_actual_envelope_id(monkeypatch, tmp_path, kind):
    wrong_id = str(uuid.uuid4())
    telemetry_path = tmp_path / "telemetry.jsonl"
    writer = telemetry_writer.TelemetryWriter(telemetry_path, enabled=True)
    monkeypatch.setattr(telemetry_writer, "_DEFAULT_WRITER", writer)

    class Reply(_RecordingFreeCADTransport):
        def request(self, path, payload, headers):
            if kind in {"lost", "remote"}:
                request = json.loads(payload)
                self.requests.append((path, request, dict(headers)))
                if kind == "lost":
                    raise TimeoutError("synthetic-secret-sentinel")
                body = {"jsonrpc": "2.0", "id": request["id"],
                        "error": {"code": -32000, "message": "synthetic-secret-sentinel"}}
                return 200, {JSON_RPC_PROTOCOL_HEADER.lower(): (JSON_RPC_PROTOCOL_VALUE,)}, json.dumps(body).encode()
            status, response_headers, response_body = super().request(path, payload, headers)
            decoded = json.loads(response_body)
            if kind == "inner":
                decoded["result"]["result"]["request_id"] = wrong_id
            elif kind == "outer":
                decoded["result"]["request_id"] = wrong_id
            return status, response_headers, json.dumps(decoded).encode()

    transport = Reply(123) if kind == "malformed" else Reply()
    with bind_context(request_id="outer-context-id", execution_id="outer-execution-id"):
        result = _invoke_registered(monkeypatch, transport, {"path": "C:/models/part.FCStd"})
    request = transport.requests[0][1]
    actual = request["params"][0]["request_id"]
    if kind == "remote":
        assert str(request["id"]) != actual
    assert result.isError
    assert result.structuredContent["request_id"] == actual
    assert result.structuredContent["data"]["request_id"] == actual
    assert result.structuredContent["data"]["outcome"] == "uncertain"
    assert result.structuredContent["data"]["retry_safe"] is False
    assert wrong_id not in repr(result)
    assert "synthetic-secret-sentinel" not in repr(result)
    assert "test-session-token" not in repr(result)
    events = [json.loads(line) for line in telemetry_path.read_text().splitlines()]
    mismatches = [event for event in events if event.get("error_code") == "REQUEST_ID_MISMATCH"]
    assert len(mismatches) == (1 if kind in {"inner", "outer"} else 0)
    if mismatches:
        event = mismatches[0]
        assert event["source"] == "rpc_client"
        assert event["event"] == "rpc_invocation_failed"
        assert event["status"] == "failed"
        assert event["payload"] == {"method": "open_document", "exception_type": "ValueError"}
        rendered = json.dumps(event)
        for secret in (actual, wrong_id, "outer-context-id", "outer-execution-id", "test-session-token"):
            assert secret not in rendered


def test_public_request_id_is_forwarded_and_invalid_id_is_refused(monkeypatch):
    request_id = str(uuid.uuid4())
    transport = _RecordingFreeCADTransport()
    result = _invoke_registered(monkeypatch, transport, {
        "path": "C:/models/part.FCStd", "module": "Import", "request_id": request_id,
    })
    assert result.isError is False
    envelope = transport.requests[0][1]["params"][0]
    assert envelope["request_id"] == request_id
    assert envelope["params"] == {"path": "C:/models/part.FCStd", "module": "Import"}
    assert result.structuredContent["request_id"] == request_id

    transport = _RecordingFreeCADTransport()
    result = _invoke_registered(monkeypatch, transport, {
        "path": "C:/models/part.FCStd", "request_id": "invalid",
    })
    assert result.isError
    assert result.structuredContent["error_code"] == "INVALID_ARGUMENT"
    assert transport.requests == []


@pytest.mark.parametrize("code,message", [
    ("REQUEST_IN_PROGRESS", "The matching authenticated request is still running"),
    ("REQUEST_ID_REUSE", "Request ID was reused with different request content"),
])
@pytest.mark.parametrize("data_id", ["matching", "omitted", "mismatch", "malformed"])
def test_public_open_preserves_mapped_replay_refusal(monkeypatch, code, message, data_id):
    from addon.FreeCADMCP.rpc_server.lease_protocol import LeaseProtocolError, public_error
    from addon.FreeCADMCP.rpc_server.methods.v2_methods_ops.invoke_v2_replay import in_progress_replay_response
    from addon.FreeCADMCP.transport.json_rpc_errors import json_rpc_error_from_result

    wrong_id = str(uuid.uuid4())

    class Reply(_RecordingFreeCADTransport):
        def request(self, path, payload, headers):
            request = json.loads(payload)
            self.requests.append((path, request, dict(headers)))
            actual_id = request["params"][0]["request_id"]
            if code == "REQUEST_IN_PROGRESS":
                result = in_progress_replay_response(
                    envelope=SimpleNamespace(request_id=actual_id), invocation_runtime_id="addon",
                )
            else:
                result = public_error(LeaseProtocolError(code, message), request_id=actual_id)
            if data_id == "omitted":
                result.pop("request_id", None)
            elif data_id in {"mismatch", "malformed"}:
                result["request_id"] = wrong_id if data_id == "mismatch" else "not-a-uuid"
            result["error"]["message"] += " test-session-token"
            error = json_rpc_error_from_result(result)
            assert error["code"] == -32001
            assert str(request["id"]) != actual_id
            body = {"jsonrpc": "2.0", "id": request["id"], "error": error}
            return 200, {JSON_RPC_PROTOCOL_HEADER.lower(): (JSON_RPC_PROTOCOL_VALUE,)}, json.dumps(body).encode()

    request_id = str(uuid.uuid4())
    transport = Reply()
    result = _invoke_registered(monkeypatch, transport, {
        "path": "C:/models/part.FCStd", "request_id": request_id,
    })
    assert result.isError
    data = result.structuredContent["data"]
    assert data["retry_safe"] is False
    assert data["request_id"] == request_id
    assert result.structuredContent["request_id"] == request_id
    assert wrong_id not in repr(result)
    assert "test-session-token" not in repr(result)
    if data_id in {"mismatch", "malformed"}:
        assert data["error_code"] == "OPEN_DOCUMENT_TRANSPORT_UNCERTAIN"
        assert message not in repr(result)
        assert "get_request_status" not in repr(result)
    else:
        assert data["error_code"] == code
        assert data["error"] == message + " [REDACTED]"
        if code == "REQUEST_IN_PROGRESS":
            assert "get_request_status" in result.content[0].text
            assert "get_request_status" not in data["error"]
