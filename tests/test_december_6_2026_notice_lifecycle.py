from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from trusted_router import provider_lifecycle
from trusted_router.catalog_registry import MODEL_ENDPOINTS

# Notices received 2026-12-06. Friendli ends GLM-5.2 on its Model APIs at 00:00
# UTC on December 28. Tencent TokenHub decommissions step-5-preview and three
# Kimi K2 models at midnight Beijing Time (UTC+8) on January 3 and 7, 2027.
_BEIJING = timezone(timedelta(hours=8))
_ROUTES = [
    ("friendli", "z-ai/glm-5.2", "zai-org/GLM-5.2", datetime(2026, 12, 28, tzinfo=UTC)),
    ("tencent", "stepfun/step-5-preview", "step-5-preview", datetime(2027, 1, 3, tzinfo=_BEIJING)),
    ("tencent", "moonshotai/kimi-k2.6", "kimi-k2.6", datetime(2027, 1, 7, tzinfo=_BEIJING)),
    ("tencent", "moonshotai/kimi-k2.7-code", "kimi-k2.7-code", datetime(2027, 1, 7, tzinfo=_BEIJING)),
    ("tencent", "moonshotai/kimi-k2.7-code-highspeed", "kimi-k2.7-code-highspeed",
     datetime(2027, 1, 7, tzinfo=_BEIJING)),
]


def _live_providers(model_id: str, at: datetime) -> set[str]:
    return {
        endpoint.provider for endpoint in MODEL_ENDPOINTS.values()
        if endpoint.model_id == model_id
        and not provider_lifecycle.provider_model_retired(
            endpoint.provider, endpoint.model_id, endpoint.upstream_id, at=at,
        )
    }


@pytest.mark.parametrize(("provider", "model_id", "native", "cutoff"), _ROUTES)
def test_route_serves_before_the_cutoff_and_retires_at_it(
    provider: str, model_id: str, native: str, cutoff: datetime,
) -> None:
    (entry,) = [
        entry for entry in provider_lifecycle.provider_retirements()
        if entry.provider == provider and model_id in entry.model_ids
    ]
    assert entry.effective_at == cutoff
    assert native in entry.upstream_ids
    retired = provider_lifecycle.provider_model_retired
    assert not retired(provider, model_id, native, at=cutoff - timedelta(seconds=1))
    assert retired(provider, model_id, native, at=cutoff)


@pytest.mark.parametrize(("provider", "model_id", "native", "cutoff"), _ROUTES)
def test_only_the_notifying_providers_route_retires(
    provider: str, model_id: str, native: str, cutoff: datetime,
) -> None:
    # Clock-independent: compare the other hosts on either side of the cutoff.
    before = _live_providers(model_id, cutoff - timedelta(seconds=1))
    after = _live_providers(model_id, cutoff)
    assert provider not in after
    assert after == before - {provider}


def test_tencent_keeps_the_models_its_notices_do_not_name() -> None:
    # Friendli's GLM-5.2 cutoff is not Tencent's, and the Kimi K2 and Step 5
    # successors are separate identities.
    late = datetime(2027, 1, 8, tzinfo=UTC)
    retired = provider_lifecycle.provider_model_retired
    assert not retired("tencent", "z-ai/glm-5.2", "glm-5.2", at=late)
    assert not retired("tencent", "moonshotai/kimi-k2.8-preview", "kimi-k2.8-preview", at=late)
    assert not retired("tencent", "stepfun/step-5", "step-5", at=late)
    assert not retired("friendli", "z-ai/glm-5.3", "zai-org/GLM-5.3", at=late)
