"""Exact US Claude Runtime prices; independent of Mantle discovery/eligibility."""

from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import quote

import httpx
from bs4 import BeautifulSoup

from scripts.pricing.base import ModelPrice, PriceTier, fetch_html, fetch_json
from trusted_router.provider_contracts import BEDROCK_RUNTIME_PROFILES

PAGE_URL = "https://aws.amazon.com/bedrock/pricing/"
CARD_URL = "https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-anthropic-claude-haiku-5-5.html"
ARTIFACT_BASE = "https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps"
REGION = "US East (N. Virginia)"
SCOPE = "Geo and In-region Cross-region Inference"
# The on-demand widget is separate from the global and reserved-capacity widgets.
GEO_WIDGET = "a4932e49-01e2-4e6b-9e14-3bb335047353"
GEO_CONFIG = f"https://b0.p.awsstatic.com/component-config/public/{GEO_WIDGET}.json"
MODELS = {
    "Claude Sonnet 5.6": "anthropic/claude-sonnet-5.6",
    "Claude Haiku 5.5": "anthropic/claude-haiku-5.5",
    "Claude Sonnet 5.5": "anthropic/claude-sonnet-5.5",
    "Claude Opus 5.5": "anthropic/claude-opus-5.5",
    "Claude Sonnet 5": "anthropic/claude-sonnet-5",
    "Claude Opus 4.8": "anthropic/claude-opus-4.8",
}
PROFILES = BEDROCK_RUNTIME_PROFILES
# Opus 5.6 stays price-only until the account qualifies for ZDR.
PENDING_MODELS = {
    "Claude Opus 5.6": "anthropic/claude-opus-5.6",
}
PENDING_PROFILES = {
    "anthropic/claude-opus-5.6": "us.anthropic.claude-opus-5-6",
}
# Reviewed against the AWS Runtime model cards and the native Messages adapter.
# Do not infer capabilities from the model family, a Mantle row or ZDR eligibility.
TOOL_AND_IMAGE_PROFILES = frozenset({
    "us.anthropic.claude-haiku-5-5",
    "us.anthropic.claude-sonnet-5-5",
    "us.anthropic.claude-opus-5-5",
})
# Reviewed for pictures alone: their model cards list image input, and each route
# answered about a picture sent to it.
IMAGE_PROFILES = TOOL_AND_IMAGE_PROFILES | {
    "us.anthropic.claude-sonnet-5-6",
    "us.anthropic.claude-sonnet-5",
    "us.anthropic.claude-opus-4-8",
}
RETENTION_REGIONS = ("us-east-1", "us-east-2", "us-west-2")
LONG_CONTEXT_ROW = "Claude Haiku 5.5 - Long Context"
HEADERS = (
    "Anthropic models", "Price per 1M input tokens", "Price per 1M output tokens",
    "Price per 1M input tokens (batch)", "Price per 1M output tokens (batch)",
    "Price per 1M input tokens (5m cache write)", "Price per 1M input tokens (1h cache write)",
    "Price per 1M input tokens (cache read)",
)
_TOKEN = re.compile(r"\{priceOf!bedrockfoundationmodels/([A-Za-z0-9_-]+)!([A-Za-z0-9_-]+)(?:!opt)?\}")


def price_references(html: str) -> dict[str, list[tuple[str, str]]]:
    """Read only exact standard US-scope table cells, never global/batch prices."""
    selected: list[Any] = []
    for widget in BeautifulSoup(html, "html.parser").select("[data-pricing-markup]"):
        markup = BeautifulSoup(widget["data-pricing-markup"], "html.parser")
        heading = markup.find("h2")
        headers = tuple(cell.get_text(" ", strip=True) for cell in markup.select("th"))
        if (
            heading is not None and heading.get_text(" ", strip=True) == SCOPE
            and headers[:2] == HEADERS[:2]
        ):
            selected.append(markup)
    if len(selected) != 1:
        raise RuntimeError("bedrock-runtime: exact US price table missing or ambiguous")
    table = selected[0]
    if tuple(cell.get_text(" ", strip=True) for cell in table.select("th")) != HEADERS:
        raise RuntimeError("bedrock-runtime: price columns or units changed")
    rows: dict[str, list[tuple[str, str]]] = {}
    expected = {*MODELS, LONG_CONTEXT_ROW}
    for row in table.select("tr"):
        cells = [cell.get_text(" ", strip=True) for cell in row.find_all("td", recursive=False)]
        if not cells or cells[0] not in expected:
            continue
        if len(cells) != len(HEADERS) or cells[0] in rows:
            raise RuntimeError("bedrock-runtime: malformed or duplicate model row")
        refs: list[tuple[str, str]] = []
        for index in (1, 2, 5, 7):
            match = _TOKEN.fullmatch(cells[index])
            if match is None:
                raise RuntimeError("bedrock-runtime: missing exact price reference")
            refs.append((match[1], match[2]))
        rows[cells[0]] = refs
    if set(rows) != expected:
        raise RuntimeError("bedrock-runtime: reviewed model prices incomplete")
    return rows


def _micro_price(artifact: object, key: str, field: str = "price") -> int:
    try:
        if not isinstance(artifact, dict):
            raise ValueError("invalid artifact")
        row = artifact["regions"][REGION][key]
        if row["RegionlessRateCode"] != key or not isinstance(row[field], str):
            raise ValueError("invalid rate identity")
        value = Decimal(row[field]) * 1_000_000
        if not value.is_finite() or not 0 < value <= 1_000_000_000 or value != value.to_integral_value():
            raise ValueError("invalid rate")
        return int(value)
    except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
        raise RuntimeError("bedrock-runtime: missing or invalid regional USD price") from exc


def parse_prices(html: str, artifacts: dict[str, object], card: str) -> dict[str, ModelPrice]:
    amounts = {
        name: [_micro_price(artifacts.get(path), key) for path, key in refs]
        for name, refs in price_references(html).items()
    }
    return _checked_prices(amounts, card)


def _checked_prices(amounts: dict[str, list[int]], card: str) -> dict[str, ModelPrice]:
    text = BeautifulSoup(card, "html.parser").get_text(" ", strip=True)
    if "Claude Haiku 5.5" not in text or (
        "Prompts of 100,000 tokens or fewer are billed at the standard per-token rates." not in text
        or "Prompts that exceed 100,000 tokens are billed at higher rates for input, output, and cache read and write operations." not in text
    ):
        raise RuntimeError("bedrock-runtime: Haiku context-price boundary requires review")
    rates: dict[str, tuple[int, int, int]] = {}
    for name, (prompt, completion, write, read) in amounts.items():
        # The shared five-minute cache-write ledger uses exactly 1.25x input.
        # A changed upstream tariff must block publication, not lose margin.
        if write * 4 != prompt * 5 or read > prompt:
            raise RuntimeError("bedrock-runtime: cache tariff requires billing review")
        rates[name] = (prompt, completion, read)
    result = {
        model: ModelPrice(rates[name][0], rates[name][1], prompt_cached_micro_per_m=rates[name][2])
        for name, model in (MODELS | PENDING_MODELS).items() if name in rates
    }
    standard, high = rates["Claude Haiku 5.5"], rates[LONG_CONTEXT_ROW]
    if any(h < low for low, h in zip(standard, high, strict=True)):
        raise RuntimeError("bedrock-runtime: inverted Haiku long-context prices")
    result[MODELS["Claude Haiku 5.5"]] = ModelPrice(tiers=[
        PriceTier(100_000, *standard), PriceTier(None, *high),
    ])
    return result


def _fetch_geo_amounts() -> dict[str, list[int]]:
    """Read the current regional widget, never its display defaults or batch rates."""
    config = fetch_json(GEO_CONFIG)
    plan = config["ServicePlanConfig"]
    columns = config["TableDisplayValues"]["columns"]
    fields = ("plc:Model", "price", "output:price", "batchInput:price", "batchOutput:price",
              "cacheWrite5m:price", "cacheWrite1h:price", "cacheRead:price")
    expected = dict(zip(fields, HEADERS, strict=True))
    source_path = plan["servicePlanPathPrefix"]
    if (
        plan["header"] != SCOPE or len(columns) != len(expected)
        or {c["modelDataField"]: c["label"] for c in columns.values()} != expected
        or not re.fullmatch(r"bedrockfoundationmodels/[A-Za-z0-9_-]+", source_path)
    ):
        raise RuntimeError("bedrock-runtime: changed Geo pricing scope, fields or units")
    service, source = source_path.split("/")
    base = f"{ARTIFACT_BASE}/{service}/USD/current/{source}"
    metadata = fetch_json(f"{base}/metadata.json")
    manifest = {"serviceId": service, "source": source, "currencyCode": "USD", "accessType": "publish"}
    contexts = ["Standard", "Long context"]
    if (
        metadata["manifest"] != manifest
        or metadata["primarySelectors"] != ["Location", "plc:ContextLength"]
        or metadata["secondarySelectors"] != []
        or REGION not in metadata["valueAttributes"]["Location"]
        or set(metadata["valueAttributes"]["plc:ContextLength"]) != set(contexts)
    ):
        raise RuntimeError("bedrock-runtime: unexpected Geo selectors or currency")
    amounts: dict[str, list[int]] = {}
    for context in contexts:
        table = fetch_json(f"{base}/{quote(REGION)}/{quote(context)}/index.json")
        if table["manifest"] != manifest or set(table["regions"]) != {REGION}:
            raise RuntimeError("bedrock-runtime: wrong regional tariff artifact")
        for key, row in table["regions"][REGION].items():
            name = row["plc:Model"]
            if name not in MODELS and name not in PENDING_MODELS:
                continue
            if context == "Long context":
                if name != "Claude Haiku 5.5":
                    raise RuntimeError(f"bedrock-runtime: unreviewed context tier for {name}")
                name = LONG_CONTEXT_ROW
            if name in amounts:
                raise RuntimeError(f"bedrock-runtime: duplicate Geo price for {name}")
            amounts[name] = [_micro_price(table, key, field) for field in (
                "price", "output:price", "cacheWrite5m:price", "cacheRead:price",
            )]
    if not {*MODELS, LONG_CONTEXT_ROW} <= amounts.keys():
        raise RuntimeError("bedrock-runtime: incomplete Geo prices")
    return amounts


def fetch_runtime_prices() -> dict[str, ModelPrice]:
    html = fetch_html(PAGE_URL)
    widget = f"https://c0.b0.p.awsstatic.com/#/apex/{GEO_WIDGET}"
    frames = BeautifulSoup(html, "html.parser").find_all("iframe", attrs={"data-src": widget})
    if frames:
        if len(frames) != 1:
            raise RuntimeError("bedrock-runtime: ambiguous Geo widget")
        return _checked_prices(_fetch_geo_amounts(), fetch_html(CARD_URL))
    paths = {path for refs in price_references(html).values() for path, _ in refs}
    # Paths are restricted identifiers from the public widget, not arbitrary URLs.
    artifacts = {path: fetch_json(f"{ARTIFACT_BASE}/bedrockfoundationmodels/USD/current/{path}.json") for path in paths}
    return parse_prices(html, artifacts, fetch_html(CARD_URL))


def model_metadata(html: str, model: str) -> dict[str, Any]:
    profile = (PROFILES | PENDING_PROFILES)[model]
    soup = BeautifulSoup(html, "html.parser")
    if not any(
        "bedrock-runtime" in [cell.get_text(" ", strip=True) for cell in row.find_all("td")]
        and profile in row.get_text(" ", strip=True).split()
        for row in soup.select("tr")
    ):
        raise RuntimeError("bedrock-runtime: exact US profile absent from model card")
    fields = {"Context window": "context_length", "Max output tokens": "max_output_tokens"}
    limits: dict[str, int] = {}
    for item in soup.select("li"):
        match = re.fullmatch(r"(Context window|Max output tokens):\s*([0-9,]+(?:\.[0-9]+)?)\s*([KM]?)(?:\s+tokens)?", item.get_text(" ", strip=True))
        if match:
            field = fields[match[1]]
            value = Decimal(match[2].replace(",", "")) * {"": 1, "K": 1000, "M": 1_000_000}[match[3]]
            if value != value.to_integral_value() or (field in limits and limits[field] != value):
                raise RuntimeError("bedrock-runtime: ambiguous model limits")
            limits[field] = int(value)
    if not 0 < limits.get("max_output_tokens", 0) <= limits.get("context_length", 0) <= 10_000_000:
        raise RuntimeError("bedrock-runtime: missing or invalid model limits")
    reviewed = profile in TOOL_AND_IMAGE_PROFILES
    return {
        "id": model, "upstream_id": profile,
        "display_name": next(name for name, model_id in (MODELS | PENDING_MODELS).items() if model_id == model),
        **limits, "input_modalities": ["text", "image"] if profile in IMAGE_PROFILES else ["text"],
        "output_modalities": ["text"],
        "supported_features": ["streaming", "function-calling", "tool-choice"] if reviewed else ["streaming"],
        "endpoints": ["chat/completions"],
        "routable": False, "routable_reason": "runtime-enclave-rollout-pending",
    }


def fetch_runtime_rows(api_key: str) -> dict[str, dict[str, Any]]:
    # The serving adapter repeats this check on every request. A catalog refresh
    # is evidence for discovery, never a replacement for runtime enforcement.
    for region in RETENTION_REGIONS:
        policy = fetch_json(
            f"https://bedrock.{region}.amazonaws.com/data-retention",
            extra_headers={"Authorization": f"Bearer {api_key}"},
        )
        if not isinstance(policy, dict) or policy.get("mode") != "none":
            raise RuntimeError("bedrock-runtime: all US destinations must have retention none")
    return {
        model: model_metadata(fetch_html(
            "https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-"
            + profile.removeprefix("us.").replace(".", "-") + ".html"
        ), model)
        for model, profile in (PROFILES | PENDING_PROFILES).items()
    }


def probe_runtime(api_key: str, model: str) -> bool:
    profile = PROFILES[model]
    try:
        # A bounded synthetic request, once only; never test a Runtime profile
        # against Mantle's OpenAI-compatible endpoint.
        with httpx.Client(timeout=30, follow_redirects=False) as client:
            with client.stream(
                "POST", f"https://bedrock-runtime.us-east-1.amazonaws.com/model/{profile}/invoke",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={"anthropic_version": "bedrock-2023-05-31", "max_tokens": 128,
                      "messages": [{"role": "user", "content": "Reply exactly PONG."}]},
            ) as response:
                if response.status_code != 200:
                    return False
                data = bytearray()
                for part in response.iter_bytes():
                    data.extend(part)
                    if len(data) > 65536:
                        return False
        body = json.loads(data)
        if model == "anthropic/claude-sonnet-5.6" and body.get("model") != "claude-sonnet-5-6":
            return False
        usage = body.get("usage", {})
        return (
            body.get("stop_reason") == "end_turn"
            and all(type(usage.get(key)) is int and usage[key] > 0 for key in ("input_tokens", "output_tokens"))
            and any(block.get("type") == "text" and block.get("text", "").strip() == "PONG"
                    for block in body.get("content", []))
        )
    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
        return False
