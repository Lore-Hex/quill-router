from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from scripts.pricing.providers import wafer
from trusted_router import provider_lifecycle

_MODEL_ID = "z-ai/glm-5.2"
_UPSTREAM_ID = "GLM-5.2"
_KIMI_CUTOFF = datetime(2026, 9, 18, 19, tzinfo=UTC)
_KIMI_MODEL = "moonshotai/kimi-k2.6"


def test_returned_glm52_and_ergo_go_on_sale_from_the_feed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    # Wafer retired GLM 5.2 on 2026-09-05 and listed it again by 2026-12-29.
    path = tmp_path / "wafer.json"
    path.write_text(json.dumps({"models": [{
        "id": _MODEL_ID, "upstream_id": _UPSTREAM_ID,
        "input_token_price_per_m": 1_260_000, "output_token_price_per_m": 3_960_000,
        "retirement_at": "2026-09-05T06:59:00Z", "missing_since": "2026-09-06",
        "routable": False, "routable_reason": "delisted-upstream",
    }]}))
    payload = {"data": [
        {"id": native, "zdr_supported": True, "wafer": {"pricing": {
            "input_cents_per_million": cents, "output_cents_per_million": 440,
        }}}
        for native, cents in ((_UPSTREAM_ID, 19), ("Ergo", 100))
    ]}
    monkeypatch.setattr(wafer.httpx, "HTTPTransport", lambda **_: httpx.MockTransport(
        lambda request: httpx.Response(200, json=payload),
    ))
    monkeypatch.setattr(wafer, "MANIFEST_PATH", path)
    monkeypatch.setattr(wafer, "UPSTREAM_ID_MAP", dict(wafer.UPSTREAM_ID_MAP))
    monkeypatch.setattr(wafer, "_DISCOVERED_MANIFEST_ROWS", {})
    monkeypatch.setattr(provider_lifecycle, "_utc_now", lambda: datetime(2026, 12, 29, tzinfo=UTC))

    wafer.write_provider_manifest(wafer.fetch())

    rows = {row["id"]: row for row in json.loads(path.read_text())["models"]}
    assert set(rows) == {_MODEL_ID, "amazon/ergo"}
    assert rows["amazon/ergo"]["upstream_id"] == "Ergo"
    assert rows["amazon/ergo"]["input_token_price_per_m"] == 1_000_000
    glm = rows[_MODEL_ID]
    assert glm["input_token_price_per_m"] == 190_000
    assert glm.get("routable") is not False
    assert not {"retirement_at", "missing_since", "routable_reason"} & set(glm)


def test_wafer_kimi26_cutoff_invalidates_public_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = {row["id"]: row for row in json.loads(wafer.MANIFEST_PATH.read_text())["models"]}
    assert rows[_KIMI_MODEL]["retirement_at"] == "2026-09-18T19:00:00Z"
    assert "replacement_model_id" not in rows[_KIMI_MODEL]
    assert _KIMI_MODEL not in wafer.EXPECTED_MODELS
    assert provider_lifecycle.provider_model_retired(
        "wafer", _KIMI_MODEL, at="2026-09-18T12:00:00-07:00",
    )
    monkeypatch.setattr(provider_lifecycle, "_utc_now", lambda: _KIMI_CUTOFF - timedelta(microseconds=1))
    before, _ = provider_lifecycle.provider_catalog_revision()
    monkeypatch.setattr(provider_lifecycle, "_utc_now", lambda: _KIMI_CUTOFF)
    after, _ = provider_lifecycle.provider_catalog_revision()
    assert after == before + 1


def test_wafer_kimi26_stale_feed_preserves_deadline_and_cannot_restore_route(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    ids = {
        _KIMI_MODEL: "Kimi-K2.6",
        "moonshotai/kimi-k3": "Kimi-K3",
        "z-ai/glm-5.3-flash": "GLM-5.3-Flash",
    }
    # Only the retiring row comes from the committed manifest: its recorded
    # deadline is what a stale feed must not lose. The two routes that stay
    # arrive from this test's own feed, so their rows are whatever that feed
    # lists and not today's committed rows, which the refresh may hold. One of
    # them held left two routable rows, and tombstoning one of two trips the
    # mass-prune guard, which is not what this test is about.
    manifest = json.loads(wafer.MANIFEST_PATH.read_text())
    manifest["models"] = [row for row in manifest["models"] if row["id"] == _KIMI_MODEL]
    path = tmp_path / "wafer.json"
    path.write_text(json.dumps(manifest))
    payload = {"data": [
        {"id": native, "wafer": {"pricing": {
            "input_cents_per_million": 114, "output_cents_per_million": 480,
        }}}
        for native in ids.values()
    ]}
    monkeypatch.setattr(wafer.httpx, "HTTPTransport", lambda **_: httpx.MockTransport(
        lambda request: httpx.Response(200, json=payload),
    ))
    monkeypatch.setattr(wafer, "MANIFEST_PATH", path)
    monkeypatch.setattr(wafer, "UPSTREAM_ID_MAP", dict(wafer.UPSTREAM_ID_MAP))
    monkeypatch.setattr(wafer, "_DISCOVERED_MANIFEST_ROWS", {})
    monkeypatch.setattr(provider_lifecycle, "_utc_now", lambda: _KIMI_CUTOFF - timedelta(microseconds=1))
    before = wafer.fetch()
    assert set(before.prices) == set(ids)
    wafer.write_provider_manifest(before)
    rows = {row["id"]: row for row in json.loads(path.read_text())["models"]}
    assert rows[_KIMI_MODEL].get("routable") is not False
    assert rows[_KIMI_MODEL]["retirement_at"] == "2026-09-18T19:00:00Z"

    # A refresh that fetched before the cutoff and writes at it keeps the date.
    late = wafer.fetch()
    monkeypatch.setattr(provider_lifecycle, "_utc_now", lambda: _KIMI_CUTOFF)
    wafer.write_provider_manifest(late)
    rows = {row["id"]: row for row in json.loads(path.read_text())["models"]}
    assert rows[_KIMI_MODEL]["retirement_at"] == "2026-09-18T19:00:00Z"

    after = wafer.fetch()
    assert set(after.prices) == set(ids) - {_KIMI_MODEL}
    assert _KIMI_MODEL not in wafer._DISCOVERED_MANIFEST_ROWS
    wafer.write_provider_manifest(after)
    rows = {row["id"]: row for row in json.loads(path.read_text())["models"]}
    assert rows[_KIMI_MODEL]["missing_since"]
    # Runtime retirement is immediate, even during discovery's two-miss grace.
    assert provider_lifecycle.provider_model_retired("wafer", _KIMI_MODEL)
    wafer.write_provider_manifest(wafer.fetch())
    rows = {row["id"]: row for row in json.loads(path.read_text())["models"]}
    assert rows[_KIMI_MODEL]["routable"] is False
    assert rows[_KIMI_MODEL]["retirement_at"] == "2026-09-18T19:00:00Z"
    assert "replacement_model_id" not in rows[_KIMI_MODEL]
