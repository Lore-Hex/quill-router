"""Drain tenant activity and synthetic metadata from Spanner to ClickHouse."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import logging
import os
import socket
import subprocess
import time
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Protocol

from clickhouse._sdnotify import sd_notify
from clickhouse._spanner_role import database_role, open_database

PROJECT = "quill-cloud-proxy"
SPANNER_INSTANCE = "trusted-router-nam6"
SPANNER_DATABASE = "trusted-router"
OUTBOX_TABLE = "tr_operational_analytics_outbox"
OUTBOX_SHARDS = 32
# Watermark used before the first acknowledged batch of a process: seeks from
# the start of every shard, i.e. the old full walk, exactly once.
_WATERMARK_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)

# The heartbeat this drain publishes for /status.json (see
# OutboxHeartbeatPublisher), read back by
# trusted_router.storage_gcp.SpannerStore.operational_analytics_outbox_freshness.
# It is one row in its own table, tr_operational_outbox_heartbeat
# (scripts/deploy/migrate_operational_outbox_heartbeat.sh), keyed by
# HEARTBEAT_ID. During the transition the drain ALSO writes the legacy generic
# tr_entities row (kind HEARTBEAT_KIND), unless it runs under a database role:
# a table-scoped role cannot write tr_entities. The control plane reads the
# newer of the two.
# These names are MIRRORED from trusted_router.operational_analytics_freshness
# by literal: this module cannot import trusted_router on the VM, because
# tr-clickhouse-operational-ingest.service sets no PYTHONPATH and `python -m`
# puts only /opt/tr-clickhouse on sys.path. tests/test_outbox_freshness_heartbeat.py
# pins the two copies equal.
HEARTBEAT_DEDICATED_TABLE = "tr_operational_outbox_heartbeat"
HEARTBEAT_TABLE = "tr_entities"
HEARTBEAT_KIND = "operational_outbox_heartbeat"
HEARTBEAT_ID = "spanner-poller"
HEARTBEAT_SCHEMA_VERSION = 1
HEARTBEAT_SCHEMA_VERSION_FIELD = "schema_version"
HEARTBEAT_OLDEST_LIVE_COMMIT_TS_FIELD = "oldest_live_commit_ts"
HEARTBEAT_OBSERVED_AT_FIELD = "observed_at"
HEARTBEAT_LAST_DELIVERY_AT_FIELD = "last_delivery_at"
HEARTBEAT_FETCHED_FIELD = "fetched"
HEARTBEAT_POLLER_FIELD = "poller"
# At most one heartbeat write per this many seconds. The control plane
# tolerates 180s (OUTBOX_HEARTBEAT_MAX_AGE_SECONDS, judged from the row's
# Spanner commit timestamp), so this is a bound on write cost, not on
# detection: the fast poll is 2s and the idle poll backs off to 30s, both well
# inside it. A dead poller shows on /status.json within 180s plus the plane's
# 60s per-process analytics status cache.
HEARTBEAT_MIN_INTERVAL_SECONDS = 15.0

ACTIVITY_COLUMNS = (
    "generation_id",
    "request_id",
    "tenant_id",
    "workspace_id",
    "key_id",
    "model",
    "requested_model",
    "provider",
    "provider_name",
    "app",
    "app_id",
    "tokens_prompt",
    "tokens_completion",
    "cached_input_tokens",
    "reasoning_tokens",
    "total_cost_microdollars",
    "app_markup_microdollars",
    "custom_model_markup_microdollars",
    "usage_type",
    "speed_tokens_per_second",
    "finish_reason",
    "status",
    "streamed",
    "usage_estimated",
    "elapsed_milliseconds",
    "first_token_milliseconds",
    "ttfb_milliseconds",
    "region",
    "user",
    "session_id",
    "http_referer",
    "app_categories",
    "tags",
    "created_at",
    "gateway_request_id",
    "synthetic",
    "client_source",
    "client_sdk",
    "client_sdk_version",
    "client_lang",
    "client_runtime",
    "client_os",
    "client_arch",
    "client_timeout_ms",
    "client_attempt",
    "client_prev_outcome",
    "client_prev_error_class",
    "client_prev_host",
    "client_prev_elapsed_ms",
    "client_since_first_ms",
    "client_stream",
    "client_failover_used",
)
ACTIVITY_OPTIONAL_DEFAULTS: dict[str, Any] = {
    "requested_model": "",
    "app_id": None,
    "app_markup_microdollars": 0,
    "custom_model_markup_microdollars": 0,
    "gateway_request_id": "",
    "synthetic": 0,
    "client_source": "none",
    "client_sdk": "",
    "client_sdk_version": "",
    "client_lang": "",
    "client_runtime": "",
    "client_os": "",
    "client_arch": "",
    "client_timeout_ms": None,
    "client_attempt": None,
    "client_prev_outcome": "",
    "client_prev_error_class": "",
    "client_prev_host": "",
    "client_prev_elapsed_ms": None,
    "client_since_first_ms": None,
    "client_stream": None,
    "client_failover_used": None,
}
ACTIVITY_BOOLEAN_COLUMNS = (
    "streamed",
    "usage_estimated",
    "synthetic",
    "client_stream",
    "client_failover_used",
)
SYNTHETIC_COLUMNS = (
    "id",
    "probe_type",
    "target",
    "target_url",
    "monitor_region",
    "status",
    "target_region",
    "latency_milliseconds",
    "ttfb_milliseconds",
    "dns_milliseconds",
    "tcp_connect_milliseconds",
    "tls_handshake_milliseconds",
    "gateway_processing_milliseconds",
    "connection_reused",
    "protocol",
    "http_status",
    "error_type",
    "provider",
    "model",
    "selected_provider",
    "selected_model",
    "generation_id",
    "attestation_digest",
    "source_commit",
    "cost_microdollars",
    "output_match",
    "created_at",
)

CLIENT_REQUEST_COLUMNS = (
    "event_id",
    "tenant_id",
    "key_id",
    "batch_id",
    "instance_id",
    "seq",
    "received_at",
    "created_at",
    "clock_skew_ms",
    "synthetic",
    "sdk",
    "sdk_version",
    "lang",
    "runtime",
    "os",
    "arch",
    "plane",
    "endpoint",
    "method",
    "streaming",
    "provider_pinned",
    "model",
    "final_outcome",
    "final_http_status",
    "final_host",
    "first_error_class",
    "error_source",
    "total_ms",
    "ttft_ms",
    "timeout_phase",
    "configured_timeout_ms",
    "attempt_count",
    "failover_used",
    "attempt_host",
    "attempt_outcome",
    "attempt_http_status",
    "attempt_error_class",
    "attempt_error_source",
    "attempt_should_retry",
    "attempt_retry_after_ms",
    "attempt_elapsed_ms",
    "attempt_ttfb_ms",
    "attempt_request_id",
    "attempt_moved",
    "sample_rate",
    "sample_reason",
    "tr_fault",
    "methodology_version",
)
CLIENT_COUNTER_COLUMNS = (
    "event_id",
    "tenant_id",
    "key_id",
    "instance_id",
    "bucket_start",
    "received_at",
    "synthetic",
    "sdk",
    "sdk_version",
    "level",
    "endpoint",
    "streaming",
    "host",
    "outcome",
    "error_class",
    "http_status_class",
    "timeout_phase",
    "timeout_floor_met",
    "provider_pinned",
    "requests",
    "attempts",
    "failover_used",
    "first_attempt_success",
    "total_ms_hist",
    "first_event_ms_hist",
    "tr_fault",
    "methodology_version",
)

EVENT_TABLES = {
    "activity": "activity_generations",
    "synthetic": "synthetic_probe_samples",
    "client_events": ("client_request_events", "client_minute_counters"),
    "client_request": "client_request_events",
    "client_counter": "client_minute_counters",
    "quarantine": "operational_outbox_quarantine",
}

log = logging.getLogger("trusted_router.operational_analytics_ingest")


@dataclass(frozen=True)
class OperationalOutboxRow:
    shard: int
    commit_ts: dt.datetime
    event_kind: str
    event_id: str
    payload: str

    @property
    def key(self) -> tuple[int, dt.datetime, str, str]:
        return (self.shard, self.commit_ts, self.event_kind, self.event_id)


@dataclass(frozen=True)
class CanonicalOperationalEvent:
    event_kind: str
    row: dict[str, Any]


@dataclass(frozen=True)
class DrainResult:
    fetched: int
    inserted: int
    rows_per_second: float
    quarantined: int = 0
    lag_seconds: float = 0.0


class OutboxSource(Protocol):
    def fetch(self, *, limit: int) -> list[OperationalOutboxRow]: ...

    def delete(self, rows: list[OperationalOutboxRow]) -> None: ...

    def oldest_commit_ts(self) -> dt.datetime | None: ...


class BatchWriter(Protocol):
    def insert(self, events: list[CanonicalOperationalEvent]) -> None: ...


def _utc(value: dt.datetime) -> dt.datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=dt.UTC)
    return value.astimezone(dt.UTC)


class SpannerOperationalOutboxSource:
    # The fine-grained-access role this source's sessions run as, or None for
    # the service account's database-wide access (clickhouse/_spanner_role.py).
    # A class default so a source built without __init__ is the role-less one.
    _database_role: str | None = None

    def __init__(
        self,
        *,
        project: str,
        instance: str,
        database: str,
        shard_count: int = OUTBOX_SHARDS,
        database_role: str | None = None,
    ) -> None:
        from google.cloud import spanner
        from google.cloud.spanner_v1 import param_types

        self._database = open_database(
            spanner.Client(project=project, disable_builtin_metrics=True).instance(instance),
            database,
            database_role,
        )
        self._database_role = database_role
        self._pt = param_types
        self._shard_count = shard_count
        # In-memory only: rows strictly below this timestamp have been deleted.
        # Ties may remain live. See fetch() for why a global floor is safe.
        self._after: dt.datetime | None = None

    def reset_scan_floors(self) -> None:
        self._after = None

    def fetch(self, *, limit: int) -> list[OperationalOutboxRow]:
        if limit < 1:
            return []
        # One statement, thirty-two key-range seeks, one watermark.
        #
        # This table churns: every drained row is deleted, and under the
        # database's version retention (seven days when this was written, one
        # day since 2026-11-29) each deleted row stays behind as
        # a dead version the storage layer must step over. The previous
        # unfiltered ``LIMIT @limit`` therefore walked garbage from the head of
        # the table on EVERY poll: SPANNER_SYS.QUERY_STATS_TOP_HOUR on
        # 2026-09-01 showed it at 0.207s CPU per execution to return ~2 rows,
        # 3,300 executions/hour -- ~690 CPU-seconds/hour, the single largest
        # load on the shared billing-plane instance, in the same hours the
        # authorize/settle path stalled for seconds. Measured in PROFILE mode
        # against the live table at the same moment: unfiltered 280ms CPU;
        # this statement with a warm watermark 24ms (19ms of it plan creation,
        # amortised by parameterisation); with the epoch watermark 297ms, i.e.
        # the cost is paid once per process start, not per poll.
        #
        # Why a single global watermark is safe: rows are consumed in global
        # commit_ts order (ORDER BY commit_ts across all shards, then LIMIT),
        # and each fetch is a strong snapshot read. Any row not yet visible
        # was committed after the snapshot and carries a larger commit_ts than
        # every row we have seen, so nothing live can sit below the largest
        # commit_ts we have deleted. ``>=`` keeps rows that share a commit
        # timestamp with the last deleted batch (one transaction, several
        # events) from being skipped when LIMIT cut through the tie; the ones
        # already deleted do not come back.
        #
        # The per-shard predicate is what turns the scan into seeks: the
        # primary key is (shard, commit_ts, ...), so ``shard IN UNNEST`` gives
        # one range per shard starting at the watermark. A plain
        # ``commit_ts >= @after`` alone is not a key prefix and would scan.
        #
        # An earlier per-shard loop of 32 statements per poll was itself the
        # largest query load (measured 2026-08-25); this keeps one statement.
        rows: list[OperationalOutboxRow] = []
        after = self._after or _WATERMARK_EPOCH
        try:
            with self._database.snapshot() as snapshot:
                values = snapshot.execute_sql(
                    # OUTBOX_TABLE is a module constant, not caller input.
                    "SELECT shard, commit_ts, event_kind, event_id, payload "  # noqa: S608
                    f"FROM {OUTBOX_TABLE} "
                    "WHERE shard IN UNNEST(@shards) AND commit_ts >= @after "
                    "ORDER BY commit_ts LIMIT @limit",
                    params={
                        "shards": list(range(self._shard_count)),
                        "after": after,
                        "limit": limit,
                    },
                    param_types={
                        "shards": self._pt.Array(self._pt.INT64),
                        "after": self._pt.TIMESTAMP,
                        "limit": self._pt.INT64,
                    },
                )
                rows.extend(
                    OperationalOutboxRow(
                        shard=int(row[0]),
                        commit_ts=_utc(row[1]),
                        event_kind=str(row[2]),
                        event_id=str(row[3]),
                        payload=str(row[4]),
                    )
                    for row in values
                )
        except Exception:
            self.reset_scan_floors()
            raise
        return rows

    def delete(self, rows: list[OperationalOutboxRow]) -> None:
        if not rows:
            return
        from google.cloud.spanner_v1 import KeySet

        try:
            with self._database.batch() as batch:
                batch.delete(OUTBOX_TABLE, KeySet(keys=[list(row.key) for row in rows]))
        except Exception:
            self.reset_scan_floors()
            raise
        # Advance only after the delete committed: a failed insert never
        # reaches here, so a row that was fetched but not acknowledged stays
        # above the watermark and is fetched again.
        newest = max(_utc(row.commit_ts) for row in rows)
        if self._after is None or newest > self._after:
            self._after = newest

    def publish_heartbeat(self, body: str) -> None:
        """Upsert the heartbeat row(s), each in its own small transaction.

        Never inside the drain's fetch/insert/delete: the heartbeat is advisory
        and a failure to write it must not undo, delay, or retry a delivery.
        ``INSERT OR UPDATE`` DML so the first write and every later one are the
        same statement, and ``PENDING_COMMIT_TIMESTAMP()`` so ``updated_at``
        is the commit itself -- the one statement on its table in each
        transaction, so the same-table trap does not apply.

        The dedicated table is written first. The legacy tr_entities row is
        written after it, in a transaction of its own, unless this source runs
        under a database role. The two writes are independent: either may fail
        without stopping the other (a dedicated table that does not exist yet
        must not cost the control plane its legacy heartbeat, and a failed
        legacy write must not cost it the dedicated one). A legacy failure is
        logged here and swallowed; a dedicated failure is re-raised after the
        legacy attempt, so the publisher logs ``heartbeat_failed`` for it.
        """

        def dedicated(transaction: Any) -> None:
            transaction.execute_update(
                # HEARTBEAT_DEDICATED_TABLE is a module constant, not caller input.
                f"INSERT OR UPDATE INTO {HEARTBEAT_DEDICATED_TABLE} "  # noqa: S608
                "(id, body, updated_at) "
                "VALUES (@id, @body, PENDING_COMMIT_TIMESTAMP())",
                params={"id": HEARTBEAT_ID, "body": body},
                param_types={"id": self._pt.STRING, "body": self._pt.STRING},
            )

        def legacy(transaction: Any) -> None:
            transaction.execute_update(
                # HEARTBEAT_TABLE is a module constant, not caller input.
                f"INSERT OR UPDATE INTO {HEARTBEAT_TABLE} "  # noqa: S608
                "(kind, id, body, updated_at) "
                "VALUES (@kind, @id, @body, PENDING_COMMIT_TIMESTAMP())",
                params={"kind": HEARTBEAT_KIND, "id": HEARTBEAT_ID, "body": body},
                param_types={
                    "kind": self._pt.STRING,
                    "id": self._pt.STRING,
                    "body": self._pt.STRING,
                },
            )

        dedicated_error: Exception | None = None
        try:
            self._database.run_in_transaction(dedicated)
        except Exception as exc:
            dedicated_error = exc
        if self._database_role is None:
            try:
                self._database.run_in_transaction(legacy)
            except Exception:
                log.exception("operational_analytics_outbox.legacy_heartbeat_failed")
        if dedicated_error is not None:
            raise dedicated_error

    def oldest_commit_ts(self) -> dt.datetime | None:
        """The live outbox head, seeking each shard from the committed-delete floor.

        A failure here does NOT reset the scan floor. The floor records deletes
        that committed, and a head read that could not complete says nothing
        about them; only ``fetch``/``delete`` -- the path whose own failure can
        leave a fetched-but-unacknowledged row -- may clear it. The heartbeat
        publisher calls this after every pass, so resetting on its failure
        would turn one slow advisory read into the epoch-watermark full walk
        on the next drain.
        """
        oldest: dt.datetime | None = None
        with self._database.snapshot(multi_use=True) as snapshot:
            for shard in range(self._shard_count):
                params: dict[str, Any] = {"shard": shard}
                param_types = {"shard": self._pt.INT64}
                predicate = "WHERE shard=@shard"
                if self._after is not None:
                    # fetch() returns global commit_ts order, so this
                    # committed-delete floor is valid for every shard.
                    predicate += " AND commit_ts >= @floor"
                    params["floor"] = self._after
                    param_types["floor"] = self._pt.TIMESTAMP
                values = list(
                    snapshot.execute_sql(
                        "SELECT commit_ts FROM tr_operational_analytics_outbox "  # noqa: S608
                        f"{predicate} ORDER BY commit_ts LIMIT 1",
                        params=params,
                        param_types=param_types,
                    )
                )
                if values:
                    candidate = _utc(values[0][0])
                    oldest = candidate if oldest is None else min(oldest, candidate)
        return oldest


class ClickHouseInsertError(RuntimeError):
    """A ClickHouse target did not accept a complete logical batch."""


class ClickHouseOperationalWriter:
    """Inserts a batch into one ClickHouse endpoint via clickhouse-client.

    `host`/`port`/`secure` default to unset, and an unset connection flag is
    omitted from argv entirely rather than passed as a default. That is what
    keeps a writer constructed the historical way — password/user/database
    only — emitting the byte-identical command it always did, talking to the
    node on this machine. A drain with one configured endpoint therefore
    behaves exactly as it did before remote endpoints existed.
    """

    def __init__(
        self,
        *,
        password: str,
        database: str = "tr",
        user: str = "tr",
        host: str = "",
        port: int = 0,
        secure: bool = False,
        timeout_seconds: float | None = None,
    ) -> None:
        self._password = password
        self._database = database
        # The user was hardcoded to "tr" while the database was already a
        # parameter, so this class silently only worked on the GCP cluster.
        # The AWS-EU node authenticates as "default" into database "default"
        # (its schema is applied unqualified), so a drain pointed at it failed
        # authentication on the very first insert -- after the rows had been
        # read, which is the worst place to discover a credential mismatch.
        self._user = user
        self._host = host
        self._port = port
        self._secure = secure
        # None means "wait forever", which is what the local writer has always
        # done and what it keeps doing. A REMOTE endpoint needs a finite bound:
        # a node that completes the TCP handshake and then stalls -- a wedged
        # server, a silently blackholed path -- would otherwise hang
        # subprocess.run indefinitely, freezing the whole sweep inside a daemon
        # that still looks alive while the outbox grows behind it.
        self._timeout_seconds = timeout_seconds

    def insert(self, events: list[CanonicalOperationalEvent]) -> None:
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for event in events:
            grouped[event.event_kind].append(event.row)
        for event_kind, rows in grouped.items():
            table = EVENT_TABLES.get(event_kind)
            if table is None:
                raise ValueError(f"unsupported operational event kind: {event_kind}")
            if not isinstance(table, str):
                raise ValueError(
                    f"operational event kind must be expanded before insert: {event_kind}"
                )
            payload = "\n".join(
                json.dumps(row, separators=(",", ":"), sort_keys=True) for row in rows
            ).encode("utf-8")
            command = ["/usr/bin/clickhouse-client"]
            # Omitted, not defaulted: see the class docstring. With no host,
            # port or TLS configured this list is exactly what it has always
            # been, so the single-node deployment is untouched.
            if self._host:
                command += ["--host", self._host]
            if self._port:
                command += ["--port", str(self._port)]
            if self._secure:
                command.append("--secure")
            command += [
                "--user",
                self._user,
                "--database",
                self._database,
                "--query",
                f"INSERT INTO {table} FORMAT JSONEachRow",
            ]
            env = os.environ.copy()
            env["CLICKHOUSE_PASSWORD"] = self._password
            try:
                result = subprocess.run(  # noqa: S603 - fixed executable and table allowlist.
                    command,
                    input=payload,
                    env=env,
                    # Do not inherit the daemon's cwd.  The systemd unit must
                    # keep /opt/tr-clickhouse as WorkingDirectory so `python
                    # -m` can import the installed package, but an installer
                    # rotating that tree must not make every future child die
                    # before clickhouse-client can process its arguments.
                    cwd="/",
                    capture_output=True,
                    check=False,
                    timeout=self._timeout_seconds,
                )
            except subprocess.TimeoutExpired as exc:
                # Raising is the point: the caller must not reach its DELETE,
                # so the rows stay queued and the next sweep retries them.
                raise ClickHouseInsertError(
                    f"ClickHouse {event_kind} insert to "
                    f"{self._host or 'localhost'} timed out after "
                    f"{self._timeout_seconds}s"
                ) from exc
            except OSError as exc:
                # Includes exec failures such as a missing binary.  Keep these
                # distinguishable from source, normalisation and DELETE errors
                # so the Postgres daemon's liveness bound only counts a writer
                # that is actually unable to deliver.
                raise ClickHouseInsertError(
                    f"ClickHouse {event_kind} insert could not start: {exc}"
                ) from exc
            if result.returncode != 0:
                detail = result.stderr.decode("utf-8", errors="replace")[:1000]
                raise ClickHouseInsertError(f"ClickHouse {event_kind} insert failed: {detail}")


def _event_id(tenant_id: str, batch_id: str, kind: str, index: int) -> str:
    value = f"{tenant_id}:{batch_id}:{kind}:{index}"
    return hashlib.sha256(value.encode()).hexdigest()


def _object(value: Any, *, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"client_events {field} is not a JSON object")
    return value


def _objects(value: Any, *, field: str) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ValueError(f"client_events {field} is not a JSON array")
    return [_object(item, field=f"{field}[{index}]") for index, item in enumerate(value)]


def _required(payload: dict[str, Any], field: str) -> Any:
    try:
        return payload[field]
    except KeyError:
        raise ValueError(f"client_events payload missing required field: {field}") from None


def _retry_value(value: Any) -> str:
    if value is True:
        return "true"
    if value is False:
        return "false"
    if value == "true" or value == "false":
        return str(value)
    return "absent"


def expand_client_events_payload(
    payload: dict[str, Any],
    commit_ts: dt.datetime,
) -> list[CanonicalOperationalEvent]:
    """Expand one validated beacon POST into ClickHouse request/counter rows."""

    if _required(payload, "schema_version") != 1:
        raise ValueError("client_events schema_version must be 1")
    tenant_id = str(_required(payload, "tenant_id"))
    key_id = str(_required(payload, "key_id"))
    batch_id = str(_required(payload, "batch_id"))
    instance_id = str(_required(payload, "instance_id"))
    received_at = _required(payload, "received_at")
    clock_skew_ms = int(_required(payload, "clock_skew_ms"))
    synthetic = int(bool(_required(payload, "synthetic")))
    seq = int(_required(payload, "seq"))
    sdk = _object(_required(payload, "sdk"), field="sdk")
    sdk_name = str(_required(sdk, "name"))
    sdk_version = str(_required(sdk, "version"))
    ingest_version = _utc(commit_ts).isoformat()
    common = {
        "tenant_id": tenant_id,
        "key_id": key_id,
        "instance_id": instance_id,
        "received_at": received_at,
        "synthetic": synthetic,
        "sdk": sdk_name,
        "sdk_version": sdk_version,
    }
    result: list[CanonicalOperationalEvent] = []
    for index, event in enumerate(_objects(_required(payload, "events"), field="events")):
        attempts = _objects(_required(event, "attempts"), field=f"events[{index}].attempts")
        if not attempts:
            raise ValueError(f"client_events events[{index}].attempts is empty")
        error_classes = [
            "" if attempt.get("error_class") is None else str(attempt["error_class"])
            for attempt in attempts
        ]
        error_sources = [
            "" if attempt.get("error_source") is None else str(attempt["error_source"])
            for attempt in attempts
        ]
        row = {
            "event_id": _event_id(tenant_id, batch_id, "r", index),
            **common,
            "batch_id": batch_id,
            "seq": seq,
            "created_at": _required(event, "created_at"),
            "clock_skew_ms": clock_skew_ms,
            "lang": str(_required(sdk, "lang")),
            "runtime": str(_required(sdk, "runtime")),
            "os": str(_required(sdk, "os")),
            "arch": str(_required(sdk, "arch")),
            "plane": _required(event, "plane"),
            "endpoint": _required(event, "endpoint"),
            "method": _required(event, "method"),
            "streaming": int(bool(_required(event, "streaming"))),
            "provider_pinned": int(bool(_required(event, "provider_pinned"))),
            "model": "" if event.get("model") is None else str(event["model"]),
            "final_outcome": _required(event, "final_outcome"),
            "final_http_status": int(event.get("final_http_status") or 0),
            "final_host": str(_required(attempts[-1], "host")),
            "first_error_class": next((value for value in error_classes if value), ""),
            "error_source": next((value for value in error_sources if value), ""),
            "total_ms": int(_required(event, "total_ms")),
            "ttft_ms": event.get("ttft_ms"),
            "timeout_phase": _required(event, "timeout_phase"),
            "configured_timeout_ms": event.get("configured_timeout_ms"),
            "attempt_count": len(attempts),
            "failover_used": int(bool(_required(event, "failover_used"))),
            "attempt_host": [str(_required(attempt, "host")) for attempt in attempts],
            "attempt_outcome": [str(_required(attempt, "outcome")) for attempt in attempts],
            "attempt_http_status": [int(attempt.get("http_status") or 0) for attempt in attempts],
            "attempt_error_class": error_classes,
            "attempt_error_source": error_sources,
            "attempt_should_retry": [
                _retry_value(attempt.get("should_retry")) for attempt in attempts
            ],
            "attempt_retry_after_ms": [
                int(attempt.get("retry_after_ms") or 0) for attempt in attempts
            ],
            "attempt_elapsed_ms": [int(_required(attempt, "elapsed_ms")) for attempt in attempts],
            "attempt_ttfb_ms": [int(attempt.get("ttfb_ms") or 0) for attempt in attempts],
            "attempt_request_id": [
                "" if attempt.get("request_id") is None else str(attempt["request_id"])
                for attempt in attempts
            ],
            "attempt_moved": [int(bool(_required(attempt, "moved"))) for attempt in attempts],
            "sample_rate": float(_required(event, "sample_rate")),
            "sample_reason": _required(event, "sample_reason"),
            "tr_fault": int(bool(_required(event, "tr_fault"))),
            "methodology_version": int(_required(event, "methodology_version")),
            "ingest_version": ingest_version,
        }
        result.append(CanonicalOperationalEvent(event_kind="client_request", row=row))
    for index, counter in enumerate(_objects(_required(payload, "counters"), field="counters")):
        row = {
            "event_id": _event_id(tenant_id, batch_id, "c", index),
            **common,
            "bucket_start": _required(counter, "bucket_start"),
            "level": _required(counter, "level"),
            "endpoint": _required(counter, "endpoint"),
            "streaming": int(bool(_required(counter, "streaming"))),
            "host": _required(counter, "host"),
            "outcome": _required(counter, "outcome"),
            "error_class": ("" if counter.get("error_class") is None else counter["error_class"]),
            "http_status_class": _required(counter, "http_status_class"),
            "timeout_phase": _required(counter, "timeout_phase"),
            "timeout_floor_met": int(bool(_required(counter, "timeout_floor_met"))),
            "provider_pinned": int(bool(_required(counter, "provider_pinned"))),
            "requests": int(_required(counter, "requests")),
            "attempts": int(_required(counter, "attempts")),
            "failover_used": int(_required(counter, "failover_used")),
            "first_attempt_success": int(_required(counter, "first_attempt_success")),
            "total_ms_hist": _object(
                _required(counter, "total_ms_hist"),
                field=f"counters[{index}].total_ms_hist",
            ),
            "first_event_ms_hist": _object(
                _required(counter, "first_event_ms_hist"),
                field=f"counters[{index}].first_event_ms_hist",
            ),
            "tr_fault": int(bool(_required(counter, "tr_fault"))),
            "methodology_version": int(_required(counter, "methodology_version")),
            "ingest_version": ingest_version,
        }
        result.append(CanonicalOperationalEvent(event_kind="client_counter", row=row))
    if not result:
        raise ValueError("client_events payload has no events or counters")
    return result


def normalise_operational_event(
    row: OperationalOutboxRow,
) -> list[CanonicalOperationalEvent]:
    raw = json.loads(row.payload)
    if not isinstance(raw, dict):
        raise ValueError("operational outbox payload is not a JSON object")
    if row.event_kind == "client_events":
        try:
            return expand_client_events_payload(raw, row.commit_ts)
        except (TypeError, ValueError) as exc:
            raise ValueError(str(exc)) from None
    allowed: tuple[str, ...]
    required: tuple[str, ...]
    if row.event_kind == "activity":
        allowed = ACTIVITY_COLUMNS
        required = tuple(
            column for column in ACTIVITY_COLUMNS if column not in ACTIVITY_OPTIONAL_DEFAULTS
        )
    elif row.event_kind == "synthetic":
        allowed = SYNTHETIC_COLUMNS
        required = SYNTHETIC_COLUMNS
    else:
        raise ValueError(f"unsupported operational event kind: {row.event_kind}")
    missing = [column for column in required if column not in raw]
    if missing:
        raise ValueError(f"{row.event_kind} payload missing required fields: {', '.join(missing)}")
    canonical: dict[str, Any] = {}
    for column in allowed:
        value = raw.get(column)
        if row.event_kind == "activity" and value is None:
            default = ACTIVITY_OPTIONAL_DEFAULTS.get(column)
            if default is not None:
                value = default
        if row.event_kind == "activity" and column in ACTIVITY_BOOLEAN_COLUMNS:
            if value is not None:
                value = int(bool(value))
        canonical[column] = value
    canonical["ingest_version"] = _utc(row.commit_ts).isoformat()
    return [CanonicalOperationalEvent(event_kind=row.event_kind, row=canonical)]


def quarantine_event(
    row: OperationalOutboxRow,
    exc: ValueError,
    *,
    now: dt.datetime | None = None,
) -> CanonicalOperationalEvent:
    return CanonicalOperationalEvent(
        event_kind="quarantine",
        row={
            "shard": row.shard,
            "commit_ts": _utc(row.commit_ts).isoformat(),
            "event_kind": row.event_kind,
            "event_id": row.event_id,
            "payload": row.payload,
            "reason": str(exc)[:500],
            "quarantined_at": _utc(now or dt.datetime.now(dt.UTC)).isoformat(),
        },
    )


def drain_once(
    source: OutboxSource,
    writer: BatchWriter,
    *,
    batch_size: int,
) -> DrainResult:
    try:
        rows = source.fetch(limit=batch_size)
        if not rows:
            return DrainResult(fetched=0, inserted=0, rows_per_second=0.0)
        lag_seconds = _lag_seconds(min(row.commit_ts for row in rows))
        events: list[CanonicalOperationalEvent] = []
        quarantined = 0
        for row in rows:
            try:
                events.extend(normalise_operational_event(row))
            except ValueError as exc:
                events.append(quarantine_event(row, exc))
                quarantined += 1
        started = time.monotonic()
        writer.insert(events)
        source.delete(rows)
        elapsed = max(time.monotonic() - started, 0.000_001)
        return DrainResult(
            fetched=len(rows),
            inserted=len(events) - quarantined,
            rows_per_second=len(events) / elapsed,
            quarantined=quarantined,
            lag_seconds=lag_seconds,
        )
    except Exception:
        if isinstance(source, SpannerOperationalOutboxSource):
            source.reset_scan_floors()
        raise


def _lag_seconds(oldest: dt.datetime | None) -> float:
    if oldest is None:
        return 0.0
    return max(0.0, (dt.datetime.now(dt.UTC) - _utc(oldest)).total_seconds())


def heartbeat_body(
    *,
    oldest_live_commit_ts: dt.datetime | None,
    observed_at: dt.datetime,
    last_delivery_at: dt.datetime | None,
    fetched: int,
    poller: str,
) -> str:
    """The heartbeat row's JSON body, exactly as the control plane parses it."""

    def stamp(value: dt.datetime | None) -> str | None:
        return None if value is None else _utc(value).isoformat()

    return json.dumps(
        {
            HEARTBEAT_SCHEMA_VERSION_FIELD: HEARTBEAT_SCHEMA_VERSION,
            HEARTBEAT_OLDEST_LIVE_COMMIT_TS_FIELD: stamp(oldest_live_commit_ts),
            HEARTBEAT_OBSERVED_AT_FIELD: stamp(observed_at),
            HEARTBEAT_LAST_DELIVERY_AT_FIELD: stamp(last_delivery_at),
            HEARTBEAT_FETCHED_FIELD: int(fetched),
            HEARTBEAT_POLLER_FIELD: poller,
        },
        separators=(",", ":"),
        sort_keys=True,
    )


def _now_utc() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


class OutboxHeartbeatPublisher:
    """Tell /status.json what this drain last saw, at most once per interval.

    The control plane used to answer "how old is the oldest undelivered row?"
    by reading every shard's head itself, and that read walks the deleted-row
    garbage the drain leaves behind (823-957 ms of Spanner CPU per call in
    production, once per instance per minute). This process already knows the
    answer: after a pass, ``oldest_commit_ts()`` seeks each shard from the
    committed-delete watermark, and a pass that fetched nothing saw an empty
    outbox and needs no read at all. So the drain publishes, and the plane
    reads one row.

    Runs AFTER ``drain_once`` returned, so a pass that raised publishes
    nothing: the heartbeat then ages past the plane's maximum and the page
    says ``poller_stale``, which is the truth. Nothing in ``after_pass``
    raises -- a heartbeat that cannot be written is logged, and the next pass
    drains exactly as it would have.
    """

    def __init__(
        self,
        source: SpannerOperationalOutboxSource,
        *,
        min_interval_seconds: float = HEARTBEAT_MIN_INTERVAL_SECONDS,
        monotonic: Any = time.monotonic,
        now: Any = _now_utc,
        poller: str | None = None,
    ) -> None:
        self._source = source
        self._min_interval_seconds = max(0.0, min_interval_seconds)
        self._monotonic = monotonic
        self._now = now
        self._poller = poller or f"{socket.gethostname()}:{os.getpid()}"
        self._last_attempt: float | None = None
        self._last_delivery_at: dt.datetime | None = None

    def after_pass(self, result: DrainResult) -> bool:
        """Publish for a completed pass; ``True`` only when a row was written.

        Delivery time is recorded on every pass with rows -- ``drain_once``
        returned, so the insert and the delete both committed -- even when
        the rate limit skips the write, so the next heartbeat carries it.
        """
        if result.fetched:
            self._last_delivery_at = self._now()
        elapsed = None if self._last_attempt is None else self._monotonic() - self._last_attempt
        if elapsed is not None and elapsed < self._min_interval_seconds:
            return False
        # Stamped before the attempt: a Spanner that rejects every write must
        # not turn into one exception traceback per 2s poll.
        self._last_attempt = self._monotonic()
        try:
            # An empty fetch IS the observation: the strong snapshot saw no
            # live row in any shard, so the head is None and the lag 0, and
            # there is nothing to seek for.
            oldest = None if result.fetched == 0 else self._source.oldest_commit_ts()
            body = heartbeat_body(
                oldest_live_commit_ts=oldest,
                observed_at=self._now(),
                last_delivery_at=self._last_delivery_at,
                fetched=result.fetched,
                poller=self._poller,
            )
            self._source.publish_heartbeat(body)
        except Exception:
            log.exception("operational_analytics_outbox.heartbeat_failed")
            return False
        return True


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", default=os.environ.get("GCP_PROJECT_ID", PROJECT))
    parser.add_argument(
        "--spanner-instance",
        default=os.environ.get("SPANNER_INSTANCE_ID", SPANNER_INSTANCE),
    )
    parser.add_argument(
        "--spanner-database",
        default=os.environ.get("SPANNER_DATABASE_ID", SPANNER_DATABASE),
    )
    parser.add_argument("--shards", type=int, default=OUTBOX_SHARDS)
    parser.add_argument("--batch-size", type=int, default=5000)
    parser.add_argument("--poll-seconds", type=float, default=2.0)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    password = os.environ.get("CH_PASSWORD", "")
    if not password:
        raise SystemExit("CH_PASSWORD is required")
    source = SpannerOperationalOutboxSource(
        project=args.project,
        instance=args.spanner_instance,
        database=args.spanner_database,
        shard_count=args.shards,
        database_role=database_role(),
    )
    writer = ClickHouseOperationalWriter(password=password)
    heartbeat = OutboxHeartbeatPublisher(source)
    # Idle backoff: the poll interval doubles while the outbox stays empty
    # (cap 30s) and snaps back to fast the moment work appears. Combined with
    # the single-statement fetch this takes the idle cost from 64 statements
    # per ~1.5s to one statement per 30s. Lag is measured from the batch in
    # hand: an empty outbox HAS no lag, and the per-cycle 32-statement
    # watermark this replaces was the single largest query load on the
    # production Spanner instance (measured 2026-08-25).
    idle_delay = max(0.1, args.poll_seconds)
    sd_notify("READY=1")
    while True:
        sd_notify("WATCHDOG=1")
        result = drain_once(source, writer, batch_size=max(1, args.batch_size))
        heartbeat.after_pass(result)
        if result.fetched:
            log.info(
                "operational_analytics_outbox.metrics rows=%d rows_per_second=%.3f "
                "drain_lag_seconds=%.3f quarantined=%d",
                result.inserted,
                result.rows_per_second,
                result.lag_seconds,
                result.quarantined,
            )
        if args.once:
            return 0
        if result.fetched == 0:
            time.sleep(idle_delay)
            idle_delay = min(idle_delay * 2, 30.0)
        else:
            idle_delay = max(0.1, args.poll_seconds)
            # A steady trickle must not turn partial batches into a busy loop.
            # Full batches still drain immediately to catch up with a backlog.
            if result.fetched < max(1, args.batch_size):
                time.sleep(idle_delay)


if __name__ == "__main__":
    raise SystemExit(main())
