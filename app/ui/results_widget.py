"""Widget that displays query results as a table, raw JSON or statistics."""
from __future__ import annotations

import copy
import json
import time
from typing import Any, Optional

from PySide6.QtCore import QTimer, Qt, Signal
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app.query_stats import QueryStats

VALUE_COLUMN = "value"
EDITED_BRUSH = QBrush(QColor(255, 235, 150))
ACTIVITY_DELAY_MS = 500
ACTIVITY_TICK_MS = 100


def _cell_text(value: Any) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _parse_edit(text: str, original: Any) -> Any:
    """Convert edited cell text back to a JSON value, preserving the original type."""
    if isinstance(original, str):
        return text
    if text.strip().upper() == "NULL":
        return None
    try:
        return json.loads(text)
    except ValueError:
        return text


class ResultsWidget(QWidget):
    save_requested = Signal(object)  # list[(row_index, original_doc, new_doc)]
    cancel_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._rows: list = []
        self._columns: list[str] = []
        self._editable = False
        self._readonly_fields: set[str] = set()
        self._pending: dict[int, dict] = {}
        self._filling = False
        self._active = False
        self._activity_started = 0.0
        self._activity_text = ""

        self.table = QTableWidget()
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setSortingEnabled(False)
        self.table.itemChanged.connect(self._on_item_changed)

        self.json_view = QPlainTextEdit()
        self.json_view.setReadOnly(True)
        self.json_view.setLineWrapMode(QPlainTextEdit.NoWrap)

        self.stats_table = QTableWidget(0, 2)
        self.stats_table.setHorizontalHeaderLabels(["Metric", "Value"])
        self.stats_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.stats_table.horizontalHeader().setStretchLastSection(True)

        self.stack = QStackedWidget()
        self.stack.addWidget(self.table)
        self.stack.addWidget(self.json_view)
        self.stack.addWidget(self.stats_table)

        self.table_btn = QPushButton("Table")
        self.json_btn = QPushButton("Raw JSON")
        self.stats_btn = QPushButton("Statistics")
        self._view_btns = [self.table_btn, self.json_btn, self.stats_btn]
        for i, btn in enumerate(self._view_btns):
            btn.setCheckable(True)
            btn.clicked.connect(lambda _=False, i=i: self._switch(i))
        self.table_btn.setChecked(True)

        self.save_btn = QPushButton("Save changes (0)")
        self.revert_btn = QPushButton("Revert")
        self.save_btn.clicked.connect(self._emit_save)
        self.revert_btn.clicked.connect(self.discard_edits)
        self.save_btn.setVisible(False)
        self.revert_btn.setVisible(False)

        self.status_label = QLabel("")

        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setMaximumWidth(160)
        self.activity_label = QLabel("")
        self.elapsed_label = QLabel("")
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.clicked.connect(self._on_cancel)
        self._activity_widgets = [self.progress, self.activity_label, self.elapsed_label, self.cancel_btn]
        for w in self._activity_widgets:
            w.setVisible(False)

        self._delay_timer = QTimer(self)
        self._delay_timer.setSingleShot(True)
        self._delay_timer.setInterval(ACTIVITY_DELAY_MS)
        self._delay_timer.timeout.connect(self._show_activity)
        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(ACTIVITY_TICK_MS)
        self._tick_timer.timeout.connect(self._refresh_elapsed)

        toolbar = QHBoxLayout()
        for btn in self._view_btns:
            toolbar.addWidget(btn)
        toolbar.addWidget(self.save_btn)
        toolbar.addWidget(self.revert_btn)
        toolbar.addStretch(1)
        for w in self._activity_widgets:
            toolbar.addWidget(w)
        toolbar.addWidget(self.status_label)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(toolbar)
        layout.addWidget(self.stack)

    # ---- views -------------------------------------------------------
    def _switch(self, index: int) -> None:
        self.stack.setCurrentIndex(index)
        for i, btn in enumerate(self._view_btns):
            btn.setChecked(i == index)

    def clear(self) -> None:
        self.set_rows([])
        self.set_stats(None)
        self.status_label.setText("")

    def set_status(self, text: str) -> None:
        self.status_label.setText(text)

    def rows(self) -> list:
        return self._rows

    def set_stats(self, stats: Optional[QueryStats]) -> None:
        data = stats.as_rows() if stats is not None else []
        self.stats_table.setRowCount(len(data))
        for r, (k, v) in enumerate(data):
            self.stats_table.setItem(r, 0, QTableWidgetItem(k))
            self.stats_table.setItem(r, 1, QTableWidgetItem(v))
        self.stats_table.resizeColumnToContents(0)

    # ---- rows --------------------------------------------------------
    def set_rows(self, rows: list) -> None:
        self._rows = rows
        self._pending = {}
        self._update_edit_buttons()
        self._render_json()

        columns: list[str] = []
        seen: set[str] = set()
        has_scalar = False
        for row in rows:
            if isinstance(row, dict):
                for key in row:
                    if key not in seen:
                        seen.add(key)
                        columns.append(key)
            else:
                has_scalar = True
        if has_scalar and VALUE_COLUMN not in seen:
            columns.append(VALUE_COLUMN)
        self._columns = columns

        self.table.setUpdatesEnabled(False)
        self._filling = True
        try:
            self.table.clear()
            self.table.setColumnCount(len(columns))
            self.table.setHorizontalHeaderLabels(columns)
            self.table.setRowCount(len(rows))
            for r in range(len(rows)):
                self._fill_row(r)
            self.table.resizeColumnsToContents()
        finally:
            self._filling = False
            self.table.setUpdatesEnabled(True)

    def _render_json(self) -> None:
        self.json_view.setPlainText(json.dumps(self._rows, indent=2, ensure_ascii=False, default=str))

    def _cell_value(self, row: Any, col: str) -> Any:
        if isinstance(row, dict):
            return row.get(col)
        return row if col == VALUE_COLUMN else None

    def _is_editable_cell(self, r: int, col: str) -> bool:
        row = self._rows[r]
        return (
            isinstance(row, dict)
            and "id" in row
            and col != "id"
            and not col.startswith("_")
            and col not in self._readonly_fields
        )

    def _fill_row(self, r: int) -> None:
        row = self._rows[r]
        for c, col in enumerate(self._columns):
            item = QTableWidgetItem(_cell_text(self._cell_value(row, col)))
            if not self._is_editable_cell(r, col):
                item.setFlags(item.flags() & ~Qt.ItemIsEditable)
            self.table.setItem(r, c, item)

    # ---- editing -----------------------------------------------------
    def set_editable(self, enabled: bool) -> None:
        self._editable = bool(enabled)
        self._apply_edit_triggers()

    def set_readonly_fields(self, fields: list[str]) -> None:
        self._readonly_fields = set(fields or [])
        self._filling = True
        try:
            for r in range(len(self._rows)):
                for c, col in enumerate(self._columns):
                    item = self.table.item(r, c)
                    if item is None:
                        continue
                    flags = item.flags()
                    if self._is_editable_cell(r, col):
                        item.setFlags(flags | Qt.ItemIsEditable)
                    else:
                        item.setFlags(flags & ~Qt.ItemIsEditable)
        finally:
            self._filling = False

    def _apply_edit_triggers(self) -> None:
        if self._editable and not self._active:
            self.table.setEditTriggers(
                QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed
            )
        else:
            self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)

    def has_pending_edits(self) -> bool:
        return bool(self._pending)

    def _update_edit_buttons(self) -> None:
        n = len(self._pending)
        self.save_btn.setText(f"Save changes ({n})")
        for b in (self.save_btn, self.revert_btn):
            b.setVisible(n > 0)
            b.setEnabled(n > 0)

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        if self._filling:
            return
        r, c = item.row(), item.column()
        col = self._columns[c]
        if not self._is_editable_cell(r, col):
            return
        original = self._rows[r]
        new_val = _parse_edit(item.text(), original.get(col))
        doc = self._pending.get(r)
        if doc is None:
            doc = self._pending[r] = copy.deepcopy(original)
        doc[col] = new_val
        if doc == original:
            del self._pending[r]
        self._filling = True
        try:
            item.setText(_cell_text(new_val))
            changed = col in doc and (col not in original or doc[col] != original[col])
            item.setBackground(EDITED_BRUSH if changed else QBrush())
        finally:
            self._filling = False
        self._update_edit_buttons()

    def _emit_save(self) -> None:
        if not self._pending:
            return
        payload = [(r, self._rows[r], doc) for r, doc in sorted(self._pending.items())]
        self.save_requested.emit(payload)

    def _redraw_rows(self, indices: list[int]) -> None:
        self._filling = True
        try:
            for r in indices:
                self._fill_row(r)
        finally:
            self._filling = False

    def discard_edits(self) -> None:
        indices = list(self._pending)
        self._pending = {}
        self._redraw_rows(indices)
        self._update_edit_buttons()

    def commit_saved(self, saved: dict[int, dict]) -> None:
        for r, doc in saved.items():
            if 0 <= r < len(self._rows):
                self._rows[r] = doc
                self._pending.pop(r, None)
        self._redraw_rows([r for r in saved if 0 <= r < len(self._rows)])
        self._render_json()
        self._update_edit_buttons()

    # ---- activity ----------------------------------------------------
    def is_active(self) -> bool:
        return self._active

    def begin_activity(self, message: str) -> None:
        self.end_activity()
        self._active = True
        self._activity_started = time.monotonic()
        self._activity_text = message
        self.activity_label.setText(message)
        self.progress.setRange(0, 0)
        self.cancel_btn.setEnabled(True)
        self.cancel_btn.setText("Cancel")
        self._apply_edit_triggers()
        self._delay_timer.start()

    def _show_activity(self) -> None:
        if not self._active:
            return
        for w in self._activity_widgets:
            w.setVisible(True)
        self._refresh_elapsed()
        self._tick_timer.start()

    def _refresh_elapsed(self) -> None:
        self.elapsed_label.setText(f"{time.monotonic() - self._activity_started:.1f}s")

    def update_activity(self, stats: QueryStats) -> None:
        text = (
            f"{stats.request_charge:.2f} RU · {stats.round_trips} round trips"
            f" · {stats.documents_read} read"
        )
        if stats.documents_written:
            text += f" · {stats.documents_written} written"
        if stats.documents_deleted:
            text += f" · {stats.documents_deleted} deleted"
        self._activity_text = text
        self.activity_label.setText(text)

    def set_activity_progress(self, done: int, total: int) -> None:
        self.progress.setRange(0, max(total, 1))
        self.progress.setValue(min(done, max(total, 1)))

    def _on_cancel(self) -> None:
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.setText("Cancelling...")
        self.cancel_requested.emit()

    def end_activity(self) -> None:
        self._delay_timer.stop()
        self._tick_timer.stop()
        for w in self._activity_widgets:
            w.setVisible(False)
        self._active = False
        self._apply_edit_triggers()
