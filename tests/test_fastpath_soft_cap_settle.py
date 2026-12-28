"""Settlement of a request the Go edge answered on a key with a lifetime cap
(docs/design/fast-admission-e2-soft-caps.md section 4.6).

Under ``fastpath_pilot_soft_caps`` the edge answers such a request with no
key hold: its reservation row carries ``key_reserved_micro = 0`` and nothing
was written to the key's ``tr_key_limit`` rows. These tests prove what every
terminal of that leased authorization then does to the key:

* a successful settle adds the charge to the key's lifetime usage (and its
  windows), on the row the leased booking derives, and releases nothing:
  ``reserved`` is untouched, never driven below zero, and no release fails;
* Python's own key holds on the same key, taken by requests it answered,
  stay exactly as they were, and settle as before;
* a refund books nothing;
* usage past the cap still books (the overshoot is recorded, not lost), and
  from then on Python's reserve refuses the key;
* the real callers (the route's settle, the outbox drain, the reaper of a
  stream's last snapshot) do the same.

The leased rows here are Python's own: the store's leased insert, and the
route's with the pilot's one condition for capped keys lifted. They are the
rows the edge writes; tests/test_fastpath_edge_rows_settle.py holds Python's
handling of the two to be the same, column by column.
"""

from __future__ import annotations

import copy
import itertools
from typing import Any

import pytest

from tests.test_fastpath_pilot_route import (
    _body,
    _lease_capped_keys,
    _pilot,
    _request,
    _seed,
    _settle_body,
)
from tests.test_fastpath_pilot_store import _funded_workspace, _reservations, _store
from tests.test_fastpath_streams_terminals import (
    REAPED,
    _expire,
    _Fleet,
    _leased_stream,
    fleet,  # noqa: F401 - pytest fixture
)
from trusted_router import storage_gcp
from trusted_router.routes.internal import gateway
from trusted_router.services import settle_outbox_drain
from trusted_router.storage_gcp_authorize import AuthorizeOutcome
from trusted_router.storage_gcp_counters import KEY_LIMIT_TABLE, leased_key_usage_shard
from trusted_router.storage_gcp_key_shard_admin import reshard_key_usage

CAP = 1_000_000
ESTIMATE = 1_000
# What a key booking that went wrong logs (storage_gcp_authorize.
# _log_missing_key_releases, _release_key_or_skip_deleted).
BOOKING_FAULTS = ("key_usage_unbooked_total", "key_usage_shard_fallback_total", "skipped key release",
                  "key usage booking failed")


@pytest.fixture(autouse=True)
def _wait_for_the_shard_count(monkeypatch: pytest.MonkeyPatch) -> None:
    # The leased booking reads the key's shard count off the request path and
    # falls back to shard zero after 100 ms; a test waits for its tiny read.
    from trusted_router import storage_gcp_leased_key_usage as cache_module

    monkeypatch.setattr(cache_module, "WAIT_SECONDS", 120.0)  # a hang guard


def _capped_key(store: Any, *, limit: int = CAP, shards: int = 1, **key: Any) -> tuple[Any, Any]:
    workspace, _uncapped = _funded_workspace(store)
    _raw, capped = store.create_api_key(
        workspace_id=workspace.id, name="capped", creator_user_id="owner", limit_microdollars=limit, **key,
    )
    if shards > 1:
        # The store's own reshard, which partitions the cap over the rows.
        store.update_workspace(workspace.id, billing_paused=True)
        assert reshard_key_usage(store, capped.hash, shards, apply=True).applied
    return workspace, capped


def _rows(db: Any, key: Any) -> list[dict[str, Any]]:
    return [row for (candidate, _shard), row in sorted(db.typed[KEY_LIMIT_TABLE].items()) if candidate == key.hash]


def _authorize(store: Any, workspace: Any, key: Any, authorization_id: str, *, envelope: str | None) -> tuple[Any, Any]:
    """The route's arguments for a capped key: the cap is checked
    (skip_key_limit false), and an envelope makes it a leased authorization."""
    return store.authorize_gateway_typed(
        workspace_id=workspace.id, key_hash=key.hash, authorization_id=authorization_id, estimate=ESTIMATE,
        has_credit_candidate=True, reservation_usage_type="Credits", model_id="model", provider="provider",
        requested_model_id=None, candidate_model_ids=["model"], region="us-central1", endpoint_id="endpoint",
        candidate_endpoint_ids=["endpoint"], idempotency_key=None, idempotency_fingerprint=None,
        key_usage_shards=len(_rows(store._database, key)), skip_key_limit=False, speculate_key_limit=True,
        fastpath_envelope=envelope, fastpath_end_of_life="2026-12-02T06:00:00Z",
    )


def _leased(store: Any, workspace: Any, key: Any, authorization_id: str) -> Any:
    outcome, authorization = _authorize(store, workspace, key, authorization_id, envelope="sealed")
    assert outcome == AuthorizeOutcome.ACCEPTED and authorization is not None
    assert authorization.fastpath_envelope == "sealed"
    return authorization


def _settle_leased(store: Any, authorization: Any, *, actual: int, success: bool = True) -> None:
    result = store.typed_finalize_leased_result(
        authorization.id, success=success, actual_microdollars=actual, selected_usage_type="Credits",
        authorization_snapshot=authorization,
    )
    assert result is not None and result[0].finalized


def _no_booking_fault(caplog: pytest.LogCaptureFixture) -> None:
    for fault in BOOKING_FAULTS:
        assert fault not in caplog.text, fault


@pytest.mark.parametrize("shards", [1, 4, 16])
def test_a_leased_settle_adds_the_charge_to_a_capped_keys_usage_and_releases_no_hold(
    shards: int, caplog: pytest.LogCaptureFixture,
) -> None:
    store, db = _store()
    workspace, key = _capped_key(store, shards=shards)
    before = copy.deepcopy(_rows(db, key))
    assert len(before) == shards and sum(row["limit_micro"] for row in before) == CAP

    authorization = _leased(store, workspace, key, "auth-soft-cap-1")
    # The authorize wrote nothing to the key: no hold, on any row.
    assert _rows(db, key) == before
    (scope,) = _reservations(db, workspace.id)
    assert scope["key_reserved_micro"] == 0 and scope["credit_reserved_micro"] == 0

    _settle_leased(store, authorization, actual=700)

    after = _rows(db, key)
    target = leased_key_usage_shard(authorization.id, shards)
    for shard, (was, row) in enumerate(zip(before, after, strict=True)):
        booked = 700 if shard == target else 0
        assert row["usage"] == was["usage"] + booked, shard
        # Nothing was released: reserved is what it was, and never negative.
        assert row["reserved"] == was["reserved"] == 0, shard
        # The row's share of the cap is settlement's to leave alone.
        assert row["limit_micro"] == was["limit_micro"], shard
        assert (row["day_usage"], row["week_usage"], row["month_usage"]) == (booked,) * 3, shard
        assert row["byok_usage"] == 0, shard
    assert sum(row["usage"] for row in after) == 700
    assert sum(row["limit_micro"] for row in after) == CAP
    assert store.get_gateway_authorization(authorization.id).settled
    _no_booking_fault(caplog)


def test_pythons_own_key_holds_are_untouched_by_a_leased_settle(caplog: pytest.LogCaptureFixture) -> None:
    """A request Python answered holds its estimate on the key; an
    edge-answered request settling beside it books its charge and leaves
    that hold exactly as it was, and Python's settle then releases its own."""
    store, db = _store()
    workspace, key = _capped_key(store)
    outcome, held = _authorize(store, workspace, key, "auth-python-hold", envelope=None)
    assert outcome == AuthorizeOutcome.ACCEPTED and held is not None and held.fastpath_envelope is None
    (row,) = _rows(db, key)
    assert row["reserved"] == ESTIMATE and row["usage"] == 0

    authorization = _leased(store, workspace, key, "auth-soft-cap-2")
    assert _rows(db, key)[0]["reserved"] == ESTIMATE, "the leased authorize holds nothing more"
    _settle_leased(store, authorization, actual=700)
    (row,) = _rows(db, key)
    assert row["reserved"] == ESTIMATE and row["usage"] == 700

    # Python's own settle: its hold released, its charge booked.
    assert store.typed_finalize_gateway_authorization(
        held.id, success=True, actual_microdollars=400, selected_usage_type="Credits",
    )
    (row,) = _rows(db, key)
    assert row["reserved"] == 0 and row["usage"] == 1_100
    _no_booking_fault(caplog)


def test_a_leased_refund_books_nothing_on_a_capped_key(caplog: pytest.LogCaptureFixture) -> None:
    store, db = _store()
    workspace, key = _capped_key(store, shards=4)
    before = copy.deepcopy(_rows(db, key))
    authorization = _leased(store, workspace, key, "auth-soft-cap-refund")
    _settle_leased(store, authorization, actual=0, success=False)
    assert _rows(db, key) == before
    assert store.get_gateway_authorization(authorization.id).settled
    _no_booking_fault(caplog)


def test_usage_past_the_cap_still_books_and_python_then_refuses(caplog: pytest.LogCaptureFixture) -> None:
    """The overshoot the design bounds (section 4.5): edge-answered requests
    in flight settle past the cap. Each charge is booked in full, with no
    hold to make room for it; the row then reads no room, and Python's
    reserve refuses the key, as does the edge's own check."""
    store, db = _store()
    workspace, key = _capped_key(store, limit=2_000)
    first = _leased(store, workspace, key, "auth-in-flight-1")
    second = _leased(store, workspace, key, "auth-in-flight-2")
    third = _leased(store, workspace, key, "auth-in-flight-3")
    for authorization in (first, second, third):
        _settle_leased(store, authorization, actual=900)
    (row,) = _rows(db, key)
    assert row["usage"] == 2_700 > row["limit_micro"] == 2_000
    assert row["reserved"] == 0
    _no_booking_fault(caplog)
    outcome, refused = _authorize(store, workspace, key, "auth-after-the-cap", envelope=None)
    assert outcome == AuthorizeOutcome.KEY_LIMIT_EXCEEDED and refused is None
    assert _rows(db, key)[0]["reserved"] == 0


def test_a_shard_past_its_share_of_the_cap_still_books(caplog: pytest.LogCaptureFixture) -> None:
    """A sharded key's row holds a share of the cap. A leased charge lands on
    the row its authorization derives, whatever room that row has left:
    settlement never needs the row's limit to cover it."""
    store, db = _store()
    workspace, key = _capped_key(store, limit=4_000, shards=4)
    shares = [row["limit_micro"] for row in _rows(db, key)]
    assert shares == [1_000] * 4
    authorization = _leased(store, workspace, key, "auth-soft-cap-share")
    target = leased_key_usage_shard(authorization.id, 4)
    db.typed[KEY_LIMIT_TABLE][(key.hash, target)]["usage"] = 900
    _settle_leased(store, authorization, actual=700)
    rows = _rows(db, key)
    assert rows[target]["usage"] == 1_600 > rows[target]["limit_micro"] == 1_000
    assert [row["limit_micro"] for row in rows] == shares and all(row["reserved"] == 0 for row in rows)
    _no_booking_fault(caplog)


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_a_key_of_several_rows_is_refused_once_none_has_room(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, order: tuple[int, ...],
) -> None:
    """Python reserves row by row, so a row that edge charges took past its
    share does not stop the other: the key goes on past its cap until no row
    has room, and ends past it by what those charges took beyond their row's
    share, no more (section 4.5). Whichever row Python tries first."""
    monkeypatch.setattr(storage_gcp, "randomized_credit_shards", lambda count: order if count == 2 else (0,))
    store, db = _store()
    share = 20 * ESTIMATE
    workspace, key = _capped_key(store, limit=2 * share, shards=2)
    # The edge answers two requests while each row has room for ten holds and
    # more. Both are booked on the first row.
    names = (name for name in (f"auth-edge-{n}" for n in itertools.count()) if leased_key_usage_shard(name, 2) == 0)
    edge = [_leased(store, workspace, key, name) for name in itertools.islice(names, 2)]
    # Python's own requests meanwhile fill that row, and the other but for one.
    db.typed[KEY_LIMIT_TABLE][(key.hash, 0)]["usage"] = share
    db.typed[KEY_LIMIT_TABLE][(key.hash, 1)]["usage"] = share - ESTIMATE
    for authorization in edge:
        _settle_leased(store, authorization, actual=ESTIMATE)
    assert [row["usage"] for row in _rows(db, key)] == [share + 2 * ESTIMATE, share - ESTIMATE]

    # Past the cap as a whole, and one more is taken, on the row with room.
    outcome, taken = _authorize(store, workspace, key, "auth-on-the-other-row", envelope=None)
    assert outcome == AuthorizeOutcome.ACCEPTED and taken is not None
    assert [row["reserved"] for row in _rows(db, key)] == [0, ESTIMATE]
    assert store.typed_finalize_gateway_authorization(
        taken.id, success=True, actual_microdollars=ESTIMATE, selected_usage_type="Credits",
    )
    outcome, refused = _authorize(store, workspace, key, "auth-with-no-room-left", envelope=None)
    assert outcome == AuthorizeOutcome.KEY_LIMIT_EXCEEDED and refused is None
    assert [(row["usage"], row["reserved"]) for row in _rows(db, key)] == [(share + 2 * ESTIMATE, 0), (share, 0)]
    _no_booking_fault(caplog)


@pytest.mark.parametrize("caller", ["sync", "outbox", "reaper"])
def test_the_real_callers_book_a_capped_keys_usage_with_no_hold(
    fleet: _Fleet, caller: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,  # noqa: F811
) -> None:
    """The route's settle, the outbox drain and the reaper of a stream's last
    snapshot, each over a leased authorization on a capped key (the route's
    own leased insert, with the pilot's condition for capped keys lifted)."""
    _lease_capped_keys(monkeypatch)
    store, db, _key = _seed()
    _raw, key = store.api_keys.create(
        workspace_id="ws-pilot", name="capped", creator_user_id="user-pilot", limit_microdollars=CAP,
    )
    (before,) = copy.deepcopy(_rows(db, key))
    if caller == "reaper":
        authorized = _leased_stream(store, db, key)
        authorization = store.get_gateway_authorization(authorized["authorization_id"])
        _expire(db, authorization)
        fleet.answers["/v1/disposition"] = (200, REAPED)
        settle_outbox_drain.reconcile_expired_leases(_pilot())
        cost = 55
    else:
        authorized = gateway._authorize_gateway_sync(_request(), _body(key.hash), _pilot())["data"]
        authorization = store.get_gateway_authorization(authorized["authorization_id"])
        assert authorization is not None and authorization.fastpath_envelope == "sealed-pilot"
        assert _rows(db, key) == [before], "a leased authorize writes nothing to the key"
        if caller == "outbox":
            fleet.answers["/v1/settle"] = (200, {"Status": "recorded"})
        gateway._settle_gateway_authorization(_settle_body(authorized), success=True, settings=_pilot())
        if caller == "outbox":
            row = next(iter(db.settle_outbox.values()))
            row["next_attempt_at"] = "2020-01-01T00:00:00Z"
            fleet.answers["/v1/settle"] = (200, {"Status": "won", "Kind": "settle", "Charge": 306})
            settle_outbox_drain.drain_settle_outbox(10)
        cost = 306
    assert store.get_gateway_authorization(authorized["authorization_id"]).settled
    (row,) = _rows(db, key)
    assert row["usage"] == cost and row["reserved"] == 0 and row["limit_micro"] == CAP
    scope = db.reservations[store.get_gateway_authorization(authorized["authorization_id"]).credit_reservation_id]
    assert scope["key_reserved_micro"] == 0
    _no_booking_fault(caplog)
