import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from trusted_router import catalog_ingest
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
