"""Background worker so network calls to Cosmos DB don't freeze the UI.

Work runs on a daemon Python thread (not a QThread), so an in-flight
blocking SDK call can never abort the process when its tab or the app is
closed. Results are delivered to the GUI thread through queued Qt signals.
Workers are kept alive in a module-level registry until they finish, so
dropping the last user reference while running is safe.
"""
from __future__ import annotations

import threading
from typing import Any, Callable

from PySide6.QtCore import QObject, Signal, Slot

from app.query_stats import QueryStats


class Cancelled(Exception):
    """Raised by TaskContext.check_cancelled() once cancellation is requested."""


class TaskContext:
    """Passed as the first argument to every worker function."""

    def __init__(self) -> None:
        self.stats = QueryStats()
        self._cancel = threading.Event()
        self._progress_cb: Callable[[QueryStats], None] | None = None

    def cancel(self) -> None:
        self._cancel.set()

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def check_cancelled(self) -> None:
        if self._cancel.is_set():
            raise Cancelled("Cancelled by user.")

    def report_progress(self) -> None:
        if self._progress_cb is not None:
            self._progress_cb(self.stats.snapshot())


def format_error(e: BaseException) -> str:
    message = getattr(e, "message", None) or str(e) or type(e).__name__
    status = getattr(e, "status_code", None)
    return f"[{status}] {message}" if status else str(message)


_LIVE: set["Worker"] = set()


class Worker(QObject):
    """Runs `fn(ctx, *args, **kwargs)` on a daemon thread.

    Exactly one of finished_ok / finished_err / cancelled is emitted, then `done`.
    `cancelled` is emitted when fn raises (Cancelled or anything) after cancel was requested.
    `progress` carries QueryStats snapshots reported via ctx.report_progress().
    """

    finished_ok = Signal(object)
    finished_err = Signal(str)
    cancelled = Signal()
    progress = Signal(object)
    done = Signal()

    def __init__(self, fn: Callable[..., Any], *args, **kwargs):
        super().__init__()
        self.fn = fn
        self.args = args
        self.kwargs = kwargs
        self.ctx = TaskContext()
        self.ctx._progress_cb = lambda stats: self._emit(self.progress, stats)
        self._started = False
        self.done.connect(self._release)

    @property
    def stats(self) -> QueryStats:
        return self.ctx.stats

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        _LIVE.add(self)
        threading.Thread(target=self._run, name="cosmos-worker", daemon=True).start()

    def cancel(self) -> None:
        self.ctx.cancel()

    def is_cancelled(self) -> bool:
        return self.ctx.cancelled

    def _emit(self, signal, *args) -> None:
        try:
            signal.emit(*args)
        except RuntimeError:
            # The QObject is gone (e.g. app shutting down); nobody is listening anymore.
            pass

    def _run(self) -> None:
        try:
            try:
                result = self.fn(self.ctx, *self.args, **self.kwargs)
            finally:
                self.ctx.stats.finish()
        except Cancelled:
            self._emit(self.cancelled)
        except Exception as e:  # noqa: BLE001 - surfaced to the UI thread
            if self.ctx.cancelled:
                self._emit(self.cancelled)
            else:
                self._emit(self.finished_err, format_error(e))
        else:
            # A function that returns normally after cancel (e.g. partial apply) still delivers its result.
            self._emit(self.finished_ok, result)
        finally:
            self._emit(self.done)

    @Slot()
    def _release(self) -> None:
        # Runs on the GUI thread (queued from the worker thread).
        _LIVE.discard(self)
        self.deleteLater()


def live_workers() -> list[Worker]:
    return list(_LIVE)


def cancel_all() -> None:
    for w in list(_LIVE):
        w.cancel()
