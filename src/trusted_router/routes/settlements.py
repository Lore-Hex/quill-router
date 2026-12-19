"""Protection gates strict recovery dispatch before the legacy body model.

Snapshot-sync recovery survives admission rollback; the handler separately
gates fresh async-v1 acceptance on admission.
"""
from __future__ import annotations

import logging
import time
from collections.abc import Callable, Coroutine
from typing import Any

import anyio
from fastapi import APIRouter, Request, Response
from fastapi.routing import APIRoute
from starlette.concurrency import run_in_threadpool

from trusted_router.async_settle_timing import route_scope, stamp
from trusted_router.auth import InferencePrincipal, Principal, SettingsDep
from trusted_router.config import Settings
from trusted_router.errors import api_error
from trusted_router.gateway_timing import _scope
from trusted_router.routes.internal._shared import (
    cloud_trace_id,
    log_value,
    require_internal_gateway,
)
from trusted_router.services.async_settle_handler import (
    SettleFrontDoorFailed,
    handle,
    settlement,
    unavailable,
    unreadable,
)
from trusted_router.services.settle_outbox_drain import spanner_settle_outbox
from trusted_router.storage import STORE
from trusted_router.storage_gcp_io import spanner_rpc_deadline
from trusted_router.storage_gcp_request_records import AuthorizationDataError
from trusted_router.storage_models import GatewayAuthorization, SettleOutboxRow

logger = logging.getLogger(__name__)


def log_settle_frontdoor_failed(authorization_id: str, *, trace_id: str = "-") -> None:
    """Gate mark for a leased settle 503 caused by the fast-path front door
    answering `failed` (fastpath_settle.Undecided.frontdoor_failed): a snapshot
    settle's, or a marked row's on either wire. Paired
    by trace in scripts/deploy/billing_5xx_lease_headroom.py; carries no key,
    amount or model."""
    logger.info(
        "billing.settle_frontdoor_failed authorization_id=%s trace=%s",
        log_value(authorization_id), log_value(trace_id),
    )


class AsyncSettlementRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        legacy = super().get_route_handler()

        async def dispatch(request: Request) -> Response:
            settings = request.app.state.settings
            modes = request.headers.getlist("X-TR-Settlement-Mode")
            # Exact opt-in. Ordinary callers keep the old validation/auth order.
            if not settings.async_settle_protection or modes not in (["async-v1"], ["sync"]):
                return await legacy(request)
            started = time.monotonic()
            kind = "refund" if request.url.path.endswith("/refund") else "settle"
            try:
                with _scope(), anyio.fail_after(2):
                    require_internal_gateway(request, settings)
                    authenticated = stamp()
                    raw = await request.body()
                    with route_scope(started, authenticated, enabled=modes == ["async-v1"]):
                        return await run_in_threadpool(
                            handle, raw, kind=kind,
                            runtime=getattr(request.app.state, "async_settle", None), settings=settings,
                            started=started, synchronous=modes == ["sync"],
                        )
            except TimeoutError as exc:
                raise unavailable("route_deadline") from exc
            except SettleFrontDoorFailed as exc:
                if time.monotonic() < (started + 2 if exc.deadline is None else exc.deadline):
                    log_settle_frontdoor_failed(exc.authorization_id, trace_id=cloud_trace_id(request))
                raise

        return dispatch


def status(settlement_id: str, principal: Principal, settings: Settings) -> dict[str, Any]:
    missing = api_error(404, "Settlement not found", "not_found")
    aid, sep, kind = settlement_id.rpartition(".")
    if not sep or not 1 <= len(aid) <= 64 or kind not in {"settle", "refund"}:
        raise missing
    if getattr(STORE, "_database", None) is None:
        raise missing
    asker = (principal.workspace.id, principal.api_key and principal.api_key.hash)
    with spanner_rpc_deadline(time.monotonic() + 2):
        outbox = spanner_settle_outbox()
        row = outbox.get(aid, kind)
        if row is not None and row.async_version != 1:
            row = None
        if row is not None and row.workspace_id != principal.workspace.id:
            row = None
        # A marked row's settle has no intent, also once its settles are asked no
        # more of the lease: only the row tells of one that is not there. It is read
        # for every status, whoever asks, as the answer tells how many reads it took,
        # and for one that is not the asker's it is the one for a settlement that
        # nobody has.
        try:
            auth = outbox.authorization(aid)
        except AuthorizationDataError as broken:
            theirs = broken.owner == asker and (kind == "settle" or row is not None)
            raise (unreadable(broken) if theirs else missing) from broken
        if auth is None or (auth.workspace_id, auth.key_hash) != asker:
            raise missing
        if kind == "settle" and auth.lease_mark is not None:
            # A marked row's settle writes no intent, and one that an older
            # process left says nothing of what the lease decided.
            row = None
        elif row is None:
            raise missing
        if row is not None:
            view = settlement(row, _auth=auth)
            view.update(created_at=row.created_at, updated_at=row.updated_at, terminal_at=row.terminal_at)
        else:
            view = _marked_settlement(auth, settings)
        return {"data": {"trusted_router_settlement": view}}


def _marked_settlement(auth: GatewayAuthorization, settings: Settings) -> dict[str, Any]:
    """A marked row's settle, by the row once the lease's auditor has written it,
    and by the lease until then (docs/design/fast-admission-terminals.md section
    4.6). Its cost while it is pending, and its end until it is written, are not
    known here."""
    from trusted_router.routes.internal.gateway import _fastpath_front_door
    from trusted_router.services import fastpath_marked

    ended = _ended(auth)
    auth = fastpath_marked.as_decided(_fastpath_front_door(settings), auth)
    view = settlement(SettleOutboxRow(
        authorization_id=auth.id, intent_kind="settle", settle_origin="typed", actual_cost_micro=0), _auth=auth)
    if not auth.settled:
        view["cost_microdollars"] = None
    view.update(created_at=auth.created_at, updated_at=ended, terminal_at=ended)
    return view


def _ended(auth: GatewayAuthorization) -> str | None:
    """When a marked row's settle ended, by its generation, which says it of a settle
    that won alone: a reap's has no time, and a refund's is of a settle that came
    after. The row says how it ended, so whatever keeps its generation from being
    read, or one that is not the row's, leaves only this unknown."""
    from trusted_router.services import fastpath_settle

    if auth.finalization_outcome != "settled" or auth.finalized_generation_id is None:
        return None
    try:
        generation = STORE.get_generation(auth.finalized_generation_id)
    except Exception as broken:  # noqa: BLE001 - as above; what its payload says is not logged
        logger.error("generation %s cannot be read: %s", auth.finalized_generation_id, type(broken).__name__)
        return None
    if generation is None or type(generation.elapsed_milliseconds) not in (int, type(None)) or (
        generation.id, generation.workspace_id, generation.key_hash
    ) != (auth.finalized_generation_id, auth.workspace_id, auth.key_hash):
        return None
    return fastpath_settle.finished_at(auth, generation)


def register_settlement_routes(router: APIRouter) -> None:
    @router.get("/settlements/{settlement_id}")
    async def get_settlement(
        settlement_id: str, principal: InferencePrincipal, settings: SettingsDep,
    ) -> dict[str, Any]:
        with _scope():
            return await run_in_threadpool(status, settlement_id, principal, settings)
