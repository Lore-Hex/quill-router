"""Historical classification evidence for an independently approved managed frame."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from typing import Any

import pytest

from tests import test_batch_prepare as fixture
from tests.test_batch_origin import _sign_jws
from trusted_router.detached_jws import canonical
from trusted_router.gateway_boot import boot_auth_digest
from trusted_router.services.batch_classification import PATH, Classification, Pin, Query
from trusted_router.services.batch_frame import restricted_digest
from trusted_router.services.batch_origin import verify_recorded_frame
from trusted_router.services.batch_reply import PURPOSE
from trusted_router.services.batch_runs import Binding, Job, RunRefused
from trusted_router.storage_batch_runs import Shape


def _inputs() -> dict[str, Any]:
    # No store, booking, or ledger approval is required to check historical evidence.
    owner = "1" * 64
    binding = Binding("fixture", owner, "historical", 1, 500)
    shape = Shape("warm", "s1", 128, 20, 0, "")
    job = Job(binding, "batch_" + "c" * 32, "managed", 1, fixture._managed_body_bytes("s1", 1, 128, 20))
    create = Query(owner, "b" * 32, 125, "d" * 32, "create", 1)
    _, _, kid = fixture._make_boot_key(42)
    pin = Pin(create.boot_id, kid, fixture._IMAGE, create.expires_at)
    signer, issuer = fixture._make_issuer(43, valid_from=100, valid_until=create.expires_at)
    result = Classification(create, binding.workspace_id, "restricted", binding)
    claims = {
        "boot_kid": kid,
        "request_sha256": boot_auth_digest("POST", PATH, create.encode()).hex(),
        "response_sha256": hashlib.sha256(result.encode()).hexdigest(),
    }
    proof = _sign_jws(signer, {"alg": "EdDSA", "kid": issuer.kid, "typ": PURPOSE + "+jws"}, canonical(claims))
    return dict(
        job=job, shape=shape, create=create, pin=pin, issuer=issuer, classified_at=100,
        run_starts_at=100, expected_frame=restricted_digest(job, shape, create), proof=proof,
    )


def _refused(inputs: dict[str, Any], **changes: Any) -> None:
    with pytest.raises(RunRefused) as caught:
        verify_recorded_frame(**(inputs | changes))
    assert caught.value.args == ("batch origin unavailable",)
    assert caught.value.__suppress_context__


def test_historical_frame_confirms_only_the_recorded_exchange() -> None:
    args = _inputs()
    assert verify_recorded_frame(**args) is None
    assert verify_recorded_frame(**(args | {"classified_at": 124})) is None
    # The same classification cannot justify a different independently approved frame.
    altered = replace(args["job"], batch_id="batch_" + "f" * 32)
    _refused(args, job=altered)
    _refused(args, shape=replace(args["shape"], phase="slow"))
    _refused(args, expected_frame="a" * 64)
    _refused(args, expected_frame=b"a" * 64)
    _refused(args, expected_frame=None)
    _refused(args, proof="")
    _refused(args, proof=args["proof"] + " ")
    _refused(args, proof=args["proof"].encode())
    _refused(args, proof="a" * 1025)


def test_historical_frame_rechecks_proof_with_matching_frame_but_different_create() -> None:
    args = _inputs()
    other = replace(args["create"], nonce="f" * 32)
    digest = restricted_digest(args["job"], args["shape"], other)
    _refused(args, create=other, expected_frame=digest)
    _refused(args, create=replace(other, operation="resume"))
    pin = args["pin"]
    _refused(args, pin=replace(pin, boot_id="e" * 32))
    _refused(args, pin=replace(pin, kid=fixture._make_boot_key(44)[2]))
    _refused(args, pin=replace(pin, kid=args["issuer"].kid))
    _refused(args, issuer=fixture._make_issuer(44, valid_from=100, valid_until=125)[1])


def test_historical_frame_requires_exact_intervals_and_types() -> None:
    args = _inputs()
    _refused(args, run_starts_at=101)
    _refused(args, run_starts_at=0)
    _refused(args, run_starts_at=True)
    for at in (99, 125, True, 100.0, "100", None):
        _refused(args, classified_at=at)
    _refused(args, issuer=replace(args["issuer"], valid_from=101))
    _refused(args, issuer=replace(args["issuer"], valid_until=124))
    _refused(args, pin=replace(args["pin"], valid_until=124))
