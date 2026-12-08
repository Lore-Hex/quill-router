from __future__ import annotations

import pytest

from scripts.pricing.base import ModelPrice
from scripts.pricing.providers import perceptron_inc as inc

CARD = """| Model ID | `perceptron-mk1.5` |

## Pricing

| Token category | Price per million tokens |
| - | - |
| Input | \\$0.15 |
| Output | \\$1.50 |
| Cached input | \\$0.0375 |
"""


def test_mk15_price_includes_cached_input():
    assert inc._price(CARD) == ModelPrice(150_000, 1_500_000, prompt_cached_micro_per_m=37_500)


@pytest.mark.parametrize(("old", "new"), [
    ("mk1.5", "mk1"), ("million tokens", "thousand tokens"), ("0.15", "0"),
    ("Cached input", "Input"), ("Cached input", "Cache writes"), ("0.0375", "TBD"),
])
def test_unqualified_tariff_is_rejected(old, new):
    with pytest.raises(ValueError):
        inc._price(CARD.replace(old, new))


def test_issuer_and_model_boundary(monkeypatch):
    monkeypatch.delenv("PERCEPTRON_INC_API_KEY", raising=False)
    monkeypatch.setenv("PERCEPTRON_API_KEY", "ambiguous")
    monkeypatch.setenv("PERCEPTRON_CLOUD_API_KEY", "pct-cloud")
    assert inc.CATALOG._api_key() is None
    monkeypatch.setenv("PERCEPTRON_INC_API_KEY", "pct-cloud")
    with pytest.raises(RuntimeError, match="wrong credential issuer"):
        inc.CATALOG._api_key()
    monkeypatch.setenv("PERCEPTRON_INC_API_KEY", "inc-test")
    assert inc.CATALOG._api_key() == "inc-test"
    assert inc.BASE_URL == "https://api.perceptron.inc/v1"
    rows = inc._qualified_rows([{"id": inc.NATIVE, "input_modalities": ["video"]}, {"id": "perceptron-mk1"}])
    assert [(r["id"], r["input_modalities"], r["output_modalities"]) for r in rows] == [
        (inc.NATIVE, ["text"], ["text"])
    ]
