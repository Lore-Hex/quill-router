"""Cloud Storage buckets in infra/ are closed to the public, with one exception.

Public sites are served from private buckets that only the load balancer's
service agent reads, as the licensed fonts and encrypteveryprompt.org are.
Enforced public access prevention makes Google refuse any role for allUsers
or allAuthenticatedUsers on the bucket, so no later change can make one public.

The exception is the Token Exchange sites' bucket, going private in three
applies (infra/token_exchange_static.tf). Now: the load balancer and the
public app read it alongside allUsers, and its backend force-caches with 404s
never cached. Next, New York's 404 comes from the public app instead of the
bucket, since Google serves custom error content only from public buckets.
Last, allUsers goes and prevention is enforced.

A private bucket's content is cached by Cloud CDN only in FORCE_CACHE_ALL.
"""

import re
from pathlib import Path

INFRA = Path(__file__).resolve().parents[1] / "infra"
BUCKET = re.compile(r'^resource "google_storage_bucket" "([^"]+)" \{\n(.*?)^\}', re.M | re.S)
AGENT = '"serviceAccount:service-${local.gcp_project_number}@https-lb.iam.gserviceaccount.com"'
PUBLIC_APP = '"serviceAccount:tr-public@${local.gcp_project_id}.iam.gserviceaccount.com"'
PUBLIC = {"token_exchange_static.tf:token_exchange_static"}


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
    listed = re.sub(r"#[^\n]*", "", found.group(1))
    return [m.strip() for m in listed.split(",") if m.strip()]


def test_only_the_named_buckets_are_not_closed_to_the_public() -> None:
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


def test_encrypt_every_prompt_and_the_fonts_are_read_only_by_the_load_balancer_and_cached() -> None:
    for path, name, bucket_name, reader, ttl in (
        (
            "encrypt_every_prompt.tf",
            "encrypt_every_prompt",
            "encrypt_every_prompt",
            "encrypt_every_prompt_reader",
            "300",
        ),
        ("webfonts.tf", "webfonts", "webfonts", None, "31536000"),
    ):
        text = (INFRA / path).read_text()
        backend = block(text, "google_compute_backend_bucket", name)
        assert setting(backend, "bucket_name") == f"google_storage_bucket.{bucket_name}.name"
        assert setting(backend, "enable_cdn") == "true"
        assert setting(backend, "cache_mode") == '"FORCE_CACHE_ALL"'
        assert (setting(backend, "default_ttl"), setting(backend, "client_ttl")) == (ttl, ttl)
        assert setting(backend, "max_ttl") == "0"
        if reader is None:
            continue
        assert "google_storage_bucket_iam_member" not in text
        binding = block(text, "google_storage_bucket_iam_binding", reader)
        assert setting(binding, "bucket") == f"google_storage_bucket.{bucket_name}.name"
        assert setting(binding, "role") == '"roles/storage.objectViewer"'
        assert members(binding) == [AGENT]


def new_york_404() -> tuple[str, str]:
    """New York's custom 404: (error service, path), from the URL map."""
    url_map = (INFRA / "control_lb_url_map.tf").read_text()
    assert (
        'exchange_bucket  = "projects/${local.gcp_project_id}/global/backendBuckets/token-exchange-static"'
        in url_map
    )
    found = re.search(
        r'dynamic "default_custom_error_response_policy" \{.*?error_service = (\S+)'
        r'.*?match_response_codes\s*=\s*\["404"\].*?\bpath\s*=\s*"([^"]+)"',
        url_map,
        re.S,
    )
    assert found
    return found.group(1), found.group(2)


def test_token_exchange_is_public_only_while_it_may_serve_a_custom_error() -> None:
    # The three applies in infra/token_exchange_static.tf. While New York's
    # 404 comes from this bucket, it must stay publicly readable (Google
    # takes custom error content only from public buckets). Once the 404
    # comes from the public app's relay, allUsers may stay until that is
    # checked live, and then goes with prevention enforced; this file's
    # PUBLIC set empties in the same change.
    service, path = new_york_404()
    text = (INFRA / "token_exchange_static.tf").read_text()
    assert "google_storage_bucket_iam_member" not in text
    binding = block(text, "google_storage_bucket_iam_binding", "token_exchange_static_reader")
    assert setting(binding, "bucket") == "google_storage_bucket.token_exchange_static.name"
    assert setting(binding, "role") == '"roles/storage.objectViewer"'
    prevention = setting(
        block(text, "google_storage_bucket", "token_exchange_static"), "public_access_prevention"
    )
    readers = members(binding)
    if service == "local.exchange_bucket":
        assert path == "/new-york/404.html"
        allowed = [(['"allUsers"', AGENT, PUBLIC_APP], '"inherited"')]
    else:
        assert path == "/token-exchange/new-york-not-found"
        allowed = [
            (['"allUsers"', AGENT, PUBLIC_APP], '"inherited"'),
            ([AGENT, PUBLIC_APP], '"enforced"'),
        ]
    assert (readers, prevention) in allowed
    assert ("token_exchange_static.tf:token_exchange_static" in PUBLIC) == (
        prevention != '"enforced"'
    )


def test_token_exchange_caches_like_a_private_origin_and_never_caches_a_404() -> None:
    # Its cache keys are shared by every market's host, and a cached 404
    # carries New York's custom error page with it.
    backend = block(
        (INFRA / "token_exchange_static.tf").read_text(),
        "google_compute_backend_bucket",
        "token_exchange_static",
    )
    assert setting(backend, "bucket_name") == "google_storage_bucket.token_exchange_static.name"
    assert setting(backend, "enable_cdn") == "true"
    assert setting(backend, "cache_mode") == '"FORCE_CACHE_ALL"'
    assert (
        setting(backend, "default_ttl"),
        setting(backend, "client_ttl"),
        setting(backend, "max_ttl"),
    ) == ("300", "300", "0")
    assert setting(backend, "negative_caching") == "true"
    # With a policy, codes it does not list are never cached. Read each
    # block whole, whatever order its attributes are in.
    policies = re.findall(r"negative_caching_policy \{(.*?)\}", backend, re.S)
    assert policies
    codes = [setting(policy, "code") for policy in policies]
    assert len(codes) == len(policies) == len(re.findall(r"\bcode\s*=", backend))
    assert "404" not in codes
