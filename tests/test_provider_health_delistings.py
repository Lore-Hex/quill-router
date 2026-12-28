"""Keep monitoring the old targets after moving positive probes to live IDs.

The date is the first miss confirmed by the refresh, not a lifecycle override.
Require the reviewed funding modes if the model returns. A new outage, failed canary,
undated hold, missing row, or stale route is not evidence of this delisting.
"""

import pytest

from tests.provider_holds import committed_row, row_delisted_by_refresh
from trusted_router.catalog import endpoints_for_model


@pytest.mark.provider_health
@pytest.mark.parametrize(("provider", "model", "missing_since"), [
    ("novita", "meta-llama/llama-3.1-8b-instruct", "2026-11-26"),
    ("novita", "moonshotai/kimi-k2.7-code", "2026-11-26"),
    ("novita", "qwen/qwen3.5-397b-a17b", "2026-11-26"),
    ("novita", "qwen/qwen3.6-27b", "2026-11-26"),
    ("novita", "qwen/qwen3.6-35b-a3b", "2026-11-26"),
    ("novita", "qwen/qwen3-vl-30b-a3b-instruct", "2026-12-07"),
    ("venice", "z-ai/glm-5", "2026-12-01"),
    ("venice", "z-ai/glm-5.1", "2026-12-01"),
    ("venice", "qwen/qwen3-235b-a22b-thinking-2507", "2026-12-03"),
    ("venice", "z-ai/glm-5-turbo", "2026-12-19"),
    ("telnyx", "z-ai/glm-5.2", "2026-12-08"),
    ("atlas-cloud", "xiaomi/mimo-v2.5-pro", "2026-12-15"),
    ("relace", "moonshotai/kimi-k3", "2026-12-17"),
])
def test_reviewed_delisting_matches_real_inventory(
    provider: str, model: str, missing_since: str,
) -> None:
    row = committed_row(provider, model)
    assert row is not None, f"Lost inventory evidence for {model}@{provider}"
    routes = [e for e in endpoints_for_model(model) if e.provider == provider]
    if row_delisted_by_refresh(row):
        assert row["missing_since"] == missing_since
        assert not routes, f"Still routing a delisted model: {model}@{provider}"
    else:
        assert row.get("routable") is not False, row.get("routable_reason")
        modes = {"Credits"} if provider in {"atlas-cloud", "relace"} else {"Credits", "BYOK"}
        assert {e.usage_type for e in routes} == modes
        assert {e.upstream_id for e in routes} == {row.get("upstream_id") or model}
