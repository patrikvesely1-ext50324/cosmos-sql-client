"""Local persistence for saved connections and SQL worksheets.

Connection metadata is stored in a plain JSON file under the user's config
directory. The Cosmos DB account key itself is stored in the OS keyring
(Keychain / Windows Credential Manager / Secret Service) and never written
to disk in plaintext.
"""
from __future__ import annotations

import json
import platform
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import keyring

APP_NAME = "CosmosSqlClient"
KEYRING_SERVICE = "CosmosSqlClient"


def app_data_dir() -> Path:
    """Return (and create) the per-user application data directory."""
    system = platform.system()
    if system == "Darwin":
        base = Path.home() / "Library" / "Application Support" / APP_NAME
    elif system == "Windows":
        base = Path.home() / "AppData" / "Roaming" / APP_NAME
    else:
        base = Path.home() / ".config" / APP_NAME
    base.mkdir(parents=True, exist_ok=True)
    (base / "worksheets").mkdir(parents=True, exist_ok=True)
    return base


@dataclass
class Connection:
    id: str
    name: str
    endpoint: str
    database: str = ""
    id_field_hint: str = "id"

    def to_dict(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_dict(d: dict) -> "Connection":
        return Connection(
            id=d["id"],
            name=d["name"],
            endpoint=d["endpoint"],
            database=d.get("database", ""),
            id_field_hint=d.get("id_field_hint", "id"),
        )


@dataclass
class Worksheet:
    id: str
    name: str
    filename: str
    connection_id: Optional[str] = None
    database: str = ""
    container: str = ""
    updated_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_dict(d: dict) -> "Worksheet":
        return Worksheet(
            id=d["id"],
            name=d["name"],
            filename=d["filename"],
            connection_id=d.get("connection_id"),
            database=d.get("database", ""),
            container=d.get("container", ""),
            updated_at=d.get("updated_at", ""),
        )


class Storage:
    """Loads/saves connections.json and worksheets.json plus worksheet text files."""

    def __init__(self, base_dir: Optional[Path] = None):
        self.base_dir = base_dir or app_data_dir()
        self.connections_file = self.base_dir / "connections.json"
        self.worksheets_index_file = self.base_dir / "worksheets.json"
        self.worksheets_dir = self.base_dir / "worksheets"
        self.worksheets_dir.mkdir(parents=True, exist_ok=True)

    # ---------------------------------------------------------- connections
    def load_connections(self) -> list[Connection]:
        if not self.connections_file.exists():
            return []
        data = json.loads(self.connections_file.read_text(encoding="utf-8"))
        return [Connection.from_dict(d) for d in data]

    def save_connections(self, connections: list[Connection]) -> None:
        data = [c.to_dict() for c in connections]
        self.connections_file.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def add_or_update_connection(self, conn: Connection, key: Optional[str]) -> None:
        conns = self.load_connections()
        for i, c in enumerate(conns):
            if c.id == conn.id:
                conns[i] = conn
                break
        else:
            conns.append(conn)
        self.save_connections(conns)
        if key:
            keyring.set_password(KEYRING_SERVICE, conn.id, key)

    def delete_connection(self, conn_id: str) -> None:
        conns = [c for c in self.load_connections() if c.id != conn_id]
        self.save_connections(conns)
        try:
            keyring.delete_password(KEYRING_SERVICE, conn_id)
        except keyring.errors.PasswordDeleteError:
            pass

    def get_key(self, conn_id: str) -> Optional[str]:
        return keyring.get_password(KEYRING_SERVICE, conn_id)

    @staticmethod
    def new_connection_id() -> str:
        return uuid.uuid4().hex

    # ----------------------------------------------------------- worksheets
    def load_worksheets(self) -> list[Worksheet]:
        if not self.worksheets_index_file.exists():
            return []
        data = json.loads(self.worksheets_index_file.read_text(encoding="utf-8"))
        return [Worksheet.from_dict(d) for d in data]

    def _save_worksheets_index(self, worksheets: list[Worksheet]) -> None:
        data = [w.to_dict() for w in worksheets]
        self.worksheets_index_file.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def read_worksheet_text(self, ws: Worksheet) -> str:
        path = self.worksheets_dir / ws.filename
        if path.exists():
            return path.read_text(encoding="utf-8")
        return ""

    def save_worksheet(self, ws: Worksheet, text: str) -> None:
        ws.updated_at = datetime.now(timezone.utc).isoformat()
        path = self.worksheets_dir / ws.filename
        path.write_text(text, encoding="utf-8")
        worksheets = self.load_worksheets()
        for i, w in enumerate(worksheets):
            if w.id == ws.id:
                worksheets[i] = ws
                break
        else:
            worksheets.append(ws)
        self._save_worksheets_index(worksheets)

    def delete_worksheet(self, ws_id: str) -> None:
        worksheets = self.load_worksheets()
        remaining = []
        for w in worksheets:
            if w.id == ws_id:
                path = self.worksheets_dir / w.filename
                if path.exists():
                    path.unlink()
            else:
                remaining.append(w)
        self._save_worksheets_index(remaining)

    @staticmethod
    def new_worksheet_id() -> str:
        return uuid.uuid4().hex

    @staticmethod
    def new_worksheet_filename(ws_id: str) -> str:
        return f"{ws_id}.sql"
