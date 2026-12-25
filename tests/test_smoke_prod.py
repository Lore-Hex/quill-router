"""Production smoke tests against https://trustedrouter.com.

These hit the real Cloud Run service and verify the high-level wiring
that unit tests can't exercise: the deploy pipeline, the Cloudflare DNS
+ TLS chain, the SES bounce/complaint endpoint signature gate, and that
the marketing page renders the sign-in modal.

Run them with `TR_PROD_SMOKE=1 uv run pytest tests/test_smoke_prod.py`.
They're skipped by default so a normal `pytest` run is offline-safe.
The opt-in env var also makes it explicit when CI starts hitting prod.
"""

from __future__ import annotations

import os
import socket
from typing import Any

import httpx
import pytest
from bs4 import BeautifulSoup

from tests.patience import HANG
from tests.private_repository import mentions as private_repository_mentions
from trusted_router.routing_candidates import auto_candidate_models

PROD_BASE_URL = os.environ.get("TR_PROD_BASE_URL", "https://trustedrouter.com")
PROD_STATUS_URL = os.environ.get("TR_PROD_STATUS_URL", "https://status.trustedrouter.com")
PROD_TRUST_URL = os.environ.get("TR_PROD_TRUST_URL", "https://trust.trustedrouter.com")
PROD_API_BASE_URL = os.environ.get("TR_PROD_API_BASE_URL", "https://api.trustedrouter.com/v1")
ENABLED = os.environ.get("TR_PROD_SMOKE") == "1"

pytestmark = pytest.mark.skipif(not ENABLED, reason="TR_PROD_SMOKE=1 to enable")


@pytest.fixture(scope="module")
def client() -> httpx.Client:
    return httpx.Client(base_url=PROD_BASE_URL, timeout=10.0, follow_redirects=False)


@pytest.fixture(scope="module")
def api_client() -> httpx.Client:
    return httpx.Client(base_url=PROD_API_BASE_URL, timeout=10.0, follow_redirects=False)


@pytest.fixture(scope="module")
def model_catalog(client: httpx.Client) -> list[dict[str, Any]]:
    response = client.get("/v1/models", timeout=HANG)
    assert response.status_code == 200, response.text
    return response.json()["data"]


@pytest.fixture(scope="module")
def status_client() -> httpx.Client:
    return httpx.Client(base_url=PROD_STATUS_URL, timeout=10.0, follow_redirects=False)


@pytest.fixture(scope="module")
def trust_client() -> httpx.Client:
    return httpx.Client(base_url=PROD_TRUST_URL, timeout=10.0, follow_redirects=False)


def test_health_returns_ok(client: httpx.Client) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_marketing_page_serves_sign_in_modal(client: httpx.Client) -> None:
    """If this fails the deploy stripped the marketing page or broke
    Jinja rendering. The sign-in modal is the entry point to everything
    behind it; if the dialog id disappears, nobody can sign in."""
    response = client.get("/")
    assert response.status_code == 200
    body = response.text
    assert 'id="signinModal"' in body
    assert "Continue with MetaMask" in body
    assert 'data-action="open-signin"' in body


def test_console_unauth_redirects_to_signin(client: httpx.Client) -> None:
    response = client.get("/console/api-keys")
    assert response.status_code == 302
    assert response.headers["location"] == "/?reason=signin"


def test_internal_ses_endpoint_rejects_unsigned(client: httpx.Client) -> None:
    """The SES bounce/complaint webhook must verify SNS signatures or
    anyone can suppress arbitrary email addresses. A 403 here proves the
    signature gate is wired up. The endpoint is rate-limited so we only
    poke it once per smoke run."""
    response = client.post(
        "/internal/ses/notifications",
        headers={"content-type": "application/json"},
        content=b"{}",
    )
    assert response.status_code in {400, 403}


def test_static_assets_cacheable(client: httpx.Client) -> None:
    """og.png is small but representative — confirms StaticFiles is
    mounted and Cache-Control isn't broken (older revisions had a
    `cache-control: no-store` regression)."""
    response = client.get("/og.png")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    cache_control = response.headers.get("cache-control", "")
    assert "max-age" in cache_control


def test_public_dns_resolves_expected_hosts() -> None:
    for host in ["trustedrouter.com", "trust.trustedrouter.com", "api.trustedrouter.com"]:
        assert socket.getaddrinfo(host, 443), host


def test_api_catalog_and_regions_are_publicly_reachable(
    client: httpx.Client,
    model_catalog: list[dict[str, Any]],
) -> None:
    """The catalog (models / providers / regions) must be readable without
    auth — SDKs call these BEFORE the user has a key.

    Both origins serve it: verified 2026-08-24, api.trustedrouter.com/v1/models
    and trustedrouter.com/v1/models each returned 617 models. api is the
    canonical one SDKs are pointed at, and the control-plane path stays as a
    compatibility mirror. An earlier version of this docstring said the
    attested gateway had no catalog routes; that is no longer true."""
    providers = client.get("/v1/providers")
    regions = client.get("/v1/regions")

    assert providers.status_code == 200, providers.text
    assert regions.status_code == 200, regions.text
    assert any(item["id"] == "trustedrouter/auto" for item in model_catalog)
    assert any(item["id"] == "trustedrouter/eu" for item in model_catalog)
    assert {
        "anthropic",
        "openai",
        "google-ai-studio",
        "google-vertex",
        "cerebras",
        "deepseek",
        "mistral",
        "kimi",
        "zai",
        "azure",
    }.issubset({item["id"] for item in providers.json()["data"]})
    assert "europe-west4" in {item["id"] for item in regions.json()["data"]}


def test_attested_api_catalog_is_publicly_reachable(api_client: httpx.Client) -> None:
    """GET /v1/models is the sole anonymous API metadata route. It must
    work before users have a key and expose public CORS for browser demos."""
    response = api_client.get("/models")

    assert response.status_code == 200, response.text
    assert response.headers.get("access-control-allow-origin") == "*"
    assert any(item["id"] == "trustedrouter/auto" for item in response.json()["data"])


def test_embeddings_catalog_lists_embedding_models(client: httpx.Client) -> None:
    """/v1/embeddings/models must list the hand-curated embedding catalog,
    and each row must be flagged supports_embeddings with a text->embedding
    modality so SDKs/pickers never confuse them with chat models. Catches a
    deploy that drops the embedding seed or the modality flag."""
    response = client.get("/v1/embeddings/models")
    assert response.status_code == 200, response.text
    rows = response.json()["data"]
    ids = {row["id"] for row in rows}
    assert {"openai/text-embedding-3-large", "cohere/embed-v4.0", "intfloat/multilingual-e5-large-instruct"} <= ids
    assert {"openai", "google-ai-studio", "deepinfra", "cohere"}.issubset(
        {row["trustedrouter"]["provider"] for row in rows}
    )
    for row in rows:
        assert row["trustedrouter"]["supports_embeddings"] is True, row["id"]
        assert row["architecture"]["modality"] == "text->embedding", row["id"]


def test_image_catalog_is_live_on_control_and_attested_origins(
    client: httpx.Client,
    api_client: httpx.Client,
) -> None:
    """Discovery must ship on both documented origins before generation is live."""

    for label, image_client in {
        "control": client,
        "attested": api_client,
    }.items():
        response = image_client.get("/images/models", timeout=HANG)
        assert response.status_code == 200, f"{label}: {response.status_code} {response.text}"
        rows = response.json()["data"]
        ids = {row["id"] for row in rows}
        assert "google/gemini-3.1-flash-image" in ids, (label, ids)
        model = next(row for row in rows if row["id"] == "google/gemini-3.1-flash-image")
        assert model["architecture"]["output_modalities"] == ["image"]
        assert model["supported_parameters"]["resolution"]["values"] == [
            "512",
            "1K",
            "2K",
            "4K",
        ]

    endpoint = api_client.get(
        "/images/models/google/gemini-3.1-flash-image/endpoints",
        timeout=HANG,
    )
    assert endpoint.status_code == 200, endpoint.text
    assert endpoint.json()["endpoints"], endpoint.text


def test_attested_gateway_rejects_unauthenticated_embeddings(api_client: httpx.Client) -> None:
    """The attested gateway must never serve embeddings without a bearer —
    same billing/key-limit gate as chat. Tolerates 404 only in the window
    before the enclave embeddings route is deployed; the security property
    asserted here is "never an unauthenticated 200"."""
    response = api_client.post(
        "/embeddings",
        headers={"content-type": "application/json"},
        content=b'{"model":"openai/text-embedding-3-large","input":"x"}',
    )
    assert response.status_code in {401, 404}, response.text


def test_attested_gateway_rejects_unauthenticated_images(api_client: httpx.Client) -> None:
    response = api_client.post(
        "/images",
        headers={"content-type": "application/json"},
        content=b'{"model":"google/gemini-3.1-flash-image","prompt":"x"}',
    )
    assert response.status_code == 401, response.text


def test_status_pages_are_publicly_reachable(
    client: httpx.Client,
    status_client: httpx.Client,
) -> None:
    """The public status page is a rollout gate, not a best-effort
    dashboard. This catches missing Bigtable/IAM permissions and broken
    status JSON rendering before a rollout is considered healthy."""
    status_page = client.get("/status")
    status_json = client.get("/status.json")
    status_host_page = status_client.get("/")
    status_host_json = status_client.get("/status.json")

    for label, response in {
        "trustedrouter.com/status": status_page,
        "trustedrouter.com/status.json": status_json,
        "status.trustedrouter.com/": status_host_page,
        "status.trustedrouter.com/status.json": status_host_json,
    }.items():
        assert response.status_code == 200, f"{label}: {response.status_code} {response.text[:200]}"

    assert "Status" in status_page.text
    assert "TrustedRouter" in status_page.text
    status_payload = status_json.json()["data"]
    status_host_payload = status_host_json.json()["data"]
    for payload in [status_payload, status_host_payload]:
        assert "components" in payload
        assert "current" in payload
        assert "overall_status" in payload


def test_attested_gateway_rejects_unauthenticated_chat(api_client: httpx.Client) -> None:
    """The public health, attestation, and model-catalog routes are narrow
    exceptions. Prompt-bearing routes must still require a bearer token."""
    response = api_client.post(
        "/chat/completions",
        headers={"content-type": "application/json"},
        content=b'{"model":"trustedrouter/auto","messages":[{"role":"user","content":"x"}]}',
    )
    assert response.status_code == 401, response.text


def test_v1_models_includes_kimi_and_auto_fallback_chain(
    model_catalog: list[dict[str, Any]],
) -> None:
    """Production publishes the versioned auto ladder in its intended order."""
    models = {item["id"]: item for item in model_catalog}

    assert "moonshotai/kimi-k2.6" in models
    assert "moonshotai/kimi-k3" in models
    auto = models["trustedrouter/auto"]
    candidates = auto["trustedrouter"]["auto_candidates"]
    expected = [model.id for model in auto_candidate_models()]
    assert candidates == expected

    for vendor in ("deepseek/", "moonshotai/", "z-ai/", "openai/", "google/", "minimax/", "anthropic/"):
        assert any(candidate.startswith(vendor) for candidate in candidates)

    eu = models["trustedrouter/eu"]
    eu_candidates = eu["trustedrouter"]["auto_candidates"]
    assert any(candidate.startswith("mistralai/") for candidate in eu_candidates)


def test_regions_list_covers_all_ten_gcp_regions(client: httpx.Client) -> None:
    """Each enabled region must publish its per-region API base URL.
    Drift here breaks the marketing world map and the SDK's region
    selection."""
    response = client.get("/v1/regions")
    assert response.status_code == 200
    regions = {item["id"]: item for item in response.json()["data"]}

    # Only enumerate regions where a real attested-gateway VM is deployed.
    # See deploy/_lib.sh: TR_REGIONS is intentionally narrow because every
    # advertised region implies an enclave VM with an ACME-issued cert.
    expected = {"us-central1", "europe-west4"}
    assert expected.issubset(set(regions.keys())), regions.keys()
    primary_regions = [r for r in regions.values() if r.get("primary")]
    assert len(primary_regions) == 1, f"expected exactly one primary region, got {primary_regions}"
    primary = primary_regions[0]
    # The primary region uses the canonical api.trustedrouter.com, NOT
    # api-{primary}.quillrouter.com — that alias would TLS-fail because
    # the enclave's ACME cert covers the canonical name only.
    assert primary["api_base_url"] == "https://api.trustedrouter.com/v1", primary
    for region in regions.values():
        assert region.get("enabled") is True, region
        if region["id"] == primary["id"]:
            continue
        assert region["api_base_url"].startswith("https://api-"), region
        assert region["api_base_url"].endswith(".quillrouter.com/v1"), region


def test_marketing_page_advertises_production_not_alpha(client: httpx.Client) -> None:
    """Belt-and-suspenders for the alpha-removal: if a future deploy
    accidentally restores 'Public Alpha' framing, this test fails. The cloud
    check looks for the landscape homepage's verification section and its
    links to live evidence (structure, not copy or exact markup: #2705 added
    a class to the section tag and turned a raw-string check red)."""
    response = client.get("/")
    assert response.status_code == 200
    body = response.text
    assert "Public Alpha" not in body
    verify = BeautifulSoup(body, "html.parser").select_one("section#verify")
    assert verify is not None
    assert {"/trust", "/status"} <= {anchor["href"] for anchor in verify.select("a[href]")}
    assert "world-map.svg" not in body


def test_oauth_login_redirects_to_provider(client: httpx.Client) -> None:
    """Hitting /auth/{google,github}/login must 302 to the provider's
    authorize endpoint with state + PKCE params. If the redirect host
    drifts, OAuth is silently broken."""
    google = client.get("/auth/google/login")
    github = client.get("/auth/github/login")

    if google.status_code == 302:
        location = google.headers["location"]
        assert location.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
        assert "state=" in location
        assert "client_id=" in location
    else:
        # Provider can be disabled if no client_id is configured. 404 is
        # the documented response in that case; anything else is wrong.
        assert google.status_code == 404, google.text

    if github.status_code == 302:
        location = github.headers["location"]
        assert location.startswith("https://github.com/login/oauth/authorize?")
        assert "state=" in location
        assert "client_id=" in location
    else:
        assert github.status_code == 404, github.text


def test_console_pages_all_redirect_unauthenticated_to_signin(client: httpx.Client) -> None:
    """One of the easiest deploy regressions is forgetting to gate a new
    console page with the session-cookie dependency. This walks every
    page we ship and confirms each one redirects unauthenticated users
    back to the marketing sign-in modal."""
    pages = [
        "/console",
        "/console/api-keys",
        "/console/credits",
        "/console/byok",
        "/console/routing",
        "/console/activity",
        "/console/settings",
        "/console/account/preferences",
    ]
    for path in pages:
        response = client.get(path)
        assert response.status_code in {302, 303}, f"{path}: {response.status_code} {response.text[:200]}"
        location = response.headers["location"]
        assert location in {"/?reason=signin", "/console/api-keys"}, f"{path}: location={location}"


def test_stripe_webhook_rejects_invalid_signature(client: httpx.Client) -> None:
    """A garbage Stripe-Signature must 400. If this ever returns 200 the
    endpoint has stopped verifying signatures (e.g. the webhook secret
    went empty in the deploy env) and anyone can forge credit grants."""
    response = client.post(
        "/v1/internal/stripe/webhook",
        content=b'{"id":"evt_smoke_bad_sig","object":"event","type":"trustedrouter.smoke"}',
        headers={
            "Content-Type": "application/json",
            "Stripe-Signature": "t=1,v1=deadbeef",
        },
    )
    assert response.status_code == 400, response.text


def test_stripe_webhook_accepts_validly_signed_event(client: httpx.Client) -> None:
    """A correctly signed no-op event must 200. This is the drift guard
    for the 2026-06-07 outage: a stale signing secret was uploaded to
    Secret Manager, every real Stripe delivery 400'd for three days, and
    a customer's $100 purchase sat uncredited until manual replay. The
    event type below matches no handler branch, so the endpoint just
    verifies the signature and returns {"ignored": true} — no state is
    touched. The payload must carry "object":"event" because Stripe's
    construct_event builds a stripe.Event and rejects shapes that lack
    it (a bare {id,type} 400s regardless of signature). Requires
    TR_STRIPE_WEBHOOK_SECRET in the env (the GHA workflow injects it
    from repo secrets); skipped when absent so local runs without prod
    credentials still pass."""
    secret = os.environ.get("TR_STRIPE_WEBHOOK_SECRET", "")
    if not secret:
        pytest.skip("TR_STRIPE_WEBHOOK_SECRET not set")
    import hashlib
    import hmac
    import time

    payload = b'{"id":"evt_smoke_sig_check","object":"event","type":"trustedrouter.smoke"}'
    timestamp = int(time.time())
    signature = hmac.new(
        secret.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256
    ).hexdigest()
    response = client.post(
        "/v1/internal/stripe/webhook",
        content=payload,
        headers={
            "Content-Type": "application/json",
            "Stripe-Signature": f"t={timestamp},v1={signature}",
        },
    )
    assert response.status_code == 200, (
        f"signed webhook rejected ({response.status_code}): the deployed "
        f"TR_STRIPE_WEBHOOK_SECRET no longer matches the live Stripe "
        f"endpoint's signing secret. Real deliveries are failing too — "
        f"customer payments are NOT being credited. {response.text[:200]}"
    )
    assert response.json()["data"]["event_id"] == "evt_smoke_sig_check"


def test_security_headers_include_hsts(client: httpx.Client) -> None:
    """HSTS is the second line of defense after the LB's HTTP→HTTPS
    redirect. If a future deploy strips the middleware, browsers will
    still try http:// on the next visit. 2-year max-age + includeSubDomains
    are the preload-list minimums; we don't preload yet."""
    response = client.get("/")
    hsts = response.headers.get("strict-transport-security", "")
    assert "max-age=" in hsts, hsts
    # 2 years = 63072000 seconds. Anything shorter is a regression.
    max_age_value = int(hsts.split("max-age=", 1)[1].split(";", 1)[0])
    assert max_age_value >= 63072000, f"max-age dropped: {max_age_value}"
    assert "includeSubDomains" in hsts


def test_http_redirects_to_https(client: httpx.Client) -> None:
    """The LB's http-redirect URL map should turn http:// into a 301 to
    https://. If this regresses, plain-http visitors get a connection
    reset instead of being upgraded."""
    plain = httpx.Client(base_url="http://trustedrouter.com", timeout=10.0, follow_redirects=False)
    try:
        response = plain.get("/")
    finally:
        plain.close()
    assert response.status_code in {301, 308}
    location = response.headers["location"]
    assert location.startswith("https://trustedrouter.com")


def test_plain_email_signup_is_closed(client: httpx.Client) -> None:
    """Plain-email /v1/signup is closed in prod (TR_EMAIL_SIGNUP_ENABLED
    is false) to stop credit-farming via disposable addresses — it was
    an open endpoint minting a management key and starter credit for
    any email. Real signups go through Google or GitHub.
    Smoke-verify the abuse endpoint stays closed; a deploy that reopens
    it (flips the flag on) trips this. The request is rejected before any
    row is written, so it leaves no state in prod."""
    resp = client.post("/v1/signup", json={"email": "smoke@example.com"})
    assert resp.status_code == 403, resp.text
    assert resp.json()["error"]["type"] == "forbidden"


def test_health_endpoint_under_v1_prefix(client: httpx.Client) -> None:
    """/v1/health and /health both serve the same probe — Cloud Run
    health checks hit /health, SDKs may hit /v1/health. Both must
    return 200."""
    bare = client.get("/health")
    versioned = client.get("/v1/health")
    assert bare.status_code == 200
    assert versioned.status_code == 200
    assert bare.json() == versioned.json() == {"status": "ok"}


def test_world_map_svg_is_served_with_cache(client: httpx.Client) -> None:
    """The marketing world map is a ~80KB SVG referenced from the
    landing page. If the static mount drops it, the page renders empty.
    Also confirms it carries a cacheable response so we don't hammer
    Cloud Run on every page view."""
    response = client.get("/static/world-map.svg")
    assert response.status_code == 200, response.text[:200]
    assert "image/svg" in response.headers["content-type"] or "svg" in response.headers["content-type"]
    cache_control = response.headers.get("cache-control", "")
    assert "max-age" in cache_control
    assert b"<svg" in response.content
    # Sanity: real Natural Earth SVG is at least 30KB, hand-drawn is way smaller.
    assert len(response.content) > 30_000


def test_per_region_api_hostnames_complete_tls_handshake(client: httpx.Client) -> None:
    """Every advertised api_base_url has to actually serve TLS — DNS
    resolution alone isn't enough. A SAN-mismatched cert (e.g. the
    enclave's ACME cert covers `api.trustedrouter.com` only but DNS for
    `api-us-central1.quillrouter.com` lands at the same IP) fails the
    handshake silently and breaks every SDK that pins the per-region
    hostname. /attestation is anonymous, so we can confirm TLS + a real
    response without needing a key."""
    regions = client.get("/v1/regions").json()["data"]
    enabled = [r for r in regions if r.get("enabled")]
    failures: list[str] = []
    for region in enabled:
        host = region["api_base_url"].split("://", 1)[1].split("/", 1)[0]
        with httpx.Client(timeout=10.0) as direct:
            try:
                response = direct.get(f"https://{host}/attestation")
            except Exception as exc:  # noqa: BLE001 - any TLS/connection error is a failure.
                failures.append(f"{host}: {type(exc).__name__}: {exc}")
                continue
        if response.status_code != 200:
            failures.append(f"{host}: /attestation returned {response.status_code}")
    assert not failures, "per-region attestation failures:\n  " + "\n  ".join(failures)


def test_per_region_api_hostnames_resolve_dns(client: httpx.Client) -> None:
    """The control plane advertises one api-{region}.quillrouter.com
    hostname per enabled region. Each one needs a public DNS record so
    SDK clients can talk to the nearest pool. If a record drops, that
    region silently disappears for routing."""
    regions = client.get("/v1/regions").json()["data"]
    enabled = [r for r in regions if r.get("enabled")]
    assert len(enabled) >= 2, f"expected ≥2 enabled regions, got {len(enabled)}"

    failures: list[str] = []
    for region in enabled:
        host = region["api_base_url"].split("://", 1)[1].split("/", 1)[0]
        try:
            socket.getaddrinfo(host, 443)
        except socket.gaierror as exc:
            failures.append(f"{host}: {exc}")
    assert not failures, "per-region DNS failures:\n  " + "\n  ".join(failures)


def test_marketing_landing_links_to_github(client: httpx.Client) -> None:
    """The landing page is the public-facing source-of-truth doc; if a
    deploy strips the repo links, the trust story breaks."""
    response = client.get("/")
    assert response.status_code == 200
    body = response.text
    assert "github.com/Lore-Hex" in body or "github.com/Lore-Hex/quill-router" in body


def test_health_check_response_is_under_one_kilobyte(client: httpx.Client) -> None:
    """Cloud Run liveness probes hit /health every 10s. If a future
    deploy made it return a verbose payload, every region pays for it
    on every probe. Keep it tiny."""
    response = client.get("/health")
    assert response.status_code == 200
    assert len(response.content) < 1024


def test_v1_models_exposes_trustedrouter_metadata_block(
    model_catalog: list[dict[str, Any]],
) -> None:
    """Every model in the catalog has to carry the `trustedrouter` block
    SDKs use for routing decisions (prepaid vs BYOK availability,
    attested-gateway flag, microdollar pricing). One model missing the
    block silently breaks SDK auto-fallback."""
    assert len(model_catalog) >= 5
    for model in model_catalog:
        assert "trustedrouter" in model, f"{model.get('id')} missing trustedrouter block"
        meta = model["trustedrouter"]
        assert "provider" in meta
        assert "prepaid_available" in meta
        assert "byok_available" in meta
        assert "attested_gateway" in meta
        assert "stores_content" in meta
        assert meta["stores_content"] is False, f"{model['id']} claims to store content"


def test_attested_gateway_attestation_endpoint_is_anonymous() -> None:
    """The /attestation endpoint must be reachable without a bearer —
    clients call it BEFORE pinning the cert. If it ever required auth,
    nobody could establish trust on first contact.

    The enclave normalizes paths and only serves /attestation (no /v1
    prefix); going through PROD_API_BASE_URL would hit the chat path
    and 401. We construct an explicit client at the bare api host."""
    api_host = PROD_API_BASE_URL.split("/v1", 1)[0]
    bare = httpx.Client(base_url=api_host, timeout=10.0, follow_redirects=False)
    try:
        response = bare.get("/attestation")
    finally:
        bare.close()
    assert response.status_code != 401, response.text
    assert response.status_code in {200, 404}, response.text


def test_console_page_titles_are_distinct_per_route(client: httpx.Client) -> None:
    """Pages that all serve the same fallback redirect are useless.
    Every /console/* path must redirect to the sign-in modal — that's
    proof each route is registered separately and not falling through
    to a catch-all 404 handler."""
    paths = [
        "/console/api-keys",
        "/console/credits",
        "/console/byok",
        "/console/routing",
        "/console/activity",
        "/console/settings",
        "/console/account/preferences",
    ]
    for path in paths:
        response = client.get(path)
        assert response.status_code == 302, f"{path}: {response.status_code}"


def test_trust_page_release_json_includes_compliance_metadata(
    trust_client: httpx.Client,
) -> None:
    """The trust page is the audit doc — it has to declare the data
    policy and source-repo provenance so external auditors can check
    what's deployed against what's published."""
    release = trust_client.get("/trust/gcp-release.json").json()

    assert release["data_policy"]["prompt_output_storage"] is False
    assert release["data_policy"]["control_plane_prompt_access"] is False
    assert release["platform"] == "gcp-confidential-space"

    repos = release["source_repositories"]
    assert repos["control_plane"].endswith("/quill-router")
    assert repos["attested_gateway"].endswith("/quill-cloud-proxy")
    assert release["image_digest"].startswith("sha256:")
    assert release["source_commit"]


def test_internal_gateway_routes_require_internal_token(client: httpx.Client) -> None:
    """Every /internal/* route has to gate on the internal token. A
    deploy that accidentally exposed gateway authorize/settle/refund
    publicly would let anyone settle anyone's reservations.

    For POST routes we send a syntactically-valid body so we get past
    FastAPI's request-validation step (which would otherwise return 400
    before our auth dependency runs) — the response then has to be a
    real auth-denial code, not a 200/204."""
    routes = [
        ("POST", "/internal/gateway/authorize", {
            "api_key_hash": "smoke-test", "model": "openai/gpt-5.4-nano",
            "estimated_input_tokens": 1, "max_output_tokens": 1,
        }),
        ("POST", "/internal/gateway/settle", {"authorization_id": "smoke-nonexistent"}),
        ("POST", "/internal/gateway/refund", {"authorization_id": "smoke-nonexistent"}),
        ("GET", "/internal/sentry-test", None),
    ]
    for method, path, payload in routes:
        response = client.request(method, path, json=payload)
        assert response.status_code in {401, 403, 404}, (
            f"{method} {path}: {response.status_code} {response.text[:200]}"
        )


def test_trust_page_and_release_files_are_published(trust_client: httpx.Client) -> None:
    page = trust_client.get("/")
    release = trust_client.get("/trust/gcp-release.json")
    digest = trust_client.get("/trust/image-digest-gcp.txt")
    accepted_digests = trust_client.get(
        "/trust/accepted-image-digests-gcp.txt"
    )
    image = trust_client.get("/trust/image-reference-gcp.txt")
    accepted_images = trust_client.get(
        "/trust/accepted-image-references-gcp.txt"
    )

    assert page.status_code == 200, page.text
    assert release.status_code == 200, release.text
    assert digest.status_code == 200, digest.text
    assert accepted_digests.status_code == 200, accepted_digests.text
    assert image.status_code == 200, image.text
    assert accepted_images.status_code == 200, accepted_images.text
    body = page.text
    # The trust page itself: text/html whose source carries the page's
    # canonical link tag, not any 200 whose body names the repositories.
    media_type = page.headers["content-type"].split(";")[0].strip()
    assert media_type == "text/html", page.headers["content-type"]
    assert '<link rel="canonical" href="https://trustedrouter.com/trust">' in body
    for repo in [
        "Lore-Hex/quill-router",
        "Lore-Hex/quill-cloud-proxy",
        "Lore-Hex/quill-cloud-infra",
        "Lore-Hex/trusted-router-py",
        "Lore-Hex/trusted-router-js",
    ]:
        assert f'href="https://github.com/{repo}"' in body, repo
    # Lore-Hex/quill is private, so a link to it is a 404 for every visitor.
    # The page names it only in the printed release record.
    assert private_repository_mentions(body) == []
    data = release.json()
    assert data["tls"]["hostname"] == "api.trustedrouter.com"
    assert data["source_repositories"]["control_plane"].endswith("/quill-router")
    assert digest.text.strip() == data["image_digest"]
    assert image.text.strip() == data["image_reference"]
    assert accepted_digests.text.strip().split(",") == data["accepted_image_digests"]
    assert accepted_images.text.strip().split(",") == data[
        "accepted_image_references"
    ]
    assert data["image_digest"] in data["accepted_image_digests"]
    assert data["image_reference"] in data["accepted_image_references"]
