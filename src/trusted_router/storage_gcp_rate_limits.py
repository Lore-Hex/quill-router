"""Spanner-backed rate limit counter using transactional read-modify-write."""

from __future__ import annotations

import datetime as dt
from typing import Any

from trusted_router.storage_gcp_io import SpannerIO
from trusted_router.storage_models import RateLimitHit, utcnow
from trusted_router.storage_rate_limits import marker_entity_id, marker_row, marker_value


class SpannerRateLimits:
    def __init__(self, io: SpannerIO) -> None:
        self._io = io

    def hit(
        self,
        *,
        namespace: str,
        subject: str,
        limit: int,
        window_seconds: int,
        now: dt.datetime | None = None,
    ) -> RateLimitHit:
        now = now or utcnow()
        bucket = int(now.timestamp()) // window_seconds
        entity_id = f"{namespace}#{subject}#{bucket}"
        reset_epoch = (bucket + 1) * window_seconds

        def txn(transaction: Any) -> int:
            row = self._io.read_entity_tx(transaction, "rate_limit", entity_id, dict)
            count = int(row.get("count", 0)) + 1 if row else 1
            # The NUMERIC expires_at is load-bearing for retention: tr_entities'
            # ephemeral_expires_at generated column extracts it and the table's
            # ROW DELETION POLICY deletes the row one day later (issue #334;
            # scripts/deploy/migrate_entity_ttl.sh). The column is scoped
            # kind='rate_limit' AND bare-JSON-number (JSON_QUERY keeps quotes,
            # so strings never cast) — other kinds cannot opt in, by value or
            # by accident; extending TTL to a new kind means changing that DDL.
            self._io.write_entity_tx(
                transaction,
                "rate_limit",
                entity_id,
                {"count": count, "expires_at": reset_epoch},
            )
            return count

        count = self._io.database.run_in_transaction(txn)
        reset_at = dt.datetime.fromtimestamp(reset_epoch, dt.UTC).replace(microsecond=0)
        return RateLimitHit(
            allowed=count <= limit,
            limit=limit,
            remaining=max(limit - count, 0),
            reset_at=reset_at.isoformat().replace("+00:00", "Z"),
            retry_after_seconds=max(reset_epoch - int(now.timestamp()), 1),
        )

    def put_marker(
        self,
        *,
        namespace: str,
        subject: str,
        value: str,
        ttl_seconds: int,
        now: dt.datetime | None = None,
    ) -> None:
        # One blind keyed write. A marker is a rate_limit row with a numeric
        # expires_at, so the row deletion policy described in hit() removes
        # it a day after it expires; no other kind is TTL-eligible.
        self._io.write_entity(
            "rate_limit",
            marker_entity_id(namespace, subject),
            marker_row(value, ttl_seconds, now or utcnow()),
        )

    def get_marker(
        self, *, namespace: str, subject: str, now: dt.datetime | None = None,
    ) -> str | None:
        row = self._io.read_entity("rate_limit", marker_entity_id(namespace, subject), dict)
        return marker_value(row, now or utcnow())
