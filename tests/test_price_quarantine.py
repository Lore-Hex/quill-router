"""Provider quarantine: one provider's bad data must not block every price update."""

from __future__ import annotations

import builtins
import contextlib
import errno
import io
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scripts.pricing import quarantine, refresh
from scripts.pricing.base import ProviderPricingResult
from tests.test_pricing_failure_isolation import refresh_run  # noqa: F401 -- shared fixture

NOW = datetime(2026, 11, 20, 21, 0, tzinfo=UTC)


def write_state(path: Path, entries: list[tuple[str, datetime]]) -> Path:
    quarantine.dump_state(path, [quarantine.Entry(slug, "fixture reason", until) for slug, until in entries])
    return path


# --- state -----------------------------------------------------------------

def test_state_round_trips_and_only_unexpired_entries_are_active(tmp_path: Path) -> None:
    path = write_state(tmp_path / "q.json", [
        ("expired", NOW - timedelta(minutes=1)),
        ("live", NOW + timedelta(hours=1)),
        ("live", NOW + timedelta(hours=5)),  # the later expiry wins
    ])
    entries = quarantine.load_state(path)
    assert len(entries) == 3
    # An expiry beyond one quarantine from now was not written by diagnose.
    forged = quarantine.Entry("forged", "r", NOW + timedelta(days=30))
    assert quarantine.active([forged], NOW) == []
    assert [(e.slug, e.until) for e in quarantine.active(entries, NOW)] == [("live", NOW + timedelta(hours=5))]


@pytest.mark.parametrize("body", [
    "", "{", "[]", '{"quarantined": [{"slug": "x"}]}', '{"quarantined": null}', '{"quarantined": 3}',
    '{"quarantined": [1, true, "x"]}', '{"quarantined": {"slug": "x"}}',
    '{"quarantined": [{"slug": "x", "reason": "r", "until": "2026-11-21T00:00:00"}]}',  # naive time
])
def test_unreadable_state_quarantines_nothing(tmp_path: Path, body: str) -> None:
    path = tmp_path / "q.json"
    path.write_text(body)
    assert quarantine.load_state(path) == []


def test_entries_record_the_tests_that_quarantined_them(tmp_path: Path) -> None:
    until = NOW + timedelta(hours=1)
    tested = quarantine.Entry("gmi", "r", until, ("tests/a.py::t", "tests/b.py::u[x y]"))
    untested = quarantine.Entry("old", "r", until)
    path = tmp_path / "q.json"
    quarantine.dump_state(path, [tested, untested])
    # An entry without tests is written exactly as before this field existed.
    assert json.loads(path.read_text())["quarantined"][1] == {"slug": "old", "reason": "r", "until": until.isoformat()}
    assert quarantine.load_state(path) == [tested, untested]


@pytest.mark.parametrize("tests", [
    "tests/a.py::t", ["tests/a.py::t", 3], ["tests/a.py::t", "--collect-only"], ["-x"], [None], {"t": 1},
])
def test_a_malformed_test_list_keeps_the_entry_without_tests(tmp_path: Path, tests: object) -> None:
    # Never re-checked against part of its tests (nor an option): held until it expires.
    until = NOW + timedelta(hours=1)
    path = tmp_path / "q.json"
    path.write_text(json.dumps({"quarantined": [
        {"slug": "gmi", "reason": "r", "until": until.isoformat(), "tests": tests}]}))
    assert quarantine.load_state(path) == [quarantine.Entry("gmi", "r", until)]


def test_quarantine_is_read_from_the_named_state_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TR_PRICE_QUARANTINE", raising=False)
    assert quarantine.quarantined_providers(NOW) == {}
    path = write_state(tmp_path / "q.json", [("gmi", NOW + timedelta(hours=1))])
    monkeypatch.setenv("TR_PRICE_QUARANTINE", str(path))
    assert quarantine.quarantined_providers(NOW) == {"gmi": "fixture reason"}
    assert quarantine.quarantined_providers(NOW + timedelta(hours=2)) == {}
    # Within a run, activity is judged at the time the workflow loaded it.
    monkeypatch.setenv("TR_PRICE_QUARANTINE_AT", NOW.isoformat())
    assert quarantine.quarantined_providers() == {"gmi": "fixture reason"}
    monkeypatch.setenv("TR_PRICE_QUARANTINE_AT", (NOW + timedelta(hours=2)).isoformat())
    assert quarantine.quarantined_providers() == {}


def test_a_lift_ends_the_entry_for_the_rest_of_the_run_and_only_that_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lifted = quarantine.Entry("gmi", "r", NOW + timedelta(hours=1), ("tests/x.py::t",))
    other = quarantine.Entry("nscale", "r", NOW + timedelta(hours=2))
    state = tmp_path / "q.json"
    quarantine.dump_state(state, [lifted, other])
    before = state.read_bytes()
    record = tmp_path / "lifted.json"
    monkeypatch.setenv("TR_PRICE_QUARANTINE", str(state))
    monkeypatch.delenv("TR_PRICE_QUARANTINE_LIFTED", raising=False)
    quarantine.lift([])  # nothing to record
    # No record named: the lift cannot be recorded, says so, and changes nothing.
    with pytest.raises(OSError, match="TR_PRICE_QUARANTINE_LIFTED"):
        quarantine.lift([lifted])
    assert quarantine.quarantined_providers(NOW) == {"gmi": "r", "nscale": "r"}
    monkeypatch.setenv("TR_PRICE_QUARANTINE_LIFTED", str(tmp_path / "missing" / "lifted.json"))
    with pytest.raises(OSError):
        quarantine.lift([lifted])
    assert quarantine.quarantined_providers(NOW) == {"gmi": "r", "nscale": "r"}
    monkeypatch.setenv("TR_PRICE_QUARANTINE_LIFTED", str(record))
    # Another entry for the same provider (a newer quarantine) is not this one.
    newer = quarantine.Entry("gmi", "r", NOW + timedelta(hours=3), ("tests/x.py::t",))
    quarantine.lift([newer])
    assert quarantine.quarantined_providers(NOW) == {"gmi": "r", "nscale": "r"}
    quarantine.lift([lifted])
    quarantine.lift([lifted])  # recorded once
    assert quarantine.load_state(record) == [newer, lifted]
    assert quarantine.quarantined_providers(NOW) == {"nscale": "r"}
    # The state itself is untouched: what the next run gets is the workflow's call.
    assert state.read_bytes() == before


class _CloseFailsAfterWriting:
    """A file whose first close() writes everything out, then fails, as a full
    disk or a lost network mount can at the last flush."""

    def __init__(self, handle: Any) -> None:
        self._handle = handle
        self._failed = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._handle, name)

    def __enter__(self) -> _CloseFailsAfterWriting:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._handle.close()
        if not self._failed:
            self._failed = True
            raise OSError(errno.ENOSPC, "No space left on device")


@contextlib.contextmanager
def writes_fail_on_close(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Every file opened for writing meanwhile fails at its close, once the
    data has reached it, whichever way it was opened."""
    real_open = io.open

    def opener(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        handle = real_open(file, mode, *args, **kwargs)
        return _CloseFailsAfterWriting(handle) if any(flag in mode for flag in "wax+") else handle

    with monkeypatch.context() as patch:
        patch.setattr(io, "open", opener)
        patch.setattr(builtins, "open", opener)
        yield


@pytest.mark.parametrize("earlier", [False, True])
def test_a_lift_whose_record_fails_late_leaves_the_record_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, earlier: bool,
) -> None:
    # The write fails only at its close, after every byte reached the file.
    # The caller is told the lift failed and keeps the provider held, so the
    # record must not name it: the later steps would take it as lifted.
    directory = tmp_path / "record"
    directory.mkdir()
    record = directory / "lifted.json"
    monkeypatch.setenv("TR_PRICE_QUARANTINE_LIFTED", str(record))
    first = quarantine.Entry("nscale", "r", NOW + timedelta(hours=2), ("tests/y.py::t",))
    if earlier:
        quarantine.lift([first])
    before = record.read_bytes() if earlier else None
    entry = quarantine.Entry("gmi", "r", NOW + timedelta(hours=1), ("tests/x.py::t",))
    with writes_fail_on_close(monkeypatch), pytest.raises(OSError, match="No space left"):
        quarantine.lift([entry])
    assert (record.read_bytes() if record.exists() else None) == before
    assert quarantine.load_state(record) == ([first] if earlier else [])
    assert sorted(path.name for path in directory.iterdir()) == (["lifted.json"] if earlier else [])


def test_prune_drops_lifted_entries_only_when_given_the_lift_record(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    lifted = quarantine.Entry("gmi", "r", now + timedelta(hours=1), ("tests/x.py::t",))
    other = quarantine.Entry("nscale", "r", now + timedelta(hours=2))
    state = tmp_path / "q.json"
    quarantine.dump_state(state, [lifted, other])
    record = tmp_path / "lifted.json"
    quarantine.dump_state(record, [lifted])
    assert quarantine.main(["prune", str(state), str(tmp_path / "kept.json")]) == 0
    assert quarantine.load_state(tmp_path / "kept.json") == [lifted, other]
    assert quarantine.main(["prune", str(state), str(tmp_path / "out.json"), "--lifted", str(record)]) == 0
    assert quarantine.load_state(tmp_path / "out.json") == [other]
    # A missing record lifts nothing.
    assert quarantine.main(["prune", str(state), str(tmp_path / "same.json"), "--lifted", str(tmp_path / "none")]) == 0
    assert quarantine.load_state(tmp_path / "same.json") == [lifted, other]


# --- culprit search ---------------------------------------------------------

def oracle(*culprits: str, flaky: bool = False):
    calls: list[frozenset[str]] = []

    def fails(held: frozenset[str]) -> bool:
        calls.append(held)
        if flaky:
            return False
        return not set(culprits) <= held

    return fails, calls


UNITS = [f"p{i:02d}" for i in range(40)]


@pytest.mark.parametrize("culprits", [("p00",), ("p17",), ("p39",), ("p03", "p31"), ("p05", "p06", "p07")])
def test_search_finds_exactly_the_providers_that_break_the_tests(culprits: tuple[str, ...]) -> None:
    fails, calls = oracle(*culprits)
    result = quarantine.find_culprits(UNITS, fails)
    assert result.status == "culprits"
    assert result.culprits == sorted(culprits)
    assert len(calls) == result.probes <= quarantine.MAX_PROBES
    # Every probe is distinct: results are cached, never re-run.
    assert len(set(calls)) == len(calls)


def test_a_failure_that_does_not_reproduce_quarantines_nothing() -> None:
    fails, calls = oracle(flaky=True)
    assert quarantine.find_culprits(UNITS, fails).status == "not_reproduced"
    assert calls == [frozenset()]


def test_a_failure_no_provider_explains_quarantines_nothing() -> None:
    # Restoring every changed provider still fails: code, OpenRouter's feed or
    # the environment, never one provider's data.
    result = quarantine.find_culprits(UNITS, lambda _held: True)
    assert result.status == "not_provider_data"
    assert result.culprits == []
    assert quarantine.find_culprits([], lambda _held: True).status == "not_provider_data"


def test_too_many_culprits_is_a_systemic_failure_not_a_quarantine() -> None:
    fails, _ = oracle("p01", "p02", "p03", "p04")
    result = quarantine.find_culprits(UNITS, fails, max_culprits=3)
    assert result.status == "too_many"


def test_the_probe_budget_bounds_the_search() -> None:
    fails, calls = oracle("p01", "p20", "p38")
    result = quarantine.find_culprits(UNITS, fails, max_probes=5, max_culprits=10)
    assert result.status == "budget"
    assert len(calls) == 5


# --- failure records --------------------------------------------------------

def test_failed_tests_union_every_shard_record(tmp_path: Path) -> None:
    for shard, failed, errors in (("1", ["tests/d.py::t@p3-dormancy", "tests/e.py::t[a@b]"], []),
                                  ("3", ["tests/a.py::t[x y]"], []),
                                  ("heavy-1", ["tests/b.py::t"], ["tests/c.py"])):
        (tmp_path / f"test-failures-{shard}").mkdir()
        (tmp_path / f"test-failures-{shard}" / "failures.json").write_text(
            json.dumps({"failed": failed, "collection_errors": errors}))
    (tmp_path / "broken").mkdir()
    (tmp_path / "broken" / "failures.json").write_text("{")
    # xdist group suffixes are dropped so a serial pytest finds the test.
    assert quarantine.failed_tests(tmp_path) == (
        ["tests/a.py::t[x y]", "tests/b.py::t", "tests/d.py::t", "tests/e.py::t[a@b]"], ["tests/c.py"])


# Lines as `gh run view --log-failed` prints them: job, step, timestamp, text.
_CI_LOG = "\n".join([
    "test (1)\tUNKNOWN STEP\t\ufeff2026-12-04T15:52:48.2534422Z ============ short test summary info ============",
    "test (1)\tUNKNOWN STEP\t2026-12-04T15:52:48.2534422Z FAILED tests/test_maple_admission.py::test_origin"
    "[amazon/ergo-ergo-confidential-us-central1-True] - fastapi.exceptions.HTTPException: 400: {'error': 1}",
    "test-heavy (3)\tRun tests\t2026-12-04T15:48:55.9999824Z FAILED tests/a.py::t[x y]@p3-dormancy - AssertionError",
    "test (2)\tRun tests\t2026-12-04T15:48:55.1000000Z ERROR tests/c.py - ImportError: boom",
    "test (2)\tRun tests\t2026-12-04T15:48:55.1000000Z ERROR tests/conformance - conftest failed",
    "test (2)\tRun tests\t2026-12-04T15:48:55.1000000Z ERROR tests/d.py::t - fixture 'x' not found",
    # pytest cuts this ID at its " - "; half an ID would fail every probe.
    "test (5)\tRun tests\t2026-12-04T15:48:55.1000000Z FAILED tests/g.py::t[Cache Write - 5min-Unknown] - boom",
    # Another job's environment is not what the diagnosis reproduces.
    "test-post-cutover (2)\tRun tests\t2026-12-04T15:48:55.1000000Z FAILED tests/h.py::t - AssertionError",
    "test (4)\tRun tests\t2026-12-04T15:48:55.1000000Z FAILED to fetch the provider page",
    "test (4)\tRun tests\t2026-12-04T15:48:55.1000000Z E       assert 'FAILED tests/e.py::t' in output",
    "FAILED tests/f.py::t",
])


def test_failures_from_log_reads_pytest_summary_lines() -> None:
    # The fallback when a shard's record cannot be downloaded: what pytest
    # printed in a test shard, never prose that merely mentions FAILED.
    assert quarantine.failures_from_log(_CI_LOG) == {
        "source": "ci-log",
        "failed": [
            "tests/a.py::t[x y]@p3-dormancy", "tests/d.py::t", "tests/f.py::t",
            "tests/test_maple_admission.py::test_origin[amazon/ergo-ergo-confidential-us-central1-True]",
        ],
        "collection_errors": ["tests/c.py", "tests/conformance"],
    }


def test_the_log_fallback_names_the_jobs_ci_yml_runs() -> None:
    # failures_from_log keeps only "test (N)" and "test-heavy (N)" lines: the
    # display names GitHub gives ci.yml's sharded jobs (job id plus the shard
    # value, no explicit name). A rename would silently empty the fallback.
    import yaml

    ci = yaml.safe_load((Path(__file__).resolve().parents[1] / ".github/workflows/ci.yml").read_text())
    for job in ("test", "test-heavy"):
        assert "name" not in ci["jobs"][job]
        assert list(ci["jobs"][job]["strategy"]["matrix"]) == ["shard"]
        assert quarantine._SHARD_JOB.match(f"{job} (3)")
    assert not quarantine._SHARD_JOB.match("test-post-cutover (3)")


def test_a_failed_shard_whose_record_did_not_arrive_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    for name, failed in {"test-failures-1": ["tests/a.py::t"], "live-failures-2": ["tests/b.py::t"],
                         "test-failures-3": [], "test-failures-heavy-3": ["tests/c.py::t"]}.items():
        (tmp_path / "attempt-1" / name).mkdir(parents=True)
        (tmp_path / "attempt-1" / name / "failures.json").write_text(
            json.dumps({"failed": failed, "collection_errors": []}))
    jobs = ["test (1)", "test (2)", "test (3)", "test-heavy (1)", "test-heavy (3)", "live-catalog (1)",
            "live-catalog (2)", "live-catalog (3)", "lint", "CI", "test-post-cutover (3)"]
    monkeypatch.setattr("sys.stdin", io.StringIO("\n".join(jobs) + "\n"))
    assert quarantine.main(["shards-without-record", str(tmp_path)]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "test (2)", "test (3)", "test-heavy (1)", "live-catalog (1)", "live-catalog (3)"]
    # On a data-only commit live-catalog runs as "test (N)".
    monkeypatch.setattr("sys.stdin", io.StringIO("test (2)\ntest (3)\n"))
    assert quarantine.main(["shards-without-record", str(tmp_path)]) == 0
    assert capsys.readouterr().out.splitlines() == ["test (3)"]


def test_log_record_and_shard_records_union_without_duplicates(tmp_path: Path) -> None:
    # On 2026-12-04 the artifact store refused some shards' records (HTTP 503,
    # egress over the account limit): the log record fills the gap.
    (tmp_path / "attempt-1" / "test-failures-1").mkdir(parents=True)
    (tmp_path / "attempt-1" / "test-failures-1" / "failures.json").write_text(
        json.dumps({"failed": ["tests/d.py::t@p1-x"], "collection_errors": []}))
    (tmp_path / "from-logs").mkdir()
    (tmp_path / "from-logs" / "failures.json").write_text(json.dumps(quarantine.failures_from_log(_CI_LOG)))
    assert quarantine.failed_tests(tmp_path) == (
        ["tests/a.py::t[x y]", "tests/d.py::t", "tests/f.py::t",
         "tests/test_maple_admission.py::test_origin[amazon/ergo-ergo-confidential-us-central1-True]"],
        ["tests/c.py", "tests/conformance"])


def test_failures_from_log_command_writes_the_record(tmp_path: Path) -> None:
    log = tmp_path / "ci.log"
    log.write_text(_CI_LOG, encoding="utf-8")
    out = tmp_path / "from-logs" / "failures.json"
    assert quarantine.main(["failures-from-log", str(log), str(out)]) == 0
    assert json.loads(out.read_text()) == quarantine.failures_from_log(_CI_LOG)


def spike_record(directory: Path, *slugs: str) -> Path:
    """A spike-hold record (quarantine.record_spike_holds) naming SLUGS."""
    path = directory / "spike-holds.json"
    path.write_text(json.dumps({"spike_holds": list(slugs)}))
    return path


def test_collection_errors_quarantine_nothing(tmp_path: Path) -> None:
    (tmp_path / "f").mkdir()
    (tmp_path / "f" / "failures.json").write_text(json.dumps({"failed": [], "collection_errors": ["tests/x.py"]}))
    out = tmp_path / "out.json"
    code = quarantine.main(["diagnose", "--baseline", str(tmp_path), "--failures", str(tmp_path / "f"),
                            "--state", str(tmp_path / "none.json"), "--out", str(out), "--ci-run", "1",
                            "--spike-holds", str(spike_record(tmp_path))])
    assert code == 3
    assert not out.exists()


# --- the refresh honours a quarantine ---------------------------------------

def test_a_quarantined_provider_keeps_its_committed_state_while_the_rest_refresh(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    state = write_state(tmp_path / "quarantine.json", [
        ("good_c", datetime.now(UTC) + timedelta(hours=1)),
        ("good_b", datetime.now(UTC) - timedelta(hours=1)),  # expired: refreshed again
        ("not_a_refreshed_provider", datetime.now(UTC) + timedelta(hours=1)),
    ])
    monkeypatch.setenv("TR_PRICE_QUARANTINE", str(state))
    # A quarantine counts toward the majority-failure rule like any failure;
    # keep this fixture's other failures below it.
    refresh_run["fetch_failures"].discard("bad_b")
    assert refresh.main([]) == 0

    root = refresh_run["root"]
    before = refresh_run["before"]
    assert (root / "provider_models/good_c.json").read_bytes() == before[Path("provider_models/good_c.json")]
    assert (root / "parsers/good_c.py").read_bytes() == before[Path("parsers/good_c.py")]
    # Only a stale recovery from its committed manifest may stand in for it.
    kept = refresh_run["results"].get("good_c")
    assert kept is None or kept.source.startswith("stale_")
    for slug in ("good_a", "good_b", "good_d"):
        assert json.loads((root / f"provider_models/{slug}.json").read_text())["generated_at"] == "fresh"
    models = {row["id"] for row in json.loads(refresh.SNAPSHOT_PATH.read_text())["models"]}
    # good_c had no committed row: it stays absent, never priced from the
    # quarantined fresh data.
    assert "acme/good_c" not in models
    assert {"acme/good_b", "acme/good_d"} <= models
    out = capsys.readouterr().out
    assert refresh.HELD_FOR_REVIEW_HEADING in out
    assert "  good_c:\n    refresh failed: quarantined: fixture reason" in out
    assert "good_b:\n    refresh failed: quarantined" not in out


# --- diagnosis on a repository tree ------------------------------------------

def published_baseline(run: dict[str, Any], tmp_path: Path) -> Path:
    """The published files the refresh fixture's run replaced, as the
    diagnosis's --baseline."""
    baseline = tmp_path / "baseline"
    for relative, data in run["before"].items():
        target = baseline / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return baseline


def good_c_is_fresh() -> bool:
    raw = json.loads((refresh.PROVIDER_MANIFEST_DIR / "good_c.json").read_text())
    return raw.get("generated_at") == "fresh"


def snapshot_now_ids() -> set[str]:
    """The models in the snapshot as the tree holds it now."""
    return {row["id"] for row in json.loads(refresh.SNAPSHOT_PATH.read_text())["models"]}


def test_diagnosis_names_the_provider_and_leaves_the_tree_as_it_found_it(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path,
) -> None:
    root = refresh_run["root"]
    baseline = published_baseline(refresh_run, tmp_path)
    assert refresh.main([]) == 0  # good_* refreshed; bad_* held
    after = {p.relative_to(root): p.read_bytes() for p in root.rglob("*")
             if p.is_file() and baseline not in p.parents}

    def good_c_fresh_breaks_a_test(tests: list[str], _timeout: float = 0) -> quarantine.ProbeRun:
        return completed(1, dict.fromkeys(tests, "failed")) if good_c_is_fresh() else passed(tests)

    assert quarantine.changed_providers(baseline) == ["good_a", "good_b", "good_c", "good_d"]
    result = quarantine.diagnose(baseline, ["tests/x.py::t"], run=good_c_fresh_breaks_a_test, spike=False)
    assert (result.status, result.culprits) == ("culprits", ["good_c"])
    assert {p.relative_to(root): p.read_bytes() for p in root.rglob("*")
            if p.is_file() and baseline not in p.parents} == after
    shutil.rmtree(baseline)


def test_a_diagnosis_restores_a_provider_with_the_routes_its_quarantine_keeps(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path,
) -> None:
    # good_c's committed manifest marks a published route routable: false.
    # Its fresh data breaks a test, and drops that route, which a test needs.
    # The recompute that holds a quarantined good_c keeps the route (with no
    # price spike, as here), so the diagnosis restores good_c the same way
    # and names it. Restored by other rules (the route always dropped), no
    # restoration passed and nothing was quarantined.
    disable_a_published_route(refresh_run, "good_c")
    baseline = published_baseline(refresh_run, tmp_path)
    assert refresh.main([]) == 0
    assert "acme/good_c-dark" not in snapshot_now_ids()

    def run(tests: list[str], _timeout: float = 0) -> quarantine.ProbeRun:
        broken = good_c_is_fresh() or "acme/good_c-dark" not in snapshot_now_ids()
        return completed(1, dict.fromkeys(tests, "failed")) if broken else passed(tests)

    result = quarantine.diagnose(baseline, ["tests/x.py::t"], run=run, spike=False)
    assert (result.status, result.culprits) == ("culprits", ["good_c"])
    shutil.rmtree(baseline)


def needs_the_dark_route(slug: str) -> Any:
    """A probe whose test needs SLUG's published route acme/SLUG-dark."""
    def run(tests: list[str], _timeout: float = 0) -> quarantine.ProbeRun:
        missing = f"acme/{slug}-dark" not in snapshot_now_ids()
        return completed(1, dict.fromkeys(tests, "failed")) if missing else passed(tests)
    return run


def write_failures(directory: Path, *tests: str) -> Path:
    (directory / "f").mkdir()
    (directory / "f" / "failures.json").write_text(json.dumps({"failed": list(tests), "collection_errors": []}))
    return directory / "f"


def test_a_diagnosis_restores_providers_by_the_hold_rule_of_the_run_it_diagnoses(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    # good_b's fresh price spikes, so this run holds a spike, and its holds
    # drop the published routes already disabled at runtime: bad_a, whose
    # fetch failed, loses acme/bad_a-dark, which a test needs. No provider's
    # fresh data is at fault; the snapshot fails by its run's own hold rule.
    # The run records its spike holds, and the diagnosis restores providers
    # by that rule: bad_a restored still lacks the route, and nothing is
    # quarantined. Restored with no spike, bad_a got the route back and was
    # quarantined for a failure its data had no part in.
    disable_a_published_route(refresh_run, "bad_a")
    baseline = published_baseline(refresh_run, tmp_path)
    monkeypatch.setattr(refresh, "_spiking_results", spike_on("good_b"))
    record = tmp_path / "spike-holds.json"
    monkeypatch.setenv("TR_PRICE_SPIKE_HOLDS", str(record))
    assert refresh.main([]) == 0
    assert quarantine.spike_holds(record) == ["good_b"]
    assert "acme/bad_a-dark" not in snapshot_now_ids()
    assert "bad_a" in quarantine.changed_providers(baseline)
    tree = tree_bytes(refresh_run["root"])
    runs = offline_pytest(monkeypatch, needs_the_dark_route("bad_a"))
    capsys.readouterr()

    out = tmp_path / "out.json"
    assert quarantine.main(["diagnose", "--baseline", str(baseline), "--failures",
                            str(write_failures(tmp_path, "tests/x.py::t")), "--state", str(tmp_path / "in.json"),
                            "--out", str(out), "--ci-run", "1", "--spike-holds", str(record)]) == 3
    assert not out.exists()
    printed = capsys.readouterr().out
    assert "The refresh held price spikes (good_b)" in printed
    assert "Diagnosis: not_provider_data after 2 probe(s)" in printed
    assert len(runs) == 2 and tree_bytes(refresh_run["root"]) == tree
    # The scenario turns on the rule: by the one the run did not use, the
    # same probes blame bad_a.
    result = quarantine.diagnose(baseline, ["tests/x.py::t"], run=needs_the_dark_route("bad_a"), spike=False)
    assert (result.status, result.culprits) == ("culprits", ["bad_a"])
    shutil.rmtree(baseline)


@pytest.mark.parametrize("holds", [(), ("good_b",)])
def test_diagnose_cli_diagnoses_by_the_refreshs_recorded_hold_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, holds: tuple[str, ...],
) -> None:
    seen: list[bool] = []

    def diagnose(_baseline: Path, tests: list[str], *, spike: bool) -> quarantine.Diagnosis:
        seen.append(spike)
        return quarantine.Diagnosis("not_provider_data")

    monkeypatch.setattr(quarantine, "diagnose", diagnose)
    assert quarantine.main(["diagnose", "--baseline", str(tmp_path), "--failures",
                            str(write_failures(tmp_path, "tests/x.py::t")), "--state", str(tmp_path / "in.json"),
                            "--out", str(tmp_path / "out.json"), "--ci-run", "1",
                            "--spike-holds", str(spike_record(tmp_path, *holds))]) == 3
    assert seen == [bool(holds)]


@pytest.mark.parametrize("record", [None, "", "not json", "[]", '{"spike_holds": "good_b"}',
                                    '{"spike_holds": [1]}', '{"held": []}'],
                         ids=["missing", "empty", "not-json", "a-list", "a-string", "not-slugs", "no-key"])
def test_diagnose_cli_quarantines_nothing_without_the_refreshs_spike_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], record: str | None,
) -> None:
    # Without the record the run's hold rule is unknown: no probe could
    # restore a provider as the run held it, so none runs.
    ran: list[bool] = []

    def diagnose(_baseline: Path, tests: list[str], *, spike: bool) -> quarantine.Diagnosis:
        ran.append(spike)
        return quarantine.Diagnosis("culprits", ["gmi"])

    monkeypatch.setattr(quarantine, "diagnose", diagnose)
    path = tmp_path / "spike-holds.json"
    if record is not None:
        path.write_text(record)
    out = tmp_path / "out.json"
    assert quarantine.main(["diagnose", "--baseline", str(tmp_path), "--failures",
                            str(write_failures(tmp_path, "tests/x.py::t")), "--state", str(tmp_path / "in.json"),
                            "--out", str(out), "--ci-run", "1", "--spike-holds", str(path)]) == 3
    assert ran == [] and not out.exists()
    assert "cannot be read" in capsys.readouterr().out


@pytest.mark.parametrize("spiking", [None, "good_b"])
def test_the_refresh_records_the_providers_it_holds_for_a_price_spike(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spiking: str | None,
) -> None:
    if spiking is not None:
        monkeypatch.setattr(refresh, "_spiking_results", spike_on(spiking))
    record = tmp_path / "spike-holds.json"
    record.write_text('{"spike_holds": ["stale"]}')  # replaced whole
    monkeypatch.setenv("TR_PRICE_SPIKE_HOLDS", str(record))
    assert refresh.main([]) == 0
    assert quarantine.spike_holds(record) == ([spiking] if spiking else [])


def test_a_refresh_that_cannot_record_its_spike_holds_leaves_no_record(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The diagnosis then quarantines nothing (above); the refresh itself
    # goes on.
    record = tmp_path / "spike-holds.json"
    record.write_text('{"spike_holds": []}')
    monkeypatch.setenv("TR_PRICE_SPIKE_HOLDS", str(record))
    monkeypatch.setattr(quarantine, "_replace_file", lambda *_args: (_ for _ in ()).throw(OSError("disk full")))
    assert refresh.main([]) == 0
    assert not record.exists()


def test_a_summary_only_refresh_records_no_spike_holds(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = tmp_path / "spike-holds.json"
    monkeypatch.setenv("TR_PRICE_SPIKE_HOLDS", str(record))
    assert refresh.main(["--summary-only"]) == 0
    assert not record.exists()


def test_a_flake_that_failed_ci_and_the_reproduction_then_passes_quarantines_nothing(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path,
) -> None:
    # The flake fails CI attempt 1 and the offline reproduction, which then
    # skips the rerun; from there on it passes. The diagnosis measures its own
    # first probe, finds nothing failing, and quarantines nothing (the
    # reproduction's verdict, reused, made the alphabetically first provider
    # the culprit).
    baseline = published_baseline(refresh_run, tmp_path)
    assert refresh.main([]) == 0
    runs: list[list[str]] = []

    def flaky(tests: list[str], _timeout: float = 0) -> quarantine.ProbeRun:
        runs.append(tests)
        return FAILED_AGAIN if len(runs) == 1 else PASSED_AGAIN

    assert quarantine.reproduce("o/r", "77", "abc", fetch_log=lambda *_: FAILED_LOG, tree_is=lambda _sha: True,
                                run=flaky, published_tree=lambda _sha: contextlib.nullcontext()) == quarantine.REPRODUCED
    result = quarantine.diagnose(baseline, ["tests/a.py::t"], run=flaky, spike=False)
    assert (result.status, result.culprits, result.probes) == ("not_reproduced", [], 1)
    shutil.rmtree(baseline)


def test_diagnose_cli_records_the_culprits_for_the_next_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "f").mkdir()
    (tmp_path / "f" / "failures.json").write_text(json.dumps({"failed": ["tests/x.py::t"], "collection_errors": []}))
    previous = write_state(tmp_path / "in.json", [("older", datetime.now(UTC) + timedelta(hours=2))])
    monkeypatch.setattr(quarantine, "diagnose",
                        lambda _baseline, tests, *, spike: quarantine.Diagnosis("culprits", ["gmi"], 7))
    out = tmp_path / "out.json"
    assert quarantine.main(["diagnose", "--baseline", str(tmp_path), "--failures", str(tmp_path / "f"),
                            "--state", str(previous), "--out", str(out), "--ci-run", "44811033112",
                            "--spike-holds", str(spike_record(tmp_path))]) == 0
    entries = quarantine.load_state(out)
    assert [e.slug for e in entries] == ["gmi", "older"]
    gmi = entries[0]
    assert "snapshot CI run 44811033112" in gmi.reason and "tests/x.py::t" in gmi.reason
    # The failed tests, which a later refresh re-runs on its fresh data.
    assert gmi.tests == ("tests/x.py::t",)
    hours = (gmi.until - datetime.now(UTC)).total_seconds() / 3600
    assert quarantine.QUARANTINE_HOURS - 0.1 < hours <= quarantine.QUARANTINE_HOURS
    assert "::error title=Provider quarantined from price refresh::gmi" in capsys.readouterr().out


@pytest.mark.parametrize("status", ["not_reproduced", "not_provider_data", "ambiguous", "too_many", "budget", "no_tests"])
def test_diagnose_cli_writes_no_state_without_a_clean_attribution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str,
) -> None:
    (tmp_path / "f").mkdir()
    (tmp_path / "f" / "failures.json").write_text(json.dumps({"failed": ["tests/x.py::t"], "collection_errors": []}))
    monkeypatch.setattr(quarantine, "diagnose",
                        lambda _baseline, tests, *, spike: quarantine.Diagnosis(status, ["x"]))
    out = tmp_path / "out.json"
    assert quarantine.main(["diagnose", "--baseline", str(tmp_path), "--failures", str(tmp_path / "f"),
                            "--state", str(tmp_path / "in.json"), "--out", str(out), "--ci-run", "1",
                            "--spike-holds", str(spike_record(tmp_path))]) == 3
    assert not out.exists()


def test_probes_run_without_the_refresh_jobs_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake_run_group(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.update(kwargs, command=command)
        # The probe's pytest writes its junit report where it was told to.
        report = next(arg.removeprefix("--junitxml=") for arg in command if arg.startswith("--junitxml="))
        Path(report).write_text('<testsuites><testsuite><testcase classname="tests.x" name="t">'
                                '<failure message="boom"/></testcase></testsuite></testsuites>')
        # A test can print anything; the report, not the output, is read.
        return subprocess.CompletedProcess(command, 1, "PASSED tests/x.py::t\n", "")

    monkeypatch.setenv("TOGETHER_API_KEY", "secret-value")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(quarantine, "_run_group", fake_run_group)
    assert quarantine._pytest(["tests/x.py::t"]) == quarantine.ProbeRun(1, {"tests/x.py::t": "failed"})
    assert quarantine.tests_fail(["tests/x.py::t"]) is True
    assert "TOGETHER_API_KEY" not in seen["env"] and "GITHUB_ACTIONS" not in seen["env"]
    assert seen["env"]["TR_STORAGE_BACKEND"] == "memory"
    # Not the job's home: its gcloud login and credential files stay out of reach.
    assert seen["env"]["HOME"] != os.environ.get("HOME")
    assert seen["env"]["CLOUDSDK_CONFIG"].startswith(seen["env"]["HOME"])
    assert seen["command"][-2:] == ["--", "tests/x.py::t"]
    assert quarantine.PROBE_MARKERS in seen["command"]
    # Outcomes from the run's own junit report, with no configured prefix.
    assert "--junit-prefix=" in seen["command"] and seen["timeout"] == quarantine.PROBE_TIMEOUT_SECONDS
    assert not Path(seen["env"]["HOME"]).exists()  # the report went with the probe's home


def test_prune_and_active_cli_keep_only_unexpired_entries(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    now = datetime.now(UTC)
    state = write_state(tmp_path / "in.json", [("gone", now - timedelta(hours=1)), ("kept", now + timedelta(hours=1))])
    assert quarantine.main(["active", str(state)]) == 0
    out = capsys.readouterr().out
    assert out.startswith("kept: fixture reason (until ") and "gone" not in out
    assert quarantine.main(["prune", str(state), str(tmp_path / "out.json")]) == 0
    assert [e.slug for e in quarantine.load_state(tmp_path / "out.json")] == ["kept"]
    # A missing state saves an empty one, so the chain of artifacts continues.
    assert quarantine.main(["prune", str(tmp_path / "missing.json"), str(tmp_path / "empty.json")]) == 0
    assert json.loads((tmp_path / "empty.json").read_text()) == {"quarantined": []}


# --- reproducing a snapshot CI failure before rerunning it --------------------

def completed(returncode: int, outcomes: dict[str, str] | None = None) -> quarantine.ProbeRun:
    """A probe's answer: pytest's exit status and its junit outcomes."""
    return quarantine.ProbeRun(returncode, dict(outcomes or {}))


def passed(tests: list[str]) -> quarantine.ProbeRun:
    """The answer when every one of TESTS passed."""
    return completed(0, dict.fromkeys(tests, "passed"))


FAILED_AGAIN = completed(1, {"tests/a.py::t": "failed"})
PASSED_AGAIN = passed(["tests/a.py::t"])


def ran(returncode: int, stdout: str = "") -> subprocess.CompletedProcess[str]:
    """A finished gh or git command."""
    return subprocess.CompletedProcess([], returncode, stdout, "")


@pytest.mark.parametrize("result, verdict", [
    (FAILED_AGAIN, True),
    (completed(0, {"tests/a.py::t": "passed"}), False),
    (None, None),  # timed out
    (completed(1, {"tests/other.py::t": "failed"}), None),  # not one of these tests
    (completed(1, {"tests/a.py::t": "error"}), None),  # this machine's setup
    (completed(1), None),  # exit 1 with no outcome for it (uv itself, say)
    (completed(2, {"tests/a.py::t": "failed"}), None),  # interrupted: a collection error
    (completed(4), None),  # usage error: the node ID no longer exists
    (completed(5), None),  # no test collected
])
def test_only_a_reported_failure_of_these_tests_counts_as_failing_again(
    result: quarantine.ProbeRun | None, verdict: bool | None,
) -> None:
    assert quarantine.tests_fail(["tests/a.py::t"], lambda _tests, _timeout: result) is verdict


BOTH = ["tests/a.py::t", "tests/b.py::u[x y]"]


@pytest.mark.parametrize("result, passes", [
    (passed(BOTH), True),
    (completed(0, {"tests/a.py::t": "passed", "tests/b.py::u[x y]": "skipped"}), False),  # an xfail too
    (completed(0, {"tests/a.py::t": "passed"}), False),  # one never ran (deselected, gone)
    (completed(0), False),  # nothing says which
    (completed(5), False),
    (completed(1, {"tests/a.py::t": "passed", "tests/b.py::u[x y]": "failed"}), False),
    (completed(1, dict.fromkeys(BOTH, "passed")), False),  # yet pytest failed
    (None, False),  # timed out
])
def test_only_every_test_run_and_passed_is_a_pass(result: quarantine.ProbeRun | None, passes: bool) -> None:
    assert quarantine.tests_pass(BOTH, run=lambda _tests, _timeout: result) is passes
    assert quarantine.tests_pass([], run=lambda _tests, _timeout: completed(0)) is False


TWO = ["tests/a.py::t", "tests/b.py::u"]


# What a probe can answer that is neither a reported failure nor a pass.
NEITHER = {
    "exit-0-no-report": completed(0),  # the report missing, refused or naming neither test
    "a-skip": completed(0, {"tests/a.py::t": "passed", "tests/b.py::u": "skipped"}),
    "one-never-ran": completed(0, {"tests/a.py::t": "passed"}),
    "an-error": completed(1, {"tests/a.py::t": "error", "tests/b.py::u": "passed"}),  # setup, offline
    "none-collected": completed(5),
    "timed-out": None,
}


@pytest.mark.parametrize("restored, status", [
    (passed(TWO), "culprits"),
    (completed(1, dict.fromkeys(TWO, "failed")), "not_provider_data"),
    *((answer, "ambiguous") for answer in NEITHER.values()),
], ids=["passed", "still-failed", *NEITHER])
def test_only_an_unambiguous_pass_makes_a_restoration_name_a_culprit(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path, restored: quarantine.ProbeRun | None, status: str,
) -> None:
    # The tests fail on the snapshot as published. Restoring good_c answers
    # RESTORED: only a report of every one of the tests run and passed makes
    # good_c the culprit. A restoration that makes a failing test skip, or
    # whose report names nothing, attributes nothing (an exit 0 alone did):
    # the diagnosis ends as ambiguous.
    baseline = published_baseline(refresh_run, tmp_path)
    assert refresh.main([]) == 0

    def run(tests: list[str], _timeout: float = 0) -> quarantine.ProbeRun | None:
        return completed(1, dict.fromkeys(tests, "failed")) if good_c_is_fresh() else restored

    result = quarantine.diagnose(baseline, TWO, run=run, spike=False)
    assert (result.status, result.culprits) == (status, ["good_c"] if status == "culprits" else [])
    shutil.rmtree(baseline)


@pytest.mark.parametrize("published, status", [
    (completed(1, {"tests/a.py::t": "failed", "tests/b.py::u": "passed"}), "culprits"),
    (passed(TWO), "not_reproduced"),
    (completed(0, {"tests/a.py::t": "skipped", "tests/b.py::u": "passed"}), "ambiguous"),
    (completed(1, {"tests/a.py::t": "error", "tests/b.py::u": "passed"}), "ambiguous"),  # setup, offline
    (completed(1), "ambiguous"),  # no outcome for either
    (completed(2, {"tests/a.py::t": "failed"}), "ambiguous"),  # interrupted
    (None, "ambiguous"),  # timed out
], ids=["failed", "passed", "a-skip", "an-error", "exit-1-no-report", "interrupted", "timed-out"])
def test_the_snapshot_as_published_reproduces_only_a_reported_failure(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path, published: quarantine.ProbeRun | None, status: str,
) -> None:
    # The first probe, as step 1's reproduction reads it (tests_fail). A skip
    # or an empty report on the snapshot is not the failure; counting it as
    # one would let a clean pass on restoration name a culprit. Only a clean
    # pass makes the failure a flake (not reproduced); anything else stops
    # the diagnosis there.
    baseline = published_baseline(refresh_run, tmp_path)
    assert refresh.main([]) == 0
    probes: list[bool] = []

    def run(tests: list[str], _timeout: float = 0) -> quarantine.ProbeRun | None:
        probes.append(good_c_is_fresh())
        return published if good_c_is_fresh() else passed(tests)

    result = quarantine.diagnose(baseline, TWO, run=run, spike=False)
    assert (result.status, result.culprits) == (status, ["good_c"] if status == "culprits" else [])
    if status != "culprits":
        assert (probes, result.probes) == ([True], 1)
    shutil.rmtree(baseline)


@pytest.mark.parametrize("answer", NEITHER.values(), ids=list(NEITHER))
def test_an_ambiguous_probe_mid_search_names_no_healthy_provider(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path, answer: quarantine.ProbeRun | None,
) -> None:
    # Only good_c's fresh data breaks the tests, and restoring every changed
    # provider passes. The search then restores good_a, good_b and good_c, and
    # that probe answers neither. Read as a failure, it steered the search
    # past good_c to good_d, and the diagnosis named good_c and the healthy
    # good_d. It now ends there, ambiguous, naming no one.
    baseline = published_baseline(refresh_run, tmp_path)
    assert refresh.main([]) == 0
    changed = ["good_a", "good_b", "good_c", "good_d"]
    assert quarantine.changed_providers(baseline) == changed
    probes: list[set[str]] = []

    def fresh(slug: str) -> bool:
        # Restored is the committed manifest, or none for a provider new in this refresh.
        path = refresh.PROVIDER_MANIFEST_DIR / f"{slug}.json"
        return path.exists() and json.loads(path.read_text()).get("generated_at") == "fresh"

    def run(tests: list[str], _timeout: float = 0) -> quarantine.ProbeRun | None:
        restored = {slug for slug in changed if not fresh(slug)}
        probes.append(restored)
        if good_c_is_fresh():
            return completed(1, dict.fromkeys(tests, "failed"))
        return answer if restored == {"good_a", "good_b", "good_c"} else passed(tests)

    result = quarantine.diagnose(baseline, TWO, run=run, spike=False)
    assert (result.status, result.culprits, result.probes) == ("ambiguous", [], 4)
    assert probes == [set(), set(changed), {"good_a", "good_b"}, {"good_a", "good_b", "good_c"}]
    shutil.rmtree(baseline)


def test_a_search_probe_that_answers_neither_ends_the_search() -> None:
    # The same at the level of the search: None (neither) from any probe ends
    # it with no culprit, never read as a failure or a pass.
    calls: list[frozenset[str]] = []

    def fails(held: frozenset[str]) -> bool | None:
        calls.append(held)
        return None if held == frozenset(UNITS[:20]) else "p31" not in held

    result = quarantine.find_culprits(UNITS, fails)
    assert (result.status, result.culprits, result.probes) == ("ambiguous", [], len(calls))
    assert calls[-1] == frozenset(UNITS[:20])


# A test module whose outcomes pytest's output could misreport: a passing
# test prints PASSED lines for others, parameters hold spaces and brackets,
# and test_a / test_param are prefixes of tests that ran.
FAKE_TESTS = """\
import pytest


def test_prints_a_fake_pass():
    print("PASSED tests/test_fake.py::test_skipped")
    print("PASSED tests/test_fake.py::test_param[x]y]")


@pytest.mark.skip(reason="needs a database")
def test_skipped():
    pass


@pytest.mark.parametrize("value", ["a b", "x]y"], ids=["a b", "x]y"])
def test_param(value):
    assert value != "x]y"


def test_ab():
    pass


@pytest.mark.xfail(reason="known")
def test_xfail():
    assert False


class TestGroup:
    def test_in_class(self):
        pass
"""
RAN = ["tests/test_fake.py::test_prints_a_fake_pass", "tests/test_fake.py::test_skipped",
       "tests/test_fake.py::test_param[a b]", "tests/test_fake.py::test_param[x]y]",
       "tests/test_fake.py::test_ab", "tests/test_fake.py::test_xfail", "tests/test_fake.py::TestGroup::test_in_class"]


def junit_report(tmp_path: Path, *extra: str) -> Path:
    """pytest's own junit report of FAKE_TESTS (captured output included)."""
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_fake.py").write_text(FAKE_TESTS)
    report = tmp_path / "report.xml"
    env = {name: value for name, value in os.environ.items() if not name.startswith("PYTEST_")}
    subprocess.run(  # noqa: S603 -- pytest on a fixture module in tmp_path
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--junitxml={report}",
         "-o", "junit_logging=all", *extra, "--", *RAN],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120, check=False)
    return report


def test_outcomes_come_from_the_junit_report_never_from_the_output(tmp_path: Path) -> None:
    report = junit_report(tmp_path, "--junit-prefix=")
    # The printed PASSED lines are in the report too (junit_logging=all): only
    # each testcase's own children count.
    assert "PASSED tests/test_fake.py::test_skipped" in report.read_text()
    asked = [*RAN, "tests/test_fake.py::test_a", "tests/test_fake.py::test_param"]
    assert quarantine._junit_outcomes(report, asked) == {
        "tests/test_fake.py::test_prints_a_fake_pass": "passed",
        "tests/test_fake.py::test_skipped": "skipped",
        "tests/test_fake.py::test_param[a b]": "passed",
        "tests/test_fake.py::test_param[x]y]": "failed",
        "tests/test_fake.py::test_ab": "passed",
        "tests/test_fake.py::test_xfail": "skipped",
        "tests/test_fake.py::TestGroup::test_in_class": "passed",
        # test_a and test_param never ran: test_ab and test_param[a b] are not them.
    }
    outcomes = quarantine._junit_outcomes(report, asked)
    run = lambda _tests, _timeout: quarantine.ProbeRun(0, outcomes)  # noqa: E731
    assert quarantine.tests_pass(["tests/test_fake.py::test_param[a b]", "tests/test_fake.py::test_ab"], run=run)
    for unproven in ("test_skipped", "test_xfail", "test_a", "test_param", "test_param[x]y]"):
        assert not quarantine.tests_pass([f"tests/test_fake.py::{unproven}"], run=run)


def test_a_report_with_a_prefix_names_no_test(tmp_path: Path) -> None:
    # A configured --junit-prefix renames every testcase; the probe passes an
    # empty one, and a report that still carries one proves nothing.
    report = junit_report(tmp_path, "--junit-prefix=configured")
    assert quarantine._junit_outcomes(report, RAN) == {}


@pytest.mark.parametrize("body", [
    "",  # pytest never wrote it
    "<testsuites><testsuite>",  # cut short
    '<!DOCTYPE x [<!ENTITY a "b">]><testsuites><testcase classname="tests.x" name="t"/></testsuites>',
])
def test_an_unreadable_report_names_no_test(tmp_path: Path, body: str) -> None:
    report = tmp_path / "report.xml"
    report.write_text(body)
    assert quarantine._junit_outcomes(report, ["tests/x.py::t"]) == {}
    assert quarantine._junit_outcomes(tmp_path / "missing.xml", ["tests/x.py::t"]) == {}


# One testcase, declared UTF-16: DOCTYPE and BODY fill in a DTD and its use.
UTF16_REPORT = ('<?xml version="1.0" encoding="UTF-16"?>{doctype}<testsuites><testsuite>'
                '<testcase classname="tests.x" name="t">{body}</testcase></testsuite></testsuites>')


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-16-be"])  # with a BOM, then without one
@pytest.mark.parametrize("doctype, body", [
    ("", ""),  # no DTD: read like any report
    ("<!DOCTYPE testsuites>", ""),  # a bare DTD
    ('<!DOCTYPE t [<!ENTITY ok "">]>', "&ok;"),  # an entity it defines and uses
])
def test_a_report_is_read_in_its_own_encoding_but_a_dtd_never_is(
    tmp_path: Path, encoding: str, doctype: str, body: str,
) -> None:
    # UTF-16 hides "<!" from a byte search; the parser refuses the DTD itself.
    report = tmp_path / "report.xml"
    report.write_bytes(UTF16_REPORT.format(doctype=doctype, body=body).encode(encoding))
    assert b"<!" not in report.read_bytes()
    expected = {} if doctype else {"tests/x.py::t": "passed"}
    assert quarantine._junit_outcomes(report, ["tests/x.py::t"]) == expected


def test_a_testcase_two_tests_could_name_counts_for_neither(tmp_path: Path) -> None:
    report = tmp_path / "report.xml"
    report.write_text('<testsuites><testsuite>'
                      '<testcase classname="tests.x.C" name="t"/>'
                      '<testcase classname="tests.y" name="t"/><testcase classname="tests.y" name="t"/>'
                      '<testcase classname="tests.z" name="t"/>'
                      '</testsuite></testsuites>')
    # tests/x.py::C::t and tests/x/C.py::t both name ("tests.x.C", "t"); a
    # testcase reported twice is not one outcome.
    assert quarantine._junit_outcomes(report, ["tests/x.py::C::t", "tests/x/C.py::t", "tests/y.py::t",
                                               "tests/z.py::t"]) == {"tests/z.py::t": "passed"}


# How long the processes below would run if nothing ended them: far longer than
# gone() and started() look, so that one seen to be gone was ended.
LIFETIME = 3600


def gone(pid: int, within: float = 120.0) -> bool:
    """Whether process PID has exited (and been reaped) within WITHIN seconds."""
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def sleeper_with_a_child(pidfile: Path) -> list[str]:
    """A command that starts a child (as uv starts pytest), records both pids
    in PIDFILE (its own, then the child's), and sleeps."""
    code = ("import os, subprocess, sys, time\n"
            f"child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep({LIFETIME})'])\n"
            f"open({str(pidfile)!r} + '.part', 'w').write(f'{{os.getpid()}} {{child.pid}}')\n"
            f"os.replace({str(pidfile)!r} + '.part', {str(pidfile)!r})\n"
            f"time.sleep({LIFETIME})\n")
    return [sys.executable, "-c", code]


def started(pidfile: Path, within: float = 120.0) -> list[int]:
    """The pids sleeper_with_a_child recorded, once it has."""
    deadline = time.monotonic() + within
    while not pidfile.exists():
        assert time.monotonic() < deadline, "the probe never started"
        time.sleep(0.05)
    return [int(pid) for pid in pidfile.read_text().split()]


def kill_all(pids: list[int]) -> None:
    for pid in pids:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


def sh_sleeper_with_a_child(pidfile: Path) -> list[str]:
    """sleeper_with_a_child in sh: a probe that starts in milliseconds, even
    on a loaded machine, so a short timeout still finds it running."""
    script = f'sleep {LIFETIME} & printf "%s %s" "$$" "$!" > "$1.part" && mv "$1.part" "$1"; wait'
    return ["/bin/sh", "-c", script, "sh", str(pidfile)]


def test_a_probe_out_of_time_leaves_no_process_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pidfile = tmp_path / "probe.pids"
    now = [1000.53125]
    polls: list[float] = []
    real_select = select.select

    def fake_select(rlist: Any, wlist: Any, xlist: Any, timeout: float | None) -> Any:
        assert timeout is not None, "select timeout missing"
        polls.append(timeout)
        if not pidfile.exists():
            started(pidfile)
        assert real_select(rlist, wlist, xlist, 0) == ([], [], [])
        now[0] += timeout
        return ([], [], [])

    monkeypatch.setattr(quarantine, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(quarantine, "select", SimpleNamespace(select=fake_select))
    survivors: list[int] | None = None
    try:
        result = quarantine._run_group(sh_sleeper_with_a_child(pidfile), cwd=tmp_path, env=dict(os.environ),
                                       timeout=10)
        assert result is None
        assert polls == [10]
        survivors = [pid for pid in started(pidfile, within=0) if not gone(pid)]
        assert not survivors, "the probe or its own child outlived its timeout"
    finally:
        if survivors is None and pidfile.exists():
            survivors = started(pidfile)
        kill_all(survivors or [])


def leaves_a_child_behind(pidfile: Path, code: int) -> list[str]:
    """A command that starts a child with its output sent elsewhere (so
    communicate() does not wait for it), records both pids in PIDFILE, and
    exits CODE at once, leaving the child running."""
    script = ("import os, subprocess, sys\n"
              f"child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep({LIFETIME})'],\n"
              "                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
              f"open({str(pidfile)!r} + '.part', 'w').write(f'{{os.getpid()}} {{child.pid}}')\n"
              f"os.replace({str(pidfile)!r} + '.part', {str(pidfile)!r})\n"
              f"sys.exit({code})\n")
    return [sys.executable, "-c", script]


@pytest.mark.parametrize("code", [0, 1])
def test_a_finished_probe_leaves_no_process_behind(tmp_path: Path, code: int) -> None:
    # The probe exits on its own, so communicate() returns normally; what it
    # started must still go, or it overlaps the next probe or writes into a
    # tree already put back.
    pidfile = tmp_path / "probe.pids"
    survivors: list[int] | None = None
    try:
        result = quarantine._run_group(leaves_a_child_behind(pidfile, code), cwd=tmp_path,
                                       env=dict(os.environ), timeout=240)
        assert result is not None and result.returncode == code
        survivors = [pid for pid in started(pidfile, within=0) if not gone(pid)]
        assert not survivors, "a process the probe started outlived it"
    finally:
        if survivors is None and pidfile.exists():
            survivors = started(pidfile)
        kill_all(survivors or [])


# A hang guard longer than the owner's own, so that what it reports arrives.
OWNER_GUARD_SECONDS = 480


# Prepended to each owner script below. Once the owner's run is over, and
# before it exits, it reports any process its probe left: the owner's exit
# closes the stdin of the probe's group leader, which then kills the group
# anyway, so only a check made while the owner still runs shows whether its
# own cleanup killed the probe.
SURVIVORS_BEFORE_EXIT = """
import os, time


def report_survivors(pidfile):
    if not os.path.exists(pidfile):
        return
    pids = [int(pid) for pid in open(pidfile).read().split()]
    deadline = time.monotonic() + 120
    while True:
        alive = []
        for pid in pids:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            alive.append(pid)
        if not alive:
            return
        if time.monotonic() > deadline:
            print(f"SURVIVORS while the owner still ran: {alive}", flush=True)
            return
        time.sleep(0.05)
"""


# A probe owner with no SIGTERM handler of its own (refresh.py's recheck, the
# diagnose command), stopped while its probe runs: ARGV[1] names the owner,
# ARGV[2] a directory to work in, ARGV[3] the probe's pidfile, the rest is the
# probe (sleeper_with_a_child) its pytest would have been.
SIGTERM_OWNER = SURVIVORS_BEFORE_EXIT + """
import json, sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from scripts.pricing import quarantine as q

owner, work, pidfile, probe = sys.argv[1], Path(sys.argv[2]), sys.argv[3], sys.argv[4:]
real = q._run_group
q._run_group = lambda command, **kwargs: real(probe, **kwargs)
try:
    if owner == "recheck":
        q.recheck([q.Entry("gmi", "r", datetime.now(UTC) + timedelta(hours=1), ("tests/x.py::t",))])
    else:
        (work / "f").mkdir()
        (work / "f" / "failures.json").write_text(json.dumps({"failed": ["tests/x.py::t"], "collection_errors": []}))
        (work / "spike-holds.json").write_text('{"spike_holds": []}')
        q.diagnose = lambda _baseline, tests, *, spike: q.Diagnosis(
            "culprits" if not q.tests_pass(tests) else "no_tests", [])
        sys.exit(q.main(["diagnose", "--baseline", str(work), "--failures", str(work / "f"), "--state",
                         str(work / "in.json"), "--out", str(work / "out.json"), "--ci-run", "1",
                         "--spike-holds", str(work / "spike-holds.json")]))
finally:
    report_survivors(pidfile)
"""


@pytest.mark.parametrize("owner", ["recheck", "diagnose"])
def test_sigterm_to_any_probe_owner_kills_its_probe(tmp_path: Path, owner: str) -> None:
    # The probe runs in a session of its own, so the owner's SIGTERM never
    # reaches it; Python's default SIGTERM would leave it running.
    pidfile = tmp_path / "probe.pids"
    child = subprocess.Popen(  # noqa: S603 -- this interpreter, on a probe that only sleeps
        [sys.executable, "-c", SIGTERM_OWNER, owner, str(tmp_path), str(pidfile), *sleeper_with_a_child(pidfile)],
        cwd=Path(__file__).resolve().parents[1], start_new_session=True,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    pids: list[int] = []
    survivors: list[int] | None = None
    try:
        pids = started(pidfile)
        child.send_signal(signal.SIGTERM)
        output, _ = child.communicate(timeout=OWNER_GUARD_SECONDS)
        assert child.returncode == quarantine.TERMINATED, output
        assert "SURVIVORS" not in output
        survivors = [pid for pid in pids if not gone(pid)]
        assert not survivors, f"the {owner} probe outlived the SIGTERM"
    finally:
        kill_all(pids if survivors is None else survivors)
        if child.poll() is None:
            child.kill()
        child.communicate()


def test_the_probe_sigterm_handler_lasts_only_as_long_as_the_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def owners(_signum: int, _frame: object) -> None:
        raise AssertionError("not called")

    seen: list[object] = []

    class Watched(subprocess.Popen):  # type: ignore[type-arg]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            seen.append(signal.getsignal(signal.SIGTERM))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(quarantine.subprocess, "Popen", Watched)
    previous = signal.getsignal(signal.SIGTERM)
    try:
        for handler in (signal.SIG_DFL, owners, signal.SIG_IGN):
            seen.clear()
            signal.signal(signal.SIGTERM, handler)
            quarantine._run_group([sys.executable, "-c", "pass"], cwd=tmp_path, env=dict(os.environ), timeout=240)
            assert signal.getsignal(signal.SIGTERM) is handler
            # A SIGTERM already ignored is not taken over, even for the probe.
            assert len(seen) == 1 and (seen[0] is signal.SIG_IGN) == (handler is signal.SIG_IGN)
    finally:
        signal.signal(signal.SIGTERM, previous)


def test_the_probe_group_is_killed_while_its_leader_still_holds_its_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A process group's id is its leader's pid. Once the leader is reaped the
    # system may give that pid to a new process, which can start a group of
    # that id: a kill sent after the reap could reach an unrelated group. So
    # the group is killed while its leader is unreaped, even when the probe
    # has already exited (leaving a child behind).
    held: list[bool] = []
    real_killpg = os.killpg

    def killpg(pgid: int, sig: int) -> None:
        try:
            os.kill(pgid, 0)
        except ProcessLookupError:
            held.append(False)
        else:
            held.append(True)
        real_killpg(pgid, sig)

    monkeypatch.setattr(os, "killpg", killpg)
    pidfile = tmp_path / "probe.pids"
    survivors: list[int] | None = None
    try:
        result = quarantine._run_group(leaves_a_child_behind(pidfile, 0), cwd=tmp_path,
                                       env=dict(os.environ), timeout=240)
        assert result is not None and result.returncode == 0
        assert held == [True], "the probe's group was killed after its leader was reaped"
        survivors = [pid for pid in started(pidfile, within=0) if not gone(pid)]
        assert not survivors, "a process the probe started outlived it"
    finally:
        if survivors is None and pidfile.exists():
            survivors = started(pidfile)
        kill_all(survivors or [])


# A probe owner killed outright (SIGKILL: no handler, no finally) while its
# probe runs; the rest of ARGV is the probe (sleeper_with_a_child).
OWNER_KILLED = """
import os, sys
from pathlib import Path
from scripts.pricing import quarantine as q

q._run_group(sys.argv[1:], cwd=Path.cwd(), env=dict(os.environ), timeout=240)
"""


def test_a_probe_does_not_outlive_an_owner_killed_outright(tmp_path: Path) -> None:
    # Nothing in the owner runs, so its probe's group leader notices instead:
    # its stdin from the owner closes, and it kills its group.
    pidfile = tmp_path / "probe.pids"
    child = subprocess.Popen(  # noqa: S603 -- this interpreter, on a probe that only sleeps
        [sys.executable, "-c", OWNER_KILLED, *sleeper_with_a_child(pidfile)],
        cwd=Path(__file__).resolve().parents[1], start_new_session=True,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    pids: list[int] = []
    survivors: list[int] | None = None
    try:
        pids = started(pidfile)
        child.kill()
        child.communicate(timeout=OWNER_GUARD_SECONDS)
        assert child.returncode == -signal.SIGKILL, "the owner ended by itself"
        survivors = [pid for pid in pids if not gone(pid)]
        assert not survivors, "the probe outlived its owner"
    finally:
        kill_all(pids if survivors is None else survivors)
        if child.poll() is None:
            child.kill()
        child.communicate()


# A SIGTERM taken while Popen starts the probe: once the probe and its child
# exist, before Popen has returned their handle. ARGV[1] names the owner (one
# with Python's default SIGTERM, or reproduce with its own handler), ARGV[2]
# the pidfile, the rest is the probe (sleeper_with_a_child).
STARTUP_RACE = SURVIVORS_BEFORE_EXIT + """
import os, select, signal, subprocess, sys, time
from pathlib import Path
from scripts.pricing import quarantine as q

owner, pidfile, probe = sys.argv[1], Path(sys.argv[2]), sys.argv[3:]
if owner == "reproduce":
    q._exit_on_sigterm()


class Starting(subprocess.Popen):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        deadline = time.monotonic() + 120
        while not pidfile.exists():
            assert time.monotonic() < deadline, "the probe never started"
            time.sleep(0.05)
        handler = signal.getsignal(signal.SIGTERM)
        if callable(handler):
            taken, tell = os.pipe()

            def wrapped(signum, frame):
                os.write(tell, b"x")
                return handler(signum, frame)

            signal.signal(signal.SIGTERM, wrapped)
            try:
                os.kill(os.getpid(), signal.SIGTERM)
                assert select.select([taken], [], [], 120)[0], "SIGTERM was not delivered"
            finally:
                if signal.getsignal(signal.SIGTERM) is wrapped:
                    signal.signal(signal.SIGTERM, handler)
        else:
            os.kill(os.getpid(), signal.SIGTERM)


q.subprocess.Popen = Starting
try:
    q._run_group(probe, cwd=Path.cwd(), env=dict(os.environ), timeout=120)
finally:
    report_survivors(pidfile)
"""


@pytest.mark.parametrize("owner, code", [("recheck", quarantine.TERMINATED), ("reproduce", quarantine.NOT_CHECKED)])
def test_sigterm_while_the_probe_starts_still_kills_it(tmp_path: Path, owner: str, code: int) -> None:
    # Unwinding inside Popen would leave no handle to kill the probe by. The
    # SIGTERM waits for the handle, then stops the owner, and the probe's
    # group is killed.
    pidfile = tmp_path / "probe.pids"
    child = subprocess.Popen(  # noqa: S603 -- this interpreter, on a probe that only sleeps
        [sys.executable, "-c", STARTUP_RACE, owner, str(pidfile), *sleeper_with_a_child(pidfile)],
        cwd=Path(__file__).resolve().parents[1], start_new_session=True,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    survivors: list[int] | None = None
    try:
        output, _ = child.communicate(timeout=OWNER_GUARD_SECONDS)
        assert child.returncode == code, output
        assert "SURVIVORS" not in output
        survivors = [pid for pid in started(pidfile, within=0) if not gone(pid)]
        assert not survivors, "the probe outlived a SIGTERM taken while it started"
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate()
        if survivors is None and pidfile.exists():
            survivors = started(pidfile)
        kill_all(survivors or [])


# A SIGTERM taken at a boundary of the probe's run: ARGV[1] names the owner
# (as in STARTUP_RACE), ARGV[2] the boundary: "kill", inside the cleanup
# just before the probe's group is killed (the probe has exited, leaving a
# child behind); "start", inside a start of the probe that then fails.
# ARGV[3] is the probe's pidfile, the rest the probe (leaves_a_child_behind).
SIGTERM_AT = SURVIVORS_BEFORE_EXIT + """
import os, signal, sys
from pathlib import Path
from scripts.pricing import quarantine as q

owner, where, pidfile, probe = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4:]
if owner == "reproduce":
    q._exit_on_sigterm()


def sigterm():
    os.kill(os.getpid(), signal.SIGTERM)


if where == "kill":
    real_killpg = os.killpg

    def killpg(pgid, sig):
        sigterm()
        real_killpg(pgid, sig)

    os.killpg = killpg
else:
    def failing(*args, **kwargs):
        sigterm()
        raise OSError("simulated start failure")

    q.subprocess.Popen = failing
try:
    q._run_group(probe, cwd=Path.cwd(), env=dict(os.environ), timeout=240)
    print("the owner went on past its SIGTERM")
finally:
    report_survivors(pidfile)
"""


@pytest.mark.parametrize("where", ["kill", "start"])
@pytest.mark.parametrize("owner, code", [("recheck", quarantine.TERMINATED), ("reproduce", quarantine.NOT_CHECKED)])
def test_a_sigterm_at_either_end_of_the_probe_still_stops_its_owner(
    tmp_path: Path, owner: str, code: int, where: str,
) -> None:
    # Taken inside the cleanup, a SIGTERM must neither cut it short (the
    # probe's group would never be killed) nor be lost; taken while a start
    # fails, it must not be dropped with the error. Either way it waits for
    # the cleanup, then stops the owner.
    pidfile = tmp_path / "probe.pids"
    child = subprocess.Popen(  # noqa: S603 -- this interpreter, on a probe that only sleeps
        [sys.executable, "-c", SIGTERM_AT, owner, where, str(pidfile), *leaves_a_child_behind(pidfile, 0)],
        cwd=Path(__file__).resolve().parents[1], start_new_session=True,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    survivors: list[int] | None = None
    try:
        output, _ = child.communicate(timeout=OWNER_GUARD_SECONDS)
        assert child.returncode == code, output
        assert "SURVIVORS" not in output
        if where == "kill":
            survivors = [pid for pid in started(pidfile, within=0) if not gone(pid)]
            assert not survivors, "a SIGTERM inside the cleanup left the probe's child running"
        else:
            assert not pidfile.exists()
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate()
        if survivors is None and pidfile.exists():
            survivors = started(pidfile)
        kill_all(survivors or [])


# One failed test as `gh run view --log-failed` prints it (pytest-xdist group suffix included).
FAILED_LOG = ("test (2)\tRun tests\t2026-12-05T16:52:48.2534422Z FAILED "
              "tests/a.py::t@p3-seo - AssertionError: 112 >= 120\n")


def run_reproduce(
    *, log: str | None = FAILED_LOG, tree: bool = True,
    result: quarantine.ProbeRun | None = FAILED_AGAIN,
    published: quarantine.ProbeRun | None = PASSED_AGAIN,
    clock: Any = None,
) -> tuple[int, list[tuple[str, list[str], float]]]:
    """reproduce(), answering RESULT on the snapshot and PUBLISHED on the data it replaced."""
    runs: list[tuple[str, list[str], float]] = []
    where = ["snapshot"]

    @contextlib.contextmanager
    def published_tree(sha: str) -> Any:
        assert sha == "abc123"
        where[0] = "published"
        try:
            yield
        finally:
            where[0] = "snapshot"

    def run(tests: list[str], timeout: float) -> quarantine.ProbeRun | None:
        runs.append((where[0], tests, timeout))
        return result if where[0] == "snapshot" else published

    code = quarantine.reproduce("owner/repo", "77", "abc123",
                                fetch_log=lambda _repo, _run: log, tree_is=lambda sha: tree and sha == "abc123",
                                run=run, published_tree=published_tree,
                                **({"clock": clock} if clock is not None else {}))
    return code, runs


def test_a_failure_the_fresh_data_causes_is_reproduced() -> None:
    # 2026-12-05: a provider page description at 112 characters failed the
    # same way on the rerun 15 minutes later. It fails offline on the
    # snapshot and passes on the published data it replaced.
    code, runs = run_reproduce()
    assert code == quarantine.REPRODUCED == 0
    timeout = quarantine.PROBE_TIMEOUT_SECONDS
    assert runs == [("snapshot", ["tests/a.py::t"], timeout), ("published", ["tests/a.py::t"], timeout)]


def test_a_failure_that_passes_offline_is_a_flake() -> None:
    code, runs = run_reproduce(result=passed(["tests/a.py::t"]))
    assert code == quarantine.NOT_REPRODUCED != quarantine.REPRODUCED
    assert [where for where, _, _ in runs] == ["snapshot"]


@pytest.mark.parametrize("published", [
    FAILED_AGAIN,  # it needs this machine's missing environment, whatever the data
    completed(0, {"tests/a.py::t": "skipped"}),  # it needs TR_ENCLAVE_SOURCE_ROOT
    None,  # timed out
])
def test_a_failure_the_published_data_does_not_clear_is_not_the_datas(
    published: quarantine.ProbeRun | None,
) -> None:
    code, runs = run_reproduce(published=published)
    assert code == quarantine.NOT_CHECKED != quarantine.REPRODUCED
    assert [where for where, _, _ in runs] == ["snapshot", "published"]


@pytest.mark.parametrize("case", [
    "log_unreadable", "no_failed_test", "collection_error", "other_tree", "timeout", "usage_error",
])
def test_anything_short_of_a_clean_reproduction_reruns_as_before(case: str) -> None:
    kwargs: dict[str, Any] = {
        "log_unreadable": {"log": None},
        "no_failed_test": {"log": "test (2)\tRun tests\t2026-12-05T16:52:48Z Error: runner lost\n"},
        "collection_error": {"log": FAILED_LOG + "test (3)\tRun tests\t2026-12-05T16:52:48Z ERROR tests/c.py - ImportError\n"},
        "other_tree": {"tree": False},
        "timeout": {"result": None},
        "usage_error": {"result": completed(4)},
    }[case]
    code, runs = run_reproduce(**kwargs)
    assert code == quarantine.NOT_CHECKED != quarantine.REPRODUCED
    assert [where for where, _, _ in runs] == (["snapshot"] if case in ("timeout", "usage_error") else [])


@pytest.mark.parametrize("times, timeouts, code", [
    ([0, 0, 850], [600, 50], quarantine.REPRODUCED),  # the second run gets what is left
    ([0, 0, 900], [600], quarantine.NOT_CHECKED),  # nothing left for the second run
    ([0, 950], [], quarantine.NOT_CHECKED),  # nothing left at all (a slow log download)
])
def test_both_runs_fit_in_the_reproduction_budget(times: list[float], timeouts: list[float], code: int) -> None:
    clock = iter(times)
    result, runs = run_reproduce(clock=lambda: next(clock))
    assert quarantine.REPRODUCE_BUDGET_SECONDS == 900
    assert (result, [timeout for _, _, timeout in runs]) == (code, timeouts)


def snapshot_repo(root: Path) -> tuple[Any, str]:
    """A repository at ROOT whose HEAD is a snapshot commit over a published
    one: x.json changed, new.json added, gone.json removed. Returns its git
    (local configuration only) and the snapshot's SHA."""
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

    def git(*args: str) -> str:
        return subprocess.run(  # noqa: S603 -- a local repository in tmp_path
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", *args],  # noqa: S607
            cwd=root, env=env, check=True, capture_output=True, text=True, timeout=240).stdout.strip()

    root.mkdir(exist_ok=True)
    git("init", "-q")
    (root / "x.json").write_text("published\n")
    (root / "gone.json").write_text("published only\n")
    git("add", "-A")
    git("commit", "-qm", "published")
    (root / "x.json").write_text("fresh\n")
    (root / "new.json").write_text("snapshot only\n")
    (root / "gone.json").unlink()
    git("add", "-A")
    git("commit", "-qm", "snapshot")
    return git, git("rev-parse", "HEAD")


def assert_snapshot_tree(root: Path, git: Any, sha: str) -> None:
    """ROOT's files, index and HEAD are exactly SHA's."""
    assert (root / "x.json").read_text() == "fresh\n"
    assert (root / "new.json").exists() and not (root / "gone.json").exists()
    assert git("status", "--porcelain", "--untracked-files=all") == ""
    git("diff", "--cached", "--quiet", sha)  # the index too
    assert git("rev-parse", "HEAD") == sha


def test_the_control_runs_on_the_published_files_and_puts_the_snapshot_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    git, sha = snapshot_repo(tmp_path)
    monkeypatch.setattr(quarantine, "ROOT", tmp_path)
    with pytest.raises(RuntimeError), quarantine._published_tree(sha):
        assert (tmp_path / "x.json").read_text() == "published\n"
        assert (tmp_path / "gone.json").exists() and not (tmp_path / "new.json").exists()
        assert git("rev-parse", "HEAD") == sha
        raise RuntimeError("the control run broke")
    assert_snapshot_tree(tmp_path, git, sha)
    assert quarantine._tree_is(sha)


# The reproduce command as the publication step runs it, inside a control run
# (a probe with a child of its own) on the published files: its repository is
# ARGV[1], the probe's pid file ARGV[2].
SIGTERM_CHILD = SURVIVORS_BEFORE_EXIT + """
import sys
from pathlib import Path
from scripts.pricing import quarantine as q

repo, pidfile, log, sleeper = Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4:]
q.ROOT = repo
runs = []

def run(tests, timeout):
    runs.append(tests)
    if len(runs) == 1:
        return q.ProbeRun(1, {"tests/a.py::t": "failed"})
    return q._run_group(sleeper, cwd=repo, env=None, timeout=timeout)

real = q.reproduce
q.reproduce = lambda repo_name, ci_run, sha: real(repo_name, ci_run, sha, fetch_log=lambda *_: log, run=run)
try:
    sys.exit(q.main(["reproduce", "--repo", "o/r", "--ci-run", "77", "--sha", q.subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()]))
finally:
    report_survivors(pidfile)
"""


def test_sigterm_during_the_control_run_puts_the_snapshot_back(tmp_path: Path) -> None:
    # timeout(1) stops a reproduction that runs too long with SIGTERM. It
    # unwinds: the probe's whole process group is killed and the published
    # files the control run tested go, the snapshot's files and index back.
    git, sha = snapshot_repo(tmp_path / "repo")
    pidfile = tmp_path / "probe.pids"
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    child = subprocess.Popen(  # noqa: S603 -- this interpreter, on a repository in tmp_path
        [sys.executable, "-c", SIGTERM_CHILD, str(tmp_path / "repo"), str(pidfile), FAILED_LOG,
         *sleeper_with_a_child(pidfile)],
        cwd=Path(__file__).resolve().parents[1], env=env, start_new_session=True,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    pids: list[int] = []
    survivors: list[int] | None = None
    try:
        pids = started(pidfile)
        assert (tmp_path / "repo" / "x.json").read_text() == "published\n"  # inside the control run
        child.send_signal(signal.SIGTERM)
        output, _ = child.communicate(timeout=OWNER_GUARD_SECONDS)
        assert child.returncode == quarantine.NOT_CHECKED, output
        assert "SURVIVORS" not in output
        assert_snapshot_tree(tmp_path / "repo", git, sha)
        survivors = [pid for pid in pids if not gone(pid)]
        assert not survivors, "the control run's probe outlived the SIGTERM"
    finally:
        kill_all(pids if survivors is None else survivors)
        if child.poll() is None:
            child.kill()
        child.communicate()


# The reproduce command on the repository ARGV[1], with the failure of
# ARGV[2]'s log reproduced and its control run passing; a SIGTERM comes just
# as the snapshot's files are put back after the control run.
SIGTERM_PUT_BACK = """
import os, signal, subprocess, sys
from pathlib import Path
from scripts.pricing import quarantine as q

repo, log = Path(sys.argv[1]), sys.argv[2]
q.ROOT = repo
sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True,
                     check=True).stdout.strip()
answers = iter([q.ProbeRun(1, {"tests/a.py::t": "failed"}), q.ProbeRun(0, {"tests/a.py::t": "passed"})])
real_run = subprocess.run


def run(command, *args, **kwargs):
    if command == ["git", "reset", "-q", "--hard", sha]:
        os.kill(os.getpid(), signal.SIGTERM)
    return real_run(command, *args, **kwargs)


subprocess.run = run
real = q.reproduce
q.reproduce = lambda repo_name, ci_run, sha: real(repo_name, ci_run, sha, fetch_log=lambda *_: log,
                                                   run=lambda tests, timeout: next(answers))
sys.exit(q.main(["reproduce", "--repo", "o/r", "--ci-run", "77", "--sha", sha]))
"""


def test_sigterm_while_the_snapshot_is_put_back_still_puts_it_back(tmp_path: Path) -> None:
    # Unwinding there would stop the put-back before it starts (or kill git
    # inside it), leaving the published files in the tree. The SIGTERM waits
    # for git, then exits NOT_CHECKED (not the REPRODUCED the run had found).
    git, sha = snapshot_repo(tmp_path / "repo")
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    result = subprocess.run(  # noqa: S603 -- this interpreter, on a repository in tmp_path
        [sys.executable, "-c", SIGTERM_PUT_BACK, str(tmp_path / "repo"), FAILED_LOG],
        cwd=Path(__file__).resolve().parents[1], env=env, start_new_session=True,
        capture_output=True, text=True, timeout=240, check=False)
    assert result.returncode == quarantine.NOT_CHECKED, result.stdout + result.stderr
    assert_snapshot_tree(tmp_path / "repo", git, sha)
    assert not (tmp_path / "repo" / ".git" / "index.lock").exists()


# As SIGTERM_PUT_BACK, but the SIGTERM comes after the control run and before
# the put-back's git holds SIGTERM (as it makes the pipe it holds it with):
# reproduce's own handler is still in place there.
SIGTERM_BEFORE_PUT_BACK = """
import os, signal, subprocess, sys
from pathlib import Path
from scripts.pricing import quarantine as q

repo, log = Path(sys.argv[1]), sys.argv[2]
q.ROOT = repo
sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True,
                     check=True).stdout.strip()
answers = iter([q.ProbeRun(1, {"tests/a.py::t": "failed"}), q.ProbeRun(0, {"tests/a.py::t": "passed"})])
armed = []


def run(tests, timeout):
    answer = next(answers)
    if answer.returncode == 0:  # the control run, on the published files
        armed.append(True)
    return answer


real_pipe = os.pipe


def pipe():
    if armed:
        armed.clear()
        os.kill(os.getpid(), signal.SIGTERM)
    return real_pipe()


os.pipe = pipe
real = q.reproduce
q.reproduce = lambda repo_name, ci_run, sha: real(repo_name, ci_run, sha, fetch_log=lambda *_: log, run=run)
sys.exit(q.main(["reproduce", "--repo", "o/r", "--ci-run", "77", "--sha", sha]))
"""


def test_sigterm_just_before_the_put_back_still_puts_the_snapshot_back(tmp_path: Path) -> None:
    git, sha = snapshot_repo(tmp_path / "repo")
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    result = subprocess.run(  # noqa: S603 -- this interpreter, on a repository in tmp_path
        [sys.executable, "-c", SIGTERM_BEFORE_PUT_BACK, str(tmp_path / "repo"), FAILED_LOG],
        cwd=Path(__file__).resolve().parents[1], env=env, start_new_session=True,
        capture_output=True, text=True, timeout=240, check=False)
    assert result.returncode == quarantine.NOT_CHECKED, result.stdout + result.stderr
    assert_snapshot_tree(tmp_path / "repo", git, sha)


# A SIGTERM held by _sigterm_held under Python's default handler, then a
# second one just as the block ends (as its pipe is closed). The owner must
# still unwind through its finally blocks.
SECOND_SIGTERM = """
import os, signal, sys
from scripts.pricing import quarantine as q

real_close = os.close
armed = []


def close(fd):
    if armed:
        armed.clear()
        os.kill(os.getpid(), signal.SIGTERM)
    real_close(fd)


try:
    with q._sigterm_held():
        os.kill(os.getpid(), signal.SIGTERM)
        armed.append(True)
        os.close = close
finally:
    os.close = real_close
    print("UNWOUND", flush=True)
"""


def test_a_second_sigterm_as_a_held_one_is_delivered_still_unwinds() -> None:
    result = subprocess.run(  # noqa: S603 -- this interpreter, no repository
        [sys.executable, "-c", SECOND_SIGTERM], cwd=Path(__file__).resolve().parents[1],
        start_new_session=True, capture_output=True, text=True, timeout=240, check=False)
    assert result.returncode == quarantine.TERMINATED, result.stdout + result.stderr
    assert "UNWOUND" in result.stdout


def test_reproduce_cli_reruns_on_any_error(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def broken(*_args: Any, **_kwargs: Any) -> int:
        raise RuntimeError("no uv")

    monkeypatch.setattr(quarantine, "reproduce", broken)
    assert quarantine.main(["reproduce", "--repo", "o/r", "--ci-run", "7", "--sha", "abc"]) == quarantine.NOT_CHECKED
    assert "Could not reproduce ci run 7: RuntimeError: no uv" in capsys.readouterr().out


@pytest.mark.parametrize("fault", ["exit", "timeout", "missing"])
def test_an_unreadable_ci_log_is_no_reproduction(monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    def fake_run(command: list[str], **_kwargs: Any) -> Any:
        assert command == ["gh", "run", "view", "77", "--repo", "o/r", "--log-failed"]
        if fault == "timeout":
            raise subprocess.TimeoutExpired(command, 300)
        if fault == "missing":
            raise FileNotFoundError("gh")
        return ran(1)

    monkeypatch.setattr(quarantine.subprocess, "run", fake_run)
    assert quarantine._failed_log("o/r", "77") is None


@pytest.mark.parametrize("head, dirty, expected", [("abc", 0, True), ("def", 0, False), ("abc", 1, False)])
def test_reproduction_needs_exactly_the_tested_tree(
    monkeypatch: pytest.MonkeyPatch, head: str, dirty: int, expected: bool,
) -> None:
    def fake_run(command: list[str], **_kwargs: Any) -> Any:
        return ran(0, head + "\n") if command[1] == "rev-parse" else ran(dirty)

    monkeypatch.setattr(quarantine.subprocess, "run", fake_run)
    assert quarantine._tree_is("abc") is expected


# --- lifting a quarantine early ------------------------------------------------

def test_recheck_lifts_only_entries_whose_tests_all_ran_and_passed() -> None:
    until = NOW + timedelta(hours=1)
    entries = [quarantine.Entry(slug, "r", until, (f"tests/{slug}.py::t",))
               for slug in ("passes", "fails", "raises", "odd")]
    entries.append(quarantine.Entry("untested", "r", until))
    runs: list[tuple[list[str], float]] = []

    def run(tests: list[str], *, timeout: float) -> Any:
        runs.append((tests, timeout))
        if tests == ["tests/raises.py::t"]:
            raise OSError("uv is missing")
        return {"tests/passes.py::t": True, "tests/fails.py::t": False}.get(tests[0])

    lifted, kept = quarantine.recheck(entries, run)
    assert [entry.slug for entry in lifted] == ["passes"]
    assert [entry.slug for entry in kept] == ["fails", "raises", "odd", "untested"]
    # An entry without recorded tests is never "checked" by running nothing.
    assert [tests for tests, _ in runs] == [[f"tests/{slug}.py::t"] for slug in ("passes", "fails", "raises", "odd")]
    assert {timeout for _, timeout in runs} == {quarantine.PROBE_TIMEOUT_SECONDS}


def test_rechecks_share_one_time_budget() -> None:
    until = NOW + timedelta(hours=1)
    entries = [quarantine.Entry(slug, "r", until, (f"tests/{slug}.py::t",)) for slug in ("a", "b", "c")]
    clock = iter([0, 0, 500, 900])
    timeouts: list[float] = []

    def run(_tests: list[str], *, timeout: float) -> bool:
        timeouts.append(timeout)
        return True

    lifted, kept = quarantine.recheck(entries, run, clock=lambda: next(clock))
    assert quarantine.RECHECK_BUDGET_SECONDS == 900
    assert timeouts == [600, 400]
    assert ([entry.slug for entry in lifted], [entry.slug for entry in kept]) == (["a", "b"], ["c"])


def test_recheck_keeps_an_entry_whose_tests_time_out(monkeypatch: pytest.MonkeyPatch) -> None:
    def timeout(command: list[str], **kwargs: Any) -> None:
        assert kwargs["timeout"] == quarantine.PROBE_TIMEOUT_SECONDS
        return None  # what _run_group answers for a run it stopped

    monkeypatch.setattr(quarantine, "_run_group", timeout)
    entry = quarantine.Entry("gmi", "r", NOW + timedelta(hours=1), ("tests/x.py::t",))
    assert quarantine.recheck([entry]) == ([], [entry])


def recheckable_state(path: Path, *entries: tuple[str, tuple[str, ...], timedelta]) -> Path:
    now = datetime.now(UTC)
    quarantine.dump_state(path, [quarantine.Entry(slug, "fixture reason", now + offset, tests)
                                 for slug, tests, offset in entries])
    return path


def lift_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    record = tmp_path / "lifted.json"
    monkeypatch.setenv("TR_PRICE_QUARANTINE_LIFTED", str(record))
    return record


def offline_pytest(monkeypatch: pytest.MonkeyPatch, answer: Any) -> list[list[str]]:
    """Every offline pytest run goes to ANSWER(tests); returns the runs."""
    runs: list[list[str]] = []

    def run(tests: list[str], timeout: float = 0) -> quarantine.ProbeRun | None:
        assert timeout > 0
        runs.append(tests)
        return answer(tests)

    monkeypatch.setattr(quarantine, "_pytest", run)
    return runs


def tree_bytes(root: Path) -> dict[Path, bytes]:
    """What a refresh writes: the snapshot, the manifests and the parsers."""
    paths = [refresh.SNAPSHOT_PATH, *(root / "provider_models").iterdir(), *(root / "parsers").iterdir()]
    return {path.relative_to(root): path.read_bytes() for path in paths}


def reset_tree(run: dict[str, Any]) -> None:
    """Back to the published tree the refresh_run fixture started from."""
    root = run["root"]
    for directory in ("provider_models", "parsers"):
        for path in (root / directory).iterdir():
            if path.relative_to(root) not in run["before"]:
                path.unlink()
    for relative, data in run["before"].items():
        (root / relative).write_bytes(data)


def held_quarantine_run(
    run: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    *slugs: str, argv: tuple[str, ...] = (),
) -> tuple[int, dict[Path, bytes], str]:
    """The reference: (exit, tree, summary) of a refresh holding SLUGS under a
    quarantine without recorded tests, as every quarantine was held before."""
    monkeypatch.setenv("TR_PRICE_QUARANTINE", str(recheckable_state(
        tmp_path / "held.json", *((slug, (), timedelta(hours=1)) for slug in slugs))))
    code = refresh.main(list(argv))
    reference = (code, tree_bytes(run["root"]), capsys.readouterr().out)
    reset_tree(run)
    return reference


RECHECK_SECTION = "\nQuarantine re-check (scripts/pricing/quarantine.py):\n"


def heal_parser(monkeypatch: pytest.MonkeyPatch, slug: str) -> None:
    """SLUG's fetch comes back self-healed (a rewritten parser), as a
    quarantined provider's can; the summary then reports it if its fresh data
    stays."""
    fetch = refresh._fetch_all_providers

    def fetch_with_a_healed_parser() -> tuple[dict[str, ProviderPricingResult], list[tuple[str, str]]]:
        results, failures = fetch()
        if slug in results:
            results[slug].heal_diff = f"--- a/{slug}.py\n+++ b/{slug}.py\n"
        return results, failures

    monkeypatch.setattr(refresh, "_fetch_all_providers", fetch_with_a_healed_parser)


PUBLISHED_PRICING = {"prompt": "0.000003", "completion": "0.000004"}


def disable_a_published_route(run: dict[str, Any], *slugs: str) -> None:
    """Each of SLUGS's committed manifests marks one more model unroutable
    (routable: false), whose route the published snapshot still carries."""
    root = run["root"]
    snapshot = json.loads(refresh.SNAPSHOT_PATH.read_text())
    for slug in slugs:
        path = root / "provider_models" / f"{slug}.json"
        raw = json.loads(path.read_text())
        raw["models"].append({**raw["models"][0], "id": f"acme/{slug}-dark", "routable": False})
        path.write_text(json.dumps(raw, indent=1) + "\n")
        run["before"][path.relative_to(root)] = path.read_bytes()
        snapshot["models"].append({"id": f"acme/{slug}-dark", "pricing": PUBLISHED_PRICING, "endpoints": [
            {"tr_provider_slug": slug, "model_id": f"native/{slug}-dark", "tag": "dark", "pricing": PUBLISHED_PRICING}]})
    refresh.SNAPSHOT_PATH.write_text(json.dumps(snapshot))
    run["before"][refresh.SNAPSHOT_PATH.relative_to(root)] = refresh.SNAPSHOT_PATH.read_bytes()


def snapshot_ids(tree: dict[Path, bytes]) -> set[str]:
    return {row["id"] for row in json.loads(tree[Path(refresh.SNAPSHOT_PATH.name)])["models"]}


def test_a_quarantined_provider_whose_fresh_data_now_passes_is_lifted(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root = refresh_run["root"]
    state = recheckable_state(tmp_path / "quarantine.json",
                              ("good_c", ("tests/x.py::t",), timedelta(hours=1)),
                              ("good_b", (), timedelta(hours=1)))  # no recorded tests: held as before
    before_state = state.read_bytes()
    monkeypatch.setenv("TR_PRICE_QUARANTINE", str(state))
    record = lift_record(tmp_path, monkeypatch)
    # Two quarantines (on probation or not) count toward the majority rule.
    refresh_run["fetch_failures"].discard("bad_b")
    refresh_run["manifest_failures"] = set()
    seen: list[tuple[list[str], str, bool]] = []

    def check(tests: list[str]) -> quarantine.ProbeRun:
        # The check runs on the written snapshot, good_c's fresh data in it.
        manifest = json.loads((root / "provider_models/good_c.json").read_text())
        models = {row["id"] for row in json.loads(refresh.SNAPSHOT_PATH.read_text())["models"]}
        seen.append((tests, manifest["generated_at"], "acme/good_c" in models))
        return passed(tests)

    offline_pytest(monkeypatch, check)
    assert refresh.main([]) == 0

    assert seen == [(["tests/x.py::t"], "fresh", True)]
    assert json.loads((root / "provider_models/good_c.json").read_text())["generated_at"] == "fresh"
    assert "acme/good_c" in {row["id"] for row in json.loads(refresh.SNAPSHOT_PATH.read_text())["models"]}
    assert (root / "provider_models/good_b.json").read_bytes() == refresh_run["before"][Path("provider_models/good_b.json")]
    # The later steps no longer hold good_c; good_b stays. The state itself is
    # the workflow's to save (prune --lifted once the snapshot is published).
    assert [entry.slug for entry in quarantine.load_state(record)] == ["good_c"]
    assert state.read_bytes() == before_state
    assert set(quarantine.quarantined_providers()) == {"good_b"}
    out = capsys.readouterr().out
    assert "  good_c: lifted; its fresh data passes tests/x.py::t" in out
    assert "::notice title=Provider quarantine lifted::good_c" in out
    assert "good_c:\n    refresh failed: quarantined" not in out
    assert "  good_b:\n    refresh failed: quarantined: fixture reason" in out
    # Its fresh manifest stays, and the summary says so.
    assert "Supplemental provider manifests:\n" in out and "  good_c: refreshed\n" in out


@pytest.mark.parametrize("healed", [False, True])
@pytest.mark.parametrize("outcome", ["fails", "skips", "raises"])
def test_a_provider_whose_fresh_data_still_fails_ends_exactly_as_a_held_quarantine(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], outcome: str,
    healed: bool,
) -> None:
    refresh_run["fetch_failures"].discard("bad_b")
    if healed:  # its fresh parser goes with its fresh data, unreported
        heal_parser(monkeypatch, "good_c")
    code, held_tree, held_summary = held_quarantine_run(refresh_run, tmp_path, monkeypatch, capsys, "good_c")
    state = recheckable_state(tmp_path / "quarantine.json", ("good_c", ("tests/x.py::t",), timedelta(hours=1)))
    before_state = state.read_bytes()
    monkeypatch.setenv("TR_PRICE_QUARANTINE", str(state))
    record = lift_record(tmp_path, monkeypatch)

    def check(_tests: list[str]) -> quarantine.ProbeRun:
        if outcome == "raises":
            raise OSError("uv is missing")
        # A skip (the test needs a database this machine lacks) proves nothing.
        return {"fails": completed(1, {"tests/x.py::t": "failed"}),
                "skips": completed(0, {"tests/x.py::t": "skipped"})}[outcome]

    offline_pytest(monkeypatch, check)
    assert refresh.main([]) == code == 0
    assert tree_bytes(refresh_run["root"]) == held_tree
    assert state.read_bytes() == before_state and not record.exists()  # kept until it expires
    # The summary (commit message, held-price issue) is the held quarantine's,
    # word for word, plus the re-check's own line.
    out = capsys.readouterr().out
    summary, _, recheck = out.partition(RECHECK_SECTION)
    assert summary == held_summary
    until = quarantine.load_state(state)[0].until.isoformat()
    assert recheck == f"  good_c: kept until {until}; its recorded tests did not all run and pass on its fresh data\n"


def test_one_lift_leaves_the_entry_kept_beside_it(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root = refresh_run["root"]
    # Two quarantines plus two failures would be a strict majority of seven.
    refresh_run["fetch_failures"] = set()
    refresh_run["manifest_failures"] = set()
    state = recheckable_state(tmp_path / "quarantine.json",
                              ("good_b", ("tests/b.py::t",), timedelta(hours=1)),
                              ("good_c", ("tests/c.py::t",), timedelta(hours=1)))
    monkeypatch.setenv("TR_PRICE_QUARANTINE", str(state))
    record = lift_record(tmp_path, monkeypatch)
    runs = offline_pytest(monkeypatch, lambda tests: passed(tests) if tests == ["tests/b.py::t"]
                          else completed(1, {tests[0]: "failed"}))
    assert refresh.main([]) == 0
    assert runs == [["tests/b.py::t"], ["tests/c.py::t"]]
    assert [entry.slug for entry in quarantine.load_state(record)] == ["good_b"]
    assert set(quarantine.quarantined_providers()) == {"good_c"}
    assert json.loads((root / "provider_models/good_b.json").read_text())["generated_at"] == "fresh"
    assert (root / "provider_models/good_c.json").read_bytes() == refresh_run["before"][Path("provider_models/good_c.json")]
    out = capsys.readouterr().out
    assert "  good_c:\n    refresh failed: quarantined: fixture reason" in out
    assert "good_b:\n    refresh failed" not in out


# One diagnosis quarantined good_b and good_c together: each entry records
# every test that run saw fail.
SHARED_TESTS = ("tests/b.py::t", "tests/c.py::t")


def fresh_in_tree(root: Path, slug: str) -> bool:
    return json.loads((root / f"provider_models/{slug}.json").read_text())["generated_at"] == "fresh"


def test_a_repaired_provider_is_not_kept_by_a_broken_one_rechecked_beside_it(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    # good_b's data is repaired; good_c's still breaks one of the shared
    # tests. Checked together, good_c's failure kept good_b held on every
    # refresh until both expired. Each is checked with the other put back at
    # its committed state, so good_b is lifted and good_c kept.
    root = refresh_run["root"]
    refresh_run["fetch_failures"] = set()
    refresh_run["manifest_failures"] = set()
    state = recheckable_state(tmp_path / "quarantine.json", ("good_b", SHARED_TESTS, timedelta(hours=1)),
                              ("good_c", SHARED_TESTS, timedelta(hours=1)))
    monkeypatch.setenv("TR_PRICE_QUARANTINE", str(state))
    record = lift_record(tmp_path, monkeypatch)
    seen: list[tuple[bool, bool]] = []

    def check(tests: list[str]) -> quarantine.ProbeRun:
        assert tests == list(SHARED_TESTS)
        seen.append((fresh_in_tree(root, "good_b"), fresh_in_tree(root, "good_c")))
        return completed(1, {"tests/c.py::t": "failed"}) if fresh_in_tree(root, "good_c") else passed(tests)

    offline_pytest(monkeypatch, check)
    assert refresh.main([]) == 0
    # good_b's run had good_c put back, good_c's had good_b put back; the
    # snapshot as written is the one good_b passed on, so no third run.
    assert seen == [(True, False), (False, True)]
    assert [entry.slug for entry in quarantine.load_state(record)] == ["good_b"]
    assert set(quarantine.quarantined_providers()) == {"good_c"}
    assert fresh_in_tree(root, "good_b") and not fresh_in_tree(root, "good_c")
    assert (root / "provider_models/good_c.json").read_bytes() == refresh_run["before"][Path("provider_models/good_c.json")]
    out = capsys.readouterr().out
    assert "  good_b: lifted; its fresh data passes tests/b.py::t, tests/c.py::t" in out
    assert "  good_c:\n    refresh failed: quarantined: fixture reason" in out
    assert "  good_b: refreshed\n" in out and "  good_c: refreshed\n" not in out


@pytest.mark.parametrize("spike", [None, "good_d"])
def test_a_provider_put_back_beside_a_rechecked_one_keeps_the_routes_its_hold_keeps(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], spike: str | None,
) -> None:
    # As above, good_b's data is repaired and good_c's still breaks a shared
    # test. good_c's committed manifest also marks a published route
    # routable: false, and good_b's test needs the snapshot to carry it. The
    # hold that ends good_c's re-check keeps that route unless a price spike
    # is held too, so good_b runs with good_c put back exactly that way. Put
    # back by other rules (the route always dropped), good_b failed on a tree
    # no hold would leave, and stayed quarantined when there was no spike.
    root = refresh_run["root"]
    refresh_run["fetch_failures"] = set()
    refresh_run["manifest_failures"] = set()
    disable_a_published_route(refresh_run, "good_c")
    if spike:
        monkeypatch.setattr(refresh, "_spiking_results", spike_on(spike))
    code, held_tree, held_summary = held_quarantine_run(refresh_run, tmp_path, monkeypatch, capsys, "good_b", "good_c")
    assert ("acme/good_c-dark" in snapshot_ids(held_tree)) is (spike is None)
    state = recheckable_state(tmp_path / "quarantine.json", ("good_b", SHARED_TESTS, timedelta(hours=1)),
                              ("good_c", SHARED_TESTS, timedelta(hours=1)))
    monkeypatch.setenv("TR_PRICE_QUARANTINE", str(state))
    record = lift_record(tmp_path, monkeypatch)
    seen: list[tuple[bool, bool, bool]] = []

    def check(tests: list[str]) -> quarantine.ProbeRun:
        assert tests == list(SHARED_TESTS)
        dark = "acme/good_c-dark" in snapshot_now_ids()
        seen.append((fresh_in_tree(root, "good_b"), fresh_in_tree(root, "good_c"), dark))
        failed = {**({"tests/b.py::t": "failed"} if not dark else {}),
                  **({"tests/c.py::t": "failed"} if fresh_in_tree(root, "good_c") else {})}
        return completed(1, {**dict.fromkeys(tests, "passed"), **failed}) if failed else passed(tests)

    offline_pytest(monkeypatch, check)
    assert refresh.main([]) == code == 0
    if spike is None:
        # good_b passed with good_c put back as held, its route kept: the
        # snapshot as written, so no third run.
        assert seen == [(True, False, True), (False, True, False)]
        assert [entry.slug for entry in quarantine.load_state(record)] == ["good_b"]
        assert set(quarantine.quarantined_providers()) == {"good_c"}
        assert fresh_in_tree(root, "good_b") and not fresh_in_tree(root, "good_c")
        assert "acme/good_c-dark" in snapshot_now_ids()
        return
    # A spike hold drops the route, so good_b's test fails as it would on
    # that snapshot, and both end exactly as held.
    assert seen == [(True, False, False), (False, True, False)]
    assert not record.exists()
    assert tree_bytes(root) == held_tree
    summary, _, _recheck = capsys.readouterr().out.partition(RECHECK_SECTION)
    assert summary == held_summary


@pytest.mark.parametrize("limit", ["together", "time"])
def test_lifts_are_recorded_only_once_they_pass_together_on_the_snapshot_as_written(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], limit: str,
) -> None:
    # Each provider's fresh data passes its tests alone, but not together
    # (or no time is left to run them together): the snapshot as written was
    # never checked, so neither lift is recorded and both stay quarantined,
    # exactly as held.
    root = refresh_run["root"]
    refresh_run["fetch_failures"] = set()
    refresh_run["manifest_failures"] = set()
    code, held_tree, held_summary = held_quarantine_run(refresh_run, tmp_path, monkeypatch, capsys, "good_b", "good_c")
    state = recheckable_state(tmp_path / "quarantine.json", ("good_b", ("tests/b.py::t",), timedelta(hours=1)),
                              ("good_c", ("tests/c.py::t",), timedelta(hours=1)))
    monkeypatch.setenv("TR_PRICE_QUARANTINE", str(state))
    record = lift_record(tmp_path, monkeypatch)
    now = [1000.53125]
    if limit == "time":  # each run takes half of the re-check's time budget
        monkeypatch.setattr(refresh._QuarantineRecheck, "clock", staticmethod(lambda: now[0]))

    def check(tests: list[str]) -> quarantine.ProbeRun:
        now[0] += quarantine.RECHECK_BUDGET_SECONDS / 2
        both = fresh_in_tree(root, "good_b") and fresh_in_tree(root, "good_c")
        return completed(1, dict.fromkeys(tests, "failed")) if both else passed(tests)

    runs = offline_pytest(monkeypatch, check)
    assert refresh.main([]) == code == 0
    together = [["tests/b.py::t", "tests/c.py::t"]] if limit == "together" else []
    assert runs == [["tests/b.py::t"], ["tests/c.py::t"], *together]
    assert not record.exists()
    assert set(quarantine.quarantined_providers()) == {"good_b", "good_c"}
    assert tree_bytes(root) == held_tree
    summary, _, recheck = capsys.readouterr().out.partition(RECHECK_SECTION)
    assert summary == held_summary
    why = {"together": "the lifted providers' tests did not all run and pass together on the snapshot as written",
           "time": "no time was left to run the lifted providers' tests together on the snapshot as written"}[limit]
    until = quarantine.load_state(state)[0].until.isoformat()
    assert recheck == "".join(f"  {slug}: kept until {until}; its recorded tests passed, but {why}\n"
                              for slug in ("good_b", "good_c"))


def spike_on(slug: str) -> Any:
    """A _spiking_results that holds SLUG's fresh data once, like a 2x price
    (never a stale recovery, which is no fresh price)."""
    def spiking(
        _baseline: Path, results: dict[str, Any], held: dict[str, list[str]], _rises: object,
    ) -> dict[str, list[str]]:
        result = results.get(slug)
        fresh = result is not None and not result.source.startswith("stale_") and slug not in held
        return {slug: [f"acme/{slug} [{slug}::acme/{slug}]"]} if fresh else {}
    return spiking


def keep_bad_a_inexactly(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every hold keep bad_a's published region-b route on acme/shared
    inexactly (its cached price changed), as only a defect would."""
    keep = refresh._keep_failed_snapshot_routes

    def keep_inexactly(merged: dict[str, Any], published: dict[str, Any], failed: dict[str, list[str]],
                       *, disabled_routes: set[str] | None = None) -> dict[str, str]:
        held = keep(merged, published, failed, disabled_routes=disabled_routes)
        for row in merged["models"]:
            row["endpoints"] = [
                {**endpoint, "pricing": {**endpoint["pricing"], "input_cache_read": "0.0000009"}}
                if endpoint["tr_provider_slug"] == "bad_a" and endpoint.get("tag") == "region-b" else endpoint
                for endpoint in row["endpoints"]]
        return held

    monkeypatch.setattr(refresh, "_keep_failed_snapshot_routes", keep_inexactly)


@pytest.mark.parametrize("spike", [None, "good_b"])
def test_a_quarantine_recheck_runs_on_the_tree_the_hold_repair_leaves(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spike: str | None,
) -> None:
    # bad_a's fetch failed, so its published routes on acme/shared are held,
    # and here the hold keeps one of them inexactly (its cached price
    # changed). The endpoint guard repairs that by keeping acme/shared's
    # committed row. good_a, also on acme/shared, is on probation: its
    # recorded tests must run on the tree the repair leaves, the one its
    # lift is recorded for. They ran before the repair, on the damaged row,
    # and the lift was recorded for a tree the repair then changed. With a
    # spike (good_b), the re-check runs on the tree the spike loop rewrote,
    # so the repair must follow that rewrite too.
    refresh_run["fetch_failures"].discard("bad_b")
    keep_bad_a_inexactly(monkeypatch)
    if spike:
        monkeypatch.setattr(refresh, "_spiking_results", spike_on(spike))
    monkeypatch.setenv("TR_PRICE_QUARANTINE", str(recheckable_state(
        tmp_path / "quarantine.json", ("good_a", ("tests/x.py::t",), timedelta(hours=1)))))
    record = lift_record(tmp_path, monkeypatch)
    committed = next(row for row in refresh_run["published"]["models"] if row["id"] == "acme/shared")
    seen: list[dict[str, Any]] = []

    def check(tests: list[str]) -> quarantine.ProbeRun:
        rows = json.loads(refresh.SNAPSHOT_PATH.read_text())["models"]
        seen.append(next(row for row in rows if row["id"] == "acme/shared"))
        return passed(tests)

    offline_pytest(monkeypatch, check)
    assert refresh.main([]) == 0
    assert seen == [committed]
    assert [entry.slug for entry in quarantine.load_state(record)] == ["good_a"]
    rows = json.loads(refresh.SNAPSHOT_PATH.read_text())["models"]
    assert next(row for row in rows if row["id"] == "acme/shared") == committed


@pytest.mark.parametrize("spike", [False, True])
def test_a_provider_put_back_for_a_probe_is_repaired_as_its_hold_would_be(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spike: bool,
) -> None:
    # A probe (a diagnosis, or a re-check with others on probation) puts
    # bad_a back as its hold would leave it (quarantine.restore_providers).
    # Here that hold keeps bad_a's published region-b route inexactly, and
    # the endpoint guard repairs it by keeping acme/shared's committed row,
    # exactly as the refresh's own hold does. Without the repair the probe
    # ran on a tree no hold leaves.
    baseline = published_baseline(refresh_run, tmp_path)
    assert refresh.main([]) == 0
    committed = next(row for row in refresh_run["published"]["models"] if row["id"] == "acme/shared")
    keep_bad_a_inexactly(monkeypatch)
    quarantine.restore_providers(baseline, ["bad_a"], spike=spike)
    rows = json.loads(refresh.SNAPSHOT_PATH.read_text())["models"]
    assert next(row for row in rows if row["id"] == "acme/shared") == committed
    assert not refresh._held_routes_changed(baseline, {"bad_a": ["quarantine probe"]})
    shutil.rmtree(baseline)


@pytest.mark.parametrize("case, slug", [
    ("spike", "good_c"),  # a spike holds its fresh data
    ("manifest_rejected", "good_c"),  # rejected, recovered from its committed manifest
    ("manifest_rejected", "bad_c"),  # rejected, with no committed price to recover
])
def test_a_probation_provider_without_fresh_data_is_neither_rechecked_nor_lifted(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str, slug: str,
) -> None:
    refresh_run["fetch_failures"].discard("bad_b")
    if case == "spike":
        monkeypatch.setattr(refresh, "_spiking_results", spike_on(slug))
    else:
        refresh_run["manifest_failures"].add(slug)
    reference = held_quarantine_run(refresh_run, tmp_path, monkeypatch, capsys, slug)
    state = recheckable_state(tmp_path / "quarantine.json", (slug, ("tests/x.py::t",), timedelta(hours=1)))
    monkeypatch.setenv("TR_PRICE_QUARANTINE", str(state))
    record = lift_record(tmp_path, monkeypatch)
    runs = offline_pytest(monkeypatch, passed)
    assert refresh.main([]) == 0
    assert runs == [] and not record.exists()
    assert set(quarantine.quarantined_providers()) == {slug}
    assert (0, tree_bytes(refresh_run["root"]), capsys.readouterr().out) == reference


def test_the_recheck_runs_after_the_spike_holds_settle(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = refresh_run["root"]
    refresh_run["fetch_failures"].discard("bad_b")
    monkeypatch.setattr(refresh, "_spiking_results", spike_on("good_b"))
    monkeypatch.setenv("TR_PRICE_QUARANTINE", str(recheckable_state(
        tmp_path / "quarantine.json", ("good_c", ("tests/x.py::t",), timedelta(hours=1)))))
    lift_record(tmp_path, monkeypatch)
    seen: list[str] = []

    def check(tests: list[str]) -> quarantine.ProbeRun:
        seen.append(json.loads((root / "provider_models/good_b.json").read_text())["generated_at"])
        return passed(tests)

    offline_pytest(monkeypatch, check)
    assert refresh.main([]) == 0
    # The tests ran on the tree this run publishes: good_b already back at its
    # committed manifest, not on its spiking fresh data.
    assert seen == ["old"]


def test_a_lifted_provider_that_spikes_later_stays_quarantined_and_the_loop_ends(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    # good_b's re-check fails (kept) and good_c's passes. Only once good_b is
    # settled back to its committed state does the rewritten snapshot make
    # good_c's fresh data spike. Its fresh data then never reaches the
    # snapshot, so its lift is not recorded (the later steps, the published
    # state and the summary would otherwise take it as lifted and refreshed):
    # it ends exactly as a held quarantine, and the loop still ends.
    refresh_run["fetch_failures"] = set()
    refresh_run["manifest_failures"] = set()
    checks: list[str] = []

    def fresh(results: dict[str, Any], slug: str) -> bool:
        result = results.get(slug)
        return result is not None and not result.source.startswith("stale_")

    def spiking(
        _baseline: Path, results: dict[str, Any], held: dict[str, list[str]], _rises: object,
    ) -> dict[str, list[str]]:
        checks.append("check")
        assert len(checks) < 10, "the spike-hold loop never ends"
        if not fresh(results, "good_b") and fresh(results, "good_c") and "good_c" not in held:
            return {"good_c": ["acme/good_c [good_c::acme/good_c]"]}
        return {}

    monkeypatch.setattr(refresh, "_spiking_results", spiking)
    code, held_tree, held_summary = held_quarantine_run(refresh_run, tmp_path, monkeypatch, capsys, "good_b", "good_c")
    checks.clear()
    state = recheckable_state(tmp_path / "quarantine.json",
                              ("good_b", ("tests/b.py::t",), timedelta(hours=1)),
                              ("good_c", ("tests/c.py::t",), timedelta(hours=1)))
    monkeypatch.setenv("TR_PRICE_QUARANTINE", str(state))
    record = lift_record(tmp_path, monkeypatch)
    runs = offline_pytest(monkeypatch, lambda tests: passed(tests) if tests == ["tests/c.py::t"]
                          else completed(1, {tests[0]: "failed"}))
    assert refresh.main([]) == code == 0
    assert runs == [["tests/b.py::t"], ["tests/c.py::t"]]
    assert len(checks) == 3  # nothing; good_c spikes once good_b is settled; nothing left
    assert not record.exists()
    assert set(quarantine.quarantined_providers()) == {"good_b", "good_c"}
    assert tree_bytes(refresh_run["root"]) == held_tree
    out = capsys.readouterr().out
    summary, _, recheck = out.partition(RECHECK_SECTION)
    # No "good_c: refreshed" manifest note, no lift notice: the summary is the
    # held quarantine's, word for word.
    assert summary == held_summary
    until = quarantine.load_state(state)[0].until.isoformat()
    assert recheck == (f"  good_b: kept until {until}; its recorded tests did not all run and pass on its fresh data\n"
                       f"  good_c: kept until {until}; its recorded tests passed, but its fresh data then spiked\n")


def test_no_lift_is_recorded_when_the_refresh_fails_after_the_recheck(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    refresh_run["fetch_failures"].discard("bad_b")
    monkeypatch.setenv("TR_PRICE_QUARANTINE", str(recheckable_state(
        tmp_path / "quarantine.json", ("good_c", ("tests/x.py::t",), timedelta(hours=1)))))
    record = lift_record(tmp_path, monkeypatch)
    runs = offline_pytest(monkeypatch, passed)
    # The held providers cannot be kept exactly: nothing is published.
    monkeypatch.setattr(refresh, "_held_routes_changed", lambda _baseline, _held: ["acme/x [bad_a::x]"])
    assert refresh.main([]) == 1
    assert runs == [["tests/x.py::t"]]  # it passed, yet the run failed
    assert not record.exists()
    assert set(quarantine.quarantined_providers()) == {"good_c"}


@pytest.mark.parametrize("healed", [False, True])
def test_a_probation_provider_counts_toward_the_majority_failure_rule(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], healed: bool,
) -> None:
    # bad_a and bad_b fail to fetch and bad_c's manifest is rejected; a fourth,
    # quarantined provider makes a strict majority of seven, as it always has.
    if healed:  # its self-healed parser is not reported as this run's
        heal_parser(monkeypatch, "good_c")
    reference = held_quarantine_run(refresh_run, tmp_path, monkeypatch, capsys, "good_c")
    assert reference[0] == 1
    monkeypatch.setenv("TR_PRICE_QUARANTINE", str(recheckable_state(
        tmp_path / "quarantine.json", ("good_c", ("tests/x.py::t",), timedelta(hours=1)))))
    record = lift_record(tmp_path, monkeypatch)
    runs = offline_pytest(monkeypatch, passed)
    assert (refresh.main([]), tree_bytes(refresh_run["root"]), capsys.readouterr().out) == reference
    assert runs == [] and not record.exists()


def test_without_a_lift_record_a_quarantine_with_tests_is_held_as_before(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    # A lift could not be recorded, so nothing goes on probation: no fresh
    # data written, no re-check run.
    refresh_run["fetch_failures"].discard("bad_b")
    monkeypatch.delenv("TR_PRICE_QUARANTINE_LIFTED", raising=False)
    reference = held_quarantine_run(refresh_run, tmp_path, monkeypatch, capsys, "good_c")
    monkeypatch.setenv("TR_PRICE_QUARANTINE", str(recheckable_state(
        tmp_path / "quarantine.json", ("good_c", ("tests/x.py::t",), timedelta(hours=1)))))
    runs = offline_pytest(monkeypatch, passed)
    assert (refresh.main([]), tree_bytes(refresh_run["root"]), capsys.readouterr().out) == reference
    assert runs == [] and set(quarantine.quarantined_providers()) == {"good_c"}


@pytest.mark.parametrize("fault", ["record_unset", "record_unwritable", "record_fails_at_close"])
def test_a_lift_that_cannot_be_recorded_keeps_the_provider_exactly_as_held(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], fault: str,
) -> None:
    # Its tests pass on its fresh data, but every later step still holds a
    # provider whose lift is not recorded: it ends as a held quarantine. A
    # record whose write fails only at its close must not name it either.
    refresh_run["fetch_failures"].discard("bad_b")
    code, held_tree, held_summary = held_quarantine_run(refresh_run, tmp_path, monkeypatch, capsys, "good_c")
    state = recheckable_state(tmp_path / "quarantine.json", ("good_c", ("tests/x.py::t",), timedelta(hours=1)))
    monkeypatch.setenv("TR_PRICE_QUARANTINE", str(state))
    record = lift_record(tmp_path, monkeypatch)
    if fault == "record_unwritable":
        record = tmp_path / "missing" / "lifted.json"
        monkeypatch.setenv("TR_PRICE_QUARANTINE_LIFTED", str(record))
    if fault == "record_fails_at_close":
        record_lift = refresh.lift_quarantine

        def lift_failing_at_close(entries: list[quarantine.Entry]) -> None:
            with writes_fail_on_close(monkeypatch):
                record_lift(entries)

        monkeypatch.setattr(refresh, "lift_quarantine", lift_failing_at_close)

    def check(tests: list[str]) -> quarantine.ProbeRun:
        if fault == "record_unset":  # gone by the time the lift is recorded
            monkeypatch.delenv("TR_PRICE_QUARANTINE_LIFTED")
        return passed(tests)

    runs = offline_pytest(monkeypatch, check)
    assert refresh.main([]) == code == 0
    assert runs == [["tests/x.py::t"]]
    assert tree_bytes(refresh_run["root"]) == held_tree
    assert not record.exists()
    assert set(quarantine.quarantined_providers()) == {"good_c"}
    out = capsys.readouterr().out
    summary, _, recheck = out.partition(RECHECK_SECTION)
    assert summary == held_summary
    until = quarantine.load_state(state)[0].until.isoformat()
    assert recheck == f"  good_c: kept until {until}; its recorded tests passed, but the lift could not be recorded\n"


@pytest.mark.parametrize("spike", [None, "good_b"])
def test_a_kept_probation_provider_keeps_published_routes_already_disabled_as_before(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], spike: str | None,
) -> None:
    # good_c (on probation) and bad_a (failed) each have a published route
    # their committed manifest marks routable: false. A held quarantine keeps
    # both; only a genuine spike hold drops routes already disabled.
    refresh_run["fetch_failures"].discard("bad_b")
    disable_a_published_route(refresh_run, "good_c", "bad_a")
    if spike:
        monkeypatch.setattr(refresh, "_spiking_results", spike_on(spike))
    code, held_tree, held_summary = held_quarantine_run(refresh_run, tmp_path, monkeypatch, capsys, "good_c")
    dark = {"acme/good_c-dark", "acme/bad_a-dark"}
    assert (dark <= snapshot_ids(held_tree)) is (spike is None)
    state = recheckable_state(tmp_path / "quarantine.json", ("good_c", ("tests/x.py::t",), timedelta(hours=1)))
    monkeypatch.setenv("TR_PRICE_QUARANTINE", str(state))
    lift_record(tmp_path, monkeypatch)
    runs = offline_pytest(monkeypatch, lambda tests: completed(1, dict.fromkeys(tests, "failed")))
    assert refresh.main([]) == code == 0
    assert runs == [["tests/x.py::t"]]
    assert tree_bytes(refresh_run["root"]) == held_tree
    summary, _, _recheck = capsys.readouterr().out.partition(RECHECK_SECTION)
    assert summary == held_summary


def test_rechecks_are_bounded_and_need_fresh_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tests = ("tests/x.py::t",)
    monkeypatch.setenv("TR_PRICE_QUARANTINE", str(recheckable_state(
        tmp_path / "quarantine.json",
        *((slug, tests, timedelta(hours=1)) for slug in ("a", "b", "c", "d", "e")),
        ("f", tests, -timedelta(hours=1)),  # expired: refreshed as before, never re-checked
        ("g", (), timedelta(hours=1)),  # no recorded tests: held as before
    )))
    monkeypatch.setattr(refresh, "PROVIDER_SLUGS", tuple("abcdefgh"))
    record = lift_record(tmp_path, monkeypatch)

    def fetched() -> dict[str, ProviderPricingResult]:
        # a failed to fetch: no fresh data to check.
        return {slug: ProviderPricingResult(slug=slug, source="api", prices={}) for slug in "bcdefgh"}

    results, failures = fetched(), [("a", "fetch failed")]
    probation = refresh._apply_quarantine(results, failures, recheck=True)
    assert sorted(probation) == ["b", "c", "d"] and quarantine.MAX_RECHECKS == 3
    assert sorted(results) == ["b", "c", "d", "f", "h"]
    assert sorted(failures) == [(slug, "quarantined: fixture reason") for slug in "aeg"]
    results, failures = fetched(), [("a", "fetch failed")]
    assert refresh._apply_quarantine(results, failures) == {}
    assert sorted(results) == ["f", "h"]
    # Without a record for its lifts, nothing goes on probation: a lift that
    # could not be recorded would be held anyway.
    monkeypatch.delenv("TR_PRICE_QUARANTINE_LIFTED")
    results, failures = fetched(), [("a", "fetch failed")]
    assert refresh._apply_quarantine(results, failures, recheck=True) == {}
    assert sorted(results) == ["f", "h"]
    assert not record.exists()


def test_a_summary_only_refresh_rechecks_nothing_and_reports_the_quarantine_as_before(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    refresh_run["fetch_failures"].discard("bad_b")
    reference = held_quarantine_run(refresh_run, tmp_path, monkeypatch, capsys, "good_c", argv=("--summary-only",))
    state = recheckable_state(tmp_path / "quarantine.json", ("good_c", ("tests/x.py::t",), timedelta(hours=1)))
    before_state = state.read_bytes()
    monkeypatch.setenv("TR_PRICE_QUARANTINE", str(state))
    record = lift_record(tmp_path, monkeypatch)
    runs = offline_pytest(monkeypatch, passed)
    assert (refresh.main(["--summary-only"]), tree_bytes(refresh_run["root"]), capsys.readouterr().out) == reference
    assert runs == [] and not record.exists() and state.read_bytes() == before_state


# --- workflow wiring ---------------------------------------------------------

def workflow_steps() -> list[dict[str, Any]]:
    import yaml

    workflow = yaml.safe_load((Path(__file__).resolve().parents[1] / ".github/workflows/refresh-prices.yml").read_text())
    return workflow["jobs"]["refresh"]["steps"]


def step(steps: list[dict[str, Any]], name: str) -> dict[str, Any]:
    return next(item for item in steps if item.get("name") == name)


def test_the_refresh_reads_the_quarantine_before_any_provider_refresh() -> None:
    steps = workflow_steps()
    load = step(steps, "Load provider quarantine")
    refresh_step = step(steps, "Refresh provider-direct prices (with self-heal)")
    assert steps.index(load) < steps.index(refresh_step)
    # A broken load never blocks prices; it points the refresh at an empty state.
    assert load["continue-on-error"] is True
    run = load["run"]
    # The time limits count from the job's first step, not from here.
    assert 'echo "REFRESH_STARTED_UPTIME=${uptime}" >> "$GITHUB_ENV"' in steps[0]["run"]
    assert "REFRESH_STARTED_UPTIME" not in run
    assert run.index('echo "TR_PRICE_QUARANTINE=/tmp/price-quarantine.json" >> "$GITHUB_ENV"') < run.index("gh run")
    # Where refresh.py records its lifts (absent: nothing lifted).
    assert run.index('echo "TR_PRICE_QUARANTINE_LIFTED=/tmp/price-quarantine-lifted.json" >> "$GITHUB_ENV"') < run.index("gh run")
    assert "printf '{\"quarantined\": []}\\n' > /tmp/price-quarantine.json" in run
    assert "-n price-quarantine" in run and ".workflow_run.id != ${GITHUB_RUN_ID}" in run
    # A state lost to a transient artifact failure would refresh a quarantined
    # provider again: the download is retried before the empty state stands.
    assert run.index("for attempt in 1 2 3; do") < run.index("-n price-quarantine")
    # The price rises that wait travel with it (scripts/pricing/price_rises.py).
    assert run.index('echo "TR_PRICE_RISES=/tmp/price-rises" >> "$GITHUB_ENV"') < run.index("gh run")
    # Only the newest artifact: no fallback that could revive a quarantine.
    assert "sort_by(.created_at) | last" in run and "for run in" not in run
    # Only this workflow's own scheduled or dispatched runs on main may write it.
    assert ('select(.headBranch == "main" and (.event == "schedule" or .event == "workflow_dispatch"))'
            in run and '--workflow refresh-prices.yml' in run)
    assert r"\$trusted | index(\$id)" in run
    assert 'echo "TR_PRICE_QUARANTINE_AT=$(date -u +%Y-%m-%dT%H:%M:%S+00:00)" >> "$GITHUB_ENV"' in run


def test_quarantine_runs_only_after_a_failed_snapshot_ci_and_resaves_state() -> None:
    steps = workflow_steps()
    names = [item.get("name") for item in steps]
    publication = names.index("Commit, verify, and push if changed")
    diagnose = step(steps, "Quarantine providers that failed snapshot CI")
    prune = step(steps, "Keep the active provider quarantine")
    save = step(steps, "Save the provider quarantine for the next run")
    recompute = step(steps, "Recompute without the quarantined providers")
    assert publication < steps.index(diagnose) < steps.index(prune) < steps.index(save) < steps.index(recompute)
    assert diagnose["if"] == "failure() && steps.publication.outputs.snapshot_ci_failed != ''"
    # The tree CI ran, its parent as the published baseline, offline probes.
    assert diagnose["run"].index("git reset -q --hard HEAD") < diagnose["run"].index("quarantine diagnose")
    assert "git archive HEAD^" in diagnose["run"]
    assert "-p 'test-failures-*'" in diagnose["run"]
    # Artifact downloads can fail for hours (2026-12-04): retried, then the
    # failed tests in the CI logs are added, before the diagnosis reads them.
    run = diagnose["run"]
    assert run.index("for attempt in 1 2 3") < run.index("gh run download")
    assert run.index('if [ "${downloaded}" != 1 ]') < run.index("--log-failed")
    assert run.index("--log-failed") < run.index("quarantine failures-from-log") < run.index("quarantine diagnose")
    assert "snapshot-ci-failures/from-logs/failures.json" in run
    # Every probe is measured here; nothing is taken from the publication
    # step's reproduction. The state it reads is the loaded one, lifts aside.
    assert "--reproduced" not in run and "--state /tmp/price-quarantine.json" in run
    assert diagnose["timeout-minutes"] <= 45
    for kept in (prune, save):
        assert kept["if"] == "always()" and kept["continue-on-error"] is True
    assert save["with"]["name"] == "price-quarantine"
    assert recompute["if"] == "always() && steps.quarantine.outputs.quarantined == 'true'"
    assert recompute["run"].startswith("gh workflow run refresh-prices.yml --ref main")


@pytest.mark.parametrize(("rises", "attempt", "refreshed"), [
    (True, 1, "success"), (True, 2, "success"), (False, 1, "success"), (True, 1, "failure"), (True, 1, "skipped"),
], ids=["rises", "rerun", "none", "failed", "skipped"])
def test_the_waiting_price_rises_travel_with_the_quarantine_to_the_next_run(
    tmp_path: Path, rises: bool, attempt: int, refreshed: str,
) -> None:
    steps = workflow_steps()
    assert step(steps, "Keep the active provider quarantine")["env"]["REFRESHED"] == "${{ steps.provider_prices.outcome }}"
    assert step(steps, "Refresh provider-direct prices (with self-heal)")["id"] == "provider_prices"
    keep, save = (step(steps, name)["run" if name.startswith("Keep") else "with"] for name in (
        "Keep the active provider quarantine", "Save the provider quarantine for the next run"))
    load = step(steps, "Load provider quarantine")["run"]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "uv").write_text("#!/bin/sh\n")
    # The artifact holds the saved files, whichever there are, without their directory.
    (bin_dir / "gh").write_text(
        '#!/bin/sh\ncase "$*" in *"run download"*) cp -R "$SAVED" "$PREVIOUS" ;; *artifacts*) echo 7 ;; *) cat "$RUNS" ;; esac\n')
    (bin_dir / "timeout").write_text('#!/bin/sh\nshift; exec "$@"\n')
    (bin_dir / "date").write_text("#!/bin/sh\necho 2026-12-29T12:40:00Z\n")
    for name in ("uv", "gh", "timeout", "date"):
        (bin_dir / name).chmod(0o700)
    (tmp_path / "runs").write_text(json.dumps([{**listed(8)[0], "attempt": attempt}, *listed(7)]))

    def bash(script: str, root: Path, **env: str) -> None:
        subprocess.run([BASHES[0], "-c", script.replace("/tmp/", f"{root}/")], check=True, timeout=240,  # noqa: S603, S108
                       env={"PATH": f"{bin_dir}:/usr/bin:/bin", "GITHUB_ENV": str(root / "env"), "GITHUB_RUN_ID": "8",
                            "GITHUB_REPOSITORY": "o/r", "GITHUB_STEP_SUMMARY": str(root / "summary"), "RUNS": str(tmp_path / "runs"), "PUBLISHED": "",
                            "ACCEPTED_SHA": "", "ACCEPTED_CI": "", **env})

    first, second = tmp_path / "first", tmp_path / "second"
    (first / "price-rises").mkdir(parents=True)
    second.mkdir()
    if rises:
        (first / "price-rises/pending.json").write_text("[1]")
    bash(keep, first, REFRESHED=refreshed)
    rises = rises and refreshed == "success"
    saved = [Path(line.replace("/tmp", str(first), 1)) for line in save["path"].split()]  # noqa: S108
    assert {path.parent for path in saved} == {first / "price-quarantine-save"}
    assert [path.name for path in saved if path.exists()] == ["price-rises.json"] * rises
    (first / "price-quarantine-save/price-quarantine.json").write_text('{"quarantined": []}')
    bash(load, second, GITHUB_RUN_ATTEMPT=str(attempt), SAVED=str(first / "price-quarantine-save"), PREVIOUS=str(second / "price-quarantine-previous"))
    pending = second / "price-rises/pending.json"
    # A run's second attempt starts without them.
    assert pending.exists() is (rises and attempt == 1) and (not pending.exists() or pending.read_text() == "[1]")


def listed(*run_ids: int) -> list[dict[str, object]]:
    return [{"databaseId": run_id, "attempt": 1, "event": "schedule", "headBranch": "main"} for run_id in run_ids]


# Newer than any listed run, and never trusted.
UNTRUSTED = [{"databaseId": 91, "attempt": 1, "event": "schedule", "headBranch": "side"},
             {"databaseId": 92, "attempt": 1, "event": "push", "headBranch": "main"}]


@pytest.mark.parametrize(("attempt", "listings", "sleeps", "trusted"), [
    (1, [listed(8, 7)], [], "[8,7]"),
    # A rerun keeps its id: a listing from before it shows the first attempt, and lacks later runs.
    (2, [listed(8, 7), [*listed(9), {**listed(8)[0], "attempt": 2}, *listed(7)]], ["10"], "[9,8,7]"),
    # A rerun of a run from before the newest 100: only newer ones are listed.
    (2, [listed(10, 9)], [], "[10,9]"),
    # Nothing at all, then a failed call, then without the newest runs, then up to date.
    (1, [[], None, listed(5), listed(8, 7, 5)], ["10", "20", "30"], "[8,7,5]"),
    # Another run's id that contains this one's is not this run.
    (1, [listed(80, 18, 7), listed(8, 7)], ["10"], "[8,7]"),
    # Dispatched from another branch: listed, so up to date, but not trusted.
    (1, [[{**listed(8)[0], "event": "workflow_dispatch", "headBranch": "side"}, *listed(7)]], [], "[7]"),
    # Never up to date: an older state is not used, although one is there.
    (1, [listed(5)], ["10", "20", "30", "0"], None),
    (1, [None], ["10", "20", "30", "0"], None),
], ids=["current", "rerun", "old-rerun", "stale", "other-ids", "side-branch", "always-stale", "always-failed"])
def test_a_run_listing_without_this_very_run_is_asked_again(
    tmp_path: Path, attempt: int, listings: list[list[dict[str, object]] | None], sleeps: list[str], trusted: str | None,
) -> None:
    """GitHub's run listing was out of date for half an hour on 2026-12-30."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for number in range(1, 5):
        rows = listings[min(number, len(listings)) - 1]
        if rows is not None:  # None: the call fails
            (tmp_path / f"rows-{number}").write_text(json.dumps([*UNTRUSTED, *rows] if rows else []))
    scripts = {
        "uv": "",
        "date": "echo 2026-12-29T12:40:00Z",
        "sleep": f'echo "$1" >> "{tmp_path}/sleeps"',
        # Like gh, it prints only the fields that --json names. No saved
        # state is found, so nothing is downloaded.
        "gh": f"""
case "$*" in
  "run list "*)
    echo "$*" >> "{tmp_path}/lists"
    fields=$(echo "$*" | sed 's/.*--json //; s/ .*//')
    exec jq -c --arg fields "$fields" 'map(with_entries(select(.key as $key | $fields | split(",") | index($key))))' \
      "{tmp_path}/rows-$(wc -l < "{tmp_path}/lists" | tr -d ' ')" ;;
  *artifacts*) for filter; do :; done; echo "$filter" > "{tmp_path}/artifact-filter" ;;
  *) exit 1 ;;
esac""",
    }
    for name, body in scripts.items():
        (bin_dir / name).write_text(f"#!/bin/sh\n{body}\n")
        (bin_dir / name).chmod(0o700)
    result = subprocess.run(  # noqa: S603
        [BASHES[0], "-c", step(workflow_steps(), "Load provider quarantine")["run"].replace("/tmp/", f"{tmp_path}/")],  # noqa: S108
        check=False, timeout=240, capture_output=True, text=True,
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "GITHUB_ENV": str(tmp_path / "env"), "GITHUB_RUN_ID": "8",
             "GITHUB_REPOSITORY": "o/r", "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"), "GITHUB_RUN_ATTEMPT": str(attempt)})
    # GitHub filters nothing: its filtered listings are the ones that lag.
    asked = (tmp_path / "lists").read_text().splitlines()
    assert not any(flag in asked[0] for flag in ("--branch", "--status", "--commit", "--event"))
    slept = tmp_path / "sleeps"
    assert (slept.read_text().split() if slept.exists() else []) == sleeps
    artifacts = tmp_path / "artifact-filter"
    if trusted is None:
        assert result.returncode != 0 and len(asked) == 4 and not artifacts.exists()
        assert "::warning title=Quarantine state unreadable::" in result.stdout
        # The step may fail (continue-on-error): the refresh then reads this empty state.
        assert json.loads((tmp_path / "price-quarantine.json").read_text()) == {"quarantined": []}
        assert not (tmp_path / "price-rises").exists()
    else:
        assert result.returncode == 0, result.stderr
        assert artifacts.read_text().startswith(f"{trusted} as $trusted | ")
        assert "::warning" not in result.stdout


def test_the_price_gate_reads_the_rises_the_refresh_confirmed() -> None:
    steps = workflow_steps()
    gate = step(steps, "Sanity-check for price spikes + record deltas")
    assert steps.index(step(steps, "Refresh provider-direct prices (with self-heal)")) < steps.index(gate)
    assert "--confirmed-rises /tmp/price-rises/confirmed.json \\\n" in gate["run"]  # noqa: S108


def test_the_diagnosis_reads_the_spike_holds_the_refresh_recorded() -> None:
    steps = workflow_steps()
    record = step(steps, "Refresh provider-direct prices (with self-heal)")["env"]["TR_PRICE_SPIKE_HOLDS"]
    assert record == "/tmp/price-spike-holds.json"  # noqa: S108 -- the workflow's own scratch path
    assert f"--spike-holds {record} " in step(steps, "Quarantine providers that failed snapshot CI")["run"]


def test_the_publication_step_reproduces_a_failure_before_rerunning_it() -> None:
    # Behaviour is tested on the real step in tests/test_refresh_workflow_dispatch.py;
    # this holds the wiring to quarantine.py and to the quarantine step.
    run = step(workflow_steps(), "Commit, verify, and push if changed")["run"]
    function = run[run.index("failure_reproduces() {"):]
    function = function[:function.index("\n}\n")]
    # Exactly the tree the CI run tested and the files only the published
    # tree has, then the reproduction's own checks, the whole call bounded in
    # time (SIGKILL 30 s after its SIGTERM), then the tree put back at the
    # tested SHA, those files removed, and everything checked, every git
    # command's own failure included, however the call ended: a tree that is
    # not exactly that stops the job (exit, not return).
    order = ["git reset -q --hard HEAD || return 1",
             'deleted=$(git diff --no-renames --name-only --diff-filter=D "${SNAPSHOT_SHA}^" "${SNAPSHOT_SHA}")'
             " || return 1",
             "timeout -k 30 1200 uv run python -m scripts.pricing.quarantine reproduce",
             '--repo "${GITHUB_REPOSITORY}" --ci-run "$1" --sha "${SNAPSHOT_SHA}" || rc=$?',
             'git reset -q --hard "${SNAPSHOT_SHA}" || restored=""',
             'git clean -fqx -- "${published_only[@]}" || restored=""',
             'if ! leftover=$(git status --porcelain --untracked-files=all --ignored -- "${published_only[@]}")'
             " || \\",
             '[ -n "${leftover}" ]; then',
             'restored=""',
             'if ! head=$(git rev-parse HEAD) || [ "${head}" != "${SNAPSHOT_SHA}" ]; then restored=""; fi',
             'if ! tree_status=$(git status --porcelain --untracked-files=no) || [ -n "${tree_status}" ]; then',
             'restored=""',
             'if [ -z "${restored}" ]; then',
             "stopping without publishing\"\n    exit 1\n",
             'return "${rc}"']
    at = 0
    for line in order:
        at = function.index(line, at) + len(line)
    assert function.rstrip().endswith('return "${rc}"')
    first_failure = run.index('if [ -n "${ci_red}" ] && [ -z "${ci_rerun_attempt}" ]; then')
    assert first_failure < run.index('if [ -z "${base_only}" ] && failure_reproduces "${ci_run_id}"; then') < run.index(
        'gh run rerun "${ci_run_id}" --failed')
    assert run.count("failure_reproduces ") == 1


# Every bash at hand, the system's own too: macOS's /bin/bash is 3.2, whose
# set -u calls an empty array's "${a[@]}" unbound (fixed in Bash 4.4).
BASHES = sorted({path for path in (shutil.which("bash"), "/bin/bash") if path and Path(path).exists()})


@pytest.mark.parametrize("bash", BASHES)
@pytest.mark.parametrize("published, diagnosed, accepted, outcome, lifted", [
    ("true", False, "", "skipped", True),  # exact publication or no changes
    ("true", False, "carried", "success", True),
    ("true", False, "carried", "failure", False),
    ("true", False, "carried", "cancelled", False),
    ("true", False, "carried", "skipped", False),
    ("", False, "", "skipped", False),  # failed after refresh.py
    ("", True, "", "skipped", False),  # failed snapshot CI: keep diagnosis
])
def test_a_lift_is_saved_for_the_next_run_only_when_this_runs_snapshot_was_published(
    tmp_path: Path, published: str, diagnosed: bool, accepted: str, outcome: str, lifted: bool, bash: str,
) -> None:
    keep = step(workflow_steps(), "Keep the active provider quarantine")
    assert keep["env"]["PUBLISHED"] == "${{ steps.publication.outputs.validated }}"
    assert step(workflow_steps(), "Wait for the accepted snapshot's own CI run")["id"] == "accepted_ci"
    assert keep["env"]["ACCEPTED_SHA"] == "${{ steps.publication.outputs.accepted_sha }}"
    assert keep["env"]["ACCEPTED_CI"] == "${{ steps.accepted_ci.outcome }}"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "uv").write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$UV_ARGS"\n')
    (bin_dir / "uv").chmod(0o700)
    if diagnosed:
        (tmp_path / "price-quarantine-next.json").write_text('{"quarantined": []}\n')
    # refresh.py recorded a lift in every case: whether it is saved turns on
    # the publication alone, never on the record existing.
    (tmp_path / "price-quarantine-lifted.json").write_text(
        json.dumps({"quarantined": [{"slug": "gmi", "reason": "r", "until": "2099-01-01T00:00:00+00:00"}]}))
    script = keep["run"].replace("/tmp/", f"{tmp_path}/")  # noqa: S108 -- the workflow's paths, moved
    subprocess.run([bash, "-c", script], check=True, timeout=240,  # noqa: S603
                   env={"PATH": f"{bin_dir}:/usr/bin:/bin", "PUBLISHED": published, "UV_ARGS": str(tmp_path / "args"),
                        "ACCEPTED_SHA": accepted, "ACCEPTED_CI": outcome, "REFRESHED": "success"})
    state = tmp_path / ("price-quarantine-next.json" if diagnosed else "price-quarantine.json")
    expected = ["run", "python", "-m", "scripts.pricing.quarantine", "prune", str(state),
                str(tmp_path / "price-quarantine-save/price-quarantine.json")]
    if lifted:
        expected += ["--lifted", str(tmp_path / "price-quarantine-lifted.json")]
    assert (tmp_path / "args").read_text().splitlines() == expected

