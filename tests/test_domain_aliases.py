from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from pydantic import ValidationError

from tests.fakes.production_storage import PRODUCTION_SPANNER_STORAGE
from trusted_router.config import Settings
from trusted_router.domains import (
    configured_control_domains,
    request_control_origin,
    safe_next_path,
)
from trusted_router.main import create_app
from trusted_router.routes.billing import _checkout_body_with_first_party_returns
from trusted_router.schemas import CheckoutRequest
from trusted_router.storage import STORE


def _request(host: str) -> Request:
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "scheme": "https",
            "path": "/",
            "raw_path": b"/",
            "query_string": b"",
            "headers": [(b"host", host.encode())],
            "client": ("127.0.0.1", 1234),
            "server": (host, 443),
        }
    )


def test_configured_domains_are_normalized_and_deduplicated() -> None:
    settings = Settings(
        environment="test",
        trusted_domain="TrustedRouter.COM.",
        trusted_domain_aliases=" allyrouter.com,ALLYROUTER.COM.,bad host ",
    )
    assert configured_control_domains(settings) == (
        "trustedrouter.com",
        "allyrouter.com",
    )


@pytest.mark.parametrize("domain", ["allyrouter.com", "uptimerouter.com"])
def test_alias_homepage_uses_attested_api_alias(
    client: TestClient,
    domain: str,
) -> None:
    response = client.get("/", headers={"host": domain})
    assert response.status_code == 200
    assert f"https://api.{domain}/v1" in response.text
    assert '<link rel="canonical" href="https://trustedrouter.com/">' in response.text


@pytest.mark.parametrize("domain", ["allyrouter.com", "uptimerouter.com"])
@pytest.mark.parametrize(
    ("path", "canonical_path"),
    [
        ("/docs", "/docs"),
        ("/openrouter-alternative", "/openrouter-alternative"),
        ("/models/minimax/minimax-m3", "/models/minimax/minimax-m3"),
        ("/providers/minimax", "/providers/minimax"),
        ("/blog", "/blog"),
        ("/api/reference?group=models&utm_source=mirror", "/api/reference"),
    ],
)
def test_alias_public_pages_use_primary_canonical(
    client: TestClient,
    domain: str,
    path: str,
    canonical_path: str,
) -> None:
    response = client.get(path, headers={"host": domain})

    assert response.status_code == 200
    assert response.text.count('rel="canonical"') == 1
    assert (
        f'<link rel="canonical" href="https://trustedrouter.com{canonical_path}">'
        in response.text
    )


@pytest.mark.parametrize("domain", ["allyrouter.com", "uptimerouter.com"])
def test_alias_status_pages_use_primary_status_canonical(
    client: TestClient,
    domain: str,
) -> None:
    status = client.get("/", headers={"host": f"status.{domain}"})
    history = client.get(
        "/status/history?window=48h&format=html",
        headers={"host": f"status.{domain}"},
    )

    assert status.status_code == 200
    assert (
        '<link rel="canonical" href="https://trustedrouter.com/status">'
        in status.text
    )
    assert history.status_code == 200
    assert (
        '<link rel="canonical" '
        'href="https://trustedrouter.com/status/history?window=48h">'
        in history.text
    )


@pytest.mark.parametrize(("domain", "brand"), [("allyrouter.com", "AllyRouter"), ("uptimerouter.com", "UptimeRouter")])
def test_alias_pages_disclose_ownership_and_still_serve(client: TestClient, domain: str, brand: str) -> None:
    from bs4 import BeautifulSoup

    # The alias apexes are DNS failover for trustedrouter.com, so their pages keep
    # answering 200 on the alias host. The alias homepage is the one page that
    # shows the alias brand, and its footer says who runs it.
    alias = client.get("/", headers={"host": domain}, follow_redirects=False)
    inner = client.get("/docs/opencode", headers={"host": domain}, follow_redirects=False)
    canonical = client.get("/", headers={"host": "trustedrouter.com"})

    disclosure = f"{brand} is a TrustedRouter failover domain, run by the TrustedRouter team at Lore Hex Corp."
    assert alias.status_code == 200
    assert inner.status_code == 200
    footer = BeautifulSoup(alias.text, "html.parser").select_one("footer.site-footer")
    assert footer is not None
    links = footer.select('a[href="/blog/achieving-99999-uptime-as-a-startup"]')
    assert len(links) == 1
    assert links[0].get_text(strip=True) == "a TrustedRouter failover domain"
    assert disclosure in links[0]["aria-label"]
    assert "TrustedRouter failover domain" not in canonical.text


@pytest.mark.parametrize("host", ["aws.trustedrouter.com", "azure.trustedrouter.com"])
def test_cloud_mirror_html_pages_are_noindex(client: TestClient, host: str) -> None:
    page = client.get("/docs/opencode", headers={"host": host}, follow_redirects=False)
    document = client.get("/status.json", headers={"host": host}, follow_redirects=False)

    assert page.status_code == 200
    assert page.headers["x-robots-tag"] == "noindex"
    assert document.status_code == 200
    assert "x-robots-tag" not in document.headers


def test_canonical_host_pages_are_not_noindex(client: TestClient) -> None:
    response = client.get("/docs/opencode", headers={"host": "trustedrouter.com"}, follow_redirects=False)

    assert response.status_code == 200
    assert "x-robots-tag" not in response.headers


def test_eu_mirror_homepage_uses_primary_eu_canonical(client: TestClient) -> None:
    response = client.get("/", headers={"host": "eu.trustedrouter.com"})

    assert response.status_code == 200
    assert '<link rel="canonical" href="https://trustedrouter.com/eu">' in response.text


@pytest.mark.parametrize(
    "path",
    ["/llms.txt", "/docs/llms.txt", "/docs/llms-full.txt"],
)
def test_alias_plaintext_docs_publish_primary_canonical_link(
    client: TestClient,
    path: str,
) -> None:
    response = client.get(path, headers={"host": "allyrouter.com"})

    assert response.status_code == 200
    assert response.headers["link"] == (
        f'<https://trustedrouter.com{path}>; rel="canonical"'
    )


@pytest.mark.parametrize("domain", ["allyrouter.com", "uptimerouter.com"])
def test_alias_status_and_trust_hosts_render(
    client: TestClient,
    domain: str,
) -> None:
    status = client.get("/", headers={"host": f"status.{domain}"})
    trust = client.get("/", headers={"host": f"trust.{domain}"})

    assert status.status_code == 200
    assert "TrustedRouter Status" in status.text
    assert f"https://api.{domain}/v1" in status.text
    assert trust.status_code == 200
    assert f"https://api.{domain}/v1" in trust.text
    assert f"https://api.{domain}/attestation" in trust.text
    assert '<link rel="canonical" href="https://trustedrouter.com/trust">' in trust.text


def test_alias_www_and_status_redirects_stay_on_alias(client: TestClient) -> None:
    www = client.get(
        "/models?view=all",
        headers={"host": "www.allyrouter.com"},
        follow_redirects=False,
    )
    escaped_status = client.get(
        "/models?view=all",
        headers={"host": "status.allyrouter.com"},
        follow_redirects=False,
    )

    assert www.status_code == 308
    assert www.headers["location"] == "https://allyrouter.com/models?view=all"
    assert escaped_status.status_code == 308
    assert escaped_status.headers["location"] == "https://allyrouter.com/models?view=all"


@pytest.mark.parametrize("domain", ["trustedrouter.com", "allyrouter.com", "uptimerouter.com"])
@pytest.mark.parametrize(
    "path",
    [
        "/auth/google/login",
        "/auth/github/login",
        "/v1/auth/wallet/challenge",
        "/console",
        "/signup",
        "/pricing?view=all",
    ],
)
def test_trust_host_sends_sign_in_and_site_paths_to_its_apex(
    client: TestClient,
    domain: str,
    path: str,
) -> None:
    # Control signs in only for an apex origin: on the trust host these
    # answered 400 (OAuth) and 403 (wallet).
    response = client.get(path, headers={"host": f"trust.{domain}"}, follow_redirects=False)

    assert response.status_code == 308
    assert response.headers["location"] == f"https://{domain}{path}"


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/trust",
        "/trust/gcp-release.json",
        "/trust/image-digest-gcp.txt",
        "/trust/control-plane.json",
        "/status.json",
        "/v1/models/picker",
        "/robots.txt",
    ],
)
def test_trust_host_keeps_serving_the_trust_page_and_its_records(
    client: TestClient,
    path: str,
) -> None:
    response = client.get(path, headers={"host": "trust.allyrouter.com"}, follow_redirects=False)

    assert response.status_code == 200, path


def test_trust_host_redirect_runs_on_control_where_the_balancer_sends_auth() -> None:
    app = create_app(
        Settings(environment="test", service_surface="control"),
        configure_store_arg=False,
        init_observability=False,
    )

    response = TestClient(app).get(
        "/auth/google/login",
        headers={"host": "trust.allyrouter.com"},
        follow_redirects=False,
    )

    assert response.status_code == 308
    assert response.headers["location"] == "https://allyrouter.com/auth/google/login"


@pytest.mark.parametrize("path", ["/", "/trust"])
def test_trust_host_metamask_entry_opens_sign_in_on_the_apex(client: TestClient, path: str) -> None:
    from bs4 import BeautifulSoup

    on_trust_host = BeautifulSoup(
        client.get(path, headers={"host": "trust.allyrouter.com"}).text, "html.parser"
    ).select_one("#signinModal")
    on_apex = BeautifulSoup(
        client.get("/trust", headers={"host": "allyrouter.com"}).text, "html.parser"
    ).select_one("#signinModal")

    assert on_trust_host is not None and on_apex is not None
    # Wallet sign-in refuses the trust-host origin, so SIWE must not run there.
    assert on_trust_host.select_one("[data-action=\"metamask-signin\"]") is None
    assert [a["href"] for a in on_trust_host.select("a.signin-metamask")] == [
        "https://allyrouter.com/?reason=signin"
    ]
    assert on_apex.select_one("[data-action=\"metamask-signin\"]") is not None
    assert on_apex.select("a.signin-metamask") == []


def test_trust_host_not_found_page_also_signs_in_on_the_apex(client: TestClient) -> None:
    # Allowlisted paths that do not exist (an unknown /trust/* record) 404 on
    # the trust host itself; that page carries the same sign-in dialog.
    from bs4 import BeautifulSoup

    missing = client.get(
        "/trust/no-such-record.txt",
        headers={"host": "trust.allyrouter.com", "accept": "text/html"},
    )
    apex_missing = client.get(
        "/no-such-page",
        headers={"host": "allyrouter.com", "accept": "text/html"},
    )

    assert missing.status_code == 404
    modal = BeautifulSoup(missing.text, "html.parser").select_one("#signinModal")
    assert modal is not None
    assert modal.select_one("[data-action=\"metamask-signin\"]") is None
    assert [a["href"] for a in modal.select("a.signin-metamask")] == [
        "https://allyrouter.com/?reason=signin"
    ]
    assert apex_missing.status_code == 404
    assert "data-action=\"metamask-signin\"" in apex_missing.text


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("uptimerouter.com", "uptimerouter.com"),
        ("trust.uptimerouter.com", None),
        ("status.uptimerouter.com", None),
        ("www.uptimerouter.com", None),
    ],
)
def test_oauth_domain_is_apex_only_even_for_hosts_that_map_to_an_alias(
    host: str, expected: str | None
) -> None:
    # The middleware redirects www/status/trust before OAuth runs; this pins
    # the apex-only check itself so it never adopts the alias mapping.
    from trusted_router.routes.oauth import _request_oauth_domain

    assert _request_oauth_domain(_request(host), Settings(environment="test")) == expected


@pytest.mark.parametrize("domain", ["trustedrouter.com", "allyrouter.com"])
def test_status_host_metamask_entry_opens_sign_in_on_the_apex(client: TestClient, domain: str) -> None:
    # The status host redirects /v1/auth/* to the apex, so a SIWE POST from
    # its page would become a cross-origin redirect and fail.
    from bs4 import BeautifulSoup

    def modal(host: str, path: str):
        response = client.get(path, headers={"host": host, "accept": "text/html"})
        found = BeautifulSoup(response.text, "html.parser").select_one("#signinModal")
        assert found is not None, (host, path, response.status_code)
        return found

    status_host = f"status.{domain}"
    for host, path in (
        (status_host, "/"),
        (status_host, "/status"),
        (status_host, "/status/history"),
        (status_host, "/healthz"),
    ):
        dialog = modal(host, path)
        assert dialog.select_one("[data-action=\"metamask-signin\"]") is None, (host, path)
        assert [a["href"] for a in dialog.select("a.signin-metamask")] == [
            f"https://{domain}/?reason=signin"
        ], (host, path)
    on_apex = modal(domain, "/status")
    assert on_apex.select_one("[data-action=\"metamask-signin\"]") is not None
    assert on_apex.select("a.signin-metamask") == []


def test_everything_the_trust_page_loads_stays_on_the_trust_host(client: TestClient) -> None:
    # A stylesheet, script, preload or string-literal fetch/sendBeacon target
    # that the redirect sent to the apex would break the trust page, so each
    # must be a trust-host path. (The SIWE POSTs are covered by the MetaMask
    # tests: the trust host renders a link there instead.)
    import re
    from pathlib import Path

    from bs4 import BeautifulSoup

    from trusted_router.middleware import TRUST_HOST_EXACT_PATHS, TRUST_HOST_PATH_PREFIXES

    page = client.get("/", headers={"host": "trust.allyrouter.com"})
    assert page.status_code == 200
    soup = BeautifulSoup(page.text, "html.parser")
    loaded = [str(tag["src"]) for tag in soup.select("script[src]")]
    loaded += [
        str(tag["href"])
        for tag in soup.select("link[href]")
        if {"stylesheet", "preload", "icon", "modulepreload"} & set(tag.get("rel") or [])
    ]
    paths = {url.split("?", 1)[0] for url in loaded if url.startswith("/") and not url.startswith("//")}
    static_root = Path(__file__).resolve().parents[1] / "src" / "trusted_router"
    fetch_target = re.compile(r"(?:fetch|sendBeacon)\(\s*[\x27\x22](/[^\x27\x22?]+)")
    for script in [p for p in paths if p.endswith(".js")]:
        paths |= set(fetch_target.findall((static_root / script.lstrip("/")).read_text()))

    assert any(p.endswith("dashboard.js") for p in paths)
    assert "/status.json" in paths
    escaped = sorted(
        p for p in paths if p not in TRUST_HOST_EXACT_PATHS and not p.startswith(TRUST_HOST_PATH_PREFIXES)
    )
    assert escaped == []


def test_unknown_host_is_never_reflected_into_absolute_urls() -> None:
    settings = Settings(environment="test")
    assert request_control_origin(_request("attacker.example"), settings) == (
        "https://trustedrouter.com"
    )

    body = _checkout_body_with_first_party_returns(
        CheckoutRequest(amount="10"),
        _request("attacker.example"),
        settings,
        workspace_id="ws-1",
    )
    assert body.success_url == "https://trustedrouter.com/console/credits?checkout=success"
    assert body.cancel_url == "https://trustedrouter.com/console/credits?checkout=cancel"


def test_checkout_defaults_follow_allowed_alias() -> None:
    settings = Settings(environment="test")
    stripe_body = _checkout_body_with_first_party_returns(
        CheckoutRequest(amount="10"),
        _request("allyrouter.com"),
        settings,
        workspace_id="ws-1",
    )
    paypal_body = _checkout_body_with_first_party_returns(
        CheckoutRequest(amount="20", payment_method="paypal"),
        _request("allyrouter.com"),
        settings,
        workspace_id="ws-1",
    )

    assert stripe_body.success_url == "https://allyrouter.com/console/credits?checkout=success"
    assert stripe_body.cancel_url == "https://allyrouter.com/console/credits?checkout=cancel"
    assert paypal_body.success_url == "https://allyrouter.com/console/credits/paypal/capture?workspace=ws-1"
    assert paypal_body.cancel_url == "https://allyrouter.com/console/credits?checkout=cancel"


def test_wallet_challenge_uses_alias_siwe_domain(client: TestClient) -> None:
    response = client.post(
        "/v1/auth/wallet/challenge",
        headers={"host": "allyrouter.com"},
        json={"address": "0x0000000000000000000000000000000000000001"},
    )
    assert response.status_code == 200
    message = response.json()["data"]["message"]
    assert message.startswith("allyrouter.com wants you to sign in")
    assert "URI: https://allyrouter.com" in message


@pytest.mark.parametrize(
    ("domain", "client_id"),
    [
        ("allyrouter.com", "ally-google-client"),
        ("uptimerouter.com", "uptime-google-client"),
    ],
)
def test_google_oauth_callback_stays_same_origin_on_alias(
    domain: str,
    client_id: str,
) -> None:
    settings = Settings(
        environment="test",
        trusted_domain_aliases="allyrouter.com,uptimerouter.com",
        google_client_id="canonical-client-id",
        google_client_secret="canonical-client-secret",  # noqa: S106
        google_oauth_redirect_url="https://trustedrouter.com/google_oauth_callback",
        google_alias_credentials_json=json.dumps(
            {
                domain: {
                    "client_id": client_id,
                    "client_secret": f"{domain}-secret",
                }
            }
        ),
    )
    client = TestClient(create_app(settings, init_observability=False))

    response = client.get(
        "/auth/google/login",
        headers={"host": domain},
        follow_redirects=False,
    )

    assert response.status_code == 302
    query = parse_qs(urlsplit(response.headers["location"]).query)
    assert query["client_id"] == [client_id]
    assert query["redirect_uri"] == [f"https://{domain}/google_oauth_callback"]


def test_normalized_canonical_domain_uses_canonical_oauth_client() -> None:
    settings = Settings(
        environment="test",
        trusted_domain="TrustedRouter.COM.",
        google_client_id="canonical-client",
        google_client_secret="canonical-secret",  # noqa: S106
        google_oauth_redirect_url=(
            "https://trustedrouter.com/google_oauth_callback"
        ),
    )
    client = TestClient(create_app(settings, init_observability=False))

    response = client.get(
        "/auth/google/login",
        headers={"host": "trustedrouter.com"},
        follow_redirects=False,
    )

    assert response.status_code == 302
    query = parse_qs(urlsplit(response.headers["location"]).query)
    assert query["client_id"] == ["canonical-client"]
    assert query["redirect_uri"] == [
        "https://trustedrouter.com/google_oauth_callback"
    ]


@pytest.mark.parametrize(
    ("domain", "client_id"),
    [
        ("allyrouter.com", "ally-github-client"),
        ("uptimerouter.com", "uptime-github-client"),
    ],
)
def test_github_oauth_uses_domain_specific_client(
    domain: str,
    client_id: str,
) -> None:
    settings = Settings(
        environment="test",
        trusted_domain_aliases="allyrouter.com,uptimerouter.com",
        github_client_id="canonical-client-id",
        github_client_secret="canonical-client-secret",  # noqa: S106
        github_oauth_redirect_url="https://trustedrouter.com/github_oauth_callback",
        github_alias_credentials_json=json.dumps(
            {
                domain: {
                    "client_id": client_id,
                    "client_secret": f"{domain}-secret",
                }
            }
        ),
    )
    client = TestClient(create_app(settings, init_observability=False))

    response = client.get(
        "/auth/github/login",
        headers={"host": domain},
        follow_redirects=False,
    )

    assert response.status_code == 302
    query = parse_qs(urlsplit(response.headers["location"]).query)
    assert query["client_id"] == [client_id]
    assert query["redirect_uri"] == [f"https://{domain}/github_oauth_callback"]


def test_oauth_state_cannot_cross_backup_domains() -> None:
    alias_credentials = {
        domain: {
            "client_id": f"{domain}-client",
            "client_secret": f"{domain}-secret",
        }
        for domain in ("allyrouter.com", "uptimerouter.com")
    }
    settings = Settings(
        environment="test",
        trusted_domain_aliases="allyrouter.com,uptimerouter.com",
        google_client_id="canonical-client-id",
        google_client_secret="canonical-client-secret",  # noqa: S106
        google_alias_credentials_json=json.dumps(alias_credentials),
    )
    client = TestClient(create_app(settings, init_observability=False))
    login = client.get(
        "/auth/google/login",
        headers={"host": "allyrouter.com"},
        follow_redirects=False,
    )
    state = parse_qs(urlsplit(login.headers["location"]).query)["state"][0]

    callback = client.get(
        f"/google_oauth_callback?code=test&state={state}",
        headers={
            "host": "uptimerouter.com",
            "cookie": f"tr_oauth_state={state}",
        },
        follow_redirects=False,
    )

    assert callback.status_code == 400
    assert callback.json()["error"]["message"] == "Invalid OAuth callback host"


@pytest.mark.parametrize(
    "host",
    [
        "attacker.example",
        "api.uptimerouter.com",
    ],
)
def test_oauth_rejects_non_apex_host_instead_of_using_canonical_fallback(
    host: str,
) -> None:
    settings = Settings(
        environment="test",
        google_client_id="canonical-client-id",
        google_client_secret="canonical-client-secret",  # noqa: S106
    )
    client = TestClient(create_app(settings, init_observability=False))

    response = client.get(
        "/auth/google/login",
        headers={"host": host},
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert response.json()["error"]["message"] == "Invalid OAuth host"


@pytest.mark.parametrize(
    "host", ["www.uptimerouter.com", "status.uptimerouter.com", "trust.uptimerouter.com"]
)
def test_oauth_on_redirecting_alias_host_moves_to_exact_apex(host: str) -> None:
    settings = Settings(environment="test")
    client = TestClient(create_app(settings, init_observability=False))

    response = client.get(
        "/auth/google/login?next=/console",
        headers={"host": host},
        follow_redirects=False,
    )

    assert response.status_code == 308
    assert response.headers["location"] == (
        "https://uptimerouter.com/auth/google/login?next=/console"
    )


def test_alias_oauth_callback_exchanges_with_same_domain_credentials() -> None:
    settings = Settings(
        environment="test",
        trusted_domain_aliases="allyrouter.com,uptimerouter.com",
        google_client_id="canonical-client-id",
        google_client_secret="canonical-client-secret",  # noqa: S106
        google_alias_credentials_json=json.dumps(
            {
                "uptimerouter.com": {
                    "client_id": "uptime-client-id",
                    "client_secret": "uptime-client-secret",
                }
            }
        ),
    )
    client = TestClient(create_app(settings, init_observability=False))
    login = client.get(
        "/auth/google/login",
        headers={"host": "uptimerouter.com"},
        follow_redirects=False,
    )
    state = parse_qs(urlsplit(login.headers["location"]).query)["state"][0]
    exchanged: dict[str, Any] = {}

    async def fake_exchange(**kwargs: Any) -> str:
        exchanged.update(kwargs)
        return "test-access-token"  # noqa: S105

    async def fake_fetch_user(**_: Any) -> Any:
        from trusted_router.oauth_provider import OAuthUserInfo

        return OAuthUserInfo(
            sub="uptime-user",
            email="uptime-oauth@example.com",
            email_verified=True,
            display_name="Uptime User",
        )

    with patch("trusted_router.routes.oauth.exchange_code", fake_exchange), patch(
        "trusted_router.routes.oauth.fetch_user",
        fake_fetch_user,
    ):
        callback = client.get(
            f"/google_oauth_callback?code=test-code&state={state}",
            headers={"host": "uptimerouter.com"},
            follow_redirects=False,
        )

    assert callback.status_code == 302
    assert exchanged["client_id"] == "uptime-client-id"
    assert exchanged["client_secret"] == "uptime-client-secret"  # noqa: S105
    assert exchanged["redirect_uri"] == (
        "https://uptimerouter.com/google_oauth_callback"
    )


def test_alias_oauth_credentials_are_normalized_and_fail_closed() -> None:
    settings = Settings(
        environment="test",
        google_alias_credentials_json=json.dumps(
            {
                " UPTIMEROUTER.COM. ": {
                    "client_id": " client-id ",
                    "client_secret": " client-secret ",
                }
            }
        ),
    )
    assert settings.google_alias_credentials == {
        "uptimerouter.com": ("client-id", "client-secret")
    }

    malformed = Settings(
        environment="test",
        github_alias_credentials_json="not-json",
    )
    with pytest.raises(ValueError, match="must be valid JSON"):
        _ = malformed.github_alias_credentials


def test_production_oauth_requires_credentials_for_every_backup_domain() -> None:
    values = {
        "environment": "production",
        "service_surface": "control",
        "attribution_cookie_secret": "oauth-attribution-" + "a" * 32,
        "stripe_webhook_secret": "whsec-test",
        "stripe_secret_key": "sk-test",
        "sentry_dsn": "https://example@example.ingest.sentry.io/1",
        "aws_access_key_id": "test-access-key",
        "aws_secret_access_key": "test-secret-key",
        "ses_from_email": "noreply@example.com",
        **PRODUCTION_SPANNER_STORAGE,
        "byok_kms_key_name": "projects/test/locations/global/keyRings/test/cryptoKeys/test",
        "trusted_domain_aliases": "allyrouter.com,uptimerouter.com",
        "google_client_id": "canonical-google",
        "google_client_secret": "canonical-google-secret",
    }

    with pytest.raises(
        ValidationError,
        match="TR_GOOGLE_ALIAS_CREDENTIALS_JSON is missing configured domain",
    ):
        Settings(**values)

    alias_credentials = {
        domain: {
            "client_id": f"{domain}-client",
            "client_secret": f"{domain}-secret",
        }
        for domain in ("allyrouter.com", "uptimerouter.com")
    }
    alias_only = dict(values)
    alias_only.pop("google_client_id")
    alias_only.pop("google_client_secret")
    with pytest.raises(
        ValidationError,
        match="requires canonical TR_GOOGLE_CLIENT_ID and TR_GOOGLE_CLIENT_SECRET",
    ):
        Settings(
            **alias_only,
            google_alias_credentials_json=json.dumps(alias_credentials),
        )

    settings = Settings(
        **values,
        google_alias_credentials_json=json.dumps(alias_credentials),
    )
    assert set(settings.google_alias_credentials) == {
        "allyrouter.com",
        "uptimerouter.com",
    }


def test_console_uses_attested_api_alias(client: TestClient) -> None:
    signup = STORE.signup(email="alias-console@example.com")
    assert signup is not None
    raw_token, _ = STORE.create_auth_session(
        user_id=signup.user.id,
        provider="email",
        label=signup.user.email or "",
        ttl_seconds=600,
        workspace_id=signup.workspace.id,
        state="active",
    )

    response = client.get(
        "/console/welcome?first=1",
        headers={
            "host": "allyrouter.com",
            "cookie": (
                f"tr_session={raw_token}; tr_pending_reveal={signup.raw_key}"
            ),
        },
    )

    assert response.status_code == 200
    assert "https://api.allyrouter.com/v1" in response.text


@pytest.mark.parametrize("payment_method", ["auto", "paypal", "adyen", "stablecoin", "ach"])
def test_checkout_defaults_are_pages_this_app_serves(client: TestClient, payment_method: str) -> None:
    """A buyer who pays, or backs out, must land on a page that exists. The
    defaults were /billing/... addresses that nothing served (404 after paying)."""
    body = _checkout_body_with_first_party_returns(
        CheckoutRequest(amount="20", payment_method=payment_method),
        _request("trustedrouter.com"),
        Settings(environment="test"),
        workspace_id="ws-1",
    )
    for url in (body.success_url, body.cancel_url):
        assert url is not None
        target = urlsplit(url)
        assert target.netloc == "trustedrouter.com"
        response = client.get(f"{target.path}?{target.query}", follow_redirects=False)
        # The console asks a signed-out buyer to sign in; it never answers 404.
        assert (response.status_code, response.headers["location"]) == (302, "/?reason=signin"), url


def test_paypal_default_return_captures_the_order_even_after_a_sign_in(client: TestClient) -> None:
    """PayPal charges the buyer only when this page captures the order, so a
    browser without a session must come back to it, with the order, after signing in."""
    body = _checkout_body_with_first_party_returns(
        CheckoutRequest(amount="20", payment_method="paypal"),
        _request("trustedrouter.com"),
        Settings(environment="test"),
        workspace_id="ws-1",
    )
    assert body.success_url == "https://trustedrouter.com/console/credits/paypal/capture?workspace=ws-1"
    # PayPal adds the order (token) and the payer to the address it was given.
    response = client.get(
        "/console/credits/paypal/capture?workspace=ws-1&token=5O190127TN364715T&PayerID=ABC",
        follow_redirects=False,
    )
    assert response.status_code == 302
    signin = urlsplit(response.headers["location"])
    assert signin.path == "/"
    assert parse_qs(signin.query) == {
        "reason": ["signin"],
        "next": ["/console/credits/paypal/capture?workspace=ws-1&token=5O190127TN364715T"],
    }
    next_path = parse_qs(signin.query)["next"][0]
    assert safe_next_path(next_path) == next_path  # the sign-in routes keep it


def test_paypal_return_with_an_unreadable_workspace_does_not_keep_the_order(client: TestClient) -> None:
    """Keeping only the order would try it for whichever workspace is selected."""
    response = client.get(
        "/console/credits/paypal/capture",
        params={"workspace": "ws 1/../2", "token": "5O190127TN364715T"},
        follow_redirects=False,
    )
    assert (response.status_code, response.headers["location"]) == (302, "/?reason=signin")


@pytest.mark.parametrize(
    ("payment_method", "outcome"),
    [("auto", "success"), ("card", "success"), ("ach", "processing"), ("bank", "processing"),
     ("us_bank_account", "processing"), ("adyen", "processing")],
)
def test_a_payment_that_settles_later_does_not_return_as_a_success(
    payment_method: str, outcome: str
) -> None:
    body = _checkout_body_with_first_party_returns(
        CheckoutRequest(amount="20", payment_method=payment_method),
        _request("trustedrouter.com"),
        Settings(environment="test"),
        workspace_id="ws-1",
    )
    assert body.success_url == f"https://trustedrouter.com/console/credits?checkout={outcome}"


@pytest.mark.parametrize("token", ["", "a/b", "x&next=//evil.example", "..", "%0d%0aSet-Cookie", "A" * 65])
def test_paypal_return_carries_nothing_but_an_order_id(client: TestClient, token: str) -> None:
    response = client.get(
        "/console/credits/paypal/capture", params={"token": token}, follow_redirects=False
    )
    assert (response.status_code, response.headers["location"]) == (302, "/?reason=signin")


def test_payment_method_setup_returns_to_the_credits_page(
    client: TestClient, user_headers: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    def create(**kwargs: Any) -> dict[str, str]:
        seen.update(kwargs)
        return {"id": "setup", "url": "https://checkout.stripe.com/setup", "mode": "setup"}

    monkeypatch.setattr("trusted_router.routes.billing.create_payment_method_session", create)
    response = client.post("/v1/billing/payment-methods/setup", headers=user_headers)
    assert response.status_code == 201, response.text
    for url, outcome in ((seen["success_url"], "success"), (seen["cancel_url"], "cancel")):
        target = urlsplit(url)
        assert (target.path, target.query) == ("/console/credits", f"payment_method={outcome}")
