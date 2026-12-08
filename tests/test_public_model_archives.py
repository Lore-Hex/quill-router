import pytest
from fastapi.testclient import TestClient

from trusted_router.catalog import MODELS


def test_removed_model_history_and_retired_pricing(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    old = "inception/mercury-2.5"
    monkeypatch.delitem(MODELS, old, raising=False)
    path = f"/models/{old}"
    page = client.get(path)
    assert page.status_code == 200
    assert f'rel="canonical" href="https://trustedrouter.com{path}"' in page.text
    assert "catalog recorded a route removal" in page.text
    assert "inception" in page.text
    assert f"/v1/models/changes?model={old}" in page.text
    response = client.head(path + "/pricing", follow_redirects=False)
    assert response.status_code == 301
    assert response.headers["location"] == path


def test_archived_comparison_requires_reviewed_partner(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    old = "qwen/qwen3-max"
    monkeypatch.delitem(MODELS, old, raising=False)
    other = "openai/gpt-oss-120b"
    path = f"/compare/models/{other}/vs/{old}"
    page = client.get(path)
    assert page.status_code == 200
    assert f'rel="canonical" href="https://trustedrouter.com{path}"' in page.text
    assert old in page.text and other in page.text
    response = client.get(f"/compare/models/{old}/vs/{other}", follow_redirects=False)
    assert response.headers["location"] == path
    assert client.get(f"/compare/models/{old}/vs/unknown/model").status_code == 404
    assert client.get("/models/trustedrouter/fortanix-test/performance").status_code == 404


@pytest.mark.parametrize(("old", "new"), [
    ("/blog/models-we-have-not-verified", "/blog/you-are-a-model-provider"),
    ("/blog/sign-in-with-trustedrouter-slopnazi", "/blog/sign-in-with-trustedrouter"),
])
def test_renamed_blog_post_redirects_to_article(client: TestClient, old: str, new: str) -> None:
    response = client.get(old, follow_redirects=False)
    assert response.status_code == 301
    assert response.headers["location"] == new
    assert client.get(new).status_code == 200


def test_documented_delisting_and_live_model_precedence(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import replace

    from trusted_router.public_model_history import model_history

    model_id = "amd/llama-3.3-70b-instruct-fp8-kv"
    monkeypatch.delitem(MODELS, model_id, raising=False)
    archive = model_history(model_id)
    assert archive and archive.providers == ("makora",)
    assert archive.removed == "2026-07-21"
    assert f"<loc>https://trustedrouter.com/models/{model_id}</loc>" in client.get("/sitemap-models.xml").text
    monkeypatch.setitem(MODELS, model_id, replace(MODELS["openai/gpt-oss-120b"], id=model_id))
    assert model_history(model_id) is None
