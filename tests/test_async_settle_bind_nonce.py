"""Fresh async authorize must carry every identity the enclave binds."""
from __future__ import annotations

from typing import NamedTuple

import pytest

from tests.test_async_settle_admission import request
from tests.test_async_settle_ticket import runtime, settings
from tests.test_gateway_authorize_spanner_operations import _seed_typed_gateway_store
from trusted_router.routes.internal import gateway
from trusted_router.schemas import GatewayAuthorizeRequest


class Shape(NamedTuple):
    provider: str
    model: str
    route_type: str
    stream: bool

    @property
    def name(self) -> str:
        route = "chat" if self.route_type == "chat.completions" else "responses"
        return f"{self.provider}_{route}_{'stream' if self.stream else 'buffered'}"

    def authorize(self, key_hash: str) -> GatewayAuthorizeRequest:
        """The request as the enclave normalizes it: the model and provider are
        routing inputs, the rest are the ordinary requested parameters."""
        return GatewayAuthorizeRequest(
            api_key_hash=key_hash, model=self.model,
            provider={"only": [self.provider], "allow_fallbacks": False},
            requested_parameters=["max_tokens"], max_output_tokens=8, estimated_input_tokens=10,
            stream=self.stream, route_type=self.route_type,
            invocation_nonce="probe-eligibility", idempotency_key=self.name,
        )


SHAPES = [Shape(provider, model, route_type, stream)
          for provider, model in (("openai", "openai/gpt-4.1-mini"), ("anthropic", "anthropic/claude-haiku-4.5"))
          for route_type in ("chat.completions", "responses") for stream in (False, True)]


@pytest.mark.catalog_as_built
@pytest.mark.parametrize("shape", SHAPES, ids=lambda shape: shape.name)
@pytest.mark.parametrize("negotiate", [False, True])
def test_fresh_async_response_echoes_bound_nonce(shape: Shape, negotiate: bool) -> None:
    _, _, key = _seed_typed_gateway_store()
    req = request(runtime())
    if not negotiate:
        req.scope["headers"] = []
    body = shape.authorize(key.hash)
    data = gateway._authorize_gateway_sync(req, body, settings())["data"]
    assert not data["idempotent_replay"]
    if negotiate:
        assert data["async_eligible"] is True
        assert data.get("invocation_nonce") == body.invocation_nonce
    else:
        assert "invocation_nonce" not in data
