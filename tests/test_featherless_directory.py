"""The directory is server-rendered from the weekly names-only export."""

import json
from datetime import date as calendar_date

import pytest

from trusted_router import refreshed_data
from trusted_router.featherless_listing import valid_native
from trusted_router.featherless_on_demand import directory

PATH = "/providers/featherless/models"


@pytest.mark.live_catalog
def test_featherless_directory_names():
    date, entries = directory()
    assert calendar_date.fromisoformat(date) >= calendar_date(2026, 12, 13)
    path = refreshed_data.DIRECTORY / "featherless_directory.json"
    names = json.loads(path.read_text())["names"]
    assert len(names) >= 19000
    assert names == list(entries)
    assert names == sorted(set(names), key=lambda s: (s.casefold(), s))
    assert all(valid_native(name) for name in names)


def test_featherless_directory_search(client):
    page = client.get(PATH)
    assert page.status_code == 200
    assert f"{len(directory()[1]):,} names" in page.text
    assert page.text.count("data-price=") == 100
    assert f'href="https://trustedrouter.com{PATH}"' in page.text
    assert 'rel="next"' in page.text
    assert "noindex" not in page.text
    assert PATH in client.get("/sitemap-providers.xml").text
    assert PATH in client.get("/providers/featherless", headers={"Accept": "text/html"}).text
    second = client.get(PATH, params={"page": 2})
    assert second.status_code == 200 and "Page 2 of" in second.text
    invalid = client.get(PATH, params={"page": 9999})
    assert invalid.status_code == 404
    assert "noindex" in invalid.text and "404" in invalid.text
    name = next(iter(directory()[1]))
    search = client.get(PATH, params={"q": "featherless/" + name.lower()})
    assert "noindex,follow" in search.text
    assert f'href="/chat?model=featherless/{name}"' in search.text
    assert f'data-price="{name}"' in search.text
    empty = client.get(PATH, params={"q": '<script>alert("test")</script>'})
    assert "No matching names" in empty.text
    assert '<script>alert("test")</script>' not in empty.text
