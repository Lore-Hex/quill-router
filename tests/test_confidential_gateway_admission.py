"""An unmeasured fallback cannot poison a Confidential gateway authorization."""

from dataclasses import replace
from datetime import UTC, datetime

from tests.fixture_routes import drop_routes, serve_on_fixture_route
from trusted_router.authorize_candidates import CandidateRequest, plan_route, resolve_candidates
from trusted_router.catalog_data import (
    PRIVACY_TIER_CONFIDENTIAL,
    PRIVACY_TIER_TRUSTED,
    ModelEndpoint,
)
from trusted_router.config import Settings
from trusted_router.gateway_confidential_routes import gateway_supports_floor

MODEL = "deepseek/deepseek-v4.1-flash-1017"
REGION = "europe-west4"


def _resolve(model, provider):
    req = CandidateRequest("chat.completions", model, {"model": model, "provider": provider}, REGION)
    plan = plan_route(req, Settings(environment="test"), region=REGION)
    return [e.id for _, e in resolve_candidates(plan, req, region=REGION, at=datetime.now(UTC)).candidates]


def test_unreviewed_sibling_does_not_poison_an_approved_primary(monkeypatch):
    drop_routes(monkeypatch, MODEL)
    good = serve_on_fixture_route(monkeypatch, MODEL, "tinfoil", author="deepseek", upstream_id="deepseek-v4-1-flash")
    bad = serve_on_fixture_route(monkeypatch, MODEL, "chutes", author="deepseek", upstream_id="deepseek-ai/DeepSeek-V4.1-Flash-1017-TEE")
    pool = _resolve("trustedrouter/confidential", {"usage": "credits"})
    assert good.id in pool and bad.id not in pool
    # Explicit named requests keep their existing authorization contract; the
    # measured gateway still performs its independent pre-dispatch check.
    assert _resolve(MODEL, {"only": ["chutes"], "min_privacy": "confidential"}) == [bad.id]
    assert _resolve(MODEL, {"only": ["chutes"], "min_privacy": "zdr"}) == [bad.id]


def test_route_identity_and_credential_mode_are_exact():
    managed = ModelEndpoint(id="fixture", model_id="openai/gpt-oss-120b", provider="privatemode",
                            upstream_id="gpt-oss-120b", usage_type="Credits")
    floor = {PRIVACY_TIER_CONFIDENTIAL}
    assert gateway_supports_floor(managed, floor)
    assert not gateway_supports_floor(replace(managed, upstream_id="changed"), floor)
    assert not gateway_supports_floor(replace(managed, usage_type="BYOK"), floor)
    assert gateway_supports_floor(replace(managed, provider="tinfoil", usage_type="BYOK"), floor)
    maple = replace(managed, provider="maple", model_id="amazon/ergo", upstream_id="ergo")
    assert gateway_supports_floor(maple, floor)
    assert not gateway_supports_floor(maple, {PRIVACY_TIER_TRUSTED})
    assert gateway_supports_floor(managed, {PRIVACY_TIER_TRUSTED})
