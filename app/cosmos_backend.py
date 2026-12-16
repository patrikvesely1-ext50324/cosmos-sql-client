"""Thin wrapper around the Azure Cosmos DB SDK used by the SQL engine and UI."""
from __future__ import annotations

from typing import Any, Optional, TYPE_CHECKING

from azure.cosmos import CosmosClient, PartitionKey
from azure.cosmos.exceptions import CosmosHttpResponseError
from azure.core import MatchConditions

if TYPE_CHECKING:
    from app.worker import TaskContext


# Headers are captured with the SDK's per-call `response_hook` (invoked once per HTTP
# request, on the calling thread) rather than `client_connection.last_response_headers`,
# which is shared client state and racy when several worker threads share one client.
def _header_collector():
    headers: list = []
    return (lambda h, _result: headers.append(dict(h))), headers


def _record(ctx, headers: list, *, read: int = 0, written: int = 0, deleted: int = 0) -> None:
    """Record one stats entry per captured HTTP request; counts go on the first."""
    captured, headers[:] = list(headers), []
    if ctx is None:
        return
    for i, h in enumerate(captured or [None]):
        first = i == 0
        ctx.stats.record_response(
            h, read=read if first else 0, written=written if first else 0, deleted=deleted if first else 0
        )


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

    def get_partition_key_paths(
        self, database: str, container: str, *, ctx: Optional[TaskContext] = None
    ) -> list[str]:
        db = self.client.get_database_client(database)
        cont = db.get_container_client(container)
        hook, headers = _header_collector()
        props = cont.read(response_hook=hook)
        _record(ctx, headers)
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
        *,
        ctx: Optional[TaskContext] = None,
    ) -> list[dict]:
        cont = self.get_container_client(database, container)
        hook, headers = _header_collector()
        pages = cont.query_items(
            query=query_text,
            parameters=parameters or [],
            enable_cross_partition_query=True,
            populate_query_metrics=True,
            response_hook=hook,
        ).by_page()
        results: list[dict] = []
        while max_items is None or len(results) < max_items:
            page = next(pages, None)
            if page is None:
                break
            page = list(page)
            if max_items is not None:
                page = page[: max_items - len(results)]
            results.extend(page)
            _record(ctx, headers, read=len(page))
            if ctx:
                ctx.report_progress()
                ctx.check_cancelled()
        return results

    def read_item(
        self, database: str, container: str, item_id: str, partition_key: Any,
        *, ctx: Optional[TaskContext] = None,
    ) -> dict:
        cont = self.get_container_client(database, container)
        hook, headers = _header_collector()
        doc = cont.read_item(item=item_id, partition_key=partition_key, response_hook=hook)
        _record(ctx, headers, read=1)
        return doc

    def replace_item(
        self, database: str, container: str, item: dict,
        *, ctx: Optional[TaskContext] = None, etag: Optional[str] = None,
    ) -> dict:
        cont = self.get_container_client(database, container)
        hook, headers = _header_collector()
        kwargs: dict[str, Any] = {"response_hook": hook}
        if etag:
            kwargs.update(etag=etag, match_condition=MatchConditions.IfNotModified)
        result = cont.replace_item(item=item["id"], body=item, **kwargs)
        _record(ctx, headers, written=1)
        return result

    def delete_item(
        self, database: str, container: str, item_id: str, partition_key: Any,
        *, ctx: Optional[TaskContext] = None,
    ) -> None:
        cont = self.get_container_client(database, container)
        hook, headers = _header_collector()
        cont.delete_item(item=item_id, partition_key=partition_key, response_hook=hook)
        _record(ctx, headers, deleted=1)

    def test_connection(self) -> None:
        # Force a round trip so connection errors surface immediately.
        list(self.client.list_databases())
