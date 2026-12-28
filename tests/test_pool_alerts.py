"""Alert filters, PromQL queries, and deploy wiring for Pool."""

from __future__ import annotations

import ast
import logging
import re
from pathlib import Path
from typing import Any

import yaml
from fastapi import APIRouter

from tests import test_billing_5xx_lease_headroom as billing
from tests.test_logging_sampling import EXCLUSIONS, PROJECT_LOGS, _filter, matches, run_line
from trusted_router.config import Settings
from trusted_router.routes.internal import auction as internal_auction
from trusted_router.token_auction import service as svc
from trusted_router.token_auction import tick_cli
from trusted_router.token_auction.fence import FenceOutcome, FenceReport

ROOT = Path(__file__).resolve().parents[1]
POOL_COMPLETED, POOL_LEDGER_FAILED = "trustedrouter_pool_round_completed", "trustedrouter_pool_ledger_failed_run"
ROUND_JOB, ROUNDS_SERVICE, MAIN_SERVICE = "trusted-router-pool-round", "trusted-router-pool-rounds", "trusted-router"
SERIES = 'monitored_resource="cloud_run_revision"'
FORMATS = ("%(levelname)s:%(name)s:%(message)s", "%(levelname)s %(name)s %(message)s")
LOG_STRATEGY = {"notificationRateLimit": {"period": "1800s"}, "autoClose": "1800s"}
PROMQL_STRATEGY = {"autoClose": "1800s", "notificationPrompts": ["OPENED", "CLOSED"]}


def _policy(name: str) -> dict[str, Any]:
    return dict(yaml.safe_load((billing.DEPLOY / "gateway-alerts" / name).read_text(encoding="utf-8")))


def _pattern(flt: str) -> str:
    (pat,) = re.findall(r'textPayload =~ "([^"]+)"', flt)
    assert pat.startswith("^") and "\\\\" not in pat, pat
    return pat


def _job_line(text: str, job: str = ROUND_JOB) -> dict[str, Any]:
    return {"logName": PROJECT_LOGS + "run.googleapis.com%2Fstderr", "resource": {"type": "cloud_run_job", "labels": {"job_name": job}}, "textPayload": text}


def _svc_line(text: str, service: str = ROUNDS_SERVICE) -> dict[str, Any]:
    return run_line(text, "stderr", service=service)


def _assert_not_excluded(entry: dict[str, Any]) -> None:
    assert not any(matches(_filter(name), entry) for name in EXCLUSIONS), entry


def _assert_rejects(flt: str, sample: str, others: tuple[dict[str, Any], ...], good: dict[str, Any]) -> None:
    mismatched = {"logName": PROJECT_LOGS + "run.googleapis.com%2Fstderr", "resource": {"type": "cloud_run_job", "labels": {"service_name": ROUNDS_SERVICE}}, "textPayload": sample}
    for entry in (*others, mismatched):
        assert not matches(flt, entry), entry
    spoofed = f"INFO:trusted_router.token_auction.ledger:auction_ledger.applied order_id={sample}"
    assert not matches(flt, {**good, "textPayload": re.sub(r"^(INFO|ERROR)", "WARNING", sample)})
    assert not matches(flt, {**good, "textPayload": spoofed})


def _grade(outcome: svc.RoundOutcome, refused: svc.RoundRefusedReason | None = None) -> svc.GradeRoundReport:
    c = outcome is svc.RoundOutcome.CLEARED
    return svc.GradeRoundReport("tier-a", outcome, 100, 90 if c else None, 10 if c else 0, 1 if c else 0, 0, 0, refused, "RuntimeError" if outcome is svc.RoundOutcome.ERROR else None, 5)


def _tick_report(*, fence: FenceOutcome = FenceOutcome.OPEN, rounds: tuple[svc.GradeRoundReport, ...] = (), ledger_failed: int = 0, error_count: int = 0) -> svc.TickReport:
    fence_rep = FenceReport(fence, 1, 2 if fence is FenceOutcome.STOPPED else 1, "restored" if fence is FenceOutcome.STOPPED else "", "RuntimeError" if fence is FenceOutcome.UNVERIFIED else None)
    return svc.TickReport(rounds, svc.SweepReport(0, 1, False, False, None, 1), svc.LedgerDrainReport(0, 0, ledger_failed, 1, True, False, None, 1), error_count, 5, 10, "0123456789ab", fence_rep)


def _render_report(report: svc.TickReport) -> list[str]:
    records: list[logging.LogRecord] = []
    handler = logging.Handler(logging.INFO)
    handler.emit = records.append  # type: ignore[method-assign]
    runner = tick_cli.TickRunner(settings=Settings(_env_file=None), service=type("_S", (), {"tick": staticmethod(lambda **_k: report)})(), store=object())
    previous = tick_cli.logger.level
    tick_cli.logger.addHandler(handler)
    tick_cli.logger.setLevel(logging.INFO)
    try:
        runner.run_once(heartbeat=lambda *_a, **_k: None, announce_pauses=lambda *_a, **_k: 0, pending_pauses=lambda *_a, **_k: 0, sender_available=lambda _s: False)
    finally:
        tick_cli.logger.removeHandler(handler)
        tick_cli.logger.setLevel(previous)
    (record,) = records
    return [logging.Formatter(fmt).format(record) for fmt in FORMATS]


def _has_main_block(tree: ast.Module) -> bool:
    for node in tree.body:
        if not (isinstance(node, ast.If) and isinstance(node.test, ast.Compare)):
            continue
        if len(node.test.ops) != 1 or not isinstance(node.test.ops[0], ast.Eq) or len(node.test.comparators) != 1:
            continue
        left, right = node.test.left, node.test.comparators[0]
        if (
            (isinstance(left, ast.Name) and left.id == "__name__" and isinstance(right, ast.Constant) and right.value == "__main__")
            or (isinstance(right, ast.Name) and right.id == "__name__" and isinstance(left, ast.Constant) and left.value == "__main__")
        ):
            return True
    return False


def _module_logger_arg(tree: ast.Module) -> ast.expr:
    found: list[ast.expr] = []
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if not any(isinstance(t, ast.Name) and t.id == "logger" for t in node.targets):
            continue
        if (
            isinstance(node.value, ast.Call)
            and ast.unparse(node.value.func) == "logging.getLogger"
            and len(node.value.args) == 1
        ):
            found.append(node.value.args[0])
    assert len(found) == 1, f"expected one module logger = logging.getLogger(...) call, got {len(found)}"
    return found[0]


def _check_ast_alert(policy_name: str, display_name: str, sources: tuple[tuple[str, str], ...], resources: tuple[Any, ...], others: tuple[Any, ...], min_calls: int) -> None:
    policy = _policy(policy_name)
    assert policy["displayName"] == display_name and policy["alertStrategy"] == LOG_STRATEGY
    flt = policy["conditions"][0]["conditionMatchedLog"]["filter"]
    pat = _pattern(flt)
    matched_calls, sample = 0, ""
    for rel_path, prefix in sources:
        path = ROOT / rel_path
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text)
        logger_name = ".".join(path.relative_to(ROOT / "src").with_suffix("").parts)
        arg = _module_logger_arg(tree)
        if _has_main_block(tree):
            assert isinstance(arg, ast.Constant) and arg.value == logger_name, (rel_path, ast.unparse(arg))
        else:
            assert isinstance(arg, ast.Name) and arg.id == "__name__", (rel_path, ast.unparse(arg))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str) and ast.unparse(node.func.value) == "logger"):
                continue
            level, message = node.func.attr, node.args[0].value
            should_match = level == "error" and message.startswith(prefix)
            matched_calls += int(should_match)
            args = tuple(7 if spec == "%d" else "x" for spec in re.findall(r"%[sd]", message))
            rec = logging.LogRecord(logger_name, getattr(logging, level.upper()), __file__, 0, message, args, None)
            for line in (logging.Formatter(fmt).format(rec) for fmt in FORMATS):
                sample = sample or (line if should_match else "")
                assert bool(re.search(pat, line)) is should_match, (rel_path, level, line)
                for make_entry in resources:
                    entry = make_entry(line)
                    assert matches(flt, entry) is should_match, (rel_path, entry)
                    if should_match:
                        _assert_not_excluded(entry)
    assert matched_calls >= min_calls and sample
    _assert_rejects(flt, sample, tuple(make(sample) for make in others), _svc_line(sample))


def _tick_cases() -> list[tuple[str, svc.TickReport, bool, bool, bool]]:
    """Reports and expected matches for (completed counter, ledger-failed counter, round-errors alert)."""
    return [
        ("cleared", _tick_report(rounds=(_grade(svc.RoundOutcome.CLEARED),)), True, False, False),
        ("no_trade", _tick_report(rounds=(_grade(svc.RoundOutcome.NO_TRADE),)), True, False, False),
        ("halted", _tick_report(rounds=(_grade(svc.RoundOutcome.HALTED),)), True, False, False),
        ("too_soon", _tick_report(rounds=(_grade(svc.RoundOutcome.REFUSED, svc.RoundRefusedReason.TOO_SOON),)), True, False, False),
        ("conflict_only", _tick_report(rounds=(_grade(svc.RoundOutcome.REFUSED, svc.RoundRefusedReason.CONFLICT),)), False, False, False),
        ("all_error", _tick_report(rounds=(_grade(svc.RoundOutcome.ERROR),), error_count=1), False, False, True),
        ("fence_paused", _tick_report(fence=FenceOutcome.PAUSED), True, False, False),
        ("fence_stopped", _tick_report(fence=FenceOutcome.STOPPED, error_count=3), False, False, True),
        ("fence_unverified", _tick_report(fence=FenceOutcome.UNVERIFIED, error_count=3), False, False, True),
        ("ledger_failed_0", _tick_report(rounds=(_grade(svc.RoundOutcome.CLEARED),), ledger_failed=0), True, False, False),
        ("ledger_failed_3", _tick_report(rounds=(_grade(svc.RoundOutcome.CLEARED),), ledger_failed=3, error_count=1), True, True, True),
    ]


def _applied_policies(calls: list[str]) -> list[str]:
    return [c.split("--policy-from-file=")[1].split()[0].rsplit("/", 1)[1] for c in calls if "monitoring policies update" in c or "monitoring policies create" in c]


def test_pool_round_and_ledger_counters_match_real_tick_reports() -> None:
    filters = billing._metric_filters()
    completed, ledger_failed = filters[POOL_COMPLETED], filters[POOL_LEDGER_FAILED]
    completed_pat, failed_pat = _pattern(completed), _pattern(ledger_failed)
    for label, report, want_completed, want_failed, _want_err in _tick_cases():
        for line in _render_report(report):
            entry = _svc_line(line)
            assert matches(completed, entry) is want_completed and bool(re.search(completed_pat, line)) is want_completed, (label, line)
            assert matches(ledger_failed, entry) is want_failed and bool(re.search(failed_pat, line)) is want_failed, (label, line)
            if want_completed or want_failed:
                _assert_not_excluded(entry)
    for flt, sample in (
        (completed, _render_report(_tick_report(rounds=(_grade(svc.RoundOutcome.CLEARED),)))[0]),
        (ledger_failed, _render_report(_tick_report(rounds=(_grade(svc.RoundOutcome.CLEARED),), ledger_failed=3, error_count=1))[0]),
    ):
        _assert_rejects(flt, sample, (_job_line(sample), _svc_line(sample, service=MAIN_SERVICE)), _svc_line(sample))


def test_pool_round_errors_alert_matches_real_error_tick_reports() -> None:
    policy = _policy("pool-round-errors.yaml")
    assert policy["displayName"] == "TR Pool: a round's report has errors" and policy["alertStrategy"] == LOG_STRATEGY
    flt = policy["conditions"][0]["conditionMatchedLog"]["filter"]
    pat = _pattern(flt)
    for label, report, _c, _f, want_err in _tick_cases():
        for line in _render_report(report):
            assert bool(re.search(pat, line)) is want_err, (label, line)
            for entry in (_job_line(line), _svc_line(line)):
                assert matches(flt, entry) is want_err, (label, entry)
                if want_err:
                    _assert_not_excluded(entry)
    sample = _render_report(_tick_report(rounds=(_grade(svc.RoundOutcome.ERROR),), error_count=1))[0]
    _assert_rejects(flt, sample, (_svc_line(sample, service=MAIN_SERVICE), _job_line(sample, job="trusted-router-pool-schema")), _svc_line(sample))


def test_pool_pause_email_alert_matches_every_error_announce_call() -> None:
    _check_ast_alert(
        "pool-pause-email.yaml", "TR Pool: a pause email was not sent",
        (("src/trusted_router/token_auction/tick_cli.py", "auction_tick.announce_"), ("src/trusted_router/token_auction/overload.py", "auction_overload.announce_"), ("src/trusted_router/routes/internal/auction.py", "auction.announce_")),
        (_job_line, _svc_line, lambda s: _svc_line(s, service=MAIN_SERVICE)),
        (lambda s: _svc_line(s, service="trusted-router-public"), lambda s: _job_line(s, job="trusted-router-pool-schema")),
        min_calls=11,
    )
    flt = _policy("pool-pause-email.yaml")["conditions"][0]["conditionMatchedLog"]["filter"]
    for sep in (":", " "):
        err = f"ERROR{sep}trusted_router.routes.internal.auction{sep}auction.announce_sweep_failed error_type=RuntimeError"
        warn = f"WARNING{sep}trusted_router.routes.internal.auction{sep}auction.announce_sweep_retry error_type=AdminShutdown"
        interrupted = f"ERROR{sep}trusted_router.token_auction.overload{sep}auction_overload.announce_interrupted pauses=1 error_type=AdminShutdown"
        assert matches(flt, _svc_line(err, service=MAIN_SERVICE))
        assert not matches(flt, _svc_line(warn, service=MAIN_SERVICE))
        assert matches(flt, _svc_line(interrupted, service=MAIN_SERVICE))


def test_pool_fence_stopped_alert_matches_fence_stopped_call_alone() -> None:
    _check_ast_alert(
        "pool-fence-stopped.yaml", "TR Pool: the fence stopped the book",
        (("src/trusted_router/token_auction/fence.py", "auction_fence.stopped "),),
        (_job_line, _svc_line),
        (lambda s: _svc_line(s, service=MAIN_SERVICE), lambda s: _job_line(s, job="trusted-router-pool-schema")),
        min_calls=1,
    )


def test_pool_no_round_promql_query() -> None:
    policy = _policy("pool-no-round.yaml")
    assert policy["displayName"] == "TR Pool: no round completed" and policy["alertStrategy"] == PROMQL_STRATEGY
    assert len(policy["documentation"]["content"].splitlines()) <= 20
    cond = billing._promql(billing.DEPLOY / "gateway-alerts" / "pool-no-round.yaml")
    assert cond["duration"] == "60s" and cond["evaluationInterval"] == "60s"
    probe = billing.Promql({(POOL_COMPLETED, "6h"): 10, (POOL_COMPLETED, "5m"): None})
    assert probe.evaluate(cond["query"]) == 10.0 and probe.read == [(POOL_COMPLETED, SERIES, "6h"), (POOL_COMPLETED, SERIES, "5m")]
    for six_h, five_m, fires in ((None, None, False), (0, 0, False), (10, 5, False), (10, 1, False), (10, None, True), (10, 0, True), (1, None, True), (None, 1, False)):
        assert (billing.Promql({(POOL_COMPLETED, "6h"): six_h, (POOL_COMPLETED, "5m"): five_m}).evaluate(cond["query"]) is not None) is fires


def test_pool_ledger_failed_promql_query() -> None:
    policy = _policy("pool-ledger-failed.yaml")
    assert policy["displayName"] == "TR Pool: ledger instructions keep failing" and policy["alertStrategy"] == PROMQL_STRATEGY
    cond = billing._promql(billing.DEPLOY / "gateway-alerts" / "pool-ledger-failed.yaml")
    assert cond["duration"] == "0s" and cond["evaluationInterval"] == "60s"
    for value, fires in ((None, False), (0, False), (4, False), (5, True)):
        probe = billing.Promql({(POOL_LEDGER_FAILED, "10m"): value})
        assert (probe.evaluate(cond["query"]) is not None) is fires and probe.read == [(POOL_LEDGER_FAILED, SERIES, "10m")]


def test_billing_alerts_and_503_counters_ignore_internal_pool_routes() -> None:
    router = APIRouter()
    internal_auction.register(router)
    paths = [re.sub(r"\{[^}]+\}", "x", str(getattr(route, "path", ""))) for route in router.routes]
    assert len(paths) >= 8 and all(path.startswith("/internal/gateway/auction/") for path in paths)
    filters = billing._metric_filters()
    checked = (billing._alert_5xx_filter(), filters[billing.AUTHORIZE_503_COUNTER], filters[billing.SETTLE_503_COUNTER])
    for path in paths:
        for status in (500, 502, 503):
            assert not any(matches(flt, billing.request_log(status, path, service=MAIN_SERVICE)) for flt in checked), (status, path)
    assert matches(billing._alert_5xx_filter(), billing.request_log(500, "/internal/gateway/settle", service=MAIN_SERVICE))


def test_reliability_script_creates_pool_counters_and_orders_pool_policies_last(tmp_path: Path) -> None:
    status, calls = billing._run_reliability(tmp_path)
    assert status == 0, calls
    filters = billing._metric_filters()
    for name in (POOL_COMPLETED, POOL_LEDGER_FAILED):
        (create,) = [c for c in calls if f"logging metrics create {name} " in c]
        assert create.split("--log-filter=", 1)[1] == filters[name]
    applied = _applied_policies(calls)
    non_pool, pool = [p for p in applied if not p.startswith("pool-")], [p for p in applied if p.startswith("pool-")]
    assert len(pool) == 6 and applied == non_pool + pool
    for idx, (metric, pool_policy) in enumerate(((POOL_COMPLETED, "pool-no-round.yaml"), (POOL_LEDGER_FAILED, "pool-ledger-failed.yaml"))):
        ok_dir, fail_dir = tmp_path / f"ok-{idx}", tmp_path / f"fail-{idx}"
        ok_dir.mkdir()
        fail_dir.mkdir()
        ok_rc, ok_calls = billing._run_reliability(ok_dir, fail_metric=metric)
        assert ok_rc == 0 and [p for p in _applied_policies(ok_calls) if not p.startswith("pool-")] == non_pool
        rc, fail_calls = billing._run_reliability(fail_dir, fail_metric=metric, fail_policy=pool_policy)
        reached = _applied_policies(fail_calls)
        assert rc != 0 and [p for p in reached if not p.startswith("pool-")] == non_pool and pool_policy in reached


def test_token_auction_entry_points_name_their_loggers_literally() -> None:
    """Every runnable module under token_auction requests its logger by its literal dotted name."""
    pkg_dir = ROOT / "src/trusted_router/token_auction"
    entry_points: list[Path] = []
    for path in sorted(pkg_dir.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        if not _has_main_block(tree):
            continue
        entry_points.append(path)
        expected_name = ".".join(path.relative_to(ROOT / "src").with_suffix("").parts)
        arg = _module_logger_arg(tree)
        assert isinstance(arg, ast.Constant) and arg.value == expected_name, (path.name, ast.unparse(arg))
    assert {p.name for p in entry_points} >= {"fence_cli.py", "round_worker.py", "schema_cli.py", "tick_cli.py"}
