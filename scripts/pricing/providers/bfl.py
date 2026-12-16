"""Black Forest Labs image endpoints and official per-image prices."""

from __future__ import annotations

import copy
import json
import os
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import httpx
from bs4 import BeautifulSoup, NavigableString, Tag

from scripts.pricing.base import ModelPrice, ProviderPricingResult, fetch_html, validate
from scripts.pricing.manifest import guard_fixed_output_prices, write_discovered_chat_manifest

SLUG = "bfl"
OPENAPI_URL = "https://api.bfl.ai/openapi.json"
PRICING_URL = "https://docs.bfl.ml/quick_start/pricing"
CALCULATOR_URL = "https://bfl.ai/pricing"
KLEIN3 = "black-forest-labs/flux-3-image-klein"
FLUX3 = "black-forest-labs/flux-3-image"
FLUX31 = "black-forest-labs/flux-3-1-image"
UNQUALIFIED_TARIFF = "unqualified-tariff"
_QUALITY_TITLE = "FLUX 3.1 Image Quality"
_FAMILY = re.compile(r"FLUX 3\.1 Image\b", re.IGNORECASE)
_OTHER_FAMILY = re.compile(r"FLUX(?! 3\.1 Image\b)", re.IGNORECASE)
_ANY_MODEL = re.compile(r"FLUX(?:[ .]\d+(?:\.\d+)?)?(?: (?:Image|Video))?", re.IGNORECASE)
_SITE_SALE = re.compile(r"\d\s*% (?:off|discount)|\bhalf[- ](?:price|off)\b|\bsale\b", re.IGNORECASE)
_ALLOWED_CARD_TAGS = frozenset(
    {"article", "h3", "span", "a", "dl", "div", "dt", "dd", "ul", "li", "br"}
)
_BLOCKED_CLASS_TOKENS = frozenset(
    {"promo", "badge", "discount", "discounted", "sale", "strike", "strikethrough", "hidden", "invisible"}
)
_BLOCKED_CLASSES = frozenset({"line-through", "d-none", "sr-only", "invisible"})
# This card labels sizes only as 1K, 1.5K... A pixel size could repeat one of them.
_GRID_LABEL = re.compile(r"[1-9]\d*(?:\.\d*[1-9])?K")
_GRID_PRICE = re.compile(r"\$\d+(?:\.\d+)?\s*/img")
_SALE_WORDS = r"\b(?:off|until|sale|promo\w*|discount\w*|free|save|limited)\b"
_SALE_TERM = re.compile(r"[$%]|\bhalf\b|" + _SALE_WORDS, re.IGNORECASE)
_CARD_NOTE_PRICE = re.compile(r"[\d$%]|\bprice\w*\b|" + _SALE_WORDS, re.IGNORECASE)
GRID_MODELS = {"/models/flux-3-image-klein": KLEIN3, "/models/flux-3-image": FLUX3}
MANIFEST_PATH = (
    Path(__file__).resolve().parents[3] / "src/trusted_router/data/provider_models/bfl.json"
)
MODELS = {
    "FLUX.2 [klein] 4B": ("black-forest-labs/flux-2-klein-4b", "flux-2-klein-4b"),
    "FLUX.2 [klein] 9B": ("black-forest-labs/flux-2-klein-9b", "flux-2-klein-9b"),
    "FLUX.2 [pro]": ("black-forest-labs/flux-2-pro", "flux-2-pro"),
    "FLUX.2 [max]": ("black-forest-labs/flux-2-max", "flux-2-max"),
    "FLUX.2 [flex]": ("black-forest-labs/flux-2-flex", "flux-2-flex"),
    "FLUX 3 Image Klein": (KLEIN3, "flux-3-image-klein"),
    "FLUX 3 Image": (FLUX3, "flux-3-image"),
}
_DISCOVERED_ROWS: dict[str, dict[str, Any]] = {}
INCLUDE_IN_PRICE_INDEX = False
MANIFEST_STALE_FALLBACK = True


def _microdollars(raw: str) -> int:
    return int(Decimal(raw) * Decimal(1_000_000))


def _parse_pricing(html: str) -> dict[str, int]:
    soup = BeautifulSoup(html, "html.parser")
    prices: dict[str, int] = {}
    for row in soup.select("tr"):
        cells = row.find_all(["td", "th"])
        if len(cells) < 2:
            continue
        name = cells[0].get_text(" ", strip=True)
        mapped = MODELS.get(name)
        match = re.search(r"\$([0-9]+(?:\.[0-9]+)?)", cells[1].get_text(" ", strip=True))
        if mapped is not None and mapped[0] not in GRID_MODELS.values() and match is not None:
            prices[mapped[0]] = _microdollars(match.group(1))
    return prices


def _parse_calculator_pricing(html: str) -> dict[str, int]:
    """Read BFL's server-rendered calculator data without executing JavaScript.

    firstMpPrice is in credits (one cent), not dollars or the subsequent-MP
    rate. Only our existing text-to-image endpoints and 1K price are imported.
    """
    endpoints = {f"/v1/{upstream}": model for model, upstream in MODELS.values() if model not in GRID_MODELS.values()}
    prices: dict[str, int] = {}
    decoder = json.JSONDecoder()
    soup = BeautifulSoup(html, "html.parser")
    # Each FLUX 3 grid lists dollars per image, not cents per MP.
    for heading in soup.select("h3:has(a[href])"):
        model = GRID_MODELS.get(str(heading.select_one("a")["href"]))
        if not model:
            continue
        grid = heading.find_next_sibling()
        if grid is None or grid.name != "dl":
            continue
        for label in grid.select("dt"):
            if label.get_text(strip=True) != "1K":
                continue
            value = label.find_next_sibling()
            match = re.fullmatch(r"\$([0-9]+(?:\.[0-9]+)?)\s*/img", value.get_text(" ", strip=True)) if value and value.name == "dd" else None
            if not match:
                raise ValueError("BFL calculator has an ambiguous 1K price")
            micro = Decimal(match.group(1)) * 1_000_000
            if micro <= 0 or micro != micro.to_integral_value() or prices.get(model, int(micro)) != int(micro):
                raise ValueError("BFL calculator has an invalid or conflicting 1K price")
            prices[model] = int(micro)
    for script in soup.find_all("script"):
        match = re.fullmatch(r"self\.__next_f\.push\((.*)\);?", script.get_text().strip(), re.DOTALL)
        if match is None:
            continue
        try:
            call = json.loads(match.group(1))
            if not isinstance(call, list) or len(call) != 2 or not isinstance(call[1], str):
                continue
            value, _ = decoder.raw_decode(call[1].split(":", 1)[1].lstrip())
        except (ValueError, IndexError):
            continue
        pending = [value]
        while pending:
            value = pending.pop()
            if isinstance(value, list):
                pending.extend(value)
            elif isinstance(value, dict):
                pending.extend(value.values())
                cards = value.get("pricingCards")
                if not isinstance(cards, list):
                    continue
                for card in cards:
                    if not isinstance(card, dict):
                        continue
                    model = endpoints.get(str(card.get("apiEndpoint")))
                    if model is None:
                        continue
                    try:
                        amount = Decimal(str(card.get("firstMpPrice"))) * 10_000
                    except InvalidOperation as exc:
                        raise ValueError("BFL calculator has an invalid first-MP price") from exc
                    if not amount.is_finite() or amount <= 0 or amount != amount.to_integral_value():
                        raise ValueError("BFL calculator has an invalid first-MP price")
                    price = int(amount)
                    if model in prices and prices[model] != price:
                        raise ValueError("BFL calculator has conflicting first-MP prices")
                    prices[model] = price
    return prices


def _norm_text(raw: str) -> str:
    return " ".join(raw.split())


def _squash(raw: str) -> str:
    return "".join(raw.split()).casefold()


def _has_blocked_marker(el: Tag) -> bool:
    if (
        el.name not in _ALLOWED_CARD_TAGS
        or el.has_attr("hidden")
        or el.has_attr("inert")
        or str(el.get("aria-hidden", "")).strip().lower() == "true"
        or any(
            set(re.split(r"[-_]+", key.lower())) & {"promo", "badge", "discount", "hidden"}
            for key in el.attrs
        )
    ):
        return True
    for raw_cls in el.get("class") or ():
        cls = str(raw_cls).lower()
        if (
            cls in _BLOCKED_CLASSES
            or cls.endswith((":line-through", ":hidden", ":invisible", ":sr-only"))
            or set(re.split(r"[:_-]+", cls)) & _BLOCKED_CLASS_TOKENS
        ):
            return True
    # Real SSR cards use Framer Motion opacity:0; block only hidden/struck styles.
    style = re.sub(r"\s+", "", str(el.get("style") or "")).lower()
    return any(
        token in style
        for token in ("display:none", "visibility:hidden", "visibility:collapse", "line-through")
    )


def _text_outside_cards(el: Tag) -> str:
    return _norm_text(
        " ".join(
            t
            for t in el.find_all(string=True)
            if type(t) is NavigableString and t.find_parent("article") is None
        )
    )


def _sale_outside_cards(soup: BeautifulSoup) -> bool:
    """Whether a sale outside the price cards could cover FLUX 3.1 Image.

    Each text belongs to the models named in the smallest element around it:
    a tab, a heading or a whole panel.
    """
    for text in soup.find_all(string=True):
        if type(text) is not NavigableString or text.find_parent("article") is not None:
            continue
        if _FAMILY.search(_norm_text(text)):
            for parent in text.parents:
                if _OTHER_FAMILY.search(_norm_text(parent.get_text(" "))):
                    break
                if _SALE_TERM.search(_text_outside_cards(parent)):
                    return True
        if _SITE_SALE.search(_norm_text(text)):
            # The calculator shows the sale of whichever model is selected in it.
            if any(
                parent.find("select") is not None
                for parent in text.parents
                if "pricing-panel" in (parent.get("class") or ())
            ):
                continue
            named = next(
                (
                    {m.casefold() for m in _ANY_MODEL.findall(around)}
                    for around in (_norm_text(parent.get_text(" ")) for parent in text.parents)
                    if _ANY_MODEL.search(around)
                ),
                set(),
            )
            if len(named) != 1 or _FAMILY.search(next(iter(named))):
                return True
    return False


def _quality_regular_price(html: str) -> bool:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all(["script", "style"]):
        tag.decompose()
    # Ignore calculator dropdown options outside cards (not card titles).
    for opt in soup.find_all("option"):
        if (
            opt.parent is not None
            and opt.parent.name in {"select", "optgroup"}
            and opt.find_parent("article") is None
        ):
            opt.decompose()

    # The page names this model once. A second mention, however it is marked up
    # or suffixed ("... (50% off)"), could be a competing card.
    if _squash(soup.get_text()).count(_squash(_QUALITY_TITLE)) != 1:
        return False
    title = next(
        (t.parent for t in soup.find_all(string=True) if _norm_text(t) == _QUALITY_TITLE), None
    )
    if title is None:
        return False
    if title.find(True) is not None or _norm_text(title.get_text(" ", strip=True)) != _QUALITY_TITLE:
        return False
    if title.name == "h3":
        heading = title
    elif title.name == "a":
        parent = title.parent
        if parent is None or parent.find_all(True, recursive=False) != [title]:
            return False
        if parent.name == "h3":
            heading = parent
        elif (
            parent.name == "span"
            and parent.parent is not None
            and parent.parent.name == "h3"
            and parent.parent.find_all(True, recursive=False) == [parent]
        ):
            heading = parent.parent
        else:
            return False
    else:
        return False
    if _norm_text(heading.get_text(" ", strip=True)) != _QUALITY_TITLE:
        return False

    article = heading.find_parent("article")
    if article is None or article.find_parent("article") is not None:
        return False
    if any(_has_blocked_marker(el) for el in (article, *article.find_all(True))):
        return False
    if _sale_outside_cards(soup):
        return False
    children = article.find_all(True, recursive=False)
    if (
        heading.parent is not article
        or [child.name for child in children] not in (["h3", "dl"], ["h3", "dl", "ul"])
        or children[0] is not heading
        or any(
            type(t) is NavigableString and t.strip()
            for t in article.find_all(string=True, recursive=False)
        )
        or article.find_all(["h1", "h2", "h3", "h4", "h5", "h6"]) != [heading]
        or article.find_all("dl") != [children[1]]
        or article.find("article") is not None
        or any(el is not title for el in article.select(".pricing-model"))
    ):
        return False

    grid = children[1]
    if grid.find("a") is not None or any(
        type(t) is NavigableString and t.strip()
        for t in grid.find_all(string=True, recursive=False)
    ):
        return False
    grid_children = grid.find_all(True, recursive=False)
    if not grid_children:
        return False
    pairs: list[tuple[Tag, Tag]] = []
    if all(child.name == "div" for child in grid_children):
        for item in grid_children:
            if any(
                type(t) is NavigableString and t.strip()
                for t in item.find_all(string=True, recursive=False)
            ):
                return False
            parts = item.find_all(True, recursive=False)
            if len(parts) != 2 or parts[0].name != "dt" or parts[1].name != "dd":
                return False
            pairs.append((parts[0], parts[1]))
    elif len(grid_children) % 2 == 0 and all(
        grid_children[i].name == "dt" and grid_children[i + 1].name == "dd"
        for i in range(0, len(grid_children), 2)
    ):
        pairs = [(grid_children[i], grid_children[i + 1]) for i in range(0, len(grid_children), 2)]
    else:
        return False
    if (
        article.find_all("dt") != [dt for dt, _ in pairs]
        or article.find_all("dd") != [dd for _, dd in pairs]
    ):
        return False

    # The description has no numbers or sale terms, so any there may be a price.
    if len(children) == 3 and _CARD_NOTE_PRICE.search(children[2].get_text(" ")):
        return False
    if any(dt.find(True) is not None for dt, _ in pairs):
        return False
    labels = [_norm_text(dt.get_text()) for dt, _ in pairs]
    if len({_squash(label) for label in labels}) != len(labels):
        return False
    # Every row must be a plain resolution and price: no promotional rows.
    if any(
        _GRID_LABEL.fullmatch(label) is None
        or _GRID_PRICE.fullmatch(_norm_text(dd.get_text(" ", strip=True))) is None
        for label, (_, dd) in zip(labels, pairs, strict=True)
    ):
        return False
    k1_pairs = [(dt, dd) for (dt, dd), label in zip(pairs, labels, strict=True) if label == "1K"]
    if len(k1_pairs) != 1:
        return False
    _, cell = k1_pairs[0]
    if any(el.name != "span" for el in cell.find_all(True)):
        return False
    if sum("pricing-price" in (el.get("class") or ()) for el in (cell, *cell.find_all("span"))) > 1:
        return False
    return re.fullmatch(r"\$0\.03\s*/img", _norm_text(cell.get_text(" ", strip=True))) is not None


def fetch() -> ProviderPricingResult:
    global _DISCOVERED_ROWS  # noqa: PLW0603
    key = os.environ.get("BFL_API_KEY", "").strip()
    if not key:
        raise RuntimeError("bfl: BFL_API_KEY is required")
    html = fetch_html(PRICING_URL)
    fixed_prices = _parse_pricing(html)
    pricing_source = PRICING_URL
    offers = dict(MODELS)
    if any(model_id not in fixed_prices for model_id, _ in MODELS.values()):
        calculator = fetch_html(CALCULATOR_URL)
        fixed_prices = _parse_calculator_pricing(calculator)
        if _quality_regular_price(calculator):
            offers["FLUX 3.1 Image (Quality, 1K)"] = (FLUX31, "flux-3.1-image")
            fixed_prices[FLUX31] = 30_000
        pricing_source = CALCULATOR_URL
    with httpx.Client(timeout=20, follow_redirects=False) as client:
        catalog = client.get(OPENAPI_URL)
        catalog.raise_for_status()
        paths = catalog.json().get("paths", {})
        credits = client.get("https://api.bfl.ai/v1/credits", headers={"x-key": key})
        credits.raise_for_status()
    rows: dict[str, dict[str, Any]] = {}
    for name, (model_id, upstream_id) in offers.items():
        fixed = fixed_prices.get(model_id)
        if fixed is None or f"/v1/{upstream_id}" not in paths:
            continue
        rows[model_id] = {
            "id": model_id,
            "upstream_id": upstream_id,
            "display_name": name,
            "model_type": "image",
            "input_modalities": ["text"],
            "output_modalities": ["image"],
            "endpoints": ["images"],
            "supported_features": ["image-generation"],
            "fixed_output_price_microdollars": {"1k": fixed},
            "routable": True,
            "status": 1,
        }
    guard_fixed_output_prices(MANIFEST_PATH, rows)
    prices = {model_id: ModelPrice(0, 0) for model_id in rows}
    errors = validate(prices, [model_id for model_id, _ in MODELS.values()], allow_all_zero=True)
    if errors:
        raise RuntimeError("; ".join(errors))
    _DISCOVERED_ROWS = rows
    return ProviderPricingResult(
        slug=SLUG,
        prices=prices,
        source="api",
        fetched_url=pricing_source,
        include_in_price_index=INCLUDE_IN_PRICE_INDEX,
    )


def _existing_flux31_row() -> dict[str, Any] | None:
    if not MANIFEST_PATH.exists():
        return None
    raw = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    rows = raw.get("models") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        return None
    for row in rows:
        if isinstance(row, dict) and row.get("id") == FLUX31:
            return copy.deepcopy(row)
    return None


def _is_unrelated_hold(row: dict[str, Any] | None) -> bool:
    return (
        row is not None
        and row.get("routable") is False
        and row.get("routable_reason") != UNQUALIFIED_TARIFF
    )


def write_provider_manifest(result: ProviderPricingResult) -> list[str]:
    existing_flux31 = _existing_flux31_row()
    unrelated_hold = _is_unrelated_hold(existing_flux31)
    fresh_api = result.source == "api"
    hold_flux31 = fresh_api and not unrelated_hold and FLUX31 not in _DISCOVERED_ROWS
    just_held = (
        hold_flux31
        and existing_flux31 is not None
        and existing_flux31.get("routable") is not False
    )
    discovered = (
        {model_id: row for model_id, row in _DISCOVERED_ROWS.items() if model_id != FLUX31}
        if unrelated_hold
        else _DISCOVERED_ROWS
    )

    def _prepare_rows(rows: list[Any]) -> None:
        for index, row in enumerate(rows):
            if not isinstance(row, dict) or row.get("id") != FLUX31:
                continue
            if unrelated_hold and existing_flux31 is not None:
                rows[index] = copy.deepcopy(existing_flux31)
                continue
            if not fresh_api:
                continue
            # reconcile_manifest_tombstones keeps unknown routable_reason values as
            # sticky operator holds and preserves existing pricing_valid_until fields.
            row.pop("pricing_valid_until", None)
            if FLUX31 in _DISCOVERED_ROWS and row.get("routable_reason") == UNQUALIFIED_TARIFF:
                row["routable"] = True
                row.pop("routable_reason", None)

    return write_discovered_chat_manifest(
        result,
        manifest_path=MANIFEST_PATH,
        discovered_rows=discovered,
        source_url=OPENAPI_URL,
        pricing_source_url=result.fetched_url,
        prepare_rows=_prepare_rows,
        operator_hold_reasons={FLUX31: UNQUALIFIED_TARIFF} if hold_flux31 else {},
        confirmed_disabled_ids=frozenset({FLUX31}) if just_held else (),
    )


def confirmed_manifest_quarantines(
    result: ProviderPricingResult, before_rows: list[Any], after_rows: list[Any],
) -> frozenset[str]:
    """Confirm FLUX 3.1 only when this fresh refresh just held it as unqualified-tariff."""
    if (
        result.source != "api"
        or result.slug != SLUG
        or result.fetched_url not in {PRICING_URL, CALCULATOR_URL}
        or not _DISCOVERED_ROWS
        or FLUX31 in _DISCOVERED_ROWS
        or FLUX31 in result.prices
        or set(result.prices) != set(_DISCOVERED_ROWS)
    ):
        return frozenset()
    before = next(
        (row for row in before_rows if isinstance(row, dict) and row.get("id") == FLUX31),
        None,
    )
    after = next(
        (row for row in after_rows if isinstance(row, dict) and row.get("id") == FLUX31),
        None,
    )
    if (
        before is None
        or after is None
        or before.get("routable") is False
        or after.get("routable") is not False
        or after.get("routable_reason") != UNQUALIFIED_TARIFF
        or after.get("upstream_id") != before.get("upstream_id")
    ):
        return frozenset()
    return frozenset({FLUX31})
