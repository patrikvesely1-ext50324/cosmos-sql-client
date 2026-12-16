"""Widget that displays query results either as a table or as raw JSON."""
from __future__ import annotations

import json
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)


def _cell_text(value: Any) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


class ResultsWidget(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._rows: list[dict] = []

        self.table = QTableWidget()
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setSortingEnabled(False)

        self.json_view = QPlainTextEdit()
        self.json_view.setReadOnly(True)
        self.json_view.setLineWrapMode(QPlainTextEdit.NoWrap)

        self.stack = QStackedWidget()
        self.stack.addWidget(self.table)
        self.stack.addWidget(self.json_view)

        self.table_btn = QPushButton("Table")
        self.table_btn.setCheckable(True)
        self.table_btn.setChecked(True)
        self.json_btn = QPushButton("Raw JSON")
        self.json_btn.setCheckable(True)
        self.table_btn.clicked.connect(lambda: self._switch(0))
        self.json_btn.clicked.connect(lambda: self._switch(1))

        self.status_label = QLabel("")

        toolbar = QHBoxLayout()
        toolbar.addWidget(self.table_btn)
        toolbar.addWidget(self.json_btn)
        toolbar.addStretch(1)
        toolbar.addWidget(self.status_label)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(toolbar)
        layout.addWidget(self.stack)

    def _switch(self, index: int) -> None:
        self.stack.setCurrentIndex(index)
        self.table_btn.setChecked(index == 0)
        self.json_btn.setChecked(index == 1)

    def clear(self) -> None:
        self.set_rows([])
        self.status_label.setText("")

    def set_status(self, text: str) -> None:
        self.status_label.setText(text)

    def set_rows(self, rows: list[dict]) -> None:
        self._rows = rows
        self.json_view.setPlainText(json.dumps(rows, indent=2, ensure_ascii=False))

        columns: list[str] = []
        for row in rows:
            for key in row.keys():
                if key not in columns:
                    columns.append(key)

        self.table.clear()
        self.table.setColumnCount(len(columns))
        self.table.setHorizontalHeaderLabels(columns)
        self.table.setRowCount(len(rows))
        for r, row in enumerate(rows):
            for c, col in enumerate(columns):
                item = QTableWidgetItem(_cell_text(row.get(col)))
                item.setFlags(item.flags() & ~Qt.ItemIsEditable)
                self.table.setItem(r, c, item)
        self.table.resizeColumnsToContents()

    def rows(self) -> list[dict]:
        return self._rows
