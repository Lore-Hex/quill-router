"""The model page a sign-up began on carries into the welcome page's first call."""
from __future__ import annotations

from dataclasses import replace
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from trusted_router import first_call_model as module
from trusted_router.catalog import MODELS, Model, ModelEndpoint
from trusted_router.config import Settings
from trusted_router.first_call_model import (
    DEFAULT_FIRST_CALL_MODEL,
    first_call_model,
    live_check_model,
    model_from_page_path,
)
from trusted_router.main import create_app
from trusted_router.oauth_provider import OAuthUserInfo

CHOSEN = "example/chosen-model"
STARTER_CREDIT = 30_000


@pytest.fixture
def catalog(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """One callable chat model on one prepaid route, separate from real prices."""
    base = Model(id=CHOSEN, name="Chosen", provider="openai", context_length=8_000)
    models = {CHOSEN: base}
    routes = {CHOSEN: [ModelEndpoint(
        id=f"{CHOSEN}@openai/prepaid", model_id=CHOSEN, provider="openai", usage_type="Credits",
        prompt_price_microdollars_per_million_tokens=1_000_000,
        completion_price_microdollars_per_million_tokens=5_000_000,
    )]}
    monkeypatch.setattr(module, "MODELS", models)
    monkeypatch.setattr(module, "endpoints_for_model", lambda model_id: routes.get(model_id, []))
    return {"models": models, "routes": routes}


@pytest.mark.parametrize(("path", "expected"), [
    (f"/models/{CHOSEN}", CHOSEN),
    (f"/models/{CHOSEN}/", CHOSEN),
    ("/models/Example/Chosen-Model", CHOSEN),
    ("/models/example%2Fchosen-model", CHOSEN),
    (f"/models/{CHOSEN}/pricing", CHOSEN),
    (f"/models/{CHOSEN}/not-a-section", None),
    ("/models/example/gone", None),
    ("/models/", None),
    ("/models", None),
    (f"/compare/models/{CHOSEN}/vs/{CHOSEN}", None),
    ("/", None),
    (None, None),
])
def test_model_from_page_path(catalog: dict[str, Any], path: str | None, expected: str | None) -> None:
    assert model_from_page_path(path) == expected


@pytest.mark.parametrize("change", [
    {"supports_chat": False},
    {"internal_only": True},
    {"output_modalities": ("text", "image")},
])
def test_models_a_new_account_cannot_chat_with_are_not_carried(
    catalog: dict[str, Any], change: dict[str, Any],
) -> None:
    catalog["models"][CHOSEN] = replace(catalog["models"][CHOSEN], **change)
    assert first_call_model(CHOSEN) is None


def test_a_model_without_a_prepaid_route_is_not_carried(catalog: dict[str, Any]) -> None:
    catalog["routes"][CHOSEN] = [replace(catalog["routes"][CHOSEN][0], usage_type="BYOK")]
    assert first_call_model(CHOSEN) is None


def test_live_check_leaves_credit_for_the_first_real_requests(catalog: dict[str, Any]) -> None:
    # 32 prompt tokens at $1 and 512 completion tokens at $5 per million.
    cost = 32 + 512 * 5
    assert live_check_model(CHOSEN, cost * 3) == CHOSEN
    assert live_check_model(CHOSEN, cost * 3 - 1) == DEFAULT_FIRST_CALL_MODEL
    # The dearest prepaid route decides, because routing may pick it.
    catalog["routes"][CHOSEN].append(
        replace(catalog["routes"][CHOSEN][0], completion_price_microdollars_per_million_tokens=500_000_000)
    )
    assert live_check_model(CHOSEN, cost * 3) == DEFAULT_FIRST_CALL_MODEL
    assert live_check_model(None, STARTER_CREDIT) == DEFAULT_FIRST_CALL_MODEL


def test_the_default_route_is_in_the_catalog() -> None:
    assert DEFAULT_FIRST_CALL_MODEL in MODELS
    assert first_call_model(DEFAULT_FIRST_CALL_MODEL) is None


def _signup(client: TestClient, referer: str, *, next_path: str | None = None) -> str:
    login = client.get(
        "/auth/google/login", params={"next": next_path} if next_path else None,
        headers={"referer": f"http://testserver{referer}"}, follow_redirects=False,
    )
    state = parse_qs(urlsplit(login.headers["location"]).query)["state"][0]

    async def fake_exchange(**_: Any) -> str:
        return "access-token"  # noqa: S105

    async def fake_fetch_user(**_: Any) -> OAuthUserInfo:
        return OAuthUserInfo(sub="1", email="dev@example.com", email_verified=True, display_name="Dev")

    with (
        patch("trusted_router.routes.oauth.exchange_code", fake_exchange),
        patch("trusted_router.routes.oauth.fetch_user", fake_fetch_user),
    ):
        response = client.get(f"/google_oauth_callback?code=c&state={state}", follow_redirects=False)
    assert response.status_code == 302
    return str(response.headers["location"])


@pytest.fixture
def google_client() -> Any:
    settings = Settings(
        environment="local",
        google_client_id="google-test-client",
        google_client_secret="google-test-secret",  # noqa: S106 - test fixture
        google_oauth_redirect_url="http://testserver/google_oauth_callback",
    )
    with TestClient(create_app(settings, init_observability=False)) as client:
        yield client


def test_signup_from_a_model_page_starts_with_that_model(
    google_client: TestClient, catalog: dict[str, Any],
) -> None:
    location = _signup(google_client, f"/models/{CHOSEN}?utm_source=x")
    assert location == f"/console/welcome?first=1&model={CHOSEN}"
    page = BeautifulSoup(google_client.get(location).text, "html.parser")
    assert page.select_one("[data-first-call-flow]")["data-model"] == CHOSEN
    assert page.select_one("[data-chosen-model] code").get_text() == CHOSEN
    assert f"to ask {CHOSEN}:" in page.select_one("#welcome-agent-message").get_text()
    for sample in ("welcome-python-code", "welcome-js-code", "welcome-curl-code"):
        text = page.select_one(f"#{sample}").get_text()
        assert CHOSEN in text and DEFAULT_FIRST_CALL_MODEL not in text


def test_a_dear_model_stays_in_the_samples_but_not_the_live_check(
    google_client: TestClient, catalog: dict[str, Any],
) -> None:
    catalog["routes"][CHOSEN][0] = replace(
        catalog["routes"][CHOSEN][0], completion_price_microdollars_per_million_tokens=50_000_000
    )
    page = BeautifulSoup(google_client.get(_signup(google_client, f"/models/{CHOSEN}")).text, "html.parser")
    assert page.select_one("[data-first-call-flow]")["data-model"] == DEFAULT_FIRST_CALL_MODEL
    assert CHOSEN in page.select_one("#welcome-python-code").get_text()


def test_signups_from_other_pages_and_app_flows_are_unchanged(
    google_client: TestClient, catalog: dict[str, Any],
) -> None:
    assert _signup(google_client, "/pricing") == "/console/welcome?first=1"
    page = BeautifulSoup(google_client.get("/console/welcome?first=1").text, "html.parser")
    assert page.select_one("[data-first-call-flow]")["data-model"] == DEFAULT_FIRST_CALL_MODEL
    assert page.select_one("[data-chosen-model]") is None
    assert "to ask DeepSeek Flash:" in page.select_one("#welcome-agent-message").get_text()
    assert DEFAULT_FIRST_CALL_MODEL in page.select_one("#welcome-curl-code").get_text()


def test_an_explicit_next_page_wins_over_the_model(
    google_client: TestClient, catalog: dict[str, Any],
) -> None:
    assert _signup(google_client, f"/models/{CHOSEN}", next_path="/console/credits") == "/console/credits"


def test_an_unknown_model_in_the_address_is_ignored(google_client: TestClient) -> None:
    _signup(google_client, "/pricing")
    response = google_client.get("/console/welcome", params={"first": 1, "model": '"><script>x'})
    assert response.status_code == 200
    assert "<script>x" not in response.text
    page = BeautifulSoup(response.text, "html.parser")
    assert page.select_one("[data-first-call-flow]")["data-model"] == DEFAULT_FIRST_CALL_MODEL
