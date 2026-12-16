"""Thin wrapper around the Azure Cosmos DB SDK used by the SQL engine and UI."""
from __future__ import annotations

from typing import Any, Iterable, Optional

from azure.cosmos import CosmosClient, PartitionKey
from azure.cosmos.exceptions import CosmosHttpResponseError


class CosmosBackend:
    def __init__(self, endpoint: str, key: str):
        self.endpoint = endpoint
        self.client = CosmosClient(endpoint, credential=key)

    # --------------------------------------------------------------- browse
    def list_databases(self) -> list[str]:
        return [db["id"] for db in self.client.list_databases()]

    def list_containers(self, database: str) -> list[str]:
        db = self.client.get_database_client(database)
        return [c["id"] for c in db.list_containers()]

    def get_partition_key_paths(self, database: str, container: str) -> list[str]:
        db = self.client.get_database_client(database)
        cont = db.get_container_client(container)
        props = cont.read()
        paths: list[str] = props.get("partitionKey", {}).get("paths", [])
        return [p.lstrip("/") for p in paths]

    def get_container_client(self, database: str, container: str):
        return self.client.get_database_client(database).get_container_client(container)

    # -------------------------------------------------------------- queries
    def query_items(
        self,
        database: str,
        container: str,
        query_text: str,
        parameters: Optional[list[dict]] = None,
        max_items: Optional[int] = None,
    ) -> list[dict]:
        cont = self.get_container_client(database, container)
        items_iter: Iterable[dict] = cont.query_items(
            query=query_text,
            parameters=parameters or [],
            enable_cross_partition_query=True,
        )
        results = []
        for i, item in enumerate(items_iter):
            if max_items is not None and i >= max_items:
                break
            results.append(item)
        return results

    def replace_item(self, database: str, container: str, item: dict) -> dict:
        cont = self.get_container_client(database, container)
        return cont.replace_item(item=item["id"], body=item)

    def delete_item(self, database: str, container: str, item_id: str, partition_key: Any) -> None:
        cont = self.get_container_client(database, container)
        cont.delete_item(item=item_id, partition_key=partition_key)

    def test_connection(self) -> None:
        # Force a round trip so connection errors surface immediately.
        list(self.client.list_databases())
