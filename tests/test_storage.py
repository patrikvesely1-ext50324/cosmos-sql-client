"""Unit tests for app.storage."""
from __future__ import annotations

import json

import keyring
import keyring.errors
import pytest

from app.storage import Connection, Storage, Worksheet


class FakeKeyringBackend:
    """In-memory stand-in for the OS keyring so tests don't touch the real one."""

    def __init__(self):
        self._data: dict[tuple[str, str], str] = {}

    def set_password(self, service, username, password):
        self._data[(service, username)] = password

    def get_password(self, service, username):
        return self._data.get((service, username))

    def delete_password(self, service, username):
        key = (service, username)
        if key not in self._data:
            raise keyring.errors.PasswordDeleteError("not found")
        del self._data[key]


@pytest.fixture(autouse=True)
def fake_keyring(monkeypatch):
    backend = FakeKeyringBackend()
    monkeypatch.setattr(keyring, "set_password", backend.set_password)
    monkeypatch.setattr(keyring, "get_password", backend.get_password)
    monkeypatch.setattr(keyring, "delete_password", backend.delete_password)
    return backend


@pytest.fixture
def storage(tmp_path):
    return Storage(base_dir=tmp_path)


# ------------------------------------------------------------------ dataclasses
class TestConnectionDataclass:
    def test_round_trip(self):
        conn = Connection(id="1", name="My DB", endpoint="https://x", database="db", id_field_hint="pk")
        restored = Connection.from_dict(conn.to_dict())
        assert restored == conn

    def test_from_dict_defaults(self):
        conn = Connection.from_dict({"id": "1", "name": "n", "endpoint": "e"})
        assert conn.database == ""
        assert conn.id_field_hint == "id"


class TestWorksheetDataclass:
    def test_round_trip(self):
        ws = Worksheet(id="1", name="ws", filename="1.sql", connection_id="c", database="db", container="cont")
        restored = Worksheet.from_dict(ws.to_dict())
        assert restored == ws

    def test_from_dict_defaults(self):
        ws = Worksheet.from_dict({"id": "1", "name": "n", "filename": "1.sql"})
        assert ws.connection_id is None
        assert ws.database == ""
        assert ws.container == ""


# ------------------------------------------------------------------- connections
class TestStorageConnections:
    def test_load_connections_empty_when_no_file(self, storage):
        assert storage.load_connections() == []

    def test_add_and_load_connection(self, storage):
        conn = Connection(id="1", name="Test", endpoint="https://x")
        storage.add_or_update_connection(conn, key="secret-key")
        loaded = storage.load_connections()
        assert loaded == [conn]
        assert storage.get_key("1") == "secret-key"

    def test_add_without_key_does_not_store_key(self, storage):
        conn = Connection(id="1", name="Test", endpoint="https://x")
        storage.add_or_update_connection(conn, key=None)
        assert storage.get_key("1") is None

    def test_update_existing_connection(self, storage):
        conn = Connection(id="1", name="Test", endpoint="https://x")
        storage.add_or_update_connection(conn, key="k1")
        updated = Connection(id="1", name="Renamed", endpoint="https://x")
        storage.add_or_update_connection(updated, key=None)
        loaded = storage.load_connections()
        assert len(loaded) == 1
        assert loaded[0].name == "Renamed"

    def test_delete_connection_removes_entry_and_key(self, storage):
        conn = Connection(id="1", name="Test", endpoint="https://x")
        storage.add_or_update_connection(conn, key="k1")
        storage.delete_connection("1")
        assert storage.load_connections() == []
        assert storage.get_key("1") is None

    def test_delete_connection_missing_key_does_not_raise(self, storage):
        conn = Connection(id="1", name="Test", endpoint="https://x")
        storage.add_or_update_connection(conn, key=None)
        storage.delete_connection("1")  # no key was ever stored
        assert storage.load_connections() == []

    def test_new_connection_id_unique(self, storage):
        assert storage.new_connection_id() != storage.new_connection_id()


# -------------------------------------------------------------------- worksheets
class TestStorageWorksheets:
    def test_load_worksheets_empty_when_no_file(self, storage):
        assert storage.load_worksheets() == []

    def test_save_and_load_worksheet(self, storage):
        ws = Worksheet(id="1", name="ws1", filename="1.sql")
        storage.save_worksheet(ws, "SELECT * FROM Orders")
        loaded = storage.load_worksheets()
        assert len(loaded) == 1
        assert loaded[0].id == "1"
        assert storage.read_worksheet_text(loaded[0]) == "SELECT * FROM Orders"

    def test_save_worksheet_updates_existing(self, storage):
        ws = Worksheet(id="1", name="ws1", filename="1.sql")
        storage.save_worksheet(ws, "SELECT 1")
        ws.name = "renamed"
        storage.save_worksheet(ws, "SELECT 2")
        loaded = storage.load_worksheets()
        assert len(loaded) == 1
        assert loaded[0].name == "renamed"
        assert storage.read_worksheet_text(loaded[0]) == "SELECT 2"

    def test_read_worksheet_text_missing_file_returns_empty(self, storage):
        ws = Worksheet(id="1", name="ws1", filename="missing.sql")
        assert storage.read_worksheet_text(ws) == ""

    def test_delete_worksheet_removes_index_and_file(self, storage):
        ws = Worksheet(id="1", name="ws1", filename="1.sql")
        storage.save_worksheet(ws, "SELECT 1")
        storage.delete_worksheet("1")
        assert storage.load_worksheets() == []
        assert not (storage.worksheets_dir / "1.sql").exists()

    def test_new_worksheet_filename(self):
        assert Storage.new_worksheet_filename("abc") == "abc.sql"


# ------------------------------------------------------------- atomic writes
class TestAtomicWrites:
    def test_no_temp_files_left_after_saves(self, storage):
        storage.add_or_update_connection(Connection(id="1", name="n", endpoint="e"), key=None)
        storage.save_worksheet(Worksheet(id="1", name="ws", filename="1.sql"), "SELECT 1")
        leftovers = [p.name for p in storage.base_dir.iterdir() if p.suffix == ".tmp"]
        leftovers += [p.name for p in storage.worksheets_dir.iterdir() if p.suffix == ".tmp"]
        assert leftovers == []

    def test_failed_replace_keeps_original_file(self, storage, monkeypatch):
        storage.save_worksheet(Worksheet(id="1", name="ws", filename="1.sql"), "original")

        def boom(src, dst):
            raise OSError("disk full")

        monkeypatch.setattr("app.storage.os.replace", boom)
        with pytest.raises(OSError):
            storage.save_worksheet(Worksheet(id="1", name="ws", filename="1.sql"), "new")
        assert storage.read_worksheet_text(Worksheet(id="1", name="ws", filename="1.sql")) == "original"
        assert [p for p in storage.worksheets_dir.iterdir() if p.suffix == ".tmp"] == []


# ------------------------------------------------------------ corrupt files
class TestCorruptFiles:
    def test_corrupt_connections_json_is_moved_aside(self, storage):
        storage.connections_file.write_text("{not json", encoding="utf-8")
        assert storage.load_connections() == []
        assert not storage.connections_file.exists()
        backups = list(storage.base_dir.glob("connections.json.corrupt-*"))
        assert len(backups) == 1
        assert backups[0].read_text(encoding="utf-8") == "{not json"

    def test_wrong_shape_worksheets_json_is_moved_aside(self, storage):
        storage.worksheets_index_file.write_text('{"id": "1"}', encoding="utf-8")
        assert storage.load_worksheets() == []
        assert list(storage.base_dir.glob("worksheets.json.corrupt-*"))

    def test_bad_entries_are_skipped(self, storage):
        data = [
            {"id": "1", "name": "ok", "endpoint": "https://x"},
            {"id": "2", "name": "missing endpoint"},
            "not a dict",
        ]
        storage.connections_file.write_text(json.dumps(data), encoding="utf-8")
        loaded = storage.load_connections()
        assert [c.id for c in loaded] == ["1"]
        assert storage.connections_file.exists()


# ------------------------------------------------------------------- keyring
class TestKeyringErrors:
    def test_get_key_returns_none_on_keyring_error(self, storage, monkeypatch):
        def raise_error(service, username):
            raise keyring.errors.KeyringError("no backend")

        monkeypatch.setattr(keyring, "get_password", raise_error)
        assert storage.get_key("1") is None

    def test_add_or_update_raises_runtime_error_on_keyring_error(self, storage, monkeypatch):
        def raise_error(service, username, password):
            raise keyring.errors.KeyringError("no backend")

        monkeypatch.setattr(keyring, "set_password", raise_error)
        with pytest.raises(RuntimeError, match="keyring"):
            storage.add_or_update_connection(Connection(id="1", name="n", endpoint="e"), key="k")

    def test_delete_connection_ignores_keyring_error(self, storage, monkeypatch):
        storage.add_or_update_connection(Connection(id="1", name="n", endpoint="e"), key=None)

        def raise_error(service, username):
            raise keyring.errors.KeyringError("no backend")

        monkeypatch.setattr(keyring, "delete_password", raise_error)
        storage.delete_connection("1")
        assert storage.load_connections() == []
