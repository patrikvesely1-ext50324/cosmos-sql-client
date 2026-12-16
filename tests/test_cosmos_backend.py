"""Unit tests for app.cosmos_backend (Azure Cosmos SDK is mocked)."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from azure.core import MatchConditions

from app.cosmos_backend import CosmosBackend
from app.query_stats import QueryStats
from app.worker import Cancelled


@pytest.fixture
def mock_client_cls():
    with patch("app.cosmos_backend.CosmosClient") as cls:
        yield cls


@pytest.fixture
def backend(mock_client_cls):
    return CosmosBackend("https://example", "key")


class TestConstruction:
    def test_creates_cosmos_client_with_endpoint_and_credential(self, mock_client_cls):
        CosmosBackend("https://example", "the-key")
        mock_client_cls.assert_called_once_with("https://example", credential="the-key")


class TestListDatabases:
    def test_returns_database_ids(self, backend):
        backend.client.list_databases.return_value = [{"id": "db1"}, {"id": "db2"}]
        assert backend.list_databases() == ["db1", "db2"]


class TestListContainers:
    def test_returns_container_ids(self, backend):
        db_client = MagicMock()
        db_client.list_containers.return_value = [{"id": "c1"}, {"id": "c2"}]
        backend.client.get_database_client.return_value = db_client
        assert backend.list_containers("db") == ["c1", "c2"]
        backend.client.get_database_client.assert_called_once_with("db")


class TestGetPartitionKeyPaths:
    def test_strips_leading_slash(self, backend):
        cont_client = MagicMock()
        cont_client.read.return_value = {"partitionKey": {"paths": ["/status", "/region"]}}
        db_client = MagicMock()
        db_client.get_container_client.return_value = cont_client
        backend.client.get_database_client.return_value = db_client
        assert backend.get_partition_key_paths("db", "cont") == ["status", "region"]

    def test_missing_partition_key_returns_empty(self, backend):
        cont_client = MagicMock()
        cont_client.read.return_value = {}
        db_client = MagicMock()
        db_client.get_container_client.return_value = cont_client
        backend.client.get_database_client.return_value = db_client
        assert backend.get_partition_key_paths("db", "cont") == []


class FakeCtx:
    def __init__(self, cancel_after_pages=None):
        self.stats = QueryStats()
        self.cancel_after_pages = cancel_after_pages
        self.progress = 0

    def report_progress(self):
        self.progress += 1

    def check_cancelled(self):
        if self.cancel_after_pages is not None and self.progress >= self.cancel_after_pages:
            raise Cancelled()


def _paged(pages, charge="2.5"):
    """Fake query_items: each page fetch fires response_hook like the SDK does."""
    calls = {"n": 0}

    def query_items(**kwargs):
        hook = kwargs["response_hook"]

        def gen():
            for page in pages:
                calls["n"] += 1
                hook({"x-ms-request-charge": charge}, page)
                yield iter(page)

        m = MagicMock()
        m.by_page.return_value = gen()
        return m

    return query_items, calls


class TestQueryItems:
    def _stub_container(self, backend, pages):
        cont_client = MagicMock()
        cont_client.query_items.side_effect, calls = _paged(pages)
        db_client = MagicMock()
        db_client.get_container_client.return_value = cont_client
        backend.client.get_database_client.return_value = db_client
        return cont_client, calls

    def test_returns_all_items(self, backend):
        self._stub_container(backend, [[{"id": "1"}], [{"id": "2"}]])
        assert backend.query_items("db", "cont", "SELECT * FROM c") == [{"id": "1"}, {"id": "2"}]

    def test_respects_max_items_and_stops_fetching(self, backend):
        _, calls = self._stub_container(backend, [[{"id": "1"}, {"id": "2"}], [{"id": "3"}], [{"id": "4"}]])
        ctx = FakeCtx()
        result = backend.query_items("db", "cont", "SELECT * FROM c", max_items=2, ctx=ctx)
        assert result == [{"id": "1"}, {"id": "2"}]
        assert calls["n"] == 1
        assert ctx.stats.documents_read == 2

    def test_passes_query_text_and_parameters(self, backend):
        cont_client, _ = self._stub_container(backend, [])
        params = [{"name": "@x", "value": 1}]
        backend.query_items("db", "cont", "SELECT * FROM c WHERE c.x = @x", parameters=params)
        kwargs = cont_client.query_items.call_args.kwargs
        assert kwargs["query"] == "SELECT * FROM c WHERE c.x = @x"
        assert kwargs["parameters"] == params
        assert kwargs["enable_cross_partition_query"] is True
        assert kwargs["populate_query_metrics"] is True

    def test_stats_accumulate_per_page(self, backend):
        self._stub_container(backend, [[{"id": "1"}, {"id": "2"}], [{"id": "3"}]])
        ctx = FakeCtx()
        backend.query_items("db", "cont", "SELECT * FROM c", ctx=ctx)
        assert ctx.stats.round_trips == 2
        assert ctx.stats.documents_read == 3
        assert ctx.stats.request_charge == pytest.approx(5.0)
        assert ctx.progress == 2

    def test_cancel_between_pages(self, backend):
        _, calls = self._stub_container(backend, [[{"id": "1"}], [{"id": "2"}], [{"id": "3"}]])
        ctx = FakeCtx(cancel_after_pages=1)
        with pytest.raises(Cancelled):
            backend.query_items("db", "cont", "SELECT * FROM c", ctx=ctx)
        assert calls["n"] == 1


class TestPointOps:
    def _cont(self, backend, **hook_headers):
        cont_client = MagicMock()

        def fire(**kwargs):
            kwargs["response_hook"]({"x-ms-request-charge": "1.5"}, None)
            return {"id": "1"}

        for name in ("read_item", "replace_item", "delete_item", "read"):
            getattr(cont_client, name).side_effect = fire
        db_client = MagicMock()
        db_client.get_container_client.return_value = cont_client
        backend.client.get_database_client.return_value = db_client
        return cont_client

    def test_replace_without_etag(self, backend):
        cont = self._cont(backend)
        ctx = FakeCtx()
        backend.replace_item("db", "c", {"id": "1"}, ctx=ctx)
        kwargs = cont.replace_item.call_args.kwargs
        assert "etag" not in kwargs and "match_condition" not in kwargs
        assert ctx.stats.documents_written == 1
        assert ctx.stats.request_charge == 1.5

    def test_replace_with_etag_uses_if_not_modified(self, backend):
        cont = self._cont(backend)
        backend.replace_item("db", "c", {"id": "1"}, etag="e1")
        kwargs = cont.replace_item.call_args.kwargs
        assert kwargs["etag"] == "e1"
        assert kwargs["match_condition"] == MatchConditions.IfNotModified

    def test_read_delete_and_pk_paths_record_stats(self, backend):
        self._cont(backend)
        ctx = FakeCtx()
        backend.read_item("db", "c", "1", "pk", ctx=ctx)
        backend.delete_item("db", "c", "1", "pk", ctx=ctx)
        backend.get_partition_key_paths("db", "c", ctx=ctx)
        s = ctx.stats
        assert (s.round_trips, s.documents_read, s.documents_deleted) == (3, 1, 1)


class TestConnection:
    def test_test_connection_lists_databases(self, backend):
        backend.client.list_databases.return_value = []
        backend.test_connection()
        backend.client.list_databases.assert_called_once()
