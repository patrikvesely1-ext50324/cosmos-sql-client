"""Dialog for creating/editing a saved Cosmos DB connection."""
from __future__ import annotations

from typing import Optional

from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from app.cosmos_backend import CosmosBackend
from app.storage import Connection, Storage


class ConnectionDialog(QDialog):
    def __init__(self, storage: Storage, connection: Optional[Connection] = None, parent=None):
        super().__init__(parent)
        self.storage = storage
        self.connection = connection
        self.setWindowTitle("Edit Connection" if connection else "New Connection")
        self.setMinimumWidth(420)

        self.name_edit = QLineEdit(connection.name if connection else "")
        self.endpoint_edit = QLineEdit(connection.endpoint if connection else "https://<account>.documents.azure.com:443/")
        self.key_edit = QLineEdit()
        self.key_edit.setEchoMode(QLineEdit.Password)
        if connection:
            existing_key = storage.get_key(connection.id)
            if existing_key:
                self.key_edit.setText(existing_key)
        self.database_edit = QLineEdit(connection.database if connection else "")

        form = QFormLayout()
        form.addRow("Name:", self.name_edit)
        form.addRow("Endpoint URL:", self.endpoint_edit)
        form.addRow("Account Key:", self.key_edit)
        form.addRow("Default Database (optional):", self.database_edit)

        test_button = QPushButton("Test Connection")
        test_button.clicked.connect(self._test_connection)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(test_button)
        layout.addWidget(buttons)

    def _test_connection(self) -> None:
        endpoint = self.endpoint_edit.text().strip()
        key = self.key_edit.text().strip()
        if not endpoint or not key:
            QMessageBox.warning(self, "Test Connection", "Endpoint and key are required.")
            return
        try:
            backend = CosmosBackend(endpoint, key)
            backend.test_connection()
        except Exception as e:  # noqa: BLE001 - surface any SDK error to the user
            QMessageBox.critical(self, "Test Connection Failed", str(e))
            return
        QMessageBox.information(self, "Test Connection", "Connection succeeded.")

    def _on_accept(self) -> None:
        if not self.name_edit.text().strip():
            QMessageBox.warning(self, "New Connection", "Name is required.")
            return
        if not self.endpoint_edit.text().strip():
            QMessageBox.warning(self, "New Connection", "Endpoint URL is required.")
            return
        if not self.key_edit.text().strip():
            QMessageBox.warning(self, "New Connection", "Account key is required.")
            return
        self.accept()

    def result_connection(self) -> tuple[Connection, str]:
        conn_id = self.connection.id if self.connection else Storage.new_connection_id()
        conn = Connection(
            id=conn_id,
            name=self.name_edit.text().strip(),
            endpoint=self.endpoint_edit.text().strip(),
            database=self.database_edit.text().strip(),
        )
        return conn, self.key_edit.text().strip()
