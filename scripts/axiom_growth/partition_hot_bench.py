"""Offline retained-tenant admission test. No production rows, network, or credentials."""

import argparse
import datetime as dt
import json
import tempfile
import time
from pathlib import Path

from scripts.axiom_growth import incremental_projection as inc
from scripts.axiom_growth import model
from scripts.axiom_growth.partition_bench import LocalObjects
from scripts.axiom_growth.partition_store import Transaction
from scripts.axiom_growth.runtime import INGEST_BATCH


def run(store, target, arrival):
    ws = model.digest("one-synthetic-workspace")
    start = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    done, batch, began = 0, arrival, time.monotonic()
    while done < target:
        count = min(batch, target - done)
        rows = []
        for i in range(done, done + count):
            day = start + dt.timedelta(days=i % 7)
            key = model.digest(f"usage:{i}")
            rows.append(
                (
                    "usage",
                    key,
                    {
                        "event_id": key,
                        "_time": day.isoformat(),
                        "event": "growth.daily_usage",
                        "workspace_fingerprint": ws,
                        "model": f"synthetic-{i // 7}",
                        "provider": "synthetic",
                        "successful_calls": 2,
                        "input_tokens": 500,
                        "output_tokens": 10,
                        "usage_microdollars": 1500,
                        "first_call_at": day.isoformat(),
                        "last_call_at": day.isoformat(),
                    },
                )
            )
        tx = Transaction(store)
        try:
            delta = inc.project(tx, rows, start + dt.timedelta(days=7, seconds=done))
            if set(delta) != {k for _, k, _ in rows}:
                raise AssertionError("wrong stable IDs")
            output = list(delta.values())
            tx.stage_delivery(output[i : i + INGEST_BATCH] for i in range(0, count, INGEST_BATCH))
            tx.commit({"usage": (start + dt.timedelta(days=7, seconds=done + count)).isoformat()})
        except ValueError as exc:
            # Isolate a true retained-working-set limit from an oversized input batch.
            if store.head()[0] != tx.version:
                raise AssertionError("failed candidate changed committed root") from exc
            if batch > 1:
                batch = max(1, batch // 2)
                continue
            return {
                "target_retained": target,
                "last_committed": done,
                "rejected_new_rows": count,
                "unchanged_root": True,
                "error": str(exc),
                "seconds": round(time.monotonic() - began, 2),
            }
        delivered = set()

        def accept(records, delta=delta, delivered=delivered):
            for r in records:
                if r != delta[r["event_id"]] or r["event_id"] in delivered:
                    raise AssertionError("corrupt or duplicate delivery")
                delivered.add(r["event_id"])

        Transaction(store).drain(accept)
        if delivered != set(delta):
            raise AssertionError("incomplete delivery")
        done += count
    return {
        "target_retained": target,
        "last_committed": done,
        "seconds": round(time.monotonic() - began, 2),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scale", type=int, choices=(10, 100), required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        store = LocalObjects(Path(tmp) / "qa.db")
        try:
            result = run(store, 5556 * args.scale, 84 * args.scale)
            print(json.dumps(result), flush=True)
            if "error" in result:
                raise SystemExit(1)
        finally:
            store.db.close()
