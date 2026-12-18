import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from scripts.pricing import base
from scripts.pricing.providers import deepseek
from trusted_router.provider_contracts import DEEPSEEK_FLASH_1214
from trusted_router.provider_lifecycle import (
    ProviderPrice,
    provider_price_microdollars,
    provider_pricing_schedule,
)
from trusted_router.provider_manifest_policy import (
    EXPIRED_PROVIDER_MANIFEST,
    provider_manifest_row_pricing_deadlines,
)

ROLLING = "deepseek/deepseek-flash"


def test_first_party_version_follows_authenticated_inventory_and_expires(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    path = tmp_path / "deepseek.json"
    fixture = Path(__file__).parent / "fixtures/pricing/deepseek_pricing_2026-09-10.html"
    html = fixture.read_text().replace(">DeepSeek-V4.1-Flash<", ">DeepSeek-V4.1-Flash-1214<")
    inventory = [{"id": "deepseek-v4-pro"}, {"id": "deepseek-flash"}]
    monkeypatch.setattr(deepseek, "MANIFEST_PATH", path)
    monkeypatch.setattr(deepseek, "_DISCOVERED_MANIFEST_ROWS", {})
    monkeypatch.setattr(deepseek, "UPSTREAM_ID_MAP", {})
    monkeypatch.setattr(base, "fetch_html", lambda *a, **k: html)
    monkeypatch.setattr(base, "self_heal_parser", lambda **k: pytest.fail("unexpected parser rewrite"))
    monkeypatch.setattr(deepseek, "fetch_json", lambda *a, **k: {"data": inventory})
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    assert DEEPSEEK_FLASH_1214 not in deepseek.fetch().prices

    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-only")
    start = datetime.now(UTC).replace(microsecond=0)
    result = deepseek.fetch()
    assert result.prices[DEEPSEEK_FLASH_1214] == result.prices[ROLLING]
    assert deepseek.UPSTREAM_ID_MAP[DEEPSEEK_FLASH_1214] == "deepseek-flash"
    deepseek.write_provider_manifest(result)
    manifest = json.loads(path.read_text())
    rows = {row["id"]: row for row in manifest["models"]}
    assert rows[DEEPSEEK_FLASH_1214]["upstream_id"] == "deepseek-flash"
    assert rows[DEEPSEEK_FLASH_1214]["supported_features"] == rows[ROLLING]["supported_features"]
    deadlines = provider_manifest_row_pricing_deadlines("deepseek", manifest)
    assert set(deadlines) == {DEEPSEEK_FLASH_1214}
    assert start + timedelta(days=1) <= deadlines[DEEPSEEK_FLASH_1214] <= datetime.now(UTC) + timedelta(days=1)
    del rows[DEEPSEEK_FLASH_1214]["pricing_valid_until"]
    assert provider_manifest_row_pricing_deadlines("deepseek", manifest) == {
        DEEPSEEK_FLASH_1214: EXPIRED_PROVIDER_MANIFEST,
    }

    current = html
    html = current.replace("Flash-1214", "Flash-1215")
    result = deepseek.fetch()
    assert DEEPSEEK_FLASH_1214 not in result.prices
    assert DEEPSEEK_FLASH_1214 not in deepseek.UPSTREAM_ID_MAP
    deepseek.write_provider_manifest(result)
    rows = {row["id"]: row for row in json.loads(path.read_text())["models"]}
    assert rows[DEEPSEEK_FLASH_1214]["routable"] is False
    assert rows[ROLLING].get("routable") is not False

    html = current
    inventory[1] = {"id": "deepseek-v4-flash"}
    assert DEEPSEEK_FLASH_1214 not in deepseek.fetch().prices


def test_version_must_be_unambiguous_and_in_flash_column() -> None:
    table = (
        "<table><tr><th>MODEL</th><th>deepseek-v4-pro</th><th>deepseek-flash</th></tr>"
        "<tr><td>MODEL VERSION</td><td>other</td><td>DeepSeek-V4.1-Flash-1214</td></tr></table>"
    )
    assert deepseek._confirms_flash_1214(table)
    assert not deepseek._confirms_flash_1214(table.replace("deepseek-v4-pro", "deepseek-flash"))
    switched = table.replace("deepseek-v4-pro</th><th>deepseek-flash", "deepseek-flash</th><th>deepseek-v4-pro")
    assert not deepseek._confirms_flash_1214(switched)
    assert not deepseek._confirms_flash_1214(table + table.replace("1214", "1215"))


@pytest.mark.parametrize(("at", "expected"), [
    ("2026-12-14T00:59:59Z", ProviderPrice(150_000, 600_000, 3_000)),
    ("2026-12-14T01:00:00Z", ProviderPrice(300_000, 1_200_000, 6_000)),
    ("2026-12-19T01:00:00Z", ProviderPrice(150_000, 600_000, 3_000)),
])
def test_flash_1214_uses_first_party_tariff_only(at: str, expected: ProviderPrice) -> None:
    assert provider_price_microdollars("deepseek", DEEPSEEK_FLASH_1214, at=at) == expected
    assert provider_pricing_schedule("deepseek", DEEPSEEK_FLASH_1214, at=at) == provider_pricing_schedule(
        "deepseek", ROLLING, at=at,
    )
    assert provider_price_microdollars("other", DEEPSEEK_FLASH_1214, at=at) is None
