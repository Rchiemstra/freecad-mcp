"""Authenticated RPC v2 session setup during listener startup."""

from __future__ import annotations

import logging
from typing import Any

from .abort_start import abort_rpc_start

try:
    from ..._shared.protocol.protocol_error import ProtocolError
except ImportError:
    from _shared.protocol.protocol_error import ProtocolError

try:
    from ..._shared.protocol.public_error import (
        RPC_V2_MISSING_BOTH, RPC_V2_MISSING_PROFILE, RPC_V2_MISSING_SECRET_FILE,
        RPC_V2_SETUP_CODES, RPC_V2_UNAVAILABLE,
    )
except ImportError:
    from _shared.protocol.public_error import (
        RPC_V2_MISSING_BOTH, RPC_V2_MISSING_PROFILE, RPC_V2_MISSING_SECRET_FILE,
        RPC_V2_SETUP_CODES, RPC_V2_UNAVAILABLE,
    )

logger = logging.getLogger("FreeCADMCP.rpc_server")


def initialize_rpc_v2_session(
    rpc_mod: Any,
    *,
    profile_id: str,
    auth_secret_file: str,
    authentication_mode: str,
    actual_host: str,
    actual_port: int,
) -> str:
    rpc_mod.rpc_session_manager = None
    rpc_mod.rpc_runtime_manifest = None
    rpc_mod.rpc_v2_setup_diagnostic = ""
    if not profile_id or not auth_secret_file:
        if not profile_id and not auth_secret_file:
            rpc_mod.rpc_v2_setup_diagnostic = RPC_V2_MISSING_BOTH
        else:
            rpc_mod.rpc_v2_setup_diagnostic = (
                RPC_V2_MISSING_PROFILE if not profile_id else RPC_V2_MISSING_SECRET_FILE
            )
        return rpc_mod.rpc_v2_setup_diagnostic
    secret = None
    try:
        secret = rpc_mod.load_profile_secret(auth_secret_file)
        version_parts = list(rpc_mod._freecad_version_parts())
        freecad_version_text = ".".join(version_parts[:3]) or "unknown"
        freecad_revision = (
            version_parts[3]
            if len(version_parts) > 3 and version_parts[3]
            else "unknown"
        )
        rpc_mod.rpc_runtime_manifest = rpc_mod.make_runtime_manifest(
            profile_id=profile_id,
            addon_runtime_id=rpc_mod.rpc_server_runtime_id,
            freecad_pid=rpc_mod.os.getpid(),
            freecad_process_started_at=rpc_mod.rpc_server_started_at or None,
            boot_id=rpc_mod._boot_identity(),
            rpc_host=str(actual_host),
            rpc_port=int(actual_port),
            freecad_version=freecad_version_text,
            freecad_revision=freecad_revision,
            addon_version=rpc_mod.addon_version,
            addon_build_id=rpc_mod.addon_build_id,
            profile_path_fingerprint=rpc_mod._profile_fingerprint(),
        )
        session_kwargs: dict[str, Any] = {
            "manifest": rpc_mod.rpc_runtime_manifest,
            "secret": secret,
        }
        # Throwaway / soak profiles may inject a short TTL so e2e can exercise
        # cross-runtime prune without waiting the production 5-minute default.
        ttl_raw = rpc_mod.os.environ.get("FREECAD_MCP_SESSION_TTL_SECONDS", "").strip()
        if ttl_raw:
            try:
                ttl_value = float(ttl_raw)
                session_kwargs["session_ttl_seconds"] = ttl_value
            except ValueError:
                logger.warning(
                    "Ignoring invalid FREECAD_MCP_SESSION_TTL_SECONDS=%r", ttl_raw
                )
        try:
            rpc_mod.rpc_session_manager = rpc_mod.SessionManager(**session_kwargs)
        except Exception as ttl_exc:
            # Out-of-range TTL (e.g. 0.5 or 7200) raises INVALID_SESSION_TTL —
            # fall back to the production default rather than aborting startup
            # for a throwaway e2e misconfiguration.
            if "session_ttl_seconds" in session_kwargs and "INVALID_SESSION_TTL" in str(
                ttl_exc
            ):
                logger.warning(
                    "Ignoring out-of-range FREECAD_MCP_SESSION_TTL_SECONDS=%r (%s)",
                    ttl_raw,
                    ttl_exc,
                )
                session_kwargs.pop("session_ttl_seconds", None)
                rpc_mod.rpc_session_manager = rpc_mod.SessionManager(**session_kwargs)
            else:
                raise
        return ""
    except Exception as exc:
        public = RPC_V2_UNAVAILABLE
        if isinstance(exc, ProtocolError) and exc.code in RPC_V2_SETUP_CODES:
            public = f"{public} ({exc.code})"
        rpc_mod.rpc_v2_setup_diagnostic = public
        cause = str(exc)
        sensitive = [auth_secret_file]
        if isinstance(secret, bytes):
            sensitive.extend((str(secret), secret.hex()))
            try:
                sensitive.append(secret.decode("utf-8"))
            except UnicodeDecodeError:
                pass
        for value in sensitive:
            if value:
                cause = cause.replace(value, "<redacted>")
        cause = rpc_mod._redact_rpc_diagnostic(cause)
        logger.error("Could not initialize authenticated RPC v2: %s", cause)
        if authentication_mode == "enforce":
            abort_rpc_start(rpc_mod, close_listener=True)
            return f"RPC Server could not initialize authenticated RPC protocol: {cause}"
        return f"{public} ({cause})"
