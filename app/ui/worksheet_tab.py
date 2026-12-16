"""A single SQL worksheet tab: connection/database picker, editor and results."""
from __future__ import annotations

import time

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from app.app_context import AppContext
from app.sql_engine import (
    SqlEngineError,
    StatementType,
    apply_delete,
    apply_update,
    detect_statement_type,
    parse_delete,
    parse_update,
    plan_delete,
    plan_update,
    prepare_select_query,
    statement_at_cursor,
)
from app.storage import Storage, Worksheet
from app.ui.results_widget import ResultsWidget
from app.ui.sql_highlighter import SqlHighlighter
from app.worker import Worker

MAX_SELECT_ROWS = 2000


class WorksheetTab(QWidget):
    def __init__(self, app_context: AppContext, worksheet: Worksheet, initial_text: str = "", parent=None):
        super().__init__(parent)
        self.app_context = app_context
        self.worksheet = worksheet
        self.dirty = False
        self._active_worker: Worker | None = None
        self._pending_confirm = None  # ("update"|"delete", container, payload)

        self.connection_combo = QComboBox()
        self.connection_combo.setMinimumWidth(180)
        self.database_combo = QComboBox()
        self.database_combo.setMinimumWidth(160)
        self.run_button = QPushButton("Run  (Ctrl+Enter)")
        self.run_button.clicked.connect(self.run)

        top_bar = QHBoxLayout()
        top_bar.addWidget(QLabel("Connection:"))
        top_bar.addWidget(self.connection_combo)
        top_bar.addWidget(QLabel("Database:"))
        top_bar.addWidget(self.database_combo)
        top_bar.addStretch(1)
        top_bar.addWidget(self.run_button)

        self.editor = QPlainTextEdit()
        self.editor.setFont(QFont("Menlo", 12))
        self.editor.setPlainText(initial_text)
        self.highlighter = SqlHighlighter(self.editor.document())
        self.editor.textChanged.connect(self._mark_dirty)

        self.results = ResultsWidget()

        splitter = QSplitter(Qt.Vertical)
        splitter.addWidget(self.editor)
        splitter.addWidget(self.results)
        splitter.setSizes([250, 350])

        layout = QVBoxLayout(self)
        layout.addLayout(top_bar)
        layout.addWidget(splitter)

        QShortcut(QKeySequence("Ctrl+Return"), self, activated=self.run)
        QShortcut(QKeySequence("Ctrl+Enter"), self, activated=self.run)

        self.connection_combo.currentIndexChanged.connect(self._on_connection_changed)
        self.connection_combo.currentIndexChanged.connect(self._mark_dirty)
        self.database_combo.currentIndexChanged.connect(self._mark_dirty)

        self.refresh_connections()
        if worksheet.connection_id:
            idx = self.connection_combo.findData(worksheet.connection_id)
            if idx >= 0:
                self.connection_combo.setCurrentIndex(idx)
        self.dirty = False

    # ------------------------------------------------------------- setup --
    def refresh_connections(self) -> None:
        current = self.connection_combo.currentData()
        self.connection_combo.blockSignals(True)
        self.connection_combo.clear()
        for conn in self.app_context.connections:
            self.connection_combo.addItem(conn.name, conn.id)
        if current:
            idx = self.connection_combo.findData(current)
            if idx >= 0:
                self.connection_combo.setCurrentIndex(idx)
        self.connection_combo.blockSignals(False)
        self._on_connection_changed()

    def _on_connection_changed(self) -> None:
        conn_id = self.connection_combo.currentData()
        self.database_combo.blockSignals(True)
        self.database_combo.clear()
        self.database_combo.blockSignals(False)
        if not conn_id:
            return
        try:
            backend = self.app_context.get_backend(conn_id)
            dbs = backend.list_databases()
        except Exception as e:  # noqa: BLE001
            self.results.set_status(f"Could not list databases: {e}")
            return
        self.database_combo.blockSignals(True)
        self.database_combo.addItems(dbs)
        target_db = self.worksheet.database
        if not target_db:
            conn = self.app_context.get_connection(conn_id)
            target_db = conn.database if conn else ""
        if target_db:
            idx = self.database_combo.findText(target_db)
            if idx >= 0:
                self.database_combo.setCurrentIndex(idx)
        self.database_combo.blockSignals(False)

    def _mark_dirty(self) -> None:
        self.dirty = True

    # ------------------------------------------------------------- state --
    def text(self) -> str:
        return self.editor.toPlainText()

    def selected_text(self) -> str:
        cursor = self.editor.textCursor()
        # QTextCursor uses U+2029 as a paragraph separator instead of '\n'.
        return cursor.selectedText().replace("\u2029", "\n")

    def set_text(self, text: str) -> None:
        self.editor.setPlainText(text)

    def current_connection_id(self) -> str | None:
        return self.connection_combo.currentData()

    def current_database(self) -> str:
        return self.database_combo.currentText()

    def sync_worksheet_metadata(self) -> None:
        self.worksheet.connection_id = self.current_connection_id()
        self.worksheet.database = self.current_database()

    # ------------------------------------------------------------- execute --
    def run(self) -> None:
        if self._active_worker is not None:
            return
        selection = self.selected_text().strip()
        text = selection or statement_at_cursor(self.text(), self.editor.textCursor().position()).strip()
        if not text:
            return
        conn_id = self.current_connection_id()
        database = self.current_database()
        if not conn_id:
            QMessageBox.warning(self, "Run", "Select a connection first.")
            return
        if not database:
            QMessageBox.warning(self, "Run", "Select a database first.")
            return
        try:
            backend = self.app_context.get_backend(conn_id)
        except Exception as e:  # noqa: BLE001
            QMessageBox.critical(self, "Run", str(e))
            return

        self.run_button.setEnabled(False)
        self.results.set_status("Running selection..." if selection else "Running statement...")
        start = time.time()
        self._active_worker = Worker(self._plan, text, backend, database)
        self._active_worker.finished_ok.connect(lambda result: self._on_plan_done(result, start))
        self._active_worker.finished_err.connect(self._on_error)
        self._active_worker.start()

    @staticmethod
    def _plan(text: str, backend, database: str) -> dict:
        stype = detect_statement_type(text)
        if stype == StatementType.SELECT:
            container, query_text = prepare_select_query(text)
            rows = backend.query_items(database, container, query_text, max_items=MAX_SELECT_ROWS)
            return {"type": "select", "container": container, "rows": rows}
        if stype == StatementType.UPDATE:
            parsed = parse_update(text)
            plan_rows = plan_update(backend, database, parsed)
            return {"type": "update", "container": parsed.container, "plan_rows": plan_rows}
        parsed = parse_delete(text)
        docs = plan_delete(backend, database, parsed)
        return {"type": "delete", "container": parsed.container, "docs": docs}

    def _on_error(self, message: str) -> None:
        self._active_worker = None
        self.run_button.setEnabled(True)
        self.results.set_status("Error")
        QMessageBox.critical(self, "Query Error", message)

    def _on_plan_done(self, result: dict, start: float) -> None:
        self._active_worker = None
        self.run_button.setEnabled(True)
        elapsed = time.time() - start
        conn_id = self.current_connection_id()
        database = self.current_database()

        if result["type"] == "select":
            rows = result["rows"]
            self.results.set_rows(rows)
            self.results.set_status(f"{len(rows)} row(s) in {elapsed:.2f}s")
            return

        if result["type"] == "update":
            plan_rows = result["plan_rows"]
            container = result["container"]
            if not plan_rows:
                self.results.clear()
                self.results.set_status("0 row(s) matched the WHERE clause. Nothing to update.")
                return
            self.results.set_rows([r.new_doc for r in plan_rows])
            self.results.set_status(f"{len(plan_rows)} row(s) matched - showing NEW values (preview, not yet applied)")
            answer = QMessageBox.question(
                self,
                "Confirm UPDATE",
                f"Update {len(plan_rows)} document(s) in container '{container}'?",
                QMessageBox.Yes | QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                self.results.set_status(f"Update cancelled ({len(plan_rows)} row(s) would have been affected).")
                return
            self._run_apply(
                lambda backend: apply_update(backend, database, container, plan_rows),
                conn_id,
                on_success=lambda count: self._finish_update(count, plan_rows),
            )
            return

        # delete
        docs = result["docs"]
        container = result["container"]
        if not docs:
            self.results.clear()
            self.results.set_status("0 row(s) matched the WHERE clause. Nothing to delete.")
            return
        self.results.set_rows(docs)
        self.results.set_status(f"{len(docs)} row(s) matched - preview of documents to be DELETED")
        answer = QMessageBox.question(
            self,
            "Confirm DELETE",
            f"Delete {len(docs)} document(s) from container '{container}'? This cannot be undone.",
            QMessageBox.Yes | QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            self.results.set_status(f"Delete cancelled ({len(docs)} row(s) would have been affected).")
            return
        self._run_apply(
            lambda backend: apply_delete(backend, database, container, docs),
            conn_id,
            on_success=lambda count: self._finish_delete(count),
        )

    def _finish_update(self, count: int, plan_rows) -> None:
        self.results.set_rows([r.new_doc for r in plan_rows])
        self.results.set_status(f"Updated {count} document(s).")

    def _finish_delete(self, count: int) -> None:
        self.results.clear()
        self.results.set_status(f"Deleted {count} document(s).")

    def _run_apply(self, fn, conn_id: str, on_success) -> None:
        backend = self.app_context.get_backend(conn_id)
        self.run_button.setEnabled(False)
        self._active_worker = Worker(fn, backend)
        self._active_worker.finished_ok.connect(lambda count: (self._clear_worker(), on_success(count)))
        self._active_worker.finished_err.connect(self._on_error)
        self._active_worker.start()

    def _clear_worker(self) -> None:
        self._active_worker = None
        self.run_button.setEnabled(True)
