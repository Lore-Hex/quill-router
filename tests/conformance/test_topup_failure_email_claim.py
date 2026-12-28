"""The failed-top-up email claim, against every storage backend.

The recording fakes accept any SQL, so only a real server shows whether the
claim's statements are supported and whether they wait on payment locks.
"""

from __future__ import annotations

import datetime as dt
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from tests.patience import HANG
from trusted_router.storage_models import CreditProvenance

from .conftest import _postgres_store

NOW = dt.datetime(2026, 12, 15, 12, 0, 0, tzinfo=dt.UTC)


def _seed(store: Any, unique: str) -> tuple[str, str, str]:
    email = f"topup-{unique}@example.com"
    user = store.ensure_user(f"topup-user-{unique}", email, email_verified=True)
    workspace = store.create_workspace(user.id, f"topup-{unique}", trial_credit_microdollars=0)
    _record_failure(store, workspace.id, user.id, unique, NOW)
    return workspace.id, user.id, email


def _claim(
    store: Any, unique: str, workspace_id: str, user_id: str, email: str, at: dt.datetime = NOW
) -> Any:
    return store.claim_topup_failure_email(
        workspace_id,
        user_id,
        f"pi_{unique}",
        at,
        expected_failure_event_id=f"evt_{unique}",
        expected_recipient_email=email,
    )


def test_claim_succeeds_once_and_release_allows_a_retry(store: Any, unique: str) -> None:
    ws, user, email = _seed(store, unique)
    claim = _claim(store, unique, ws, user, email)
    assert claim is not None
    assert _claim(store, unique, ws, user, email) is None
    store.release_topup_failure_email_claim(
        ws,
        user,
        f"pi_{unique}",
        claim_token=claim.token,
        previous_last_sent_at=claim.previous_last_sent_at,
    )
    assert _claim(store, unique, ws, user, email) is not None


def test_claim_is_refused_once_the_workspace_is_credited(store: Any, unique: str) -> None:
    ws, user, email = _seed(store, unique)
    assert store.credit_workspace_typed_direct(
        ws,
        25_000_000,
        f"topup-credit-{unique}",
        provenance=CreditProvenance(
            source="grant", provider="system", external_ref=None, occurred_at=NOW
        ),
    )
    assert _claim(store, unique, ws, user, email) is None


def _record_failure(store: Any, ws: str, user: str, pi: str, at: dt.datetime) -> None:
    assert store.record_topup_failure(
        ws,
        payment_intent_id=f"pi_{pi}",
        failure_event_created=int(at.timestamp()) - 60,
        failure_event_id=f"evt_{pi}",
        credit_amount_microdollars=25_000_000,
        credits_at_failure_microdollars=0,
        reason="card_declined",
        initiating_user_id=user,
    ) is not None


def test_one_email_per_payment_and_per_person_in_six_hours(store: Any, unique: str) -> None:
    ws, user, email = _seed(store, unique)
    assert _claim(store, unique, ws, user, email) is not None
    # Past the cooldown, only the per-payment marker can refuse.
    later = NOW + dt.timedelta(hours=7)
    assert _claim(store, unique, ws, user, email, at=later) is None

    # A payment in another workspace has no marker; only the cooldown can refuse.
    other = store.create_workspace(user, f"topup2-{unique}", trial_credit_microdollars=0).id
    _record_failure(store, other, user, f"{unique}b", NOW)
    assert _claim(store, f"{unique}b", other, user, email) is None
    assert _claim(store, f"{unique}b", other, user, email, at=later) is not None


@pytest.mark.xdist_group("conformance-postgres")
def test_postgres_claim_waits_for_no_payment_or_account_lock(unique: str) -> None:
    """Payments, refunds and account closure hold these rows; the claim must not wait."""
    store: Any = _postgres_store()
    try:
        ws, user, email = _seed(store, unique)

        def claim_while_locked(conn: Any) -> Any:
            assert conn.execute(
                "SELECT shard FROM tr_credit_balance WHERE workspace_id = %s FOR UPDATE", (ws,)
            ).fetchall()
            for kind, key in (("user", user), ("member", f"{ws}#{user}"), ("workspace", ws)):
                assert conn.execute(
                    "SELECT id FROM tr_entities WHERE kind = %s AND id = %s FOR UPDATE", (kind, key)
                ).fetchall(), kind
            return pool.submit(_claim, store, unique, ws, user, email).result(timeout=HANG)

        with ThreadPoolExecutor(max_workers=1) as pool:
            assert store._run_transaction(claim_while_locked) is not None
    finally:
        store.close()
