from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import logging
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

import trusted_router.acquisition as acquisition_module
from tests.fakes.spanner import make_fake_store
from trusted_router.acquisition import (
    ATTRIBUTION_COOKIE_NAME,
    AttributionContext,
    decode_attribution_cookie,
    encode_attribution_cookie,
    record_free_credit_exhausted_safely,
    record_successful_api_call,
)
from trusted_router.config import Settings
from trusted_router.google_ads_conversions import decrypt_google_ads_click_id
from trusted_router.storage import STORE
from trusted_router.storage_models import AcquisitionAttribution


@pytest.mark.parametrize(("mode", "env", "headers", "expected"), [
    ("edge_header", "production", [("x-trustedrouter-client-ip", "8.8.8.8"), ("x-forwarded-for", "1.1.1.1")], "8.8.8.8"),
    ("edge_header", "production", [("x-trustedrouter-client-ip", "2606:4700:4700:0000::1111")], "2606:4700:4700::1111"),
    ("edge_header", "production", [("x-forwarded-for", "8.8.8.8")], None),
    ("untrusted", "production", [("x-trustedrouter-client-ip", "8.8.8.8")], None),
    ("edge_header", "test", [("x-trustedrouter-client-ip", "8.8.8.8")], None),
    ("edge_header", "production", [("x-trustedrouter-client-ip", "8.8.8.8")] * 2, None),
    ("edge_header", "production", [("x-trustedrouter-client-ip", "8.8.8.8"), ("sec-gpc", "1")], None),
    ("edge_header", "production", [("x-trustedrouter-client-ip", "8.8.8.8"), ("dnt", "1")], None),
    ("edge_header", "production", [("x-trustedrouter-client-ip", "10.0.0.1")], None),
    ("edge_header", "production", [("x-trustedrouter-client-ip", "fe80::1%en1")], None),
    ("edge_header", "production", [("x-trustedrouter-client-ip", "8.8.8.8, 1.1.1.1")], None),
])
def test_website_peer_is_on_this_request_only(mode, env, headers, expected, caplog):
    from fastapi import FastAPI, Request

    app = FastAPI()
    app.state.settings = Settings().model_copy(update={"environment": env, "rate_limit_client_ip_mode": mode})
    req = Request({"type": "http", "app": app, "path": "/", "client": ("1.1.1.1", 443),
                   "headers": [(k.encode(), v.encode()) for k, v in headers]})
    touch = {"utm_source": "direct"}
    req.state.acquisition_attribution = AttributionContext("a"*32, touch, touch, "2026-11-19")
    assert acquisition_module.pageview_attribution_fields(req).get("website_client_ip") == expected
    with caplog.at_level(logging.INFO):
        acquisition_module.log_browser_funnel_event(req, "landing_engaged")
        acquisition_module.log_exchange_site_funnel_event(req, "enterprise_brief_delivered", touch)
    events = [r for r in caplog.records if r.name == acquisition_module.__name__ and r.msg.startswith("acquisition.")]
    if any(k in {"dnt", "sec-gpc"} for k, _ in headers):
        assert not events
    else:
        assert len(events) == 2
        assert all(getattr(r, "website_client_ip", None) == expected for r in events)


def _campaign_landing(client: TestClient, *, click_id: str = "google-click-123") -> None:
    response = client.get(
        "/openrouter-alternative"
        "?utm_source=google&utm_medium=paid_search"
        "&utm_campaign=router_launch&utm_content=privacy_a"
        f"&gclid={click_id}"
    )
    assert response.status_code == 200


def _signup(client: TestClient, email: str = "attributed@example.com") -> dict[str, object]:
    response = client.post("/v1/signup", json={"email": email, "name": "Attributed"})
    assert response.status_code == 201, response.text
    payload = response.json()["data"]
    assert isinstance(payload, dict)
    return payload


def test_oauth_snapshot_keeps_first_touch_and_is_bound_to_login() -> None:
    from starlette.requests import Request

    settings = Settings()
    now = dt.datetime.now(dt.UTC).isoformat()
    touch = {"utm_source": "google", "utm_campaign": "launch", "utm_content": "creative-a",
             "landing_path": "/vibe-coders", "referer_host": "www.google.com", "captured_at": now}
    context = AttributionContext("a" * 32, touch, touch, now)
    start = Request({"type": "http", "headers": []})
    start.state.acquisition_attribution = context
    value = acquisition_module.oauth_attribution_snapshot(start, settings, "login-state")
    assert value and "www.google.com" not in value
    callback = Request({"type": "http", "headers": []})
    acquisition_module.restore_oauth_attribution(callback, settings, "other-state", value)
    assert acquisition_module.request_attribution(callback) is None
    acquisition_module.restore_oauth_attribution(callback, settings, "login-state", value)
    assert acquisition_module.request_attribution(callback) == context
    private = Request({"type": "http", "headers": [(b"sec-gpc", b"1")]})
    acquisition_module.restore_oauth_attribution(private, settings, "login-state", value)
    assert acquisition_module.request_attribution(private) is None


def test_signup_logs_joinable_account_but_never_email_or_raw_user_id(client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="trusted_router.acquisition")
    _campaign_landing(client)
    payload = _signup(client)
    event = next(r for r in caplog.records if r.getMessage() == "acquisition.signup_completed")
    assert event.account_fingerprint == hashlib.sha256(("tr-account:" + str(payload["user_id"])).encode()).hexdigest()
    assert event.identity_link_status == "linked"
    assert event.customer_domain_verified is False
    assert str(payload['user_id']) not in json.dumps(event.__dict__, default=str)
    assert 'attributed@example.com' not in json.dumps(event.__dict__, default=str)


def _legacy_cookie(
    context: AttributionContext,
    settings: Settings,
    *,
    version: int,
) -> str:
    payload = {
        "v": version,
        "anonymous_id": context.anonymous_id,
        "first_touch": context.first_touch,
        "last_touch": context.last_touch,
        "created_at": context.created_at,
    }
    encoded = acquisition_module._b64encode(  # noqa: SLF001 - migration fixture.
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    )
    signature = hmac.new(
        acquisition_module._cookie_signing_key(settings),  # noqa: SLF001
        encoded.encode("ascii"),
        acquisition_module.hashlib.sha256,
    ).digest()
    return f"{encoded}.{acquisition_module._b64encode(signature)}"  # noqa: SLF001


def test_cookie_round_trip_and_tamper_rejection() -> None:
    settings = Settings(
        internal_gateway_token="cookie-signing-root"  # noqa: S106 - test fixture secret.
    )
    now = dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    touch = {
        "utm_source": "google",
        "utm_medium": "paid_search",
        "utm_campaign": "launch",
        "gclid_fingerprint": "a" * 64,
        "landing_path": "/openrouter-alternative",
        "captured_at": now,
    }
    context = AttributionContext("a" * 32, touch, touch, now)

    encoded = encode_attribution_cookie(context, settings)
    assert decode_attribution_cookie(encoded, settings) == context
    assert decode_attribution_cookie(encoded + "tampered", settings) is None
    assert (
        decode_attribution_cookie(
            encoded,
            Settings(internal_gateway_token="rotated"),  # noqa: S106 - test fixture secret.
        )
        is None
    )


def test_derived_cookie_key_matches_legacy_gateway_root_bidirectionally() -> None:
    token = "pretend-gateway-token-value-1234567890"  # noqa: S105 - fixed test vector.
    derived = hmac.new(
        token.encode(),
        b"trustedrouter-attribution-cookie-v1",
        hashlib.sha256,
    ).digest()
    encoded_key = base64.b64encode(derived).decode("ascii")
    assert encoded_key == "aDMnBV9nDwwAD1tr4MpooFMj7i8Kv6lB5Q9LTmrjTfc="

    legacy = Settings(
        environment="test",
        service_surface="combined",
        internal_gateway_token=token,
    )
    public = Settings(
        environment="test",
        service_surface="public",
        attribution_cookie_key=encoded_key,
    )
    assert acquisition_module._cookie_signing_key(legacy) == derived  # noqa: SLF001
    assert acquisition_module._cookie_signing_key(public) == derived  # noqa: SLF001

    now = dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    touch = {"utm_source": "compatibility", "landing_path": "/", "captured_at": now}
    context = AttributionContext("e" * 32, touch, touch, now)

    public_cookie = encode_attribution_cookie(context, public)
    legacy_cookie = encode_attribution_cookie(context, legacy)
    assert decode_attribution_cookie(public_cookie, legacy) == context
    assert decode_attribution_cookie(legacy_cookie, public) == context


def test_expired_cookie_is_rejected() -> None:
    settings = Settings(
        internal_gateway_token="cookie-signing-root"  # noqa: S106 - test fixture secret.
    )
    old = (dt.datetime.now(dt.UTC) - dt.timedelta(days=91)).replace(microsecond=0)
    created_at = old.isoformat().replace("+00:00", "Z")
    touch = {
        "utm_source": "x",
        "utm_medium": "paid_social",
        "landing_path": "/",
        "captured_at": created_at,
    }
    encoded = encode_attribution_cookie(
        AttributionContext("b" * 32, touch, touch, created_at), settings
    )
    assert decode_attribution_cookie(encoded, settings) is None


def test_legacy_v1_cookie_with_raw_click_id_is_rejected() -> None:
    settings = Settings(
        internal_gateway_token="cookie-signing-root"  # noqa: S106 - test fixture secret.
    )
    now = dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    legacy_touch = {
        "utm_source": "google",
        "utm_medium": "paid_search",
        "gclid": "legacy-raw-click-id",
        "landing_path": "/",
        "captured_at": now,
    }
    context = AttributionContext("c" * 32, legacy_touch, legacy_touch, now)
    encoded = _legacy_cookie(context, settings, version=1)

    assert decode_attribution_cookie(encoded, settings) is None


def test_legacy_v2_fingerprint_cookie_remains_readable() -> None:
    settings = Settings(
        internal_gateway_token="cookie-signing-root"  # noqa: S106 - test fixture secret.
    )
    now = dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    touch = {
        "utm_source": "google",
        "gclid_fingerprint": "d" * 64,
        "landing_path": "/",
        "captured_at": now,
    }
    context = AttributionContext("d" * 32, touch, touch, now)

    assert (
        decode_attribution_cookie(_legacy_cookie(context, settings, version=2), settings) == context
    )


def test_paid_landing_sets_signed_httponly_cookie(client: TestClient) -> None:
    response = client.get(
        "/?utm_source=x&utm_medium=paid_social&utm_campaign=privacy&twclid=tw-123"
    )
    assert response.status_code == 200
    set_cookie = response.headers["set-cookie"]
    assert f"{ATTRIBUTION_COOKIE_NAME}=" in set_cookie
    assert "HttpOnly" in set_cookie
    assert "SameSite=lax" in set_cookie
    assert "tw-123" not in set_cookie

    encoded = client.cookies.get(ATTRIBUTION_COOKIE_NAME)
    context = decode_attribution_cookie(encoded, client.app.state.settings)
    assert context is not None
    assert context.last_touch["utm_source"] == "x"
    assert context.last_touch["utm_medium"] == "paid_social"
    assert context.last_touch["twclid_fingerprint"]
    assert "twclid" not in context.last_touch


def test_valid_experiment_identity_survives_cookie_and_signup(client: TestClient) -> None:
    response = client.get(
        "/openrouter-alternative/test/g3_or_migrate_attest_key"
        "?utm_source=google&utm_medium=paid_search"
        "&utm_campaign=google_search_messages_v3"
        "&utm_content=g3_or_migrate_attest_key"
        "&tr_exp=google_search_messages_v3"
        "&tr_cell=g3_or_migrate_attest_key"
    )
    assert response.status_code == 200
    context = decode_attribution_cookie(
        client.cookies.get(ATTRIBUTION_COOKIE_NAME),
        client.app.state.settings,
    )
    assert context is not None
    assert context.last_touch["experiment_id"] == "google_search_messages_v3"
    assert context.last_touch["experiment_cell_id"] == "g3_or_migrate_attest_key"

    payload = _signup(client, "experiment-cell@example.com")
    record = STORE.get_acquisition_attribution(str(payload["workspace_id"]))
    assert record is not None
    assert record.first_touch["experiment_id"] == "google_search_messages_v3"
    assert record.first_touch["experiment_cell_id"] == "g3_or_migrate_attest_key"


@pytest.mark.parametrize(
    "query",
    (
        "tr_exp=google_search_messages_v3",
        "tr_cell=g3_or_migrate_attest_key",
        "tr_exp=google-search&tr_cell=g3_or_migrate_attest_key",
        "tr_exp=google_search_messages_v3&tr_cell=bad%3Fcell",
    ),
)
def test_invalid_or_partial_experiment_identity_is_discarded(
    client: TestClient,
    query: str,
) -> None:
    response = client.get(f"/?utm_source=google&{query}")
    assert response.status_code == 200
    context = decode_attribution_cookie(
        client.cookies.get(ATTRIBUTION_COOKIE_NAME),
        client.app.state.settings,
    )
    assert context is not None
    assert "experiment_id" not in context.last_touch
    assert "experiment_cell_id" not in context.last_touch


@pytest.mark.parametrize(
    ("path", "campaign"),
    [
        ("/openrouter-alternative", "exact_openrouter_migration_20260809"),
        ("/private-llm-api", "exact_private_llm_20260809"),
        ("/llm-failover", "exact_provider_failover_20260809"),
        ("/latest-model-apis", "exact_hot_models_20260809"),
    ],
)
def test_exact_intent_landings_keep_distinct_first_party_attribution(
    client: TestClient,
    path: str,
    campaign: str,
) -> None:
    response = client.get(
        f"{path}?utm_source=google&utm_medium=paid_search"
        f"&utm_campaign={campaign}&utm_content=rsa1&gclid=click-{campaign}"
    )

    assert response.status_code == 200
    context = decode_attribution_cookie(
        client.cookies.get(ATTRIBUTION_COOKIE_NAME), client.app.state.settings
    )
    assert context is not None
    assert context.last_touch["utm_source"] == "google"
    assert context.last_touch["utm_medium"] == "paid_search"
    assert context.last_touch["utm_campaign"] == campaign
    assert context.last_touch["utm_content"] == "rsa1"
    assert context.last_touch["landing_path"] == path
    assert context.last_touch["gclid_fingerprint"]
    assert "gclid" not in context.last_touch


def test_first_touch_is_preserved_and_last_touch_updates(client: TestClient) -> None:
    first = client.get("/?utm_source=x&utm_campaign=first&twclid=tw-first")
    assert first.status_code == 200
    second = client.get("/private-llm-api?utm_source=google&utm_campaign=second&gclid=g-second")
    assert second.status_code == 200

    context = decode_attribution_cookie(
        client.cookies.get(ATTRIBUTION_COOKIE_NAME), client.app.state.settings
    )
    assert context is not None
    assert context.first_touch["utm_source"] == "x"
    assert context.first_touch["utm_campaign"] == "first"
    assert context.first_touch["twclid_fingerprint"]
    assert "twclid" not in context.first_touch
    assert context.last_touch["utm_source"] == "google"
    assert context.last_touch["utm_campaign"] == "second"
    assert context.last_touch["gclid_fingerprint"]
    assert "gclid" not in context.last_touch
    assert context.last_touch["landing_path"] == "/private-llm-api"


def test_paid_experiment_preserves_exact_landing_path(client: TestClient) -> None:
    response = client.get(
        "/openrouter-alternative/quickstart"
        "?utm_source=google&utm_medium=paid_search"
        "&utm_campaign=openrouter_landing_test&utm_content=or_quickstart_v1"
        "&gclid=experiment-click-123"
    )

    assert response.status_code == 200
    context = decode_attribution_cookie(
        client.cookies.get(ATTRIBUTION_COOKIE_NAME), client.app.state.settings
    )
    assert context is not None
    assert context.last_touch["landing_path"] == "/openrouter-alternative/quickstart"
    assert context.last_touch["utm_content"] == "or_quickstart_v1"


def test_misconfigured_axiom_campaign_redirects_to_tracked_article(
    client: TestClient,
) -> None:
    query = (
        "utm_source=x&utm_medium=paid_social"
        "&utm_campaign=axios_viral_landing_20260830"
        "&utm_content=axios_blog_ad_v1&twclid=axios-click-123"
    )

    redirect = client.get(
        f"/bedrock-group-buy?{query}", headers={"host": "unexpected.example"}, follow_redirects=False
    )

    assert redirect.status_code == 307
    assert redirect.headers["location"] == (
        f"https://trustedrouter.com/blog/axios-tried-trustedrouter?{query}"
    )

    final = client.get(redirect.headers["location"])
    assert final.status_code == 200
    context = decode_attribution_cookie(
        client.cookies.get(ATTRIBUTION_COOKIE_NAME, domain="trustedrouter.com"), client.app.state.settings
    )
    assert context is not None
    assert context.last_touch["utm_campaign"] == "axios_viral_landing_20260830"
    assert context.last_touch["landing_path"] == "/blog/axios-tried-trustedrouter"


def test_multiarm_landing_redirect_attributes_the_selected_page(
    client: TestClient,
) -> None:
    query = (
        "utm_source=google&utm_medium=paid_search&"
        "utm_campaign=openrouter_lp_multi_20260822&"
        "utm_content=openrouter_exact_control&gclid=multiarm-click-123"
    )
    assigned = client.get(
        f"/openrouter-alternative/experiment?{query}",
        follow_redirects=False,
    )
    assert assigned.status_code == 307

    landing = client.get(assigned.headers["location"])
    assert landing.status_code == 200
    context = decode_attribution_cookie(
        client.cookies.get(ATTRIBUTION_COOKIE_NAME), client.app.state.settings
    )
    assert context is not None
    assert context.last_touch["landing_path"] == assigned.headers["location"].split("?", 1)[0]
    assert context.last_touch["utm_campaign"] == "openrouter_lp_multi_20260822"
    assert context.last_touch["utm_content"] == "openrouter_exact_control"
    assert context.last_touch["gclid_fingerprint"]
    assert "gclid" not in context.last_touch


@pytest.mark.parametrize("header", ["sec-gpc", "dnt"])
def test_privacy_signals_suppress_attribution_cookie(client: TestClient, header: str) -> None:
    response = client.get(
        "/?utm_source=google&gclid=do-not-store",
        headers={header: "1"},
    )
    assert response.status_code == 200
    assert ATTRIBUTION_COOKIE_NAME not in response.headers.get("set-cookie", "")


def test_crawlers_do_not_receive_attribution_cookie(client: TestClient) -> None:
    response = client.get(
        "/?utm_source=google&gclid=bot-click",
        headers={"user-agent": "Googlebot/2.1"},
    )
    assert response.status_code == 200
    assert ATTRIBUTION_COOKIE_NAME not in response.headers.get("set-cookie", "")


def test_status_host_does_not_receive_attribution_cookie(client: TestClient) -> None:
    response = client.get(
        "/",
        headers={"host": "status.trustedrouter.com"},
    )

    assert response.status_code == 200
    assert ATTRIBUTION_COOKIE_NAME not in response.headers.get("set-cookie", "")


@pytest.mark.parametrize(
    "path",
    [
        "/leaderboard",
        "/leaderboard/video",
        "/leaderboard/video.json",
        "/status",
        "/status.json",
        "/status/history?window=24h&format=json",
    ],
)
def test_public_analytics_pages_are_cookie_free_for_shared_edge_cache(
    client: TestClient,
    path: str,
) -> None:
    response = client.get(path, headers={"host": "trustedrouter.com"})

    assert response.status_code == 200
    assert ATTRIBUTION_COOKIE_NAME not in response.headers.get("set-cookie", "")
    assert "public" in response.headers.get("cache-control", "")


@pytest.mark.parametrize(
    ("header", "value"),
    [
        ("purpose", "prefetch"),
        ("sec-purpose", "prefetch;prerender"),
        ("x-purpose", "preview"),
    ],
)
def test_prefetches_do_not_receive_attribution_cookie(
    client: TestClient,
    header: str,
    value: str,
) -> None:
    response = client.get(
        "/?utm_source=x&twclid=preview-click",
        headers={header: value, "user-agent": "Mozilla/5.0 Chrome/146.0"},
    )
    assert response.status_code == 200
    assert ATTRIBUTION_COOKIE_NAME not in response.headers.get("set-cookie", "")


def test_invalid_click_id_is_not_persisted(client: TestClient) -> None:
    response = client.get("/?utm_source=google&gclid=bad%20click%0Avalue")
    assert response.status_code == 200
    context = decode_attribution_cookie(
        client.cookies.get(ATTRIBUTION_COOKIE_NAME), client.app.state.settings
    )
    assert context is not None
    assert "gclid" not in context.last_touch
    assert "gclid_fingerprint" not in context.last_touch


@pytest.mark.parametrize("click_field", ["gbraid", "wbraid"])
def test_google_browser_click_ids_are_fingerprinted_and_encrypted(
    client: TestClient,
    click_field: str,
) -> None:
    click_id = f"{click_field}-private-123"
    landing = client.get(f"/?utm_source=google&utm_medium=paid_search&{click_field}={click_id}")
    assert landing.status_code == 200
    context = decode_attribution_cookie(
        client.cookies.get(ATTRIBUTION_COOKIE_NAME), client.app.state.settings
    )
    assert context is not None
    assert click_field not in context.last_touch
    fingerprint = context.last_touch[f"{click_field}_fingerprint"]
    assert len(fingerprint) == 64
    assert click_id not in client.cookies.get(ATTRIBUTION_COOKIE_NAME)

    payload = _signup(client, f"{click_field}@example.com")
    record = STORE.get_acquisition_attribution(str(payload["workspace_id"]))
    assert record is not None
    assert click_field not in record.last_touch
    assert record.last_touch[f"{click_field}_fingerprint"] == fingerprint
    assert record.google_click_id_kind == click_field
    assert record.encrypted_google_click_id is not None
    assert (
        decrypt_google_ads_click_id(
            record.encrypted_google_click_id,
            client.app.state.settings,
            attribution_id=record.anonymous_id,
        )
        == click_id
    )


def test_signup_persists_attribution_and_emits_no_raw_click_id(
    client: TestClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    raw_click_id = "gclid-secret-987"
    _campaign_landing(client, click_id=raw_click_id)
    caplog.set_level(logging.INFO, logger="trusted_router.acquisition")
    payload = _signup(client)

    workspace_id = str(payload["workspace_id"])
    record = STORE.get_acquisition_attribution(workspace_id)
    assert record is not None
    assert "gclid" not in record.first_touch
    assert len(record.first_touch["gclid_fingerprint"]) == 64
    assert record.last_touch["utm_campaign"] == "router_launch"
    assert record.signup_provider == "email"
    assert record.starter_credit_microdollars == 30_000
    assert record.google_click_id_kind == "gclid"
    assert record.encrypted_google_click_id is not None
    assert set(record.milestones) == {"signup_completed", "api_key_created"}
    assert "acquisition.signup_completed" in caplog.text
    assert "acquisition.api_key_created" in caplog.text
    signup_log = next(
        item for item in caplog.records if item.getMessage() == "acquisition.signup_completed"
    )
    assert signup_log.google_ads_click_persisted is True
    assert raw_click_id not in caplog.text
    assert str(payload["key"]) not in caplog.text


def test_google_click_encryption_failure_is_visible_and_does_not_block_signup(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    raw_click_id = "gclid-encryption-failure-123"
    _campaign_landing(client, click_id=raw_click_id)

    def fail_encrypt(*_args: object, **_kwargs: object) -> str:
        raise RuntimeError("kms permission denied")

    monkeypatch.setattr(acquisition_module, "encrypt_google_ads_click_id", fail_encrypt)
    caplog.set_level(logging.INFO, logger="trusted_router.acquisition")

    payload = _signup(client, "click-encryption-failure@example.com")

    record = STORE.get_acquisition_attribution(str(payload["workspace_id"]))
    assert record is not None
    assert record.google_click_id_kind is None
    assert record.encrypted_google_click_id is None
    failure_log = next(
        item
        for item in caplog.records
        if item.getMessage() == "acquisition.google_click_encrypt_failed"
    )
    assert failure_log.event == "acquisition.google_click_encrypt_failed"
    assert failure_log.error == "RuntimeError"
    signup_log = next(
        item for item in caplog.records if item.getMessage() == "acquisition.signup_completed"
    )
    assert signup_log.has_gclid is True
    assert signup_log.google_ads_click_persisted is False
    assert raw_click_id not in caplog.text
    assert "kms permission denied" not in caplog.text


def test_attribution_failure_never_blocks_signup(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _campaign_landing(client)

    def fail_write(_record: object) -> bool:
        raise RuntimeError("spanner unavailable")

    monkeypatch.setattr(STORE.target, "create_acquisition_attribution", fail_write)
    caplog.set_level(logging.WARNING, logger="trusted_router.acquisition")
    payload = _signup(client, "analytics-failure@example.com")
    assert payload["workspace_id"]
    assert "acquisition.signup_write_failed" in caplog.text
    assert "spanner unavailable" not in caplog.text


def test_signin_open_event_is_campaign_attributed_without_click_id_leak(
    client: TestClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    raw_click_id = "tw-private-123"
    landing = client.get(f"/?utm_source=x&utm_campaign=modal-test&twclid={raw_click_id}")
    assert landing.status_code == 200
    caplog.set_level(logging.INFO, logger="trusted_router.acquisition")
    response = client.post("/analytics/events", json={"event": "sign_in_opened"})
    assert response.status_code == 204
    assert "acquisition.sign_in_opened" in caplog.text
    assert raw_click_id not in caplog.text


def test_engaged_landing_has_stable_click_fingerprint_without_raw_id(
    client: TestClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    raw_click_id = "tw-private-engaged-123"
    caplog.set_level(logging.INFO, logger="trusted_router.acquisition")

    assert client.get(f"/?utm_source=x&twclid={raw_click_id}").status_code == 200
    first = client.post("/analytics/events", json={"event": "landing_engaged"})
    assert first.status_code == 204
    first_record = next(
        item for item in caplog.records if item.getMessage() == "acquisition.landing_engaged"
    )

    caplog.clear()
    client.cookies.clear()
    assert client.get(f"/?utm_source=x&twclid={raw_click_id}").status_code == 200
    second = client.post("/analytics/events", json={"event": "landing_engaged"})
    assert second.status_code == 204
    second_record = next(
        item for item in caplog.records if item.getMessage() == "acquisition.landing_engaged"
    )

    assert first_record.twclid_fingerprint == second_record.twclid_fingerprint
    assert first_record.anonymous_fingerprint != second_record.anonymous_fingerprint
    assert raw_click_id not in caplog.text


def test_unknown_browser_funnel_event_is_rejected(client: TestClient) -> None:
    response = client.post("/analytics/events", json={"event": "prompt_submitted"})
    assert response.status_code == 400


@pytest.mark.parametrize("event", ["signin_mode_switched", "signup_mode_switched"])
def test_popup_mode_switch_events_are_accepted_without_payload(
    client: TestClient,
    event: str,
) -> None:
    _campaign_landing(client)
    response = client.post("/analytics/events", json={"event": event})
    assert response.status_code == 204


def test_successful_usage_milestones_are_once_only(
    client: TestClient,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _campaign_landing(client)
    payload = _signup(client)
    workspace_id = str(payload["workspace_id"])
    caplog.clear()
    caplog.set_level(logging.INFO, logger="trusted_router.acquisition")
    record = STORE.get_acquisition_attribution(workspace_id)
    assert record is not None
    record.signup_at = "2026-12-01T00:00:00Z"

    def calls(at: str) -> AcquisitionAttribution | None:
        return record_successful_api_call(workspace_id, model="test/model", provider="test-provider", occurred_at=at)

    record = calls("2026-12-01T00:00:01Z")
    assert record is not None and "first_successful_api_call" in record.milestones
    assert "retained_api_usage_7d" not in record.milestones
    for _ in range(2):
        calls("2026-12-09T00:00:00Z")

    record = STORE.get_acquisition_attribution(workspace_id)
    assert record is not None
    assert "first_successful_api_call" in record.milestones
    assert "retained_api_usage_7d" in record.milestones
    messages = [item.getMessage() for item in caplog.records]
    assert messages.count("acquisition.first_successful_api_call") == 1
    assert messages.count("acquisition.retained_api_usage_7d") == 1

    # Nothing is left to claim, so the store is asked for no transaction.
    monkeypatch.setattr(STORE.target, "claim_acquisition_milestones", MagicMock(side_effect=AssertionError("claimed")))
    assert calls("2026-12-09T00:00:01Z") == record


def test_free_credit_exhaustion_uses_typed_usage_and_is_once_only(
    client: TestClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _campaign_landing(client)
    payload = _signup(client, "starter-exhausted@example.com")
    workspace_id = str(payload["workspace_id"])
    starter_credit = int(payload["trial_credit_microdollars"])
    caplog.set_level(logging.INFO, logger="trusted_router.acquisition")

    STORE.credit_money[workspace_id].total_usage_microdollars = starter_credit - 1
    assert record_free_credit_exhausted_safely(workspace_id) is False

    STORE.credit_money[workspace_id].total_usage_microdollars = starter_credit
    assert record_free_credit_exhausted_safely(workspace_id) is True
    assert record_free_credit_exhausted_safely(workspace_id) is False

    record = STORE.get_acquisition_attribution(workspace_id)
    assert record is not None
    assert "free_credit_exhausted" in record.milestones
    messages = [item.getMessage() for item in caplog.records]
    assert messages.count("acquisition.free_credit_exhausted") == 1
    assert str(payload["key"]) not in caplog.text


def test_checkout_and_saved_payment_method_milestones_are_once_only(
    client: TestClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _campaign_landing(client)
    payload = _signup(client, "checkout-funnel@example.com")
    workspace_id = str(payload["workspace_id"])
    headers = {"authorization": f"Bearer {payload['key']}"}
    caplog.set_level(logging.INFO, logger="trusted_router.acquisition")

    for _ in range(2):
        checkout = client.post(
            "/v1/billing/checkout",
            headers=headers,
            json={"amount": 20},
        )
        assert checkout.status_code == 201, checkout.text
    for _ in range(2):
        setup = client.post(
            "/v1/billing/payment-methods/setup",
            headers=headers,
        )
        assert setup.status_code == 201, setup.text

    record = STORE.get_acquisition_attribution(workspace_id)
    assert record is not None
    assert "checkout_started" in record.milestones
    assert "payment_method_saved" in record.milestones
    messages = [item.getMessage() for item in caplog.records]
    assert messages.count("acquisition.checkout_started") == 1
    assert messages.count("acquisition.payment_method_saved") == 1
    assert str(payload["key"]) not in caplog.text


def test_stripe_webhook_records_saved_payment_method_for_attributed_signup(
    client: TestClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _campaign_landing(client)
    payload = _signup(client, "saved-card-webhook@example.com")
    workspace_id = str(payload["workspace_id"])
    event = {
        "id": "evt_attributed_setup",
        "type": "setup_intent.succeeded",
        "data": {
            "object": {
                "customer": "cus_attributed",
                "payment_method": "pm_attributed",
                "metadata": {"workspace_id": workspace_id},
            }
        },
    }
    caplog.set_level(logging.INFO, logger="trusted_router.acquisition")

    first = client.post("/v1/internal/stripe/webhook", json=event)
    second = client.post("/v1/internal/stripe/webhook", json=event)

    assert first.status_code == 200
    assert second.status_code == 200
    record = STORE.get_acquisition_attribution(workspace_id)
    assert record is not None
    assert "payment_method_saved" in record.milestones
    messages = [item.getMessage() for item in caplog.records]
    assert messages.count("acquisition.payment_method_saved") == 1


def test_stripe_purchase_attribution_follows_ledger_idempotency(
    client: TestClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _campaign_landing(client)
    payload = _signup(client)
    workspace_id = str(payload["workspace_id"])
    event = {
        "id": "evt_attributed_purchase",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "amount_total": 2500,
                "currency": "usd",
                "payment_intent": "pi_attributed_purchase",
                "payment_status": "paid",
                "metadata": {"workspace_id": workspace_id},
            }
        },
    }
    caplog.set_level(logging.INFO, logger="trusted_router.acquisition")
    first = client.post("/v1/internal/stripe/webhook", json=event)
    second = client.post("/v1/internal/stripe/webhook", json=event)

    assert first.json()["data"]["credited"] is True
    assert second.json()["data"]["credited"] is False
    record = STORE.get_acquisition_attribution(workspace_id)
    assert record is not None
    assert record.purchase_count == 1
    assert record.purchase_microdollars == 25_000_000
    messages = [item.getMessage() for item in caplog.records]
    assert messages.count("acquisition.credit_purchase_completed") == 1


def test_console_landing_from_an_exchange_link_keeps_the_exchange_touch(client: TestClient) -> None:
    visitor = "11111111-1111-4111-8111-111111111111"
    response = client.get(
        "/console/api-keys?utm_source=nytokenexchange.com&utm_medium=referral"
        f"&exchange_market=new-york&tx_vid={visitor}",
        follow_redirects=False,
    )
    name = acquisition_module.ATTRIBUTION_COOKIE_NAME
    cookie = response.cookies.get(name) or client.cookies.get(name)
    assert cookie, "a tagged console landing sets the attribution cookie"
    context = decode_attribution_cookie(cookie, client.app.state.settings)
    assert context is not None
    assert context.first_touch["utm_source"] == "nytokenexchange.com"
    assert context.first_touch["exchange_market"] == "new-york"
    assert context.first_touch["exchange_visitor_fingerprint"] == acquisition_module.exchange_visitor_fingerprint(visitor)
    assert visitor not in cookie


def _open_keys_page(client: TestClient, headers: dict[str, str] | None = None, path: str = "/console/api-keys"):
    response = client.get(path, headers=headers or {}, follow_redirects=False)
    assert response.status_code == 302
    return decode_attribution_cookie(response.cookies.get(ATTRIBUTION_COOKIE_NAME), client.app.state.settings)


def test_a_key_link_in_an_app_is_the_landing_through_sign_up(
    client: TestClient, caplog: pytest.LogCaptureFixture,
) -> None:
    arrival = _open_keys_page(client)
    assert arrival is not None
    assert arrival.first_touch["landing_path"] == "/console/api-keys"
    assert (arrival.first_touch["utm_source"], arrival.first_touch["utm_medium"]) == ("direct", "none")

    # The redirect target must not replace it.
    assert client.get("/?reason=signin").status_code == 200
    stored = decode_attribution_cookie(client.cookies.get(ATTRIBUTION_COOKIE_NAME), client.app.state.settings)
    assert stored == arrival

    caplog.set_level(logging.INFO, logger="trusted_router.acquisition")
    payload = _signup(client)
    record = STORE.get_acquisition_attribution(str(payload["workspace_id"]))
    assert record is not None
    assert record.first_touch["landing_path"] == "/console/api-keys"
    completed = [item for item in caplog.records if item.getMessage() == "acquisition.signup_completed"]
    assert [item.landing_path for item in completed] == ["/console/api-keys"]


def test_keys_page_arrivals_stay_in_the_onboarding_experiment(client: TestClient) -> None:
    arrival = _open_keys_page(client)
    assert arrival is not None
    assert arrival.first_touch["experiment_id"] == acquisition_module.ONBOARDING_EXPERIMENT_ID
    assert arrival.first_touch["experiment_cell_id"] == acquisition_module.assigned_onboarding_cell(
        arrival.anonymous_id
    )


@pytest.mark.parametrize(("path", "joins"), [
    ("/", True), ("/?tr_exp=", False), ("/?tr_cell=", False),
    # The console's redirect drops the query, so the home page would have enrolled these.
    ("/console", True), ("/console/api-keys?tr_exp=", True), ("/console/api-keys?tr_cell=", True),
])
def test_which_first_visits_join_the_onboarding_experiment(client: TestClient, path: str, joins: bool) -> None:
    response = client.get(path, follow_redirects=False)
    context = decode_attribution_cookie(response.cookies.get(ATTRIBUTION_COOKIE_NAME), client.app.state.settings)
    assert context is not None
    assert ("experiment_id" in context.first_touch) is joins


def test_keys_page_arrival_records_the_site_that_linked_to_it(client: TestClient) -> None:
    arrival = _open_keys_page(client, {"referer": "https://github.com/example/app"})
    assert arrival is not None
    assert arrival.first_touch["landing_path"] == "/console/api-keys"
    assert arrival.first_touch["utm_source"] == arrival.first_touch["referer_host"] == "github.com"


def test_an_ai_answer_linking_to_the_keys_page_survives_the_redirect(
    client: TestClient, caplog: pytest.LogCaptureFixture,
) -> None:
    # Browsers send the original referrer again when they follow a redirect.
    chatgpt = {"referer": "https://chatgpt.com/"}
    arrival = _open_keys_page(client, chatgpt)
    assert arrival is not None
    assert client.get("/?reason=signin", headers=chatgpt).status_code == 200
    caplog.set_level(logging.INFO, logger="trusted_router.acquisition")
    payload = _signup(client)
    record = STORE.get_acquisition_attribution(str(payload["workspace_id"]))
    assert record is not None
    assert record.first_touch == record.last_touch == arrival.first_touch
    [completed] = [item for item in caplog.records if item.getMessage() == "acquisition.signup_completed"]
    assert (completed.landing_path, completed.utm_source) == ("/console/api-keys", "chatgpt.com")


def test_an_ai_answer_linking_to_console_keeps_console_through_both_redirects(client: TestClient) -> None:
    chatgpt = {"referer": "https://chatgpt.com/"}
    arrival = _open_keys_page(client, chatgpt, "/console")
    assert arrival is not None
    assert arrival.last_touch["landing_path"] == "/console"
    assert _open_keys_page(client, chatgpt) is None, "the redirect sets no new cookie"
    assert client.get("/?reason=signin", headers=chatgpt).status_code == 200
    stored = decode_attribution_cookie(client.cookies.get(ATTRIBUTION_COOKIE_NAME), client.app.state.settings)
    assert stored == arrival


@pytest.mark.parametrize(("earlier_referrer", "age"), [
    ({}, dt.timedelta(0)),
    ({"referer_host": "chatgpt.com"}, dt.timedelta(hours=1)),
])
@pytest.mark.parametrize(("landing", "path"), [
    ("/console/api-keys", "/?reason=signin"),
    ("/console", "/console/api-keys"),
])
def test_a_later_ai_visit_is_not_mistaken_for_the_redirect(
    client: TestClient, landing: str, path: str, earlier_referrer: dict[str, str], age: dt.timedelta,
) -> None:
    captured = (dt.datetime.now(dt.UTC) - age).isoformat()
    touch = {"utm_source": "direct", "utm_medium": "none", "landing_path": landing,
             "captured_at": captured, **earlier_referrer}
    earlier = AttributionContext("a" * 32, touch, touch, captured)
    client.cookies.set(ATTRIBUTION_COOKIE_NAME, encode_attribution_cookie(earlier, client.app.state.settings))
    response = client.get(path, headers={"referer": "https://chatgpt.com/"}, follow_redirects=False)
    context = decode_attribution_cookie(response.cookies.get(ATTRIBUTION_COOKIE_NAME), client.app.state.settings)
    assert context is not None
    assert context.first_touch == touch
    assert context.last_touch["utm_source"] == "chatgpt.com"
    assert context.last_touch["landing_path"] == path.split("?")[0]


def test_a_later_ai_visit_to_the_home_page_is_still_a_new_touch(client: TestClient) -> None:
    _open_keys_page(client)
    assert client.get("/", headers={"referer": "https://chatgpt.com/"}).status_code == 200
    context = decode_attribution_cookie(client.cookies.get(ATTRIBUTION_COOKIE_NAME), client.app.state.settings)
    assert context is not None
    assert context.first_touch["landing_path"] == "/console/api-keys"
    assert (context.last_touch["landing_path"], context.last_touch["utm_source"]) == ("/", "chatgpt.com")


def test_console_root_is_not_counted_as_the_keys_page(client: TestClient) -> None:
    arrival = _open_keys_page(client, path="/console")
    assert arrival is not None
    assert arrival.first_touch["landing_path"] == "/console"
    assert _open_keys_page(client) is None, "following the redirect keeps the first landing"


def test_keys_page_does_not_replace_an_earlier_landing(client: TestClient) -> None:
    _campaign_landing(client)
    before = client.cookies.get(ATTRIBUTION_COOKIE_NAME)
    assert _open_keys_page(client) is None, "no new cookie is set"
    assert client.cookies.get(ATTRIBUTION_COOKIE_NAME) == before


@pytest.mark.parametrize(("path", "headers"), [
    ("/console/api-keys", {"cookie": "tr_session=expired"}),
    ("/console/api-keys", {"referer": "http://testserver/pricing"}),
    ("/console/api-keys", {"sec-gpc": "1"}),
    ("/console/api-keys", {"dnt": "1"}),
    ("/console/api-keys", {"user-agent": "Googlebot/2.1"}),
    ("/console/api-keys", {"sec-purpose": "prefetch"}),
    ("/console", {"cookie": "tr_session=expired"}),
    ("/console/credits", {}),
])
def test_other_untagged_console_visits_are_not_landings(
    client: TestClient, path: str, headers: dict[str, str],
) -> None:
    assert _open_keys_page(client, headers, path) is None


def test_public_pageviews_cover_marketing_but_not_console(
    client: TestClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="trusted_router.middleware")
    assert client.get("/private-llm-api?utm_source=google").status_code == 200
    client.get("/console/api-keys", follow_redirects=False)
    records = [item for item in caplog.records if item.getMessage() == "public.page_view"]
    assert len(records) == 1
    assert records[0].path == "/private-llm-api"
    assert records[0].page_kind == "marketing"
    assert records[0].automated_request is False
    assert records[0].measurement_tier == "server_request"


def test_prefetch_pageview_is_classified_and_has_no_attribution(
    client: TestClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    raw_click_id = "tw-prefetch-do-not-attribute"
    caplog.set_level(logging.INFO, logger="trusted_router.middleware")
    response = client.get(
        f"/?utm_source=x&twclid={raw_click_id}",
        headers={
            "purpose": "prefetch",
            "user-agent": "Mozilla/5.0 Chrome/146.0",
        },
    )
    assert response.status_code == 200
    record = next(item for item in caplog.records if item.getMessage() == "public.page_view")
    assert record.automated_request is True
    assert not hasattr(record, "anonymous_fingerprint")
    assert not hasattr(record, "twclid_fingerprint")
    assert raw_click_id not in caplog.text


def test_record_signup_helper_uses_direct_fallback_without_cookie(
    client: TestClient,
) -> None:
    response = client.post(
        "/v1/signup",
        json={"email": "direct-route@example.com", "name": "Direct"},
    )
    assert response.status_code == 201
    workspace_id = response.json()["data"]["workspace_id"]
    record = STORE.get_acquisition_attribution(workspace_id)
    assert record is not None
    assert record.first_touch["utm_source"] == "direct"
    assert record.first_touch["landing_path"] == "/v1/signup"


def test_google_ads_export_routes_do_not_exist(client: TestClient) -> None:
    export = client.get("/v1/internal/marketing/google-ads-conversions.csv")
    backfill = client.post("/v1/internal/marketing/google-ads-conversions/backfill")

    assert export.status_code == 404
    assert backfill.status_code == 404


def test_google_reporting_is_server_side_and_disabled_by_default() -> None:
    settings = Settings()

    assert not hasattr(settings, "google_ads_conversion_feed_password")
    assert settings.google_data_manager_enabled is False
    assert settings.google_data_manager_kms_key_name is None


def test_spanner_attribution_adapter_is_atomic_and_persistent() -> None:
    store, _ = make_fake_store()
    now = dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    touch = {
        "utm_source": "google",
        "utm_medium": "paid_search",
        "utm_campaign": "launch",
        "gclid_fingerprint": "d" * 64,
        "landing_path": "/private-llm-api",
        "captured_at": now,
    }
    original = AcquisitionAttribution(
        workspace_id="ws-attribution",
        anonymous_id="c" * 32,
        first_touch=touch,
        last_touch=touch,
        signup_provider="google",
        starter_credit_microdollars=300_000,
        signup_at=now,
    )

    assert store.create_acquisition_attribution(original) is True
    assert store.create_acquisition_attribution(original) is False
    stored = store.get_acquisition_attribution(original.workspace_id)
    assert stored is not None
    assert stored.first_touch["gclid_fingerprint"] == "d" * 64
    assert "gclid" not in stored.first_touch
    assert stored.starter_credit_microdollars == 300_000

    stored, claimed = store.claim_acquisition_milestones(
        original.workspace_id,
        ["first_successful_api_call", "first_successful_api_call"],
        occurred_at=now,
    )
    assert stored is not None
    assert claimed == ["first_successful_api_call"]
    _, replay_claimed = store.claim_acquisition_milestones(
        original.workspace_id,
        ["first_successful_api_call"],
        occurred_at=now,
    )
    assert replay_claimed == []

    purchased = store.record_acquisition_purchase(
        original.workspace_id,
        amount_microdollars=12_345_678,
        occurred_at=now,
    )
    assert purchased is not None
    assert purchased.purchase_count == 1
    assert purchased.purchase_microdollars == 12_345_678


def test_email_signup_gives_hotmail_no_starter_credit(client: TestClient) -> None:
    hotmail = client.post("/v1/signup", json={"email": "farm123@hotmail.com", "name": "H"})
    other = client.post("/v1/signup", json={"email": "real@example.com", "name": "R"})
    assert hotmail.status_code == other.status_code == 201
    assert hotmail.json()["data"]["trial_credit_microdollars"] == 0
    assert other.json()["data"]["trial_credit_microdollars"] > 0
