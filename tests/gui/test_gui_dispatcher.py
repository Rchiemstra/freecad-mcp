"""Unit tests for event-driven, per-request GUI dispatch."""

from __future__ import annotations

import threading
from unittest.mock import MagicMock

import FreeCADGui
import pytest
from PySide import QtCore


if not hasattr(FreeCADGui, "addCommand"):
    FreeCADGui.addCommand = lambda *_args, **_kwargs: None

from addon.FreeCADMCP.rpc_server import gui_dispatcher as gui_dispatcher_module
from addon.FreeCADMCP.rpc_server.gui_dispatcher import (
    GuiBusyAfterTimeout,
    GuiDispatchTimeout,
    GuiDispatcher,
    GuiTaskError,
)


def _app():
    return QtCore.QCoreApplication.instance() or QtCore.QCoreApplication([])


@pytest.fixture(autouse=True)
def _flush_posted_dispatch_wakes(monkeypatch):
    dispatchers = []
    original_init = GuiDispatcher.__init__

    def tracked_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        dispatchers.append(self)

    monkeypatch.setattr(GuiDispatcher, "__init__", tracked_init)
    try:
        yield
    finally:
        for dispatcher in dispatchers:
            threads = getattr(dispatcher, "_test_threads", ())
            if any(thread.is_alive() for thread in threads):
                dispatcher.stop_accepting()
            for thread in threads:
                _join(thread)
        app = QtCore.QCoreApplication.instance()
        if app is not None:
            app.processEvents()
            for dispatcher in dispatchers:
                dispatcher.deleteLater()
            app.processEvents()


class _FakeQApp:
    """Plain stand-in for QApplication.instance() (not a MagicMock).

    MagicMock apps are ignored by the busy guard so stubbed PySide never
    looks permanently busy; busy-path tests must use a real object.
    """

    def __init__(self, *, mouse=None, popup=None, modal=None):
        no_button = getattr(QtCore.Qt, "NoButton", 0)
        self._mouse = mouse if mouse is not None else no_button
        self._popup = popup
        self._modal = modal

    def mouseButtons(self):
        return self._mouse

    def activePopupWidget(self):
        return self._popup

    def activeModalWidget(self):
        return self._modal


def _fake_qapp(*, mouse=None, popup=None, modal=None):
    return _FakeQApp(mouse=mouse, popup=popup, modal=modal)


class _FakeOverlay:
    def __init__(self, *, visible):
        self._visible = visible

    def isVisible(self):
        return self._visible


def _track_queue(dispatcher):
    queued = threading.Event()
    original = dispatcher._core._enqueue

    def enqueue(request):
        wake = original(request)
        queued.set()
        return wake

    dispatcher._core._enqueue = enqueue
    return queued


def _join(thread):
    thread.join(timeout=30.0)
    assert not thread.is_alive()


def _queue_one(dispatcher, value="task"):
    """Submit one request from a worker thread and wait until it is queued."""
    result = []
    queued = _track_queue(dispatcher)
    thread = threading.Thread(
        target=lambda: result.append(dispatcher.submit(lambda: value, None))
    )
    dispatcher._test_threads = [thread]
    thread.start()
    try:
        assert queued.wait(30.0)
    except BaseException:
        dispatcher.stop_accepting()
        _join(thread)
        raise
    return thread, result


def test_gui_thread_self_dispatch_executes_directly_without_deadlock():
    _app()
    dispatcher = GuiDispatcher()
    assert dispatcher.submit(lambda: 42, timeout=0.01) == 42


def test_self_dispatch_and_queued_dispatch_share_exception_semantics():
    _app()
    dispatcher = GuiDispatcher()

    def fail():
        raise ValueError("same failure")

    try:
        dispatcher.submit(fail, timeout=0.01)
    except GuiTaskError as exc:
        direct_error = str(exc)
    else:  # pragma: no cover - assertion aid
        raise AssertionError("direct dispatch did not raise")

    queued_error = []

    def worker():
        try:
            dispatcher.submit(fail, timeout=None)
        except GuiTaskError as exc:
            queued_error.append(str(exc))

    thread, completion = _completion_thread(worker)
    thread.start()
    try:
        completion.wait()
    finally:
        dispatcher.stop_accepting()
        _join(thread)

    assert queued_error == [direct_error]


def test_timed_out_request_cannot_contaminate_the_next_request():
    _app()
    dispatcher = GuiDispatcher()
    outcomes = []
    finished = threading.Event()

    def first():
        try:
            dispatcher.submit(lambda: "late", timeout=0.01)
        except Exception as exc:
            outcomes.append(type(exc).__name__)
        finally:
            finished.set()

    first_thread = threading.Thread(target=first)
    first_thread.start()
    try:
        assert finished.wait(30.0)
    finally:
        if not finished.is_set():
            dispatcher.stop_accepting()
        _join(first_thread)
    assert outcomes == ["GuiDispatchTimeout"]

    queued = _track_queue(dispatcher)
    second_result = []
    second_thread, completion = _completion_thread(
        lambda: second_result.append(dispatcher.submit(lambda: "second", None))
    )
    second_thread.start()
    try:
        assert queued.wait(30.0)
        completion.wait()
    finally:
        dispatcher.stop_accepting()
        _join(second_thread)
    assert second_result == ["second"]
    assert dispatcher.pending_count == 0


class _Completion(QtCore.QObject):
    done = QtCore.Signal()

    def __init__(self):
        super().__init__()
        self.finished = threading.Event()
        self.loop = QtCore.QEventLoop()
        self.done.connect(self.loop.quit, QtCore.Qt.QueuedConnection)

    def signal(self):
        self.finished.set()
        self.done.emit()

    def wait(self):
        if not self.finished.is_set():
            timer = QtCore.QTimer()
            timer.setSingleShot(True)
            timer.timeout.connect(self.loop.quit)
            timer.start(30000)
            self.loop.exec()
            timer.stop()
        assert self.finished.is_set(), "worker did not finish in time"


def _completion_thread(target):
    completion = _Completion()

    def run():
        try:
            target()
        finally:
            completion.signal()

    return threading.Thread(target=run), completion


def test_burst_is_fifo_has_no_duplicate_execution_and_one_unit_per_callback():
    _app()
    dispatcher = GuiDispatcher()
    executed = []
    results = []
    threads = []
    queued = _track_queue(dispatcher)
    try:
        for value in range(3):
            queued.clear()
            thread = threading.Thread(
                target=lambda item=value: results.append(
                    dispatcher.submit(lambda: executed.append(item) or item, None)
                )
            )
            thread.start()
            threads.append(thread)
            assert queued.wait(30.0)
        dispatcher._drain_one()
        assert executed == [0]
        assert dispatcher.pending_count == 2
        dispatcher._drain_one()
        assert executed == [0, 1]
        assert dispatcher.pending_count == 1
        dispatcher._drain_one()
    finally:
        dispatcher.stop_accepting()
        for thread in threads:
            _join(thread)
    assert executed == [0, 1, 2]
    assert sorted(results) == [0, 1, 2]


def test_submission_during_callback_cannot_lose_wakeup():
    _app()
    dispatcher = GuiDispatcher()
    first_started = threading.Event()
    release_first = threading.Event()
    queued = threading.Event()
    second_queued = threading.Event()
    original_enqueue = dispatcher._core._enqueue
    count = 0

    def enqueue(request):
        nonlocal count
        wake = original_enqueue(request)
        count += 1
        if count == 1:
            queued.set()
        else:
            second_queued.set()
            release_first.set()
        return wake

    dispatcher._core._enqueue = enqueue
    results = {}

    def first_task():
        first_started.set()
        assert release_first.wait(30.0)
        return "first"

    def submit_second():
        assert first_started.wait(30.0)
        results["second"] = dispatcher.submit(lambda: "second", None)

    first = threading.Thread(
        target=lambda: results.__setitem__("first", dispatcher.submit(first_task, None))
    )
    second, completion = _completion_thread(submit_second)
    first.start()
    second.start()
    try:
        assert queued.wait(30.0)
        completion.wait()
        assert second_queued.is_set()
    finally:
        release_first.set()
        first_started.set()
        dispatcher.stop_accepting()
        _join(first)
        _join(second)
    assert results == {"first": "first", "second": "second"}


def test_queued_callable_runs_on_dispatcher_thread():
    _app()
    dispatcher = GuiDispatcher()
    identity = []
    thread, completion = _completion_thread(
        lambda: dispatcher.submit(
            lambda: identity.append(
                QtCore.QThread.currentThread() == dispatcher.thread()
            ),
            None,
        )
    )
    thread.start()
    try:
        completion.wait()
    finally:
        dispatcher.stop_accepting()
        _join(thread)
    assert identity == [True]


def test_timeout_before_start_is_skipped_when_callback_arrives_later():
    app = _app()
    dispatcher = GuiDispatcher()
    executed = []
    errors = []
    finished = threading.Event()

    def submit():
        try:
            _capture_error(
                errors,
                lambda: dispatcher.submit(lambda: executed.append(True), 0.01),
            )
        finally:
            finished.set()

    thread = threading.Thread(target=submit)
    thread.start()
    try:
        assert finished.wait(30.0)
        _join(thread)
        app.processEvents()
        assert errors == ["GuiDispatchTimeout"]
        assert executed == []
    finally:
        dispatcher.stop_accepting()
        _join(thread)


def _capture_error(errors, callable_):
    try:
        callable_()
    except Exception as exc:
        errors.append(type(exc).__name__)


def test_timeout_after_start_keeps_late_result_on_original_request(monkeypatch):
    _app()
    dispatcher = GuiDispatcher()
    release = threading.Event()
    queued = threading.Event()
    started = threading.Event()
    errors = []
    late_executed = []
    completed = []

    original_enqueue = dispatcher._core._enqueue

    def enqueue_before_timeout_wait(request):
        # Exclude queue scheduling from this running-timeout test. The real
        # short completion wait starts only once the GUI callable is running.
        request.deadline_at = None
        should_wake = original_enqueue(request)
        queued.set()
        assert started.wait(30.0)
        return should_wake

    monkeypatch.setattr(dispatcher._core, "_enqueue", enqueue_before_timeout_wait)

    def late_task():
        started.set()
        assert release.wait(30.0)
        late_executed.append("late")
        return "late"

    def submit_first():
        try:
            dispatcher.submit(
                late_task, 0.02, request_id="original",
                on_complete=lambda request_id, outcome: completed.append(
                    (request_id, outcome.ok, outcome.value)
                ),
            )
        except GuiDispatchTimeout as exc:
            errors.append(exc)
        finally:
            release.set()

    first = threading.Thread(target=submit_first)
    first.start()
    drained = False
    try:
        assert queued.wait(30.0)
        dispatcher._drain_one()
        drained = True
    finally:
        release.set()
        started.set()
        if not drained:
            dispatcher.stop_accepting()
        _join(first)
    assert len(errors) == 1
    assert errors[0].timeout_stage == "during_execution"
    assert errors[0].execution_started is True
    assert completed == [("original", True, "late")]
    monkeypatch.setattr(dispatcher._core, "_enqueue", original_enqueue)

    second = []
    thread, completion = _completion_thread(
        lambda: second.append(dispatcher.submit(lambda: "second", None))
    )
    thread.start()
    try:
        completion.wait()
    finally:
        dispatcher.stop_accepting()
        _join(thread)
    assert late_executed == ["late"]
    assert second == ["second"]


def test_running_timeout_rejects_new_work_until_original_request_finishes(monkeypatch):
    _app()
    dispatcher = GuiDispatcher()
    queued = threading.Event()
    started = threading.Event()
    release = threading.Event()
    first_finished = threading.Event()
    first_errors = []
    second_errors = []
    second_executed = []

    original_enqueue = dispatcher._core._enqueue

    def enqueue_before_timeout_wait(request):
        if request.request_id != "original":
            return original_enqueue(request)
        # Test an execution timeout, independently of queue scheduling or
        # the time it takes the worker to start. Keep the actual timeout.
        request.deadline_at = None
        should_wake = original_enqueue(request)
        queued.set()
        assert started.wait(30.0)
        return should_wake

    monkeypatch.setattr(dispatcher._core, "_enqueue", enqueue_before_timeout_wait)

    def slow_task():
        started.set()
        assert release.wait(30.0)
        return "late"

    def submit_first():
        try:
            dispatcher.submit(slow_task, 0.02, request_id="original")
        except Exception as exc:
            first_errors.append(exc)
        finally:
            first_finished.set()

    def submit_second():
        try:
            assert first_finished.wait(30.0)
            dispatcher.submit(lambda: second_executed.append(True), 1.0)
        except Exception as exc:
            second_errors.append(exc)
        finally:
            release.set()

    first = threading.Thread(target=submit_first)
    second = threading.Thread(target=submit_second)
    first.start()
    second.start()
    drained = False
    try:
        assert queued.wait(30.0)
        dispatcher._drain_one()
        drained = True
    finally:
        release.set()
        started.set()
        if not drained:
            first_finished.set()
            dispatcher.stop_accepting()
        first.join(timeout=30.0)
        second.join(timeout=30.0)

    assert not first.is_alive()
    assert not second.is_alive()
    assert len(first_errors) == 1
    assert isinstance(first_errors[0], GuiDispatchTimeout)
    assert first_errors[0].timeout_stage == "during_execution"
    assert "execution continues in FreeCAD" in str(first_errors[0])
    assert len(second_errors) == 1
    assert isinstance(second_errors[0], GuiBusyAfterTimeout)
    assert "new GUI work is rejected" in str(second_errors[0])
    assert second_executed == []
    assert dispatcher.submit(lambda: "recovered", 0.01) == "recovered"


def test_drain_defers_while_mouse_button_held(monkeypatch):
    """Regression: GUI work must not run during 3D-view mouse drag."""
    _app()
    dispatcher = GuiDispatcher()
    executed = []
    rescheduled = []

    left = getattr(QtCore.Qt, "LeftButton", 1)
    fake_app = _fake_qapp(mouse=left)
    monkeypatch.setattr(
        gui_dispatcher_module.QtWidgets.QApplication,
        "instance",
        staticmethod(lambda: fake_app),
    )
    monkeypatch.setattr(
        gui_dispatcher_module.QtCore.QTimer,
        "singleShot",
        staticmethod(lambda _ms, slot: rescheduled.append(slot)),
    )

    thread, result = _queue_one(dispatcher, value="should-wait")
    assert dispatcher.pending_count == 1

    dispatcher._drain_one()

    assert executed == []
    assert dispatcher.pending_count == 1
    assert len(rescheduled) == 1
    assert thread.is_alive()

    # Clear the drag and drain again — request must complete.
    fake_app._mouse = getattr(QtCore.Qt, "NoButton", 0)
    dispatcher._drain_one()
    _join(thread)
    assert result == ["should-wait"]
    assert dispatcher.pending_count == 0


def test_drain_defers_while_popup_or_modal_is_active(monkeypatch):
    _app()
    dispatcher = GuiDispatcher()
    rescheduled = []
    fake_app = _fake_qapp(popup=object())
    monkeypatch.setattr(
        gui_dispatcher_module.QtWidgets.QApplication,
        "instance",
        staticmethod(lambda: fake_app),
    )
    monkeypatch.setattr(
        gui_dispatcher_module.QtCore.QTimer,
        "singleShot",
        staticmethod(lambda _ms, slot: rescheduled.append(slot)),
    )

    thread, result = _queue_one(dispatcher, value="popup-blocked")
    dispatcher._drain_one()
    assert dispatcher.pending_count == 1
    assert rescheduled

    fake_app._popup = None
    fake_app._modal = object()
    rescheduled.clear()
    dispatcher._drain_one()
    assert dispatcher.pending_count == 1
    assert rescheduled

    fake_app._modal = None
    dispatcher._drain_one()
    _join(thread)
    assert result == ["popup-blocked"]


def test_drain_ignores_stale_invisible_popup_or_modal(monkeypatch):
    _app()
    dispatcher = GuiDispatcher()
    fake_app = _fake_qapp(
        popup=_FakeOverlay(visible=False),
        modal=_FakeOverlay(visible=False),
    )
    monkeypatch.setattr(
        gui_dispatcher_module.QtWidgets.QApplication,
        "instance",
        staticmethod(lambda: fake_app),
    )
    single_shot = MagicMock()
    monkeypatch.setattr(
        gui_dispatcher_module.QtCore.QTimer,
        "singleShot",
        single_shot,
    )

    thread, result = _queue_one(dispatcher, value="not-blocked")
    dispatcher._drain_one()
    _join(thread)

    assert result == ["not-blocked"]
    assert dispatcher.pending_count == 0
    single_shot.assert_not_called()


def test_drain_runs_immediately_when_no_mouse_popup_or_modal(monkeypatch):
    _app()
    dispatcher = GuiDispatcher()
    fake_app = _fake_qapp()
    monkeypatch.setattr(
        gui_dispatcher_module.QtWidgets.QApplication,
        "instance",
        staticmethod(lambda: fake_app),
    )
    single_shot = MagicMock()
    monkeypatch.setattr(
        gui_dispatcher_module.QtCore.QTimer,
        "singleShot",
        single_shot,
    )

    thread, result = _queue_one(dispatcher, value="now")
    dispatcher._drain_one()
    _join(thread)
    assert result == ["now"]
    single_shot.assert_not_called()


def test_deferred_drag_request_is_not_lost_across_multiple_busy_drains(monkeypatch):
    """Repeated busy drains must keep the same pending request (no drop / dup)."""
    _app()
    dispatcher = GuiDispatcher()
    wakes = []
    left = getattr(QtCore.Qt, "LeftButton", 1)
    fake_app = _fake_qapp(mouse=left)
    monkeypatch.setattr(
        gui_dispatcher_module.QtWidgets.QApplication,
        "instance",
        staticmethod(lambda: fake_app),
    )
    monkeypatch.setattr(
        gui_dispatcher_module.QtCore.QTimer,
        "singleShot",
        staticmethod(lambda _ms, slot: wakes.append(slot)),
    )

    thread, result = _queue_one(dispatcher, value="once")
    for _ in range(5):
        dispatcher._drain_one()
        assert dispatcher.pending_count == 1
    assert len(wakes) == 5

    fake_app._mouse = getattr(QtCore.Qt, "NoButton", 0)
    dispatcher._drain_one()
    _join(thread)
    assert result == ["once"]
    assert dispatcher.pending_count == 0
