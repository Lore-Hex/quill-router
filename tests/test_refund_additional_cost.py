from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.fakes.spanner import make_fake_store
from tests.fixture_routes import serve_on_fixture_route
from tests.settle_clock import one_settle_day  # noqa: F401 - shared fixture
from trusted_router.catalog_data import Model
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.storage import CreditAccount, InMemoryStore, Workspace, configure_store
from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE
from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

MODEL = "venice/hosted-search-fixture"
ROUTE_TYPE = "responses.web_search.planner"
INITIAL_CREDITS = 10_000_000
ADDITIONAL_RESERVATION = 300_000
EXPECTED_HOLD = 300_032
EXPECTED_SETTLE_COST = 7_026

COMMIT_PATHS = [
    pytest.param(True, False, id="one_commit"),
    pytest.param(True, True, id="fallback"),
    pytest.param(False, False, id="disabled"),
]


def _run_hosted_tool_terminal(
    monkeypatch: pytest.MonkeyPatch,
    *,
    outbox_enabled: bool,
    force_fallback: bool,
    success: bool,
    additional_cost: int,
) -> dict[str, int | None]:
    serve_on_fixture_route(
        monkeypatch,
        MODEL,
        "venice",
        author="venice",
        model=Model(
            id=MODEL,
            name=MODEL,
            provider="venice",
            context_length=131_072,
            prepaid_available=True,
        ),
        prompt_price_microdollars_per_million_tokens=1_000_000,
        completion_price_microdollars_per_million_tokens=3_000_000,
    )
    store, db = make_fake_store(
        request_record_write_mode="typed",
        operational_analytics_outbox_enabled=True,
        analytics_outbox_enabled=True,
        generation_records_enabled=True,
    )
    if force_fallback:
        monkeypatch.setattr(
            type(store),
            "typed_settle_one_commit_result",
            lambda *_args, **_kwargs: None,
        )
    enqueued_at: list[int] = []
    original_enqueue = SpannerSettleOutbox.enqueue

    def record_enqueue(
        self: SpannerSettleOutbox, row: Any, *args: Any, **kwargs: Any
    ) -> Any:
        enqueued_at.append(len(db.transaction_tags))
        return original_enqueue(self, row, *args, **kwargs)

    monkeypatch.setattr(SpannerSettleOutbox, "enqueue", record_enqueue)
    ws = "ws-hosted-tool-refund"
    store._write_entity("workspace", ws, Workspace(id=ws, name="Hosted tool", owner_user_id="u"))
    store._write_entity("credit", ws, CreditAccount(workspace_id=ws))
    db.typed.setdefault(CREDIT_BALANCE_TABLE, {})[(ws, 0)] = {
        "workspace_id": ws,
        "shard": 0,
        "total_credits": INITIAL_CREDITS,
        "total_usage": 0,
        "reserved": 0,
        "source_updated_at": None,
        "updated_at": None,
    }
    _raw, api_key = store.create_api_key(
        workspace_id=ws,
        name="hosted-tool-key",
        creator_user_id="u",
        limit_microdollars=INITIAL_CREDITS,
    )
    configure_store(store)
    try:
        client = TestClient(
            create_app(
                Settings(environment="test", settle_outbox_enabled=outbox_enabled),
                configure_store_arg=False,
                init_observability=False,
            )
        )
        before = store.typed_credit_snapshot(ws)
        assert before == (INITIAL_CREDITS, 0, 0)

        authorize = client.post(
            "/v1/internal/gateway/authorize",
            json={
                "api_key_hash": api_key.hash,
                "model": MODEL,
                "estimated_input_tokens": 20,
                "max_output_tokens": 4,
                "route_type": ROUTE_TYPE,
                "additional_cost_reservation_microdollars": ADDITIONAL_RESERVATION,
                "idempotency_key": f"hosted-tool:{outbox_enabled}:{force_fallback}:{success}:{additional_cost}",
            },
        )
        assert authorize.status_code == 200, authorize.text
        auth_data = authorize.json()["data"]
        auth_id = auth_data["authorization_id"]

        after_auth = store.typed_credit_snapshot(ws)
        assert after_auth is not None
        held = after_auth[2]
        assert held == auth_data["estimated_cost_microdollars"] == EXPECTED_HOLD

        path = "/v1/internal/gateway/settle" if success else "/v1/internal/gateway/refund"
        body = {
            "authorization_id": auth_id,
            "actual_input_tokens": 20,
            "actual_output_tokens": 2,
            "route_type": ROUTE_TYPE,
            "additional_cost_microdollars": additional_cost,
            "elapsed_seconds": 0.2,
        }
        tags_before = len(db.transaction_tags)
        analytics_before = len(db.analytics_outbox)
        first = client.post(path, json=body)
        assert first.status_code == 200, first.text
        first_data = first.json()["data"]
        assert first_data["disposition"] == "finalized"

        first_tags = db.transaction_tags[tags_before:]
        one_commit_tag = "tr_settle_one_commit" if success else "tr_refund_one_commit"
        finalize_tag = "tr_finalize" if success else "tr_refund_finalize"
        if outbox_enabled and not force_fallback:
            assert first_tags == [one_commit_tag]
            assert enqueued_at == []
        elif outbox_enabled and force_fallback:
            assert len(enqueued_at) == 1
            finalize_idx = db.transaction_tags.index(finalize_tag, tags_before)
            assert enqueued_at[0] < finalize_idx
            assert one_commit_tag not in first_tags
        else:
            assert enqueued_at == []
            assert finalize_tag in first_tags
            assert one_commit_tag not in first_tags
        assert len(db.analytics_outbox) - analytics_before == 1

        intent_kind = "settle" if success else "refund"
        intent = SpannerSettleOutbox(db, store._param_types).get(auth_id, intent_kind)
        after_first = store.typed_credit_snapshot(ws)
        assert after_first is not None
        reservation = db.reservations[auth_data["credit_reservation_id"]]

        replay = client.post(path, json=body)
        assert replay.status_code == 200, replay.text
        replay_data = replay.json()["data"]
        assert replay_data["already_settled"] is True
        after_replay = store.typed_credit_snapshot(ws)
        assert after_replay == after_first

        return {
            "first_response_cost": first_data["cost_microdollars"],
            "intent_actual_cost_micro": intent.actual_cost_micro if intent is not None else None,
            "ledger_credit_debit": after_first[1] - before[1],
            "ledger_hold_released": held - after_first[2],
            "ledger_hold_remaining": after_first[2],
            "reservation_actual_micro": reservation["actual_micro"],
            "replay_cost": replay_data["cost_microdollars"],
        }
    finally:
        configure_store(InMemoryStore())


@pytest.mark.parametrize(("outbox_enabled", "force_fallback"), COMMIT_PATHS)
@pytest.mark.parametrize("additional_cost", [0, 7_000])
def test_hosted_tool_refund_reports_and_books_zero(
    monkeypatch: pytest.MonkeyPatch,
    outbox_enabled: bool,
    force_fallback: bool,
    additional_cost: int,
) -> None:
    obs = _run_hosted_tool_terminal(
        monkeypatch,
        outbox_enabled=outbox_enabled,
        force_fallback=force_fallback,
        success=False,
        additional_cost=additional_cost,
    )
    assert obs == {
        "first_response_cost": 0,
        "intent_actual_cost_micro": 0 if outbox_enabled else None,
        "ledger_credit_debit": 0,
        "ledger_hold_released": EXPECTED_HOLD,
        "ledger_hold_remaining": 0,
        "reservation_actual_micro": 0,
        "replay_cost": 0,
    }


@pytest.mark.parametrize(("outbox_enabled", "force_fallback"), COMMIT_PATHS)
def test_hosted_tool_settle_still_charges_additional_cost(
    monkeypatch: pytest.MonkeyPatch,
    outbox_enabled: bool,
    force_fallback: bool,
) -> None:
    obs = _run_hosted_tool_terminal(
        monkeypatch,
        outbox_enabled=outbox_enabled,
        force_fallback=force_fallback,
        success=True,
        additional_cost=7_000,
    )
    assert obs == {
        "first_response_cost": EXPECTED_SETTLE_COST,
        "intent_actual_cost_micro": EXPECTED_SETTLE_COST if outbox_enabled else None,
        "ledger_credit_debit": EXPECTED_SETTLE_COST,
        "ledger_hold_released": EXPECTED_HOLD,
        "ledger_hold_remaining": 0,
        "reservation_actual_micro": EXPECTED_SETTLE_COST,
        "replay_cost": EXPECTED_SETTLE_COST,
    }
