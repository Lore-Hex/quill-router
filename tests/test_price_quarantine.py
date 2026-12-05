"""Provider quarantine: one provider's bad data must not block every price update."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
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
    quarantine.lift([lifted])  # no record named: nothing changes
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


def test_collection_errors_quarantine_nothing(tmp_path: Path) -> None:
    (tmp_path / "f").mkdir()
    (tmp_path / "f" / "failures.json").write_text(json.dumps({"failed": [], "collection_errors": ["tests/x.py"]}))
    out = tmp_path / "out.json"
    code = quarantine.main(["diagnose", "--baseline", str(tmp_path), "--failures", str(tmp_path / "f"),
                            "--state", str(tmp_path / "none.json"), "--out", str(out), "--ci-run", "1"])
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

def test_diagnosis_names_the_provider_and_leaves_the_tree_as_it_found_it(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path,
) -> None:
    root = refresh_run["root"]
    baseline = tmp_path / "baseline"
    for relative, data in refresh_run["before"].items():
        target = baseline / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    assert refresh.main([]) == 0  # good_* refreshed; bad_* held
    after = {p.relative_to(root): p.read_bytes() for p in root.rglob("*")
             if p.is_file() and baseline not in p.parents}

    def good_c_fresh_breaks_a_test(_tests: list[str]) -> bool:
        raw = json.loads((refresh.PROVIDER_MANIFEST_DIR / "good_c.json").read_text())
        return raw.get("generated_at") == "fresh"

    assert quarantine.changed_providers(baseline) == ["good_a", "good_b", "good_c", "good_d"]
    result = quarantine.diagnose(baseline, ["tests/x.py::t"], run_tests=good_c_fresh_breaks_a_test)
    assert (result.status, result.culprits) == ("culprits", ["good_c"])
    assert {p.relative_to(root): p.read_bytes() for p in root.rglob("*")
            if p.is_file() and baseline not in p.parents} == after
    shutil.rmtree(baseline)


def test_a_flake_that_failed_ci_and_the_reproduction_then_passes_quarantines_nothing(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path,
) -> None:
    # The flake fails CI attempt 1 and the offline reproduction, which then
    # skips the rerun; from there on it passes. The diagnosis measures its own
    # first probe, finds nothing failing, and quarantines nothing (the
    # reproduction's verdict, reused, made the alphabetically first provider
    # the culprit).
    baseline = tmp_path / "baseline"
    for relative, data in refresh_run["before"].items():
        target = baseline / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    assert refresh.main([]) == 0
    runs: list[list[str]] = []

    def flaky(tests: list[str], _timeout: float = 0) -> subprocess.CompletedProcess[str]:
        runs.append(tests)
        return FAILED_AGAIN if len(runs) == 1 else PASSED_AGAIN

    assert quarantine.reproduce("o/r", "77", "abc", fetch_log=lambda *_: FAILED_LOG, tree_is=lambda _sha: True,
                                run=flaky, published_tree=lambda _sha: contextlib.nullcontext()) == quarantine.REPRODUCED
    result = quarantine.diagnose(baseline, ["tests/a.py::t"], run_tests=lambda tests: flaky(tests).returncode != 0)
    assert (result.status, result.culprits, result.probes) == ("not_reproduced", [], 1)
    shutil.rmtree(baseline)


def test_diagnose_cli_records_the_culprits_for_the_next_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "f").mkdir()
    (tmp_path / "f" / "failures.json").write_text(json.dumps({"failed": ["tests/x.py::t"], "collection_errors": []}))
    previous = write_state(tmp_path / "in.json", [("older", datetime.now(UTC) + timedelta(hours=2))])
    monkeypatch.setattr(quarantine, "diagnose",
                        lambda _baseline, tests: quarantine.Diagnosis("culprits", ["gmi"], 7))
    out = tmp_path / "out.json"
    assert quarantine.main(["diagnose", "--baseline", str(tmp_path), "--failures", str(tmp_path / "f"),
                            "--state", str(previous), "--out", str(out), "--ci-run", "44811033112"]) == 0
    entries = quarantine.load_state(out)
    assert [e.slug for e in entries] == ["gmi", "older"]
    gmi = entries[0]
    assert "snapshot CI run 44811033112" in gmi.reason and "tests/x.py::t" in gmi.reason
    # The failed tests, which a later refresh re-runs on its fresh data.
    assert gmi.tests == ("tests/x.py::t",)
    hours = (gmi.until - datetime.now(UTC)).total_seconds() / 3600
    assert quarantine.QUARANTINE_HOURS - 0.1 < hours <= quarantine.QUARANTINE_HOURS
    assert "::error title=Provider quarantined from price refresh::gmi" in capsys.readouterr().out


@pytest.mark.parametrize("status", ["not_reproduced", "not_provider_data", "too_many", "budget", "no_tests"])
def test_diagnose_cli_writes_no_state_without_a_clean_attribution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str,
) -> None:
    (tmp_path / "f").mkdir()
    (tmp_path / "f" / "failures.json").write_text(json.dumps({"failed": ["tests/x.py::t"], "collection_errors": []}))
    monkeypatch.setattr(quarantine, "diagnose", lambda _baseline, tests: quarantine.Diagnosis(status, ["x"]))
    out = tmp_path / "out.json"
    assert quarantine.main(["diagnose", "--baseline", str(tmp_path), "--failures", str(tmp_path / "f"),
                            "--state", str(tmp_path / "in.json"), "--out", str(out), "--ci-run", "1"]) == 3
    assert not out.exists()


def test_probes_run_without_the_refresh_jobs_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake_run(command: list[str], **kwargs: Any) -> Any:
        seen.update(kwargs, command=command)
        return type("Done", (), {"returncode": 1})()

    monkeypatch.setenv("TOGETHER_API_KEY", "secret-value")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(quarantine.subprocess, "run", fake_run)
    assert quarantine._run_tests(["tests/x.py::t"]) is True
    assert "TOGETHER_API_KEY" not in seen["env"] and "GITHUB_ACTIONS" not in seen["env"]
    assert seen["env"]["TR_STORAGE_BACKEND"] == "memory"
    # Not the job's home: its gcloud login and credential files stay out of reach.
    import os
    assert seen["env"]["HOME"] != os.environ.get("HOME")
    assert seen["env"]["CLOUDSDK_CONFIG"].startswith(seen["env"]["HOME"])
    assert seen["command"][-2:] == ["--", "tests/x.py::t"]
    assert quarantine.PROBE_MARKERS in seen["command"]
    # Every test's outcome in the summary, which tests_fail and tests_pass read.
    assert "-rA" in seen["command"] and seen["timeout"] == quarantine.PROBE_TIMEOUT_SECONDS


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

def completed(returncode: int, stdout: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["uv"], returncode, stdout, "")


def passed(tests: list[str]) -> subprocess.CompletedProcess[str]:
    """pytest -rA's answer when every one of TESTS passed."""
    return completed(0, "".join(f"PASSED {test}\n" for test in tests) + f"{len(tests)} passed in 1.0s\n")


FAILED_AGAIN = completed(1, "F\nFAILED tests/a.py::t - AssertionError: 112 >= 120\n1 failed in 3.1s\n")
PASSED_AGAIN = passed(["tests/a.py::t"])


@pytest.mark.parametrize("result, verdict", [
    (FAILED_AGAIN, True),
    (completed(0, "1 passed"), False),
    (None, None),  # timed out
    (completed(1, "FAILED tests/other.py::t - boom"), None),  # not one of these tests
    (completed(1, "ERROR tests/a.py::t - fixture 'db' not found"), None),  # this machine's setup
    (completed(1, ""), None),  # exit 1 naming no test (uv itself, say)
    (completed(2, "FAILED tests/a.py::t - boom"), None),  # interrupted: a collection error
    (completed(4, ""), None),  # usage error: the node ID no longer exists
    (completed(5, ""), None),  # no test collected
])
def test_only_a_reported_failure_of_these_tests_counts_as_failing_again(
    result: subprocess.CompletedProcess[str] | None, verdict: bool | None,
) -> None:
    assert quarantine.tests_fail(["tests/a.py::t"], lambda _tests, _timeout: result) is verdict


BOTH = ["tests/a.py::t", "tests/b.py::u[x y]"]


@pytest.mark.parametrize("result, passes", [
    (passed(BOTH), True),
    (completed(0, "PASSED tests/a.py::t\nSKIPPED [1] tests/b.py:3: needs TR_CONFORMANCE_POSTGRES_DSN\n"), False),
    (completed(0, "PASSED tests/a.py::t\nXFAIL tests/b.py::u[x y] - known\n"), False),
    (completed(0, "PASSED tests/a.py::t\n1 passed, 1 deselected\n"), False),  # one never ran
    (completed(0, "2 passed\n"), False),  # nothing says which
    (completed(5, "no tests ran\n"), False),
    (completed(1, "PASSED tests/a.py::t\nFAILED tests/b.py::u[x y] - boom\n"), False),
    (completed(1, "".join(f"PASSED {test}\n" for test in BOTH)), False),  # yet pytest failed
    (None, False),  # timed out
])
def test_only_every_test_run_and_passed_is_a_pass(
    result: subprocess.CompletedProcess[str] | None, passes: bool,
) -> None:
    assert quarantine.tests_pass(BOTH, run=lambda _tests, _timeout: result) is passes
    assert quarantine.tests_pass([], run=lambda _tests, _timeout: completed(0)) is False


@pytest.mark.parametrize("result, fails", [
    (completed(0), False), (completed(1), True), (completed(2), True), (completed(5), True), (None, True),
])
def test_a_diagnosis_probe_fails_on_anything_but_exit_zero(
    monkeypatch: pytest.MonkeyPatch, result: subprocess.CompletedProcess[str] | None, fails: bool,
) -> None:
    # 5: nothing ran, so nothing passed.
    monkeypatch.setattr(quarantine, "_pytest", lambda _tests, _timeout=0: result)
    assert quarantine._run_tests(["tests/a.py::t"]) is fails


# One failed test as `gh run view --log-failed` prints it (pytest-xdist group suffix included).
FAILED_LOG = ("test (2)\tRun tests\t2026-12-05T16:52:48.2534422Z FAILED "
              "tests/a.py::t@p3-seo - AssertionError: 112 >= 120\n")


def run_reproduce(
    *, log: str | None = FAILED_LOG, tree: bool = True,
    result: subprocess.CompletedProcess[str] | None = FAILED_AGAIN,
    published: subprocess.CompletedProcess[str] | None = PASSED_AGAIN,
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

    def run(tests: list[str], timeout: float) -> subprocess.CompletedProcess[str] | None:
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
    code, runs = run_reproduce(result=completed(0, "1 passed"))
    assert code == quarantine.NOT_REPRODUCED != quarantine.REPRODUCED
    assert [where for where, _, _ in runs] == ["snapshot"]


@pytest.mark.parametrize("published", [
    FAILED_AGAIN,  # it needs this machine's missing environment, whatever the data
    completed(0, "SKIPPED [1] tests/a.py:3: needs TR_ENCLAVE_SOURCE_ROOT\n1 skipped\n"),
    None,  # timed out
])
def test_a_failure_the_published_data_does_not_clear_is_not_the_datas(
    published: subprocess.CompletedProcess[str] | None,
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


def test_the_control_runs_on_the_published_files_and_puts_the_snapshot_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(*args: str) -> str:
        return subprocess.run(  # noqa: S603 -- a local repository in tmp_path
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", *args],  # noqa: S607
            cwd=tmp_path, check=True, capture_output=True, text=True, timeout=60).stdout.strip()

    git("init", "-q")
    (tmp_path / "x.json").write_text("published\n")
    (tmp_path / "gone.json").write_text("published only\n")
    git("add", "-A")
    git("commit", "-qm", "published")
    (tmp_path / "x.json").write_text("fresh\n")
    (tmp_path / "new.json").write_text("snapshot only\n")
    (tmp_path / "gone.json").unlink()
    git("add", "-A")
    git("commit", "-qm", "snapshot")
    sha = git("rev-parse", "HEAD")
    monkeypatch.setattr(quarantine, "ROOT", tmp_path)
    with pytest.raises(RuntimeError), quarantine._published_tree(sha):
        assert (tmp_path / "x.json").read_text() == "published\n"
        assert (tmp_path / "gone.json").exists() and not (tmp_path / "new.json").exists()
        assert git("rev-parse", "HEAD") == sha
        raise RuntimeError("the control run broke")
    assert (tmp_path / "x.json").read_text() == "fresh\n"
    assert (tmp_path / "new.json").exists() and not (tmp_path / "gone.json").exists()
    assert git("status", "--porcelain") == "" and quarantine._tree_is(sha)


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
        return completed(1)

    monkeypatch.setattr(quarantine.subprocess, "run", fake_run)
    assert quarantine._failed_log("o/r", "77") is None


@pytest.mark.parametrize("head, dirty, expected", [("abc", 0, True), ("def", 0, False), ("abc", 1, False)])
def test_reproduction_needs_exactly_the_tested_tree(
    monkeypatch: pytest.MonkeyPatch, head: str, dirty: int, expected: bool,
) -> None:
    def fake_run(command: list[str], **_kwargs: Any) -> Any:
        return completed(0, head + "\n") if command[1] == "rev-parse" else completed(dirty)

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
    def timeout(command: list[str], **_kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(command, quarantine.PROBE_TIMEOUT_SECONDS)

    monkeypatch.setattr(quarantine.subprocess, "run", timeout)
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

    def run(tests: list[str], timeout: float = 0) -> subprocess.CompletedProcess[str] | None:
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

    def check(tests: list[str]) -> subprocess.CompletedProcess[str]:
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


@pytest.mark.parametrize("outcome", ["fails", "skips", "raises"])
def test_a_provider_whose_fresh_data_still_fails_ends_exactly_as_a_held_quarantine(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], outcome: str,
) -> None:
    refresh_run["fetch_failures"].discard("bad_b")
    code, held_tree, held_summary = held_quarantine_run(refresh_run, tmp_path, monkeypatch, capsys, "good_c")
    state = recheckable_state(tmp_path / "quarantine.json", ("good_c", ("tests/x.py::t",), timedelta(hours=1)))
    before_state = state.read_bytes()
    monkeypatch.setenv("TR_PRICE_QUARANTINE", str(state))
    record = lift_record(tmp_path, monkeypatch)

    def check(_tests: list[str]) -> subprocess.CompletedProcess[str]:
        if outcome == "raises":
            raise OSError("uv is missing")
        # A skip (the test needs a database this machine lacks) proves nothing.
        return {"fails": completed(1, "FAILED tests/x.py::t - boom\n"),
                "skips": completed(0, "SKIPPED [1] tests/x.py:3: needs TR_CONFORMANCE_POSTGRES_DSN\n")}[outcome]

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
                          else completed(1, f"FAILED {tests[0]} - boom\n"))
    assert refresh.main([]) == 0
    assert runs == [["tests/b.py::t"], ["tests/c.py::t"]]
    assert [entry.slug for entry in quarantine.load_state(record)] == ["good_b"]
    assert set(quarantine.quarantined_providers()) == {"good_c"}
    assert json.loads((root / "provider_models/good_b.json").read_text())["generated_at"] == "fresh"
    assert (root / "provider_models/good_c.json").read_bytes() == refresh_run["before"][Path("provider_models/good_c.json")]
    out = capsys.readouterr().out
    assert "  good_c:\n    refresh failed: quarantined: fixture reason" in out
    assert "good_b:\n    refresh failed" not in out


def spike_on(slug: str) -> Any:
    """A _spiking_results that holds SLUG's fresh data once, like a 2x price
    (never a stale recovery, which is no fresh price)."""
    def spiking(_baseline: Path, results: dict[str, Any], held: dict[str, list[str]]) -> dict[str, list[str]]:
        result = results.get(slug)
        fresh = result is not None and not result.source.startswith("stale_") and slug not in held
        return {slug: [f"acme/{slug} [{slug}::acme/{slug}]"]} if fresh else {}
    return spiking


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

    def check(tests: list[str]) -> subprocess.CompletedProcess[str]:
        seen.append(json.loads((root / "provider_models/good_b.json").read_text())["generated_at"])
        return passed(tests)

    offline_pytest(monkeypatch, check)
    assert refresh.main([]) == 0
    # The tests ran on the tree this run publishes: good_b already back at its
    # committed manifest, not on its spiking fresh data.
    assert seen == ["old"]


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


def test_a_probation_provider_counts_toward_the_majority_failure_rule(
    refresh_run: dict[str, Any],  # noqa: F811
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    # bad_a and bad_b fail to fetch and bad_c's manifest is rejected; a fourth,
    # quarantined provider makes a strict majority of seven, as it always has.
    reference = held_quarantine_run(refresh_run, tmp_path, monkeypatch, capsys, "good_c")
    assert reference[0] == 1
    monkeypatch.setenv("TR_PRICE_QUARANTINE", str(recheckable_state(
        tmp_path / "quarantine.json", ("good_c", ("tests/x.py::t",), timedelta(hours=1)))))
    record = lift_record(tmp_path, monkeypatch)
    runs = offline_pytest(monkeypatch, passed)
    assert (refresh.main([]), tree_bytes(refresh_run["root"]), capsys.readouterr().out) == reference
    assert runs == [] and not record.exists()


def test_rechecks_are_bounded_and_need_fresh_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tests = ("tests/x.py::t",)
    monkeypatch.setenv("TR_PRICE_QUARANTINE", str(recheckable_state(
        tmp_path / "quarantine.json",
        *((slug, tests, timedelta(hours=1)) for slug in ("a", "b", "c", "d", "e")),
        ("f", tests, -timedelta(hours=1)),  # expired: refreshed as before, never re-checked
        ("g", (), timedelta(hours=1)),  # no recorded tests: held as before
    )))
    monkeypatch.setattr(refresh, "PROVIDER_SLUGS", tuple("abcdefgh"))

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
    assert run.index('echo "TR_PRICE_QUARANTINE=/tmp/price-quarantine.json" >> "$GITHUB_ENV"') < run.index("gh run")
    # Where refresh.py records its lifts (absent: nothing lifted).
    assert run.index('echo "TR_PRICE_QUARANTINE_LIFTED=/tmp/price-quarantine-lifted.json" >> "$GITHUB_ENV"') < run.index("gh run")
    assert "printf '{\"quarantined\": []}\\n' > /tmp/price-quarantine.json" in run
    assert "-n price-quarantine" in run and ".workflow_run.id != ${GITHUB_RUN_ID}" in run
    # A state lost to a transient artifact failure would refresh a quarantined
    # provider again: the download is retried before the empty state stands.
    assert run.index("for attempt in 1 2 3") < run.index("-n price-quarantine")
    # Only the newest artifact: no fallback that could revive a quarantine.
    assert "sort_by(.created_at) | last" in run and "for run in" not in run
    # Only this workflow's own scheduled or dispatched runs on main may write it.
    assert '--workflow refresh-prices.yml' in run and 'select(.event == "schedule" or .event == "workflow_dispatch")' in run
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


def test_the_publication_step_reproduces_a_failure_before_rerunning_it() -> None:
    # Behaviour is tested on the real step in tests/test_refresh_workflow_dispatch.py;
    # this holds the wiring to quarantine.py and to the quarantine step.
    run = step(workflow_steps(), "Commit, verify, and push if changed")["run"]
    function = run[run.index("failure_reproduces() {"):]
    function = function[:function.index("\n}\n")]
    # Exactly the tree the CI run tested, then the reproduction's own checks,
    # the whole call bounded in time.
    assert function.index("git reset -q --hard HEAD || return 1") < function.index(
        "timeout 1200 uv run python -m scripts.pricing.quarantine reproduce")
    assert function.rstrip().endswith('--repo "${GITHUB_REPOSITORY}" --ci-run "$1" --sha "${SNAPSHOT_SHA}"')
    first_failure = run.index('if [ "${conclusion}" = "failure" ] && [ -z "${ci_rerun_attempt}" ]; then')
    assert first_failure < run.index('if failure_reproduces "${ci_run_id}"; then') < run.index(
        'gh run rerun "${ci_run_id}" --failed')
    assert run.count("failure_reproduces ") == 1


@pytest.mark.parametrize("published, diagnosed, lifted", [
    ("true", False, True),  # published (or nothing to publish): the lift is saved
    ("", False, False),  # the run failed after refresh.py: re-checked next run
    ("", True, False),  # snapshot CI failed: the diagnosis's state, no lift
])
def test_a_lift_is_saved_for_the_next_run_only_when_this_runs_snapshot_was_published(
    tmp_path: Path, published: str, diagnosed: bool, lifted: bool,
) -> None:
    keep = step(workflow_steps(), "Keep the active provider quarantine")
    assert keep["env"]["PUBLISHED"] == "${{ steps.publication.outputs.validated }}"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "uv").write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$UV_ARGS"\n')
    (bin_dir / "uv").chmod(0o700)
    if diagnosed:
        (tmp_path / "price-quarantine-next.json").write_text('{"quarantined": []}\n')
    bash = shutil.which("bash")
    assert bash is not None
    script = keep["run"].replace("/tmp/", f"{tmp_path}/")  # noqa: S108 -- the workflow's paths, moved
    subprocess.run([bash, "-c", script], check=True, timeout=60,  # noqa: S603
                   env={"PATH": f"{bin_dir}:/usr/bin:/bin", "PUBLISHED": published, "UV_ARGS": str(tmp_path / "args")})
    state = tmp_path / ("price-quarantine-next.json" if diagnosed else "price-quarantine.json")
    expected = ["run", "python", "-m", "scripts.pricing.quarantine", "prune", str(state),
                str(tmp_path / "price-quarantine-save/price-quarantine.json")]
    if lifted:
        expected += ["--lifted", str(tmp_path / "price-quarantine-lifted.json")]
    assert (tmp_path / "args").read_text().splitlines() == expected

