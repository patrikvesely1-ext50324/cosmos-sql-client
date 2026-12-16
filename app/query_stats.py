"""Per-statement execution statistics (RU charge, round trips, reads/writes)."""
from __future__ import annotations

import copy
import time
from dataclasses import dataclass, field
from typing import Mapping, Optional

REQUEST_CHARGE_HEADER = "x-ms-request-charge"
QUERY_METRICS_HEADER = "x-ms-documentdb-query-metrics"


def _parse_query_metrics(value: str) -> dict[str, str]:
    """Parse 'k1=v1;k2=v2' Cosmos query-metrics header into a dict."""
    out: dict[str, str] = {}
    for part in value.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


@dataclass
class QueryStats:
    request_charge: float = 0.0
    round_trips: int = 0
    documents_read: int = 0
    documents_written: int = 0
    documents_deleted: int = 0
    # Server-side documents scanned (from query metrics header, when available).
    retrieved_document_count: int = 0
    elapsed: float = 0.0
    started_at: float = field(default_factory=time.monotonic)

    def record_response(
        self,
        headers: Optional[Mapping[str, str]],
        *,
        read: int = 0,
        written: int = 0,
        deleted: int = 0,
    ) -> None:
        """Account for one round trip to Cosmos DB."""
        self.round_trips += 1
        self.documents_read += read
        self.documents_written += written
        self.documents_deleted += deleted
        if not headers:
            return
        lower = {str(k).lower(): v for k, v in headers.items()}
        try:
            self.request_charge += float(lower.get(REQUEST_CHARGE_HEADER) or 0)
        except (TypeError, ValueError):
            pass
        metrics = lower.get(QUERY_METRICS_HEADER)
        if metrics:
            try:
                self.retrieved_document_count += int(_parse_query_metrics(str(metrics)).get("retrievedDocumentCount", 0))
            except (TypeError, ValueError):
                pass

    def finish(self) -> None:
        self.elapsed = time.monotonic() - self.started_at

    def snapshot(self) -> "QueryStats":
        snap = copy.copy(self)
        snap.elapsed = time.monotonic() - self.started_at
        return snap

    def as_rows(self) -> list[tuple[str, str]]:
        return [
            ("Request charge", f"{self.request_charge:.2f} RU"),
            ("Round trips", str(self.round_trips)),
            ("Documents read", str(self.documents_read)),
            ("Documents written", str(self.documents_written)),
            ("Documents deleted", str(self.documents_deleted)),
            ("Server docs scanned", str(self.retrieved_document_count)),
            ("Elapsed", f"{self.elapsed:.2f}s"),
        ]

    def summary(self) -> str:
        parts = [f"{self.request_charge:.2f} RU", f"{self.round_trips} round trip(s)", f"{self.documents_read} read"]
        if self.documents_written:
            parts.append(f"{self.documents_written} written")
        if self.documents_deleted:
            parts.append(f"{self.documents_deleted} deleted")
        parts.append(f"{self.elapsed:.2f}s")
        return " · ".join(parts)
