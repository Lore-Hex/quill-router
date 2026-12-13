"""Tests for the pure Pool offer eligibility rule (``token_auction/offerable.py``)."""

from __future__ import annotations

import dataclasses
import subprocess
import sys
from datetime import datetime, timedelta

import pytest

from trusted_router import catalog_data
from trusted_router.catalog_data import (
    PRIVACY_TIER_CONFIDENTIAL,
    TIER_MODEL_ORDERS,
    Model,
    ModelEndpoint,
)
from trusted_router.catalog_privacy import endpoint_meets_privacy_requirement
from trusted_router.catalog_registry import MODEL_ENDPOINTS, MODELS
from trusted_router.config import Settings
from trusted_router.gateway_confidential_routes import gateway_supports_floor
from trusted_router.provider_lifecycle import provider_model_retired
from trusted_router.routing import routing_pool_routes
from trusted_router.token_auction import is_open_grade, offerable, plain_grade
from trusted_router.token_auction.offerable import (
    OFFERABLE_GRADES,
    OfferablePair,
    is_offerable,
    offer_identity,
    offerable_for_provider,
    offerable_pairs,
)


def _model(
    model_id: str,
    *,
    name: str = "Synthetic Model",
    provider: str = "prov-a",
    supports_chat: bool = True,
    supports_rerank: bool = False,
    internal_only: bool = False,
    output_modalities: tuple[str, ...] = ("text",),
) -> Model:
    return Model(
        id=model_id,
        name=name,
        provider=provider,
        context_length=128_000,
        supports_chat=supports_chat,
        supports_rerank=supports_rerank,
        internal_only=internal_only,
        output_modalities=output_modalities,
    )


def _endpoint(
    endpoint_id: str,
    *,
    model_id: str,
    provider: str,
    usage_type: str = "Credits",
    upstream_id: str | None = "UPSTREAM-NAME-DIFFERENT",
    catalog_valid_until: datetime | None = None,
) -> ModelEndpoint:
    return ModelEndpoint(
        id=endpoint_id,
        model_id=model_id,
        provider=provider,
        usage_type=usage_type,
        upstream_id=upstream_id,
        catalog_valid_until=catalog_valid_until,
    )


def test_offerable_pair_is_frozen_and_grades_match_contract() -> None:
    assert OFFERABLE_GRADES == (
        "advanced",
        "professional",
        "efficient",
        "advanced-open",
        "professional-open",
        "efficient-open",
    )
    pair = OfferablePair(grade="advanced", provider="chutes", model="moonshotai/kimi-k3")
    assert dataclasses.is_dataclass(pair)
    with pytest.raises(dataclasses.FrozenInstanceError):
        pair.grade = "efficient"  # type: ignore[misc]


def test_offer_identity_uses_provider_slug_and_public_catalog_model_id_only() -> None:
    ep = _endpoint(
        "z-ai/glm-5.3@tinfoil/prepaid",
        model_id="z-ai/glm-5.3",
        provider="tinfoil",
        upstream_id="glm-5-3-tee-internal",
    )
    assert offer_identity(ep) == ("tinfoil", "z-ai/glm-5.3")


def test_token_auction_init_does_not_import_offerable() -> None:
    code = (
        "import sys, trusted_router.token_auction; "
        "assert 'trusted_router.token_auction.offerable' not in sys.modules"
    )
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_offerable_pairs_enforces_every_clause_and_order_on_synthetic_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    synthetic_tier_orders = {
        "trustedrouter/frontier": ("lab/frontier-only",),
        "trustedrouter/advanced": (
            "lab/missing-from-models",
            "lab/no-chat",
            "lab/rerank",
            "lab/internal",
            "lab/no-text",
            "lab/adv-two-providers",
            "lab/adv-two-providers",  # duplicate alias entry must deduplicate
            "lab/adv-second",
        ),
        "trustedrouter/professional": (
            "lab/byok-only",
            "lab/expired",
            "lab/retired",
            "lab/fails-privacy",
            "lab/fails-gateway",
            "lab/pro-ok",
        ),
        # "trustedrouter/efficient" deliberately omitted: grade with no list contributes nothing.
    }
    synthetic_models = {
        "lab/frontier-only": _model("lab/frontier-only"),
        "lab/not-in-any-grade": _model("lab/not-in-any-grade"),
        "lab/no-chat": _model("lab/no-chat", supports_chat=False),
        "lab/rerank": _model("lab/rerank", supports_rerank=True),
        "lab/internal": _model("lab/internal", internal_only=True),
        "lab/no-text": _model("lab/no-text", output_modalities=("audio",)),
        "lab/adv-two-providers": _model("lab/adv-two-providers"),
        "lab/adv-second": _model("lab/adv-second"),
        "lab/byok-only": _model("lab/byok-only"),
        "lab/expired": _model("lab/expired"),
        "lab/retired": _model("lab/retired"),
        "lab/fails-privacy": _model("lab/fails-privacy"),
        "lab/fails-gateway": _model("lab/fails-gateway"),
        "lab/pro-ok": _model("lab/pro-ok"),
    }
    expired_at = catalog_data._utc_now() - timedelta(seconds=1)
    # Insert zebra before alpha to verify ascending provider sort.
    synthetic_endpoints = {
        "frontier": _endpoint("frontier", model_id="lab/frontier-only", provider="alpha"),
        "unlisted": _endpoint("unlisted", model_id="lab/not-in-any-grade", provider="alpha"),
        "missing-model": _endpoint("missing-model", model_id="lab/missing-from-models", provider="alpha"),
        "no-chat": _endpoint("no-chat", model_id="lab/no-chat", provider="alpha"),
        "rerank": _endpoint("rerank", model_id="lab/rerank", provider="alpha"),
        "internal": _endpoint("internal", model_id="lab/internal", provider="alpha"),
        "no-text": _endpoint("no-text", model_id="lab/no-text", provider="alpha"),
        "adv-zebra": _endpoint("adv-zebra", model_id="lab/adv-two-providers", provider="zebra"),
        "adv-alpha-1": _endpoint("adv-alpha-1", model_id="lab/adv-two-providers", provider="alpha"),
        "adv-alpha-dup": _endpoint("adv-alpha-dup", model_id="lab/adv-two-providers", provider="alpha"),
        "adv-second": _endpoint("adv-second", model_id="lab/adv-second", provider="beta"),
        "byok": _endpoint("byok", model_id="lab/byok-only", provider="alpha", usage_type="BYOK"),
        "expired": _endpoint(
            "expired",
            model_id="lab/expired",
            provider="alpha",
            catalog_valid_until=expired_at,
        ),
        "retired": _endpoint("retired", model_id="lab/retired", provider="alpha"),
        "fails-privacy": _endpoint("fails-privacy", model_id="lab/fails-privacy", provider="alpha"),
        "fails-gateway": _endpoint("fails-gateway", model_id="lab/fails-gateway", provider="alpha"),
        "pro-ok": _endpoint("pro-ok", model_id="lab/pro-ok", provider="alpha"),
    }

    def fake_privacy(ep: ModelEndpoint, requirement: int) -> bool:
        assert requirement == PRIVACY_TIER_CONFIDENTIAL
        return ep.model_id != "lab/fails-privacy"

    def fake_gateway(ep: ModelEndpoint, requirements: tuple[int, ...]) -> bool:
        assert requirements == (PRIVACY_TIER_CONFIDENTIAL,)
        return ep.model_id != "lab/fails-gateway"

    def fake_retired(provider: str, model_id: str, upstream_id: str | None = None) -> bool:
        _ = (provider, upstream_id)
        return model_id == "lab/retired"

    monkeypatch.setattr(offerable, "TIER_MODEL_ORDERS", synthetic_tier_orders)
    monkeypatch.setattr(offerable, "MODELS", synthetic_models)
    monkeypatch.setattr(offerable, "MODEL_ENDPOINTS", synthetic_endpoints)
    monkeypatch.setattr(offerable, "endpoint_meets_privacy_requirement", fake_privacy)
    monkeypatch.setattr(offerable, "gateway_supports_floor", fake_gateway)
    monkeypatch.setattr(offerable, "provider_model_retired", fake_retired)

    assert offerable_pairs() == (
        OfferablePair("advanced", "alpha", "lab/adv-two-providers"),
        OfferablePair("advanced", "zebra", "lab/adv-two-providers"),
        OfferablePair("advanced", "beta", "lab/adv-second"),
        OfferablePair("professional", "alpha", "lab/pro-ok"),
        OfferablePair("advanced-open", "alpha", "lab/adv-two-providers"),
        OfferablePair("advanced-open", "zebra", "lab/adv-two-providers"),
        OfferablePair("advanced-open", "beta", "lab/adv-second"),
        OfferablePair("professional-open", "alpha", "lab/fails-privacy"),
        OfferablePair("professional-open", "alpha", "lab/fails-gateway"),
        OfferablePair("professional-open", "alpha", "lab/pro-ok"),
    )
    assert offerable_for_provider("alpha") == (
        OfferablePair("advanced", "alpha", "lab/adv-two-providers"),
        OfferablePair("professional", "alpha", "lab/pro-ok"),
        OfferablePair("advanced-open", "alpha", "lab/adv-two-providers"),
        OfferablePair("professional-open", "alpha", "lab/fails-privacy"),
        OfferablePair("professional-open", "alpha", "lab/fails-gateway"),
        OfferablePair("professional-open", "alpha", "lab/pro-ok"),
    )
    assert offerable_for_provider("ALPHA") == ()
    assert offerable_for_provider("unknown") == ()

    assert is_offerable("advanced", "alpha", "lab/adv-two-providers") is True
    assert is_offerable("advanced-open", "alpha", "lab/adv-two-providers") is True
    assert is_offerable("advanced", "ALPHA", "lab/adv-two-providers") is False
    assert is_offerable("advanced", "alpha", "lab/ADV-two-providers") is False
    assert is_offerable("professional", "alpha", "lab/adv-two-providers") is False
    assert is_offerable("professional", "alpha", "lab/fails-privacy") is False
    assert is_offerable("professional-open", "alpha", "lab/fails-privacy") is True
    assert is_offerable("professional", "alpha", "lab/fails-gateway") is False
    assert is_offerable("professional-open", "alpha", "lab/fails-gateway") is True
    assert is_offerable("professional", "alpha", "lab/byok-only") is False
    assert is_offerable("professional-open", "alpha", "lab/byok-only") is False
    assert is_offerable("professional", "alpha", "lab/expired") is False
    assert is_offerable("professional-open", "alpha", "lab/expired") is False
    assert is_offerable("professional", "alpha", "lab/retired") is False
    assert is_offerable("professional-open", "alpha", "lab/retired") is False
    assert is_offerable("frontier", "alpha", "lab/frontier-only") is False


def test_is_offerable_and_offerable_for_provider_read_offerable_pairs_at_call_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    custom = (OfferablePair("efficient", "demo", "org/model-1"),)
    monkeypatch.setattr(offerable, "offerable_pairs", lambda: custom)

    assert offerable_for_provider("demo") == custom
    assert offerable_for_provider("chutes") == ()
    assert is_offerable("efficient", "demo", "org/model-1") is True
    assert is_offerable("advanced", "chutes", "moonshotai/kimi-k3") is False


def test_real_catalog_offerable_pairs_pin() -> None:
    expected_plain = (
        OfferablePair("advanced", "chutes", "moonshotai/kimi-k3"),
        OfferablePair("professional", "confidential-ai", "deepseek/deepseek-v4.1-flash-1017"),
        OfferablePair("professional", "tinfoil", "deepseek/deepseek-v4.1-flash-1017"),
        OfferablePair("professional", "privatemode", "z-ai/glm-5.3-flash"),
        OfferablePair("professional", "chutes", "z-ai/glm-5.2"),
    )
    actual = offerable_pairs()
    plain_actual = tuple(pair for pair in actual if not is_open_grade(pair.grade))
    open_actual = tuple(pair for pair in actual if is_open_grade(pair.grade))

    assert plain_actual == expected_plain, (
        "Plain Pool offerable pairs changed. Changing TIER_MODEL_ORDERS, confidential "
        "catalog routes, or gateway_confidential_routes changes what plain Pool grades "
        "deliver and fall back to, and must move together with the gateway's "
        f"compiled confidential route list.\nExpected: {expected_plain}\nActual:   {plain_actual}"
    )
    # Plain pairs all come before open pairs.
    assert actual == plain_actual + open_actual

    # A compiled confidential route is not sufficient if the host stopped serving it.
    for grade in ("efficient", "efficient-open"):
        assert not is_offerable(grade, "chutes", "deepseek/deepseek-v4-flash-0731")

    # Every plain pair is also offerable in its matching open grade.
    open_set = set(open_actual)
    for pair in plain_actual:
        assert OfferablePair(f"{pair.grade}-open", pair.provider, pair.model) in open_set

    # Known non-confidential Credits endpoints on grade lists: open only, never plain.
    for grade, provider, model in (
        ("advanced", "deepinfra", "moonshotai/kimi-k3"),
        ("professional", "deepinfra", "deepseek/deepseek-v4.1-flash-1017"),
        ("efficient", "openai", "openai/gpt-6-luna"),
    ):
        assert is_offerable(grade, provider, model) is False
        assert is_offerable(f"{grade}-open", provider, model) is True

    # Real BYOK-only endpoints on grade lists are in neither plain nor open grades.
    for grade, provider, model in (
        ("professional", "gmi", "z-ai/glm-5.3-flash"),
        ("efficient", "gmi", "deepseek/deepseek-v4-flash-0731"),
    ):
        assert any(
            ep.provider == provider and ep.model_id == model and ep.usage_type == "BYOK"
            for ep in MODEL_ENDPOINTS.values()
        )
        assert not any(
            ep.provider == provider and ep.model_id == model and ep.usage_type == "Credits"
            for ep in MODEL_ENDPOINTS.values()
        )
        assert is_offerable(grade, provider, model) is False
        assert is_offerable(f"{grade}-open", provider, model) is False


def test_real_catalog_offerable_biconditional_invariant() -> None:
    pairs = offerable_pairs()
    assert len(pairs) == len(set(pairs))

    # Every returned pair must correspond to a qualifying Credits chat-text endpoint.
    for pair in pairs:
        assert pair.grade in OFFERABLE_GRADES
        base_grade = plain_grade(pair.grade)
        assert pair.model in TIER_MODEL_ORDERS.get(f"trustedrouter/{base_grade}", ())
        model = MODELS.get(pair.model)
        assert model is not None
        assert model.supports_chat is True
        assert model.supports_rerank is False
        assert model.internal_only is False
        assert "text" in model.output_modalities
        if is_open_grade(pair.grade):
            matching = [
                ep
                for ep in MODEL_ENDPOINTS.values()
                if offer_identity(ep) == (pair.provider, pair.model)
                and ep.usage_type == "Credits"
                and ep.catalog_is_current()
                and not provider_model_retired(ep.provider, ep.model_id, ep.upstream_id)
            ]
            assert matching, f"no qualifying current Credits route for {pair}"
        else:
            matching = [
                ep
                for ep in MODEL_ENDPOINTS.values()
                if offer_identity(ep) == (pair.provider, pair.model)
                and ep.usage_type == "Credits"
                and ep.catalog_is_current()
                and not provider_model_retired(ep.provider, ep.model_id, ep.upstream_id)
                and endpoint_meets_privacy_requirement(ep, PRIVACY_TIER_CONFIDENTIAL)
                and gateway_supports_floor(ep, (PRIVACY_TIER_CONFIDENTIAL,))
            ]
            assert matching, f"no qualifying confidential Credits route for {pair}"

    # Every qualifying (grade, provider, model) in the live catalog must be offerable,
    # and every non-qualifying one must not be.
    qualifying: set[tuple[str, str, str]] = set()
    for grade in OFFERABLE_GRADES:
        open_grade = is_open_grade(grade)
        alias_models = set(TIER_MODEL_ORDERS.get(f"trustedrouter/{plain_grade(grade)}", ()))
        for ep in MODEL_ENDPOINTS.values():
            if ep.model_id not in alias_models:
                continue
            model = MODELS.get(ep.model_id)
            if (
                model is None
                or not model.supports_chat
                or model.supports_rerank
                or model.internal_only
                or "text" not in model.output_modalities
            ):
                continue
            if (
                ep.usage_type != "Credits"
                or not ep.catalog_is_current()
                or provider_model_retired(ep.provider, ep.model_id, ep.upstream_id)
            ):
                continue
            if open_grade or (
                endpoint_meets_privacy_requirement(ep, PRIVACY_TIER_CONFIDENTIAL)
                and gateway_supports_floor(ep, (PRIVACY_TIER_CONFIDENTIAL,))
            ):
                qualifying.add((grade, *offer_identity(ep)))

    assert {(p.grade, p.provider, p.model) for p in pairs} == qualifying
    for grade in OFFERABLE_GRADES:
        for ep in MODEL_ENDPOINTS.values():
            triple = (grade, *offer_identity(ep))
            assert is_offerable(*triple) is (triple in qualifying)

    # Open grades must agree exactly with ordinary routing's tier pool routes.
    settings = Settings(_env_file=None, environment="test", storage_backend="memory")
    for base in ("advanced", "professional", "efficient"):
        routed = {
            offer_identity(ep)
            for _model, ep in routing_pool_routes(f"trustedrouter/{base}", settings)
        }
        open_pairs = {
            (pair.provider, pair.model) for pair in pairs if pair.grade == f"{base}-open"
        }
        assert open_pairs == routed, base
