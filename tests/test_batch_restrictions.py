"""Ordinary admissions never consult mutable batch policy for permission."""

from __future__ import annotations

import asyncio
import json
import unittest
from contextlib import ExitStack, nullcontext
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

from fastapi import APIRouter, HTTPException, Request

from tests.test_batch_classification import (
    _KEY,
    _MARKED,
    _ORDINARY,
    _OWNER,
    _RESERVED,
    _WORKSPACE,
    _WS,
)
from tests.test_storage_batch_runs import _Store
from trusted_router import auth, storage_gcp_keys, typed_balance
from trusted_router.errors import assert_workspace_billing_active
from trusted_router.routes import mcp, oauth_keys
from trusted_router.routes.internal import auction, designs, federation, gateway, video_jobs
from trusted_router.scopes import BATCH_RESTRICTION, BATCH_SCOPE, validate_api_key_scopes
from trusted_router.services.speculation_shadow import ShadowMiss
from trusted_router.storage import InMemoryStore
from trusted_router.storage_codec import json_body
from trusted_router.storage_errors import StoreUnavailable
from trusted_router.storage_gcp import SpannerStore
from trusted_router.storage_gcp_speculation_shadow import SpannerSpeculationShadow
from trusted_router.storage_key_patch import apply_key_patch
from trusted_router.storage_models import ApiKey, ApiKeyAuthContext, Workspace, decode_auth_record
from trusted_router.storage_postgres import PostgresStore

_MARKER = replace(_ORDINARY, batch_restriction=BATCH_RESTRICTION)
_MIXED = replace(_ORDINARY, scopes=["inference", BATCH_SCOPE])
_CASES = ((_MARKER, _WORKSPACE), (_MIXED, _WORKSPACE), (_ORDINARY, _MARKED))


def _request() -> Request:
    return Request({"type": "http", "headers": [(b"x-trustedrouter-federation-features", b"scopes")]})


class TestRestrictions(unittest.TestCase):
    def setUp(self) -> None:
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.store = Mock()
        self.store.get_video_job_for_key.return_value = None
        self.request = _request()
        self.settings = SimpleNamespace(speculative_provider_shadow_enabled=False)
        self.body = SimpleNamespace(api_key_hash=None, api_key_lookup_hash=_OWNER, route_type="chat", gateway_fault=None,
                                    video_resolution=None, lenience_probe=False, contract_rejection=None)
        for module in (gateway, auction, designs, federation, video_jobs, mcp, oauth_keys):
            stack.enter_context(patch.object(module, "STORE", self.store))
        for module in (gateway, video_jobs):
            stack.enter_context(patch.object(module, "require_internal_gateway", return_value=None))
        stack.enter_context(patch.object(gateway, "monitor_lookup_hash", side_effect=HTTPException(409)))
        self.set_identity(_ORDINARY, _WORKSPACE)

    def set_identity(self, key: ApiKey, workspace: Workspace) -> None:
        self.context = ApiKeyAuthContext(key, workspace)
        self.store.gateway_api_key_auth_context.return_value = self.context
        self.store.api_key_auth_context.return_value = self.context
        self.store.get_key_by_lookup_hash.return_value = key
        self.store.get_key_by_hash.return_value = key
        self.store.get_workspace.return_value = None if workspace.deleted else workspace
        self.store.get_workspace_for_owner_check.return_value = workspace

    def denied(self, code: int, fn: Any, *args: Any, **kwargs: Any) -> None:
        with self.assertRaises(HTTPException) as error:
            fn(*args, **kwargs)
        self.assertEqual(error.exception.status_code, code)

    def test_ordinary(self) -> None:
        self.assertNotIn("batch_restriction", json_body(_ORDINARY))
        self.assertNotIn("batch_restriction", json_body(_WORKSPACE))
        self.assertEqual(decode_auth_record(json_body(_MARKER), ApiKey), _MARKER)
        self.assertEqual(decode_auth_record(json_body(_MARKED), Workspace), _MARKED)
        for key in (_ORDINARY, replace(_ORDINARY, python_admission_only=True, scopes=["inference"])):
            self.set_identity(key, _WORKSPACE)
            gateway._assert_gateway_key_scope(key)
            self.assertEqual(auth._principal_for_api_key(self.context).api_key, key)
            self.assertEqual(gateway._gateway_authorize_metadata(self.body)[0], key)
            self.assertEqual(auction._ordinary_buyer(_OWNER), key)
            self.assertEqual(designs._key(self.body), key)
            self.assertEqual(gateway._gateway_validate_sync(self.request, self.body, self.settings)
                             ["data"]["workspace_id"], _WS[1])

    def test_owner_record(self) -> None:
        backend = Mock()
        backend._lock = nullcontext()
        retired = replace(_WORKSPACE, deleted=True)
        for value in (
            _WORKSPACE, retired, replace(_MARKED, deleted=True), None,
            replace(retired, deleted=1), replace(retired, id=""), replace(retired, id=1),
        ):
            valid = value if value is not None and type(value.deleted) is bool and value.id == _WS[1] else None
            backend.workspaces = {_WS[1]: value}
            backend._read_entity.return_value = value
            for store in (InMemoryStore, SpannerStore, PostgresStore):
                with self.subTest(store=store.__name__):
                    backend._read_entity.reset_mock()
                    self.assertIs(store.get_workspace_for_owner_check(backend, _WS[1]), valid)
                    if store is InMemoryStore:
                        backend._read_entity.assert_not_called()
                    else:
                        backend._read_entity.assert_called_once_with(*_WS, Workspace)
                    if value is retired:
                        self.assertIsNone(store.get_workspace(backend, _WS[1]))

    def test_retired_orders(self) -> None:
        from trusted_router.token_auction.gateway_desk import OrderNotFound

        router = APIRouter()
        auction.register(router)
        body = SimpleNamespace(api_key_lookup_hash=_OWNER, order_id="existing")
        desk = Mock()
        retired = replace(_WORKSPACE, deleted=True)
        with patch.object(auction, "_auction_desk", return_value=desk):
            for path, operation, by_key in (
                ("cancel", desk.cancel_order, {"api_key_hash": _ORDINARY.hash}),
                ("status", desk.order_status, {}),
            ):
                endpoint = next(route.endpoint for route in router.routes if route.path.endswith("/orders/" + path))
                order = operation.return_value
                order.order_id = body.order_id
                order.state.quantity, order.state.done, order.state.granted = 5, 2, 1
                for key in (
                    _ORDINARY, replace(_ORDINARY, disabled=True), replace(_ORDINARY, scopes=["balance:read"]),
                    replace(_ORDINARY, expires_at="2000-01-01T00:00:00Z"),
                ):
                    self.set_identity(key, retired)
                    operation.reset_mock()
                    self.assertEqual(endpoint(body, self.settings)["data"]["order_id"], body.order_id)
                    operation.assert_called_once_with(order_id=body.order_id, owner=_WS[1], **by_key)
                self.set_identity(replace(_ORDINARY, workspace_id="other"), replace(retired, id="other"))
                operation.side_effect = OrderNotFound("unknown")
                with self.assertRaises(HTTPException) as failure:
                    endpoint(body, self.settings)
                self.assertEqual(failure.exception.status_code, 404)
                self.assertEqual(failure.exception.detail["error"]["type"], auction.ERROR_TYPE_ORDER_NOT_FOUND)
                operation.assert_called_with(order_id=body.order_id, owner="other", **by_key)
                self.set_identity(_ORDINARY, retired)
                operation.reset_mock()
                operation.side_effect = None
                self.store.get_workspace_for_owner_check.side_effect = StoreUnavailable()
                self.denied(503, endpoint, body, self.settings)
                self.store.get_workspace_for_owner_check.side_effect = None
                self.store.get_key_by_lookup_hash.return_value = None
                self.denied(404, endpoint, body, self.settings)
                self.set_identity(_ORDINARY, replace(_MARKED, deleted=True))
                self.denied(404, endpoint, body, self.settings)
                operation.assert_not_called()

    def test_retired_reads(self) -> None:
        self.set_identity(_ORDINARY, replace(_WORKSPACE, deleted=True))
        router = APIRouter()
        designs.register(router)
        lookup = next(route.endpoint for route in router.routes if route.path.endswith("/lookup"))
        jobs = self.store.design_purchases.return_value
        args = self.request, self.body, self.settings
        with (
            patch.object(designs, "require_internal_gateway"),
            patch.object(designs, "_ledger_status", return_value=_WORKSPACE),
        ):
            lookup("previous", *args)
            jobs.owned.assert_called_once_with("previous", _WS[1], _KEY[1])
        self.store.get_video_job_for_key.return_value = object()
        with patch.object(video_jobs, "_job_payload", return_value={}):
            video_jobs._lookup(*args, "previous")
            self.store.get_video_job_for_key.assert_called_once_with("previous", _KEY[1])
        with patch("trusted_router.routes.keys.self_key_shape", return_value={}) as shape:
            gateway._gateway_key_info_sync(*args)
            shape.assert_called_once_with(_ORDINARY)
        self.store.get_workspace.assert_not_called()

    def test_retired_policy(self) -> None:
        retired = replace(_WORKSPACE, deleted=True)
        self.enterContext(patch("trusted_router.routes.keys.self_key_shape", return_value={}))
        args = self.request, self.body, self.settings
        for key, status in (
            (replace(_ORDINARY, disabled=True), 401), (replace(_ORDINARY, expires_at="2000-01-01T00:00:00Z"), 401),
            (replace(_ORDINARY, scopes=["balance:read"]), 403), (_MIXED, 403), (_MARKER, 403),
        ):
            self.set_identity(key, retired)
            self.store.get_video_job_for_key.reset_mock()
            self.denied(status, designs._key, self.body, existing_job=True)
            self.denied(status, gateway._gateway_key_info_sync, *args)
            if key.disabled or key in (_MIXED, _MARKER):
                self.denied(401, video_jobs._lookup, *args, "previous")
            else:
                # Video lookup historically checks disabled, without scope or expiry.
                self.denied(404, video_jobs._lookup, *args, "previous")
                self.store.get_video_job_for_key.assert_called_with("previous", _KEY[1])

    def test_retired_identity(self) -> None:
        self.enterContext(patch("trusted_router.routes.keys.self_key_shape", return_value={}))
        for record in (
            replace(_MARKED, deleted=True), replace(_WORKSPACE, deleted=True, id="other"),
            replace(_WORKSPACE, deleted=True, batch_restriction=""), None,
        ):
            self.store.get_workspace_for_owner_check.return_value = record
            args = self.request, self.body, self.settings
            self.denied(404, auction._ordinary_buyer, _OWNER)
            self.denied(403, gateway._gateway_key_info_sync, *args)
            self.denied(403, designs._key, self.body, existing_job=True)
            self.denied(401, video_jobs._lookup, *args, "previous")
        self.store.get_video_job_for_key.assert_not_called()

    def test_retired_owner_read_failure(self) -> None:
        self.set_identity(_ORDINARY, replace(_WORKSPACE, deleted=True))
        self.store.get_workspace_for_owner_check.side_effect = StoreUnavailable()
        args = self.request, self.body, self.settings
        with patch("trusted_router.routes.keys.self_key_shape", return_value={}):
            with self.assertRaises(StoreUnavailable):
                gateway._gateway_key_info_sync(*args)
        with self.assertRaises(StoreUnavailable):
            designs._key(self.body, existing_job=True)
        with self.assertRaises(StoreUnavailable):
            video_jobs._lookup(*args, "previous")
        self.store.get_video_job_for_key.assert_not_called()

    def test_retired_no_admission(self) -> None:
        self.body.authorization_id = "previous"
        self.set_identity(_ORDINARY, replace(_WORKSPACE, deleted=True))
        args = self.request, self.body, self.settings
        self.denied(403, gateway._gateway_validate_sync, *args)
        with patch.object(auction, "workspace_allowed", return_value=True):
            self.denied(403, auction._authorize_register_key, self.settings, _OWNER)
        router = APIRouter()
        designs.register(router)
        prepare = next(route.endpoint for route in router.routes if route.path.endswith("/prepare"))
        with patch.object(designs, "require_internal_gateway"):
            self.denied(403, prepare, *args)
            self.store.get_gateway_authorization.assert_not_called()
        body = SimpleNamespace(
            route_type="videos", model="example", idempotency_key="example", request_fingerprint="example",
            api_key_lookup_hash=_OWNER, api_key_hash=None, additional_cost_reservation_microdollars=0,
            invocation_nonce=None,
        )
        with patch.object(gateway, "_gateway_authorize_body", side_effect=HTTPException(409)):
            self.denied(401, video_jobs._replay_lookup, self.request, body, self.settings)
        self.store.get_workspace_for_owner_check.assert_not_called()

    def test_ordinary_scope(self) -> None:
        for key in (_MARKER, _MIXED, replace(_MARKER, batch_restriction=""), _RESERVED):
            with self.subTest():
                self.denied(403, gateway._assert_gateway_key_scope, key)

    def test_workspace_identity(self) -> None:
        self.set_identity(_ORDINARY, replace(_WORKSPACE, id="other"))
        args = self.request, self.body, self.settings
        self.denied(403, gateway._gateway_authorize_metadata, self.body)
        self.denied(403, gateway._gateway_validate_sync, *args)
        self.denied(403, gateway._gateway_key_info_sync, *args)
        self.body.api_key_hash = _KEY[1]
        self.denied(403, gateway._authorize_gateway_sync_impl, *args, {"boot_auth": None})
        self.denied(403, auth._principal_for_api_key, self.context)
        self.denied(404, auction._ordinary_buyer, _OWNER)
        with patch.object(auction, "workspace_allowed", return_value=True):
            self.denied(403, auction._authorize_register_key, self.settings, _OWNER)
        self.denied(403, designs._key, self.body)
        self.denied(401, video_jobs._lookup, *args, "example")
        self.store.get_video_job_for_key.assert_not_called()

    def test_primary_routes(self) -> None:
        for key, workspace in _CASES:
            self.set_identity(key, workspace)
            for selector in (None, _KEY[1]):
                self.body.api_key_hash = selector
                args = self.request, self.body, self.settings
                with self.subTest(selector=selector):
                    self.denied(403, gateway._authorize_gateway_sync_impl, *args, {"boot_auth": None})
                    self.denied(403, gateway._gateway_validate_sync, *args)
                    self.denied(403, gateway._gateway_key_info_sync, *args)
        self.store.gateway_api_key_auth_context.assert_called()
        self.store.get_key_by_hash.assert_called()

    def test_mixed_selectors(self) -> None:
        self.denied(401, gateway._api_key_for_gateway_lookup,
                    api_key_hash=_KEY[1], api_key_lookup_hash="2" * 64)

    def test_stale_lookup(self) -> None:
        self.body.api_key_lookup_hash = "2" * 64
        self.denied(401, gateway._gateway_authorize_metadata, self.body)
        self.denied(401, gateway._api_key_for_gateway_lookup,
                    api_key_hash=None, api_key_lookup_hash=self.body.api_key_lookup_hash)

    def test_direct_lookup(self) -> None:
        self.set_identity(replace(_ORDINARY, lookup_hash="d" * 64), _WORKSPACE)
        self.denied(404, auction._ordinary_buyer, _OWNER)
        self.denied(401, designs._key, self.body)
        self.denied(401, video_jobs._lookup, self.request, self.body, self.settings, "example")
        self.store.get_video_job_for_key.assert_not_called()
        self.set_identity(_ORDINARY, _WORKSPACE)
        self.denied(401, gateway._api_key_for_gateway_lookup,
                    api_key_hash="other", api_key_lookup_hash=None)
        self.store.get_key_by_hash.return_value = None
        self.assertEqual(gateway._api_key_for_gateway_lookup(
            api_key_hash="unresolved", api_key_lookup_hash=_OWNER,
        ), _ORDINARY)

    def test_raw_context(self) -> None:
        for key, workspace in _CASES:
            self.set_identity(key, workspace)
            self.denied(401, auth._principal_for_api_key, self.context)

    def test_mcp(self) -> None:
        server = mcp.TrustedRouterMCP(self.settings)
        with patch.object(mcp, "_bearer_token", return_value="example"), \
                patch.object(mcp, "_is_api_key_bearer", return_value=True), \
                patch.object(mcp, "enforce_authenticated_rate_limit"):
            for key, workspace in (*_CASES, (_ORDINARY, replace(_WORKSPACE, id="other"))):
                self.set_identity(key, workspace)
                with self.assertRaises(mcp.MCPToolError) as denied:
                    server.require_api_key(_request())
                self.assertEqual(denied.exception.status_code, 401)
            self.store.api_key_auth_context.assert_called()

    def test_buyer(self) -> None:
        for key, workspace in _CASES:
            self.set_identity(key, workspace)
            self.denied(404, auction._ordinary_buyer, _OWNER)
        self.set_identity(_MARKER, _WORKSPACE)
        self.denied(404, auction._lookup_buyer_key, _OWNER)

    def test_designs(self) -> None:
        for key, workspace in _CASES:
            self.set_identity(key, workspace)
            self.denied(403, designs._key, self.body)

    def test_video(self) -> None:
        self.store.get_video_job_for_key.return_value = None
        for key, workspace in _CASES:
            self.set_identity(key, workspace)
            self.denied(401, video_jobs._lookup, self.request, self.body, self.settings, "example")
        self.store.get_video_job_for_key.assert_not_called()

    def test_video_replay(self) -> None:
        body = SimpleNamespace(
            route_type="videos", model="example", idempotency_key="example", request_fingerprint="example",
            api_key_lookup_hash=_OWNER, api_key_hash=None, additional_cost_reservation_microdollars=0,
            invocation_nonce=None,
        )
        with patch.object(gateway, "_gateway_authorize_body", side_effect=HTTPException(409)):
            for key, workspace in (*_CASES, (_ORDINARY, replace(_WORKSPACE, id="other"))):
                self.set_identity(key, workspace)
                self.denied(401 if key is _ORDINARY else 403, video_jobs._replay_lookup,
                            self.request, body, self.settings)

    def test_cached_peer(self) -> None:
        with patch.object(gateway, "get_settings", return_value=SimpleNamespace()) as read:
            self.denied(403, gateway._federated_key_still_valid, replace(_MARKER, federated_home="peer"), _OWNER)
            read.assert_not_called()

    def test_peer_export(self) -> None:
        router = APIRouter()
        federation.register(router)
        resolve = next(route.endpoint for route in router.routes if route.path.endswith("/resolve-key"))
        with patch.object(federation, "require_federation_peer"), \
                patch.object(federation, "json_body", AsyncMock(return_value={"api_key_lookup_hash": _OWNER})):
            for key, workspace in (
                *_CASES, (replace(_ORDINARY, lookup_hash="d" * 64), _WORKSPACE),
                (_ORDINARY, replace(_WORKSPACE, id="other")),
            ):
                self.set_identity(key, workspace)
                self.denied(404, asyncio.run, resolve(_request(), self.settings))
            self.set_identity(_ORDINARY, _WORKSPACE)
            self.assertEqual(asyncio.run(resolve(_request(), self.settings))["data"]["key_hash"], _KEY[1])

    def test_peer_refresh(self) -> None:
        record = {"lookup_hash": _OWNER, "workspace_id": _WS[1], "key_hash": _KEY[1]}
        with patch.object(gateway, "get_settings"), patch.object(gateway, "_federation_client") as fake:
            resolve = fake.return_value.resolve
            for override in (
                {"lookup_hash": "e" * 64}, {"key_hash": ""}, {"workspace_id": None},
            ):
                resolve.return_value = record | override
                self.denied(401, gateway._federated_key_still_valid, None, _OWNER)
            self.store.upsert_federated_api_key.assert_not_called()
            resolve.return_value = record
            for key in (
                replace(_ORDINARY, lookup_hash="e" * 64), replace(_ORDINARY, hash="other"),
                replace(_ORDINARY, workspace_id="other"), _MARKER,
            ):
                self.store.upsert_federated_api_key.return_value = key
                self.denied(401, gateway._federated_key_still_valid, None, _OWNER)
            self.store.upsert_federated_api_key.return_value = _ORDINARY
            self.assertEqual(gateway._federated_key_still_valid(None, _OWNER), _ORDINARY)

    def test_shadow(self) -> None:
        backend = Mock()
        snapshot = Mock()
        snapshot.execute_sql.side_effect = ShadowMiss("unexpected read")
        backend._database.snapshot.return_value = nullcontext(snapshot)
        shadow = SpannerSpeculationShadow(backend, SimpleNamespace(speculation_shadow_plane="example"))
        for key, workspace in (*_CASES, (_ORDINARY, replace(_WORKSPACE, id="other"))):
            backend._read_entity_from.side_effect = [{"key_id": _KEY[1]}, key, object(), workspace]
            expected = "workspace-unresolved" if key is _ORDINARY else "key-unresolved"
            with self.assertRaisesRegex(ShadowMiss, expected):
                shadow.resolve(_OWNER, 10)
        snapshot.execute_sql.assert_not_called()

    def test_reissue(self) -> None:
        self.denied(403, assert_workspace_billing_active, _MARKED)
        with self.assertRaises(ValueError):
            validate_api_key_scopes([BATCH_SCOPE], management=False)
        for key in (_MARKER, _MIXED):
            with self.assertRaises(ValueError):
                apply_key_patch(replace(key), {"scopes": []})

    def test_disabled_is_terminal(self) -> None:
        saved = replace(_RESERVED)
        apply_key_patch(saved, {"disabled": True})
        self.assertTrue(saved.disabled)
        for update in ({"disabled": False}, {"disabled": 1}, {"lenient": True}, {"name": "other"}):
            with self.assertRaises(ValueError):
                apply_key_patch(saved, update)
        self.assertTrue(saved.disabled)
        ordinary = replace(_ORDINARY, disabled=True)
        apply_key_patch(ordinary, {"disabled": False})
        self.assertFalse(ordinary.disabled)

    def test_signup_conflict(self) -> None:
        db = _Store()
        db.rows[_WS] = json_body(_WORKSPACE)
        store = Mock()
        store.find_user_by_email.return_value = None
        store.ensure_user.return_value = SimpleNamespace(id=_WORKSPACE.owner_user_id)
        store.list_workspaces_for_user.return_value = [replace(_WORKSPACE)]
        store._run_in_transaction = db._run_in_transaction
        store._read_entity_tx = db._read_entity_tx
        store._write_entity_tx = db._write_entity_tx
        store.create_api_key.return_value = ("example", _ORDINARY)

        def signup() -> None:
            with patch.object(typed_balance, "live_credit_summary", return_value=None):
                SpannerStore.signup(store, email="test@example.invalid", workspace_name="updated")

        db.interleave = lambda: db.rows.update({_WS: json_body(_MARKED)})
        with self.assertRaises(ValueError):
            signup()
        self.assertEqual(db.conflicts, 1)
        self.assertEqual(db.rows[_WS], json_body(_MARKED))
        store._write_entity.assert_not_called()
        store.create_api_key.assert_not_called()
        db.rows[_WS] = json_body(replace(_WORKSPACE, origin_policy="current"))
        signup()
        current = json.loads(db.rows[_WS])
        self.assertEqual(current["name"], "updated")
        self.assertEqual(current["origin_policy"], "current")
        store.create_api_key.assert_called_once()

    def test_oauth_exchange(self) -> None:
        oauth_keys._require_exchange_workspace(_WS[1])
        for value in (None, _MARKED, replace(_WORKSPACE, id="other")):
            self.store.get_workspace.return_value = value
            self.denied(403, oauth_keys._require_exchange_workspace, _WS[1])

    def test_creation_transaction(self) -> None:
        io = Mock()
        store = storage_gcp_keys.SpannerApiKeys(io)
        with patch.object(storage_gcp_keys, "run_in_transaction_with_retry", side_effect=lambda db, op: op(None)), \
                patch.object(storage_gcp_keys, "write_key_limit_rows") as writes, \
                patch.object(storage_gcp_keys, "key_limit_mirror_rows"):
            for reads in (
                [_MARKED, None, None], [_WORKSPACE, {}, None], [None, None, {}], [None, {}, None],
                [replace(_WORKSPACE, id="other"), None, None],
            ):
                io.read_entity_tx.side_effect = reads
                with self.assertRaises(ValueError):
                    store.create(workspace_id=_WS[1], name="", creator_user_id=None, raw_key="example")
            io.write_entity_tx.assert_not_called()
            writes.assert_not_called()
            io.read_entity_tx.side_effect = [None, None, None]
            store.create(workspace_id=_WS[1], name="", creator_user_id=None, raw_key="example")
            writes.assert_called_once()
            self.assertEqual(io.write_entity_tx.call_count, 3)
