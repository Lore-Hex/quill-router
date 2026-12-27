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


def test_only_a_strict_reader_refuses_a_field_that_is_there_twice_or_a_count_as_text() -> None:
    """The other lists are read as they were: one that has long said such a thing is not held for it."""
    twice, count = b'{"data": [{"id": "one", "owner": 1, "owner": 2}]}', b'{"total_count": "5", "data": [{"id": "one", "owner": 2}]}'
    for body, why in ((twice, "names a field twice"), (count, "count cannot be read")):
        with httpx.Client(transport=httpx.MockTransport(lambda _req, body=body: httpx.Response(200, content=body))) as client:
            assert catalog_get(client, URL).json()["data"] == [{"id": "one", "owner": 2}]
            with pytest.raises(ValueError, match=why):
                catalog_pages.collect_catalog(URL, client.get(URL), client.get, strict=True)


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


@pytest.mark.parametrize("none", [{}, {"total_pages": None}])
def test_last_page_that_changes_between_pages_is_not_published(none: dict[str, Any]) -> None:
    """Also beside another name of it that says nothing."""
    def serve(req: httpx.Request) -> httpx.Response:
        page = int(req.url.params.get("page", 1))
        return httpx.Response(200, json={"page": page, **none, "last_page": 4 - page, "data": [{"id": str(page)}]})

    with httpx.Client(transport=httpx.MockTransport(serve)) as client, pytest.raises(ValueError, match="contract changed between pages"):
        catalog_get(client, URL)


def test_second_page_http_failure_never_returns_page_one() -> None:
    def serve(req: httpx.Request) -> httpx.Response:
        if "cursor" in req.url.params:
            return httpx.Response(503)
        return httpx.Response(200, json={"next_cursor": "two", "data": [{"id": "one"}]})

    with httpx.Client(transport=httpx.MockTransport(serve)) as client, pytest.raises(httpx.HTTPStatusError):
        catalog_get(client, URL)


@pytest.mark.parametrize("relation", ["next", "NEXT", "next last", "last  Next"])
def test_a_link_header_names_the_next_page_in_any_case_and_among_others(relation: str) -> None:
    def serve(req: httpx.Request) -> httpx.Response:
        if req.url.params.get("page") == "2":
            return httpx.Response(200, json=[{"id": "two"}])
        links = f'<?plan=paid&page=1>; rel="prev", <?plan=paid&page=2>; rel="{relation}"'
        return httpx.Response(200, json=[{"id": "one"}], headers={"Link": links})

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        assert catalog_get(client, URL).json() == [{"id": "one"}, {"id": "two"}]


@pytest.mark.parametrize("partial", ["one", "two"])
def test_a_partial_reply_is_never_a_page(partial: str) -> None:
    def serve(req: httpx.Request) -> httpx.Response:
        page = "two" if "cursor" in req.url.params else "one"
        body = {"data": [{"id": page}], "next_cursor": "more" if page == "one" else None}
        return httpx.Response(206 if page == partial else 200, json=body)

    with httpx.Client(transport=httpx.MockTransport(serve)) as client, pytest.raises(ValueError, match="only part"):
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


def _list_log(caplog: pytest.LogCaptureFixture, answers: dict[str, Any]) -> list[str]:
    """What the log says of these lists, asked in this order."""
    catalog_pages._say_price_fields.cache_clear()
    serve = httpx.MockTransport(lambda request: httpx.Response(200, json=answers[str(request.url)]))
    with caplog.at_level(logging.INFO, logger="pricing"), httpx.Client(transport=serve) as client:
        for url in [url for url in answers if "page=2" not in url]:
            catalog_get(client, url)
    return [r.getMessage() for r in caplog.records if r.name == "pricing"]


@pytest.mark.parametrize(
    ("row", "names"),
    [
        ({"pricing": {"prompt": "0.1717"}}, "pricing.prompt"),
        ({"pricing": "0.1717"}, "pricing"),
        ({"pricing": {}, "prices": [], "rates": [1717]}, "prices,pricing,rates"),
        ({"pricing": {"asap": {"input": 1, "cached_input": 1}, "flex": [{"output": 1}]}},
         "pricing.asap.cached_input,pricing.asap.input,pricing.flex.output"),
        ({"price": {"input": {"text": {"long": {"max": 1}}}}}, "price.input.text.long"),  # No deeper than this.
        # Within a price field a name that is not plain is there, and is not told.
        ({"pricing": {"acme-secret-7b": {"input": 1}, "secret": 1}}, "pricing.?,pricing.?.input"),
        ({"offers": [{"inputPrice": 1717, "cost_per_token": 1717, "USD": 1717}]}, "USD,cost_per_token,inputPrice"),
        ({"inputTokenPricePer1M": 1, "pricePer1mPromptToken": 1, "output_price_per_1m": 1},
         "inputTokenPricePer1M,output_price_per_1m,pricePer1mPromptToken"),
        ({"price_tiers": [], "rate_limit": 1, "overpriced": 1, "costume": 1, "per_token": 1}, "price_tiers"),
        ({"input_token_rate": 1}, "input_token_rate"),
        # A key that is a value: whose model it is, or a provider's free text.
        ({"models": {"ft_acme_pricing_v1": {}, "low_cost_7b": {"price": 1717}}}, "price"),
        ({"metadata": {"org_secret_cost_center": "x", "price_1717": 1, "price_\u79d8": 1, "price_\u212a": 1}}, "none"),
        ({"price per token": 1, "price\ninput": 1, "price-input": 1}, "none"),
        ({"note": 'the "price": 1', "id": "price"}, "none"),  # Text, and no name of a field.
    ],
)
def test_the_log_names_only_plain_price_fields_of_a_list(
    row: dict[str, Any], names: str, caplog: pytest.LogCaptureFixture,
) -> None:
    assert _list_log(caplog, {URL: {"data": [{"id": "one"}, row]}}) == [
        f"pricing.list host=inventory.example price_fields={names}"
    ]


def test_the_log_of_a_list_has_no_part_of_the_address_but_its_host(caplog: pytest.LogCaptureFixture) -> None:
    url = "https://user:secret-word@inventory.example:8443/accounts/secret-account/models?key=secret-key"
    assert _list_log(caplog, {url: [{"id": "one"}]}) == ["pricing.list host=inventory.example price_fields=none"]


def test_the_log_has_each_host_and_answer_once(caplog: pytest.LogCaptureFixture) -> None:
    host = "https://inventory.example/v1"
    assert _list_log(caplog, {
        **{f"{host}/models/{n}": {"id": str(n)} for n in range(3)},
        f"{host}/offers": [{"price": 1}],
        f"{host}/paged": {"data": [{"id": "one"}], "next_page": 2},  # The first page speaks for the list.
        f"{host}/paged?page=2": {"data": [{"id": "two", "cost": 1}], "next_page": None},
        "https://other.example/v1/models": {"id": "one"},
    }) == [
        "pricing.list host=inventory.example price_fields=none",
        "pricing.list host=inventory.example price_fields=price",
        "pricing.list host=other.example price_fields=none",
    ]


def test_the_names_of_a_list_are_few_and_from_its_start(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [{"price": 1}, {"cost": 1}]
    monkeypatch.setattr(catalog_pages, "_MAX_FIELD_NODES", 2)  # The list, and its first row.
    assert catalog_pages.price_fields(rows) == ["price"]
    monkeypatch.setattr(catalog_pages, "_MAX_FIELD_NODES", 3)
    assert catalog_pages.price_fields(rows) == ["cost", "price"]
    longest = "price_" * 6 + "cost"  # 40 characters
    assert catalog_pages.price_fields({longest: 1, longest + "s": 1}) == [longest]
    names = [f"{a}_{b}_price" for a in ("input", "output", "cached")
             for b in ("text", "image", "audio", "video", "page", "token", "unit")]
    assert catalog_pages.price_fields(dict.fromkeys(names, 1)) == sorted(names)[:20]

