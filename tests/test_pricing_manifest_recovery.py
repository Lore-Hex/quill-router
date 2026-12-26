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
    apply_canary_results,
    keep_routes_until_repeated_failure,
    models_requiring_canary,
    proven_canary_holds,
    routable_models_to_recheck,
    set_manifest_canary_state,
    write_discovered_chat_manifest,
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
    ({"id": "x/live", "upstream_id": "live"}, {"input_token_price_per_m": None, "output_token_price_per_m": None}, {}),
    (_LIVE, {"routable_reason": "provider-access-unavailable"}, {}),
    (_LIVE, {}, {"broken_promises": frozenset({"x/live"})}),
], ids=["held", "new", "returning", "other-model", "new-retirement", "unpriced", "never-priced", "other-reason", "broken-promise"])
def test_only_a_proven_unchanged_route_gets_more_than_one_test(tmp_path, monkeypatch, before, after, result) -> None:
    path = _manifest(tmp_path, before)
    failed = {field: value for field, value in {**_LIVE, **_FAILED, **after}.items() if value is not None}
    assert _refresh_row(path, monkeypatch, failed, **result) == (failed, [])


def _refreshes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, live: int, account_wide: bool = False):
    """A provider with LIVE models on sale, m0, m1, ..., and a function that runs one refresh of it
    through the shared writer. OUTCOMES says what became of each model: True passed its test, False
    failed it, None was not tested, and a model left out was not listed."""
    path = tmp_path / "fake.json"
    path.write_text(json.dumps({"models": [
        {"id": f"m{index}", "upstream_id": f"m{index}", "input_token_price_per_m": 1, "output_token_price_per_m": 2}
        for index in range(live)
    ]}))

    def run(*outcomes: bool | None, prices: dict[str, int] | None = None, broken: tuple[str, ...] = ()) -> dict[str, object]:
        listed = {f"m{index}": outcome for index, outcome in enumerate(outcomes)}

        def hook(result: ProviderPricingResult) -> list[str]:
            rows: dict[str, dict] = {model: {"id": model, "upstream_id": model} for model in listed}
            if not account_wide:
                apply_canary_results(
                    rows, checked_model_ids={model for model, outcome in listed.items() if outcome is not None},
                    healthy_model_ids={model for model, outcome in listed.items() if outcome})
            notes = write_discovered_chat_manifest(result, manifest_path=path, discovered_rows=rows, source_url="https://x")
            if account_wide:
                set_manifest_canary_state(path, healthy=bool(outcomes[0]))
            return notes

        module = SimpleNamespace(MANIFEST_PATH=path, write_provider_manifest=hook)
        monkeypatch.setattr(refresh, "_import_provider", lambda _slug: module)
        fresh = ProviderPricingResult(
            slug="fake", source="api", broken_promises=frozenset(broken),
            prices={model: ModelPrice((prices or {}).get(model, 1), 2) for model in listed})
        assert refresh._write_provider_manifests({"fake": fresh})[1] == []
        return {row["id"]: "off sale" if row.get("routable") is False else row.get(CANARY_FAILURES_FIELD, 0)
                for row in json.loads(path.read_text())["models"]}

    return run


def test_a_pass_starts_a_sole_model_over_and_its_third_failure_in_a_row_ends_its_sale(tmp_path, monkeypatch) -> None:
    run = _refreshes(tmp_path, monkeypatch, live=1)
    outcomes = [False, False, True, True, False, False, False, True]
    assert [run(outcome)["m0"] for outcome in outcomes] == [1, 2, 0, 0, 1, 2, "off sale", 0]


def test_one_test_for_the_whole_account_counts_for_all_its_models(tmp_path, monkeypatch) -> None:
    run = _refreshes(tmp_path, monkeypatch, live=3, account_wide=True)
    seen = [set(run(outcome, None, None).values()) for outcome in (False, False, True, False, False, False, True)]
    assert seen == [{1}, {2}, {0}, {1}, {2}, {"off sale"}, {0}]


def test_a_refresh_that_does_not_test_a_route_leaves_its_count_alone(tmp_path, monkeypatch) -> None:
    run = _refreshes(tmp_path, monkeypatch, live=3)
    assert run(True, True, False)["m2"] == 1
    # Another model's price changes meanwhile; then the feed leaves this one out once.
    assert run(None, None, None, prices={"m0": 7})["m2"] == 1
    assert run(None, None, prices={"m0": 8})["m2"] == 1
    assert run(True, True, False)["m2"] == 2


def test_first_failures_do_not_stop_another_models_third(tmp_path, monkeypatch) -> None:
    run = _refreshes(tmp_path, monkeypatch, live=4)
    run(False, True, True, True)
    run(False, True, True, True)
    # Two of four failed now, which would be too many to end the sale of at once.
    assert run(False, False, True, True) == {"m0": "off sale", "m1": 1, "m2": 0, "m3": 0}


def test_a_broken_promise_ends_the_sale_at_once_whatever_else_fails(tmp_path, monkeypatch) -> None:
    run = _refreshes(tmp_path, monkeypatch, live=3)
    assert run(False, False, True, broken=("m0",)) == {"m0": "off sale", "m1": 1, "m2": 0}
    run = _refreshes(tmp_path, monkeypatch, live=2)
    assert run(False, False, broken=("m0", "m1")) == {"m0": "off sale", "m1": "off sale"}


def test_a_route_kept_on_sale_takes_the_new_price(tmp_path, monkeypatch) -> None:
    run = _refreshes(tmp_path, monkeypatch, live=1)
    assert run(False, prices={"m0": 5}) == {"m0": 1}
    assert json.loads((tmp_path / "fake.json").read_text())["models"][0]["input_token_price_per_m"] == 5


@pytest.mark.parametrize("price", [
    {"price_tiers": "bad"}, {"price_tiers": [123]}, {"price_tiers": 42},
    {"input_token_price_per_m": 0, "output_token_price_per_m": 0},
    {"input_token_price_per_m": -1, "output_token_price_per_m": ""},
    {"input_token_price_per_m": None, "fixed_output_price_microdollars": {"1k": 0}},
    {"input_token_price_per_m": None, "fixed_output_price_microdollars": "bad"},
])
def test_a_failing_route_without_a_real_price_is_not_kept(price) -> None:
    assert keep_routes_until_repeated_failure([_LIVE], [{**_LIVE, **_FAILED, **price}]) == {}


@pytest.mark.parametrize("change", [{"upstream_id": "mangled"}, {"input_token_price_per_m": None}, {}])
def test_only_failures_of_the_same_priced_offer_are_proof_for_the_prune_guard(change) -> None:
    before = {**_LIVE, CANARY_FAILURES_FIELD: 2}
    assert proven_canary_holds([before], [{**before, **_FAILED, **change}]) == (set() if change else {"x/live"})


def test_a_public_databricks_refresh_leaves_the_count_alone(tmp_path, monkeypatch) -> None:
    from scripts.pricing.providers import databricks

    path = tmp_path / "databricks.json"
    path.write_text(json.dumps({"models": [{**_LIVE, CANARY_FAILURES_FIELD: 2}]}))
    monkeypatch.setattr(databricks, "MANIFEST_PATH", path)
    monkeypatch.setattr(databricks, "_DISCOVERED_MANIFEST_ROWS",
                        {"x/live": {"id": "x/live", "upstream_id": "live", "routable": True}})
    monkeypatch.setattr(databricks, "_LIVE_CANARY_CHECKED_MODEL_IDS", set())
    monkeypatch.delenv("DATABRICKS_TOKEN", raising=False)
    monkeypatch.delenv("DATABRICKS_HOST", raising=False)
    result = ProviderPricingResult(slug="databricks", source="api", prices={"x/live": ModelPrice(1, 2)})
    databricks.write_provider_manifest(result)
    assert json.loads(path.read_text())["models"][0][CANARY_FAILURES_FIELD] == 2
    monkeypatch.setattr(databricks, "_LIVE_CANARY_CHECKED_MODEL_IDS", {"x/live"})
    databricks.write_provider_manifest(result)
    assert CANARY_FAILURES_FIELD not in json.loads(path.read_text())["models"][0]
    # Nor does an untested refresh lift the hold of a failed test; a passed test does.
    path.write_text(json.dumps({"models": [{**_LIVE, **_FAILED}]}))
    monkeypatch.setattr(databricks, "_LIVE_CANARY_CHECKED_MODEL_IDS", set())
    databricks.write_provider_manifest(result)
    assert json.loads(path.read_text())["models"][0]["routable_reason"] == "provider-canary-failed"
    monkeypatch.setattr(databricks, "_LIVE_CANARY_CHECKED_MODEL_IDS", {"x/live"})
    databricks.write_provider_manifest(result)
    assert json.loads(path.read_text())["models"][0].get("routable") is not False


@pytest.mark.parametrize("healthy", [True, False])
def test_a_refused_engy_refresh_leaves_the_old_rows_alone(tmp_path, monkeypatch, healthy) -> None:
    from scripts.pricing.providers import engy

    # Two of three models are gone from the list for the second time: the guard refuses that.
    rows = [{**_LIVE, "id": f"m{i}", CANARY_FAILURES_FIELD: 2, **({"missing_since": "2026-01-01"} if i else {})}
            for i in range(3)]
    path = tmp_path / "engy.json"
    path.write_text(json.dumps({"models": rows}))
    monkeypatch.setattr(engy, "MANIFEST_PATH", path)
    monkeypatch.setattr(engy, "_DISCOVERED_MANIFEST_ROWS", {"m0": {"id": "m0", "upstream_id": "live"}})
    monkeypatch.setattr(engy, "_LIVE_CANARY_OK", healthy)
    notes = engy.write_provider_manifest(ProviderPricingResult(slug="engy", source="api", prices={"m0": ModelPrice(1, 2)}))
    assert notes == ["engy: kept old manifest (mass-prune guard)"]
    assert json.loads(path.read_text())["models"] == rows


def test_decision_models_the_list_leaves_out_do_not_fail_with_the_listed_one(tmp_path, monkeypatch) -> None:
    from scripts.pricing.providers._system1models import System1Catalog

    adapter = System1Catalog("eu")
    path = tmp_path / "s1.json"
    old = [{**_LIVE, "id": f"m{i}", "model_type": "decision", "output_token_price_per_m": 0} for i in range(4)]
    path.write_text(json.dumps({"models": old}))
    monkeypatch.setattr(adapter, "manifest_path", path)
    adapter.rows = {"m0": {"id": "m0", "upstream_id": "live", "decision_contract_hold": None, **_FAILED}}
    adapter.write_provider_manifest(ProviderPricingResult(slug="fake", source="api", prices={"m0": ModelPrice(1, 0)}))
    after = json.loads(path.read_text())["models"]
    assert [row["id"] for row in after if row.get("routable_reason") == "provider-canary-failed"] == ["m0"]


def test_a_malformed_row_does_not_stop_the_count() -> None:
    after = [{"id": ["malformed"], **_FAILED}, "no row", {**_LIVE, **_FAILED}]
    assert keep_routes_until_repeated_failure([_LIVE], after) == {"x/live": 1}


def test_an_old_settlement_price_does_not_stop_a_later_hold() -> None:
    # s1-pro was held at 38,000, came back at 80,000, and fails again.
    old = {"input_token_price_per_m": 38_000, "output_token_price_per_m": 0}
    now = {"input_token_price_per_m": 80_000, "output_token_price_per_m": 0}
    failed = {**_LIVE, **now, **_FAILED, "settlement_prices": now}
    after = [dict(failed)]
    assert keep_routes_until_repeated_failure([{**_LIVE, **now, "settlement_prices": old}], after) == {"x/live": 1}
    assert after == [{**_LIVE, **now, CANARY_FAILURES_FIELD: 1}]
    # At the third failure the row has no older settlement price to be compared with.
    third = [dict(failed)]
    assert keep_routes_until_repeated_failure([{**_LIVE, **now, CANARY_FAILURES_FIELD: 2}], third) == {}
    assert third == [failed]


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
