"""Tests for async-v1 declarative fixtures, strict validation, signer isolation, and interpreter config."""

from __future__ import annotations

import copy
import dataclasses
import enum
import inspect
import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from tests.terminal_corpus import async_v1, async_v1_fixtures
from tests.terminal_corpus._async_v1_test_helpers import (
    _cached_corpus,
    _drain_real_lines,
    _instrument_calls,
    _replay_counted_case,
    _run_case_with_seeded_reservation,
)
from trusted_router import billing_snapshot as billing
from trusted_router.provider_contracts import (
    CACHE_EXCLUSIVE_INPUT_PROVIDERS,
    CACHE_EXCLUSIVE_INPUT_RESELLERS,
)
from trusted_router.services import async_settle_handler as handler
from trusted_router.services import shape_counts


@pytest.fixture(scope="module")
def corpus() -> tuple[async_v1.AsyncV1Case, ...]:
    return _cached_corpus()[0]


def test_corpus_pins_default_int_max_str_digits_and_refuses_other_limits() -> None:
    """Pin Python's default 4300 integer digit limit and reject disabled or modified limits."""
    assert async_v1.REQUIRED_INT_MAX_STR_DIGITS == 4300
    assert sys.get_int_max_str_digits() == 4300
    assert async_v1.require_default_int_max_str_digits() == 4300
    assert "4300" in (async_v1.__doc__ or "")

    original = sys.get_int_max_str_digits()
    try:
        for bad_limit in (0, 640, 5000):
            sys.set_int_max_str_digits(bad_limit)
            expected_msg = f"int_max_str_digits=4300, got {bad_limit}"
            with pytest.raises(RuntimeError, match=re.escape(expected_msg)):
                async_v1.require_default_int_max_str_digits()
            with pytest.raises(RuntimeError, match=re.escape(expected_msg)):
                async_v1.generate_cases()
            with pytest.raises(RuntimeError, match=re.escape(expected_msg)):
                async_v1.generate_refused_cases()
            if bad_limit == 0:
                assert not async_v1.is_int_max_str_digits_error(ValueError("any"))
    finally:
        sys.set_int_max_str_digits(original)


@dataclasses.dataclass(frozen=True)
class _OverrideRoundTripSpec:
    label: str
    build: Callable[[], async_v1.AsyncV1Case]
    expected_status: int
    expected_outcome: str
    expected_reason: str | None = None
    expected_error_type: str | None = None


def _build_override_round_trip_specs() -> tuple[_OverrideRoundTripSpec, ...]:
    base_raw: dict[str, Any] = {"input_tokens": 100, "output_tokens": 50}
    fx = async_v1.HandlerFixture
    adm = async_v1.AdmissionState
    ws = async_v1.WORKSPACE_ID

    def _spec(
        label: str,
        fixture: async_v1.HandlerFixture | async_v1.HandoffFixtureName,
        status: int,
        outcome: str,
        *,
        reason: str | None = None,
        error_type: str | None = None,
        mode: async_v1.Mode = "async",
        observed: dict[str, Any] | None = None,
    ) -> _OverrideRoundTripSpec:
        return _OverrideRoundTripSpec(
            label=label,
            build=lambda: async_v1.build_case(
                raw_usage=base_raw,
                observed=observed,
                mode=mode,
                fixture=fixture,
                tag=f"rt:{label}",
            ),
            expected_status=status,
            expected_outcome=outcome,
            expected_reason=reason,
            expected_error_type=error_type,
        )

    return (
        _spec("nonaccepting_region", fx(async_settle_accept_regions="us-west1"), 200, "sync_required", reason="unsupported_cohort"),
        _spec("accepting_region_with_serving_region", fx(async_settle_accept_regions="us-central1", serving_region="us-central1"), 202, "accepted"),
        _spec("workspace_outside_pilot", fx(async_settle_pilot_workspaces="ws-other"), 200, "sync_required", reason="not_eligible"),
        _spec("workspace_inside_pilot", fx(async_settle_pilot_workspaces=ws), 202, "accepted"),
        _spec("memory_mode_without_queue", "memory_no_queue", 200, "sync_required", reason="handoff_unhealthy"),
        _spec("memory_writer_stopped", "memory_writer_stopped", 200, "sync_required", reason="handoff_unhealthy"),
        _spec("plain_outbox_mode", "outbox", 202, "accepted"),
        _spec("explicit_outbox_fixture_builder", fx.outbox(), 202, "accepted"),
        _spec("internal_surface_synchronous_settle", fx(service_surface="internal"), 503, "error", error_type="service_unavailable", mode="sync"),
        _spec("decide_route_disabled", fx(async_settle_decide_route=False), 200, "sync_required", reason="unsupported_cohort", observed={"route_type": "decide"}),
        _spec("different_runtime_epoch", fx(epoch=9), 202, "accepted"),
        _spec("different_runtime_journal_region", fx(region="us-east1", journal_region="us-east1"), 202, "accepted"),
        _spec("different_signing_key", fx(signer_seed_hex=async_v1.OTHER_KEY_SEED_HEX), 202, "accepted"),
        _spec("custom_signer_kid_and_iss", fx(signer_seed_hex=async_v1.OTHER_KEY_SEED_HEX, signer_kid="custom-kid", signer_iss="custom-issuer"), 202, "accepted"),
        _spec("async_settle_enabled_false", fx(async_settle_enabled=False), 200, "sync_required", reason="disabled"),
        _spec("async_settle_protection_false", fx(async_settle_enabled=False, async_settle_protection=False), 200, "sync_required", reason="disabled"),
        _spec("fastpath_pilot_excludes_workspace", fx(fastpath_pilot_workspaces=ws), 200, "sync_required", reason="not_eligible"),
        _spec("fastpath_overlap_allows_workspace", fx(fastpath_pilot_workspaces=ws, async_settle_fastpath_overlap_workspaces=ws), 202, "accepted"),
        _spec("fastpath_all_reserved_excludes_workspace", fx(storage_backend="spanner-clickhouse", fastpath_pilot_all=True, async_settle_fastpath_reserved_workspaces=ws), 200, "sync_required", reason="not_eligible"),
        _spec("fastpath_all_exclude_allows_workspace", fx(storage_backend="spanner-clickhouse", fastpath_pilot_all=True, fastpath_pilot_exclude=ws), 202, "accepted"),
        _spec("pilot_cap_micro_below_pending", fx(admission=adm(entry_cached_at=None, pending_micro=None, tier=None, read_pending_micro=500_000, read_tier=2), async_settle_pilot_cap_micro=100_000), 200, "sync_required", reason="not_eligible"),
        _spec("unhealthy_admission_drain", fx(admission=adm(health_p95_age_seconds=10.0, entry_cached_at=None, pending_micro=None, tier=None)), 200, "sync_required", reason="not_eligible"),
        _spec("non_default_environment_primary_region_and_ttl", fx(environment="local", primary_region="us-east1", async_settle_ticket_ttl_seconds=120), 202, "accepted"),
        _spec("no_admission_cache", fx(admission=None), 200, "sync_required", reason="not_eligible"),
    )


_OVERRIDE_ROUND_TRIP_SPECS: tuple[_OverrideRoundTripSpec, ...] = _build_override_round_trip_specs()


@pytest.mark.parametrize("spec", _OVERRIDE_ROUND_TRIP_SPECS, ids=lambda s: s.label)
def test_fixture_override_round_trips_through_handler(
    spec: _OverrideRoundTripSpec,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round-trip builder -> case -> handle using only the case's own fixture."""
    case = spec.build()
    assert case.expected.outcome == spec.expected_outcome, spec.label
    assert case.expected.status_code == spec.expected_status, spec.label
    if spec.expected_reason is not None:
        assert case.expected.sync_required_reason == spec.expected_reason, spec.label
    if spec.expected_error_type is not None:
        assert case.expected.error_type == spec.expected_error_type, spec.label

    sig = async_v1.signature_of(case)
    assert shape_counts.settle_names()(sig), (spec.label, sig)
    lines = _drain_real_lines(shape_counts.SETTLES.metric, {sig: 1}, shape_counts.settle_names())
    gap_report = async_v1.gaps(lines, [case])
    assert gap_report.missing == () and gap_report.covered_total == 1, spec.label

    if spec.expected_outcome == "error":
        with pytest.raises(HTTPException) as exc:
            _run_case_with_seeded_reservation(case, monkeypatch)
        assert exc.value.status_code == spec.expected_status, spec.label
        err_detail: Any = exc.value.detail
        assert err_detail["error"]["type"] == spec.expected_error_type, spec.label
        return

    seeded = _run_case_with_seeded_reservation(case, monkeypatch)
    assert seeded.status_code == spec.expected_status, spec.label
    if spec.expected_outcome == "accepted":
        assert seeded.payload["data"]["acceptance"]["status"] == "accepted", spec.label
        if case.fixture.name == "outbox":
            assert seeded.outbox_count == 1 and seeded.memory_count == 0, spec.label
        else:
            assert seeded.memory_count == 1 and seeded.outbox_count == 0, spec.label
    else:
        assert seeded.payload["data"]["acceptance"]["status"] == "sync_required", spec.label
        assert seeded.payload["data"]["reason"] == spec.expected_reason, spec.label
        assert seeded.outbox_count == 0 and seeded.memory_count == 0, spec.label


def test_fixture_override_coverage_signer_isolation_and_declarative_only_builders(
    corpus: tuple[async_v1.AsyncV1Case, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify full override coverage, fresh signer isolation, copy-safe sentinel, and declarative builders."""
    built_by_label = {spec.label: spec.build() for spec in _OVERRIDE_ROUND_TRIP_SPECS}
    assert len(built_by_label) == len(_OVERRIDE_ROUND_TRIP_SPECS)

    other_key_case = built_by_label["different_signing_key"]
    assert other_key_case.fixture.signer_seed_hex == async_v1.OTHER_KEY_SEED_HEX
    with pytest.raises(ValueError, match="status=401"):
        async_v1.signature_of(other_key_case, fixture=async_v1.CORPUS_FIXTURE)

    default_fx = async_v1.CORPUS_FIXTURE
    changed_settings_fields = {
        field_name
        for built_case in built_by_label.values()
        for field_name in async_v1_fixtures.SUPPORTED_SETTINGS_FIELDS
        if getattr(built_case.fixture, field_name) != getattr(default_fx, field_name)
    }
    assert changed_settings_fields == set(async_v1_fixtures.SUPPORTED_SETTINGS_FIELDS)

    # Fresh TicketSigner per runtime and generator call; mutable globals and private helpers are absent.
    for removed_name in (
        "_cached_signer",
        "CORPUS_SIGNER",
        "OTHER_SIGNER",
        "CORPUS_RUNTIME",
        "CORPUS_SETTINGS",
        "_mutate_single_json_location",
        "_sign_raw_jws_bytes",
        "_sign_raw_jws_claims",
        "OUTBOX_FIXTURE",
        "describe_fixture",
        "classify_handoff_fixture",
        "_resolve_runtime_and_settings",
        "_PRIVATE_SETTINGS_ATTRS",
        "make_runtime",
    ):
        assert not hasattr(async_v1, removed_name), removed_name
    signer_a = async_v1.make_signer()
    signer_b = async_v1.make_signer()
    other_signer = async_v1.make_signer(async_v1.OTHER_KEY_SEED_HEX)
    assert signer_a is not signer_b and signer_a.trusted == signer_b.trusted
    sample_case = built_by_label["accepting_region_with_serving_region"]
    expected_sig = async_v1.signature_of(sample_case)
    rt_mutated = sample_case.handler_runtime()
    rt_fresh = sample_case.handler_runtime()
    assert rt_mutated.signer is not None and rt_fresh.signer is not None
    assert rt_mutated.signer is not rt_fresh.signer
    rt_mutated.signer.trusted = other_signer.trusted
    rt_mutated.signer.private = other_signer.private
    assert rt_fresh.signer.trusted == signer_a.trusted
    assert async_v1.signature_of(sample_case) == expected_sig
    refused_after_mut = async_v1.generate_refused_cases()
    assert refused_after_mut
    for rc_sample in refused_after_mut[:10]:
        async_v1.check_refused_case(rc_sample)

    # _instrument_calls restores the target attribute on context exit so wrappers never accumulate.
    class _ProbeTarget:
        @staticmethod
        def ping(x: int) -> int:
            return x + 1

    orig_ping = _ProbeTarget.ping
    with _instrument_calls(monkeypatch, _ProbeTarget, "ping") as ping_calls:
        assert _ProbeTarget.ping(1) == 2
        assert _ProbeTarget.ping is not orig_ping
    assert len(ping_calls) == 1
    assert _ProbeTarget.ping is orig_ping
    assert _ProbeTarget.ping(2) == 3
    assert len(ping_calls) == 1

    # Admission inheritance sentinel is an Enum member that survives copy and deepcopy.
    assert isinstance(async_v1.INHERIT_ADMISSION, enum.Enum)
    assert copy.copy(async_v1.INHERIT_ADMISSION) is async_v1.INHERIT_ADMISSION
    assert copy.deepcopy(async_v1.INHERIT_ADMISSION) is async_v1.INHERIT_ADMISSION
    copied_fx = dataclasses.replace(copy.deepcopy(async_v1.HandlerFixture()), serving_region="us-east1")
    assert copied_fx.serving_region == "us-east1"
    assert copied_fx.settlement_admission is async_v1.INHERIT_ADMISSION

    outbox_case = built_by_label["explicit_outbox_fixture_builder"]
    assert outbox_case.fixture.name == "outbox"
    assert outbox_case.fixture.async_settle_handoff_mode == "outbox"
    assert outbox_case.handoff_fixture == "outbox"
    # Valid-runtime invariant: outbox mode never attaches a MemoryHandoff
    # worker (runtime.memory is None), enforced by both memory.install() and HandlerFixture.
    assert outbox_case.handler_runtime().memory is None
    assert outbox_case.expected.outcome == "accepted" and outbox_case.expected.status_code == 202

    # Literal fixture provider and reseller slugs must stay members of the production contract sets.
    assert async_v1_fixtures.EXCLUDES_CACHE_PROVIDER == "anthropic"
    assert async_v1_fixtures.EXCLUDES_CACHE_PROVIDER in CACHE_EXCLUSIVE_INPUT_PROVIDERS
    assert async_v1_fixtures.RESELLER_PROVIDER == "amazon-bedrock"
    assert async_v1_fixtures.RESELLER_PROVIDER in CACHE_EXCLUSIVE_INPUT_RESELLERS
    assert async_v1_fixtures.INCLUDES_CACHE_PROVIDER not in CACHE_EXCLUSIVE_INPUT_PROVIDERS
    assert async_v1_fixtures.INCLUDES_CACHE_PROVIDER not in CACHE_EXCLUSIVE_INPUT_RESELLERS

    # Every builder and helper takes no live runtime or settings parameter.
    for fn in (
        async_v1.build_case,
        async_v1.build_counted_case,
        async_v1.determine_expected_answer,
        async_v1.verify_accepted_case,
        async_v1.ticket_is_live,
        async_v1.check_refused_case,
        async_v1.signature_of,
    ):
        params = set(inspect.signature(fn).parameters)
        assert "runtime" not in params and "settings" not in params, (fn.__name__, params)

    # Seeded helper bounds authorization estimate so INT64_MAX disagreement cases reach 409.
    by_tag = {c.tag: c for c in corpus}
    int64_max_case = by_tag["counted_refused:charge_at_int64_max"]
    with pytest.raises(HTTPException) as int64_exc:
        _run_case_with_seeded_reservation(int64_max_case, monkeypatch)
    assert int64_exc.value.status_code == 409
    int64_detail: Any = int64_exc.value.detail
    assert int64_detail["error"]["expected_cost_microdollars"] == 75
    assert int64_detail["error"]["claimed_cost_microdollars"] == async_v1.INT64_MAX


def test_declarative_fixture_preserves_exact_int_clock_and_rejects_live_objects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preserve exact large/huge int timestamps, document invalid authority states, and reject live objects."""
    five_micro_raw: dict[str, Any] = {"input_tokens": 5, "output_tokens": 0}
    large_base = 2**53
    large_now = large_base + 5
    assert float(large_now) - float(large_base) == 4.0 and large_now - large_base == 5

    stale_large_int_adm = async_v1.AdmissionState(
        clock=large_now,
        health_observed_at=large_base,
        health_p95_age_seconds=0,
        entry_cached_at=large_now,
        pending_micro=0,
        tier=2,
        read_pending_micro=0,
        read_tier=2,
    )
    rebuilt_cache = stale_large_int_adm.build_cache()
    assert type(rebuilt_cache.clock()) is int and rebuilt_cache.clock() == large_now
    assert rebuilt_cache.health is not None
    assert type(rebuilt_cache.health.observed_at) is int and rebuilt_cache.health.observed_at == large_base
    assert type(rebuilt_cache.health.p95_age_seconds) is int and rebuilt_cache.health.p95_age_seconds == 0
    assert type(rebuilt_cache.entries[async_v1.WORKSPACE_ID][0]) is int

    issue_stale_case = async_v1.build_case(
        raw_usage=five_micro_raw,
        prompt_price=1_000_000,
        completion_price=0,
        fixture=async_v1.HandlerFixture(admission=stale_large_int_adm),
        tag="probe:large_int_issue_stale",
    )
    assert issue_stale_case.expected.outcome == "sync_required"
    assert issue_stale_case.expected.sync_required_reason == "not_eligible"

    settle_stale_case = async_v1.build_case(
        raw_usage=five_micro_raw,
        prompt_price=1_000_000,
        completion_price=0,
        settlement_admission=stale_large_int_adm,
        tag="probe:large_int_settle_stale",
    )
    assert settle_stale_case.expected.outcome == "sync_required"
    assert settle_stale_case.expected.status_code == 200
    assert settle_stale_case.expected.sync_required_reason == "admission_stale"

    for stale_case, exp_reason in ((issue_stale_case, "not_eligible"), (settle_stale_case, "admission_stale")):
        rep = _replay_counted_case(stale_case, monkeypatch, seed_reservation=False)
        assert rep.exc is None and rep.status_code == 200 and rep.payload is not None
        assert rep.payload["data"]["reason"] == exp_reason

    # Huge integer clock (> sys.float_info.max) must not convert to float or raise OverflowError.
    huge_int_adm = async_v1.AdmissionState(
        clock=10**400, health_observed_at=10**400, health_p95_age_seconds=0, entry_cached_at=10**400
    )
    huge_cache = huge_int_adm.build_cache()
    assert type(huge_cache.clock()) is int and huge_cache.clock() == 10**400

    # Deliberately representable invalid authority states survive HandlerFixture construction
    # and fail later when signing a ticket / building a case.
    for invalid_authority_fx in (
        async_v1.HandlerFixture(region=""),
        async_v1.HandlerFixture(journal_region=""),
        async_v1.HandlerFixture(epoch=0),
        async_v1.HandlerFixture(epoch=-1),
        async_v1.HandlerFixture(async_settle_ticket_ttl_seconds=5),
    ):
        with pytest.raises((ValueError, ValidationError)):
            async_v1.build_case(
                raw_usage=five_micro_raw, fixture=invalid_authority_fx, tag="probe:invalid_authority"
            )

    # Live runtimes with changing callbacks or instance method overrides, and
    # Settings instances with method overrides, cannot be passed to any builder.
    clock_ticks = iter((10, 10, 15, 15))
    advancing_rt = async_v1.Runtime(
        async_v1.make_signer(),
        async_v1.AdmissionCache(lambda _ws: async_v1.Admission(0, 2), clock=lambda: next(clock_ticks)),
        async_v1.JOURNAL_REGION,
        async_v1.EPOCH,
    )
    read_values = iter((async_v1.Admission(0, 2), async_v1.Admission(0, 2), async_v1.Admission(10**12, 2)))
    changing_read_rt = async_v1.Runtime(
        async_v1.make_signer(),
        async_v1.AdmissionCache(lambda _ws: next(read_values), clock=lambda: 10.0),
        async_v1.JOURNAL_REGION,
        async_v1.EPOCH,
    )
    shadowed_queue = async_v1.make_memory_handoff(running=True)
    shadowed_queue.accept = lambda row: handler.sync_required("handoff_unhealthy")  # type: ignore[method-assign]
    shadowed_queue_rt = async_v1.Runtime(
        async_v1.make_signer(),
        async_v1.CORPUS_FIXTURE.build_runtime().admission,
        async_v1.JOURNAL_REGION,
        async_v1.EPOCH,
        memory=shadowed_queue,
    )
    shadowed_settings = async_v1.CORPUS_FIXTURE.build_settings()
    object.__setattr__(shadowed_settings, "async_settle_pilot_allows", lambda _ws: False)

    for bad_rt in (advancing_rt, changing_read_rt, shadowed_queue_rt):
        with pytest.raises(TypeError):
            async_v1.build_case(raw_usage=five_micro_raw, runtime=bad_rt)  # type: ignore[call-arg]
        with pytest.raises(TypeError):
            async_v1.determine_expected_answer(
                issue_stale_case.body, kind="settle", mode="async", runtime=bad_rt  # type: ignore[call-arg]
            )
        with pytest.raises(ValueError, match="declarative HandlerFixture"):
            async_v1.build_case(raw_usage=five_micro_raw, fixture=bad_rt)  # type: ignore[arg-type]

    with pytest.raises(TypeError):
        async_v1.build_case(raw_usage=five_micro_raw, settings=shadowed_settings)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        async_v1.determine_expected_answer(
            issue_stale_case.body, kind="settle", mode="async", settings=shadowed_settings  # type: ignore[call-arg]
        )
    with pytest.raises(ValueError, match="declarative HandlerFixture"):
        async_v1.build_case(raw_usage=five_micro_raw, fixture=shadowed_settings)  # type: ignore[arg-type]


_INVALID_DECLARATIVE_FIXTURE_SPECS: tuple[tuple[str, Callable[[], Any]], ...] = (
    ("settings_bool_str_false", lambda: async_v1.HandlerFixture(async_settle_enabled="false")),  # type: ignore[arg-type]
    ("settings_bool_int_one", lambda: async_v1.HandlerFixture(async_settle_enabled=1)),  # type: ignore[arg-type]
    ("settings_bool_fastpath_str", lambda: async_v1.HandlerFixture(fastpath_pilot_all="false")),  # type: ignore[arg-type]
    ("settings_int_str", lambda: async_v1.HandlerFixture(async_settle_pilot_cap_micro="100")),  # type: ignore[arg-type]
    ("settings_int_bool", lambda: async_v1.HandlerFixture(async_settle_pilot_cap_micro=True)),
    ("settings_int_negative", lambda: async_v1.HandlerFixture(async_settle_pilot_cap_micro=-1)),
    ("settings_ttl_zero", lambda: async_v1.HandlerFixture(async_settle_ticket_ttl_seconds=0)),
    ("settings_ttl_over_max", lambda: async_v1.HandlerFixture(async_settle_ticket_ttl_seconds=301)),
    ("settings_protection_required", lambda: async_v1.HandlerFixture(async_settle_protection=False)),
    ("settings_fastpath_all_memory", lambda: async_v1.HandlerFixture(fastpath_pilot_all=True)),
    ("settings_bad_surface", lambda: async_v1.HandlerFixture(service_surface="bogus")),  # type: ignore[arg-type]
    ("settings_bad_handoff_mode", lambda: async_v1.HandlerFixture(async_settle_handoff_mode="bogus")),  # type: ignore[arg-type]
    ("fixture_bad_name", lambda: async_v1.HandlerFixture(name="bogus")),  # type: ignore[arg-type]
    ("fixture_outbox_with_memory_mode", lambda: async_v1.HandlerFixture(name="outbox", async_settle_handoff_mode="memory")),
    ("fixture_memory_with_outbox_mode", lambda: async_v1.HandlerFixture(name="memory", async_settle_handoff_mode="outbox")),
    ("fixture_epoch_bool", lambda: async_v1.HandlerFixture(epoch=True)),
    ("fixture_epoch_float", lambda: async_v1.HandlerFixture(epoch=2.0)),  # type: ignore[arg-type]
    ("fixture_runtime_present_str", lambda: async_v1.HandlerFixture(runtime_present="true")),  # type: ignore[arg-type]
    ("fixture_signer_present_int", lambda: async_v1.HandlerFixture(signer_present=1)),  # type: ignore[arg-type]
    ("fixture_no_runtime_with_signer", lambda: async_v1.HandlerFixture(runtime_present=False, signer_present=True, admission=None)),
    ("fixture_no_runtime_with_admission", lambda: async_v1.HandlerFixture(runtime_present=False, signer_present=False)),
    ("fixture_no_runtime_with_settlement_adm", lambda: async_v1.HandlerFixture(runtime_present=False, signer_present=False, admission=None, settlement_admission=None)),
    ("fixture_bad_seed_hex", lambda: async_v1.HandlerFixture(signer_seed_hex="zz" * 32)),
    ("fixture_seed_hex_with_space", lambda: async_v1.HandlerFixture(signer_seed_hex=" " + "11" * 31 + "1")),
    ("fixture_bad_signer_kid", lambda: async_v1.HandlerFixture(signer_kid="bad kid!")),
    ("fixture_bad_admission_type", lambda: async_v1.HandlerFixture(admission="bad")),  # type: ignore[arg-type]
    ("fixture_bad_settlement_admission_type", lambda: async_v1.HandlerFixture(settlement_admission="bad")),  # type: ignore[arg-type]
    ("fixture_unknown_named", lambda: async_v1.HandlerFixture.named("bogus")),  # type: ignore[arg-type]
    ("admission_clock_bool", lambda: async_v1.AdmissionState(clock=True)),
    ("admission_clock_nan", lambda: async_v1.AdmissionState(clock=float("nan"))),
    ("admission_clock_inf", lambda: async_v1.AdmissionState(clock=float("inf"))),
    ("admission_health_obs_only", lambda: async_v1.AdmissionState(health_observed_at=10.0, health_p95_age_seconds=None)),
    ("admission_health_p95_only", lambda: async_v1.AdmissionState(health_observed_at=None, health_p95_age_seconds=0.0)),
    ("admission_health_bool", lambda: async_v1.AdmissionState(health_p95_age_seconds=False)),
    ("admission_pending_without_tier", lambda: async_v1.AdmissionState(pending_micro=5, tier=None)),
    ("admission_tier_without_pending", lambda: async_v1.AdmissionState(pending_micro=None, tier=2)),
    ("admission_entry_values_without_timestamp", lambda: async_v1.AdmissionState(entry_cached_at=None, pending_micro=0, tier=2)),
    ("admission_entry_cached_at_pos_inf", lambda: async_v1.AdmissionState(entry_cached_at=float("inf"))),
    ("admission_entry_cached_at_bool", lambda: async_v1.AdmissionState(entry_cached_at=True)),
    ("admission_pending_bool", lambda: async_v1.AdmissionState(pending_micro=False)),
    ("admission_read_pending_bool", lambda: async_v1.AdmissionState(read_pending_micro=True)),
    ("admission_read_tier_float", lambda: async_v1.AdmissionState(read_tier=2.0)),  # type: ignore[arg-type]
    ("admission_workspace_non_str", lambda: async_v1.AdmissionState(workspace_id=123)),  # type: ignore[arg-type]
    ("admission_mixed_huge_clock_float_defaults", lambda: async_v1.AdmissionState(clock=10**400)),
    ("admission_mixed_huge_clock_float_entry", lambda: async_v1.AdmissionState(clock=10**400, health_observed_at=10**400, health_p95_age_seconds=0, entry_cached_at=10.0)),
    ("admission_mixed_huge_clock_health_record", lambda: async_v1.AdmissionState(clock=10**400, health_observed_at=None, health_p95_age_seconds=None, entry_cached_at=10**400, health_record=async_v1.DrainHealthRecord(), wall_clock=async_v1.NOW)),
    ("build_case_unknown_named_fixture", lambda: async_v1.build_case(raw_usage={"input_tokens": 1, "output_tokens": 1}, fixture="bogus")),  # type: ignore[arg-type]
    ("build_case_bad_settlement_adm", lambda: async_v1.build_case(raw_usage={"input_tokens": 1, "output_tokens": 1}, settlement_admission="bad")),  # type: ignore[arg-type]
)


@pytest.mark.parametrize(
    ("label", "factory"),
    _INVALID_DECLARATIVE_FIXTURE_SPECS,
    ids=[spec[0] for spec in _INVALID_DECLARATIVE_FIXTURE_SPECS],
)
def test_handler_fixture_and_admission_state_strict_validation(
    label: str,
    factory: Callable[[], Any],
) -> None:
    """Every invalid field type, coerced setting, or partial admission state fails strictly on construction."""
    with pytest.raises(ValueError):
        factory()


def test_finite_builder_arguments_validated_at_entry() -> None:
    """Reject invalid mode, kind, candidates, prompt_convention, and dataclass literals at entry."""
    base = async_v1.baseline_case()
    raw = {"input_tokens": 100, "output_tokens": 50}
    base_usage = billing.NormalizedUsage(
        uncached_input_tokens=100, total_prompt_tokens=100, output_tokens=50,
        cache_read_tokens=0, cache_creation_tokens=0, reasoning_tokens=0,
    )

    def _expect_val_err(match: str, *calls: Callable[[], Any]) -> None:
        for fn in calls:
            with pytest.raises(ValueError, match=match):
                fn()

    for bad_mode in ("ASYNC", "SYNC", "", "async ", None, 0):
        for fx in (
            async_v1.HandlerFixture(async_settle_enabled=False),
            async_v1.HandlerFixture(async_settle_decide_route=False),
            async_v1.CORPUS_FIXTURE,
        ):
            _expect_val_err(
                "unsupported mode",
                lambda bm=bad_mode, f=fx: async_v1.build_case(raw_usage=raw, mode=bm, fixture=f, ticket_now=async_v1.EXPIRED_TICKET_NOW),  # type: ignore[misc]
                lambda bm=bad_mode, f=fx: async_v1.build_counted_case(raw_usage=raw, usage=base_usage, charge_micro=75, mode=bm, fixture=f),  # type: ignore[misc]
                lambda bm=bad_mode, f=fx: async_v1.determine_expected_answer(base.body, kind="settle", mode=bm, fixture=f),  # type: ignore[misc]
            )
        _expect_val_err(
            "unsupported mode",
            lambda bm=bad_mode: async_v1.AsyncV1Case(body=base.body, mode=bm),  # type: ignore[misc]
            lambda bm=bad_mode: async_v1.RefusedCase(
                body=base.body, stage="parse", expected_status=400, expected_error_type="bad_request",
                expected_error_message="msg", reason="reason", tag="bad", mode=bm,  # type: ignore[misc]
            ),
        )

    for bad_kind in ("SETTLE", "REFUND", "", "other", None):
        _expect_val_err(
            "unsupported kind",
            lambda bk=bad_kind: async_v1.build_case(raw_usage=raw, kind=bk),  # type: ignore[misc]
            lambda bk=bad_kind: async_v1.build_counted_case(raw_usage=raw, usage=base_usage, charge_micro=75, kind=bk),  # type: ignore[misc]
            lambda bk=bad_kind: async_v1.determine_expected_answer(base.body, kind=bk, mode="async"),  # type: ignore[misc]
        )

    for bad_cand in ("2", "S", "", 1, None):
        _expect_val_err(
            "unsupported candidates",
            lambda bc=bad_cand: async_v1.default_endpoints(candidates=bc),  # type: ignore[misc]
            lambda bc=bad_cand: async_v1.build_case(raw_usage=raw, candidates=bc),  # type: ignore[misc]
            lambda bc=bad_cand: async_v1.build_counted_case(raw_usage=raw, usage=base_usage, charge_micro=75, candidates=bc),  # type: ignore[misc]
        )

    for bad_conv in ("INCLUDES_CACHE", "other", "", None):
        _expect_val_err(
            "unsupported prompt_convention",
            lambda bc=bad_conv: async_v1.make_endpoint(prompt_convention=bc),  # type: ignore[misc]
            lambda bc=bad_conv: async_v1.default_endpoints(prompt_convention=bc),  # type: ignore[misc]
            lambda bc=bad_conv: async_v1.build_case(raw_usage=raw, prompt_convention=bc),  # type: ignore[misc]
            lambda bc=bad_conv: async_v1.build_counted_case(raw_usage=raw, usage=base_usage, charge_micro=75, prompt_convention=bc),  # type: ignore[misc]
        )

    _expect_val_err("unsupported ExpectedAnswer.outcome", lambda: async_v1.ExpectedAnswer(outcome="bogus", status_code=200, stage="accepted"))  # type: ignore[arg-type]
    _expect_val_err("unsupported ExpectedAnswer.stage", lambda: async_v1.ExpectedAnswer(outcome="accepted", status_code=202, stage="bogus"))  # type: ignore[arg-type]
    _expect_val_err(
        "unsupported RefusedCase.stage",
        lambda: async_v1.RefusedCase(
            body=base.body, stage="bogus", expected_status=400, expected_error_type="bad_request",  # type: ignore[arg-type]
            expected_error_message="msg", reason="reason", tag="bad",
        ),
    )


def test_import_and_generation_skip_settings_sources_outside_pytest(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    dotenv_file = tmp_path / ".env"
    key_file = tmp_path / ".quill_cloud_keys.private"
    dotenv_file.write_bytes(b"\xff\xfeTR_ENVIRONMENT=from_dotenv\n")
    key_file.write_bytes(b"\xff\xfeKEY=from_home_key_file\n")
    dotenv_file.chmod(0)
    key_file.chmod(0)

    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("PYTEST_") and not k.startswith("TR_")
    }
    env["HOME"] = str(tmp_path)
    env["PYTHONPATH"] = f"{repo_root / 'src'}{os.pathsep}{repo_root}"
    env["TR_ENVIRONMENT"] = "invalid_from_env"
    env["TR_ASYNC_SETTLE_ENABLED"] = "false"
    env["TR_STORAGE_BACKEND"] = "invalid_from_env"

    script = (
        "import os, sys; "
        "assert 'pytest' not in sys.modules; "
        "assert 'PYTEST_CURRENT_TEST' not in os.environ; "
        "from trusted_router.config import Settings; "
        "from tests.terminal_corpus import async_v1; "
        "stg = async_v1.CORPUS_FIXTURE.build_settings(); "
        "assert type(stg) is Settings; "
        "assert stg.environment == 'test'; "
        "assert stg.async_settle_enabled is True; "
        "cases = async_v1.generate_cases(); "
        "refused = async_v1.generate_refused_cases(); "
        "sig = async_v1.signature_of(cases[0]); "
        "rebuilt = async_v1.case_for(sig); "
        "assert async_v1.signature_of(rebuilt) == sig; "
        "print(f'ok:{len(cases)}:{len(refused)}')"
    )
    try:
        proc = subprocess.run(  # noqa: S603 - fixed Python script, no shell or caller input
            [sys.executable, "-c", script],
            cwd=str(tmp_path),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        dotenv_file.chmod(0o600)
        key_file.chmod(0o600)

    assert proc.returncode == 0, f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
    assert proc.stdout.strip().startswith("ok:"), proc.stdout
