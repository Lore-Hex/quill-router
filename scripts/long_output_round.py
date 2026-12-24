"""Reserve before inference; publish only validated numeric benchmark data.

The scheduled workflow separates the read-only probe identity from both writers.
Use the contents API's blob SHA as a compare-and-swap, never a force push.
"""
from __future__ import annotations

import asyncio
import base64
import datetime as dt
import json
import os
import sys
from pathlib import Path

import httpx

from trusted_router.synthetic import fast_routes
from trusted_router.synthetic import long_rounds as rounds

CONTENTS = f"https://api.github.com/repos/Lore-Hex/quill-router/contents/{rounds.FILE}"


def pack(rows: list[rounds.Sample]) -> str:
    data = [r.model_dump(exclude_none=True) for r in rows]
    return base64.b64encode(json.dumps(data, separators=(",", ":")).encode()).decode("ascii")


def unpack(content: str, now: dt.datetime) -> list[rounds.Sample]:
    return rounds.decode(base64.b64decode("".join(content.split()), validate=True), now)


def replace_claims(
    rows: list[rounds.Sample], results: list[rounds.Sample], run: int,
) -> list[rounds.Sample]:
    pending = [c for c in rows if c.run == run and c.outcome == "pending"]
    if not pending or len(pending) != len(results):
        raise ValueError("missing or incomplete round")
    for c, r in zip(pending, results, strict=True):
        if (r.route != c.route or r.run != run or r.reserved != c.reserved or r.outcome == "pending"
                or not c.timestamp <= r.timestamp < c.timestamp + dt.timedelta(hours=2)):
            raise ValueError("result does not match reservation")
    return [s for s in rows if s.run != run] + results


def output(key: str, value: str) -> None:
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="ascii") as f:
        print(f"{key}={value}", file=f)


def write(client: httpx.Client, rows: list[rounds.Sample], sha: str, label: str) -> None:
    client.put(CONTENTS, json={
        "branch": rounds.BRANCH, "message": label, "sha": sha, "content": pack(rows),
    }).raise_for_status()


def nominations() -> list[fast_routes.Route]:
    # This client deliberately carries neither the repository token nor a TR key.
    leaders = fast_routes.prepaid_leaders()
    try:
        url = "https://trustedrouter.com/leaderboard/ultrafast/nominees.json"
        with httpx.stream("GET", url, timeout=5, follow_redirects=False) as response:
            response.raise_for_status()
            raw = bytearray()
            for part in response.iter_bytes():
                raw.extend(part)
                if len(raw) > 8192:
                    raise ValueError("unexpected nominee size")
            payload = json.loads(raw)
            rows = payload.get("routes") if isinstance(payload, dict) else None
            if not isinstance(rows, list) or len(rows) > 10:
                raise ValueError("invalid nominee list")
            for row in rows:
                if not isinstance(row, list) or len(row) != 2 or not all(isinstance(v, str) for v in row):
                    raise ValueError("invalid nominee")
            return [(p, m) for p, m in rows] + leaders
    except (httpx.HTTPError, ValueError):
        print("Regular leaderboard unavailable; using catalog and fresh prepaid evidence only.")
        return leaders


def main(action: str) -> None:
    if os.environ.get("GITHUB_RUN_ATTEMPT") != "1" or os.environ.get("GITHUB_REF") != "refs/heads/main":
        raise ValueError("only a fresh main workflow can run")
    now = dt.datetime.now(dt.UTC)
    if action == "probe":
        import tiktoken

        claims = unpack(os.environ["CLAIMS"], now)
        if (not claims or len({c.run for c in claims}) != 1
                or any(abs(now - c.timestamp) > dt.timedelta(hours=1) for c in claims)):
            raise ValueError("stale or missing claims")
        results = asyncio.run(rounds.collect(
            claims, os.environ["TR_MONITOR_API_KEY"], tiktoken.get_encoding("o200k_base"),
        ))
        output("results", pack(results))
        return

    with httpx.Client(headers={"Authorization": "Bearer " + os.environ["GH_TOKEN"]}, timeout=20) as client:
        current = client.get(CONTENTS, params={"ref": rounds.BRANCH}).raise_for_status().json()
        rows = unpack(current["content"], now)
        sha = current["sha"]
        if action == "reserve":
            run = int(now.timestamp()) // (2 * 3600)
            routes = rounds.roster(rows, fast_routes.text_pool(), nominations(), run)
            claims = rounds.plan(rows, now, run, routes=routes)
            if not claims:
                print("No eligible outstanding slots for this interval.")
                return
            write(client, rows + claims, sha, f"Reserve long-output round {run}")
            output("claims", pack(claims))
            output("run", str(run))
            print(f"Reserved {len(claims)} routes for round {run}.")
        elif action == "publish":
            run = int(os.environ["ROUND"])
            results = unpack(os.environ["RESULTS"], now)
            updated = replace_claims(rows, results, run)
            write(client, updated, sha, f"Publish long-output round {run}")
            print(f"Round {run}: {sum(r.qualifies() for r in results)} of {len(results)} qualified.")
            if all(not r.qualifies() for r in results):
                raise ValueError("no qualifying streams")
        else:
            raise ValueError("unknown command")


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except Exception as exc:
        # Exception messages can include upstream response values.
        sys.exit("Long-output benchmark stopped: " + type(exc).__name__)
