"""A broken provider writer must not publish mixed or partial catalog state."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.pricing import refresh
from scripts.pricing.base import ModelPrice, ProviderPricingResult
from scripts.pricing.manifest import (
    CANARY_FAILURES_FIELD,
    models_requiring_canary,
    routable_models_to_recheck,
)


def test_returning_delisted_routes_are_rechecked_without_overriding_operator_holds(
    tmp_path: Path,
) -> None:
    manifest = tmp_path / "models.json"
    manifest.write_text(json.dumps({"models": [
        {"id": "healthy", "routable": True},
        {"id": "failed", "routable": False, "routable_reason": "provider-canary-failed"},
        {"id": "returned", "routable": False, "routable_reason": "delisted-upstream"},
        {"id": "manual", "routable": False, "routable_reason": "attestation-review-pending"},
        {"id": "curated", "routable": False},
    ]}))
    assert models_requiring_canary(
        manifest, {"new", "healthy", "failed", "returned", "manual", "curated"},
    ) == {"new", "failed", "returned"}


def test_newly_priced_awaiting_price_route_is_canaried_before_activation(
    tmp_path: Path,
) -> None:
    # google/gemini-omni-1.1-flash sat listed-but-unpriced from August; on
    # 2026-11-06 a parser edit priced it and it went routable with no canary,
    # then failed every request (Interactions API only; QUILL-ROUTER-GG).
    manifest = tmp_path / "models.json"
    manifest.write_text(json.dumps({"models": [
        {"id": "unpriced", "routable": False, "routable_reason": "awaiting-price"},
        {"id": "healthy", "routable": True},
    ]}))
    assert models_requiring_canary(manifest, {"unpriced", "healthy"}) == {"unpriced"}


_LIVE = {"id": "x/live", "upstream_id": "live", "input_token_price_per_m": 1, "output_token_price_per_m": 2}
_FAILED = {"routable": False, "routable_reason": "provider-canary-failed"}


def _refresh_row(path: Path, monkeypatch: pytest.MonkeyPatch, after: dict, **result: object) -> tuple[dict, list[str]]:
    """One refresh in which the provider's writer leaves AFTER; the published row and the refresh's notes."""

    def hook(_result: ProviderPricingResult) -> list[str]:
        rows = [row for row in json.loads(path.read_text())["models"] if row["id"] != after["id"]]
        path.write_text(json.dumps({"models": [*rows, after]}))
        return []

    module = SimpleNamespace(MANIFEST_PATH=path, write_provider_manifest=hook)
    monkeypatch.setattr(refresh, "_import_provider", lambda _slug: module)
    fresh = ProviderPricingResult(slug="fake", source="api", prices={}, **result)  # type: ignore[arg-type]
    notes, failures = refresh._write_provider_manifests({"fake": fresh})
    assert failures == []
    return next(row for row in json.loads(path.read_text())["models"] if row["id"] == after["id"]), notes


def _manifest(tmp_path: Path, row: dict) -> Path:
    path = tmp_path / "fake.json"
    others = [{"id": f"x/other-{index}", "upstream_id": str(index)} for index in range(3)]
    path.write_text(json.dumps({"models": [*others, row]}))
    return path


@pytest.mark.parametrize("live", [_LIVE, {**_LIVE, "routable": True}])
def test_a_live_route_leaves_sale_only_at_its_third_failed_test_in_a_row(tmp_path, monkeypatch, live) -> None:
    path = _manifest(tmp_path, live)
    failed = {**live, **_FAILED}
    # One pass in between starts the count over.
    for outcome, expected in [
        (failed, {**live, CANARY_FAILURES_FIELD: 1}), (failed, {**live, CANARY_FAILURES_FIELD: 2}),
        (live, live),
        (failed, {**live, CANARY_FAILURES_FIELD: 1}), (failed, {**live, CANARY_FAILURES_FIELD: 2}),
        (failed, failed),
    ]:
        row, notes = _refresh_row(path, monkeypatch, outcome)
        assert row == expected
        count = expected.get(CANARY_FAILURES_FIELD)
        assert notes == ([f"fake: x/live failed its test {count} time(s) in a row; it leaves sale at 3"] if count else [])
    # Once off sale it needs a pass, which brings it back with a clean record.
    assert _refresh_row(path, monkeypatch, failed)[0] == failed
    assert _refresh_row(path, monkeypatch, live)[0] == live


@pytest.mark.parametrize("before, after, result", [
    ({**_LIVE, **_FAILED}, {}, {}),
    ({**_LIVE, "id": "x/not-listed-yet"}, {}, {}),
    ({**_LIVE, "routable": False, "routable_reason": "delisted-upstream"}, {}, {}),
    (_LIVE, {"upstream_id": "another-model"}, {}),
    (_LIVE, {"retirement_at": "2026-12-27T00:00:00Z"}, {}),
    (_LIVE, {"output_token_price_per_m": None}, {}),
    (_LIVE, {"routable_reason": "provider-access-unavailable"}, {}),
    (_LIVE, {}, {"broken_promises": frozenset({"x/live"})}),
], ids=["held", "new", "returning", "other-model", "new-retirement", "unpriced", "other-reason", "broken-promise"])
def test_only_a_proven_unchanged_route_gets_more_than_one_test(tmp_path, monkeypatch, before, after, result) -> None:
    path = _manifest(tmp_path, before)
    failed = {field: value for field, value in {**_LIVE, **_FAILED, **after}.items() if value is not None}
    assert _refresh_row(path, monkeypatch, failed, **result) == (failed, [])


def test_a_refused_refresh_neither_counts_nor_forgets_a_failure(tmp_path, monkeypatch) -> None:
    row = {**_LIVE, CANARY_FAILURES_FIELD: 2}
    path = _manifest(tmp_path, row)
    assert _refresh_row(path, monkeypatch, row) == (row, [])


def test_a_live_route_with_a_failure_on_record_is_tested_in_every_refresh(tmp_path) -> None:
    rows = [{"id": f"x/model-{index}"} for index in range(9)]
    rows[4][CANARY_FAILURES_FIELD] = 1  # type: ignore[assignment]
    rows[5] |= {CANARY_FAILURES_FIELD: 1, **_FAILED}  # type: ignore[operator]
    path = tmp_path / "models.json"
    path.write_text(json.dumps({"models": rows}))
    tested = [routable_models_to_recheck(path, {str(row["id"]) for row in rows}, limit=2,
                                         now=datetime(2026, 12, 26, hour, tzinfo=UTC)) for hour in range(4)]
    assert all("x/model-4" in models and "x/model-5" not in models and len(models) <= 3 for models in tested)
    assert len(frozenset().union(*tested)) == 8


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("failure", ["raise", "invalid_json", "empty", "missing"])
def test_manifest_failure_rolls_back_before_other_providers_continue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    existing: bool,
    failure: str,
) -> None:
    broken = tmp_path / "broken.json"
    healthy = tmp_path / "grok.json"
    original = b'{ "models": [{"id": "old"}] }\r\n'
    if existing:
        broken.write_bytes(original)

    def broken_hook(_result: ProviderPricingResult) -> list[str]:
        broken.write_text('{"models": []}' if failure == "empty" else '{"partial":')
        if failure == "raise":
            raise RuntimeError("secret-key must not appear in logs")
        if failure == "missing":
            broken.unlink()
        return ["this update must not be reported as successful"]

    def healthy_hook(_result: ProviderPricingResult) -> list[str]:
        healthy.write_text(json.dumps({"models": [{"id": "x-ai/grok-next"}]}))
        return ["grok updated"]

    modules = {
        "broken": SimpleNamespace(MANIFEST_PATH=broken, write_provider_manifest=broken_hook),
        "grok": SimpleNamespace(MANIFEST_PATH=healthy, write_provider_manifest=healthy_hook),
    }
    monkeypatch.setattr(refresh, "_import_provider", modules.__getitem__)
    results = {
        slug: ProviderPricingResult(slug=slug, source="api", prices={"model": ModelPrice(1, 2)})
        for slug in modules
    }

    notes, failures = refresh._write_provider_manifests(results)

    assert notes == ["grok updated"]
    assert len(failures) == 1
    assert failures[0][0] == "broken"
    assert failures[0][1].startswith("stage=manifest ")
    assert "secret-key" not in str(failures) + caplog.text
    assert healthy.exists()
    if existing:
        assert broken.read_bytes() == original
    else:
        assert not broken.exists()


@pytest.mark.parametrize("recoverable", [False, True])
def test_refresh_keeps_failed_provider_state_with_or_without_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recoverable: bool,
) -> None:
    manifest_dir = tmp_path / "provider_models"
    manifest_dir.mkdir()
    manifest = manifest_dir / "xiaomi.json"
    original = '{"models": [{"id": "xiaomi/old-model"}]}\n'
    manifest.write_text(original)
    snapshot_path = tmp_path / "snapshot.json"
    committed = {
        "models": [{
            "id": "xiaomi/old-model",
            "endpoints": [{
                "tr_provider_slug": "xiaomi",
                "pricing": {"prompt": "0.000001", "completion": "0.000002"},
            }],
        }] if recoverable else [],
    }
    snapshot_path.write_text(json.dumps(committed))

    def broken_hook(_result: ProviderPricingResult) -> None:
        manifest.write_text("partial")
        raise RuntimeError("writer failed")

    modules = {
        "xiaomi": SimpleNamespace(MANIFEST_PATH=manifest, write_provider_manifest=broken_hook),
        "grok": SimpleNamespace(),
    }
    results = {
        "grok": ProviderPricingResult(
            slug="grok", source="api", prices={"x-ai/grok-next": ModelPrice(3_000_000, 4_000_000)},
        ),
        "xiaomi": ProviderPricingResult(
            slug="xiaomi", source="api", prices={"xiaomi/old-model": ModelPrice(50, 60)},
        ),
    }
    monkeypatch.setattr(refresh, "SNAPSHOT_PATH", snapshot_path)
    monkeypatch.setattr(refresh, "PROVIDER_MANIFEST_DIR", manifest_dir)
    # refresh.main snapshots and may restore PARSERS_DIR; never let it touch
    # the repository's parsers while other tests read them in parallel.
    parsers_dir = tmp_path / "parsers"
    parsers_dir.mkdir()
    monkeypatch.setattr(refresh, "PARSERS_DIR", parsers_dir)
    monkeypatch.setattr(refresh, "PROVIDER_SLUGS", tuple(modules))
    monkeypatch.setattr(refresh, "_import_provider", modules.__getitem__)
    monkeypatch.setattr(refresh, "_read_existing_snapshot", lambda: committed)
    monkeypatch.setattr(refresh, "_fetch_all_providers", lambda: (results, []))
    monkeypatch.setattr(refresh, "_new_parser_requirements", lambda *_args: {})
    monkeypatch.setattr(refresh, "configure_runtime_required_models", lambda _requirements: None)
    monkeypatch.setattr(refresh, "build_openrouter_snapshot", lambda: {
        "models": [{"id": model_id, "endpoints": []} for model_id in (
            "x-ai/grok-next", "xiaomi/old-model",
        )],
    })

    status = refresh.main([])

    assert manifest.read_text() == original
    assert status == 0
    models = {row["id"]: row for row in json.loads(snapshot_path.read_text())["models"]}
    assert models["x-ai/grok-next"]["pricing"]["prompt"] == "0.000003"
    if not recoverable:
        assert "xiaomi" not in results
        assert "xiaomi/old-model" not in models
        return
    assert results["xiaomi"].source == "stale_snapshot"
    assert models["xiaomi/old-model"]["endpoints"] == committed["models"][0]["endpoints"]


def test_rollback_failure_aborts_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = tmp_path / "manifest.json"
    manifest.write_text('{"models": [{"id": "old"}]}')

    def hook(_result: ProviderPricingResult) -> None:
        manifest.unlink()
        manifest.mkdir()
        raise RuntimeError("write failed")

    module = SimpleNamespace(MANIFEST_PATH=manifest, write_provider_manifest=hook)
    monkeypatch.setattr(refresh, "_import_provider", lambda _slug: module)
    with pytest.raises(IsADirectoryError):
        refresh._write_provider_manifests({
            "broken": ProviderPricingResult(slug="broken", source="api", prices={}),
        })
