import httpx
import pytest

from scripts.pricing.providers.cloudflare_workers_ai import _account_catalog

URL = "https://api.cloudflare.com/client/v4/accounts/fixture/ai/models/search"


def _response(page, size, total, ids):
    rows = [{"id": str(i), "name": f"@cf/test/{i}"} for i in ids]
    return {"success": True, "result": rows,
            "result_info": {"page": page, "per_page": size, "count": len(rows), "total_count": total}}


def _read(server):
    def handle(request):
        assert str(request.url).split("?")[0] == URL
        return httpx.Response(200, json=server(int(request.url.params["page"]), int(request.url.params["per_page"])))

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        return _account_catalog(client, URL)


def test_sparse_account_pages_only_publish_after_second_partition_agrees():
    calls = []
    visible = {1, 49, 50, 230}

    def serve(page, size):
        calls.append((page, size))
        return _response(page, size, 300, sorted(i for i in visible if (page - 1) * size <= i < page * size))

    assert {int(r["id"]) for r in _read(serve)} == visible
    assert calls == [(n, 100) for n in range(1, 4)] + [(n, 50) for n in range(1, 7)]


def test_exact_count_walk_needs_no_confirmation():
    def serve(page, size):
        assert size == 100
        return _response(page, size, 103, range((page - 1) * size, min(page * size, 103)))

    assert len(_read(serve)) == 103


@pytest.mark.parametrize("bad", ["duplicate", "count", "wrong page", "growing total",
                                "empty", "changed on confirmation", "error with HTTP 200", "too large"])
def test_incomplete_or_unstable_inventory_never_returns_rows(bad):
    def serve(page, size):
        ids = [] if bad == "empty" or page > 1 else [1]
        if bad == "duplicate" and page == 2:
            ids = [1]
        if bad == "changed on confirmation" and size == 50 and page == 1:
            ids = [2]
        body = _response(page, size, 120, ids)
        if bad == "too large":
            body["result_info"]["total_count"] = 1_000_000
        if bad == "count":
            body["result_info"]["count"] += 1
        if bad == "wrong page":
            body["result_info"]["page"] += 1
        if bad == "growing total" and page == 2:
            body["result_info"]["total_count"] += 1
        if bad == "error with HTTP 200":
            body["success"] = False
        return body

    with pytest.raises(ValueError):
        _read(serve)
