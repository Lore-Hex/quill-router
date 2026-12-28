from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from trusted_router.content.blog import BLOG_POSTS_BY_SLUG


def test_research_guides_are_discoverable(client: TestClient) -> None:
    paths = {
        "/blog/claude-alternatives-biology-research",
        "/blog/ai-pubmed-abstract-screening",
        "/blog/claude-alternatives-llm-research",
    }
    archive = client.get("/blog").text
    sitemap = client.get("/sitemap-core.xml").text
    sources = "".join(
        BLOG_POSTS_BY_SLUG[slug].body_html
        for slug in ("keep-doing-biology-with-prometheus", "the-models-that-say-no")
    )
    for path in paths:
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 200
        page = BeautifulSoup(response.text, "html.parser")
        canonical = page.select_one('link[rel="canonical"]')["href"]
        assert canonical.endswith(path) and f"<loc>{canonical}</loc>" in sitemap
        assert f'href="{path}"' in archive and f'href="{path}"' in sources
        assert page.select_one("article blockquote")
        assert paths - {path} <= {a["href"] for a in page.select("article a[href]")}
