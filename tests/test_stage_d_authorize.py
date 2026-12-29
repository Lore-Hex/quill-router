from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from starlette.requests import Request

from tests.fakes.spanner import make_fake_store
from trusted_router.catalog import MODEL_ENDPOINTS, MODELS, effective_endpoint
from trusted_router.catalog_data import Model, ModelEndpoint
from trusted_router.config import Settings
from trusted_router.routes.internal import gateway
from trusted_router.routes.internal.gateway import (
    _gateway_stage_d_payload,
    _stage_d_eligibility_reason,
)
from trusted_router.schemas import GatewayAuthorizeRequest
from trusted_router.stage_d import (
    MESSAGES_SNAPSHOT_REASON,
    NOT_STREAMING_SNAPSHOT_REASON,
    billing_pricing_snapshot,
    canonical_pricing_snapshot,
    endpoint_pricing_document,
)
from trusted_router.storage import configure_store
from trusted_router.storage_gcp_authorize import AuthorizeOutcome
from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE
from trusted_router.storage_models import (
    CreditAccount,
    GatewayAuthorization,
    GatewayBoot,
    Workspace,
)
from trusted_router.types import UsageType

FIXTURES = Path(__file__).parent / "fixtures" / "stage_d"


def _credit_candidate() -> tuple[Model, ModelEndpoint]:
    endpoint = effective_endpoint(
        next(endpoint for endpoint in MODEL_ENDPOINTS.values() if endpoint.usage_type == "Credits")
    )
    return MODELS[endpoint.model_id], endpoint


def test_invocation_nonce_is_limited_to_64_characters() -> None:
    GatewayAuthorizeRequest(api_key_hash="hash", model="model", invocation_nonce="n" * 64)
    with pytest.raises(ValueError):
        GatewayAuthorizeRequest(api_key_hash="hash", model="model", invocation_nonce="n" * 65)


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({}, "ok"),
        ({"pilot_workspace_ids": frozenset({"other"})}, "workspace_not_pilot"),
        ({"heartbeat_enabled": False}, "heartbeats_disabled"),
        ({"boot_accepted": False}, "boot_not_accepted"),
        ({"require_heartbeat_declaration": True}, "heartbeat_undeclared"),
        ({"require_heartbeat_declaration": True, "heartbeat_declared": True}, "ok"),
        # Until the setting is on, the declaration is stored and not read.
        ({"heartbeat_declared": False}, "ok"),
        ({"heartbeat_declared": True}, "ok"),
        # An unaccepted boot is refused for that, whatever it declared.
        (
            {"boot_accepted": False, "require_heartbeat_declaration": True,
             "heartbeat_declared": True},
            "boot_not_accepted",
        ),
        # The declaration is asked before the stream test: a boot that does
        # not heartbeat is the reason, even for a request that does not stream.
        ({"require_heartbeat_declaration": True, "stream": None}, "heartbeat_undeclared"),
        ({"stream": None}, "not_streaming"),
        ({"route_type": "embeddings"}, "route"),
        ({"mixed": True}, "mixed_usage_type"),
        ({"standard_endpoint_pricing": False}, "pricing_kind"),
        ({"service_tier": "priority"}, "service_tier"),
        ({"settlement_backend": False}, "settlement_backend"),
        ({"eligibility_enabled": False}, "stage_d_disabled"),
    ],
)
def test_stage_d_eligibility_has_each_closed_reason(
    overrides: dict[str, object], reason: str
) -> None:
    model, credits = _credit_candidate()
    candidates = [(model, credits)]
    if overrides.pop("mixed", False):
        byok = next(endpoint for endpoint in MODEL_ENDPOINTS.values() if endpoint.usage_type == "BYOK")
        candidates.append((MODELS[byok.model_id], byok))
    kwargs = {
        "stream": True,
        "route_type": "chat.completions",
        "endpoint_candidates": candidates,
        "standard_endpoint_pricing": True,
        "service_tier": None,
        "settlement_backend": True,
        "boot_accepted": True,
        **overrides,
    }
    eligibility_enabled = bool(kwargs.pop("eligibility_enabled", True))
    assert _stage_d_eligibility_reason(eligibility_enabled=eligibility_enabled, **kwargs) == reason  # type: ignore[arg-type]


def test_typed_authorize_inserts_cohort_sequence_zero_and_snapshot() -> None:
    store, db = make_fake_store(request_record_write_mode="typed")
    workspace = Workspace(id="stage-d-workspace", name="Stage D", owner_user_id="user-1")
    store._write_entity("workspace", workspace.id, workspace)
    store._write_entity("credit", workspace.id, CreditAccount(workspace_id=workspace.id))
    db.typed.setdefault(CREDIT_BALANCE_TABLE, {})[(workspace.id, 0)] = {
        "workspace_id": workspace.id,
        "shard": 0,
        "total_credits": 1_000_000,
        "total_usage": 0,
        "reserved": 0,
        "source_updated_at": None,
        "updated_at": None,
    }
    _raw, key = store.api_keys.create(
        workspace_id=workspace.id,
        name="stage-d",
        creator_user_id=workspace.owner_user_id,
        limit_microdollars=1_000_000,
    )
    model, endpoint = _credit_candidate()
    snapshot = canonical_pricing_snapshot(endpoint_pricing_document((endpoint,)))

    outcome, authorization = store.authorize_gateway_typed(
        workspace_id=workspace.id,
        key_hash=key.hash,
        estimate=300,
        has_credit_candidate=True,
        reservation_usage_type=UsageType.CREDITS,
        model_id=model.id,
        provider=endpoint.provider,
        requested_model_id=model.id,
        candidate_model_ids=[model.id],
        region="us-central1",
        endpoint_id=endpoint.id,
        candidate_endpoint_ids=[endpoint.id],
        idempotency_key="stage-d-idempotency",
        idempotency_fingerprint="f" * 64,
        expires_at=datetime.now(UTC) + timedelta(hours=2),
        pricing_snapshot=snapshot,
        stage_d_reason="ok",
        stage_d_prompt_tokens=100,
        stage_d_max_output_tokens=100,
        stage_d_boot_kid="boot-stage-d",
        invocation_nonce="invocation-original",
    )

    assert outcome == AuthorizeOutcome.ACCEPTED
    assert authorization is not None
    row = db.gateway_authorizations[authorization.id]
    assert row["heartbeat_seq"] == 0
    assert row["pricing_snapshot"] == snapshot
    assert row["stage_d_boot_kid"] == "boot-stage-d"
    assert row["invocation_nonce"] == "invocation-original"
    assert [
        row["started_at"],
        row["heartbeat_at"],
        row["heartbeat_hash"],
        row["selected_endpoint_id"],
        row["delivered_usage"],
    ] == [None] * 5

    ineligible_outcome, ineligible = store.authorize_gateway_typed(
        workspace_id=workspace.id,
        key_hash=key.hash,
        estimate=300,
        has_credit_candidate=True,
        reservation_usage_type=UsageType.CREDITS,
        model_id=model.id,
        provider=endpoint.provider,
        requested_model_id=model.id,
        candidate_model_ids=[model.id],
        region="us-central1",
        endpoint_id=endpoint.id,
        candidate_endpoint_ids=[endpoint.id],
        idempotency_key="stage-d-ineligible",
        idempotency_fingerprint="e" * 64,
        video_pricing_snapshot=snapshot,
        expires_at=datetime.now(UTC) + timedelta(hours=2),
        stage_d_reason="not_streaming",
        stage_d_prompt_tokens=100,
        stage_d_max_output_tokens=100,
    )
    assert ineligible_outcome == AuthorizeOutcome.ACCEPTED
    assert ineligible is not None
    reloaded = store.get_gateway_authorization(ineligible.id)
    assert reloaded is not None and reloaded.video_pricing_snapshot == snapshot
    ineligible_row = db.gateway_authorizations[ineligible.id]
    assert [ineligible_row[column] for column in (
        "started_at",
        "heartbeat_seq",
        "heartbeat_at",
        "heartbeat_hash",
        "selected_endpoint_id",
        "delivered_usage",
        "pricing_snapshot",
    )] == [None] * 7


def test_stage_d_authorize_payload_uses_snapshot_and_estimate_cap() -> None:
    document = json.loads((FIXTURES / "pricing_document.json").read_bytes())
    authorization = GatewayAuthorization(
        id="gwa-stage-d-eligible",
        workspace_id="workspace",
        key_hash="key",
        model_id="model",
        provider="anthropic",
        usage_type=UsageType.CREDITS,
        estimated_microdollars=300,
        pricing_snapshot=canonical_pricing_snapshot(document),
        heartbeat_seq=0,
        stage_d_reason="ok",
    )
    expected = json.loads((FIXTURES / "authorize_response_eligible.json").read_bytes())["data"]
    assert {
        "authorization_id": authorization.id,
        **_gateway_stage_d_payload(authorization),
    } == expected

    ineligible = GatewayAuthorization(
        id="gwa-stage-d-ineligible",
        workspace_id="workspace",
        key_hash="key",
        model_id="model",
        provider="anthropic",
        usage_type=UsageType.CREDITS,
        estimated_microdollars=500,
        stage_d_reason="not_streaming",
    )
    expected_ineligible = json.loads(
        (FIXTURES / "authorize_response_ineligible.json").read_bytes()
    )["data"]
    assert {
        "authorization_id": ineligible.id,
        **_gateway_stage_d_payload(ineligible),
    } == expected_ineligible


@pytest.mark.parametrize("app_markup,receipt", [(0, False), (1_250, False), (0, True), (1_250, True)])
def test_app_markup_and_receipt_fee_remain_in_stage_d_cohort(
    monkeypatch: pytest.MonkeyPatch, app_markup: int, receipt: bool,
) -> None:
    store, db = make_fake_store(request_record_write_mode="typed")
    workspace = Workspace(id="stage-d-fees", name="Stage D fees", owner_user_id="user-1")
    store._write_entity("workspace", workspace.id, workspace)
    store._write_entity("credit", workspace.id, CreditAccount(workspace_id=workspace.id))
    db.typed.setdefault(CREDIT_BALANCE_TABLE, {})[(workspace.id, 0)] = {
        "workspace_id": workspace.id,
        "shard": 0,
        "total_credits": 1_000_000,
        "total_usage": 0,
        "reserved": 0,
        "source_updated_at": None,
        "updated_at": None,
    }
    _raw, key = store.api_keys.create(
        workspace_id=workspace.id,
        name="stage-d-fees",
        creator_user_id=workspace.owner_user_id,
        limit_microdollars=1_000_000,
    )
    configure_store(store)
    monkeypatch.setattr(gateway, "verify_boot_auth", lambda **_kwargs: True)
    monkeypatch.setattr(
        gateway,
        "_oauth_app_terms_for_key",
        lambda _key: (app_markup, "app-owner"),
    )
    body = GatewayAuthorizeRequest(
        api_key_hash=key.hash,
        idempotency_key="stage-d-fees",
        model="anthropic/claude-haiku-4.5",
        estimated_input_tokens=100,
        max_output_tokens=100,
        stream=True,
        route_type="chat.completions",
        inference_receipt=receipt,
    )

    response = gateway._authorize_gateway_sync(
        Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/",
                "headers": [(b"x-tr-boot-auth", b"kid=boot-fees,sig=x")],
            }
        ),
        body,
        Settings(
            environment="test",
            stage_d_eligibility_enabled=True,
            stage_d_pilot_workspace_ids=workspace.id,
        ),
    )["data"]

    stored = db.gateway_authorizations[response["authorization_id"]]
    assert json.loads(stored["payload"])["app_markup_basis_points"] == app_markup
    assert response["receipt_fee_basis_points"] == (1_200 if receipt else 0)
    assert response["candidate_cost_reporting"] is (app_markup == 0 and not receipt)
    assert response["stage_d"] == {"eligible": True, "reason": "ok"}
    assert response["candidate_prices"]


@pytest.mark.parametrize(
    ("require", "declares", "model", "expected"),
    [
        # Off, the setting changes nothing: today's cohort, whatever is stored.
        (False, False, "anthropic/claude-haiku-4.5", {"eligible": True, "reason": "ok"}),
        (False, True, "anthropic/claude-haiku-4.5", {"eligible": True, "reason": "ok"}),
        (True, False, "anthropic/claude-haiku-4.5", {"eligible": False, "reason": "heartbeat_undeclared"}),
        (True, True, "anthropic/claude-haiku-4.5", {"eligible": True, "reason": "ok"}),
        (True, True, "stealth/eliza-quark", {"eligible": False, "reason": "pricing_kind"}),
        (True, True, "stealth/red-dolphin", {"eligible": False, "reason": "pricing_kind"}),
    ],
)
def test_stage_d_cohort_reads_the_declaration_stored_on_the_boot(
    monkeypatch: pytest.MonkeyPatch,
    require: bool,
    declares: bool,
    model: str,
    expected: dict[str, object],
) -> None:
    store, db = make_fake_store(request_record_write_mode="typed")
    workspace = Workspace(id="stage-d-declared", name="Declared", owner_user_id="user-1")
    store._write_entity("workspace", workspace.id, workspace)
    store._write_entity("credit", workspace.id, CreditAccount(workspace_id=workspace.id))
    db.typed.setdefault(CREDIT_BALANCE_TABLE, {})[(workspace.id, 0)] = {
        "workspace_id": workspace.id,
        "shard": 0,
        "total_credits": 1_000_000,
        "total_usage": 0,
        "reserved": 0,
        "source_updated_at": None,
        "updated_at": None,
    }
    _raw, key = store.api_keys.create(
        workspace_id=workspace.id,
        name="stage-d-declared",
        creator_user_id=workspace.owner_user_id,
        limit_microdollars=1_000_000,
    )
    store.observe_gateway_boot(
        GatewayBoot(
            kid="boot-declared",
            jwk={"kty": "OKP", "crv": "Ed25519", "x": "AA"},
            approved=True,
            verified=True,
            image_digest="sha256:" + "11" * 32,
            attestation_kind="gcp-cs-jwt",
            registered_at="2026-10-04T00:00:00Z",
            declares_usage_heartbeat=declares,
        )
    )
    configure_store(store)
    # The signature check is not under test; the record it read is.
    monkeypatch.setattr(gateway, "verify_boot_auth", lambda **_kwargs: True)

    response = gateway._authorize_gateway_sync(
        Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/",
                "headers": [(b"x-tr-boot-auth", b"kid=boot-declared,sig=x")],
            }
        ),
        GatewayAuthorizeRequest(
            api_key_hash=key.hash,
            idempotency_key="stage-d-declared",
            model=model,
            region="us-central1",
            provider={"only": ["stealth"], "allow_fallbacks": False, "usage": "credits"}
            if model.startswith("stealth/") else None,
            estimated_input_tokens=100,
            max_output_tokens=100,
            stream=True,
            route_type="chat.completions",
        ),
        Settings(
            environment="test",
            stage_d_eligibility_enabled=True,
            stage_d_pilot_workspace_ids=workspace.id,
            stage_d_require_heartbeat_declaration=require,
        ),
    )["data"]

    assert response["stage_d"] == expected
    if expected["reason"] == "pricing_kind":
        assert response["estimated_cost_microdollars"] == 0
        assert "cap_micro" not in response and "candidate_prices" not in response
        stored = db.gateway_authorizations[response["authorization_id"]]
        assert stored["estimated_microdollars"] == 0
        assert stored["pricing_snapshot"] is None


def test_sponsored_stream_excludes_only_the_single_fully_free_route() -> None:
    ep = MODEL_ENDPOINTS["stealth/eliza-quark@stealth/prepaid"]

    def reason(*endpoints: ModelEndpoint) -> str:
        return _stage_d_eligibility_reason(
            eligibility_enabled=True, boot_accepted=True, stream=True, route_type="responses",
            endpoint_candidates=[(MODELS[e.model_id], e) for e in endpoints],
            standard_endpoint_pricing=True, service_tier=None, settlement_backend=True,
        )

    assert reason(ep) == "pricing_kind"
    assert reason(ep, _credit_candidate()[1]) == "ok"
    assert reason(replace(ep, request_price_microdollars=1)) == "ok"
    assert reason(replace(ep, completion_price_microdollars_per_million_tokens=1)) == "ok"
    tier = replace(ep.price_tiers[0], prompt_cached_price_microdollars_per_million_tokens=1)
    assert reason(replace(ep, price_tiers=(tier,))) == "ok"
    assert reason(replace(ep, price_tiers=())) == "ok"


def test_stage_d_eligibility_kill_switch_declares_nothing_eligible() -> None:
    """The code default is off; production opens the cohort to every workspace.
    The kill switch declares nothing eligible when disabled.
    """
    from trusted_router.routes.internal.gateway import _stage_d_eligibility_reason

    assert Settings(environment="test").stage_d_eligibility_enabled is False
    rollout = (Path(__file__).parents[1] / "scripts" / "deploy" / "rollout.sh").read_text()
    for literal in (
        '"TR_STAGE_D_ELIGIBILITY_ENABLED=true"',
        '"TR_STAGE_D_HEARTBEAT_ENABLED=true"',
        '"TR_STAGE_D_PILOT_WORKSPACE_IDS="',
        '"TR_SPEND_LEASE_ACCEPTED_GCP_IMAGE_DIGESTS="',
        '"TR_REAP_SNAPSHOT_BOOKING_ENABLED=true"',
    ):
        assert literal in rollout
    reason = _stage_d_eligibility_reason(
        eligibility_enabled=False,
        stream=True,
        route_type="chat.completions",
        endpoint_candidates=[],
        standard_endpoint_pricing=True,
        service_tier=None,
        settlement_backend=True,
    )
    assert reason == "stage_d_disabled"


def test_stage_d_deploy_cohort_is_empty() -> None:
    rollout = (Path(__file__).parents[1] / "scripts" / "deploy" / "rollout.sh").read_text()
    assert re.findall(r'^\s*"TR_STAGE_D_PILOT_WORKSPACE_IDS=([^"\n]*)"', rollout, re.M) == [""]


@pytest.mark.parametrize("route_type", ["chat.completions", "responses"])
@pytest.mark.parametrize(
    ("pilot_workspace_ids", "expected_reason"),
    [("", "ok"), ("other-workspace", "workspace_not_pilot")],
)
def test_stage_d_empty_cohort_admits_arbitrary_workspace(
    route_type: str, pilot_workspace_ids: str, expected_reason: str
) -> None:
    settings = Settings(environment="test", stage_d_pilot_workspace_ids=pilot_workspace_ids)
    assert _stage_d_eligibility_reason(
        eligibility_enabled=True,
        workspace_id="arbitrary-workspace",
        pilot_workspace_ids=settings.stage_d_pilot_workspaces,
        heartbeat_enabled=True,
        boot_accepted=True,
        stream=True,
        route_type=route_type,
        endpoint_candidates=[_credit_candidate()],
        standard_endpoint_pricing=True,
        service_tier=None,
        settlement_backend=True,
    ) == expected_reason


def test_stage_d_replay_is_always_ineligible_and_echoes_stored_nonce(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, db = make_fake_store(request_record_write_mode="typed")
    workspace = Workspace(id="stage-d-replay", name="Stage D replay", owner_user_id="user-1")
    store._write_entity("workspace", workspace.id, workspace)
    store._write_entity("credit", workspace.id, CreditAccount(workspace_id=workspace.id))
    db.typed.setdefault(CREDIT_BALANCE_TABLE, {})[(workspace.id, 0)] = {
        "workspace_id": workspace.id,
        "shard": 0,
        "total_credits": 1_000_000,
        "total_usage": 0,
        "reserved": 0,
        "source_updated_at": None,
        "updated_at": None,
    }
    _raw, key = store.api_keys.create(
        workspace_id=workspace.id,
        name="stage-d-replay",
        creator_user_id=workspace.owner_user_id,
        limit_microdollars=1_000_000,
    )
    configure_store(store)
    monkeypatch.setattr(gateway, "verify_boot_auth", lambda **_kwargs: True)
    body = GatewayAuthorizeRequest(
        api_key_hash=key.hash,
        idempotency_key="stage-d-replay",
        model="anthropic/claude-haiku-4.5",
        estimated_input_tokens=100,
        max_output_tokens=100,
        stream=True,
        route_type="chat.completions",
        invocation_nonce="original-invocation",
    )
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/",
            "headers": [(b"x-tr-boot-auth", b"kid=boot-replay,sig=x")],
        }
    )
    enabled = Settings(
        environment="test",
        stage_d_eligibility_enabled=True,
        stage_d_pilot_workspace_ids=workspace.id,
    )

    first = gateway._authorize_gateway_sync(request, body, enabled)["data"]
    assert first["stage_d"] == {"eligible": True, "reason": "ok"}
    assert "invocation_nonce" not in first
    stored = store.get_gateway_authorization(first["authorization_id"])
    assert stored is not None
    assert stored.invocation_nonce == "original-invocation"
    assert stored.stage_d_boot_kid == "boot-replay"

    replay_body = body.model_copy(update={"invocation_nonce": "different-invocation"})

    disabled_replay = gateway._authorize_gateway_sync(
        request,
        replay_body,
        Settings(environment="test", stage_d_eligibility_enabled=False),
    )["data"]
    assert disabled_replay["idempotent_replay"] is True
    assert disabled_replay["stage_d"] == {
        "eligible": False,
        "reason": "replayed",
    }
    assert disabled_replay["invocation_nonce"] == "original-invocation"
    assert "candidate_prices" not in disabled_replay
    assert "cap_micro" not in disabled_replay

    enabled_replay = gateway._authorize_gateway_sync(request, replay_body, enabled)["data"]
    assert enabled_replay["idempotent_replay"] is True
    assert enabled_replay["stage_d"] == {"eligible": False, "reason": "replayed"}
    assert enabled_replay["invocation_nonce"] == "original-invocation"
    assert "candidate_prices" not in enabled_replay
    assert "cap_micro" not in enabled_replay


def test_billing_pricing_snapshot_takes_leased_not_streaming_like_ok() -> None:
    assert NOT_STREAMING_SNAPSHOT_REASON == "leased_not_streaming"
    _model, endpoint = _credit_candidate()
    snapshot = canonical_pricing_snapshot(endpoint_pricing_document((endpoint,)))
    base = GatewayAuthorization(
        id="gwa-leased-ns",
        workspace_id="workspace",
        key_hash="key",
        model_id=endpoint.model_id,
        provider=endpoint.provider,
        usage_type=UsageType.CREDITS,
        estimated_microdollars=300,
        endpoint_id=endpoint.id,
        candidate_endpoint_ids=[endpoint.id],
        candidate_model_ids=[endpoint.model_id],
        pricing_snapshot=snapshot,
        stage_d_reason=NOT_STREAMING_SNAPSHOT_REASON,
    )
    ok_doc = billing_pricing_snapshot(replace(base, stage_d_reason="ok"))
    ns_doc = billing_pricing_snapshot(base)
    assert ok_doc is not None and ns_doc == ok_doc
    for excluded in (
        {"pricing_snapshot": None},
        {"usage_type": UsageType.BYOK},
        {"app_markup_basis_points": 500},
        {"receipt_fee_basis_points": 1_200},
        {"custom_model_markup_basis_points": 100},
        {"custom_model_id": "custom-1"},
        {"user_provided_model_id": "user-1"},
        {"additional_cost_reservation_microdollars": 1},
        {"video_pricing_snapshot": snapshot},
        {"native_batch_eligible": True},
        {"stage_d_reason": "not_streaming"},
    ):
        assert billing_pricing_snapshot(replace(base, **excluded)) is None, excluded


def test_leased_not_streaming_authorize_answer_and_replay_match_not_streaming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, db = make_fake_store(request_record_write_mode="typed")
    workspace = Workspace(id="stage-d-leased-ns", name="Leased NS", owner_user_id="user-1")
    store._write_entity("workspace", workspace.id, workspace)
    store._write_entity("credit", workspace.id, CreditAccount(workspace_id=workspace.id))
    db.typed.setdefault(CREDIT_BALANCE_TABLE, {})[(workspace.id, 0)] = {
        "workspace_id": workspace.id,
        "shard": 0,
        "total_credits": 1_000_000,
        "total_usage": 0,
        "reserved": 0,
        "source_updated_at": None,
        "updated_at": None,
    }
    _raw, key = store.api_keys.create(
        workspace_id=workspace.id,
        name="leased-ns",
        creator_user_id=workspace.owner_user_id,
        limit_microdollars=1_000_000,
    )
    configure_store(store)
    monkeypatch.setattr(gateway, "verify_boot_auth", lambda **_kwargs: True)

    model = MODELS["anthropic/claude-haiku-4.5"]
    endpoint = effective_endpoint(MODEL_ENDPOINTS["anthropic/claude-haiku-4.5@anthropic/prepaid"])
    snapshot = canonical_pricing_snapshot(endpoint_pricing_document((endpoint,)))
    leased_ns = GatewayAuthorization(
        id="gwa-leased-ns-answer",
        workspace_id=workspace.id,
        key_hash=key.hash,
        model_id=model.id,
        provider=endpoint.provider,
        usage_type=UsageType.CREDITS,
        estimated_microdollars=300,
        endpoint_id=endpoint.id,
        candidate_endpoint_ids=[endpoint.id],
        candidate_model_ids=[model.id],
        pricing_snapshot=snapshot,
        heartbeat_seq=0,
        stage_d_reason=NOT_STREAMING_SNAPSHOT_REASON,
    )
    # The reason is the row's alone: the answer says the request's own.
    reasons = ("not_streaming", "stage_d_disabled", "replayed")
    for reason in reasons:
        assert _gateway_stage_d_payload(leased_ns, reason_override=reason) == {
            "stage_d": {"eligible": False, "reason": reason},
        }

    settings = Settings(
        environment="test",
        stage_d_eligibility_enabled=True,
        stage_d_pilot_workspace_ids=workspace.id,
    )
    for reason in reasons:
        data = gateway._gateway_authorize_response(
            authorization=leased_ns,
            workspace_id=workspace.id,
            key_hash=key.hash,
            model=model,
            endpoint=endpoint,
            requested_model_id=model.id,
            model_usage_type=UsageType.CREDITS,
            limit_usage_type=UsageType.CREDITS,
            estimate=300,
            credit_reservation_id="res-1",
            byok_config=None,
            region="us-central1",
            settings=settings,
            broadcast_destinations=[],
            endpoint_candidates=[(model, endpoint)],
            idempotent_replay=reason == "replayed",
            custom_model=None,
            stage_d_reason_override=reason,
        )["data"]
        assert data["stage_d"] == {"eligible": False, "reason": reason}
        assert data["candidate_cost_reporting"] is False
        assert "candidate_prices" not in data
        assert "cap_micro" not in data

    # A replay of a stored leased_not_streaming row matches a plain not_streaming replay.
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/",
            "headers": [(b"x-tr-boot-auth", b"kid=boot-ns,sig=x")],
        }
    )
    body = GatewayAuthorizeRequest(
        api_key_hash=key.hash,
        idempotency_key="leased-ns-replay",
        model="anthropic/claude-haiku-4.5",
        estimated_input_tokens=100,
        max_output_tokens=100,
        stream=False,
        route_type="chat.completions",
    )
    first = gateway._authorize_gateway_sync(request, body, settings)["data"]
    plain_replay = gateway._authorize_gateway_sync(request, body, settings)["data"]
    stored = db.gateway_authorizations[first["authorization_id"]]
    stored_payload = json.loads(stored["payload"])
    stored_payload["stage_d_reason"] = NOT_STREAMING_SNAPSHOT_REASON
    stored_payload["pricing_snapshot"] = snapshot
    stored_payload["heartbeat_seq"] = 0
    stored["payload"] = json.dumps(stored_payload, sort_keys=True, separators=(",", ":"))
    stored["pricing_snapshot"] = snapshot
    stored["heartbeat_seq"] = 0

    ns_replay = gateway._authorize_gateway_sync(request, body, settings)["data"]
    # `timing` is what each call measured of itself.
    assert {**ns_replay, "timing": None} == {**plain_replay, "timing": None}
    assert ns_replay["stage_d"] == {"eligible": False, "reason": "replayed"}
    assert ns_replay["candidate_cost_reporting"] is False
    assert "candidate_prices" not in ns_replay
    assert "cap_micro" not in ns_replay


def test_billing_pricing_snapshot_takes_leased_messages_like_ok() -> None:
    assert MESSAGES_SNAPSHOT_REASON == "leased_messages"
    _model, endpoint = _credit_candidate()
    snapshot = canonical_pricing_snapshot(endpoint_pricing_document((endpoint,)))
    base = GatewayAuthorization(
        id="gwa-leased-msg",
        workspace_id="workspace",
        key_hash="key",
        model_id=endpoint.model_id,
        provider=endpoint.provider,
        usage_type=UsageType.CREDITS,
        estimated_microdollars=300,
        endpoint_id=endpoint.id,
        candidate_endpoint_ids=[endpoint.id],
        candidate_model_ids=[endpoint.model_id],
        pricing_snapshot=snapshot,
        stage_d_reason=MESSAGES_SNAPSHOT_REASON,
    )
    ok_doc = billing_pricing_snapshot(replace(base, stage_d_reason="ok"))
    msg_doc = billing_pricing_snapshot(base)
    assert ok_doc is not None and msg_doc == ok_doc
    for excluded in (
        {"pricing_snapshot": None},
        {"usage_type": UsageType.BYOK},
        {"app_markup_basis_points": 500},
        {"receipt_fee_basis_points": 1_200},
        {"custom_model_markup_basis_points": 100},
        {"custom_model_id": "custom-1"},
        {"user_provided_model_id": "user-1"},
        {"additional_cost_reservation_microdollars": 1},
        {"video_pricing_snapshot": snapshot},
        {"native_batch_eligible": True},
        {"stage_d_reason": "route"},
    ):
        assert billing_pricing_snapshot(replace(base, **excluded)) is None, excluded


def test_leased_messages_authorize_answer_and_replay_keep_stage_d_ineligible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, db = make_fake_store(request_record_write_mode="typed")
    workspace = Workspace(id="stage-d-leased-msg", name="Leased Msg", owner_user_id="user-1")
    store._write_entity("workspace", workspace.id, workspace)
    store._write_entity("credit", workspace.id, CreditAccount(workspace_id=workspace.id))
    db.typed.setdefault(CREDIT_BALANCE_TABLE, {})[(workspace.id, 0)] = {
        "workspace_id": workspace.id,
        "shard": 0,
        "total_credits": 1_000_000,
        "total_usage": 0,
        "reserved": 0,
        "source_updated_at": None,
        "updated_at": None,
    }
    _raw, key = store.api_keys.create(
        workspace_id=workspace.id,
        name="leased-msg",
        creator_user_id=workspace.owner_user_id,
        limit_microdollars=1_000_000,
    )
    configure_store(store)
    monkeypatch.setattr(gateway, "verify_boot_auth", lambda **_kwargs: True)

    model = MODELS["anthropic/claude-haiku-4.5"]
    endpoint = effective_endpoint(MODEL_ENDPOINTS["anthropic/claude-haiku-4.5@anthropic/prepaid"])
    snapshot = canonical_pricing_snapshot(endpoint_pricing_document((endpoint,)))
    leased_msg = GatewayAuthorization(
        id="gwa-leased-msg-answer",
        workspace_id=workspace.id,
        key_hash=key.hash,
        model_id=model.id,
        provider=endpoint.provider,
        usage_type=UsageType.CREDITS,
        estimated_microdollars=300,
        endpoint_id=endpoint.id,
        candidate_endpoint_ids=[endpoint.id],
        candidate_model_ids=[model.id],
        pricing_snapshot=snapshot,
        heartbeat_seq=0,
        stage_d_reason=MESSAGES_SNAPSHOT_REASON,
    )
    reasons = ("route", "not_streaming", "stage_d_disabled", "replayed")
    for reason in reasons:
        assert _gateway_stage_d_payload(leased_msg, reason_override=reason) == {
            "stage_d": {"eligible": False, "reason": reason},
        }

    settings = Settings(
        environment="test",
        stage_d_eligibility_enabled=True,
        stage_d_pilot_workspace_ids=workspace.id,
    )
    for reason in reasons:
        data = gateway._gateway_authorize_response(
            authorization=leased_msg,
            workspace_id=workspace.id,
            key_hash=key.hash,
            model=model,
            endpoint=endpoint,
            requested_model_id=model.id,
            model_usage_type=UsageType.CREDITS,
            limit_usage_type=UsageType.CREDITS,
            estimate=300,
            credit_reservation_id="res-1",
            byok_config=None,
            region="us-central1",
            settings=settings,
            broadcast_destinations=[],
            endpoint_candidates=[(model, endpoint)],
            idempotent_replay=reason == "replayed",
            custom_model=None,
            stage_d_reason_override=reason,
        )["data"]
        assert data["stage_d"] == {"eligible": False, "reason": reason}
        assert data["candidate_cost_reporting"] is False
        assert "candidate_prices" not in data
        assert "cap_micro" not in data

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/",
            "headers": [(b"x-tr-boot-auth", b"kid=boot-msg,sig=x")],
        }
    )
    body = GatewayAuthorizeRequest(
        api_key_hash=key.hash,
        idempotency_key="leased-msg-replay",
        model="anthropic/claude-haiku-4.5",
        estimated_input_tokens=100,
        max_output_tokens=100,
        stream=True,
        route_type="messages",
    )
    first = gateway._authorize_gateway_sync(request, body, settings)["data"]
    plain_replay = gateway._authorize_gateway_sync(request, body, settings)["data"]
    stored = db.gateway_authorizations[first["authorization_id"]]
    stored_payload = json.loads(stored["payload"])
    stored_payload["stage_d_reason"] = MESSAGES_SNAPSHOT_REASON
    stored_payload["pricing_snapshot"] = snapshot
    stored_payload["heartbeat_seq"] = 0
    stored["payload"] = json.dumps(stored_payload, sort_keys=True, separators=(",", ":"))
    stored["pricing_snapshot"] = snapshot
    stored["heartbeat_seq"] = 0

    msg_replay = gateway._authorize_gateway_sync(request, body, settings)["data"]
    assert {**msg_replay, "timing": None} == {**plain_replay, "timing": None}
    assert msg_replay["stage_d"] == {"eligible": False, "reason": "replayed"}
    assert msg_replay["candidate_cost_reporting"] is False
    assert "candidate_prices" not in msg_replay
    assert "cap_micro" not in msg_replay
