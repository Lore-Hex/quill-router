"""How a Pool fill is labelled, and what each buyer-visible shape shows of it.

The rules a prepaid generation must meet are in test_prepaid_usage_validation.py;
what every backend stores is in tests/conformance.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest

from trusted_router.catalog import PROVIDERS
from trusted_router.prepaid_usage import (
    POOL_PROVIDER,
    POOL_PROVIDER_NAME,
    pool_provider_name,
)
from trusted_router.storage_models import Generation
from trusted_router.types import UsageType


def _valid_pool_generation(**overrides: Any) -> Generation:
    base: dict[str, Any] = {
        "id": "gen-pool-fill-1",
        "request_id": "req-pool-fill-1",
        "workspace_id": "ws-pool-buyer",
        "key_hash": "key-hash-buyer-1",
        "model": "anthropic/claude-haiku-4.5",
        "requested_model": "nyte/fast",
        "provider": POOL_PROVIDER,
        "provider_name": pool_provider_name(),
        "app": "TrustedRouter Pool",
        "tokens_prompt": 120,
        "tokens_completion": 45,
        "total_cost_microdollars": 25_000,
        "usage_type": UsageType.CREDITS,
        "speed_tokens_per_second": 45.0,
        "finish_reason": "stop",
        "status": "success",
        "streamed": False,
        "usage_estimated": False,
        "created_at": "2026-08-01T12:00:00Z",
    }
    base.update(overrides)
    return Generation(**base)


@pytest.mark.parametrize(
    ("revealed", "expected"),
    [
        (None, "Pool"),
        ("", "Pool"),
        ("  ", "Pool"),
        ("Acme AI", "Acme AI via Pool"),
        ("  Acme AI  ", "Acme AI via Pool"),
        ("Caf" + chr(0xE9) + " " + chr(0x4E91), "Caf" + chr(0xE9) + " " + chr(0x4E91) + " via Pool"),
    ],
)
def test_pool_provider_name_formats_hidden_and_revealed_sellers(
    revealed: str | None, expected: str
) -> None:
    assert POOL_PROVIDER == "pool"
    assert POOL_PROVIDER_NAME == "Pool"
    assert pool_provider_name(revealed) == expected


def test_pool_slug_is_never_registered_in_catalog_providers() -> None:
    assert POOL_PROVIDER not in PROVIDERS
    assert "pool" not in PROVIDERS


def test_pool_label_shapes_for_hidden_and_revealed_sellers() -> None:
    import datetime as dt

    from trusted_router.storage import InMemoryStore
    from trusted_router.storage_operational_analytics import activity_payload

    store = InMemoryStore()
    user = store.ensure_user("pool-buyer@example.com")
    workspace = store.list_workspaces_for_user(user.id)[0]
    _raw_key, api_key = store.create_api_key(
        workspace_id=workspace.id,
        creator_user_id=user.id,
        name="buyer-key",
    )
    created = (dt.datetime.now(dt.UTC) - dt.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")

    hidden = _valid_pool_generation(
        id="gen-pool-hidden-1",
        request_id="req-pool-hidden-1",
        workspace_id=workspace.id,
        key_hash=api_key.hash,
        model="anthropic/claude-haiku-4.5",
        requested_model="pool/fast",
        provider=POOL_PROVIDER,
        provider_name=pool_provider_name(None),
        total_cost_microdollars=250_000,
        created_at=created,
    )
    revealed = _valid_pool_generation(
        id="gen-pool-revealed-1",
        request_id="req-pool-revealed-1",
        workspace_id=workspace.id,
        key_hash=api_key.hash,
        model="openai/gpt-4o-mini",
        requested_model="pool/mini",
        provider=POOL_PROVIDER,
        provider_name=pool_provider_name("Acme AI"),
        total_cost_microdollars=150_000,
        created_at=created,
    )

    assert store.record_prepaid_generation(hidden) is True
    assert store.record_prepaid_generation(hidden) is False
    assert store.record_prepaid_generation(revealed) is True
    assert store.record_prepaid_generation(revealed) is False

    # 1. Activity events: buyer-visible shape carries provider_name and model, never provider slug.
    events = store.activity_events(workspace.id, api_key_hash=api_key.hash, limit=10)
    by_id = {event["id"]: event for event in events}
    assert set(by_id) == {"gen-pool-hidden-1", "gen-pool-revealed-1"}
    assert by_id["gen-pool-hidden-1"]["provider_name"] == "Pool"
    assert by_id["gen-pool-hidden-1"]["model"] == "anthropic/claude-haiku-4.5"
    assert by_id["gen-pool-hidden-1"]["requested_model"] == "pool/fast"
    assert "provider" not in by_id["gen-pool-hidden-1"]
    assert by_id["gen-pool-revealed-1"]["provider_name"] == "Acme AI via Pool"
    assert by_id["gen-pool-revealed-1"]["model"] == "openai/gpt-4o-mini"
    assert "provider" not in by_id["gen-pool-revealed-1"]

    # 2. Grouped activity: counts each fill once as Credits spend (not BYOK), never exposes slug.
    groups = store.activity(workspace.id, api_key_hash=api_key.hash)
    by_provider_name = {row["provider_name"]: row for row in groups}
    assert set(by_provider_name) == {"Pool", "Acme AI via Pool"}
    hidden_group = by_provider_name["Pool"]
    assert hidden_group["endpoint_id"] == "pool"
    assert hidden_group["requests"] == 1
    assert hidden_group["usage_microdollars"] == 250_000
    assert hidden_group["byok_usage_inference_microdollars"] == 0
    assert "provider" not in hidden_group

    revealed_group = by_provider_name["Acme AI via Pool"]
    assert revealed_group["endpoint_id"] == "acme-ai-via-pool"
    assert revealed_group["requests"] == 1
    assert revealed_group["usage_microdollars"] == 150_000
    assert revealed_group["byok_usage_inference_microdollars"] == 0
    assert "provider" not in revealed_group

    # 3. GET /generation projection: provider_name only, is_byok False, never provider slug.
    hidden_view = hidden.to_openrouter_generation()
    assert hidden_view["provider_name"] == "Pool"
    assert hidden_view["model"] == "anthropic/claude-haiku-4.5"
    assert hidden_view["requested_model"] == "pool/fast"
    assert hidden_view["is_byok"] is False
    assert "provider" not in hidden_view

    revealed_view = revealed.to_openrouter_generation()
    assert revealed_view["provider_name"] == "Acme AI via Pool"
    assert revealed_view["is_byok"] is False
    assert "provider" not in revealed_view

    # 4. Analytics payload: carries both machine-readable slug and buyer display name.
    hidden_analytics = activity_payload(hidden)
    assert hidden_analytics["provider"] == "pool"
    assert hidden_analytics["provider_name"] == "Pool"
    revealed_analytics = activity_payload(revealed)
    assert revealed_analytics["provider"] == "pool"
    assert revealed_analytics["provider_name"] == "Acme AI via Pool"

    # 5. usage_series counts both fills once under Credits spend, zero BYOK.
    series = store.usage_series(
        workspace.id,
        window_minutes=60,
        granularity="hour",
        api_key_hash=api_key.hash,
    )
    assert sum(int(bucket["requests"]) for bucket in series["buckets"]) == 2
    assert sum(int(bucket["cost_micro"]) for bucket in series["buckets"]) == 400_000
    assert sum(int(bucket["byok_micro"]) for bucket in series["buckets"]) == 0


@pytest.mark.parametrize(
    ("revealed", "shown"), [(None, "Pool"), ("Acme AI", "Acme AI via Pool")],
)
def test_the_analytics_row_of_a_pool_fill_keeps_the_label(
    revealed: str | None, shown: str
) -> None:
    # The Spanner and PostgreSQL stores serve Activity from the analytics
    # store: the Activity payload goes through the ingest into a row, and
    # the reader makes a generation of that row again.
    import datetime as dt

    from clickhouse.ingest_operational_outbox import (
        OperationalOutboxRow,
        normalise_operational_event,
    )
    from trusted_router.operational_analytics import _generation as generation_from_row
    from trusted_router.storage_operational_analytics import activity_payload

    fill = _valid_pool_generation(provider_name=pool_provider_name(revealed))
    [event] = normalise_operational_event(
        OperationalOutboxRow(
            shard=0,
            commit_ts=dt.datetime.now(dt.UTC),
            event_kind="activity",
            event_id=fill.id,
            payload=json.dumps(activity_payload(fill)),
        )
    )
    assert event.row["generation_id"] == fill.id
    assert (event.row["provider"], event.row["provider_name"]) == ("pool", shown)
    assert event.row["model"] == fill.model

    restored = generation_from_row(event.row, tenant_id=event.row["tenant_id"])
    assert (restored.id, restored.provider, restored.provider_name) == (fill.id, "pool", shown)
    assert (restored.model, restored.requested_model) == (fill.model, fill.requested_model)
    assert restored.total_cost_microdollars == fill.total_cost_microdollars
    assert restored.usage_type == UsageType.CREDITS
    assert restored.created_at == fill.created_at
    assert restored.to_openrouter_generation()["provider_name"] == shown


@pytest.fixture
def clean_usage_cache() -> Iterator[None]:
    """The console's usage cache, empty before the test and after it."""
    from trusted_router.routes.console.activity import _USAGE_CACHE

    _USAGE_CACHE.clear()
    yield
    _USAGE_CACHE.clear()


@pytest.mark.usefixtures("clean_usage_cache")
def test_console_activity_page_and_generation_endpoint_show_pool_fills() -> None:
    import datetime as dt

    from fastapi.testclient import TestClient

    from trusted_router.config import Settings
    from trusted_router.main import create_app
    from trusted_router.scopes import SCOPE_INFERENCE
    from trusted_router.storage import STORE

    app = create_app(Settings(environment="test"), init_observability=False)
    client = TestClient(app, raise_server_exceptions=False)

    user = STORE.ensure_user("pool-console-buyer@example.com")
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    raw_session, _session = STORE.create_auth_session(
        user_id=user.id,
        provider="google",
        label=user.email,
        ttl_seconds=3600,
        workspace_id=workspace.id,
        state="active",
    )
    client.cookies.set("tr_session", raw_session)

    buyer_raw_key, buyer_key = STORE.create_api_key(
        workspace_id=workspace.id,
        creator_user_id=user.id,
        name="buyer-pool-key",
        scopes=[SCOPE_INFERENCE],
    )
    other_raw_key, _other_key = STORE.create_api_key(
        workspace_id=workspace.id,
        creator_user_id=user.id,
        name="other-key",
        scopes=[SCOPE_INFERENCE],
    )

    recent_ts = (dt.datetime.now(dt.UTC) - dt.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    hidden = _valid_pool_generation(
        id="gen-console-pool-hidden",
        request_id="req-console-pool-hidden",
        workspace_id=workspace.id,
        key_hash=buyer_key.hash,
        model="anthropic/claude-haiku-4.5",
        requested_model="pool/fast",
        provider=POOL_PROVIDER,
        provider_name=pool_provider_name(None),
        total_cost_microdollars=300_000,
        created_at=recent_ts,
    )
    revealed = _valid_pool_generation(
        id="gen-console-pool-revealed",
        request_id="req-console-pool-revealed",
        workspace_id=workspace.id,
        key_hash=buyer_key.hash,
        model="openai/gpt-4o-mini",
        requested_model="pool/mini",
        provider=POOL_PROVIDER,
        provider_name=pool_provider_name("Acme AI"),
        total_cost_microdollars=120_000,
        created_at=recent_ts,
    )
    assert STORE.record_prepaid_generation(hidden) is True
    assert STORE.record_prepaid_generation(revealed) is True

    # Console Activity page renders "Pool" and "Acme AI via Pool" in the rows table.
    page_resp = client.get("/console/activity")
    assert page_resp.status_code == 200
    body = page_resp.text
    rows_start = body.index("<tbody data-activity-rows>")
    rows_html = body[rows_start : body.index("</tbody>", rows_start)]
    assert "<td>Pool</td>" in rows_html
    assert "<td>Acme AI via Pool</td>" in rows_html
    assert "anthropic/claude-haiku-4.5" in rows_html
    assert "openai/gpt-4o-mini" in rows_html
    assert "<td>pool</td>" not in rows_html

    # Console usage JSON counts both Pool fills once under Credits spend.
    usage_resp = client.get("/console/activity/usage.json?range=24h")
    assert usage_resp.status_code == 200
    usage_buckets = usage_resp.json()["buckets"]
    assert sum(int(bucket["requests"]) for bucket in usage_buckets) == 2
    assert sum(int(bucket["cost_micro"]) for bucket in usage_buckets) == 420_000
    assert sum(int(bucket["byok_micro"]) for bucket in usage_buckets) == 0

    # GET /v1/generation isolates by buyer key hash and exposes provider_name, never slug.
    gen_resp = client.get(
        "/v1/generation",
        params={"id": hidden.id},
        headers={"Authorization": f"Bearer {buyer_raw_key}"},
    )
    assert gen_resp.status_code == 200
    gen_data = gen_resp.json()["data"]
    assert gen_data["id"] == hidden.id
    assert gen_data["provider_name"] == "Pool"
    assert gen_data["is_byok"] is False
    assert "provider" not in gen_data

    # A different scoped inference key in the same workspace cannot read the fill.
    other_resp = client.get(
        "/v1/generation",
        params={"id": hidden.id},
        headers={"Authorization": f"Bearer {other_raw_key}"},
    )
    assert other_resp.status_code == 404


def test_in_memory_prepaid_generation_holds_fresh_record_and_containers() -> None:
    from trusted_router.storage import InMemoryStore

    store = InMemoryStore()
    given = _valid_pool_generation(
        id="gen-pool-identity-1",
        app_categories=["coding"],
        tags={"env": "prod"},
    )
    assert store.record_prepaid_generation(given) is True

    held = store.generation_store.generations[given.id]
    assert held is not given
    assert held.app_categories is not given.app_categories
    assert held.tags is not given.tags
    assert type(held.app_categories) is list
    assert type(held.tags) is dict
    assert held == given
