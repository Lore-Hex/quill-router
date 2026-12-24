"""Hold Go's edge and asyncsettle packages to the full async-v1 terminal corpus."""

from __future__ import annotations

import base64
import copy
import hashlib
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
from trusted_router import catalog
from trusted_router.catalog import cache_token_prices_microdollars
from trusted_router.services import async_settle_handler
from trusted_router.stage_d import endpoint_pricing_candidate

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

    # Retired, repriced, unchanged, tiered, and custom-id live endpoints carry
    # their full catalog fields in live_endpoint.
    retired = by_name["boundary:endpoint:retired"]
    repriced = by_name["boundary:endpoint:repriced"]
    hold_at = by_name["boundary:hold:at"]
    tiers_64 = by_name["boundary:schema:tiers_64"]
    endpoint_127 = by_name["boundary:intent_id:endpoint_127:async"]
    assert retired["live_endpoint"] == {"state": "retired"}
    assert retired["expect"]["ask"] is not None
    assert retired["expect"]["go_pass_reason"] == "no_provider_name"  # noqa: S105 - pass-through reason, not a password.
    assert repriced["live_endpoint"] == {
        "state": "repriced",
        "id": "fixture-lab/billing-v1@fixture-provider/prepaid",
        "model_id": "fixture-lab/billing-v1",
        "provider": "fixture-provider",
        "upstream_id": "billing-v1",
        "supported_parameters": ["max_tokens"],
        "rates": {
            "input_micro_per_million": 1_000_000,
            "cached_input_micro_per_million": 1_000_000,
            "cache_creation_micro_per_million": 1_250_000,
            "output_micro_per_million": 1_000_000,
        },
        "request_fee_micro": 0,
        "tiers": [],
    }
    assert repriced["expect"]["ask"] is not None
    assert "go_pass_reason" not in repriced["expect"]
    assert hold_at["live_endpoint"] == {
        "state": "unchanged",
        "id": "fixture-lab/billing-v1@fixture-provider/prepaid",
        "model_id": "fixture-lab/billing-v1",
        "provider": "fixture-provider",
        "upstream_id": "billing-v1",
        "supported_parameters": ["max_tokens"],
        "rates": {
            "input_micro_per_million": 500_000,
            "cached_input_micro_per_million": 500_000,
            "cache_creation_micro_per_million": 625_000,
            "output_micro_per_million": 500_000,
        },
        "request_fee_micro": 0,
        "tiers": [],
    }
    assert hold_at["expect"]["ask"] is not None
    assert len(tiers_64["live_endpoint"]["tiers"]) == 64
    assert len(endpoint_127["live_endpoint"]["id"]) == 127

    # Exclusion and price refusals carry the exact exclusion, charge, or error Python observed.
    amount_over_usage = by_name["counted_refused:precedence:amount_over_usage"]
    assert amount_over_usage["expect"]["refusal"]["stage"] == "price"
    assert amount_over_usage["expect"]["refusal"]["evaluated_charge"] == 75
    assert "evaluate_error" not in amount_over_usage["expect"]["refusal"]
    pair_markup = by_name["exclusion:pair:app_markup+custom_markup"]
    assert pair_markup["expect"]["refusal"]["stage"] == "exclusion"
    assert pair_markup["expect"]["refusal"]["exclusion"] == "app_markup"
    unsupported_ep = by_name["counted_refused:unsupported_selected_endpoint"]
    assert unsupported_ep["expect"]["refusal"]["stage"] == "price"
    assert unsupported_ep["expect"]["refusal"]["evaluate_error"] == "unsupported_endpoint"
    assert "evaluated_charge" not in unsupported_ep["expect"]["refusal"]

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


def test_corpus_live_endpoints_match_handler_catalog(
    built_corpus: tuple[tuple[async_v1.AsyncV1Case, ...], edge_settles.CorpusEdgeSettles],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases, _built = built_corpus
    cases_by_tag = {case.tag: case for case in cases}

    real_handle = async_settle_handler.handle
    observed_catalogs: list[tuple[dict[str, Any], dict[str, Any]]] = []

    def capture_handle(*args: Any, **kwargs: Any) -> Any:
        observed_catalogs.append((dict(catalog.MODEL_ENDPOINTS), dict(catalog.MODELS)))
        return real_handle(*args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(async_settle_handler, "handle", capture_handle)
        rebuilt = edge_settles.build_vectors(cases)

    assert len(observed_catalogs) == len(rebuilt.vectors)
    seen_states: set[str] = set()
    max_tiers = 0
    saw_custom_id = False

    for vec, (obs_endpoints, obs_models) in zip(rebuilt.vectors, observed_catalogs, strict=True):
        name = vec["name"]
        case = cases_by_tag[name]
        req = case.authorization_requirement
        parsed = async_settle_handler.parse(case.wire_bytes())
        selected = next(
            (c for c in parsed.snapshot.candidates if c.endpoint_id == parsed.terminal.selected_endpoint),
            None,
        )
        live = vec["live_endpoint"]
        seen_states.add(live["state"])

        # Hold live_endpoint itself to the case's frozen candidate and lifecycle requirement.
        if req.endpoint_lifecycle == "retired":
            want_live: dict[str, Any] = {"state": "retired"}
        elif req.endpoint_lifecycle == "unchanged":
            if selected is None:
                want_live = {"state": "unchanged"}
            else:
                want_live = {
                    "state": "unchanged",
                    "id": selected.endpoint_id,
                    "model_id": selected.model_id,
                    "provider": selected.provider,
                    "upstream_id": selected.model_id.split("/")[-1],
                    "supported_parameters": ["max_tokens"],
                    "rates": selected.rates.model_dump(),
                    "request_fee_micro": selected.request_fee_micro,
                    "tiers": [
                        {"max_prompt_tokens": tier.max_prompt_tokens, "rates": tier.rates.model_dump()}
                        for tier in selected.tiers
                    ],
                }
        else:
            assert req.endpoint_lifecycle == "repriced" and selected is not None
            assert req.repriced_prompt_price is not None and req.repriced_completion_price is not None
            cached, created = cache_token_prices_microdollars(selected.provider, req.repriced_prompt_price)
            want_live = {
                "state": "repriced",
                "id": selected.endpoint_id,
                "model_id": selected.model_id,
                "provider": selected.provider,
                "upstream_id": selected.model_id.split("/")[-1],
                "supported_parameters": ["max_tokens"],
                "rates": {
                    "input_micro_per_million": req.repriced_prompt_price,
                    "cached_input_micro_per_million": cached,
                    "cache_creation_micro_per_million": created,
                    "output_micro_per_million": req.repriced_completion_price,
                },
                "request_fee_micro": selected.request_fee_micro,
                "tiers": [
                    {"max_prompt_tokens": tier.max_prompt_tokens, "rates": tier.rates.model_dump()}
                    for tier in selected.tiers
                ],
            }
        assert live == want_live, name

        # Compare the Python catalog entry the handler actually saw with live_endpoint.
        if "id" not in live:
            assert obs_endpoints == {}, (name, obs_endpoints)
            assert obs_models == {}, (name, obs_models)
            continue

        assert list(obs_endpoints) == [live["id"]], (name, list(obs_endpoints), live["id"])
        ep = obs_endpoints[live["id"]]
        assert ep.id == live["id"], name
        assert ep.model_id == live["model_id"], name
        assert ep.provider == live["provider"], name
        assert ep.upstream_id == live["upstream_id"], name
        assert list(ep.supported_parameters) == live["supported_parameters"], name
        assert ep.usage_type == "Credits", name
        assert ep.prompt_price_microdollars_per_million_tokens == live["rates"]["input_micro_per_million"], name
        assert ep.completion_price_microdollars_per_million_tokens == live["rates"]["output_micro_per_million"], name
        assert ep.published_prompt_price_microdollars_per_million_tokens == live["rates"]["input_micro_per_million"], name
        assert ep.published_completion_price_microdollars_per_million_tokens == live["rates"]["output_micro_per_million"], name
        assert ep.request_price_microdollars == live["request_fee_micro"], name
        assert ep.published_price_tiers == ep.price_tiers, name
        assert len(ep.price_tiers) == len(live["tiers"]), name
        for pt, lt in zip(ep.price_tiers, live["tiers"], strict=True):
            assert pt.max_prompt_tokens == lt["max_prompt_tokens"], name
            assert pt.prompt_price_microdollars_per_million_tokens == lt["rates"]["input_micro_per_million"], name
            assert pt.completion_price_microdollars_per_million_tokens == lt["rates"]["output_micro_per_million"], name
            assert pt.prompt_cached_price_microdollars_per_million_tokens == lt["rates"]["cached_input_micro_per_million"], name

        priced = endpoint_pricing_candidate(ep)
        assert priced["endpoint_id"] == live["id"], name
        assert priced["rates"] == live["rates"], name
        assert priced["request_fee_micro"] == live["request_fee_micro"], name
        assert priced["tiers"] == live["tiers"], name

        assert list(obs_models) == [live["model_id"]], (name, list(obs_models), live["model_id"])
        model = obs_models[live["model_id"]]
        assert model.id == live["model_id"], name
        assert model.provider == live["provider"], name

        max_tiers = max(max_tiers, len(ep.price_tiers))
        if ep.id != f"{ep.model_id}@{ep.provider}/prepaid":
            saw_custom_id = True

    assert seen_states == {"unchanged", "repriced", "retired"}
    assert max_tiers == 64
    assert saw_custom_id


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
        if not (
            vec["expect"]["refusal"] is not None
            and vec["expect"]["refusal"]["stage"] in edge_settles.EDGE_POLICY_REFUSAL_STAGES
        )
    ]
    ask_names = [
        vec["name"]
        for vec in built.vectors
        if vec["expect"]["ask"] is not None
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

    by_name = {vec["name"]: vec for vec in built.vectors}

    # Changing one byte in full (with full_sha256 and frontdoor_body updated to
    # agree) must fail TestComposeVectors for boundary:endpoint:retired and sync cases.
    batch_full_and_refusals: list[dict[str, Any]] = []
    for target_name in ("boundary:endpoint:retired", "word:mode:sync"):
        mut = copy.deepcopy(by_name[target_name])
        ask = mut["expect"]["ask"]
        orig_full = ask["full"]
        mut_full = orig_full.replace('"usage_type":"Credits"', '"usage_type":"credits"', 1)
        assert len(mut_full) == len(orig_full)
        assert sum(a != b for a, b in zip(orig_full, mut_full, strict=True)) == 1
        ask["full"] = mut_full
        ask["full_sha256"] = hashlib.sha256(mut_full.encode("utf-8")).hexdigest()
        fd = json.loads(ask["frontdoor_body"])
        fd["Full"] = base64.b64encode(mut_full.encode("utf-8")).decode("ascii")
        ask["frontdoor_body"] = json.dumps(fd, separators=(",", ":"))
        batch_full_and_refusals.append(mut)

    # Changing evaluated_charge (76 for 75), exclusion (custom_markup for
    # app_markup), or evaluate_error must each fail TestComposeVectors.
    mut_charge = copy.deepcopy(by_name["counted_refused:precedence:amount_over_usage"])
    assert mut_charge["expect"]["refusal"]["evaluated_charge"] == 75
    mut_charge["expect"]["refusal"]["evaluated_charge"] = 76
    batch_full_and_refusals.append(mut_charge)

    mut_excl = copy.deepcopy(by_name["exclusion:pair:app_markup+custom_markup"])
    assert mut_excl["expect"]["refusal"]["exclusion"] == "app_markup"
    mut_excl["expect"]["refusal"]["exclusion"] = "custom_markup"
    batch_full_and_refusals.append(mut_excl)

    mut_err = copy.deepcopy(by_name["counted_refused:unsupported_selected_endpoint"])
    assert mut_err["expect"]["refusal"]["evaluate_error"] == "unsupported_endpoint"
    mut_err["expect"]["refusal"]["evaluate_error"] = "arithmetic_overflow"
    batch_full_and_refusals.append(mut_err)

    batch1_path = tmp_path / "mutated_full_and_refusals.json"
    edge_settles.write_vectors(batch_full_and_refusals, batch1_path)
    batch1_res = _run_go_test("./internal/asyncsettle", "^TestComposeVectors$", vectors_path=batch1_path)
    assert batch1_res.returncode != 0
    batch1_out = batch1_res.stdout + batch1_res.stderr
    for vec in batch_full_and_refusals:
        assert f"--- FAIL: TestComposeVectors/{vec['name']}" in batch1_out

    # Changing one byte in money (with frontdoor_body updated to agree) must
    # fail TestComposeVectors for boundary:endpoint:retired and sync cases.
    batch_money: list[dict[str, Any]] = []
    for target_name in ("boundary:endpoint:retired", "word:mode:sync"):
        mut = copy.deepcopy(by_name[target_name])
        ask = mut["expect"]["ask"]
        orig_money = ask["money"]
        assert orig_money.endswith("}") and orig_money[-2].isdigit()
        bumped = str((int(orig_money[-2]) + 1) % 10)
        mut_money = orig_money[:-2] + bumped + "}"
        assert len(mut_money) == len(orig_money)
        assert sum(a != b for a, b in zip(orig_money, mut_money, strict=True)) == 1
        ask["money"] = mut_money
        fd = json.loads(ask["frontdoor_body"])
        fd["Money"] = base64.b64encode(mut_money.encode("utf-8")).decode("ascii")
        ask["frontdoor_body"] = json.dumps(fd, separators=(",", ":"))
        batch_money.append(mut)

    batch2_path = tmp_path / "mutated_money.json"
    edge_settles.write_vectors(batch_money, batch2_path)
    batch2_res = _run_go_test("./internal/asyncsettle", "^TestComposeVectors$", vectors_path=batch2_path)
    assert batch2_res.returncode != 0
    batch2_out = batch2_res.stdout + batch2_res.stderr
    for vec in batch_money:
        assert f"--- FAIL: TestComposeVectors/{vec['name']}" in batch2_out

    # Putting an unexpected Endpoint into frontdoor_body must fail
    # TestComposeVectors for async, sync, and retired-endpoint cases, and must
    # also fail answering mode in TestSettleVectors for async cases.
    batch_endpoint: list[dict[str, Any]] = []
    for target_name in ("boundary:hold:at", "word:mode:sync", "boundary:endpoint:retired"):
        mut = copy.deepcopy(by_name[target_name])
        fd = json.loads(mut["expect"]["ask"]["frontdoor_body"])
        fd["Endpoint"] = "different-endpoint"
        mut["expect"]["ask"]["frontdoor_body"] = json.dumps(fd, separators=(",", ":"))
        batch_endpoint.append(mut)

    batch3_path = tmp_path / "mutated_frontdoor_endpoint.json"
    edge_settles.write_vectors(batch_endpoint, batch3_path)
    batch3_res = _run_go_test("./internal/asyncsettle", "^TestComposeVectors$", vectors_path=batch3_path)
    assert batch3_res.returncode != 0
    batch3_out = batch3_res.stdout + batch3_res.stderr
    for vec in batch_endpoint:
        assert f"--- FAIL: TestComposeVectors/{vec['name']}" in batch3_out

    # Changing the expected settle charge on a policy_not_taken case (76 for 75)
    # and changing frontdoor_body on an answering-mode async case must each fail
    # TestSettleVectors.
    mut_not_taken = copy.deepcopy(by_name["counted_refused:admission:pilot_not_allowed"])
    assert mut_not_taken["settle"]["charge"] == 75
    mut_not_taken["settle"]["charge"] = 76

    mut_hold_over = copy.deepcopy(by_name["boundary:hold:over"])
    fd_over = json.loads(mut_hold_over["expect"]["ask"]["frontdoor_body"])
    assert fd_over["Charge"] == 75 and mut_hold_over["row"]["estimated_microdollars"] == 74
    fd_over["Charge"] = 74
    mut_hold_over["expect"]["ask"]["frontdoor_body"] = json.dumps(fd_over, separators=(",", ":"))

    batch4_vecs = [batch_endpoint[0], mut_not_taken, mut_hold_over]
    batch4_path = tmp_path / "mutated_edge_checks.json"
    edge_settles.write_vectors(batch4_vecs, batch4_path)
    batch4_res = _run_go_test("./internal/edge", "^TestSettleVectors$", vectors_path=batch4_path)
    assert batch4_res.returncode != 0
    batch4_out = batch4_res.stdout + batch4_res.stderr
    for vec in batch4_vecs:
        assert f"--- FAIL: TestSettleVectors/{vec['name']}" in batch4_out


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
