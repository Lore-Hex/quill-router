"""Cloud Storage buckets in infra/ are closed to the public, with two exceptions.

Public sites are served from private buckets that only the load balancer's
service agent reads, as the licensed fonts are (webfonts.tf). Enforced public
access prevention makes Google refuse any role for allUsers or
allAuthenticatedUsers on the bucket, so no later change can make one public.

The exceptions, each with the reason it holds:
- encrypt_every_prompt.tf: going private in two applies, so the site never
  loses its origin. Now the load balancer reads alongside allUsers; the second
  apply drops allUsers and enforces prevention.
- token_exchange_static.tf: the error service for New York's branded 404, and
  Google serves custom error responses only from publicly readable buckets.
"""

import re
from pathlib import Path

INFRA = Path(__file__).resolve().parents[1] / "infra"
BUCKET = re.compile(r'^resource "google_storage_bucket" "([^"]+)" \{\n(.*?)^\}', re.M | re.S)
AGENT = '"serviceAccount:service-${local.gcp_project_number}@https-lb.iam.gserviceaccount.com"'
PUBLIC = {
    "encrypt_every_prompt.tf:encrypt_every_prompt",
    "token_exchange_static.tf:token_exchange_static",
}


def block(text: str, kind: str, name: str) -> str:
    found = re.search(rf'^resource "{kind}" "{name}" \{{\n(.*?)^\}}', text, re.M | re.S)
    assert found, f"{kind}.{name}"
    return found.group(1)


def setting(body: str, key: str) -> str:
    found = re.search(rf"^\s*{key}\s*=\s*(.+?)\s*(#.*)?$", body, re.M)
    assert found, key
    return found.group(1)


def members(binding: str) -> list[str]:
    found = re.search(r"^\s*members\s*=\s*\[(.*?)\]", binding, re.M | re.S)
    assert found
    return [m.strip() for m in found.group(1).split(",") if m.strip()]


def test_only_the_two_named_buckets_are_not_closed_to_the_public() -> None:
    found: dict[str, str] = {}
    for path in sorted(INFRA.glob("*.tf")):
        for name, body in BUCKET.findall(path.read_text()):
            found[f"{path.name}:{name}"] = body
    assert PUBLIC <= set(found)
    open_ = {
        name
        for name, body in found.items()
        if setting(body, "public_access_prevention") != '"enforced"'
    }
    assert open_ == PUBLIC


def test_encrypt_every_prompt_is_read_by_the_load_balancer_and_cached() -> None:
    text = (INFRA / "encrypt_every_prompt.tf").read_text()
    assert "google_storage_bucket_iam_member" not in text
    binding = block(text, "google_storage_bucket_iam_binding", "encrypt_every_prompt_reader")
    assert setting(binding, "bucket") == "google_storage_bucket.encrypt_every_prompt.name"
    assert setting(binding, "role") == '"roles/storage.objectViewer"'
    # Step one of two: allUsers goes only once the agent's access has propagated.
    assert members(binding) == ['"allUsers"', AGENT]
    backend = block(text, "google_compute_backend_bucket", "encrypt_every_prompt")
    assert setting(backend, "bucket_name") == "google_storage_bucket.encrypt_every_prompt.name"
    assert setting(backend, "enable_cdn") == "true"
    # Content from a private bucket is cached only in this mode, which takes
    # no max TTL; five minutes is what the publisher sets on every object.
    assert setting(backend, "cache_mode") == '"FORCE_CACHE_ALL"'
    assert (setting(backend, "default_ttl"), setting(backend, "client_ttl")) == ("300", "300")
    assert setting(backend, "max_ttl") == "0"


def test_token_exchange_is_public_only_while_it_serves_a_custom_error() -> None:
    # When New York's 404 moves off this bucket, this fails: then make the
    # bucket private (see token_exchange_static.tf) and remove it from PUBLIC.
    url_map = (INFRA / "control_lb_url_map.tf").read_text()
    assert (
        'exchange_bucket  = "projects/${local.gcp_project_id}/global/backendBuckets/token-exchange-static"'
        in url_map
    )
    policy = re.search(
        r'dynamic "default_custom_error_response_policy" \{.*?error_service = (\S+)', url_map, re.S
    )
    assert policy and policy.group(1) == "local.exchange_bucket"
    text = (INFRA / "token_exchange_static.tf").read_text()
    binding = block(text, "google_storage_bucket_iam_binding", "token_exchange_static_reader")
    assert setting(binding, "bucket") == "google_storage_bucket.token_exchange_static.name"
    assert members(binding) == ['"allUsers"']
    # The backend's cache keys are shared by every market's host, and New
    # York's 404 is no-store: forced caching would serve it on other hosts.
    backend = block(text, "google_compute_backend_bucket", "token_exchange_static")
    assert setting(backend, "cache_mode") == '"CACHE_ALL_STATIC"'
