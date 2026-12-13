"""The directory is server-rendered from one names-only export."""

import re

from trusted_router.dashboard import _featherless_directory
from trusted_router.featherless_on_demand import _CREDENTIAL_SHAPED

PATH = "/providers/featherless/models"


def test_featherless_directory_names():
    date, entries = _featherless_directory()
    assert date == "2026-12-13"
    names = [name for name, _ in entries]
    assert len(names) == 21691
    assert not any(_CREDENTIAL_SHAPED.search(name) for name in names)
    assert names == sorted(set(names), key=lambda s: (s.casefold(), s))
    assert all(re.fullmatch(r"[\w.-]+/[\w.-]+", name, re.ASCII) for name in names)


def test_featherless_directory_search(client):
    page = client.get(PATH)
    assert page.status_code == 200
    assert "21,691" in page.text
    assert page.text.count("data-price=") == 100
    assert f'href="https://trustedrouter.com{PATH}"' in page.text
    assert 'rel="next"' in page.text
    assert "noindex" not in page.text
    assert PATH in client.get("/sitemap-providers.xml").text
    assert PATH in client.get("/providers/featherless", headers={"Accept": "text/html"}).text
    second = client.get(PATH, params={"page": 2})
    assert second.status_code == 200 and "Page 2 of" in second.text
    assert client.get(PATH, params={"page": 9999}).status_code == 404
    name = "HuggingFaceH4/zephyr-7b-beta"
    search = client.get(PATH, params={"q": "featherless/" + name.lower()})
    assert "noindex,follow" in search.text
    assert f'href="/chat?model=featherless/{name}"' in search.text
    assert f'data-price="{name}"' in search.text
    empty = client.get(PATH, params={"q": '<script>alert("test")</script>'})
    assert "No matching names" in empty.text
    assert '<script>alert("test")</script>' not in empty.text
