"""Google's Markdoc Standard tables must retain context and cached rates."""

from __future__ import annotations

import copy
import json
from datetime import date
from html import escape
from pathlib import Path

import pytest

from scripts.check_price_spike import _load_provider_manifests
from scripts.pricing import base, refresh
from scripts.pricing.base import (
    ModelPrice,
    PriceTier,
    ProviderPricingResult,
    _coerce_to_model_prices,
    normalize_parser_input,
)
from scripts.pricing.gemini_prices import current_price_source, price_sources_before_changes
from scripts.pricing.parsers import gemini as parser
from scripts.pricing.providers import gemini as provider

MODEL = "google/gemini-2.5-pro"


def _table(prompt: str, completion: str, cached: str) -> str:
    return f"""
  {{% table %}}
  * Feature
  * Free Tier
  * Paid Tier, per 1M tokens in USD

  ---

  * Input price
  * Free of charge
  * {prompt}

  ---

  * Output price (including thinking tokens)
  * Free of charge
  * {completion}

  ---

  * Context caching price
  * Not available
  * {cached}
  {{% /table %}}
"""


def _tab(title: str, table: str) -> str:
    return f'  {{% tab title="{title}" %}}\n{table}\n  {{% /tab %}}\n'


def _page(*, standard: bool = True) -> str:
    # Minimal shapes from the official aistudio.google.com/docs/pricing page.
    tiered = _table(
        "$1.25, prompts <= 200k tokens\n  $2.50, prompts > 200k tokens",
        "$10.00, prompts <= 200k tokens\n  $15.00, prompts > 200k",
        "$0.125, prompts <= 200k tokens\n  $0.25, prompts > 200k\n"
        "  $4.50 / 1,000,000 tokens per hour (storage price)",
    )
    return (
        '## Gemini 2.5 Pro  {% id="gemini-2.5-pro" %}\n{% tabs %}\n'
        + _tab("Batch", _table("$0.625", "$5.00", "Not available"))
        + (_tab("Standard", tiered) if standard else "")
        + _tab("Priority", _table("$9.00", "$90.00", "$0.90"))
        + "{% /tabs %}\n"
    )


def _prices(source: str) -> dict[str, ModelPrice]:
    prices, errors = _coerce_to_model_prices(parser.parse(normalize_parser_input(source)))
    assert errors == []
    assert prices is not None
    return prices


def test_helium_uses_only_the_published_unversioned_standard_tariff() -> None:
    source = (
        '## Gemini Helium {% id="gemini-helium" %}\n'
        + _tab("Batch", _table("$0.75", "$3.75", "Not available"))
        + _tab("Standard", _table("$1.50", "$7.50", "$0.075\n  Implicit caching only."))
    )
    prices = _prices(source)
    assert set(prices) == {"google/gemini-helium"}
    assert prices["google/gemini-helium"].tiers == [
        PriceTier(None, 1_500_000, 7_500_000, 75_000),
    ]
    assert not _prices(source.replace("Gemini Helium", "Gemini Helium Live"))


@pytest.mark.parametrize("name", ["Carbon", "Neon", "Hydrogen"])
def test_short_element_heading_requires_the_exact_google_id(name: str) -> None:
    native = f"gemini-4-{name.lower()}"
    tab = _tab("Standard", _table("$1.50", "$7.50", "$0.075"))
    assert set(_prices(f'## Gemini {name} {{% id="{native}" %}}\n' + tab)) == {f"google/{native}"}
    assert not _prices(f"## Gemini {name}\n" + tab)
    assert not _prices(f'## Gemini {name} {{% id="gemini-helium" %}}\n' + tab)
    assert not _prices(f'## Gemini Helium {{% id="{native}" %}}\n' + tab)


def test_markdoc_selects_standard_and_preserves_both_cached_context_tiers() -> None:
    prices = _prices(_page())
    assert prices[MODEL].tiers == [
        PriceTier(200_000, 1_250_000, 10_000_000, 125_000),
        PriceTier(None, 2_500_000, 15_000_000, 250_000),
    ]


@pytest.mark.parametrize("less,greater", [("&lt;", "&gt;"), ("&#60;", "&#62;")])
@pytest.mark.parametrize("model,heading,rates", [
    (MODEL, "Gemini 2.5 Pro", ("1.25", "2.50", "10.00", "15.00", "0.125", "0.25")),
    ("google/gemini-3.1-pro-preview", "Gemini 3.1 Pro Preview",
     ("2.00", "4.00", "12.00", "18.00", "0.20", "0.40")),
])
def test_encoded_context_comparisons_survive_parser_and_manifest(
    tmp_path: Path, less: str, greater: str, model: str, heading: str, rates: tuple[str, ...],
) -> None:
    def cell(low: str, high: str) -> str:
        return f"${low}, prompts {less}= 200k tokens\n  ${high}, prompts {greater} 200k"

    source = f'## {heading} {{% id="pro" %}}\n' + _tab("Standard", _table(
        cell(*rates[:2]), cell(*rates[2:4]), cell(*rates[4:])
        + "\n  $4.50 / 1,000,000 tokens per hour (storage price)",
    ))
    price = _prices(source)[model]
    expected = [
        PriceTier(200_000, int(float(rates[0]) * 1_000_000),
                  int(float(rates[2]) * 1_000_000), int(float(rates[4]) * 1_000_000)),
        PriceTier(None, int(float(rates[1]) * 1_000_000),
                  int(float(rates[3]) * 1_000_000), int(float(rates[5]) * 1_000_000)),
    ]
    assert price.tiers == expected
    row = {"id": model}
    assert provider._refresh_price(row, _result({model: price}), model)
    assert [tier["max_prompt_tokens"] for tier in row["price_tiers"]] == [200_000, None]
    assert len(_load_row(tmp_path, row)) == 5


@pytest.mark.parametrize("completion", ["$10.00", "$10.00, prompts <= 100k tokens "
                                      "$15.00, prompts > 100k tokens"])
def test_mismatched_context_tiers_are_not_flat_prices(completion: str) -> None:
    source = "## Gemini 2.5 Pro\n" + _tab("Standard", _table(
        "$1.25, prompts <= 200k tokens $2.50, prompts > 200k tokens",
        completion, "$0.125",
    ))
    assert MODEL not in parser.parse(source)


def test_markdoc_does_not_use_batch_or_another_models_standard_table() -> None:
    source = _page(standard=False) + (
        '## Gemini 3.7 Flash  {% id="gemini-3.7-flash" %}\n'
        + _tab("Standard", _table("$0.40", "$2.50", "$0.04"))
    )
    assert _prices(source) == {
        "google/gemini-3.7-flash": ModelPrice(400_000, 2_500_000,
                                           prompt_cached_micro_per_m=40_000),
    }


@pytest.mark.parametrize("heading", [
    "Gemini 3.8 Flash TTS", "Gemini 2.5 Flash Image",
    # Video generation, served only by the Interactions API (QUILL-ROUTER-GG).
    "Gemini Omni 1.1 Flash", "Gemini Omni 1.2 Flash",
])
def test_markdoc_media_headings_are_not_text_prices(heading: str) -> None:
    source = f'## {heading} {{% id="media" %}}\n' + _tab(
        "Standard", _table("$1", "$2", "$0.10"),
    )
    assert parser.parse(source) == {}


GEMINI_MARKDOC_2026_11_07 = (
    Path(__file__).parent / "fixtures/pricing/gemini_aistudio_markdoc_2026-11-07.md"
)


def test_official_page_omni_video_models_are_not_priced_as_chat() -> None:
    # The 2026-11-07 page prices Omni 1.1/1.2 Flash input and text output in
    # the same table shape as chat models. Google serves Omni only through the
    # Interactions API ("This model only supports Interactions API."), so a
    # chat price made google/gemini-omni-1.1-flash a routable chat/completions
    # route that failed every request (Sentry QUILL-ROUTER-GG).
    from datetime import date

    from scripts.pricing.gemini_prices import current_price_source

    source = current_price_source(
        GEMINI_MARKDOC_2026_11_07.read_text(encoding="utf-8"), today=date(2026, 11, 7),
    )
    prices = parser.parse(source)
    assert not [model_id for model_id in prices if "omni" in model_id]
    assert "google/gemini-3.8-flash" in prices


def _studio_table(*rows: tuple[str, str]) -> str:
    return (
        "<table><thead><tr><th>Feature</th><th>Free Tier</th><th>Paid Tier, per 1M tokens in USD</th></tr></thead>"
        "<tbody>" + "".join(
            f"<tr><td>{label}</td><td>Not available</td><td>\n{value}\n</td></tr>"
            for label, value in rows
        ) + "</tbody></table>\n"
    )


def test_embedded_standard_table_only_dates_and_cache() -> None:
    table = _studio_table(
        ("Input price", "$0.75 through December 31, 2026.\n$1.50 starting January 1, 2027."),
        ("Output price", "$3.75"), ("Context caching price", "$0.075"),
    )
    section = "## Gemini 3.6 Flash {#gemini-3.6-flash}\nBatch\n" + table.replace("0.75", "0.01")
    section += "\nStandard\n\n" + table
    shell = "<html><script>Standard</script><noscript><pre>" + escape(section) + "</pre></noscript></html>"
    for day, prompt in [(date(2026, 12, 31), 750000), (date(2027, 1, 1), 1500000)]:
        assert parser.parse(current_price_source(shell, today=day)) == {"google/gemini-3.6-flash": {
            "prompt_micro_per_m": prompt, "completion_micro_per_m": 3750000,
            "prompt_cached_micro_per_m": 75000,
        }}
    with pytest.raises(ValueError, match="ambiguous Standard"):
        current_price_source(section + "Standard\n" + table)


def _dated(name: str, through: str, starting: str) -> str:
    def rate(before: str, now: str) -> str:
        return f"${before} through {through}. ${now} starting {starting}."

    return f'## {name} {{% id="{name.lower().replace(" ", "-")}" %}}\n' + _tab(
        "Standard", _table(rate("0.75", "1.50"), rate("3.75", "7.50"), rate("0.075", "0.15")))


def _before(source: str, day: date) -> list[dict[str, int]]:
    pages = price_sources_before_changes(source, today=day)
    prices = [_coerce_to_model_prices(parser.parse(normalize_parser_input(page)))[0] or {} for page in pages]
    return [{model: price.prompt_micro_per_m for model, price in page.items()} for page in prices]


def test_the_page_states_what_a_model_cost_before_each_change_that_has_come() -> None:
    source = (_dated("Gemini 3.6 Flash", "November 30, 2026", "December 1, 2026")
              + _dated("Gemini 3.8 Flash", "December 31, 2026", "January 1, 2027"))
    older, newer = "google/gemini-3.6-flash", "google/gemini-3.8-flash"
    december, january = {older: 750_000, newer: 750_000}, {older: 1_500_000, newer: 750_000}
    assert _before(source, date(2026, 11, 30)) == []
    assert _before(source, date(2026, 12, 1)) == _before(source, date(2026, 12, 31)) == [december]
    assert _before(source, date(2027, 1, 1)) == _before(source, date(2027, 3, 1)) == [december, january]


@pytest.mark.parametrize(("covers", "before"), [(" (text / image)", 750_000), ("", 750_000), (" (audio)", 0)])
def test_a_dated_rate_for_audio_says_nothing_about_the_text_price(covers: str, before: int) -> None:
    source = _dated("Gemini 3.8 Flash", "December 31, 2026", "January 1, 2027").replace(
        "$0.75 through", f"$0.75{covers} through").replace("$1.50 starting", f"$3.00{covers} starting")
    source = source.replace("January 1, 2027.", "January 1, 2027. $0.75 (text)", 1)
    assert _before(source, date(2027, 1, 1)) == [{"google/gemini-3.8-flash": before}]


def test_the_reader_passes_on_what_its_page_announced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    models = {mid: {"id": mid, "upstream_id": mid.removeprefix("google/"), "routable": True}
              for mid in ("google/gemini-3.6-flash", "google/gemini-3.8-flash")}
    manifest = tmp_path / "google-ai-studio.json"
    manifest.write_text(json.dumps({"models": list(models.values())}))
    source = (_dated("Gemini 3.6 Flash", "December 31, 2998", "January 1, 2999")
              + _dated("Gemini 3.8 Flash", "October 31, 2026", "November 1, 2026"))
    monkeypatch.setattr(provider, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(provider, "EXPECTED_MODELS", [])
    monkeypatch.setattr(provider, "_live_model_rows", lambda: models)
    monkeypatch.setattr(provider, "_new_required_price_ids", lambda rows: [])
    monkeypatch.setattr(provider, "_probe_generate_content", lambda **kwargs: True)
    monkeypatch.setattr(base, "fetch_html", lambda url, extra_headers=None: source)
    result = provider.fetch()
    assert {mid: price.prompt_micro_per_m for mid, price in result.prices.items()} == {
        "google/gemini-3.6-flash": 750_000, "google/gemini-3.8-flash": 1_500_000}
    assert [price.prompt_micro_per_m for price in result.announced["google/gemini-3.8-flash"]] == [750_000]


def test_old_prices_that_cannot_be_read_do_not_stop_the_current_ones(monkeypatch: pytest.MonkeyPatch) -> None:
    source = _dated("Gemini 3.8 Flash", "December 31, 2998", "January 1, 2999")
    monkeypatch.setattr(base, "fetch_html", lambda url, extra_headers=None: source)
    result = base.fetch_provider(
        slug="gemini", url=provider.URL, expected_models=[], require_runtime_models=False,
        source_transform=current_price_source, sources_before_changes=lambda page: [page],  # Its dates are unresolved.
    )
    assert result.source == "deterministic" and result.announced == {}
    assert result.prices["google/gemini-3.8-flash"].prompt_micro_per_m == 750_000


def test_embedded_image_and_input_only_standard_tables() -> None:
    table = _studio_table(
        ("Input price", "$1.50 (text/image/video)"),
        ("Output price", "$7.50 (text and thinking)\n$30.00 (images)\n$0.0336 per 1K image, $0.0504 per 2K image"),
    )
    source = "# Gemini Nano Banana 3\n## Pricing {#pricing}\nStandard\n" + table
    assert provider._nano_price(source) == ModelPrice(1500000, 30000000)
    square = "## Gemini 3.1 Flash Lite Image {#gemini-3.1-flash-lite-image}\nStandard\n" + table
    assert provider._square_image_price(
        square + "1K images consume 1120 tokens", "google/gemini-3.1-flash-lite-image",
    ) == ModelPrice(1500000, 30000000)
    decision = "## Pricing {#pricing}\nStandard\n" + _studio_table(
        ("Input price (text, image, video, audio, PDF)", "$0.10"), ("Output price", "Not applicable (0 output tokens)"),
    )
    assert provider._decision_price(decision) == ModelPrice(100000, 0)
    for bad in ("Batch", "Flex"):
        with pytest.raises(ValueError):
            provider._nano_price(source.replace("Standard", bad))
    with pytest.raises(ValueError):
        provider._decision_price(decision.replace("USD", "EUR"))


@pytest.mark.live_catalog
def test_ai_studio_omni_routes_are_not_routable_chat() -> None:
    from trusted_router.catalog import MODEL_ENDPOINTS

    rows = json.loads(provider.MANIFEST_PATH.read_text(encoding="utf-8"))["models"]
    omni = {row["id"]: row for row in rows if "omni" in row["id"]}
    assert "google/gemini-omni-1.1-flash" in omni
    assert all(row.get("routable") is False for row in omni.values())
    assert not [
        endpoint for endpoint in MODEL_ENDPOINTS.values()
        if endpoint.provider == "google-ai-studio" and "omni" in endpoint.model_id
    ]


def _result(prices: dict[str, ModelPrice]) -> ProviderPricingResult:
    return ProviderPricingResult(slug="gemini", prices=prices, source="deterministic")


def _load_row(tmp_path: Path, row: dict) -> dict[str, dict[str, str]]:
    (tmp_path / "google-ai-studio.json").write_text(json.dumps({
        "provider": "google-ai-studio",
        "models": [row],
    }))
    return _load_provider_manifests(tmp_path)


def test_markdoc_manifest_round_trip_keeps_cached_rates_visible_to_spike_gate(
    tmp_path: Path,
) -> None:
    row = {"id": MODEL}
    assert provider._refresh_price(row, _result(_prices(_page())), MODEL)
    rates = _load_row(tmp_path, row)
    assert len(rates) == 5
    cached = {key.rsplit(" tier[", 1)[-1]: value["prompt"]
              for key, value in rates.items() if key.endswith("cached-input")}
    assert cached == {
        "max=200000] cached-input": "1.25E-7",
        "uncapped] cached-input": "2.5E-7",
    }


@pytest.mark.parametrize("cached", [None, 0, 125_000])
def test_optional_cached_rate_never_serializes_null(tmp_path: Path, cached: int | None) -> None:
    price = ModelPrice(tiers=[
        PriceTier(200_000, 1_250_000, 10_000_000, cached),
        PriceTier(None, 2_500_000, 15_000_000, cached),
    ])
    row = {"id": MODEL}
    assert provider._refresh_price(row, _result({MODEL: price}), MODEL)
    tiers = row["price_tiers"]
    assert all("cached_input_token_price_per_m" in tier for tier in tiers) == (cached is not None)
    assert all(tier.get("cached_input_token_price_per_m", 0) is not None for tier in tiers)
    _load_row(tmp_path, row)


@pytest.mark.parametrize("old_tiered", [False, True])
@pytest.mark.parametrize("new_tiered", [False, True])
def test_missing_cache_evidence_cannot_silently_remove_existing_discount(
    old_tiered: bool, new_tiered: bool,
) -> None:
    row = {"id": MODEL, "input_token_price_per_m": 1_250_000,
           "output_token_price_per_m": 10_000_000}
    if old_tiered:
        row["price_tiers"] = [{"cached_input_token_price_per_m": 125_000}]
    else:
        row["cached_input_token_price_per_m"] = 125_000
    before = copy.deepcopy(row)
    tiers = [PriceTier(None, 1_250_000, 10_000_000)]
    if new_tiered:
        tiers.insert(0, PriceTier(200_000, 1_250_000, 10_000_000, 125_000))
    with pytest.raises(ValueError, match="cached.*missing"):
        provider._refresh_price(row, _result({MODEL: ModelPrice(tiers=tiers)}), MODEL)
    assert row == before


def test_price_spike_gate_still_rejects_explicit_null_cache(tmp_path: Path) -> None:
    row = {"id": MODEL, "input_token_price_per_m": 1_250_000,
           "output_token_price_per_m": 10_000_000,
           "cached_input_token_price_per_m": None}
    with pytest.raises(ValueError, match="price must be a non-negative number"):
        _load_row(tmp_path, row)


@pytest.mark.parametrize("threshold", [None, 100_000, 300_000])
def test_context_boundary_loss_is_rejected_before_row_mutation(threshold: int | None) -> None:
    row = {"id": MODEL}
    assert provider._refresh_price(row, _result(_prices(_page())), MODEL)
    before = copy.deepcopy(row)
    tiers = [PriceTier(None, 2_500_000, 15_000_000, 250_000)]
    if threshold is not None:
        tiers.insert(0, PriceTier(threshold, 1_250_000, 10_000_000, 125_000))
    with pytest.raises(ValueError, match="context tier boundaries"):
        provider._refresh_price(row, _result({MODEL: ModelPrice(tiers=tiers)}), MODEL)
    assert row == before


def test_unchanged_context_boundaries_allow_updated_rates() -> None:
    row = {"id": MODEL}
    assert provider._refresh_price(row, _result(_prices(_page())), MODEL)
    price = ModelPrice(tiers=[PriceTier(200_000, 1_300_000, 11_000_000, 130_000),
                              PriceTier(None, 2_600_000, 16_000_000, 260_000)])
    assert provider._refresh_price(row, _result({MODEL: price}), MODEL)
    assert row["price_tiers"][1]["input_token_price_per_m"] == 2_600_000


def test_manifest_refresh_retains_prices_and_reports_lost_tiers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = {"id": MODEL}
    assert provider._refresh_price(row, _result(_prices(_page())), MODEL)
    path = tmp_path / "google-ai-studio.json"
    original = json.dumps({"models": [row], "generated_at": "2026-11-02T12:14:32Z"})
    path.write_text(original)
    monkeypatch.setattr(provider, "MANIFEST_PATH", path)
    monkeypatch.setattr(provider, "_DISCOVERED_MANIFEST_ROWS", {MODEL: {"id": MODEL}})
    monkeypatch.setattr(refresh, "_import_provider", lambda _slug: provider)
    published = _result(_prices(_page())).prices[MODEL]
    lost = _result({MODEL: ModelPrice(1_250_000, 10_000_000, prompt_cached_micro_per_m=125_000)})
    assert refresh._write_provider_manifests({"gemini": lost})[1] == []
    assert json.loads(path.read_text())["models"] == json.loads(original)["models"]
    assert set(lost.price_holds) == {MODEL}
    # The snapshot is written from the result.
    assert lost.prices[MODEL] == published
