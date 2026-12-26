"""Guarded, source-isolated transcription tariffs with explicit review holds."""
from __future__ import annotations

import json
import re
from copy import deepcopy
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import requests
from bs4 import BeautifulSoup

from scripts.pricing.base import safe_exception_summary
from scripts.pricing.catalog_pages import collect_text_pages, lists_endpoint
from scripts.pricing.currency import ECB_FX_URL, eur_microdollars_per_million, usd_per_eur
from scripts.pricing.deepinfra_native import tariff as deepinfra_tariff
from scripts.pricing.gemini_prices import standard_document
from scripts.pricing.hand_read import hand_read
from scripts.pricing.mistral_media import audio_input_rate
from scripts.pricing.tinfoil_audio import VOXTRAL_ID, UnbillableAudioTariff, token_prices
from trusted_router import refreshed_data
from trusted_router.transcription import DEEPINFRA_AUDIO, TRANSCRIPTION_MODELS

SNAPSHOT = refreshed_data.DIRECTORY / "transcription_pricing.json"
MISTRAL_MODELS_URL = "https://docs.mistral.ai/models"
_MISTRAL_DEPRECATED = "mistralai/voxtral-mini-2602"
# Mistral's models page (checked 2026-11-10) deprecates voxtral-mini-2602 on
# 10/31/2026 and retires it on 4/30/2027 (date only).
MISTRAL_VOXTRAL_MINI_2602_RETIRES_ON = date(2027, 4, 30)


class MissingTranscriptionTariff(ValueError):
    """The source lists no tariff for the model, rather than a changed one."""


def parse_token_prices(raw: str) -> dict[str, int]:
    payload = json.loads(raw, parse_float=Decimal)
    rows = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        raise ValueError("Invalid Tinfoil model list")
    matches = [row for row in rows if isinstance(row, dict) and row.get("id") == VOXTRAL_ID]
    if len(matches) != 1:
        raise ValueError("Missing or duplicate Tinfoil audio model")
    return token_prices(matches[0])


# Fish Audio prints two columns while a launch price runs: the price now, and
# the list price from the first day of 2027.
_FISH_DATED_HEADER = "| Model Name | Price through December 31, 2026 (USD) | Price from January 1, 2027 (USD) |"


def _launch_schedule(source: str) -> list[tuple[str, str]]:
    """The launch price and the list price in the sentence that dates them."""
    return re.findall(
        r"until January 1, 2027, 00:00 PT / 08:00 UTC\), \x60transcribe-2-pro\x60 is billed at a launch promotion price of "
        r"\$(\d+(?:\.\d+)?) / audio hour\. From then on, it is billed at the list price of \$(\d+(?:\.\d+)?) / audio hour\.",
        source,
    )


def _fish_list_price(name: str, source: str) -> str | None:
    """The price of an audio hour once any launch price has ended."""
    row = rf"(?m)^\| \x60{re.escape(name)}\x60(?: \(recommended\))? \| \$(\d+(?:\.\d+)?) / audio hour"
    if _FISH_DATED_HEADER not in source.splitlines():
        prices = re.findall(row + r" \|$", source)
        return prices[0] if len(prices) == 1 else None
    dated = re.findall(row + r"( \(launch price\))? \| \$(\d+(?:\.\d+)?) / audio hour \|$", source)
    if len(dated) != 1:
        return None
    now, launch, later = dated[0]
    # transcribe-2-pro's launch price has its end and its approval
    # (hour_promotion). Any other change on that day has neither, and the row
    # and the sentence have to say the same.
    schedule = _launch_schedule(source) if name == "transcribe-2-pro" else []
    if (schedule or launch or now != later) and not (launch and schedule == [(now, later)]):
        raise ValueError(f"Fish Audio changes the price of {name} on 2027-01-01; review before publishing")
    return later


def parse_price(model: str, raw: str, *, usd_eur_rate: Decimal | None = None) -> int:
    if model == "google/chirp-3":
        rows = [[c.get_text(" ", strip=True) for c in r.find_all("td")] for r in BeautifulSoup(raw, "html.parser").find_all("tr")]
        matches = [r for r in rows if len(r) >= 3 and r[:2] == ["Recognition (sku:3099-B70F-0949)", "Standard"]]
        rate = re.match(r"^0 minute to 500,000 minute \$(\d+(?:\.\d+)?) / 1 minute, per 1 month / account(?: |$)", matches[0][2]) if len(matches) == 1 else None
        if rate is None:
            raise MissingTranscriptionTariff("Missing or ambiguous Speech V2 standard recognition base rate")
        return _micro(rate[1])
    if model in {"fish-audio/transcribe-1-pro", "fish-audio/transcribe-2-pro", "x-ai/grok-stt-2.0", "meta/muse-voice-transcribe-1.0"}:
        source = raw.replace(r"\$", "$")
        if model.startswith("fish-audio/"):
            price = _fish_list_price(model.split("/")[1], source)
            if price is None:
                raise MissingTranscriptionTariff("Missing or ambiguous file transcription rate")
            return _micro(price)
        if model.startswith("x-ai/"):
            pattern = r"^\| Speech to Text \| \$(\d+(?:\.\d+)?) / hr \(REST\), \$[\d.]+ / hr \(Streaming\) \|$"
        else:
            from scripts.pricing.providers.meta import _price_section

            soup = BeautifulSoup(raw, "html.parser")
            headings = soup.find_all("h3", string="Muse Voice Transcribe")
            if len(headings) != 1:
                raise MissingTranscriptionTariff("Missing exact Muse Voice Transcribe section")
            info, table = _price_section(headings[0])
            if "metered in whole seconds" not in info or [c.get_text(strip=True) for c in table.find_all("th")] != ["Usage", "Price"]:
                raise ValueError("Changed Meta transcription meter")
            source = "\n".join(" ".join(c.get_text(" ", strip=True) for c in row.find_all("td")) for row in table.find_all("tr"))
            pattern = r"^Audio processed \$(\d+(?:\.\d+)?) per hour$"
        amounts = re.findall(pattern, source, re.M)
        if len(amounts) != 1:
            raise MissingTranscriptionTariff("Missing or ambiguous file transcription rate")
        return _micro(amounts[0])
    if model == "nvidia/parakeet-tdt-0.6b-v3":
        rows = [[cell.strip() for cell in line.strip().strip("|").split("|")]
                for line in raw.replace(r"\$", "$").splitlines() if line.startswith("|")]
        tariffs = [r[4] for r in rows if len(r) == 5 and r[1] == "Speech-to-Text" and r[3] == model]
        match = re.fullmatch(r"\$(\d+(?:\.\d+)?) per audio min \(standard\), \$\d+(?:\.\d+)? per audio min \(realtime\)", tariffs[0]) if len(tariffs) == 1 else None
        if match is None:
            raise MissingTranscriptionTariff("Missing explicit Together batch tariff")
        micro = Decimal(match[1]) * 1_000_000
        if micro <= 0 or micro != micro.to_integral_value():
            raise ValueError("Invalid Together batch tariff")
        return int(micro)
    if model in {"elevenlabs/scribe-v2", "elevenlabs/scribe-v2-medical"}:
        title = "Scribe v2 Medical" if model.endswith("-medical") else "Scribe v2"
        rates = set()
        for heading in BeautifulSoup(raw, "html.parser").find_all("h3", string=title):
            for parent in heading.parents:
                text = parent.get_text(" ", strip=True)
                if "Price per hour" not in text:
                    continue
                values = re.findall(r"\$(\d+(?:\.\d+)?)", text)
                if len(values) != 1 or "Speech to Text" not in text:
                    raise ValueError("Ambiguous ElevenLabs batch tariff")
                rates.add(Decimal(values[0]))
                break
        if len(rates) != 1:
            raise MissingTranscriptionTariff("Missing ElevenLabs batch tariff")
        # Snap the hourly rate once to the ledger's integer microdollars/minute.
        per_min = (rates.pop() * 1_000_000 / 60).to_integral_value(rounding=ROUND_HALF_UP)
        if per_min <= 0:
            raise ValueError("Invalid ElevenLabs batch tariff")
        return int(per_min)
    if model in DEEPINFRA_AUDIO:
        rows = json.loads(raw, parse_float=Decimal)
        if not isinstance(rows, list):
            raise ValueError("Invalid DeepInfra model list")
        matches = [r for r in rows if isinstance(r, dict) and r.get("model_name") == DEEPINFRA_AUDIO[model]]
        if len(matches) != 1:
            raise MissingTranscriptionTariff("Missing or duplicate DeepInfra audio model")
        return deepinfra_tariff(matches[0], audio=True)
    names = {"mistralai/voxtral-mini-transcribe-3": "Voxtral Mini Transcribe 3",
             "mistralai/voxtral-small-transcribe-3": "Voxtral Small Transcribe 3"}
    if model in names:
        return audio_input_rate(raw, names[model], "Min")
    if model in {"openai/whisper-large-v3", "mistralai/voxtral-mini-3b-2507"}:
        if usd_eur_rate is None:
            raise ValueError("Privatemode audio requires an explicit EUR/USD reference rate")
        name = "Whisper large-v3" if model == "openai/whisper-large-v3" else "Voxtral Mini 3B"
        amounts = []
        for table in BeautifulSoup(raw, "html.parser").find_all("table"):
            headers = [cell.get_text(" ", strip=True) for cell in table.find_all("th")]
            if headers != ["Model", "Audio"]:
                continue
            for row in table.find_all("tr"):
                cells = [cell.get_text(" ", strip=True) for cell in row.find_all("td")]
                if cells and cells[0] == name:
                    if len(cells) != 2 or re.fullmatch(r"EUR [0-9]+(?:\.[0-9]+)?", cells[1]) is None:
                        raise ValueError("Invalid Privatemode audio tariff")
                    amounts.append(Decimal(cells[1].split()[1]))
        if len(amounts) != 1 or amounts[0] <= 0 or "per audio minute" not in BeautifulSoup(raw, "html.parser").get_text(" ", strip=True):
            raise ValueError("Missing or duplicate per-minute audio tariff")
        return eur_microdollars_per_million(amounts[0], usd_eur_rate)
    if model == "openai/whisper-large-v3-turbo":
        payload = json.loads(raw, parse_float=Decimal)
        rows = payload.get("data") if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            raise ValueError("Invalid Tinfoil model list")
        matches = [row for row in rows if isinstance(row, dict) and row.get("id") == "whisper-large-v3-turbo"]
        if len(matches) != 1:
            raise ValueError("Missing or duplicate Tinfoil transcription model")
        row = matches[0]
        pricing = row["pricing"]
        if row.get("type") != "audio" or not lists_endpoint(row, "/v1/audio/transcriptions") or pricing.get("inputTokenPricePer1M") != 0 or pricing.get("outputTokenPricePer1M") != 0:
            raise ValueError("Changed Tinfoil transcription contract")
        amount = pricing["requestPrice"]
        if isinstance(amount, bool) or not isinstance(amount, (int, Decimal)):
            raise ValueError("Invalid request price")
        values = {Decimal(amount)}
    else:
        text = BeautifulSoup(raw, "html.parser").get_text(" ", strip=True)
        if model == "openai/whisper-1":
            matches = re.findall(r"Transcription\s+Cost\s*/\s*minute\s+\$(\d+(?:\.\d+)?)", text)
        elif model == "openai/gpt-transcribe" and re.search(r"\bgpt-transcribe\b", text, re.IGNORECASE):
            matches = re.findall(r"Transcription audio duration\s+Per minute\s+Price\s+\$(\d+(?:\.\d+)?)\b", text)
            if len(matches) != 1:
                raise ValueError("Expected one GPT-Transcribe duration tariff")
        elif model == "mistralai/voxtral-mini-2602" and "voxtral-mini-2602" in text:
            matches = re.findall(r"\$(\d+(?:\.\d+)?)\s*/\s*Min\b", text)
        else:
            raise ValueError("Unknown transcription tariff")
        values = {Decimal(value) for value in matches}
        if not values:
            raise MissingTranscriptionTariff("Missing or conflicting transcription tariff")
    if len(values) != 1:
        raise ValueError("Missing or conflicting transcription tariff")
    micro = values.pop() * 1_000_000
    if not micro.is_finite() or micro <= 0 or micro != micro.to_integral_value():
        raise ValueError("Invalid transcription tariff")
    return int(micro)


def _micro(amount: str) -> int:
    micro = Decimal(amount) * 1_000_000
    if not micro.is_finite() or micro <= 0 or micro != micro.to_integral_value():
        raise ValueError("Invalid audio rate")
    return int(micro)


def gemini_file_prices(source: str) -> dict[str, int]:
    from scripts.pricing.speech import _gemini_html_standard_rows, _gemini_markdoc_standard_rows

    source = standard_document(source)
    rows_fn = _gemini_markdoc_standard_rows if "{% table %}" in source else _gemini_html_standard_rows
    text, rows = rows_fn(source, "Gemini 3.5 Transcribe", "gemini-3.5-transcribe")
    if "per 1M tokens in USD" not in text:
        raise ValueError("Missing Gemini Standard token unit")
    out = {}
    for kind, label, modality in (("input", "Input price", "audio"), ("output", "Output price (including thinking tokens)", "text")):
        amounts = [c[2] for c in rows if len(c) == 3 and c[0] == label]
        match = re.fullmatch(r"\$(\d+(?:\.\d+)?) or \$[\d.]+/min\s*\*?\s*\("+modality+r"\)", amounts[0]) if len(amounts) == 1 else None
        if not match:
            raise ValueError("Missing exact Gemini file token tariff")
        out[kind] = _micro(match[1])
    return out


def _fetch_text(url: str) -> str:
    response = requests.get(url, timeout=30)
    response.raise_for_status()
    return collect_text_pages(url, response, lambda target: requests.get(
        target, timeout=30, allow_redirects=False,
    ))


def _require_scheduled_mistral_retirement(today: date) -> None:
    """Keep Voxtral Mini Transcribe 2's committed tariff only while retiring.

    Mistral deprecated voxtral-mini-2602 on 2026-10-31 (retiring 2027-04-30,
    replaced by Voxtral Mini Transcribe 3) and dropped its price from the
    model page. The committed tariff stays only while the models page still
    shows that exact schedule; anything else holds the source for review.
    """
    from scripts.pricing.speech import parse_mistral_lifecycle

    deprecated_on, retires_on = parse_mistral_lifecycle(
        _fetch_text(MISTRAL_MODELS_URL), "voxtral-mini-2602"
    )
    if retires_on != MISTRAL_VOXTRAL_MINI_2602_RETIRES_ON:
        raise ValueError(
            f"Mistral moved the {_MISTRAL_DEPRECATED} retirement to {retires_on.isoformat()}; "
            "update MISTRAL_VOXTRAL_MINI_2602_RETIRES_ON"
        )
    if not deprecated_on <= today < retires_on:
        raise ValueError("Missing or conflicting transcription tariff")


def _today() -> date:
    return datetime.now(UTC).date()


def _source_prices(provider: str, before: dict[str, Any]) -> dict[str, Any]:
    updates: dict[str, Any] = {"minute_prices": {}, "request_prices": {}, "token_prices": {}, "hour_prices": {}}
    rate = usd_per_eur(_fetch_text(ECB_FX_URL)) if provider == "privatemode" else None
    pages: dict[str, str] = {}
    for model, spec in TRANSCRIPTION_MODELS.items():
        if spec.provider != provider:
            continue
        if spec.pricing_source not in pages:
            pages[spec.pricing_source] = _fetch_text(spec.pricing_source)
        raw = pages[spec.pricing_source]
        if spec.token_billed:
            try:
                token_prices = gemini_file_prices(raw) if provider == "google-ai-studio" else parse_token_prices(raw)
            except UnbillableAudioTariff as exc:
                # Its route is off sale for as long as this lasts (VOXTRAL_HOLD),
                # so the committed price charges nobody. The provider's other
                # models refresh.
                print(f"  {model}: kept committed prices, off sale ({exc})")
                continue
            for kind, price in token_prices.items():
                previous = before["token_prices"][model][kind]
                if price >= previous * 2 or price * 2 <= previous:
                    raise ValueError(f"Transcription token price change requires review: {model} {kind}")
            updates["token_prices"][model] = token_prices
            continue
        try:
            price = parse_price(model, raw, usd_eur_rate=rate)
        except MissingTranscriptionTariff:
            if model != _MISTRAL_DEPRECATED:
                raise
            _require_scheduled_mistral_retirement(_today())
            continue
        kind = "request_prices" if spec.request_cost_microdollars else "hour_prices" if spec.hour_cost_microdollars else "minute_prices"
        if model == "fish-audio/transcribe-2-pro":
            promo = before["hour_promotion"][model]
            schedule = _launch_schedule(raw.replace(r"\$", "$"))
            if datetime.now(UTC) < datetime.fromisoformat(promo["until"]) or schedule:
                if len(schedule) != 1 or _micro(schedule[0][0]) != promo["rate"] or _micro(schedule[0][1]) != price or promo["until"] != "2027-01-01T08:00:00+00:00":
                    raise ValueError("Fish Audio launch promotion changed; review before publishing")
            elif re.search(r"(?i)transcribe-2-pro.{0,100}promotion", raw):
                raise ValueError("Unreviewed Fish Audio promotion")
        previous = before[kind][model]
        if price >= previous * 2 or price * 2 <= previous:
            raise ValueError(f"Transcription price change requires review: {model}")
        updates[kind][model] = price
    return updates


def refresh() -> int:
    from scripts.pricing.speech import checked_at

    now = datetime.now(UTC)
    before = json.loads(SNAPSHOT.read_text())
    if before.get("unit") != "microdollars":
        raise ValueError("Invalid transcription price unit")
    providers = sorted({spec.provider for spec in TRANSCRIPTION_MODELS.values()})
    after = deepcopy(before)
    held: dict[str, str] = {}
    for provider in providers:
        try:
            updates = _source_prices(provider, before)
        except Exception as exc:  # noqa: BLE001 - hold the entire source, never partially publish it
            if hand_read(provider, exc, now.date()):
                print(f"  {provider}: kept committed prices (the page refuses our runner; read by hand)")
                continue
            reason = f"ValueError: {exc}" if isinstance(exc, ValueError) else safe_exception_summary(exc)
            held[provider] = f"refresh failed: {reason}"
            continue
        for section, rows in updates.items():
            after[section].update(rows)

    systemic = len(held) * 2 > len(providers)
    if systemic:
        print(f"Systemic transcription refresh failure: {len(held)}/{len(providers)} sources failed; nothing published.")
    else:
        print(f"Transcription price refresh: {len(providers)} sources, {len(held)} held")
    if held:
        print("Held for price review (last published prices kept):")
        for provider, reason in held.items():
            print(f"  {provider}: {reason}")
        print()
        print("::warning title=Transcription prices held for review::"
              f"{', '.join(held)} kept their committed prices. Repair the source or review the price change.")
    if systemic:
        return 1
    # A successful partial run must not re-date the held tariffs as fresh.
    if not held:
        after["checked_on"] = now.date().isoformat()
    after["source_checked_at"] = checked_at(before, providers, held, now)
    SNAPSHOT.write_text(json.dumps(after, indent=2, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    refreshed_data.require_checkout_of(__file__)
    raise SystemExit(refresh())
