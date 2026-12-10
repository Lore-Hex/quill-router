"""OpenRouter catalog IDs matched to the same published model, not close spellings."""
import pytest
from fastapi.testclient import TestClient

from tests.fixture_routes import serve_on_fixture_route
from trusted_router.catalog import MODELS, model_to_openrouter_shape
from trusted_router.config import Settings
from trusted_router.routing import canonical_model_id, normalize_routing_inputs
from trusted_router.schemas import GatewayAuthorizeRequest

PAIRS = [
    ("deepseek/deepseek-chat", "deepseek/deepseek-v3"),
    ("deepseek/deepseek-chat-v3-0324", "deepseek/deepseek-v3-0324"),
    ("deepseek/deepseek-chat-v3.1", "deepseek/deepseek-v3.1"),
    ("amazon/ergo-1.0", "amazon/ergo"),
    ("meta-llama/llama-4-scout", "meta-llama/llama-4-scout-17b-16e-instruct"),
    ("meta/muse-glimmer-30b", "meta-models/muse-glimmer-30b"),
    ("mistralai/mistral-large-4-0", "mistralai/mistral-large-4"),
    ("mistralai/mistral-medium-3-5", "mistralai/mistral-medium-3.5-128b"),
    ("mistralai/mistral-nemo", "mistralai/mistral-nemo-instruct-2407"),
    ("mistralai/mistral-small-3.2-24b-instruct", "mistralai/mistral-small-3.2-24b-instruct-2506"),
    ("nousresearch/hermes-4-405b", "NousResearch/Hermes-4-405B"),
    ("qwen/qwen-2.5-72b-instruct", "qwen/qwen2.5-72b-instruct"),
    ("qwen/qwen-2.5-coder-32b-instruct", "qwen/qwen2.5-coder-32b-instruct"),
    ("qwen/qwen3-235b-a22b-2507", "qwen/qwen3-235b-a22b-instruct-2507"),
    ("qwen/qwen3-coder", "qwen/qwen3-coder-480b-a35b-instruct"),
]


@pytest.mark.parametrize(("alias", "target"), PAIRS)
def test_openrouter_slug_is_a_request_alias_not_a_new_route(
    alias: str, target: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A fixture route keeps the target published under any lifecycle clock: a
    # scheduled retirement can remove its last real host (Hermes 4 405B is only
    # on Nebius, which retires it on 2026-12-21), and the alias is what's tested.
    # Normalization only builds preferences; it does not pick an eligible host,
    # so the fixture host need not satisfy the confidential floor below.
    serve_on_fixture_route(monkeypatch, target, "phala", author="phala")
    assert canonical_model_id(alias) == target
    assert alias not in MODELS
    assert alias in model_to_openrouter_shape(MODELS[target])["trustedrouter"]["aliases"]
    req = GatewayAuthorizeRequest(api_key_hash="hash", model=alias, models=[alias])
    assert req.model == target and req.models == [target]
    prefs = {"only": ["phala"], "allow_fallbacks": False, "usage": "credits", "min_privacy": "confidential"}
    for variant in ("", ":floor", ":nitro"):
        assert normalize_routing_inputs({"model": alias + variant, "provider": prefs}, Settings()) == (
            normalize_routing_inputs({"model": target + variant, "provider": prefs}, Settings())
        )
    for variant in (":tee", ":free", ":batch"):
        assert canonical_model_id(alias + variant) == alias + variant


def test_openrouter_slug_lists_the_canonical_endpoints(client: TestClient) -> None:
    alias, target = "qwen/qwen3-coder", "qwen/qwen3-coder-480b-a35b-instruct"
    rows = client.get(f"/v1/models/{target}/endpoints").json()["data"]
    assert rows and all(row["endpoint_id"].startswith(target + "@") for row in rows)
    assert client.get(f"/v1/models/{alias}/endpoints").json()["data"] == rows
    page = client.get(f"/models/{alias}", follow_redirects=False)
    assert page.status_code == 301 and page.headers["location"] == f"/models/{target}"


@pytest.mark.parametrize("model", ["openrouter/auto", "~openai/gpt-sol-latest", "qwen/qwen3-coder-unknown"])
def test_no_fuzzy_or_policy_substitution(model: str) -> None:
    assert canonical_model_id(model) == model
