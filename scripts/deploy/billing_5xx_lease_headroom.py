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
       billing_5xx_lease_headroom.py --line-cutoff REQUESTS_JSON CUTOFF
       billing_5xx_lease_headroom.py --edge-cutoff EDGE_JSON CUTOFF
       billing_5xx_lease_headroom.py --edge-5xx EDGE_JSON CLOUD_RUN_JSON
       billing_5xx_lease_headroom.py --keep-seen SEEN_JSON NEW_JSON
       billing_5xx_lease_headroom.py --unconfirmed REQUESTS_JSON LINES_JSON OVERLAP_JSON CUTOFF SEEN_JSON
  REQUESTS_JSON:  gcloud logging read --format=json of the authorize,
                  heartbeat and settle 503s
  LINES_JSON:     gcloud logging read --format=json of the app's lines
  OVERLAP_JSON:   the same read as REQUESTS_JSON, of 503s that started after the
                  gate's cutoff. They are neither counted nor excused; a mark
                  that may be one of theirs excuses no other request.
  EDGE_JSON:      gcloud logging read --format=json of tr-fastpath-edge-backend
                  http_load_balancer settle 5xx entries
  CLOUD_RUN_JSON: gcloud logging read --format=json of us-central1 Cloud Run
                  settle 5xx request logs across all revisions
--keep-seen prints every entry of either file, so a 503 an earlier read returned
still counts when a later read leaves it out.
--unconfirmed prints how many excused requests rest only on marks written after
CUTOFF that no earlier read returned, and adds this read's marks to SEEN_JSON.
--edge-5xx separates balancer-generated settle 5xx (statusDetails !=
response_sent_by_backend, exit 3) and edge-originated settle 5xx (no matching
Cloud Run settle 5xx by trace, status and overlapping window, exit 1) from
Cloud Run settle 5xx passed on by the edge (exit 0).
Exits 0 when every 503 is paired, 1 when any is not (printing those), 2 on
unreadable input or setting, and 3 when more heartbeat or settle 503s are
paired than their allowance excuses (no read of the lines can pass that).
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
_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
_TIMESTAMP = re.compile(
    r"\A([0-9]{4}-[0-9]{2}-[0-9]{2})[Tt]([0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.([0-9]{1,9}))?([Zz]|[+-][0-9]{2}:[0-9]{2})\Z"
)
_LATENCY = re.compile(r"\A([0-9]+)(?:\.([0-9]{1,9}))?s\Z")
# Exact URL paths of the designed 503 routes; parsed from the URL's path alone
# so a query string or prefix path can never match.
SETTLE_UNVERSIONED_PATH = "/internal/gateway/settle"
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


def _max_overlap_matches(
    edge_windows: list[tuple[int, int, int]],
    run_windows: list[tuple[int, int]],
) -> set[int]:
    """Maximum 1-to-1 matching between edge (index, start, end) and Cloud Run
    (start, end) windows that overlap. Returns the matched edge indices."""
    run_owner: dict[int, int] = {}

    def augment(edge_pos: int, visited: set[int]) -> bool:
        _, lb_start, lb_end = edge_windows[edge_pos]
        for run_pos, (cr_start, cr_end) in enumerate(run_windows):
            if run_pos in visited or not (cr_start <= lb_end and cr_end >= lb_start):
                continue
            visited.add(run_pos)
            if run_pos not in run_owner or augment(run_owner[run_pos], visited):
                run_owner[run_pos] = edge_pos
                return True
        return False

    for pos in range(len(edge_windows)):
        augment(pos, set())
    return {edge_windows[edge_pos][0] for edge_pos in run_owner.values()}


def pair_edge_5xx(
    edge_entries: list[dict[str, Any]],
    cloud_run_entries: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Separate edge load balancer settle 5xx into balancer-generated failures,
    edge-originated failures, and Cloud Run 5xx passed on by the edge.

    An entry whose jsonPayload.statusDetails is not response_sent_by_backend
    (such as backend_timeout or failed_to_connect_to_backend) was generated by
    the load balancer itself and is never excused by any Cloud Run log.
    An entry with response_sent_by_backend was sent by the edge VM; it is
    attributed to Cloud Run (and excluded from the edge's own count) only when
    paired 1-to-1 with a Cloud Run request log entry sharing the same trace,
    HTTP status, unversioned /internal/gateway/settle path, and overlapping
    [start, start + latency] lifetime window.
    """
    balancer_failures: list[dict[str, Any]] = []
    edge_candidates: dict[tuple[str, int], list[tuple[int, int, int]]] = {}
    ineligible_edge_own: set[int] = set()
    edge_sent_indices: list[int] = []

    for index, entry in enumerate(edge_entries):
        if status_details(entry) != EDGE_BACKEND_SENT:
            balancer_failures.append(entry)
            continue
        edge_sent_indices.append(index)
        trace = request_trace(entry)
        status = request_status(entry)
        path = request_path(entry)
        window = request_window_ns(entry)
        if (
            trace is None
            or status is None
            or not 500 <= status < 600
            or path != SETTLE_UNVERSIONED_PATH
            or window is None
        ):
            ineligible_edge_own.add(index)
            continue
        edge_candidates.setdefault((trace, status), []).append((index, window[0], window[1]))

    run_by_key: dict[tuple[str, int], list[tuple[int, int]]] = {}
    for entry in cloud_run_entries:
        resource = entry.get("resource")
        if resource is not None:
            if not isinstance(resource, dict) or resource.get("type") != "cloud_run_revision":
                continue
        trace = request_trace(entry)
        status = request_status(entry)
        path = request_path(entry)
        window = request_window_ns(entry)
        if (
            trace is None
            or status is None
            or not 500 <= status < 600
            or path != SETTLE_UNVERSIONED_PATH
            or window is None
        ):
            continue
        run_by_key.setdefault((trace, status), []).append(window)

    matched: set[int] = set()
    for key, windows in edge_candidates.items():
        runs = run_by_key.get(key)
        if runs:
            matched.update(_max_overlap_matches(windows, runs))

    edge_own_failures = [
        edge_entries[index]
        for index in edge_sent_indices
        if index in ineligible_edge_own or index not in matched
    ]
    return balancer_failures, edge_own_failures, len(matched)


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

    overlaps: list[tuple[str | None, str | None, int | None, int | None]] = []
    for entry in overlapping:
        started, latency = parse_timestamp_ns(entry.get("timestamp")), request_latency_ns(entry)
        ended = None if started is None or latency is None else started + latency
        overlaps.append((request_trace(entry), request_route(entry), started, ended))

    marks: list[tuple[int, str, int, dict[str, Any]]] = []
    for entry in lines:
        kind = line_kind(entry)
        trace = line_trace(entry)
        ts = parse_timestamp_ns(entry.get("timestamp"))
        if kind is None or trace is None or ts is None:
            continue
        route = _ROUTE_BY_KIND[kind]
        candidates = [
            index
            for index, start, end in by_trace_route.get((trace, route), ())
            if start <= ts <= end
        ]
        if len(candidates) != 1 or any(
            other_trace in {trace, None}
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
    if len(argv) == 4 and argv[1] == "--edge-5xx":
        try:
            edge_entries, cloud_run_entries = _load(argv[2]), _load(argv[3])
        except (OSError, ValueError) as exc:
            print(f"unreadable gate input: {exc}", file=sys.stderr)
            return 2
        balancer_failures, edge_own_failures, passed_on = pair_edge_5xx(edge_entries, cloud_run_entries)
        print(
            f"edge settle 5xx: {len(edge_entries)}, passed on from Cloud Run: {passed_on}, "
            f"edge own: {len(edge_own_failures)}, balancer: {len(balancer_failures)}"
        )
        for entry in balancer_failures:
            http = entry.get("httpRequest") or {}
            print(
                f"balancer 5xx: {entry.get('timestamp')} {http.get('requestUrl')} "
                f"{http.get('status')} statusDetails={status_details(entry) or '-'} "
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
        if edge_own_failures:
            return 1
        return 0
    if len(argv) == 7 and argv[1] == "--unconfirmed":
        try:
            with open(argv[6], encoding="utf-8") as handle:
                seen = json.load(handle)
            if not isinstance(seen, list):
                raise ValueError(f"{argv[6]}: expected a JSON list of marks")
            count, seen = unconfirmed(*(_load(path) for path in argv[2:5]), argv[5], seen)
            with open(argv[6], "w", encoding="utf-8") as handle:
                json.dump(seen, handle)
        except (OSError, ValueError) as exc:
            print(f"unreadable gate input: {exc}", file=sys.stderr)
            return 2
        print(count)
        return 0
    if len(argv) == 4 and argv[1] == "--keep-seen":
        try:
            print(json.dumps(merge(_load(argv[2]), _load(argv[3]))))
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
