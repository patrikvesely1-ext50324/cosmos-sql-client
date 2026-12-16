import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from app.query_stats import QueryStats
from app.ui.results_widget import ResultsWidget


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def w(qapp):
    widget = ResultsWidget()
    widget.set_editable(True)
    widget.set_readonly_fields(["pk"])
    widget.set_rows([
        {"id": "1", "name": "a", "n": 5, "flag": True, "obj": {"x": 1}, "pk": "p", "_etag": "e"},
    ])
    return widget


def _col(w, name):
    return w._columns.index(name)


def _edit(w, name, text):
    w.table.item(0, _col(w, name)).setText(text)


def test_scalar_and_mixed_rows(qapp):
    w = ResultsWidget()
    w.set_rows(["a", 3, {"id": "x"}])
    assert "value" in w._columns
    assert w.table.item(0, w._columns.index("value")).text() == "a"
    assert w.table.rowCount() == 3


def test_edit_type_preservation(w):
    _edit(w, "n", "42")
    _edit(w, "name", "123")
    _edit(w, "flag", "false")
    _edit(w, "obj", '{"y": 2}')
    doc = w._pending[0]
    assert doc["n"] == 42 and doc["name"] == "123" and doc["flag"] is False
    assert doc["obj"] == {"y": 2}
    _edit(w, "n", "null")
    assert w._pending[0]["n"] is None
    _edit(w, "n", "garbage")
    assert w._pending[0]["n"] == "garbage"
    assert w.rows()[0]["n"] == 5


def test_non_editable_columns(w):
    for name in ("id", "_etag", "pk"):
        assert not w.table.item(0, _col(w, name)).flags() & Qt.ItemIsEditable
    assert w.table.item(0, _col(w, "name")).flags() & Qt.ItemIsEditable


def test_save_payload_commit_and_revert(w):
    got = []
    w.save_requested.connect(got.append)
    _edit(w, "name", "b")
    assert w.has_pending_edits() and w.save_btn.text() == "Save changes (1)"
    w.save_btn.click()
    r, orig, new = got[0][0]
    assert r == 0 and orig["name"] == "a" and new["name"] == "b"
    w.commit_saved({0: {**new, "_etag": "e2"}})
    assert not w.has_pending_edits()
    assert w.rows()[0]["_etag"] == "e2"
    assert "e2" in w.json_view.toPlainText()
    _edit(w, "name", "c")
    w.discard_edits()
    assert w.table.item(0, _col(w, "name")).text() == "b"
    assert not w.has_pending_edits() and not w.revert_btn.isVisibleTo(w)


def test_activity_delay_cancel_and_end(w):
    got = []
    w.cancel_requested.connect(lambda: got.append(1))
    w.begin_activity("Running")
    assert w.is_active() and not w.cancel_btn.isVisibleTo(w)
    assert w.table.editTriggers() == w.table.EditTrigger.NoEditTriggers
    QTest.qWait(650)
    assert w.cancel_btn.isVisibleTo(w)
    s = QueryStats(request_charge=12.3, round_trips=3, documents_read=300)
    w.update_activity(s)
    assert "12.30 RU · 3 round trips · 300 read" in w.activity_label.text()
    w.cancel_btn.click()
    assert len(got) == 1 and not w.cancel_btn.isEnabled()
    assert w.cancel_btn.text() == "Cancelling..."
    w.end_activity()
    w.end_activity()
    assert not w.is_active() and not w.cancel_btn.isVisibleTo(w)
    assert w.table.editTriggers() != w.table.EditTrigger.NoEditTriggers


def test_stats_view(w):
    w.set_stats(QueryStats(round_trips=2))
    assert w.stats_table.rowCount() == 7
    w.set_stats(None)
    assert w.stats_table.rowCount() == 0
