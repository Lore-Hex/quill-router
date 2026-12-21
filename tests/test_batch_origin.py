"""Synthetic unit and integration tests for trusted_router.services.batch_origin."""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tests import test_batch_prepare as _prep
from trusted_router.detached_jws import b64encode, canonical
from trusted_router.gateway_boot import boot_auth_digest
from trusted_router.sealed_budget import Budget
from trusted_router.services import batch_origin
from trusted_router.services.batch_classification import PATH, Classification, Query
from trusted_router.services.batch_controller import ClassificationController
from trusted_router.services.batch_frame import _HIDDEN_MODEL, restricted_digest
from trusted_router.services.batch_manifest import (
    MANIFEST_KIND,
    ManifestResolver,
    manifest_digest,
    route_digest,
)
from trusted_router.services.batch_origin import (
    ORIGIN_KIND,
    OriginalApproval,
    OriginalResolver,
    ProvisionedAdmission,
    origin_value,
)
from trusted_router.services.batch_prepare import signed_prepare
from trusted_router.services.batch_reply import PURPOSE, ReplyIssuer, signed_classification
from trusted_router.services.batch_runs import Binding, RunRefused
from trusted_router.services.batch_transport import MAX_PROOF_LENGTH
from trusted_router.storage_batch_runs import BatchRuns, _scope


class _SubStr(str):
    pass


class _SubDict(dict[str, Any]):
    pass


def _assert_origin_refused(action: Callable[[], Any]) -> None:
    with pytest.raises(RunRefused) as exc_info:
        action()
    assert exc_info.value.args == ("batch origin unavailable",)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__ is True


def _sign_jws(
    key: Ed25519PrivateKey,
    header: dict[str, Any],
    payload_bytes: bytes,
) -> str:
    material = b64encode(canonical(header)) + "." + b64encode(payload_bytes)
    signature = key.sign(material.encode("ascii"))
    return material + "." + b64encode(signature)


def _expected_payload_dict(env: dict[str, Any]) -> dict[str, str]:
    create: Query = env["create"]
    binding: Binding = env["binding"]
    reply = Classification(create, binding.workspace_id, "restricted", binding).encode()
    return {
        "boot_kid": env["pin"].kid,
        "request_sha256": boot_auth_digest("POST", PATH, create.encode()).hex(),
        "response_sha256": hashlib.sha256(reply).hexdigest(),
    }


def _direct_tx(store: _prep._FakeStore, tx_id: int = 99) -> _prep._FakeTx:
    return _prep._FakeTx(tx_id, copy.deepcopy(store.entities))


def _make_origin_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    classified_at: int = _prep._CREATE_NOW,
    class_issuer_valid_from: int = _prep._STARTS_AT,
    class_issuer_valid_until: int | None = None,
    **env_kwargs: Any,
) -> dict[str, Any]:
    env = _prep._make_env(monkeypatch, **env_kwargs)
    work_deadline = env["binding"].work_deadline
    class_issuer_key, class_issuer = _prep._make_issuer(
        201,
        valid_from=class_issuer_valid_from,
        valid_until=work_deadline if class_issuer_valid_until is None else class_issuer_valid_until,
    )
    create: Query = env["create"]
    create_body = create.encode()
    create_header = _prep._sign_boot_header(env["boot_key"], env["boot_kid"], create_body)

    prev_tx_now = env["state"]["tx_now"]
    env["state"]["tx_now"] = classified_at
    try:
        class_reply, class_proof = signed_classification(
            runs=env["runs"],
            authenticate_service=env["authenticate_service"],
            method="POST",
            path=PATH,
            body=create_body,
            boot_headers=(create_header,),
            pins=(env["pin"],),
            accepted_images=frozenset({_prep._IMAGE}),
            issuer=class_issuer,
            sign=class_issuer_key.sign,
            clock=lambda: classified_at,
        )
    finally:
        env["state"]["tx_now"] = prev_tx_now

    expected_reply = Classification(
        create, env["binding"].workspace_id, "restricted", env["binding"]
    ).encode()
    assert class_reply == expected_reply

    approval = OriginalApproval(
        scope=env["scope"],
        create=create,
        pin=env["pin"],
        plan=env["plan"],
        route_digest=env["route_digest"],
        issuer=class_issuer,
        classified_at=classified_at,
        expected_digest=env["manifest_digest"],
    )
    row = origin_value(approval, class_proof)
    store: _prep._FakeStore = env["store"]
    store.put(ORIGIN_KIND, approval.entity_id, row)
    origin_resolver = OriginalResolver(store=store, approval=approval)

    return {
        **env,
        "class_issuer_key": class_issuer_key,
        "class_issuer": class_issuer,
        "class_reply": class_reply,
        "class_proof": class_proof,
        "classified_at": classified_at,
        "approval": approval,
        "origin_row": row,
        "origin_resolver": origin_resolver,
    }


def test_origin_value_entity_id_repr_immutability_and_single_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _make_origin_env(monkeypatch)
    store: _prep._FakeStore = env["store"]
    approval: OriginalApproval = env["approval"]
    resolver: OriginalResolver = env["origin_resolver"]

    assert ORIGIN_KIND == "batch_run_origin"
    assert approval.entity_id == f"{_prep._OWNER}:{_prep._NONCE}"

    reads_before = len(store.reads)
    writes_before = len(store.writes)
    row = origin_value(approval, env["class_proof"])
    assert row == {
        "v": 1,
        "manifest_digest": env["manifest_digest"],
        "classified_at": env["classified_at"],
        "proof": env["class_proof"],
    }
    assert type(row) is dict
    assert set(row) == {"v", "manifest_digest", "classified_at", "proof"}
    assert len(store.reads) == reads_before
    assert len(store.writes) == writes_before

    # Immutable, slotted, private repr.
    assert not hasattr(approval, "__dict__")
    assert not hasattr(resolver, "__dict__")
    with pytest.raises(AttributeError):
        approval.classified_at = env["classified_at"] + 1  # type: ignore[misc]
    with pytest.raises(AttributeError):
        resolver.approval = approval  # type: ignore[misc]

    for obj in (approval, resolver):
        rendered = repr(obj)
        for secret in (
            _prep._OWNER,
            _prep._BATCH_ID,
            _prep._BOOT_ID,
            _prep._NONCE,
            env["manifest_digest"],
            env["route_digest"],
            env["class_issuer"].kid,
            env["class_proof"],
        ):
            assert secret not in rendered

    # Direct resolver call reads exactly one origin row, never the manifest, and writes nothing.
    tx = _direct_tx(store, tx_id=42)
    returned = resolver(tx, env["job"], env["shape"], env["record_digest"])
    assert returned == env["plan"]
    new_reads = store.reads[reads_before:]
    assert new_reads == [(42, ORIGIN_KIND, approval.entity_id)]
    assert all(kind != MANIFEST_KIND for _, kind, _ in new_reads)
    assert len(store.writes) == writes_before


def test_valid_after_original_expiry_and_cold_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Historical classification issuer expires at _CREATE_EXPIRES, before _CONFIRM_NOW.
    env = _make_origin_env(
        monkeypatch,
        class_issuer_valid_until=_prep._CREATE_EXPIRES,
    )
    store: _prep._FakeStore = env["store"]
    approval: OriginalApproval = env["approval"]
    resolver: OriginalResolver = env["origin_resolver"]

    prep_body, prep_headers = env["make_request"](
        operation="prepare",
        expires_at=_prep._CREATE_EXPIRES,
        nonce=_prep._PREPARE_NONCE,
    )
    reads_before_prepare = len(store.reads)
    reply, proof = signed_prepare(
        runs=env["runs"],
        resolver=env["resolver"],
        pt=object(),
        authenticate_service=env["authenticate_service"],
        method="POST",
        path=PATH,
        body=prep_body,
        boot_headers=prep_headers,
        issuer=env["issuer"],
        sign=env["issuer_key"].sign,
        clock=env["sign_clock"],
        verify_original=resolver,
    )
    _prep._verify_reply_and_proof(
        reply,
        proof,
        body=prep_body,
        issuer=env["issuer"],
        expected_digest=env["record_digest"],
        expected_boot_kid=env["boot_kid"],
    )
    prepare_origin_reads = [
        entry for entry in store.reads[reads_before_prepare:] if entry[1] == ORIGIN_KIND
    ]
    assert len(prepare_origin_reads) == 1
    assert prepare_origin_reads[0][2] == approval.entity_id
    writes_after_prepare = len(store.writes)
    assert writes_after_prepare > 0

    # Advance well past both original create expiry and historical classification issuer expiry.
    env["state"]["tx_now"] = _prep._CONFIRM_NOW
    env["state"]["sign_now"] = _prep._CONFIRM_NOW
    assert _prep._CONFIRM_NOW > env["create"].expires_at
    assert _prep._CONFIRM_NOW > env["class_issuer"].valid_until

    fresh_runs = BatchRuns(store, _prep._WORKSPACE, _prep._OWNER, env["tx_clock"])
    fresh_manifest = ManifestResolver(
        store=store,
        scope=env["scope"],
        expected_digest=env["manifest_digest"],
        clock=env["tx_clock"],
        check_live=env["check_live"],
    )
    fresh_origin = OriginalResolver(store=store, approval=approval)

    confirm_body, confirm_headers = env["make_request"](
        operation="confirm",
        expires_at=_prep._PERMIT_END,
        nonce=_prep._CONFIRM_NONCE,
    )
    reads_before_confirm = len(store.reads)
    confirm_reply, confirm_proof = signed_prepare(
        runs=fresh_runs,
        resolver=fresh_manifest,
        pt=object(),
        authenticate_service=env["authenticate_service"],
        method="POST",
        path=PATH,
        body=confirm_body,
        boot_headers=confirm_headers,
        issuer=env["issuer"],
        sign=env["issuer_key"].sign,
        clock=env["sign_clock"],
        verify_original=fresh_origin,
    )
    _prep._verify_reply_and_proof(
        confirm_reply,
        confirm_proof,
        body=confirm_body,
        issuer=env["issuer"],
        expected_digest=env["record_digest"],
        expected_boot_kid=env["boot_kid"],
    )
    assert len(store.writes) == writes_after_prepare
    confirm_origin_reads = [
        entry for entry in store.reads[reads_before_confirm:] if entry[1] == ORIGIN_KIND
    ]
    assert len(confirm_origin_reads) == 1
    assert confirm_origin_reads[0][2] == approval.entity_id


@pytest.mark.parametrize(
    "case",
    [
        "tampered_signature",
        "wrong_signer_key",
        "wrong_typ",
        "wrong_kid",
        "extra_header_field",
        "extra_claim",
        "missing_claim",
        "non_canonical_spaces",
        "unsorted_payload_keys",
        "different_boot_kid",
        "different_request_sha256",
        "different_response_sha256",
        "ordinary_response_sha256",
        "oversized_unstructured",
        "oversized_valid_jws",
        "empty_proof",
        "non_str_proof",
        "str_subclass_proof",
    ],
)
def test_proof_refusals_changed_wrongly_signed_extra_claims_and_oversized(
    case: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _make_origin_env(monkeypatch)
    store: _prep._FakeStore = env["store"]
    approval: OriginalApproval = env["approval"]
    resolver: OriginalResolver = env["origin_resolver"]
    issuer: ReplyIssuer = env["class_issuer"]
    test_signer: Ed25519PrivateKey = env["class_issuer_key"]

    base_header: dict[str, Any] = {
        "alg": "EdDSA",
        "kid": issuer.kid,
        "typ": PURPOSE + "+jws",
    }
    base_claims = _expected_payload_dict(env)
    valid_rebuilt = _sign_jws(test_signer, base_header, canonical(base_claims))
    assert origin_value(approval, valid_rebuilt)["proof"] == valid_rebuilt

    bad_proof: Any
    if case == "tampered_signature":
        last = "A" if env["class_proof"][-1] != "A" else "B"
        bad_proof = env["class_proof"][:-1] + last
    elif case == "wrong_signer_key":
        other_key, _ = _prep._make_issuer(999)
        bad_proof = _sign_jws(other_key, base_header, canonical(base_claims))
    elif case == "wrong_typ":
        bad_proof = _sign_jws(test_signer, {**base_header, "typ": PURPOSE}, canonical(base_claims))
    elif case == "wrong_kid":
        _, other_issuer = _prep._make_issuer(998)
        bad_proof = _sign_jws(test_signer, {**base_header, "kid": other_issuer.kid}, canonical(base_claims))
    elif case == "extra_header_field":
        bad_proof = _sign_jws(test_signer, {**base_header, "extra": "x"}, canonical(base_claims))
    elif case == "extra_claim":
        bad_proof = _sign_jws(test_signer, base_header, canonical({**base_claims, "extra": 1}))
    elif case == "missing_claim":
        trimmed = {k: v for k, v in base_claims.items() if k != "response_sha256"}
        bad_proof = _sign_jws(test_signer, base_header, canonical(trimmed))
    elif case == "non_canonical_spaces":
        spaced = json.dumps(base_claims, sort_keys=True).encode("ascii")
        assert spaced != canonical(base_claims)
        bad_proof = _sign_jws(test_signer, base_header, spaced)
    elif case == "unsorted_payload_keys":
        unsorted = json.dumps(
            {
                "response_sha256": base_claims["response_sha256"],
                "boot_kid": base_claims["boot_kid"],
                "request_sha256": base_claims["request_sha256"],
            },
            separators=(",", ":"),
            sort_keys=False,
        ).encode("ascii")
        assert unsorted != canonical(base_claims)
        bad_proof = _sign_jws(test_signer, base_header, unsorted)
    elif case == "different_boot_kid":
        _, _, other_kid = _prep._make_boot_key(55)
        bad_proof = _sign_jws(test_signer, base_header, canonical({**base_claims, "boot_kid": other_kid}))
    elif case == "different_request_sha256":
        resume_q = replace(env["create"], operation="resume")
        bad_req = boot_auth_digest("POST", PATH, resume_q.encode()).hex()
        bad_proof = _sign_jws(
            test_signer, base_header, canonical({**base_claims, "request_sha256": bad_req})
        )
    elif case == "different_response_sha256":
        other_binding = replace(env["binding"], generation=2)
        other_reply = Classification(
            env["create"], other_binding.workspace_id, "restricted", other_binding
        ).encode()
        bad_resp = hashlib.sha256(other_reply).hexdigest()
        bad_proof = _sign_jws(
            test_signer, base_header, canonical({**base_claims, "response_sha256": bad_resp})
        )
    elif case == "ordinary_response_sha256":
        ord_reply = Classification(
            env["create"], env["binding"].workspace_id, "ordinary", None
        ).encode()
        bad_resp = hashlib.sha256(ord_reply).hexdigest()
        bad_proof = _sign_jws(
            test_signer, base_header, canonical({**base_claims, "response_sha256": bad_resp})
        )
    elif case == "oversized_unstructured":
        bad_proof = "a" * (MAX_PROOF_LENGTH + 1)
    elif case == "oversized_valid_jws":
        padded = {**base_claims, "pad": "x" * MAX_PROOF_LENGTH}
        bad_proof = _sign_jws(test_signer, base_header, canonical(padded))
        assert len(bad_proof) > MAX_PROOF_LENGTH
    elif case == "empty_proof":
        bad_proof = ""
    elif case == "non_str_proof":
        bad_proof = env["class_proof"].encode("ascii")
    elif case == "str_subclass_proof":
        bad_proof = _SubStr(env["class_proof"])
    else:
        raise AssertionError(case)

    verify_calls: list[bool] = []
    if case in ("oversized_unstructured", "oversized_valid_jws"):
        def _record_verify(*_args: Any, **_kwargs: Any) -> Any:
            verify_calls.append(True)
            raise RunRefused("should not reach verify")

        monkeypatch.setattr(batch_origin, "verify", _record_verify)

    _assert_origin_refused(lambda: origin_value(approval, bad_proof))

    bad_row = {**env["origin_row"], "proof": bad_proof}
    store.put(ORIGIN_KIND, approval.entity_id, bad_row)
    _assert_origin_refused(
        lambda: resolver(_direct_tx(store), env["job"], env["shape"], env["record_digest"])
    )
    assert verify_calls == []


@pytest.mark.parametrize(
    "case",
    [
        "missing_row",
        "list_row",
        "str_row",
        "dict_subclass_row",
        "missing_v",
        "missing_manifest_digest",
        "missing_classified_at",
        "missing_proof",
        "extra_key",
        "str_subclass_key",
        "v_two",
        "v_zero",
        "v_bool_true",
        "v_str",
        "different_manifest_digest",
        "zero_manifest_digest",
        "uppercase_manifest_digest",
        "str_subclass_manifest_digest",
        "classified_at_plus_one",
        "classified_at_bool_true",
        "classified_at_float",
        "classified_at_str",
        "store_error_hidden",
    ],
)
def test_row_missing_malformed_type_confusion_and_store_errors(
    case: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _make_origin_env(monkeypatch)
    store: _prep._FakeStore = env["store"]
    approval: OriginalApproval = env["approval"]
    resolver: OriginalResolver = env["origin_resolver"]
    row = dict(env["origin_row"])

    if case == "store_error_hidden":
        class _ExplodingStore:
            def _read_entity_tx(self, tx: Any, kind: str, entity_id: str, cls: type[Any]) -> Any:
                raise RuntimeError("sensitive storage error detail")

        failing_resolver = OriginalResolver(store=_ExplodingStore(), approval=approval)  # type: ignore[arg-type]
        _assert_origin_refused(
            lambda: failing_resolver(
                _direct_tx(store), env["job"], env["shape"], env["record_digest"]
            )
        )
        return

    if case == "missing_row":
        store.entities.pop((ORIGIN_KIND, approval.entity_id), None)
    elif case == "list_row":
        store.put(ORIGIN_KIND, approval.entity_id, [row])
    elif case == "str_row":
        store.put(ORIGIN_KIND, approval.entity_id, "not-a-dict")
    elif case == "dict_subclass_row":
        store.put(ORIGIN_KIND, approval.entity_id, _SubDict(row))
    elif case == "missing_v":
        row.pop("v")
        store.put(ORIGIN_KIND, approval.entity_id, row)
    elif case == "missing_manifest_digest":
        row.pop("manifest_digest")
        store.put(ORIGIN_KIND, approval.entity_id, row)
    elif case == "missing_classified_at":
        row.pop("classified_at")
        store.put(ORIGIN_KIND, approval.entity_id, row)
    elif case == "missing_proof":
        row.pop("proof")
        store.put(ORIGIN_KIND, approval.entity_id, row)
    elif case == "extra_key":
        row["body"] = "unexpected"
        store.put(ORIGIN_KIND, approval.entity_id, row)
    elif case == "str_subclass_key":
        bad_key_row = {
            _SubStr("v"): row["v"],
            "manifest_digest": row["manifest_digest"],
            "classified_at": row["classified_at"],
            "proof": row["proof"],
        }
        store.put(ORIGIN_KIND, approval.entity_id, bad_key_row)
    elif case == "v_two":
        row["v"] = 2
        store.put(ORIGIN_KIND, approval.entity_id, row)
    elif case == "v_zero":
        row["v"] = 0
        store.put(ORIGIN_KIND, approval.entity_id, row)
    elif case == "v_bool_true":
        row["v"] = True
        store.put(ORIGIN_KIND, approval.entity_id, row)
    elif case == "v_str":
        row["v"] = "1"
        store.put(ORIGIN_KIND, approval.entity_id, row)
    elif case == "different_manifest_digest":
        row["manifest_digest"] = "f" * 64
        store.put(ORIGIN_KIND, approval.entity_id, row)
    elif case == "zero_manifest_digest":
        row["manifest_digest"] = "0" * 64
        store.put(ORIGIN_KIND, approval.entity_id, row)
    elif case == "uppercase_manifest_digest":
        row["manifest_digest"] = row["manifest_digest"].upper()
        store.put(ORIGIN_KIND, approval.entity_id, row)
    elif case == "str_subclass_manifest_digest":
        row["manifest_digest"] = _SubStr(row["manifest_digest"])
        store.put(ORIGIN_KIND, approval.entity_id, row)
    elif case == "classified_at_plus_one":
        row["classified_at"] = env["classified_at"] + 1
        store.put(ORIGIN_KIND, approval.entity_id, row)
    elif case == "classified_at_bool_true":
        row["classified_at"] = True
        store.put(ORIGIN_KIND, approval.entity_id, row)
    elif case == "classified_at_float":
        row["classified_at"] = float(env["classified_at"])
        store.put(ORIGIN_KIND, approval.entity_id, row)
    elif case == "classified_at_str":
        row["classified_at"] = str(env["classified_at"])
        store.put(ORIGIN_KIND, approval.entity_id, row)
    else:
        raise AssertionError(case)

    _assert_origin_refused(
        lambda: resolver(_direct_tx(store), env["job"], env["shape"], env["record_digest"])
    )


@pytest.mark.parametrize(
    "case",
    [
        "scope_pin_boot_mismatch",
        "scope_create_boot_mismatch",
        "scope_authority_mismatch",
        "scope_unit_maximum_mismatch",
        "plan_allow_before_run_start",
        "expected_digest_mismatch",
        "expected_digest_zero",
        "expected_digest_uppercase",
        "route_digest_mismatch",
        "create_operation_resume",
        "create_owner_mismatch",
        "different_run_in_plan",
        "classified_before_run_start",
        "classified_at_work_deadline",
        "classified_at_create_expiry",
        "classified_too_early_for_create",
        "classified_bool_as_int",
        "pin_shorter_than_create",
        "issuer_starts_after_classified",
        "issuer_ends_before_create_expiry",
        "issuer_same_kid_as_pin",
        "issuer_same_key_as_boot",
        "route_digest_str_subclass",
        "expected_digest_str_subclass",
        "wrong_scope_type",
        "wrong_issuer_type",
        "wrong_pin_type",
        "wrong_plan_type",
    ],
)
def test_approval_validation_scope_digest_run_times_pin_issuer_and_types(
    case: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _make_origin_env(monkeypatch)
    kwargs: dict[str, Any] = {
        "scope": env["scope"],
        "create": env["create"],
        "pin": env["pin"],
        "plan": env["plan"],
        "route_digest": env["route_digest"],
        "issuer": env["class_issuer"],
        "classified_at": env["classified_at"],
        "expected_digest": env["manifest_digest"],
    }

    def _recompute_digest() -> str:
        return manifest_digest(
            job=kwargs["scope"].job,
            shape=kwargs["scope"].shape,
            create=kwargs["create"],
            pin=kwargs["pin"],
            plan=kwargs["plan"],
            sequence=kwargs["scope"].sequence,
            route_digest=kwargs["route_digest"],
        )

    if case == "scope_pin_boot_mismatch":
        kwargs["scope"] = replace(env["scope"], boot_id=_prep._OTHER_BOOT_ID)
    elif case == "scope_create_boot_mismatch":
        kwargs["create"] = replace(env["create"], boot_id=_prep._OTHER_BOOT_ID)
    elif case == "scope_authority_mismatch":
        kwargs["scope"] = replace(env["scope"], authority="3" * 64)
    elif case == "scope_unit_maximum_mismatch":
        kwargs["scope"] = replace(env["scope"], unit_maximum=env["scope"].unit_maximum + 1)
    elif case == "plan_allow_before_run_start":
        kwargs["plan"] = replace(env["plan"], allow_from=_prep._utc(_prep._STARTS_AT - 1))
        kwargs["expected_digest"] = _recompute_digest()
    elif case == "expected_digest_mismatch":
        kwargs["expected_digest"] = "f" * 64
    elif case == "expected_digest_zero":
        kwargs["expected_digest"] = "0" * 64
    elif case == "expected_digest_uppercase":
        kwargs["expected_digest"] = env["manifest_digest"].upper()
    elif case == "route_digest_mismatch":
        kwargs["route_digest"] = route_digest(
            _prep._PROVIDER, _HIDDEN_MODEL, "rev-other", env["scope"].unit_maximum
        )
    elif case == "create_operation_resume":
        kwargs["create"] = replace(env["create"], operation="resume")
    elif case == "create_owner_mismatch":
        kwargs["create"] = replace(env["create"], api_key_lookup_hash="9" * 64)
    elif case == "different_run_in_plan":
        other_binding = replace(env["binding"], run="run-2")
        other_budget = Budget(
            _scope(other_binding),
            _prep._AUTHORITY,
            _prep._OWNER,
            _prep._BATCH_ID,
            env["job"].quantity,
            env["scope"].unit_maximum,
        )
        kwargs["plan"] = replace(env["plan"], budget=other_budget)
    elif case == "classified_before_run_start":
        kwargs["classified_at"] = _prep._STARTS_AT - 1
    elif case == "classified_at_work_deadline":
        kwargs["classified_at"] = _prep._WORK_DEADLINE
    elif case == "classified_at_create_expiry":
        kwargs["classified_at"] = _prep._CREATE_EXPIRES
    elif case == "classified_too_early_for_create":
        create_late = replace(env["create"], expires_at=_prep._CREATE_NOW + 31)
        kwargs["create"] = create_late
        kwargs["expected_digest"] = _recompute_digest()
    elif case == "classified_bool_as_int":
        kwargs["classified_at"] = True
    elif case == "pin_shorter_than_create":
        kwargs["pin"] = replace(env["pin"], valid_until=_prep._CREATE_EXPIRES - 1)
    elif case == "issuer_starts_after_classified":
        _, late_issuer = _prep._make_issuer(
            301,
            valid_from=env["classified_at"] + 1,
            valid_until=_prep._WORK_DEADLINE,
        )
        kwargs["issuer"] = late_issuer
    elif case == "issuer_ends_before_create_expiry":
        _, short_issuer = _prep._make_issuer(
            302,
            valid_from=_prep._STARTS_AT,
            valid_until=_prep._CREATE_EXPIRES - 1,
        )
        kwargs["issuer"] = short_issuer
    elif case == "issuer_same_kid_as_pin":
        same_kid_pin = replace(env["pin"], kid=env["class_issuer"].kid)
        kwargs["pin"] = same_kid_pin
        kwargs["expected_digest"] = _recompute_digest()
    elif case == "issuer_same_key_as_boot":
        _, shared_issuer = _prep._make_issuer(0, issuer_signer=env["boot_key"])
        kwargs["issuer"] = shared_issuer
    elif case == "route_digest_str_subclass":
        kwargs["route_digest"] = _SubStr(env["route_digest"])
    elif case == "expected_digest_str_subclass":
        kwargs["expected_digest"] = _SubStr(env["manifest_digest"])
    elif case == "wrong_scope_type":
        kwargs["scope"] = object()
    elif case == "wrong_issuer_type":
        kwargs["issuer"] = object()
    elif case == "wrong_pin_type":
        kwargs["pin"] = object()
    elif case == "wrong_plan_type":
        kwargs["plan"] = object()
    else:
        raise AssertionError(case)

    _assert_origin_refused(lambda: OriginalApproval(**kwargs))


def test_classified_at_run_window_and_query_boundaries_valid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # classified_at == run_starts_at and create.expires_at == classified_at + 30 are both valid.
    env = _make_origin_env(monkeypatch, classified_at=_prep._STARTS_AT)
    create_30 = replace(env["create"], expires_at=_prep._STARTS_AT + 30)
    digest_30 = manifest_digest(
        job=env["job"],
        shape=env["shape"],
        create=create_30,
        pin=env["pin"],
        plan=env["plan"],
        sequence=env["scope"].sequence,
        route_digest=env["route_digest"],
    )
    approval = OriginalApproval(
        scope=env["scope"],
        create=create_30,
        pin=env["pin"],
        plan=env["plan"],
        route_digest=env["route_digest"],
        issuer=env["class_issuer"],
        classified_at=_prep._STARTS_AT,
        expected_digest=digest_30,
    )
    assert approval.entity_id == f"{_prep._OWNER}:{create_30.nonce}"


def test_resolver_dependencies_inputs_and_on_use_rechecks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _make_origin_env(monkeypatch)
    store: _prep._FakeStore = env["store"]
    approval: OriginalApproval = env["approval"]
    resolver: OriginalResolver = env["origin_resolver"]

    # Dependency checks at construction.
    _assert_origin_refused(lambda: OriginalResolver(store=object(), approval=approval))  # type: ignore[arg-type]
    _assert_origin_refused(lambda: OriginalResolver(store=store, approval=object()))  # type: ignore[arg-type]

    class _SubApproval(OriginalApproval):
        pass

    class _SubResolver(OriginalResolver):
        pass

    _assert_origin_refused(
        lambda: _SubApproval(
            scope=env["scope"],
            create=env["create"],
            pin=env["pin"],
            plan=env["plan"],
            route_digest=env["route_digest"],
            issuer=env["class_issuer"],
            classified_at=env["classified_at"],
            expected_digest=env["manifest_digest"],
        )
    )
    _assert_origin_refused(lambda: _SubResolver(store=store, approval=approval))

    # Input validation fails before any store read.
    reads_before = len(store.reads)
    other_job = replace(env["job"], batch_id=_prep._OTHER_BATCH_ID)
    other_shape = replace(env["shape"], job="s2")
    other_digest = restricted_digest(other_job, env["shape"], env["create"])
    assert other_digest != env["record_digest"]

    bad_calls: list[tuple[Any, Any, Any, Any]] = [
        (None, env["job"], env["shape"], env["record_digest"]),
        (_direct_tx(store), object(), env["shape"], env["record_digest"]),
        (_direct_tx(store), env["job"], object(), env["record_digest"]),
        (_direct_tx(store), env["job"], env["shape"], "0" * 64),
        (_direct_tx(store), env["job"], env["shape"], env["record_digest"].upper()),
        (_direct_tx(store), env["job"], env["shape"], _SubStr(env["record_digest"])),
        (_direct_tx(store), env["job"], env["shape"], other_digest),
        (_direct_tx(store), other_job, env["shape"], other_digest),
        (_direct_tx(store), env["job"], other_shape, env["record_digest"]),
    ]
    for tx_arg, job_arg, shape_arg, digest_arg in bad_calls:
        _assert_origin_refused(partial(resolver, tx_arg, job_arg, shape_arg, digest_arg))
    assert len(store.reads) == reads_before

    # Post-construction tampering is caught on every use.
    tampered = copy.copy(approval)
    object.__setattr__(tampered, "classified_at", _prep._CREATE_EXPIRES)
    _assert_origin_refused(lambda: tampered.entity_id)
    _assert_origin_refused(lambda: origin_value(tampered, env["class_proof"]))

    tampered_resolver = copy.copy(resolver)
    object.__setattr__(tampered_resolver, "approval", tampered)
    _assert_origin_refused(
        lambda: tampered_resolver(
            _direct_tx(store), env["job"], env["shape"], env["record_digest"]
        )
    )
    assert len(store.reads) == reads_before


@pytest.mark.parametrize("withdrawal", ["none", "row_deleted", "row_tampered"])
def test_repeat_reads_retry_withdrawal_and_no_caching(
    withdrawal: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _make_origin_env(monkeypatch)
    store: _prep._FakeStore = env["store"]
    approval: OriginalApproval = env["approval"]
    resolver: OriginalResolver = env["origin_resolver"]

    # Direct repeated reads hit storage every time (no caching).
    reads_before = len(store.reads)
    assert resolver(_direct_tx(store, 10), env["job"], env["shape"], env["record_digest"]) == env["plan"]
    assert resolver(_direct_tx(store, 11), env["job"], env["shape"], env["record_digest"]) == env["plan"]
    assert store.reads[reads_before:] == [
        (10, ORIGIN_KIND, approval.entity_id),
        (11, ORIGIN_KIND, approval.entity_id),
    ]

    # Integration with signed_prepare across transaction retry.
    store.abort_remaining = 1

    def on_abort(_tx_id: int) -> None:
        if withdrawal == "row_deleted":
            store.entities.pop((ORIGIN_KIND, approval.entity_id), None)
        elif withdrawal == "row_tampered":
            tampered_row = {**env["origin_row"], "classified_at": env["classified_at"] + 1}
            store.put(ORIGIN_KIND, approval.entity_id, tampered_row)

    store.on_retry_abort = on_abort

    prep_body, prep_headers = env["make_request"](
        operation="prepare",
        expires_at=_prep._CREATE_EXPIRES,
        nonce=_prep._PREPARE_NONCE,
    )
    reads_before_prepare = len(store.reads)
    writes_before = len(store.writes)

    def run_prepare() -> tuple[bytes, str]:
        return signed_prepare(
            runs=env["runs"],
            resolver=env["resolver"],
            pt=object(),
            authenticate_service=env["authenticate_service"],
            method="POST",
            path=PATH,
            body=prep_body,
            boot_headers=prep_headers,
            issuer=env["issuer"],
            sign=env["issuer_key"].sign,
            clock=env["sign_clock"],
            verify_original=resolver,
        )

    if withdrawal == "none":
        reply, proof = run_prepare()
        _prep._verify_reply_and_proof(
            reply,
            proof,
            body=prep_body,
            issuer=env["issuer"],
            expected_digest=env["record_digest"],
            expected_boot_kid=env["boot_kid"],
        )
        origin_reads = [
            entry for entry in store.reads[reads_before_prepare:] if entry[1] == ORIGIN_KIND
        ]
        assert len({tx_id for tx_id, _, _ in origin_reads}) == 2
        assert len(store.writes) > writes_before

        # Cold confirmation succeeds while row is intact, then fails immediately if withdrawn.
        env["state"]["tx_now"] = _prep._CONFIRM_NOW
        env["state"]["sign_now"] = _prep._CONFIRM_NOW
        confirm_body, confirm_headers = env["make_request"](
            operation="confirm",
            expires_at=_prep._PERMIT_END,
            nonce=_prep._CONFIRM_NONCE,
        )
        fresh_runs = BatchRuns(store, _prep._WORKSPACE, _prep._OWNER, env["tx_clock"])
        fresh_manifest = ManifestResolver(
            store=store,
            scope=env["scope"],
            expected_digest=env["manifest_digest"],
            clock=env["tx_clock"],
            check_live=env["check_live"],
        )
        fresh_origin = OriginalResolver(store=store, approval=approval)
        writes_after_prepare = len(store.writes)

        c_reply, c_proof = signed_prepare(
            runs=fresh_runs,
            resolver=fresh_manifest,
            pt=object(),
            authenticate_service=env["authenticate_service"],
            method="POST",
            path=PATH,
            body=confirm_body,
            boot_headers=confirm_headers,
            issuer=env["issuer"],
            sign=env["issuer_key"].sign,
            clock=env["sign_clock"],
            verify_original=fresh_origin,
        )
        _prep._verify_reply_and_proof(
            c_reply,
            c_proof,
            body=confirm_body,
            issuer=env["issuer"],
            expected_digest=env["record_digest"],
            expected_boot_kid=env["boot_kid"],
        )
        assert len(store.writes) == writes_after_prepare

        store.entities.pop((ORIGIN_KIND, approval.entity_id), None)
        _prep._assert_refused(
            lambda: signed_prepare(
                runs=fresh_runs,
                resolver=fresh_manifest,
                pt=object(),
                authenticate_service=env["authenticate_service"],
                method="POST",
                path=PATH,
                body=confirm_body,
                boot_headers=confirm_headers,
                issuer=env["issuer"],
                sign=env["issuer_key"].sign,
                clock=env["sign_clock"],
                verify_original=fresh_origin,
            )
        )
        assert len(store.writes) == writes_after_prepare
        return

    _prep._assert_refused(run_prepare)
    assert store.abort_remaining == 0
    origin_reads = [
        entry for entry in store.reads[reads_before_prepare:] if entry[1] == ORIGIN_KIND
    ]
    assert len({tx_id for tx_id, _, _ in origin_reads}) == 2
    assert len(store.writes) == writes_before
    assert not store.ready


@pytest.mark.parametrize("change", ["none", "evidence", "price", "live", "manifest", "auth"])
def test_controller_uses_one_approval_for_both_reads(
    monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    env = _make_origin_env(monkeypatch, class_issuer_valid_until=_prep._CREATE_EXPIRES)
    store = env["store"]
    approval = env["approval"]
    state = env["state"]
    identity_calls = []

    def identity(**kwargs: Any) -> tuple[bytes, str]:
        identity_calls.append(kwargs)
        raise AssertionError("wrong exchange")

    def submit(*, confirmation: bool) -> tuple[bytes, str]:
        # No pre-built live resolver or separate original-request callback.
        admission = ProvisionedAdmission(
            runs=env["runs"], approval=approval, check_live=env["check_live"], pt=object(),
            issuer=env["issuer"], sign=env["issuer_key"].sign, clock=env["sign_clock"],
        )
        controller = ClassificationController(identity=identity, admission=admission)
        body, headers = env["make_request"](
            operation="confirm" if confirmation else "prepare",
            nonce=_prep._CONFIRM_NONCE if confirmation else _prep._PREPARE_NONCE,
            expires_at=_prep._PERMIT_END if confirmation else _prep._CREATE_EXPIRES,
        )
        response, signature = controller(
            authenticate_service=env["authenticate_service"], method="POST",
            path=PATH, body=body, boot_headers=headers,
        )

        _prep._verify_reply_and_proof(
            response, signature, body=body, issuer=env["issuer"],
            expected_digest=env["record_digest"], expected_boot_kid=env["boot_kid"],
        )
        return response, signature

    start = len(store.reads)
    reply, proof = submit(confirmation=False)
    assert reply and proof
    assert len(store.ready) == 1
    write_count = len(store.writes)
    state["tx_now"] = state["sign_now"] = _prep._CONFIRM_NOW
    if change == "evidence":
        del store.entities[(ORIGIN_KIND, approval.entity_id)]
    elif change == "price":
        state["route_digest"] = route_digest(
            _prep._PROVIDER, _HIDDEN_MODEL, _prep._REVISION, approval.scope.unit_maximum + 1
        )
    elif change == "live":
        state["approved"] = False
    elif change == "manifest":
        del store.entities[(MANIFEST_KIND, _prep._OWNER + ":" + _prep._BATCH_ID)]
    elif change == "auth":
        state["service_ok"] = False

    if change == "none":
        second, new_proof = submit(confirmation=True)
        assert second and second == reply and new_proof and new_proof != proof
        pairs = [(n, kind) for n, kind, _ in store.reads[start:] if kind in (MANIFEST_KIND, ORIGIN_KIND)]
        assert len(pairs) == 4
        a, b = pairs[0][0], pairs[2][0]
        assert a != b
        assert pairs == [(n, kind) for n in (a, b) for kind in (MANIFEST_KIND, ORIGIN_KIND)]
    else:
        with pytest.raises(RunRefused):
            submit(confirmation=True)
    assert not identity_calls
    assert len(store.writes) == write_count and len(store.ready) == 1
