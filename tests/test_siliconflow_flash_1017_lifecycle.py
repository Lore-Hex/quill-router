import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from trusted_router import catalog_ingest
from trusted_router.provider_lifecycle import provider_model_retired

MODEL = "deepseek/deepseek-v4.1-flash-1017"
NATIVE = "deepseek-ai/DeepSeek-V4.1-Flash-1017"
CUTOFF = datetime(2026, 12, 31, tzinfo=UTC)


def test_only_siliconflow_1017_retires_at_cutoff() -> None:
    before = CUTOFF - timedelta(microseconds=1)
    assert not provider_model_retired("siliconflow", MODEL, NATIVE, at=before)
    assert provider_model_retired("siliconflow", MODEL, at=CUTOFF)
    assert provider_model_retired("siliconflow", "fixture/alias", NATIVE, at=CUTOFF)
    assert not provider_model_retired("siliconflow", MODEL.replace("1017", "1214"), at=CUTOFF)
    assert not provider_model_retired("wafer", MODEL, NATIVE, at=CUTOFF)


def test_stale_siliconflow_manifest_cannot_restore_1017(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)
    stale = {
        "id": MODEL, "upstream_id": NATIVE, "routable": True,
        "model_type": "chat", "endpoints": ["chat/completions"],
    }
    (tmp_path / "siliconflow.json").write_text(json.dumps({"models": [stale]}))
    allowed = catalog_ingest._authoritative_provider_model_ids
    assert MODEL in allowed("siliconflow", at=CUTOFF - timedelta(seconds=1))
    assert MODEL not in allowed("siliconflow", at=CUTOFF + timedelta(days=1))
