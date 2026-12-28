"""Operator-only synthetic acquisition/usage qualification. No production dataset or checkpoint access."""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import json
import math
import resource
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager

import httpx

from scripts.axiom_growth import admin_api, incremental_projection, model
from scripts.axiom_growth.partition_shadow import ShadowObjects
from scripts.axiom_growth.partition_store import Transaction
from scripts.axiom_growth.runtime import INGEST_BATCH, complete, ingest_payloads

DATASET = "tr-growth-qualification"
BUCKET = "quill-cloud-proxy-growth-qualification"
PAGE = 400


class OperatorToken:
    # Refresh the existing local identity, without persisting or logging tokens.
    def __init__(self):
        self.until = 0.0

    @property
    def valid(self):
        return time.monotonic() < self.until

    def refresh(self, _):
        raw = subprocess.check_output(
            [  # noqa: S603,S607 - fixed operator CLI, no external arguments.
                "gcloud",
                "config",
                "config-helper",
                "--min-expiry=20m",
                "--format=json(credential.access_token,credential.token_expiry)",
                "--quiet",
            ],
            text=True,
            timeout=30,
        )
        credential = json.loads(raw)["credential"]
        lifetime = (
            dt.datetime.fromisoformat(credential["token_expiry"]) - dt.datetime.now(dt.UTC)
        ).total_seconds()
        if lifetime <= 120:
            raise RuntimeError("gcloud returned insufficient credential lifetime")
        self.token = credential["access_token"]
        self.until = time.monotonic() + lifetime - 120


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


@contextmanager
def qualification_token(run):
    token = admin_api.api(
        "POST",
        "/v2/tokens",
        {
            "name": "synthetic-growth-" + run[:12],
            "description": "Ephemeral isolated growth qualification",
            "expiresAt": (dt.datetime.now(dt.UTC) + dt.timedelta(hours=2)).isoformat(),
            "datasetCapabilities": {DATASET: {"query": ["read"], "ingest": ["create"]}},
            "orgCapabilities": {},
        },
    )
    try:
        yield token["token"]
    finally:
        admin_api.api("DELETE", "/v2/tokens/" + token["id"])


class IsolatedDataset:
    def __init__(self, http, run, token):
        if uuid.UUID(hex=run).hex != run:
            raise ValueError("invalid run ID")
        self.http, self.run = http, run
        self.headers = {"Authorization": "Bearer " + token}
        self.edge = "https://" + model.EDGE_REGION

    def write(self, stage, step, start, values):
        envelopes = (
            {
                "bench_run": self.run,
                "bench_stage": stage,
                "bench_step": step,
                "bench_page": i // PAGE,
                "bench_seq": i,
                "bench_body": encode(value),
            }
            for i, value in enumerate(values, start)
        )
        for count, batch in ingest_payloads(envelopes):
            response = self.http.post(
                self.edge + "/v1/ingest/" + DATASET,
                headers={
                    **self.headers,
                    "Content-Type": "application/json",
                    "Content-Encoding": "gzip",
                },
                content=gzip.compress(batch, compresslevel=1, mtime=0),
            )
            response.raise_for_status()
            result = response.json()
            if result.get("failed") != 0 or result.get("ingested") != count:
                raise ValueError("incomplete synthetic ingest")

    def read(self, stage, step, count):
        base = (
            f"['{DATASET}'] | where bench_run == '{self.run}' and bench_stage == '{stage}' "
            f"and bench_step == {step}"
        )

        def query(apl):
            now = dt.datetime.now(dt.UTC)
            response = self.http.post(
                self.edge + "/v1/query/_apl?format=tabular",
                headers=self.headers,
                json={
                    "apl": apl,
                    "startTime": (now - dt.timedelta(days=1)).isoformat(),
                    "endTime": (now + dt.timedelta(seconds=1)).isoformat(),
                },
            )
            response.raise_for_status()
            return complete(response.json())

        deadline = time.monotonic() + 90
        while True:
            n = query(base + " | summarize n=count()")[0]["n"]
            if n == count:
                break
            if n > count or time.monotonic() >= deadline:
                raise ValueError(f"{stage} visible count: {n}, expected {count}")
            time.sleep(1)
        for start in range(0, count, PAGE):
            expected = set(range(start, min(start + PAGE, count)))
            for attempt in range(5):
                page = query(
                    base
                    + f" and bench_page == {start // PAGE} | project bench_seq, bench_body | take {PAGE + 1}"
                )
                seqs = {r["bench_seq"] for r in page}
                if len(seqs) != len(page) or seqs - expected:
                    raise ValueError(f"extra or duplicate synthetic rows: {stage}/{step}, offset={start}")
                if seqs == expected:
                    break
                if attempt == 4:
                    raise ValueError(f"missing {len(expected - seqs)} synthetic rows: {stage}/{step}, offset={start}")
                # Separate Axiom queries need not see a new ingest simultaneously.
                # Retry only a short read; never resend or discard a duplicate.
                time.sleep(0.5 * 2**attempt)
            page.sort(key=lambda r: r["bench_seq"])
            yield from (json.loads(r["bench_body"]) for r in page)


def fixtures(run, step, groups, end):
    for i in range(groups):
        identity = f"{run}:{step}:{i}"
        ws = model.digest("w:" + identity)
        yield (
            "fact",
            {
                "_time": end.isoformat(),
                "event": "acquisition.signup_completed",
                "anonymous_fingerprint": model.digest("v:" + identity),
                "account_fingerprint": model.digest("a:" + identity),
                "workspace_fingerprint": ws,
                "utm_source": "synthetic",
            },
        )
        yield (
            "usage",
            {
                "_time": end.date().isoformat() + "T00:00:00Z",
                "workspace_fingerprint": ws,
                "event": "growth.daily_usage",
                "event_id": model.digest("usage:" + identity),
                "successful_calls": 2,
                "input_tokens": 400,
                "output_tokens": 50,
                "usage_microdollars": 1000,
                "model": "synthetic",
                "provider": "synthetic",
                "first_call_at": end.isoformat(),
                "last_call_at": end.isoformat(),
            },
        )


def normalize(rows):
    for kind, row in rows:
        if kind == "fact":
            row = model.project_event(row, source="axiom")
        elif kind != "usage":
            raise ValueError("unexpected input stream")
        yield kind, row["event_id"], row


def oracle(rows, end):
    facts, daily = [], []
    for kind, _, row in normalize(rows):
        (facts if kind == "fact" else daily).append(dict(row))
    journeys = model.build_journeys(facts, daily, end)
    return {
        r["event_id"]: r
        for r in model.with_verified_domains(facts, journeys, [*facts, *daily, *journeys])
    }


def cycle(store, dataset, run, step, groups, end):
    inputs = list(fixtures(run, step, groups, end))
    return checked_cycle(store, dataset, step, inputs, groups, end)


def checked_cycle(store, dataset, step, inputs, groups, end):
    expected = oracle(inputs, end)
    if len(expected) != 3 * groups:
        raise ValueError("incomplete oracle")
    dataset.write("source", step, 0, inputs)
    started = time.monotonic()
    tx = Transaction(store)
    if tx.head.get("outbox"):
        raise ValueError("pending previous qualification delivery")
    delta = incremental_projection.project(
        tx, normalize(dataset.read("source", step, len(inputs))), end
    )
    if delta != expected:
        raise ValueError("source-to-projection divergence")
    values = list(delta.values())
    tx.stage_delivery(values[i : i + INGEST_BATCH] for i in range(0, len(values), INGEST_BATCH))
    tx.commit({"acquisition": end.isoformat(), "usage": end.isoformat()})
    reader = Transaction(store)
    pos = 0

    def send(batch):
        nonlocal pos
        dataset.write("delivered", step, pos, batch)
        pos += len(batch)

    reader.drain(send)
    if pos != len(expected):
        raise ValueError("outbox charge differs from projection count")
    for row in dataset.read("delivered", step, pos):
        if expected.pop(row["event_id"], None) != row:
            raise ValueError("delivered content differs from legacy oracle")
    if expected or Transaction(store).head.get("outbox"):
        raise ValueError("unverified output or undrained outbox")
    return {
        "seconds": round(time.monotonic() - started, 3),
        "source_rows": len(inputs),
        "delivered": pos,
        "object_ops": tx.ops + reader.ops,
        "logical_bytes": tx.transferred + reader.transferred,
    }


def correct(store, source, sink, groups):
    # Source and state belong to a completed, synthetic run. A fresh dataset
    # run ID distinguishes corrections from the original physical deliveries.
    prior = Transaction(store).head
    if not prior["watermarks"].get("usage") or prior.get("outbox"):
        raise ValueError("correction requires a committed and drained synthetic parent")
    rows = list(source.read("source", 0, groups * 2))
    for kind, row in rows:
        if kind == "fact":
            row["utm_source"] = "qualification-correction"
        elif kind == "usage":
            row["successful_calls"] += 1
            row["input_tokens"] += 100
    end = dt.datetime.now(dt.UTC)
    result = checked_cycle(store, sink, 0, rows, groups, end)
    duplicate = Transaction(store)
    try:
        if incremental_projection.project(duplicate, normalize(rows), end):
            raise ValueError("unchanged correction would be redelivered")
    finally:
        duplicate.close()
    return {**result, "unchanged_replay_outputs": 0}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--scale", type=int, required=True, choices=[1, 10, 100])
    p.add_argument("--baseline", type=int, default=84, choices=range(1, 201), metavar="1..200")
    p.add_argument("--cycles", type=int, default=12, choices=range(1, 21), metavar="1..20")
    p.add_argument("--live-isolated", action="store_true", required=True)
    p.add_argument(
        "--correct-run",
        type=lambda s: uuid.UUID(s).hex,
        help="Correct the first synthetic cohort in this completed parent run, then test replay.",
    )
    args = p.parse_args()
    run = uuid.uuid4().hex
    groups = math.ceil(args.baseline * args.scale / 3)
    results = []
    print(
        json.dumps(
            {"run": run, "scale": args.scale, "groups": groups, "expected_outputs": groups * 3}
        ),
        flush=True,
    )
    with (
        httpx.Client(timeout=45, follow_redirects=False) as http,
        qualification_token(run) as token,
    ):
        store = ShadowObjects(
            http, OperatorToken(), BUCKET, "qa/" + (args.correct_run or run) + "/"
        )
        dataset = IsolatedDataset(http, run, token)
        if args.correct_run:
            result = correct(store, IsolatedDataset(http, args.correct_run, token), dataset, groups)
            print(
                json.dumps({"run": run, "parent": args.correct_run, "scale": args.scale, **result}),
                flush=True,
            )
            if result["seconds"] >= 210:
                raise SystemExit("correction time gate failed")
            return
        start = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=5 * args.cycles)
        for step in range(args.cycles):
            row = cycle(store, dataset, run, step, groups, start + dt.timedelta(minutes=5 * step))
            print(json.dumps({"step": step, **row}), flush=True)
            results.append(row["seconds"])
    p95 = sorted(results)[math.ceil(0.95 * len(results)) - 1]
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (
        1024**2 if sys.platform == "darwin" else 1024
    )
    print(
        json.dumps(
            {
                "run": run,
                "scale": args.scale,
                "cycles": len(results),
                "p95_seconds": p95,
                "peak_process_mib": round(rss, 1),
                "output_rows": groups * 3 * len(results),
            }
        ),
        flush=True,
    )
    if p95 >= 210 or rss >= 1536:
        raise SystemExit("qualification resource gate failed")


if __name__ == "__main__":
    main()
