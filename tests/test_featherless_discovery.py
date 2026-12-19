"""Committed Featherless routes must outlive the bounded discovery window."""

from __future__ import annotations

import json
from collections import Counter
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

import httpx
import pytest

from scripts.pricing.providers import featherless
from trusted_router.unserved_route_hold_plan import lift_expired_unserved_holds

AGED_OUT_NATIVE = "Qwen/Qwen3.5-9B"
AGED_OUT_MODEL = "qwen/qwen3.5-9b"


@pytest.mark.parametrize("native", sorted(featherless.DISCOVERY_EXACT_IDS))
def test_gap_candidates_require_exact_name_and_current_plan(native):
    assert featherless._is_discovery_candidate({"id": native, "available_on_current_plan": True})
    assert not featherless._is_discovery_candidate({"id": native, "available_on_current_plan": False})
    assert not featherless._is_discovery_candidate({"id": native + "-other", "available_on_current_plan": True})


def test_new_featherless_routes_cannot_qualify_with_only_http_200():
    spec = featherless.CATALOG.spec
    assert spec.canary_require_message and spec.canary_require_usage and spec.canary_require_model_match


@pytest.fixture
def catalog(monkeypatch, tmp_path):
    monkeypatch.setenv("TR_FEATHERLESS_DISCOVER", "1")
    committed = json.loads(featherless.MANIFEST_PATH.read_text())
    # These tests replay Featherless's API from the committed routes. A route
    # the hourly refresh holds as unserved is still listed by Featherless, so
    # start from the manifest with that hold lifted, the way the refresh's own
    # step lifts it. A row that is unroutable for any other reason stays so.
    lift_expired_unserved_holds(committed["models"], now=datetime.max.replace(tzinfo=UTC), provider=featherless.SLUG)
    # A model Featherless refuses today is on sale here too, so that no test
    # depends on which ones the latest refresh found refused.
    for row in committed["models"]:
        if row.get("routable_reason") == "provider-not-deployed":
            row.pop("routable_reason")
            row["routable"] = True
    # Replay a qualified 1214 route even before the first snapshot lands.
    # A failed live canary should not change this offline fixture's inputs.
    native_1214 = "deepseek-ai/DeepSeek-V4.1-Flash-1214"
    committed["models"] = [r for r in committed["models"] if r.get("upstream_id") != native_1214]
    committed["models"].append({
        "id": "deepseek/deepseek-v4.1-flash-1214", "upstream_id": native_1214, "routable": True,
        "input_token_price_per_m": 100000, "output_token_price_per_m": 600000,
    })
    manifest = tmp_path / "featherless.json"
    manifest.write_text(json.dumps(committed))
    # Only curated models remain in the recent-model listing. All other
    # committed routes must be checked through authenticated model details.
    details = {
        row["upstream_id"]: {
            "id": row["upstream_id"],
            "available_on_current_plan": True,
            "context_length": 32_768,
            "pricing": {"prompt": "0.00000017", "completion": "0.00000025"},
        }
        for row in committed["models"]
        if row.get("routable", True)
    }
    listing = [deepcopy(details[native]) for native in featherless.CURATED_NATIVE_MODELS]
    requests = []

    def api(url, *, extra_headers, follow_redirects=True):
        assert extra_headers == {"Authorization": "Bearer test-key"}
        requests.append(url)
        if url.startswith(featherless.URL + "?"):
            assert not follow_redirects
            return {"data": listing, "pagination": {
                "current_page": 1, "per_page": 1000, "total_items": len(listing), "total_pages": 1,
            }}
        payload = details[unquote(url.removeprefix(featherless.URL + "/"))]
        if isinstance(payload, Exception):
            raise payload
        return payload

    monkeypatch.setenv("FEATHERLESS_API_KEY", "test-key")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.txt"))
    monkeypatch.setattr(featherless, "fetch_json", api)
    html = (Path(__file__).parent / "fixtures/pricing/featherless_request_pricing_2026-10-11.html")
    def fetch_html(url):
        if url == featherless.PRICING_URL:
            return html.read_text()
        native = url.removeprefix("https://featherless.ai/models/")
        assert native in details
        assert native in featherless._EXACT_PRICE_CARDS or featherless._uses_chat_card(native)
        return f"<h1>{native}</h1><span><span>Pricing:</span>Input $0.17 / Cached $0.01 / Output $0.25</span>"

    monkeypatch.setattr(featherless, "fetch_html", fetch_html)
    monkeypatch.setattr(featherless.CATALOG, "manifest_path", manifest)
    monkeypatch.setattr(featherless.CATALOG, "upstream_id_map", {})
    monkeypatch.setattr(featherless.CATALOG, "discovered_rows", {})
    monkeypatch.setattr(featherless.CATALOG, "_fetched", False)
    return details, listing, requests, manifest


def test_committed_chat_family_rechecks_card_outside_listing(catalog):
    details, _, _, manifest = catalog
    native = "arcee-ai/Llama-3.1-SuperNova-Lite"
    # Replay the first refresh after discovery, even before the bot commits this row.
    committed = json.loads(manifest.read_text())
    if native not in details:
        committed["models"].append({"id": native.lower(), "upstream_id": native, "routable": True})
        manifest.write_text(json.dumps(committed))
    details[native] = {**details[AGED_OUT_NATIVE], "id": native}
    price = featherless.fetch().prices[native.lower()]
    assert price.tiers[0].prompt_cached_micro_per_m == 10_000

    details[native]["pricing"] = {"prompt": "0.00000018", "completion": "0.00000025"}
    with pytest.raises(RuntimeError, match="authenticated/published price mismatch"):
        featherless.fetch()


def test_discovers_eligible_models_beyond_first_page(monkeypatch):
    pages_seen = []
    ids = ["community/model", "Qwen/not-on-plan", "Qwen/later"]

    def listing(url, *, extra_headers, follow_redirects):
        assert extra_headers == {"Authorization": "Bearer test-key"}
        assert not follow_redirects
        parts = urlsplit(url)
        assert f"{parts.scheme}://{parts.netloc}{parts.path}" == featherless.URL
        query = parse_qs(parts.query)
        assert query["available_on_current_plan"] == ["true"]
        assert query["status"] == ["active"]
        page = int(query["page"][0])
        pages_seen.append(page)
        rows = [{"id": ids[page - 1], "available_on_current_plan": page != 2}]
        if page == 3:
            rows.insert(0, {"id": ids[1], "available_on_current_plan": False})
        return {"pagination": {"current_page": page, "per_page": 2, "total_pages": 3,
                               "total_items": 5 if page == 2 else 6}, "data": rows}

    monkeypatch.setattr(featherless, "fetch_json", listing)
    assert list(featherless._listed_candidates("test-key")) == ["Qwen/later"]
    assert pages_seen == [1, 2, 3]


def test_huihui_qwen_is_scoped_to_exact_publisher_variant_and_plan(catalog, monkeypatch):
    details, listing, requests, manifest = catalog
    native = "huihui-ai/Huihui-Qwen3.8-27B-abliterated"
    detail_url = f"{featherless.URL}/{quote(native, safe='')}"
    probes = []

    def probe(**request):
        probes.append(request["model"])
        return request["model"] == native

    monkeypatch.setattr("scripts.pricing.providers._direct_openai.probe_openai_chat", probe)
    # Exercise first discovery even after the hourly job has shipped this row.
    before = json.loads(manifest.read_text())
    before["models"] = [row for row in before["models"] if row["upstream_id"] != native]
    manifest.write_text(json.dumps(before))
    source = {"id": native, "available_on_current_plan": True, "context_length": 32768,
              "pricing": {"prompt": "0.0000016", "completion": "0.000012"}}
    listing.extend([source, {**source, "id": native.replace("huihui-ai/", "mirror/")},
                    {**source, "id": native + "-other"}])
    assert not featherless._is_discovery_candidate({**source, "available_on_current_plan": False})
    result = featherless.fetch()
    assert native.lower() in result.prices
    assert native.lower().replace("huihui-ai/", "mirror/") not in result.prices
    assert native.lower() + "-other" not in result.prices
    assert detail_url not in requests
    featherless.write_provider_manifest(result)
    row = next(m for m in json.loads(manifest.read_text())["models"] if m["id"] == native.lower())
    assert probes.count(native) == 1 and row["routable"] is True
    assert (row["upstream_id"], row["input_token_price_per_m"], row["output_token_price_per_m"]) == (
        native, 1_600_000, 12_000_000,
    )

    # A committed model is rechecked by detail even if it leaves the listing.
    listing.remove(source)
    details[native] = deepcopy(source)
    again = featherless.fetch()
    assert requests.count(detail_url) == 1
    assert again.prices[native.lower()] == result.prices[native.lower()]
    featherless.write_provider_manifest(again)
    after = next(m for m in json.loads(manifest.read_text())["models"] if m["id"] == native.lower())
    assert (after["upstream_id"], after["input_token_price_per_m"], after["output_token_price_per_m"]) == (
        native, 1_600_000, 12_000_000,
    )


@pytest.mark.parametrize("broken", ["repeat", "short", "shift", "oversize", "missing", "overlap", "conflict"])
def test_incomplete_pagination_refuses_partial_listing(monkeypatch, broken):
    def listing(url, *, extra_headers, follow_redirects):
        page = int(parse_qs(urlsplit(url).query)["page"][0])
        meta = {"current_page": page, "per_page": 1, "total_pages": 2, "total_items": 2}
        row = {"id": f"Qwen/model-{page}", "available_on_current_plan": True}
        if page == 2:
            if broken == "missing":
                return {"data": [row]}
            if broken == "short":
                return {"pagination": meta, "data": []}
            if broken in {"overlap", "conflict"}:
                row["id"] = "Qwen/model-1"
                row["available_on_current_plan"] = broken != "conflict"
            if broken == "repeat":
                meta["current_page"] = 1
            if broken in {"shift", "oversize"}:
                meta["total_pages"] = meta["total_items"] = 3 if broken == "shift" else 10000
        return {"pagination": meta, "data": [row]}

    monkeypatch.setattr(featherless, "fetch_json", listing)
    with pytest.raises(RuntimeError, match="featherless:"):
        featherless._listed_candidates("test-key")


def test_hourly_refresh_reads_only_curated_and_existing_details(monkeypatch, catalog):
    monkeypatch.delenv("TR_FEATHERLESS_DISCOVER")
    assert "deepseek-ai/DeepSeek-V4.1-Flash-1214" in featherless.CURATED_NATIVE_MODELS
    details, _, requests, _ = catalog
    featherless.fetch()
    assert Counter(requests) == Counter(
        f"{featherless.URL}/{quote(native, safe='')}" for native in details
    )


def test_fetch_keeps_committed_models_outside_discovery_window(catalog):
    details, _, requests, manifest = catalog
    result = featherless.fetch()

    expected = {
        row["id"] for row in json.loads(manifest.read_text())["models"]
        if row.get("routable", True)
    }
    assert set(result.prices) == expected
    price = result.prices[AGED_OUT_MODEL]
    assert price.prompt_micro_per_m == 170_000
    assert price.completion_micro_per_m == 250_000
    assert price.tiers[0].prompt_cached_micro_per_m is None
    # Details are fetched once even for curated/listed manifest rows, and
    # explicitly unroutable manifest rows do not trigger detail lookups.
    assert Counter(requests[1:]) == Counter(
        f"{featherless.URL}/{quote(native, safe='')}" for native in details
    )
    featherless.write_provider_manifest(result)
    assert all(
        "missing_since" not in row and "unresolved_since" not in row
        for row in json.loads(manifest.read_text())["models"] if row["id"] in expected
    )


@pytest.mark.parametrize("missing", [False, True], ids=["unavailable", "404"])
def test_unavailable_committed_detail_follows_normal_delisting(catalog, missing):
    details, listing, _, manifest = catalog
    # The committed aged-out row may already have a miss from the old loader.
    # Start without that marker to exercise both steps of normal delisting.
    committed = json.loads(manifest.read_text())
    for row in committed["models"]:
        if row["id"] == AGED_OUT_MODEL:
            row.pop("missing_since", None)
    manifest.write_text(json.dumps(committed))
    # A stale listing must not override an unavailable/missing model detail.
    listing.append(deepcopy(details[AGED_OUT_NATIVE]))
    if missing:
        response = httpx.Response(404, request=httpx.Request("GET", featherless.URL))
        details[AGED_OUT_NATIVE] = httpx.HTTPStatusError(
            "missing model", request=response.request, response=response,
        )
    else:
        details[AGED_OUT_NATIVE]["available_on_current_plan"] = False

    for miss in (1, 2):
        result = featherless.fetch()
        assert AGED_OUT_MODEL not in result.prices
        assert AGED_OUT_MODEL not in featherless.CATALOG.discovered_rows
        featherless.write_provider_manifest(result)
        row = next(
            row for row in json.loads(manifest.read_text())["models"]
            if row["id"] == AGED_OUT_MODEL
        )
        assert row["missing_since"]
        if miss == 1:
            assert row.get("routable", True)
        else:
            assert row["routable"] is False
            assert row["routable_reason"] == "delisted-upstream"


def _refresh(manifest) -> dict[str, dict]:
    featherless.write_provider_manifest(featherless.fetch())
    return {row["id"]: row for row in json.loads(manifest.read_text())["models"]}


NOT_DEPLOYED = (400, {"error": {"code": "model_not_deployed", "message": "not available for inference"}})
ANSWERED = (200, {"choices": [{"message": {"content": "P"}}]})
# What Featherless reported on December 19, 2026 for a model that refused
# every request, and for DeepSeek V3.1, which answered.
OFFLINE = {"status": "active", "availability": {"tier": "offline"}}
UNSETTLED = [
    (429, {"error": {"code": "capacity_exhausted"}}),
    (400, {"error": {"code": "invalid_request"}}),
    (503, {}),
    (502, None),
    httpx.ReadTimeout("slow"),
]


@pytest.fixture
def answers(monkeypatch):
    """Featherless's reply to a one-token request, by model; none is expected elsewhere."""
    replies: dict[str, object] = {}
    asked: list[str] = []

    def post(url, *, headers, json, timeout):
        assert url == f"{featherless.BASE_URL}/chat/completions"
        assert headers["Authorization"] == "Bearer test-key"
        assert json["max_tokens"] == 1
        asked.append(json["model"])
        reply = replies[json["model"]]
        if isinstance(reply, Exception):
            raise reply
        status, body = reply
        return httpx.Response(status, json=body) if body is not None else httpx.Response(status, text="<html>")

    monkeypatch.setattr(featherless.httpx, "post", post)
    return replies, asked


def _state(rows) -> tuple:
    row = rows[AGED_OUT_MODEL]
    return row.get("routable", True), row.get("routable_reason")


ON_SALE, HELD = (True, None), (False, "provider-not-deployed")


def test_a_model_that_refuses_requests_is_held_and_returns_when_it_answers(catalog, answers):
    details, _, _, manifest = catalog
    replies, asked = answers
    before = _refresh(manifest)
    assert _state(before) == ON_SALE
    assert asked == []

    details[AGED_OUT_NATIVE].update(OFFLINE)
    replies[AGED_OUT_NATIVE] = NOT_DEPLOYED
    for _ in range(3):
        rows = _refresh(manifest)
        assert _state(rows) == HELD
        # Held, not delisted, and nothing else changes.
        assert "missing_since" not in rows[AGED_OUT_MODEL]
        for field in ("input_token_price_per_m", "output_token_price_per_m"):
            assert rows[AGED_OUT_MODEL][field] == before[AGED_OUT_MODEL][field]
        assert {mid for mid, row in rows.items() if row.get("routable", True)} == {
            mid for mid, row in before.items() if row.get("routable", True)
        } - {AGED_OUT_MODEL}

    # A held model is asked whatever its status says, and only an answer frees it.
    details[AGED_OUT_NATIVE].update(status="active", availability={"tier": "warm"})
    assert _state(_refresh(manifest)) == HELD
    for replies[AGED_OUT_NATIVE] in UNSETTLED:
        assert _state(_refresh(manifest)) == HELD
    replies[AGED_OUT_NATIVE] = ANSWERED
    assert _state(_refresh(manifest)) == ON_SALE
    asked.clear()
    assert _state(_refresh(manifest)) == ON_SALE
    assert asked == []


@pytest.mark.parametrize("detail", [
    OFFLINE,
    {"status": "not_deployed", "availability": {"tier": "loading"}},
    {"status": "not_deployed"},
    {"status": "active", "availability": {"tier": "a-new-tier"}},
])
def test_a_doubtful_status_alone_never_takes_a_model_off_sale(catalog, answers, detail):
    details, _, _, manifest = catalog
    replies, asked = answers
    details[AGED_OUT_NATIVE].update(detail)
    for reply in (ANSWERED, *UNSETTLED):
        replies[AGED_OUT_NATIVE] = reply
        asked.clear()
        assert _state(_refresh(manifest)) == ON_SALE
        assert asked == [AGED_OUT_NATIVE]
    replies[AGED_OUT_NATIVE] = NOT_DEPLOYED
    assert _state(_refresh(manifest)) == HELD


def test_a_refused_curated_model_is_held_without_freezing_the_others(catalog, answers):
    details, _, _, manifest = catalog
    native = "deepseek-ai/DeepSeek-V4.1-Flash"
    assert native in featherless.CURATED_NATIVE_MODELS
    details[native].update(OFFLINE)
    answers[0][native] = NOT_DEPLOYED
    details[AGED_OUT_NATIVE]["pricing"] = {"prompt": "0.0000009", "completion": "0.000003"}
    rows = _refresh(manifest)
    assert rows["deepseek/deepseek-v4.1-flash"]["routable_reason"] == "provider-not-deployed"
    assert rows[AGED_OUT_MODEL]["input_token_price_per_m"] == 900_000


@pytest.mark.parametrize("flag", [None, "true", 1, False])
@pytest.mark.parametrize("native, model", [
    (AGED_OUT_NATIVE, AGED_OUT_MODEL),
    ("deepseek-ai/DeepSeek-V4.1-Flash", "deepseek/deepseek-v4.1-flash"),
])
def test_a_held_model_stays_held_whatever_its_plan_flag_says(catalog, answers, native, model, flag):
    details, _, _, manifest = catalog
    replies, _ = answers
    details[native].update(OFFLINE)
    replies[native] = NOT_DEPLOYED
    assert _refresh(manifest)[model]["routable_reason"] == "provider-not-deployed"
    details[native]["available_on_current_plan"] = flag
    for _ in range(3):
        row = _refresh(manifest)[model]
        assert row["routable_reason"] == "provider-not-deployed"
        assert "missing_since" not in row
    details[native]["available_on_current_plan"] = True
    replies[native] = ANSWERED
    assert _refresh(manifest)[model]["routable"] is True


def test_an_account_throttle_stops_the_questions_but_a_busy_model_does_not(catalog, answers):
    details, _, _, manifest = catalog
    replies, asked = answers
    for native, detail in details.items():
        detail.update(OFFLINE)
        replies[native] = (429, {"error": {"code": "capacity_exhausted"}})
    before = {mid for mid, row in _refresh(manifest).items() if row.get("routable", True)}
    assert len(asked) == 12
    asked.clear()
    for code in ("rate_limit_exceeded", None):
        replies.update(dict.fromkeys(replies, (429, {"error": {"code": code}})))
        asked.clear()
        assert {mid for mid, row in _refresh(manifest).items() if row.get("routable", True)} == before
        assert len(asked) == 1


def test_an_answer_never_lifts_a_hold_made_for_another_reason(catalog, answers):
    details, _, _, manifest = catalog
    replies, asked = answers
    raw = json.loads(manifest.read_text())
    for row in raw["models"]:
        if row["id"] == AGED_OUT_MODEL:
            row.update(routable=False, routable_reason="review-pending")
    manifest.write_text(json.dumps(raw))
    details[AGED_OUT_NATIVE].update(OFFLINE)
    replies[AGED_OUT_NATIVE] = ANSWERED
    assert _state(_refresh(manifest)) == (False, "review-pending")
    assert asked == []


def test_one_refresh_asks_a_bounded_number_of_models(catalog, answers):
    details, _, _, manifest = catalog
    replies, asked = answers
    for native, detail in details.items():
        detail.update(OFFLINE)
        replies[native] = NOT_DEPLOYED
    rows = _refresh(manifest)
    held = [row for row in rows.values() if row.get("routable_reason") == "provider-not-deployed"]
    assert len(asked) == len(held) == 12


@pytest.mark.parametrize("status", [401, 429, 500])
def test_committed_detail_request_failure_holds_provider(catalog, status):
    details, _, _, _ = catalog
    response = httpx.Response(status, request=httpx.Request("GET", featherless.URL))
    details[AGED_OUT_NATIVE] = httpx.HTTPStatusError(
        "detail request failed", request=response.request, response=response,
    )
    with pytest.raises(httpx.HTTPStatusError):
        featherless.fetch()


def test_malformed_committed_detail_holds_provider(catalog):
    details, _, _, _ = catalog
    details[AGED_OUT_NATIVE] = []
    with pytest.raises(RuntimeError, match="invalid model detail"):
        featherless.fetch()


@pytest.mark.parametrize("availability", [{}, *[
    {"available_on_current_plan": value} for value in (None, 0, 1, "false", "true", [])
]], ids=["missing", "null", "zero", "one", "false-string", "true-string", "list"])
@pytest.mark.parametrize("already_missing", [False, True])
def test_malformed_availability_preserves_committed_row(
    catalog, capsys, availability, already_missing,
):
    details, listing, _, manifest = catalog
    committed = json.loads(manifest.read_text())
    old = next(row for row in committed["models"] if row["id"] == AGED_OUT_MODEL)
    if not already_missing:
        old.pop("missing_since", None)
    old["cached_input_token_price_per_m"] = 17_000
    manifest.write_text(json.dumps(committed))
    expected = {key: value for key, value in old.items() if key != "missing_since"}

    detail = details[AGED_OUT_NATIVE]
    detail["pricing"] = {"prompt": "0.0000009", "completion": "0.000003"}
    detail["context_length"] = 65_536
    listing.append(deepcopy(detail))
    detail.pop("available_on_current_plan")
    detail.update(availability)

    result = featherless.fetch()
    price = result.prices[AGED_OUT_MODEL]
    assert price.prompt_micro_per_m == old["input_token_price_per_m"]
    assert price.completion_micro_per_m == old["output_token_price_per_m"]
    assert price.tiers[0].prompt_cached_micro_per_m == 17_000
    featherless.write_provider_manifest(result)
    refreshed = next(
        row for row in json.loads(manifest.read_text())["models"] if row["id"] == AGED_OUT_MODEL
    )
    assert refreshed == expected
    assert "missing_since" not in refreshed
    assert capsys.readouterr().err.count("malformed availability") == 1

    # The fallback applies only to this run; a later valid detail takes effect.
    detail["available_on_current_plan"] = True
    recovered = featherless.fetch()
    assert recovered.prices[AGED_OUT_MODEL].prompt_micro_per_m == 900_000
    assert recovered.prices[AGED_OUT_MODEL].completion_micro_per_m == 3_000_000
    assert recovered.prices[AGED_OUT_MODEL].tiers[0].prompt_cached_micro_per_m is None

    # The same malformed availability still fails closed for required models.
    curated = details[featherless.CURATED_NATIVE_MODELS[0]]
    curated.pop("available_on_current_plan")
    curated.update(availability)
    with pytest.raises(RuntimeError, match="not available on current plan"):
        featherless.fetch()
def test_stepfun_releases_are_discovered() -> None:
    """Step 5 Preview launched on Featherless; StepFun is a first-party publisher we route."""
    from scripts.pricing.providers import featherless

    row = {"id": "stepfun-ai/Step-5-Preview", "available_on_current_plan": True}
    assert featherless._is_discovery_candidate(row)
    assert not featherless._is_discovery_candidate({**row, "id": "someone/step-5-finetune"})
    assert not featherless._is_discovery_candidate({**row, "available_on_current_plan": None})


@pytest.mark.parametrize(("reported", "expected"), [
    (1_048_576, 262_144), (262_144, 262_144), (131_072, 131_072),
    (None, 262_144), (0, 262_144), ("unknown", 262_144),
])
def test_flash_refresh_preserves_shared_hosting_cap(catalog, reported, expected):
    details, _, _, manifest = catalog
    native = "MiniMaxAI/MiniMax-M3.1-Flash"
    details[native].update({
        "context_length": reported,
        "tasks": ["image-text-to-text"],
        "features": {"tool_use": True},
    })
    # Repeated discovery must not restore the generic model's 1M window.
    for _ in range(2):
        result = featherless.fetch()
        featherless.write_provider_manifest(result)
        rows = {row["upstream_id"]: row for row in json.loads(manifest.read_text())["models"]}
        row = rows[native]
        assert row["context_length"] == expected
        assert row["input_modalities"] == ["text", "image"]
        assert row["supported_features"] == ["tools"]
        assert row["input_token_price_per_m"] == 170_000
        assert row["output_token_price_per_m"] == 250_000
        assert "cached_input_token_price_per_m" not in row
        assert rows[AGED_OUT_NATIVE]["context_length"] == 32_768
    assert details[native]["context_length"] == reported
