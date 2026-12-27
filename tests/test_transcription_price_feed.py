from decimal import Decimal

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from trusted_router.routes import catalog
from trusted_router.transcription_prices import public_transcription_prices


@pytest.mark.live_catalog
def test_published_price_chart_matches_feed_and_catalog(client: TestClient) -> None:
    response = client.get("/pricing/transcription.json")
    assert response.status_code == 200 and response.json()["currency"] == "USD"
    assert client.head("/pricing/transcription.json").status_code == 200
    catalog_rows = client.get("/v1/models?output_modalities=transcription").json()["data"]
    expected = {r["id"]: r for r in catalog_rows if r["trustedrouter"]["prepaid_available"]}
    rows = {r["id"]: r for r in response.json()["data"]}
    assert rows and rows.keys() == expected.keys()
    page = BeautifulSoup(client.get("/pricing").text, "html.parser")
    chart = page.select_one("#transcription")
    assert chart and chart.select_one('a[href="/pricing/transcription.json"]')
    assert {el.get("data-model") for el in chart.select("[data-model]")} == rows.keys()
    for mid, row in rows.items():
        rates = expected[mid]["trustedrouter"]["transcription"]["pricing"]
        assert row["pricing"] == rates and row["provider"] == expected[mid]["trustedrouter"]["provider"]
        bar = chart.select_one(f'[data-model="{mid}"] meter')
        if "input_audio_minute" in rates or "input_audio_hour" in rates:
            hourly = Decimal(rates["input_audio_hour"]) if "input_audio_hour" in rates else Decimal(rates["input_audio_minute"]) * 60
            assert bar and Decimal(str(bar.get("value"))) == Decimal(row["usd_per_audio_hour"]) == hourly
        else:
            assert bar is None and row["usd_per_audio_hour"] is None


def test_hourly_prices_and_unlisted_routes(monkeypatch) -> None:
    spec = {"billing_unit": "audio_seconds", "pricing": {"input_audio_hour": "0.1005"}, "pricing_source": "https://example.com/"}
    tr = {"provider": "example", "transcription": spec, "prepaid_available": True}
    def row(key, **change):
        return {"id": key, "name": key, "trustedrouter": {**tr, **change}}
    monkeypatch.setattr(catalog, "public_model_shapes", lambda: (
        row("available"), row("no-prepaid", prepaid_available=False), row("hidden", internal_only=True),
        row("no-transcription", transcription=None)))
    rows = public_transcription_prices()["data"]
    assert [(r["id"], r["usd_per_audio_hour"]) for r in rows] == [("available", "0.1005")]
