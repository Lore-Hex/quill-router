"""A launch snapshot alone is not a refresh path for a new managed provider."""

from scripts.pricing import refresh
from trusted_router.catalog import PROVIDERS


def test_managed_providers_have_scheduled_catalog_refresh() -> None:
    registered = {
        slug for module in refresh.PROVIDER_SLUGS
        for slug in refresh._PRICING_RESULT_PROVIDER_ALIASES.get(module, (module,))
    }
    # Pre-existing non-token products, static integrations and internal routing.
    legacy = {"elevenlabs", "fortanix", "juice", "kling", "ltx", "runway", "telluvian", "trustedrouter"}
    managed = {slug for slug, provider in PROVIDERS.items() if provider.supports_prepaid}
    assert not (managed - registered - legacy), "Register the new provider in the scheduled price refresh"
