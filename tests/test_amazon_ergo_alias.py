from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from scripts.pricing.model_ids import canonicalize_native_model_id
from tests.provider_holds import committed_route_taken_down
from trusted_router.catalog import MODELS, endpoint_for_id
from trusted_router.routes.internal.gateway import (
    _endpoint_for_id_compat,
    _model_for_authorized_endpoint,
)
from trusted_router.routing import canonical_model_id
from trusted_router.stage_d import (
    endpoint_cost_microdollars_from_document,
    endpoint_pricing_document,
)

MODEL = "amazon/ergo"
ALIAS = "amazon-fmr/ergo"


def test_stock_ergo_has_one_public_page_and_keeps_the_api_alias(client: TestClient) -> None:
    assert canonicalize_native_model_id("Amazon-FMR/Ergo") == MODEL
    assert canonical_model_id(ALIAS + ":nitro") == MODEL
    assert ALIAS not in MODELS
    assert MODELS[MODEL].name == "Amazon Ergo"
    assert canonical_model_id("lyber/ergo-abliterated") == "lyber/ergo-abliterated"
    page = client.get("/models/" + ALIAS, follow_redirects=False)
    assert page.status_code == 301 and page.headers["location"] == "/models/" + MODEL
    rows = client.get("/v1/models/" + MODEL + "/endpoints").json()["data"]
    assert rows == client.get("/v1/models/" + ALIAS + "/endpoints").json()["data"]
    providers = {row["provider"]: row for row in rows}
    expected = {"chutes": "Amazon-FMR/Ergo-TEE", "io-net": "Amazon-FMR/Ergo", "maple": "ergo"}
    for provider, upstream in expected.items():
        # A route the refresh holds on its own (tests/provider_holds.py) is out
        # of the catalog until the refresh lifts it.
        if committed_route_taken_down(f"{MODEL}@{provider}/prepaid"):
            assert provider not in providers
            continue
        assert providers[provider]["upstream_id"] == upstream
    if "maple" in providers:
        assert providers["maple"]["supported_parameters"] == ["tools", "tool_choice", "max_tokens"]
    assert all(row["endpoint_id"].startswith(MODEL + "@") for row in rows)


@pytest.mark.parametrize("suffix", ["io-net/prepaid", "chutes/prepaid", "chutes/byok"])
def test_existing_ergo_hold_keeps_its_identity_and_frozen_quote(suffix: str) -> None:
    new = endpoint_for_id(f"{MODEL}@{suffix}")
    if committed_route_taken_down(f"{MODEL}@{suffix}"):
        # The refresh holds the route on its own (tests/provider_holds.py).
        assert new is None
        return
    assert new is not None
    old_id = f"{ALIAS}@{suffix}"
    assert endpoint_for_id(old_id) is None
    original = replace(new, id=old_id, model_id=ALIAS)
    frozen = endpoint_pricing_document([original])
    resolved = _endpoint_for_id_compat(old_id)
    assert resolved == original
    model = _model_for_authorized_endpoint(resolved)
    assert model is not None and model.id == ALIAS
    cost = endpoint_cost_microdollars_from_document
    assert cost(frozen, resolved.id, 100_000, 5_000) == cost(frozen, original.id, 100_000, 5_000)
    with pytest.raises(ValueError, match="absent"):
        cost(frozen, new.id, 100_000, 5_000)
    assert _endpoint_for_id_compat(ALIAS + "@maple/prepaid") is None
