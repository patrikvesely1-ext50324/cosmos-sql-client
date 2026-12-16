"""Shared runtime state for the app: loaded connections and cached backends."""
from __future__ import annotations

import threading
from typing import Optional

from app.cosmos_backend import CosmosBackend
from app.storage import Connection, Storage


class ConnectionError_(Exception):
    pass


class AppContext:
    def __init__(self, storage: Storage):
        self.storage = storage
        self.connections: list[Connection] = storage.load_connections()
        self._backends: dict[str, CosmosBackend] = {}
        self._lock = threading.Lock()
        self._conn_locks: dict[str, threading.Lock] = {}

    def reload_connections(self) -> None:
        self.connections = self.storage.load_connections()

    def get_connection(self, conn_id: str) -> Optional[Connection]:
        for c in self.connections:
            if c.id == conn_id:
                return c
        return None

    def get_backend(self, conn_id: str) -> CosmosBackend:
        # Global lock only guards the dicts; client construction (network I/O)
        # runs under a per-connection lock so other connections aren't blocked.
        with self._lock:
            backend = self._backends.get(conn_id)
            if backend:
                return backend
            conn_lock = self._conn_locks.setdefault(conn_id, threading.Lock())
        with conn_lock:
            with self._lock:
                backend = self._backends.get(conn_id)
            if backend:
                return backend
            conn = self.get_connection(conn_id)
            if not conn:
                raise ConnectionError_("Connection not found.")
            key = self.storage.get_key(conn_id)
            if not key:
                raise ConnectionError_(
                    f"No stored account key for connection '{conn.name}'. Edit the connection and re-enter the key."
                )
            backend = CosmosBackend(conn.endpoint, key)
            with self._lock:
                self._backends[conn_id] = backend
            return backend

    def invalidate_backend(self, conn_id: str) -> None:
        with self._lock:
            self._backends.pop(conn_id, None)
