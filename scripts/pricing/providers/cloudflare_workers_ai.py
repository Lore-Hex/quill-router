"""Cloudflare Workers AI catalog and provider-native pricing refresh."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Collection
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

import httpx
from bs4 import BeautifulSoup

from scripts.pricing.base import (
    PROVIDER_FETCH_TIMEOUT,
    PROVIDER_FETCH_TRANSPORT_RETRIES,
    PROVIDER_FETCH_UA,
    ModelPrice,
    ProviderPricingResult,
    fetch_html,
    validate,
)
from scripts.pricing.catalog_pages import collect_catalog
from scripts.pricing.manifest import (
    apply_canary_results,
    published_prices,
    write_discovered_chat_manifest,
)
from scripts.pricing.model_ids import remember_upstream_id
from scripts.pricing.openai_catalog import probe_openai_chat
from trusted_router import refreshed_data
from trusted_router.provider_contracts import (
    CLOUDFLARE_CLAIRIC_MODELS,
    THIRD_PARTY_PASSTHROUGH_HOLD_REASON,
    provider_model_operator_held,
)
from trusted_router.provider_manifest_policy import provider_manifest_row_price_is_valid
from trusted_router.unserved_route_hold_plan import lift_expired_unserved_holds

SLUG = "cloudflare-workers-ai"
ACCOUNT_API = "https://api.cloudflare.com/client/v4/accounts/{account_id}"
PRICE_TABLE = "https://developers.cloudflare.com/workers-ai/platform/pricing/"
_TABLE_CHAT = frozenset({
    "@cf/ibm-granite/granite-4.0-h-micro",
    "@cf/daily-co/phonellm-mini-alpha-2",
})
MANIFEST_PATH = refreshed_data.PROVIDER_MODELS / "cloudflare-workers-ai.json"
EXPECTED_MODELS = ["moonshotai/kimi-k2.7-code"]
CLAIRIC_MODEL = "cloudflare/clairic"
CLAIRIC_UPSTREAM = "@cf/cloudflare/clairic"
CLEF_MODELS = {
    "cloudflare/clef-2": "Cloudflare Clef 2",
    "cloudflare/clef": "Cloudflare Clef",
    "cloudflare/clef-omni": "Cloudflare Clef Omni",
}
CLEF_PROBE = {"state": "The light is on.", "questions": {
    "on": {"type": "noul", "instructions": "Is the light on?"},
}}
_NATIVE_HEADERS = {
    "cf-aig-gateway-id": "default", "cf-aig-collect-log": "false",
    "cf-aig-collect-log-payload": "false", "cf-aig-skip-cache": "true",
}
CLAIRIC_PROBE = {
    "model": "clairic",
    "state": "Invoice INV-2291: total USD 1080.",
    "fields": {"invoice_number": {"type": "text"}, "total": {"type": "number"}},
}


def _clairic_row(model_id: str) -> dict[str, Any]:
    name = model_id.removeprefix("cloudflare/")
    return {
        "display_name": "Cloudflare Clairic" if model_id == CLAIRIC_MODEL else "Cloudflare Clairic Flash",
        "model_type": "chat",
        "endpoints": ["chat/completions"],
        # The adapter accepts images inside native task JSON, not OpenAI image
        # blocks. Do not advertise generic multimodal chat or token streaming.
        "input_modalities": ["text"],
        "output_modalities": ["text"],
        "supported_features": ["chat", "completion"],
        "supported_sampling_parameters": [],
        "documentation": {
            "description": "Preview typed extraction model: extract, compute, estimate or forecast values. Input-only billing, with confidence scores and distributions. Not a conversational model. Weights are not yet public.",
            "input_format": f"POST /v1/chat/completions with {model_id}. Put native task JSON in exactly one user message: state, fields, and optionally reference_date, options and embedded images (PNG/JPEG/WebP, up to 4). Field types: text, number, date, time, datetime, duration, list, estimate, forecast. No tools, response_format or chat history. Native schema: https://developers.cloudflare.com/workers-ai/models/{name}/",
            "output_format": "JSON in choices[0].message.content: answers, confidence/probability metadata, truncated and native usage. Streaming delivers the completed extraction as one result. prompt_tokens is the provider's billable input_tokens across all passes; completion_tokens is zero. A null value means insufficient evidence. Check truncated before relying on the result.",
            "example_input": json.dumps({key: value for key, value in CLAIRIC_PROBE.items() if key != "model"}),
            "example_output": json.dumps({"answers": {"invoice_number": {"type": "text", "value": "INV-2291", "confidence": 0.99}, "total": {"type": "number", "value": 1080, "confidence": 0.99}}, "truncated": False}),
        },
    }


def _clairic_canary(client: httpx.Client, base_url: str, model_id: str) -> bool:
    if model_id not in CLOUDFLARE_CLAIRIC_MODELS:
        return False
    native = model_id.removeprefix("cloudflare/")
    upstream = "@cf/" + model_id
    try:
        response = client.post(
            base_url + "/ai/run/" + upstream,
            headers=_NATIVE_HEADERS,
            json={**CLAIRIC_PROBE, "model": native},
        )
        response.raise_for_status()
        payload = response.json()
        result = payload["result"]
        usage = result["usage"]
        return (
            payload.get("success") is True
            and result.get("truncated") is False
            and result.get("model") in {native, upstream}
            and result["answers"]["invoice_number"]["value"] == "INV-2291"
            and result["answers"]["total"]["value"] == 1080
            and type(usage.get("input_tokens")) is int
            and 0 < usage["input_tokens"] <= 1 << 31
            and type(usage.get("output_tokens")) is int
            and 0 <= usage["output_tokens"] <= 1 << 31
            and (model_id == "cloudflare/clairic-flash" or usage["output_tokens"] == 0)
        )
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        return False


def _clef_canary(client: httpx.Client, base_url: str, model_id: str) -> bool:
    if model_id not in CLEF_MODELS:
        return False
    native = model_id.removeprefix("cloudflare/")
    try:
        response = client.post(base_url + "/ai/run/@cf/" + model_id, headers=_NATIVE_HEADERS,
                               json={"model": native, **CLEF_PROBE})
        response.raise_for_status()
        payload = response.json()
        result = payload["result"]
        usage, answers = result["usage"], result["answers"]
        answer = answers["on"]
        return (
            payload.get("success") is True and not payload.get("errors") and result.get("model") == native
            and set(answers) == {"on"} and answer["type"] == "noul" and type(answer["noul"]) in (float, int)
            and 0.5 < answer["noul"] <= 1 and type(usage["input_tokens"]) is int and 0 < usage["input_tokens"] <= 65_536
            and type(usage["output_tokens"]) is int and usage["output_tokens"] == 0
        )
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        return False


def _clef_row(model_id: str) -> dict[str, Any]:
    return {
        "display_name": CLEF_MODELS[model_id], "model_type": "decision", "endpoints": ["decide"],
        "input_modalities": ["text"], "output_modalities": ["decision"],
        "supported_features": [], "supported_sampling_parameters": [],
        "documentation": {
            "description": "Cloudflare-hosted model for typed decisions, not open-ended chat.",
            "input_format": "POST /v1/decide with text or JSON state and 1-64 boolean, choice or score questions. This route does not accept images.",
            "output_format": "Typed answers and probabilities. Only reported input tokens are billed.",
            "example_input": json.dumps({"model": model_id, **CLEF_PROBE}),
        },
    }

# Kimi K3 was published in the Workers AI dashboard before it appeared in the
# account model-search feed. Keep this narrow bridge until discovery returns it.
_EARLY_ACCESS_MODELS: dict[str, dict[str, Any]] = {
    "moonshotai/kimi-k3": {
        "id": "moonshotai/kimi-k3",
        "upstream_id": "moonshotai/kimi-k3",
        "display_name": "Kimi K3",
        "context_length": 1_048_576,
        "input_modalities": ["text", "image"],
        "output_modalities": ["text"],
        "supported_features": ["reasoning", "streaming", "tools", "vision"],
    }
}
_EARLY_ACCESS_PRICES = {
    "moonshotai/kimi-k3": ModelPrice(
        prompt_micro_per_m=3_000_000,
        completion_micro_per_m=15_000_000,
        prompt_cached_micro_per_m=300_000,
    )
}

UPSTREAM_ID_MAP: dict[str, str] = {}
_DISCOVERED_MANIFEST_ROWS: dict[str, dict[str, Any]] = {}


def _canonical_model_id(native_id: str) -> str:
    model_id = native_id.removeprefix("@cf/")
    replacements = {
        "deepseek-ai/": "deepseek/",
        "meta/": "meta-llama/",
        "mistral/": "mistralai/",
        "zai-org/": "z-ai/",
    }
    for source, target in replacements.items():
        if model_id.startswith(source):
            return target + model_id.removeprefix(source).lower()
    author, separator, slug = model_id.partition("/")
    return f"{author.lower()}{separator}{slug.lower()}"


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = int(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _properties(source: dict[str, Any]) -> dict[str, Any]:
    raw = source.get("properties")
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, list):
        return {}
    result: dict[str, Any] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = item.get("property_id") or item.get("name") or item.get("id")
        if isinstance(name, str):
            result[name.lower()] = item.get("value")
    return result


def _micro_per_m(value: object) -> int | None:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not amount.is_finite() or amount < 0:
        return None
    return int((amount * Decimal("1000000")).to_integral_value(ROUND_HALF_UP))


def _table_chat_prices(html: str) -> dict[str, ModelPrice]:
    """Match exact native names and the USD column, never neuron counts or partial rates."""
    prices: dict[str, ModelPrice] = {}
    seen: set[str] = set()
    for tr in BeautifulSoup(html, "html.parser").select("tr"):
        cells = tr.find_all("td", recursive=False)
        if not cells or (native := cells[0].get_text(strip=True)) not in _TABLE_CHAT:
            continue
        if native in seen:
            prices.pop(native, None)
            continue
        seen.add(native)
        if len(cells) < 2:
            continue
        match = re.fullmatch(
            r"\$(\d+(?:\.\d{1,6})?) per M input tokens\s+\$(\d+(?:\.\d{1,6})?) per M output tokens",
            cells[1].get_text(" ", strip=True),
        )
        if match:
            prompt, output = map(_micro_per_m, match.groups())
            if prompt and output:
                prices[native] = ModelPrice(prompt, output)
    return prices


def _price_amount(item: dict[str, Any]) -> int | None:
    for key in ("price", "amount", "value"):
        if key in item:
            return _micro_per_m(item[key])
    return None


# All the price units that Cloudflare's text models have. Some rows left "per M" out.
_TOKEN_UNITS = {
    f"{per}{tokens}": axis
    for per in ("per m ", "")
    for tokens, axis in (("input tokens", "input"), ("cached input tokens", "cached"), ("output tokens", "output"))
}


def _model_price(properties: dict[str, Any], *, input_only: bool = False, table_chat: bool = False) -> ModelPrice | None:
    if table_chat and "price" in properties and "pricing" in properties:
        return None
    raw = properties.get("price") or properties.get("pricing")
    if isinstance(raw, dict):
        raw = raw.get("items") or raw.get("prices") or raw.get("value")
    if not isinstance(raw, list):
        return None
    amounts: dict[str, int] = {}
    units: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            if table_chat:
                return None
            continue
        unit = str(item.get("unit") or item.get("name") or "").lower()
        axis = _TOKEN_UNITS.get(unit)
        if axis is None:
            # A charge that we do not bill, or a price for other than a million
            # tokens. Looking only for the words "input" and "output" let such
            # an item replace the token price before it.
            return None
        if (table_chat or input_only) and not unit.startswith("per m "):
            return None
        if table_chat and unit in units:
            return None
        units.add(unit)
        if item.get("currency", "USD") != "USD":
            return None
        amount = _price_amount(item)
        if amount is None:
            if table_chat:
                return None
            continue
        if amounts.get(axis, amount) != amount or (input_only and axis in amounts):
            # Two prices for the same tokens: neither is known to be ours.
            return None
        amounts[axis] = amount
    prompt, cached, completion = (amounts.get(axis) for axis in ("input", "cached", "output"))
    if input_only:
        # Only reviewed native task adapters have this contract. Omission for an
        # ordinary chat model is NOT evidence that output is free.
        if completion not in (None, 0) or cached is not None or not prompt:
            return None
        completion = 0
    if prompt is None or completion is None:
        return None
    if table_chat and (not prompt or not completion or (cached is not None and cached > prompt)):
        return None
    return ModelPrice(
        prompt_micro_per_m=prompt,
        completion_micro_per_m=completion,
        prompt_cached_micro_per_m=cached,
    )


# How many of our models may be missing from the account's list at once.
_MAX_MISSING = 3


def _account_catalog(client: httpx.Client, url: str) -> tuple[dict[str, Any], dict[str, str]]:
    """The account's list, and the models we list that a short one leaves out
    (the native name by model)."""
    first = client.get(url)
    first.raise_for_status()
    payload = first.json()
    info = payload.get("result_info") or {}
    rows = payload.get("result")
    total = info.get("total_count")
    if not (isinstance(rows, list) and type(total) is int and 0 < len(rows) < 100 and total > len(rows)):
        combined, _ = collect_catalog(url, first, lambda target: client.get(target, follow_redirects=False))
        if not isinstance(combined, dict):
            raise ValueError("cloudflare: invalid model catalog")
        return combined, {}

    # Workers AI reports a global total even for task-filtered account results.
    # Only accept a short first page if both queries terminate, agree on every
    # text model and tariff, and at most a few of our models are missing.
    def page(response: httpx.Response, number: int) -> list[dict[str, Any]]:
        response.raise_for_status()
        data = response.json()
        meta, batch = data["result_info"], data["result"]
        # Any word of a next page, wherever it stands, ends the exception.
        if (response.status_code != 200 or "next" in response.headers.get("link", "").lower()
                or not data.keys() <= {"result", "result_info", "success", "errors", "messages"}
                or data.get("success") is not True or data.get("errors")
                or not isinstance(batch, list) or len(batch) >= 100
                or meta != {"page": number, "per_page": 100, "total_count": total, "count": len(batch)}
                or not all(isinstance(r["name"], str) for r in batch)
                or len({r["name"] for r in batch}) != len(batch)
                or len({r["id"] for r in batch}) != len(batch)):
            raise ValueError("cloudflare: invalid short account page")
        return batch

    scoped = url + "&task=Text+Generation"
    all_rows = page(first, 1)
    text_rows = page(client.get(scoped), 1)
    if page(client.get(url + "&page=2"), 2) or page(client.get(scoped + "&page=2"), 2):
        raise ValueError("cloudflare: unexpected rows after short page")
    def text(value: object) -> str:  # To Python, true is 1.
        return json.dumps(value, sort_keys=True)

    def fields(row: dict[str, Any]) -> str:
        """Every field that fetch() reads. Of a property stated twice it reads
        the last, and the other one counts too."""
        properties = row.get("properties")
        return text([row["id"], row["task"]["name"], row.get("context_window"), _properties(row),
                     sorted(map(text, properties)) if isinstance(properties, list) else properties])

    stated = {id(r): fields(r) for r in (*all_rows, *text_rows)}
    full = {r["name"]: stated[id(r)] for r in all_rows if r["task"]["name"] == "Text Generation"}
    filtered = {r["name"]: stated[id(r)] for r in text_rows}
    ours = {r["upstream_id"]: r for r in json.loads(MANIFEST_PATH.read_text())["models"]
            if r["id"] not in _EARLY_ACCESS_MODELS}

    def odd(what: str, names: Collection[str]) -> ValueError:
        # Name them: "could not be reconciled" alone said nothing for 14 hours.
        # But only ours, as the log is public and the account may have others.
        named = sorted(ours.keys() & names)
        return ValueError(f"cloudflare: {what}: {', '.join(named[:5]) or 'none of ours'} ({len(names)} in all)")

    if full != filtered:
        raise odd("the two account queries disagree", {
            name for name in full.keys() | filtered.keys() if full.get(name) != filtered.get(name)})
    missing = ours.keys() - full.keys()
    offered = {_canonical_model_id(str(r["name"]).lower()) for r in (*all_rows, *text_rows)}
    if other := {name for name in missing if _canonical_model_id(name.lower()) in offered}:
        raise odd("the account list has another name or kind for a model", other)
    missing = {name for name in missing if ours[name].get("routable_reason") != "delisted-upstream"}
    if not full or len(missing) > _MAX_MISSING:
        raise odd("too many models are missing from the account list", missing)
    return {"result": [r for r in all_rows if r["name"] in full]}, {ours[name]["id"]: name for name in missing}


def _answers(base_url: str, token: str, native_id: str) -> bool:
    """Whether a chat model answers. Only the models of the price table have
    shown that they repeat their name and give visible text within 16 tokens."""
    strict = native_id in _TABLE_CHAT
    return probe_openai_chat(
        base_url=base_url + "/ai/v1", api_key=token, model=native_id,
        extra_headers=_NATIVE_HEADERS, max_tokens=16, require_usage=True, require_message=True,
        require_visible_content=strict, require_model_match=strict,
    )


def fetch() -> ProviderPricingResult:
    global _DISCOVERED_MANIFEST_ROWS  # noqa: PLW0603

    token = os.environ.get("CLOUDFLARE_WORKERS_AI_API_TOKEN")
    account_id = os.environ.get("CLOUDFLARE_WORKERS_AI_ACCOUNT_ID")
    if not token or not account_id:
        raise RuntimeError(
            "CLOUDFLARE_WORKERS_AI_API_TOKEN and "
            "CLOUDFLARE_WORKERS_AI_ACCOUNT_ID are required"
        )
    base_url = ACCOUNT_API.format(account_id=account_id)
    url = f"{base_url}/ai/models/search?per_page=100"
    transport = httpx.HTTPTransport(retries=PROVIDER_FETCH_TRANSPORT_RETRIES)
    with httpx.Client(
        timeout=PROVIDER_FETCH_TIMEOUT,
        follow_redirects=False,
        transport=transport,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": PROVIDER_FETCH_UA,
        },
    ) as client:
        payload, missing = _account_catalog(client, url)
        # A native extraction canary, never a chat PONG request. Price refresh
        # also catches loss of entitlement or a changed usage contract.
        rows = payload.get("result", []) if isinstance(payload, dict) else []
        native_health: dict[str, bool] = {}
        on_sale = published_prices(MANIFEST_PATH, on_sale=True)
        # One missing model must not hold the prices of all the others, and an
        # absence alone must not end its sale. Its own answers decide: it keeps
        # its price, and leaves sale when its test keeps failing.
        absent = {model_id: name for model_id, name in sorted(missing.items()) if model_id in on_sale}
        if os.environ.get("TR_CLOUDFLARE_WORKERS_AI_ROUTABLE") == "1" and isinstance(rows, list):
            for mid in sorted(CLOUDFLARE_CLAIRIC_MODELS):
                if mid in absent or any(isinstance(r, dict) and r.get("name") == "@cf/" + mid for r in rows):
                    native_health[mid] = _clairic_canary(client, base_url, mid)
            for mid in CLEF_MODELS:
                if mid in absent or any(isinstance(r, dict) and r.get("name") == "@cf/" + mid for r in rows):
                    native_health[mid] = _clef_canary(client, base_url, mid)

    source_rows = payload.get("result") if isinstance(payload, dict) else None
    if not isinstance(source_rows, list):
        source_rows = []
    account_enabled = os.environ.get("TR_CLOUDFLARE_WORKERS_AI_ROUTABLE") == "1"
    discovered = {model_id: dict(row) for model_id, row in _EARLY_ACCESS_MODELS.items()}
    holds: dict[str, str] = {}
    prices = dict(_EARLY_ACCESS_PRICES)
    table: dict[str, ModelPrice] | None = None
    for source in source_rows:
        if not isinstance(source, dict):
            continue
        task = source.get("task")
        task_name = task.get("name") if isinstance(task, dict) else task
        if not isinstance(task_name, str) or task_name.lower() != "text generation":
            continue
        # Cloudflare's account model-search response uses an opaque UUID in
        # `id`; `name` is the model identifier accepted by the OpenAI surface.
        native_id = source.get("name")
        if not isinstance(native_id, str) or not native_id:
            continue
        model_id = _canonical_model_id(native_id)
        remember_upstream_id(UPSTREAM_ID_MAP, model_id, native_id)
        properties = _properties(source)
        row: dict[str, Any] = {
            "id": model_id,
            "upstream_id": native_id,
            "display_name": str(source.get("name") or model_id),
        }
        context = _positive_int(
            properties.get("context_window")
            or properties.get("context_length")
            or source.get("context_window")
        )
        if context is not None:
            row["context_length"] = context
        if model_id in CLOUDFLARE_CLAIRIC_MODELS:
            if native_id != "@cf/" + model_id:
                continue
            row.update(_clairic_row(model_id))
        if model_id in CLEF_MODELS:
            if native_id != "@cf/" + model_id:
                continue
            row.update(_clef_row(model_id))
        discovered[model_id] = row
        price = _model_price(properties, input_only=model_id in CLOUDFLARE_CLAIRIC_MODELS or model_id in CLEF_MODELS,
                             table_chat=native_id in _TABLE_CHAT)
        # One quote that cannot be right must not hold the other models, or take
        # this one off sale: it keeps its price, and the review list names it.
        last = on_sale.get(model_id) if "price" in properties or "pricing" in properties else None
        if last is not None and price is None:
            price = last
            holds[model_id] = f"kept the price of {model_id}: Cloudflare's account API quotes none that we can bill"
        if native_id in _TABLE_CHAT:
            if "price" not in properties and "pricing" not in properties:
                if table is None:
                    # No account headers on the public pricing origin.
                    table = _table_chat_prices(fetch_html(PRICE_TABLE))
                price = table.get(native_id)
                row["pricing_source"] = PRICE_TABLE
            else:
                # Never mask malformed account pricing with scraped prices.
                if price is not None and price != last:
                    # From 2026-12-21 on the account API said $0.0011 for the
                    # phone model's output, and Cloudflare's pages say $0.24.
                    if table is None:
                        table = _table_chat_prices(fetch_html(PRICE_TABLE))
                    if table.get(native_id) != price:
                        # One that is off sale has no price to keep, and no sale
                        # starts at this one.
                        kept = f"kept the price of {model_id}" if last is not None else f"kept {model_id} off sale"
                        holds[model_id] = (f"{kept}: Cloudflare's account API quotes a price that its price table "
                                           "does not confirm")
                        price = last
                if model_id not in holds:
                    row["pricing_source"] = "Workers AI account API"
            native_health[model_id] = bool(
                account_enabled and price and context and _answers(base_url, token, native_id))
        if price is not None:
            prices[model_id] = price

    for model_id, native_id in absent.items():
        remember_upstream_id(UPSTREAM_ID_MAP, model_id, native_id)
        discovered[model_id] = {"id": model_id, "upstream_id": native_id}
        prices[model_id] = on_sale[model_id]
        holds[model_id] = f"kept the price of {model_id}: Cloudflare's account list no longer has this model"
        if account_enabled and model_id not in native_health:
            native_health[model_id] = _answers(base_url, token, native_id)

    quoted = prices.keys() - _EARLY_ACCESS_PRICES.keys() - absent.keys()
    kept_prices = holds.keys() & quoted
    if kept_prices and len(kept_prices) * 2 >= len(quoted):
        # Not one odd quote: the account API is not what this reader knows.
        raise RuntimeError(
            f"cloudflare-workers-ai: no usable quote for {len(kept_prices)} of {len(quoted)} priced models")

    for model_id, row in discovered.items():
        if account_enabled and model_id in prices:
            row["routable"] = True
            row.pop("routable_reason", None)
        else:
            row["routable"] = False
            row["routable_reason"] = (
                "awaiting-price" if account_enabled else "account-unfunded"
            )

    for native_model, healthy in native_health.items():
        if account_enabled and native_model in prices:
            apply_canary_results(discovered, checked_model_ids={native_model},
                                 healthy_model_ids={native_model} if healthy else set())

    for model_id, row in _EARLY_ACCESS_MODELS.items():
        remember_upstream_id(UPSTREAM_ID_MAP, model_id, str(row["upstream_id"]))
    _DISCOVERED_MANIFEST_ROWS = discovered
    errors = validate(prices, EXPECTED_MODELS)
    if errors:
        raise RuntimeError("; ".join(errors))
    return ProviderPricingResult(
        slug=SLUG,
        prices=prices,
        source="api",
        fetched_url=url,
        notes=[f"discovered {len(discovered)} Workers AI text-generation models"],
        price_holds=holds,
    )


def _prepare_account_rows(rows: list[Any]) -> None:
    lift_expired_unserved_holds(rows, now=datetime.now(UTC), provider=SLUG, discovered_rows=_DISCOVERED_MANIFEST_ROWS)
    # Refuse bad provider data here, while the refresh can still isolate one
    # provider, rather than discovering it in the full snapshot's release CI.
    for row in rows:
        if isinstance(row, dict):
            enabled, reason = row.get("routable"), row.get("routable_reason")
            if enabled is True and reason is None and provider_manifest_row_price_is_valid(row):
                continue
            if enabled is False and isinstance(reason, str) and reason:
                continue
        model = row.get("id") if isinstance(row, dict) else None
        raise ValueError(f"{SLUG}: missing or inconsistent priced routing disposition for {model!r}")


def write_provider_manifest(result: ProviderPricingResult) -> list[str]:
    if result.source != "api":
        return [f"{SLUG}: kept committed manifest (no fresh account discovery)"]
    return write_discovered_chat_manifest(
        result,
        manifest_path=MANIFEST_PATH,
        discovered_rows=_DISCOVERED_MANIFEST_ROWS,
        prepare_rows=_prepare_account_rows,
        source_url=result.fetched_url or "https://developers.cloudflare.com/workers-ai/",
        operator_hold_reasons={
            model_id: THIRD_PARTY_PASSTHROUGH_HOLD_REASON
            for model_id, row in _DISCOVERED_MANIFEST_ROWS.items()
            if provider_model_operator_held(SLUG, model_id, str(row.get("upstream_id") or model_id))
        },
    )
