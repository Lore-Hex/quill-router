from pathlib import Path

import pytest

from scripts.pricing import base
from scripts.pricing.providers import deepseek


@pytest.mark.parametrize("hint", ["deepseek/deepseek-v4.1-flash-1017", "deepseek/unannounced-future"])
def test_aggregator_version_hint_cannot_rewrite_direct_parser(
    monkeypatch: pytest.MonkeyPatch, hint: str,
) -> None:
    fixture = Path(__file__).parent / "fixtures/pricing/deepseek_pricing_2026-09-10.html"
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setattr(base, "fetch_html", lambda *a, **k: fixture.read_text())
    monkeypatch.setattr(base, "self_heal_parser", lambda **k: pytest.fail("unexpected parser rewrite"))
    monkeypatch.setattr(deepseek, "fetch_json", lambda *a, **k: {"data": [{
        "id": "deepseek-flash", "name": "DeepSeek-V4.1-Flash",
        "context_window": 1048576, "max_output_tokens": 393216,
        "input_modalities": ["text", "image"], "output_modalities": ["text"],
    }]})
    base.configure_runtime_required_models({"deepseek": {hint}})
    try:
        result = deepseek.fetch()
    finally:
        base.configure_runtime_required_models({})
    assert result.source == "api"
    assert hint not in result.prices
    assert hint not in deepseek._DISCOVERED_MANIFEST_ROWS
    row = deepseek._DISCOVERED_MANIFEST_ROWS["deepseek/deepseek-flash"]
    assert row["upstream_id"] == "deepseek-flash"
    assert row["context_length"] == 1048576
    assert row["max_output_tokens"] == 393216
    assert row["input_modalities"] == ["text", "image"]
    assert result.prices["deepseek/deepseek-flash"].completion_micro_per_m == 600000
