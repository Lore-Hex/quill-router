from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from scripts.pricing.base import ModelPrice, ProviderPricingResult
from scripts.pricing.parsers import fireworks as fireworks_parser
from scripts.pricing.providers import fireworks
from trusted_router import provider_lifecycle
from trusted_router.catalog import effective_endpoint
from trusted_router.catalog_data import ModelEndpoint
from trusted_router.provider_lifecycle import (
    FIREWORKS_DSV4_FLASH_0731_PRICING_EFFECTIVE_AT,
    ProviderPrice,
    provider_price_microdollars,
    provider_pricing_schedule,
)


@pytest.fixture(autouse=True)
def _historical_pricing_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    # These fixtures describe the pre-retirement feed; the lifecycle suite
    # separately exercises discovery after the September retirement.
    monkeypatch.setattr(provider_lifecycle, "_utc_now", lambda: datetime(2026, 9, 20, tzinfo=UTC))


def _price() -> ModelPrice:
    return ModelPrice(
        prompt_micro_per_m=1_000_000,
        completion_micro_per_m=2_000_000,
        prompt_cached_micro_per_m=100_000,
    )


def _glm53_price_cards() -> str:
    return (Path(__file__).parent / "fixtures/pricing/fireworks_glm53.html").read_text()


def test_ultrafast_and_spot_tariffs_do_not_replace_standard_or_guess_a_discount():
    base = "https://app.fireworks.ai/models/fireworks/kimi-k3p1-pro"
    parsed = fireworks_parser.parse(f"""| Model | Standard | Priority | Spot |
| - | - | - | - |
| [Kimi K3.1 Pro Ultra-fast (Preview)]({base}) | $5 / $0.50 / $25 | - | - |
| [Kimi K3.1 Pro (US)]({base}) | $2.50 / $0.25 / $12.50 | - | $1.25 / $0.125 / $6.25 |
| [Kimi K3.1 Pro]({base}) | $2 / $0.20 / $10 | $3 / $0.30 / $15 | $1 / $0.10 / $5 |
| [Inkling 2 Small](https://app.fireworks.ai/models/fireworks/inkling-2-small) | $0.30 / $0.03 / $1 | - | - |
""")
    for suffix, prompt, cached, output in (
        ("", 2_000_000, 200_000, 10_000_000), ("-ultrafast", 5_000_000, 500_000, 25_000_000),
        ("-spot", 1_000_000, 100_000, 5_000_000), ("-us-spot", 1_250_000, 125_000, 6_250_000),
    ):
        assert parsed["moonshotai/kimi-k3.1-pro" + suffix] == {
            "prompt_micro_per_m": prompt, "prompt_cached_micro_per_m": cached, "completion_micro_per_m": output,
        }
    assert "thinkingmachines/inkling-2-small-spot" not in parsed
    assert "moonshotai/kimi-k3.1-pro-ultrafast-spot" not in parsed
    assert fireworks._canonical_chat_id("accounts/fireworks/routers/hy4-flash-spot") == "tencent/hy4-flash-spot"
    assert fireworks._canonical_chat_id("accounts/fireworks/routers/kimi-k3p1-pro-ultrafast") == "moonshotai/kimi-k3.1-pro-ultrafast"


def test_fireworks_serving_card_is_bound_to_model_and_mode():
    native = "accounts/fireworks/models/minimax-m3p1-flash"
    html = (native + "<button>Priority Uncached Input $0.225 /M Cached Input $0.0225 /M Output $0.90 /M</button>"
            "<button>Standard Uncached Input $0.15 /M Cached Input $0.015 /M Output $0.60 /M</button>")
    assert fireworks._parse_mode_price(html, native, "Standard") == ModelPrice(
        150_000, 600_000, prompt_cached_micro_per_m=15_000)
    for bad in (html.replace(native, "other"), html.replace("Standard", "Priority"), html + html):
        with pytest.raises(RuntimeError):
            fireworks._parse_mode_price(bad, native, "Standard")


def test_ember_requires_its_own_standard_price_and_authenticated_listing():
    native = "accounts/fireworks/models/ember-1"
    model = "fireworks/ember-1"
    assert fireworks.UPSTREAM_ID_MAP[model] == native
    assert model not in fireworks.VERIFIED_PRICED_LAUNCH_MODELS
    assert model not in fireworks_parser.parse("More than 16B parameters | $0.90")
    row = f"| [Ember-1](https://app.fireworks.ai/models/{native}) | $3.00 / $0.30 / $15.00 | $3.75 / $0.375 / $18.75 |"
    assert fireworks_parser.parse(row)[model] == {
        "prompt_micro_per_m": 3_000_000, "prompt_cached_micro_per_m": 300_000,
        "completion_micro_per_m": 15_000_000,
    }


def test_negative_price_page_revalidated_once_and_still_checked(monkeypatch):
    requests = []

    def missing(url, **kwargs):
        requests.append(kwargs)
        return "<title>Model not found - Fireworks AI</title>"

    monkeypatch.setattr(fireworks, "fetch_html", missing)
    with pytest.raises(RuntimeError, match="does not identify"):
        fireworks._parse_glm53_fast_price(fireworks._price_card(fireworks.GLM53_PRICING_URL))
    assert requests == [{}, {"extra_headers": {"Cache-Control": "no-cache"}}]


def test_glm_flash_ultrafast_requires_live_router_and_distinct_price(monkeypatch):
    standard = "z-ai/glm-5.3-flash"
    ultra = standard + "-ultrafast"
    native = "accounts/fireworks/routers/glm-5p3-flash-ultrafast"
    rows = [{"id": fireworks.UPSTREAM_ID_MAP[mid]} for mid in {*fireworks.EXPECTED_MODELS, standard}]
    monkeypatch.setattr(fireworks, "UPSTREAM_ID_MAP", dict(fireworks.UPSTREAM_ID_MAP))
    monkeypatch.setattr(fireworks, "_DISCOVERED_MANIFEST_ROWS", {})
    monkeypatch.setattr(fireworks, "_live_model_rows", lambda: rows)
    monkeypatch.setattr(fireworks, "fetch_provider", lambda **kwargs: ProviderPricingResult(
        slug="fireworks", prices={mid: _price() for mid in (*fireworks.EXPECTED_MODELS, standard)},
        source="deterministic", fetched_url=fireworks.URL,
    ))
    pages = {}
    monkeypatch.setattr(fireworks, "fetch_html", pages.__getitem__)
    assert ultra not in fireworks.fetch().prices
    rows.append({"id": native, "supports_chat": True, "supports_tools": True, "supports_image_input": True})
    pages[fireworks.GLM53_FLASH_URL] = (
        native + "<button>Standard Uncached Input $0.15 /M Cached Input $0.03 /M Output $0.50 /M</button>"
    )
    with pytest.raises(RuntimeError, match="expected one Ultra-fast"):
        fireworks.fetch()
    pages[fireworks.GLM53_FLASH_URL] += (
        "<button>Ultra-fast Preview Uncached Input $0.375 /M Cached Input $0.075 /M Output $1.25 /M</button>"
    )
    prices = fireworks.fetch().prices
    assert prices[standard] == _price()
    assert prices[ultra] == ModelPrice(375000, 1250000, prompt_cached_micro_per_m=75000)
    entry = fireworks._DISCOVERED_MANIFEST_ROWS[ultra]
    assert entry["upstream_id"] == native
    assert entry["pricing_source"] == fireworks.GLM53_FLASH_URL
    assert entry["supported_features"] == ["tools"]
    assert entry["input_modalities"] == ["text", "image"]
    parsed = fireworks_parser.parse(
        f"| [GLM 5.3 Flash Ultra-fast (Preview)]({fireworks.GLM53_FLASH_URL}) | $0.375 / $0.075 / $1.25 |"
    )
    assert parsed[ultra]["prompt_cached_micro_per_m"] == 75000 and standard not in parsed


def test_1214_uses_each_live_modes_own_card(monkeypatch):
    model = "deepseek/deepseek-v4.1-flash-1214"
    ultra = model + "-ultrafast"
    monkeypatch.setattr(fireworks, "UPSTREAM_ID_MAP", dict(fireworks.UPSTREAM_ID_MAP))
    monkeypatch.setattr(fireworks, "_DISCOVERED_MANIFEST_ROWS", {})
    monkeypatch.setattr(fireworks, "_live_model_rows", lambda: [
        {"id": fireworks.UPSTREAM_ID_MAP[mid]} for mid in (*fireworks.EXPECTED_MODELS, model, ultra, model + "-us")
    ])
    monkeypatch.setattr(fireworks, "fetch_provider", lambda **kwargs: ProviderPricingResult(
        slug="fireworks", prices={mid: _price() for mid in fireworks.EXPECTED_MODELS},
        source="deterministic", fetched_url=fireworks.URL,
    ))
    html = (
        f"{fireworks.UPSTREAM_ID_MAP[model]} {fireworks.UPSTREAM_ID_MAP[ultra]}"
        "<button>Ultra-fast Uncached Input $0.375 /M Cached Input $0.0075 /M Output $1.50 /M</button>"
        "<button>Standard Uncached Input $0.15 /M Cached Input $0.003 /M Output $0.60 /M</button>"
    )
    monkeypatch.setattr(fireworks, "fetch_html", {fireworks.FLASH_1214_URL: html}.__getitem__)
    result = fireworks.fetch()
    assert result.prices[model] == ModelPrice(150000, 600000, prompt_cached_micro_per_m=3000)
    assert result.prices[ultra] == ModelPrice(375000, 1500000, prompt_cached_micro_per_m=7500)
    assert model + "-us" not in result.prices
    assert fireworks._DISCOVERED_MANIFEST_ROWS[ultra]["pricing_source"] == fireworks.FLASH_1214_URL
    assert fireworks._DISCOVERED_MANIFEST_ROWS[model]["upstream_id"] == "accounts/fireworks/models/deepseek-v4p1-flash-1214"


def test_fireworks_glm53_fast_uses_its_own_price_card_and_native_router(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    model_id = "z-ai/glm-5.3-fast"
    native_id = "accounts/fireworks/routers/glm-5p3-fast"
    monkeypatch.setattr(fireworks, "MANIFEST_PATH", tmp_path / "fireworks.json")
    monkeypatch.setattr(fireworks, "UPSTREAM_ID_MAP", dict(fireworks.UPSTREAM_ID_MAP))
    monkeypatch.setattr(fireworks, "_live_model_rows", lambda: [
        {"id": fireworks.UPSTREAM_ID_MAP[model]} for model in fireworks.EXPECTED_MODELS
    ])
    monkeypatch.setattr(fireworks, "fetch_provider", lambda **_kwargs: ProviderPricingResult(
        slug="fireworks",
        prices={model: _price() for model in fireworks.EXPECTED_MODELS if model != model_id},
        source="deterministic",
        fetched_url=fireworks.URL,
    ))
    fetched: list[str] = []

    def fetch_card(url: str) -> str:
        fetched.append(url)
        return _glm53_price_cards()

    monkeypatch.setattr(fireworks, "fetch_html", fetch_card)
    result = fireworks.fetch()
    assert fetched == [fireworks.GLM53_PRICING_URL]
    assert result.prices[model_id] == ModelPrice(
        2_100_000, 6_600_000, prompt_cached_micro_per_m=390_000,
    )
    fireworks.write_provider_manifest(result)
    rows = {row["id"]: row for row in json.loads(fireworks.MANIFEST_PATH.read_text())["models"]}
    row = rows[model_id]
    assert row["upstream_id"] == native_id
    assert row["display_name"] == "GLM 5.3 Fast on Fireworks"
    assert row.get("routable") is not False
    assert row["input_token_price_per_m"] == 2_100_000
    assert row["output_token_price_per_m"] == 6_600_000
    assert row["cached_input_token_price_per_m"] == 390_000
    assert row["pricing_source"] == fireworks.GLM53_PRICING_URL


@pytest.mark.parametrize("old,new", [
    ("/M", "/K"),
    ("Cached Input", "Cache unavailable"),
    ("glm-5p3-fast", "glm-5p3"),
    (">Fast<", ">Standard<"),
])
def test_fireworks_glm53_fast_price_card_fails_closed(old: str, new: str) -> None:
    with pytest.raises(RuntimeError, match="fireworks:"):
        fireworks._parse_glm53_fast_price(_glm53_price_cards().replace(old, new))


def test_fireworks_dsv4_flash_announced_cutover_is_exact() -> None:
    model_id = "deepseek/deepseek-v4-flash-0731"

    assert provider_price_microdollars(
        "fireworks",
        model_id,
        at=FIREWORKS_DSV4_FLASH_0731_PRICING_EFFECTIVE_AT - timedelta(seconds=1),
    ) == ProviderPrice(140_000, 280_000, 28_000)
    assert provider_price_microdollars(
        "fireworks",
        model_id,
        at=FIREWORKS_DSV4_FLASH_0731_PRICING_EFFECTIVE_AT,
    ) == ProviderPrice(220_000, 660_000, 7_000)


def test_fireworks_dsv4_flash_cutover_applies_markup_and_cache_floor() -> None:
    endpoint = ModelEndpoint(
        id="historical-fireworks-pricing-fixture",
        model_id="deepseek/deepseek-v4-flash-0731", provider="fireworks", usage_type="Credits",
        upstream_id="accounts/fireworks/models/deepseek-v4-flash-0731",
    )

    before = effective_endpoint(
        endpoint,
        at=datetime(2026, 8, 22, 11, 59, 59, tzinfo=UTC),
    )
    after = effective_endpoint(
        endpoint,
        at=datetime(2026, 8, 22, 12, 0, tzinfo=UTC),
    )

    assert before.prompt_price_microdollars_per_million_tokens == 147_700
    assert before.completion_price_microdollars_per_million_tokens == 295_400
    assert before.price_tiers[0].prompt_cached_price_microdollars_per_million_tokens == 29_540
    assert after.prompt_price_microdollars_per_million_tokens == 232_100
    assert after.completion_price_microdollars_per_million_tokens == 696_300
    assert after.price_tiers[0].prompt_cached_price_microdollars_per_million_tokens == 10_000


def test_fireworks_dsv4_flash_schedule_is_public_and_authorization_locked() -> None:
    assert provider_pricing_schedule(
        "fireworks",
        "deepseek/deepseek-v4-flash-0731",
        at=datetime(2026, 8, 22, 12, 0, tzinfo=UTC),
    ) == {
        "kind": "fixed_cutover",
        "timezone": "UTC",
        "effective_at": "2026-08-22T12:00:00Z",
        "current_period": "new",
        "rate_locked_at": "authorization",
    }


def test_fireworks_fetch_intersects_prices_with_operator_catalog(
    monkeypatch,
) -> None:  # noqa: ANN001
    docs_only_model = "moonshotai/kimi-k2.5"
    priced_ids = {*fireworks.EXPECTED_MODELS, docs_only_model}
    monkeypatch.setenv("FIREWORKS_API_KEY", "test-key")
    monkeypatch.setattr(
        fireworks,
        "fetch_provider",
        lambda **_kwargs: ProviderPricingResult(
            slug="fireworks",
            prices={model_id: _price() for model_id in priced_ids},
            source="deterministic",
        ),
    )
    live_rows = [
        {"id": fireworks.UPSTREAM_ID_MAP[model_id]}
        for model_id in fireworks.EXPECTED_MODELS
        if model_id not in fireworks.VERIFIED_PRICED_LAUNCH_MODELS
    ]
    monkeypatch.setattr(
        fireworks,
        "fetch_json",
        lambda *_args, **_kwargs: {"data": live_rows},
    )

    result = fireworks.fetch()

    assert set(result.prices) == set(fireworks.EXPECTED_MODELS)
    assert any(docs_only_model in note for note in result.notes)
    assert fireworks._DISCOVERED_MANIFEST_ROWS["qwen/qwen3.8-max"][
        "input_modalities"
    ] == ["text", "image"]
    assert (
        fireworks._DISCOVERED_MANIFEST_ROWS["minimax/minimax-m3"]["display_name"]
        == "MiniMax M3 on Fireworks"
    )


def test_fireworks_dated_flash_uses_live_native_id_and_family_price(
    monkeypatch,
) -> None:  # noqa: ANN001
    dated_model = "deepseek/deepseek-v4-flash-0731"
    native_id = "accounts/fireworks/models/deepseek-v4-flash-0731"
    captured: dict[str, object] = {}
    priced_ids = {*fireworks.EXPECTED_MODELS, dated_model}
    monkeypatch.setenv("FIREWORKS_API_KEY", "test-key")
    monkeypatch.setattr(fireworks, "UPSTREAM_ID_MAP", dict(fireworks.UPSTREAM_ID_MAP))

    def fake_fetch_provider(**kwargs: object) -> ProviderPricingResult:
        captured.update(kwargs)
        return ProviderPricingResult(
            slug="fireworks",
            prices={model_id: _price() for model_id in priced_ids},
            source="deterministic",
        )

    monkeypatch.setattr(fireworks, "fetch_provider", fake_fetch_provider)
    live_rows = [
        {"id": fireworks.UPSTREAM_ID_MAP[model_id]}
        for model_id in fireworks.EXPECTED_MODELS
        if model_id not in fireworks.VERIFIED_PRICED_LAUNCH_MODELS
    ]
    live_rows.append({"id": native_id})
    monkeypatch.setattr(
        fireworks,
        "fetch_json",
        lambda *_args, **_kwargs: {"data": live_rows},
    )

    result = fireworks.fetch()

    aliases = captured["required_model_price_aliases"]
    assert isinstance(aliases, dict)
    assert aliases[dated_model] == "deepseek/deepseek-v4-flash"
    required_models = captured["required_models"]
    assert isinstance(required_models, frozenset)
    assert dated_model in required_models
    assert fireworks.UPSTREAM_ID_MAP[dated_model] == native_id
    assert dated_model in result.prices


def test_fireworks_parser_reads_kimi_k3_standard_pricing() -> None:
    parsed = fireworks_parser.parse(
        "| [Kimi K3](https://app.fireworks.ai/models/fireworks/kimi-k3) "
        "| $3.00 / $0.30 / $15.00 | $3.75 / $0.375 / $18.75 |"
    )

    assert parsed["moonshotai/kimi-k3"] == {
        "prompt_micro_per_m": 3_000_000,
        "prompt_cached_micro_per_m": 300_000,
        "completion_micro_per_m": 15_000_000,
    }


def test_fireworks_parser_reads_published_glm53_prices_without_inventing_fast() -> None:
    parsed = fireworks_parser.parse(
        "| [GLM 5.3 Flash](https://app.fireworks.ai/models/fireworks/glm-5p3-flash) "
        "| $0.15 / $0.03 / $0.50 | — |\n"
        "| [GLM 5.3](https://app.fireworks.ai/models/fireworks/glm-5p3) "
        "| $1.40 / $0.26 / $4.40 | $1.75 / $0.325 / $5.50 |"
    )

    assert parsed["z-ai/glm-5.3-flash"] == {
        "prompt_micro_per_m": 150_000,
        "prompt_cached_micro_per_m": 30_000,
        "completion_micro_per_m": 500_000,
    }
    assert parsed["z-ai/glm-5.3"]["prompt_cached_micro_per_m"] == 260_000
    assert "z-ai/glm-5.3-fast" not in parsed


@pytest.mark.parametrize("hold", ["awaiting-price", "operator-review"])
def test_fireworks_live_fetch_recovers_priced_flash_but_preserves_operator_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hold: str,
) -> None:
    model_id = "z-ai/glm-5.3-flash"
    manifest_path = tmp_path / "fireworks.json"
    manifest_path.write_text(json.dumps({"models": [{
        "id": model_id,
        "upstream_id": fireworks.UPSTREAM_ID_MAP[model_id],
        "routable": False,
        "routable_reason": hold,
        "unresolved_since": "2026-08-27",
        "max_output_tokens": 65_536,
        "features": ["function-calling"],
    }]}))
    monkeypatch.setattr(fireworks, "MANIFEST_PATH", manifest_path)
    monkeypatch.setattr(fireworks, "UPSTREAM_ID_MAP", dict(fireworks.UPSTREAM_ID_MAP))
    monkeypatch.setattr(fireworks, "_live_model_rows", lambda: [
        {"id": fireworks.UPSTREAM_ID_MAP[model]} for model in fireworks.EXPECTED_MODELS
    ])
    prices = {model: _price() for model in fireworks.EXPECTED_MODELS}
    prices[model_id] = ModelPrice(150_000, 500_000, prompt_cached_micro_per_m=30_000)
    monkeypatch.setattr(fireworks, "fetch_provider", lambda **_kwargs: ProviderPricingResult(
        slug="fireworks", prices=prices, source="deterministic", fetched_url=fireworks.URL,
    ))

    result = fireworks.fetch()
    assert result.source == "api"
    fireworks.write_provider_manifest(result)
    rows = {row["id"]: row for row in json.loads(manifest_path.read_text())["models"]}
    row = rows[model_id]
    assert row["input_token_price_per_m"] == 150_000
    assert row["output_token_price_per_m"] == 500_000
    assert row["cached_input_token_price_per_m"] == 30_000
    assert row["max_output_tokens"] == 65_536
    assert row["features"] == ["function-calling"]
    if hold == "awaiting-price":
        assert row["routable"] is True
        assert "routable_reason" not in row
        assert "unresolved_since" not in row
    else:
        assert row["routable"] is False
        assert row["routable_reason"] == hold


def test_fireworks_parser_distinguishes_fast_routes_and_replacements() -> None:
    parsed = fireworks_parser.parse(
        """
        | Kimi K2.6 | $0.95 / $0.16 / $4.00 |
        | Kimi K2.6 Fast | $2.00 / $0.30 / $8.00 |
        | Kimi K2.7 Code | $0.95 / $0.19 / $4.00 |
        | Kimi K2.7 Code Fast | $1.90 / $0.38 / $8.00 |
        | MiniMax M3 | $0.30 / $0.06 / $1.20 |
        | Muse Glimmer 30B | $0.35 / $0.04 / $1.50 |
        | NVIDIA Nemotron 3.5 Lightning 30B A3B | $0.05 / $0.01 / $0.20 |
        | NVIDIA Nemotron 3 Ultra (Preview) | $0.60 / $0.12 / $2.40 |
        | Qwen 3.8 Max | $2.00 / $0.25 / $6.00 |
        """
    )

    assert parsed["moonshotai/kimi-k2.6"]["prompt_micro_per_m"] == 950_000
    assert parsed["moonshotai/kimi-k2.6-fast"]["prompt_micro_per_m"] == 2_000_000
    assert parsed["moonshotai/kimi-k2.7-code"]["completion_micro_per_m"] == 4_000_000
    assert parsed["moonshotai/kimi-k2.7-code-fast"]["completion_micro_per_m"] == 8_000_000
    assert parsed["minimax/minimax-m3"]["completion_micro_per_m"] == 1_200_000
    assert parsed["meta-models/muse-glimmer-30b"]["completion_micro_per_m"] == 1_500_000
    assert parsed["nvidia/nemotron-3.5-lightning"]["prompt_micro_per_m"] == 50_000
    assert (
        parsed["nvidia/nemotron-3-ultra-550b-a55b"]["completion_micro_per_m"]
        == 2_400_000
    )
    assert parsed["qwen/qwen3.8-max"]["completion_micro_per_m"] == 6_000_000


_GLM53_MODE_ROWS = """
| [GLM 5.3 Flash](https://app.fireworks.ai/models/fireworks/glm-5p3-flash) | $0.15 / $0.03 / $0.50 | $0.1875 / $0.0375 / $0.625 |
| [GLM 5.3 Flash Flex](https://app.fireworks.ai/models/fireworks/glm-5p3-flash) | $0.075 / $0.015 / $0.25 | - |
| [GLM 5.3 Flash (US)](https://app.fireworks.ai/models/fireworks/glm-5p3-flash) | $0.225 / $0.045 / $0.75 | $0.28125 / $0.05625 / $0.9375 |
| [GLM 5.3](https://app.fireworks.ai/models/fireworks/glm-5p3) | $1.40 / $0.26 / $4.40 | $1.75 / $0.325 / $5.50 |
| [GLM 5.3 Flex](https://app.fireworks.ai/models/fireworks/glm-5p3) | $0.70 / $0.13 / $2.20 | - |
| [GLM 5.3 (US)](https://app.fireworks.ai/models/fireworks/glm-5p3) | $2.10 / $0.39 / $6.60 | $2.625 / $0.4875 / $8.25 |
| [GLM 5.3 Fast](https://app.fireworks.ai/models/fireworks/glm-5p3) | $2.10 / $0.39 / $6.60 | - |
| [GLM 5.3 Spot](https://app.fireworks.ai/models/fireworks/glm-5p3) | $0.70 / $0.13 / $2.20 | - |
"""
_GLM53_MODE_PRICES = {
    # (input, cached input, output) in microdollars per million tokens.
    "z-ai/glm-5.3-flash": (150_000, 30_000, 500_000),
    "z-ai/glm-5.3-flash-flex": (75_000, 15_000, 250_000),
    "z-ai/glm-5.3": (1_400_000, 260_000, 4_400_000),
    "z-ai/glm-5.3-flex": (700_000, 130_000, 2_200_000),
    "z-ai/glm-5.3-fast": (2_100_000, 390_000, 6_600_000),
    "z-ai/glm-5.3-spot": (700_000, 130_000, 2_200_000),
}


@pytest.mark.parametrize("reverse", [False, True], ids=["page-order", "reversed"])
def test_fireworks_parser_reads_flex_and_spot_as_models_of_their_own(reverse: bool) -> None:
    # Fireworks sells Flex and Spot under their own model ids at half the
    # Standard rate, in rows that link to the standard model's page. Each row
    # is its own model, and none of them is the standard model's price,
    # whatever order the page lists them in.
    rows = [row for row in _GLM53_MODE_ROWS.splitlines() if row.strip()]
    parsed = fireworks_parser.parse("\n".join(reversed(rows) if reverse else rows))

    assert {
        model_id: (
            row["prompt_micro_per_m"], row["prompt_cached_micro_per_m"], row["completion_micro_per_m"],
        )
        for model_id, row in parsed.items() if model_id.startswith("z-ai/")
    } == _GLM53_MODE_PRICES


@pytest.mark.parametrize("mode", ["Flex", "Spot"])
def test_fireworks_parser_never_reads_a_half_price_row_as_the_standard_model(mode: str) -> None:
    # A model the label table does not name: its Flex or Spot row comes first
    # and links to the standard page. Only the standard row prices the model.
    parsed = fireworks_parser.parse(
        f"""
        | [Qwen 3.9 Max {mode}](https://app.fireworks.ai/models/fireworks/qwen3p9-max) |
          $0.25 / $0.025 / $0.75 |
        | [Qwen 3.9 Max](https://app.fireworks.ai/models/fireworks/qwen3p9-max) |
          $0.50 / $0.05 / $1.50 |
        """
    )

    assert parsed["qwen/qwen3.9-max"]["prompt_micro_per_m"] == 500_000
    assert parsed["qwen/qwen3.9-max"]["completion_micro_per_m"] == 1_500_000
    # With no standard row at all, the half-price row publishes nothing.
    alone = fireworks_parser.parse(
        f"| [Qwen 3.9 Max {mode}](https://app.fireworks.ai/models/fireworks/qwen3p9-max) |"
        " $0.25 / $0.025 / $0.75 |"
    )
    assert not any(model_id.startswith("qwen/") for model_id in alone)


def test_fireworks_fetch_publishes_flex_and_spot_under_their_own_native_ids(
    monkeypatch,
) -> None:  # noqa: ANN001
    modes = {
        "z-ai/glm-5.3-flex": "accounts/fireworks/routers/glm-5p3-flex",
        "z-ai/glm-5.3-flash-flex": "accounts/fireworks/routers/glm-5p3-flash-flex",
        "z-ai/glm-5.3-spot": "accounts/fireworks/models/glm-5p3-spot",
    }
    parsed = fireworks_parser.parse(_GLM53_MODE_ROWS)
    prices = {model_id: _price() for model_id in fireworks.EXPECTED_MODELS}
    prices.update({
        model_id: ModelPrice(
            parsed[model_id]["prompt_micro_per_m"],
            parsed[model_id]["completion_micro_per_m"],
            prompt_cached_micro_per_m=parsed[model_id]["prompt_cached_micro_per_m"],
        )
        for model_id in modes
    })
    monkeypatch.setenv("FIREWORKS_API_KEY", "test-key")
    monkeypatch.setattr(
        fireworks, "fetch_provider",
        lambda **_kwargs: ProviderPricingResult(slug="fireworks", prices=dict(prices), source="deterministic"),
    )
    live_rows = [
        {"id": fireworks.UPSTREAM_ID_MAP[model_id]}
        for model_id in fireworks.EXPECTED_MODELS
        if model_id not in fireworks.VERIFIED_PRICED_LAUNCH_MODELS
    ] + [{"id": native_id} for native_id in modes.values()]
    monkeypatch.setattr(fireworks, "fetch_json", lambda *_args, **_kwargs: {"data": live_rows})

    result = fireworks.fetch()

    rows = fireworks._DISCOVERED_MANIFEST_ROWS
    for model_id, native_id in modes.items():
        assert rows[model_id]["upstream_id"] == native_id
        assert result.prices[model_id].prompt_micro_per_m == _GLM53_MODE_PRICES[model_id][0]
        assert result.prices[model_id].completion_micro_per_m == _GLM53_MODE_PRICES[model_id][2]
    assert rows["z-ai/glm-5.3-flex"]["display_name"] == "GLM 5.3 Flex on Fireworks"
    assert rows["z-ai/glm-5.3-flash-flex"]["display_name"] == "GLM 5.3 Flash Flex on Fireworks"
    assert rows["z-ai/glm-5.3-spot"]["display_name"] == "GLM 5.3 Spot on Fireworks"
    # The standard models keep their own native ids and prices.
    assert rows["z-ai/glm-5.3"]["upstream_id"] == "accounts/fireworks/models/glm-5p3"
    assert rows["z-ai/glm-5.3-flash"]["upstream_id"] == "accounts/fireworks/models/glm-5p3-flash"


@pytest.mark.parametrize("listed", [True, False])
def test_fireworks_deepseek_ultrafast_requires_its_own_price_and_native_router(
    monkeypatch: pytest.MonkeyPatch, listed: bool,
) -> None:
    model = "deepseek/deepseek-v4-1-flash-1017-ultrafast"
    native = "accounts/fireworks/routers/deepseek-v4p1-flash-1017-ultrafast"
    link = "https://app.fireworks.ai/models/fireworks/deepseek-v4p1-flash-1017"
    standard = f"| [DeepSeek V4.1 Flash 1017]({link}) | $0.30 / $0.006 / $1.20 |"
    ultra = f"| [DeepSeek V4.1 Flash 1017 Ultra-fast]({link}) | $1.20 / $0.024 / $4.80 |"
    assert model not in fireworks_parser.parse(standard)
    parsed = fireworks_parser.parse(ultra + "\n" + standard)
    assert parsed["deepseek/deepseek-v4p1-flash-1017"]["prompt_micro_per_m"] == 300_000
    assert parsed[model] == {
        "prompt_micro_per_m": 1_200_000, "prompt_cached_micro_per_m": 24_000,
        "completion_micro_per_m": 4_800_000,
    }
    prices = {mid: _price() for mid in fireworks.EXPECTED_MODELS}
    prices[model] = ModelPrice(**parsed[model])
    live = [{"id": fireworks.UPSTREAM_ID_MAP[mid]} for mid in fireworks.EXPECTED_MODELS]
    if listed:
        live.append({"id": native, "supports_tools": True})
    monkeypatch.setattr(fireworks, "_live_model_rows", lambda: live)
    monkeypatch.setattr(fireworks, "UPSTREAM_ID_MAP", dict(fireworks.UPSTREAM_ID_MAP))
    monkeypatch.setattr(fireworks, "fetch_provider", lambda **kw: ProviderPricingResult(
        slug="fireworks", prices=prices, source="deterministic",
    ))
    result = fireworks.fetch()
    rows = fireworks._DISCOVERED_MANIFEST_ROWS
    assert (model in rows) == (model in result.prices) == listed
    if listed:
        assert rows[model]["upstream_id"] == native
        assert rows[model]["supported_features"] == ["tools"]
        assert rows[model]["input_modalities"] == ["text", "image"]


def test_fireworks_parser_auto_discovers_linked_standard_family_rows() -> None:
    parsed = fireworks_parser.parse(
        """
        | [GLM 5.3](https://app.fireworks.ai/models/fireworks/glm-5p3) |
          $0.40 / $0.04 / $1.20 |
        | [Qwen 3.9 Max](https://app.fireworks.ai/models/fireworks/qwen3p9-max) |
          $0.50 / $0.05 / $1.50 |
        | [Kimi K4 Fast](https://app.fireworks.ai/models/fireworks/kimi-k4) |
          $2.00 / $0.20 / $8.00 |
        """
    )

    assert parsed["z-ai/glm-5.3"]["completion_micro_per_m"] == 1_200_000
    assert parsed["qwen/qwen3.9-max"]["prompt_micro_per_m"] == 500_000
    assert "moonshotai/kimi-k4" not in parsed


def test_fireworks_fetch_keeps_verified_launch_model_while_catalog_lags(
    monkeypatch,
) -> None:  # noqa: ANN001
    priced_ids = {*fireworks.EXPECTED_MODELS, "moonshotai/kimi-k3"}
    monkeypatch.setenv("FIREWORKS_API_KEY", "test-key")
    monkeypatch.setattr(
        fireworks,
        "fetch_provider",
        lambda **_kwargs: ProviderPricingResult(
            slug="fireworks",
            prices={model_id: _price() for model_id in priced_ids},
            source="deterministic",
        ),
    )
    live_rows = [
        {"id": fireworks.UPSTREAM_ID_MAP[model_id]}
        for model_id in fireworks.EXPECTED_MODELS
        if model_id not in fireworks.VERIFIED_PRICED_LAUNCH_MODELS
    ]
    monkeypatch.setattr(
        fireworks,
        "fetch_json",
        lambda *_args, **_kwargs: {"data": live_rows},
    )

    result = fireworks.fetch()

    assert "moonshotai/kimi-k3" in result.prices
    assert "moonshotai/kimi-k3" in fireworks._DISCOVERED_MANIFEST_ROWS


def test_fireworks_fetch_preserves_live_unpriced_model_as_dark_metadata(
    monkeypatch,
) -> None:  # noqa: ANN001
    native_id = "accounts/fireworks/models/glm-5p3-flash"
    monkeypatch.setenv("FIREWORKS_API_KEY", "test-key")
    monkeypatch.setattr(fireworks, "UPSTREAM_ID_MAP", dict(fireworks.UPSTREAM_ID_MAP))
    monkeypatch.setattr(
        fireworks,
        "fetch_provider",
        lambda **_kwargs: ProviderPricingResult(
            slug="fireworks",
            prices={model_id: _price() for model_id in fireworks.EXPECTED_MODELS
                    if model_id != "z-ai/glm-5.3-flash"},
            source="deterministic",
        ),
    )
    live_rows = [
        {"id": fireworks.UPSTREAM_ID_MAP[model_id]}
        for model_id in fireworks.EXPECTED_MODELS
        if model_id not in fireworks.VERIFIED_PRICED_LAUNCH_MODELS
    ]
    live_rows.append(
        {
            "id": native_id,
            "name": "GLM 5.3 Flash",
            "context_length": 1_048_576,
        }
    )
    live_rows.extend(
        [
            {
                "id": "accounts/fireworks/models/qwen3-embedding-8b",
                "kind": "EMBEDDING_MODEL",
                "supports_chat": True,
            },
            {
                "id": "accounts/fireworks/models/qwen3p8-2p4t-a95b",
                "kind": "HF_BASE_MODEL",
                "supports_chat": True,
            },
        ]
    )
    monkeypatch.setattr(
        fireworks,
        "fetch_json",
        lambda *_args, **_kwargs: {"data": live_rows},
    )

    result = fireworks.fetch()

    assert "z-ai/glm-5.3-flash" not in result.prices
    assert fireworks._DISCOVERED_MANIFEST_ROWS["z-ai/glm-5.3-flash"] == {
        "id": "z-ai/glm-5.3-flash",
        "upstream_id": native_id,
        "display_name": "GLM 5.3 Flash on Fireworks",
        "endpoints": ["chat/completions"],
        "context_length": 1_048_576,
        "supported_features": [],
    }
    assert fireworks.UPSTREAM_ID_MAP["z-ai/glm-5.3-flash"] == native_id
    assert "qwen/qwen3-embedding-8b" not in fireworks._DISCOVERED_MANIFEST_ROWS
    assert "qwen/qwen3p8-2p4t-a95b" not in fireworks._DISCOVERED_MANIFEST_ROWS


def test_fireworks_manifest_keeps_unpriced_model_dark(
    tmp_path: Path,
    monkeypatch,
) -> None:  # noqa: ANN001
    manifest_path = tmp_path / "fireworks.json"
    manifest_path.write_text(
        json.dumps({"provider": "fireworks", "models": []}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(fireworks, "MANIFEST_PATH", manifest_path)
    monkeypatch.setattr(
        fireworks,
        "_DISCOVERED_MANIFEST_ROWS",
        {
            "z-ai/glm-5.3-flash": {
                "id": "z-ai/glm-5.3-flash",
                "upstream_id": "accounts/fireworks/models/glm-5p3-flash",
                "display_name": "GLM 5.3 Flash on Fireworks",
                "endpoints": ["chat/completions"],
                "context_length": 1_048_576,
            }
        },
    )
    result = ProviderPricingResult(
        slug="fireworks",
        prices={},
        source="api",
        fetched_url=fireworks.URL,
    )

    fireworks.write_provider_manifest(result)

    row = json.loads(manifest_path.read_text(encoding="utf-8"))["models"][0]
    assert row["id"] == "z-ai/glm-5.3-flash"
    assert row["routable"] is False
    assert row["routable_reason"] == "awaiting-price"
    assert row["unresolved_since"]
    assert "input_token_price_per_m" not in row
    assert "output_token_price_per_m" not in row


def test_fireworks_manifest_appends_discovered_models_and_tombstones_delisted(
    tmp_path: Path,
    monkeypatch,
) -> None:  # noqa: ANN001
    manifest_path = tmp_path / "fireworks.json"
    manifest_path.write_text(
        json.dumps(
            {
                "provider": "fireworks",
                "models": [
                    {
                        "id": "moonshotai/kimi-k2.6",
                        "upstream_id": "accounts/fireworks/models/kimi-k2p6",
                        "input_token_price_per_m": 1,
                        "output_token_price_per_m": 1,
                    },
                    {
                        "id": "moonshotai/kimi-k2.5",
                        "upstream_id": "accounts/fireworks/models/kimi-k2p5",
                        "input_token_price_per_m": 1,
                        "output_token_price_per_m": 1,
                        "missing_since": "2026-08-24",
                    },
                    {
                        "id": "z-ai/glm-5.2-fast",
                        "upstream_id": "accounts/fireworks/routers/glm-5p2-fast",
                        "input_token_price_per_m": 1,
                        "output_token_price_per_m": 1,
                    },
                    {
                        "id": "moonshotai/kimi-k3",
                        "upstream_id": "accounts/fireworks/models/kimi-k3",
                        "input_token_price_per_m": 1,
                        "output_token_price_per_m": 1,
                    },
                ],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(fireworks, "MANIFEST_PATH", manifest_path)
    monkeypatch.setattr(
        fireworks,
        "_DISCOVERED_MANIFEST_ROWS",
        {
            "moonshotai/kimi-k2.6": {
                "id": "moonshotai/kimi-k2.6",
                "upstream_id": "accounts/fireworks/models/kimi-k2p6",
            },
            "z-ai/glm-5.2-fast": {
                "id": "z-ai/glm-5.2-fast",
                "upstream_id": "accounts/fireworks/routers/glm-5p2-fast",
            },
            "moonshotai/kimi-k3": {
                "id": "moonshotai/kimi-k3",
                "upstream_id": "accounts/fireworks/models/kimi-k3",
            },
            "minimax/minimax-m3": {
                "id": "minimax/minimax-m3",
                "upstream_id": "accounts/fireworks/models/minimax-m3",
                "display_name": "MiniMax M3 on Fireworks",
                "context_length": 512_000,
            },
        },
    )
    result = ProviderPricingResult(
        slug="fireworks",
        prices={
            "moonshotai/kimi-k2.6": _price(),
            "z-ai/glm-5.2-fast": _price(),
            "moonshotai/kimi-k3": ModelPrice(
                prompt_micro_per_m=3_000_000,
                completion_micro_per_m=15_000_000,
                prompt_cached_micro_per_m=300_000,
            ),
            "minimax/minimax-m3": _price(),
        },
        source="api",
        fetched_url=fireworks.URL,
    )

    notes = fireworks.write_provider_manifest(result)

    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    by_id = {row["id"]: row for row in raw["models"]}
    assert set(by_id) == {
        "moonshotai/kimi-k2.6",
        "moonshotai/kimi-k2.5",
        "moonshotai/kimi-k3",
        "minimax/minimax-m3",
        "z-ai/glm-5.2-fast",
    }
    assert by_id["moonshotai/kimi-k2.6"]["input_token_price_per_m"] == 1_000_000
    assert by_id["moonshotai/kimi-k3"]["input_token_price_per_m"] == 3_000_000
    assert by_id["moonshotai/kimi-k3"]["cached_input_token_price_per_m"] == 300_000
    assert by_id["minimax/minimax-m3"]["context_length"] == 512_000
    assert by_id["minimax/minimax-m3"]["display_name"] == "MiniMax M3 on Fireworks"
    assert by_id["moonshotai/kimi-k2.5"]["routable"] is False
    assert by_id["moonshotai/kimi-k2.5"]["routable_reason"] == "delisted-upstream"
    assert notes == [
        "fireworks: refreshed provider_models/fireworks.json "
        "(4 priced rows, appended 1, tombstoned 1 unavailable)"
    ]
