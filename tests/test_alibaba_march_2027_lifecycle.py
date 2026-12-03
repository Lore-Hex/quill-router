from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from trusted_router import provider_lifecycle
from trusted_router.catalog_registry import MODEL_ENDPOINTS
from trusted_router.synthetic import video_generation

# Alibaba Cloud Model Studio's notice on the decommissioning of selected legacy
# models (received 2026-12-03) ends sale on 2026-12-30 and terminates inference
# on 2027-03-01 (UTC+8), i.e. 2027-02-28 16:00 UTC. Each route maps to the
# replacement the notice recommends, when TrustedRouter lists it.
_CUTOFF = datetime(2027, 2, 28, 16, 0, tzinfo=UTC)
_PROVIDER = "alibaba"
_RETIRED: dict[tuple[str, str], tuple[str, ...]] = {
    ("qwen/qwen-flash", "qwen-flash"): ("qwen/qwen3.8-flash",),
    ("qwen/qwen-flash-2025-07-28", "qwen-flash-2025-07-28"): ("qwen/qwen3.8-flash",),
    ("qwen/qwen3-coder-flash", "qwen3-coder-flash"): ("qwen/qwen3.8-flash",),
    ("qwen/qwen3-coder-flash-2025-07-28", "qwen3-coder-flash-2025-07-28"): ("qwen/qwen3.8-flash",),
    ("qwen/qwen3.5-122b-a10b", "qwen3.5-122b-a10b"): ("qwen/qwen3.8-flash",),
    ("qwen/qwen3.5-35b-a3b", "qwen3.5-35b-a3b"): ("qwen/qwen3.8-flash",),
    ("qwen/qwen3.5-flash", "qwen3.5-flash"): ("qwen/qwen3.8-flash",),
    ("qwen/qwen3.5-flash-2026-02-23", "qwen3.5-flash-2026-02-23"): ("qwen/qwen3.8-flash",),
    ("qwen/qwen-plus", "qwen-plus"): ("qwen/qwen3.7-plus",),
    ("qwen/qwen-plus-2025-12-01", "qwen-plus-2025-12-01"): ("qwen/qwen3.7-plus",),
    ("qwen/qwen3.5-27b", "qwen3.5-27b"): ("qwen/qwen3.8-27b",),
    ("moonshotai/kimi-k2.5", "kimi-k2.5"): ("moonshotai/kimi-k3.1-pro",),
    # No replacement named for Qwen3 VL Plus; Wan 3.0 video is not listed.
    ("qwen/qwen3-vl-plus", "qwen3-vl-plus"): (),
    ("alibaba/wan-2.7", "wan2.7-t2v"): (),
}
# Look-alike Alibaba routes the notice does not name.
_KEPT = (
    ("qwen/qwen-plus-character", "qwen-plus-character"),
    ("qwen/qwen3.7-plus", "qwen3.7-plus"),
    ("qwen/qwen3.6-flash", "qwen3.6-flash"),
    ("qwen/qwen3.6-flash-2026-04-16", "qwen3.6-flash-2026-04-16"),
    ("qwen/qwen3.7-flash", "qwen3.7-flash"),
    ("qwen/qwen3.6-35b-a3b", "qwen3.6-35b-a3b"),
    ("qwen/qwen-mt-flash", "qwen-mt-flash"),
    ("qwen/qwen-vl-ocr", "qwen-vl-ocr"),
    ("moonshotai/kimi-k2.7-code", "kimi-k2.7-code"),
    ("z-ai/glm-5.1", "glm-5.1"),
    ("z-ai/glm-5.2", "glm-5.2"),
    ("qwen/qwen4-max", "qwen4-max"),
)


def _entries() -> list[provider_lifecycle._Retirement]:
    return [
        entry for entry in provider_lifecycle.provider_retirements()
        if entry.provider == _PROVIDER and entry.effective_at == _CUTOFF
    ]


def _live_providers(model_id: str, at: datetime) -> set[str]:
    return {
        endpoint.provider for endpoint in MODEL_ENDPOINTS.values()
        if endpoint.model_id == model_id
        and not provider_lifecycle.provider_model_retired(
            endpoint.provider, endpoint.model_id, endpoint.upstream_id, at=at,
        )
    }


def test_cutoff_is_midnight_utc_plus_8_on_march_1_2027() -> None:
    utc8 = timezone(timedelta(hours=8))
    assert provider_lifecycle.ALIBABA_MARCH_2027_RETIREMENT_AT == datetime(2027, 3, 1, 0, 0, tzinfo=utc8)
    assert provider_lifecycle.ALIBABA_MARCH_2027_RETIREMENT_AT == _CUTOFF


def test_entries_name_exactly_the_notice_routes_with_their_replacements() -> None:
    named: dict[tuple[str, str], tuple[str, ...]] = {}
    for entry in _entries():
        assert len(entry.model_ids) == len(entry.upstream_ids)
        for model_id, native_id in _RETIRED:
            if model_id in entry.model_ids:
                assert native_id in entry.upstream_ids
                named[(model_id, native_id)] = entry.replacement_model_ids
    assert named == _RETIRED
    assert sum(len(entry.model_ids) for entry in _entries()) == len(_RETIRED)


def test_entries_share_one_notice_id() -> None:
    assert {entry.notice_id for entry in _entries()} == {f"{_PROVIDER}:{_CUTOFF.isoformat()}"}


@pytest.mark.parametrize("route", sorted(_RETIRED), ids=lambda route: route[0])
def test_route_serves_before_the_cutoff_and_retires_at_it(route: tuple[str, str]) -> None:
    model_id, native_id = route
    retired = provider_lifecycle.provider_model_retired
    assert not retired(_PROVIDER, model_id, native_id, at=_CUTOFF - timedelta(minutes=1))
    assert retired(_PROVIDER, model_id, native_id, at=_CUTOFF)
    assert retired(_PROVIDER, model_id, native_id, at=_CUTOFF + timedelta(days=30))


@pytest.mark.parametrize("route", _KEPT, ids=lambda route: route[0])
def test_look_alike_routes_are_not_retired(route: tuple[str, str]) -> None:
    model_id, native_id = route
    assert not provider_lifecycle.provider_model_retired(
        _PROVIDER, model_id, native_id, at=_CUTOFF + timedelta(days=1),
    )


@pytest.mark.parametrize("model_id", ["qwen/qwen3.5-27b", "moonshotai/kimi-k2.5", "alibaba/wan-2.7"])
def test_only_alibabas_routes_retire(model_id: str) -> None:
    # Clock-independent: compare the other hosts on either side of the cutoff.
    before = _live_providers(model_id, _CUTOFF - timedelta(minutes=1))
    after = _live_providers(model_id, _CUTOFF + timedelta(days=1))
    assert _PROVIDER not in after
    assert after == before - {_PROVIDER}
    assert after


@pytest.mark.parametrize(
    "replacement",
    sorted({model for replacements in _RETIRED.values() for model in replacements}),
)
def test_replacements_stay_routable(replacement: str) -> None:
    assert _live_providers(replacement, _CUTOFF + timedelta(days=1))


def test_daily_video_canary_skips_wan_once_the_catalog_drops_it(monkeypatch: pytest.MonkeyPatch) -> None:
    # Wan 2.7 is a daily video canary route; after the cutover the canary must
    # rotate past it instead of probing a retired route and reporting an outage.
    monkeypatch.setattr(video_generation, "PREPAID_PROVIDER_HOLD_REASONS", {})
    monkeypatch.setattr(video_generation, "provider_model_operator_held", lambda *_args: False)
    monkeypatch.setattr(video_generation, "endpoint_for_id", lambda _endpoint_id: object())
    alibaba_day = date(2026, 8, 5)
    assert video_generation.daily_video_profile(alibaba_day).provider == _PROVIDER
    wan_endpoint = f"alibaba/wan-2.7@{_PROVIDER}/prepaid"
    monkeypatch.setattr(
        video_generation,
        "endpoint_for_id",
        lambda endpoint_id: None if endpoint_id == wan_endpoint else object(),
    )
    assert video_generation.daily_video_profile(alibaba_day).provider == "kling"
