from __future__ import annotations

import ast
import copy
import json
import re
from collections.abc import Iterator
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from tests.test_batch_docs import _answered, _run_example, _words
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

    # The batch page links to the section on encrypted orders with either switch.
    batch = _main(auction_client, "/docs/batch")
    assert batch.find("a", href="/docs/pool#sealed-pool") is not None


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

    # The section on encrypted orders has many of the same words, and a test of its own. What is
    # looked for from here on has to stand in the rest of the page.
    whole_text = _collapsed_text(main)
    encrypted = main.find(id="sealed-pool")
    assert encrypted is not None
    encrypted_text = _collapsed_text(encrypted.extract())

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
    model_text = _collapsed_text(field_rows[0].find_all("td")[1])
    assert "either as professional or as trustedrouter/professional" in model_text
    on_deadline_text = _collapsed_text(field_rows[3].find_all("td")[1])
    for phrase in (
        'defaults to "spot"',
        "trustedrouter/professional",
        'with confidential providers only unless min_privacy is "open"',
        "which can be above your bid",
        'With "cancel" the open requests are not run and not charged.',
        'A batch with "finish_within": "instant" must use "spot" and cannot use "cancel".',
    ):
        assert phrase in on_deadline_text, phrase
    # An encrypted order has the same rule, in its own place.
    assert "A request that was not matched is not run and not charged." in encrypted_text
    assert "No provider, models, web search, orchestration tools, or n above 1." in [
        _words(entry) for entry in _panel(main, "What a Pool batch may contain").select("li")
    ]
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
        "If the instant match cannot run at that moment, the batch is handled as an ordinary 60 "
        "second order, which the match of the next Instant batch in the grade can still take up.",
        # The list of a buyer's orders is on the account API host, not the inference host.
        "GET https://trustedrouter.com/v1/pool/orders",
        "open orders by default, newest first, or every order with ?status=all",
        "An Instant order is almost never open, because it ends in the call that places it.",
        "above 100%",
        "60 seconds to 28 days",
        "4096",
        "50,000",
        "other API hosts may not run Pool yet",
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
    assert re.search(r"\b(?:lowest|best)\b", whole_text, re.IGNORECASE) is None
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


def _main(client: TestClient, path: str) -> Any:
    response = client.get(path)
    assert response.status_code == 200, path
    main = BeautifulSoup(response.text, "html.parser").find("main")
    assert main is not None
    return main


# The section on encrypted orders as a reader sees it, whole: what is claimed, what is
# taken, and what happens to the money. A clause that is right for one kind of order can be
# wrong for the other, so a change here is a change of the promise.
ENCRYPTED_ORDERS = [
    "Encrypted Pool orders",
    "An encrypted Pool order is a sealed batch with a pool block. It is end-to-end encrypted. The "
    "Python SDK encrypts each request on your machine to a key that only attested gateway releases "
    "hold. A confidential provider runs it, and the answers come back encrypted to you and signed. "
    "The JavaScript (0.13.0 or later), Go (0.9.0 or later), Java (0.5.0 or later), Rust (0.6.0 or "
    "later), and Swift (0.10.0 or later, on Apple platforms) SDKs take encrypted Pool orders as "
    "well.",
    "Nobody can read a sealed batch without first publishing a release of the gateway that does it, "
    "and every release is published and can be checked. The orders in the examples above are not "
    "sealed.",
    "What the pool block takes for now. max_price is as for every order. finish_within is from 60 "
    'seconds to three days, and not "instant". on_deadline has to be written, as "cancel". '
    'min_privacy is "confidential", or left out. Everything else is refused with HTTP 400. What '
    "is allowed only in other orders gets the code sealed_pool_unavailable.",
    "At the deadline nothing runs at the ordinary price. A request that was not matched is not run "
    "and not charged. Its answer is a signed error, batch_item_not_run. The results come at the "
    "end, all together. To try again, encrypt only the requests that you still need, as a new "
    "batch. What was charged already can be charged again.",
    "The create does not check your credit or your key's spend limits. If the gateway records a "
    "refusal for too little credit, the batch ends as failed, with the error "
    "pool_insufficient_balance for every request. It ends the same way if the gateway records that "
    "the hold is above what is left of the key's daily, weekly, or monthly limit, with "
    "key_window_limit_exceeded, or of its total limit, with key_limit_exceeded, or that Pool "
    "cannot hold orders against the key's limits right now, with pool_key_capped. The daily, "
    "weekly, and monthly limits are checked first, so you get their code even if the hold is above "
    "the total limit as well. If the gateway first records that the time to place the order is "
    "over (one hour from the create, or finish_within if that is shorter), the batch ends as "
    "expired, with batch_item_not_run for every request. None of this costs anything. To try "
    "again, encrypt the requests again as a new batch.",
    "The wait starts when the order is placed. finish_within counts from then, which can be up to an "
    "hour after the create.",
    "Give a large order time. It can be matched in several rounds, and its requests run a few at a "
    "time. An error from a provider can also stop new Pool work there for 15 minutes. Choose a "
    "finish_within that leaves room for this.",
    "Money works as for every Pool order. The hold, the price of the round, and the release when "
    "the order is final are described below.",
    "Who sees what. Only confidential providers run the requests. The exchange, which matches the "
    "orders, never sees them. Besides what stays visible for every sealed batch, it sees the grade, "
    "your max_price and finish_within, and for each request the length of its body in bytes and its "
    "output cap.",
    "Privatemode gets no encrypted request for now, although it is a confidential provider. If no "
    "other provider offers capacity in the time you give, nothing is run and nothing is charged.",
    "Disabling your API key does not cancel an order that was placed. That is so for every Pool "
    "order. Reading the results can then fail.",
    "Finished results can be read for 25 days from the end time in the signed summary. That time can "
    "lie before you could first read the results, so save them early. Those of other sealed batches "
    "can be read for 28 days.",
    "What an order was charged can be given back, as credit, if you ask within a year after you "
    "created the batch. There are two cases:",
    "You can read the results, but a request that was charged has an error as its answer. Send the "
    "batch id and the index of every request whose answer is an error, counting from zero. The "
    "amount is agreed with you, because Pool does not charge each request by itself.",
    "You could not read the results in the time for reading, because the sealing key was lost, an "
    "answer is gone for good, or the results came only when that time was over. The batch id is "
    "enough, and all that the order was charged is given back. One read that broke off does not "
    "show that an answer is gone.",
    "The workspace's owner asks support, signed in, under Billing and credits. You can ask before the "
    "order is final; the credit comes once it is. You can ask more than once for the same batch. "
    "Never send the job file, a key, or any content.",
]


def test_pool_docs_say_what_an_encrypted_order_is_and_promises(pool_client: TestClient) -> None:
    main = _main(pool_client, "/docs/pool")
    section = main.find(id="sealed-pool")
    assert section is not None
    assert [_words(part) for part in section.select("h2, p, li")] == ENCRYPTED_ORDERS

    links = [(_words(link), str(link["href"])) for link in section.find_all("a")]
    assert links == [
        ("sealed batch", "/docs/batch#sealed-batches"),
        ("Python SDK", "https://github.com/Lore-Hex/trusted-router-py"),
        ("JavaScript", "https://github.com/Lore-Hex/trusted-router-js#sealed-pool-orders"),
        ("Go", "https://github.com/Lore-Hex/trusted-router-go#sealed-pool-orders"),
        ("Java", "https://github.com/Lore-Hex/trusted-router-java#sealed-pool-orders"),
        ("Rust", "https://github.com/Lore-Hex/trusted-router-rust#sealed-pool-orders"),
        ("Swift", "https://github.com/Lore-Hex/trusted-router-swift#sealed-pool-orders"),
        ("can be checked", "https://trust.trustedrouter.com"),
        ("below", "#pool-money"),
        ("what stays visible for every sealed batch", "/docs/batch#sealed-batches"),
        ("support", "/support"),
    ]
    assert _main(pool_client, "/docs/batch").find(id="sealed-batches") is not None
    assert pool_client.get("/support").status_code == 200
    assert _words(main.find(id="pool-money").find("h2")) == "Money, holds, and status codes"


def test_pool_docs_claim_what_the_batch_page_claims(pool_client: TestClient) -> None:
    claims = []
    for path in ("/docs/pool", "/docs/batch"):
        main = _main(pool_client, path)
        # It stands once on each page, with the sentence that every release can be checked.
        [paragraph] = [p for p in main.find_all("p") if "Nobody can read" in _words(p)]
        assert _words(main).count("Nobody can read") == 1
        claim, checkable, _ = _words(paragraph).partition("and every release is published and can be checked.")
        assert claim.startswith("Nobody can read a sealed batch without first publishing") and checkable
        checked = paragraph.find("a")
        claims.append((claim, _words(checked), checked["href"]))
    assert claims[0] == claims[1]


@pytest.mark.parametrize(
    ("status", "answer"),
    [
        ("completed", {"response": _answered("Three risks.")["response"], "error": None}),
        (
            "expired",
            {"response": None, "error": {"code": "batch_item_not_run", "message": "It did not run."}},
        ),
        (
            "failed",
            {
                "response": None,
                "error": {"code": "pool_insufficient_balance", "message": "Too little credit."},
            },
        ),
    ],
)
def test_pool_docs_encrypted_example_creates_waits_and_reads(
    status: str,
    answer: dict[str, Any],
    pool_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    did: list[object] = []
    # What is printed has to come from the result, so its id is not the request's here.
    printed = f"the-result-s-own-id {answer['response']} {answer['error']}\n"

    class Job:
        def wait(self, *, timeout: float) -> SimpleNamespace:
            did.append(("wait", timeout))
            return SimpleNamespace(status=status, ended=True, summary=SimpleNamespace(count=1))

        def results(self) -> Iterator[SimpleNamespace]:
            did.append("results")
            yield SimpleNamespace(custom_id="the-result-s-own-id", **copy.deepcopy(answer))

    class Batches:
        def create(
            self, *, endpoint: str, model: str, pool: Any, requests: Any, job_file: str
        ) -> Job:
            assert (endpoint, model) == ("/v1/chat/completions", "professional")
            assert pool == {"max_price": "85%", "finish_within": "4h", "on_deadline": "cancel"}
            assert requests == [
                {
                    "custom_id": "summary-001",
                    "body": {
                        "messages": [
                            {
                                "role": "user",
                                "content": "Summarize the main risks in this contract in three "
                                "bullets.",
                            }
                        ],
                        "max_tokens": 512,
                    },
                }
            ]
            did.append(("create", job_file))
            return Job()

    class Client:
        def __init__(self, *, api_key: str) -> None:
            assert api_key == "sk-tr-reader"
            self.batches = Batches()

        def __enter__(self) -> Client:
            did.append("enter")
            return self

        def __exit__(self, *_: object) -> None:
            did.append("exit")

    main = _main(pool_client, "/docs/pool")
    _run_example(
        main,
        "Encrypt, wait, and read",
        monkeypatch,
        trustedrouter=SimpleNamespace(TrustedRouter=Client),
    )
    # The order can wait for its four hours, and what was matched by then can take up to 25 more.
    assert did == [
        "enter",
        ("create", "pool-summary.sealed.json"),
        ("wait", 30 * 3600),
        "results",
        "exit",
    ]
    assert capsys.readouterr().out == printed

    example = main.find(id="sealed-pool").find("pre").get_text()
    # The example asks for one version of the package or a later one, which is named only there.
    install, _, _ = example.partition("\n")
    version = re.fullmatch(r'# pip install "trustedrouter\[sealed\]>=([\w.]+)"', install)
    assert version is not None
    assert _words(main).count(version.group(1)) == 1
    assert "# The job file opens the answers. Keep it safe." in example
    assert (
        "    # What was matched in time can still run after the deadline.\n    job.wait("
    ) in example


def _panel(main: Any, heading: str) -> Any:
    [panel] = [panel for panel in main.select(".panel") if _words(panel.find("h2")) == heading]
    return panel


def test_pool_docs_promise_no_run_and_say_which_price_is_charged(pool_client: TestClient) -> None:
    """A price at the limit does not mean that there is capacity, and the limit is not the price."""
    page = BeautifulSoup(pool_client.get("/docs/pool").text, "html.parser")
    description = page.find("meta", attrs={"name": "description"})
    assert description is not None
    assert description["content"] == (
        "Send a batch with a capability grade, highest price and deadline. Pool can run it when the "
        "minute auction meets your limit, or at once with Pool Instant."
    )

    main = _main(pool_client, "/docs/pool")
    overview = main.find("h2", string="What Pool is").find_parent("section")
    assert [_words(p) for p in overview.find_all("p")][1:4] == [
        "When a minute's auction matches work, it sets one price per grade, separately for "
        "confidential and open capacity. Your requests can run when that price is at or below your "
        "limit, as far as capacity goes; you pay the round's price, never more than your limit. In "
        "the auction every request runs on a confidential-compute route unless you choose "
        '"open", and each successful result names the model that ran.',
        "If no round reaches your price before your deadline, your requests run at the ordinary "
        'price, or not at all if you choose "cancel".',
        "Cannot wait a minute? Pool Instant tries to match your batch at once, at your own max "
        "price.",
    ]
    instant = _panel(main, "Pool Instant").find_all("li")
    assert _words(instant[0]) == (
        "You pay your own max price for every request that the instant match takes; one that a "
        "minute auction fills first is charged at that round's price, which is never more. A buyer "
        "who waits with the others pays the round's one price, which is usually lower. Instant costs "
        "more because it does not wait."
    )
    assert _words(instant[-1]) == (
        "Everything else is the same. The hold, the batch id, polling, results, and min_privacy work "
        "as for other unsealed Pool batches."
    )
    assert _words(_panel(main, "See your orders").find("p")) == (
        "A Pool batch places at most one order; an encrypted batch can end without one. The "
        "console's Pool orders page lists those that the exchange has recorded, with an Open choice "
        "for the ones still waiting."
    )
    rates = _panel(main, "Rate card").find_all("table")[-1].find_next("p")
    assert _words(rates) == (
        "With a max_price of 85%, 85% of these rates is the most you pay for a matched request. In "
        "the minute auction you pay each round's price, which can be lower; in an instant match, "
        "your max_price."
    )
    assert _words(_panel(main, "Results and batch lifecycle").find("p")) == (
        "Each successful result names the model that ran, and the provider is named only where it "
        "has chosen to be."
    )


def test_pool_docs_say_which_rules_are_not_for_an_encrypted_order(pool_client: TestClient) -> None:
    main = _main(pool_client, "/docs/pool")
    [pointer] = [p for p in main.find_all("p") if _words(p).startswith("Want your batch")]
    assert _words(pointer) == "Want your batch end-to-end encrypted? See Encrypted Pool orders."
    assert pointer.find("a", href="#sealed-pool") is not None
    assert _words(pointer.find_parent("section").find("h2")) == "What Pool is"

    # The table of the fields says what an ordinary order may ask for.
    fields = _panel(main, "Request fields")
    assert [_words(p) for p in fields.find_all("p")] == [
        "An encrypted order takes fewer values of finish_within, on_deadline, and min_privacy: see "
        "Encrypted Pool orders."
    ]
    assert fields.find("p").find("a", href="#sealed-pool") is not None

    # An encrypted order is held for, and can be refused, after its create was answered.
    money = main.find(id="pool-money")
    assert [_words(p) for p in money.find_all("p")] == [
        "The worst case at your limit (each request's input is counted by the bytes of its body, its "
        "output by its cap) is held from your credits: for an unsealed batch when it is accepted, "
        "for an encrypted one when its order is placed. You are charged for the tokens that ran, at "
        "the price of the round that ran them (for Pool Instant, at your max price, unless a minute "
        "auction filled the request first); what is left of the hold is released when the order is "
        "final.",
        "If the API key has spend limits (total, daily, weekly or monthly), the hold counts against "
        "them as well, in the day, week and month current when it is made. The key's usage shows "
        "the whole hold until shortly after the order is final; then what is released comes off the "
        "key again, in those same periods only: once a new day has started, the released part does "
        "not make room in the new day's limit.",
        "An encrypted order is placed only after the batch was accepted, so Pool's refusals 402, "
        "403, 429, and 503, as listed below, do not come back from its create. A hold that the exchange "
        "makes after the batch has ended is released without a charge. If you do not know whether "
        "that create was accepted, call it once more with the original job file alone, in Python as "
        "create(job_file=...). Your SDK sends the saved encrypted requests again, which cannot make "
        "a second batch. If this create is refused, open the job, in Python with "
        "client.batches.open(job_file), and call its refresh(): the first one may still have been "
        "accepted. The job file stays with you.",
    ]
    assert money.find("a", href="#sealed-pool") is not None
    assert [_words(entry) for entry in money.select("li")][:6] == [
        "HTTP 402: your credits do not cover the hold, so the batch is refused.",
        "HTTP 403 key_limit_exceeded: the hold would take the API key past its total spend limit. The "
        "message says how much the order can cost and how much of the limit is left; nothing is "
        "charged.",
        "HTTP 429 key_window_limit_exceeded: the hold would take the key past its daily, weekly or "
        "monthly limit. Retry-After says when that period ends; nothing is charged.",
        "HTTP 403 pool_key_capped: Pool cannot hold orders against this key's spend limits right now, "
        "for example because the key's usage is split across several counters. The message says why. "
        "Use a key without limits, or try again later.",
        "Rarely, when the key's usage cannot be read at that moment, a batch its limits refuse is "
        "refused without the limit named. Nothing is charged.",
        "HTTP 503: Pool or its index is not available right now. Try again later, or send the batch "
        "without the pool block.",
    ]
    assert money.find("ul").find_previous("p") is money.find_all("p")[2]


def test_batch_docs_link_to_encrypted_orders_while_their_page_is_up(
    client: TestClient, pool_client: TestClient
) -> None:
    hidden, shown = _main(client, "/docs/batch"), _main(pool_client, "/docs/batch")
    assert client.get("/docs/pool").status_code == 404
    assert hidden.select('a[href*="/docs/pool"]') == []
    links = shown.select('a[href*="/docs/pool"]')
    assert [(_words(link), link["href"]) for link in links] == [
        ("encrypted Pool order", "/docs/pool#sealed-pool"),
        ("encrypted Pool order", "/docs/pool#sealed-pool"),
    ]
    assert _main(pool_client, "/docs/pool").find(id="sealed-pool") is not None
    assert _words(hidden) == _words(shown)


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
        "The confidential one is the default for buyers, and takes only models on a "
        "confidential-compute route that TrustedRouter has verified."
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
