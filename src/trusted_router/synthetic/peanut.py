"""Bridge the public Hixtube pin to the one attested gateway-local Credits route."""

from typing import Any

from trusted_router.catalog import MODEL_ENDPOINTS, MODELS
from trusted_router.catalog_data import PRIVACY_TIER_TRUSTED
from trusted_router.catalog_privacy import endpoint_meets_privacy_requirement
from trusted_router.gateway_confidential_routes import local_peanut_endpoint
from trusted_router.provider_contracts import (
    EXPLICIT_GATEWAY_REGIONS_BY_PROVIDER_MODEL,
    PEANUT_ENDPOINT,
    PEANUT_ID,
)

ROUTE = ("hixtube", PEANUT_ID)
GATEWAY = "https://api.trustedrouter.com/v1"


def include_local_route(pool: dict[str, list[str]]) -> None:
    # Monitor selection only. Do not admit other router aliases, change the
    # price-refresh hold inventory, add extra turns, or pre-assign a rank.
    endpoint = MODEL_ENDPOINTS.get(PEANUT_ENDPOINT)
    model = MODELS.get(PEANUT_ID)
    if (endpoint is not None and model is not None and model.supports_chat
            and not model.internal_only and not model.hidden_public_metadata
            and local_peanut_endpoint(endpoint) and endpoint.catalog_is_current()
            and endpoint_meets_privacy_requirement(endpoint, PRIVACY_TIER_TRUSTED)):
        models = pool.setdefault("hixtube", [])
        if PEANUT_ID not in models:
            models.append(PEANUT_ID)


def exclude_local_route(pool: dict[str, list[str]]) -> None:
    models = pool.get("hixtube")
    if models and PEANUT_ID in models:
        models.remove(PEANUT_ID)
        if not models:
            del pool["hixtube"]


def configure(body: dict[str, Any]) -> None:
    body["provider"] = {"only": ["hixtube"], "allow_fallbacks": False,
                        "usage": "credits", "min_privacy": "trusted", "data_collection": "deny"}
    body["stream_options"] = {"include_usage": True}
    body.pop("temperature", None)
    body["max_tokens"] = min(body["max_tokens"], MODEL_ENDPOINTS[PEANUT_ENDPOINT].max_completion_tokens or 1024)


class Receipt:
    """Check routing and final token counts without retaining any response text."""

    def __init__(self) -> None:
        self.seen: set[str] = set()
        self.invalid = False
        self.done = False
        self.region: str | None = None
        self.tokens: tuple[int, int] | None = None

    def observe(self, payload: dict[str, Any]) -> None:
        if self.done or payload.get("model", PEANUT_ID) != PEANUT_ID:
            self.invalid = True
        usage = payload.get("usage")
        if not isinstance(usage, dict):
            return
        if usage.get("usage_estimated"):
            self.invalid = True
        if "prompt_tokens" in usage or "completion_tokens" in usage:
            prompt, output = usage.get("prompt_tokens"), usage.get("completion_tokens")
            if (type(prompt) is not int or type(output) is not int
                    or prompt <= 0 or not 0 < output <= 1024 or prompt + output > 2048
                    or self.tokens is not None and self.tokens != (prompt, output)):
                self.invalid = True
            else:
                self.tokens = prompt, output
        route = usage.get("provider_usage")
        if not isinstance(route, dict):
            return
        for field, expected in _EXPECTED.items():
            if field in route:
                self.seen.add(field)
                if type(route[field]) is not type(expected) or route[field] != expected:
                    self.invalid = True
        if "gateway_region" in route:
            region = route["gateway_region"]
            if (not isinstance(region, str) or region not in _REGIONS
                    or self.region is not None and self.region != region):
                self.invalid = True
            else:
                self.region = region

    def matches(self, provider: str, model: str, finish_reason: str | None) -> bool:
        return (self.done and not self.invalid and self.region is not None
                and self.tokens is not None and finish_reason in {"stop", "length"}
                and self.seen == _EXPECTED.keys() and provider in {"trustedrouter", "hixtube"}
                and model == PEANUT_ID)


_REGIONS = EXPLICIT_GATEWAY_REGIONS_BY_PROVIDER_MODEL["trustedrouter", PEANUT_ID]
_EXPECTED: dict[str, object] = {
    "selected_model": PEANUT_ID, "selected_provider": "trustedrouter", "selected_endpoint": PEANUT_ENDPOINT,
    "upstream_attempt_count": 1, "fallback_candidate_count": 1, "fallback_attempt_count": 0,
}
