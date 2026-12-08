from dataclasses import replace

import pytest

from scripts.pricing.providers.cohere import command_card_price
from trusted_router.catalog import MODEL_ENDPOINTS
from trusted_router.catalog_deployment import apply_gateway_admission_holds


def test_command_card_binds_both_rates_and_the_revision():
    card = "<div>Pricing Input $ 0.0375 / 1M tokens Output $ 0.15 / 1M tokens</div><div>Model ID command-r7b-12-2024 Chat Completions</div>"
    price = command_card_price(card, "command-r7b-12-2024")
    assert (price.prompt_micro_per_m, price.completion_micro_per_m) == (37_500, 150_000)
    for invalid in (card + card, card.replace("12-2024", "new"), card.replace("1M tokens", "request")):
        with pytest.raises(ValueError):
            command_card_price(invalid, "command-r7b-12-2024")


@pytest.mark.parametrize("native", ["command-r7b-12-2024", "command-r-08-2024", "command-r-plus-08-2024"])
def test_command_prepaid_only_and_scoped_to_qualified_gateways(native, monkeypatch):
    eps = [ep for ep in MODEL_ENDPOINTS.values() if ep.model_id == "cohere/" + native]
    assert [(ep.provider, ep.usage_type, ep.upstream_id) for ep in eps] == [("cohere", "Credits", native)]
    ep = eps[0]
    for region, candidate, expected in (
        ("us-central1", ep, True), ("us-central1", replace(ep, usage_type="BYOK"), False),
        ("us-central1", replace(ep, upstream_id="command-a"), False), ("aws-eu-west-1", ep, False),
    ):
        monkeypatch.setenv("TR_SERVING_REGION", region)
        indexed = {candidate.id: candidate}
        apply_gateway_admission_holds({}, indexed)
        assert bool(indexed) is expected
