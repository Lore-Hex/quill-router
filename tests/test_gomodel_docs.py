from __future__ import annotations

import json

from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from tests.test_catalog_count_claims import invalid_rendered_claims

PATH = "/docs/gomodel"


def test_gomodel_guide_renders_and_is_discoverable(client: TestClient) -> None:
    response = client.get(PATH)
    assert response.status_code == 200
    assert client.get(PATH + "/").status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")
    assert soup.find("link", rel="canonical")["href"] == f"https://trustedrouter.com{PATH}"
    assert len(soup.find_all("h1")) == 1
    assert soup.find("time", datetime="2026-12-03")
    assert not invalid_rendered_claims(response.text)
    assert f"<loc>https://trustedrouter.com{PATH}</loc>" in client.get("/sitemap-core.xml").text
    for index in ("/llms.txt", "/llms-full.txt", "/docs/llms.txt", "/docs/llms-full.txt"):
        assert PATH in client.get(index).text
    assert f'href="{PATH}"' in client.get("/docs/agent-setup").text
    graphs = [json.loads(script.string) for script in soup.select('script[type="application/ld+json"]')]
    faqs = [node for graph in graphs for node in graph["@graph"] if node["@type"] == "FAQPage"]
    assert faqs and len(faqs[0]["mainEntity"]) > 1


def test_gomodel_guide_names_only_live_routing_pools(client: TestClient) -> None:
    soup = BeautifulSoup(client.get(PATH).text, "html.parser")
    catalog = {model["id"] for model in client.get("/v1/models").json()["data"]}
    table_ids = [code.get_text() for code in soup.select(".content-document table code")]
    assert table_ids
    for model_id in table_ids:
        assert model_id in catalog
    assert "trustedrouter/free" not in soup.get_text()
