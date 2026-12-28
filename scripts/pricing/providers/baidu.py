from scripts.pricing.providers._metered_chat import catalog

SLUG = "baidu"
# Discovery only until Qianfan account eligibility is restored.
CATALOG = catalog(SLUG, "https://qianfan.baidubce.com/v2", "BAIDU_API_KEY",
                  catalog_url="https://qianfan.baidubce.com/v1/models")
MANIFEST_PATH = CATALOG.manifest_path
UPSTREAM_ID_MAP = CATALOG.upstream_id_map
fetch = CATALOG.fetch
write_provider_manifest = CATALOG.write_provider_manifest
