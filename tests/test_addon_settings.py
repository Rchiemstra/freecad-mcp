"""Configuration migration and fail-closed transport-policy tests."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

SETTINGS_MODULE = (
    Path(__file__).resolve().parents[1]
    / "addon"
    / "FreeCADMCP"
    / "rpc_server"
    / "settings.py"
)


class _Console:
    def __init__(self) -> None:
        self.warnings: list[str] = []
        self.errors: list[str] = []

    def PrintWarning(self, message: str) -> None:
        self.warnings.append(message)

    def PrintError(self, message: str) -> None:
        self.errors.append(message)


def _load_settings(tmp_path: Path, monkeypatch):
    console = _Console()
    freecad = SimpleNamespace(
        Console=console,
        getUserAppDataDir=lambda: str(tmp_path),
    )
    monkeypatch.setitem(sys.modules, "FreeCAD", freecad)
    name = f"freecad_mcp_settings_test_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(name, SETTINGS_MODULE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for operation in (
        module.get_settings_path,
        module.load_settings,
        module.save_settings,
        module.ensure_profile_secret,
    ):
        monkeypatch.setitem(operation.__globals__, "FreeCAD", freecad)
    return module, console


def _write(tmp_path: Path, value) -> None:
    (tmp_path / "freecad_mcp_settings.json").write_text(
        json.dumps(value), encoding="utf-8"
    )


def test_new_ordinary_profile_defaults_to_observe(tmp_path, monkeypatch):
    settings, _console = _load_settings(tmp_path, monkeypatch)

    loaded = settings.load_settings()

    assert loaded["document_lease_mode"] == "observe"
    assert loaded["enable_document_lock"] is True
    assert loaded["document_lock_enforcement"] is False
    assert loaded["rpc_bind_host"] == "127.0.0.1"
    assert loaded["remote_enabled"] is False
    assert loaded["persist_task_summary_in_sidecar"] is False


def test_profile_secret_is_created_and_rehardened(tmp_path, monkeypatch):
    settings, _console = _load_settings(tmp_path, monkeypatch)

    _current, secret_path = settings.ensure_profile_secret({})
    secret = Path(secret_path)
    assert len(secret.read_bytes()) == 32
    if os.name != "nt":
        assert secret.stat().st_mode & 0o077 == 0
        secret.chmod(0o644)
        settings.ensure_profile_secret({"auth_secret_file": str(secret)})
        assert secret.stat().st_mode & 0o077 == 0


def test_profile_secret_accepts_pathlike_and_persists_string(tmp_path, monkeypatch):
    settings, _console = _load_settings(tmp_path, monkeypatch)
    secret = tmp_path / "nested" / "profile.secret"

    current, returned_path = settings.ensure_profile_secret(
        {"auth_secret_file": secret}
    )

    assert secret.is_file()
    assert current["auth_secret_file"] == str(secret)
    assert returned_path == str(secret)
    persisted = json.loads(
        (tmp_path / "freecad_mcp_settings.json").read_text(encoding="utf-8")
    )
    assert persisted["auth_secret_file"] == str(secret)


@pytest.mark.parametrize(
    ("enabled", "enforced", "expected"),
    [
        (True, True, "enforce"),
        (True, False, "observe"),
        (False, True, "off"),
        (False, False, "off"),
    ],
)
def test_legacy_boolean_migration_preserves_policy(
    tmp_path, monkeypatch, enabled, enforced, expected
):
    settings, _console = _load_settings(tmp_path, monkeypatch)
    _write(
        tmp_path,
        {
            "enable_document_lock": enabled,
            "document_lock_enforcement": enforced,
        },
    )

    loaded = settings.load_settings()

    assert loaded["document_lease_mode"] == expected
    assert loaded["enable_document_lock"] is (expected != "off")
    assert loaded["document_lock_enforcement"] is (expected == "enforce")
    persisted = json.loads(
        (tmp_path / "freecad_mcp_settings.json").read_text(encoding="utf-8")
    )
    assert persisted["document_lease_mode"] == expected


def test_existing_empty_settings_file_preserves_legacy_off(tmp_path, monkeypatch):
    settings, _console = _load_settings(tmp_path, monkeypatch)
    _write(tmp_path, {})

    assert settings.load_settings()["document_lease_mode"] == "off"


@pytest.mark.parametrize("payload", [{"document_lease_mode": "typo"}, []])
def test_invalid_persisted_configuration_fails_closed(tmp_path, monkeypatch, payload):
    settings, console = _load_settings(tmp_path, monkeypatch)
    _write(tmp_path, payload)

    loaded = settings.load_settings()

    assert loaded["document_lease_mode"] == "enforce"
    assert loaded["document_lock_enforcement"] is True
    assert loaded["auto_start_rpc"] is False
    assert loaded["remote_enabled"] is False
    assert loaded["_configuration_error"]
    assert console.warnings

    original = (tmp_path / "freecad_mcp_settings.json").read_text(encoding="utf-8")
    settings.save_settings(loaded)
    assert (tmp_path / "freecad_mcp_settings.json").read_text(
        encoding="utf-8"
    ) == original
    assert console.errors


def test_security_boolean_strings_are_not_truthy_configuration(tmp_path, monkeypatch):
    settings, _console = _load_settings(tmp_path, monkeypatch)
    _write(
        tmp_path,
        {
            "document_lease_mode": "enforce",
            "remote_enabled": True,
            "allow_authenticated_remote_without_transport_security": "false",
        },
    )

    loaded = settings.load_settings()

    assert loaded["_configuration_error"].startswith(
        "allow_authenticated_remote_without_transport_security must"
    )
    assert loaded["remote_enabled"] is False


def test_sidecar_task_summary_opt_in_requires_a_boolean(tmp_path, monkeypatch):
    settings, _console = _load_settings(tmp_path, monkeypatch)
    _write(
        tmp_path,
        {
            "document_lease_mode": "observe",
            "persist_task_summary_in_sidecar": "false",
        },
    )

    loaded = settings.load_settings()

    assert loaded["document_lease_mode"] == "enforce"
    assert loaded["persist_task_summary_in_sidecar"] is False
    assert "persist_task_summary_in_sidecar must" in loaded["_configuration_error"]


def test_legacy_boolean_strings_do_not_change_migration_policy(tmp_path, monkeypatch):
    settings, _console = _load_settings(tmp_path, monkeypatch)
    _write(
        tmp_path,
        {
            "enable_document_lock": "false",
            "document_lock_enforcement": "false",
        },
    )

    loaded = settings.load_settings()

    assert loaded["document_lease_mode"] == "enforce"
    assert "enable_document_lock must" in loaded["_configuration_error"]


def test_enforce_mode_rejects_plain_non_loopback_without_explicit_override(
    tmp_path, monkeypatch
):
    settings, _console = _load_settings(tmp_path, monkeypatch)
    policy = dict(settings.DEFAULT_SETTINGS)
    policy.update(
        {
            "document_lease_mode": "enforce",
            "profile_instance_id": str(uuid.uuid4()),
            "remote_enabled": True,
            "rpc_bind_host": "0.0.0.0",
        }
    )

    with pytest.raises(settings.SettingsPolicyError, match="plain non-loopback"):
        settings.resolve_rpc_bind_host(policy)

    policy["allow_authenticated_remote_without_transport_security"] = True
    assert settings.resolve_rpc_bind_host(policy) == "0.0.0.0"


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("127.0.0.1", True),
        ("127.42.0.9", True),
        ("::1", True),
        ("[::1]", True),
        ("LOCALHOST.", True),
        ("0.0.0.0", False),
        ("192.0.2.1", False),
        ("example.invalid", False),
    ],
)
def test_loopback_classification_is_explicit(tmp_path, monkeypatch, host, expected):
    settings, _console = _load_settings(tmp_path, monkeypatch)
    assert settings.is_loopback_host(host) is expected


def test_rpc_start_rejects_configuration_error_before_binding(monkeypatch):
    from addon.FreeCADMCP.rpc_server import rpc_server

    app_thread = object()
    dispatcher = SimpleNamespace(deleteLater=lambda: None)
    bound = []
    monkeypatch.setattr(
        rpc_server.QtWidgets.QApplication,
        "instance",
        staticmethod(lambda: SimpleNamespace(thread=lambda: app_thread)),
    )
    monkeypatch.setattr(
        rpc_server.QtCore.QThread,
        "currentThread",
        staticmethod(lambda: app_thread),
    )
    monkeypatch.setattr(
        rpc_server.FreeCADGui, "getMainWindow", lambda: None, raising=False
    )
    monkeypatch.setattr(rpc_server, "GuiDispatcher", lambda _parent: dispatcher)
    monkeypatch.setattr(
        rpc_server,
        "load_settings",
        lambda: {"_configuration_error": "unknown document_lease_mode"},
    )
    monkeypatch.setattr(
        rpc_server,
        "FilteredXMLRPCServer",
        lambda *args, **kwargs: bound.append((args, kwargs)),
    )

    result = rpc_server.start_rpc_server()

    assert "refused invalid" in result
    assert bound == []


def _prepare_authenticated_rpc_start(monkeypatch, *, session_manager):
    from addon.FreeCADMCP.rpc_server import rpc_server

    profile_id = str(uuid.uuid4())
    app_thread = object()
    dispatcher = SimpleNamespace(deleteLater=lambda: None)
    class _Server:
        server_address = ("127.0.0.1", 19875)

        def register_instance(self, instance):
            self.instance = instance

        def serve_forever(self):
            pass

        def server_close(self):
            pass

    class _Thread:
        def __init__(self, *, target, daemon):
            self.target = target
            self.daemon = daemon

        def start(self):
            pass

    settings = {
        "document_lease_mode": "observe",
        "profile_instance_id": profile_id,
        "auth_secret_file": "profile.secret",
        "rpc_port": 0,
        "remote_enabled": False,
        "allowed_ips": "127.0.0.1",
    }
    manifest = SimpleNamespace(
        protocol_version=2,
        features=("authenticated_rpc_v2",),
    )

    monkeypatch.setattr(rpc_server, "_addon_runtime", None)
    monkeypatch.setattr(
        rpc_server.QtWidgets.QApplication,
        "instance",
        staticmethod(lambda: SimpleNamespace(thread=lambda: app_thread)),
    )
    monkeypatch.setattr(
        rpc_server.QtCore.QThread,
        "currentThread",
        staticmethod(lambda: app_thread),
    )
    monkeypatch.setattr(
        rpc_server.FreeCADGui, "getMainWindow", lambda: None, raising=False
    )
    monkeypatch.setattr(rpc_server, "GuiDispatcher", lambda _parent: dispatcher)
    monkeypatch.setattr(rpc_server, "load_settings", lambda: dict(settings))
    monkeypatch.setattr(rpc_server, "configure_parts_library_path", lambda _path: None)
    monkeypatch.setattr(rpc_server, "_freecad_version_parts", lambda: ("1", "1", "0", "r"))
    monkeypatch.setattr(rpc_server, "_profile_fingerprint", lambda: "profile-hash")
    monkeypatch.setattr(rpc_server.FreeCAD, "getUserAppDataDir", lambda: "")
    monkeypatch.setattr(
        rpc_server.FreeCAD, "getHomePath", lambda: "", raising=False
    )
    monkeypatch.setattr(rpc_server.FreeCAD, "listDocuments", dict)
    monkeypatch.setattr(
        rpc_server, "WorkerManager", lambda *_args, **_kwargs: object()
    )
    monkeypatch.setattr(rpc_server, "resolve_rpc_bind_host", lambda _settings: "127.0.0.1")
    monkeypatch.setattr(rpc_server, "FilteredXMLRPCServer", lambda *_args, **_kwargs: _Server())
    monkeypatch.setattr(rpc_server, "make_runtime_manifest", lambda **_kwargs: manifest)
    monkeypatch.setattr(rpc_server, "SessionManager", session_manager)
    monkeypatch.setattr(rpc_server.threading, "Thread", _Thread)
    return rpc_server


def test_session_manager_built_when_configured(monkeypatch):
    built = []

    def build_session_manager(*, manifest, secret):
        manager = SimpleNamespace(manifest=manifest, secret=secret)
        built.append(manager)
        return manager

    rpc_server = _prepare_authenticated_rpc_start(
        monkeypatch, session_manager=build_session_manager
    )
    monkeypatch.setattr(rpc_server, "load_profile_secret", lambda _path: b"x" * 32)

    result = rpc_server.start_rpc_server()

    assert result == "RPC Server started at 127.0.0.1:19875."
    assert rpc_server.rpc_session_manager is built[0]
    assert built[0].manifest.protocol_version == 2


def test_v2_init_failure_is_visible_in_observe_mode(monkeypatch, caplog):
    rpc_server = _prepare_authenticated_rpc_start(
        monkeypatch,
        session_manager=lambda **_kwargs: pytest.fail("SessionManager must not be reached"),
    )
    monkeypatch.setattr(
        rpc_server,
        "load_profile_secret",
        lambda _path: (_ for _ in ()).throw(
            RuntimeError("trusted boot identity is unavailable")
        ),
    )

    result = rpc_server.start_rpc_server()

    assert "WARNING: authenticated RPC protocol v2 is unavailable" in result
    assert "trusted boot identity is unavailable" in result
    assert "trusted boot identity is unavailable" in caplog.text
    assert "profile_instance_id" in result
    info = rpc_server._addon_runtime.collaboration_bridge.get_instance_info()
    assert "trusted boot identity is unavailable" not in repr(info)
    assert info["rpc_v2_setup_diagnostic"] in result
    assert rpc_server.rpc_session_manager is None


@pytest.mark.skipif(os.name == "nt", reason="POSIX group permissions required")
def test_group_readable_profile_secret_reports_safe_code(monkeypatch, tmp_path, caplog):
    from addon.FreeCADMCP._shared.protocol.profile_secret import load_profile_secret

    rpc_server = _prepare_authenticated_rpc_start(
        monkeypatch, session_manager=lambda **_kwargs: pytest.fail("unexpected session")
    )
    secret_path = tmp_path / "private-profile.secret"
    secret = "synthetic-secret-sentinel-1234567890"
    secret_path.write_text(secret, encoding="utf-8")
    secret_path.chmod(0o640)
    previous_settings = rpc_server.load_settings
    monkeypatch.setattr(rpc_server, "load_profile_secret", load_profile_secret)
    monkeypatch.setattr(rpc_server, "load_settings", lambda: {
        **previous_settings(), "auth_secret_file": str(secret_path),
    })

    result = rpc_server.start_rpc_server()
    info = rpc_server._addon_runtime.collaboration_bridge.get_instance_info()
    diagnostic = info["rpc_v2_setup_diagnostic"]
    assert "INSECURE_PROFILE_SECRET" in result
    assert "INSECURE_PROFILE_SECRET" in diagnostic
    assert "owner" in result
    assert "INSECURE_PROFILE_SECRET" in caplog.text
    assert str(secret_path) not in result + repr(info) + caplog.text
    assert secret not in result + repr(info) + caplog.text
    assert rpc_server.rpc_session_manager is None


def test_v2_public_diagnostic_never_exposes_arbitrary_exception(monkeypatch):
    rpc_server = _prepare_authenticated_rpc_start(
        monkeypatch, session_manager=lambda **_kwargs: pytest.fail("unexpected session")
    )
    sentinel = "synthetic-secret-sentinel"
    monkeypatch.setattr(rpc_server, "_redact_rpc_diagnostic", lambda exc: str(exc).replace(sentinel, "<redacted>"))
    monkeypatch.setattr(
        rpc_server, "load_profile_secret",
        lambda _path: (_ for _ in ()).throw(RuntimeError(f"failure {sentinel}")),
    )
    result = rpc_server.start_rpc_server()
    info = rpc_server._addon_runtime.collaboration_bridge.get_instance_info()
    assert "failure <redacted>" in result
    assert sentinel not in result + repr(info)
    assert "failure" not in info["rpc_v2_setup_diagnostic"].lower()


def _install_test_addon_runtime(monkeypatch, rpc_server, server, dispatcher):
    from addon.FreeCADMCP.runtime import AddonRuntime

    runtime = AddonRuntime(
        listener=server,
        dispatcher=dispatcher,
        owned_resources=(
            (dispatcher, dispatcher.deleteLater),
            (server, server.server_close),
        ),
    )
    monkeypatch.setattr(rpc_server, "_addon_runtime", runtime)
    monkeypatch.setattr(rpc_server, "_runtime_shutdown_claim", None)
    return runtime


def test_rpc_stop_disposes_native_gateway_runtime(monkeypatch):

    from addon.FreeCADMCP.rpc_server import rpc_server

    class _Server:
        def begin_shutdown(self):
            pass

        def shutdown(self):
            pass

        def server_close(self):
            pass

    class _Dispatcher:
        def stop_accepting(self):
            pass

        def deleteLater(self):
            pass

    runtime = _install_test_addon_runtime(
        monkeypatch, rpc_server, _Server(), _Dispatcher()
    )

    assert "stopped" in rpc_server.stop_rpc_server().lower()
    assert runtime.disposed is True
    assert rpc_server.runtime_running() is False


def test_rpc_root_has_no_legacy_document_authority_runtime():
    from addon.FreeCADMCP.rpc_server import rpc_server

    for retired_name in (
        "document_identity_service",
        "document_lease_service",
        "document_lease_runtime_mode",
        "initialize_document_lease_runtime",
        "lease_watchdog_thread",
        "save_service",
        "shutdown_document_lease_runtime",
    ):
        assert not hasattr(rpc_server, retired_name)


def test_boot_identity_non_empty():
    from addon.FreeCADMCP.rpc_server import rpc_server

    assert rpc_server._boot_identity().startswith("host-")


@pytest.mark.parametrize(
    ("command_name", "setting_key"),
    [
        ("ToggleAutoStartCommand", "auto_start_rpc"),
        ("ToggleRemoteConnectionsCommand", "remote_enabled"),
    ],
)
@pytest.mark.parametrize("enabled", [None, False, True], ids=["default", "off", "on"])
def test_toggle_resources_reflect_saved_settings(
    tmp_path, monkeypatch, command_name, setting_key, enabled
):
    from addon.FreeCADMCP.rpc_server import commands

    settings, _console = _load_settings(tmp_path, monkeypatch)
    if enabled is not None:
        _write(tmp_path, {setting_key: enabled})
    dependencies = commands.CommandDependencies(
        freecad=commands.FreeCAD,
        load_settings=settings.load_settings,
        save_settings=settings.save_settings,
        start_rpc_server=lambda: "",
        stop_rpc_server=lambda: "",
        runtime_running=lambda: False,
    )

    resources = getattr(commands, command_name)(dependencies).GetResources()

    assert resources["Checkable"] is (enabled is True)


@pytest.mark.parametrize(
    "command_name", ["ToggleAutoStartCommand", "ToggleRemoteConnectionsCommand"]
)
def test_toggle_resources_default_off_when_settings_unreadable(command_name):
    from addon.FreeCADMCP.rpc_server import commands

    def unreadable_settings():
        raise OSError("settings unavailable")

    dependencies = commands.CommandDependencies(
        freecad=commands.FreeCAD,
        load_settings=unreadable_settings,
        save_settings=lambda _settings: None,
        start_rpc_server=lambda: "",
        stop_rpc_server=lambda: "",
        runtime_running=lambda: False,
    )

    resources = getattr(commands, command_name)(dependencies).GetResources()

    assert resources["Checkable"] is False


def test_remote_gui_toggle_refuses_plain_transport_in_enforce_mode(monkeypatch):
    from addon.FreeCADMCP.rpc_server import commands

    policy = {
        "document_lease_mode": "enforce",
        "remote_enabled": False,
        "rpc_bind_host": "127.0.0.1",
        "allow_authenticated_remote_without_transport_security": False,
    }
    saved = []
    warnings = []
    monkeypatch.setattr(commands, "load_settings", lambda: dict(policy))
    monkeypatch.setattr(commands, "save_settings", lambda value: saved.append(value))
    monkeypatch.setattr(
        commands.FreeCAD.Console,
        "PrintWarning",
        lambda message: warnings.append(message),
    )

    dependencies = commands.CommandDependencies(
        freecad=commands.FreeCAD,
        load_settings=commands.load_settings,
        save_settings=commands.save_settings,
        start_rpc_server=lambda: "",
        stop_rpc_server=lambda: "",
        runtime_running=lambda: False,
    )
    commands.ToggleRemoteConnectionsCommand(dependencies).Activated(True)

    assert saved == []
    assert warnings and "HMAC does not encrypt" in warnings[0]


def test_remote_gui_toggle_preserves_legacy_observe_behavior(monkeypatch):
    from addon.FreeCADMCP.rpc_server import commands

    policy = {
        "document_lease_mode": "observe",
        "remote_enabled": False,
        "rpc_bind_host": "127.0.0.1",
        "allowed_ips": "127.0.0.1",
        "allow_authenticated_remote_without_transport_security": False,
    }
    saved = []
    monkeypatch.setattr(commands, "load_settings", lambda: dict(policy))
    monkeypatch.setattr(commands, "save_settings", lambda value: saved.append(value))

    dependencies = commands.CommandDependencies(
        freecad=commands.FreeCAD,
        load_settings=commands.load_settings,
        save_settings=commands.save_settings,
        start_rpc_server=lambda: "",
        stop_rpc_server=lambda: "",
        runtime_running=lambda: False,
    )
    commands.ToggleRemoteConnectionsCommand(dependencies).Activated(True)

    assert saved[0]["remote_enabled"] is True
    assert saved[0]["rpc_bind_host"] == "0.0.0.0"


def test_missing_v2_settings_use_fixed_public_diagnostics():
    from addon.FreeCADMCP.rpc_server.server_lifecycle_ops.v2_session import (
        initialize_rpc_v2_session,
    )

    for profile, secret_file, missing in (
        ("", "", ("profile_instance_id", "auth_secret_file")),
        ("", "synthetic-secret-path", ("profile_instance_id",)),
        ("synthetic-profile", "", ("auth_secret_file",)),
    ):
        runtime = SimpleNamespace()
        message = initialize_rpc_v2_session(
            runtime, profile_id=profile, auth_secret_file=secret_file,
            authentication_mode="observe", actual_host="127.0.0.1", actual_port=1,
        )
        assert all(name in message for name in missing)
        assert "scripts/setup_isolated_profile.py" in message
        assert "doc/isolated-instance.md" in message
        assert "synthetic-secret-path" not in message
        assert "synthetic-profile" not in message
        assert runtime.rpc_session_manager is None


@pytest.mark.parametrize("mode", ["observe", "enforce"])
def test_v2_local_startup_reports_redacted_cause_but_public_code_is_allowlisted(
    monkeypatch, caplog, mode
):
    from addon.FreeCADMCP._shared.protocol.protocol_error import ProtocolError
    from addon.FreeCADMCP._shared.protocol.public_error import RPC_V2_UNAVAILABLE
    from addon.FreeCADMCP.rpc_server.server_lifecycle_ops import v2_session

    secret = "synthetic-secret-sentinel"
    secret_path = "/private/profile-secret-path"
    rpc = SimpleNamespace(
        load_profile_secret=lambda _path: (_ for _ in ()).throw(
            ProtocolError("UNTRUSTED_" + secret, f"setup failure {secret} at {secret_path}")
        ),
        _redact_rpc_diagnostic=lambda exc: str(exc).replace(secret, "<redacted>"),
    )
    stopped = []
    monkeypatch.setattr(v2_session, "abort_rpc_start", lambda *_args, **_kwargs: stopped.append(True))
    result = v2_session.initialize_rpc_v2_session(
        rpc, profile_id="profile", auth_secret_file=secret_path,
        authentication_mode=mode, actual_host="127.0.0.1", actual_port=1,
    )
    assert "setup failure <redacted>" in result
    assert "setup failure <redacted>" in caplog.text
    assert secret not in result + caplog.text + rpc.rpc_v2_setup_diagnostic
    assert secret_path not in result + caplog.text + rpc.rpc_v2_setup_diagnostic
    assert rpc.rpc_v2_setup_diagnostic == RPC_V2_UNAVAILABLE
    assert bool(stopped) == (mode == "enforce")


def test_v2_loaded_secret_is_redacted_from_local_and_public_failures(caplog):
    from addon.FreeCADMCP.rpc_server.server_lifecycle_ops.v2_session import (
        initialize_rpc_v2_session,
    )

    secret = b"synthetic-secret-sentinel" * 100
    path = "/private/profile-secret-path"
    rpc = SimpleNamespace(
        load_profile_secret=lambda _path: secret,
        _freecad_version_parts=lambda: (_ for _ in ()).throw(
            RuntimeError(f"initialization failed for {secret.decode()} at {path}")
        ),
        _redact_rpc_diagnostic=lambda cause: str(cause)[:2048],
    )
    result = initialize_rpc_v2_session(
        rpc, profile_id="profile", auth_secret_file=path,
        authentication_mode="observe", actual_host="127.0.0.1", actual_port=1,
    )
    assert "initialization failed" in result and "<redacted>" in result
    assert "synthetic-secret-sentinel" not in result + caplog.text + rpc.rpc_v2_setup_diagnostic
    assert path not in result + caplog.text + rpc.rpc_v2_setup_diagnostic
    assert "initialization failed" not in rpc.rpc_v2_setup_diagnostic
