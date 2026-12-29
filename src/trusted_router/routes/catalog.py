from __future__ import annotations

import gzip
import hashlib
import json
from dataclasses import dataclass
from functools import cached_property, lru_cache
from typing import Any, Literal

from fastapi import APIRouter, Request
from fastapi.responses import Response
from pydantic import BaseModel

from trusted_router import featherless_on_demand
from trusted_router.auth import ManagementPrincipal, SettingsDep
from trusted_router.catalog import (
    EU_FOCUSED_PROVIDER_ORDER,
    MODELS,
    PRIVACY_TIER_LABELS,
    PROVIDER_JURISDICTION_US,
    PROVIDERS,
    ModelEndpoint,
    endpoint_confidential_compute,
    endpoint_e2ee,
    endpoint_privacy_tier,
    endpoint_provider_policy,
    endpoint_provider_policy_url,
    endpoint_retention_metadata,
    endpoint_stores_content,
    endpoint_zero_data_retention,
    endpoint_zero_data_retention_scope,
    endpoints_for_model,
    is_publicly_listed,
    model_to_openrouter_shape,
    provider_to_openrouter_shape,
    providers_for_display,
)
from trusted_router.catalog_aliases import is_listing_alias, model_search_aliases
from trusted_router.catalog_capabilities import (
    provider_extension_parameters,
    union_supported_parameters,
)
from trusted_router.chat_capabilities import reasoning_modes
from trusted_router.gateway_confidential_routes import listing_provider
from trusted_router.image_generation import (
    IMAGE_MODEL_ID_SET,
    OPENAI_IMAGE_26,
    OPENAI_IMAGE_MODEL_IDS,
    image_input_modalities,
    image_pricing_by_resolution,
    image_supported_parameters,
)
from trusted_router.media_discovery import dedicated_video_row
from trusted_router.model_aliases import canonical_router_model_id
from trusted_router.model_changes import last_route_changes, timestamp
from trusted_router.money import microdollars_per_million_tokens_to_token_decimal
from trusted_router.openai_service_tiers import (
    OPENAI_SERVICE_TIERS,
    openai_priority_pricing,
)
from trusted_router.provider_lifecycle import (
    _utc_now,
    provider_catalog_revision,
    provider_model_retired,
    provider_pricing_schedule,
    provider_retirements,
)
from trusted_router.provider_locations import inference_location_metadata
from trusted_router.provider_precision import endpoint_precision_metadata, endpoint_quantization
from trusted_router.public_openapi import catalog_pricing_responses, inference_servers
from trusted_router.public_price_tiers import public_token_price_tiers, token_price_tiers_payload
from trusted_router.regions import choose_region, region_payload
from trusted_router.request_capabilities import endpoint_capabilities
from trusted_router.routes.model_changes import register_model_change_routes
from trusted_router.routing import catalog_endpoint_candidates, provider_route_preferences

_PUBLIC_CATALOG_CACHE_CONTROL = "public, max-age=300, s-maxage=300, stale-while-revalidate=60"

# Per-route detail that the default GET /v1/models list leaves out. On
# 2026-10-10 the list was 4.25 MB for 656 models, and trustedrouter.endpoints
# was 2.87 MB of it. Clients that cap the decoded catalog at 4 MiB (OpenClaw)
# reported TrustedRouter unavailable. provider_policy is provider prose
# repeated on every row of that provider; its URL stays in the list.
# ?include=endpoints returns the complete rows, byte for byte, and
# GET /v1/models/{author}/{slug}/endpoints serves one model's routes.
_LIST_OMITTED_TRUSTEDROUTER_FIELDS = frozenset({"endpoints", "provider_policy"})
_ORCHESTRATION_FIELDS = frozenset({
    "auto_candidates", "orchestration_primitive", "orchestration_role", "canonical_model_id",
})
# Opt-in small list (?view=compact) for clients with a 2 MiB catalog cap.
# `standard` is load-bearing: the gateway filters /v1/standard/models by it.
_COMPACT_TRUSTEDROUTER_FIELDS = (
    "provider",
    "route_kind",
    "open_weights",
    "standard",
    "privacy_tier",
    "available_privacy_tier",
    "zero_data_retention_available",
    "us_provider_available",
    # Gateway reads them to leave out image models without a route; clients see what can be called.
    "prepaid_available",
    "byok_available",
)
_INCLUDE_ENDPOINTS = "endpoints"
_VIEW_COMPACT = "compact"
_ModelListView = Literal["default", "compact", "full"]


@dataclass(frozen=True)
class _EncodedBody:
    body: bytes
    etag: str
    gzip_body: bytes
    gzip_etag: str


@dataclass(frozen=True)
class _PublicCatalogPayload:
    # Complete rows, for in-process readers and ?include=endpoints.
    shapes: tuple[dict[str, Any], ...]
    # Prebuilt /v1/models representations: default, ?view=compact, ?include=endpoints.
    views: dict[_ModelListView, _EncodedBody]
    picker: _EncodedBody

    @cached_property
    def callable_flags(self) -> dict[str, tuple[bool, bool]]:
        """Model ID to (usable with credits, usable with the customer's own key)."""
        return {
            str(row["id"]): (
                bool(row["trustedrouter"].get("prepaid_available")),
                bool(row["trustedrouter"].get("byok_available")),
            )
            for row in self.shapes
        }

    @cached_property
    def callable_counts(self) -> tuple[int, int]:
        models = ids = 0
        for row in self.shapes:
            tr = row["trustedrouter"]
            if tr.get("prepaid_available") or tr.get("byok_available"):
                ids += 1
                models += tr.get("route_kind") == "model"
        return models, ids


def _json_bytes(data: object) -> bytes:
    return json.dumps(
        data,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode()


def _content_etag(body: bytes) -> str:
    return f'"{hashlib.sha256(body).hexdigest()}"'


def _weak_etag_value(value: str) -> str:
    value = value.strip()
    return value[2:].lstrip() if value.startswith("W/") else value


def _encode_body(data: object) -> _EncodedBody:
    body = _json_bytes(data)
    gzip_body = gzip.compress(body, compresslevel=6, mtime=0)
    return _EncodedBody(
        body=body,
        etag=_content_etag(body),
        gzip_body=gzip_body,
        gzip_etag=_content_etag(gzip_body),
    )


def _list_model_shape(shape: dict[str, Any]) -> dict[str, Any]:
    trustedrouter = shape.get("trustedrouter")
    if not isinstance(trustedrouter, dict):
        return shape
    # A plain model repeats null routing placeholders. Keep the block
    # intact on pools, proxies and aliases, including an empty candidate list.
    omitted = _LIST_OMITTED_TRUSTEDROUTER_FIELDS
    if trustedrouter.get("route_kind") == "model" and all(
        trustedrouter.get(key) is None for key in _ORCHESTRATION_FIELDS
    ):
        omitted = omitted | _ORCHESTRATION_FIELDS
    return {
        **shape,
        "trustedrouter": {
            key: value
            for key, value in trustedrouter.items()
            if key not in omitted
        },
    }


def _compact_model_shape(shape: dict[str, Any]) -> dict[str, Any]:
    trustedrouter = shape.get("trustedrouter")
    if not isinstance(trustedrouter, dict):
        return shape
    return {
        **shape,
        "trustedrouter": {
            key: trustedrouter[key]
            for key in _COMPACT_TRUSTEDROUTER_FIELDS
            if key in trustedrouter
        },
    }


def _query_tokens(request: Request, name: str) -> set[str]:
    return {
        token.strip().lower()
        for raw in request.query_params.getlist(name)
        for token in raw.split(",")
        if token.strip()
    }


def _model_list_view(request: Request) -> _ModelListView:
    # include=endpoints asks for complete rows and wins over view=compact.
    if _INCLUDE_ENDPOINTS in _query_tokens(request, "include"):
        return "full"
    if _VIEW_COMPACT in _query_tokens(request, "view"):
        return "compact"
    return "default"


def _project_model_shapes(
    shapes: list[dict[str, Any]],
    view: _ModelListView,
) -> list[dict[str, Any]]:
    if view == "full":
        return shapes
    if view == "compact":
        return [_compact_model_shape(shape) for shape in shapes]
    return [_list_model_shape(shape) for shape in shapes]


def _picker_model_shape(shape: dict[str, Any]) -> dict[str, Any]:
    aliases = model_search_aliases(shape.get("id") or "", shape.get("name") or "")
    pricing = shape.get("pricing")
    trustedrouter = shape.get("trustedrouter")
    pricing = pricing if isinstance(pricing, dict) else {}
    trustedrouter = trustedrouter if isinstance(trustedrouter, dict) else {}
    return {
        "id": shape.get("id"),
        "name": shape.get("name"),
        "description": shape.get("description"),
        **({"search_aliases": aliases} if aliases else {}),
        "context_length": shape.get("context_length"),
        "pricing": {
            "prompt": pricing.get("prompt"),
            "completion": pricing.get("completion"),
        },
        "trustedrouter": {
            "capabilities": trustedrouter.get("capabilities", []),
            "uptime_pct": trustedrouter.get("uptime_pct"),
            "open_weights": trustedrouter.get("open_weights", False),
            "us_provider_available": trustedrouter.get("us_provider_available", False),
            "eu_focused_provider_available": trustedrouter.get(
                "eu_focused_provider_available", False
            ),
            "internal_only": trustedrouter.get("internal_only", False),
            "route_kind": trustedrouter.get("route_kind", "model"),
            "supports_chat": trustedrouter.get("supports_chat", True),
        },
    }


@lru_cache(maxsize=1)
def _public_catalog_payload(revision: tuple[int, str]) -> _PublicCatalogPayload:
    shapes: list[dict[str, Any]] = []
    last_changes = last_route_changes(timestamp(_utc_now()))
    retired = _models_with_a_retired_route()
    for model in MODELS.values():
        if is_listing_alias(model.id, MODELS):
            continue
        shape = model_to_openrouter_shape(model)
        trustedrouter = shape.get("trustedrouter")
        if isinstance(trustedrouter, dict) and trustedrouter.get("internal_only"):
            continue
        if (
            isinstance(trustedrouter, dict)
            and not (trustedrouter.get("prepaid_available") or trustedrouter.get("byok_available"))
            and model.id not in retired
        ):
            # No route can serve it (no prepaid and no BYOK route; pools and
            # named decision models answer these flags from what authorize can
            # serve), so every request for it is a 400, and listing it made
            # catalog readers offer a model that cannot run: reseller ids that
            # closed-weight admission refuses, ids whose last route was
            # removed. A retired model stays listed: retirement disables its
            # routes but keeps its public metadata.
            continue
        if isinstance(trustedrouter, dict):
            trustedrouter["last_route_change_at"] = last_changes.get(model.id)
        shapes.append(shape)
    frozen_shapes = tuple(shapes)
    return _PublicCatalogPayload(
        shapes=frozen_shapes,
        views={
            "default": _encode_body(
                _model_list([_list_model_shape(shape) for shape in frozen_shapes])
            ),
            "compact": _encode_body(
                _model_list([_compact_model_shape(shape) for shape in frozen_shapes])
            ),
            "full": _encode_body(_model_list(frozen_shapes)),
        },
        picker=_encode_body({"data": [_picker_model_shape(shape) for shape in frozen_shapes]}),
    )


def _models_with_a_retired_route() -> frozenset[str]:
    # A retirement in effect at the lifecycle clock names the model; the
    # catalog drops the retired endpoint itself, so the endpoint table cannot
    # answer this.
    return frozenset(
        model_id
        for retirement in provider_retirements()
        for model_id in retirement.model_ids
        if provider_model_retired(retirement.provider, model_id)
    )


def _current_catalog_payload() -> _PublicCatalogPayload:
    return _public_catalog_payload(provider_catalog_revision())


def _cached_json_response(
    request: Request,
    body: bytes,
    etag: str,
    *,
    gzip_body: bytes | None = None,
    gzip_etag: str | None = None,
) -> Response:
    accept_encoding = request.headers.get("accept-encoding", "")
    accepted_encodings: dict[str, float] = {}
    for entry in accept_encoding.split(","):
        token, *parameters = entry.split(";")
        quality = 1.0
        for parameter in parameters:
            name, separator, value = parameter.strip().partition("=")
            if separator and name.strip().lower() == "q":
                try:
                    quality = float(value)
                except ValueError:
                    quality = 0.0
                if not 0.0 <= quality <= 1.0:
                    quality = 0.0
        accepted_encodings[token.strip().lower()] = quality
    explicit_gzip_qualities = [
        accepted_encodings[coding] for coding in ("gzip", "x-gzip") if coding in accepted_encodings
    ]
    gzip_quality = (
        max(explicit_gzip_qualities)
        if explicit_gzip_qualities
        else accepted_encodings.get("*", 0.0)
    )
    serve_gzip = gzip_body is not None and gzip_quality > 0
    if serve_gzip:
        assert gzip_body is not None
        body = gzip_body
        etag = gzip_etag or _content_etag(body)
    headers = {
        "Cache-Control": _PUBLIC_CATALOG_CACHE_CONTROL,
        "ETag": etag,
    }
    if serve_gzip:
        headers["Content-Encoding"] = "gzip"
    elif "gzip" in accept_encoding:
        # Starlette's outer GZipMiddleware only checks whether the token
        # "gzip" occurs in Accept-Encoding, so values such as x-gzip or an
        # explicit q=0 rejection can otherwise make it compress our identity
        # bytes after we have assigned their strong ETag.
        headers["Content-Encoding"] = "identity"
    validators = {
        _weak_etag_value(token) for token in request.headers.get("if-none-match", "").split(",")
    }
    not_modified = "*" in validators or _weak_etag_value(etag) in validators
    if serve_gzip or "Content-Encoding" in headers or not_modified:
        # The outer compression middleware adds this for a normal identity
        # response. Set it ourselves when the body already carries an encoding,
        # and on 304 where the middleware has no body from which to infer it.
        headers["Vary"] = "Accept-Encoding"
    if not_modified:
        return Response(status_code=304, headers=headers)
    return Response(
        content=body,
        media_type="application/json",
        headers=headers,
    )


def _set_provider_query(raw: dict[str, Any], key: str, value: str) -> None:
    existing = raw.get(key)
    if existing is None:
        raw[key] = value
    elif isinstance(existing, list):
        existing.append(value)
    else:
        raw[key] = [existing, value]


def _provider_query_body(request: Request) -> dict[str, Any]:
    provider: dict[str, Any] = {}
    for key, value in request.query_params.multi_items():
        if key.startswith("provider[") and key.endswith("]"):
            field = key[len("provider[") : -1]
            if field.endswith("[]"):
                field = field[:-2]
            if field:
                _set_provider_query(provider, field, value)
        elif key.startswith("provider."):
            field = key.split(".", 1)[1]
            if field:
                _set_provider_query(provider, field, value)
    return {"provider": provider} if provider else {}


def _truthy_query(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _openai_service_tier_metadata(provider: str, model_id: str) -> dict[str, Any]:
    if provider != "openai":
        return {}
    if pricing := openai_priority_pricing(model_id):
        return {
            "service_tiers": list(OPENAI_SERVICE_TIERS),
            "priority_pricing": pricing.public_payload(),
        }
    return {"service_tiers": ["default"]}


def _endpoint_pricing_payload(endpoint: ModelEndpoint) -> dict[str, Any]:
    from trusted_router import design_billing
    from trusted_router.speech import SPEECH_MODELS
    from trusted_router.transcription import TRANSCRIPTION_MODELS
    from trusted_router.web_fetch import FETCH_MODEL_ID, fetch_pricing

    if endpoint.id == design_billing.ENDPOINT:
        return design_billing.public_pricing()

    if endpoint.model_id == FETCH_MODEL_ID:
        return fetch_pricing()

    if transcription := TRANSCRIPTION_MODELS.get(endpoint.model_id):
        return transcription.pricing
    if (spec := SPEECH_MODELS.get(endpoint.model_id)) and not spec.token_billed:
        return spec.non_token_pricing
    payload: dict[str, Any] = {
        "prompt": microdollars_per_million_tokens_to_token_decimal(
            endpoint.prompt_price_microdollars_per_million_tokens
        ),
        "completion": microdollars_per_million_tokens_to_token_decimal(
            endpoint.completion_price_microdollars_per_million_tokens
        ),
    }
    tiers = getattr(endpoint, "price_tiers", ()) or ()
    cached_price = tiers[0].prompt_cached_price_microdollars_per_million_tokens if tiers else None
    if cached_price is not None:
        payload["input_cache_read"] = microdollars_per_million_tokens_to_token_decimal(cached_price)
    model = MODELS.get(endpoint.model_id)
    if model is not None and (public_tiers := public_token_price_tiers(endpoint, model)):
        payload["tiers"] = token_price_tiers_payload(public_tiers)
    return payload


def _public_model_matches_filters(shape: dict[str, Any], request: Request) -> bool:
    trustedrouter = shape.get("trustedrouter")
    if not isinstance(trustedrouter, dict):
        return False
    if _truthy_query(request.query_params.get("open_weights")) and not trustedrouter.get(
        "open_weights"
    ):
        return False
    jurisdiction = (
        (
            request.query_params.get("provider[jurisdiction]")
            or request.query_params.get("provider.jurisdiction")
            or ""
        )
        .strip()
        .lower()
    )
    if jurisdiction in {"us", "usa", "united_states", "united-states"} and not trustedrouter.get(
        "us_provider_available"
    ):
        return False
    region = (
        (
            request.query_params.get("provider[region]")
            or request.query_params.get("provider.region")
            or request.query_params.get("region")
            or ""
        )
        .strip()
        .lower()
    )
    if region in {"eu", "europe"} and not trustedrouter.get("eu_focused_provider_available"):
        return False
    requested_parameters = {
        parameter.strip()
        for raw in request.query_params.getlist("supported_parameters")
        for parameter in raw.split(",")
        if parameter.strip()
    }
    supported_parameters = {
        str(parameter) for parameter in (shape.get("supported_parameters") or [])
    }
    if not requested_parameters.issubset(supported_parameters):
        return False
    requested_output_modalities = _query_tokens(request, "output_modalities")
    if requested_output_modalities and "all" not in requested_output_modalities:
        architecture = shape.get("architecture")
        raw_output_modalities = (
            architecture.get("output_modalities") or [] if isinstance(architecture, dict) else []
        )
        matched = requested_output_modalities & {
            str(modality).lower() for modality in raw_output_modalities
        }
        # Image output counts only when the model has an active route, matching /v1/images/models.
        if "image" in matched and not endpoints_for_model(str(shape.get("id") or "")):
            matched.discard("image")
        if not matched:
            return False
    return True


def _has_public_model_filters(request: Request) -> bool:
    if any(
        key in request.query_params
        for key in (
            "featherless",
            "open_weights",
            "provider[jurisdiction]",
            "provider.jurisdiction",
            "provider[region]",
            "provider.region",
            "region",
            "supported_parameters",
        )
    ):
        return True
    requested_output_modalities = _query_tokens(request, "output_modalities")
    return bool(requested_output_modalities) and "all" not in requested_output_modalities


def _image_model_shape(model: Any) -> dict[str, Any]:
    shape = model_to_openrouter_shape(model)
    raw_architecture = shape.get("architecture")
    architecture = dict(raw_architecture) if isinstance(raw_architecture, dict) else {}
    architecture["input_modalities"] = image_input_modalities(model.id)
    architecture["output_modalities"] = ["image"]
    architecture["modality"] = f"{'+'.join(architecture['input_modalities'])}->image"
    return {
        "id": shape["id"],
        "name": shape["name"],
        "description": shape["description"],
        "created": shape["created"],
        "architecture": architecture,
        "pricing": shape["pricing"],
        "supported_parameters": image_supported_parameters(model.id),
        "supports_streaming": False,
        "endpoints": f"/v1/images/models/{model.id}/endpoints",
        "trustedrouter": shape["trustedrouter"],
    }


def _image_endpoint_shape(model: Any, endpoint: ModelEndpoint) -> dict[str, Any]:
    provider = PROVIDERS[endpoint.provider]
    return {
        "provider_name": provider.name,
        "provider_slug": endpoint.provider,
        "provider_tag": endpoint.provider,
        "supported_parameters": image_supported_parameters(model.id),
        "allowed_passthrough_parameters": ["moderation"] if model.id in OPENAI_IMAGE_MODEL_IDS and model.id not in OPENAI_IMAGE_26 else [],
        "supports_streaming": False,
        "pricing": image_pricing_by_resolution(
            model.id,
            endpoint.prompt_price_microdollars_per_million_tokens,
            endpoint.completion_price_microdollars_per_million_tokens,
            endpoint.price_tiers[0].prompt_cached_price_microdollars_per_million_tokens
            if endpoint.price_tiers else None,
        ),
        "trustedrouter": {
            "attested_gateway": provider.attested_gateway,
            "stores_content": endpoint_stores_content(endpoint),
            "provider_zero_data_retention": endpoint_zero_data_retention(endpoint),
            "retention": endpoint_retention_metadata(endpoint),
            "zero_data_retention_scope": endpoint_zero_data_retention_scope(endpoint),
            "privacy_tier": endpoint_privacy_tier(endpoint),
            "privacy_tier_label": PRIVACY_TIER_LABELS[endpoint_privacy_tier(endpoint)],
            "provider_confidential_compute": endpoint_confidential_compute(endpoint),
            "provider_e2ee": endpoint_e2ee(endpoint),
            "provider_policy": endpoint_provider_policy(endpoint),
            "provider_policy_url": endpoint_provider_policy_url(endpoint),
            "usage_type": endpoint.usage_type,
            "prepaid_available": endpoint.usage_type == "Credits",
            "byok_available": endpoint.usage_type == "BYOK",
        },
    }


class ModelListResponse(BaseModel):
    """Schema for GET /v1/models: OpenAI's list envelope around OpenRouter rows."""

    object: Literal["list"]
    data: list[dict[str, Any]]


def _model_list(shapes: Any) -> dict[str, Any]:
    """GET /v1/models envelope. OpenRouter sends only `data`; OpenAI also sends
    `"object": "list"`, and strict OpenAI-compatible clients check for it."""
    return {"object": "list", "data": shapes}


def public_model_shapes() -> tuple[dict[str, Any], ...]:
    return _current_catalog_payload().shapes


def public_video_models() -> dict[str, Any]:
    return {"data": [
        dedicated_video_row(row) for row in _current_catalog_payload().shapes
        if "supported_durations" in row and not row["trustedrouter"].get("internal_only")
    ]}


def register_catalog_routes(router: APIRouter) -> None:
    register_model_change_routes(router)
    # Prewarm the projection. Scheduled retirements/prices can change without
    # a release, so handlers retrieve the cached current revision, not a closure
    # over startup prices. Ordinary requests still share the prebuilt payload.
    _current_catalog_payload()

    @router.get("/embeddings/models")
    def embeddings_models() -> dict[str, list[dict[str, Any]]]:
        return {
            "data": [model_to_openrouter_shape(m) for m in MODELS.values() if m.supports_embeddings]
        }

    @router.get("/rerank/models")
    def rerank_models() -> dict[str, list[dict[str, Any]]]:
        return {
            "data": [model_to_openrouter_shape(m) for m in MODELS.values()
                     if m.supports_rerank and is_publicly_listed(m)]
        }

    @router.get("/images/models")
    def image_models() -> dict[str, list[dict[str, Any]]]:
        return {
            "data": [
                _image_model_shape(model)
                for model in MODELS.values()
                if model.id in IMAGE_MODEL_ID_SET and endpoints_for_model(model.id)
            ]
        }

    @router.get("/images/models/{author}/{slug}/endpoints")
    def image_model_endpoints(
        author: str,
        slug: str,
        request: Request,
    ) -> dict[str, Any]:
        model_id = f"{author}/{slug}"
        model = MODELS.get(model_id)
        if model is None or model.id not in IMAGE_MODEL_ID_SET:
            return {"id": model_id, "endpoints": []}
        prefs = provider_route_preferences(_provider_query_body(request))
        return {
            "id": model.id,
            "endpoints": [
                _image_endpoint_shape(model, endpoint)
                for _candidate_model, endpoint in catalog_endpoint_candidates(model, prefs)
            ],
        }

    def _public_model_shapes(request: Request | None = None) -> list[dict[str, Any]]:
        if request is not None and "featherless" in request.query_params:
            names = request.query_params.getlist("featherless")
            if len(names) != 1:
                return []
            with featherless_on_demand.quoted("featherless/" + names[0], discovery=True) as endpoint:
                if endpoint is None:
                    return []
                shape = model_to_openrouter_shape(featherless_on_demand.as_model(endpoint))
            metadata = shape.get("trustedrouter")
            if isinstance(metadata, dict):
                metadata["on_demand"] = True
            return [shape] if _public_model_matches_filters(shape, request) else []
        # `internal_only` models (e.g. trustedrouter/monitor) must
        # never appear in the public catalog — they're system-internal
        # routing pools, not user-selectable. The shape itself carries
        # the flag; filter it BEFORE handing to callers so SDKs +
        # chat playground don't accidentally surface them.
        catalog_payload = _current_catalog_payload()
        if request is None:
            return list(catalog_payload.shapes)
        return [
            shape
            for shape in catalog_payload.shapes
            if _public_model_matches_filters(shape, request)
        ]

    @router.get(
        "/models",
        response_model=ModelListResponse,
        summary="List public models",
        description=(
            "Returns the live public model catalog. No API key is required. "
            "The canonical production URL is https://api.trustedrouter.com/v1/models. "
            "pricing.tiers lists the headline route's ordered token rates when tiered; "
            "the tier is chosen by total prompt tokens including cached tokens. "
            "trustedrouter.capabilities agrees with model discovery declarations: "
            "tools, seed, vision (image input), and confidential booleans, plus reasoning_effort. "
            "tools and seed reflect the model's supported_parameters; vision reflects "
            "architecture.input_modalities. Some routes declare less than the model supports. "
            "reasoning_effort is the ordered union of verified values, [] when every route "
            "is verified to reject effort, otherwise null. null means not verified; [] means "
            "do not send reasoning_effort. Default routing filters by tools, tool_choice and "
            "response_format, which decide what kind of response comes back: it skips a route "
            "the catalog says lacks the capability and answers 400 naming the parameter when "
            "no route is left. Other parameters are filtered only with "
            "provider.require_parameters: true, which keeps only routes whose own "
            "supported_parameters include every parameter sent. Check the per-route values "
            "first: trustedrouter.endpoints[].capabilities (with ?include=endpoints) or "
            "trustedrouter.capabilities from GET /v1/models/{author}/{slug}/endpoints, "
            "and the route's supported_parameters. "
            "This filters parameter names, not effort values or image input; pin a suitable "
            "provider when values differ. Confidential routing requires "
            "provider.min_privacy: \"confidential\". Routing aliases omit the object. "
            "A routing pool such as trustedrouter/auto lists a parameter in supported_parameters "
            "only when every model it can route to has a pool route that accepts it, and lists "
            "the input modalities any of its routes accepts; routing sends image input only to "
            "routes that accept images. Its context_length is the largest window among the "
            "models it routes to; chat routing sends a request only to models whose window "
            "holds the estimated prompt plus max_tokens. "
            "The list omits per-route detail: trustedrouter.endpoints and the model-level "
            "trustedrouter.provider_policy text (trustedrouter.provider_policy_url remains). "
            "For route_kind=model, the list also omits auto_candidates, orchestration_primitive, "
            "orchestration_role and canonical_model_id from trustedrouter when all four are null. "
            "Add ?include=endpoints for complete rows with explicit nulls. "
            "Add ?view=compact for a list about a third of the size, for clients that "
            "limit how large a model list may be; it keeps names, prices, limits, "
            "modalities and supported_parameters and drops most of trustedrouter "
            "(include=endpoints wins if both are sent). "
            "See https://trustedrouter.com/docs#model-capabilities for scope and routing rules."
        ),
        openapi_extra={
            "servers": inference_servers(),
            "parameters": [
                {
                    "name": "include",
                    "in": "query",
                    "required": False,
                    "description": (
                        "endpoints: also return trustedrouter.endpoints and "
                        "trustedrouter.provider_policy for every model."
                    ),
                    "schema": {"type": "string", "enum": [_INCLUDE_ENDPOINTS]},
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
                    "schema": {"type": "string", "enum": [_VIEW_COMPACT]},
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
            ],
        },
    )
    def models(request: Request) -> Response:
        catalog_payload = _current_catalog_payload()
        view = _model_list_view(request)
        if not _has_public_model_filters(request):
            encoded = catalog_payload.views[view]
            return _cached_json_response(
                request,
                encoded.body,
                encoded.etag,
                gzip_body=encoded.gzip_body,
                gzip_etag=encoded.gzip_etag,
            )
        shapes = _project_model_shapes(_public_model_shapes(request), view)
        if "featherless" in request.query_params:
            return Response(
                _json_bytes(_model_list(shapes)),
                media_type="application/json",
                headers={"Cache-Control": "no-store"},
            )
        encoded = _encode_body(_model_list(shapes))
        return _cached_json_response(
            request,
            encoded.body,
            encoded.etag,
            gzip_body=encoded.gzip_body,
            gzip_etag=encoded.gzip_etag,
        )

    @router.get("/models/count")
    def models_count(request: Request, response: Response) -> dict[str, dict[str, int]]:
        # Anonymous public catalogue data, readable by static exchange sites.
        response.headers["Access-Control-Allow-Origin"] = "*"
        return {"data": {"count": len(_public_model_shapes(request))}}

    @router.get("/models/picker")
    def models_picker(request: Request) -> Response:
        picker = _current_catalog_payload().picker
        return _cached_json_response(
            request,
            picker.body,
            picker.etag,
            gzip_body=picker.gzip_body,
            gzip_etag=picker.gzip_etag,
        )

    @router.get(
        "/models/{author}/{slug}/endpoints",
        openapi_extra={"responses": catalog_pricing_responses()},
    )
    def model_endpoints(
        author: str,
        slug: str,
        request: Request,
    ) -> dict[str, list[dict[str, Any]]]:
        model_id = canonical_router_model_id(f"{author}/{slug}")
        model = MODELS.get(model_id)
        if model is None:
            return {"data": []}
        prefs = provider_route_preferences(_provider_query_body(request))
        return {
            "data": [
                {
                    "name": PROVIDERS[listing_provider(endpoint)].name,
                    "provider_name": PROVIDERS[listing_provider(endpoint)].name,
                    "endpoint_id": endpoint.id,
                    "provider": listing_provider(endpoint),
                    "context_length": endpoint.effective_context_length(_model),
                    "pricing": _endpoint_pricing_payload(endpoint),
                    "usage_type": endpoint.usage_type,
                    "upstream_id": endpoint.upstream_id,
                    "quantization": endpoint_quantization(endpoint),
                    "prompt_price_microdollars_per_million_tokens": (
                        endpoint.prompt_price_microdollars_per_million_tokens
                    ),
                    "completion_price_microdollars_per_million_tokens": (
                        endpoint.completion_price_microdollars_per_million_tokens
                    ),
                    "supported_parameters": list(
                        union_supported_parameters(
                            endpoint.supported_parameters,
                            provider_extension_parameters(endpoint.provider),
                        )
                    ),
                    "trustedrouter": {
                        "capabilities": endpoint_capabilities(_model, endpoint),
                        "precision": endpoint_precision_metadata(endpoint),
                        "reasoning_modes": reasoning_modes(endpoint.provider, endpoint.model_id),
                        "attested_gateway": PROVIDERS[endpoint.provider].attested_gateway,
                        "stores_content": endpoint_stores_content(endpoint),
                        "provider_zero_data_retention": endpoint_zero_data_retention(endpoint),
                        "retention": endpoint_retention_metadata(endpoint),
                        "zero_data_retention_scope": endpoint_zero_data_retention_scope(endpoint),
                        "privacy_tier": endpoint_privacy_tier(endpoint),
                        "privacy_tier_label": PRIVACY_TIER_LABELS[endpoint_privacy_tier(endpoint)],
                        "provider_confidential_compute": endpoint_confidential_compute(endpoint),
                        "provider_e2ee": endpoint_e2ee(endpoint),
                        "provider_headquarters_country": PROVIDERS[
                            endpoint.provider
                        ].provider_headquarters_country,
                        "provider_us_based": (
                            PROVIDERS[endpoint.provider].provider_headquarters_country
                            == PROVIDER_JURISDICTION_US
                        ),
                        "provider_eu_focused": endpoint.provider in EU_FOCUSED_PROVIDER_ORDER,
                        "inference_location": inference_location_metadata(listing_provider(endpoint), endpoint.model_id),
                        # The remaining per-route facts from the list's
                        # trustedrouter.endpoints, which the default list omits.
                        "renewable_energy_inference": PROVIDERS[
                            endpoint.provider
                        ].renewable_energy_inference,
                        "energy_policy_url": PROVIDERS[endpoint.provider].energy_policy_url,
                        "request_price_microdollars": endpoint.request_price_microdollars,
                        "provider_policy": endpoint_provider_policy(endpoint),
                        "provider_policy_url": endpoint_provider_policy_url(endpoint),
                        "usage_type": endpoint.usage_type,
                        "prepaid_available": endpoint.usage_type == "Credits",
                        "byok_available": endpoint.usage_type == "BYOK",
                        **_openai_service_tier_metadata(
                            endpoint.provider,
                            endpoint.model_id,
                        ),
                        "pricing_schedule": provider_pricing_schedule(
                            endpoint.provider,
                            endpoint.model_id,
                        ),
                    },
                }
                for _model, endpoint in catalog_endpoint_candidates(model, prefs)
            ]
        }

    @router.get("/endpoints/zdr")
    def endpoints_zdr() -> dict[str, list[dict[str, Any]]]:
        return {
            "data": [
                {
                    "provider": provider.slug,
                    "provider_name": provider.name,
                    "data_collection": "deny",
                    "attested_gateway": provider.attested_gateway,
                    "stores_content": provider.stores_content,
                    "provider_zero_data_retention": provider.provider_zero_data_retention,
                    "prepaid_zero_data_retention": provider.prepaid_zero_data_retention,
                    "prepaid_zero_data_retention_effective_on": (
                        provider.prepaid_zero_data_retention_effective_on
                    ),
                    "zero_data_retention_scope": (
                        "trustedrouter_prepaid"
                        if provider.prepaid_zero_data_retention
                        else "provider"
                        if provider.provider_zero_data_retention is True
                        else None
                    ),
                    "provider_confidential_compute": provider.provider_confidential_compute,
                    "provider_e2ee": provider.provider_e2ee,
                    "provider_policy": provider.provider_policy,
                    "provider_policy_url": provider.provider_policy_url,
                }
                for provider in providers_for_display()
                if provider.provider_zero_data_retention is True
                or provider.prepaid_zero_data_retention
            ]
        }

    @router.get("/regions")
    def regions(settings: SettingsDep) -> dict[str, Any]:
        return {
            "data": region_payload(settings),
            "trustedrouter": {
                "multi_region_enabled": settings.multi_region_enabled,
                "primary_region": choose_region(settings),
            },
        }

    @router.get("/providers")
    def providers(response: Response) -> dict[str, list[dict[str, Any]]]:
        # No credentials are needed or allowed for cross-origin catalogue reads.
        response.headers["Access-Control-Allow-Origin"] = "*"
        return {
            "data": [provider_to_openrouter_shape(provider) for provider in providers_for_display()]
        }


def register_authenticated_catalog_routes(router: APIRouter) -> None:
    """Register catalog views that require a management principal.

    Keeping this route out of :func:`register_catalog_routes` lets the public
    service expose immutable catalog data without also mounting an auth-backed
    endpoint on the anonymous failure domain.
    """

    @router.get("/models/user")
    def models_user(
        _principal: ManagementPrincipal,
    ) -> dict[str, list[dict[str, Any]]]:
        return {"data": list(_current_catalog_payload().shapes)}
