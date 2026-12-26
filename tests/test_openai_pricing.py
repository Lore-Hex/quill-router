"""OpenAI launch hints cannot invalidate independently verified routes."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from scripts.pricing import base
from scripts.pricing.parsers import openai as parser
from scripts.pricing.providers import openai
from tests.provider_holds import row_taken_down_by_refresh
from trusted_router import catalog_ingest
from trusted_router.catalog_capabilities import manifest_supported_parameters

# Standard row fetched from https://developers.openai.com/api/docs/pricing
# on 2026-09-06. No Astra Pro row was published there at capture time.
ASTRA_PRICING = (
    "| gpt-6-astra | $10.00 | $1.00 | $12.50 | $50.00 | "
    "$20.00 | $2.00 | $25.00 | $75.00 |"
)


def test_astra_pro_id_is_already_recognized_without_inventing_a_price() -> None:
    assert parser._canonical_id("gpt-6-astra-pro") == "openai/gpt-6-astra-pro"
    assert "openai/gpt-6-astra-pro" not in parser.parse(ASTRA_PRICING)


@pytest.mark.parametrize("native_id", ["gpt-6-astra-pro", "gpt-99-novel"])
@pytest.mark.parametrize("available", [False, True])
def test_unknown_openai_model_does_not_strip_other_models_supported_parameters(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    native_id: str,
    available: bool,
) -> None:
    manifest = tmp_path / "openai.json"
    existing = {
        "id": "openai/gpt-4.1",
        "upstream_id": "gpt-4.1",
        "model_type": "chat",
        "endpoints": ["chat/completions"],
        "input_modalities": ["text", "image"],
        "output_modalities": ["text"],
        "supported_parameters": ["tools", "seed"],
    }
    manifest.write_text(json.dumps({"models": [existing]}), encoding="utf-8")
    monkeypatch.setattr(openai, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(openai, "UPSTREAM_ID_MAP", {})
    monkeypatch.setattr(openai, "_DISCOVERED_MANIFEST_ROWS", {})
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(base, "fetch_html", lambda *_args, **_kwargs: ASTRA_PRICING)
    model_id = f"openai/{native_id}"
    monkeypatch.setattr(base, "_RUNTIME_REQUIRED_MODELS", {"openai": frozenset({model_id})})
    rows = [{"id": "gpt-6-astra"}, {"id": "gpt-4.1"}]
    if available:
        rows.append({"id": native_id})
    monkeypatch.setattr(openai, "fetch_json", lambda *_args, **_kwargs: {"data": rows})

    def unexpected_self_heal(**_kwargs: object) -> str:
        pytest.fail("An unpriced launch hint must not trigger provider-wide self-heal")

    monkeypatch.setattr(base, "self_heal_parser", unexpected_self_heal)
    probes: list[str] = []

    def probe(**kwargs: object) -> bool:
        probes.append(str(kwargs["model"]))
        return True

    monkeypatch.setattr(openai, "probe_openai_chat", probe)
    result = openai.fetch()
    openai.write_provider_manifest(result)

    assert result.heal_diff is None
    assert model_id not in result.prices
    assert any(model_id in note and "no official price" in note for note in result.notes)
    assert probes == ["gpt-6-astra"]
    written = {row["id"]: row for row in json.loads(manifest.read_text())["models"]}
    assert manifest_supported_parameters(written[existing["id"]]) == (
        manifest_supported_parameters(existing)
    )
    assert written[existing["id"]]["input_modalities"] == ["text", "image"]
    assert model_id not in written

    # Exercise the real manifest-to-catalog capability translation as well.
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)
    models, endpoints = catalog_ingest._supplemental_provider_models_and_endpoints()
    astra = models["openai/gpt-6-astra"]
    assert astra.context_length == 1_050_000
    assert set(astra.input_modalities) == {"text", "image"}
    assert astra.output_modalities == ("text",)
    assert set(astra.supported_parameters) == {
        "tools", "max_tokens", "reasoning", "reasoning_effort",
        "include_reasoning", "structured_outputs",
    }
    assert endpoints["openai/gpt-6-astra@openai/prepaid"].upstream_id == "gpt-6-astra"
    assert model_id not in models


def test_separate_audio_rates_are_reported_but_never_published_as_chat():
    document = """Realtime & Audio
### Grouped Pricing Table data
| Model | Modality | Input | Output | Cached input |
| --- | --- | --- | --- | --- |
| gpt-audio-mini | Audio | $10.00 | $20.00 | - |
| gpt-audio-mini | Text | $0.60 | $2.40 | - |
"""
    models = {"gpt-audio-mini"}
    assert openai._audio_meter_notes(document, set()) == []
    assert "text $0.60/$2.40, audio $10.00/$20.00" in openai._audio_meter_notes(document, models)[0]
    assert not openai._is_stable_chat_model({"id": "gpt-audio-mini"})
    for invalid in (document * 2, document.replace("$10.00", "-"), document.replace("Text", "Audio")):
        assert "tariff missing or ambiguous" in openai._audio_meter_notes(invalid, models)[0]


def test_openai_isolation_does_not_accept_invalid_prices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        base, "fetch_html", lambda *_args, **_kwargs: "| gpt-6-astra | $99999 | - | $50 |"
    )
    monkeypatch.setattr(
        base, "_RUNTIME_REQUIRED_MODELS", {"openai": frozenset({"openai/gpt-99-novel"})}
    )

    def fail_self_heal(**_kwargs: object) -> str:
        raise RuntimeError("invalid price still requires repair")

    monkeypatch.setattr(base, "self_heal_parser", fail_self_heal)
    with pytest.raises(RuntimeError, match="invalid price still requires repair"):
        openai.fetch()


@pytest.mark.parametrize("model", ["gpt-6-sol", "gpt-6-luna", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.3-astra"])
def test_sol_luna_discovery_preserves_verified_tool_and_vision_capabilities(
    model: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = tmp_path / "openai.json"
    monkeypatch.setattr(openai, "MANIFEST_PATH", manifest)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(openai, "UPSTREAM_ID_MAP", {})
    monkeypatch.setattr(openai, "_DISCOVERED_MANIFEST_ROWS", {})
    monkeypatch.setattr(openai, "fetch_json", lambda *_a, **_kw: {"data": [{"id": model}]})
    monkeypatch.setattr(openai, "probe_openai_chat", lambda **_kw: True)
    monkeypatch.setattr(openai, "fetch_provider", lambda **_kw: base.ProviderPricingResult(
        slug="openai", source="api", fetched_url=openai.URL,
        prices={f"openai/{model}": base.ModelPrice(
            2_000_000, 10_000_000, prompt_cached_micro_per_m=200_000,
        )},
    ))
    openai.write_provider_manifest(openai.fetch())
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)
    models, endpoints = catalog_ingest._supplemental_provider_models_and_endpoints()
    assert models[f"openai/{model}"].context_length == 1_050_000
    for item in (models[f"openai/{model}"], endpoints[f"openai/{model}@openai/prepaid"]):
        assert {"tools", "reasoning_effort", "structured_outputs"} <= set(item.supported_parameters)
    assert models[f"openai/{model}"].input_modalities == ("text", "image")


@pytest.mark.parametrize("names", [
    ("Standard", "Batch", "Flex", "Priority"),
    ("## Standard", "## Batch", "## Flex", "## Priority"),
    ("**Standard**", "**Batch API**", "**Fast**", "**Ultrafast**"),
    ("### Standard processing", "### Batch API", "### Fast mode", "### Ultrafast mode"),
])
@pytest.mark.parametrize("standard_at", [0, 1, 3])
def test_only_the_standard_tier_sets_prices_wherever_it_is(names: tuple[str, ...], standard_at: int) -> None:
    images = ("| gpt-image-3 | Text | $5.00 | $1.25 | - |\n"
              "| gpt-image-3 | Image | $8.00 | $2.00 | $32.00 |")
    standard = f"{names[0]}\n\n{ASTRA_PRICING}\n{images}\n"
    # Half the price, and both prompt lengths: nothing else tells it apart.
    others = [f"{name}\n\n" + re.sub(r"\$([\d.]+)", lambda m: f"${float(m[1]) / 2}", f"{ASTRA_PRICING}\n{images}\n")
              for name in names[1:]]
    alone = parser.parse(standard)
    assert alone["openai/gpt-6-astra"]["tiers"][1]["prompt_micro_per_m"] == 20_000_000
    assert alone["openai/gpt-image-3"]["prompt_micro_per_m"] == 5_000_000
    page = "\n".join([*others[:standard_at], standard, *others[standard_at:]])
    assert parser.parse(page) == alone
    unlabelled = parser.parse("\n".join(others))
    assert not {"openai/gpt-6-astra", "openai/gpt-image-3"} & unlabelled.keys()


@pytest.mark.parametrize(("model", "short", "long"), [
    ("gpt-6.2-sol", (2, 10, 0.1), (4, 15, 0.2)),
    ("gpt-6.2-astra", (8, 40, 0.4), (16, 60, 0.8)),
    ("gpt-6.3-astra", (8, 40, 0.4), (16, 60, 0.8)),
])
def test_openai_published_standard_prices_match_committed_routes(model, short, long):
    header = "| Model | Short context input | Short context output | Short context cached input | Short context 30m write | Short context 12h write | Long context input | Long context output | Long context cached input | Long context 30m write | Long context 12h write |"
    row = f"| {model} | " + " | ".join(f"${n}" for n in (*short, 10, 20, *long, 20, 40)) + " |"
    batch = f"### Batch pricing data\n{header}\n" + row.replace("$", "$9")
    canonical = f"openai/{model}"
    assert canonical not in parser.parse(batch)
    tiers = parser.parse(f"{batch}\n### Standard pricing data\n{header}\n{row}")[canonical]["tiers"]
    route = next(r for r in json.loads(openai.MANIFEST_PATH.read_text())["models"] if r["id"] == canonical)
    # The refresh may have the row down this hour (delisted, held, a failed
    # canary); its committed prices are what the parser must match either way.
    assert route["upstream_id"] == model and (route["routable"] or row_taken_down_by_refresh(route))
    assert tiers == [
        {"max_prompt_tokens": t["max_prompt_tokens"], "prompt_micro_per_m": t["input_token_price_per_m"],
         "completion_micro_per_m": t["output_token_price_per_m"],
         "prompt_cached_micro_per_m": t["cached_input_token_price_per_m"]}
        for t in route["price_tiers"]
    ]
