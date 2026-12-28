"""Price scrapers for the hosted decision model (TypeSafe AI's Jev).

Both hosts bill input only. Each parser reads ITS host's published rate and
must fail loudly -- never publish zero, never guess -- when the published shape
changes, because the number it writes is the number customers are billed.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from scripts.pricing.providers import typesafe

JEV = "typesafe-ai/jev"

# The pricing block of https://docs.typesafe.ai/models.md as served 2026-09-19,
# escapes included: the page is markdown, so dollar signs arrive backslashed.
TYPESAFE_PAGE = r"""
| Model                       | Identifier                                                                                |
| --------------------------- | ----------------------------------------------------------------------------------------- |
| Jev 1.13                    | `jev-1.13.0`                                                                              |
| Price (per Btok / per Mtok) | \$42 / \$0.042                                                                            |
| Rate limits                 | 250,000 tokens per second / 1,200 requests per minute                                     |

* **Price:** Charged per input token. Output tokens are free. A Btok is a billion tokens and an Mtok is a million tokens.
* **Context length:** See [Jev 1.13 jaggedness](/model-jaggedness/jev-1.13) for how accuracy shifts as the state grows.

| Alias         | Points to    | Notes                                         |
| ------------- | ------------ | --------------------------------------------- |
| `jev-latest`  | `jev-1.13.0` | The most recent stable, official release.     |
| `jev-preview` | `jev-1.13.0` | The most recent release, official or not.     |
"""


def _only_price(prices: dict[str, Any]) -> tuple[int, int]:
    assert list(prices) == [JEV]
    price = prices[JEV]
    return price.prompt_micro_per_m, price.completion_micro_per_m


def test_typesafe_reads_the_published_rate_as_input_only() -> None:
    assert _only_price(typesafe.parse(TYPESAFE_PAGE)) == (42_000, 0)


def test_typesafe_follows_a_real_price_change() -> None:
    page = TYPESAFE_PAGE.replace(r"\$42 / \$0.042", r"\$1,050 / \$1.05")
    assert _only_price(typesafe.parse(page)) == (1_050_000, 0)


@pytest.mark.parametrize(
    ("label", "old", "new"),
    [
        ("output becomes metered", "Output tokens are free.", "Output tokens cost extra."),
        ("the two figures disagree", r"\$42 / \$0.042", r"\$42 / \$0.052"),
        ("the row is renamed", "Price (per Btok / per Mtok)", "Pricing"),
        ("the price is zero", r"\$42 / \$0.042", r"\$0 / \$0"),
        ("the rate is below a microdollar", r"\$42 / \$0.042", r"\$0.0000004 / \$0.0000000004"),
    ],
)
def test_typesafe_refuses_to_guess(label: str, old: str, new: str) -> None:
    assert old in TYPESAFE_PAGE, label
    with pytest.raises(RuntimeError):
        typesafe.parse(TYPESAFE_PAGE.replace(old, new))


def test_typesafe_refuses_a_page_that_prices_two_models() -> None:
    second = "\n| Price (per Btok / per Mtok) | \\$99 / \\$0.099 |\n"
    with pytest.raises(RuntimeError, match="price label exactly once, found 2"):
        typesafe.parse(TYPESAFE_PAGE + second)


def test_typesafe_refuses_a_second_model_arriving_as_a_column() -> None:
    # Reading only the first value cell published 42,000 for a page on which
    # `jev-latest` had moved to the model in the SECOND column, at twice that.
    page = TYPESAFE_PAGE.replace(
        "| Jev 1.13                    | `jev-1.13.0`", "| Jev 1.13 | Jev 1.14 | `jev-1.13.0`"
    ).replace(
        r"| \$42 / \$0.042                                                                            |",
        r"| \$42 / \$0.042 | \$84 / \$0.084 |",
    )
    assert r"\$84 / \$0.084" in page, "fixture: the second column did not land"
    with pytest.raises(RuntimeError):
        typesafe.parse(page)


@pytest.mark.parametrize(
    "row",
    [
        r"| Price (per Btok / per Mtok) | \$42 / \$0.042||",  # second column, not priced yet
        r"| Price (per Btok / per Mtok) | \$42 / \$0.042 | |",
        r"| Price (per Btok / per Mtok) || \$42 / \$0.042 |",  # the FIRST column is the empty one
    ],
)
def test_typesafe_counts_an_empty_price_cell_as_a_cell(row: str) -> None:
    # `.strip("|")` removed every trailing pipe, so an empty second column
    # vanished and the older model's price was published for `jev-latest`.
    lines = [
        row if line.startswith("| Price (per Btok / per Mtok)") else line
        for line in TYPESAFE_PAGE.splitlines()
    ]
    assert row in lines, "fixture: the price row was not replaced"
    with pytest.raises(RuntimeError):
        typesafe.parse("\n".join(lines))


@pytest.mark.parametrize(
    "cell",
    [
        r"\$42 / \$0.042 (\$84 / \$0.084 from October)",  # two pairs in one cell
        r"\$42 / \$0.042 plus \$1 per request",  # a fee beside the rate
        "contact sales",
    ],
)
def test_typesafe_refuses_a_price_cell_that_says_more_than_one_rate(cell: str) -> None:
    page = TYPESAFE_PAGE.replace(r"\$42 / \$0.042", cell, 1)
    with pytest.raises(RuntimeError):
        typesafe.parse(page)


@pytest.mark.parametrize(
    ("label", "addition"),
    [
        # Each of these once parsed as 42,000 -- the OLD model's price -- while
        # `jev-latest` had moved to the model in the addition.
        (
            "a second table whose price row has no closing pipe",
            "\n## Jev 1.14 (jev-latest)\n| Model | Identifier |\n| --- | --- |\n"
            "| Price (per Btok / per Mtok) | \\$84 / \\$0.084\n",
        ),
        (
            "a second table inside a blockquote",
            "\n> | Price (per Btok / per Mtok) | \\$84 / \\$0.084 |\n",
        ),
        (
            "a second price in HTML",
            "\n<table><tr><td>Price</td><td>$84 / $0.084</td></tr></table>\n",
        ),
        ("a per-request fee in prose", "\nRequests also cost $0.001 each.\n"),
        ("a second model version named anywhere", "\n`jev-latest` now points at `jev-1.14.0`.\n"),
    ],
)
def test_typesafe_refuses_a_page_that_prices_or_names_a_second_model(
    label: str, addition: str
) -> None:
    with pytest.raises(RuntimeError):
        typesafe.parse(TYPESAFE_PAGE + addition)


def test_typesafe_refuses_a_header_wider_than_the_price_row() -> None:
    # GFM fills a missing cell in silently, so counting the PRICE row's own
    # cells saw one value under a header that had two models.
    page = TYPESAFE_PAGE.replace(
        "| Model                       | Identifier", "| Model | Jev 1.13 | Jev 1.14 (jev-latest)"
    )
    assert "Jev 1.14 (jev-latest)" in page, "fixture: the header was not widened"
    with pytest.raises(RuntimeError, match="columns on every line"):
        typesafe.parse(page)


def test_typesafe_needs_exactly_one_model_version_on_the_page() -> None:
    with pytest.raises(RuntimeError, match="no versioned model"):
        typesafe.parse(TYPESAFE_PAGE.replace("jev-1.13.0", "jev"))


def test_typesafe_prices_the_model_the_called_alias_points_at() -> None:
    """The route calls `jev-latest`, so the price that matters is the price of
    whatever that names. This page passed every earlier guard and returned the
    LEGACY model's 42,000: one price label, one dollar pair, one versioned id,
    a clean two-column table -- while prose moved the alias to a model priced
    in words, with no id and no dollar sign."""
    legacy_page = r"""
# Models

## Jev 1.13 (legacy)

| Model | Identifier |
| --- | --- |
| Jev 1.13 | `jev-1.13.0` |
| Price (per Btok / per Mtok) | \$42 / \$0.042 |
| Context length | 32,000 tokens |

Charged per input token. Output tokens are free.

## Jev 1.14

`jev-latest` now points to Jev 1.14.
Input price: USD 84 per billion tokens / USD 0.084 per million tokens.
"""
    with pytest.raises(RuntimeError, match="does not bind jev-latest"):
        typesafe.parse(legacy_page)


@pytest.mark.parametrize(
    ("label", "old", "new"),
    [
        (
            "the alias row is gone",
            "| `jev-latest`  | `jev-1.13.0` |",
            "| `jev-stable`  | `jev-1.13.0` |",
        ),
        (
            "the alias row names no version",
            "| `jev-latest`  | `jev-1.13.0` |",
            "| `jev-latest`  | the newest   |",
        ),
    ],
)
def test_typesafe_refuses_a_page_that_does_not_say_what_the_alias_is(
    label: str, old: str, new: str
) -> None:
    assert old in TYPESAFE_PAGE, label
    with pytest.raises(RuntimeError):
        typesafe.parse(TYPESAFE_PAGE.replace(old, new))


def test_typesafe_compares_whole_model_ids_not_prefixes() -> None:
    """`jev-1.13.0` is a prefix of `jev-1.13.0-pro`. Matched with word boundaries
    they were one id, so this page -- Standard priced in the table, the alias
    moved to a dearer Pro variant -- passed every guard at Standard's price."""
    pro_page = r"""
## Jev Standard

| Model | Identifier |
| --- | --- |
| Jev Standard | `jev-1.13.0` |
| Price (per Btok / per Mtok) | \$42 / \$0.042 |

Charged per input token. Output tokens are free.

## Jev Pro

`jev-1.13.0-pro` is the new higher-accuracy variant. Pro costs twice the Standard rate.

| Alias | Points to |
| --- | --- |
| `jev-latest` | `jev-1.13.0-pro` |
"""
    with pytest.raises(RuntimeError):
        typesafe.parse(pro_page)
    assert typesafe._model_versions("`jev-1.13.0-pro` and jev-1.13.0.") == [
        "jev-1.13.0-pro",
        "jev-1.13.0",  # the sentence's full stop is not part of the id
    ]
    # The real page links to a docs slug for the model FAMILY. Two numeric parts
    # is not an id; counting it refused the real page while every fixture passed.
    assert typesafe._model_versions("see (/model-jaggedness/jev-1.13) and `jev-latest`") == []
    assert typesafe._model_versions("jev-1.14.0 is out") == [
        "jev-1.14.0"
    ]  # unbackticked prose counts
    # A suffixed id is refused even when it is the ONLY one and the alias names
    # it: this parser knows what `jev-X.Y.Z` costs, not what a variant does.
    only_pro = TYPESAFE_PAGE.replace("jev-1.13.0", "jev-1.13.0-pro")
    with pytest.raises(RuntimeError):
        typesafe.parse(only_pro)


TYPESAFE_PAGE_2026_11 = (
    Path(__file__).parent / "fixtures/pricing/typesafe_models_2026-11-07.md"
).read_text()


def test_typesafe_reads_the_aliased_column_of_the_multi_model_table() -> None:
    # Refresh run 42359425520 held TypeSafe on "the pricing table is not two
    # columns on every line: '| | Jev 1.14 | Jev 1.13 |'": the page now prices
    # Jev 1.14 and Jev 1.13 side by side, and jev-latest points at 1.14.
    assert "| | Jev 1.14 | Jev 1.13 |" in TYPESAFE_PAGE_2026_11
    assert _only_price(typesafe.parse(TYPESAFE_PAGE_2026_11)) == (42_000, 0)


@pytest.mark.parametrize(("alias_target", "expected"), [("jev-1.14.0", 84_000), ("jev-1.13.0", 42_000)])
def test_typesafe_multi_model_table_prices_the_column_the_alias_names(alias_target: str, expected: int) -> None:
    page = TYPESAFE_PAGE_2026_11.replace(
        r"| Price (per Btok / per Mtok) | \$42 / \$0.042 | \$42 / \$0.042 |",
        r"| Price (per Btok / per Mtok) | \$84 / \$0.084 | \$42 / \$0.042 |",
    ).replace("| `jev-latest` | `jev-1.14.0` |", f"| `jev-latest` | `{alias_target}` |")
    assert r"\$84 / \$0.084" in page and f"| `jev-latest` | `{alias_target}` |" in page
    assert _only_price(typesafe.parse(page)) == (expected, 0)


@pytest.mark.parametrize(
    ("label", "old", "new"),
    [
        ("the alias names an unpriced model", "| `jev-latest` | `jev-1.14.0` |", "| `jev-latest` | `jev-1.15.0` |"),
        ("two columns name one model", "| Model ID | `jev-1.14.0` | `jev-1.13.0` |", "| Model ID | `jev-1.14.0` | `jev-1.14.0` |"),
        ("a column names no model", "| Model ID | `jev-1.14.0` | `jev-1.13.0` |", "| Model ID | `jev-1.14.0` | Jev 1.13 |"),
        ("a column has no price", r"| \$42 / \$0.042 | \$42 / \$0.042 |", r"| \$42 / \$0.042 | contact sales |"),
        ("a column holds two rates", r"| \$42 / \$0.042 | \$42 / \$0.042 |", r"| \$42 / \$0.042 | \$42 / \$0.042 \$1 / \$0.001 |"),
        ("a header wider than the rows", "| | Jev 1.14 | Jev 1.13 |", "| | Jev 1.15 | Jev 1.14 | Jev 1.13 |"),
        ("the label column names a model", "| Model ID |", "| jev-1.12.0 |"),
        ("an unpriced model named in prose", "Jev 1.14 is the newest", "jev-1.15.0 is the newest"),
        ("a fee beside the table", "Long context costs the same", "Long context costs $0.01 extra and the same"),
    ],
)
def test_typesafe_multi_model_table_refuses_ambiguity(label: str, old: str, new: str) -> None:
    assert old in TYPESAFE_PAGE_2026_11, label
    with pytest.raises(RuntimeError, match="typesafe:"):
        typesafe.parse(TYPESAFE_PAGE_2026_11.replace(old, new))


TYPESAFE_PAGE_2026_12 = (
    Path(__file__).parent / "fixtures/pricing/typesafe_models_2026-12-26.md"
).read_text()
_JEV_1_16_INTRODUCTORY = (
    r"The introductory rate for `jev-1.16.0` is \$0.021 per million input tokens. The standard rate of \$0.042 per "
    "million input tokens applies automatically starting January 1, 2027 at 00:00 UTC."
)


def test_typesafe_reads_past_the_introductory_rate_of_a_model_it_does_not_call() -> None:
    # Held from 2026-12-16: the row is now "Standard price (per Btok / per
    # Mtok)", and a note gives Jev 1.16's lower rate until the year's end.
    # jev-latest still names Jev 1.14, whose rate has not moved.
    assert TYPESAFE_PAGE_2026_12.count(_JEV_1_16_INTRODUCTORY) == 1
    assert "| `jev-latest` | `jev-1.14.0` |" in TYPESAFE_PAGE_2026_12
    assert _only_price(typesafe.parse(TYPESAFE_PAGE_2026_12)) == (42_000, 0)
    # And once the note is gone.
    assert _only_price(typesafe.parse(TYPESAFE_PAGE_2026_12.replace(_JEV_1_16_INTRODUCTORY, ""))) == (42_000, 0)


@pytest.mark.parametrize(
    ("label", "old", "new"),
    [
        ("the called model has the introductory rate", "| `jev-latest` | `jev-1.14.0` |", "| `jev-latest` | `jev-1.16.0` |"),
        ("the note is of the called model", "rate for `jev-1.16.0` is", "rate for `jev-1.14.0` is"),
        ("the note is of a model without a price", "rate for `jev-1.16.0` is", "rate for `jev-1.17.0` is"),
        ("its standard rate is not the table's", r"standard rate of \$0.042", r"standard rate of \$0.084"),
        ("the table's rate is not the note's", r"| \$42 / \$0.042 | \$42 / \$0.042 | \$42 / \$0.042 |",
         r"| \$84 / \$0.084 | \$42 / \$0.042 | \$42 / \$0.042 |"),
        ("it is dearer than the standard", r"is \$0.021 per million input", r"is \$0.421 per million input"),
        ("it is of another unit", r"is \$0.021 per million input tokens", r"is \$0.021 per thousand input tokens"),
        ("it goes on for something else", "starting January 1, 2027 at 00:00 UTC.", "once a quota is used."),
        ("a second amount follows", "at 00:00 UTC.", r"at 00:00 UTC. Each request also costs \$0.01."),
        ("the row is renamed again", "| Standard price (per Btok / per Mtok) |", "| List price (per Btok / per Mtok) |"),
        ("the row has both names", "| Context length | 64k", r"| Price (per Btok / per Mtok) | \$1 / \$0.001 | \$1 / \$0.001 | \$1 / \$0.001 |"
         "\n| Context length | 64k"),
    ],
)
def test_typesafe_refuses_an_introductory_rate_that_could_be_ours(label: str, old: str, new: str) -> None:
    assert old in TYPESAFE_PAGE_2026_12, label
    with pytest.raises(RuntimeError, match="typesafe:"):
        typesafe.parse(TYPESAFE_PAGE_2026_12.replace(old, new))


def test_the_scraper_checks_the_alias_the_catalog_actually_calls() -> None:
    # If the catalog ever pins a version instead of `jev-latest`, the page check
    # has to follow, or it verifies the price of an id nobody sends.
    from trusted_router.catalog import endpoints_for_model
    from trusted_router.catalog_data import _DECISION_SPECS

    spec = next(spec for spec in _DECISION_SPECS if spec["id"] == JEV)
    assert (spec["provider"], spec["upstream_id"]) == (typesafe.SLUG, typesafe.UPSTREAM_ALIAS)
    # And the route, while TypeSafe lists Jev, calls it as configured.
    upstream = {e.upstream_id for e in endpoints_for_model(JEV) if e.provider == typesafe.SLUG}
    assert upstream <= {typesafe.UPSTREAM_ALIAS}


def test_typesafe_refuses_a_non_text_page() -> None:
    with pytest.raises(RuntimeError):
        typesafe.parse(None)


@pytest.mark.live_catalog
@pytest.mark.parametrize("module", [typesafe])
def test_each_manifest_is_a_decision_row_the_catalog_will_read(module: Any) -> None:
    raw = json.loads(Path(module.MANIFEST_PATH).read_text(encoding="utf-8"))
    assert raw["provider"] == module.SLUG
    rows = {row["id"]: row for row in raw["models"]}
    assert set(rows) == set(module.EXPECTED_MODELS)
    row = rows[JEV]
    # catalog_ingest._input_only_manifest_cost ignores the row unless BOTH hold,
    # and would then silently bill the checked-in fallback price instead.
    assert row["model_type"] == "decision"
    assert "decide" in row["endpoints"]
    assert row["input_token_price_per_m"] > 0
    assert row["output_token_price_per_m"] == 0
