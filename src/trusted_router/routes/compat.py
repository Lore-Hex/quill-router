from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse, Response

from trusted_router.errors import error_response, not_supported
from trusted_router.rerank_public import RERANK_OPENAPI
from trusted_router.routes.catalog import public_video_models


def register_compat_stub_routes(router: APIRouter) -> None:
    @router.post("/audio/transcriptions")
    def audio_transcriptions() -> JSONResponse:
        return not_supported()

    @router.get("/private/models/{author}/{slug}")
    def private_model(author: str, slug: str) -> JSONResponse:
        _ = (author, slug)
        return error_response(
            404, "Private models are not supported", "private_models_not_supported"
        )

    @router.get("/private/models/{author}/{slug}/endpoints")
    def private_model_endpoints(author: str, slug: str) -> JSONResponse:
        _ = (author, slug)
        return error_response(
            404, "Private models are not supported", "private_models_not_supported"
        )

    _add_guardrail_stubs(router)
    _add_current_openrouter_stubs(router)


def register_gateway_compat_stub_routes(router: APIRouter) -> None:
    """Control-plane stubs for media operations implemented by the gateway."""

    @router.post("/rerank", openapi_extra=RERANK_OPENAPI)
    def rerank() -> JSONResponse:
        return not_supported()

    @router.post(
        "/tools/fetch",
        openapi_extra={
            "summary": "Fetch a web page as Markdown",
            "description": "Standalone DeepSeek-compatible Fetch on the attested API origin. Only successful nonempty results are billed per request. Credits only; not ZDR or confidential. X-Usage-Cost reports USD and X-Generation-Id identifies billing metadata. Idempotency replays return 409 because page contents are not retained.",
            "requestBody": {"required": True, "content": {"application/json": {"schema": {
                "type": "object", "required": ["url"], "additionalProperties": False,
                "properties": {
                    "url": {"type": "string", "format": "uri", "maxLength": 8192},
                    "model": {"type": "string", "enum": ["deepseek/fetch"], "default": "deepseek/fetch"},
                    "provider": {"type": "object"},
                },
            }}}},
            "responses": {"200": {"description": "Fetched page", "content": {"application/json": {"schema": {
                "type": "object", "required": ["title", "content"],
                "properties": {"title": {"type": "string"}, "content": {"type": "string"}},
            }}}}},
        },
    )
    def tools_fetch() -> JSONResponse:
        return not_supported()

    @router.post(
        "/audio/speech",
        response_class=Response,
        openapi_extra={
            "summary": "Generate speech",
            "description": "Text-to-speech on the attested API origin. Billing uses characters or reported tokens according to the model. Returns raw audio, not JSON. Discover voices and prices with /models?output_modalities=speech. Audio is buffered and settled before delivery; not incremental synthesis streaming. Idempotency replays return 409 because audio is not stored.",
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["model", "input", "voice"],
                            "additionalProperties": False,
                            "properties": {
                                "model": {"type": "string", "example": "x-ai/grok-voice-tts-1.0"},
                                "input": {"type": "string", "minLength": 1, "maxLength": 60000},
                                "voice": {"type": "string", "example": "eve"},
                                "response_format": {
                                    "type": "string",
                                    "enum": ["mp3", "pcm", "wav"],
                                    "default": "pcm",
                                },
                                "speed": {"type": "number", "default": 1},
                                "provider": {"type": "object"},
                                "metadata": {"type": "object"},
                                "user": {"type": "string"},
                                "session_id": {"type": "string"},
                                "tags": {"type": "object"},
                            },
                        }
                    }
                },
            },
            "responses": {
                "200": {
                    "description": "Raw audio; X-Generation-Id identifies billing metadata and X-Usage-Cost is the USD charge.",
                    "content": {
                        "audio/mpeg": {"schema": {"type": "string", "format": "binary"}},
                        "audio/pcm": {"schema": {"type": "string", "format": "binary"}},
                        "audio/wav": {"schema": {"type": "string", "format": "binary"}},
                    },
                }
            },
        },
    )
    def audio_speech() -> JSONResponse:
        return not_supported()

    @router.post("/videos")
    def videos() -> JSONResponse:
        return not_supported()

    @router.get("/videos/models")
    def video_models() -> JSONResponse:
        return JSONResponse(public_video_models())

    @router.get("/videos/{jobId}")
    def video_status(jobId: str) -> JSONResponse:  # noqa: N803
        _ = jobId
        return not_supported()

    @router.get("/videos/{jobId}/content")
    def video_content(jobId: str) -> JSONResponse:  # noqa: N803
        _ = jobId
        return not_supported()

    @router.post("/images")
    def stub() -> JSONResponse:
        return not_supported()


def register_versioned_compat_stub_routes(router: APIRouter) -> None:
    """Stubs whose unprefixed spelling is already a public HTML page."""

    def stub() -> JSONResponse:
        return not_supported()

    # GET /benchmarks is the public benchmark report hub. OpenRouter's API
    # compatibility stub therefore exists only as GET /v1/benchmarks; mounting
    # it unprefixed on the control service creates ambiguous LB ownership.
    router.add_api_route("/benchmarks", stub, methods=["GET"])


def _add_guardrail_stubs(router: APIRouter) -> None:
    def stub() -> JSONResponse:
        return not_supported()

    router.add_api_route("/guardrails", stub, methods=["GET"])
    router.add_api_route("/guardrails", stub, methods=["POST"])
    router.add_api_route("/guardrails/assignments/keys", stub, methods=["GET"])
    router.add_api_route("/guardrails/assignments/members", stub, methods=["GET"])
    router.add_api_route("/guardrails/{id}", stub, methods=["GET"])
    router.add_api_route("/guardrails/{id}", stub, methods=["PATCH"])
    router.add_api_route("/guardrails/{id}", stub, methods=["DELETE"])
    router.add_api_route("/guardrails/{id}/assignments/keys", stub, methods=["GET"])
    router.add_api_route("/guardrails/{id}/assignments/keys", stub, methods=["POST"])
    router.add_api_route("/guardrails/{id}/assignments/keys/remove", stub, methods=["POST"])
    router.add_api_route("/guardrails/{id}/assignments/members", stub, methods=["GET"])
    router.add_api_route("/guardrails/{id}/assignments/members", stub, methods=["POST"])
    router.add_api_route("/guardrails/{id}/assignments/members/remove", stub, methods=["POST"])


def _add_current_openrouter_stubs(router: APIRouter) -> None:
    def stub() -> JSONResponse:
        return not_supported()

    routes = (
        ("/analytics/meta", "GET"),
        ("/analytics/query", "POST"),
        # Adding members by email created an account and a personal
        # workspace for any address, unverified. Not offered.
        ("/workspaces/{id}/members/add", "POST"),
        ("/byok", "GET"),
        ("/byok", "POST"),
        ("/byok/{id}", "DELETE"),
        ("/byok/{id}", "GET"),
        ("/byok/{id}", "PATCH"),
        ("/classifications/task", "GET"),
        ("/datasets/app-rankings", "GET"),
        ("/datasets/rankings-daily", "GET"),
        ("/files", "GET"),
        ("/files", "POST"),
        ("/files/{file_id}", "DELETE"),
        ("/files/{file_id}", "GET"),
        ("/files/{file_id}/content", "GET"),
        ("/generation/feedback", "POST"),
        ("/model/{author}/{slug}", "GET"),
        ("/observability/destinations", "GET"),
        ("/observability/destinations", "POST"),
        ("/observability/destinations/{id}", "DELETE"),
        ("/observability/destinations/{id}", "GET"),
        ("/observability/destinations/{id}", "PATCH"),
        ("/presets", "GET"),
        ("/presets/{slug}", "GET"),
        ("/presets/{slug}/chat/completions", "POST"),
        ("/presets/{slug}/messages", "POST"),
        ("/presets/{slug}/responses", "POST"),
        ("/presets/{slug}/versions", "GET"),
        ("/presets/{slug}/versions/{version}", "GET"),
        ("/scim/group-mappings", "GET"),
        ("/scim/group-mappings", "POST"),
        ("/scim/group-mappings/{id}", "DELETE"),
        ("/scim/group-mappings/{id}", "GET"),
        ("/scim/group-mappings/{id}", "PATCH"),
        ("/scim/groups", "GET"),
        ("/workspaces/{id}/budgets", "GET"),
        ("/workspaces/{id}/budgets/{interval}", "DELETE"),
        ("/workspaces/{id}/budgets/{interval}", "PUT"),
        ("/workspaces/{id}/members", "GET"),
    )
    for path, method in routes:
        metadata = {}
        if path.startswith("/byok"):
            metadata = {
                "summary": "Unsupported BYOK compatibility endpoint",
                "description": (
                    "This compatibility endpoint returns 501 and does not manage keys. "
                    "Use /v1/byok/providers and /v1/byok/providers/{provider} on "
                    "https://trustedrouter.com instead. See https://trustedrouter.com/docs/byok."
                ),
            }
        elif path.startswith("/workspaces/"):
            metadata = {
                "summary": "Unsupported workspace compatibility endpoint",
                "description": "This compatibility endpoint returns 501; it does not manage workspace budgets or members.",
            }
        router.add_api_route(path, stub, methods=[method], openapi_extra=metadata)
