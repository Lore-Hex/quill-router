"""The statements by which Python writes each golden full record's rows.

For every case of full_record_vectors.py this runs the store's own
_authorize_gateway_leased, then typed_finalize_leased_result with the arguments
the settle path gave it, and keeps the statements they hand to Spanner: the
authorization's and its reservation's inserts, and the settle's for the two and
the generation. The lease's id is LEASE-ID here as its envelope is ENVELOPE.
The record comparer's tests (fastpath/internal/auditor) run them against the
Spanner emulator, so its rules are held to what Python writes and not to what
the record says. tests/test_fastpath_full_record.py holds
fastpath/testdata/leased_rows_v1.json to this script.

    PYTHONPATH=src .venv/bin/python scripts/fastpath/leased_row_vectors.py
"""

from __future__ import annotations

import copy
import datetime as dt
import importlib.util
import json
import sys
import uuid
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, NoReturn
from unittest import mock

from google.cloud.spanner_v1 import param_types

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from trusted_router import (  # noqa: E402
    storage_gcp_batch_dml,
    storage_gcp_counter_dml,
    storage_gcp_request_records,
)
from trusted_router.storage_gcp import SpannerStore  # noqa: E402
from trusted_router.storage_models import GatewayAuthorization  # noqa: E402

OUTPUT = ROOT / "fastpath" / "testdata" / "leased_rows_v1.json"
ROW_TABLES = ("tr_gateway_authorization", "tr_reservation", "tr_generation")
# The store stamps a generation's retention time from its own clock, outside
# the record (docs/design/fast-admission-terminals.md, section 4.3).
TERMINAL_AT = "2026-10-14T12:00:05Z"
EXPIRES_AT = dt.datetime(2026, 10, 14, 12, 35, tzinfo=dt.UTC)


class _Captured(Exception):
    pass


def _full_record_vectors() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "full_record_vectors_for_rows", Path(__file__).with_name("full_record_vectors.py"),
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _statement(sql: str, params: dict[str, Any], types: dict[str, Any]) -> dict[str, Any]:
    def plain(value: Any) -> Any:
        if isinstance(value, dt.datetime):
            return value.astimezone(dt.UTC).isoformat().replace("+00:00", "Z")
        assert value is None or isinstance(value, (str, int, bool)), value
        return value

    return {
        "sql": sql,
        "params": {
            name: {"type": types[name].code.name, "value": plain(value)} for name, value in params.items()
        },
    }


def _handed_to_spanner(run: Callable[[SimpleNamespace], Any]) -> list[dict[str, Any]]:
    """The batch that run, given a store, hands Spanner. Nothing is sent."""
    handed: list[Any] = []

    def capture(_transaction: Any, statements: Any, _counts: Any, **_kwargs: Any) -> NoReturn:
        handed.extend(statements)
        raise _Captured

    database = SimpleNamespace(run_in_transaction=lambda txn, **_kwargs: txn(None), snapshot=nullcontext)
    with mock.patch.object(storage_gcp_batch_dml, "execute_batch_dml", capture):
        try:
            run(SimpleNamespace(_param_types=param_types, _database=database))
        except _Captured:
            pass
    assert handed, "the store handed Spanner nothing"
    for sql, _params, _types in handed:
        assert any(f" {table} " in sql for table in ROW_TABLES), sql
    return [_statement(*statement) for statement in handed]


def _authorize_statements(auth: GatewayAuthorization) -> list[dict[str, Any]]:
    """A first attempt, whose key no reservation has and whose lease admits."""
    def build(authorization_id: str, reservation_id: str) -> GatewayAuthorization:
        assert (authorization_id, reservation_id) == (auth.id, auth.credit_reservation_id)
        return copy.deepcopy(auth)

    def authorize(store: SimpleNamespace) -> None:
        store.request_record_write_mode = "typed"
        SpannerStore._authorize_gateway_leased(
            store,  # type: ignore[arg-type]
            build_authorization=build,
            authorization_id=auth.id,
            workspace_id=auth.workspace_id,
            key_hash=auth.key_hash,
            idempotency_key=auth.idempotency_key,
            idempotency_fingerprint=auth.idempotency_fingerprint,
            reservation_usage_type=str(auth.usage_type),
            expires_at=EXPIRES_AT,
            fastpath_envelope=str(auth.fastpath_envelope),
            fastpath_end_of_life=auth.fastpath_end_of_life,
            fastpath_lease_id="LEASE-ID",
            created_at=dt.datetime.fromisoformat(auth.created_at.replace("Z", "+00:00")),
            window_decision=None,
        )

    with (
        mock.patch.object(uuid, "uuid4", lambda: auth.credit_reservation_id),
        mock.patch.object(storage_gcp_counter_dml, "read_reservation_by_idempotency", lambda *_args: None),
        mock.patch.object(storage_gcp_request_records, "check_lease_admit_tx", lambda *_args, **_kwargs: None),
    ):
        return _handed_to_spanner(authorize)


def _settle_statements(
    authorization_id: str, auth: GatewayAuthorization, call: dict[str, Any],
) -> list[dict[str, Any]]:
    def settle(store: SimpleNamespace) -> None:
        store._generation_records_enabled = True
        store._operational_analytics_outbox = None
        store._leased_key_usage_shard_count = lambda _key_hash: 1
        store.generation_store = SimpleNamespace(analytics_outbox=None)
        store.get_gateway_authorization = lambda wanted: auth if wanted == auth.id else None
        SpannerStore.typed_finalize_leased_result(store, authorization_id, **call)  # type: ignore[arg-type]

    rows = _handed_to_spanner(settle)
    for statement in rows:
        if "INTO tr_generation " in statement["sql"]:
            statement["params"]["terminal_at"]["value"] = TERMINAL_AT
    return rows


def cases() -> list[dict[str, Any]]:
    vectors = _full_record_vectors()
    result = []
    for case in vectors.cases():
        authorization_id, auth, call = vectors.finalize_by_case[case["name"]]
        result.append(
            {
                "name": case["name"],
                "authorize": _authorize_statements(auth),
                "settle": _settle_statements(authorization_id, auth, call),
            }
        )
    return result


def render() -> str:
    """One JSON case per line so a diff shows only the cases that changed."""
    lines = [json.dumps(case, sort_keys=True, separators=(",", ":")) for case in cases()]
    return "[\n" + ",\n".join(lines) + "\n]\n"


if __name__ == "__main__":
    OUTPUT.write_text(render(), encoding="utf-8")
    print(f"wrote {OUTPUT.relative_to(ROOT)}")
