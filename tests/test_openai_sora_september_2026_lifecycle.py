"""OpenAI shut the Sora video API down on 2026-09-24; its two routes left sale that day."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from trusted_router.catalog import MODEL_ENDPOINTS, MODELS, endpoints_for_model
from trusted_router.catalog_registry import _WITHDRAWN_VIDEO_ENDPOINTS
from trusted_router.provider_lifecycle import provider_model_retired
from trusted_router.routes.internal.gateway import (
    _endpoint_for_id_compat,
    _model_for_authorized_endpoint,
)

SHUTDOWN = datetime(2026, 9, 24, tzinfo=UTC)


@pytest.mark.parametrize("name", ["sora-2", "sora-2-pro"])
def test_sora_is_off_sale_and_a_job_that_was_running_still_settles(name: str) -> None:
    model_id, endpoint_id = f"openai/{name}", f"openai/{name}@openai/prepaid"
    assert not provider_model_retired("openai", model_id, name, at=SHUTDOWN - timedelta(seconds=1))
    assert provider_model_retired("openai", model_id, name, at=SHUTDOWN)
    assert endpoint_id not in MODEL_ENDPOINTS
    assert endpoint_id not in {endpoint.id for endpoint in endpoints_for_model(model_id)}

    left = _endpoint_for_id_compat(endpoint_id)
    assert left is not None
    assert (left.id, left.upstream_id) == (endpoint_id, name)
    assert _model_for_authorized_endpoint(left) is MODELS[model_id]


def test_no_withdrawn_video_route_is_on_sale() -> None:
    assert _WITHDRAWN_VIDEO_ENDPOINTS.keys().isdisjoint(MODEL_ENDPOINTS)
