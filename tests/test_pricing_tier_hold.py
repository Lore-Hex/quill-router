"""A price by prompt length is not replaced by a single price unseen."""
from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.pricing import refresh
from scripts.pricing.base import ModelPrice, ProviderPricingResult
from scripts.pricing.manifest import (
    CANARY_FAILURES_BEFORE_HOLD,
    CANARY_FAILURES_FIELD,
    require_kept_tiers,
    write_discovered_chat_manifest,
)
from scripts.pricing.parsers import anthropic as parser

HAIKU = "anthropic/claude-haiku-5.5"
FIXTURES = Path(__file__).parent / "fixtures" / "pricing"


def _manifest_profile(tiered: bool, price: int) -> dict:
    profile = {
        "input_token_price_per_m": price,
        "output_token_price_per_m": price * 5,
        "cached_input_token_price_per_m": price // 10,
    }
    if tiered:
        profile["price_tiers"] = [
            {"max_prompt_tokens": 100_000, **profile},
            {"max_prompt_tokens": None, "input_token_price_per_m": price * 2,
             "output_token_price_per_m": price * 10, "cached_input_token_price_per_m": price // 5},
        ]
    return profile


def _new_price(tiered: bool) -> ModelPrice:
    from scripts.pricing.base import PriceTier as ParsedTier

    tiers = [ParsedTier(100_000 if tiered else None, 2_000_000, 10_000_000, 200_000)]
    if tiered:
        tiers.append(ParsedTier(None, 4_000_000, 20_000_000, 400_000))
    return ModelPrice(tiers=tiers)


@pytest.mark.parametrize("discovered", [True, False])
def test_shared_writer_missing_price_keeps_existing_behavior(tmp_path: Path, discovered: bool) -> None:
    manifest = tmp_path / "test.json"
    row = {"id": HAIKU, **_manifest_profile(True, 1_000_000)}
    siblings = [{"id": f"example/sibling-{i}", **_manifest_profile(False, 1_000_000)}
                for i in range(3)]
    manifest.write_text(json.dumps({"provider": "anthropic", "models": [row, *siblings]}))
    result = ProviderPricingResult(slug="anthropic", source="deterministic",
                                   prices={sibling["id"]: _new_price(False) for sibling in siblings})
    discovery = {sibling["id"]: {"id": sibling["id"]} for sibling in siblings}
    if discovered:
        discovery[HAIKU] = {"id": HAIKU}
    write_discovered_chat_manifest(result, manifest_path=manifest,
                                   discovered_rows=discovery, source_url="https://example.test")
    actual = json.loads(manifest.read_text())["models"][0]
    if discovered:
        assert actual == {"id": HAIKU, "routable": False, "routable_reason": "price-unavailable"}
    else:
        assert actual == row
    assert result.notes == []
    assert result.price_holds == {}


def test_captured_fixture_old_rows_unchanged_and_new_tiers_exact() -> None:
    expected = json.loads((FIXTURES / "anthropic.expected.json").read_text())
    actual = parser.parse((FIXTURES / "anthropic.html").read_text())
    assert len(expected) == 14
    assert len(expected[HAIKU]["tiers"]) == 2
    # Other 13 rows are frozen pre-change output, not checked-in manifest prices.
    assert {k: v for k, v in actual.items() if k != HAIKU} == {
        k: v for k, v in expected.items() if k != HAIKU
    }
    assert actual == expected


def test_self_heal_fixture_validation_rejects_flat_tier_stub() -> None:
    from scripts.pricing.base import _assert_fixture_compatibility

    expected = json.loads((FIXTURES / "anthropic.expected.json").read_text())
    # Run the actual sandbox and compatibility check, not a stand-in validator.
    _assert_fixture_compatibility(
        slug="anthropic", current_parse_fn=parser.parse,
        candidate_source=f"def parse(html):\n    return {expected!r}\n",
    )
    expected[HAIKU] = {key: value for key, value in expected[HAIKU]["tiers"][0].items()
                       if key != "max_prompt_tokens"}
    with pytest.raises(RuntimeError, match=r"self-heal fixture regression:.*changed=.*haiku-5.5"):
        _assert_fixture_compatibility(
            slug="anthropic", current_parse_fn=parser.parse,
            candidate_source=f"def parse(html):\n    return {expected!r}\n",
        )


SIBLINGS = [{"id": f"example/sibling-{i}", **_manifest_profile(False, 2_000_000)} for i in range(3)]


def _refresh_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, row: dict, price: ModelPrice, **writer: object,
) -> tuple[dict, dict | None, ProviderPricingResult]:
    """Run the whole refresh for one provider whose manifest holds `row` and
    whose fresh data has `price`: the published row, the price published in the
    snapshot, and the provider's result."""
    manifests = tmp_path / "provider_models"
    manifests.mkdir(exist_ok=True)
    manifest = manifests / "anthropic.json"
    rows = [row, *SIBLINGS]
    manifest.write_text(json.dumps({"provider": "anthropic", "models": rows}))
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps({"models": []}))
    parsers = tmp_path / "parsers"
    parsers.mkdir(exist_ok=True)
    prices = {HAIKU: price, **{sibling["id"]: _new_price(False) for sibling in SIBLINGS}}
    result = ProviderPricingResult(slug="anthropic", source="deterministic", prices=prices,
                                   notes=["prior note"] * 4)
    by_hand = writer.pop("by_hand", False)
    discovered = {r["id"]: {"id": r["id"], **(writer.pop("discovered", {}) if r is row else {})} for r in rows}

    def write(res: ProviderPricingResult) -> list[str]:
        return write_discovered_chat_manifest(res, manifest_path=manifest, discovered_rows=discovered,
                                              source_url="https://example.test", **writer)

    module = SimpleNamespace(MANIFEST_PATH=manifest, write_provider_manifest=write, TIERS_KEPT_BY_HAND=by_hand)
    monkeypatch.setattr(refresh, "SNAPSHOT_PATH", snapshot)
    monkeypatch.setattr(refresh, "PROVIDER_MANIFEST_DIR", manifests)
    monkeypatch.setattr(refresh, "PARSERS_DIR", parsers)
    monkeypatch.setattr(refresh, "parser_path", lambda slug: parsers / f"{slug}.py")
    monkeypatch.setattr(refresh, "PROVIDER_SLUGS", ("anthropic",))
    monkeypatch.setattr(refresh, "_import_provider", lambda slug: module)
    monkeypatch.setattr(refresh, "_fetch_all_providers", lambda: ({"anthropic": result}, []))
    monkeypatch.setattr(refresh, "build_openrouter_snapshot", lambda: {"models": [
        {"id": HAIKU, "name": "Haiku", "context_length": 200_000, "pricing": {}, "endpoints": []}]})
    monkeypatch.setattr(refresh, "_new_parser_requirements", lambda *_args: {})
    monkeypatch.setattr(refresh, "configure_runtime_required_models", lambda *_args: None)
    monkeypatch.setattr(refresh, "quarantined_providers", lambda: {})
    assert refresh.main([]) == 0
    sold = [endpoint["pricing"] for model in json.loads(snapshot.read_text())["models"]
            if model["id"] == HAIKU for endpoint in model["endpoints"]]
    assert len(sold) <= 1
    return json.loads(manifest.read_text())["models"][0], sold[0] if sold else None, result


def _in_snapshot(profile: dict) -> dict:
    """A manifest row's price as the snapshot states it."""
    def dollars(micro: int) -> Decimal:
        return Decimal(micro) / 10**12

    tiers = profile.get("price_tiers") or []
    return {
        "prompt": dollars(profile["input_token_price_per_m"]),
        "completion": dollars(profile["output_token_price_per_m"]),
        "input_cache_read": dollars(profile["cached_input_token_price_per_m"]),
        "tiers": [(tier["max_prompt_tokens"], dollars(tier["input_token_price_per_m"]),
                   dollars(tier["output_token_price_per_m"]),
                   dollars(tier["cached_input_token_price_per_m"])) for tier in tiers],
    }


def _published(pricing: dict) -> dict:
    return {
        **{name: Decimal(pricing[name]) for name in ("prompt", "completion", "input_cache_read")},
        "tiers": [(prompt["max_prompt_tokens"], Decimal(prompt["prompt"]), Decimal(completion["completion"]),
                   Decimal(prompt["input_cache_read"]))
                  for prompt, completion in zip(pricing.get("prompt_tiers", []),
                                                pricing.get("completion_tiers", []), strict=True)],
    }


NOTE = (f"kept tiered prices for {HAIKU}: the new data has 1 instead of 2; "
        "if that is right, remove price_tiers from the manifest by hand")


@pytest.mark.parametrize(("old_tiered", "new_tiered"), [(True, False), (True, True), (False, True), (False, False)])
def test_both_published_files_keep_a_price_by_prompt_length_that_the_new_data_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    old_tiered: bool, new_tiered: bool,
) -> None:
    old = {"id": HAIKU, "display_name": "Saved model", **_manifest_profile(old_tiered, 2_100_000)}
    row, sold, result = _refresh_once(tmp_path, monkeypatch, old, _new_price(new_tiered))
    held = old_tiered and not new_tiered
    expected = old if held else {**{k: old[k] for k in ("id", "display_name")},
                                 **_manifest_profile(new_tiered, 2_000_000)}
    assert row == expected
    assert sold is not None
    assert _published(sold) == _in_snapshot(expected)
    assert result.price_holds == ({HAIKU: NOTE} if held else {})
    # The alert workflow copies this section, from the heading to the next blank
    # line, even when the ordinary notes are truncated.
    output = capsys.readouterr().out
    if held:
        assert NOTE in output.split(refresh.HELD_FOR_REVIEW_HEADING + "\n", 1)[1].split("\n\n", 1)[0]
    else:
        assert "kept tiered prices" not in output


def test_the_hold_repeats_on_every_refresh_until_released_by_hand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = {"id": HAIKU, "display_name": "Saved model", **_manifest_profile(True, 1_500_000)}
    for _ in range(3):
        row, _, result = _refresh_once(tmp_path, monkeypatch, old, _new_price(False))
        assert row == old
        assert list(result.price_holds) == [HAIKU]
    # Release: a person removes the tiers; the next refresh publishes the single price.
    released = {k: v for k, v in old.items() if k != "price_tiers"}
    row, _, result = _refresh_once(tmp_path, monkeypatch, released, _new_price(False))
    assert row["input_token_price_per_m"] == 2_000_000
    assert result.price_holds == {}


def test_a_route_returning_from_delisting_takes_the_new_price(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A delisted row can be months old. Its tiers are not evidence about
    # today's prices, so the fresh single price is published.
    old = {"id": HAIKU, "display_name": "Saved model", **_manifest_profile(True, 1_500_000),
           "routable": False, "routable_reason": "delisted-upstream"}
    row, _, result = _refresh_once(tmp_path, monkeypatch, old, _new_price(False))
    assert "price_tiers" not in row
    assert row["input_token_price_per_m"] == 2_000_000
    assert result.price_holds == {}


def test_two_tiers_left_of_three_are_no_new_price(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The last tier is missing, so the one before it reads as if it had no end.
    old = {"id": HAIKU, "display_name": "Saved model", **_manifest_profile(True, 2_000_000)}
    longest = {"max_prompt_tokens": None, "input_token_price_per_m": 5_000_000,
               "output_token_price_per_m": 25_000_000, "cached_input_token_price_per_m": 500_000}
    old["price_tiers"] = [old["price_tiers"][0], {**old["price_tiers"][1], "max_prompt_tokens": 200_000}, longest]
    row, sold, result = _refresh_once(tmp_path, monkeypatch, old, _new_price(True))
    assert row == old
    assert sold is not None
    assert _published(sold) == _in_snapshot(old)
    assert result.price_holds == {HAIKU: NOTE.replace("1 instead of 2", "2 instead of 3")}
    # A writer that takes the tiers from elsewhere fails its provider.
    with pytest.raises(ValueError, match="dropped the long-prompt price"):
        require_kept_tiers([old], [{**old, "price_tiers": old["price_tiers"][:2]}])


def test_a_returning_route_keeps_the_tiers_that_only_the_manifest_has(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = {"id": HAIKU, "display_name": "Saved model", **_manifest_profile(True, 2_000_000),
           "routable": False, "routable_reason": "delisted-upstream"}
    row, _, result = _refresh_once(tmp_path, monkeypatch, old, _new_price(False), by_hand=True)
    assert row["price_tiers"] == old["price_tiers"]
    assert result.price_holds == {}
    flat = [{"id": HAIKU, **_manifest_profile(False, 2_000_000)}]
    require_kept_tiers([old], flat)
    with pytest.raises(ValueError, match="dropped the long-prompt price"):
        require_kept_tiers([old], flat, by_hand=True)


@pytest.mark.parametrize("reason", ["provider-canary-failed", "operator-safety-hold"])
def test_the_hold_does_not_override_discovery_or_operator_safety_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str,
) -> None:
    profile = _manifest_profile(True, 1_500_000)
    held: dict = ({"discovered": {"routable": False, "routable_reason": reason}}
                  if reason == "provider-canary-failed" else {"operator_hold_reasons": {HAIKU: reason}})
    # This refresh is the third in a row that failed, which ends the sale.
    old = {"id": HAIKU, **profile, CANARY_FAILURES_FIELD: CANARY_FAILURES_BEFORE_HOLD - 1}
    row, _, _ = _refresh_once(tmp_path, monkeypatch, old, _new_price(False), **held)
    assert row == {"id": HAIKU, **profile, "routable": False, "routable_reason": reason}


@pytest.mark.parametrize(("price", "news"), [(2_000_000, False), (1_500_000, True)])
def test_a_first_tier_kept_as_a_constant_is_news_only_when_it_disagrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, price: int, news: bool,
) -> None:
    old = {"id": HAIKU, **_manifest_profile(True, price)}
    row, sold, result = _refresh_once(tmp_path, monkeypatch, old, _new_price(False), by_hand=True)
    assert row == old
    assert sold is not None
    assert _published(sold) == _in_snapshot(old)
    assert result.price_holds == ({HAIKU: NOTE} if news else {})


def test_alibaba_is_the_only_provider_that_keeps_tiers_by_hand() -> None:
    slugs = [slug for slug in refresh.PROVIDER_SLUGS
             if getattr(refresh._import_provider(slug), "TIERS_KEPT_BY_HAND", False)]
    assert slugs == ["alibaba"]


@pytest.mark.parametrize(("after", "refused"), [
    (_manifest_profile(False, 1_500_000), True),
    (_manifest_profile(True, 1_500_000), False),
    ({"routable": False, "routable_reason": "price-unavailable"}, False),
])
def test_a_writer_that_drops_the_tiers_itself_fails_its_provider(after: dict, refused: bool) -> None:
    before = [{"id": HAIKU, **_manifest_profile(True, 1_500_000)}]
    if refused:
        with pytest.raises(ValueError, match="dropped the long-prompt price of anthropic/claude-haiku-5.5"):
            require_kept_tiers(before, [{"id": HAIKU, **after}])
    else:
        require_kept_tiers(before, [{"id": HAIKU, **after}])
    require_kept_tiers([{**before[0], "routable_reason": "delisted-upstream"}], [{"id": HAIKU, **after}])
