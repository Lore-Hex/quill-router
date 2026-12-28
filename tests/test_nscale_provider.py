from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path

import httpx
import pytest
from PIL import Image

from scripts.pricing import refresh
from scripts.pricing.base import ModelPrice, read_stale_provider_manifest
from scripts.pricing.manifest import apply_canary_results
from scripts.pricing.providers import nscale
from tests.provider_holds import manifest_rows, row_taken_down_by_refresh
from trusted_router import catalog_ingest, provider_lifecycle, provider_manifest_policy
from trusted_router.catalog import GATEWAY_PREPAID_PROVIDER_SLUGS, PROVIDERS
from trusted_router.image_generation import FIXED_IMAGE_PRICES_MICRODOLLARS
from trusted_router.services.inference_errors import default_provider_secret_ref


def _rows() -> list[dict[str, object]]:
    rows: list[dict[str, object]] = [
        {
            "id": f"ExampleOrg/Chat-{index}",
            "context_length": 131_072,
            "pricing": {"input": 0.1, "output": 0.4},
        }
        for index in range(15)
    ]
    rows.extend(
        [
            {
                "id": nscale.EMBEDDING_UPSTREAM_ID,
                "context_length": 32_768,
                "pricing": {"input": 0.04, "output": 0},
            },
            {
                "id": nscale.IMAGE_UPSTREAM_ID,
                "pricing": {"input": 0, "output": 0.0013},
            },
        ]
    )
    return rows


def _encoded_png(size: tuple[int, int] = nscale.IMAGE_DIMENSIONS) -> str:
    output = BytesIO()
    Image.new("RGB", size, color="white").save(output, format="PNG")
    return base64.b64encode(output.getvalue()).decode("ascii")


def test_nscale_discovers_chat_embedding_and_image_with_exact_units() -> None:
    nscale.UPSTREAM_ID_MAP.clear()
    chat_prices, manifest_prices, rows = nscale._discover(_rows())

    assert len(chat_prices) == 15
    assert chat_prices["exampleorg/chat-0"] == ModelPrice(100_000, 400_000)
    assert manifest_prices[nscale.EMBEDDING_MODEL_ID] == ModelPrice(40_000, 0)
    assert manifest_prices[nscale.IMAGE_MODEL_ID] == ModelPrice(0, 0)
    assert rows[nscale.EMBEDDING_MODEL_ID]["model_type"] == "embedding"
    assert rows[nscale.EMBEDDING_MODEL_ID]["endpoints"] == ["embeddings"]
    assert rows[nscale.IMAGE_MODEL_ID]["model_type"] == "image"
    assert rows[nscale.IMAGE_MODEL_ID]["fixed_output_price_microdollars"] == {"1k": 1_364}
    assert nscale.UPSTREAM_ID_MAP[nscale.IMAGE_MODEL_ID] == nscale.IMAGE_UPSTREAM_ID


def test_nscale_chat_discovery_survives_independent_media_retirement() -> None:
    nscale.UPSTREAM_ID_MAP.clear()
    chat_prices, manifest_prices, rows = nscale._discover(_rows()[:15])

    assert len(chat_prices) == 15
    assert manifest_prices == chat_prices
    assert {row["model_type"] for row in rows.values()} == {"chat"}
    assert nscale.EMBEDDING_MODEL_ID not in rows
    assert nscale.IMAGE_MODEL_ID not in rows


_POST_CUTOVER_FIXTURE = (
    Path(__file__).parent / "fixtures/pricing/nscale_models_post_cutover_2026-11-07.json"
)


def _post_cutover_rows() -> list[dict[str, object]]:
    return nscale._catalog_rows(json.loads(_POST_CUTOVER_FIXTURE.read_text(encoding="utf-8")))


def test_nscale_post_cutover_catalog_publishes_its_four_chat_models() -> None:
    # 2026-11-07 refresh failed "fewer than 15 priced chat models": the
    # November retirements left four chat models, which is honest, not breakage.
    nscale.UPSTREAM_ID_MAP.clear()
    chat_prices, manifest_prices, rows = nscale._discover(_post_cutover_rows())

    assert chat_prices == {
        "z-ai/glm-5.3": ModelPrice(1_400_000, 4_400_000),
        "mistralai/mistral-large-3-675b-instruct-2512-nvfp4": ModelPrice(1_000_000, 2_500_000),
        "qwen/qwen3.8-27b": ModelPrice(200_000, 2_500_000),
        "qwen/qwen3.8-flash-next-fp8": ModelPrice(150_000, 470_000),
    }
    assert manifest_prices[nscale.EMBEDDING_MODEL_ID] == ModelPrice(40_000, 0)
    assert nscale.IMAGE_MODEL_ID not in rows
    assert nscale.UPSTREAM_ID_MAP["z-ai/glm-5.3"] == "zai-org/GLM-5.3"
    # None of the survivors is scheduled for retirement.
    for model_id, row in rows.items():
        assert not provider_lifecycle.provider_model_retired(
            "nscale", model_id, row["upstream_id"],
            at=provider_lifecycle.NSCALE_NOVEMBER_2026_RETIREMENT_AT,
        )


_RETIRED_AT = "2026-11-02T00:00:00Z"
# generated_at froze at 2026-11-07T19:38:02Z; fail-closed routing drops every
# Nscale route 14 days later unless a refresh renews it.
_FROZEN_MANIFEST_EXPIRES_AT = datetime(2026, 11, 21, 19, 38, 2, tzinfo=UTC)


def _manifest_with_retired_rows_still_routable(committed: str) -> str:
    """Undo the delisting tombstones: the manifest as every refresh since 11-07 saw it."""

    raw = json.loads(committed)
    for row in raw["models"]:
        if row.get("retirement_at") == _RETIRED_AT and row.get("routable_reason") == "delisted-upstream":
            row["routable"] = True
            del row["routable_reason"]
    return json.dumps(raw, indent=2, ensure_ascii=False) + "\n"


def _refresh_from_post_cutover_catalog(
    monkeypatch: pytest.MonkeyPatch, manifest: Path,
) -> tuple[list[str], list[tuple[str, str]]]:
    payload = json.loads(_POST_CUTOVER_FIXTURE.read_text(encoding="utf-8"))
    monkeypatch.setenv("NSCALE_API_KEY", "test-only-key")
    monkeypatch.setattr(nscale, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(nscale, "_DISCOVERED_ROWS", {})
    monkeypatch.setattr(nscale, "fetch_json", lambda url, *, extra_headers: payload)
    monkeypatch.setattr(nscale, "_probe", lambda api_key, model_id: True)
    # The refresh's own manifest stage: the provider writer, then the outer
    # mass-prune gate that rolls the file back when it trips.
    return refresh._write_provider_manifests({nscale.SLUG: nscale.fetch()})


def test_nscale_retired_routes_keep_tombstones_and_manifest_renews(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    committed = nscale.MANIFEST_PATH.read_text(encoding="utf-8")
    manifest = tmp_path / "nscale.json"
    manifest.write_text(committed, encoding="utf-8")

    notes, failures = _refresh_from_post_cutover_catalog(monkeypatch, manifest)

    assert failures == []
    assert not any("mass-prune" in note for note in notes)
    assert any(note.startswith("nscale: refreshed provider_models/nscale.json") for note in notes)
    raw = json.loads(manifest.read_text(encoding="utf-8"))
    valid_until = provider_manifest_policy.provider_manifest_valid_until(nscale.SLUG, raw)
    assert valid_until is not None
    assert valid_until > _FROZEN_MANIFEST_EXPIRES_AT
    rows = {row["id"]: row for row in raw["models"]}
    # Everything Nscale still lists keeps routing, unless the refresh itself
    # holds the committed row as unserved: the writer carries that hold forward.
    for model_id in (
        "z-ai/glm-5.3",
        "qwen/qwen3.8-27b",
        "qwen/qwen3.8-flash-next-fp8",
        nscale.EMBEDDING_MODEL_ID,
    ):
        assert rows[model_id].get("routable") is not False or row_taken_down_by_refresh(
            rows[model_id]
        ), model_id
    # Every route the November cutover retired stays a dark tombstone.
    retired = {model_id for model_id, row in rows.items() if row.get("retirement_at") == _RETIRED_AT}
    assert len(retired) == 22
    for model_id in retired:
        assert provider_lifecycle.provider_model_retired(
            nscale.SLUG, model_id, at=provider_lifecycle.NSCALE_NOVEMBER_2026_RETIREMENT_AT,
        )
        assert rows[model_id]["routable"] is False
        assert rows[model_id]["routable_reason"] == "delisted-upstream"
        assert rows[model_id]["missing_since"] == "2026-11-07"


def test_nscale_manifest_with_retired_rows_routable_renews(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    # The manifest as committed on 11-07: the retired rows still routable. They
    # counted as a mass removal, so no refresh renewed it until somebody took
    # them out by hand. provider_lifecycle names them as retired.
    manifest = tmp_path / "nscale.json"
    before = _manifest_with_retired_rows_still_routable(nscale.MANIFEST_PATH.read_text(encoding="utf-8"))
    manifest.write_text(before, encoding="utf-8")

    notes, failures = _refresh_from_post_cutover_catalog(monkeypatch, manifest)

    assert failures == []
    assert any(note.startswith("nscale: refreshed provider_models/nscale.json") for note in notes)
    retired = [
        row for row in json.loads(manifest.read_text(encoding="utf-8"))["models"]
        if row.get("retirement_at") == _RETIRED_AT
    ]
    assert len(retired) == 22
    assert {(row["routable"], row["routable_reason"]) for row in retired} == {(False, "delisted-upstream")}


def test_nscale_models_that_vanish_unannounced_keep_the_old_manifest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    # The same catalog and manifest, but nobody has reviewed a retirement: a
    # catalog that lost most of the models is not believed.
    monkeypatch.setattr("scripts.pricing.base.provider_model_retired", lambda *_: False)
    manifest = tmp_path / "nscale.json"
    before = _manifest_with_retired_rows_still_routable(nscale.MANIFEST_PATH.read_text(encoding="utf-8"))
    manifest.write_text(before, encoding="utf-8")

    notes, failures = _refresh_from_post_cutover_catalog(monkeypatch, manifest)

    assert failures == []
    assert "nscale: kept old manifest (mass-prune guard)" in notes
    assert manifest.read_text(encoding="utf-8") == before


def test_nscale_catalog_below_the_floor_still_fails_closed() -> None:
    rows = _post_cutover_rows()
    chat = [row for row in rows if row["id"] != nscale.EMBEDDING_UPSTREAM_ID]
    embedding = [row for row in rows if row["id"] == nscale.EMBEDDING_UPSTREAM_ID]
    shrunk = chat[: nscale.MIN_PRICED_CHAT_MODELS - 1] + embedding

    with pytest.raises(
        RuntimeError, match=f"fewer than {nscale.MIN_PRICED_CHAT_MODELS} priced chat models",
    ):
        nscale._discover(shrunk)


def test_nscale_reshaped_pricing_fails_closed() -> None:
    rows = _post_cutover_rows()
    for row in rows:
        # A renamed price field must not publish zero or guessed prices.
        row["pricing"] = {"prompt": "0.0000014", "completion": "0.0000044"}

    with pytest.raises(RuntimeError, match="empty pricing dict"):
        nscale._discover(rows)


def test_nscale_invalid_media_prices_are_quarantined_without_hiding_chat() -> None:
    rows = _rows()
    rows[-2]["pricing"] = {"input": 0, "output": 1}
    rows[-1]["pricing"] = {"input": 0, "output": "invalid"}

    chat_prices, manifest_prices, discovered = nscale._discover(rows)

    assert len(chat_prices) == 15
    assert nscale.EMBEDDING_MODEL_ID not in manifest_prices
    assert nscale.IMAGE_MODEL_ID not in manifest_prices
    assert discovered[nscale.EMBEDDING_MODEL_ID]["routable"] is False
    assert discovered[nscale.EMBEDDING_MODEL_ID]["routable_reason"] == "price-unavailable"
    assert discovered[nscale.IMAGE_MODEL_ID]["routable"] is False
    assert discovered[nscale.IMAGE_MODEL_ID]["routable_reason"] == "price-unavailable"


def test_nscale_canary_results_publish_only_verified_routes() -> None:
    _chat_prices, _manifest_prices, rows = nscale._discover(_rows())
    checked = set(rows)
    healthy = {"exampleorg/chat-0", nscale.IMAGE_MODEL_ID}

    apply_canary_results(
        rows,
        checked_model_ids=checked,
        healthy_model_ids=healthy,
    )

    for model_id, row in rows.items():
        if model_id in healthy:
            assert row["routable"] is True
            assert "routable_reason" not in row
        else:
            assert row["routable"] is False
            assert row["routable_reason"] == "provider-canary-failed"


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            {
                "data": [{"embedding": [0.1, 0.2]}],
                "usage": {"prompt_tokens": 1},
            },
            True,
        ),
        (
            {
                "data": [{"embedding": [0.1, 0.2]}],
                "usage": {"prompt_tokens": 0},
            },
            False,
        ),
        (
            {
                "data": [{"embedding": [0.1, 0.2]}],
                "usage": {"prompt_tokens": True},
            },
            False,
        ),
        (
            {
                "data": [{"embedding": [0.1, False]}],
                "usage": {"prompt_tokens": 1},
            },
            False,
        ),
        ({"data": [], "usage": {"prompt_tokens": 1}}, False),
    ],
)
def test_nscale_embedding_canary_validates_metered_response(
    monkeypatch,
    payload: dict[str, object],
    expected: bool,
) -> None:  # noqa: ANN001
    monkeypatch.setattr(
        nscale.httpx,
        "post",
        lambda *_args, **_kwargs: httpx.Response(200, json=payload),
    )

    assert nscale._probe_embedding("key") is expected


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"data": [{"b64_json": _encoded_png()}]}, True),
        ({"data": [{"b64_json": _encoded_png((512, 512))}]}, False),
        (
            {
                "data": [
                    {"b64_json": _encoded_png()},
                    {"b64_json": _encoded_png()},
                ]
            },
            False,
        ),
        ({"data": [{"url": "https://example.invalid/image.png"}]}, False),
        ({"data": [{"b64_json": "not-base64"}]}, False),
        (
            {"data": [{"b64_json": base64.b64encode(b"not an image" * 20).decode("ascii")}]},
            False,
        ),
    ],
)
def test_nscale_image_canary_validates_one_exact_native_image(
    monkeypatch,
    payload: dict[str, object],
    expected: bool,
) -> None:  # noqa: ANN001
    monkeypatch.setattr(
        nscale.httpx,
        "post",
        lambda *_args, **_kwargs: httpx.Response(200, json=payload),
    )

    assert nscale._probe_image("key") is expected


def test_nscale_image_canary_sends_only_the_billed_native_size(monkeypatch) -> None:
    captured: dict[str, object] = {}

    def post(*_args, **kwargs) -> httpx.Response:  # noqa: ANN002, ANN003
        captured.update(kwargs["json"])
        return httpx.Response(200, json={"data": [{"b64_json": _encoded_png()}]})

    monkeypatch.setattr(nscale.httpx, "post", post)

    assert nscale._probe_image("key") is True
    assert captured == {
        "model": nscale.IMAGE_UPSTREAM_ID,
        "prompt": "A single black square on a white background",
        "n": 1,
        "size": "1024x1024",
    }


def test_nscale_unknown_upstream_model_fails_canary_without_request(monkeypatch) -> None:
    nscale.UPSTREAM_ID_MAP.clear()

    def unexpected_request(*_args, **_kwargs) -> None:  # noqa: ANN002, ANN003
        raise AssertionError("missing upstream model must not make a request")

    monkeypatch.setattr(nscale, "probe_openai_chat", unexpected_request)

    assert nscale._probe("key", "vendor/missing") is False


def test_nscale_canaries_fail_closed_on_http_errors(monkeypatch) -> None:
    monkeypatch.setattr(
        nscale.httpx,
        "post",
        lambda *_args, **_kwargs: httpx.Response(402, json={"error": "credit"}),
    )
    assert nscale._probe_embedding("key") is False
    assert nscale._probe_image("key") is False

    def raise_timeout(*_args, **_kwargs) -> None:  # noqa: ANN002, ANN003
        raise httpx.ReadTimeout("timeout")

    monkeypatch.setattr(nscale.httpx, "post", raise_timeout)
    assert nscale._probe_embedding("key") is False
    assert nscale._probe_image("key") is False


def test_nscale_fixed_price_change_disables_route_until_enclave_update(
    tmp_path: Path,
    monkeypatch,
) -> None:
    manifest = tmp_path / "nscale.json"
    manifest.write_text(
        json.dumps(
            {
                "models": [
                    {
                        "id": nscale.IMAGE_MODEL_ID,
                        "fixed_output_price_microdollars": {"1k": 1_364},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(nscale, "MANIFEST_PATH", manifest)
    discovered = {
        nscale.IMAGE_MODEL_ID: {
            "fixed_output_price_microdollars": {"1k": 2_000},
            "routable": True,
        }
    }

    assert nscale._quarantine_fixed_price_changes(discovered) == 1
    row = discovered[nscale.IMAGE_MODEL_ID]
    assert row["fixed_output_price_microdollars"] == {"1k": 1_364}
    assert row["observed_fixed_output_price_microdollars"] == {"1k": 2_000}
    assert row["routable"] is False
    assert row["routable_reason"] == "fixed-price-change-pending-enclave"


def test_nscale_fixed_price_quarantine_fails_closed_on_corrupt_manifest(
    tmp_path: Path,
    monkeypatch,
) -> None:
    manifest = tmp_path / "nscale.json"
    manifest.write_text("not-json", encoding="utf-8")
    monkeypatch.setattr(nscale, "MANIFEST_PATH", manifest)

    with pytest.raises(RuntimeError, match="existing manifest is unreadable"):
        nscale._quarantine_fixed_price_changes({})


def test_nscale_routable_mixed_manifest_builds_image_and_embedding_routes(
    tmp_path: Path,
    monkeypatch,
) -> None:
    # Exercise route building, not the announced November 2026 retirement.
    monkeypatch.setattr(
        provider_lifecycle, "_utc_now",
        lambda: provider_lifecycle.NSCALE_NOVEMBER_2026_RETIREMENT_AT - timedelta(days=1),
    )
    manifest = tmp_path / "nscale.json"
    manifest.write_text('{"provider":"nscale","models":[]}', encoding="utf-8")
    chat_prices, manifest_prices, discovered = nscale._discover(_rows())
    apply_canary_results(
        discovered,
        checked_model_ids=set(discovered),
        healthy_model_ids=set(discovered),
    )
    result = nscale.ProviderPricingResult(
        slug=nscale.SLUG,
        prices=manifest_prices,
        source="api",
        fetched_url=nscale.URL,
        price_index_model_ids=frozenset(chat_prices),
    )
    monkeypatch.setattr(nscale, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(nscale, "_DISCOVERED_ROWS", discovered)
    nscale.write_provider_manifest(result)
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)

    image_models, endpoints = catalog_ingest._supplemental_provider_models_and_endpoints()
    embedding_models = catalog_ingest._embedding_models()

    assert nscale.IMAGE_MODEL_ID in image_models
    assert f"{nscale.IMAGE_MODEL_ID}@nscale/prepaid" in endpoints
    embedding = embedding_models[nscale.EMBEDDING_MODEL_ID]
    assert embedding.supports_embeddings is True
    assert embedding.prepaid_available is True
    assert embedding.byok_available is False


def test_nscale_unpriced_image_never_builds_a_catalog_route(
    tmp_path: Path,
    monkeypatch,
) -> None:
    manifest = tmp_path / "nscale.json"
    manifest.write_text('{"provider":"nscale","models":[]}', encoding="utf-8")
    rows = _rows()
    rows[-1]["pricing"] = {"input": 0, "output": "invalid"}
    chat_prices, manifest_prices, discovered = nscale._discover(rows)
    canary_candidates = {
        model_id for model_id, row in discovered.items() if row.get("routable") is not False
    }
    apply_canary_results(
        discovered,
        checked_model_ids=canary_candidates,
        healthy_model_ids=canary_candidates,
    )
    result = nscale.ProviderPricingResult(
        slug=nscale.SLUG,
        prices=manifest_prices,
        source="api",
        fetched_url=nscale.URL,
        price_index_model_ids=frozenset(chat_prices),
    )
    monkeypatch.setattr(nscale, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(nscale, "_DISCOVERED_ROWS", discovered)
    nscale.write_provider_manifest(result)
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)

    image_models, endpoints = catalog_ingest._supplemental_provider_models_and_endpoints()

    assert nscale.IMAGE_MODEL_ID not in image_models
    assert f"{nscale.IMAGE_MODEL_ID}@nscale/prepaid" not in endpoints


def test_nscale_mixed_result_indexes_chat_only(monkeypatch) -> None:
    chat_prices, manifest_prices, _rows_by_id = nscale._discover(_rows())
    result = nscale.ProviderPricingResult(
        slug=nscale.SLUG,
        prices=manifest_prices,
        source="api",
        price_index_model_ids=frozenset(chat_prices),
    )
    monkeypatch.setattr(refresh, "_upstream_id_map_for", lambda _slug: {})

    index = refresh._index_provider_prices({nscale.SLUG: result})

    assert set(index) == set(chat_prices)
    assert nscale.EMBEDDING_MODEL_ID not in index
    assert nscale.IMAGE_MODEL_ID not in index


def test_stale_mixed_manifest_recovers_only_chat_token_prices(tmp_path: Path) -> None:
    manifest = tmp_path / "nscale.json"
    manifest.write_text(
        json.dumps(
            {
                "models": [
                    {
                        "id": "vendor/chat",
                        "model_type": "chat",
                        "routable": True,
                        "input_token_price_per_m": 100_000,
                        "output_token_price_per_m": 400_000,
                    },
                    {
                        "id": "vendor/embedding",
                        "model_type": "embedding",
                        "routable": True,
                        "input_token_price_per_m": 40_000,
                        "output_token_price_per_m": 0,
                    },
                    {
                        "id": "vendor/image",
                        "model_type": "image",
                        "routable": True,
                        "fixed_output_price_microdollars": {"1k": 1_364},
                        "input_token_price_per_m": 0,
                        "output_token_price_per_m": 0,
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    result, error = read_stale_provider_manifest(
        slug="nscale",
        manifest_path=manifest,
        include_in_price_index=True,
    )

    assert error is None
    assert result is not None
    assert result.prices == {"vendor/chat": ModelPrice(100_000, 400_000)}


def test_nscale_catalog_is_fail_closed_and_privacy_is_not_overclaimed() -> None:
    raw = json.loads(nscale.MANIFEST_PATH.read_text(encoding="utf-8"))
    assert raw["provider"] == nscale.SLUG
    routable = [row for row in raw["models"] if row.get("routable") is not False]
    blocked = [row for row in raw["models"] if row.get("routable") is False]
    # A blocked row says why (a failed canary, a missing price, a delisting).
    assert all(row.get("routable_reason") for row in blocked)
    assert all(
        row["input_token_price_per_m"] > 0
        and row["output_token_price_per_m"] > 0
        for row in routable
        if row["model_type"] == "chat"
    )
    assert all(
        row["input_token_price_per_m"] > 0
        and row["output_token_price_per_m"] == 0
        for row in routable
        if row["model_type"] == "embedding"
    )
    # A routable image row is priced per image, for the same variants as its
    # runtime price in image_generation.FIXED_IMAGE_PRICES_MICRODOLLARS (a model
    # without one raises "missing fixed image pricing"). Whether Nscale's price
    # still equals that audited constant is
    # test_nscale_lists_its_image_at_the_audited_price.
    assert all(
        row["fixed_output_price_microdollars"].keys()
        == FIXED_IMAGE_PRICES_MICRODOLLARS.get(row["id"], {}).keys()
        and all(price > 0 for price in row["fixed_output_price_microdollars"].values())
        for row in routable
        if row["model_type"] == "image"
    )

    provider = PROVIDERS[nscale.SLUG]
    assert provider.supports_prepaid is True
    assert provider.supports_byok is False
    assert provider.supports_embeddings is True
    assert provider.stores_content is True
    assert provider.provider_zero_data_retention is False
    assert provider.provider_confidential_compute is False
    assert provider.provider_e2ee is False
    assert nscale.SLUG in GATEWAY_PREPAID_PROVIDER_SLUGS
    assert nscale.SLUG in refresh.PROVIDER_SLUGS
    assert default_provider_secret_ref(nscale.SLUG) == "env://NSCALE_API_KEY"


@pytest.mark.provider_health
def test_nscale_lists_its_image_at_the_audited_price() -> None:
    # Live provider state: provider-catalog-health.yml reports it hourly, and
    # the price refresh does not wait on it. Billing charges the audited
    # image_generation.FIXED_IMAGE_PRICES_MICRODOLLARS, not this price: when
    # Nscale's moves, a human reviews and updates that constant.
    raw = json.loads(nscale.MANIFEST_PATH.read_text(encoding="utf-8"))
    routable = [row for row in raw["models"] if row.get("routable") is not False]
    assert all(
        row["fixed_output_price_microdollars"] == {"1k": 1_364}
        for row in routable
        if row["model_type"] == "image"
    )


@pytest.mark.provider_health
def test_nscale_still_lists_its_catalog() -> None:
    # Live provider state: provider-catalog-health.yml reports it hourly, and
    # the price refresh does not wait on it.
    # Nscale's November 2026 cutover retired its image model and all but four
    # chat models, and its December 2026 cutover retires its only embedding
    # model; delisted rows may linger as unroutable history.
    raw = json.loads(nscale.MANIFEST_PATH.read_text(encoding="utf-8"))
    listed = [row for row in raw["models"] if row.get("routable_reason") != "delisted-upstream"]
    expected_types = {"chat"}
    if not provider_lifecycle.provider_model_retired(nscale.SLUG, nscale.EMBEDDING_MODEL_ID):
        expected_types.add("embedding")
    assert expected_types <= {row["model_type"] for row in listed}
    assert sum(row["model_type"] == "chat" for row in listed) >= nscale.MIN_PRICED_CHAT_MODELS
    assert any(row.get("routable") is not False for row in raw["models"])


def test_nscale_secret_is_refreshed_hourly() -> None:
    root = Path(__file__).parents[1]
    secrets = (root / "scripts/deploy/secrets.sh").read_text(encoding="utf-8")
    workflow = (root / ".github/workflows/refresh-prices.yml").read_text(encoding="utf-8")
    assert (
        'ensure_secret_from_env_file "NSCALE_API_KEY" "trustedrouter-nscale-api-key"'
    ) in secrets
    assert 'grant_tr_deploy_secret_access "trustedrouter-nscale-api-key"' in secrets
    assert "NSCALE_API_KEY:trustedrouter-nscale-api-key" in workflow


def test_nscale_prepaid_routes_serve_after_the_operator_token_was_replaced() -> None:
    # 2026-11-23 Nscale refused TR's old token on every route ("Invalid or
    # expired token") and #2885 held the provider. The key was replaced on
    # 2026-11-25, so the hold is lifted: Nscale prepaid routes are built again
    # and no reviewed hold blocks them. If Nscale still refuses, route-health
    # probes alert and the hold should be restored.
    from tests import catalog_vehicles
    from trusted_router.catalog_registry import HELD_PREPAID_SETTLEMENT_ENDPOINTS
    from trusted_router.provider_contracts import (
        PREPAID_PROVIDER_HOLD_REASONS,
        provider_route_reviewed_hold,
    )

    assert "nscale" not in PREPAID_PROVIDER_HOLD_REASONS
    assert not provider_route_reviewed_hold("nscale", "z-ai/glm-5.3")
    built = catalog_vehicles.registry_endpoints()
    # The provider-wide hold is gone. The refresh's own unserved-route hold on
    # one of these rows is a different, per-route decision that lifts itself.
    committed = {row["id"]: row for row in manifest_rows(nscale.SLUG)}
    for model_id in ("z-ai/glm-5.3", "qwen/qwen3.8-27b"):
        assert f"{model_id}@nscale/prepaid" in built or row_taken_down_by_refresh(
            committed[model_id]
        ), model_id
    assert not [key for key in HELD_PREPAID_SETTLEMENT_ENDPOINTS if key.endswith("@nscale/prepaid")]
