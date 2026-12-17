from __future__ import annotations

import ast
import json
import re
from decimal import Decimal
from typing import Any

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from trusted_router import pool_portal
from trusted_router.config import Settings
from trusted_router.content import token_index
from trusted_router.dashboard import (
    PUBLIC_PAGES,
    format_pool_dollars,
    pool_rate_card_rows,
)
from trusted_router.main import create_app
from trusted_router.seo_meta import SEO_DESCRIPTION_MAX_LENGTH, SEO_DESCRIPTION_MIN_LENGTH
from trusted_router.token_auction import service as auction_service


def _settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "environment": "test",
        "sentry_dsn": None,
        "internal_gateway_token": None,
        "stripe_secret_key": None,
        "stripe_webhook_secret": None,
        "google_client_id": None,
        "google_client_secret": None,
        "google_oauth_redirect_url": None,
        "github_client_id": None,
        "github_client_secret": None,
        "github_oauth_redirect_url": None,
        "email_signup_enabled": True,
        "wallet_signup_enabled": True,
    }
    base.update(overrides)
    return Settings(**base)


def _client(**overrides: Any) -> TestClient:
    return TestClient(create_app(_settings(**overrides), init_observability=False))


@pytest.fixture(scope="module")
def pool_client() -> TestClient:
    return _client(auction_docs_enabled=True)


def _collapsed_text(node: Any) -> str:
    return " ".join(node.get_text(" ").split())


def test_auction_docs_switch_default_truth_table_and_read_only() -> None:
    default = _settings()
    assert default.auction_enabled is False
    assert default.auction_docs_enabled is False
    assert default.auction_docs_visible is False

    docs_only = _settings(auction_docs_enabled=True)
    assert docs_only.auction_enabled is False
    assert docs_only.auction_docs_enabled is True
    assert docs_only.auction_docs_visible is True

    auction_only = _settings(
        auction_enabled=True,
        auction_database_url="postgresql://unused@127.0.0.1:9/unused",
        auction_docs_enabled=False,
    )
    assert auction_only.auction_enabled is True
    assert auction_only.auction_docs_enabled is False
    assert auction_only.auction_docs_visible is True

    both = _settings(
        auction_enabled=True,
        auction_database_url="postgresql://unused@127.0.0.1:9/unused",
        auction_docs_enabled=True,
    )
    assert both.auction_docs_visible is True

    with pytest.raises((AttributeError, ValueError)):
        default.auction_docs_visible = True  # type: ignore[misc]


def test_pool_docs_hidden_by_default(client: TestClient) -> None:
    assert "docs/pool" not in PUBLIC_PAGES

    for path in ("/docs/pool", "/docs/pool/", "/docs/pool/providers", "/docs/pool/providers/"):
        assert client.get(path).status_code == 404
        assert client.head(path).status_code == 404

    for path in (
        "/llms.txt",
        "/.well-known/llms.txt",
        "/docs/llms.txt",
        "/docs/llms-full.txt",
        "/llms-full.txt",
        "/sitemap.xml",
        "/sitemap-core.xml",
        "/docs",
    ):
        resp = client.get(path)
        assert resp.status_code == 200, path
        assert "/docs/pool" not in resp.text, path


def test_agent_listings_and_sitemap_diff_exactly_when_visible(
    client: TestClient,
    pool_client: TestClient,
) -> None:
    # /llms.txt and /.well-known/llms.txt
    off_llms = client.get("/llms.txt").text
    on_llms = pool_client.get("/llms.txt").text
    assert client.get("/.well-known/llms.txt").text == off_llms
    assert pool_client.get("/.well-known/llms.txt").text == on_llms

    expected_llms_line = (
        "- [Pool: batch inference at auction prices](https://trustedrouter.com/docs/pool)"
    )
    on_llms_lines = on_llms.splitlines()
    batch_idx = on_llms_lines.index("- [Batch API](https://trustedrouter.com/docs/batch)")
    assert on_llms_lines[batch_idx + 1] == expected_llms_line
    del on_llms_lines[batch_idx + 1]
    assert "\n".join(on_llms_lines) + ("\n" if on_llms.endswith("\n") else "") == off_llms

    # /docs/llms.txt
    expected_docs_line = (
        '- Pool (batch inference at the minute auction\'s price; add a "pool" block '
        "to POST /api/beta/batches): https://trustedrouter.com/docs/pool"
    )
    off_docs_llms = client.get("/docs/llms.txt").text
    on_docs_llms = pool_client.get("/docs/llms.txt").text
    on_docs_lines = on_docs_llms.splitlines()
    batch_idx = on_docs_lines.index("- Batch API: https://trustedrouter.com/docs/batch")
    assert on_docs_lines[batch_idx + 1] == expected_docs_line
    del on_docs_lines[batch_idx + 1]
    assert (
        "\n".join(on_docs_lines) + ("\n" if on_docs_llms.endswith("\n") else "")
        == off_docs_llms
    )

    # /docs/llms-full.txt and /llms-full.txt
    off_full = client.get("/docs/llms-full.txt").text
    on_full = pool_client.get("/docs/llms-full.txt").text
    assert client.get("/llms-full.txt").text == off_full
    assert pool_client.get("/llms-full.txt").text == on_full

    on_full_lines = on_full.splitlines()
    batch_idx = on_full_lines.index("- Batch API: https://trustedrouter.com/docs/batch")
    assert on_full_lines[batch_idx + 1] == expected_docs_line
    del on_full_lines[batch_idx + 1]
    assert "\n".join(on_full_lines) + ("\n" if on_full.endswith("\n") else "") == off_full

    # Sitemap includes /docs/pool when on, and /docs navigation stays untouched.
    assert (
        "<loc>https://trustedrouter.com/docs/pool</loc>"
        in pool_client.get("/sitemap-core.xml").text
    )
    assert "/docs/pool" not in pool_client.get("/docs").text


def test_pool_docs_visible_with_docs_flag_metadata_and_headers(
    pool_client: TestClient,
) -> None:
    for path in ("/docs/pool", "/docs/pool/"):
        assert pool_client.get(path).status_code == 200
        assert pool_client.head(path).status_code == 200

    pool_resp = pool_client.get("/docs/pool")
    batch_resp = pool_client.get("/docs/batch")

    soup = BeautifulSoup(pool_resp.text, "html.parser")
    canonical = soup.find("link", rel="canonical")
    assert canonical is not None
    assert canonical.get("href") == "https://trustedrouter.com/docs/pool"

    title_tag = soup.find("title")
    assert title_tag is not None
    assert title_tag.get_text() == "Pool: Batch Inference at Auction Prices | TrustedRouter"
    assert len(title_tag.get_text()) <= 60

    desc_tag = soup.find("meta", attrs={"name": "description"})
    assert desc_tag is not None
    desc = str(desc_tag.get("content") or "")
    assert SEO_DESCRIPTION_MIN_LENGTH <= len(desc) <= SEO_DESCRIPTION_MAX_LENGTH
    assert not desc.endswith("...")

    assert len(soup.find_all("h1")) == 1

    # Baseline security headers match other public docs pages.
    for header in (
        "content-type",
        "strict-transport-security",
        "x-content-type-options",
        "x-frame-options",
        "referrer-policy",
        "vary",
    ):
        assert pool_resp.headers.get(header) == batch_resp.headers.get(header), header
    assert pool_resp.headers.get("x-content-type-options") == "nosniff"
    assert pool_resp.headers.get("x-frame-options") == "SAMEORIGIN"
    assert pool_resp.headers.get("referrer-policy") == "strict-origin-when-cross-origin"
    assert (
        "content-security-policy" in pool_resp.headers
        or "content-security-policy-report-only" in pool_resp.headers
    )
    assert set(pool_resp.headers.keys()) == set(batch_resp.headers.keys())


def test_pool_docs_visible_with_auction_enabled_without_db_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _must_not_build_service(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("public Pool docs must not build or use the auction service")

    monkeypatch.setattr(auction_service, "get_auction_service", _must_not_build_service)
    monkeypatch.setattr(auction_service, "build_auction_service", _must_not_build_service)
    monkeypatch.setattr(pool_portal, "pool_exchange", _must_not_build_service)

    auction_client = _client(
        auction_enabled=True,
        auction_database_url="postgresql://unused@127.0.0.1:9/unused",
        auction_docs_enabled=False,
    )

    resp = auction_client.get("/docs/pool")
    assert resp.status_code == 200
    assert "Pool: Batch Inference at Auction Prices" in resp.text

    for path in (
        "/llms.txt",
        "/.well-known/llms.txt",
        "/docs/llms.txt",
        "/docs/llms-full.txt",
        "/llms-full.txt",
    ):
        llms_resp = auction_client.get(path)
        assert llms_resp.status_code == 200, path
        assert "/docs/pool" in llms_resp.text, path

    sitemap_resp = auction_client.get("/sitemap-core.xml")
    assert sitemap_resp.status_code == 200
    assert "<loc>https://trustedrouter.com/docs/pool</loc>" in sitemap_resp.text


def test_pool_docs_content_examples_wording_and_hygiene(
    pool_client: TestClient,
) -> None:
    resp = pool_client.get("/docs/pool")
    assert resp.status_code == 200

    soup = BeautifulSoup(resp.text, "html.parser")
    main = soup.find("main")
    assert main is not None

    # This page is the API reference; Pool's market page is on the New York Token Exchange.
    assert main.find("a", href="https://nytokenexchange.com/pool") is not None

    # Security / template hygiene in the page's own content block.
    for script in main.find_all("script"):
        assert script.get("src"), "inline <script> found in <main>"
    assert main.find("style") is None
    for tag in main.find_all(True):
        for attr in tag.attrs:
            assert not attr.lower().startswith("on"), f"inline handler {attr} on <{tag.name}>"

    code_blocks = [block.get_text() for block in main.find_all("code")]
    pre_blocks = [pre.get_text() for pre in main.find_all("pre")]
    assert len(pre_blocks) >= 2
    python_example = pre_blocks[0]
    curl_example = pre_blocks[1]

    # Exact Python example checks.
    for needle in (
        'root = "https://api.trustedrouter.com"',
        'f"{root}/api/beta/batches"',
        '"endpoint": "/v1/chat/completions"',
        '"model": "professional"',
        '"max_price": "85%"',
        '"finish_within": "4h"',
        '"on_deadline": "spot"',
        '"custom_id"',
        '"max_tokens": 512',
        "time.sleep(30)",
    ):
        assert needle in python_example, needle
    py_pool_match = re.search(r'"pool":\s*(\{[^}]*\})', python_example)
    assert py_pool_match is not None
    assert ast.literal_eval(py_pool_match.group(1)) == {
        "max_price": "85%",
        "finish_within": "4h",
        "on_deadline": "spot",
    }
    assert "min_privacy" not in python_example

    # Exact one-line pool JSON block in curl example, and valid JSON payload.
    assert (
        '"pool": {"max_price": "85%", "finish_within": "4h", "on_deadline": "spot"}'
        in curl_example
    )
    assert "min_privacy" not in curl_example
    match = re.search(r"-d '(\{.*\})'", curl_example, re.DOTALL)
    assert match is not None
    curl_payload = json.loads(match.group(1))
    assert curl_payload["endpoint"] == "/v1/chat/completions"
    assert curl_payload["model"] == "professional"
    assert curl_payload["pool"] == {
        "max_price": "85%",
        "finish_within": "4h",
        "on_deadline": "spot",
    }
    assert len(curl_payload["requests"]) == 1
    assert curl_payload["requests"][0]["body"]["max_tokens"] == 512
    assert any("pool" in block for block in code_blocks)

    # Reference table of request fields, including pool.min_privacy after pool.on_deadline.
    tables = main.find_all("table", attrs={"data-reference-table": True})
    assert len(tables) == 2
    fields_tbody = tables[0].find("tbody")
    assert fields_tbody is not None
    field_rows = fields_tbody.find_all("tr")
    field_names = [_collapsed_text(tr.find_all("td")[0]) for tr in field_rows]
    assert field_names == [
        "model",
        "pool.max_price",
        "pool.finish_within",
        "pool.on_deadline",
        "pool.min_privacy",
    ]
    on_deadline_text = _collapsed_text(field_rows[3].find_all("td")[1])
    assert 'with confidential providers only unless min_privacy is "open"' in on_deadline_text
    min_privacy_text = _collapsed_text(field_rows[4].find_all("td")[1])
    for phrase in (
        '"confidential"',
        '"open"',
        "the default",
        "run only on confidential-compute routes that TrustedRouter has verified, "
        "in the auction and after a missed deadline",
        "a second auction for the same grade, with its own price each minute",
        "any provider that already serves a model of the grade for TrustedRouter credits",
        "any provider of the alias",
        "no confidentiality promise",
        'Thinking and reasoning settings are refused on "open" batches.',
        "HTTP 400",
    ):
        assert phrase in min_privacy_text, phrase
    assert "whatever this field says" not in min_privacy_text
    finish_within_text = _collapsed_text(field_rows[2].find_all("td")[1])
    assert '"instant"' in finish_within_text
    assert "Pool Instant" in finish_within_text

    # Key phrases across D4 c, d, e, f, g in collapsed text.
    main_text = _collapsed_text(main)
    for phrase in (
        'In the auction every request runs on a confidential-compute route unless you choose "open"',
        # Pool Instant: at once, in a match of its own, at the buyer's own max price.
        "It is matched at once against the providers that have free capacity right now, cheapest "
        "first, in a match of its own.",
        "A match also takes up other Instant batches open in the grade as it starts, up to 256 "
        "of them, and matches the batches it takes up one after another, the highest max price "
        "first and, at the same max price, the one placed first.",
        "No order waiting for the minute's auction takes part.",
        "You pay your own max price.",
        "A buyer who waits with the others pays the round's one price, which is usually lower.",
        "Your max price must clear the Instant floor.",
        "is matched only if your max_price is at least 10% above the cheapest offer, and at least "
        "10% above the highest max price among the other buyers' orders waiting in the grade for "
        "the minute's auction, as the match reads them.",
        "Other Instant batches are not counted.",
        "It reads the waiting orders once, as your batch is matched: an order funded after that "
        "read is not counted, and neither is one past its deadline by then, even if a minute "
        "auction already under way can still match it.",
        "Below the floor nothing is matched, and everything in the batch not yet matched runs at "
        "once at the ordinary price.",
        "What is not matched runs at once at the ordinary price, so an Instant batch must use "
        '"on_deadline": "spot" (the default) and cannot use "cancel".',
        'A batch with "finish_within": "instant" must use "spot" and cannot use "cancel".',
        "(for Pool Instant, at your max price)",
        "If the instant match cannot run at that moment, the batch is handled as an ordinary 60 "
        "second order, which the match of the next Instant batch in the grade can still take up.",
        # The list of a buyer's orders is on the account API host, not the inference host.
        "GET https://trustedrouter.com/v1/pool/orders",
        "open orders by default, newest first, or every order with ?status=all",
        "An Instant order is almost never open, because it ends in the call that places it.",
        'defaults to "spot"',
        "trustedrouter/professional",
        "with confidential providers only unless",
        "which can be above your bid",
        "not run and not charged",
        "above 100%",
        "60 seconds to 28 days",
        "4096",
        "50,000",
        "other API hosts may not run Pool yet",
        "402",
        "403",
        "503",
        "names the model that ran",
        "provider is named only where it has chosen to be",
        "At a max_price of 85% the rates are 85% of these.",
        "A bid is a percent of the grade's index, not a discount on one model's list price",
        "The index is updated once a day from real usage on TrustedRouter at ordinary (spot) prices.",
        "Pool trades are left out, so Pool prices never move the index.",
    ):
        assert phrase in main_text, phrase
    assert (
        "Send Pool batches to the default API host shown in the example "
        "(https://api.trustedrouter.com); other API hosts may not run Pool yet."
        in " ".join(main.get_text().split())
    )

    # Links to /index and /docs/batch inside main.
    hrefs = {a.get("href") for a in main.find_all("a")}
    assert "/index" in hrefs
    assert "/docs/batch" in hrefs

    # Forbidden and removed wording across visible page text.
    # Strip <script> and <style> before extracting visible text across the whole page.
    visible_soup = BeautifulSoup(resp.text, "html.parser")
    for non_visible in visible_soup.find_all(["script", "style"]):
        non_visible.decompose()
    visible_text = _collapsed_text(visible_soup)
    assert re.search(r"\b(?:sell\w*|sold\w*|resell\w*)\b", visible_text, re.IGNORECASE) is None
    assert re.search(r"\b(?:lowest|best)\b", main_text, re.IGNORECASE) is None
    assert "non-confidential" not in visible_text.lower()
    assert "Every Pool request runs" not in visible_text
    assert "regional hosts" not in visible_text.lower()


@pytest.mark.parametrize(
    ("amount", "expected"),
    [
        (Decimal(35_945_945) / Decimal(100_000_000), "$0.3595"),
        (Decimal(35_945_945) / Decimal(25_000_000), "$1.438"),
        (Decimal(35_945_945) / Decimal(1_000_000_000), "$0.03595"),
        (Decimal("0.10"), "$0.10"),
        (Decimal("12.5"), "$12.50"),
        (Decimal("0.008648648"), "$0.008649"),
        (Decimal("1234.56"), "$1,234.56"),
        (Decimal("1500"), "$1,500.00"),
        (Decimal("0.000012345"), "$0.00001235"),
        (Decimal("0.99996"), "$1.00"),
    ],
)
def test_format_pool_dollars(amount: Decimal, expected: str) -> None:
    rendered = format_pool_dollars(amount)
    assert rendered == expected
    assert "e" not in rendered.lower()


def test_pool_rate_card_worked_example_and_row_order() -> None:
    rows = pool_rate_card_rows({"B": {"value": 133}})
    assert [row["grade"] for row in rows] == ["advanced", "professional", "efficient"]

    adv, pro, eff = rows
    assert adv["published"] is False
    assert adv["input"] == "not published"
    assert eff["published"] is False
    assert eff["input"] == "not published"

    assert pro["published"] is True
    assert pro["index_level"] == 133_000_000
    assert pro["price_at_100"] == 35_945_945
    assert pro["index"] == "$133"
    assert pro["input"] == "$0.3595"
    assert pro["output"] == "$1.438"
    assert pro["cached_input"] == "$0.03595"


@pytest.mark.parametrize(
    "bad_quotes",
    [
        {"A": {"value": 963}, "C": {"value": 32}},
        {"A": {"value": 963}, "B": {}, "C": {"value": 32}},
        {"A": {"value": 963}, "B": {"value": None}, "C": {"value": 32}},
        {"A": {"value": 963}, "B": {"value": True}, "C": {"value": 32}},
        {"A": {"value": 963}, "B": {"value": False}, "C": {"value": 32}},
        {"A": {"value": 963}, "B": {"value": "133"}, "C": {"value": 32}},
        {"A": {"value": 963}, "B": {"value": 0}, "C": {"value": 32}},
        {"A": {"value": 963}, "B": {"value": -10}, "C": {"value": 32}},
        {"A": {"value": 963}, "B": {"value": float("nan")}, "C": {"value": 32}},
        {"A": {"value": 963}, "B": {"value": float("inf")}, "C": {"value": 32}},
        {"A": {"value": 963}, "B": {"value": float("-inf")}, "C": {"value": 32}},
        {"A": {"value": 963}, "B": 133, "C": {"value": 32}},
        {"A": {"value": 963}, "B": {"value": 10**12}, "C": {"value": 32}},
        {"A": {"value": 963}, "B": {"value": 1e-12}, "C": {"value": 32}},
    ],
)
def test_pool_rate_card_malformed_quotes_degrade_safely(
    monkeypatch: pytest.MonkeyPatch,
    pool_client: TestClient,
    bad_quotes: dict[str, object],
) -> None:
    rows = pool_rate_card_rows(bad_quotes)
    adv, pro, eff = rows
    assert adv["published"] is True
    assert eff["published"] is True
    assert pro["published"] is False
    assert pro["index"] == "not published"
    assert pro["input"] == "not published"
    assert pro["output"] == "not published"
    assert pro["cached_input"] == "not published"

    monkeypatch.setattr(token_index, "QUOTES", bad_quotes)
    resp = pool_client.get("/docs/pool")
    assert resp.status_code == 200

    soup = BeautifulSoup(resp.text, "html.parser")
    tables = soup.find_all("table", attrs={"data-reference-table": True})
    assert len(tables) == 2
    rate_rows = tables[1].find("tbody").find_all("tr")  # type: ignore[union-attr]
    assert len(rate_rows) == 3
    assert str(adv["input"]) in _collapsed_text(rate_rows[0])
    assert "not published" in _collapsed_text(rate_rows[1])
    assert str(eff["input"]) in _collapsed_text(rate_rows[2])


def test_pool_docs_renders_real_index_data(pool_client: TestClient) -> None:
    expected_rows = pool_rate_card_rows(token_index.QUOTES)
    assert all(row["published"] is True for row in expected_rows)

    resp = pool_client.get("/docs/pool")
    assert resp.status_code == 200

    soup = BeautifulSoup(resp.text, "html.parser")
    main_text = _collapsed_text(soup.find("main"))
    assert f"Index as of {token_index.AS_OF}" in main_text

    tables = soup.find_all("table", attrs={"data-reference-table": True})
    assert len(tables) == 2
    tbody = tables[1].find("tbody")
    assert tbody is not None
    rendered_rows = tbody.find_all("tr")
    assert len(rendered_rows) == 3

    for tr, expected in zip(rendered_rows, expected_rows, strict=True):
        cells = [" ".join(td.get_text().split()) for td in tr.find_all("td")]
        assert cells == [
            f"{expected['label']} ({expected['grade']})",
            expected["index"],
            expected["input"],
            expected["output"],
            expected["cached_input"],
        ]


def test_pool_docs_service_surface_isolation() -> None:
    control_client = _client(service_surface="control", auction_docs_enabled=True)
    assert control_client.get("/docs/pool").status_code == 404
    assert control_client.get("/docs/pool/").status_code == 404

    public_client = _client(service_surface="public", auction_docs_enabled=True)
    assert public_client.get("/docs/pool").status_code == 200
    assert public_client.get("/docs/pool/").status_code == 200


def test_b4_pool_docs_matches_batch_docs_document_scripts_styles_and_handlers(
    pool_client: TestClient,
) -> None:
    pool_resp = pool_client.get("/docs/pool")
    batch_resp = pool_client.get("/docs/batch")
    assert pool_resp.status_code == 200
    assert batch_resp.status_code == 200

    pool_soup = BeautifulSoup(pool_resp.text, "html.parser")
    batch_soup = BeautifulSoup(batch_resp.text, "html.parser")

    def _stylesheets(soup: BeautifulSoup) -> list[tuple[tuple[str, str], ...]]:
        return [
            tuple(sorted((k.lower(), str(v)) for k, v in link.attrs.items()))
            for link in soup.find_all("link")
            if "stylesheet" in [str(r).lower() for r in (link.get("rel") or [])]
        ]

    def _scripts(soup: BeautifulSoup) -> list[tuple[tuple[tuple[str, str], ...], str]]:
        return [
            (
                tuple(
                    sorted(
                        (k.lower(), str(v))
                        for k, v in script.attrs.items()
                        if k.lower() != "nonce"
                    )
                ),
                script.string or "",
            )
            for script in soup.find_all("script")
        ]

    def _on_attrs(soup: BeautifulSoup) -> set[tuple[str, str, str]]:
        return {
            (el.name, attr.lower(), str(val))
            for el in soup.find_all(True)
            for attr, val in el.attrs.items()
            if attr.lower().startswith("on")
        }

    pool_sheets = _stylesheets(pool_soup)
    batch_sheets = _stylesheets(batch_soup)
    assert pool_sheets
    assert pool_sheets == batch_sheets

    pool_scripts = _scripts(pool_soup)
    batch_scripts = _scripts(batch_soup)
    assert pool_scripts
    assert [meta for meta, _ in pool_scripts] == [meta for meta, _ in batch_scripts]
    for (meta, body), (_sib_meta, sib_body) in zip(pool_scripts, batch_scripts, strict=True):
        meta_dict = dict(meta)
        if meta_dict.get("type") == "application/ld+json":
            # Structured JSON-LD metadata (not executable JS) varies per page URL/title.
            parsed = json.loads(body)
            assert parsed.get("@context") == "https://schema.org"
        elif body.strip():
            assert body == sib_body

    assert pool_soup.find_all("style") == batch_soup.find_all("style") == []
    pool_on = _on_attrs(pool_soup)
    batch_on = _on_attrs(batch_soup)
    assert pool_on <= batch_on
    assert pool_on == set()


def test_pool_docs_lists_unsupported_request_fields_refusal(
    pool_client: TestClient,
) -> None:
    resp = pool_client.get("/docs/pool")
    assert resp.status_code == 200

    soup = BeautifulSoup(resp.text, "html.parser")
    money_heading = soup.find("h2", string="Money, holds, and status codes")
    assert money_heading is not None
    panel = money_heading.find_parent("div", class_="panel")
    assert panel is not None
    items = panel.select("ul.check-list li")
    texts = [" ".join(li.get_text().split()) for li in items]

    expected = (
        "A request in the batch carries safety_identifier, route, allow_fallbacks, "
        "or store or background set to anything but false: Pool cannot run those, "
        "so the batch is refused."
    )
    assert expected in texts
    matching_li = items[texts.index(expected)]
    assert [code.get_text(strip=True) for code in matching_li.find_all("code")] == [
        "safety_identifier",
        "route",
        "allow_fallbacks",
        "store",
        "background",
    ]
    assert re.search(r"\b(?:HTTP\s*)?[45]\d\d\b", expected) is None


def test_pool_docs_states_pre_provider_gateway_refusal_not_charged(
    pool_client: TestClient,
) -> None:
    resp = pool_client.get("/docs/pool")
    assert resp.status_code == 200

    soup = BeautifulSoup(resp.text, "html.parser")
    results_heading = soup.find("h2", string="Results and batch lifecycle")
    assert results_heading is not None
    panel = results_heading.find_parent("div", class_="panel")
    assert panel is not None

    expected = (
        "A request the gateway refuses before any provider is called "
        "(HTTP 400, 413, 415, 422 or 501) gets that error as its result and is not charged."
    )
    assert expected in _collapsed_text(panel)


def test_pool_providers_page_metadata_links_and_sitemap(pool_client: TestClient) -> None:
    for path in ("/docs/pool/providers", "/docs/pool/providers/"):
        assert pool_client.get(path).status_code == 200
        assert pool_client.head(path).status_code == 200

    soup = BeautifulSoup(pool_client.get("/docs/pool/providers").text, "html.parser")
    canonical = soup.find("link", rel="canonical")
    assert canonical is not None
    assert canonical.get("href") == "https://trustedrouter.com/docs/pool/providers"
    title_tag = soup.find("title")
    assert title_tag is not None
    assert title_tag.get_text() == "Pool for Providers: Sell Your Capacity | TrustedRouter"
    assert len(title_tag.get_text()) <= 60
    desc_tag = soup.find("meta", attrs={"name": "description"})
    assert desc_tag is not None
    desc = str(desc_tag.get("content") or "")
    assert SEO_DESCRIPTION_MIN_LENGTH <= len(desc) <= SEO_DESCRIPTION_MAX_LENGTH
    assert len(soup.find_all("h1")) == 1

    main = soup.find("main")
    assert main is not None
    links = {str(a.get("href")) for a in main.find_all("a")}
    assert {
        "/docs/pool", "/providers/marketplace", "/support?category=provider#support-inquiry", "/provider", "/index"
    } <= links
    for link in ("/docs/pool", "/providers/marketplace", "/support", "/index"):
        assert pool_client.get(link).status_code == 200, link

    buyers = BeautifulSoup(pool_client.get("/docs/pool").text, "html.parser").find("main")
    assert buyers is not None
    assert buyers.find("a", href="/docs/pool/providers") is not None
    assert (
        "<loc>https://trustedrouter.com/docs/pool/providers</loc>"
        in pool_client.get("/sitemap-core.xml").text
    )


@pytest.mark.parametrize(
    ("fee_bps", "fee", "share"), [(550, "5.5%", "94.5%"), (1000, "10%", "90%"), (25, "0.25%", "99.75%")]
)
def test_pool_providers_page_states_the_fee_and_the_rate_card(
    fee_bps: int, fee: str, share: str
) -> None:
    client = _client(auction_docs_enabled=True, auction_fee_bps=fee_bps)
    soup = BeautifulSoup(client.get("/docs/pool/providers").text, "html.parser")
    main = soup.find("main")
    assert main is not None
    text = _collapsed_text(main)
    assert f"You keep {share} of what the buyer pays." in text
    assert f"Pool's fee of {fee} comes out of your side." in text
    assert "the work can go to you. The cheapest offers are filled first." in text
    # Two auctions per grade, each with its own price, and what an Instant order pays.
    assert (
        "Each grade has two auctions, confidential and open. When a minute's auction matches "
        "work, it has one price, and every provider that gets work in it is paid that price."
    ) in text
    assert "Pool has two auctions for each grade." in text
    assert (
        "The confidential one takes only models on a confidential-compute route that "
        "TrustedRouter has verified, and serves the buyers who did not choose \"open\", which is "
        "the default."
    ) in text
    assert (
        "The open one takes any model of the grade that you already serve for TrustedRouter "
        'credits, and serves the buyers who chose "open".'
    ) in text
    assert "Pool runs only on confidential-compute routes" not in text
    assert (
        "A Pool Instant order is matched at once against the offers that have free capacity, "
        "cheapest first, and pays its own max price for the work you take, which is at or "
        "above the price you set. That price is at least 10% above the cheapest offer, and at "
        "least 10% above the highest max price among the other buyers' orders waiting for the "
        "same minute auction, as the match reads them (other Instant orders are not counted, an "
        "order funded after that read is not counted, and neither is one past its deadline by "
        "then, even if a minute auction already under way can still match it). In the rare case "
        "that a minute auction fills an Instant order first, you are paid that auction's price."
    ) in text
    assert (
        "The index is updated once a day from real usage on TrustedRouter at ordinary (spot) "
        "prices. Pool trades are left out, so Pool prices never move the index."
    ) in text

    table = main.find("table", attrs={"data-reference-table": True})
    assert table is not None
    rows = [
        [" ".join(td.get_text().split()) for td in tr.find_all("td")]
        for tr in table.find("tbody").find_all("tr")  # type: ignore[union-attr]
    ]
    assert rows == [
        [row["label"], row["input"], row["output"], row["cached_input"]]
        if row["published"]
        else [row["label"], "not published"]
        for row in pool_rate_card_rows(token_index.QUOTES)
    ]


def test_pool_providers_page_explains_the_request_headers(pool_client: TestClient) -> None:
    """The gateway sends these two headers; the page's worked example follows the real weights."""
    from trusted_router.routes.provider_pool import _CSV_HEADER
    from trusted_router.token_auction import pricing

    soup = BeautifulSoup(pool_client.get("/docs/pool/providers").text, "html.parser")
    heading = soup.find("h2", string="Tell Pool requests from your other requests")
    assert heading is not None
    panel = heading.find_parent("div", class_="panel")
    example = panel.find("pre").get_text()
    sent = re.search(r"^X-TrustedRouter-Pool-Price: (\d+); unit=(\S+)$", example, re.MULTILINE)
    assert sent is not None
    assert re.search(r"^X-TrustedRouter-Pool-Grant: grant-", example, re.MULTILINE)

    # The two values are columns of the statement's CSV file, the price's unit included. The
    # gateway spells the unit with hyphens, the column with underscores.
    (price_column,) = [name for name in _CSV_HEADER if name.startswith("price_")]
    assert sent.group(2) == price_column.removeprefix("price_").replace("_", "-")
    assert "grant_id" in _CSV_HEADER

    price = int(sent.group(1))
    dollars_per_million = {
        weight: Decimal(price * weight) / Decimal(10**9)
        for weight in (pricing.CACHED_WEIGHT, pricing.INPUT_WEIGHT, pricing.OUTPUT_WEIGHT)
    }
    text = _collapsed_text(panel)
    assert "The grant is the grant_id in your Pool statement's CSV file." in text
    assert (
        f"The price above is ${dollars_per_million[pricing.CACHED_WEIGHT].normalize()} cached input, "
        f"${dollars_per_million[pricing.INPUT_WEIGHT].normalize()} input and "
        f"${dollars_per_million[pricing.OUTPUT_WEIGHT].normalize()} output."
    ) in text
    assert pricing.CACHED_WEIGHT == 1
    assert (
        "To read the price as dollars per 1M tokens, "
        f"divide it by 1,000,000,000 for cached input, then multiply by {pricing.INPUT_WEIGHT} "
        f"for input or by {pricing.OUTPUT_WEIGHT} for output"
    ) in text
    assert (
        "The price is what the buyer pays, before Pool's fee. It is the same number as the price "
        "column of that CSV file."
    ) in text

    # Native adapters send neither header, and no ordinary request carries one.
    assert (
        "On an OpenAI-compatible endpoint, every Pool request carries these two headers. "
        "Your other TrustedRouter requests carry neither."
    ) in text
    assert "On an OpenAI-compatible endpoint, two headers mark them as Pool work." in _collapsed_text(soup)


def test_pool_providers_page_service_surface_isolation() -> None:
    control_client = _client(service_surface="control", auction_docs_enabled=True)
    assert control_client.get("/docs/pool/providers").status_code == 404
    public_client = _client(service_surface="public", auction_docs_enabled=True)
    assert public_client.get("/docs/pool/providers").status_code == 200
