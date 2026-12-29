"""Turn every async-v1 terminal corpus case into an edge settle vector.

Reuses scripts/fastpath/edge_settle_vectors.py so each case runs through the
same patched Python async_settle_handler.handle harness that builds
fastpath/testdata/edge_settles_v1.json. Every corpus case is either emitted as
a vector or left out for a named reason derived from the case itself, so no
case disappears silently.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest import mock

from fastapi import HTTPException

from scripts.fastpath import async_settle_vectors, edge_settle_vectors
from tests.terminal_corpus import _async_v1_test_helpers as helpers
from tests.terminal_corpus import async_v1
from tests.terminal_corpus.async_v1_fixtures import (
    SUPPORTED_SETTINGS_FIELDS,
    AsyncV1Case,
    make_settings,
)
from trusted_router import billing_snapshot as billing
from trusted_router import catalog, catalog_data
from trusted_router import routing_snapshot as rs
from trusted_router.async_settle_ticket import verify_lookup_ticket
from trusted_router.catalog_data import Model, ModelEndpoint, Provider
from trusted_router.pricing import PriceTier
from trusted_router.services import async_settle_handler, edge_policy_publisher
from trusted_router.stage_d import MESSAGES_SNAPSHOT_REASON, frozen_pricing_text
from trusted_router.storage_models import GatewayAuthorization
from trusted_router.types import UsageType

# Reasons a corpus case may be left out before running the handler. Refunds
# hit /internal/gateway/refund, which edge/settle.go does not serve.
LEFT_OUT_REASONS: frozenset[str] = frozenset({
    "refund",
})

# Corpus tags left out because their settings have no field on EdgePolicy.
# Every setting that refuses a marked settle in the corpus maps to EdgePolicy
# (AsyncSettle.AdmissionEnabled, AdmissionWorkspaces, AdmissionExcludedWorkspaces),
# so none stays left out here.
LEFT_OUT_SETTING_TAGS: dict[str, str] = {}

# Refusal stages handled by Go's edge from EdgePolicy before Compose runs.
EDGE_POLICY_REFUSAL_STAGES: frozenset[str] = frozenset({
    "policy_disabled",
    "policy_not_taken",
})

# The only column and payload fields where a corpus vector's marked row differs
# from the open row seeded by tests/terminal_corpus/_async_v1_test_helpers.py.
MARKED_ROW_EXTRA_FIELDS: frozenset[str] = frozenset({
    "fastpath_end_of_life",
    "fastpath_envelope",
    "heartbeat_seq",
    "idempotency_fingerprint",
    "idempotency_key",
    "lease_id",
    "lease_mark",
    "pricing_snapshot",
    "stage_d_boot_kid",
    "stage_d_max_output_tokens",
    "stage_d_prompt_tokens",
    "stage_d_reason",
})


@dataclass(frozen=True)
class CorpusEdgeSettles:
    """Built edge settle vectors and per-reason accounting for the async-v1 corpus."""

    total: int
    vectors: tuple[dict[str, Any], ...]
    ask_count: int
    refusal_counts: dict[str, int]
    left_out: dict[str, tuple[str, ...]]

    @property
    def left_out_counts(self) -> dict[str, int]:
        return {reason: len(tags) for reason, tags in self.left_out.items()}

    @property
    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {"ask": self.ask_count}
        for reason, count in sorted(self.refusal_counts.items()):
            out[f"refusal:{reason}"] = count
        for reason, tags in sorted(self.left_out.items()):
            out[f"left_out:{reason}"] = len(tags)
        return out


def _left_out_reason(case: AsyncV1Case) -> str | None:
    """Decide from the case's own kind and settings whether it is left out."""
    if case.kind == "refund":
        return "refund"
    return LEFT_OUT_SETTING_TAGS.get(case.tag)


def _case_row(
    case: AsyncV1Case,
    parsed: async_settle_handler.Input,
    claims: Any,
) -> dict[str, Any]:
    first = parsed.snapshot.candidates[0]
    req = case.authorization_requirement
    try:
        eval_charge = billing.evaluate(
            parsed.snapshot, parsed.terminal.selected_endpoint, parsed.raw, parsed.observed,
        ).charge_micro
    except (ValueError, OverflowError):
        eval_charge = parsed.terminal.charge_micro
    desired_hold = (
        eval_charge + 1 if req.hold_relation == "under"
        else eval_charge - 1 if req.hold_relation == "over"
        else eval_charge
    )
    estimated = min(max(desired_hold, 1), 10**15)

    created_dt = dt.datetime.fromtimestamp(async_v1.NOW - req.created_at_offset_seconds, tz=dt.UTC)
    created_at = created_dt.isoformat().replace("+00:00", "Z")
    end_of_life = (created_dt + dt.timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    idem_key = f"idem-{claims.authorization_id}"
    auth = GatewayAuthorization(
        id=claims.authorization_id,
        workspace_id=claims.workspace_id,
        key_hash=claims.key_id,
        model_id=first.model_id,
        provider=first.provider,
        usage_type=UsageType.CREDITS,
        estimated_microdollars=estimated,
        credit_reservation_id=claims.reservation_id,
        created_at=created_at,
        requested_model_id=first.model_id,
        candidate_model_ids=[c.model_id for c in parsed.snapshot.candidates],
        region=claims.journal_region,
        endpoint_id=first.endpoint_id,
        candidate_endpoint_ids=[c.endpoint_id for c in parsed.snapshot.candidates],
        # Go's parseOpenMarkedRow (record.go) and the auditor's holdAdmission
        # (compare_record.go) refuse an open marked row without an admitted
        # idempotency_key and 64-hex idempotency_fingerprint (used for
        # marks.Admission), whereas _async_v1_test_helpers seeds None for both.
        idempotency_key=idem_key,
        idempotency_fingerprint=edge_settle_vectors._fingerprint(
            claims.workspace_id, claims.key_id, idem_key, first.model_id,
        ),
        invocation_nonce=claims.invocation_nonce,
        app_id=req.app_id,
        tags=dict(req.tags),
        # Python's not_admitted_so and Go's parseOpenMarkedRow require Stage D
        # fields and canonical frozen pricing on every open marked row.
        stage_d_boot_kid=edge_settle_vectors.BOOT_KID,
        stage_d_reason=MESSAGES_SNAPSHOT_REASON if parsed.terminal.route_type == "messages" else "ok",
        stage_d_prompt_tokens=40,
        stage_d_max_output_tokens=30,
        pricing_snapshot=frozen_pricing_text(parsed.snapshot.model_dump(mode="json")),
        # Python's _not_as_written and Go's parseOpenMarkedRow require
        # heartbeat_seq 0 in the payload of an open marked row (written by
        # storage_gcp.py whenever pricing_snapshot is set), whereas the
        # unmarked helper row leaves pricing_snapshot and heartbeat_seq unset.
        heartbeat_seq=0,
        fastpath_envelope=edge_settle_vectors.ENVELOPE,
        fastpath_end_of_life=end_of_life,
        lease_mark="settle",
        lease_id=edge_settle_vectors.LEASE_ID,
    )
    return edge_settle_vectors._db_row_from_auth(auth)


_SNAPSHOT_SETTINGS = rs.SnapshotSettings(
    regions=("us-central1",),
    primary_region="us-central1",
    region_payload=(
        rs.RegionEntry(
            id="us-central1",
            name="us-central1",
            primary=True,
            enabled=True,
            api_base_url="https://api.example.com",
            control_plane_url=None,
        ),
    ),
    stage_d=rs.StageDSettings(
        eligibility_enabled=True,
        heartbeat_enabled=True,
        require_heartbeat_declaration=True,
        pilot_workspaces=(),
    ),
    request_record_write_mode="typed",
)

_SNAPSHOT_ALIASES = rs.Aliases(
    router_prefix_rewrites=(),
    router_base_rewrites={},
    alias_targets={},
    dated_suffix_pattern=r"-\d{4}-\d{2}-\d{2}$",
    bare_vendor_prefix="openai/",
    variant_suffixes=(),
    provider_aliases={},
    provider_group_aliases={},
    router_provider_slugs=(),
    privacy_tiers={},
)

_SNAPSHOT_PARAMETERS = rs.ParameterRules(
    capability_required={},
    aliases={},
    route_declared=(),
)

_FIXTURE_PROVIDERS: dict[str, Provider] = {
    edge_settle_vectors.PROVIDER_SLUG: edge_settle_vectors._provider(
        edge_settle_vectors.PROVIDER_SLUG, edge_settle_vectors.PROVIDER_NAME,
    ),
    edge_settle_vectors.ALT_PROVIDER_SLUG: edge_settle_vectors._provider(
        edge_settle_vectors.ALT_PROVIDER_SLUG, edge_settle_vectors.ALT_PROVIDER_NAME,
    ),
    edge_settle_vectors.ANTHROPIC_PROVIDER_SLUG: edge_settle_vectors._provider(
        edge_settle_vectors.ANTHROPIC_PROVIDER_SLUG, edge_settle_vectors.ANTHROPIC_PROVIDER_NAME,
    ),
    edge_settle_vectors.BEDROCK_PROVIDER_SLUG: edge_settle_vectors._provider(
        edge_settle_vectors.BEDROCK_PROVIDER_SLUG, edge_settle_vectors.BEDROCK_PROVIDER_NAME,
    ),
}


def export_snapshot_endpoint(
    endpoint: ModelEndpoint,
    model: Model,
    provider: Provider,
    *,
    at: int,
) -> dict[str, Any]:
    """Export one live catalog endpoint through production's compile_routing_snapshot."""
    generated_at = dt.datetime.fromtimestamp(at, tz=dt.UTC).isoformat()
    inputs = rs.CatalogInputs(
        providers={provider.slug: provider},
        models=(model,),
        endpoints=(endpoint,),
        aliases=_SNAPSHOT_ALIASES,
        parameter_rules=_SNAPSHOT_PARAMETERS,
        requested_models=(),
        decision_chains={},
        ranking_evidence={
            "window": "7d",
            "generated_at": generated_at,
            "providers": [
                {
                    "provider": provider.slug,
                    "completion_rate": 1.0,
                    "p50_ttft_ms": 100,
                    "tokens_per_second": 100.0,
                    "samples": 40,
                    "throughput_samples": 10,
                }
            ],
        },
        prepaid_min_rank={},
        model_provider_preference={},
        catalog_resolved_at=at,
        expansions_clock=(at, at),
    )
    with mock.patch.dict(catalog_data.PROVIDERS, {provider.slug: provider}, clear=False):
        snap = rs.compile_routing_snapshot(
            at=at,
            horizon=3600,
            settings=_SNAPSHOT_SETTINGS,
            source_revision="corpus-test",
            plane=rs.Plane(cloud="gcp", region="us-central1"),
            inputs=inputs,
        )
    assert len(snap.endpoints) == 1, snap.endpoints
    return snap.endpoints[0].model_dump(mode="json")


def _build_one(
    case: AsyncV1Case,
    *,
    snapshot_cache: dict[ModelEndpoint, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    raw_bytes = case.wire_bytes()
    parsed = async_settle_handler.parse(raw_bytes)
    fx = case.fixture
    rt = fx.build_runtime()
    cfg = make_settings(
        **{name: getattr(fx, name) for name in SUPPORTED_SETTINGS_FIELDS},
        fastpath_full_record=True,
        fastpath_marked_settles=True,
        settle_outbox_enabled=True,
    )
    claims = verify_lookup_ticket(parsed.ticket, rt.ticket_keys, async_v1.NOW)
    db_row = _case_row(case, parsed, claims)
    selected = next(
        (c for c in parsed.snapshot.candidates if c.endpoint_id == parsed.terminal.selected_endpoint),
        None,
    )

    req = case.authorization_requirement
    with helpers.install_catalog_lifecycle_for_case(case):
        live_ep = (
            catalog.endpoint_for_id(selected.endpoint_id)
            if selected is not None
            else None
        )
    if req.endpoint_lifecycle == "retired":
        assert live_ep is None, (case.tag, live_ep)
    elif req.endpoint_lifecycle == "repriced":
        assert live_ep is not None, (case.tag, selected)
    elif req.endpoint_lifecycle == "unchanged":
        if selected is not None and live_ep is None:
            tiers = tuple(
                PriceTier(
                    max_prompt_tokens=tier.max_prompt_tokens,
                    prompt_price_microdollars_per_million_tokens=tier.rates.input_micro_per_million,
                    completion_price_microdollars_per_million_tokens=tier.rates.output_micro_per_million,
                    prompt_cached_price_microdollars_per_million_tokens=tier.rates.cached_input_micro_per_million,
                )
                for tier in selected.tiers
            )
            live_ep = async_v1.make_endpoint(
                prompt_convention=selected.prompt_convention,
                prompt_price=selected.rates.input_micro_per_million,
                completion_price=selected.rates.output_micro_per_million,
                price_tiers=tiers,
                endpoint_id=selected.endpoint_id,
                model_id=selected.model_id,
                provider=selected.provider,
            )
    else:
        raise AssertionError(f"{case.tag}: unsupported endpoint_lifecycle {req.endpoint_lifecycle!r}")

    live_models: dict[str, Model]
    live_endpoints: dict[str, ModelEndpoint]
    live_endpoint: dict[str, Any]
    if live_ep is not None:
        live_model = edge_settle_vectors._model(live_ep.model_id, live_ep.provider)
        live_endpoints = {live_ep.id: live_ep}
        live_models = {live_ep.model_id: live_model}
        exported = snapshot_cache.get(live_ep) if snapshot_cache is not None else None
        if exported is None:
            exported = export_snapshot_endpoint(
                live_ep,
                live_model,
                _FIXTURE_PROVIDERS[live_ep.provider],
                at=async_v1.NOW - 60,
            )
            if snapshot_cache is not None:
                snapshot_cache[live_ep] = exported
        live_endpoint = {
            "state": req.endpoint_lifecycle,
            "endpoint": copy.deepcopy(exported),
        }
    else:
        live_endpoints = {}
        live_models = {}
        live_endpoint = {"state": req.endpoint_lifecycle}

    def classify_refusal(
        name: str,
        trace: dict[str, Any],
        status_code: int,
        resp_body: dict[str, Any] | None,
        exc: HTTPException | None,
    ) -> tuple[str, str]:
        stage = edge_settle_vectors._observed_refusal_stage(
            name, trace, status_code, resp_body, cfg=cfg, workspace_id=claims.workspace_id,
        )
        owner = edge_settle_vectors._observed_refusal_rule_owner(name, trace, stage)
        if stage == "parse":
            return "body", f"{owner}:parse"
        if stage == "verify":
            assert exc is not None
            reason = async_settle_vectors._classify_verify_failure(
                parsed, rt.ticket_keys, async_v1.NOW, exc,
            )
            return reason, f"{owner}:{reason}"
        if stage == "exclusion":
            return "excluded", f"{owner}:{trace.get('excluded', 'excluded')}"
        if stage == "decide_off":
            return "decide_off", f"{owner}:decide_route_disabled"
        if stage == "price":
            assert exc is not None
            reason = async_settle_vectors._classify_price_failure(parsed, exc)
            return reason, f"{owner}:{reason}"
        if stage == "intent":
            return "body", f"{owner}:intent"
        if stage == "ticket_expired":
            return "ticket_expired", f"{owner}:ticket_expired"
        if stage == "policy_disabled":
            return "no_rules", f"{owner}:admission_disabled"
        if stage == "verify_ticket":
            if claims.epoch != rt.epoch:
                reason = "ticket_epoch"
            elif claims.journal_region != rt.effective_journal_region:
                reason = "journal_region"
            else:
                reason = "ticket_audience"
            return reason, f"{owner}:{reason}"
        if stage == "policy_not_taken":
            return "not_taken", f"{owner}:workspace_not_admitted"
        if stage == "unmarked":
            return "not_marked", f"{owner}:unmarked"
        if stage == "read_row":
            return "not_as_written", f"{owner}:row_not_as_written"
        if stage == "ticketed_row":
            return "not_the_tickets", f"{owner}:ticketed_row"
        if stage == "let_in":
            return "not_let_in", f"{owner}:let_in"
        if stage == "settled":
            return "settled", f"{owner}:settled"
        if stage == "record":
            if status_code == 200:
                return "record_too_large", f"{owner}:record_too_large"
            return "unrecordable", f"{owner}:unrecordable"
        raise AssertionError(f"{name}: unhandled refusal stage {stage!r}")

    vec = edge_settle_vectors._run_case(
        case.tag,
        db_row=db_row,
        snapshot=parsed.snapshot,
        live_models=live_models,
        live_endpoints=live_endpoints,
        cfg=cfg,
        rt=rt,
        now=async_v1.NOW,
        raw_bytes=raw_bytes,
        selected_provider=selected.provider if selected is not None else None,
        provider_display="" if selected is None else None,
        kind=case.kind,
        synchronous=case.synchronous,
        record_refusal_body=True,
        classify_refusal=classify_refusal,
    )
    vec["mode"] = case.mode
    vec["live_endpoint"] = live_endpoint
    policy: dict[str, Any] = {"admission_enabled": cfg.async_settle_admission_enabled}
    policy.update(edge_policy_publisher.admission_workspaces(cfg))
    vec["policy"] = policy
    if (
        not case.synchronous
        and req.endpoint_lifecycle == "retired"
        and vec["expect"]["ask"] is not None
    ):
        # Python resolves the provider display name from PROVIDERS even when
        # the endpoint left MODEL_ENDPOINTS, so Python asks the lease. Go reads
        # the name from Snapshot.Endpoint and hands the settle on instead.
        vec["expect"]["go_pass_reason"] = "no_provider_name"  # noqa: S105 - pass-through reason, not a password.
    return vec


def build_vectors(cases: Sequence[AsyncV1Case] | None = None) -> CorpusEdgeSettles:
    """Build edge settle vectors for every case in async_v1.generate_cases()."""
    corpus = tuple(async_v1.generate_cases() if cases is None else cases)
    vectors: list[dict[str, Any]] = []
    ask_count = 0
    refusal_counts: dict[str, int] = {}
    left_out_lists: dict[str, list[str]] = {}

    snapshot_cache: dict[ModelEndpoint, dict[str, Any]] = {}
    for case in corpus:
        left_out_reason = _left_out_reason(case)
        if left_out_reason is not None:
            assert left_out_reason in LEFT_OUT_REASONS, (case.tag, left_out_reason)
            left_out_lists.setdefault(left_out_reason, []).append(case.tag)
            continue
        vec = _build_one(case, snapshot_cache=snapshot_cache)
        vectors.append(vec)
        if vec["expect"]["ask"] is not None:
            ask_count += 1
        else:
            refusal = vec["expect"]["refusal"]
            assert refusal is not None
            reason = refusal["reason"]
            refusal_counts[reason] = refusal_counts.get(reason, 0) + 1

    built = CorpusEdgeSettles(
        total=len(corpus),
        vectors=tuple(vectors),
        ask_count=ask_count,
        refusal_counts=dict(sorted(refusal_counts.items())),
        left_out={reason: tuple(tags) for reason, tags in sorted(left_out_lists.items())},
    )
    assert_all_accounted_for(corpus, built)
    return built


def assert_all_accounted_for(
    cases: Sequence[AsyncV1Case],
    built: CorpusEdgeSettles,
) -> None:
    """Hold that every corpus case is emitted or left out under its declared reason."""
    expected_tags = [case.tag for case in cases]
    assert all(expected_tags), "every corpus case must carry a non-empty tag"
    assert len(expected_tags) == len(set(expected_tags)), "duplicate corpus case tags"
    expected_set = set(expected_tags)
    cases_by_tag = {case.tag: case for case in cases}

    vector_names = [vec["name"] for vec in built.vectors]
    assert len(vector_names) == len(set(vector_names)), "duplicate vector names"
    vector_set = set(vector_names)

    unknown_reasons = set(built.left_out) - LEFT_OUT_REASONS
    assert not unknown_reasons, f"unknown left-out reasons: {sorted(unknown_reasons)}"
    left_out_names = [tag for tags in built.left_out.values() for tag in tags]
    assert len(left_out_names) == len(set(left_out_names)), "duplicate left-out tags"
    left_out_set = set(left_out_names)

    for tag in built.left_out.get("refund", ()):
        assert tag in cases_by_tag and cases_by_tag[tag].kind == "refund", (
            f"non-refund case left out under refund: {tag}"
        )
    for tag in vector_names:
        assert tag in cases_by_tag and cases_by_tag[tag].kind != "refund", (
            f"refund case emitted as vector: {tag}"
        )

    overlap = vector_set & left_out_set
    assert not overlap, f"cases both emitted and left out: {sorted(overlap)}"
    seen = vector_set | left_out_set
    missing = expected_set - seen
    extra = seen - expected_set
    assert not missing, f"corpus cases missing from vectors and left_out: {sorted(missing)}"
    assert not extra, f"unexpected case names outside corpus: {sorted(extra)}"

    grouped: dict[str, list[str]] = {}
    for case in cases:
        reason = _left_out_reason(case)
        if reason is not None:
            grouped.setdefault(reason, []).append(case.tag)
    want_left_out = {reason: tuple(tags) for reason, tags in sorted(grouped.items())}
    assert built.left_out == want_left_out, (
        f"left-out mismatch: got {built.left_out!r}, want {want_left_out!r}"
    )

    actual_asks = sum(1 for vec in built.vectors if vec["expect"]["ask"] is not None)
    actual_refusals = sum(1 for vec in built.vectors if vec["expect"]["refusal"] is not None)
    assert actual_asks == built.ask_count
    assert actual_refusals == sum(built.refusal_counts.values())
    assert actual_asks + actual_refusals == len(built.vectors)
    assert len(built.vectors) + sum(built.left_out_counts.values()) == len(cases)
    assert built.total == len(cases) == sum(built.counts.values())


def write_vectors(vectors: Sequence[dict[str, Any]], path: Path) -> int:
    """Write vectors in edge_settles_v1.json format and return how many were written."""
    lines = [json.dumps(vec, sort_keys=True, separators=(",", ":")) for vec in vectors]
    path.write_text("[\n" + ",\n".join(lines) + "\n]\n", encoding="utf-8")
    return len(vectors)
