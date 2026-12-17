"""Stale discovery must not re-enable an operator hold after a timed hold expires."""
import pytest

from trusted_router import catalog_ingest
from trusted_router.catalog import MODEL_ENDPOINTS
from trusted_router.catalog_data import ModelEndpoint
from trusted_router.provider_contracts import PHALA_QWEN_EMBED, provider_route_reviewed_hold
from trusted_router.synthetic.probes import rotation_candidates

FLASH = "deepseek/deepseek-v4.1-flash"
QWEN_122B = "qwen/qwen3.5-122b-a10b"


def test_atlas_listed_but_rejected_qwen_does_not_enter_rotation() -> None:
    assert f"{QWEN_122B}@atlas-cloud/prepaid" not in MODEL_ENDPOINTS
    assert provider_route_reviewed_hold("atlas-cloud", QWEN_122B)
    assert QWEN_122B not in rotation_candidates().get("atlas-cloud", [])
    assert not provider_route_reviewed_hold("atlas-cloud", "qwen/qwen3.5-27b")
    assert not provider_route_reviewed_hold("siliconflow", QWEN_122B)


def test_phala_operator_key_cannot_serve_or_enter_rotation() -> None:
    assert not any(e.provider == "phala" and e.usage_type == "Credits" for e in MODEL_ENDPOINTS.values())
    assert "phala" not in rotation_candidates()
    assert provider_route_reviewed_hold("phala", PHALA_QWEN_EMBED)


def test_scoped_holds_even_with_routable_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(catalog_ingest, "_provider_manifest_dark_model_ids", lambda: {})
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_SERVED_MODEL_ALLOWLIST", {})
    monkeypatch.setattr(catalog_ingest, "_AUTHORITATIVE_PROVIDER_MANIFEST_SLUGS", frozenset())
    endpoints = {}
    for provider, model, usage in (
        ("phala", "moonshotai/kimi-k3", "Credits"),
        ("phala", "moonshotai/kimi-k3", "BYOK"),
        ("phala", PHALA_QWEN_EMBED, "Credits"),
        ("particle", FLASH, "Credits"),
        ("particle", FLASH + "-1017", "Credits"),
        ("other", FLASH, "Credits"),
        ("atlas-cloud", QWEN_122B, "Credits"),
        ("atlas-cloud", "qwen/qwen3.5-27b", "Credits"),
        ("siliconflow", QWEN_122B, "Credits"),
    ):
        key = f"{model}@{provider}/" + ("prepaid" if usage == "Credits" else "byok")
        endpoints[key] = ModelEndpoint(
            id=key, provider=provider, model_id=model, upstream_id=model, usage_type=usage,
        )
    assert set(catalog_ingest._filter_unserved_provider_endpoints(endpoints)) == {
        "moonshotai/kimi-k3@phala/byok", FLASH + "-1017@particle/prepaid", FLASH + "@other/prepaid",
        "qwen/qwen3.5-27b@atlas-cloud/prepaid", QWEN_122B + "@siliconflow/prepaid",
    }
    assert provider_route_reviewed_hold("particle", FLASH)
    assert not provider_route_reviewed_hold("particle", FLASH + "-1017")
