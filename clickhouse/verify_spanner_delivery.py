"""Verify typed Spanner generation records reached ClickHouse exactly."""

from __future__ import annotations

import argparse
import collections
import dataclasses
import datetime as dt
import json
import os
from pathlib import Path
from typing import Any, Protocol

from clickhouse._spanner_role import database_role, open_database
from clickhouse.delivery_history import write_history
from clickhouse.ingest_operational_outbox import (
    OperationalOutboxRow,
    normalise_operational_event,
)
from clickhouse.local_clickhouse import ClickHouse
from clickhouse.operational_fingerprint import (
    activity_rows_by_generation,
    canonical_fingerprint,
)
from trusted_router.storage_gcp_operational_analytics_outbox import activity_payload
from trusted_router.storage_models import Generation

PROJECT = "quill-cloud-proxy"
SPANNER_INSTANCE = "trusted-router-nam6"
SPANNER_DATABASE = "trusted-router"
# Must match tr_generation.end_shard in scripts/deploy/migrate_generation_records.sh.
END_SHARDS = 16
_END_INDEX = "tr_generation_by_end"


class GenerationSource(Protocol):
    def fetch(
        self,
        *,
        start: dt.datetime,
        end: dt.datetime,
        limit: int,
    ) -> list[Generation]: ...


class SpannerGenerationSource:
    def __init__(
        self,
        *,
        project: str,
        instance: str,
        database: str,
        database_role: str | None = None,
    ) -> None:
        from google.cloud import spanner

        self._database = open_database(
            spanner.Client(project=project, disable_builtin_metrics=True).instance(instance),
            database,
            database_role,
        )

    @classmethod
    def from_database(cls, database: Any) -> SpannerGenerationSource:
        source = cls.__new__(cls)
        source._database = database
        return source

    def fetch(
        self,
        *,
        start: dt.datetime,
        end: dt.datetime,
        limit: int,
    ) -> list[Generation]:
        """The newest of [start, end), newest first and then by ID.

        Read by key ranges and not by a query, so nothing is left to a plan: the
        index gives the newest of each shard, and only those that are returned are
        read whole, by the primary key. All in one snapshot, so each is there.
        """
        from google.cloud.spanner_v1 import KeyRange, KeySet

        with self._database.snapshot(multi_use=True) as snapshot:
            ended: list[tuple[str, dt.datetime]] = []
            for shard in range(END_SHARDS):
                # The index has the newest first, so a range of it begins at the end.
                hour = KeyRange(start_open=[shard, end], end_closed=[shard, start])
                ended += [
                    (str(generation_id), terminal_at)
                    for generation_id, terminal_at in snapshot.read(
                        table="tr_generation",
                        index=_END_INDEX,
                        columns=("generation_id", "terminal_at"),
                        keyset=KeySet(ranges=[hour]),
                        limit=limit,
                    )
                ]
            ended.sort(key=lambda row: row[0])
            ended.sort(key=lambda row: row[1], reverse=True)
            newest = [generation_id for generation_id, _ in ended[:limit]]
            if not newest:
                return []
            bodies = dict(
                snapshot.read(
                    table="tr_generation",
                    columns=("generation_id", "payload"),
                    keyset=KeySet(keys=[[generation_id] for generation_id in newest]),
                )
            )
        return [_generation(str(bodies[generation_id])) for generation_id in newest]


def _generation(payload: str) -> Generation:
    value = json.loads(payload)
    if not isinstance(value, dict):
        raise RuntimeError("typed generation payload is not an object")
    known = {field.name for field in dataclasses.fields(Generation)}
    return Generation(**{key: item for key, item in value.items() if key in known})


def verify_delivery(
    source: GenerationSource,
    clickhouse: Any,
    *,
    start: dt.datetime,
    end: dt.datetime,
    limit: int,
) -> dict[str, Any]:
    generations = source.fetch(start=start, end=end, limit=limit)
    expected: dict[str, dict[str, Any]] = {}
    for generation in generations:
        [event] = normalise_operational_event(
            OperationalOutboxRow(
                shard=0,
                commit_ts=end,
                event_kind="activity",
                event_id=generation.id,
                payload=json.dumps(activity_payload(generation)),
            )
        )
        event.row.pop("ingest_version", None)
        expected[generation.id] = event.row
    stored = activity_rows_by_generation(clickhouse, list(expected))
    missing = sorted(set(expected) - set(stored))
    # One generation stored under two sort keys is double-counted by every
    # aggregate; report it rather than compare an arbitrary one of its rows.
    duplicated = sorted(gid for gid, rows in stored.items() if len(rows) > 1)
    actual = {gid: rows[0] for gid, rows in stored.items() if len(rows) == 1}
    mismatched: list[str] = []
    mismatch_fields: collections.Counter[str] = collections.Counter()
    for generation_id in sorted(set(expected) & set(actual)):
        expected_row = expected[generation_id]
        actual_row = actual[generation_id]
        if canonical_fingerprint(
            expected_row,
            surface="activity",
        ) == canonical_fingerprint(actual_row, surface="activity"):
            continue
        mismatched.append(generation_id)
        for field in set(expected_row) | set(actual_row):
            if canonical_fingerprint(
                {field: expected_row.get(field)},
                surface="activity",
            ) != canonical_fingerprint(
                {field: actual_row.get(field)},
                surface="activity",
            ):
                mismatch_fields[field] += 1
    return {
        "sampled": len(expected),
        "found": len(stored),
        "missing": len(missing),
        "mismatched": len(mismatched),
        "duplicated": len(duplicated),
        "missing_ids": missing[:20],
        "mismatched_ids": mismatched[:20],
        "duplicated_ids": duplicated[:20],
        "mismatch_fields": dict(sorted(mismatch_fields.items())),
        "ok": not missing and not mismatched and not duplicated,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=5000)
    parser.add_argument("--lookback-hours", type=int, default=24)
    parser.add_argument("--grace-seconds", type=int, default=120)
    parser.add_argument(
        "--history-file",
        type=Path,
        default=Path("/var/lib/tr-clickhouse-ingest/spanner-delivery.jsonl"),
    )
    args = parser.parse_args()
    if args.limit < 1 or args.lookback_hours < 1 or args.grace_seconds < 0:
        raise SystemExit("limit/lookback must be positive and grace cannot be negative")
    password = os.environ.get("CH_PASSWORD", "")
    if not password:
        raise SystemExit("CH_PASSWORD is required")
    end = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=args.grace_seconds)
    start = end - dt.timedelta(hours=args.lookback_hours)
    result = verify_delivery(
        SpannerGenerationSource(
            project=os.environ.get("GCP_PROJECT_ID", PROJECT),
            instance=os.environ.get("SPANNER_INSTANCE_ID", SPANNER_INSTANCE),
            database=os.environ.get("SPANNER_DATABASE_ID", SPANNER_DATABASE),
            database_role=database_role(),
        ),
        ClickHouse(password=password),
        start=start,
        end=end,
        limit=args.limit,
    )
    result["checked_at"] = dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z")
    result["window_start"] = start.isoformat().replace("+00:00", "Z")
    result["window_end"] = end.isoformat().replace("+00:00", "Z")
    write_history(args.history_file, result)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
