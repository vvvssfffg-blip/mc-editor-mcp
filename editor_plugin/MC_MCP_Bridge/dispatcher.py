# -*- coding: utf-8 -*-
"""
Thread-safe PyQt5 main-thread dispatcher (Python 3.6+ compatible).

Fixes applied:
- Timed-out tasks are atomically marked canceled so drain_pending() never
  ghost-executes mutations after the caller already received DispatchTimeoutError
- detach_qt() wakes all waiting callers with an error immediately on shutdown
- attach_qt() verifies it is executing on QApplication's GUI thread before creating Qt objects
"""

import queue
import threading
import traceback


class DispatchTimeoutError(RuntimeError):
    """Raised when the editor main thread does not complete a task in time."""


class _DispatchTask(object):
    def __init__(self, fn, args, kwargs):
        self.fn = fn
        self.args = args
        self.kwargs = kwargs
        self.event = threading.Event()
        self.lock = threading.Lock()
        self.canceled = False
        self.started = False
        self.result = None
        self.error = None
        self.error_tb = None


class MainThreadDispatcher(object):
    """Executes callables safely on the Qt GUI thread."""

    def __init__(self):
        self._queue = queue.Queue()
        self._qt_helper = None
        self._qt_thread = None
        self._attached = False
        self._shutting_down = False
        self._draining = False

    def attach_qt(self):
        """Must be called from the Qt main GUI thread."""
        if self._attached:
            return True
        try:
            from PyQt5.QtCore import QObject, QThread, QTimer, Qt, pyqtSignal
            from PyQt5.QtWidgets import QApplication
        except Exception:
            return False

        app = QApplication.instance()
        if app is None:
            return False

        # Enforce Qt thread affinity: never create QTimer/QObject parented to app off GUI thread
        if QThread.currentThread() != app.thread():
            return False

        dispatcher_self = self

        class _QtDrainHelper(QObject):
            wake_signal = pyqtSignal()

            def __init__(self, parent=None):
                super(_QtDrainHelper, self).__init__(parent)
                self.wake_signal.connect(self.drain, Qt.QueuedConnection)
                self._timer = QTimer(self)
                self._timer.setInterval(40)
                self._timer.timeout.connect(self.drain)
                self._timer.start()

            def drain(self):
                dispatcher_self.drain_pending()

            def shutdown(self):
                try:
                    self._timer.stop()
                except Exception:
                    pass
                try:
                    self.deleteLater()
                except Exception:
                    pass

        self._shutting_down = False
        self._qt_helper = _QtDrainHelper(app)
        self._qt_thread = app.thread()
        self._attached = True
        return True

    def detach_qt(self):
        self._shutting_down = True
        if self._qt_helper is not None:
            try:
                self._qt_helper.shutdown()
            except Exception:
                pass
            self._qt_helper = None
        self._qt_thread = None
        self._attached = False

        # Wake any worker threads blocked on pending tasks
        while True:
            try:
                task = self._queue.get_nowait()
            except queue.Empty:
                break
            with task.lock:
                task.canceled = True
                if task.error is None:
                    task.error = RuntimeError("MC_MCP_Bridge dispatcher is shutting down")
            task.event.set()

    def is_on_main_thread(self):
        if not self._attached or self._qt_thread is None:
            return True
        try:
            from PyQt5.QtCore import QThread
            return QThread.currentThread() == self._qt_thread
        except Exception:
            return True

    def drain_pending(self, max_items=32):
        if self._draining:
            return 0
        self._draining = True
        count = 0
        try:
            while count < max_items:
                try:
                    task = self._queue.get_nowait()
                except queue.Empty:
                    break
                count += 1
                with task.lock:
                    if task.canceled:
                        continue
                    task.started = True
                try:
                    task.result = task.fn(*task.args, **task.kwargs)
                except Exception as exc:
                    task.error = exc
                    task.error_tb = traceback.format_exc()
                finally:
                    task.event.set()
        finally:
            self._draining = False
        return count

    def invoke(self, fn, args=(), kwargs=None, timeout=30.0):
        kwargs = kwargs or {}
        if self._shutting_down:
            raise RuntimeError("MC_MCP_Bridge dispatcher is shutting down")
        if not self._attached or self.is_on_main_thread():
            return fn(*args, **kwargs)

        task = _DispatchTask(fn, args, kwargs)
        self._queue.put(task)
        if self._qt_helper is not None:
            try:
                self._qt_helper.wake_signal.emit()
            except Exception:
                pass

        finished = task.event.wait(timeout=timeout)
        if not finished:
            with task.lock:
                if not task.started:
                    task.canceled = True
            raise DispatchTimeoutError(
                "Editor main thread did not finish action within %.1fs" % timeout
            )
        if task.error is not None:
            raise task.error
        return task.result
