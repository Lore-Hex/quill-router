"""New York Token Exchange's branded 404, served to the load balancer.

A missing URL on New York's host gets this page with status 404: the control
load balancer's New York matcher (infra/control_lb_url_map.tf,
default_custom_error_response_policy) fetches it from this route and returns
it in place of the sites' bucket's own 404. Google takes custom error content
from a Cloud Storage bucket only if the bucket is publicly readable, so the
page comes through here and the bucket can be private.

The page is the one the site publishes, new-york/404.html in the sites'
bucket (sites/token-exchange/README.md, "Rollback and Content Rules"), read
with this service's own identity and kept for five minutes, the publisher's
cache time for its pages. A read gets TIMEOUT_SECONDS in all; while one is
under way, requests get the last good copy rather than wait. If a read fails,
the last good copy is served, and before there is one, a plain page; the next
read is tried 30 seconds later.

It is served on another site's host, so the response is never cached (the
load balancer adds the 404 status), sets no cookie, is not converted to
markdown and is not counted as a page view of this site (middleware.py,
markdown_negotiation.py).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

import httpx
from fastapi import FastAPI
from fastapi.responses import HTMLResponse

PATH = "/token-exchange/new-york-not-found"
BUCKET = "quill-token-exchange-public"
OBJECT_URL = f"https://storage.googleapis.com/storage/v1/b/{BUCKET}/o/new-york%2F404.html?alt=media"
METADATA_CREDENTIAL_URL = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
)
FRESH_SECONDS = 300.0
RETRY_SECONDS = 30.0
TIMEOUT_SECONDS = 3.0
HEADERS = {"Cache-Control": "private, no-store, max-age=0", "X-Robots-Tag": "noindex"}
FALLBACK = (
    b'<!doctype html><html lang="en"><head><meta charset="utf-8">'
    b'<meta name="viewport" content="width=device-width, initial-scale=1">'
    b'<meta name="robots" content="noindex">'
    b"<title>Page not found | New York Token Exchange</title></head><body>"
    b"<h1>Page not found</h1>"
    b'<p>This page doesn\xe2\x80\x99t exist. Start from the <a href="/">New York Token Exchange home page</a>.</p>'
    b"</body></html>"
)

logger = logging.getLogger(__name__)

Reader = Callable[[httpx.AsyncClient], Awaitable[bytes]]


async def read_published(client: httpx.AsyncClient) -> bytes:
    """The published page, read with this service's own identity."""
    token_response = await client.get(
        METADATA_CREDENTIAL_URL, headers={"Metadata-Flavor": "Google"}
    )
    token_response.raise_for_status()
    token = token_response.json()["access_token"]
    response = await client.get(OBJECT_URL, headers={"Authorization": f"Bearer {token}"})
    response.raise_for_status()
    body = response.content
    if b"<html" not in body[:4096].lower():
        raise ValueError("the published 404 page is not an HTML document")
    return body


class NewYorkNotFound:
    """The page, kept for FRESH_SECONDS, one read at a time."""

    def __init__(
        self, read: Reader | None = None, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._read = read  # None: read_published, looked up when it reads
        self._clock = clock
        self._body: bytes | None = None
        self._next_read = float("-inf")
        self._lock = asyncio.Lock()

    async def body(self) -> bytes:
        if self._clock() < self._next_read:
            return self._body or FALLBACK
        if self._lock.locked() and self._body is not None:
            return self._body
        async with self._lock:
            if self._clock() >= self._next_read:
                try:
                    async with asyncio.timeout(TIMEOUT_SECONDS):
                        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
                            self._body = await (self._read or read_published)(client)
                    self._next_read = self._clock() + FRESH_SECONDS
                except (TimeoutError, httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                    logger.warning(
                        "token exchange 404: could not read the published page (%s); serving %s",
                        type(exc).__name__,
                        "the last good copy" if self._body is not None else "the plain page",
                    )
                    self._next_read = self._clock() + RETRY_SECONDS
        return self._body or FALLBACK


def register(app: FastAPI, page: NewYorkNotFound | None = None) -> NewYorkNotFound:
    page = page or NewYorkNotFound()

    # Not declared as an HTML page of this site (response_class): it is
    # another site's page, kept out of this site's page analytics.
    @app.api_route(PATH, methods=["GET", "HEAD"], include_in_schema=False)
    async def new_york_not_found() -> HTMLResponse:
        return HTMLResponse(content=await page.body(), headers=HEADERS)

    return page
