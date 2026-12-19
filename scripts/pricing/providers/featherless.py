"""Featherless current-plan chat catalog with exact authenticated prices."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

import httpx
from bs4 import BeautifulSoup

from scripts.pricing.base import (
    PROVIDER_FETCH_TIMEOUT,
    PROVIDER_FETCH_UA,
    ModelPrice,
    ProviderPricingResult,
    emit_workflow_warning,
    fetch_html,
    fetch_json,
    read_stale_provider_manifest,
)
from scripts.pricing.manifest import hourly_canary_window
from scripts.pricing.openai_catalog import (
    ProviderCanaryRateLimited,
    dollars_per_token_to_micro_per_m,
    openai_model_price,
    positive_int,
)
from scripts.pricing.providers._direct_openai import (
    DirectOpenAIProvider,
    DirectOpenAIProviderSpec,
)

SLUG = "featherless"
BASE_URL = "https://api.featherless.ai/v1"
URL = f"{BASE_URL}/models"
PRICING_URL = "https://featherless.ai/docs/request-pricing-and-credits"
MANIFEST_PATH = (
    Path(__file__).resolve().parents[3] / "src/trusted_router/data/provider_models/featherless.json"
)
MANIFEST_STALE_FALLBACK = True

CURATED_NATIVE_MODELS = (
    "deepseek-ai/DeepSeek-V4.1-Flash",
    "deepseek-ai/DeepSeek-V4.1-Flash-1214",
    "deepseek-ai/DeepSeek-V4-Flash-0731",
    "moonshotai/Kimi-K3",
    "Qwen/Qwen3.8-Flash-Next",
    "zai-org/GLM-5.2",
    "zai-org/GLM-5.3",
    "zai-org/GLM-5.3-Flash",
)

# Featherless serves tens of thousands of community fine-tunes. Only admit
# first-party model publishers we route elsewhere, across the complete listing.
# Recheck committed routes independently of the listing. Required models above
# remain fail-closed; other committed routes use the normal delisting policy.
DISCOVERY_NATIVE_OWNERS = frozenset(
    {
        "deepseek-ai",
        "MiniMaxAI",
        "moonshotai",
        "Qwen",
        "stepfun-ai",
        "XiaomiMiMo",
        "zai-org",
    }
)
DISCOVERY_PAGE_SIZE = 1000
DISCOVERY_EXACT_IDS = frozenset({
    "dphn/Dolphin-Mistral-24B-Venice-Edition",
    "google/gemma-4-E4B-it",
    "microsoft/Phi-4-mini-instruct",
    "mistralai/Mistral-Small-3.1-24B-Instruct-2503",
    "NousResearch/Hermes-4-14B",
    "nvidia/AceMath-7B-Instruct",
    "swiss-ai/Apertus-8B-Instruct-2509",
    "google/gemma-2-27b-it",
    "huihui-ai/Huihui-Qwen3.8-27B-abliterated",
    "inclusionAI/Ling-3.2-air",
    "meta-llama/Meta-Llama-3.1-70B-Instruct",
    "Sao10K/L3-8B-Lunaris-v1",
    "TheDrummer/UnslopNemo-12B-v4.1",
    "tngtech/DeepSeek-TNG-R1T2-Chimera",
})
_MAX_DISCOVERY_PAGES = 128
_PRESERVED_NATIVE_IDS: set[str] = set()
# The plan flag says what we may call, not what is running, and neither status
# field settles it: on December 19, 2026 Qwen3 235B Thinking was "active" and
# "offline" and refused every request, while DeepSeek V3.1, with the same two
# values, answered. So a refresh asks a model either field puts in doubt. A
# refused route is held, not delisted: it keeps its price, is asked again on
# every refresh, and returns on its first answer.
_DOUBTFUL_NATIVE_IDS: set[str] = set()
_UNDEPLOYED_REASON = "provider-not-deployed"
_UNDEPLOYED_CODE = "model_not_deployed"
_DEPLOYMENT_CHECK_LIMIT = 12

# Text instruction families, not every upload or re-quantization by a publisher.
# Use full matches on native IDs; a similarly named community fork is not eligible.
_CHAT_FAMILIES = tuple(re.compile(pattern) for pattern in (
    r"google/(?:gemma(?:-\d+)?-(?:[Ee]?\d+(?:[BbMm])?)(?:-[Aa]\d+[Bb])?|translategemma-\d+b)-it",
    r"microsoft/Phi-[\d.]+-(?:mini|small|medium)(?:-\d+k)?-instruct",
    r"mistralai/Mistral-(?:\d+B-Instruct-v[\d.]+|Small-[\d.]+-\d+B-Instruct-\d{4})",
    r"nvidia/AceMath-[\d.]+B-Instruct",
    r"nvidia/Llama-3\.1-Nemotron-8B-UltraLong-[124]M-Instruct",
    r"ibm-granite/granite-[\d.]+(?:-\d+b|b)-instruct",
    r"upstage/SOLAR-[\d.]+B-Instruct-v[\d.]+",
))

# These families publish their effective prices on model cards, including
# any cache discount. Require an exact match with authenticated token rates.
# Match only the publisher's conversational checkpoints, never arbitrary forks.
_CARD_CHAT_FAMILIES = tuple(re.compile(pattern) for pattern in (
    r"NousResearch/DeepHermes-3-(?:Llama-3-\d+B|Mistral-\d+B)-Preview",
    r"NousResearch/Hermes-2-(?:Pro|Theta)-Llama-3-\d+B",
    r"NousResearch/Hermes-3-Llama-3\.\d+-\d+B",
    r"NousResearch/Hermes-4-70B",
    r"NousResearch/Nous-Hermes-2-Mistral-7B-DPO",
    r"allenai/Llama-3\.1-Tulu-3(?:\.\d+)?-\d+B",
    r"allenai/Llama-3\.1-Tulu-3-(?:8|70)B-(?:DPO|SFT)",
    r"allenai/llama-3-tulu-2-(?:dpo-)?(?:8|70)b",
    r"allenai/tulu-2-(?:dpo-)?\d+b",
    r"allenai/tulu-v2\.5-(?:ppo|dpo)-13b-uf-mean",
    r"arcee-ai/(?:Arcee-Blitz|Arcee-VyLinh|Virtuoso-Medium-v2|Llama-3\.1-SuperNova-Lite)",
    r"microsoft/(?:phi-4|Phi-4-mini-reasoning)",
    # The 14B cards currently round $0.4312/M to $0.431/M.
    r"microsoft/NextCoder-(?:7|32)B",
    r"nvidia/OpenCodeReasoning-Nemotron-1\.1-(?:7|32)B",
    r"nvidia/OpenMath-Nemotron-(?:1\.5|7|32)B",
    r"nvidia/Nemotron-Terminal-(?:8|14|32)B",
    r"nvidia/Nemotron-Cascade-8B",
    r"nvidia/AceInstruct-(?:1\.5|7|72)B",
    r"nvidia/Llama-3\.1-Nemotron-(?:70B-Instruct-HF|Nano-8B-v1)",
    r"TinyLlama/TinyLlama-1\.1B-Chat-v1\.0",
    r"codellama/CodeLlama-(?:7|13)b-Instruct-hf",
    r"abacusai/(?:Llama-3-Smaug-8B|Smaug-Llama-3-70B-Instruct)",
    r"tokyotech-llm/Llama-3(?:\.1)?-Swallow-8B-Instruct-v0\.[15]",
    r"VAGOsolutions/(?:Llama-3(?:\.1)?-SauerkrautLM-8b-Instruct|SauerkrautLM-Nemo-12b-Instruct)",
    r"Skywork/Skywork-SWE-32B",
    r"SeaLLMs/SeaLLMs-v3-(?:1\.5|7)B-Chat",
))


# These four report an empty task list even on authenticated detail reads.
# Only the exact checkpoints passed the native chat and usage canaries.
_EMPTY_TASK_CHAT_CARDS = frozenset({
    "mistralai/Devstral-Small-2505",
    "mistralai/Devstral-Small-2507",
    "mistralai/Magistral-Small-2506",
    "mistralai/Magistral-Small-2507",
})
_REVIEWED_CHAT_CARDS = _EMPTY_TASK_CHAT_CARDS | {
    "HuggingFaceH4/zephyr-7b-beta",
    "Unbabel/Tower-Plus-2B",
    "Unbabel/Tower-Plus-72B",
    "aisingapore/Llama-SEA-LION-v3.5-8B-R",
    "aisingapore/Qwen-SEA-LION-v4-32B-IT",
    "arcee-ai/Arcee-Maestro-7B-Preview",
    "deepcogito/cogito-v1-preview-llama-3B",
    "deepcogito/cogito-v1-preview-llama-8B",
    "microsoft/FrogBoss-32B-2510",
    "nvidia/Llama3-ChatQA-1.5-8B",
    "nvidia/OpenMath2-Llama3.1-8B",
    "sarvamai/sarvam-m",
    "swiss-ai/Apertus-70B-Instruct-2509",
    "tokyotech-llm/Qwen3-Swallow-8B-RL-v0.2",
}


def _uses_chat_card(native: str) -> bool:
    return native in _REVIEWED_CHAT_CARDS or any(pattern.fullmatch(native) for pattern in _CARD_CHAT_FAMILIES)


# Shared serving is 256K; the API currently reports the base model's 1M.
# Full 1M is a separate dedicated offering. Do not raise a lower API limit.
# https://featherless.ai/blog/minimax-m3-1-flash-is-live-on-featherless
_SHARED_CONTEXT_CAPS = {"MiniMaxAI/MiniMax-M3.1-Flash": 262_144}

# These native detail responses omit the cached price from their model cards.
_EXACT_PRICE_CARDS = {
    "Qwen/Qwen1.5-1.8B-Chat",
    "Qwen/Qwen2.5-1.5B",
    "Qwen/Qwen3-4B-SafeRL",
    "XiaomiMiMo/MiMo-V2-Flash",
    "deepseek-ai/DeepSeek-R1-Distill-Qwen-7B",
    "google/gemma-2-27b-it",
    "google/gemma-2b-it",
    "google/gemma-3-1b-it",
    "google/translategemma-27b-it",
    "ibm-granite/granite-7b-instruct",
    "Qwen/Qwen3-0.6B",
    "microsoft/Phi-4-mini-instruct",
    "Qwen/Qwen1.5-0.5B-Chat",
    "Qwen/Qwen2-Math-1.5B-Instruct",
    "Qwen/Qwen2-Math-7B",
    "Qwen/Qwen2.5-Coder-3B-Instruct",
    "Qwen/Qwen2.5-VL-3B-Instruct",
    "dphn/Dolphin-Mistral-24B-Venice-Edition",
    "tngtech/DeepSeek-TNG-R1T2-Chimera",
}


def _card_price(native: str, html: str) -> ModelPrice:
    soup = BeautifulSoup(html, "html.parser")
    heading = soup.find("h1")
    if heading is None or heading.get_text(strip=True) != native:
        raise RuntimeError(f"featherless: wrong price card for {native}")
    labels = soup.find_all(string=lambda text: isinstance(text, str) and text.strip() == "Pricing:")
    if len(labels) != 1 or labels[0].parent is None or labels[0].parent.parent is None:
        raise RuntimeError(f"featherless: missing or ambiguous price card for {native}")
    label = labels[0].parent.parent.get_text(" ", strip=True)
    usd = r"(\$[0-9]+(?:\.[0-9]+)?)"
    match = re.fullmatch(rf"Pricing:\s*Input {usd} / (?:Cached {usd} / )?Output {usd}", label)
    if not match:
        raise RuntimeError(f"featherless: malformed price card for {native}")
    prompt, completion = _table_price(match[1]), _table_price(match[3])
    if match[2] is None:
        if native in _EXACT_PRICE_CARDS:
            raise RuntimeError(f"featherless: missing cache price for {native}")
        return ModelPrice(prompt, completion)
    cached = _table_price(match[2])
    if cached > prompt:
        raise RuntimeError(f"featherless: invalid cache price for {native}")
    return ModelPrice(prompt, completion, prompt_cached_micro_per_m=cached)


def _priced_chat_family(native_id: str, row: dict[str, Any]) -> bool:
    if _uses_chat_card(native_id):
        # The paginated inventory can omit tasks; reject explicit non-chat listings.
        tasks = row.get("tasks")
        if tasks == [] and native_id in _EMPTY_TASK_CHAT_CARDS:
            tasks = None
        if tasks is not None and (not isinstance(tasks, list) or "conversational" not in tasks):
            return False
    elif not any(pattern.fullmatch(native_id) for pattern in _CHAT_FAMILIES):
        return False
    pricing = row.get("pricing")
    if not isinstance(pricing, dict) or positive_int(row.get("context_length")) is None:
        return False
    # Featherless's input/output fields are USD per MILLION, not USD/token.
    return all((dollars_per_token_to_micro_per_m(pricing.get(k)) or 0) > 0
               for k in ("prompt", "completion"))


def _is_discovery_candidate(row: dict[str, Any]) -> bool:
    native_id = row.get("id")
    features = row.get("features")
    if isinstance(features, dict) and features.get("audio_output") is True:
        return False
    if isinstance(native_id, str) and re.fullmatch(r"Qwen/Qwen3-[\d.]+B-MLX-bf16", native_id):
        return False
    return (
        isinstance(native_id, str)
        and (
            native_id.partition("/")[0] in DISCOVERY_NATIVE_OWNERS
            or native_id in DISCOVERY_EXACT_IDS
            or _priced_chat_family(native_id, row)
        )
        and row.get("available_on_current_plan") is True
    )


def _manifest_rows() -> list[dict[str, Any]]:
    if not CATALOG.manifest_path.exists():
        return []
    raw = json.loads(CATALOG.manifest_path.read_text(encoding="utf-8"))
    rows = raw.get("models") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        raise RuntimeError("featherless: committed manifest has no models list")
    if not all(isinstance(row, dict) for row in rows):
        raise RuntimeError("featherless: invalid committed model row")
    return rows


def _committed_native_models() -> list[str]:
    native_ids = []
    for row in _manifest_rows():
        if row.get("routable") is False and row.get("routable_reason") != _UNDEPLOYED_REASON:
            continue
        native_id = row.get("upstream_id")
        if not isinstance(native_id, str) or not native_id.strip():
            raise RuntimeError("featherless: routable committed model has no upstream id")
        native_ids.append(native_id)
    return native_ids


def active_plan_pages(api_key: str) -> Iterator[tuple[int, list[dict[str, Any]]]]:
    """Walk the authenticated active inventory without enabling automatic routing."""
    expected_shape: tuple[int, int] | None = None
    for page in range(1, _MAX_DISCOVERY_PAGES + 1):
        query = urlencode({
            "available_on_current_plan": "true",
            "status": "active",
            "sort": "-hf_created_at",
            "page": str(page),
            "per_page": str(DISCOVERY_PAGE_SIZE),
        })
        listing = fetch_json(
            f"{URL}?{query}", extra_headers={"Authorization": f"Bearer {api_key}"},
            follow_redirects=False,
        )
        if not isinstance(listing, dict) or not isinstance(listing.get("data"), list):
            raise RuntimeError("featherless: invalid paginated model catalog")
        meta = listing.get("pagination")
        if not isinstance(meta, dict) or not all(
            type(meta.get(field)) is int and meta[field] > 0
            for field in ("current_page", "total_pages", "total_items", "per_page")
        ):
            raise RuntimeError("featherless: missing or invalid pagination metadata")
        total, size, pages = meta["total_items"], meta["per_page"], meta["total_pages"]
        if (meta["current_page"] != page or pages != (total + size - 1) // size
                or not page <= pages <= _MAX_DISCOVERY_PAGES or size > DISCOVERY_PAGE_SIZE
                or (expected_shape is not None and (pages, size) != expected_shape)
                or not 0 < len(listing["data"]) <= size):
            raise RuntimeError("featherless: inconsistent or oversized catalog pagination")
        expected_shape = (pages, size)
        yield total, listing["data"]
        # Some intermediate pages are shorter than per_page.
        if page == pages:
            return
    raise RuntimeError("featherless: incomplete paginated model catalog")


def _listed_candidates(api_key: str) -> dict[str, dict[str, Any]]:
    candidates: dict[str, dict[str, Any]] = {}
    seen: set[str] = set()
    for _, rows in active_plan_pages(api_key):
        before = len(seen)
        for row in rows:
            native_id = row.get("id") if isinstance(row, dict) else None
            if not isinstance(native_id, str) or not native_id:
                raise RuntimeError("featherless: missing paginated model id")
            eligible = _is_discovery_candidate(row)
            if native_id in seen:
                if (native_id in candidates) != eligible or (eligible and candidates[native_id] != row):
                    raise RuntimeError("featherless: conflicting duplicate paginated model")
                continue
            seen.add(native_id)
            if eligible:
                candidates[native_id] = row
        if len(seen) == before:
            raise RuntimeError("featherless: catalog page made no progress")
    return candidates


def _load_rows(api_key: str) -> list[dict[str, Any]]:
    _PRESERVED_NATIVE_IDS.clear()
    _DOUBTFUL_NATIVE_IDS.clear()
    held = {row.get("upstream_id") for row in _held_rows()}
    # Hourly pricing only needs qualified routes. The weekly community
    # directory runs separately and cannot promote routes into this catalog.
    rows_by_id = _listed_candidates(api_key) if os.getenv("TR_FEATHERLESS_DISCOVER") == "1" else {}
    for native_id in dict.fromkeys((*CURATED_NATIVE_MODELS, *_committed_native_models())):
        try:
            payload = fetch_json(
                f"{URL}/{quote(native_id, safe='')}",
                extra_headers={"Authorization": f"Bearer {api_key}"},
                follow_redirects=False,
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404 or native_id in CURATED_NATIVE_MODELS:
                raise
            rows_by_id.pop(native_id, None)
            continue
        if not isinstance(payload, dict):
            raise RuntimeError(f"featherless: invalid model detail for {native_id}")
        available = payload.get("available_on_current_plan")
        if _deployment_is_doubtful(payload):
            _DOUBTFUL_NATIVE_IDS.add(native_id)
        # A held route is off sale already, so its plan flag decides nothing:
        # the model is asked below, and stays held until it answers.
        if available is not True and native_id not in held:
            if native_id in CURATED_NATIVE_MODELS:
                raise RuntimeError(f"featherless: {native_id} is not available on current plan")
            if available is not False:
                _PRESERVED_NATIVE_IDS.add(native_id)
                emit_workflow_warning(
                    f"featherless: malformed availability for {native_id}; "
                    "keeping committed prices and routability for this run"
                )
            # A fresh detail supersedes a stale listing. The shared writer
            # counts only explicit false/404 as a miss; fetch restores rows
            # whose availability is unknown before the writer sees them.
            rows_by_id.pop(native_id, None)
            continue
        rows_by_id[native_id] = payload
    return list(rows_by_id.values())


def _table_price(text: str) -> int:
    match = re.fullmatch(r"\$([0-9]+(?:\.[0-9]+)?)(?:\s*/\s*1M\s+tok(?:ens)?)?", text)
    if match is None:
        raise RuntimeError(f"featherless: invalid token price {text!r}")
    value = dollars_per_token_to_micro_per_m(Decimal(match[1]) / Decimal(1_000_000))
    assert value is not None
    return value


def _published_prices(html: str) -> tuple[dict[str, ModelPrice], dict[str, ModelPrice]]:
    """Read named columns; exact model overrides take precedence over class rates."""
    classes: dict[str, ModelPrice] = {}
    models: dict[str, ModelPrice] = {}
    tables = BeautifulSoup(html, "html.parser").find_all("table")
    if not tables:
        # The docs now defer effective prices to model pages (2026-10-11).
        # Without published cache rates, use only the authenticated API prices.
        # Do not treat existing tables with missing/changed columns as absent.
        emit_workflow_warning(
            "featherless: no published cache prices (pricing page has no tables); "
            "using authenticated API prices without an inferred cache discount"
        )
        return classes, models
    seen_tables: set[str] = set()
    required = {"model class", "input", "cached input / 1m tokens", "output / 1m tokens"}
    for table in tables:
        headers = [
            " ".join(cell.get_text(" ", strip=True).casefold().split())
            for cell in table.find_all("th")
        ]
        if not required <= set(headers):
            continue
        key = "model" if "model" in headers else "model class"
        target = models if key == "model" else classes
        seen_tables.add(key)
        for tr in table.find_all("tr"):
            cells = tr.find_all("td")
            if not cells:
                continue
            if len(cells) != len(headers):
                raise RuntimeError("featherless: malformed cache price table row")
            row = dict(
                zip(headers, (cell.get_text(" ", strip=True) for cell in cells), strict=True)
            )
            if "chars" in row["input"] or row["output / 1m tokens"] == "n/a":
                continue
            cached_text = row["cached input / 1m tokens"]
            cached = None if cached_text == "-" else _table_price(cached_text)
            price = ModelPrice(
                _table_price(row["input"]),
                _table_price(row["output / 1m tokens"]),
                prompt_cached_micro_per_m=cached,
            )
            if cached is not None and cached > price.prompt_micro_per_m:
                raise RuntimeError(f"featherless: cache price exceeds input price for {row[key]}")
            if row[key] in target and target[row[key]] != price:
                raise RuntimeError(f"featherless: conflicting published prices for {row[key]}")
            target[row[key]] = price
    if seen_tables != {"model", "model class"} or not classes:
        raise RuntimeError("featherless: missing class/model cache price tables")
    return classes, models


def _normalize_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    tables = None
    normalized: list[dict[str, Any]] = []
    for source in rows:
        row = dict(source)
        cap = _SHARED_CONTEXT_CAPS.get(str(source.get("id")))
        if cap is not None:
            row["context_length"] = min(positive_int(source.get("context_length")) or cap, cap)
        features = source.get("features")
        row["supported_features"] = (
            ["tools"] if isinstance(features, dict) and features.get("tool_use") is True else []
        )
        # Model detail can advertise image-text-to-text while the legacy
        # vision_supported flag still says false (V4.1 Flash, verified live).
        tasks = source.get("tasks")
        if isinstance(tasks, list) and "image-text-to-text" in tasks:
            modalities = source.get("input_modalities")
            row["input_modalities"] = list(
                dict.fromkeys(["text", *(modalities if isinstance(modalities, list) else []), "image"])
            )
        normalized.append(row)
        if not isinstance(source.get("pricing"), dict):
            continue
        # The API's prompt/completion are USD/token; input/output are USD/M.
        # Keep the authenticated rates, and preserve explicit numeric zeroes.
        pricing = {
            key: str(value) if value is not None else None
            for key, value in source["pricing"].items()
        }
        if pricing.get("prompt") is None or pricing.get("completion") is None:
            raise RuntimeError(f"featherless: missing per-token API prices for {row.get('id')}")
        row["pricing"] = pricing
        current = openai_model_price(row)
        if current is None:
            raise RuntimeError(f"featherless: invalid API prices for {row.get('id')}")
        cache_rates = {
            dollars_per_token_to_micro_per_m(pricing[key])
            for key in ("input_cache_read", "input_cache_reads", "cache_read")
            if pricing.get(key) is not None
        }
        if cache_rates:
            cached = current.tiers[0].prompt_cached_micro_per_m
            if cached is None or cache_rates != {cached} or cached > current.prompt_micro_per_m:
                raise RuntimeError(f"featherless: invalid API cache price for {row.get('id')}")
            continue
        native = str(row["id"])
        if native in _EXACT_PRICE_CARDS or _uses_chat_card(native):
            published = _card_price(native, fetch_html(f"https://featherless.ai/models/{native}"))
        else:
            if tables is None:
                tables = _published_prices(fetch_html(PRICING_URL))
            classes, models = tables
            published = models.get(native, classes.get(str(row.get("model_class"))))
            if published is None or published.tiers[0].prompt_cached_micro_per_m is None:
                continue
        if (current.prompt_micro_per_m, current.completion_micro_per_m) != (
            published.prompt_micro_per_m,
            published.completion_micro_per_m,
        ):
            raise RuntimeError(
                f"featherless: authenticated/published price mismatch for {row.get('id')}"
            )
        cached = published.tiers[0].prompt_cached_micro_per_m
        if cached is not None:
            pricing["input_cache_read"] = str(Decimal(cached) / Decimal(1_000_000_000_000))
    return normalized


CATALOG = DirectOpenAIProvider(
    DirectOpenAIProviderSpec(
        slug=SLUG,
        base_url=BASE_URL,
        api_key_env="FEATHERLESS_API_KEY",
        explicit_model_map={
            "dphn/Dolphin-Mistral-24B-Venice-Edition": "cognitivecomputations/dolphin-mistral-24b-venice-edition",
            "meta-llama/Meta-Llama-3.1-70B-Instruct": "meta-llama/llama-3.1-70b-instruct",
            "Sao10K/L3-8B-Lunaris-v1": "sao10k/l3-lunaris-8b",
            "TheDrummer/UnslopNemo-12B-v4.1": "thedrummer/unslopnemo-12b",
            "tngtech/DeepSeek-TNG-R1T2-Chimera": "tngtech/deepseek-r1t2-chimera",
        },
        expected_models=(
            "deepseek/deepseek-v4.1-flash",
            "deepseek/deepseek-v4.1-flash-1214",
            "deepseek/deepseek-v4-flash-0731",
            "moonshotai/kimi-k3",
            "qwen/qwen3.8-flash-next",
            "z-ai/glm-5.2",
            "z-ai/glm-5.3",
            "z-ai/glm-5.3-flash",
        ),
        catalog_url=URL,
        catalog_loader=_load_rows,
        normalize_rows=_normalize_rows,
        pricing_source_url=PRICING_URL,
        canary_max_tokens=32,
        canary_model_max_tokens={
            "tngtech/deepseek-r1t2-chimera": 256,
            "qwen/qwen3-0.6b": 160,
            "nousresearch/deephermes-3-mistral-24b-preview": 256,
            "microsoft/phi-4-mini-reasoning": 512,
            "nvidia/nemotron-terminal-32b": 256,
            "nvidia/nemotron-terminal-14b": 256,
            "nvidia/nemotron-terminal-8b": 256,
            "nvidia/nemotron-cascade-8b": 256,
            "nvidia/opencodereasoning-nemotron-1.1-32b": 256,
            "nvidia/openmath-nemotron-1.5b": 256,
            "aisingapore/llama-sea-lion-v3.5-8b-r": 192,
            "deepcogito/cogito-v1-preview-llama-3b": 192,
            "deepcogito/cogito-v1-preview-llama-8b": 192,
            "mistralai/magistral-small-2506": 192,
            "mistralai/magistral-small-2507": 192,
            "nvidia/openmath2-llama3.1-8b": 192,
            "sarvamai/sarvam-m": 192,
            "tokyotech-llm/qwen3-swallow-8b-rl-v0.2": 192,
        },
        canary_require_message=True,
        canary_require_usage=True,
        canary_require_model_match=True,
        canary_batch_limit=12,
        # https://featherless.ai/docs/api-reference-error-codes
        canary_model_busy_code="capacity_exhausted",
        canary_require_visible_content=True,
    ),
    manifest_path=MANIFEST_PATH,
)
UPSTREAM_ID_MAP = CATALOG.upstream_id_map
write_provider_manifest = CATALOG.write_provider_manifest


def fetch() -> ProviderPricingResult:
    result = CATALOG.fetch()
    if _PRESERVED_NATIVE_IDS:
        committed, error = read_stale_provider_manifest(
            slug=SLUG, manifest_path=CATALOG.manifest_path, include_in_price_index=True,
        )
        if committed is None:
            raise RuntimeError(f"featherless: cannot preserve committed prices: {error}")
        rows = json.loads(CATALOG.manifest_path.read_text(encoding="utf-8"))["models"]
        for row in rows:
            if row.get("upstream_id") in _PRESERVED_NATIVE_IDS:
                model_id = row["id"]
                result.prices[model_id] = committed.prices[model_id]
                CATALOG.discovered_rows[model_id] = dict(row)
                CATALOG.upstream_id_map[model_id] = row["upstream_id"]
    _apply_deployment_holds(CATALOG.discovered_rows)
    return result


def _held_rows() -> list[dict[str, Any]]:
    return [row for row in _manifest_rows() if row.get("routable_reason") == _UNDEPLOYED_REASON]


def _deployment_is_doubtful(detail: dict[str, Any]) -> bool:
    availability = detail.get("availability")
    tier = availability.get("tier") if isinstance(availability, dict) else None
    return detail.get("status") not in (None, "active") or tier not in (None, "warm")


def _is_deployed(api_key: str, native_id: str) -> bool | None:
    """Ask for one token. None: the answer, such as a timeout, settles nothing."""
    try:
        response = httpx.post(
            f"{BASE_URL}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "User-Agent": PROVIDER_FETCH_UA},
            json={"model": native_id, "messages": [{"role": "user", "content": "Reply PONG"}],
                  "max_tokens": 1, "stream": False},
            timeout=PROVIDER_FETCH_TIMEOUT,
        )
        if response.status_code == 200:
            return True
        payload = response.json()
    except (httpx.HTTPError, ValueError):
        return None
    error = payload.get("error") if isinstance(payload, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    if response.status_code == 429 and code != CATALOG.spec.canary_model_busy_code:
        raise ProviderCanaryRateLimited(code if isinstance(code, str) else None)
    return False if code == _UNDEPLOYED_CODE else None


def _apply_deployment_holds(discovered: dict[str, dict[str, Any]]) -> None:
    held = {row["id"] for row in _held_rows()} & discovered.keys()
    on_sale = {row["id"] for row in _manifest_rows() if row.get("routable") is not False}
    doubtful = {
        model_id for model_id in on_sale & discovered.keys()
        if discovered[model_id].get("upstream_id") in _DOUBTFUL_NATIVE_IDS
    }
    asked = hourly_canary_window(held | doubtful, limit=_DEPLOYMENT_CHECK_LIMIT)
    api_key = CATALOG._api_key() or ""
    for model_id in asked:
        row = discovered[model_id]
        try:
            deployed = _is_deployed(api_key, row["upstream_id"])
        except ProviderCanaryRateLimited:
            break  # the account is throttled, not this model
        if deployed is False:
            row.update(routable=False, routable_reason=_UNDEPLOYED_REASON)
        elif deployed and model_id in held:
            # The writer keeps a committed hold unless told the route is healthy.
            row.pop("routable_reason", None)
            row["routable"] = True
