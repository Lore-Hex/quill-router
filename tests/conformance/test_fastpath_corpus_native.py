"""Hold Go's edge and asyncsettle packages to the full async-v1 terminal corpus."""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from tests.conformance.fastpath_nodes import FASTPATH_DIR, ROOT
from tests.terminal_corpus import async_v1, edge_settles

VECTORS_ENV = "FASTPATH_EDGE_SETTLE_VECTORS"
CHECKED_IN_VECTORS = ROOT / "fastpath" / "testdata" / "edge_settles_v1.json"
GO_TEST_HANG_GUARD_SECONDS = 300


@pytest.fixture(scope="module", autouse=True)
def _require_fastpath_native_env() -> None:
    # Jobs without Go do not set TR_CONFORMANCE_EMULATOR_SCHEMA=1 and skip here
    # without invoking Go, matching test_fastpath_faults_native.py. The
    # spanner-emulator job ignores this file in ci.yml; fastpath-faults runs it.
    if os.environ.get("TR_CONFORMANCE_EMULATOR_SCHEMA") != "1":
        pytest.skip(
            "fastpath Go corpus tests require TR_CONFORMANCE_EMULATOR_SCHEMA=1 and the Go toolchain"
        )


@pytest.fixture(scope="module")
def built_corpus() -> tuple[tuple[async_v1.AsyncV1Case, ...], edge_settles.CorpusEdgeSettles]:
    cases = tuple(async_v1.generate_cases())
    built = edge_settles.build_vectors(cases)
    return cases, built


def _run_go_test(
    package: str,
    run_pattern: str,
    *,
    vectors_path: Path | None,
) -> subprocess.CompletedProcess[str]:
    go_bin = shutil.which("go")
    assert go_bin is not None, "go toolchain not found"
    env = dict(os.environ)
    env["GOPROXY"] = "off"
    env["GOSUMDB"] = "off"
    env["GOTOOLCHAIN"] = "local"
    if vectors_path is None:
        env.pop(VECTORS_ENV, None)
    else:
        env[VECTORS_ENV] = str(vectors_path)
    return subprocess.run(  # noqa: S603 - runs the repo's own Go tests with fixed arguments.
        [go_bin, "test", package, "-run", run_pattern, "-count=1", "-v"],
        cwd=FASTPATH_DIR,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=GO_TEST_HANG_GUARD_SECONDS,
    )


def _assert_go_subtests_passed(
    result: subprocess.CompletedProcess[str],
    expected_counts: dict[str, int],
    *,
    cases_by_tag: dict[str, async_v1.AsyncV1Case] | None = None,
) -> None:
    combined = result.stdout + result.stderr
    if result.returncode != 0:
        details = ""
        if cases_by_tag:
            failed = re.findall(r"^\s+--- FAIL: \w+/(\S+) \(", combined, re.M)
            sigs = [
                f"  {name} -> {async_v1.signature_of(cases_by_tag[name])}"
                for name in failed
                if name in cases_by_tag
            ]
            if sigs:
                details = "\nfailed corpus signatures:\n" + "\n".join(sigs[:20])
        raise AssertionError(
            f"go test failed (exit={result.returncode}):{details}\n{combined[-8000:]}"
        )
    assert "--- SKIP:" not in combined, f"go test skipped a test:\n{combined[-8000:]}"
    assert "no tests to run" not in combined, f"go test matched no tests:\n{combined[-8000:]}"
    for parent, expected in expected_counts.items():
        parent_re = re.compile(rf"^--- PASS: {re.escape(parent)} \(", re.M)
        assert parent_re.search(combined), f"missing top-level PASS for {parent}"
        sub_re = re.compile(rf"^\s+--- PASS: {re.escape(parent)}/(\S+) \(", re.M)
        passed = sub_re.findall(combined)
        assert len(passed) == expected and len(set(passed)) == expected, (
            f"{parent}: ran {len(passed)} (unique {len(set(passed))}) subtests, expected {expected}"
        )


def test_corpus_cases_are_all_accounted_for(
    built_corpus: tuple[tuple[async_v1.AsyncV1Case, ...], edge_settles.CorpusEdgeSettles],
) -> None:
    cases, built = built_corpus
    edge_settles.assert_all_accounted_for(cases, built)
    assert len(built.vectors) > 0
    assert built.ask_count > 0
    assert sum(built.refusal_counts.values()) > 0
    assert sum(built.counts.values()) == len(cases)

    # Dropping a vector from the module output must fail the accounting check.
    first_vec = built.vectors[0]
    if first_vec["expect"]["ask"] is not None:
        dropped_vec = replace(
            built,
            total=built.total - 1,
            vectors=built.vectors[1:],
            ask_count=built.ask_count - 1,
        )
    else:
        reason = first_vec["expect"]["refusal"]["reason"]
        new_refusals = dict(built.refusal_counts)
        new_refusals[reason] -= 1
        dropped_vec = replace(
            built,
            total=built.total - 1,
            vectors=built.vectors[1:],
            refusal_counts=new_refusals,
        )
    with pytest.raises(AssertionError, match="missing from vectors and left_out"):
        edge_settles.assert_all_accounted_for(cases, dropped_vec)

    # Dropping a left-out case must also fail the accounting check.
    left_out_reason = next(iter(built.left_out))
    reduced_left_out = dict(built.left_out)
    reduced_left_out[left_out_reason] = built.left_out[left_out_reason][1:]
    dropped_left = replace(built, total=built.total - 1, left_out=reduced_left_out)
    with pytest.raises(AssertionError, match="missing from vectors and left_out"):
        edge_settles.assert_all_accounted_for(cases, dropped_left)


def test_edge_settle_vectors_match_async_v1_corpus(
    tmp_path: Path,
    built_corpus: tuple[tuple[async_v1.AsyncV1Case, ...], edge_settles.CorpusEdgeSettles],
) -> None:
    cases, built = built_corpus
    vectors_path = tmp_path / "edge_settles_corpus_v1.json"
    written = edge_settles.write_vectors(built.vectors, vectors_path)
    assert written == len(built.vectors)

    result = _run_go_test("./internal/edge", "^TestSettleVectors$", vectors_path=vectors_path)
    _assert_go_subtests_passed(
        result,
        {"TestSettleVectors": written},
        cases_by_tag={case.tag: case for case in cases},
    )


def test_asyncsettle_compose_and_auditor_match_async_v1_corpus(
    tmp_path: Path,
    built_corpus: tuple[tuple[async_v1.AsyncV1Case, ...], edge_settles.CorpusEdgeSettles],
) -> None:
    cases, built = built_corpus
    vectors_path = tmp_path / "edge_settles_corpus_v1.json"
    written = edge_settles.write_vectors(built.vectors, vectors_path)
    assert written == len(built.vectors)

    result = _run_go_test(
        "./internal/asyncsettle",
        "^(TestComposeVectors|TestComposeGoodVectorsAcceptedByAuditor)$",
        vectors_path=vectors_path,
    )
    _assert_go_subtests_passed(
        result,
        {
            "TestComposeVectors": written,
            "TestComposeGoodVectorsAcceptedByAuditor": built.ask_count,
        },
        cases_by_tag={case.tag: case for case in cases},
    )


def test_mutated_recorded_answer_fails_go_tests(
    tmp_path: Path,
    built_corpus: tuple[tuple[async_v1.AsyncV1Case, ...], edge_settles.CorpusEdgeSettles],
) -> None:
    _cases, built = built_corpus
    good = copy.deepcopy(next(vec for vec in built.vectors if vec["expect"]["ask"] is not None))
    won = json.loads(good["expect"]["ask"]["won"])
    won["data"]["trusted_router_settlement"]["cost_microdollars"] += 1
    good["expect"]["ask"]["won"] = json.dumps(won, separators=(",", ":"))

    vectors_path = tmp_path / "mutated_edge_settle.json"
    edge_settles.write_vectors([good], vectors_path)

    edge_res = _run_go_test("./internal/edge", "^TestSettleVectors$", vectors_path=vectors_path)
    assert edge_res.returncode != 0
    assert f"--- FAIL: TestSettleVectors/{good['name']}" in edge_res.stdout + edge_res.stderr

    async_res = _run_go_test(
        "./internal/asyncsettle", "^TestComposeVectors$", vectors_path=vectors_path,
    )
    assert async_res.returncode != 0
    assert f"--- FAIL: TestComposeVectors/{good['name']}" in async_res.stdout + async_res.stderr


def test_checked_in_vectors_pass_without_env_var() -> None:
    data: list[dict[str, Any]] = json.loads(CHECKED_IN_VECTORS.read_text(encoding="utf-8"))
    total = len(data)
    good_count = sum(1 for case in data if case["expect"]["ask"] is not None)
    assert total >= 100 and good_count >= 20

    edge_res = _run_go_test("./internal/edge", "^TestSettleVectors$", vectors_path=None)
    _assert_go_subtests_passed(edge_res, {"TestSettleVectors": total})

    async_res = _run_go_test(
        "./internal/asyncsettle",
        "^(TestComposeVectors|TestComposeGoodVectorsAcceptedByAuditor)$",
        vectors_path=None,
    )
    # On the checked-in fixture, TestComposeGoodVectorsAcceptedByAuditor also
    # runs tampered_record_quarantined.
    _assert_go_subtests_passed(
        async_res,
        {
            "TestComposeVectors": total,
            "TestComposeGoodVectorsAcceptedByAuditor": good_count + 1,
        },
    )
