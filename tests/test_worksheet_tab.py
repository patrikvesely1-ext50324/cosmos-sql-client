import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import threading

import pytest
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from app.storage import Connection, Storage, Worksheet
from app.ui.worksheet_tab import WorksheetTab


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


class Err(Exception):
    def __init__(self, status_code, message="x"):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


class FakeBackend:
    def __init__(self):
        self.gate = None  # threading.Event to hold query_items
        self.queried = []
        self.replaced = []
        self.fail_ids = {}
        self.rows = [{"id": "1", "_rid": "r", "_etag": "e1", "pk": "a", "n": 1},
                     {"id": "2", "_rid": "r", "_etag": "e2", "pk": "b", "n": 2}]

    def list_databases(self):
        return ["db1", "db2"]

    def get_partition_key_paths(self, database, container, *, ctx=None):
        return ["pk"]

    def query_items(self, database, container, query, parameters=None, max_items=None, *, ctx=None):
        self.queried.append(database)
        if self.gate:
            self.gate.wait(5)
        return list(self.rows)

    def replace_item(self, database, container, item, *, ctx=None, etag=None):
        self.replaced.append((item["id"], etag))
        if item["id"] in self.fail_ids:
            raise Err(self.fail_ids[item["id"]])
        return {**item, "_etag": "new"}


class FakeContext:
    def __init__(self, storage, backend):
        self.storage = storage
        self.backend = backend
        self.connections = [Connection(id="c1", name="C1", endpoint="x", database="db1")]

    def get_connection(self, cid):
        return self.connections[0] if cid == "c1" else None

    def get_backend(self, cid):
        return self.backend


@pytest.fixture
def env(qapp, tmp_path):
    backend = FakeBackend()
    ctx = FakeContext(Storage(tmp_path), backend)
    ws = Worksheet(id="w1", name="Untitled", filename="w1.sql")
    tab = WorksheetTab(ctx, ws, "SELECT * FROM c")
    wait(lambda: tab.database_combo.count() == 2)
    yield tab, backend, ctx
    tab.shutdown()


def wait(cond, timeout=3000):
    QTest.qWait(10)
    waited = 0
    while not cond() and waited < timeout:
        QTest.qWait(20)
        waited += 20
    assert cond()


def idle(tab):
    wait(lambda: not tab.is_busy())


def test_combos_disabled_while_busy_and_captured_db_used(env):
    tab, backend, ctx = env
    tab.database_combo.setCurrentText("db1")
    backend.gate = threading.Event()
    tab.run()
    assert tab.is_busy()
    assert not tab.connection_combo.isEnabled() and not tab.database_combo.isEnabled()
    tab.database_combo.setCurrentIndex(1)  # programmatic switch mid-run
    backend.gate.set()
    idle(tab)
    assert backend.queried == ["db1"]
    assert tab.connection_combo.isEnabled()


def test_stale_result_ignored_after_shutdown(env):
    tab, backend, _ = env
    backend.gate = threading.Event()
    tab.run()
    tab.shutdown()
    tab.shutdown()
    backend.gate.set()
    QTest.qWait(200)
    assert tab.results.rows() == []


def test_editable_only_for_full_docs(env):
    tab, backend, _ = env
    tab.run()
    idle(tab)
    assert tab.results.rows() == backend.rows
    assert tab.results.table.editTriggers() != tab.results.table.EditTrigger.NoEditTriggers
    backend.rows = [{"id": "1", "n": 1}]
    tab.run()
    idle(tab)
    assert tab.results.table.editTriggers() == tab.results.table.EditTrigger.NoEditTriggers


def test_save_flow_with_etag_and_412(env, monkeypatch):
    tab, backend, _ = env
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: warnings.append(a[2]))
    tab.run()
    idle(tab)
    backend.fail_ids = {"1": 412}
    original = tab.results.rows()
    payload = [(0, original[0], {**original[0], "n": 9}), (1, original[1], {**original[1], "n": 8})]
    tab.results.save_requested.emit(payload)
    idle(tab)
    assert backend.replaced == [("1", "e1"), ("2", "e2")]
    assert tab.results.rows()[1]["_etag"] == "new"
    assert tab.results.rows()[0]["_etag"] == "e1"
    assert "modified by someone else" in warnings[0]


def test_autosave_after_idle_only(env):
    tab, _, ctx = env
    tab.autosave_ms = 150
    saved = []
    tab.saved.connect(saved.append)
    tab.set_text("SELECT 1 FROM c")
    QTest.qWait(50)
    assert not saved
    wait(lambda: saved)
    assert not tab.dirty
    assert ctx.storage.read_worksheet_text(tab.worksheet) == "SELECT 1 FROM c"


def test_save_now_failure(env, monkeypatch):
    tab, _, ctx = env

    def boom(*a):
        raise OSError("disk")

    monkeypatch.setattr(ctx.storage, "save_worksheet", boom)
    tab.dirty = True
    assert tab.save_now() is False
    assert tab.dirty


def test_set_target_runs_after_databases_load(env):
    tab, backend, _ = env
    tab.set_target("c1", "db2", text="SELECT * FROM c", run=True)
    wait(lambda: backend.queried == ["db2"])
    idle(tab)
    assert tab.current_database() == "db2"


def test_cancel_frees_ui_immediately_and_ignores_late_result(env):
    tab, backend, _ = env
    backend.gate = threading.Event()  # simulates a blocking SDK call that ignores cancellation
    tab.run()
    assert tab.is_busy()
    tab.cancel()
    assert not tab.is_busy()
    assert "Cancelled" in tab.results.status_label.text()
    backend.gate.set()
    QTest.qWait(200)
    assert tab.results.rows() == []
    assert "Cancelled" in tab.results.status_label.text()
