import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from scripts.pricing.providers import maple
from tests.test_maple_pricing import _pages_of_december_26, live_maple_pages
from trusted_router import catalog_ingest, provider_lifecycle
from trusted_router.provider_lifecycle import provider_model_retired, provider_retirements

MODEL = "benthecarman/inkling-2-small-uncensored"
NATIVE = "inkling-2-small-uncensored"
CUTOFF = datetime(2027, 1, 2, tzinfo=UTC)
REPLACEMENTS = ("benthecarman/deepseek-v4.1-flash-1214-uncensored", "thinkingmachines/inkling-2-small")


def test_only_maple_inkling_uncensored_retires_at_cutoff() -> None:
    before = CUTOFF - timedelta(microseconds=1)
    assert not provider_model_retired("maple", MODEL, NATIVE, at=before)
    assert provider_model_retired("maple", MODEL, at=CUTOFF)
    assert provider_model_retired("maple", "fixture/alias", NATIVE, at=CUTOFF)
    for other in (*REPLACEMENTS, "deepseek/deepseek-v4.1-flash-1214"):
        assert not provider_model_retired("maple", other, at=CUTOFF)
    assert not provider_model_retired("openuncensored", MODEL, NATIVE, at=CUTOFF)
    (notice,) = [r for r in provider_retirements() if r.provider == "maple" and MODEL in r.model_ids]
    assert notice.replacement_model_ids == REPLACEMENTS


def test_stale_maple_manifest_cannot_restore_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)
    stale = {
        "id": MODEL, "upstream_id": NATIVE, "routable": True,
        "model_type": "chat", "endpoints": ["chat/completions"],
    }
    (tmp_path / "maple.json").write_text(json.dumps({"models": [stale]}))
    allowed = catalog_ingest._authoritative_provider_model_ids
    assert MODEL in allowed("maple", at=CUTOFF - timedelta(seconds=1))
    assert MODEL not in allowed("maple", at=CUTOFF + timedelta(days=1))


@pytest.mark.parametrize("still_listed", [True, False])
@pytest.mark.parametrize("still_priced", [True, False])
def test_the_refresh_survives_each_step_of_maples_delisting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, still_listed: bool, still_priced: bool,
) -> None:
    pages = _pages_of_december_26()
    monkeypatch.setattr(maple, "MANIFEST_PATH", tmp_path / "maple.json")
    monkeypatch.setattr(maple, "_DISCOVERED", {})
    monkeypatch.setattr(maple, "fetch_html", pages.__getitem__)

    def refresh(at: datetime) -> dict[str, dict[str, object]]:
        monkeypatch.setattr(provider_lifecycle, "_utc_now", lambda: at)
        maple.write_provider_manifest(maple.fetch())
        return {row["id"]: row for row in json.loads(maple.MANIFEST_PATH.read_text())["models"]}

    before = refresh(CUTOFF - timedelta(seconds=1))
    assert before[MODEL]["routable"] is True
    if not still_priced:
        pages[maple.PRICING_URL] = _without_row(pages[maple.PRICING_URL], "Inkling 2 Small Uncensored")
    if not still_listed:
        pages[maple.MODEL_DOCS_URL] = _without_row(pages[maple.MODEL_DOCS_URL], f"<code>{NATIVE}</code>")
    for _ in range(2):
        after = refresh(CUTOFF)
        assert after[MODEL]["routable"] is False
        assert after[MODEL]["routable_reason"] == "delisted-upstream"
        for kept in REPLACEMENTS:
            assert after[kept].get("routable") == before[kept].get("routable")


@pytest.mark.parametrize("name,at", [
    ("Inkling 2 Small Uncensored", CUTOFF - timedelta(microseconds=1)),
    ("DeepSeek V4.1 Flash 1214 Uncensored", CUTOFF),
    ("Kimi K3.1 Pro", CUTOFF),
])
def test_any_other_missing_price_still_stops_the_refresh(
    monkeypatch: pytest.MonkeyPatch, name: str, at: datetime,
) -> None:
    pages = _pages_of_december_26()
    pages[maple.PRICING_URL] = _without_row(pages[maple.PRICING_URL], name)
    monkeypatch.setattr(maple, "_DISCOVERED", {})
    monkeypatch.setattr(maple, "fetch_html", pages.__getitem__)
    monkeypatch.setattr(provider_lifecycle, "_utc_now", lambda: at)
    with pytest.raises(RuntimeError, match="maple:"):
        maple.fetch()


def test_a_missing_price_of_an_earlier_retired_model_still_stops_the_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pages = live_maple_pages()  # Still lists Ergo.
    pages[maple.PRICING_URL] = _without_row(pages[maple.PRICING_URL], "Amazon Ergo")
    monkeypatch.setattr(maple, "_DISCOVERED", {})
    monkeypatch.setattr(maple, "fetch_html", pages.__getitem__)
    monkeypatch.setattr(provider_lifecycle, "_utc_now", lambda: CUTOFF)
    with pytest.raises(RuntimeError, match="price missing"):
        maple.fetch()


def _without_row(page: str, text: str) -> str:
    soup = BeautifulSoup(page, "html.parser")
    rows = [row for row in soup.find_all("tr") if text in str(row)]
    assert rows, text
    for row in rows:
        row.decompose()
    return str(soup)
