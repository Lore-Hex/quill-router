"""Cache accounting for Claude resold by amazon-bedrock and google-vertex.

The enclave relays Anthropic-native usage, whose input count EXCLUDES the
cached tokens, for exactly two resold paths (enclave-go/internal/llm/multi.go):
amazon-bedrock when the upstream model id is under ``us.anthropic.`` and
google-vertex when the direct model id is under ``claude-``. The settle body
carries no convention field, and the router's rule once read the provider
slug alone, so for those endpoints the real path computed
``uncached = max(input - cached, 0)`` and recorded ``total = input``: an
under-bill of the uncached input and an understated prompt total whenever
caching was used.

The rule every site reads now (provider_contracts.provider_input_excludes_cache)
is keyed on the provider slug and the router model id, the two fields the
settle path, the outbox repair path, the async settle boundary, the frozen
billing snapshot and the fast path edge's settle all have:

    anthropic, or (amazon-bedrock or google-vertex) serving an anthropic/ model.

These tests tie the rule to the enclave's dispatch conditions over the whole
catalog, and hold the real settle path to the corrected amounts.

A heartbeat is the exception: the enclave has added the cached tokens to its
input count before it sends it, for every provider. Stage D's delivered-usage
billing (the heartbeat's running charge and cap check, the reaper's snapshot
booking and its generation) once read the rule above too and counted a Claude
stream's cached tokens twice; the last part of this file holds it to one count.
"""
# ruff: noqa: F811, F401 - env is the shared fixture of tests/test_async_settle_handler.py
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.fakes.spanner import FakeSpannerDatabase, _ParamTypes
from tests.fixture_routes import drop_routes, serve_on_fixture_route
from tests.provider_holds import manifest_rows, row_taken_down_by_refresh
from tests.test_async_settle_handler import env, prepare
from tests.test_async_settle_proof import catalog, legacy_body
from tests.test_billing_snapshot import CASES
from tests.test_settle_outbox_drain import _client
from trusted_router import billing_snapshot as billing
from trusted_router import refreshed_data
from trusted_router.catalog import endpoint_for_id
from trusted_router.catalog_data import ModelEndpoint, PriceTier
from trusted_router.catalog_registry import MODEL_ENDPOINTS
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.provider_contracts import (
    BEDROCK_RUNTIME_PROFILES,
    CACHE_EXCLUSIVE_INPUT_PROVIDERS,
    CACHE_EXCLUSIVE_INPUT_PUBLISHER_PREFIX,
    CACHE_EXCLUSIVE_INPUT_RESELLERS,
    provider_input_excludes_cache,
)
from trusted_router.routes.internal import gateway
from trusted_router.services.settle_outbox_apply import normalized_prompt_accounting
from trusted_router.stage_d import (
    canonical_pricing_snapshot,
    endpoint_pricing_document,
    parse_pricing_snapshot,
)
from trusted_router.storage import STORE
from trusted_router.storage_gcp_authorize import (
    reap_expired_reservations_result,
    snapshot_generation,
)
from trusted_router.storage_gcp_counter_dml import insert_reservation
from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE, KEY_LIMIT_TABLE
from trusted_router.storage_gcp_request_records import (
    insert_gateway_authorization,
    read_gateway_authorization,
)
from trusted_router.storage_gcp_stage_d import (
    HeartbeatResult,
    delivered_usage_charge_microdollars,
    heartbeat_gateway_atomic,
    normalized_delivered_prompt,
)
from trusted_router.storage_models import GatewayAuthorization
from trusted_router.types import UsageType

BEDROCK_CLAUDE = "anthropic/claude-sonnet-5"
VERTEX_CLAUDE = "anthropic/claude-sonnet-4.6"
BEDROCK_OTHER = "openai/gpt-oss-120b"
DIRECT_CLAUDE = "anthropic/claude-haiku-4.5"


def _claude_wire_name(name: str | None) -> bool:
    """azure.go's azureUsesAnthropicWire over one name: folded, trimmed, the
    segment after the last slash under claude-."""
    folded = (name or "").strip().lower()
    return folded.rsplit("/", 1)[-1].startswith("claude-")


def _enclave_relays_anthropic_native_usage(provider: str, upstream_id: str | None, model_id: str) -> bool:
    """The enclave's dispatch conditions for an Anthropic-native relay, as
    enclave-go/internal/llm reads them: the anthropic provider itself; the
    Bedrock runtime for an upstream id under us.anthropic. (multi.go); the
    public Vertex provider's Claude path for a direct model id under claude-
    (multi.go); Azure Foundry's Anthropic client for an upstream or requested
    model id whose last segment is under claude- (azure.go,
    azureUsesAnthropicWire); the legacy "vertex" slug's gcpClient
    (multi.go); and zero-g for an upstream id under claude- or a model id
    under anthropic/ (zero_g.go, zeroGUsesAnthropicFormat). The shared rule
    covers the first three and the approved 5.6 Azure pair; the catalog has no
    "vertex" provider and no zero-g Claude endpoint today (zero-g serves
    z-ai/ and its own models), so the equivalence below holds, and the day
    such an endpoint appears this test fails and the rule must grow on both
    sides (router and enclave) before it ships."""
    upstream = upstream_id or ""
    folded_upstream = upstream.strip().lower()
    return (
        provider == "anthropic"
        or (provider == "amazon-bedrock" and upstream.startswith("us.anthropic."))
        or (provider == "google-vertex" and upstream.startswith("claude-"))
        or (provider == "azure" and (_claude_wire_name(upstream_id) or _claude_wire_name(model_id)))
        or provider == "vertex"
        # enclave-go/internal/llm/zero_g.go, zeroGUsesAnthropicFormat
        or (provider == "zero-g" and (folded_upstream.startswith("claude-") or model_id.lower().startswith("anthropic/")))
    )


_BEDROCK_MANIFEST = refreshed_data.PROVIDER_MODELS / "amazon-bedrock.json"


def _bedrock_manifest_rows() -> list[dict[str, Any]]:
    rows = json.loads(_BEDROCK_MANIFEST.read_text(encoding="utf-8"))["models"]
    return [row for row in rows if isinstance(row, dict)]


def _bedrock_runtime_table_disagreements(
    endpoints: Any, manifest_rows: list[dict[str, Any]],
) -> list[str]:
    """BEDROCK_RUNTIME_PROFILES against the Bedrock manifest and the catalog.

    The manifest keeps every reviewed Runtime row, routable or withheld, so
    its anthropic/ rows under us.anthropic. equal the table exactly. The
    hourly refresh probes each profile once and withholds a route whose
    canary fails (provider-canary-failed) until a later refresh passes it, so
    the catalog's amazon-bedrock Claude endpoints equal exactly the profiles
    whose manifest row is routable: never a profile the table lacks, never a
    different upstream id, never a withheld route."""
    problems: list[str] = []
    reviewed = {row["id"]: row for row in manifest_rows
                if str(row.get("id", "")).startswith("anthropic/")
                and str(row.get("upstream_id", "")).startswith("us.anthropic.")}
    manifest_table = {model: row["upstream_id"] for model, row in reviewed.items()}
    if manifest_table != BEDROCK_RUNTIME_PROFILES:
        problems.append(f"manifest Runtime rows {manifest_table} != table {BEDROCK_RUNTIME_PROFILES}")
    available = {model: profile for model, profile in BEDROCK_RUNTIME_PROFILES.items()
                 if reviewed.get(model, {}).get("routable") is not False}
    published = {e.model_id: e.upstream_id for e in endpoints
                 if e.provider == "amazon-bedrock" and provider_input_excludes_cache(e.provider, e.model_id)}
    if published != available:
        problems.append(f"catalog Bedrock Claude {published} != canary-available profiles {available}")
    for model, profile in BEDROCK_RUNTIME_PROFILES.items():
        if not (provider_input_excludes_cache("amazon-bedrock", model)
                and _enclave_relays_anthropic_native_usage("amazon-bedrock", profile, model)):
            problems.append(f"rule and dispatch disagree on table entry {model} -> {profile}")
    return problems


def test_bedrock_runtime_table_check_follows_the_hourly_canary() -> None:
    """A failed canary withholds one profile's route: the table still holds,
    and still fails on a real mismatch (wrong profile, route the table lacks,
    a withheld route that is published, a reviewed row dropped)."""
    endpoint = SimpleNamespace
    rows = [{"id": model, "upstream_id": profile, "routable": True}
            for model, profile in BEDROCK_RUNTIME_PROFILES.items()]
    every = [endpoint(provider="amazon-bedrock", model_id=model, upstream_id=profile)
             for model, profile in BEDROCK_RUNTIME_PROFILES.items()]
    assert not _bedrock_runtime_table_disagreements(every, rows)

    withheld_model = next(iter(BEDROCK_RUNTIME_PROFILES))
    withheld_rows = [dict(row, routable=False, routable_reason="provider-canary-failed")
                     if row["id"] == withheld_model else row for row in rows]
    rest = [e for e in every if e.model_id != withheld_model]
    assert not _bedrock_runtime_table_disagreements(rest, withheld_rows)
    # The withheld route must not be published.
    assert _bedrock_runtime_table_disagreements(every, withheld_rows)
    # A routable row missing from the catalog is a real disagreement.
    assert _bedrock_runtime_table_disagreements(rest, rows)
    # A published profile that differs from the table.
    wrong = [endpoint(provider=e.provider, model_id=e.model_id, upstream_id=e.upstream_id + "-v2")
             if e.model_id == withheld_model else e for e in every]
    assert _bedrock_runtime_table_disagreements(wrong, rows)
    # A Bedrock Claude route the table lacks.
    extra = [*every, endpoint(provider="amazon-bedrock", model_id="anthropic/claude-new",
                              upstream_id="us.anthropic.claude-new")]
    assert _bedrock_runtime_table_disagreements(extra, rows)
    # A reviewed row the manifest dropped, even with the route withheld.
    assert _bedrock_runtime_table_disagreements(rest, [r for r in rows if r["id"] != withheld_model])


@pytest.mark.live_catalog
def test_no_route_bills_cached_input_by_the_wrong_rule() -> None:
    """The rule and the enclave's dispatch agree on every endpoint. Where they
    do not, cached input is billed twice, or not at all."""
    assert {
        endpoint.id: endpoint.upstream_id for endpoint in MODEL_ENDPOINTS.values()
        if provider_input_excludes_cache(endpoint.provider, endpoint.model_id)
        != _enclave_relays_anthropic_native_usage(endpoint.provider, endpoint.upstream_id, endpoint.model_id)
    } == {}


def test_the_rule_is_the_enclaves_dispatch_over_the_whole_catalog() -> None:
    """For every endpoint of the catalog, every usage type included, the
    rule over (provider, model_id) answers exactly as the enclave's dispatch
    over (provider, upstream id) does. A future endpoint that breaks the
    equivalence (a Bedrock Claude id outside us.anthropic., a Vertex
    anthropic/ model outside claude-, a third reseller relaying native
    usage) fails here, naming it."""
    by_kind = {"anthropic": 0, "amazon-bedrock": 0, "google-vertex": 0, "azure": 0, "other_anthropic_publisher": 0}
    for endpoint in MODEL_ENDPOINTS.values():
        rule = provider_input_excludes_cache(endpoint.provider, endpoint.model_id)
        if rule:
            by_kind[endpoint.provider] += 1
        elif endpoint.model_id.startswith(CACHE_EXCLUSIVE_INPUT_PUBLISHER_PREFIX):
            by_kind["other_anthropic_publisher"] += 1
    test_no_route_bills_cached_input_by_the_wrong_rule()
    # The router's own table of Bedrock runtime profiles (the us.anthropic.
    # ids the Bedrock runtime serves) is exactly the provider's reviewed
    # Claude rows, and the catalog publishes exactly the ones whose hourly
    # canary passed, so the rule and that table agree too.
    assert not _bedrock_runtime_table_disagreements(MODEL_ENDPOINTS.values(), _bedrock_manifest_rows())
    # The equivalence is over a catalog that reaches every branch of it. A
    # provider's Claude routes may all be down this hour (the hourly refresh
    # delisted, held or quarantined their rows); then its branch is reached
    # through those committed rows instead, as the routes they were.
    for provider in ("anthropic", "amazon-bedrock", "google-vertex"):
        if by_kind[provider]:
            continue
        rows = [row for row in manifest_rows(provider)
                if row["id"].startswith(CACHE_EXCLUSIVE_INPUT_PUBLISHER_PREFIX) and row_taken_down_by_refresh(row)]
        assert rows, (provider, by_kind)
        for row in rows:
            assert provider_input_excludes_cache(provider, row["id"])
            assert _enclave_relays_anthropic_native_usage(provider, row.get("upstream_id"), row["id"])
        by_kind[provider] = len(rows)
    assert by_kind["anthropic"] >= 1 and by_kind["amazon-bedrock"] >= 1 and by_kind["google-vertex"] >= 1, by_kind
    # Claude routes only through Anthropic and its authorized clouds
    # (closed_weight_routes), so no other provider serves an anthropic/ model.
    # Were one admitted, it would relay OpenAI-style counts and stay inclusive.
    assert by_kind["other_anthropic_publisher"] == 0, by_kind
    # Only the two exact Foundry deployments use the native wire on Azure.
    assert not any(e.provider == "vertex" for e in MODEL_ENDPOINTS.values())
    for e in MODEL_ENDPOINTS.values():
        if e.provider == "azure" and (_claude_wire_name(e.upstream_id) or _claude_wire_name(e.model_id)):
            assert (e.model_id, e.upstream_id) in {
                ("anthropic/claude-opus-5.6", "claude-opus-5-6"),
                ("anthropic/claude-sonnet-5.6", "claude-sonnet-5-6"),
            }
    assert not any(e.provider == "zero-g" and ((e.upstream_id or "").strip().lower().startswith("claude-")
                                               or e.model_id.lower().startswith("anthropic/"))
                   for e in MODEL_ENDPOINTS.values())


def test_the_dispatch_stand_in_reads_the_enclaves_conditions() -> None:
    """The stand-in's own branches, each reached, so a disagreement above
    names the right side."""
    relays = _enclave_relays_anthropic_native_usage
    assert relays("anthropic", None, "anthropic/claude-x")
    assert relays("anthropic", "claude-x", "openai/x")
    assert relays("amazon-bedrock", "us.anthropic.claude-sonnet-5", "anthropic/claude-sonnet-5")
    assert not relays("amazon-bedrock", "anthropic.claude-sonnet-5", "anthropic/claude-sonnet-5")
    assert not relays("amazon-bedrock", "openai.gpt-oss-120b", "openai/gpt-oss-120b")
    assert relays("google-vertex", "claude-sonnet-4-6", "anthropic/claude-sonnet-4.6")
    assert not relays("google-vertex", "gemini-2.5-pro", "google/gemini-2.5-pro")
    assert relays("azure", "claude-opus-5", "anthropic/claude-opus-5")
    assert relays("azure", None, "anthropic/claude-opus-5")
    assert relays("azure", " Anthropic/Claude-Opus-5 ", "x")
    assert not relays("azure", "gpt-5-4-mini", "openai/gpt-5.4-mini")
    assert relays("vertex", "gemini-2.5-pro", "google/gemini-2.5-pro")
    assert relays("zero-g", "claude-opus-5", "anthropic/claude-opus-5")
    assert relays("zero-g", " Claude-Opus-5 ", "zero-g/alias")
    assert relays("zero-g", "opus-5", "Anthropic/claude-opus-5")
    assert not relays("zero-g", "glm-5.3", "z-ai/glm-5.3")
    assert not relays("zero-g", "0gm-1.0-35b-a3b", "zero-g/0gm-1.0-35b-a3b")
    assert not relays("deepinfra", "anthropic/claude-opus-5", "anthropic/claude-opus-5")
    assert not relays("together", None, "anthropic/claude-x")


def test_the_rule_over_its_two_keys() -> None:
    assert CACHE_EXCLUSIVE_INPUT_PROVIDERS == {"anthropic"}
    assert CACHE_EXCLUSIVE_INPUT_RESELLERS == {"amazon-bedrock", "google-vertex"}
    assert CACHE_EXCLUSIVE_INPUT_PUBLISHER_PREFIX == "anthropic/"
    for provider in CACHE_EXCLUSIVE_INPUT_RESELLERS:
        assert provider_input_excludes_cache(provider, "anthropic/claude-x") is True
        assert provider_input_excludes_cache(provider, "openai/gpt-oss-x") is False
        assert provider_input_excludes_cache(provider, "anthropic") is False
        # The slug alone answers the slug's: inclusive.
        assert provider_input_excludes_cache(provider) is False
        assert provider_input_excludes_cache(provider, None) is False
    assert provider_input_excludes_cache("anthropic") is True
    assert provider_input_excludes_cache("anthropic", "anthropic/claude-x") is True
    assert provider_input_excludes_cache("anthropic", "openai/model") is True
    for provider in ("together", "deepinfra", "azure", "openai", "", "not a slug"):
        assert provider_input_excludes_cache(provider, "anthropic/claude-x") is False
        assert provider_input_excludes_cache(provider) is False


def _settle_body(input_tokens: int, cache_read: int, cache_creation: int = 0) -> SimpleNamespace:
    return SimpleNamespace(input_count=input_tokens, cache_read_count=cache_read, cache_creation_count=cache_creation)


def test_normalized_prompt_accounting_reads_the_model_id() -> None:
    """input 4 beside 8 cached tokens: the exclusive convention bills 4
    uncached and records a 12-token prompt; the inclusive one (and the
    slug-only call, which keeps the old answer for callers that know the
    slug alone) clamps to 0 uncached and records 4."""
    body = _settle_body(4, 8)
    for provider in ("amazon-bedrock", "google-vertex"):
        assert normalized_prompt_accounting(provider, body, model_id="anthropic/claude-x") == (4, 12, 8, 0)
        assert normalized_prompt_accounting(provider, body, model_id="openai/gpt-oss-x") == (0, 4, 4, 0)
        assert normalized_prompt_accounting(provider, body) == (0, 4, 4, 0)
    assert normalized_prompt_accounting("anthropic", body, model_id="anthropic/claude-x") == (4, 12, 8, 0)
    assert normalized_prompt_accounting("anthropic", body) == (4, 12, 8, 0)
    assert normalized_prompt_accounting("together", body, model_id="anthropic/claude-x") == (0, 4, 4, 0)
    # A cache write counts the same way.
    assert normalized_prompt_accounting("amazon-bedrock", _settle_body(4, 8, 2), model_id="anthropic/claude-x") == (
        4, 14, 8, 2)
    # Without cached tokens the conventions agree.
    assert normalized_prompt_accounting("amazon-bedrock", _settle_body(4, 0), model_id="anthropic/claude-x") == (
        4, 4, 0, 0)


def _route(model_id: str, provider: str, tier: PriceTier):
    return ModelEndpoint(
        id=f"{model_id}@{provider}/prepaid", model_id=model_id, provider=provider, usage_type="Credits",
        prompt_price_microdollars_per_million_tokens=tier.prompt_price_microdollars_per_million_tokens,
        completion_price_microdollars_per_million_tokens=tier.completion_price_microdollars_per_million_tokens,
        price_tiers=(tier,), published_price_tiers=(tier,),
    )


def test_the_frozen_snapshot_reads_the_same_rule() -> None:
    """A candidate's prompt convention is the rule's over its provider and
    model id, so the frozen evaluation and the real path normalize the same
    usage the same way."""
    tier = PriceTier(None, 1_000_000, 2_000_000, 250_000)
    for provider, model_id, convention in (
        ("amazon-bedrock", "anthropic/claude-x", "excludes_cache"),
        ("google-vertex", "anthropic/claude-x", "excludes_cache"),
        ("amazon-bedrock", "openai/gpt-oss-x", "includes_cache"),
        ("anthropic", "anthropic/claude-x", "excludes_cache"),
        ("together", "anthropic/claude-x", "includes_cache"),
    ):
        route = _route(model_id, provider, tier)
        snapshot = billing.build_snapshot([route], billing.Eligibility())
        assert snapshot.candidates[0].prompt_convention == convention, (provider, model_id)
        raw = billing.RawUsage(input_tokens=4, output_tokens=0, cache_read_tokens=8, cache_creation_tokens=0)
        uncached, total, _read, _creation = normalized_prompt_accounting(
            provider, _settle_body(4, 8), model_id=model_id)
        if convention == "excludes_cache":
            result = billing.evaluate(snapshot, route.id, raw, billing.Eligibility())
            assert (result.usage.uncached_input_tokens, result.usage.total_prompt_tokens) == (4, 12) == (uncached, total)
            assert result.charge_micro == 4 + 2  # 4 at 1.00, 8 at 0.25
        else:
            # An inclusive count of 4 with 8 cached is malformed for the frozen
            # evaluation, which refuses rather than clamps (the enclave then
            # falls back to the synchronous settle, which clamps to 0 and 4).
            with pytest.raises(ValueError, match="malformed_usage"):
                billing.evaluate(snapshot, route.id, raw, billing.Eligibility())
            assert (uncached, total) == (0, 4)


def test_an_inclusive_count_below_its_cached_subset_is_refused_by_the_snapshot() -> None:
    tier = PriceTier(None, 1_000_000, 2_000_000, 250_000)
    route = _route("openai/gpt-oss-x", "amazon-bedrock", tier)
    snapshot = billing.build_snapshot([route], billing.Eligibility())
    with pytest.raises(ValueError, match="malformed_usage"):
        billing.evaluate(snapshot, route.id, billing.RawUsage(
            input_tokens=4, output_tokens=0, cache_read_tokens=8, cache_creation_tokens=0), billing.Eligibility())


# ------------------------------------------------------------ the real path --

TIER = PriceTier(
    max_prompt_tokens=None,
    prompt_price_microdollars_per_million_tokens=1_000_000,
    completion_price_microdollars_per_million_tokens=5_000_000,
    prompt_cached_price_microdollars_per_million_tokens=100_000,
)


def _client_and_key() -> tuple[TestClient, dict]:
    app = create_app(Settings(environment="test"), init_observability=False)
    client = TestClient(app)
    created = client.post(
        "/v1/keys",
        headers={"x-trustedrouter-user": "resold-claude@example.com"},
        json={"name": "resold claude cache accounting"},
    )
    assert created.status_code == 201, created.text
    return client, created.json()["data"]


def _serve(monkeypatch: pytest.MonkeyPatch, model_id: str, provider: str, upstream_id: str) -> None:
    drop_routes(monkeypatch, model_id)
    serve_on_fixture_route(
        monkeypatch, model_id, provider, author=model_id.partition("/")[0], upstream_id=upstream_id,
        completion_price_microdollars_per_million_tokens=5_000_000,
        price_tiers=(TIER,), published_price_tiers=(TIER,),
    )


def _settle(client: TestClient, key: dict, model_id: str, provider: str) -> tuple[dict, object]:
    authorize = client.post("/v1/internal/gateway/authorize", json={
        "api_key_hash": key["hash"], "model": model_id, "estimated_input_tokens": 8_000, "max_output_tokens": 100,
        "provider": {"only": [provider], "allow_fallbacks": False},
        # amazon-bedrock is admitted from a named, qualified gateway region.
        "region": "us-central1",
    })
    assert authorize.status_code == 200, authorize.text
    auth = authorize.json()["data"]
    endpoint = endpoint_for_id(auth["endpoint_id"])
    assert endpoint is not None and (endpoint.provider, endpoint.model_id) == (provider, model_id)
    settle = client.post("/v1/internal/gateway/settle", json={
        "authorization_id": auth["authorization_id"],
        # Anthropic-native usage: input 4 beside 8 cache reads.
        "actual_input_tokens": 4,
        "actual_output_tokens": 1,
        "cache_read_input_tokens": 8,
        "request_id": f"gw-resold-claude-{provider}",
        "elapsed_seconds": 1.0,
    })
    assert settle.status_code == 200, settle.text
    data = settle.json()["data"]
    generation = STORE.get_generation(data["generation_id"])
    assert generation is not None
    return data, generation


# 4 uncached input tokens at $1/M, 8 cache reads at the published $0.10/M
# and 1 output token at $5/M.
EXCLUSIVE_COST = 4 + 1 + 5
# Four reads at $0.10/M round to zero microdollars; one output at $5/M.
INCLUSIVE_COST = 0 + 0 + 5


@pytest.mark.parametrize("model_id,provider,upstream_id", [
    (BEDROCK_CLAUDE, "amazon-bedrock", "us.anthropic.claude-sonnet-5"),
    (VERTEX_CLAUDE, "google-vertex", "claude-sonnet-4-6"),
    ("anthropic/claude-opus-5.6", "azure", "claude-opus-5-6"),
    ("anthropic/claude-sonnet-5.6", "azure", "claude-sonnet-5-6"),
])
def test_a_resold_claude_settle_bills_the_uncached_input_and_records_the_whole_prompt(
    model_id: str, provider: str, upstream_id: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before the rule read the model id, this settle billed 0 uncached input
    tokens (4 - 8 clamped) and recorded a 4-token prompt: 6 microdollars and
    4 tokens. Now: 4 uncached tokens billed and a 12-token prompt."""
    _serve(monkeypatch, model_id, provider, upstream_id)
    client, key = _client_and_key()
    data, generation = _settle(client, key, model_id, provider)
    assert data["cost_microdollars"] == EXCLUSIVE_COST == 10
    assert generation.tokens_prompt == 4 + 8 == 12
    assert generation.cached_input_tokens == 8
    assert normalized_prompt_accounting(provider, _settle_body(4, 8)) == (0, 4, 4, 0)
    assert INCLUSIVE_COST == 5


def test_non_claude_bedrock_cache_cannot_exceed_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    """amazon-bedrock serving another publisher's model relays an inclusive
    count: 4 input tokens with 8 cached clamp to 0 uncached and a 4-token
    prompt, as before."""
    _serve(monkeypatch, BEDROCK_OTHER, "amazon-bedrock", "openai.gpt-oss-120b")
    client, key = _client_and_key()
    data, generation = _settle(client, key, BEDROCK_OTHER, "amazon-bedrock")
    assert data["cost_microdollars"] == INCLUSIVE_COST == 5
    assert data["cache_read_input_tokens"] == 4
    assert generation.tokens_prompt == 4
    assert generation.cached_input_tokens == 4


def test_the_anthropic_slug_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, DIRECT_CLAUDE, "anthropic", "claude-haiku-4-5")
    client, key = _client_and_key()
    data, generation = _settle(client, key, DIRECT_CLAUDE, "anthropic")
    assert data["cost_microdollars"] == EXCLUSIVE_COST == 10
    assert generation.tokens_prompt == 12
    assert generation.cached_input_tokens == 8


# The supplement's resold-Claude vectors, by name. The frozen-main oracle
# (tests/test_async_settle_proof_oracle.py) leaves exactly these out, because
# its frozen reference cannot price them; the real path prices each of them
# here, through the synchronous settle route, to the vector's own literals.
RESOLD_CLAUDE_FIXTURE_CASES: tuple[str, ...] = (
    "bedrock_anthropic_cache",
    "bedrock_cache_rate_missing",
    "bedrock_other_publisher_cache",
    "mixed_providers_tiered_reseller",
    "vertex_anthropic_cache",
    "vertex_cache_rate_missing",
)


@pytest.mark.parametrize("name", RESOLD_CLAUDE_FIXTURE_CASES)
def test_a_resold_claude_fixture_case_settles_on_the_real_path(env: Any, name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The synchronous settle route, with the vector's candidates as the
    catalog and its raw usage as the settle body, commits the vector's
    charge and records the vector's prompt total: the same numbers the
    frozen evaluation freezes for it. (env: the typed fake store, runtime
    and settings of tests/test_async_settle_handler.py.)"""
    (case,) = [case for case in CASES if case["name"] == name]
    assert case["expected_exclusion"] is None
    body, auth, _key = prepare(env, case)
    catalog(monkeypatch, body)
    client = _client(env[3])
    reply = client.post("/v1/internal/gateway/settle", json=legacy_body(body))
    assert reply.status_code == 200, reply.text
    data = reply.json()["data"]
    assert data["cost_microdollars"] == case["expected_charge_micro"]
    settled = env[0].get_gateway_authorization(auth.id)
    generation = env[0].get_generation(settled.finalized_generation_id)
    assert generation.total_cost_microdollars == case["expected_charge_micro"]
    assert generation.tokens_prompt == case["expected_normalized_usage"]["total_prompt_tokens"]
    assert generation.cached_input_tokens == case["expected_normalized_usage"]["cache_read_tokens"]


# ------------------------------------------- Stage D delivered-usage billing --

# A Stage D stream with a prompt of 102,000 tokens, 100,000 of them read from
# the cache, and 500 output tokens, the enclave gone after a heartbeat, the
# reaper booking the snapshot. The heartbeat's input count is the whole prompt.
# Prices as the catalog's for Claude on amazon-bedrock when the scenario was
# written ($2.321/M input, $0.2321/M cached, $11.606/M output), as a fixture.
STREAM_USAGE = {
    "input_tokens": 102_000, "output_tokens": 500, "cache_read_input_tokens": 100_000,
    "cache_creation_input_tokens": 0, "price_tier_input_tokens": 0, "reasoning_tokens": 0,
}
STREAM_TIER = PriceTier(None, 2_321_000, 11_606_000, 232_100)
# 2,000 uncached at 2.321 = 4,642; 100,000 cached at 0.2321 = 23,210; 500 output at 11.606 = 5,803.
# With the cached tokens added to the input a second time it was 265,755, for a prompt of 202,000.
STREAM_CHARGE = 4_642 + 23_210 + 5_803
STREAM_NOW = datetime(2026, 9, 2, tzinfo=UTC)

# Claude from Anthropic, from its resellers and on Azure's native wire, whose own counts
# leave the cached tokens out of the input, and a model whose counts have them in it.
STREAMS = [
    ("anthropic/claude-haiku-4.5", "anthropic", "claude-haiku-4-5"),
    ("anthropic/claude-sonnet-5", "amazon-bedrock", "us.anthropic.claude-sonnet-5"),
    ("anthropic/claude-sonnet-4.6", "google-vertex", "claude-sonnet-4-6"),
    ("anthropic/claude-sonnet-5.6", "azure", "claude-sonnet-5-6"),
    ("openai/gpt-oss-120b", "amazon-bedrock", "openai.gpt-oss-120b"),
]


def _stream_route(
    monkeypatch: pytest.MonkeyPatch, model_id: str, provider: str, upstream_id: str,
    *, tiers: tuple[PriceTier, ...] = (STREAM_TIER,),
) -> ModelEndpoint:
    drop_routes(monkeypatch, model_id)
    return serve_on_fixture_route(
        monkeypatch, model_id, provider, author=model_id.partition("/")[0], upstream_id=upstream_id,
        prompt_price_microdollars_per_million_tokens=tiers[0].prompt_price_microdollars_per_million_tokens,
        completion_price_microdollars_per_million_tokens=tiers[0].completion_price_microdollars_per_million_tokens,
        price_tiers=tiers, published_price_tiers=tiers,
    )


def _stream_authorization(
    route: ModelEndpoint, *, prompt_tokens: int = 102_000, output_tokens: int = 500,
) -> GatewayAuthorization:
    return GatewayAuthorization(
        id="gwa-resold-claude-stream", workspace_id="workspace", key_hash="key",
        model_id=route.model_id, provider=route.provider, usage_type=UsageType.CREDITS,
        estimated_microdollars=40_000, credit_reservation_id="reservation", settled=False,
        endpoint_id=route.id, candidate_endpoint_ids=[route.id],
        pricing_snapshot=canonical_pricing_snapshot(endpoint_pricing_document((route,))),
        heartbeat_seq=0, stage_d_reason="ok", stage_d_prompt_tokens=prompt_tokens,
        stage_d_max_output_tokens=output_tokens,
    )


def test_a_heartbeats_cached_tokens_are_in_its_input_once() -> None:
    """The counts of two real heartbeats of a Claude stream (a cache write, then
    a read of it): 33 tokens beside 12,935 cached ones, a prompt of 12,968."""
    for cached in ("cache_creation_input_tokens", "cache_read_input_tokens"):
        usage = {**dict.fromkeys(STREAM_USAGE, 0), "input_tokens": 12_968, cached: 12_935}
        assert normalized_delivered_prompt(usage) == (33, 12_968)
    # Reads and writes together, none, and more than the prompt (no charge below zero).
    for reported, read, written, uncached in ((90, 20, 10, 60), (90, 0, 0, 90), (50, 40, 20, 0)):
        usage = {**STREAM_USAGE, "input_tokens": reported, "cache_read_input_tokens": read,
                 "cache_creation_input_tokens": written}
        assert normalized_delivered_prompt(usage) == (uncached, reported)


@pytest.mark.live_catalog
def test_a_heartbeat_and_the_settle_of_one_answer_agree_for_every_route() -> None:
    """Whatever a route's settle count leaves out, the heartbeat of the same
    answer (2,000 uncached, 700 read, 300 written) comes to the same prompt."""
    heartbeat = {**STREAM_USAGE, "input_tokens": 3_000, "cache_read_input_tokens": 700,
                 "cache_creation_input_tokens": 300}
    seen = set()
    for provider, model_id in {(e.provider, e.model_id) for e in MODEL_ENDPOINTS.values()}:
        excludes = provider_input_excludes_cache(provider, model_id)
        settle = _settle_body(2_000 if excludes else 3_000, 700, 300)
        uncached, total, _read, _written = normalized_prompt_accounting(provider, settle, model_id=model_id)
        assert (uncached, total) == (2_000, 3_000) == normalized_delivered_prompt(heartbeat), (provider, model_id)
        seen.add(excludes)
    assert seen == {True, False}


@pytest.mark.parametrize(("model_id", "provider", "upstream_id"), STREAMS)
def test_a_streams_delivered_usage_is_priced_with_its_cached_tokens_once(
    model_id: str, provider: str, upstream_id: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    route = _stream_route(monkeypatch, model_id, provider, upstream_id)
    authorization = _stream_authorization(route)
    document = parse_pricing_snapshot(authorization.pricing_snapshot or "")
    charge = delivered_usage_charge_microdollars(authorization, document, provider, route.id, STREAM_USAGE)
    assert charge == STREAM_CHARGE == 33_655


@pytest.mark.parametrize(("model_id", "provider", "upstream_id"), STREAMS)
@pytest.mark.parametrize(("prompt", "uncached_rate"), [(100_000, 1_000_000), (100_001, 5_000_000)])
def test_cached_tokens_do_not_move_a_prompt_to_a_dearer_tier(
    model_id: str, provider: str, upstream_id: str, prompt: int, uncached_rate: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A prompt of 100,000 tokens, 90,000 of them cached, is in the tier up to
    100,000; counted twice it would be 190,000 and five times as dear."""
    tiers = (PriceTier(100_000, 1_000_000, 5_000_000, 100_000), PriceTier(None, 5_000_000, 25_000_000, 500_000))
    route = _stream_route(monkeypatch, model_id, provider, upstream_id, tiers=tiers)
    authorization = _stream_authorization(route)
    document = parse_pricing_snapshot(authorization.pricing_snapshot or "")
    usage = {**STREAM_USAGE, "input_tokens": prompt, "cache_read_input_tokens": 90_000, "output_tokens": 0}
    charge = delivered_usage_charge_microdollars(authorization, document, provider, route.id, usage)
    # The cached rate is a tenth of the input rate in either tier.
    assert charge == ((prompt - 90_000) * uncached_rate + 90_000 * uncached_rate // 10) // 1_000_000


def _seed_stream(db: FakeSpannerDatabase, authorization: GatewayAuthorization) -> None:
    hold = authorization.estimated_microdollars

    def seed(transaction: Any) -> None:
        insert_reservation(
            transaction, _ParamTypes, reservation_id="reservation", workspace_id="workspace", key_hash="key",
            ws_shard=0, credit_shard=0, key_shard=0, credit_reserved_micro=hold, key_reserved_micro=hold,
            hold_usage_type="Credits", authorization_id=authorization.id, idempotency_scope=None,
            idempotency_fingerprint=None, expires_at=STREAM_NOW + timedelta(seconds=30),
        )
        insert_gateway_authorization(transaction, _ParamTypes, authorization, created_at=STREAM_NOW)

    db.run_in_transaction(seed)
    db.typed.setdefault(CREDIT_BALANCE_TABLE, {})[("workspace", 0)] = {
        "workspace_id": "workspace", "shard": 0, "total_credits": 1_000_000, "total_usage": 0, "reserved": hold,
        "source_updated_at": None, "updated_at": None,
    }
    db.typed.setdefault(KEY_LIMIT_TABLE, {})[("key", 0)] = {
        "key_hash": "key", "shard": 0, "limit_microdollars": 1_000_000, "include_byok": True, "usage": 0,
        "byok_usage": 0, "reserved": hold, "day_usage": 0, "day_start": None, "week_usage": 0, "week_start": None,
        "month_usage": 0, "month_start": None,
    }


def _stream_heartbeat(
    db: FakeSpannerDatabase, route: ModelEndpoint, *, seq: int = 1, usage: dict[str, int] = STREAM_USAGE,
) -> HeartbeatResult:
    return heartbeat_gateway_atomic(
        db, _ParamTypes, authorization_id="gwa-resold-claude-stream", seq=seq, started_at=STREAM_NOW,
        selected_endpoint_id=route.id, usage=dict(usage), heartbeat_hash=f"{seq:064x}", stream=True,
        grace_seconds=300, now=STREAM_NOW,
    )


@pytest.mark.parametrize(("model_id", "provider", "upstream_id"), STREAMS)
def test_the_reaper_books_a_streams_snapshot_with_its_cached_tokens_once(
    model_id: str, provider: str, upstream_id: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The scenario end to end: the heartbeat's running charge, then the
    reaper's snapshot booking (actual_micro, the finalized cost and the
    generation's prompt total) after the enclave is gone."""
    route = _stream_route(monkeypatch, model_id, provider, upstream_id)
    authorization = _stream_authorization(route)
    db = FakeSpannerDatabase(now=STREAM_NOW)
    _seed_stream(db, authorization)
    heartbeat = _stream_heartbeat(db, route)
    assert heartbeat.accepted, heartbeat
    assert heartbeat.running_micro == STREAM_CHARGE

    result = reap_expired_reservations_result(
        db, _ParamTypes, now=STREAM_NOW + timedelta(seconds=301), snapshot_booking_enabled=True)
    assert result.count == 1 and result.snapshot_bookings == 1 and result.outcome_counts["snapshot_booked"] == 1
    assert db.reservations["reservation"]["actual_micro"] == STREAM_CHARGE
    assert db.typed[CREDIT_BALANCE_TABLE][("workspace", 0)]["total_usage"] == STREAM_CHARGE
    stored = db.gateway_authorizations["gwa-resold-claude-stream"]
    assert stored["finalization_outcome"] == "reaped_snapshot"
    assert stored["finalized_cost_microdollars"] == STREAM_CHARGE
    (record,) = db.generation_records.values()
    generation = json.loads(record["payload"])
    assert generation["settled_from"] == "heartbeat"
    assert generation["tokens_prompt"] == 102_000
    assert generation["cached_input_tokens"] == 100_000
    assert generation["total_cost_microdollars"] == STREAM_CHARGE
    # snapshot_generation, the reap's generation as the drain rebuilds it, agrees.
    from trusted_router.services.fastpath_frontdoor import ReapSnapshot

    with db.snapshot() as reader:
        reread = read_gateway_authorization(reader, _ParamTypes, authorization.id)
    assert reread is not None
    rebuilt = snapshot_generation(reread, snapshot=ReapSnapshot(counts=STREAM_USAGE, endpoint=route.id, charge=STREAM_CHARGE))
    assert rebuilt.tokens_prompt == 102_000


def test_the_reaper_books_the_charge_that_a_late_cache_count_lowered(monkeypatch: pytest.MonkeyPatch) -> None:
    """The first heartbeat has the prompt without its cache count, the second
    with it: no count falls and the charge does. The booking is the second's."""
    route = _stream_route(monkeypatch, *STREAMS[1])
    authorization = _stream_authorization(route)
    authorization.estimated_microdollars = 250_000  # The whole prompt at the input rate, and the output.
    db = FakeSpannerDatabase(now=STREAM_NOW)
    _seed_stream(db, authorization)
    first = _stream_heartbeat(db, route, usage={**STREAM_USAGE, "output_tokens": 0, "cache_read_input_tokens": 0})
    assert first.accepted and first.running_micro == 236_742  # 102,000 at 2.321
    second = _stream_heartbeat(db, route, seq=2)
    assert second.accepted and second.running_micro == STREAM_CHARGE
    result = reap_expired_reservations_result(
        db, _ParamTypes, now=STREAM_NOW + timedelta(seconds=301), snapshot_booking_enabled=True)
    assert result.snapshot_bookings == 1
    assert db.reservations["reservation"]["actual_micro"] == STREAM_CHARGE
    credit, key = db.typed[CREDIT_BALANCE_TABLE][("workspace", 0)], db.typed[KEY_LIMIT_TABLE][("key", 0)]
    assert (credit["total_usage"], credit["reserved"]) == (STREAM_CHARGE, 0)
    assert (key["usage"], key["reserved"]) == (STREAM_CHARGE, 0)


@pytest.mark.parametrize(("model_id", "provider", "upstream_id"), STREAMS)
@pytest.mark.parametrize(("estimate", "accepted"), [(102_100, True), (102_099, False)])
def test_the_heartbeat_cap_lends_what_the_whole_prompt_leaves(
    model_id: str, provider: str, upstream_id: str, estimate: int, accepted: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The authorized-token cap reads the delivered prompt as 102,000 tokens. A
    prompt below its estimate lends the difference to the output budget; one at
    or above it lends nothing (it never spends the budget either:
    storage_gcp_stage_d.stage_d_ceiling_microdollars). So with a 400-token
    output budget the 500 delivered output tokens need an estimate of 102,100.
    A prompt read as 202,000 would lend nothing; one read as 2,000, 100,000."""
    route = _stream_route(monkeypatch, model_id, provider, upstream_id)
    authorization = _stream_authorization(route, prompt_tokens=estimate, output_tokens=400)
    db = FakeSpannerDatabase(now=STREAM_NOW)
    _seed_stream(db, authorization)
    heartbeat = _stream_heartbeat(db, route)
    assert heartbeat.accepted is accepted
    if accepted:
        assert heartbeat.running_micro == STREAM_CHARGE
    else:
        assert heartbeat.reason == "usage_exceeds_cap"


def test_the_settle_path_passes_the_selected_endpoints_model_id() -> None:
    """The real path's one call site reads the selected endpoint's provider
    and model id, the same two keys the frozen snapshot's candidate has."""
    import ast
    import inspect

    source = inspect.getsource(gateway._settle_gateway_authorization)
    calls = [node for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Name) and node.func.id == "normalized_prompt_accounting"]
    assert len(calls) == 1
    (call,) = calls
    assert ast.unparse(call) == "normalized_prompt_accounting(selected_endpoint.provider, body, model_id=selected_endpoint.model_id)"
