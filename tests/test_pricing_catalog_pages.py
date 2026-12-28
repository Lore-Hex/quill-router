"""Full inventory collection is metadata-only, scoped to the original request."""
from __future__ import annotations

import logging
from typing import Any

import httpx
import pytest

from scripts.pricing import catalog_pages, refresh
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


def _page_body(extra: dict[str, Any], row_id: str) -> dict[str, Any]:
    return extra if "data" in extra else {**extra, "data": [{"id": row_id}]}


@pytest.mark.parametrize(("headers", "first", "second", "expected_param"), [
    # Case 1: Link header behind a parameter containing "=", any case, multi-word, unquoted, other rels beside it.
    ({"Link": '<?plan=paid&page=2>; title="a=b"; rel="next"'}, {}, {}, ("page", "2")),
    ({"Link": "<?plan=paid&page=2>; foo=a=b; rel=next"}, {}, {}, ("page", "2")),
    ({"Link": '<?plan=paid&page=1>; rel="prev", <?plan=paid&page=2>; title="k=v; x=y"; rel="last  Next", '
              '<?plan=paid&page=5>; rel="last"'}, {}, {}, ("page", "2")),
    ({"Link": "<?plan=paid&page=1>; rel=prev, <?plan=paid&page=2>; rel=NEXT, <?plan=paid&page=5>; rel=last"},
     {}, {}, ("page", "2")),
    ([("Link", '<?plan=paid&page=1>; rel="prev"'), ("Link", '<?plan=paid&page=2>; rel="next"')],
     {}, {}, ("page", "2")),
    ({"Link": "<?plan=paid&page=2>; rel='next'; title*=UTF-8'en'Next%20page"}, {}, {}, ("page", "2")),
    ({"Link": r'<?plan=paid&page=2>; REL="last \n\e\x\t"'}, {}, {}, ("page", "2")),
    # The first rel counts, and a link with an anchor is another page's.
    ({"Link": "<?plan=paid&page=2>; rel=prev; rel=next"}, {}, None, None),
    ({"Link": '<?plan=paid&page=2>; rel=next; anchor="/other"'}, {}, None, None),
    # Unreadable or non-next Link header without rel=next does not interfere.
    ({"Link": 'garbage; rel="canonical"'}, {}, None, None),
    ({"Link": '<?plan=paid&page=1>; rel="prev"; title="see rel=next"'}, {}, None, None),
    # Case 2 agreement: same target in different param order, empty signs beside a real one, has_more beside cursor.
    ({"Link": '<?page=2&plan=paid>; rel="next"'},
     {"pagination": {"current_page": 1, "total_pages": 2}},
     {"pagination": {"current_page": 2, "total_pages": 2}}, ("page", "2")),
    ({}, {"next": "?page=2&plan=paid", "pagination": {"next": "?plan=paid&page=2"}}, {}, ("page", "2")),
    ({}, {"next_cursor": "tok", "nextCursor": "tok"}, {}, ("cursor", "tok")),
    ({"Link": '<?plan=paid&page=2>; rel="next"'}, {"next_page": "?plan=paid&page=2"}, {}, ("page", "2")),
    # Each name of a link, as text and as an object, and each place that has one.
    *(({}, {name: link}, {}, ("page", "2")) for name in ("next", "next_page_url", "next_url", "NextPageLink", "next_page")
      for link in ("?plan=paid&page=2", {"href": "?plan=paid&page=2"})),
    *(({}, {place: {"next": "?plan=paid&page=2"}}, {}, ("page", "2"))
      for place in ("pagination", "result_info", "meta", "links")),
    *(({}, {"data": {place: {"next": "?plan=paid&page=2"}, "endpoints": [{"id": "first"}]}},
       {"data": {"endpoints": [{"id": "later"}]}}, ("page", "2"))
      for place in ("pagination", "result_info", "meta", "links")),
    ({}, {"links": [{"rel": "self", "href": "?plan=paid"}, {"rel": "next", "href": "?plan=paid&page=2"}]},
     {"links": [{"rel": "next", "href": None}]}, ("page", "2")),
    # What is said twice may be said once later on.
    ({}, {"page": 1, "total_pages": 2, "last_page": 2, "total_count": 2}, {"page": 2, "total_pages": 2}, ("page", "2")),
    ({}, {"next": None, "next_url": "", "NextPageLink": {}, "next_page_url": {"href": ""},
          "has_more": False, "next_cursor": "tok"}, {}, ("cursor", "tok")),
    ({}, {"has_more": True, "next_cursor": "tok"}, {"has_more": False}, ("cursor", "tok")),
    ({}, {"hasMore": True, "data": {"endpoints": [{"id": "first"}], "next_cursor": "tok"}},
     {"hasMore": False, "data": {"endpoints": [{"id": "later"}], "next_cursor": None}}, ("cursor", "tok")),
    ({}, {"has_more": False, "last_id": "first"}, None, None),
    # The last_id is only where to go on from when nothing else says where.
    ({}, {"has_more": True, "last_id": "first", "next_cursor": "tok"}, {"has_more": False, "last_id": "later"},
     ("cursor", "tok")),
    ({"Link": '<?plan=paid&page=2>; rel="next"'}, {"has_more": True, "last_id": "first"}, {"has_more": False},
     ("page", "2")),
    # Case 3: empty total_pages beside stable last_page.
    ({}, {"pagination": {"current_page": 1, "total_pages": "", "last_page": 2}},
     {"pagination": {"current_page": 2, "total_pages": "", "last_page": 2}}, ("page", "2")),
    ({}, {"pagination": {"current_page": 1, "total_pages": None, "last_page": 2}},
     {"pagination": {"current_page": 2, "total_pages": None, "last_page": 2}}, ("page", "2")),
    # The count and the page size are asked only when no number of pages is given.
    ({}, {"page": 1, "total_pages": 2, "per_page": "1", "total_count": 2},
     {"page": 2, "total_pages": 2, "per_page": "1", "total_count": 2}, ("page", "2")),
    # Case 4: links.pages with page numbers.
    ({}, {"links": {"pages": {"page": 1, "total_pages": 2}}},
     {"links": {"pages": {"page": 2, "total_pages": 2}}}, ("page", "2")),
    ({}, {"links": {"pages": {"page": 1, "per_page": 1, "total_count": 2}}},
     {"links": {"pages": {"page": 2, "per_page": 1, "total_count": 2}}}, ("page", "2")),
    # Case 5: total_count: null beside page and next_page.
    ({}, {"page": 1, "total_count": None, "next_page": 2},
     {"page": 2, "total_count": None, "next_page": None}, ("page", "2")),
    ({}, {"pagination": {"page": 1, "total_count": None, "next_page": 2}},
     {"pagination": {"page": 2, "total_count": None, "next_page": None}}, ("page", "2")),
    # Case 6: every cursor in _CURSORS (and after_id) goes out under its exact parameter name.
    ({}, {"next_cursor": "c-one"}, {}, ("cursor", "c-one")),
    ({}, {"nextCursor": "c-two"}, {}, ("cursor", "c-two")),
    ({}, {"nextPageToken": "c-three"}, {}, ("pageToken", "c-three")),
    ({}, {"next_page_token": "c-four"}, {}, ("page_token", "c-four")),
    ({}, {"has_more": True, "last_id": "c-five"}, {"has_more": False}, ("after_id", "c-five")),
])
def test_continuation_signs_that_agree_or_finish(
    headers: dict[str, str] | list[tuple[str, str]], first: dict[str, Any], second: dict[str, Any] | None,
    expected_param: tuple[str, str] | None,
) -> None:
    seen: list[httpx.Request] = []

    def serve(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if len(seen) == 1:
            return httpx.Response(200, json=_page_body(first, "first"), headers=headers)
        assert second is not None
        return httpx.Response(200, json=_page_body(second, "later"))

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        result = catalog_get(client, URL).json()
    rows = result["data"]["endpoints"] if isinstance(result["data"], dict) else result["data"]
    if expected_param is None:
        assert len(seen) == 1 and rows == [{"id": "first"}]
    else:
        assert len(seen) == 2 and rows == [{"id": "first"}, {"id": "later"}]
        assert dict(seen[1].url.params) == {"plan": "paid", expected_param[0]: expected_param[1]}


@pytest.mark.parametrize(("headers", "first", "second"), [
    # Case 1: empty Link target, unreadable Link header with rel=next, conflicting Link headers.
    ({"Link": '<>; rel="next"'}, {}, None),
    ({"Link": '<   >; rel="next"'}, {}, None),
    ({"Link": '<>; rel="next"'}, {"next_cursor": "secret-tok"}, None),
    ({"Link": '?plan=paid&page=2&s=secret; rel="next"'}, {}, None),
    ({"Link": '<?plan=paid&page=2&s=secret; rel="next"'}, {}, None),
    ({"Link": '<?plan=paid&page=2>; title="secret; rel="next"'}, {}, None),
    ({"Link": '<?plan=paid&page=2>; rel="next'}, {}, None),
    ({"Link": "<?plan=paid&page=2>; rel=last next"}, {}, None),
    ({"Link": "<?plan=paid&page=2>; rel='last next'"}, {}, None),
    ({"Link": '<?plan=paid&page=2>rel="next"'}, {}, None),
    ({"Link": "bad; rel=" + " " * 100_000 + "next"}, {}, None),
    ({"Link": '<https://[secret-name]/v1/models>; rel="next"'}, {}, None),
    ({}, {"next": "https://[secret-name]/v1/models"}, None),
    ({}, {"links": [{"rel": ["next"], "url": "?plan=paid&page=2&s=secret"}]}, None),
    # Signs of another kind than they should be.
    *(({}, {name: value}, None) for name, value in (
        ("next_cursor", 2), ("nextPageToken", ["secret"]), ("next", 2), ("next_page", 1), ("next_page", 3),
        ("next_page", True), ("next_page", "2"), ("has_more", "secret"), ("hasMore", 1))),
    # More rows are counted than there are, in each place that has a count.
    *(({}, {"data": [{"id": "first"}], **block}, None) for block in (
        {"total": 2}, {"meta": {"total_items": 2}}, {"links": {"pages": {"total_count": 2}}},
        {"pagination": {"total": 1}, "result_info": {"total": 2}})),
    *(({}, {"data": {"endpoints": [{"id": "first"}], **block}}, None) for block in (
        {"total": 2}, {"meta": {"total_count": 2}}, {"links": {"pages": {"total_count": 2}}})),
    ({"Link": '<?plan=paid&page=1>; rel="prev" <?plan=paid&page=2>; rel="next"'}, {}, None),
    ({"Link": '<?plan=paid&page=2>; rel="next", <?plan=paid&page=3>; rel="next"'}, {}, None),
    ([("Link", '<?plan=paid&page=2>; rel="next"'), ("Link", '<?plan=paid&page=3>; rel="next"')], {}, None),
    # Case 2: conflicting addresses across header, body blocks, cursor names, cursor vs page, data block.
    ({"Link": '<?plan=paid&page=2>; rel="next"'}, {"next": "?plan=paid&page=3"}, None),
    ({}, {"next": "?plan=paid&page=2", "pagination": {"next": "?plan=paid&page=3"}}, None),
    ({}, {"next": "?plan=paid&page=2", "next_url": "?plan=paid&page=3"}, None),
    ({}, {"next_cursor": "secret-a", "nextCursor": "secret-b"}, None),
    ({}, {"next_cursor": "secret-tok", "nextPageToken": "secret-tok"}, None),
    ({}, {"next_cursor": "2", "next_page": 2}, None),
    ({}, {"next_cursor": "secret-tok", "pagination": {"current_page": 1, "total_pages": 2}}, None),
    ({}, {"next": "?plan=paid&page=2",
          "data": {"next": "?plan=paid&page=3", "endpoints": [{"id": "first"}]}}, None),
    # Signs that say there is more without a usable address.
    ({}, {"has_more": True}, None),
    ({}, {"has_more": False, "hasMore": True}, None),
    ({}, {"has_more": True, "last_id": "secret-a", "data": {
        "has_more": True, "last_id": "secret-b", "endpoints": [{"id": "first"}]}}, None),
    ({}, {"next": {"url": "?plan=paid&page=2&s=secret"}}, None),
    ({}, {"pagination": {"current_page": 1, "page": 2, "total_pages": 3}}, None),
    ({}, {"page": 1, "total_pages": 1, "last_page": 2}, None),
    ({}, {"page": 1, "total_pages": 2, "last_page": 1}, None),
    ({}, {"page": 1, "total_pages": [1]}, None),
    # Case 3: empty total_pages beside a last_page that changes between pages.
    ({}, {"pagination": {"current_page": 1, "total_pages": "", "last_page": 2}},
     {"pagination": {"current_page": 2, "total_pages": "", "last_page": 3}}),
    ({}, {"pagination": {"current_page": 1, "total_pages": None, "last_page": 2}},
     {"pagination": {"current_page": 2, "total_pages": None, "last_page": 3}}),
    # Case 4: links.pages page numbers changing, dropping, or conflicting.
    ({}, {"links": {"pages": {"page": 1, "total_pages": 2}}},
     {"links": {"pages": {"page": 2, "total_pages": 3}}}),
    ({}, {"links": {"pages": {"page": 1, "total_pages": 2}}}, {}),
    ({}, {"links": {"pages": {"page": 1, "total_pages": 2, "next": "?plan=paid&page=3"}}}, None),
    ({}, {"data": {"links": {"pages": {"page": 1, "total_pages": 2}}, "endpoints": [{"id": "first"}]}},
     {"data": {"links": {"pages": {"page": 2, "total_pages": 3}}, "endpoints": [{"id": "later"}]}}),
    ({}, {"page": 1, "total_pages": 2, "meta": {"page": 1, "total_pages": 2}},
     {"page": 2, "total_pages": 2, "meta": {"page": 2, "total_pages": 3}}),
    ({}, {"page": 1, "total_pages": 2, "meta": {"page": 1, "total_pages": 3}}, None),
    # Loop detection across reordered query parameters.
    ({}, {"next": "?plan=paid&page=2"}, {"next": "?page=2&plan=paid"}),
])
def test_continuation_signs_that_conflict_or_lack_an_address_fail(
    headers: dict[str, str] | list[tuple[str, str]], first: dict[str, Any], second: dict[str, Any] | None,
) -> None:
    seen: list[httpx.Request] = []

    def serve(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if len(seen) == 1:
            return httpx.Response(200, json=_page_body(first, "first"), headers=headers)
        assert second is not None
        return httpx.Response(200, json=_page_body(second, "later"))

    with httpx.Client(transport=httpx.MockTransport(serve)) as client, pytest.raises(ValueError) as exc:
        catalog_get(client, URL)
    assert "secret" not in str(exc.value).lower()
    assert len(seen) == (1 if second is None else 2)


@pytest.mark.parametrize(("link_header", "ok"), [
    ('<?plan=paid&page=2>; title="a=b"; rel="next"', True),
    ('<?plan=paid&page=2>; rel="next", <?page=2&plan=paid>; rel="next"', True),
    ('<>; rel="next"', False),
    ('?plan=paid&page=2; rel="next"', False),
    ('<?plan=paid&page=2>; rel="next", <?plan=paid&page=3>; rel="next"', False),
])
def test_text_pages_share_link_header_parsing(link_header: str, ok: bool) -> None:
    seen: list[httpx.Request] = []

    def serve(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if req.url.params.get("page") == "2":
            return httpx.Response(200, text="page-two")
        return httpx.Response(200, text="page-one", headers={"Link": link_header})

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        if ok:
            assert collect_text_pages(URL, client.get(URL), client.get) == "page-one\npage-two"
        else:
            with pytest.raises(ValueError):
                collect_text_pages(URL, client.get(URL), client.get)
    assert len(seen) == (2 if ok else 1)


@pytest.mark.parametrize("wrong", [None, "a page is short", "the number of pages changes", "the count changes"])
def test_every_page_of_a_long_list_is_read_and_checked(wrong: str | None) -> None:
    def serve(req: httpx.Request) -> httpx.Response:
        page = int(req.url.params.get("page", "1"))
        last = page == 4
        rows = [{"id": f"{page}-{n}"} for n in range(1 if last and wrong == "a page is short" else 2)]
        return httpx.Response(200, json={"data": rows, "meta": {
            "page": page, "total_pages": 5 if last and wrong == "the number of pages changes" else 4,
            "total": 9 if page == 3 and wrong == "the count changes" else 8}})

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        if wrong:
            with pytest.raises(ValueError):
                catalog_get(client, URL)
        else:
            rows = catalog_get(client, URL).json()["data"]
            assert rows == [{"id": f"{page}-{n}"} for page in range(1, 5) for n in range(2)]


@pytest.mark.parametrize("body", [
    '{"next_cursor": "two", "next_cursor": null, "data": [{"id": "one"}]}',
    '{"data": [{"id": "secret"}], "data": [{"id": "one"}]}',
    '{"data": [{"id": "one"}], "meta": {"total": 2, "total": 1}}',
])
def test_a_list_that_names_a_page_sign_twice_is_refused(body: str) -> None:
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=body))) as client:
        with pytest.raises(ValueError, match="twice"):
            catalog_get(client, URL)


def test_the_refreshs_log_has_no_query_of_an_address(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    def refresh_one(**_: object) -> int:
        def serve(req: httpx.Request) -> httpx.Response:
            more = "cursor" not in req.url.params
            return httpx.Response(200, json={"data": [{"id": str(more)}], "next_cursor": "secret" if more else None})

        with httpx.Client(transport=httpx.MockTransport(serve)) as client:
            assert len(catalog_get(client, URL).json()["data"]) == 2
        return 0

    monkeypatch.setattr(refresh, "_copy_published_prices", dict)
    monkeypatch.setattr(refresh, "_refresh", refresh_one)
    with caplog.at_level(logging.INFO):
        assert refresh.main([]) == 0
    asked = [record.getMessage() for record in caplog.records if record.name == "httpx"]
    assert len(asked) == 2 and all("inventory.example/v1/models" in line for line in asked)
    assert "secret" not in caplog.text and "plan=paid" not in caplog.text

