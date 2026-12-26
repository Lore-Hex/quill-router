"""BytePlus ModelArk native inventory and exact standard-inference tariffs."""

from __future__ import annotations

import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal
from typing import Any

from bs4 import BeautifulSoup

from scripts.pricing.base import (
    ModelPrice,
    PriceTier,
    ProviderPricingResult,
    fetch_html,
    validate,
)
from scripts.pricing.base import (
    fetch_catalog_json as fetch_json,
)
from scripts.pricing.manifest import (
    apply_canary_results,
    guard_fixed_output_prices,
    models_requiring_canary,
    write_discovered_chat_manifest,
)
from scripts.pricing.openai_catalog import probe_openai_chat
from trusted_router import refreshed_data

SLUG = "byteplus"
BASE_URL = "https://ark.ap-southeast.bytepluses.com/api/v3"
URL = f"{BASE_URL}/models"
PRICING_URL = "https://docs.byteplus.com/en/docs/modelark/model-pricing"
MANIFEST_PATH = refreshed_data.PROVIDER_MODELS / "byteplus.json"
MANIFEST_STALE_FALLBACK = True
UPSTREAM_ID_MAP: dict[str, str] = {}
_DISCOVERED_ROWS: dict[str, dict[str, Any]] = {}

# Flip only after the native worker and current key are deployed in every cloud.
# Discovery must not publish routes an older attested worker cannot fulfill.
NATIVE_ROUTES_DEPLOYED = True
VIDEO_MODELS = {
    "dreamina-seedance-2-5-260628": "bytedance/seedance-2.5",
    "dreamina-seedance-2-0-260128": "bytedance/seedance-2.0",
    "dreamina-seedance-2-0-fast-260128": "bytedance/seedance-2.0-fast",
}
IMAGE_MODELS = {
    "seedream-4-5-251128": "bytedance-seed/seedream-4.5",
    "dola-seedream-5-0-flash-260915": "bytedance-seed/seedream-5-0-flash",
    "dola-seedream-5-0-pro-260628": "bytedance-seed/seedream-5-0-pro",
}
MODEL_IDS = {
    **IMAGE_MODELS,
    **VIDEO_MODELS,
    "glm-5-3-flash-260828": "z-ai/glm-5.3-flash",
    "glm-5-2-260617": "z-ai/glm-5.2",
    "deepseek-v4-pro-ga-260813": "deepseek/deepseek-v4-pro-0813",
    "deepseek-v4-pro-260425": "deepseek/deepseek-v4-pro-0423",
    "deepseek-v4-flash-ga-260731": "deepseek/deepseek-v4-flash-0731",
    "deepseek-v4-flash-260425": "deepseek/deepseek-v4-flash",
    "deepseek-v4-1-flash-260910": "deepseek/deepseek-v4.1-flash",
}
PRICE_ALIASES = {"dola-seed-2-1-turbo-260628": "dola-seed-2-1-turbo"}
# Live catalog rows carried no status until 2026-11, when BytePlus began
# marking them "Published" (refresh run 42372150892: statuses
# ['Published', 'Retiring'], every live row held as unknown-provider-status).
# Shutdown/Retiring stay retired; any other value stays held.
_LIVE_STATUSES = frozenset({None, "", "Published"})


def canonical_model_id(native_id: str) -> str | None:
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", native_id):
        return None
    return MODEL_IDS.get(native_id, f"bytedance/{native_id}")


def pricing_markdown(html: str) -> str:
    for script in BeautifulSoup(html, "html.parser").find_all("script"):
        text = script.string or ""
        if re.match(r"\s*window\._ROUTER_DATA\s*=", text):
            data, _ = json.JSONDecoder().raw_decode(text.split("=", 1)[1].strip())
            md = data["loaderData"]["(lang)/docs/(libcode)/(doccode$)/page"]["curDoc"]["MDContent"]
            if isinstance(md, str) and md:
                return md
    raise RuntimeError("byteplus: authoritative pricing document missing")


def _usd(value: str) -> int:
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
        raise RuntimeError("byteplus: ambiguous token price")
    amount = Decimal(value) * 1_000_000
    if amount != amount.to_integral_value():
        raise RuntimeError("byteplus: unsupported price precision")
    return int(amount)


def _unwrap(cell: str) -> str:
    """Drop the line breaks BytePlus puts around a whole cell, not those inside."""
    return re.sub(r"^(?:<br>)?(.*?)(?:<br>)?$", r"\1", cell.strip()).strip()


def _cells(line: str) -> list[str]:
    """The cells of one table row. A row that does not close its last cell is refused, not cut."""
    line = line.strip()
    if len(line) < 2 or not line.startswith("|") or not line.endswith("|"):
        raise RuntimeError("byteplus: unclosed pricing table row")
    return [cell.strip() for cell in line[1:-1].split("|")]


def _table(section: str, columns: int) -> list[list[str]]:
    rows = []
    for line in section.splitlines():
        if not line.startswith("|"):
            continue
        cells = [c.replace("\\-", "-") for c in _cells(line)]
        # The December tariff wraps individual values for presentation. Never
        # join text across an interior line break (it may be a second rate).
        cells = [re.sub(r"^<br>([^<>]+)<br>$", r"\1", c) for c in cells]
        if cells[0].startswith("**Model") or all(c == "---" for c in cells):
            continue
        if len(cells) != columns:
            raise RuntimeError("byteplus: pricing table shape changed")
        rows.append(cells)
    return rows


def _section(md: str, start: str, end: str) -> str:
    lines = md.replace("\\-", "-").splitlines()
    if lines.count(start) != 1 or lines.count(end) != 1:
        raise RuntimeError("byteplus: missing or ambiguous pricing section")
    first, last = lines.index(start), lines.index(end)
    if first >= last:
        raise RuntimeError("byteplus: pricing sections reordered")
    return "\n".join(lines[first + 1:last])


def _dollar_price(cell: str) -> str:
    if not re.fullmatch(r"\$[0-9]+(?:\.[0-9]+)?", cell):
        raise RuntimeError("byteplus: ambiguous USD token price")
    return cell[1:]


# Inference-tier headings of the non-audio section, in page order. Standard and
# Flex are required; BytePlus added an optional 5-column Fast table between
# them on 2026-11-16. Each appears at most once, and any other bold heading
# fails closed.
_TIER_ORDER = ("**Standard**", "**Fast**", "**Flex**", "**Batch**")
_REQUIRED_TIERS = frozenset({"**Standard**", "**Flex**"})


def _check_tier_table(heading: str, lines: list[str]) -> None:
    """Exactly one rectangular table, starting with its header and a named model.

    Rows of one tier must never be read as, or silently dropped into, another
    tier: a heading moved inside a table leaves a split table, a headerless
    run of rows, or rows of the wrong width, and each of those fails closed.
    """
    tables: list[list[list[str]]] = []
    previous_was_row = False
    for line in lines:
        is_row = line.lstrip().startswith("|")
        if is_row:
            if not previous_was_row:
                tables.append([])
            tables[-1].append(_cells(line))
        previous_was_row = is_row
    if len(tables) != 1 or len(tables[0]) < 3:
        raise RuntimeError(f"byteplus: {heading} pricing table missing, split or empty")
    header, separator, *rows = tables[0]
    if (
        header.count("Model ID") != 1
        or any(not re.fullmatch(r":?-{3,}:?", cell) for cell in separator)
        or any(len(row) != len(header) for row in (separator, *rows))
        or not rows[0][header.index("Model ID")]
    ):
        raise RuntimeError(f"byteplus: {heading} pricing table shape changed")


def _tier_sections(non_audio: str) -> dict[str, str]:
    """Split non-audio pricing by tier heading after validating every tier."""
    order: list[str] = []
    sections: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in non_audio.splitlines():
        # A "|" anywhere but column 0 may be a table row that is indented,
        # blockquoted or nested in a list. The Standard parser would skip it,
        # so refuse it outright, whatever the container.
        if "|" in line and not line.startswith("|"):
            raise RuntimeError("byteplus: pricing table row not at column 0")
        if re.fullmatch(r"\*\*[^*]+\*\*", line.strip()):
            if line != line.strip():
                raise RuntimeError("byteplus: padded inference tier heading")
            order.append(line.strip())
            current = sections.setdefault(line.strip(), [])
        elif current is not None:
            current.append(line)
        elif line.startswith("|"):
            raise RuntimeError("byteplus: pricing table outside an inference tier")
    ranks = [_TIER_ORDER.index(name) if name in _TIER_ORDER else -1 for name in order]
    if -1 in ranks or ranks != sorted(set(ranks)) or not _REQUIRED_TIERS <= set(order):
        raise RuntimeError("byteplus: unknown, repeated or reordered inference tier")
    for heading, lines in sections.items():
        _check_tier_table(heading, lines)
    return {heading: "\n".join(lines) for heading, lines in sections.items()}


def _modern_standard_rows(md: str) -> list[list[str]]:
    llm = _section(md, "## Large language models", "## Video generation models")
    non_audio = _section(llm, "#### Non-audio input", "#### Audio input")
    rows = _table(_tier_sections(non_audio)["**Standard**"], 7)
    header = ["Provider", "Model ID", "Prompt length (K tokens)", "Input", "Cached input", "Cache storage", "Output"]
    if not rows or rows[0] != header:
        raise RuntimeError("byteplus: standard pricing columns changed")
    result = []
    seen: set[str] = set()
    upper: int | None = None
    mode = ""
    for provider, identity, tier, prompt, cached, _storage, output in rows[1:]:
        native = ""
        next_mode = "time" if tier in {"Off-peak hours", "Peak hours"} else "context"
        if identity:
            match = re.fullmatch(r"`([a-z0-9][a-z0-9.-]*)`", identity)
            if match is None or match[1] in seen:
                raise RuntimeError("byteplus: invalid or duplicate pricing identity")
            native = match[1]
            seen.add(native)
            upper = None
            mode = next_mode
        elif not seen or provider or mode != next_mode:
            raise RuntimeError("byteplus: orphan or mixed pricing tier")
        if tier in {"Off-peak hours", "Peak hours"}:
            # Time-dependent tariffs remain unsupported for managed routes.
            normalized_tier = tier
        elif tier == "Not applicable" and native:
            normalized_tier = "-"
        else:
            interval = re.fullmatch(r"([\[(])([0-9]+), ([0-9]+)\]", tier)
            lower = 0 if native else upper
            if (interval is None or lower is None or int(interval[2]) != lower
                    or int(interval[3]) <= lower or interval[1] != ("[" if native else "(")):
                raise RuntimeError("byteplus: unknown or noncontiguous pricing tier")
            upper = int(interval[3])
            normalized_tier = f"Prompt length {tier}"
        result.append([native, normalized_tier, _dollar_price(prompt), "-", "-",
                       _dollar_price(cached), "-", _dollar_price(output)])
    return result


def _modern_video_prices(md: str) -> dict[str, dict[str, int]]:
    video = _section(md, "## Video generation models", "## Image generation models")
    pricing = _section(video, "### Pricing", "### Billing rules")
    section = _section(pricing, "**Input without video**", "**Input with video**")
    header = next((line for line in section.splitlines() if line.startswith("|")), "")
    width = header.count("|") - 1
    if width not in (5, 6):
        raise RuntimeError("byteplus: video pricing columns changed")
    rows = _table(section, width)
    base_columns = ["480p and 720p"] if width == 5 else ["480p", "720p"]
    if rows[:2] != [["Model", "Online inference", *([""] * (width - 3)), "Offline inference"],
                    ["", *base_columns, "1080p", "4K", ""]]:
        raise RuntimeError("byteplus: video pricing columns changed")
    prices = {}
    for native, *base, high, _four_k, _offline in rows[2:]:
        if native not in VIDEO_MODELS:
            continue
        if native in prices:
            raise RuntimeError("byteplus: conflicting video tariff")
        # The gateway bills both base resolutions at the same rate. Do not
        # publish either if the independently quoted prices ever diverge.
        base_rates = {_usd(_dollar_price(cell)) for cell in base}
        if len(base_rates) != 1:
            raise RuntimeError("byteplus: different 480p and 720p tariffs")
        rates = dict.fromkeys(("480p", "720p"), base_rates.pop())
        if high != "Not supported":
            rates["1080p"] = _usd(_dollar_price(high))
        if any(rate <= 0 for rate in rates.values()):
            raise RuntimeError("byteplus: invalid video tariff")
        prices[native] = rates
    if not VIDEO_MODELS.keys() <= prices.keys():
        raise RuntimeError("byteplus: required video prices missing")
    return prices


def _modern_layout(md: str) -> bool:
    if "## Large language models" not in md.splitlines():
        return False
    preamble = md.split("## Large language models", 1)[0]
    if "Token prices are **USD per million tokens**." not in preamble:
        raise RuntimeError("byteplus: token pricing units changed")
    return True


def video_resolution_prices(md: str) -> dict[str, dict[str, int]]:
    """Parse no-video-input list tariffs, never promotional or video-input rates."""
    if _modern_layout(md):
        return _modern_video_prices(md)
    try:
        video = md.split("# Video generation models", 1)[1].split("## Pricing", 1)[1].split("## Price examples", 1)[0]
    except IndexError as exc:
        raise RuntimeError("byteplus: pricing sections changed") from exc
    prices: dict[str, dict[str, int]] = {}
    for cells in _table(video, 3):
        native = cells[0].split("<br>", 1)[0].strip()
        if native not in VIDEO_MODELS:
            continue
        if native in prices:
            raise RuntimeError("byteplus: conflicting video tariff")
        text = BeautifulSoup(cells[1], "html.parser").get_text(" ", strip=True)
        rates = {}
        for label, resolutions in (("480p and 720p", ("480p", "720p")), ("1080p", ("1080p",))):
            heading = f"For {label} outputs:"
            if label == "1080p" and heading not in text:
                continue
            matches = re.findall(
                re.escape(heading) + r"\s*\*?\s*Input without video:\s*(?:\(Original\)\s*)?([0-9.]+)(?=\s|$)",
                text,
            )
            if text.count(heading) != 1 or len(matches) != 1:
                raise RuntimeError("byteplus: missing or conflicting video tariff")
            rate = _usd(matches[0])
            if rate <= 0:
                raise RuntimeError("byteplus: invalid video tariff")
            rates.update(dict.fromkeys(resolutions, rate))
        prices[native] = rates
    if not VIDEO_MODELS.keys() <= prices.keys():
        raise RuntimeError("byteplus: required video prices missing")
    return prices


def parse_prices(md: str) -> dict[str, ModelPrice]:
    if _modern_layout(md):
        rows = _modern_standard_rows(md)
    else:
        try:
            standard = md.split("## Online inference (standard)", 1)[1].split("## Online inference (Flex)", 1)[0]
        except IndexError as exc:
            raise RuntimeError("byteplus: pricing sections changed") from exc
        rows = _table(standard, 8)
    tiers: dict[str, list[PriceTier]] = {}
    native = ""
    for cells in rows:
        native = cells[0] or native
        if not native:
            raise RuntimeError("byteplus: orphan pricing tier")
        # Time-based rates need a runtime clock-aware tariff, not a fake
        # context tier or an always-off-peak charge.
        if cells[1] in {"Off-peak hours", "Peak hours"}:
            continue
        match = re.fullmatch(r"Prompt length [\[(]([0-9]+), ([0-9]+)\]", cells[1])
        if cells[1] != "-" and match is None:
            raise RuntimeError("byteplus: unknown pricing tier")
        limit = int(match[2]) * 1_000 if match else None
        tiers.setdefault(native, []).append(PriceTier(
            limit, _usd(cells[2]), _usd(cells[7]),
            None if cells[5] == "-" else _usd(cells[5]),
        ))
    prices = {key: ModelPrice(tiers=[*rows[:-1], replace(rows[-1], max_prompt_tokens=None)]) for key, rows in tiers.items()}
    for native, rates in video_resolution_prices(md).items():
        if native in prices:
            raise RuntimeError("byteplus: missing or conflicting video tariff")
        prices[native] = ModelPrice(0, rates["720p"])
    if not VIDEO_MODELS.keys() <= prices.keys() or not tiers:
        raise RuntimeError("byteplus: required standard/video prices missing")
    if errors := validate(prices, []):
        raise RuntimeError("; ".join(errors))
    return prices


def square_image_price(md: str, native: str) -> int:
    # Only quote text -> one 2048x2048 output. In particular, the Pro
    # layer-decomposition tariff is not the single-image generation tariff.
    # The "EU region pricing" section repeats this heading one level down, with
    # prices of another region. Only the top-level section is the one we use.
    lines = md.splitlines()
    if lines.count("## Image generation models") != 1:
        raise RuntimeError("byteplus: image generation price section changed")
    section = lines[lines.index("## Image generation models") + 1:]
    end = next((i for i, line in enumerate(section) if re.match(r"#{1,2} ", line)), len(section))
    section = section[:end]
    _check_tier_table("image generation", section)
    table = [[_unwrap(cell) for cell in _cells(line)] for line in section if line.lstrip().startswith("|")]
    if table[0] != ["Model ID", "Input image", "Output image"]:
        raise RuntimeError("byteplus: image price table changed")
    rows = [row for row in table if row[0] == f"`{native}`"]
    if len(rows) != 1 or len(rows[0]) != 3:
        raise RuntimeError("byteplus: missing or ambiguous image price row")
    price = rows[0][2]
    if native == "dola-seedream-5-0-pro-260628":
        # One line of the cell each, without bullets: the page changes how many
        # line breaks and spaces it puts between them.
        parts = [re.sub(r"^\*\s*", "", part.strip()).strip()
                 for part in price.replace("\\-", "-").replace("\\>", ">").split("<br>")]
        parts = [part for part in parts if part]
        titles = [part for part in parts if part.endswith(":")]
        if titles != ["Single-image generation:", "Layer decomposition:"] or [parts.index(t) for t in titles] != [0, 3]:
            raise RuntimeError("byteplus: missing independent Pro single-image price")
        match = re.fullmatch(r"P > 2\.61 million \(higher than 1\.5K\): \$(\d+(?:\.\d+)?)", parts[2])
        if not re.fullmatch(r"P ≤ 2\.61 million \(1\.5K or lower\): \$\d+(?:\.\d+)?", parts[1]):
            match = None
    else:
        match = re.fullmatch(r"\$(\d+(?:\.\d+)?)", price)
    if not match or (amount := _usd(match[1])) <= 0:
        raise RuntimeError("byteplus: unverified single-image tariff")
    return amount


def discover(payload: object, md: str) -> tuple[dict[str, ModelPrice], dict[str, dict[str, Any]]]:
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise RuntimeError("byteplus: catalog data missing")
    tariffs = parse_prices(md)
    video_tariffs = video_resolution_prices(md)
    prices: dict[str, ModelPrice] = {}
    rows: dict[str, dict[str, Any]] = {}
    for source in payload["data"]:
        native = source.get("id") if isinstance(source, dict) else None
        model_id = canonical_model_id(native) if isinstance(native, str) else None
        if model_id is None or model_id in rows:
            raise RuntimeError("byteplus: invalid or duplicate catalog identity")
        row: dict[str, Any] = {"id": model_id, "upstream_id": native, "display_name": source.get("name", native)}
        rows[model_id] = row
        reason = None
        if source.get("status") in {"Shutdown", "Retiring"}:
            reason = "provider-retired"
        elif source.get("status") not in _LIVE_STATUSES:
            reason = "unknown-provider-status"
        elif native in IMAGE_MODELS:
            row.update(model_type="image", endpoints=["images"], input_modalities=["text"], output_modalities=["image"],
                       context_length=0, routable=True, supported_features=["image-generation"],
                       fixed_output_price_microdollars={"2k": square_image_price(md, native)})
            prices[model_id] = ModelPrice(0, 0)
        elif native in VIDEO_MODELS:
            row.update(model_type="video", billing_unit="output_tokens", endpoints=["videos"], input_modalities=["text", "image"], output_modalities=["video"], context_length=0)
            row["output_token_price_per_m_by_resolution"] = video_tariffs[native]
            prices[model_id] = tariffs[native]
            if not NATIVE_ROUTES_DEPLOYED:
                reason = "gateway-upgrade-required"
            else:
                row["routable"] = True
        elif source.get("domain") in {"LLM", "VLM"}:
            exact = tariffs.get(native)
            alias = tariffs.get(PRICE_ALIASES.get(native, ""))
            price = exact or alias
            if exact is not None and alias is not None and exact != alias:
                reason = "conflicting-standard-price"
            elif price is None:
                reason = "time-dependent-pricing-unsupported" if native == "deepseek-v4-1-flash-260910" else "awaiting-price"
            else:
                limits = source.get("token_limits", {})
                row.update(model_type="chat", endpoints=["chat/completions"],
                           input_modalities=["text"], output_modalities=["text"],
                           context_length=limits.get("context_window", 0),
                           max_output_tokens=limits.get("max_output_token_length", 0))
                features = source.get("features", {})
                row["supported_features"] = ["streaming"]
                if features.get("tools", {}).get("function_calling") is True:
                    row["supported_features"].append("tools")
                if features.get("cache", {}).get("prefix_cache") is True:
                    row["supported_features"].append("prompt_caching")
                prices[model_id] = price
        else:
            reason = "unsupported-api"
        if reason:
            row.update(routable=False, routable_reason=reason)
    if not prices:
        raise RuntimeError("byteplus: no live priced models " + _unpriced_summary(payload["data"], rows))
    return prices, rows


def _unpriced_summary(sources: list[Any], rows: dict[str, dict[str, Any]]) -> str:
    """Why nothing was priced, compact and free of secrets, for the refresh log.

    The authenticated catalog cannot be read without the operator key, so a
    held refresh must say which rule rejected every row: counts by hold
    reason, plus the catalog's own status and domain vocabularies.
    """
    def vocabulary(field: str) -> list[str]:
        values = {str(source.get(field)) for source in sources if isinstance(source, dict)}
        return sorted(value[:24] for value in values if re.fullmatch(r"[A-Za-z0-9 _.-]*", value))[:6]

    reasons: dict[str, int] = {}
    for row in rows.values():
        reason = str(row.get("routable_reason", "priced"))
        reasons[reason] = reasons.get(reason, 0) + 1
    return (
        f"(rows={len(sources)} reasons={dict(sorted(reasons.items()))} "
        f"statuses={vocabulary('status')} domains={vocabulary('domain')})"
    )


def fetch() -> ProviderPricingResult:
    global _DISCOVERED_ROWS  # noqa: PLW0603
    _DISCOVERED_ROWS = {}
    UPSTREAM_ID_MAP.clear()
    key = os.environ.get("BYTEPLUS_API_KEY", "").strip()
    if not key:
        raise RuntimeError("byteplus: BYTEPLUS_API_KEY is required")
    prices, rows = discover(fetch_json(URL, extra_headers={"Authorization": f"Bearer {key}"}), pricing_markdown(fetch_html(PRICING_URL)))
    chats = {key for key in prices if rows[key].get("model_type") == "chat"}
    needs_canary = models_requiring_canary(MANIFEST_PATH, chats)
    needs_canary |= models_requiring_canary(MANIFEST_PATH, chats, failure_reason="conflicting-standard-price")
    if NATIVE_ROUTES_DEPLOYED:
        needs_canary |= models_requiring_canary(
            MANIFEST_PATH, chats, failure_reason="gateway-upgrade-required",
        )
    checked = sorted(needs_canary)
    def probe(model_id: str) -> bool:
        return probe_openai_chat(base_url=BASE_URL, api_key=key, model=rows[model_id]["upstream_id"],
                                 max_tokens=512, expected_content="PONG", prompt="Reply with exactly PONG and nothing else.",
                                 require_model_match=True, require_usage=True, require_visible_content=True)
    with ThreadPoolExecutor(max_workers=3) as pool:
        healthy = {model_id for model_id, passed in zip(checked, pool.map(probe, checked), strict=True) if passed}
    apply_canary_results(rows, checked_model_ids=checked, healthy_model_ids=healthy)
    guard_fixed_output_prices(MANIFEST_PATH, rows)
    UPSTREAM_ID_MAP.update({model_id: row["upstream_id"] for model_id, row in rows.items()})
    _DISCOVERED_ROWS = rows
    return ProviderPricingResult(slug=SLUG, prices=prices, source="api", fetched_url=PRICING_URL,
                                 price_index_model_ids=frozenset(chats), notes=[f"{len(healthy)}/{len(checked)} new chat canaries passed"])


def write_provider_manifest(result: ProviderPricingResult) -> list[str]:
    if not _DISCOVERED_ROWS:
        raise RuntimeError("byteplus: fetch must succeed before writing manifest")
    holds = {} if NATIVE_ROUTES_DEPLOYED else {
        model_id: "gateway-upgrade-required" for model_id in result.prices
        if _DISCOVERED_ROWS[model_id].get("routable_reason") in {None, "gateway-upgrade-required"}
    }
    return write_discovered_chat_manifest(result, manifest_path=MANIFEST_PATH, discovered_rows=_DISCOVERED_ROWS,
                                          source_url=URL, pricing_source_url=PRICING_URL, operator_hold_reasons=holds)
