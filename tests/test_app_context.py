"""Unit tests for app.app_context."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from app.app_context import AppContext, ConnectionError_
from app.storage import Connection


def make_storage(connections=None, keys=None):
    storage = MagicMock()
    storage.load_connections.return_value = connections or []
    keys = keys or {}
    storage.get_key.side_effect = lambda conn_id: keys.get(conn_id)
    return storage


class TestInit:
    def test_loads_connections_on_construction(self):
        conn = Connection(id="1", name="Test", endpoint="https://x")
        storage = make_storage(connections=[conn])
        ctx = AppContext(storage)
        assert ctx.connections == [conn]


class TestReloadConnections:
    def test_refetches_from_storage(self):
        storage = make_storage(connections=[])
        ctx = AppContext(storage)
        conn = Connection(id="1", name="Test", endpoint="https://x")
        storage.load_connections.return_value = [conn]
        ctx.reload_connections()
        assert ctx.connections == [conn]


class TestGetConnection:
    def test_returns_matching_connection(self):
        conn = Connection(id="1", name="Test", endpoint="https://x")
        storage = make_storage(connections=[conn])
        ctx = AppContext(storage)
        assert ctx.get_connection("1") is conn

    def test_returns_none_when_missing(self):
        storage = make_storage(connections=[])
        ctx = AppContext(storage)
        assert ctx.get_connection("missing") is None


class TestGetBackend:
    def test_raises_when_connection_not_found(self):
        storage = make_storage(connections=[])
        ctx = AppContext(storage)
        with pytest.raises(ConnectionError_):
            ctx.get_backend("missing")

    def test_raises_when_no_key_stored(self):
        conn = Connection(id="1", name="Test", endpoint="https://x")
        storage = make_storage(connections=[conn], keys={})
        ctx = AppContext(storage)
        with pytest.raises(ConnectionError_):
            ctx.get_backend("1")

    def test_creates_and_caches_backend(self):
        conn = Connection(id="1", name="Test", endpoint="https://x")
        storage = make_storage(connections=[conn], keys={"1": "secret"})
        ctx = AppContext(storage)
        with patch("app.app_context.CosmosBackend") as backend_cls:
            backend_instance = MagicMock()
            backend_cls.return_value = backend_instance
            backend1 = ctx.get_backend("1")
            backend2 = ctx.get_backend("1")
            assert backend1 is backend_instance
            assert backend2 is backend_instance
            backend_cls.assert_called_once_with("https://x", "secret")

    def test_invalidate_backend_forces_recreation(self):
        conn = Connection(id="1", name="Test", endpoint="https://x")
        storage = make_storage(connections=[conn], keys={"1": "secret"})
        ctx = AppContext(storage)
        with patch("app.app_context.CosmosBackend") as backend_cls:
            backend_cls.side_effect = [MagicMock(), MagicMock()]
            first = ctx.get_backend("1")
            ctx.invalidate_backend("1")
            second = ctx.get_backend("1")
            assert first is not second
            assert backend_cls.call_count == 2

    def test_invalidate_unknown_connection_is_noop(self):
        storage = make_storage(connections=[])
        ctx = AppContext(storage)
        ctx.invalidate_backend("missing")  # should not raise


class TestGetBackendThreadSafety:
    def test_concurrent_calls_create_one_client(self):
        import threading
        import time

        conn = Connection(id="1", name="T", endpoint="https://x")
        ctx = AppContext(make_storage(connections=[conn], keys={"1": "k"}))
        created = []

        def slow_backend(endpoint, key):
            created.append(1)
            time.sleep(0.05)
            return MagicMock()

        results = []
        with patch("app.app_context.CosmosBackend", side_effect=slow_backend):
            threads = [threading.Thread(target=lambda: results.append(ctx.get_backend("1"))) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        assert len(created) == 1
        assert len({id(r) for r in results}) == 1
