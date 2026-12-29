from __future__ import annotations

from datetime import UTC, datetime, timedelta

from scripts.pricing import refresh
from trusted_router import provider_lifecycle

# https://docs.inceptionlabs.ai/support/wind-down.md: the Mercury API stops
# serving after December 28, 2026. No other host serves Mercury.
_CUTOFF = datetime(2026, 12, 29, tzinfo=UTC)


def test_mercury_3_retires_with_inception_and_names_no_replacement() -> None:
    (entry,) = [
        entry for entry in provider_lifecycle.provider_retirements()
        if entry.provider == "inception" and entry.effective_at == _CUTOFF
    ]
    assert entry.model_ids == {"inception/mercury-3"}
    assert entry.upstream_ids == {"mercury-3"}
    assert not entry.replacement_model_ids
    retired = provider_lifecycle.provider_model_retired
    before = _CUTOFF - timedelta(microseconds=1)
    assert not retired("inception", "inception/mercury-3", "mercury-3", at=before)
    assert retired("inception", "inception/mercury-3", "mercury-3", at=_CUTOFF)


def test_the_hourly_refresh_no_longer_reads_inception() -> None:
    assert "inception" not in refresh.PROVIDER_SLUGS
    assert "inception" in refresh.RETIRED_PROVIDER_SLUGS
