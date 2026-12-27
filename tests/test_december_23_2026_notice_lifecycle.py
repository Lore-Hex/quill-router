from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from tests.provider_holds import manifest_rows
from trusted_router import provider_lifecycle
from trusted_router.catalog_registry import MODEL_ENDPOINTS, MODELS

# December 23, 2026 provider notices:
# - Confidential.ai deprecates DeepSeek V4.1 Flash 1017 on Friday, December 25,
#   2026 (date only, so 00:00 UTC) and names DeepSeek V4.1 Flash 1214 as the
#   replacement.
# - Fireworks deprecates seven serverless models on Tuesday, January 19, 2027
#   (date only, so 00:00 UTC); -spot routers and dedicated deployments are
#   separate products and stay.
_CONFIDENTIAL_AI_CUTOFF = datetime(2026, 12, 25, 0, 0, tzinfo=UTC)
_CONFIDENTIAL_AI_MANIFEST_CUTOFF = "2026-12-25T00:00:00Z"

_FIREWORKS_CUTOFF = datetime(2027, 1, 19, 0, 0, tzinfo=UTC)
_FIREWORKS_MANIFEST_CUTOFF = "2027-01-19T00:00:00Z"

_EXPECTED_ENTRIES: tuple[
    tuple[str, datetime, frozenset[str], frozenset[str], tuple[str, ...]],
    ...,
] = (
    (
        "confidential-ai",
        _CONFIDENTIAL_AI_CUTOFF,
        frozenset({"deepseek/deepseek-v4.1-flash-1017"}),
        frozenset({"deepseek-ai/DeepSeek-V4.1-Flash-1017"}),
        ("deepseek/deepseek-v4.1-flash-1214",),
    ),
    (
        "fireworks",
        _FIREWORKS_CUTOFF,
        frozenset({"minimax/minimax-m3"}),
        frozenset({"accounts/fireworks/models/minimax-m3"}),
        ("minimax/minimax-m3.1-flash", "minimax/minimax-m4"),
    ),
    (
        "fireworks",
        _FIREWORKS_CUTOFF,
        frozenset({"qwen/qwen3.8-max"}),
        frozenset({"accounts/fireworks/models/qwen3p8-max"}),
        ("qwen/qwen4-max",),
    ),
    (
        "fireworks",
        _FIREWORKS_CUTOFF,
        frozenset({"deepseek/deepseek-v4p1-flash"}),
        frozenset({"accounts/fireworks/models/deepseek-v4p1-flash"}),
        ("deepseek/deepseek-v4.1-flash-1214",),
    ),
    (
        "fireworks",
        _FIREWORKS_CUTOFF,
        frozenset({
            "qwen/qwen3-embedding-8b",
            "fireworks/qwen3-reranker-8b",
            "fireworks/ember-1",
            "fireworks/rune",
        }),
        frozenset({
            "accounts/fireworks/models/qwen3-embedding-8b",
            "accounts/fireworks/models/qwen3-reranker-8b",
            "accounts/fireworks/models/ember-1",
            "accounts/fireworks/models/rune",
        }),
        (),
    ),
)

_RETIRING_ROUTES: tuple[tuple[str, str, str, datetime, str, str | None], ...] = (
    (
        "confidential-ai",
        "deepseek/deepseek-v4.1-flash-1017",
        "deepseek-ai/DeepSeek-V4.1-Flash-1017",
        _CONFIDENTIAL_AI_CUTOFF,
        _CONFIDENTIAL_AI_MANIFEST_CUTOFF,
        "deepseek/deepseek-v4.1-flash-1214",
    ),
    (
        "fireworks",
        "minimax/minimax-m3",
        "accounts/fireworks/models/minimax-m3",
        _FIREWORKS_CUTOFF,
        _FIREWORKS_MANIFEST_CUTOFF,
        "minimax/minimax-m3.1-flash",
    ),
    (
        "fireworks",
        "qwen/qwen3.8-max",
        "accounts/fireworks/models/qwen3p8-max",
        _FIREWORKS_CUTOFF,
        _FIREWORKS_MANIFEST_CUTOFF,
        "qwen/qwen4-max",
    ),
    (
        "fireworks",
        "deepseek/deepseek-v4p1-flash",
        "accounts/fireworks/models/deepseek-v4p1-flash",
        _FIREWORKS_CUTOFF,
        _FIREWORKS_MANIFEST_CUTOFF,
        "deepseek/deepseek-v4.1-flash-1214",
    ),
    (
        "fireworks",
        "qwen/qwen3-embedding-8b",
        "accounts/fireworks/models/qwen3-embedding-8b",
        _FIREWORKS_CUTOFF,
        _FIREWORKS_MANIFEST_CUTOFF,
        None,
    ),
    (
        "fireworks",
        "fireworks/qwen3-reranker-8b",
        "accounts/fireworks/models/qwen3-reranker-8b",
        _FIREWORKS_CUTOFF,
        _FIREWORKS_MANIFEST_CUTOFF,
        None,
    ),
    (
        "fireworks",
        "fireworks/ember-1",
        "accounts/fireworks/models/ember-1",
        _FIREWORKS_CUTOFF,
        _FIREWORKS_MANIFEST_CUTOFF,
        None,
    ),
    (
        "fireworks",
        "fireworks/rune",
        "accounts/fireworks/models/rune",
        _FIREWORKS_CUTOFF,
        _FIREWORKS_MANIFEST_CUTOFF,
        None,
    ),
)

_RETAINED_FIREWORKS: dict[str, str] = {
    "deepseek/deepseek-v4p1-flash-1017": "accounts/fireworks/models/deepseek-v4p1-flash-1017",
    "deepseek/deepseek-v4p1-flash-spot": "accounts/fireworks/routers/deepseek-v4p1-flash-spot",
    "deepseek/deepseek-v4p1-flash-us-spot": (
        "accounts/fireworks/routers/deepseek-v4p1-flash-us-spot"
    ),
    "fireworks/ember-1-spot": "accounts/fireworks/routers/ember-1-spot",
    "minimax/minimax-m3.1-flash": "accounts/fireworks/models/minimax-m3p1-flash",
    "minimax/minimax-m4": "accounts/fireworks/models/minimax-m4",
    "qwen/qwen4-max": "accounts/fireworks/models/qwen4-max",
    "deepseek/deepseek-v4.1-flash-1214": "accounts/fireworks/models/deepseek-v4p1-flash-1214",
}


def _rows_by_id(provider: str) -> dict[str, dict[str, object]]:
    return {row["id"]: row for row in manifest_rows(provider)}


def _entries_for(provider: str, cutoff: datetime) -> list[provider_lifecycle._Retirement]:
    return [
        entry
        for entry in provider_lifecycle.provider_retirements()
        if entry.provider == provider and entry.effective_at == cutoff
    ]


def test_constants_equal_expected_utc_datetimes() -> None:
    assert provider_lifecycle.CONFIDENTIAL_AI_FLASH_1017_RETIREMENT_AT == _CONFIDENTIAL_AI_CUTOFF
    assert provider_lifecycle.FIREWORKS_JANUARY_19_2027_RETIREMENT_AT == _FIREWORKS_CUTOFF


def test_retirement_entries_are_exact_and_replacements_exist_in_models() -> None:
    confidential_entries = _entries_for("confidential-ai", _CONFIDENTIAL_AI_CUTOFF)
    fireworks_entries = _entries_for("fireworks", _FIREWORKS_CUTOFF)
    assert len(confidential_entries) == 1
    assert len(fireworks_entries) == 4
    assert {entry.notice_id for entry in confidential_entries} == {
        f"confidential-ai:{_CONFIDENTIAL_AI_CUTOFF.isoformat()}"
    }
    assert {entry.notice_id for entry in fireworks_entries} == {
        f"fireworks:{_FIREWORKS_CUTOFF.isoformat()}"
    }

    actual = [
        (
            entry.provider,
            entry.effective_at,
            entry.model_ids,
            entry.upstream_ids,
            entry.replacement_model_ids,
        )
        for entry in (*confidential_entries, *fireworks_entries)
    ]
    assert actual == list(_EXPECTED_ENTRIES)

    for _, _, _, _, replacements in _EXPECTED_ENTRIES:
        for replacement_id in replacements:
            assert replacement_id in MODELS


@pytest.mark.parametrize(
    ("provider", "model_id", "native_id", "cutoff", "_manifest_cutoff", "_replacement"),
    _RETIRING_ROUTES,
)
def test_named_routes_serve_before_cutover_and_retire_at_it(
    provider: str,
    model_id: str,
    native_id: str,
    cutoff: datetime,
    _manifest_cutoff: str,
    _replacement: str | None,
) -> None:
    before = cutoff - timedelta(minutes=1)
    retired = provider_lifecycle.provider_model_retired
    assert not retired(provider, model_id, native_id, at=before)
    assert not retired(provider, model_id, at=before)
    assert retired(provider, model_id, native_id, at=cutoff)
    assert retired(provider, model_id, at=cutoff)
    assert retired(provider, "fixture/other-id", native_id, at=cutoff)


@pytest.mark.parametrize(
    ("provider", "model_id", "native_id", "_cutoff", "manifest_cutoff", "replacement"),
    _RETIRING_ROUTES,
)
def test_manifest_rows_carry_retirement_annotations(
    provider: str,
    model_id: str,
    native_id: str,
    _cutoff: datetime,
    manifest_cutoff: str,
    replacement: str | None,
) -> None:
    row = _rows_by_id(provider)[model_id]
    assert row["upstream_id"] == native_id
    assert row["retirement_at"] == manifest_cutoff
    if replacement is None:
        assert "replacement_model_id" not in row
    else:
        assert row["replacement_model_id"] == replacement


@pytest.mark.parametrize(
    ("provider", "model_id", "_native_id", "cutoff", "_manifest_cutoff", "_replacement"),
    _RETIRING_ROUTES,
)
def test_other_providers_routes_for_retired_models_are_untouched(
    provider: str,
    model_id: str,
    _native_id: str,
    cutoff: datetime,
    _manifest_cutoff: str,
    _replacement: str | None,
) -> None:
    before = cutoff - timedelta(minutes=1)
    other_endpoints = [
        endpoint
        for endpoint in MODEL_ENDPOINTS.values()
        if endpoint.model_id == model_id and endpoint.provider != provider
    ]
    for endpoint in other_endpoints:
        assert provider_lifecycle.provider_model_retired(
            endpoint.provider, endpoint.model_id, endpoint.upstream_id, at=cutoff,
        ) == provider_lifecycle.provider_model_retired(
            endpoint.provider, endpoint.model_id, endpoint.upstream_id, at=before,
        ), endpoint.id


def test_non_confidential_ai_deepseek_flash_1017_routes_stay_live() -> None:
    before = _CONFIDENTIAL_AI_CUTOFF - timedelta(minutes=1)
    other_endpoints = [
        endpoint
        for endpoint in MODEL_ENDPOINTS.values()
        if endpoint.model_id == "deepseek/deepseek-v4.1-flash-1017"
        and endpoint.provider != "confidential-ai"
    ]
    assert other_endpoints
    for endpoint in other_endpoints:
        assert provider_lifecycle.provider_model_retired(
            endpoint.provider,
            endpoint.model_id,
            endpoint.upstream_id,
            at=_CONFIDENTIAL_AI_CUTOFF,
        ) == provider_lifecycle.provider_model_retired(
            endpoint.provider,
            endpoint.model_id,
            endpoint.upstream_id,
            at=before,
        ), endpoint.id
    assert any(
        not provider_lifecycle.provider_model_retired(
            endpoint.provider,
            endpoint.model_id,
            endpoint.upstream_id,
            at=_CONFIDENTIAL_AI_CUTOFF,
        )
        for endpoint in other_endpoints
    )


@pytest.mark.parametrize(("model_id", "native_id"), sorted(_RETAINED_FIREWORKS.items()))
def test_unnamed_fireworks_routes_and_replacements_keep_serving(
    model_id: str, native_id: str,
) -> None:
    later = _FIREWORKS_CUTOFF + timedelta(days=1)
    assert not provider_lifecycle.provider_model_retired(
        "fireworks", model_id, native_id, at=later,
    )
    row = _rows_by_id("fireworks")[model_id]
    assert row["upstream_id"] == native_id
    assert "retirement_at" not in row


@pytest.mark.parametrize(
    ("provider", "model_id", "native_id", "cutoff", "_manifest_cutoff", "_replacement"),
    _RETIRING_ROUTES,
)
def test_process_clock_controls_retirement_without_explicit_at(
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    model_id: str,
    native_id: str,
    cutoff: datetime,
    _manifest_cutoff: str,
    _replacement: str | None,
) -> None:
    monkeypatch.setattr(provider_lifecycle, "_utc_now", lambda: cutoff - timedelta(minutes=1))
    assert not provider_lifecycle.provider_model_retired(provider, model_id, native_id)

    monkeypatch.setattr(provider_lifecycle, "_utc_now", lambda: cutoff + timedelta(minutes=1))
    assert provider_lifecycle.provider_model_retired(provider, model_id, native_id)
