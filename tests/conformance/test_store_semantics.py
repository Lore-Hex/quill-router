"""Behavioural contract every storage backend must satisfy.

Each test names one property and the failure it prevents. They are written
against the `Store` Protocol only, so a new backend (Postgres, DSQL,
CockroachDB) is validated by registering it in `conftest.BACKENDS` — no test
changes.

The properties chosen here are the ones where a backend can diverge *silently*
and expensively: exactly-once credit, single-use secrets, and index ordering.
An implementation that is more permissive than the contract (double-crediting
on retry, letting a token be redeemed twice) passes the existing structural
conformance test and fails these.

Known limits of this suite — read before trusting it
----------------------------------------------------
* Most single-use-secret tests are sequential. Credit reservation is the
  exception: its oversubscription test uses real threads against the same
  store, which means separate pooled connections on server-backed backends.
* The `Store` protocol exposes no backend-neutral balance read: `CreditAccount`
  became metadata-only, and the money snapshot lives on backend-specific
  methods (`credit_money_snapshot`, `typed_credit_snapshot`). The reservation
  tests therefore assert balances through observable capacity: reserve the
  exact expected remainder, then prove one more microdollar is rejected.
"""

from __future__ import annotations

import collections
import copy
import dataclasses
import datetime as dt
import json
import threading
import uuid
from collections.abc import Callable
from typing import Any

import pytest
from psycopg.types.numeric import Int8

from tests.fakes.credit_hold import reserve_for_transfer
from tests.patience import HANG
from tests.prepaid_records import (
    SPEEDS,
    assert_same_record,
    narrowest_prepaid_generation,
    widest_prepaid_generation,
    with_changed_copy_dict,
    with_hidden_bad_model,
    with_renamed_model_key,
    with_tags_that_raise_when_copied,
    with_unreadable_model,
)
from trusted_router import money
from trusted_router.routable_payouts import (
    payout_idempotency_entity_id,
    payout_request_fingerprint,
)
from trusted_router.storage_errors import StoreConflict
from trusted_router.storage_gcp import _auth_record
from trusted_router.storage_key_usage import api_key_from_json
from trusted_router.storage_models import (
    ApiKey,
    ConsentRequest,
    CreditProvenance,
    EarningsCashout,
    Generation,
    OAuthApp,
    RoutablePayoutProfile,
)
from trusted_router.store_protocol import Store
from trusted_router.typed_balance import live_credit_summary
from trusted_router.types import UsageType

from .conftest import BACKENDS, make_benchmark_sample, make_synthetic_probe_sample


def test_oauth_app_registry_is_unique_owner_scoped_and_identity_immutable(
    store: Store,
    user_id: str,
    unique: str,
) -> None:
    app_id = f"app-{unique}"
    original = OAuthApp(
        id=app_id,
        owner_user_id=user_id,
        name="Original app",
        redirect_uris=["https://app.example/callback"],
    )

    assert store.create_oauth_app(original) == original
    assert store.get_oauth_app(app_id) == original
    assert store.list_oauth_apps_for_user(user_id) == [original]
    assert store.list_oauth_apps_for_user(f"other-{unique}") == []

    with pytest.raises(ValueError, match="oauth_app_id_taken"):
        store.create_oauth_app(
            OAuthApp(
                id=app_id,
                owner_user_id=f"other-{unique}",
                name="Duplicate",
                redirect_uris=["https://other.example/callback"],
            )
        )

    updated = store.update_oauth_app(
        app_id,
        patch={
            "name": "Updated app",
            "redirect_uris": ["native-app://callback"],
            "logo_url": "https://app.example/logo.png",
            "markup_basis_points": 30_000,
            "suspended": True,
        },
    )
    assert updated is not None
    assert updated.id == app_id
    assert updated.owner_user_id == user_id
    assert updated.name == "Updated app"
    assert updated.redirect_uris == ["native-app://callback"]
    assert updated.logo_url == "https://app.example/logo.png"
    assert updated.markup_basis_points == 30_000
    assert updated.suspended is True
    assert store.get_oauth_app(app_id) == updated

    with pytest.raises(ValueError, match="invalid_oauth_app_patch"):
        store.update_oauth_app(app_id, patch={"owner_user_id": f"other-{unique}"})
    assert store.update_oauth_app(f"missing-{unique}", patch={"name": "No app"}) is None

# --------------------------------------------------------------------------
# Exactly-once money
# --------------------------------------------------------------------------


def test_credit_workspace_once_is_idempotent_per_event(
    store: Store, workspace_id: str, unique: str
) -> None:
    """Re-applying the same credit event MUST NOT credit twice.

    This is the retry path for Stripe webhooks and top-ups: the same event_id
    is delivered again after a timeout. A backend that returns True twice has
    given the customer free money. The boolean is the contract — True means
    "applied now", False means "already applied".
    """
    event = f"evt-{unique}-A"
    assert store.credit_workspace_once(workspace_id, 5_000, event) is True
    assert store.credit_workspace_once(workspace_id, 5_000, event) is False


def test_credit_workspace_once_distinguishes_events(
    store: Store, workspace_id: str, unique: str
) -> None:
    """Idempotency is keyed on the event, not the amount or workspace.

    Guards the opposite error from the test above: a backend that dedupes too
    aggressively (e.g. keys on workspace+amount) would silently swallow a
    second, legitimate top-up of the same size. The third call proves a
    rejected duplicate did not poison the dedupe state for later events.
    """
    assert store.credit_workspace_once(workspace_id, 5_000, f"evt-{unique}-A") is True
    assert store.credit_workspace_once(workspace_id, 5_000, f"evt-{unique}-A") is False
    assert store.credit_workspace_once(workspace_id, 5_000, f"evt-{unique}-B") is True


def test_guarded_debit_is_exactly_once_and_writes_one_negative_movement(
    store: Store,
    workspace_id: str,
    unique: str,
) -> None:
    assert store.credit_workspace_once(workspace_id, 100, f"evt-fund-debit-{unique}")
    event_id = f"evt-debit-{unique}"

    assert (
        store.debit_workspace_guarded(
            workspace_id,
            60,
            event_id,
            kind="verification_fee",
            authorization_id=f"auth-{unique}",
        )
        == "accepted"
    )
    assert (
        store.debit_workspace_guarded(
            workspace_id,
            60,
            event_id,
            kind="verification_fee",
        )
        == "duplicate"
    )
    summary = live_credit_summary(workspace_id, store=store)
    assert summary is not None
    assert summary["total_credits"] == 40
    movements = store.list_credit_movements(workspace_id)
    assert [(movement.kind, movement.amount_microdollars) for movement in movements] == [
        ("verification_fee", -60)
    ]
    assert movements[0].authorization_id == f"auth-{unique}"


def test_guarded_debit_never_overdraws_or_records_a_rejected_attempt(
    store: Store,
    workspace_id: str,
    unique: str,
) -> None:
    assert store.credit_workspace_once(workspace_id, 100, f"evt-fund-overdraw-{unique}")
    assert (
        store.debit_workspace_guarded(
            workspace_id,
            101,
            f"evt-overdraw-{unique}",
            kind="adjustment",
        )
        == "insufficient"
    )
    summary = live_credit_summary(workspace_id, store=store)
    assert summary is not None
    assert summary["available"] == 100
    assert store.list_credit_movements(workspace_id) == []


def test_guarded_debit_remembered_refusal_survives_topup(
    store: Store,
    workspace_id: str,
    unique: str,
) -> None:
    assert store.credit_workspace_once(workspace_id, 100, f"evt-fund-refuse-{unique}")
    event_id = f"auction_hold:refuse-{unique}"

    assert (
        store.debit_workspace_guarded(
            workspace_id,
            101,
            event_id,
            kind="auction_hold",
            remember_refusal=True,
        )
        == "refused"
    )
    before_topup = live_credit_summary(workspace_id, store=store)
    assert before_topup is not None
    assert before_topup["available"] == 100
    assert store.list_credit_movements(workspace_id) == []

    assert store.credit_workspace_once(workspace_id, 1_000, f"evt-topup-refuse-{unique}")
    assert (
        store.debit_workspace_guarded(
            workspace_id,
            101,
            event_id,
            kind="auction_hold",
            remember_refusal=True,
        )
        == "refused"
    )
    assert (
        store.debit_workspace_guarded(
            workspace_id,
            101,
            event_id,
            kind="auction_hold",
            remember_refusal=False,
        )
        == "refused"
    )
    assert (
        store.debit_workspace_guarded(
            workspace_id,
            50,
            event_id,
            kind="other_kind",
        )
        == "refused"
    )
    assert (
        store.debit_workspace_guarded(
            f"ws-other-{unique}",
            1,
            event_id,
            kind="other_kind",
        )
        == "refused"
    )
    after_topup = live_credit_summary(workspace_id, store=store)
    assert after_topup is not None
    assert after_topup["total_credits"] == 1_100
    assert after_topup["available"] == 1_100
    assert store.list_credit_movements(workspace_id) == []


def test_guarded_debit_default_forgets_insufficient_until_remembered(
    store: Store,
    workspace_id: str,
    unique: str,
) -> None:
    assert store.credit_workspace_once(workspace_id, 100, f"evt-fund-forget-{unique}")
    retry_event = f"evt-forget-retry-{unique}"

    assert (
        store.debit_workspace_guarded(
            workspace_id,
            101,
            retry_event,
            kind="auction_hold",
        )
        == "insufficient"
    )
    assert store.credit_workspace_once(workspace_id, 50, f"evt-topup-forget-{unique}")
    assert (
        store.debit_workspace_guarded(
            workspace_id,
            101,
            retry_event,
            kind="auction_hold",
        )
        == "accepted"
    )
    after_accept = live_credit_summary(workspace_id, store=store)
    assert after_accept is not None
    assert after_accept["available"] == 49

    latch_event = f"auction_hold:forget-then-refuse-{unique}"
    assert (
        store.debit_workspace_guarded(
            workspace_id,
            100,
            latch_event,
            kind="auction_hold",
        )
        == "insufficient"
    )
    assert (
        store.debit_workspace_guarded(
            workspace_id,
            100,
            latch_event,
            kind="auction_hold",
            remember_refusal=True,
        )
        == "refused"
    )
    assert store.credit_workspace_once(workspace_id, 500, f"evt-topup-latch-{unique}")
    assert (
        store.debit_workspace_guarded(
            workspace_id,
            100,
            latch_event,
            kind="auction_hold",
            remember_refusal=True,
        )
        == "refused"
    )
    assert (
        store.debit_workspace_guarded(
            workspace_id,
            100,
            latch_event,
            kind="auction_hold",
        )
        == "refused"
    )
    final_summary = live_credit_summary(workspace_id, store=store)
    assert final_summary is not None
    assert final_summary["available"] == 549
    movements = store.list_credit_movements(workspace_id)
    assert [(m.movement_id, m.amount_microdollars) for m in movements] == [(retry_event, -101)]


def test_guarded_debit_accepted_stays_duplicate_with_remember_refusal(
    store: Store,
    workspace_id: str,
    unique: str,
) -> None:
    assert store.credit_workspace_once(workspace_id, 100, f"evt-fund-dup-{unique}")
    event_id = f"auction_hold:accept-dup-{unique}"

    assert (
        store.debit_workspace_guarded(
            workspace_id,
            60,
            event_id,
            kind="auction_hold",
        )
        == "accepted"
    )
    assert (
        store.debit_workspace_guarded(
            workspace_id,
            1_000,
            event_id,
            kind="auction_hold",
            remember_refusal=True,
        )
        == "duplicate"
    )
    summary = live_credit_summary(workspace_id, store=store)
    assert summary is not None
    assert summary["available"] == 40
    movements = store.list_credit_movements(workspace_id)
    assert [(m.movement_id, m.amount_microdollars) for m in movements] == [(event_id, -60)]

    flagged_event = f"auction_hold:accept-flagged-{unique}"
    assert (
        store.debit_workspace_guarded(
            workspace_id,
            10,
            flagged_event,
            kind="auction_hold",
            remember_refusal=True,
        )
        == "accepted"
    )
    assert (
        store.debit_workspace_guarded(
            workspace_id,
            500,
            flagged_event,
            kind="auction_hold",
            remember_refusal=True,
        )
        == "duplicate"
    )
    assert (
        store.debit_workspace_guarded(
            workspace_id,
            500,
            flagged_event,
            kind="auction_hold",
            remember_refusal=False,
        )
        == "duplicate"
    )
    after = live_credit_summary(workspace_id, store=store)
    assert after is not None
    assert after["available"] == 30


def test_guarded_debit_remembered_refusal_consumes_event_id_for_credits(
    store: Store,
    workspace_id: str,
    unique: str,
) -> None:
    assert store.credit_workspace_once(workspace_id, 100, f"evt-fund-c6-{unique}")
    event_id = f"auction_hold:refuse-c6-{unique}"

    assert (
        store.debit_workspace_guarded(
            workspace_id,
            101,
            event_id,
            kind="auction_hold",
            remember_refusal=True,
        )
        == "refused"
    )
    assert store.credit_workspace_once(workspace_id, 5, event_id) is False
    summary = live_credit_summary(workspace_id, store=store)
    assert summary is not None
    assert summary["total_credits"] == 100
    assert summary["available"] == 100
    assert store.list_credit_movements(workspace_id) == []


def test_guarded_debit_remembered_refusal_without_credit_account(
    store: Store,
    unique: str,
) -> None:
    missing_workspace_id = f"ws-no-credit-account-{unique}"
    event_id = f"auction_hold:refuse-no-account-{unique}"

    assert (
        store.debit_workspace_guarded(
            missing_workspace_id,
            50,
            event_id,
            kind="auction_hold",
            remember_refusal=True,
        )
        == "refused"
    )
    assert (
        store.debit_workspace_guarded(
            missing_workspace_id,
            50,
            event_id,
            kind="auction_hold",
            remember_refusal=True,
        )
        == "refused"
    )
    assert (
        store.debit_workspace_guarded(
            missing_workspace_id,
            50,
            event_id,
            kind="auction_hold",
            remember_refusal=False,
        )
        == "refused"
    )
    assert store.list_credit_movements(missing_workspace_id) == []


def test_guarded_debit_remembered_refusal_concurrent_outcomes_are_consistent(
    store: Store,
    workspace_id: str,
    unique: str,
) -> None:
    assert store.credit_workspace_once(workspace_id, 1_000, f"evt-fund-conc-{unique}")

    def run_race(event_id: str, amount: int) -> list[str]:
        ready = threading.Barrier(8)
        outcomes: list[str] = []
        escaped: list[BaseException] = []
        result_lock = threading.Lock()

        def worker() -> None:
            ready.wait(timeout=HANG)
            try:
                outcome = store.debit_workspace_guarded(
                    workspace_id,
                    amount,
                    event_id,
                    kind="auction_hold",
                    remember_refusal=True,
                )
            except BaseException as exc:  # noqa: BLE001 - reported and re-asserted below
                with result_lock:
                    escaped.append(exc)
                return
            with result_lock:
                outcomes.append(outcome)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        assert all(not thread.is_alive() for thread in threads), "guarded debit threads hung"
        assert escaped == [], f"unexpected errors during concurrent guarded debit: {escaped!r}"
        return outcomes

    accept_event = f"auction_hold:conc-accept-{unique}"
    accept_outcomes = run_race(accept_event, 60)
    assert len(accept_outcomes) == 8
    assert accept_outcomes.count("accepted") == 1
    assert accept_outcomes.count("duplicate") == 7
    after_accept = live_credit_summary(workspace_id, store=store)
    assert after_accept is not None
    assert after_accept["available"] == 940
    movements = store.list_credit_movements(workspace_id)
    assert [(m.movement_id, m.amount_microdollars) for m in movements] == [(accept_event, -60)]

    refuse_event = f"auction_hold:conc-refuse-{unique}"
    refuse_outcomes = run_race(refuse_event, 1_000)
    assert refuse_outcomes == ["refused"] * 8
    after_refuse = live_credit_summary(workspace_id, store=store)
    assert after_refuse is not None
    assert after_refuse["available"] == 940
    assert len(store.list_credit_movements(workspace_id)) == 1

    assert store.credit_workspace_once(workspace_id, 500, f"evt-topup-conc-{unique}")
    assert (
        store.debit_workspace_guarded(
            workspace_id,
            1_000,
            refuse_event,
            kind="auction_hold",
            remember_refusal=True,
        )
        == "refused"
    )
    assert (
        store.debit_workspace_guarded(
            workspace_id,
            1_000,
            refuse_event,
            kind="auction_hold",
            remember_refusal=False,
        )
        == "refused"
    )
    after_topup = live_credit_summary(workspace_id, store=store)
    assert after_topup is not None
    assert after_topup["available"] == 1_440
    assert len(store.list_credit_movements(workspace_id)) == 1


@pytest.mark.parametrize("remember_refusal", [False, True])
def test_guarded_debit_accepts_an_amount_equal_to_the_balance(
    store: Store,
    workspace_id: str,
    unique: str,
    remember_refusal: bool,
) -> None:
    """The balance check is "at least", not "more than".

    A backend that refuses an exact-balance debit turns an affordable order
    into a permanent refusal when the flag is set.
    """
    assert store.credit_workspace_once(workspace_id, 100, f"evt-fund-exact-{unique}")
    event_id = f"auction_hold:exact-{remember_refusal}-{unique}"

    assert (
        store.debit_workspace_guarded(
            workspace_id,
            100,
            event_id,
            kind="auction_hold",
            remember_refusal=remember_refusal,
        )
        == "accepted"
    )
    summary = live_credit_summary(workspace_id, store=store)
    assert summary is not None
    assert summary["available"] == 0
    assert [
        (m.movement_id, m.amount_microdollars)
        for m in store.list_credit_movements(workspace_id)
    ] == [(event_id, -100)]
    for remember in (True, False):
        assert (
            store.debit_workspace_guarded(
                workspace_id,
                100,
                event_id,
                kind="auction_hold",
                remember_refusal=remember,
            )
            == "duplicate"
        )
    assert len(store.list_credit_movements(workspace_id)) == 1


@pytest.mark.parametrize("amount", [0, -1])
def test_guarded_debit_rejects_a_non_positive_amount_before_looking_at_the_event_id(
    store: Store,
    workspace_id: str,
    unique: str,
    amount: int,
) -> None:
    """The answers of the contract are for positive amounts only.

    Validation comes first on every backend, so a zero or negative amount is
    an error even for an id that was already accepted or remembered as refused,
    and it changes nothing.
    """
    assert store.credit_workspace_once(workspace_id, 100, f"evt-fund-nonpos-{unique}")
    accepted_id = f"auction_hold:nonpos-accepted-{amount}-{unique}"
    refused_id = f"auction_hold:nonpos-refused-{amount}-{unique}"
    fresh_id = f"auction_hold:nonpos-fresh-{amount}-{unique}"
    assert (
        store.debit_workspace_guarded(workspace_id, 60, accepted_id, kind="auction_hold")
        == "accepted"
    )
    assert (
        store.debit_workspace_guarded(
            workspace_id, 1_000, refused_id, kind="auction_hold", remember_refusal=True
        )
        == "refused"
    )

    for event_id in (accepted_id, refused_id, fresh_id):
        for remember in (False, True):
            with pytest.raises(ValueError, match="amount_must_be_positive"):
                store.debit_workspace_guarded(
                    workspace_id,
                    amount,
                    event_id,
                    kind="auction_hold",
                    remember_refusal=remember,
                )

    summary = live_credit_summary(workspace_id, store=store)
    assert summary is not None
    assert summary["available"] == 40
    assert [
        (m.movement_id, m.amount_microdollars)
        for m in store.list_credit_movements(workspace_id)
    ] == [(accepted_id, -60)]
    # The rejected calls recorded nothing: the fresh id is still usable, and
    # the other two answer as before.
    assert (
        store.debit_workspace_guarded(workspace_id, 10, fresh_id, kind="auction_hold")
        == "accepted"
    )
    assert (
        store.debit_workspace_guarded(workspace_id, 60, accepted_id, kind="auction_hold")
        == "duplicate"
    )
    assert (
        store.debit_workspace_guarded(workspace_id, 60, refused_id, kind="auction_hold")
        == "refused"
    )


def test_guarded_debit_remembered_refusal_lives_in_the_event_id_marker(
    store: Store,
    workspace_id: str,
    unique: str,
) -> None:
    """The refusal is one field on the record that already marks the id as used.

    There is no second record to fall out of step with the first: a remembered
    refusal is the id's marker saying ``"outcome": "refused"`` and naming the
    workspace it was decided for, and an accepted debit's marker has no
    outcome. The memory store keeps the same two facts as two sets.
    """
    assert store.credit_workspace_once(workspace_id, 100, f"evt-fund-marker-{unique}")
    refused_id = f"auction_hold:marker-refused-{unique}"
    accepted_id = f"auction_hold:marker-accepted-{unique}"
    assert (
        store.debit_workspace_guarded(
            workspace_id, 1_000, refused_id, kind="auction_hold", remember_refusal=True
        )
        == "refused"
    )
    assert (
        store.debit_workspace_guarded(
            workspace_id, 60, accepted_id, kind="auction_hold", remember_refusal=True
        )
        == "accepted"
    )

    read_entity = getattr(store, "_read_entity", None)
    if read_entity is None:
        used = store.stripe_events  # type: ignore[attr-defined]
        refused = store.refused_debit_events  # type: ignore[attr-defined]
        assert refused_id in used and refused_id in refused
        assert accepted_id in used and accepted_id not in refused
        return
    refused_marker = read_entity("stripe_event", refused_id, dict)
    assert refused_marker is not None
    assert refused_marker["outcome"] == "refused"
    assert refused_marker["workspace_id"] == workspace_id
    assert refused_marker["created_at"]
    assert set(refused_marker) == {"created_at", "workspace_id", "outcome"}
    accepted_marker = read_entity("stripe_event", accepted_id, dict)
    assert accepted_marker is not None
    assert accepted_marker["workspace_id"] == workspace_id
    assert set(accepted_marker) == {"created_at", "workspace_id"}


def _race(calls: list[Callable[[], object]]) -> list[object]:
    """Run the calls from one start barrier; return their results in call order."""
    ready = threading.Barrier(len(calls))
    results: list[object] = [None] * len(calls)
    escaped: list[BaseException] = []
    result_lock = threading.Lock()

    def worker(index: int, call: Callable[[], object]) -> None:
        ready.wait(timeout=HANG)
        try:
            result = call()
        except BaseException as exc:  # noqa: BLE001 - reported and re-asserted below
            with result_lock:
                escaped.append(exc)
            return
        with result_lock:
            results[index] = result

    threads = [
        threading.Thread(target=worker, args=(index, call)) for index, call in enumerate(calls)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert all(not thread.is_alive() for thread in threads), "racing calls hung"
    assert escaped == [], f"unexpected errors during the race: {escaped!r}"
    return results


def test_guarded_debit_mixed_concurrent_callers_agree_on_one_first_outcome(
    store: Store,
    workspace_id: str,
    unique: str,
) -> None:
    """Affordable and unaffordable callers share one event id.

    Whichever decides first settles the id for everyone: either one caller is
    accepted and the rest see a duplicate, or the id is refused for all. An
    acceptance beside a remembered refusal is money taken for an order that
    was rejected.
    """
    assert store.credit_workspace_once(workspace_id, 1_000, f"evt-fund-mixed-{unique}")
    event_id = f"auction_hold:mixed-{unique}"

    def debit(amount: int) -> Callable[[], object]:
        return lambda: store.debit_workspace_guarded(
            workspace_id,
            amount,
            event_id,
            kind="auction_hold",
            remember_refusal=True,
        )

    outcomes = _race([debit(60), debit(1_001)] * 4)

    summary = live_credit_summary(workspace_id, store=store)
    assert summary is not None
    movements = [
        (m.movement_id, m.amount_microdollars)
        for m in store.list_credit_movements(workspace_id)
    ]
    if "accepted" in outcomes:
        assert sorted(outcomes) == ["accepted"] + ["duplicate"] * 7
        assert summary["available"] == 940
        assert movements == [(event_id, -60)]
        settled = "duplicate"
    else:
        assert outcomes == ["refused"] * 8
        assert summary["available"] == 1_000
        assert movements == []
        settled = "refused"
    for amount in (60, 1_001):
        for remember in (True, False):
            assert (
                store.debit_workspace_guarded(
                    workspace_id,
                    amount,
                    event_id,
                    kind="auction_hold",
                    remember_refusal=remember,
                )
                == settled
            )
    after = live_credit_summary(workspace_id, store=store)
    assert after is not None
    assert after["available"] == summary["available"]


@pytest.mark.parametrize(
    ("debit_amount", "debit_wins_as"), [(60, "accepted"), (101, "refused")]
)
def test_guarded_debit_racing_a_credit_under_one_event_id_applies_exactly_one(
    store: Store,
    workspace_id: str,
    unique: str,
    debit_amount: int,
    debit_wins_as: str,
) -> None:
    """A guarded debit and a once-only credit that share an event id.

    Exactly one operation owns the id. If the credit wins, every debit sees a
    duplicate; if a debit wins (accepted, or refused and remembered), no
    credit applies. A remembered refusal beside an applied credit, or an
    accepted debit beside one, means the id was used twice.
    """
    assert store.credit_workspace_once(workspace_id, 100, f"evt-fund-shared-{unique}")
    event_id = f"auction_hold:shared-{debit_wins_as}-{unique}"

    def debit() -> object:
        return store.debit_workspace_guarded(
            workspace_id,
            debit_amount,
            event_id,
            kind="auction_hold",
            remember_refusal=True,
        )

    def credit() -> object:
        return store.credit_workspace_once(workspace_id, 500, event_id)

    results = _race([debit, credit] * 4)
    debits = results[0::2]
    credits = results[1::2]

    summary = live_credit_summary(workspace_id, store=store)
    assert summary is not None
    debit_movements = [
        m.amount_microdollars
        for m in store.list_credit_movements(workspace_id)
        if m.amount_microdollars < 0
    ]
    if True in credits:
        assert credits.count(True) == 1
        assert debits == ["duplicate"] * 4
        assert summary["available"] == 600
        assert debit_movements == []
    else:
        assert credits == [False] * 4
        if debit_wins_as == "accepted":
            assert sorted(debits) == ["accepted"] + ["duplicate"] * 3
            assert summary["available"] == 100 - debit_amount
            assert debit_movements == [-debit_amount]
        else:
            assert debits == ["refused"] * 4
            assert summary["available"] == 100
            assert debit_movements == []
    assert store.credit_workspace_once(workspace_id, 500, event_id) is False
    after = live_credit_summary(workspace_id, store=store)
    assert after is not None
    assert after["available"] == summary["available"]


def test_guarded_debit_remember_refusal_enforces_kind_prefix_namespace(
    store: Store,
    workspace_id: str,
    unique: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C10: with remember_refusal=True, event_id must start with '<kind>:' + non-empty.

    Checked right after the positive-amount check and before the event id is
    looked at, for fresh, already-accepted, and already-refused ids alike.
    Without the flag, the same ids remain accepted as before.

    The test lists two kinds of its own as kinds that may remember a refusal,
    so that every id it invents is new on a database that is never reset. The
    list itself is the subject of the next test.
    """
    assert store.credit_workspace_once(workspace_id, 200, f"evt-fund-c10-{unique}")
    debit_kind = f"auction_hold_{unique}"
    other_kind = f"other_kind_{unique}"
    monkeypatch.setattr(
        money, "REMEMBERED_REFUSAL_KINDS", frozenset({debit_kind, other_kind})
    )

    # Fresh invalid ids: bare, other kind's prefix, exact "<kind>:", and kind without colon.
    # Use an unaffordable amount (500) so a missing guard would record a refusal.
    fresh_bad_ids = [
        f"bare-{unique}",
        f"{other_kind}:fresh-{unique}",
        f"{debit_kind}:",
        f"{debit_kind}-no-colon-{unique}",
        # The prefix must be at the very start, spelled exactly.
        f"x-{debit_kind}:inside-{unique}",
        f" {debit_kind}:leading-space-{unique}",
        f"{debit_kind.upper()}:other-case-{unique}",
    ]
    assert debit_kind.upper() != debit_kind
    for bad_id in fresh_bad_ids:
        with pytest.raises(ValueError, match="event_id_must_start_with_kind"):
            store.debit_workspace_guarded(
                workspace_id,
                500,
                bad_id,
                kind=debit_kind,
                remember_refusal=True,
            )

    # Non-positive amount still raises before the C10 check.
    with pytest.raises(ValueError, match="amount_must_be_positive"):
        store.debit_workspace_guarded(
            workspace_id,
            0,
            f"bare-nonpos-{unique}",
            kind=debit_kind,
            remember_refusal=True,
        )

    # An empty kind is not a listed kind, whatever the id looks like.
    with pytest.raises(ValueError, match="kind_cannot_remember_refusal"):
        store.debit_workspace_guarded(
            workspace_id,
            10,
            f":empty-kind-{unique}",
            kind="",
            remember_refusal=True,
        )

    assert store.list_credit_movements(workspace_id) == []

    # Without the flag, all these shapes are still accepted (proving the rejected
    # calls recorded nothing and the unflagged contract did not tighten).
    for bad_id in fresh_bad_ids:
        assert (
            store.debit_workspace_guarded(
                workspace_id,
                10,
                bad_id,
                kind=debit_kind,
            )
            == "accepted"
        )

    # Already-accepted ids that violate debit_kind still raise with the flag.
    accepted_other = f"{other_kind}:accepted-{unique}"
    assert (
        store.debit_workspace_guarded(
            workspace_id,
            10,
            accepted_other,
            kind=other_kind,
            remember_refusal=True,
        )
        == "accepted"
    )
    for bad_accepted_id in [*fresh_bad_ids, accepted_other]:
        with pytest.raises(ValueError, match="event_id_must_start_with_kind"):
            store.debit_workspace_guarded(
                workspace_id,
                10,
                bad_accepted_id,
                kind=debit_kind,
                remember_refusal=True,
            )

    # Already-refused id under another kind still raises with the flag for debit_kind,
    # and still answers "refused" without the flag (C3).
    refused_other = f"{other_kind}:refused-{unique}"
    assert (
        store.debit_workspace_guarded(
            workspace_id,
            500,
            refused_other,
            kind=other_kind,
            remember_refusal=True,
        )
        == "refused"
    )
    with pytest.raises(ValueError, match="event_id_must_start_with_kind"):
        store.debit_workspace_guarded(
            workspace_id,
            10,
            refused_other,
            kind=debit_kind,
            remember_refusal=True,
        )
    assert (
        store.debit_workspace_guarded(
            workspace_id,
            10,
            refused_other,
            kind=debit_kind,
            remember_refusal=False,
        )
        == "refused"
    )

    # One character after the colon is enough.
    shortest = f"{debit_kind}:x"
    assert (
        store.debit_workspace_guarded(
            workspace_id,
            10,
            shortest,
            kind=debit_kind,
            remember_refusal=True,
        )
        == "accepted"
    )

    summary = live_credit_summary(workspace_id, store=store)
    assert summary is not None
    # Ten each for the ids accepted without the flag, for accepted_other and
    # for the shortest id.
    accepted = len(fresh_bad_ids) + 2
    assert accepted == 9
    assert summary["available"] == 200 - 10 * accepted
    assert len(store.list_credit_movements(workspace_id)) == accepted


@pytest.mark.parametrize(
    "kind",
    [
        "stripe_checkout",
        "paypal_capture",
        "adyen_checkout",
        "x402",
        "lifetime_backfill",
        "trust-backfill",
        "verification_fee",
        "AUCTION_HOLD",
        "auction_hold ",
        "auction_hold:",
        "auction_hol",
    ],
)
def test_guarded_debit_remembers_refusals_only_for_listed_kinds(
    store: Store,
    workspace_id: str,
    unique: str,
    kind: str,
) -> None:
    """Only a kind in ``money.REMEMBERED_REFUSAL_KINDS`` may remember a refusal.

    Payment reconciliation reads a marker under a payment's evidence id
    (``stripe_checkout:<id>``, ``paypal_capture:<id>``, ``x402:<id>`` and the
    like) as "credited". If a guarded debit of such a kind could remember a
    refusal under such an id, the payment's own credit would later be turned
    away as a replay. So the kind is refused before the event id is looked at,
    nothing is recorded, and the id stays new for the operation that owns it.
    """
    assert kind not in money.REMEMBERED_REFUSAL_KINDS
    assert store.credit_workspace_once(workspace_id, 100, f"evt-fund-kinds-{unique}")
    evidence_id = f"{kind}:{unique}"
    listed_kind_id = f"auction_hold:wrong-kind-{unique}"

    # The id has this kind's prefix, the amount is not affordable: without the
    # rule this call would remember a refusal under ``evidence_id``.
    for event_id, amount in ((evidence_id, 101), (evidence_id, 60), (listed_kind_id, 101)):
        with pytest.raises(ValueError, match="kind_cannot_remember_refusal"):
            store.debit_workspace_guarded(
                workspace_id,
                amount,
                event_id,
                kind=kind,
                remember_refusal=True,
            )
    # The amount is still judged first.
    with pytest.raises(ValueError, match="amount_must_be_positive"):
        store.debit_workspace_guarded(
            workspace_id,
            0,
            evidence_id,
            kind=kind,
            remember_refusal=True,
        )
    assert store.list_credit_movements(workspace_id) == []
    before = live_credit_summary(workspace_id, store=store)
    assert before is not None
    assert before["available"] == 100

    # Without the flag the kind is as free as before, and a short balance
    # records nothing.
    assert (
        store.debit_workspace_guarded(workspace_id, 101, evidence_id, kind=kind)
        == "insufficient"
    )

    # The payment's credit under that id is new, and is granted once.
    assert store.credit_workspace_once(workspace_id, 100, evidence_id) is True
    assert store.credit_workspace_once(workspace_id, 100, evidence_id) is False
    after = live_credit_summary(workspace_id, store=store)
    assert after is not None
    assert after["available"] == 200


def test_guarded_debit_without_flag_missing_credit_account_answers_insufficient(
    store: Store,
    workspace_id: str,
    unique: str,
) -> None:
    """F5a: without the flag, a missing credit account answers insufficient and records nothing."""
    missing_workspace_id = f"ws-no-credit-unflagged-{unique}"
    event_id = f"evt-no-account-unflagged-{unique}"

    assert (
        store.debit_workspace_guarded(
            missing_workspace_id,
            50,
            event_id,
            kind="auction_hold",
        )
        == "insufficient"
    )
    assert (
        store.debit_workspace_guarded(
            missing_workspace_id,
            50,
            event_id,
            kind="auction_hold",
        )
        == "insufficient"
    )
    assert store.list_credit_movements(missing_workspace_id) == []

    # Nothing was recorded under event_id: the same id is still fresh on a funded workspace.
    assert store.credit_workspace_once(workspace_id, 100, f"evt-fund-noacct-unflagged-{unique}")
    assert (
        store.debit_workspace_guarded(
            workspace_id,
            50,
            event_id,
            kind="auction_hold",
        )
        == "accepted"
    )
    summary = live_credit_summary(workspace_id, store=store)
    assert summary is not None
    assert summary["available"] == 50


def test_guarded_debit_remembered_refusal_consumes_id_across_once_only_operations(
    store: Store,
    user_id: str,
    workspace_id: str,
    unique: str,
) -> None:
    """F5b (C6): a remembered refusal consumes the event id for all shared once-only operations."""
    assert store.credit_workspace_once(workspace_id, 100, f"evt-fund-c6-all-{unique}")
    store.ensure_earnings_account(user_id)
    assert store.credit_user_earnings(user_id, 100, f"evt-earn-seed-c6-{unique}")

    def remember_refusal(suffix: str) -> str:
        event_id = f"auction_hold:c6-{suffix}-{unique}"
        assert (
            store.debit_workspace_guarded(
                workspace_id,
                101,
                event_id,
                kind="auction_hold",
                remember_refusal=True,
            )
            == "refused"
        )
        return event_id

    # 1. credit_user_earnings -> False, no earnings or user movement added.
    earnings_id = remember_refusal("earnings")
    assert store.credit_user_earnings(user_id, 50, earnings_id) is False
    assert store.earnings_summary(user_id) == {
        "total_earned": 100,
        "total_transferred": 0,
        "available": 100,
    }
    assert [m.movement_id for m in store.list_credit_movements(f"user:{user_id}")] == [
        f"evt-earn-seed-c6-{unique}"
    ]

    # 2. transfer_earnings_to_workspace -> "duplicate", neither earnings nor workspace changes.
    transfer_id = remember_refusal("transfer")
    assert store.transfer_earnings_to_workspace(user_id, workspace_id, 50, transfer_id) == "duplicate"
    assert store.earnings_summary(user_id) == {
        "total_earned": 100,
        "total_transferred": 0,
        "available": 100,
    }
    summary_after_transfer = live_credit_summary(workspace_id, store=store)
    assert summary_after_transfer is not None
    assert summary_after_transfer["total_credits"] == 100
    assert store.list_credit_movements(workspace_id) == []

    # 3. add_lifetime_topup -> False, lifetime topup stays 0.
    topup_id = remember_refusal("topup")
    assert store.add_lifetime_topup(user_id, 25, topup_id) is False
    assert store.get_lifetime_topup_microdollars(user_id) == 0

    # 4. credit_workspace_typed_direct -> False, workspace balance and movements unchanged.
    direct_id = remember_refusal("direct")
    assert (
        store.credit_workspace_typed_direct(
            workspace_id,
            50,
            direct_id,
            provenance=CreditProvenance.system_grant(),
        )
        is False
    )
    summary_after_direct = live_credit_summary(workspace_id, store=store)
    assert summary_after_direct is not None
    assert summary_after_direct["total_credits"] == 100
    assert summary_after_direct["available"] == 100
    assert store.list_credit_movements(workspace_id) == []


@pytest.mark.parametrize("remember_exact", [False, True])
def test_guarded_debit_counts_booked_usage_and_reservations_in_available_balance(
    store: Store,
    workspace_id: str,
    unique: str,
    remember_exact: bool,
) -> None:
    """F5c: the balance check uses total_credits - total_usage - reserved, not total_credits."""
    kh = _credit_and_key(store, workspace_id, unique, 100)
    # Book 30 in usage.
    if hasattr(store, "authorize_gateway_typed"):
        outcome, auth = store.authorize_gateway_typed(  # type: ignore[attr-defined]
            workspace_id=workspace_id,
            key_hash=kh,
            estimate=30,
            has_credit_candidate=True,
            reservation_usage_type="Credits",
            model_id="test/model",
            provider="test",
            requested_model_id="test/model",
            candidate_model_ids=["test/model"],
            region="us",
            endpoint_id="test/model@test",
            candidate_endpoint_ids=["test/model@test"],
            idempotency_key=None,
            idempotency_fingerprint=None,
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        assert outcome == "accepted" and auth is not None
        assert (
            store.typed_finalize_gateway_authorization(  # type: ignore[attr-defined]
                auth.id,
                success=True,
                actual_microdollars=30,
                selected_usage_type="Credits",
            )
            is True
        )
    else:
        hold = store.reserve(workspace_id, kh, 30)
        store.settle(hold.id, 30)

    # Hold 25 in active reservations -> available = 100 - 30 - 25 = 45.
    release_hold = reserve_for_transfer(store, workspace_id, 25)
    try:
        before = live_credit_summary(workspace_id, store=store)
        assert before is not None
        assert before["total_credits"] == 100
        assert before["total_usage"] == 30
        assert before["reserved"] == 25
        assert before["available"] == 45

        # 46 <= (100 - 30 = 70) and 46 <= (100 - 25 = 75), so both usage AND reserved
        # must be deducted for 46 to be rejected.
        unflagged_id = f"evt-avail-short-{remember_exact}-{unique}"
        assert (
            store.debit_workspace_guarded(
                workspace_id,
                46,
                unflagged_id,
                kind="auction_hold",
            )
            == "insufficient"
        )
        refused_id = f"auction_hold:avail-refuse-{remember_exact}-{unique}"
        assert (
            store.debit_workspace_guarded(
                workspace_id,
                46,
                refused_id,
                kind="auction_hold",
                remember_refusal=True,
            )
            == "refused"
        )

        # Exact available balance (45) must be accepted with either flag value.
        exact_id = f"auction_hold:avail-exact-{remember_exact}-{unique}"
        assert (
            store.debit_workspace_guarded(
                workspace_id,
                45,
                exact_id,
                kind="auction_hold",
                remember_refusal=remember_exact,
            )
            == "accepted"
        )
        after = live_credit_summary(workspace_id, store=store)
        assert after is not None
        assert after["total_credits"] == 55
        assert after["total_usage"] == 30
        assert after["reserved"] == 25
        assert after["available"] == 0
    finally:
        release_hold()

    # Releasing the reservation restores 25 of available balance; the remembered refusal holds.
    assert (
        store.debit_workspace_guarded(
            workspace_id,
            10,
            refused_id,
            kind="auction_hold",
            remember_refusal=True,
        )
        == "refused"
    )


def test_guarded_debit_remembered_refusal_without_credit_account_survives_funding(
    store: Store,
    user_id: str,
    unique: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F5d: after a refusal for a workspace with no credit account, funding it changes nothing."""
    planned_uuid = uuid.uuid4()
    planned_workspace_id = str(planned_uuid)
    event_id = f"auction_hold:noacct-funded-{unique}"
    assert store.get_credit_account(planned_workspace_id) is None

    assert (
        store.debit_workspace_guarded(
            planned_workspace_id,
            50,
            event_id,
            kind="auction_hold",
            remember_refusal=True,
        )
        == "refused"
    )

    # Now materialize that exact workspace id with a credit account and fund it.
    real_uuid4 = uuid.uuid4
    used_planned = False

    def next_uuid() -> uuid.UUID:
        nonlocal used_planned
        if not used_planned:
            used_planned = True
            return planned_uuid
        return real_uuid4()

    monkeypatch.setattr(uuid, "uuid4", next_uuid)
    workspace = store.create_workspace(
        user_id,
        f"funded-after-refusal-{unique}",
        trial_credit_microdollars=0,
    )
    monkeypatch.undo()
    assert workspace.id == planned_workspace_id
    assert store.credit_workspace_once(
        planned_workspace_id, 500, f"evt-fund-after-noacct-{unique}"
    )

    for remember in (True, False):
        assert (
            store.debit_workspace_guarded(
                planned_workspace_id,
                50,
                event_id,
                kind="auction_hold",
                remember_refusal=remember,
            )
            == "refused"
        )
    summary = live_credit_summary(planned_workspace_id, store=store)
    assert summary is not None
    assert summary["available"] == 500
    assert store.list_credit_movements(planned_workspace_id) == []

    # A different event id on the now-funded workspace succeeds.
    assert (
        store.debit_workspace_guarded(
            planned_workspace_id,
            50,
            f"auction_hold:noacct-other-{unique}",
            kind="auction_hold",
            remember_refusal=True,
        )
        == "accepted"
    )


def test_guarded_debit_race_with_different_amounts_agrees_on_outcome_and_balance(
    store: Store,
    workspace_id: str,
    unique: str,
) -> None:
    """F5e: racing one event id with different amounts yields one accepted+duplicates or all refused."""
    assert store.credit_workspace_once(workspace_id, 940, f"evt-fund-diff-amt-{unique}")
    event_id = f"auction_hold:diff-amt-{unique}"
    amounts = [500, 1_000, 300, 1_200, 500, 1_000, 300, 1_200]

    def debit(amount: int) -> Callable[[], object]:
        return lambda: store.debit_workspace_guarded(
            workspace_id,
            amount,
            event_id,
            kind="auction_hold",
            remember_refusal=True,
        )

    outcomes = _race([debit(amount) for amount in amounts])
    summary = live_credit_summary(workspace_id, store=store)
    assert summary is not None
    movements = [
        (m.movement_id, m.amount_microdollars)
        for m in store.list_credit_movements(workspace_id)
    ]

    if "accepted" in outcomes:
        assert outcomes.count("accepted") == 1
        assert outcomes.count("duplicate") == len(amounts) - 1
        assert "refused" not in outcomes
        winner_amount = amounts[outcomes.index("accepted")]
        assert winner_amount <= 940
        assert summary["available"] == 940 - winner_amount
        assert movements == [(event_id, -winner_amount)]
    else:
        assert outcomes == ["refused"] * len(amounts)
        assert summary["available"] == 940
        assert movements == []


def test_user_earnings_seed_and_payout_are_idempotent(
    store: Store,
    user_id: str,
    unique: str,
) -> None:
    store.ensure_earnings_account(user_id)
    assert store.earnings_summary(user_id) == {
        "total_earned": 0,
        "total_transferred": 0,
        "available": 0,
    }
    event_id = f"custom_model_payout:auth-{unique}"
    assert store.credit_user_earnings(
        user_id,
        75,
        event_id,
        custom_model_id="model-a",
        payer_workspace_id="ws-payer",
    )
    assert not store.credit_user_earnings(user_id, 75, event_id)
    assert store.earnings_summary(user_id) == {
        "total_earned": 75,
        "total_transferred": 0,
        "available": 75,
    }
    movement = store.list_credit_movements(f"user:{user_id}")[0]
    assert movement.kind == "custom_model_payout"
    assert movement.amount_microdollars == 75
    assert movement.counterparty_account_id == "ws-payer"
    assert movement.custom_model_id == "model-a"
    assert movement.authorization_id == f"auth-{unique}"


def test_user_earnings_credit_seeds_an_absent_account(
    store: Store,
    user_id: str,
    unique: str,
) -> None:
    assert store.credit_user_earnings(user_id, 9, f"evt-bare-payout-{unique}")
    assert store.earnings_summary(user_id)["available"] == 9


def test_app_markup_movement_kind_round_trips(
    store: Store, user_id: str, unique: str
) -> None:
    event_id = f"app_markup_payout:auth-{unique}"
    assert store.credit_user_earnings(
        user_id,
        70,
        event_id,
        custom_model_id=f"app-{unique}",
        payer_workspace_id=f"payer-{unique}",
    )
    movement = store.list_credit_movements(f"user:{user_id}")[0]
    assert movement.kind == "app_markup_payout"
    assert movement.authorization_id == f"auth-{unique}"
    assert movement.custom_model_id == f"app-{unique}"


def test_generation_app_markup_field_round_trips(
    store: Store, workspace_id: str, unique: str
) -> None:
    generation = Generation(
        id=f"gen-{unique}",
        request_id=f"req-{unique}",
        workspace_id=workspace_id,
        key_hash=f"key-{unique}",
        model="openai/gpt-5.4-nano",
        provider_name="OpenAI",
        app="conformance",
        app_id=f"app-{unique}",
        app_markup_microdollars=37,
        tokens_prompt=10,
        tokens_completion=5,
        total_cost_microdollars=137,
        usage_type=UsageType.CREDITS,
        speed_tokens_per_second=10.0,
        finish_reason="stop",
        status="success",
        streamed=False,
    )
    try:
        store.add_generation(generation)
    except NotImplementedError:
        pytest.skip("backend does not implement generation writes")
    loaded = store.get_generation(generation.id)
    assert loaded is not None
    assert loaded.app_markup_microdollars == 37
    assert loaded.app_id == f"app-{unique}"


def test_transfer_earnings_is_atomic_idempotent_and_visible_in_workspace(
    store: Store,
    user_id: str,
    workspace_id: str,
    unique: str,
) -> None:
    assert store.credit_user_earnings(user_id, 100, f"evt-transfer-fund-{unique}")
    event_id = f"evt-transfer-{unique}"
    assert store.transfer_earnings_to_workspace(user_id, workspace_id, 60, event_id) == "accepted"
    assert store.transfer_earnings_to_workspace(user_id, workspace_id, 60, event_id) == "duplicate"
    assert store.earnings_summary(user_id) == {
        "total_earned": 100,
        "total_transferred": 60,
        "available": 40,
    }
    summary = live_credit_summary(workspace_id, store=store)
    assert summary is not None
    assert summary["total_credits"] == 60
    user_movements = store.list_credit_movements(f"user:{user_id}", kinds=["earnings_transfer_out"])
    workspace_movements = store.list_credit_movements(workspace_id, kinds=["earnings_transfer_in"])
    assert len(user_movements) == len(workspace_movements) == 1
    assert user_movements[0].amount_microdollars == -60
    assert user_movements[0].counterparty_account_id == workspace_id
    assert workspace_movements[0].amount_microdollars == 60
    assert workspace_movements[0].counterparty_account_id == f"user:{user_id}"


def test_user_credit_transfer_is_atomic_idempotent_reserved_safe_and_conserving(
    store: Store,
    user_id: str,
    workspace_id: str,
    unique: str,
) -> None:
    recipient = store.ensure_user(
        f"recipient-{unique}",
        f"recipient-{unique}@example.com",
        trial_credit_microdollars=0,
    )
    recipient_workspace = store.create_workspace(
        recipient.id,
        f"recipient-{unique}",
        trial_credit_microdollars=0,
    )
    assert store.credit_workspace_once(
        workspace_id, 100, f"evt-user-transfer-fund-{unique}"
    )
    release_hold = reserve_for_transfer(store, workspace_id, 40)
    transfer_id = f"user-transfer-{unique}"
    when = dt.datetime(2026, 9, 5, 12, tzinfo=dt.UTC)
    outcome, first = store.transfer_workspace_credits(
        workspace_id,
        recipient_workspace.id,
        60,
        transfer_id,
        daily_cap_microdollars=75,
        now=when,
    )
    replay, repeated = store.transfer_workspace_credits(
        workspace_id,
        recipient_workspace.id,
        60,
        transfer_id,
        daily_cap_microdollars=75,
        now=when,
    )
    assert outcome == "accepted"
    assert replay == "duplicate"
    assert first == repeated
    sender = live_credit_summary(workspace_id, store=store)
    receiver = live_credit_summary(recipient_workspace.id, store=store)
    assert sender is not None and sender["available"] == 0
    assert receiver is not None and receiver["available"] == 60
    outgoing = store.list_credit_movements(workspace_id, kinds=["user_transfer_out"])
    incoming = store.list_credit_movements(
        recipient_workspace.id, kinds=["user_transfer_in"]
    )
    assert len(outgoing) == len(incoming) == 1
    assert outgoing[0].amount_microdollars + incoming[0].amount_microdollars == 0
    capped, capped_movement = store.transfer_workspace_credits(
        workspace_id,
        recipient_workspace.id,
        16,
        f"user-transfer-capped-{unique}",
        daily_cap_microdollars=75,
        now=when,
    )
    assert (capped, capped_movement) == ("daily_limit", None)
    assert len(store.list_credit_movements(workspace_id, kinds=["user_transfer_out"])) == 1
    refused_id = f"user-transfer-insufficient-{unique}"
    refused, _ = store.transfer_workspace_credits(
        workspace_id, recipient_workspace.id, 1, refused_id,
        daily_cap_microdollars=75, now=when,
    )
    assert refused == "insufficient"
    assert len(store.list_credit_movements(workspace_id, kinds=["user_transfer_out"])) == 1
    release_hold()
    retried, _ = store.transfer_workspace_credits(
        workspace_id, recipient_workspace.id, 1, refused_id,
        daily_cap_microdollars=75, now=when,
    )
    assert retried == "accepted"
    rolled, _ = store.transfer_workspace_credits(
        workspace_id,
        recipient_workspace.id,
        16,
        f"user-transfer-capped-{unique}",
        daily_cap_microdollars=75,
        now=when + dt.timedelta(days=1),
    )
    assert rolled == "accepted"


def test_routable_profile_is_user_scoped_and_company_unique(
    store: Store,
    user_id: str,
    unique: str,
) -> None:
    profile = RoutablePayoutProfile(
        user_id=user_id,
        routable_company_id=f"company-{unique}",
        company_status="accepted",
        payment_method_id=f"bank-{unique}",
        payment_method_type="bank",
    )

    assert store.upsert_routable_payout_profile(profile) == profile
    assert store.get_routable_payout_profile(user_id) == profile
    assert store.get_routable_payout_profile_by_company(profile.routable_company_id) == profile

    with pytest.raises(StoreConflict, match="already linked"):
        store.upsert_routable_payout_profile(
            RoutablePayoutProfile(
                user_id=f"other-{unique}",
                routable_company_id=profile.routable_company_id,
                company_status="accepted",
            )
        )

    replacement = RoutablePayoutProfile(
        user_id=user_id,
        routable_company_id=f"company-replacement-{unique}",
        company_status="accepted",
    )
    assert store.upsert_routable_payout_profile(replacement) == replacement
    assert store.get_routable_payout_profile_by_company(profile.routable_company_id) is None
    assert store.get_routable_payout_profile_by_company(
        replacement.routable_company_id
    ) == replacement


def test_earnings_cashout_lifecycle_is_exact_and_restart_safe(
    store: Store,
    user_id: str,
    unique: str,
) -> None:
    amount = 100_000_000
    assert store.credit_user_earnings(
        user_id,
        3 * amount,
        f"cashout-funding-{unique}",
    )
    payout_id = f"po-{unique}"
    company_id = f"company-{unique}"
    payment_method_id = f"bank-{unique}"
    cashout = EarningsCashout(
        id=payout_id,
        user_id=user_id,
        amount_microdollars=amount,
        state="reserved",
        balance_status="reserved",
        idempotency_fingerprint=payout_request_fingerprint(
            user_id=user_id,
            amount_microdollars=amount,
            routable_company_id=company_id,
            payment_method_id=payment_method_id,
        ),
        routable_idempotency_key=f"routable-{unique}",
        external_id=f"external-{unique}",
        routable_company_id=company_id,
        payment_method_id=payment_method_id,
    )
    idempotency_id = payout_idempotency_entity_id(user_id, f"request-{unique}")

    assert store.reserve_earnings_cashout(
        cashout,
        idempotency_entity_id=idempotency_id,
    ) == ("accepted", cashout)
    assert store.reserve_earnings_cashout(
        cashout,
        idempotency_entity_id=idempotency_id,
    ) == ("duplicate", cashout)
    assert store.earnings_summary(user_id)["available"] == 2 * amount
    assert store.get_earnings_cashout(user_id, payout_id) == cashout
    assert store.get_earnings_cashout_by_external_id(cashout.external_id) == cashout

    payable_id = f"payable-{unique}"
    pending = store.mark_earnings_cashout(
        user_id,
        payout_id,
        state="pending",
        routable_payable_id=payable_id,
        routable_status="pending",
        increment_attempts=True,
    )
    assert pending is not None
    assert pending.attempts == 1
    assert store.get_earnings_cashout_by_routable_payable(payable_id) == pending
    # A delayed create rejection must not undo a reconciled payable.
    assert store.release_earnings_cashout(
        user_id, payout_id, state="rejected"
    ) == ("unconfirmed", pending)
    assert store.earnings_summary(user_id)["available"] == 2 * amount

    failed = store.mark_earnings_cashout(
        user_id,
        payout_id,
        state="failed",
        routable_status="failed",
    )
    assert failed is not None
    assert failed.balance_status == "reserved"
    assert store.earnings_summary(user_id)["available"] == 2 * amount

    outcome, canceled = store.release_earnings_cashout(
        user_id,
        payout_id,
        state="canceled",
        routable_status="canceled",
    )
    assert outcome == "released"
    assert canceled is not None
    assert canceled.balance_revision == 1
    assert store.earnings_summary(user_id)["available"] == 3 * amount
    assert store.release_earnings_cashout(
        user_id,
        payout_id,
        state="canceled",
        routable_status="canceled",
    )[0] == "duplicate"

    restarted = store.mark_earnings_cashout(
        user_id,
        payout_id,
        state="initiated",
        routable_status="initiated",
    )
    assert restarted is not None
    assert restarted.balance_status == "reserved"
    assert restarted.balance_revision == 2
    assert store.earnings_summary(user_id)["available"] == 2 * amount

    completed = store.mark_earnings_cashout(
        user_id,
        payout_id,
        state="completed",
        routable_status="completed",
    )
    assert completed is not None
    assert completed.balance_status == "paid"
    assert completed.balance_revision == 2
    assert store.earnings_summary(user_id)["available"] == 2 * amount

    # A late bank failure is restartable and therefore remains reserved until
    # the payable reaches Routable's final canceled state.
    late_failure = store.mark_earnings_cashout(
        user_id,
        payout_id,
        state="failed",
        routable_status="failed",
    )
    assert late_failure is not None
    assert late_failure.balance_status == "paid"
    assert store.earnings_summary(user_id)["available"] == 2 * amount
    outcome, late_failure = store.release_earnings_cashout(
        user_id,
        payout_id,
        state="canceled",
        routable_status="canceled",
    )
    assert outcome == "released"
    assert late_failure is not None
    assert late_failure.balance_revision == 3
    assert store.earnings_summary(user_id)["available"] == 3 * amount
    movements = store.list_credit_movements(f"user:{user_id}")
    assert [movement.kind for movement in movements].count("earnings_cashout_reserved") == 1
    assert [movement.kind for movement in movements].count("earnings_cashout_reinstated") == 1
    assert [movement.kind for movement in movements].count("earnings_cashout_reversed") == 2

    with pytest.raises(ValueError, match="only when canceled"):
        store.release_earnings_cashout(
            user_id,
            payout_id,
            state="failed",
            routable_status="failed",
        )


def test_earnings_cashout_idempotency_conflict_and_insufficient_are_side_effect_free(
    store: Store,
    user_id: str,
    unique: str,
) -> None:
    amount = 100_000_000
    assert store.credit_user_earnings(user_id, amount, f"cashout-funding-{unique}")
    company_id = f"company-{unique}"
    payment_method_id = f"bank-{unique}"

    def cashout(payout_id: str, cashout_amount: int) -> EarningsCashout:
        return EarningsCashout(
            id=payout_id,
            user_id=user_id,
            amount_microdollars=cashout_amount,
            state="reserved",
            balance_status="reserved",
            idempotency_fingerprint=payout_request_fingerprint(
                user_id=user_id,
                amount_microdollars=cashout_amount,
                routable_company_id=company_id,
                payment_method_id=payment_method_id,
            ),
            routable_idempotency_key=f"routable-{payout_id}",
            external_id=f"external-{payout_id}",
            routable_company_id=company_id,
            payment_method_id=payment_method_id,
        )

    idempotency_id = payout_idempotency_entity_id(user_id, f"request-{unique}")
    original = cashout(f"po-a-{unique}", amount)
    assert store.reserve_earnings_cashout(
        original,
        idempotency_entity_id=idempotency_id,
    )[0] == "accepted"
    conflicting = cashout(f"po-b-{unique}", amount + 1)
    assert store.reserve_earnings_cashout(
        conflicting,
        idempotency_entity_id=idempotency_id,
    ) == ("conflict", None)
    assert store.earnings_summary(user_id)["available"] == 0

    insufficient = cashout(f"po-c-{unique}", 1)
    assert store.reserve_earnings_cashout(
        insufficient,
        idempotency_entity_id=payout_idempotency_entity_id(
            user_id,
            f"second-{unique}",
        ),
    ) == ("insufficient", None)
    assert store.get_earnings_cashout(user_id, insufficient.id) is None
    assert store.earnings_summary(user_id)["available"] == 0


def test_insufficient_earnings_transfer_leaves_both_accounts_unchanged(
    store: Store,
    user_id: str,
    workspace_id: str,
    unique: str,
) -> None:
    assert store.credit_user_earnings(user_id, 20, f"evt-low-fund-{unique}")
    assert (
        store.transfer_earnings_to_workspace(
            user_id,
            workspace_id,
            21,
            f"evt-low-transfer-{unique}",
        )
        == "insufficient"
    )
    assert store.earnings_summary(user_id)["available"] == 20
    summary = live_credit_summary(workspace_id, store=store)
    assert summary is not None
    assert summary["total_credits"] == 0
    assert store.list_credit_movements(f"user:{user_id}", kinds=["earnings_transfer_out"]) == []
    assert store.list_credit_movements(workspace_id, kinds=["earnings_transfer_in"]) == []


def test_custom_model_earnings_aggregate_groups_only_payouts_by_model(
    store: Store,
    user_id: str,
    unique: str,
) -> None:
    assert store.credit_user_earnings(
        user_id,
        30,
        f"evt-model-a1-{unique}",
        custom_model_id="model-a",
    )
    assert store.credit_user_earnings(
        user_id,
        12,
        f"evt-model-a2-{unique}",
        custom_model_id="model-a",
    )
    assert store.credit_user_earnings(
        user_id,
        8,
        f"evt-model-b-{unique}",
        custom_model_id="model-b",
    )
    assert store.custom_model_earnings_by_model(
        user_id,
        since="1970-01-01T00:00:00Z",
    ) == {"model-a": 42, "model-b": 8}


def test_credit_movement_listing_is_newest_first_filterable_and_bounded(
    store: Store,
    user_id: str,
    unique: str,
) -> None:
    first_id = f"evt-list-a-{unique}"
    second_id = f"evt-list-b-{unique}"
    assert store.credit_user_earnings(
        user_id,
        1,
        first_id,
        custom_model_id="model-a",
    )
    assert store.credit_user_earnings(
        user_id,
        2,
        second_id,
        custom_model_id="model-b",
    )

    account_id = f"user:{user_id}"
    movements = store.list_credit_movements(
        account_id,
        kinds=["custom_model_payout"],
        limit=1,
    )
    assert [movement.movement_id for movement in movements] == [second_id]
    assert store.list_credit_movements(account_id, kinds=[]) == []
    all_movements = store.list_credit_movements(account_id)
    assert (
        store.list_credit_movements(
            account_id,
            before=min(movement.created_at for movement in all_movements),
        )
        == []
    )


def test_gift_card_credit_is_global_and_owner_bound(
    store: Store, workspace_id: str, user_id: str, unique: str,
) -> None:
    recipient = store.ensure_user(f"recipient-{unique}", f"recipient-{unique}@example.com")
    second = store.create_workspace(recipient.id, unique, trial_credit_microdollars=0)
    intent = f"pi_{unique}"
    event = f"gift_card:{intent}"
    origin = CreditProvenance("gift_card", "stripe", intent, dt.datetime.now(dt.UTC))

    def claim(workspace: str, owner: str) -> bool:
        return store.credit_workspace_typed_direct(
            workspace, 10_000_000, event, provenance=origin,
            payment_amount_microdollars=10_700_000, currency="usd",
            required_owner_user_id=owner,
        )

    assert not store.credit_event_recorded(event)
    with pytest.raises(ValueError, match="credit_workspace_owner_mismatch"):
        claim(workspace_id, recipient.id)
    assert not store.credit_event_recorded(event)
    assert claim(workspace_id, user_id)
    assert store.credit_event_recorded(event)
    assert not claim(second.id, recipient.id)
    assert not claim(workspace_id, user_id)
    assert store.get_lifetime_topup_microdollars(user_id) == 0


def test_lifetime_topup_is_part_of_the_grant_claim(
    store: Store,
    workspace_id: str,
    user_id: str,
    unique: str,
) -> None:
    assert store.get_lifetime_topup_microdollars(f"unknown-{unique}") == 0
    event_id = f"evt-lifetime-{unique}"
    assert store.credit_workspace_typed_direct(
        workspace_id,
        25,
        event_id,
        provenance=CreditProvenance.system_grant(),
        lifetime_topup_user_id=user_id,
    )
    assert not store.credit_workspace_typed_direct(
        workspace_id,
        25,
        event_id,
        provenance=CreditProvenance.system_grant(),
        lifetime_topup_user_id=user_id,
    )
    assert store.credit_workspace_typed_direct(
        workspace_id,
        10,
        f"{event_id}-second",
        provenance=CreditProvenance.system_grant(),
        lifetime_topup_user_id=user_id,
    )
    assert store.get_lifetime_topup_microdollars(user_id) == 35


def test_lifetime_topup_support_override_is_idempotent_without_crediting(
    store: Store,
    workspace_id: str,
    user_id: str,
    unique: str,
) -> None:
    before = live_credit_summary(workspace_id, store=store)
    event_id = f"evt-lifetime-override-{unique}"

    assert store.add_lifetime_topup(user_id, 25, event_id)
    assert not store.add_lifetime_topup(user_id, 25, event_id)
    assert store.get_lifetime_topup_microdollars(user_id) == 25
    assert live_credit_summary(workspace_id, store=store) == before


def _credit_and_key(
    store: Store,
    workspace_id: str,
    unique: str,
    amount_microdollars: int,
) -> str:
    assert (
        store.credit_workspace_once(
            workspace_id,
            amount_microdollars,
            f"evt-reservation-{unique}",
        )
        is True
    )
    _raw_key, key = store.create_api_key(
        workspace_id=workspace_id,
        name=f"reservation-{unique}",
        creator_user_id=None,
    )
    return key.hash


def _assert_exact_available_capacity(
    store: Store,
    workspace_id: str,
    key_hash: str,
    amount_microdollars: int,
    unique: str,
) -> None:
    store.reserve(
        workspace_id,
        key_hash,
        amount_microdollars,
        idempotency_key=f"capacity-{unique}",
    )
    with pytest.raises(ValueError, match="insufficient credits"):
        store.reserve(workspace_id, key_hash, 1)


def test_reserve_then_settle_less_releases_unused_hold(
    store: Store, workspace_id: str, unique: str
) -> None:
    """A 60 microdollar hold settled at 20 leaves exactly 80 of 100."""
    key_hash = _credit_and_key(store, workspace_id, unique, 100)
    reservation = store.reserve(workspace_id, key_hash, 60)

    store.settle(reservation.id, 20)

    _assert_exact_available_capacity(store, workspace_id, key_hash, 80, unique)


def test_reserve_then_settle_more_books_full_actual(
    store: Store, workspace_id: str, unique: str
) -> None:
    """Settlement may exceed the hold and can make available credit negative."""
    key_hash = _credit_and_key(store, workspace_id, unique, 100)
    reservation = store.reserve(workspace_id, key_hash, 60)

    store.settle(reservation.id, 120)

    # Correct state is credits=100, usage=120, reserved=0: a 20 top-up only
    # reaches zero, and the next microdollar creates exactly one of capacity.
    assert store.credit_workspace_once(workspace_id, 20, f"evt-overage-zero-{unique}") is True
    with pytest.raises(ValueError, match="insufficient credits"):
        store.reserve(workspace_id, key_hash, 1)
    assert store.credit_workspace_once(workspace_id, 1, f"evt-overage-positive-{unique}") is True
    _assert_exact_available_capacity(store, workspace_id, key_hash, 1, unique)


def test_reserve_then_refund_restores_exact_balance(
    store: Store, workspace_id: str, unique: str
) -> None:
    key_hash = _credit_and_key(store, workspace_id, unique, 100)
    reservation = store.reserve(workspace_id, key_hash, 60)

    store.refund(reservation.id)

    _assert_exact_available_capacity(store, workspace_id, key_hash, 100, unique)


def test_settle_is_idempotent(store: Store, workspace_id: str, unique: str) -> None:
    """A replay releases and charges once, even after the first call returned."""
    key_hash = _credit_and_key(store, workspace_id, unique, 100)
    reservation = store.reserve(workspace_id, key_hash, 60)

    store.settle(reservation.id, 20)
    store.settle(reservation.id, 20)

    _assert_exact_available_capacity(store, workspace_id, key_hash, 80, unique)


def test_refund_is_idempotent(store: Store, workspace_id: str, unique: str) -> None:
    """A refund replay releases the recorded hold exactly once."""
    key_hash = _credit_and_key(store, workspace_id, unique, 100)
    reservation = store.reserve(workspace_id, key_hash, 60)

    store.refund(reservation.id)
    store.refund(reservation.id)

    _assert_exact_available_capacity(store, workspace_id, key_hash, 100, unique)


def test_concurrent_reserves_cannot_oversubscribe(
    store: Store, workspace_id: str, unique: str
) -> None:
    """Two simultaneous full-balance holds cannot both pass the predicate."""
    key_hash = _credit_and_key(store, workspace_id, unique, 100)
    ready = threading.Barrier(3)
    result_lock = threading.Lock()
    reservations: list[object] = []
    errors: list[Exception] = []

    def reserve_once() -> None:
        ready.wait()
        try:
            reservation = store.reserve(workspace_id, key_hash, 100)
        except Exception as exc:
            with result_lock:
                errors.append(exc)
        else:
            with result_lock:
                reservations.append(reservation)

    threads = [threading.Thread(target=reserve_once) for _ in range(2)]
    for thread in threads:
        thread.start()
    ready.wait()
    for thread in threads:
        thread.join(timeout=HANG)

    assert all(not thread.is_alive() for thread in threads), "reserve threads hung"
    assert len(reservations) == 1
    assert len(errors) == 1
    # The loser gets the DOMAIN's refusal, never an infrastructure error. On a
    # backend that resolves the race by ABORTING the loser rather than by
    # blocking it -- Spanner PG and Aurora DSQL both do -- the store owes the
    # caller a replay, not a StoreUnavailable. This assertion is the contract,
    # so if it ever goes flaky again the bug is in the retry policy
    # (PostgresStore._RETRYABLE_ROLLBACK_SQLSTATES, covered by
    # tests/test_postgres_transaction_retry.py), NOT in this line.
    assert isinstance(errors[0], ValueError)
    assert str(errors[0]) == "insufficient credits"
    with pytest.raises(ValueError, match="insufficient credits"):
        store.reserve(workspace_id, key_hash, 1)


def test_insufficient_reserve_does_not_mutate_balance(
    store: Store, workspace_id: str, unique: str
) -> None:
    key_hash = _credit_and_key(store, workspace_id, unique, 50)

    with pytest.raises(ValueError, match="insufficient credits"):
        store.reserve(workspace_id, key_hash, 51)

    _assert_exact_available_capacity(store, workspace_id, key_hash, 50, unique)


def test_record_sns_message_once_is_idempotent(store: Store, unique: str) -> None:
    """SNS redelivers; bounce/complaint processing must run once.

    Without this, one bounce notification replayed by SNS can suppress an
    address twice or double-count a complaint.
    """
    assert store.record_sns_message_once(f"msg-{unique}-1") is True
    assert store.record_sns_message_once(f"msg-{unique}-1") is False
    assert store.record_sns_message_once(f"msg-{unique}-2") is True


def test_record_webhook_event_once_is_idempotent_and_source_scoped(
    store: Store, unique: str
) -> None:
    event_id = f"event-{unique}"
    assert store.webhook_event_recorded("veriff", event_id) is False
    assert store.record_webhook_event_once("veriff", event_id) is True  # the check claimed nothing
    assert store.webhook_event_recorded("veriff", event_id) is True
    assert store.webhook_event_recorded("another-source", event_id) is False
    assert store.record_webhook_event_once("veriff", event_id) is False
    assert store.record_webhook_event_once("another-source", event_id) is True


def test_user_identity_status_transitions_persist_and_stamp_approval_once(
    store: Store, user_id: str
) -> None:
    pending = store.set_user_identity_status(
        user_id,
        status="pending",
        session_id="session-one",
        session_url="https://example.test/session-one",
        increment_attempts=True,
    )
    assert pending is not None
    assert pending.identity_status == "pending"
    assert pending.identity_verified is False
    assert pending.veriff_session_created_at is not None
    assert pending.veriff_attempt_count == 1

    approved = store.set_user_identity_status(
        user_id,
        status="approved",
        decision_code=9001,
        verified_name="Ada Lovelace",
    )
    assert approved is not None
    assert approved.identity_verified is True
    assert approved.identity_verified_at is not None
    first_verified_at = approved.identity_verified_at

    approved_again = store.set_user_identity_status(user_id, status="approved")
    assert approved_again is not None
    assert approved_again.identity_verified_at == first_verified_at
    assert approved_again.identity_verified_name == "Ada Lovelace"
    assert approved_again.veriff_attempt_count == 1


# --------------------------------------------------------------------------
# Single-use secrets
# --------------------------------------------------------------------------


def test_wallet_challenge_is_single_use(store: Store) -> None:
    """A SIWE nonce must be redeemable exactly once.

    Replayable nonces are a signature-replay authentication bypass.
    """
    raw_nonce, _challenge = store.create_wallet_challenge(
        address="0xabc", message="sign this", ttl_seconds=300
    )
    assert store.consume_wallet_challenge(raw_nonce) is not None
    assert store.consume_wallet_challenge(raw_nonce) is None


def test_reissuing_active_wallet_challenge_reuses_same_nonce(
    store: Store,
    unique: str,
) -> None:
    """Reissuing for a known wallet cannot invalidate its displayed prompt.

    Challenge issuance is unauthenticated, so replacement-on-request lets an
    attacker race a legitimate wallet forever. The same address/domain slot
    must instead return its still-live nonce without another durable record.
    """
    address = f"wallet-{unique}"
    first_raw = f"old-{unique}"
    first_message = (
        "trusted.example wants you to sign in with your Ethereum account:\n"
        f"{address}\n\nNonce: {first_raw}"
    )
    first_nonce, first = store.create_wallet_challenge(
        address=address,
        message=first_message,
        ttl_seconds=300,
        raw_nonce=first_raw,
    )
    proposed_raw = f"new-{unique}"
    proposed_message = (
        "trusted.example wants you to sign in with your Ethereum account:\n"
        f"{address}\n\nNonce: {proposed_raw}"
    )
    returned_nonce, returned = store.create_wallet_challenge(
        address=f"  {address.upper()}  ",
        message=proposed_message,
        ttl_seconds=300,
        raw_nonce=proposed_raw,
    )

    assert first_nonce == first_raw
    assert returned_nonce == first_raw
    assert returned.hash == first.hash
    assert returned.message == first_message
    assert store.consume_wallet_challenge(proposed_raw) is None
    consumed = store.consume_wallet_challenge(first_nonce)
    assert consumed is not None
    assert consumed.hash == first.hash
    assert consumed.address == address

    fresh_raw = f"after-consume-{unique}"
    fresh_nonce, fresh = store.create_wallet_challenge(
        address=address,
        message=(
            "trusted.example wants you to sign in with your Ethereum account:\n"
            f"{address}\n\nNonce: {fresh_raw}"
        ),
        ttl_seconds=300,
        raw_nonce=fresh_raw,
    )
    assert fresh_nonce == fresh_raw
    assert fresh.hash != first.hash
    assert store.consume_wallet_challenge(fresh_nonce) is not None


def test_wallet_challenge_scope_isolated_by_siwe_domain(
    store: Store,
    unique: str,
) -> None:
    address = f"wallet-domain-{unique}"
    first_nonce = f"first-domain-{unique}"
    second_nonce = f"second-domain-{unique}"
    first_returned, first = store.create_wallet_challenge(
        address=address,
        message=(
            "trusted.example wants you to sign in with your Ethereum account:\n"
            f"{address}\n\nNonce: {first_nonce}"
        ),
        ttl_seconds=300,
        raw_nonce=first_nonce,
    )
    second_returned, second = store.create_wallet_challenge(
        address=address,
        message=(
            "ally.example wants you to sign in with your Ethereum account:\n"
            f"{address}\n\nNonce: {second_nonce}"
        ),
        ttl_seconds=300,
        raw_nonce=second_nonce,
    )

    assert first_returned == first_nonce
    assert second_returned == second_nonce
    assert first.hash != second.hash
    assert store.consume_wallet_challenge(first_nonce) is not None
    assert store.consume_wallet_challenge(second_nonce) is not None


def test_unknown_wallet_challenge_returns_none(store: Store, unique: str) -> None:
    """An unissued nonce must not authenticate anything."""
    assert store.consume_wallet_challenge(f"never-issued-{unique}") is None


def test_verification_token_is_single_use(store: Store, user_id: str) -> None:
    """Email-verification links land in inboxes and get clicked twice."""
    raw_token, _token = store.create_verification_token(
        user_id=user_id, purpose="verify_email", ttl_seconds=300
    )
    assert store.consume_verification_token(raw_token, purpose="verify_email") is not None
    assert store.consume_verification_token(raw_token, purpose="verify_email") is None


def test_verification_token_is_scoped_to_its_purpose(store: Store, user_id: str) -> None:
    """A token minted for one purpose must not satisfy another, and a failed
    attempt must not burn it.

    Otherwise a low-value token (email verification) could be redeemed on a
    high-value flow (password reset) — privilege escalation via token reuse.
    The second half matters just as much: a backend that consumes the token
    *while* rejecting the wrong purpose turns any attacker who guesses a token
    into a denial-of-service on the legitimate user's verification link.
    """
    raw_token, _token = store.create_verification_token(
        user_id=user_id, purpose="verify_email", ttl_seconds=300
    )
    assert store.consume_verification_token(raw_token, purpose="password_reset") is None
    # Still redeemable for what it was actually minted for.
    assert store.consume_verification_token(raw_token, purpose="verify_email") is not None


def test_oauth_authorization_code_is_single_use(store: Store, workspace_id: str) -> None:
    """OAuth codes are single-use by RFC 6749; replay must fail."""
    raw_code, _code = store.create_oauth_authorization_code(
        workspace_id=workspace_id,
        user_id=None,
        callback_url="https://example.com/cb",
        key_label="conformance",
        ttl_seconds=300,
        app_id=1,
    )
    assert store.consume_oauth_authorization_code(raw_code) is not None
    assert store.consume_oauth_authorization_code(raw_code) is None


@pytest.mark.parametrize(
    ("wrong_field", "wrong_value"),
    [
        ("csrf_token", "wrong-csrf"),
        ("user_id", "wrong-user"),
        ("workspace_id", "wrong-workspace"),
    ],
)
def test_consent_binding_mismatch_does_not_consume(
    store: Store,
    workspace_id: str,
    user_id: str,
    unique: str,
    wrong_field: str,
    wrong_value: str,
) -> None:
    consent = ConsentRequest(
        id=f"consent-{unique}-{wrong_field}",
        csrf_token=f"csrf-{unique}",
        user_id=user_id,
        workspace_id=workspace_id,
        client_app_id="app",
        callback_url="https://app.example/callback",
        scopes=["inference"],
        code_challenge="challenge",
        code_challenge_method="S256",
        key_label="Conformance",
        limit_microdollars=None,
        limit_reset=None,
        expires_at=None,
        state="state",
        consent_expires_at=(dt.datetime.now(dt.UTC) + dt.timedelta(minutes=5)).isoformat(),
    )
    store.create_consent_request(consent)
    correct = {
        "user_id": user_id,
        "workspace_id": workspace_id,
        "csrf_token": consent.csrf_token,
    }
    mismatched = {**correct, wrong_field: wrong_value}

    assert store.consume_consent_request(consent.id, **mismatched) is None
    assert store.consume_consent_request(consent.id, **correct) is not None


# --------------------------------------------------------------------------
# Read-your-writes and lifecycle
# --------------------------------------------------------------------------


def test_origin_policy_persists_independently_of_workspace_rename(store: Store, workspace_id: str) -> None:
    original = store.get_workspace(workspace_id)
    assert original is not None and original.origin_policy == "unrestricted"
    for policy in ("us", "western", "unrestricted"):
        updated = store.update_workspace(workspace_id, origin_policy=policy)
        assert updated is not None and updated.origin_policy == policy
        store.update_workspace(workspace_id, name="Renamed")
        read = store.get_workspace(workspace_id)
        assert read is not None and read.origin_policy == policy


def test_workspace_is_readable_immediately_after_creation(store: Store, workspace_id: str) -> None:
    """No backend may require a settling delay for its own write.

    Route code creates a workspace and immediately reads it back in the same
    request. An eventually-consistent backend would 404 intermittently.
    """
    fetched = store.get_workspace(workspace_id)
    assert fetched is not None
    assert str(fetched.id) == workspace_id


def test_api_key_lookups_agree_and_delete_revokes(store: Store, workspace_id: str) -> None:
    """Every key lookup path must resolve to the same key, and delete must
    actually revoke it.

    The three lookups are separate code paths (and on the typed backend,
    separate tables). If they disagree, authentication and revocation
    disagree — a deleted key that still authenticates is the worst case.
    """
    raw_key, created = store.create_api_key(
        workspace_id=workspace_id, name="conformance", creator_user_id=None
    )
    by_raw = store.get_key_by_raw(raw_key)
    by_hash = store.get_key_by_hash(created.hash)
    by_lookup = store.get_key_by_lookup_hash(created.lookup_hash)
    assert by_raw is not None
    assert by_hash is not None
    assert by_lookup is not None
    assert by_raw.hash == by_hash.hash == by_lookup.hash == created.hash

    assert store.delete_key(created.hash) is True
    assert store.get_key_by_raw(raw_key) is None
    assert store.get_key_by_hash(created.hash) is None
    assert store.get_key_by_lookup_hash(created.lookup_hash) is None


def test_api_key_usage_projection_is_immediate_and_scoped(
    store: Store,
    workspace_id: str,
    user_id: str,
    unique: str,
) -> None:
    """The console projection is a portable read-your-write Store contract."""
    _raw_key, created = store.create_api_key(
        workspace_id=workspace_id,
        name=f"projection-{unique}",
        creator_user_id=user_id,
        limit_daily_microdollars=1_000,
    )

    projected = store.list_api_keys_with_usage(workspace_id)

    assert len(projected) == 1
    assert projected[0].api_key.hash == created.hash
    assert projected[0].usage_microdollars == 0
    assert projected[0].windows == {"daily": 0, "weekly": 0, "monthly": 0}
    assert store.list_api_keys_with_usage(f"other-{unique}") == []
    assert store.delete_key(created.hash) is True
    assert store.list_api_keys_with_usage(workspace_id) == []


def test_update_key_metadata_round_trips_without_disturbing_caps(
    store: Store, workspace_id: str, user_id: str
) -> None:
    _raw, key = store.create_api_key(
        workspace_id=workspace_id,
        name="before",
        creator_user_id=user_id,
        limit_microdollars=11_000,
        limit_daily_microdollars=2_000,
    )

    updated = store.update_key(key.hash, {"name": "after", "disabled": True})

    assert updated is not None
    assert updated.name == "after"
    assert updated.disabled is True
    projected = store.list_api_keys_with_usage(workspace_id)
    assert len(projected) == 1
    assert projected[0].api_key.limit_microdollars == 11_000
    assert projected[0].api_key.limit_daily_microdollars == 2_000


def test_update_key_cap_changes_effective_projection(
    store: Store, workspace_id: str, user_id: str
) -> None:
    _raw, key = store.create_api_key(
        workspace_id=workspace_id,
        name="cap",
        creator_user_id=user_id,
        limit_microdollars=11_000,
    )

    store.update_key(
        key.hash,
        {"limit_microdollars": 19_000},
    )

    projected = store.list_api_keys_with_usage(workspace_id)
    assert len(projected) == 1
    assert projected[0].api_key.limit_microdollars == 19_000
    # The projection pins the entity write; enforcement pins the typed write.
    store.reserve_key_limit(key.hash, 19_000, usage_type=UsageType.CREDITS)


def test_update_key_cap_none_round_trips_as_uncapped(
    store: Store, workspace_id: str, user_id: str
) -> None:
    _raw, key = store.create_api_key(
        workspace_id=workspace_id,
        name="uncap",
        creator_user_id=user_id,
        limit_microdollars=11_000,
    )

    store.update_key(key.hash, {"limit_microdollars": None})

    projected = store.list_api_keys_with_usage(workspace_id)
    assert len(projected) == 1
    assert projected[0].api_key.limit_microdollars is None
    store.reserve_key_limit(key.hash, 11_001, usage_type=UsageType.CREDITS)


def test_update_key_unknown_hash_returns_none(store: Store, unique: str) -> None:
    assert store.update_key(f"missing-{unique}", {"disabled": True}) is None


def test_api_key_scopes_round_trip_across_storage(
    store: Store,
    workspace_id: str,
    user_id: str,
    unique: str,
) -> None:
    """New scope lists survive every backend's write/read path."""
    _legacy_raw, legacy = store.create_api_key(
        workspace_id=workspace_id,
        name=f"legacy-scopes-{unique}",
        creator_user_id=user_id,
    )
    _scoped_raw, scoped = store.create_api_key(
        workspace_id=workspace_id,
        name=f"delegated-scopes-{unique}",
        creator_user_id=user_id,
        scopes=["inference", "profile"],
    )

    stored_legacy = store.get_key_by_hash(legacy.hash)
    stored_scoped = store.get_key_by_hash(scoped.hash)
    assert stored_legacy is not None
    assert stored_scoped is not None
    assert stored_legacy.scopes == []
    assert stored_scoped.scopes == ["inference", "profile"]


def test_api_key_app_id_round_trips_and_old_keys_default_empty(
    store: Store,
    workspace_id: str,
    user_id: str,
    unique: str,
) -> None:
    _legacy_raw, legacy = store.create_api_key(
        workspace_id=workspace_id,
        name=f"legacy-app-id-{unique}",
        creator_user_id=user_id,
    )
    _app_raw, attributed = store.create_api_key(
        workspace_id=workspace_id,
        name=f"attributed-app-id-{unique}",
        creator_user_id=user_id,
        app_id=f"app-{unique}",
    )

    stored_legacy = store.get_key_by_hash(legacy.hash)
    stored_attributed = store.get_key_by_hash(attributed.hash)
    assert stored_legacy is not None and stored_legacy.app_id == ""
    assert stored_attributed is not None and stored_attributed.app_id == f"app-{unique}"


def test_old_api_key_raw_json_without_scopes_decodes_as_legacy() -> None:
    """Exercise both real entity decoders with the field genuinely absent."""
    raw = json.dumps(
        {
            "hash": "legacy-hash",
            "salt": "legacy-salt",
            "secret_hash": "legacy-secret-hash",
            "lookup_hash": "legacy-lookup-hash",
            "name": "legacy",
            "label": "sk-tr-v1-old",
            "workspace_id": "legacy-workspace",
            "creator_user_id": None,
        }
    )

    assert api_key_from_json(raw).scopes == []
    assert api_key_from_json(raw).app_id == ""
    assert _auth_record(raw, ApiKey).scopes == []
    assert _auth_record(raw, ApiKey).app_id == ""


def test_auth_session_lifecycle(store: Store, user_id: str) -> None:
    """Create -> read -> delete -> gone. Logout must actually invalidate."""
    raw_token, _session = store.create_auth_session(
        user_id=user_id, provider="google", label="conformance", ttl_seconds=300
    )
    assert store.get_auth_session_by_raw(raw_token) is not None
    assert store.delete_auth_session_by_raw(raw_token) is True
    assert store.get_auth_session_by_raw(raw_token) is None


# --------------------------------------------------------------------------
# Index / scan semantics
# --------------------------------------------------------------------------


def test_benchmark_samples_return_newest_first(store: Store, unique: str) -> None:
    """The index contract is reverse-chronological order.

    Route-health and the leaderboard both read "the newest N samples" and
    treat element 0 as current state. On Bigtable this ordering is a property
    of the reverse-timestamp row key; on SQL it must come from an explicit
    ORDER BY. A backend that returns insertion order breaks freshness logic
    without any error.
    """
    provider, model = f"acme-{unique}", f"acme-{unique}/m1"
    for idx, created_at in enumerate(
        ["2026-01-01T00:00:00+00:00", "2026-01-02T00:00:00+00:00", "2026-01-03T00:00:00+00:00"]
    ):
        store.record_provider_benchmark(
            make_benchmark_sample(
                sample_id=f"{unique}-s{idx}",
                provider=provider,
                model=model,
                created_at=created_at,
            )
        )
    samples = store.provider_benchmark_samples(provider=provider, model=model, limit=10)
    assert len(samples) == 3
    timestamps = [s.created_at for s in samples]
    assert timestamps == sorted(timestamps, reverse=True), (
        f"expected newest-first, got {timestamps}"
    )


def test_benchmark_samples_respect_limit(store: Store, unique: str) -> None:
    """`limit` must cap the result set.

    Route-health sizes its statistical window with this argument; a backend
    that ignores it silently changes the alert threshold.
    """
    provider, model = f"acme-{unique}", f"acme-{unique}/m1"
    for idx in range(5):
        store.record_provider_benchmark(
            make_benchmark_sample(
                sample_id=f"{unique}-s{idx}",
                provider=provider,
                model=model,
                created_at=f"2026-01-0{idx + 1}T00:00:00+00:00",
            )
        )
    assert len(store.provider_benchmark_samples(provider=provider, model=model, limit=2)) == 2


def test_benchmark_samples_filter_by_route(store: Store, unique: str) -> None:
    """Provider/model filtering must not leak other routes' samples.

    A leak here silently mixes another model's health into a route's failure
    rate — which is exactly how a false alert (or a missed one) is born.
    """
    provider, model = f"acme-{unique}", f"acme-{unique}/m1"
    store.record_provider_benchmark(
        make_benchmark_sample(sample_id=f"{unique}-a", provider=provider, model=model)
    )
    store.record_provider_benchmark(
        make_benchmark_sample(
            sample_id=f"{unique}-b", provider=f"other-{unique}", model=f"other-{unique}/m2"
        )
    )
    samples = store.provider_benchmark_samples(provider=provider, model=model, limit=10)
    assert [s.id for s in samples] == [f"{unique}-a"]


# --------------------------------------------------------------------------
# Public-status synthetic samples + rollups
# --------------------------------------------------------------------------


def test_synthetic_probe_samples_return_newest_first_and_respect_limit(
    store: Store, unique: str
) -> None:
    """The public hot path asks for the newest bounded live-sample window."""
    now = dt.datetime.now(dt.UTC).replace(microsecond=0)
    target = f"status-{unique}"
    probe_type = f"probe-{unique}"
    monitor_region = f"monitor-{unique}"
    for idx, minutes_ago in enumerate((3, 2, 1)):
        store.record_synthetic_probe_sample(
            make_synthetic_probe_sample(
                sample_id=f"{unique}-synthetic-{idx}",
                target=target,
                probe_type=probe_type,
                monitor_region=monitor_region,
                created_at=_iso_utc(now - dt.timedelta(minutes=minutes_ago)),
            )
        )

    samples = store.synthetic_probe_samples(
        target=target,
        probe_type=probe_type,
        monitor_region=monitor_region,
        limit=2,
    )

    assert [sample.id for sample in samples] == [
        f"{unique}-synthetic-2",
        f"{unique}-synthetic-1",
    ]


def test_synthetic_probe_samples_apply_status_reader_filters(store: Store, unique: str) -> None:
    """Date and route dimensions must not leak unrelated deployment checks."""
    now = dt.datetime.now(dt.UTC).replace(microsecond=0)
    date = now.date().isoformat()
    target = f"status-{unique}"
    probe_type = f"probe-{unique}"
    monitor_region = f"monitor-{unique}"
    dimensions = (
        ("match", target, probe_type, monitor_region, now),
        ("wrong-target", f"other-{unique}", probe_type, monitor_region, now),
        ("wrong-probe", target, f"other-probe-{unique}", monitor_region, now),
        ("wrong-monitor", target, probe_type, f"other-monitor-{unique}", now),
        ("wrong-date", target, probe_type, monitor_region, now - dt.timedelta(days=1)),
    )
    for suffix, sample_target, sample_probe, sample_monitor, created_at in dimensions:
        store.record_synthetic_probe_sample(
            make_synthetic_probe_sample(
                sample_id=f"{unique}-{suffix}",
                target=sample_target,
                probe_type=sample_probe,
                monitor_region=sample_monitor,
                created_at=_iso_utc(created_at),
            )
        )

    samples = store.synthetic_probe_samples(
        date=date,
        target=target,
        probe_type=probe_type,
        monitor_region=monitor_region,
        limit=10,
    )

    assert [sample.id for sample in samples] == [f"{unique}-match"]


def test_synthetic_rollups_apply_ranges_order_limit_and_histogram_option(
    store: Store, unique: str
) -> None:
    """Status history uses inclusive period ranges and newest-N ordering."""
    # The window must be in the PAST and inside ROLLUP_RETENTION_MONTHS.
    # An earlier version made it "practically unique" by basing it at
    # 2100-01-01 (+ up to ~5,700 years of offset) — and a run pointed at
    # a live store wrote year-7748 rows into production, where they
    # sorted first in every newest-first read and permanently pinned the
    # staleness detector's "latest sample". Future-dated samples are now
    # rejected at ingest and filtered at read, so a future-based range
    # would fail those guards anyway. Uniqueness against persistent
    # conformance databases comes from filtering assertions to this
    # test's own target below, not from an exclusive time range.
    # Stay well inside ROLLUP_RETENTION_MONTHS (24). An earlier version of
    # this fix used a ~17,000 hour spread (~23 months), which could place
    # the window a month or two outside retention depending on `unique`
    # and the day of the month — rollup_is_within_retention then filtered
    # every row and the assertions saw an empty list. 4,000 hours (~166
    # days) keeps every generated window recent, and uniqueness comes from
    # filtering to this test's own target below, not from the time range.
    now = dt.datetime.now(dt.UTC).replace(minute=10, second=0, microsecond=0) - dt.timedelta(
        hours=3 + int(unique, 16) % 4_000
    )
    target = f"status-{unique}"
    probe_type = f"probe-{unique}"
    monitor_region = f"monitor-{unique}"
    samples = [
        make_synthetic_probe_sample(
            sample_id=f"{unique}-rollup-{idx}",
            target=target,
            probe_type=probe_type,
            monitor_region=monitor_region,
            created_at=_iso_utc(now - dt.timedelta(hours=hours_ago)),
            latency_milliseconds=40 + idx,
            ttfb_milliseconds=20 + idx,
        )
        for idx, hours_ago in enumerate((2, 1, 0))
    ]
    for sample in samples:
        store.record_synthetic_probe_sample(sample)
    # Re-delivery must not increment the aggregate twice.
    store.record_synthetic_probe_sample(samples[-1])

    oldest_start = _iso_utc((now - dt.timedelta(hours=2)).replace(minute=0))
    newest_start = _iso_utc(now.replace(minute=0))
    middle_start = _iso_utc((now - dt.timedelta(hours=1)).replace(minute=0))
    # A persistent conformance database may hold foreign rows in the same
    # hours, so exact-membership assertions go through this test's own
    # target; the limit clause is asserted as a pure cap + newest-first
    # prefix property, which holds regardless of what else is present.
    full = store.synthetic_rollups(
        period="hour",
        since=oldest_start,
        until=newest_start,
        limit=1000,
    )
    own_full = [row for row in full if row.target == target]
    assert [row.period_start for row in own_full] == [newest_start, middle_start, oldest_start]
    capped = store.synthetic_rollups(
        period="hour",
        since=oldest_start,
        until=newest_start,
        limit=2,
    )
    assert len(capped) == 2
    assert [row.id for row in capped] == [row.id for row in full[:2]]

    ranged = store.synthetic_rollups(
        period="hour",
        since=middle_start,
        until=newest_start,
        include_histograms=False,
        limit=1000,
    )

    assert [row.period_start for row in ranged] == sorted(
        (row.period_start for row in ranged),
        reverse=True,
    )
    assert all(row.period == "hour" for row in ranged)
    assert all(middle_start <= row.period_start <= newest_start for row in ranged)
    assert all(row.latency_histogram == {} for row in ranged)
    assert all(row.ttfb_histogram == {} for row in ranged)
    assert all(row.dns_histogram == {} for row in ranged)
    assert all(row.tcp_connect_histogram == {} for row in ranged)
    assert all(row.tls_handshake_histogram == {} for row in ranged)
    assert all(row.gateway_processing_histogram == {} for row in ranged)
    own_rows = [
        row
        for row in ranged
        if row.target == target
        and row.probe_type == probe_type
        and row.monitor_region == monitor_region
    ]
    assert [row.period_start for row in own_rows] == [newest_start, middle_start]
    assert own_rows[0].sample_count == 1


# --------------------------------------------------------------------------
# Coverage guard
# --------------------------------------------------------------------------


def test_memory_backend_is_always_runnable() -> None:
    """Tripwire: a suite where every backend skipped proves nothing.

    This deliberately does NOT take the `store` fixture. A guard that depends
    on the parametrized fixture is itself skipped when every backend skips,
    so pytest would exit 0 having exercised no backend at all — the guard
    would be part of the illusion it exists to prevent.
    """
    assert "memory" in BACKENDS
    store = BACKENDS["memory"]()
    assert isinstance(store, Store)


def _iso_utc(value: dt.datetime) -> str:
    return value.astimezone(dt.UTC).isoformat().replace("+00:00", "Z")


# --------------------------------------------------------------------------
# Schema shape the key-limit call family depends on
# --------------------------------------------------------------------------


def test_key_limit_window_columns_and_index_exist(store: Store, unique: str) -> None:
    """tr_key_limit must carry the lazy rolling-window counters.

    reserve/settle/refund_key_limit enforce day/week/month caps by reading
    *_usage against a *_start floor. If the columns are missing the call
    family cannot be implemented at all — and because CREATE TABLE IF NOT
    EXISTS is a no-op on an existing table, a store created before they
    were added would silently lack them forever without the ALTERs.

    Skips on backends that do not expose an introspectable SQL schema
    (the in-memory store has no DDL); the point is to pin Postgres/DSQL.
    """
    pool = getattr(store, "_pool", None)
    if pool is None:
        pytest.skip("backend has no SQL schema to introspect")

    with pool.connection() as conn:
        rows = conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'tr_key_limit'"
        ).fetchall()
    columns = {str(row[0]) for row in rows}

    for window in ("day", "week", "month"):
        assert f"{window}_usage" in columns, f"missing {window}_usage"
        assert f"{window}_start" in columns, f"missing {window}_start"
        # The limit columns predate this change; assert them too so a
        # regression in either half is caught by one test.
        assert f"{window}_limit_micro" in columns, f"missing {window}_limit_micro"


# --------------------------------------------------------------------------
# Per-key spend caps (reserve/settle/refund_key_limit)
#
# Seeded through direct SQL to exercise exact counter states independently of
# update_key, which is now implemented. These skip on backends with no SQL pool. The semantic
# reference is InMemoryApiKeys.reserve_limit — same rules, different engine.
# --------------------------------------------------------------------------


_SEED_BIGINT_COLUMNS = frozenset(
    {
        "shard",
        "limit_micro",
        "usage",
        "byok_usage",
        "reserved",
        "day_limit_micro",
        "week_limit_micro",
        "month_limit_micro",
        "day_usage",
        "week_usage",
        "month_usage",
    }
)


def _seed_key_limit(store: Store, key_hash: str, **columns: object) -> None:
    pool = getattr(store, "_pool", None)
    if pool is None:
        pytest.skip("backend has no SQL schema to seed")
    cols = {"workspace_id": "ws-keylimit", "key_hash": key_hash, "shard": 0, **columns}
    names = ", ".join(cols)
    # Explicit ::bigint casts, not just Int8 wrappers: even with wrapped
    # params and prepare=False, PGAdapter intermittently rejected this INSERT
    # with "Invalid length for int8: 2" (binary-format negotiation race,
    # observed on PR #840's CI and gone on the identical rerun). A cast pins
    # the server-side type regardless of the wire format chosen per call.
    marks = ", ".join("%s::bigint" if name in _SEED_BIGINT_COLUMNS else "%s" for name in cols)
    values = tuple(
        Int8(value) if name in _SEED_BIGINT_COLUMNS and value is not None else value
        for name, value in cols.items()
    )
    with pool.connection() as conn:
        conn.execute("DELETE FROM tr_key_limit WHERE key_hash = %s", (key_hash,), prepare=False)
        # noqa justified: column names come from this function's own
        # keyword arguments, never from test data or user input; values are
        # still bound as parameters.
        conn.execute(
            f"INSERT INTO tr_key_limit ({names}) VALUES ({marks})",  # noqa: S608
            values,
            prepare=False,
        )


def _key_limit_row(store: Store, key_hash: str) -> dict[str, object]:
    with store._pool.connection() as conn:  # type: ignore[attr-defined]
        row = conn.execute(
            "SELECT reserved, day_usage, day_start FROM tr_key_limit"
            " WHERE key_hash = %s AND shard = 0",
            (key_hash,),
            prepare=False,
        ).fetchone()
    return {"reserved": row[0], "day_usage": row[1], "day_start": row[2]}


def test_reserve_key_limit_enforces_lifetime_cap(store: Store, unique: str) -> None:
    kh = f"kl-cap-{unique}"
    _seed_key_limit(
        store, kh, limit_micro=100, usage=0, byok_usage=0, reserved=0, include_byok=True
    )

    store.reserve_key_limit(kh, 60, usage_type="Credits")
    assert _key_limit_row(store, kh)["reserved"] == 60

    # 60 held + 60 requested > 100: the predicate must reject, not oversubscribe.
    with pytest.raises(ValueError):
        store.reserve_key_limit(kh, 60, usage_type="Credits")
    assert _key_limit_row(store, kh)["reserved"] == 60


def test_reserve_key_limit_uncapped_is_noop(store: Store, unique: str) -> None:
    kh = f"kl-uncapped-{unique}"
    _seed_key_limit(
        store, kh, limit_micro=None, usage=0, byok_usage=0, reserved=0, include_byok=True
    )
    store.reserve_key_limit(kh, 10_000_000, usage_type="Credits")
    assert _key_limit_row(store, kh)["reserved"] == 0


def test_reserve_key_limit_byok_excluded_is_noop(store: Store, unique: str) -> None:
    """A BYOK request against a key that excludes BYOK must not consume the
    key's cap — the customer is paying the provider directly."""
    kh = f"kl-byok-{unique}"
    _seed_key_limit(
        store, kh, limit_micro=100, usage=0, byok_usage=0, reserved=0, include_byok=False
    )
    store.reserve_key_limit(kh, 5_000, usage_type="BYOK")
    assert _key_limit_row(store, kh)["reserved"] == 0


def test_key_limit_hold_result_is_frozen_across_uncapped_to_capped_edit(
    store: Store,
    workspace_id: str,
    user_id: str,
) -> None:
    """A zero hold recorded while uncapped cannot release a later request."""
    _raw, key = store.create_api_key(
        workspace_id=workspace_id,
        name="uncapped-then-capped",
        creator_user_id=user_id,
        limit_microdollars=None,
    )
    uncapped = store.reserve_key_limit(key.hash, 100, usage_type="Credits")
    assert uncapped.reserved_microdollars == 0

    store.update_key(key.hash, {"limit_microdollars": 100})
    capped = store.reserve_key_limit(key.hash, 100, usage_type="Credits")
    assert capped.reserved_microdollars == 100

    store.refund_key_limit(
        key.hash,
        uncapped.reserved_microdollars,
        usage_type="Credits",
    )
    with pytest.raises(ValueError):
        store.reserve_key_limit(key.hash, 1, usage_type="Credits")


def test_key_limit_hold_releases_after_cap_is_removed(
    store: Store,
    workspace_id: str,
    user_id: str,
) -> None:
    """Release uses the recorded hold even when the current key is uncapped."""
    _raw, key = store.create_api_key(
        workspace_id=workspace_id,
        name="capped-then-uncapped",
        creator_user_id=user_id,
        limit_microdollars=100,
    )
    held = store.reserve_key_limit(key.hash, 100, usage_type="Credits")
    assert held.reserved_microdollars == 100

    store.update_key(key.hash, {"limit_microdollars": None})
    store.refund_key_limit(key.hash, held.reserved_microdollars, usage_type="Credits")
    store.update_key(key.hash, {"limit_microdollars": 100})

    replacement = store.reserve_key_limit(key.hash, 100, usage_type="Credits")
    assert replacement.reserved_microdollars == 100


def test_byok_key_limit_hold_releases_after_include_flag_is_disabled(
    store: Store,
    workspace_id: str,
    user_id: str,
) -> None:
    """Current BYOK policy cannot strand a hold taken under the old policy."""
    _raw, key = store.create_api_key(
        workspace_id=workspace_id,
        name="byok-policy-flip",
        creator_user_id=user_id,
        limit_microdollars=100,
        include_byok_in_limit=True,
    )
    held = store.reserve_key_limit(key.hash, 100, usage_type="BYOK")
    assert held.reserved_microdollars == 100

    store.update_key(key.hash, {"include_byok_in_limit": False})
    store.refund_key_limit(key.hash, held.reserved_microdollars, usage_type="BYOK")
    store.update_key(key.hash, {"include_byok_in_limit": True})

    replacement = store.reserve_key_limit(key.hash, 100, usage_type="BYOK")
    assert replacement.reserved_microdollars == 100


def test_reserve_key_limit_counts_byok_when_included(store: Store, unique: str) -> None:
    kh = f"kl-byok-in-{unique}"
    _seed_key_limit(
        store, kh, limit_micro=100, usage=0, byok_usage=90, reserved=0, include_byok=True
    )
    # 90 BYOK already used against a 100 cap leaves 10.
    with pytest.raises(ValueError):
        store.reserve_key_limit(kh, 20, usage_type="Credits")
    store.reserve_key_limit(kh, 10, usage_type="Credits")


def test_reserve_key_limit_window_blocks_before_lifetime(store: Store, unique: str) -> None:
    """Window caps are independent of the lifetime cap and raise a typed
    error carrying the window, so the gateway can send Retry-After."""
    from trusted_router.spend_windows import KeyWindowLimitExceeded, window_floors
    from trusted_router.storage_models import utcnow

    kh = f"kl-window-{unique}"
    floors = window_floors(utcnow())
    _seed_key_limit(
        store,
        kh,
        limit_micro=1_000_000,
        usage=0,
        byok_usage=0,
        reserved=0,
        include_byok=True,
        day_limit_micro=100,
        day_usage=95,
        day_start=floors["daily"],
    )
    with pytest.raises(KeyWindowLimitExceeded) as excinfo:
        store.reserve_key_limit(kh, 10, usage_type="Credits")
    assert excinfo.value.window == "daily"
    assert excinfo.value.decision.limit == 100
    assert excinfo.value.decision.remaining == 5
    assert excinfo.value.decision.allowed is False
    assert excinfo.value.decision.reset_seconds >= 1
    # Under the window cap still succeeds against the same row.
    result = store.reserve_key_limit(kh, 5, usage_type="Credits")
    decision = result.window_decision
    assert decision is not None
    assert decision.window == "daily"
    assert decision.limit == 100
    assert decision.remaining == 5
    assert decision.allowed is True


def test_stale_window_start_reads_as_zero(store: Store, unique: str) -> None:
    """The lazy-window rule: a *_start older than the current floor means the
    window has not started this period, so usage reads ZERO. Without this a
    key that hit its daily cap once would be blocked forever — there is no
    reset job, by design."""
    from trusted_router.spend_windows import window_floors
    from trusted_router.storage_models import utcnow

    kh = f"kl-stale-{unique}"
    floors = window_floors(utcnow())
    _seed_key_limit(
        store,
        kh,
        limit_micro=1_000_000,
        usage=0,
        byok_usage=0,
        reserved=0,
        include_byok=True,
        day_limit_micro=100,
        day_usage=999_999,
        day_start=floors["daily"] - dt.timedelta(days=3),
    )
    store.reserve_key_limit(kh, 50, usage_type="Credits")


def test_settle_key_limit_releases_hold_and_rolls_window(store: Store, unique: str) -> None:
    kh = f"kl-settle-{unique}"
    _seed_key_limit(
        store, kh, limit_micro=1_000, usage=0, byok_usage=0, reserved=0, include_byok=True
    )
    store.reserve_key_limit(kh, 60, usage_type="Credits")
    store.settle_key_limit(kh, 60, 20, usage_type="Credits")

    row = _key_limit_row(store, kh)
    assert row["reserved"] == 0, "hold must be released"
    assert row["day_usage"] == 20, "window counter books the ACTUAL cost"
    assert row["day_start"] is not None


def test_settle_cannot_drive_reserved_negative(store: Store, unique: str) -> None:
    """A duplicate settle must not hand the key free headroom."""
    kh = f"kl-dup-settle-{unique}"
    _seed_key_limit(
        store, kh, limit_micro=1_000, usage=0, byok_usage=0, reserved=0, include_byok=True
    )
    store.reserve_key_limit(kh, 50, usage_type="Credits")
    store.settle_key_limit(kh, 50, 10, usage_type="Credits")
    store.settle_key_limit(kh, 50, 10, usage_type="Credits")
    assert _key_limit_row(store, kh)["reserved"] == 0


def test_refund_key_limit_releases_without_booking_usage(store: Store, unique: str) -> None:
    kh = f"kl-refund-{unique}"
    _seed_key_limit(
        store, kh, limit_micro=1_000, usage=0, byok_usage=0, reserved=0, include_byok=True
    )
    store.reserve_key_limit(kh, 60, usage_type="Credits")
    store.refund_key_limit(kh, 60, usage_type="Credits")

    row = _key_limit_row(store, kh)
    assert row["reserved"] == 0
    assert (row["day_usage"] or 0) == 0, "a refunded request spent nothing"


def test_key_limit_calls_on_missing_row_are_noops(store: Store, unique: str) -> None:
    """No typed row means nothing to enforce — must not raise. The gateway's
    own KEY_MISSING path handles the authorize-side decision."""
    _seed_key_limit(store, f"kl-present-{unique}", limit_micro=100)
    absent = f"kl-absent-{unique}"
    store.reserve_key_limit(absent, 10, usage_type="Credits")
    store.settle_key_limit(absent, 10, 5, usage_type="Credits")
    store.refund_key_limit(absent, 10, usage_type="Credits")


def test_concurrent_key_limit_reserves_cannot_oversubscribe(store: Store, unique: str) -> None:
    """Two simultaneous full-cap holds: exactly one may win."""
    kh = f"kl-race-{unique}"
    _seed_key_limit(
        store, kh, limit_micro=100, usage=0, byok_usage=0, reserved=0, include_byok=True
    )
    ready = threading.Barrier(3)
    lock = threading.Lock()
    wins: list[int] = []
    losses: list[Exception] = []

    def reserve_once() -> None:
        ready.wait()
        try:
            store.reserve_key_limit(kh, 100, usage_type="Credits")
        except Exception as exc:
            with lock:
                losses.append(exc)
        else:
            with lock:
                wins.append(1)

    threads = [threading.Thread(target=reserve_once) for _ in range(2)]
    for t in threads:
        t.start()
    ready.wait()
    for t in threads:
        t.join()

    assert len(wins) == 1, f"expected exactly one winner, got {len(wins)} (losses={losses})"
    assert _key_limit_row(store, kh)["reserved"] == 100


# --------------------------------------------------------------------------
# Gateway authorization lifecycle (create -> finalize), exactly once
# --------------------------------------------------------------------------


def _authorize(store: Store, workspace_id: str, key_hash: str, **kw: object) -> object:
    params: dict[str, object] = dict(
        workspace_id=workspace_id,
        key_hash=key_hash,
        model_id="anthropic/claude-opus-4.7",
        provider="anthropic",
        usage_type="Credits",
        estimated_microdollars=100,
        credit_reservation_id=None,
        key_reserved_microdollars=0,
    )
    params.update(kw)
    return store.create_gateway_authorization(**params)  # type: ignore[arg-type]


def test_gateway_authorization_keeps_the_callers_instant(
    store: Store, workspace_id: str, unique: str
) -> None:
    """Gateway authorize prices a request at one instant and passes it as
    `created_at`; settlement prices at `created_at`. A backend that stamped
    its own, later reading would bill a request across a scheduled price
    change at a tariff it was not held at."""
    instant = "2026-07-29T17:59:59Z"
    auth = _authorize(store, workspace_id, f"gw-{unique}", created_at=instant)
    assert auth.created_at == instant  # type: ignore[attr-defined]
    fetched = store.get_gateway_authorization(auth.id)  # type: ignore[attr-defined]
    assert fetched is not None
    assert fetched.created_at == instant


def test_typed_gateway_authorization_keeps_the_callers_instant(
    store: Store, workspace_id: str, unique: str
) -> None:
    """The same on the typed path, which Spanner runs in production."""
    if not hasattr(store, "authorize_gateway_typed"):
        pytest.skip("this backend has no typed authorize path")
    import datetime as dt

    _, key = store.create_api_key(workspace_id=workspace_id, creator_user_id=None, name=f"typed-{unique}")
    instant = dt.datetime(2026, 7, 29, 17, 59, 59, tzinfo=dt.UTC)
    outcome, auth = store.authorize_gateway_typed(  # type: ignore[attr-defined]
        workspace_id=workspace_id,
        key_hash=key.hash,
        estimate=10,
        has_credit_candidate=False,
        reservation_usage_type="BYOK",
        model_id="anthropic/claude-opus-4.7",
        provider="anthropic",
        requested_model_id="anthropic/claude-opus-4.7",
        candidate_model_ids=["anthropic/claude-opus-4.7"],
        region="us",
        endpoint_id="anthropic/claude-opus-4.7@anthropic/byok",
        candidate_endpoint_ids=["anthropic/claude-opus-4.7@anthropic/byok"],
        idempotency_key=None,
        idempotency_fingerprint=None,
        expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        created_at=instant,
    )
    assert auth is not None, outcome
    assert auth.created_at == "2026-07-29T17:59:59Z"
    fetched = store.get_gateway_authorization(auth.id)  # type: ignore[attr-defined]
    assert fetched is not None
    assert fetched.created_at == "2026-07-29T17:59:59Z"


def test_gateway_authorization_round_trips(store: Store, workspace_id: str, unique: str) -> None:
    auth = _authorize(store, workspace_id, f"gw-{unique}", app_id=f"app-{unique}")
    fetched = store.get_gateway_authorization(auth.id)  # type: ignore[attr-defined]
    assert fetched is not None
    assert fetched.id == auth.id  # type: ignore[attr-defined]
    assert fetched.settled is False
    assert fetched.app_id == f"app-{unique}"


def test_gateway_authorization_idempotency_key_dedupes(
    store: Store, workspace_id: str, unique: str
) -> None:
    """Two identical requests must yield ONE authorization.

    An authorization holds a credit reservation; creating two would
    double-hold the customer's money for a single request.
    """
    kh = f"gw-idem-{unique}"
    first = _authorize(store, workspace_id, kh, idempotency_key=f"idem-{unique}")
    second = _authorize(store, workspace_id, kh, idempotency_key=f"idem-{unique}")
    assert first.id == second.id  # type: ignore[attr-defined]

    found = store.get_gateway_authorization_by_idempotency_key(workspace_id, kh, f"idem-{unique}")
    assert found is not None and found.id == first.id  # type: ignore[attr-defined]


def test_video_tariff_persists_without_stage_d_enrollment(
    store: Store, workspace_id: str, unique: str
) -> None:
    snapshot = '{"v":1,"kind":"endpoint","output_token_limit":80000}'
    kh = f"video-{unique}"
    first = _authorize(store, workspace_id, kh, idempotency_key=unique,
                       video_pricing_snapshot=snapshot)
    second = _authorize(store, workspace_id, kh, idempotency_key=unique,
                        video_pricing_snapshot="new-price")
    assert first.id == second.id  # type: ignore[attr-defined]
    stored = store.get_gateway_authorization(first.id)  # type: ignore[attr-defined]
    assert stored is not None and stored.video_pricing_snapshot == snapshot
    assert stored.pricing_snapshot is None
    assert stored.heartbeat_seq is None


def test_the_fingerprint_of_the_prices_persists_as_the_first_request_had_it(
    store: Store, workspace_id: str, unique: str
) -> None:
    kh = f"tariffs-{unique}"
    first = _authorize(store, workspace_id, kh, idempotency_key=unique, candidate_tariffs="0123456789ab")
    second = _authorize(store, workspace_id, kh, idempotency_key=unique, candidate_tariffs="ba9876543210")
    assert first.id == second.id  # type: ignore[attr-defined]
    stored = store.get_gateway_authorization(first.id)  # type: ignore[attr-defined]
    assert stored is not None and stored.candidate_tariffs == "0123456789ab"
    assert second.candidate_tariffs == "0123456789ab"  # type: ignore[attr-defined]
    untold = _authorize(store, workspace_id, f"untold-{unique}")
    stored = store.get_gateway_authorization(untold.id)  # type: ignore[attr-defined]
    assert stored is not None and stored.candidate_tariffs is None


def test_speech_tariff_persists_without_heartbeat_enrollment(
    store: Store, workspace_id: str, unique: str
) -> None:
    snapshot = '{"v":1,"candidates":[]}'
    first = _authorize(store, workspace_id, f"speech-{unique}", idempotency_key=unique,
                       pricing_snapshot=snapshot, stage_d_reason="speech_token_usage")
    second = _authorize(store, workspace_id, f"speech-{unique}", idempotency_key=unique,
                        pricing_snapshot="new-price", stage_d_reason="changed")
    assert first.id == second.id  # type: ignore[attr-defined]
    stored = store.get_gateway_authorization(first.id)  # type: ignore[attr-defined]
    assert stored is not None and stored.pricing_snapshot == snapshot
    assert stored.stage_d_reason == "speech_token_usage"
    assert stored.heartbeat_seq is None


def test_gateway_idempotency_is_scoped_per_key(
    store: Store, workspace_id: str, unique: str
) -> None:
    """The same idempotency key under a DIFFERENT api key is a different
    request — otherwise one customer's authorization leaks to another."""
    shared = f"idem-shared-{unique}"
    a = _authorize(store, workspace_id, f"gw-a-{unique}", idempotency_key=shared)
    b = _authorize(store, workspace_id, f"gw-b-{unique}", idempotency_key=shared)
    assert a.id != b.id  # type: ignore[attr-defined]


def test_unknown_idempotency_key_returns_none(store: Store, workspace_id: str, unique: str) -> None:
    assert (
        store.get_gateway_authorization_by_idempotency_key(
            workspace_id, f"gw-none-{unique}", f"never-{unique}"
        )
        is None
    )


def test_finalize_gateway_authorization_is_exactly_once(
    store: Store, workspace_id: str, unique: str
) -> None:
    """True on the first finalize, False on every replay.

    A settle retried after a timeout must not release the hold twice.
    """
    auth = _authorize(store, workspace_id, f"gw-fin-{unique}")
    first = store.finalize_gateway_authorization(
        auth.id,
        success=True,
        actual_microdollars=40,
        selected_usage_type="Credits",  # type: ignore[attr-defined]
    )
    second = store.finalize_gateway_authorization(
        auth.id,
        success=True,
        actual_microdollars=40,
        selected_usage_type="Credits",  # type: ignore[attr-defined]
    )
    assert first is True
    assert second is False, "replayed settle must be a no-op"

    settled = store.get_gateway_authorization(auth.id)  # type: ignore[attr-defined]
    assert settled is not None and settled.settled is True
    assert settled.finalization_outcome == "settled"
    assert settled.finalized_cost_microdollars == 40
    assert settled.finalized_usage_type == "Credits"


def test_rampart_byok_wallet_capacity_after_replayed_settle(store: Store, workspace_id: str, unique: str) -> None:
    kh = _credit_and_key(store, workspace_id, unique, 100_000)
    if hasattr(store, "authorize_gateway_typed"):
        def reserve(amount):
            return store.authorize_gateway_typed(
                workspace_id=workspace_id, key_hash=kh, estimate=amount, has_credit_candidate=True,
                reservation_usage_type="Credits", rampart_fee_basis_points=550, model_id="test/model",
                provider="test", requested_model_id="test/model", candidate_model_ids=["test/model"],
                region="us", endpoint_id="test/model@test/byok", candidate_endpoint_ids=["test/model@test/byok"],
                idempotency_key=None, idempotency_fingerprint=None, expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
            )
        outcome, auth = reserve(55_000)
        assert auth is not None, outcome
        finalize = store.typed_finalize_gateway_authorization
    else:
        hold = store.reserve(workspace_id, kh, 55_000)
        auth = _authorize(store, workspace_id, kh, rampart_fee_basis_points=550,
                          credit_reservation_id=hold.id, estimated_microdollars=55_000)
        finalize = store.finalize_gateway_authorization
    generation = Generation.from_settle_body(
        authorization=auth, provider_name="Test", provider="test", usage_type=UsageType.BYOK,
        body={}, input_tokens=1, output_tokens=1, actual_cost_microdollars=55_000,
        rampart_byok_reference_microdollars=1_055_000,
    )
    for won in (True, False):
        assert finalize(
            auth.id, success=True, actual_microdollars=55_000, selected_usage_type=UsageType.BYOK,
            generation=generation,
        ) is won
    if hasattr(store, "authorize_gateway_typed"):
        assert reserve(45_000)[1] is not None
        assert reserve(1)[0] == "insufficient_credits"
    else:
        _assert_exact_available_capacity(store, workspace_id, kh, 45_000, unique)


def test_finalize_unknown_authorization_is_false_not_error(store: Store, unique: str) -> None:
    assert (
        store.finalize_gateway_authorization(
            f"gwauth-missing-{unique}",
            success=True,
            actual_microdollars=10,
            selected_usage_type="Credits",
        )
        is False
    )


def test_finalize_failure_books_no_usage(store: Store, workspace_id: str, unique: str) -> None:
    """A failed request releases its holds but charges nothing."""
    kh = f"gw-fail-{unique}"
    _seed_key_limit(
        store, kh, limit_micro=1_000, usage=0, byok_usage=0, reserved=0, include_byok=True
    )
    reservation = store.reserve_key_limit(kh, 60, usage_type="Credits")
    auth = _authorize(
        store,
        workspace_id,
        kh,
        estimated_microdollars=60,
        key_reserved_microdollars=reservation.reserved_microdollars,
    )

    assert (
        store.finalize_gateway_authorization(
            auth.id,
            success=False,
            actual_microdollars=0,
            selected_usage_type="Credits",  # type: ignore[attr-defined]
        )
        is True
    )

    row = _key_limit_row(store, kh)
    assert row["reserved"] == 0, "hold released even on failure"
    assert (row["day_usage"] or 0) == 0, "a failed request spent nothing"
    settled = store.get_gateway_authorization(auth.id)  # type: ignore[attr-defined]
    assert settled is not None
    assert settled.finalization_outcome == "refunded"
    assert settled.finalized_cost_microdollars == 0


def test_authorization_frozen_zero_hold_releases_zero(
    store: Store,
    workspace_id: str,
    user_id: str,
) -> None:
    """A recorded zero must never guess a hold from its estimate.

    Missing legacy fields retain the Postgres rollout fallback; explicit zero
    is the cross-backend guarantee, even after configuration changes.
    """
    _raw, key = store.create_api_key(
        workspace_id=workspace_id,
        name="frozen-zero-hold",
        creator_user_id=user_id,
        limit_microdollars=None,
    )
    uncapped = store.reserve_key_limit(key.hash, 100, usage_type="Credits")
    assert uncapped.reserved_microdollars == 0
    authorization = _authorize(
        store,
        workspace_id,
        key.hash,
        estimated_microdollars=100,
        key_reserved_microdollars=0,
    )

    store.update_key(key.hash, {"limit_microdollars": 100})
    current = store.reserve_key_limit(key.hash, 100, usage_type="Credits")
    assert current.reserved_microdollars == 100

    assert store.finalize_gateway_authorization(
        authorization.id,  # type: ignore[attr-defined]
        success=False,
        actual_microdollars=0,
        selected_usage_type="Credits",
    )
    with pytest.raises(ValueError):
        store.reserve_key_limit(key.hash, 1, usage_type="Credits")


def test_federated_key_is_resolvable_on_a_LATER_request(store: Store, unique: str) -> None:
    """A federated key must resolve by lookup hash on every SUBSEQUENT request.

    This is the regression that matters. The first federated request never
    touches this path — the resolve returns the record directly — so a
    lookup-index written under the wrong field name still passes any smoke
    test that makes one call. It fails on request number two, in production,
    for a user who is already authenticated.
    """
    record = {
        "lookup_hash": f"lh-{unique}",
        "key_hash": f"kh-{unique}",
        "workspace_id": f"ws-{unique}",
        "name": "federated",
        "disabled": False,
        "limit_microdollars": 1_000,
        "include_byok_in_limit": True,
        "revision": "2026-08-02T00:00:00Z",
    }
    try:
        stored = store.upsert_federated_api_key(record)
    except NotImplementedError:
        pytest.skip("backend is a federation HOME plane; it does not import keys")

    assert stored.hash == f"kh-{unique}"

    # The second request's path: resolve purely from the lookup index.
    resolved = store.get_key_by_lookup_hash(f"lh-{unique}")
    assert resolved is not None, "federated key vanished on the second lookup"
    assert resolved.hash == f"kh-{unique}"
    assert resolved.workspace_id == f"ws-{unique}"


def test_federated_key_carries_no_secret_material(store: Store, unique: str) -> None:
    """A peer holds no home-issued key material, so the raw-bearer path
    (which verifies secret_hash) can never authenticate a federated key."""
    try:
        store.upsert_federated_api_key(
            {
                "lookup_hash": f"lh2-{unique}",
                "key_hash": f"kh2-{unique}",
                "workspace_id": f"ws2-{unique}",
                "name": "federated",
            }
        )
    except NotImplementedError:
        pytest.skip("backend is a federation HOME plane")

    resolved = store.get_key_by_lookup_hash(f"lh2-{unique}")
    assert resolved is not None
    assert resolved.secret_hash == ""
    assert resolved.salt == ""


def test_federating_a_key_materializes_its_workspace(store: Store, unique: str) -> None:
    """A federated key without a workspace 403s on EVERY request.

    The authorize path reads the workspace before it reads credits, so a
    backend that writes the key but not its workspace produces a key that
    resolves perfectly and can never spend — a failure that looks like a
    billing problem and is not.
    """
    workspace_id = f"ws3-{unique}"
    try:
        store.upsert_federated_api_key(
            {
                "lookup_hash": f"lh3-{unique}",
                "key_hash": f"kh3-{unique}",
                "workspace_id": workspace_id,
                "name": "federated",
            }
        )
    except NotImplementedError:
        pytest.skip("backend is a federation HOME plane; it does not import keys")

    workspace = store.get_workspace(workspace_id)
    assert workspace is not None, "federated key has no workspace to authorize against"
    assert workspace.federated_home, "a shadow must be distinguishable from a real workspace"
    assert workspace.owner_user_id == "", "this plane has no user directory to own it"


# --------------------------------------------------------------------------
# Cross-plane credit transfer
# --------------------------------------------------------------------------
#
# The conservation law, at the backend contract level. These use the same
# observable-capacity trick as the reservation tests above: the Store protocol
# exposes no backend-neutral balance read, so a balance is asserted by proving
# exactly how much can still be moved and that one more microdollar cannot.


def _transferable(store: Store, workspace_id: str, unique: str, amount: int) -> None:
    """Assert exactly `amount` is still transferable, and not one more."""
    store.open_credit_transfer(
        transfer_id=f"cap-{unique}",
        workspace_id=workspace_id,
        amount_microdollars=amount,
        destination="peer",
    )
    with pytest.raises(ValueError, match="insufficient credits"):
        store.open_credit_transfer(
            transfer_id=f"cap-over-{unique}",
            workspace_id=workspace_id,
            amount_microdollars=1,
            destination="peer",
        )


def _fund(store: Store, workspace_id: str, unique: str, amount: int) -> None:
    assert store.credit_workspace_once(workspace_id, amount, f"evt-xfer-{unique}") is True


def test_opening_a_transfer_debits_the_source(store: Store, workspace_id: str, unique: str) -> None:
    """Escrow must leave the source's SPENDABLE balance immediately.

    A backend that recorded the transfer without debiting would let the same
    microdollars be spent locally and moved to another plane.
    """
    _fund(store, workspace_id, unique, 100)
    try:
        store.open_credit_transfer(
            transfer_id=f"t-{unique}",
            workspace_id=workspace_id,
            amount_microdollars=60,
            destination="peer",
        )
    except NotImplementedError:
        pytest.skip("backend does not implement cross-plane credit transfer")

    _transferable(store, workspace_id, unique, 40)


def test_opening_the_same_transfer_twice_debits_once(
    store: Store, workspace_id: str, unique: str
) -> None:
    """The retry path. A second debit for one transfer id destroys value."""
    _fund(store, workspace_id, unique, 100)
    try:
        for _ in range(3):
            store.open_credit_transfer(
                transfer_id=f"t-dup-{unique}",
                workspace_id=workspace_id,
                amount_microdollars=60,
                destination="peer",
            )
    except NotImplementedError:
        pytest.skip("backend does not implement cross-plane credit transfer")

    _transferable(store, workspace_id, unique, 40)


def test_an_overdrawing_transfer_is_refused_and_leaves_no_record(
    store: Store, workspace_id: str, unique: str
) -> None:
    """The id must stay usable after a top-up. A backend that recorded the
    failed attempt would return that phantom record on the retry and move
    nothing, while reporting success."""
    _fund(store, workspace_id, unique, 100)
    try:
        with pytest.raises(ValueError, match="insufficient credits"):
            store.open_credit_transfer(
                transfer_id=f"t-over-{unique}",
                workspace_id=workspace_id,
                amount_microdollars=101,
                destination="peer",
            )
    except NotImplementedError:
        pytest.skip("backend does not implement cross-plane credit transfer")

    assert store.get_credit_transfer(f"t-over-{unique}") is None
    _transferable(store, workspace_id, unique, 100)


def test_a_rejected_transfer_returns_the_escrow_exactly_once(
    store: Store, workspace_id: str, unique: str
) -> None:
    """Repeating the destination's verdict must not refund twice."""
    _fund(store, workspace_id, unique, 100)
    try:
        store.open_credit_transfer(
            transfer_id=f"t-ret-{unique}",
            workspace_id=workspace_id,
            amount_microdollars=60,
            destination="peer",
        )
    except NotImplementedError:
        pytest.skip("backend does not implement cross-plane credit transfer")
    for _ in range(3):
        store.resolve_credit_transfer(transfer_id=f"t-ret-{unique}", outcome="rejected")

    _transferable(store, workspace_id, unique, 100)


def test_claiming_the_same_transfer_twice_credits_once(
    store: Store, workspace_id: str, unique: str
) -> None:
    """The DESTINATION side of the retry path, and the one that MINTS money if
    a backend gets it wrong: a duplicate delivery that credits twice creates
    value out of nothing."""
    try:
        for _ in range(3):
            outcome = store.claim_credit_transfer(
                transfer_id=f"t-claim-{unique}",
                workspace_id=workspace_id,
                amount_microdollars=100,
                source="home",
                accept=True,
            )
            assert outcome == "accepted"
    except NotImplementedError:
        pytest.skip("backend does not implement cross-plane credit transfer")

    _transferable(store, workspace_id, unique, 100)


def test_a_rejected_claim_tombstones_the_transfer_id(
    store: Store, workspace_id: str, unique: str
) -> None:
    """Once rejected, an id can never credit — that immutability is what makes
    cancellation safe against an in-flight accept."""
    try:
        assert (
            store.claim_credit_transfer(
                transfer_id=f"t-tomb-{unique}",
                workspace_id=workspace_id,
                amount_microdollars=100,
                source="home",
                accept=False,
            )
            == "rejected"
        )
    except NotImplementedError:
        pytest.skip("backend does not implement cross-plane credit transfer")

    assert (
        store.claim_credit_transfer(
            transfer_id=f"t-tomb-{unique}",
            workspace_id=workspace_id,
            amount_microdollars=100,
            source="home",
            accept=True,
        )
        == "rejected"
    )
    with pytest.raises(ValueError, match="insufficient credits"):
        store.open_credit_transfer(
            transfer_id=f"t-tomb-check-{unique}",
            workspace_id=workspace_id,
            amount_microdollars=1,
            destination="peer",
        )


def test_concurrent_transfers_cannot_overdraw(store: Store, workspace_id: str, unique: str) -> None:
    """Real threads, separate pooled connections on a server-backed backend.

    Four transfers with DIFFERENT ids each try to move the whole balance, so
    idempotency cannot save the backend — only a conditional debit can.
    """
    _fund(store, workspace_id, unique, 100)
    try:
        store.open_credit_transfer(
            transfer_id=f"t-probe-{unique}",
            workspace_id=workspace_id,
            amount_microdollars=1,
            destination="peer",
        )
    except NotImplementedError:
        pytest.skip("backend does not implement cross-plane credit transfer")

    moved: list[bool] = []
    # Anything that is neither "moved" nor the domain's refusal. Without this
    # an escaping exception just left the tally SHORT, and the failure read
    # `assert 0 == 1` with no hint that a store error had reached the caller.
    escaped: list[BaseException] = []
    lock = threading.Lock()

    def attempt(index: int) -> None:
        try:
            store.open_credit_transfer(
                transfer_id=f"t-race-{unique}-{index}",
                workspace_id=workspace_id,
                amount_microdollars=99,
                destination="peer",
            )
            outcome = True
        except ValueError:
            outcome = False
        except BaseException as exc:  # noqa: BLE001 - reported, then re-asserted below
            with lock:
                escaped.append(exc)
            return
        with lock:
            moved.append(outcome)

    threads = [threading.Thread(target=attempt, args=(index,)) for index in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=HANG)

    # Same contract as the concurrent-reserve race: a loser gets the domain's
    # refusal, never an infrastructure error. A backend that resolves the race
    # by ABORTING owes the caller a replay -- see
    # PostgresStore._RETRYABLE_ROLLBACK_SQLSTATES.
    assert not escaped, f"store errors reached the caller: {escaped}"
    assert moved.count(True) == 1, f"oversubscribed the balance: {moved}"


def test_phone_refused_region_persists_without_staging_a_code(
    store: Store, user_id: str
) -> None:
    before = store.get_user(user_id)
    assert before is not None
    before_pending = before.pending_phone
    before_hash = before.phone_code_hash
    updated = store.set_user_phone_last_refused(user_id, "+18765550123")
    assert updated is not None
    reloaded = store.get_user(user_id)
    assert reloaded is not None
    assert reloaded.phone_last_refused == "+18765550123"
    assert reloaded.pending_phone == before_pending
    assert reloaded.phone_code_hash == before_hash
    assert store.set_user_phone_last_refused("missing-round3-user", "+18765550123") is None


@pytest.mark.parametrize("action", ["approve", "webhook"])
def test_round4_refusal_reset_round_trips(store: Store, user_id: str, unique: str, action: str) -> None:
    store.set_user_identity_status(user_id, status="pending", session_id=unique)
    store.set_user_phone_last_refused(user_id, "+18765550123")
    refused = store.get_user(user_id)
    assert refused is not None
    assert refused.phone_last_refused == "+18765550123"
    assert refused.pending_phone is None
    if action == "approve":
        store.set_user_identity_status(user_id, status="approved")
    else:
        assert store.apply_veriff_identity_decision(
            user_id, event_id=unique, session_id=unique, status="approved", decision_code=9001
        ) == "applied"
    reloaded = store.get_user(user_id)
    assert reloaded is not None
    assert reloaded.phone_last_refused is None
    assert reloaded.identity_verified
    assert reloaded.pending_phone is None


def _daily_cap_workspaces(store: Store, unique: str) -> tuple[str, str, str, str]:
    """Fund two workspaces for one owner and one for an independent sender."""
    workspaces = []
    for name, owner in (("a", "alice"), ("b", "alice"), ("c", "carol"), ("r", "recipient")):
        user = store.ensure_user(
            f"{owner}-{unique}", f"{owner}-{unique}@example.com",
            trial_credit_microdollars=0,
        )
        workspace = store.create_workspace(
            user.id, f"{name}-{unique}", trial_credit_microdollars=0,
        )
        assert store.credit_workspace_once(
            workspace.id, 200_000_000, f"fund-{name}-{unique}",
        )
        workspaces.append(workspace.id)
    return workspaces[0], workspaces[1], workspaces[2], workspaces[3]


def test_user_credit_transfer_daily_cap_shared_across_workspaces(
    user_credit_transfer_store: Store, unique: str,
) -> None:
    store = user_credit_transfer_store
    a, b, _, recipient = _daily_cap_workspaces(store, unique)
    when = dt.datetime(2026, 9, 5, 12, tzinfo=dt.UTC)
    assert store.transfer_workspace_credits(
        a, recipient, 60_000_000, f"first-{unique}",
        daily_cap_microdollars=100_000_000, now=when,
    )[0] == "accepted"
    # B has ample funds and no outgoing history of its own: only A's spend blocks this.
    assert store.transfer_workspace_credits(
        b, recipient, 60_000_000, f"blocked-{unique}",
        daily_cap_microdollars=100_000_000, now=when,
    ) == ("daily_limit", None)
    assert store.list_credit_movements(b, kinds=["user_transfer_out"]) == []
    balance = live_credit_summary(b, store=store)
    assert balance is not None and balance["available"] == 200_000_000
    assert store.transfer_workspace_credits(
        b, recipient, 30_000_000, f"smaller-{unique}",
        daily_cap_microdollars=100_000_000, now=when,
    )[0] == "accepted"
    balance = live_credit_summary(b, store=store)
    assert balance is not None and balance["available"] == 170_000_000


def test_user_credit_transfer_daily_cap_independent_between_users(
    user_credit_transfer_store: Store, unique: str,
) -> None:
    store = user_credit_transfer_store
    a, _, c, recipient = _daily_cap_workspaces(store, unique)
    when = dt.datetime(2026, 9, 5, 12, tzinfo=dt.UTC)
    for sender in (a, c):
        assert store.transfer_workspace_credits(
            sender, recipient, 60_000_000, f"send-{sender}-{unique}",
            daily_cap_microdollars=100_000_000, now=when,
        )[0] == "accepted"
        balance = live_credit_summary(sender, store=store)
        assert balance is not None and balance["available"] == 140_000_000
    incoming = store.list_credit_movements(recipient, kinds=["user_transfer_in"])
    assert len(incoming) == 2
    assert sum(m.amount_microdollars for m in incoming) == 120_000_000


def test_user_credit_transfer_daily_cap_replay_does_not_double_count(
    user_credit_transfer_store: Store, unique: str,
) -> None:
    store = user_credit_transfer_store
    a, b, _, recipient = _daily_cap_workspaces(store, unique)
    when = dt.datetime(2026, 9, 5, 12, tzinfo=dt.UTC)
    outcome, first = store.transfer_workspace_credits(
        a, recipient, 60_000_000, f"first-{unique}",
        daily_cap_microdollars=100_000_000, now=when,
    )
    assert outcome == "accepted" and first is not None
    assert store.transfer_workspace_credits(
        a, recipient, 60_000_000, f"first-{unique}",
        daily_cap_microdollars=100_000_000, now=when,
    ) == ("duplicate", first)
    # A replay must leave exactly $40 of the owner's $100 daily allowance.
    assert store.transfer_workspace_credits(
        b, recipient, 40_000_000, f"remaining-{unique}",
        daily_cap_microdollars=100_000_000, now=when,
    )[0] == "accepted"
    assert store.transfer_workspace_credits(
        b, recipient, 1, f"over-{unique}",
        daily_cap_microdollars=100_000_000, now=when,
    ) == ("daily_limit", None)
    outgoing = [
        movement for sender in (a, b)
        for movement in store.list_credit_movements(sender, kinds=["user_transfer_out"])
    ]
    assert len(outgoing) == 2
    assert sum(m.amount_microdollars for m in outgoing) == -100_000_000
    incoming = store.list_credit_movements(recipient, kinds=["user_transfer_in"])
    assert len(incoming) == 2
    assert sum(m.amount_microdollars for m in incoming) == 100_000_000


def test_user_transfer_cap_stays_with_sender_after_ownership_transfer(
    store: Store, user_id: str, workspace_id: str, unique: str,
) -> None:
    carol = store.ensure_user(f"carol-{unique}@example.com", trial_credit_microdollars=0)
    bob = store.ensure_user(f"bob-{unique}@example.com", trial_credit_microdollars=0)
    receiver = store.create_workspace(bob.id, "receiver", trial_credit_microdollars=0)
    second = store.create_workspace(user_id, "second", trial_credit_microdollars=0)
    for wid in (workspace_id, second.id):
        assert store.credit_workspace_once(wid, 10_000_000, f"fund-{wid}-{unique}")
    when = dt.datetime(2026, 9, 5, tzinfo=dt.UTC)
    assert store.transfer_workspace_credits(workspace_id, receiver.id, 2_000_000,
        f"first-{unique}", daily_cap_microdollars=3_000_000, now=when)[0] == "accepted"
    store.transfer_workspace_ownership(workspace_id, carol.id)
    assert store.transfer_workspace_credits(second.id, receiver.id, 2_000_000,
        f"second-{unique}", daily_cap_microdollars=3_000_000, now=when) == ("daily_limit", None)
    assert live_credit_summary(second.id, store=store)["available"] == 10_000_000
    assert store.list_credit_movements(second.id, kinds=["user_transfer_out"]) == []
    # Carol has not spent Alice's historical usage.
    assert store.transfer_workspace_credits(workspace_id, receiver.id, 2_000_000,
        f"carol-{unique}", daily_cap_microdollars=3_000_000, now=when)[0] == "accepted"


def test_user_transfer_failure_between_debit_and_credit_rolls_back(
    store: Store, user_id: str, workspace_id: str, unique: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.fakes.credit_hold import fail_before_transfer_credit

    recipient = store.create_workspace(user_id, "recipient", trial_credit_microdollars=0)
    assert store.credit_workspace_once(workspace_id, 100, f"rollback-fund-{unique}")
    before = [live_credit_summary(wid, store=store) for wid in (workspace_id, recipient.id)]
    with monkeypatch.context() as patch:
        fail_before_transfer_credit(store, recipient.id, patch)
        with pytest.raises(RuntimeError, match="injected before recipient credit"):
            store.transfer_workspace_credits(workspace_id, recipient.id, 60,
                f"rollback-{unique}", daily_cap_microdollars=100)
    assert [live_credit_summary(wid, store=store) for wid in (workspace_id, recipient.id)] == before
    for wid in (workspace_id, recipient.id):
        assert store.list_credit_movements(wid, kinds=["user_transfer_out", "user_transfer_in"]) == []
    assert store.transfer_workspace_credits(workspace_id, recipient.id, 60,
        f"rollback-{unique}", daily_cap_microdollars=100)[0] == "accepted"


# --- Pause causes ------------------------------------------------------------
# update_workspace(billing_paused=...) owns the legacy "migration" cause and
# records it on the workspace document only. The operator abuse latch and its
# clear own "abuse". Neither may drop the other's cause: an abuse clear that
# dropped "migration" would let a quiesced workspace take new work.


def _latch_abuse(store: Store, workspace_id: str, unique: str) -> None:
    assert store.record_workspace_abuse_and_demote(
        workspace_id,
        abuse_ref=f"latch-{unique}",
        operator_identity="ops@example.com",
        reason="confirmed abuse",
    )


def _clear_abuse_then_resume(store: Store, workspace_id: str, unique: str) -> None:
    latched = store.get_workspace(workspace_id)
    assert latched is not None
    assert latched.billing_pause_causes == ["abuse", "migration"]

    assert store.clear_workspace_abuse_pause(
        workspace_id,
        abuse_ref=f"clear-{unique}",
        operator_identity="ops@example.com",
        reason="appeal accepted",
    )
    cleared = store.get_workspace(workspace_id)
    assert cleared is not None
    assert cleared.billing_pause_causes == ["migration"]
    assert cleared.billing_paused is True

    store.update_workspace(workspace_id, billing_paused=False)
    resumed = store.get_workspace(workspace_id)
    assert resumed is not None
    assert resumed.billing_pause_causes == []
    assert resumed.billing_paused is False


def test_abuse_latch_keeps_an_earlier_migration_pause(store, unique, workspace_id):
    store.update_workspace(workspace_id, billing_paused=True)
    _latch_abuse(store, workspace_id, unique)
    _clear_abuse_then_resume(store, workspace_id, unique)


def test_abuse_clear_keeps_a_later_migration_pause(store, unique, workspace_id):
    _latch_abuse(store, workspace_id, unique)
    store.update_workspace(workspace_id, billing_paused=True)
    _clear_abuse_then_resume(store, workspace_id, unique)


# --------------------------------------------------------------------------
# Prepaid generation recording (already-charged usage, e.g. Pool fills)
# --------------------------------------------------------------------------


def _prepaid_generation(
    generation_id: str,
    workspace_id: str,
    key_hash: str,
    *,
    cost: int = 12_500,
    model: str = "anthropic/claude-haiku-4.5",
    requested_model: str = "nyte/fast",
    provider: str = "pool",
    provider_name: str = "Pool",
    tokens_prompt: int = 100,
    tokens_completion: int = 40,
    created_at: str | None = None,
    usage_type: UsageType = UsageType.CREDITS,
    app_markup_microdollars: int = 0,
    custom_model_markup_microdollars: int = 0,
    rampart_byok_reference_microdollars: int | None = None,
) -> Generation:
    return Generation(
        id=generation_id,
        request_id=f"req-{generation_id}",
        workspace_id=workspace_id,
        key_hash=key_hash,
        model=model,
        requested_model=requested_model,
        provider=provider,
        provider_name=provider_name,
        app="TrustedRouter Pool",
        tokens_prompt=tokens_prompt,
        tokens_completion=tokens_completion,
        total_cost_microdollars=cost,
        usage_type=usage_type,
        app_markup_microdollars=app_markup_microdollars,
        custom_model_markup_microdollars=custom_model_markup_microdollars,
        rampart_byok_reference_microdollars=rampart_byok_reference_microdollars,
        speed_tokens_per_second=40.0,
        finish_reason="stop",
        status="success",
        streamed=False,
        usage_estimated=False,
        created_at=(
            created_at
            if created_at is not None
            else dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        ),
    )


class _GenerationSubclass(Generation):
    """A generation by inheritance only: no store records one."""


def test_record_prepaid_generation_is_exactly_once_and_immutable(
    store: Store, workspace_id: str, unique: str
) -> None:
    first_id = f"gen-prepaid-{unique}-1"
    second_id = f"gen-prepaid-{unique}-2"
    first_created_at = "2026-08-01T10:00:00Z"
    original = _prepaid_generation(
        first_id,
        workspace_id,
        f"key-{unique}",
        cost=15_000,
        model="anthropic/claude-haiku-4.5",
        provider_name="Pool",
        tokens_prompt=100,
        tokens_completion=50,
        created_at=first_created_at,
    )

    assert store.record_prepaid_generation(original) is True
    as_first_given = copy.deepcopy(original)

    # Mutate the caller's object after the first write: stored record must stay intact.
    original.total_cost_microdollars = 999_999
    original.model = "mutated/model"
    original.provider_name = "Mutated Provider"
    original.tokens_prompt = 9_999
    original.tokens_completion = 8_888
    original.created_at = "2026-09-09T09:09:09Z"

    # Replay with a brand-new object differing in cost, model, provider_name, tokens, created_at.
    replay = _prepaid_generation(
        first_id,
        workspace_id,
        f"key-{unique}",
        cost=77_777,
        model="openai/gpt-5.4-nano",
        provider_name="Other Provider via Pool",
        tokens_prompt=500,
        tokens_completion=250,
        created_at="2026-08-02T11:11:11Z",
    )
    assert store.record_prepaid_generation(replay) is False
    # The id alone decides: under another workspace and key it is a replay too.
    elsewhere = _prepaid_generation(first_id, f"ws-other-{unique}", f"key-other-{unique}", cost=1)
    assert store.record_prepaid_generation(elsewhere) is False

    loaded = store.get_generation(first_id)
    assert loaded is not None
    assert loaded == as_first_given
    assert loaded.id == first_id
    assert loaded.workspace_id == workspace_id
    assert loaded.total_cost_microdollars == 15_000
    assert loaded.model == "anthropic/claude-haiku-4.5"
    assert loaded.provider_name == "Pool"
    assert loaded.tokens_prompt == 100
    assert loaded.tokens_completion == 50
    assert loaded.created_at == first_created_at

    # A second distinct generation id is recorded independently; a key hash
    # may be empty. The method does not require the Pool label either: a
    # named provider is stored as given.
    second = _prepaid_generation(
        second_id, workspace_id, "", cost=0, provider="anthropic", provider_name="Anthropic",
    )
    second_as_given = dataclasses.replace(second)
    assert store.record_prepaid_generation(second) is True
    loaded_second = store.get_generation(second_id)
    assert loaded_second is not None
    assert loaded_second == second_as_given
    assert loaded_second.id == second_id
    assert loaded_second.key_hash == ""
    assert loaded_second.total_cost_microdollars == 0
    assert loaded_second.provider == "anthropic"
    assert loaded_second.provider_name == "Anthropic"


def test_record_prepaid_generation_moves_no_money_and_touches_no_key_counters(
    store: Store, workspace_id: str, user_id: str, unique: str
) -> None:
    assert store.credit_workspace_once(workspace_id, 100_000, f"evt-prepaid-fund-{unique}")
    _raw_key, api_key = store.create_api_key(
        workspace_id=workspace_id,
        name=f"prepaid-key-{unique}",
        creator_user_id=user_id,
        limit_microdollars=50_000,
        limit_daily_microdollars=50_000,
    )

    credit_before = live_credit_summary(workspace_id, store=store)
    movements_before = store.list_credit_movements(workspace_id)
    key_snapshots_before = store.list_api_keys_with_usage(workspace_id)
    key_before = store.get_key_by_hash(api_key.hash)
    earnings_before = store.earnings_summary(user_id)

    # A model no other test names, so the benchmark read below can only
    # see what these calls wrote.
    model = f"pool-conformance/{unique}"
    generation = _prepaid_generation(
        f"gen-prepaid-nomoney-{unique}",
        workspace_id,
        api_key.hash,
        cost=25_000,
        model=model,
    )
    assert store.record_prepaid_generation(generation) is True
    assert store.record_prepaid_generation(generation) is False

    assert live_credit_summary(workspace_id, store=store) == credit_before
    assert store.list_credit_movements(workspace_id) == movements_before == []
    assert store.list_api_keys_with_usage(workspace_id) == key_snapshots_before
    assert store.get_key_by_hash(api_key.hash) == key_before
    assert store.provider_benchmark_samples(provider="pool", model=model, limit=10) == []
    assert store.earnings_summary(user_id) == earnings_before


def test_record_prepaid_generation_validates_in_order_and_leaves_no_trace(
    store: Store, workspace_id: str, unique: str
) -> None:
    refused_id = f"gen-prepaid-refused-{unique}"
    key_hash = f"key-{unique}"

    # 0. Only a Generation itself, with every required field readable, is a
    # record: that precedes every later error, a missing id included. An extra
    # non-field attribute is not read or stored, and a deleted attribute with
    # a class-level default is read as that default.
    with_less = _prepaid_generation(
        refused_id, workspace_id, key_hash, cost=-1, usage_type=UsageType.BYOK,
        created_at="not-a-timestamp",
    )
    del with_less.request_id
    subclass = _GenerationSubclass(
        **vars(
            _prepaid_generation(
                "", workspace_id, key_hash, cost=-1, usage_type=UsageType.BYOK,
                created_at="not-a-timestamp",
            )
        )
    )
    subclass_with_id = _GenerationSubclass(
        **vars(_prepaid_generation(refused_id, workspace_id, key_hash))
    )
    for not_a_record in (with_less, subclass, subclass_with_id):
        with pytest.raises(ValueError, match="^prepaid_generation_must_be_a_plain_record$"):
            store.record_prepaid_generation(not_a_record)
    assert store.get_generation(refused_id) is None

    extra_id = f"gen-prepaid-extra-{unique}"
    with_more = _prepaid_generation(
        extra_id, workspace_id, key_hash, created_at="2026-08-01T12:00:00Z",
    )
    with_more.not_a_field = 1  # type: ignore[attr-defined]
    expected_more = _prepaid_generation(
        extra_id, workspace_id, key_hash, created_at="2026-08-01T12:00:00Z",
    )
    assert store.record_prepaid_generation(with_more) is True
    loaded_more = store.get_generation(extra_id)
    assert_same_record(loaded_more, expected_more)
    assert loaded_more is not None and not hasattr(loaded_more, "not_a_field")

    default_region_id = f"gen-prepaid-default-region-{unique}"
    deleted_region = _prepaid_generation(
        default_region_id, workspace_id, key_hash, created_at="2026-08-01T12:00:00Z",
    )
    deleted_region.region = "us-east-1"
    del deleted_region.region
    expected_region = _prepaid_generation(
        default_region_id, workspace_id, key_hash, created_at="2026-08-01T12:00:00Z",
    )
    assert store.record_prepaid_generation(deleted_region) is True
    loaded_region = store.get_generation(default_region_id)
    assert loaded_region is not None and loaded_region.region is None
    assert_same_record(loaded_region, expected_region)

    # 1. Missing id or workspace_id precedes all later errors.
    with pytest.raises(ValueError, match="^prepaid_generation_needs_id_and_workspace$"):
        store.record_prepaid_generation(
            _prepaid_generation(
                "",
                workspace_id,
                key_hash,
                cost=-1,
                usage_type=UsageType.BYOK,
                app_markup_microdollars=1,
                created_at="not-a-timestamp",
            )
        )
    with pytest.raises(ValueError, match="^prepaid_generation_needs_id_and_workspace$"):
        store.record_prepaid_generation(
            _prepaid_generation(
                refused_id,
                "",
                key_hash,
                cost=-1,
                usage_type=UsageType.BYOK,
                app_markup_microdollars=1,
                created_at="not-a-timestamp",
            )
        )
    assert store.get_generation(refused_id) is None

    # A key hash that is not text precedes every later error.
    with pytest.raises(ValueError, match="^prepaid_generation_key_hash_must_be_text$"):
        store.record_prepaid_generation(
            _prepaid_generation(
                refused_id,
                workspace_id,
                None,  # type: ignore[arg-type]
                cost=-1,
                usage_type=UsageType.BYOK,
                app_markup_microdollars=1,
                created_at="not-a-timestamp",
            )
        )
    assert store.get_generation(refused_id) is None

    # 2. Field length limits precede cost, usage_type, markup, and created_at.
    too_long_id = "g" * 129
    with pytest.raises(ValueError, match="^prepaid_generation_field_too_long$"):
        store.record_prepaid_generation(
            _prepaid_generation(
                too_long_id,
                workspace_id,
                key_hash,
                cost=-1,
                usage_type=UsageType.BYOK,
                app_markup_microdollars=1,
                created_at="not-a-timestamp",
            )
        )
    with pytest.raises(ValueError, match="^prepaid_generation_field_too_long$"):
        store.record_prepaid_generation(
            _prepaid_generation(refused_id, "w" * 65, key_hash)
        )
    with pytest.raises(ValueError, match="^prepaid_generation_field_too_long$"):
        store.record_prepaid_generation(
            _prepaid_generation(refused_id, workspace_id, "k" * 129)
        )
    assert store.get_generation(refused_id) is None

    # A character an id may not hold, in either id, then a nested value
    # that is not plain text, then a text field or a flag that holds
    # something else, then too much text, then text no store can hold,
    # precede the numbers.
    accented = "caf" + chr(0xE9)
    for refused_ids in (
        (f"{refused_id}#x", workspace_id),
        (refused_id, f"{workspace_id}#x"),
        (f"{refused_id} x", workspace_id),
        (f"{refused_id}-{accented}", workspace_id),
        (refused_id, f"{workspace_id}/x"),
    ):
        with pytest.raises(
            ValueError, match="^prepaid_generation_id_characters_not_allowed$"
        ):
            store.record_prepaid_generation(
                _prepaid_generation(
                    *refused_ids, key_hash, cost=-1, created_at="not-a-timestamp",
                )
            )
    for nested_field, nested_value in (
        ("tool_calls", []),
        ("tool_calls", [{"function": {"name": "f", "arguments": "{}"}}]),
        ("app_categories", ("coding",)),
        ("app_categories", ["coding", 1]),
        ("tags", {"team": 1}),
        ("tags", [("team", "a")]),
        # a dict subclass: the stores' writer would rebuild it as something else
        ("tags", collections.Counter({"team": "a"})),
        ("tags", collections.OrderedDict(team="a")),
    ):
        nested = _prepaid_generation(
            refused_id, workspace_id, key_hash, cost=-1, created_at="not-a-timestamp",
        )
        setattr(nested, nested_field, nested_value)
        nested.app = "a" + chr(0) + "b"
        with pytest.raises(
            ValueError, match="^prepaid_generation_nested_values_not_allowed$"
        ):
            store.record_prepaid_generation(nested)
    for plain_field, not_plain in (
        ("streamed", 1),
        ("client_stream", "yes"),
        ("model", b"model"),
        ("user", 7),
        ("created_at", dt.datetime(2026, 12, 1, tzinfo=dt.UTC)),
    ):
        wrong_type = _prepaid_generation(
            refused_id, workspace_id, key_hash, cost=-1, created_at="not-a-timestamp",
        )
        setattr(wrong_type, plain_field, not_plain)
        wrong_type.app = "a" + chr(0) + "b"
        with pytest.raises(ValueError, match="^prepaid_generation_value_type_not_allowed$"):
            store.record_prepaid_generation(wrong_type)
    for too_much in (
        {"user": "u" * 32_768},
        {"app_categories": [""] * 1_001},
        {"tags": {str(number): "" for number in range(1_001)}},
    ):
        too_large = _prepaid_generation(
            refused_id, workspace_id, key_hash, cost=-1, created_at="not-a-timestamp",
        )
        for large_field, large_value in too_much.items():
            setattr(too_large, large_field, large_value)
        too_large.app = "a" + chr(0) + "b"
        with pytest.raises(ValueError, match="^prepaid_generation_record_too_large$"):
            store.record_prepaid_generation(too_large)
    for unstorable_text in ("a" + chr(0) + "b", "a" + chr(0xD800) + "b"):
        unstorable = _prepaid_generation(
            refused_id, workspace_id, key_hash, cost=-1, created_at="not-a-timestamp",
        )
        unstorable.app = unstorable_text
        with pytest.raises(ValueError, match="^prepaid_generation_text_not_storable$"):
            store.record_prepaid_generation(unstorable)
    assert store.get_generation(refused_id) is None
    assert store.get_generation(f"{refused_id}#x") is None
    assert store.get_generation(f"{refused_id} x") is None

    # 3. Cost: a whole number of at least zero (not a bool), before usage_type, markup, and created_at.
    for bad_cost in (-1, True, False):
        with pytest.raises(ValueError, match="^prepaid_generation_cost_out_of_range$"):
            store.record_prepaid_generation(
                _prepaid_generation(
                    refused_id,
                    workspace_id,
                    key_hash,
                    cost=bad_cost,  # type: ignore[arg-type]
                    usage_type=UsageType.BYOK,
                    app_markup_microdollars=1,
                    created_at="not-a-timestamp",
                )
            )
    assert store.get_generation(refused_id) is None

    # A token count below zero precedes usage_type, markup, and created_at.
    with pytest.raises(ValueError, match="^prepaid_generation_counts_out_of_range$"):
        store.record_prepaid_generation(
            _prepaid_generation(
                refused_id,
                workspace_id,
                key_hash,
                tokens_prompt=-1,
                usage_type=UsageType.BYOK,
                app_markup_microdollars=1,
                created_at="not-a-timestamp",
            )
        )
    assert store.get_generation(refused_id) is None

    # A whole number that travels only in the stored record is bounded too:
    # one of thousands of digits would be kept in memory and refused by the
    # JSON writer of the other stores.
    for record_only_field in ("operator_cost_microdollars", "video_duration_seconds"):
        for too_large in (2**63, 10**4300):
            oversized = _prepaid_generation(
                refused_id, workspace_id, key_hash, usage_type=UsageType.BYOK,
                created_at="not-a-timestamp",
            )
            setattr(oversized, record_only_field, too_large)
            with pytest.raises(ValueError, match="^prepaid_generation_counts_out_of_range$"):
                store.record_prepaid_generation(oversized)
    assert store.get_generation(refused_id) is None

    # A speed too small for the generation time readers derive from it.
    too_slow = _prepaid_generation(
        refused_id, workspace_id, key_hash, usage_type=UsageType.BYOK, created_at="not-a-timestamp",
    )
    too_slow.speed_tokens_per_second = 5e-324
    with pytest.raises(ValueError, match="^prepaid_generation_counts_out_of_range$"):
        store.record_prepaid_generation(too_slow)
    assert store.get_generation(refused_id) is None

    # A speed above 2**53. A JSON column would answer a float of 1e16 or
    # more back as a whole number, where the in-memory store keeps the
    # float; and a larger whole number need not be exactly a float, which
    # is what the analytics column holds.
    for beyond in (9007199254740994.0, 1e16, 1e300, 2**53 + 1, 2**63 - 1):
        too_fast = _prepaid_generation(
            refused_id, workspace_id, key_hash, usage_type=UsageType.BYOK,
            created_at="not-a-timestamp",
        )
        too_fast.speed_tokens_per_second = beyond
        with pytest.raises(ValueError, match="^prepaid_generation_counts_out_of_range$"):
            store.record_prepaid_generation(too_fast)
    assert store.get_generation(refused_id) is None

    # 4. UsageType.CREDITS required, precedes markup and created_at.
    with pytest.raises(ValueError, match="^prepaid_generation_must_be_credits$"):
        store.record_prepaid_generation(
            _prepaid_generation(
                refused_id,
                workspace_id,
                key_hash,
                usage_type=UsageType.BYOK,
                app_markup_microdollars=1,
                created_at="not-a-timestamp",
            )
        )
    assert store.get_generation(refused_id) is None

    # 5. No markup or rampart BYOK reference, precedes created_at.
    for bad_markup in (
        {"app_markup_microdollars": 1},
        {"custom_model_markup_microdollars": 1},
        {"rampart_byok_reference_microdollars": 0},
    ):
        with pytest.raises(ValueError, match="^prepaid_generation_must_carry_no_markup$"):
            store.record_prepaid_generation(
                _prepaid_generation(
                    refused_id,
                    workspace_id,
                    key_hash,
                    created_at="not-a-timestamp",
                    **bad_markup,
                )
            )
    assert store.get_generation(refused_id) is None

    # 6. The time must be written the way iso_now() writes it, in a year
    # the analytics store holds.
    for bad_time in ("not-a-timestamp", "1899-12-31T23:59:59Z", "2300-01-01T00:00:00Z"):
        with pytest.raises(ValueError, match="^prepaid_generation_created_at_invalid$"):
            store.record_prepaid_generation(
                _prepaid_generation(refused_id, workspace_id, key_hash, created_at=bad_time)
            )
    assert store.get_generation(refused_id) is None

    # A previously refused id left no trace and can be recorded cleanly afterward.
    valid = _prepaid_generation(refused_id, workspace_id, key_hash, cost=5_000)
    assert store.record_prepaid_generation(valid) is True
    loaded = store.get_generation(refused_id)
    assert loaded is not None
    assert loaded.total_cost_microdollars == 5_000

    # The rules run on every call: a replay that breaks one is refused, not
    # answered False, and the stored record stays as it was.
    broken_replay = _prepaid_generation(refused_id, workspace_id, key_hash, cost=6_000)
    broken_replay.app = "a" + chr(0) + "b"
    with pytest.raises(ValueError, match="^prepaid_generation_text_not_storable$"):
        store.record_prepaid_generation(broken_replay)
    assert store.get_generation(refused_id) == loaded


def test_record_prepaid_generation_answers_back_every_field_as_given(
    store: Store, workspace_id: str, unique: str
) -> None:
    # The widest and the narrowest record the rules admit. Every store
    # writes each one, and answers back each field with the value and the
    # exact type it was given: what the rules accept, no store refuses or
    # keeps as something else.
    widest = widest_prepaid_generation(
        (f"gen-widest-{unique}-" + "x" * 128)[:128], workspace_id,
    )
    narrowest = narrowest_prepaid_generation(f"gen-narrowest-{unique}", workspace_id)
    assert len(widest.id) == 128
    for given in (widest, narrowest):
        as_given = copy.deepcopy(given)
        assert store.record_prepaid_generation(given) is True
        assert_same_record(store.get_generation(given.id), as_given)
        # a replay writes the record again on some stores before it finds
        # the first: it is answered False, and nothing is kept of it
        assert store.record_prepaid_generation(given) is False
        assert_same_record(store.get_generation(given.id), as_given)


def test_record_prepaid_generation_answers_back_a_speed_as_given(
    store: Store, workspace_id: str, unique: str
) -> None:
    # A float stays a float and a whole number a whole number, whichever
    # way its JSON is written: with a fraction, with a negative exponent,
    # as a whole float just below the limit, or in digits only.
    for number, speed in enumerate(SPEEDS):
        given = _prepaid_generation(
            f"gen-speed-{unique}-{number}", workspace_id, f"key-{unique}", tokens_completion=0,
        )
        given.speed_tokens_per_second = speed
        assert store.record_prepaid_generation(given) is True
        answered = store.get_generation(given.id)
        assert answered is not None
        assert type(answered.speed_tokens_per_second) is type(speed), speed
        assert answered.speed_tokens_per_second == speed


def test_record_prepaid_generation_concurrent_first_calls_record_once(
    store: Store, workspace_id: str, unique: str
) -> None:
    generation_id = f"gen-prepaid-race-{unique}"
    barrier = threading.Barrier(2)
    outcomes: list[tuple[int, bool]] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker(cost: int) -> None:
        gen = _prepaid_generation(generation_id, workspace_id, f"key-{unique}", cost=cost)
        try:
            barrier.wait(timeout=60)
            recorded = store.record_prepaid_generation(gen)
            with lock:
                outcomes.append((cost, recorded))
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            with lock:
                errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(10_000,)),
        threading.Thread(target=worker, args=(20_000,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
        assert not thread.is_alive()

    assert errors == []
    assert sorted(recorded for _cost, recorded in outcomes) == [False, True]
    # the stored record is the one the call that answered True carried
    [winning_cost] = [cost for cost, recorded in outcomes if recorded]
    loaded = store.get_generation(generation_id)
    assert loaded is not None
    assert loaded.total_cost_microdollars == winning_cost


def test_record_prepaid_generation_appears_in_activity_and_usage_series(
    store: Store, workspace_id: str, unique: str
) -> None:
    # Only a backend that serves Activity reads by itself can show this. The
    # Spanner and PostgreSQL stores read Activity from ClickHouse, which the
    # conformance run does not have: what they hand to it, the outbox row, is
    # pinned by their own tests.
    analytics = getattr(store, "_operational_analytics", None)
    if analytics is not None and not hasattr(analytics, "activity_generations"):
        pytest.skip("this backend's conformance reader does not serve Activity")
    try:
        store.activity_events(workspace_id, limit=1)
    except NotImplementedError:
        pytest.skip("backend does not serve Activity without ClickHouse")

    generation_id = f"gen-prepaid-activity-{unique}"
    gen = _prepaid_generation(
        generation_id,
        workspace_id,
        f"key-{unique}",
        cost=18_000,
    )
    assert store.record_prepaid_generation(gen) is True
    assert store.record_prepaid_generation(gen) is False

    events = store.activity_events(workspace_id, limit=10)
    matching_events = [row for row in events if row["id"] == generation_id]
    assert len(matching_events) == 1
    assert matching_events[0]["provider_name"] == "Pool"
    assert matching_events[0]["cost_microdollars"] == 18_000

    grouped = store.activity(workspace_id)
    assert len(grouped) == 1
    assert grouped[0]["requests"] == 1
    assert grouped[0]["usage_microdollars"] == 18_000
    assert grouped[0]["byok_usage_inference_microdollars"] == 0
    assert grouped[0]["provider_name"] == "Pool"

    series = store.usage_series(workspace_id, window_minutes=1440, granularity="day")
    assert sum(bucket["requests"] for bucket in series["buckets"]) == 1
    assert sum(bucket["cost_micro"] for bucket in series["buckets"]) == 18_000
    assert sum(bucket["byok_micro"] for bucket in series["buckets"]) == 0


def test_record_prepaid_generation_ignores_caller_dict_tricks(
    store: Store, workspace_id: str, unique: str,
) -> None:
    key_hash = f"key-{unique}"
    created_at = "2026-08-01T12:00:00Z"

    # (a) changed copy
    id_a = f"gen-prepaid-changed-copy-{unique}"
    pristine_a = _prepaid_generation(id_a, workspace_id, key_hash, created_at=created_at)
    given_a = with_changed_copy_dict(
        _prepaid_generation(id_a, workspace_id, key_hash, created_at=created_at)
    )
    assert store.record_prepaid_generation(given_a) is True
    assert_same_record(store.get_generation(id_a), pristine_a)
    assert store.record_prepaid_generation(given_a) is False
    assert_same_record(store.get_generation(id_a), pristine_a)

    # (b) hidden value
    id_b = f"gen-prepaid-hidden-value-{unique}"
    given_b = with_hidden_bad_model(
        _prepaid_generation(id_b, workspace_id, key_hash, created_at=created_at)
    )
    with pytest.raises(ValueError, match="^prepaid_generation_value_type_not_allowed$"):
        store.record_prepaid_generation(given_b)
    assert store.get_generation(id_b) is None

    # (c) renamed key
    id_c = f"gen-prepaid-renamed-key-{unique}"
    pristine_c = _prepaid_generation(id_c, workspace_id, key_hash, created_at=created_at)
    given_c = with_renamed_model_key(
        _prepaid_generation(id_c, workspace_id, key_hash, created_at=created_at)
    )
    assert store.record_prepaid_generation(given_c) is True
    loaded_c = store.get_generation(id_c)
    assert_same_record(loaded_c, pristine_c)
    assert loaded_c is not None and all(type(key) is str for key in vars(loaded_c))
    assert store.record_prepaid_generation(given_c) is False
    assert_same_record(store.get_generation(id_c), pristine_c)

    # (d) a field whose read raises, whatever it raises
    id_d = f"gen-prepaid-unreadable-{unique}"
    given_d = with_unreadable_model(
        _prepaid_generation(id_d, workspace_id, key_hash, created_at=created_at)
    )
    with pytest.raises(ValueError, match="^prepaid_generation_must_be_a_plain_record$"):
        store.record_prepaid_generation(given_d)
    assert store.get_generation(id_d) is None

    # (e) tags whose keys raise when the mapping is copied
    id_e = f"gen-prepaid-raising-tags-{unique}"
    given_e = with_tags_that_raise_when_copied(
        _prepaid_generation(id_e, workspace_id, key_hash, created_at=created_at)
    )
    with pytest.raises(ValueError, match="^prepaid_generation_nested_values_not_allowed$"):
        store.record_prepaid_generation(given_e)
    assert store.get_generation(id_e) is None


def test_record_prepaid_generation_reads_caller_object_once_per_field(
    store: Store, workspace_id: str, unique: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    all_fields = tuple(field.name for field in dataclasses.fields(Generation))
    expected_counts = {name: 1 for name in all_fields}
    gen_id = f"gen-prepaid-read-once-{unique}"
    given = _prepaid_generation(
        gen_id, workspace_id, f"key-{unique}", created_at="2026-08-01T12:00:00Z",
    )
    given.app_categories = ["coding"]
    given.tags = {"env": "prod"}
    pristine = copy.deepcopy(given)
    replay = copy.deepcopy(given)
    replay.model = "openai/gpt-5.4-nano"
    # every field set, and every field that may be empty left empty: a
    # second read made only for one kind of value shows on one of them
    widest = widest_prepaid_generation(
        (f"gen-read-once-widest-{unique}-" + "x" * 128)[:128], workspace_id,
    )
    narrowest = narrowest_prepaid_generation(
        f"gen-read-once-narrowest-{unique}", workspace_id,
    )

    for target, expected_result in (
        (given, True), (replay, False), (widest, True), (narrowest, True), (widest, False),
    ):
        counts: dict[str, int] = {}

        def counting(
            self: object,
            name: str,
            *,
            _target: object = target,
            _counts: dict[str, int] = counts,
        ) -> Any:
            if self is _target:
                _counts[name] = _counts.get(name, 0) + 1
            return object.__getattribute__(self, name)

        with monkeypatch.context() as patch:
            patch.setattr(Generation, "__getattribute__", counting, raising=False)
            assert store.record_prepaid_generation(target) is expected_result
        assert counts == expected_counts

    assert_same_record(store.get_generation(gen_id), pristine)


def test_record_prepaid_generation_isolates_stored_record_from_caller_mutation(
    store: Store, workspace_id: str, unique: str,
) -> None:
    gen_id = f"gen-prepaid-isolated-{unique}"
    given = _prepaid_generation(
        gen_id, workspace_id, f"key-{unique}", created_at="2026-08-01T12:00:00Z",
    )
    given.app_categories = ["coding"]
    given.tags = {"env": "prod"}
    pristine = copy.deepcopy(given)

    assert store.record_prepaid_generation(given) is True

    given.app_categories.append("mutated")
    given.tags["added"] = "yes"
    given.tags["env"] = "mutated"
    given.model = "mutated/model"
    given.total_cost_microdollars = 999_999

    assert_same_record(store.get_generation(gen_id), pristine)


def test_list_provider_access_for_provider(store: Store, unique: str) -> None:
    user_a = store.ensure_user(
        f"prov-a-{unique}", f"prov-a-{unique}@example.com", trial_credit_microdollars=0
    )
    user_b = store.ensure_user(
        f"prov-b-{unique}", f"prov-b-{unique}@example.com", trial_credit_microdollars=0
    )
    user_c = store.ensure_user(
        f"prov-c-{unique}", f"prov-c-{unique}@example.com", trial_credit_microdollars=0
    )
    first, second = sorted((user_a, user_b), key=lambda user: user.id)

    # Use '_' in the primary slug and a matching character in the other slug so
    # any SQL LIKE-based filter would leak the other provider's grant.
    provider = f"acme_one-{unique}"
    other_provider = f"acmexone-{unique}"

    # Grant the higher user_id first so ordering by user_id is distinct from insertion order.
    second_grant = store.grant_provider_access(second.id, provider, role="admin")
    first_grant = store.grant_provider_access(first.id, provider, role="viewer")
    store.grant_provider_access(user_c.id, other_provider, role="admin")

    listed = store.list_provider_access_for_provider(provider)
    assert listed == [first_grant, second_grant]
    assert [grant.role for grant in listed] == ["viewer", "admin"]

    assert store.list_provider_access_for_provider(provider.upper()) == [first_grant, second_grant]
    assert store.list_provider_access_for_provider(f"  {provider.upper()}  ") == [
        first_grant,
        second_grant,
    ]

    assert store.revoke_provider_access(first.id, provider) is True
    assert store.list_provider_access_for_provider(provider) == [second_grant]

    assert store.list_provider_access_for_provider(f"nobody-{unique}") == []

    with pytest.raises(ValueError):
        store.list_provider_access_for_provider("a/b")

    tail_user = store.ensure_user(
        f"prov-tail-{unique}", f"prov-tail-{unique}@example.com", trial_credit_microdollars=0
    )
    longer_user = store.ensure_user(
        f"prov-longer-{unique}", f"prov-longer-{unique}@example.com", trial_credit_microdollars=0
    )
    tail_provider = f"ai-{unique}"
    longer_provider = f"open-ai-{unique}"
    assert longer_provider.endswith(tail_provider)
    tail_grant = store.grant_provider_access(tail_user.id, tail_provider, role="viewer")
    longer_grant = store.grant_provider_access(longer_user.id, longer_provider, role="admin")
    assert store.list_provider_access_for_provider(tail_provider) == [tail_grant]
    assert store.list_provider_access_for_provider(longer_provider) == [longer_grant]
