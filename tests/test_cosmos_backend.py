"""Unit tests for app.cosmos_backend (Azure Cosmos SDK is mocked)."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from app.cosmos_backend import CosmosBackend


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


class TestQueryItems:
    def _stub_container(self, backend, items):
        cont_client = MagicMock()
        cont_client.query_items.return_value = iter(items)
        db_client = MagicMock()
        db_client.get_container_client.return_value = cont_client
        backend.client.get_database_client.return_value = db_client
        return cont_client

    def test_returns_all_items(self, backend):
        self._stub_container(backend, [{"id": "1"}, {"id": "2"}])
        result = backend.query_items("db", "cont", "SELECT * FROM c")
        assert result == [{"id": "1"}, {"id": "2"}]

    def test_respects_max_items(self, backend):
        self._stub_container(backend, [{"id": "1"}, {"id": "2"}, {"id": "3"}])
        result = backend.query_items("db", "cont", "SELECT * FROM c", max_items=2)
        assert result == [{"id": "1"}, {"id": "2"}]

    def test_passes_query_text_and_parameters(self, backend):
        cont_client = self._stub_container(backend, [])
        params = [{"name": "@x", "value": 1}]
        backend.query_items("db", "cont", "SELECT * FROM c WHERE c.x = @x", parameters=params)
        cont_client.query_items.assert_called_once_with(
            query="SELECT * FROM c WHERE c.x = @x",
            parameters=params,
            enable_cross_partition_query=True,
        )


class TestReplaceItem:
    def test_calls_replace_with_item_id(self, backend):
        cont_client = MagicMock()
        db_client = MagicMock()
        db_client.get_container_client.return_value = cont_client
        backend.client.get_database_client.return_value = db_client
        item = {"id": "1", "value": 2}
        backend.replace_item("db", "cont", item)
        cont_client.replace_item.assert_called_once_with(item="1", body=item)


class TestDeleteItem:
    def test_calls_delete_with_id_and_partition_key(self, backend):
        cont_client = MagicMock()
        db_client = MagicMock()
        db_client.get_container_client.return_value = cont_client
        backend.client.get_database_client.return_value = db_client
        backend.delete_item("db", "cont", "1", "partition-value")
        cont_client.delete_item.assert_called_once_with(item="1", partition_key="partition-value")


class TestConnection:
    def test_test_connection_lists_databases(self, backend):
        backend.client.list_databases.return_value = []
        backend.test_connection()
        backend.client.list_databases.assert_called_once()
