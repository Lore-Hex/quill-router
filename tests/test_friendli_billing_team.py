import httpx
import pytest

from scripts.pricing.providers import friendli


@pytest.mark.parametrize(("credential", "token", "team"), [
    ("", None, None),
    ("example", "Bearer example", None),
    ('{"api_key":"example","team_id":"team_A-1"}', "Bearer example", "team_A-1"),
])
def test_catalog_billing_headers(
    monkeypatch: pytest.MonkeyPatch, credential: str, token: str | None, team: str | None,
) -> None:
    monkeypatch.setenv("FRIENDLI_API_KEY", credential)
    calls = []

    def serve(request: httpx.Request) -> httpx.Response:
        calls.append(request.url)
        assert request.headers.get("Authorization") == token
        assert request.headers.get("X-Friendli-Team") == team
        return httpx.Response(302, headers={"Location": "https://example.org/elsewhere"})

    monkeypatch.setattr(friendli.httpx, "HTTPTransport", lambda **_: httpx.MockTransport(serve))
    monkeypatch.setattr(friendli, "_DISCOVERED_MANIFEST_ROWS", {})
    with pytest.raises(httpx.HTTPStatusError):
        friendli.fetch()
    assert calls == [httpx.URL(friendli.URL)]


@pytest.mark.parametrize("bad", [
    '{"api_key":"example"', '{"api_key":"example"}', '{"api_key":"example","team_id":"bad team"}',
    '{"api_key":null,"team_id":"team"}',
])
def test_bad_credentials_fail_before_io(monkeypatch: pytest.MonkeyPatch, bad: str) -> None:
    monkeypatch.setenv("FRIENDLI_API_KEY", bad)
    with pytest.raises(ValueError, match="Invalid Friendli") as err:
        friendli._catalog_headers()
    assert "example" not in str(err.value)
