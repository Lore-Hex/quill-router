# LLM-MAINTAINED FILE — re-validated every hour by scripts/pricing/refresh.py.
#
# Parses the server-rendered page at ai.google.dev/gemini-api/docs/pricing.
# The official redirect now serves Markdoc tabs/tables. Retain Markdown and
# full HTML support for older captured fixtures.
"""Google Gemini Standard pricing from Markdoc, Markdown, and HTML."""

from __future__ import annotations

import re

from bs4 import BeautifulSoup, Tag

# Markdown heading text → OR-canonical id. Only generative text models we
# surface in OpenRouter land in here; multimodal-only (TTS, image, embedding,
# video, live-audio) models are intentionally skipped by returning None from
# the fallback regex below.
_NAME_TO_OR_ID = {
    "Gemini Helium": "google/gemini-helium",
    "Gemini 4 Hydrogen": "google/gemini-4-hydrogen",
    "Gemini 4 Carbon": "google/gemini-4-carbon",
    "Gemini 4 Argon": "google/gemini-4-argon",
    "Gemini 4 Neon": "google/gemini-4-neon",
    "Gemini 3.8 Flash": "google/gemini-3.8-flash",
    "Gemini 3.6 Flash": "google/gemini-3.6-flash",
    "Gemini 3.5 Flash": "google/gemini-3.5-flash",
    "Gemini 3.5 Flash-Lite": "google/gemini-3.5-flash-lite",
    "Gemini 3.1 Flash-Lite": "google/gemini-3.1-flash-lite",
    "Gemini 3.1 Flash-Lite Preview": "google/gemini-3.1-flash-lite-preview",
    "Gemini 3.1 Pro Preview": "google/gemini-3.1-pro-preview",
    "Gemini 3 Flash Preview": "google/gemini-3-flash-preview",
    "Gemini 2.5 Pro": "google/gemini-2.5-pro",
    "Gemini 2.5 Flash": "google/gemini-2.5-flash",
    "Gemini 2.5 Flash-Lite": "google/gemini-2.5-flash-lite",
    "Gemini 2.0 Flash": "google/gemini-2.0-flash-001",
    "Gemini 2.0 Flash-Lite": "google/gemini-2.0-flash-lite-001",
    "Gemini 1.5 Pro": "google/gemini-1.5-pro",
    "Gemini 1.5 Flash": "google/gemini-1.5-flash",
    # A generateContent vision-language model with ordinary text-token rows.
    # Exact headings here win over the media skip list; the streaming variant
    # ("Gemini Robotics ER 2 Streaming Preview") stays skipped.
    "Gemini Robotics ER 2 Preview": "google/gemini-robotics-er-2-preview",
    # Lyria 4 is Google's music/audio generation model. It appears on the
    # pricing page but is media-only. We map it so discovery sees it, but
    # the skip-substring filter below ignores the heading; the explicit map
    # entry lets us keep the model on the OR-id ledger via a thin stub row.
    "Lyria 4": "google/lyria-4",
}

_STANDARD_MODEL_HEADING_RE = re.compile(
    r"^Gemini\s+(?:(?P<family>Argon|Nova)\s+)?"
    r"(?P<version>\d+(?:\.\d+)?)\s+"
    r"(?P<variant>Pro|Flash(?:[ -]Lite)?|Argon|Carbon|Hydrogen|Neon)$",
    re.IGNORECASE,
)

# Headings we never want to try to parse as a text pricing table, because
# their row shape differs (per-second video, per-request song, per-image, etc.)
# Gemini Omni is Google's video generation and editing family: its rows price
# text tokens beside video output, and the API serves it only through the
# Interactions API, never generateContent or chat/completions ("This model only
# supports Interactions API.", Sentry QUILL-ROUTER-GG). Pricing it here made
# google/gemini-omni-1.1-flash a routable chat route that failed every request.
_SKIP_HEADING_SUBSTRINGS = (
    "omni",
    "tts",
    "image",
    "nano banana",
    "veo",
    "embedding",
    "live",
    "transcribe",
    "robotics",
    "gemma",
    "pricing for",
    "notes",
)

# Media-only models (music, video, images) that we still want to surface for
# discovery completeness even though they don't have token-based pricing.
# Headings here get mapped to OR ids and produce a placeholder price entry
# (prompt/completion both 0) rather than being silently skipped.
_MEDIA_ONLY_HEADINGS = {
    "Lyria 4": "google/lyria-4",
}


def _model_id_from_heading(heading: str) -> str | None:
    """Map stable Gemini pricing headings without a per-release code edit."""

    anchor = re.search(r'\{%\s*id="([^"]+)"\s*%\}\s*$', heading)
    cleaned = (heading[:anchor.start()] if anchor else heading).strip()
    mapped = _NAME_TO_OR_ID.get(cleaned)
    # AI Studio now omits "4" in element titles but not in their IDs.
    # Helium never had the number. Never infer a tariff across those IDs.
    short = re.fullmatch(r"Gemini ([A-Za-z]+)", cleaned)
    if short and anchor:
        mapped = mapped or _NAME_TO_OR_ID.get("Gemini 4 " + short.group(1))
        if mapped != "google/" + anchor.group(1):
            return None
    if mapped is not None:
        # Media-only entries must not go through the token-row pricing path.
        if cleaned in _MEDIA_ONLY_HEADINGS:
            return None
        return mapped
    lowered = cleaned.casefold()
    for banned in _SKIP_HEADING_SUBSTRINGS:
        if banned in lowered:
            return None
    match = _STANDARD_MODEL_HEADING_RE.fullmatch(cleaned)
    if match is None:
        return None
    variant = match.group("variant").casefold().replace(" ", "-")
    family = match.group("family")
    version = match.group("version")
    if family:
        return f"google/gemini-{family.casefold()}-{version}-{variant}"
    return f"google/gemini-{version}-{variant}"


# "$1.25, prompts <= 200k tokens $2.50, prompts > 200k tokens" — a
# tiered price line with an explicit threshold.
_TIERED_PRICE_RE = re.compile(
    r"\$([\d.]+)\s*,?\s*prompts?\s*(?:<=?|≤)\s*([\d.,]+)\s*([kKmM])?\s*tokens?"
    r".*?\$([\d.]+)\s*,?\s*prompts?\s*>\s*[\d.,]+\s*[kKmM]?",
    re.IGNORECASE | re.DOTALL,
)

_ANY_DOLLAR_RE = re.compile(r"\$([\d.]+)")


def _parse_threshold(value: str, unit: str | None) -> int:
    """Convert 200, 200k, 1M etc. to an integer token count."""
    cleaned = value.replace(",", "")
    try:
        n = float(cleaned)
    except ValueError:
        return 0
    multiplier = 1
    if unit:
        if unit.lower() == "k":
            multiplier = 1_000
        elif unit.lower() == "m":
            multiplier = 1_000_000
    return int(n * multiplier)


def _to_micro_per_m(usd: str) -> int:
    return int(round(float(usd) * 1_000_000))


def _parse_price_cell(text: str) -> tuple[list[tuple[int | None, int]], bool]:
    """Parse a Gemini "Paid Tier" cell. Returns (tier_list, was_tiered)."""
    # Markdoc can retain HTML entities in comparisons even after normalization.
    text = BeautifulSoup(text, "html.parser").get_text(" ", strip=True)
    # Cache storage rent is not a cache-read token rate (and has its own dates).
    text = re.sub(
        r"\$[\d.]+\s*/\s*1,000,000\s+tokens\s+per\s+hour\b.*", "", text, flags=re.IGNORECASE
    )
    if re.search(r"\b(?:through|starting)\b", text, re.IGNORECASE):
        raise ValueError("gemini: dated prices require provider-owned date selection")
    tiered_match = _TIERED_PRICE_RE.search(text)
    if tiered_match:
        low_usd, threshold_value, threshold_unit, high_usd = tiered_match.groups()
        threshold = _parse_threshold(threshold_value, threshold_unit)
        return (
            [
                (threshold, _to_micro_per_m(low_usd)),
                (None, _to_micro_per_m(high_usd)),
            ],
            True,
        )
    lowered = text.casefold()
    if "free" in lowered or "not available" in lowered:
        return [], False
    flat_match = _ANY_DOLLAR_RE.search(text)
    if flat_match:
        return [(None, _to_micro_per_m(flat_match.group(1)))], False
    return [], False


def _price_from_rows(rows: list[tuple[str, str]]) -> dict[str, object] | None:
    """Build one model price from label/paid-tier cell pairs."""

    prompt_tiers: list[tuple[int | None, int]] = []
    completion_tiers: list[tuple[int | None, int]] = []
    cached_tiers: list[tuple[int | None, int]] = []
    for raw_label, paid_cell in rows:
        label = raw_label.casefold()
        if "input price" in label and not prompt_tiers:
            prompt_tiers, _ = _parse_price_cell(paid_cell)
        elif "output price" in label and not completion_tiers:
            completion_tiers, _ = _parse_price_cell(paid_cell)
        elif "context caching price" in label and not cached_tiers:
            cached_tiers, _ = _parse_price_cell(paid_cell)
    if not prompt_tiers or not completion_tiers:
        return None

    if len(prompt_tiers) != len(completion_tiers) or any(
        prompt[0] != completion[0]
        for prompt, completion in zip(prompt_tiers, completion_tiers, strict=False)
    ):
        return None

    tiers: list[dict[str, int | None]] = []
    for index, ((threshold, prompt_micro), (_threshold, completion_micro)) in enumerate(
        zip(prompt_tiers, completion_tiers, strict=False)
    ):
        tier: dict[str, int | None] = {
            "max_prompt_tokens": threshold,
            "prompt_micro_per_m": prompt_micro,
            "completion_micro_per_m": completion_micro,
        }
        if len(cached_tiers) == len(prompt_tiers):
            cached_threshold, cached_micro = cached_tiers[index]
            if cached_threshold == threshold:
                tier["prompt_cached_micro_per_m"] = cached_micro
        tiers.append(tier)

    if len(tiers) > 1:
        return {"tiers": tiers}
    only = tiers[0]
    price: dict[str, object] = {
        "prompt_micro_per_m": only["prompt_micro_per_m"],
        "completion_micro_per_m": only["completion_micro_per_m"],
    }
    if "prompt_cached_micro_per_m" in only:
        price["prompt_cached_micro_per_m"] = only["prompt_cached_micro_per_m"]
    return price


def _media_only_entries(source: str) -> dict[str, dict[str, object]]:
    """Return placeholder price rows for media-only headings seen in source."""

    out: dict[str, dict[str, object]] = {}
    for heading, or_id in _MEDIA_ONLY_HEADINGS.items():
        if re.search(r"(?m)^#{2,3}\s+" + re.escape(heading) + r"\b", source):
            out[or_id] = {
                "prompt_micro_per_m": 0,
                "completion_micro_per_m": 0,
            }
            continue
        # Also look for the heading inside rendered HTML.
        if re.search(
            r"<h[23][^>]*>\s*" + re.escape(heading) + r"\s*<",
            source,
            re.IGNORECASE,
        ):
            out[or_id] = {
                "prompt_micro_per_m": 0,
                "completion_micro_per_m": 0,
            }
    return out


def _parse_markdown(md: str) -> dict[str, dict[str, object]]:
    """Walk every "## Heading" and consume the first markdown table under it.

    The Gemini pricing page emits multiple tables per model (Standard, Batch,
    Flex, Priority). We take the first (Standard) and ignore the rest.
    """

    out: dict[str, dict[str, object]] = {}
    sections = re.split(r"(?m)^## ", md)
    for section in sections:
        if not section:
            continue
        first_newline = section.find("\n")
        if first_newline == -1:
            continue
        heading = section[:first_newline].strip()
        or_id = _model_id_from_heading(heading)
        if or_id is None:
            continue
        body = section[first_newline + 1 :]
        rows: list[tuple[str, str]] = []
        found_table = False
        for line in body.splitlines():
            if not line.startswith("|"):
                if found_table:
                    break
                continue
            found_table = True
            cells = [c.strip() for c in line.strip("|").split("|")]
            if len(cells) < 3:
                continue
            rows.append((cells[0], cells[-1]))
        price = _price_from_rows(rows)
        if price is not None and or_id not in out:
            out[or_id] = price
    out.update(_media_only_entries(md))
    return out


def _parse_markdoc(source: str) -> dict[str, dict[str, object]]:
    out: dict[str, dict[str, object]] = {}
    for section in re.split(r"(?m)^## ", source):
        heading, separator, body = section.partition("\n")
        or_id = _model_id_from_heading(heading)
        if not separator or or_id is None:
            continue
        # Select the named Standard tab, not whichever tariff appears first.
        standard = re.search(
            r'\{%\s*tab\s+title="Standard"\s*%\}(.*?)\{%\s*/tab\s*%\}',
            body,
            re.DOTALL,
        )
        if standard is None:
            continue
        table = re.search(r"\{%\s*table\s*%\}(.*?)\{%\s*/table\s*%\}", standard.group(1), re.DOTALL)
        if table is None:
            continue
        rows: list[tuple[str, str]] = []
        for row in re.split(r"(?m)^[ \t]*---[ \t]*$", table.group(1)):
            cells = re.split(r"(?m)^[ \t]*\* ", row)[1:]
            if len(cells) == 3:
                rows.append((cells[0].strip(), cells[2].strip()))
        price = _price_from_rows(rows)
        if price is not None and or_id not in out:
            out[or_id] = price
    out.update(_media_only_entries(source))
    return out


def _standard_table(heading: Tag) -> Tag | None:
    """Return the official page's Standard table before the next model."""

    in_standard_section = False
    for element in heading.find_all_next(["h2", "h3", "table"]):
        if not isinstance(element, Tag):
            continue
        if element.name == "h2":
            return None
        if element.name == "h3":
            in_standard_section = element.get_text(" ", strip=True).casefold() == "standard"
            continue
        if element.name == "table" and in_standard_section:
            return element
    return None


def _parse_html(html: str) -> dict[str, dict[str, object]]:
    out: dict[str, dict[str, object]] = {}
    soup = BeautifulSoup(html, "html.parser")
    for heading in soup.find_all("h2"):
        if not isinstance(heading, Tag):
            continue
        or_id = _model_id_from_heading(heading.get_text(" ", strip=True))
        if or_id is None:
            continue
        table = _standard_table(heading)
        if table is None:
            continue
        rows: list[tuple[str, str]] = []
        for row in table.find_all("tr"):
            cells = row.find_all(["th", "td"], recursive=False)
            if len(cells) < 3:
                continue
            rows.append(
                (
                    cells[0].get_text(" ", strip=True),
                    cells[-1].get_text(" ", strip=True),
                )
            )
        price = _price_from_rows(rows)
        if price is not None and or_id not in out:
            out[or_id] = price
    out.update(_media_only_entries(html))
    return out


def parse(html: str) -> dict:
    """Parse Gemini pricing from the official page or a legacy HTML fixture."""

    if re.search(r"<h2\b", html, re.IGNORECASE) and re.search(r"<table\b", html, re.IGNORECASE):
        return _parse_html(html)
    if re.search(r"\{%\s*(?:tabs?|table)\b", html):
        return _parse_markdoc(html)
    return _parse_markdown(html)
