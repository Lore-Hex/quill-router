from __future__ import annotations

import json
from datetime import date

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from scripts.refresh_epoch_eci import SNAPSHOT, SOURCE, refresh
from trusted_router.benchmark_scores import epoch_eci, models_with_scores, scores_for_model


def test_reviewed_snapshot_has_unambiguous_cited_scores() -> None:
    data = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    assert data["source"] == SOURCE
    assert data["license"] == "https://creativecommons.org/licenses/by/4.0/"
    seen = set()
    for entry in data["scores"]:
        assert date.fromisoformat(entry["release"]) <= date.fromisoformat(data["retrieved"])
        assert entry["low"] <= entry["score"] <= entry["high"]
        assert entry["ids"]
        for model_id in entry["ids"]:
            assert model_id not in seen
            seen.add(model_id)
            score, = [s for s in scores_for_model(model_id) if s["unit"] == "index"]
            assert score["score"] == entry["score"]
            assert score["display"] == str(entry["score"])
            assert score["source_class"] == "B" and not score["reproducible"]
            assert score["source_url"] == "https://epoch.ai/eci"
            assert score["as_of_date"] == data["retrieved"]
    assert seen and seen <= models_with_scores()


def test_no_name_or_family_based_inheritance() -> None:
    assert epoch_eci("openai/gpt-4o-2024-11-20") != epoch_eci("openai/gpt-4o-2024-08-06")
    for other in ("openai/gpt-4o", "kling/o3-pro", "trustedrouter/auto",
                  "z-ai/glm-5.3-flash-abliterated", "other/glm-5.3"):
        assert epoch_eci(other) is None


def test_refresh_checks_source_identity_and_intervals() -> None:
    data = {"scores": [{"model": "Example", "release": "2026-01-01", "ids": ["lab/example"]}]}
    header = "Model,date,eci,eci_ci_low,eci_ci_high\n"
    row = "Example,2026-01-01,120.5,119,122\n"
    today = date(2026, 1, 2)
    result = refresh(data, header + row + row.replace("Example", "Other"), today)
    assert result["scores"] == [{**data["scores"][0], "score": 120.5, "low": 119, "high": 122}]
    for invalid in ("", row + row, row.replace("01-01", "01-02"), row.replace("119", "121"),
                    row.replace("120.5", "nan"), row.replace("122", "inf")):
        with pytest.raises(ValueError):
            refresh(data, header + invalid, today)


def test_epoch_model_evidence_and_deep_links(client: TestClient) -> None:
    model_id = "z-ai/glm-5.3"
    eci = epoch_eci(model_id)
    assert eci
    base = f"/models/{model_id}"
    for suffix in ("", "/pricing", "/providers", "/performance", "/uptime", "/api"):
        page = client.get(base + suffix)
        assert page.status_code == 200
        assert f'href="{base}/benchmarks#epoch-eci"' in page.text
        assert f"Epoch AI ECI {eci.score}" in page.text
    response = client.get(base + "/benchmarks")
    assert response.status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")
    note = soup.select_one("#epoch-eci")
    assert note and str(eci.score) in note.text and eci.retrieved in note.text
    assert note.select_one('a[href="https://epoch.ai/eci"]')
    assert note.select_one('a[href="https://creativecommons.org/licenses/by/4.0/"]')
    assert f"{eci.low} to {eci.high}" in note.text


@pytest.mark.parametrize("path", [
    "/compare/models/deepseek/deepseek-v4-pro/vs/z-ai/glm-5.3",
    "/models", "/providers/google-vertex", "/benchmarks", "/openrouter-alternative",
])
def test_indexable_model_surfaces_link_only_to_matching_scores(client: TestClient, path: str) -> None:
    page = client.get(path)
    assert page.status_code == 200
    links = BeautifulSoup(page.text, "html.parser").select("[data-epoch-eci] a")
    assert links
    for link in links:
        href = str(link["href"])
        assert href.startswith("/models/") and href.endswith("/benchmarks#epoch-eci")
        model_id = href.removeprefix("/models/").removesuffix("/benchmarks#epoch-eci")
        score = epoch_eci(model_id)
        assert score and link.text.strip().endswith(str(score.score))
