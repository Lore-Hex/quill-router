"""A launch snapshot alone is not a refresh path for a new managed provider."""

from pathlib import Path

from scripts.check_price_coverage import _DEDICATED_LIVE_SCRAPERS
from scripts.pricing import refresh
from trusted_router.catalog import PROVIDERS
from trusted_router.transcription import TRANSCRIPTION_MODELS


def test_managed_providers_have_scheduled_catalog_refresh() -> None:
    registered = {
        slug for module in refresh.PROVIDER_SLUGS
        for slug in refresh._PRICING_RESULT_PROVIDER_ALIASES.get(module, (module,))
    }
    root = Path(__file__).resolve().parents[1]
    workflow = (root / ".github/workflows/refresh-prices.yml").read_text()
    assert "uv run python -m scripts.pricing.transcription" in workflow
    transcription_providers = {spec.provider for spec in TRANSCRIPTION_MODELS.values() if spec.pricing_source}
    registered.update(
        slug for slug, path in _DEDICATED_LIVE_SCRAPERS.items()
        if path == root / "scripts/pricing/transcription.py" and path.is_file() and slug in transcription_providers
    )
    # Pre-existing non-token products, static integrations and internal routing.
    legacy = {"elevenlabs", "fortanix", "juice", "kling", "ltx", "runway", "telluvian", "trustedrouter"}
    managed = {slug for slug, provider in PROVIDERS.items() if provider.supports_prepaid}
    assert not (managed - registered - legacy), "Register the new provider in the scheduled price refresh"
