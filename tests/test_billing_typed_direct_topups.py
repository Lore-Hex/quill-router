from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from tests.fakes.spanner import make_fake_store
from trusted_router.storage import STORE, CreditAccount, InMemoryStore
from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE
from trusted_router.storage_models import CreditProvenance


def _seed_credit(store, workspace_id: str, total: int) -> None:
    store._write_entity(
        "credit",
        workspace_id,
        CreditAccount(workspace_id=workspace_id),
    )
    store._database.typed.setdefault(CREDIT_BALANCE_TABLE, {})[(workspace_id, 0)] = {
        "workspace_id": workspace_id,
        "shard": 0,
        "total_credits": total,
        "total_usage": 0,
        "reserved": 0,
        "source_updated_at": None,
        "updated_at": None,
    }


def _json_credit(db, workspace_id: str) -> dict:
    return json.loads(db.rows[("credit", workspace_id)].body)


def _typed_credit(db, workspace_id: str) -> dict:
    return db.typed[CREDIT_BALANCE_TABLE][(workspace_id, 0)]


def _typed_credit_total(db, workspace_id: str) -> int:
    return sum(
        int(row["total_credits"])
        for (candidate, _shard), row in db.typed[CREDIT_BALANCE_TABLE].items()
        if candidate == workspace_id
    )


def test_credit_workspace_typed_direct_applies_once_in_one_transaction() -> None:
    store, db = make_fake_store()
    ws = "ws_b2_apply"
    event_id = "evt_b2_apply"
    _seed_credit(store, ws, 1_000_000)

    assert store.credit_workspace_typed_direct(
        ws, 500_000, event_id, provenance=CreditProvenance.system_grant()
    ) is True

    assert "total_credits_microdollars" not in _json_credit(db, ws)
    assert _typed_credit(db, ws)["total_credits"] == 1_500_000
    assert ("stripe_event", event_id) in db.rows
    commit_version = db.rows[("stripe_event", event_id)].version
    assert db.typed_versions[(CREDIT_BALANCE_TABLE, (ws, 0))] == commit_version

    assert store.credit_workspace_typed_direct(
        ws, 500_000, event_id, provenance=CreditProvenance.system_grant()
    ) is False
    assert "total_credits_microdollars" not in _json_credit(db, ws)
    assert _typed_credit(db, ws)["total_credits"] == 1_500_000


def test_credit_workspace_typed_direct_refuses_missing_typed_row() -> None:
    store, db = make_fake_store()
    ws = "ws_b2_missing_typed"
    store._write_entity(
        "credit",
        ws,
        {"workspace_id": ws, "total_credits_microdollars": 2_000_000},
    )
    assert (ws, 0) not in db.typed.get(CREDIT_BALANCE_TABLE, {})

    with pytest.raises(RuntimeError, match="missing authoritative tr_credit_balance"):
        store.credit_workspace_typed_direct(
            ws, 750_000, "evt_b2_seed", provenance=CreditProvenance.system_grant()
        )

    assert _json_credit(db, ws)["total_credits_microdollars"] == 2_000_000
    assert (ws, 0) not in db.typed.get(CREDIT_BALANCE_TABLE, {})
    assert ("stripe_event", "evt_b2_seed") not in db.rows


def test_credit_workspace_once_wrapper_cross_path_idempotency() -> None:
    store, db = make_fake_store()
    ws = "ws_b2_wrapper"
    _seed_credit(store, ws, 1_000_000)

    assert store.credit_workspace_typed_direct(
        ws, 400_000, "evt_new_path", provenance=CreditProvenance.system_grant()
    ) is True
    assert store.credit_workspace_once(ws, 400_000, "evt_new_path") is False
    assert "total_credits_microdollars" not in _json_credit(db, ws)
    assert _typed_credit(db, ws)["total_credits"] == 1_400_000

    store._write_entity("stripe_event", "evt_old_marker", {"created_at": "2026-07-10T00:00:00Z"})
    assert store.credit_workspace_once(ws, 900_000, "evt_old_marker") is False
    assert store.credit_workspace_typed_direct(
        ws, 900_000, "evt_old_marker", provenance=CreditProvenance.system_grant()
    ) is False
    assert "total_credits_microdollars" not in _json_credit(db, ws)
    assert _typed_credit(db, ws)["total_credits"] == 1_400_000


def test_gcp_signup_seeds_typed_starter_credit() -> None:
    store, db = make_fake_store()
    grant_amount = 3_000_000

    result = store.signup(
        email="typed-signup@example.com",
        trial_credit_microdollars=grant_amount,
    )

    assert result is not None
    assert result.trial_credit_microdollars == grant_amount
    assert "total_credits_microdollars" not in _json_credit(db, result.workspace.id)
    assert _typed_credit_total(db, result.workspace.id) == grant_amount
    assert store.signup(
        email="typed-signup@example.com",
        trial_credit_microdollars=grant_amount,
    ) is None
    assert _typed_credit_total(db, result.workspace.id) == grant_amount


def test_stripe_checkout_webhook_routes_topup_through_typed_direct(
    client: TestClient,
    user_headers: dict[str, str],
    monkeypatch,
) -> None:
    workspace_id = client.get("/v1/workspaces", headers=user_headers).json()["data"][0]["id"]
    workspace = STORE.get_workspace(workspace_id)
    assert workspace is not None
    calls: list[tuple[str, int, str, str | None]] = []

    def typed_direct(
        _store: InMemoryStore,
        workspace_id_arg: str,
        amount: int,
        event_id: str,
        *,
        provenance: CreditProvenance,
        payment_amount_microdollars: int | None = None,
        currency: str | None = None,
        lifetime_topup_user_id: str | None = None,
    ) -> bool:
        assert provenance.provider == "stripe"
        assert provenance.external_ref == "pi_checkout_typed_direct"
        assert payment_amount_microdollars == 1_230_000
        assert currency == "usd"
        calls.append((workspace_id_arg, amount, event_id, lifetime_topup_user_id))
        return True

    def old_path(_store: InMemoryStore, *_args, **_kwargs) -> bool:
        raise AssertionError("checkout webhook used credit_workspace_once")

    monkeypatch.setattr(InMemoryStore, "credit_workspace_typed_direct", typed_direct)
    monkeypatch.setattr(InMemoryStore, "credit_workspace_once", old_path)
    monkeypatch.setattr(client.app.state.settings, "signup_trial_credit_microdollars", 0)

    resp = client.post(
        "/v1/internal/stripe/webhook",
        json={
            "id": "evt_checkout_typed_direct",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "mode": "payment",
                    "amount_total": 123,
                    "currency": "usd",
                    "payment_status": "paid",
                    "payment_intent": "pi_checkout_typed_direct",
                    "customer": "cus_test",
                    "metadata": {"workspace_id": workspace_id},
                }
            },
        },
    )

    assert resp.status_code == 200, resp.text
    assert calls == [
        (workspace_id, 1_230_000, "evt_checkout_typed_direct", workspace.owner_user_id)
    ]


def test_stripe_auto_refill_webhook_routes_topup_through_typed_direct(
    client: TestClient,
    user_headers: dict[str, str],
    monkeypatch,
) -> None:
    workspace_id = client.get("/v1/workspaces", headers=user_headers).json()["data"][0]["id"]
    workspace = STORE.get_workspace(workspace_id)
    assert workspace is not None
    calls: list[tuple[str, int, str, str | None]] = []

    def typed_direct(
        _store: InMemoryStore,
        workspace_id_arg: str,
        amount: int,
        event_id: str,
        *,
        provenance: CreditProvenance,
        payment_amount_microdollars: int | None = None,
        currency: str | None = None,
        lifetime_topup_user_id: str | None = None,
    ) -> bool:
        assert provenance.provider == "stripe"
        assert provenance.external_ref == "pi_auto_refill_typed_direct"
        assert payment_amount_microdollars == 2_000_000
        assert currency == "usd"
        calls.append((workspace_id_arg, amount, event_id, lifetime_topup_user_id))
        return True

    def old_path(_store: InMemoryStore, *_args, **_kwargs) -> bool:
        raise AssertionError("auto-refill webhook used credit_workspace_once")

    monkeypatch.setattr(InMemoryStore, "credit_workspace_typed_direct", typed_direct)
    monkeypatch.setattr(InMemoryStore, "credit_workspace_once", old_path)

    resp = client.post(
        "/v1/internal/stripe/webhook",
        json={
            "id": "evt_auto_refill_typed_direct",
            "type": "payment_intent.succeeded",
            "data": {
                "object": {
                    "id": "pi_auto_refill_typed_direct",
                    "currency": "usd",
                    "customer": "cus_test",
                    "payment_method": "pm_test",
                    "metadata": {
                        "workspace_id": workspace_id,
                        "auto_refill": "true",
                        "amount_microdollars": "2000000",
                    },
                }
            },
        },
    )

    assert resp.status_code == 200, resp.text
    assert calls == [
        (workspace_id, 2_000_000, "evt_auto_refill_typed_direct", workspace.owner_user_id)
    ]
