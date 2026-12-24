"""Adversarial wire cases for the ``open_document`` contract."""

from __future__ import annotations

from itertools import product
from types import SimpleNamespace

import pytest

from freecad_mcp._shared.protocol.open_document_contract import (
    DocumentName,
    PathName,
    make_open_document_failure,
    make_open_document_success,
    make_open_document_uncertain,
    parse_open_document_response,
)
from freecad_mcp.operations.parametric_ops.open_document import open_document_operation


def _success():
    return make_open_document_success(DocumentName("part"), "C:/models/part.FCStd")


@pytest.mark.parametrize("raw", [None, [], 1, "timeout", {}, {1: "bad key"}])
def test_unknown_response_never_proves_rejection(raw):
    result = parse_open_document_response(raw)
    assert result["success"] is False
    assert result["outcome"] == "uncertain"
    assert result["committed"] is None
    assert result["retry_safe"] is False


@pytest.mark.parametrize("version", [None, True, False, 1.0, "1", 0, 2])
def test_contract_version_must_be_the_exact_integer(version):
    assert parse_open_document_response(dict(_success(), contract_version=version))["success"] is False


@pytest.mark.parametrize(
    "change",
    [
        {"rollback_failed": True},
        {"rollback_succeeded": False},
        {"rollback_succeeded": True},
        {"native_status": "Rejected"},
        {"success": 1},
        {"ok": 1},
        {"committed": 1},
        {"retry_safe": 0},
        {'path': None},
    ],
)
def test_contradictory_or_malformed_success_cannot_escape(change):
    result = parse_open_document_response(dict(_success(), **change))
    assert result["success"] is False
    assert result["outcome"] == "uncertain"
    assert result["retry_safe"] is False


def test_valid_success_round_trips():
    raw = _success()
    assert parse_open_document_response(raw) == raw


def test_valid_failure_round_trips():
    raw = make_open_document_failure("BUSY", "Retry", native_status="Busy")
    assert parse_open_document_response(raw) == raw


@pytest.mark.parametrize("committed", [None, False, True])
def test_valid_uncertain_round_trips(committed):
    raw = make_open_document_uncertain("STATE_UNKNOWN", "Reconcile", committed=committed)
    assert parse_open_document_response(raw) == raw


@pytest.mark.parametrize(
    ("success", "outcome", "retry_safe"),
    list(product((True, False), ("verified", "rejected", "uncertain", "compensated"), (True, False))),
)
def test_only_the_complete_success_discriminant_can_succeed(success, outcome, retry_safe):
    raw = dict(_success(), success=success, outcome=outcome, retry_safe=retry_safe)
    result = parse_open_document_response(raw)
    assert result["success"] is (
        success is True and outcome == "verified" and retry_safe is False
    )


def test_transport_failure_preserves_unknown_model_state():
    def lost_response(*_args, **_kwargs):
        raise TimeoutError("response lost after request was sent")

    client = SimpleNamespace(
        open_document=lost_response,
        get_active_screenshot=lambda: None,
    )
    response = open_document_operation(client, "C:/models/part.FCStd")
    assert response.isError is True
    data = response.structuredContent["data"]
    assert data["outcome"] == "uncertain"
    assert data["retry_safe"] is False


@pytest.mark.parametrize("raw", [
    _success(),
    make_open_document_failure("INVALID_ARGUMENT", "bad"),
    make_open_document_uncertain("STATE_UNKNOWN", "unknown", committed=None),
    {"contract_version": 1, "success": False, "ok": False,
     "outcome": "compensated", "committed": False, "retry_safe": False,
     "error_code": "FAILED", "error": "rolled back"},
])
def test_contract_preserves_request_id_on_each_outcome(raw):
    request_id = "b090256b-beb6-4f06-9204-89cb7cbd94b5"
    result = parse_open_document_response(dict(raw, request_id=request_id))
    assert result["request_id"] == request_id
    assert "request_id" not in result.get("diagnostics", {})
    assert result["outcome"] == raw["outcome"]


@pytest.mark.parametrize("bad_id", [None, "synthetic-secret-sentinel", 12, "00000000-0000-0000-0000-000000000000"])
def test_invalid_request_id_fails_closed_without_echo(bad_id):
    result = parse_open_document_response(dict(_success(), request_id=bad_id))
    assert result["outcome"] == "uncertain"
    assert result["retry_safe"] is False
    assert "request_id" not in result
    assert "synthetic-secret-sentinel" not in repr(result)


def test_unknown_error_does_not_invent_id_or_echo_secrets():
    def fail(*_args, **_kwargs):
        raise RuntimeError("synthetic-secret-sentinel")
    response = open_document_operation(SimpleNamespace(open_document=fail), "part.FCStd")
    assert response.isError
    assert "request_id" not in response.structuredContent["data"]
    assert "synthetic-secret-sentinel" not in repr(response)


def test_invalid_exception_request_id_is_not_exposed():
    from freecad_mcp.freecad_client_ops.rpc_invocation_error import RpcInvocationError

    def fail(*_args, **_kwargs):
        raise RpcInvocationError("open_document", TimeoutError(),
                                 request_id="synthetic-secret-sentinel")
    response = open_document_operation(SimpleNamespace(open_document=fail), "part.FCStd")
    assert response.isError
    assert "request_id" not in response.structuredContent["data"]
    assert "synthetic-secret-sentinel" not in repr(response)



def test_existing_correlated_invocation_error_is_preserved():
    from freecad_mcp.freecad_client_ops.rpc_invocation_error import RpcInvocationError
    from freecad_mcp.generated.capabilities.connection_methods.connection_v2_ops import (
        _invoke_mutation_v2,
    )

    request_id = "b090256b-beb6-4f06-9204-89cb7cbd94b5"
    error = RpcInvocationError("open_document", TimeoutError(), request_id=request_id)
    def fail(*_args, **_kwargs):
        raise error
    conn = SimpleNamespace(
        _build_v2_context=lambda **_: SimpleNamespace(request_id=request_id),
        invoke_v2=fail,
    )
    with pytest.raises(RpcInvocationError) as caught:
        _invoke_mutation_v2(conn, "open_document", {}, request_id=request_id)
    assert caught.value is error
