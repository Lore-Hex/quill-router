from __future__ import annotations

from decimal import Decimal

import pytest

from trusted_router import catalog
from trusted_router.authorize_candidates import endpoint_cost_microdollars
from trusted_router.pricing import _CACHE_WRITE_PRICE_MULTIPLIER, cache_token_prices_microdollars

# Google AI Studio, from 2027-01-12: Gemini 4 cache writes bill at 1.25x the
# base input rate and cache reads at 0.05x. Written tokens are charged exactly
# when the gateway reports them; nothing estimates them. Argon leaves AI Studio
# on 2026-12-15 (redirected to Carbon), before the write charge starts, so it
# is not listed here.
GEMINI_4 = ("google/gemini-4-carbon", "google/gemini-4-neon", "google/gemini-4-hydrogen")
CUTOVER = "2027-01-12T00:00:00Z"


def _ai_studio(model_id: str):
    (endpoint,) = [
        e for e in catalog.endpoints_for_model(model_id)
        if e.provider == "google-ai-studio" and e.usage_type == "Credits"
    ]
    return endpoint


def test_google_ai_studio_write_multiplier_is_explicit():
    # Pinned per provider, so a change to the default cannot reprice Google.
    assert _CACHE_WRITE_PRICE_MULTIPLIER["google-ai-studio"] == Decimal("1.25")
    read, write = cache_token_prices_microdollars("google-ai-studio", 1_000_000)
    assert (read, write) == (250_000, 1_250_000)


@pytest.mark.parametrize("model_id", GEMINI_4)
def test_written_tokens_bill_at_one_and_a_quarter_input(model_id):
    endpoint = _ai_studio(model_id)
    million = 1_000_000

    def cost(**tokens):
        return endpoint_cost_microdollars(endpoint, tokens.pop("uncached", 0), 0, effective_at=CUTOVER, **tokens)

    uncached = cost(uncached=million)
    assert cost(cache_creation_tokens=million) * 4 == uncached * 5
    # A request that writes part of its prompt pays 1.25x on exactly that part.
    assert cost(uncached=600_000, cache_creation_tokens=400_000) == cost(uncached=600_000) + cost(
        cache_creation_tokens=400_000,
    )
    # No written tokens reported: no write charge at all.
    assert cost(uncached=million, cache_creation_tokens=0) == uncached
