"""Refresh speech tariffs independently of the language-model pricing pipeline.

Every price page is one source. A source that fails to fetch, parse, or pass
the price-change review keeps its last published prices and is reported under
the same "Held for price review" heading refresh.py uses, while the other
sources publish. A strict majority of sources failing publishes nothing.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Collection
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import requests
from bs4 import BeautifulSoup, Tag

from scripts.pricing.base import safe_exception_summary
from scripts.pricing.catalog_pages import collect_text_pages, lists_endpoint
from scripts.pricing.gemini_prices import standard_document
from scripts.pricing.hand_read import hand_read
from trusted_router import refreshed_data
from trusted_router.pricing_approvals import approved_dated_price_transition
from trusted_router.provider_contracts import DEEPINFRA_TTS_NATIVE, FISH_SPEECH
from trusted_router.provider_lifecycle import MISTRAL_VOXTRAL_TTS_2603_RETIREMENT_AT
from trusted_router.speech import DRAMA_PROMO_END, DRAMA_PROMO_RATE, FISH_PRICE_URL

HELD_FOR_REVIEW_HEADING = "Held for price review (last published prices kept):"
SOURCES = {
    "x-ai/grok-voice-tts-1.0": "https://docs.x.ai/developers/models/text-to-speech",
    "mistralai/voxtral-mini-tts-2603": "https://docs.mistral.ai/inference/pricing",
}
SNAPSHOT = refreshed_data.DIRECTORY / "speech_pricing.json"
GEMINI_URL = "https://ai.google.dev/gemini-api/docs/pricing"
ELEVENLABS_URL = "https://elevenlabs.io/pricing/api"
MINIMAX_URL = "https://platform.minimax.io/docs/pricing/overview.md"
MICROSOFT_URL = "https://microsoft.ai/news/our-first-streaming-transcription-model/"
TINFOIL_URL = "https://inference.tinfoil.sh/v1/models"
MISTRAL_MODELS_URL = "https://docs.mistral.ai/models"


class MissingSpeechTariff(ValueError):
    """The price page no longer lists the model at all (not a malformed row)."""


def parse_deepinfra_character_prices(raw: str) -> dict[str, int]:
    rows = json.loads(raw, parse_float=Decimal)
    if not isinstance(rows, list):
        raise ValueError("Invalid DeepInfra speech inventory")
    rates = {}
    for mid, native in DEEPINFRA_TTS_NATIVE.items():
        matches = [r for r in rows if isinstance(r, dict) and r.get("model_name") == native]
        if len(matches) != 1:
            raise MissingSpeechTariff("Missing or duplicate DeepInfra speech tariff")
        row = matches[0]
        price = row.get("pricing")
        if (row.get("type") != "text-to-speech" or any(row.get(k) for k in ("private", "deprecated", "replaced_by"))
                or not isinstance(price, dict) or price.get("type") != "input_character_length"
                or any(price.get(k) for k in ("discount", "table"))):
            raise ValueError("Unsupported DeepInfra speech unit or lifecycle")
        value = price.get("cents_per_input_chars")
        if type(value) not in (int, Decimal):
            raise ValueError("Invalid DeepInfra character tariff")
        micro_per_m = Decimal(value) * 10_000_000_000
        if not micro_per_m.is_finite() or micro_per_m <= 0 or micro_per_m != micro_per_m.to_integral_value():
            raise ValueError("Invalid DeepInfra character rate")
        rates[mid] = int(micro_per_m)
    return rates


def parse_tinfoil_request_prices(raw: str) -> dict[str, int]:
    payload = json.loads(raw, parse_float=Decimal)
    rows = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        raise ValueError("Missing Tinfoil speech catalog")
    names = {"qwen3-tts": "qwen/qwen3-tts", "voxtral-tts": "mistralai/voxtral-4b-tts-2603"}
    prices = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("id") not in names:
            continue
        model = names[row["id"]]
        pricing = row.get("pricing")
        if (
            model in prices or row.get("type") != "tts"
            or not lists_endpoint(row, "/v1/audio/speech")
            or not isinstance(pricing, dict)
            or pricing.get("inputTokenPricePer1M") != 0
            or pricing.get("outputTokenPricePer1M") != 0
        ):
            raise ValueError("Conflicting Tinfoil speech billing contract")
        price = pricing.get("requestPrice")
        if isinstance(price, bool) or not isinstance(price, (int, Decimal)):
            raise ValueError("Missing Tinfoil per-request tariff")
        micro = Decimal(price) * 1_000_000
        if not micro.is_finite() or micro <= 0 or micro != micro.to_integral_value():
            raise ValueError("Invalid Tinfoil per-request tariff")
        prices[model] = int(micro)
    if set(prices) != set(names.values()):
        raise ValueError("Incomplete Tinfoil speech tariffs")
    return prices


# The synchronous API's name in the price table, with that table's number of
# columns: until December 2026, and since.
_MINIMAX_SYNC = {"**T2A** (Sync)": 4, "Synchronous Text to Speech": 3}


def parse_minimax_prices(markdown: str) -> dict[str, int]:
    wanted = {"speech-2.8-hd", "speech-2.8-turbo"}
    prices: dict[str, int] = {}
    for line in markdown.splitlines():
        if not line.startswith("|") or not line.rstrip().endswith("|"):
            continue
        cells = [s.strip() for s in line.strip().strip("|").split("|")]
        if len(cells) != _MINIMAX_SYNC.get(cells[0]) or cells[1] not in wanted:
            continue
        model = "minimax/" + cells[1]
        match = re.fullmatch(r"\\?\$(\d+(?:\.\d+)?)\s*/\s*M characters", cells[-1])
        if model in prices or not match:
            raise ValueError(f"Ambiguous MiniMax sync speech character tariff: {model}")
        micro = Decimal(match[1]) * 1_000_000
        if micro <= 0 or micro != int(micro):
            raise ValueError(f"Invalid MiniMax character tariff: {model}")
        prices[model] = int(micro)
    if len(prices) != len(wanted):
        raise ValueError("Missing MiniMax sync speech tariffs")
    return prices


def parse_elevenlabs_prices(html: str) -> dict[str, int]:
    soup = BeautifulSoup(html, "html.parser")
    prices = {}
    for name, models in (
        ("v3", ("eleven-v3",)),
        ("v4", ("eleven-v4",)),
        ("v4 Turbo", ("eleven-v4-turbo",)),
        ("v3 Conversational", ("eleven-v3-conversational",)),
        ("v2 Multilingual", ("eleven-multilingual-v2",)),
        ("Flash / Turbo", ("eleven-flash-v2", "eleven-flash-v2.5", "eleven-turbo-v2.5")),
    ):
        rates = set()
        for heading in soup.find_all("h3", string=name):
            for parent in heading.parents:
                text = parent.get_text(" ", strip=True)
                if "Price per 1K characters" not in text:
                    continue
                # Use the smallest price card, not the whole pricing page or
                # promotional v4 card. Multiple dollar amounts are ambiguous.
                matches = re.findall(r"\$(\d+(?:\.\d+)?)", text)
                if len(matches) != 1 or "Text to Speech" not in text:
                    raise ValueError(f"Conflicting ElevenLabs tariff: {name}")
                rate = Decimal(matches[0]) * 1000 * 1_000_000
                if rate <= 0 or rate != rate.to_integral_value():
                    raise ValueError("Invalid ElevenLabs tariff")
                rates.add(int(rate))
                break
        if len(rates) != 1:
            raise ValueError(f"Missing ElevenLabs character tariff: {name}")
        rate = rates.pop()
        prices.update({"elevenlabs/" + model: rate for model in models})
    return prices


def parse_microsoft_prices(html: str) -> dict[str, int]:
    # Bind each rate to its own article section, not a neighboring model.
    soup = BeautifulSoup(html, "html.parser")
    prices = {}
    for label, model in (
        ("MAI-Voice-2.1", "mai-voice-2.1"),
        ("MAI-Voice-2.1-Flash", "mai-voice-2.1-flash"),
    ):
        amounts = []
        for heading in soup.select("p.text-lead"):
            if heading.get_text(" ", strip=True).split(":", 1)[0] != label:
                continue
            for element in heading.next_siblings:
                if not isinstance(element, Tag):
                    continue
                if element.name in {"h2", "h3", "h4"} or "text-lead" in element.get("class", []):
                    break
                amounts.extend(re.findall(
                    r"\$(\d+(?:\.\d+)?) per 1M characters\b",
                    element.get_text(" ", strip=True),
                ))
        if len(amounts) != 1:
            raise ValueError(f"Missing or conflicting Microsoft speech tariff: {model}")
        rate = Decimal(amounts.pop()) * 1_000_000
        if rate <= 0 or rate != rate.to_integral_value():
            raise ValueError("Invalid Microsoft speech tariff")
        prices["microsoft/" + model] = int(rate)
    return prices


def parse_fish_byte_prices(markdown: str, *, now: datetime) -> dict[str, int]:
    text = markdown.replace("\\$", "$")
    prices = {}
    for mid, native in FISH_SPEECH.items():
        rows = re.findall(
            rf"(?m)^\| *`{re.escape(native)}`(?: \(recommended\))? *\| *\$([\d.]+) / M UTF-8 bytes *\| *$",
            text,
        )
        if len(rows) != 1:
            raise ValueError(f"Missing or ambiguous UTF-8 byte tariff for {mid}")
        micro = Decimal(rows[0]) * 1_000_000
        if micro <= 0 or micro != micro.to_integral_value():
            raise ValueError(f"Invalid byte tariff for {mid}")
        prices[mid] = int(micro)
    if now < DRAMA_PROMO_END:
        promo = ("Through December 14, 2026 (until December 15, 00:00 PT / 08:00 UTC), "
                 "`drama-3` is billed at a launch promotion price of "
                 f"${DRAMA_PROMO_RATE / 1_000_000:.2f} / M UTF-8 bytes, 80% off the list price above.")
        if promo not in " ".join(text.split()) or prices["fish-audio/drama-3"] != DRAMA_PROMO_RATE * 5:
            raise ValueError("Fish Audio launch terms changed; review byte tariff")
    return prices


_GEMINI_PREVIEW_SECTIONS = (
    ("Gemini 2.5 Flash Preview TTS", "gemini-2.5-flash-tts"),
    ("Gemini 2.5 Pro Preview TTS", "gemini-2.5-pro-tts"),
    ("Gemini 3.1 Flash TTS Preview", "gemini-3.1-flash-tts-preview"),
)
_GEMINI_SPEECH_SECTIONS = (
    ("Gemini 3.8 Flash TTS", "gemini-3.8-flash-tts"),
    ("Gemini 3.8 Flash-Lite TTS", "gemini-3.8-flash-lite-tts"),
)


def _gemini_html_standard_rows(html: str, name: str, model: str) -> tuple[str, list[list[str]]]:
    soup = BeautifulSoup(html, "html.parser")
    heading = next(
        (h for h in soup.find_all("h2") if h.get_text(" ", strip=True) == name), None
    )
    if heading is None:
        raise ValueError(f"Missing Gemini speech section: {model}")
    table = None
    standard = False
    for element in heading.find_all_next(["h2", "h3", "table"]):
        if element.name == "h2":
            break
        if element.name == "h3":
            standard = element.get_text(" ", strip=True) == "Standard"
        if element.name == "table" and standard:
            table = element
            break
    if table is None:
        raise ValueError(f"Missing Standard per-token speech pricing: {model}")
    rows = [
        [c.get_text(" ", strip=True) for c in row.find_all(["td", "th"], recursive=False)]
        for row in table.select("tr")
    ]
    return table.get_text(" ", strip=True), rows


def _gemini_markdoc_standard_rows(source: str, name: str, model: str) -> tuple[str, list[list[str]]]:
    # Since November 2026 ai.google.dev redirects to aistudio.google.com, which
    # serves the page's Markdoc source (text/markdown), not rendered HTML.
    sections = [
        body
        for heading, separator, body in (
            section.partition("\n") for section in re.split(r"(?m)^## ", source)[1:]
        )
        if separator and re.sub(r"\{%.*?%\}", "", heading).strip() == name
    ]
    if len(sections) != 1:
        raise ValueError(f"Missing Gemini speech section: {model}")
    standard = re.findall(
        r'\{%\s*tab\s+title="Standard"\s*%\}(.*?)\{%\s*/tab\s*%\}', sections[0], re.DOTALL
    )
    tables = (
        re.findall(r"\{%\s*table\s*%\}(.*?)\{%\s*/table\s*%\}", standard[0], re.DOTALL)
        if len(standard) == 1
        else []
    )
    if len(tables) != 1:
        raise ValueError(f"Missing Standard per-token speech pricing: {model}")
    rows = []
    for block in re.split(r"(?m)^[ \t]*---[ \t]*$", tables[0]):
        cells = re.split(r"(?m)^[ \t]*\* ", block)[1:]
        # Markdoc wraps one cell over several lines and marks footnotes inline.
        rows.append([" ".join(re.sub(r"\{%.*?%\}", "", cell).split()) for cell in cells])
    return " ".join(" ".join(row) for row in rows), rows


def parse_gemini_token_prices(
    html: str, *, today: date | None = None, include_previews: bool = False,
) -> dict[str, dict[str, int]]:
    """Read only Standard TTS tables, respecting Google's dated price schedule."""
    today = today or datetime.now(UTC).date()
    html = standard_document(html)
    markdoc = re.search(r"<h2\b", html, re.IGNORECASE) is None and re.search(
        r"\{%\s*(?:tabs?|table)\b", html
    ) is not None
    prices: dict[str, dict[str, int]] = {}
    sections = _GEMINI_SPEECH_SECTIONS + (_GEMINI_PREVIEW_SECTIONS if include_previews else ())
    for name, model in sections:
        table_text, table_rows = (
            _gemini_markdoc_standard_rows(html, name, model)
            if markdoc
            else _gemini_html_standard_rows(html, name, model)
        )
        if "per 1M tokens in USD" not in table_text:
            raise ValueError(f"Missing Standard per-token speech pricing: {model}")
        rates: dict[str, int] = {}
        for cells in table_rows:
            if len(cells) != 3 or cells[0] not in {"Input price", "Output price"}:
                continue
            kind = "input" if cells[0] == "Input price" else "output"
            modality = "text" if kind == "input" else "audio"
            candidates: set[int] = set()
            pattern = rf"\$(\d+(?:\.\d+)?)\s*\({modality}\)(?:\s+(through|starting)\s+([A-Z][a-z]+ \d{{1,2}}, \d{{4}})\.)?"
            matches = list(re.finditer(pattern, cells[2]))
            if not matches:
                raise ValueError(f"Unrecognized Gemini speech tariff: {model}")
            for match in matches:
                direction, boundary = match[2], match[3]
                when = datetime.strptime(boundary, "%B %d, %Y").date() if boundary else None
                if when and (
                    (direction == "through" and today > when)
                    or (direction == "starting" and today < when)
                ):
                    continue
                micro = Decimal(match[1]) * 1_000_000
                if micro <= 0 or micro != micro.to_integral_value():
                    raise ValueError("Invalid Gemini speech tariff")
                candidates.add(int(micro))
            if len(candidates) != 1 or kind in rates:
                raise ValueError(f"Conflicting or expired Gemini speech tariff: {model}")
            rates[kind] = candidates.pop()
        if set(rates) != {"input", "output"}:
            raise ValueError(f"Incomplete Gemini speech tariff: {model}")
        prices["google/" + model] = rates
    return prices


def parse_character_price(model: str, html: str) -> int:
    soup = BeautifulSoup(html, "html.parser")
    found: set[int] = set()
    for row in soup.select("table tr"):
        cells = [
            cell.get_text(" ", strip=True) for cell in row.find_all(["td", "th"], recursive=False)
        ]
        if model == "mistralai/voxtral-mini-tts-2603":
            if len(cells) != 4 or cells[0].removesuffix(" \u2197") != "Voxtral TTS":
                continue
            table = row.find_parent("table")
            headers = [cell.get_text(" ", strip=True) for cell in table.find_all("th")] if table else []
            if headers:
                if len(headers) != 4 or set(headers) != {"Model", "Input", "Cached input", "Output"}:
                    raise ValueError("Unrecognized Mistral speech pricing columns")
                text = cells[headers.index("Input")]
            else:
                # Legacy table placed the character tariff in Output.
                text = cells[3]
        elif model == "x-ai/grok-voice-tts-1.0":
            if len(cells) != 2 or cells[0] not in {"Pricing", "Per 1M chars"}:
                continue
            text = cells[1]
        else:
            raise ValueError("unimplemented speech tariff")
        match = re.fullmatch(r"\$(\d+(?:\.\d+)?)\s*/\s*(?:1M|M)\s+[Cc]hars", text)
        if match is None:
            # Name the cell so the hold reason says what the page served.
            raise ValueError(f"Unrecognized speech billing unit for {model}: {text!r}")
        micro = Decimal(match[1]) * 1_000_000
        if micro <= 0 or micro != micro.to_integral_value():
            raise ValueError(f"Invalid speech tariff for {model}")
        found.add(int(micro))
    if not found:
        raise MissingSpeechTariff(f"Missing or conflicting speech tariffs for {model}")
    if len(found) != 1:
        raise ValueError(f"Missing or conflicting speech tariffs for {model}")
    return found.pop()


# Mistral has printed lifecycle dates as "10/31/2026" and, since 2026-11-28,
# as "Oct 31, 2026". Anything date-shaped in another form is rejected.
_MISTRAL_DATE_SHAPE = re.compile(r"\b\d{1,2}/\d{1,2}/\d{4}\b|\b[A-Z][a-z]+\.? \d{1,2}, \d{4}\b")
_MISTRAL_DATE_FORMATS = ("%m/%d/%Y", "%b %d, %Y", "%B %d, %Y")


def _mistral_lifecycle_dates(text: str, upstream_id: str) -> list[date]:
    dates: list[date] = []
    for match in _MISTRAL_DATE_SHAPE.findall(text):
        for fmt in _MISTRAL_DATE_FORMATS:
            try:
                dates.append(datetime.strptime(match.replace(".", ""), fmt).date())
                break
            except ValueError:
                continue
        else:
            raise ValueError(f"Unrecognized Mistral lifecycle dates for {upstream_id}")
    return dates


def _mistral_lifecycle_columns(table: Tag | None) -> tuple[int, int, int] | None:
    """(column count, deprecation index, retirement index) from a header row."""
    header = table.find("tr") if table else None
    if not isinstance(header, Tag) or not header.find("th"):
        return None
    names = [
        cell.get_text(" ", strip=True).lower()
        for cell in header.find_all(["td", "th"], recursive=False)
    ]
    if names.count("deprecation") != 1 or names.count("retirement") != 1:
        raise ValueError("Unrecognized Mistral lifecycle table columns")
    return len(names), names.index("deprecation"), names.index("retirement")


def parse_mistral_lifecycle(html: str, upstream_id: str) -> tuple[date, date]:
    """Return (deprecated_on, retires_on) from Mistral's deprecated-models table.

    A row matches when one of its cells lists ``upstream_id`` as a whole
    token: the API cell can also carry aliases ("voxtral-mini-2602
    voxtral-mini-latest"). A headed table must put exactly one date in each of
    its Deprecation and Retirement columns; the legacy headerless table must
    carry exactly two dates across the row.
    """
    soup = BeautifulSoup(html, "html.parser")
    found: list[tuple[date, date]] = []
    for row in soup.select("table tr"):
        cells = row.find_all(["td", "th"], recursive=False)
        if not any(upstream_id in cell.get_text(" ", strip=True).split() for cell in cells):
            continue
        heading = row.find_previous(["h2", "h3"])
        if heading is None or "deprecated" not in heading.get_text(" ", strip=True).lower():
            continue
        columns = _mistral_lifecycle_columns(row.find_parent("table"))
        if columns is None:
            dates = [
                when
                for cell in cells
                for when in _mistral_lifecycle_dates(cell.get_text(" ", strip=True), upstream_id)
            ]
        else:
            width, deprecation, retirement = columns
            if len(cells) != width:
                raise ValueError(f"Unrecognized Mistral lifecycle dates for {upstream_id}")
            dates = []
            for index in (deprecation, retirement):
                cell_dates = _mistral_lifecycle_dates(
                    cells[index].get_text(" ", strip=True), upstream_id
                )
                if len(cell_dates) != 1:
                    raise ValueError(f"Unrecognized Mistral lifecycle dates for {upstream_id}")
                dates.extend(cell_dates)
        if len(dates) != 2 or dates[0] >= dates[1]:
            raise ValueError(f"Unrecognized Mistral lifecycle dates for {upstream_id}")
        found.append((dates[0], dates[1]))
    if len(found) != 1:
        raise ValueError(f"Missing or conflicting Mistral lifecycle row for {upstream_id}")
    return found[0]


def _mistral_source(today: date) -> Updates:
    """Voxtral TTS 26.03: published tariff, or a committed price while deprecated.

    Mistral deprecated voxtral-mini-tts-2603 on 2026-10-31 (retiring
    2027-04-30, replaced by Voxtral TTS 3) and dropped its row from the price
    page. Until retirement, keep the committed tariff only while the models
    page still shows that exact schedule; anything else holds for review.
    """
    model = "mistralai/voxtral-mini-tts-2603"
    from scripts.pricing.mistral_media import audio_input_rate

    html = _fetch_text(SOURCES[model])
    rates = {}
    try:
        rates[model] = parse_character_price(model, html)
    except MissingSpeechTariff:
        deprecated_on, retires_on = parse_mistral_lifecycle(
            _fetch_text(MISTRAL_MODELS_URL), "voxtral-mini-tts-2603"
        )
        if retires_on != MISTRAL_VOXTRAL_TTS_2603_RETIREMENT_AT.date():
            raise ValueError(
                f"Mistral moved the {model} retirement to {retires_on.isoformat()}; "
                "update provider_lifecycle"
            ) from None
        if not deprecated_on <= today < retires_on:
            raise ValueError(f"No published Mistral tariff for {model}") from None
    rates["mistralai/voxtral-mini-tts-3"] = audio_input_rate(html, "Voxtral Mini TTS 3", "M Chars")
    return {"prices": rates}


# Section of the snapshot each source refreshes, keyed by model id.
Updates = dict[str, dict[str, Any]]
_SECTIONS = ("prices", "token_prices", "request_prices", "byte_prices")


def _fetch_text(url: str) -> str:
    headers = {"User-Agent": "Mozilla/5.0"} if url == ELEVENLABS_URL else {}
    response = requests.get(url, headers=headers, timeout=30)
    response.raise_for_status()
    return collect_text_pages(url, response, lambda target: requests.get(
        target, headers=headers, timeout=30, allow_redirects=False,
    ))


def _character_source(model: str) -> Updates:
    return {"prices": {model: parse_character_price(model, _fetch_text(SOURCES[model]))}}


def _sources(today: date) -> list[tuple[str, Callable[[], Updates]]]:
    return [
        ("deepinfra", lambda: {"prices": parse_deepinfra_character_prices(_fetch_text("https://api.deepinfra.com/models/list"))}),
        ("mistral", lambda: _mistral_source(today)),
        ("xai", lambda: _character_source("x-ai/grok-voice-tts-1.0")),
        ("elevenlabs", lambda: {"prices": parse_elevenlabs_prices(_fetch_text(ELEVENLABS_URL))}),
        ("minimax", lambda: {"prices": parse_minimax_prices(_fetch_text(MINIMAX_URL))}),
        ("microsoft", lambda: {"prices": parse_microsoft_prices(_fetch_text(MICROSOFT_URL))}),
        ("gemini", lambda: {
            "token_prices": parse_gemini_token_prices(_fetch_text(GEMINI_URL), today=today, include_previews=True),
        }),
        ("fish-audio", lambda: {
            "byte_prices": parse_fish_byte_prices(_fetch_text(FISH_PRICE_URL + ".md"), now=datetime.now(UTC)),
        }),
        ("tinfoil", lambda: {
            "request_prices": parse_tinfoil_request_prices(_fetch_text(TINFOIL_URL)),
        }),
    ]


def _review(before: dict[str, Any], updates: Updates, today: date) -> None:
    """Reject a 2x move in either direction unless a dated transition approves it."""
    for section, rows in updates.items():
        for model, price in rows.items():
            previous = before[section].get(model)
            if previous is None:
                raise ValueError(f"No committed speech price for {model}")
            if section != "token_prices":
                if price >= previous * 2 or price * 2 <= previous:
                    raise ValueError(f"Speech price change requires review: {model}")
                continue
            approved_transition = approved_dated_price_transition(
                f"{model} [google-ai-studio:google-ai-studio:{model.removeprefix('google/')}]",
                (previous["input"], previous["output"]),
                (price["input"], price["output"]),
                today=today,
            )
            for kind, rate in price.items():
                old = previous[kind]
                if (rate >= old * 2 or rate * 2 <= old) and not approved_transition:
                    raise ValueError(f"Speech price change requires review: {model} {kind}")


def checked_at(before: dict[str, Any], sources: list[str], held: Collection[str], now: datetime) -> dict[str, str]:
    """When each source's prices were last confirmed: now, or for a held one as before.

    The service reports a source that nothing has confirmed for a day
    (report_stuck_price_lists).
    """
    old = before.get("source_checked_at", {})
    unknown = f"{before['checked_on']}T00:00:00+00:00"
    return {
        source: old.get(source, unknown) if source in held else now.replace(microsecond=0).isoformat()
        for source in sources
    }


def _hold_reason(exc: Exception) -> str:
    if isinstance(exc, ValueError):
        # Parser and review messages are this module's own text and every
        # speech price page is public, so say exactly what did not parse.
        return f"ValueError: {exc}"
    return safe_exception_summary(exc)


def refresh() -> int:
    now = datetime.now(UTC)
    today = now.date()
    before = json.loads(SNAPSHOT.read_text())
    if before.get("byte_price_unit") != "microdollars_per_million_input_bytes":
        raise ValueError("Wrong speech byte price unit")
    if before.get("request_price_unit") != "microdollars_per_request":
        raise ValueError("Wrong speech request price unit")
    sources = _sources(today)
    after: dict[str, dict[str, Any]] = {section: dict(before[section]) for section in _SECTIONS}
    refreshed: dict[str, list[str]] = {}
    held: dict[str, str] = {}
    read_by_hand: list[str] = []
    for slug, load in sources:
        try:
            updates = load()
            _review(before, updates, today)
        except Exception as exc:  # noqa: BLE001 - one source's failure holds only its own models
            if hand_read(slug, exc, today):
                read_by_hand.append(slug)
                continue
            held[slug] = f"refresh failed: {_hold_reason(exc)}"
            continue
        for section, rows in updates.items():
            after[section].update(rows)
        refreshed[slug] = sorted(model for rows in updates.values() for model in rows)

    if len(held) * 2 > len(sources):
        print(
            f"Systemic speech refresh failure: {len(held)}/{len(sources)} sources failed; "
            "nothing published."
        )
        _print_held(held)
        return 1

    snapshot = {
        "checked_on": today.isoformat(),
        "unit": "microdollars_per_million_input_characters",
        "byte_price_unit": "microdollars_per_million_input_bytes",
        **after,
        "request_price_unit": "microdollars_per_request",
        "source_checked_at": checked_at(before, [slug for slug, _load in sources], held, now),
    }
    SNAPSHOT.write_text(json.dumps(snapshot, indent=2, sort_keys=True) + "\n")
    print(f"Speech price refresh — {len(sources)} sources, {len(held)} held")
    for slug, models in refreshed.items():
        if models:
            print(f"  {slug}: refreshed {', '.join(models)}")
        else:
            print(f"  {slug}: kept committed prices (deprecated model, no published tariff)")
    for slug in read_by_hand:
        print(f"  {slug}: kept committed prices (the page refuses our runner; read by hand)")
    if held:
        _print_held(held)
        print()
        print(
            "::warning title=Speech prices held for review::"
            f"{', '.join(sorted(held))} kept their committed prices. Repair the fetch or "
            "parser, or review the price change."
        )
    return 0


def _print_held(held: dict[str, str]) -> None:
    print()
    print(HELD_FOR_REVIEW_HEADING)
    for slug in sorted(held):
        print(f"  {slug}:")
        print(f"    {held[slug]}")


if __name__ == "__main__":
    refreshed_data.require_checkout_of(__file__)
    raise SystemExit(refresh())
