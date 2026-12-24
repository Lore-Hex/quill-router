#!/usr/bin/env python3
"""Pair a revision's designed authorize, heartbeat and settle 503s with the
lines the app marks them with, by trace and request lifetime.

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

One settle 503 is excused the same way: a leased snapshot settle, or a marked
row's settle on either wire (services/fastpath_marked.py), whose
fast-path front door answered `failed` to the settle terminal
(services/fastpath_settle.forward_terminal: terminal.status == frontdoor.FAILED),
because its full-record publish or owner call failed and the gateway retries
on the same settlement identity. At most SETTLE_UNAVAILABLE_ALLOWANCE of them
are excused per gate call (TR_BILLING_5XX_SETTLE_UNAVAILABLE_ALLOWANCE), and
more fails at once (exit 3), for the same reason as heartbeats. Its mark
(routes/settlements.py, log_settle_frontdoor_failed):

    INFO trusted_router.routes.settlements billing.settle_frontdoor_failed ... trace=<32 hex>

Every other settle 503 (invalid, missing client, unreachable front door,
store errors, deadlines, admission or legacy failures), every other settle
5xx, and refund 503s are unmarked and count.
A mark excuses only a 503 of its own route: an authorize line never excuses
a heartbeat or settle 503, a heartbeat line never excuses an authorize or
settle 503, and a settle line never excuses an authorize or heartbeat 503.

The app's handler also writes "WARNING trusted_router.main
billing.strict_budget_busy ..." for the strict 503, without a trace; it does
not start with the prefix and is not a mark.

The request log carries the same trace as "projects/P/traces/<32 hex>".

Each request-log 503 is excused only by a line with its trace whose timestamp
lies in [request start, request start + latency], and each line
excuses at most one 503: an enclave that retries under one trace makes several
503s and several lines, and a real 503 among them is still left over even if a
later retry's mark is ingested before the retry's own request log. A mark that
falls in no visible request's window excuses nothing, and a mark that falls in
the windows of two or more visible requests of its route with its trace excuses
neither. A 503 with no trace, missing start timestamp or latency, or whose line
was never written or has not been ingested yet, is not excused: when in doubt,
the 503 counts.

usage: billing_5xx_lease_headroom.py REQUESTS_JSON LINES_JSON [OVERLAP_JSON]
       billing_5xx_lease_headroom.py --count JSON
       billing_5xx_lease_headroom.py --before TIMESTAMP SECONDS
       billing_5xx_lease_headroom.py --line-cutoff REQUESTS_JSON CUTOFF
       billing_5xx_lease_headroom.py --edge-cutoff EDGE_JSON CUTOFF
       billing_5xx_lease_headroom.py --edge-traces EDGE_JSON [CHUNK_SIZE]
       billing_5xx_lease_headroom.py --union-cloud-run REVISION EDGE_CR_JSON [CANDIDATE_JSON ...]
       billing_5xx_lease_headroom.py --edge-5xx EDGE_JSON CLOUD_RUN_JSON [REVISION [OVERLAP_LB_JSON]]
       billing_5xx_lease_headroom.py --candidate-503s CLOUD_RUN_JSON REVISION CUTOFF [EDGE_JSON [OVERLAP_LB_JSON]]
       billing_5xx_lease_headroom.py --candidate-overlap-503s CLOUD_RUN_JSON REVISION CUTOFF [EDGE_JSON [OVERLAP_LB_JSON]]
       billing_5xx_lease_headroom.py --keep-seen SEEN_JSON NEW_JSON [MORE_JSON ...]
       billing_5xx_lease_headroom.py --unconfirmed REQUESTS_JSON LINES_JSON OVERLAP_JSON CUTOFF SEEN_JSON
  REQUESTS_JSON:  gcloud logging read --format=json of the authorize,
                  heartbeat and settle 503s
  LINES_JSON:     gcloud logging read --format=json of the app's lines
  OVERLAP_JSON:   the same read as REQUESTS_JSON, of 503s that started before
                  SINCE or after the gate's cutoff. They are neither counted nor
                  excused; a mark that may be one of theirs excuses no other
                  request.
  EDGE_JSON:      gcloud logging read --format=json of tr-fastpath-edge-backend
                  and trusted-router-control-terminal-c1-backend
                  http_load_balancer settle and heartbeat 5xx entries
  CLOUD_RUN_JSON: gcloud logging read --format=json of us-central1 Cloud Run
                  settle and heartbeat request logs (any status) for the
                  edge-sent traces
  OVERLAP_LB_JSON: http_load_balancer settle and heartbeat 5xx entries (traced
                  or untraced) that started after the gate's cutoff, used only
                  to rule out ambiguous containment
--keep-seen prints every entry of either file, so a 503 an earlier read returned
still counts when a later read leaves it out.
--unconfirmed prints how many excused requests rest only on marks written after
CUTOFF that no earlier read returned, and adds this read's marks to SEEN_JSON.
--edge-traces prints one Cloud Logging trace filter clause per chunk of traces
that have an edge-backend settle or heartbeat 5xx sent by the edge.
--edge-5xx separates balancer-generated settle/heartbeat 5xx (statusDetails
other than response_sent_by_backend, exit 3), candidate-revision (or
missing-revision) non-503 settle/heartbeat 5xx when REVISION is given (exit 4,
matched or not), and edge-originated settle/heartbeat 5xx (exit 1) from Cloud
Run settle/heartbeat 5xx passed on by the edge (exit 0). An edge failure is
passed on only when exactly one Cloud Run entry of its trace and path (of any
status) lies wholly within the edge entry's window, has the edge entry's
status, and lies within the window of no other load balancer entry of that
trace and path (or untraced entry of that path) that the gate read (of either
backend, the control terminal backend included). One Cloud Run entry excuses at most one edge entry; two
non-overlapping edge entries of one trace can each be passed on.
Exits 0 when every 503 is paired, 1 when any is not (printing those), 2 on
unreadable input or setting, 3 on balancer 5xx or over-allowance 503s, and 4 on
a candidate revision non-503 settle/heartbeat 5xx.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit

LINE_PREFIX = "INFO trusted_router.routes.internal.gateway billing.lease_headroom_unavailable "
REBALANCE_BUSY_LINE_PREFIX = "INFO trusted_router.routes.internal.gateway billing.credit_rebalance_busy "
STRICT_BUDGET_BUSY_LINE_PREFIX = "INFO trusted_router.routes.internal.gateway billing.strict_budget_busy "
HEADROOM_RACED_LINE_PREFIX = "INFO trusted_router.routes.internal.gateway billing.credit_headroom_raced "
HEARTBEAT_OWNER_RETRY_LINE_PREFIX = "INFO trusted_router.routes.internal.gateway billing.heartbeat_owner_retry "
SETTLE_FRONTDOOR_FAILED_LINE_PREFIX = (
    "INFO trusted_router.routes.settlements billing.settle_frontdoor_failed "
)
#: The lines that excuse an authorize 503, by the name the report gives each.
LINE_PREFIXES = {
    "lease headroom": LINE_PREFIX,
    "rebalance busy": REBALANCE_BUSY_LINE_PREFIX,
    "strict budget busy": STRICT_BUDGET_BUSY_LINE_PREFIX,
    "headroom raced": HEADROOM_RACED_LINE_PREFIX,
}
#: The line that excuses a heartbeat 503.
HEARTBEAT_LINE_PREFIXES = {"heartbeat owner retry": HEARTBEAT_OWNER_RETRY_LINE_PREFIX}
#: The line that excuses a settle 503.
SETTLE_LINE_PREFIXES = {"settle frontdoor failed": SETTLE_FRONTDOOR_FAILED_LINE_PREFIX}
#: How many paired heartbeat 503s one gate call (one region's candidate
#: revision) may excuse.
#: 2026-12-01..05 saw five owner retries fleet-wide in five days, one of
#: them during a rollout.
HEARTBEAT_OWNER_RETRY_ALLOWANCE = 3
#: How many paired settle 503s one gate call (one region's candidate
#: revision) may excuse.
SETTLE_UNAVAILABLE_ALLOWANCE = 3
#: Which lines may excuse a 503 of each route.
KINDS_BY_ROUTE = {
    "authorize": tuple(LINE_PREFIXES),
    "heartbeat": tuple(HEARTBEAT_LINE_PREFIXES),
    "settle": tuple(SETTLE_LINE_PREFIXES),
}
_ALL_LINE_PREFIXES = {**LINE_PREFIXES, **HEARTBEAT_LINE_PREFIXES, **SETTLE_LINE_PREFIXES}
_ROUTE_BY_KIND = {kind: route for route, kinds in KINDS_BY_ROUTE.items() for kind in kinds}
_LINE_TRACE = re.compile(r"(?:^|\s)trace=([0-9a-f]{32})(?:\s|$)")
_REQUEST_TRACE = re.compile(r"^projects/[^/]+/traces/([0-9a-fA-F]{32})$")
_SAFE_TRACE_RESOURCE = re.compile(r"^projects/([A-Za-z0-9._:-]+)/traces/([0-9a-fA-F]{32})$")
EDGE_TRACE_CHUNK_SIZE = 25
_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
_TIMESTAMP = re.compile(
    r"\A([0-9]{4}-[0-9]{2}-[0-9]{2})[Tt]([0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.([0-9]{1,9}))?([Zz]|[+-][0-9]{2}:[0-9]{2})\Z"
)
_LATENCY = re.compile(r"\A([0-9]+)(?:\.([0-9]{1,9}))?s\Z")
# Exact URL paths of the designed 503 routes; parsed from the URL's path alone
# so a query string or prefix path can never match.
SETTLE_UNVERSIONED_PATH = "/internal/gateway/settle"
HEARTBEAT_UNVERSIONED_PATH = "/internal/gateway/heartbeat"
EDGE_TERMINAL_UNVERSIONED_PATHS = frozenset({
    SETTLE_UNVERSIONED_PATH,
    HEARTBEAT_UNVERSIONED_PATH,
})
EDGE_BACKEND = "tr-fastpath-edge-backend"
CONTROL_TERMINAL_C1_BACKEND = "trusted-router-control-terminal-c1-backend"
EDGE_BACKEND_SENT = "response_sent_by_backend"
_ROUTE_PATHS = {
    "/internal/gateway/authorize": "authorize",
    "/v1/internal/gateway/authorize": "authorize",
    "/internal/gateway/heartbeat": "heartbeat",
    "/v1/internal/gateway/heartbeat": "heartbeat",
    "/internal/gateway/settle": "settle",
    "/v1/internal/gateway/settle": "settle",
}


def request_trace(entry: dict[str, Any]) -> str | None:
    match = _REQUEST_TRACE.match(str(entry.get("trace") or ""))
    return match.group(1).lower() if match else None


def request_status(entry: dict[str, Any]) -> int | None:
    """The HTTP status code of a request log entry, or None when absent or
    not an integer."""
    http = entry.get("httpRequest")
    status = http.get("status") if isinstance(http, dict) else None
    return status if type(status) is int else None


def request_path(entry: dict[str, Any]) -> str | None:
    """The exact URL path of a request log entry, or None when invalid."""
    http = entry.get("httpRequest")
    url = http.get("requestUrl") if isinstance(http, dict) else None
    if not isinstance(url, str):
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.fragment:
        return None
    return parsed.path


def request_route(entry: dict[str, Any]) -> str | None:
    """The route of a request log entry by its URL path: authorize, heartbeat
    or settle, or None for any other URL (or none), which no line excuses."""
    path = request_path(entry)
    return _ROUTE_PATHS.get(path) if path is not None else None


def status_details(entry: dict[str, Any]) -> str | None:
    """The load balancer log's jsonPayload.statusDetails, or None."""
    payload = entry.get("jsonPayload")
    details = payload.get("statusDetails") if isinstance(payload, dict) else None
    return details if isinstance(details, str) else None


def backend_service_name(entry: dict[str, Any]) -> str | None:
    """The load balancer log's resource.labels.backend_service_name, or None."""
    resource = entry.get("resource")
    if not isinstance(resource, dict):
        return None
    labels = resource.get("labels")
    if not isinstance(labels, dict):
        return None
    name = labels.get("backend_service_name")
    return name if isinstance(name, str) else None


def revision_name(entry: dict[str, Any]) -> str | None:
    """The Cloud Run log's resource.labels.revision_name, or None."""
    resource = entry.get("resource")
    if not isinstance(resource, dict):
        return None
    labels = resource.get("labels")
    if not isinstance(labels, dict):
        return None
    name = labels.get("revision_name")
    return name if isinstance(name, str) else None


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


def parse_timestamp_ns(raw: Any) -> int | None:
    """An RFC 3339 timestamp string as integer nanoseconds since the Unix
    epoch, or None when absent or malformed."""
    if not isinstance(raw, str):
        return None
    match = _TIMESTAMP.match(raw)
    if not match:
        return None
    date_part, time_part, frac, tz = match.groups()
    offset = "+00:00" if tz in {"Z", "z"} else tz
    try:
        base = dt.datetime.fromisoformat(f"{date_part}T{time_part}{offset}")
    except ValueError:
        return None
    delta = base - _EPOCH
    whole_seconds = delta.days * 86400 + delta.seconds
    nanos = int((frac or "").ljust(9, "0"), 10)
    return whole_seconds * 1_000_000_000 + nanos


def format_timestamp_ns(ns: int) -> str:
    """Format integer nanoseconds since the Unix epoch as RFC 3339 UTC."""
    whole_seconds, nanos = divmod(ns, 1_000_000_000)
    try:
        stamp = (_EPOCH + dt.timedelta(seconds=whole_seconds)).replace(tzinfo=None).isoformat(
            timespec="seconds"
        )
    except OverflowError as exc:
        raise ValueError(f"timestamp out of range: {ns}") from exc
    if nanos % 1000 == 0:
        return f"{stamp}.{nanos // 1000:06d}Z"
    return f"{stamp}.{nanos:09d}Z"


def request_latency_ns(entry: dict[str, Any]) -> int | None:
    """The non-negative httpRequest.latency duration in integer nanoseconds,
    or None when absent or malformed."""
    http = entry.get("httpRequest")
    raw = http.get("latency") if isinstance(http, dict) else None
    if not isinstance(raw, str):
        return None
    match = _LATENCY.match(raw)
    if not match:
        return None
    whole, frac = match.groups()
    return int(whole, 10) * 1_000_000_000 + int((frac or "").ljust(9, "0"), 10)


def request_window_ns(entry: dict[str, Any]) -> tuple[int, int] | None:
    """The [start, start + latency] lifetime window of a request log entry in
    nanoseconds, or None when start or latency is missing or invalid."""
    start = parse_timestamp_ns(entry.get("timestamp"))
    latency = request_latency_ns(entry)
    if start is None or latency is None:
        return None
    return start, start + latency


def _eligible_request(entry: dict[str, Any]) -> tuple[str, str, int, int] | None:
    if request_status(entry) != 503:
        return None
    trace = request_trace(entry)
    route = request_route(entry)
    window = request_window_ns(entry)
    if trace is None or route is None or window is None:
        return None
    return trace, route, window[0], window[1]


def line_cutoff(requests: list[dict[str, Any]], base_cutoff: str) -> str:
    """The upper bound for a mark-line read: the later of base_cutoff
    (cutoff + grace) and the latest end (start + latency) among the eligible
    requests read on that attempt."""
    base_ns = parse_timestamp_ns(base_cutoff)
    if base_ns is None:
        raise ValueError(f"invalid line cutoff: {base_cutoff!r}")
    latest_ns = base_ns
    for entry in requests:
        eligible = _eligible_request(entry)
        if eligible is not None and eligible[3] > latest_ns:
            latest_ns = eligible[3]
    if latest_ns == base_ns:
        return base_cutoff
    return format_timestamp_ns(latest_ns)


def edge_cutoff(entries: list[dict[str, Any]], base_cutoff: str) -> str:
    """The upper bound for reading Cloud Run request logs that may match edge
    load balancer 5xx entries: the later of base_cutoff and the latest
    start + latency among the edge entries."""
    base_ns = parse_timestamp_ns(base_cutoff)
    if base_ns is None:
        raise ValueError(f"invalid edge cutoff: {base_cutoff!r}")
    latest_ns = base_ns
    for entry in entries:
        window = request_window_ns(entry)
        if window is not None and window[1] > latest_ns:
            latest_ns = window[1]
    if latest_ns == base_ns:
        return base_cutoff
    return format_timestamp_ns(latest_ns)


def edge_trace_clauses(
    edge_entries: Sequence[dict[str, Any]],
    chunk_size: int = EDGE_TRACE_CHUNK_SIZE,
) -> list[str]:
    """Build Cloud Logging trace filter clauses, in chunks of chunk_size, for
    every trace that has an edge-backend settle or heartbeat 5xx sent by the
    edge."""
    if chunk_size <= 0:
        raise ValueError(f"chunk size must be positive: {chunk_size}")
    traces: set[str] = set()
    for entry in edge_entries:
        backend = backend_service_name(entry)
        if backend not in {EDGE_BACKEND, None}:
            continue
        if status_details(entry) != EDGE_BACKEND_SENT:
            continue
        status = request_status(entry)
        if status is None or not 500 <= status < 600:
            continue
        if request_path(entry) not in EDGE_TERMINAL_UNVERSIONED_PATHS:
            continue
        if request_window_ns(entry) is None:
            continue
        raw_trace = entry.get("trace")
        if not isinstance(raw_trace, str) or not _REQUEST_TRACE.match(raw_trace):
            continue
        safe = _SAFE_TRACE_RESOURCE.match(raw_trace)
        if safe is None:
            raise ValueError(f"unsafe trace resource name: {raw_trace!r}")
        traces.add(f"projects/{safe.group(1)}/traces/{safe.group(2).lower()}")
    ordered = sorted(traces)
    clauses: list[str] = []
    for offset in range(0, len(ordered), chunk_size):
        chunk = ordered[offset : offset + chunk_size]
        clauses.append("(" + " OR ".join(f'trace="{trace}"' for trace in chunk) + ")")
    return clauses


def _match_edge_5xx(
    edge_entries: list[dict[str, Any]],
    cloud_run_entries: list[dict[str, Any]],
    *,
    candidate_revision: str | None = None,
    overlap_lb_entries: Sequence[dict[str, Any]] = (),
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], set[int], set[int]]:
    """Separate load balancer settle and heartbeat 5xx into balancer-generated
    failures, edge-originated failures, candidate-revision non-503 failures,
    matched edge entry indices, and matched Cloud Run entry indices.

    For trusted-router-control-terminal-c1-backend, any entry whose
    jsonPayload.statusDetails is not response_sent_by_backend is a balancer
    failure; response_sent_by_backend is Cloud Run's own answer, not an edge
    failure, but still participates as a load balancer entry of its trace and
    path so its Cloud Run response cannot excuse a concurrent edge failure.

    For tr-fastpath-edge-backend, any entry whose statusDetails is not
    response_sent_by_backend is a balancer failure and is never excused. An
    entry sent by the edge is passed on from Cloud Run only when:
      1. exactly one Cloud Run entry of its trace and path (of any status) lies
         wholly within the edge entry's window,
      2. it has the edge entry's status, and
      3. it lies within the window of no other load balancer entry of that
         trace and path (or untraced entry of that path) that the gate read (of
         either backend, including trusted-router-control-terminal-c1-backend
         and any post-cutoff overlap entries).
    One Cloud Run entry excuses at most one edge entry; non-overlapping edge
    entries of one trace can each be passed on. Every Cloud Run 5xx of
    candidate_revision (or missing revision_name) that is not a 503 is a
    candidate failure, matched to an edge entry or not.
    """
    balancer_failures: list[dict[str, Any]] = []
    edge_sent_indices: list[int] = []
    eligible_edge_sent: list[tuple[int, str, str, int, tuple[int, int]]] = []
    lb_by_trace_path: dict[tuple[str, str], list[tuple[int, tuple[int, int] | None]]] = {}
    untraced_lb_windows: list[tuple[int, str | None, tuple[int, int] | None]] = []
    unreadable_traces: set[str] = set()

    for index, entry in enumerate(edge_entries):
        backend = backend_service_name(entry)
        details = status_details(entry)
        trace = request_trace(entry)
        status = request_status(entry)
        path = request_path(entry)
        window = request_window_ns(entry)
        if trace is not None:
            if status is None or window is None or path is None:
                unreadable_traces.add(trace)
            elif path in EDGE_TERMINAL_UNVERSIONED_PATHS:
                lb_by_trace_path.setdefault((trace, path), []).append((index, window))
        else:
            if status is None or path is None or window is None:
                untraced_lb_windows.append((index, None, None))
            elif path in EDGE_TERMINAL_UNVERSIONED_PATHS:
                untraced_lb_windows.append((index, path, window))
        if backend == CONTROL_TERMINAL_C1_BACKEND:
            if details != EDGE_BACKEND_SENT:
                balancer_failures.append(entry)
            continue
        if details != EDGE_BACKEND_SENT:
            balancer_failures.append(entry)
            continue
        edge_sent_indices.append(index)
        if (
            backend not in {EDGE_BACKEND, None}
            or trace is None
            or status is None
            or not 500 <= status < 600
            or path not in EDGE_TERMINAL_UNVERSIONED_PATHS
            or window is None
        ):
            continue
        eligible_edge_sent.append((index, trace, path, status, window))

    for offset, entry in enumerate(overlap_lb_entries):
        entry_id = len(edge_entries) + offset
        trace = request_trace(entry)
        status = request_status(entry)
        path = request_path(entry)
        window = request_window_ns(entry)
        if trace is not None:
            if status is None or window is None or path is None:
                unreadable_traces.add(trace)
            elif path in EDGE_TERMINAL_UNVERSIONED_PATHS:
                lb_by_trace_path.setdefault((trace, path), []).append((entry_id, window))
        else:
            if status is None or path is None or window is None:
                untraced_lb_windows.append((entry_id, None, None))
            elif path in EDGE_TERMINAL_UNVERSIONED_PATHS:
                untraced_lb_windows.append((entry_id, path, window))

    candidate_failures: list[dict[str, Any]] = []
    cr_by_trace_path: dict[tuple[str, str], list[tuple[int, int, tuple[int, int]]]] = {}
    for cr_idx, entry in enumerate(cloud_run_entries):
        resource = entry.get("resource")
        if resource is not None:
            if not isinstance(resource, dict) or resource.get("type") != "cloud_run_revision":
                continue
        status = request_status(entry)
        if (
            candidate_revision is not None
            and status is not None
            and 500 <= status < 600
            and status != 503
        ):
            rev = revision_name(entry)
            if rev is None or rev == candidate_revision:
                candidate_failures.append(entry)
        trace = request_trace(entry)
        if trace is None:
            continue
        window = request_window_ns(entry)
        path = request_path(entry)
        if status is None or window is None or path is None:
            unreadable_traces.add(trace)
            continue
        if path not in EDGE_TERMINAL_UNVERSIONED_PATHS:
            continue
        cr_by_trace_path.setdefault((trace, path), []).append((cr_idx, status, window))

    matched_edge: set[int] = set()
    matched_cr: set[int] = set()
    for edge_idx, trace, edge_path, edge_status, (edge_start, edge_end) in eligible_edge_sent:
        if trace in unreadable_traces:
            continue
        contained = [
            (cr_idx, cr_status, cr_window)
            for cr_idx, cr_status, cr_window in cr_by_trace_path.get((trace, edge_path), ())
            if edge_start <= cr_window[0] and cr_window[1] <= edge_end
        ]
        if len(contained) != 1:
            continue
        cr_idx, cr_status, (cr_start, cr_end) = contained[0]
        if cr_status != edge_status:
            continue
        if any(
            other_id != edge_idx
            and (
                other_window is None
                or (other_window[0] <= cr_start and cr_end <= other_window[1])
            )
            for other_id, other_window in lb_by_trace_path.get((trace, edge_path), ())
        ):
            continue
        if any(
            other_id != edge_idx
            and (other_path is None or other_path == edge_path)
            and (
                other_window is None
                or (other_window[0] <= cr_start and cr_end <= other_window[1])
            )
            for other_id, other_path, other_window in untraced_lb_windows
        ):
            continue
        if cr_idx in matched_cr:
            continue
        matched_edge.add(edge_idx)
        matched_cr.add(cr_idx)

    edge_own_failures = [
        edge_entries[index]
        for index in edge_sent_indices
        if index not in matched_edge
    ]
    return balancer_failures, edge_own_failures, candidate_failures, matched_edge, matched_cr


def _evaluate_edge_5xx(
    edge_entries: list[dict[str, Any]],
    cloud_run_entries: list[dict[str, Any]],
    *,
    candidate_revision: str | None = None,
    overlap_lb_entries: Sequence[dict[str, Any]] = (),
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], int]:
    """Evaluate load balancer settle and heartbeat 5xx against Cloud Run entries."""
    balancer_failures, edge_own_failures, candidate_failures, matched_edge, _matched_cr = _match_edge_5xx(
        edge_entries,
        cloud_run_entries,
        candidate_revision=candidate_revision,
        overlap_lb_entries=overlap_lb_entries,
    )
    return balancer_failures, edge_own_failures, candidate_failures, len(matched_edge)


def pair_edge_5xx(
    edge_entries: list[dict[str, Any]],
    cloud_run_entries: list[dict[str, Any]],
    *,
    overlap_lb_entries: Sequence[dict[str, Any]] = (),
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Separate load balancer settle and heartbeat 5xx into balancer-generated
    failures, edge-originated failures, and Cloud Run 5xx passed on by the edge."""
    balancer_failures, edge_own_failures, _candidate, passed_on = _evaluate_edge_5xx(
        edge_entries, cloud_run_entries, overlap_lb_entries=overlap_lb_entries,
    )
    return balancer_failures, edge_own_failures, passed_on


def _cloud_run_entry_key(
    entry: dict[str, Any],
    candidate_revision: str,
    *,
    from_candidate_read: bool,
) -> tuple[str, str]:
    if not from_candidate_read:
        resource = entry.get("resource")
        if resource is not None and (
            not isinstance(resource, dict) or resource.get("type") != "cloud_run_revision"
        ):
            return ("__other__", json.dumps(entry, sort_keys=True))
    rev = revision_name(entry)
    rev_key = candidate_revision if (rev is None or rev == candidate_revision) else rev
    body = {key: value for key, value in entry.items() if key != "resource"}
    return (rev_key, json.dumps(body, sort_keys=True))


def union_cloud_run(
    edge_cr_entries: Sequence[dict[str, Any]],
    candidate_entry_sets: Sequence[Sequence[dict[str, Any]]],
    candidate_revision: str,
) -> list[dict[str, Any]]:
    """Return the union of Cloud Run entries from by-trace reads and candidate
    reads without double-counting a candidate entry whose only difference
    across reads is the resource field."""
    by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for entry in edge_cr_entries:
        key = _cloud_run_entry_key(entry, candidate_revision, from_candidate_read=False)
        by_key.setdefault(key, []).append(entry)
    for candidate_entries in candidate_entry_sets:
        seen_in_set: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for entry in candidate_entries:
            key = _cloud_run_entry_key(entry, candidate_revision, from_candidate_read=True)
            seen_in_set.setdefault(key, []).append(entry)
        for key, entries in seen_in_set.items():
            existing = by_key.setdefault(key, [])
            if len(entries) > len(existing):
                existing.extend(entries[len(existing) :])
    return [entry for entries in by_key.values() for entry in entries]


def _partition_candidate_503s(
    cloud_run_entries: list[dict[str, Any]],
    candidate_revision: str,
    cutoff: str,
    *,
    edge_entries: Sequence[dict[str, Any]] = (),
    overlap_lb_entries: Sequence[dict[str, Any]] = (),
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split candidate (or missing-revision) 503 entries into promoted entries
    (started at or before cutoff, missing a parseable start, or excused an edge
    entry) and unpromoted post-cutoff entries (which still take part in mark
    ambiguity)."""
    cutoff_ns = parse_timestamp_ns(cutoff)
    if cutoff_ns is None:
        raise ValueError(f"invalid cutoff: {cutoff!r}")
    matched_cr: set[int] = set()
    if edge_entries:
        _bal, _own, _cand, _me, matched_cr = _match_edge_5xx(
            list(edge_entries),
            cloud_run_entries,
            candidate_revision=candidate_revision,
            overlap_lb_entries=overlap_lb_entries,
        )
    promoted: list[dict[str, Any]] = []
    overlap_only: list[dict[str, Any]] = []
    for cr_idx, entry in enumerate(cloud_run_entries):
        resource = entry.get("resource")
        if resource is not None:
            if not isinstance(resource, dict) or resource.get("type") != "cloud_run_revision":
                continue
        if request_status(entry) != 503:
            continue
        rev = revision_name(entry)
        if rev is not None and rev != candidate_revision:
            continue
        normalized = {key: value for key, value in entry.items() if key != "resource"}
        start_ns = parse_timestamp_ns(entry.get("timestamp"))
        if cr_idx not in matched_cr and start_ns is not None and start_ns > cutoff_ns:
            overlap_only.append(normalized)
        else:
            promoted.append(normalized)
    return promoted, overlap_only


def candidate_503s(
    cloud_run_entries: list[dict[str, Any]],
    candidate_revision: str,
    cutoff: str,
    *,
    edge_entries: Sequence[dict[str, Any]] = (),
    overlap_lb_entries: Sequence[dict[str, Any]] = (),
) -> list[dict[str, Any]]:
    """Return candidate (or missing-revision) 503 entries from
    cloud_run_entries that either started at or before cutoff or excused an
    edge entry (whatever their start time), normalized to the candidate 503
    read schema."""
    return _partition_candidate_503s(
        cloud_run_entries,
        candidate_revision,
        cutoff,
        edge_entries=edge_entries,
        overlap_lb_entries=overlap_lb_entries,
    )[0]


def candidate_overlap_503s(
    cloud_run_entries: list[dict[str, Any]],
    candidate_revision: str,
    cutoff: str,
    *,
    edge_entries: Sequence[dict[str, Any]] = (),
    overlap_lb_entries: Sequence[dict[str, Any]] = (),
) -> list[dict[str, Any]]:
    """Return post-cutoff candidate (or missing-revision) 503 entries from
    cloud_run_entries that were not promoted into candidate_503s, normalized
    to the candidate 503 read schema so they still take part in mark
    ambiguity."""
    return _partition_candidate_503s(
        cloud_run_entries,
        candidate_revision,
        cutoff,
        edge_entries=edge_entries,
        overlap_lb_entries=overlap_lb_entries,
    )[1]


def merge(seen: list[dict[str, Any]], new: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every entry of either read: an entry both returned once, and equal
    entries as many times as the read that returned more of them."""
    counts_seen = Counter(json.dumps(entry, sort_keys=True) for entry in seen)
    counts_new = Counter(json.dumps(entry, sort_keys=True) for entry in new)
    return [json.loads(text) for text in (counts_seen | counts_new).elements()]


def _sole_marks(
    requests: list[dict[str, Any]], lines: list[dict[str, Any]], overlapping: Sequence[dict[str, Any]],
) -> list[tuple[int, str, int, dict[str, Any]]]:
    """Each mark that can be only one visible request's: the request's index,
    the mark's kind, its timestamp and its log entry, in the order the lines
    were read."""
    by_trace_route: dict[tuple[str, str], list[tuple[int, int, int]]] = {}
    for index, entry in enumerate(requests):
        eligible = _eligible_request(entry)
        if eligible is not None:
            trace, route, start, end = eligible
            by_trace_route.setdefault((trace, route), []).append((index, start, end))

    # A post-cutoff candidate 503 promoted into requests (because it excused a
    # pre-cutoff edge entry) can also appear in the post-cutoff overlap read;
    # subtract entries already in requests so it does not make its own mark
    # look ambiguous.
    def _candidate_body(entry: dict[str, Any]) -> str:
        return json.dumps({key: value for key, value in entry.items() if key != "resource"}, sort_keys=True)

    request_counts = Counter(_candidate_body(entry) for entry in requests)
    overlap_counts = Counter(_candidate_body(entry) for entry in overlapping)
    overlaps: list[tuple[str | None, str | None, int | None, int | None]] = []
    for text in (overlap_counts - request_counts).elements():
        entry = json.loads(text)
        started, latency = parse_timestamp_ns(entry.get("timestamp")), request_latency_ns(entry)
        ended = None if started is None or latency is None else started + latency
        overlaps.append((request_trace(entry), request_route(entry), started, ended))

    marks: list[tuple[int, str, int, dict[str, Any]]] = []
    for entry in lines:
        kind = line_kind(entry)
        mark_trace = line_trace(entry)
        ts = parse_timestamp_ns(entry.get("timestamp"))
        if kind is None or mark_trace is None or ts is None:
            continue
        route = _ROUTE_BY_KIND[kind]
        candidates = [
            index
            for index, start, end in by_trace_route.get((mark_trace, route), ())
            if start <= ts <= end
        ]
        if len(candidates) != 1 or any(
            other_trace in {mark_trace, None}
            and other_route in {route, None}
            and (started is None or started <= ts)
            and (ended is None or ts <= ended)
            for other_trace, other_route, started, ended in overlaps
        ):
            continue
        marks.append((candidates[0], kind, ts, entry))
    return marks


def pair(
    requests: list[dict[str, Any]], lines: list[dict[str, Any]],
    overlapping: Sequence[dict[str, Any]] = (),
) -> tuple[list[dict[str, Any]], Counter[str]]:
    """The request-log 503s that no line excuses, and how many each kind of
    line excused. A mark excuses a 503 only when it has the same trace, is
    allowed by the request's route (KINDS_BY_ROUTE), and its timestamp lies in
    [request start, request start + latency]. Matching is one-to-one:
    a mark falling in no visible request's window excuses nothing, and one
    falling in two or more visible requests' windows with its trace excuses
    neither. The requests in overlapping are visible in that sense only: they
    are neither returned nor excused, and whatever one of them does not say
    (its trace, route, start or latency) is taken as the value that keeps a
    mark ambiguous."""
    matched: set[int] = set()
    excused: Counter[str] = Counter()
    for index, kind, _ts, _entry in _sole_marks(requests, lines, overlapping):
        if index not in matched:
            matched.add(index)
            excused[kind] += 1

    left = [entry for index, entry in enumerate(requests) if index not in matched]
    return left, excused


def unconfirmed(
    requests: list[dict[str, Any]], lines: list[dict[str, Any]], overlapping: Sequence[dict[str, Any]],
    cutoff: str, seen: list[Any],
) -> tuple[int, list[Any]]:
    """How many excused requests rest only on marks no earlier read returned,
    and the marks seen so far, this read's included.

    A mark written after the cutoff may be that of a request that started
    after it and whose own log is still on its way, so it has to be there, and
    still be one request's alone, in a later read. A mark written by the
    cutoff cannot be such a request's."""
    cutoff_ns = parse_timestamp_ns(cutoff)
    if cutoff_ns is None:
        raise ValueError(f"invalid cutoff: {cutoff!r}")
    confirmed: dict[int, bool] = {}
    marks = list(seen)
    for index, _kind, ts, entry in _sole_marks(requests, lines, overlapping):
        eligible = _eligible_request(requests[index])
        assert eligible is not None  # only such a request has a mark
        # The whole entry: two lines may differ only in what they say.
        mark = [*eligible, entry]
        confirmed[index] = confirmed.get(index, False) or ts <= cutoff_ns or mark in seen
        if mark not in marks:
            marks.append(mark)
    return sum(not ok for ok in confirmed.values()), marks


def unpaired(requests: list[dict[str, Any]], lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The request-log 503s that no line of the app excuses."""
    return pair(requests, lines)[0]


def _load(path: str) -> list[dict[str, Any]]:
    with open(path, encoding="utf-8") as handle:
        text = handle.read().strip()
    if not text:
        raise ValueError(f"{path}: empty input; expected a JSON list of log entries")
    data = json.loads(text)
    if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
        raise ValueError(f"{path}: expected a JSON list of log entries")
    return data


def _allowance(environ: Mapping[str, str], env_var: str, default: int) -> int:
    raw = environ.get(env_var, "").strip()
    if not raw:
        return default
    if not raw.isascii() or not raw.isdigit():
        raise ValueError(f"{env_var}={raw!r}: expected a whole number of 0 or more")
    return int(raw, 10)


def heartbeat_retry_allowance(environ: Mapping[str, str]) -> int:
    """TR_BILLING_5XX_HEARTBEAT_RETRY_ALLOWANCE, a whole number of 0 or
    more; unset or empty is HEARTBEAT_OWNER_RETRY_ALLOWANCE. Anything else
    raises ValueError, which the gate reports as a setting it could not read
    (exit 2), not as an unpaired 503 it would retry."""
    return _allowance(
        environ, "TR_BILLING_5XX_HEARTBEAT_RETRY_ALLOWANCE", HEARTBEAT_OWNER_RETRY_ALLOWANCE
    )


def settle_unavailable_allowance(environ: Mapping[str, str]) -> int:
    """TR_BILLING_5XX_SETTLE_UNAVAILABLE_ALLOWANCE, a whole number of 0 or
    more; unset or empty is SETTLE_UNAVAILABLE_ALLOWANCE. Anything else
    raises ValueError, which the gate reports as a setting it could not read
    (exit 2), not as an unpaired 503 it would retry."""
    return _allowance(
        environ, "TR_BILLING_5XX_SETTLE_UNAVAILABLE_ALLOWANCE", SETTLE_UNAVAILABLE_ALLOWANCE
    )


def main(argv: list[str]) -> int:
    if len(argv) == 3 and argv[1] == "--count":
        try:
            print(len(_load(argv[2])))
        except (OSError, ValueError) as exc:
            print(f"unreadable gate input: {exc}", file=sys.stderr)
            return 2
        return 0
    if len(argv) == 4 and argv[1] == "--before":
        try:
            since_ns = parse_timestamp_ns(argv[2])
            if since_ns is None:
                raise ValueError(f"invalid timestamp: {argv[2]!r}")
            if not argv[3].isascii() or not argv[3].isdigit():
                raise ValueError(f"invalid seconds: {argv[3]!r}")
            print(format_timestamp_ns(since_ns - int(argv[3], 10) * 1_000_000_000))
        except ValueError as exc:
            print(f"unreadable gate input: {exc}", file=sys.stderr)
            return 2
        return 0
    if len(argv) == 4 and argv[1] == "--line-cutoff":
        try:
            print(line_cutoff(_load(argv[2]), argv[3]))
        except (OSError, ValueError) as exc:
            print(f"unreadable gate input: {exc}", file=sys.stderr)
            return 2
        return 0
    if len(argv) == 4 and argv[1] == "--edge-cutoff":
        try:
            print(edge_cutoff(_load(argv[2]), argv[3]))
        except (OSError, ValueError) as exc:
            print(f"unreadable gate input: {exc}", file=sys.stderr)
            return 2
        return 0
    if len(argv) in {3, 4} and argv[1] == "--edge-traces":
        try:
            chunk_size = EDGE_TRACE_CHUNK_SIZE
            if len(argv) == 4:
                if not argv[3].isascii() or not argv[3].isdigit():
                    raise ValueError(f"invalid chunk size: {argv[3]!r}")
                chunk_size = int(argv[3], 10)
            for clause in edge_trace_clauses(_load(argv[2]), chunk_size):
                print(clause)
        except (OSError, ValueError) as exc:
            print(f"unreadable gate input: {exc}", file=sys.stderr)
            return 2
        return 0
    if len(argv) >= 4 and argv[1] == "--union-cloud-run":
        try:
            edge_cr_entries = _load(argv[3])
            candidate_sets = [_load(path) for path in argv[4:]]
            print(json.dumps(union_cloud_run(edge_cr_entries, candidate_sets, argv[2])))
        except (OSError, ValueError) as exc:
            print(f"unreadable gate input: {exc}", file=sys.stderr)
            return 2
        return 0
    if len(argv) in {5, 6, 7} and argv[1] in {"--candidate-503s", "--candidate-overlap-503s"}:
        try:
            edge_entries = _load(argv[5]) if len(argv) >= 6 else []
            overlap_lb_entries = _load(argv[6]) if len(argv) == 7 else []
            picker = candidate_503s if argv[1] == "--candidate-503s" else candidate_overlap_503s
            print(
                json.dumps(
                    picker(
                        _load(argv[2]),
                        argv[3],
                        argv[4],
                        edge_entries=edge_entries,
                        overlap_lb_entries=overlap_lb_entries,
                    )
                )
            )
        except (OSError, ValueError) as exc:
            print(f"unreadable gate input: {exc}", file=sys.stderr)
            return 2
        return 0
    if len(argv) in {4, 5, 6} and argv[1] == "--edge-5xx":
        try:
            edge_entries, cloud_run_entries = _load(argv[2]), _load(argv[3])
            overlap_lb_entries = _load(argv[5]) if len(argv) == 6 else []
        except (OSError, ValueError) as exc:
            print(f"unreadable gate input: {exc}", file=sys.stderr)
            return 2
        candidate_rev = argv[4] if len(argv) >= 5 else None
        balancer_failures, edge_own_failures, candidate_failures, passed_on = _evaluate_edge_5xx(
            edge_entries,
            cloud_run_entries,
            candidate_revision=candidate_rev,
            overlap_lb_entries=overlap_lb_entries,
        )
        print(
            f"edge settle/heartbeat 5xx: {len(edge_entries)}, passed on from Cloud Run: {passed_on}, "
            f"edge own: {len(edge_own_failures)}, balancer: {len(balancer_failures)}"
        )
        for entry in balancer_failures:
            http = entry.get("httpRequest") or {}
            print(
                f"balancer 5xx: {entry.get('timestamp')} {http.get('requestUrl')} "
                f"{http.get('status')} backend={backend_service_name(entry) or '-'} "
                f"statusDetails={status_details(entry) or '-'} "
                f"trace={entry.get('trace') or '-'}"
            )
        for entry in candidate_failures:
            http = entry.get("httpRequest") or {}
            print(
                f"candidate settle/heartbeat 5xx: {entry.get('timestamp')} {http.get('requestUrl')} "
                f"{http.get('status')} revision={revision_name(entry) or '-'} "
                f"trace={entry.get('trace') or '-'}"
            )
        for entry in edge_own_failures:
            http = entry.get("httpRequest") or {}
            print(
                f"edge own 5xx: {entry.get('timestamp')} {http.get('requestUrl')} "
                f"{http.get('status')} trace={entry.get('trace') or '-'}"
            )
        if balancer_failures:
            return 3
        if candidate_failures:
            return 4
        if edge_own_failures:
            return 1
        return 0
    if len(argv) == 7 and argv[1] == "--unconfirmed":
        try:
            with open(argv[6], encoding="utf-8") as handle:
                seen = json.load(handle)
            if not isinstance(seen, list):
                raise ValueError(f"{argv[6]}: expected a JSON list of marks")
            count, seen = unconfirmed(_load(argv[2]), _load(argv[3]), _load(argv[4]), argv[5], seen)
            with open(argv[6], "w", encoding="utf-8") as handle:
                json.dump(seen, handle)
        except (OSError, ValueError) as exc:
            print(f"unreadable gate input: {exc}", file=sys.stderr)
            return 2
        print(count)
        return 0
    if len(argv) >= 4 and argv[1] == "--keep-seen":
        try:
            merged = _load(argv[2])
            for path in argv[3:]:
                merged = merge(merged, _load(path))
            print(json.dumps(merged))
        except (OSError, ValueError) as exc:
            print(f"unreadable gate input: {exc}", file=sys.stderr)
            return 2
        return 0
    if len(argv) not in {3, 4} or argv[1].startswith("--"):
        print(
            "usage: billing_5xx_lease_headroom.py REQUESTS_JSON LINES_JSON [OVERLAP_JSON]",
            file=sys.stderr,
        )
        return 2
    try:
        hb_allowance = heartbeat_retry_allowance(os.environ)
        settle_allowance = settle_unavailable_allowance(os.environ)
    except ValueError as exc:
        print(f"unreadable gate setting: {exc}")
        return 2
    try:
        requests, lines = _load(argv[1]), _load(argv[2])
        overlapping = _load(argv[3]) if len(argv) == 4 else []
    except (OSError, ValueError) as exc:
        print(f"unreadable gate input: {exc}", file=sys.stderr)
        return 2
    left, excused = pair(requests, lines, overlapping)
    authorizes = [entry for entry in requests if request_route(entry) == "authorize"]
    authorizes_left = [entry for entry in left if request_route(entry) == "authorize"]
    heartbeats = [entry for entry in requests if request_route(entry) == "heartbeat"]
    heartbeats_left = [entry for entry in left if request_route(entry) == "heartbeat"]
    settles = [entry for entry in requests if request_route(entry) == "settle"]
    settles_left = [entry for entry in left if request_route(entry) == "settle"]
    kinds = ", ".join(f"{kind}: {excused[kind]}" for kind in LINE_PREFIXES)
    print(f"authorize 503s: {len(authorizes)}, paired with a line of the app: "
          f"{len(authorizes) - len(authorizes_left)} ({kinds}), unpaired: {len(authorizes_left)}")
    if heartbeats:
        print(f"heartbeat 503s: {len(heartbeats)}, paired with an owner-retry line: "
              f"{len(heartbeats) - len(heartbeats_left)}, unpaired: {len(heartbeats_left)}")
    if settles:
        print(f"settle 503s: {len(settles)}, paired with a frontdoor-failed line: "
              f"{len(settles) - len(settles_left)}, unpaired: {len(settles_left)}")
    for entry in left:
        http = entry.get("httpRequest") or {}
        print(f"unpaired 503: {entry.get('timestamp')} {http.get('requestUrl')} "
              f"{http.get('status')} trace={entry.get('trace') or '-'}")
    # Over the allowance is final, so it fails before any retry: only a 503
    # for this route can be excused (KINDS_BY_ROUTE), and logs only grow, so
    # more than the allowance of them already exist and no later re-read of
    # requests and lines can pass them all.
    over_allowance = False
    if excused["heartbeat owner retry"] > hb_allowance:
        print(f"heartbeat owner-retry 503s: {excused['heartbeat owner retry']}, "
              f"more than the {hb_allowance} one region's rollout may excuse")
        over_allowance = True
    if excused["settle frontdoor failed"] > settle_allowance:
        print(f"settle frontdoor-failed 503s: {excused['settle frontdoor failed']}, "
              f"more than the {settle_allowance} one region's rollout may excuse")
        over_allowance = True
    if over_allowance:
        return 3
    if left:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
