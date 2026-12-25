"""Contracts for provider jurisdiction and model-origin metadata.

Two separate facts live in catalog_data.py and must stay separately true:
Provider.provider_headquarters_country (where the operator of the routed API
endpoint is legally based) and MODEL_ORIGINS (where the weights were built).
These tests pin the coverage and the shape of both, and they pin that a missing
country is a documented decision rather than an oversight.
"""

from __future__ import annotations

import json
import re
import warnings
from collections import Counter

import pytest
from fastapi.testclient import TestClient

from tests.fixture_routes import drop_routes, serve_on_fixture_route
from tests.provider_holds import (
    manifest_rows,
    vendor_prefixes_on_reviewed_hold,
    why_dark,
)
from trusted_router import routing
from trusted_router.catalog import MODELS, PROVIDERS, model_to_openrouter_shape
from trusted_router.catalog_data import (
    EU_FOCUSED_PROVIDER_ORDER,
    MODEL_ORIGIN_REQUIRED_MODEL_COUNT,
    MODEL_ORIGINS,
    PROVIDER_JURISDICTION_CN,
    PROVIDER_JURISDICTION_UNVERIFIED,
    PROVIDER_JURISDICTION_US,
    US_PROVIDER_ONLY_MODEL_IDS,
    model_origin_for_model_id,
)
from trusted_router.catalog_ingest import _PROVIDER_MODELS_DIR, _is_provider_deprecated_model
from trusted_router.provider_contracts import EXPLICIT_GATEWAY_REGIONS_BY_PROVIDER_MODEL

_ISO_ALPHA2 = re.compile(r"^[A-Z]{2}$")


def _vendor_prefix_counts(*, include_registered: bool = False) -> Counter[str]:
    ids = set(MODELS)
    if include_registered:
        # The first refresh can publish multiple registered models at once.
        # Count distinct IDs, not provider routes or just today's priced subset.
        ids.update(model for _, model in EXPLICIT_GATEWAY_REGIONS_BY_PROVIDER_MODEL)
    return Counter(model_id.split("/")[0] for model_id in ids if "/" in model_id)


def _manifest_vendor_prefixes() -> set[str]:
    """Vendor prefixes of every committed manifest row, routable or not: the
    hourly refresh marks a delisted row dark and keeps it."""
    return {
        row["id"].split("/")[0]
        for path in _PROVIDER_MODELS_DIR.glob("*.json")
        for row in json.loads(path.read_text(encoding="utf-8")).get("models", [])
        if isinstance(row, dict) and "/" in str(row.get("id"))
    }


def test_every_provider_has_a_country_or_a_documented_reason_it_has_none() -> None:
    undocumented = sorted(
        slug
        for slug, provider in PROVIDERS.items()
        if provider.provider_headquarters_country is None
        and slug not in PROVIDER_JURISDICTION_UNVERIFIED
    )

    assert undocumented == [], (
        "these providers have no headquarters country and no entry in "
        f"PROVIDER_JURISDICTION_UNVERIFIED saying what was checked: {undocumented}"
    )


def test_unverified_jurisdiction_entries_are_real_providers_without_a_country() -> None:
    for slug, reason in PROVIDER_JURISDICTION_UNVERIFIED.items():
        assert slug in PROVIDERS, f"{slug} is not a provider slug"
        assert PROVIDERS[slug].provider_headquarters_country is None, (
            f"{slug} has a headquarters country, so it must not also be listed as unverified"
        )
        # A reason has to say what was read, not merely that nothing was found.
        assert len(reason) >= 80, f"{slug} needs a fuller record of what was checked"
        assert "heck" in reason or "read" in reason, (
            f"{slug} must record what was checked, e.g. the pages read"
        )


def test_provider_countries_are_iso_alpha2_codes() -> None:
    for slug, provider in PROVIDERS.items():
        country = provider.provider_headquarters_country
        if country is None:
            continue
        assert _ISO_ALPHA2.match(country), f"{slug} has a non-ISO-alpha-2 country: {country!r}"


def test_named_provider_jurisdictions_match_their_researched_values() -> None:
    # Spot-check the entities this change researched. Moving one of these needs
    # a new source, so the change has to touch this list to land -- which is
    # what happened to kimi, minimax and alibaba below.
    #
    # Three of these were recorded as CN from the LAB's home and corrected on
    # 2026-08-17 to the entity that operates the routed endpoint, which is what
    # this field means. All three were missed the first time because the
    # governing policy renders only under JavaScript and a plain fetch returns
    # an empty shell:
    #   kimi    -- the policy for api.moonshot.ai opens "provided and
    #              controlled by MOONSHOT AI PTE. LTD. ... in Singapore"
    #   minimax -- the Open Platform terms for api.minimax.io name Nanonoble
    #              Pte. Ltd., Singapore, under Singapore law
    #   alibaba -- the membership agreement names only non-China contracting
    #              entities and the workspace is eu-central-1; which entity
    #              bills us is not public, so it is unverified, not CN
    # The labs behind all three remain Chinese and are recorded that way in the
    # model-origin map. Conflating the two is the error these pages exist to
    # correct, so getting it wrong in the data would have been self-refuting.
    expected = {
        "deepseek": PROVIDER_JURISDICTION_CN,
        "mistral": "FR",
        "kimi": "SG",
        "zai": "SG",
        "siliconflow": "SG",
        "friendli": PROVIDER_JURISDICTION_US,
        "zero-g": PROVIDER_JURISDICTION_US,
        "deepinfra": PROVIDER_JURISDICTION_US,
        "nebius": "NL",
        "minimax": "SG",
        "xiaomi": PROVIDER_JURISDICTION_CN,
        "alibaba": PROVIDER_JURISDICTION_CN,
        "ltx": "IL",
        "cohere": "CA",
        # Recorded from TrustedRouter's own account relationship with each
        # provider rather than a published page: kling's policy pages answer
        # HTTP 446, and Alibaba's membership agreement picks the contracting
        # entity by billing address. The comments in catalog_data say so, so
        # the basis is never mistaken for a citation.
        "kling": PROVIDER_JURISDICTION_CN,
        # Novita was recorded the same way as US until its 2026-11-21 incident
        # notice showed requests leaving Novita-hosted infrastructure; with no
        # trustworthy country it is unverified, so US-only routing excludes it.
        "novita": None,
    }

    actual = {slug: PROVIDERS[slug].provider_headquarters_country for slug in sorted(expected)}

    assert actual == expected


def test_providers_with_unverified_jurisdiction_cannot_satisfy_a_us_only_request() -> None:
    # None is the conservative state: US-only routing compares against the
    # US code, so an unverified provider is excluded rather than assumed.
    for slug in PROVIDER_JURISDICTION_UNVERIFIED:
        assert PROVIDERS[slug].provider_headquarters_country != PROVIDER_JURISDICTION_US


def test_model_origins_cover_every_vendor_prefix_with_enough_models() -> None:
    counts = _vendor_prefix_counts(include_registered=True)
    missing = sorted(
        prefix
        for prefix, count in counts.items()
        if count >= MODEL_ORIGIN_REQUIRED_MODEL_COUNT and prefix not in MODEL_ORIGINS
    )

    assert missing == [], (
        "these vendor prefixes carry "
        f"{MODEL_ORIGIN_REQUIRED_MODEL_COUNT}+ catalog models and need a MODEL_ORIGINS "
        f"row: {missing}"
    )


def test_model_origin_rows_are_sourced_or_explain_their_absent_country() -> None:
    assert MODEL_ORIGINS

    for prefix, origin in MODEL_ORIGINS.items():
        assert origin.lab_name, f"{prefix} needs a lab name"
        if origin.country is None:
            assert origin.note, f"{prefix} records no country and must explain why"
            continue
        assert _ISO_ALPHA2.match(origin.country), (
            f"{prefix} has a non-ISO-alpha-2 country: {origin.country!r}"
        )
        assert origin.source_url and origin.source_url.startswith("https://"), (
            f"{prefix} claims country {origin.country} and needs an https source"
        )


def test_model_origins_only_describe_prefixes_the_catalog_uses() -> None:
    # A vendor whose models a provider delisted is still one the catalog lists.
    used = set(_vendor_prefix_counts()) | _manifest_vendor_prefixes()
    unused = sorted(prefix for prefix in MODEL_ORIGINS if prefix not in used)

    assert unused == [], (
        f"MODEL_ORIGINS rows for prefixes no catalog model or manifest row uses: {unused}"
    )


@pytest.mark.provider_health
def test_model_origins_describe_vendors_the_catalog_serves_today() -> None:
    # A vendor dark only because a reviewed hold keeps its routes dark is held,
    # not gone: keep its origin row for when the hold is cleared.
    served = set(_vendor_prefix_counts()) | vendor_prefixes_on_reviewed_hold()
    # The origin also describes the tombstones of a family that no provider
    # serves any more: the refresh took each row down and says why, or our own
    # list says that its provider retired it. A missing manifest still fails,
    # and so does one listed row with no route and no such reason.
    rows = [(path.stem, row) for path in _PROVIDER_MODELS_DIR.glob("*.json") for row in manifest_rows(path.stem)]
    for prefix in sorted(MODEL_ORIGINS.keys() - served):
        family = [(provider, row) for provider, row in rows if row["id"].startswith(prefix + "/")]
        assert family, f"{prefix} has an origin, and no model anywhere"
        unexplained = [
            f"{row['id']}@{provider}" for provider, row in family
            if not (why_dark(row) or _is_provider_deprecated_model(provider, row["id"], row.get("upstream_id")))
        ]
        assert unexplained == [], f"{prefix} has no route, and nothing on record says why"
        warnings.warn(f"{prefix} has no route left: every model was delisted, held or retired", stacklevel=1)


@pytest.mark.parametrize(("model_id", "country", "source"), [
    ("allenai/llama-3.1-tulu-3-8b-sft", "US", "https://allenai.org/about"),
    ("arcee-ai/llama-3.1-supernova-lite", "US", "https://www.arcee.ai/about"),
    ("tokyotech-llm/llama-3.1-swallow-8b-instruct-v0.1", "JP", "https://swallow-llm.github.io/index.en.html"),
])
def test_featherless_families_use_the_developer_origin(
    model_id: str, country: str, source: str,
) -> None:
    origin = model_origin_for_model_id(model_id)
    assert origin is not None
    assert (origin.country, origin.source_url) == (country, source)


def test_model_origin_lookup_reads_the_vendor_prefix() -> None:
    assert model_origin_for_model_id("fireworks/qwen3-reranker-8b") is MODEL_ORIGINS["qwen"]
    assert model_origin_for_model_id("fireworks/rune") is MODEL_ORIGINS["fireworks"]
    assert model_origin_for_model_id("cloudflare/clef-omni") is MODEL_ORIGINS["cloudflare"]
    assert model_origin_for_model_id("z-ai/glm-5.2") is MODEL_ORIGINS["z-ai"]
    assert model_origin_for_model_id("Qwen/Qwen3-32B") is MODEL_ORIGINS["Qwen"]
    # Model ids without a vendor prefix, and prefixes with no row, stay None
    # instead of borrowing a neighbour's origin.
    assert model_origin_for_model_id("gpt-4o-mini") is None
    assert model_origin_for_model_id("no-such-vendor/some-model") is None


@pytest.mark.parametrize("native", ["beam", "beam-1.0", "beam-1.0-501b-a23b"])
def test_reflection_beam_aliases_record_the_developer_not_the_host(native) -> None:
    origin = model_origin_for_model_id(f"reflection/{native}")
    assert origin is not None
    assert origin.country == PROVIDER_JURISDICTION_US
    assert origin.lab_name == "Reflection AI"
    assert origin.source_url == "https://reflection.ai/legal/privacy-policy"
    assert "https://reflection.ai/blog/introducing-beam" in origin.note
    assert "not inference residency" in origin.note
    assert model_origin_for_model_id(f"reflection-unknown/{native}") is None


@pytest.mark.parametrize("native", [
    "baseten-elephant-9b-latest", "baseten-mammoth-27b-latest", "baseten-joey-2b-latest",
])
def test_baseten_decision_namespace_does_not_infer_weights_origin(native) -> None:
    origin = model_origin_for_model_id(f"decision-models/{native}")
    assert origin is not None
    assert origin.country is None
    assert origin.lab_name == "Baseten / Base Labs decision-model namespace"
    assert origin.source_url == (
        "https://www.baseten.co/blog/decisions-for-a-penny-introducing-joey-1/"
    )
    assert "Qwen3.5" in origin.note
    assert origin is not MODEL_ORIGINS["decisionmodelsio"]


def test_meta_models_publisher_has_the_same_origin_as_meta() -> None:
    origin = model_origin_for_model_id("meta-models/muse-spark-open")
    assert origin is not None
    assert (origin.country, origin.lab_name) == (
        MODEL_ORIGINS["meta"].country, MODEL_ORIGINS["meta"].lab_name,
    )


@pytest.mark.parametrize("native", ["dolly1-security", "dolly2-security", "abyss1"])
def test_zro_namespace_does_not_infer_weights_origin_from_serving_region(native) -> None:
    origin = model_origin_for_model_id(f"zro/{native}")
    assert origin is not None
    assert origin.country is None
    assert origin.lab_name == "Zro / MoonMath (API model namespace)"
    assert origin.source_url == "https://zro.moonmath.ai/docs/models"
    assert "GLM" in origin.note and "DeepSeek" in origin.note
    assert "not model-creator country" in origin.note
    assert model_origin_for_model_id(f"zro-unknown/{native}") is None


def test_hermes_prefixes_share_the_same_creator() -> None:
    origin = model_origin_for_model_id("nousresearch/hermes-3-llama-3.1-8b")
    assert origin is not None
    assert origin is model_origin_for_model_id("NousResearch/Hermes-4-405B")
    assert origin.lab_name == "Nous Research"
    assert origin.country == PROVIDER_JURISDICTION_US


def test_chinese_origin_weights_can_be_served_by_a_non_chinese_operator() -> None:
    # The two tables answer different questions, and this is the case that
    # proves it: GLM weights are Chinese, the routed Z.ai API operator is not.
    glm_origin = MODEL_ORIGINS["z-ai"]

    assert glm_origin.country == PROVIDER_JURISDICTION_CN
    assert PROVIDERS["zai"].provider_headquarters_country == "SG"


def test_trustedrouter_families_are_recorded_as_us_built() -> None:
    origin = MODEL_ORIGINS["trustedrouter"]

    assert origin.country == PROVIDER_JURISDICTION_US
    assert all(model_id.startswith("trustedrouter/") for model_id in US_PROVIDER_ONLY_MODEL_IDS)
    # US_PROVIDER_ONLY_MODEL_IDS is the existing request-time control and stays
    # the single source of that rule; MODEL_ORIGINS only records who built them.
    for model_id in US_PROVIDER_ONLY_MODEL_IDS:
        assert model_origin_for_model_id(model_id) is origin


def test_eu_focused_route_has_no_provider_with_an_unverified_jurisdiction_left_unlabelled() -> None:
    # The trustedrouter/eu provider order is jurisdiction-adjacent copy, so each
    # provider in it must be either labelled or explicitly documented as not.
    for slug in EU_FOCUSED_PROVIDER_ORDER:
        provider = PROVIDERS[slug]
        assert (
            provider.provider_headquarters_country is not None
            or slug in PROVIDER_JURISDICTION_UNVERIFIED
        )


@pytest.mark.parametrize("model_id", ["trustedrouter/liberty-4.0", "trustedrouter/liberty-4.1"])
def test_liberty_4_is_pinned_to_us_providers(model_id: str) -> None:
    # Liberty 4.x is advertised as served only by US-headquartered providers;
    # the pin is this request-time rule, mirrored by the gateway preset.
    shape = model_to_openrouter_shape(MODELS[model_id])
    assert cast_dict(shape["trustedrouter"])["required_provider_jurisdiction"] == PROVIDER_JURISDICTION_US


def cast_dict(value: object) -> dict[str, object]:
    assert isinstance(value, dict)
    return value


def test_novita_is_excluded_from_us_only_routing(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    # 2026-11-21: Novita disclosed that its MiniMax routes had forwarded requests
    # to MiniMax's own API (2026-05-28 to 2026-11-11). Its processing location is
    # therefore not trusted as US, so no US-only route may select it.
    novita = PROVIDERS["novita"]
    assert novita.provider_headquarters_country != PROVIDER_JURISDICTION_US
    assert "2026-11-21" in PROVIDER_JURISDICTION_UNVERIFIED["novita"]
    assert not routing._provider_matches_jurisdiction(novita, PROVIDER_JURISDICTION_US)

    # US-only combos and Liberty never count a Novita route as US.
    for model_id in US_PROVIDER_ONLY_MODEL_IDS:
        shape = model_to_openrouter_shape(MODELS[model_id])
        assert cast_dict(shape["trustedrouter"])["required_provider_jurisdiction"] == (
            PROVIDER_JURISDICTION_US
        )

    # The public jurisdiction filter drops Novita and keeps a US host.
    drop_routes(monkeypatch, "z-ai/glm-5.2")
    for host in ("deepinfra", "novita"):
        serve_on_fixture_route(monkeypatch, "z-ai/glm-5.2", host, author="zai")
    everything = client.get("/v1/models/z-ai/glm-5.2/endpoints")
    assert {row["provider"] for row in everything.json()["data"]} == {"deepinfra", "novita"}
    novita_row = next(r for r in everything.json()["data"] if r["provider"] == "novita")
    assert novita_row["trustedrouter"]["provider_us_based"] is False
    us_only = client.get(
        "/v1/models/z-ai/glm-5.2/endpoints", params={"provider[jurisdiction]": "us"}
    )
    assert {row["provider"] for row in us_only.json()["data"]} == {"deepinfra"}
