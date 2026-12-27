from __future__ import annotations

import itertools
import json
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta, tzinfo
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from scripts.check_price_coverage import _DISCOVERABLE_MANIFEST_PROVIDERS
from scripts.pricing import base as pricing_base
from scripts.pricing import manifest as manifest_writer
from scripts.pricing import refresh
from scripts.pricing.base import ModelPrice, ProviderPricingResult
from scripts.pricing.openai_catalog import discover_available_priced_chat_catalog
from scripts.pricing.providers import (
    _direct_openai,
    aion_labs,
    akashml,
    arcee,
    inception,
    io_net,
    mancer,
    nextbit,
    perceptron,
    perplexity,
    reka,
    sail_research,
    sakana,
    sambanova,
    upstage,
)
from scripts.pricing.providers._direct_openai import (
    DirectOpenAIProvider,
    DirectOpenAIProviderSpec,
    positive_chat_prices,
)
from scripts.pricing.refresh import _PRICING_RESULT_PROVIDER_ALIASES, PROVIDER_SLUGS
from tests import catalog_vehicles
from tests.provider_holds import (
    assert_still_served,
    provider_fully_on_reviewed_hold,
    row_taken_down_by_refresh,
)
from trusted_router import catalog_data, catalog_ingest, provider_lifecycle, refreshed_data, routing
from trusted_router.catalog import (
    GATEWAY_PREPAID_PROVIDER_SLUGS,
    MODEL_ENDPOINTS,
    PROVIDERS,
    endpoints_for_model,
    provider_to_openrouter_shape,
)
from trusted_router.catalog_data import Model, ModelEndpoint
from trusted_router.catalog_ingest import (
    _EXPIRED_PROVIDER_MANIFEST,
    _provider_manifest_valid_until,
)
from trusted_router.pricing import (
    _customer_price,
    provider_manifest_price_profile_is_valid,
    provider_manifest_price_tiers_are_valid,
)
from trusted_router.provider_contracts import (
    OPERATOR_HELD_PROVIDER_MODELS,
    PREPAID_PROVIDER_HOLD_REASONS,
)
from trusted_router.provider_manifest_policy import (
    EXPIRING_PROVIDER_MANIFEST_SLUGS,
    PROVIDER_MANIFEST_MAX_AGE_DAYS,
    UNSERVED_ROUTE_HELD_AT_FIELD,
    UNSERVED_ROUTE_HOLD_REASON,
)
from trusted_router.services.inference_errors import default_provider_secret_ref
from trusted_router.stage_d import endpoint_pricing_candidate
from trusted_router.unserved_route_hold_plan import (
    lift_expired_unserved_holds,
    record_routability_before_hold,
)

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "provider_wave3"

READY = {
    "upstage",
    "sail-research",
    "reka",
    "nextbit",
    "akashml",
    "mancer",
    "aion-labs",
    "sambanova",
    "arcee",
    "inception",
    "io-net",
    "sakana",
}
SPECIALIZED_READY = {
    "perplexity",
    "krea",
}
IMPLEMENTED = READY | SPECIALIZED_READY
# The providers that were refreshed only by hand until 2026-09-27 and now go
# through the hourly authenticated refresh like every other provider.
FORMER_RUNTIME_ONLY = (READY - {"io-net", "sakana"}) | {"nscale"}
_FORMER_RUNTIME_ONLY_ENV = {
    "upstage": "UPSTAGE_API_KEY",
    "sail-research": "SAIL_RESEARCH_API_KEY",
    "reka": "REKA_API_KEY",
    "nextbit": "NEXTBIT_API_KEY",
    "akashml": "AKASHML_API_KEY",
    "mancer": "MANCER_API_KEY",
    "nscale": "NSCALE_API_KEY",
    "aion-labs": "AION_LABS_API_KEY",
    "sambanova": "SAMBANOVA_API_KEY",
    "arcee": "ARCEE_API_KEY",
    "inception": "INCEPTION_API_KEY",
}
ROUTABLE_READY = READY | {"perplexity"}
PENDING = {
    "perceptron",
    "modal",
    "riverflow",
}
MODULES = (
    upstage,
    sail_research,
    reka,
    nextbit,
    akashml,
    mancer,
    aion_labs,
    sambanova,
    arcee,
    inception,
    io_net,
    sakana,
)


def test_wave3_ready_and_pending_providers_are_fail_closed() -> None:
    assert "liquid" in GATEWAY_PREPAID_PROVIDER_SLUGS
    assert PROVIDERS["liquid"].supports_prepaid and not PROVIDERS["liquid"].supports_byok
    assert IMPLEMENTED <= GATEWAY_PREPAID_PROVIDER_SLUGS
    assert PENDING.isdisjoint(GATEWAY_PREPAID_PROVIDER_SLUGS)
    for slug in IMPLEMENTED:
        assert PROVIDERS[slug].supports_prepaid is True
        assert PROVIDERS[slug].supports_byok is False
    for slug in PENDING:
        assert PROVIDERS[slug].supports_prepaid is False
        assert PROVIDERS[slug].supports_byok is False


@pytest.mark.live_catalog
def test_wave3_manifests_publish_only_canaried_priced_chat_routes() -> None:
    endpoint_providers = {
        endpoint.provider for endpoint in catalog_vehicles.registry_endpoints().values()
    }
    # A ready provider publishes routes while its manifest has a canaried,
    # priced row; one the refresh tombstoned entirely is simply not expected.
    for module in (*MODULES, perplexity):
        rows = json.loads(module.MANIFEST_PATH.read_text(encoding="utf-8"))["models"]
        live_rows = [row for row in rows if row.get("routable") is not False]
        if module.SLUG in PREPAID_PROVIDER_HOLD_REASONS:
            assert not any(
                endpoint.provider == module.SLUG and endpoint.usage_type == "Credits"
                for endpoint in catalog_vehicles.registry_endpoints().values()
            )
        else:
            assert module.SLUG in endpoint_providers or not live_rows, module.SLUG
    for module in MODULES:
        manifest = json.loads(module.MANIFEST_PATH.read_text(encoding="utf-8"))
        assert manifest["provider"] == module.SLUG
        assert manifest["models"]
        for row in manifest["models"]:
            assert row["upstream_id"]
            if row_taken_down_by_refresh(row):
                # The refresh's own hold on a listed route the provider
                # refuses; it is re-probed when the hold lifts.
                continue
            if row.get("routable") is False:
                reason = row.get("routable_reason")
                if reason == "provider-route-unavailable":
                    assert (module.SLUG, row["id"]) in OPERATOR_HELD_PROVIDER_MODELS
                    continue
                assert reason in {
                    "provider-canary-failed",
                    "delisted-upstream",
                    "provider-geographic-restriction",
                    "provider-alias-unavailable",
                    "provider-access-unavailable",
                }
                if reason == "delisted-upstream":
                    assert row.get("missing_since")
                continue
            assert row["input_token_price_per_m"] > 0
            if module is upstage and row["id"] in upstage.SOLAR_DECISIONS:
                assert row["model_type"] == "decision"
                assert row["endpoints"] == ["decide"]
                assert row["upstream_id"] == row["id"].removeprefix("upstage/")
                assert row["output_token_price_per_m"] == 0
                continue
            assert row["output_token_price_per_m"] > 0


@pytest.mark.provider_health
def test_every_ready_wave3_provider_serves_a_route() -> None:
    # Live provider state: provider-catalog-health.yml reports it hourly, and
    # the price refresh does not wait on it.
    endpoint_providers = {endpoint.provider for endpoint in MODEL_ENDPOINTS.values()}
    # A provider whose every listed route is on a reviewed hold is dark on purpose.
    expected = {slug for slug in ROUTABLE_READY if not provider_fully_on_reviewed_hold(slug)}
    assert expected <= endpoint_providers, expected - endpoint_providers


@pytest.mark.parametrize("provider,model_id", [
    ("perplexity", "perplexity/sonar"),
    ("krea", "krea/krea-2-medium"),
])
def test_public_routing_status_requires_a_callable_endpoint(
    monkeypatch: pytest.MonkeyPatch, provider: str, model_id: str,
) -> None:
    # The rule on a fixture route: which providers list a model today is not it.
    for endpoint_id, endpoint in tuple(MODEL_ENDPOINTS.items()):
        if endpoint.provider == provider:
            monkeypatch.delitem(MODEL_ENDPOINTS, endpoint_id)
    assert provider_to_openrouter_shape(PROVIDERS[provider])["routing_status"] == "blocked"
    route = ModelEndpoint(
        id=f"{model_id}@{provider}/prepaid",
        model_id=model_id,
        provider=provider,
        usage_type="Credits",
    )
    monkeypatch.setitem(MODEL_ENDPOINTS, route.id, route)
    assert provider_to_openrouter_shape(PROVIDERS[provider])["routing_status"] == "active"


def test_a_route_held_by_a_failed_live_canary_stays_dark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Which routes fail their live canary changes hour to hour: the refresh
    # re-checks every held route, and SambaNova's minimax-m3 passed again on
    # 2026-09-28. So the rule is checked on a fixture, not on today's holds.
    row = {
        "id": "minimax/minimax-m3",
        "upstream_id": "MiniMax-M3",
        "model_type": "chat",
        "endpoints": ["chat/completions"],
        "input_token_price_per_m": 600_000,
        "output_token_price_per_m": 2_400_000,
    }
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)

    def routes(**state: object) -> set[tuple[str, str]]:
        manifest = {"provider": "sambanova", "models": [{**row, **state}]}
        (tmp_path / "sambanova.json").write_text(json.dumps(manifest), encoding="utf-8")
        _models, endpoints = catalog_ingest._supplemental_provider_models_and_endpoints()
        return {(endpoint.provider, endpoint.model_id) for endpoint in endpoints.values()}

    assert routes(routable=False, routable_reason="provider-canary-failed") == set()
    # Control: the same row, once its canary passes, is routed.
    assert ("sambanova", "minimax/minimax-m3") in routes()


@pytest.mark.live_catalog
def test_akash_missing_deepseek_route_stays_dark_without_disabling_other_routes() -> None:
    # Direct /models plus an SSE model_not_found response confirmed the removal
    # on September 8. Do not confuse HTTP 200 transport with a working model.
    routed = {
        endpoint.model_id
        for endpoint in catalog_vehicles.registry_endpoints().values()
        if endpoint.provider == "akashml"
    }
    assert "deepseek/deepseek-v4-flash-0731" not in routed
    # Every other route AkashML's manifest lists stays routed.
    rows = json.loads(akashml.MANIFEST_PATH.read_text(encoding="utf-8"))["models"]
    assert routed == {row["id"] for row in rows if row.get("routable") is not False}
    assert "deepseek/deepseek-v4-flash-0731" not in akashml.CATALOG.spec.expected_models


@pytest.mark.provider_health
def test_akash_serves_routes_and_another_host_deepseek_v4_flash_0731() -> None:
    # Live provider state: provider-catalog-health.yml reports it hourly, and
    # the price refresh does not wait on it.
    assert any(endpoint.provider == "akashml" for endpoint in MODEL_ENDPOINTS.values())
    assert any(
        endpoint.provider != "akashml" for endpoint in endpoints_for_model("deepseek/deepseek-v4-flash-0731")
    )


def test_upstage_parser_reads_all_three_first_party_price_axes() -> None:
    source = (FIXTURE_DIR / "upstage.html").read_text(encoding="utf-8")
    assert upstage._parse_pricing(source)["upstage/solar-pro4"] == ModelPrice(
        300_000,
        1_200_000,
        prompt_cached_micro_per_m=60_000,
    )


def test_reka_parser_keeps_family_price_on_the_documented_family() -> None:
    source = """
    <table>
      <tr><td>Reka Edge</td><td>$0.10</td><td>$0.10</td></tr>
      <tr><td>Reka Flash</td><td>$0.80</td><td>$2.00</td></tr>
      <tr><td>Reka Core</td><td>$2.00</td><td>$6.00</td></tr>
    </table>
    """
    prices = reka._parse_pricing(source)
    assert prices["reka/reka-edge"] == ModelPrice(100_000, 100_000)
    assert "reka/reka-edge-2603" not in prices


def test_reka_loader_expands_only_the_explicit_version_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = """
    <table>
      <tr><td>Reka Edge</td><td>$0.10</td><td>$0.10</td></tr>
      <tr><td>Reka Flash</td><td>$0.80</td><td>$2.00</td></tr>
    </table>
    """
    monkeypatch.setattr(reka, "fetch_html", lambda _url: source)
    prices = reka._load_prices()
    assert prices["reka/reka-edge-2603"] == prices["reka/reka-edge"]


def test_reka_parser_reads_the_first_party_markdown_feed() -> None:
    source = (FIXTURE_DIR / "reka.md").read_text(encoding="utf-8")
    prices = reka._parse_pricing(source)
    assert prices["reka/reka-edge"] == ModelPrice(100_000, 100_000)
    assert prices["reka/reka-flash"] == ModelPrice(800_000, 2_000_000)


def test_reka_parser_handles_fern_bold_names_and_escaped_dollars() -> None:
    source = r"""
    | Model | Input Tokens (per 1M) | Output Tokens (per 1M) | Image |
    | **Reka Edge** *Compact model* | \$0.10 | \$0.10 | \$0.005 |
    | **Reka Flash** *Fast model* | \$0.80 | \$2.00 | \$0.01 |
    | **Reka Core** *Superior model* | \$2.00 | \$6.00 | \$0.02 |
    """
    assert reka._parse_pricing(source) == {
        "reka/reka-edge": ModelPrice(100_000, 100_000),
        "reka/reka-flash": ModelPrice(800_000, 2_000_000),
        "reka/reka-core": ModelPrice(2_000_000, 6_000_000),
    }


def test_reka_conflicting_rows_fail_closed() -> None:
    with pytest.raises(RuntimeError, match="conflicting"):
        reka._parse_pricing("| **Reka Edge** | $0.10 | $0.10 |\n| **Reka Edge** | $1 | $1 |")


def test_reka_does_not_assign_family_prices_to_new_versions() -> None:
    assert reka._parse_pricing("| **Reka Flash 3** | $0.10 | $0.10 |") == {}


def test_reka_uses_model_api_rates_without_the_retired_html_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("REKA_API_KEY", "test-secret")
    monkeypatch.setattr(
        _direct_openai, "fetch_json", lambda *_args, **_kwargs: {"data": [
            {"id": "reka-edge-2603", "context_length": 16384, "pricing": {
                "prompt": "0.0000001", "completion": "0.0000001", "input_cache_read": "0",
            }},
            {"id": "reka-flash-3", "pricing": {"prompt": "0.0000001", "completion": "0.0000002"}},
            # Unreviewed native names must not acquire a guessed model identity.
            {"id": "unknown-family", "pricing": {"prompt": "0.1", "completion": "0.2"}},
        ]},
    )
    monkeypatch.setattr(_direct_openai, "models_requiring_canary", lambda *_args: set())
    monkeypatch.setattr(reka, "fetch_html", lambda _url: "# Current rates\nRead GET /v1/models.")
    result = reka.fetch()
    assert set(result.prices) == {"reka/reka-edge-2603", "rekaai/reka-flash-3"}
    assert result.prices["rekaai/reka-flash-3"] == ModelPrice(100_000, 200_000)
    assert reka.CATALOG.spec.canary_require_visible_content
    assert reka.CATALOG.spec.canary_require_usage
    assert result.prices["reka/reka-edge-2603"] == ModelPrice(
        100_000, 100_000, prompt_cached_micro_per_m=0,
    )
    assert result.fetched_url == reka.URL


def test_sail_requires_a_gateway_with_the_rotated_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.fixture_routes import serve_on_fixture_route
    from trusted_router.provider_contracts import provider_model_available_from_gateway_region
    from trusted_router.routing_snapshot import _gateway_regions

    endpoint = serve_on_fixture_route(monkeypatch, "moonshotai/kimi-k3", "sail-research", author="moonshotai")
    rule = _gateway_regions(endpoint)
    assert rule.requires_explicit_origin
    assert rule.only == ("europe-west4", "us-central1", "us-east4", "us-west1")
    for region in ("", "unknown", "eu-west-1", "eu-west-3", "aws-eu-west-1", "aws-eu-west-3",
                   "uaenorth", "australiaeast", "azure-uaenorth", "azure-australiaeast", *rule.only):
        assert provider_model_available_from_gateway_region(
            endpoint.provider, endpoint.model_id, region,
        ) == (region in rule.only)


def _sail_rates(prompt: object, cached: object, completion: object) -> dict[str, object]:
    return {"input": prompt, "cached_input": cached, "output": completion}


_SAIL_RATES = _sail_rates(0.09, 0.02, 0.18)
# The default tier is neither the first, nor the last, nor the cheapest, nor the dearest.
_SAIL_FLEX, _SAIL_BALANCED, _SAIL_STANDARD = _sail_rates(0.01, 0.001, 0.02), _sail_rates(5, 1, 9), _sail_rates(4, 3, 6)


# What says a price too, and is none that we may charge by.
_SAIL_OTHERS: dict[str, object] = {
    "pricing": {"asap": _sail_rates(7, 6, 8), **_sail_rates(7, 6, 8), "prompt": "0.000007", "completion": "0.000008"},
    "pricing_usd_per_thousand_tokens": {"asap": _sail_rates(0.3, 0.2, 0.4)},
}


def _sail_row(native_id: object, asap: object, **more: object) -> dict[str, object]:
    return {"id": native_id, **_SAIL_OTHERS, "pricing_usd_per_million_tokens": {
        "flex": _SAIL_FLEX, "asap": asap, "balanced": _SAIL_BALANCED, "standard": _SAIL_STANDARD}, **more}


_SAIL_GONE = _sail_row("zai-org/GLM-5.2", _SAIL_RATES)


def _paid(*costs: int) -> tuple[int, ...]:
    return tuple(_customer_price(cost) for cost in costs)


_SAIL_SPEC = sail_research.CATALOG.spec


class _Sail:
    """Sail's own reader as the refresh runs it, an hour after the last time, with
    what it published then and what the canary asks."""

    catalog = sail_research.CATALOG
    now = written = datetime(2026, 12, 27, 9, 30, tzinfo=UTC)

    def __init__(self, monkeypatch: pytest.MonkeyPatch, manifest: Path) -> None:
        self.rows: Sequence[object] = []
        self.manifest, self.asked, self.refuses = manifest, [], ""
        self.monkeypatch = monkeypatch
        monkeypatch.setattr(sail_research, "MANIFEST_PATH", manifest)

        class Clock(datetime):
            @classmethod
            def now(cls, tz: tzinfo | None = None) -> datetime:
                return self.now.astimezone(tz)

        monkeypatch.setattr(manifest_writer, "datetime", Clock)
        monkeypatch.setattr(self.catalog, "__dict__", {})
        monkeypatch.setattr(sail_research, "UPSTREAM_ID_MAP", {})
        self._begin()
        self.probed: list[tuple[str, str]] = []
        self.refuses_all = False
        monkeypatch.setenv("SAIL_RESEARCH_API_KEY", "test-secret")
        self.serve: Callable[[httpx.Request], httpx.Response] = lambda _request: self.answer(self.rows)
        monkeypatch.setattr(pricing_base, "_provider_client", lambda *, follow_redirects: httpx.Client(
            transport=httpx.MockTransport(self._served), follow_redirects=follow_redirects))
        monkeypatch.setattr(httpx, "post", self._probe)

    def _begin(self) -> None:
        """The reader as a process of its own has it, which knows nothing of the last one's."""
        anew = type(self.catalog)(_SAIL_SPEC, manifest_path=self.manifest)
        vars(self.catalog).clear()
        vars(self.catalog).update(vars(anew))
        sail_research.UPSTREAM_ID_MAP = self.catalog.upstream_id_map

    @staticmethod
    def answer(rows: object, status: int = 200, headers: dict[str, str] | None = None, **more: object) -> httpx.Response:
        return httpx.Response(status, content=json.dumps({"object": "list", "data": rows, **more}), headers={
            "Date": "Sun, 27 Dec 2026 10:00:00 GMT", "Last-Modified": "Sun, 27 Dec 2026 09:00:00 GMT", "X-Request-Id": "next-page-2",
            "Accept-Ranges": "bytes", **(headers or {})})

    def _served(self, request: httpx.Request) -> httpx.Response:
        assert (request.method, request.headers["Authorization"]) == ("GET", "Bearer test-secret")
        self.asked.append(str(request.url))
        return self.serve(request)

    def _probe(self, url: str, *, headers: dict[str, str], json: dict[str, Any], **_kwargs: object) -> httpx.Response:
        """A chat as Sail answers it: of its own address, with our key, not cut to nothing,
        and with no word of a tier or of a time to wait, as a customer's has none."""
        self.probed.append((url, json["model"]))
        assert (headers.keys(), json.keys()) == ({"Authorization", "Content-Type", "User-Agent"}, {"model", "messages", "max_tokens", "stream"})
        if url != "https://api.sailresearch.com/v1/chat/completions":
            return httpx.Response(404)
        if headers["Authorization"] != "Bearer test-secret":
            return httpx.Response(401)
        [asked] = json["messages"]
        well = asked["role"] == "user" and asked["content"] and json["max_tokens"] > 0 and json["stream"] is False
        if not well or json["model"] == self.refuses or self.refuses_all:
            return httpx.Response(400)
        return httpx.Response(200, json={"model": json["model"], "choices": [{"message": {"content": "PONG"}}]})

    def fetch(self, rows: list[dict[str, object]], *published: tuple[str, str]) -> ProviderPricingResult:
        self._sell(*published)
        return self.refresh(rows)

    def _sell(self, *published: tuple[str, str]) -> None:
        """A manifest that a refresh wrote, with these at a price each, no two the same."""
        self.manifest.write_text('{"models": []}', encoding="utf-8")
        if published:
            self.publish([_sail_row(model_id, _sail_rates(20 + n, 10 + n, 30 + n)) for n, (model_id, _native) in enumerate(published)])
            document, natives = json.loads(self.manifest.read_text(encoding="utf-8")), dict(published)
            assert {row["id"] for row in document["models"]} == natives.keys()
            document["models"] = [{**row, "upstream_id": natives[row["id"]]} for row in document["models"]]
            self.manifest.write_text(json.dumps(document), encoding="utf-8")
        self.asked = []

    def refuses_list(self, why: str, rows: Sequence[object], *published: tuple[str, str], error: type[Exception] = RuntimeError) -> None:
        """Two hours running, and what is on sale stays as it is, with its price and
        its last day: these and two more."""
        serve, self.serve = self.serve, lambda _request: self.answer(self.rows)
        self._sell(*published, ("z-ai/glm-96.1", "zai-org/GLM-96.1"), ("z-ai/glm-96.2", "zai-org/GLM-96.2"))
        self.serve = serve
        before, sold = self.manifest.read_bytes(), self.on_sale()
        assert len(set(sold.values())) == len(sold) >= 2
        for hour in (1, 2):
            with pytest.raises(error, match=why):
                self.publish(rows)
            assert self.asked == ["https://api.sailresearch.com/v1/models"] * hour
            assert self.manifest.read_bytes() == before and self.on_sale() == sold

    def refresh(self, rows: Sequence[object]) -> ProviderPricingResult:
        """The next hour's, by the manifest as it stands and a process of its own."""
        self.rows, self.probed, self.now = rows, [], self.now + timedelta(hours=1)
        self._begin()
        return sail_research.fetch()

    def publish(self, rows: Sequence[object]) -> ProviderPricingResult:
        result = self.refresh(rows)
        assert refresh._write_provider_manifests({"sail_research": result})[1] == []
        self.written = self.now
        return result

    def routes(self) -> dict[str, tuple[Model, ModelEndpoint]]:
        """What a router with this manifest sells of Sail's, on a day after its last retirement."""
        self.monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", self.manifest.parent)
        self.monkeypatch.setattr(provider_lifecycle, "_utc_now", lambda: datetime(2026, 12, 27, tzinfo=UTC))
        models, endpoints = catalog_ingest._supplemental_provider_models_and_endpoints()
        found = {one.model_id: (models[one.model_id], one) for one in endpoints.values()
                 if one.provider == "sail-research" and one.usage_type == "Credits"}
        # For fourteen days from the last list that was written, and no longer.
        ends = self.written + timedelta(days=14)
        for _model, one in found.values():
            assert [one.catalog_is_current(at=at) for at in (self.now, ends - timedelta(seconds=1), ends)] == [True, True, False]
        return found

    def on_sale(self) -> dict[str, tuple[int, ...]]:
        """At what a request is billed, which is also what we publish: input, cached input and output."""
        out = {}
        for model_id, (_model, one) in self.routes().items():
            billed, [shown] = endpoint_pricing_candidate(one), one.published_price_tiers
            [tier] = billed["tiers"]
            rates = tier["rates"]
            assert (tier["max_prompt_tokens"], billed["request_fee_micro"]) == (None, 0)
            assert (billed["rates"]["input_micro_per_million"], billed["rates"]["output_micro_per_million"]) == (
                rates["input_micro_per_million"], rates["output_micro_per_million"])
            out[model_id] = tuple(rates[f"{kind}_micro_per_million"] for kind in ("input", "cached_input", "output"))
            assert out[model_id] == (shown.prompt_price_microdollars_per_million_tokens,
                                     shown.prompt_cached_price_microdollars_per_million_tokens,
                                     shown.completion_price_microdollars_per_million_tokens)
        return out

    def models(self) -> dict[str, dict[str, object]]:
        return {row["id"]: row for row in json.loads(self.manifest.read_text(encoding="utf-8"))["models"]}


@pytest.fixture
def sail(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Sail:
    return _Sail(monkeypatch, tmp_path / "sail-research.json")


@pytest.mark.parametrize("order", range(24))
def test_sail_prices_are_its_lists_for_the_default_tier(sail: _Sail, order: int) -> None:
    """By their names, in whatever order the tiers and their rates stand."""
    def ordered(row: dict[str, object]) -> dict[str, object]:
        tiers = row["pricing_usd_per_million_tokens"]
        assert isinstance(tiers, dict)
        orders = list(itertools.permutations(tiers))
        tiers = {tier: tiers[tier] for tier in orders[order % len(orders)]}
        axes = list(itertools.permutations(_SAIL_RATES))[order % 6]
        return {**row, "pricing_usd_per_million_tokens": {
            tier: rates and {axis: rates[axis] for axis in axes} for tier, rates in tiers.items()}}

    result = sail.fetch([ordered(row) for row in (
        _sail_row("deepseek-ai/DeepSeek-V4-Flash-0731", _sail_rates(0.09, 0.02, 0.18), context_window=163_840,
                  max_output_tokens=4_096, input_modalities=["text", "image"], output_modalities=["text", "audio"]),
        # As text, to the half of a millionth of a dollar.
        _sail_row("zai-org/GLM-5.3", _sail_rates("0.98", "0.18", "3.0800005")),
        # A cache that costs what the rest does, and one that costs little, to the half of a millionth.
        _sail_row("zai-org/GLM-97.4", _sail_rates(0.5, "0.5", 0.5)),
        _sail_row("zai-org/GLM-97.5", _sail_rates("0.0900005", "0.0000995", 2)),
        # A half that is none once it was multiplied as a number that a computer rounds.
        _sail_row("zai-org/GLM-98.1", _sail_rates("0.0156275", 0.0156275, "0.0156275")),
        _sail_row("zai-org/GLM-98.2", _sail_rates(0.0156275, "0.0156275", 0.0156275)),
        # A cache that costs nothing, as text.
        _sail_row("zai-org/GLM-98.3", _sail_rates("1", "0", "2")),
        # The same halves as numbers, and a rate as text by its power of ten.
        _sail_row("zai-org/GLM-97.7", _sail_rates(0.0900005, 0.0000025, 0.1800005)),
        _sail_row("zai-org/GLM-97.8", _sail_rates("9E-2", "2.5e-3", "18e-02")),
        # The default tier and the slowest one alone, or another by any name and none in the slowest, a little above a whole millionth.
        {"id": "zai-org/GLM-97.6", "pricing_usd_per_million_tokens": {"flex": _SAIL_FLEX, "asap": _sail_rates(2, 1, 3)}},
        {"id": "zai-org/GLM-97.9", "pricing_usd_per_million_tokens": {"flex": None, "asap": _sail_rates(4.0000004, 2.0000004, 6.0000004), "priority": _SAIL_BALANCED}},
        # The slowest tier's dearer than the default one, and a cache that costs more than an answer does.
        {"id": "zai-org/GLM-98.4", "pricing_usd_per_million_tokens": {"flex": _sail_rates(3, 2, 4), "asap": _sail_rates(2, 1, 0.5)}},
        # A cache that costs nothing, and the most that a rate may be.
        _sail_row("zai-org/GLM-97.2", _sail_rates(1000, 0, "1000.0000004")),
        # And the least: half a millionth, which is one.
        _sail_row("zai-org/GLM-98.5", _sail_rates("0.0000005", 0, 0.0000005)),
        # One that we have never sold, which has the default tier alone.
        {"id": "zai-org/GLM-97.3", "pricing_usd_per_million_tokens": {"asap": _sail_rates(1, 1e-05, 2.5)}},
    )], ("z-ai/glm-5.3", "zai-org/GLM-5.3"))
    assert sail.asked == ["https://api.sailresearch.com/v1/models"] == [result.fetched_url]
    assert result.prices == {
        "deepseek/deepseek-v4-flash-0731": ModelPrice(90_000, 180_000, prompt_cached_micro_per_m=20_000),
        "z-ai/glm-5.3": ModelPrice(980_000, 3_080_001, prompt_cached_micro_per_m=180_000),
        "z-ai/glm-97.2": ModelPrice(1_000_000_000, 1_000_000_000, prompt_cached_micro_per_m=0),
        "z-ai/glm-97.3": ModelPrice(1_000_000, 2_500_000, prompt_cached_micro_per_m=10),
        "z-ai/glm-97.4": ModelPrice(500_000, 500_000, prompt_cached_micro_per_m=500_000),
        "z-ai/glm-97.5": ModelPrice(90_001, 2_000_000, prompt_cached_micro_per_m=100),
        "z-ai/glm-97.6": ModelPrice(2_000_000, 3_000_000, prompt_cached_micro_per_m=1_000_000),
        "z-ai/glm-97.7": ModelPrice(90_001, 180_001, prompt_cached_micro_per_m=3),
        "z-ai/glm-97.8": ModelPrice(90_000, 180_000, prompt_cached_micro_per_m=2_500),
        "z-ai/glm-97.9": ModelPrice(4_000_000, 6_000_000, prompt_cached_micro_per_m=2_000_000),
        "z-ai/glm-98.1": ModelPrice(15_628, 15_628, prompt_cached_micro_per_m=15_628),
        "z-ai/glm-98.2": ModelPrice(15_628, 15_628, prompt_cached_micro_per_m=15_628),
        "z-ai/glm-98.3": ModelPrice(1_000_000, 2_000_000, prompt_cached_micro_per_m=0),
        "z-ai/glm-98.4": ModelPrice(2_000_000, 500_000, prompt_cached_micro_per_m=1_000_000),
        "z-ai/glm-98.5": ModelPrice(1, 1, prompt_cached_micro_per_m=0),
    }
    row = sail.catalog.discovered_rows["deepseek/deepseek-v4-flash-0731"]
    assert (row["upstream_id"], row["context_length"], row["max_output_tokens"], row["input_modalities"], row["output_modalities"]) == (
        "deepseek-ai/DeepSeek-V4-Flash-0731", 163_840, 4_096, ["text", "image"], ["text", "audio"])
    # What was not on sale is asked for once, by the name that a customer's request will have.
    assert sorted(sail.probed) == [("https://api.sailresearch.com/v1/chat/completions", name) for name in (
        "deepseek-ai/DeepSeek-V4-Flash-0731", *(f"zai-org/GLM-97.{n}" for n in range(2, 10)), *(f"zai-org/GLM-98.{n}" for n in range(1, 6)))]
    assert {model_id: row.get("routable") for model_id, row in sail.catalog.discovered_rows.items()} == {
        "deepseek/deepseek-v4-flash-0731": True, "z-ai/glm-5.3": None, **{f"z-ai/glm-97.{n}": True for n in range(2, 10)},
        **{f"z-ai/glm-98.{n}": True for n in range(1, 6)}}


def test_sail_next_list_changes_what_is_sold_at_every_rate(sail: _Sail) -> None:
    """Through the refresh's own steps to the snapshot, and to what a router reads."""
    listed = {"models": [{"id": model_id, "name": model_id, "context_length": 1_000, "endpoints": []}
                         for model_id in ("z-ai/glm-5.2", "deepseek/deepseek-v4-flash-0731")]}

    def published(*rows: dict[str, object]) -> tuple[dict[str, tuple[int | None, ...]], dict[str, dict[str, str]]]:
        result = sail.publish(list(rows))
        snapshot = refresh._merge_snapshot(
            listed, refresh._index_provider_prices({"sail_research": result}), set(), refresh._manifest_held_routes())
        routes = {row["id"]: row["endpoints"][0] for row in snapshot["models"] if len(row["endpoints"]) == 1}
        return sail.on_sale(), {model_id: {name: one["pricing"][name] for name in ("prompt", "input_cache_read", "completion")}
                                for model_id, one in routes.items()}

    # Whatever page the prices were read from before.
    sail.manifest.write_text('{"models": [], "pricing_source": "https://sailresearch.com/pricing"}', encoding="utf-8")
    other = _sail_row("deepseek-ai/DeepSeek-V4-Flash-0731", _SAIL_RATES)
    was = _paid(90_000, 20_000, 180_000), {"prompt": "0.00000009", "input_cache_read": "0.00000002", "completion": "0.00000018"}
    manifest, snapshot = published(_sail_row("zai-org/GLM-5.2", _sail_rates(0.98, 0.18, 3.08)), other)
    assert manifest == {"z-ai/glm-5.2": _paid(980_000, 180_000, 3_080_000), "deepseek/deepseek-v4-flash-0731": was[0]}
    assert json.loads(sail.manifest.read_text(encoding="utf-8"))["pricing_source"] == "https://api.sailresearch.com/v1/models"
    assert snapshot == {"z-ai/glm-5.2": {"prompt": "0.00000098", "input_cache_read": "0.00000018", "completion": "0.00000308"},
                        "deepseek/deepseek-v4-flash-0731": was[1]}
    manifest, snapshot = published(_sail_row("zai-org/GLM-5.2", _sail_rates(0.97, 0.19, 3.01)), other)
    assert sail.probed == []
    assert manifest == {"z-ai/glm-5.2": _paid(970_000, 190_000, 3_010_000), "deepseek/deepseek-v4-flash-0731": was[0]}
    assert snapshot == {"z-ai/glm-5.2": {"prompt": "0.00000097", "input_cache_read": "0.00000019", "completion": "0.00000301"},
                        "deepseek/deepseek-v4-flash-0731": was[1]}
    # The cache alone.
    manifest, snapshot = published(_sail_row("zai-org/GLM-5.2", _sail_rates(0.97, 0.2, 3.01)), other)
    assert manifest["z-ai/glm-5.2"] == _paid(970_000, 200_000, 3_010_000)
    assert snapshot["z-ai/glm-5.2"] == {"prompt": "0.00000097", "input_cache_read": "0.0000002", "completion": "0.00000301"}
    # One whose cache is free from the first costs a customer the least there is for it, and not what the
    # input does. (That a rate that was something is nothing now waits for a person: check_price_spike.py.)
    sail.manifest.write_text('{"models": []}', encoding="utf-8")
    manifest, snapshot = published(_sail_row("zai-org/GLM-5.2", _sail_rates(0.97, 0, 3.01)), other)
    assert manifest["z-ai/glm-5.2"] == (1_023_350, 10_000, 3_175_550)
    assert Decimal(snapshot["z-ai/glm-5.2"]["input_cache_read"]) == 0


def test_sail_new_model_is_sold_once_it_answers(sail: _Sail) -> None:
    """In its first list as in any other, and the others do not wait for it."""
    kept = [_sail_row(f"zai-org/GLM-97.{n}", _SAIL_RATES) for n in range(1, 4)]
    names = [f"z-ai/glm-97.{n}" for n in range(1, 4)]
    sail.manifest.write_text('{"models": []}', encoding="utf-8")
    for first in (True, False):
        if not first:
            sail.manifest.write_text('{"models": []}', encoding="utf-8")
            sail.publish(kept)
        new = "zai-org/GLM-5.2"
        for sail.refuses in (new, new, ""):
            sail.publish([_SAIL_GONE, *kept])
            assert new in [name for _url, name in sail.probed]
            assert sorted(sail.on_sale()) == (names if sail.refuses else ["z-ai/glm-5.2", *names])
            assert sail.models()["z-ai/glm-5.2"]["routable"] is not bool(sail.refuses)


# Sail's names that do not say our model's by the usual rule, by hand from its list.
_SAIL_NAMES = {
    "zai-org/GLM-5.2-FP8": "z-ai/glm-5.2",
    "deepseek/deepseek-v4-flash-0731": "deepseek/deepseek-v4-flash-0731",
    "moonshotai/Kimi-K2.6": "moonshotai/kimi-k2.6",
    "openai/gpt-oss-120b": "openai/gpt-oss-120b",
    "google/gemma-4-31B-it": "google/gemma-4-31b-it",
    "nvidia/Gemma-4-31B-IT-NVFP4": "google/gemma-4-31b-it-nvfp4",
}


def test_sail_names_are_the_models_that_they_say(sail: _Sail) -> None:
    """Each at its own price, also those of our models that differ in an ending alone."""
    assert set(sail_research.EXPLICIT_MODEL_MAP) == set(_SAIL_NAMES)
    names = {**_SAIL_NAMES, "zai-org/GLM-5.3": "z-ai/glm-5.3", "zai-org/GLM-5.3-Flash": "z-ai/glm-5.3-flash",
             "deepseek-ai/DeepSeek-V4.1-Flash-1017": "deepseek/deepseek-v4.1-flash-1017",
             "deepseek-ai/DeepSeek-V4.1-Flash-1214": "deepseek/deepseek-v4.1-flash-1214",
             # An ending that was reviewed for one model says nothing of the others, nor another ending of that one.
             "zai-org/GLM-5.3-FP8": "z-ai/glm-5.3-fp8", "zai-org/GLM-5.2-FP4": "z-ai/glm-5.2-fp4",
             "zai-org/GLM-5.3-Flash-FP8": "z-ai/glm-5.3-flash-fp8", "deepseek/deepseek-v4-flash-0731-FP8": "deepseek/deepseek-v4-flash-0731-fp8",
             "moonshotai/Kimi-K2.6-FP8": "moonshotai/kimi-k2.6-fp8", "google/gemma-4-31B": "google/gemma-4-31b",
             # Nor is a name with another sign in it the one without.
             "zai-org/GLM_5.3": "z-ai/glm_5.3", "zai-org/GLM-5-3": "z-ai/glm-5-3", "deepseek-ai/DeepSeek_V4-Flash-0731": "deepseek/deepseek_v4-flash-0731",
             "nvidia/Gemma-4-31B-IT": "nvidia/gemma-4-31b-it", "nvidia/Gemma-4-26B-IT-NVFP4": "nvidia/gemma-4-26b-it-nvfp4"}
    sail.manifest.write_text('{"models": []}', encoding="utf-8")
    # What each is called beside its ID is another one's ID, which says what is shown and nothing else.
    # The last one's is nobody's, so that the test requests can't be the same ones by those names.
    called = dict(zip(names, [*list(names)[1:], "Sail's newest"], strict=True))
    result = sail.publish([_sail_row(name, _sail_rates(n, n / 10, 2 * n), name=called[name]) for n, name in enumerate(names, 1)])
    assert result.prices == {model_id: ModelPrice(n * 1_000_000, 2 * n * 1_000_000, prompt_cached_micro_per_m=n * 100_000)
                             for n, model_id in enumerate(names.values(), 1)}
    # Sail retired one of them on November 19, and a router sells it no more whatever the list has.
    assert sail.on_sale() == {model_id: _paid(n * 1_000_000, n * 100_000, 2 * n * 1_000_000)
                              for n, model_id in enumerate(names.values(), 1) if model_id != "openai/gpt-oss-120b"}
    assert {model_id: (row["upstream_id"], row["display_name"]) for model_id, row in sail.models().items()} == {
        model_id: (name, called[name]) for name, model_id in names.items()}
    assert sorted(name for _url, name in sail.probed) == sorted(names)


@pytest.mark.parametrize("order", [1, -1])
@pytest.mark.parametrize(("model_id", "names"), [
    # As the catalog's list of equal models has it.
    ("deepseek/deepseek-v4.1-flash-1214", ("deepseek-ai/DeepSeek-V4.1-Flash-1214", "deepseek-ai/DeepSeek-V4-1-Flash-1214")),
    # And as the names have it that a customer's request may give a model.
    ("amazon/ergo", ("Amazon-FMR/Ergo", "amazon/ergo-1.0")),
    ("mistralai/mistral-large-4", ("mistralai/Mistral-Large-4", "mistralai/Mistral-Large-4-0")),
    # And as its publisher is called, also with an ending that was reviewed.
    ("z-ai/glm-5.2", ("zai-org/GLM-5.2-FP8", "z-ai/GLM-5.2-FP8")), ("z-ai/glm-5.2", ("zhipuai/glm-5.2-fp8", "zai-org/GLM-5.2")),
    ("z-ai/glm-5.3", ("zai-org/GLM-5.3", "zai/GLM-5.3")),
    ("deepseek/deepseek-v4-flash-0731", ("deepseek/deepseek-v4-flash-0731", "deepseek-ai/DeepSeek-V4-Flash-0731")),
])
def test_sail_two_reviewed_names_of_a_model_are_one(sail: _Sail, model_id: str, names: tuple[str, str], order: int) -> None:
    """One route, and no two prices, and sold on by the one that stays."""
    names = names[::order]
    # Half a millionth of a dollar apart too, whichever is a number and whichever text.
    for near in ((0.09, 0.1), ("0.0156275", "0.015627"), (0.0156275, 0.015627), ("0.0156275", 0.015627)):
        for published in ((), ((model_id, names[0]),), ((model_id, names[1]),)):
            sail.refuses_list("conflicting prices for one model", [
                _sail_row(name, _sail_rates(rate, 0, 1)) for name, rate in zip(names, near, strict=True)], *published)
    kept = [_sail_row(f"zai-org/GLM-97.{n}", _SAIL_RATES) for n in range(1, 4)]
    sail.manifest.write_text('{"models": []}', encoding="utf-8")
    sail.publish([*kept, *(_sail_row(name, _SAIL_RATES) for name in names)])
    assert len(sail.on_sale()) == 4 and sail.routes()[model_id][1].upstream_id == names[0]
    for _refresh in range(2):
        sail.publish([*kept, _sail_row(names[1], _sail_rates(0.1, 0.03, 0.2))])
        assert len(sail.on_sale()) == 4 and sail.on_sale()[model_id] == _paid(100_000, 30_000, 200_000)
        assert sail.routes()[model_id][1].upstream_id == names[1]


def test_sail_first_list_needs_no_manifest_and_an_entry_may_be_there_twice(sail: _Sail) -> None:
    assert not sail.manifest.exists()
    for _refresh in range(2):
        sail.publish([_SAIL_GONE, dict(reversed(_SAIL_GONE.items())), _sail_row("zai-org/GLM-5.3", _SAIL_RATES)])
        assert sail.on_sale() == dict.fromkeys(("z-ai/glm-5.2", "z-ai/glm-5.3"), _paid(90_000, 20_000, 180_000))


@pytest.mark.parametrize("takes", [{}, {"input_modalities": ["image"]}, {"input_modalities": ["audio", "video"]}])
@pytest.mark.parametrize("gives", [["text"], ["Text"], ["AUDIO", "TEXT"]])
def test_sail_text_is_text_in_any_case(sail: _Sail, gives: list[str], takes: dict[str, object]) -> None:
    """What a model gives, whatever it takes."""
    for _refresh in range(2):
        sail.publish([_sail_row("zai-org/GLM-5.2", _SAIL_RATES, output_modalities=gives, **takes)])
        assert sail.on_sale() == {"z-ai/glm-5.2": _paid(90_000, 20_000, 180_000)}
        assert sail.models()["z-ai/glm-5.2"]["input_modalities"] == takes.get("input_modalities", ["text"])


@pytest.mark.parametrize("takes", [["text"], ["image"], ["text", "image"], ["image", "audio"], ["IMAGE", "Text", "video"]])
def test_sail_offer_is_asked_only_what_it_takes(sail: _Sail, takes: list[str]) -> None:
    """Of text and pictures, which are what a router tells apart: no text to one that takes pictures alone."""
    said = {kind.casefold() for kind in takes}
    for _refresh in range(2):
        sail.publish([_sail_row("zai-org/GLM-5.2", _SAIL_RATES, input_modalities=takes, output_modalities=["text"])])
        assert {str(kind).casefold() for kind in cast(list[str], sail.models()["z-ai/glm-5.2"]["input_modalities"])} == said
        model, one = sail.routes()["z-ai/glm-5.2"]
        assert set(one.input_modalities) == set(model.input_modalities) == said & {"text", "image"}
        for asked in (["text"], ["image"], ["text", "image"]):
            assert routing.endpoint_supports_input_modalities(one, frozenset(asked)) == (set(asked) <= said)


@pytest.mark.parametrize("name", ["context_length", "max_context_length", "context_window"])
def test_sail_limits_are_read_by_each_of_their_names(sail: _Sail, name: str) -> None:
    sail.fetch([_sail_row("zai-org/GLM-5.3", _SAIL_RATES, **{name: 163_840})])
    assert sail.catalog.discovered_rows["z-ai/glm-5.3"]["context_length"] == 163_840


def test_sail_offers_keep_the_days_that_they_were_made(sail: _Sail) -> None:
    """To the manifest, also as the next list has them. One that is called nothing goes by its ID."""
    sail.manifest.write_text('{"models": []}', encoding="utf-8")
    for days in ((1_790_000_000, 1_795_000_000), (1_791_000_000, 1_796_000_000)):
        sail.publish([_sail_row(f"zai-org/GLM-97.{n}", _SAIL_RATES, created=day) for n, day in enumerate(days)])
        assert {model_id: (row["created"], row["display_name"]) for model_id, row in sail.models().items()} == {
            f"z-ai/glm-97.{n}": (day, f"zai-org/GLM-97.{n}") for n, day in enumerate(days)}


def test_sail_offers_keep_their_own_limits_and_kinds(sail: _Sail) -> None:
    """To the manifest and to what a router says of each, also of those that cost
    the same, and by each name of a limit. Of the kinds a router has those it can carry."""
    def published(*rows: dict[str, object]) -> dict[str, tuple[object, ...]]:
        sail.publish([_sail_row(f"zai-org/GLM-97.{n}", _SAIL_RATES, **row) for n, row in enumerate(rows)])
        manifest, routes = sail.models(), sail.routes()
        assert manifest.keys() == routes.keys()
        for model_id, (_model, one) in routes.items():
            row = manifest[model_id]
            assert (row["context_length"], row["max_output_tokens"]) == (one.context_length, one.max_completion_tokens)
        return {model_id: (one.context_length, one.max_completion_tokens, manifest[model_id].get("input_modalities"),
                           manifest[model_id].get("output_modalities"), model.input_modalities)
                for model_id, (model, one) in routes.items()}

    sail.manifest.write_text('{"models": []}', encoding="utf-8")
    # A limit as text, and kinds that it leaves open, which are text.
    assert published({"context_window": "64000", "max_output_length": "4000", "input_modalities": None, "output_modalities": None}) == {
        "z-ai/glm-97.0": (64_000, 4_000, ["text"], ["text"], ("text",))}
    film = {"input_modalities": ["text", "image", "video"], "output_modalities": ["text", "audio"]}
    text = {"input_modalities": ["text"], "output_modalities": ["text"]}
    assert published(
        {"context_window": 64_000, "max_output_length": 4_000, **film}, {"context_length": 128_000, "max_completion_tokens": 8_000, **text},
        {"max_context_length": 32_000, "max_output_tokens": 2_000, "input_modalities": ["text", "image"], "output_modalities": ["text"]},
    ) == {
        "z-ai/glm-97.0": (64_000, 4_000, ["text", "image", "video"], ["text", "audio"], ("text", "image")),
        "z-ai/glm-97.1": (128_000, 8_000, ["text"], ["text"], ("text",)),
        "z-ai/glm-97.2": (32_000, 2_000, ["text", "image"], ["text"], ("text", "image")),
    }
    # And as the next list has them.
    assert published({"context_window": 65_000, "max_output_length": 5_000, **text},
                     {"context_length": 129_000, "max_completion_tokens": 9_000, **film}, {"context_window": 33_000, "max_output_tokens": 3_000, **text},
                     ) == {
        "z-ai/glm-97.0": (65_000, 5_000, ["text"], ["text"], ("text",)),
        "z-ai/glm-97.1": (129_000, 9_000, ["text", "image", "video"], ["text", "audio"], ("text", "image")),
        "z-ai/glm-97.2": (33_000, 3_000, ["text"], ["text"], ("text",)),
    }
    # Of a limit that it has by several names, one name's, as of any provider's list:
    # by which one, and not by which is more, or is there first.
    names = (("context_length", "max_context_length", "context_window"), ("max_output_tokens", "max_output_length", "max_completion_tokens"))
    for places in ((0, 1, 2), (0, 1), (0, 2), (1, 2)):
        for sizes in (1, 2, 3), (3, 2, 1):
            for order in (1, -1):
                said = [{name[place]: size * unit for place, size in list(zip(places, sizes, strict=False))[::order]}
                        for name, unit in zip(names, (8_192, 1_024), strict=True)]
                sail.manifest.write_text('{"models": []}', encoding="utf-8")
                assert published({**said[0], **said[1]}) == {
                    "z-ai/glm-97.0": (sizes[0] * 8_192, sizes[0] * 1_024, ["text"], ["text"], ("text",))}


@pytest.mark.parametrize("native_id", sorted(_SAIL_NAMES))
@pytest.mark.parametrize("written", [str.title, str.upper, str.swapcase])
def test_sail_name_in_another_case_is_the_same_model(sail: _Sail, native_id: str, written: Callable[[str], str]) -> None:
    """Of which there is one route, at one price, and which is asked for as Sail writes it."""
    model_id, again = _SAIL_NAMES[native_id], written(native_id)
    for rows in ((native_id, again), (again, native_id)):
        for published in ((), ((model_id, native_id),)):
            sail.refuses_list("conflicting prices for one model", [
                _sail_row(name, _sail_rates(0.09, 0.02, 0.18 + n)) for n, name in enumerate(rows)], *published)
        sail.manifest.write_text('{"models": []}', encoding="utf-8")
        sail.publish([_sail_row(name, _SAIL_RATES) for name in rows])
        [row] = sail.models().values()
        assert (row["id"], row["routable"], row["output_token_price_per_m"]) == (model_id, True, 180_000)
        assert [name for _url, name in sail.probed] == [rows[0]] == [row["upstream_id"]]


@pytest.mark.parametrize("slow", [
    *({"pricing_usd_per_million_tokens": {"flex": _SAIL_FLEX, **none}} for none in ({}, {"asap": None}, {"balanced": None})),
    # Or at none that has a price.
    *({"pricing_usd_per_million_tokens": none} for none in ({}, {"asap": None}, dict.fromkeys(("asap", "balanced", "flex")))),
    # Or as another kind of model altogether, whatever it costs then.
    *({"input_modalities": takes, "output_modalities": gives} for takes in (["text"], ["TEXT", "audio"], None)
      for gives in (["audio"], ["image", "video"])),
    *({"output_modalities": ["audio"], **prices} for prices in (
        {}, {"pricing_usd_per_million_tokens": {"flex": _SAIL_FLEX}}, {"pricing_usd_per_million_tokens": {"asap": _SAIL_RATES}},
        {"pricing_usd_per_million_tokens": {"asap": {"minute": 1}}})),
])
@pytest.mark.parametrize("then", ["zai-org/GLM-5.2", "Z-AI/glm-5.2-fp8"])
def test_sail_model_without_our_tier_or_text_leaves_sale_at_once(sail: _Sail, slow: dict[str, object], then: str) -> None:
    """A request of ours would be of a tier that Sail does not sell it at, or get no
    text, by whichever name. One that is not in the list at all may be back in the next."""
    kept = [_sail_row(f"zai-org/GLM-97.{n}", _SAIL_RATES) for n in range(1, 4)]
    names = [str(row["id"]).replace("zai-org", "z-ai").casefold() for row in kept]
    slow = {**_SAIL_OTHERS, **slow}  # Which have a price of the default tier, and are none that we charge by.
    sail.manifest.write_text('{"models": []}', encoding="utf-8")
    now, gone, never = (f"zai-org/GLM-5.{n}" for n in (2, 3, 4))
    sail.publish([*kept, _sail_row(now, _SAIL_RATES), _sail_row(gone, _SAIL_RATES)])
    assert sorted(sail.on_sale()) == ["z-ai/glm-5.2", "z-ai/glm-5.3", *names]
    sail.publish([*kept, {"id": then, **slow}, {"id": never, **slow}])
    assert sorted(sail.on_sale()) == ["z-ai/glm-5.3", *names] and "z-ai/glm-5.4" not in sail.models()
    sail.publish([*kept, {"id": now, **slow}])
    assert sorted(sail.on_sale()) == names
    # As is one whose row does not say that it is on sale.
    sail.publish([*kept, _sail_row(now, _SAIL_RATES)])
    document = json.loads(sail.manifest.read_text(encoding="utf-8"))
    for row in document["models"]:
        assert row.pop("routable") is (row["id"] != "z-ai/glm-5.3")
    document["models"] = [row for row in document["models"] if row["id"] != "z-ai/glm-5.3"]
    sail.manifest.write_text(json.dumps(document), encoding="utf-8")
    assert sorted(sail.on_sale()) == ["z-ai/glm-5.2", *names]
    sail.publish([*kept, {"id": now, **slow}])
    assert sorted(sail.on_sale()) == names
    # Each is asked before it is sold again, and one that fails is not.
    sail.refuses = gone
    sail.publish([*kept, _sail_row(now, _SAIL_RATES), _sail_row(gone, _SAIL_RATES)])
    assert sorted(name for _url, name in sail.probed) == [now, gone]
    assert sorted(sail.on_sale()) == ["z-ai/glm-5.2", *names]
    # The one that is back in the very next list is asked too.
    sail.publish([*kept, {"id": now, **slow}])
    assert sorted(sail.on_sale()) == names
    sail.publish([*kept, _sail_row(now, _SAIL_RATES)])
    assert [name for _url, name in sail.probed] == [now] and "z-ai/glm-5.2" in sail.on_sale()
    # With another offer of it that has our tier, it is still sold.
    sail.publish([*kept, {"id": now, **slow}, _sail_row(f"{now}-FP8", _SAIL_RATES)])
    assert "z-ai/glm-5.2" in sail.on_sale() and sail.models()["z-ai/glm-5.2"]["upstream_id"] == f"{now}-FP8"


@pytest.mark.parametrize("without", [
    {}, {"pricing_usd_per_million_tokens": None}, _SAIL_OTHERS, {**_SAIL_OTHERS, "pricing_usd_per_million_tokens": None}, None])
def test_sail_model_without_a_price_or_out_of_the_list_leaves_sale_at_the_second(
    sail: _Sail, without: dict[str, object] | None,
) -> None:
    """At its last price until then. With one again before that it is sold on, at the new one."""
    kept = [_sail_row(f"zai-org/GLM-97.{n}", _SAIL_RATES) for n in range(1, 4)]
    silent = kept if without is None else [*kept, {"id": "zai-org/GLM-5.3", **without}]
    sail.manifest.write_text('{"models": []}', encoding="utf-8")
    sail.publish([*kept, _sail_row("zai-org/GLM-5.3", _SAIL_RATES)])
    sail.publish(silent)
    assert sail.on_sale()["z-ai/glm-5.3"] == _paid(90_000, 20_000, 180_000)
    sail.publish([*kept, _sail_row("zai-org/GLM-5.3", _sail_rates(0.1, 0.03, 0.2))])
    assert sail.on_sale()["z-ai/glm-5.3"] == _paid(100_000, 30_000, 200_000)
    sail.publish(silent)
    assert sail.on_sale()["z-ai/glm-5.3"] == _paid(100_000, 30_000, 200_000)
    sail.publish(silent)
    assert "z-ai/glm-5.3" not in sail.on_sale() and len(sail.on_sale()) == 3
    # Its row stays, held. Back with a price it is asked in each list until it
    # answers, also after one that it was not in, and is not sold before that.
    back = [*kept, _sail_row("zai-org/GLM-5.3", _sail_rates(0.11, 0.04, 0.22))]
    assert sail.models()["z-ai/glm-5.3"]["routable"] is False
    for rows in (back, back, silent, back, silent, silent, back):
        sail.refuses = "zai-org/GLM-5.3"
        sail.publish(rows)
        row = sail.models()["z-ai/glm-5.3"]
        assert "z-ai/glm-5.3" not in sail.on_sale() and len(sail.on_sale()) == 3
        if rows is back:
            assert [name for _url, name in sail.probed] == ["zai-org/GLM-5.3"]
            assert (row["routable"], row["routable_reason"]) == (False, "provider-canary-failed")
    sail.refuses = ""
    sail.publish(back)
    assert [name for _url, name in sail.probed] == ["zai-org/GLM-5.3"]
    assert sail.on_sale()["z-ai/glm-5.3"] == _paid(110_000, 40_000, 220_000)
    sail.publish(back)
    assert sail.probed == []


@pytest.mark.parametrize("name", ["zai-org/GLM-5.2-FP8", "z-ai/GLM-5.2-FP8", "zai-org/glm-5.2", "z-ai/GLM-5.2"])
def test_sail_offer_by_another_name_is_sold_at_its_own_price(sail: _Sail, name: str) -> None:
    """And its own name, limits, kinds and canary, in the refresh that finds it."""
    other = _sail_row("zai-org/GLM-5.3", _SAIL_RATES)
    sail.manifest.write_text('{"models": []}', encoding="utf-8")
    sail.publish([other, _sail_row("zai-org/GLM-5.2", _sail_rates(0.98, 0.18, 3.08), context_window=1_000,
                                   input_modalities=["text", "image"], output_modalities=["text"])])
    assert sail.routes()["z-ai/glm-5.2"][0].input_modalities == ("text", "image")
    sail.publish([other, _sail_row(name, _sail_rates(0.8, 0.16, 3), context_window=2_000,
                                   input_modalities=["text"], output_modalities=["text", "audio"])])
    assert sail.on_sale() == {"z-ai/glm-5.3": _paid(90_000, 20_000, 180_000), "z-ai/glm-5.2": _paid(800_000, 160_000, 3_000_000)}
    row = sail.models()["z-ai/glm-5.2"]
    assert (row["upstream_id"], row["context_length"]) == (name, 2_000) and [asked for _url, asked in sail.probed] == [name]
    assert (row["input_modalities"], row["output_modalities"]) == (["text"], ["text", "audio"])
    assert sail.routes()["z-ai/glm-5.2"][0].input_modalities == ("text",)


def test_sail_renamed_offer_at_the_same_price_is_sold_once_it_answers(sail: _Sail) -> None:
    """Beside others that are well. That it was sold by its old name, at every one of these rates, says nothing of the new one."""
    kept = [_sail_row(f"zai-org/GLM-97.{n}", _SAIL_RATES) for n in range(1, 4)]
    sail.manifest.write_text('{"models": []}', encoding="utf-8")
    sail.publish([*kept, _SAIL_GONE])
    assert len(before := sail.on_sale()) == 4
    renamed = "zai-org/GLM-5.2-FP8"
    for sail.refuses in (renamed, renamed, ""):
        sail.publish([*kept, _sail_row(renamed, _SAIL_RATES)])
        assert [name for _url, name in sail.probed] == [renamed]
        assert sail.on_sale() == ({name: paid for name, paid in before.items() if name != "z-ai/glm-5.2"} if sail.refuses else before)
    assert sail.routes()["z-ai/glm-5.2"][1].upstream_id == renamed


def test_sail_model_taken_off_sale_by_hand_stays_so_at_other_tiers(sail: _Sail) -> None:
    """Its hold says why, and the end of its price does not say it another way."""
    names = [f"zai-org/GLM-97.{n}" for n in range(1, 5)]
    sail.manifest.write_text('{"models": []}', encoding="utf-8")
    sail.publish([_sail_row(name, _SAIL_RATES) for name in names])
    book = json.loads(sail.manifest.read_text(encoding="utf-8"))
    [held] = [row for row in book["models"] if row["id"] == "z-ai/glm-97.4"]
    held.update(routable=False, routable_reason="operator-hold")
    sail.manifest.write_text(json.dumps(book), encoding="utf-8")
    slow = {"id": names[3], **_SAIL_OTHERS, "pricing_usd_per_million_tokens": {"flex": _SAIL_FLEX}}
    sail.publish([*(_sail_row(name, _SAIL_RATES) for name in names[:3]), slow])
    row = sail.models()["z-ai/glm-97.4"]
    assert (row["routable"], row["routable_reason"]) == (False, "operator-hold")


# What else a list may call a rate, which is a guess until a person has seen it.
_SAIL_AXES = {
    "input": ("prompt", "input_tokens", "prompt_tokens", "uncached_input", "Input"),
    "cached_input": ("cached", "cache", "cache_read", "input_cache_read", "cached_prompt", "cached_input_tokens", "Cached_Input"),
    "output": ("completion", "output_tokens", "completion_tokens", "generated", "Output"),
}


# A row that has no price of the default tier.
_SAIL_WITHOUT: list[dict[str, object]] = [
    {}, {"pricing_usd_per_million_tokens": None}, {"pricing_usd_per_million_tokens": {}},
    {"pricing_usd_per_million_tokens": {"flex": _SAIL_FLEX}}, {"pricing_usd_per_million_tokens": dict.fromkeys(("asap", "balanced", "flex"))},
    {"pricing_usd_per_million_tokens": {"asap": None, "balanced": None, "flex": _SAIL_FLEX}},
]


@pytest.mark.parametrize("others", [{}, _SAIL_OTHERS])
@pytest.mark.parametrize("without", _SAIL_WITHOUT)
@pytest.mark.parametrize("last", [True, False])
def test_sail_offer_without_the_default_tier_is_not_sold(
    sail: _Sail, without: dict[str, object], others: dict[str, object], last: bool,
) -> None:
    """Nor does it lend its name or its limits to the same model's other offer."""
    without = {**others, **without}
    priced = _sail_row("zai-org/GLM-5.2", _SAIL_RATES, context_window=1_000)
    rows = [{"id": "Qwen/Qwen3.6-35B-A3B", **without}, {"id": "zai-org/GLM-5.2-FP8", "context_window": 2_000, **without}]
    result = sail.fetch([priced, *rows] if last else [*rows, priced])
    assert result.prices == {"z-ai/glm-5.2": ModelPrice(90_000, 180_000, prompt_cached_micro_per_m=20_000)}
    [row] = sail.catalog.discovered_rows.values()
    assert (row["upstream_id"], row["context_length"], row["routable"]) == ("zai-org/GLM-5.2", 1_000, True)
    assert [name for _url, name in sail.probed] == ["zai-org/GLM-5.2"]


@pytest.mark.parametrize("prices", [
    # An axis that is missing, no number, nothing, or below it.
    *({"asap": {**_SAIL_RATES, axis: value}} for axis in _SAIL_RATES
      for value in (None, "", "$0.09", " 0.09", "0.09 ", "0.09\n", "1.", ".09", "0,09", "\u0661", "+0.09", "0.0_9", "9e1", "9e+1", "NaN", "Infinity", float("nan"), True, -0.01, "-0.01", [0.09])),
    *({"asap": {key: value for key, value in _SAIL_RATES.items() if key != axis}} for axis in _SAIL_RATES),
    # Or that is there by another name, alone or beside its own that says nothing.
    *({"asap": {**{key: value for key, value in _SAIL_RATES.items() if key != axis}, **nothing, other: _SAIL_RATES[axis]}}
      for axis, names in _SAIL_AXES.items() for other in names for nothing in ({}, {axis: None})),
    *({"asap": {**_SAIL_RATES, axis: value}} for axis in ("input", "output") for value in (0, "0.0", 0.0000001, "0.000000499", 0.000000499)),
    # Also where a free cache is no reason of its own.
    {"asap": _sail_rates(0, 0, 0.18)}, {"asap": _sail_rates(0, 0, 0)}, {"asap": _sail_rates(0.000000499, 0, 0.18)}, {"asap": _sail_rates("0.000000499", 0, 0.18)},
    # A cache that costs more than none.
    {"asap": _sail_rates(0.09, 0.090001, 0.18)}, {"asap": _sail_rates(0.09, 20_000, 0.18)},
    # A rate above any that is sold.
    {"asap": _sail_rates("1000.000001", 0.02, 0.18)}, {"asap": _sail_rates(0.09, 0.02, 1000.000001)},
    # No tiers, or none that we know the meaning of.
    _SAIL_RATES, *({name: _SAIL_RATES, **more} for name in ("default", "balanced", "standard", "ASAP", "asap ") for more in ({}, {"flex": _SAIL_FLEX}, {"asap": None})),
    {"asap": 0.09}, {"asap": []}, {"asap": ""},
    # Nor is the slowest one's a price, alone or not, if it cannot be read.
    *({**asap, "flex": flex} for asap in ({}, {"asap": _SAIL_RATES}) for flex in (
        0.09, {}, {"input": "bad"}, *({name: rate for name, rate in _SAIL_FLEX.items() if name != axis} for axis in _SAIL_FLEX),
        *({**{name: rate for name, rate in _SAIL_FLEX.items() if name != axis}, other: _SAIL_FLEX[axis]}
          for axis, names in _SAIL_AXES.items() for other in names),
        _sail_rates("bad", 0.02, 0.18), _sail_rates(0.09, 0.02, "bad"), _sail_rates(0.09, 0.02, 0), _sail_rates(1001, 0.02, 0.18), _sail_rates(0.09, 0.02, 1001),
        _sail_rates(0.09, None, 0.18), _sail_rates(0.09, "bad", 0.18), _sail_rates(0.09, 0.090001, 0.18))),
    {"flex": _SAIL_FLEX, "more": {}},
    [_SAIL_RATES], [], 0.09, 0, "", False,
])
@pytest.mark.parametrize("others", [{}, {"flex": _SAIL_FLEX, "balanced": _SAIL_BALANCED, "standard": _SAIL_STANDARD}])
def test_sail_malformed_prices_hold_the_whole_list(sail: _Sail, prices: object, others: dict[str, object]) -> None:
    """Whatever stands beside them, in the row and in the list, before them or
    after: also an offer of the same model that can be read."""
    if isinstance(prices, dict) and "asap" in prices:
        prices = {**others, **prices}
    malformed = "zai-org/GLM-5.2-FP8"
    bad = {"id": malformed, **_SAIL_OTHERS, "pricing_usd_per_million_tokens": prices}
    for model_id, other in (("z-ai/glm-5.3", "zai-org/GLM-5.3"), ("z-ai/glm-5.2", "zai-org/GLM-5.2")):
        good = _sail_row(other, _SAIL_RATES)
        for rows in ([good, bad], [bad, good]):
            # With neither on sale, with the one that can be read, and with the one that cannot.
            for published in ((), ((model_id, other),), (("z-ai/glm-5.2", malformed),)):
                sail.refuses_list(f"malformed prices of entry {rows.index(bad) + 1} ", rows, *published)


_SAIL_THERE = _sail_row("zai-org/GLM-5.4", _SAIL_RATES, max_output_tokens=1, context_window=32_000,
                        input_modalities=["text"], output_modalities=["text"])


@pytest.mark.parametrize("entry", [
    None, 7, "zai-org/GLM-5.2", [_SAIL_GONE], [], {}, {**_SAIL_GONE, "id": None}, {**_SAIL_GONE, "id": ""}, {**_SAIL_GONE, "id": " "},
    {**_SAIL_GONE, "id": 7}, {**_SAIL_GONE, "id": ["zai-org/GLM-5.2"]}, {"name": "zai-org/GLM-5.2"},
    {"id": None, "pricing_usd_per_million_tokens": {"flex": _SAIL_FLEX}}, {"id": None, "output_modalities": ["audio"]},
    # Or whose kinds are no names: it may give text, and it may not.
    *({**_SAIL_GONE, f"{way}_modalities": kinds} for way in ("input", "output") for kinds in (
        [None], "audio", "text", "", [], {}, {"text": True}, [""], [" text"], ["text", None], [["text"]], ["text,audio"], 0, True)),
    {"id": "zai-org/GLM-5.2", "output_modalities": [None]},
    # Or that says something else of one that is there already, in one thing, whatever it is.
    *({**_SAIL_THERE, **other} for other in (
        {"context_window": 64_000}, {"context_window": None}, {"input_modalities": ["text", "image"]}, {"output_modalities": ["text", "audio"]},
        {"pricing_usd_per_million_tokens": None}, {"pricing_usd_per_million_tokens": {"flex": _SAIL_FLEX}},
        {"pricing_usd_per_million_tokens": {"asap": _SAIL_RATES}}, {"pricing": None}, {"note": "new"}, {"max_output_tokens": 2},
        # Of which Python has these two for the same.
        {"max_output_tokens": True}, {"max_output_tokens": 1.0})),
    *({name: said for name, said in _SAIL_THERE.items() if name != left_out} for left_out in _SAIL_THERE if left_out != "id"),
])
@pytest.mark.parametrize("at", [0, 1, 2])
def test_sail_entry_that_is_no_model_holds_the_whole_list(sail: _Sail, entry: object, at: int) -> None:
    """It may be one that is on sale, and what the others cost now waits with it."""
    rows: list[object] = [_sail_row("zai-org/GLM-5.3", _sail_rates(0.1, 0.02, 0.18)), _SAIL_THERE]
    rows.insert(at, entry)
    sail.refuses_list("malformed model list", rows, *((f"z-ai/glm-5.{n}", f"zai-org/GLM-5.{n}") for n in (2, 3, 4)))


@pytest.mark.parametrize("payload", [None, [], [_SAIL_GONE], {}, {"data": None}, {"data": {"0": _SAIL_GONE}}, {"models": [_SAIL_GONE]}, "data",
                                    {"data": [_SAIL_GONE]}, {"object": "list"}, {"object": "list", "data": None}])
def test_sail_answer_that_is_no_list_holds_what_was_published(sail: _Sail, payload: object) -> None:
    sail.serve = lambda _request: httpx.Response(200, content=json.dumps(payload))
    sail.refuses_list("malformed model list", [], ("z-ai/glm-5.2", "zai-org/GLM-5.2"))


@pytest.mark.parametrize("part", [
    {"status": 206}, {"status": 201},
    *({"headers": {"link": link}} for link in ('</v1/models?page=2>; rel="next"', '<>; rel="ne\\xt"', '</logo>; rel="icon"', "nonsense", "")),
    *({"headers": {name: said}} for name, said in (
        ("X-Next-Page", "2"), ("x-next-page", ""), ("Next-Page", "2"), ("X-Page", "1"), ("X-Total-Pages", "2"), ("Content-Range", "items 0-9/11"),
        ("X-TOTAL-COUNT", "11"), ("X-Total", "11"), ("X-Next-Cursor", "a"), ("X-Has-More", "true"), ("X-Ms-Continuation", "a"), ("X-Pagination", "{}"),
        ("X-Offset", "10"), ("X-Pages", "2"), ("X-Next", "2"), ("X-Cursor", "a"),
        # In one word, or in one with a line under it.
        ("X-NextPageToken", "a"), ("X-HasMore", "true"), ("X-Next_Cursor", "a"), ("X-TotalCount", "11"), ("total_count", "11"), ("X-PerPage", "10"),
        ("X-Paging", "a"), ("NextToken", "a"), ("ContinuationToken", "a"), ("X-ContentRange", "0-9/11"), ("Links", "a"),
        # Or that says in a word that it is one.
        ("X-Results-Truncated", "true"), ("X-Truncation", "a"), ("X-Partial-Results", "true"), ("X-Result-Subset", "1"), ("X-Incomplete", "1"),
        ("X-Omitted-Models", "1"), ("X-Remainder", "1"))),
    *({name: "/v1/models?page=2"} for name in ("next", "next_url", "next_page_url")), {"next": {"href": None}}, {"links": {"next": None}},
    {"next_cursor": "2"}, {"last_id": "zai-org/GLM-5.3"}, {"has_more": True}, {"has_more": "false"}, {"has_more": 0}, {"has_more": 0.0}, {"hasMore": True},
    # Also what is no more than a no: of the last page, or of the whole.
    *({name: False} for name in ("is_last", "last_page", "complete", "hasMore")), {"has_more": False, "is_last": False}, {"page": 0}, {"page": 1}, {"next_page": 2}, {"total_pages": 2},
    {"total": 1}, {"total_count": "1"}, {"pagination": {"page": 1, "total_pages": 1}}, {"note": "and more"},
    {"object": "page"}, {"object": None}, {"object": ["list"]},
])
def test_sail_answer_that_may_be_part_of_a_list_holds_what_was_published(sail: _Sail, part: dict[str, Any]) -> None:
    """Sail's list has no pages. What one lacks is not gone, and what it has waits with it."""
    sail.serve = lambda _request: sail.answer(sail.rows, **part)
    sail.refuses_list("part of the list|malformed model list", [_sail_row("zai-org/GLM-5.3", _SAIL_RATES)],
                      ("z-ai/glm-5.2", "zai-org/GLM-5.2"), ("z-ai/glm-5.3", "zai-org/GLM-5.3"), error=Exception)


def test_sail_whole_list_may_say_that_there_is_no_more(sail: _Sail) -> None:
    sail.serve = lambda _request: sail.answer(sail.rows, has_more=False, next=None, next_cursor="", pagination={}, links=[])
    assert list(sail.fetch([_SAIL_GONE]).prices) == ["z-ai/glm-5.2"]


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("to", ["?page=1", "/v1/models/", "https://api.sailresearch.com/v2/models"])
def test_sail_list_at_another_address_is_not_read(sail: _Sail, status: int, to: str) -> None:
    """The first answer may have said that there is more."""
    sail.serve = lambda _request: sail.answer([], status, {"Location": to})
    sail.refuses_list(str(status), [_SAIL_GONE], ("z-ai/glm-5.2", "zai-org/GLM-5.2"), error=httpx.HTTPStatusError)


_ACME = "acme-internal/Secret-7"


@pytest.mark.parametrize(("why", "rows", "more"), [
    ("it has another field", [_SAIL_GONE], {"acme_secret_tier": "acme"}),
    ("entry 2 has no name", [_sail_row(_ACME, _SAIL_RATES), {"name": _ACME}], {}),
    ("the kinds of entry 1", [{**_sail_row(_ACME, _SAIL_RATES), "output_modalities": ["acme secret"]}], {}),
    ("entry 2 is another's by its name", [_sail_row(_ACME, _SAIL_RATES), _sail_row(_ACME, _SAIL_RATES, note="acme")], {}),
    ("malformed prices of entry 2 ", [_SAIL_GONE, _sail_row(_ACME, _sail_rates("acme", 0.02, 0.18))], {}),
    ("malformed prices of entry 1 ", [{"id": _ACME, "pricing_usd_per_million_tokens": {"acme-secret": _SAIL_RATES}}], {}),
    ("malformed prices of entry 1 ", [{"id": _ACME, "pricing_usd_per_million_tokens": "acme"}], {}),
    ("no model that we can name (entry 2)", [_SAIL_GONE, _sail_row(f"{_ACME}:acme", _SAIL_RATES)], {}),
    ("conflicting prices for one model (entry 2)", [_sail_row(_ACME, _SAIL_RATES), _sail_row(_ACME.casefold(), _sail_rates(1, 1, 1))], {}),
])
def test_sail_refusal_says_the_place_and_no_name(sail: _Sail, why: str, rows: list[object], more: dict[str, object]) -> None:
    """It goes into a public log and into a commit's text."""
    sail.serve = lambda _request: sail.answer(rows, **more)
    slug, result, said = refresh._fetch_one("sail_research")
    assert (slug, result) == ("sail_research", None) and said is not None
    assert why in said and "acme" not in said.casefold() and "secret" not in said.casefold()


@pytest.mark.parametrize(("written", "twice"), [
    ('"input": 0.09', '"input": 0.1'), ('"output": 0.18', '"output": 0.2'), ('"cached_input": 0.02', '"cached_input": 0.02'),
    ('"asap": {', '"asap": null'), ('"id": "zai-org/GLM-5.2"', '"id": "zai-org/GLM-5.4"'), ('"object": "list"', '"object": "list"'),
])
@pytest.mark.parametrize("before", [True, False])
def test_sail_field_that_is_there_twice_holds_what_was_published(sail: _Sail, written: str, twice: str, before: bool) -> None:
    """In the answer's own bytes: nobody can say which one Sail means."""
    row = {"id": "zai-org/GLM-5.2", "pricing_usd_per_million_tokens": {"asap": _SAIL_RATES}}
    text = json.dumps({"object": "list", "data": [row]})
    assert text.count(written) == 1
    # Before the one that was written, or as the last of its object.
    spoiled = text.replace(written, f"{twice}, {written}")
    if not before:
        at, depth = text.index(written) + len(written), written.count("{")
        while depth or text[at] != "}":
            depth += {"{": 1, "}": -1}.get(text[at], 0)
            at += 1
        spoiled = f"{text[:at]}, {twice}{text[at:]}"
    assert json.loads(spoiled).keys() == {"object", "data"}

    sail.serve = lambda _request: httpx.Response(200, content=spoiled)
    sail.refuses_list("names a field twice", [], ("z-ai/glm-5.2", "zai-org/GLM-5.2"), ("z-ai/glm-5.3", "zai-org/GLM-5.3"), error=ValueError)


# Nor may one be sold as another whose name is the rest of its own.
@pytest.mark.parametrize("native_id", [
    "zai-org/", "/GLM-5.3", "GLM-5.3", "glm-5.3", "GLM-5.2-FP8", *(f"{publisher}/GLM-5.3" for publisher in (
        "zai-org ", " zai-org", "zai org", "zai-org-", "-zai-org", "zai--org", "zai-org+", "zai-org/zai-org", "zai-org/", "zai-org\u00b2", "zai-org\n")),
    *(f"zai-org/{name}" for name in (
    "GLM-5.3+", "+GLM-5.3", "GLM-5.3 ", " GLM-5.3", "GLM 5.3", "GLM-5.3-", "GLM--5.3", "GLM-5.3:free", "GLM-5.3/Flash", "GLM-5.3\u00b2", "GLM-5.3\n"))])
def test_sail_price_of_a_model_that_we_cannot_name_holds_the_whole_list(sail: _Sail, native_id: str) -> None:
    good = _sail_row("zai-org/GLM-5.3", _SAIL_RATES)
    for rows in ([good, _sail_row(native_id, _SAIL_RATES)], [_sail_row(native_id, _SAIL_RATES), good]):
        for published in ((), (("z-ai/glm-5.3", "zai-org/GLM-5.3"),)):
            sail.refuses_list("prices for no model that we can name", rows, *published)
    # One that has no price of the default tier either is no offer.
    for tiers in (None, {}, {"asap": None, "flex": None}, {"flex": _SAIL_FLEX}):
        rows = [good, {"id": native_id, "pricing_usd_per_million_tokens": tiers}]
        assert list(sail.fetch(rows).prices) == ["z-ai/glm-5.3"]


@pytest.mark.parametrize("last", [True, False])
@pytest.mark.parametrize("rates", [_SAIL_RATES, _sail_rates(3, 2, 1), {"input": 4}])
def test_sail_offer_of_no_text_is_not_sold(sail: _Sail, rates: object, last: bool) -> None:
    """Nor does it stand in the way of one that is, though it was published and
    whatever it costs."""
    text = _sail_row("zai-org/GLM-5.2", _SAIL_RATES, output_modalities=["audio", "text"])
    audio = _sail_row("zai-org/GLM-5.2-FP8", rates, output_modalities=["audio"])
    result = sail.fetch([text, audio] if last else [audio, text], ("z-ai/glm-5.2", "zai-org/GLM-5.2-FP8"))
    assert result.prices == {"z-ai/glm-5.2": ModelPrice(90_000, 180_000, prompt_cached_micro_per_m=20_000)}
    assert [(row["upstream_id"], row["routable"]) for row in sail.catalog.discovered_rows.values()] == [("zai-org/GLM-5.2", True)]


@pytest.mark.parametrize(("published", "sold"), [
    ([], "zai-org/GLM-5.2"), ([("z-ai/glm-5.2", "zai-org/GLM-5.2-FP8")], "zai-org/GLM-5.2-FP8"),
    ([("z-ai/glm-5.2", "zai-org/GLM-5.2")], "zai-org/GLM-5.2"), ([("z-ai/glm-5.2", "zai-org/gone")], "zai-org/GLM-5.2"),
])
def test_sail_two_offers_of_one_model_are_one_route(sail: _Sail, published: list[tuple[str, str]], sold: str) -> None:
    """Of one price, and whole: the one that is published stays, else the first is sold."""
    def rows(*second: object) -> list[dict[str, object]]:
        return [_sail_row("zai-org/GLM-5.2", _sail_rates(0.8, 0.16, 3), context_window=len("zai-org/GLM-5.2")),
                _sail_row("zai-org/GLM-5.2-FP8", _sail_rates(*second), context_window=len("zai-org/GLM-5.2-FP8"))]

    assert sail.fetch(rows("0.80", 0.16, 3.0), *published).prices == {
        "z-ai/glm-5.2": ModelPrice(800_000, 3_000_000, prompt_cached_micro_per_m=160_000)}
    [row] = sail.catalog.discovered_rows.values()
    assert (row["upstream_id"], row["context_length"]) == (sold, len(sold))
    assert sail.catalog.upstream_id_map["z-ai/glm-5.2"] == sold
    # The canary asks the one that will be sold, unless it is on sale by that name.
    on_sale = published == [("z-ai/glm-5.2", sold)]
    assert [name for _url, name in sail.probed] == ([] if on_sale else [sold])
    assert row.get("routable") is (None if on_sale else True)
    sail.refuses = sold
    sail.fetch(rows("0.80", 0.16, 3.0), *published)
    [row] = sail.catalog.discovered_rows.values()
    assert row.get("routable") is (None if on_sale else False)
    for other in ((0.81, 0.16, 3), (0.8, 0.17, 3), (0.8, 0.16, 3.1)):
        sail.refuses_list("conflicting prices for one model", rows(*other), *published)


@pytest.mark.parametrize("names", [("zai-org/GLM-5.2", "zai-org/GLM-5.2-FP8"), ("zai-org/GLM-5.3", "zai-org/glm-5.3"), ("Amazon-FMR/Ergo", "amazon/ergo-1.0")])
@pytest.mark.parametrize("others", [
    # Another price in a tier that we do not sell, or that tier in one of the two alone.
    ({"flex": _SAIL_FLEX}, {"flex": _sail_rates(0.03, 0.01, 0.06)}), ({"flex": _SAIL_FLEX}, {}), ({"flex": _SAIL_FLEX}, {"flex": None}),
    ({"balanced": _SAIL_BALANCED}, {}), ({"balanced": _SAIL_BALANCED}, {"balanced": _sail_rates(0.07, 0.01, 0.1), "flex": _SAIL_FLEX}),
])
@pytest.mark.parametrize("order", [1, -1])
def test_sail_offers_that_differ_in_other_tiers_alone_are_one_route(
    sail: _Sail, names: tuple[str, str], others: tuple[dict[str, object], ...], order: int,
) -> None:
    """The list is good: a price that changes in it beside them goes on."""
    sail.manifest.write_text('{"models": []}', encoding="utf-8")
    for rates in (_SAIL_RATES, _sail_rates(0.1, 0.03, 0.2)):
        both = [{"id": name, "pricing_usd_per_million_tokens": {"asap": rates, **more}, "pricing": {"prompt": f"0.00000{n}"}}
                for n, (name, more) in enumerate(zip(names, others, strict=True), 1)]
        sail.publish([*both[::order], _sail_row("zai-org/GLM-97.1", rates)])
        paid = _paid(90_000, 20_000, 180_000) if rates is _SAIL_RATES else _paid(100_000, 30_000, 200_000)
        assert sail.on_sale() == {sail.catalog.model_id(names[0]): paid, "z-ai/glm-97.1": paid}


@pytest.mark.parametrize("other", ["zai-org/glm-5.2", "ZAI-ORG/GLM-5.2", "z-ai/GLM-5.2", "zai-org/GLM-5.2-FP8"])
@pytest.mark.parametrize("order", [1, -1])
def test_sail_published_offer_stays_as_it_is_beside_another_spelling(sail: _Sail, other: str, order: int) -> None:
    """To the letter: the other may have less room, and was not asked."""
    kept = [_sail_row(f"zai-org/GLM-97.{n}", _SAIL_RATES) for n in range(1, 4)]
    sold = _sail_row("zai-org/GLM-5.2", _SAIL_RATES, context_window=64_000, max_output_tokens=8_000)
    sail.manifest.write_text('{"models": []}', encoding="utf-8")
    sail.publish([*kept, sold])
    for _refresh in range(2):
        sail.publish([*kept, *(sold, _sail_row(other, _SAIL_RATES, context_window=32_000, max_output_tokens=4_000))[::order]])
        row = sail.models()["z-ai/glm-5.2"]
        assert (row["upstream_id"], row["context_length"], row["max_output_tokens"], sail.probed) == ("zai-org/GLM-5.2", 64_000, 8_000, [])


@pytest.mark.parametrize("ended", [0, 1])
def test_sail_list_that_would_end_most_routes_sells_nothing_new(sail: _Sail, monkeypatch: pytest.MonkeyPatch, ended: int) -> None:
    """Its prices wait with the manifest that the mass-prune guard kept: that one
    does not say which of the new offers failed the canary. Nor does it when the
    guard lets one route go that has no price of our tier now."""
    names = [f"zai-org/GLM-97.{n}" for n in range(1, 11)]
    sail.manifest.write_text('{"models": []}', encoding="utf-8")
    sail.publish([_sail_row(name, _SAIL_RATES) for name in names])
    before = sail.manifest.read_bytes()
    assert [row["routable"] for row in sail.models().values()] == [True] * 10
    renamed = [_sail_row(name.casefold(), _sail_rates(0.08, 0.02, 0.18)) for name in names[ended:]]
    renamed += [{"id": name, "pricing_usd_per_million_tokens": {"flex": _SAIL_FLEX}} for name in names[:ended]]
    monkeypatch.setattr(sail, "refuses_all", True)
    result = sail.refresh([*renamed, _sail_row("Qwen/Qwen97", _SAIL_RATES)])
    [(slug, why)] = refresh._write_provider_manifests({"sail_research": result})[1]
    assert len(sail.probed) == 11 - ended and slug == "sail_research" and "stage=manifest" in why
    assert sail.manifest.read_bytes() == before


def test_sail_renamed_offer_that_failed_is_not_sold_once_a_temporary_hold_ends(sail: _Sail) -> None:
    """The hold outranks the canary's own, and ends by the clock."""
    start = datetime(2026, 12, 1, tzinfo=UTC)
    others = [_sail_row(f"zai-org/GLM-97.{n}", _SAIL_RATES) for n in range(1, 4)]
    old, new = "zai-org/GLM-5.2", "zai-org/GLM-5.2-FP8"

    def held_and_lifted(*seen: tuple[str, bool]) -> dict[str, object]:
        """The route after a hold in whose hours it was offered by these names,
        each with what its canary would say."""
        sail.refuses = ""
        sail.manifest.write_text('{"models": []}', encoding="utf-8")
        sail.publish([_sail_row(old, _SAIL_RATES), *others])
        document = json.loads(sail.manifest.read_text(encoding="utf-8"))
        [row] = [row for row in document["models"] if row["id"] == "z-ai/glm-5.2"]
        assert row["routable"] is True
        record_routability_before_hold(row)
        row.update(routable=False, routable_reason=UNSERVED_ROUTE_HOLD_REASON, **{UNSERVED_ROUTE_HELD_AT_FIELD: "2026-12-01T00:00:00Z"})
        sail.manifest.write_text(json.dumps(document), encoding="utf-8")
        for name, passes in seen:
            sail.refuses = "" if passes else name
            sail.publish([_sail_row(name, _SAIL_RATES), *others])
            row = sail.models()["z-ai/glm-5.2"]
            assert (row["upstream_id"], row["routable"], row["routable_reason"]) == (name, False, UNSERVED_ROUTE_HOLD_REASON)
        rows = list(sail.models().values())
        assert lift_expired_unserved_holds(rows, now=start + timedelta(hours=23), provider="sail-research") == []
        assert lift_expired_unserved_holds(rows, now=start + timedelta(hours=25), provider="sail-research") == ["z-ai/glm-5.2"]
        sail.manifest.write_text(json.dumps({"models": rows}), encoding="utf-8")
        return sail.models()["z-ai/glm-5.2"]

    for passed in ([(new, True)], [(old, False)]):  # By the old name nobody asks.
        assert held_and_lifted(*passed)["routable"] is True
    # One that failed stays so until it is asked after the hold, whatever came later.
    for failed in ([(new, True), (old, False)], [(new, False), (new, False)], [(new, False), (old, True)]):
        row = held_and_lifted(*failed)
        assert (row["routable"], row["routable_reason"]) == (False, "provider-canary-failed")
    # It is asked again, and sold once it answers.
    sail.refuses = ""
    sail.publish([_sail_row(old, _SAIL_RATES), *others])
    assert [name for _url, name in sail.probed] == [old]
    assert sail.models()["z-ai/glm-5.2"]["routable"] is True


@pytest.mark.parametrize("others", [
    # And none of what else says a price, by which nothing is sold though no row of the list has another.
    {}, _SAIL_OTHERS, *({name: {"asap": _SAIL_RATES, **_SAIL_RATES}} for name in (
        "pricing_usd_per_million", "Pricing_USD_per_million_tokens", "prices", "price", "rates")),
])
@pytest.mark.parametrize(("why", "without"), [
    *(("no asap price", without) for without in _SAIL_WITHOUT),
    *(("malformed prices of entry 1", {"pricing_usd_per_million_tokens": {tier: _SAIL_RATES}}) for tier in ("standard", "balanced", "default", "ASAP")),
])
def test_sail_list_without_prices_holds_what_was_published(
    sail: _Sail, why: str, without: dict[str, object], others: dict[str, object],
) -> None:
    """Each of them by its own row, and one alone."""
    names = ["zai-org/GLM-5.3", "zai-org/GLM-96.1", "zai-org/GLM-96.2"]
    for there in (names, names[:1]):
        sail.refuses_list(why, [{"id": name, **others, **without} for name in there], ("z-ai/glm-5.3", "zai-org/GLM-5.3"))


def test_sail_list_of_nothing_holds_what_was_published(sail: _Sail) -> None:
    sail.refuses_list("no asap price", [], ("z-ai/glm-5.3", "zai-org/GLM-5.3"))


def test_mancer_parser_uses_live_token_credits_and_least_discounted_pack() -> None:
    source = (FIXTURE_DIR / "mancer.html").read_text(encoding="utf-8")
    packs = json.loads((FIXTURE_DIR / "mancer-credit-packs.json").read_text())
    prices = mancer._parse_pricing(source, packs)
    assert prices["deepseek/deepseek-v4-flash-0731"] == ModelPrice(
        231_536,
        718_560,
    )


def test_mancer_checkpoint_uses_exact_id_public_limits_and_cache_price() -> None:
    packs = json.loads((FIXTURE_DIR / "mancer-credit-packs.json").read_text())
    source = """<table><tr><th>Price (credits)</th></tr>
        <tr data-id="dans-pe-1.3-24b"><td>DansPE</td><td></td>
        <td><x-intag>0.1</x-intag><x-outtag>0.5</x-outtag><x-cachedtag>0.05</x-cachedtag></td>
        </tr></table>"""
    assert mancer._parse_pricing(source, packs) == {
        "pocketdoc/dans-personalityengine-v1.3.0-24b": ModelPrice(
            399_200, 1_996_000, prompt_cached_micro_per_m=199_600,
        )
    }
    row = {"id": "dans-pe-1.3-24b", "limits": {"context": 32768, "completion": 2048}}
    assert mancer._normalize_limits([row]) == []
    public = {**row, "public": True}
    assert mancer._normalize_limits([public]) == [
        {**public, "context_length": 32768, "max_output_tokens": 2048}
    ]
    with pytest.raises(ValueError, match="invalid checkpoint limits"):
        mancer._normalize_limits([{**public, "limits": {"context": 10, "completion": 20}}])


def test_direct_provider_never_falls_back_when_live_price_loader_is_empty() -> None:
    catalog = DirectOpenAIProvider(
        DirectOpenAIProviderSpec(
            slug="empty-price-test",
            base_url="https://example.invalid/v1",
            api_key_env="EMPTY_PRICE_TEST_API_KEY",
            explicit_model_map={},
            price_loader=dict,
        ),
        manifest_path=Path("unused.json"),
    )

    with pytest.raises(RuntimeError, match="price loader returned no prices"):
        catalog._joined_prices()


def test_direct_provider_cannot_write_a_manifest_before_a_successful_fetch() -> None:
    catalog = DirectOpenAIProvider(
        DirectOpenAIProviderSpec(
            slug="unfetched-test",
            base_url="https://example.invalid/v1",
            api_key_env="UNFETCHED_TEST_API_KEY",
            explicit_model_map={},
            static_prices={"vendor/model": ModelPrice(1, 1)},
        ),
        manifest_path=Path("unused.json"),
    )
    with pytest.raises(RuntimeError, match="fetch must succeed"):
        catalog.write_provider_manifest(
            type("Result", (), {})()  # type: ignore[arg-type]
        )


def test_direct_provider_drops_any_zero_direction_before_canary() -> None:
    assert positive_chat_prices(
        {
            "ok/model": ModelPrice(1, 2),
            "zero/input": ModelPrice(0, 2),
            "zero/output": ModelPrice(1, 0),
        }
    ) == {"ok/model": ModelPrice(1, 2)}


def test_price_joined_catalog_excludes_non_text_output_models() -> None:
    upstream_ids: dict[str, str] = {}
    discovered = discover_available_priced_chat_catalog(
        [
            {"id": "vendor/text", "output_modalities": ["text"]},
            {"id": "vendor/image", "output_modalities": ["image"]},
        ],
        prices={
            "vendor/text": ModelPrice(1, 2),
            "vendor/image": ModelPrice(1, 2),
        },
        explicit_map={
            "vendor/text": "vendor/text",
            "vendor/image": "vendor/image",
        },
        upstream_id_map=upstream_ids,
    )

    assert set(discovered) == {"vendor/text"}
    assert upstream_ids == {"vendor/text": "vendor/text"}


def test_price_joined_catalog_can_preserve_unpriced_models_as_metadata() -> None:
    upstream_ids: dict[str, str] = {}
    discovered = discover_available_priced_chat_catalog(
        [
            {"id": "vendor/priced", "context_length": 128_000},
            {"id": "vendor/new", "context_length": 256_000},
            {"id": "vendor/ignored", "context_length": 512_000},
        ],
        prices={"vendor/priced": ModelPrice(1, 2)},
        explicit_map={
            "vendor/priced": "vendor/priced",
            "vendor/new": "vendor/new",
            "vendor/ignored": "vendor/ignored",
        },
        upstream_id_map=upstream_ids,
        preserve_unpriced_model_ids={"vendor/new"},
    )

    assert set(discovered) == {"vendor/new", "vendor/priced"}
    assert discovered["vendor/new"] == {
        "id": "vendor/new",
        "upstream_id": "vendor/new",
        "display_name": "vendor/new",
        "endpoints": ["chat/completions"],
        "context_length": 256_000,
    }
    assert upstream_ids == {
        "vendor/new": "vendor/new",
        "vendor/priced": "vendor/priced",
    }


def test_direct_provider_catalog_fetch_uses_shared_retry_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, object] = {}

    def fake_fetch_json(url: str, *, extra_headers: dict[str, str]) -> object:
        seen["url"] = url
        seen["headers"] = extra_headers
        return {"data": [{"id": "vendor/model"}]}

    monkeypatch.setenv("SHARED_FETCH_TEST_API_KEY", "test-secret")
    monkeypatch.setattr(_direct_openai, "fetch_json", fake_fetch_json)
    monkeypatch.setattr(_direct_openai, "models_requiring_canary", lambda *_args: set())
    catalog = DirectOpenAIProvider(
        DirectOpenAIProviderSpec(
            slug="shared-fetch-test",
            base_url="https://example.invalid/v1",
            api_key_env="SHARED_FETCH_TEST_API_KEY",
            explicit_model_map={"vendor/model": "vendor/model"},
            static_prices={"vendor/model": ModelPrice(1, 2)},
        ),
        manifest_path=Path("unused.json"),
    )

    result = catalog.fetch()

    assert result.prices == {"vendor/model": ModelPrice(1, 2)}
    assert seen == {
        "url": "https://example.invalid/v1/models",
        "headers": {"Authorization": "Bearer test-secret"},
    }


def test_direct_provider_operator_hold_survives_canary_and_relist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = tmp_path / "held.json"
    catalog_rows = [{"id": "vendor/held"}, {"id": "vendor/live"}]
    probed: list[str] = []
    manifest.write_text(
        json.dumps(
            {
                "provider": "held-provider",
                "generated_at": "2026-08-01T00:00:00Z",
                "models": [
                    {
                        "id": model_id,
                        "upstream_id": model_id,
                        "routable": True,
                        "input_token_price_per_m": 1,
                        "output_token_price_per_m": 2,
                    }
                    for model_id in ("vendor/held", "vendor/live")
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("HELD_PROVIDER_API_KEY", "test-secret")
    monkeypatch.setattr(
        _direct_openai,
        "fetch_json",
        lambda *_args, **_kwargs: {"data": list(catalog_rows)},
    )
    monkeypatch.setattr(
        _direct_openai,
        "models_requiring_canary",
        lambda _path, model_ids: set(model_ids),
    )

    def probe(**kwargs: object) -> bool:
        probed.append(str(kwargs["model"]))
        return True

    monkeypatch.setattr(_direct_openai, "probe_openai_chat", probe)
    catalog = DirectOpenAIProvider(
        DirectOpenAIProviderSpec(
            slug="held-provider",
            base_url="https://example.invalid/v1",
            api_key_env="HELD_PROVIDER_API_KEY",
            explicit_model_map={
                "vendor/held": "vendor/held",
                "vendor/live": "vendor/live",
            },
            static_prices={
                "vendor/held": ModelPrice(1, 2),
                "vendor/live": ModelPrice(1, 2),
            },
            operator_hold_reasons={"vendor/held": "operator-hold"},
        ),
        manifest_path=manifest,
    )

    def refresh() -> dict[str, dict[str, object]]:
        result = catalog.fetch()
        catalog.write_provider_manifest(result)
        return {
            row["id"]: row for row in json.loads(manifest.read_text(encoding="utf-8"))["models"]
        }

    assert refresh()["vendor/held"]["routable_reason"] == "operator-hold"
    first_refresh = json.loads(manifest.read_text(encoding="utf-8"))
    assert first_refresh["generated_at"] == "2026-08-01T00:00:00Z"
    catalog_rows[:] = [{"id": "vendor/live"}]
    assert refresh()["vendor/held"]["routable_reason"] == "operator-hold"
    assert refresh()["vendor/held"]["routable_reason"] == "operator-hold"
    catalog_rows[:] = [{"id": "vendor/held"}, {"id": "vendor/live"}]
    relisted = refresh()["vendor/held"]

    assert relisted["routable"] is False
    assert relisted["routable_reason"] == "operator-hold"
    assert "missing_since" not in relisted
    assert probed == ["vendor/live"] * 4


@pytest.mark.live_catalog
def test_arcee_operator_holds_match_manifest_and_leave_other_routes_available() -> None:
    holds = arcee.CATALOG.spec.operator_hold_reasons
    assert holds == {
        "deepseek/deepseek-v4.1-flash-1017": "provider-route-unavailable",
        "deepseek/deepseek-v4-flash": "provider-access-unavailable",
        "deepseek/deepseek-v4-flash-latest": "provider-access-unavailable",
        "deepseek/deepseek-v4-pro": "provider-access-unavailable",
        "thinkingmachines/inkling-small": "provider-access-unavailable",
    }
    rows = json.loads(arcee.MANIFEST_PATH.read_text())["models"]
    for row in rows:
        if row["id"] in holds:
            assert row["routable"] is False
            assert row["routable_reason"] == holds[row["id"]]
    routed = {
        endpoint.model_id for endpoint in catalog_vehicles.registry_endpoints().values()
        if endpoint.provider == "arcee"
    }
    assert not routed.intersection(holds)
    # The other routes serve, unless the refresh itself holds one as unserved.
    by_id = {row["id"]: row for row in rows}
    for model_id in ("moonshotai/kimi-k3", "deepseek/deepseek-v4.1-flash"):
        assert model_id in routed or row_taken_down_by_refresh(by_id[model_id]), model_id
    assert any(
        endpoint.provider != "arcee"
        for endpoint in catalog_vehicles.registry_endpoints().values()
        if endpoint.model_id == "deepseek/deepseek-v4-flash"
    )


def test_arcee_flash_holds_survive_catalog_refresh(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    native_id = "deepseek/deepseek-v4-flash-latest"
    model_id = "deepseek/deepseek-v4-flash"
    stream_failure = "deepseek/deepseek-v4.1-flash-1017"
    manifest = tmp_path / "arcee.json"
    manifest.write_text(arcee.MANIFEST_PATH.read_text(), encoding="utf-8")
    live_rows = [
        {"id": native_id, "pricing": {"prompt": "0.00000014", "completion": "0.00000028"}},
        {"id": stream_failure, "pricing": {"prompt": "0.0000003", "completion": "0.0000012"}},
        {"id": "deepseek/deepseek-v4-pro-0813", "pricing": {"prompt": "0.00000132", "completion": "0.00000396"}},
        {"id": "moonshotai/kimi-k3", "pricing": {"prompt": "0.000003", "completion": "0.000015"}},
    ]
    probed: list[str] = []

    def probe(**kwargs: object) -> bool:
        probed.append(str(kwargs["model"]))
        return True

    monkeypatch.setenv("ARCEE_API_KEY", "test-only")
    monkeypatch.setattr(_direct_openai, "fetch_json", lambda *_args, **_kwargs: {"data": live_rows})
    monkeypatch.setattr(_direct_openai, "probe_openai_chat", probe)
    provider = DirectOpenAIProvider(arcee.CATALOG.spec, manifest_path=manifest)
    result = provider.fetch()
    provider.write_provider_manifest(result)
    rows = {row["id"]: row for row in json.loads(manifest.read_text())["models"]}

    for held in (model_id, native_id):
        assert rows[held]["routable"] is False
        assert rows[held]["routable_reason"] == "provider-access-unavailable"
    assert native_id not in probed
    assert rows[stream_failure]["routable"] is False
    assert rows[stream_failure]["routable_reason"] == "provider-route-unavailable"
    assert stream_failure not in probed
    # A listed route with no access hold routes, unless the refresh itself
    # holds the committed row as unserved: the writer carries that hold forward.
    kimi = rows["moonshotai/kimi-k3"]
    assert kimi["routable"] is True or row_taken_down_by_refresh(kimi)


def test_direct_provider_normalization_is_the_single_audit_policy() -> None:
    cases = {
        arcee: {
            "trinity-large-thinking": "arcee-ai/trinity-large-thinking",
            "deepseek/deepseek-v4-flash-latest": "deepseek/deepseek-v4-flash",
        },
        mancer: {"future-model": None},
        reka: {"reka-edge-2603": "reka/reka-edge-2603"},
        inception: {"mercury-2": "inception/mercury-2"},
    }
    audit_normalizers = {
        slug: normalize for slug, _url, _env_names, normalize in _DISCOVERABLE_MANIFEST_PROVIDERS
    }
    for module, native_cases in cases.items():
        for native_id, expected in native_cases.items():
            assert module.CATALOG.model_id(native_id) == expected
            assert audit_normalizers[module.SLUG](native_id) == expected


def test_price_parsers_survive_documented_model_retirement() -> None:
    upstage_source = """
      <div class="pricing-card-v2"><h4>Solar Pro 4</h4>
        <div class="pricing-feature-v2">Input $0.30 / 1M tokens</div>
        <div class="pricing-feature-v2">Input(Cached) $0.06 / 1M tokens</div>
        <div class="pricing-feature-v2">Output $1.20 / 1M tokens</div>
      </div>
    """
    assert set(upstage._parse_pricing(upstage_source)) == {"upstage/solar-pro4"}

    mancer_source = """
      <table>
        <thead><tr><th>Model</th><th>Context</th><th>Price (credits)</th></tr></thead>
        <tr><td>GLM 4.7</td><td>context</td><td>
          <x-intag>0.240</x-intag><x-outtag>1.000</x-outtag>
        </td></tr>
      </table>
    """
    packs = [{"can_purchase": True, "price": "4.99", "credits": 1_250_000}]
    assert set(mancer._parse_pricing(mancer_source, packs)) == {"z-ai/glm-4.7"}


def test_perplexity_converts_catalog_usd_per_million_without_floats() -> None:
    rows = perplexity._normalize_rows(
        [
            {
                "id": "perplexity/sonar",
                "pricing": {
                    "unit": "usd_per_1m_tokens",
                    "input": "1.00",
                    "output": "2.00",
                    "cache_read": "0.10",
                },
            }
        ]
    )
    assert rows[0]["id"] == "sonar"
    assert rows[0]["pricing"] == {
        "prompt": str(Decimal("0.000001")),
        "completion": str(Decimal("0.000002")),
        "input_cache_read": str(Decimal("0.0000001")),
    }


def test_perplexity_uses_distinct_catalog_and_inference_paths() -> None:
    assert perplexity.BASE_URL == "https://api.perplexity.ai/v1"
    assert perplexity.URL == "https://api.perplexity.ai/v1/models"
    assert perplexity.CATALOG.spec.canary_endpoint_path == "/sonar"
    assert (
        f"{perplexity.CATALOG.spec.base_url.rstrip('/')}{perplexity.CATALOG.spec.canary_endpoint_path}"
        == "https://api.perplexity.ai/v1/sonar"
    )
    assert perplexity.CATALOG.spec.canary_extra_body == {"search_context_size": "low"}


def test_perplexity_parses_exact_low_context_request_fee() -> None:
    html = """
      <table>
        <thead><tr><th>Model</th><th>Low Context Size</th><th>Medium Context Size</th></tr></thead>
        <tbody><tr><td>Sonar</td><td>$5</td><td>$8</td></tr></tbody>
      </table>
    """
    assert perplexity._parse_low_context_request_price(html) == 5_000


_PERPLEXITY_PRICING_2026_11_16 = (
    Path(__file__).parent / "fixtures/pricing/perplexity_pricing_2026-11-16.html"
)
_LEGACY_SONAR_FEE_TABLE = """
  <table>
    <thead><tr><th>Model</th><th>Low Context Size</th><th>Medium Context Size</th></tr></thead>
    <tbody><tr><td>Sonar</td><td>$5</td><td>$8</td></tr></tbody>
  </table>
"""


def test_perplexity_post_sonar_price_list_is_a_withdrawn_fee_not_a_parser_fault() -> None:
    html = _PERPLEXITY_PRICING_2026_11_16.read_text(encoding="utf-8")
    with pytest.raises(RuntimeError) as withdrawn:
        perplexity._parse_low_context_request_price(html)
    assert str(withdrawn.value) == perplexity.SONAR_FEE_WITHDRAWN
    # A published fee table still wins: the route can price again once one exists.
    assert perplexity._parse_low_context_request_price(html + _LEGACY_SONAR_FEE_TABLE) == 5_000
    # Without the Agent API tool table it is an unknown page, not a withdrawal.
    for unknown in (
        html.replace("<h2>Agent API Pricing</h2>", "<h2>Pricing</h2>"),
        html.replace("per invocation", "per call"),
        "<html><body><h2>Agent API Pricing</h2></body></html>",
    ):
        with pytest.raises(RuntimeError, match="Sonar low-context request price not found"):
            perplexity._parse_low_context_request_price(unknown)


def test_perplexity_withdrawn_fee_keeps_sonar_quarantined_without_paid_calls(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    html = _PERPLEXITY_PRICING_2026_11_16.read_text(encoding="utf-8")
    manifest = tmp_path / "perplexity.json"
    manifest.write_bytes(perplexity.MANIFEST_PATH.read_bytes())
    catalog = DirectOpenAIProvider(replace(perplexity.CATALOG.spec), manifest_path=manifest)
    monkeypatch.setattr(perplexity, "CATALOG", catalog)
    monkeypatch.setattr(perplexity, "MANIFEST_PATH", manifest)
    monkeypatch.setenv("PERPLEXITY_API_KEY", "test-only-key")
    monkeypatch.setattr(perplexity, "fetch_html", lambda url: html)
    calls: list[str] = []

    def catalog_row(url: str, *, extra_headers: dict[str, str]) -> dict:
        calls.append(url)
        return {"data": [{"id": "perplexity/sonar", "pricing": {
            "unit": "usd_per_1m_tokens", "input": "0.25", "output": "2.50", "cache_read": "0.0625",
        }}]}

    monkeypatch.setattr(_direct_openai, "fetch_json", catalog_row)
    monkeypatch.setattr(_direct_openai, "probe_openai_chat", lambda **kw: calls.append("canary"))

    with pytest.raises(RuntimeError) as withdrawn:
        perplexity.fetch()
    assert str(withdrawn.value) == perplexity.SONAR_FEE_WITHDRAWN
    assert calls == []  # No credentialed catalog call and no paid canary.
    # The refresh holds the provider, so the committed manifest keeps its
    # 2026-09-28 timestamp and stays expired: no Sonar route is published.
    raw = json.loads(manifest.read_text(encoding="utf-8"))
    assert _provider_manifest_valid_until("perplexity", raw) < datetime.now(UTC)
    assert not any(endpoint.provider == "perplexity" for endpoint in endpoints_for_model("perplexity/sonar"))
    assert PREPAID_PROVIDER_HOLD_REASONS["perplexity"] == "billing-contract-unverified"

    # Positive control: a published low-context fee lets discovery price Sonar
    # again (the managed-billing hold above still applies to routing).
    monkeypatch.setattr(perplexity, "fetch_html", lambda url: html + _LEGACY_SONAR_FEE_TABLE)
    result = perplexity.fetch()
    assert calls == [perplexity.URL]
    assert set(result.prices) == {"perplexity/sonar"}
    assert catalog.discovered_rows["perplexity/sonar"]["fixed_request_price_microdollars"] == 5_000


def test_perceptron_filters_media_free_and_unpriced_rows() -> None:
    rows = perceptron._normalize_rows(
        [
            {
                "id": "ok",
                "input_modalities": ["text"],
                "output_modalities": ["text"],
                "pricing": {"input_price_per_1m": "1", "output_price_per_1m": "2"},
            },
            {
                "id": "image",
                "input_modalities": ["text"],
                "output_modalities": ["image"],
                "pricing": {"input_price_per_1m": "1", "output_price_per_1m": "2"},
            },
            {
                "id": "free",
                "is_free": True,
                "pricing": {"input_price_per_1m": "1", "output_price_per_1m": "2"},
            },
            {
                "id": "zero",
                "pricing": {"input_price_per_1m": "0", "output_price_per_1m": "0"},
            },
            {
                "id": "zero-input-only",
                "pricing": {"input_price_per_1m": "0", "output_price_per_1m": "2"},
            },
            {
                "id": "zero-output-only",
                "pricing": {"input_price_per_1m": "1", "output_price_per_1m": "0"},
            },
        ]
    )
    assert [row["id"] for row in rows] == ["ok"]


def test_io_net_normalizes_exact_prices_capabilities_and_limits() -> None:
    rows = io_net._normalize_rows(
        [
            {
                "id": "XiaomiMiMo/MiMo-V2.5",
                "input_token_price": "0.0000001934",
                "output_token_price": "0.0000006268",
                "cache_read_token_price": "0.0000000967",
                "context_window": 262144,
                "max_tokens": 32768,
                "supports_tools": True,
                "supports_reasoning": True,
                "supports_prompt_cache": True,
            }
        ]
    )

    assert rows == [
        {
            "id": "XiaomiMiMo/MiMo-V2.5",
            "input_token_price": "0.0000001934",
            "output_token_price": "0.0000006268",
            "cache_read_token_price": "0.0000000967",
            "context_window": 262144,
            "max_tokens": 32768,
            "supports_tools": True,
            "supports_reasoning": True,
            "supports_prompt_cache": True,
            "pricing": {
                "prompt": "1.934E-7",
                "completion": "6.268E-7",
                "input_cache_read": "9.67E-8",
            },
            "context_length": 262144,
            "max_output_tokens": 32768,
            "supported_features": ["tools", "reasoning", "prompt_cache"],
        }
    ]
    assert io_net.CATALOG.model_id("XiaomiMiMo/MiMo-V2.5") == "xiaomi/mimo-v2.5"
    assert "z-ai/glm-5.3-flash" in io_net.CATALOG.spec.expected_models


def test_io_net_drops_unpriced_or_one_sided_rows() -> None:
    rows = io_net._normalize_rows(
        [
            {"id": "missing"},
            {
                "id": "zero-input",
                "input_token_price": "0",
                "output_token_price": "0.5",
            },
            {
                "id": "zero-output",
                "input_token_price": "0.5",
                "output_token_price": "0",
            },
        ]
    )
    assert rows == []


@pytest.mark.parametrize("cached", ["NaN", "Infinity", "-1", "bad", "0.000001"])
def test_io_net_rejects_invalid_explicit_cache_price(cached: str) -> None:
    with pytest.raises(RuntimeError, match="cached-input"):
        io_net._normalize_rows([{
            "id": "deepseek-ai/DeepSeek-V4.1-Flash",
            "input_token_price": "0.000000315",
            "output_token_price": "0.00000126",
            "cache_read_token_price": cached,
        }])


def test_wave3_hourly_discovery_and_provider_aliases_are_registered() -> None:
    module_names = {slug.replace("-", "_") for slug in READY}
    assert module_names <= set(PROVIDER_SLUGS)
    assert _PRICING_RESULT_PROVIDER_ALIASES["sail_research"] == ("sail-research",)
    assert _PRICING_RESULT_PROVIDER_ALIASES["aion_labs"] == ("aion-labs",)
    assert _PRICING_RESULT_PROVIDER_ALIASES["io_net"] == ("io-net",)
    discoverable = {slug for slug, _url, _env, _normalize in _DISCOVERABLE_MANIFEST_PROVIDERS}
    assert READY <= discoverable


def test_hyphenated_provider_secret_refs_use_valid_environment_names() -> None:
    assert default_provider_secret_ref("sail-research") == "env://SAIL_RESEARCH_API_KEY"
    assert default_provider_secret_ref("aion-labs") == "env://AION_LABS_API_KEY"
    assert default_provider_secret_ref("io-net") == "env://IONET_API_KEY"


def test_unqualified_unknown_models_are_not_guessed_for_aggregators() -> None:
    assert arcee.CATALOG.model_id("future-model") is None
    assert mancer.CATALOG.model_id("future-model") is None


def test_perplexity_omits_an_undocumented_cache_rate() -> None:
    rows = perplexity._normalize_rows(
        [
            {
                "id": "perplexity/sonar",
                "pricing": {
                    "unit": "usd_per_1m_tokens",
                    "input": "1.00",
                    "output": "2.00",
                },
            }
        ]
    )
    assert "input_cache_read" not in rows[0]["pricing"]


def test_perplexity_accepts_unqualified_native_ids_for_namespacing() -> None:
    assert perplexity._is_perplexity_route({"id": "sonar"}) is True
    assert perplexity._is_perplexity_route({"id": "perplexity/sonar"}) is True
    assert perplexity._is_perplexity_route({"id": "r1-1776"}) is False
    assert perplexity._is_perplexity_route({"id": "Sonar-Pro"}) is False
    assert perplexity.CATALOG.model_id("sonar") == "perplexity/sonar"
    assert perplexity.CATALOG.model_id("Sonar-Pro") == "perplexity/sonar-pro"
    assert perplexity._is_perplexity_route({"id": "other/sonar"}) is False
    assert perplexity._is_perplexity_route({"id": "llama-3.1-70b-instruct"}) is False


def test_wave3_pricing_fixtures_are_captured_from_first_party_sources() -> None:
    expected_sources = {
        "upstage.html": "https://www.upstage.ai/pricing/api",
        "reka.md": "https://docs.reka.ai/pricing.md",
        "mancer.html": "https://mancer.tech/models",
    }
    for filename, source_url in expected_sources.items():
        source = (FIXTURE_DIR / filename).read_text(encoding="utf-8")
        assert f"Captured from {source_url}" in source


def test_former_runtime_only_secrets_join_the_hourly_refresh_block() -> None:
    root = Path(__file__).parents[1]
    workflow = (root / ".github/workflows/refresh-prices.yml").read_text(encoding="utf-8")
    secret_setup = (root / "scripts/deploy/secrets.sh").read_text(encoding="utf-8")
    mandatory_step = workflow.split("- name: Pull PARASAIL_API_KEY", 1)[1]
    mandatory_step = mandatory_step.split("- name:", 1)[0]

    assert set(_FORMER_RUNTIME_ONLY_ENV) == FORMER_RUNTIME_ONLY
    for slug, env_name in _FORMER_RUNTIME_ONLY_ENV.items():
        secret_name = f"trustedrouter-{slug}-api-key"
        # Pulled by the all-or-nothing loop: a missing grant fails the refresh
        # loudly instead of silently letting the manifest age out.
        assert f"{env_name}:{secret_name}" in mandatory_step
        assert f'grant_tr_deploy_secret_access "{secret_name}"' in secret_setup
    for module in MODULES:
        if module.SLUG in FORMER_RUNTIME_ONLY:
            assert _FORMER_RUNTIME_ONLY_ENV[module.SLUG] in module.CATALOG.api_key_envs
    assert not (root / "scripts/deploy/runtime_only_provider_secrets.txt").exists()

    # They keep the provider-scoped stale-price containment the others have.
    assert IMPLEMENTED | {"nscale"} < EXPIRING_PROVIDER_MANIFEST_SLUGS
    assert PROVIDER_MANIFEST_MAX_AGE_DAYS == 14


def test_runtime_only_provider_routes_expire_without_freezing_other_catalogs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A fixture route of a runtime-only provider: expiry is a rule of the
    # route's deadline, whatever Upstage lists today.
    sample = ModelEndpoint(
        id="upstage/solar-pro4@upstage/prepaid",
        model_id="upstage/solar-pro4",
        provider="upstage",
        usage_type="Credits",
        upstream_id="solar-pro4",
    )
    # The catalog's own clock, which judges every route's freshness.
    now = catalog_data._utc_now()
    expired = replace(
        sample,
        id=f"{sample.id}-expired-test",
        catalog_valid_until=now - timedelta(seconds=1),
    )
    current = replace(
        sample,
        id=f"{sample.id}-current-test",
        catalog_valid_until=now + timedelta(minutes=5),
    )
    monkeypatch.setitem(MODEL_ENDPOINTS, expired.id, expired)
    monkeypatch.setitem(MODEL_ENDPOINTS, current.id, current)

    endpoint_ids = {endpoint.id for endpoint in endpoints_for_model(sample.model_id)}
    assert expired.id not in endpoint_ids
    assert current.id in endpoint_ids
    # Every route Upstage's expiring manifest publishes carries its deadline.
    assert all(
        endpoint.catalog_valid_until is not None
        for endpoint in MODEL_ENDPOINTS.values()
        if endpoint.provider == "upstage"
    )


def test_malformed_runtime_only_manifest_expires_every_route() -> None:
    assert (
        _provider_manifest_valid_until(
            "upstage",
            {
                "generated_at": "2026-08-22T00:00:00Z",
                "models": [
                    {
                        "id": "upstage/bad-price",
                        "routable": True,
                        "input_token_price_per_m": 0,
                        "output_token_price_per_m": 100,
                    }
                ],
            },
        )
        == _EXPIRED_PROVIDER_MANIFEST
    )


@pytest.mark.parametrize(
    "bad_tiers",
    [
        [],
        [
            {
                "max_prompt_tokens": None,
                "input_token_price_per_m": 100,
                "output_token_price_per_m": 200,
            },
            {
                "max_prompt_tokens": 200_000,
                "input_token_price_per_m": 200,
                "output_token_price_per_m": 400,
            },
        ],
        [
            {
                "max_prompt_tokens": 500_000,
                "input_token_price_per_m": 100,
                "output_token_price_per_m": 200,
            },
            {
                "max_prompt_tokens": 272_000,
                "input_token_price_per_m": 200,
                "output_token_price_per_m": 400,
            },
            {
                "max_prompt_tokens": None,
                "input_token_price_per_m": 300,
                "output_token_price_per_m": 600,
            },
        ],
        [
            {
                "max_prompt_tokens": 272_000,
                "input_token_price_per_m": 100,
                "output_token_price_per_m": 200,
            }
        ],
        [
            {
                "max_prompt_tokens": 272_000,
                "input_token_price_per_m": 200,
                "output_token_price_per_m": 400,
            },
            {
                "max_prompt_tokens": None,
                "input_token_price_per_m": 100,
                "output_token_price_per_m": 200,
            },
        ],
        [
            {
                "max_prompt_tokens": 272_000,
                "input_token_price_per_m": 100,
                "output_token_price_per_m": 200,
                "cached_input_token_price_per_m": 0.5,
            },
            {
                "max_prompt_tokens": None,
                "input_token_price_per_m": 200,
                "output_token_price_per_m": 400,
                "cached_input_token_price_per_m": 1,
            },
        ],
        [
            {
                "max_prompt_tokens": 272_000,
                "input_token_price_per_m": 101,
                "output_token_price_per_m": 200,
            },
            {
                "max_prompt_tokens": None,
                "input_token_price_per_m": 200,
                "output_token_price_per_m": 400,
            },
        ],
    ],
)
def test_malformed_price_tiers_expire_provider_manifest(bad_tiers: object) -> None:
    assert (
        _provider_manifest_valid_until(
            "upstage",
            {
                "generated_at": "2026-08-22T00:00:00Z",
                "models": [
                    {
                        "id": "upstage/bad-tiers",
                        "routable": True,
                        "input_token_price_per_m": 100,
                        "output_token_price_per_m": 200,
                        "price_tiers": bad_tiers,
                    }
                ],
            },
        )
        == _EXPIRED_PROVIDER_MANIFEST
    )


def test_malformed_snapshot_tiers_create_no_catalog_route(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(
        json.dumps(
            {
                "models": [
                    {
                        "id": "google/test-tier-model",
                        "context_length": 1_000_000,
                        "endpoints": [
                            {
                                "tr_provider_slug": "google-ai-studio",
                                "model_id": "test-tier-model",
                                "context_length": 1_000_000,
                                "pricing": {
                                    "prompt": "0.000001",
                                    "completion": "0.000002",
                                    "prompt_tiers": [
                                        {
                                            "max_prompt_tokens": 500_000,
                                            "prompt": "0.000001",
                                        },
                                        {
                                            "max_prompt_tokens": 272_000,
                                            "prompt": "0.000002",
                                        },
                                        {
                                            "max_prompt_tokens": None,
                                            "prompt": "0.000003",
                                        },
                                    ],
                                    "completion_tiers": [
                                        {
                                            "max_prompt_tokens": 500_000,
                                            "completion": "0.000002",
                                        },
                                        {
                                            "max_prompt_tokens": 272_000,
                                            "completion": "0.000004",
                                        },
                                        {
                                            "max_prompt_tokens": None,
                                            "completion": "0.000006",
                                        },
                                    ],
                                },
                            }
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(catalog_ingest, "_INGEST_PATH", snapshot)

    models, endpoints = catalog_ingest._ingested_models_and_endpoints()

    assert "google/test-tier-model" not in models
    assert not any(endpoint.model_id == "google/test-tier-model" for endpoint in endpoints.values())


@pytest.mark.live_catalog
def test_every_committed_provider_price_tier_is_structurally_safe() -> None:
    manifests = refreshed_data.PROVIDER_MODELS
    for path in manifests.glob("*.json"):
        raw = json.loads(path.read_text(encoding="utf-8"))
        for row in raw.get("models", []):
            if isinstance(row, dict) and "price_tiers" in row:
                assert provider_manifest_price_tiers_are_valid(row["price_tiers"]), (
                    f"{path.name}:{row.get('id')} has unsafe price_tiers"
                )
                assert provider_manifest_price_profile_is_valid(row), (
                    f"{path.name}:{row.get('id')} headline disagrees with tier zero"
                )


def test_media_fallback_manifests_receive_provider_scoped_expiry() -> None:
    for provider_slug in ("bfl", "decart", "recraft"):
        raw = json.loads(
            (
                refreshed_data.PROVIDER_MODELS / f"{provider_slug}.json"
            ).read_text(encoding="utf-8")
        )
        deadline = _provider_manifest_valid_until(provider_slug, raw)
        assert deadline is not None
        # A manifest with no routable row left (the refresh tombstoned every
        # one) has expired; one with a routable row has a live deadline.
        live = any(row.get("routable", True) for row in raw["models"])
        assert (deadline != _EXPIRED_PROVIDER_MANIFEST) is live

    decart_endpoints = [
        endpoint for endpoint in MODEL_ENDPOINTS.values() if endpoint.provider == "decart"
    ]
    assert all(endpoint.catalog_valid_until is not None for endpoint in decart_endpoints)


@pytest.mark.provider_health
def test_decart_serves_lucy_2_5() -> None:
    # Live provider state: provider-catalog-health.yml reports it hourly, and
    # the price refresh does not wait on it.
    assert_still_served("decart/lucy-2.5@decart/prepaid")


def test_malformed_media_price_expires_entire_provider_manifest() -> None:
    assert (
        _provider_manifest_valid_until(
            "bfl",
            {
                "generated_at": "2026-08-22T00:00:00Z",
                "models": [
                    {
                        "id": "black-forest-labs/bad-image-price",
                        "model_type": "image",
                        "routable": True,
                        "fixed_output_price_microdollars": {"1k": 0},
                    }
                ],
            },
        )
        == _EXPIRED_PROVIDER_MANIFEST
    )


def test_free_cache_cost_is_not_mistaken_for_missing_cache_price(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trusted_router import catalog_ingest

    (tmp_path / "upstage.json").write_text(
        json.dumps(
            {
                "generated_at": datetime.now(UTC).isoformat(),
                "models": [
                    {
                        "id": "upstage/cache-free-test",
                        "upstream_id": "cache-free-test",
                        "display_name": "Cache Free Test",
                        "model_type": "chat",
                        "endpoints": ["chat/completions"],
                        "routable": True,
                        "input_token_price_per_m": 1_000_000,
                        "output_token_price_per_m": 2_000_000,
                        "cached_input_token_price_per_m": 0,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)

    _models, endpoints = catalog_ingest._supplemental_provider_models_and_endpoints()
    endpoint = endpoints["upstage/cache-free-test@upstage/prepaid"]

    assert endpoint.prompt_price_microdollars_per_million_tokens == 1_055_000
    assert endpoint.price_tiers[0].prompt_cached_price_microdollars_per_million_tokens == 10_000


def test_malformed_optional_cache_cost_falls_back_to_prompt_rate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trusted_router import catalog_ingest

    (tmp_path / "baseten.json").write_text(
        json.dumps(
            {
                "models": [
                    {
                        "id": "baseten/malformed-cache-test",
                        "upstream_id": "malformed-cache-test",
                        "display_name": "Malformed Cache Test",
                        "model_type": "chat",
                        "endpoints": ["chat/completions"],
                        "routable": True,
                        "input_token_price_per_m": 1_000_000,
                        "output_token_price_per_m": 2_000_000,
                        "cached_input_token_price_per_m": "not-a-price",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)

    _models, endpoints = catalog_ingest._supplemental_provider_models_and_endpoints()
    endpoint = endpoints["baseten/malformed-cache-test@baseten/prepaid"]

    assert endpoint.price_tiers[0].prompt_cached_price_microdollars_per_million_tokens is None


def test_price_coverage_failure_blocks_commit_and_deploy() -> None:
    workflow = (Path(__file__).parents[1] / ".github/workflows/refresh-prices.yml").read_text(
        encoding="utf-8"
    )

    audit = workflow.index("- name: Price-source coverage audit")
    blocker = workflow.index("- name: Block unsafe coverage before publication")
    commit = workflow.index("- name: Commit, verify, and push if changed")
    assert audit < blocker < commit
    blocker_step = workflow[blocker:commit]
    assert "steps.coverage_audit.outcome == 'failure'" in blocker_step
    assert "exit 1" in blocker_step
    assert "last known-good snapshot remains live" in workflow
    assert "manifest_attention=true" in workflow
    assert "discovery_attention=true" in workflow
    assert "model discovery fetch failed" in workflow
    assert "returned no model ids" in workflow
    assert "found no GLM model ids" in workflow
    assert "official video price verification unavailable" in workflow
    assert '"${COVERAGE_OUTCOME}" != "success"' in workflow
    assert '"${JOB_STATUS}" != "success"' in workflow
    assert '"${MANIFEST_ATTENTION}" != "false"' in workflow
    assert '"${DISCOVERY_ATTENTION}" != "false"' in workflow
    assert '"${GAP_ATTENTION}" != "false"' in workflow
    assert "GAP_ATTENTION: ${{ steps.coverage_audit.outputs.gap_attention }}" in workflow
    assert "(coverage summary unavailable)" in workflow
    assert "Coverage audit incomplete" in workflow
    assert "Catalog publication incomplete" in workflow
    assert "Provider manifest expiry" in workflow
    assert "Model discovery unavailable" in workflow
    assert "provider-scoped route deadline" in workflow


def test_wave3_refreshes_reuse_committed_manifests_when_live_auth_is_unavailable() -> None:
    for module in MODULES:
        assert module.MANIFEST_STALE_FALLBACK is True
        rows = json.loads(module.MANIFEST_PATH.read_text(encoding="utf-8"))["models"]
        assert rows
