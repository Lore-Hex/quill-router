"""Full inventory collection is metadata-only, scoped to the original request."""
from __future__ import annotations

import logging
from typing import Any

import httpx
import pytest

from scripts.pricing import catalog_pages
from scripts.pricing.catalog_pages import catalog_get, collect_text_pages

URL = "https://inventory.example/v1/models?plan=paid"


@pytest.mark.parametrize(("first", "last", "query"), [
    ({"pagination": {"current_page": 1, "total_pages": 2}}, {"pagination": {"current_page": 2, "total_pages": 2}}, "page=2"),
    ({"result_info": {"page": 1, "per_page": 1, "total_count": 2}}, {"result_info": {"page": 2, "per_page": 1, "total_count": 2}}, "page=2"),
    ({"nextPageToken": "opaque+1"}, {}, "pageToken=opaque%2B1"),
    ({"next_cursor": "opaque"}, {"next_cursor": None}, "cursor=opaque"),
    ({"has_more": True, "last_id": "first"}, {"has_more": False}, "after_id=first"),
    ({"links": {"pages": {"next": "?plan=paid&page=2"}}}, {}, "page=2"),
])
def test_full_catalog(first: dict[str, Any], last: dict[str, Any], query: str) -> None:
    seen = []

    def serve(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        assert req.headers["Authorization"] == "Bearer fixture"
        assert req.url.params["plan"] == "paid"
        body = {**first, "data": [{"id": "first"}]} if len(seen) == 1 else {**last, "data": [{"id": "later"}]}
        return httpx.Response(200, json=body)

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        result = catalog_get(client, URL, headers={"Authorization": "Bearer fixture"}).json()
    assert result["data"] == [{"id": "first"}, {"id": "later"}]
    assert len(seen) == 2
    assert query in str(seen[1].url)


@pytest.mark.parametrize("link", [
    "https://elsewhere.example/v1/models?plan=paid", "/v1/account?plan=paid",
    "?plan=free&page=2", "?plan=paid&page=2&key=other", "http://inventory.example/v1/models",
])
def test_reject_unsafe_link_without_second_request(link: str) -> None:
    seen = []

    def serve(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json=[{"id": "one"}], headers={"Link": f'<{link}>; rel="next"'})

    with httpx.Client(transport=httpx.MockTransport(serve)) as client, pytest.raises(ValueError):
        catalog_get(client, URL)
    assert len(seen) == 1


@pytest.mark.parametrize("second", [
    {"pagination": {"current_page": 2, "total_pages": 3}, "data": [{"id": "two"}]},
    {"data": [{"id": "two"}]},
    {"pagination": {"current_page": 2, "total_pages": 2}, "data": [{"id": "one", "price": 4}]},
    {"pagination": {"current_page": 2, "total_pages": 2}, "items": [{"id": "two"}]},
])
def test_inconsistent_inventory_is_not_published(second: dict[str, Any]) -> None:
    def serve(req: httpx.Request) -> httpx.Response:
        first = {"pagination": {"current_page": 1, "total_pages": 2}, "data": [{"id": "one"}]}
        return httpx.Response(200, json=second if "page" in req.url.params else first)

    with httpx.Client(transport=httpx.MockTransport(serve)) as client, pytest.raises(ValueError):
        catalog_get(client, URL)


def test_second_page_http_failure_never_returns_page_one() -> None:
    def serve(req: httpx.Request) -> httpx.Response:
        if "cursor" in req.url.params:
            return httpx.Response(503)
        return httpx.Response(200, json={"next_cursor": "two", "data": [{"id": "one"}]})

    with httpx.Client(transport=httpx.MockTransport(serve)) as client, pytest.raises(httpx.HTTPStatusError):
        catalog_get(client, URL)


def test_first_unauthorized_is_preserved_for_provider_specific_handler() -> None:
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(403))) as client:
        assert catalog_get(client, URL).status_code == 403


def test_html_prices_follow_next_page_not_next_chapter() -> None:
    def serve(req: httpx.Request) -> httpx.Response:
        if req.url.params.get("page") == "2":
            return httpx.Response(200, text='<a rel="next" href="/different-chapter">other</a>later model')
        return httpx.Response(200, text='<link rel="next" href="?plan=paid&amp;page=2">first model')

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        result = collect_text_pages(URL, client.get(URL), client.get)
    assert "first model" in result and "later model" in result


def test_openrouter_nested_endpoints() -> None:
    def serve(req: httpx.Request) -> httpx.Response:
        last = "cursor" in req.url.params
        return httpx.Response(200, json={"data": {
            "id": "model", "next_cursor": None if last else "two",
            "endpoints": [{"tag": "later" if last else "first"}],
        }})

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        rows = catalog_get(client, URL).json()["data"]["endpoints"]
    assert rows == [{"tag": "first"}, {"tag": "later"}]


def test_html_numbered_paths_stay_in_same_collection() -> None:
    urls = ["https://inventory.example/pricing", "https://inventory.example/pricing/page/2",
            "https://inventory.example/pricing/page/3"]
    seen = []

    def serve(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url))
        i = len(seen)
        link = f'<link rel="next" href="{urls[i]}">' if i < len(urls) else ""
        return httpx.Response(200, text=f"model-{i}{link}")

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        result = collect_text_pages(urls[0], client.get(urls[0]), client.get)
    assert seen == urls and all(f"model-{i}" in result for i in (1, 2, 3))


@pytest.mark.parametrize("link", ["/pricing/page/3", "/other/page/2", "https://external.example/pricing/page/2"])
def test_html_invalid_numbered_path_is_not_a_complete_first_page(link: str) -> None:
    url = "https://inventory.example/pricing"
    with httpx.Client(transport=httpx.MockTransport(
        lambda req: httpx.Response(200, text=f'<link rel="next" href="{link}">'),
    )) as client, pytest.raises(ValueError, match="origin or path"):
        collect_text_pages(url, client.get(url), lambda target: pytest.fail("unexpected continuation"))


def test_declared_total_without_continuation_fails_closed() -> None:
    with httpx.Client(transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json={"total_count": 2, "data": [{"id": "one"}]}),
    )) as client, pytest.raises(ValueError, match="row count"):
        catalog_get(client, URL)


def _list_log(caplog: pytest.LogCaptureFixture, answer: Any, *urls: str) -> list[str]:
    catalog_pages._say_price_fields.cache_clear()
    caplog.clear()
    serve = httpx.MockTransport(lambda _request: httpx.Response(200, json=answer))
    with caplog.at_level(logging.INFO, logger="pricing"), httpx.Client(transport=serve) as client:
        for url in urls:
            catalog_get(client, url)
    return [r.getMessage() for r in caplog.records if r.name == "pricing"]


@pytest.mark.parametrize(
    ("row", "names"),
    [
        ({"pricing": {"prompt_price": "0.1717"}}, "pricing"),
        ({"offers": [{"inputPrice": 1717, "cost_per_token": 1717, "USD": 1717}]}, "USD,cost_per_token,inputPrice"),
        ({"inputTokenPricePer1M": 1, "pricePer1mPromptToken": 1, "output_price_per_1m": 1},
         "inputTokenPricePer1M,output_price_per_1m,pricePer1mPromptToken"),
        ({"price_tiers": [], "rate_limit": 1717, "overpriced": 1717, "costume": 1717, "per_token": 1717}, "price_tiers"),
        ({"input_token_rate": 1717}, "input_token_rate"),
        ({"a": {"b": {"price": 1717}}}, "price"),
        ({"a": {"b": {"c": {"price": 1717}}}}, "none"),  # The walk is short.
        # A key that is a value: whose model it is, or a provider's free text.
        ({"models": {"ft_acme_pricing_v1": {}, "low_cost_7b": {"price": 1717}}}, "price"),
        ({"metadata": {"org_secret_cost_center": "x", "price_1717": 1, "price_\u79d8": 1, "price of 1717": 1}}, "none"),
    ],
)
def test_the_log_names_only_plain_price_fields_of_a_list(
    row: dict[str, Any], names: str, caplog: pytest.LogCaptureFixture,
) -> None:
    assert _list_log(caplog, {"data": [{"id": "one"}, row]}, URL) == [
        f"pricing.list host=inventory.example price_fields={names}"
    ]


def test_the_log_of_a_list_has_no_part_of_the_address_but_its_host(caplog: pytest.LogCaptureFixture) -> None:
    url = "https://user:secret-word@inventory.example:8443/accounts/secret-account/models?key=secret-key"
    assert _list_log(caplog, [{"id": "one"}], url) == ["pricing.list host=inventory.example price_fields=none"]


def test_a_host_that_is_asked_for_each_model_is_in_the_log_once(caplog: pytest.LogCaptureFixture) -> None:
    urls = [f"https://inventory.example/v1/models/{n}/endpoints" for n in range(3)]
    assert len(_list_log(caplog, {"data": [{"price": 1}]}, *urls, "https://other.example/v1/models")) == 2


def test_the_names_of_a_long_list_come_from_its_first_rows() -> None:
    rows = [{"id": str(n)} for n in range(1_000)]
    assert catalog_pages.price_fields([*rows, {"price": 1}]) == set()
    assert catalog_pages.price_fields([{"price": 1}, *rows]) == {"price"}
    by_name = {str(n): {"id": str(n)} for n in range(1_000)}
    assert catalog_pages.price_fields({**by_name, "last": {"price": 1}}) == set()
    assert catalog_pages.price_fields({"first": {"price": 1}, **by_name}) == {"price"}
