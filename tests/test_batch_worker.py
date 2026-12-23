"""Synthetic unit and integration tests for trusted_router.services.batch_worker."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from google.cloud.spanner_v1 import param_types as pt

import tests.test_batch_origin as origin
import tests.test_batch_prepare as prep
from trusted_router.detached_jws import TrustedKey, b64encode, verify
from trusted_router.gateway_boot import GATEWAY_BOOT_KIND, boot_auth_digest
from trusted_router.receipt_keys import b64url_decode
from trusted_router.sealed_budget import Budget
from trusted_router.sealed_start import Hold
from trusted_router.services import batch_booking, batch_frame
from trusted_router.services import batch_dispatch as dispatch
from trusted_router.services.batch_booking import Booking
from trusted_router.services.batch_classification import Pin
from trusted_router.services.batch_dispatch import DispatchIssuer, DispatchQuery
from trusted_router.services.batch_frame import _HIDDEN_MODEL
from trusted_router.services.batch_manifest import (
    MANIFEST_KIND,
    LiveApproval,
    Manifest,
    route_digest,
)
from trusted_router.services.batch_origin import ORIGIN_KIND
from trusted_router.services.batch_prepare import signed_prepare
from trusted_router.services.batch_runs import Job, RunRefused
from trusted_router.services.batch_worker import ProvisionedDispatch, WorkerTerms
from trusted_router.storage_batch_runs import BatchRuns, Shape
from trusted_router.storage_codec import json_body
from trusted_router.storage_gcp_counter_dml import entity_insert_statement

_DISPATCH_NONCE = "f" * 32
_REPLAY_NONCE = "9" * 32
_STARTED_KIND = "test_sealed_start_held"


def _hex64(label: str) -> str:
    return hashlib.sha256(label.encode("ascii")).hexdigest()


def _fixture_request_digest(job: Job, shape: Shape, index: int) -> str:
    # Independently serialize the gateway's synthetic streaming request.
    marker = (
        f"trload/1 run={job.binding.run} phase={shape.phase} kind=managed "
        f"job={shape.job} item={index} pad="
    )
    body = {
        "max_tokens": shape.max_tokens,
        "messages": [{"role": "user", "content": marker.ljust(shape.text_bytes, "x")}],
        "model": _HIDDEN_MODEL,
        "stream": True,
    }
    return _hex64(json.dumps(body, separators=(",", ":")))


def _make_dispatch_issuer(
    seed: int,
    *,
    valid_from: int = prep._STARTS_AT,
    valid_until: int = prep._WORK_DEADLINE,
    signer: Ed25519PrivateKey | None = None,
) -> tuple[Ed25519PrivateKey, DispatchIssuer]:
    if signer is None:
        raw_seed = hashlib.sha256(f"synthetic-dispatch-issuer-{seed}".encode("ascii")).digest()
        key = Ed25519PrivateKey.from_private_bytes(raw_seed)
    else:
        key = signer
    pub = key.public_key().public_bytes_raw()
    kid = b64encode(hashlib.sha256(pub).digest())
    issuer = DispatchIssuer(
        public=pub,
        kid=kid,
        purpose=dispatch.PURPOSE,
        valid_from=valid_from,
        valid_until=valid_until,
    )
    return key, issuer


def _probe_insert_keys() -> tuple[str, str, str]:
    probe_id = f"{prep._OWNER}:{prep._BATCH_ID}:0"
    probe_body = json_body({"v": 1})
    _, params, _ = entity_insert_statement(pt, dispatch.DISPATCH_KIND, probe_id, probe_body)
    kind_key = next(k for k, v in params.items() if v == dispatch.DISPATCH_KIND)
    id_key = next(k for k, v in params.items() if v == probe_id)
    body_key = next(k for k, v in params.items() if v == probe_body)
    return kind_key, id_key, body_key


def _alternate_manifest_row(wenv: dict[str, Any]) -> dict[str, Any]:
    alt_route = route_digest(
        "synthetic-provider-manifest-alt",
        _HIDDEN_MODEL,
        prep._REVISION,
        wenv["scope"].unit_maximum,
    )
    return prep.manifest_value(
        job=wenv["job"],
        shape=wenv["shape"],
        create=wenv["create"],
        pin=wenv["pin"],
        plan=wenv["plan"],
        sequence=wenv["scope"].sequence,
        route_digest=alt_route,
    )


def _alternate_origin_row(wenv: dict[str, Any]) -> dict[str, Any]:
    alt_key, alt_issuer = prep._make_issuer(202)
    alt_proof = origin._sign_jws(
        alt_key,
        {"alg": "EdDSA", "kid": alt_issuer.kid, "typ": prep.PURPOSE + "+jws"},
        origin.canonical(origin._expected_payload_dict(wenv)),
    )
    alt_approval = replace(wenv["approval"], issuer=alt_issuer)
    return origin.origin_value(alt_approval, alt_proof)


def _assert_dispatch_refused(action: Callable[[], Any]) -> None:
    with pytest.raises(RunRefused) as exc_info:
        action()
    assert exc_info.value.args == ("batch dispatch unavailable",)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__ is True


def _dispatch_call(
    worker: ProvisionedDispatch,
    wenv: dict[str, Any],
    body: bytes,
    headers: tuple[str, ...],
) -> Callable[[], tuple[bytes, str]]:
    return partial(
        worker,
        authenticate_service=wenv["authenticate_service"],
        method="POST",
        path=dispatch.PATH,
        body=body,
        boot_headers=headers,
    )


def _verify_dispatch_proof(
    reply: bytes,
    proof: str,
    *,
    body: bytes,
    issuer: DispatchIssuer,
    expected_boot_kid: str,
) -> None:
    assert reply == dispatch.REPLY_BODY
    trusted = TrustedKey(issuer.kid, dispatch.PURPOSE, b64encode(issuer.public))
    verify(proof, (trusted,), dispatch.PURPOSE + "+jws", dispatch.PURPOSE)
    parts = proof.split(".")
    assert len(parts) == 3
    header = json.loads(b64url_decode(parts[0]).decode("ascii"))
    payload = json.loads(b64url_decode(parts[1]).decode("ascii"))
    assert header == {"alg": "EdDSA", "kid": issuer.kid, "typ": dispatch.PURPOSE + "+jws"}
    assert payload == {
        "boot_kid": expected_boot_kid,
        "request_sha256": boot_auth_digest("POST", dispatch.PATH, body).hex(),
        "response_sha256": hashlib.sha256(reply).hexdigest(),
    }


def _assert_committed_once(
    wenv: dict[str, Any],
    *,
    index: int = 0,
    expected_boot_id: str | None = None,
    expected_sequence: int = 1,
    expected_expires_at: int | None = None,
    expected_attempts: int = 1,
) -> int:
    store: prep._FakeStore = wenv["store"]
    wstate: dict[str, Any] = wenv["wstate"]
    terms: WorkerTerms = wstate["terms"]
    dispatch_key = f"{prep._OWNER}:{prep._BATCH_ID}:{index}"

    assert not wstate["bad_dml"]
    assert not wstate["stub_errors"]

    dispatch_writes = [
        tx_id
        for tx_id, kind, eid in store.writes
        if kind == dispatch.DISPATCH_KIND and eid == dispatch_key
    ]
    start_writes = [
        tx_id
        for tx_id, kind, eid in store.writes
        if kind == _STARTED_KIND and eid == terms.hold.reservation
    ]
    assert len(dispatch_writes) == 1
    assert len(start_writes) == 1
    commit_tx = dispatch_writes[0]
    assert start_writes[0] == commit_tx

    assert len(wstate["resolve_calls"]) == expected_attempts
    assert wstate["resolve_calls"][-1][0] == commit_tx
    assert wstate["covered_calls"][-1][0] == commit_tx
    assert wstate["assigned_calls"][-1][0] == commit_tx
    assert wstate["start_calls"][-1][0] == commit_tx
    assert wstate["insert_calls"][-1] == (commit_tx, dispatch.DISPATCH_KIND, dispatch_key)
    assert wstate["sign_calls"] == 1

    stored_record = store.entities[(dispatch.DISPATCH_KIND, dispatch_key)]
    assert stored_record["v"] == 1
    value = stored_record["value"]
    assert value["batch_id"] == prep._BATCH_ID
    assert value["index"] == index
    assert value["boot_id"] == (prep._BOOT_ID if expected_boot_id is None else expected_boot_id)
    assert value["sequence"] == expected_sequence
    assert value["claim_generation"] == terms.booking.claim_generation
    assert value["record_digest"] == wenv["record_digest"]
    assert value["request_sha256"] == terms.booking.request_sha256
    target_exp = terms.booking.expires_at if expected_expires_at is None else expected_expires_at
    assert value["expires_at"] == target_exp

    started = store.entities[(_STARTED_KIND, terms.hold.reservation)]
    assert started == {
        "authorization": terms.hold.authorization,
        "commitment": terms.hold.commitment,
        "reference": terms.hold.reference,
        "until": terms.until.isoformat(),
    }
    return commit_tx


def _assert_no_commit(wenv: dict[str, Any], *, index: int = 0) -> None:
    store: prep._FakeStore = wenv["store"]
    wstate: dict[str, Any] = wenv["wstate"]
    terms: WorkerTerms = wstate["terms"]
    dispatch_key = f"{prep._OWNER}:{prep._BATCH_ID}:{index}"

    assert not wstate["bad_dml"]
    assert not wstate["stub_errors"]
    assert (dispatch.DISPATCH_KIND, dispatch_key) not in store.entities
    assert (_STARTED_KIND, terms.hold.reservation) not in store.entities
    assert all(w[1] != dispatch.DISPATCH_KIND for w in store.writes)
    assert all(w[1] != _STARTED_KIND for w in store.writes)
    assert wstate["sign_calls"] == 0


def _make_worker_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    dispatch_now: int = prep._CREATE_NOW + 5,
    query_expires_at: int = prep._CREATE_EXPIRES,
    booking_expires_at: int | None = None,
    until: dt.datetime | None = None,
    index: int = 0,
    env_kwargs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    env = origin._make_origin_env(monkeypatch, **(env_kwargs or {}))

    prep_body, prep_headers = env["make_request"]()
    confirm_body, confirm_headers = env["make_request"](
        operation="confirm",
        nonce=prep._CONFIRM_NONCE,
    )
    for body, headers in ((prep_body, prep_headers), (confirm_body, confirm_headers)):
        reply, proof = signed_prepare(
            runs=env["runs"],
            pt=pt,
            authenticate_service=env["authenticate_service"],
            method="POST",
            path=prep.PATH,
            body=body,
            boot_headers=headers,
            resolver=env["resolver"],
            verify_original=env["verify_original"],
            issuer=env["issuer"],
            sign=env["issuer_key"].sign,
            clock=env["sign_clock"],
        )
        prep._verify_reply_and_proof(
            reply,
            proof,
            body=body,
            issuer=env["issuer"],
            expected_digest=env["record_digest"],
            expected_boot_kid=env["boot_kid"],
        )

    kind_key, id_key, body_key = _probe_insert_keys()
    dispatch_issuer_key, dispatch_issuer = _make_dispatch_issuer(301)

    request_sha256 = _fixture_request_digest(env["job"], env["shape"], index)
    permit_sha256 = _hex64(f"synthetic-worker-handle-{index}")
    commitment = _hex64(f"synthetic-accounting-commitment-{index}")
    assert commitment != permit_sha256
    fingerprint = _hex64(f"synthetic-fingerprint-{index}")
    reservation = "sbc-" + _hex64(f"synthetic-reservation-{index}")[:32]
    authorization = f"auth_synthetic_{index:02d}"

    effective_booking_exp = query_expires_at if booking_expires_at is None else booking_expires_at
    effective_until = prep._utc(query_expires_at) if until is None else until

    booking = Booking(
        job=env["job"],
        index=index,
        record_digest=env["record_digest"],
        request_sha256=request_sha256,
        permit_sha256=permit_sha256,
        boot_id=prep._BOOT_ID,
        sequence=1,
        claim_generation=1,
        expires_at=effective_booking_exp,
        budget=env["plan"].budget,
        route_sha256=env["route_digest"],
        authorization_id=authorization,
        reservation_id=reservation,
    )
    hold = Hold(
        reservation=reservation,
        authorization=authorization,
        workspace=env["binding"].workspace_id,
        account=env["plan"].account,
        run_id=env["plan"].budget.run_id,
        reference=env["plan"].references[index],
        fingerprint=fingerprint,
        commitment=commitment,
        model_id=_HIDDEN_MODEL,
        provider=prep._PROVIDER,
        maximum=env["scope"].unit_maximum,
    )
    live = LiveApproval(
        pins=(env["pin"],),
        accepted_images=frozenset({prep._IMAGE}),
        approved=True,
        route_digest=env["route_digest"],
    )
    terms = WorkerTerms(
        live=live,
        booking=booking,
        hold=hold,
        provider=prep._PROVIDER,
        model=_HIDDEN_MODEL,
        revision=prep._REVISION,
        until=effective_until,
    )

    wstate: dict[str, Any] = {
        "terms": terms,
        "resolve_calls": [],
        "covered_calls": [],
        "assigned_calls": [],
        "start_calls": [],
        "insert_calls": [],
        "sign_calls": 0,
        "budget_covered": True,
        "item_assigned": True,
        "start_ok": True,
        "bad_dml": [],
        "stub_errors": [],
    }

    def execute_update(
        tx: prep._FakeTx,
        sql: str,
        *,
        params: dict[str, Any],
        param_types: dict[str, Any],
    ) -> int:
        kind = params.get(kind_key)
        entity_id = params.get(id_key)
        raw_body = params.get(body_key)
        if (
            kind != dispatch.DISPATCH_KIND
            or type(entity_id) is not str
            or type(raw_body) is not str
        ):
            wstate["bad_dml"].append(("invalid_args", kind, entity_id))
            raise AssertionError("unexpected execute_update arguments")
        expected_sql, expected_params, expected_types = entity_insert_statement(
            pt, kind, entity_id, raw_body
        )
        if sql != expected_sql or params != expected_params or param_types != expected_types:
            wstate["bad_dml"].append(("mismatch", kind, entity_id))
            raise AssertionError("unexpected dispatch insert statement")
        wstate["insert_calls"].append((tx.tx_id, kind, entity_id))
        key = (kind, entity_id)
        if key in tx.snapshot or key in tx.pending:
            return 0
        tx.pending[key] = json.loads(raw_body)
        return 1

    def fake_covered(
        tx: prep._FakeTx,
        param_types: Any,
        budget: Budget,
        *,
        active: bool = False,
    ) -> bool:
        if not isinstance(tx, prep._FakeTx) or param_types is not pt or active is not True:
            wstate["stub_errors"].append("covered")
            raise AssertionError("invalid sealed_budget.covered call")
        wstate["covered_calls"].append((tx.tx_id, budget, active))
        return bool(wstate["budget_covered"])

    def fake_assigned(
        tx: prep._FakeTx,
        param_types: Any,
        *,
        budget: Budget,
        hold: Hold,
        index: int,
        generation: int,
        until: dt.datetime,
    ) -> bool:
        if not isinstance(tx, prep._FakeTx) or param_types is not pt:
            wstate["stub_errors"].append("assigned")
            raise AssertionError("invalid sealed_assigned.assigned call")
        wstate["assigned_calls"].append((tx.tx_id, budget, hold, index, generation, until))
        return bool(wstate["item_assigned"])

    def fake_start_held(
        tx: prep._FakeTx,
        param_types: Any,
        *,
        hold: Hold,
        until: dt.datetime,
    ) -> dt.datetime | None:
        if not isinstance(tx, prep._FakeTx) or param_types is not pt:
            wstate["stub_errors"].append("start_held")
            raise AssertionError("invalid sealed_start.start_held call")
        wstate["start_calls"].append((tx.tx_id, hold, until))
        if not wstate["start_ok"]:
            return None
        key = (_STARTED_KIND, hold.reservation)
        if key in tx.snapshot or key in tx.pending:
            return None
        tx.pending[key] = {
            "authorization": hold.authorization,
            "commitment": hold.commitment,
            "reference": hold.reference,
            "until": until.isoformat(),
        }
        return until

    def resolve(tx: Any, manifest: Manifest, pin: Pin, item_index: int) -> WorkerTerms:
        if (
            not isinstance(tx, prep._FakeTx)
            or not isinstance(manifest, Manifest)
            or not isinstance(pin, Pin)
        ):
            wstate["stub_errors"].append("resolve")
            raise AssertionError("invalid resolve arguments")
        wstate["resolve_calls"].append((tx.tx_id, manifest, pin, item_index))
        return wstate["terms"]

    def sign(data: bytes) -> bytes:
        wstate["sign_calls"] += 1
        return dispatch_issuer_key.sign(data)

    monkeypatch.setattr(prep._FakeTx, "execute_update", execute_update, raising=False)
    monkeypatch.setattr(batch_booking.sealed_budget, "covered", fake_covered)
    monkeypatch.setattr(batch_booking.sealed_assigned, "assigned", fake_assigned)
    monkeypatch.setattr(batch_booking.sealed_start, "start_held", fake_start_held)

    env["state"]["tx_now"] = dispatch_now
    env["state"]["sign_now"] = dispatch_now

    def make_dispatch_request(
        *,
        booking_override: Booking | None = None,
        api_key_lookup_hash: str = prep._OWNER,
        batch_id: str = prep._BATCH_ID,
        boot_id: str | None = None,
        claim_generation: int | None = None,
        expires_at: int = query_expires_at,
        item_index: int | None = None,
        nonce: str = _DISPATCH_NONCE,
        permit_override: str | None = None,
        record_digest: str = env["record_digest"],
        request_override: str | None = None,
        run_generation: int = env["binding"].generation,
        sequence: int | None = None,
        signer: Ed25519PrivateKey = env["boot_key"],
        signer_kid: str = env["boot_kid"],
        method: str = "POST",
        path: str = dispatch.PATH,
    ) -> tuple[bytes, tuple[str, ...]]:
        active_booking = wstate["terms"].booking if booking_override is None else booking_override
        query = DispatchQuery(
            api_key_lookup_hash=api_key_lookup_hash,
            batch_id=batch_id,
            boot_id=active_booking.boot_id if boot_id is None else boot_id,
            claim_generation=(
                active_booking.claim_generation if claim_generation is None else claim_generation
            ),
            expires_at=expires_at,
            index=active_booking.index if item_index is None else item_index,
            nonce=nonce,
            permit_sha256=(
                active_booking.permit_sha256 if permit_override is None else permit_override
            ),
            record_digest=record_digest,
            request_sha256=(
                active_booking.request_sha256 if request_override is None else request_override
            ),
            run_generation=run_generation,
            sequence=active_booking.sequence if sequence is None else sequence,
            v=1,
        )
        raw = query.encode()
        header = prep._sign_boot_header(signer, signer_kid, raw, method=method, path=path)
        return raw, (header,)

    def make_worker(
        *,
        runs: BatchRuns | None = None,
        pins: tuple[Pin, ...] | None = None,
        accepted_images: frozenset[str] | None = None,
        issuer: DispatchIssuer | None = None,
        sign_fn: Callable[[bytes], bytes] | None = None,
    ) -> ProvisionedDispatch:
        return ProvisionedDispatch(
            runs=env["runs"] if runs is None else runs,
            approval=env["approval"],
            pt=pt,
            pins=(env["pin"],) if pins is None else pins,
            accepted_images=frozenset({prep._IMAGE}) if accepted_images is None else accepted_images,
            issuer=dispatch_issuer if issuer is None else issuer,
            sign=sign if sign_fn is None else sign_fn,
            clock=env["sign_clock"],
            resolve=resolve,
        )

    return {
        **env,
        "wstate": wstate,
        "dispatch_issuer_key": dispatch_issuer_key,
        "dispatch_issuer": dispatch_issuer,
        "make_dispatch_request": make_dispatch_request,
        "make_worker": make_worker,
    }


def test_positive_dispatch_and_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    wenv = _make_worker_env(monkeypatch)
    worker = wenv["make_worker"]()
    body, headers = wenv["make_dispatch_request"]()

    reply, proof = _dispatch_call(worker, wenv, body, headers)()
    _verify_dispatch_proof(
        reply,
        proof,
        body=body,
        issuer=wenv["dispatch_issuer"],
        expected_boot_kid=wenv["boot_kid"],
    )
    _assert_committed_once(wenv, expected_expires_at=prep._CREATE_EXPIRES)

    replay_body, replay_headers = wenv["make_dispatch_request"](nonce=_REPLAY_NONCE)
    for req_body, req_headers in ((body, headers), (replay_body, replay_headers)):
        _assert_dispatch_refused(_dispatch_call(worker, wenv, req_body, req_headers))

    assert len(wenv["wstate"]["resolve_calls"]) == 1
    assert len(wenv["wstate"]["start_calls"]) == 1
    assert wenv["wstate"]["sign_calls"] == 1


def test_positive_replacement_worker_after_creator_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    wenv = _make_worker_env(
        monkeypatch,
        env_kwargs={"pin_valid_until": prep._PERMIT_END},
    )
    store: prep._FakeStore = wenv["store"]
    store.entities.pop((GATEWAY_BOOT_KIND, wenv["boot_kid"]))

    worker_now = prep._PERMIT_END + 10
    worker_permit_end = worker_now + 30
    worker_expires_at = worker_now + 20
    assert worker_now > wenv["approval"].pin.valid_until

    wenv["state"]["tx_now"] = worker_now
    wenv["state"]["sign_now"] = worker_now

    worker_key, worker_jwk, worker_kid = prep._make_boot_key(2)
    store.put(GATEWAY_BOOT_KIND, worker_kid, prep._make_boot(kid=worker_kid, jwk=worker_jwk))
    worker_pin = Pin(prep._OTHER_BOOT_ID, worker_kid, prep._IMAGE, prep._PIN_VALID_UNTIL)
    wenv["runs"].issue(wenv["binding"], prep._OTHER_BOOT_ID, 1, worker_permit_end - 5)
    wenv["runs"].issue(wenv["binding"], prep._OTHER_BOOT_ID, 2, worker_permit_end)

    base_terms: WorkerTerms = wenv["wstate"]["terms"]
    worker_booking = replace(
        base_terms.booking,
        boot_id=prep._OTHER_BOOT_ID,
        sequence=2,
        expires_at=worker_expires_at,
    )
    worker_live = LiveApproval(
        pins=(worker_pin,),
        accepted_images=frozenset({prep._IMAGE}),
        approved=True,
        route_digest=wenv["route_digest"],
    )
    wenv["wstate"]["terms"] = replace(
        base_terms,
        live=worker_live,
        booking=worker_booking,
        until=prep._utc(worker_expires_at),
    )

    worker = wenv["make_worker"](pins=(worker_pin,))
    body, headers = wenv["make_dispatch_request"](
        booking_override=worker_booking,
        expires_at=worker_expires_at,
        signer=worker_key,
        signer_kid=worker_kid,
    )

    reply, proof = _dispatch_call(worker, wenv, body, headers)()
    _verify_dispatch_proof(
        reply,
        proof,
        body=body,
        issuer=wenv["dispatch_issuer"],
        expected_boot_kid=worker_kid,
    )
    _assert_committed_once(
        wenv,
        expected_boot_id=prep._OTHER_BOOT_ID,
        expected_sequence=2,
        expected_expires_at=worker_expires_at,
    )
    assert (GATEWAY_BOOT_KIND, wenv["boot_kid"]) not in store.entities


def test_positive_retry_commits_once(monkeypatch: pytest.MonkeyPatch) -> None:
    wenv = _make_worker_env(monkeypatch)
    wenv["store"].abort_remaining = 1
    worker = wenv["make_worker"]()
    body, headers = wenv["make_dispatch_request"]()

    reply, proof = _dispatch_call(worker, wenv, body, headers)()
    _verify_dispatch_proof(
        reply,
        proof,
        body=body,
        issuer=wenv["dispatch_issuer"],
        expected_boot_kid=wenv["boot_kid"],
    )
    _assert_committed_once(wenv, expected_expires_at=prep._CREATE_EXPIRES, expected_attempts=2)
    assert len(wenv["wstate"]["start_calls"]) == 2
    assert wenv["wstate"]["start_calls"][0][0] != wenv["wstate"]["start_calls"][1][0]


@pytest.mark.parametrize("case", ["query", "booking", "both"])
def test_wrong_scheduled_item_never_starts(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    wenv = _make_worker_env(monkeypatch, index=1)
    state = wenv["wstate"]
    terms: WorkerTerms = state["terms"]
    other = _fixture_request_digest(wenv["job"], wenv["shape"], 0)
    assert other != terms.booking.request_sha256
    if case in ("booking", "both"):
        state["terms"] = replace(terms, booking=replace(terms.booking, request_sha256=other))
    body, headers = wenv["make_dispatch_request"](
        request_override=terms.booking.request_sha256 if case == "booking" else other,
    )
    query = DispatchQuery.parse(body)
    assert query.index == state["terms"].booking.index == 1
    if case == "both":
        assert query.request_sha256 == state["terms"].booking.request_sha256 == other

    _assert_dispatch_refused(_dispatch_call(wenv["make_worker"](), wenv, body, headers))
    assert len(state["resolve_calls"]) == (1 if case == "booking" else 0)
    assert not state["covered_calls"]
    assert not state["assigned_calls"]
    assert not state["start_calls"]
    assert not state["insert_calls"]
    _assert_no_commit(wenv, index=1)


@pytest.mark.parametrize("changed_booking", [False, True])
def test_scheduled_item_recomputed_on_transaction_retry(
    monkeypatch: pytest.MonkeyPatch, changed_booking: bool,
) -> None:
    wenv = _make_worker_env(monkeypatch, index=1)
    state = wenv["wstate"]
    store: prep._FakeStore = wenv["store"]
    store.abort_remaining = 1
    original = batch_frame._restricted_request_digest
    checks: list[tuple[int, Job, Shape, int]] = []

    def observe(job: Job, shape: Shape, index: int) -> str:
        checks.append((len(state["start_calls"]), job, shape, index))
        return original(job, shape, index)

    def replace_booking(_tx_id: int) -> None:
        terms: WorkerTerms = state["terms"]
        other = _fixture_request_digest(wenv["job"], wenv["shape"], 0)
        state["terms"] = replace(terms, booking=replace(terms.booking, request_sha256=other))

    monkeypatch.setattr(batch_frame, "_restricted_request_digest", observe)
    if changed_booking:
        store.on_retry_abort = replace_booking
    body, headers = wenv["make_dispatch_request"]()
    call = _dispatch_call(wenv["make_worker"](), wenv, body, headers)
    if changed_booking:
        _assert_dispatch_refused(call)
        _assert_no_commit(wenv, index=1)
        first, second = state["resolve_calls"]
        assert first[0] != second[0]
        for key in ("covered_calls", "assigned_calls", "start_calls", "insert_calls"):
            assert [entry[0] for entry in state[key]] == [first[0]]
    else:
        reply, proof = call()
        _verify_dispatch_proof(
            reply, proof, body=body, issuer=wenv["dispatch_issuer"],
            expected_boot_kid=wenv["boot_kid"],
        )
        _assert_committed_once(wenv, index=1, expected_attempts=2)
    assert checks == [(i, wenv["job"], wenv["shape"], 1) for i in (0, 1)]


@pytest.mark.parametrize("case", ["wrong_runs_owner", "changed_account_lookup"])
def test_invalid_owner_refused(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    wenv = _make_worker_env(monkeypatch)
    runs = wenv["runs"]
    if case == "wrong_runs_owner":
        runs = BatchRuns(wenv["store"], prep._WORKSPACE, "9" * 64, wenv["tx_clock"])
    else:
        wenv["store"].put("api_key_lookup", prep._OWNER, {"key_id": "key_synthetic_other"})

    worker = wenv["make_worker"](runs=runs)
    body, headers = wenv["make_dispatch_request"]()
    _assert_dispatch_refused(_dispatch_call(worker, wenv, body, headers))
    _assert_no_commit(wenv)


@pytest.mark.parametrize("case", ["missing", "tampered_manifest"])
def test_invalid_manifest_refused(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    wenv = _make_worker_env(monkeypatch)
    manifest_key = (MANIFEST_KIND, f"{prep._OWNER}:{prep._BATCH_ID}")
    if case == "missing":
        wenv["store"].entities.pop(manifest_key)
    else:
        wenv["store"].entities[manifest_key] = _alternate_manifest_row(wenv)

    worker = wenv["make_worker"]()
    body, headers = wenv["make_dispatch_request"]()
    _assert_dispatch_refused(_dispatch_call(worker, wenv, body, headers))
    _assert_no_commit(wenv)


@pytest.mark.parametrize("case", ["missing", "replaced_origin"])
def test_invalid_origin_refused(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    wenv = _make_worker_env(monkeypatch)
    origin_key = (ORIGIN_KIND, wenv["approval"].entity_id)
    if case == "missing":
        wenv["store"].entities.pop(origin_key)
    else:
        wenv["store"].entities[origin_key] = _alternate_origin_row(wenv)

    worker = wenv["make_worker"]()
    body, headers = wenv["make_dispatch_request"]()
    _assert_dispatch_refused(_dispatch_call(worker, wenv, body, headers))
    _assert_no_commit(wenv)


@pytest.mark.parametrize("case", ["changed_provider", "changed_live_route_digest"])
def test_changed_route_refused(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    wenv = _make_worker_env(monkeypatch)
    terms: WorkerTerms = wenv["wstate"]["terms"]
    other_provider = "synthetic-provider-alt"
    other_digest = route_digest(
        other_provider,
        _HIDDEN_MODEL,
        prep._REVISION,
        wenv["scope"].unit_maximum,
    )
    if case == "changed_provider":
        wenv["wstate"]["terms"] = replace(
            terms,
            provider=other_provider,
            live=replace(terms.live, route_digest=other_digest),
            booking=replace(terms.booking, route_sha256=other_digest),
            hold=replace(terms.hold, provider=other_provider),
        )
    else:
        wenv["wstate"]["terms"] = replace(
            terms,
            live=replace(terms.live, route_digest=other_digest),
        )

    worker = wenv["make_worker"]()
    body, headers = wenv["make_dispatch_request"]()
    _assert_dispatch_refused(_dispatch_call(worker, wenv, body, headers))
    _assert_no_commit(wenv)


@pytest.mark.parametrize("case", ["rotated_kid", "unaccepted_image"])
def test_changed_active_worker_pin_refused(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    wenv = _make_worker_env(monkeypatch)
    terms: WorkerTerms = wenv["wstate"]["terms"]
    if case == "rotated_kid":
        _, _, other_kid = prep._make_boot_key(9)
        rotated_pin = Pin(prep._BOOT_ID, other_kid, prep._IMAGE, prep._PIN_VALID_UNTIL)
        wenv["wstate"]["terms"] = replace(terms, live=replace(terms.live, pins=(rotated_pin,)))
    else:
        wenv["wstate"]["terms"] = replace(
            terms,
            live=replace(terms.live, accepted_images=frozenset({prep._OTHER_IMAGE})),
        )

    worker = wenv["make_worker"]()
    body, headers = wenv["make_dispatch_request"]()
    _assert_dispatch_refused(_dispatch_call(worker, wenv, body, headers))
    _assert_no_commit(wenv)


@pytest.mark.parametrize("case", ["account", "reference", "maximum", "reused_worker_handle"])
def test_changed_hold_fields_refused(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    wenv = _make_worker_env(monkeypatch)
    terms: WorkerTerms = wenv["wstate"]["terms"]
    if case == "account":
        bad_hold = replace(terms.hold, account="key_synthetic_other")
    elif case == "reference":
        bad_hold = replace(terms.hold, reference=wenv["plan"].references[1])
    elif case == "maximum":
        bad_hold = replace(terms.hold, maximum=wenv["scope"].unit_maximum + 1)
    else:
        bad_hold = replace(terms.hold, commitment=terms.booking.permit_sha256)
    wenv["wstate"]["terms"] = replace(terms, hold=bad_hold)

    worker = wenv["make_worker"]()
    body, headers = wenv["make_dispatch_request"]()
    _assert_dispatch_refused(_dispatch_call(worker, wenv, body, headers))
    _assert_no_commit(wenv)


@pytest.mark.parametrize(
    "case",
    [
        "fractional_beyond_plan",
        "fractional_before_query_expiry",
        "fractional_beyond_booking",
        "naive_datetime",
        "non_utc_offset",
    ],
)
def test_bad_deadline_refused(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    booking_exp = prep._ALLOW_UNTIL + 10 if case == "fractional_beyond_plan" else None
    wenv = _make_worker_env(monkeypatch, booking_expires_at=booking_exp)
    terms: WorkerTerms = wenv["wstate"]["terms"]
    base_exp = prep._utc(prep._CREATE_EXPIRES)

    if case == "fractional_beyond_plan":
        bad_until = wenv["plan"].allow_until + dt.timedelta(microseconds=1)
    elif case == "fractional_before_query_expiry":
        bad_until = base_exp - dt.timedelta(microseconds=1)
    elif case == "fractional_beyond_booking":
        bad_until = base_exp + dt.timedelta(microseconds=1)
    elif case == "naive_datetime":
        bad_until = base_exp.replace(tzinfo=None)
    else:
        bad_until = base_exp.astimezone(dt.timezone(dt.timedelta(hours=1)))

    wenv["wstate"]["terms"] = replace(terms, until=bad_until)
    worker = wenv["make_worker"]()
    body, headers = wenv["make_dispatch_request"]()
    _assert_dispatch_refused(_dispatch_call(worker, wenv, body, headers))
    _assert_no_commit(wenv)


@pytest.mark.parametrize("case", ["reused_origin_issuer", "expired_issuer", "reused_boot_key"])
def test_invalid_issuer_refused(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    wenv = _make_worker_env(monkeypatch)
    if case == "reused_origin_issuer":
        bad_key, bad_issuer = _make_dispatch_issuer(302, signer=wenv["class_issuer_key"])
    elif case == "expired_issuer":
        bad_key, bad_issuer = _make_dispatch_issuer(303, valid_until=prep._CREATE_NOW + 6)
    else:
        bad_key, bad_issuer = _make_dispatch_issuer(304, signer=wenv["boot_key"])

    def bad_sign(data: bytes) -> bytes:
        wenv["wstate"]["sign_calls"] += 1
        return bad_key.sign(data)

    worker = wenv["make_worker"](issuer=bad_issuer, sign_fn=bad_sign)
    body, headers = wenv["make_dispatch_request"]()
    _assert_dispatch_refused(_dispatch_call(worker, wenv, body, headers))
    _assert_no_commit(wenv)


def test_aborted_attempt_with_revoked_approval_rolls_back_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wenv = _make_worker_env(monkeypatch)
    store: prep._FakeStore = wenv["store"]
    store.abort_remaining = 1

    def revoke_on_retry(_tx_id: int) -> None:
        terms: WorkerTerms = wenv["wstate"]["terms"]
        wenv["wstate"]["terms"] = replace(terms, live=replace(terms.live, approved=False))

    store.on_retry_abort = revoke_on_retry
    worker = wenv["make_worker"]()
    body, headers = wenv["make_dispatch_request"]()

    _assert_dispatch_refused(_dispatch_call(worker, wenv, body, headers))
    assert len(wenv["wstate"]["resolve_calls"]) == 2
    assert wenv["wstate"]["resolve_calls"][0][0] != wenv["wstate"]["resolve_calls"][1][0]
    assert len(wenv["wstate"]["start_calls"]) == 1
    assert wenv["wstate"]["start_calls"][0][0] == wenv["wstate"]["resolve_calls"][0][0]
    _assert_no_commit(wenv)


@pytest.mark.parametrize("case", ["changed_live_route", "changed_live_pin", "changed_stored_origin"])
def test_aborted_attempt_with_changed_approval_on_retry_refused(
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    wenv = _make_worker_env(monkeypatch)
    store: prep._FakeStore = wenv["store"]
    store.abort_remaining = 1

    def mutate_on_retry(_tx_id: int) -> None:
        terms: WorkerTerms = wenv["wstate"]["terms"]
        if case == "changed_live_route":
            alt_route = route_digest(
                "synthetic-provider-retry",
                _HIDDEN_MODEL,
                prep._REVISION,
                wenv["scope"].unit_maximum,
            )
            wenv["wstate"]["terms"] = replace(terms, live=replace(terms.live, route_digest=alt_route))
        elif case == "changed_live_pin":
            _, _, other_kid = prep._make_boot_key(12)
            alt_pin = Pin(prep._BOOT_ID, other_kid, prep._IMAGE, prep._PIN_VALID_UNTIL)
            wenv["wstate"]["terms"] = replace(terms, live=replace(terms.live, pins=(alt_pin,)))
        else:
            origin_key = (ORIGIN_KIND, wenv["approval"].entity_id)
            store.entities[origin_key] = _alternate_origin_row(wenv)

    store.on_retry_abort = mutate_on_retry
    worker = wenv["make_worker"]()
    body, headers = wenv["make_dispatch_request"]()

    _assert_dispatch_refused(_dispatch_call(worker, wenv, body, headers))
    expected_resolves = 1 if case == "changed_stored_origin" else 2
    assert len(wenv["wstate"]["resolve_calls"]) == expected_resolves
    assert len(wenv["wstate"]["start_calls"]) == 1
    assert wenv["wstate"]["start_calls"][0][0] == wenv["wstate"]["resolve_calls"][0][0]
    _assert_no_commit(wenv)


@pytest.mark.parametrize("case", ["budget_uncovered", "item_unassigned", "start_refused"])
def test_ledger_gate_refusals(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    wenv = _make_worker_env(monkeypatch)
    if case == "budget_uncovered":
        wenv["wstate"]["budget_covered"] = False
    elif case == "item_unassigned":
        wenv["wstate"]["item_assigned"] = False
    else:
        wenv["wstate"]["start_ok"] = False

    worker = wenv["make_worker"]()
    body, headers = wenv["make_dispatch_request"]()
    _assert_dispatch_refused(_dispatch_call(worker, wenv, body, headers))
    if case in ("budget_uncovered", "item_unassigned"):
        assert not wenv["wstate"]["start_calls"]
    else:
        assert len(wenv["wstate"]["start_calls"]) == 1
    _assert_no_commit(wenv)


def test_regressed_clock_after_aborted_attempt_refuses_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    wenv = _make_worker_env(monkeypatch)
    store: prep._FakeStore = wenv["store"]
    store.abort_remaining = 1
    wenv["state"]["tx_now"] = prep._CREATE_NOW + 2
    wenv["state"]["sign_now"] = prep._CREATE_NOW + 2

    def regress(_tx_id: int) -> None:
        wenv["state"]["tx_now"] = prep._CREATE_NOW + 1

    store.on_retry_abort = regress
    worker = wenv["make_worker"]()
    body, headers = wenv["make_dispatch_request"]()
    _assert_dispatch_refused(_dispatch_call(worker, wenv, body, headers))
    assert len(wenv["wstate"]["resolve_calls"]) == 1
    assert len(wenv["wstate"]["start_calls"]) == 1
    _assert_no_commit(wenv)


def test_database_clock_before_signing_interval_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    wenv = _make_worker_env(monkeypatch, dispatch_now=prep._CREATE_NOW)
    wenv["state"]["sign_now"] = prep._CREATE_NOW + 2
    issuer = replace(wenv["dispatch_issuer"], valid_from=prep._CREATE_NOW + 1)
    worker = wenv["make_worker"](issuer=issuer)
    body, headers = wenv["make_dispatch_request"]()
    _assert_dispatch_refused(_dispatch_call(worker, wenv, body, headers))
    assert not wenv["wstate"]["resolve_calls"]
    assert not wenv["wstate"]["start_calls"]
    _assert_no_commit(wenv)


@pytest.mark.parametrize("db_offset", [1, 5])
def test_database_clock_in_signing_interval_accepted(
    monkeypatch: pytest.MonkeyPatch, db_offset: int,
) -> None:
    wenv = _make_worker_env(monkeypatch, dispatch_now=prep._CREATE_NOW + db_offset)
    wenv["state"]["sign_now"] = prep._CREATE_NOW + 2
    issuer = replace(wenv["dispatch_issuer"], valid_from=prep._CREATE_NOW + 1)
    worker = wenv["make_worker"](issuer=issuer)
    body, headers = wenv["make_dispatch_request"]()
    reply, proof = _dispatch_call(worker, wenv, body, headers)()
    _verify_dispatch_proof(
        reply, proof, body=body, issuer=issuer, expected_boot_kid=wenv["boot_kid"],
    )
    _assert_committed_once(wenv, expected_expires_at=prep._CREATE_EXPIRES)
