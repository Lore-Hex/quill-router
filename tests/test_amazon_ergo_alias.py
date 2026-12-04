from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from scripts.pricing.model_ids import canonicalize_native_model_id
from tests.pinned_manifests import serve_committed_route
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


def test_stock_ergo_has_one_public_page_and_keeps_the_api_alias(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    # The alias and the routes it lists, whether or not the hourly refresh
    # holds a committed route this hour because its host refuses it.
    for host in ("chutes", "io-net", "maple"):
        serve_committed_route(monkeypatch, tmp_path / host, f"{MODEL}@{host}/prepaid")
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
    assert providers["chutes"]["upstream_id"] == "Amazon-FMR/Ergo-TEE"
    assert providers["io-net"]["upstream_id"] == "Amazon-FMR/Ergo"
    assert providers["maple"]["upstream_id"] == "ergo"
    assert providers["maple"]["supported_parameters"] == ["tools", "tool_choice", "max_tokens"]
    assert all(row["endpoint_id"].startswith(MODEL + "@") for row in rows)


@pytest.mark.parametrize("suffix", ["io-net/prepaid", "chutes/prepaid", "chutes/byok"])
def test_existing_ergo_hold_keeps_its_identity_and_frozen_quote(
    suffix: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    # A settlement rule for the committed route, whether or not the hourly
    # refresh holds it this hour (tests/pinned_manifests.serve_committed_route).
    serve_committed_route(monkeypatch, tmp_path, f"{MODEL}@{suffix}")
    new = endpoint_for_id(f"{MODEL}@{suffix}")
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
