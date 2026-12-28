"""Portable storage semantics of the attested gateway boot registry.

Stage D heartbeats verify every request against the boot record registered
for the enclave's receipt key, so each backend must persist that record
durably and must never let a second registration silently replace an
existing kid's identity (jwk, image digest, attestation kind).
"""

from __future__ import annotations

import hashlib
from dataclasses import replace
from typing import Any

import pytest

from trusted_router.gateway_boot import GATEWAY_BOOT_KIND, GatewayBoot
from trusted_router.receipt_keys import b64url_encode
from trusted_router.store_protocol import Store


def _boot(unique: str) -> GatewayBoot:
    public = hashlib.sha256(unique.encode()).digest()
    return GatewayBoot(
        kid=b64url_encode(hashlib.sha256(public).digest()),
        jwk={"kty": "OKP", "crv": "Ed25519", "x": b64url_encode(public)},
        approved=True,
        verified=True,
        image_digest="sha256:" + "11" * 32,
        attestation_kind="gcp-cs-jwt",
        registered_at="2026-08-27T00:00:00Z",
    )


def test_gateway_boot_is_durable_and_refuses_a_conflicting_kid(
    store: Store,
    unique: str,
) -> None:
    boot = _boot(unique)
    assert store.get_gateway_boot(boot.kid) is None
    assert store.observe_gateway_boot(boot) == boot
    assert store.get_gateway_boot(boot.kid) == boot
    # Re-registering the same identity is idempotent.
    assert store.observe_gateway_boot(boot) == boot
    for change in (
        {"image_digest": "sha256:" + "22" * 32},
        {"attestation_kind": "aws"},
        {"jwk": {"kty": "OKP", "crv": "Ed25519", "x": b64url_encode(b"\x01" * 32)}},
    ):
        with pytest.raises(ValueError, match="kid collision"):
            store.observe_gateway_boot(replace(boot, **change))
    assert store.get_gateway_boot(boot.kid) == boot


def test_gateway_boot_registration_merges_verification_upward_only(
    store: Store,
    unique: str,
) -> None:
    # A boot first seen unverified (a non-GCP attestation) and later verified
    # keeps the stronger verdict; a later unverified sighting never downgrades it.
    unverified = replace(_boot(unique), approved=False, verified=False)
    assert store.observe_gateway_boot(unverified) == unverified
    verified = replace(unverified, approved=True, verified=True)
    assert store.observe_gateway_boot(verified) == verified
    assert store.observe_gateway_boot(unverified) == verified
    stored = store.get_gateway_boot(unverified.kid)
    assert stored is not None and stored.verified is True and stored.approved is True


def test_gateway_boot_declarations_follow_the_latest_registration(
    store: Store,
    unique: str,
) -> None:
    # Unlike verification, a declaration is not merged upward: it is whatever
    # the latest registration sent, so a boot can withdraw it, and it is read
    # back exactly on every backend.
    undeclared = _boot(unique)
    assert undeclared.declares_usage_heartbeat is False
    assert undeclared.declares_stream_open_heartbeat is False
    assert undeclared.declares_idempotency_key_source is False
    assert undeclared.declares_settle_outbox is False
    assert store.observe_gateway_boot(undeclared) == undeclared

    declared = replace(
        undeclared,
        declares_usage_heartbeat=True,
        declares_stream_open_heartbeat=True,
        declares_idempotency_key_source=True,
        declares_settle_outbox=True,
    )
    assert store.observe_gateway_boot(declared) == declared
    assert store.get_gateway_boot(declared.kid) == declared

    partly = replace(undeclared, declares_usage_heartbeat=True)
    assert store.observe_gateway_boot(partly) == partly
    assert store.get_gateway_boot(declared.kid) == partly

    # E4 R2: each of the two new declarations is replaced on its own too.
    outbox_only = replace(undeclared, declares_settle_outbox=True)
    assert store.observe_gateway_boot(outbox_only) == outbox_only
    assert store.get_gateway_boot(declared.kid) == outbox_only
    key_source_only = replace(undeclared, declares_idempotency_key_source=True)
    assert store.observe_gateway_boot(key_source_only) == key_source_only
    assert store.get_gateway_boot(declared.kid) == key_source_only

    assert store.observe_gateway_boot(undeclared) == undeclared
    assert store.get_gateway_boot(declared.kid) == undeclared


@pytest.mark.parametrize(
    "capability",
    [
        "declares_usage_heartbeat",
        "declares_stream_open_heartbeat",
        "declares_idempotency_key_source",
        "declares_settle_outbox",
        "declares_messages_heartbeat",
    ],
)
@pytest.mark.parametrize("stored_declares", [True, False])
def test_gateway_boot_messages_heartbeat_refuses_capability_changes(
    store: Store,
    unique: str,
    capability: str,
    stored_declares: bool,
) -> None:
    # Once either the stored boot or the new registration declares
    # messages_heartbeat, any difference in any capability is a kid collision.
    base = _boot(unique)
    if capability != "declares_messages_heartbeat":
        base = replace(base, declares_messages_heartbeat=True)
    stored_boot = replace(base, **{capability: stored_declares})
    changed_boot = replace(base, **{capability: not stored_declares})

    assert store.observe_gateway_boot(stored_boot) == stored_boot
    with pytest.raises(ValueError, match="spend-lease boot kid collision"):
        store.observe_gateway_boot(changed_boot)
    assert store.get_gateway_boot(stored_boot.kid) == stored_boot


@pytest.mark.parametrize("stored", [(False, False), (True, False), (False, True), (True, True)])
@pytest.mark.parametrize("again", [(False, False), (True, False), (False, True), (True, True)])
def test_gateway_boot_messages_heartbeat_reregistration_merges_upward(
    store: Store,
    unique: str,
    stored: tuple[bool, bool],
    again: tuple[bool, bool],
) -> None:
    # The same declarations again succeed. Approved and verified each only go
    # up, neither from the other, and the time stays the first registration's.
    first = replace(
        _boot(unique),
        approved=stored[0],
        verified=stored[1],
        declares_usage_heartbeat=True,
        declares_settle_outbox=True,
        declares_messages_heartbeat=True,
    )
    assert store.observe_gateway_boot(first) == first
    later = replace(first, approved=again[0], verified=again[1], registered_at="2026-08-27T00:05:00Z")
    merged = replace(first, approved=stored[0] or again[0], verified=stored[1] or again[1])
    assert store.observe_gateway_boot(later) == merged
    assert store.get_gateway_boot(first.kid) == merged


@pytest.mark.parametrize("case", ["the-same", "another-declaration", "undeclared", "another-key"])
def test_of_two_first_registrations_the_second_is_checked_against_the_first(
    store: Store,
    request: pytest.FixtureRequest,
    unique: str,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    """A registration finds no boot, and another of the same key id commits
    before it writes. Postgres locks no absent row, so it inserts once and
    then reads the row that won, locked; Spanner's commit fails, and its retry
    reads that row. Either way it is a second registration and does not
    replace the first."""
    backend = request.node.callspec.params["store"]
    if backend == "memory":
        pytest.skip("InMemoryStore reads and writes a boot under one lock, so none runs between them")
    if backend in {"spanner-emulator", "spanner-pg"}:
        pytest.skip("the emulator runs one read-write transaction at a time, so no other can commit inside this one")
    won = replace(
        _boot(unique), approved=False, declares_usage_heartbeat=True, declares_messages_heartbeat=True,
    )
    second = replace(won, approved=True, verified=False, registered_at="2026-08-27T00:05:00Z")
    if case == "another-declaration":
        second = replace(second, declares_usage_heartbeat=False)
    elif case == "undeclared":
        second = replace(second, declares_messages_heartbeat=False)
    elif case == "another-key":
        second = replace(second, jwk={"kty": "OKP", "crv": "Ed25519", "x": b64url_encode(b"\x01" * 32)})
    read = store._read_entity_tx  # type: ignore[attr-defined]
    seen: list[GatewayBoot | None] = []

    def read_then_race(conn: Any, kind: str, entity_id: str, cls: Any, **options: Any) -> Any:
        found = read(conn, kind, entity_id, cls, **options)
        if (kind, entity_id) == (GATEWAY_BOOT_KIND, won.kid):
            seen.append(found)
            if len(seen) == 1:
                assert store.observe_gateway_boot(won) == won
        return found

    monkeypatch.setattr(store, "_read_entity_tx", read_then_race)
    if case == "the-same":
        assert store.observe_gateway_boot(second) == replace(won, approved=True)
    else:
        with pytest.raises(ValueError, match="spend-lease boot kid collision"):
            store.observe_gateway_boot(second)
    # The second's first read, the first's own, and the second's of what won.
    assert seen == [None, None, won]
    monkeypatch.undo()
    assert store.get_gateway_boot(won.kid) == (replace(won, approved=True) if case == "the-same" else won)
