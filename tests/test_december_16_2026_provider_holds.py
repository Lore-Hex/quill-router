"""Stale discovery must not re-enable an operator hold after a timed hold expires."""
import pytest

from tests.provider_holds import committed_route_taken_down, manifest_rows
from trusted_router import catalog_ingest
from trusted_router.catalog import MODEL_ENDPOINTS
from trusted_router.catalog_data import ModelEndpoint
from trusted_router.provider_contracts import (
    PHALA_QWEN_EMBED,
    PREPAID_PROVIDER_HOLD_REASONS,
    provider_route_reviewed_hold,
)
from trusted_router.synthetic.probes import rotation_candidates

FLASH = "deepseek/deepseek-v4.1-flash"
QWEN_122B = "qwen/qwen3.5-122b-a10b"
MINIMAX_M31_FLASH = "minimax/minimax-m3.1-flash"
GLM_5V_TURBO = "z-ai/glm-5v-turbo"
PHALA_QWEN4 = "phala/qwen4-35b-a3b-uncensored"
PHALA_MANAGED = {f"{m}@phala/prepaid" for m in ("moonshotai/kimi-k3", PHALA_QWEN4, PHALA_QWEN_EMBED)}


@pytest.mark.live_catalog
def test_atlas_listed_but_rejected_qwen_does_not_enter_rotation() -> None:
    assert f"{QWEN_122B}@atlas-cloud/prepaid" not in MODEL_ENDPOINTS
    assert provider_route_reviewed_hold("atlas-cloud", QWEN_122B)
    assert QWEN_122B not in rotation_candidates().get("atlas-cloud", [])
    assert not provider_route_reviewed_hold("atlas-cloud", "qwen/qwen3.5-27b")
    assert not provider_route_reviewed_hold("siliconflow", QWEN_122B)


@pytest.mark.live_catalog
def test_atlas_listed_but_rejected_glm_5v_turbo_stays_out_of_the_catalog() -> None:
    assert f"{GLM_5V_TURBO}@atlas-cloud/prepaid" not in MODEL_ENDPOINTS
    assert provider_route_reviewed_hold("atlas-cloud", GLM_5V_TURBO)
    assert GLM_5V_TURBO not in rotation_candidates().get("atlas-cloud", [])
    # Only this model at this host.
    assert not provider_route_reviewed_hold("atlas-cloud", "z-ai/glm-5.3-flash")
    assert not provider_route_reviewed_hold("zai", GLM_5V_TURBO)


@pytest.mark.live_catalog
@pytest.mark.parametrize("model", [
    "qwen/qwen3-235b-a22b-thinking-2507", "microsoft/phi-3.5-mini-instruct",
])
def test_featherless_models_it_does_not_run_stay_out_of_the_catalog(model: str) -> None:
    assert not [key for key in MODEL_ENDPOINTS if key.startswith(f"{model}@featherless/")]
    assert provider_route_reviewed_hold("featherless", model)
    # Only these two: the provider's neighbouring models stay on sale.
    assert not provider_route_reviewed_hold("featherless", "qwen/qwen3-235b-a22b-2507")
    assert not provider_route_reviewed_hold("featherless", "microsoft/phi-4")


@pytest.mark.live_catalog
def test_fireworks_listed_but_missing_glm_53_spot_stays_out_of_the_catalog() -> None:
    model = "z-ai/glm-5.3-spot"
    assert not [key for key in MODEL_ENDPOINTS if key.startswith(f"{model}@fireworks/")]
    assert provider_route_reviewed_hold("fireworks", model)
    assert model not in rotation_candidates().get("fireworks", [])
    # Only the half-price tier: Fireworks's ordinary GLM 5.3 stays on sale.
    assert not provider_route_reviewed_hold("fireworks", "z-ai/glm-5.3")
    ordinary = "z-ai/glm-5.3@fireworks/prepaid"
    assert ordinary in MODEL_ENDPOINTS or committed_route_taken_down(ordinary)


@pytest.mark.catalog_as_built
@pytest.mark.live_catalog
@pytest.mark.parametrize("model", [
    "z-ai/glm-5.3-flash",
    "qwen/qwen4-35b-a3b",
    "thinkingmachines/inkling-2-mini",
    "nvidia/nemotron-3.5-super-vl-120b-a12b",
    "nvidia/nemotron-3.5-lightning-30b-a3b",
])
def test_nvidia_placeholder_price_does_not_set_the_hold_of_a_priced_model(model: str) -> None:
    assert not [key for key in MODEL_ENDPOINTS if key.startswith(f"{model}@nvidia-nim/")]
    assert provider_route_reviewed_hold("nvidia-nim", model)
    assert model not in rotation_candidates().get("nvidia-nim", [])


def test_nvidia_keeps_the_models_that_no_other_host_sells() -> None:
    for model in ("poolside/laguna-xs-2.1", "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning"):
        assert not provider_route_reviewed_hold("nvidia-nim", model)


@pytest.mark.live_catalog
def test_nebius_listed_but_missing_minimax_stays_out_of_the_catalog() -> None:
    for usage in ("prepaid", "byok"):
        assert f"{MINIMAX_M31_FLASH}@nebius/{usage}" not in MODEL_ENDPOINTS
    assert provider_route_reviewed_hold("nebius", MINIMAX_M31_FLASH)
    assert MINIMAX_M31_FLASH not in rotation_candidates().get("nebius", [])


def test_the_nebius_hold_is_only_this_model_at_this_host() -> None:
    assert not provider_route_reviewed_hold("nebius", "minimax/minimax-m3")
    assert not provider_route_reviewed_hold("minimax", MINIMAX_M31_FLASH)
    assert any(key.startswith(f"{MINIMAX_M31_FLASH}@") for key in MODEL_ENDPOINTS)


def test_phala_managed_routes_return_with_the_replacement_key() -> None:
    assert "phala" not in PREPAID_PROVIDER_HOLD_REASONS
    # A route the refresh later takes down by itself is not this hold's doing.
    for key in PHALA_MANAGED:
        assert key in MODEL_ENDPOINTS or committed_route_taken_down(key)
    assert rotation_candidates().get("phala")
    assert not provider_route_reviewed_hold("phala", PHALA_QWEN_EMBED)


def test_a_rejected_operator_key_holds_managed_routes_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(PREPAID_PROVIDER_HOLD_REASONS, "phala", "operator-credential-rejected")
    served = _served(monkeypatch)
    assert {key for key in served if "@phala/" in key} == {
        "moonshotai/kimi-k3@phala/byok", PHALA_QWEN4 + "@phala/byok",
    }


def test_inceptron_managed_routes_return_with_the_replacement_key() -> None:
    assert "inceptron" not in PREPAID_PROVIDER_HOLD_REASONS
    # The hold covered every route at once. The refresh may later turn off any
    # one of them, for any reason, so ask only that some listed model is sold.
    listed = [row["id"] for row in manifest_rows("inceptron") if row.get("routable") is not False]
    on_sale = [model for model in listed if f"{model}@inceptron/prepaid" in MODEL_ENDPOINTS]
    assert on_sale or not listed
    assert rotation_candidates().get("inceptron") or not listed


def test_wandb_managed_routes_return_with_the_coreweave_key() -> None:
    assert "wandb" not in PREPAID_PROVIDER_HOLD_REASONS
    listed = [row["id"] for row in manifest_rows("wandb") if row.get("routable") is not False]
    on_sale = [model for model in listed if f"{model}@wandb/prepaid" in MODEL_ENDPOINTS]
    assert on_sale or not listed
    assert rotation_candidates().get("wandb") or not listed


def _served(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    monkeypatch.setattr(catalog_ingest, "_provider_manifest_dark_model_ids", lambda: {})
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_SERVED_MODEL_ALLOWLIST", {})
    monkeypatch.setattr(catalog_ingest, "_AUTHORITATIVE_PROVIDER_MANIFEST_SLUGS", frozenset())
    endpoints = {}
    for provider, model, usage in (
        ("phala", "moonshotai/kimi-k3", "Credits"),
        ("phala", "moonshotai/kimi-k3", "BYOK"),
        ("phala", PHALA_QWEN4, "Credits"),
        ("phala", PHALA_QWEN4, "BYOK"),
        ("phala", PHALA_QWEN_EMBED, "Credits"),
        ("particle", FLASH, "Credits"),
        ("particle", FLASH + "-1017", "Credits"),
        ("other", FLASH, "Credits"),
        ("atlas-cloud", QWEN_122B, "Credits"),
        ("atlas-cloud", "qwen/qwen3.5-27b", "Credits"),
        ("siliconflow", QWEN_122B, "Credits"),
        ("nebius", MINIMAX_M31_FLASH, "Credits"),
        ("nebius", MINIMAX_M31_FLASH, "BYOK"),
        ("minimax", MINIMAX_M31_FLASH, "Credits"),
    ):
        key = f"{model}@{provider}/" + ("prepaid" if usage == "Credits" else "byok")
        endpoints[key] = ModelEndpoint(
            id=key, provider=provider, model_id=model, upstream_id=model, usage_type=usage,
        )
    return set(catalog_ingest._filter_unserved_provider_endpoints(endpoints))


def test_scoped_holds_even_with_routable_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _served(monkeypatch) == {
        *PHALA_MANAGED, "moonshotai/kimi-k3@phala/byok", PHALA_QWEN4 + "@phala/byok",
        FLASH + "-1017@particle/prepaid", FLASH + "@other/prepaid",
        "qwen/qwen3.5-27b@atlas-cloud/prepaid", QWEN_122B + "@siliconflow/prepaid",
        MINIMAX_M31_FLASH + "@minimax/prepaid",
    }
    assert provider_route_reviewed_hold("particle", FLASH)
    assert not provider_route_reviewed_hold("particle", FLASH + "-1017")
