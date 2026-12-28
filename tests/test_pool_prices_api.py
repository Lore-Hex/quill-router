from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from trusted_router import pool_portal
from trusted_router.config import Settings
from trusted_router.routes import pool_prices
from trusted_router.routes.pool_prices import register_pool_prices
from trusted_router.token_auction.views import MinuteHistory, TapeRound, ViewTimeout


class _Clock:
    now = datetime(2026, 12, 11, 3, 0, 30, tzinfo=UTC)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    # The cache holds one clock minute. On the real clock a minute can end
    # between two requests, and the second one then reads the exchange again.
    clock = _Clock()

    class _Datetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.now

    monkeypatch.setattr(pool_prices, "datetime", _Datetime)
    # An entry also expires after some seconds. Only the minute moves here.
    monkeypatch.setattr(pool_prices, "time", SimpleNamespace(monotonic=lambda: 0.0))
    return clock


def _client(*, enabled=True):
    app = FastAPI()
    register_pool_prices(app, Settings(auction_enabled=enabled, auction_database_url="postgresql://unused@127.0.0.1:9/unused"))
    return TestClient(app)


def test_public_market_data_only_and_per_book_cache(monkeypatch):
    calls = []

    def read(book: str, *, end: datetime):
        calls.append(book)
        assert end.tzinfo == UTC and end.second == end.microsecond == 0
        rounds = tuple(
            TapeRound(book, end - timedelta(minutes=i), index, price, volume, 120, 130)
            for i, index, price, volume in ((1, 101, None, 0), (2, 100, 125, 3), (3, None, 50, 2), (1440, 80, None, 0))
        )
        prior = TapeRound(book, end - timedelta(days=8, microseconds=1), 999, 77, 1, 80, 90)
        return MinuteHistory(rounds, prior, True)

    monkeypatch.setattr(pool_portal, "pool_exchange", lambda _: SimpleNamespace(views=SimpleNamespace(minute_history=read)))
    client = _client()
    response = client.get("/v1/pool/prices")
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "*"
    data = response.json()
    assert data["rounds_recorded"] == 4 and data["book"] == "advanced"
    assert data["index_by_minute"] == [80] + [None] * 1437 + [100, 101]
    assert data["latest_round_at"] > data["trades"][0]["at"]
    assert data["prior_trade"] == {
        "at": pool_portal.format_iso_utc(datetime.fromisoformat(data["end_exclusive"]) - timedelta(days=8, microseconds=1)),
        "price": 77,
    }
    assert [(r["price"], r["index"]) for r in data["trades"]] == [(125, 100), (50, None)]
    assert all(set(row) == {"at", "price", "index"} for row in data["trades"])
    assert client.get("/v1/pool/prices").content == response.content
    assert client.get("/v1/pool/prices?book=advanced-open").json()["book"] == "advanced-open"
    assert client.get("/v1/pool/prices?book=internal").status_code == 422
    assert calls == ["advanced", "advanced-open"]


def test_the_next_minute_reads_the_exchange_again(monkeypatch, clock):
    ends = []

    def read(book: str, *, end: datetime):
        ends.append(end)
        return MinuteHistory((), None, True)

    monkeypatch.setattr(pool_portal, "pool_exchange", lambda _: SimpleNamespace(views=SimpleNamespace(minute_history=read)))
    client = _client()
    for now in (clock.now, clock.now + timedelta(seconds=29), clock.now + timedelta(seconds=30)):
        clock.now = now
        assert client.get("/v1/pool/prices").status_code == 200
    first = datetime(2026, 12, 11, 3, 0, tzinfo=UTC)
    assert ends == [first, first + timedelta(minutes=1)]


def test_missing_exchange_and_failure_do_not_report_no_trades(monkeypatch):
    calls = []

    def fail(_settings):
        calls.append(1)
        raise ViewTimeout()

    monkeypatch.setattr(pool_portal, "pool_exchange", fail)
    assert _client(enabled=False).get("/v1/pool/prices").status_code == 503
    client = _client()
    for _ in range(2):
        result = client.get("/v1/pool/prices")
        assert result.status_code == 503 and "trades" not in result.json()
    assert calls == [1]


def test_cached_snapshot_survives_gzip_then_identity(monkeypatch):
    # GZipMiddleware rewrites the headers of the Response it sends in place. A
    # Response object reused from the cache then carried the gzip
    # Content-Length and Content-Encoding into the next request (Sentry: "Response
    # content longer than Content-Length"). Each request must get its own.
    from starlette.middleware.gzip import GZipMiddleware

    def read(book: str, *, end: datetime):
        return MinuteHistory(tuple(TapeRound(book, end - timedelta(minutes=i), 100 + i, 125, 3, 120, 130)
                                   for i in range(1, 200)), None, True)

    monkeypatch.setattr(pool_portal, "pool_exchange", lambda _: SimpleNamespace(views=SimpleNamespace(minute_history=read)))
    app = FastAPI()
    register_pool_prices(app, Settings(auction_enabled=True, auction_database_url="postgresql://unused@127.0.0.1:9/unused"))
    app.add_middleware(GZipMiddleware, minimum_size=1_000)
    client = TestClient(app)
    zipped = client.get("/v1/pool/prices", headers={"Accept-Encoding": "gzip"})
    assert zipped.headers["content-encoding"] == "gzip"
    for encoding in ("identity", "gzip", "identity"):
        again = client.get("/v1/pool/prices", headers={"Accept-Encoding": encoding})
        assert again.status_code == 200 and again.json() == zipped.json()
        if encoding == "identity":
            assert "content-encoding" not in again.headers
            assert int(again.headers["content-length"]) == len(again.content)
