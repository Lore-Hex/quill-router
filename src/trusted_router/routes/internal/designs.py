"""Metadata only. Prompts, HTML, assets and the Juice credential stay in the gateway."""

from dataclasses import asdict
from typing import Annotated, Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from trusted_router.auth import SettingsDep, is_api_key_expired
from trusted_router.config import Settings
from trusted_router.design_jobs import DesignJob
from trusted_router.domains import request_control_origin
from trusted_router.errors import api_error
from trusted_router.low_cost import low_cost_scope_error
from trusted_router.routes.internal._shared import require_internal_gateway
from trusted_router.routes.internal.gateway import _assert_gateway_key_scope
from trusted_router.scopes import batch_marked, low_cost_only
from trusted_router.storage import STORE
from trusted_router.storage_models import ApiKey
from trusted_router.types import ErrorType


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Key(_Input):
    api_key_lookup_hash: str = Field(min_length=1, max_length=128)


class _Prepare(_Key):
    authorization_id: str = Field(min_length=1, max_length=128)


_Counter = Annotated[int, Field(ge=0, le=2**53 - 1)]


class _Counts(_Input):
    prompt_tokens: _Counter | None = None
    completion_tokens: _Counter | None = None
    images_generated: _Counter | None = None


class _Receipt(_Input):
    id: str = Field(pattern=r"^gen_[A-Za-z0-9_-]{1,128}$")
    object: str = Field(max_length=32)
    external_reference: str = Field(max_length=128)
    client_user_id: str = Field(max_length=128)
    model: str = Field(max_length=64)
    status: str = Field(max_length=32)
    usage: _Counts | None = None


def _key(
    body: _Key,
    *,
    request: Request | None = None,
    settings: Settings | None = None,
    existing_job: bool = False,
) -> ApiKey:
    key = STORE.get_key_by_lookup_hash(body.api_key_lookup_hash)
    if key is None or key.lookup_hash != body.api_key_lookup_hash or key.disabled or is_api_key_expired(key.expires_at):
        raise api_error(401, "Invalid API key", ErrorType.INVALID_API_KEY)
    _assert_gateway_key_scope(key)
    if low_cost_only(key):
        origin = (
            request_control_origin(request, settings)
            if request is not None and settings is not None
            else None
        )
        raise low_cost_scope_error(control_origin=origin)
    workspace = (
        STORE.get_workspace_for_owner_check(key.workspace_id)
        if existing_job else STORE.get_workspace(key.workspace_id)
    )
    if workspace is None or workspace.id != key.workspace_id or batch_marked(workspace):
        raise api_error(403, "Workspace is unavailable", ErrorType.FORBIDDEN)
    return key


def _ledger_status(job: DesignJob) -> DesignJob:
    if job.status not in {"settle_due", "refund_due"}:
        return job
    auth = STORE.get_gateway_authorization(job.authorization_id)
    if auth and auth.settled:
        try:
            return STORE.design_purchases().finalize(job, auth)
        except ValueError as exc:
            raise api_error(409, "Design ledger result not confirmed", ErrorType.CONFLICT) from exc
    return job


def register(router: APIRouter) -> None:
    @router.post("/internal/gateway/designs/prepare")
    def prepare(request: Request, body: _Prepare, settings: SettingsDep) -> dict[str, Any]:
        require_internal_gateway(request, settings)
        key = _key(body, request=request, settings=settings)
        auth = STORE.get_gateway_authorization(body.authorization_id)
        if not auth or (auth.workspace_id, auth.key_hash) != (key.workspace_id, key.hash):
            raise api_error(404, "Design authorization not found", ErrorType.NOT_FOUND)
        try:
            job, created = STORE.design_purchases().prepare(auth)
        except ValueError as exc:
            raise api_error(409, "Invalid design authorization", ErrorType.CONFLICT) from exc
        return {"data": {**asdict(_ledger_status(job)), "created": created}}

    @router.post("/internal/gateway/designs/claim")
    def claim(request: Request, settings: SettingsDep) -> dict[str, Any]:
        require_internal_gateway(request, settings)
        return {"data": [asdict(_ledger_status(j)) for j in STORE.design_purchases().claim()]}

    @router.post("/internal/gateway/designs/{job_id}/lookup")
    def lookup(job_id: str, request: Request, body: _Key, settings: SettingsDep) -> dict[str, Any]:
        require_internal_gateway(request, settings)
        key = _key(body, request=request, settings=settings, existing_job=True)
        job = STORE.design_purchases().owned(job_id, key.workspace_id, key.hash)
        if not job:
            raise api_error(404, "Design not found", ErrorType.NOT_FOUND)
        return {"data": asdict(_ledger_status(job))}

    @router.post("/internal/gateway/designs/{job_id}/receipt")
    def record(job_id: str, request: Request, body: _Receipt, settings: SettingsDep) -> dict[str, Any]:
        require_internal_gateway(request, settings)
        jobs = STORE.design_purchases()
        job = jobs.get(job_id)
        if not job:
            raise api_error(404, "Design not found", ErrorType.NOT_FOUND)
        try:
            observed = jobs.observe(job, body.model_dump())
        except ValueError as exc:
            raise api_error(409, "Unconfirmed Juice receipt", ErrorType.CONFLICT) from exc
        return {"data": asdict(_ledger_status(observed))}

    @router.post("/internal/gateway/designs/{job_id}/rejected")
    def rejected(job_id: str, request: Request, settings: SettingsDep) -> dict[str, Any]:
        require_internal_gateway(request, settings)
        jobs = STORE.design_purchases()
        job = jobs.get(job_id)
        if not job:
            raise api_error(404, "Design not found", ErrorType.NOT_FOUND)
        try:
            job = jobs.rejected(job)
        except ValueError as exc:
            raise api_error(
                409, "Design not awaiting initial submission", ErrorType.CONFLICT
            ) from exc
        return {"data": asdict(job)}
