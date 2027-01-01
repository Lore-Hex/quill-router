from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest

from scripts.pricing import refresh, vertex_prices
from scripts.pricing.base import ModelPrice
from scripts.pricing.providers import google_vertex as vertex
from tests import catalog_vehicles
from tests.provider_holds import assert_still_served
from trusted_router import provider_lifecycle

MODEL = "google/gemini-3.8-flash"


@pytest.fixture(autouse=True)
def no_live_claude_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vertex, "_live_claude_rows", lambda headers: {})


def _table(rows: list[list[str]], *, tier: str = "", region: bool = True) -> str:
    headers = (
        ["Model", "Type"]
        + (["Region"] if region else [])
        + [
            f"Price (/1M tokens) <= 200K input tokens{tier}",
            f"Price (/1M tokens) > 200K input tokens{tier}",
            f"Price (/1M tokens) <= 200K cached input tokens{tier}",
            f"Price (/1M tokens) > 200K cached input tokens{tier}",
        ]
    )
    return (
        "<table>"
        + "".join(
            "<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>" for row in [headers, *rows]
        )
        + "</table>"
    )


def _rates(
    label: str,
    *,
    inp: str = "$0.75",
    out: str = "$3.75",
    cached: str = "$0.075",
    region: str = "Global",
) -> list[list[str]]:
    return [
        [label, "Input (text, image, video, audio)", region, inp, inp, cached, cached],
        ["", "Text output (response and reasoning)", region, out, out, "N/A", "N/A"],
    ]


@pytest.mark.parametrize(
    "day,expected", [(date(2026, 12, 31), 750_000), (date(2027, 1, 1), 1_500_000)]
)
def test_vertex_current_dates_global_standard_only(day: date, expected: int) -> None:
    current = _rates("Gemini 3.8 Flash* through December 31, 2026")
    future = _rates(
        "Gemini 3.8 Flash Starting January 1, 2027", inp="$1.50", out="$7.50", cached="$0.15"
    )
    nonglobal = _rates("Gemini 3.8 Flash", inp="$8", out="$9", cached="$1", region="Non-global")
    html = _table(current + future + nonglobal)
    html += _table(_rates("Gemini 3.8 Flash", inp="$9"), tier=" with Priority")
    html += _table(_rates("Gemini 3.8 Flash", inp="$0.10"), tier=" with Flex/Batch")
    price = vertex_prices.parse(html, as_of=day)[MODEL]
    assert price.prompt_micro_per_m == expected
    assert price.completion_micro_per_m == expected * 5
    assert price.tiers[0].prompt_cached_micro_per_m == expected // 10
    # From the day of the change on, and for any day after it, the page also states the price before.
    introductory = ModelPrice(750_000, 3_750_000, prompt_cached_micro_per_m=75_000)
    assert vertex_prices.before_changes(html, as_of=day) == ({MODEL: (introductory,)} if day.year == 2027 else {})
    assert vertex_prices.before_changes(html, as_of=date(2027, 3, 1)) == {MODEL: (introductory,)}


def _doubling(label: str = "Gemini 3.8 Flash") -> list[list[str]]:
    return _rates(f"{label}* through December 31, 2026") + _rates(
        f"{label} Starting January 1, 2027", inp="$1.50", out="$7.50", cached="$0.15")


def test_vertex_dates_of_other_things_do_not_hide_a_change() -> None:
    other = "<table><tr><td>Batch starting Jan 1, 2027</td></tr><tr><td>Tuning starting January 2, 2027</td></tr></table>"
    before = vertex_prices.before_changes(other + _table(_doubling()), as_of=date(2027, 1, 3))
    assert [price.prompt_micro_per_m for price in before[MODEL]] == [750_000, 1_500_000]


@pytest.mark.parametrize(("ends", "in_the_week"), [
    (" through January 8, 2027", 1_500_000), (" until January 8, 2027", None), (" through Jan 8, 2027", None),
])
def test_vertex_price_that_ends_is_not_current_forever(ends: str, in_the_week: int | None) -> None:
    week = _rates("Gemini 3.8 Flash starting January 1, 2027" + ends, inp="$1.50")
    html = _table(_rates("Gemini 3.8 Flash through December 31, 2026") + week + _rates("Gemini 3.6 Flash"))
    current = vertex_prices.parse(html, as_of=date(2027, 1, 8)).get(MODEL)
    assert (current and current.prompt_micro_per_m) == in_the_week
    assert set(vertex_prices.parse(html, as_of=date(2027, 1, 16))) == {"google/gemini-3.6-flash"}


def test_vertex_label_may_name_a_second_model_after_its_date() -> None:
    label = "Gemini 4 Carbon (Starting December 1, 2026), Gemini 4 Carbon Cyber Permissive"
    html = _table(_rates("Gemini 4 Carbon* through November 30, 2026") + _rates(label, inp="$2"))
    assert vertex_prices.parse(html, as_of=date(2027, 1, 1))["google/gemini-4-carbon"].prompt_micro_per_m == 2_000_000
    assert vertex_prices.before_changes(html, as_of=date(2027, 1, 1))["google/gemini-4-carbon"][0].prompt_micro_per_m == 750_000


def test_vertex_page_with_an_undated_price_beside_the_old_one_announces_nothing() -> None:
    html = _table(
        _rates("Gemini 3.8 Flash* through December 31, 2026") + _rates("Gemini 3.8 Flash", inp="$1.50", out="$7.50")
        + _doubling("Gemini 3.7 Flash"))
    day = date(2027, 1, 2)
    assert vertex_prices.parse(html, as_of=day)[MODEL].prompt_micro_per_m == 1_500_000
    assert set(vertex_prices.before_changes(html, as_of=day)) == {"google/gemini-3.7-flash"}


def test_vertex_reader_passes_on_what_its_page_announced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = tmp_path / "google-vertex.json"
    manifest.write_text(json.dumps({"provider": "google-vertex", "models": [{
        "id": MODEL, "upstream_id": "gemini-3.8-flash", "routable": True,
        "input_token_price_per_m": 750_000, "output_token_price_per_m": 3_750_000}]}))
    html = _table(_doubling()).replace("December 31, 2026", "October 31, 2026").replace("January 1, 2027", "November 1, 2026")
    monkeypatch.setattr(vertex, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(vertex, "_authorization", lambda: ({}, "project"))
    monkeypatch.setattr(vertex, "_live_model_ids", lambda headers: {"gemini-3.8-flash"})
    monkeypatch.setattr(vertex, "_metadata", lambda: {MODEL: {"context_length": 1_048_576, "max_output_tokens": 65_536}})
    monkeypatch.setattr(vertex, "fetch_html", lambda url: html)
    monkeypatch.setattr(vertex, "_probe", lambda *args: (True, 200))
    result = vertex.fetch()
    assert result.prices[MODEL].prompt_micro_per_m == 1_500_000
    assert [price.prompt_micro_per_m for price in result.announced[MODEL]] == [750_000]


def test_vertex_tiers_cached_reads_and_audio_not_blended() -> None:
    rows = [
        [
            "Gemini 2.5 Pro",
            "Input (text, image, video, audio)",
            "$1.25",
            "$2.50",
            "$0.125",
            "$0.25",
        ],
        ["", "Input (audio)", "$9", "$10", "$1", "$2"],
        ["", "Text output (response and reasoning)", "$10", "$15", "N/A", "N/A"],
    ]
    price = vertex_prices.parse(_table(rows, region=False))["google/gemini-2.5-pro"]
    assert [
        (
            t.max_prompt_tokens,
            t.prompt_micro_per_m,
            t.completion_micro_per_m,
            t.prompt_cached_micro_per_m,
        )
        for t in price.tiers
    ] == [(200_000, 1_250_000, 10_000_000, 125_000), (None, 2_500_000, 15_000_000, 250_000)]


def test_vertex_conflicting_current_rates_fail_closed() -> None:
    with pytest.raises(ValueError, match="conflicting current"):
        vertex_prices.parse(
            _table(_rates("Gemini 3.8 Flash") + _rates("Gemini 3.8 Flash", inp="$2"))
        )


def test_vertex_partial_sku_never_borrows_next_model_output() -> None:
    html = _table(_rates("Gemini 3 Flash Preview")[:1] + _rates("Gemini 3.8 Flash"))
    assert set(vertex_prices.parse(html)) == {MODEL}


def test_vertex_future_model_names_need_no_release_mapping() -> None:
    assert "google/gemini-4.2-flash-lite" in vertex_prices.parse(
        _table(_rates("Gemini 4.2 Flash-Lite"))
    )


@pytest.mark.parametrize(
    "day,expected",
    [(date(2026, 10, 21), 2_000_000), (date(2026, 11, 30), 2_000_000),
     (date(2026, 12, 1), 4_000_000)],
)
def test_vertex_argon_live_flat_tables_and_promotion(day: date, expected: int) -> None:
    html = (Path(__file__).parent / "fixtures/pricing/vertex_argon.html").read_text()
    price = vertex_prices.parse(html, as_of=day)["google/gemini-4-argon"]
    assert len(price.tiers) == 1
    assert price.prompt_micro_per_m == expected
    assert price.completion_micro_per_m == expected * 5
    assert price.tiers[0].prompt_cached_micro_per_m == expected // 20
    assert "google/gemini-4-argon-cyber-permissive" not in vertex_prices.parse(html, as_of=day)


def _gemini4_cache_write_page() -> str:
    # Live Gemini 4 section captured 2026-11-12, after Google added Gemini 4
    # Hydrogen, renamed "Cached input" to "Cache read" and added "Cache write".
    return (Path(__file__).parent / "fixtures/pricing/vertex_gemini4_cache_write.html").read_text()


@pytest.mark.parametrize("model", ["argon", "carbon"])
@pytest.mark.parametrize(
    "day,expected",
    [(date(2026, 11, 12), 2_000_000), (date(2026, 11, 30), 2_000_000),
     (date(2026, 12, 1), 4_000_000)],
)
def test_vertex_gemini4_cache_read_and_write_columns(model: str, day: date, expected: int) -> None:
    prices = vertex_prices.parse(_gemini4_cache_write_page(), as_of=day)
    price = prices[f"google/gemini-4-{model}"]
    assert len(price.tiers) == 1
    assert price.prompt_micro_per_m == expected
    assert price.completion_micro_per_m == expected * 5
    assert price.tiers[0].prompt_cached_micro_per_m == expected // 20
    assert f"google/gemini-4-{model}-cyber-permissive" not in prices
    assert not any("hydrogen" in mid for mid in prices)


def test_vertex_published_cache_write_tariff_holds_the_model() -> None:
    # ModelPrice cannot bill cache writes, so a priced cache-write cell is an
    # incomplete tariff: hold that model, keep its N/A siblings.
    html = _gemini4_cache_write_page().replace("Gemini 4 Hydrogen", "Gemini 4 Pro")
    prices = vertex_prices.parse(html, as_of=date(2026, 11, 12))
    assert "google/gemini-4-pro" not in prices
    assert {"google/gemini-4-argon", "google/gemini-4-carbon"} <= prices.keys()


def test_vertex_recognizes_unversioned_helium_but_holds_cache_write_price() -> None:
    html = _gemini4_cache_write_page().replace("Gemini 4 Hydrogen", "Gemini Helium")
    assert vertex._CHAT_ID.fullmatch("gemini-helium")
    assert not vertex._CHAT_ID.fullmatch("gemini-4-helium")
    assert "google/gemini-helium" in vertex_prices.cache_write_held(html)
    assert "google/gemini-helium" not in vertex_prices.parse(html)


def test_vertex_misplaced_cache_write_column_fails_closed() -> None:
    # Swap the standard table's cache read/write headers: positions are part
    # of the contract, so a moved write column must not be read as cache hits.
    html = _gemini4_cache_write_page().replace("Cache read", "@@", 1)
    html = html.replace("Cache write", "Cache read", 1).replace("@@", "Cache write", 1)
    with pytest.raises(ValueError, match="cache write column moved"):
        vertex_prices.parse(html, as_of=date(2026, 11, 12))


def test_vertex_flat_prices_require_identified_standard_tab() -> None:
    html = (Path(__file__).parent / "fixtures/pricing/vertex_argon.html").read_text()
    # Reordering, selected tabs, and their numeric ids are not billing evidence.
    html = html.replace("Standard Model", "Batch").replace("data-tab-panel-active=\"true\"", "")
    with pytest.raises(ValueError, match="no standard global"):
        vertex_prices.parse(html)


def test_vertex_argon_recovers_unsupported_hold_only_after_canary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = "google/gemini-4-argon"
    manifest = tmp_path / "google-vertex.json"
    manifest.write_text(json.dumps({"provider": "google-vertex", "models": [{
        "id": model, "upstream_id": "gemini-4-argon", "routable": False,
        "routable_reason": "unsupported-vertex-api",
    }]}))
    monkeypatch.setattr(vertex, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(vertex, "_authorization", lambda: ({}, "project"))
    monkeypatch.setattr(vertex, "_live_model_ids", lambda headers: {"gemini-4-argon"})
    monkeypatch.setattr(vertex, "_metadata", lambda: {
        model: {"context_length": 1_048_576, "max_output_tokens": 32_768},
    })
    html = (Path(__file__).parent / "fixtures/pricing/vertex_argon.html").read_text()
    monkeypatch.setattr(vertex, "fetch_html", lambda url: html)
    monkeypatch.setattr(vertex, "parse", lambda html: vertex_prices.parse(html, as_of=date(2026, 10, 21)))
    probes: list[str] = []

    def probe(headers: dict[str, str], project: str, native_id: str) -> tuple[bool, int]:
        probes.append(native_id)
        return True, 200

    monkeypatch.setattr(vertex, "_probe", probe)
    result = vertex.fetch()
    vertex.write_provider_manifest(result)
    row = json.loads(manifest.read_text())["models"][0]
    assert probes == ["gemini-4-argon"]
    assert row["routable"] is True
    assert "routable_reason" not in row
    assert row["input_token_price_per_m"] == 2_000_000


def test_vertex_discovery_paginates_and_rejects_incomplete_feed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pages: list[str] = []

    def fetch(url: str, **kwargs: Any) -> dict[str, Any]:
        assert kwargs["extra_headers"] == {"Authorization": "Bearer test"}
        assert kwargs["follow_redirects"] is False
        pages.append(url)
        if "pageToken" not in url:
            return {
                "publisherModels": [{"name": "publishers/google/models/gemini-3.8-flash"}],
                "nextPageToken": "next",
            }
        return {"publisherModels": [{"name": "publishers/google/models/gemini-3.7-flash"}]}

    monkeypatch.setattr(vertex, "fetch_json", fetch)
    assert vertex._live_model_ids({"Authorization": "Bearer test"}) == {
        "gemini-3.8-flash",
        "gemini-3.7-flash",
    }
    assert len(pages) == 2
    monkeypatch.setattr(
        vertex, "fetch_json", lambda *a, **kw: {"publisherModels": [], "nextPageToken": "next"}
    )
    with pytest.raises(RuntimeError, match="did not advance"):
        vertex._live_model_ids({})
    monkeypatch.setattr(vertex, "fetch_json", lambda *a, **kw: {"error": {}})
    with pytest.raises(RuntimeError, match="list missing"):
        vertex._live_model_ids({})


@pytest.mark.parametrize(
    "ok,status", [(True, 200), (False, 403), (False, 404), (False, 429), (False, None)]
)
def test_vertex_only_admits_its_own_successful_canaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ok: bool, status: int | None
) -> None:
    manifest = tmp_path / "google-vertex.json"
    manifest.write_text(json.dumps({"provider": "google-vertex", "models": []}))
    monkeypatch.setattr(vertex, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(
        vertex, "_authorization", lambda: ({"Authorization": "Bearer test"}, "test-project")
    )
    monkeypatch.setattr(
        vertex,
        "_live_model_ids",
        lambda headers: {"gemini-3.8-flash", "gemini-omni-1.1-flash-preview"},
    )
    monkeypatch.setattr(
        vertex,
        "_metadata",
        lambda: {MODEL: {"context_length": 1_048_576, "max_output_tokens": 65_536}},
    )
    monkeypatch.setattr(vertex, "fetch_html", lambda url: _table(_rates("Gemini 3.8 Flash")))
    monkeypatch.setattr(vertex, "_probe", lambda headers, project, mid: (ok, status))
    result = vertex.fetch()
    vertex.write_provider_manifest(result)
    rows = {r["id"]: r for r in json.loads(manifest.read_text())["models"]}
    assert rows[MODEL]["routable"] is ok
    assert rows[MODEL]["canary_status_code"] == status
    assert rows[MODEL]["cached_input_token_price_per_m"] == 75_000
    assert rows["google/gemini-omni-1.1-flash-preview"]["routable"] is False
    assert (MODEL in refresh._index_provider_prices({"google_vertex": result})) is ok


@pytest.mark.parametrize(
    "mutation", ["thought_only", "empty", "no_usage", "bad_usage", "truncated", "invalid_json"]
)
def test_vertex_canary_rejects_false_positives(
    monkeypatch: pytest.MonkeyPatch, mutation: str
) -> None:
    data: dict[str, Any] = {
        "candidates": [{"content": {"parts": [{"text": "PONG"}]}, "finishReason": "STOP"}],
        "usageMetadata": {"promptTokenCount": 4, "candidatesTokenCount": 2, "totalTokenCount": 6},
    }
    if mutation == "thought_only":
        data["candidates"][0]["content"]["parts"][0]["thought"] = True
    elif mutation == "empty":
        data["candidates"] = []
    elif mutation == "no_usage":
        data.pop("usageMetadata")
    elif mutation == "bad_usage":
        data["usageMetadata"]["promptTokenCount"] = True
    elif mutation == "truncated":
        data["candidates"][0]["finishReason"] = "MAX_TOKENS"
    response = (
        httpx.Response(200, json=data)
        if mutation != "invalid_json"
        else httpx.Response(200, text="invalid")
    )
    monkeypatch.setattr(vertex.httpx, "post", lambda *args, **kwargs: response)
    assert vertex._probe({}, "project", "gemini-3.8-flash")[0] is False


def test_vertex_and_ai_studio_prices_stay_independent() -> None:
    from scripts.pricing.base import ProviderPricingResult

    results = {
        "gemini": ProviderPricingResult(
            slug="gemini", prices={MODEL: ModelPrice(10, 20)}, source="api", fetched_url="studio"
        ),
        "google_vertex": ProviderPricingResult(
            slug="google-vertex",
            prices={MODEL: ModelPrice(30, 40)},
            source="api",
            fetched_url="vertex",
        ),
    }
    indexed = refresh._index_provider_prices(results)[MODEL]
    assert indexed["google-ai-studio"].prompt_micro_per_m == 10
    assert indexed["google-vertex"].prompt_micro_per_m == 30


@pytest.mark.parametrize("hold", sorted(vertex._RECOVERABLE_HOLDS) + [None, "operator-hold"])
def test_vertex_retry_machine_holds_but_never_clear_operator_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hold: str | None
) -> None:
    manifest = tmp_path / "google-vertex.json"
    existing: dict[str, Any] = {
        "id": MODEL,
        "context_length": 1_048_576,
        "max_output_tokens": 65_536,
    }
    if hold:
        existing.update(routable=False, routable_reason=hold)
    manifest.write_text(json.dumps({"provider": "google-vertex", "models": [existing]}))
    monkeypatch.setattr(vertex, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(vertex, "_authorization", lambda: ({}, "project"))
    monkeypatch.setattr(vertex, "_live_model_ids", lambda headers: {"gemini-3.8-flash"})
    monkeypatch.setattr(vertex, "fetch_html", lambda url: _table(_rates("Gemini 3.8 Flash")))
    probes: list[str] = []

    def probe(headers: dict[str, str], project: str, model: str) -> tuple[bool, int]:
        probes.append(model)
        return True, 200

    monkeypatch.setattr(vertex, "_probe", probe)
    result = vertex.fetch()
    vertex.write_provider_manifest(result)
    row = json.loads(manifest.read_text())["models"][0]
    assert probes == (["gemini-3.8-flash"] if hold in vertex._RECOVERABLE_HOLDS else [])
    if hold == "operator-hold":
        assert row["routable"] is False
        assert row["routable_reason"] == hold
        assert not result.price_index_model_ids
    else:
        assert row.get("routable") is not False
        assert "routable_reason" not in row
        assert result.price_index_model_ids == frozenset({MODEL})


def test_vertex_current_chat_manifest_routes_are_published() -> None:
    manifest = vertex._manifest_rows(vertex.MANIFEST_PATH)
    built = catalog_vehicles.registry_endpoints()
    for model_id, row in manifest.items():
        endpoint = built.get(f"{model_id}@google-vertex/prepaid")
        retired = provider_lifecycle.provider_model_retired(
            "google-vertex", model_id, row["upstream_id"]
        )
        if row.get("routable") is False or retired:
            assert endpoint is None, model_id
        else:
            assert endpoint is not None, model_id
            assert endpoint.upstream_id == row["upstream_id"]
            assert endpoint.prompt_price_microdollars_per_million_tokens > 0
            assert endpoint.completion_price_microdollars_per_million_tokens > 0
    assert "google/gemini-3.8-flash-cyber@google-vertex/prepaid" not in built


@pytest.mark.provider_health
def test_vertex_serves_gemini_3_8_flash() -> None:
    # Live provider state: provider-catalog-health.yml reports it hourly, and
    # the price refresh does not wait on it.
    assert_still_served(f"{MODEL}@google-vertex/prepaid")


_GEMINI4 = ("gemini-4-argon", "gemini-4-carbon")


def _serving_row(native_id: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": f"google/{native_id}", "upstream_id": native_id, "routable": True,
        "context_length": 1_048_576, "max_output_tokens": 32_768,
        "input_token_price_per_m": 2_000_000, "output_token_price_per_m": 10_000_000,
        **extra,
    }


def _gemini4_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, html: str, existing: list[dict[str, Any]]
) -> Path:
    manifest = tmp_path / "google-vertex.json"
    manifest.write_text(json.dumps({"provider": "google-vertex", "models": existing}))
    day = date(2026, 11, 12)
    monkeypatch.setattr(vertex, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(vertex, "_authorization", lambda: ({}, "project"))
    monkeypatch.setattr(
        vertex, "_live_model_ids", lambda headers: {row["upstream_id"] for row in existing}
    )
    monkeypatch.setattr(vertex, "_metadata", lambda: {
        row["id"]: {"context_length": 1_048_576, "max_output_tokens": 32_768}
        for row in existing
    })
    monkeypatch.setattr(vertex, "fetch_html", lambda url: html)
    monkeypatch.setattr(vertex, "parse", lambda html: vertex_prices.parse(html, as_of=day))
    monkeypatch.setattr(
        vertex, "cache_write_held", lambda html: vertex_prices.cache_write_held(html, as_of=day)
    )
    monkeypatch.setattr(vertex, "_probe", lambda headers, project, mid: (True, 200))
    return manifest


def _unrecognized_gemini4_page() -> str:
    # The 2026-11-12 failure: Google renamed a column and the parser skipped
    # the whole Gemini 4 table. Simulate the next rename, and keep one other
    # table so the page as a whole still parses.
    page = _gemini4_cache_write_page().replace("Cache read", "Cache hit")
    return page + _table(_rates("Gemini 3.8 Flash"))


def test_vertex_serving_models_that_lose_their_price_fail_the_provider_not_the_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    existing = [_serving_row(mid) for mid in _GEMINI4] + [_serving_row("gemini-3.8-flash")]
    manifest = _gemini4_fetch(tmp_path, monkeypatch, _unrecognized_gemini4_page(), existing)
    before = manifest.read_text()
    with pytest.raises(RuntimeError, match="lost their official price") as raised:
        vertex.fetch()
    assert "google/gemini-4-argon" in str(raised.value)
    assert "google/gemini-4-carbon" in str(raised.value)
    assert "gemini-3.8-flash" not in str(raised.value)
    # The refresh keeps a failed provider's committed manifest.
    assert manifest.read_text() == before


def test_vertex_price_regression_guard_passes_a_page_that_parses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Positive control for the guard above: the same rows on the real page.
    existing = [_serving_row(mid) for mid in _GEMINI4]
    _gemini4_fetch(tmp_path, monkeypatch, _gemini4_cache_write_page(), existing)
    result = vertex.fetch()
    assert {f"google/{mid}" for mid in _GEMINI4} <= result.prices.keys()


def test_vertex_price_regression_guard_ignores_models_already_held_or_retired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    existing = [
        _serving_row("gemini-4-argon", retirement_at="2026-11-01T00:00:00Z"),
        _serving_row("gemini-4-carbon", routable=False, routable_reason="operator-hold"),
        _serving_row("gemini-3.8-flash"),
    ]
    _gemini4_fetch(tmp_path, monkeypatch, _unrecognized_gemini4_page(), existing)
    result = vertex.fetch()
    assert set(result.prices) == {MODEL}


def test_vertex_price_regression_guard_still_holds_unbillable_cache_write_tariffs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A serving model that starts publishing a cache-write tariff is held on
    # purpose (ModelPrice cannot bill it); that is not a parser regression.
    html = _gemini4_cache_write_page().replace("Gemini 4 Hydrogen", "Gemini 4 Pro")
    existing = [_serving_row(mid) for mid in (*_GEMINI4, "gemini-4-pro")]
    _gemini4_fetch(tmp_path, monkeypatch, html, existing)
    result = vertex.fetch()
    assert "google/gemini-4-pro" not in result.prices
    assert {f"google/{mid}" for mid in _GEMINI4} <= result.prices.keys()
