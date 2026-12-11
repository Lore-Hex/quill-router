"""New York Token Exchange's 404 page, relayed from the sites' bucket.

The load balancer asks this route for the page on a missing New York URL and
returns it with status 404, so the bucket need not be public
(src/trusted_router/routes/token_exchange_not_found.py).
"""

from __future__ import annotations

import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient

from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.routes import token_exchange_not_found as nf

PAGE = b'<!doctype html><html lang="en"><head><title>Page not found | New York Token Exchange</title></head></html>'


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Reads:
    def __init__(self, *results: bytes | Exception) -> None:
        self.results = list(results)
        self.count = 0

    async def __call__(self, client: httpx.AsyncClient) -> bytes:
        self.count += 1
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def test_the_page_is_read_from_the_bucket_with_the_services_own_identity(httpx_mock) -> None:
    httpx_mock.add_response(
        url=nf.METADATA_CREDENTIAL_URL,
        match_headers={"Metadata-Flavor": "Google"},
        json={"access_token": "token-1", "expires_in": 3599, "token_type": "Bearer"},
    )
    httpx_mock.add_response(
        url=nf.OBJECT_URL,
        match_headers={"Authorization": "Bearer token-1"},
        content=PAGE,
    )

    async def read() -> bytes:
        async with httpx.AsyncClient() as client:
            return await nf.read_published(client)

    assert asyncio.run(read()) == PAGE
    assert nf.OBJECT_URL == (
        "https://storage.googleapis.com/storage/v1/b/quill-token-exchange-public/o/new-york%2F404.html?alt=media"
    )


@pytest.mark.parametrize(
    ("status", "content"),
    [(403, b"forbidden"), (404, b"missing"), (200, b"not a page")],
)
def test_a_failed_or_odd_read_is_an_error(httpx_mock, status: int, content: bytes) -> None:
    httpx_mock.add_response(url=nf.METADATA_CREDENTIAL_URL, json={"access_token": "t"})
    httpx_mock.add_response(url=nf.OBJECT_URL, status_code=status, content=content)

    async def read() -> bytes:
        async with httpx.AsyncClient() as client:
            return await nf.read_published(client)

    with pytest.raises((httpx.HTTPError, ValueError)):
        asyncio.run(read())


def test_the_page_is_kept_five_minutes_and_read_once_for_a_burst() -> None:
    clock, reads = Clock(), Reads(PAGE, PAGE + b"<!-- v2 -->")
    page = nf.NewYorkNotFound(read=reads, clock=clock)

    async def burst() -> list[bytes]:
        return list(await asyncio.gather(*(page.body() for _ in range(20))))

    assert asyncio.run(burst()) == [PAGE] * 20
    assert reads.count == 1
    clock.now += nf.FRESH_SECONDS - 1
    assert asyncio.run(page.body()) == PAGE
    assert reads.count == 1
    clock.now += 1
    assert asyncio.run(page.body()) == PAGE + b"<!-- v2 -->"
    assert reads.count == 2


def test_a_failed_read_serves_the_last_good_copy_and_retries_after_30_seconds() -> None:
    clock = Clock()
    reads = Reads(PAGE, httpx.ConnectError("down"), PAGE + b"<!-- v2 -->")
    page = nf.NewYorkNotFound(read=reads, clock=clock)
    assert asyncio.run(page.body()) == PAGE
    clock.now += nf.FRESH_SECONDS
    assert asyncio.run(page.body()) == PAGE
    assert reads.count == 2
    clock.now += nf.RETRY_SECONDS - 1
    assert asyncio.run(page.body()) == PAGE
    assert reads.count == 2
    clock.now += 1
    assert asyncio.run(page.body()) == PAGE + b"<!-- v2 -->"


def test_before_any_good_read_a_plain_page_is_served() -> None:
    clock, reads = Clock(), Reads(ValueError("not a page"), PAGE)
    page = nf.NewYorkNotFound(read=reads, clock=clock)
    assert asyncio.run(page.body()) == nf.FALLBACK
    assert b'<meta name="robots" content="noindex">' in nf.FALLBACK
    clock.now += nf.RETRY_SECONDS
    assert asyncio.run(page.body()) == PAGE


def _public_client(reads: Reads) -> TestClient:
    app = create_app(
        Settings(environment="test", storage_backend="memory", service_surface="public"),
        init_observability=False,
    )
    app.state.token_exchange_not_found._read = reads
    return TestClient(app)


@pytest.mark.parametrize("host", ["nytokenexchange.com", "trustedrouter.com"])
def test_the_public_service_serves_it_on_the_new_york_host_uncached_and_cookie_free(
    host: str,
) -> None:
    # The load balancer fetches it for a New York URL, with that host.
    with _public_client(Reads(PAGE)) as client:
        response = client.get(nf.PATH, headers={"Host": host}, follow_redirects=False)
        head = client.head(nf.PATH, headers={"Host": host}, follow_redirects=False)
    assert response.status_code == 200
    assert response.content == PAGE
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["cache-control"] == "private, no-store, max-age=0"
    assert response.headers["x-robots-tag"] == "noindex"
    assert "set-cookie" not in response.headers
    assert head.status_code == 200
    assert "set-cookie" not in head.headers


def test_only_the_public_service_has_it() -> None:
    app = create_app(
        Settings(environment="test", storage_backend="memory", service_surface="control"),
        init_observability=False,
    )
    assert not hasattr(app.state, "token_exchange_not_found")
    assert nf.PATH not in {getattr(route, "path", None) for route in app.routes}
