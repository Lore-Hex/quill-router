from scripts.pricing.providers._metered_chat import catalog

SLUG = "particle"
MANIFEST_STALE_FALLBACK = True
# The list on api.particle.ai leaves out every model without capacity outside the
# US, although that address also serves requests from US capacity. Since about
# 2026-12-14 it names no ready model. The US address lists the rest.
CATALOG = catalog(SLUG, "https://api.particle.ai/v1", "PARTICLE_API_KEY",
                  catalog_url="https://us.api.particle.ai/v1/models")
MANIFEST_PATH = CATALOG.manifest_path
UPSTREAM_ID_MAP = CATALOG.upstream_id_map
fetch = CATALOG.fetch
write_provider_manifest = CATALOG.write_provider_manifest
