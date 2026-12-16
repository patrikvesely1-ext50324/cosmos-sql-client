"""Main application window: connection tree + tabbed SQL worksheets."""
from __future__ import annotations

from PySide6.QtCore import Qt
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

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Connections"])
        self.tree.itemExpanded.connect(self._on_item_expanded)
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
        self.tree.clear()
        for conn in self.app_context.connections:
            item = QTreeWidgetItem([conn.name])
            item.setData(0, Qt.UserRole, (LEVEL_CONNECTION, conn.id, None, None))
            item.addChild(QTreeWidgetItem(["Loading..."]))
            self.tree.addTopLevelItem(item)

    def _on_item_expanded(self, item: QTreeWidgetItem) -> None:
        level, conn_id, database, _container = item.data(0, Qt.UserRole)
        if item.childCount() == 1 and item.child(0).text(0) == "Loading...":
            item.takeChildren()
            try:
                backend = self.app_context.get_backend(conn_id)
                if level == LEVEL_CONNECTION:
                    for db_name in backend.list_databases():
                        child = QTreeWidgetItem([db_name])
                        child.setData(0, Qt.UserRole, (LEVEL_DATABASE, conn_id, db_name, None))
                        child.addChild(QTreeWidgetItem(["Loading..."]))
                        item.addChild(child)
                elif level == LEVEL_DATABASE:
                    for cont_name in backend.list_containers(database):
                        child = QTreeWidgetItem([cont_name])
                        child.setData(0, Qt.UserRole, (LEVEL_CONTAINER, conn_id, database, cont_name))
                        item.addChild(child)
            except Exception as e:  # noqa: BLE001
                error_item = QTreeWidgetItem([f"Error: {e}"])
                item.addChild(error_item)

    def _on_item_double_clicked(self, item: QTreeWidgetItem, _column: int) -> None:
        data = item.data(0, Qt.UserRole)
        if not data:
            return
        level, conn_id, database, container = data
        if level != LEVEL_CONTAINER:
            return
        tab = self._new_worksheet()
        idx = tab.connection_combo.findData(conn_id)
        if idx >= 0:
            tab.connection_combo.setCurrentIndex(idx)
        db_idx = tab.database_combo.findText(database)
        if db_idx >= 0:
            tab.database_combo.setCurrentIndex(db_idx)
        tab.set_text(f"SELECT * FROM {container}")
        tab.run()

    def _new_connection(self) -> None:
        dlg = ConnectionDialog(self.storage, None, self)
        if dlg.exec() == QDialog.Accepted:
            conn, key = dlg.result_connection()
            self.storage.add_or_update_connection(conn, key)
            self.app_context.reload_connections()
            self._reload_tree()
            for i in range(self.tabs.count()):
                self.tabs.widget(i).refresh_connections()

    def _manage_connections(self) -> None:
        dlg = ManageConnectionsDialog(self.app_context, self)
        dlg.exec()
        self._reload_tree()
        for i in range(self.tabs.count()):
            self.tabs.widget(i).refresh_connections()

    # ---------------------------------------------------------- worksheets --
    def _new_worksheet(self, worksheet: Worksheet | None = None, text: str = "") -> WorksheetTab:
        if worksheet is None:
            ws_id = Storage.new_worksheet_id()
            worksheet = Worksheet(id=ws_id, name="Untitled", filename=Storage.new_worksheet_filename(ws_id))
        tab = WorksheetTab(self.app_context, worksheet, text)
        index = self.tabs.addTab(tab, worksheet.name)
        self.tabs.setCurrentIndex(index)
        return tab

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

    def _save_current_worksheet(self) -> None:
        tab = self._current_tab()
        if not tab:
            return
        if tab.worksheet.name == "Untitled":
            name, ok = QInputDialog.getText(self, "Save Worksheet", "Worksheet name:", text=tab.worksheet.name)
            if not ok or not name.strip():
                return
            tab.worksheet.name = name.strip()
        tab.sync_worksheet_metadata()
        self.storage.save_worksheet(tab.worksheet, tab.text())
        tab.dirty = False
        idx = self.tabs.indexOf(tab)
        self.tabs.setTabText(idx, tab.worksheet.name)
        self.statusBar().showMessage(f"Saved '{tab.worksheet.name}'.", 3000)

    def _rename_current_worksheet(self) -> None:
        tab = self._current_tab()
        if not tab:
            return
        name, ok = QInputDialog.getText(self, "Rename Worksheet", "Worksheet name:", text=tab.worksheet.name)
        if not ok or not name.strip():
            return
        tab.worksheet.name = name.strip()
        idx = self.tabs.indexOf(tab)
        self.tabs.setTabText(idx, tab.worksheet.name)
        self._save_current_worksheet()

    def _open_worksheet_dialog(self) -> None:
        worksheets = self.storage.load_worksheets()
        if not worksheets:
            QMessageBox.information(self, "Open Worksheet", "No saved worksheets yet.")
            return
        names = [w.name for w in worksheets]
        name, ok = QInputDialog.getItem(self, "Open Worksheet", "Worksheet:", names, editable=False)
        if not ok:
            return
        ws = next(w for w in worksheets if w.name == name)
        for i in range(self.tabs.count()):
            existing = self.tabs.widget(i)
            if isinstance(existing, WorksheetTab) and existing.worksheet.id == ws.id:
                self.tabs.setCurrentIndex(i)
                return
        text = self.storage.read_worksheet_text(ws)
        self._new_worksheet(ws, text)

    def _close_tab(self, index: int) -> None:
        tab = self.tabs.widget(index)
        if isinstance(tab, WorksheetTab) and tab.dirty:
            answer = QMessageBox.question(
                self,
                "Close Worksheet",
                f"Save changes to '{tab.worksheet.name}' before closing?",
                QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
            )
            if answer == QMessageBox.Cancel:
                return
            if answer == QMessageBox.Yes:
                self.tabs.setCurrentIndex(index)
                self._save_current_worksheet()
        self.tabs.removeTab(index)
        if self.tabs.count() == 0:
            self._new_worksheet()

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt override
        for i in range(self.tabs.count()):
            tab = self.tabs.widget(i)
            if isinstance(tab, WorksheetTab) and tab.worksheet.name != "Untitled":
                tab.sync_worksheet_metadata()
                self.storage.save_worksheet(tab.worksheet, tab.text())
        event.accept()
