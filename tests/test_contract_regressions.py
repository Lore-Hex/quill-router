from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from fastapi.testclient import TestClient

from tests.fakes.production_storage import PRODUCTION_SPANNER_STORAGE
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.openrouter_coverage import ROUTE_COVERAGE
from trusted_router.pricing import customer_fixed_price_microdollars
from trusted_router.storage import STORE
from trusted_router.transcription import TRANSCRIPTION_MODELS
from trusted_router.typed_balance import live_credit_summary

TEST_BYOK_KMS_KEY_NAME = (
    "projects/test/locations/us-central1/keyRings/trusted-router/cryptoKeys/byok-envelope"
)


def test_catalog_prices_use_uniform_markup_and_exact_openrouter_decimal(client: TestClient) -> None:
    """Under uniform pricing (cost+5.5%, $0.01/M floor), prompt_price and
    published_prompt are the same number — no 1¢/M discount theater. The
    `discount_microdollars_per_million_tokens` field is preserved for
    OpenRouter consumer compat but pinned to 0."""
    models = client.get("/v1/models")
    assert models.status_code == 200
    for model in models.json()["data"]:
        pricing = model["pricing"]
        trusted = model["trustedrouter"]

        assert isinstance(trusted["prompt_price_microdollars_per_million_tokens"], int)
        assert isinstance(trusted["completion_price_microdollars_per_million_tokens"], int)
        assert isinstance(trusted["published_prompt_price_microdollars_per_million_tokens"], int)
        assert isinstance(trusted["published_completion_price_microdollars_per_million_tokens"], int)
        assert trusted["discount_microdollars_per_million_tokens"] == 0
        assert (
            trusted["published_prompt_price_microdollars_per_million_tokens"]
            == trusted["prompt_price_microdollars_per_million_tokens"]
        )
        assert (
            trusted["published_completion_price_microdollars_per_million_tokens"]
            == trusted["completion_price_microdollars_per_million_tokens"]
        )
        speech = trusted.get("speech", {})
        if "request_price" in speech:
            assert set(pricing) == {"request"}
            assert Decimal(pricing["request"]) == Decimal(speech["request_price"])
            assert Decimal(pricing["request"]) > 0
            assert trusted["prompt_price_microdollars_per_million_tokens"] == 0
            assert trusted["completion_price_microdollars_per_million_tokens"] == 0
            continue
        if fetch := trusted.get("fetch"):
            assert model["id"] == "deepseek/fetch"
            assert pricing == fetch["pricing"] == {"request": "0.000792"}
            assert fetch["billing_unit"] == "successful_request"
            assert trusted["prompt_price_microdollars_per_million_tokens"] == 0
            assert trusted["completion_price_microdollars_per_million_tokens"] == 0
            assert not trusted["supports_chat"]
            continue
        if transcription := trusted.get("transcription"):
            assert pricing == transcription["pricing"]
            if transcription["billing_unit"] == "tokens":
                assert set(pricing) == {"prompt", "completion"}
                assert Decimal(pricing["prompt"]) == Decimal(_per_token_decimal(trusted["prompt_price_microdollars_per_million_tokens"]))
                assert Decimal(pricing["completion"]) == Decimal(_per_token_decimal(trusted["completion_price_microdollars_per_million_tokens"]))
            else:
                spec = TRANSCRIPTION_MODELS[model["id"]]
                if spec.hour_cost_microdollars:
                    assert transcription["billing_unit"] == "audio_seconds"
                    assert set(pricing) == {"input_audio_hour"}
                    assert Decimal(pricing["input_audio_hour"]) * 1_000_000 == customer_fixed_price_microdollars(spec.hourly_rate(datetime.now(UTC)))
                else:
                    assert set(pricing) == ({"request"} if spec.request_cost_microdollars else {"input_audio_minute"})
            assert all(Decimal(value) > 0 for value in pricing.values())
            continue
        if speech.get("billing_unit") == "input_bytes":
            assert speech["input_encoding"] == "UTF-8"
            assert set(pricing) == {"input_byte"}
            assert Decimal(pricing["input_byte"]) * 1_000_000 == Decimal(
                speech["input_byte_price_per_million"]
            ) > 0
            assert trusted["prompt_price_microdollars_per_million_tokens"] == 0
            assert trusted["completion_price_microdollars_per_million_tokens"] == 0
            continue
        if "input_character_price_per_million" in speech:
            assert "prompt" not in pricing and "completion" not in pricing
            assert Decimal(pricing["input_character"]) * 1_000_000 == Decimal(
                speech["input_character_price_per_million"]
            )
            assert trusted["prompt_price_microdollars_per_million_tokens"] == 0
            assert trusted["completion_price_microdollars_per_million_tokens"] == 0
            continue
        assert pricing["prompt"] == _per_token_decimal(
            trusted["prompt_price_microdollars_per_million_tokens"]
        )
        assert pricing["completion"] == _per_token_decimal(
            trusted["completion_price_microdollars_per_million_tokens"]
        )


def test_key_limits_preserve_single_microdollar_precision(
    client: TestClient,
    user_headers: dict[str, str],
) -> None:
    created = client.post(
        "/v1/keys",
        headers=user_headers,
        json={"name": "one microdollar", "limit": "0.000001"},
    )
    assert created.status_code == 201, created.text
    data = created.json()["data"]
    assert data["limit_microdollars"] == 1
    assert data["limit_remaining_microdollars"] == 1
    assert data["reserved_microdollars"] == 0

    patched = client.patch(
        f"/v1/keys/{data['hash']}",
        headers=user_headers,
        json={"limit": "0.000002"},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["data"]["limit_microdollars"] == 2
    assert patched.json()["data"]["limit_remaining_microdollars"] == 2


def test_gateway_settle_repeat_cannot_charge_or_log_twice(
    client: TestClient,
    user_headers: dict[str, str],
) -> None:
    created = client.post("/v1/keys", headers=user_headers, json={"name": "gateway exact"}).json()
    key_hash = created["data"]["hash"]
    workspace_id = created["data"]["workspace_id"]

    authorize = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key_hash,
            "model": "anthropic/claude-opus-4.7",
            "estimated_input_tokens": 20,
            "max_output_tokens": 5,
        },
    )
    assert authorize.status_code == 200, authorize.text
    authorization_id = authorize.json()["data"]["authorization_id"]

    first = client.post(
        "/v1/internal/gateway/settle",
        json={
            "authorization_id": authorization_id,
            "actual_input_tokens": 20,
            "actual_output_tokens": 2,
            "request_id": "gw-once",
            "elapsed_seconds": 1,
        },
    )
    assert first.status_code == 200, first.text
    usage_after_first = STORE.credit_money[workspace_id].total_usage_microdollars
    generation_count_after_first = len(STORE.generation_store.generations)

    repeat = client.post(
        "/v1/internal/gateway/settle",
        json={
            "authorization_id": authorization_id,
            "actual_input_tokens": 10_000_000,
            "actual_output_tokens": 10_000_000,
            "request_id": "gw-double-charge-attempt",
            "elapsed_seconds": 1,
        },
    )
    assert repeat.status_code == 200, repeat.text
    assert repeat.json()["data"]["already_settled"] is True
    assert repeat.json()["data"]["generation_id"] == first.json()["data"]["generation_id"]
    assert STORE.credit_money[workspace_id].total_usage_microdollars == usage_after_first
    assert len(STORE.generation_store.generations) == generation_count_after_first
    assert all(gen.request_id != "gw-double-charge-attempt" for gen in STORE.generation_store.generations.values())


def test_gateway_refund_repeat_cannot_restore_credit_twice(
    client: TestClient,
    user_headers: dict[str, str],
) -> None:
    created = client.post("/v1/keys", headers=user_headers, json={"name": "gateway refund"}).json()
    key_hash = created["data"]["hash"]
    workspace_id = created["data"]["workspace_id"]
    starting_available = _available_microdollars(workspace_id)

    authorize = client.post(
        "/v1/internal/gateway/authorize",
        json={
            "api_key_hash": key_hash,
            "model": "anthropic/claude-opus-4.7",
            "estimated_input_tokens": 20,
            "max_output_tokens": 5,
        },
    )
    assert authorize.status_code == 200, authorize.text
    assert _available_microdollars(workspace_id) < starting_available
    authorization_id = authorize.json()["data"]["authorization_id"]

    first = client.post("/v1/internal/gateway/refund", json={"authorization_id": authorization_id})
    repeat = client.post("/v1/internal/gateway/refund", json={"authorization_id": authorization_id})

    assert first.status_code == 200, first.text
    assert repeat.status_code == 200, repeat.text
    assert repeat.json()["data"]["already_settled"] is True
    assert "generation_id" not in repeat.json()["data"]
    assert _available_microdollars(workspace_id) == starting_available
    assert STORE.credit_money[workspace_id].reserved_microdollars == 0


def test_production_prompt_routes_are_absent_and_gateway_requires_internal_token() -> None:
    control_client = TestClient(_production_app("control"))
    internal_client = TestClient(_production_app("internal"))

    prompt = control_client.post(
        "/v1/chat/completions",
        json={
            "model": "openai/gpt-5.4-nano",
            "messages": [{"role": "user", "content": "must not hit control plane"}],
        },
    )
    assert prompt.status_code == 404

    no_token = internal_client.post(
        "/v1/internal/gateway/authorize",
        json={"api_key_hash": "key_missing", "model": "openai/gpt-5.4-nano"},
    )
    wrong_token = internal_client.post(
        "/v1/internal/gateway/authorize",
        headers={"x-trustedrouter-internal-token": "wrong"},
        json={"api_key_hash": "key_missing", "model": "openai/gpt-5.4-nano"},
    )
    assert no_token.status_code == 401
    assert wrong_token.status_code == 401
    assert no_token.json()["error"]["type"] == "unauthorized"
    assert wrong_token.json()["error"]["type"] == "unauthorized"


def test_all_stubbed_coverage_routes_have_stable_error_shapes(client: TestClient) -> None:
    for item in ROUTE_COVERAGE:
        if item.kind not in {"stub", "deprecated-stub"}:
            continue
        response = client.request(item.method, f"/v1{_sample_path(item.path)}", json={})
        payload = response.json()
        if item.kind == "deprecated-stub":
            assert response.status_code == 410, item
            assert payload["error"]["type"] == "deprecated", item
        elif item.path.startswith("/private/"):
            assert response.status_code == 404, item
            assert payload["error"]["type"] == "private_models_not_supported", item
        else:
            assert response.status_code == 501, item
            assert payload["error"]["type"] == "endpoint_not_supported", item


def _production_app(surface: str):
    internal_token = "prod" + "-internal-token"
    webhook_secret = "whsec_" + "test"
    stripe_key = "sk_" + "test_secret"
    values = {
        "environment": "production",
        "service_surface": surface,
        "sentry_dsn": "https://example@example.ingest.sentry.io/1",
        **PRODUCTION_SPANNER_STORAGE,
    }
    if surface == "control":
        values.update(
            {
                "attribution_cookie_secret": "attribution-cookie-" + "a" * 32,
                "stripe_webhook_secret": webhook_secret,
                "stripe_secret_key": stripe_key,
                "aws_access_key_id": "test-access-key",
                "aws_secret_access_key": "test-secret-key",
                "ses_from_email": "noreply@example.com",
                "byok_kms_key_name": TEST_BYOK_KMS_KEY_NAME,
            }
        )
    elif surface == "internal":
        values.update(
            {
                "internal_gateway_token": internal_token,
                "operator_token": "prod-operator-token",
                "operator_identities": "ops@example.com",
                "observer_internal_token": "prod-observer-token",
                "settle_outbox_enabled": True,
            }
        )
    return create_app(
        Settings(**values),
        configure_store_arg=False,
        init_observability=False,
    )


def _available_microdollars(workspace_id: str) -> int:
    summary = live_credit_summary(workspace_id)
    assert summary is not None
    return summary["available"]


def _per_token_decimal(microdollars_per_million: int) -> str:
    denominator = 1_000_000 * 1_000_000
    whole = microdollars_per_million // denominator
    fraction = microdollars_per_million % denominator
    if fraction == 0:
        return str(whole)
    return f"{whole}.{fraction:012d}".rstrip("0")


def _sample_path(path: str) -> str:
    return (
        path.replace("{author}", "sample")
        .replace("{slug}", "model")
        .replace("{hash}", "key_missing")
        .replace("{jobId}", "job_sample")
        .replace("{id}", "sample")
    )
