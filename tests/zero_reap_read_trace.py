"""Verify the only permitted zero-reap read/admission trace deltas from parent/frozen main.

Every expected parent SQL string and every accepted zero-reap SQL string in this
module is frozen as an independent literal constant with no calls into live
production SQL builders. Any unapproved SQL, parameter, param_type or RPC-count
change fails closed.
"""
from __future__ import annotations

import copy
from typing import Any

PARENT_READ_AUTH_SQL = (
    "SELECT authorization_id, workspace_id, key_hash, reservation_id, "
    "model_id, provider, usage_type, estimated_microdollars, settled, "
    "created_at, payload, idempotency_fingerprint, finalization_outcome, "
    "finalized_cost_microdollars, started_at, heartbeat_seq, heartbeat_at, "
    "heartbeat_hash, selected_endpoint_id, delivered_usage, pricing_snapshot, "
    "stage_d_boot_kid, invocation_nonce, gateway_request_id "
    "FROM tr_gateway_authorization "
    "WHERE authorization_id=@authorization_id"
)
CURRENT_READ_AUTH_SQL = (
    "SELECT authorization_id, workspace_id, key_hash, reservation_id, "
    "model_id, provider, usage_type, estimated_microdollars, settled, "
    "created_at, payload, idempotency_fingerprint, finalization_outcome, "
    "finalized_cost_microdollars, started_at, heartbeat_seq, heartbeat_at, "
    "heartbeat_hash, selected_endpoint_id, delivered_usage, pricing_snapshot, "
    "stage_d_boot_kid, invocation_nonce, gateway_request_id, "
    "zero_reap_at, finalized_generation_id, lease_mark, lease_id "
    "FROM tr_gateway_authorization "
    "WHERE authorization_id=@authorization_id"
)

PARENT_ASYNC_ADMISSION_SQL = (
    "UPDATE tr_reservation SET terminal_at=NULL "
    "WHERE reservation_id=@rid AND authorization_id=@aid AND settled=false"
)
CURRENT_MEMORY_ZERO_REAP_ADMISSION_SQL = (
    "UPDATE tr_reservation SET terminal_at=NULL "
    "WHERE reservation_id=@rid AND authorization_id=@aid "
    "AND (settled=false OR EXISTS (SELECT 1 FROM tr_gateway_authorization "
    "WHERE authorization_id=@aid AND settled=true "
    "AND zero_reap_at IS NOT NULL AND finalized_generation_id IS NULL))"
)

PARENT_OUTBOX_COLUMNS = (
    "authorization_id",
    "intent_kind",
    "settle_origin",
    "reservation_id",
    "actual_cost_micro",
    "selected_endpoint_id",
    "model_id",
    "selected_usage_type",
    "settle_body",
    "status",
    "attempts",
    "last_error",
    "next_attempt_at",
    "lease_owner",
    "leased_until",
    "created_at",
    "updated_at",
    "terminal_at",
    "async_version",
    "workspace_id",
    "snapshot_hash",
    "payload_hash",
)
PARENT_OUTBOX_GET_SQL = (
    "SELECT "  # noqa: S608 - frozen literal column list
    + ", ".join(PARENT_OUTBOX_COLUMNS)
    + " FROM tr_settle_outbox WHERE authorization_id=@aid AND intent_kind=@kind"
)
CURRENT_MEMORY_OUTBOX_GET_SQL = (
    "SELECT "  # noqa: S608 - frozen literal column list
    + ", ".join(f"o.{col}" for col in PARENT_OUTBOX_COLUMNS)
    + ", a.settled, a.zero_reap_at, a.finalized_generation_id "
    "FROM tr_settle_outbox o "
    "LEFT JOIN tr_gateway_authorization a "
    "ON a.authorization_id=o.authorization_id "
    "WHERE o.authorization_id=@aid AND o.intent_kind=@kind"
)


def normalize_zero_reap_read_sql(sql: str, *, parameter_types: Any) -> tuple[str, bool]:
    """Strip ONLY the four added projected columns (two of the zero reap, lease_mark and lease_id) from the frozen read_gateway_authorization SQL."""
    _ = parameter_types
    if sql == CURRENT_READ_AUTH_SQL:
        return PARENT_READ_AUTH_SQL, True
    assert "zero_reap_at" not in sql and "finalized_generation_id" not in sql, (
        f"unexpected zero-reap column reference in SQL: {sql}"
    )
    return sql, False


def normalize_zero_reap_read_trace(
    trace: list[tuple[str, str, tuple[Any, ...], dict[str, Any]]],
    *,
    parameter_types: Any,
) -> tuple[list[tuple[str, str, tuple[Any, ...], dict[str, Any]]], int]:
    """Normalize ONLY read_gateway_authorization's four added projected columns, the
    zero reap's two, lease_mark and lease_id.

    Checks exact SQL, params keys, and param_types on every normalized read.
    Fails closed if any other call references zero_reap_at or finalized_generation_id.
    Never alters RPC counts or any other statement or parameter.
    """
    normalized: list[tuple[str, str, tuple[Any, ...], dict[str, Any]]] = []
    changed = 0
    for cls_name, method, args, kwargs in trace:
        if method == "execute_sql" and len(args) == 1 and isinstance(args[0], str):
            sql = args[0]
            if sql == CURRENT_READ_AUTH_SQL:
                assert set(kwargs) == {"params", "param_types"}, kwargs
                assert set(kwargs["params"]) == {"authorization_id"}, kwargs["params"]
                assert kwargs["param_types"] == {"authorization_id": parameter_types.STRING}, (
                    kwargs["param_types"]
                )
                normalized.append((cls_name, method, (PARENT_READ_AUTH_SQL,), copy.deepcopy(kwargs)))
                changed += 1
                continue
            assert "zero_reap_at" not in sql and "finalized_generation_id" not in sql, (
                f"unexpected zero-reap column reference in {cls_name}.{method}: {sql}"
            )
        elif method == "batch_update" and len(args) == 1:
            for entry in args[0]:
                stmt_sql = entry[0]
                assert "zero_reap_at" not in stmt_sql and "finalized_generation_id" not in stmt_sql, (
                    f"unexpected zero-reap column reference in batch_update: {stmt_sql}"
                )
        elif len(args) >= 1 and isinstance(args[0], str):
            assert "zero_reap_at" not in args[0] and "finalized_generation_id" not in args[0], (
                f"unexpected zero-reap column reference in {cls_name}.{method}: {args[0]}"
            )
        normalized.append((cls_name, method, args, kwargs))
    return normalized, changed


def normalize_zero_reap_memory_admission_trace(
    trace: list[tuple[str, str, tuple[Any, ...], dict[str, Any]]],
    *,
    parameter_types: Any,
) -> tuple[list[tuple[str, str, tuple[Any, ...], dict[str, Any]]], int]:
    """Normalize ONLY the frozen memory-handoff settle admission statement back to parent's SQL."""
    expected_types = {"rid": parameter_types.STRING, "aid": parameter_types.STRING}
    normalized: list[tuple[str, str, tuple[Any, ...], dict[str, Any]]] = []
    changed = 0
    for cls_name, method, args, kwargs in trace:
        if method == "batch_update" and len(args) == 1:
            entries = []
            for stmt_sql, params, types in args[0]:
                if stmt_sql == CURRENT_MEMORY_ZERO_REAP_ADMISSION_SQL:
                    assert set(params) == {"rid", "aid"} and types == expected_types
                    entries.append(
                        (PARENT_ASYNC_ADMISSION_SQL, copy.deepcopy(params), copy.deepcopy(types))
                    )
                    changed += 1
                else:
                    entries.append((stmt_sql, params, types))
            normalized.append((cls_name, method, (entries,), kwargs))
        elif (
            method == "execute_update"
            and len(args) == 1
            and args[0] == CURRENT_MEMORY_ZERO_REAP_ADMISSION_SQL
        ):
            assert set(kwargs.get("params", {})) == {"rid", "aid"}
            assert kwargs.get("param_types") == expected_types
            normalized.append(
                (cls_name, method, (PARENT_ASYNC_ADMISSION_SQL,), copy.deepcopy(kwargs))
            )
            changed += 1
        else:
            normalized.append((cls_name, method, args, kwargs))
    return normalized, changed


def normalize_zero_reap_memory_duplicate_trace(
    trace: list[tuple[str, str, tuple[Any, ...], dict[str, Any]]],
    *,
    parameter_types: Any,
) -> tuple[list[tuple[str, str, tuple[Any, ...], dict[str, Any]]], int]:
    """Normalize ONLY the frozen memory-handoff settle duplicate LEFT JOIN read back to parent's SQL."""
    expected_types = {"aid": parameter_types.STRING, "kind": parameter_types.STRING}
    normalized: list[tuple[str, str, tuple[Any, ...], dict[str, Any]]] = []
    changed = 0
    for cls_name, method, args, kwargs in trace:
        if (
            cls_name == "_FakeSnapshot"
            and method == "execute_sql"
            and len(args) == 1
            and args[0] == CURRENT_MEMORY_OUTBOX_GET_SQL
        ):
            assert set(kwargs) == {"params", "param_types"}, kwargs
            assert set(kwargs["params"]) == {"aid", "kind"}, kwargs["params"]
            assert kwargs["param_types"] == expected_types, kwargs["param_types"]
            normalized.append((cls_name, method, (PARENT_OUTBOX_GET_SQL,), copy.deepcopy(kwargs)))
            changed += 1
        else:
            normalized.append((cls_name, method, args, kwargs))
    return normalized, changed


# Shared field inventory for frozen-intent single-field correction tests
# (tests/test_zero_reap_settle_readers.py and tests/conformance/test_zero_reap_settle_native.py).
FROZEN_INTENT_INPUT_FIELDS: tuple[str, ...] = (
    "settle_origin",
    "reservation_id",
    "actual_cost_micro",
    "selected_endpoint_id",
    "model_id",
    "selected_usage_type",
    "settle_body",
)
FROZEN_INTENT_INVALID_INPUTS: tuple[tuple[str, Any], ...] = (
    ("selected_usage_type", None),
    ("settle_origin", "invalid-origin"),
    ("settle_body", "{not json"),
)
