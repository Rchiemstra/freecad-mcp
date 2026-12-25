"""Shared pieces of the live FreeCAD GUI + MCP tests (see conftest.py)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tests.live_gui._hang import PROBE_TIMEOUT_SECONDS, is_rpc_deadline

MCP_ROOT = Path(__file__).resolve().parents[2]
CALL_TIMEOUT = 180.0
_PROBLEM = re.compile(
    r"warn|wrn|error|err:|exception|traceback|segmentation|abort|qobject::|qwidget::"
    r"|qpainter::|coin |would ?block|fatal|critical",
    re.IGNORECASE,
)
_ALWAYS_ALLOWED = (re.compile(r"SplashWarningColor"),)


@dataclass
class ToolResult:
    tool: str
    is_error: bool
    text: str
    payload: dict[str, Any] | None

    @property
    def ok(self) -> bool:
        return not self.is_error and (
            self.payload is None or self.payload.get("success") is not False
        )


def _deadline_blob(result: ToolResult) -> str:
    parts = [result.text]
    payload = result.payload or {}
    for key in ("error", "message"):
        value = payload.get(key)
        if isinstance(value, str):
            parts.append(value)
    return "\n".join(parts)


def _payload(text: str) -> dict[str, Any] | None:
    try:
        value = json.loads(text)
    except ValueError:
        return None
    if isinstance(value, dict) and isinstance(value.get("message"), str):
        try:
            inner = json.loads(value["message"])
        except ValueError:
            inner = None
        if isinstance(inner, dict):
            return inner
    return value if isinstance(value, dict) else None


class McpClient:
    """One MCP stdio session kept open on a private event loop thread."""

    def __init__(self, manifest: Path, workdir: Path) -> None:
        from mcp import StdioServerParameters

        self.gui_request_timed_out = False
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(
            [str(MCP_ROOT / "src"), *filter(None, [env.get("PYTHONPATH")])]
        )
        self._params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "freecad_mcp.server", "--instance-manifest", str(manifest)],
            cwd=str(workdir),
            env=env,
        )
        self._errlog = open(workdir / "mcp_server.log", "a", encoding="utf-8")
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._thread.start()
        self._stop: asyncio.Event | None = None
        self._holder: asyncio.Future[None] | None = None
        self._session = self._run(self._open(), timeout=120.0)

    def _run(self, coroutine, timeout: float = CALL_TIMEOUT):
        return asyncio.run_coroutine_threadsafe(coroutine, self._loop).result(timeout)

    async def _open(self):
        from mcp import ClientSession
        from mcp.client.stdio import stdio_client

        ready: asyncio.Future = self._loop.create_future()
        self._stop = asyncio.Event()

        async def hold() -> None:
            try:
                async with stdio_client(self._params, errlog=self._errlog) as streams:
                    async with ClientSession(*streams) as session:
                        await session.initialize()
                        ready.set_result(session)
                        await self._stop.wait()
            except BaseException as exc:
                if not ready.done():
                    ready.set_exception(exc)
                raise

        self._holder = asyncio.ensure_future(hold())
        return await ready

    async def _call(self, tool: str, args: dict[str, Any]) -> ToolResult:
        result = await self._session.call_tool(tool, args)
        text = " ".join(getattr(item, "text", "") for item in result.content).strip()
        payload = _payload(text)
        structured = getattr(result, "structuredContent", None)
        if payload is None and isinstance(structured, dict):
            # Summary-text tools carry their data in the envelope.
            data = structured.get("data")
            payload = data if isinstance(data, dict) else structured
        return ToolResult(tool, bool(result.isError), text, payload)

    def call(self, tool: str, **args: Any) -> ToolResult:
        self._refuse_if_hung()
        try:
            result = self._run(self._call(tool, args))
        except TimeoutError as exc:
            self.gui_request_timed_out = True
            self._notify_deadline(exc, str(exc))
            raise
        self._observe_timeout(result)
        self._notify_deadline(None, _deadline_blob(result))
        if tool == "preview_attachment" and _preapply_preview_conflict(result):
            logging.getLogger(__name__).warning(
                "preview_attachment: retrying once after pre-apply Conflict: %s", result.text,
            )
            # Native Conflict rejects before apply. Never retry a second
            # rejection, an uncertain outcome, or any other tool/error.
            try:
                result = self._run(self._call(tool, args))
            except TimeoutError as exc:
                self.gui_request_timed_out = True
                self._notify_deadline(exc, str(exc))
                raise
            self._observe_timeout(result)
            self._notify_deadline(None, _deadline_blob(result))
        return result

    def probe_liveness(self, timeout: float = PROBE_TIMEOUT_SECONDS) -> bool:
        """True when a short GUI request gets any answer that is not itself a deadline."""
        future = asyncio.run_coroutine_threadsafe(self._call("list_documents", {}), self._loop)
        try:
            result = future.result(timeout)
        except TimeoutError:
            future.cancel()
            return False
        except Exception:  # noqa: BLE001
            return False
        return not is_rpc_deadline(None, _deadline_blob(result))

    def _refuse_if_hung(self) -> None:
        if getattr(self, "freecad_hung", False):
            from tests.live_gui._hang import FreeCadHung

            raise FreeCadHung("FreeCAD stopped answering")

    def _notify_deadline(self, exc: BaseException | None, text: str | None) -> None:
        if not is_rpc_deadline(exc, text):
            return
        observer = getattr(self, "observe_deadline", None)
        if observer is not None:
            observer(exc, text)

    def _observe_timeout(self, result: ToolResult) -> None:
        if not result.ok and (
            ("Timed out after" in result.text and "waiting for FreeCAD GUI response" in result.text)
            or "FreeCAD GUI is still executing a request that timed out" in result.text
        ):
            self.gui_request_timed_out = True

    def parallel(self, calls: Iterable[tuple[str, dict[str, Any]]]) -> list[ToolResult]:
        async def gather():
            return await asyncio.gather(*(self._call(tool, args) for tool, args in calls))

        self._refuse_if_hung()
        try:
            results = self._run(gather())
        except TimeoutError as exc:
            self.gui_request_timed_out = True
            self._notify_deadline(exc, str(exc))
            raise
        for result in results:
            self._observe_timeout(result)
            self._notify_deadline(None, _deadline_blob(result))
        return results

    def close(self) -> None:
        if self._stop is not None:
            self._loop.call_soon_threadsafe(self._stop.set)
        if self._holder is not None:
            try:
                self._run(asyncio.wait_for(asyncio.shield(self._holder), 30.0), timeout=40.0)
            except Exception:
                pass
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(10)
        self._errlog.close()


class GuiLog:
    """FreeCAD output since the start of the current test."""

    def __init__(self, paths: list[Path]) -> None:
        self._paths = paths
        self.reset()

    def reset(self) -> None:
        """Only report output produced after this call."""
        self._offsets = {path: self._size(path) for path in self._paths}

    @staticmethod
    def _size(path: Path) -> int:
        return path.stat().st_size if path.exists() else 0

    def problems(self, allowed: Iterable[str] = ()) -> list[str]:
        patterns = [*_ALWAYS_ALLOWED, *(re.compile(pattern) for pattern in allowed)]
        lines = []
        for path in self._paths:
            if not path.exists():
                continue
            with path.open(encoding="utf-8", errors="replace") as stream:
                stream.seek(self._offsets[path])
                # The run folder has a random name, which may contain a word like "wrn".
                run_folder = str(path.parent.parent)
                lines.extend((line, run_folder) for line in stream.read().splitlines())
        return [
            line
            for line, run_folder in lines
            if _PROBLEM.search(line.replace(run_folder, ""))
            and not any(p.search(line) for p in patterns)
        ]


def assert_ok(result: ToolResult) -> ToolResult:
    assert result.ok, f"{result.tool} failed: {result.text[:600]}"
    return result


def _preapply_preview_conflict(result: ToolResult) -> bool:
    payload = result.payload or {}
    return (
        not result.ok
        and payload.get("contract_version") == 1
        and payload.get("success") is False
        and payload.get("ok") is False
        and payload.get("outcome") == "rejected"
        and payload.get("committed") is False
        and payload.get("retry_safe") is True
        and payload.get("error_code") == "NATIVE_COMPATIBILITY_MUTATION_REJECTED"
        and payload.get("native_status") == "Conflict"
        and payload.get("native_message") == "one or more semantic revisions changed before commit"
    )


def document_names(mcp: McpClient) -> list[str]:
    result = assert_ok(mcp.call("list_documents"))
    names = json.loads(result.text)
    assert isinstance(names, list) and all(isinstance(name, str) for name in names), result.text
    return names


def close_documents(mcp: McpClient) -> None:
    """Clean the shared session, including documents created before a failure."""
    failures = []
    for name in document_names(mcp):
        result = mcp.call("close_document", doc_name=name)
        if not result.ok:
            failures.append(f"{name}: {result.text}")
    assert not failures, "Document cleanup failed:\n" + "\n".join(failures)
    assert document_names(mcp) == []


def assert_clean(gui_log: GuiLog, *allowed: str) -> None:
    problems = gui_log.problems(allowed)
    assert not problems, "FreeCAD printed warnings/errors:\n" + "\n".join(problems[:40])
