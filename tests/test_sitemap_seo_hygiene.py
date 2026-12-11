from __future__ import annotations

from collections import defaultdict
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from defusedxml import ElementTree
from fastapi.testclient import TestClient

from trusted_router import dashboard
from trusted_router.config import Settings
from trusted_router.homepage import public_catalog_claim
from trusted_router.main import create_app
from trusted_router.seo_meta import seo_meta_description, seo_title


class _SeoParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.in_head = False
        self.in_title = False
        self.title_parts: list[str] = []
        self.canonical: str | None = None
        self.description: str | None = None
        self.robots: str | None = None
        self.images_without_alt = 0
        self.links: set[str] = set()

    @property
    def title(self) -> str:
        return " ".join("".join(self.title_parts).split())

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "head":
            self.in_head = True
        elif tag == "title" and self.in_head and not self.title_parts:
            self.in_title = True
        elif tag == "link" and self.in_head and values.get("rel") == "canonical":
            self.canonical = values.get("href")
        elif tag == "meta" and self.in_head:
            name = (values.get("name") or "").lower()
            if name == "description":
                self.description = values.get("content")
            elif name == "robots":
                self.robots = values.get("content")
        elif tag == "img" and not (values.get("alt") or "").strip():
            self.images_without_alt += 1
        elif tag == "a" and values.get("href"):
            self.links.add(values["href"] or "")

    def handle_endtag(self, tag: str) -> None:
        if tag == "title" and self.in_title:
            self.in_title = False
        elif tag == "head":
            self.in_head = False

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title_parts.append(data)


def _sitemap_urls(client: TestClient) -> list[str]:
    namespace = {"sitemap": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    child_paths = (
        "/sitemap-core.xml",
        "/sitemap-providers.xml",
        "/sitemap-models.xml",
        "/sitemap-comparisons.xml",
    )
    urls: list[str] = []
    for child_path in child_paths:
        response = client.get(child_path)
        assert response.status_code == 200
        root = ElementTree.fromstring(response.content)
        urls.extend(
            node.text for node in root.findall("sitemap:url/sitemap:loc", namespace) if node.text
        )
    return urls


def test_every_sitemap_page_has_clean_search_metadata(test_settings: Settings) -> None:
    settings = test_settings.model_copy(update={"rate_limit_enabled": False})
    client = TestClient(create_app(settings, init_observability=False))
    urls = _sitemap_urls(client)
    assert len(urls) >= 3_500
    assert len(urls) == len(set(urls))
    sitemap_paths = {urlsplit(url).path for url in urls}

    issues: list[str] = []
    link_sources: dict[str, set[str]] = defaultdict(set)
    for url in urls:
        split = urlsplit(url)
        path = split.path + (f"?{split.query}" if split.query else "")
        response = client.get(path, follow_redirects=False)
        if response.status_code != 200:
            issues.append(f"{path}: status {response.status_code}")
            continue
        if "text/html" not in response.headers.get("content-type", ""):
            continue

        parser = _SeoParser()
        parser.feed(response.text)
        if parser.robots and "noindex" in parser.robots.lower():
            issues.append(f"{path}: noindex page is listed in sitemap")
        if parser.canonical != url:
            issues.append(f"{path}: canonical {parser.canonical!r} != {url!r}")
        # 60 characters is a display budget, not a limit on model identity.
        # Long comparisons must contain precisely the two complete names,
        # without boilerplate; every other page keeps the normal budget.
        comparison_prefix = "/compare/models/"
        if path.startswith(comparison_prefix) and "/vs/" in path:
            left_id, right_id = path[len(comparison_prefix):].split("/vs/", 1)
            # Featured pairs keep each publisher in the heading and title.
            if left_id in dashboard.MODELS and right_id in dashboard.MODELS:
                left_name, right_name = dashboard._comparison_heading_names(
                    dashboard.MODELS[left_id], dashboard.MODELS[right_id],
                )
            else:
                left_name, right_name = (mid.split("/", 1)[1] for mid in (left_id, right_id))
            identity = " ".join(f"{left_name} vs {right_name}".split())
            if not parser.title.startswith(identity):
                issues.append(f"{path}: comparison title lost model identity")
            if len(parser.title) > 60 and parser.title != identity:
                issues.append(f"{path}: long comparison title contains boilerplate")
        elif path.startswith("/models/") and path.endswith("/performance"):
            model_id = path[len("/models/"):-len("/performance")]
            expected = f"{dashboard.MODELS[model_id].name} speed by provider: tokens/sec and latency | TrustedRouter"
            if parser.title != " ".join(expected.split()):
                issues.append(f"{path}: performance title lost model identity or comparison terms")
        elif not parser.title or len(parser.title) > 60:
            issues.append(f"{path}: title length {len(parser.title)}")
        description_length = len(parser.description or "")
        if path == "/":
            # The homepage deliberately shares the approved, shorter hero copy.
            # Require that exact copy rather than padding it to the generated-page minimum.
            expected_description = (
                f"Browse {public_catalog_claim()} with one OpenAI-compatible API. "
                "Choose an end-to-end encrypted route to run confidentially."
            )
            if parser.description != expected_description:
                issues.append(f"{path}: description does not match the approved hero copy")
        elif not 120 <= description_length <= 160:
            issues.append(f"{path}: description length {description_length}")
        if parser.images_without_alt:
            issues.append(f"{path}: {parser.images_without_alt} images have empty alt text")

        for href in parser.links:
            target = urlsplit(urljoin(url, href))
            if target.hostname == settings.trusted_domain and not target.fragment:
                target_path = target.path + (f"?{target.query}" if target.query else "")
                link_sources[target_path].add(path)

    linked_redirects: list[str] = []
    for target_path, sources in sorted(link_sources.items()):
        if target_path in sitemap_paths:
            continue
        response = client.get(target_path, follow_redirects=False)
        location = response.headers.get("location", "")
        if 300 <= response.status_code < 400 and location.startswith("/?reason=signin"):
            # The homepage's API-key calls to action link into the signed-in
            # console; anonymous requests are sent to the sign-in dialog on
            # purpose, so that is the auth gate, not a stale internal link.
            continue
        if 300 <= response.status_code < 400:
            linked_redirects.append(
                f"{target_path}: {response.status_code} -> "
                f"{response.headers.get('location')!r}, linked from {sorted(sources)[:3]}"
            )

    assert not issues, "\n".join(issues[:100])
    assert not linked_redirects, "\n".join(linked_redirects[:100])


def test_seo_metadata_helpers_bound_generated_text() -> None:
    assert seo_title("Models | TrustedRouter") == "Models | TrustedRouter"
    assert seo_title("Security") == "Security | TrustedRouter"
    assert seo_title("TrustedRouter MCP Server") == "TrustedRouter MCP Server"
    assert seo_title("TrustedRouter MCP Server | TrustedRouter") == "TrustedRouter MCP Server"
    assert seo_title("Confidential Computing for LLMs — TrustedRouter") == (
        "Confidential Computing for LLMs — TrustedRouter"
    )
    assert seo_title("A" * 80).endswith("...")
    assert len(seo_title("A" * 80)) == 60
    assert seo_meta_description("Repeated words " * 20).endswith("...")
    assert len(seo_meta_description("Repeated words " * 20)) <= 160


def test_all_published_docs_are_in_core_sitemap(client: TestClient) -> None:
    root = ElementTree.fromstring(client.get("/sitemap-core.xml").content)
    namespace = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    locations = [node.text for node in root.findall("s:url/s:loc", namespace)]
    assert len(locations) == len(set(locations))
    assert {urlsplit(url).netloc for url in locations if url} == {"trustedrouter.com"}
    sitemap_paths = {urlsplit(url).path for url in locations if url}
    expected_docs = {
        f"/{slug}" for slug in dashboard.PUBLIC_PAGES
        if slug == "docs" or slug.startswith("docs/")
    }
    assert "/docs/notify" in expected_docs
    assert expected_docs <= sitemap_paths
    assert {"/docs/llms.txt", "/docs/llms-full.txt", "/api/reference"} <= sitemap_paths

    # Also inspect registered routes: a custom docs handler outside PUBLIC_PAGES
    # must not silently introduce an indexable guide absent from the sitemap.
    route_paths = {
        route.path.rstrip("/") for route in client.app.routes
        if hasattr(route, "path") and "{" not in route.path
        and (route.path == "/docs" or route.path.startswith("/docs/"))
    }
    for path in sorted(route_paths):
        response = client.get(path, headers={"accept": "text/html"}, follow_redirects=False)
        if response.is_redirect:
            assert path not in sitemap_paths
            continue
        assert response.status_code == 200, path
        if "text/html" not in response.headers.get("content-type", ""):
            continue
        page = _SeoParser()
        page.feed(response.text)
        if page.robots and "noindex" in page.robots.lower():
            assert path not in sitemap_paths
            continue
        assert page.canonical == f"https://trustedrouter.com{path}", path
        assert path in sitemap_paths, f"Published docs route missing from sitemap: {path}"


def test_new_docs_are_included_without_a_second_sitemap_registration(
    test_settings: Settings, monkeypatch,
) -> None:
    monkeypatch.setitem(dashboard.PUBLIC_PAGES, "docs/new-guide", dashboard.PUBLIC_PAGES["docs"])
    sitemap = dashboard.sitemap_core_xml(test_settings)
    assert sitemap.count("<loc>https://trustedrouter.com/docs/new-guide</loc>") == 1
