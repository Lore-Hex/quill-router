import importlib.util
import re
from datetime import date
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from trusted_router.notes_redirects import NOTE_REDIRECTS


@pytest.mark.parametrize(
    ("path", "filename", "media"),
    [
        ("/notes", "index.html", "text/html"),
        ("/notes/first-note", "first-note/index.html", "text/html"),
        ("/sitemap-notes.xml", "sitemap.xml", "application/xml"),
    ],
)
def test_notes_served_from_published_output(client: TestClient, monkeypatch, path, filename, media):
    def fetch(url, **kwargs):
        assert url == f"https://raw.githubusercontent.com/Lore-Hex/quill-router/published-notes/{filename}"
        return httpx.Response(200, content=b"published", request=httpx.Request("GET", url))

    monkeypatch.setattr("trusted_router.routes.notes.httpx.get", fetch)
    response = client.get(path)
    assert response.content == b"published"
    assert response.headers["content-type"].startswith(media)
    assert client.head(path).content == b""


def test_sitemap_index_lists_notes(client: TestClient):
    assert "<loc>https://trustedrouter.com/sitemap-notes.xml</loc>" in client.get("/sitemap.xml").text


def _load_notes_builder():
    path = Path(__file__).resolve().parents[1] / "scripts/notes/build.py"
    spec = importlib.util.spec_from_file_location("notes_build", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_notes_sitemap_never_lists_a_redirect_route(client: TestClient, monkeypatch, tmp_path):
    builder = _load_notes_builder()
    assert builder.REDIRECTED_SLUGS == set(NOTE_REDIRECTS)
    posts = tmp_path / "posts"
    posts.mkdir()
    for slug in ["first-note", *NOTE_REDIRECTS]:
        (posts / f"{slug}.md").write_text(
            f"---\ntitle: {slug}\ndescription: about {slug}\ndate: 2026-01-01\ndraft: false\n---\n"
            + "Body.\n"
        )
    out = tmp_path / "dist"
    builder.build(posts, out, date(2026, 11, 29))

    locs = re.findall(r"<loc>([^<]+)</loc>", (out / "sitemap.xml").read_text())
    paths = [loc.removeprefix("https://trustedrouter.com") for loc in locs]
    assert "/notes/first-note" in paths

    def fetch(url, **kwargs):
        return httpx.Response(200, content=b"published", request=httpx.Request("GET", url))

    monkeypatch.setattr("trusted_router.routes.notes.httpx.get", fetch)
    for path in paths:
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 200, f"sitemap lists {path}, which answers {response.status_code}"
    for slug in NOTE_REDIRECTS:
        assert client.get(f"/notes/{slug}", follow_redirects=False).status_code == 308
        assert not (out / slug).exists()
        assert f"/notes/{slug}" not in (out / "index.html").read_text()


def test_notice_landing_page_and_original_ad_url(client: TestClient):
    response = client.get("/notes/openrouter-minimax-prompt-notice?gclid=test", follow_redirects=False)
    assert response.status_code == 308
    assert response.headers["location"] == "/openrouter?gclid=test"
    page = client.get(response.headers["location"])
    assert page.status_code == 200
    assert '<link rel="canonical" href="https://trustedrouter.com/openrouter">' in page.text
    assert 'id="switch"' in page.text


def test_notes_are_indexable_unless_front_matter_opts_out(tmp_path):
    builder = _load_notes_builder()
    posts = tmp_path / "posts"
    posts.mkdir()
    long_body = "Word " * 500
    notes = {
        "long-note": ("2026-11-02", long_body, ""),
        "short-note": ("2026-11-03", "A short answer.", ""),
        "glm-5-4-api-quickstart": ("2026-11-04", "Call z-ai/glm-5.4.", ""),
        "local-llm-gguf": ("2026-11-05", long_body, ""),
        "local-llm-batch-jobs": ("2026-11-05", long_body, ""),
        "local-llm-model-license": ("2026-11-06", "Data.", "indexable: true\nupdated: 2026-11-20\n"),
        "long-but-dropped": ("2026-11-07", long_body, "indexable: false\n"),
    }
    for slug, (day, body, extra) in notes.items():
        (posts / f"{slug}.md").write_text(
            f"---\ntitle: {slug}\ndescription: about {slug}\ndate: {day}\ndraft: false\n{extra}---\n{body}\n"
        )
    out = tmp_path / "dist"
    builder.build(posts, out, date(2026, 11, 29))

    sitemap = (out / "sitemap.xml").read_text()
    entries = dict(re.findall(r"<loc>https://trustedrouter.com([^<]+)</loc>(?:<lastmod>([^<]+)</lastmod>)?", sitemap))
    assert entries == {
        "/notes": "2026-11-20",
        "/notes/long-note": "2026-11-02",
        "/notes/glm-5-4-api-quickstart": "2026-11-04",
        "/notes/short-note": "2026-11-03",
        "/notes/local-llm-gguf": "2026-11-05",
        "/notes/local-llm-batch-jobs": "2026-11-05",
        "/notes/local-llm-model-license": "2026-11-20",
    }
    noindex = '<meta name="robots" content="noindex,follow">'
    for slug in notes:
        page = (out / slug / "index.html").read_text()
        assert (noindex in page) == (f"/notes/{slug}" not in entries), slug
        # Every published note stays in the archive listing for readers.
        assert f'href="/notes/{slug}"' in (out / "index.html").read_text()
    (posts / "bad.md").write_text("---\ntitle: t\ndescription: d\ndate: 2026-11-01\ndraft: false\nindexable: maybe\n---\nBody.\n")
    with pytest.raises(ValueError, match="indexable"):
        builder.build(posts, tmp_path / "again", date(2026, 11, 29))
