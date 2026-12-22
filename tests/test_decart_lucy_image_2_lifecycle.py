from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tests.lifecycle_clock import catalog_predates
from trusted_router import provider_lifecycle
from trusted_router.catalog_registry import MODEL_ENDPOINTS

# Decart's December 2026 changelog retires Lucy Image 2 (lucy-image-2 and its
# aliases) with HTTP 410 Gone and no replacement image-editing model. The
# hourly refresh still saw the image row at 2026-12-10 14:28 UTC and first
# logged it missing at 16:26 UTC; cut over conservatively at 14:29 UTC.
_CUTOFF = datetime(2026, 12, 10, 14, 29, tzinfo=UTC)
_BEFORE = _CUTOFF - timedelta(seconds=1)
_MODEL = "decart/lucy-image-2"
_NATIVE = "lucy-image-2"
_VIDEO_ROUTES = (
    ("decart/lucy-2.5", "lucy-2.5"),
    ("decart/lucy-vton-3.5", "lucy-vton-3.5"),
    ("decart/lucy-restyle-2", "lucy-restyle-2"),
)


def _committed_image_row_routable() -> bool:
    manifest = json.loads(
        (
            Path(__file__).resolve().parents[1]
            / "src/trusted_router/data/provider_models/decart.json"
        ).read_text(encoding="utf-8")
    )
    row = next((row for row in manifest["models"] if row.get("id") == _MODEL), None)
    return row is not None and row.get("routable") is not False


def _live_routes(at: datetime) -> set[tuple[str, str]]:
    return {
        (endpoint.provider, endpoint.model_id)
        for endpoint in MODEL_ENDPOINTS.values()
        if not provider_lifecycle.provider_model_retired(
            endpoint.provider, endpoint.model_id, endpoint.upstream_id, at=at,
        )
    }


def test_entry_is_exact_and_names_no_replacement() -> None:
    (entry,) = [
        entry
        for entry in provider_lifecycle.provider_retirements()
        if entry.provider == "decart" and entry.effective_at == _CUTOFF
    ]
    assert provider_lifecycle.DECART_LUCY_IMAGE_2_RETIREMENT_AT == _CUTOFF
    assert entry.model_ids == {_MODEL}
    assert entry.upstream_ids == {_NATIVE}
    assert entry.replacement_model_ids == ()


def test_route_serves_before_the_cutoff_and_retires_at_it() -> None:
    retired = provider_lifecycle.provider_model_retired
    assert not retired("decart", _MODEL, _NATIVE, at=_BEFORE)
    assert retired("decart", _MODEL, _NATIVE, at=_CUTOFF)
    # The provider's own id retires too, whatever TR model id carries it.
    assert retired("decart", "fixture/other-id", _NATIVE, at=_CUTOFF)


def test_decart_video_routes_stay() -> None:
    retired = provider_lifecycle.provider_model_retired
    for model_id, upstream_id in _VIDEO_ROUTES:
        assert not retired("decart", model_id, upstream_id, at=_CUTOFF)


def test_catalog_matches_decart_lucy_image_2_cutover() -> None:
    expected_present = catalog_predates(_CUTOFF) and _committed_image_row_routable()
    assert (f"{_MODEL}@decart/prepaid" in MODEL_ENDPOINTS) is expected_present


def test_only_the_decart_lucy_image_2_route_retires() -> None:
    named = {("decart", _MODEL)}
    newly_retired = {
        route
        for route in _live_routes(_BEFORE) - _live_routes(_CUTOFF)
        if route[0] == "decart" or route[1] == _MODEL
    }
    expected_retired = (
        named if (catalog_predates(_CUTOFF) and _committed_image_row_routable()) else set()
    )
    assert newly_retired == expected_retired
    assert not _live_routes(_CUTOFF) & named
