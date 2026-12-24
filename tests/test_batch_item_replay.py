"""A batch item that is authorized again from another gateway region.

The enclave authorizes each item of a batch job under the key
``tr-batch:<job>:<index>``. When the gateway that runs the job stops, another
one goes on with it, maybe in another region, and asks again for the items
that have no stored answer. It has to get the hold that the item has, and from
another region only those of its routes that the regional rules allow there. Of
what the stored fingerprint covers, nothing but the region may differ. A repeat
from the same region, and a request under any other key, is treated as before.
"""

from __future__ import annotations

import copy
import itertools
import json
import uuid
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from tests.fakes.spanner import _FakeSnapshot
from tests.fixture_routes import drop_routes, serve_on_fixture_route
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
from trusted_router import provider_contracts, spend_windows, storage_gcp
from trusted_router.config import Settings
from trusted_router.enclave_regions import ENCLAVE_REGIONS
from trusted_router.main import create_app
from trusted_router.provider_contracts import SAKANA_FUGU_MODEL_ID
from trusted_router.regions import choose_region
from trusted_router.routes.internal import gateway
from trusted_router.schemas import GatewayAuthorizeRequest
from trusted_router.storage import STORE
from trusted_router.storage_errors import StoreUnavailable
from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE, KEY_LIMIT_TABLE

MODEL = "anthropic/claude-haiku-4.5"
ANOTHER_MODEL = "fixture-lab/another-chat-model"
JOB = "tr-batch:batch_00112233445566778899aabbccddeeff"
ITEM_KEY = f"{JOB}:17"
NONCE = "00112233445566778899aabbccddeeff"
NOT_AN_ITEMS_KEY = [
    "retry",
    JOB,
    f"{JOB}:",
    f"{JOB}:01",
    f"{JOB}:-1",
    f"{JOB}:1234567890",
    f"{JOB}:\u0661",
    f"{JOB}:1\u0661",
    f"{JOB}:1 2",
    "tr-batch:batch_00112233445566778899AABBCCDDEEFF:1",
    "tr-batch:batch_00112233445566778899aabbccddee:1",
    "tr-batch:batch_pool_00112233445566778899aabbccddeeff:1",
    f"x-{JOB}:1",
    "tr-native-batcher:batch_00112233445566778899aabbccddeeff:1",
]


def _item(key_hash: str, **overrides: Any) -> GatewayAuthorizeRequest:
    """One attempt of the item. Each has a request id of its own."""
    fields: dict[str, Any] = {
        "api_key_hash": key_hash,
        "idempotency_key": ITEM_KEY,
        "invocation_nonce": NONCE,
        "gateway_request_id": f"rlog_{uuid.uuid4().hex}",
        "model": MODEL,
        "estimated_input_tokens": 100,
        "max_output_tokens": 100,
        "stream": False,
        "route_type": "chat.completions",
        "region": "us-central1",
    }
    fields.update(overrides)
    return GatewayAuthorizeRequest(**fields)


def _stored(database: Any) -> dict[str, Any]:
    """Every balance, hold and authorization, one of the older kind too, with
    the version of its row: a write that leaves a row as it was still shows."""
    return {
        "entities": {
            name: (row.body, row.version) for name, row in database.rows.items()
            if name[0] == "gateway_authorization"
        },
    } | {
        name: copy.deepcopy(getattr(database, name))
        for name in (
            "typed", "typed_versions", "reservations", "reservation_versions", "reservation_idemp",
            "gateway_authorizations", "gateway_authorization_versions",
        )
    }


@pytest.fixture
def lookups(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The tables read for a hold outside the authorize transaction, in order.
    An authorization of the older kind is an entity."""
    tables: list[str] = []
    real = _FakeSnapshot.execute_sql

    def execute_sql(self: Any, sql: str, **kwargs: Any) -> Any:
        tables.extend(
            table for table in ("tr_reservation", "tr_gateway_authorization") if f"FROM {table} " in sql
        )
        if "FROM tr_entities " in sql and (kwargs.get("params") or {}).get("kind") == "gateway_authorization":
            tables.append("tr_entities")
        return real(self, sql, **kwargs)

    monkeypatch.setattr(_FakeSnapshot, "execute_sql", execute_sql)
    return tables


@pytest.fixture
def another_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """A second model that can be served, whatever today's catalog holds."""
    serve_on_fixture_route(monkeypatch, ANOTHER_MODEL, "anthropic", author="fixture-lab")


OTHER_REQUESTS: list[dict[str, Any]] = [
    {"model": ANOTHER_MODEL},
    {"models": [MODEL]},
    {"estimated_input_tokens": 101},
    {"max_output_tokens": 101},
    {"max_tokens": 100},
    {"route_type": "messages"},
    {"provider": {"only": ["anthropic"]}},
    {"requested_parameters": ["temperature"]},
    {"stream": True},
    {"input_modalities": ["text"]},
    {"tags": {"team": "another"}},
]


@pytest.mark.parametrize("changed", OTHER_REQUESTS, ids=lambda changed: next(iter(changed)))
def test_of_the_compared_fields_only_the_region_may_differ(changed: dict[str, Any]) -> None:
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


def test_a_video_is_no_batch_item() -> None:
    """A video has a rule of its own, whatever its key looks like."""
    body = _item("key", route_type="videos").model_dump(exclude_none=True)
    authorization = SimpleNamespace(
        workspace_id="workspace", key_hash="key", idempotency_key=ITEM_KEY, region="us-central1",
        idempotency_fingerprint=gateway._gateway_authorize_fingerprint(
            workspace_id="workspace", key_hash="key", body=body, idempotency_key=ITEM_KEY,
        ),
    )
    again = {**body, "region": "europe-west4"}
    assert not gateway._batch_item_replay_matches(authorization, "workspace", "key", again, ITEM_KEY)
    # Nor does a refused one pay the item's lookup.
    assert gateway._is_batch_item({**body, "route_type": "chat.completions"}, ITEM_KEY)
    assert not gateway._is_batch_item(body, ITEM_KEY)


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
    assert not matches(own, "workspace", "key", again, None)
    # The request and the fingerprint fit; whose authorization it is does not.
    for whose in ({"workspace_id": "another"}, {"key_hash": "another"}, {"idempotency_key": f"{JOB}:18"}):
        assert not matches(SimpleNamespace(**{**vars(own), **whose}), "workspace", "key", again, ITEM_KEY), whose
    for key in NOT_AN_ITEMS_KEY:
        assert not matches(authorization(key), "workspace", "key", again, key), key


def test_the_region_a_gateway_names_is_the_one_that_is_stored() -> None:
    """The rule compares with the stored region, so it has to be the sent one."""
    for region in ENCLAVE_REGIONS:
        assert choose_region(Settings(environment="test"), region) == region


@pytest.mark.parametrize(("first_region", "next_region"), list(itertools.permutations(ENCLAVE_REGIONS, 2)))
def test_an_item_goes_on_in_another_region_with_its_hold(
    lookups: list[str], first_region: str, next_region: str,
) -> None:
    _store, database, key = _seed_typed_gateway_store()
    settings = Settings(environment="test")
    first = gateway._authorize_gateway_sync(_request(), _item(key.hash, region=first_region), settings)["data"]
    assert first["idempotent_replay"] is False
    before = _stored(database)
    assert len(before["gateway_authorizations"]) == len(before["reservations"]) == 1
    # Every replay reads the authorization. One read more finds it by the key,
    # and only when the transaction refused the key.
    for region, reads in (
        (next_region, ["tr_reservation", "tr_gateway_authorization"]),
        (first_region, ["tr_gateway_authorization"]),
        (next_region, ["tr_reservation", "tr_gateway_authorization"]),
    ):
        lookups.clear()
        # An attempt whose own nonce is another one learns the first one, and
        # its gateway decides by that whether the hold is its own.
        for nonce in (NONCE, "f" * 32):
            again = gateway._authorize_gateway_sync(
                _request(), _item(key.hash, region=region, invocation_nonce=nonce), settings,
            )["data"]
            assert again["authorization_id"] == first["authorization_id"]
            assert again["credit_reservation_id"] == first["credit_reservation_id"]
            assert again["idempotent_replay"] is True
            assert again["invocation_nonce"] == NONCE
            assert again["region"] == first_region
        assert lookups == reads * 2
        assert _stored(database) == before


@pytest.mark.parametrize(
    ("first_key", "next_key"),
    [
        (f"{JOB}:0", f"{JOB}:0"),
        (f"{JOB}:999999999", f"{JOB}:999999999"),
        # A key is taken without the white space around it, so these are the
        # same key, for the hold as for every other rule.
        (ITEM_KEY, f" {ITEM_KEY}\n"),
        (f"\t{ITEM_KEY}", ITEM_KEY),
    ],
)
def test_the_first_and_the_last_index_and_white_space_around_a_key(first_key: str, next_key: str) -> None:
    _store, database, key = _seed_typed_gateway_store()
    settings = Settings(environment="test")
    first = gateway._authorize_gateway_sync(_request(), _item(key.hash, idempotency_key=first_key), settings)["data"]
    before = _stored(database)
    again = gateway._authorize_gateway_sync(
        _request(), _item(key.hash, idempotency_key=next_key, region="europe-west4"), settings,
    )["data"]
    assert again["authorization_id"] == first["authorization_id"]
    assert again["idempotent_replay"] is True
    assert _stored(database) == before


@pytest.mark.parametrize("changed", OTHER_REQUESTS, ids=lambda changed: next(iter(changed)))
def test_another_request_under_the_items_key_stays_refused(
    another_model: None, lookups: list[str], changed: dict[str, Any],
) -> None:
    _store, database, key = _seed_typed_gateway_store()
    settings = Settings(environment="test")
    gateway._authorize_gateway_sync(_request(), _item(key.hash), settings)
    before = _stored(database)
    for region in ("us-central1", "europe-west4"):
        lookups.clear()
        with pytest.raises(HTTPException) as refused:
            gateway._authorize_gateway_sync(_request(), _item(key.hash, region=region, **changed), settings)
        assert refused.value.status_code == 409
        assert lookups == ["tr_reservation", "tr_gateway_authorization"]
        assert _stored(database) == before


@pytest.mark.parametrize("own_key", NOT_AN_ITEMS_KEY)
def test_a_key_that_is_no_items_is_refused_as_before(lookups: list[str], own_key: str) -> None:
    _store, database, key = _seed_typed_gateway_store()
    settings = Settings(environment="test")
    gateway._authorize_gateway_sync(_request(), _item(key.hash, idempotency_key=own_key), settings)
    before = _stored(database)
    lookups.clear()
    with pytest.raises(HTTPException) as refused:
        gateway._authorize_gateway_sync(
            _request(), _item(key.hash, idempotency_key=own_key, region="europe-west4"), settings,
        )
    assert refused.value.status_code == 409
    assert lookups == []
    assert _stored(database) == before


def test_a_region_that_cannot_serve_the_model_still_refuses_the_item(monkeypatch: pytest.MonkeyPatch) -> None:
    """Where a model may run is decided first, for an item with a hold too. The
    hold stays for an attempt from a region that can serve the model."""
    drop_routes(monkeypatch, SAKANA_FUGU_MODEL_ID)
    serve_on_fixture_route(monkeypatch, SAKANA_FUGU_MODEL_ID, "sakana", author="sakana-ai")
    _store, database, key = _seed_typed_gateway_store()
    settings = Settings(environment="test")

    def authorize(region: str) -> dict[str, Any]:
        item = _item(key.hash, model=SAKANA_FUGU_MODEL_ID, region=region)
        return gateway._authorize_gateway_sync(_request(), item, settings)["data"]

    first = authorize("us-central1")
    before = _stored(database)
    with pytest.raises(HTTPException) as refused:
        authorize("europe-west4")
    assert refused.value.status_code == 400
    assert _stored(database) == before
    again = authorize("us-west1")
    assert again["authorization_id"] == first["authorization_id"]
    assert again["idempotent_replay"] is True
    assert _stored(database) == before


@pytest.fixture(params=["the model's rule", "the credential's rule"])
def two_routes(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    """One model with two routes. A gateway in Europe cannot use the first."""
    drop_routes(monkeypatch, SAKANA_FUGU_MODEL_ID)
    first_host = "sakana"
    if request.param == "the credential's rule":
        first_host = "deepseek"
        monkeypatch.setitem(
            provider_contracts.CREDENTIAL_GATEWAY_REGIONS, (first_host, "Credits"),
            frozenset({"us-central1", "us-east4", "us-west1"}),
        )
    first = serve_on_fixture_route(monkeypatch, SAKANA_FUGU_MODEL_ID, first_host, author="sakana-ai")
    second = serve_on_fixture_route(monkeypatch, SAKANA_FUGU_MODEL_ID, "anthropic", author="sakana-ai")
    return first.id, second.id


def _in_order(*routes: str) -> dict[str, Any]:
    """The item asks for its routes in this order, so that no price decides."""
    return {"order": [route.partition("@")[2].partition("/")[0] for route in routes]}


def _routes(answer: dict[str, Any]) -> list[str]:
    routes = [route["endpoint_id"] for route in answer["route_candidates"]]
    assert answer["endpoint_id"] == routes[0]
    return routes


def test_an_item_is_offered_only_routes_of_its_new_region(two_routes: tuple[str, str]) -> None:
    """Its routes were chosen for the first region. In the new one it gets
    those of them that a new request could get there, and the stored
    authorization keeps them all."""
    first_route, second_route = two_routes
    _store, database, key = _seed_typed_gateway_store()
    settings = Settings(environment="test")

    def authorize(region: str, index: int = 17) -> dict[str, Any]:
        item = _item(
            key.hash, model=SAKANA_FUGU_MODEL_ID, region=region, idempotency_key=f"{JOB}:{index}",
            provider=_in_order(*two_routes),
        )
        return gateway._authorize_gateway_sync(_request(), item, settings)["data"]

    first = authorize("us-central1")
    assert _routes(first) == [first_route, second_route]
    before = _stored(database)
    for region, routes in (
        ("europe-west4", [second_route]),
        ("us-east4", [first_route, second_route]),
        ("us-central1", [first_route, second_route]),
        ("europe-west4", [second_route]),
    ):
        again = authorize(region)
        assert again["authorization_id"] == first["authorization_id"]
        assert again["idempotent_replay"] is True
        assert _routes(again) == routes
        assert _stored(database) == before
    # The other way round it keeps what it was authorized for, and no more.
    assert _routes(authorize("europe-west4", index=18)) == [second_route]
    assert _routes(authorize("us-central1", index=18)) == [second_route]


@pytest.mark.parametrize("idempotency_key", [ITEM_KEY, "an ordinary request"])
@pytest.mark.parametrize("region", ["us-central1", None])
@pytest.mark.parametrize("fingerprint", ["in both records", "in the reservation alone"])
def test_a_repeat_from_the_first_region_keeps_its_routes(
    monkeypatch: pytest.MonkeyPatch, idempotency_key: str, region: str | None, fingerprint: str,
) -> None:
    """Also when the regional rules would no longer give a new request one of
    them, when neither request names its region, and when the authorization's
    record does not name the fingerprint."""
    store, database, key = _seed_typed_gateway_store()
    settings = Settings(environment="test")

    drop_routes(monkeypatch, SAKANA_FUGU_MODEL_ID)
    first_route, second_route = (
        serve_on_fixture_route(monkeypatch, SAKANA_FUGU_MODEL_ID, host, author="sakana-ai").id
        for host in ("deepseek", "anthropic")
    )

    def authorize(another_key: str = idempotency_key) -> dict[str, Any]:
        item = _item(
            key.hash, model=SAKANA_FUGU_MODEL_ID, region=region, idempotency_key=another_key,
            provider=_in_order(first_route, second_route),
        )
        return gateway._authorize_gateway_sync(_request(), item, settings)["data"]

    first = authorize()
    assert _routes(first) == [first_route, second_route]
    if fingerprint == "in the reservation alone":
        record = database.gateway_authorizations[first["authorization_id"]]
        payload = json.loads(record["payload"])
        del payload["idempotency_fingerprint"]
        record |= {"payload": json.dumps(payload), "idempotency_fingerprint": None}
        authorization = store.get_gateway_authorization(first["authorization_id"])
        assert authorization is not None and authorization.idempotency_fingerprint is None
    monkeypatch.setitem(
        provider_contracts.CREDENTIAL_GATEWAY_REGIONS, ("deepseek", "Credits"), frozenset({"us-east4"}),
    )
    assert _routes(authorize("a new request")) == [second_route]
    again = authorize()
    assert again["authorization_id"] == first["authorization_id"]
    assert _routes(again) == [first_route, second_route]


def test_an_item_without_a_route_in_its_new_region_keeps_its_hold(two_routes: tuple[str, str]) -> None:
    """A new request would be served there on the other route. The item was
    not authorized for that one, and a settlement of it would be refused."""
    first_route, second_route = two_routes
    _store, database, key = _seed_typed_gateway_store()
    settings = Settings(environment="test")

    def authorize(region: str, index: int = 17) -> dict[str, Any]:
        item = _item(
            key.hash, model=SAKANA_FUGU_MODEL_ID, region=region, idempotency_key=f"{JOB}:{index}",
            provider={**_in_order(*two_routes), "allow_fallbacks": False},
        )
        return gateway._authorize_gateway_sync(_request(), item, settings)["data"]

    first = authorize("us-central1")
    assert _routes(first) == [first_route]
    assert _routes(authorize("europe-west4", index=18)) == [second_route]
    before = _stored(database)
    with pytest.raises(HTTPException) as refused:
        authorize("europe-west4")
    assert refused.value.status_code == 400
    assert refused.value.detail["error"]["type"] == "provider_not_supported"
    assert _stored(database) == before
    again = authorize("us-west1")
    assert again["authorization_id"] == first["authorization_id"]
    assert _routes(again) == [first_route]
    assert _stored(database) == before


def test_an_authorization_of_the_older_kind_costs_one_read_more(lookups: list[str]) -> None:
    """The reservation is found by its key. The authorization that it names is
    looked for by its id, first in the typed table and then among the
    entities."""
    store, database, key = _seed_typed_gateway_store()
    settings = Settings(environment="test")
    first = gateway._authorize_gateway_sync(_request(), _item(key.hash), settings)["data"]
    authorization = store.get_gateway_authorization(first["authorization_id"])
    assert authorization is not None
    del database.gateway_authorizations[authorization.id]
    store.api_keys._io.write_entity("gateway_authorization", authorization.id, authorization)
    before = _stored(database)
    every_read = ["tr_reservation", "tr_gateway_authorization", "tr_entities"]

    lookups.clear()
    again = gateway._authorize_gateway_sync(_request(), _item(key.hash, region="europe-west4"), settings)["data"]
    assert again["authorization_id"] == first["authorization_id"]
    assert again["idempotent_replay"] is True
    assert lookups == every_read
    lookups.clear()
    with pytest.raises(HTTPException) as refused:
        gateway._authorize_gateway_sync(
            _request(), _item(key.hash, region="europe-west4", max_output_tokens=99), settings,
        )
    assert refused.value.status_code == 409
    assert lookups == every_read
    assert _stored(database) == before


@pytest.mark.parametrize(
    ("spent", "status", "error_type", "status_of_another_request"),
    [
        ("credit", 402, "insufficient_credits", 409),
        ("lifetime", 402, "key_limit_exceeded", 409),
        # The day's limit is looked at before the key is.
        ("daily", 429, "key_window_limit_exceeded", 429),
    ],
)
def test_an_item_keeps_its_hold_when_nothing_is_left_to_spend(
    lookups: list[str], spent: str, status: int, error_type: str, status_of_another_request: int,
) -> None:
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
        limits["day_start"] = spend_windows.window_floors(spend_windows.utcnow())["daily"]
    # The process may remember a refusal, so each is asked for a second time.
    for _round in range(2):
        for region in ("us-central1", "europe-west4"):
            before = _stored(database)
            lookups.clear()
            with pytest.raises(HTTPException) as refused:
                authorize(region=region, idempotency_key=f"{JOB}:18")
            if spent == "daily":
                # The limit's check looks whether the key is known, and then
                # the key has no hold to recover.
                assert lookups == ["tr_reservation", "tr_reservation"]
            assert refused.value.status_code == status
            assert refused.value.detail["error"]["type"] == error_type
            again = authorize(region=region)
            assert again["authorization_id"] == first["authorization_id"]
            assert again["idempotent_replay"] is True
            with pytest.raises(HTTPException) as other:
                authorize(region=region, max_output_tokens=99)
            assert other.value.status_code == status_of_another_request
            assert _stored(database) == before


def _client_and_key() -> tuple[TestClient, dict[str, Any]]:
    """A key with a limit that is never reached: what it holds shows."""
    client = TestClient(create_app(Settings(environment="test"), init_observability=False))
    created = client.post(
        "/v1/keys", headers={"x-trustedrouter-user": "batch-item@example.com"},
        json={"name": "batch item", "limit": 5},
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


ATTEMPTS = pytest.mark.parametrize(
    ("changed", "taken"),
    [({}, True), ({"region": "europe-west4"}, True), ({"region": "europe-west4", "max_output_tokens": 99}, False)],
    ids=["the same request", "from another region", "another request"],
)


@ATTEMPTS
def test_a_store_without_a_typed_transaction_compares_the_same(changed: dict[str, Any], taken: bool) -> None:
    _client, key = _client_and_key()
    settings = Settings(environment="test")
    first = gateway._authorize_gateway_sync(_request(), _item(key["hash"]), settings)["data"]
    if taken:
        again = gateway._authorize_gateway_sync(_request(), _item(key["hash"], **changed), settings)["data"]
        assert again["authorization_id"] == first["authorization_id"]
        assert again["idempotent_replay"] is True
    else:
        with pytest.raises(HTTPException) as refused:
            gateway._authorize_gateway_sync(_request(), _item(key["hash"], **changed), settings)
        assert refused.value.status_code == 409


def _holds(key_hash: str) -> tuple[Any, ...]:
    """What the key and its workspace hold in a store without a typed transaction."""
    limits = STORE.target.api_keys.get_by_hash(key_hash)
    assert limits is not None
    return copy.deepcopy(limits), copy.deepcopy(STORE.get_credit_account(limits.workspace_id))


def _let_another_in_first(monkeypatch: pytest.MonkeyPatch, another: Callable[[], None]) -> list[str]:
    """A store without a typed transaction looks for the key first and writes
    later. Another attempt is let in between the two, so the next one finds
    out only when it writes. The keys that were looked for are returned."""
    real = STORE.target.get_gateway_authorization_by_idempotency_key
    asked: list[str] = []

    def looked_up(*args: Any) -> Any:
        asked.append(args[-1])
        return real(*args)

    def look_up_before_the_other_writes(*args: Any) -> Any:
        found = looked_up(*args)
        assert found is None
        monkeypatch.setattr(STORE.target, "get_gateway_authorization_by_idempotency_key", looked_up)
        another()
        return found

    monkeypatch.setattr(
        STORE.target, "get_gateway_authorization_by_idempotency_key", look_up_before_the_other_writes,
    )
    return asked


@ATTEMPTS
def test_two_attempts_at_once_end_with_one_hold(
    monkeypatch: pytest.MonkeyPatch, changed: dict[str, Any], taken: bool,
) -> None:
    """The one that lost has to give back what it took itself."""
    _client, key = _client_and_key()
    settings = Settings(environment="test")
    winner: dict[str, Any] = {}

    def holds() -> tuple[Any, ...]:
        return _holds(key["hash"])

    def the_winner() -> None:
        winner.update(gateway._authorize_gateway_sync(_request(), _item(key["hash"]), settings)["data"])
        winner["holds"] = holds()
        assert winner["holds"][0].reserved_microdollars > 0

    asked = _let_another_in_first(monkeypatch, the_winner)
    if taken:
        loser = gateway._authorize_gateway_sync(_request(), _item(key["hash"], **changed), settings)["data"]
        assert loser["authorization_id"] == winner["authorization_id"]
        assert loser["credit_reservation_id"] == winner["credit_reservation_id"]
        assert loser["idempotent_replay"] is True
    else:
        with pytest.raises(HTTPException) as refused:
            gateway._authorize_gateway_sync(_request(), _item(key["hash"], **changed), settings)
        assert refused.value.status_code == 409
    assert holds() == winner["holds"]
    # Each looked for the key once. The one that lost got the other's
    # authorization when it wrote, and looked for nothing more.
    assert asked == [ITEM_KEY, ITEM_KEY]


@pytest.mark.parametrize("attempt", ["in a typed store", "in another store", "that lost in another store"])
def test_an_item_gets_no_route_that_it_was_not_authorized_for(
    monkeypatch: pytest.MonkeyPatch, attempt: str,
) -> None:
    """The item's only route has left the catalog, and its model has another
    one now. An attempt from another region gets neither: a settlement on the
    new route would be refused. The item goes on when its route is back."""
    if attempt == "in a typed store":
        _store, database, typed_key = _seed_typed_gateway_store()
        key_hash = typed_key.hash
    else:
        _client, created = _client_and_key()
        key_hash = created["hash"]
    settings = Settings(environment="test")

    def authorize(region: str, index: int = 17) -> dict[str, Any]:
        item = _item(key_hash, model=ANOTHER_MODEL, region=region, idempotency_key=f"{JOB}:{index}")
        return gateway._authorize_gateway_sync(_request(), item, settings)["data"]

    def held() -> Any:
        return _stored(database) if attempt == "in a typed store" else _holds(key_hash)

    def serve_only_on(host: str) -> str:
        drop_routes(monkeypatch, ANOTHER_MODEL)
        return serve_on_fixture_route(monkeypatch, ANOTHER_MODEL, host, author="fixture-lab").id

    first: dict[str, Any] = {}

    def the_first() -> None:
        first.update(authorize("us-central1"))
        first["held"] = held()
        first["another_route"] = serve_only_on("anthropic")

    its_route = serve_only_on("deepseek")
    if attempt == "that lost in another store":
        _let_another_in_first(monkeypatch, the_first)
    else:
        the_first()
    with pytest.raises(HTTPException) as refused:
        authorize("europe-west4")
    assert _routes(first) == [its_route]
    assert refused.value.status_code == 400
    assert refused.value.detail["error"]["type"] == "provider_not_supported"
    assert held() == first["held"]
    assert _routes(authorize("europe-west4", index=18)) == [first["another_route"]]

    assert serve_only_on("deepseek") == its_route
    before = held()
    again = authorize("europe-west4")
    assert again["authorization_id"] == first["authorization_id"]
    assert _routes(again) == [its_route]
    assert held() == before


def test_an_item_does_not_get_the_route_that_its_routes_old_name_stands_for() -> None:
    """A settlement on the new name would be refused, since the authorization
    holds the old one. A repeat from the first region gets it as before."""
    _store, database, key = _seed_typed_gateway_store()
    settings = Settings(environment="test")

    def authorize(region: str, index: int = 17) -> dict[str, Any]:
        item = _item(
            key.hash, model="google/gemini-2.5-flash", region=region, idempotency_key=f"{JOB}:{index}",
            provider={"only": ["google-vertex"]},
        )
        return gateway._authorize_gateway_sync(_request(), item, settings)["data"]

    first = authorize("us-central1")
    new_name = "google/gemini-2.5-flash@google-vertex/prepaid"
    assert _routes(first) == [new_name]
    record = database.gateway_authorizations[first["authorization_id"]]
    old_name = "google/gemini-2.5-flash@gemini/prepaid"
    renamed = {"endpoint_id": old_name, "candidate_endpoint_ids": [old_name]}
    record |= {"payload": json.dumps(json.loads(record["payload"]) | renamed), "endpoint_id": old_name}
    before = _stored(database)
    with pytest.raises(HTTPException) as refused:
        authorize("europe-west4")
    assert refused.value.status_code == 400
    assert refused.value.detail["error"]["type"] == "provider_not_supported"
    assert _routes(authorize("us-central1")) == [new_name]
    assert _stored(database) == before
    assert _routes(authorize("europe-west4", index=18)) == [new_name]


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

    # Another request under the key is refused, and gives its hold back.
    door.answers["/v1/authorize"] = {**ADMIT_WITH_LEASE, "Envelope": "another request's hold"}
    door.seen.clear()
    with pytest.raises(HTTPException) as other:
        gateway._authorize_gateway_sync(
            _leased_request(), moved.model_copy(update={"max_output_tokens": 99}), settings,
        )
    assert other.value.status_code == 409
    assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/refund"]
    assert door.seen[1][1]["Envelope"] == "another request's hold"
    assert database.gateway_authorizations == authorizations
    assert database.reservations == reservations

    # A store that cannot be asked is no answer, and neither is a lookup that
    # is cut short: the attempt gives its own hold back, once.
    for failure in (StoreUnavailable("no answer"), KeyboardInterrupt()):
        def fail(*_args: Any, failure: BaseException = failure) -> None:
            raise failure

        with monkeypatch.context() as unavailable:
            unavailable.setattr(storage_gcp.SpannerStore, "get_typed_authorization_by_idempotency", fail)
            door.answers["/v1/authorize"] = {**ADMIT_WITH_LEASE, "Envelope": "a hold nobody uses"}
            door.seen.clear()
            with pytest.raises(type(failure)):
                gateway._authorize_gateway_sync(_leased_request(), moved, settings)
        assert [path for path, _ in door.seen] == ["/v1/authorize", "/v1/refund"]
        assert door.seen[1][1]["Envelope"] == "a hold nobody uses"
        assert database.gateway_authorizations == authorizations
        assert database.reservations == reservations

    # A stored binding that is not whole is none either: the attempt gives its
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
