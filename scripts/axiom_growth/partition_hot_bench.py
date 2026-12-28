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


def run(store, target, arrival, *, linked=False, progress=False, bisect=True, wire=None):
    ws = model.digest("one-synthetic-workspace")
    start = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    done, batch, began = 0, arrival, time.monotonic()
    step = 0
    visitor = model.digest('qualification-visitor')
    facts = [model.project_event({'event': 'acquisition.signup_completed', '_time': start.isoformat(),
             'workspace_fingerprint': ws, 'account_fingerprint': model.digest('qa-account'),
             'anonymous_fingerprint': visitor, 'utm_source': 'synthetic'}, source='axiom')] if linked else []
    if facts:
        tx = Transaction(store)
        seed = [('fact', facts[0]['event_id'], facts[0])]
        delta = inc.project(tx, wire.source(step, seed) if wire else seed, start)
        if wire:
            expected = {r['event_id']:r for r in [*facts, *model.build_journeys(facts, [], start)]}
            if delta != expected:
                raise AssertionError('incorrect seed')
            tx.stage_delivery([list(delta.values())])
        tx.commit({})
        if wire:
            wire.drain(store, step, delta)
    first = None
    while done < target:
        step += 1
        cycle_start = time.monotonic()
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
            end = start + dt.timedelta(days=7, seconds=done)
            delta = inc.project(tx, wire.source(step, rows) if wire else rows, end)
            reference = [dict(row) for _, _, row in rows]
            journeys = model.build_journeys(facts, reference, end)
            if journeys:
                journey = journeys[0]
                journey.update(linked_usage_days=min(7, done + count), linked_usage_calls=2*(done+count),
                               linked_input_tokens=500*(done+count), linked_output_tokens=10*(done+count))
            if delta != {r['event_id']:r for r in [*reference, *journeys]}:
                raise AssertionError("wrong stable IDs or bodies")
            output = list(delta.values())
            tx.stage_delivery(output[i : i + INGEST_BATCH] for i in range(0, len(output), INGEST_BATCH))
            tx.commit({"usage": (start + dt.timedelta(days=7, seconds=done + count)).isoformat()})
        except ValueError as exc:
            # Isolate a true retained-working-set limit from an oversized input batch.
            if store.head()[0] != tx.version:
                raise AssertionError("failed candidate changed committed root") from exc
            if bisect and batch > 1:
                if progress:
                    print(json.dumps({'retained': done, 'rejected_batch': count, 'reason': str(exc),
                                      'object_ops':tx.ops, 'logical_bytes':tx.transferred}), flush=True)
                batch = max(1, batch // 2)
                continue
            return {
                "target_retained": target,
                "last_committed": done,
                "rejected_new_rows": count,
                "unchanged_root": True,
                "error": str(exc),
                "object_ops":tx.ops, "logical_bytes":tx.transferred,
                "seconds": round(time.monotonic() - began, 2),
            }
        delivered = set()

        def accept(records, delta=delta, delivered=delivered):
            for r in records:
                if r != delta[r["event_id"]] or r["event_id"] in delivered:
                    raise AssertionError("corrupt or duplicate delivery")
                delivered.add(r["event_id"])

        if wire:
            wire.drain(store, step, delta)
        else:
            Transaction(store).drain(accept)
        if not wire and delivered != set(delta):
            raise AssertionError("incomplete delivery")
        done += count
        first = first or rows[0]
        if progress:
            print(json.dumps({'retained': done, 'batch': count, 'object_ops':tx.ops, 'logical_bytes':tx.transferred,
                              'cycle_seconds': round(time.monotonic()-cycle_start, 3),
                              'seconds': round(time.monotonic()-began, 2)}), flush=True)
    kind, key, old = first
    corrected = {**old, 'input_tokens': 507}
    end = start + dt.timedelta(days=7, seconds=done+1)
    tx = Transaction(store)
    fix = [(kind, key, corrected)]
    delta = inc.project(tx, wire.source(step+1, fix) if wire else fix, end)
    copy = dict(corrected)
    journeys = model.build_journeys(facts, [copy], end)
    if journeys:
        journeys[0].update(linked_usage_days=min(7, done), linked_usage_calls=2*done,
                           linked_input_tokens=500*done+7, linked_output_tokens=10*done)
    expected = {r['event_id']: r for r in [copy, *journeys]}
    if delta != expected:
        raise AssertionError('oldest row correction or lifetime journey totals diverged')
    tx.stage_delivery([list(delta.values())])
    tx.commit({'usage': end.isoformat()})
    delivered = []
    if wire:
        wire.drain(store, step+1, expected)
    else:
        Transaction(store).drain(delivered.extend)
        if len(delivered) != len(expected) or {r['event_id']:r for r in delivered} != expected:
            raise AssertionError('oldest correction was not delivered exactly')
    replay = Transaction(store)
    try:
        if inc.project(replay, [(kind, key, corrected)], end):
            raise AssertionError('unchanged correction redelivered')
    finally:
        replay.close()
    return {
        "target_retained": target,
        "last_committed": done,
        "oldest_correction_exact": len(expected), "unchanged_replay_outputs": 0,
        "seconds": round(time.monotonic() - began, 2),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scale", type=int, choices=(10, 100), required=True)
    parser.add_argument("--bisect", action="store_true", help="diagnose failures; not a full-rate qualification")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        store = LocalObjects(Path(tmp) / "qa.db")
        try:
            result = run(store, 5556 * args.scale, 84 * args.scale, linked=True, progress=True, bisect=args.bisect)
            print(json.dumps(result), flush=True)
            if "error" in result:
                raise SystemExit(1)
        finally:
            store.db.close()
