"""Tests for app.worker (daemon-thread Worker with cancel/progress)."""
from __future__ import annotations

import gc
import threading

import pytest
from PySide6.QtCore import QCoreApplication
from PySide6.QtTest import QTest

from app.worker import Worker, live_workers


@pytest.fixture(scope="module")
def app():
    return QCoreApplication.instance() or QCoreApplication([])


def _wait_done(worker_events, timeout_ms=3000):
    waited = 0
    while "done" not in worker_events and waited < timeout_ms:
        QTest.qWait(10)
        waited += 10


def test_result_delivered_even_if_caller_drops_reference(app):
    events = []
    w = Worker(lambda ctx, x: x * 2, 21)
    w.finished_ok.connect(lambda r: events.append(("ok", r)))
    w.done.connect(lambda: events.append("done"))
    w.start()
    del w
    gc.collect()
    _wait_done(events)
    assert events == [("ok", 42), "done"]


def test_cancel_emits_cancelled(app):
    started = threading.Event()

    def fn(ctx):
        started.set()
        while True:
            ctx.check_cancelled()
            threading.Event().wait(0.01)

    events = []
    w = Worker(fn)
    w.cancelled.connect(lambda: events.append("cancelled"))
    w.finished_err.connect(lambda m: events.append(("err", m)))
    w.done.connect(lambda: events.append("done"))
    w.start()
    assert started.wait(2)
    w.cancel()
    _wait_done(events)
    assert events == ["cancelled", "done"]


def test_error_and_progress(app):
    def fn(ctx):
        ctx.stats.record_response({"x-ms-request-charge": "3.5"}, read=2)
        ctx.report_progress()
        raise RuntimeError("boom")

    events = []
    w = Worker(fn)
    w.progress.connect(lambda s: events.append(("progress", s.request_charge, s.documents_read)))
    w.finished_err.connect(lambda m: events.append(("err", m)))
    w.done.connect(lambda: events.append("done"))
    w.start()
    _wait_done(events)
    assert events == [("progress", 3.5, 2), ("err", "boom"), "done"]
    QTest.qWait(20)
    assert w not in live_workers()
