#!/usr/bin/env python3
"""Pair a revision's designed authorize and heartbeat 503s with the lines
the app marks them with, by trace.

Used by scripts/deploy/assert_no_billing_5xx.sh. Authorize answers four
503s by design, all retryable (Retry-After: 1), none router-core impact, and
none may roll a canary back:

* lease headroom: with TR_FASTPATH_LEASE_HEADROOM_503 on, a workspace's
  shortfall is money held in fast-path leases;
* rebalance busy: a workspace's credit covers the hold but is spread across
  credit shards, and the rebalance cooldown is held by its other requests;
* strict budget busy: a key with a strict budget cannot get its per-process
  admission slot (strict_budget.py);
* headroom raced: a workspace's credit is spread across credit shards, and
  its own concurrent requests took the headroom from every bounded repair
  ("credit headroom changed concurrently").

Cloud Run's request log records only the status and the URL, so each 503 is
told apart by the line the app writes for it (routes/internal/gateway.py,
_lease_headroom_error, _log_credit_rebalance_busy, _log_strict_budget_busy
and _log_credit_headroom_raced):

    INFO trusted_router.routes.internal.gateway billing.lease_headroom_unavailable ... trace=<32 hex>
    INFO trusted_router.routes.internal.gateway billing.credit_rebalance_busy ... trace=<32 hex>
    INFO trusted_router.routes.internal.gateway billing.strict_budget_busy ... trace=<32 hex>
    INFO trusted_router.routes.internal.gateway billing.credit_headroom_raced ... trace=<32 hex>

The heartbeat route answers one 503 by design that is the fast path's state,
not the revision's: a leased stream's heartbeat whose front door answered
`retry` to the send and to its resend, because the lease's owner did not
take it (unreached, past its cutoff, or its record not acknowledged within
the owner wait; 2026-12-05). The enclave retries it with the same bytes.
At most HEARTBEAT_OWNER_RETRY_ALLOWANCE of them are excused per gate call
(TR_BILLING_5XX_HEARTBEAT_RETRY_ALLOWANCE), and a gate call reads one
region's candidate revision since its rollout there began: a four-region
rollout may excuse three in each region. More is a storm the candidate's
own load may have caused, and fails at once (exit 3), whatever else is
unpaired: only a heartbeat 503 read in this call can be excused, so there
are already more than the allowance, and no read of the lines can pass them
all. Its mark (_log_heartbeat_owner_retry):

    INFO trusted_router.routes.internal.gateway billing.heartbeat_owner_retry ... trace=<32 hex>

The other heartbeat 503s (no front door client, no front door answering in
the budget, a basis that failed, the kill switch) are unmarked and count.
A mark excuses only a 503 of its own route: an authorize line never
excuses a heartbeat 503, nor the heartbeat line an authorize 503.

The app's handler also writes "WARNING trusted_router.main
billing.strict_budget_busy ..." for the strict 503, without a trace; it does
not start with the prefix and is not a mark.

The request log carries the same trace as "projects/P/traces/<32 hex>".

Each request-log 503 is excused only by a line with its trace, and each line
excuses one 503: an enclave that retries under one trace makes several 503s
and several lines, and a real 503 among them is still left over. A 503 with
no trace, or whose line was never written or has not been ingested yet, is
not excused: when in doubt, the 503 counts.

usage: billing_5xx_lease_headroom.py REQUESTS_JSON LINES_JSON
  REQUESTS_JSON: gcloud logging read --format=json of the authorize and
                 heartbeat 503s
  LINES_JSON:    gcloud logging read --format=json of the app's lines
Exits 0 when every 503 is paired, 1 when any is not (printing those), 2 on
unreadable input or setting, and 3 when more heartbeat 503s are paired than
the allowance excuses (no read of the lines can pass that).
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections import Counter
from collections.abc import Mapping
from typing import Any

LINE_PREFIX = "INFO trusted_router.routes.internal.gateway billing.lease_headroom_unavailable "
REBALANCE_BUSY_LINE_PREFIX = "INFO trusted_router.routes.internal.gateway billing.credit_rebalance_busy "
STRICT_BUDGET_BUSY_LINE_PREFIX = "INFO trusted_router.routes.internal.gateway billing.strict_budget_busy "
HEADROOM_RACED_LINE_PREFIX = "INFO trusted_router.routes.internal.gateway billing.credit_headroom_raced "
HEARTBEAT_OWNER_RETRY_LINE_PREFIX = "INFO trusted_router.routes.internal.gateway billing.heartbeat_owner_retry "
#: The lines that excuse an authorize 503, by the name the report gives each.
LINE_PREFIXES = {
    "lease headroom": LINE_PREFIX,
    "rebalance busy": REBALANCE_BUSY_LINE_PREFIX,
    "strict budget busy": STRICT_BUDGET_BUSY_LINE_PREFIX,
    "headroom raced": HEADROOM_RACED_LINE_PREFIX,
}
#: The line that excuses a heartbeat 503.
HEARTBEAT_LINE_PREFIXES = {"heartbeat owner retry": HEARTBEAT_OWNER_RETRY_LINE_PREFIX}
#: How many paired heartbeat 503s one gate call (one region's candidate
#: revision) may excuse.
#: 2026-12-01..05 saw five owner retries fleet-wide in five days, one of
#: them during a rollout.
HEARTBEAT_OWNER_RETRY_ALLOWANCE = 3
#: Which lines may excuse a 503 of each route.
KINDS_BY_ROUTE = {
    "authorize": tuple(LINE_PREFIXES),
    "heartbeat": tuple(HEARTBEAT_LINE_PREFIXES),
}
_ALL_LINE_PREFIXES = {**LINE_PREFIXES, **HEARTBEAT_LINE_PREFIXES}
_LINE_TRACE = re.compile(r"(?:^|\s)trace=([0-9a-f]{32})(?:\s|$)")
_REQUEST_TRACE = re.compile(r"^projects/[^/]+/traces/([0-9a-fA-F]{32})$")
# The gate's read of the designed 503s, as Logging's =~ (a search) takes it.
_REQUEST_ROUTE = re.compile(r"/internal/gateway/(authorize|heartbeat)([?].*)?$")


def request_trace(entry: dict[str, Any]) -> str | None:
    match = _REQUEST_TRACE.match(str(entry.get("trace") or ""))
    return match.group(1).lower() if match else None


def request_route(entry: dict[str, Any]) -> str | None:
    """The route of a request log entry by its URL: authorize or heartbeat,
    or None for any other URL (or none), which no line excuses."""
    http = entry.get("httpRequest")
    url = http.get("requestUrl") if isinstance(http, dict) else None
    match = _REQUEST_ROUTE.search(url) if isinstance(url, str) else None
    return match.group(1) if match else None


def line_kind(entry: dict[str, Any]) -> str | None:
    """Which of the app's marks a log entry is, or None when it is neither."""
    payload = entry.get("textPayload")
    if not isinstance(payload, str):
        return None
    for kind, prefix in _ALL_LINE_PREFIXES.items():
        if payload.startswith(prefix):
            return kind
    return None


def line_trace(entry: dict[str, Any]) -> str | None:
    if line_kind(entry) is None:
        return None
    match = _LINE_TRACE.search(entry["textPayload"])
    return match.group(1) if match else None


def pair(
    requests: list[dict[str, Any]], lines: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], Counter[str]]:
    """The request-log 503s that no line excuses, and how many each kind of
    line excused. A 503 is excused only by a line its route allows
    (KINDS_BY_ROUTE)."""
    available: Counter[tuple[str, str]] = Counter()
    for entry in lines:
        kind, trace = line_kind(entry), line_trace(entry)
        if kind is not None and trace is not None:
            available[(trace, kind)] += 1
    left: list[dict[str, Any]] = []
    excused: Counter[str] = Counter()
    for entry in requests:
        trace = request_trace(entry)
        allowed = KINDS_BY_ROUTE.get(request_route(entry) or "", ())
        kind = next(
            (kind for kind in allowed if trace is not None and available[(trace, kind)] > 0),
            None,
        )
        if trace is not None and kind is not None:
            available[(trace, kind)] -= 1
            excused[kind] += 1
        else:
            left.append(entry)
    return left, excused


def unpaired(requests: list[dict[str, Any]], lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The request-log 503s that no line of the app excuses."""
    return pair(requests, lines)[0]


def _load(path: str) -> list[dict[str, Any]]:
    with open(path, encoding="utf-8") as handle:
        text = handle.read().strip()
    data = json.loads(text) if text else []
    if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
        raise ValueError(f"{path}: expected a JSON list of log entries")
    return data


def heartbeat_retry_allowance(environ: Mapping[str, str]) -> int:
    """TR_BILLING_5XX_HEARTBEAT_RETRY_ALLOWANCE, a whole number of 0 or
    more; unset or empty is HEARTBEAT_OWNER_RETRY_ALLOWANCE. Anything else
    raises ValueError, which the gate reports as a setting it could not read
    (exit 2), not as an unpaired 503 it would retry."""
    raw = environ.get("TR_BILLING_5XX_HEARTBEAT_RETRY_ALLOWANCE", "").strip()
    if not raw:
        return HEARTBEAT_OWNER_RETRY_ALLOWANCE
    if not raw.isascii() or not raw.isdigit():
        raise ValueError(
            f"TR_BILLING_5XX_HEARTBEAT_RETRY_ALLOWANCE={raw!r}: expected a whole number of 0 or more"
        )
    return int(raw)


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print("usage: billing_5xx_lease_headroom.py REQUESTS_JSON LINES_JSON", file=sys.stderr)
        return 2
    try:
        allowance = heartbeat_retry_allowance(os.environ)
    except ValueError as exc:
        print(f"unreadable gate setting: {exc}")
        return 2
    try:
        requests, lines = _load(argv[1]), _load(argv[2])
    except (OSError, ValueError) as exc:
        print(f"unreadable gate input: {exc}", file=sys.stderr)
        return 2
    left, excused = pair(requests, lines)
    heartbeats = [entry for entry in requests if request_route(entry) == "heartbeat"]
    heartbeats_left = [entry for entry in left if request_route(entry) == "heartbeat"]
    authorizes = len(requests) - len(heartbeats)
    authorizes_left = len(left) - len(heartbeats_left)
    kinds = ", ".join(f"{kind}: {excused[kind]}" for kind in LINE_PREFIXES)
    print(f"authorize 503s: {authorizes}, paired with a line of the app: "
          f"{authorizes - authorizes_left} ({kinds}), unpaired: {authorizes_left}")
    if heartbeats:
        print(f"heartbeat 503s: {len(heartbeats)}, paired with an owner-retry line: "
              f"{len(heartbeats) - len(heartbeats_left)}, unpaired: {len(heartbeats_left)}")
    for entry in left:
        http = entry.get("httpRequest") or {}
        print(f"unpaired 503: {entry.get('timestamp')} {http.get('requestUrl')} "
              f"{http.get('status')} trace={entry.get('trace') or '-'}")
    # Over the allowance is final, so it fails before any line retry: only a
    # heartbeat 503 read once above can be excused (KINDS_BY_ROUTE), so more
    # than the allowance of them already exist, and passing would need every
    # one of them paired, which is this same verdict. (A later read of the
    # lines may hold fewer, its --limit taking the newest; it still cannot
    # pass.)
    if excused["heartbeat owner retry"] > allowance:
        print(f"heartbeat owner-retry 503s: {excused['heartbeat owner retry']}, "
              f"more than the {allowance} one region's rollout may excuse")
        return 3
    if left:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
