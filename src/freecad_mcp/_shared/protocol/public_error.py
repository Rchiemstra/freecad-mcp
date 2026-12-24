"""Bounded public error payloads for authenticated RPC v2."""

from __future__ import annotations

import uuid
from typing import Any

from .protocol_error import ProtocolError
from .validation import _is_uuid

RPC_V2_SETUP_HINT = (
    "Configure profile_instance_id and auth_secret_file. See "
    "scripts/setup_isolated_profile.py and doc/isolated-instance.md."
)
RPC_V2_MISSING_BOTH = "Both RPC v2 settings are missing. " + RPC_V2_SETUP_HINT
RPC_V2_MISSING_PROFILE = "The profile_instance_id setting is missing. " + RPC_V2_SETUP_HINT
RPC_V2_MISSING_SECRET_FILE = "The auth_secret_file setting is missing. " + RPC_V2_SETUP_HINT
RPC_V2_UNAVAILABLE = "Authenticated RPC v2 could not initialize. " + RPC_V2_SETUP_HINT
# Only protocol codes emitted while loading a profile secret or constructing
# the runtime identity may be included in the otherwise fixed public text.
RPC_V2_SETUP_CODES = frozenset({
    "PROFILE_SECRET_UNAVAILABLE", "INSECURE_PROFILE_SECRET", "INVALID_PROFILE_SECRET",
    "PROFILE_SECRET_CHANGED", "INVALID_IDENTITY", "INVALID_IDENTIFIER", "INVALID_SESSION_TTL",
})
RPC_V2_PUBLIC_DIAGNOSTICS = frozenset({
    RPC_V2_MISSING_BOTH, RPC_V2_MISSING_PROFILE, RPC_V2_MISSING_SECRET_FILE, RPC_V2_UNAVAILABLE,
    *(f"{RPC_V2_UNAVAILABLE} ({code})" for code in RPC_V2_SETUP_CODES),
})


def public_error(
    error: BaseException,
    *,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Return a bounded error payload without exception internals or secrets."""

    if isinstance(error, ProtocolError):
        return error.to_public_dict(request_id=request_id)
    result: dict[str, Any] = {
        "ok": False,
        "error": {
            "code": "INTERNAL_PROTOCOL_ERROR",
            "message": "The authenticated RPC request could not be processed",
        },
    }
    if request_id is not None and _is_uuid(request_id):
        result["request_id"] = str(uuid.UUID(request_id))
    return result
