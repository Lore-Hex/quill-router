"""Aggregate production PayPal guard refusals and subsequent posted top-ups."""
from __future__ import annotations

import argparse
import json
import subprocess
from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

from scripts.axiom_growth.model import ACQUISITION_SERVICE_FILTER
from trusted_router.services.paypal_funnel import EVENT
from trusted_router.services.paypal_topup_guard import ENFORCED_RULES

Row = dict[str, Any]
DAY = 86400
HORIZON = 7 * DAY
LIMIT = 50000
GUARD_WARNING = "WARNING trusted_router.services.paypal_topup_guard paypal_topup_guard.refused"


def read_logs(start: datetime, now: datetime) -> list[Row]:
    query = (
        f'resource.type="cloud_run_revision" AND {ACQUISITION_SERVICE_FILTER} '
        f'AND (jsonPayload.event="{EVENT}" OR textPayload="{GUARD_WARNING}") '
        f'AND timestamp>="{start.isoformat()}" AND timestamp<"{now.isoformat()}"'
    )
    result = subprocess.run(  # noqa: S603
        ["gcloud", "logging", "read", query, "--project=quill-cloud-proxy",  # noqa: S607
         "--format=json(timestamp,insertId,jsonPayload,textPayload)", f"--limit={LIMIT}"],
        check=True, timeout=180, stdout=subprocess.PIPE,
    )
    rows = json.loads(result.stdout)
    if len(rows) >= LIMIT:
        raise SystemExit("Log limit reached; shorten the reporting period. No partial totals reported.")
    return rows


def _dollars(cents: int) -> str:
    return f"{cents // 100}.{cents % 100:02d}"


def _totals(rows: list[Row]) -> Row:
    return {
        "count": len(rows),
        "credit_usd": _dollars(sum(r.get("credit_cents", 0) for r in rows)),
        "gross_usd": _dollars(sum(r.get("gross_cents", 0) for r in rows)),
        "unknown_credit_count": sum("credit_cents" not in r for r in rows),
        "unknown_gross_count": sum("gross_cents" not in r for r in rows),
    }


def _cohort(firsts: list[Row], now: float) -> Row:
    cards = [r["card_credit"] for r in firsts if "card_credit" in r]
    mature = [r for r in firsts if r["ts"] + HORIZON <= now]
    return {
        "first_request_per_user": _totals(firsts),
        "card_within_24h_users": sum(
            "card_credit" in r and r["card_credit"]["ts"] <= r["ts"] + DAY for r in firsts
        ),
        "first_card_within_7d_so_far": _totals(cards),
        "paypal_within_7d_users": sum("paypal_credit" in r for r in firsts),
        "unconfirmed_rail_users": sum("unknown_credit" in r for r in firsts),
        "full_7d_users": len(mature),
        "full_7d_card_users": sum("card_credit" in r for r in mature),
        "still_observing_users": len(firsts) - len(mature),
    }


def report(entries: Iterable[Row], start: datetime, end: datetime, now: datetime) -> Row:
    """First refusal per user in [start,end); only that workspace can convert."""
    refusals: list[Row] = []
    credits: dict[str, Row] = {}
    charges: dict[str, Row] = {}
    seen: set[str] = set()
    warnings = 0
    earliest = None
    for entry in sorted(entries, key=lambda e: datetime.fromisoformat(e["timestamp"])):
        at = datetime.fromisoformat(entry["timestamp"])
        if not start <= at < now or entry["insertId"] in seen:
            continue
        seen.add(entry["insertId"])
        if entry.get("textPayload") == GUARD_WARNING:
            warnings += int(at < end)
            continue
        payload = entry["jsonPayload"]
        if payload.get("event") != EVENT:
            continue
        if earliest is None:
            earliest = at.isoformat()
        row = {**payload, "ts": at.timestamp()}
        if row["kind"] == "refused":
            if not row["reasons"] or not set(row["reasons"]) <= ENFORCED_RULES:
                raise ValueError("Invalid refusal reasons; check the report version")
            if at < end:
                refusals.append(row)
        elif row["kind"] == "charge":
            charges.setdefault(row["payment"], row)
        elif row["kind"] in ("stripe_credit", "paypal_credit"):
            credits.setdefault(row["payment"], row)

    first: dict[str, Row] = {}
    by_reason: dict[str, list[Row]] = defaultdict(list)
    for row in refusals:
        if row.get("user") and row.get("workspace"):
            first.setdefault(row["user"], row)
        for reason in row["reasons"]:
            by_reason[reason].append(row)

    for payment, credit in credits.items():
        block = first.get(credit.get("user", ""))
        if block is None or block["workspace"] != credit.get("workspace"):
            continue
        outcome = "paypal_credit"
        if credit["kind"] == "stripe_credit":
            charge = charges.get(payment, {})
            # A late webhook for an earlier purchase isn't a new card checkout.
            if credit.get("started_at", 0) < int(block["ts"]):
                continue
            card = charge.get("card", credit.get("card"))
            if card is False:
                continue
            outcome = "card_credit" if card else "unknown_credit"
            credit["ts"] = charge.get("paid_at") or credit.get("paid_at") or 0
        if not block["ts"] < credit["ts"] <= min(now.timestamp(), block["ts"] + HORIZON):
            continue
        if outcome not in block or credit["ts"] < block[outcome]["ts"]:
            block[outcome] = credit

    firsts = list(first.values())
    combinations: dict[str, list[Row]] = defaultdict(list)
    for row in firsts:
        combinations[" + ".join(sorted(row["reasons"]))].append(row)
    matched = sum(not r.get("precheck") for r in refusals)
    coverage = {
        "start": start.isoformat(), "end_exclusive": end.isoformat(), "as_of": now.isoformat(),
        "earliest_event_seen": earliest,
        "guard_warnings": warnings,
        "structured_guard_refusals": matched,
        "coverage_warning": (
            "Partial coverage: counts, dollars and conversions below are for structured events only."
            if matched != warnings or earliest is None else None
        ),
    }
    if not refusals and (warnings or earliest is None):
        return {**coverage, "attempts": None, "unique_users": None}
    return {
        **coverage,
        "attempts": _totals(refusals),
        "unique_users": len(first),
        "unknown_user_attempts": sum(not r.get("user") for r in refusals),
        "unique_workspaces": len({r["workspace"] for r in refusals}),
        "by_stage": {stage: _totals([r for r in refusals if r["stage"] == stage])
                     for stage in ("checkout", "capture")},
        "by_enforced_reason_overlapping": {
            reason: {**_totals(rows), "users": len({r["user"] for r in rows if r.get("user")})}
            for reason, rows in sorted(by_reason.items())
        },
        "by_first_rule_combination": {key: _cohort(rows, now.timestamp())
                                      for key, rows in sorted(combinations.items())},
        **_cohort(firsts, now.timestamp()),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=7, help="Length of refusal cohort")
    parser.add_argument("--end-days-ago", type=int, default=0, help="Use 7 for fully aged cohorts")
    args = parser.parse_args()
    if args.days < 1 or args.end_days_ago < 0 or args.days + args.end_days_ago > 30:
        parser.error("Choose a positive cohort within the last 30 days")
    now = datetime.now(UTC)
    end = now - timedelta(days=args.end_days_ago)
    start = end - timedelta(days=args.days)
    rows = read_logs(start, now)
    print(json.dumps(report(rows, start, end, now), indent=2))


if __name__ == "__main__":
    main()
