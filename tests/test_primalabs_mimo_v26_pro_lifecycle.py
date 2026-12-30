import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from trusted_router import catalog_ingest
from trusted_router.provider_lifecycle import provider_model_retired, provider_retirements

MODEL = "xiaomi/mimo-v2.6-pro"
NATIVE = "primalabs-ai/MiMo-V2.6-Pro"
CUTOFF = datetime(2027, 1, 6, 18, tzinfo=UTC)  # 10:00 AM PT
REPLACEMENT = "deepseek/deepseek-v4.1-flash-1214"


def test_only_primalabs_mimo_v26_pro_retires_at_cutoff() -> None:
    before = CUTOFF - timedelta(microseconds=1)
    assert not provider_model_retired("primalabs", MODEL, NATIVE, at=before)
    assert provider_model_retired("primalabs", MODEL, at=CUTOFF)
    assert provider_model_retired("primalabs", "fixture/alias", NATIVE, at=CUTOFF)
    assert not provider_model_retired("primalabs", REPLACEMENT, at=CUTOFF)
    assert not provider_model_retired("novita", MODEL, NATIVE, at=CUTOFF)
    (notice,) = [r for r in provider_retirements() if r.provider == "primalabs" and MODEL in r.model_ids]
    assert notice.replacement_model_ids == (REPLACEMENT,)


def test_stale_primalabs_manifest_cannot_restore_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)
    stale = {
        "id": MODEL, "upstream_id": NATIVE, "routable": True,
        "model_type": "chat", "endpoints": ["chat/completions"],
    }
    (tmp_path / "primalabs.json").write_text(json.dumps({"models": [stale]}))
    allowed = catalog_ingest._authoritative_provider_model_ids
    assert MODEL in allowed("primalabs", at=CUTOFF - timedelta(seconds=1))
    assert MODEL not in allowed("primalabs", at=CUTOFF + timedelta(days=1))
