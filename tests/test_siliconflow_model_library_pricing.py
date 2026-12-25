"""SiliconFlow prices come from its model library, not the curated /pricing page.

From 2026-08-13, when discovery first wrote every authenticated /v1/models row
into the manifest, the chat models that https://www.siliconflow.com/pricing
does not feature (DeepSeek-R1, Qwen2.5, Ling, Seed-OSS, Qwen3-VL, ...) sat at
``awaiting-price``: the parser read only that page's "LLM - Desktop" cards.
https://www.siliconflow.com/models lists every serverless model as a CMS card
with labelled price fields. The fixture is a capture of that page.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from scripts.pricing import base
from scripts.pricing.base import configure_runtime_required_models, normalize_parser_input
from scripts.pricing.model_ids import canonicalize_native_model_id
from scripts.pricing.parsers import siliconflow as parser
from scripts.pricing.providers import siliconflow

_FIXTURE = Path(__file__).parent / "fixtures" / "pricing" / "siliconflow.html"
_KEV_FIXTURE = Path(__file__).parent / "fixtures" / "pricing" / "siliconflow_kev_card_2026_12_23.html"

# Layout served since 2026-12-23; the parser whitelists exactly this block.
_KEV_CARD = "<title>Kev-4B - Model Info</title><p>Max output:</p>Input: $ 0.042 / M Tokens Output: $ / M Tokens"
_KEV_CARD_NEW = _KEV_CARD
# Retired layout: must now fail closed rather than be guessed at.
_KEV_CARD_OLD = "<title>Kev-4B - Model Info</title><p>Max output:</p>Input Price $ 0.042 / M Tokens Output Price $ / M Tokens"
_KEV_SPEC = (
    "Call **Kev-4B** with `POST /systemone`. "
    "Token usage for this request. Input tokens are billed; output tokens are\n  currently free."
)


@pytest.mark.parametrize(
    "card",
    [
        _KEV_CARD,
        _KEV_CARD.replace("Output: $", "Output: $ 0.00"),
        _KEV_FIXTURE,
    ],
    ids=["live-layout", "live-layout-zero-output", "live-2026-12-23"],
)
def test_kev_card_parses_live_tariff_layout(card: str | Path) -> None:
    html = card.read_text(encoding="utf-8") if isinstance(card, Path) else card
    row = siliconflow._kev_row(html, _KEV_SPEC, datetime.now(UTC))
    assert row["input_token_price_per_m"] == 42_000
    assert row["output_token_price_per_m"] == 0


@pytest.mark.parametrize(("card", "spec"), [
    (_KEV_CARD, ""),
    (_KEV_CARD, _KEV_SPEC.replace("free", "billed")),
    (_KEV_CARD.replace("Kev", "Jev"), _KEV_SPEC),
    (_KEV_CARD_OLD, _KEV_SPEC),
    (_KEV_CARD_OLD.replace("Output Price $", "Output Price $0.1"), _KEV_SPEC),
    (_KEV_CARD + _KEV_CARD.replace("0.042", "0.2"), _KEV_SPEC),
    (_KEV_CARD.replace("M Tokens", "K Tokens"), _KEV_SPEC),
    (_KEV_CARD_NEW.replace("Output: $", "Output: $0.1"), _KEV_SPEC),
    (_KEV_CARD_NEW.replace("Input: $ 0.042", "Cached Input: $ 0.0042"), _KEV_SPEC),
    (_KEV_CARD_NEW + " Cached Input: $ 0.0042 / M Tokens Output: $ / M Tokens", _KEV_SPEC),
    (_KEV_CARD_NEW + " Output: $ 0.10 / M Tokens", _KEV_SPEC),
    (_KEV_CARD + " Output Price $ 0.10 / M Tokens", _KEV_SPEC),
    (_KEV_CARD_NEW.replace("Input: $ 0.042", "Cached&nbsp;Input: $ 0.0042"), _KEV_SPEC),
    (_KEV_CARD_NEW.replace("Input: $ 0.042", "Cached  Input: $ 0.0042"), _KEV_SPEC),
    (_KEV_CARD_NEW + " Output : $ 0.10 / M Tokens", _KEV_SPEC),
    (_KEV_CARD_NEW + " <span>Output</span>: $ 0.10 / M Tokens", _KEV_SPEC),
    (_KEV_CARD_NEW + " <span>Input</span>: $ 0.2 / M Tokens", _KEV_SPEC),
    (_KEV_CARD_NEW.replace("Input: $ 0.042 / M Tokens", "Input (uncached): $ 0.042 / M Tokens Cached-Input: $ 0.0042 / M Tokens"), _KEV_SPEC),
    (_KEV_CARD_NEW + " Output price $ 0.10 / M Tokens", _KEV_SPEC),
    (_KEV_CARD_NEW + " Batch discount: $ 0.01 / M Tokens", _KEV_SPEC),
    (_KEV_CARD_NEW.replace("Input: $ 0.042", "Cached-<span>Input:</span> $ 0.0042"), _KEV_SPEC),
    (_KEV_CARD_NEW + " Output (USD): 0.10 / M Tokens", _KEV_SPEC),
    (_KEV_CARD_NEW.replace("Input: $ 0.042", "Input: $ 0.0042") + " Uncached input (USD): 0.042 / 1M Tokens", _KEV_SPEC),
    (_KEV_CARD_NEW + " Output (USD): 0.10 / 1M Tokens", _KEV_SPEC),
    (_KEV_CARD_NEW + " Output: 0.10 per million tokens", _KEV_SPEC),
    (_KEV_CARD_NEW + " Output: \u20ac 0.10", _KEV_SPEC),
    (_KEV_CARD_NEW + " Output: 10 cents", _KEV_SPEC),
    (_KEV_CARD_NEW.replace("Input: $ 0.042", "Input: $ 0.0042") + " Uncached input: 0.042/1M", _KEV_SPEC),
    (_KEV_CARD_NEW.replace("Input: $ 0.042", "Input: $ 0.05"), _KEV_SPEC),
    (_KEV_CARD_NEW.replace("Output: $", "Output: $ 0.1"), _KEV_SPEC),
    (_KEV_CARD_NEW + _KEV_CARD_NEW.replace("0.042", "0.2"), _KEV_SPEC),
    (_KEV_CARD_NEW + " Input: $ 0.2 / M Tokens", _KEV_SPEC),
    (_KEV_CARD_NEW + " Input Price $ 0.2 / M Tokens", _KEV_SPEC),
    (_KEV_CARD + " Input: $ 0.2 / M Tokens", _KEV_SPEC),
    (_KEV_CARD_NEW.replace("Output:", "Output Price"), _KEV_SPEC),
])
def test_kev_blank_output_is_not_a_price(card, spec):
    with pytest.raises(ValueError):
        siliconflow._kev_row(card, spec, datetime.now(UTC))


def test_kev_hourly_refresh_proves_meter_and_preserves_chat_guard(monkeypatch, tmp_path):
    from trusted_router.catalog import MODEL_ENDPOINTS, MODELS
    from trusted_router.provider_manifest_policy import decision_manifest_price_is_valid

    mid = "jaredpalmer/kev-4b"
    path = tmp_path / "siliconflow.json"
    monkeypatch.setenv("SILICON_FLOW_API_KEY", "test")
    monkeypatch.setattr(siliconflow, "UPSTREAM_ID_MAP", {})
    monkeypatch.setattr(siliconflow, "MANIFEST_PATH", path)
    monkeypatch.setattr(siliconflow, "_DISCOVERED_MANIFEST_ROWS", {})
    pages = {siliconflow.KEV_CARD: _KEV_CARD, siliconflow.KEV_METER: _KEV_SPEC, siliconflow.URL: _FIXTURE.read_text()}
    monkeypatch.setattr(siliconflow, "fetch_html", pages.__getitem__)
    monkeypatch.setattr(base, "fetch_html", lambda *a, **k: _FIXTURE.read_text())
    monkeypatch.setattr(base, "self_heal_parser", _unexpected_self_heal)
    ids = ["deepseek-ai/DeepSeek-R1", "Kev-4B"]
    monkeypatch.setattr(siliconflow, "fetch_json", lambda *a, **k: {"data": [{"id": i} for i in ids]})
    monkeypatch.setattr(siliconflow, "runtime_required_models", lambda slug: frozenset({mid, "deepseek/deepseek-r1"}))
    result = siliconflow.fetch()
    assert result.prices[mid] == base.ModelPrice(42_000, 0)
    siliconflow.write_provider_manifest(result)
    rows = {r["id"]: r for r in json.loads(path.read_text())["models"]}
    assert decision_manifest_price_is_valid(rows[mid])
    assert not decision_manifest_price_is_valid({**rows[mid], "upstream_id": "Kev-4B-preview"})
    assert not decision_manifest_price_is_valid({**rows[mid], "pricing_valid_until": None})
    assert MODELS[mid].supports_decide and not MODELS[mid].supports_chat
    (endpoint,) = [r for r in MODEL_ENDPOINTS.values() if r.model_id == mid]
    assert (endpoint.provider, endpoint.upstream_id, endpoint.usage_type) == ("siliconflow", "Kev-4B", "Credits")
    assert endpoint.prompt_price_microdollars_per_million_tokens == 44_310
    assert endpoint.completion_price_microdollars_per_million_tokens == 0
    ids.remove("Kev-4B")
    assert mid not in siliconflow.fetch().prices

# USD per 1M tokens on the 2026-11-24 capture, as microdollars per 1M.
_LIBRARY_PRICES = {
    "deepseek/deepseek-r1": (500_000, 2_180_000, None),
    "qwen/qwen2.5-7b-instruct": (50_000, 50_000, None),
    "inclusionai/ling-flash-2.0": (140_000, 570_000, None),
    "bytedance-seed/seed-oss-36b-instruct": (210_000, 570_000, None),
    "qwen/qwen3-vl-30b-a3b-thinking": (290_000, 1_000_000, None),
    "qwen/qwen3-vl-32b-thinking": (200_000, 1_500_000, None),
    "meituan-longcat/longcat-2.0": (750_000, 2_950_000, 15_000),
    "stepfun-ai/step-3.5-flash": (100_000, 300_000, None),
    "tencent/hy4-preview": (834_000, 2_501_000, 42_000),
    "deepseek/deepseek-v3.2": (270_000, 420_000, 140_000),
    "moonshotai/kimi-k2.5": (500_000, 2_500_000, 150_000),
}

_NON_CHAT_NATIVE_IDS = (
    "black-forest-labs/FLUX.1-dev",
    "Qwen/Qwen-Image",
    "Tongyi-MAI/Z-Image-Turbo",
    "fishaudio/fish-speech-1.5",
    "FunAudioLLM/CosyVoice2-0.5B",
    "IndexTeam/IndexTTS-2",
    "Qwen/Qwen3-Embedding-8B",
    "Qwen/Qwen3-Reranker-8B",
    "MiniMaxAI/MiniMax-H3",
)


def _parse_fixture() -> dict:
    return parser.parse(normalize_parser_input(_FIXTURE.read_text(encoding="utf-8")))


def test_model_library_prices_chat_models_missing_from_pricing_page() -> None:
    prices = _parse_fixture()

    for model_id, (prompt, completion, cached) in _LIBRARY_PRICES.items():
        row = prices[model_id]
        assert row["prompt_micro_per_m"] == prompt, model_id
        assert row["completion_micro_per_m"] == completion, model_id
        assert row.get("prompt_cached_micro_per_m") == cached, model_id


def test_model_library_never_prices_non_token_cards_as_chat() -> None:
    prices = _parse_fixture()
    lowered = {key.split("/", 1)[-1] for key in prices}

    for native_id in _NON_CHAT_NATIVE_IDS:
        assert native_id.split("/", 1)[1].casefold() not in lowered, native_id
    # The systemone Kev-4B card has no output price and is not chat.
    assert "kev-4b" not in lowered


def test_missing_cms_number_drops_only_the_cached_rate() -> None:
    # Qwen3-Coder-480B-A35B's card renders its cached input as "nan".
    row = _parse_fixture()["qwen/qwen3-coder-480b-a35b"]

    assert row == {"prompt_micro_per_m": 250_000, "completion_micro_per_m": 1_000_000}


def _unexpected_self_heal(**_kwargs: object) -> str:
    pytest.fail("the committed model-library fixture must parse deterministically")


def test_refresh_publishes_library_priced_rows_and_keeps_non_chat_dark(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    chat_native_ids = (
        "deepseek-ai/DeepSeek-R1",
        "Qwen/Qwen2.5-7B-Instruct",
        "inclusionAI/Ling-flash-2.0",
        "ByteDance-Seed/Seed-OSS-36B-Instruct",
        "tencent/Hy4-preview",
    )
    manifest = tmp_path / "siliconflow.json"
    manifest.write_text(
        json.dumps(
            {
                "provider": "siliconflow",
                "models": [
                    {
                        "id": base_id,
                        "upstream_id": native,
                        "model_type": "chat",
                        "endpoints": ["chat/completions"],
                        "routable": False,
                        "routable_reason": "awaiting-price",
                        "unresolved_since": "2026-08-13",
                    }
                    for native in (*chat_native_ids, *_NON_CHAT_NATIVE_IDS)
                    for base_id in [canonicalize_native_model_id(native)]
                    if base_id
                ],
            }
        ),
        encoding="utf-8",
    )
    fixture = _FIXTURE.read_text(encoding="utf-8")
    monkeypatch.setenv("SILICON_FLOW_API_KEY", "test-key")
    monkeypatch.setattr(siliconflow, "UPSTREAM_ID_MAP", {})
    monkeypatch.setattr(siliconflow, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(base, "fetch_html", lambda *_args, **_kwargs: fixture)
    monkeypatch.setattr(siliconflow, "fetch_html", {siliconflow.URL: fixture}.__getitem__)
    monkeypatch.setattr(base, "self_heal_parser", _unexpected_self_heal)
    monkeypatch.setattr(
        siliconflow,
        "fetch_json",
        lambda *_args, **_kwargs: {
            "data": [{"id": native} for native in (*chat_native_ids, *_NON_CHAT_NATIVE_IDS)]
        },
    )
    configure_runtime_required_models({})
    try:
        result = siliconflow.fetch()
        siliconflow.write_provider_manifest(result)
    finally:
        configure_runtime_required_models({})

    assert result.fetched_url == "https://www.siliconflow.com/models"
    rows = {row["id"]: row for row in json.loads(manifest.read_text())["models"]}
    assert rows["deepseek/deepseek-r1"]["input_token_price_per_m"] == 500_000
    assert rows["deepseek/deepseek-r1"]["output_token_price_per_m"] == 2_180_000
    for native in chat_native_ids:
        row = rows[canonicalize_native_model_id(native)]
        assert row.get("routable") is not False, native
        assert "routable_reason" not in row and "unresolved_since" not in row, native
    for native in _NON_CHAT_NATIVE_IDS:
        row = rows[canonicalize_native_model_id(native)]
        assert row["routable"] is False, native
        assert "input_token_price_per_m" not in row, native


def test_windows_come_from_the_cards() -> None:
    windows = siliconflow.stated_windows(_FIXTURE.read_text(encoding="utf-8"))

    assert windows["qwen3.8-2.4t-a95b"] == 1_048_576
    assert windows["deepseek-r1"] == 163_840
    assert windows["qwen2.5-7b-instruct"] == 32_768
    assert len(windows) > 50


@pytest.mark.parametrize(("label", "tokens"), [
    ("1049K", 1_048_576), ("262K", 262_144), ("205K", 204_800), ("33K", 32_768), ("8K", 8_192),
    # No multiple of 8,192 rounds to these: they are what they say.
    ("1000K", 1_000_000), ("256K", 256_000), ("128K", 128_000),
    ("", None), ("nan", None), ("0K", None), ("1M", None), ("262", None),
])
def test_a_rounded_window_is_the_size_it_stands_for(label: str, tokens: int | None) -> None:
    assert siliconflow._tokens(label) == tokens


def test_two_cards_of_one_name_count_with_the_smaller_window() -> None:
    def card(size: str) -> str:
        return f'<a><p data-framer-name="model_name">M-1</p><p data-framer-name="context_length">{size}</p></a>'

    assert siliconflow.stated_windows(card("1049K") + card("262K")) == {"m-1": 262_144}
    assert siliconflow.stated_windows(card("")) == {}


@pytest.mark.parametrize("page", ["read", "without windows", "unreachable"])
def test_refresh_records_the_stated_window_and_keeps_it_when_the_page_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, page: str,
) -> None:
    fixture = _FIXTURE.read_text(encoding="utf-8")
    manifest = tmp_path / "siliconflow.json"
    manifest.write_text(json.dumps({"provider": "siliconflow", "models": [
        {"id": "deepseek/deepseek-r1", "upstream_id": "deepseek-ai/DeepSeek-R1", "context_length": 65_536},
    ]}))

    def library(_url: str) -> str:
        if page == "unreachable":
            raise httpx.ConnectTimeout("no answer")
        return fixture if page == "read" else "<html></html>"

    monkeypatch.setenv("SILICON_FLOW_API_KEY", "test-key")
    monkeypatch.setattr(siliconflow, "UPSTREAM_ID_MAP", {})
    monkeypatch.setattr(siliconflow, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(siliconflow, "_DISCOVERED_MANIFEST_ROWS", {})
    monkeypatch.setattr(siliconflow, "fetch_html", library)
    monkeypatch.setattr(base, "fetch_html", lambda *_args, **_kwargs: fixture)
    monkeypatch.setattr(base, "self_heal_parser", _unexpected_self_heal)
    monkeypatch.setattr(siliconflow, "fetch_json", lambda *_args, **_kwargs: {"data": [{"id": "deepseek-ai/DeepSeek-R1"}]})
    configure_runtime_required_models({})

    result = siliconflow.fetch()
    siliconflow.write_provider_manifest(result)

    [row] = json.loads(manifest.read_text())["models"]
    assert row["context_length"] == (163_840 if page == "read" else 65_536)
    assert row["input_token_price_per_m"] == 500_000
    assert any("no context window" in note for note in result.notes) is (page != "read")
