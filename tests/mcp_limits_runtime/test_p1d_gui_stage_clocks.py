"""Phase 1d GUI stage-clock instrumentation contracts (Docker-runnable fakes)."""

from __future__ import annotations

import threading
from typing import Any

import pytest

from addon.FreeCADMCP.dispatch import gui_stage_clock
from addon.FreeCADMCP.dispatch.gui_core import GuiDispatchCore
from addon.FreeCADMCP.dispatch.gui_errors import (
    GuiBusyAfterTimeout,
    GuiDispatchTimeout,
)

pytestmark = pytest.mark.unit

_GUI_RPC_TIMEOUT_S = 30
_EPSILON_MS = 5.0
_MS_STAGE_FIELDS = (
    "queue_wait_ms",
    "defer_wait_ms",
    "admission_ms",
    "mutation_callback_ms",
    "native_commit_ms",
    "postcondition_ms",
    "presentation_ms",
    "response_total_ms",
    "screenshot_ms",
)
_REQUIRED_STAGE_FIELDS = _MS_STAGE_FIELDS + (
    "timeout_stage",
    "mutation_started",
    "completion_uncertain",
    "error_code",
)


class _FakeClock:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._now = 0.0

    def monotonic(self) -> float:
        with self._lock:
            return self._now

    def advance_ms(self, amount_ms: float) -> None:
        with self._lock:
            self._now += amount_ms / 1000.0

    def attach(self, stage_clock: Any) -> None:
        now = self.monotonic()
        stage_clock.submitted_at = now
        stage_clock.queued_at = now


class _Harness:
    def __init__(self) -> None:
        self.owner = threading.get_ident()
        self.events: list[dict[str, Any]] = []
        self.busy = False
        self._telemetry = threading.Condition()

    def is_gui_thread(self) -> bool:
        return threading.get_ident() == self.owner

    def drain_as_owner(self, core: GuiDispatchCore) -> None:
        self.owner = threading.get_ident()
        core.drain_one()

    def wake(self) -> None:
        return None

    def schedule(self, _delay_ms: int, callback) -> None:
        callback()

    def emit(self, _source: str, event: str, **fields: Any) -> None:
        with self._telemetry:
            self.events.append({"event": event, **fields})
            self._telemetry.notify_all()

    def wait_for_event(self, event_name: str) -> dict[str, Any]:
        with self._telemetry:
            self._telemetry.wait_for(
                lambda: any(
                    entry.get("event") == event_name for entry in self.events
                ),
                timeout=30.0,
            )
            for entry in self.events:
                if entry.get("event") == event_name:
                    return entry
        raise AssertionError(
            f"timed out waiting for {event_name!r}; saw "
            f"{[e.get('event') for e in self.events]}"
        )

    def core(self) -> GuiDispatchCore:
        return GuiDispatchCore(
            is_gui_thread=self.is_gui_thread,
            wake_gui=self.wake,
            schedule_wake=self.schedule,
            gui_busy=lambda: self.busy,
            emit_telemetry=self.emit,
        )


def _track_queue(core: GuiDispatchCore) -> threading.Event:
    queued = threading.Event()
    original = core._enqueue

    def enqueue(request):
        wake = original(request)
        queued.set()
        return wake

    core._enqueue = enqueue
    return queued


def _join(thread: threading.Thread) -> None:
    thread.join(timeout=30.0)
    assert not thread.is_alive()


def _stop_and_join(core: GuiDispatchCore, *threads: threading.Thread) -> None:
    if any(thread.is_alive() for thread in threads):
        core.stop_accepting()
    for thread in threads:
        _join(thread)


def _terminal_event(harness: _Harness) -> dict[str, Any]:
    for entry in reversed(harness.events):
        if entry["event"] in {
            "gui_execution_completed",
            "gui_execution_timeout",
            "gui_execution_late_completed",
        }:
            return entry
    raise AssertionError(f"no terminal telemetry event in {harness.events}")


def _stage_payload(entry: dict[str, Any]) -> dict[str, Any]:
    payload = dict(entry.get("payload") or {})
    response_total = payload.get("response_total_ms")
    assert entry.get("duration_ms") == response_total, (
        "duration_ms must equal response_total_ms on terminal telemetry"
    )
    for field in _REQUIRED_STAGE_FIELDS:
        assert field in payload, f"missing stage field {field} in {payload}"
    return payload


def _ms(value: object) -> float:
    return 0.0 if value is None else float(value)


def test_baseline_terminal_telemetry_exposes_stage_fields_and_duration() -> None:
    harness = _Harness()
    core = harness.core()
    assert core.submit(lambda: "ok", 1.0) == "ok"
    _stage_payload(_terminal_event(harness))


def test_nested_native_commit_topology_matches_response_total(monkeypatch) -> None:
    harness = _Harness()
    core = harness.core()
    clock = _FakeClock()
    monkeypatch.setattr(gui_stage_clock, "time", clock)
    queued = threading.Event()
    original_enqueue = core._enqueue

    def enqueue(request):
        clock.attach(request.stage_clock)
        wake = original_enqueue(request)
        queued.set()
        return wake

    core._enqueue = enqueue

    def task() -> str:
        from addon.FreeCADMCP.dispatch.gui_stage_clock import current_stage_clock

        active = current_stage_clock()
        assert active is not None
        active.begin_admission()
        clock.advance_ms(20.0)
        active.end_admission()
        active.begin_native_commit()
        clock.advance_ms(10.0)
        active.begin_mutation_callback()
        clock.advance_ms(30.0)
        active.end_mutation_callback()
        clock.advance_ms(10.0)
        active.begin_postcondition()
        clock.advance_ms(20.0)
        active.end_postcondition()
        active.end_native_commit()
        return "done"

    thread = threading.Thread(target=lambda: core.submit(task, 2.0))
    drainer = threading.Thread(target=lambda: harness.drain_as_owner(core))
    threads: list[threading.Thread] = []
    try:
        thread.start()
        threads.append(thread)
        assert queued.wait(30.0)
        drainer.start()
        threads.append(drainer)
        _join(drainer)
        _join(thread)
    finally:
        _stop_and_join(core, *threads)
        core._enqueue = original_enqueue
    entry = _terminal_event(harness)
    payload = _stage_payload(entry)
    pre_commit = (
        _ms(payload["queue_wait_ms"])
        + _ms(payload["defer_wait_ms"])
        + _ms(payload["admission_ms"])
    )
    nested = _ms(payload["mutation_callback_ms"]) + _ms(payload["postcondition_ms"])
    native_commit = _ms(payload["native_commit_ms"])
    response_total = _ms(payload["response_total_ms"])
    assert nested <= native_commit + _EPSILON_MS
    assert pre_commit + native_commit <= response_total + _EPSILON_MS
    assert entry["duration_ms"] == response_total


def test_timeout_during_open_native_commit_closes_native_commit_ms(
    monkeypatch,
) -> None:
    harness = _Harness()
    core = harness.core()
    clock = _FakeClock()
    monkeypatch.setattr(gui_stage_clock, "time", clock)
    hold = threading.Event()
    started = threading.Event()
    queued = threading.Event()
    slow_errors: list[BaseException] = []
    request_timeout_s = 0.05
    original_enqueue = core._enqueue

    def enqueue_before_timeout_wait(request):
        # Exclude queue scheduling from this running-timeout test. The real
        # short completion wait starts only once the GUI callable is running.
        request.deadline_at = None
        clock.attach(request.stage_clock)
        should_wake = original_enqueue(request)
        queued.set()
        assert started.wait(30.0)
        return should_wake

    core._enqueue = enqueue_before_timeout_wait

    def slow_task() -> None:
        from addon.FreeCADMCP.dispatch.gui_stage_clock import current_stage_clock

        active = current_stage_clock()
        assert active is not None
        active.begin_admission()
        active.end_admission()
        active.begin_native_commit()
        clock.advance_ms(50.0)
        started.set()
        hold.wait(timeout=30.0)
        active.end_native_commit()

    def slow_runner() -> None:
        try:
            core.submit(slow_task, request_timeout_s)
        except BaseException as exc:
            slow_errors.append(exc)

    slow_thread = threading.Thread(target=slow_runner)
    drainer = threading.Thread(target=lambda: harness.drain_as_owner(core))
    threads: list[threading.Thread] = []
    try:
        slow_thread.start()
        threads.append(slow_thread)
        assert queued.wait(30.0)
        drainer.start()
        threads.append(drainer)
        timeout_entry = harness.wait_for_event("gui_execution_timeout")
        _join(slow_thread)
        assert len(slow_errors) == 1
        assert isinstance(slow_errors[0], GuiDispatchTimeout)
        payload = dict(timeout_entry.get("payload") or {})
        response_total = payload.get("response_total_ms")
        assert timeout_entry.get("duration_ms") == response_total
        assert payload["timeout_stage"] == "during_execution"
        assert payload["completion_uncertain"] is True
        assert payload["mutation_started"] is False
        assert payload["native_commit_ms"] is not None
        assert _ms(payload["native_commit_ms"]) > 0.0
        hold.set()
        _join(drainer)
    finally:
        hold.set()
        started.set()
        _stop_and_join(core, *threads)
        core._enqueue = original_enqueue


def test_injected_31s_native_commit_maps_timed_out_uncertain() -> None:
    harness = _Harness()
    core = harness.core()
    hold = threading.Event()
    started = threading.Event()
    queued = threading.Event()
    slow_errors: list[BaseException] = []
    request_timeout_s = 0.05
    original_enqueue = core._enqueue

    def enqueue_before_timeout_wait(request):
        # Exclude queue scheduling from this running-timeout test. The real
        # short completion wait starts only once the GUI callable is running.
        request.deadline_at = None
        should_wake = original_enqueue(request)
        queued.set()
        assert started.wait(30.0)
        return should_wake

    core._enqueue = enqueue_before_timeout_wait

    def slow_task() -> None:
        started.set()
        hold.wait(timeout=30.0)

    def slow_runner() -> None:
        try:
            core.submit(slow_task, request_timeout_s)
        except BaseException as exc:
            slow_errors.append(exc)

    slow_thread = threading.Thread(target=slow_runner)
    drainer = threading.Thread(target=lambda: harness.drain_as_owner(core))
    threads: list[threading.Thread] = []
    try:
        slow_thread.start()
        threads.append(slow_thread)
        assert queued.wait(30.0)
        drainer.start()
        threads.append(drainer)
        assert started.wait(30.0)
        _join(slow_thread)
        hold.set()
        _join(drainer)
    finally:
        hold.set()
        started.set()
        _stop_and_join(core, *threads)
        core._enqueue = original_enqueue
    assert len(slow_errors) == 1
    exc = slow_errors[0]
    assert isinstance(exc, GuiDispatchTimeout)
    assert exc.error_code == "GUI_TIMEOUT_DURING_EXECUTION"
    assert exc.completion_uncertain is True
    assert _GUI_RPC_TIMEOUT_S == 30
    payload = _stage_payload(_terminal_event(harness))
    assert payload["completion_uncertain"] is True
    assert payload["timeout_stage"] == "during_execution"


def test_short_timeout_before_execution_when_never_started() -> None:
    harness = _Harness()
    core = harness.core()
    errors: list[BaseException] = []

    def runner() -> None:
        try:
            core.submit(lambda: "late", 0.3)
        except BaseException as exc:
            errors.append(exc)

    queued = _track_queue(core)
    thread = threading.Thread(target=runner)
    thread.start()
    try:
        assert queued.wait(30.0)
        _join(thread)
    finally:
        _stop_and_join(core, thread)
    assert len(errors) == 1
    exc = errors[0]
    assert isinstance(exc, GuiDispatchTimeout)
    assert exc.error_code == "GUI_TIMEOUT_BEFORE_EXECUTION"
    assert exc.execution_started is False
    payload = _stage_payload(_terminal_event(harness))
    assert payload["timeout_stage"] == "before_execution"
    assert payload["mutation_started"] is False


def test_outstanding_two_second_request_records_queue_wait(monkeypatch) -> None:
    harness = _Harness()
    core = harness.core()
    clock = _FakeClock()
    monkeypatch.setattr(gui_stage_clock, "time", clock)
    gate = threading.Event()
    first_started = threading.Event()
    first_queued = threading.Event()
    second_queued = threading.Event()

    def first() -> str:
        first_started.set()
        gate.wait(timeout=30.0)
        return "first"

    def second() -> str:
        return "second"

    original_enqueue = core._enqueue

    def enqueue(request):
        clock.attach(request.stage_clock)
        wake = original_enqueue(request)
        if request.callable is first:
            first_queued.set()
        else:
            second_queued.set()
        return wake

    core._enqueue = enqueue

    first_thread = threading.Thread(target=lambda: core.submit(first, 5.0))
    second_thread = threading.Thread(target=lambda: core.submit(second, 5.0))
    drainer = threading.Thread(target=lambda: harness.drain_as_owner(core))
    second_drainer = threading.Thread(target=lambda: harness.drain_as_owner(core))
    threads: list[threading.Thread] = []
    try:
        first_thread.start()
        threads.append(first_thread)
        assert first_queued.wait(30.0)
        drainer.start()
        threads.append(drainer)
        assert first_started.wait(30.0)
        second_thread.start()
        threads.append(second_thread)
        assert second_queued.wait(30.0)
        clock.advance_ms(50.0)
        gate.set()
        _join(first_thread)
        _join(drainer)
        second_drainer.start()
        threads.append(second_drainer)
        _join(second_thread)
        _join(second_drainer)
    finally:
        gate.set()
        _stop_and_join(core, *threads)
        core._enqueue = original_enqueue
    completed = [
        entry
        for entry in harness.events
        if entry["event"] == "gui_execution_completed"
    ]
    assert len(completed) == 2
    completed_payloads = [_stage_payload(entry) for entry in completed]
    second_payload = max(
        completed_payloads,
        key=lambda payload: _ms(payload.get("queue_wait_ms")),
    )
    assert _ms(second_payload.get("queue_wait_ms")) > 0.0


def test_quarantined_second_request_reports_gui_busy_after_timeout() -> None:
    harness = _Harness()
    core = harness.core()
    hold = threading.Event()
    slow_started = threading.Event()
    slow_queued = threading.Event()
    slow_errors: list[BaseException] = []
    errors: list[BaseException] = []

    inflight_id = "11111111-2222-4333-8444-555555555555"

    def slow() -> None:
        slow_started.set()
        hold.wait(timeout=30.0)

    original_enqueue = core._enqueue

    def enqueue_before_timeout_wait(request):
        if request.request_id != inflight_id:
            return original_enqueue(request)
        # Exclude queue scheduling from this running-timeout test. The real
        # short completion wait starts only once the GUI callable is running.
        request.deadline_at = None
        should_wake = original_enqueue(request)
        slow_queued.set()
        assert slow_started.wait(30.0)
        return should_wake

    core._enqueue = enqueue_before_timeout_wait

    def slow_runner() -> None:
        try:
            core.submit(
                slow,
                0.2,
                request_id=inflight_id,
                method="linear_pattern_feature",
            )
        except BaseException as exc:
            slow_errors.append(exc)

    def blocked() -> None:
        try:
            core.submit(lambda: "never", 1.0)
        except BaseException as exc:
            errors.append(exc)

    slow_thread = threading.Thread(target=slow_runner)
    drainer = threading.Thread(target=lambda: harness.drain_as_owner(core))
    blocked_thread = threading.Thread(target=blocked)
    threads: list[threading.Thread] = []
    try:
        slow_thread.start()
        threads.append(slow_thread)
        assert slow_queued.wait(30.0)
        drainer.start()
        threads.append(drainer)
        assert slow_started.wait(30.0)
        _join(slow_thread)
        assert len(slow_errors) == 1
        assert isinstance(slow_errors[0], GuiDispatchTimeout)
        assert slow_errors[0].error_code == "GUI_TIMEOUT_DURING_EXECUTION"
        blocked_thread.start()
        threads.append(blocked_thread)
        _join(blocked_thread)
        hold.set()
        _join(drainer)
    finally:
        hold.set()
        slow_started.set()
        _stop_and_join(core, *threads)
        core._enqueue = original_enqueue
    assert len(errors) == 1
    assert isinstance(errors[0], GuiBusyAfterTimeout)
    assert errors[0].error_code == "GUI_BUSY_AFTER_TIMEOUT"
    assert errors[0].request_id == inflight_id
    assert f"request_id={inflight_id}" in str(errors[0])
    assert "method=linear_pattern_feature" in str(errors[0])
    assert "get_request_status" in str(errors[0])
    queued = [
        entry
        for entry in harness.events
        if entry["event"] == "gui_execution_queued"
    ]
    assert len(queued) >= 2
    blocked_queued = queued[-1]
    blocked_payload = blocked_queued.get("payload") or {}
    assert blocked_payload.get("outstanding_at_submit") == 1
