from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from scripts import check_price_coverage
from scripts.pricing.parsers import kimi as kimi_parser
from scripts.pricing.providers import kimi
from trusted_router import catalog_ingest, routing


def _pricing_doc(*, include_k3: bool = True, include_ghost: bool = False) -> str:
    rows = [
        '["kimi-k2.6", "1M tokens", <>{"$"}0.16</>, <>{"$"}0.95</>, '
        '<>{"$"}4.00</>, "262,144 tokens"]',
        '["kimi-k2.7-code", "1M tokens", <>{"$"}0.19</>, <>{"$"}0.95</>, '
        '<>{"$"}4.00</>, "262,144 tokens"]',
        '["kimi-k2.7-code-highspeed", "1M tokens", <>{"$"}0.38</>, '
        '<>{"$"}1.90</>, <>{"$"}8.00</>, "262,144 tokens"]',
    ]
    if include_k3:
        rows.append(
            '["kimi-k3", "1M tokens", <>{"$"}3.00</>, <>{"$"}6.00</>, '
            '<>{"$"}0.30</>, <>{"$"}3.00</>, '
            '<>{"$"}15.00</>, "1,048,576 tokens"]'
        )
    if include_ghost:
        rows.append(
            '["kimi-ghost", "1M tokens", <>{"$"}0.01</>, <>{"$"}0.01</>, '
            '<>{"$"}0.01</>, "1,024 tokens"]'
        )
    return "\n".join(rows)


def _live_payload(*, include_k3: bool = True) -> dict[str, Any]:
    ids = ["kimi-k2.6", "kimi-k2.7-code", "kimi-k2.7-code-highspeed"]
    if include_k3:
        ids.append("kimi-k3")
    return {
        "data": [
            {
                "id": model_id,
                "context_length": 1_048_576 if model_id == "kimi-k3" else 262_144,
                "supports_image_in": True,
                "supports_video_in": model_id != "kimi-k3",
                "supports_reasoning": True,
            }
            for model_id in ids
        ]
    }


def _fake_docs(url: str, *, extra_headers: dict[str, str] | None = None) -> str:
    del extra_headers
    if url == kimi.DOC_INDEX_URL:
        return "\n".join(
            [
                f"- [K3]({kimi.DOC_INDEX_URL.removesuffix('llms.txt')}pricing/chat-k3.md)",
                "- [Ignore](https://attacker.example/pricing/chat-k4.md)",
            ]
        )
    return _pricing_doc(include_k3=True, include_ghost=True)


def test_pricing_subpages_only_accepts_moonshot_docs_origin() -> None:
    k3_url = "https://platform.kimi.ai/docs/pricing/chat-k3.md"
    urls = kimi._pricing_subpages(  # noqa: SLF001
        f"[K3]({k3_url}) [duplicate]({k3_url}) "
        "[bad](https://attacker.example/docs/pricing/chat-k4.md)"
    )

    assert urls[0] == k3_url
    assert urls.count(k3_url) == 1
    assert all("attacker.example" not in url for url in urls)
    assert "https://platform.kimi.ai/docs/pricing/chat-k27-code.md" in urls


def test_parser_accepts_future_kimi_family_without_code_change() -> None:
    parsed = kimi_parser.parse(_pricing_doc(include_k3=True))

    assert parsed["moonshotai/kimi-k3"] == {
        "prompt_micro_per_m": 3_000_000,
        "completion_micro_per_m": 15_000_000,
        "prompt_cached_micro_per_m": 300_000,
    }


def test_fetch_intersects_live_models_and_writes_manifest(
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    manifest_path = tmp_path / "kimi.json"
    seen_headers: list[dict[str, str] | None] = []

    def fake_fetch_json(
        url: str,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        assert url == kimi.MODELS_URL
        seen_headers.append(extra_headers)
        return _live_payload(include_k3=True)

    monkeypatch.setenv("KIMI_API_KEY", "test-kimi-key")
    monkeypatch.setattr(kimi, "fetch_html", _fake_docs)
    monkeypatch.setattr(kimi, "fetch_json", fake_fetch_json)
    monkeypatch.setattr(kimi, "MANIFEST_PATH", manifest_path)

    result = kimi.fetch()
    notes = kimi.write_provider_manifest(result)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    by_id = {row["id"]: row for row in manifest["models"]}

    assert seen_headers == [{"Authorization": "Bearer test-kimi-key"}]
    assert "moonshotai/kimi-k3" in result.prices
    assert "moonshotai/kimi-ghost" not in result.prices
    assert by_id["moonshotai/kimi-k3"]["upstream_id"] == "kimi-k3"
    assert by_id["moonshotai/kimi-k3"]["context_length"] == 1_048_576
    assert by_id["moonshotai/kimi-k3"]["input_token_price_per_m"] == 3_000_000
    assert by_id["moonshotai/kimi-k3"]["output_token_price_per_m"] == 15_000_000
    assert by_id["moonshotai/kimi-k3"]["cached_input_token_price_per_m"] == 300_000
    assert notes == ["kimi: refreshed provider_models/kimi.json (4 priced rows, appended 4)"]


def test_live_model_without_first_party_price_is_not_published(
    monkeypatch: Any,
) -> None:
    def docs_without_k3(url: str, *, extra_headers: dict[str, str] | None = None) -> str:
        del extra_headers
        if url == kimi.DOC_INDEX_URL:
            return ""
        return _pricing_doc(include_k3=False)

    monkeypatch.setenv("KIMI_API_KEY", "test-kimi-key")
    monkeypatch.setattr(kimi, "fetch_html", docs_without_k3)
    monkeypatch.setattr(
        kimi,
        "fetch_json",
        lambda _url, **_kwargs: _live_payload(include_k3=True),
    )

    with pytest.raises(RuntimeError, match="moonshotai/kimi-k3"):
        kimi.fetch()


def test_manifest_tombstones_models_after_two_fresh_absences(
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    manifest_path = tmp_path / "kimi.json"
    manifest_path.write_text(
        json.dumps(
            {
                "provider": "kimi",
                "models": [
                    {
                        "id": "moonshotai/kimi-retired",
                        "upstream_id": "kimi-retired",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("KIMI_API_KEY", "test-kimi-key")
    monkeypatch.setattr(kimi, "fetch_html", _fake_docs)
    monkeypatch.setattr(
        kimi,
        "fetch_json",
        lambda _url, **_kwargs: _live_payload(include_k3=True),
    )
    monkeypatch.setattr(kimi, "MANIFEST_PATH", manifest_path)

    result = kimi.fetch()
    kimi.write_provider_manifest(result)
    first_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    first_retired = next(
        row for row in first_manifest["models"] if row["id"] == "moonshotai/kimi-retired"
    )
    assert first_retired["missing_since"]
    assert first_retired.get("routable") is not False

    kimi.write_provider_manifest(result)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    retired = next(
        row for row in manifest["models"] if row["id"] == "moonshotai/kimi-retired"
    )

    assert retired["routable"] is False
    assert retired["routable_reason"] == "delisted-upstream"


def test_known_live_model_with_missing_price_does_not_become_delisted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    manifest_path = tmp_path / "kimi.json"
    previous = json.dumps({"models": [{
        "id": "moonshotai/kimi-k3", "input_token_price_per_m": 3_000_000,
        "output_token_price_per_m": 15_000_000,
    }]})
    manifest_path.write_text(previous)
    monkeypatch.setenv("KIMI_API_KEY", "test-kimi-key")
    monkeypatch.setattr(kimi, "MANIFEST_PATH", manifest_path)
    monkeypatch.setattr(kimi, "fetch_html", lambda *_args: _pricing_doc(include_k3=False))
    monkeypatch.setattr(kimi, "fetch_json", lambda *_args, **_kwargs: _live_payload())

    for _ in range(2):
        with pytest.raises(RuntimeError, match="moonshotai/kimi-k3"):
            kimi.fetch()
    assert manifest_path.read_text() == previous


def test_a_new_model_without_a_price_is_left_out_and_the_others_are_renewed(monkeypatch, tmp_path):
    # Held from 2026-12-25: Moonshot's list and OpenRouter's both named
    # kimi-k3.2-flash, whose price Moonshot gives only on request.
    from scripts.pricing import base

    path = tmp_path / "kimi.json"
    path.write_text(json.dumps({"models": [
        {"id": "moonshotai/kimi-k3", "upstream_id": "kimi-k3", "input_token_price_per_m": 1, "output_token_price_per_m": 1},
        # Known without a price and not on sale: no reason to refuse the rest.
        {"id": "moonshotai/kimi-k3.2-flash", "upstream_id": "kimi-k3.2-flash",
         "routable": False, "routable_reason": "awaiting-price"},
    ]}))
    live = _live_payload()
    live["data"] += [{"id": "kimi-k3.2-flash", "context_length": 1_048_576}, {"id": "moonshot-v1-auto"}]
    monkeypatch.setenv("KIMI_API_KEY", "test-kimi-key")
    monkeypatch.setattr(kimi, "MANIFEST_PATH", path)
    monkeypatch.setattr(kimi, "fetch_html", _fake_docs)
    monkeypatch.setattr(kimi, "fetch_json", lambda *_args, **_kwargs: live)
    before = {slug: set(ids) for slug, ids in base._RUNTIME_REQUIRED_MODELS.items()}
    try:
        base.configure_runtime_required_models({"kimi": {"moonshotai/kimi-k3.2-flash"}})
        result = kimi.fetch()
        kimi.write_provider_manifest(result)
    finally:
        base.configure_runtime_required_models(before)
    assert result.notes == ["left out, no published price: moonshotai/kimi-k3.2-flash"]
    assert set(result.prices) == {"moonshotai/kimi-" + name for name in ("k3", "k2.6", "k2.7-code", "k2.7-code-highspeed")}
    rows = {row["id"]: row for row in json.loads(path.read_text())["models"]}
    assert rows["moonshotai/kimi-k3"]["input_token_price_per_m"] == 3_000_000
    flash = rows["moonshotai/kimi-k3.2-flash"]
    assert flash["routable"] is False and "input_token_price_per_m" not in flash


def test_a_model_on_sale_whose_price_left_the_page_still_holds_the_provider(monkeypatch, tmp_path):
    path = tmp_path / "kimi.json"
    path.write_text(json.dumps({"models": [{"id": "moonshotai/kimi-k3.1-pro", "upstream_id": "kimi-k3.1-pro"}]}))
    live = _live_payload()
    live["data"].append({"id": "kimi-k3.1-pro", "context_length": 1_048_576})
    monkeypatch.setenv("KIMI_API_KEY", "test-kimi-key")
    monkeypatch.setattr(kimi, "MANIFEST_PATH", path)
    monkeypatch.setattr(kimi, "fetch_html", _fake_docs)
    monkeypatch.setattr(kimi, "fetch_json", lambda *_args, **_kwargs: live)
    with pytest.raises(RuntimeError, match="moonshotai/kimi-k3.1-pro"):
        kimi.fetch()


def test_writer_rejects_unpriced_live_rows_before_mutation(monkeypatch, tmp_path):
    manifest = tmp_path / "kimi.json"
    manifest.write_text('{"models": []}\n')
    monkeypatch.setenv("KIMI_API_KEY", "test-kimi-key")
    monkeypatch.setattr(kimi, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(kimi, "fetch_html", _fake_docs)
    monkeypatch.setattr(kimi, "fetch_json", lambda *_args, **_kwargs: _live_payload())
    result = kimi.fetch()
    del result.prices["moonshotai/kimi-k3"]
    with pytest.raises(RuntimeError, match="live discovery lacks prices"):
        kimi.write_provider_manifest(result)
    assert manifest.read_text() == '{"models": []}\n'


def test_parser_rejects_conflicting_prices_in_duplicate_docs():
    with pytest.raises(ValueError, match="Conflicting Kimi prices"):
        kimi_parser.parse(_pricing_doc() + _pricing_doc().replace('15.00</>', '16.00</>'))


def test_cache_write_columns_are_not_mistaken_for_input_or_output():
    parsed = kimi_parser.parse(
        '["kimi-k3", "1M tokens", <>{"$"}3.10</>, <>{"$"}6.20</>, '
        '<>{"$"}0.30</>, <>{"$"}3.00</>, <>{"$"}15.00</>, "1,048,576 tokens"]'
    )
    assert parsed["moonshotai/kimi-k3"] == {
        "prompt_micro_per_m": 3_000_000,
        "prompt_cached_micro_per_m": 300_000,
        "completion_micro_per_m": 15_000_000,
    }


@pytest.mark.parametrize("summary_first", [True, False])
def test_duplicate_summary_retains_richer_cached_price(summary_first):
    summary = (
        '["kimi-k3", "1M tokens", <>{"$"}3.00</>, <>{"$"}15.00</>, '
        '"1,048,576 tokens"]'
    )
    pages = [summary, _pricing_doc()] if summary_first else [_pricing_doc(), summary]
    assert kimi_parser.parse("\n".join(pages)) == kimi_parser.parse(_pricing_doc())


def test_parser_rejects_unknown_four_price_column_shape():
    with pytest.raises(ValueError, match="Unrecognized Kimi price column count"):
        kimi_parser.parse(
            '["kimi-k3", "1M tokens", <>{"$"}6.00</>, <>{"$"}0.30</>, '
            '<>{"$"}3.00</>, <>{"$"}15.00</>, "1,048,576 tokens"]'
        )


def test_manifest_rejects_prices_not_backed_by_discovery_before_writing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    manifest_path = tmp_path / "kimi.json"
    monkeypatch.setenv("KIMI_API_KEY", "test-kimi-key")
    monkeypatch.setattr(kimi, "MANIFEST_PATH", manifest_path)
    monkeypatch.setattr(kimi, "fetch_html", _fake_docs)
    monkeypatch.setattr(kimi, "fetch_json", lambda *_args, **_kwargs: _live_payload())
    result = kimi.fetch()
    monkeypatch.setattr(kimi, "_DISCOVERED_MANIFEST_ROWS", {})
    with pytest.raises(RuntimeError, match="discovery"):
        kimi.write_provider_manifest(result)
    assert not manifest_path.exists()


def test_missing_key_fails_closed_before_publishing_provider_routes(
    monkeypatch: Any,
) -> None:
    monkeypatch.delenv("KIMI_API_KEY", raising=False)
    monkeypatch.delenv("MOONSHOT_API_KEY", raising=False)
    monkeypatch.setattr(kimi, "fetch_html", _fake_docs)
    monkeypatch.setattr(
        kimi,
        "fetch_json",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("unexpected API call")),
    )

    with pytest.raises(RuntimeError, match="KIMI_API_KEY or MOONSHOT_API_KEY is required"):
        kimi.fetch()


def test_coverage_normalizes_kimi_native_ids() -> None:
    assert check_price_coverage._kimi_model_id("kimi-k3") == "moonshotai/kimi-k3"  # noqa: SLF001
    assert check_price_coverage._kimi_model_id(" KIMI-K2.7-CODE ") == (  # noqa: SLF001
        "moonshotai/kimi-k2.7-code"
    )
    assert check_price_coverage._kimi_model_id("unrelated-model") is None  # noqa: SLF001


KIMI_RENDERED_2026_11 = (
    Path(__file__).parent / "fixtures/pricing/kimi_chat_rendered_2026-11-07.html"
).read_text(encoding="utf-8")
# The .md export of the same page, 2026-11-07: both price tables render empty.
KIMI_EMPTY_MARKDOWN = (
    "## Model Pricing\n\n### K3 Series Models\n\n<table>\n  <thead>\n    <tr />\n  </thead>\n\n"
    "  <tbody />\n</table>\n"
)


def test_parser_reads_the_rendered_doc_tables() -> None:
    # Refresh run 42359425520 held Kimi on "validation failed: ['empty pricing
    # dict']": every family moved to docs/pricing/chat, whose .md export
    # renders the tables empty, and the per-family pages redirect to it.
    assert kimi_parser.parse(KIMI_EMPTY_MARKDOWN) == {}
    parsed = kimi_parser.parse(KIMI_RENDERED_2026_11)
    assert parsed["moonshotai/kimi-k3"] == {
        "prompt_micro_per_m": 3_000_000,
        "completion_micro_per_m": 15_000_000,
        "prompt_cached_micro_per_m": 300_000,  # not the $3.00 5m-write column
    }
    assert parsed["moonshotai/kimi-k2.6"]["prompt_cached_micro_per_m"] == 160_000
    assert parsed["moonshotai/kimi-k3.1-pro-highspeed"]["completion_micro_per_m"] == 20_000_000
    assert len(parsed) == 6


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("children:`Cached Input`", "children:`Cache hit`"),  # unknown column
        ("{title:`Output`,width:`15%`},", ""),  # rows wider than the columns
        ("`$15.00 / MTok`", "`$15.00 / 1K tokens`"),  # unit changed
        ("`$15.00 / MTok`", "`contact us`"),
        ("`$0.16 / MTok`]", "`$0.16 / MTok`,{}]"),  # a cell the row pattern cannot read
    ],
)
def test_parser_rejects_rendered_table_drift(old: str, new: str) -> None:
    assert old in KIMI_RENDERED_2026_11
    with pytest.raises(ValueError, match="Kimi"):
        kimi_parser.parse(KIMI_RENDERED_2026_11.replace(old, new, 1))


def test_fetch_reads_prices_from_the_rendered_page(monkeypatch: Any, tmp_path: Path) -> None:
    fetched: list[str] = []

    def docs(url: str, *, extra_headers: dict[str, str] | None = None) -> str:
        del extra_headers
        fetched.append(url)
        if url == kimi.DOC_INDEX_URL:
            return "- [Model Inference Pricing](https://platform.kimi.ai/docs/pricing/chat.md)"
        if url == "https://platform.kimi.ai/docs/pricing/chat":
            return KIMI_RENDERED_2026_11
        return KIMI_EMPTY_MARKDOWN

    monkeypatch.setenv("KIMI_API_KEY", "test-kimi-key")
    monkeypatch.setattr(kimi, "fetch_html", docs)
    monkeypatch.setattr(kimi, "fetch_json", lambda *_a, **_kw: _live_payload(include_k3=True))
    monkeypatch.setattr(kimi, "MANIFEST_PATH", tmp_path / "kimi.json")
    result = kimi.fetch()
    assert set(result.prices) == {
        "moonshotai/kimi-k2.6", "moonshotai/kimi-k2.7-code",
        "moonshotai/kimi-k2.7-code-highspeed", "moonshotai/kimi-k3",
    }
    assert "https://platform.kimi.ai/docs/pricing/chat" in fetched
    assert all(url.startswith("https://platform.kimi.ai/docs/") for url in fetched)


@pytest.mark.parametrize(
    ("said", "expected"),
    [(True, ["text", "image"]), (False, ["text"]), (None, ["text"]), ("false", ["text"])],
)
def test_a_model_takes_images_exactly_when_moonshot_says_so(
    monkeypatch: Any, tmp_path: Path, said: Any, expected: list[str],
) -> None:
    """A row without input_modalities routes as text only, so image requests to
    Kimi were refused while its own API read images (2026-12-28)."""
    payload = _live_payload(include_k3=True)
    for row in payload["data"]:
        if row["id"] == "kimi-k3":
            row["supports_image_in"] = said
    manifest_path = tmp_path / "kimi.json"
    # The saved row says the opposite, so the live answer must replace it.
    manifest_path.write_text(json.dumps({"provider": "kimi", "models": [{
        "id": "moonshotai/kimi-k3", "upstream_id": "kimi-k3",
        "input_modalities": ["text"] if said is True else ["text", "image"],
    }]}), encoding="utf-8")
    monkeypatch.setenv("KIMI_API_KEY", "test-kimi-key")
    monkeypatch.setattr(kimi, "fetch_html", _fake_docs)
    monkeypatch.setattr(kimi, "fetch_json", lambda _url, **_kwargs: payload)
    monkeypatch.setattr(kimi, "MANIFEST_PATH", manifest_path)

    kimi.write_provider_manifest(kimi.fetch())

    rows = {row["id"]: row for row in json.loads(manifest_path.read_text(encoding="utf-8"))["models"]}
    assert rows["moonshotai/kimi-k3"]["input_modalities"] == expected

    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)
    _models, endpoints = catalog_ingest._supplemental_provider_models_and_endpoints()  # noqa: SLF001
    for kind in ("prepaid", "byok"):
        endpoint = endpoints[f"moonshotai/kimi-k3@kimi/{kind}"]
        asked = frozenset({"text", "image"})
        assert routing.endpoint_supports_input_modalities(endpoint, asked) is (said is True)
