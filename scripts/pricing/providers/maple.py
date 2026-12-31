"""Public Maple catalog discovery, separate from encrypted-route qualification.

Never send discovery credentials or a plaintext canary to Maple's logical HTTP
paths. Transport V2 discovery/inference qualification belongs inside the enclave.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal
from typing import Any

from bs4 import BeautifulSoup, Tag

from scripts.pricing.base import ModelPrice, ProviderPricingResult, fetch_html
from scripts.pricing.manifest import write_discovered_chat_manifest
from trusted_router import refreshed_data
from trusted_router.provider_contracts import (
    DEEPSEEK_FLASH_1214,
    MAPLE_ERGO_MODEL_ID,
    MAPLE_ERGO_NATIVE_ID,
    MAPLE_FLASH_1214_NATIVE_ID,
    MAPLE_INKLING_MODEL_ID,
    MAPLE_INKLING_NATIVE_ID,
    MAPLE_MODEL_ID,
    MAPLE_NATIVE_ID,
    MAPLE_UNCENSORED_1214_MODEL_ID,
    MAPLE_UNCENSORED_1214_NATIVE_ID,
    maple_gateway_regions,
    maple_managed_endpoint,
)
from trusted_router.provider_lifecycle import (
    MAPLE_INKLING_UNCENSORED_RETIREMENT_AT,
    provider_model_retired,
)
from trusted_router.provider_manifest_policy import (
    UNSERVED_ROUTE_HELD_AT_FIELD,
    UNSERVED_ROUTE_HOLD_REASON,
    UNSERVED_ROUTE_PRIOR_REASON_FIELD,
    UNSERVED_ROUTE_PRIOR_ROUTABLE_FIELD,
)

SLUG = "maple"
PRICING_URL = "https://maple.ai/pricing"
MODEL_DOCS_URL = "https://maple.ai/docs/proxy/models"
# Name the reviewed weights' author, not the inference host. This checkpoint
# must remain distinct from stock DeepSeek and from Maple's other workloads.
MODEL_ID = MAPLE_MODEL_ID
NATIVE_ID = MAPLE_NATIVE_ID
DISPLAY_NAME = "DeepSeek V4.1 Flash Uncensored"
MANIFEST_PATH = refreshed_data.PROVIDER_MODELS / "maple.json"
MANIFEST_STALE_FALLBACK = True
INCLUDE_IN_PRICE_INDEX = True
_CHAT_MODELS = {
    MAPLE_ERGO_NATIVE_ID: (MAPLE_ERGO_MODEL_ID, "Amazon Ergo"),
    NATIVE_ID: (MODEL_ID, DISPLAY_NAME),
    "glm-5-3-flash": ("z-ai/glm-5.3-flash", "GLM-5.3 Flash"),
    "glm-5-3": ("z-ai/glm-5.3", "GLM 5.3"),
    "kimi-k3-1-pro": ("moonshotai/kimi-k3.1-pro", "Kimi K3.1 Pro"),
    "deepseek-v4-1-flash": ("deepseek/deepseek-v4.1-flash", "DeepSeek V4.1 Flash"),
    MAPLE_FLASH_1214_NATIVE_ID: (DEEPSEEK_FLASH_1214, "DeepSeek V4.1 Flash 1214"),
    MAPLE_UNCENSORED_1214_NATIVE_ID: (MAPLE_UNCENSORED_1214_MODEL_ID, "DeepSeek V4.1 Flash 1214 Uncensored"),
    # Listed by 2026-12-23, for Maple's Max plans alone and at rates that "may
    # change". The page's two labels are part of the name that is read, so the
    # row stops matching when they go. Held like the other unqualified rows.
    MAPLE_FLASH_1214_NATIVE_ID + "-fast": (
        DEEPSEEK_FLASH_1214 + "-fast", "DeepSeek V4.1 Flash 1214 Fast Experimental Max & Max+"),
    "gpt-oss-120b": ("openai/gpt-oss-120b", "OpenAI GPT-OSS 120B"),
    "gemma4-31b": ("google/gemma-4-31b-it", "Gemma 4 31B"),
    "llama3-3-70b": ("meta-llama/llama-3.3-70b-instruct", "Llama 3.3 70B"),
    "gpt-oss-safeguard-120b": ("openai/gpt-oss-safeguard-120b", "OpenAI GPT-OSS Safeguard 120B API only"),
    # Listed by 2026-11-19. Maple's model library (maple.ai/learn/models) files
    # it under "Thinking Machines Lab's open-weight family", so it names the
    # stock Thinking Machines weights. Held like every row but the qualified
    # workload above.
    "inkling-2-small": ("thinkingmachines/inkling-2-small", "Inkling 2 Small"),
    MAPLE_INKLING_NATIVE_ID: (MAPLE_INKLING_MODEL_ID, "Inkling 2 Small Uncensored"),
}
UPSTREAM_ID_MAP = {canonical: native for native, (canonical, _) in _CHAT_MODELS.items()}
# Release only after the matching measured gateway image passes every cloud.
_PENDING_ENCLAVE_MODELS: frozenset[str] = frozenset()
_DISCOVERED: dict[str, dict[str, Any]] = {}
# Maple's per-million unit statements: the page moved from the first to the
# second wording on 2026-11-12 without changing the rates, and the table's
# caption carries the third.
_USD_PER_M_UNIT_PHRASES = (
    "USD equivalent per 1 million tokens",
    "USD per 1 million tokens",
    "US dollars per one million tokens",
)
_UNIT_SCOPE_STOP = frozenset({"section", "article", "main", "body", "[document]"})
_PRICE_HEADERS = frozenset({"model", "input", "cached input", "output"})
_PRICE_CELL = "{price}"
# Pin the billing terms independently of the order and inventory of models.
# A model row is removable from this comparison only after checking its shape
# and exact name. Never discard a caption, tier, footnote or qualifier.
_SALE_NOTICE = (
    "New Lower prices across most models, on every plan. "
    "Prices on every plan New, lower prices on every plan. The earlier price is crossed out."
)
_PRICING_TERMS = " ".join((
    "Prices, model by model",
    "USD per 1 million tokens. The same in Chat, Maple Work and the API.",
    _SALE_NOTICE,
    "Model prices on every plan, in US dollars per one million tokens",
    "Model Input Cached input Output",
    "Cached-input rates apply only to tokens reported as cached.",
    "\u2013 means the standard input price applies.",
    "Automatic model aliases are billed at the rate of the model selected for the request.",
))


# 2026-12-15: the sale ended. This exact footnote is outside the chat
# table and does not qualify either embedding route for encrypted serving.
_REGULAR_TERMS = _PRICING_TERMS.replace(_SALE_NOTICE, "Prices on every plan")
_QWEN_NOTE = " Embeddings (API only, per 1M input tokens): Qwen3 Embedding 0.6B (qwen-embed-text) $0.03"
_NOMIC_NOTE = "; Nomic Embed Text (nomic-embed-text) $0.02 until 15 December 2026."
# 2026-12-23: what the two labels of the Fast row mean. No other row has them.
_PLAN_NOTE = (
    " Max & Max+ models require a Maple Max or Max+ plan. "
    "Experimental models are early releases whose availability and rates may change."
)
_REVIEWED_TERMS = frozenset({
    _PRICING_TERMS, _REGULAR_TERMS, _REGULAR_TERMS + _PLAN_NOTE,
    *(_REGULAR_TERMS + plan + _QWEN_NOTE + end for plan in ("", _PLAN_NOTE) for end in ("", ".", _NOMIC_NOTE)),
})
_PRICE_NAMES = frozenset(display for _, display in _CHAT_MODELS.values())


def _price(text: str) -> int:
    if re.fullmatch(r"\$[0-9]+(?:\.[0-9]{1,6})?", text) is None:
        raise RuntimeError("maple: expected explicit USD/M token price")
    value = int(Decimal(text[1:]) * 1_000_000)
    if value > 10**12:
        raise RuntimeError("maple: token price out of range")
    return value


def _price_tables(soup: BeautifulSoup) -> list[Tag]:
    tables = []
    for table in soup.find_all("table"):
        head = table.find("thead")
        headers = {cell.get_text(" ", strip=True).casefold() for cell in head.find_all("th")} if head else set()
        if _PRICE_HEADERS <= headers:
            tables.append(table)
    return tables


def verify_pricing_page(html: str) -> set[str]:
    """Pin the reviewed pricing section, the page's only table."""
    soup = BeautifulSoup(html, "html.parser")
    for hidden in soup(["script", "style", "noscript", "template"]):
        hidden.decompose()
    tables = _price_tables(soup)
    if len(tables) != 1:
        raise RuntimeError("maple: expected exactly one token price table; review")
    # Any other table, with or without figures, can price or condition a model
    # ("Above one hundred thousand tokens | Double the listed rates"), so the
    # pinned price table must be the only table on the page.
    if len(soup.find_all("table")) != 1:
        raise RuntimeError("maple: unexpected table on the pricing page; review")
    section = tables[0].find_parent("section")
    if section is None:
        raise RuntimeError("maple: pricing section text changed; review")
    seen: set[str] = set()
    for row in tables[0].select("tbody tr"):
        labels = row.find_all("th", recursive=False)
        cells = row.find_all("td", recursive=False)
        name = labels[0].get_text(" ", strip=True) if len(labels) == 1 else ""
        if name not in _PRICE_NAMES or name in seen or len(cells) != 3:
            raise RuntimeError("maple: pricing section text changed; review")
        seen.add(name)
        for cell in cells:
            cell.clear()
            cell.append(_PRICE_CELL)
        if row.get_text(" ", strip=True) != f"{name} {_PRICE_CELL} {_PRICE_CELL} {_PRICE_CELL}":
            raise RuntimeError("maple: pricing section text changed; review")
        row.decompose()
    terms = " ".join(section.get_text(" ", strip=True).split())
    if not seen or terms not in _REVIEWED_TERMS:
        raise RuntimeError("maple: pricing section text changed; review")
    return seen


def _table_states_per_million(table: Tag) -> bool:
    """Its caption, header or lead (the nearest element before the table and
    before each wrapper up to its section) states the per-million unit."""
    texts = [part.get_text(" ", strip=True) for part in (table.find("caption"), table.find("thead")) if part]
    node: Tag | None = table
    while node is not None and node.name not in _UNIT_SCOPE_STOP:
        before = node.find_previous_sibling(True)
        if before is not None:
            texts.append(before.get_text(" ", strip=True))
        node = node.parent
    return any(phrase in text for text in texts for phrase in _USD_PER_M_UNIT_PHRASES)


def parse_prices(html: str, display_name: str = DISPLAY_NAME) -> ModelPrice:
    soup = BeautifulSoup(html, "html.parser")
    # A struck-through "Previously $X" is the superseded rate, not a price
    # in effect; drop it so a cell reads as the single current rate.
    for struck in soup.find_all("s"):
        struck.decompose()
    prices: list[ModelPrice] = []
    for table in soup.find_all("table"):
        head = table.find("thead")
        if head is None:
            continue
        headers = [cell.get_text(" ", strip=True).casefold() for cell in head.find_all("th")]
        if not _PRICE_HEADERS.issubset(headers):
            continue
        if len(headers) != len(_PRICE_HEADERS):
            raise RuntimeError("maple: ambiguous price columns")
        if not _table_states_per_million(table):
            raise RuntimeError("maple: token price currency or unit changed")
        for row in table.find_all("tr"):
            if row.find("td") is None:
                continue
            cells = [cell.get_text(" ", strip=True) for cell in row.find_all(["td", "th"], recursive=False)]
            if len(cells) != len(headers):
                raise RuntimeError("maple: malformed token-price row")
            values = dict(zip(headers, cells, strict=True))
            if values["model"] != display_name:
                continue
            prompt = _price(values["input"])
            cached_text = values["cached input"]
            cached = (prompt if cached_text in {"\u2013Standard input price applies", "\u2013 Standard input price applies"}
                      else _price(cached_text))
            completion = _price(values["output"])
            if not prompt or not completion or cached > prompt:
                raise RuntimeError("maple: invalid token prices")
            prices.append(ModelPrice(prompt, completion, prompt_cached_micro_per_m=cached))
    if len(prices) != 1:
        raise RuntimeError("maple: release-pinned model price missing or duplicated")
    return prices[0]


def parse_context(html: str, native_id: str = NATIVE_ID) -> int:
    contexts: list[int] = []
    for table in BeautifulSoup(html, "html.parser").find_all("table"):
        head = table.find("thead")
        if head is None:
            continue
        headers = [cell.get_text(" ", strip=True).casefold() for cell in head.find_all("th")]
        if not {"model", "context tokens"}.issubset(headers):
            continue
        if len(headers) != len(set(headers)):
            raise RuntimeError("maple: ambiguous capability columns")
        for row in table.find_all("tr"):
            cells = row.find_all("td")
            if not cells:
                continue
            if len(cells) != len(headers):
                raise RuntimeError("maple: malformed capability row")
            values = dict(zip(headers, cells, strict=True))
            codes = [code.get_text(strip=True) for code in values["model"].find_all("code")]
            if native_id not in codes:
                continue
            text = values["context tokens"].get_text(strip=True)
            if codes != [native_id] or re.fullmatch(r"[1-9][0-9]*(?:,[0-9]{3})*", text) is None:
                raise RuntimeError("maple: ambiguous model or context")
            context = int(text.replace(",", ""))
            if not 1024 <= context <= 1_048_576:
                raise RuntimeError("maple: context requires release review")
            contexts.append(context)
    if len(contexts) != 1:
        raise RuntimeError("maple: release-pinned model capability missing or duplicated")
    return contexts[0]


def parse_catalog(html: str) -> dict[str, dict[str, Any]]:
    discovered: dict[str, dict[str, Any]] = {}
    soup = BeautifulSoup(html, "html.parser")
    for table in soup.find_all("table"):
        head = table.find("thead")
        if head is None:
            continue
        headers = [cell.get_text(" ", strip=True).casefold() for cell in head.find_all("th")]
        if not {"model", "context tokens"}.issubset(headers):
            continue
        if len(headers) != len(set(headers)):
            raise RuntimeError("maple: ambiguous capability columns")
        for entry in table.find_all("tr"):
            cells = entry.find_all("td")
            if not cells:
                continue
            if len(cells) != len(headers):
                raise RuntimeError("maple: malformed capability row")
            values = dict(zip(headers, cells, strict=True))
            codes = [code.get_text(strip=True) for code in values["model"].find_all("code")]
            if len(codes) != 1 or codes[0] not in _CHAT_MODELS:
                raise RuntimeError("maple: new or ambiguous model identity requires review")
            native = codes[0]
            canonical, display = _CHAT_MODELS[native]
            if canonical in discovered:
                raise RuntimeError("maple: duplicate model identity")
            row: dict[str, Any] = {
                "id": canonical, "upstream_id": native, "display_name": display,
                "context_length": parse_context(html, native), "model_type": "chat",
                "input_modalities": ["text"], "output_modalities": ["text"],
                "endpoints": ["chat/completions"], "supports_tools": False,
                "supports_reasoning": False, "routable": False,
                "routable_reason": "attested-enclave-qualification-pending",
            }
            # Vendor capabilities are not proof of TR's encrypted adapter or
            # downstream privacy. Advertise only the measured adapter's scope.
            if maple_managed_endpoint(canonical, native, "Credits") and maple_gateway_regions(canonical):
                row["routable"] = canonical not in _PENDING_ENCLAVE_MODELS
                row.pop("routable_reason")
                if not row["routable"]:
                    row["routable_reason"] = "attested-enclave-rollout-pending"
                # Only dedicated workers with encrypted tool handling. Vendor metadata alone is insufficient.
                if native in {MAPLE_ERGO_NATIVE_ID, MAPLE_INKLING_NATIVE_ID, MAPLE_UNCENSORED_1214_NATIVE_ID}:
                    tools = values.get("tool calls")
                    row["supports_tools"] = bool(row["routable"] and tools and tools.get_text(strip=True) == "Yes")
                    row["supported_parameters"] = ["tools", "tool_choice"] if row["supports_tools"] else []
            else:
                flags: dict[str, bool] = {}
                for field in ("thinking", "image input", "tool calls"):
                    value = values[field].get_text(strip=True) if field in values else ""
                    if value not in {"Yes", "No"}:
                        raise RuntimeError("maple: capability requires review")
                    flags[field] = value == "Yes"
                row["supports_tools"] = flags["tool calls"]
                row["supports_reasoning"] = flags["thinking"]
                if flags["image input"]:
                    row["input_modalities"].append("image")
            discovered[canonical] = row
    if not {MODEL_ID, MAPLE_UNCENSORED_1214_MODEL_ID}.intersection(discovered):
        raise RuntimeError("maple: release-pinned model capability missing")
    if any(code.get_text(strip=True) == "nomic-embed-text" for code in soup.find_all("code")):
        # Maple documents an alias, not a versioned weights identity or price.
        discovered["maple/nomic-embed-text"] = {
            "id": "maple/nomic-embed-text", "upstream_id": "nomic-embed-text",
            "display_name": "Nomic Embed Text (Maple)", "model_type": "embedding",
            "input_modalities": ["text"], "output_modalities": ["embeddings"],
            "endpoints": ["embeddings"], "routable": False,
            "routable_reason": "price-and-encrypted-embedding-qualification-pending",
        }
    return discovered


def fetch() -> ProviderPricingResult:
    global _DISCOVERED  # noqa: PLW0603
    _DISCOVERED = {}
    html = fetch_html(PRICING_URL)
    priced_names = verify_pricing_page(html)
    discovered = parse_catalog(fetch_html(MODEL_DOCS_URL))
    inkling = discovered.get(MAPLE_INKLING_MODEL_ID)
    if inkling and inkling["display_name"] not in priced_names and MAPLE_INKLING_MODEL_ID in _retired():
        # Once it is retired, Maple may drop its price before its capability row.
        del discovered[MAPLE_INKLING_MODEL_ID]
    if any(row["model_type"] == "chat" and row["display_name"] not in priced_names
           for row in discovered.values()):
        raise RuntimeError("maple: release-pinned model price missing or duplicated")
    prices = {model: parse_prices(html, row["display_name"])
              for model, row in discovered.items() if row["model_type"] == "chat"}
    _DISCOVERED = discovered
    return ProviderPricingResult(
        slug=SLUG, prices=prices, source="html", fetched_url=PRICING_URL,
        notes=["Published token rates only; no inferred credit minimum or rounding fee. "
               "New model discovery cannot clear encrypted transport, privacy or canary holds."],
    )


_RETIRED = {
    MAPLE_ERGO_MODEL_ID: (MAPLE_ERGO_NATIVE_ID, "2026-12-15"),
    MODEL_ID: (NATIVE_ID, "2026-12-21"),
}


def _retired() -> dict[str, tuple[str, str]]:
    """The models Maple no longer serves, with the native ID and date of each."""
    if not provider_model_retired(SLUG, MAPLE_INKLING_MODEL_ID, MAPLE_INKLING_NATIVE_ID):
        return _RETIRED
    ended = MAPLE_INKLING_UNCENSORED_RETIREMENT_AT.date().isoformat()
    return {**_RETIRED, MAPLE_INKLING_MODEL_ID: (MAPLE_INKLING_NATIVE_ID, ended)}


def _retire_delisted(rows: list[Any]) -> None:
    retired = _retired()
    # Preserve historical tariffs without restoring a different upstream checkpoint.
    for row in rows:
        if not isinstance(row, dict) or row.get("id") not in retired:
            continue
        native, retired_at = retired[row["id"]]
        if row.get("upstream_id") != native:
            continue
        if row.get("routable") is False and row.get("routable_reason") not in {
            UNSERVED_ROUTE_HOLD_REASON, "delisted-upstream",
        }:
            continue
        row.update(routable=False, routable_reason="delisted-upstream")
        row.setdefault("missing_since", retired_at)
        for field in (UNSERVED_ROUTE_HELD_AT_FIELD, UNSERVED_ROUTE_PRIOR_ROUTABLE_FIELD, UNSERVED_ROUTE_PRIOR_REASON_FIELD):
            row.pop(field, None)


def write_provider_manifest(result: ProviderPricingResult) -> list[str]:
    expected_prices = {key for key, row in _DISCOVERED.items() if row["model_type"] == "chat"}
    if result.slug != SLUG or set(result.prices) != expected_prices or not _DISCOVERED:
        raise RuntimeError("maple: fresh reviewed price/capability fetch required")
    retired = _retired()
    holds = {key: row["routable_reason"] for key, row in _DISCOVERED.items()
             if row.get("routable") is False}
    if MANIFEST_PATH.exists():
        for row in json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))["models"]:
            if row.get("routable") is False and row.get("routable_reason") == "provider-canary-failed":
                holds[row["id"]] = "provider-canary-failed"
            elif (row.get("routable") is False and row.get("routable_reason") == UNSERVED_ROUTE_HOLD_REASON
                  and row["id"] not in retired
                  and _DISCOVERED.get(row["id"], {}).get("routable") is True):
                # Only the route-health hold workflow may lift this hold.
                holds[row["id"]] = UNSERVED_ROUTE_HOLD_REASON
    for key in retired:
        holds.setdefault(key, "delisted-upstream")
    return write_discovered_chat_manifest(
        result, manifest_path=MANIFEST_PATH, discovered_rows=_DISCOVERED,
        source_url=MODEL_DOCS_URL, pricing_source_url=PRICING_URL,
        operator_hold_reasons=holds, prepare_rows=_retire_delisted,
    )
