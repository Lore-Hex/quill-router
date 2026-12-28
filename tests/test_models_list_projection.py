"""GET /v1/models leaves per-route detail and empty orchestration metadata out of the default list.

On 2026-10-10 the list was 4,249,828 bytes for 656 models and OpenClaw, which
caps a decoded provider catalog at 4 MiB, showed TrustedRouter as unavailable.
trustedrouter.endpoints was 2.87 MB of it. The list now omits that array and
the model-level provider_policy prose. Ordinary models also omit the four
orchestration placeholders when all are null. ?include=endpoints returns the complete
rows, and GET /v1/models/{author}/{slug}/endpoints serves one model's routes
without a key.
"""

from __future__ import annotations

import gzip
import hashlib
import json
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from trusted_router.catalog_aliases import MODEL_LISTING_ALIASES
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.routes import catalog as catalog_routes

# OpenClaw rejects a provider catalog whose decoded body exceeds 4 MiB.
OPENCLAW_DECODED_CATALOG_CAP = 4 * 1024 * 1024
# Keep 1 MiB of decoded headroom for larger live inventories. The per-row
# guard still catches repeated metadata bloat independently of model count.
DEFAULT_LIST_BUDGET_BYTES = OPENCLAW_DECODED_CATALOG_CAP - 1024 * 1024
DEFAULT_LIST_BUDGET_BYTES_PER_ROW = 2_560
# Some clients cap a provider's decoded model list at 2 MiB. At 1,100 bytes
# per row, that leaves room for about 1,900 models.
COMPACT_LIST_BUDGET_BYTES = 2 * 1024 * 1024
COMPACT_LIST_BUDGET_BYTES_PER_ROW = 1_100
COMPACT_TRUSTEDROUTER_KEYS = (
    "provider",
    "route_kind",
    "open_weights",
    "standard",
    "privacy_tier",
    "available_privacy_tier",
    "zero_data_retention_available",
    "us_provider_available",
    "prepaid_available",
    "byok_available",
)
OMITTED = {"endpoints", "provider_policy"}
ORCHESTRATION = {
    "auto_candidates", "orchestration_primitive", "orchestration_role", "canonical_model_id",
}
IDENTITY = {"accept-encoding": "identity"}


def _rebuilt_pre_projection_body() -> bytes:
    """The list body as built before the projection, from the same inputs."""
    rows: list[dict[str, Any]] = []
    last_changes = catalog_routes.last_route_changes(
        catalog_routes.timestamp(catalog_routes._utc_now())
    )
    retired = catalog_routes._models_with_a_retired_route()
    for model in catalog_routes.MODELS.values():
        if MODEL_LISTING_ALIASES.get(model.id) in catalog_routes.MODELS:
            continue
        shape = catalog_routes.model_to_openrouter_shape(model)
        trustedrouter = shape.get("trustedrouter")
        if isinstance(trustedrouter, dict) and trustedrouter.get("internal_only"):
            continue
        if (
            isinstance(trustedrouter, dict)
            and not (trustedrouter.get("prepaid_available") or trustedrouter.get("byok_available"))
            and model.id not in retired
        ):
            continue
        if isinstance(trustedrouter, dict):
            trustedrouter["last_route_change_at"] = last_changes.get(model.id)
        rows.append(shape)
    return json.dumps(
        {"object": "list", "data": rows}, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode()


def _without_omitted(row: dict[str, Any]) -> dict[str, Any]:
    metadata = {k: v for k, v in row["trustedrouter"].items() if k not in OMITTED}
    if metadata["route_kind"] == "model" and all(metadata[k] is None for k in ORCHESTRATION):
        for key in ORCHESTRATION:
            del metadata[key]
    return {**row, "trustedrouter": metadata}


def _compact(row: dict[str, Any]) -> dict[str, Any]:
    metadata = row["trustedrouter"]
    return {
        **row,
        "trustedrouter": {
            key: metadata[key] for key in COMPACT_TRUSTEDROUTER_KEYS if key in metadata
        },
    }


@pytest.mark.parametrize("extra", [
    {},
    {"route_kind": "private_proxy"},
    {"auto_candidates": []},
    {"canonical_model_id": "test/alias"},
    {"orchestration_role": "primitive"},
    {"orchestration_primitive": "advisor"},
])
def test_only_plain_models_omit_an_entirely_null_orchestration_block(extra: dict[str, Any]) -> None:
    metadata = {
        "route_kind": "model", "available_privacy_tier": None, "prepaid_available": False,
        **dict.fromkeys(ORCHESTRATION), **extra,
    }
    row = {"trustedrouter": metadata.copy()}
    projected = catalog_routes._list_model_shape(row)["trustedrouter"]
    assert row["trustedrouter"] == metadata
    if extra:
        assert projected == metadata
    else:
        assert projected == {"route_kind": "model", "available_privacy_tier": None, "prepaid_available": False}


@pytest.mark.parametrize("country", [None, "US"])
def test_compact_list_keeps_jurisdiction_and_timestamp_fields(country: str | None) -> None:
    fields = {"route_kind": "model", "required_provider_jurisdiction": country, "last_route_change_at": None}
    row = {"trustedrouter": {**fields, **dict.fromkeys(ORCHESTRATION)}}
    assert catalog_routes._list_model_shape(row)["trustedrouter"] == fields


def test_default_list_omits_only_per_route_detail_and_fits_the_size_budget(
    client: TestClient,
) -> None:
    default = client.get("/v1/models", headers=IDENTITY)
    full = client.get("/v1/models?include=endpoints", headers=IDENTITY)

    assert default.status_code == 200
    assert "content-encoding" not in default.headers
    rows = default.json()["data"]
    full_rows = full.json()["data"]
    assert [row["id"] for row in rows] == [row["id"] for row in full_rows]
    assert any(row["trustedrouter"].get("endpoints") for row in full_rows)
    for row, full_row in zip(rows, full_rows, strict=True):
        assert not OMITTED & set(row["trustedrouter"]), row["id"]
        # Every OpenRouter field and every other extension field is unchanged.
        assert list(row) == list(full_row)
        assert row == _without_omitted(full_row), row["id"]

    size = len(default.content)
    assert int(default.headers["content-length"]) == size
    assert size < DEFAULT_LIST_BUDGET_BYTES, size
    assert size <= DEFAULT_LIST_BUDGET_BYTES_PER_ROW * len(rows), (size, len(rows))
    assert len(full.content) > OPENCLAW_DECODED_CATALOG_CAP // 2


def test_include_endpoints_is_the_pre_projection_list_byte_for_byte(
    client: TestClient,
) -> None:
    catalog_routes._public_catalog_payload.cache_clear()
    expected = _rebuilt_pre_projection_body()
    expected_default = json.dumps(
        {
            "object": "list",
            "data": [_without_omitted(row) for row in json.loads(expected)["data"]],
        },
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode()

    default_identity = client.get("/v1/models", headers=IDENTITY)
    identity = client.get("/v1/models?include=endpoints", headers=IDENTITY)
    compressed = client.get(
        "/v1/models?include=endpoints", headers={"accept-encoding": "gzip"}
    )

    assert default_identity.status_code == 200
    assert default_identity.content == expected_default
    assert default_identity.headers["etag"] == f'"{hashlib.sha256(expected_default).hexdigest()}"'
    assert identity.status_code == 200
    assert identity.content == expected
    assert identity.headers["etag"] == f'"{hashlib.sha256(expected).hexdigest()}"'
    assert compressed.headers["content-encoding"] == "gzip"
    assert compressed.content == expected
    assert compressed.headers["etag"] != identity.headers["etag"]
    assert compressed.headers["vary"] == "Accept-Encoding"
    assert int(compressed.headers["content-length"]) < len(expected) // 10


@pytest.mark.parametrize(
    "query",
    [
        "include=endpoints",
        "include=ENDPOINTS",
        "include=unknown,endpoints",
        "include=unknown&include=endpoints",
    ],
)
def test_include_endpoints_spellings_select_the_complete_rows(
    client: TestClient,
    query: str,
) -> None:
    full = client.get("/v1/models?include=endpoints", headers=IDENTITY)
    response = client.get(f"/v1/models?{query}", headers=IDENTITY)

    assert response.content == full.content
    assert response.headers["etag"] == full.headers["etag"]


@pytest.mark.parametrize("query", ["include=", "include=unknown", "include=endpoint"])
def test_other_include_values_keep_the_default_list(client: TestClient, query: str) -> None:
    default = client.get("/v1/models", headers=IDENTITY)
    response = client.get(f"/v1/models?{query}", headers=IDENTITY)

    assert response.content == default.content
    assert response.headers["etag"] == default.headers["etag"]


def test_full_and_default_lists_revalidate_with_their_own_validators(
    client: TestClient,
) -> None:
    default = client.get("/v1/models", headers=IDENTITY)
    full = client.get("/v1/models?include=endpoints", headers=IDENTITY)

    assert default.headers["etag"] != full.headers["etag"]
    assert (
        client.get(
            "/v1/models?include=endpoints",
            headers={**IDENTITY, "if-none-match": full.headers["etag"]},
        ).status_code
        == 304
    )
    assert (
        client.get(
            "/v1/models?include=endpoints",
            headers={**IDENTITY, "if-none-match": default.headers["etag"]},
        ).status_code
        == 200
    )


@pytest.mark.live_catalog
def test_filtered_lists_apply_the_same_projection(client: TestClient) -> None:
    full_rows = client.get("/v1/models?include=endpoints", headers=IDENTITY).json()["data"]
    filtered = client.get("/v1/models?open_weights=true")
    filtered_full = client.get(
        "/v1/models?open_weights=true&include=endpoints", headers=IDENTITY
    )

    assert filtered.headers["content-encoding"] == "gzip"
    expected_full = [row for row in full_rows if row["trustedrouter"]["open_weights"]]
    assert expected_full
    assert filtered_full.json()["data"] == expected_full
    assert filtered.json()["data"] == [_without_omitted(row) for row in expected_full]
    assert filtered.headers["etag"] != filtered_full.headers["etag"]


def test_default_list_gzip_round_trips_to_the_identity_bytes(client: TestClient) -> None:
    identity = client.get("/v1/models", headers=IDENTITY)
    with client.stream("GET", "/v1/models", headers={"accept-encoding": "gzip"}) as response:
        raw = b"".join(response.iter_raw())
        headers = response.headers

    assert headers["content-encoding"] == "gzip"
    assert headers["vary"] == "Accept-Encoding"
    assert int(headers["content-length"]) == len(raw)
    assert gzip.decompress(raw) == identity.content
    assert len(raw) < len(identity.content) // 10


def test_compact_list_reduces_trustedrouter_and_fits_the_size_budget(
    client: TestClient,
) -> None:
    default = client.get("/v1/models", headers=IDENTITY)
    compact = client.get("/v1/models?view=compact", headers=IDENTITY)

    assert compact.status_code == 200
    assert "content-encoding" not in compact.headers
    body = compact.json()
    assert body["object"] == "list"
    default_rows = default.json()["data"]
    compact_rows = body["data"]
    assert [row["id"] for row in compact_rows] == [row["id"] for row in default_rows]
    assert compact_rows
    for row, default_row in zip(compact_rows, default_rows, strict=True):
        assert list(row) == list(default_row), row["id"]
        expected_keys = [
            key for key in COMPACT_TRUSTEDROUTER_KEYS if key in default_row["trustedrouter"]
        ]
        assert list(row["trustedrouter"]) == expected_keys, row["id"]
        for flag in ("prepaid_available", "byok_available"):
            assert isinstance(row["trustedrouter"][flag], bool), (row["id"], flag)
            assert row["trustedrouter"][flag] == default_row["trustedrouter"][flag], (
                row["id"],
                flag,
            )
        assert row == _compact(default_row), row["id"]

    size = len(compact.content)
    assert int(compact.headers["content-length"]) == size
    assert size < COMPACT_LIST_BUDGET_BYTES, size
    assert size <= COMPACT_LIST_BUDGET_BYTES_PER_ROW * len(compact_rows), (size, len(compact_rows))


@pytest.mark.parametrize(
    "query",
    [
        "view=compact",
        "view=COMPACT",
        "view=other,compact",
        "view=other&view=compact",
    ],
)
def test_compact_view_spellings_select_the_compact_rows(
    client: TestClient,
    query: str,
) -> None:
    compact = client.get("/v1/models?view=compact", headers=IDENTITY)
    response = client.get(f"/v1/models?{query}", headers=IDENTITY)

    assert response.content == compact.content
    assert response.headers["etag"] == compact.headers["etag"]


@pytest.mark.parametrize("query", ["view=", "view=unknown", "view=full", "view=picker"])
def test_unknown_view_values_keep_the_default_list(client: TestClient, query: str) -> None:
    default = client.get("/v1/models", headers=IDENTITY)
    response = client.get(f"/v1/models?{query}", headers=IDENTITY)

    assert response.content == default.content
    assert response.headers["etag"] == default.headers["etag"]


@pytest.mark.parametrize(
    "query",
    [
        "view=compact&include=endpoints",
        "include=endpoints&view=compact",
        "view=COMPACT&include=ENDPOINTS",
    ],
)
def test_include_endpoints_wins_over_view_compact(client: TestClient, query: str) -> None:
    full = client.get("/v1/models?include=endpoints", headers=IDENTITY)
    response = client.get(f"/v1/models?{query}", headers=IDENTITY)

    assert response.content == full.content
    assert response.headers["etag"] == full.headers["etag"]


def test_compact_list_revalidates_with_its_own_etag_and_gzip_round_trips(
    client: TestClient,
) -> None:
    default = client.get("/v1/models", headers=IDENTITY)
    full = client.get("/v1/models?include=endpoints", headers=IDENTITY)
    compact = client.get("/v1/models?view=compact", headers=IDENTITY)

    assert compact.headers["etag"] not in {default.headers["etag"], full.headers["etag"]}
    assert (
        client.get(
            "/v1/models?view=compact",
            headers={**IDENTITY, "if-none-match": compact.headers["etag"]},
        ).status_code
        == 304
    )
    assert (
        client.get(
            "/v1/models?view=compact",
            headers={**IDENTITY, "if-none-match": default.headers["etag"]},
        ).status_code
        == 200
    )

    with client.stream(
        "GET", "/v1/models", headers={"accept-encoding": "gzip"}
    ) as default_gzip_response:
        default_gzip_raw = b"".join(default_gzip_response.iter_raw())
        default_gzip_headers = default_gzip_response.headers

    with client.stream(
        "GET", "/v1/models?view=compact", headers={"accept-encoding": "gzip"}
    ) as response:
        raw = b"".join(response.iter_raw())
        headers = response.headers

    assert headers["content-encoding"] == "gzip"
    assert headers["vary"] == "Accept-Encoding"
    assert headers["etag"] == f'"{hashlib.sha256(raw).hexdigest()}"'
    assert headers["etag"] not in {compact.headers["etag"], default_gzip_headers["etag"]}
    assert int(headers["content-length"]) == len(raw)
    assert gzip.decompress(raw) == compact.content
    assert gzip.decompress(default_gzip_raw) == default.content
    assert (
        client.get(
            "/v1/models?view=compact",
            headers={"accept-encoding": "gzip", "if-none-match": headers["etag"]},
        ).status_code
        == 304
    )
    assert (
        client.get(
            "/v1/models?view=compact",
            headers={"accept-encoding": "gzip", "if-none-match": default_gzip_headers["etag"]},
        ).status_code
        == 200
    )
    assert (
        client.get(
            "/v1/models",
            headers={"accept-encoding": "gzip", "if-none-match": headers["etag"]},
        ).status_code
        == 200
    )


@pytest.mark.live_catalog
def test_filtered_compact_list_applies_the_same_projection(client: TestClient) -> None:
    filtered_default = client.get("/v1/models?open_weights=true", headers=IDENTITY)
    filtered_full = client.get(
        "/v1/models?open_weights=true&include=endpoints", headers=IDENTITY
    )
    filtered_compact = client.get("/v1/models?open_weights=true&view=compact", headers=IDENTITY)
    filtered_both = client.get(
        "/v1/models?open_weights=true&view=compact&include=endpoints", headers=IDENTITY
    )

    assert filtered_compact.status_code == 200
    expected_default = filtered_default.json()["data"]
    assert expected_default
    assert filtered_compact.json()["data"] == [_compact(row) for row in expected_default]
    assert filtered_both.content == filtered_full.content
    assert filtered_compact.headers["etag"] not in {
        filtered_default.headers["etag"],
        filtered_full.headers["etag"],
    }
    assert (
        client.get(
            "/v1/models?open_weights=true&view=compact",
            headers={**IDENTITY, "if-none-match": filtered_compact.headers["etag"]},
        ).status_code
        == 304
    )


def test_openapi_documents_the_include_and_view_parameters(client: TestClient) -> None:
    operation = client.get("/openapi.json").json()["paths"]["/v1/models"]["get"]

    assert operation["parameters"] == [
        {
            "name": "include",
            "in": "query",
            "required": False,
            "description": (
                "endpoints: also return trustedrouter.endpoints and "
                "trustedrouter.provider_policy for every model."
            ),
            "schema": {"type": "string", "enum": ["endpoints"]},
        },
        {
            "name": "view",
            "in": "query",
            "required": False,
            "description": (
                "compact: keep every top-level field and reduce trustedrouter "
                "to its core routing and privacy flags, for clients with a "
                "smaller model-list size limit. Ignored when include=endpoints "
                "is also sent."
            ),
            "schema": {"type": "string", "enum": ["compact"]},
        },
        {
            "name": "output_modalities",
            "in": "query",
            "required": False,
            "description": (
                "Comma-separated output modalities (for example text, image, "
                "video, speech, transcription, embeddings). Matches models "
                "with ANY listed type; pass all to disable the filter."
            ),
            "schema": {"type": "string"},
        },
    ]
    assert "?include=endpoints" in operation["description"]
    assert "?view=compact" in operation["description"]
    assert "auto_candidates" in operation["description"]


@pytest.fixture
def unthrottled_client(test_settings: Settings) -> TestClient:
    # One request per public model; the per-IP limit would otherwise answer 429.
    settings = test_settings.model_copy(update={"rate_limit_enabled": False})
    return TestClient(create_app(settings, init_observability=False))


@pytest.mark.live_catalog
def test_public_endpoints_route_serves_every_listed_route_without_a_key(
    unthrottled_client: TestClient,
) -> None:
    full_rows = unthrottled_client.get("/v1/models?include=endpoints").json()["data"]
    checked = 0
    for row in full_rows:
        embedded = row["trustedrouter"]["endpoints"]
        response = unthrottled_client.get(f"/v1/models/{row['id']}/endpoints")
        assert response.status_code == 200, (row["id"], response.text)
        served = {endpoint["endpoint_id"]: endpoint for endpoint in response.json()["data"]}
        assert set(served) == {endpoint["id"] for endpoint in embedded}, row["id"]
        for endpoint in embedded:
            route = served[endpoint["id"]]
            # Each embedded fact is served at the top level or under
            # trustedrouter, with the same value.
            for key, value in endpoint.items():
                if key == "id":
                    continue
                if key in route and key != "trustedrouter":
                    assert route[key] == value, (row["id"], endpoint["id"], key)
                else:
                    assert route["trustedrouter"][key] == value, (row["id"], endpoint["id"], key)
            checked += 1
    assert checked > 1_000


def test_public_endpoints_route_does_not_depend_on_the_caller(
    client: TestClient,
    inference_headers: dict[str, str],
) -> None:
    model_id = "openai/gpt-4o-mini"
    anonymous = client.get(f"/v1/models/{model_id}/endpoints", headers=IDENTITY)
    keyed = client.get(
        f"/v1/models/{model_id}/endpoints", headers={**IDENTITY, **inference_headers}
    )
    invalid = client.get(
        f"/v1/models/{model_id}/endpoints",
        headers={**IDENTITY, "authorization": "Bearer sk-tr-v1-not-a-real-key"},
    )

    assert anonymous.status_code == 200
    assert anonymous.json()["data"]
    assert keyed.status_code == 200
    assert invalid.status_code == 200
    assert keyed.content == anonymous.content
    assert invalid.content == anonymous.content


def test_public_endpoints_route_is_gzip_encoded_on_request(client: TestClient) -> None:
    identity = client.get("/v1/models/openai/gpt-4o-mini/endpoints", headers=IDENTITY)
    compressed = client.get(
        "/v1/models/openai/gpt-4o-mini/endpoints", headers={"accept-encoding": "gzip"}
    )

    assert "content-encoding" not in identity.headers
    assert compressed.headers["content-encoding"] == "gzip"
    assert compressed.content == identity.content


def _model_ids(client: TestClient, query: str = "") -> set[str]:
    path = f"/v1/models?{query}" if query else "/v1/models"
    response = client.get(path, headers=IDENTITY)
    assert response.status_code == 200
    return {str(row["id"]) for row in response.json()["data"]}


@pytest.mark.parametrize(
    "query",
    [
        "output_modalities=text,embeddings",
        "output_modalities=text&output_modalities=embeddings",
        "output_modalities=TEXT,EMBEDDINGS",
        "output_modalities=text,%20embeddings",
    ],
)
def test_output_modalities_filter_matches_any_requested_type(
    client: TestClient,
    query: str,
) -> None:
    text_ids = _model_ids(client, "output_modalities=text")
    embedding_ids = _model_ids(client, "output_modalities=embeddings")

    assert text_ids
    assert embedding_ids
    assert not (text_ids <= embedding_ids)
    assert not (embedding_ids <= text_ids)
    assert _model_ids(client, query) == text_ids | embedding_ids


@pytest.mark.parametrize(
    "query",
    [
        "output_modalities=all",
        "output_modalities=ALL",
        "output_modalities=text,all",
    ],
)
def test_output_modalities_all_disables_the_filter(
    client: TestClient,
    query: str,
) -> None:
    all_ids = _model_ids(client)

    assert all_ids
    assert _model_ids(client, "output_modalities=text") < all_ids
    assert _model_ids(client, query) == all_ids


def test_output_modalities_noop_values_use_prebuilt_views(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    views = ("", "view=compact", "include=endpoints")
    baselines = {
        view: client.get(f"/v1/models?{view}" if view else "/v1/models", headers=IDENTITY)
        for view in views
    }
    for baseline in baselines.values():
        assert baseline.status_code == 200

    def fail_encode(_data: object) -> Any:
        raise AssertionError("prebuilt view should not re-encode the catalog")

    with monkeypatch.context() as patched:
        patched.setattr(catalog_routes, "_encode_body", fail_encode)
        for noop in ("output_modalities=all", "output_modalities=text,ALL", "output_modalities="):
            for view, expected in baselines.items():
                query = f"{noop}&{view}" if view else noop
                response = client.get(f"/v1/models?{query}", headers=IDENTITY)
                assert response.status_code == 200, query
                assert response.content == expected.content, query
                assert response.headers["etag"] == expected.headers["etag"], query

    open_weights = client.get("/v1/models?open_weights=true", headers=IDENTITY)
    combined = client.get("/v1/models?output_modalities=all&open_weights=true", headers=IDENTITY)
    assert open_weights.status_code == 200
    assert combined.status_code == 200
    assert combined.content == open_weights.content
    assert combined.headers["etag"] == open_weights.headers["etag"]
    combined_rows = combined.json()["data"]
    assert combined_rows
    assert len(combined_rows) < len(baselines[""].json()["data"])
    assert all(row["trustedrouter"]["open_weights"] for row in combined_rows)


def test_output_modalities_text_and_image_keeps_all_text_and_active_image_models(
    client: TestClient,
) -> None:
    text_ids = _model_ids(client, "output_modalities=text")
    image_ids = _model_ids(client, "output_modalities=image")
    combined_ids = _model_ids(client, "output_modalities=text,image")

    assert text_ids
    assert image_ids
    assert text_ids <= combined_ids
    assert combined_ids == text_ids | image_ids


def test_image_only_model_without_endpoints_is_excluded_from_image_and_text_image(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    image_rows = client.get("/v1/models?output_modalities=image", headers=IDENTITY).json()["data"]
    image_only_id = str(
        next(
            row["id"]
            for row in image_rows
            if {str(m).lower() for m in row["architecture"]["output_modalities"]} == {"image"}
        )
    )
    before_image = _model_ids(client, "output_modalities=image")
    before_text_image = _model_ids(client, "output_modalities=text,image")
    assert image_only_id in before_image
    assert image_only_id in before_text_image

    original = catalog_routes.endpoints_for_model

    def without_one(model_id: str) -> list[Any]:
        return [] if model_id == image_only_id else original(model_id)

    monkeypatch.setattr(catalog_routes, "endpoints_for_model", without_one)

    after_image = _model_ids(client, "output_modalities=image")
    after_text_image = _model_ids(client, "output_modalities=text,image")
    assert image_only_id not in after_image
    assert image_only_id not in after_text_image
    assert after_image == before_image - {image_only_id}
    assert after_text_image == before_text_image - {image_only_id}


def _models_request(query: str) -> Request:
    scope: dict[str, Any] = {
        "type": "http",
        "method": "GET",
        "path": "/v1/models",
        "query_string": query.encode(),
        "headers": [],
    }
    return Request(scope)


def test_mixed_text_and_image_row_without_endpoints_stays_for_text_and_text_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row: dict[str, Any] = {
        "id": "synthetic/text-and-image",
        "architecture": {"output_modalities": ["text", "image"]},
        "trustedrouter": {},
    }

    def no_endpoints(_model_id: str) -> list[Any]:
        return []

    monkeypatch.setattr(catalog_routes, "endpoints_for_model", no_endpoints)

    assert catalog_routes._public_model_matches_filters(
        row, _models_request("output_modalities=text,image")
    )
    assert catalog_routes._public_model_matches_filters(
        row, _models_request("output_modalities=text")
    )
    assert not catalog_routes._public_model_matches_filters(
        row, _models_request("output_modalities=image")
    )


def test_output_modalities_unknown_and_empty_values(client: TestClient) -> None:
    nope = client.get("/v1/models?output_modalities=nope", headers=IDENTITY)
    assert nope.status_code == 200
    assert nope.json() == {"object": "list", "data": []}

    text_ids = _model_ids(client, "output_modalities=text")
    assert text_ids
    assert _model_ids(client, "output_modalities=text,nope") == text_ids

    all_ids = _model_ids(client)
    assert all_ids
    assert _model_ids(client, "output_modalities=") == all_ids


def test_output_modalities_filter_combines_with_other_filters(client: TestClient) -> None:
    union_ids = _model_ids(client, "output_modalities=text,embeddings")
    open_weight_ids = _model_ids(client, "open_weights=true")
    combined_ids = _model_ids(client, "output_modalities=text,embeddings&open_weights=true")

    assert union_ids
    assert open_weight_ids
    assert combined_ids
    assert combined_ids == (union_ids & open_weight_ids)
    assert _model_ids(client, "output_modalities=all&open_weights=true") == open_weight_ids


@pytest.mark.parametrize("query", ["", "view=compact", "include=endpoints"])
def test_every_model_row_has_openai_object_and_owned_by(
    client: TestClient,
    query: str,
) -> None:
    path = f"/v1/models?{query}" if query else "/v1/models"
    response = client.get(path, headers=IDENTITY)
    assert response.status_code == 200
    body = response.json()
    assert body["object"] == "list"
    rows = body["data"]
    assert rows
    for row in rows:
        assert {"id", "object", "owned_by"}.issubset(row), row
        assert row["object"] == "model", row["id"]
        assert row["owned_by"] == row["id"].split("/")[0], row["id"]
