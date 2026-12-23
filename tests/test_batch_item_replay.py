"""A batch item that is authorized again from another gateway region.

The enclave authorizes each item of a batch job under the key
``tr-batch:<job>:<index>``. When the gateway that runs the job stops, another
one goes on with it, maybe in another region, and asks again for the items
that have no stored answer. It has to get the hold that the item has. Nothing
else may be let in on that hold, and no other request may be treated otherwise
than before.
"""

from __future__ import annotations

import copy
import datetime as dt
import itertools
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from tests.test_fastpath_lease_id import (  # noqa: F401 - seeded is a fixture
    ADMIT_WITH_LEASE,
    FIXED_NOW,
    _freeze_gateway_clock,
    _install_door,
    _pilot,
    _seed_lease,
    seeded,
)
from tests.test_fastpath_lease_id import _body as _leased_body
from tests.test_fastpath_lease_id import _request as _leased_request
from tests.test_gateway_authorize_spanner_operations import _request, _seed_typed_gateway_store
from trusted_router import spend_windows, storage_gcp
from trusted_router.config import Settings
from trusted_router.enclave_regions import ENCLAVE_REGIONS
from trusted_router.main import create_app
from trusted_router.regions import choose_region
from trusted_router.routes.internal import gateway
from trusted_router.schemas import GatewayAuthorizeRequest
from trusted_router.storage import STORE
from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE, KEY_LIMIT_TABLE

ITEM_KEY = "tr-batch:batch_00112233445566778899aabbccddeeff:17"
NONCE = "00112233445566778899aabbccddeeff"
NOT_AN_ITEMS_KEY = [
    "retry",
    "tr-batch:batch_00112233445566778899aabbccddeeff",
    "tr-batch:batch_00112233445566778899aabbccddeeff:",
    "tr-batch:batch_00112233445566778899aabbccddeeff:01",
    "tr-batch:batch_00112233445566778899aabbccddeeff:-1",
    "tr-batch:batch_00112233445566778899aabbccddeeff:1234567890",
    "tr-batch:batch_00112233445566778899aabbccddeeff:1\n",
    "tr-batch:batch_00112233445566778899aabbccddeeff:\u0661",
    "tr-batch:batch_00112233445566778899AABBCCDDEEFF:1",
    "tr-batch:batch_00112233445566778899aabbccddee:1",
    "tr-batch:batch_pool_00112233445566778899aabbccddeeff:1",
    " tr-batch:batch_00112233445566778899aabbccddeeff:1",
    "x-tr-batch:batch_00112233445566778899aabbccddeeff:1",
    "tr-native-batcher:batch_00112233445566778899aabbccddeeff:1",
]


def _item(key_hash: str, **overrides: Any) -> GatewayAuthorizeRequest:
    fields: dict[str, Any] = {
        "api_key_hash": key_hash,
        "idempotency_key": ITEM_KEY,
        "invocation_nonce": NONCE,
        "model": "anthropic/claude-haiku-4.5",
        "estimated_input_tokens": 100,
        "max_output_tokens": 100,
        "stream": False,
        "route_type": "chat.completions",
        "region": "us-central1",
    }
    fields.update(overrides)
    return GatewayAuthorizeRequest(**fields)


@pytest.fixture
def indexed_reads(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """The reads of an authorization by its key outside the transaction."""
    reads: list[tuple[Any, ...]] = []
    real = storage_gcp.SpannerStore.get_typed_authorization_by_idempotency

    def read(self: Any, *args: Any) -> Any:
        reads.append(args)
        return real(self, *args)

    monkeypatch.setattr(storage_gcp.SpannerStore, "get_typed_authorization_by_idempotency", read)
    return reads


OTHER_REQUESTS: list[dict[str, Any]] = [
    {"model": "openai/gpt-4o-mini"},
    {"models": ["anthropic/claude-haiku-4.5"]},
    {"estimated_input_tokens": 101},
    {"max_output_tokens": 101},
    {"max_tokens": 100},
    {"route_type": "messages"},
    {"provider": {"only": ["anthropic"]}},
    {"requested_parameters": ["temperature"]},
    {"stream": True},
    {"input_modalities": ["text"]},
    {"tags": {"team": "another"}},
    {"invocation_nonce": "f" * 32},
]


@pytest.mark.parametrize("changed", OTHER_REQUESTS, ids=lambda changed: next(iter(changed)))
def test_only_the_region_may_differ(changed: dict[str, Any]) -> None:
    body = _item("key").model_dump(exclude_none=True)
    authorization = SimpleNamespace(
        workspace_id="workspace", key_hash="key", idempotency_key=ITEM_KEY, region="us-central1",
        idempotency_fingerprint=gateway._gateway_authorize_fingerprint(
            workspace_id="workspace", key_hash="key", body=body, idempotency_key=ITEM_KEY,
        ),
    )
    again = {**body, "region": "europe-west4"}
    matches = gateway._batch_item_replay_matches
    assert matches(authorization, "workspace", "key", again, ITEM_KEY)
    assert not matches(authorization, "workspace", "key", {**again, **changed}, ITEM_KEY)
    # The region that is stored has to be the one the item was authorized in.
    moved = SimpleNamespace(**{**vars(authorization), "region": "us-east4"})
    assert not matches(moved, "workspace", "key", again, ITEM_KEY)


def test_only_the_items_own_hold_matches() -> None:
    body = _item("key").model_dump(exclude_none=True)

    def authorization(key: str) -> SimpleNamespace:
        return SimpleNamespace(
            workspace_id="workspace", key_hash="key", idempotency_key=key, region="us-central1",
            idempotency_fingerprint=gateway._gateway_authorize_fingerprint(
                workspace_id="workspace", key_hash="key", body=body, idempotency_key=key,
            ),
        )

    again = {**body, "region": "europe-west4"}
    matches = gateway._batch_item_replay_matches
    own = authorization(ITEM_KEY)
    assert matches(own, "workspace", "key", again, ITEM_KEY)
    assert not matches(None, "workspace", "key", again, ITEM_KEY)
    assert not matches(own, "another", "key", again, ITEM_KEY)
    assert not matches(own, "workspace", "another", again, ITEM_KEY)
    assert not matches(own, "workspace", "key", again, ITEM_KEY[:-1])
    assert not matches(own, "workspace", "key", again, None)
    for key in NOT_AN_ITEMS_KEY:
        assert not matches(authorization(key), "workspace", "key", again, key), key


def test_the_region_a_gateway_names_is_the_one_that_is_stored() -> None:
    """The rule compares with the stored region, so it has to be the sent one."""
    for region in ENCLAVE_REGIONS:
        assert choose_region(Settings(environment="test"), region) == region


@pytest.mark.parametrize(("first_region", "next_region"), list(itertools.permutations(ENCLAVE_REGIONS, 2)))
def test_an_item_goes_on_in_another_region_with_its_hold(
    indexed_reads: list[tuple[Any, ...]], first_region: str, next_region: str,
) -> None:
    _store, database, key = _seed_typed_gateway_store()
    settings = Settings(environment="test")
    first = gateway._authorize_gateway_sync(_request(), _item(key.hash, region=first_region), settings)["data"]
    assert first["idempotent_replay"] is False
    before = copy.deepcopy(database.typed)
    for region, reads in ((next_region, 1), (first_region, 1), (next_region, 2)):
        again = gateway._authorize_gateway_sync(_request(), _item(key.hash, region=region), settings)["data"]
        assert again["authorization_id"] == first["authorization_id"]
        assert again["credit_reservation_id"] == first["credit_reservation_id"]
        assert again["idempotent_replay"] is True
        assert again["invocation_nonce"] == NONCE
        assert again["region"] == first_region
        # One read, and only when the transaction refused the key.
        assert len(indexed_reads) == reads
        assert database.typed == before


@pytest.mark.parametrize("changed", OTHER_REQUESTS[:-1], ids=lambda changed: next(iter(changed)))
def test_another_request_under_the_items_key_stays_refused(changed: dict[str, Any]) -> None:
    _store, database, key = _seed_typed_gateway_store()
    settings = Settings(environment="test")
    gateway._authorize_gateway_sync(_request(), _item(key.hash), settings)
    before = copy.deepcopy(database.typed)
    for region in ("us-central1", "europe-west4"):
        with pytest.raises(HTTPException) as refused:
            gateway._authorize_gateway_sync(_request(), _item(key.hash, region=region, **changed), settings)
        assert refused.value.status_code == 409
        assert database.typed == before


@pytest.mark.parametrize("own_key", [key for key in NOT_AN_ITEMS_KEY if key == key.strip()])
def test_a_key_that_is_no_items_is_refused_as_before(
    indexed_reads: list[tuple[Any, ...]], own_key: str,
) -> None:
    _store, database, key = _seed_typed_gateway_store()
    settings = Settings(environment="test")
    gateway._authorize_gateway_sync(_request(), _item(key.hash, idempotency_key=own_key), settings)
    before = copy.deepcopy(database.typed)
    with pytest.raises(HTTPException) as refused:
        gateway._authorize_gateway_sync(
            _request(), _item(key.hash, idempotency_key=own_key, region="europe-west4"), settings,
        )
    assert refused.value.status_code == 409
    assert indexed_reads == []
    assert database.typed == before


@pytest.mark.parametrize(
    ("spent", "status", "error_type"),
    [
        ("credit", 402, "insufficient_credits"),
        ("lifetime", 402, "key_limit_exceeded"),
        ("daily", 429, "key_window_limit_exceeded"),
    ],
)
def test_an_item_keeps_its_hold_when_nothing_is_left_to_spend(spent: str, status: int, error_type: str) -> None:
    """The item was let in and its hold stands, so it goes on, in its region
    as in another one. An item that is new is refused, and so is another
    request under the item's key."""
    store, database, _key = _seed_typed_gateway_store()
    _raw, key = store.api_keys.create(
        workspace_id="ws-rpc", name="limited", creator_user_id="user-rpc", budget_alert_only=False,
        limit_microdollars=1_000_000, limit_daily_microdollars=1_000_000,
    )
    settings = Settings(environment="test")

    def authorize(**fields: Any) -> dict[str, Any]:
        return gateway._authorize_gateway_sync(_request(), _item(key.hash, **fields), settings)["data"]

    first = authorize()
    limits = database.typed[KEY_LIMIT_TABLE][(key.hash, 0)]
    if spent == "credit":
        balance = database.typed[CREDIT_BALANCE_TABLE][("ws-rpc", 0)]
        balance["total_usage"] = balance["total_credits"]
    elif spent == "lifetime":
        limits["usage"] = 1_000_000
    else:
        limits["day_usage"] = 1_000_000
        limits["day_start"] = spend_windows.window_floors(dt.datetime.now(dt.UTC))["daily"]
    # The second round is answered from what the process remembers of the first.
    for _round in range(2):
        for region in ("us-central1", "europe-west4"):
            before = copy.deepcopy(database.typed)
            with pytest.raises(HTTPException) as refused:
                authorize(region=region, idempotency_key=ITEM_KEY[:-1])
            assert refused.value.status_code == status
            assert refused.value.detail["error"]["type"] == error_type
            again = authorize(region=region)
            assert again["authorization_id"] == first["authorization_id"]
            assert again["idempotent_replay"] is True
            with pytest.raises(HTTPException) as other:
                authorize(region=region, max_output_tokens=99)
            assert other.value.status_code in {409, status}
            assert database.typed == before


def _client_and_key() -> tuple[TestClient, dict[str, Any]]:
    client = TestClient(create_app(Settings(environment="test"), init_observability=False))
    created = client.post(
        "/v1/keys", headers={"x-trustedrouter-user": "batch-item@example.com"}, json={"name": "batch item"},
    )
    assert created.status_code == 201, created.text
    return client, created.json()["data"]


@pytest.mark.parametrize("outcome", ["settle", "refund"])
def test_an_item_that_was_closed_is_not_charged_again(outcome: str) -> None:
    """The next attempt learns how the item's hold was closed, whatever it used."""
    client, key = _client_and_key()

    def post(path: str, body: dict[str, Any]) -> dict[str, Any]:
        answer = client.post(f"/v1/internal/gateway/{path}", json=body)
        assert answer.status_code == 200, answer.text
        return answer.json()["data"]

    def terminal(authorization: dict[str, Any], name: str, tokens: int) -> dict[str, Any]:
        body: dict[str, Any] = {"authorization_id": authorization["authorization_id"], "elapsed_seconds": 1.0}
        if name == "settle":
            body |= {"actual_input_tokens": tokens, "actual_output_tokens": tokens, "request_id": f"gw-{tokens}"}
        else:
            body |= {"error_status": 502, "error_type": "provider_error"}
        return post(name, body)

    item = _item(key["hash"]).model_dump(exclude_none=True)
    first = post("authorize", item)
    closed = terminal(first, outcome, 40)
    charged = closed["cost_microdollars"] if outcome == "settle" else 0
    assert (charged > 0) == (outcome == "settle")
    stored = STORE.get_gateway_authorization(first["authorization_id"])
    assert stored is not None
    account = copy.deepcopy(STORE.get_credit_account(stored.workspace_id))

    again = post("authorize", {**item, "region": "europe-west4"})
    assert again["authorization_id"] == first["authorization_id"]
    assert again["idempotent_replay"] is True
    answered = terminal(again, "settle", 90)
    assert answered["already_settled"] is True
    assert answered["cost_microdollars"] == charged
    assert answered["settled"] is (outcome == "settle")
    if outcome == "settle":
        assert (answered["input_tokens"], answered["output_tokens"]) == (40, 40)
    assert STORE.get_credit_account(stored.workspace_id) == account


def test_a_leased_attempt_gives_its_own_hold_back(
    seeded: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: F811 - the fixture
) -> None:
    """The next attempt was admitted under a lease before its key was looked
    at. The item keeps the hold it has, and the new one is given back once."""
    store, database, key = seeded
    _seed_lease(database, admit_floor=None)
    _freeze_gateway_clock(monkeypatch, FIXED_NOW)
    settings = _pilot()
    body = _leased_body(key.hash, idempotency_key=ITEM_KEY, invocation_nonce=NONCE, region="us-central1")
    door, _client = _install_door(monkeypatch, {**ADMIT_WITH_LEASE, "Envelope": "the item's hold"})
    first = gateway._authorize_gateway_sync(_leased_request(), body, settings)["data"]
    assert [path for path, _ in door.seen] == ["/v1/authorize"]
    authorizations = copy.deepcopy(database.gateway_authorizations)
    reservations = copy.deepcopy(database.reservations)

    door.answers["/v1/authorize"] = {**ADMIT_WITH_LEASE, "Envelope": "the next attempt's hold"}
    door.seen.clear()
    moved = body.model_copy(update={"region": "europe-west4"})
    again = gateway._authorize_gateway_sync(_leased_request(), moved, settings)["data"]
    assert again["authorization_id"] == first["authorization_id"]
    assert again["idempotent_replay"] is True
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/refund"]
    assert door.seen[1][1]["Envelope"] == "the next attempt's hold"
    assert database.gateway_authorizations == authorizations
    assert database.reservations == reservations

    # A stored binding that is not whole is no answer: the attempt gives its
    # own hold back and is told to ask again.
    database.gateway_authorizations[first["authorization_id"]]["reservation_id"] = None
    door.answers["/v1/authorize"] = {**ADMIT_WITH_LEASE, "Envelope": "one more hold"}
    door.seen.clear()
    with pytest.raises(HTTPException) as refused:
        gateway._authorize_gateway_sync(_leased_request(), moved, settings)
    assert refused.value.status_code == 503
    assert (refused.value.headers or {}).get("Retry-After") == "1"
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/refund"]
    assert door.seen[1][1]["Envelope"] == "one more hold"
    assert store.leased_replay_reservation_mismatches == 1
