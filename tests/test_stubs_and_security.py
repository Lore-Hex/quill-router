from __future__ import annotations

import datetime as dt
import io
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import ValidationError

from tests.fakes.production_storage import PRODUCTION_SPANNER_STORAGE
from tests.private_repository import mentions as private_repository_mentions
from tests.route_inventory import route_methods
from trusted_router.catalog import MODELS
from trusted_router.config import Settings
from trusted_router.homepage import public_catalog_claim
from trusted_router.main import create_app
from trusted_router.money import DEFAULT_SIGNUP_CREDIT_MICRODOLLARS
from trusted_router.og import og_image_svg, pricing_og_image_svg
from trusted_router.provider_contracts import CONFIDENTIAL_AI_MODEL, PHALA_QWEN_EMBED
from trusted_router.routes.workspaces import MAX_WORKSPACE_MEMBER_MUTATIONS
from trusted_router.routing import canonical_model_id
from trusted_router.secrets import LocalKeyFile
from trusted_router.sentry_config import before_send
from trusted_router.storage import STORE, InMemoryStore
from trusted_router.typed_balance import live_credit_summary

TEST_BYOK_KMS_KEY_NAME = (
    "projects/test/locations/us-central1/keyRings/trusted-router/cryptoKeys/byok-envelope"
)


def test_signup_credit_defaults_stay_aligned() -> None:
    assert DEFAULT_SIGNUP_CREDIT_MICRODOLLARS == 30_000
    assert Settings(environment="test").signup_trial_credit_microdollars == 30_000


TEST_SES_SETTINGS = {
    "aws_access_key_id": "test-access-key",
    "aws_secret_access_key": "test-secret-key",
    "ses_from_email": "noreply@example.com",
}


def test_stubbed_endpoints_are_explicit(client: TestClient) -> None:
    cases = [
        ("POST", "/v1/rerank", 501, "endpoint_not_supported"),
        ("POST", "/v1/audio/speech", 501, "endpoint_not_supported"),
        ("POST", "/v1/videos", 501, "endpoint_not_supported"),
        ("GET", "/v1/guardrails", 501, "endpoint_not_supported"),
        ("POST", "/v1/credits/coinbase", 410, "deprecated"),
        ("GET", "/v1/private/models/foo/bar", 404, "private_models_not_supported"),
    ]
    for method, path, status, type_ in cases:
        resp = client.request(method, path)
        assert resp.status_code == status, path
        assert resp.json()["error"]["type"] == type_


def test_content_storage_cannot_be_enabled(
    client: TestClient, user_headers: dict[str, str]
) -> None:
    workspaces = client.get("/v1/workspaces", headers=user_headers).json()["data"]
    workspace_id = workspaces[0]["id"]
    resp = client.patch(
        f"/v1/workspaces/{workspace_id}",
        headers=user_headers,
        json={"content_storage_enabled": True},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["type"] == "content_storage_disabled"


def test_content_storage_rejection_does_not_partially_rename_workspace(
    client: TestClient,
    user_headers: dict[str, str],
) -> None:
    workspace = client.get("/v1/workspaces", headers=user_headers).json()["data"][0]

    resp = client.patch(
        f"/v1/workspaces/{workspace['id']}",
        headers=user_headers,
        json={"name": "Should Not Stick", "content_storage_enabled": True},
    )

    assert resp.status_code == 400
    unchanged = client.get(f"/v1/workspaces/{workspace['id']}", headers=user_headers).json()["data"]
    assert unchanged["name"] == workspace["name"]


def test_users_cannot_select_another_users_workspace(client: TestClient) -> None:
    alice_headers = {"x-trustedrouter-user": "alice@example.com"}
    bob_headers = {"x-trustedrouter-user": "bob@example.com"}
    workspace_id = client.get("/v1/workspaces", headers=alice_headers).json()["data"][0]["id"]

    resp = client.get(
        f"/v1/workspaces/{workspace_id}",
        headers={**bob_headers, "x-trustedrouter-workspace": workspace_id},
    )
    assert resp.status_code == 403
    assert resp.json()["error"]["type"] == "forbidden"


def test_management_keys_are_pinned_to_their_workspace(
    client: TestClient, user_headers: dict[str, str]
) -> None:
    personal_key = client.post("/v1/keys", headers=user_headers, json={"name": "personal"}).json()
    personal_workspace_id = personal_key["data"]["workspace_id"]
    org = client.post("/v1/workspaces", headers=user_headers, json={"name": "Org"}).json()["data"]
    org_headers = {**user_headers, "x-trustedrouter-workspace": org["id"]}
    org_management_key = client.post(
        "/v1/keys",
        headers=org_headers,
        json={"name": "org management", "management": True},
    ).json()["key"]
    management_headers = {"authorization": f"Bearer {org_management_key}"}

    workspace_resp = client.get(
        f"/v1/workspaces/{personal_workspace_id}", headers=management_headers
    )
    assert workspace_resp.status_code == 403
    assert workspace_resp.json()["error"]["type"] == "forbidden"

    key_resp = client.get(f"/v1/keys/{personal_key['data']['hash']}", headers=management_headers)
    assert key_resp.status_code == 404
    assert key_resp.json()["error"]["type"] == "not_found"

    create_resp = client.post(
        "/v1/keys",
        headers=management_headers,
        json={"name": "cross workspace", "workspace_id": personal_workspace_id},
    )
    assert create_resp.status_code == 403
    assert create_resp.json()["error"]["type"] == "forbidden"

    checkout_resp = client.post(
        "/v1/billing/checkout",
        headers=management_headers,
        json={"workspace_id": personal_workspace_id, "amount": 25},
    )
    assert checkout_resp.status_code == 403
    assert checkout_resp.json()["error"]["type"] == "forbidden"


def test_users_have_uuid_ids_not_email_identifiers(
    client: TestClient, user_headers: dict[str, str]
) -> None:
    org = client.post("/v1/workspaces", headers=user_headers, json={"name": "Org"}).json()["data"]
    org_headers = {**user_headers, "x-trustedrouter-workspace": org["id"]}
    STORE.add_members(org["id"], ["bob@example.com"], role="member")
    members = client.get("/v1/organization/members", headers=org_headers).json()["data"]
    member = next(item for item in members if item["email"] == "bob@example.com")
    assert member["user_id"] != "bob@example.com"

    remove = client.post(
        f"/v1/workspaces/{org['id']}/members/remove",
        headers=org_headers,
        json={"members": ["bob@example.com"]},
    )
    assert remove.status_code == 200
    members = client.get("/v1/organization/members", headers=org_headers).json()["data"]
    assert all(item["email"] != "bob@example.com" for item in members)


@pytest.mark.parametrize(
    ("suffix", "field_name"),
    [("remove", "user_ids")],
)
def test_workspace_member_mutations_reject_oversized_batches_before_member_store_work(
    client: TestClient,
    user_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    suffix: str,
    field_name: str,
) -> None:
    workspace = client.post(
        "/v1/workspaces",
        headers=user_headers,
        json={"name": "Bounded membership"},
    ).json()["data"]
    headers = {**user_headers, "x-trustedrouter-workspace": workspace["id"]}
    member_store_calls: list[str] = []

    def unexpected_member_store_work(*_args: object, **_kwargs: object) -> None:
        member_store_calls.append("called")
        raise AssertionError("oversized membership mutation reached Store work")

    monkeypatch.setattr(InMemoryStore, "find_user_by_email", unexpected_member_store_work)
    monkeypatch.setattr(InMemoryStore, "add_members", unexpected_member_store_work)
    monkeypatch.setattr(InMemoryStore, "remove_members", unexpected_member_store_work)

    response = client.post(
        f"/v1/workspaces/{workspace['id']}/members/{suffix}",
        headers=headers,
        json={field_name: ["duplicate@example.com"] * (MAX_WORKSPACE_MEMBER_MUTATIONS + 1)},
    )

    assert response.status_code == 400
    assert response.json()["error"]["type"] == "bad_request"
    assert member_store_calls == []


def test_workspace_member_mutations_deduplicate_before_store(
    client: TestClient,
    user_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = client.post(
        "/v1/workspaces",
        headers=user_headers,
        json={"name": "Deduplicated membership"},
    ).json()["data"]
    headers = {**user_headers, "x-trustedrouter-workspace": workspace["id"]}
    removed: list[str] = []

    def capture_remove(
        _store: InMemoryStore,
        _workspace_id: str,
        identifiers: list[str],
    ) -> None:
        removed.extend(identifiers)

    monkeypatch.setattr(InMemoryStore, "remove_members", capture_remove)

    remove_response = client.post(
        f"/v1/workspaces/{workspace['id']}/members/remove",
        headers=headers,
        json={"user_ids": [" User-1 ", "user-1", "User-2"]},
    )

    assert remove_response.status_code == 200
    assert removed == ["User-1", "User-2"]
    assert remove_response.json()["data"]["removed"] == 2


def test_api_key_secrets_are_salted(client: TestClient, user_headers: dict[str, str]) -> None:
    created = client.post("/v1/keys", headers=user_headers, json={"name": "salted"}).json()
    key_id = created["data"]["hash"]
    api_key = STORE.api_keys.keys[key_id]
    assert api_key.salt
    assert api_key.secret_hash
    assert api_key.lookup_hash
    assert api_key.secret_hash != key_id
    assert api_key.lookup_hash != api_key.secret_hash
    assert STORE.get_key_by_raw(created["key"]) is api_key


def test_local_key_file_accepts_operator_aliases(tmp_path: Path) -> None:
    key_file = tmp_path / "keys.private"
    key_file.write_text(
        "\n".join(
            [
                "CLAUDE_API_KEY=anthropic-value",
                "CHATGPT_API_KEY=openai-value",
                "STRIPE_KEY=stripe-value",
                "GOOGLE_CLOUD_PROJECT=vertex-project",
                "GOOGLE_CLOUD_REGION=europe-west4",
            ]
        ),
        encoding="utf-8",
    )
    keys = LocalKeyFile(key_file)
    assert keys.get("ANTHROPIC_API_KEY") == "anthropic-value"
    assert keys.get("OPENAI_API_KEY") == "openai-value"
    assert keys.get("STRIPE_SECRET_KEY") == "stripe-value"
    assert keys.get("VERTEX_PROJECT_ID") == "vertex-project"
    assert keys.get("VERTEX_LOCATION") == "europe-west4"


def test_dashboard_and_trust_pages_are_real_surfaces(client: TestClient) -> None:
    dashboard = client.get("/")
    assert dashboard.status_code == 200
    page = BeautifulSoup(dashboard.text, "html.parser")
    hrefs = {anchor["href"] for anchor in page.select("a[href]")}
    # Landscape homepage: a headline, a sign-up call to action, and a
    # migration module whose base_url swap uses the configured API base URL.
    assert page.select_one("#top h1").get_text(strip=True)
    assert page.select_one('#top [data-homepage-cta][data-action="open-signin"]')
    migrate = page.select_one("section#migrate")
    assert migrate is not None
    assert f'base_url="{client.app.state.settings.api_base_url}"' in migrate.get_text()
    # The evidence a visitor can check: live status, provider policies, the
    # trust page and the public SDK source.
    assert {"/status", "/providers", "/trust", "https://github.com/Lore-Hex/trusted-router-py"} <= hrefs
    # Every routing alias the page offers is a model the router serves.
    aliases = {element["data-alias"] for element in page.select("[data-alias]")}
    assert aliases
    assert all(canonical_model_id(alias) in MODELS for alias in aliases), aliases
    # Press coverage: every logo is described and served, every story links
    # out over https.
    press = page.select_one("section#press")
    assert press is not None and press.select_one("h2").get_text(strip=True)
    logos = press.select("img")
    assert logos and all(logo.get("alt") for logo in logos)
    for logo in logos:
        assert client.get(logo["src"]).status_code == 200, logo["src"]
    stories = [anchor["href"] for anchor in press.select("a[href]")]
    assert stories and all(href.startswith("https://") for href in stories)
    # The public, cacheable homepage carries no account UI and no secret: the
    # old inline console (signup form, workspace picker, key reveal) is gone.
    assert not page.select("[data-copy-secret], #keyReveal, #signupForm, #workspaceSelect")
    assert "sk-tr-v1-" not in dashboard.text
    # Sign-in dialog: the wallet option needs no OAuth configuration, so it is
    # always offered; OAuth buttons depend on settings (tested elsewhere).
    assert page.select_one('#signinModal [data-action="metamask-signin"]')
    assert page.select_one('[data-action="open-signin"]')
    # Static assets are release-cache-busted so a redeployed page does not
    # render with a day-old browser-cached CSS file.
    assert page.select_one('script[defer][src^="/static/dashboard.js?v="]')
    for stylesheet in ("/static/tokens.css?v=", "/static/homepage/application.css?v="):
        assert page.select_one(f'link[rel="stylesheet"][href^="{stylesheet}"]'), stylesheet

    providers_json = client.get("/providers", headers={"accept": "application/json"})
    assert providers_json.status_code == 200
    assert providers_json.headers["content-type"].startswith("application/json")
    provider_rows = providers_json.json()["data"]

    # The providers page labels each provider from the same data the API
    # publishes. "Verified confidential" needs provider compute, E2EE and ZDR
    # together; the gateway itself is not an upstream provider and gets no card.
    providers_page = client.get("/providers", headers={"accept": "text/html"})
    assert providers_page.status_code == 200
    providers_html = BeautifulSoup(providers_page.text, "html.parser")
    # The page states that its labels describe the upstream provider, not the
    # gateway, ahead of the cards.
    disclaimer = providers_html.select_one("[data-upstream-provider-disclaimer]")
    assert disclaimer is not None and disclaimer.get_text(strip=True)
    assert providers_page.text.index("data-upstream-provider-disclaimer") < providers_page.text.index("data-provider-row")
    cards = {card["data-provider-id"]: card for card in providers_html.select("[data-provider-row]")}
    published = {row["id"]: row for row in provider_rows}
    assert set(cards) == set(published) - {"trustedrouter"}
    for provider_id, card in cards.items():
        row = published[provider_id]
        zdr = row["provider_zero_data_retention"] is True or row["prepaid_zero_data_retention"] is True
        confidential = row["provider_confidential_compute"] is True and row["provider_e2ee"] is True and zdr
        scoped_model = {"confidential-ai": CONFIDENTIAL_AI_MODEL, "phala": PHALA_QWEN_EMBED}.get(provider_id)
        if scoped_model is not None:
            # Its only grant is on an endpoint, never on the provider record.
            assert row["provider_e2ee"] is False
            if scoped_model in MODELS:
                routes = client.get(f"/v1/models/{scoped_model}/endpoints")
                assert routes.status_code == 200
                confidential = any(
                    route["endpoint_id"] == f"{scoped_model}@{provider_id}/prepaid"
                    and route["usage_type"] == "Credits"
                    and route["trustedrouter"]["privacy_tier"] == (4 if provider_id == "confidential-ai" else 3)
                    and route["trustedrouter"]["provider_confidential_compute"] is True
                    and route["trustedrouter"]["provider_e2ee"] is True
                    and route["trustedrouter"]["provider_zero_data_retention"] is True
                    for route in routes.json()["data"]
                )
            if confidential:
                assert "one route" in card.select_one('[data-privacy="confidential"]').get_text()
        assert card["data-trusted"] == ("true" if row["trusted_provider"] else "false"), provider_id
        assert card["data-zdr"] == ("true" if zdr else "false"), provider_id
        assert card["data-confidential"] == ("true" if confidential else "false"), provider_id
    assert any(card["data-confidential"] == "true" for card in cards.values())
    assert any(card["data-confidential"] == "false" for card in cards.values())
    assert [item["id"] for item in provider_rows[:2]] == ["trustedrouter", "tinfoil"]
    display_groups = [
        0
        if item["id"] == "trustedrouter"
        else 1
        if item["provider_confidential_compute"] is True and item["provider_e2ee"] is True
        and (item["provider_zero_data_retention"] is True or item["prepaid_zero_data_retention"])
        else 2
        if item["provider_zero_data_retention"] is True
        or item["prepaid_zero_data_retention"] is True
        else 3
        for item in provider_rows
    ]
    assert display_groups == sorted(display_groups)
    tinfoil = next(item for item in provider_rows if item["id"] == "tinfoil")
    assert tinfoil["provider_e2ee"] is True
    openai = next(item for item in provider_rows if item["id"] == "openai")
    assert openai["provider_zero_data_retention"] is False
    assert openai["provider_confidential_compute"] is None
    google_ai_studio = next(item for item in provider_rows if item["id"] == "google-ai-studio")
    google_vertex = next(item for item in provider_rows if item["id"] == "google-vertex")
    assert google_ai_studio["provider_zero_data_retention"] is False
    assert google_ai_studio["supports_byok"] is True
    assert google_vertex["provider_zero_data_retention"] is False
    assert google_vertex["supports_byok"] is True
    anthropic = next(item for item in provider_rows if item["id"] == "anthropic")
    assert anthropic["provider_zero_data_retention"] is False
    together = next(item for item in provider_rows if item["id"] == "together")
    assert together["provider_zero_data_retention"] is True
    nebius = next(item for item in provider_rows if item["id"] == "nebius")
    assert nebius["provider_zero_data_retention"] is True
    deepseek = next(item for item in provider_rows if item["id"] == "deepseek")
    assert deepseek["provider_zero_data_retention"] is False

    js = client.get("/static/dashboard.js")
    assert js.status_code == 200
    assert "moneyFromMicrodollars" in js.text
    # Marketing-side JS now drives the wallet flow but no longer talks to /v1/signup.
    assert "/v1/auth/wallet/challenge" in js.text
    assert "/v1/auth/wallet/verify" in js.text
    assert "eth_requestAccounts" in js.text
    assert 'trackFunnelEvent("landing_engaged")' in js.text
    assert 'document.visibilityState !== "visible"' in js.text
    assert 'fetch("/analytics/events"' in js.text
    assert "alert(" not in js.text

    css = client.get("/static/dashboard.css")
    assert css.status_code == 200
    assert ".quill-ad" in css.text
    assert ".signin-modal" in css.text


def test_signup_creates_management_key_and_rejects_duplicate_email(client: TestClient) -> None:
    created = client.post("/v1/signup", json={"email": "Alpha@Example.com"})
    assert created.status_code == 201, created.text
    data = created.json()["data"]
    assert data["key"].startswith("sk-tr-v1-")
    assert data["email"] == "alpha@example.com"
    assert data["management"] is True
    assert data["user_id"] != "alpha@example.com"
    assert data["trial_credit_microdollars"] == 30_000
    assert live_credit_summary(data["workspace_id"])["total_credits"] == 30_000

    headers = {"authorization": f"Bearer {data['key']}"}
    workspaces = client.get("/v1/workspaces", headers=headers)
    assert workspaces.status_code == 200
    assert workspaces.json()["data"][0]["id"] == data["workspace_id"]

    duplicate = client.post("/v1/signup", json={"email": "alpha@example.com"})
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["type"] == "already_registered"
    assert live_credit_summary(data["workspace_id"])["total_credits"] == 30_000


def test_signup_validates_email(client: TestClient) -> None:
    resp = client.post("/v1/signup", json={"email": "not-an-email"})
    assert resp.status_code == 400
    assert resp.json()["error"]["type"] == "bad_request"


def test_email_signup_closed_when_flag_off(test_settings: Settings) -> None:
    # Default posture in prod: plain-email signup is closed to stop
    # credit-farming via disposable addresses. Google/GitHub/wallet unaffected.
    closed = test_settings.model_copy(update={"email_signup_enabled": False})
    closed_client = TestClient(create_app(closed, init_observability=False))
    resp = closed_client.post("/v1/signup", json={"email": "farm@gonebox.email"})
    assert resp.status_code == 403, resp.text
    assert resp.json()["error"]["type"] == "forbidden"


def test_signup_credit_can_be_disabled_explicitly() -> None:
    app = create_app(
        Settings(
            environment="test",
            signup_trial_credit_microdollars=0,
            email_signup_enabled=True,
        ),
        init_observability=False,
    )
    with TestClient(app) as zero_credit_client:
        created = zero_credit_client.post(
            "/v1/signup",
            json={"email": "no-starter@example.com"},
        )

    assert created.status_code == 201, created.text
    data = created.json()["data"]
    assert data["trial_credit_microdollars"] == 0
    assert live_credit_summary(data["workspace_id"])["total_credits"] == 0


def test_negative_signup_credit_is_rejected() -> None:
    with pytest.raises(ValidationError, match="cannot be negative"):
        Settings(signup_trial_credit_microdollars=-1)


def test_secondary_workspace_does_not_repeat_signup_credit(
    client: TestClient,
) -> None:
    signup = client.post(
        "/v1/signup",
        json={"email": "secondary-workspace@example.com"},
    )
    assert signup.status_code == 201, signup.text
    signup_data = signup.json()["data"]
    headers = {"x-trustedrouter-user": signup_data["email"]}

    created = client.post(
        "/v1/workspaces",
        headers=headers,
        json={"name": "Second workspace"},
    )

    assert created.status_code == 201, created.text
    second_id = created.json()["data"]["id"]
    assert live_credit_summary(signup_data["workspace_id"])["total_credits"] == 30_000
    assert live_credit_summary(second_id)["total_credits"] == 0


def test_production_dashboard_does_not_default_to_dev_user_header() -> None:
    from trusted_router.dashboard import dashboard_html

    html = dashboard_html(
        Settings(
            **TEST_SES_SETTINGS,
            environment="production",
            service_surface="control",
            attribution_cookie_secret="attribution-cookie-" + "a" * 32,
            stripe_webhook_secret="whsec_test",  # noqa: S106
            stripe_secret_key="sk_test",  # noqa: S106
            sentry_dsn="https://example@example.ingest.sentry.io/1",
            **PRODUCTION_SPANNER_STORAGE,
            byok_kms_key_name=TEST_BYOK_KMS_KEY_NAME,
        )
    )

    assert '"environment": "production"' in html
    assert '"defaultDevUser": ""' in html
    assert "alpha@trustedrouter.local" not in html


def test_dashboard_emits_open_graph_and_twitter_card(
    client: TestClient, previous_theme: None
) -> None:
    dashboard = client.get("/")
    assert dashboard.status_code == 200
    assert '<link rel="icon" href="/favicon.ico" sizes="any">' in dashboard.text
    assert '<link rel="icon" type="image/svg+xml" href="/static/favicon.svg">' in dashboard.text
    assert '<link rel="apple-touch-icon" href="/static/apple-touch-icon.png">' in dashboard.text
    title = "TrustedRouter: Encrypt all your AI chats"
    description = (f"Browse {public_catalog_claim()} with one OpenAI-compatible API. "
                   "Choose an end-to-end encrypted route to run confidentially.")
    social_card = "https://trustedrouter.com/static/homepage/social-card-v2.jpg"
    assert 'property="og:type" content="website"' in dashboard.text
    assert f'property="og:title" content="{title}"' in dashboard.text
    assert f'property="og:description" content="{description}"' in dashboard.text
    assert 'property="og:url" content="https://trustedrouter.com/"' in dashboard.text
    assert f'property="og:image" content="{social_card}"' in dashboard.text
    assert 'property="og:image:type" content="image/jpeg"' in dashboard.text
    assert 'property="og:image:width" content="1200"' in dashboard.text
    assert 'property="og:image:height" content="630"' in dashboard.text
    assert 'name="twitter:card" content="summary_large_image"' in dashboard.text
    assert f'name="twitter:title" content="{title}"' in dashboard.text
    assert f'name="twitter:description" content="{description}"' in dashboard.text
    assert f'name="twitter:image" content="{social_card}"' in dashboard.text
    assert f'<meta name="description" content="{description}">' in dashboard.text
    assert f"<title>{title}</title>" in dashboard.text


def test_og_svg_copy_matches_current_positioning() -> None:
    svg = og_image_svg(Settings())

    assert "End-to-End Encrypted Router" in svg
    assert "1,000+ models. One verifiable prompt path." in svg
    assert "base_url=https://api.quillrouter.com/v1" in svg
    assert "api.trustedrouter.com" not in svg


def test_pricing_og_svg_matches_five_point_five_percent_policy() -> None:
    svg = pricing_og_image_svg(Settings())

    assert "5.5% markup" in svg
    assert "on prepaid model cost" in svg
    assert "OpenRouter credit fee" in svg
    assert "5.5%" in svg
    assert "10%" not in svg


def test_og_image_route_serves_png(client: TestClient) -> None:
    response = client.get("/og.png")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.headers["cache-control"] == "max-age=3600, public"
    # PNG signature: 89 50 4E 47 0D 0A 1A 0A
    assert response.content.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(response.content) > 1000  # real image, not a stub

    trust = client.get("/trust")
    assert trust.status_code == 200
    assert trust.headers["content-type"].split(";")[0].strip() == "text/html"
    assert '<link rel="canonical" href="https://trustedrouter.com/trust">' in trust.text
    assert "Trust boundary" in trust.text
    assert "gcp-release.json" in trust.text
    assert "https://github.com/Lore-Hex/quill-router" in trust.text
    assert "https://github.com/Lore-Hex/quill-cloud-proxy" in trust.text
    assert "https://github.com/Lore-Hex/quill-cloud-infra" in trust.text
    # Lore-Hex/quill is private, so a link to it is a 404 for every visitor.
    # The page names it only in the printed release record.
    assert private_repository_mentions(trust.text) == []
    assert "https://github.com/Lore-Hex/trusted-router-js" in trust.text
    assert "https://github.com/Lore-Hex/trustedrouter-provider-check" in trust.text


def test_favicon_assets_are_served(client: TestClient) -> None:
    favicon = client.get("/favicon.ico")
    assert favicon.status_code == 200
    assert favicon.headers["content-type"] == "image/x-icon"
    assert favicon.headers["cache-control"] == "max-age=86400, public"
    assert favicon.content.startswith(b"\x00\x00\x01\x00")
    # The icon is a rounded square. Its corners must be transparent, or Chrome
    # draws white corner artifacts on the dark tab strip.
    with Image.open(io.BytesIO(favicon.content)) as ico:
        sizes = ico.info["sizes"]
        assert {(16, 16), (32, 32), (48, 48)} <= sizes
        for size in sizes:
            frame = ico.ico.getimage(size).convert("RGBA")  # type: ignore[attr-defined]
            width, height = frame.size
            for corner in ((0, 0), (width - 1, 0), (0, height - 1), (width - 1, height - 1)):
                assert frame.getpixel(corner)[3] == 0, (size, corner)

    favicon_head = client.head("/favicon.ico")
    assert favicon_head.status_code == 200
    assert favicon_head.headers["content-type"] == "image/x-icon"
    assert favicon_head.headers["cache-control"] == "max-age=86400, public"

    svg = client.get("/static/favicon.svg")
    assert svg.status_code == 200
    assert svg.headers["content-type"].startswith("image/svg+xml")
    assert b"<svg" in svg.content

    apple = client.get("/static/apple-touch-icon.png")
    assert apple.status_code == 200
    assert apple.headers["content-type"] == "image/png"
    assert apple.content.startswith(b"\x89PNG\r\n\x1a\n")

    release = client.get("/trust/gcp-release.json")
    assert release.status_code == 200
    assert release.json()["platform"] == "gcp-confidential-space"
    assert release.json()["source_repositories"]["control_plane"] == (
        "https://github.com/Lore-Hex/quill-router"
    )
    assert release.json()["source_repositories"]["attested_gateway"] == (
        "https://github.com/Lore-Hex/quill-cloud-proxy"
    )
    assert release.json()["source_repositories"]["provider_check"] == (
        "https://github.com/Lore-Hex/trustedrouter-provider-check"
    )


@pytest.mark.parametrize("path", ["/", "/models"])
def test_pelikan_preloads_and_stylesheet_are_served(client: TestClient, path: str) -> None:
    response = client.get(path)
    assert response.status_code == 200
    font = "/static/fonts/pelikan-v1/ABCPelikanVariable.woff2"
    assert response.text.count(f'href="{font}" as="font" type="font/woff2" crossorigin') == 1
    assert response.text.count('href="/static/fonts/pelikan.css?') == 1
    stylesheet = client.get("/static/fonts/pelikan.css")
    assert stylesheet.status_code == 200
    assert f'src: url("{font}")' in stylesheet.text


def test_static_fonts_force_woff2_media_type(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Some minimal Linux images do not register WOFF2 in /etc/mime.types.
    # Simulate that production environment so the application owns the
    # browser-facing contract instead of relying on the host image.
    monkeypatch.setattr("starlette.responses.guess_type", lambda _path: ("text/plain", None))

    font = client.get("/static/fonts/archivo-latin.woff2")

    assert font.status_code == 200
    assert font.headers["content-type"] == "font/woff2"


def test_static_assets_are_memory_served_with_resilient_cdn_headers(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail_runtime_file_open(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("static asset performed a runtime file read")

    monkeypatch.setattr("anyio.open_file", fail_runtime_file_open)

    plain = client.get("/static/provider-logos/openai.png")
    assert plain.status_code == 200
    assert plain.content.startswith(b"\x89PNG\r\n\x1a\n")
    assert plain.headers["cache-control"] == (
        "public, max-age=86400, s-maxage=604800, "
        "stale-while-revalidate=86400, stale-if-error=604800"
    )

    versioned = client.get("/static/dashboard.js?v=release-123")
    assert versioned.status_code == 200
    assert versioned.headers["cache-control"] == (
        "public, max-age=31536000, immutable"
    )

    head = client.head("/static/dashboard.js?v=release-123")
    assert head.status_code == 200
    assert head.content == b""
    assert int(head.headers["content-length"]) == len(versioned.content)

    unchanged = client.get(
        "/static/dashboard.js?v=release-123",
        headers={"if-none-match": versioned.headers["etag"]},
    )
    assert unchanged.status_code == 304
    assert unchanged.content == b""


def _static_cache_control(release: str | None, query: bytes) -> str:
    from trusted_router.routes.public import STATIC_DIR, _CachedStaticFiles

    static = _CachedStaticFiles(directory=STATIC_DIR, release=release)
    return static._cache_control({"query_string": query})


def test_only_this_release_s_versioned_assets_are_immutable() -> None:
    # During a deploy the control service renders /console pages with its
    # release in ?v= while the public service, still on the previous release,
    # serves /static. An immutable answer for a foreign ?v= would let Cloud CDN
    # keep the previous release's bytes under the new release's URL for a year.
    immutable = "public, max-age=31536000, immutable"
    assert _static_cache_control("9ce6d79", b"v=9ce6d79&flow=console-navigation-v2") == immutable
    assert _static_cache_control("9ce6d79", b"flow=x&v=9ce6d79") == immutable
    assert _static_cache_control("6ab1d93", b"v=9ce6d79&flow=console-navigation-v2") == "no-store"
    assert _static_cache_control("6ab1d93", b"v=6ab1d93&v=9ce6d79") == "no-store"
    assert _static_cache_control("9ce6d79", b"v=%39ce6d79") == immutable
    assert _static_cache_control("9ce6d79", b"v=") == "no-store"
    # A local build's pages use a file-mtime version, so there is nothing to
    # compare against and every ?v= stays immutable.
    assert _static_cache_control("local", b"v=local-1700000000") == immutable
    assert _static_cache_control(None, b"v=anything") == immutable
    assert _static_cache_control("9ce6d79", b"").startswith("public, max-age=86400")


def test_this_process_s_fingerprints_are_immutable_and_foreign_ones_are_not() -> None:
    from trusted_router.homepage import homepage_assets_version
    from trusted_router.views import _auth_styles_version

    immutable = "public, max-age=31536000, immutable"
    auth, home = _auth_styles_version(), homepage_assets_version()
    assert len(auth) == 16 and len(home) == 12
    assert _static_cache_control("9ce6d79", f"v={auth}".encode()) == immutable
    assert _static_cache_control("9ce6d79", f"v={home}".encode()) == immutable
    # The same shapes from another release (control renders /auth pages with
    # its own fingerprint while public, still older, serves /static).
    assert _static_cache_control("9ce6d79", b"v=0123456789abcdef") == "no-store"
    assert _static_cache_control("9ce6d79", b"v=0123456789ab") == "no-store"
    # A hand-written version in a static page keeps its immutable answer.
    assert _static_cache_control("9ce6d79", b"v=2") == immutable
    assert _static_cache_control("9ce6d79", b"v=5") == immutable
    # AWS and Azure releases are `git rev-parse --short` (9 hex here): another
    # release of the running release's own length is foreign too.
    assert _static_cache_control("e2fdd0bcb", b"v=e2fdd0bcb") == immutable
    assert _static_cache_control("e2fdd0bcb", b"v=3195bc529") == "no-store"


def test_the_auth_fingerprint_covers_every_asset_it_versions() -> None:
    import hashlib
    import re

    from trusted_router.brand_theme import brand_theme
    from trusted_router.routes.public import STATIC_DIR
    from trusted_router.views import TEMPLATES_DIR, _auth_styles_version

    template = (TEMPLATES_DIR / "auth" / "_base.html").read_text(encoding="utf-8")
    versioned = re.findall(r"/static/([^\"'?]+)\?v=\{\{ auth_styles_version\(\) \}\}", template)
    assert {"content-layout.css", "content-layout.js", "auth.css"} <= set(versioned)
    sheets = ["fonts/pelikan.css", "tokens.css", "brand.css", "auth.css", "charter.css",
              "content-layout.css", "content-layout.js"]
    if brand_theme() == "nyte":
        sheets += ["nyte-page.js", "nyte-theme.css"]
    assert set(versioned) <= set(sheets)
    _auth_styles_version.cache_clear()
    expected = hashlib.sha256(b"".join((STATIC_DIR / name).read_bytes() for name in sheets)).hexdigest()[:16]
    assert _auth_styles_version() == expected


def test_every_versioned_asset_a_page_emits_is_immutable(test_settings: Settings) -> None:
    import re

    from trusted_router.main import create_app
    from trusted_router.views import render_template

    client = TestClient(
        create_app(test_settings.model_copy(update={"release": "9ce6d79"}), init_observability=False)
    )
    pages = [
        client.get("/").text,
        render_template("auth/account_closed.html", page_title="Account closed"),
        client.get("/static/choose-app.html").text,
    ]
    urls = {
        url.replace("&amp;", "&")
        for page in pages
        for url in re.findall(r"(/static/[^\"'\s>]+\?v=[^\"'\s>]+)", page)
    }
    assert len(urls) >= 15, sorted(urls)
    for url in sorted(urls):
        response = client.get(url)
        assert response.status_code == 200, url
        assert response.headers["cache-control"] == "public, max-age=31536000, immutable", url


def test_static_mount_compares_against_the_running_release(test_settings: Settings) -> None:
    from starlette.routing import Mount

    from trusted_router.main import create_app

    app = create_app(test_settings.model_copy(update={"release": "9ce6d79"}), init_observability=False)
    static = next(route.app for route in app.routes if isinstance(route, Mount) and route.path == "/static")
    assert static._release == "9ce6d79"
    client = TestClient(app)
    assert client.get("/static/dashboard.js?v=9ce6d79").headers["cache-control"] == (
        "public, max-age=31536000, immutable"
    )
    assert client.get("/static/dashboard.js?v=6ab1d93").headers["cache-control"] == "no-store"


def test_read_only_blocks_writes_but_lets_reads_through() -> None:
    """Operational read-only flag (Stage 1 Spanner cutover prerequisite):
    POST/PUT/PATCH/DELETE return 503 with `Retry-After`; GET/HEAD/OPTIONS
    plus health checks pass through unchanged."""
    locked_app = create_app(Settings(environment="test", read_only=True))
    locked_client = TestClient(locked_app)

    # Reads pass through.
    models = locked_client.get("/v1/models")
    assert models.status_code == 200

    # Health checks bypass read-only too — the LB and watchdog need to keep
    # seeing the service as up during the cutover so the region doesn't get
    # ripped out of rotation while we're just doing maintenance.
    assert locked_client.get("/health").status_code == 200

    # Writes are blocked with a retry hint.
    blocked = locked_client.post("/v1/signup", json={})
    assert blocked.status_code == 503
    assert blocked.json()["error"]["type"] == "service_unavailable"
    assert blocked.headers["retry-after"] == "1800"

    # CORS preflight (OPTIONS) is always allowed so browsers don't fail
    # their preflight before they even try the real request.
    preflight = locked_client.options(
        "/v1/signup",
        headers={
            "Origin": "https://example.com",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert preflight.status_code != 503


def test_read_only_default_off_lets_writes_through() -> None:
    """Production default is read_only=False; writes proceed normally."""
    app = create_app(Settings(environment="test"))
    client = TestClient(app)
    # Validation error from empty body, NOT a 503 — proves the middleware
    # didn't intercept the write.
    resp = client.post("/v1/signup", json={})
    assert resp.status_code != 503


def test_read_only_keeps_storage_free_local_rate_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read-only cutovers retain admission now that it performs no writes."""
    from trusted_router import storage_rate_limits

    monkeypatch.setattr(
        storage_rate_limits,
        "utcnow",
        lambda: dt.datetime(2026, 7, 14, 20, 48, 30, tzinfo=dt.UTC),
    )
    locked_app = create_app(
        Settings(
            environment="test",
            read_only=True,
            rate_limit_ip_per_window=1,
            rate_limit_window_seconds=60,
        )
    )
    locked_client = TestClient(locked_app)
    # Reads keep working, but the second request is still bounded locally.
    first = locked_client.get("/v1/models")
    second = locked_client.get("/v1/models")
    assert first.status_code == 200
    assert second.status_code == 429


def test_rate_limit_returns_stable_openrouter_style_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trusted_router import storage_rate_limits

    # Keep both requests in the same bucket. Without a fixed clock this test
    # flakes when the first request lands just before a wall-clock minute and
    # the second just after it, which correctly starts a fresh rate-limit
    # window and returns 200.
    monkeypatch.setattr(
        storage_rate_limits,
        "utcnow",
        lambda: dt.datetime(2026, 7, 14, 20, 48, 30, tzinfo=dt.UTC),
    )
    STORE.rate_limit_store.reset()
    limited_app = create_app(
        Settings(
            environment="test",
            read_only=False,
            rate_limit_enabled=True,
            rate_limit_ip_per_window=1,
            rate_limit_window_seconds=60,
        )
    )
    limited_client = TestClient(limited_app)
    headers = {"x-forwarded-for": "203.0.113.9"}
    assert limited_client.post("/v1/signup", headers=headers, json={}).status_code == 400
    second = limited_client.post("/v1/signup", headers=headers, json={})
    assert second.status_code == 429
    assert second.json()["error"]["type"] == "rate_limited"
    assert second.headers["retry-after"]


def test_unauthenticated_public_reads_do_not_write_rate_limit_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A crawler must not turn cacheable catalog reads into a Spanner hot row."""
    calls: list[dict[str, object]] = []
    original_hit_rate_limit = InMemoryStore.hit_rate_limit

    def track_write(self, *_args, **kwargs):
        calls.append(kwargs)
        return original_hit_rate_limit(self, *_args, **kwargs)

    app = create_app(Settings(environment="test", rate_limit_enabled=True))
    client = TestClient(app)
    monkeypatch.setattr(InMemoryStore, "hit_rate_limit", track_write)
    headers = {"x-forwarded-for": "199.203.99.122"}

    for path in (
        "/",
        "/models",
        "/providers",
        "/compare/models",
        # Any model page; this one rides a route tests/catalog_vehicles.py keeps.
        "/models/anthropic/claude-haiku-4.5",
        "/docs",
    ):
        response = client.get(path, headers=headers)
        assert response.status_code == 200
    assert calls == []


def test_unauthenticated_public_reads_remain_locally_rate_limited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trusted_router import storage_rate_limits

    monkeypatch.setattr(
        storage_rate_limits,
        "utcnow",
        lambda: dt.datetime(2026, 7, 30, 0, 18, 30, tzinfo=dt.UTC),
    )
    app = create_app(
        Settings(
            environment="test",
            rate_limit_enabled=True,
            rate_limit_ip_per_window=1,
            rate_limit_window_seconds=60,
        )
    )
    client = TestClient(app)
    headers = {"x-forwarded-for": "199.203.99.122"}

    assert client.get("/models", headers=headers).status_code == 200
    second = client.get("/providers", headers=headers)
    assert second.status_code == 429
    assert second.json()["error"]["type"] == "rate_limited"


def test_internal_rate_limit_never_touches_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fleet-internal billing traffic must not write a shared counter row."""
    internal_token = "internal-rate-limit-token"  # noqa: S105 - test fixture token.
    app = create_app(
        Settings(
            environment="test",
            internal_gateway_token=internal_token,
            rate_limit_enabled=True,
        )
    )
    client = TestClient(app)
    user = STORE.ensure_user("internal-rate-limit@example.com")
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    _raw, key = STORE.create_api_key(
        workspace_id=workspace.id,
        name="internal rate limit",
        creator_user_id=user.id,
    )
    store_calls = 0

    def reject_store_rate_limit(self, *_args, **_kwargs):
        del self
        nonlocal store_calls
        store_calls += 1
        raise AssertionError("internal rate limiting touched the backing store")

    monkeypatch.setattr(InMemoryStore, "hit_rate_limit", reject_store_rate_limit)
    response = client.post(
        "/v1/internal/gateway/key",
        headers={"x-trustedrouter-internal-token": internal_token},
        json={"api_key_lookup_hash": key.lookup_hash},
    )

    assert response.status_code == 200, response.text
    assert store_calls == 0


def test_internal_rate_limit_is_enforced_in_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trusted_router import storage_rate_limits

    monkeypatch.setattr(
        storage_rate_limits,
        "utcnow",
        lambda: dt.datetime(2026, 8, 1, 18, 20, 30, tzinfo=dt.UTC),
    )
    internal_token = "internal-local-limit-token"  # noqa: S105 - test fixture token.
    settings = Settings(
        environment="test",
        internal_gateway_token=internal_token,
        rate_limit_enabled=True,
        rate_limit_internal_per_window=2,
        rate_limit_window_seconds=60,
    )
    app = create_app(settings)
    client = TestClient(app)
    user = STORE.ensure_user("internal-local-limit@example.com")
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    _raw, key = STORE.create_api_key(
        workspace_id=workspace.id,
        name="internal local limit",
        creator_user_id=user.id,
    )
    responses = [
        client.post(
            "/v1/internal/gateway/key",
            headers={"x-trustedrouter-internal-token": internal_token},
            json={"api_key_lookup_hash": key.lookup_hash},
        )
        for _ in range(settings.rate_limit_internal_per_window + 1)
    ]

    assert [response.status_code for response in responses[:-1]] == [200, 200]
    limited = responses[-1]
    assert limited.status_code == 429
    assert limited.json()["error"]["type"] == "rate_limited"
    assert limited.headers["retry-after"]
    assert limited.headers["x-ratelimit-limit"] == "2"
    assert limited.headers["x-ratelimit-remaining"] == "0"
    assert limited.headers["x-ratelimit-reset"]


def test_public_bearer_does_not_authenticate_or_use_durable_limiter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []
    original = InMemoryStore.hit_rate_limit

    def track_store_rate_limit(self, *_args, **kwargs):
        calls.append(kwargs)
        return original(self, *_args, **kwargs)

    monkeypatch.setattr(InMemoryStore, "hit_rate_limit", track_store_rate_limit)
    app = create_app(Settings(environment="test", rate_limit_enabled=True))
    client = TestClient(app)

    response = client.get(
        "/v1/models",
        headers={"authorization": "Bearer rate-limit-routing-key"},
    )

    assert response.status_code == 200
    assert calls == []


def test_rate_limit_does_not_touch_store_and_remains_local_on_store_error(monkeypatch) -> None:
    """Request admission must not depend on or amplify a storage outage."""
    from trusted_router import storage_rate_limits

    # Both requests must exercise one tumbling window. Without a fixed clock,
    # the test can cross a wall-clock minute between requests and correctly
    # start a fresh bucket, making this storage-independence assertion flaky.
    monkeypatch.setattr(
        storage_rate_limits,
        "utcnow",
        lambda: dt.datetime(2026, 8, 25, 13, 39, 30, tzinfo=dt.UTC),
    )

    def boom(self, *_args, **_kwargs):
        del self
        raise RuntimeError("Aborted: Deadlock with higher priority transaction.")

    app = create_app(
        Settings(
            environment="test",
            rate_limit_ip_per_window=1,
            rate_limit_window_seconds=60,
        )
    )
    client = TestClient(app)
    monkeypatch.setattr(InMemoryStore, "hit_rate_limit", boom)
    # The storage method is never called. The bounded local source bucket still
    # rejects the second request rather than failing open during an outage.
    first = client.post("/v1/signup", json={})
    second = client.post("/v1/signup", json={})
    assert first.status_code == 400
    assert second.status_code == 429


def test_production_config_fails_closed() -> None:
    internal_token = "tok" + "en"
    webhook_secret = "whsec_" + "test"
    stripe_key = "sk_" + "test_secret"
    sentry_dsn = "https://example@example.ingest.sentry.io/1"
    with pytest.raises(ValidationError):
        Settings(environment="production")
    with pytest.raises(ValidationError):
        Settings(
            environment="production",
            internal_gateway_token=internal_token,
            stripe_webhook_secret=webhook_secret,
            stripe_secret_key=stripe_key,
            sentry_dsn=sentry_dsn,
            storage_backend="memory",
            byok_kms_key_name=TEST_BYOK_KMS_KEY_NAME,
        )
    with pytest.raises(ValidationError):
        Settings(
            environment="production",
            internal_gateway_token=internal_token,
            stripe_webhook_secret=webhook_secret,
            stripe_secret_key=stripe_key,
            sentry_dsn=sentry_dsn,
            storage_backend="spanner-bigtable",
            spanner_instance_id=None,
            spanner_database_id=None,
            byok_kms_key_name=TEST_BYOK_KMS_KEY_NAME,
        )


def test_production_config_requires_ses_delivery_credentials() -> None:
    values = {
        "environment": "production",
        "service_surface": "control",
        "attribution_cookie_secret": "attribution-cookie-" + "a" * 32,
        "stripe_webhook_secret": "whsec_" + "test",
        "stripe_secret_key": "sk_" + "test_secret",
        "sentry_dsn": "https://example@example.ingest.sentry.io/1",
        **PRODUCTION_SPANNER_STORAGE,
        "byok_kms_key_name": TEST_BYOK_KMS_KEY_NAME,
    }

    with pytest.raises(ValidationError, match="TR_AWS_ACCESS_KEY_ID"):
        Settings(**values)
    with pytest.raises(ValidationError, match="TR_AWS_SECRET_ACCESS_KEY"):
        Settings(**{**values, "aws_access_key_id": "access-key"})
    with pytest.raises(ValidationError, match="TR_SES_FROM_EMAIL"):
        Settings(
            **{
                **values,
                "aws_access_key_id": "access-key",
                "aws_secret_access_key": "secret-key",
                "ses_from_email": None,
            }
        )


@pytest.mark.parametrize(("setting", "value"), [
    *((name, None) for name in (
        "stripe_secret_key", "aws_access_key_id", "aws_secret_access_key", "ses_from_email", "ses_alert_from_email",
        "ses_alert_configuration_set")),
    *((name, " ") for name in (
        "stripe_secret_key", "aws_access_key_id", "aws_secret_access_key", "ses_alert_from_email",
        "ses_alert_configuration_set")),
    ("storage_backend", "memory"), ("storage_backend", "postgres"),
])
def test_a_deployed_process_that_takes_settle_followups_can_read_charge_and_mail(setting: str, value: str | None) -> None:
    values = {
        "environment": "canary", "service_surface": "control", "fastpath_settle_followups": True,
        "attribution_cookie_secret": "attribution-cookie-" + "a" * 32,
        "stripe_webhook_secret": "whsec_" + "test", "stripe_secret_key": "sk_" + "test_secret",
        "aws_access_key_id": "access-key", "aws_secret_access_key": "secret-key", "ses_from_email": "a@example.com",
        **PRODUCTION_SPANNER_STORAGE, "byok_kms_key_name": TEST_BYOK_KMS_KEY_NAME,
    }
    assert Settings(**values)
    with pytest.raises(ValidationError, match="for TR_FASTPATH_SETTLE_FOLLOWUPS"):
        Settings(**{**values, setting: value})


def test_production_spanner_clickhouse_config_is_explicit() -> None:
    values = {
        "environment": "production",
        "service_surface": "control",
        "attribution_cookie_secret": "attribution-cookie-" + "a" * 32,
        "stripe_webhook_secret": "whsec_" + "test",
        "stripe_secret_key": "sk_" + "test_secret",
        "sentry_dsn": "https://example@example.ingest.sentry.io/1",
        "byok_kms_key_name": TEST_BYOK_KMS_KEY_NAME,
        **PRODUCTION_SPANNER_STORAGE,
        **TEST_SES_SETTINGS,
    }

    settings = Settings(**values)
    assert settings.storage_backend == "spanner-clickhouse"

    # The retired backend is refused by name, not merely unconfigured.
    with pytest.raises(ValidationError, match="TR_STORAGE_BACKEND must be"):
        Settings(**{**values, "storage_backend": "spanner-bigtable"})
    with pytest.raises(ValidationError, match="TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_URL"):
        Settings(**{**values, "operational_analytics_clickhouse_url": ""})
    with pytest.raises(ValidationError, match="TR_GENERATION_RECORDS_ENABLED=true"):
        Settings(**{**values, "generation_records_enabled": False})


def test_production_control_plane_does_not_register_inference_routes() -> None:
    webhook_secret = "whsec_" + "test"
    stripe_key = "sk_" + "test_secret"
    sentry_dsn = "https://example@example.ingest.sentry.io/1"
    prod_app = create_app(
        Settings(
            **TEST_SES_SETTINGS,
            environment="production",
            service_surface="control",
            attribution_cookie_secret="attribution-cookie-" + "a" * 32,
            stripe_webhook_secret=webhook_secret,
            stripe_secret_key=stripe_key,
            sentry_dsn=sentry_dsn,
            **PRODUCTION_SPANNER_STORAGE,
            byok_kms_key_name=TEST_BYOK_KMS_KEY_NAME,
        ),
        configure_store_arg=False,
        init_observability=False,
    )
    # route_methods, not a walk of prod_app.routes: FastAPI 0.141 stopped
    # flattening included routers, so the plain walk sees a handful of entries
    # and every "not in registered" below passes because there is nothing in
    # `registered` to find. The positive assertion further down is what catches
    # that -- it is the control on this test, and it is the one that failed.
    registered = route_methods(prod_app)
    assert ("/v1/chat/completions", "POST") not in registered
    assert ("/v1/messages", "POST") not in registered
    assert ("/v1/responses", "POST") not in registered
    assert ("/v1/embeddings", "POST") not in registered
    assert ("/v1/keys", "POST") in registered
    assert ("/v1/internal/gateway/authorize", "POST") not in registered


def test_prompt_output_never_enter_metadata_store(
    client: TestClient, inference_headers: dict[str, str]
) -> None:
    prompt = "super private user prompt"
    resp = client.post(
        "/v1/chat/completions",
        headers=inference_headers,
        json={
            "model": "anthropic/claude-sonnet-4.6",
            "messages": [{"role": "user", "content": prompt}],
        },
    )
    assert resp.status_code == 200
    assert prompt not in str(STORE.generation_store.generations)


def test_sentry_scrubs_sensitive_fields() -> None:
    event = {
        "request": {
            "headers": {"authorization": "Bearer sk-tr-v1-secret", "cookie": "session=secret"},
            "data": {"messages": [{"role": "user", "content": "prompt"}]},
        },
        "extra": {
            "OPENAI_API_KEY": "sk-secret",
            "DEEPSEEK_API_KEY": "sk-deepseek-secret",
            "KIMI_API_KEY": "kimi-secret",
            "MISTRAL_API_KEY": "mistral-secret",
            "MOONSHOT_API_KEY": "moonshot-secret",
            "VERTEX_ACCESS_TOKEN": "ya29.vertex-secret",
            "output": "model answer",
            "safe": "ok",
        },
    }
    scrubbed = before_send(event, {})
    assert scrubbed is not None
    as_text = str(scrubbed)
    assert "sk-tr-v1-secret" not in as_text
    assert "sk-deepseek-secret" not in as_text
    assert "kimi-secret" not in as_text
    assert "mistral-secret" not in as_text
    assert "moonshot-secret" not in as_text
    assert "ya29.vertex-secret" not in as_text
    assert "prompt" not in as_text
    assert "model answer" not in as_text
    assert "ok" in as_text


def test_no_sentry_in_enclave_code() -> None:
    from scripts.check_enclave_sentry import check_enclave, configured_enclave

    check_enclave(configured_enclave())


def test_internal_rate_limit_guessed_tokens_share_the_ip_bucket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An attacker varying an INVALID internal token must not mint a fresh
    bucket per guess (cardinality bound) nor escape the per-subject limit
    (review finding on #400): unverified credentials collapse to the caller's
    IP, the same bounded identity the anonymous namespace uses."""
    import datetime as _dt

    from trusted_router import storage_rate_limits

    monkeypatch.setattr(
        storage_rate_limits,
        "utcnow",
        lambda: _dt.datetime(2026, 8, 1, 18, 21, 30, tzinfo=_dt.UTC),
    )
    internal_token = "internal-real-token"  # noqa: S105 - test fixture token.
    settings = Settings(
        environment="test",
        internal_gateway_token=internal_token,
        rate_limit_enabled=True,
        rate_limit_ip_per_window=3,
        rate_limit_internal_per_window=3,
        rate_limit_window_seconds=60,
    )
    app = create_app(settings)
    client = TestClient(app)

    responses = [
        client.post(
            "/v1/internal/gateway/key",
            headers={"x-trustedrouter-internal-token": f"guess-{n}"},
            json={"api_key_lookup_hash": "irrelevant"},
        )
        for n in range(settings.rate_limit_ip_per_window + 1)
    ]

    # Unique wrong tokens still consume ONE shared (per-IP) bucket: the
    # requests inside the limit are 401 (bad token), and the one past the
    # limit is 429 -- the guesses could not escape the limiter by varying.
    assert [r.status_code for r in responses[:-1]] == [401, 401, 401]
    assert responses[-1].status_code == 429

    # And the valid fleet token is NOT throttled by the attacker's bucket:
    # it authenticates under its own subject (the token fingerprint).
    user = STORE.ensure_user("internal-bucket-isolation@example.com")
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    _raw, key = STORE.create_api_key(
        workspace_id=workspace.id,
        name="bucket isolation",
        creator_user_id=user.id,
    )
    fleet = client.post(
        "/v1/internal/gateway/key",
        headers={"x-trustedrouter-internal-token": internal_token},
        json={"api_key_lookup_hash": key.lookup_hash},
    )
    assert fleet.status_code == 200, fleet.text


def test_internal_rate_limit_precedence_matches_route_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Middleware credential precedence must mirror require_internal_gateway
    (bearer first, then header). A valid BEARER internal token plus a stale
    x-trustedrouter-internal-token header authenticates at the route, so it
    must land in the fleet bucket -- not the per-IP bucket an attacker can
    exhaust (review finding on #400, round 2)."""
    import datetime as _dt

    from trusted_router import storage_rate_limits

    monkeypatch.setattr(
        storage_rate_limits,
        "utcnow",
        lambda: _dt.datetime(2026, 8, 1, 18, 22, 30, tzinfo=_dt.UTC),
    )
    internal_token = "internal-precedence-token"  # noqa: S105 - test fixture token.
    settings = Settings(
        environment="test",
        internal_gateway_token=internal_token,
        rate_limit_enabled=True,
        rate_limit_ip_per_window=2,
        rate_limit_internal_per_window=2,
        rate_limit_window_seconds=60,
    )
    app = create_app(settings)
    client = TestClient(app)
    user = STORE.ensure_user("internal-precedence@example.com")
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    _raw, key = STORE.create_api_key(
        workspace_id=workspace.id,
        name="precedence",
        creator_user_id=user.id,
    )

    # Exhaust the per-IP bucket with wrong-token guesses (401 inside the
    # limit, then 429).
    guesses = [
        client.post(
            "/v1/internal/gateway/key",
            headers={"x-trustedrouter-internal-token": f"stale-{n}"},
            json={"api_key_lookup_hash": key.lookup_hash},
        )
        for n in range(settings.rate_limit_ip_per_window + 1)
    ]
    assert [r.status_code for r in guesses] == [401, 401, 429]

    # Valid bearer + stale header: route auth accepts the bearer, so the
    # middleware must too -- fleet bucket, NOT the exhausted IP bucket.
    mixed = client.post(
        "/v1/internal/gateway/key",
        headers={
            "Authorization": f"Bearer {internal_token}",
            "x-trustedrouter-internal-token": "stale-header",
        },
        json={"api_key_lookup_hash": key.lookup_hash},
    )
    assert mixed.status_code == 200, mixed.text


def test_in_memory_rate_limit_window_is_tumbling_not_sliding() -> None:
    """The window is a TUMBLING bucket keyed on `epoch // window_seconds`.

    This is the documented behaviour, not a defect -- but it means a burst that
    crosses a wall-clock boundary gets a fresh allowance, and it is why tests
    that assert "the Nth request is refused" must pin the clock. Two of them did
    not, and one failed on CI (2026-08-17) with 202 instead of 429 for exactly
    this reason.

    If someone later changes this to a sliding window, this test should fail and
    the clock pins in those tests can then be removed.
    """
    import datetime as _dt
    import threading as _threading

    from trusted_router.storage_rate_limits import InMemoryRateLimits

    limits = InMemoryRateLimits(lock=_threading.RLock())

    def nth_request_allowed(start: _dt.datetime) -> bool:
        limits.reset()
        hit = None
        for index in range(61):
            hit = limits.hit(
                namespace="ce",
                subject="k",
                limit=60,
                window_seconds=60,
                now=start + _dt.timedelta(milliseconds=20 * index),
            )
        assert hit is not None
        return hit.allowed

    # Entirely inside one bucket: the 61st request is over the limit of 60.
    assert nth_request_allowed(_dt.datetime(2026, 1, 1, 0, 0, 10, tzinfo=_dt.UTC)) is False
    # Straddling :00 starts a new bucket, so the count restarts and the same
    # 61st request is allowed.
    assert nth_request_allowed(_dt.datetime(2026, 1, 1, 0, 0, 59, tzinfo=_dt.UTC)) is True


def test_in_memory_rate_limit_bucket_cardinality_is_capped() -> None:
    """Attacker-fabricated identities (rotated tokens, spoofed XFF) must not
    grow the process map without bound (review finding on #400, round 3).
    At the cap, new subjects fold into one shared global overflow bucket:
    memory stays bounded and fabricated identities throttle collectively."""
    import datetime as _dt
    import threading as _threading

    from trusted_router.storage_rate_limits import InMemoryRateLimits

    limits = InMemoryRateLimits(lock=_threading.RLock(), max_buckets=50)
    # The bucket key includes `epoch // window_seconds`, so a run that crosses a
    # real minute boundary starts a SECOND generation of keys and can exceed the
    # cap+1 bound below for a reason unrelated to cardinality. Pinning `now`
    # keeps this a test of the cap.
    fixed_now = _dt.datetime(2026, 1, 1, 0, 0, 30, tzinfo=_dt.UTC)
    for namespace_n in range(100):
        for subject_n in range(2):
            hit = limits.hit(
                namespace=f"fabricated-namespace-{namespace_n}",
                subject=f"fabricated-{subject_n}",
                limit=3,
                window_seconds=60,
                now=fixed_now,
            )
    assert len(limits.buckets) <= 50
    # Identities past the cap share the overflow bucket, so a rotation attack
    # is throttled collectively instead of resetting per identity.
    assert hit.allowed is False
    # An identity that got its own bucket before the cap keeps it: its second
    # hit of three is allowed, although the overflow bucket is exhausted.
    early = limits.hit(
        namespace="fabricated-namespace-0",
        subject="fabricated-1",
        limit=3,
        window_seconds=60,
        now=fixed_now,
    )
    assert early.allowed is True


def test_in_memory_rate_limit_cleanup_keeps_different_window_lengths_independent() -> None:
    import datetime as _dt
    import threading as _threading

    from trusted_router.storage_rate_limits import InMemoryRateLimits

    limits = InMemoryRateLimits(lock=_threading.RLock(), max_buckets=10)
    start = _dt.datetime(2026, 1, 1, 0, 0, 10, tzinfo=_dt.UTC)

    short_first = limits.hit(
        namespace="shared",
        subject="subject",
        limit=1,
        window_seconds=60,
        now=start,
    )
    long_first = limits.hit(
        namespace="shared",
        subject="subject",
        limit=1,
        window_seconds=3_600,
        now=start,
    )
    short_next_window = limits.hit(
        namespace="shared",
        subject="subject",
        limit=1,
        window_seconds=60,
        now=start + _dt.timedelta(seconds=61),
    )
    long_same_window = limits.hit(
        namespace="shared",
        subject="subject",
        limit=1,
        window_seconds=3_600,
        now=start + _dt.timedelta(seconds=61),
    )

    assert short_first.allowed is True
    assert long_first.allowed is True
    assert short_next_window.allowed is True
    assert long_same_window.allowed is False


def test_management_keys_cannot_remove_members(
    client: TestClient, user_headers: dict[str, str]
) -> None:
    org = client.post("/v1/workspaces", headers=user_headers, json={"name": "Org"}).json()["data"]
    org_headers = {**user_headers, "x-trustedrouter-workspace": org["id"]}
    STORE.add_members(org["id"], ["bob@example.com"])
    management_key = client.post(
        "/v1/keys",
        headers=org_headers,
        json={"name": "org management", "management": True},
    ).json()["key"]
    management_headers = {"authorization": f"Bearer {management_key}"}


    remove = client.post(
        f"/v1/workspaces/{org['id']}/members/remove",
        headers=management_headers,
        json={"user_ids": ["bob@example.com"]},
    )
    assert remove.status_code == 403, remove.text
    bob = STORE.find_user_by_email("bob@example.com")
    assert bob is not None and STORE.user_is_member(bob.id, org["id"])

    # The key still reads its own workspace.
    assert client.get(f"/v1/workspaces/{org['id']}", headers=management_headers).status_code == 200


@pytest.mark.parametrize("auth", ["user", "management_key"])
def test_adding_members_by_email_is_not_supported(
    client: TestClient, user_headers: dict[str, str], auth: str
) -> None:
    org = client.post("/v1/workspaces", headers=user_headers, json={"name": "Org"}).json()["data"]
    headers = {**user_headers, "x-trustedrouter-workspace": org["id"]}
    if auth == "management_key":
        key = client.post(
            "/v1/keys", headers=headers, json={"name": "mgmt", "management": True}
        ).json()["key"]
        headers = {"authorization": f"Bearer {key}"}

    response = client.post(
        f"/v1/workspaces/{org['id']}/members/add",
        headers=headers,
        json={"emails": ["x'@example.com", "victim@example.com"], "role": "admin"},
    )

    assert response.status_code == 501, response.text
    # No account or personal workspace is created for any address.
    assert STORE.find_user_by_email("victim@example.com") is None
    assert STORE.find_user_by_email("x'@example.com") is None
    owner = STORE.find_user_by_email("alice@example.com")
    assert owner is not None
    assert [m.user_id for m in STORE.list_members(org["id"])] == [owner.id]
