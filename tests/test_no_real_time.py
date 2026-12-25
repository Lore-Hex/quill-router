"""Tests may not judge anything by a few real seconds.

A busy CI runner stops a whole test process for 2 to 7 seconds, or gives it a
fraction of a processor. A test that sleeps and then looks, that gives a healthy
thread 5 seconds, or that checks how long something took, then fails on a pull
request that has nothing to do with it. Three things are counted:

* a sleep: time.sleep(x), asyncio.sleep(x) for x other than 0;
* a short limit: a literal timeout under a minute given to a wait, a join, a
  result, a child process... (a wait that is meant to run out counts too);
* a stopwatch: an assertion that compares a real duration with a number.

Use tests/patience.py instead: HANG as the limit, until() to look again. To show
that something takes time, or runs out of it, give the code a clock and move it.

ALLOWED holds what was there when this test was written, and may only shrink:
scripts/ci/stalls.py compares it with the base of a pull request.
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MINUTE = 60
WAITS = frozenset({
    "Barrier", "HTTPConnection", "acquire", "as_completed", "communicate", "connect", "create_connection",
    "exception", "get", "join", "put", "result", "run", "select", "settimeout", "timeout", "wait", "wait_for",
})
# Where the limit is, for the calls that take it without a name.
POSITIONS = {"wait": 0, "join": 0, "result": 0, "settimeout": 0, "timeout": 0, "wait_for": 1, "acquire": 1, "select": 3}
# These hand a function, and its limit, to somebody else who calls it.
HAND_OVER = frozenset({"to_thread", "submit", "partial", "run_in_executor", "run_sync"})
HOLDS = re.compile(r"^_?(?:release|resume|unblock|let_go)")
WAITER = re.compile(r"(?:^|_)wait(?:_|$)|^_\w*_timeout$")
LIMIT = re.compile(r"^timeout(?:_s|_seconds)?$")
WAITING = re.compile(r"\b(?:monotonic|perf_counter|select|wait|join|acquire|sleep|result)\(|\bget\([^)]*timeout")
CLOCK = re.compile(r"(?<![\w.])(?:time\.)?(?:monotonic|perf_counter|time\.time)\(\)")
DURATION = re.compile(r"\b(?:elapsed|took)\b|(?<![.\w])waited\b")

ALLOWED: dict[str, int] = {
    "tests/conformance/test_fastpath_faults_native.py": 1,
    "tests/conformance/test_shadow_health_publisher_contention.py": 3,
    "tests/conformance/test_shadow_observation_native.py": 2,
    "tests/conformance/test_shadow_v2_export_native.py": 1,
    "tests/fakes/frozen_package.py": 1,
    "tests/fakes/release_host.py": 3,
    "tests/shadow_observation_diagnostics.py": 3,
    "tests/shadow_observation_restart.py": 3,
    "tests/test_async_settle_drain.py": 1,
    "tests/test_async_settle_handler.py": 1,
    "tests/test_async_settle_memory.py": 1,
    "tests/test_async_settle_shadow_nonblocking_recovery.py": 4,
    "tests/test_async_settle_shadow_observation_owner_r6.py": 1,
    "tests/test_async_settle_shadow_observation_r11.py": 1,
    "tests/test_async_settle_shadow_owner_stall.py": 4,
    "tests/test_async_settle_shadow_release_accounting.py": 2,
    "tests/test_async_settle_shadow_runtime_stop.py": 3,
    "tests/test_async_settle_shadow_sdk_retry.py": 3,
    "tests/test_async_settle_shadow_startup_harness_round4.py": 4,
    "tests/test_async_settle_shadow_startup_harness_round6.py": 2,
    "tests/test_async_settle_shadow_v2_activation.py": 1,
    "tests/test_async_settle_shadow_v2_export_native.py": 2,
    "tests/test_async_settle_shadow_v2_pack_round5.py": 1,
    "tests/test_axiom_nonblocking.py": 1,
    "tests/test_clickhouse_worker_role.py": 1,
    "tests/test_console_event_loop_isolation.py": 1,
    "tests/test_coordinate_secondaries.py": 1,
    "tests/test_credit_row_sharding_increment2.py": 1,
    "tests/test_fake_spanner_concurrent_reads.py": 1,
    "tests/test_fleet_command_center.py": 1,
    "tests/test_gateway_event_loop_isolation.py": 1,
    "tests/test_guarded_debit_memory_lock.py": 1,
    "tests/test_job_exit.py": 2,
    "tests/test_lifecycle_clock.py": 1,
    "tests/test_loop_clock.py": 5,
    "tests/test_mcp.py": 2,
    "tests/test_oauth_and_console.py": 1,
    "tests/test_price_quarantine.py": 2,
    "tests/test_public_analytics_freshness.py": 1,
    "tests/test_receipt_key_backfill.py": 1,
    "tests/test_request_body_limit.py": 7,
    "tests/test_sealed_budget.py": 2,
    "tests/test_shadow_attachment_deadline.py": 2,
    "tests/test_shadow_health_cold_start_simulation.py": 6,
    "tests/test_shadow_observation_harness_r12.py": 4,
    "tests/test_shadow_owner_resources.py": 2,
    "tests/test_speculation_shadow.py": 2,
    "tests/test_storage_gcp_transport_watch.py": 2,
    "tests/test_synthetic_monitoring.py": 7,
    "tests/test_synthetic_throughput.py": 1,
    "tests/test_token_auction_book.py": 6,
    "tests/test_token_auction_overload.py": 5,
    "tests/test_token_auction_service.py": 2,
    "tests/test_token_auction_views.py": 1,
    "tests/test_token_exchange_not_found.py": 1,
    "tests/test_user_transfer_backends.py": 1,
    "tests/test_workspace_billing_gate.py": 1,
    "tests/test_workspace_billing_gate_storm_model.py": 5,
}


def _number(node: ast.AST | None) -> float | None:
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        return float(node.value)
    return None


def _is_true(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value is True


def _short_limit(call: ast.Call, name: str) -> bool:
    limit = next((keyword.value for keyword in call.keywords if keyword.arg and LIMIT.match(keyword.arg)), None)
    if limit is None and name in POSITIONS and len(call.args) > POSITIONS[name]:
        limit = call.args[POSITIONS[name]]
    # queue.get(True, 5), and not mapping.get(key, 5).
    if limit is None and name == "get" and len(call.args) == 2 and _is_true(call.args[0]):
        limit = call.args[1]
    if limit is None and name == "put" and len(call.args) == 3 and _is_true(call.args[1]):
        limit = call.args[2]
    # real_wait(5), _read_line_timeout(fd, 5), _wait_until(ready, timeout=2): a wait under another name.
    helper = name not in WAITS and WAITER.search(name) is not None
    limits = call.args if helper and limit is None else [limit]
    return (helper or name in WAITS) and any(0 < (_number(value) or 0) < MINUTE for value in limits)


def _short_defaults(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """def read_line(fd, timeout=5.0), which waits: a limit for all who name none."""
    named = function.args
    places = [*named.posonlyargs, *named.args]
    defaults = [*zip(places[len(places) - len(named.defaults):], named.defaults, strict=True),
                *zip(named.kwonlyargs, named.kw_defaults, strict=True)]
    return (any(LIMIT.match(place.arg) and 0 < (_number(default) or 0) < MINUTE for place, default in defaults)
            and WAITING.search(ast.unparse(function)) is not None)


def _handed_over(call: ast.Call) -> bool:
    """asyncio.to_thread(event.wait, 5) or (queue.get, timeout=5): the limit goes
    with the function."""
    if getattr(call.func, "attr", getattr(call.func, "id", "")) in HAND_OVER and any(
            keyword.arg == "timeout" and 0 < (_number(keyword.value) or 0) < MINUTE for keyword in call.keywords):
        return True
    return any(isinstance(function, ast.Attribute) and function.attr in POSITIONS
               and 0 < (_number(limit) or 0) < MINUTE
               for function, limit in zip(call.args, call.args[1:], strict=False))


def _is_hold(call: ast.Call) -> bool:
    """release.wait(HANG) gives up when those who wait for it do, and lets them through."""
    holder = getattr(call.func, "value", None)
    held = getattr(holder, "attr", getattr(holder, "id", ""))
    limits = [*call.args, *(keyword.value for keyword in call.keywords)]
    return HOLDS.match(held) is not None and any(isinstance(limit, ast.Name) and limit.id.startswith("HANG") for limit in limits)


def _stopwatch(node: ast.Assert) -> bool:
    for part in node.test.values if isinstance(node.test, ast.BoolOp) else [node.test]:
        if isinstance(part, ast.Compare) and any(_number(side) is not None for side in (part.left, *part.comparators)):
            text = ast.unparse(part)
            if DURATION.search(text) or (CLOCK.search(text) and " - " in text):
                return True
        # time.monotonic() < started + 5
        if isinstance(part, ast.Compare) and any(CLOCK.fullmatch(ast.unparse(side)) for side in (part.left, *part.comparators)):
            if any(isinstance(side, ast.BinOp) and isinstance(side.op, ast.Add) and 0 < (_number(side.right) or 0) < MINUTE
                   for side in (part.left, *part.comparators)):
                return True
    return False


def real_time(source: str) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Assert) and _stopwatch(node):
            found.append((node.lineno, "stopwatch"))
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and _short_defaults(node):
            found.append((node.lineno, "short limit"))
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, "attr", getattr(node.func, "id", ""))
        if name == "sleep" and ast.unparse(node.func) in {"time.sleep", "asyncio.sleep", "sleep"}:
            pause = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg == "delay"), None)
            if pause is not None and _number(pause) != 0:
                found.append((node.lineno, "sleep"))
        elif _short_limit(node, name) or _handed_over(node):
            found.append((node.lineno, "short limit"))
        elif name == "wait" and _is_hold(node):
            found.append((node.lineno, "hold with HOLD"))
    return sorted(found)


def _files() -> list[Path]:
    helpers = {"tests/patience.py", "tests/steady_clock.py", "tests/test_no_real_time.py"}
    return [path for path in sorted((ROOT / "tests").rglob("*.py")) if path.relative_to(ROOT).as_posix() not in helpers]


def test_no_test_gains_a_real_time_limit() -> None:
    found = {path.relative_to(ROOT).as_posix(): real_time(path.read_text(encoding="utf-8")) for path in _files()}
    counts = Counter({name: len(places) for name, places in found.items() if places})
    more = {name: found[name] for name, count in counts.items() if count > ALLOWED.get(name, 0)}
    assert not more, f"Real time in tests; see this file's docstring for what to do instead: {more}"
    fewer = {name: counts[name] for name, allowed in ALLOWED.items() if counts[name] < allowed}
    assert not fewer, f"Fewer than ALLOWED says. Lower it to these numbers (0: remove the line): {fewer}"


@pytest.mark.parametrize(("line", "kind"), [
    ("time.sleep(0.1)", "sleep"),
    ("await asyncio.sleep(pause)", "sleep"),
    ("assert done.wait(5)", "short limit"),
    ("assert done.wait(timeout=2.5)", "short limit"),
    ("assert lock.acquire(True, 5)", "short limit"),
    ("ready, _, _ = select.select([pipe], [], [], 5)", "short limit"),
    ("await asyncio.wait_for(task, 3)", "short limit"),
    ("await asyncio.to_thread(done.wait, 5)", "short limit"),
    ("await asyncio.to_thread(answers.get, timeout=30)", "short limit"),
    ("await asyncio.sleep(delay=0.1)", "sleep"),
    ("subprocess.run(command, timeout=30)", "short limit"),
    ("thread.join(10)", "short limit"),
    ("assert cache._wait_for_idle_reads(2)", "short limit"),
    ("return real_wait(5.0)", "short limit"),
    ("wait_until(ready, timeout=3)", "short limit"),
    ("_wait_until_blocked(observer, timeout_seconds=30.0)", "short limit"),
    ("_read_line_timeout(reader, 5.0)", "short limit"),
    ("def look(timeout=5.0): return time.monotonic() + timeout", "short limit"),
    ("def look(*, timeout_seconds: float = 5): done.wait(timeout_seconds)", "short limit"),
    ("def look(timeout=5.0): return queue.get(timeout=timeout)", "short limit"),
    ("assert time.monotonic() - started < 0.5", "stopwatch"),
    ("assert 0.1 <= elapsed < 2", "stopwatch"),
    ("assert waited < 2.5, waited", "stopwatch"),
    ("assert perf_counter() - started < 1", "stopwatch"),
    ("assert time.monotonic() < started + 5", "stopwatch"),
    ("item = answers.get(True, 5)", "short limit"),
    ("answers.put(item, timeout=2)", "short limit"),
    ("answers.put(item, True, 2)", "short limit"),
    ("assert release.wait(HANG)", "hold with HOLD"),
    ("self._resume.wait(timeout=HANG)", "hold with HOLD"),
])
def test_it_recognizes_real_time(line: str, kind: str) -> None:
    assert [what for _, what in real_time(f"async def f():\n    {line}\n")] == [kind]


@pytest.mark.parametrize("line", [
    "await asyncio.sleep(0)",
    "assert done.wait(HANG)",
    "ready, _, _ = select.select([pipe], [], [], 0)",
    "thread.join(timeout=HANG)",
    "until(done.is_set)",
    "assert clock.now - started == 5",
    "assert clock.monotonic() - started <= 0.5",
    "assert process.waited == 1",
    "assert cache._wait_for_idle_reads(HANG)",
    "assert not cache._wait_for_idle_reads(0)",
    "_wait_for_rows(2, timeout=HANG)",
    "real_wait(timeout)",
    "def look(timeout=HANG): return time.monotonic() + timeout",
    "def query(sql, timeout_seconds=20.0): seen.append(timeout_seconds)",
    "limit = request_timeout(endpoints, 20.0)",
    "assert ', '.join(names)",
    "assert time.monotonic() >= deadline",
    "assert time.monotonic() < started + HANG",
    "count = counts.get(key, 5)",
    "assert release.wait(HOLD)",
    "subprocess.run(command, timeout=600)",
])
def test_it_leaves_other_lines_alone(line: str) -> None:
    assert real_time(f"async def f():\n    {line}\n") == []
