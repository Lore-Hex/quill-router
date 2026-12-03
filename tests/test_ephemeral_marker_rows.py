"""The row an ephemeral marker is written as (storage_rate_limits.py).

On Spanner the marker is a rate_limit row, deleted by the table's row deletion
policy a day after ``expires_at``. That policy reads ``expires_at`` through a
generated column that casts only a bare JSON integer (scripts/deploy/
migrate_entity_ttl.sh): a float or a string yields NULL and the row is never
deleted. So every backend must write a whole number of seconds.
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Any

from trusted_router.storage_gcp_io import SpannerIO
from trusted_router.storage_gcp_rate_limits import SpannerRateLimits
from trusted_router.storage_postgres import PostgresStore
from trusted_router.storage_rate_limits import marker_entity_id, marker_row

NOW = dt.datetime(2026, 12, 2, 10, 15, 30, 987654, tzinfo=dt.UTC)


def _bare_integer(row: dict[str, Any]) -> bool:
    encoded = json.dumps(row["expires_at"])
    return type(row["expires_at"]) is int and encoded.isdigit()


def test_the_row_carries_a_bare_integer_expiry() -> None:
    row = marker_row("open", 3600, NOW)
    assert _bare_integer(row)
    assert row == {"value": "open", "expires_at": int(NOW.timestamp()) + 3600}


def test_spanner_writes_one_keyed_rate_limit_row_with_an_integer_expiry() -> None:
    writes: list[tuple[str, str, Any]] = []

    def unused(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a marker write is one blind keyed write")

    io = SpannerIO(
        database=None, spanner_module=None, write_entity_batch=unused, read_entity_tx=unused,
        write_entity_tx=unused, write_entity=lambda kind, entity_id, body: writes.append((kind, entity_id, body)),
        read_entity=unused, list_entities=unused, delete_entities=unused, delete_entities_tx=unused,
    )
    SpannerRateLimits(io).put_marker(namespace="email_verify_breaker", subject="all", value="open",
                                     ttl_seconds=3600, now=NOW)
    assert len(writes) == 1
    kind, entity_id, body = writes[0]
    assert (kind, entity_id) == ("rate_limit", marker_entity_id("email_verify_breaker", "all"))
    assert _bare_integer(body)


def test_postgres_writes_one_keyed_rate_limit_row_with_an_integer_expiry() -> None:
    store: Any = PostgresStore.__new__(PostgresStore)
    writes: list[tuple[str, str, Any]] = []
    store._run_transaction = lambda operation: operation("conn")
    store._write_entity_tx = lambda _conn, kind, entity_id, body: writes.append((kind, entity_id, body))
    store.put_ephemeral_marker(namespace="email_verify_sent_to", subject="abc", value="x|y",
                               ttl_seconds=86400, now=NOW)
    assert len(writes) == 1
    kind, entity_id, body = writes[0]
    assert (kind, entity_id) == ("rate_limit", marker_entity_id("email_verify_sent_to", "abc"))
    assert _bare_integer(body)
