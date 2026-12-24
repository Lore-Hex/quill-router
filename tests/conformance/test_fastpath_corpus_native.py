"""Hold Go's edge and asyncsettle packages to the full async-v1 terminal corpus."""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
from collections.abc import Collection
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from scripts.fastpath import edge_settle_vectors
from tests.conformance.fastpath_nodes import FASTPATH_DIR, ROOT
from tests.terminal_corpus import _async_v1_test_helpers as helpers
from tests.terminal_corpus import async_v1, edge_settles
from trusted_router.services import async_settle_handler

VECTORS_ENV = "FASTPATH_EDGE_SETTLE_VECTORS"
CHECKED_IN_VECTORS = ROOT / "fastpath" / "testdata" / "edge_settles_v1.json"
GO_TEST_HANG_GUARD_SECONDS = 300

POLICY_VECTOR_CASES: dict[str, tuple[str, str]] = {
    "counted_refused:admission:disabled": ("policy_disabled", "no_rules"),
    "counted_refused:precedence:disabled_over_stale_epoch": ("policy_disabled", "no_rules"),
    "counted_refused:admission:pilot_not_allowed": ("policy_not_taken", "not_taken"),
    "counted_refused:admission:fastpath_workspace_excluded": ("policy_not_taken", "not_taken"),
    "counted_refused:admission:fastpath_all_reserved_excluded": ("policy_not_taken", "not_taken"),
    "counted_refused:admission:region_and_pilot_both_denied": ("policy_not_taken", "not_taken"),
}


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
    expected_names: dict[str, Collection[str]],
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
    for parent, expected in expected_names.items():
        expected_set = set(expected)
        assert len(expected_set) == len(expected), f"{parent}: duplicate expected subtest names"
        parent_re = re.compile(rf"^--- PASS: {re.escape(parent)} \(", re.M)
        assert parent_re.search(combined), f"missing top-level PASS for {parent}"
        sub_re = re.compile(rf"^\s+--- PASS: {re.escape(parent)}/(\S+) \(", re.M)
        passed = sub_re.findall(combined)
        passed_set = set(passed)
        assert len(passed) == len(passed_set), f"{parent}: duplicate PASS lines"
        if passed_set != expected_set:
            missing = sorted(expected_set - passed_set)
            extra = sorted(passed_set - expected_set)
            raise AssertionError(
                f"{parent}: subtest names mismatch: missing={missing[:10]} (total {len(missing)}), "
                f"extra={extra[:10]} (total {len(extra)})"
            )


def test_corpus_cases_are_all_accounted_for(
    built_corpus: tuple[tuple[async_v1.AsyncV1Case, ...], edge_settles.CorpusEdgeSettles],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases, built = built_corpus
    edge_settles.assert_all_accounted_for(cases, built)
    assert len(built.vectors) > 0
    assert built.ask_count > 0
    assert sum(built.refusal_counts.values()) > 0
    assert sum(built.counts.values()) == len(cases)

    # Only refunds are left out, and every refund is left out by its kind.
    refund_tags = tuple(case.tag for case in cases if case.kind == "refund")
    assert len(refund_tags) > 0
    assert edge_settles.LEFT_OUT_SETTING_TAGS == {}
    assert built.left_out == {"refund": refund_tags}

    by_name = {vec["name"]: vec for vec in built.vectors}
    cases_by_tag = {case.tag: case for case in cases}

    # The six policy-gated cases are vectors whose EdgePolicy Go builds from the case.
    for tag, (want_stage, want_reason) in POLICY_VECTOR_CASES.items():
        vec = by_name[tag]
        assert vec["expect"]["ask"] is None
        assert vec["expect"]["refusal"]["stage"] == want_stage
        assert vec["expect"]["refusal"]["reason"] == want_reason

    # Retired, repriced, and unchanged live endpoints are distinct in the vectors.
    retired = by_name["boundary:endpoint:retired"]
    repriced = by_name["boundary:endpoint:repriced"]
    hold_at = by_name["boundary:hold:at"]
    assert retired["live_endpoint"] == {"state": "retired"}
    assert retired["expect"]["ask"] is not None
    assert retired["expect"]["go_pass_reason"] == "no_provider_name"  # noqa: S105 - pass-through reason, not a password.
    assert repriced["live_endpoint"] == {
        "state": "repriced",
        "prompt_price": 1_000_000,
        "completion_price": 1_000_000,
    }
    assert repriced["expect"]["ask"] is not None
    assert "go_pass_reason" not in repriced["expect"]
    assert hold_at["live_endpoint"] == {"state": "unchanged"}
    assert hold_at["expect"]["ask"] is not None

    # Every settle carries its own mode, and expired sync settles in sync mode.
    expired_sync = by_name["word:ticket:expired_sync"]
    assert expired_sync["mode"] == "sync"
    assert expired_sync["expect"]["ask"] is not None
    assert expired_sync["expect"]["ask"]["origin"] == "sync"
    assert expired_sync["expect"]["refusal"] is None
    for name, vec in by_name.items():
        assert vec["mode"] == cases_by_tag[name].mode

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

    # Dropping a left-out refund must fail the accounting check.
    reduced_left_out = {"refund": built.left_out["refund"][1:]}
    dropped_left = replace(built, total=built.total - 1, left_out=reduced_left_out)
    with pytest.raises(AssertionError, match="missing from vectors and left_out"):
        edge_settles.assert_all_accounted_for(cases, dropped_left)

    # Putting a non-refund case into left_out under refund must fail.
    bad_refund = replace(
        built,
        vectors=built.vectors[1:],
        ask_count=built.ask_count - (1 if first_vec["expect"]["ask"] is not None else 0),
        left_out={"refund": (*built.left_out["refund"], first_vec["name"])},
    )
    with pytest.raises(AssertionError, match="non-refund case left out under refund"):
        edge_settles.assert_all_accounted_for(cases, bad_refund)

    # An enabled case whose handler answers "disabled" must fail instead of
    # removing itself from the comparison.
    enabled_case = next(
        case for case in cases
        if case.kind == "settle"
        and not case.synchronous
        and case.fixture.async_settle_enabled
        and case.fixture.async_settle_protection
        and case.tag not in POLICY_VECTOR_CASES
    )
    with monkeypatch.context() as mp:
        mp.setattr(
            async_settle_handler,
            "handle",
            lambda *_a, **_kw: async_settle_handler.sync_required("disabled"),
        )
        with pytest.raises(AssertionError, match="could not observe Python refusal stage"):
            edge_settles.build_vectors([enabled_case])


def test_corpus_vector_rows_match_seeded_helpers(
    built_corpus: tuple[tuple[async_v1.AsyncV1Case, ...], edge_settles.CorpusEdgeSettles],
) -> None:
    cases, built = built_corpus
    cases_by_tag = {case.tag: case for case in cases}
    seen_extra_fields: set[str] = set()

    for vec in built.vectors:
        case = cases_by_tag[vec["name"]]
        _store, db, claims = helpers.seed_open_reservation_for_case(
            case,
            runtime=case.handler_runtime(),
            settings=case.handler_settings(),
        )
        seeded = edge_settle_vectors._export_row(db.gateway_authorizations[claims.authorization_id])
        vec_row = vec["row"]

        for col in edge_settle_vectors.ROW_COLUMNS:
            if col == "payload":
                continue
            if vec_row[col] != seeded[col]:
                assert col in edge_settles.MARKED_ROW_EXTRA_FIELDS, (
                    f"{vec['name']}: unexpected column diff {col!r}: vec={vec_row[col]!r} seeded={seeded[col]!r}"
                )
                assert seeded[col] is None and vec_row[col] is not None, (
                    f"{vec['name']}: marked column {col!r} expected None in seeded row, got {seeded[col]!r}"
                )
                seen_extra_fields.add(col)

        vec_payload = json.loads(vec_row["payload"])
        seeded_payload = json.loads(seeded["payload"])
        for key in sorted(set(vec_payload) | set(seeded_payload)):
            in_vec = key in vec_payload
            in_seeded = key in seeded_payload
            if in_vec != in_seeded or vec_payload.get(key) != seeded_payload.get(key):
                assert key in edge_settles.MARKED_ROW_EXTRA_FIELDS, (
                    f"{vec['name']}: unexpected payload diff {key!r}: "
                    f"vec={vec_payload.get(key)!r} seeded={seeded_payload.get(key)!r}"
                )
                assert not in_seeded and in_vec, (
                    f"{vec['name']}: marked payload field {key!r} expected absent in seeded row"
                )
                seen_extra_fields.add(key)

    assert seen_extra_fields == edge_settles.MARKED_ROW_EXTRA_FIELDS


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
        {"TestSettleVectors": [vec["name"] for vec in built.vectors]},
        cases_by_tag={case.tag: case for case in cases},
    )


def test_asyncsettle_compose_auditor_and_estimator_match_async_v1_corpus(
    tmp_path: Path,
    built_corpus: tuple[tuple[async_v1.AsyncV1Case, ...], edge_settles.CorpusEdgeSettles],
) -> None:
    cases, built = built_corpus
    vectors_path = tmp_path / "edge_settles_corpus_v1.json"
    written = edge_settles.write_vectors(built.vectors, vectors_path)
    assert written == len(built.vectors)

    compose_names = [
        vec["name"]
        for vec in built.vectors
        if vec.get("mode") != "sync"
        and not (
            vec["expect"]["refusal"] is not None
            and vec["expect"]["refusal"]["stage"] in edge_settles.EDGE_POLICY_REFUSAL_STAGES
        )
    ]
    ask_names = [
        vec["name"]
        for vec in built.vectors
        if vec.get("mode") != "sync" and vec["expect"]["ask"] is not None
    ]

    result = _run_go_test(
        "./internal/asyncsettle",
        "^(TestComposeVectors|TestComposeGoodVectorsAcceptedByAuditor|TestFullRecordSizeEstimatorVectors)$",
        vectors_path=vectors_path,
    )
    _assert_go_subtests_passed(
        result,
        {
            "TestComposeVectors": compose_names,
            "TestComposeGoodVectorsAcceptedByAuditor": ask_names,
            "TestFullRecordSizeEstimatorVectors": ask_names,
        },
        cases_by_tag={case.tag: case for case in cases},
    )


def test_mutated_recorded_answer_fails_go_tests(
    tmp_path: Path,
    built_corpus: tuple[tuple[async_v1.AsyncV1Case, ...], edge_settles.CorpusEdgeSettles],
) -> None:
    _cases, built = built_corpus
    good = copy.deepcopy(
        next(
            vec for vec in built.vectors
            if vec.get("mode") != "sync"
            and vec["expect"]["ask"] is not None
            and not vec["expect"].get("go_pass_reason")
        )
    )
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


def test_duplicated_vector_case_fails_name_check(
    tmp_path: Path,
    built_corpus: tuple[tuple[async_v1.AsyncV1Case, ...], edge_settles.CorpusEdgeSettles],
) -> None:
    _cases, built = built_corpus
    good_vecs = [
        vec for vec in built.vectors
        if vec.get("mode") != "sync"
        and vec["expect"]["ask"] is not None
        and not vec["expect"].get("go_pass_reason")
    ]
    first, second = good_vecs[0], good_vecs[1]
    vectors_path = tmp_path / "duplicated_edge_settle.json"
    edge_settles.write_vectors([first, first], vectors_path)

    edge_res = _run_go_test("./internal/edge", "^TestSettleVectors$", vectors_path=vectors_path)
    assert edge_res.returncode == 0
    with pytest.raises(AssertionError, match="subtest names mismatch") as exc_info:
        _assert_go_subtests_passed(
            edge_res,
            {"TestSettleVectors": [first["name"], second["name"]]},
        )
    assert second["name"] in str(exc_info.value)
    assert f"{first['name']}#01" in str(exc_info.value)


def test_checked_in_vectors_pass_without_env_var() -> None:
    data: list[dict[str, Any]] = json.loads(CHECKED_IN_VECTORS.read_text(encoding="utf-8"))
    all_names = [case["name"] for case in data]
    good_names = [case["name"] for case in data if case["expect"]["ask"] is not None]
    assert len(all_names) >= 100 and len(good_names) >= 20

    edge_res = _run_go_test("./internal/edge", "^TestSettleVectors$", vectors_path=None)
    _assert_go_subtests_passed(edge_res, {"TestSettleVectors": all_names})

    async_res = _run_go_test(
        "./internal/asyncsettle",
        "^(TestComposeVectors|TestComposeGoodVectorsAcceptedByAuditor|TestFullRecordSizeEstimatorVectors)$",
        vectors_path=None,
    )
    # On the checked-in fixture, TestComposeGoodVectorsAcceptedByAuditor also
    # runs tampered_record_quarantined.
    _assert_go_subtests_passed(
        async_res,
        {
            "TestComposeVectors": all_names,
            "TestComposeGoodVectorsAcceptedByAuditor": [*good_names, "tampered_record_quarantined"],
            "TestFullRecordSizeEstimatorVectors": good_names,
        },
    )

    # Selecting two checked-in cases with -run must succeed without failing the
    # corpus-only full-file count check.
    edge_subset = _run_go_test(
        "./internal/edge",
        "^TestSettleVectors/(chat_stream_minimal|refuse_unmarked_row)$",
        vectors_path=None,
    )
    _assert_go_subtests_passed(
        edge_subset,
        {"TestSettleVectors": ["chat_stream_minimal", "refuse_unmarked_row"]},
    )

    edge_asks_subset = _run_go_test(
        "./internal/edge",
        "^TestSettleVectors/(chat_stream_minimal|chat_non_stream)$",
        vectors_path=None,
    )
    _assert_go_subtests_passed(
        edge_asks_subset,
        {"TestSettleVectors": ["chat_stream_minimal", "chat_non_stream"]},
    )

    compose_subset = _run_go_test(
        "./internal/asyncsettle",
        "^TestComposeVectors/(chat_stream_minimal|refuse_unmarked_row)$",
        vectors_path=None,
    )
    _assert_go_subtests_passed(
        compose_subset,
        {"TestComposeVectors": ["chat_stream_minimal", "refuse_unmarked_row"]},
    )

    auditor_subset = _run_go_test(
        "./internal/asyncsettle",
        "^TestComposeGoodVectorsAcceptedByAuditor/(chat_stream_minimal|chat_non_stream)$",
        vectors_path=None,
    )
    _assert_go_subtests_passed(
        auditor_subset,
        {"TestComposeGoodVectorsAcceptedByAuditor": ["chat_stream_minimal", "chat_non_stream"]},
    )

    estimator_subset = _run_go_test(
        "./internal/asyncsettle",
        "^TestFullRecordSizeEstimatorVectors/(chat_stream_minimal|chat_non_stream)$",
        vectors_path=None,
    )
    _assert_go_subtests_passed(
        estimator_subset,
        {"TestFullRecordSizeEstimatorVectors": ["chat_stream_minimal", "chat_non_stream"]},
    )
