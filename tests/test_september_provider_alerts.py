import contextlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from scripts.pricing.base import ModelPrice
from scripts.pricing.providers import _direct_openai, inceptron
from tests import provider_holds
from tests.provider_holds import assert_still_served
from trusted_router.catalog import MODEL_ENDPOINTS, endpoints_for_model
from trusted_router.catalog_data import ModelEndpoint
from trusted_router.catalog_ingest import _filter_unserved_provider_endpoints
from trusted_router.provider_contracts import provider_model_operator_held
from trusted_router.provider_manifest_policy import provider_manifest_row_price_is_valid

_CONFIRMED_UNAVAILABLE_ROUTES = [
    ("morph", "qwen/qwen3.6-27b"),
    ("morph", "qwen/qwen3.5-397b-a17b"),
    ("morph", "minimax/minimax-m2.7"),
    ("morph", "minimax/minimax-m3"),
    ("nextbit", "gryphe/mythomax-l2-13b"),
    ("inceptron", "minimax/minimax-m2.5"),
    # Inceptron dropped zai-org/GLM-5.2 from /v1/models; every request 4xx'd
    # (Sentry QUILL-ROUTER-E1) while a held price review kept the row routable.
    ("inceptron", "z-ai/glm-5.2"),
    ("phala", "z-ai/glm-5.3"),
    ("phala", "z-ai/glm-5.3-flash"),
]


@pytest.mark.parametrize(("provider", "model"), _CONFIRMED_UNAVAILABLE_ROUTES)
def test_confirmed_unavailable_routes_not_advertised(provider: str, model: str) -> None:
    assert not any(
        endpoint.provider == provider and endpoint.model_id == model
        for endpoint in MODEL_ENDPOINTS.values()
    )
    # The catalog's route filter on fixture routes, whatever the hosts list
    # today: it drops this provider's route and keeps the same model on a
    # provider no removal names.
    routes = [
        ModelEndpoint(
            id=f"{model}@{host}/prepaid", model_id=model, provider=host,
            usage_type="Credits", upstream_id=model,
        )
        for host in (provider, "another-provider")
    ]
    kept = _filter_unserved_provider_endpoints({route.id: route for route in routes})
    assert provider not in {route.provider for route in kept.values()}
    assert "another-provider" in {route.provider for route in kept.values()}, (
        "An unavailable reseller must not retire the model on other providers"
    )


@pytest.mark.provider_health
@pytest.mark.parametrize(("provider", "model"), _CONFIRMED_UNAVAILABLE_ROUTES)
def test_confirmed_unavailable_routes_models_remain_served_elsewhere(
    provider: str, model: str,
) -> None:
    # Live provider state: provider-catalog-health.yml reports it hourly, and
    # the price refresh does not wait on it.
    _assert_served_elsewhere(provider, model)


def _assert_served_elsewhere(provider: str, model: str) -> None:
    """Another provider serves the model, or would but for the refresh's timed
    hold, which ends by itself: that is a warning. A provider that is dropping the
    model (missing_since) or has no price for it does not come back by itself. What
    else ends during a hold, such as a retirement, is told when the hold is over."""
    if any(endpoint.provider != provider for endpoint in endpoints_for_model(model)):
        return
    for path in sorted(provider_holds._PROVIDER_MODELS_DIR.glob("*.json")):
        rows = provider_holds.committed_rows(path.stem, model)
        if path.stem != provider and rows and all(
            not row.get("missing_since")
            and provider_manifest_row_price_is_valid(row | {"routable": True, "routable_reason": None})
            for row in rows
        ):
            with contextlib.suppress(AssertionError):
                assert_still_served(f"{model}@{path.stem}/prepaid", timed_hold_only=True)
                return
    pytest.fail("An unavailable reseller must not retire the model on other providers")


def _held_row(**fields: Any) -> dict[str, Any]:
    return {
        "id": "vendor/model", "model_type": "chat", "routable": False,
        "input_token_price_per_m": 1, "output_token_price_per_m": 1,
        "routable_reason": "provider-route-unserved",
        "unserved_prior_routable": True, "unserved_hold_count": 1,
        "unserved_held_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    } | fields


def _write_rows(folder: Path, monkeypatch: pytest.MonkeyPatch, **providers: list[dict[str, Any]]) -> None:
    for name, rows in providers.items():
        (folder / f"{name}.json").write_text(json.dumps({"provider": name, "models": rows}))
    monkeypatch.setattr(provider_holds, "_PROVIDER_MODELS_DIR", folder)


def test_a_timed_hold_at_the_last_host_is_a_warning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _write_rows(tmp_path, monkeypatch, reseller=[_held_row()], dropped=[_held_row(missing_since="2026-11-01")],
                gone=[_held_row(routable_reason="price-unavailable")], other=[_held_row()])
    with pytest.warns(UserWarning, match="vendor/model@other/prepaid is not served: .*held until"):
        _assert_served_elsewhere("reseller", "vendor/model")


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [_held_row(id="vendor/another")],
        [_held_row(unserved_held_at="2026-01-01T00:00:00Z")],
        [_held_row(missing_since="2026-11-01")],
        [_held_row(routable_reason="delisted-upstream", missing_since="2026-11-01")],
        [_held_row(input_token_price_per_m=None)],
        [_held_row(output_token_price_per_m=None)],
        [_held_row(routable_reason="price-unavailable")],
        [_held_row(), _held_row(routable_reason="price-unavailable")],
        [_held_row(), _held_row(missing_since="2026-11-01")],
    ],
    ids=["none", "another-model", "overdue", "going", "gone", "no-input-price", "no-output-price",
         "price-reason", "one-of-two", "one-of-two-going"],
)
def test_nothing_else_explains_a_model_served_nowhere(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rows: list[dict[str, Any]],
) -> None:
    # The reseller's own hold says nothing of the others.
    _write_rows(tmp_path, monkeypatch, reseller=[_held_row()], other=rows)
    with pytest.raises(pytest.fail.Exception, match="must not retire"):
        _assert_served_elsewhere("reseller", "vendor/model")


def test_an_endpoint_counts_only_while_it_is_served(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _write_rows(tmp_path, monkeypatch)
    route = ModelEndpoint(
        id="vendor/model@other/prepaid", model_id="vendor/model", provider="other",
        usage_type="Credits", upstream_id="model",
    )
    # endpoints_for_model leaves out a route whose list has expired, which
    # MODEL_ENDPOINTS still holds.
    monkeypatch.setitem(MODEL_ENDPOINTS, route.id, route)
    monkeypatch.setitem(globals(), "endpoints_for_model", lambda _model: [route])
    _assert_served_elsewhere("reseller", "vendor/model")
    # The one provider's own route is not elsewhere.
    with pytest.raises(pytest.fail.Exception, match="must not retire"):
        _assert_served_elsewhere("other", "vendor/model")
    monkeypatch.setitem(globals(), "endpoints_for_model", lambda _model: [])
    with pytest.raises(pytest.fail.Exception, match="must not retire"):
        _assert_served_elsewhere("reseller", "vendor/model")


def test_morph_shared_edit_models_are_not_held() -> None:
    # The holds above are per route: Morph's own edit models stay offered.
    for model in ("morph/morph-v3-fast", "morph/morph-v3-large"):
        assert not provider_model_operator_held("morph", model)


@pytest.mark.provider_health
def test_morph_shared_edit_models_remain_available() -> None:
    # Live provider state: provider-catalog-health.yml reports it hourly, and
    # the price refresh does not wait on it.
    for model in ("morph/morph-v3-fast", "morph/morph-v3-large"):
        assert_still_served(f"{model}@morph/prepaid")


def test_phala_hold_does_not_change_reviewed_confidential_routes() -> None:
    assert not provider_model_operator_held("phala", "openai/gpt-oss-120b")
    assert not provider_model_operator_held("phala", "moonshotai/kimi-k2.6")


def test_inceptron_canaries_only_discovered_routes_and_isolates_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    manifest = tmp_path / "inceptron.json"
    rows = [{"id": "zai-org/GLM-5.3"}, {"id": "moonshotai/Kimi-K2.6"}]
    monkeypatch.setenv("INCEPTRON_API_KEY", "fake")
    monkeypatch.setattr(_direct_openai, "fetch_json", lambda *a, **k: {"data": rows})
    probed: list[str] = []

    def probe(**kwargs: object) -> bool:
        model = str(kwargs["model"])
        probed.append(model)
        return model == "zai-org/GLM-5.3"

    monkeypatch.setattr(_direct_openai, "probe_openai_chat", probe)
    spec = _direct_openai.DirectOpenAIProviderSpec(
        slug=inceptron.SLUG, base_url=inceptron.CATALOG.spec.base_url,
        api_key_env="INCEPTRON_API_KEY", explicit_model_map=inceptron._NATIVE_TO_MODEL_ID,
        static_prices={"z-ai/glm-5.3": ModelPrice(1, 2), "moonshotai/kimi-k2.6": ModelPrice(3, 4)},
    )
    catalog = _direct_openai.DirectOpenAIProvider(spec, manifest_path=manifest)
    result = catalog.fetch()
    catalog.write_provider_manifest(result)
    published = {r["id"]: r for r in json.loads(manifest.read_text())["models"]}
    assert set(probed) == {row["id"] for row in rows}
    assert published["z-ai/glm-5.3"]["routable"] is True
    assert published["moonshotai/kimi-k2.6"]["routable"] is False
    assert published["moonshotai/kimi-k2.6"]["routable_reason"] == "provider-canary-failed"
