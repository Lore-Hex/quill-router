"""Heabsy managed Open edition, GCP text chat only."""

from scripts.pricing.intake import CATALOGS
from scripts.pricing.providers._open_edition import OpenEditionCatalog
from trusted_router import refreshed_data

SLUG = "heabsy"
URL = CATALOGS[SLUG]
MANIFEST_STALE_FALLBACK = True
MANIFEST_PATH = refreshed_data.PROVIDER_MODELS / "heabsy.json"
CATALOG = OpenEditionCatalog(
    SLUG, "Heabsy Qwen3.8 27B Uncensored", 524288, None, MANIFEST_PATH,
)
UPSTREAM_ID_MAP = CATALOG.upstream_id_map
fetch = CATALOG.fetch
write_provider_manifest = CATALOG.write_provider_manifest
