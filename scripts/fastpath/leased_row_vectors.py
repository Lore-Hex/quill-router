"""The statements by which Python writes each golden full record's rows.

For every case of full_record_vectors.py this runs the store's own
typed_finalize_leased_result with the arguments the settle path gave it, and
keeps the statements it hands to Spanner for the authorization, the
reservation and the generation, after the one that inserts the authorization
of a lease, whose id is LEASE-ID here as its envelope is ENVELOPE.
The record comparer's tests (fastpath/internal/auditor) run them against the
Spanner emulator, so its rules are held to what Python writes and not to what
the record says. tests/test_fastpath_full_record.py holds
fastpath/testdata/leased_rows_v1.json to this script.

    PYTHONPATH=src .venv/bin/python scripts/fastpath/leased_row_vectors.py
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, NoReturn
from unittest import mock

from google.cloud.spanner_v1 import param_types

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from trusted_router import storage_gcp_batch_dml  # noqa: E402
from trusted_router.storage_gcp import SpannerStore  # noqa: E402
from trusted_router.storage_gcp_request_records import (  # noqa: E402
    gateway_authorization_insert_statement,
)
from trusted_router.storage_models import GatewayAuthorization  # noqa: E402

OUTPUT = ROOT / "fastpath" / "testdata" / "leased_rows_v1.json"
ROW_TABLES = ("tr_gateway_authorization", "tr_reservation", "tr_generation")
# The store stamps a generation's retention time from its own clock, outside
# the record (docs/design/fast-admission-terminals.md, section 4.3).
TERMINAL_AT = "2026-10-14T12:00:05Z"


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


def _settle_statements(
    authorization_id: str, auth: GatewayAuthorization, call: dict[str, Any],
) -> list[dict[str, Any]]:
    handed: list[Any] = []

    def capture(_transaction: Any, statements: Any, _counts: Any, **_kwargs: Any) -> NoReturn:
        handed.extend(statements)
        raise _Captured

    store = SimpleNamespace(
        _param_types=param_types,
        _generation_records_enabled=True,
        _operational_analytics_outbox=None,
        _leased_key_usage_shard_count=lambda _key_hash: 1,
        _database=SimpleNamespace(run_in_transaction=lambda run, **_kwargs: run(None)),
        generation_store=SimpleNamespace(analytics_outbox=None),
        get_gateway_authorization=lambda wanted: auth if wanted == auth.id else None,
    )
    with mock.patch.object(storage_gcp_batch_dml, "execute_batch_dml", capture):
        try:
            SpannerStore.typed_finalize_leased_result(store, authorization_id, **call)  # type: ignore[arg-type]
        except _Captured:
            pass
    assert handed, "the settle handed Spanner nothing"
    rows = []
    for sql, params, types in handed:
        assert any(f" {table} " in sql for table in ROW_TABLES), sql
        statement = _statement(sql, params, types)
        if "INTO tr_generation " in sql:
            statement["params"]["terminal_at"]["value"] = TERMINAL_AT
        rows.append(statement)
    return rows


def cases() -> list[dict[str, Any]]:
    vectors = _full_record_vectors()
    result = []
    for case in vectors.cases():
        authorization_id, auth, call = vectors.finalize_by_case[case["name"]]
        created_at = dt.datetime.fromisoformat(auth.created_at.replace("Z", "+00:00"))
        result.append(
            {
                "name": case["name"],
                "authorize": _statement(
                    *gateway_authorization_insert_statement(
                        param_types, auth, created_at=created_at, lease_id="LEASE-ID",
                    ),
                ),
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
