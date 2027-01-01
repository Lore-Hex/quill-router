"""Atlas Cloud's long-context price tiers (pricing.overrides in /v1/models)."""

from __future__ import annotations

import copy
import json
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from scripts.check_price_spike import _load_provider_manifests
from scripts.pricing.base import PriceTier
from scripts.pricing.manifest import keep_routes_until_repeated_failure
from scripts.pricing.openai_catalog import discover_openai_chat_catalog
from scripts.pricing.providers import atlas_cloud
from trusted_router import refreshed_data

ROOT = Path(__file__).resolve().parents[1]
# https://api.atlascloud.ai/v1/models on 2026-11-19, trimmed to seven rows.
FIXTURE = ROOT / "tests" / "fixtures" / "pricing" / "atlas_cloud_models_2026-11-19.json"
COMMITTED = refreshed_data.PROVIDER_MODELS / "atlas-cloud.json"


def _rows() -> list[dict]:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))["data"]


def _row(native_id: str) -> dict:
    return copy.deepcopy(next(row for row in _rows() if row["id"] == native_id))


def _discover(rows: list[dict], **kwargs):
    return discover_openai_chat_catalog(
        rows,
        explicit_map=atlas_cloud._NATIVE_TO_MODEL_ID,
        upstream_id_map={},
        include=atlas_cloud._supports_chat_completions,
        **kwargs,
    )


def test_live_feed_publishes_each_long_context_tier():
    prices, _ = _discover(_rows(), price_of=atlas_cloud.atlas_model_price)
    # Atlas: $2 / $10 / $0.20 cache read per 1M up to 272K input tokens, then
    # $4 / $15 / $0.40 (the pricing page's "272k<input" tier).
    assert prices["openai/gpt-6-sol-codex"].tiers == [
        PriceTier(272_000, 2_000_000, 10_000_000, 200_000),
        PriceTier(None, 4_000_000, 15_000_000, 400_000),
    ]
    assert prices["anthropic/claude-sonnet-4.5-20250929"].tiers == [
        PriceTier(200_000, 3_000_000, 15_000_000, 300_000),
        PriceTier(None, 6_000_000, 22_500_000, 600_000),
    ]
    assert prices["qwen/qwen3.6-plus"].tiers[0].max_prompt_tokens == 256_000
    # A row without overrides keeps one flat tier.
    assert len(prices["deepseek/deepseek-v4-flash"].tiers) == 1
    assert prices["deepseek/deepseek-v4-flash"].tiers[0].max_prompt_tokens is None


def test_the_shared_default_parser_is_unchanged():
    # Other providers using discover_openai_chat_catalog keep the flat parse.
    prices, _ = _discover(_rows())
    assert len(prices["openai/gpt-6-sol-codex"].tiers) == 1


@pytest.mark.parametrize("extra", [{}, {"unit": "per 1K tokens"}], ids=["plain", "with-unknown-field"])
def test_an_override_without_a_valid_base_holds_the_provider(extra):
    # Returning None here would drop a still-listed model and later tombstone it.
    row = _row("openai/gpt-6-sol-codex")
    del row["pricing"]["prompt"]
    row["pricing"]["overrides"][0].update(extra)
    with pytest.raises(RuntimeError, match="without a valid base rate"):
        atlas_cloud.atlas_model_price(row)


@pytest.mark.parametrize("zeroed", [("prompt",), ("completion",), ("prompt", "completion")])
def test_a_zero_base_with_a_paid_override_holds_the_provider(zeroed):
    # Discovery drops an all-zero headline, and ingestion refuses a tier with a
    # zero token price: either would silently remove the route.
    row = _row("openai/gpt-6-sol-codex")
    for field in zeroed:
        row["pricing"][field] = "0"
    with pytest.raises(RuntimeError, match="zero base rate"):
        atlas_cloud.atlas_model_price(row)


@pytest.mark.parametrize("alias", ["input_cache_reads", "cache_read"])
def test_a_base_cache_alias_is_kept(alias):
    row = _row("openai/gpt-6-sol-codex")
    row["pricing"][alias] = row["pricing"].pop("input_cache_read")
    tiers = atlas_cloud.atlas_model_price(row).tiers
    assert [tier.prompt_cached_micro_per_m for tier in tiers] == [200_000, 400_000]
    # With the override's cache rate removed, one tier would be cache-free.
    del row["pricing"]["overrides"][0]["input_cache_read"]
    with pytest.raises(RuntimeError, match="only one tier"):
        atlas_cloud.atlas_model_price(row)


def test_two_base_cache_fields_hold_the_provider():
    row = _row("openai/gpt-6-sol-codex")
    row["pricing"]["cache_read"] = "0.0000001"
    with pytest.raises(RuntimeError, match="more than one base cache rate"):
        atlas_cloud.atlas_model_price(row)


@pytest.mark.parametrize("base_cache", ["n/a", "", "-0.0000001"])
def test_an_invalid_base_cache_rate_holds_the_provider(base_cache):
    # The shared parser would read these as "no cache rate" and, with the
    # override's cache rate removed too, bill cached tokens at the input rate.
    row = _row("openai/gpt-6-sol-codex")
    row["pricing"]["input_cache_read"] = base_cache
    del row["pricing"]["overrides"][0]["input_cache_read"]
    with pytest.raises(RuntimeError, match="invalid cached-input base rate"):
        atlas_cloud.atlas_model_price(row)


def test_a_numeric_zero_cache_rate_stays_zero_on_both_tiers():
    row = _row("openai/gpt-6-sol-codex")
    row["pricing"]["input_cache_read"] = 0
    row["pricing"]["overrides"][0]["input_cache_read"] = 0
    tiers = atlas_cloud.atlas_model_price(row).tiers
    assert [tier.prompt_cached_micro_per_m for tier in tiers] == [0, 0]


def test_a_row_without_overrides_and_without_a_base_is_skipped_as_before():
    row = _row("deepseek-ai/deepseek-v4-flash")
    del row["pricing"]["prompt"]
    assert atlas_cloud.atlas_model_price(row) is None


@pytest.mark.parametrize("twice", [
    {"input_cache_read": 0, "cache_read": "0.00000006"}, {"input": "0.000009"}, {"output": "0.000009"},
])
def test_a_flat_row_with_two_rates_for_the_same_tokens_holds_the_provider(twice):
    pricing = {"prompt": "0.0000003", "completion": "0.0000025", "input_cache_read": "0.00000003"}
    assert atlas_cloud.atlas_model_price({"id": "x", "pricing": pricing}).tiers[0].prompt_cached_micro_per_m == 30_000
    with pytest.raises(RuntimeError, match="more than one base"):
        atlas_cloud.atlas_model_price({"id": "x", "pricing": pricing | twice})


def test_a_flat_row_keeps_a_free_cache_rate_and_refuses_one_it_cannot_read():
    pricing = {"prompt": "0.0000002", "completion": "0.0000004"}
    for stated, cached in ({}, None), ({"input_cache_read": 0}, 0), ({"cache_read": "0.00000002"}, 20_000):
        assert atlas_cloud.atlas_model_price({"id": "x", "pricing": pricing | stated}).tiers[0].prompt_cached_micro_per_m == cached
    with pytest.raises(RuntimeError, match="invalid cached-input base rate"):
        atlas_cloud.atlas_model_price({"id": "x", "pricing": pricing | {"input_cache_read": "free"}})


def test_empty_overrides_is_flat():
    row = _row("openai/gpt-6-sol-codex")
    row["pricing"]["overrides"] = []
    assert len(atlas_cloud.atlas_model_price(row).tiers) == 1


def _mutate(change):
    row = _row("openai/gpt-6-sol-codex")
    change(row["pricing"])
    return row


@pytest.mark.parametrize(("change", "message"), [
    (lambda p: p["overrides"].append(dict(p["overrides"][0], min_context=500000)), "exactly one"),
    (lambda p: p.__setitem__("overrides", p["overrides"][0]), "exactly one"),
    (lambda p: p["overrides"][0].__setitem__("max_context", 1000000), "unreviewed"),
    (lambda p: p["overrides"][0].__setitem__("unit", "per 1K tokens"), "unreviewed"),
    (lambda p: p["overrides"][0].pop("min_context"), "incomplete"),
    (lambda p: p["overrides"][0].__setitem__("min_context", 0), "incomplete"),
    (lambda p: p["overrides"][0].__setitem__("min_context", "272K"), "incomplete"),
    (lambda p: p["overrides"][0].pop("prompt"), "incomplete"),
    (lambda p: p["overrides"][0].__setitem__("completion", "free"), "incomplete"),
    (lambda p: p["overrides"][0].pop("input_cache_read"), "only one tier"),
    (lambda p: p["overrides"][0].__setitem__("input_cache_read", "n/a"), "invalid cached-input"),
    (lambda p: p["overrides"][0].__setitem__("prompt", "0.000001"), "below the base rate"),
    (lambda p: p["overrides"][0].__setitem__("input_cache_read", "0.0000001"), "below the base rate"),
], ids=["two-overrides", "not-a-list", "max-context", "unit", "no-threshold", "zero-threshold",
        "text-threshold", "no-prompt", "bad-completion", "cached-one-tier", "bad-cached",
        "cheaper-prompt", "cheaper-cached"])
def test_an_unreviewed_override_shape_holds_the_provider(change, message):
    with pytest.raises(RuntimeError, match=message):
        atlas_cloud.atlas_model_price(_mutate(change))


def _account_row():
    return {
        "schema_version": "2.4", "id": "deepseek-ai/deepseek-v4.1-flash-1214", "is_ready": False,
        "input_modalities": [{
            "type": "text", "supported_inputs": {"max_context_length": {"unit": "token", "value": 1048576}},
            "pricing": [
                {"type": "prompt", "unit": "token", "cost_usd": "0.0000003"},
                {"type": "cached_prompt", "unit": "token", "cost_usd": "0.000000006"},
            ],
        }],
        "output_modalities": [{
            "type": "text", "max_length": {"unit": "token", "value": 393216},
            "pricing": [{"type": "completion", "unit": "token", "cost_usd": "0.0000012"}],
        }],
    }


def test_account_api_tiers_begin_at_inclusive_lower_bound():
    row = _account_row()
    for side in ("input_modalities", "output_modalities"):
        for charge in row[side][0]["pricing"]:
            charge["overrides"] = [{"cost_usd": charge["cost_usd"], "when": {"prompt_tokens": {"gte": 272000}}}]
    row["output_modalities"][0]["pricing"][0]["overrides"][0]["cost_usd"] = "0.000002"
    normalized = atlas_cloud._account_chat(row)
    assert normalized["context_length"] == 1048576 and normalized["max_output_tokens"] == 393216
    assert atlas_cloud.atlas_model_price(normalized).tiers == [
        PriceTier(271999, 300000, 1200000, 6000),
        PriceTier(None, 300000, 2000000, 6000),
    ]
    row["input_modalities"][0]["pricing"][0]["overrides"][0]["when"]["prompt_tokens"]["gte"] += 1
    with pytest.raises(ValueError, match="boundaries"):
        atlas_cloud._account_chat(row)


def test_account_api_rejects_ambiguous_or_non_token_rates():
    row = _account_row()
    pricing = row["input_modalities"][0]["pricing"]
    pricing.append(pricing[0])
    with pytest.raises(ValueError, match="unexpected token charge"):
        atlas_cloud._account_chat(row)
    pricing.pop()
    pricing[0]["unit"] = "million tokens"
    with pytest.raises(ValueError, match="unexpected token charge"):
        atlas_cloud._account_chat(row)


@pytest.fixture
def public_tariff(monkeypatch):
    quote = {
        "type": "Text", "model": "zai-org/glm-5.2", "supported_protocols": ["openai.chat.completions"],
        "price": {
            "discount": "67",
            "origin": {"type": "flat", "input_price": "1.4", "output_price": "4.4", "cache_price": "0.26"},
            "actual": {"type": "flat", "input_price": "0.938", "output_price": "2.948", "cache_price": "0.174"},
        },
    }

    def fetch(url, *, follow_redirects):
        assert url == atlas_cloud.TARIFF_URL and not follow_redirects
        return {"code": "200", "data": [quote]}

    monkeypatch.setattr(atlas_cloud, "fetch_catalog_json", fetch)
    return quote


def test_discount_uses_exact_catalog_api_quote_including_rounded_cache(public_tariff):
    account = _account_row()
    account["id"] = public_tariff["model"]
    account["discount_to_user"] = 0.33
    account["input_modalities"][0]["pricing"][0]["cost_usd"] = "0.0000014"
    account["input_modalities"][0]["pricing"][1]["cost_usd"] = "0.00000026"
    account["output_modalities"][0]["pricing"][0]["cost_usd"] = "0.0000044"
    row = atlas_cloud._account_chat(account)
    atlas_cloud._discounted_quotes([row])
    assert atlas_cloud.atlas_model_price(row).tiers == [PriceTier(None, 938000, 2948000, 174000)]
    public_tariff["price"]["actual"]["cache_price"] = "0.260"
    with pytest.raises(ValueError, match="disagree"):
        atlas_cloud._discounted_quotes([atlas_cloud._account_chat(account)])


class _Response:
    def raise_for_status(self) -> None:
        return None

    def json(self):
        return json.loads(FIXTURE.read_text(encoding="utf-8"))


class _Client:
    def __init__(self, **_kwargs) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> bool:
        return False

    def get(self, url, headers):
        assert url == atlas_cloud.URL and headers["Authorization"] == "Bearer test-key"
        return _Response()

    def post(self, url, headers, json, follow_redirects):
        assert url == atlas_cloud.QUOTE_URL and not follow_redirects
        assert headers["Authorization"] == "Bearer test-key"
        assert json["model"] in atlas_cloud.ATLAS_IMAGES.values()
        assert json["aspect_ratio"] == "1:1" and json["enable_base64_output"] is True
        return httpx.Response(200, json={"code": 200, "data": {"price": "0.085714"}},
                              request=httpx.Request("POST", url))


@pytest.mark.parametrize("value", ["0.0857145", "0.085715", "NaN", None, True])
def test_changed_atlas_job_price_blocks_refresh(value):
    def quote(request):
        return httpx.Response(200, json={"code": 200, "data": {"price": value}})

    with httpx.Client(transport=httpx.MockTransport(quote)) as client, pytest.raises(RuntimeError):
        atlas_cloud._image_rows(client, "test-key")


def test_priced_1214_must_be_ready_and_pass_canary_before_launch(monkeypatch, tmp_path, public_tariff):
    row = _account_row()
    canonical = "deepseek/deepseek-v4.1-flash-1214"
    manifest = tmp_path / "atlas-cloud.json"
    monkeypatch.setenv("ATLAS_CLOUD_API_KEY", "test-key")
    monkeypatch.setattr(atlas_cloud.httpx, "Client", _Client)
    monkeypatch.setattr(_Response, "json", lambda self: {"data": [*_rows(), row]})
    monkeypatch.setattr(atlas_cloud, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(atlas_cloud, "UPSTREAM_ID_MAP", {})
    monkeypatch.setattr(atlas_cloud, "_DISCOVERED_MANIFEST_ROWS", {})
    checked = []

    def probe(**kwargs):
        assert kwargs["require_model_match"] and kwargs["require_usage"] and kwargs["require_visible_content"]
        checked.append(kwargs["model"])
        return len(checked) > 1

    monkeypatch.setattr(atlas_cloud, "probe_openai_chat", probe)
    for ready, reason in [(False, "awaiting-canary"), (True, "provider-canary-failed"), (True, None), (True, None)]:
        row["is_ready"] = ready
        result = atlas_cloud.fetch()
        assert result.price_holds.get(canonical) == reason
        assert (canonical in result.price_index_model_ids) == (reason is None)
        atlas_cloud.write_provider_manifest(result)
        model = next(m for m in json.loads(manifest.read_text())["models"] if m["id"] == canonical)
        assert model.get("routable", True) == (reason is None)
        assert model["cached_input_token_price_per_m"] == 6000
    assert checked == [row["id"], row["id"]]


@pytest.mark.parametrize("new_format", [False, True])
def test_qwen_35_27b_leaves_sale_after_three_refused_small_requests(monkeypatch, tmp_path, public_tariff, new_format):
    limited, other = atlas_cloud.QWEN_35_27B, "deepseek/deepseek-v4-flash"
    base = next(row for row in _rows() if row["id"] == "deepseek-ai/deepseek-v4-flash")
    listed = {**(_account_row() if new_format else copy.deepcopy(base)), "id": limited}
    feed = [*_rows(), listed]
    manifest = tmp_path / "atlas-cloud.json"
    manifest.write_text(json.dumps({"provider": "atlas-cloud", "models": [
        {"id": mid, "upstream_id": native, "model_type": "chat", "endpoints": ["chat/completions"], "status": 1}
        for mid, native in ((limited, limited), (other, base["id"]))
    ]}))
    monkeypatch.setenv("ATLAS_CLOUD_API_KEY", "test-key")
    monkeypatch.setattr(atlas_cloud.httpx, "Client", _Client)
    monkeypatch.setattr(_Response, "json", lambda self: {"data": copy.deepcopy(feed)})
    monkeypatch.setattr(atlas_cloud, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(atlas_cloud, "_DISCOVERED_MANIFEST_ROWS", {})
    asked = []

    def refresh(answers):
        def probe(**kwargs):
            assert kwargs["require_message"] and kwargs["require_model_match"] and kwargs["require_usage"]
            asked.append((kwargs["model"], kwargs["max_tokens"]))
            return answers

        monkeypatch.setattr(atlas_cloud, "probe_openai_chat", probe)
        before = json.loads(manifest.read_text())["models"]
        atlas_cloud.write_provider_manifest(atlas_cloud.fetch())
        after = json.loads(manifest.read_text())
        keep_routes_until_repeated_failure(before, after["models"])  # As the hourly refresh does.
        manifest.write_text(json.dumps(after))
        rows = {row["id"]: row for row in after["models"]}
        assert rows[other].get("routable", True)
        return rows[limited].get("routable_reason") if rows[limited].get("routable") is False else "on sale"

    failed = "provider-canary-failed"
    assert [refresh(ok) for ok in (False, False, True, False, False, False, False)] == ["on sale"] * 5 + [failed] * 2

    def price():
        (row,) = [row for row in json.loads(manifest.read_text())["models"] if row["id"] == limited]
        return row["input_token_price_per_m"]

    old = price()
    charge, field = (listed["input_modalities"][0]["pricing"][0], "cost_usd") if new_format else (listed["pricing"], "prompt")
    charge[field] = str(Decimal(charge[field]) * Decimal("1.5"))
    assert refresh(False) == failed and price() == old * 3 // 2
    assert refresh(True) == "on sale"
    # Back from being delisted, it has to answer first.
    feed.remove(listed)
    assert [refresh(True), refresh(True)] == ["on sale", "delisted-upstream"]  # One miss is forgiven.
    feed.append(listed)
    assert refresh(False) == failed
    assert refresh(True) == "on sale"
    assert asked == [(limited, 128)] * 11


def test_fetch_writes_price_tiers_and_keeps_the_headline(monkeypatch, tmp_path, public_tariff):
    monkeypatch.setenv("ATLAS_CLOUD_API_KEY", "test-key")
    monkeypatch.setattr(atlas_cloud.httpx, "Client", _Client)
    committed = json.loads(COMMITTED.read_text(encoding="utf-8"))
    fixture_ids = {atlas_cloud._NATIVE_TO_MODEL_ID.get(row["id"], row["id"]) for row in _rows()}
    seeded = {**committed, "models": [row for row in committed["models"] if row["id"] in fixture_ids]}
    manifest = tmp_path / "atlas-cloud.json"
    manifest.write_text(json.dumps(seeded), encoding="utf-8")
    monkeypatch.setattr(atlas_cloud, "MANIFEST_PATH", manifest)

    result = atlas_cloud.fetch()
    atlas_cloud.write_provider_manifest(result)

    rows = {row["id"]: row for row in json.loads(manifest.read_text(encoding="utf-8"))["models"]}
    codex = rows["openai/gpt-6-sol-codex"]
    for mid, native in atlas_cloud.ATLAS_IMAGES.items():
        assert rows[mid]["upstream_id"] == native
        assert rows[mid]["endpoints"] == ["images"]
        assert rows[mid]["fixed_output_price_microdollars"] == {"1k": 85_714}
        assert rows[mid].get("routable") is not False
    # The headline (what the spike gate and /v1/models compare) is the base tier.
    assert (codex["input_token_price_per_m"], codex["output_token_price_per_m"],
            codex["cached_input_token_price_per_m"]) == (2_000_000, 10_000_000, 200_000)
    assert codex["price_tiers"] == [
        {"max_prompt_tokens": 272_000, "input_token_price_per_m": 2_000_000,
         "output_token_price_per_m": 10_000_000, "cached_input_token_price_per_m": 200_000},
        {"max_prompt_tokens": None, "input_token_price_per_m": 4_000_000,
         "output_token_price_per_m": 15_000_000, "cached_input_token_price_per_m": 400_000},
    ]
    assert "price_tiers" not in rows["deepseek/deepseek-v4-flash"]

    # The spike gate keeps comparing the same headline routes (so existing
    # approvals still apply) and adds the tiers as new routes.
    routes = _load_provider_manifests(tmp_path)
    key = "openai/gpt-6-sol-codex [atlas-cloud:atlas-cloud:openai/gpt-6-sol-codex]"
    assert routes[key] == {"prompt": "0.000002", "completion": "0.00001"}
    assert routes[f"{key} tier[max=272000]"] == {"prompt": "0.000002", "completion": "0.00001"}
    assert routes[f"{key} tier[uncapped]"] == {"prompt": "0.000004", "completion": "0.000015"}
    assert routes[f"{key} tier[uncapped] cached-input"]["prompt"] == "4E-7"
