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

from tests.real_time_free import FakeTimeLoop
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.routes import token_exchange_not_found as nf

PAGE = b'<!doctype html><html lang="en"><head><title>Page not found | NY Token Exchange</title></head></html>'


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


class HeldReads:
    """Reads that wait until released, so requests overlap one read."""

    def __init__(self, *bodies: bytes) -> None:
        self.bodies = list(bodies)
        self.count = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self, client: httpx.AsyncClient) -> bytes:
        self.count += 1
        self.started.set()
        await self.release.wait()
        return self.bodies.pop(0)


def test_the_page_is_kept_five_minutes() -> None:
    clock, reads = Clock(), Reads(PAGE, PAGE + b"<!-- v2 -->")
    page = nf.NewYorkNotFound(read=reads, clock=clock)
    assert asyncio.run(page.body()) == PAGE
    clock.now += nf.FRESH_SECONDS - 1
    assert asyncio.run(page.body()) == PAGE
    assert reads.count == 1
    clock.now += 1
    assert asyncio.run(page.body()) == PAGE + b"<!-- v2 -->"
    assert reads.count == 2


def test_requests_during_the_first_read_wait_for_it_and_share_it() -> None:
    async def scenario() -> None:
        reads = HeldReads(PAGE)
        page = nf.NewYorkNotFound(read=reads, clock=Clock())
        first = asyncio.create_task(page.body())
        await reads.started.wait()
        others = [asyncio.create_task(page.body()) for _ in range(20)]
        await asyncio.sleep(0)
        assert not any(task.done() for task in others)
        reads.release.set()
        assert await asyncio.gather(first, *others) == [PAGE] * 21
        assert reads.count == 1

    asyncio.run(scenario(), loop_factory=FakeTimeLoop)


def test_requests_during_a_refresh_get_the_last_good_copy_without_waiting() -> None:
    async def scenario() -> None:
        clock, reads = Clock(), HeldReads(PAGE, PAGE + b"<!-- v2 -->")
        page = nf.NewYorkNotFound(read=reads, clock=clock)
        reads.release.set()
        assert await page.body() == PAGE
        reads.release.clear()
        reads.started.clear()
        clock.now += nf.FRESH_SECONDS
        refresh = asyncio.create_task(page.body())
        await reads.started.wait()
        assert await asyncio.gather(*(page.body() for _ in range(20))) == [PAGE] * 20
        assert reads.count == 2
        reads.release.set()
        assert await refresh == PAGE + b"<!-- v2 -->"

    asyncio.run(scenario(), loop_factory=FakeTimeLoop)


@pytest.mark.parametrize("timeout_override", [None, 0.05])
def test_a_read_that_takes_too_long_in_all_gives_up(
    monkeypatch: pytest.MonkeyPatch, timeout_override: float | None
) -> None:
    if timeout_override is None:
        assert nf.TIMEOUT_SECONDS == 3.0
    else:
        monkeypatch.setattr(nf, "TIMEOUT_SECONDS", timeout_override)
    limit = nf.TIMEOUT_SECONDS
    each = limit * 0.4  # within any per-operation limit

    async def read_in(steps: int, step_delay: float = each) -> tuple[bytes, float]:
        async def slow(client: httpx.AsyncClient) -> bytes:
            for _ in range(steps):
                await asyncio.sleep(step_delay)
            return PAGE

        page = nf.NewYorkNotFound(read=slow, clock=Clock())
        began = asyncio.get_running_loop().time()
        body = await page.body()
        return body, asyncio.get_running_loop().time() - began

    body, took = asyncio.run(read_in(10), loop_factory=FakeTimeLoop)
    assert (body, took) == (nf.FALLBACK, pytest.approx(limit))
    # Two of the steps end before the limit, and the page is served.
    body, took = asyncio.run(read_in(2), loop_factory=FakeTimeLoop)
    assert (body, took) == (PAGE, pytest.approx(2 * each))
    # Just before the limit, the page is still served.
    body, took = asyncio.run(read_in(1, limit - 0.001), loop_factory=FakeTimeLoop)
    assert (body, took) == (PAGE, pytest.approx(limit - 0.001))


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
    assert b"<title>Page not found | NY Token Exchange</title>" in nf.FALLBACK
    clock.now += nf.RETRY_SECONDS
    assert asyncio.run(page.body()) == PAGE


def _public_client(reads: Reads, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(nf, "read_published", reads)
    app = create_app(
        Settings(environment="test", storage_backend="memory", service_surface="public"),
        init_observability=False,
    )
    return TestClient(app)


@pytest.mark.parametrize("host", ["nytokenexchange.com", "trustedrouter.com"])
def test_the_public_service_serves_it_on_the_new_york_host_uncached_and_cookie_free(
    host: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The load balancer fetches it for a New York URL, with that host.
    with _public_client(Reads(PAGE), monkeypatch) as client:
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
    assert nf.PATH not in {getattr(route, "path", None) for route in app.routes}


def test_it_is_neither_converted_to_markdown_nor_counted_as_a_page_view(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from starlette.responses import Response

    from trusted_router.markdown_negotiation import RELAYED_PAGE_PATHS, is_public_page_path
    from trusted_router.middleware import _is_public_html_response

    assert nf.PATH in RELAYED_PAGE_PATHS
    assert not is_public_page_path(nf.PATH)
    assert not _is_public_html_response(nf.PATH, Response(media_type="text/html"))
    with _public_client(Reads(PAGE), monkeypatch) as client:
        response = client.get(
            nf.PATH, headers={"Host": "nytokenexchange.com", "Accept": "text/markdown"}
        )
    assert response.status_code == 200
    assert response.content == PAGE
    assert response.headers["content-type"].startswith("text/html")
