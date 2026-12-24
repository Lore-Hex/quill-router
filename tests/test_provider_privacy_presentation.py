from dataclasses import replace
from datetime import timedelta
from itertools import product

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from tests.fixture_routes import drop_routes, serve_on_fixture_route
from trusted_router import provider_lifecycle
from trusted_router.catalog import MODEL_ENDPOINTS, PROVIDERS
from trusted_router.catalog_data import ModelEndpoint
from trusted_router.dashboard import _endpoint_provider_views, _provider_view
from trusted_router.provider_contracts import (
    CONFIDENTIAL_AI_MODEL,
    CONFIDENTIAL_AI_NATIVE,
    PHALA_QWEN_EMBED,
)


@pytest.fixture
def no_phala_embedding(monkeypatch: pytest.MonkeyPatch) -> None:
    # Check operator-wide claims independently of the single scoped ACI endpoint.
    drop_routes(monkeypatch, PHALA_QWEN_EMBED)


@pytest.fixture
def managed_text(monkeypatch: pytest.MonkeyPatch) -> ModelEndpoint:
    # Confidential.ai retires this route on 2026-12-25; render the page on the
    # near side of that cutover under every CI clock.
    before = provider_lifecycle.CONFIDENTIAL_AI_FLASH_1017_RETIREMENT_AT - timedelta(minutes=1)
    monkeypatch.setattr(provider_lifecycle, "_utc_now", lambda: before)
    return serve_on_fixture_route(
        monkeypatch, CONFIDENTIAL_AI_MODEL, "confidential-ai", author="deepseek",
        upstream_id=CONFIDENTIAL_AI_NATIVE, input_modalities=("text",),
    )


@pytest.mark.usefixtures("no_phala_embedding")
@pytest.mark.parametrize("compute,e2ee,zdr", tuple(product((True, False, None), repeat=3)))
def test_confidential_verification_requires_all_three_provider_flags(
    compute: bool | None, e2ee: bool | None, zdr: bool | None
) -> None:
    provider = replace(
        PROVIDERS["phala"],
        provider_confidential_compute=compute,
        provider_e2ee=e2ee,
        provider_zero_data_retention=zdr,
        attested_gateway=True,
    )
    view = _provider_view(provider)
    verified = compute is True and e2ee is True and zdr is True
    assert view["confidential_inference_verified"] is verified
    assert view["confidential_inference_label"] == (
        "Verified" if verified else "Not verified"
    )
    assert (view["privacy_tier"] == "Confidential") is verified
    assert view["privacy_tier"] != "Confidential compute"


@pytest.mark.usefixtures("managed_text", "no_phala_embedding")
def test_provider_cards_compare_upstream_verification_not_gateway(client: TestClient) -> None:
    response = client.get("/providers")
    assert response.status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")
    cards = soup.select("[data-provider-row]")
    assert {card["data-provider-id"] for card in cards} == {
        slug for slug, provider in PROVIDERS.items()
        if slug != "trustedrouter" and not provider.internal_only
    }
    assert soup.select_one("[data-provider-result-count]").get_text(strip=True) == f"{len(cards)} entries"
    assert cards[0]["data-provider-id"] == "tinfoil"
    for card in cards:
        provider = PROVIDERS[str(card["data-provider-id"])]
        facts = {
            row.dt.get_text(strip=True): row.dd.get_text(" ", strip=True)
            for row in card.select(".provider-card-facts > div")
        }
        assert "Confidential compute" not in facts
        assert "Provider E2EE" not in facts
        assert "Zero data retention" in facts
        verified = provider.provider_confidential_compute is True and provider.provider_e2ee is True and (
            provider.provider_zero_data_retention is True or provider.prepaid_zero_data_retention is True
        )
        if provider.slug == "confidential-ai":
            assert not verified
            assert facts["Verified confidential inference"] == "Verified on one managed text route"
        else:
            assert facts["Verified confidential inference"] == ("Verified" if verified else "Not verified")


@pytest.mark.usefixtures("no_phala_embedding")
@pytest.mark.parametrize("slug", ["phala", "zero-g", "openai", "tinfoil"])
def test_provider_details_use_the_same_verification_rule(client: TestClient, slug: str) -> None:
    response = client.get(f"/providers/{slug}")
    assert response.status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")
    facts = {
        row.th.get_text(strip=True): row.td.get_text(" ", strip=True)
        for row in soup.select(".panel-body table")[0].select("tr")
    }
    assert "Confidential compute" not in facts
    assert "Provider E2EE" not in facts
    provider = PROVIDERS[slug]
    verified = provider.provider_confidential_compute is True and provider.provider_e2ee is True and (
        provider.provider_zero_data_retention is True or provider.prepaid_zero_data_retention is True
    )
    assert facts["Verified confidential inference"] == ("Verified" if verified else "Not verified")


def test_confidential_ai_detail_scopes_verification_and_hq(
    client: TestClient, managed_text: ModelEndpoint,
) -> None:
    response = client.get("/providers/confidential-ai")
    assert response.status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")
    facts = {row.th.get_text(strip=True): row.td for row in soup.select(".panel-body table tr") if row.th and row.td}
    assert "San Francisco, California, United States" in facts["Headquarters"].get_text()
    assert facts["Headquarters"].a["href"] == "https://confidential.ai/"
    assert "no country-specific residency commitment" in soup.get_text()
    assert facts["Verified confidential inference"].get_text(strip=True) == "Verified on one managed text route"
    assert f"only for the managed {managed_text.model_id} text route" in soup.get_text()
    assert "does not currently mark Confidential AI as end-to-end" not in response.text
    assert PROVIDERS["confidential-ai"].provider_e2ee is False
    assert not soup.select('.catalog-privacy-summary [data-privacy="trusted"]')
    assert "one route" in soup.select_one('.catalog-privacy-summary [data-privacy="confidential"]').get_text()


@pytest.mark.parametrize("change", [
    None, {"upstream_id": "unreviewed"}, {"usage_type": "BYOK"},
    {"input_modalities": ("text", "image")}, {"id": "wrong-route"},
])
def test_confidential_ai_badge_requires_current_exact_route(
    monkeypatch: pytest.MonkeyPatch, managed_text: ModelEndpoint, change: dict | None,
) -> None:
    if change is None:
        monkeypatch.delitem(MODEL_ENDPOINTS, managed_text.id)
    else:
        monkeypatch.setitem(MODEL_ENDPOINTS, managed_text.id, replace(managed_text, **change))
    view = _provider_view(PROVIDERS["confidential-ai"])
    assert view["confidential_inference_verified"] is False
    assert view["confidential_inference_label"] == "Not verified"
    assert view["privacy_tier"] == "ZDR"


def test_gateway_detail_does_not_claim_all_upstream_inference_is_verified(client: TestClient) -> None:
    response = client.get("/providers/trustedrouter")
    assert response.status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")
    labels = {cell.get_text(strip=True) for cell in soup.select(".panel-body table th")}
    assert "Confidential compute" not in labels
    assert "Provider E2EE" not in labels
    assert "Verified confidential inference" not in labels
    assert "Gateway only" in response.text


@pytest.mark.usefixtures("managed_text", "no_phala_embedding")
def test_provider_cards_show_independent_scoped_privacy_badges(client: TestClient) -> None:
    soup = BeautifulSoup(client.get("/providers").text, "html.parser")
    assert soup.select_one("select[data-provider-privacy]") is not None
    for card in soup.select("[data-provider-row]"):
        provider = PROVIDERS[str(card["data-provider-id"])]
        zdr = provider.provider_zero_data_retention is True or provider.prepaid_zero_data_retention
        confidential = provider.provider_confidential_compute is True and provider.provider_e2ee is True and zdr
        badges = card.select_one(".provider-card-trust")
        if provider.slug == "confidential-ai":
            assert not confidential
            assert "one route" in badges.select_one('[data-privacy="confidential"]').get_text()
            assert card["data-trusted"] == "false"
            confidential = True
        assert bool(badges.select('[data-privacy="confidential"]')) is confidential
        assert bool(badges.select('[data-privacy="zdr"]')) is zdr
        assert card["data-confidential"] == str(confidential).lower()
        assert card["data-zdr"] == str(zdr).lower()
        if zdr and provider.provider_zero_data_retention is not True:
            assert "TR-funded" in badges.select_one('[data-privacy="zdr"]').get_text()


def test_model_cards_put_privacy_next_to_the_model_name(client: TestClient) -> None:
    from trusted_router.catalog import MODELS
    from trusted_router.dashboard import _model_view

    soup = BeautifulSoup(client.get("/models").text, "html.parser")
    confidential_count = zdr_count = 0
    for card in soup.select("[data-model-card]"):
        view = _model_view(MODELS[str(card["data-model-id"])], test_mode=True)
        # The row shows one badge: the strongest level any of the model's routes proves.
        badge = card.select_one('[data-col="privacy"] [data-privacy]')
        level = badge["data-privacy"] if badge else None
        if view["e2e_available"]:
            assert level in {"confidential", "trusted"}, card["data-model-id"]
        elif view["zdr_available"]:
            assert level == "zdr", card["data-model-id"]
        else:
            assert level is None, card["data-model-id"]
        confidential_count += bool(view["e2e_available"])
        zdr_count += bool(view["zdr_available"])
    assert confidential_count > 0
    assert zdr_count > confidential_count
    assert "TR router attested" not in soup.get_text()


def test_serving_provider_badges_respect_exact_route_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(
        PROVIDERS, "phala", replace(PROVIDERS["phala"], provider_e2ee=True,
                                   provider_confidential_compute=True, provider_zero_data_retention=True)
    )
    base = next(iter(MODEL_ENDPOINTS.values()))
    passthrough = replace(base, provider="phala", usage_type="Credits", upstream_id="openai/gpt-5")
    confidential = replace(passthrough, upstream_id="phala/test-model")
    views = _endpoint_provider_views([passthrough], fallback_provider="phala")
    assert views[0]["confidential_available"] is False
    assert views[0]["zdr_available"] is False
    views = _endpoint_provider_views([confidential, passthrough], fallback_provider="phala")
    assert len(views) == 1
    assert views[0]["confidential_available"] is True
    assert views[0]["zdr_available"] is True
    views = _endpoint_provider_views([], fallback_provider="phala")
    assert views[0]["confidential_available"] is False
    assert views[0]["zdr_available"] is False


def test_serving_provider_badges_keep_byok_separate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(PROVIDERS, "openai", replace(
        PROVIDERS["openai"], provider_zero_data_retention=False, prepaid_zero_data_retention=True,
        provider_confidential_compute=False, provider_e2ee=False,
    ))
    base = replace(next(iter(MODEL_ENDPOINTS.values())), provider="openai",
                   model_id="openai/gpt-4.1", upstream_id="gpt-4.1")
    for usage, expected in [("Credits", True), ("BYOK", False)]:
        views = _endpoint_provider_views([replace(base, usage_type=usage)], fallback_provider="openai")
        assert views[0]["zdr_available"] is expected
        assert views[0]["confidential_available"] is False


@pytest.mark.parametrize("compute,e2ee,zdr", tuple(product((True, False, None), repeat=3)))
def test_detail_route_badges_require_all_three_flags(
    compute: bool | None, e2ee: bool | None, zdr: bool | None
) -> None:
    from trusted_router.dashboard import _env

    template = _env().get_template("public/_provider_privacy_badges.html")
    html = template.module.provider_privacy_badges({
        "provider_confidential_compute": compute,
        "provider_e2ee": e2ee,
        "provider_zero_data_retention": zdr,
    })
    soup = BeautifulSoup(html, "html.parser")
    assert soup.get_text(strip=True)
    assert bool(soup.select('[data-privacy="confidential"]')) is (compute is True and e2ee is True and zdr is True)
    assert bool(soup.select('[data-privacy="zdr"]')) is (zdr is True)


def test_verified_provider_routes_are_visible_before_overflow() -> None:
    base = replace(next(iter(MODEL_ENDPOINTS.values())), model_id="test/model", usage_type="Credits")
    routes = [replace(base, provider=slug) for slug in ["novita", "openai", "tinfoil"]]
    views = _endpoint_provider_views(routes, fallback_provider="novita")
    assert views[0]["slug"] == "tinfoil"
    assert views[0]["confidential_available"] is True
