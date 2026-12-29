from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
import requests

from scripts.pricing import speech
from scripts.pricing.hand_read import READ_AGAIN_BY, hand_read

PREVIEW_PRICES = {
    "google/gemini-2.5-flash-tts": {"input": 500_000, "output": 10_000_000},
    "google/gemini-2.5-pro-tts": {"input": 1_000_000, "output": 20_000_000},
    "google/gemini-3.1-flash-tts-preview": {"input": 1_000_000, "output": 20_000_000},
}
FISH_MARKDOWN = """| `s3-pro` (recommended) | $15.00 / M UTF-8 bytes |
| `s3-pro-free` | $0.00 / M UTF-8 bytes |
| `s2.1-pro` | $15.00 / M UTF-8 bytes |
| `s2-pro` | $15.00 / M UTF-8 bytes |
| `drama-3` | $50.00 / M UTF-8 bytes |
Through December 14, 2026 (until December 15, 00:00 PT / 08:00 UTC), `drama-3` is
billed at a launch promotion price of $10.00 / M UTF-8 bytes, 80% off the list price above."""
OLD_TOKEN_PRICES = {
    **PREVIEW_PRICES,
    "google/gemini-3.8-flash-tts": {"input": 500_000, "output": 9_000_000},
    "google/gemini-3.8-flash-lite-tts": {"input": 500_000, "output": 6_000_000},
}
NEW_TOKEN_PRICES = {
    **PREVIEW_PRICES,
    "google/gemini-3.8-flash-tts": {"input": 1_000_000, "output": 18_000_000},
    "google/gemini-3.8-flash-lite-tts": {"input": 1_000_000, "output": 12_000_000},
}
MICROSOFT_ARTICLE = Path(__file__).parent / "fixtures/pricing/microsoft_speech_article_2026-10-12.html"


def mistral_audio_pricing_html() -> str:
    return """<table><tr><th>Model</th><th>Input</th><th>Cached input</th><th>Output</th></tr>
    <tr><td>Voxtral TTS 3</td><td>$13 /M Chars</td><td>$1.3 /M Chars</td><td>-</td></tr>
    <tr><td>Voxtral Mini TTS 3</td><td>$<!-- -->13 /M Chars</td><td>-</td><td>-</td></tr>
    <tr><td>Voxtral TTS</td><td>$16 /M Chars</td><td>$1.6 /M Chars</td><td>-</td></tr></table>"""


def test_mistral_audio_pricing_selects_exact_model_and_input_tariff() -> None:
    assert speech.parse_character_price("mistralai/voxtral-mini-tts-2603", mistral_audio_pricing_html()) == 16_000_000


def test_mistral_audio_pricing_follows_input_header() -> None:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(mistral_audio_pricing_html(), "html.parser")
    for row in soup.select("tr"):
        cells = row.find_all(["th", "td"])
        row.append(cells[1].extract())
    assert speech.parse_character_price("mistralai/voxtral-mini-tts-2603", str(soup)) == 16_000_000


def test_mistral_audio_pricing_allows_link_icon_not_other_model_suffixes() -> None:
    html = mistral_audio_pricing_html().replace("Voxtral TTS</td>", 'Voxtral TTS <span>&#8599;</span></td>')
    assert speech.parse_character_price("mistralai/voxtral-mini-tts-2603", html) == 16_000_000


@pytest.mark.parametrize("old,new", [
    ("<th>Input</th>", "<th>Unknown</th>"),
    ("<th>Cached input</th>", "<th>Input</th>"),
    ("<td>Voxtral TTS</td>", "<td>Voxtral TTS 2</td>"),
    ("$16 /M Chars", "$16 /M Tokens"),
    ("$16 /M Chars", "$0 /M Chars"),
    ("$16 /M Chars", "$16.0000001 /M Chars"),
])
def test_mistral_audio_pricing_fails_closed(old: str, new: str) -> None:
    with pytest.raises(ValueError):
        speech.parse_character_price("mistralai/voxtral-mini-tts-2603", mistral_audio_pricing_html().replace(old, new))


def _freeze_today(monkeypatch: pytest.MonkeyPatch, today: date) -> None:
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.combine(today, datetime.min.time(), tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(speech, "datetime", Clock)


@pytest.fixture
def refresh_sources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, dict[str, str]]:
    # The day after the snapshot below was read, and the last of the prices in
    # it: the pages also state those of 2027.
    _freeze_today(monkeypatch, date(2026, 12, 31))
    snapshot = tmp_path / "speech.json"
    snapshot.write_text(json.dumps({
        "checked_on": "2026-12-30",
        "unit": "microdollars_per_million_input_characters",
        "prices": {
            "minimax/speech-2.8-hd": 100_000_000,
            "minimax/speech-2.8-turbo": 60_000_000,
            "hexgrad/kokoro-82m": 990_000,
            "canopylabs/orpheus-3b-0.1-ft": 7_000_000,
            "sesame/csm-1b": 7_000_000,
            "resembleai/chatterbox-turbo": 1_000_000,
            "resembleai/chatterbox-multilingual": 1_000_000,
            "inworld-ai/realtime-tts-2": 35_000_000,
            "x-ai/grok-voice-tts-1.0": 15_000_000,
            "mistralai/voxtral-mini-tts-2603": 16_000_000,
            "mistralai/voxtral-mini-tts-3": 13_000_000,
            "elevenlabs/eleven-v3": 80_000_000,
            "elevenlabs/eleven-v4": 80_000_000,
            "elevenlabs/eleven-v4-turbo": 40_000_000,
            "elevenlabs/eleven-v3-conversational": 40_000_000,
            "elevenlabs/eleven-flash-v2": 40_000_000,
            "elevenlabs/eleven-multilingual-v2": 80_000_000,
            "elevenlabs/eleven-flash-v2.5": 40_000_000,
            "elevenlabs/eleven-turbo-v2.5": 40_000_000,
            "microsoft/mai-voice-2.1": 22_000_000,
            "microsoft/mai-voice-2.1-flash": 15_000_000,
        },
        "token_prices": OLD_TOKEN_PRICES,
        "byte_price_unit": "microdollars_per_million_input_bytes",
        "byte_prices": {f"fish-audio/{mid}": 50_000_000 if mid == "drama-3" else 15_000_000
                        for mid in ("s2-pro", "s2.1-pro", "s3-pro", "drama-3")},
        "request_price_unit": "microdollars_per_request",
        "request_prices": {"qwen/qwen3-tts": 10000, "mistralai/voxtral-4b-tts-2603": 2000},
    }))
    pages = {
        speech.FISH_PRICE_URL + ".md": FISH_MARKDOWN,
        speech.MINIMAX_URL: "| **T2A** (Sync) | speech-2.8-hd | example | $100 / M characters |\n"
        "| **T2A** (Sync) | speech-2.8-turbo | example | $60 / M characters |",
        "https://api.deepinfra.com/models/list": json.dumps([
            {"model_name": native, "type": "text-to-speech",
             "pricing": {"type": "input_character_length", "cents_per_input_chars": price}}
            for native, price in (("hexgrad/Kokoro-82M", 0.000099), ("canopylabs/orpheus-3b-0.1-ft", 0.0007),
                                  ("sesame/csm-1b", 0.0007), ("ResembleAI/chatterbox-turbo", 0.0001),
                                  ("ResembleAI/chatterbox-multilingual", 0.0001),
                                  ("inworld-ai/realtime-tts-2", 0.0035))
        ]),
        speech.TINFOIL_URL: json.dumps({"data": [
            {"id": model, "type": "tts", "endpoints": ["/v1/audio/speech"],
             "pricing": {"inputTokenPricePer1M": 0, "outputTokenPricePer1M": 0, "requestPrice": price}}
            for model, price in (("qwen3-tts", 0.01), ("voxtral-tts", 0.002))
        ]}),
        speech.SOURCES["x-ai/grok-voice-tts-1.0"]:
            "<table><tr><td>Pricing</td><td>$15 / 1M chars</td></tr></table>",
        speech.SOURCES["mistralai/voxtral-mini-tts-2603"]: mistral_audio_pricing_html(),
        speech.ELEVENLABS_URL: "".join(
            f"<section><h3>{name}</h3><p>Text to Speech</p><p>${price}</p><p>Price per 1K characters</p></section>"
            for name, price in (("v3", "0.08"), ("v4", "0.08"), ("v4 Turbo", "0.04"),
                                ("v3 Conversational", "0.04"), ("v2 Multilingual", "0.08"), ("Flash / Turbo", "0.04"))
        ),
        speech.MICROSOFT_URL: MICROSOFT_ARTICLE.read_text(),
        speech.GEMINI_URL: "".join(
            f"""<h2>{name}</h2><h3>Standard</h3><table>
            <tr><th></th><th>Free</th><th>Paid Tier, per 1M tokens in USD</th></tr>
            <tr><td>Input price</td><td>Free</td><td>$0.50 (text) through December 31, 2026. $1.00 (text) starting January 1, 2027.</td></tr>
            <tr><td>Output price</td><td>Free</td><td>${rate} (audio) through December 31, 2026. ${rate * 2} (audio) starting January 1, 2027.</td></tr>
            </table>"""
            for name, rate in (("Gemini 3.8 Flash TTS", 9), ("Gemini 3.8 Flash-Lite TTS", 6))
        ) + "".join(
            f"""<h2>{name}</h2><h3>Standard</h3><table>
            <tr><th></th><th>Free</th><th>Paid Tier, per 1M tokens in USD</th></tr>
            <tr><td>Input price</td><td>Free</td><td>${rate / 20} (text)</td></tr>
            <tr><td>Output price</td><td>Free</td><td>${rate} (audio)</td></tr></table>"""
            for name, rate in (("Gemini 2.5 Flash Preview TTS", 10), ("Gemini 2.5 Pro Preview TTS", 20),
                               ("Gemini 3.1 Flash TTS Preview", 20))
        ),
    }

    def get(url: str, **kwargs: object) -> requests.Response:
        response = requests.Response()
        response.status_code = 200
        response._content = pages[url].encode()
        return response

    monkeypatch.setattr(speech, "SNAPSHOT", snapshot)
    monkeypatch.setattr(speech.requests, "get", get)
    return snapshot, pages


def _rates(snapshot: dict[str, object]) -> dict[str, object]:
    """The snapshot without its times."""
    return {key: value for key, value in snapshot.items() if key not in ("checked_on", "source_checked_at")}


def _held_section(output: str) -> list[str]:
    """The lines refresh-prices.yml copies into the held-price issue."""
    lines = output.splitlines()
    start = lines.index(speech.HELD_FOR_REVIEW_HEADING) + 1
    end = lines.index("", start) if "" in lines[start:] else len(lines)
    return lines[start:end]


def test_tinfoil_request_tariffs_refresh(refresh_sources, capsys):
    path, pages = refresh_sources
    assert speech.refresh() == 0
    snapshot = json.loads(path.read_text())
    assert snapshot["request_price_unit"] == "microdollars_per_request"
    assert snapshot["request_prices"] == {"qwen/qwen3-tts": 10000, "mistralai/voxtral-4b-tts-2603": 2000}
    assert "qwen/qwen3-tts" not in snapshot["prices"]
    assert speech.HELD_FOR_REVIEW_HEADING not in capsys.readouterr().out
    pages[speech.TINFOIL_URL] = pages[speech.TINFOIL_URL].replace('"requestPrice": 0.01', '"requestPrice": 0.03')
    assert speech.refresh() == 0
    assert _held_section(capsys.readouterr().out) == [
        "  tinfoil:",
        "    refresh failed: ValueError: Speech price change requires review: qwen/qwen3-tts",
    ]
    assert json.loads(path.read_text())["request_prices"] == snapshot["request_prices"]


def test_unrecognized_mistral_unit_names_the_cell_text() -> None:
    # The 2026-10-24 refresh run died on this row with only the model name in
    # the log; the reason must say what the page served.
    html = "<table><tr><td>Voxtral TTS</td><td>-</td><td>-</td><td>—</td></tr></table>"
    with pytest.raises(ValueError) as excinfo:
        speech.parse_character_price("mistralai/voxtral-mini-tts-2603", html)
    assert str(excinfo.value) == (
        "Unrecognized speech billing unit for mistralai/voxtral-mini-tts-2603: '—'"
    )


def test_unrecognized_mistral_unit_holds_only_mistral(
    refresh_sources: tuple[Path, dict[str, str]], capsys: pytest.CaptureFixture[str],
) -> None:
    snapshot, pages = refresh_sources
    previous = json.loads(snapshot.read_text())
    pages[speech.SOURCES["mistralai/voxtral-mini-tts-2603"]] = (
        "<table><tr><td>Voxtral TTS</td><td>-</td><td>-</td><td>—</td></tr></table>"
    )
    grok_url = speech.SOURCES["x-ai/grok-voice-tts-1.0"]
    pages[grok_url] = pages[grok_url].replace("$15", "$20")

    assert speech.refresh() == 0

    after = json.loads(snapshot.read_text())
    assert after["prices"]["mistralai/voxtral-mini-tts-2603"] == previous["prices"]["mistralai/voxtral-mini-tts-2603"]
    assert after["prices"]["x-ai/grok-voice-tts-1.0"] == 20_000_000
    assert after["checked_on"] != previous["checked_on"]
    assert {**_rates(after), "prices": previous["prices"]} == _rates(previous)
    out = capsys.readouterr().out
    assert _held_section(out) == [
        "  mistral:",
        "    refresh failed: ValueError: Unrecognized speech billing unit for "
        "mistralai/voxtral-mini-tts-2603: '—'",
    ]
    assert "::warning title=Speech prices held for review::mistral kept their committed prices." in out
    assert "  xai: refreshed x-ai/grok-voice-tts-1.0" in out


def test_majority_of_speech_sources_failing_publishes_nothing(
    refresh_sources: tuple[Path, dict[str, str]], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    snapshot, _ = refresh_sources
    before = snapshot.read_bytes()
    get = speech.requests.get
    down = {
        speech.MINIMAX_URL,
        speech.SOURCES["mistralai/voxtral-mini-tts-2603"],
        speech.SOURCES["x-ai/grok-voice-tts-1.0"],
        speech.ELEVENLABS_URL,
        speech.MICROSOFT_URL,
    }

    def reject(url: str, **kwargs: object) -> requests.Response:
        if url in down:
            response = requests.Response()
            response.status_code = 503
            return response
        return get(url, **kwargs)

    monkeypatch.setattr(speech.requests, "get", reject)
    assert speech.refresh() == 1
    assert snapshot.read_bytes() == before
    out = capsys.readouterr().out
    assert "Systemic speech refresh failure: 5/9 sources failed; nothing published." in out
    assert _held_section(out) == [
        "  elevenlabs:",
        "    refresh failed: HTTPError status=503",
        "  microsoft:",
        "    refresh failed: HTTPError status=503",
        "  minimax:",
        "    refresh failed: HTTPError status=503",
        "  mistral:",
        "    refresh failed: HTTPError status=503",
        "  xai:",
        "    refresh failed: HTTPError status=503",
    ]


@pytest.mark.parametrize("change", ["unit", "missing", "duplicate", "conflicting", "zero", "precision", "unlabelled"])
def test_microsoft_article_fail_closed(change: str) -> None:
    html = MICROSOFT_ARTICLE.read_text()
    if change == "unit":
        html = html.replace("1M characters", "1M tokens")
    elif change == "missing":
        html = html.replace("MAI-Voice-2.1-Flash:", "Another model:")
    elif change in {"duplicate", "conflicting"}:
        html += MICROSOFT_ARTICLE.read_text().replace("$22", "$23" if change == "conflicting" else "$22")
    elif change == "zero":
        html = html.replace("$22", "$0")
    elif change == "precision":
        html = html.replace("$22", "$22.0000001")
    else:
        html = html.replace('class="text-lead"', 'class="description"')
    with pytest.raises(ValueError):
        speech.parse_microsoft_prices(html)


MICROSOFT_MODELS = ("microsoft/mai-voice-2.1", "microsoft/mai-voice-2.1-flash")


def _assert_only_microsoft_held(
    snapshot: Path, previous: dict[str, object], output: str, reason: str,
) -> None:
    after = json.loads(snapshot.read_text())
    prices = after["prices"]
    assert {model: prices[model] for model in MICROSOFT_MODELS} == {
        model: previous["prices"][model] for model in MICROSOFT_MODELS  # type: ignore[index]
    }
    assert _rates(after) == _rates(previous)
    assert _held_section(output) == ["  microsoft:", f"    refresh failed: {reason}"]


@pytest.mark.parametrize(("today", "status"), [
    (date(2026, 12, 31), 500),
    # Refused, and nobody has read the page since the day it was due.
    (READ_AGAIN_BY["microsoft"], 403),
])
def test_microsoft_fetch_failure_holds_only_microsoft(
    refresh_sources: tuple[Path, dict[str, str]], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], today: date, status: int,
) -> None:
    snapshot, _ = refresh_sources
    previous = json.loads(snapshot.read_text())
    if today.year == 2027:
        previous["token_prices"] = NEW_TOKEN_PRICES
    get = speech.requests.get

    def reject(url: str, **kwargs: object) -> requests.Response:
        if url == speech.MICROSOFT_URL:
            response = requests.Response()
            response.status_code = status
            return response
        return get(url, **kwargs)

    _freeze_today(monkeypatch, today)
    monkeypatch.setattr(speech.requests, "get", reject)
    assert speech.refresh() == 0
    _assert_only_microsoft_held(snapshot, previous, capsys.readouterr().out, f"HTTPError status={status}")


def test_a_page_that_refuses_the_runner_keeps_the_prices_a_person_read(
    refresh_sources: tuple[Path, dict[str, str]], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    snapshot, _ = refresh_sources
    previous = json.loads(snapshot.read_text())
    get = speech.requests.get

    def reject(url: str, **kwargs: object) -> requests.Response:
        if url in (speech.MICROSOFT_URL, speech.ELEVENLABS_URL):
            response = requests.Response()
            response.status_code = 403
            return response
        return get(url, **kwargs)

    today = min(READ_AGAIN_BY["microsoft"], READ_AGAIN_BY["elevenlabs"]) - timedelta(days=1)
    _freeze_today(monkeypatch, today)
    monkeypatch.setattr(speech.requests, "get", reject)
    assert speech.refresh() == 0
    after = json.loads(snapshot.read_text())
    assert _rates(after) == {**_rates(previous), "token_prices": NEW_TOKEN_PRICES}
    # Counted as refreshed, so nothing reports them as stuck until that day.
    assert set(after["source_checked_at"].values()) == {f"{today.isoformat()}T00:00:00+00:00"}
    output = capsys.readouterr().out
    assert speech.HELD_FOR_REVIEW_HEADING not in output
    for source in ("elevenlabs", "microsoft"):
        assert f"  {source}: kept committed prices (the page refuses our runner; read by hand)" in output


def test_a_refused_page_that_nobody_reads_by_hand_is_held() -> None:
    response = requests.Response()
    response.status_code = 403
    refused = requests.HTTPError(response=response)
    assert hand_read("elevenlabs", refused, date(2026, 12, 27))
    assert not hand_read("minimax", refused, date(2026, 12, 27))
    assert not hand_read("elevenlabs", requests.ConnectionError(), date(2026, 12, 27))
    assert not hand_read("elevenlabs", ValueError("changed page"), date(2026, 12, 27))


def test_every_source_says_when_its_prices_were_last_confirmed(
    refresh_sources: tuple[Path, dict[str, str]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot, pages = refresh_sources
    minimax = pages[speech.MINIMAX_URL]
    pages[speech.MINIMAX_URL] = "moved"
    sources = {slug for slug, _load in speech._sources(date(2026, 12, 31))}
    # A held source has the snapshot's own day until its first refresh.
    for day, expected in ((date(2026, 12, 31), "2026-12-30"), (date(2027, 1, 1), "2026-12-30"),
                          (date(2027, 1, 2), "2027-01-02"), (date(2027, 1, 3), "2027-01-02")):
        _freeze_today(monkeypatch, day)
        pages[speech.MINIMAX_URL] = minimax if day == date(2027, 1, 2) else "moved"
        assert speech.refresh() == 0
        checked = json.loads(snapshot.read_text())["source_checked_at"]
        assert checked == {
            slug: f"{expected if slug == 'minimax' else day.isoformat()}T00:00:00+00:00" for slug in sources
        }
        assert all(datetime.fromisoformat(value).tzinfo is not None for value in checked.values())


def test_microsoft_missing_price_holds_only_microsoft(
    refresh_sources: tuple[Path, dict[str, str]], capsys: pytest.CaptureFixture[str],
) -> None:
    snapshot, pages = refresh_sources
    previous = json.loads(snapshot.read_text())
    pages[speech.MICROSOFT_URL] = pages[speech.MICROSOFT_URL].replace("$15", "Unavailable")
    assert speech.refresh() == 0
    _assert_only_microsoft_held(
        snapshot, previous, capsys.readouterr().out,
        "ValueError: Missing or conflicting Microsoft speech tariff: mai-voice-2.1-flash",
    )


@pytest.mark.parametrize("today", [date(2026, 12, 31), date(2027, 1, 1), date(2027, 1, 2)])
def test_refresh_publishes_dated_gemini_transition(
    refresh_sources: tuple[Path, dict[str, str]], monkeypatch: pytest.MonkeyPatch, today: date,
) -> None:
    snapshot, _ = refresh_sources
    before = json.loads(snapshot.read_text())
    _freeze_today(monkeypatch, today)
    # Start from the old snapshot even after the boundary: a missed refresh
    # must catch up. A subsequent refresh must remain publishable too.
    for _ in range(2):
        speech.refresh()
        after = json.loads(snapshot.read_text())
        assert after["checked_on"] == today.isoformat()
        assert _rates(after) == {
            **_rates(before), "token_prices": OLD_TOKEN_PRICES if today.year == 2026 else NEW_TOKEN_PRICES,
        }


@pytest.mark.parametrize("change", ["early", "input_only", "output_only", "wrong_old", "next_doubling", "character"])
def test_refresh_holds_unapproved_doubling(
    refresh_sources: tuple[Path, dict[str, str]], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], change: str,
) -> None:
    snapshot, pages = refresh_sources
    today = date(2026, 12, 31) if change == "early" else date(2027, 1, 1)
    _freeze_today(monkeypatch, today)
    if change == "early":
        pages[speech.GEMINI_URL] = pages[speech.GEMINI_URL].replace(
            "December 31, 2026", "December 30, 2026"
        ).replace("January 1, 2027", "December 31, 2026")
    elif change == "input_only":
        pages[speech.GEMINI_URL] = pages[speech.GEMINI_URL].replace("$18 (audio)", "$9 (audio)")
    elif change == "output_only":
        pages[speech.GEMINI_URL] = pages[speech.GEMINI_URL].replace("$1.00 (text)", "$0.50 (text)")
    elif change == "wrong_old":
        before = json.loads(snapshot.read_text())
        before["token_prices"]["google/gemini-3.8-flash-tts"]["output"] = 8_000_000
        snapshot.write_text(json.dumps(before))
    elif change == "next_doubling":
        before = json.loads(snapshot.read_text())
        before["token_prices"] = NEW_TOKEN_PRICES
        snapshot.write_text(json.dumps(before))
        pages[speech.GEMINI_URL] = pages[speech.GEMINI_URL].replace(
            "$1.00 (text)", "$2.00 (text)"
        ).replace("$18 (audio)", "$36 (audio)").replace("$12 (audio)", "$24 (audio)")
    else:
        url = speech.SOURCES["x-ai/grok-voice-tts-1.0"]
        pages[url] = pages[url].replace("$15", "$30")
    previous = json.loads(snapshot.read_text())
    held_slug = "xai" if change == "character" else "gemini"
    assert speech.refresh() == 0
    after = json.loads(snapshot.read_text())
    # The unapproved move holds its own source; every other source published
    # (on 2027-01-01 Gemini's approved dated transition still lands).
    assert after["prices"] == previous["prices"]
    assert after["request_prices"] == previous["request_prices"]
    assert after["token_prices"] == (
        NEW_TOKEN_PRICES if held_slug == "xai" else previous["token_prices"]
    )
    assert after["checked_on"] == today.isoformat()
    held = _held_section(capsys.readouterr().out)
    assert held[0] == f"  {held_slug}:"
    assert held[1].startswith("    refresh failed: ValueError: Speech price change requires review: ")
    assert len(held) == 2


@pytest.mark.parametrize("today, change", [
    (date(2026, 12, 31), "scheduled"),
    (date(2027, 1, 1), "scheduled"),
    (date(2027, 2, 1), "scheduled"),
    (date(2026, 12, 31), "early"),
    (date(2027, 1, 1), "chat"),
    (date(2027, 1, 1), "input_only"),
    (date(2027, 1, 1), "output_only"),
    (date(2027, 1, 1), "different"),
    (date(2027, 1, 1), "wrong_old"),
    (date(2027, 1, 1), "next_doubling"),
])
def test_gemini_tariff_manifest_spike_gate_and_publication(
    refresh_sources: tuple[Path, dict[str, str]], tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    today: date, change: str,
) -> None:
    from copy import deepcopy
    from dataclasses import replace

    from scripts import check_price_spike
    from scripts.pricing import refresh
    from scripts.pricing.base import ModelPrice, ProviderPricingResult
    from scripts.pricing.providers import gemini
    from trusted_router import pricing_approvals

    speech_path, _ = refresh_sources
    _freeze_today(monkeypatch, today)
    monkeypatch.setattr(pricing_approvals, "datetime", speech.datetime)
    speech.refresh()
    tariffs = json.loads(speech_path.read_text())["token_prices"]
    old_tariffs = deepcopy(OLD_TOKEN_PRICES)
    flash = "google/gemini-3.8-flash-tts"
    chat = "google/gemini-3.8-flash"
    discovered = "google/gemini-test-new-chat"
    should_hold = change != "scheduled"
    # Simulate bad downstream data independently of the speech refresh guard:
    # the manifest/workflow gates must not rely on that earlier validation.
    if change == "early":
        tariffs = deepcopy(NEW_TOKEN_PRICES)
    elif change == "input_only":
        tariffs[flash]["output"] = OLD_TOKEN_PRICES[flash]["output"]
    elif change == "output_only":
        tariffs[flash]["input"] = OLD_TOKEN_PRICES[flash]["input"]
    elif change == "different":
        tariffs[flash]["output"] += 1
    elif change == "wrong_old":
        old_tariffs[flash]["output"] -= 1
    elif change == "next_doubling":
        old_tariffs = deepcopy(NEW_TOKEN_PRICES)
        tariffs = {model: {k: v * 2 for k, v in pair.items()} for model, pair in tariffs.items()}
    # The workflow starts refresh in a new process after speech.refresh();
    # emulate its import of the freshly written speech snapshot without reload
    # side effects on other tests' runtime catalog objects.
    monkeypatch.setattr(gemini, "SPEECH_MODELS", {
        model: replace(gemini.SPEECH_MODELS[model], input_token_cost=pair["input"],
                       output_token_cost=pair["output"])
        for model, pair in tariffs.items()
    })
    manifest_dir = tmp_path / "provider_models"
    manifest_dir.mkdir()
    manifest = manifest_dir / "google-ai-studio.json"
    manifest.write_text(json.dumps({
        "provider": "google-ai-studio", "price_scale": "microdollars_per_million",
        "models": [
            {"id": model, "upstream_id": model.removeprefix("google/"),
             "input_token_price_per_m": pair["input"],
             "output_token_price_per_m": pair["output"]}
            for model, pair in {**old_tariffs, chat: {"input": 1_000_000, "output": 2_000_000}}.items()
        ],
    }))
    snapshot = tmp_path / "openrouter_snapshot.json"
    snapshot.write_text(json.dumps({"models": [{
        "id": chat, "pricing": {"prompt": "0.000001", "completion": "0.000002"},
        "endpoints": [{"tr_provider_slug": "google-ai-studio", "tag": "google-ai-studio",
                       "model_id": chat.removeprefix("google/"),
                       "pricing": {"prompt": "0.000001", "completion": "0.000002"}}],
    }]}))
    parsers = tmp_path / "parsers"
    parsers.mkdir()
    monkeypatch.setattr(refresh, "SNAPSHOT_PATH", snapshot)
    monkeypatch.setattr(refresh, "PROVIDER_MANIFEST_DIR", manifest_dir)
    monkeypatch.setattr(refresh, "PARSERS_DIR", parsers)
    monkeypatch.setattr(refresh, "PROVIDER_SLUGS", ("gemini",))
    monkeypatch.setattr(gemini, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(gemini, "_DISCOVERED_MANIFEST_ROWS", {
        model: {"id": model, "upstream_id": model.removeprefix("google/")}
        for model in (*tariffs, chat, discovered)
    })
    monkeypatch.setattr(refresh, "build_openrouter_snapshot", lambda: json.loads(snapshot.read_text()))
    monkeypatch.setattr(refresh, "_new_parser_requirements", lambda *_args: {})
    monkeypatch.setattr(refresh, "configure_runtime_required_models", lambda _requirements: None)
    chat_price = 2_000_000 if change == "chat" else 1_100_000

    def fetch():
        return {"gemini": ProviderPricingResult(slug="gemini", source="api", prices={
            chat: ModelPrice(chat_price, 2_000_000),
            discovered: ModelPrice(1_000_000, 2_000_000),
        })}, []

    monkeypatch.setattr(refresh, "_fetch_all_providers", fetch)
    real_spiking_results = refresh._spiking_results
    holds = []

    def inspect_candidate(baseline, results, held, rises):
        detected = real_spiking_results(baseline, results, held, rises)
        holds.append(detected)
        # Exercise the workflow's CLI gate as well as the orchestrator's gate,
        # before rollback can hide an incorrect approval or rejection.
        assert check_price_spike.main([
            str(baseline / snapshot.name), str(snapshot),
            "--before-provider-manifests", str(baseline / manifest_dir.name),
            "--after-provider-manifests", str(manifest_dir),
        ]) == (1 if detected else 0)
        return detected

    monkeypatch.setattr(refresh, "_spiking_results", inspect_candidate)
    manifest_before = manifest.read_bytes()
    # A late first run must catch up, and a repeated run must not freeze Gemini.
    for _ in range(2):
        holds.clear()
        assert refresh.main([]) == 0
        output = capsys.readouterr().out
        assert bool(holds[0]) == should_hold
        assert (refresh.HELD_FOR_REVIEW_HEADING in output) == should_hold
        rows = {row["id"]: row for row in json.loads(manifest.read_text())["models"]}
        published_chat = json.loads(snapshot.read_text())["models"][0]["endpoints"][0]["pricing"]
        if should_hold:
            assert "gemini" in holds[0]
            assert manifest.read_bytes() == manifest_before
            assert discovered not in rows
            assert published_chat["prompt"] == "0.000001"
        else:
            assert discovered in rows
            assert published_chat["prompt"] == "0.0000011"
            assert rows[chat]["input_token_price_per_m"] == chat_price
            for model, pair in tariffs.items():
                assert rows[model]["input_token_price_per_m"] == pair["input"]
                assert rows[model]["output_token_price_per_m"] == pair["output"]


GEMINI_MARKDOC = Path(__file__).parent / "fixtures/pricing/gemini_aistudio_markdoc_2026-11-07.md"
# 2026-12-26: AI Studio serves its app's page, and the document as escaped text
# in it, with HTML tables (the sections of the audio models).
GEMINI_PAGE = Path(__file__).parent / "fixtures/pricing/gemini_aistudio_page_2026-12-26.html"
MISTRAL_AUDIO_PRICING = Path(__file__).parent / "fixtures/pricing/mistral_audio_pricing_2026-11-07.html"
MISTRAL_DEPRECATED_MODELS = Path(__file__).parent / "fixtures/pricing/mistral_deprecated_models_2026-11-07.html"
# Redesigned table (2026-11-28): Deprecation/Retirement header columns, "Oct 31,
# 2026" dates, and aliases beside the dated id in the API cell.
MISTRAL_DEPRECATED_MODELS_HEADED = (
    Path(__file__).parent / "fixtures/pricing/mistral_deprecated_models_2026-11-28.html"
)


@pytest.mark.parametrize("today, expected", [
    (date(2026, 11, 7), OLD_TOKEN_PRICES),
    (date(2027, 1, 1), NEW_TOKEN_PRICES),
])
def test_gemini_markdoc_pricing_page_parses_standard_tts_tariffs(
    today: date, expected: dict[str, dict[str, int]],
) -> None:
    # 2026-11-07: ai.google.dev 301s to aistudio.google.com, which serves the
    # Markdoc source as text/markdown; the HTML-only parser found no <h2>.
    assert speech.parse_gemini_token_prices(GEMINI_MARKDOC.read_text(), today=today, include_previews=True) == expected
    page = GEMINI_PAGE.read_text()
    # A heading of the app around the document does not make it the older HTML page.
    for source in (page, page.replace("<noscript>", "<h2>Pricing</h2><noscript>")):
        assert speech.parse_gemini_token_prices(source, today=today, include_previews=True) == expected


@pytest.mark.parametrize("old, new", [
    ("## Gemini 3.8 Flash TTS {", "## Gemini 3.8 Flash Voice {"),
    ("$9.00 (audio) through December 31, 2026.", "$9.00 per hour through December 31, 2026."),
    ("Paid Tier, per 1M tokens in USD", "Paid Tier, per 1M characters in USD"),
    ("<noscript>", "<noscript><pre></pre>"),
])
def test_a_changed_gemini_page_is_not_read(old: str, new: str) -> None:
    page = GEMINI_PAGE.read_text()
    assert old in page
    with pytest.raises(ValueError):
        speech.parse_gemini_token_prices(page.replace(old, new), today=date(2026, 12, 26), include_previews=True)


def test_fish_prices_fail_closed_on_unit_or_promo_change() -> None:
    from datetime import UTC, datetime

    now = datetime(2026, 12, 11, tzinfo=UTC)
    for bad in (FISH_MARKDOWN.replace("UTF-8 bytes", "characters"), FISH_MARKDOWN.replace("$10.00", "$11.00"),
                FISH_MARKDOWN.replace("`s2.1-pro`", "`s2-pro`")):
        with pytest.raises(ValueError):
            speech.parse_fish_byte_prices(bad, now=now)


@pytest.mark.parametrize("old, new, message", [
    ("## Gemini 3.8 Flash TTS  {%", "## Gemini 3.8 Flash Voice  {%", "Missing Gemini speech section"),
    ('{% tab title="Standard" %}\n  {% table %}\n  * Feature\n  * Free Tier\n  * Paid Tier, per 1M tokens in USD',
     '{% tab title="Standard" %}\n  {% table %}\n  * Feature\n  * Free Tier\n  * Paid Tier, per 1M characters in USD',
     "Missing Standard per-token speech pricing"),
    ("$0.50 (text) through December 31, 2026.", "$0.50 per 1M characters through December 31, 2026.",
     "Conflicting or expired Gemini speech tariff"),
])
def test_gemini_markdoc_pricing_fails_closed(old: str, new: str, message: str) -> None:
    source = GEMINI_MARKDOC.read_text()
    # Edit only the Flash TTS section; other models share the same markup.
    flash = source.index("## Gemini 3.8 Flash TTS")
    head, tail = source[:flash], source[flash:]
    assert old in tail
    with pytest.raises(ValueError, match=message):
        speech.parse_gemini_token_prices(head + tail.replace(old, new, 1), today=date(2026, 11, 7))


def test_gemini_markdoc_standard_tab_is_selected_over_batch() -> None:
    source = GEMINI_MARKDOC.read_text()
    standard = '{% tab title="Standard" %}'
    flash = source.index("## Gemini 3.8 Flash TTS")
    # Dropping the Flash section's Standard tab must not fall back to Batch.
    head, tail = source[:flash], source[flash:]
    with pytest.raises(ValueError, match="Missing Standard per-token speech pricing"):
        speech.parse_gemini_token_prices(head + tail.replace(standard, '{% tab title="Legacy" %}', 1))


def test_refresh_publishes_gemini_from_markdoc_page(
    refresh_sources: tuple[Path, dict[str, str]], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    snapshot, pages = refresh_sources
    pages[speech.GEMINI_URL] = GEMINI_MARKDOC.read_text()
    _freeze_today(monkeypatch, date(2026, 11, 7))
    assert speech.refresh() == 0
    assert json.loads(snapshot.read_text())["token_prices"] == OLD_TOKEN_PRICES
    assert speech.HELD_FOR_REVIEW_HEADING not in capsys.readouterr().out


def test_mistral_deprecated_voxtral_table_dates() -> None:
    assert speech.parse_mistral_lifecycle(
        MISTRAL_DEPRECATED_MODELS.read_text(), "voxtral-mini-tts-2603",
    ) == (date(2026, 10, 31), date(2027, 4, 30))
    with pytest.raises(ValueError, match="Missing or conflicting Mistral lifecycle row"):
        speech.parse_mistral_lifecycle(MISTRAL_DEPRECATED_MODELS.read_text(), "voxtral-mini-tts-9999")


@pytest.mark.parametrize(
    "upstream_id", ["voxtral-mini-tts-2603", "voxtral-mini-2602", "voxtral-mini-latest"],
)
def test_mistral_headed_lifecycle_table_dates(upstream_id: str) -> None:
    # Refresh runs 46198885213 and 46199960467 held Mistral on this layout.
    assert speech.parse_mistral_lifecycle(
        MISTRAL_DEPRECATED_MODELS_HEADED.read_text(), upstream_id,
    ) == (date(2026, 10, 31), date(2027, 4, 30))


def test_mistral_headed_lifecycle_table_matches_whole_ids_only() -> None:
    html = MISTRAL_DEPRECATED_MODELS_HEADED.read_text()
    # "voxtral-mini" is a prefix of listed ids, never an id of its own.
    for upstream_id in ("voxtral-mini", "voxtral-mini-tts-9999"):
        with pytest.raises(ValueError, match="Missing or conflicting Mistral lifecycle row"):
            speech.parse_mistral_lifecycle(html, upstream_id)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("Apr 30, 2027", "Apr 31, 2027"),  # not a calendar date
        ("Apr 30, 2027", "Soon 30, 2027"),  # date-shaped, unknown month
        ("Apr 30, 2027", "-"),  # no retirement date
        ("Apr 30, 2027", "Apr 30, 2027 Jun 30, 2027"),  # two dates in one column
        ("Apr 30, 2027", "Oct 1, 2026"),  # retires before it is deprecated
    ],
)
def test_mistral_headed_lifecycle_table_rejects_unreadable_dates(old: str, new: str) -> None:
    html = MISTRAL_DEPRECATED_MODELS_HEADED.read_text()
    row_start = html.index("voxtral-mini-tts-2603")
    row_end = html.index("</tr>", row_start)
    html = html[:row_start] + html[row_start:row_end].replace(old, new) + html[row_end:]
    with pytest.raises(ValueError, match="Unrecognized Mistral lifecycle dates"):
        speech.parse_mistral_lifecycle(html, "voxtral-mini-tts-2603")


def test_mistral_headed_lifecycle_table_needs_both_date_columns() -> None:
    html = MISTRAL_DEPRECATED_MODELS_HEADED.read_text().replace(">Retirement<", ">Retired<", 1)
    with pytest.raises(ValueError, match="Unrecognized Mistral lifecycle table columns"):
        speech.parse_mistral_lifecycle(html, "voxtral-mini-tts-2603")


def test_mistral_price_page_without_voxtral_tts_row_is_a_missing_tariff() -> None:
    # Only "Voxtral TTS 3" remains; never bind its $13 tariff to 26.03.
    with pytest.raises(speech.MissingSpeechTariff):
        speech.parse_character_price("mistralai/voxtral-mini-tts-2603", MISTRAL_AUDIO_PRICING.read_text())


def _mistral_deprecated_pages(pages: dict[str, str], lifecycle: Path = MISTRAL_DEPRECATED_MODELS) -> None:
    pages[speech.SOURCES["mistralai/voxtral-mini-tts-2603"]] = MISTRAL_AUDIO_PRICING.read_text() + (
        '<table><tr><th>Model</th><th>Input</th><th>Cached input</th><th>Output</th></tr>'
        '<tr><td>Voxtral Mini TTS 3</td><td>$13 /M Chars</td><td>-</td><td>-</td></tr></table>'
    )
    pages[speech.MISTRAL_MODELS_URL] = lifecycle.read_text()


@pytest.mark.parametrize(
    "lifecycle", [MISTRAL_DEPRECATED_MODELS, MISTRAL_DEPRECATED_MODELS_HEADED], ids=["legacy", "headed"],
)
def test_refresh_keeps_deprecated_voxtral_price_while_mistral_schedules_retirement(
    refresh_sources: tuple[Path, dict[str, str]], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], lifecycle: Path,
) -> None:
    snapshot, pages = refresh_sources
    _mistral_deprecated_pages(pages, lifecycle)
    previous = json.loads(snapshot.read_text())
    _freeze_today(monkeypatch, date(2026, 12, 30))
    assert speech.refresh() == 0
    after = json.loads(snapshot.read_text())
    assert after["prices"]["mistralai/voxtral-mini-tts-2603"] == (
        previous["prices"]["mistralai/voxtral-mini-tts-2603"]
    )
    out = capsys.readouterr().out
    assert "  mistral: refreshed mistralai/voxtral-mini-tts-3" in out
    assert speech.HELD_FOR_REVIEW_HEADING not in out


@pytest.mark.parametrize("change", ["moved_retirement", "after_retirement", "not_deprecated"])
def test_refresh_holds_voxtral_when_the_deprecation_does_not_cover_today(
    refresh_sources: tuple[Path, dict[str, str]], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], change: str,
) -> None:
    snapshot, pages = refresh_sources
    _mistral_deprecated_pages(pages)
    today = date(2027, 4, 30) if change == "after_retirement" else date(2026, 12, 30)
    if change == "moved_retirement":
        pages[speech.MISTRAL_MODELS_URL] = pages[speech.MISTRAL_MODELS_URL].replace(
            "4/30/2027", "1/31/2027",
        )
    elif change == "not_deprecated":
        pages[speech.MISTRAL_MODELS_URL] = pages[speech.MISTRAL_MODELS_URL].replace(
            "voxtral-mini-tts-2603", "voxtral-mini-tts-2604",
        )
    _freeze_today(monkeypatch, today)
    previous = json.loads(snapshot.read_text())
    assert speech.refresh() == 0
    assert json.loads(snapshot.read_text())["prices"] == previous["prices"]
    held = _held_section(capsys.readouterr().out)
    assert held[0] == "  mistral:"
    assert held[1].startswith("    refresh failed: ValueError: ")


def test_voxtral_tts_retirement_is_scheduled_without_substitution(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import timedelta

    from trusted_router import catalog, provider_lifecycle
    from trusted_router.catalog_data import ModelEndpoint

    cutoff = datetime(2027, 4, 30, tzinfo=UTC)
    model, native = "mistralai/voxtral-mini-tts-2603", "voxtral-mini-tts-2603"
    assert provider_lifecycle.MISTRAL_VOXTRAL_TTS_2603_RETIREMENT_AT == cutoff
    entries = [
        entry for entry in provider_lifecycle.provider_retirements()
        if entry.provider == "mistral" and model in entry.model_ids
    ]
    assert len(entries) == 1
    assert entries[0].effective_at == cutoff
    assert entries[0].upstream_ids == frozenset({native})
    # Mistral names Voxtral TTS 3, which TrustedRouter does not list.
    assert entries[0].replacement_model_ids == ()
    retired = provider_lifecycle.provider_model_retired
    assert not retired("mistral", model, native, at=cutoff - timedelta(microseconds=1))
    assert retired("mistral", model, native, at=cutoff)
    assert retired("mistral", "unknown-canonical", native, at=cutoff)
    # Tinfoil's open-weight Voxtral 4B TTS is a different model and provider.
    assert not retired("tinfoil", "mistralai/voxtral-4b-tts-2603", "voxtral-tts", at=cutoff)
    endpoints = {}
    for slug in ("mistral", "unaffected-provider"):
        endpoint = ModelEndpoint(
            id=f"{model}@{slug}/Credits", model_id=model, provider=slug,
            usage_type="Credits", upstream_id=native,
        )
        endpoints[endpoint.id] = endpoint
    monkeypatch.setattr(catalog, "MODEL_ENDPOINTS", endpoints)
    monkeypatch.setattr(provider_lifecycle, "_utc_now", lambda: cutoff - timedelta(microseconds=1))
    assert len(catalog.endpoints_for_model(model)) == 2
    monkeypatch.setattr(provider_lifecycle, "_utc_now", lambda: cutoff)
    assert [row.provider for row in catalog.endpoints_for_model(model)] == ["unaffected-provider"]


def test_refresh_holds_voxtral_when_the_headed_table_moves_its_retirement(
    refresh_sources: tuple[Path, dict[str, str]], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    snapshot, pages = refresh_sources
    _mistral_deprecated_pages(pages, MISTRAL_DEPRECATED_MODELS_HEADED)
    pages[speech.MISTRAL_MODELS_URL] = pages[speech.MISTRAL_MODELS_URL].replace(
        "Apr 30, 2027", "Jan 31, 2027",
    )
    _freeze_today(monkeypatch, date(2026, 12, 30))
    previous = json.loads(snapshot.read_text())
    assert speech.refresh() == 0
    assert json.loads(snapshot.read_text())["prices"] == previous["prices"]
    held = _held_section(capsys.readouterr().out)
    assert held[0] == "  mistral:"
    assert "retirement to 2027-01-31" in held[1]
