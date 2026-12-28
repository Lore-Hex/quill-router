import json
from pathlib import Path

import pytest

from scripts.pricing.base import ProviderPricingResult
from scripts.pricing.providers import gemini
from tests.lifecycle_clock import CATALOG_CLOCK
from trusted_router import catalog_ingest
from trusted_router.provider_manifest_policy import decision_manifest_price_is_valid

TARIFF = """## Pricing
{% tab title="Standard" %}
{% table %}
* Feature
* Free Tier
* Paid Tier, per 1M tokens in USD
---
* Input price (text, image, video, audio, PDF)
* Free of charge
* $0.10
---
* Output price
* Not applicable (0 output tokens)
* Not applicable (0 output tokens)
{% /table %}
"""


def test_decision_native_inventory_and_pricing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    native = {"name": "models/gemini-decision-1", "inputTokenLimit": 262144,
              "outputTokenLimit": 1, "supportedGenerationMethods": ["createDecision"]}
    def inventory(url: str, **kwargs: object) -> dict:
        if "pageToken=second" in url:
            return {"models": [native]}
        return {"models": [], "nextPageToken": "second"}

    monkeypatch.setattr(gemini, "fetch_json", inventory)
    manifest = tmp_path / "google-ai-studio.json"
    manifest.write_text('{"models":[]}')
    monkeypatch.setattr(gemini, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(gemini, "_DISCOVERED_MANIFEST_ROWS", {})
    monkeypatch.setattr(gemini, "fetch_html", lambda url: TARIFF if url == gemini.DECISION_PRICE_URL else pytest.fail(url))
    monkeypatch.setattr(gemini, "fetch_provider", lambda **kw: ProviderPricingResult(slug="gemini", prices={}, source="api", fetched_url=gemini.URL))
    monkeypatch.setattr(gemini, "_probe_generate_content", lambda **kw: pytest.fail("not a chat route"))
    result = gemini.fetch()
    gemini.write_provider_manifest(result)
    row, = json.loads(manifest.read_text())["models"]
    assert decision_manifest_price_is_valid(row)
    assert (row["context_length"], row["endpoints"], row["input_modalities"]) == (262144, ["decide"], ["text"])
    assert (row["input_token_price_per_m"], row["output_token_price_per_m"]) == (100000, 0)
    assert row["routable"] is False and row["routable_reason"] == "decision-native-probe-required"
    steady_names = ("gemini-steady-pro", "gemini-steady-flash")  # Invented: a real one can be retired.
    for stale in [
        {**row, "routable_reason": "delisted-upstream"},
        {**row, "routable": True, "model_type": "chat", "routable_reason": None},
    ]:
        other = [{"id": "google/" + name} for name in steady_names]
        manifest.write_text(json.dumps({"models": [stale, *other]}))
        gemini.write_provider_manifest(result)
        recovered = next(r for r in json.loads(manifest.read_text())["models"] if r["id"] == gemini.DECISION_ID)
        assert recovered["routable"] is False and recovered["routable_reason"] == "decision-native-probe-required"

    future = {**native, "name": "models/future-decision"}
    steady = [{"name": "models/" + name, "supportedGenerationMethods": ["generateContent"]}
              for name in steady_names]
    monkeypatch.setattr(gemini, "fetch_json", lambda *a, **kw: {"models": [*steady, native, future]})
    result = gemini.fetch()
    gemini.write_provider_manifest(result)
    held = next(r for r in json.loads(manifest.read_text())["models"] if r["id"] == "google/future-decision")
    assert not held["routable"] and held["routable_reason"] == "unreviewed-decision-model"
    assert "input_token_price_per_m" not in held and held["id"] not in result.prices
    assert any(held["id"] in note for note in result.notes)

@pytest.mark.parametrize("released", [False, True])
def test_google_decision_catalog_hold_and_exact_prepaid_tariff(monkeypatch, tmp_path, released):
    data = json.loads(gemini.MANIFEST_PATH.read_text())
    decision = next(row for row in data["models"] if row["id"] == gemini.DECISION_ID)
    if released:
        decision.pop("routable_reason", None)
        decision["routable"] = True
    else:
        decision["routable"] = False
    path = tmp_path / "google-ai-studio.json"
    path.write_text(json.dumps({**data, "generated_at": CATALOG_CLOCK.isoformat(), "models": [decision]}))
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)
    models, endpoints = catalog_ingest._supplemental_provider_models_and_endpoints()
    if not released:
        assert not endpoints and gemini.DECISION_ID not in models
        return
    model = models[gemini.DECISION_ID]
    assert model.supports_decide and not model.supports_chat
    assert set(endpoints) == {f"{model.id}@google-ai-studio/prepaid"}
    assert model.prompt_price_microdollars_per_million_tokens == 105500
    assert model.completion_price_microdollars_per_million_tokens == 0
    from trusted_router.catalog_deployment import apply_gateway_admission_holds

    monkeypatch.setenv("TR_ENVIRONMENT", "production")
    monkeypatch.setenv("TR_PRIMARY_REGION", "")
    for region, visible in [
        ("us-central1", True), ("europe-west4", True), ("southamerica-east1", True),
        ("eu-west-3", False), ("australiaeast", False), ("unknown", False), ("", False),
    ]:
        monkeypatch.setenv("TR_SERVING_REGION", region)
        regional_models, regional_endpoints = dict(models), dict(endpoints)
        apply_gateway_admission_holds(regional_models, regional_endpoints)
        assert bool(regional_endpoints) == visible and (model.id in regional_models) == visible


@pytest.mark.parametrize("old,new", [("per 1M", "per 1k"), ("USD", "EUR"), ("$0.10", "$0"), ("0 output tokens", "charged"), ("Standard", "Batch")])
def test_decision_tariff_requires_paid_input_only(old: str, new: str) -> None:
    with pytest.raises(ValueError):
        gemini._decision_price(TARIFF.replace(old, new))


@pytest.mark.asyncio
@pytest.mark.parametrize("region,eligible", [
    ("us-central1", True), ("us-east4", True), ("us-west1", True), ("europe-west4", True),
    ("aws-eu-west-1", False), ("azure-uaenorth", False), ("unlisted", False), (None, False),
])
async def test_google_decision_gateway_authorization(monkeypatch, tmp_path, region, eligible):
    from tests.pinned_manifests import serve_committed_route
    from tests.test_decide_models import _authorize

    endpoint = f"{gemini.DECISION_ID}@google-ai-studio/prepaid"
    serve_committed_route(monkeypatch, tmp_path, endpoint)
    prefs = {"only": ["google-ai-studio"], "allow_fallbacks": False, "usage": "credits"}
    request = {"model": gemini.DECISION_ID, "route_type": "decide", "estimated_input_tokens": 200,
               "max_output_tokens": 1, "provider": prefs, **({"region": region} if region else {})}
    result = await _authorize(request)
    if not eligible:
        assert result.status_code == 400
        return
    assert result.status_code == 200, result.text
    candidate, = result.json()["data"]["route_candidates"]
    assert (candidate["model"], candidate["provider"], candidate["endpoint_id"], candidate["upstream_model"],
            candidate["usage_type"]) == (gemini.DECISION_ID, "google-ai-studio", endpoint, "gemini-decision-1", "Credits")
    assert (await _authorize({**request, "route_type": "chat.completions"})).status_code == 400
    assert (await _authorize({**request, "provider": {**prefs, "min_privacy": "zdr"}})).status_code == 400
