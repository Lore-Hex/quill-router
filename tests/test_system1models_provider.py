from __future__ import annotations

import copy
import json
from pathlib import Path

import httpx
import pytest

from scripts.pricing.base import ProviderPricingResult
from scripts.pricing.providers._system1models import System1Catalog


@pytest.fixture(autouse=True)
def pauses(monkeypatch):
    """The pauses between test requests to a busy model, recorded and not waited for."""
    from scripts.pricing.providers import _system1models

    waited: list[float] = []
    monkeypatch.setattr(_system1models, "_sleep", waited.append)
    return waited


@pytest.fixture
def served_system1(monkeypatch):
    from tests.fixture_routes import serve_on_fixture_route
    from trusted_router.catalog_data import Model

    # Product rules must not block hourly discovery when a vendor delists a model.
    for slug in ("decisionmodelsio", "decisionmodelsio-eu"):
        model_id = f"{slug}/s1-fixture"
        model = Model(
            id=model_id,
            name="System1 fixture",
            provider=slug,
            context_length=0,
            supports_chat=False,
            supports_decide=True,
            byok_available=False,
        )
        serve_on_fixture_route(
            monkeypatch,
            model_id,
            slug,
            author=slug,
            model=model,
            upstream_id="s1-fixture",
            completion_price_microdollars_per_million_tokens=0,
        )


def catalog(*models: str) -> dict:
    return {
        "data": [
            {
                "id": model,
                "name": model,
                "status": "available",
                "tier_availability": {"eu": True, "global": True},
                "modalities": ["text"],
                "question_types": ["noul", "choice", "score"],
                "prices": {
                    "unit": "per_million_input_tokens",
                    "output_tokens": "free",
                    "USD": {"eu": "0.034", "global": "0.025"},
                    "EUR": {"eu": "0.030", "global": "0.022"},
                },
            }
            for model in models
        ]
    }


@pytest.mark.parametrize(
    "tier,slug,cost", [("global", "decisionmodelsio", 25_000), ("eu", "decisionmodelsio-eu", 34_000)]
)
def test_discovery_uses_exact_regional_usd_not_eur(tier, slug, cost):
    adapter = System1Catalog(tier)
    prices, rows = adapter.discover(catalog("s1-fast", "s1-future"))
    assert set(prices) == {f"{slug}/s1-fast", f"{slug}/s1-future"}
    for model, price in prices.items():
        assert price.prompt_micro_per_m == cost
        assert price.completion_micro_per_m == 0
        assert rows[model]["endpoints"] == ["decide"]
        assert rows[model]["model_type"] == "decision"
        assert rows[model]["display_name"] == f"Decision Models {rows[model]['upstream_id']} ({tier.upper()})"
        assert "chat/completions" not in rows[model]["endpoints"]


@pytest.mark.parametrize(
    "change",
    [
        "missing_usd",
        "wrong_unit",
        "output_billed",
        "negative",
        "nan",
        "zero",
        "precision",
        "float",
        "duplicate",
        "empty",
        "unsupported_question",
        "bad_availability",
        "bad_question_types",
    ],
)
def test_ambiguous_catalog_and_prices_fail_closed(tmp_path, change):
    # s1-other could be read and sold, so nothing but the refusal of the one we
    # publish stops this refresh.
    adapter = unpublished("eu", tmp_path)
    adapter.manifest_path.write_text(json.dumps({"models": [{"id": "decisionmodelsio-eu/s1-fast"}]}))
    payload = catalog("s1-fast", "s1-other")
    row = payload["data"][0]
    rates = row["prices"]
    if change == "missing_usd":
        del rates["USD"]
    elif change == "wrong_unit":
        rates["unit"] = "per_token"
    elif change == "output_billed":
        rates["output_tokens"] = "0.01"
    elif change in {"negative", "nan", "zero", "precision", "float"}:
        rates["USD"]["eu"] = {
            "negative": "-1",
            "nan": "NaN",
            "zero": "0",
            "precision": "0.0000001",
            "float": 0.034,
        }[change]
    elif change == "duplicate":
        payload["data"].append(copy.deepcopy(row))
    elif change == "empty":
        payload["data"] = []
    elif change == "unsupported_question":
        row["question_types"] = ["chat"]
    elif change == "bad_availability":
        row["tier_availability"] = None
    elif change == "bad_question_types":
        row["question_types"] = [{}]
    reason = {
        "duplicate": "invalid or duplicate model ID",
        "empty": "no available priced decision models",
        "unsupported_question": "s1-fast has an unsupported decision contract",
        "bad_question_types": "s1-fast has an unsupported decision contract",
        "bad_availability": "s1-fast has no regional availability declaration",
    }.get(change, "s1-fast has no exact USD/eu price")
    with pytest.raises(RuntimeError, match=reason):
        adapter.discover(payload)


def test_october_catalog_additions_do_not_freeze_supported_routes():
    payload = catalog("s1-fast", "s1-fast-2", "s1-pro-2", "quyet-1-large", "s1-vision-2", "s1-llm-auto-router")
    by_id = {row["id"]: row for row in payload["data"]}
    by_id["s1-fast-2"]["max_input_tokens"] = 8192
    by_id["s1-vision-2"]["modalities"] = ["text", "image"]
    by_id["s1-vision-2"]["prices"]["image_requests"] = {
        "applies_to": "requests_with_image", "unit": "per_million_input_tokens",
        "output_tokens": "free", "USD": {"eu": "0.228", "global": "0.217"},
    }
    by_id["s1-llm-auto-router"]["fixed_questions"] = {"category": "choice"}
    prices, rows = System1Catalog("eu").discover(payload)
    assert len(prices) == len(rows) == 6
    assert rows["decisionmodelsio-eu/s1-fast-2"]["context_length"] == 8192
    for native in ("s1-fast", "s1-fast-2", "s1-pro-2", "quyet-1-large"):
        assert rows[f"decisionmodelsio-eu/{native}"]["decision_contract_hold"] is None
    for native, reason in (
        ("s1-vision-2", "decision-image-pricing-unsupported"),
        ("s1-llm-auto-router", "decision-fixed-questions-unsupported"),
    ):
        row = rows[f"decisionmodelsio-eu/{native}"]
        assert row["routable"] is False and row["routable_reason"] == reason
        assert "example_input" not in row["documentation"]
    assert rows["decisionmodelsio-eu/s1-vision-2"]["decision_image_input_price_per_m"] == 228_000


@pytest.mark.parametrize("tier", ["eu", "global"])
def test_dotted_version_ids_do_not_freeze_the_catalog(tier):
    # reax-1.2 and reax-1.3 (November 2026) were rejected as invalid IDs, which
    # rejected the whole catalog and froze both manifests from 2026-10-26
    # until the 14-day route deadline (Sentry QUILL-ROUTER-F6/F7).
    slug = "decisionmodelsio-eu" if tier == "eu" else "decisionmodelsio"
    prices, rows = System1Catalog(tier).discover(catalog("s1-fast", "reax-1.2", "reax-1.2-20261022", "reax-1.3"))
    assert rows[f"{slug}/s1-fast"]["decision_contract_hold"] is None
    for native in ("reax-1.2", "reax-1.2-20261022", "reax-1.3"):
        row = rows[f"{slug}/{native}"]
        assert row["upstream_id"] == native
        assert row["decision_contract_hold"] is None and "routable_reason" not in row


@pytest.mark.parametrize("tier", ["eu", "global"])
@pytest.mark.parametrize(
    "native,name",
    [
        ("another-lab/decision-4b", "another-lab-decision-4b"),
        ("PixilabAI/Blink-v0.3-26B_A4B-NVFP4", "pixilabai-blink-v0.3-26b-a4b-nvfp4"),
        ("Reax-1.2", "reax-1.2"),
    ],
)
def test_a_hugging_face_name_is_sold_under_an_id_with_one_slash(tier, native, name, tmp_path):
    slug = "decisionmodelsio-eu" if tier == "eu" else "decisionmodelsio"
    prices, rows = unpublished(tier, tmp_path).discover(catalog("s1-fast", native))
    row = rows[f"{slug}/{name}"]
    assert set(prices) == set(rows) == {f"{slug}/s1-fast", f"{slug}/{name}"}
    # The provider is asked for its own spelling, ours is only the address.
    assert row["upstream_id"] == native and row["decision_contract_hold"] is None
    assert json.loads(row["documentation"]["example_input"])["model"] == f"{slug}/{name}"


@pytest.mark.parametrize("plain_first", [True, False])
def test_a_new_name_that_two_models_could_have_goes_to_the_plain_one(plain_first, tmp_path, caplog):
    adapter = unpublished("eu", tmp_path)
    natives = ["lab-decision-4b", "Lab/Decision-4B"][:: 1 if plain_first else -1]
    _, rows = adapter.discover(catalog("s1-fast", *natives))
    assert rows["decisionmodelsio-eu/lab-decision-4b"]["upstream_id"] == "lab-decision-4b"
    assert "the name decisionmodelsio-eu/lab-decision-4b is not free for 'Lab/Decision-4B'" in caplog.text
    # With no plain one there is nothing to choose by, so neither is sold.
    _, rows = adapter.discover(catalog("s1-fast", "Lab/Decision-4B", "lab/decision_4b"))
    assert set(rows) == {"decisionmodelsio-eu/s1-fast"}
    # A model that is not offered does not stand in the way of one that is.
    payload = catalog("s1-fast", *natives)
    next(row for row in payload["data"] if row["id"] == "lab-decision-4b")["status"] = "retired"
    _, rows = adapter.discover(payload)
    assert rows["decisionmodelsio-eu/lab-decision-4b"]["upstream_id"] == "Lab/Decision-4B"


def test_a_listed_model_keeps_its_name_and_its_customers(monkeypatch, tmp_path):
    from scripts.pricing.providers import _system1models

    adapter = unpublished("eu", tmp_path)
    monkeypatch.setenv(adapter.key_env, "test")
    monkeypatch.setattr(adapter, "probe", lambda *_a: True)
    name = "decisionmodelsio-eu/lab-decision-4b"

    def refresh_with(payload: dict) -> dict:
        monkeypatch.setattr(_system1models, "fetch_json", lambda *_a: payload)
        adapter.write_provider_manifest(adapter.fetch())
        rows = json.loads(adapter.manifest_path.read_text())["models"]
        return next(row for row in rows if row["id"] == name)

    others = ("s1-fast", "s1-pro")
    assert refresh_with(catalog(*others, "Lab/Decision-4B"))["upstream_id"] == "Lab/Decision-4B"
    # A plain twin appears, and the listed one has a new price.
    payload = catalog(*others, "lab-decision-4b", "Lab/Decision-4B", "lab/decision_4b")
    payload["data"][3]["prices"]["USD"]["eu"] = "0.05"
    row = refresh_with(payload)
    assert (row["upstream_id"], row["input_token_price_per_m"]) == ("Lab/Decision-4B", 50_000)
    # Spelled anew only, it is another model: the listed one is delisted first.
    payload = catalog(*others, "lab/decision-4b")
    row = refresh_with(payload)
    assert (row["upstream_id"], row["routable"]) == ("Lab/Decision-4B", True) and row["missing_since"]
    row = refresh_with(payload)
    assert (row["upstream_id"], row["routable_reason"]) == ("Lab/Decision-4B", "delisted-upstream")
    row = refresh_with(payload)
    assert (row["upstream_id"], row["routable"]) == ("lab/decision-4b", True)


@pytest.mark.parametrize(
    "native",
    ["a/b/c", "/reax", "reax/", "reax..1", ".reax", "reax.", "reax 1", "réax", "r" * 129, "", "https://example.com/model"],
)
@pytest.mark.parametrize("tier", ["eu", "global"])
def test_an_id_we_do_not_publish_costs_only_that_model(tier, native, caplog):
    # One paused model with a slash in its ID stopped both price lists from
    # 2026-12-16 to 2026-12-23.
    slug = "decisionmodelsio-eu" if tier == "eu" else "decisionmodelsio"
    prices, rows = System1Catalog(tier).discover(catalog(native, "s1-fast"))
    assert set(prices) == set(rows) == {f"{slug}/s1-fast"}
    assert f"unsupported model ID {native!r}"[:120] in caplog.text


@pytest.mark.parametrize("row", [None, "s1-pro", {}, {"id": None}, {"id": 7}, "repeat", "repeat_slash"])
def test_a_catalog_that_is_not_a_list_of_distinct_models_fails_closed(row):
    payload = catalog("s1-fast", "another-lab/decision-4b")
    if row in ("repeat", "repeat_slash"):
        row = copy.deepcopy(payload["data"][row == "repeat_slash"])
    payload["data"].append(row)
    with pytest.raises(RuntimeError, match="invalid or duplicate model ID"):
        System1Catalog("eu").discover(payload)


def free_launch(payload: dict, native: str) -> dict:
    row = next(row for row in payload["data"] if row["id"] == native)
    row["prices"].update(
        price_version="REAX14-LAUNCH-FREE",
        launch_pricing=True,
        USD={"eu": "0", "global": "0"},
        EUR={"eu": "0", "global": "0"},
    )
    return row


def unpublished(tier: str, tmp_path: Path) -> System1Catalog:
    """An adapter whose committed manifest is empty, independent of repo data."""
    adapter = System1Catalog(tier)
    adapter.manifest_path = tmp_path / f"{adapter.slug}.json"
    return adapter


@pytest.mark.parametrize("tier", ["eu", "global"])
def test_free_launch_model_is_skipped_without_freezing_the_catalog(tier, tmp_path, caplog):
    # reax-1.4 (December 2026) launched at USD "0" with launch_pricing: true.
    # Rejecting it as a nonpositive rate rejected the whole catalog and froze
    # both manifests toward the 14-day route deadline (Sentry QUILL-ROUTER-F6).
    # A $0 tariff must never be routed or billed, so only that model is left out.
    slug = "decisionmodelsio-eu" if tier == "eu" else "decisionmodelsio"
    payload = catalog("s1-fast", "reax-1.3", "reax-1.4")
    free_launch(payload, "reax-1.4")["prices"]["price_version"] = "V1\n::error::from the catalog"
    with caplog.at_level("WARNING"):
        prices, rows = unpublished(tier, tmp_path).discover(payload)
    assert set(prices) == set(rows) == {f"{slug}/s1-fast", f"{slug}/reax-1.3"}
    assert "reax-1.4" in caplog.text and "free launch tariff" in caplog.text
    # The refresh log is public, and a line that starts with :: is a command there.
    assert all("\n" not in message for message in caplog.messages)


def test_free_launch_tariff_is_judged_per_tier(tmp_path):
    payload = catalog("s1-fast", "reax-1.4")
    free_launch(payload, "reax-1.4")["prices"]["USD"]["global"] = "0.02"
    eu, _ = unpublished("eu", tmp_path).discover(payload)
    global_prices, global_rows = unpublished("global", tmp_path).discover(payload)
    assert set(eu) == {"decisionmodelsio-eu/s1-fast"}
    assert global_prices["decisionmodelsio/reax-1.4"].prompt_micro_per_m == 20_000
    assert global_rows["decisionmodelsio/reax-1.4"]["decision_contract_hold"] is None


@pytest.mark.parametrize("tier", ["eu", "global"])
def test_launch_model_with_a_positive_price_is_discovered_normally(tier, tmp_path):
    # A positive rate (launch flag or not) goes through every other
    # discovery check and is published, for its test request to decide.
    slug = "decisionmodelsio-eu" if tier == "eu" else "decisionmodelsio"
    payload = catalog("s1-fast", "reax-1.4")
    row = free_launch(payload, "reax-1.4")
    row["prices"].update(USD={"eu": "0.03", "global": "0.025"})
    row["max_input_tokens"] = 28672
    prices, rows = unpublished(tier, tmp_path).discover(payload)
    assert prices[f"{slug}/reax-1.4"].prompt_micro_per_m == (30_000 if tier == "eu" else 25_000)
    reax = rows[f"{slug}/reax-1.4"]
    assert reax["context_length"] == 28672
    assert reax["decision_contract_hold"] is None and "routable_reason" not in reax


@pytest.mark.parametrize(
    "change,error",
    [
        ("no_launch_flag", "no exact USD/eu price"),
        ("launch_flag_string", "no exact USD/eu price"),
        ("negative", "no exact USD/eu price"),
        ("non_decimal", "no exact USD/eu price"),
        ("float_zero", "no exact USD/eu price"),
        ("wrong_unit", "no exact USD/eu price"),
        ("output_billed", "no exact USD/eu price"),
        ("missing_tier", "no exact USD/eu price"),
        ("image_tariff_malformed", "no exact USD/eu price"),
        ("image_tariff_free", "no exact USD/eu price"),
        ("image_condition", "no exact USD/eu price"),
        ("audio_modality", "unsupported decision contract"),
        ("chat_question_type", "unsupported decision contract"),
        ("non_string_question_type", "unsupported decision contract"),
        ("negative_token_limit", "invalid input-token limit"),
        ("bool_token_limit", "invalid input-token limit"),
        ("no_availability", "no regional availability declaration"),
    ],
)
def test_a_model_we_cannot_read_is_left_out_or_holds_the_provider(tmp_path, caplog, change, error):
    # One we never published is left out and named, and the others keep their
    # prices. One we publish must not vanish, so it still holds the provider. A
    # free launch passes the same checks, so it cannot smuggle in a broken
    # contract.
    payload = catalog("s1-fast", "reax-1.4")
    row = free_launch(payload, "reax-1.4")
    rates = row["prices"]
    image = {
        "applies_to": "requests_with_image",
        "unit": "per_million_input_tokens",
        "output_tokens": "free",
        "USD": {"eu": "0.2", "global": "0.2"},
    }
    if change == "no_launch_flag":
        del rates["launch_pricing"]
    elif change == "launch_flag_string":
        rates["launch_pricing"] = "true"
    elif change == "negative":
        rates["USD"]["eu"] = "-0"
    elif change == "non_decimal":
        rates["USD"]["eu"] = "free"
    elif change == "float_zero":
        rates["USD"]["eu"] = 0
    elif change == "wrong_unit":
        rates["unit"] = "per_request"
    elif change == "output_billed":
        rates["output_tokens"] = "0"
    elif change == "missing_tier":
        del rates["USD"]["eu"]
    elif change == "image_tariff_malformed":
        rates["image_requests"] = {**image, "USD": {"eu": "lots"}}
    elif change == "image_tariff_free":
        rates["image_requests"] = {**image, "USD": {"eu": "0"}}
    elif change == "image_condition":
        rates["image_requests"] = {**image, "applies_to": "always"}
    elif change == "audio_modality":
        row["modalities"] = ["audio"]
    elif change == "chat_question_type":
        row["question_types"] = ["chat"]
    elif change == "non_string_question_type":
        row["question_types"] = [{}]
    elif change == "negative_token_limit":
        row["max_input_tokens"] = -1
    elif change == "bool_token_limit":
        row["max_input_tokens"] = True
    elif change == "no_availability":
        del row["tier_availability"]
    adapter = unpublished("eu", tmp_path)
    prices, rows = adapter.discover(payload)
    assert set(prices) == set(rows) == {"decisionmodelsio-eu/s1-fast"}
    assert "skipping one model: reax-1.4 has" in caplog.text and error in caplog.text

    adapter.manifest_path.write_text(json.dumps({"models": [{"id": "decisionmodelsio-eu/reax-1.4"}]}))
    with pytest.raises(RuntimeError, match=f"reax-1.4 has (an )?{error}"):
        adapter.discover(payload)


def test_catalog_of_only_free_launch_models_still_fails_closed(tmp_path):
    payload = catalog("reax-1.4")
    free_launch(payload, "reax-1.4")
    with pytest.raises(RuntimeError, match="no available priced decision models"):
        unpublished("eu", tmp_path).discover(payload)


def refresh(adapter: System1Catalog) -> None:
    adapter.write_provider_manifest(adapter.fetch())


def runtime_endpoints(monkeypatch, tmp_path) -> dict[str, int]:
    """Active and held settlement endpoints the gateway would load, by model."""
    from trusted_router import catalog_ingest

    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)
    _, active = catalog_ingest._supplemental_provider_models_and_endpoints()
    _, held = catalog_ingest._supplemental_provider_models_and_endpoints(held_decisions_only=True)
    return {
        endpoint.model_id: endpoint.prompt_price_microdollars_per_million_tokens
        for endpoint in [*active.values(), *held.values()]
    }


@pytest.mark.parametrize("tier", ["eu", "global"])
@pytest.mark.parametrize("free", [["s1-fast"], ["s1-fast", "s1-pro"]])
def test_published_model_turning_free_holds_the_provider_on_every_refresh(
    monkeypatch, tmp_path, tier, free
):
    # Skipping a model we already publish would look like a delisting: the
    # manifest writer keeps its old paid route on the first miss (and the
    # mass-prune guard keeps doing so when most models go free), with a
    # renewed manifest deadline. Holding the provider instead leaves the
    # committed manifest untouched, so route freshness expires it.
    from scripts.pricing.providers import _system1models

    adapter = unpublished(tier, tmp_path)
    payload = catalog("s1-fast", "s1-pro", "s1-fast-2")
    monkeypatch.setenv(adapter.key_env, "test")
    monkeypatch.setattr(_system1models, "fetch_json", lambda *_a: payload)
    monkeypatch.setattr(adapter, "probe", lambda *_a: True)
    refresh(adapter)
    committed = adapter.manifest_path.read_bytes()
    before = runtime_endpoints(monkeypatch, tmp_path)
    assert set(before) == {f"{adapter.slug}/{native}" for native in ("s1-fast", "s1-pro", "s1-fast-2")}
    for native in free:
        free_launch(payload, native)
    for _ in range(3):
        with pytest.raises(RuntimeError, match="published model s1-fast now has a free launch"):
            refresh(adapter)
        assert adapter.manifest_path.read_bytes() == committed
    with pytest.raises(RuntimeError, match="fetch must succeed"):
        adapter.write_provider_manifest(
            ProviderPricingResult(slug=adapter.slug, prices={}, source="api")
        )
    assert adapter.manifest_path.read_bytes() == committed


@pytest.mark.parametrize("tier", ["eu", "global"])
def test_unpublished_free_models_never_reach_runtime_across_refreshes(monkeypatch, tmp_path, tier):
    # A majority-free catalog of never-published models: each refresh
    # publishes only the priced model, and the free ones get no active or
    # settlement endpoint until they carry a positive price.
    from scripts.pricing.providers import _system1models

    adapter = unpublished(tier, tmp_path)
    payload = catalog("s1-fast", "s1-pro-9", "s1-fast-9")
    monkeypatch.setenv(adapter.key_env, "test")
    monkeypatch.setattr(_system1models, "fetch_json", lambda *_a: payload)
    monkeypatch.setattr(adapter, "probe", lambda *_a: True)
    for native in ("s1-pro-9", "s1-fast-9"):
        free_launch(payload, native)
    for _ in range(3):
        refresh(adapter)
        models = json.loads(adapter.manifest_path.read_text())["models"]
        assert [row["id"] for row in models] == [f"{adapter.slug}/s1-fast"]
        assert set(runtime_endpoints(monkeypatch, tmp_path)) == {f"{adapter.slug}/s1-fast"}
    by_id = {row["id"]: row for row in payload["data"]}
    by_id["s1-pro-9"]["prices"]["USD"] = {"eu": "0.05", "global": "0.04"}
    refresh(adapter)
    endpoints = runtime_endpoints(monkeypatch, tmp_path)
    assert set(endpoints) == {f"{adapter.slug}/s1-fast", f"{adapter.slug}/s1-pro-9"}
    assert endpoints[f"{adapter.slug}/s1-pro-9"] > 0


def test_unreadable_committed_manifest_fails_closed_for_free_models(tmp_path):
    adapter = unpublished("eu", tmp_path)
    adapter.manifest_path.write_text("{not json")
    payload = catalog("s1-fast", "reax-1.4")
    free_launch(payload, "reax-1.4")
    with pytest.raises(RuntimeError, match="committed manifest is unreadable"):
        adapter.discover(payload)


@pytest.mark.parametrize("change", ["unit", "output_tokens", "applies_to", "USD"])
def test_image_tariff_must_be_exact_and_understood(change):
    payload = catalog("s1-vision")
    payload["data"][0]["modalities"] = ["text", "image"]
    image = copy.deepcopy(payload["data"][0]["prices"])
    image["applies_to"] = "requests_with_image"
    image[change] = "unexpected"
    payload["data"][0]["prices"]["image_requests"] = image
    with pytest.raises(RuntimeError, match="exact USD"):
        System1Catalog("eu").discover(payload)


@pytest.mark.parametrize("tier,public,legacy", [("eu", "0.084", 40_000), ("global", "0.08", 38_000)])
@pytest.mark.parametrize("native", ["s1-pro", "s1-pro-2"])
def test_existing_customer_pro_tariff_has_exact_cutover(tier, public, legacy, native):
    from datetime import date

    from trusted_router.pricing_approvals import approved_dated_price_transition

    payload = catalog(native)
    payload["data"][0]["prices"]["USD"][tier] = public
    adapter = System1Catalog(tier)
    model = f"{adapter.slug}/{native}"
    before, rows = adapter.discover(payload, today=date(2026, 11, 11))
    after, later_rows = adapter.discover(payload, today=date(2026, 11, 12))
    assert before[model].prompt_micro_per_m == legacy
    public_micro = 84_000 if tier == "eu" else 80_000
    assert after[model].prompt_micro_per_m == public_micro
    assert rows[model]["pricing_valid_until"] == "2026-11-12T00:00:00Z"
    assert later_rows[model]["pricing_valid_until"] is None
    route = f"{model} [{adapter.slug}:{adapter.slug}:{native}]"
    assert not approved_dated_price_transition(route, (legacy, 0), (public_micro, 0), today=date(2026, 11, 11))
    assert approved_dated_price_transition(route, (legacy, 0), (public_micro, 0), today=date(2026, 11, 12))
    assert not approved_dated_price_transition(route, (legacy, 0), (public_micro * 2, 0), today=date(2026, 11, 12))
    payload["data"][0]["prices"]["USD"][tier] = "0.2"
    changed, _ = adapter.discover(payload, today=date(2026, 11, 11))
    assert changed[model].prompt_micro_per_m == 200_000


def test_current_models_rechecked_and_recover_without_clearing_contract_holds(monkeypatch, tmp_path):
    from scripts.pricing.providers import _system1models
    from trusted_router.provider_manifest_policy import (
        EXPIRED_PROVIDER_MANIFEST,
        provider_manifest_canary_quarantine_valid_until,
    )

    adapter = System1Catalog("global")
    adapter.manifest_path = tmp_path / "decisionmodelsio.json"
    payload = catalog("s1-fast", "s1-pro", "s1-vision")
    monkeypatch.setenv(adapter.key_env, "test")
    monkeypatch.setattr(_system1models, "fetch_json", lambda *_a: payload)
    monkeypatch.setattr(adapter, "probe", lambda *_a: True)
    adapter.write_provider_manifest(adapter.fetch())
    payload["data"].extend(catalog("quyet-1-large", "s1-fast-2")["data"])
    vision = payload["data"][2]
    vision["modalities"] = ["text", "image"]
    vision["prices"]["image_requests"] = {
        "applies_to": "requests_with_image", "unit": "per_million_input_tokens",
        "output_tokens": "free", "USD": {"global": "0.217", "eu": "0.228"},
    }
    checked = []

    def failed(_key, row):
        checked.append(row["upstream_id"])
        return False

    monkeypatch.setattr(adapter, "probe", failed)
    adapter.write_provider_manifest(adapter.fetch())
    assert set(checked) == {"s1-fast", "s1-fast-2", "s1-pro", "quyet-1-large"}
    raw = json.loads(adapter.manifest_path.read_text())
    assert len(raw["models"]) == 5
    assert all(row["routable"] is False for row in raw["models"])
    assert provider_manifest_canary_quarantine_valid_until(adapter.slug, raw) != EXPIRED_PROVIDER_MANIFEST
    monkeypatch.setattr(adapter, "probe", lambda *_a: True)
    adapter.write_provider_manifest(adapter.fetch())
    rows = {row["upstream_id"]: row for row in json.loads(adapter.manifest_path.read_text())["models"]}
    assert all(rows[native]["routable"] is True for native in checked)
    assert rows["s1-vision"]["routable_reason"] == "decision-image-pricing-unsupported"


def test_quarantine_keeps_only_previously_published_settlement_tariffs(monkeypatch, tmp_path):
    from scripts.pricing.providers import _system1models
    from trusted_router import catalog_ingest, catalog_registry
    from trusted_router.pricing import _customer_price
    from trusted_router.routes.internal.gateway import _endpoint_for_id_compat

    adapter = System1Catalog("eu")
    adapter.manifest_path = tmp_path / "decisionmodelsio-eu.json"
    payload = catalog("s1-old")
    monkeypatch.setenv(adapter.key_env, "test")
    monkeypatch.setattr(_system1models, "fetch_json", lambda *_a: payload)
    monkeypatch.setattr(adapter, "probe", lambda *_a: True)
    adapter.write_provider_manifest(adapter.fetch())
    payload["data"][0]["prices"]["USD"]["eu"] = "0.1"
    payload["data"].extend(catalog("s1-new")["data"])
    monkeypatch.setattr(adapter, "probe", lambda *_a: False)
    adapter.write_provider_manifest(adapter.fetch())
    # Repeated failures must not replace the pre-hold tariff with new prices.
    adapter.write_provider_manifest(adapter.fetch())
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)
    models, active = catalog_ingest._supplemental_provider_models_and_endpoints()
    assert not models and not active
    held_models, held = catalog_ingest._supplemental_provider_models_and_endpoints(held_decisions_only=True)
    identity = "decisionmodelsio-eu/s1-old@decisionmodelsio-eu/prepaid"
    assert set(held) == {identity}
    assert set(held_models) == {"decisionmodelsio-eu/s1-old"}
    endpoint = held[identity]
    assert endpoint.prompt_price_microdollars_per_million_tokens == _customer_price(34_000)
    assert endpoint.completion_price_microdollars_per_million_tokens == 0
    assert endpoint.usage_type == "Credits"
    monkeypatch.setattr(catalog_registry, "HELD_PREPAID_SETTLEMENT_ENDPOINTS", held)
    assert _endpoint_for_id_compat(identity) == endpoint
    assert _endpoint_for_id_compat("decisionmodelsio-eu/s1-new@decisionmodelsio-eu/prepaid") is None


@pytest.mark.parametrize("price", [None, True, -1, "34000"])
def test_malformed_settlement_history_cannot_create_endpoint(monkeypatch, tmp_path, price):
    from trusted_router import catalog_ingest

    adapter = System1Catalog("eu")
    _, rows = adapter.discover(catalog("s1-old"))
    row = rows["decisionmodelsio-eu/s1-old"]
    row.update(routable=False, input_token_price_per_m=34_000, output_token_price_per_m=0,
               settlement_prices={"input_token_price_per_m": price, "output_token_price_per_m": 0})
    (tmp_path / "decisionmodelsio-eu.json").write_text(json.dumps({"provider": adapter.slug, "models": [row]}))
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)
    assert catalog_ingest._supplemental_provider_models_and_endpoints(held_decisions_only=True) == ({}, {})


def reax_catalog(*others: str) -> dict:
    """The live entry of 2026-12-26: EU only, text and image, an image price."""
    payload = catalog("reax-1.5", *others)
    payload["data"][0].update(
        tier_availability={"eu": True, "global": False},
        modalities=["text", "image"],
        max_input_tokens=28672,
        max_questions=3,
        prices={
            "unit": "per_million_input_tokens",
            "output_tokens": "free",
            "USD": {"eu": "0.041"},
            "image_requests": {
                "applies_to": "requests_with_image",
                "unit": "per_million_input_tokens",
                "output_tokens": "free",
                "USD": {"eu": "0.285"},
            },
        },
    )
    return payload


@pytest.mark.parametrize("native", ["reax-1.5", "Another-Lab/Decision-4B"])
def test_a_model_that_also_takes_images_is_sold_for_text_alone(native):
    payload = reax_catalog("s1-fast")
    payload["data"][0]["id"] = native
    prices, rows = System1Catalog("eu").discover(payload)
    (model_id,) = set(rows) - {"decisionmodelsio-eu/s1-fast"}
    row = rows[model_id]
    assert prices[model_id].prompt_micro_per_m == 41_000
    assert row["upstream_id"] == native
    assert row["decision_contract_hold"] is None and "routable_reason" not in row
    assert row["input_modalities"] == ["text"] and row["decision_image_input_price_per_m"] is None
    assert row["context_length"] == 28672
    # Sold in the EU tier alone, so the Global list does not have it at all.
    assert set(System1Catalog("global").discover(payload)[1]) == {"decisionmodelsio/s1-fast"}


def test_the_listing_describes_what_is_sold_here():
    payload = reax_catalog("s1-fast", "s1-pro-3", "s1-pro")
    reax, fast, pinned, alias = payload["data"]
    reax.update(
        description="Text and images; up to 3 questions; 200 free requests; USD 0.285",
        attribution="reax-1.5\n (decisionmodels/\u202eREAX-1.5\x1b).", max_options=64, tee=True,
    )
    fast.update(attribution="x" * 1_000, retires_at="soon", version_of=7, max_options=True)
    pinned.update(version_of="s1-pro", retires_at="2027-01-28", successor="s1-pro", max_options=10**2000)
    alias.update(kind="alias")
    _, rows = System1Catalog("eu").discover(payload)
    about = {
        row["upstream_id"]: row["documentation"]["description"].partition(" in the EU tier. ")[2]
        for row in rows.values()
    }
    assert about["reax-1.5"] == (
        "Decision Models states that it runs only on attested hardware (a TEE). TrustedRouter has "
        "not verified that. Attribution given by the provider: reax-1.5 (decisionmodels/REAX-1.5)."
    )
    assert about["s1-pro-3"] == (
        "A pinned version of decisionmodelsio-eu/s1-pro. Decision Models retires it on 2027-01-28 "
        "and names decisionmodelsio-eu/s1-pro as its successor."
    )
    assert about["s1-pro"] == "The provider may move this name to a newer version."
    # Text that would not fit is left out: too long a description loses all of it.
    assert rows["decisionmodelsio-eu/s1-fast"]["documentation"]["description"].endswith("in the EU tier.")
    limits = {row["upstream_id"]: row["documentation"]["input_format"] for row in rows.values()}
    assert "question with at most 64 options. " in limits["reax-1.5"]
    assert "choice or score question. " in limits["s1-fast"]
    assert "question with at most 255 options. " in limits["s1-pro-3"]  # our own limit
    assert all("Text only." in text for text in limits.values())


@pytest.mark.parametrize("native", ["reax-1.5", "Another-Lab/Decision-4B"])
@pytest.mark.parametrize("healthy", [True, False])
def test_a_held_model_goes_on_sale_once_its_test_request_succeeds(monkeypatch, tmp_path, healthy, native):
    from scripts.pricing.providers import _system1models
    from trusted_router import catalog_ingest
    from trusted_router.pricing import _customer_price
    from trusted_router.provider_contracts import decision_models_id

    adapter = System1Catalog("eu")
    adapter.manifest_path = tmp_path / "decisionmodelsio-eu.json"
    monkeypatch.setenv(adapter.key_env, "test")
    payload = reax_catalog("s1-fast")
    payload["data"][0]["id"] = native
    monkeypatch.setattr(_system1models, "fetch_json", lambda *_a: payload)
    monkeypatch.setattr(adapter, "probe", lambda _key, row: healthy or row["upstream_id"] != native)
    model_id = decision_models_id("decisionmodelsio-eu", native)
    adapter.write_provider_manifest(adapter.fetch())
    # Where production starts: committed, and held for its name.
    raw = json.loads(adapter.manifest_path.read_text())
    (row,) = (row for row in raw["models"] if row["id"] == model_id)
    hold = "decision-model-namespace-unsupported"
    row.update(
        routable=False, routable_reason=hold, decision_contract_hold=hold,
        input_modalities=["text", "image"], decision_image_input_price_per_m=285_000,
    )
    adapter.manifest_path.write_text(json.dumps(raw))
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)
    models, _ = catalog_ingest._supplemental_provider_models_and_endpoints()
    assert set(models) == {"decisionmodelsio-eu/s1-fast"}

    adapter.write_provider_manifest(adapter.fetch())
    models, endpoints = catalog_ingest._supplemental_provider_models_and_endpoints()
    assert set(models) == {"decisionmodelsio-eu/s1-fast"} | ({model_id} if healthy else set())
    if healthy:
        endpoint = endpoints[f"{model_id}@decisionmodelsio-eu/prepaid"]
        assert endpoint.upstream_id == native
        assert endpoint.prompt_price_microdollars_per_million_tokens == _customer_price(41_000)
        assert endpoint.completion_price_microdollars_per_million_tokens == 0
        assert models[model_id].supports_decide and not models[model_id].supports_chat
        assert models[model_id].context_length == 28672


def test_a_held_model_that_left_the_catalog_is_not_sold(monkeypatch, tmp_path):
    from scripts.pricing.providers import _system1models
    from trusted_router import catalog_ingest

    adapter = System1Catalog("eu")
    adapter.manifest_path = tmp_path / "decisionmodelsio-eu.json"
    monkeypatch.setenv(adapter.key_env, "test")
    monkeypatch.setattr(adapter, "probe", lambda *_a: True)
    monkeypatch.setattr(_system1models, "fetch_json", lambda *_a: catalog("s1-fast", "s1-pro", "bison-1-v1.0"))
    adapter.write_provider_manifest(adapter.fetch())
    hold = "decision-model-namespace-unsupported"

    def bison(raw: dict) -> dict:
        return next(row for row in raw["models"] if row["upstream_id"] == "bison-1-v1.0")

    raw = json.loads(adapter.manifest_path.read_text())
    gone = bison(raw)
    gone.update(routable=False, routable_reason=hold, decision_contract_hold=hold)
    adapter.manifest_path.write_text(json.dumps(raw))
    monkeypatch.setattr(_system1models, "fetch_json", lambda *_a: catalog("s1-fast", "s1-pro"))
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)
    for _ in range(3):
        adapter.write_provider_manifest(adapter.fetch())
        # It was never sold, so it is no lost route: counted as one, it would let
        # more routes vanish at once before the guard against that steps in.
        gone = bison(json.loads(adapter.manifest_path.read_text()))
        assert (gone["routable"], gone["routable_reason"]) == (False, hold) and gone["missing_since"]
        models, _endpoints = catalog_ingest._supplemental_provider_models_and_endpoints()
        assert set(models) == {"decisionmodelsio-eu/s1-fast", "decisionmodelsio-eu/s1-pro"}


@pytest.mark.parametrize(
    "change",
    [
        {"input_modalities": ["text", "image"]},
        {"decision_image_input_price_per_m": 285_000},
        {"upstream_id": "reax-1.4"},
        {"upstream_id": None},
        {"id": "decisionmodelsio-eu/reax-1.6"},
        {"id": "decisionmodels/reax-1.5"},
        {"decision_contract_hold": "decision-model-namespace-unsupported"},
        {"id": "decisionmodelsio-eu/s1-vision", "upstream_id": "s1-vision"},
        {"id": "decisionmodelsio-eu/s1-vision", "upstream_id": "s1-vision", "input_modalities": ["text", "image"]},
    ],
)
def test_a_row_that_does_not_match_its_model_cannot_be_sold(change):
    from trusted_router.provider_manifest_policy import decision_manifest_price_is_valid

    _, rows = System1Catalog("eu").discover(reax_catalog("s1-fast"))
    row = rows["decisionmodelsio-eu/reax-1.5"]
    row.update(input_token_price_per_m=41_000, output_token_price_per_m=0, routable=True)
    assert decision_manifest_price_is_valid(row)
    assert not decision_manifest_price_is_valid({**row, **change})


@pytest.mark.asyncio
@pytest.mark.parametrize("alias", ["decisionmodelsio-eu/reax-1.5", "system1models-eu/reax-1.5"])
@pytest.mark.parametrize(
    "region,status", [("us-central1", 200), ("europe-west4", 200), ("aws-eu-west-1", 400), (None, 400)]
)
async def test_reax_is_authorized_only_where_the_gateway_knows_it(monkeypatch, region, status, alias):
    from tests.fixture_routes import serve_on_fixture_route
    from tests.test_decide_models import _authorize
    from trusted_router.catalog_data import Model

    model_id, slug = "decisionmodelsio-eu/reax-1.5", "decisionmodelsio-eu"
    serve_on_fixture_route(
        monkeypatch, model_id, slug, author=slug, upstream_id="reax-1.5",
        completion_price_microdollars_per_million_tokens=0,
        model=Model(
            id=model_id, name="Reax fixture", provider=slug, context_length=28672,
            supports_chat=False, supports_decide=True, byok_available=False,
        ),
    )
    response = await _authorize({
        "model": alias, "route_type": "decide", "estimated_input_tokens": 100,
        "max_output_tokens": 1, **({"region": region} if region else {}),
    })
    assert response.status_code == status, response.text
    if status == 200:
        payload = response.json().get("data", response.json())
        assert payload["provider"] == slug and payload["upstream_model"] == "reax-1.5"


@pytest.mark.parametrize(
    "model,limited",
    [("s1-fast", False), ("s1-fast-tee", False), ("reax-1.5", True), ("lab-decision-4b", True), ("s10-fast", True)],
)
@pytest.mark.parametrize("slug", ["decisionmodelsio", "decisionmodelsio-eu"])
def test_every_check_limits_the_same_models_to_the_gateways_that_know_them(monkeypatch, slug, model, limited):
    from tests.fixture_routes import serve_on_fixture_route
    from tests.gateway_origin_contract import reviewed_regions
    from trusted_router.catalog_deployment import apply_gateway_admission_holds
    from trusted_router.provider_contracts import explicit_gateway_regions
    from trusted_router.routing_snapshot import _gateway_regions

    gcp = {"us-central1", "us-east4", "us-west1", "europe-west4"}
    model_id = f"{slug}/{model}"
    route = serve_on_fixture_route(monkeypatch, model_id, slug, author=slug, upstream_id=model)
    assert explicit_gateway_regions(slug, model_id) == reviewed_regions(slug, model_id) == (gcp if limited else None)
    # The compiled fast path reads this one.
    regions = _gateway_regions(route)
    assert regions.requires_explicit_origin is limited
    assert (set(regions.only) if regions.only is not None else None) == (gcp if limited else None)
    # And this decides what each cloud's own catalog lists.
    monkeypatch.setenv("TR_ENVIRONMENT", "production")
    monkeypatch.delenv("TR_PRIMARY_REGION", raising=False)
    for region in (*sorted(gcp), "southamerica-east1", "eu-west-1", "uaenorth"):
        monkeypatch.setenv("TR_SERVING_REGION", region)
        endpoints = {route.id: route}
        apply_gateway_admission_holds({}, endpoints)
        assert bool(endpoints) is (not limited or region not in {"eu-west-1", "uaenorth"}), region


@pytest.mark.parametrize("modalities", [["text"], ["text", "image"]])
@pytest.mark.parametrize("native", ["s1-future-vision", "s1-vision", "Lab/Vision-4B"])
def test_unsupported_vision_remains_visible_but_not_routable(native, modalities, tmp_path):
    payload = catalog(native)
    payload["data"][0]["modalities"] = modalities
    (row,) = unpublished("eu", tmp_path).discover(payload)[1].values()
    assert row["routable"] is False and row["routable_reason"] == "decision-image-contract-unsupported"


def test_a_chat_row_of_this_provider_is_never_sold(monkeypatch, tmp_path):
    from trusted_router import catalog_ingest

    (tmp_path / "decisionmodelsio-eu.json").write_text(json.dumps({
        "provider": "decisionmodelsio-eu", "generated_at": "2099-01-01T00:00:00Z",
        "price_scale": "microdollars_per_million",
        "models": [{
            "id": "decisionmodelsio-eu/s1-fast", "upstream_id": "s1-fast", "endpoints": ["chat/completions"],
            "input_token_price_per_m": 41_000, "output_token_price_per_m": 1_000, "routable": True, **kind,
        } for kind in ({}, {"model_type": "chat"})],
    }))
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)
    assert catalog_ingest._supplemental_provider_models_and_endpoints() == ({}, {})


@pytest.mark.parametrize("hold", [[], {}, True, "unknown", "decision-image-pricing-unsupported"])
def test_contract_holds_cannot_be_made_routable(hold):
    from trusted_router.provider_manifest_policy import decision_manifest_price_is_valid

    _, rows = System1Catalog("eu").discover(catalog("s1-fast"))
    row = rows["decisionmodelsio-eu/s1-fast"]
    row.update(input_token_price_per_m=34_000, output_token_price_per_m=0, routable=True, decision_contract_hold=hold)
    assert not decision_manifest_price_is_valid(row)


def test_legacy_rate_rows_expire_at_cutover_not_the_manifest(monkeypatch, tmp_path):
    from datetime import UTC, date, datetime, timedelta

    from scripts.pricing.providers import _system1models
    from trusted_router.provider_manifest_policy import (
        provider_manifest_row_pricing_deadlines,
        provider_manifest_valid_until,
    )

    adapter = System1Catalog("eu")
    adapter.manifest_path = tmp_path / "eu.json"
    payload = catalog("s1-pro")
    payload["data"][0]["prices"]["USD"]["eu"] = "0.084"
    original = adapter.discover
    monkeypatch.setattr(adapter, "discover", lambda value: original(value, today=date(2026, 11, 11)))
    monkeypatch.setattr(_system1models, "fetch_json", lambda *_a: payload)
    monkeypatch.setattr(adapter, "probe", lambda *_a: True)
    monkeypatch.setenv(adapter.key_env, "test")
    adapter.write_provider_manifest(adapter.fetch())
    raw = json.loads(adapter.manifest_path.read_text())
    raw["generated_at"] = "2026-11-11T00:00:00Z"
    # The discount ends only the discounted row's routes; a manifest-level
    # deadline would take every route of the provider down with it.
    assert "pricing_valid_until" not in raw
    generated = datetime(2026, 11, 11, tzinfo=UTC)
    assert provider_manifest_valid_until(adapter.slug, raw) == generated + timedelta(days=14)
    assert provider_manifest_row_pricing_deadlines(adapter.slug, raw) == {
        "decisionmodelsio-eu/s1-pro": datetime(2026, 11, 12, tzinfo=UTC)
    }
    monkeypatch.setattr(adapter, "discover", lambda value: original(value, today=date(2026, 11, 12)))
    adapter.write_provider_manifest(adapter.fetch())
    raw = json.loads(adapter.manifest_path.read_text())
    assert "pricing_valid_until" not in raw
    assert provider_manifest_row_pricing_deadlines(adapter.slug, raw) == {}


def post_cutover_catalog(*models: str) -> dict:
    """The /v1/models shape Decision Models published at 2026-11-12T00:00Z.

    The top level became the new-account list (S1-LAUNCH-7, $0.097/$0.103 for
    Pro); the previous list our accounts keep moved to existing_accounts.
    """
    payload = catalog(*models)
    for row in payload["data"]:
        pro = row["id"].startswith(("s1-pro", "reax-"))
        row["prices"].update(
            price_version="S1-LAUNCH-7",
            USD={"global": "0.097", "eu": "0.103"} if pro else {"global": "0.032", "eu": "0.034"},
            existing_accounts={
                "price_version": "S1-LAUNCH-6",
                "unit": "per_million_input_tokens",
                "output_tokens": "free",
                "USD": {"global": "0.08", "eu": "0.084"} if pro else {"global": "0.019", "eu": "0.021"},
                "accounts_created_before": "2026-11-12T00:00:00Z",
            },
        )
    return payload


@pytest.mark.parametrize(
    "tier,legacy,existing", [("global", 38_000, 80_000), ("eu", 40_000, 84_000)]
)
def test_refresh_after_the_cutover_republishes_discount_rows_at_the_approved_tariff(
    monkeypatch, tmp_path, tier, legacy, existing
):
    # 2026-11-12: the 00:37Z refresh priced s1-pro/s1-pro-2 from the new-account
    # list (38000 -> 97000, an unapproved x2.55 spike), so the gate held the
    # provider and kept the expired discount rows: four routes went dark.
    from datetime import UTC, date, datetime
    from functools import partial

    from scripts import check_price_spike
    from scripts.pricing import manifest
    from scripts.pricing.providers import _system1models

    # That day none of these had retired; a retired one keeps its last price.
    monkeypatch.setattr(manifest, "provider_model_retired", partial(
        manifest.provider_model_retired, at=datetime(2026, 11, 12, 0, 37, tzinfo=UTC),
    ))
    natives = ("s1-fast", "s1-pro", "s1-pro-2", "s1-pro-3")
    adapter = System1Catalog(tier)
    before_dir, after_dir = tmp_path / "before", tmp_path / "after"
    before_dir.mkdir()
    after_dir.mkdir()
    adapter.manifest_path = before_dir / f"{adapter.slug}.json"
    pre = catalog(*natives)
    for row in pre["data"]:
        if row["id"].startswith("s1-pro"):
            row["prices"]["USD"] = {"global": "0.08", "eu": "0.084"}
        else:
            row["prices"]["USD"] = {"global": "0.019", "eu": "0.021"}
    original = adapter.discover
    monkeypatch.setattr(adapter, "probe", lambda *_a: True)
    monkeypatch.setenv(adapter.key_env, "test")
    monkeypatch.setattr(_system1models, "fetch_json", lambda *_a: pre)
    monkeypatch.setattr(adapter, "discover", lambda value: original(value, today=date(2026, 11, 11)))
    adapter.write_provider_manifest(adapter.fetch())
    committed = {row["id"]: row for row in json.loads(adapter.manifest_path.read_text())["models"]}
    pro = f"{adapter.slug}/s1-pro"
    assert committed[pro]["input_token_price_per_m"] == legacy
    assert committed[pro]["pricing_valid_until"] == "2026-11-12T00:00:00Z"

    after_path = after_dir / f"{adapter.slug}.json"
    after_path.write_text(adapter.manifest_path.read_text())
    adapter.manifest_path = after_path
    monkeypatch.setattr(_system1models, "fetch_json", lambda *_a: post_cutover_catalog(*natives))
    monkeypatch.setattr(adapter, "discover", lambda value: original(value, today=date(2026, 11, 12)))
    adapter.write_provider_manifest(adapter.fetch())
    refreshed = {row["id"]: row for row in json.loads(after_path.read_text())["models"]}
    for native in ("s1-pro", "s1-pro-2"):
        row = refreshed[f"{adapter.slug}/{native}"]
        assert row["input_token_price_per_m"] == existing
        assert row["output_token_price_per_m"] == 0
        assert row["pricing_valid_until"] is None
        assert row.get("routable") is not False
    # Untouched rows keep the existing-account tariff, not the new-account list.
    assert refreshed[f"{adapter.slug}/s1-pro-3"]["input_token_price_per_m"] == existing
    assert refreshed[f"{adapter.slug}/s1-fast"]["input_token_price_per_m"] == committed[
        f"{adapter.slug}/s1-fast"
    ]["input_token_price_per_m"]
    # The refresh's spike gate accepts exactly this reviewed transition, so the
    # provider is published rather than held at its committed state.
    pair = (
        check_price_spike._load_provider_manifests(before_dir),
        check_price_spike._load_provider_manifests(after_dir),
    )
    assert check_price_spike.failing_routes(*pair) == set()
    assert check_price_spike.check(*pair)[1]


@pytest.mark.parametrize(
    "change", ["not_object", "no_cutoff", "naive_cutoff", "bad_cutoff", "wrong_unit", "float"]
)
def test_malformed_existing_account_tariff_fails_closed(change):
    payload = post_cutover_catalog("s1-pro")
    existing = payload["data"][0]["prices"]["existing_accounts"]
    if change == "not_object":
        payload["data"][0]["prices"]["existing_accounts"] = "S1-LAUNCH-6"
    elif change == "no_cutoff":
        del existing["accounts_created_before"]
    elif change == "naive_cutoff":
        existing["accounts_created_before"] = "2026-11-12T00:00:00"
    elif change == "bad_cutoff":
        existing["accounts_created_before"] = "soon"
    elif change == "wrong_unit":
        existing["unit"] = "per_request"
    elif change == "float":
        existing["USD"]["eu"] = 0.084
    with pytest.raises(RuntimeError, match="exact USD"):
        System1Catalog("eu").discover(payload)


def test_existing_account_tariff_applies_only_to_accounts_created_before_its_cutoff():
    from datetime import date

    payload = post_cutover_catalog("s1-pro")
    payload["data"][0]["prices"]["existing_accounts"]["accounts_created_before"] = "2026-09-01T00:00:00Z"
    prices, _ = System1Catalog("global").discover(payload, today=date(2026, 11, 12))
    assert prices["decisionmodelsio/s1-pro"].prompt_micro_per_m == 97_000


@pytest.mark.parametrize("deadline", ["2026-11-12T00:00:00Z", None])
def test_refresh_drops_a_stale_manifest_level_deadline(monkeypatch, tmp_path, deadline):
    from scripts.pricing.providers import _system1models

    adapter = System1Catalog("global")
    adapter.manifest_path = tmp_path / "global.json"
    monkeypatch.setattr(_system1models, "fetch_json", lambda *_a: catalog("s1-fast"))
    monkeypatch.setattr(adapter, "probe", lambda *_a: True)
    monkeypatch.setenv(adapter.key_env, "test")
    adapter.write_provider_manifest(adapter.fetch())
    raw = json.loads(adapter.manifest_path.read_text())
    adapter.manifest_path.write_text(json.dumps({**raw, "pricing_valid_until": deadline}))
    adapter.write_provider_manifest(adapter.fetch())
    assert "pricing_valid_until" not in json.loads(adapter.manifest_path.read_text())


def test_tiers_and_availability_never_cross():
    payload = catalog("s1-fast", "s1-pro", "s1-unavailable")
    payload["data"][1]["tier_availability"]["eu"] = False
    payload["data"][2]["status"] = "unavailable"
    eu, _ = System1Catalog("eu").discover(payload)
    global_prices, _ = System1Catalog("global").discover(payload)
    assert set(eu) == {"decisionmodelsio-eu/s1-fast"}
    assert set(global_prices) == {"decisionmodelsio/s1-fast", "decisionmodelsio/s1-pro"}


def test_canary_gates_new_routes_and_failed_fetch_cannot_publish(monkeypatch, tmp_path):
    from scripts.pricing.providers import _system1models

    adapter = System1Catalog("eu")
    adapter.manifest_path = tmp_path / "decisionmodelsio-eu.json"
    monkeypatch.setenv(adapter.key_env, "test-eu")
    monkeypatch.setattr(_system1models, "fetch_json", lambda *_a: catalog("s1-fast", "s1-pro"))
    monkeypatch.setattr(
        adapter, "probe", lambda key, row: key == "test-eu" and row["upstream_id"] == "s1-fast"
    )
    result = adapter.fetch()
    assert result.include_in_price_index is False
    adapter.write_provider_manifest(result)
    rows = {r["id"]: r for r in json.loads(adapter.manifest_path.read_text())["models"]}
    assert rows["decisionmodelsio-eu/s1-fast"]["routable"] is True
    assert rows["decisionmodelsio-eu/s1-pro"]["routable"] is False
    monkeypatch.delenv(adapter.key_env)
    with pytest.raises(RuntimeError, match="required"):
        adapter.fetch()
    with pytest.raises(RuntimeError, match="fetch must succeed"):
        adapter.write_provider_manifest(result)


@pytest.mark.parametrize("tier", ["eu", "global"])
@pytest.mark.parametrize(
    "change",
    [None, "accepted", "header", "tier", "model", "odd model", "no model", "tokens", "output", "decisions"],
)
def test_canary_requires_matching_tier_model_and_billable_usage(monkeypatch, caplog, tier, change):
    from scripts.pricing.providers import _system1models

    adapter = System1Catalog(tier)
    body = {
        "model": "s1-fast",
        "tier": tier,
        "answers": {"color": {"choice": "red"}},
        "usage": {"input_tokens": 100, "output_tokens": 0, "decisions": 1},
    }
    if change == "tier":
        body["tier"] = "wrong"
    elif change in {"model", "odd model", "no model"}:
        body["model"] = {"model": "s1-fast-2", "odd model": "PRIVATE\n::error::", "no model": None}[change]
    elif change == "tokens":
        body["usage"]["input_tokens"] = True
    elif change == "output":
        body["usage"]["output_tokens"] = 1
    elif change == "decisions":
        body["usage"]["decisions"] = 2

    def post(url, *, headers, json, timeout):
        assert headers == {"Authorization": f"Bearer test-{tier}", "S1-Region": tier}
        assert url == "https://api.decisionmodels.io/v1/systemone"
        assert json["model"] == "s1-fast"
        return httpx.Response(
            201 if change == "accepted" else 200,
            request=httpx.Request("POST", url),
            headers={"S1-Region": "wrong" if change == "header" else tier},
            json=body,
        )

    monkeypatch.setattr(_system1models.httpx, "post", post)
    assert adapter.probe(f"test-{tier}", {"upstream_id": "s1-fast"}) is (change in {None, "accepted"})
    reason = {
        None: "",
        "accepted": "",
        "header": "unexpected region header",
        "tier": "unexpected tier",
        "model": "unexpected model name (answered as s1-fast-2)",
        "odd model": "unexpected model name",
        "no model": "unexpected model name",
        "tokens": "unexpected input tokens",
        "output": "unexpected output tokens",
        "decisions": "unexpected decisions",
    }[change]
    assert caplog.messages == (
        [f"{adapter.slug}: test request to s1-fast failed: {reason}"] if reason else []
    )
    # Only an answer from elsewhere takes a live route off sale after one test.
    elsewhere = change in {"header", "tier", "model", "odd model", "no model"}
    assert adapter.broken_promises == ({"s1-fast"} if elsewhere else set())
    monkeypatch.setenv(adapter.key_env, f"test-{tier}")
    monkeypatch.setattr(_system1models, "fetch_json", lambda *_a: catalog("s1-fast"))
    assert adapter.fetch().broken_promises == ({f"{adapter.slug}/s1-fast"} if elsewhere else frozenset())


@pytest.mark.parametrize("region, body, broken", [
    ("global", {"model": "s1-fast", "tier": "global"}, True),
    ("eu", {"model": "s1-other", "tier": "eu", "usage": {}, "answers": {}}, True),
    ("global", "<html>oops</html>", True),
    ("eu", {"model": "s1-fast", "tier": "eu"}, False),
    ("eu", "<html>oops</html>", False),
    (None, "<html>oops</html>", False),
    ("eu", ["no", "object"], False),
])
def test_an_unreadable_answer_from_elsewhere_still_counts_as_one(monkeypatch, region, body, broken) -> None:
    from scripts.pricing.providers import _system1models

    adapter = _system1models.System1Catalog("eu")
    content = {"text": body} if isinstance(body, str) else {"json": body}
    monkeypatch.setattr(_system1models.httpx, "post", lambda url, **_: httpx.Response(
        200, request=httpx.Request("POST", url), headers={"S1-Region": region} if region else {}, **content))
    assert adapter.probe("test-eu", {"upstream_id": "s1-fast"}) is False
    assert adapter.broken_promises == ({"s1-fast"} if broken else set())


@pytest.mark.parametrize(
    "status,body,reason",
    [
        (403, {"error": {"code": "terms_acceptance_required", "message": "PRIVATE"}}, "HTTP 403 terms_acceptance_required"),
        (503, {"error": {"code": "capacity_limit", "message": "PRIVATE"}}, "HTTP 503 capacity_limit"),
        (403, {"error": {"code": "PRIVATE account 7"}}, "HTTP 403 (no error code)"),
        (403, {"error": {"code": ["private"]}}, "HTTP 403 (no error code)"),
        (403, {"error": "PRIVATE"}, "HTTP 403 (no error code)"),
        (502, ["PRIVATE"], "HTTP 502 (no error code)"),
        (502, "<html>PRIVATE</html>", "HTTP 502 (no error code)"),
        (200, "<html>PRIVATE</html>", "JSONDecodeError"),
        (200, {"usage": None, "PRIVATE": 1}, "KeyError"),
        (None, None, "ConnectTimeout"),
    ],
)
def test_a_failed_canary_says_why_and_repeats_no_message(monkeypatch, caplog, status, body, reason):
    from scripts.pricing.providers import _system1models

    def post(url, **_kwargs):
        request = httpx.Request("POST", url)
        if status is None:
            raise httpx.ConnectTimeout("PRIVATE", request=request)
        content = body if isinstance(body, str) else json.dumps(body)
        return httpx.Response(status, request=request, headers={"S1-Region": "eu"}, text=content)

    monkeypatch.setattr(_system1models.httpx, "post", post)
    assert System1Catalog("eu").probe("SECRET-KEY", {"upstream_id": "s1-fast-tee"}) is False
    assert caplog.messages == [f"decisionmodelsio-eu: test request to s1-fast-tee failed: {reason}"]


@pytest.mark.parametrize(
    "statuses,healthy,waited",
    [([503, 200], True, [5]), ([429, 503, 200], True, [5, 15]), ([503, 503, 503], False, [5, 15]), ([403], False, [])],
)
def test_a_busy_model_is_asked_again_before_it_goes_off_sale(monkeypatch, pauses, statuses, healthy, waited):
    from scripts.pricing.providers import _system1models

    replies = iter(statuses)

    def post(url, **_kwargs):
        return httpx.Response(
            next(replies), request=httpx.Request("POST", url), headers={"S1-Region": "eu"},
            json={
                "model": "reax-1.5", "tier": "eu", "answers": {"color": {"choice": "red"}},
                "usage": {"input_tokens": 100, "output_tokens": 0, "decisions": 1},
            },
        )

    monkeypatch.setattr(_system1models.httpx, "post", post)
    assert System1Catalog("eu").probe("test", {"upstream_id": "reax-1.5"}) is healthy
    assert pauses == waited and next(replies, None) is None


@pytest.mark.parametrize("tier,cost", [("global", 25_000), ("eu", 34_000)])
def test_catalog_integration_no_chat_no_byok_no_cross_tier(monkeypatch, tmp_path, tier, cost):
    from scripts.pricing.providers import _system1models
    from trusted_router import catalog_ingest
    from trusted_router.catalog_data import GATEWAY_PREPAID_PROVIDER_SLUGS
    from trusted_router.pricing import _customer_price
    from trusted_router.services.inference_errors import default_provider_secret_ref

    adapter = System1Catalog(tier)
    adapter.manifest_path = tmp_path / f"{adapter.slug}.json"
    monkeypatch.setenv(adapter.key_env, "test")
    monkeypatch.setattr(_system1models, "fetch_json", lambda *_a: catalog("s1-fast"))
    monkeypatch.setattr(adapter, "probe", lambda *_a: True)
    adapter.write_provider_manifest(adapter.fetch())
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)
    models, endpoints = catalog_ingest._supplemental_provider_models_and_endpoints()
    model = models[f"{adapter.slug}/s1-fast"]
    assert model.supports_decide and not model.supports_chat and not model.byok_available
    assert len(endpoints) == 1
    endpoint = next(iter(endpoints.values()))
    assert endpoint.provider == adapter.slug and endpoint.upstream_id == "s1-fast"
    assert endpoint.completion_price_microdollars_per_million_tokens == 0
    assert endpoint.prompt_price_microdollars_per_million_tokens == _customer_price(cost)
    assert adapter.slug in GATEWAY_PREPAID_PROVIDER_SLUGS
    assert default_provider_secret_ref(adapter.slug) == f"env://{adapter.key_env}"


@pytest.mark.asyncio
@pytest.mark.usefixtures("served_system1")
@pytest.mark.parametrize("slug", ["decisionmodelsio", "decisionmodelsio-eu"])
@pytest.mark.parametrize("legacy", [False, True])
async def test_gateway_authorizes_only_the_requested_tier_and_rejects_chat(slug, legacy):
    from tests.test_decide_models import _authorize

    body = {
        "model": f"{slug.replace('decisionmodelsio', 'system1models') if legacy else slug}/s1-fixture",
        "route_type": "decide",
        "estimated_input_tokens": 100,
        "max_output_tokens": 1,
    }
    response = await _authorize(body)
    assert response.status_code == 200, response.text
    payload = response.json().get("data", response.json())
    assert payload["provider"] == slug
    assert [(c["provider"], c["upstream_model"]) for c in payload["route_candidates"]] == [
        (slug, "s1-fixture")
    ]
    rejected = await _authorize({**body, "route_type": "chat"})
    assert rejected.status_code == 400


@pytest.mark.usefixtures("served_system1")
@pytest.mark.parametrize("slug", ["decisionmodelsio", "decisionmodelsio-eu"])
def test_public_pages_identify_decision_api_and_provider(client, slug):
    model_id = f"{slug}/s1-fixture"
    page = client.get(f"/models/{model_id}/api")
    assert page.status_code == 200
    assert "/decide" in page.text and "chat.completions.create" not in page.text
    provider = client.get(f"/providers/{slug}", follow_redirects=True)
    assert provider.status_code == 200
    assert "Decision Models" in provider.text
    assert "Formerly System1 Models" in provider.text
    assert "https://decisionmodels.io/" in provider.text
    assert "Finland" in provider.text
    # Their sub-processor list of 2026-12-24 names more countries than Finland.
    assert "currently Finland" not in provider.text and "Poland" in provider.text


@pytest.mark.parametrize("tier", ["global", "eu"])
def test_rebrand_preserves_keys_prices_and_residency(tier):
    from scripts.pricing.providers._system1models import URL
    from trusted_router.catalog_data import PROVIDERS
    from trusted_router.provider_branding import provider_homepage_url
    from trusted_router.provider_contracts import decision_models_id
    from trusted_router.provider_locations import PROVIDER_INFERENCE_LOCATIONS

    adapter = System1Catalog(tier)
    slug = "decisionmodelsio-eu" if tier == "eu" else "decisionmodelsio"
    assert adapter.slug == slug
    assert adapter.key_env == f"SYSTEM1MODELS_{tier.upper()}_API_KEY"
    assert URL == "https://api.decisionmodels.io/v1/models"
    assert PROVIDERS[slug].name == f"Decision Models ({'EU' if tier == 'eu' else 'Global'})"
    assert PROVIDERS[slug].provider_policy_url == "https://decisionmodels.io/legal/privacy"
    if tier == "eu":
        assert provider_homepage_url(slug) == "https://decisionmodels.io/eu"
        assert all(url.startswith("https://decisionmodels.io/") for _, url in PROVIDER_INFERENCE_LOCATIONS[slug].sources)
    else:
        assert PROVIDERS[slug].internal_only and not PROVIDERS[slug].supports_prepaid
        assert provider_homepage_url(slug) is None
        assert slug not in PROVIDER_INFERENCE_LOCATIONS
    manifest = json.loads(adapter.manifest_path.read_text())
    assert manifest["provider"] == slug
    for row in manifest["models"]:
        assert row["id"] == decision_models_id(slug, row["upstream_id"])
        assert row["display_name"].startswith("Decision Models ")
        assert row["output_token_price_per_m"] == 0


def test_hourly_refresh_and_native_cloud_secret_contract():
    from scripts.check_price_coverage import _DISCOVERABLE_MANIFEST_PROVIDERS
    from scripts.pricing.providers import system1models, system1models_eu
    from scripts.pricing.refresh import _PRICING_RESULT_PROVIDER_ALIASES, PROVIDER_SLUGS

    root = Path(__file__).resolve().parents[1]
    workflow = (root / ".github/workflows/refresh-prices.yml").read_text()
    for module, active in ((system1models, False), (system1models_eu, True)):
        name = module.__name__.rsplit(".", 1)[-1]
        assert _PRICING_RESULT_PROVIDER_ALIASES[name] == (module.SLUG,)
        assert (name in PROVIDER_SLUGS) is active
        assert any(row[0] == module.SLUG for row in _DISCOVERABLE_MANIFEST_PROVIDERS) is active
        coord = f"{module.CATALOG.key_env}:trustedrouter-system1models-{module.CATALOG.tier}-api-key"
        assert (coord in workflow) is active


@pytest.mark.usefixtures("served_system1")
@pytest.mark.parametrize("suffix", ["", "-eu"])
def test_legacy_public_links_and_api_ids_resolve_within_same_tier(client, suffix):
    from trusted_router.model_aliases import canonical_router_model_id, router_model_aliases
    from trusted_router.routing import _provider_slug

    old, new = f"system1models{suffix}", f"decisionmodelsio{suffix}"
    model_id = f"{new}/s1-fixture"
    assert canonical_router_model_id(f"{old}/s1-fixture") == model_id
    assert router_model_aliases(model_id) == [f"{old}/s1-fixture"]
    assert _provider_slug(old) == new
    for path in (f"/providers/{old}", f"/models/{old}/s1-fixture"):
        response = client.get(path, follow_redirects=False)
        assert response.status_code in {301, 308}
        assert response.headers["location"] == (
            "/providers/decisionmodelsio-eu" if path.startswith("/providers/") else path.replace(old, new)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("native", ["s1-fast", "s1-fast-2", "s1-pro", "s1-pro-3"])
async def test_previous_global_ids_use_only_the_matching_eu_endpoint(native):
    from tests.test_decide_models import _authorize
    from trusted_router.catalog import MODEL_ENDPOINTS, MODELS, is_publicly_listed
    from trusted_router.catalog_registry import (
        CATALOG_RESOLVED_AT,
        HELD_PREPAID_SETTLEMENT_ENDPOINTS,
    )
    from trusted_router.model_aliases import router_model_aliases
    from trusted_router.provider_lifecycle import provider_model_retired

    model = f"decisionmodelsio-eu/{native}"
    endpoint = f"{model}@decisionmodelsio-eu/prepaid"
    old = f"decisionmodelsio/{native}@decisionmodelsio/prepaid"
    assert old not in MODEL_ENDPOINTS
    if provider_model_retired("decisionmodelsio-eu", model, native, at=CATALOG_RESOLVED_AT):
        assert endpoint not in MODEL_ENDPOINTS
        for prefix in ("decisionmodelsio", "system1models"):
            response = await _authorize({
                "model": f"{prefix}/{native}", "route_type": "decide",
                "estimated_input_tokens": 100, "max_output_tokens": 1,
            })
            assert response.status_code in {400, 404, 410}
        return
    assert old in HELD_PREPAID_SETTLEMENT_ENDPOINTS
    legacy = MODELS[f"decisionmodelsio/{native}"]
    assert not legacy.internal_only and not is_publicly_listed(legacy)
    assert is_publicly_listed(MODELS[model])
    assert MODEL_ENDPOINTS[endpoint].completion_price_microdollars_per_million_tokens == 0
    for prefix in ("decisionmodelsio", "system1models", "system1models-eu"):
        alias = f"{prefix}/{native}"
        assert alias in router_model_aliases(model)
        response = await _authorize({
            "model": alias, "route_type": "decide", "estimated_input_tokens": 100, "max_output_tokens": 1,
        })
        assert response.status_code == 200, response.text
        data = response.json().get("data", response.json())
        assert data["model"] == model and data["provider"] == "decisionmodelsio-eu"
        assert [(c["endpoint_id"], c["upstream_model"]) for c in data["route_candidates"]] == [(endpoint, native)]


def test_eu_migration_never_redirects_unlisted_or_retired_versions(client):
    from trusted_router.model_aliases import canonical_router_model_id

    for native in ("s1-pro-2", "s1-pro-4", "s1-vision", "reax-1.5", "unknown"):
        assert canonical_router_model_id(f"decisionmodelsio/{native}") == f"decisionmodelsio/{native}"
    for prefix in ("decisionmodelsio", "system1models"):
        result = client.get(f"/v1/models/{prefix}/s1-fast/endpoints").json()["data"]
        assert [row["endpoint_id"] for row in result] == ["decisionmodelsio-eu/s1-fast@decisionmodelsio-eu/prepaid"]


@pytest.mark.parametrize("tier", ["eu", "global"])
@pytest.mark.parametrize(
    "change",
    [None, "chat", "output", "missing_output", "bool_price", "cache", "tiers", "namespace"],
)
def test_manifest_expiry_and_runtime_share_strict_decision_price_validation(tier, change):
    from datetime import UTC, datetime, timedelta

    from trusted_router.provider_manifest_policy import (
        EXPIRED_PROVIDER_MANIFEST,
        decision_manifest_price_is_valid,
        provider_manifest_valid_until,
    )

    adapter = System1Catalog(tier)
    _, rows = adapter.discover(catalog("s1-fast"))
    row = rows[f"{adapter.slug}/s1-fast"]
    row.update(input_token_price_per_m=25_000, output_token_price_per_m=0)
    if change == "chat":
        row["endpoints"] = ["chat/completions"]
    elif change == "output":
        row["output_token_price_per_m"] = 1
    elif change == "missing_output":
        del row["output_token_price_per_m"]
    elif change == "bool_price":
        row["input_token_price_per_m"] = True
    elif change == "cache":
        row["cached_input_token_price_per_m"] = 0
    elif change == "tiers":
        row["price_tiers"] = []
    elif change == "namespace":
        row["id"] = "other/s1-fast"
    assert decision_manifest_price_is_valid(row) is (change is None)
    generated = datetime(2026, 10, 1, tzinfo=UTC)
    deadline = provider_manifest_valid_until(
        adapter.slug,
        {"models": [row], "generated_at": generated.isoformat()},
    )
    assert deadline == (
        generated + timedelta(days=14) if change is None else EXPIRED_PROVIDER_MANIFEST
    )
