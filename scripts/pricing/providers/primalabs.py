from scripts.pricing.providers._metered_chat import catalog

SLUG = "primalabs"
MANIFEST_STALE_FALLBACK = True
CATALOG = catalog(SLUG, "https://api.primalabs.ai/v1", "PRIMA_LABS_API_KEY")
MANIFEST_PATH = CATALOG.manifest_path
UPSTREAM_ID_MAP = CATALOG.upstream_id_map
fetch = CATALOG.fetch
write_provider_manifest = CATALOG.write_provider_manifest
