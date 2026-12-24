"""First-party hostname policy.

All request-derived absolute URLs must pass through this module. Reflecting an
arbitrary Host header into OAuth, billing, or wallet flows would create an open
redirect and SIWE-domain confusion. Only the canonical domain and explicitly
configured aliases are accepted; everything else falls back to the canonical
domain.
"""

from __future__ import annotations

import re
from urllib.parse import quote

from fastapi import Request

from trusted_router.config import Settings

_DOMAIN_RE = re.compile(
    r"(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z"
)


def configured_control_domains(settings: Settings) -> tuple[str, ...]:
    """Return the canonical control domain followed by unique aliases."""
    values = [settings.trusted_domain, *settings.trusted_domain_aliases.split(",")]
    domains: list[str] = []
    seen: set[str] = set()
    for value in values:
        domain = _normalized_domain(value)
        if domain is None or domain in seen:
            continue
        seen.add(domain)
        domains.append(domain)
    canonical = _normalized_domain(settings.trusted_domain)
    if canonical is None:
        raise ValueError("TR_TRUSTED_DOMAIN must be a valid DNS domain")
    if not domains or domains[0] != canonical:
        domains.insert(0, canonical)
    return tuple(domains)


def request_hostname(request: Request) -> str:
    """Return a normalized DNS hostname, or an empty string if invalid."""
    host = request.headers.get("host", "").strip()
    # Product domains are DNS names, never IPv6 literals. Splitting on the
    # first colon safely removes the optional HTTP port for this allowlist.
    hostname = host.split(":", 1)[0]
    return _normalized_domain(hostname) or ""


def control_domain_for_hostname(settings: Settings, hostname: str) -> str:
    """Map an apex/www/status/trust hostname to its allowed base domain."""
    normalized = _normalized_domain(hostname)
    domains = configured_control_domains(settings)
    if normalized:
        for domain in domains:
            if normalized == domain or normalized in {
                f"www.{domain}",
                f"status.{domain}",
                f"trust.{domain}",
            }:
                return domain
    return domains[0]


def request_control_domain(request: Request, settings: Settings) -> str:
    return control_domain_for_hostname(settings, request_hostname(request))


def request_control_origin(request: Request, settings: Settings) -> str:
    return f"https://{request_control_domain(request, settings)}"


def same_control_origin(request: Request, settings: Settings) -> bool:
    """Browser writes must come from the exact console origin, not another alias."""
    hosts = request.headers.getlist("host")
    origins = request.headers.getlist("origin")
    if len(hosts) != 1 or len(origins) != 1:
        return False
    if request.headers.getlist("sec-fetch-site") not in ([], ["same-origin"]):
        return False
    local = settings.environment.lower() in {"local", "test"}
    scheme = request.url.scheme if local else "https"
    # Browser origin serialization omits a default port even when the
    # authority forwarded by the load balancer includes it.
    default_port = ":443" if scheme == "https" else ":80"
    host = hosts[0].lower().removesuffix(default_port)
    if not local and host not in configured_control_domains(settings):
        return False
    expected = f"{scheme}://{host}"
    return origins[0].lower() in {expected, expected + default_port}


def safe_next_path(value: str | None) -> str | None:
    """Keep local paths stable through URL parsing and redirects; leave nested queries intact."""
    if not value or len(value) > 2048 or not value.startswith("/") or value.startswith("//"):
        return None
    if "\\" in value or any(ord(char) < 32 or ord(char) == 127 for char in value):
        return None
    # A browser resolves dot segments before serializing .pathname. The
    # resulting path must never become a network-path reference.
    path = re.split(r"[?#]", value, maxsplit=1)[0]
    if re.search(r"%(?:25|2f|5c|0[0-9a-f]|1[0-9a-f]|7f)", path, re.I):
        return None
    if any(part in {".", ".."} for part in re.sub("%2e", ".", path, flags=re.I).split("/")):
        return None
    encoded = quote(value, safe=":/%#?=@[]!$&'()*+,;")
    return encoded if len(encoded) <= 2048 else None


def canonical_public_url(
    settings: Settings,
    path: str = "/",
    *,
    query: str | None = None,
) -> str:
    """Build a public URL on the one search-canonical control-plane host.

    Alias domains intentionally remain usable, but their crawlable content is
    the same publication. Keeping canonical URL construction request-agnostic
    prevents an alias or hostile Host header from creating a second SEO origin.
    """
    if not path.startswith("/") or path.startswith("//") or any(
        separator in path for separator in ("?", "#")
    ):
        raise ValueError("canonical public paths must be absolute paths without query data")
    if query is not None and (not query or query.startswith("?") or "#" in query):
        raise ValueError("canonical public queries must omit '?' and fragments")
    origin = f"https://{configured_control_domains(settings)[0]}"
    return f"{origin}{path}{f'?{query}' if query else ''}"


def api_base_url_for_domain(settings: Settings, domain: str) -> str:
    canonical = configured_control_domains(settings)[0]
    normalized = _normalized_domain(domain)
    if normalized == canonical:
        return settings.api_base_url.rstrip("/")
    if normalized in configured_control_domains(settings):
        return f"https://api.{normalized}/v1"
    return settings.api_base_url.rstrip("/")


def request_api_base_url(request: Request, settings: Settings) -> str:
    return api_base_url_for_domain(settings, request_control_domain(request, settings))


def is_www_hostname(settings: Settings, hostname: str) -> bool:
    return any(hostname == f"www.{domain}" for domain in configured_control_domains(settings))


def is_status_hostname(settings: Settings, hostname: str) -> bool:
    return any(hostname == f"status.{domain}" for domain in configured_control_domains(settings))


def is_trust_hostname(settings: Settings, hostname: str) -> bool:
    return any(hostname == f"trust.{domain}" for domain in configured_control_domains(settings))


def subdomain_signin_origin(settings: Settings, hostname: str) -> str | None:
    """The apex origin a page on a trust or status host sends sign-in to.

    Control signs in only for an apex origin, so a page served on one of those
    hosts links its MetaMask entry to the apex sign-in dialog instead of
    running SIWE there; its OAuth links follow the middleware redirect to the
    same apex. Any other host gets None and keeps the configured behaviour.
    """
    if not (is_trust_hostname(settings, hostname) or is_status_hostname(settings, hostname)):
        return None
    return f"https://{control_domain_for_hostname(settings, hostname)}"


def status_hostname_for_domain(domain: str) -> str:
    return f"status.{domain}"


def trust_hostname_for_domain(domain: str) -> str:
    return f"trust.{domain}"


def _normalized_domain(value: str) -> str | None:
    domain = value.strip().lower().rstrip(".")
    if not domain or not _DOMAIN_RE.fullmatch(domain):
        return None
    return domain
