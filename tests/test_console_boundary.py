"""Console-wide browser protections must also apply to future routes."""
import json

import pytest
from fastapi import Request, Response
from fastapi.testclient import TestClient

from trusted_router.config import Settings
from trusted_router.dashboard import _json_ld_graph
from trusted_router.domains import safe_next_path, same_control_origin
from trusted_router.routes.console._shared import safe_console_next


def test_console_boundary_precedes_handler_and_protects_every_response(client: TestClient) -> None:
    calls = []

    @client.app.post("/console/boundary-test")
    def mutate() -> Response:
        calls.append(1)
        return Response(headers={"Cache-Control": "public"})

    path = "/console/boundary-test"
    origin = "http://testserver"
    for headers in (
        {}, {"Origin": "null"}, {"Origin": "https://other.example"},
        {"Origin": origin, "Sec-Fetch-Site": "cross-site"},
        [("Origin", origin), ("Origin", origin)],
    ):
        rejected = client.post(path, headers=headers)
        assert rejected.status_code == 403
        assert rejected.headers["cache-control"] == "private, no-store"
    assert calls == []
    accepted = client.post(path, headers={"Origin": origin, "Sec-Fetch-Site": "same-origin"})
    assert calls == [1]
    for response in (
        accepted, client.get("/console", follow_redirects=False),
        client.get("/console/api-keys", follow_redirects=False), client.get("/console/missing-page"),
    ):
        assert response.headers["cache-control"] == "private, no-store"


def test_production_only_accepts_the_current_apex_or_alias(test_settings: Settings) -> None:
    settings = test_settings.model_copy(update={"environment": "production"})
    for host, origin, expected in (
        ("trustedrouter.com", "https://trustedrouter.com", True),
        ("trustedrouter.com:443", "https://trustedrouter.com", True),
        ("trustedrouter.com", "https://trustedrouter.com:443", True),
        ("trustedrouter.com:80", "https://trustedrouter.com", False),
        ("trustedrouter.com:443", "https://allyrouter.com", False),
        ("allyrouter.com", "https://allyrouter.com", True),
        ("allyrouter.com", "https://trustedrouter.com", False),
        ("other.example", "https://other.example", False),
        ("trustedrouter.com", "https://trustedrouter.com:8888", False),
    ):
        request = Request({"type": "http", "headers": [(b"host", host.encode()), (b"origin", origin.encode())]})
        assert same_control_origin(request, settings) is expected


def test_json_ld_preserves_text_but_never_emits_markup(test_settings: Settings) -> None:
    text = "A </script> B"
    graph = _json_ld_graph(test_settings, {"name": text})
    assert "<" not in graph
    assert json.loads(graph)["@graph"][0]["name"] == text


@pytest.mark.parametrize("target", [
    "//other.example", "/console/..//other.example", "/console/%2E./home",
    "/console/%5cother", "/console/line\nbreak", "/%252fother",
])
def test_signin_and_console_reject_unstable_targets(target: str) -> None:
    assert safe_next_path(target) is None
    assert safe_console_next(target) == "/console/api-keys"


def test_callback_in_query_is_not_part_of_the_redirect_path() -> None:
    target = "/auth?redirect_uri=https%3A%2F%2Fexample.org%2Fcallback"
    assert safe_next_path(target) == target
    assert safe_console_next(target) == "/console/api-keys"
