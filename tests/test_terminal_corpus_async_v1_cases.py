"""Tests for async-v1 counted corpus replay, discovery, pairwise, boundaries, and handoff behavior."""

from __future__ import annotations

import base64
import dataclasses
import json
import re
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from tests.fakes.spanner import make_fake_store
from tests.terminal_corpus import async_v1, async_v1_cases, async_v1_fixtures, observed
from tests.terminal_corpus._async_v1_test_helpers import (
    _PINNED_COERCION_PROBES,
    _PINNED_ERROR_CONTRACT,
    _PINNED_EXCLUSION_LOOP_FIELDS,
    _PINNED_INT64_MAX,
    _PINNED_INT64_OVER,
    _cached_corpus,
    _call_real_handle,
    _CountPointCall,
    _drain_real_lines,
    _fake_typed_store,
    _independent_exclusion_reason,
    _instrument_calls,
    _make_async_signature,
    _parse_bad_request,
    _replace_json_location_bytes,
    _replay_counted_case,
    _run_case_with_seeded_reservation,
    _schema_declared_classes,
    _selected_candidate,
    _selected_candidate_rates,
    _sig_parts,
    _strict_json_diffs,
    _unrounded_charge_numerator,
    invoke_case,
)
from trusted_router import billing_snapshot as billing
from trusted_router.async_settle_ticket import verify_lookup_ticket, verify_ticket
from trusted_router.services import async_settle_handler as handler
from trusted_router.services import shape_counts
from trusted_router.services.async_settle_memory import AMOUNT_CAP_MICRO, MemoryHandoff


@pytest.fixture(scope="module")
def corpus() -> tuple[async_v1.AsyncV1Case, ...]:
    return _cached_corpus()[0]


@pytest.fixture(scope="module")
def corpus_signatures() -> tuple[str, ...]:
    return _cached_corpus()[1]


# -- counted cases: handler, count point, and settle_names -------------------


def test_every_counted_case_matches_real_handler_and_settle_names(
    corpus: tuple[async_v1.AsyncV1Case, ...],
    corpus_signatures: tuple[str, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allowed = shape_counts.settle_names()
    has_live_ticket = False
    has_expired_ticket = False
    accepted_memory = 0
    accepted_outbox = 0
    accepted_sync = 0
    has_non_accepted = False
    unseeded_store = make_fake_store(request_record_write_mode="typed")

    for case, sig in zip(corpus, corpus_signatures, strict=True):
        assert case.counted is True, case.tag
        case_rt = case.handler_runtime()
        case_stg = case.handler_settings()
        parsed = handler.parse(case.wire_bytes())
        claims = handler.verify(parsed, case_rt, case.kind, async_v1.NOW)
        expected_sig = shape_counts.async_settle_signature(
            parsed, kind=case.kind, synchronous=case.synchronous
        )
        assert sig == expected_sig, case.tag
        assert allowed(sig), (case.tag, sig)

        is_live = claims.iat <= async_v1.NOW < claims.exp
        assert case.ticket_live == is_live, case.tag
        if is_live:
            has_live_ticket = True
        else:
            has_expired_ticket = True

        expected_call = _CountPointCall(
            signature=sig,
            kind=case.kind,
            synchronous=case.synchronous,
        )
        replay = _replay_counted_case(case, monkeypatch, shared_store=unseeded_store)
        assert replay.count_calls == (expected_call,), (case.tag, replay.count_calls)
        assert replay.tally_delta == {sig: 1}, (case.tag, replay.tally_delta)

        if case.accepted:
            assert case.expected.outcome == "accepted", case.tag
            assert case.expected.stage == "accepted", case.tag
            assert case.expected.status_code == (202 if case.mode == "async" else 200), case.tag
            _parsed, _claims, amount = async_v1.verify_accepted_case(case)
            evaluated = billing.evaluate(
                parsed.snapshot, parsed.terminal.selected_endpoint, parsed.raw, parsed.observed
            )
            expected_charge = evaluated.charge_micro if case.kind == "settle" else 0
            assert amount == expected_charge == parsed.terminal.charge_micro, case.tag
            assert parsed.terminal.usage == evaluated.usage, case.tag
            assert case.expected.expected_cost_microdollars == expected_charge, case.tag
            assert case.expected.claimed_cost_microdollars == expected_charge, case.tag

            expected_claims = claims.model_dump(mode="json")
            assert case_rt.signer is not None
            expected_claims.update(
                journal_region=case_rt.effective_journal_region,
                epoch=case_rt.epoch,
                iss=case_rt.signer.trusted.iss,
                aud="router-settlement",
            )
            if is_live and claims.epoch == case_rt.epoch and claims.journal_region == case_rt.effective_journal_region:
                verify_ticket(
                    parsed.ticket,
                    [case_rt.signer.trusted],
                    expected_claims,
                    async_v1.NOW,
                )
            elif not is_live:
                assert case.mode == "sync", case.tag
                with pytest.raises(ValueError, match="ticket validity"):
                    verify_ticket(
                        parsed.ticket,
                        [case_rt.signer.trusted],
                        expected_claims,
                        async_v1.NOW,
                    )

            assert replay.exc is None and replay.payload is not None, case.tag
            assert replay.status_code == case.expected.status_code, case.tag
            acceptance = replay.payload["data"]["acceptance"]
            settlement_view = replay.payload["data"]["trusted_router_settlement"]
            assert acceptance["payload_hash"] == billing.canonical_hash(parsed.terminal), case.tag
            assert settlement_view["cost_microdollars"] == expected_charge, case.tag
            if case.mode == "async":
                assert replay.status_code == 202, case.tag
                assert acceptance["status"] == "accepted", case.tag
                assert settlement_view["settlement_status"] == "pending", case.tag
                if case.fixture.name == "outbox":
                    accepted_outbox += 1
                    assert replay.outbox_count == 1 and replay.memory_count == 0, case.tag
                else:
                    accepted_memory += 1
                    assert replay.memory_count == 1 and replay.outbox_count == 0, case.tag
            else:
                accepted_sync += 1
                assert replay.status_code == 200, case.tag
                assert acceptance["status"] == "duplicate", case.tag
                expected_settlement = "settled" if case.kind == "settle" else "refunded"
                assert settlement_view["settlement_status"] == expected_settlement, case.tag
                assert replay.outbox_count == 0 and replay.memory_count == 0, case.tag
        else:
            has_non_accepted = True
            if case.expected.outcome == "sync_required":
                assert replay.exc is None and replay.payload is not None, case.tag
                assert replay.status_code == 200 == case.expected.status_code, case.tag
                assert replay.payload["data"]["acceptance"]["status"] == "sync_required", case.tag
                assert replay.payload["data"]["reason"] == case.expected.sync_required_reason, case.tag
                if case.expected.stage == "exclusion" and case.expected.sync_required_reason == "unsupported_cohort":
                    independent_excl = _independent_exclusion_reason(parsed.observed)
                    billing_excl = billing.exclusion(parsed.observed)
                    assert billing_excl == independent_excl, case.tag
                    handler_excl = billing_excl
                    if (
                        not case.synchronous
                        and claims.route_type == "decide"
                        and not case_stg.async_settle_decide_route
                    ):
                        handler_excl = "unsupported_route"
                    assert handler_excl == case.expected.exclusion_reason, case.tag
            else:
                assert replay.exc is not None, case.tag
                exc_val = replay.exc
                assert exc_val.status_code == case.expected.status_code, case.tag
                detail: Any = exc_val.detail
                err = detail["error"]
                expected_err_type, expected_err_msg = _PINNED_ERROR_CONTRACT[case.expected.status_code]
                assert err["type"] == expected_err_type == case.expected.error_type, case.tag
                assert err["message"] == expected_err_msg == case.expected.error_message, case.tag
                if case.expected.status_code == 409:
                    assert err["expected_cost_microdollars"] == case.expected.expected_cost_microdollars, case.tag
                    assert err["claimed_cost_microdollars"] == case.expected.claimed_cost_microdollars, case.tag
                elif case.expected.stage == "intent":
                    assert exc_val.__cause__ is None, case.tag
                    cand = next(
                        c
                        for c in parsed.snapshot.candidates
                        if c.endpoint_id == parsed.terminal.selected_endpoint
                    )
                    assert len(cand.endpoint_id) > 128 or len(cand.model_id) > 128, case.tag
                elif case.expected.status_code == 503:
                    assert exc_val.__cause__ is None, case.tag
                    assert exc_val.headers == {"Retry-After": "1"}, case.tag
                    assert case.expected.cause == "refill_unattached", case.tag
                    assert (
                        case.synchronous
                        and case.kind == "settle"
                        and case_stg.service_surface == "internal"
                    ), case.tag
                elif case.expected.cause:
                    assert async_v1.cause_label(exc_val.__cause__) == case.expected.cause, case.tag

    assert has_live_ticket and has_expired_ticket
    assert accepted_memory > 0 and accepted_sync >= 18 and accepted_outbox >= 4
    assert has_non_accepted


def _assert_corpus_size_and_acceptance_bounds(
    cases: Sequence[async_v1.AsyncV1Case],
    *,
    expected_observed: int,
) -> None:
    """Enforce the original size and acceptance bounds on non-observed cases only."""
    non_observed = [c for c in cases if not c.tag.startswith("observed:")]
    observed_cases = [c for c in cases if c.tag.startswith("observed:")]
    assert len(observed_cases) == expected_observed
    assert len(non_observed) + len(observed_cases) == len(cases)
    for case in observed_cases:
        assert case.counted, case.tag
        assert isinstance(case.expected, async_v1.ExpectedAnswer), case.tag
    assert 400 <= len(non_observed) <= 800
    assert 250 <= sum(1 for c in non_observed if c.accepted) <= 500


def test_generator_is_deterministic_and_within_size_bounds(
    corpus: tuple[async_v1.AsyncV1Case, ...],
) -> None:
    second = tuple(async_v1.generate_cases())
    assert corpus == second
    assert [c.wire_bytes() for c in corpus] == [c.wire_bytes() for c in second]
    assert len({c.tag for c in corpus}) == len(corpus)
    # Production's kinds that the generator has not of itself: as many as the
    # file has of this wire, which a gate's read adds to and nothing takes from.
    base = {async_v1.signature_of(case) for case in async_v1_cases._base_cases()}
    expected_observed = sum(
        1 for kind in observed.read_kinds() if observed.wire_of(kind) == "async-v1" and kind not in base)
    assert expected_observed >= 1_104
    _assert_corpus_size_and_acceptance_bounds(corpus, expected_observed=expected_observed)


def test_observed_counted_refusals_satisfy_corpus_bounds(
    corpus: tuple[async_v1.AsyncV1Case, ...],
    tmp_path: Path,
) -> None:
    """Counted-refusal observed kinds satisfy the bounds and cannot mask non-observed drift."""
    refusal_sigs = sorted({
        _make_async_signature(
            mode=mode,
            candidates=cand,
            route=route,
            stream=stream,
            raw=f"l{out_cls}000",
            usage=f"ll{out_cls}000",
            charge=charge_cls,
            observed_overrides={"route_type": "p", "streamed": stream, "tool_cost": "t"},
        )
        for mode in ("async", "sync")
        for cand in ("1", "s")
        for route in ("chat.completions", "responses")
        for stream in ("f", "t")
        for out_cls in ("0", "1", "s", "m", "l")
        for charge_cls in ("0", "1", "s", "m")
    })[:200]
    assert len(refusal_sigs) == 200
    kinds_file = tmp_path / "refusal_kinds.txt"
    kinds_file.write_text("\n".join(refusal_sigs) + "\n", encoding="utf-8")

    refusal_cases = observed.async_v1_cases(path=kinds_file)
    assert len(refusal_cases) == 200
    assert all(case.counted and not case.accepted for case in refusal_cases)

    existing_observed = sum(1 for c in corpus if c.tag.startswith("observed:"))
    combined = (*corpus, *refusal_cases)
    total_observed = existing_observed + len(refusal_cases)
    assert sum(1 for c in combined if c.accepted) < 250 + total_observed
    _assert_corpus_size_and_acceptance_bounds(combined, expected_observed=total_observed)

    # An excess of non-observed accepted cases still fails even beside refused observed cases.
    non_observed = [c for c in corpus if not c.tag.startswith("observed:")]
    accepted_sample = next(c for c in non_observed if c.accepted)
    excess = 501 - sum(1 for c in non_observed if c.accepted)
    over_accepted = (
        *non_observed,
        *(dataclasses.replace(accepted_sample, tag=f"extra:acc:{i}") for i in range(excess)),
        *refusal_cases,
    )
    assert sum(1 for c in over_accepted if c.accepted) <= 500 + len(refusal_cases)
    with pytest.raises(AssertionError):
        _assert_corpus_size_and_acceptance_bounds(over_accepted, expected_observed=len(refusal_cases))


# -- representatives and pinned pricing-unaccepted table ---------------------


def test_representatives_and_pricing_unaccepted_table_match_discovery_exactly() -> None:
    raw_dec = _schema_declared_classes(billing.RawUsage)
    usage_dec = _schema_declared_classes(billing.NormalizedUsage)
    obs_dec = _schema_declared_classes(billing.Eligibility)
    assert len(raw_dec) == 5
    assert len(usage_dec) == 6
    assert len(obs_dec) == 22
    declared_total = (
        sum(len(v) for v in raw_dec.values())
        + sum(len(v) for v in usage_dec.values())
        + sum(len(v) for v in obs_dec.values())
    )
    assert declared_total == 133

    reps, discovered_unaccepted = async_v1_cases.discover_representatives()
    assert discovered_unaccepted == async_v1_cases.DISCOVERED_PRICING_UNACCEPTED
    assert discovered_unaccepted == frozenset(async_v1_cases.PRICING_UNACCEPTED_TRIPLES)
    assert len(async_v1_cases.PRICING_UNACCEPTED_TRIPLES) == 29
    assert len(reps) + len(async_v1_cases.PRICING_UNACCEPTED_TRIPLES) == declared_total

    for triple, reason in async_v1_cases.PRICING_UNACCEPTED_TRIPLES.items():
        assert isinstance(reason, str) and reason.strip() and "\n" not in reason, triple
        assert triple not in reps

    # Independently verify every representative through real validation and field_class.
    snap_incl = billing.build_snapshot(
        [async_v1.make_endpoint(prompt_convention="includes_cache")], billing.Eligibility()
    )
    snap_excl = billing.build_snapshot(
        [async_v1.make_endpoint(prompt_convention="excludes_cache")], billing.Eligibility()
    )
    snaps = {
        "includes_cache": (snap_incl, async_v1.INCLUDES_CACHE_ENDPOINT_ID),
        "excludes_cache": (snap_excl, async_v1.EXCLUDES_CACHE_ENDPOINT_ID),
    }

    for (model_name, field_name, cls), rep in reps.items():
        if model_name == "raw":
            raw_dict: dict[str, Any] = {"input_tokens": 300_000, "output_tokens": 300_000}
            if cls == "-":
                assert rep is async_v1_fixtures.UNSET
            else:
                raw_dict[field_name] = rep
            validated_raw = billing.RawUsage.model_validate(raw_dict)
            billing.evaluate(snap_incl, async_v1.INCLUDES_CACHE_ENDPOINT_ID, validated_raw, billing.Eligibility())
            actual = shape_counts.field_class(
                field_name in validated_raw.model_fields_set, getattr(validated_raw, field_name)
            )
            assert actual == cls, (model_name, field_name, cls, rep, actual)
        elif model_name == "observed":
            obs_dict: dict[str, Any] = {} if cls == "-" else {field_name: rep}
            if cls == "-":
                assert rep is async_v1_fixtures.UNSET
            validated_obs = billing.parse_eligibility(json.dumps(obs_dict, separators=(",", ":")))
            billing.evaluate(
                snap_incl,
                async_v1.INCLUDES_CACHE_ENDPOINT_ID,
                billing.RawUsage(input_tokens=1, output_tokens=1),
                validated_obs,
            )
            actual = shape_counts.field_class(
                field_name in validated_obs.model_fields_set, getattr(validated_obs, field_name)
            )
            assert actual == cls, (model_name, field_name, cls, rep, actual)
        else:
            assert isinstance(rep, async_v1_cases.UsageWitness)
            snap, ep_id = snaps[rep.prompt_convention]
            validated_raw = billing.RawUsage.model_validate(rep.raw_usage)
            evaluated = billing.evaluate(snap, ep_id, validated_raw, billing.Eligibility())
            actual = shape_counts.field_class(
                field_name in evaluated.usage.model_fields_set,
                getattr(evaluated.usage, field_name),
            )
            assert actual == cls and getattr(evaluated.usage, field_name) == rep.value

    # Independently confirm every pricing-unaccepted triple fails billing.evaluate
    # with its specific billing.exclusion reason even though parse_eligibility accepts it.
    assert set(async_v1_cases.COUNTED_REPRESENTATIVES) == set(reps) | set(async_v1_cases.PRICING_UNACCEPTED_TRIPLES)
    for model_name, field_name, cls in async_v1_cases.PRICING_UNACCEPTED_TRIPLES:
        assert model_name == "observed"
        expected_reason = "untyped" if field_name == "typed" else field_name
        for candidate in async_v1_cases.CANDIDATES[cls]:
            obs_model = billing.parse_eligibility(json.dumps({field_name: candidate}))
            assert (
                shape_counts.field_class(True, getattr(obs_model, field_name)) == cls
            ), (field_name, cls, candidate)
            assert billing.exclusion(obs_model) == expected_reason
            with pytest.raises(ValueError, match=f"^{re.escape(expected_reason)}$"):
                billing.evaluate(
                    snap_incl,
                    async_v1.INCLUDES_CACHE_ENDPOINT_ID,
                    billing.RawUsage(input_tokens=1, output_tokens=1),
                    obs_model,
                )


# -- signature words, routes, charge classes, and boundaries -----------------


def test_words_routes_charge_classes_and_max_charge_boundaries(
    corpus: tuple[async_v1.AsyncV1Case, ...],
    corpus_signatures: tuple[str, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parts_list = [_sig_parts(sig) for sig in corpus_signatures]
    assert {p["kind"] for p in parts_list} == {"settle", "refund"}
    assert {p["mode"] for p in parts_list} == {"async", "sync"}
    assert {p["candidates"] for p in parts_list} == {"1", "s"}
    assert {p["route"] for p in parts_list} == set(shape_counts.ASYNC_ROUTES)
    assert {p["stream"] for p in parts_list} == {"f", "t"}
    assert {p["charge"] for p in parts_list} == {"0", "1", "s", "m", "l"}

    # Every reachable route word is classified to itself through the public signature function
    # and accepted in async mode (202).
    by_tag = {c.tag: c for c in corpus}
    for route in shape_counts.ASYNC_ROUTES:
        route_case = by_tag[f"word:route:{route}"]
        assert route_case.kind == "settle" and route_case.mode == "async", route
        assert route_case.accepted is True and route_case.expected.outcome == "accepted", route
        assert route_case.expected.stage == "accepted" and route_case.expected.status_code == 202, route
        async_v1.verify_accepted_case(route_case)
        assert _sig_parts(async_v1.signature_of(route_case))["route"] == route

    # Derive unreachable route words independently from production route registries.
    expected_unreachable = tuple(
        sorted(
            (
                set(shape_counts.ROUTES)
                | set(shape_counts.ROUTE_FAMILIES)
                | set(shape_counts.ROUTE_WORDS)
            )
            - set(shape_counts.ASYNC_ROUTES)
        )
    )
    assert expected_unreachable
    assert async_v1_cases.UNREACHABLE_ROUTE_WORDS == expected_unreachable
    allowed = shape_counts.settle_names()
    for word in expected_unreachable:
        sample_route = None if word == "none" else f"{word}.role" if word in shape_counts.ROUTE_FAMILIES else word
        if sample_route is not None:
            assert billing.exclusion(billing.Eligibility(route_type=sample_route)) == "unsupported_route"
        assert not allowed(_make_async_signature(route=word, observed_overrides={"route_type": "p"}))

    # Every charge size class is reached on settle through real prices, with every
    # non-over-cap witness explicitly accepted in async mode (202) through handler.handle.
    accepted_charge_witnesses = (
        ("word:charge:0:zero_tokens", "0"),
        ("word:charge:0:zero_rate", "0"),
        ("word:charge:1:min_charge", "1"),
        ("word:charge:1:exact", "1"),
        ("word:charge:s", "s"),
        ("word:charge:m", "m"),
        ("word:charge:l", "l"),
    )
    with _fake_typed_store(monkeypatch):
        for tag, expected_cls in accepted_charge_witnesses:
            case = by_tag[tag]
            assert case.kind == "settle" and case.mode == "async" and case.accepted is True, tag
            assert case.expected.outcome == "accepted" and case.expected.stage == "accepted" and case.expected.status_code == 202, tag
            async_v1.verify_accepted_case(case)
            assert _sig_parts(async_v1.signature_of(case))["charge"] == expected_cls, tag
            resp, exc, _counts = invoke_case(case)
            assert exc is None and resp is not None and resp.status_code == 202, tag
            payload = json.loads(bytes(resp.body))
            assert payload["data"]["acceptance"]["status"] == "accepted", tag
            assert payload["data"]["trusted_router_settlement"]["settlement_status"] == "pending", tag

    max_eval_sig_case = by_tag["word:charge:l:max_evaluated"]
    assert max_eval_sig_case.kind == "settle" and max_eval_sig_case.mode == "async"
    assert _sig_parts(async_v1.signature_of(max_eval_sig_case))["charge"] == "l"

    # Tell zero-tokens vs zero-rate and minimum-charge vs exact-1 apart by arithmetic on wire_bytes().
    for tag, check_fn in (
        ("word:charge:0:zero_tokens", lambda w, r: (
            w["raw_usage"]["input_tokens"] == 0 and w["raw_usage"]["output_tokens"] == 0
            and w["terminal"]["usage"]["total_prompt_tokens"] == 0 and w["terminal"]["usage"]["output_tokens"] == 0
            and r["input_micro_per_million"] > 0 and r["output_micro_per_million"] > 0 and w["terminal"]["charge_micro"] == 0
        )),
        ("word:charge:0:zero_rate", lambda w, r: (
            w["raw_usage"]["input_tokens"] > 0 and w["raw_usage"]["output_tokens"] > 0
            and w["terminal"]["usage"]["total_prompt_tokens"] > 0 and w["terminal"]["usage"]["output_tokens"] > 0
            and all(r[k] == 0 for k in ("input_micro_per_million", "output_micro_per_million", "cached_input_micro_per_million", "cache_creation_micro_per_million"))
            and _unrounded_charge_numerator(w) == 0 and w["terminal"]["charge_micro"] == 0
        )),
        ("word:charge:1:min_charge", lambda w, _r: (
            0 < (num := _unrounded_charge_numerator(w)) < 500_000
            and (num + 500_000) // 1_000_000 == 0 and w["terminal"]["charge_micro"] == 1
        )),
        ("word:charge:1:exact", lambda w, _r: (
            (num := _unrounded_charge_numerator(w)) == 1_000_000
            and (num + 500_000) // 1_000_000 == 1 and w["terminal"]["charge_micro"] == 1
        )),
    ):
        w = json.loads(by_tag[tag].wire_bytes())
        assert _selected_candidate(w)["tiers"] == [] and check_fn(w, _selected_candidate_rates(w)), tag

    # Maximum charge reachable through billing.evaluate is 4 * (MAX_INT // 1_000_000),
    # strictly below TerminalEnvelope's schema cap 2^63 - 1. Because it exceeds
    # MemoryHandoff's aggregate cap, the default memory fixture returns
    # handoff_queue_full while the outbox twin is accepted (202).
    max_case = by_tag["word:charge:l:max_evaluated"]
    max_outbox = by_tag["word:charge:l:max_evaluated:outbox"]
    assert max_case.handoff_fixture == "memory" and not max_case.accepted
    assert max_case.expected.outcome == "sync_required"
    assert max_case.expected.sync_required_reason == "handoff_queue_full"
    assert max_outbox.handoff_fixture == "outbox" and max_outbox.accepted
    assert max_outbox.expected.status_code == 202
    parsed_max, _claims, amount_max = async_v1.verify_accepted_case(max_outbox)
    assert amount_max == async_v1.MAX_EVALUATED_CHARGE_MICRO == 36_893_488_147_416
    assert amount_max > AMOUNT_CAP_MICRO
    assert amount_max < async_v1.INT64_MAX == _PINNED_INT64_MAX
    assert async_v1.INT64_OVER == _PINNED_INT64_OVER
    # Adding 1 token to output overflows checked(tokens * rate) in billing.evaluate.
    overflow_raw = billing.RawUsage(
        input_tokens=parsed_max.raw.input_tokens,
        output_tokens=parsed_max.raw.output_tokens + 1,
        cache_read_tokens=parsed_max.raw.cache_read_tokens,
        cache_creation_tokens=parsed_max.raw.cache_creation_tokens,
    )
    with pytest.raises(ValueError, match="arithmetic_overflow"):
        billing.evaluate(
            parsed_max.snapshot, parsed_max.terminal.selected_endpoint, overflow_raw, parsed_max.observed
        )

    # Exact 2^63 - 1 token ceiling passes at zero rate in async mode (202).
    max_tok_case = by_tag["word:boundary:int64_max_tokens"]
    assert max_tok_case.kind == "settle" and max_tok_case.mode == "async"
    assert max_tok_case.accepted is True and max_tok_case.expected.outcome == "accepted"
    assert max_tok_case.expected.stage == "accepted" and max_tok_case.expected.status_code == 202
    parsed_tok, _claims, amount_tok = async_v1.verify_accepted_case(max_tok_case)
    assert parsed_tok.raw.input_tokens == async_v1.INT64_MAX
    assert parsed_tok.terminal.usage.total_prompt_tokens == async_v1.INT64_MAX
    assert amount_tok == 0


def _assert_uint_bound_refusal(
    rc: async_v1.RefusedCase,
    *,
    section_path: tuple[str, ...],
    field_name: str,
    bad_val: int,
    expected_err_type: str,
    expected_loc: tuple[str, ...],
    expected_cause: str,
    check_other_fields: tuple[str, ...] = (),
    other_upper: int = _PINNED_INT64_MAX,
) -> None:
    wire_obj: Any = json.loads(rc.wire_bytes())
    node = wire_obj
    for key in section_path:
        node = node[key]
    assert node[field_name] == bad_val, rc.tag
    for other in check_other_fields:
        if other != field_name and other in node:
            assert 0 <= node[other] <= other_upper, (rc.tag, other)
    assert rc.cause == expected_cause, rc.tag
    with pytest.raises(HTTPException) as exc:
        handler.parse(rc.wire_bytes())
    assert exc.value.status_code == 400 and isinstance(exc.value.__cause__, ValidationError), rc.tag
    first_err = exc.value.__cause__.errors()[0]
    assert first_err["loc"] == expected_loc and first_err["type"] == expected_err_type, (rc.tag, first_err)


def test_boundaries_and_fixture_requirements_in_generated_corpus(
    corpus: tuple[async_v1.AsyncV1Case, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    by_tag = {c.tag: c for c in corpus}
    refused_by_tag = {rc.tag: rc for rc in async_v1.generate_refused_cases()}
    assert async_v1.INT64_MAX == _PINNED_INT64_MAX == (1 << 63) - 1
    assert async_v1.INT64_OVER == _PINNED_INT64_OVER == 1 << 63
    bounds = (("over_limit", _PINNED_INT64_OVER, "less_than_equal"), ("under_limit", -1, "greater_than_equal"))

    for prefix, bad_val, err_type in bounds:
        _assert_uint_bound_refusal(
            refused_by_tag[f"refused:{prefix}:charge_micro"],
            section_path=("terminal",), field_name="charge_micro", bad_val=bad_val,
            expected_err_type=err_type, expected_loc=("charge_micro",),
            expected_cause=f"{err_type}:charge_micro",
        )

    for raw_field in async_v1_cases.RAW_COUNTED_FIELDS:
        max_case = by_tag[f"boundary:int64_max:{raw_field}"]
        assert max_case.accepted, max_case.tag
        parsed_max, _claims, amount = async_v1.verify_accepted_case(max_case)
        assert getattr(parsed_max.raw, raw_field) == _PINNED_INT64_MAX and amount == 0
        if raw_field != "reasoning_tokens":
            assert sum(getattr(parsed_max.raw, f) for f in async_v1_cases.RAW_COUNTED_FIELDS if f != raw_field) == 0
        for prefix, bad_val, err_type in bounds:
            _assert_uint_bound_refusal(
                refused_by_tag[f"refused:{prefix}:{raw_field}"],
                section_path=("raw_usage",), field_name=raw_field, bad_val=bad_val,
                expected_err_type=err_type, expected_loc=(raw_field,),
                expected_cause=f"{err_type}:{raw_field}",
                check_other_fields=async_v1_cases.RAW_COUNTED_FIELDS,
            )

    reas_alone = by_tag["boundary:int64_max:reasoning_tokens_alone"]
    reas_wire = json.loads(reas_alone.wire_bytes())["raw_usage"]
    assert reas_alone.counted and not reas_alone.accepted
    assert reas_wire["reasoning_tokens"] == _PINNED_INT64_MAX and reas_wire["output_tokens"] == 0
    assert reas_alone.expected.status_code == 400 and reas_alone.expected.cause == "malformed_usage"

    def _u(u: int, t: int, o: int, cr: int = 0, cw: int = 0, r: int = 0) -> billing.NormalizedUsage:
        return billing.NormalizedUsage(
            uncached_input_tokens=u, total_prompt_tokens=t, output_tokens=o,
            cache_read_tokens=cr, cache_creation_tokens=cw, reasoning_tokens=r,
        )

    pinned_usage_fields = (
        "uncached_input_tokens", "total_prompt_tokens", "output_tokens",
        "cache_read_tokens", "cache_creation_tokens", "reasoning_tokens",
    )
    assert tuple(billing.NormalizedUsage.model_fields) == pinned_usage_fields
    expected_usage_max_models = {
        "uncached_input_tokens": _u(_PINNED_INT64_MAX, _PINNED_INT64_MAX, 0),
        "total_prompt_tokens": _u(_PINNED_INT64_MAX - 1, _PINNED_INT64_MAX, 0, cr=1),
        "output_tokens": _u(0, 0, _PINNED_INT64_MAX),
        "cache_read_tokens": _u(0, _PINNED_INT64_MAX, 0, cr=_PINNED_INT64_MAX),
        "cache_creation_tokens": _u(0, _PINNED_INT64_MAX, 0, cw=_PINNED_INT64_MAX),
        "reasoning_tokens": _u(0, 0, _PINNED_INT64_MAX, r=_PINNED_INT64_MAX),
    }
    for usage_field in billing.NormalizedUsage.model_fields:
        max_case = by_tag[f"boundary:int64_max:usage:{usage_field}"]
        assert max_case.accepted, max_case.tag
        parsed_max, _claims, amount = async_v1.verify_accepted_case(max_case)
        assert getattr(parsed_max.terminal.usage, usage_field) == _PINNED_INT64_MAX and amount == 0
        assert parsed_max.terminal.usage == expected_usage_max_models[usage_field], usage_field
        for prefix, bad_val, err_type in bounds:
            _assert_uint_bound_refusal(
                refused_by_tag[f"refused:{prefix}:usage:{usage_field}"],
                section_path=("terminal", "usage"), field_name=usage_field, bad_val=bad_val,
                expected_err_type=err_type, expected_loc=("usage", usage_field),
                expected_cause=f"{err_type}:usage.{usage_field}",
                check_other_fields=pinned_usage_fields, other_upper=_PINNED_INT64_MAX - 1,
            )

    for obs_field in ("app_markup", "custom_markup", "receipt_fee", "request_fee"):
        max_case = by_tag[f"boundary:int64_max:{obs_field}"]
        assert max_case.counted and not max_case.accepted
        assert json.loads(max_case.wire_bytes())["observed"] == {obs_field: _PINNED_INT64_MAX}
        assert max_case.expected.outcome == "sync_required"
        assert max_case.expected.sync_required_reason == "unsupported_cohort"
        assert max_case.expected.exclusion_reason == obs_field
        for prefix, bad_val, err_type in bounds:
            _assert_uint_bound_refusal(
                refused_by_tag[f"refused:{prefix}:{obs_field}"],
                section_path=("observed",), field_name=obs_field, bad_val=bad_val,
                expected_err_type=err_type, expected_loc=(obs_field,),
                expected_cause=f"{err_type}:{obs_field}",
            )

    # Tier threshold: one below, exact (inclusive lower tier), and one above (upper tier).
    tier_below = by_tag["boundary:tier:below"]
    tier_exact = by_tag["boundary:tier:exact"]
    tier_above = by_tag["boundary:tier:above"]
    _, _, amt_below = async_v1.verify_accepted_case(tier_below)
    _, _, amt_exact = async_v1.verify_accepted_case(tier_exact)
    _, _, amt_above = async_v1.verify_accepted_case(tier_above)
    assert tier_below.body["raw_usage"]["input_tokens"] == async_v1_cases.TIER_THRESHOLD - 1
    assert tier_exact.body["raw_usage"]["input_tokens"] == async_v1_cases.TIER_THRESHOLD
    assert tier_above.body["raw_usage"]["input_tokens"] == async_v1_cases.TIER_THRESHOLD + 1
    assert amt_below == 199_999 * 1 + 10_000 * 2
    assert amt_exact == 200_000 * 1 + 10_000 * 2
    assert amt_above == 200_001 * 2 + 10_000 * 4

    # Rounding overflow: exact adjacent effective products on the wire
    # (INT64_MAX - 500_000 fits; INT64_MAX - 499_999 overflows on +500_000).
    # The fitting neighbor exceeds MemoryHandoff's aggregate cap, so memory
    # answers handoff_queue_full while its outbox twin is accepted (202).
    fits = by_tag["boundary:overflow:rounding_add_500k_fits"]
    fits_outbox = by_tag["boundary:overflow:rounding_add_500k_fits:outbox"]
    overflows = by_tag["boundary:overflow:rounding_add_500k"]
    assert fits.handoff_fixture == "memory" and not fits.accepted
    assert fits.expected.sync_required_reason == "handoff_queue_full"
    assert fits_outbox.handoff_fixture == "outbox" and fits_outbox.accepted
    assert fits.wire_bytes() == fits_outbox.wire_bytes()
    _, _, amt_fits = async_v1.verify_accepted_case(fits_outbox)
    assert amt_fits == _PINNED_INT64_MAX // 1_000_000 > AMOUNT_CAP_MICRO

    wire_fits = json.loads(fits.wire_bytes())
    rates_fits = _selected_candidate_rates(wire_fits)
    raw_fits = wire_fits["raw_usage"]
    assert raw_fits["output_tokens"] == 0
    assert raw_fits.get("cache_read_tokens", 0) == 0
    assert raw_fits.get("cache_creation_tokens", 0) == 0
    eff_product_fits = raw_fits["input_tokens"] * rates_fits["input_micro_per_million"]
    assert eff_product_fits == _unrounded_charge_numerator(wire_fits) == _PINNED_INT64_MAX - 500_000
    assert billing.checked(eff_product_fits + 500_000) == _PINNED_INT64_MAX

    assert overflows.counted and not overflows.accepted
    wire_ov = json.loads(overflows.wire_bytes())
    rates_ov = _selected_candidate_rates(wire_ov)
    raw_ov = wire_ov["raw_usage"]
    assert raw_ov["output_tokens"] == 0
    assert raw_ov.get("cache_read_tokens", 0) == 0
    assert raw_ov.get("cache_creation_tokens", 0) == 0
    product_ov = billing.checked(raw_ov["input_tokens"] * rates_ov["input_micro_per_million"])
    assert product_ov == _PINNED_INT64_MAX - 499_999 == eff_product_fits + 1
    with pytest.raises(ValueError, match="^arithmetic_overflow$"):
        billing.checked(product_ov + 500_000)
    assert overflows.expected.status_code == 400
    assert overflows.expected.cause == "arithmetic_overflow"

    # Hold relations: async and sync witnesses honor declared hold_relation on both
    # reservation counters (credit_reserved_micro and key_reserved_micro) and settle cleanly.
    for rel, delta in (("under", 1), ("at", 0), ("over", -1)):
        case = by_tag[f"boundary:hold:{rel}"]
        sync_case = by_tag[f"boundary:hold:{rel}:sync"]
        assert case.accepted and not case.synchronous
        assert sync_case.accepted and sync_case.synchronous
        assert case.authorization_requirement.hold_relation == rel
        assert sync_case.authorization_requirement.hold_relation == rel
        charge = case.expected.expected_cost_microdollars
        assert charge is not None and charge >= 2
        expected_hold = charge + delta
        seeded_async = _run_case_with_seeded_reservation(case, monkeypatch)
        assert seeded_async.status_code == 202, rel
        assert seeded_async.reservation["credit_reserved_micro"] == expected_hold, rel
        assert seeded_async.reservation["key_reserved_micro"] == expected_hold, rel
        seeded_sync = _run_case_with_seeded_reservation(sync_case, monkeypatch)
        assert seeded_sync.status_code == 200, rel
        assert seeded_sync.reservation["credit_reserved_micro"] == expected_hold, rel
        assert seeded_sync.reservation["key_reserved_micro"] == expected_hold, rel
        assert seeded_sync.reservation["settled"] is True, rel
        assert seeded_sync.reservation["actual_micro"] == charge, rel

    for suffix, expected_status in (("", 202), (":sync", 200)):
        retired = by_tag[f"boundary:endpoint:retired{suffix}"]
        assert retired.accepted
        assert retired.authorization_requirement.endpoint_lifecycle == "retired"
        assert retired.authorization_requirement.repriced_prompt_price is None
        assert retired.authorization_requirement.repriced_completion_price is None
        retired_replay = _replay_counted_case(retired, monkeypatch)
        assert retired_replay.status_code == expected_status
        assert retired_replay.reservation is not None
        assert retired_replay.reservation["settled"] is (expected_status == 200)
        if expected_status == 200:
            assert retired_replay.reservation["actual_micro"] == retired.expected.expected_cost_microdollars

        repriced = by_tag[f"boundary:endpoint:repriced{suffix}"]
        assert repriced.accepted
        req = repriced.authorization_requirement
        assert req.endpoint_lifecycle == "repriced"
        frozen_rates = _selected_candidate_rates(json.loads(repriced.wire_bytes()))
        assert type(req.repriced_prompt_price) is int
        assert 0 <= req.repriced_prompt_price <= _PINNED_INT64_MAX
        assert type(req.repriced_completion_price) is int
        assert 0 <= req.repriced_completion_price <= _PINNED_INT64_MAX
        assert req.repriced_prompt_price != frozen_rates["input_micro_per_million"]
        assert req.repriced_completion_price != frozen_rates["output_micro_per_million"]
        repriced_replay = _replay_counted_case(repriced, monkeypatch)
        assert repriced_replay.status_code == expected_status
        assert repriced_replay.reservation is not None
        assert repriced_replay.reservation["settled"] is (expected_status == 200)
        if expected_status == 200:
            assert repriced_replay.reservation["actual_micro"] == repriced.expected.expected_cost_microdollars
    with pytest.raises(ValueError, match="repriced_prompt_price"):
        async_v1.AuthorizationRequirement(
            endpoint_lifecycle="repriced",
            repriced_prompt_price=None,
            repriced_completion_price=100,
        )
    with pytest.raises(ValueError, match="repriced_completion_price"):
        async_v1.AuthorizationRequirement(
            endpoint_lifecycle="repriced",
            repriced_prompt_price=100,
            repriced_completion_price=None,
        )


# -- singles and independent pairwise verification ---------------------------


def test_singles_and_all_counted_classes_covered_in_generated_corpus(
    corpus: tuple[async_v1.AsyncV1Case, ...],
    corpus_signatures: tuple[str, ...],
) -> None:
    by_tag = {case.tag: (case, sig) for case, sig in zip(corpus, corpus_signatures, strict=True)}
    base, base_sig = by_tag["baseline"]
    assert base.accepted
    base_parts = _sig_parts(base_sig)

    singles_seen: set[tuple[async_v1.ModelName, str, str]] = set()
    counted_seen: set[tuple[async_v1.ModelName, str, str]] = set()
    for case, sig in zip(corpus, corpus_signatures, strict=True):
        parts = _sig_parts(sig)
        for idx, field_name in enumerate(async_v1_cases.RAW_COUNTED_FIELDS):
            counted_seen.add(("raw", field_name, parts["raw"][idx]))
        for idx, field_name in enumerate(async_v1_cases.USAGE_COUNTED_FIELDS):
            counted_seen.add(("usage", field_name, parts["usage"][idx]))
        for idx, field_name in enumerate(async_v1_cases.OBSERVED_COUNTED_FIELDS):
            counted_seen.add(("observed", field_name, parts["observed"][idx]))

        if case.tag == "baseline" or case.tag.startswith("single:"):
            assert case.accepted, case.tag
            for idx, field_name in enumerate(async_v1_cases.RAW_COUNTED_FIELDS):
                singles_seen.add(("raw", field_name, parts["raw"][idx]))
            for idx, field_name in enumerate(async_v1_cases.USAGE_COUNTED_FIELDS):
                singles_seen.add(("usage", field_name, parts["usage"][idx]))
            for idx, field_name in enumerate(async_v1_cases.OBSERVED_COUNTED_FIELDS):
                singles_seen.add(("observed", field_name, parts["observed"][idx]))

        if case.tag.startswith("single:raw:"):
            _prefix, _model, field_name, cls = case.tag.split(":")
            f_idx = async_v1_cases.RAW_FIELD_INDEX[field_name]
            diffs = [
                i for i in range(len(async_v1_cases.RAW_COUNTED_FIELDS)) if parts["raw"][i] != base_parts["raw"][i]
            ]
            assert diffs == [f_idx], (case.tag, diffs)
            assert parts["raw"][f_idx] == cls
            assert parts["observed"] == base_parts["observed"]
            assert (parts["kind"], parts["mode"], parts["candidates"], parts["route"], parts["stream"]) == (
                base_parts["kind"], base_parts["mode"], base_parts["candidates"], base_parts["route"], base_parts["stream"]
            )
        elif case.tag.startswith("single:observed:"):
            _prefix, _model, field_name, cls = case.tag.split(":")
            f_idx = async_v1_cases.OBSERVED_FIELD_INDEX[field_name]
            diffs = [
                i for i in range(len(async_v1_cases.OBSERVED_COUNTED_FIELDS))
                if parts["observed"][i] != base_parts["observed"][i]
            ]
            assert diffs == [f_idx], (case.tag, diffs)
            assert parts["observed"][f_idx] == cls
            assert parts["raw"] == base_parts["raw"] and parts["usage"] == base_parts["usage"]
            expected_stream = "t" if (field_name == "streamed" and cls == "t") else base_parts["stream"]
            assert (parts["kind"], parts["mode"], parts["candidates"], parts["route"], parts["stream"]) == (
                base_parts["kind"], base_parts["mode"], base_parts["candidates"], base_parts["route"], expected_stream
            )
        elif case.tag.startswith("single:usage:uncached_input_tokens:"):
            cls = case.tag.rsplit(":", 1)[1]
            assert parts["usage"][async_v1_cases.USAGE_FIELD_INDEX["uncached_input_tokens"]] == cls
            assert parts["usage"][async_v1_cases.USAGE_FIELD_INDEX["total_prompt_tokens"]] == "l"

    assert singles_seen == set(async_v1_cases.REPRESENTATIVES)
    assert counted_seen == set(async_v1_cases.COUNTED_REPRESENTATIVES)


def _independent_feasible_pairs(*, accepted_only: bool) -> set[tuple[int, str, int, str]]:
    """Independently enumerate every feasible pair across the 39 parameters."""
    rank = {"0": 0, "1": 1, "s": 2, "m": 3, "l": 4}
    obs_dec = _schema_declared_classes(billing.Eligibility)
    excluded_obs: set[tuple[str, str]] = set()
    if accepted_only:
        samples: dict[str, Any] = {"n": None, "t": True, "f": False, "0": 0, "1": 1, "s": 250, "m": 25_000, "l": 100_000}
        for f, classes in obs_dec.items():
            for c in classes:
                if c not in ("-", "p") and billing.exclusion(billing.parse_eligibility(json.dumps({f: samples[c]}))) is not None:
                    excluded_obs.add((f, c))
    domains: list[tuple[str, ...]] = [
        ("settle", "refund"), ("async", "sync"), ("1", "s"),
        tuple(shape_counts.ASYNC_ROUTES), ("f", "t"), ("0", "1", "s", "m", "l"),
        *(_schema_declared_classes(billing.RawUsage)[f] for f in billing.RawUsage.model_fields),
        *(_schema_declared_classes(billing.NormalizedUsage)[f] for f in billing.NormalizedUsage.model_fields),
        *(tuple(c for c in obs_dec[f] if (f, c) not in excluded_obs) for f in billing.Eligibility.model_fields),
    ]
    names = [
        "kind", "mode", "candidates", "route", "stream", "charge",
        *(f"raw:{f}" for f in billing.RawUsage.model_fields),
        *(f"usage:{f}" for f in billing.NormalizedUsage.model_fields),
        *(f"observed:{f}" for f in billing.Eligibility.model_fields),
    ]

    def norm(c: str) -> str:
        return "0" if c == "-" else c

    def pair_ok(i: int, vi: str, j: int, vj: str) -> bool:
        pair = {names[i]: vi, names[j]: vj}
        if pair.get("kind") == "refund" and pair.get("charge", "0") != "0":
            return False
        if pair.get("route") == "decide" and (pair.get("stream") == "t" or pair.get("observed:streamed") == "t"):
            return False
        if pair.get("observed:route_type") == "-" and pair.get("route", "chat.completions") != "chat.completions":
            return False
        if "stream" in pair and "observed:streamed" in pair and ("f" if pair["observed:streamed"] == "-" else pair["observed:streamed"]) != pair["stream"]:
            return False
        if not accepted_only:
            if "usage:reasoning_tokens" in pair and "usage:output_tokens" in pair and rank[pair["usage:reasoning_tokens"]] > rank[pair["usage:output_tokens"]]:
                return False
            for part in ("usage:uncached_input_tokens", "usage:cache_read_tokens", "usage:cache_creation_tokens"):
                if part in pair and "usage:total_prompt_tokens" in pair and rank[pair[part]] > rank[pair["usage:total_prompt_tokens"]]:
                    return False
            return True
        if "raw:output_tokens" in pair and "usage:output_tokens" in pair and pair["raw:output_tokens"] != pair["usage:output_tokens"]:
            return False
        for suffix in ("cache_read_tokens", "cache_creation_tokens", "reasoning_tokens"):
            if f"raw:{suffix}" in pair and f"usage:{suffix}" in pair and norm(pair[f"raw:{suffix}"]) != pair[f"usage:{suffix}"]:
                return False
        for rk in ("raw:reasoning_tokens", "usage:reasoning_tokens"):
            for ok in ("raw:output_tokens", "usage:output_tokens"):
                if rk in pair and ok in pair and rank[norm(pair[rk])] > rank[pair[ok]]:
                    return False
        if "usage:uncached_input_tokens" in pair and "usage:total_prompt_tokens" in pair and rank[pair["usage:uncached_input_tokens"]] > rank[pair["usage:total_prompt_tokens"]]:
            return False
        for ck in ("raw:cache_read_tokens", "usage:cache_read_tokens", "raw:cache_creation_tokens", "usage:cache_creation_tokens"):
            if ck in pair and "usage:total_prompt_tokens" in pair and rank[norm(pair[ck])] > rank[pair["usage:total_prompt_tokens"]]:
                return False
        if "raw:input_tokens" in pair and "usage:uncached_input_tokens" in pair and rank[pair["raw:input_tokens"]] < rank[pair["usage:uncached_input_tokens"]]:
            return False
        if "raw:input_tokens" in pair and "usage:total_prompt_tokens" in pair and rank[pair["raw:input_tokens"]] > rank[pair["usage:total_prompt_tokens"]]:
            return False
        return True

    return {
        (i, vi, j, vj)
        for i in range(len(domains))
        for j in range(i + 1, len(domains))
        for vi in domains[i]
        for vj in domains[j]
        if pair_ok(i, vi, j, vj)
    }


def _pairs_from_signatures(signatures: tuple[str, ...] | list[str]) -> set[tuple[int, str, int, str]]:
    observed_pairs: set[tuple[int, str, int, str]] = set()
    for sig in signatures:
        p = _sig_parts(sig)
        vec = (p["kind"], p["mode"], p["candidates"], p["route"], p["stream"], p["charge"], *p["raw"], *p["usage"], *p["observed"])
        assert len(vec) == 39
        for i in range(39):
            for j in range(i + 1, 39):
                observed_pairs.add((i, vec[i], j, vec[j]))
    return observed_pairs


def test_pairwise_properties_hold_on_generated_corpus_checked_independently(
    corpus: tuple[async_v1.AsyncV1Case, ...],
    corpus_signatures: tuple[str, ...],
) -> None:
    expected_accepted = _independent_feasible_pairs(accepted_only=True)
    assert len(expected_accepted) == 6_759
    pair_sigs: list[str] = []
    accepted_sigs: list[str] = []
    for case, sig in zip(corpus, corpus_signatures, strict=True):
        parts = _sig_parts(sig)
        assert case.kind == parts["kind"] and case.mode == parts["mode"], case.tag
        if case.tag.startswith("pair:"):
            assert case.accepted is True and case.expected.outcome == "accepted", case.tag
            assert case.expected.stage == "accepted", case.tag
            assert case.expected.status_code == (202 if case.mode == "async" else 200), case.tag
            async_v1.verify_accepted_case(case)
            pair_sigs.append(sig)
        if case.accepted:
            assert case.expected.outcome == "accepted" and case.expected.stage == "accepted", case.tag
            assert case.expected.status_code == (202 if case.mode == "async" else 200), case.tag
            async_v1.verify_accepted_case(case)
            accepted_sigs.append(sig)
    assert pair_sigs
    assert _pairs_from_signatures(pair_sigs) == expected_accepted
    assert _pairs_from_signatures(accepted_sigs) == expected_accepted

    expected_counted = _independent_feasible_pairs(accepted_only=False)
    assert len(expected_counted) == 10_725
    assert _pairs_from_signatures(corpus_signatures) == expected_counted


def test_billing_exclusions_alone_pairs_and_string_cohorts_in_generated_corpus(
    corpus: tuple[async_v1.AsyncV1Case, ...],
    corpus_signatures: tuple[str, ...],
) -> None:
    loop_fields = _PINNED_EXCLUSION_LOOP_FIELDS
    assert async_v1_cases.BILLING_EXCLUSION_LOOP_FIELDS == loop_fields

    by_tag = {case.tag: case for case in corpus}
    for tag, literal_reason in (
        ("exclusion:single:untyped", "untyped"),
        ("exclusion:single:non_credits", "non_credits"),
        ("exclusion:single:settlement_authority", "settlement_authority"),
        ("exclusion:single:service_tier", "service_tier"),
    ):
        named_case = by_tag[tag]
        named_obs = billing.parse_eligibility(
            json.dumps(named_case.body["observed"], separators=(",", ":"))
        )
        assert (
            billing.exclusion(named_obs)
            == literal_reason
            == named_case.expected.exclusion_reason
        ), tag

    seen_single_loop: set[str] = set()
    seen_pair_loop: set[tuple[str, str]] = set()
    seen_non_loop: dict[str, tuple[str, str]] = {}

    for case, sig in zip(corpus, corpus_signatures, strict=True):
        obs = billing.parse_eligibility(json.dumps(case.body["observed"], separators=(",", ":")))
        excl = billing.exclusion(obs)
        independent_excl = _independent_exclusion_reason(obs)
        if excl is None and independent_excl is None:
            continue
        assert excl == independent_excl == case.expected.exclusion_reason, (
            case.tag, excl, independent_excl, case.expected.exclusion_reason
        )
        assert case.expected.outcome == "sync_required", case.tag
        assert case.expected.sync_required_reason == "unsupported_cohort", case.tag

        active_loop = [name for name in loop_fields if getattr(obs, name)]
        non_loop_reasons: list[str] = []
        if not obs.typed:
            non_loop_reasons.append("untyped")
        if obs.usage_type != "Credits":
            non_loop_reasons.append("non_credits")
        if obs.authority != "local":
            non_loop_reasons.append("settlement_authority")
        if obs.service_tier not in (None, "default"):
            non_loop_reasons.append("service_tier")

        if not active_loop and len(non_loop_reasons) == 1:
            reason = non_loop_reasons[0]
            assert excl == reason == case.expected.exclusion_reason, (
                case.tag, excl, reason, case.expected.exclusion_reason
            )
            parts = _sig_parts(sig)
            if reason == "non_credits":
                cls = parts["observed"][async_v1_cases.OBSERVED_FIELD_INDEX["usage_type"]]
                assert cls == "p"
                seen_non_loop[reason] = (obs.usage_type, cls)
            elif reason == "settlement_authority":
                cls = parts["observed"][async_v1_cases.OBSERVED_FIELD_INDEX["authority"]]
                assert cls == "p"
                seen_non_loop[reason] = (obs.authority, cls)
            elif reason == "service_tier":
                cls = parts["observed"][async_v1_cases.OBSERVED_FIELD_INDEX["service_tier"]]
                assert cls == "p"
                seen_non_loop[reason] = (str(obs.service_tier), cls)
            elif reason == "untyped":
                cls = parts["observed"][async_v1_cases.OBSERVED_FIELD_INDEX["typed"]]
                assert cls == "f"
                seen_non_loop[reason] = ("False", cls)

        if not non_loop_reasons:
            if len(active_loop) == 1:
                assert excl == active_loop[0] == case.expected.exclusion_reason
                seen_single_loop.add(active_loop[0])
            elif len(active_loop) == 2:
                pair = (active_loop[0], active_loop[1])
                assert excl == pair[0] == case.expected.exclusion_reason
                seen_pair_loop.add(pair)

    assert seen_single_loop == set(loop_fields)
    expected_pairs = {
        (loop_fields[i], loop_fields[j])
        for i in range(len(loop_fields))
        for j in range(i + 1, len(loop_fields))
    }
    assert seen_pair_loop == expected_pairs
    assert set(seen_non_loop) == {"untyped", "non_credits", "settlement_authority", "service_tier"}


def test_full_normalized_prompt_crossing_in_generated_corpus(
    corpus: tuple[async_v1.AsyncV1Case, ...],
    corpus_signatures: tuple[str, ...],
) -> None:
    ranges = {
        "0": (0, 0),
        "1": (1, 1),
        "s": (2, 999),
        "m": (1_000, 99_999),
        "l": (100_000, billing.MAX_INT),
    }
    classes = ("0", "1", "s", "m", "l")
    expected_quads = {
        (u, t, cr, cw)
        for u in classes
        for t in classes
        for cr in classes
        for cw in classes
        if ranges[u][0] + ranges[cr][0] + ranges[cw][0] <= ranges[t][1]
        and ranges[t][0] <= ranges[u][1] + ranges[cr][1] + ranges[cw][1]
    }
    assert len(expected_quads) == 175

    u_idx = async_v1_cases.USAGE_FIELD_INDEX["uncached_input_tokens"]
    t_idx = async_v1_cases.USAGE_FIELD_INDEX["total_prompt_tokens"]
    cr_idx = async_v1_cases.USAGE_FIELD_INDEX["cache_read_tokens"]
    cw_idx = async_v1_cases.USAGE_FIELD_INDEX["cache_creation_tokens"]

    observed_quads: set[tuple[str, str, str, str]] = set()
    observed_accepted_quads: set[tuple[str, str, str, str]] = set()
    for case, sig in zip(corpus, corpus_signatures, strict=True):
        usage = _sig_parts(sig)["usage"]
        quad = (usage[u_idx], usage[t_idx], usage[cr_idx], usage[cw_idx])
        observed_quads.add(quad)
        if case.accepted:
            observed_accepted_quads.add(quad)

    assert observed_quads == expected_quads
    assert observed_accepted_quads == expected_quads



_PINNED_LEXICAL_VARIANTS: tuple[str, ...] = (
    "enc:lexical:neg_zero_raw",
    "enc:lexical:neg_zero_usage",
    "enc:lexical:neg_zero_charge",
    "enc:lexical:neg_zero_observed",
    "enc:lexical:unicode_escape_value",
    "enc:lexical:unicode_escape_key",
    "enc:lexical:escaped_solidus",
    "enc:lexical:pretty_whitespace",
)


def test_parse_rejects_all_coercion_refused_cases_and_accepts_lexical_spellings(
    corpus: tuple[async_v1.AsyncV1Case, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Every value-type coercion probe lives in generate_refused_cases(), matches
    # the exact expected wire bytes for its single mutated JSON token, leaves
    # every other section valid, and fails parse on the targeted section only.
    coercion_cases = [
        rc for rc in async_v1.generate_refused_cases() if rc.tag.startswith("refused:coercion:")
    ]
    assert {rc.tag for rc in coercion_cases} == set(_PINNED_COERCION_PROBES)
    assert len(coercion_cases) == len(_PINNED_COERCION_PROBES)
    for rc in coercion_cases:
        probe = _PINNED_COERCION_PROBES[rc.tag]
        assert rc.raw_body is not None, rc.tag
        wire_bytes = rc.wire_bytes()
        expected_wire = _replace_json_location_bytes(rc.body, probe.path, probe.raw_token)
        assert wire_bytes == expected_wire, (rc.tag, probe.path, probe.raw_token)
        token_pattern = re.compile(
            rf'"{re.escape(probe.path[-1])}":{re.escape(probe.raw_token)}[,}}]'
        )
        assert token_pattern.search(wire_bytes.decode("utf-8")) is not None, (
            rc.tag,
            probe.raw_token,
        )

        wire_obj = json.loads(wire_bytes)
        diffs = _strict_json_diffs(rc.body, wire_obj)
        expected_val = json.loads(probe.raw_token)
        assert len(diffs) == 1, (rc.tag, diffs)
        assert diffs[0][0] == probe.path, (rc.tag, diffs[0][0], probe.path)
        assert type(diffs[0][2]) is type(expected_val) and diffs[0][2] == expected_val, (
            rc.tag,
            diffs[0][2],
            expected_val,
        )

        # Every non-targeted section of wire_bytes() must parse cleanly on its own.
        billing.parse_snapshot(json.dumps(wire_obj["billing_snapshot"], separators=(",", ":")))
        section = probe.path[0]
        if section == "raw_usage":
            billing.parse_envelope(json.dumps(wire_obj["terminal"], separators=(",", ":")))
            billing.parse_eligibility(json.dumps(wire_obj["observed"], separators=(",", ":")))
            with pytest.raises(ValidationError) as section_exc:
                billing.RawUsage.model_validate(wire_obj["raw_usage"])
        elif section == "terminal":
            billing.RawUsage.model_validate(wire_obj["raw_usage"])
            billing.parse_eligibility(json.dumps(wire_obj["observed"], separators=(",", ":")))
            with pytest.raises(ValidationError) as section_exc:
                billing.parse_envelope(json.dumps(wire_obj["terminal"], separators=(",", ":")))
        else:
            assert section == "observed", (rc.tag, section)
            billing.parse_envelope(json.dumps(wire_obj["terminal"], separators=(",", ":")))
            billing.RawUsage.model_validate(wire_obj["raw_usage"])
            with pytest.raises(ValidationError) as section_exc:
                billing.parse_eligibility(json.dumps(wire_obj["observed"], separators=(",", ":")))
        assert async_v1.cause_label(section_exc.value) == probe.cause, rc.tag

        actual = async_v1.check_refused_case(rc)
        assert actual == _parse_bad_request(probe.cause).as_tuple(), rc.tag

    # Pin all eight accepted lexical variants independently in the test and
    # verify the exact raw wire spelling and location of every single one.
    enc_cases = [c for c in corpus if c.raw_body is not None]
    assert tuple(c.tag for c in enc_cases) == _PINNED_LEXICAL_VARIANTS
    assert async_v1_cases.LEXICAL_ENCODING_VARIANT_NAMES == _PINNED_LEXICAL_VARIANTS
    neg_zero_specs: dict[str, tuple[tuple[str, ...], bytes, int, str | None]] = {
        "enc:lexical:neg_zero_raw": (("raw_usage", "cache_read_tokens"), b'"cache_read_tokens"', 1, None),
        "enc:lexical:neg_zero_usage": (("terminal", "usage", "reasoning_tokens"), b'"reasoning_tokens"', 1, None),
        "enc:lexical:neg_zero_charge": (("terminal", "charge_micro"), b'"charge_micro"', 0, "refund"),
        "enc:lexical:neg_zero_observed": (("observed", "app_markup"), b'"app_markup"', 0, None),
    }
    for case in enc_cases:
        assert case.raw_body is not None
        canonical_bytes = json.dumps(case.body, separators=(",", ":")).encode("utf-8")
        assert case.raw_body != canonical_bytes, case.tag
        if case.tag in neg_zero_specs:
            path, key_tok, rem_zero, req_kind = neg_zero_specs[case.tag]
            if req_kind is not None:
                assert case.kind == req_kind
            assert case.raw_body == _replace_json_location_bytes(case.body, path, "-0")
            assert case.raw_body.count(key_tok + b":-0") == 1
            if rem_zero:
                assert case.raw_body.count(key_tok + b":0") == rem_zero
        elif case.tag == "enc:lexical:unicode_escape_value":
            assert case.raw_body == canonical_bytes.replace(b'"chat.completions"', b'"\\u0063hat.completions"')
            assert b'"\\u0063hat.completions"' in case.raw_body and b'"chat.completions"' not in case.raw_body
        elif case.tag == "enc:lexical:unicode_escape_key":
            assert case.raw_body == canonical_bytes.replace(b'"raw_usage":', b'"\\u0072aw_usage":', 1)
            assert b'"\\u0072aw_usage":' in case.raw_body and b'"raw_usage":' not in case.raw_body
        elif case.tag == "enc:lexical:escaped_solidus":
            ep_bytes = case.body["terminal"]["selected_endpoint"].encode("utf-8")
            escaped_ep = ep_bytes.replace(b"/", b"\\/")
            assert b"/" in ep_bytes and case.raw_body == canonical_bytes.replace(ep_bytes, escaped_ep)
            assert escaped_ep in case.raw_body and ep_bytes not in case.raw_body
        elif case.tag == "enc:lexical:pretty_whitespace":
            assert case.raw_body == json.dumps(case.body, indent=2, sort_keys=True).encode("utf-8")
            assert b"\n  " in case.raw_body
            decoded_order = list(json.loads(case.raw_body).keys())
            assert decoded_order == sorted(case.body.keys()) and decoded_order != list(case.body.keys())
        else:
            raise AssertionError(f"unhandled lexical variant: {case.tag}")

        assert case.accepted is True, case.tag
        assert case.expected.outcome == "accepted", case.tag
        assert case.expected.stage == "accepted", case.tag
        assert case.mode == "async", case.tag
        assert case.expected.status_code == 202, case.tag
        assert case.fixture.async_settle_enabled is True, case.tag
        assert case.fixture.async_settle_protection is True, case.tag
        parsed_variant, _claims, amount_variant = async_v1.verify_accepted_case(case)
        parsed_canonical = handler.parse(canonical_bytes)
        assert parsed_variant == parsed_canonical, case.tag
        assert amount_variant == handler.price(parsed_canonical), case.tag
        assert async_v1.signature_of(case) == shape_counts.async_settle_signature(
            parsed_canonical, kind=case.kind, synchronous=case.synchronous
        )

    # Confirm all eight lexical witnesses are actually accepted (202) through handler.handle,
    # and confirm verify_accepted_case rejects disabled-admission cases even when wire bytes match.
    with _fake_typed_store(monkeypatch):
        for case in enc_cases:
            resp, exc, _counts = invoke_case(case)
            assert exc is None and resp is not None and resp.status_code == 202, case.tag
            payload = json.loads(bytes(resp.body))
            assert payload["data"]["acceptance"]["status"] == "accepted", case.tag
            assert payload["data"]["trusted_router_settlement"]["settlement_status"] == "pending", case.tag

    disabled_fixture = dataclasses.replace(enc_cases[0].fixture, async_settle_enabled=False)
    disabled_expected = async_v1.determine_expected_answer(
        enc_cases[0].body,
        kind=enc_cases[0].kind,
        mode=enc_cases[0].mode,
        fixture=disabled_fixture,
        now=async_v1.NOW,
        raw_body=enc_cases[0].raw_body,
    )
    assert disabled_expected.outcome == "sync_required" and disabled_expected.sync_required_reason == "disabled"
    with pytest.raises(ValueError, match="not accepted"):
        async_v1.verify_accepted_case(
            dataclasses.replace(enc_cases[0], fixture=disabled_fixture, expected=disabled_expected)
        )
    with pytest.raises(ValueError, match="failed acceptance gates"):
        async_v1.verify_accepted_case(dataclasses.replace(enc_cases[0], fixture=disabled_fixture))



def test_four_mode_and_liveness_combinations_through_real_handle_with_seeded_reservation(
    corpus: tuple[async_v1.AsyncV1Case, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert handler.time is not time and handler.time.monotonic() == 0.0
    by_tag = {c.tag: c for c in corpus}
    sync_refund = next(c for c in corpus if c.accepted and c.kind == "refund" and c.mode == "sync")

    # Matrix of (case, mode, live, accepted, fixture_name, status, acc_status, settle_or_reason, mem_n, out_n, settled).
    matrix: tuple[tuple[async_v1.AsyncV1Case, str, bool, bool, str | None, int, str, str, int, int, bool | None], ...] = (
        (by_tag["baseline"], "async", True, True, "memory", 202, "accepted", "pending", 1, 0, False),
        (by_tag["boundary:memory_cap:over:outbox"], "async", True, True, "outbox", 202, "accepted", "pending", 0, 1, False),
        (by_tag["counted_refused:expired_ticket_async"], "async", False, False, None, 200, "sync_required", "ticket_expired", 0, 0, False),
        (by_tag["word:mode:sync"], "sync", True, True, None, 200, "duplicate", "settled", 0, 0, True),
        (by_tag["word:ticket:expired_sync"], "sync", False, True, None, 200, "duplicate", "settled", 0, 0, True),
        (by_tag["word:kind:refund"], "async", True, True, "memory", 202, "accepted", "pending", 1, 0, None),
        (sync_refund, "sync", True, True, None, 200, "duplicate", "refunded", 0, 0, None),
    )
    for case, mode, live, accepted, fx_name, status, acc_st, detail_val, mem_n, out_n, settled in matrix:
        assert case.mode == mode and case.ticket_live is live and case.accepted is accepted, case.tag
        if fx_name is not None:
            assert case.handoff_fixture == fx_name, case.tag
        res = _run_case_with_seeded_reservation(case, monkeypatch)
        assert res.status_code == status == case.expected.status_code, case.tag
        assert res.payload["data"]["acceptance"]["status"] == acc_st, case.tag
        assert res.memory_count == mem_n and res.outbox_count == out_n, case.tag
        if acc_st == "sync_required":
            assert res.payload["data"]["reason"] == detail_val, case.tag
        else:
            assert res.payload["data"]["trusted_router_settlement"]["settlement_status"] == detail_val, case.tag
        if settled is True:
            assert res.reservation["actual_micro"] == case.expected.expected_cost_microdollars, case.tag
        elif settled is False:
            assert res.reservation["settled"] is False, case.tag

    # Re-sending the expired sync ticket in async mode returns ticket_expired without enqueuing.
    res_se_async = _run_case_with_seeded_reservation(by_tag["word:ticket:expired_sync"], monkeypatch, synchronous_override=False)
    assert res_se_async.status_code == 200
    assert res_se_async.payload["data"]["acceptance"]["status"] == "sync_required"
    assert res_se_async.payload["data"]["reason"] == "ticket_expired"
    assert res_se_async.outbox_count == 0 and res_se_async.memory_count == 0


def test_intent_id_length_boundaries_and_precedence_through_real_handle(
    corpus: tuple[async_v1.AsyncV1Case, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    by_tag = {c.tag: c for c in corpus}

    # Accepted 128-character endpoint_id and model_id cases in both async and sync modes.
    for tag, mode, field_name in (
        ("boundary:intent_id:endpoint_128:async", "async", "endpoint_id"),
        ("boundary:intent_id:endpoint_128:sync", "sync", "endpoint_id"),
        ("boundary:intent_id:model_128:async", "async", "model_id"),
        ("boundary:intent_id:model_128:sync", "sync", "model_id"),
    ):
        case = by_tag[tag]
        assert case.counted and case.accepted and case.mode == mode, tag
        assert case.expected.stage == "accepted", tag
        assert case.expected.status_code == (202 if mode == "async" else 200), tag
        cand = case.body["billing_snapshot"]["candidates"][0]
        other_field = "model_id" if field_name == "endpoint_id" else "endpoint_id"
        assert len(cand[field_name]) == 128, tag
        assert len(cand[other_field]) <= 128, tag

        seeded = _run_case_with_seeded_reservation(case, monkeypatch)
        assert seeded.status_code == case.expected.status_code, tag
        if mode == "async":
            assert seeded.status_code == 202 and seeded.memory_count == 1 and seeded.outbox_count == 0, tag
            assert seeded.payload["data"]["acceptance"]["status"] == "accepted", tag
            assert seeded.payload["data"]["trusted_router_settlement"]["settlement_status"] == "pending", tag
        else:
            assert seeded.status_code == 200 and seeded.outbox_count == 0 and seeded.memory_count == 0, tag
            assert seeded.payload["data"]["trusted_router_settlement"]["settlement_status"] == "settled", tag
            assert seeded.reservation["actual_micro"] == case.expected.expected_cost_microdollars, tag

    # Refused 129-character endpoint_id and model_id cases in both modes, plus expired async precedence:
    # confirm pricing itself succeeds and refusal occurs specifically in intent() (full handle replay
    # is covered by test_post_count_refusal_specs_witnesses_implied_probes_and_storage_faults).
    for tag, mode, field_name, expected_cause, expect_live in (
        ("counted_refused:intent_id:endpoint_129:async", "async", "endpoint_id", "endpoint_id_length", True),
        ("counted_refused:intent_id:endpoint_129:sync", "sync", "endpoint_id", "endpoint_id_length", True),
        ("counted_refused:intent_id:model_129:async", "async", "model_id", "model_id_length", True),
        ("counted_refused:intent_id:model_129:sync", "sync", "model_id", "model_id_length", True),
        ("counted_refused:precedence:intent_over_expired_async", "async", "endpoint_id", "endpoint_id_length", False),
    ):
        case = by_tag[tag]
        assert case.counted and not case.accepted and case.mode == mode and case.ticket_live is expect_live, tag
        cand = case.body["billing_snapshot"]["candidates"][0]
        other_field = "model_id" if field_name == "endpoint_id" else "endpoint_id"
        assert len(cand[field_name]) == 129 and len(cand[other_field]) <= 128, tag
        assert case.expected.stage == "intent" and case.expected.cause == expected_cause, tag
        parsed = handler.parse(case.wire_bytes())
        claims = handler.verify(parsed, case.handler_runtime(), case.kind, async_v1.NOW)
        if not expect_live:
            assert claims.exp <= async_v1.NOW, tag
        amount = handler.price(parsed)
        with pytest.raises(HTTPException) as intent_exc:
            handler.intent(parsed, claims, amount)
        assert intent_exc.value.status_code == 400 and intent_exc.value.__cause__ is None, tag


def test_admission_branches_and_generated_cases_through_real_handle(
    corpus: tuple[async_v1.AsyncV1Case, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    by_tag = {c.tag: c for c in corpus}
    no_adm = by_tag["counted_refused:admission:runtime_without_admission"]
    disabled = by_tag["counted_refused:admission:disabled"]
    disabled_over_stale = by_tag["counted_refused:precedence:disabled_over_stale_epoch"]

    assert no_adm.fixture.admission is None and no_adm.fixture.async_settle_enabled is True
    assert disabled.fixture.admission is not None and disabled.fixture.async_settle_enabled is False
    assert disabled_over_stale.fixture.async_settle_enabled is False
    assert disabled_over_stale.body["terminal"]["epoch"] == async_v1.STALE_EPOCH != async_v1.EPOCH

    # Generated settlement-admission refusal cases carry an eligible ticket, exact baseline
    # signature, independent settlement admission state, and zero store writes on seeded replay.
    baseline_sig = async_v1.signature_of(by_tag["baseline"])
    for tag, expected_reason in (
        ("counted_refused:admission:admission_stale", "admission_stale"),
        ("counted_refused:admission:drain_unhealthy", "drain_unhealthy"),
        ("counted_refused:admission:cap_exceeded", "cap_exceeded"),
    ):
        adm_case = by_tag[tag]
        assert adm_case.fixture.admission is not None, tag
        assert adm_case.fixture.settlement_admission is not async_v1.INHERIT_ADMISSION, tag
        assert async_v1.signature_of(adm_case) == baseline_sig, tag
        adm_rt = adm_case.handler_runtime()
        assert adm_rt.signer is not None, tag
        assert verify_lookup_ticket(
            adm_case.body["settlement_ticket"], [adm_rt.signer.trusted], async_v1.NOW
        ).async_eligible is True, tag
        settlement_adm = adm_case.fixture.effective_settlement_admission()
        if expected_reason == "admission_stale":
            assert settlement_adm is None and adm_rt.admission is None
        elif expected_reason == "drain_unhealthy":
            assert settlement_adm is not None and settlement_adm.health_p95_age_seconds == 10.0
            assert adm_rt.admission is not None and adm_rt.admission.health is not None
            assert adm_rt.admission.health.p95_age_seconds == 10.0
        else:
            assert settlement_adm is not None and settlement_adm.tier == 2 and settlement_adm.pending_micro == 25_000_001
            assert adm_rt.admission is not None
            cached = adm_rt.admission.entries[async_v1.WORKSPACE_ID][1]
            assert cached is not None and cached.tier == 2 and cached.pending_micro == 25_000_001
        seeded_adm = _run_case_with_seeded_reservation(adm_case, monkeypatch)
        assert seeded_adm.status_code == 200 and seeded_adm.payload["data"]["reason"] == expected_reason
        assert seeded_adm.outbox_count == 0 and seeded_adm.memory_count == 0, tag

    for dis_case in (disabled, disabled_over_stale):
        seeded = _run_case_with_seeded_reservation(dis_case, monkeypatch)
        assert seeded.status_code == 200 and seeded.payload["data"]["reason"] == "disabled"
        assert seeded.outbox_count == 0 and seeded.memory_count == 0, dis_case.tag

    with _fake_typed_store(monkeypatch):
        # Ticket signed with async_eligible=False still returns not_eligible under a healthy runtime.
        resp_no_adm, exc_no_adm, _ = invoke_case(
            no_adm, runtime=async_v1.CORPUS_FIXTURE.build_runtime(), synchronous=False
        )
        assert exc_no_adm is None and resp_no_adm is not None and resp_no_adm.status_code == 200
        assert json.loads(bytes(resp_no_adm.body))["data"]["reason"] == "not_eligible"

        # When admission is enabled, disabled_over_stale reaches fresh verify_ticket and raises 401.
        resp_stale, stale_exc, _ = invoke_case(
            disabled_over_stale,
            runtime=async_v1.CORPUS_FIXTURE.build_runtime(),
            settings=async_v1.CORPUS_FIXTURE.build_settings(),
            synchronous=False,
        )
        assert resp_stale is None and stale_exc is not None and stale_exc.status_code == 401

        # Verify determine_expected_answer predicts every remaining admission branch on alternate fixtures.
        base, expired_case = by_tag["baseline"], by_tag["counted_refused:expired_ticket_async"]
        fx, adm = async_v1.HandlerFixture, async_v1.AdmissionState
        for label, probe_case, probe_fixture, expected_reason in (
            ("expired_beats_disabled", expired_case, fx(async_settle_enabled=False), "ticket_expired"),
            ("region_not_accepting", base, fx(async_settle_accept_regions="us-west1"), "unsupported_cohort"),
            ("pilot_not_allowed", base, fx(async_settle_pilot_workspaces="ws-other"), "not_eligible"),
            ("eligible_ticket_without_runtime_admission", base, fx(admission=None), "admission_stale"),
            ("drain_unhealthy", base, fx(admission=adm(health_p95_age_seconds=10.0)), "drain_unhealthy"),
            ("cap_exceeded", base, fx(admission=adm(pending_micro=10**12, tier=2, read_pending_micro=10**12, read_tier=2)), "cap_exceeded"),
            ("memory_mode_no_queue", base, fx.memory_no_queue(), "handoff_unhealthy"),
            ("memory_mode_writer_stopped", base, fx.memory_writer_stopped(), "handoff_unhealthy"),
        ):
            predicted = async_v1.determine_expected_answer(
                probe_case.body, kind=probe_case.kind, mode=probe_case.mode, fixture=probe_fixture, now=async_v1.NOW
            )
            resp_probe, exc_probe, _ = invoke_case(
                probe_case, runtime=probe_fixture.build_runtime(), settings=probe_fixture.build_settings()
            )
            assert exc_probe is None and resp_probe is not None and resp_probe.status_code == 200 == predicted.status_code, label
            payload_probe = json.loads(bytes(resp_probe.body))
            assert predicted.outcome == "sync_required" and payload_probe["data"]["acceptance"]["status"] == "sync_required", label
            assert payload_probe["data"]["reason"] == expected_reason == predicted.sync_required_reason, label

        # Sync settle on internal surface predicts and raises 503 refill_unattached.
        sync_case = by_tag["word:mode:sync"]
        internal_fixture = fx(service_surface="internal")
        predicted_sync_internal = async_v1.determine_expected_answer(
            sync_case.body, kind=sync_case.kind, mode=sync_case.mode, fixture=internal_fixture, now=async_v1.NOW
        )
        assert predicted_sync_internal.outcome == "error" and predicted_sync_internal.status_code == 503
        assert predicted_sync_internal.error_type == "service_unavailable"
        resp_unavail, unavail_exc, _ = invoke_case(
            sync_case, runtime=internal_fixture.build_runtime(), settings=internal_fixture.build_settings(), synchronous=True
        )
        assert resp_unavail is None and unavail_exc is not None and unavail_exc.status_code == 503
        assert unavail_exc.detail["error"]["type"] == "service_unavailable"  # type: ignore[index]


def test_memory_handoff_fixture_decisions_caps_paired_cases_and_queue_refusals(
    corpus: tuple[async_v1.AsyncV1Case, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    by_tag = {c.tag: c for c in corpus}

    # Production default fixture is an empty running memory handoff queue.
    default_rt = async_v1.CORPUS_FIXTURE.build_runtime()
    default_stg = async_v1.CORPUS_FIXTURE.build_settings()
    assert default_stg.async_settle_handoff_mode == "memory"
    assert isinstance(default_rt.memory, MemoryHandoff)
    assert default_rt.memory.accepting is True and default_rt.memory.thread.is_alive() is True
    assert not default_rt.memory.index

    # Healthy accepted cap-minus-one (999,999) and exact cap (1,000,000) under memory handoff.
    for cap_tag, expected_charge in (
        ("boundary:memory_cap:below", AMOUNT_CAP_MICRO - 1),
        ("boundary:memory_cap:at", AMOUNT_CAP_MICRO),
    ):
        cap_case = by_tag[cap_tag]
        assert cap_case.handoff_fixture == "memory" and cap_case.accepted, cap_tag
        assert cap_case.mode == "async" and cap_case.expected.outcome == "accepted", cap_tag
        assert cap_case.expected.status_code == 202, cap_tag
        assert json.loads(cap_case.wire_bytes())["terminal"]["charge_micro"] == expected_charge, cap_tag
        assert cap_case.expected.expected_cost_microdollars == expected_charge, cap_tag
        async_v1.verify_accepted_case(cap_case)
        res_cap = _run_case_with_seeded_reservation(cap_case, monkeypatch)
        assert res_cap.status_code == 202 == cap_case.expected.status_code, cap_tag
        assert res_cap.payload["data"]["acceptance"]["status"] == "accepted", cap_tag
        assert res_cap.payload["data"]["trusted_router_settlement"]["cost_microdollars"] == expected_charge, cap_tag
        assert res_cap.memory_count == 1 and res_cap.outbox_count == 0, cap_tag

    assert AMOUNT_CAP_MICRO == 1_000_000
    assert json.loads(by_tag["boundary:memory_cap:below"].wire_bytes())["terminal"]["charge_micro"] == 999_999
    assert json.loads(by_tag["boundary:memory_cap:at"].wire_bytes())["terminal"]["charge_micro"] == 1_000_000
    assert json.loads(by_tag["boundary:memory_cap:over:memory"].wire_bytes())["terminal"]["charge_micro"] == 1_000_001
    assert json.loads(by_tag["boundary:memory_cap:over:outbox"].wire_bytes())["terminal"]["charge_micro"] == 1_000_001
    assert by_tag["boundary:memory_cap:over:outbox"].expected.expected_cost_microdollars == 1_000_001

    # Every over-cap async case is generated on both memory (handoff_queue_full) and outbox (202 accepted).
    for mem_tag, outbox_tag, exact_over_charge in (
        ("word:charge:l:max_evaluated", "word:charge:l:max_evaluated:outbox", async_v1.MAX_EVALUATED_CHARGE_MICRO),
        ("boundary:overflow:rounding_add_500k_fits", "boundary:overflow:rounding_add_500k_fits:outbox", _PINNED_INT64_MAX // 1_000_000),
        ("boundary:memory_cap:over:memory", "boundary:memory_cap:over:outbox", AMOUNT_CAP_MICRO + 1),
    ):
        mem_case = by_tag[mem_tag]
        outbox_case = by_tag[outbox_tag]
        assert mem_case.handoff_fixture == "memory" and not mem_case.accepted, mem_tag
        assert mem_case.expected.outcome == "sync_required", mem_tag
        assert mem_case.expected.status_code == 200, mem_tag
        assert mem_case.expected.sync_required_reason == "handoff_queue_full", mem_tag
        assert json.loads(mem_case.wire_bytes())["terminal"]["charge_micro"] == exact_over_charge > AMOUNT_CAP_MICRO, mem_tag

        assert outbox_case.handoff_fixture == "outbox" and outbox_case.accepted, outbox_tag
        assert outbox_case.expected.outcome == "accepted", outbox_tag
        assert outbox_case.expected.status_code == 202, outbox_tag
        assert json.loads(outbox_case.wire_bytes())["terminal"]["charge_micro"] == exact_over_charge, outbox_tag
        assert outbox_case.expected.expected_cost_microdollars == exact_over_charge, outbox_tag
        assert mem_case.wire_bytes() == outbox_case.wire_bytes(), (mem_tag, outbox_tag)

        res_mem = _run_case_with_seeded_reservation(mem_case, monkeypatch)
        assert res_mem.status_code == 200, mem_tag
        assert res_mem.payload["data"]["acceptance"]["status"] == "sync_required", mem_tag
        assert res_mem.payload["data"]["reason"] == "handoff_queue_full", mem_tag
        assert res_mem.memory_count == 0 and res_mem.outbox_count == 0, mem_tag

        res_out = _run_case_with_seeded_reservation(outbox_case, monkeypatch)
        assert res_out.status_code == 202, outbox_tag
        assert res_out.payload["data"]["acceptance"]["status"] == "accepted", outbox_tag
        assert res_out.outbox_count == 1 and res_out.memory_count == 0, outbox_tag

    # Writer not running is its own generated case answering 200 handoff_unhealthy.
    stopped_case = by_tag["counted_refused:admission:memory_writer_stopped"]
    assert stopped_case.handoff_fixture == "memory_writer_stopped" and not stopped_case.accepted
    assert stopped_case.expected.status_code == 200
    assert stopped_case.expected.sync_required_reason == "handoff_unhealthy"
    res_stopped = _run_case_with_seeded_reservation(stopped_case, monkeypatch)
    assert res_stopped.status_code == 200
    assert res_stopped.payload["data"]["acceptance"]["status"] == "sync_required"
    assert res_stopped.payload["data"]["reason"] == "handoff_unhealthy"
    assert res_stopped.memory_count == 0 and res_stopped.outbox_count == 0

    # Check across the entire corpus that changing only the handoff configuration
    # from memory to outbox preserves every unrelated fixture difference and
    # changes the answer only for the three over-cap memory cases (memory cap vs
    # outbox) and the three stale cached-workspace boundary cases (cached_only
    # memory admission vs outbox read-through refresh).
    outbox_bodies = {
        c.wire_bytes() for c in corpus if c.handoff_fixture == "outbox"
    }
    over_cap_differing: list[str] = []
    cached_stale_differing: list[str] = []
    cached_reason_differing: dict[str, tuple[str | None, str | None]] = {}
    for case in corpus:
        if case.handoff_fixture != "memory":
            continue
        outbox_fixture = dataclasses.replace(
            case.fixture,
            name="outbox",
            async_settle_handoff_mode="outbox",
        )
        outbox_ans = async_v1.determine_expected_answer(
            case.body,
            kind=case.kind,
            mode=case.mode,
            fixture=outbox_fixture,
            now=async_v1.NOW,
            raw_body=case.raw_body,
            mutation=case.expected.mutation,
        )
        if outbox_ans != case.expected:
            if outbox_ans.outcome == "sync_required":
                cached_reason_differing[case.tag] = (
                    case.expected.sync_required_reason,
                    outbox_ans.sync_required_reason,
                )
            else:
                assert outbox_ans.outcome == "accepted", case.tag
                if case.expected.sync_required_reason == "handoff_queue_full":
                    over_cap_differing.append(case.tag)
                    assert case.wire_bytes() in outbox_bodies, case.tag
                else:
                    assert case.expected.sync_required_reason == "admission_stale", case.tag
                    cached_stale_differing.append(case.tag)
    assert set(over_cap_differing) == {
        "word:charge:l:max_evaluated",
        "boundary:overflow:rounding_add_500k_fits",
        "boundary:memory_cap:over:memory",
    }
    assert set(cached_stale_differing) == {
        "boundary:admission:cached_workspace_age_5",
        "boundary:admission:cached_workspace_age_6",
        "boundary:admission:cached_workspace_future",
    }
    assert cached_reason_differing == {
        "counted_refused:admission:placeholder_without_health": ("admission_stale", "drain_unhealthy"),
        "counted_refused:admission:stale_workspace_age_5_over_cap": ("admission_stale", "cap_exceeded"),
    }

    # Verify declarative fixture predictions against a real MemoryHandoff
    # (both unstarted writer and real started thread).
    real_running = MemoryHandoff(clock=lambda: 10.0)
    with _fake_typed_store(monkeypatch):
        try:
            real_unstarted = MemoryHandoff(clock=lambda: 10.0)
            real_running.thread.start()
            real_probes: tuple[tuple[str, MemoryHandoff, async_v1.HandoffFixtureName, int, str, int, str | None], ...] = (
                ("real_unstarted", real_unstarted, "memory_writer_stopped", 5, "sync_required", 200, "handoff_unhealthy"),
                ("real_running_over", real_running, "memory", AMOUNT_CAP_MICRO + 1, "sync_required", 200, "handoff_queue_full"),
                ("real_running_small", real_running, "memory", 5, "accepted", 202, None),
            )
            for label, mem_q, fx_name, inp, exp_out, exp_status, exp_reason in real_probes:
                rt_real = async_v1.Runtime(
                    async_v1.make_signer(), async_v1.CORPUS_FIXTURE.build_runtime().admission,
                    async_v1.JOURNAL_REGION, async_v1.EPOCH, memory=mem_q,
                )
                probe_case = async_v1.build_case(
                    raw_usage={"input_tokens": inp, "output_tokens": 0}, prompt_price=1_000_000,
                    completion_price=0, fixture=fx_name, tag=f"probe:{label}",
                )
                assert probe_case.handoff_fixture == fx_name and probe_case.expected.outcome == exp_out, label
                assert probe_case.expected.status_code == exp_status and probe_case.expected.sync_required_reason == exp_reason, label
                resp, exc, _ = invoke_case(probe_case, runtime=rt_real, synchronous=False)
                assert exc is None and resp is not None and resp.status_code == exp_status, label
                payload = json.loads(bytes(resp.body))
                if exp_reason is not None:
                    assert payload["data"]["reason"] == exp_reason and not mem_q.index, label
                else:
                    assert payload["data"]["acceptance"]["status"] == "accepted", label
        finally:
            real_running.close()


def test_counted_domain_model_liveness_and_handler_precedence(
    corpus: tuple[async_v1.AsyncV1Case, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    by_tag = {c.tag: c for c in corpus}
    one_second_earlier = async_v1.build_case(
        raw_usage={"input_tokens": 100, "output_tokens": 50}, ticket_now=async_v1.NOW - 1, tag="live_one_second_earlier"
    )
    assert one_second_earlier.ticket_live and one_second_earlier.counted and one_second_earlier.expected.outcome == "accepted"
    assert not by_tag["word:ticket:expired_sync"].ticket_live and by_tag["word:ticket:expired_sync"].counted

    excluded_all_three = by_tag["counted_refused:precedence:exclusion_over_amount_and_usage"]
    excluded_prompt_output = by_tag["counted_refused:precedence:exclusion_over_amount_and_usage:prompt_output"]
    amount_over_usage = by_tag["counted_refused:precedence:amount_over_usage"]
    intent_over_expired = by_tag["counted_refused:precedence:intent_over_expired_async"]
    disabled_over_stale = by_tag["counted_refused:precedence:disabled_over_stale_epoch"]

    prompt_output_excl_sig = _make_async_signature(raw="ss---", usage="sss000", charge="l", observed_overrides={"tool_cost": "t"})
    assert async_v1.signature_of(excluded_prompt_output) == prompt_output_excl_sig
    excl_gaps = async_v1.gaps(
        _drain_real_lines(shape_counts.SETTLES.metric, {prompt_output_excl_sig: 1}, shape_counts.settle_names()), corpus
    )
    assert excl_gaps.missing == () and excl_gaps.covered_total == 1

    def _expected_count(c: async_v1.AsyncV1Case) -> list[_CountPointCall]:
        return [_CountPointCall(signature=async_v1.signature_of(c), kind=c.kind, synchronous=c.synchronous)]

    for excl_case in (excluded_all_three, excluded_prompt_output):
        with (
            _instrument_calls(monkeypatch, handler, "price") as price_calls,
            _instrument_calls(monkeypatch, billing, "require_eligible") as req_calls,
        ):
            resp, exc, counts = _call_real_handle(
                monkeypatch, excl_case.wire_bytes(), kind=excl_case.kind, fixture=excl_case.fixture, synchronous=excl_case.synchronous
            )
        assert exc is None and resp is not None and resp.status_code == 200 and counts == _expected_count(excl_case), excl_case.tag
        payload = json.loads(bytes(resp.body))
        assert payload["data"]["acceptance"]["status"] == "sync_required" and payload["data"]["reason"] == "unsupported_cohort"
        assert price_calls == [] and req_calls == [], (excl_case.tag, price_calls, req_calls)

        parsed_excl = handler.parse(excl_case.wire_bytes())
        assert billing.exclusion(parsed_excl.observed) == "tool_cost", excl_case.tag
        eligible_obs = billing.Eligibility(route_type=parsed_excl.observed.route_type, streamed=parsed_excl.observed.streamed)
        eligible_input = dataclasses.replace(parsed_excl, observed=eligible_obs)
        eval_excl = billing.evaluate(parsed_excl.snapshot, parsed_excl.terminal.selected_endpoint, parsed_excl.raw, eligible_obs)
        assert eval_excl.charge_micro != parsed_excl.terminal.charge_micro and eval_excl.usage != parsed_excl.terminal.usage
        with pytest.raises(HTTPException) as downstream_amt:
            handler.price(eligible_input)
        assert downstream_amt.value.status_code == 409, excl_case.tag
        with pytest.raises(HTTPException) as downstream_usage:
            handler.price(dataclasses.replace(eligible_input, terminal=parsed_excl.terminal.model_copy(update={"charge_micro": eval_excl.charge_micro})))
        assert downstream_usage.value.status_code == 400 and async_v1.cause_label(downstream_usage.value.__cause__) == "usage mismatch"

    with (
        _instrument_calls(monkeypatch, handler, "price") as price_calls,
        _instrument_calls(monkeypatch, billing, "validate_envelope") as ve_calls,
        _instrument_calls(monkeypatch, handler, "intent") as intent_calls,
    ):
        resp, exc, counts = _call_real_handle(
            monkeypatch, amount_over_usage.wire_bytes(), kind=amount_over_usage.kind,
            fixture=amount_over_usage.fixture, synchronous=amount_over_usage.synchronous,
        )
    assert resp is None and exc is not None and exc.status_code == 409 and counts == _expected_count(amount_over_usage)
    assert len(price_calls) == 1 and not price_calls[0].returned and ve_calls == [] and intent_calls == []
    parsed_aou = handler.parse(amount_over_usage.wire_bytes())
    eval_aou = billing.evaluate(parsed_aou.snapshot, parsed_aou.terminal.selected_endpoint, parsed_aou.raw, parsed_aou.observed)
    assert billing.exclusion(parsed_aou.observed) is None and eval_aou.charge_micro == 75 and parsed_aou.terminal.charge_micro == 999_999
    assert eval_aou.usage != parsed_aou.terminal.usage
    with pytest.raises(HTTPException) as aou_usage:
        handler.price(dataclasses.replace(parsed_aou, terminal=parsed_aou.terminal.model_copy(update={"charge_micro": eval_aou.charge_micro})))
    assert aou_usage.value.status_code == 400 and async_v1.cause_label(aou_usage.value.__cause__) == "usage mismatch"

    with (
        _instrument_calls(monkeypatch, handler, "price") as price_calls,
        _instrument_calls(monkeypatch, handler, "intent") as intent_calls,
        _instrument_calls(monkeypatch, handler, "verify_ticket") as vt_calls,
    ):
        resp, exc, counts = _call_real_handle(
            monkeypatch, intent_over_expired.wire_bytes(), kind=intent_over_expired.kind,
            fixture=intent_over_expired.fixture, synchronous=False,
        )
    assert resp is None and exc is not None and exc.status_code == 400 and exc.__cause__ is None
    assert counts == _expected_count(intent_over_expired) and len(price_calls) == 1 and price_calls[0].returned
    assert len(intent_calls) == 1 and not intent_calls[0].returned and vt_calls == []
    expired_ctrl = by_tag["counted_refused:expired_ticket_async"]
    with _instrument_calls(monkeypatch, handler, "verify_ticket") as vt_calls:
        ctrl_resp, ctrl_exc, ctrl_counts = _call_real_handle(
            monkeypatch, expired_ctrl.wire_bytes(), kind=expired_ctrl.kind, fixture=expired_ctrl.fixture
        )
    assert ctrl_exc is None and ctrl_resp is not None and ctrl_resp.status_code == 200
    assert json.loads(bytes(ctrl_resp.body))["data"]["reason"] == "ticket_expired" and len(ctrl_counts) == 1 and vt_calls == []

    with _instrument_calls(monkeypatch, handler, "verify_ticket") as vt_calls:
        resp, exc, counts = _call_real_handle(
            monkeypatch, disabled_over_stale.wire_bytes(), kind=disabled_over_stale.kind,
            fixture=disabled_over_stale.fixture, synchronous=False,
        )
    assert exc is None and resp is not None and resp.status_code == 200
    assert json.loads(bytes(resp.body))["data"]["reason"] == "disabled" and counts == _expected_count(disabled_over_stale) and vt_calls == []
    with _instrument_calls(monkeypatch, handler, "verify_ticket") as vt_calls:
        ctrl_resp, ctrl_exc, ctrl_counts = _call_real_handle(
            monkeypatch, disabled_over_stale.wire_bytes(), kind=disabled_over_stale.kind,
            fixture=async_v1.CORPUS_FIXTURE, synchronous=False,
        )
    assert ctrl_resp is None and ctrl_exc is not None and ctrl_exc.status_code == 401
    assert str(ctrl_exc.__cause__) == "ticket binding" and len(ctrl_counts) == 1 and len(vt_calls) == 1 and not vt_calls[0].returned


def _decode_jws_claims(token: str) -> dict[str, Any]:
    """Decode the JWS payload segment directly without calling production ticket validation."""
    payload_b64 = token.split(".")[1]
    padded = payload_b64 + "=" * (-len(payload_b64) % 4)
    decoded: dict[str, Any] = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
    return decoded


def test_literal_decision_boundary_witnesses_in_generated_corpus(
    corpus: tuple[async_v1.AsyncV1Case, ...],
) -> None:
    """Verify literal boundary inputs and outcomes across tickets, freshness, caps, tiers, and schema lengths."""
    by_tag = {c.tag: c for c in corpus}
    refused_by_tag = {rc.tag: rc for rc in async_v1.generate_refused_cases()}
    expected_outcomes: dict[str, tuple[int, str | None]] = {
        "boundary:ticket_ttl:299": (202, None),
        "boundary:ticket_expiry:before": (202, None), "boundary:ticket_expiry:at": (200, "ticket_expired"),
        "boundary:ticket_expiry:after": (200, "ticket_expired"),
        "boundary:ticket_clock_offset:minus_60": (202, None), "boundary:ticket_clock_offset:minus_59": (202, None),
        **{f"boundary:admission:cached_{kind}_{lbl}": (202, None) if lbl == "age_4" else (200, "admission_stale")
           for kind in ("workspace", "health") for lbl in ("age_4", "age_5", "age_6", "future")},
        "boundary:admission:cached_workspace_value_none": (200, "admission_stale"),
        **{f"boundary:outbox:durable_health_{lbl}": (202, None) if lbl == "age_4" else (200, "drain_unhealthy")
           for lbl in ("age_4", "age_5", "age_6", "future")},
        "boundary:outbox:health_refresh_healthy": (202, None), "boundary:outbox:health_refresh_p95_5": (202, None),
        "counted_refused:admission:outbox_health_refresh_unhealthy": (200, "drain_unhealthy"),
        **{f"boundary:admission_cap:tier{t}:{lbl}": (200, "cap_exceeded") if lbl == "above" else (202, None)
           for t in (1, 2, 3) for lbl in ("below", "exact", "above")},
        **{f"boundary:admission_cap:pilot_override:tier{t}:{lbl}": (200, "cap_exceeded") if lbl == "above" else (202, None)
           for t in (1, 2) for lbl in ("exact", "above")},
        "boundary:admission_cap:pilot_override:tier2:below_amount": (200, "cap_exceeded"),
        "boundary:admission_cap:pilot_override:tier1:lowered_above": (200, "cap_exceeded"),
        "boundary:admission_cap:pilot_override:tier2:raised_above_default": (202, None),
        "boundary:admission:region_explicit_serving_region": (202, None),
        "counted_refused:admission:region_unpinned_serving_region": (200, "unsupported_cohort"),
        **{f"boundary:tier:{lbl}": (202, None) for lbl in (
            "below", "exact", "above", "total_prompt_includes_cache", "finite_last_tier_fallback",
            "middle_tier_excludes_cache", "middle_tier_excludes_cache_creation",
        )},
        **{f"boundary:intent_id:{fld}_{n}:{m}": (202 if m == "async" else 200, None)
           for fld in ("endpoint", "model") for n in (127, 128) for m in ("async", "sync")},
        "counted_refused:intent_id:endpoint_512:async": (400, None),
        **{f"boundary:schema:{kind}_{n}": (202, None) for kind in ("candidates", "tiers", "nonce", "ticket_key_id") for n in (63, 64)},
        "boundary:schema:min_identity_and_nonce": (202, None),
        "boundary:status_url:reserved_chars": (202, None),
    }
    for tag, (exp_status, exp_reason) in expected_outcomes.items():
        case = by_tag[tag]
        assert (case.expected.status_code, case.expected.sync_required_reason) == (exp_status, exp_reason), (tag, case.expected)

    # Ticket TTL, expiry, and clock-skew claims decoded from wire bytes.
    ttl_299 = _decode_jws_claims(json.loads(by_tag["boundary:ticket_ttl:299"].wire_bytes())["settlement_ticket"])
    assert ttl_299["exp"] - ttl_299["iat"] == 299 and ttl_299["iat"] <= async_v1.NOW < ttl_299["exp"]
    ttl_301 = _decode_jws_claims(json.loads(refused_by_tag["refused:ticket:ttl_exceeds_max"].wire_bytes())["settlement_ticket"])
    assert ttl_301["exp"] - ttl_301["iat"] == 301
    for tag, exp_offset in (("boundary:ticket_expiry:before", 1), ("boundary:ticket_expiry:at", 0), ("boundary:ticket_expiry:after", -1)):
        claims = _decode_jws_claims(json.loads(by_tag[tag].wire_bytes())["settlement_ticket"])
        assert claims["exp"] - async_v1.NOW == exp_offset and claims["exp"] - claims["iat"] == 300, (tag, claims)
    for tag, iat_offset in (("boundary:ticket_clock_offset:minus_60", 0), ("boundary:ticket_clock_offset:minus_59", -1)):
        claims = _decode_jws_claims(json.loads(by_tag[tag].wire_bytes())["settlement_ticket"])
        assert claims["iat"] - async_v1.NOW == iat_offset and claims["exp"] - claims["iat"] == 300, (tag, claims)
    skew_61 = _decode_jws_claims(json.loads(refused_by_tag["refused:ticket_clock_offset_minus_61"].wire_bytes())["settlement_ticket"])
    assert skew_61["iat"] - async_v1.NOW == 1

    # Cached workspace and health ages inspected directly from each case's built AdmissionCache.
    for kind in ("workspace", "health"):
        for lbl, expected_age in (("age_4", 4.0), ("age_5", 5.0), ("age_6", 6.0), ("future", -1.0)):
            tag = f"boundary:admission:cached_{kind}_{lbl}"
            adm = by_tag[tag].handler_runtime().admission
            assert adm is not None and adm.health is not None
            cached_at, _entry = adm.entries[async_v1.WORKSPACE_ID]
            ws_age, health_age = adm.clock() - cached_at, adm.clock() - adm.health.observed_at
            assert (ws_age, health_age) == ((expected_age, 0.0) if kind == "workspace" else (0.0, expected_age)), (tag, ws_age, health_age)

    # Durable health observation ages and p95 values inspected from health_read().
    for tag, exp_obs_age, exp_hb_age, exp_p95 in (
        ("boundary:outbox:durable_health_age_4", 4, 0, 4.0), ("boundary:outbox:durable_health_age_5", 5, 0, 4.0),
        ("boundary:outbox:durable_health_age_6", 6, 0, 4.0), ("boundary:outbox:durable_health_future", -1, -1, 4.0),
        ("boundary:outbox:health_refresh_healthy", 1, 0, 4.0), ("boundary:outbox:health_refresh_p95_5", 1, 0, 5.0),
        ("counted_refused:admission:outbox_health_refresh_unhealthy", 1, 0, 6.0),
    ):
        adm = by_tag[tag].handler_runtime().admission
        assert adm is not None and adm.health is None and adm.health_read is not None
        rec = adm.health_read()
        assert isinstance(rec, dict)
        wall = adm.wall_clock()
        assert (wall - rec["observed_at"], wall - rec["worker_heartbeat"], rec["p95_age_seconds"]) == (exp_obs_age, exp_hb_age, exp_p95), (tag, rec)

    # Admission tier pending costs inspected from cached entry and live read().
    for tier, cap in ((1, 100_000), (2, 25_000_000), (3, 100_000_000)):
        for lbl, expected_pending in (("below", cap - 1), ("exact", cap), ("above", cap + 1)):
            tag = f"boundary:admission_cap:tier{tier}:{lbl}"
            adm = by_tag[tag].handler_runtime().admission
            assert adm is not None
            _cached_at, cached_entry = adm.entries[async_v1.WORKSPACE_ID]
            read_entry = adm.read(async_v1.WORKSPACE_ID)
            assert cached_entry is not None and read_entry is not None
            assert (cached_entry.tier, cached_entry.pending_micro) == (tier, expected_pending) == (read_entry.tier, read_entry.pending_micro), tag

    for tier, eff_cap in ((2, 5_000_000), (1, 100_000)):
        for lbl, expected_pending in (("exact", eff_cap), ("above", eff_cap + 1)):
            tag = f"boundary:admission_cap:pilot_override:tier{tier}:{lbl}"
            case = by_tag[tag]
            assert case.handler_settings().async_settle_pilot_cap_micro == 5_000_000, tag
            adm = case.handler_runtime().admission
            assert adm is not None
            _cached_at, cached_entry = adm.entries[async_v1.WORKSPACE_ID]
            read_entry = adm.read(async_v1.WORKSPACE_ID)
            assert cached_entry is not None and read_entry is not None
            assert (cached_entry.tier, cached_entry.pending_micro) == (tier, expected_pending) == (read_entry.tier, read_entry.pending_micro), tag
    for tag, exp_pilot, exp_tier, exp_pending in (
        ("boundary:admission_cap:pilot_override:tier1:lowered_above", 50_000, 1, 50_001),
        ("boundary:admission_cap:pilot_override:tier2:raised_above_default", 30_000_000, 2, 25_000_001),
    ):
        pcase = by_tag[tag]
        assert pcase.handler_settings().async_settle_pilot_cap_micro == exp_pilot, tag
        padm = pcase.handler_runtime().admission
        assert padm is not None
        _ca, ce = padm.entries[async_v1.WORKSPACE_ID]
        re_val = padm.read(async_v1.WORKSPACE_ID)
        assert ce is not None and (ce.tier, ce.pending_micro) == (exp_tier, exp_pending) == (re_val.tier, re_val.pending_micro), tag
    unpinned_stg = by_tag["counted_refused:admission:region_unpinned_serving_region"].handler_settings()
    assert unpinned_stg.serving_region == "" and unpinned_stg.primary_region == "us-central1"
    assert unpinned_stg.async_settle_accept_regions == "us-central1" and not unpinned_stg.async_settle_accept_region_allowed()
    pinned_stg = by_tag["boundary:admission:region_explicit_serving_region"].handler_settings()
    assert pinned_stg.serving_region == "us-central1" and pinned_stg.primary_region == "us-central1"
    assert pinned_stg.async_settle_accept_regions == "us-central1" and pinned_stg.async_settle_accept_region_allowed()
    for tag, accept_regions, exp_allowed in (
        ("boundary:admission:region_secondary_serving_allowed", "us-west1", True),
        ("counted_refused:admission:region_secondary_serving_denied", "us-central1", False),
    ):
        sec_case = by_tag[tag]
        sec_rt, sec_stg = sec_case.handler_runtime(), sec_case.handler_settings()
        assert sec_rt.region == "us-west1" and sec_rt.effective_journal_region == "us-central1", tag
        assert sec_stg.serving_region == "us-west1" and sec_stg.primary_region == "us-central1", tag
        assert sec_stg.async_settle_accept_regions == accept_regions, tag
        assert sec_stg.async_settle_accept_region_allowed() is exp_allowed, tag
        sec_wire = json.loads(sec_case.wire_bytes())
        assert _decode_jws_claims(sec_wire["settlement_ticket"])["journal_region"] == "us-central1", tag
        assert sec_wire["terminal"]["journal_region"] == "us-central1", tag
    for tag, exp_overlap, exp_excluded, exp_allowed in (
        ("counted_refused:admission:fastpath_workspace_excluded", "", True, False),
        ("boundary:admission:fastpath_overlap_allowed", async_v1.WORKSPACE_ID, False, True),
    ):
        fp_stg = by_tag[tag].handler_settings()
        assert fp_stg.fastpath_pilot_workspaces == async_v1.WORKSPACE_ID, tag
        assert fp_stg.async_settle_fastpath_overlap_workspaces == exp_overlap, tag
        assert fp_stg.async_settle_fastpath_excludes(async_v1.WORKSPACE_ID) is exp_excluded, tag
        assert fp_stg.async_settle_pilot_allows(async_v1.WORKSPACE_ID) is exp_allowed, tag
    for tag, exp_reserved, exp_excluded, exp_allowed in (
        ("counted_refused:admission:fastpath_all_reserved_excluded", async_v1.WORKSPACE_ID, True, False),
        ("boundary:admission:fastpath_all_unreserved_allowed", "", False, True),
    ):
        fp_all_stg = by_tag[tag].handler_settings()
        assert fp_all_stg.storage_backend == "spanner-clickhouse" and fp_all_stg.fastpath_pilot_all is True, tag
        assert fp_all_stg.async_settle_pilot_workspaces == "", tag
        assert fp_all_stg.async_settle_fastpath_reserved_workspaces == exp_reserved, tag
        assert fp_all_stg.async_settle_fastpath_excludes(async_v1.WORKSPACE_ID) is exp_excluded, tag
        assert fp_all_stg.async_settle_pilot_allows(async_v1.WORKSPACE_ID) is exp_allowed, tag
    ex_stg = by_tag["boundary:admission:fastpath_all_pilot_with_exclude_allowed"].handler_settings()
    assert ex_stg.fastpath_pilot_all is True and ex_stg.fastpath_pilot_exclude == async_v1.WORKSPACE_ID
    assert ex_stg.async_settle_pilot_allows(async_v1.WORKSPACE_ID) is True

    # Tier prompt token thresholds decoded from wire bytes.
    for lbl, expected_prompt in (("below", 199_999), ("exact", 200_000), ("above", 200_001)):
        wire = json.loads(by_tag[f"boundary:tier:{lbl}"].wire_bytes())
        assert wire["terminal"]["usage"]["total_prompt_tokens"] == expected_prompt
        assert [t["max_prompt_tokens"] for t in _selected_candidate(wire)["tiers"]] == [200_000, None]

    # Tier selection by total prompt (not uncached) and finite-last-tier fallback with independent literal charges.
    total_tier_case = by_tag["boundary:tier:total_prompt_includes_cache"]
    total_wire = json.loads(total_tier_case.wire_bytes())
    total_cand = _selected_candidate(total_wire)
    assert total_wire["raw_usage"] == {"input_tokens": 200_001, "output_tokens": 100_000, "cache_read_tokens": 1}
    assert total_wire["terminal"]["usage"]["total_prompt_tokens"] == 200_001
    assert total_wire["terminal"]["usage"]["uncached_input_tokens"] == 200_000
    assert total_wire["terminal"]["usage"]["cache_read_tokens"] == 1
    assert total_wire["terminal"]["usage"]["output_tokens"] == 100_000
    assert total_wire["terminal"]["charge_micro"] == 800_001
    assert [t["max_prompt_tokens"] for t in total_cand["tiers"]] == [200_000, None]
    assert total_cand["tiers"][0]["rates"]["input_micro_per_million"] == 1_000_000
    assert total_cand["tiers"][1]["rates"]["input_micro_per_million"] == 2_000_000
    assert async_v1.verify_accepted_case(total_tier_case)[2] == 800_001

    finite_tier_case = by_tag["boundary:tier:finite_last_tier_fallback"]
    finite_wire = json.loads(finite_tier_case.wire_bytes())
    finite_cand = _selected_candidate(finite_wire)
    assert finite_wire["raw_usage"] == {"input_tokens": 250_000, "output_tokens": 10_000}
    assert finite_wire["terminal"]["usage"]["total_prompt_tokens"] == 250_000
    assert finite_wire["terminal"]["usage"]["uncached_input_tokens"] == 250_000
    assert finite_wire["terminal"]["usage"]["output_tokens"] == 10_000
    assert finite_wire["terminal"]["charge_micro"] == 540_000
    assert finite_cand["rates"]["input_micro_per_million"] == 500_000
    assert finite_cand["rates"]["output_micro_per_million"] == 500_000
    assert [t["max_prompt_tokens"] for t in finite_cand["tiers"]] == [200_000, 240_000]
    assert finite_cand["tiers"][-1]["rates"]["input_micro_per_million"] == 2_000_000
    assert finite_cand["tiers"][-1]["rates"]["output_micro_per_million"] == 4_000_000
    assert async_v1.verify_accepted_case(finite_tier_case)[2] == 540_000

    # Three-tier witness under excludes_cache selects middle tier on total prompt (200,001 -> 800,001).
    middle_tier_case = by_tag["boundary:tier:middle_tier_excludes_cache"]
    middle_wire = json.loads(middle_tier_case.wire_bytes())
    middle_cand = _selected_candidate(middle_wire)
    assert middle_cand["prompt_convention"] == "excludes_cache"
    assert middle_wire["raw_usage"] == {"input_tokens": 200_000, "output_tokens": 100_000, "cache_read_tokens": 1}
    assert middle_wire["terminal"]["usage"]["uncached_input_tokens"] == 200_000
    assert middle_wire["terminal"]["usage"]["total_prompt_tokens"] == 200_001
    assert middle_wire["terminal"]["usage"]["cache_read_tokens"] == 1
    assert middle_wire["terminal"]["usage"]["cache_creation_tokens"] == 0
    assert middle_wire["terminal"]["usage"]["output_tokens"] == 100_000
    assert middle_wire["terminal"]["charge_micro"] == 800_001
    assert [t["max_prompt_tokens"] for t in middle_cand["tiers"]] == [200_000, 240_000, None]
    assert [
        (
            t["rates"]["input_micro_per_million"],
            t["rates"]["output_micro_per_million"],
            t["rates"]["cached_input_micro_per_million"],
        )
        for t in middle_cand["tiers"]
    ] == [
        (1_000_000, 2_000_000, 500_000),
        (2_000_000, 4_000_000, 1_000_000),
        (3_000_000, 6_000_000, 1_500_000),
    ]
    assert len({json.dumps(t, sort_keys=True) for t in middle_cand["tiers"]}) == 3
    assert async_v1.verify_accepted_case(middle_tier_case)[2] == 800_001

    # Three-tier cache-creation witness under excludes_cache (200,001 total -> middle tier, cache-creation rate 2,500,000, charge 800,003).
    middle_cc_case = by_tag["boundary:tier:middle_tier_excludes_cache_creation"]
    middle_cc_wire = json.loads(middle_cc_case.wire_bytes())
    middle_cc_cand = _selected_candidate(middle_cc_wire)
    assert middle_cc_cand["prompt_convention"] == "excludes_cache"
    assert middle_cc_wire["raw_usage"] == {"input_tokens": 200_000, "output_tokens": 100_000, "cache_creation_tokens": 1}
    assert middle_cc_wire["terminal"]["usage"]["uncached_input_tokens"] == 200_000
    assert middle_cc_wire["terminal"]["usage"]["total_prompt_tokens"] == 200_001
    assert middle_cc_wire["terminal"]["usage"]["cache_read_tokens"] == 0
    assert middle_cc_wire["terminal"]["usage"]["cache_creation_tokens"] == 1
    assert middle_cc_wire["terminal"]["usage"]["output_tokens"] == 100_000
    assert middle_cc_wire["terminal"]["charge_micro"] == 800_003
    assert middle_cc_cand["rates"]["cache_creation_micro_per_million"] == 1_250_000
    assert [t["rates"]["cache_creation_micro_per_million"] for t in middle_cc_cand["tiers"]] == [
        1_250_000, 2_500_000, 3_750_000,
    ]
    assert async_v1.verify_accepted_case(middle_cc_case)[2] == 800_003

    # Intent ID lengths (127, 128, 129, 512) and Identity parse refusal (513).
    for length in (127, 128):
        for mode in ("async", "sync"):
            assert len(_selected_candidate(json.loads(by_tag[f"boundary:intent_id:endpoint_{length}:{mode}"].wire_bytes()))["endpoint_id"]) == length
            assert len(_selected_candidate(json.loads(by_tag[f"boundary:intent_id:model_{length}:{mode}"].wire_bytes()))["model_id"]) == length
    ep_512 = json.loads(by_tag["counted_refused:intent_id:endpoint_512:async"].wire_bytes())
    assert len(_selected_candidate(ep_512)["endpoint_id"]) == 512 == len(ep_512["terminal"]["selected_endpoint"])
    ep_513 = json.loads(refused_by_tag["refused:boundary:identity_endpoint_513"].wire_bytes())
    assert len(ep_513["billing_snapshot"]["candidates"][0]["endpoint_id"]) == 513 == len(ep_513["terminal"]["selected_endpoint"])

    # Literal candidate, tier, nonce, and native ticket key_id schema boundaries (63, 64, 65).
    for n in (63, 64):
        assert len(json.loads(by_tag[f"boundary:schema:candidates_{n}"].wire_bytes())["billing_snapshot"]["candidates"]) == n
        assert len(json.loads(by_tag[f"boundary:schema:tiers_{n}"].wire_bytes())["billing_snapshot"]["candidates"][0]["tiers"]) == n
        assert len(json.loads(by_tag[f"boundary:schema:nonce_{n}"].wire_bytes())["terminal"]["invocation_nonce"]) == n
        key_wire = json.loads(by_tag[f"boundary:schema:ticket_key_id_{n}"].wire_bytes())
        key_claims = _decode_jws_claims(key_wire["settlement_ticket"])
        assert len(key_wire["terminal"]["key_id"]) == n and key_claims["key_id"] == key_wire["terminal"]["key_id"]
    assert len(json.loads(refused_by_tag["refused:boundary:candidates_65"].wire_bytes())["billing_snapshot"]["candidates"]) == 65
    assert len(json.loads(refused_by_tag["refused:boundary:tiers_65"].wire_bytes())["billing_snapshot"]["candidates"][0]["tiers"]) == 65
    assert len(json.loads(refused_by_tag["refused:boundary:nonce_65"].wire_bytes())["terminal"]["invocation_nonce"]) == 65
    key_65_wire = json.loads(refused_by_tag["refused:boundary:ticket_key_id_65"].wire_bytes())
    key_65_claims = _decode_jws_claims(key_65_wire["settlement_ticket"])
    assert len(key_65_wire["terminal"]["key_id"]) == 65 and key_65_claims["key_id"] == key_65_wire["terminal"]["key_id"]
    min_wire = json.loads(by_tag["boundary:schema:min_identity_and_nonce"].wire_bytes())
    min_claims = _decode_jws_claims(min_wire["settlement_ticket"])
    assert min_wire["terminal"]["key_id"] == "a" and min_claims["key_id"] == "a"
    assert min_wire["terminal"]["invocation_nonce"] == "a" and min_claims["invocation_nonce"] == "a"
    url_case = by_tag["boundary:status_url:reserved_chars"]
    url_wire = json.loads(url_case.wire_bytes())
    url_claims = _decode_jws_claims(url_wire["settlement_ticket"])
    assert url_wire["terminal"]["authorization_id"] == "a/b+c:d@e" and url_claims["authorization_id"] == "a/b+c:d@e"
    url_replay = _replay_counted_case(url_case)
    assert url_replay.status_code == 202 and url_replay.payload is not None
    url_view = url_replay.payload["data"]["trusted_router_settlement"]
    assert url_view["settlement_id"] == "a/b+c:d@e.settle"
    assert url_view["status_url"] == "/v1/settlements/a%2Fb%2Bc%3Ad%40e.settle"
