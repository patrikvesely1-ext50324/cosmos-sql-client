"""Tests for MainWindow (offscreen) using a stub worksheet tab."""
from __future__ import annotations

import threading

import pytest
from PySide6.QtCore import QCoreApplication, Qt, Signal
from PySide6.QtWidgets import QApplication, QMessageBox, QWidget

import app.ui.main_window as mw
from app.storage import Connection, Storage


class StubTab(QWidget):
    busy_changed = Signal(bool)
    saved = Signal(str)

    def __init__(self, app_context, worksheet, text=""):
        super().__init__()
        self.worksheet = worksheet
        self._text = text
        self.busy = False
        self.calls = []
        self.save_ok = True
        self.results = type("R", (), {"pending": False, "has_pending_edits": lambda r: r.pending})()

    def text(self):
        return self._text

    def is_busy(self):
        return self.busy

    def save_now(self):
        self.calls.append("save_now")
        return self.save_ok

    def shutdown(self):
        self.calls.append("shutdown")

    def refresh_connections(self):
        pass


class FakeBackend:
    def __init__(self, thread_ids):
        self.thread_ids = thread_ids

    def list_databases(self):
        self.thread_ids.append(threading.get_ident())
        return ["db1"]


@pytest.fixture
def win(tmp_path, monkeypatch):
    QApplication.instance() or QApplication([])

    class TmpStorage(Storage):
        def __init__(self):
            super().__init__(tmp_path)
            self.save_connections([Connection(id="c1", name="C1", endpoint="https://x")])

    monkeypatch.setattr(mw, "Storage", TmpStorage)
    monkeypatch.setattr(mw, "WorksheetTab", StubTab)
    w = mw.MainWindow()
    yield w
    w.deleteLater()


def _pump(cond, timeout=3.0):
    import time

    end = time.time() + timeout
    while time.time() < end and not cond():
        QCoreApplication.processEvents()
        time.sleep(0.01)
    return cond()


def test_close_empty_untitled_deletes_silently(win, monkeypatch):
    win._new_worksheet()  # second tab so a replacement isn't created
    tab = win.tabs.widget(0)
    deleted = []
    monkeypatch.setattr(win.storage, "delete_worksheet", deleted.append)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: pytest.fail("prompted"))
    win._close_tab(0)
    assert deleted == [tab.worksheet.id]
    assert "shutdown" in tab.calls


def test_close_named_saves_without_prompt(win, monkeypatch):
    win._new_worksheet()
    tab = win.tabs.widget(0)
    tab.worksheet.name = "Named"
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: pytest.fail("prompted"))
    win._close_tab(0)
    assert tab.calls == ["save_now", "shutdown"]


def test_busy_title_prefix(win):
    tab = win.tabs.widget(0)
    tab.busy = True
    tab.busy_changed.emit(True)
    assert win.tabs.tabText(0).startswith("\u23f3 ")
    assert not win._busy_bar.isHidden()
    tab.busy = False
    tab.busy_changed.emit(False)
    assert win.tabs.tabText(0) == tab.worksheet.name
    assert win._busy_bar.isHidden()


def test_close_event_saves_and_cancels(win, monkeypatch):
    win._new_worksheet()
    cancelled = []
    monkeypatch.setattr(mw, "cancel_all", lambda: cancelled.append(1))
    tabs = win._tabs()
    from PySide6.QtGui import QCloseEvent

    ev = QCloseEvent()
    win.closeEvent(ev)
    assert ev.isAccepted() and cancelled
    assert len(tabs) == 2 and all(t.calls == ["save_now", "shutdown"] for t in tabs)


def test_tree_expansion_off_ui_thread_and_ignored_after_reload(win, monkeypatch):
    ids = []
    gate = threading.Event()
    backend = FakeBackend(ids)
    orig = backend.list_databases

    def slow():
        gate.wait(2)
        return orig()

    backend.list_databases = slow
    monkeypatch.setattr(win.app_context, "get_backend", lambda cid: backend)

    item = win.tree.topLevelItem(0)
    item.setExpanded(True)
    assert item.child(0).text(0) == "Loading..."
    gate.set()
    assert _pump(lambda: item.child(0).text(0) != "Loading...")
    assert item.child(0).text(0) == "db1"
    assert ids and ids[0] != threading.get_ident()

    # Reload while a load is in flight: stale result must be ignored.
    gate.clear()
    win._reload_tree()
    item2 = win.tree.topLevelItem(0)
    item2.setExpanded(True)
    stale = win._tree_gen
    win._reload_tree()
    gate.set()
    _pump(lambda: not win._tree_jobs, 0.5)
    assert win._tree_gen == stale + 1
    assert win.tree.topLevelItem(0).child(0).text(0) == "Loading..."


def test_tree_error_retries_after_collapse(win, monkeypatch):
    def boom(cid):
        raise RuntimeError("nope")

    monkeypatch.setattr(win.app_context, "get_backend", boom)
    item = win.tree.topLevelItem(0)
    item.setExpanded(True)
    assert _pump(lambda: item.child(0).text(0).startswith("Error: "))
    item.setExpanded(False)
    assert item.child(0).text(0) == "Loading..."


def _answer(monkeypatch, answer):
    asked = []

    def q(parent, title, text, *a, **k):
        asked.append(text)
        return answer

    monkeypatch.setattr(QMessageBox, "question", q)
    return asked


def test_failed_save_keeps_tab_when_user_declines(win, monkeypatch):
    win._new_worksheet()
    tab = win.tabs.widget(0)
    tab.worksheet.name = "Named"
    tab.save_ok = False
    asked = _answer(monkeypatch, QMessageBox.No)
    win._close_tab(0)
    assert win.tabs.widget(0) is tab and "shutdown" not in tab.calls
    assert "Could not save 'Named'" in asked[0]


def test_pending_edits_prompt_cancel_keeps_tab(win, monkeypatch):
    win._new_worksheet()
    tab = win.tabs.widget(0)
    tab.worksheet.name = "Named"
    tab.results.pending = True
    asked = _answer(monkeypatch, QMessageBox.No)
    win._close_tab(0)
    assert win.tabs.widget(0) is tab and tab.calls == []
    assert asked == ["Discard unsaved cell edits in 'Named'?"]


def test_close_event_ignored_on_cancel(win, monkeypatch):
    from PySide6.QtGui import QCloseEvent

    tab = win.tabs.widget(0)
    cancelled = []
    monkeypatch.setattr(mw, "cancel_all", lambda: cancelled.append(1))
    tab.results.pending = True
    _answer(monkeypatch, QMessageBox.No)
    ev = QCloseEvent()
    win.closeEvent(ev)
    assert not ev.isAccepted() and not cancelled and tab.calls == []

    tab.results.pending = False
    tab.save_ok = False
    ev = QCloseEvent()
    win.closeEvent(ev)
    assert not ev.isAccepted() and "shutdown" not in tab.calls
