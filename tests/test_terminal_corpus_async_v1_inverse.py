"""Tests for async-v1 signature inversion (`case_for`) and count-line gap reporting (`gaps`)."""

from __future__ import annotations

import json
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from tests.terminal_corpus import (
    async_v1,
    async_v1_answers,
    async_v1_cases,
    async_v1_fixtures,
    async_v1_inverse,
    count_lines,
    older,
)
from tests.terminal_corpus._async_v1_test_helpers import (
    _PINNED_ERROR_CONTRACT,
    _cached_corpus,
    _drain_real_lines,
    _fake_typed_store,
    _make_async_signature,
    _sig_parts,
    invoke_case,
)
from trusted_router import billing_snapshot as billing
from trusted_router.services import async_settle_handler as handler
from trusted_router.services import shape_counts


@pytest.fixture(scope="module")
def corpus() -> tuple[async_v1.AsyncV1Case, ...]:
    return _cached_corpus()[0]


@pytest.fixture(scope="module")
def corpus_signatures() -> tuple[str, ...]:
    return _cached_corpus()[1]


# -- inverse: case_for(signature) --------------------------------------------


def test_case_for_round_trips_every_generated_case(
    corpus: tuple[async_v1.AsyncV1Case, ...],
    corpus_signatures: tuple[str, ...],
) -> None:
    accepted_sigs = {
        sig for case, sig in zip(corpus, corpus_signatures, strict=True) if case.accepted
    }
    seen: set[str] = set()
    for case, sig in zip(corpus, corpus_signatures, strict=True):
        if sig in seen:
            continue
        seen.add(sig)
        parts = _sig_parts(sig)
        rebuilt = async_v1.case_for(sig)
        assert rebuilt.counted, (case.tag, sig)
        assert rebuilt.kind == parts["kind"] and rebuilt.mode == parts["mode"], (case.tag, sig)
        if sig in accepted_sigs:
            assert rebuilt.accepted is True and rebuilt.expected.outcome == "accepted", (case.tag, sig)
            assert rebuilt.expected.stage == "accepted", (case.tag, sig)
            assert rebuilt.expected.status_code == (202 if rebuilt.mode == "async" else 200), (case.tag, sig)
            async_v1.verify_accepted_case(rebuilt)
        assert async_v1.signature_of(rebuilt) == sig, (case.tag, sig)


@pytest.mark.parametrize(
    "signature",
    [
        _make_async_signature(),
        _make_async_signature(kind="refund", mode="sync", candidates="s", route="decide", stream="f", raw="00---", usage="000000", charge="0", observed_overrides={"route_type": "p"}),
        _make_async_signature(kind="settle", mode="sync", candidates="s", route="responses", stream="t", raw="sm1s1", usage="ssm1s1", charge="l", observed="tppptp0000ffffffffffff"),
        _make_async_signature(raw="1s10-", usage="1ss100", charge="m", observed_overrides={"service_tier": "n", "typed": "t"}),
        _make_async_signature(raw="00000", usage="000000", charge="0"),
        _make_async_signature(raw="0010-", usage="010100", charge="1"),
        _make_async_signature(raw="0010-", usage="010100", charge="l"),
        _make_async_signature(raw="0001-", usage="010010", charge="s"),
        _make_async_signature(raw="0001-", usage="010010", charge="l"),
        _make_async_signature(mode="sync", candidates="s", route="responses", stream="f", raw="0l--l", usage="00l00l", charge="m", observed_overrides={"route_type": "p", "streamed": "f"}),
    ],
)
def test_case_for_hand_written_signatures(signature: str) -> None:
    assert shape_counts.settle_names()(signature), signature
    parts = _sig_parts(signature)
    case = async_v1.case_for(signature)
    assert case.counted is True
    assert case.kind == parts["kind"] and case.mode == parts["mode"]
    assert case.accepted is True and case.expected.outcome == "accepted"
    assert case.expected.stage == "accepted"
    assert case.expected.status_code == (202 if parts["mode"] == "async" else 200)
    async_v1.verify_accepted_case(case)
    assert async_v1.signature_of(case) == signature


def test_case_for_inverts_all_four_counted_non_accepted_families_and_rejects_disallowed(
    corpus: tuple[async_v1.AsyncV1Case, ...],
    corpus_signatures: tuple[str, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allowed = shape_counts.settle_names()
    by_tag = {c.tag: (c, sig) for c, sig in zip(corpus, corpus_signatures, strict=True)}

    raw_usage_disagreements = [
        ("counted_refused:usage_disagreement:output", _make_async_signature(raw="11---", usage="11s000", charge="1"), "usage mismatch"),
        ("counted_refused:usage_disagreement:cache_read", _make_async_signature(raw="11s--", usage="111000", charge="1"), "usage mismatch"),
        ("counted_refused:usage_disagreement:cache_creation", _make_async_signature(raw="11-s-", usage="111000", charge="1"), "usage mismatch"),
        ("counted_refused:usage_disagreement:reasoning", _make_async_signature(raw="11--1", usage="111000", charge="1"), "usage mismatch"),
        ("counted_refused:usage_disagreement:prompt", _make_async_signature(raw="11---", usage="ss1000", charge="1"), "usage mismatch"),
        ("counted_refused:usage_disagreement:raw_reasoning_exceeds_output", _make_async_signature(raw="11--s", usage="111000", charge="1"), "malformed_usage"),
    ]
    zero_token_positive_charges = [
        (f"counted_refused:zero_tokens_positive_charge:{charge_cls}", _make_async_signature(raw="00000", usage="000000", charge=charge_cls), expected_claimed)
        for charge_cls, expected_claimed in (("1", 1), ("s", 250), ("m", 25_000), ("l", 250_000))
    ]

    # All ten concrete refusal witnesses live in the generated corpus, so gaps() reports zero missing.
    ten_counts = {
        **{sig: 1 for _tag, sig, _cause in raw_usage_disagreements},
        **{sig: 1 for _tag, sig, _claimed in zero_token_positive_charges},
    }
    ten_lines = _drain_real_lines(shape_counts.SETTLES.metric, ten_counts, allowed)
    ten_gaps = async_v1.gaps(ten_lines, corpus)
    assert ten_gaps.missing == ()
    assert ten_gaps.missing_total == 0
    assert ten_gaps.covered_total == 10

    with _fake_typed_store(monkeypatch):
        # All 29 excluded Eligibility triples -> 200 sync_required / unsupported_cohort.
        for _model_name, field_name, cls in async_v1_cases.PRICING_UNACCEPTED_TRIPLES:
            expected_excl = "untyped" if field_name == "typed" else field_name
            sig = _make_async_signature(observed_overrides={field_name: cls})
            assert allowed(sig), sig
            case = async_v1.case_for(sig)
            assert case.counted and not case.accepted and async_v1.signature_of(case) == sig
            assert case.expected.outcome == "sync_required" and case.expected.status_code == 200
            assert case.expected.sync_required_reason == "unsupported_cohort" and case.expected.exclusion_reason == expected_excl
            resp, exc, _counts = invoke_case(case)
            assert exc is None and resp is not None and resp.status_code == 200
            payload = json.loads(bytes(resp.body))
            assert payload["data"]["acceptance"]["status"] == "sync_required" and payload["data"]["reason"] == "unsupported_cohort"

        # Raw usage disagreements and malformed raw accounting -> 400 bad_request.
        for tag, sig, expected_cause in raw_usage_disagreements:
            assert allowed(sig), sig
            corpus_case, corpus_sig = by_tag[tag]
            assert corpus_sig == sig, tag
            inverse_case = async_v1.case_for(sig)
            for label, case in (("corpus:" + tag, corpus_case), ("case_for:" + tag, inverse_case)):
                assert case.counted and not case.accepted and async_v1.signature_of(case) == sig, label
                assert case.expected.outcome == "error" and case.expected.status_code == 400, label
                assert case.expected.error_type == "bad_request" and case.expected.error_message == "Invalid async settlement snapshot", label
                assert case.expected.cause == expected_cause, label
                resp, exc, _counts = invoke_case(case)
                assert resp is None and exc is not None and exc.status_code == 400, label
                bad_detail: Any = exc.detail
                assert bad_detail["error"]["type"] == "bad_request" and bad_detail["error"]["message"] == "Invalid async settlement snapshot", label
                assert async_v1.cause_label(exc.__cause__) == expected_cause, label

        # Zero billed tokens with positive claimed charge -> 409 conflict (expected=0).
        for tag, sig, expected_claimed in zero_token_positive_charges:
            assert allowed(sig), sig
            corpus_case, corpus_sig = by_tag[tag]
            assert corpus_sig == sig, tag
            inverse_case = async_v1.case_for(sig)
            for label, case in (("corpus:" + tag, corpus_case), ("case_for:" + tag, inverse_case)):
                assert case.counted and not case.accepted and async_v1.signature_of(case) == sig, label
                assert case.expected.outcome == "error" and case.expected.status_code == 409, label
                assert case.expected.error_type == "conflict" and case.expected.error_message == "Async settlement amount mismatch", label
                assert case.expected.expected_cost_microdollars == 0 and case.expected.claimed_cost_microdollars == expected_claimed, label
                resp, exc, _counts = invoke_case(case)
                assert resp is None and exc is not None and exc.status_code == 409, label
                detail: Any = exc.detail
                assert detail["error"]["type"] == "conflict" and detail["error"]["message"] == "Async settlement amount mismatch", label
                assert detail["error"]["expected_cost_microdollars"] == 0 and detail["error"]["claimed_cost_microdollars"] == expected_claimed, label

    # Disallowed by settle_names().
    disallowed = [
        _make_async_signature(kind="refund", charge="1"),
        _make_async_signature(route="decide", stream="t", observed_overrides={"route_type": "p", "streamed": "t"}),
        _make_async_signature(route="responses", observed_overrides={"route_type": "-"}),
        _make_async_signature(stream="t", observed_overrides={"streamed": "-"}),
        _make_async_signature(raw="11000", usage="101000", charge="1"),
        _make_async_signature(raw="1100s", usage="11100s", charge="1"),
        _make_async_signature(route="videos", observed_overrides={"route_type": "p"}),
    ]
    for sig in disallowed:
        assert not allowed(sig), sig
        with pytest.raises(ValueError):
            async_v1.case_for(sig)

    # Non-async-v1 names.
    for bad in (
        shape_counts.OTHER,
        shape_counts.INVALID,
        shape_counts.OLDER_NOT_ADMITTED,
        older.signature_of(older.baseline_case()),
        "wire=async-v1 kind=settle",
    ):
        with pytest.raises(ValueError):
            async_v1.case_for(bad)


def _uint_by_class() -> st.SearchStrategy[int]:
    return st.one_of(
        st.just(0),
        st.just(1),
        st.integers(min_value=2, max_value=999),
        st.integers(min_value=1_000, max_value=99_999),
        st.integers(min_value=100_000, max_value=billing.MAX_INT),
    )


def _uint_up_to(limit: int) -> st.SearchStrategy[int]:
    buckets: list[st.SearchStrategy[int]] = [st.just(0)]
    for lo, hi in ((1, 1), (2, 999), (1_000, 99_999), (100_000, billing.MAX_INT)):
        if lo <= limit:
            buckets.append(st.integers(min_value=lo, max_value=min(hi, limit)))
    return st.one_of(*buckets)


def _signature_from_schema_spec(spec: dict[str, Any], kind: str, synchronous: bool) -> str:
    """Build a real parsed+verified `handler.Input` from schema-valid values and read its signature."""
    n_candidates = int(spec["n_candidates"])
    endpoints = [async_v1.make_endpoint(prompt_convention="includes_cache")]
    if n_candidates == 2:
        endpoints.append(async_v1.make_endpoint(prompt_convention="excludes_cache"))
    requested = billing.Eligibility(route_type=spec["route_type"], streamed=spec["streamed"])
    snapshot = billing.build_snapshot(endpoints, requested)
    snap_hash = billing.canonical_hash(snapshot)
    terminal = billing.TerminalEnvelope(
        v=1,
        authorization_id=async_v1.AUTH_ID,
        generation_id=async_v1.generation_id_for_authorization(async_v1.AUTH_ID),
        workspace_id=async_v1.WORKSPACE_ID,
        key_id=async_v1.KEY_ID,
        invocation_nonce=async_v1.INVOCATION_NONCE,
        billing_authority="local",
        journal_region=async_v1.JOURNAL_REGION,
        epoch=async_v1.EPOCH,
        selected_endpoint=endpoints[0].id,
        snapshot_version=1,
        snapshot_hash=snap_hash,
        usage=billing.NormalizedUsage.model_validate(spec["usage"]),
        charge_micro=spec["charge_micro"],
        terminal_kind=spec["kind"],
        route_type=spec["route_type"],
        streamed=spec["streamed"],
    )
    rt = async_v1.CORPUS_FIXTURE.build_runtime()
    stg = async_v1.CORPUS_FIXTURE.build_settings()
    _elig, ticket, _url = async_v1.sign_ticket(
        authorization_id=async_v1.AUTH_ID,
        workspace_id=async_v1.WORKSPACE_ID,
        key_hash=async_v1.KEY_ID,
        invocation_nonce=async_v1.INVOCATION_NONCE,
        reservation_id=async_v1.RESERVATION_ID,
        requested=requested,
        digest=snap_hash,
        runtime=rt,
        settings=stg,
        now=async_v1.NOW,
    )
    wire = {
        "billing_snapshot": snapshot.model_dump(mode="json"),
        "settlement_ticket": ticket,
        "raw_usage": spec["raw_usage"],
        "observed": spec["observed"],
        "terminal": terminal.model_dump(mode="json"),
    }
    parsed = handler.parse(json.dumps(wire, separators=(",", ":")).encode("utf-8"))
    handler.verify(parsed, rt, kind, async_v1.NOW)
    return shape_counts.async_settle_signature(parsed, kind=kind, synchronous=synchronous)


_HYP_BOOL_OBSERVED_FLAGS: tuple[str, ...] = (
    "custom_model", "user_model", "tool_cost", "search_cost", "image_cost", "video_cost",
    "partner", "liberty", "native_batch", "fusion", "polyphemus", "private_tier_basis",
)


@st.composite
def _independent_async_specs(draw: st.DrawFn, *, accepted_only: bool) -> tuple[dict[str, Any], str, bool]:
    """Draw schema-valid async-v1 inputs independently of `async_v1`'s own tables."""
    kind = draw(st.sampled_from(["settle", "refund"]))
    synchronous = draw(st.booleans())
    route_type = draw(st.sampled_from(list(shape_counts.ASYNC_ROUTES)))
    streamed = False if route_type == "decide" else draw(st.booleans())
    n_candidates = draw(st.sampled_from([1, 2]))

    uncached = draw(_uint_by_class())
    cache_read = draw(_uint_up_to(billing.MAX_INT - uncached))
    cache_creation = draw(_uint_up_to(billing.MAX_INT - uncached - cache_read))
    total_prompt = uncached + cache_read + cache_creation
    output_tokens = draw(_uint_by_class())
    reasoning_tokens = draw(_uint_up_to(output_tokens))

    if kind == "refund" or (accepted_only and total_prompt == 0 and output_tokens == 0):
        charge_micro = 0
    else:
        charge_micro = draw(_uint_by_class())

    if accepted_only:
        use_excludes = draw(st.booleans())
        raw_usage: dict[str, int] = {
            "input_tokens": uncached if use_excludes else total_prompt,
            "output_tokens": output_tokens,
        }
        for name, val in (
            ("cache_read_tokens", cache_read),
            ("cache_creation_tokens", cache_creation),
            ("reasoning_tokens", reasoning_tokens),
        ):
            if val > 0 or draw(st.booleans()):
                raw_usage[name] = val
    else:
        raw_usage = {"input_tokens": draw(_uint_by_class()), "output_tokens": draw(_uint_by_class())}
        for opt_name in ("cache_read_tokens", "cache_creation_tokens", "reasoning_tokens"):
            if draw(st.booleans()):
                raw_usage[opt_name] = draw(_uint_by_class())

    observed: dict[str, Any] = {}
    if route_type != "chat.completions" or draw(st.booleans()):
        observed["route_type"] = route_type
    if streamed or draw(st.booleans()):
        observed["streamed"] = streamed
    if draw(st.booleans()):
        observed["typed"] = True if accepted_only else draw(st.booleans())
    if draw(st.booleans()):
        observed["usage_type"] = "Credits" if accepted_only else draw(st.sampled_from(["Credits", "BYOK"]))
    if draw(st.booleans()):
        observed["authority"] = "local" if accepted_only else draw(st.sampled_from(["local", "federated"]))
    if draw(st.booleans()):
        tier_choices = [None, "default"] if accepted_only else [None, "default", "priority"]
        observed["service_tier"] = draw(st.sampled_from(tier_choices))
    for fee in ("app_markup", "custom_markup", "receipt_fee", "request_fee"):
        if draw(st.booleans()):
            observed[fee] = 0 if accepted_only else draw(_uint_by_class())
    for flag in _HYP_BOOL_OBSERVED_FLAGS:
        if draw(st.booleans()):
            observed[flag] = False if accepted_only else draw(st.booleans())

    return (
        {
            "kind": kind,
            "n_candidates": n_candidates,
            "route_type": route_type,
            "streamed": streamed,
            "usage": {
                "uncached_input_tokens": uncached,
                "total_prompt_tokens": total_prompt,
                "output_tokens": output_tokens,
                "cache_read_tokens": cache_read,
                "cache_creation_tokens": cache_creation,
                "reasoning_tokens": reasoning_tokens,
            },
            "charge_micro": charge_micro,
            "raw_usage": raw_usage,
            "observed": observed,
        },
        kind,
        synchronous,
    )


@given(drawn=_independent_async_specs(accepted_only=False))
@settings(max_examples=120, deadline=None, derandomize=True, database=None)
def test_case_for_inverts_arbitrary_counted_signatures_independently(
    drawn: tuple[dict[str, Any], str, bool],
) -> None:
    spec, kind, synchronous = drawn
    signature = _signature_from_schema_spec(spec, kind, synchronous)
    assert shape_counts.settle_names()(signature), signature
    case = async_v1.case_for(signature)
    assert case.counted is True
    assert case.kind == kind and case.mode == ("sync" if synchronous else "async")
    assert async_v1.signature_of(case) == signature
    if case.accepted:
        assert case.expected.outcome == "accepted" and case.expected.stage == "accepted"
        assert case.expected.status_code == (200 if synchronous else 202)
        async_v1.verify_accepted_case(case)
        return
    with _fake_typed_store():
        resp, exc, _counts = invoke_case(case)
    if case.expected.outcome == "sync_required":
        assert exc is None and resp is not None and resp.status_code == 200
        payload = json.loads(bytes(resp.body))
        assert payload["data"]["acceptance"]["status"] == "sync_required"
        assert payload["data"]["reason"] == case.expected.sync_required_reason
    else:
        assert resp is None and exc is not None and exc.status_code == case.expected.status_code
        detail: Any = exc.detail
        err = detail["error"]
        expected_err_type, expected_err_msg = _PINNED_ERROR_CONTRACT[case.expected.status_code]
        assert err["type"] == expected_err_type == case.expected.error_type
        assert err["message"] == expected_err_msg == case.expected.error_message
        if case.expected.status_code == 409:
            assert err["expected_cost_microdollars"] == case.expected.expected_cost_microdollars
            assert err["claimed_cost_microdollars"] == case.expected.claimed_cost_microdollars


@given(drawn=_independent_async_specs(accepted_only=True))
@settings(max_examples=80, deadline=None, derandomize=True, database=None)
def test_case_for_prefers_accepted_witness_for_arbitrary_accepted_signatures(
    drawn: tuple[dict[str, Any], str, bool],
) -> None:
    spec, kind, synchronous = drawn
    signature = _signature_from_schema_spec(spec, kind, synchronous)
    assert shape_counts.settle_names()(signature), signature
    case = async_v1.case_for(signature)
    assert case.counted is True and case.accepted is True
    assert case.kind == kind and case.mode == ("sync" if synchronous else "async")
    assert case.expected.outcome == "accepted" and case.expected.stage == "accepted"
    assert case.expected.status_code == (200 if synchronous else 202)
    async_v1.verify_accepted_case(case)
    assert async_v1.signature_of(case) == signature


# -- gaps(lines, cases) ------------------------------------------------------


def test_gaps_reports_none_for_corpus_lines(
    corpus: tuple[async_v1.AsyncV1Case, ...],
    corpus_signatures: tuple[str, ...],
) -> None:
    unique_sigs = sorted(set(corpus_signatures))
    counts = {sig: index + 1 for index, sig in enumerate(unique_sigs)}
    written = _drain_real_lines(
        shape_counts.SETTLES.metric, counts, shape_counts.settle_names()
    )
    assert len(written) > 1
    assert all("more=1 " in line for line in written[:-1])
    assert "more=0 " in written[-1]

    report = async_v1.gaps(written, corpus)
    assert report.missing == ()
    assert report.missing_total == 0
    assert report.covered_total == sum(counts.values())
    assert report.other_metrics == 0
    assert report.older == 0
    assert report.other == 0
    assert report.invalid == 0
    assert report.not_admitted == 0
    assert report.unbuildable == ()
    assert report.more_lines == len(written) - 1


def test_gaps_reports_none_for_all_recorded_targets(
    corpus: tuple[async_v1.AsyncV1Case, ...],
) -> None:
    """Pack every recorded target's count calls via shape_counts.line() and require zero gaps."""
    recorded = async_v1_answers.load_answers()
    counts: dict[str, int] = {}
    total_calls = 0
    for rec in recorded.values():
        for call in rec.get("count_calls", ()):
            sig = str(call["signature"])
            counts[sig] = counts.get(sig, 0) + 1
            total_calls += 1
    assert total_calls > len(corpus)
    written = _drain_real_lines(
        shape_counts.SETTLES.metric, counts, shape_counts.settle_names()
    )
    assert len(written) > 1
    assert all("more=1 " in line for line in written[:-1])
    assert "more=0 " in written[-1]

    report = async_v1.gaps(written, corpus)
    assert report.missing == ()
    assert report.missing_total == 0
    assert report.covered_total == total_calls
    assert report.other_metrics == 0
    assert report.older == 0
    assert report.other == 0
    assert report.invalid == 0
    assert report.not_admitted == 0
    assert report.unbuildable == ()
    assert report.more_lines == len(written) - 1

    # Negative control: dropping the named baseline-scale exclusion witness reopens the gap.
    target_tag = "counted_refused:exclusion:baseline_scale_tool_cost"
    target_sig = async_v1.signature_of(next(c for c in corpus if c.tag == target_tag))
    reduced = [c for c in corpus if c.tag != target_tag]
    gap_report = async_v1.gaps(written, reduced)
    assert gap_report.missing == ((target_sig, counts[target_sig]),)
    assert gap_report.missing_total == counts[target_sig]


def test_gaps_reports_removed_case_and_closes_gap_with_case_for(
    corpus: tuple[async_v1.AsyncV1Case, ...],
    corpus_signatures: tuple[str, ...],
) -> None:
    sig_set = set(corpus_signatures)
    uncovered_large = _make_async_signature(
        kind="refund",
        mode="sync",
        candidates="s",
        route="decide",
        stream="f",
        raw="sm1s1",
        usage="ssm1s1",
        charge="0",
        observed_overrides={"route_type": "p", "service_tier": "p"},
    )
    uncovered_small = _make_async_signature(
        kind="settle",
        mode="sync",
        candidates="s",
        route="responses",
        stream="t",
        raw="11000",
        usage="111000",
        charge="m",
        observed_overrides={"route_type": "p", "streamed": "t", "service_tier": "n"},
    )
    assert uncovered_large not in sig_set and uncovered_small not in sig_set

    removed_case = next(c for c in corpus if c.tag == "word:route:decide")
    removed_sig = async_v1.signature_of(removed_case)
    reduced_cases = [
        c for c, sig in zip(corpus, corpus_signatures, strict=True) if sig != removed_sig
    ]

    tally = shape_counts.MinuteCounts(shape_counts.SETTLES.metric, names=shape_counts.settle_names)
    for sig, n in (
        (removed_sig, 7),
        (uncovered_small, 3),
        (uncovered_large, 19),
        (async_v1.signature_of(async_v1.baseline_case()), 4),
    ):
        for _ in range(n):
            tally.add(sig)
    written = _drain_real_lines(tally.metric, tally.pending(), shape_counts.settle_names())
    report = async_v1.gaps(written, reduced_cases)

    assert report.missing == ((uncovered_large, 19), (removed_sig, 7), (uncovered_small, 3))
    assert report.missing_total == 29
    assert report.covered_total == 4
    assert report.more_lines == 0

    patched = [*reduced_cases, *(async_v1.case_for(sig) for sig, _ in report.missing)]
    closed = async_v1.gaps(written, patched)
    assert closed.missing == ()
    assert closed.covered_total == 33


def test_gaps_sums_across_lines_and_reports_excluded_signatures_as_gaps(
    corpus: tuple[async_v1.AsyncV1Case, ...],
    corpus_signatures: tuple[str, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settle_allowed = shape_counts.settle_names()
    heartbeat_allowed = shape_counts.heartbeat_names()
    leased_allowed = shape_counts.leased_names()

    missing_a = _make_async_signature(
        kind="refund",
        mode="sync",
        candidates="s",
        route="decide",
        stream="f",
        raw="sm1s1",
        usage="ssm1s1",
        charge="0",
        observed_overrides={"route_type": "p", "service_tier": "p"},
    )
    missing_b = _make_async_signature(
        kind="settle",
        mode="sync",
        candidates="s",
        route="responses",
        stream="t",
        raw="11000",
        usage="111000",
        charge="m",
        observed_overrides={"route_type": "p", "streamed": "t", "service_tier": "n"},
    )
    excluded_sig = _make_async_signature(
        kind="refund",
        mode="sync",
        candidates="s",
        route="decide",
        stream="f",
        raw="sm1s1",
        usage="ssm1s1",
        charge="0",
        observed_overrides={"route_type": "p", "tool_cost": "t"},
    )
    assert settle_allowed(excluded_sig)
    assert excluded_sig not in set(corpus_signatures)

    older_sig = older.signature_of(older.baseline_case())
    covered_sigs = sorted(set(corpus_signatures))[:25]

    batch_1_counts: dict[str, int] = {
        missing_a: 4,
        older_sig: 6,
        excluded_sig: 2,
        shape_counts.OTHER: 2,
        shape_counts.OLDER_NOT_ADMITTED: 5,
        "not-a-valid-signature": 3,
    }
    for sig in covered_sigs:
        batch_1_counts[sig] = 1
    lines_1 = _drain_real_lines(shape_counts.SETTLES.metric, batch_1_counts, settle_allowed)
    assert len(lines_1) >= 2
    expected_more = sum(1 for ln in lines_1 if "more=1 " in ln)

    lines_2 = _drain_real_lines(
        shape_counts.SETTLES.metric,
        {missing_a: 5, missing_b: 9, older_sig: 4, excluded_sig: 3, shape_counts.OTHER: 1},
        settle_allowed,
    )
    lines_3 = _drain_real_lines(
        shape_counts.SETTLES.metric,
        {missing_a: 2, missing_b: 2},
        settle_allowed,
    )
    hb_lines = _drain_real_lines(
        shape_counts.HEARTBEATS.metric,
        {"accepted": 8, "replay": 4},
        heartbeat_allowed,
    )
    leased_lines = _drain_real_lines(
        shape_counts.LEASED.metric,
        {"authorize async=ticket": 5},
        leased_allowed,
    )

    lines = [
        *lines_1,
        *lines_2,
        *lines_3,
        *hb_lines,
        *leased_lines,
        "",
        "INFO trusted_router.app ordinary log line\n",
    ]

    # gaps() must never sign tickets or reconstruct cases.
    base_case = async_v1.baseline_case()
    all_cases: list[async_v1.AsyncV1Case | async_v1.RefusedCase] = [
        *corpus,
        *async_v1.generate_refused_cases(),
    ]

    def _forbid(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("gaps must not sign or reconstruct")

    monkeypatch.setattr(async_v1_inverse, "case_for", _forbid)
    monkeypatch.setattr(async_v1_fixtures, "sign_ticket", _forbid)
    monkeypatch.setattr(async_v1.TicketSigner, "sign", _forbid)

    report = async_v1.gaps(lines, all_cases)
    expected_missing = tuple(
        sorted(
            ((missing_a, 11), (missing_b, 11), (excluded_sig, 5)),
            key=lambda item: (-item[1], item[0]),
        )
    )
    assert report.missing == expected_missing
    assert report.missing_total == 27
    assert report.covered_total == len(covered_sigs)
    assert report.other_metrics == 17
    assert report.older == 10
    assert report.other == 3
    assert report.invalid == 3
    assert report.not_admitted == 5
    assert report.more_lines == expected_more
    assert report.unbuildable == ()

    # When case_for fails on a valid gap, diagnose_gaps records it beside the
    # gap without removing it from missing or missing_total.
    def _fail_one(sig: str) -> async_v1.AsyncV1Case:
        if sig == excluded_sig:
            raise ValueError("simulated generator failure")
        return base_case

    monkeypatch.setattr(async_v1_inverse, "case_for", _fail_one)
    diagnosed = async_v1.diagnose_gaps(report)
    assert diagnosed.missing == expected_missing
    assert diagnosed.missing_total == 27
    assert diagnosed.unbuildable == ((excluded_sig, 5, "simulated generator failure"),)


def test_gaps_shares_strict_count_line_parser_with_older() -> None:
    assert async_v1.CountLineError is older.CountLineError is count_lines.CountLineError
    cases = [async_v1.baseline_case()]
    bad_line = f'{shape_counts.PREFIX}metric=settle_shapes more=0 counts={{"other": 1}}\n'
    with pytest.raises(count_lines.CountLineError) as exc_info:
        async_v1.gaps(["INFO unrelated\n", bad_line], cases)
    assert exc_info.value.line_number == 2
    assert "line 2:" in str(exc_info.value)
