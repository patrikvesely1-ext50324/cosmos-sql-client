"""Main application window: connection tree + tabbed SQL worksheets."""
from __future__ import annotations

from PySide6.QtCore import Qt
from shiboken6 import isValid
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QDockWidget,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSplitter,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app.app_context import AppContext
from app.storage import Storage, Worksheet
from app.ui.connection_dialog import ConnectionDialog
from app.ui.worksheet_tab import WorksheetTab
from app.worker import Worker, cancel_all, format_error

LEVEL_CONNECTION, LEVEL_DATABASE, LEVEL_CONTAINER = 1, 2, 3

SYNTAX_HELP = """\
Supported statements:

  SELECT * FROM <Container> WHERE <Container>.field = 'value'

  UPDATE <Container> [alias] SET field = 'value', other = field2 * 2
  WHERE <Container|alias>.field = 'value'

  DELETE FROM <Container> [alias] WHERE <Container|alias>.field = 'value'

Examples (without alias, using the container name as prefix):
  UPDATE Orders SET status = 'reviewed' WHERE Orders.status = 'pending'
  DELETE FROM Orders WHERE Orders.status = 'cancelled'

Examples (with an alias, like regular SQL):
  UPDATE Orders o SET total = o.price * o.quantity WHERE o.id = '123'
  DELETE FROM Orders o WHERE o.id = '123'

Notes:
 - No JOINs (Cosmos DB does not support them).
 - SET expressions may be a constant or an arithmetic expression built
   from other fields of the SAME document (+, -, *, /, %). Use NULL,
   TRUE, FALSE for those literals. Nested fields: address.city (or
   alias.address.city when an alias is used).
 - WHERE is a normal Cosmos DB SQL predicate, forwarded as-is - prefix
   fields with the container name, or with the alias if you declared one.
 - UPDATE/DELETE always ask for confirmation and show a preview first.
 - Containers whose name isn't a plain identifier (e.g. contains a
   hyphen, like "document-type") can't be used as a field prefix -
   declare an alias and use that instead, e.g.
   UPDATE document-type d SET status = 'reviewed' WHERE d.status = 'pending'
"""


class ManageConnectionsDialog(QDialog):
    def __init__(self, app_context: AppContext, parent=None):
        super().__init__(parent)
        self.app_context = app_context
        self.setWindowTitle("Manage Connections")
        self.setMinimumSize(420, 320)

        self.list_widget = QListWidget()
        self._reload_list()

        add_btn = QPushButton("New...")
        edit_btn = QPushButton("Edit...")
        delete_btn = QPushButton("Delete")
        add_btn.clicked.connect(self._add)
        edit_btn.clicked.connect(self._edit)
        delete_btn.clicked.connect(self._delete)

        btn_row = QHBoxLayout()
        btn_row.addWidget(add_btn)
        btn_row.addWidget(edit_btn)
        btn_row.addWidget(delete_btn)
        btn_row.addStretch(1)

        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(self.accept)
        buttons.accepted.connect(self.accept)

        layout = QVBoxLayout(self)
        layout.addWidget(self.list_widget)
        layout.addLayout(btn_row)
        layout.addWidget(buttons)

    def _reload_list(self) -> None:
        self.list_widget.clear()
        for conn in self.app_context.connections:
            item = QListWidgetItem(f"{conn.name}  ({conn.endpoint})")
            item.setData(Qt.UserRole, conn.id)
            self.list_widget.addItem(item)

    def _add(self) -> None:
        dlg = ConnectionDialog(self.app_context.storage, None, self)
        if dlg.exec() == QDialog.Accepted:
            conn, key = dlg.result_connection()
            self.app_context.storage.add_or_update_connection(conn, key)
            self.app_context.reload_connections()
            self._reload_list()

    def _selected_conn_id(self) -> str | None:
        item = self.list_widget.currentItem()
        return item.data(Qt.UserRole) if item else None

    def _edit(self) -> None:
        conn_id = self._selected_conn_id()
        if not conn_id:
            return
        conn = self.app_context.get_connection(conn_id)
        dlg = ConnectionDialog(self.app_context.storage, conn, self)
        if dlg.exec() == QDialog.Accepted:
            new_conn, key = dlg.result_connection()
            self.app_context.storage.add_or_update_connection(new_conn, key)
            self.app_context.invalidate_backend(conn_id)
            self.app_context.reload_connections()
            self._reload_list()

    def _delete(self) -> None:
        conn_id = self._selected_conn_id()
        if not conn_id:
            return
        conn = self.app_context.get_connection(conn_id)
        if QMessageBox.question(self, "Delete Connection", f"Delete connection '{conn.name}'?") != QMessageBox.Yes:
            return
        self.app_context.storage.delete_connection(conn_id)
        self.app_context.invalidate_backend(conn_id)
        self.app_context.reload_connections()
        self._reload_list()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Cosmos SQL Client")
        self.resize(1200, 800)

        self.storage = Storage()
        self.app_context = AppContext(self.storage)

        self._tree_gen = 0
        self._tree_job_seq = 0
        self._tree_loading: set = set()
        self._tree_jobs: dict = {}
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Connections"])
        self.tree.itemExpanded.connect(self._on_item_expanded)
        self.tree.itemCollapsed.connect(self._on_item_collapsed)
        self.tree.itemDoubleClicked.connect(self._on_item_double_clicked)
        self._reload_tree()

        dock = QDockWidget("Explorer", self)
        dock.setWidget(self.tree)
        dock.setFeatures(QDockWidget.DockWidgetMovable | QDockWidget.DockWidgetFloatable)
        self.addDockWidget(Qt.LeftDockWidgetArea, dock)

        self.tabs = QTabWidget()
        self.tabs.setTabsClosable(True)
        self.tabs.tabCloseRequested.connect(self._close_tab)
        self.setCentralWidget(self.tabs)
        self.tabs.currentChanged.connect(self._update_busy_indicator)

        self._busy_bar = QProgressBar()
        self._busy_bar.setRange(0, 0)
        self._busy_bar.setMaximumWidth(120)
        self._busy_bar.setMaximumHeight(14)
        self._busy_bar.setTextVisible(False)
        self._busy_bar.hide()
        self.statusBar().addPermanentWidget(self._busy_bar)

        self._build_menu()
        self._restore_worksheets()

    # ------------------------------------------------------------- menu --
    def _build_menu(self) -> None:
        file_menu = self.menuBar().addMenu("&File")

        new_ws = QAction("New Worksheet", self)
        new_ws.setShortcut(QKeySequence("Ctrl+N"))
        new_ws.triggered.connect(lambda: self._new_worksheet())
        file_menu.addAction(new_ws)

        open_ws = QAction("Open Worksheet...", self)
        open_ws.setShortcut(QKeySequence("Ctrl+O"))
        open_ws.triggered.connect(self._open_worksheet_dialog)
        file_menu.addAction(open_ws)

        save_ws = QAction("Save Worksheet", self)
        save_ws.setShortcut(QKeySequence("Ctrl+S"))
        save_ws.triggered.connect(self._save_current_worksheet)
        file_menu.addAction(save_ws)

        rename_ws = QAction("Rename Worksheet...", self)
        rename_ws.triggered.connect(self._rename_current_worksheet)
        file_menu.addAction(rename_ws)

        file_menu.addSeparator()
        close_ws = QAction("Close Worksheet", self)
        close_ws.setShortcut(QKeySequence("Ctrl+W"))
        close_ws.triggered.connect(lambda: self._close_tab(self.tabs.currentIndex()))
        file_menu.addAction(close_ws)

        exit_action = QAction("Exit", self)
        exit_action.triggered.connect(self.close)
        file_menu.addAction(exit_action)

        conn_menu = self.menuBar().addMenu("&Connections")
        new_conn = QAction("New Connection...", self)
        new_conn.triggered.connect(self._new_connection)
        conn_menu.addAction(new_conn)
        manage_conn = QAction("Manage Connections...", self)
        manage_conn.triggered.connect(self._manage_connections)
        conn_menu.addAction(manage_conn)

        help_menu = self.menuBar().addMenu("&Help")
        syntax_action = QAction("SQL Syntax Reference", self)
        syntax_action.triggered.connect(self._show_syntax_help)
        help_menu.addAction(syntax_action)

    def _show_syntax_help(self) -> None:
        QMessageBox.information(self, "SQL Syntax Reference", SYNTAX_HELP)

    # --------------------------------------------------------------- tree --
    def _reload_tree(self) -> None:
        self._tree_gen += 1
        self._tree_loading.clear()
        self._tree_jobs.clear()
        self.tree.clear()
        for conn in self.app_context.connections:
            item = QTreeWidgetItem([conn.name])
            item.setData(0, Qt.UserRole, (LEVEL_CONNECTION, conn.id, None, None))
            item.addChild(QTreeWidgetItem(["Loading..."]))
            self.tree.addTopLevelItem(item)

    def _on_item_expanded(self, item: QTreeWidgetItem) -> None:
        try:
            data = item.data(0, Qt.UserRole)
            if not data or item.childCount() != 1 or item.child(0).text(0) != "Loading...":
                return
            level, conn_id, database, _container = data
            key = (self._tree_gen, level, conn_id, database)
            if key in self._tree_loading:
                return
            self._tree_loading.add(key)
            self._tree_job_seq += 1
            job_id = self._tree_job_seq
            self._tree_jobs[job_id] = (item, key)
            worker = Worker(self._fetch_tree_children, job_id, level, conn_id, database)
            worker.finished_ok.connect(self._on_tree_children_loaded)
            worker.start()
        except Exception as e:  # noqa: BLE001 - never escape a slot
            self.statusBar().showMessage(f"Error: {e}", 5000)

    def _fetch_tree_children(self, _ctx, job_id: int, level: int, conn_id: str, database):
        # Runs on a worker thread; never raises so the result always reaches _on_tree_children_loaded.
        try:
            backend = self.app_context.get_backend(conn_id)
            if level == LEVEL_CONNECTION:
                return job_id, None, list(backend.list_databases())
            return job_id, None, list(backend.list_containers(database))
        except Exception as e:  # noqa: BLE001
            return job_id, format_error(e), []

    def _on_tree_children_loaded(self, result) -> None:
        try:
            job_id, error, names = result
            job = self._tree_jobs.pop(job_id, None)
            if job is None:
                return
            item, key = job
            self._tree_loading.discard(key)
            gen, level, conn_id, database = key
            if gen != self._tree_gen or not isValid(item) or item.treeWidget() is not self.tree:
                return
            item.takeChildren()
            if error is not None:
                item.addChild(QTreeWidgetItem([f"Error: {error}"]))
                return
            for name in names:
                if level == LEVEL_CONNECTION:
                    child = QTreeWidgetItem([name])
                    child.setData(0, Qt.UserRole, (LEVEL_DATABASE, conn_id, name, None))
                    child.addChild(QTreeWidgetItem(["Loading..."]))
                else:
                    child = QTreeWidgetItem([name])
                    child.setData(0, Qt.UserRole, (LEVEL_CONTAINER, conn_id, database, name))
                item.addChild(child)
        except Exception as e:  # noqa: BLE001
            self.statusBar().showMessage(f"Error: {e}", 5000)

    def _on_item_collapsed(self, item: QTreeWidgetItem) -> None:
        # Collapsing an item that failed to load resets it so the next expand retries.
        try:
            if item.childCount() == 1 and item.child(0).text(0).startswith("Error: "):
                item.takeChildren()
                item.addChild(QTreeWidgetItem(["Loading..."]))
        except Exception:  # noqa: BLE001
            pass

    def _on_item_double_clicked(self, item: QTreeWidgetItem, _column: int) -> None:
        data = item.data(0, Qt.UserRole)
        if not data:
            return
        level, conn_id, database, container = data
        if level != LEVEL_CONTAINER:
            return
        tab = self._new_worksheet()
        tab.set_target(conn_id, database, f"SELECT * FROM {container}", run=True)

    def _new_connection(self) -> None:
        dlg = ConnectionDialog(self.storage, None, self)
        if dlg.exec() == QDialog.Accepted:
            conn, key = dlg.result_connection()
            self.storage.add_or_update_connection(conn, key)
            self.app_context.reload_connections()
            self._reload_tree()
            self._refresh_tab_connections()

    def _refresh_tab_connections(self) -> None:
        for tab in self._tabs():
            try:
                tab.refresh_connections()
            except Exception as e:  # noqa: BLE001
                self.statusBar().showMessage(f"Could not refresh connections: {e}", 5000)

    def _manage_connections(self) -> None:
        dlg = ManageConnectionsDialog(self.app_context, self)
        dlg.exec()
        self._reload_tree()
        self._refresh_tab_connections()

    # ---------------------------------------------------------- worksheets --
    BUSY_PREFIX = "\u23f3 "

    def _tabs(self) -> list[WorksheetTab]:
        return [w for w in (self.tabs.widget(i) for i in range(self.tabs.count())) if isinstance(w, WorksheetTab)]

    def _new_worksheet(self, worksheet: Worksheet | None = None, text: str = "") -> WorksheetTab:
        if worksheet is None:
            ws_id = Storage.new_worksheet_id()
            worksheet = Worksheet(id=ws_id, name="Untitled", filename=Storage.new_worksheet_filename(ws_id))
        tab = WorksheetTab(self.app_context, worksheet, text)
        tab.busy_changed.connect(lambda busy, t=tab: self._on_tab_busy_changed(t, busy))
        tab.saved.connect(lambda msg: self.statusBar().showMessage(msg, 2000))
        index = self.tabs.addTab(tab, worksheet.name)
        self.tabs.setCurrentIndex(index)
        return tab

    def _set_tab_title(self, tab: WorksheetTab, busy: bool | None = None) -> None:
        idx = self.tabs.indexOf(tab)
        if idx < 0:
            return
        if busy is None:
            busy = tab.is_busy()
        self.tabs.setTabText(idx, (self.BUSY_PREFIX if busy else "") + tab.worksheet.name)

    def _on_tab_busy_changed(self, tab: WorksheetTab, busy: bool) -> None:
        try:
            self._set_tab_title(tab, busy)
            self._update_busy_indicator()
        except Exception:  # noqa: BLE001 - tab may be mid-teardown
            pass

    def _update_busy_indicator(self, _index: int = -1) -> None:
        tab = self._current_tab()
        self._busy_bar.setVisible(bool(tab and tab.is_busy()))

    def _restore_worksheets(self) -> None:
        worksheets = self.storage.load_worksheets()
        if not worksheets:
            self._new_worksheet()
            return
        for ws in worksheets:
            text = self.storage.read_worksheet_text(ws)
            self._new_worksheet(ws, text)

    def _current_tab(self) -> WorksheetTab | None:
        widget = self.tabs.currentWidget()
        return widget if isinstance(widget, WorksheetTab) else None

    def _warn_storage(self, e: Exception) -> None:
        QMessageBox.warning(self, "Storage error", f"Could not update the worksheet files: {e}")

    def _prompt_name(self, tab: WorksheetTab) -> bool:
        name, ok = QInputDialog.getText(self, "Save Worksheet", "Worksheet name:", text=tab.worksheet.name)
        if not ok or not name.strip():
            return False
        tab.worksheet.name = name.strip()
        return True

    def _save_current_worksheet(self) -> None:
        tab = self._current_tab()
        if not tab:
            return
        if tab.worksheet.name == "Untitled" and not self._prompt_name(tab):
            return
        tab.save_now()
        self._set_tab_title(tab)

    def _rename_current_worksheet(self) -> None:
        tab = self._current_tab()
        if not tab:
            return
        name, ok = QInputDialog.getText(self, "Rename Worksheet", "Worksheet name:", text=tab.worksheet.name)
        if not ok or not name.strip():
            return
        tab.worksheet.name = name.strip()
        self._set_tab_title(tab)
        self._save_current_worksheet()

    def _open_worksheet_dialog(self) -> None:
        worksheets = self.storage.load_worksheets()
        if not worksheets:
            QMessageBox.information(self, "Open Worksheet", "No saved worksheets yet.")
            return
        # Names may repeat, so list index (not name) identifies the choice.
        labels = [f"{w.name}  [{w.id[:8]}]" if sum(o.name == w.name for o in worksheets) > 1 else w.name for w in worksheets]
        label, ok = QInputDialog.getItem(self, "Open Worksheet", "Worksheet:", labels, editable=False)
        if not ok or label not in labels:
            return
        ws = worksheets[labels.index(label)]
        for i, existing in enumerate(self.tabs.widget(j) for j in range(self.tabs.count())):
            if isinstance(existing, WorksheetTab) and existing.worksheet.id == ws.id:
                self.tabs.setCurrentIndex(i)
                return
        text = self.storage.read_worksheet_text(ws)
        self._new_worksheet(ws, text)

    def _close_tab(self, index: int) -> None:
        tab = self.tabs.widget(index)
        if isinstance(tab, WorksheetTab):
            if tab.is_busy():
                answer = QMessageBox.question(
                    self, "Close Worksheet", "A query is still running. Cancel it and close?",
                    QMessageBox.Yes | QMessageBox.No,
                )
                if answer != QMessageBox.Yes:
                    return
            if self._has_pending_edits(tab) and QMessageBox.question(
                self, "Close Worksheet", f"Discard unsaved cell edits in '{tab.worksheet.name}'?",
                QMessageBox.Yes | QMessageBox.No,
            ) != QMessageBox.Yes:
                return
            if not self._persist_on_close(tab, index):
                return
            tab.shutdown()
        self.tabs.removeTab(index)
        if tab is not None:
            tab.deleteLater()
        if self.tabs.count() == 0:
            self._new_worksheet()

    @staticmethod
    def _has_pending_edits(tab) -> bool:
        results = getattr(tab, "results", None)
        return bool(results is not None and results.has_pending_edits())

    def _confirm_lose(self, tab: WorksheetTab) -> bool:
        return QMessageBox.question(
            self, "Close Worksheet",
            f"Could not save '{tab.worksheet.name}'. Close anyway and lose changes?",
            QMessageBox.Yes | QMessageBox.No,
        ) == QMessageBox.Yes

    def _persist_on_close(self, tab: WorksheetTab, index: int) -> bool:
        """Save or discard per worksheet kind; returns False if the close was cancelled."""
        try:
            if tab.worksheet.name != "Untitled":
                return tab.save_now() or self._confirm_lose(tab)
            if not tab.text().strip():
                self.storage.delete_worksheet(tab.worksheet.id)
                return True
            self.tabs.setCurrentIndex(index)
            box = QMessageBox.question(
                self, "Close Worksheet", "Save this worksheet before closing?",
                QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel,
            )
            if box == QMessageBox.Cancel:
                return False
            if box == QMessageBox.Save:
                if not self._prompt_name(tab):
                    return False
                if not tab.save_now() and not self._confirm_lose(tab):
                    return False
            else:
                self.storage.delete_worksheet(tab.worksheet.id)
        except OSError as e:
            self._warn_storage(e)
        return True

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt override
        tabs = self._tabs()
        try:
            pending = [t.worksheet.name for t in tabs if self._has_pending_edits(t)]
            if pending and QMessageBox.question(
                self, "Close", "Discard unsaved cell edits in: " + ", ".join(f"'{n}'" for n in pending) + "?",
                QMessageBox.Yes | QMessageBox.No,
            ) != QMessageBox.Yes:
                event.ignore()
                return
            failed = []
            for tab in tabs:
                try:
                    ok = tab.save_now()
                except Exception:  # noqa: BLE001
                    ok = False
                if not ok:
                    failed.append(tab.worksheet.name)
            if failed and QMessageBox.question(
                self, "Close", "Could not save: " + ", ".join(f"'{n}'" for n in failed)
                + ". Close anyway and lose changes?",
                QMessageBox.Yes | QMessageBox.No,
            ) != QMessageBox.Yes:
                event.ignore()
                return
        except Exception:  # noqa: BLE001
            pass
        for tab in tabs:
            try:
                tab.shutdown()
            except Exception:  # noqa: BLE001
                pass
        try:
            cancel_all()
        except Exception:  # noqa: BLE001
            pass
        event.accept()
