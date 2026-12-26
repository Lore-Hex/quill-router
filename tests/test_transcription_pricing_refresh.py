import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
import requests

from scripts.pricing import transcription
from scripts.pricing.hand_read import READ_AGAIN_BY
from trusted_router.media_discovery import media_discovery
from trusted_router.pricing import customer_fixed_price_microdollars

CHIRP_TARIFF = "<tr><td>Recognition (sku:3099-B70F-0949)</td><td>Standard</td><td>0 minute to 500,000 minute $0.016 / 1 minute, per 1 month / account 500,000 minute to 1,000,000 minute $0.01</td></tr>"


def test_chirp_price_and_limits():
    spec = transcription.TRANSCRIPTION_MODELS["google/chirp-3"]
    assert spec.quote(2_440) == 844
    assert spec.quote(59_000) > 0
    with pytest.raises(ValueError):
        spec.quote(59_001)
    assert spec.pricing == {"input_audio_minute": "0.01688"}
    for invalid in (CHIRP_TARIFF * 2, CHIRP_TARIFF.replace("Standard", "Batch"), CHIRP_TARIFF.replace(" / 1 minute", " / 1 hour")):
        with pytest.raises(transcription.MissingTranscriptionTariff):
            transcription.parse_price(spec.id, invalid)


@pytest.fixture
def sources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "transcription.json"
    path.write_text(transcription.SNAPSHOT.read_text())
    snapshot = json.loads(path.read_text())
    snapshot["checked_on"] = "2026-10-20"
    path.write_text(json.dumps(snapshot))
    pages = {
        transcription.ECB_FX_URL: '<Envelope><Cube><Cube time="2026-10-30"><Cube currency="USD" rate="1.1"/></Cube></Cube></Envelope>',
    }
    for spec in transcription.TRANSCRIPTION_MODELS.values():
        if spec.id == "openai/gpt-transcribe":
            pages[spec.pricing_source] = "gpt-transcribe Transcription audio duration Per minute Price $0.0045"
        elif spec.provider == "openai":
            pages[spec.pricing_source] = "Transcription Cost / minute $0.0065"
        elif spec.provider == "fish-audio":
            pages[spec.pricing_source] = """| `transcribe-2-pro` (recommended) | $0.16 / audio hour |
| `transcribe-1-pro` | $0.36 / audio hour |
Through December 31, 2026 (until January 1, 2027, 00:00 PT / 08:00 UTC), `transcribe-2-pro` is billed at a launch promotion price of $0.06 / audio hour. From then on, it is billed at the list price of $0.16 / audio hour."""
        elif spec.provider == "google-cloud-speech":
            pages[spec.pricing_source] = CHIRP_TARIFF
        elif spec.provider == "grok":
            pages[spec.pricing_source] = "| Speech to Text | $0.10 / hr (REST), $0.20 / hr (Streaming) |"
        elif spec.provider == "meta":
            pages[spec.pricing_source] = "<h3>Muse Voice Transcribe</h3><p>Audio is metered in whole seconds.</p><table><tr><th>Usage</th><th>Price</th></tr><tr><td>Audio processed</td><td>$0.18 per hour</td></tr></table>"
        elif spec.provider == "google-ai-studio":
            pages[spec.pricing_source] = """<h2>Gemini 3.5 Transcribe</h2><h3>Standard</h3><table><tr><th>Feature</th><th>Free Tier</th><th>Paid Tier, per 1M tokens in USD</th></tr>
<tr><td>Input price</td><td>Free</td><td>$2.00 or $0.003/min* (audio)</td></tr><tr><td>Output price (including thinking tokens)</td><td>Free</td><td>$12.00 or $0.002/min* (text)</td></tr></table>"""
        elif spec.provider == "together":
            pages[spec.pricing_source] = "| NVIDIA | Speech-to-Text | Parakeet | nvidia/parakeet-tdt-0.6b-v3 | $0.0015 per audio min (standard), $0.0035 per audio min (realtime) |"
        elif spec.provider == "elevenlabs":
            pages[spec.pricing_source] = "".join(f"<div><h3>{name}</h3>Speech to Text $0.20 Price per hour</div>" for name in ("Scribe v2", "Scribe v2 Medical"))
        elif spec.provider == "deepinfra":
            pages[spec.pricing_source] = json.dumps([
                {"model_name": native, "type": "automatic-speech-recognition",
                 "pricing": {"type": "input_length", "cents_per_input_sec": cents}}
                for native, cents in (("Qwen/Qwen3-ASR-0.6B", 0.000333), ("Qwen/Qwen3-ASR-1.7B", 0.00075),
                                      ("mistralai/Voxtral-Small-24B-2507", 0.005),
                                      ("nvidia/Nemotron-3.5-ASR-Streaming-Multilingual-0.6b", 0.000333),
                                      ("nvidia/NVIDIA-Nemotron-3.5-Transcribe-30B-A4B", 0.00333333))
            ])
        elif spec.upstream_id in {"voxtral-mini-transcribe-3", "voxtral-small-transcribe-3"}:
            pages[spec.pricing_source] = """<table><tr><th>Model</th><th>Input</th><th>Cached input</th><th>Output</th></tr>
            <tr><td>Voxtral Mini Transcribe 3</td><td>$0.0035 /Min</td><td>-</td><td>-</td></tr>
            <tr><td>Voxtral Small Transcribe 3</td><td>$0.004 /Min</td><td>-</td><td>-</td></tr></table>"""
        elif spec.provider == "mistral":
            pages[spec.pricing_source] = "voxtral-mini-2602 $0.003 /Min"
        elif spec.provider == "privatemode":
            pages[spec.pricing_source] = """per audio minute <table>
            <tr><th>Model</th><th>Audio</th></tr>
            <tr><td>Whisper large-v3</td><td>EUR 0.014</td></tr>
            <tr><td>Voxtral Mini 3B</td><td>EUR 0.004</td></tr></table>"""
        elif spec.provider == "tinfoil":
            pages[spec.pricing_source] = json.dumps([
                {"id": "whisper-large-v3-turbo", "type": "audio", "endpoints": ["/v1/audio/transcriptions"],
                 "pricing": {"requestPrice": 0.011, "inputTokenPricePer1M": 0, "outputTokenPricePer1M": 0}},
                {"id": "voxtral-small-24b", "type": "audio", "endpoints": ["/v1/chat/completions"],
                 "pricing": {"requestPrice": 0, "inputTokenPricePer1M": 0.21, "outputTokenPricePer1M": 0.61}},
            ])

    calls = []

    def get(url, **kwargs):
        calls.append(url)
        value = pages[url]
        if isinstance(value, Exception):
            raise value
        response = requests.Response()
        response.status_code = 200
        response._content = value.encode()
        return response

    monkeypatch.setattr(transcription, "SNAPSHOT", path)
    monkeypatch.setattr(transcription.requests, "get", get)
    return path, pages, calls


def url(model):
    return transcription.TRANSCRIPTION_MODELS[model].pricing_source


def test_file_transcription_hourly_billing(sources):
    for mid, rate in (("meta/muse-voice-transcribe-1.0", 180000), ("x-ai/grok-stt-2.0", 100000), ("fish-audio/transcribe-1-pro", 360000)):
        spec = transcription.TRANSCRIPTION_MODELS[mid]
        assert transcription.parse_price(mid, sources[1][url(mid)]) == rate
        assert [spec.quote(ms) for ms in (1, 1000, 1001, 600000)] == [
            (seconds * customer_fixed_price_microdollars(rate) + 3599) // 3600 for seconds in (1, 1, 2, 600)
        ]
        assert set(spec.pricing) == {"input_audio_hour"}
    promo = transcription.TRANSCRIPTION_MODELS["fish-audio/transcribe-2-pro"]
    assert promo.hourly_rate(datetime(2027, 1, 1, 7, 59, 59, tzinfo=UTC)) == 60000
    assert promo.hourly_rate(datetime(2027, 1, 1, 8, tzinfo=UTC)) == 160000


def test_wrong_or_duplicate_rest_rates_fail_closed(sources):
    mid = "x-ai/grok-stt-2.0"
    page = sources[1][url(mid)]
    for changed in (page.replace("(REST)", "(Live)"), page + "\n" + page, page.replace("/ hr", "/ min")):
        with pytest.raises(ValueError):
            transcription.parse_price(mid, changed)
    page = sources[1][url("google/gemini-3.5-transcribe")]
    assert transcription.gemini_file_prices(page) == {"input": 2000000, "output": 12000000}
    for changed in (page.replace("3.5 Transcribe", "3.5 Transcribe Live"), page.replace("per 1M", "per 1K"), page.replace("(audio)", "(text)")):
        with pytest.raises(ValueError):
            transcription.gemini_file_prices(changed)


def test_gpt_transcribe_seconds_and_exact_native_tariff(sources):
    spec = transcription.TRANSCRIPTION_MODELS["openai/gpt-transcribe"]
    raw = sources[1][spec.pricing_source]
    assert transcription.parse_price(spec.id, raw) == 4500
    for wrong in (raw + " " + raw, raw.replace("Per minute", "Per hour"), raw.replace("gpt-transcribe", "another model")):
        with pytest.raises(ValueError):
            transcription.parse_price(spec.id, wrong)
    assert spec.basic_batch and spec.pricing == {"input_audio_minute": "0.004748"}
    assert [spec.quote(ms) for ms in (2440, 3000, 3001, 3750)] == [238, 238, 317, 317]
    discovery = media_discovery(spec.id, [], spec.pricing)
    assert discovery is not None
    assert set(discovery["parameters"]) == {"file", "input_audio", "response_format"}


@pytest.mark.parametrize("model,minute", [
    ("nvidia/parakeet-tdt-0.6b-v3", 1500), ("elevenlabs/scribe-v2", 3333), ("elevenlabs/scribe-v2-medical", 3333),
])
def test_batch_tariff_excludes_live_and_paid_extras(sources, model, minute):
    _, pages, _ = sources
    spec = transcription.TRANSCRIPTION_MODELS[model]
    raw = pages[spec.pricing_source]
    assert transcription.parse_price(model, raw) == minute
    assert spec.response_formats == ("json",)
    assert spec.quote(60_000) == customer_fixed_price_microdollars(minute)
    assert spec.quote(3_457) == (4 * customer_fixed_price_microdollars(minute) + 59) // 60
    with pytest.raises(ValueError):
        transcription.parse_price(model, raw.replace("(standard)", "(realtime)").replace("Price per hour", "Price per minute"))


MISTRAL_DEPRECATED_MODELS = Path(__file__).parent / "fixtures/pricing/mistral_deprecated_models_2026-11-07.html"
MISTRAL_DEPRECATED_MODELS_HEADED = Path(__file__).parent / "fixtures/pricing/mistral_deprecated_models_2026-11-28.html"
# Reduced from Mistral's official 26.02 model page on 2026-11-01: the
# deprecated model's price is absent, not its successor's tariff.
MISTRAL_DEPRECATED_PAGE = """<h1>Voxtral Mini Transcribe 2</h1>
    <p>voxtral-mini-2602</p><p>Deprecated</p><p>Deprecation date 10/31/2026</p>
    <a href="/models/voxtral-mini-transcribe-3-0">Voxtral Mini Transcribe 3</a>"""


@pytest.mark.parametrize("lifecycle", [MISTRAL_DEPRECATED_MODELS, MISTRAL_DEPRECATED_MODELS_HEADED], ids=["legacy", "headed"])
def test_deprecated_tariff_is_kept_while_mistral_schedules_retirement(sources, capsys, monkeypatch, lifecycle):
    # Refresh run 42864346256 (2026-11-10) held all of Mistral for this page.
    # Mistral's models page deprecates voxtral-mini-2602 on 10/31/2026 and
    # retires it on 4/30/2027, the same treatment as Voxtral TTS 26.03.
    path, pages, _ = sources
    previous = json.loads(path.read_text())
    # Since 2026-11-28 the headed table lists "voxtral-mini-2602
    # voxtral-mini-latest" in one API cell (runs 46198885213, 46199960467).
    pages[url("mistralai/voxtral-mini-2602")] = MISTRAL_DEPRECATED_PAGE
    pages[transcription.MISTRAL_MODELS_URL] = lifecycle.read_text()
    monkeypatch.setattr(transcription, "_today", lambda: date(2026, 11, 10))
    assert transcription.refresh() == 0
    after = json.loads(path.read_text())
    assert after["minute_prices"]["mistralai/voxtral-mini-2602"] == previous["minute_prices"]["mistralai/voxtral-mini-2602"]
    assert after["minute_prices"]["openai/whisper-1"] == 6500
    output = capsys.readouterr().out
    assert "Held for price review" not in output


@pytest.mark.parametrize("change", ["no_lifecycle_row", "moved_retirement", "after_retirement", "before_deprecation"])
def test_missing_deprecated_tariff_holds_only_mistral(sources, capsys, monkeypatch, change):
    path, pages, _ = sources
    previous = json.loads(path.read_text())
    pages[url("mistralai/voxtral-mini-2602")] = MISTRAL_DEPRECATED_PAGE
    lifecycle = MISTRAL_DEPRECATED_MODELS.read_text()
    if change == "no_lifecycle_row":
        lifecycle = lifecycle.replace("voxtral-mini-2602", "voxtral-mini-2699")
    elif change == "moved_retirement":
        lifecycle = lifecycle.replace("4/30/2027", "1/31/2027")
    pages[transcription.MISTRAL_MODELS_URL] = lifecycle
    today = {"after_retirement": date(2027, 4, 30), "before_deprecation": date(2026, 10, 30)}.get(change, date(2026, 11, 10))
    monkeypatch.setattr(transcription, "_today", lambda: today)
    assert transcription.refresh() == 0
    after = json.loads(path.read_text())
    assert after["minute_prices"]["mistralai/voxtral-mini-2602"] == previous["minute_prices"]["mistralai/voxtral-mini-2602"]
    assert after["minute_prices"]["openai/whisper-1"] == 6500
    assert after["request_prices"]["openai/whisper-large-v3-turbo"] == 11000
    assert after["checked_on"] == previous["checked_on"]
    output = capsys.readouterr().out
    assert "Held for price review (last published prices kept):" in output
    assert "  mistral: refresh failed: ValueError: " in output


def test_other_missing_tariffs_still_hold(sources, capsys):
    # Only the scheduled Mistral deprecation may keep a committed price.
    path, pages, _ = sources
    pages[url("openai/whisper-1")] = "Whisper pricing moved"
    assert transcription.refresh() == 0
    assert "  openai: refresh failed: ValueError: Missing or conflicting transcription tariff" in capsys.readouterr().out


@pytest.mark.parametrize("price", ["0.012", "0.003"])
def test_twofold_price_change_is_held_without_publishing_it(sources, price, capsys):
    path, pages, _ = sources
    previous = json.loads(path.read_text())
    pages[url("openai/whisper-1")] = f"Transcription Cost / minute ${price}"
    assert transcription.refresh() == 0
    after = json.loads(path.read_text())
    assert after["minute_prices"]["openai/whisper-1"] == previous["minute_prices"]["openai/whisper-1"]
    assert after["token_prices"]["mistralai/voxtral-small-24b"] == {"input": 210000, "output": 610000}
    assert "requires review" in capsys.readouterr().out


def test_shared_provider_is_atomic_and_fetched_once(sources):
    path, pages, calls = sources
    previous = json.loads(path.read_text())
    source = url("openai/whisper-large-v3-turbo")
    rows = json.loads(pages[source])
    rows[1]["pricing"]["outputTokenPricePer1M"] = 99
    pages[source] = json.dumps(rows)
    assert transcription.refresh() == 0
    after = json.loads(path.read_text())
    assert after["request_prices"] == previous["request_prices"]
    assert after["token_prices"] == previous["token_prices"]
    assert calls.count(source) == 1


def test_fx_failure_holds_only_euro_source_and_redacts_transport_error(sources, capsys):
    path, pages, _ = sources
    previous = json.loads(path.read_text())
    pages[transcription.ECB_FX_URL] = requests.ConnectionError("secret-in-transport-url")
    assert transcription.refresh() == 0
    after = json.loads(path.read_text())
    for model in ("openai/whisper-large-v3", "mistralai/voxtral-mini-3b-2507"):
        assert after["minute_prices"][model] == previous["minute_prices"][model]
    assert after["minute_prices"]["openai/whisper-1"] == 6500
    output = capsys.readouterr().out
    assert "privatemode" in output
    assert "secret-in-transport-url" not in output


FISH_PAGE = (Path(__file__).parent / "fixtures/pricing/fish_transcription_2026-12-26.md").read_text()
GEMINI_PAGE = (Path(__file__).parent / "fixtures/pricing/gemini_aistudio_page_2026-12-26.html").read_text()


def test_todays_pages_of_fish_audio_and_google_give_the_committed_prices(sources, capsys):
    path, pages, _ = sources
    previous = json.loads(path.read_text())
    pages[url("fish-audio/transcribe-2-pro")] = FISH_PAGE
    pages[url("google/gemini-3.5-transcribe")] = GEMINI_PAGE
    assert transcription.refresh() == 0
    after = json.loads(path.read_text())
    for section in ("hour_prices", "hour_promotion"):
        assert after[section] == previous[section]
    assert after["token_prices"]["google/gemini-3.5-transcribe"] == previous["token_prices"]["google/gemini-3.5-transcribe"]
    assert "Held for price review" not in capsys.readouterr().out


@pytest.mark.parametrize("old, new", [
    # Another dated price than the launch price that we know of.
    (r"| `transcribe-1-pro` | \$0.36 / audio hour | \$0.36", r"| `transcribe-1-pro` | \$0.36 / audio hour | \$0.40"),
    (r"\$0.06 / audio hour (launch price)", r"\$0.08 / audio hour (launch price)"),
    (r"\$0.06 / audio hour (launch price)", r"\$0.06 / audio hour"),
    ("Price from January 1, 2027 (USD)", "Price from March 1, 2027 (USD)"),
    (r"\$0.16 / audio hour |", r"\$0.16 / session hour |"),
    # A launch price of the other model, for which we have no promotion.
    (r"| `transcribe-1-pro` | \$0.36 / audio hour | \$0.36 / audio hour |",
     r"| `transcribe-1-pro` | \$0.10 / audio hour (launch price) | \$0.36 / audio hour |"
     "\n\n`transcribe-1-pro` is billed at a launch promotion price of $0.10 / audio hour."),
    # The table ends the launch price, and the sentence below it does not.
    (r"\$0.06 / audio hour (launch price)", r"\$0.16 / audio hour"),
])
def test_a_changed_fish_audio_table_holds_its_prices(sources, capsys, old, new):
    path, pages, _ = sources
    previous = json.loads(path.read_text())
    assert old in FISH_PAGE
    pages[url("fish-audio/transcribe-2-pro")] = FISH_PAGE.replace(old, new)
    assert transcription.refresh() == 0
    after = json.loads(path.read_text())
    assert {model: price for model, price in after["hour_prices"].items() if model.startswith("fish-audio/")} == {
        model: price for model, price in previous["hour_prices"].items() if model.startswith("fish-audio/")
    }
    assert "  fish-audio: refresh failed: " in capsys.readouterr().out


def test_a_request_price_on_voxtral_leaves_the_providers_other_models_refreshing(sources, capsys):
    # Tinfoil since December 2026: tokens and a price for each request. Our
    # billing cannot express both, so the model's route is off sale
    # (VOXTRAL_HOLD) and its committed price charges nobody.
    path, pages, _ = sources
    previous = json.loads(path.read_text())
    source = url("mistralai/voxtral-small-24b")
    rows = json.loads(pages[source])
    rows[1]["pricing"]["requestPrice"] = 0.001
    pages[source] = json.dumps(rows)
    assert transcription.refresh() == 0
    after = json.loads(path.read_text())
    assert after["token_prices"]["mistralai/voxtral-small-24b"] == previous["token_prices"]["mistralai/voxtral-small-24b"]
    assert after["request_prices"]["openai/whisper-large-v3-turbo"] == 11000
    output = capsys.readouterr().out
    assert "  mistralai/voxtral-small-24b: kept committed prices, off sale" in output
    assert "Held for price review" not in output


@pytest.mark.parametrize("change", [
    {"requestPrice": None}, {"requestPrice": 0.001, "inputTokenPricePer1M": 0},
    {"requestPrice": -0.001}, {"requestPrice": float("nan")}, {"requestPrice": float("inf")},
])
def test_an_unreadable_voxtral_price_still_holds_the_provider(sources, capsys, change):
    path, pages, _ = sources
    source = url("mistralai/voxtral-small-24b")
    rows = json.loads(pages[source])
    rows[1]["pricing"].update(change)
    pages[source] = json.dumps(rows)
    assert transcription.refresh() == 0
    assert "  tinfoil: refresh failed: " in capsys.readouterr().out


@pytest.mark.parametrize(("days", "held"), [(-1, False), (0, True)])
def test_a_refused_elevenlabs_page_keeps_the_prices_a_person_read_until_the_day_it_is_due(
    sources, monkeypatch, capsys, days, held,
):
    path, pages, _ = sources
    previous = json.loads(path.read_text())
    refused = requests.Response()
    refused.status_code = 403
    pages[url("elevenlabs/scribe-v2")] = requests.HTTPError(response=refused)
    now = datetime.combine(READ_AGAIN_BY["elevenlabs"], datetime.min.time(), tzinfo=UTC) + timedelta(days=days)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(transcription, "datetime", Clock)
    # Fish Audio's page of that day no longer has its launch price.
    pages[url("fish-audio/transcribe-2-pro")] = (
        "| `transcribe-2-pro` (recommended) | $0.16 / audio hour |\n| `transcribe-1-pro` | $0.36 / audio hour |"
    )
    assert transcription.refresh() == 0
    after = json.loads(path.read_text())
    assert after["minute_prices"]["elevenlabs/scribe-v2"] == previous["minute_prices"]["elevenlabs/scribe-v2"]
    providers = {spec.provider for spec in transcription.TRANSCRIPTION_MODELS.values()}
    assert after["source_checked_at"] == {
        provider: "2026-10-20T00:00:00+00:00" if held and provider == "elevenlabs" else now.isoformat()
        for provider in providers
    }
    assert after["checked_on"] == (previous["checked_on"] if held else now.date().isoformat())
    assert ("  elevenlabs: refresh failed: " in capsys.readouterr().out) is held


@pytest.mark.parametrize("majority", [False, True])
def test_strict_majority_source_failures_publish_nothing(sources, majority, capsys):
    path, pages, _ = sources
    previous = path.read_bytes()
    providers = sorted({spec.provider for spec in transcription.TRANSCRIPTION_MODELS.values()})
    failing = set(providers[:len(providers) // 2 + int(majority)])
    for spec in transcription.TRANSCRIPTION_MODELS.values():
        if spec.provider in failing:
            pages[spec.pricing_source] = requests.Timeout("private transport data")
    assert transcription.refresh() == int(majority)
    if majority:
        assert path.read_bytes() == previous
        assert "nothing published" in capsys.readouterr().out


def test_all_sources_refresh_and_update_checked_date(sources):
    path, _, _ = sources
    assert transcription.refresh() == 0
    assert json.loads(path.read_text())["checked_on"] == datetime.now(UTC).date().isoformat()


def test_native_audio_tariff_rejects_duplicate_or_wrong_unit(sources):
    _, pages, _ = sources
    model = "qwen/qwen3-asr-0.6b"
    rows = json.loads(pages[url(model)])
    assert transcription.parse_price(model, json.dumps(rows)) == 200
    with pytest.raises(ValueError):
        transcription.parse_price(model, json.dumps(rows + [rows[0]]))
    rows[0]["pricing"]["type"] = "tokens"
    with pytest.raises(ValueError):
        transcription.parse_price(model, json.dumps(rows))


def test_workflow_reports_transcription_holds_and_preserves_pipefail():
    workflow = (Path(__file__).parents[1] / ".github/workflows/refresh-prices.yml").read_text()
    assert "uv run python -m scripts.pricing.transcription | tee /tmp/transcription-summary.txt" in workflow
    loop = next(line for line in workflow.splitlines() if "for summary in" in line)
    assert "/tmp/transcription-summary.txt" in loop  # noqa: S108 - inspect the workflow, no file access
    assert "set -o pipefail" in workflow
