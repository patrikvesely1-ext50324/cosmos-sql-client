"""A single SQL worksheet tab: connection/database picker, editor and results."""
from __future__ import annotations

import dataclasses
import logging

from PySide6.QtCore import QTimer, Qt, Signal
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
from app.query_stats import QueryStats
from app.sql_engine import (
    StatementType,
    apply_delete,
    apply_update,
    detect_statement_type,
    parse_delete,
    parse_update,
    plan_delete,
    plan_update,
    resolve_subqueries,
    prepare_select_query,
    statement_at_cursor,
)
from app.storage import Worksheet
from app.ui.results_widget import ResultsWidget
from app.ui.sql_highlighter import SqlHighlighter
from app.worker import Worker, format_error

MAX_SELECT_ROWS = 2000
log = logging.getLogger(__name__)




def _merge_stats(a: QueryStats | None, b: QueryStats) -> QueryStats:
    if a is None:
        return b
    out = dataclasses.replace(a)
    for f in ("request_charge", "round_trips", "documents_read", "documents_written",
              "documents_deleted", "retrieved_document_count", "elapsed"):
        setattr(out, f, getattr(a, f) + getattr(b, f))
    return out


def _is_full_doc(row) -> bool:
    return isinstance(row, dict) and all(k in row for k in ("id", "_rid", "_etag"))


class WorksheetTab(QWidget):
    busy_changed = Signal(bool)
    saved = Signal(str)

    autosave_ms = 5000

    def __init__(self, app_context: AppContext, worksheet: Worksheet, initial_text: str = "", parent=None):
        super().__init__(parent)
        self.app_context = app_context
        self.worksheet = worksheet
        self.dirty = False
        self._closed = False
        self._busy = False
        self._total = 0
        self._worker: Worker | None = None  # active query/apply/save worker
        self._kind = ""
        self._ctx: dict = {}  # conn_id/database/container captured at run start
        self._carry_stats: QueryStats | None = None  # plan stats while the apply step runs
        self._confirming = False
        self._db_worker: Worker | None = None
        self._db_token = 0
        self._target_db: str | None = None
        self._pending_run = False
        self._pk_cache: dict[tuple, list[str]] = {}
        self._edit_ctx: tuple | None = None  # (conn_id, database, container) of the displayed rows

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

        self.results = ResultsWidget()
        self.results.save_requested.connect(self._on_save_requested)
        self.results.cancel_requested.connect(self.cancel)

        splitter = QSplitter(Qt.Vertical)
        splitter.addWidget(self.editor)
        splitter.addWidget(self.results)
        splitter.setSizes([250, 350])

        layout = QVBoxLayout(self)
        layout.addLayout(top_bar)
        layout.addWidget(splitter)

        QShortcut(QKeySequence("Ctrl+Return"), self, activated=self.run)
        QShortcut(QKeySequence("Ctrl+Enter"), self, activated=self.run)
        QShortcut(QKeySequence("Esc"), self, activated=self.cancel)

        self._autosave_timer = QTimer(self)
        self._autosave_timer.setSingleShot(True)
        self._autosave_timer.timeout.connect(self._autosave)

        self.refresh_connections(select=worksheet.connection_id)
        self.dirty = False

        self.connection_combo.currentIndexChanged.connect(self._on_connection_changed)
        self.editor.textChanged.connect(self._touch)
        self.connection_combo.currentIndexChanged.connect(self._touch)
        self.database_combo.currentIndexChanged.connect(self._touch)

    # ------------------------------------------------------------- setup --
    def refresh_connections(self, select: str | None = None) -> None:
        current = select or self.connection_combo.currentData()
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

    def _on_connection_changed(self, *_args) -> None:
        if self._closed:
            return
        conn_id = self.connection_combo.currentData()
        self._db_token += 1
        self._db_worker = None
        self.database_combo.blockSignals(True)
        self.database_combo.clear()
        self.database_combo.blockSignals(False)
        if not conn_id:
            return
        if self._target_db is None:
            target = self.worksheet.database
            if not target:
                conn = self.app_context.get_connection(conn_id)
                target = conn.database if conn else ""
            self._target_db = target
        self.results.set_status("Loading databases...")
        worker = Worker(self._list_databases, conn_id)
        worker.finished_ok.connect(self._on_databases_ok)
        worker.finished_err.connect(self._on_databases_err)
        worker.token = self._db_token
        self._db_worker = worker
        worker.start()

    def _list_databases(self, ctx, conn_id: str) -> list[str]:
        return self.app_context.get_backend(conn_id).list_databases()

    def _is_current_db_worker(self) -> bool:
        w = self.sender()
        return (not self._closed and w is not None and w is self._db_worker
                and getattr(w, "token", None) == self._db_token)

    def _on_databases_ok(self, dbs) -> None:
        try:
            if not self._is_current_db_worker():
                return
            self._db_worker = None
            self.database_combo.blockSignals(True)
            self.database_combo.addItems(dbs)
            target, self._target_db = self._target_db, None
            if target:
                idx = self.database_combo.findText(target)
                if idx >= 0:
                    self.database_combo.setCurrentIndex(idx)
            self.database_combo.blockSignals(False)
            if self._worker is None:
                self.results.set_status("")
            if self._pending_run:
                self._pending_run = False
                self.run()
        except Exception:  # noqa: BLE001
            log.exception("Failed to apply database list")

    def _on_databases_err(self, message: str) -> None:
        try:
            if not self._is_current_db_worker():
                return
            self._db_worker = None
            self._target_db = None
            self._pending_run = False
            self.results.set_status(f"Could not list databases: {message}")
        except Exception:  # noqa: BLE001
            log.exception("Failed to report database list error")

    def set_target(self, conn_id: str, database: str | None, text: str | None = None, run: bool = False) -> None:
        if text is not None:
            self.set_text(text)
        idx = self.connection_combo.findData(conn_id)
        if idx < 0:
            self.results.set_status("Connection not found.")
            return
        self._pending_run = run
        if idx == self.connection_combo.currentIndex() and self._db_worker is None:
            # Databases already loaded: apply immediately.
            if database:
                di = self.database_combo.findText(database)
                if di >= 0:
                    self.database_combo.setCurrentIndex(di)
            self._pending_run = False
            if run:
                self.run()
            return
        self._target_db = database or ""
        if idx == self.connection_combo.currentIndex():
            self._on_connection_changed()
        else:
            self.connection_combo.setCurrentIndex(idx)

    def _touch(self, *_args) -> None:
        self.dirty = True
        if not self._closed:
            self._autosave_timer.start(self.autosave_ms)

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

    def is_busy(self) -> bool:
        return self._busy

    # ---------------------------------------------------------- persistence --
    def save_now(self) -> bool:
        try:
            self.sync_worksheet_metadata()
            self.app_context.storage.save_worksheet(self.worksheet, self.text())
        except (OSError, RuntimeError) as e:
            log.exception("Could not save worksheet")
            self.saved.emit(f"Could not save '{self.worksheet.name}': {e}")
            return False
        self.dirty = False
        self.saved.emit(f"Saved '{self.worksheet.name}'")
        return True

    def _autosave(self) -> None:
        if self._closed or not self.dirty:
            return
        try:
            if not self.text().strip():
                stored = any(w.id == self.worksheet.id for w in self.app_context.storage.load_worksheets())
                if not stored:
                    return
            self.save_now()
        except Exception:  # noqa: BLE001
            log.exception("Autosave failed")

    # ------------------------------------------------------------- busy --
    def _update_busy(self) -> None:
        busy = self._worker is not None or self._confirming
        self.connection_combo.setEnabled(not busy)
        self.database_combo.setEnabled(not busy)
        self.run_button.setEnabled(not busy)
        if busy != self._busy:
            self._busy = busy
            self.busy_changed.emit(busy)

    def cancel(self) -> None:
        worker = self._worker
        if worker is None:
            return
        worker.cancel()
        if self._kind != "plan":
            return  # writes stop cooperatively after the current item, so the applied count stays accurate
        # Read-only: release the UI now; a blocking SDK call may run on, but its result is ignored.
        try:
            stats = self._stats_so_far(worker)
            self._finish()
            self.results.set_stats(stats)
            self.results.set_status(f"Cancelled · {stats.summary()}")
        except Exception:  # noqa: BLE001
            self._fail("could not report cancellation")

    def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._pending_run = False
        for w in (self._worker, self._db_worker):
            if w is not None:
                w.cancel()
        self._worker = None
        self._db_worker = None
        self._db_token += 1
        self._autosave_timer.stop()
        for sig, slot in ((self.results.save_requested, self._on_save_requested),
                          (self.results.cancel_requested, self.cancel)):
            try:
                sig.disconnect(slot)
            except (RuntimeError, TypeError):
                pass
        self.results.end_activity()

    def _start(self, kind: str, message: str, worker: Worker, total: int = 0) -> None:
        self._kind = kind
        self._worker = worker
        self._total = total
        worker.finished_ok.connect(self._on_ok)
        worker.finished_err.connect(self._on_err)
        worker.cancelled.connect(self._on_cancelled)
        worker.progress.connect(self._on_progress)
        self.results.begin_activity(message)
        self._update_busy()
        worker.start()

    def _is_active_sender(self) -> bool:
        w = self.sender()
        return not self._closed and w is not None and w is self._worker

    def _finish(self) -> Worker:
        worker = self._worker
        self._worker = None
        self.results.end_activity()
        self._update_busy()
        return worker

    def _fail(self, what: str) -> None:
        log.exception(what)
        self.results.set_status(f"Error: {what}")

    # ------------------------------------------------------------- execute --
    def run(self) -> None:
        if self._closed or self._worker is not None or self._confirming:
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
        if self.results.has_pending_edits():
            answer = QMessageBox.question(
                self, "Unsaved edits", "Discard unsaved edits in the results?", QMessageBox.Yes | QMessageBox.No
            )
            if answer != QMessageBox.Yes:
                return
        self._ctx = {"conn_id": conn_id, "database": database}
        self._carry_stats = None
        self.results.set_status("Running selection..." if selection else "Running statement...")
        self._start("plan", "Running...", Worker(self._plan, text, conn_id, database))

    def _plan(self, ctx, text: str, conn_id: str, database: str) -> dict:
        backend = self.app_context.get_backend(conn_id)
        text = resolve_subqueries(backend, database, text, ctx=ctx)
        stype = detect_statement_type(text)
        if stype == StatementType.SELECT:
            container, query_text = prepare_select_query(text)
            rows = backend.query_items(database, container, query_text, max_items=MAX_SELECT_ROWS, ctx=ctx)
            pk_fields = None
            if rows and all(_is_full_doc(r) for r in rows):
                try:
                    pk_fields = self._pk_fields(backend, conn_id, database, container)
                except Exception:  # noqa: BLE001 - editing just stays disabled
                    log.exception("Could not read partition key paths")
            return {"type": "select", "container": container, "rows": rows, "pk_fields": pk_fields}
        if stype == StatementType.UPDATE:
            parsed = parse_update(text)
            plan_rows = plan_update(backend, database, parsed, ctx=ctx)
            return {"type": "update", "container": parsed.container, "plan_rows": plan_rows}
        parsed = parse_delete(text)
        docs = plan_delete(backend, database, parsed, ctx=ctx)
        return {"type": "delete", "container": parsed.container, "docs": docs}

    def _pk_fields(self, backend, conn_id: str, database: str, container: str) -> list[str]:
        key = (conn_id, database, container)
        if key not in self._pk_cache:
            paths = backend.get_partition_key_paths(database, container)  # no ctx: keep stats clean
            self._pk_cache[key] = [p.split("/")[0] for p in paths]
        return self._pk_cache[key]

    def _stats_so_far(self, worker: Worker) -> QueryStats:
        return _merge_stats(self._carry_stats, worker.ctx.stats.snapshot())

    def _on_progress(self, stats) -> None:
        try:
            if not self._is_active_sender():
                return
            self.results.update_activity(_merge_stats(self._carry_stats, stats))
            if self._kind == "apply":
                self.results.set_activity_progress(stats.documents_written + stats.documents_deleted, self._total)
        except Exception:  # noqa: BLE001
            log.exception("Progress update failed")

    def _on_err(self, message: str) -> None:
        try:
            if not self._is_active_sender():
                return
            worker = self._finish()
            self.results.set_stats(self._stats_so_far(worker))
            self.results.set_status("Error")
            QMessageBox.critical(self, "Query Error", message)
        except Exception:  # noqa: BLE001
            self._fail("could not report error")

    def _on_cancelled(self) -> None:
        try:
            if not self._is_active_sender():
                return
            worker = self._finish()
            stats = self._stats_so_far(worker)
            self.results.set_stats(stats)
            self.results.set_status(f"Cancelled · {stats.summary()}")
        except Exception:  # noqa: BLE001
            self._fail("could not report cancellation")

    def _on_ok(self, result) -> None:
        try:
            if not self._is_active_sender():
                return
            worker = self._finish()
            stats = self._stats_so_far(worker)
            handler = {"plan": self._plan_done, "apply": self._apply_done, "save": self._save_done}[self._kind]
            handler(result, worker, stats)
        except Exception as e:  # noqa: BLE001
            log.exception("Result handler failed")
            self.results.set_status(f"Error: {e}")
            self._confirming = False
            self._update_busy()

    def _plan_done(self, result: dict, worker: Worker, stats: QueryStats) -> None:
        conn_id, database = self._ctx["conn_id"], self._ctx["database"]
        container = result["container"]
        self.results.set_editable(False)
        self.results.set_readonly_fields([])

        if result["type"] == "select":
            rows = result["rows"]
            self.results.set_rows(rows)
            self.results.set_stats(stats)
            pk_fields = result["pk_fields"]
            if rows and pk_fields is not None and all(_is_full_doc(r) for r in rows):
                self._edit_ctx = (conn_id, database, container)
                self.results.set_readonly_fields(pk_fields)
                self.results.set_editable(True)
            self.results.set_status(f"{len(rows)} row(s) · {stats.summary()}")
            return

        is_update = result["type"] == "update"
        items = result["plan_rows"] if is_update else result["docs"]
        verb = "update" if is_update else "delete"
        if not items:
            self.results.clear()
            self.results.set_stats(stats)
            self.results.set_status(f"0 row(s) matched the WHERE clause. Nothing to {verb}.")
            return
        if is_update:
            self.results.set_rows([r.new_doc for r in items])
            self.results.set_status(f"{len(items)} row(s) matched - showing NEW values (preview, not yet applied)")
            title, msg = "Confirm UPDATE", f"Update {len(items)} document(s) in container '{container}'?"
        else:
            self.results.set_rows(items)
            self.results.set_status(f"{len(items)} row(s) matched - preview of documents to be DELETED")
            title = "Confirm DELETE"
            msg = f"Delete {len(items)} document(s) from container '{container}'? This cannot be undone."
        self.results.set_stats(stats)
        self._confirming = True
        self._update_busy()
        try:
            answer = QMessageBox.question(self, title, msg, QMessageBox.Yes | QMessageBox.No)
        finally:
            self._confirming = False
        if self._closed or answer != QMessageBox.Yes:
            self._update_busy()
            if not self._closed:
                self.results.set_status(f"{verb.capitalize()} cancelled ({len(items)} row(s) would have been affected).")
            return
        self._carry_stats = stats
        self._ctx["items"] = items
        self._ctx["container"] = container
        self._ctx["verb"] = verb
        self._start("apply", f"Applying {verb}...", Worker(self._apply, verb, conn_id, database, container, items),
                    total=len(items))

    def _apply(self, ctx, verb: str, conn_id: str, database: str, container: str, items: list) -> int:
        backend = self.app_context.get_backend(conn_id)
        if verb == "update":
            return apply_update(backend, database, container, items, ctx=ctx)
        return apply_delete(backend, database, container, items, ctx=ctx)

    def _apply_done(self, count: int, worker: Worker, stats: QueryStats) -> None:
        items = self._ctx["items"]
        total = len(items)
        if self._ctx["verb"] == "update":
            self.results.set_rows([r.new_doc for r in items])
            what = "Updated"
        else:
            self.results.clear()
            what = "Deleted"
        self.results.set_stats(stats)
        note = f" (cancelled, {total - count} not processed)" if count < total else ""
        self.results.set_status(f"{what} {count} document(s){note} · {stats.summary()}")

    # ------------------------------------------------------------- save --
    def _on_save_requested(self, payload) -> None:
        try:
            if self._closed or self._worker is not None or self._edit_ctx is None:
                return
            conn_id, database, container = self._edit_ctx
            self._ctx = {"conn_id": conn_id, "database": database}
            self._carry_stats = None
            self.results.set_status(f"Saving {len(payload)} row(s)...")
            self._start("save", "Saving...", Worker(self._save, conn_id, database, container, list(payload)),
                        total=len(payload))
        except Exception:  # noqa: BLE001
            self._fail("could not start save")

    def _save(self, ctx, conn_id: str, database: str, container: str, payload: list) -> dict:
        backend = self.app_context.get_backend(conn_id)
        saved: dict[int, dict] = {}
        errors: list[tuple[int, str]] = []
        for index, original, new_doc in payload:
            if ctx.cancelled:
                break
            try:
                saved[index] = backend.replace_item(
                    database, container, new_doc, ctx=ctx, etag=original.get("_etag")
                )
            except Exception as e:  # noqa: BLE001 - one bad row must not stop the rest
                if getattr(e, "status_code", None) == 412:
                    msg = "modified by someone else, re-run the query"
                else:
                    msg = format_error(e)
                errors.append((index, msg))
            ctx.report_progress()
        return {"saved": saved, "errors": errors, "skipped": len(payload) - len(saved) - len(errors)}

    def _save_done(self, result: dict, worker: Worker, stats: QueryStats) -> None:
        saved, errors = result["saved"], result["errors"]
        self.results.commit_saved(saved)
        self.results.set_stats(stats)
        status = f"Saved {len(saved)} row(s)"
        if errors:
            status += f", {len(errors)} failed"
        if result["skipped"]:
            status += f", {result['skipped']} skipped (cancelled)"
        self.results.set_status(f"{status} · {stats.summary()}")
        if errors:
            details = "\n".join(f"Row {i + 1}: {m}" for i, m in errors)
            QMessageBox.warning(self, "Save", f"{len(errors)} row(s) could not be saved:\n{details}")
