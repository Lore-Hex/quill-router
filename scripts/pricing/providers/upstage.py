"""Upstage Solar authenticated catalog joined to official token prices."""

import json
import re
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from bs4 import BeautifulSoup

from scripts.pricing.base import ModelPrice, ProviderPricingResult, fetch_html
from scripts.pricing.providers._direct_openai import DirectOpenAIProvider, DirectOpenAIProviderSpec
from trusted_router import refreshed_data
from trusted_router.provider_contracts import SOLAR_DECISIONS

SLUG = "upstage"
BASE_URL = "https://api.upstage.ai/v1"
URL = f"{BASE_URL}/models"
PRICING_URL = "https://www.upstage.ai/pricing/api"
MANIFEST_PATH = refreshed_data.PROVIDER_MODELS / "upstage.json"
MANIFEST_STALE_FALLBACK = True
_PINNED_SOLAR = {
    "solar-pro4-260806": "upstage/solar-pro4",
    "solar-mini-4-5-261203": "upstage/solar-mini-4-5",
}
EXPLICIT_MODEL_MAP = {
    **{native: f"upstage/{native}" for native in _PINNED_SOLAR},
    **{mid.removeprefix("upstage/"): mid for mid in SOLAR_DECISIONS},
    "solar-mini-4-5": "upstage/solar-mini-4-5",
    "solar-pro2": "upstage/solar-pro2",
    "solar-pro3": "upstage/solar-pro3",
    "solar-pro4": "upstage/solar-pro4",
}

_DISPLAY_MODEL_MAP = {
    "Solar Mini 4.5": "upstage/solar-mini-4-5",
    "Solar Pro 2": "upstage/solar-pro2",
    "Solar Pro 3": "upstage/solar-pro3",
    "Solar Pro 4": "upstage/solar-pro4",
}
_PRICING_VALID_UNTIL: datetime | None = None


def _micro_per_m(raw: str) -> int:
    if re.fullmatch(r"[0-9]+(?:\.[0-9]{1,6})?", raw) is None:
        raise RuntimeError("upstage: invalid token price")
    return int(Decimal(raw) * Decimal(1_000_000))


_PRICE_AXES = frozenset({"input", "cached", "output"})
# Contributor mode is a separate model, `<model>-contributor`, whose prompts and
# responses Upstage stores and trains on (console.upstage.ai/docs/guides/
# contributor-mode). TrustedRouter never routes it, so its prices (and the link
# that explains them) are shape-checked and never price the standard model.
_CONTRIBUTOR_PRICE_KEYS = frozenset({"c-input", "c-cached", "c-output"})
_CONTRIBUTOR_DOC_KEY = "c-doc"
# When the contributor rates end (since 2026-12). It never ends a standard rate.
_CONTRIBUTOR_UNTIL_KEY = "c-until"

_Window = tuple[datetime, datetime | None, dict[str, int]]


def _promotion_window(line: str) -> _Window:
    parts = line.strip().split("|")
    if len(parts) < 3:
        raise RuntimeError("upstage: malformed promotion schedule")
    try:
        start = datetime.fromisoformat(parts[0].replace("Z", "+00:00"))
        end = datetime.fromisoformat(parts[1].replace("Z", "+00:00")) if parts[1] else None
    except ValueError as exc:
        raise RuntimeError("upstage: malformed promotion dates") from exc
    if start.tzinfo is None or (end is not None and (end.tzinfo is None or start >= end)):
        raise RuntimeError("upstage: invalid promotion dates")
    if parts[2:] == ["free"]:
        return start, end, dict.fromkeys(_PRICE_AXES, 0)
    axes: dict[str, int] = {}
    seen: set[str] = set()
    for part in parts[2:]:
        key, sep, value = part.partition("=")
        if not sep or not value or key in seen:
            raise RuntimeError("upstage: invalid promotion prices")
        seen.add(key)
        if key == "note":
            # Display hint (`note=short` hides the next window's announcement).
            continue
        if key in _CONTRIBUTOR_PRICE_KEYS:
            _micro_per_m(value)
            continue
        if key == _CONTRIBUTOR_UNTIL_KEY:
            try:
                until = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError as exc:
                raise RuntimeError("upstage: invalid contributor-mode end") from exc
            if until.tzinfo is None:
                raise RuntimeError("upstage: invalid contributor-mode end")
            continue
        if key == _CONTRIBUTOR_DOC_KEY:
            if not value.startswith("https://"):
                raise RuntimeError("upstage: invalid contributor-mode link")
            continue
        if key not in _PRICE_AXES:
            # An unknown axis may be a surcharge this parser cannot bill.
            raise RuntimeError("upstage: invalid promotion prices")
        axes[key] = _micro_per_m(value)
    if set(axes) != _PRICE_AXES:
        raise RuntimeError("upstage: incomplete promotion prices")
    if axes["cached"] > axes["input"]:
        raise RuntimeError("upstage: cached price exceeds input price")
    return start, end, axes


def _rates_open_at(windows: list[_Window], at: datetime) -> list[dict[str, int]]:
    """The rates of the window that started last among those open then: none,
    one, or several that disagree."""
    open_then = [(start, axes) for start, end, axes in windows if start <= at and (end is None or at < end)]
    latest = max((start for start, _ in open_then), default=None)
    rates: list[dict[str, int]] = []
    for start, axes in open_then:
        if start == latest and axes not in rates:
            rates.append(axes)
    return rates


def _promotion(
    source: str, now: datetime, model_id: str
) -> tuple[dict[str, int] | None, datetime | None]:
    """Return the promotional rates in force at ``now`` and the next change.

    Windows may overlap. The page's own promotion script decides which one a
    visitor sees: among the windows open at an instant, the one that started
    later wins. So an open-ended window runs until a later window starts and
    resumes if that later window has an end date. Two open windows with the
    same start and different prices have no winner. That fails the whole page,
    which keeps the last manifest and its deadline. Withholding one model
    instead would leave its old row routable at the old price.
    """

    windows = [_promotion_window(line) for line in source.splitlines() if line.strip()]
    active = _rates_open_at(windows, now)
    if len(active) > 1:
        started = max(start for start, end, _ in windows if start <= now and (end is None or now < end))
        raise RuntimeError(
            f"upstage: promotion windows starting {started.isoformat()} "
            f"disagree on price for {model_id}"
        )
    # A start or an end is a price change when the rates are others from then
    # on; so is the start of a tie, whose rates nobody knows. The manifest
    # stops selling at that moment. A window that repeats the rates in force
    # (Solar Mini 4.5 from 2027-01-04, for new contributor rates) must not stop it.
    changes = [
        moment for start, end, _ in windows for moment in (start, end)
        if moment is not None and moment > now and _rates_open_at(windows, moment) != active
    ]
    return (active[0] if active else None), min(changes, default=None)


def _parse_pricing_document(
    source: str, *, now: datetime
) -> tuple[dict[str, ModelPrice], datetime | None]:
    soup = BeautifulSoup(source, "html.parser")
    prices: dict[str, ModelPrice] = {}
    deadline = None
    for card in soup.select(".pricing-card-v2"):
        heading = card.find("h4")
        if heading is None:
            continue
        model_id = _DISPLAY_MODEL_MAP.get(heading.get_text(" ", strip=True))
        if model_id is None:
            continue
        axes: dict[str, int] = {}
        for feature in card.select(".pricing-feature-v2"):
            rate = feature.select_one("[data-rate]")
            if rate is not None:
                axis = rate.get("data-rate")
                unit = feature.select_one("[data-rate-unit]")
                if axis not in {"input", "cached", "output"} or unit is None or unit.get_text(" ", strip=True) != "1M tokens":
                    raise RuntimeError(f"upstage: invalid rate axis or unit for {model_id}")
                if axis in axes:
                    raise RuntimeError(f"upstage: duplicate rate axis for {model_id}")
                axes[str(axis)] = _micro_per_m(rate.get_text(strip=True))
                continue
            text = feature.get_text(" ", strip=True)
            match = re.search(r"\$([0-9]+(?:\.[0-9]+)?)\s*/\s*1M tokens", text)
            if match is None:
                continue
            if text.startswith("Input(Cached)"):
                axes["cached"] = _micro_per_m(match.group(1))
            elif text.startswith("Input"):
                axes["input"] = _micro_per_m(match.group(1))
            elif text.startswith("Output"):
                axes["output"] = _micro_per_m(match.group(1))
        if set(axes) != {"input", "cached", "output"}:
            raise RuntimeError(f"upstage: incomplete pricing card for {model_id}")
        schedules = card.select('[data-promo="schedule"]')
        if len(schedules) > 1:
            raise RuntimeError(f"upstage: duplicate promotion schedules for {model_id}")
        if schedules:
            promoted, next_change = _promotion(schedules[0].get_text(), now, model_id)
            if promoted is not None:
                axes = promoted
            if next_change is not None and (deadline is None or next_change < deadline):
                deadline = next_change
        if axes["cached"] > axes["input"]:
            raise RuntimeError(f"upstage: cached price exceeds input price for {model_id}")
        price = ModelPrice(
            axes["input"],
            axes["output"],
            prompt_cached_micro_per_m=axes["cached"],
        )
        if model_id in prices and prices[model_id] != price:
            raise RuntimeError(f"upstage: conflicting prices for {model_id}")
        prices[model_id] = price
    if not prices:
        raise RuntimeError("upstage: no documented token prices")
    return prices, deadline


def _parse_pricing(source: str) -> dict[str, ModelPrice]:
    return _parse_pricing_document(source, now=datetime.now(UTC))[0]


def _load_prices() -> dict[str, ModelPrice]:
    global _PRICING_VALID_UNTIL
    _PRICING_VALID_UNTIL = None
    prices, _PRICING_VALID_UNTIL = _parse_pricing_document(
        fetch_html(PRICING_URL), now=datetime.now(UTC)
    )
    # Only the two standard snapshots share the live family rate and expiry.
    # Contributor endpoints have different pricing and data handling.
    for native, family in _PINNED_SOLAR.items():
        if family in prices:
            prices[EXPLICIT_MODEL_MAP[native]] = prices[family]
    return prices


_decisions: set[str] = set()


def _split_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    _decisions.clear()
    chat = []
    for row in rows:
        mid = f"upstage/{row.get('id')}"
        if mid in SOLAR_DECISIONS:
            _decisions.add(mid)
        else:
            chat.append(row)
    return chat


def _decision_input_rate(mid: str, source: str) -> int:
    """Only a uniform token meter can be represented by the Decide adapter."""
    page = BeautifulSoup(source, "html.parser")
    title = mid.removeprefix("upstage/").replace("-", " ").title()
    if not page.title or page.title.get_text(strip=True).partition("|")[0].strip() != title:
        raise ValueError(f"upstage: wrong decision price card for {mid}")
    axes: dict[str, str] = {}
    for label in page.select("span.detail"):
        name = label.get_text(strip=True)
        if not name.endswith(" Token"):
            continue
        if name in axes or label.parent is None:
            raise ValueError(f"upstage: ambiguous decision price for {mid}")
        axes[name] = label.parent.get_text(strip=True).removesuffix(name)
    if set(axes) != {"Input Token", "Cached Token", "Output Token"} or axes["Output Token"] != "Free":
        raise ValueError(f"upstage: unsupported decision meter for {mid}")
    match = re.fullmatch(r"\$(\d+(?:\.\d+)?)/1M tokens", axes["Input Token"])
    if not match or axes["Input Token"] != axes["Cached Token"] or not (rate := _micro_per_m(match[1])):
        raise ValueError(f"upstage: unsupported decision input price for {mid}")
    return rate


def decision_row(mid: str) -> dict[str, Any]:
    if mid not in SOLAR_DECISIONS:
        raise ValueError("unreviewed Upstage decision model")
    native = mid.removeprefix("upstage/")
    url = f"https://console.upstage.ai/docs/models/{native}"
    rate = _decision_input_rate(mid, fetch_html(url))
    return {
        "id": mid, "upstream_id": native, "title": native, "display_name": native.replace("-", " ").title(),
        "model_type": "decision", "input_modalities": ["text"], "output_modalities": ["decision"],
        "endpoints": ["decide"], "context_length": 512000, "status": 1, "routable": True,
        "supported_features": [], "supported_sampling_parameters": [],
        "pricing_source": url, "input_token_price_per_m": rate, "output_token_price_per_m": 0,
    }


CATALOG = DirectOpenAIProvider(
    DirectOpenAIProviderSpec(
        slug=SLUG,
        base_url=BASE_URL,
        api_key_env="UPSTAGE_API_KEY",
        explicit_model_map=EXPLICIT_MODEL_MAP,
        price_loader=_load_prices,
        normalize_rows=_split_rows,
        canary_max_tokens=96,
        canary_require_visible_content=True,
        canary_require_usage=True,
        expected_models=("upstage/solar-pro4",),
        pricing_source_url=PRICING_URL,
    ),
    manifest_path=MANIFEST_PATH,
)
UPSTREAM_ID_MAP = CATALOG.upstream_id_map


def fetch() -> ProviderPricingResult:
    # Include typed prices before validation and spike checks, never at write time.
    result = CATALOG.fetch()
    for mid in sorted(_decisions):
        row = decision_row(mid)
        CATALOG.discovered_rows[mid] = row
        CATALOG.upstream_id_map[mid] = row["upstream_id"]
        result.prices[mid] = ModelPrice(row["input_token_price_per_m"], 0)
    return result


def write_provider_manifest(result: ProviderPricingResult) -> list[str]:
    before = CATALOG.manifest_path.read_bytes() if CATALOG.manifest_path.exists() else None
    notes = CATALOG.write_provider_manifest(result)
    if before == CATALOG.manifest_path.read_bytes():
        # A guarded/no-op write must not extend an old promotion's lifetime.
        return notes
    raw = json.loads(CATALOG.manifest_path.read_text(encoding="utf-8"))
    if _PRICING_VALID_UNTIL is None:
        raw.pop("pricing_valid_until", None)
    else:
        raw["pricing_valid_until"] = _PRICING_VALID_UNTIL.isoformat()
    CATALOG.manifest_path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
    return notes
