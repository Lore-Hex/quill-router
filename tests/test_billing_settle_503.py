"""Settle 503s the app marks as designed and retryable do not page at once;
every other settle 503, and every refund 5xx, still does.

The snapshot settle (services/async_settle_handler.py, ``unavailable``)
answers 503 with Retry-After for designed reasons (finish_unconfirmed,
transient_store_error, ...), raised as ExpectedHTTPException; the gateway
retries the same settlement identity until the outcome is confirmed. It writes one
line for each, ``async_settle.unavailable reason=...``, for settle and refund
alike. Following the authorize precedent (tests/test_billing_5xx_lease_headroom.py):

* "TR Gateway: billing path 5xx" sets settle 503s aside, and nothing else
  new: refund 503s and every other settle 5xx page there at once;
* "TR Gateway: settle 503 not marked retryable" pages when the settle and
  refund 503s in Cloud Run's request log and the app's marked lines differ;
* "TR Gateway: settle unavailable surge" pages on more than two marked lines
  (excluding reason=lease_recorded) in ten minutes or more than five in an
  hour.

The filters and queries are EVALUATED, with the evaluators of the authorize
tests, not grepped.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
from pathlib import Path
from typing import Any, get_args

import pytest
import yaml

from tests.test_billing_5xx_lease_headroom import (
    BUSY_COUNTER,
    CORPUS,
    DEPLOY,
    HEADROOM_COUNTER,
    ORIGINAL_5XX_FILTER,
    OTHER_TRACE,
    RACED_COUNTER,
    SETTLE_503_COUNTER,
    SETTLE_UNAVAILABLE_COUNTER,
    SETTLE_UNAVAILABLE_SURGE_COUNTER,
    STRICT_COUNTER,
    THIRD_TRACE,
    TRACE,
    Promql,
    _alert_5xx_filter,
    _applies,
    _heartbeat_503,
    _metric_filters,
    _owner_retry_line_entry,
    _promql,
    _rendered_busy_line,
    _rendered_headroom_line,
    _rendered_raced_line,
    _rendered_strict_line,
    _run_gate,
    _run_reliability,
    _settle_503,
    _settle_frontdoor_failed_line_entry,
    app_line,
    matches,
    request_log,
)
from trusted_router.errors import ExpectedHTTPException
from trusted_router.main import _ApplicationConsoleFormatter
from trusted_router.services import async_settle_handler
from trusted_router.services.async_settle_handler import UnavailableReason

ROOT = Path(__file__).resolve().parents[1]
ALERT_5XX = DEPLOY / "gateway-alerts" / "billing-5xx.yaml"
ALERT_SETTLE_503 = DEPLOY / "gateway-alerts" / "billing-settle-503.yaml"
ALERT_SURGE = DEPLOY / "gateway-alerts" / "billing-settle-unavailable.yaml"
ALERT_BUSY = DEPLOY / "gateway-alerts" / "billing-rebalance-busy.yaml"
RUNBOOK = ROOT / "docs" / "spanner-reliability.md"
SERIES = 'monitored_resource="cloud_run_revision"'
REASONS: tuple[UnavailableReason, ...] = get_args(UnavailableReason)
SURGE_EXCLUSION_PATTERN = "(?m)async_settle[.]unavailable reason=lease_recorded( |$)"


def _rendered(reason: UnavailableReason) -> tuple[list[str], Any]:
    """Every line ``unavailable`` writes, as Cloud Run keeps them (the console
    formatter's text), and the exception it returns."""
    records: list[logging.LogRecord] = []

    class _Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    logger = async_settle_handler.logger
    handler = _Keep(logging.INFO)
    previous = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        error = async_settle_handler.unavailable(reason)
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous)
    formatter = _ApplicationConsoleFormatter("%(levelname)s %(name)s %(message)s")
    return [formatter.format(record) for record in records], error


# ---------------------------------------------------------------------------
# The line and its counter.


def test_unavailable_reasons_are_non_empty_and_expected() -> None:
    assert REASONS
    assert all(isinstance(reason, str) and reason for reason in REASONS)
    assert {
        "finish_unconfirmed",
        "lease_recorded",
        "transient_store_error",
        "route_deadline",
        "endpoint_not_in_this_catalog",
    } <= set(REASONS), REASONS


@pytest.mark.parametrize("reason", REASONS)
def test_each_marked_503_writes_exactly_one_counted_line(reason: UnavailableReason) -> None:
    lines, error = _rendered(reason)
    # The designed answer: 503, Retry-After, kept out of Sentry.
    assert isinstance(error, ExpectedHTTPException)
    assert error.status_code == 503
    assert (error.headers or {}).get("Retry-After") == "1"
    filters = _metric_filters()
    counter = filters[SETTLE_UNAVAILABLE_COUNTER]
    surge_counter = filters[SETTLE_UNAVAILABLE_SURGE_COUNTER]
    expected = f"WARNING trusted_router.services.async_settle_handler async_settle.unavailable reason={reason}"
    counted = [line for line in lines if matches(counter, app_line(line))]
    surge_counted = [line for line in lines if matches(surge_counter, app_line(line))]
    # The INFO metric= line beside it is not the mark: one 503, one count.
    assert len(lines) == 2, lines
    assert counted == [expected]
    assert surge_counted == ([] if reason == "lease_recorded" else [expected])


def test_the_surge_counter_is_the_unavailable_counter_minus_lease_recorded() -> None:
    filters = _metric_filters()
    old = filters[SETTLE_UNAVAILABLE_COUNTER]
    surge = filters[SETTLE_UNAVAILABLE_SURGE_COUNTER]
    assert surge == f'{old} AND NOT textPayload =~ "{SURGE_EXCLUSION_PATTERN}"'
    (recorded_line,) = [text for text in _rendered("lease_recorded")[0] if text.startswith("WARNING ")]
    for excluded in (
        recorded_line,
        f"{recorded_line}\n",
        f"{recorded_line} extra=1",
    ):
        assert matches(old, app_line(excluded)), repr(excluded)
        assert not matches(surge, app_line(excluded)), repr(excluded)
    (unconfirmed_line,) = [text for text in _rendered("finish_unconfirmed")[0] if text.startswith("WARNING ")]
    near_match_line = f"{recorded_line}_failed"
    prior_reason_line = f"{unconfirmed_line} prior_reason=lease_recorded"
    for counted in (
        near_match_line,
        unconfirmed_line,
        prior_reason_line,
    ):
        assert matches(old, app_line(counted)), repr(counted)
        assert matches(surge, app_line(counted)), repr(counted)
    assert not matches(surge, app_line(unconfirmed_line, service="trusted-router-public"))
    for path in ("/internal/gateway/settle", "/internal/gateway/refund"):
        assert not matches(surge, request_log(503, path))


def test_the_surge_exclusion_pattern_starts_with_multiline_flag() -> None:
    # The test evaluator (matches) uses Python re.search, whose $ matches before
    # a trailing newline even without (?m). Cloud Logging uses RE2, whose $
    # matches only at the end of the text unless (?m) is enabled. With (?m),
    # Python's $ and RE2's agree; pinning the prefix keeps a later edit from
    # dropping it silently while the Python-re newline fixture still passes.
    surge = _metric_filters()[SETTLE_UNAVAILABLE_SURGE_COUNTER]
    match = re.search(r'AND NOT textPayload =~ "([^"]+)"$', surge)
    assert match is not None, surge
    pattern = match.group(1)
    assert pattern.startswith("(?m)"), pattern


def test_lines_that_are_not_the_settle_mark_are_not_counted() -> None:
    counter = _metric_filters()[SETTLE_UNAVAILABLE_COUNTER]
    (line,) = [text for text in _rendered("finish_unconfirmed")[0] if text.startswith("WARNING ")]
    assert matches(counter, app_line(line))
    for text in (
        line.replace("WARNING ", "INFO ", 1),
        line.replace("trusted_router.services.async_settle_handler", "trusted_router.other", 1),
        line.replace("async_settle.unavailable ", "async_settle.unavailable_v2 "),
        "INFO trusted_router.services.async_settle_handler metric=async_settle_unavailable "
        "reason=finish_unconfirmed value=1",
        "WARNING trusted_router.main storage.unavailable method=POST route=/internal/gateway/settle",
    ):
        assert not matches(counter, app_line(text)), text
    assert not matches(counter, app_line(line, service="trusted-router-public"))


def test_the_settle_and_authorize_marks_are_counted_apart() -> None:
    """A line counted by the wrong pair would be subtracted from the wrong
    503s: each pair's lines must be its own."""
    filters = _metric_filters()
    trace = {"X-Cloud-Trace-Context": "97947552453ac21dc57168fd64afffe7/99;o=1"}
    authorize_lines = {
        HEADROOM_COUNTER: _rendered_headroom_line(trace)[0],
        BUSY_COUNTER: _rendered_busy_line(trace)[0],
        STRICT_COUNTER: _rendered_strict_line(trace)[0],
        RACED_COUNTER: _rendered_raced_line(trace)[0],
    }
    (settle_line,) = [text for text in _rendered("transient_store_error")[0] if text.startswith("WARNING ")]
    assert not any(matches(filters[name], app_line(settle_line)) for name in authorize_lines)
    for line in authorize_lines.values():
        assert not matches(filters[SETTLE_UNAVAILABLE_COUNTER], app_line(line)), line
    # No line is a request log entry, and no request log entry is a line.
    for path in ("/internal/gateway/settle", "/internal/gateway/refund"):
        assert not matches(filters[SETTLE_UNAVAILABLE_COUNTER], request_log(503, path))
    assert not matches(filters[SETTLE_503_COUNTER], app_line(settle_line))


@pytest.mark.parametrize(
    ("status", "path", "counted"),
    [
        (503, "/internal/gateway/settle", True),
        (503, "/internal/gateway/settle?attempt=2", True),
        (503, "/internal/gateway/refund", True),
        (500, "/internal/gateway/settle", False),
        (502, "/internal/gateway/refund", False),
        (503, "/internal/gateway/authorize", False),
        (503, "/internal/gateway/settle-outbox/drain", False),
        (503, "/internal/gateway/settle/extra", False),
        (200, "/internal/gateway/settle", False),
    ],
)
def test_the_503_counter_counts_settle_and_refund_503s_alone(status: int, path: str, counted: bool) -> None:
    assert matches(_metric_filters()[SETTLE_503_COUNTER], request_log(status, path)) is counted
    assert not matches(_metric_filters()[SETTLE_503_COUNTER], request_log(503, path, service="trusted-router-public"))


# ---------------------------------------------------------------------------
# The immediate policy.


@pytest.mark.parametrize(
    ("status", "path"),
    [
        (503, "/internal/gateway/refund"),
        (503, "/internal/gateway/refund?attempt=2"),
        (500, "/internal/gateway/refund"),
        (500, "/internal/gateway/settle"),
        (502, "/internal/gateway/settle"),
        (504, "/internal/gateway/settle"),
    ],
)
def test_every_refund_5xx_and_every_other_settle_5xx_still_pages_at_once(status: int, path: str) -> None:
    assert matches(_alert_5xx_filter(), request_log(status, path), allow_or=True)


def test_the_settle_503_is_set_aside_only_for_the_counted_policy() -> None:
    for path in ("/internal/gateway/settle", "/internal/gateway/settle?attempt=3"):
        entry = request_log(503, path)
        assert not matches(_alert_5xx_filter(), entry, allow_or=True)
        assert matches(_metric_filters()[SETTLE_503_COUNTER], entry)


def test_nothing_the_original_filter_paged_on_is_lost() -> None:
    narrowed = _alert_5xx_filter()
    settle = _metric_filters()[SETTLE_503_COUNTER]
    authorize = _metric_filters()["trustedrouter_gateway_authorize_503"]
    for entry in CORPUS:
        if not matches(ORIGINAL_5XX_FILTER, entry):
            assert not matches(narrowed, entry, allow_or=True), entry
            continue
        url = entry["httpRequest"]["requestUrl"]
        if entry["httpRequest"]["status"] == 503 and re.search(r"/internal/gateway/settle([?].*)?$", url):
            assert not matches(narrowed, entry, allow_or=True) and matches(settle, entry), entry
        elif entry["httpRequest"]["status"] == 503 and re.search(r"/internal/gateway/authorize([?].*)?$", url):
            assert not matches(narrowed, entry, allow_or=True) and matches(authorize, entry), entry
        else:
            assert matches(narrowed, entry, allow_or=True), entry


@pytest.mark.parametrize(
    "mutant",
    [
        # Refund 503s set aside too: a marked one would balance its line and
        # page nowhere.
        'httpRequest.status = 503 AND httpRequest.requestUrl =~ "/internal/gateway/(settle|refund)([?].*)?$"',
        # Every settle 5xx set aside.
        'httpRequest.requestUrl =~ "/internal/gateway/settle([?].*)?$"',
        # Every 503.
        "httpRequest.status = 503",
    ],
)
def test_the_split_check_kills_a_wider_settle_exclusion(mutant: str) -> None:
    narrowed = _alert_5xx_filter()
    exclusion = 'NOT (httpRequest.status = 503 AND httpRequest.requestUrl =~ "/internal/gateway/settle([?].*)?$")'
    assert narrowed.count(exclusion) == 1
    mutated = narrowed.replace(exclusion, f"NOT ({mutant})")
    must_page_at_once = [
        request_log(503, "/internal/gateway/refund"),
        request_log(500, "/internal/gateway/settle"),
    ]
    assert all(matches(narrowed, entry, allow_or=True) for entry in must_page_at_once)
    assert not all(matches(mutated, entry, allow_or=True) for entry in must_page_at_once), mutant


# ---------------------------------------------------------------------------
# The counted policy: the 503s against the marked lines.


def _settle_fires(settle_503s: float | None, lines: float | None, *, query: str | None = None) -> bool:
    text = _promql(ALERT_SETTLE_503)["query"] if query is None else query
    return Promql({SETTLE_503_COUNTER: settle_503s, SETTLE_UNAVAILABLE_COUNTER: lines}).evaluate(text) is not None


def test_the_settle_503_policy_compares_the_503s_with_the_marked_lines() -> None:
    promql = _promql(ALERT_SETTLE_503)
    evaluation = Promql({SETTLE_503_COUNTER: 1, SETTLE_UNAVAILABLE_COUNTER: 1})
    evaluation.evaluate(promql["query"])
    assert evaluation.read == [
        (SETTLE_503_COUNTER, SERIES, "10m"),
        (SETTLE_UNAVAILABLE_COUNTER, SERIES, "10m"),
    ]
    # Held as the authorize-503 policy is.
    authorize = _promql(DEPLOY / "gateway-alerts" / "billing-authorize-503.yaml")
    assert promql["duration"] == authorize["duration"] == "180s"
    assert promql["evaluationInterval"] == authorize["evaluationInterval"] == "60s"
    policy = yaml.safe_load(ALERT_SETTLE_503.read_text(encoding="utf-8"))
    # The name is how gateway_reliability.sh finds the live policy to update.
    assert policy["displayName"] == "TR Gateway: settle 503 not marked retryable"
    assert policy["enabled"] is True
    document = " ".join(str(policy["documentation"]["content"]).split())
    for token in (
        "async_settle.unavailable", SETTLE_503_COUNTER, SETTLE_UNAVAILABLE_COUNTER,
        SETTLE_UNAVAILABLE_SURGE_COUNTER, "finish_unconfirmed", "lease_recorded",
        "transient_store_error", "TR Gateway: settle unavailable surge",
        "TR Gateway: billing path 5xx", "docs/spanner-reliability.md",
    ):
        assert token in document, token
    assert f"user_{SETTLE_UNAVAILABLE_SURGE_COUNTER}" not in ALERT_SETTLE_503.read_text(encoding="utf-8")
    doc_5xx = " ".join(str(yaml.safe_load(ALERT_5XX.read_text(encoding="utf-8"))["documentation"]["content"]).split())
    assert "TR Gateway: settle 503 not marked retryable" in doc_5xx
    assert "TR Gateway: settle unavailable surge" in doc_5xx


def test_a_marked_settle_503_does_not_page() -> None:
    assert not _settle_fires(1, 1)
    assert not _settle_fires(None, None)
    # One settlement retried several times, each 503 with its line.
    assert not _settle_fires(4, 4)
    # A marked refund 503 balances here, and pages at once on billing-5xx.
    assert not _settle_fires(1, 1)
    assert matches(_alert_5xx_filter(), request_log(503, "/internal/gateway/refund"), allow_or=True)


def test_an_unmarked_settle_503_pages_among_marked_ones() -> None:
    """Spanner unavailable, no instance, a crash, a legacy path's own 503:
    no line."""
    assert _settle_fires(1, None)
    assert _settle_fires(1, 0)
    assert _settle_fires(5, 4)
    assert _settle_fires(101, 100)


def test_lines_without_settle_503s_page() -> None:
    assert _settle_fires(None, 1)
    assert _settle_fires(0, 1)
    assert _settle_fires(3, 5)


@pytest.mark.parametrize("term", [0, 1], ids=["settle-503s", "marked-lines"])
def test_without_or_vector_zero_a_counter_with_no_series_would_silence_the_policy(term: int) -> None:
    query = _promql(ALERT_SETTLE_503)["query"]
    assert query.count(" or vector(0))") == 2
    pieces = query.split(" or vector(0))")
    mutant = "".join(
        piece + (")" if index == term else " or vector(0))") if index < 2 else piece
        for index, piece in enumerate(pieces)
    )
    counters: list[tuple[float | None, float | None]] = [(None, 1), (2, None)]
    assert _settle_fires(*counters[term])
    assert not _settle_fires(*counters[term], query=mutant)


# ---------------------------------------------------------------------------
# The surge policy: the marked lines, bounded.


def _surge_fires(ten_minutes: float | None, hour: float | None, *, query: str | None = None) -> bool:
    assert (hour or 0) >= (ten_minutes or 0)
    text = _promql(ALERT_SURGE)["query"] if query is None else query
    counters: dict[Any, float | None] = {
        (SETTLE_UNAVAILABLE_SURGE_COUNTER, "10m"): ten_minutes,
        (SETTLE_UNAVAILABLE_SURGE_COUNTER, "1h"): hour,
    }
    return Promql(counters).evaluate(text) is not None


def test_the_surge_policy_is_the_rebalance_policy_on_the_settle_counter() -> None:
    surge = _promql(ALERT_SURGE)
    busy = _promql(ALERT_BUSY)
    assert surge["query"] == busy["query"].replace(BUSY_COUNTER, SETTLE_UNAVAILABLE_SURGE_COUNTER)
    evaluation = Promql({
        (SETTLE_UNAVAILABLE_SURGE_COUNTER, "10m"): 1,
        (SETTLE_UNAVAILABLE_SURGE_COUNTER, "1h"): 1,
    })
    evaluation.evaluate(surge["query"])
    assert evaluation.read == [
        (SETTLE_UNAVAILABLE_SURGE_COUNTER, SERIES, "10m"),
        (SETTLE_UNAVAILABLE_SURGE_COUNTER, SERIES, "1h"),
    ]
    assert f"user_{SETTLE_UNAVAILABLE_COUNTER}" not in ALERT_SURGE.read_text(encoding="utf-8")
    assert {k: v for k, v in surge.items() if k != "query"} == {k: v for k, v in busy.items() if k != "query"}
    policy = yaml.safe_load(ALERT_SURGE.read_text(encoding="utf-8"))
    rebalance = yaml.safe_load(ALERT_BUSY.read_text(encoding="utf-8"))
    assert policy["displayName"] == "TR Gateway: settle unavailable surge"
    assert policy["enabled"] is True
    assert policy["combiner"] == "OR"
    assert policy["alertStrategy"] == rebalance["alertStrategy"]
    document = " ".join(str(policy["documentation"]["content"]).split())
    for token in (
        "more than two designed, retryable 503s in ten minutes", "more than five in an hour",
        "async_settle.unavailable", SETTLE_UNAVAILABLE_COUNTER, SETTLE_UNAVAILABLE_SURGE_COUNTER,
        "finish_unconfirmed", "lease_recorded", "transient_store_error", "docs/spanner-reliability.md",
    ):
        assert token in document, token


def test_alert_documentation_states_lease_recorded_and_refund_scope() -> None:
    def _doc(path: Path) -> str:
        return " ".join(str(yaml.safe_load(path.read_text(encoding="utf-8"))["documentation"]["content"]).split())

    doc_5xx = _doc(ALERT_5XX)
    doc_surge = _doc(ALERT_SURGE)
    doc_settle = _doc(ALERT_SETTLE_503)

    assert '"TR Gateway: settle unavailable surge" bounds the marked ones except reason=lease_recorded' in doc_5xx
    assert "bounds the marked ones;" not in doc_5xx
    assert "Refund 503s and every settle 5xx other than a 503 still page here at once." in doc_5xx

    assert "this is the only page for counted settle 503s" in doc_surge
    assert "this is the only page for them" not in doc_surge
    assert 'refund 503s (including marked ones) still page at once on "TR Gateway: billing path 5xx"' in doc_surge
    assert "route_deadline in routes/settlements.py" in doc_surge
    assert "endpoint_not_in_this_catalog in routes/internal/gateway.py" in doc_surge

    runbook = " ".join(RUNBOOK.read_text(encoding="utf-8").split())
    for doc in (doc_5xx, doc_surge, doc_settle, runbook):
        assert "no customer impact" not in doc.lower()
        assert "auditor books it" not in doc
        assert "charge lands" not in doc.lower()
        assert "charge is recovered" not in doc.lower()
        assert "charge is decided by the lease" not in doc.lower()
        assert "the lease's auditor books the winning outcome in lease order" in doc
        assert "submitted terminal's charge is not guaranteed to win" in doc
        assert "earlier refund or reap can" in doc
        assert "decided by the lease rather than lost" in doc
    assert "retries on the same settlement identity until the outcome is confirmed" in doc_5xx
    assert "retries the same settlement identity until the outcome is confirmed" in runbook
    for doc in (doc_surge, doc_settle):
        assert "fresh synchronous attempt has no row yet" in doc
    assert "and the settle outbox, once written" in doc_settle


def test_the_surge_policy_pages_on_more_than_two_in_ten_minutes_or_five_in_an_hour() -> None:
    assert not _surge_fires(None, None)
    assert not _surge_fires(1, 1)
    assert not _surge_fires(2, 2)
    assert not _surge_fires(2, 5)
    assert not _surge_fires(None, 5)
    assert _surge_fires(3, 3)
    assert _surge_fires(None, 6)
    assert _surge_fires(2, 6)


# ---------------------------------------------------------------------------
# The reconciler applies the settle policies before billing-5xx narrows.


def test_reliability_applies_the_settle_policies_before_the_5xx_filter_narrows(tmp_path: Path) -> None:
    status, calls = _run_reliability(tmp_path)
    assert status == 0, calls
    (authorize,) = _applies(calls, "billing-authorize-503.yaml")
    (surge,) = _applies(calls, "billing-settle-unavailable.yaml")
    (settle,) = _applies(calls, "billing-settle-503.yaml")
    (narrowed,) = _applies(calls, "billing-5xx.yaml")
    assert calls.index(authorize) < calls.index(surge) < calls.index(settle) < calls.index(narrowed)
    creates = [call for call in calls if "logging metrics create" in call]
    first_policy = min(calls.index(authorize), calls.index(surge))
    for counter in (SETTLE_503_COUNTER, SETTLE_UNAVAILABLE_COUNTER, SETTLE_UNAVAILABLE_SURGE_COUNTER):
        (create,) = [call for call in creates if f"logging metrics create {counter} " in call]
        assert calls.index(create) < first_policy


@pytest.mark.parametrize("policy", ["billing-settle-unavailable.yaml", "billing-settle-503.yaml"])
def test_reliability_does_not_narrow_the_5xx_filter_without_the_settle_policies(
    tmp_path: Path, policy: str,
) -> None:
    # Every counter exists, so a refusal is real and stops the run at once.
    status, calls = _run_reliability(tmp_path, metrics_exist=True, fail_policy=policy)
    assert status != 0
    assert len(_applies(calls, policy)) == 1
    assert not _applies(calls, "billing-5xx.yaml")
    # When the counters were created this run, the refusal is retried within
    # the run's budget, and the filter still never narrows.
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    status, calls = _run_reliability(fresh, fail_policy=policy, retries=2)
    assert status != 0
    assert len(_applies(calls, policy)) == 3
    assert not _applies(calls, "billing-5xx.yaml")


def test_reliability_waits_for_the_new_settle_counter_before_the_policies_that_read_it(tmp_path: Path) -> None:
    """The first apply after this change: the settle counters are new, and
    Cloud Monitoring refuses the policies naming them for a few seconds."""
    status, calls = _run_reliability(
        tmp_path,
        metrics_exist=True,
        new_metric=SETTLE_UNAVAILABLE_SURGE_COUNTER,
        missing_policy="TR Gateway: settle unavailable surge",
        not_ready={"billing-settle-unavailable.yaml": 2},
    )
    assert status == 0, calls
    surge = _applies(calls, "billing-settle-unavailable.yaml")
    assert len(surge) == 3
    (settle,) = _applies(calls, "billing-settle-503.yaml")
    (narrowed,) = _applies(calls, "billing-5xx.yaml")
    assert calls.index(surge[-1]) < calls.index(settle) < calls.index(narrowed)


def test_reliability_retries_only_the_surge_counter_reader(tmp_path: Path) -> None:
    # Only the surge policy reads the surge counter; billing-settle-503.yaml
    # still reads the full unavailable counter.
    settle_dir = tmp_path / "settle_not_retried"
    settle_dir.mkdir()
    status, calls = _run_reliability(
        settle_dir,
        metrics_exist=True,
        new_metric=SETTLE_UNAVAILABLE_SURGE_COUNTER,
        fail_policy="billing-settle-503.yaml",
        retries=2,
    )
    assert status != 0
    assert len(_applies(calls, "billing-settle-503.yaml")) == 1

    surge_dir = tmp_path / "surge_not_retried"
    surge_dir.mkdir()
    status, calls = _run_reliability(
        surge_dir,
        metrics_exist=True,
        new_metric=SETTLE_UNAVAILABLE_COUNTER,
        fail_policy="billing-settle-unavailable.yaml",
        retries=2,
    )
    assert status != 0
    assert len(_applies(calls, "billing-settle-unavailable.yaml")) == 1


# ---------------------------------------------------------------------------
# Edge load balancer settle 5xx: alert filter and deploy gate.


def _edge_lb_log(
    status: int,
    path: str = "/internal/gateway/settle",
    *,
    details: str | None = "response_sent_by_backend",
    backend: str = "tr-fastpath-edge-backend",
    trace: str | None = TRACE,
    timestamp: str = "2026-11-13T13:04:15.200000Z",
    latency: str | None = "0.100s",
) -> dict[str, Any]:
    http_request: dict[str, Any] = {
        "status": status,
        "requestUrl": f"https://trustedrouter.com{path}",
    }
    if latency is not None:
        http_request["latency"] = latency
    entry: dict[str, Any] = {
        "resource": {
            "type": "http_load_balancer",
            "labels": {"backend_service_name": backend},
        },
        "timestamp": timestamp,
        "httpRequest": http_request,
    }
    if details is not None:
        entry["jsonPayload"] = {"statusDetails": details}
    if trace is not None:
        entry["trace"] = f"projects/quill-cloud-proxy/traces/{trace}"
    return entry


@pytest.mark.parametrize(
    ("status", "path", "details", "backend", "expected"),
    [
        # Edge's own 502 (cannot reach Cloud Run) and future Go 500/504 page at once.
        (502, "/internal/gateway/settle", "response_sent_by_backend", "tr-fastpath-edge-backend", True),
        (500, "/internal/gateway/settle", "response_sent_by_backend", "tr-fastpath-edge-backend", True),
        (504, "/internal/gateway/settle", "response_sent_by_backend", "tr-fastpath-edge-backend", True),
        (502, "/internal/gateway/settle?attempt=2", "response_sent_by_backend", "tr-fastpath-edge-backend", True),
        (502, "/internal/gateway/heartbeat", "response_sent_by_backend", "tr-fastpath-edge-backend", True),
        (500, "/internal/gateway/heartbeat", "response_sent_by_backend", "tr-fastpath-edge-backend", True),
        (504, "/internal/gateway/heartbeat", "response_sent_by_backend", "tr-fastpath-edge-backend", True),
        (502, "/internal/gateway/heartbeat?seq=2", "response_sent_by_backend", "tr-fastpath-edge-backend", True),
        # Balancer-generated 504 timeout, 502 connect failure, and 503 no-backend page at once.
        (504, "/internal/gateway/settle", "backend_timeout", "tr-fastpath-edge-backend", True),
        (502, "/internal/gateway/settle", "failed_to_connect_to_backend", "tr-fastpath-edge-backend", True),
        (503, "/internal/gateway/settle", "failed_to_pick_backend", "tr-fastpath-edge-backend", True),
        (503, "/internal/gateway/settle", None, "tr-fastpath-edge-backend", True),
        (504, "/internal/gateway/heartbeat", "backend_timeout", "tr-fastpath-edge-backend", True),
        (502, "/internal/gateway/heartbeat", "failed_to_connect_to_backend", "tr-fastpath-edge-backend", True),
        (503, "/internal/gateway/heartbeat", "failed_to_pick_backend", "tr-fastpath-edge-backend", True),
        (503, "/internal/gateway/heartbeat", None, "tr-fastpath-edge-backend", True),
        # Edge backend-sent settle 503 stays set aside (covered by billing-settle-503.yaml).
        # Edge backend-sent heartbeat 503 pages here because no separate heartbeat-503
        # policy exists and an LB log entry alone has no owner-retry mark evidence.
        (503, "/internal/gateway/settle", "response_sent_by_backend", "tr-fastpath-edge-backend", False),
        (503, "/internal/gateway/settle?attempt=2", "response_sent_by_backend", "tr-fastpath-edge-backend", False),
        (503, "/internal/gateway/heartbeat", "response_sent_by_backend", "tr-fastpath-edge-backend", True),
        (503, "/internal/gateway/heartbeat?seq=2", "response_sent_by_backend", "tr-fastpath-edge-backend", True),
        # Intentional 501 compatibility rejection stays excluded.
        (501, "/internal/gateway/settle", "response_sent_by_backend", "tr-fastpath-edge-backend", False),
        (501, "/internal/gateway/heartbeat", "response_sent_by_backend", "tr-fastpath-edge-backend", False),
        # Non-5xx, other paths, and other backends do not match the edge settle/heartbeat branch.
        (200, "/internal/gateway/settle", "response_sent_by_backend", "tr-fastpath-edge-backend", False),
        (400, "/internal/gateway/settle", "response_sent_by_backend", "tr-fastpath-edge-backend", False),
        (200, "/internal/gateway/heartbeat", "response_sent_by_backend", "tr-fastpath-edge-backend", False),
        (400, "/internal/gateway/heartbeat", "response_sent_by_backend", "tr-fastpath-edge-backend", False),
        (502, "/v1/internal/gateway/settle", "response_sent_by_backend", "tr-fastpath-edge-backend", False),
        (502, "/v1/internal/gateway/heartbeat", "response_sent_by_backend", "tr-fastpath-edge-backend", False),
        (502, "/internal/gateway/authorize", "response_sent_by_backend", "tr-fastpath-edge-backend", False),
        (502, "/internal/gateway/refund", "response_sent_by_backend", "tr-fastpath-edge-backend", False),
        (502, "/internal/gateway/settle/extra", "response_sent_by_backend", "tr-fastpath-edge-backend", False),
        (502, "/internal/gateway/heartbeat/extra", "response_sent_by_backend", "tr-fastpath-edge-backend", False),
        (502, "/internal/gateway/settle-outbox/drain", "response_sent_by_backend", "tr-fastpath-edge-backend", False),
        # Balancer-generated 5xx on the direct terminal backend page at once for exact /internal/gateway/settle and /internal/gateway/heartbeat.
        (504, "/internal/gateway/settle", "backend_timeout", "trusted-router-control-terminal-c1-backend", True),
        (504, "/internal/gateway/settle?attempt=2", "backend_timeout", "trusted-router-control-terminal-c1-backend", True),
        (502, "/internal/gateway/settle", "failed_to_connect_to_backend", "trusted-router-control-terminal-c1-backend", True),
        (503, "/internal/gateway/settle", "failed_to_pick_backend", "trusted-router-control-terminal-c1-backend", True),
        (500, "/internal/gateway/settle", "internal_error", "trusted-router-control-terminal-c1-backend", True),
        (504, "/internal/gateway/settle", None, "trusted-router-control-terminal-c1-backend", True),
        (504, "/internal/gateway/heartbeat", "backend_timeout", "trusted-router-control-terminal-c1-backend", True),
        (504, "/internal/gateway/heartbeat?seq=2", "backend_timeout", "trusted-router-control-terminal-c1-backend", True),
        (502, "/internal/gateway/heartbeat", "failed_to_connect_to_backend", "trusted-router-control-terminal-c1-backend", True),
        (503, "/internal/gateway/heartbeat", "failed_to_pick_backend", "trusted-router-control-terminal-c1-backend", True),
        (500, "/internal/gateway/heartbeat", "internal_error", "trusted-router-control-terminal-c1-backend", True),
        (504, "/internal/gateway/heartbeat", None, "trusted-router-control-terminal-c1-backend", True),
        # Backend-sent responses on the direct terminal backend are Cloud Run's own and must not page twice.
        (500, "/internal/gateway/settle", "response_sent_by_backend", "trusted-router-control-terminal-c1-backend", False),
        (501, "/internal/gateway/settle", "response_sent_by_backend", "trusted-router-control-terminal-c1-backend", False),
        (502, "/internal/gateway/settle", "response_sent_by_backend", "trusted-router-control-terminal-c1-backend", False),
        (503, "/internal/gateway/settle", "response_sent_by_backend", "trusted-router-control-terminal-c1-backend", False),
        (504, "/internal/gateway/settle", "response_sent_by_backend", "trusted-router-control-terminal-c1-backend", False),
        (500, "/internal/gateway/heartbeat", "response_sent_by_backend", "trusted-router-control-terminal-c1-backend", False),
        (501, "/internal/gateway/heartbeat", "response_sent_by_backend", "trusted-router-control-terminal-c1-backend", False),
        (502, "/internal/gateway/heartbeat", "response_sent_by_backend", "trusted-router-control-terminal-c1-backend", False),
        (503, "/internal/gateway/heartbeat", "response_sent_by_backend", "trusted-router-control-terminal-c1-backend", False),
        (504, "/internal/gateway/heartbeat", "response_sent_by_backend", "trusted-router-control-terminal-c1-backend", False),
        # Other paths and non-5xx on the direct terminal backend do not match.
        (504, "/v1/internal/gateway/settle", "backend_timeout", "trusted-router-control-terminal-c1-backend", False),
        (504, "/v1/internal/gateway/heartbeat", "backend_timeout", "trusted-router-control-terminal-c1-backend", False),
        (504, "/internal/gateway/authorize", "backend_timeout", "trusted-router-control-terminal-c1-backend", False),
        (504, "/internal/gateway/refund", "backend_timeout", "trusted-router-control-terminal-c1-backend", False),
        (504, "/internal/gateway/settle/extra", "backend_timeout", "trusted-router-control-terminal-c1-backend", False),
        (504, "/internal/gateway/heartbeat/extra", "backend_timeout", "trusted-router-control-terminal-c1-backend", False),
        (504, "/internal/gateway/settle-outbox/drain", "backend_timeout", "trusted-router-control-terminal-c1-backend", False),
        (200, "/internal/gateway/settle", "backend_timeout", "trusted-router-control-terminal-c1-backend", False),
        (400, "/internal/gateway/settle", "backend_timeout", "trusted-router-control-terminal-c1-backend", False),
        (200, "/internal/gateway/heartbeat", "backend_timeout", "trusted-router-control-terminal-c1-backend", False),
        (400, "/internal/gateway/heartbeat", "backend_timeout", "trusted-router-control-terminal-c1-backend", False),
    ],
)
def test_billing_5xx_alert_reads_edge_settle_answers_and_keeps_designed_503s_aside(
    status: int, path: str, details: str | None, backend: str, expected: bool,
) -> None:
    assert matches(
        _alert_5xx_filter(),
        _edge_lb_log(status, path, details=details, backend=backend),
        allow_or=True,
    ) is expected


def test_edge_settle_5xx_lives_in_one_rate_limited_policy_so_one_failure_pages_once() -> None:
    for backend in ("tr-fastpath-edge-backend", "trusted-router-control-terminal-c1-backend"):
        readers = [
            path.name
            for path in sorted((DEPLOY / "gateway-alerts").glob("*.yaml"))
            if backend in path.read_text(encoding="utf-8")
        ]
        assert readers == ["billing-5xx.yaml"], backend
    policy = yaml.safe_load(ALERT_5XX.read_text(encoding="utf-8"))
    assert len(policy["conditions"]) == 1
    assert policy["alertStrategy"]["notificationRateLimit"]["period"] == "1800s"


def test_edge_5xx_pairing_separates_cloud_run_passthrough_from_edge_and_balancer_own() -> None:
    from scripts.deploy import billing_5xx_lease_headroom as pairing

    cr_503 = request_log(
        503, "/internal/gateway/settle", trace=TRACE,
        timestamp="2026-11-13T13:04:15.210000Z", latency="0.080s",
    )
    edge_503 = _edge_lb_log(
        503, trace=TRACE, details="response_sent_by_backend",
        timestamp="2026-11-13T13:04:15.200000Z", latency="0.100s",
    )
    assert pairing.pair_edge_5xx([edge_503], [cr_503]) == ([], [], 1)

    # Edge's own 502 (cannot reach Cloud Run): no matching Cloud Run log.
    edge_502 = _edge_lb_log(502, trace=TRACE, details="response_sent_by_backend")
    assert pairing.pair_edge_5xx([edge_502], []) == ([], [edge_502], 0)
    # Different status on the same trace does not excuse Go's 502.
    assert pairing.pair_edge_5xx([edge_502], [cr_503]) == ([], [edge_502], 0)

    # Non-overlapping Cloud Run 503 on the same trace (later retry) does not excuse an earlier edge 503.
    later_cr_503 = request_log(
        503, "/internal/gateway/settle", trace=TRACE,
        timestamp="2026-11-13T13:04:15.500000Z", latency="0.080s",
    )
    assert pairing.pair_edge_5xx([edge_503], [later_cr_503]) == ([], [edge_503], 0)

    # Containment: a Cloud Run failure running from 100 to 500 ms does not excuse
    # an edge 502 running from 200 to 300 ms on the same trace, nor do partial overlaps.
    wide_cr_502 = request_log(
        502, "/internal/gateway/settle", trace=TRACE,
        revision="trusted-router-01999-old",
        timestamp="2026-11-13T13:04:15.100000Z", latency="0.400s",
    )
    narrow_edge_502 = _edge_lb_log(
        502, trace=TRACE, details="response_sent_by_backend",
        timestamp="2026-11-13T13:04:15.200000Z", latency="0.100s",
    )
    assert pairing.pair_edge_5xx([narrow_edge_502], [wide_cr_502]) == ([], [narrow_edge_502], 0)
    early_cr_502 = request_log(
        502, "/internal/gateway/settle", trace=TRACE,
        timestamp="2026-11-13T13:04:15.150000Z", latency="0.100s",
    )
    late_end_cr_502 = request_log(
        502, "/internal/gateway/settle", trace=TRACE,
        timestamp="2026-11-13T13:04:15.250000Z", latency="0.100s",
    )
    assert pairing.pair_edge_5xx([narrow_edge_502], [early_cr_502]) == ([], [narrow_edge_502], 0)
    assert pairing.pair_edge_5xx([narrow_edge_502], [late_end_cr_502]) == ([], [narrow_edge_502], 0)
    exact_cr_502 = request_log(
        502, "/internal/gateway/settle", trace=TRACE,
        timestamp="2026-11-13T13:04:15.200000Z", latency="0.100s",
    )
    assert pairing.pair_edge_5xx([narrow_edge_502], [exact_cr_502]) == ([], [], 1)

    # Containment-based pairing: overlapping edge entries or multiple contained
    # Cloud Run entries (of any status) on the same trace are not passed on.
    second_edge_503 = _edge_lb_log(
        503, trace=TRACE, details="response_sent_by_backend",
        timestamp="2026-11-13T13:04:15.205000Z", latency="0.100s",
    )
    assert pairing.pair_edge_5xx([edge_503, second_edge_503], [cr_503]) == ([], [edge_503, second_edge_503], 0)
    second_cr_503 = request_log(
        503, "/internal/gateway/settle", trace=TRACE,
        timestamp="2026-11-13T13:04:15.215000Z", latency="0.080s",
    )
    assert pairing.pair_edge_5xx([edge_503, second_edge_503], [cr_503, second_cr_503]) == (
        [], [edge_503, second_edge_503], 0,
    )
    assert pairing.pair_edge_5xx([edge_503], [cr_503, second_cr_503]) == ([], [edge_503], 0)
    # Any-status Cloud Run entry inside the edge window makes containment ambiguous.
    contained_cr_200 = request_log(
        200, "/internal/gateway/settle", trace=TRACE,
        timestamp="2026-11-13T13:04:15.215000Z", latency="0.020s",
    )
    assert pairing.pair_edge_5xx([edge_503], [cr_503, contained_cr_200]) == ([], [edge_503], 0)
    assert pairing.pair_edge_5xx([edge_503], [contained_cr_200]) == ([], [edge_503], 0)
    # Two sequential, non-overlapping retries on the same trace each pass on.
    later_edge_503 = _edge_lb_log(
        503, trace=TRACE, details="response_sent_by_backend",
        timestamp="2026-11-13T13:04:15.490000Z", latency="0.100s",
    )
    assert pairing.pair_edge_5xx([edge_503, later_edge_503], [cr_503, later_cr_503]) == ([], [], 2)
    # Distinct traces with one edge entry and one contained Cloud Run failure each both pass.
    other_edge_503 = _edge_lb_log(
        503, trace=OTHER_TRACE, details="response_sent_by_backend",
        timestamp="2026-11-13T13:04:15.205000Z", latency="0.100s",
    )
    other_cr_503 = request_log(
        503, "/internal/gateway/settle", trace=OTHER_TRACE,
        timestamp="2026-11-13T13:04:15.215000Z", latency="0.080s",
    )
    assert pairing.pair_edge_5xx([edge_503, other_edge_503], [cr_503, other_cr_503]) == ([], [], 2)

    # Balancer timeout (504 backend_timeout) is never excused even if Cloud Run logged the same trace and status.
    lb_504 = _edge_lb_log(504, trace=TRACE, details="backend_timeout", latency="24.000s")
    cr_504 = request_log(504, "/internal/gateway/settle", trace=TRACE, latency="24.000s")
    assert pairing.pair_edge_5xx([lb_504], [cr_504]) == ([lb_504], [], 0)
    # Another load balancer entry containing the Cloud Run request prevents passing-on.
    assert pairing.pair_edge_5xx([edge_503, lb_504], [cr_503]) == ([lb_504], [edge_503], 0)

    # Direct terminal backend: balancer-generated 5xx fails as balancer failure;
    # backend-sent responses are not edge failures, but still prevent a contained
    # Cloud Run entry from excusing a concurrent edge failure on the same trace.
    c1_504 = _edge_lb_log(
        504, trace=TRACE, details="backend_timeout", latency="24.000s",
        backend="trusted-router-control-terminal-c1-backend",
    )
    c1_missing = _edge_lb_log(
        502, trace=TRACE, details=None,
        backend="trusted-router-control-terminal-c1-backend",
    )
    c1_sent = _edge_lb_log(
        502, trace=TRACE, details="response_sent_by_backend",
        backend="trusted-router-control-terminal-c1-backend",
    )
    c1_sent_later = _edge_lb_log(
        502, trace=TRACE, details="response_sent_by_backend",
        timestamp="2026-11-13T13:04:15.500000Z", latency="0.100s",
        backend="trusted-router-control-terminal-c1-backend",
    )
    assert pairing.pair_edge_5xx([c1_504, c1_missing], [cr_504]) == ([c1_504, c1_missing], [], 0)
    assert pairing.pair_edge_5xx([c1_sent], []) == ([], [], 0)
    assert pairing.pair_edge_5xx([edge_503, c1_sent], [cr_503]) == ([], [edge_503], 0)
    assert pairing.pair_edge_5xx([edge_503, c1_sent_later], [cr_503]) == ([], [], 1)
    # Missing window on another LB entry or Cloud Run entry on the trace fails closed.
    c1_no_latency = _edge_lb_log(
        502, trace=TRACE, details="response_sent_by_backend", latency=None,
        backend="trusted-router-control-terminal-c1-backend",
    )
    assert pairing.pair_edge_5xx([edge_503, c1_no_latency], [cr_503]) == ([], [edge_503], 0)
    cr_no_latency = request_log(
        200, "/internal/gateway/settle", trace=TRACE, latency=None,
    )
    assert pairing.pair_edge_5xx([edge_503], [cr_503, cr_no_latency]) == ([], [edge_503], 0)

    # Finding 3 / G6: an entry with missing or non-integer status, or missing or
    # unparseable timing, invalidates its whole trace wherever the entry lies,
    # without affecting other traces.
    old_cr_502 = request_log(
        502, "/internal/gateway/settle", trace=TRACE,
        revision="trusted-router-01999-old",
        timestamp="2026-11-13T13:04:15.210000Z", latency="0.080s",
    )
    outside_ts = "2026-11-13T13:04:16.500000Z"
    for bad_status in (None, "502", True):
        bad_cr = request_log(
            200, "/internal/gateway/settle", trace=TRACE,
            revision="trusted-router-01999-old",
            timestamp=outside_ts, latency="0.050s",
        )
        if bad_status is None:
            del bad_cr["httpRequest"]["status"]
        else:
            bad_cr["httpRequest"]["status"] = bad_status
        assert pairing.pair_edge_5xx(
            [edge_502, other_edge_503], [old_cr_502, bad_cr, other_cr_503],
        ) == ([], [edge_502], 1), bad_status
    for bad_ts, bad_lat in (
        (None, "0.050s"),
        ("not-a-timestamp", "0.050s"),
        (outside_ts, None),
        (outside_ts, "bad-latency"),
    ):
        bad_timing_cr = request_log(
            200, "/internal/gateway/settle", trace=TRACE,
            revision="trusted-router-01999-old",
            timestamp=outside_ts, latency="0.050s",
        )
        if bad_ts is None:
            del bad_timing_cr["timestamp"]
        else:
            bad_timing_cr["timestamp"] = bad_ts
        if bad_lat is None:
            del bad_timing_cr["httpRequest"]["latency"]
        else:
            bad_timing_cr["httpRequest"]["latency"] = bad_lat
        assert pairing.pair_edge_5xx([edge_502], [old_cr_502, bad_timing_cr]) == (
            [], [edge_502], 0,
        ), (bad_ts, bad_lat)
    c1_missing_status = _edge_lb_log(
        502, trace=TRACE, details="response_sent_by_backend",
        timestamp=outside_ts, latency="0.050s",
        backend="trusted-router-control-terminal-c1-backend",
    )
    del c1_missing_status["httpRequest"]["status"]
    assert pairing.pair_edge_5xx([edge_502], [old_cr_502]) == ([], [], 1)
    assert pairing.pair_edge_5xx([edge_502, c1_missing_status], [old_cr_502]) == ([], [edge_502], 0)
    assert pairing.pair_edge_5xx(
        [edge_502], [old_cr_502], overlap_lb_entries=[c1_missing_status],
    ) == ([], [edge_502], 0)
    # An untraced overlap entry whose status cannot be read could be any request,
    # so nothing pairs while it is there, though its window holds no Cloud Run
    # entry; one whose status is read blocks only the entries within its window.
    c1_untraced = _edge_lb_log(
        502, trace=None, details="response_sent_by_backend",
        timestamp=outside_ts, latency="0.050s",
        backend="trusted-router-control-terminal-c1-backend",
    )
    assert pairing.pair_edge_5xx(
        [edge_502], [old_cr_502], overlap_lb_entries=[c1_untraced],
    ) == ([], [], 1)
    c1_untraced_missing_status = _edge_lb_log(
        502, trace=None, details="response_sent_by_backend",
        timestamp=outside_ts, latency="0.050s",
        backend="trusted-router-control-terminal-c1-backend",
    )
    del c1_untraced_missing_status["httpRequest"]["status"]
    assert pairing.pair_edge_5xx(
        [edge_502], [old_cr_502], overlap_lb_entries=[c1_untraced_missing_status],
    ) == ([], [edge_502], 0)

    # Missing statusDetails or balancer 503 fails as balancer failure.
    lb_503_no_backend = _edge_lb_log(503, trace=TRACE, details="failed_to_pick_backend")
    lb_missing_details = _edge_lb_log(502, trace=TRACE, details=None)
    assert pairing.pair_edge_5xx([lb_503_no_backend, lb_missing_details], [cr_503]) == (
        [lb_503_no_backend, lb_missing_details], [], 0,
    )

    # Cloud Run /v1 settle 503 or missing trace cannot excuse an unversioned edge settle 503.
    cr_v1_503 = request_log(503, "/v1/internal/gateway/settle", trace=TRACE)
    assert pairing.pair_edge_5xx([edge_503], [cr_v1_503]) == ([], [edge_503], 0)
    edge_no_trace = _edge_lb_log(503, trace=None, details="response_sent_by_backend")
    assert pairing.pair_edge_5xx([edge_no_trace], [cr_503]) == ([], [edge_no_trace], 0)

    # K1: unreadable status, timing, or path on ANY Cloud Run entry with a
    # trace voids that trace before filtering by path or revision.
    v1_no_latency = request_log(
        503, "/v1/internal/gateway/settle", trace=TRACE,
        timestamp=outside_ts, latency=None,
    )
    v1_no_latency_cand = {k: v for k, v in v1_no_latency.items() if k != "resource"}
    assert pairing.pair_edge_5xx([edge_502], [old_cr_502, v1_no_latency_cand]) == ([], [edge_502], 0)
    assert pairing.pair_edge_5xx([edge_502], [old_cr_502, v1_no_latency]) == ([], [edge_502], 0)
    v1_no_status = request_log(
        503, "/v1/internal/gateway/settle", trace=TRACE,
        revision="trusted-router-01999-old",
        timestamp=outside_ts, latency="0.050s",
    )
    del v1_no_status["httpRequest"]["status"]
    assert pairing.pair_edge_5xx([edge_502], [old_cr_502, v1_no_status]) == ([], [edge_502], 0)
    # Readable /v1 entry does not void the trace, and non-Cloud-Run entries
    # are passed over before the readability check.
    v1_readable = {
        k: v for k, v in request_log(
            503, "/v1/internal/gateway/settle", trace=TRACE,
            timestamp=outside_ts, latency="0.050s",
        ).items()
        if k != "resource"
    }
    assert pairing.pair_edge_5xx([edge_502], [old_cr_502, v1_readable]) == ([], [], 1)
    non_cr_no_latency = {
        **v1_no_latency,
        "resource": {"type": "http_load_balancer", "labels": {}},
    }
    assert pairing.pair_edge_5xx([edge_502], [old_cr_502, non_cr_no_latency]) == ([], [], 1)


def test_gate_passes_when_edge_settle_5xx_came_from_cloud_run(tmp_path: Path) -> None:
    """Both a designed candidate settle 503 and an older revision's settle 500
    passed on by the edge are Cloud Run's, not the edge's own."""
    cr_503 = _settle_503(TRACE, timestamp="2026-11-13T13:04:15.210000Z", latency="0.080s")
    edge_503 = _edge_lb_log(
        503, trace=TRACE, details="response_sent_by_backend",
        timestamp="2026-11-13T13:04:15.200000Z", latency="0.100s",
    )
    old_cr_500 = request_log(
        500, "/internal/gateway/settle", trace=OTHER_TRACE,
        revision="trusted-router-01999-old",
        timestamp="2026-11-13T13:04:16.210000Z", latency="0.050s",
    )
    edge_500 = _edge_lb_log(
        500, trace=OTHER_TRACE, details="response_sent_by_backend",
        timestamp="2026-11-13T13:04:16.200000Z", latency="0.070s",
    )
    result, _calls = _run_gate(
        tmp_path,
        requests=[cr_503],
        lines=[_settle_frontdoor_failed_line_entry(TRACE, timestamp="2026-11-13T13:04:15.240000Z")],
        edge=[edge_503, edge_500],
        edge_cr=[cr_503, old_cr_500],
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "edge settle/heartbeat 5xx: 2, passed on from Cloud Run: 2, edge own: 0, balancer: 0" in result.stdout
    edge_query = (tmp_path / "edge_query.txt").read_text(encoding="utf-8")
    assert matches(edge_query, _edge_lb_log(502, "/internal/gateway/settle"), allow_or=True)
    assert matches(edge_query, _edge_lb_log(502, "/internal/gateway/heartbeat"), allow_or=True)
    assert not matches(edge_query, _edge_lb_log(502, "/internal/gateway/authorize"), allow_or=True)
    assert not matches(edge_query, _edge_lb_log(502, "/v1/internal/gateway/settle"), allow_or=True)
    assert not matches(edge_query, _edge_lb_log(502, "/v1/internal/gateway/heartbeat"), allow_or=True)
    assert matches(
        edge_query,
        _edge_lb_log(502, "/internal/gateway/settle", details="response_sent_by_backend",
                     backend="trusted-router-control-terminal-c1-backend"),
        allow_or=True,
    )
    assert matches(
        edge_query,
        _edge_lb_log(502, "/internal/gateway/heartbeat", details="response_sent_by_backend",
                     backend="trusted-router-control-terminal-c1-backend"),
        allow_or=True,
    )
    edge_cr_query = (tmp_path / "edge_cr_query.txt").read_text(encoding="utf-8")
    # The by-trace Cloud Run read covers every status (200 as well as 5xx) for
    # the edge-sent traces, and excludes other traces.
    assert matches(
        edge_cr_query,
        request_log(200, "/internal/gateway/settle", trace=TRACE),
        allow_or=True,
    )
    assert matches(
        edge_cr_query,
        request_log(200, "/internal/gateway/heartbeat", trace=TRACE),
        allow_or=True,
    )
    assert matches(
        edge_cr_query,
        request_log(500, "/internal/gateway/settle", trace=OTHER_TRACE),
        allow_or=True,
    )
    assert not matches(
        edge_cr_query,
        request_log(502, "/internal/gateway/settle", trace=THIRD_TRACE),
        allow_or=True,
    )
    assert matches(
        edge_query,
        _edge_lb_log(504, "/internal/gateway/settle", details="backend_timeout",
                     backend="trusted-router-control-terminal-c1-backend"),
        allow_or=True,
    )
    assert matches(
        edge_query,
        _edge_lb_log(504, "/internal/gateway/settle", details=None,
                     backend="trusted-router-control-terminal-c1-backend"),
        allow_or=True,
    )
    assert not matches(
        edge_query,
        _edge_lb_log(504, "/v1/internal/gateway/settle", details="backend_timeout",
                     backend="trusted-router-control-terminal-c1-backend"),
        allow_or=True,
    )
    assert not matches(edge_query, _edge_lb_log(200, "/internal/gateway/settle"), allow_or=True)


def test_gate_fails_on_edge_own_502_after_retries_and_handles_late_cloud_run_502_by_revision(tmp_path: Path) -> None:
    edge_502 = _edge_lb_log(502, trace=TRACE, details="response_sent_by_backend")
    fail_dir = tmp_path / "edge_own"
    fail_dir.mkdir()
    failed, calls = _run_gate(
        fail_dir,
        edge=[edge_502],
        edge_cr=[],
        env={"TR_BILLING_5XX_LINE_RETRIES": "2"},
    )
    assert failed.returncode == 1
    assert "edge settle/heartbeat 5xx not matched by a Cloud Run request log" in failed.stdout
    assert sum(
        'resource.type="http_load_balancer"' in c and 'timestamp<="' in c
        for c in calls
    ) == 3
    assert sum(
        'resource.type="http_load_balancer"' in c and 'timestamp<"' in c
        for c in calls
    ) == 3

    # A late Cloud Run 502 from an older revision excuses the edge 502 and passes.
    older_dir = tmp_path / "late_old_cr"
    older_dir.mkdir()
    old_cr_502 = request_log(
        502, "/internal/gateway/settle", trace=TRACE,
        revision="trusted-router-01999-old",
        timestamp="2026-11-13T13:04:15.210000Z", latency="0.080s",
    )
    passed, _calls = _run_gate(
        older_dir,
        edge=[edge_502],
        edge_cr=[],
        later_edge_cr=[old_cr_502],
        env={"TR_BILLING_5XX_LINE_RETRIES": "1"},
    )
    assert passed.returncode == 0, passed.stdout + passed.stderr

    # A late Cloud Run 502 from the candidate revision itself must fail the gate.
    cand_dir = tmp_path / "late_candidate_cr"
    cand_dir.mkdir()
    cand_cr_502 = request_log(
        502, "/internal/gateway/settle", trace=TRACE,
        revision="trusted-router-02000-new",
        timestamp="2026-11-13T13:04:15.210000Z", latency="0.080s",
    )
    cand_failed, _calls = _run_gate(
        cand_dir,
        edge=[edge_502],
        edge_cr=[],
        later_edge_cr=[cand_cr_502],
        env={"TR_BILLING_5XX_LINE_RETRIES": "1"},
    )
    assert cand_failed.returncode == 1, cand_failed.stdout + cand_failed.stderr


def test_gate_rereads_candidate_failures_when_new_evidence_arrives(tmp_path: Path) -> None:
    edge_502 = _edge_lb_log(502, trace=TRACE, details="response_sent_by_backend")
    old_cr_502 = request_log(
        502, "/internal/gateway/settle", trace=TRACE,
        revision="trusted-router-01999-old",
        timestamp="2026-11-13T13:04:15.210000Z", latency="0.080s",
    )
    # Initial candidate query sees nothing; after edge sees evidence, the re-read
    # catches a late candidate failure.
    reread_dir = tmp_path / "late_other"
    reread_dir.mkdir()
    reread_failed, _calls = _run_gate(
        reread_dir,
        other="",
        later_other="2026-11-13T13:04:15Z\thttps://x/internal/gateway/settle\t502\t0.080s\n",
        edge=[edge_502],
        edge_cr=[old_cr_502],
    )
    assert reread_failed.returncode == 1
    assert "billing-path 5xx detected in us-central1 revision trusted-router-02000-new" in reread_failed.stdout

    # A Cloud Run 502 with missing revision metadata fails closed.
    no_rev_dir = tmp_path / "no_rev"
    no_rev_dir.mkdir()
    no_rev_cr = {k: v for k, v in old_cr_502.items() if k != "resource"}
    no_rev_failed, _calls = _run_gate(
        no_rev_dir,
        edge=[edge_502],
        edge_cr=[no_rev_cr],
    )
    assert no_rev_failed.returncode == 1

    # A late unmarked candidate settle 503 revealed by edge_cr fails closed.
    late_503_dir = tmp_path / "late_cand_503"
    late_503_dir.mkdir()
    edge_503 = _edge_lb_log(
        503, trace=TRACE, details="response_sent_by_backend",
        timestamp="2026-11-13T13:04:15.200000Z", latency="0.100s",
    )
    cand_cr_503 = request_log(
        503, "/internal/gateway/settle", trace=TRACE,
        revision="trusted-router-02000-new",
        timestamp="2026-11-13T13:04:15.210000Z", latency="0.080s",
    )
    late_503_failed, _calls = _run_gate(
        late_503_dir,
        requests=[],
        lines=[],
        edge=[edge_503],
        edge_cr=[cand_cr_503],
        env={"TR_BILLING_5XX_LINE_RETRIES": "0"},
    )
    assert late_503_failed.returncode == 1
    assert "unpaired: 1" in late_503_failed.stdout


def test_gate_fails_at_once_on_balancer_timeout_504_without_retrying(tmp_path: Path) -> None:
    for name, backend in (
        ("edge", "tr-fastpath-edge-backend"),
        ("c1", "trusted-router-control-terminal-c1-backend"),
    ):
        sub = tmp_path / name
        sub.mkdir()
        lb_504 = _edge_lb_log(504, trace=TRACE, details="backend_timeout", latency="24.000s", backend=backend)
        cr_504 = request_log(504, "/internal/gateway/settle", trace=TRACE, latency="24.000s")
        result, calls = _run_gate(
            sub,
            edge=[lb_504],
            edge_cr=[cr_504],
            env={"TR_BILLING_5XX_LINE_RETRIES": "3"},
        )
        assert result.returncode == 1, name
        assert "balancer-generated settle/heartbeat 5xx" in result.stdout, name
        assert sum('resource.type="http_load_balancer"' in c for c in calls) == 1, name


def test_gate_fails_closed_when_logging_read_exits_nonzero_with_valid_json(tmp_path: Path) -> None:
    # A failed gcloud call inside a function under `if !` can print valid JSON
    # (such as [] or a matching Cloud Run log) and still exit nonzero; fail closed.
    edge_fail = tmp_path / "edge_fail"
    edge_fail.mkdir()
    res_edge, _ = _run_gate(edge_fail, edge=[], fail_reads={"edge": 1})
    assert res_edge.returncode == 1
    assert "failing closed" in res_edge.stdout

    edge_502 = _edge_lb_log(502, trace=TRACE, details="response_sent_by_backend")
    old_cr_502 = request_log(
        502, "/internal/gateway/settle", trace=TRACE,
        revision="trusted-router-01999-old",
        timestamp="2026-11-13T13:04:15.210000Z", latency="0.080s",
    )
    cr_fail = tmp_path / "cr_fail"
    cr_fail.mkdir()
    res_cr, _ = _run_gate(cr_fail, edge=[edge_502], edge_cr=[old_cr_502], fail_reads={"edge_cr": 1})
    assert res_cr.returncode == 1
    assert "failing closed" in res_cr.stdout

    imm_fail = tmp_path / "imm_fail"
    imm_fail.mkdir()
    res_imm, _ = _run_gate(imm_fail, other="", fail_reads={"other": 1})
    assert res_imm.returncode == 1
    assert "failing closed" in res_imm.stdout


def test_gate_default_grace_covers_settle_route_timeout_plus_ingestion_grace(tmp_path: Path) -> None:
    import os
    import subprocess

    from scripts.deploy import billing_5xx_lease_headroom as pairing
    from scripts.deploy import service_surface_url_map as url_map
    from tests.test_billing_5xx_lease_headroom import BASH, GATE, STUB_GCLOUD

    # The gate reads no Terraform when a deploy runs. Its timeouts are constants, held here to the
    # routes' own in the URL map (and heartbeat route fixture) and to the URL map script.
    gate_source = GATE.read_text(encoding="utf-8")
    said = re.findall(r"^SETTLE_ROUTE_TIMEOUT_SECONDS=(\d+)$", gate_source, re.MULTILINE)
    routes = re.findall(
        r'paths\s*=\s*\["/internal/gateway/settle"\]\s*route_action\s*\{\s*timeout\s*\{\s*seconds\s*=\s*(\d+)\s*\}',
        re.sub(r"^\s*#.*$", "", (ROOT / "infra" / "control_lb_url_map.tf").read_text(encoding="utf-8"), flags=re.MULTILINE),
    )
    assert said == routes == [str(url_map.SETTLE_ROUTE_TIMEOUT_SECONDS)] == ["24"], (said, routes)
    hb_said = re.findall(r"^HEARTBEAT_ROUTE_TIMEOUT_SECONDS=(\d+)$", gate_source, re.MULTILINE)
    hb_routes = re.findall(
        r'paths\s*=\s*\["/internal/gateway/heartbeat"\]\s*route_action\s*\{\s*timeout\s*\{\s*seconds\s*=\s*(\d+)\s*\}',
        re.sub(
            r"^\s*#.*$", "",
            (ROOT / "tests" / "fixtures" / "heartbeat_route" / "control_lb_url_map.tf").read_text(encoding="utf-8"),
            flags=re.MULTILINE,
        ),
    )
    assert hb_said == hb_routes == [str(url_map.HEARTBEAT_ROUTE_TIMEOUT_SECONDS)] == ["24"], (hb_said, hb_routes)
    tf_timeout = max(int(said[0]), int(hb_said[0]))

    # Run the gate with TR_BILLING_5XX_LOG_GRACE_SECONDS unset and stubbed sleep.
    run_dir = tmp_path / "default_grace"
    run_dir.mkdir()
    stub = run_dir / "bin"
    stub.mkdir()
    (stub / "gcloud").write_text(STUB_GCLOUD, encoding="utf-8")
    (stub / "gcloud").chmod(0o755)
    (stub / "sleep").write_text(
        "#!/usr/bin/env bash\n"
        'printf \'%s\\n\' "$*" >>"$STUB_DIR/sleeps.log"\n',
        encoding="utf-8",
    )
    (stub / "sleep").chmod(0o755)
    (run_dir / "other.txt").write_text("", encoding="utf-8")
    (run_dir / "requests.json").write_text(
        json.dumps([_settle_503(TRACE)]), encoding="utf-8",
    )
    (run_dir / "lines.0.json").write_text(
        json.dumps([_settle_frontdoor_failed_line_entry(TRACE)]), encoding="utf-8",
    )
    (run_dir / "lines.json").write_text(
        json.dumps([_settle_frontdoor_failed_line_entry(TRACE)]), encoding="utf-8",
    )
    log = run_dir / "gcloud.log"
    env = {
        k: v for k, v in os.environ.items()
        if k != "TR_BILLING_5XX_LOG_GRACE_SECONDS"
    }
    env.update({
        "PATH": f"{stub}:{os.environ['PATH']}",
        "STUB_DIR": str(run_dir),
        "STUB_LOG": str(log),
        "TR_BILLING_5XX_LINE_RETRY_SECONDS": "0",
    })
    res = subprocess.run(  # noqa: S603 - repo's own script with stubbed PATH
        [BASH, str(GATE), "us-central1", "2026-11-13T13:00:00Z", "trusted-router-02000-new"],
        capture_output=True, text=True, timeout=60, env=env,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    expected_grace = tf_timeout + 20
    sleeps = (run_dir / "sleeps.log").read_text(encoding="utf-8").splitlines()
    assert sleeps == [str(expected_grace)]
    imm_query = (run_dir / "immediate_query.txt").read_text(encoding="utf-8")
    line_query = (run_dir / "line_query.txt").read_text(encoding="utf-8")
    cutoff_match = re.search(r'timestamp<="([^"]+)"', imm_query)
    line_match = re.search(r'timestamp<="([^"]+)"', line_query)
    assert cutoff_match is not None and line_match is not None
    cutoff_ns = pairing.parse_timestamp_ns(cutoff_match.group(1))
    line_ns = pairing.parse_timestamp_ns(line_match.group(1))
    assert cutoff_ns is not None and line_ns is not None
    assert line_ns - cutoff_ns == expected_grace * 1_000_000_000


def test_gate_skips_edge_check_in_secondary_regions(tmp_path: Path) -> None:
    result, calls = _run_gate(tmp_path, region="europe-west4")
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(calls) == 2
    assert not any('resource.type="http_load_balancer"' in c for c in calls)


def test_concurrent_direct_c1_502_cannot_excuse_edge_generated_502(tmp_path: Path) -> None:
    """Finding 1 / G1: a concurrent direct C1 502 inside a 400 ms edge 502 on
    the same trace (even with different query strings) cannot excuse the edge 502."""
    edge_502 = _edge_lb_log(
        502, "/internal/gateway/settle?attempt=1", trace=TRACE,
        details="response_sent_by_backend",
        timestamp="2026-11-13T13:04:15.100000Z", latency="0.400s",
    )
    c1_502 = _edge_lb_log(
        502, "/internal/gateway/settle?attempt=2", trace=TRACE,
        details="response_sent_by_backend",
        backend="trusted-router-control-terminal-c1-backend",
        timestamp="2026-11-13T13:04:15.200000Z", latency="0.100s",
    )
    old_cr_502 = request_log(
        502, "/internal/gateway/settle?attempt=2", trace=TRACE,
        revision="trusted-router-01999-old",
        timestamp="2026-11-13T13:04:15.210000Z", latency="0.080s",
    )
    result, _calls = _run_gate(
        tmp_path,
        edge=[edge_502, c1_502],
        edge_cr=[old_cr_502],
        env={"TR_BILLING_5XX_LINE_RETRIES": "0"},
    )
    assert result.returncode == 1
    assert "edge own: 1" in result.stdout


def test_gate_chunks_edge_traces_and_fails_on_chunk_limit(tmp_path: Path) -> None:
    """G1 + T2: Cloud Run trace reads run in chunks of sorted traces, the fake
    reader answers strictly by the traces named in each query, and a chunk read
    reaching its limit fails closed."""
    import os

    from tests.test_billing_5xx_lease_headroom import BASH, GATE

    entries_edge = [
        _edge_lb_log(502, trace=tr, details="response_sent_by_backend",
                     timestamp="2026-11-13T13:04:15.200000Z", latency="0.100s")
        for tr in (TRACE, OTHER_TRACE, THIRD_TRACE)
    ]
    entries_cr = [
        request_log(502, "/internal/gateway/settle", trace=tr,
                    revision="trusted-router-01999-old",
                    timestamp="2026-11-13T13:04:15.210000Z", latency="0.080s")
        for tr in (TRACE, OTHER_TRACE, THIRD_TRACE)
    ]
    chunk_dir = tmp_path / "chunks"
    chunk_dir.mkdir()
    stub = chunk_dir / "bin"
    stub.mkdir()
    (chunk_dir / "edge.json").write_text(json.dumps(entries_edge), encoding="utf-8")
    (chunk_dir / "cr.json").write_text(json.dumps(entries_cr), encoding="utf-8")
    trace_reader = r"""#!/usr/bin/env python3
import json, os, re, sys
from pathlib import Path

query = sys.argv[3]
stub_dir = Path(os.environ["STUB_DIR"])

if "NOT (httpRequest.status=503" in query:
    sys.exit(0)
if 'resource.type="http_load_balancer"' in query:
    if 'timestamp>"' in query or 'timestamp<"' in query:
        print("[]")
    else:
        print((stub_dir / "edge.json").read_text(encoding="utf-8"))
elif "billing.lease_headroom_unavailable" in query or "httpRequest.status=503" in query:
    print("[]")
elif 'resource.type="cloud_run_revision"' in query and 'trace="' in query:
    def _norm_trace(raw: str) -> str:
        m = re.fullmatch(r"(projects/[^/]+/traces/)([0-9a-fA-F]{32})", raw)
        return f"{m.group(1)}{m.group(2).lower()}" if m else raw

    queried = {_norm_trace(t) for t in re.findall(r'trace="(projects/[^"/]+/traces/[0-9a-fA-F]{32})"', query)}
    with (stub_dir / "queried_traces.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(sorted(queried)) + "\n")
    all_cr = json.loads((stub_dir / "cr.json").read_text(encoding="utf-8"))
    matched = [
        entry for entry in all_cr
        if _norm_trace(str(entry.get("trace") or "")) in queried
    ]
    print(json.dumps(matched))
else:
    raise SystemExit(f"unexpected query: {query}")
"""
    (stub / "gcloud").write_text(trace_reader, encoding="utf-8")
    (stub / "gcloud").chmod(0o755)
    ok = subprocess.run(  # noqa: S603 - repo's own script with stubbed PATH
        [BASH, str(GATE), "us-central1", "2026-11-13T13:00:00Z", "trusted-router-02000-new"],
        capture_output=True, text=True, timeout=60,
        env={
            **os.environ,
            "PATH": f"{stub}:{os.environ['PATH']}",
            "STUB_DIR": str(chunk_dir),
            "TR_BILLING_5XX_EDGE_TRACE_CHUNK_SIZE": "2",
            "TR_BILLING_5XX_LOG_GRACE_SECONDS": "0",
            "TR_BILLING_5XX_LINE_RETRIES": "0",
            "TR_BILLING_5XX_LINE_RETRY_SECONDS": "0",
        },
    )
    assert ok.returncode == 0, ok.stdout + ok.stderr
    queried_chunks = [
        set(json.loads(line))
        for line in (chunk_dir / "queried_traces.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert queried_chunks == [
        {f"projects/quill-cloud-proxy/traces/{OTHER_TRACE}", f"projects/quill-cloud-proxy/traces/{THIRD_TRACE}"},
        {f"projects/quill-cloud-proxy/traces/{TRACE}"},
    ]
    # K7: a query with the wrong project gets nothing from the chunk reader.
    wrong_proj = subprocess.run(  # noqa: S603 - stub created by this test
        [
            str(stub / "gcloud"), "logging", "read",
            f'resource.type="cloud_run_revision"\n(trace="projects/wrong-project/traces/{TRACE}")',
        ],
        capture_output=True, text=True, timeout=60,
        env={**os.environ, "STUB_DIR": str(chunk_dir)},
    )
    assert wrong_proj.returncode == 0, wrong_proj.stderr
    assert json.loads(wrong_proj.stdout) == []

    # A chunk read returning LINE_LIMIT entries fails closed (may be cut short). With a limit
    # of 2 the edge read of one entry is whole, and a chunk's limit is twice that: four.
    trunc_dir = tmp_path / "truncated"
    trunc_dir.mkdir()
    more = [request_log(200, "/internal/gateway/settle", trace=TRACE,
                        timestamp=f"2026-11-13T13:04:1{second}.000000Z") for second in (6, 7, 8)]
    truncated, _calls = _run_gate(
        trunc_dir,
        edge=[entries_edge[0]],
        edge_cr=[entries_cr[0], *more],
        env={"TR_BILLING_5XX_LEASE_503_LIMIT": "2", "TR_BILLING_5XX_LINE_RETRIES": "0"},
    )
    assert truncated.returncode == 1
    assert "Cloud Run settle/heartbeat entries for us-central1" in truncated.stdout
    assert "reach the read limit; cannot pair edge logs" in truncated.stdout
    # One fewer is a whole read, and the gate passes.
    whole_dir = tmp_path / "whole"
    whole_dir.mkdir()
    whole, _calls = _run_gate(
        whole_dir,
        edge=[entries_edge[0]],
        edge_cr=[entries_cr[0], *more[:2]],
        env={"TR_BILLING_5XX_LEASE_503_LIMIT": "2", "TR_BILLING_5XX_LINE_RETRIES": "0"},
    )
    assert whole.returncode == 0, whole.stdout + whole.stderr


def test_gate_passes_on_two_sequential_nonoverlapping_designed_settle_retries(tmp_path: Path) -> None:
    """Finding 6 / G1: two sequential, non-overlapping settle attempts on one
    trace, each returning a designed 503 with its own mark and contained Cloud
    Run entry, must pass the gate."""
    edge_1 = _edge_lb_log(
        503, trace=TRACE, details="response_sent_by_backend",
        timestamp="2026-11-13T13:04:15.100000Z", latency="0.100s",
    )
    cr_1 = _settle_503(
        TRACE, timestamp="2026-11-13T13:04:15.110000Z", latency="0.080s",
    )
    cr_1["insertId"] = "cr-1"
    mark_1 = _settle_frontdoor_failed_line_entry(TRACE, timestamp="2026-11-13T13:04:15.140000Z")

    edge_2 = _edge_lb_log(
        503, trace=TRACE, details="response_sent_by_backend",
        timestamp="2026-11-13T13:04:15.400000Z", latency="0.100s",
    )
    cr_2 = _settle_503(
        TRACE, timestamp="2026-11-13T13:04:15.410000Z", latency="0.080s",
    )
    cr_2["insertId"] = "cr-2"
    mark_2 = _settle_frontdoor_failed_line_entry(TRACE, timestamp="2026-11-13T13:04:15.440000Z")

    result, _calls = _run_gate(
        tmp_path,
        requests=[cr_1, cr_2],
        lines=[mark_1, mark_2],
        edge=[edge_1, edge_2],
        edge_cr=[cr_1, cr_2],
        env={"TR_BILLING_5XX_LINE_RETRIES": "0"},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "edge settle/heartbeat 5xx: 2, passed on from Cloud Run: 2, edge own: 0, balancer: 0" in result.stdout


def test_gate_preserves_candidate_evidence_across_attempts_and_unmatched_500s(tmp_path: Path) -> None:
    """Finding 2 / G3: candidate evidence from an unsuccessful pairing attempt
    is never overwritten or dropped, and unmatched candidate non-503 5xx fail."""
    edge_502 = _edge_lb_log(
        502, trace=TRACE, details="response_sent_by_backend",
        timestamp="2026-11-13T13:04:15.200000Z", latency="0.100s",
    )
    old_cr_502 = request_log(
        502, "/internal/gateway/settle", trace=TRACE,
        revision="trusted-router-01999-old",
        timestamp="2026-11-13T13:04:15.210000Z", latency="0.080s",
    )
    old_cr_502["insertId"] = "old-502"
    # Candidate 503 on the same trace from an earlier attempt (outside edge_502's
    # window): returned only on attempt 0, omitted on attempt 1 and on candidate reread.
    cand_cr_503 = request_log(
        503, "/internal/gateway/settle", trace=TRACE,
        revision="trusted-router-02000-new",
        timestamp="2026-11-13T13:04:14.000000Z", latency="0.050s",
    )
    cand_cr_503["insertId"] = "cand-503"
    attempt_dir = tmp_path / "attempt_union"
    attempt_dir.mkdir()
    failed_503, _calls = _run_gate(
        attempt_dir,
        requests=[],
        lines=[],
        edge=[edge_502],
        edge_cr=[cand_cr_503],
        later_edge_cr=[old_cr_502],
        env={"TR_BILLING_5XX_LINE_RETRIES": "1"},
    )
    assert failed_503.returncode == 1
    assert "unpaired: 1" in failed_503.stdout

    # Unmatched candidate 500 in the by-trace read fails at once even when the
    # edge entry itself matched an older revision's 502.
    cand_cr_500 = request_log(
        500, "/internal/gateway/settle", trace=TRACE,
        revision="trusted-router-02000-new",
        timestamp="2026-11-13T13:04:14.000000Z", latency="0.050s",
    )
    cand_cr_500["insertId"] = "cand-500"
    unmatched_dir = tmp_path / "unmatched_500"
    unmatched_dir.mkdir()
    failed_500, _calls = _run_gate(
        unmatched_dir,
        edge=[edge_502],
        edge_cr=[old_cr_502, cand_cr_500],
        env={"TR_BILLING_5XX_LINE_RETRIES": "0"},
    )
    assert failed_500.returncode == 1
    assert "Cloud Run settle/heartbeat 5xx on candidate revision" in failed_500.stdout

    # An earlier attempt's Cloud Run 200 inside edge_502's window is also kept
    # across attempts so a later read that omits it cannot excuse edge_502.
    cr_200_inside = request_log(
        200, "/internal/gateway/settle", trace=TRACE,
        revision="trusted-router-01999-old",
        timestamp="2026-11-13T13:04:15.220000Z", latency="0.020s",
    )
    cr_200_inside["insertId"] = "old-200"
    keep_cr_dir = tmp_path / "keep_cr_200"
    keep_cr_dir.mkdir()
    failed_200, _calls = _run_gate(
        keep_cr_dir,
        edge=[edge_502],
        edge_cr=[cr_200_inside],
        later_edge_cr=[old_cr_502],
        env={"TR_BILLING_5XX_LINE_RETRIES": "1"},
    )
    assert failed_200.returncode == 1
    assert "edge own: 1" in failed_200.stdout


def _run_cutoff_relative_edge_gate(
    tmp_path: Path,
    *,
    edge: list[tuple[int, dict[str, Any]]],
    edge_cr: list[tuple[int, dict[str, Any]]],
    edge_overlap: list[tuple[int, dict[str, Any]]] = (),
    requests: list[tuple[int, dict[str, Any]]] = (),
    later_requests: list[tuple[int, dict[str, Any]]] | None = None,
    lines: list[tuple[int, dict[str, Any]]] = (),
    overlap: list[tuple[int, dict[str, Any]]] = (),
    anchor: str = "cutoff",
    since: str = "2026-11-13T13:00:00Z",
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run assert_no_billing_5xx.sh with timestamps anchored to the gate's own
    cutoff or SINCE (in integer nanoseconds), no real sleeps."""
    import os

    from tests.test_billing_5xx_lease_headroom import BASH, GATE

    stub = tmp_path / "bin"
    stub.mkdir()
    stub_gcloud = r"""#!/usr/bin/env python3
import datetime as dt, json, os, re, sys
from pathlib import Path

sys.path.insert(0, os.environ["REPO_ROOT"])
from scripts.deploy.billing_5xx_lease_headroom import parse_timestamp_ns

query = sys.argv[3]
stub_dir = Path(os.environ["STUB_DIR"])

def parse_bounds(op: str) -> list[int]:
    vals: list[int] = []
    for raw in re.findall(rf'timestamp{re.escape(op)}"([^"]+)"', query):
        ns = parse_timestamp_ns(raw)
        assert ns is not None, raw
        vals.append(ns)
    return vals

ge_bounds = parse_bounds(">=")
gt_bounds = parse_bounds(">")
le_bounds = parse_bounds("<=")
lt_bounds = parse_bounds("<")
assert le_bounds or lt_bounds, query

if "NOT (httpRequest.status=503" in query:
    assert le_bounds and ge_bounds, query
    (stub_dir / "cutoff.txt").write_text(str(le_bounds[0]), encoding="utf-8")
    (stub_dir / "since.txt").write_text(str(ge_bounds[0]), encoding="utf-8")
    sys.exit(0)

cutoff_ns = int((stub_dir / "cutoff.txt").read_text(encoding="utf-8").strip())
since_ns = int((stub_dir / "since.txt").read_text(encoding="utf-8").strip())
epoch = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)

def fmt_ns(ns: int) -> str:
    secs, rem = divmod(ns, 1_000_000_000)
    stamp = (epoch + dt.timedelta(seconds=secs)).replace(tzinfo=None).isoformat(timespec="seconds")
    return f"{stamp}.{rem // 1000:06d}Z" if rem % 1000 == 0 else f"{stamp}.{rem:09d}Z"

spec = json.loads((stub_dir / "spec.json").read_text(encoding="utf-8"))
base_ns = since_ns if spec["anchor"] == "since" else cutoff_ns

def norm_trace(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    m = re.fullmatch(r"(projects/[^/]+/traces/)([0-9a-fA-F]{32})", raw)
    return f"{m.group(1)}{m.group(2).lower()}" if m else None

queried_traces = {
    norm_trace(t)
    for t in re.findall(r'trace="(projects/[^"/]+/traces/[0-9a-fA-F]{32})"', query)
}
url_patterns = [
    re.compile(pat)
    for pat in re.findall(r'httpRequest\.requestUrl=~"([^"]+)"', query)
]
queried_backends = set(
    re.findall(r'resource\.labels\.backend_service_name="([^"]+)"', query)
)

def matches_query(entry: dict[str, object], ts_ns: int) -> bool:
    if any(ts_ns < b for b in ge_bounds):
        return False
    if any(ts_ns <= b for b in gt_bounds):
        return False
    if any(ts_ns > b for b in le_bounds):
        return False
    if any(ts_ns >= b for b in lt_bounds):
        return False
    if queried_traces and norm_trace(entry.get("trace")) not in queried_traces:
        return False
    if url_patterns:
        http = entry.get("httpRequest")
        url = http.get("requestUrl") if isinstance(http, dict) else None
        if not isinstance(url, str) or not all(pat.search(url) for pat in url_patterns):
            return False
    if queried_backends:
        resource = entry.get("resource")
        labels = resource.get("labels") if isinstance(resource, dict) else None
        backend = labels.get("backend_service_name") if isinstance(labels, dict) else None
        if not isinstance(backend, str) or backend not in queried_backends:
            return False
    return True

def emit_items(items: list[list[object]]) -> None:
    out = []
    for offset_ns, entry in items:
        assert isinstance(offset_ns, int) and isinstance(entry, dict)
        ts_ns = base_ns + offset_ns
        if matches_query(entry, ts_ns):
            out.append({**entry, "timestamp": fmt_ns(ts_ns)})
    print(json.dumps(out))

def emit(key: str) -> None:
    emit_items(spec[key])

if 'resource.type="http_load_balancer"' in query:
    if 'timestamp>"' in query or 'timestamp<"' in query:
        with (stub_dir / "edge_overlap_queries.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(query) + "\n")
        emit("edge_overlap")
    else:
        emit("edge")
elif "billing.settle_frontdoor_failed" in query:
    emit("lines")
elif "httpRequest.status=503" in query:
    if 'timestamp>"' in query or 'timestamp<"' in query:
        with (stub_dir / "cand_overlap_queries.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(query) + "\n")
        emit("overlap")
    else:
        counter = stub_dir / "req_calls"
        n = int(counter.read_text(encoding="utf-8")) if counter.exists() else 0
        counter.write_text(str(n + 1), encoding="utf-8")
        if n > 0 and spec["later_requests"] is not None:
            emit_items(spec["later_requests"])
        else:
            emit("requests")
elif 'resource.type="cloud_run_revision"' in query and 'trace="' in query:
    emit("edge_cr")
else:
    raise SystemExit(f"unexpected query: {query}")
"""
    (stub / "gcloud").write_text(stub_gcloud, encoding="utf-8")
    (stub / "gcloud").chmod(0o755)
    (stub / "sleep").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    (stub / "sleep").chmod(0o755)
    (tmp_path / "spec.json").write_text(
        json.dumps({
            "anchor": anchor,
            "edge": edge,
            "edge_cr": edge_cr,
            "edge_overlap": list(edge_overlap),
            "requests": list(requests),
            "later_requests": list(later_requests) if later_requests is not None else None,
            "lines": list(lines),
            "overlap": list(overlap),
        }),
        encoding="utf-8",
    )
    return subprocess.run(  # noqa: S603 - repo's own script with stubbed PATH
        [BASH, str(GATE), "us-central1", since, "trusted-router-02000-new"],
        capture_output=True, text=True, timeout=60,
        env={
            **os.environ,
            "PATH": f"{stub}:{os.environ['PATH']}",
            "REPO_ROOT": str(ROOT),
            "STUB_DIR": str(tmp_path),
            "TR_BILLING_5XX_LOG_GRACE_SECONDS": "20",
            "TR_BILLING_5XX_LINE_RETRIES": "0",
            "TR_BILLING_5XX_LINE_RETRY_SECONDS": "0",
            **(env or {}),
        },
    )


def test_post_cutoff_candidate_503_excusing_pre_cutoff_edge_entry_must_be_marked(tmp_path: Path) -> None:
    """Finding 2 / G2: an edge 503 starting 10 ms before CUTOFF excused by a
    candidate Cloud Run 503 starting 10 ms after CUTOFF must fail when unmarked
    and pass when properly marked."""
    edge_503 = _edge_lb_log(
        503, trace=TRACE, details="response_sent_by_backend", latency="0.100s",
    )
    cand_cr_503 = request_log(
        503, "/internal/gateway/settle", trace=TRACE,
        revision="trusted-router-02000-new", latency="0.050s",
    )
    cand_cr_503["insertId"] = "cand-post-cutoff"
    cand_cr_503_norm = {k: v for k, v in cand_cr_503.items() if k != "resource"}

    unmarked_dir = tmp_path / "unmarked"
    unmarked_dir.mkdir()
    unmarked = _run_cutoff_relative_edge_gate(
        unmarked_dir,
        edge=[(-10_000_000, edge_503)],
        edge_cr=[(10_000_000, cand_cr_503)],
        overlap=[(10_000_000, cand_cr_503_norm)],
    )
    assert unmarked.returncode == 1, unmarked.stdout + unmarked.stderr
    assert "unpaired: 1" in unmarked.stdout

    # When that same post-cutoff candidate 503 IS properly marked (and also
    # appears in the post-cutoff overlap read), the gate passes.
    marked_dir = tmp_path / "marked"
    marked_dir.mkdir()
    marked = _run_cutoff_relative_edge_gate(
        marked_dir,
        edge=[(-10_000_000, edge_503)],
        edge_cr=[(10_000_000, cand_cr_503)],
        overlap=[(10_000_000, cand_cr_503_norm)],
        lines=[(30_000_000, _settle_frontdoor_failed_line_entry(TRACE))],
    )
    assert marked.returncode == 0, marked.stdout + marked.stderr

    # A post-cutoff concurrent C1 502 overlapping the pre-cutoff edge 502 window
    # still blocks an older Cloud Run 502 from excusing the edge 502.
    post_c1_dir = tmp_path / "post_c1"
    post_c1_dir.mkdir()
    edge_502 = _edge_lb_log(
        502, trace=TRACE, details="response_sent_by_backend", latency="0.400s",
    )
    c1_502 = _edge_lb_log(
        502, trace=TRACE, details="response_sent_by_backend", latency="0.100s",
        backend="trusted-router-control-terminal-c1-backend",
    )
    old_cr_502 = request_log(
        502, "/internal/gateway/settle", trace=TRACE,
        revision="trusted-router-01999-old", latency="0.080s",
    )
    post_c1 = _run_cutoff_relative_edge_gate(
        post_c1_dir,
        edge=[(-10_000_000, edge_502)],
        edge_cr=[(60_000_000, old_cr_502)],
        edge_overlap=[(50_000_000, c1_502)],
    )
    assert post_c1.returncode == 1, post_c1.stdout + post_c1.stderr
    assert "edge own: 1" in post_c1.stdout


def test_edge_pairing_sees_candidate_503s_from_candidate_and_overlap_reads(tmp_path: Path) -> None:
    """Finding 1 / G4: edge pairing uses the union of every Cloud Run entry
    returned by trace reads, candidate reads and overlap reads, and re-pairs
    after the final candidate read."""
    edge_502 = _edge_lb_log(
        502, trace=TRACE, details="response_sent_by_backend",
        timestamp="2026-11-13T13:04:15.200000Z", latency="0.100s",
    )
    old_cr_502 = request_log(
        502, "/internal/gateway/settle", trace=TRACE,
        revision="trusted-router-01999-old",
        timestamp="2026-11-13T13:04:15.210000Z", latency="0.080s",
    )
    old_cr_502["insertId"] = "old-502"
    cand_cr_503 = _settle_503(
        TRACE, timestamp="2026-11-13T13:04:15.220000Z", latency="0.040s",
    )
    cand_cr_503["insertId"] = "cand-503"
    cand_mark = _settle_frontdoor_failed_line_entry(
        TRACE, timestamp="2026-11-13T13:04:15.240000Z",
    )

    # Exact Finding 1 reproducer: trace read sees only old_cr_502, final
    # candidate read discovers marked cand_cr_503 inside edge_502's window.
    final_cand_dir = tmp_path / "final_candidate_read"
    final_cand_dir.mkdir()
    final_cand, _calls = _run_gate(
        final_cand_dir,
        requests=[],
        later_requests=[cand_cr_503],
        lines=[cand_mark],
        edge=[edge_502],
        edge_cr=[old_cr_502],
        env={"TR_BILLING_5XX_LINE_RETRIES": "0"},
    )
    assert final_cand.returncode == 1, final_cand.stdout + final_cand.stderr
    assert "edge own: 1" in final_cand.stdout

    # Candidate 503 already seen on the first candidate read (omitted by trace
    # read) also takes part in edge_502's containment.
    first_cand_dir = tmp_path / "first_candidate_read"
    first_cand_dir.mkdir()
    first_cand, _calls = _run_gate(
        first_cand_dir,
        requests=[cand_cr_503],
        lines=[cand_mark],
        edge=[edge_502],
        edge_cr=[old_cr_502],
        env={"TR_BILLING_5XX_LINE_RETRIES": "0"},
    )
    assert first_cand.returncode == 1, first_cand.stdout + first_cand.stderr
    assert "edge own: 1" in first_cand.stdout

    # Candidate 503 discovered only by the post-cutoff overlap read inside
    # edge_502's window also takes part in containment.
    overlap_dir = tmp_path / "overlap_candidate_read"
    overlap_dir.mkdir()
    edge_502_rel = _edge_lb_log(
        502, trace=TRACE, details="response_sent_by_backend", latency="0.100s",
    )
    old_cr_502_rel = request_log(
        502, "/internal/gateway/settle", trace=TRACE,
        revision="trusted-router-01999-old", latency="0.050s",
    )
    old_cr_502_rel["insertId"] = "old-502-rel"
    other_cand_503 = _settle_503(OTHER_TRACE, latency="0.100s")
    other_cand_503["insertId"] = "other-cand-503"
    post_cand_503 = _settle_503(TRACE, latency="0.040s")
    post_cand_503["insertId"] = "post-cand-503"
    overlap_res = _run_cutoff_relative_edge_gate(
        overlap_dir,
        edge=[(-10_000_000, edge_502_rel)],
        edge_cr=[(10_000_000, old_cr_502_rel)],
        requests=[],
        later_requests=[(-5_000_000, other_cand_503)],
        lines=[(-2_000_000, _settle_frontdoor_failed_line_entry(OTHER_TRACE))],
        overlap=[(20_000_000, post_cand_503)],
    )
    assert overlap_res.returncode == 1, overlap_res.stdout + overlap_res.stderr
    assert "edge own: 1" in overlap_res.stdout

    # Control: when the same candidate 503 appears with resource in edge_cr and
    # without resource in requests, union_cloud_run deduplicates it and passes.
    dedup_dir = tmp_path / "dedup_candidate"
    dedup_dir.mkdir()
    edge_503 = _edge_lb_log(
        503, trace=TRACE, details="response_sent_by_backend",
        timestamp="2026-11-13T13:04:15.200000Z", latency="0.100s",
    )
    cand_cr_with_res = request_log(
        503, "/internal/gateway/settle", trace=TRACE,
        revision="trusted-router-02000-new",
        timestamp="2026-11-13T13:04:15.220000Z", latency="0.040s",
    )
    cand_cr_with_res["insertId"] = "cand-503"
    dedup_ok, _calls = _run_gate(
        dedup_dir,
        requests=[cand_cr_503],
        lines=[cand_mark],
        edge=[edge_503],
        edge_cr=[cand_cr_with_res],
        env={"TR_BILLING_5XX_LINE_RETRIES": "0"},
    )
    assert dedup_ok.returncode == 0, dedup_ok.stdout + dedup_ok.stderr

    # Finding 3 / G6 end-to-end: an unreadable status on a second same-trace
    # Cloud Run entry outside the edge window fails the gate.
    bad_status_dir = tmp_path / "unreadable_status"
    bad_status_dir.mkdir()
    outside_missing_status = request_log(
        200, "/internal/gateway/settle", trace=TRACE,
        revision="trusted-router-01999-old",
        timestamp="2026-11-13T13:04:16.500000Z", latency="0.050s",
    )
    del outside_missing_status["httpRequest"]["status"]
    bad_status_res, _calls = _run_gate(
        bad_status_dir,
        edge=[edge_502],
        edge_cr=[old_cr_502, outside_missing_status],
        env={"TR_BILLING_5XX_LINE_RETRIES": "0"},
    )
    assert bad_status_res.returncode == 1, bad_status_res.stdout + bad_status_res.stderr
    assert "edge own: 1" in bad_status_res.stdout

    # K1 end-to-end: an older revision's matching 502 on the edge entry's
    # trace cannot excuse edge_502 when a candidate overlap read (triggered by
    # a marked request on another trace spanning the cutoff) returns a
    # same-trace /v1/internal/gateway/settle 503 with missing latency.
    k1_dir = tmp_path / "k1_v1_overlap_missing_latency"
    k1_dir.mkdir()
    post_v1_no_latency = {
        k: v for k, v in request_log(
            503, "/v1/internal/gateway/settle", trace=TRACE, latency=None,
        ).items()
        if k != "resource"
    }
    post_v1_no_latency["insertId"] = "post-v1-no-lat"
    k1_res = _run_cutoff_relative_edge_gate(
        k1_dir,
        edge=[(-10_000_000, edge_502_rel)],
        edge_cr=[(10_000_000, old_cr_502_rel)],
        requests=[],
        later_requests=[(-5_000_000, other_cand_503)],
        lines=[(-2_000_000, _settle_frontdoor_failed_line_entry(OTHER_TRACE))],
        overlap=[(20_000_000, post_v1_no_latency)],
    )
    assert k1_res.returncode == 1, k1_res.stdout + k1_res.stderr
    assert "edge own: 1" in k1_res.stdout

    # Control: when that same /v1/internal/gateway/settle 503 has readable
    # latency and status, the edge 502 still pairs with old_cr_502 and passes.
    k1_ok_dir = tmp_path / "k1_v1_overlap_readable"
    k1_ok_dir.mkdir()
    post_v1_readable = {
        k: v for k, v in request_log(
            503, "/v1/internal/gateway/settle", trace=TRACE, latency="0.040s",
        ).items()
        if k != "resource"
    }
    post_v1_readable["insertId"] = "post-v1-ok"
    k1_ok_res = _run_cutoff_relative_edge_gate(
        k1_ok_dir,
        edge=[(-10_000_000, edge_502_rel)],
        edge_cr=[(10_000_000, old_cr_502_rel)],
        requests=[],
        later_requests=[(-5_000_000, other_cand_503)],
        lines=[(-2_000_000, _settle_frontdoor_failed_line_entry(OTHER_TRACE))],
        overlap=[(20_000_000, post_v1_readable)],
    )
    assert k1_ok_res.returncode == 0, k1_ok_res.stdout + k1_ok_res.stderr


def test_union_counts_an_entry_that_two_reads_returned_once() -> None:
    """G4: the union of the Cloud Run reads holds each entry as often as one
    read returned it. An entry that a trace read and a candidate read both
    returned (the candidate read without its resource) is one entry, and a
    later read of the same entry adds none; two alike requests in one read stay
    two."""
    from scripts.deploy import billing_5xx_lease_headroom as gate

    rev = "trusted-router-02000-new"
    by_trace = request_log(
        503, "/internal/gateway/settle", trace=TRACE, revision=rev,
        timestamp="2026-11-13T13:04:15.220000Z", latency="0.040s",
    )
    by_trace["insertId"] = "cand-503"
    body = {key: value for key, value in by_trace.items() if key != "resource"}
    assert gate.union_cloud_run([by_trace], [[body]], rev) == [by_trace]
    assert gate.union_cloud_run([by_trace], [[body], [body]], rev) == [by_trace]
    assert gate.union_cloud_run([], [[body, body], [body]], rev) == [body, body]
    # A read that returned two alike where the union had one adds only the second.
    assert gate.union_cloud_run([by_trace], [[body, body]], rev) == [by_trace, body]
    other = {**body, "insertId": "cand-503-b"}
    assert gate.union_cloud_run([by_trace], [[body, other]], rev) == [by_trace, other]


def test_unpromoted_post_cutoff_503_from_trace_read_keeps_mark_ambiguous(tmp_path: Path) -> None:
    """Finding 2 / G5: a post-cutoff candidate 503 observed in the trace read
    that does not qualify for promotion still takes part in mark ambiguity even
    when subsequent overlap reads omit it."""
    edge_503 = _edge_lb_log(
        503, trace=TRACE, details="response_sent_by_backend", latency="0.100s",
    )
    cand_a = request_log(
        503, "/internal/gateway/settle", trace=TRACE,
        revision="trusted-router-02000-new", latency="0.050s",
    )
    cand_a["insertId"] = "cand-a"
    cand_b = request_log(
        503, "/internal/gateway/settle", trace=TRACE,
        revision="trusted-router-02000-new", latency="0.130s",
    )
    cand_b["insertId"] = "cand-b"

    # Exact Finding 2 reproducer: edge_503 spans -10..+90 ms, cand_a spans
    # +10..+60 ms (promoted), cand_b spans +20..+150 ms (not promoted), overlap
    # read omits cand_b, and cand_b's mark at +30 ms cannot excuse unmarked cand_a.
    ambig_dir = tmp_path / "ambiguous_omitted_overlap"
    ambig_dir.mkdir()
    ambig = _run_cutoff_relative_edge_gate(
        ambig_dir,
        edge=[(-10_000_000, edge_503)],
        edge_cr=[(10_000_000, cand_a), (20_000_000, cand_b)],
        overlap=[],
        lines=[(30_000_000, _settle_frontdoor_failed_line_entry(TRACE))],
    )
    assert ambig.returncode == 1, ambig.stdout + ambig.stderr
    assert "unpaired: 1" in ambig.stdout

    # Missing-revision post-cutoff 503 from trace read could belong to the
    # candidate and also keeps the +30 ms mark ambiguous when overlap omits it.
    no_rev_b = {k: v for k, v in cand_b.items() if k != "resource"}
    no_rev_dir = tmp_path / "ambiguous_missing_rev"
    no_rev_dir.mkdir()
    no_rev = _run_cutoff_relative_edge_gate(
        no_rev_dir,
        edge=[(-10_000_000, edge_503)],
        edge_cr=[(10_000_000, cand_a), (20_000_000, no_rev_b)],
        overlap=[],
        lines=[(30_000_000, _settle_frontdoor_failed_line_entry(TRACE))],
    )
    assert no_rev.returncode == 1, no_rev.stdout + no_rev.stderr
    assert "unpaired: 1" in no_rev.stdout

    # Control 1: when cand_a has its own unambiguous mark at +15 ms (before
    # cand_b starts at +20 ms), cand_a is excused and the gate passes.
    sole_mark_dir = tmp_path / "unambiguous_mark_for_a"
    sole_mark_dir.mkdir()
    sole_mark = _run_cutoff_relative_edge_gate(
        sole_mark_dir,
        edge=[(-10_000_000, edge_503)],
        edge_cr=[(10_000_000, cand_a), (20_000_000, cand_b)],
        overlap=[],
        lines=[
            (15_000_000, _settle_frontdoor_failed_line_entry(TRACE)),
            (30_000_000, _settle_frontdoor_failed_line_entry(TRACE)),
        ],
        env={"TR_BILLING_5XX_LINE_RETRIES": "1"},
    )
    assert sole_mark.returncode == 0, sole_mark.stdout + sole_mark.stderr

    # Control 2: an older revision's post-cutoff 503 cannot own a candidate
    # mark, so cand_a's mark at +30 ms still excuses cand_a.
    old_b = request_log(
        503, "/internal/gateway/settle", trace=TRACE,
        revision="trusted-router-01999-old", latency="0.130s",
    )
    old_b["insertId"] = "old-b"
    old_rev_dir = tmp_path / "older_revision_not_ambiguous"
    old_rev_dir.mkdir()
    old_rev = _run_cutoff_relative_edge_gate(
        old_rev_dir,
        edge=[(-10_000_000, edge_503)],
        edge_cr=[(10_000_000, cand_a), (20_000_000, old_b)],
        overlap=[],
        lines=[(30_000_000, _settle_frontdoor_failed_line_entry(TRACE))],
        env={"TR_BILLING_5XX_LINE_RETRIES": "1"},
    )
    assert old_rev.returncode == 0, old_rev.stdout + old_rev.stderr


def test_edge_5xx_pairing_covers_heartbeat_and_isolates_paths() -> None:
    """Unversioned /internal/gateway/heartbeat pairs with Cloud Run by trace
    and path, keeps settle and heartbeat entries from excusing each other on a
    shared trace, and still fails closed when any entry on the trace is unreadable."""
    from scripts.deploy import billing_5xx_lease_headroom as pairing

    edge_hb_502 = _edge_lb_log(
        502, "/internal/gateway/heartbeat", trace=TRACE, details="response_sent_by_backend",
        timestamp="2026-11-13T13:04:15.200000Z", latency="0.100s",
    )
    cr_hb_502 = request_log(
        502, "/internal/gateway/heartbeat", trace=TRACE,
        revision="trusted-router-01999-old",
        timestamp="2026-11-13T13:04:15.210000Z", latency="0.080s",
    )
    edge_settle_502 = _edge_lb_log(
        502, "/internal/gateway/settle", trace=TRACE, details="response_sent_by_backend",
        timestamp="2026-11-13T13:04:15.205000Z", latency="0.100s",
    )
    cr_settle_502 = request_log(
        502, "/internal/gateway/settle", trace=TRACE,
        revision="trusted-router-01999-old",
        timestamp="2026-11-13T13:04:15.215000Z", latency="0.080s",
    )

    # Trace extraction includes unversioned heartbeat and ignores /v1 heartbeat.
    edge_v1_hb_502 = _edge_lb_log(
        502, "/v1/internal/gateway/heartbeat", trace=OTHER_TRACE, details="response_sent_by_backend",
    )
    assert pairing.edge_trace_clauses([edge_hb_502, edge_v1_hb_502]) == [
        f'(trace="projects/quill-cloud-proxy/traces/{TRACE}")',
    ]

    # Exact pairing on unversioned heartbeat succeeds; missing Cloud Run log fails.
    assert pairing.pair_edge_5xx([edge_hb_502], [cr_hb_502]) == ([], [], 1)
    assert pairing.pair_edge_5xx([edge_hb_502], []) == ([], [edge_hb_502], 0)

    # A Cloud Run settle 502 on the same trace cannot excuse an edge heartbeat 502,
    # and a Cloud Run heartbeat 502 cannot excuse an edge settle 502.
    assert pairing.pair_edge_5xx([edge_hb_502], [cr_settle_502]) == ([], [edge_hb_502], 0)
    assert pairing.pair_edge_5xx([edge_settle_502], [cr_hb_502]) == ([], [edge_settle_502], 0)

    # Overlapping readable settle and heartbeat calls sharing one trace each pair
    # with their own path's Cloud Run entry.
    assert pairing.pair_edge_5xx([edge_hb_502, edge_settle_502], [cr_hb_502, cr_settle_502]) == ([], [], 2)

    # Unreadable timing or status on any Cloud Run or load balancer entry on that
    # trace (even on the other path) fails closed for heartbeat too.
    bad_settle_cr = request_log(
        200, "/internal/gateway/settle", trace=TRACE,
        revision="trusted-router-01999-old",
        timestamp="2026-11-13T13:04:16.500000Z", latency=None,
    )
    assert pairing.pair_edge_5xx([edge_hb_502], [cr_hb_502, bad_settle_cr]) == ([], [edge_hb_502], 0)
    bad_lb_url = _edge_lb_log(
        502, "/internal/gateway/heartbeat", trace=TRACE,
        details="response_sent_by_backend",
        backend="trusted-router-control-terminal-c1-backend",
    )
    bad_lb_url["httpRequest"]["requestUrl"] = "not-a-url"
    assert pairing.pair_edge_5xx([edge_hb_502, bad_lb_url], [cr_hb_502]) == ([], [edge_hb_502], 0)

    # Concurrent direct C1 heartbeat 502 containing the Cloud Run heartbeat blocks
    # pairing on the edge heartbeat entry.
    c1_hb_502 = _edge_lb_log(
        502, "/internal/gateway/heartbeat", trace=TRACE,
        details="response_sent_by_backend",
        backend="trusted-router-control-terminal-c1-backend",
        timestamp="2026-11-13T13:04:15.200000Z", latency="0.100s",
    )
    assert pairing.pair_edge_5xx([edge_hb_502, c1_hb_502], [cr_hb_502]) == ([], [edge_hb_502], 0)

    # An untraced pre-cutoff direct C1 heartbeat 502 containing the Cloud Run
    # heartbeat 502 must also block ambiguous pairing on the edge heartbeat 502.
    untraced_c1_hb_502 = _edge_lb_log(
        502, "/internal/gateway/heartbeat", trace=None,
        details="response_sent_by_backend",
        backend="trusted-router-control-terminal-c1-backend",
        timestamp="2026-11-13T13:04:15.200000Z", latency="0.100s",
    )
    assert pairing.pair_edge_5xx([edge_hb_502, untraced_c1_hb_502], [cr_hb_502]) == ([], [edge_hb_502], 0)

    # An untraced pre-cutoff direct C1 settle 502 blocks concurrent edge settle 502
    # on its own path, while a readable untraced direct C1 settle 502 does not block
    # a heartbeat pairing on the other path, and a non-overlapping untraced C1
    # heartbeat 502 does not block either.
    untraced_c1_settle_502 = _edge_lb_log(
        502, "/internal/gateway/settle", trace=None,
        details="response_sent_by_backend",
        backend="trusted-router-control-terminal-c1-backend",
        timestamp="2026-11-13T13:04:15.200000Z", latency="0.100s",
    )
    assert pairing.pair_edge_5xx([edge_settle_502, untraced_c1_settle_502], [cr_settle_502]) == ([], [edge_settle_502], 0)
    assert pairing.pair_edge_5xx([edge_hb_502, untraced_c1_settle_502], [cr_hb_502]) == ([], [], 1)
    disjoint_untraced_c1_hb_502 = _edge_lb_log(
        502, "/internal/gateway/heartbeat", trace=None,
        details="response_sent_by_backend",
        backend="trusted-router-control-terminal-c1-backend",
        timestamp="2026-11-13T13:04:16.000000Z", latency="0.100s",
    )
    assert pairing.pair_edge_5xx([edge_hb_502, disjoint_untraced_c1_hb_502], [cr_hb_502]) == ([], [], 1)

    # An unreadable untraced pre-cutoff direct C1 entry fails closed and blocks
    # edge pairing even on the other path.
    unreadable_untraced_c1 = _edge_lb_log(
        502, "/internal/gateway/settle", trace=None,
        details="response_sent_by_backend",
        backend="trusted-router-control-terminal-c1-backend",
        timestamp="2026-11-13T13:04:15.200000Z", latency=None,
    )
    assert pairing.pair_edge_5xx([edge_hb_502, unreadable_untraced_c1], [cr_hb_502]) == ([], [edge_hb_502], 0)

    # Versioned /v1 heartbeat never excuses unversioned heartbeat and fails closed
    # if ever logged on the edge backend.
    cr_v1_hb_502 = request_log(
        502, "/v1/internal/gateway/heartbeat", trace=TRACE,
        revision="trusted-router-01999-old",
        timestamp="2026-11-13T13:04:15.210000Z", latency="0.080s",
    )
    assert pairing.pair_edge_5xx([edge_hb_502], [cr_v1_hb_502]) == ([], [edge_hb_502], 0)
    assert pairing.pair_edge_5xx([edge_v1_hb_502], [cr_v1_hb_502]) == ([], [edge_v1_hb_502], 0)

    # Balancer timeout 504 on either backend for heartbeat fails as balancer failure.
    for backend in ("tr-fastpath-edge-backend", "trusted-router-control-terminal-c1-backend"):
        lb_504 = _edge_lb_log(
            504, "/internal/gateway/heartbeat", trace=TRACE,
            details="backend_timeout", latency="24.000s", backend=backend,
        )
        cr_504 = request_log(504, "/internal/gateway/heartbeat", trace=TRACE, latency="24.000s")
        assert pairing.pair_edge_5xx([lb_504], [cr_504]) == ([lb_504], [], 0), backend


def test_gate_counts_edge_heartbeat_5xx_end_to_end(tmp_path: Path) -> None:
    """assert_no_billing_5xx.sh fails on edge-own and balancer heartbeat 5xx,
    passes on a marked Cloud Run heartbeat owner-retry 503 passed on by the
    edge, fails on an unmarked one, and promotes post-cutoff candidate heartbeat
    503s that excused a pre-cutoff edge entry."""
    edge_hb_502 = _edge_lb_log(
        502, "/internal/gateway/heartbeat", trace=TRACE, details="response_sent_by_backend",
        timestamp="2026-11-13T13:04:15.200000Z", latency="0.100s",
    )
    own_dir = tmp_path / "edge_hb_own"
    own_dir.mkdir()
    own_fail, _calls = _run_gate(
        own_dir,
        edge=[edge_hb_502],
        edge_cr=[],
        env={"TR_BILLING_5XX_LINE_RETRIES": "0"},
    )
    assert own_fail.returncode == 1
    assert "edge settle/heartbeat 5xx not matched by a Cloud Run request log" in own_fail.stdout

    # Marked Cloud Run heartbeat owner-retry 503 passed on by the edge passes.
    edge_hb_503 = _edge_lb_log(
        503, "/internal/gateway/heartbeat", trace=TRACE, details="response_sent_by_backend",
        timestamp="2026-11-13T13:04:15.200000Z", latency="0.100s",
    )
    cr_hb_503 = _heartbeat_503(
        TRACE, timestamp="2026-11-13T13:04:15.210000Z", latency="0.080s",
    )
    cr_hb_503_with_res = {
        **cr_hb_503,
        "resource": {
            "type": "cloud_run_revision",
            "labels": {"revision_name": "trusted-router-02000-new"},
        },
    }
    hb_mark = _owner_retry_line_entry(TRACE, timestamp="2026-11-13T13:04:15.240000Z")

    ok_dir = tmp_path / "edge_hb_503_marked"
    ok_dir.mkdir()
    ok_res, _calls = _run_gate(
        ok_dir,
        requests=[cr_hb_503],
        lines=[hb_mark],
        edge=[edge_hb_503],
        edge_cr=[cr_hb_503_with_res],
        env={"TR_BILLING_5XX_LINE_RETRIES": "0"},
    )
    assert ok_res.returncode == 0, ok_res.stdout + ok_res.stderr
    assert "edge settle/heartbeat 5xx: 1, passed on from Cloud Run: 1, edge own: 0, balancer: 0" in ok_res.stdout

    # Same edge heartbeat 503 with an unmarked candidate Cloud Run 503 fails.
    unmarked_dir = tmp_path / "edge_hb_503_unmarked"
    unmarked_dir.mkdir()
    unmarked_res, _calls = _run_gate(
        unmarked_dir,
        requests=[],
        lines=[],
        edge=[edge_hb_503],
        edge_cr=[cr_hb_503_with_res],
        env={"TR_BILLING_5XX_LINE_RETRIES": "0"},
    )
    assert unmarked_res.returncode == 1
    assert "unpaired: 1" in unmarked_res.stdout

    # Candidate Cloud Run heartbeat 502 revealed by edge_cr fails at once.
    cand_hb_502 = request_log(
        502, "/internal/gateway/heartbeat", trace=TRACE,
        revision="trusted-router-02000-new",
        timestamp="2026-11-13T13:04:15.210000Z", latency="0.080s",
    )
    cand_dir = tmp_path / "cand_hb_502"
    cand_dir.mkdir()
    cand_res, _calls = _run_gate(
        cand_dir,
        edge=[edge_hb_502],
        edge_cr=[cand_hb_502],
        env={"TR_BILLING_5XX_LINE_RETRIES": "0"},
    )
    assert cand_res.returncode == 1
    assert "Cloud Run settle/heartbeat 5xx on candidate revision" in cand_res.stdout

    # Balancer 504 on heartbeat fails at once on both backends without retrying.
    for name, backend in (
        ("edge_hb_504", "tr-fastpath-edge-backend"),
        ("c1_hb_504", "trusted-router-control-terminal-c1-backend"),
    ):
        sub = tmp_path / name
        sub.mkdir()
        lb_504 = _edge_lb_log(
            504, "/internal/gateway/heartbeat", trace=TRACE,
            details="backend_timeout", latency="24.000s", backend=backend,
        )
        res_504, calls_504 = _run_gate(
            sub,
            edge=[lb_504],
            edge_cr=[],
            env={"TR_BILLING_5XX_LINE_RETRIES": "3"},
        )
        assert res_504.returncode == 1, name
        assert "balancer-generated settle/heartbeat 5xx" in res_504.stdout, name
        assert sum('resource.type="http_load_balancer"' in c for c in calls_504) == 1, name

    # Post-cutoff candidate heartbeat 503 excusing pre-cutoff edge heartbeat 503
    # fails when unmarked and passes when marked with billing.heartbeat_owner_retry.
    rel_edge = _edge_lb_log(
        503, "/internal/gateway/heartbeat", trace=TRACE,
        details="response_sent_by_backend", latency="0.100s",
    )
    rel_cr = request_log(
        503, "/internal/gateway/heartbeat", trace=TRACE,
        revision="trusted-router-02000-new", latency="0.050s",
    )
    rel_cr["insertId"] = "cand-hb-post"
    rel_cr_norm = {k: v for k, v in rel_cr.items() if k != "resource"}

    rel_unmarked_dir = tmp_path / "rel_hb_unmarked"
    rel_unmarked_dir.mkdir()
    rel_unmarked = _run_cutoff_relative_edge_gate(
        rel_unmarked_dir,
        edge=[(-10_000_000, rel_edge)],
        edge_cr=[(10_000_000, rel_cr)],
        overlap=[(10_000_000, rel_cr_norm)],
    )
    assert rel_unmarked.returncode == 1, rel_unmarked.stdout + rel_unmarked.stderr
    assert "unpaired: 1" in rel_unmarked.stdout

    rel_marked_dir = tmp_path / "rel_hb_marked"
    rel_marked_dir.mkdir()
    rel_marked = _run_cutoff_relative_edge_gate(
        rel_marked_dir,
        edge=[(-10_000_000, rel_edge)],
        edge_cr=[(10_000_000, rel_cr)],
        overlap=[(10_000_000, rel_cr_norm)],
        lines=[(30_000_000, _owner_retry_line_entry(TRACE))],
    )
    assert rel_marked.returncode == 0, rel_marked.stdout + rel_marked.stderr

    # Pre-cutoff edge heartbeat 502 alongside an untraced direct C1 heartbeat 502
    # that also contains the old-revision Cloud Run heartbeat 502 fails the gate.
    old_cr_hb_502 = request_log(
        502, "/internal/gateway/heartbeat", trace=TRACE,
        revision="trusted-router-01999-old",
        timestamp="2026-11-13T13:04:15.210000Z", latency="0.080s",
    )
    untraced_c1_hb_502 = _edge_lb_log(
        502, "/internal/gateway/heartbeat", trace=None,
        details="response_sent_by_backend",
        backend="trusted-router-control-terminal-c1-backend",
        timestamp="2026-11-13T13:04:15.200000Z", latency="0.100s",
    )
    ambig_dir = tmp_path / "untraced_c1_hb_502"
    ambig_dir.mkdir()
    ambig_res, _calls = _run_gate(
        ambig_dir,
        edge=[edge_hb_502, untraced_c1_hb_502],
        edge_cr=[old_cr_hb_502],
        env={"TR_BILLING_5XX_LINE_RETRIES": "0"},
    )
    assert ambig_res.returncode == 1
    assert "edge settle/heartbeat 5xx not matched by a Cloud Run request log" in ambig_res.stdout


def test_post_cutoff_untraced_direct_c1_502_blocks_edge_heartbeat_502(tmp_path: Path) -> None:
    """The post-cutoff load balancer overlap query fetches by time overlap,
    not by trace alone, so an untraced direct C1 502 in the edge window is
    retrieved and prevents an old-revision Cloud Run 502 from excusing the
    edge heartbeat 502."""
    edge_hb_502 = _edge_lb_log(
        502, "/internal/gateway/heartbeat", trace=TRACE,
        details="response_sent_by_backend", latency="0.100s",
    )
    untraced_c1_hb_502 = _edge_lb_log(
        502, "/internal/gateway/heartbeat", trace=None,
        details="response_sent_by_backend", latency="0.079s",
        backend="trusted-router-control-terminal-c1-backend",
    )
    old_cr_hb_502 = request_log(
        502, "/internal/gateway/heartbeat", trace=TRACE,
        revision="trusted-router-01999-old", latency="0.050s",
    )

    # Edge heartbeat 502 spans cutoff -10 ms to +90 ms, untraced direct C1 502
    # spans +1 ms to +80 ms, and old-revision Cloud Run 502 spans +10 ms to +60 ms.
    blocked_dir = tmp_path / "blocked"
    blocked_dir.mkdir()
    blocked = _run_cutoff_relative_edge_gate(
        blocked_dir,
        edge=[(-10_000_000, edge_hb_502)],
        edge_cr=[(10_000_000, old_cr_hb_502)],
        edge_overlap=[(1_000_000, untraced_c1_hb_502)],
    )
    assert blocked.returncode == 1, blocked.stdout + blocked.stderr
    assert "edge own: 1" in blocked.stdout
    overlap_queries = [
        json.loads(line)
        for line in (blocked_dir / "edge_overlap_queries.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(overlap_queries) == 2
    assert any('timestamp<"' in q for q in overlap_queries)
    assert any('timestamp>"' in q for q in overlap_queries)
    for query in overlap_queries:
        assert 'trace="' not in query
        assert "/internal/gateway/(settle|heartbeat)" in query
        assert 'resource.labels.backend_service_name="trusted-router-control-terminal-c1-backend"' in query

    # Control: when the untraced post-cutoff direct C1 502 does not contain the
    # Cloud Run 502 (or hits /internal/gateway/settle instead), pairing passes.
    disjoint_dir = tmp_path / "disjoint"
    disjoint_dir.mkdir()
    disjoint = _run_cutoff_relative_edge_gate(
        disjoint_dir,
        edge=[(-10_000_000, edge_hb_502)],
        edge_cr=[(10_000_000, old_cr_hb_502)],
        edge_overlap=[(70_000_000, untraced_c1_hb_502)],
    )
    assert disjoint.returncode == 0, disjoint.stdout + disjoint.stderr

    other_path_dir = tmp_path / "other_path"
    other_path_dir.mkdir()
    untraced_c1_settle_502 = _edge_lb_log(
        502, "/internal/gateway/settle", trace=None,
        details="response_sent_by_backend", latency="0.079s",
        backend="trusted-router-control-terminal-c1-backend",
    )
    other_path = _run_cutoff_relative_edge_gate(
        other_path_dir,
        edge=[(-10_000_000, edge_hb_502)],
        edge_cr=[(10_000_000, old_cr_hb_502)],
        edge_overlap=[(1_000_000, untraced_c1_settle_502)],
    )
    assert other_path.returncode == 0, other_path.stdout + other_path.stderr


def test_pre_since_untraced_direct_c1_502_blocks_edge_heartbeat_502(tmp_path: Path) -> None:
    """The overlap read reaches back before SINCE by the route timeout (24 s)
    so an untraced direct C1 502 starting before SINCE blocks pairing without
    adding earlier failures to the gate."""
    since = "2026-11-13T13:00:00Z"
    edge_hb_502 = _edge_lb_log(
        502, "/internal/gateway/heartbeat", trace=TRACE,
        details="response_sent_by_backend", latency="0.089s",
    )
    untraced_c1_hb_502 = _edge_lb_log(
        502, "/internal/gateway/heartbeat", trace=None,
        details="response_sent_by_backend", latency="0.090s",
        backend="trusted-router-control-terminal-c1-backend",
    )
    old_cr_hb_502 = request_log(
        502, "/internal/gateway/heartbeat", trace=TRACE,
        revision="trusted-router-01999-old", latency="0.050s",
    )

    # Finding's case: direct C1 spans SINCE - 10 ms to +80 ms, edge spans
    # +1 ms to +90 ms, old-revision Cloud Run spans +10 ms to +60 ms.
    blocked_dir = tmp_path / "blocked"
    blocked_dir.mkdir()
    blocked = _run_cutoff_relative_edge_gate(
        blocked_dir,
        edge=[(1_000_000, edge_hb_502)],
        edge_cr=[(10_000_000, old_cr_hb_502)],
        edge_overlap=[(-10_000_000, untraced_c1_hb_502)],
        anchor="since",
        since=since,
    )
    assert blocked.returncode == 1, blocked.stdout + blocked.stderr
    assert "edge own: 1" in blocked.stdout
    overlap_queries = [
        json.loads(line)
        for line in (blocked_dir / "edge_overlap_queries.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(overlap_queries) == 1
    assert 'timestamp>="2026-11-13T12:59:36.000000Z"' in overlap_queries[0]
    assert f'timestamp<"{since}"' in overlap_queries[0]
    assert 'trace="' not in overlap_queries[0]

    # Exact 24 s lookback boundary: a request starting at SINCE - 24 s still
    # joins ambiguity checking, while one starting 1 ms earlier does not.
    long_c1_hb_502 = _edge_lb_log(
        502, "/internal/gateway/heartbeat", trace=None,
        details="response_sent_by_backend", latency="24.080s",
        backend="trusted-router-control-terminal-c1-backend",
    )
    at_bound_dir = tmp_path / "at_bound"
    at_bound_dir.mkdir()
    at_bound = _run_cutoff_relative_edge_gate(
        at_bound_dir,
        edge=[(1_000_000, edge_hb_502)],
        edge_cr=[(10_000_000, old_cr_hb_502)],
        edge_overlap=[(-24_000_000_000, long_c1_hb_502)],
        anchor="since",
        since=since,
    )
    assert at_bound.returncode == 1, at_bound.stdout + at_bound.stderr
    assert "edge own: 1" in at_bound.stdout

    past_bound_dir = tmp_path / "past_bound"
    past_bound_dir.mkdir()
    past_bound = _run_cutoff_relative_edge_gate(
        past_bound_dir,
        edge=[(1_000_000, edge_hb_502)],
        edge_cr=[(10_000_000, old_cr_hb_502)],
        edge_overlap=[(-24_000_001_000, long_c1_hb_502)],
        anchor="since",
        since=since,
    )
    assert past_bound.returncode == 0, past_bound.stdout + past_bound.stderr

    # Pre-SINCE balancer 504 and edge-own 502 that do not overlap the in-window
    # Cloud Run entry are not added to the gate.
    disjoint_pre_dir = tmp_path / "disjoint_pre"
    disjoint_pre_dir.mkdir()
    pre_balancer_504 = _edge_lb_log(
        504, "/internal/gateway/heartbeat", trace=None,
        details="backend_timeout", latency="0.100s",
        backend="trusted-router-control-terminal-c1-backend",
    )
    pre_edge_502 = _edge_lb_log(
        502, "/internal/gateway/heartbeat", trace=None,
        details="response_sent_by_backend", latency="0.100s",
        backend="tr-fastpath-edge-backend",
    )
    disjoint_pre = _run_cutoff_relative_edge_gate(
        disjoint_pre_dir,
        edge=[(1_000_000, edge_hb_502)],
        edge_cr=[(10_000_000, old_cr_hb_502)],
        edge_overlap=[
            (-5_000_000_000, pre_balancer_504),
            (-4_000_000_000, pre_edge_502),
        ],
        anchor="since",
        since=since,
    )
    assert disjoint_pre.returncode == 0, disjoint_pre.stdout + disjoint_pre.stderr

    # Control: a pre-SINCE untraced direct C1 settle 502 does not block
    # heartbeat pairing.
    settle_pre_dir = tmp_path / "settle_pre"
    settle_pre_dir.mkdir()
    untraced_c1_settle_502 = _edge_lb_log(
        502, "/internal/gateway/settle", trace=None,
        details="response_sent_by_backend", latency="0.090s",
        backend="trusted-router-control-terminal-c1-backend",
    )
    settle_pre = _run_cutoff_relative_edge_gate(
        settle_pre_dir,
        edge=[(1_000_000, edge_hb_502)],
        edge_cr=[(10_000_000, old_cr_hb_502)],
        edge_overlap=[(-10_000_000, untraced_c1_settle_502)],
        anchor="since",
        since=since,
    )
    assert settle_pre.returncode == 0, settle_pre.stdout + settle_pre.stderr


def test_pre_since_candidate_503_blocks_ambiguous_retry_mark_without_being_judged(tmp_path: Path) -> None:
    """A candidate 503 starting before SINCE and still running at SINCE joins
    mark ambiguity without being judged, bounded below by the service's
    request timeout (300 s)."""
    from collections import Counter

    from scripts.deploy import billing_5xx_lease_headroom as pairing

    since = "2026-11-13T13:00:00Z"

    # Finding's case: pre-SINCE heartbeat 503 runs from SINCE - 10 ms to +45 ms
    # and writes its owner-retry mark at +30 ms; an unmarked heartbeat 503 of
    # the same trace runs from +10 ms to +70 ms and must not be excused.
    pre_hb_503 = _heartbeat_503(TRACE, latency="0.055s")
    in_hb_503 = _heartbeat_503(TRACE, latency="0.060s")
    mark = _owner_retry_line_entry(TRACE)

    blocked_dir = tmp_path / "blocked"
    blocked_dir.mkdir()
    blocked = _run_cutoff_relative_edge_gate(
        blocked_dir,
        edge=[],
        edge_cr=[],
        requests=[(10_000_000, in_hb_503)],
        lines=[(30_000_000, mark)],
        overlap=[(-10_000_000, pre_hb_503)],
        anchor="since",
        since=since,
    )
    assert blocked.returncode == 1, blocked.stdout + blocked.stderr
    assert "heartbeat 503s: 1, paired with an owner-retry line: 0, unpaired: 1" in blocked.stdout
    overlap_queries = [
        json.loads(line)
        for line in (blocked_dir / "cand_overlap_queries.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(overlap_queries) == 1
    assert 'timestamp>="2026-11-13T12:55:00.000000Z"' in overlap_queries[0]
    assert f'timestamp<"{since}"' in overlap_queries[0]
    assert 'httpRequest.status=503' in overlap_queries[0]

    # Exact 300 s lookback boundary: a 503 starting at SINCE - 300 s and still
    # running at +45 ms blocks pairing, while one starting 1 ms earlier is
    # outside the read window.
    long_pre_hb = _heartbeat_503(TRACE, latency="300.045s")
    at_bound_dir = tmp_path / "at_bound"
    at_bound_dir.mkdir()
    at_bound = _run_cutoff_relative_edge_gate(
        at_bound_dir,
        edge=[],
        edge_cr=[],
        requests=[(10_000_000, in_hb_503)],
        lines=[(30_000_000, mark)],
        overlap=[(-300_000_000_000, long_pre_hb)],
        anchor="since",
        since=since,
    )
    assert at_bound.returncode == 1, at_bound.stdout + at_bound.stderr
    assert "unpaired: 1" in at_bound.stdout

    past_bound_dir = tmp_path / "past_bound"
    past_bound_dir.mkdir()
    past_bound = _run_cutoff_relative_edge_gate(
        past_bound_dir,
        edge=[],
        edge_cr=[],
        requests=[(10_000_000, in_hb_503)],
        lines=[(30_000_000, mark)],
        overlap=[(-300_000_001_000, long_pre_hb)],
        anchor="since",
        since=since,
    )
    assert past_bound.returncode == 0, past_bound.stdout + past_bound.stderr

    # Pre-SINCE 503s are never judged and do not count against the allowance:
    # different trace, finished before the mark, different route, or zero
    # in-window 503s all pass.
    finished_pre = _heartbeat_503(TRACE, latency="0.005s")
    other_trace_pre = _heartbeat_503(OTHER_TRACE, latency="0.055s")
    settle_pre = _settle_503(TRACE, latency="0.055s")
    clean_dir = tmp_path / "clean"
    clean_dir.mkdir()
    clean = _run_cutoff_relative_edge_gate(
        clean_dir,
        edge=[],
        edge_cr=[],
        requests=[(10_000_000, in_hb_503)],
        lines=[(30_000_000, mark)],
        overlap=[
            (-10_000_000, finished_pre),
            (-10_000_000, other_trace_pre),
            (-10_000_000, settle_pre),
        ],
        anchor="since",
        since=since,
        env={"TR_BILLING_5XX_HEARTBEAT_RETRY_ALLOWANCE": "1"},
    )
    assert clean.returncode == 0, clean.stdout + clean.stderr
    assert "heartbeat 503s: 1, paired with an owner-retry line: 1, unpaired: 0" in clean.stdout

    no_in_window_dir = tmp_path / "no_in_window"
    no_in_window_dir.mkdir()
    no_in_window = _run_cutoff_relative_edge_gate(
        no_in_window_dir,
        edge=[],
        edge_cr=[],
        requests=[],
        lines=[],
        overlap=[(-10_000_000, pre_hb_503)],
        anchor="since",
        since=since,
    )
    assert no_in_window.returncode == 0, no_in_window.stdout + no_in_window.stderr

    # A pre-SINCE 503 missing latency has an unknown end and fails closed.
    no_latency_pre = {
        **pre_hb_503,
        "httpRequest": {k: v for k, v in pre_hb_503["httpRequest"].items() if k != "latency"},
    }
    no_lat_dir = tmp_path / "no_latency"
    no_lat_dir.mkdir()
    no_lat = _run_cutoff_relative_edge_gate(
        no_lat_dir,
        edge=[],
        edge_cr=[],
        requests=[(10_000_000, in_hb_503)],
        lines=[(30_000_000, mark)],
        overlap=[(-10_000_000, no_latency_pre)],
        anchor="since",
        since=since,
    )
    assert no_lat.returncode == 1, no_lat.stdout + no_lat.stderr
    assert "unpaired: 1" in no_lat.stdout

    # Direct pairing unit check: pre-SINCE overlapping 503 blocks an in-window
    # mark, while a pre-SINCE 503 ending before the mark does not.
    req_in = _heartbeat_503(TRACE, timestamp="2026-11-13T13:00:00.010000Z", latency="0.060s")
    mark_in = _owner_retry_line_entry(TRACE, timestamp="2026-11-13T13:00:00.030000Z")
    pre_overlap = _heartbeat_503(TRACE, timestamp="2026-11-13T12:59:59.990000Z", latency="0.055s")
    pre_finished = _heartbeat_503(TRACE, timestamp="2026-11-13T12:59:59.990000Z", latency="0.005s")
    assert pairing.pair([req_in], [mark_in], [pre_overlap]) == ([req_in], Counter())
    assert pairing.pair([req_in], [mark_in], [pre_finished]) == ([], Counter({"heartbeat owner retry": 1}))

    # Invalid TR_CLOUD_RUN_TIMEOUT_SECONDS fails closed.
    bad_timeout_dir = tmp_path / "bad_timeout"
    bad_timeout_dir.mkdir()
    bad_timeout = _run_cutoff_relative_edge_gate(
        bad_timeout_dir,
        edge=[],
        edge_cr=[],
        anchor="since",
        since=since,
        env={"TR_CLOUD_RUN_TIMEOUT_SECONDS": "0"},
    )
    assert bad_timeout.returncode == 1
    assert "TR_CLOUD_RUN_TIMEOUT_SECONDS must be a positive whole number" in bad_timeout.stderr

    rollout = (ROOT / "scripts" / "deploy" / "rollout.sh").read_text(encoding="utf-8")
    gate_src = (ROOT / "scripts" / "deploy" / "assert_no_billing_5xx.sh").read_text(encoding="utf-8")
    assert '--timeout "${TR_CLOUD_RUN_TIMEOUT_SECONDS:-300}"' in rollout
    assert 'SERVICE_REQUEST_TIMEOUT_SECONDS="${TR_CLOUD_RUN_TIMEOUT_SECONDS:-300}"' in gate_src
