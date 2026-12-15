from scripts.pricing.providers._metered_chat import catalog

SLUG = "inference-net"
# Discovery only until this account passes inference authentication.
CATALOG = catalog(SLUG, "https://api.inference.net/v1", "INFERENCE_DOT_NET_API_KEY")
MANIFEST_PATH = CATALOG.manifest_path
UPSTREAM_ID_MAP = CATALOG.upstream_id_map
fetch = CATALOG.fetch
write_provider_manifest = CATALOG.write_provider_manifest
