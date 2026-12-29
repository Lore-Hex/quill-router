"""A real price rise publishes without a person typing it in, a misread one does not.

On 2026-12-29 four providers' whole price lists had been held for up to 1.8
days, each over one model whose price had really gone up 2x or more.
"""

from __future__ import annotations

import ast
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scripts import check_price_spike
from scripts.check_price_spike import SpikingRoute
from scripts.pricing import refresh
from scripts.pricing.base import ModelPrice, ProviderPricingResult
from scripts.pricing.price_rises import PRICE_FEEDS, PriceRises

START = datetime(2026, 12, 29, 12, 40, tzinfo=UTC)
MODEL = "deepseek/deepseek-v4.1-flash-1214"
ROUTE = f"{MODEL} [morph:morph:morph-dsv41flash-1214]"
OLD, NEW = Decimal("2.9E-8"), Decimal("7.5E-8")


def _listed(*endpoints: dict[str, Any], model: str = MODEL, provider: str = "morph") -> list[dict[str, Any]]:
    return [{"id": model, "endpoints": [{"tr_provider_slug": provider, "pricing": pricing} for pricing in endpoints]}]


def _rises(directory: Path | None = None, *, listed: list[dict[str, Any]] | None = None,
           hours: float = 0) -> PriceRises:
    return PriceRises(listed or [], directory, START + timedelta(hours=hours))


def _spike(new: Decimal = NEW, *, route: str = ROUTE, dim: str = "prompt", old: Decimal = OLD) -> SpikingRoute:
    return SpikingRoute(route, ("reason",), ((route, dim, old, new),))


def _published(rises: PriceRises, route: SpikingRoute, slug: str = "morph", source: str = "api") -> bool:
    waiting = rises.waits(slug, source, route)
    assert (waiting is None) == (set(route.rises) <= rises.confirmed.keys())
    return waiting is None


def _hourly(directory: Path, prices: list[Decimal | None], *, slug: str = "morph", source: str = "api",
            listed: list[dict[str, Any]] | None = None) -> list[bool]:
    """One refresh an hour, each reading the next price (None: no rise)."""
    published = []
    for hour, price in enumerate(prices):
        rises = _rises(directory, listed=listed, hours=hour)
        published.append(price is not None and _published(rises, _spike(price), slug, source))
        rises.record()
    return published


# --- OpenRouter lists the same price ------------------------------------------

@pytest.mark.parametrize(("pricing", "published"), [
    ({"prompt": "0.000000075"}, True),
    ({"prompt": "0.0000000754"}, True),  # Rounded.
    ({"prompt": "0.000000077"}, False),
    ({"prompt": "0.000000029"}, False),
    ({"prompt": "0.000000075", "discount": 0}, True),
    ({"prompt": "0.000000075", "discount": 0.5}, False),
    ({"prompt": "0"}, False),
    ({"prompt": None}, False),
])
def test_openrouters_listing_of_the_same_route_confirms_at_once(pricing: dict[str, Any], published: bool) -> None:
    # Also for a price read from a page: two readers do not make one mistake.
    assert _published(_rises(listed=_listed(pricing)), _spike(), "azure", "deterministic") is published


def test_only_the_same_provider_model_and_rate_confirm() -> None:
    same = {"prompt": "0.000000075", "completion": "0.00000027", "input_cache_read": "0.000000004"}
    assert not _published(_rises(listed=_listed(same, provider="wafer")), _spike())
    assert not _published(_rises(listed=_listed(same, model="deepseek/deepseek-v4.1-flash")), _spike())
    rises = _rises(listed=_listed(same))
    cached = ROUTE + check_price_spike.CACHED_SUFFIX
    assert _published(rises, _spike(Decimal("4E-9"), route=cached, old=Decimal("1E-9")))
    assert not _published(rises, _spike(NEW, route=cached, old=Decimal("1E-9")))
    assert _published(rises, _spike(Decimal("2.7E-7"), dim="completion"))
    # OpenRouter states one price; which prompt lengths, images or minutes it
    # is for is not said, so it confirms no other kind of price.
    for other in (f"{ROUTE} tier[max=200000]", f"{ROUTE} image_price_per_m"):
        assert not _published(rises, _spike(route=other))


def test_a_reader_that_takes_the_providers_dearer_variant_is_not_confirmed(tmp_path: Path) -> None:
    # Morph sells this model twice on OpenRouter. Our route buys the cheap one.
    listed = _listed({"prompt": "0.000000585"}, {"prompt": "0.000000029"})
    assert _hourly(tmp_path, [Decimal("5.85E-7")] * 6, listed=listed) == [False] * 6


# --- The provider's price API keeps saying so ---------------------------------

def test_a_price_api_that_repeats_the_rise_for_about_three_hours_confirms_it(tmp_path: Path) -> None:
    assert _hourly(tmp_path, [NEW] * 5) == [False, False, False, True, True]


def test_a_rise_that_was_gone_for_an_hour_waits_from_the_start(tmp_path: Path) -> None:
    assert _hourly(tmp_path, [NEW, NEW, None, NEW, NEW, NEW, NEW]) == [False] * 6 + [True]


def test_a_pending_price_that_doubles_again_waits_from_the_start(tmp_path: Path) -> None:
    # A price that only drifts is the same rise, and publishes as it is by then.
    drift = [NEW, NEW * Decimal("1.2"), NEW * Decimal("0.9"), NEW * Decimal("1.1")]
    assert _hourly(tmp_path / "drift", drift) == [False, False, False, True]
    assert _hourly(tmp_path / "again", [NEW, NEW, NEW, NEW * 2, NEW * 2, NEW * 2, NEW * 2]) == [False] * 6 + [True]


def test_three_hours_need_three_readings_and_three_readings_need_the_hours(tmp_path: Path) -> None:
    for hours in (0, 0.1, 0.2, 0.3):  # Four refreshes started by hand.
        rises = _rises(tmp_path, hours=hours)
        assert not _published(rises, _spike())
        rises.record()
    late = tmp_path / "late"
    for hours, published in ((0, False), (5, False), (6, True)):
        rises = _rises(late, hours=hours)
        assert _published(rises, _spike()) is published
        rises.record()


def test_time_alone_confirms_no_page_no_other_reader_and_nothing_openrouter_contradicts(tmp_path: Path) -> None:
    hours = [NEW] * 8
    never = [False] * 8
    assert _hourly(tmp_path / "page", hours, slug="morph", source="deterministic") == never
    assert _hourly(tmp_path / "healed", hours, slug="morph", source="self_healed") == never
    assert _hourly(tmp_path / "unknown", hours, slug="azure") == never
    assert _hourly(tmp_path / "lower", hours, listed=_listed({"prompt": str(OLD)})) == never
    # A higher price there cannot mean that we charge too much.
    assert _hourly(tmp_path / "higher", hours[:4], listed=_listed({"prompt": "0.0000001"}))[-1] is True


def test_every_rise_of_a_route_has_to_be_confirmed_and_other_failures_never_are() -> None:
    completion = (ROUTE, "completion", Decimal("1E-7"), Decimal("3E-7"))
    both = SpikingRoute(ROUTE, ("a", "b"), (*_spike().rises, completion))
    waiting = _rises(listed=_listed({"prompt": str(NEW), "completion": "0.0000001"})).waits("morph", "api", both)
    assert waiting is not None
    assert waiting == ROUTE and waiting.reasons == ("a", "b", "waits: OpenRouter lists completion 1E-7")
    unknown = SpikingRoute(ROUTE, ("both prompt and completion went to 0",))
    assert _rises(listed=_listed({"prompt": str(NEW)})).waits("morph", "api", unknown) is unknown


@pytest.mark.parametrize("text", ["", "{", "[1]", "null", '[{"route": "x"}]', '[{"route": "x", "dim": "prompt", "old": "?",'
                                  ' "first": "1", "since": "2026-12-01T00:00:00+00:00", "readings": 9}]'])
def test_an_unreadable_state_starts_the_wait_again(tmp_path: Path, text: str) -> None:
    (tmp_path / "pending.json").write_text(text)
    assert _hourly(tmp_path, [NEW] * 4) == [False, False, False, True]


def test_every_price_feed_is_a_reader_that_reads_no_page() -> None:
    providers = Path(refresh.__file__).parent / "providers"
    assert PRICE_FEEDS <= set(refresh.PROVIDER_SLUGS)
    for slug in PRICE_FEEDS:
        tree = ast.parse((providers / f"{slug}.py").read_text())
        names = {alias.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) for alias in node.names}
        modules = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
        assert not names & {"fetch_html", "BeautifulSoup", "fetch_with_self_heal"}, slug
        assert not any((module or "").startswith("scripts.pricing.parsers") for module in modules), slug


# --- The gate ------------------------------------------------------------------

def _prices(prompt: str, completion: str = "0.000001") -> dict[str, dict[str, str]]:
    return {ROUTE: {"prompt": prompt, "completion": completion}}


def test_the_gate_accepts_exactly_the_confirmed_rise() -> None:
    before, after = _prices("0.000000029"), _prices("0.000000075")
    confirmed = {(ROUTE, "prompt", OLD, NEW)}
    assert check_price_spike.check(before, after)[0]
    assert check_price_spike.check(before, after, confirmed=confirmed)[0] == []
    for other in ((ROUTE, "completion", OLD, NEW), (ROUTE, "prompt", OLD, NEW * 2), (ROUTE + "x", "prompt", OLD, NEW),
                  (ROUTE, "prompt", NEW, OLD)):
        assert check_price_spike.check(before, after, confirmed={other})[0]


@pytest.mark.parametrize(("old", "new", "completion"), [
    ("0.00000003", "0.000003", "0.000001"),  # ×100: cents read as dollars.
    ("0.000003", "0.00000003", "0.000001"),  # ÷100
    ("0.000003", "0", "0"),
])
def test_no_confirmation_passes_the_gate_for_a_change_that_a_person_must_see(
    old: str, new: str, completion: str,
) -> None:
    before, after = _prices(old), _prices(new, completion)
    confirmed = {(ROUTE, "prompt", Decimal(old), Decimal(new)), (ROUTE, "completion", Decimal("0.000001"), Decimal(0))}
    failures = check_price_spike.failing_route_reasons(before, after)[ROUTE]
    assert not any(isinstance(failure, check_price_spike.Rise) for failure in failures)
    assert check_price_spike.check(before, after, confirmed=confirmed)[0]


@pytest.mark.parametrize(("text", "status"), [
    (None, 1), ("[]", 1), (json.dumps([[ROUTE, "prompt", "2.9E-8", "7.5E-8"]]), 0), ("{", 2), ("[1]", 2),
    ('[["a", "prompt", "x", "1"]]', 2),
])
def test_the_gate_reads_the_confirmed_rises_from_a_file(tmp_path: Path, text: str | None, status: int) -> None:
    for name, prompt in (("before", "0.000000029"), ("after", "0.000000075")):
        (tmp_path / name).write_text(json.dumps({"models": [{
            "id": MODEL, "pricing": {"prompt": prompt, "completion": "0.000001"}, "endpoints": [{
                "tr_provider_slug": "morph", "tag": "morph", "model_id": "morph-dsv41flash-1214",
                "pricing": {"prompt": prompt, "completion": "0.000001"}}]}]}))
    confirmed = tmp_path / "confirmed.json"
    if text is not None:
        confirmed.write_text(text)
    assert check_price_spike.main([str(tmp_path / "before"), str(tmp_path / "after"),
                                   "--confirmed-rises", str(confirmed)]) == status


# --- The refresh, run by run ---------------------------------------------------

@pytest.fixture
def morph(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A refresh of two providers whose published files, state and clock carry on."""
    data = tmp_path / "data"
    manifests, parsers = data / "provider_models", tmp_path / "parsers"
    manifests.mkdir(parents=True)
    parsers.mkdir()
    snapshot = data / "openrouter_snapshot.json"
    models = {MODEL: ("morph", "0.000000029"), "z-ai/glm-5.2": ("morph", "0.000001"),
              "x-ai/grok-next": ("grok", "0.000003")}
    snapshot.write_text(json.dumps({"models": [
        {"id": model, "pricing": (pricing := {"prompt": prompt, "completion": "0.000004"}),
         "endpoints": [{"tr_provider_slug": slug, "model_id": model, "pricing": dict(pricing)}]}
        for model, (slug, prompt) in models.items()]}))
    (manifests / "grok.json").write_text(json.dumps({"provider": "grok", "models": [
        {"id": "x-ai/grok-next", "input_token_price_per_m": 3_000_000, "output_token_price_per_m": 4_000_000}]}))
    monkeypatch.setattr(refresh, "SNAPSHOT_PATH", snapshot)
    monkeypatch.setattr(refresh, "PROVIDER_MANIFEST_DIR", manifests)
    monkeypatch.setattr(refresh, "PARSERS_DIR", parsers)
    monkeypatch.setattr(refresh, "PROVIDER_SLUGS", ("morph", "grok"))
    monkeypatch.setattr(refresh, "_import_provider", lambda _slug: SimpleNamespace())
    monkeypatch.setattr(refresh, "_read_existing_snapshot", lambda: json.loads(snapshot.read_text()))
    monkeypatch.setattr(refresh, "_new_parser_requirements", lambda *_args: {})
    monkeypatch.setattr(refresh, "configure_runtime_required_models", lambda _requirements: None)
    monkeypatch.setenv("TR_PRICE_RISES", str(tmp_path / "rises"))
    run = SimpleNamespace(hour=0, listed={}, before=tmp_path / "before.json")

    def openrouter() -> dict[str, Any]:
        return {"models": [
            {"id": model, "endpoints": [{"tr_provider_slug": slug, "model_id": model,
                                         **({"pricing": run.listed[model]} if model in run.listed else {})}]}
            for model, (slug, _) in models.items()]}

    monkeypatch.setattr(refresh, "build_openrouter_snapshot", openrouter)

    def refreshed(flash: int, glm: int) -> dict[str, str]:
        """One hourly refresh and the workflow's gate after it: the published prompt prices."""
        run.before.write_text(snapshot.read_text())
        monkeypatch.setenv("TR_PRICE_QUARANTINE_AT", (START + timedelta(hours=run.hour)).isoformat())
        run.hour += 1
        monkeypatch.setattr(refresh, "_fetch_all_providers", lambda: ({
            "morph": ProviderPricingResult(slug="morph", source="api", prices={
                MODEL: ModelPrice(flash, 4_000_000), "z-ai/glm-5.2": ModelPrice(glm, 4_000_000)}),
            "grok": ProviderPricingResult(slug="grok", source="api", prices={
                "x-ai/grok-next": ModelPrice(3_000_000, 4_000_000)}),
        }, []))
        assert refresh.main([]) == 0
        gate = [str(run.before), str(snapshot)]
        assert check_price_spike.main([*gate, "--confirmed-rises", str(tmp_path / "rises/confirmed.json")]) == 0
        run.passes_without_confirmation = check_price_spike.main(gate) == 0
        return {row["id"]: row["endpoints"][0]["pricing"]["prompt"] for row in json.loads(snapshot.read_text())["models"]}

    run.refreshed = refreshed
    return run


def test_a_held_provider_publishes_its_whole_list_once_the_rise_has_lasted(
    morph: SimpleNamespace, capsys: pytest.CaptureFixture[str],
) -> None:
    for hour in range(3):
        prices = morph.refreshed(75_000, 1_100_000 + hour)
        assert (prices[MODEL], prices["z-ai/glm-5.2"]) == ("0.000000029", "0.000001")
        out = capsys.readouterr().out
        assert f"waits about three hours: its price API has said so since 2026-12-29T12:40Z ({hour + 1} readings)" in out
        assert "Price rises published" not in out
        assert morph.passes_without_confirmation
    prices = morph.refreshed(76_000, 1_200_000)
    assert (prices[MODEL], prices["z-ai/glm-5.2"]) == ("0.000000076", "0.0000012")
    # Only the confirmation let it through, and the run says so.
    assert not morph.passes_without_confirmation
    out = capsys.readouterr().out
    assert refresh.HELD_FOR_REVIEW_HEADING not in out
    assert ("Price rises published without an approval (scripts/pricing/price_rises.py):\n"
            f"  {MODEL} [morph::{MODEL}] prompt: 2.9E-8 → 7.6E-8; "
            "its price API has said so since 2026-12-29T12:40Z (4 readings)\n") in out
    # It is the published price now, and nothing waits.
    assert morph.refreshed(76_000, 1_200_000)[MODEL] == "0.000000076"
    assert morph.passes_without_confirmation


def test_a_rise_that_openrouter_lists_publishes_in_the_same_refresh(morph: SimpleNamespace) -> None:
    morph.listed[MODEL] = {"prompt": "0.000000075", "completion": "0.000004"}
    assert morph.refreshed(75_000, 1_100_000)[MODEL] == "0.000000075"


def test_one_confirmed_rise_does_not_publish_a_list_with_another(
    morph: SimpleNamespace, capsys: pytest.CaptureFixture[str],
) -> None:
    morph.listed[MODEL] = {"prompt": "0.000000075"}
    prices = morph.refreshed(75_000, 3_000_000)
    assert (prices[MODEL], prices["z-ai/glm-5.2"]) == ("0.000000029", "0.000001")
    out = capsys.readouterr().out
    assert "Price rises published" not in out and refresh.HELD_FOR_REVIEW_HEADING in out
