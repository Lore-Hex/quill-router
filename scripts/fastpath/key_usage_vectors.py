"""How Python books a leased settle's usage on its key's counters.

The shard that takes it (leased_key_usage_shard), and the statements
release_key sends for a settle that held nothing: the first matches a row whose
windows are all current, and the second, sent when the first finds none, starts
the windows that are over. The fast path's settle writer
(fastpath/internal/store/settlewrite.go) makes the same writes, and its tests
hold the two to one result on the Spanner emulator.
tests/test_fastpath_full_record.py holds fastpath/testdata/key_usage_v1.json to
this script.

    PYTHONPATH=src .venv/bin/python scripts/fastpath/key_usage_vectors.py
"""

from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path
from typing import Any

from google.cloud.spanner_v1 import param_types

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from trusted_router.spend_windows import window_floors  # noqa: E402
from trusted_router.storage_gcp_counter_dml import release_key  # noqa: E402
from trusted_router.storage_gcp_counters import leased_key_usage_shard  # noqa: E402

OUTPUT = ROOT / "fastpath" / "testdata" / "key_usage_v1.json"
# A Wednesday, so that the day, the week and the month begin on three days.
NOW = dt.datetime(2026, 10, 14, 12, 0, 5, tzinfo=dt.UTC)
KEY_HASH = "key-vec-1"
MICRO = 200


class _FindsNoRow:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def execute_update(self, sql: str, *, params: dict[str, Any], param_types: dict[str, Any]) -> int:
        self.sent.append({
            "sql": sql,
            "params": {
                name: {
                    "type": param_types[name].code.name,
                    "value": value.isoformat().replace("+00:00", "Z") if isinstance(value, dt.datetime) else value,
                }
                for name, value in params.items()
            },
        })
        return 0


def _statements(book_to_byok: bool) -> list[dict[str, Any]]:
    transaction = _FindsNoRow()
    release_key(
        transaction, param_types, KEY_HASH, 0, MICRO,
        book_to_byok=book_to_byok, window_floors=window_floors(NOW), shard=0,
    )
    return transaction.sent


def render() -> str:
    vectors = {
        "now": NOW.isoformat().replace("+00:00", "Z"),
        "key_hash": KEY_HASH,
        "micro": MICRO,
        "credits": _statements(False),
        "byok": _statements(True),
        "shards": [
            {"authorization_id": authorization_id, "shards": shards,
             "shard": leased_key_usage_shard(authorization_id, shards)}
            for authorization_id in ("gwa-vec-older", "gwa-vec-minimal", "gwa-\u00e9")
            for shards in (1, 2, 7, 16, 64)
        ],
    }
    return json.dumps(vectors, sort_keys=True, indent=1) + "\n"


if __name__ == "__main__":
    OUTPUT.write_text(render(), encoding="utf-8")
    print(f"wrote {OUTPUT.relative_to(ROOT)}")
