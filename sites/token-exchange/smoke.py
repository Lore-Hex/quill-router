#!/usr/bin/env python3
"""Check staged host routing via an already-valid LB hostname, or live TLS.

--staged checks content and redirects only, not new-domain TLS or delegation.
After nameserver propagation, rerun without the flag to validate public HTTPS.
"""

from __future__ import annotations

import argparse
import http.client
import ssl
from urllib.parse import parse_qs, urlparse

from build import load_markets


def get(host: str, path: str, staged: bool) -> tuple[int, dict, bytes]:
    connection = http.client.HTTPSConnection(
        "trustedrouter.com" if staged else host,
        timeout=30,
        context=ssl.create_default_context(),
    )
    try:
        connection.request("GET", path, headers={"Host": host})
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


def smoke(staged: bool) -> None:
    for market in load_markets():
        host = market["domain"]
        forward = market.get("forward_to")
        canonical = market.get("canonical_domain", host)
        for path, expected in () if forward else (
            ("/", market["name"].encode()),
            ("/robots.txt", f"https://{canonical}/sitemap.xml".encode()),
            ("/sitemap.xml", f"https://{canonical}/".encode()),
            (f"/assets/og-{market['slug']}.png", b"\x89PNG"),
        ):
            for serving in {host, canonical}:
                status, _, body = get(serving, path, staged)
                if status != 200 or expected not in body:
                    raise AssertionError(f"{serving}{path}: unexpected status/content {status}")
        for alias in [
            *([host] if forward else []),
            "www." + host,
            *[name for name in market["aliases"] if name != canonical],
            *["www." + name for name in market["aliases"]],
        ]:
            status, headers, _ = get(alias, "/?utm_source=smoke", staged)
            location = next((v for k, v in headers.items() if k.lower() == "location"), "")
            target = urlparse(location)
            if (
                status != 301
                or target.scheme != "https"
                or target.hostname != (forward or canonical)
                or target.port not in (None, 443)
                or target.path != "/"
                or parse_qs(target.query) != {"utm_source": ["smoke"]}
            ):
                raise AssertionError(f"{alias}: unexpected redirect {status} {location}")
        print(f"PASS {host}: " + (f"forwards to {forward}" if forward else "content, robots, sitemap, OG, aliases"), flush=True)
    for host in ("trustedrouter.com", "trust.trustedrouter.com", "status.trustedrouter.com"):
        status, _, _ = get(host, "/", False)
        if status != 200:
            raise AssertionError(f"Existing production surface {host} returned {status}")
        print(f"PASS existing surface {host}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--staged", action="store_true")
    smoke(parser.parse_args().staged)
