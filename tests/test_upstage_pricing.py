from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from scripts.pricing.base import ModelPrice
from scripts.pricing.providers import upstage
from trusted_router.provider_manifest_policy import (
    EXPIRED_PROVIDER_MANIFEST,
    _provider_manifest_generated_deadline,
)

SCHEDULE = """
2026-08-05T22:00:00Z|2026-08-11T00:00:00Z|free
2026-08-11T00:00:00Z|2026-09-11T00:00:00Z|input=0.03|cached=0.006|output=0.12
2026-09-11T00:00:00Z|2026-10-10T00:00:00Z|input=0.09|cached=0.018|output=0.36
"""


def document(schedule: str = SCHEDULE) -> str:
    rates = "".join(
        f'<div class="pricing-feature-v2"><div data-rate="{axis}">{price}</div>'
        '<div data-rate-unit="">1M tokens</div></div>'
        for axis, price in (("input", "0.30"), ("cached", "0.06"), ("output", "1.20"))
    )
    return (
        '<div class="pricing-card-v2"><h4>Solar Pro 4</h4>'
        f'{rates}<div data-promo="schedule">{schedule}</div></div>'
    )


def test_solar_pins_inherit_only_standard_rates(monkeypatch):
    monkeypatch.setattr(upstage, "_PRICING_VALID_UNTIL", None)
    monkeypatch.setattr(upstage, "fetch_html", lambda _: document() + document().replace("Solar Pro 4", "Solar Mini 4.5"))
    prices = upstage._load_prices()
    for native, family in (("solar-pro4-260806", "solar-pro4"), ("solar-mini-4-5-261203", "solar-mini-4-5")):
        assert prices[f"upstage/{native}"] == prices[f"upstage/{family}"]
        assert upstage.CATALOG.model_id(native) == f"upstage/{native}"
        assert f"upstage/{native}-contributor" not in prices


@pytest.mark.parametrize(
    ("date", "prompt", "cached", "completion", "deadline"),
    [
        ("2026-08-06", 0, 0, 0, "2026-08-11"),
        ("2026-09-10", 30_000, 6_000, 120_000, "2026-09-11"),
        ("2026-09-11", 90_000, 18_000, 360_000, "2026-10-10"),
        ("2026-09-14", 90_000, 18_000, 360_000, "2026-10-10"),
        ("2026-10-10", 300_000, 60_000, 1_200_000, None),
    ],
)
def test_named_rates_and_exact_promotion_boundaries(date, prompt, cached, completion, deadline):
    now = datetime.fromisoformat(date).replace(tzinfo=UTC)
    prices, valid_until = upstage._parse_pricing_document(document(), now=now)
    assert prices == {
        "upstage/solar-pro4": ModelPrice(prompt, completion, prompt_cached_micro_per_m=cached)
    }
    expected = datetime.fromisoformat(deadline).replace(tzinfo=UTC) if deadline else None
    assert valid_until == expected


@pytest.mark.parametrize(
    "schedule",
    [
        "broken",
        "2026-09-11|2026-10-10|free",
        "2026-10-10T00:00:00Z|2026-09-11T00:00:00Z|free",
        "2026-09-11T00:00:00Z|2026-10-10T00:00:00Z|input=0.09|output=0.36",
        "2026-09-11T00:00:00Z|2026-10-10T00:00:00Z|input=NaN|cached=0.01|output=0.36",
        "2026-09-11T00:00:00Z|2026-10-10T00:00:00Z|input=0.09|cached=0.1|output=0.36",
    ],
)
def test_malformed_schedule_fails_closed(schedule):
    with pytest.raises(RuntimeError):
        upstage._parse_pricing_document(document(schedule), now=datetime(2026, 9, 14, tzinfo=UTC))


@pytest.mark.parametrize("replacement", ["1K tokens", "1M images", ""])
def test_wrong_unit_fails_closed(replacement):
    with pytest.raises(RuntimeError, match="unit"):
        upstage._parse_pricing(document().replace("1M tokens", replacement))


def test_empty_template_schedule_uses_regular_rates():
    prices, deadline = upstage._parse_pricing_document(document(""), now=datetime(2026, 9, 14, tzinfo=UTC))
    assert prices["upstage/solar-pro4"] == ModelPrice(300_000, 1_200_000, prompt_cached_micro_per_m=60_000)
    assert deadline is None


@pytest.mark.parametrize("day,prompt,deadline", [
    (10, 90_000, datetime(2026, 10, 11, tzinfo=UTC)),
    (11, 150_000, None),
    (12, 150_000, None),
])
def test_annotated_and_open_ended_promotion_schedule(day, prompt, deadline):
    schedule = (
        "2026-09-11T00:00:00Z|2026-10-11T00:00:00Z|input=0.09|cached=0.018|output=0.36|note=short\n"
        "2026-10-11T00:00:00Z||input=0.15|cached=0.03|output=0.60"
    )
    prices, until = upstage._parse_pricing_document(document(schedule), now=datetime(2026, 10, day, tzinfo=UTC))
    assert prices["upstage/solar-pro4"].tiers[0].prompt_micro_per_m == prompt
    assert until == deadline


@pytest.mark.parametrize("schedule", [
    "2026-10-11T00:00:00Z||input=0.15|cached=0.03|output=0.60|discount=0.1",
    "2026-10-11T00:00:00Z||input=0.15|cached=0.03|output=0.60|note=x|note=y",
])
def test_open_ended_schedule_still_rejects_unknown_price_axes(schedule):
    with pytest.raises(RuntimeError):
        upstage._parse_pricing_document(document(schedule), now=datetime(2026, 10, 12, tzinfo=UTC))


@pytest.mark.parametrize("value", [None, 123, "nonsense", "2026-09-15"])
def test_invalid_promotion_expiry_fails_closed(value):
    raw = {"generated_at": "2026-09-14T00:00:00Z", "pricing_valid_until": value}
    assert _provider_manifest_generated_deadline(raw, 14) == EXPIRED_PROVIDER_MANIFEST


def test_promotion_expiry_can_only_shorten_manifest_lifetime():
    generated = datetime(2026, 9, 14, tzinfo=UTC)
    raw = {"generated_at": generated.isoformat()}
    assert _provider_manifest_generated_deadline(raw, 14) == generated + timedelta(days=14)
    raw["pricing_valid_until"] = (generated + timedelta(days=1)).isoformat()
    assert _provider_manifest_generated_deadline(raw, 14) == generated + timedelta(days=1)
    raw["pricing_valid_until"] = (generated + timedelta(days=30)).isoformat()
    assert _provider_manifest_generated_deadline(raw, 14) == generated + timedelta(days=14)


def test_writer_persists_and_clears_promotion_expiry(monkeypatch, tmp_path):
    import json

    path = tmp_path / "upstage.json"
    path.write_text('{"models": []}')
    monkeypatch.setattr(upstage.CATALOG, "manifest_path", path)
    def write(_):
        raw = json.loads(path.read_text())
        raw["revision"] = raw.get("revision", 0) + 1
        path.write_text(json.dumps(raw))
        return ["written"]
    monkeypatch.setattr(upstage.CATALOG, "write_provider_manifest", write)
    deadline = datetime(2026, 10, 10, tzinfo=UTC)
    monkeypatch.setattr(upstage, "_PRICING_VALID_UNTIL", deadline)
    assert upstage.write_provider_manifest(None) == ["written"]
    assert json.loads(path.read_text())["pricing_valid_until"] == deadline.isoformat()
    monkeypatch.setattr(upstage, "_PRICING_VALID_UNTIL", None)
    upstage.write_provider_manifest(None)
    assert "pricing_valid_until" not in json.loads(path.read_text())


def test_guarded_writer_does_not_extend_old_promotion(monkeypatch, tmp_path):
    path = tmp_path / "upstage.json"
    original = '{"models": [], "pricing_valid_until": "2026-09-11T00:00:00Z"}'
    path.write_text(original)
    monkeypatch.setattr(upstage.CATALOG, "manifest_path", path)
    monkeypatch.setattr(upstage.CATALOG, "write_provider_manifest", lambda _: ["guarded"])
    monkeypatch.setattr(upstage, "_PRICING_VALID_UNTIL", None)
    assert upstage.write_provider_manifest(None) == ["guarded"]
    assert path.read_text() == original


def _card(name: str, input_price: str, cached: str, output: str) -> str:
    rates = "".join(
        f'<div class="pricing-feature-v2"><div data-rate="{axis}">{price}</div>'
        '<div data-rate-unit="">1M tokens</div></div>'
        for axis, price in (("input", input_price), ("cached", cached), ("output", output))
    )
    return f'<div class="pricing-card-v2"><h4>{name}</h4>{rates}</div>'


# The live page still prints end-of-service cards for Pro 2 and Pro 3.
_POST_RETIREMENT_PAGE = (
    _card("Solar Pro 4", "0.15", "0.03", "0.60")
    + _card("Solar Pro 3", "0.15", "0.015", "0.6")
    + _card("Solar Pro 2", "0.15", "0.015", "0.6")
)


def test_retired_solar_pro2_pro3_keep_tombstones_and_manifest_renews(monkeypatch, tmp_path):
    import json
    from dataclasses import replace

    from scripts.pricing.base import guard_manifest_prune
    from scripts.pricing.providers import _direct_openai
    from scripts.pricing.providers._direct_openai import DirectOpenAIProvider

    committed = upstage.MANIFEST_PATH.read_text(encoding="utf-8")
    before_rows = json.loads(committed)["models"]
    path = tmp_path / "upstage.json"
    path.write_text(committed, encoding="utf-8")
    monkeypatch.setenv("UPSTAGE_API_KEY", "test-only-key")
    monkeypatch.setattr(upstage, "fetch_html", lambda url: _POST_RETIREMENT_PAGE)
    monkeypatch.setattr(
        _direct_openai, "fetch_json", lambda url, *, extra_headers: {"data": [{"id": "solar-pro4"}]}
    )
    monkeypatch.setattr(_direct_openai, "probe_openai_chat", lambda **kwargs: True)
    catalog = DirectOpenAIProvider(replace(upstage.CATALOG.spec), manifest_path=path)

    notes = catalog.write_provider_manifest(catalog.fetch())

    assert not any("mass-prune" in note for note in notes)
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["generated_at"] != json.loads(committed)["generated_at"]
    rows = {row["id"]: row for row in raw["models"]}
    assert rows["upstage/solar-pro4"].get("routable") is not False
    # /v1/models has listed only solar-pro4 since 2026-11-01.
    for model in ("upstage/solar-pro2", "upstage/solar-pro3"):
        assert rows[model]["routable"] is False
        assert rows[model]["routable_reason"] == "delisted-upstream"
        assert rows[model]["missing_since"] == "2026-11-01"
        assert rows[model]["retirement_at"] == "2026-10-29T15:00:00Z"
    # The refresh's outer publication gate accepts the rebuilt manifest too.
    assert guard_manifest_prune(before_rows, raw["models"], provider_slug="upstage") == raw["models"]


# The live page as served on 2026-12-04. Solar Pro 4's schedule ends in two
# open-ended windows: 50% off from 2026-10-20, and the same standard rates plus
# separate Contributor-mode rates from 2026-11-23T05:00Z.
LIVE_PAGE = Path(__file__).parent / "fixtures/pricing/upstage_pricing_api_2026-12-04.html"


def _at(moment: str) -> datetime:
    return datetime.fromisoformat(moment).replace(tzinfo=UTC)


@pytest.mark.parametrize(
    ("moment", "prompt", "cached", "completion", "deadline"),
    [
        ("2026-08-06T00:00:00", 0, 0, 0, "2026-08-11T00:00:00"),
        ("2026-09-12T00:00:00", 90_000, 18_000, 360_000, "2026-10-20T00:00:00"),
        ("2026-10-20T00:00:00", 150_000, 30_000, 600_000, "2026-11-23T05:00:00"),
        ("2026-11-23T04:59:59", 150_000, 30_000, 600_000, "2026-11-23T05:00:00"),
        ("2026-11-23T05:00:00", 150_000, 30_000, 600_000, "2026-12-16T00:00:00"),
        ("2026-12-04T22:00:00", 150_000, 30_000, 600_000, "2026-12-16T00:00:00"),
    ],
)
def test_live_page_with_superseding_open_ended_windows(moment, prompt, cached, completion, deadline):
    # Regression: every refresh since 2026-11-23 raised
    # "upstage: overlapping promotion schedules" on this page.
    prices, valid_until = upstage._parse_pricing_document(
        LIVE_PAGE.read_text(encoding="utf-8"), now=_at(moment)
    )
    assert set(prices) == {"upstage/solar-pro4", "upstage/solar-mini-4-5"}
    assert prices["upstage/solar-pro4"] == ModelPrice(prompt, completion, prompt_cached_micro_per_m=cached)
    assert valid_until == (_at(deadline) if deadline else None)


@pytest.mark.parametrize(("moment", "rates", "deadline"), [
    ("2026-12-15T23:59:59", (10_000, 40_000, 1_000), "2026-12-16T00:00:00"),
    ("2026-12-16T00:00:00", (50_000, 200_000, 5_000), None),
])
def test_mini_promotion_rollover(moment, rates, deadline):
    prices, valid_until = upstage._parse_pricing_document(LIVE_PAGE.read_text(), now=_at(moment))
    prompt, completion, cached = rates
    assert prices["upstage/solar-mini-4-5"] == ModelPrice(prompt, completion, prompt_cached_micro_per_m=cached)
    assert valid_until == (_at(deadline) if deadline else None)


@pytest.mark.parametrize(
    ("day", "prompt", "deadline"),
    [
        (10, 150_000, _at("2026-11-12T00:00:00")),
        (12, 0, _at("2026-11-20T00:00:00")),
        (20, 150_000, None),
    ],
)
def test_later_starting_window_wins_then_open_ended_window_resumes(day, prompt, deadline):
    # The page's promotion script: "Overlapping windows: the one that started later wins."
    schedule = (
        "2026-10-20T00:00:00Z||input=0.15|cached=0.03|output=0.60\n"
        "2026-11-12T00:00:00Z|2026-11-20T00:00:00Z|free"
    )
    prices, until = upstage._parse_pricing_document(
        document(schedule), now=datetime(2026, 11, day, tzinfo=UTC)
    )
    assert prices["upstage/solar-pro4"].tiers[0].prompt_micro_per_m == prompt
    assert until == deadline


def test_later_window_wins_regardless_of_line_order():
    schedule = (
        SCHEDULE.strip()
        + "\n2026-09-12T00:00:00Z|2026-10-11T00:00:00Z|input=0.12|cached=0.024|output=0.48"
    )
    reordered = "\n".join(reversed(schedule.splitlines()))
    for source in (schedule, reordered):
        prices, until = upstage._parse_pricing_document(
            document(source), now=datetime(2026, 9, 14, tzinfo=UTC)
        )
        assert prices["upstage/solar-pro4"] == ModelPrice(
            120_000, 480_000, prompt_cached_micro_per_m=24_000
        )
        # The other window ends a day before, covered by this one: no change.
        assert until == datetime(2026, 10, 11, tzinfo=UTC)


def test_contributor_mode_rates_never_price_the_standard_model():
    # Contributor rates belong to `solar-pro4-contributor`, which Upstage trains on.
    schedule = (
        "2026-11-23T05:00:00Z||input=0.15|cached=0.03|output=0.60"
        "|c-input=0.09|c-cached=0.018|c-output=0.36|c-doc=https://console.upstage.ai/docs/x?a=b&c=d"
    )
    prices, _ = upstage._parse_pricing_document(document(schedule), now=_at("2026-12-04T00:00:00"))
    assert prices["upstage/solar-pro4"] == ModelPrice(
        150_000, 600_000, prompt_cached_micro_per_m=30_000
    )
    assert upstage.CATALOG.model_id("solar-pro4-contributor") is None


@pytest.mark.parametrize(
    "extra",
    [
        "|c-input=NaN|c-cached=0.018|c-output=0.36",
        "|c-input=0.09|c-input=0.08",
        "|c-doc=javascript:alert(1)",
        "|c-doc=",
        "|c-surcharge=0.01",
        "|c-until=soon",
        "|c-until=",
        "|c-until=2027-01-18T00:00:00",
        "|c-until=2027-01-18T00:00:00Z|c-until=2027-01-19T00:00:00Z",
    ],
)
def test_malformed_contributor_fields_fail_closed(extra):
    schedule = "2026-11-23T05:00:00Z||input=0.15|cached=0.03|output=0.60" + extra
    with pytest.raises(RuntimeError):
        upstage._parse_pricing_document(document(schedule), now=_at("2026-12-04T00:00:00"))


def test_the_end_of_the_contributor_rates_ends_no_standard_rate():
    # Solar Mini 4.5's schedule as published on 2026-12-26. The windows of
    # January 4 and 18 repeat the standard rates: only January 7 changes them.
    contributor = "|c-doc=https://console.upstage.ai/docs/x"
    schedule = (
        "2026-12-16T00:00:00Z|2027-01-07T00:00:00Z|input=0.03|cached=0.003|output=0.12|note=short\n"
        "2027-01-04T05:00:00Z|2027-01-07T00:00:00Z|input=0.03|cached=0.003|output=0.12|note=short"
        "|c-input=0.01|c-cached=0.001|c-output=0.04|c-until=2027-01-18T00:00:00Z" + contributor + "\n"
        "2027-01-07T00:00:00Z||input=0.08|cached=0.008|output=0.32"
        "|c-input=0.01|c-cached=0.001|c-output=0.04|c-until=2027-01-18T00:00:00Z" + contributor + "\n"
        "2027-01-18T00:00:00Z||input=0.08|cached=0.008|output=0.32|c-input=0.03|c-cached=0.003|c-output=0.12" + contributor
    )
    for day, rates, until in (
        ("2026-12-26T00:00:00", (30_000, 120_000, 3_000), _at("2027-01-07T00:00:00")),
        ("2027-01-05T00:00:00", (30_000, 120_000, 3_000), _at("2027-01-07T00:00:00")),
        ("2027-01-08T00:00:00", (80_000, 320_000, 8_000), None),
    ):
        prices, valid_until = upstage._parse_pricing_document(document(schedule), now=_at(day))
        assert prices["upstage/solar-pro4"] == ModelPrice(rates[0], rates[1], prompt_cached_micro_per_m=rates[2])
        assert valid_until == until


def test_same_start_duplicate_listing_is_not_ambiguous():
    line = "2026-11-23T05:00:00Z||input=0.15|cached=0.03|output=0.60"
    prices, _ = upstage._parse_pricing_document(
        document(f"{line}\n{line}|note=short"), now=_at("2026-12-04T00:00:00")
    )
    assert prices["upstage/solar-pro4"].tiers[0].prompt_micro_per_m == 150_000


_TIED_SCHEDULE = (
    "2026-10-20T00:00:00Z||input=0.15|cached=0.03|output=0.60\n"
    "2026-12-01T00:00:00Z|2026-12-10T00:00:00Z|input=0.09|cached=0.018|output=0.36\n"
    "2026-12-01T00:00:00Z||input=0.12|cached=0.024|output=0.48"
)


def test_same_start_conflict_fails_the_whole_page_only_while_tied():
    page = document(_TIED_SCHEDULE) + _card("Solar Pro 3", "0.15", "0.015", "0.6")

    # Before the tie: priced, and the manifest expires when the tie begins.
    prices, until = upstage._parse_pricing_document(page, now=_at("2026-11-30T00:00:00"))
    assert prices["upstage/solar-pro4"].tiers[0].prompt_micro_per_m == 150_000
    assert until == _at("2026-12-01T00:00:00")

    # During the tie: no model is priced, not even the untied Pro 3.
    with pytest.raises(RuntimeError, match="disagree on price for upstage/solar-pro4"):
        upstage._parse_pricing_document(page, now=_at("2026-12-04T00:00:00"))

    # After the bounded window ends, one window is open again.
    prices, until = upstage._parse_pricing_document(page, now=_at("2026-12-10T00:00:00"))
    assert prices["upstage/solar-pro4"].tiers[0].prompt_micro_per_m == 120_000
    assert until is None


def test_tie_is_not_rescued_by_a_second_card():
    page = document(_TIED_SCHEDULE) + _card("Solar Pro 4", "0.15", "0.03", "0.60")
    with pytest.raises(RuntimeError, match="disagree on price for upstage/solar-pro4"):
        upstage._parse_pricing_document(page, now=_at("2026-12-04T00:00:00"))


def _stub_refresh(monkeypatch, tmp_path, *, page: str, listed: list[str]):
    """The real fetch and manifest writer, with every network call stubbed."""

    from dataclasses import replace

    from scripts.pricing.providers import _direct_openai
    from scripts.pricing.providers._direct_openai import DirectOpenAIProvider

    path = tmp_path / "upstage.json"
    path.write_text(upstage.MANIFEST_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("UPSTAGE_API_KEY", "test-only-key")
    monkeypatch.setattr(upstage, "fetch_html", lambda url: page)
    monkeypatch.setattr(
        _direct_openai, "fetch_json", lambda url, *, extra_headers: {"data": [{"id": i} for i in listed]}
    )
    monkeypatch.setattr(_direct_openai, "probe_openai_chat", lambda **kwargs: True)
    monkeypatch.setattr(upstage, "_PRICING_VALID_UNTIL", upstage._PRICING_VALID_UNTIL)
    catalog = DirectOpenAIProvider(replace(upstage.CATALOG.spec), manifest_path=path)
    monkeypatch.setattr(upstage, "CATALOG", catalog)
    return catalog, path


def _freeze_clock(monkeypatch, moment: str) -> None:
    frozen = _at(moment)

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return frozen

    monkeypatch.setattr(upstage, "datetime", _Clock)


def _decision_page(name: str) -> str:
    return (
        f"<title>{name.replace('-', ' ').title()} | Upstage Console</title>"
        '<div><span>$<!-- -->0.1<!-- -->/1M tokens</span><span class="detail">Input Token</span></div>'
        '<div><span>Free</span><span class="detail">Output Token</span></div>'
        '<div><span>$0.1/1M tokens</span><span class="detail">Cached Token</span></div>'
    )


@pytest.mark.parametrize(("old", "new"), [
    ("Solar Decide", "Solar Decide Flash"), ("1M tokens", "1K tokens"),
    ("Free", "$0.3/1M tokens"), ("Cached Token", "Input Token"),
    ("$0.1/", "$0.05/"), ("Cached Token", "Other Token"),
])
def test_decide_requires_exact_price_card_and_meter(old, new):
    with pytest.raises(ValueError):
        upstage._decision_input_rate("upstage/solar-decide", _decision_page("solar-decide").replace(old, new))


def test_decide_has_no_chat_or_byok_route(monkeypatch, tmp_path):
    import json

    from scripts.pricing.providers import _direct_openai
    from trusted_router.catalog import MODEL_ENDPOINTS, MODELS
    from trusted_router.provider_manifest_policy import (
        decision_manifest_price_is_valid,
        provider_manifest_valid_until,
    )

    # MODEL_ENDPOINTS uses the published manifest, not the frozen refresh below.
    published = json.loads(upstage.MANIFEST_PATH.read_text(encoding="utf-8"))
    deadline = provider_manifest_valid_until("upstage", published)
    assert deadline is not None and deadline != EXPIRED_PROVIDER_MANIFEST
    _freeze_clock(monkeypatch, "2026-12-09T00:00:00")
    native = ["solar-decide", "solar-decide-flash"]
    catalog, path = _stub_refresh(
        monkeypatch, tmp_path, page=LIVE_PAGE.read_text(encoding="utf-8"),
        listed=["solar-pro4", "solar-mini-4-5", *native],
    )
    calls = []
    monkeypatch.setattr(_direct_openai, "probe_openai_chat", lambda **kw: calls.append(kw["model"]) or True)
    pages = {f"https://console.upstage.ai/docs/models/{name}": _decision_page(name) for name in native}
    pages[upstage.PRICING_URL] = LIVE_PAGE.read_text(encoding="utf-8")
    monkeypatch.setattr(upstage, "fetch_html", pages.__getitem__)
    result = upstage.fetch()
    assert result.prices["upstage/solar-decide"] == ModelPrice(100_000, 0)
    upstage.write_provider_manifest(result)
    assert set(native).isdisjoint(calls)
    rows = {r["id"]: r for r in json.loads(path.read_text())["models"]}
    for name in native:
        mid = "upstage/" + name
        row = rows[mid]
        assert decision_manifest_price_is_valid(row)
        assert not decision_manifest_price_is_valid({**row, "upstream_id": "solar-pro4"})
        assert not decision_manifest_price_is_valid({**row, "pricing_source": upstage.PRICING_URL})
        assert not decision_manifest_price_is_valid({**row, "input_token_price_per_m": 0})
        assert MODELS[mid].supports_decide and not MODELS[mid].supports_chat
        (route,) = [r for r in MODEL_ENDPOINTS.values() if r.model_id == mid]
        assert (route.provider, route.upstream_id, route.usage_type) == ("upstage", name, "Credits")
        assert route.prompt_price_microdollars_per_million_tokens == 105_500
        assert route.completion_price_microdollars_per_million_tokens == 0
        assert route.catalog_valid_until == deadline
        assert route.catalog_is_current(at=deadline - timedelta(microseconds=1))
        assert not route.catalog_is_current(at=deadline)
    _freeze_clock(monkeypatch, "2026-12-24T00:00:00")
    pages["https://console.upstage.ai/docs/models/solar-decide"] = _decision_page("solar-decide").replace("0.1", "0.12")
    updated = upstage.fetch()
    assert updated.prices["upstage/solar-decide"] == ModelPrice(120_000, 0)
    assert updated.prices["upstage/solar-decide-flash"] == ModelPrice(100_000, 0)


def test_live_page_refresh_with_stubbed_discovery_renews_manifest(monkeypatch, tmp_path):
    import json

    from scripts.pricing.base import guard_manifest_prune

    before = json.loads(upstage.MANIFEST_PATH.read_text(encoding="utf-8"))
    _freeze_clock(monkeypatch, "2026-12-07T00:00:00")
    listed = ["solar-pro4", "solar-mini-4-5", "solar-mini-4-5-261203", "solar-pro4-contributor"]
    catalog, path = _stub_refresh(
        monkeypatch, tmp_path, page=LIVE_PAGE.read_text(encoding="utf-8"), listed=listed
    )

    notes = upstage.write_provider_manifest(catalog.fetch())

    assert not any("mass-prune" in note for note in notes)
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["generated_at"] != before["generated_at"]
    assert raw["pricing_valid_until"] == "2026-12-16T00:00:00+00:00"
    rows = {row["id"]: row for row in raw["models"]}
    assert rows["upstage/solar-mini-4-5"]["upstream_id"] == "solar-mini-4-5"
    pin = rows["upstage/solar-mini-4-5-261203"]
    assert pin["upstream_id"] == "solar-mini-4-5-261203"
    for axis in ("input", "cached_input", "output"):
        field = f"{axis}_token_price_per_m"
        assert pin[field] == rows["upstage/solar-mini-4-5"][field]
    assert not any("contributor" in i for i in rows)
    assert rows["upstage/solar-pro4"]["input_token_price_per_m"] == 150_000
    assert rows["upstage/solar-pro4"]["cached_input_token_price_per_m"] == 30_000
    assert rows["upstage/solar-pro4"]["output_token_price_per_m"] == 600_000
    assert rows["upstage/solar-pro4"].get("routable") is not False
    for model in ("upstage/solar-pro2", "upstage/solar-pro3"):
        assert rows[model]["routable"] is False
        assert rows[model]["routable_reason"] == "delisted-upstream"
    assert guard_manifest_prune(before["models"], raw["models"], provider_slug="upstage") == raw["models"]


def test_tie_with_two_listed_models_fails_refresh_instead_of_publishing_a_stale_row(
    monkeypatch, tmp_path
):
    import json

    from scripts.pricing import refresh
    from trusted_router.provider_manifest_policy import provider_manifest_valid_until

    tie_starts = _at("2026-12-01T00:00:00")
    page = document(_TIED_SCHEDULE) + _card("Solar Pro 3", "0.15", "0.015", "0.6")
    catalog, path = _stub_refresh(
        monkeypatch, tmp_path, page=page, listed=["solar-pro3", "solar-pro4"]
    )

    # Hourly refresh before the tie: both models priced, deadline at the tie.
    _freeze_clock(monkeypatch, "2026-11-30T00:00:00")
    upstage.write_provider_manifest(catalog.fetch())
    raw = json.loads(path.read_text(encoding="utf-8"))
    rows = {row["id"]: row for row in raw["models"]}
    for model, prompt in (("upstage/solar-pro3", 150_000), ("upstage/solar-pro4", 150_000)):
        assert rows[model].get("routable") is not False
        assert rows[model]["input_token_price_per_m"] == prompt
    assert raw["pricing_valid_until"] == tie_starts.isoformat()
    assert provider_manifest_valid_until("upstage", raw) == tie_starts
    published = path.read_bytes()

    # Hourly refresh during the tie: the provider fails as a whole, so the
    # writer never runs and the tied model cannot keep its old row live.
    _freeze_clock(monkeypatch, "2026-12-04T00:00:00")
    slug, result, error = refresh._fetch_one("upstage")
    assert (slug, result) == ("upstage", None)
    assert "disagree on price for upstage/solar-pro4" in (error or "")
    assert path.read_bytes() == published
    # The kept manifest's routes already expired when the tie began.
    assert provider_manifest_valid_until("upstage", json.loads(published)) == tie_starts
