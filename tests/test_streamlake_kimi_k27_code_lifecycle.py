import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from trusted_router import catalog_ingest
from trusted_router.provider_lifecycle import provider_model_retired

MODEL = "moonshotai/kimi-k2.7-code"
NATIVE = "Kimi-K2.7-Code"
CUTOFF = datetime(2026, 12, 31, 18, 59, tzinfo=UTC)  # our observation


def test_only_streamlake_kimi_k27_code_is_retired() -> None:
    before = CUTOFF - timedelta(microseconds=1)
    assert not provider_model_retired("streamlake", MODEL, NATIVE, at=before)
    assert provider_model_retired("streamlake", MODEL, at=CUTOFF)
    assert provider_model_retired("streamlake", "fixture/alias", NATIVE, at=CUTOFF)
    assert not provider_model_retired("streamlake", "moonshotai/kimi-k2.6", "Kimi-K2.6", at=CUTOFF)
    assert not provider_model_retired("novita", MODEL, NATIVE, at=CUTOFF)


def test_stale_streamlake_manifest_cannot_restore_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    # StreamLake's public catalog still lists the model, so a refresh can find it again.
    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)
    stale = {
        "id": MODEL, "upstream_id": NATIVE, "routable": True,
        "model_type": "chat", "endpoints": ["chat/completions"],
    }
    (tmp_path / "streamlake.json").write_text(json.dumps({"models": [stale]}))
    allowed = catalog_ingest._authoritative_provider_model_ids
    assert MODEL in allowed("streamlake", at=CUTOFF - timedelta(seconds=1))
    assert MODEL not in allowed("streamlake", at=CUTOFF + timedelta(days=1))
