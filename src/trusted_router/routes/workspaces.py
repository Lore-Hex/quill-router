from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from trusted_router.auth import ManagementPrincipal, Principal, SettingsDep
from trusted_router.errors import api_error
from trusted_router.routes.helpers import json_body
from trusted_router.serialization import member_shape, workspace_shape
from trusted_router.signup_gate import (
    is_disposable_email,
    require_new_account_creation,
    require_non_disposable_email,
)
from trusted_router.storage import STORE
from trusted_router.types import ErrorType

MAX_WORKSPACE_MEMBER_MUTATIONS = 100
MAX_WORKSPACE_MEMBER_IDENTIFIER_LENGTH = 320
# Shared with the console rename form so both paths enforce one limit.
MAX_WORKSPACE_NAME = 120


def register_workspace_routes(router: APIRouter) -> None:
    @router.get(
        "/workspaces",
        summary="List workspaces",
        description="List workspaces accessible to the authenticated user, or the current workspace for a management API key.",
    )
    def workspaces(principal: ManagementPrincipal) -> dict[str, list[dict[str, Any]]]:
        if principal.user:
            items = STORE.list_workspaces_for_user(principal.user.id)
        else:
            items = [principal.workspace]
        return {"data": [workspace_shape(w) for w in items]}

    @router.post(
        "/workspaces",
        summary="Create a workspace",
        description="Create a workspace for the authenticated user. Requires user authentication; a management API key without a user cannot create a workspace. The name defaults to Workspace when absent or empty.",
        openapi_extra={'requestBody': {'required': True, 'content': {'application/json': {'schema': {'type': 'object', 'properties': {'name': {'type': 'string', 'default': 'Workspace'}}}}}}},
    )
    async def create_workspace(request: Request, principal: ManagementPrincipal) -> JSONResponse:
        if principal.user is None:
            raise api_error(403, "User auth is required to create workspaces", ErrorType.FORBIDDEN)
        body = await json_body(request)
        raw_name = body.get("name")
        name = "Workspace" if raw_name is None or raw_name == "" else _workspace_name(raw_name)
        workspace = await run_in_threadpool(
            STORE.create_workspace,
            principal.user.id,
            name,
            # Starter credit belongs to the account's first workspace only.
            trial_credit_microdollars=0,
        )
        return JSONResponse({"data": workspace_shape(workspace)}, status_code=201)

    @router.get(
        "/workspaces/{id}",
        summary="Get a workspace",
        description="Return a workspace the authenticated principal can manage.",
    )
    def get_workspace(id: str, principal: ManagementPrincipal) -> dict[str, Any]:  # noqa: A002
        workspace = _require_managed_workspace(id, principal)
        return {"data": workspace_shape(workspace)}

    @router.patch(
        "/workspaces/{id}",
        summary="Update a workspace",
        description="Update the name of a managed workspace. Prompt/output content storage cannot be enabled.",
        openapi_extra={'requestBody': {'required': True, 'content': {'application/json': {'schema': {'type': 'object', 'properties': {'name': {'type': 'string'}, 'content_storage_enabled': {'type': 'boolean', 'enum': [False]}}}}}}},
    )
    async def patch_workspace(
        id: str,  # noqa: A002
        request: Request,
        principal: ManagementPrincipal,
    ) -> dict[str, Any]:
        workspace = await run_in_threadpool(_require_managed_workspace, id, principal)
        body = await json_body(request)
        if body.get("content_storage_enabled"):
            raise api_error(
                400,
                "Prompt/output content storage is disabled",
                ErrorType.CONTENT_STORAGE_DISABLED,
            )
        if "name" in body:
            updated = await run_in_threadpool(
                STORE.update_workspace, workspace.id, name=_workspace_name(body["name"])
            )
            if updated is None:
                raise api_error(404, "Resource not found", ErrorType.NOT_FOUND)
            workspace = updated
        return {"data": workspace_shape(workspace)}

    @router.delete(
        "/workspaces/{id}",
        summary="Delete a workspace",
        description="Mark a managed workspace as deleted.",
    )
    def delete_workspace(id: str, principal: ManagementPrincipal) -> dict[str, Any]:  # noqa: A002
        workspace = _require_managed_workspace(id, principal)
        STORE.update_workspace(workspace.id, deleted=True)
        return {"data": {"deleted": True, "id": id}}

    @router.post(
        "/workspaces/{id}/members/add",
        summary="Add workspace members",
        description="Add members by email to a managed workspace. Requires a signed-in owner or admin; management API keys cannot add members. Supports member or admin roles and at most 100 identifiers.",
        openapi_extra={'requestBody': {'required': True, 'content': {'application/json': {'schema': {'type': 'object', 'properties': {'emails': {'type': 'array', 'maxItems': 100, 'items': {'type': 'string'}}, 'members': {'type': 'array', 'maxItems': 100, 'items': {'type': 'string'}, 'description': 'Alias for emails.'}, 'role': {'type': 'string', 'enum': ['member', 'admin'], 'default': 'member'}}}}}}},
    )
    async def add_workspace_members(
        id: str,  # noqa: A002
        request: Request,
        principal: ManagementPrincipal,
        settings: SettingsDep,
    ) -> dict[str, Any]:
        _require_user_for_membership(principal)
        body = await json_body(request)
        emails = body.get("emails") or body.get("members") or []
        if not isinstance(emails, list):
            raise api_error(400, "emails must be a list", ErrorType.BAD_REQUEST)
        normalized_emails = _bounded_unique_member_identifiers(
            emails,
            field_name="emails",
            normalize_case=True,
        )
        raw_role = body.get("role") or "member"
        if not isinstance(raw_role, str) or raw_role not in {"member", "admin"}:
            raise api_error(
                400,
                "role must be member or admin",
                ErrorType.BAD_REQUEST,
            )

        def add_members() -> dict[str, Any]:
            # Store reads and writes: worker thread, not the event loop.
            _require_managed_workspace(id, principal)
            # Re-adding the owner's address with another role would overwrite
            # the owner membership and lock the owner out of their workspace.
            owner_ids = _owner_user_ids(id)
            for email in normalized_emails:
                user = STORE.find_user_by_email(email)
                if user is not None and user.id in owner_ids:
                    raise api_error(
                        400,
                        "The workspace owner's membership cannot be changed",
                        ErrorType.BAD_REQUEST,
                    )
            # add_members intentionally creates a user record for an unknown email.
            # Preflight the whole batch so a closed gate cannot partially add the
            # existing members before discovering a new-account invite later.
            if not settings.new_signups_enabled and any(
                STORE.find_user_by_email(email) is None for email in normalized_emails
            ):
                require_new_account_creation(settings)
            # An invite creates an account for an unknown address, and that
            # address can then sign in as a returning user.
            for email in normalized_emails:
                if is_disposable_email(email) and STORE.find_user_by_email(email) is None:
                    require_non_disposable_email(email)
            members = STORE.add_members(
                id,
                normalized_emails,
                role=raw_role,
            )
            return {"data": [member_shape(m) for m in members]}

        return await run_in_threadpool(add_members)

    @router.post(
        "/workspaces/{id}/members/remove",
        summary="Remove workspace members",
        description="Remove members by user ID from a managed workspace. Requires a signed-in owner or admin; management API keys cannot remove members. Supports at most 100 identifiers.",
        openapi_extra={'requestBody': {'required': True, 'content': {'application/json': {'schema': {'type': 'object', 'properties': {'user_ids': {'type': 'array', 'maxItems': 100, 'items': {'type': 'string'}}, 'members': {'type': 'array', 'maxItems': 100, 'items': {'type': 'string'}, 'description': 'Alias for user_ids.'}}}}}}},
    )
    async def remove_workspace_members(
        id: str,  # noqa: A002
        request: Request,
        principal: ManagementPrincipal,
    ) -> dict[str, Any]:
        _require_user_for_membership(principal)
        body = await json_body(request)
        user_ids = body.get("user_ids") or body.get("members") or []
        if not isinstance(user_ids, list):
            raise api_error(400, "user_ids must be a list", ErrorType.BAD_REQUEST)
        normalized_user_ids = _bounded_unique_member_identifiers(
            user_ids,
            field_name="user_ids",
            normalize_case=False,
        )

        def remove_members() -> None:
            _require_managed_workspace(id, principal)
            # Identifiers may be user ids or emails; resolve both before
            # deciding, so an admin cannot remove the owner by either form.
            owner_ids = _owner_user_ids(id)
            for identifier in normalized_user_ids:
                user = STORE.find_user_by_email(identifier) if "@" in identifier else None
                if identifier in owner_ids or (user is not None and user.id in owner_ids):
                    raise api_error(
                        400,
                        "The workspace owner cannot be removed",
                        ErrorType.BAD_REQUEST,
                    )
            STORE.remove_members(id, normalized_user_ids)

        await run_in_threadpool(remove_members)
        return {"data": {"removed": len(normalized_user_ids)}}

    @router.get(
        "/organization/members",
        summary="List workspace members",
        description="List members of the current authenticated workspace.",
    )
    def organization_members(principal: ManagementPrincipal) -> dict[str, list[dict[str, Any]]]:
        return {"data": [member_shape(m) for m in STORE.list_members(principal.workspace.id)]}


def _workspace_name(value: object) -> str:
    """Validate a workspace name from an API body.

    The value is stored and shown in the console switcher and OAuth consent
    page, so it must be a real, bounded string, not any JSON value coerced
    with str().
    """
    if not isinstance(value, str):
        raise api_error(400, "name must be a string", ErrorType.BAD_REQUEST)
    cleaned = value.strip()
    if not cleaned:
        raise api_error(400, "name must not be blank", ErrorType.BAD_REQUEST)
    if len(cleaned) > MAX_WORKSPACE_NAME:
        raise api_error(
            400,
            f"name may be at most {MAX_WORKSPACE_NAME} characters",
            ErrorType.BAD_REQUEST,
        )
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise api_error(400, "name must not contain control characters", ErrorType.BAD_REQUEST)
    return cleaned


def _require_user_for_membership(principal: Principal) -> None:
    """Membership changes need a signed-in person, not a management key.

    A management key is a workspace credential. Letting it add members would
    let anyone holding a leaked key grant a mailbox they control lasting
    dashboard access that survives revoking the key.
    """
    if principal.user is None:
        raise api_error(
            403,
            "Membership changes require a signed-in workspace owner or admin; "
            "management API keys cannot add or remove members",
            ErrorType.FORBIDDEN,
        )


def _owner_user_ids(workspace_id: str) -> set[str]:
    return {m.user_id for m in STORE.list_members(workspace_id) if m.role == "owner"}


def _require_managed_workspace(workspace_id: str, principal: Principal) -> Any:
    workspace = STORE.get_workspace(workspace_id)
    if workspace is None:
        raise api_error(404, "Resource not found", ErrorType.NOT_FOUND)
    if not _principal_can_manage_workspace(principal, workspace_id):
        raise api_error(403, "Forbidden", ErrorType.FORBIDDEN)
    return workspace


def _principal_can_manage_workspace(principal: Principal, workspace_id: str) -> bool:
    if principal.user is None:
        return principal.workspace.id == workspace_id
    return STORE.user_can_manage(principal.user.id, workspace_id)


def _bounded_unique_member_identifiers(
    values: list[object],
    *,
    field_name: str,
    normalize_case: bool,
) -> list[str]:
    """Validate and de-duplicate one bounded workspace membership mutation."""
    if len(values) > MAX_WORKSPACE_MEMBER_MUTATIONS:
        raise api_error(
            400,
            f"{field_name} may contain at most {MAX_WORKSPACE_MEMBER_MUTATIONS} items",
            ErrorType.BAD_REQUEST,
        )

    unique: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            raise api_error(
                400,
                f"{field_name} entries must be strings",
                ErrorType.BAD_REQUEST,
            )
        normalized = value.strip()
        if normalize_case:
            normalized = normalized.lower()
        if not normalized or len(normalized) > MAX_WORKSPACE_MEMBER_IDENTIFIER_LENGTH:
            raise api_error(
                400,
                (
                    f"{field_name} entries must be between 1 and "
                    f"{MAX_WORKSPACE_MEMBER_IDENTIFIER_LENGTH} characters"
                ),
                ErrorType.BAD_REQUEST,
            )
        identity = normalized.casefold()
        if identity in seen:
            continue
        seen.add(identity)
        unique.append(normalized)
    return unique
