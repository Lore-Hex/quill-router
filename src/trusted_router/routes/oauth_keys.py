from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import re
import secrets
from dataclasses import replace
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from trusted_router.auth import (
    ManagementPrincipal,
    Principal,
    SettingsDep,
    principal_from_request,
)
from trusted_router.billing_policy import WALLET_ONLY_STABLECOIN_MESSAGE, is_wallet_only_principal
from trusted_router.config import Settings
from trusted_router.domains import request_control_origin
from trusted_router.errors import api_error, assert_workspace_billing_active
from trusted_router.money import (
    dollars_to_microdollars,
    format_money_display,
    microdollars_to_decimal,
)
from trusted_router.oauth_app_policy import oauth_app_can_authorize, oauth_app_owner_is_blocked
from trusted_router.request_limits import (
    UNTRUSTED_LOAD_BALANCER_SUBJECT,
    normalized_client_identity,
)
from trusted_router.routes.helpers import enforce_rate_limit, json_body
from trusted_router.schemas import CheckoutRequest
from trusted_router.scopes import (
    DEFAULT_DELEGATED_SCOPES,
    KNOWN_SCOPES,
    SCOPE_INFERENCE,
    SCOPE_PROFILE,
)
from trusted_router.serialization import key_shape
from trusted_router.services.stripe_billing import create_checkout_session
from trusted_router.storage import (
    STORE,
    ApiKey,
    ConsentRequest,
    OAuthApp,
    OAuthAuthorizationCode,
    User,
)
from trusted_router.typed_balance import live_credit_summary
from trusted_router.types import ErrorType
from trusted_router.url_validation import parse_url
from trusted_router.verification import enriched_identity_payload, identity_payload
from trusted_router.views import render_template

PKCE_METHODS = {"S256"}
OAUTH_CONFORMANT_PKCE_METHODS = {"S256"}
OAUTH_AUTHORIZATION_ENDPOINT_PATH = "/auth"
OAUTH_KEY_EXCHANGE_ENDPOINT_PATH = "/auth/keys"
AGENT_AUTH_ENDPOINT_PATH = "/auth/agent"
AGENT_DONE_ENDPOINT_PATH = "/auth/agent/done"
AGENT_CODE_PREFIX = "agent_pkce-"
AGENT_APPROVAL_TTL_SECONDS = 3600
AGENT_DEFAULT_NAME = "Your coding agent"
AGENT_NAME_MAX_LENGTH = 60
AGENT_KEY_LIMIT_TEXT = "0.03"
# All the key may do is run models: no profile and no balance.
AGENT_KEY_SCOPES = [SCOPE_INFERENCE]
# One model with one low price. A router model such as trustedrouter/cheap is estimated at its
# dearest route, which is too much for this key with an ordinary coding prompt.
AGENT_STARTER_MODEL = "anthropic/claude-haiku-5.5"
# Keep @latest: without it npx runs the command of an older SDK in the project, which may have no login.
AGENT_SIGNUP_COMMAND = "npx -y trustedrouter@latest login"
AGENT_LOAD_KEY_COMMAND = """export TRUSTEDROUTER_API_KEY="$(sed -n 's/^TRUSTEDROUTER_API_KEY=//p' .env .env.local 2>/dev/null | tail -n 1)\""""
RESET_INTERVALS = {"daily", "weekly", "monthly"}
OAUTH_FUNDING_AMOUNTS = {"5", "20", "100"}
OAUTH_DEFAULT_FUNDING_AMOUNT = "20"
OAUTH_DEFAULT_KEY_LIMIT = "20"
OAUTH_TOKEN_RATE_LIMIT = 30
_AUTH_KEYS_RESPONSES: dict[int | str, dict[str, Any]] = {
    202: {
        "description": "Approval is still pending for an agent code_verifier poll.",
        "content": {
            "application/json": {
                "schema": {
                    "type": "object",
                    "properties": {
                        "status": {"type": "string", "enum": ["pending"]},
                    },
                    "required": ["status"],
                },
                "example": {"status": "pending"},
            }
        },
    }
}
CODE_VERIFIER_RE = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
# 32 bytes as unpadded base64url: the last character carries four bits, so only these 16 end one.
CODE_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]$")
NATIVE_CALLBACK_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]{1,63}$")
UNSAFE_CALLBACK_SCHEMES = {"data", "file", "javascript"}
OAUTH_AUTHORIZATION_FIELDS = (
    "client_id",
    "callback_url",
    "code_challenge",
    "code_challenge_method",
    "key_label",
    "limit",
    "usage_limit_type",
    "expires_at",
    "spawn_agent",
    "spawn_cloud",
)


def _require_exchange_workspace(workspace_id: str) -> None:
    workspace = STORE.get_workspace(workspace_id)
    if workspace is None or workspace.id != workspace_id:
        raise api_error(403, "Workspace is unavailable", ErrorType.FORBIDDEN)
    assert_workspace_billing_active(workspace)


def register_oauth_key_routes(router: APIRouter) -> None:

    @router.get(OAUTH_AUTHORIZATION_ENDPOINT_PATH)
    def oauth_authorize_page(request: Request, settings: SettingsDep) -> Response:
        if request.query_params.get("consent"):
            return _resume_consent(request, settings)
        params = _oauth_params_from_query(request)
        oauth_app = _registered_oauth_app(params)
        try:
            principal = principal_from_request(request, settings)
        except HTTPException as exc:
            if exc.status_code != 401:
                raise
            return HTMLResponse(
                _signin_html(request, settings, params, oauth_app=oauth_app),
                status_code=401,
            )
        if not principal.is_management:
            raise api_error(403, "Only management users can delegate credits", ErrorType.FORBIDDEN)
        _deny_scoped_delegator(principal)
        consent = _create_consent(params, principal, settings, oauth_app=oauth_app)
        return HTMLResponse(_consent_html_for_record(consent, principal.workspace.name, oauth_app))

    @router.get(AGENT_AUTH_ENDPOINT_PATH, include_in_schema=False)
    def agent_authorize_page(request: Request, settings: SettingsDep) -> Response:
        params = _agent_params_from_query(request, settings)
        try:
            principal = principal_from_request(request, settings)
        except HTTPException as exc:
            if exc.status_code != 401:
                raise
            return HTMLResponse(
                _signin_html(request, settings, params, oauth_app=None, agent_mode=True),
                status_code=401,
                headers={"Cache-Control": "no-store"},
            )
        if principal.user is not None and principal.user.disabled:
            raise api_error(403, "This account is closed.", ErrorType.FORBIDDEN)
        if not principal.is_management:
            raise api_error(403, "Only management users can delegate credits", ErrorType.FORBIDDEN)
        _deny_scoped_delegator(principal)
        consent = _create_consent(params, principal, settings, oauth_app=None)
        return HTMLResponse(
            _consent_html_for_record(consent, principal.workspace.name, None),
            headers={"Cache-Control": "no-store"},
        )

    @router.get(AGENT_DONE_ENDPOINT_PATH, include_in_schema=False)
    def agent_authorize_done(request: Request) -> HTMLResponse:
        cancelled = bool(request.query_params.get("error") or request.query_params.get("cancelled"))
        return HTMLResponse(
            render_template(
                "auth/agent_done.html",
                page_title="Cancelled" if cancelled else "Done",
                cancelled=cancelled,
            ),
            headers={"Cache-Control": "no-store"},
        )

    @router.get("/oauth/authorize")
    def oauth_authorize(request: Request, settings: SettingsDep) -> Response:
        params, app, error = _conformant_authorize_params(request)
        if error is not None:
            return error
        try:
            principal = principal_from_request(request, settings)
        except HTTPException as exc:
            if exc.status_code != 401:
                raise
            return HTMLResponse(_signin_html(request, settings, params, oauth_app=app), status_code=401)
        if not principal.is_management:
            raise api_error(403, "Only management users can delegate credits", ErrorType.FORBIDDEN)
        _deny_scoped_delegator(principal)
        consent = _create_consent(params, principal, settings, oauth_app=app, rfc_conformant=True)
        return HTMLResponse(_consent_html_for_record(consent, principal.workspace.name, app))

    @router.post("/auth/fund")
    async def oauth_authorize_fund(request: Request, settings: SettingsDep) -> Response:
        form = dict(await request.form())

        # Session lookup, consent read, and Stripe checkout are synchronous IO:
        # run them on a worker thread, not the shared event loop.
        def fund() -> Response:
            try:
                principal = principal_from_request(request, settings)
            except HTTPException as exc:
                if exc.status_code != 401:
                    raise
                raise api_error(401, "Sign in is required", ErrorType.UNAUTHORIZED) from exc
            if not principal.is_management:
                raise api_error(403, "Only management users can fund credits", ErrorType.FORBIDDEN)
            _deny_scoped_delegator(principal)
            # This form only opens card checkout. Apply the payment-method
            # policy of /v1/billing/checkout and the console: a wallet-only
            # account funds with stablecoin, so card is refused the same way.
            if is_wallet_only_principal(principal):
                raise api_error(403, WALLET_ONLY_STABLECOIN_MESSAGE, ErrorType.FORBIDDEN)
            consent = _owned_consent(str(form.get("consent") or ""), principal)

            amount = str(form.get("fund_amount") or "")
            if amount not in OAUTH_FUNDING_AMOUNTS:
                raise api_error(400, "fund_amount must be 5, 20, or 100", ErrorType.BAD_REQUEST)
            origin = request_control_origin(request, settings)
            try:
                body = CheckoutRequest(
                    amount=amount,
                    workspace_id=principal.workspace.id,
                    payment_method="card",
                    success_url=_consent_return_url(origin, consent.id, checkout="success"),
                    cancel_url=_consent_return_url(origin, consent.id, checkout="cancel"),
                )
            except ValidationError as exc:
                raise api_error(400, "Invalid checkout request", ErrorType.BAD_REQUEST) from exc
            credit = STORE.get_credit_account(principal.workspace.id)
            data = create_checkout_session(
                body=body,
                workspace_id=principal.workspace.id,
                initiating_user_id=_principal_user_id(principal),
                customer_email=(
                    principal.user.email
                    if principal.user and principal.user.email and "@" in principal.user.email
                    else None
                ),
                customer_id=credit.stripe_customer_id if credit else None,
                settings=settings,
            )
            if str(data.get("mode") or "").startswith("mock"):
                return RedirectResponse(
                    url=_consent_return_url(origin, consent.id, checkout="mock"),
                    status_code=303,
                )
            return RedirectResponse(url=str(data["url"]), status_code=303)

        return await run_in_threadpool(fund)

    @router.post("/auth/approve")
    async def oauth_authorize_approve(request: Request, settings: SettingsDep) -> Response:
        form = dict(await request.form())

        # Session lookup and the consent/code writes are synchronous Store IO.
        def approve() -> Response:
            try:
                principal = principal_from_request(request, settings)
            except HTTPException as exc:
                if exc.status_code != 401:
                    raise
                raise api_error(401, "Sign in is required", ErrorType.UNAUTHORIZED) from exc
            if principal.user is not None and principal.user.disabled:
                raise api_error(403, "This account is closed.", ErrorType.FORBIDDEN)
            if not principal.is_management:
                raise api_error(403, "Only management users can delegate credits", ErrorType.FORBIDDEN)
            _deny_scoped_delegator(principal)
            consent = _owned_consent(str(form.get("consent") or ""), principal)
            if not hmac.compare_digest(str(form.get("csrf_token") or ""), consent.csrf_token):
                raise api_error(403, "Invalid consent CSRF token", ErrorType.FORBIDDEN)
            chosen = str(form.get("monthly_budget") or "20")
            if consent.client_app_id and chosen not in {"5", "20", "100", "none"}:
                raise api_error(400, "Invalid monthly budget", ErrorType.BAD_REQUEST)
            posted_limit_present = "limit" in form
            posted_limit = (
                _limit_microdollars(
                    form.get("limit"),
                    maximum_microdollars=CONSENT_FORM_LIMIT_MAX_DOLLARS * 1_000_000,
                )
                if posted_limit_present
                else None
            )
            agent_consent = _is_agent_consent(consent)
            if agent_consent and posted_limit_present and posted_limit is None:
                # An empty limit means "no limit" on the ordinary page; this key always has one.
                raise api_error(400, "limit is required", ErrorType.BAD_REQUEST)
            posted_reset_present = "usage_limit_type" in form
            posted_reset = _limit_reset(form.get("usage_limit_type")) if posted_reset_present else None
            consumed = STORE.consume_consent_request(
                consent.id,
                user_id=str(_principal_user_id(principal) or ""),
                workspace_id=principal.workspace.id,
                csrf_token=str(form.get("csrf_token") or ""),
            )
            if consumed is None:
                raise api_error(400, "Consent request is expired or already used", ErrorType.BAD_REQUEST)
            limit_microdollars = consumed.limit_microdollars
            limit_reset = consumed.limit_reset
            if consumed.client_app_id:
                limit_microdollars = None if chosen == "none" else dollars_to_microdollars(chosen)
                limit_reset = None if chosen == "none" else "monthly"
            else:
                # The legacy consent page renders "Maximum spend (USD)" and "Limit
                # resets" as editable fields, but only the app's query-suggested
                # limit ever reached the key: the posted values were discarded, so
                # an app that suggested nothing (the Cowork desktop flow) minted an
                # UNCAPPED key while the page showed a $20 maximum, and a user who
                # edited a suggested limit was silently overridden. Honor what the
                # form actually posted (validated above, before the consent was
                # consumed); absent fields keep the consent's stored values so
                # programmatic approvals are unchanged.
                if posted_limit_present:
                    limit_microdollars = posted_limit
                if agent_consent:
                    limit_reset = None
                elif posted_reset_present:
                    limit_reset = posted_reset
            approved_consent = replace(
                consumed,
                limit_microdollars=limit_microdollars,
                limit_reset=limit_reset,
            )
            raw_code, code = _create_code_from_consent(
                approved_consent, settings, agent_consent=agent_consent
            )
            if agent_consent:
                redirect_url = AGENT_DONE_ENDPOINT_PATH
            else:
                redirect_url = (
                    _conformant_callback_with_code(
                        code.callback_url, raw_code, state=approved_consent.state
                    )
                    if approved_consent.rfc_conformant
                    else _callback_with_code(
                        code.callback_url, raw_code, code.user_id, state=approved_consent.state
                    )
                )
            return RedirectResponse(
                url=redirect_url,
                status_code=302,
                headers={"Cache-Control": "no-store"},
            )

        return await run_in_threadpool(approve)

    @router.post("/auth/keys/code")
    async def auth_keys_code(
        request: Request,
        principal: ManagementPrincipal,
        settings: SettingsDep,
    ) -> JSONResponse:
        params = await _oauth_params_from_json(request)

        def issue() -> JSONResponse:
            _require_programmatic_app_ownership(params, principal)
            raw_code, code = _create_code(params, principal, settings)
            return JSONResponse(
                {
                    "data": {
                        "id": raw_code,
                        "app_id": code.app_id,
                        "created_at": code.created_at,
                    }
                }
            )

        return await run_in_threadpool(issue)

    @router.post(OAUTH_KEY_EXCHANGE_ENDPOINT_PATH, responses=_AUTH_KEYS_RESPONSES)
    async def auth_keys(request: Request, settings: SettingsDep) -> JSONResponse:
        body = await json_body(request)
        has_code = "code" in body
        limited = _rate_limit_exchange(
            request,
            settings,
            rfc=False,
            # Agents ask again and again while they wait; ordinary exchanges ask once.
            polling=not has_code,
        )
        if limited is not None:
            return limited
        agent_exchange = not has_code and "code_verifier" in body
        if has_code:
            raw_code = str(body.get("code") or "")
            if not raw_code:
                raise api_error(400, "code is required", ErrorType.BAD_REQUEST)
            if raw_code.startswith(AGENT_CODE_PREFIX):
                raise api_error(
                    400,
                    "Agent approvals must be exchanged with code_verifier only",
                    ErrorType.BAD_REQUEST,
                )
            lookup_code = raw_code
        elif agent_exchange:
            verifier = _validate_agent_verifier(body)
            lookup_code = f"{AGENT_CODE_PREFIX}{_pkce_challenge(verifier)}"
        else:
            raise api_error(400, "code is required", ErrorType.BAD_REQUEST)

        def mint() -> tuple[OAuthAuthorizationCode, str, ApiKey, User | None] | None:
            # Code consumption, app/workspace reads, and key creation are
            # synchronous Store IO: worker thread, not the event loop.
            code = STORE.consume_oauth_authorization_code(lookup_code)
            if code is None:
                if agent_exchange:
                    return None
                raise api_error(403, "Invalid or expired authorization code", ErrorType.FORBIDDEN)
            _verify_pkce(code, body)
            if code.client_app_id:
                app = STORE.get_oauth_app(code.client_app_id)
                if not _oauth_app_is_available(app):
                    raise api_error(403, "OAuth app is unavailable", ErrorType.FORBIDDEN)
            # An operator may have blocked the person since they approved the app.
            user = STORE.get_user(code.user_id) if code.user_id else None
            if user is not None and user.disabled:
                raise api_error(403, "Invalid or expired authorization code", ErrorType.FORBIDDEN)
            # An approval waits longer than an ordinary code: whoever gave it must still manage the workspace.
            if agent_exchange and not STORE.user_can_manage(code.user_id or "", code.workspace_id):
                raise api_error(403, "Invalid or expired authorization code", ErrorType.FORBIDDEN)
            # Quiesce: a pre-pause OAuth code must not mint a key during pause.
            # If the workspace is paused at collection time, the approval is used
            # up (same as the ordinary flow) and the user approves the link again.
            _require_exchange_workspace(code.workspace_id)
            raw_key, key = STORE.create_api_key(
                workspace_id=code.workspace_id,
                name=code.key_label,
                creator_user_id=code.user_id,
                management=False,
                limit_microdollars=code.limit_microdollars,
                limit_reset=code.limit_reset,
                expires_at=code.expires_at,
                scopes=AGENT_KEY_SCOPES if agent_exchange else DEFAULT_DELEGATED_SCOPES,
                app_id=code.client_app_id,
            )
            # Return the signed-in user's identity alongside the key so the app
            # knows WHO signed in without a second /auth/userinfo round-trip
            # ("Sign in with TrustedRouter" = key + identity).
            return code, raw_key, key, user

        minted = await run_in_threadpool(mint)
        if minted is None:
            return JSONResponse(
                {"status": "pending"},
                status_code=202,
                headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
            )
        code, raw_key, key, user = minted
        payload: dict[str, Any] = {"key": raw_key}
        if not agent_exchange:
            # An agent's program gets the key and nothing about the account.
            payload["user_id"] = code.user_id
            payload["identity"] = await enriched_identity_payload(user, code.workspace_id)
            payload["data"] = key_shape(key)
        return JSONResponse(
            payload, headers={"Cache-Control": "no-store", "Pragma": "no-cache"}
        )

    @router.post("/oauth/token")
    async def oauth_token(request: Request, settings: SettingsDep) -> JSONResponse:
        limited = _rate_limit_exchange(request, settings, rfc=True)
        if limited is not None:
            return limited
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/x-www-form-urlencoded":
            return _oauth_error("invalid_request", "Content-Type must be application/x-www-form-urlencoded")
        form = dict(await request.form())
        if str(form.get("grant_type") or "") != "authorization_code":
            return _oauth_error("invalid_request", "grant_type must be authorization_code")
        required = ("code", "code_verifier", "client_id", "redirect_uri")
        if any(not form.get(field) for field in required):
            return _oauth_error("invalid_request", "code, code_verifier, client_id, and redirect_uri are required")
        verifier = str(form["code_verifier"])
        if not CODE_VERIFIER_RE.fullmatch(verifier):
            return _oauth_error("invalid_request", "code_verifier is not valid RFC 7636 syntax")
        if str(form["code"]).startswith(AGENT_CODE_PREFIX):
            return _oauth_error("invalid_grant", "Authorization code is invalid, expired, or already used")

        def mint() -> JSONResponse | tuple[OAuthAuthorizationCode, str, User | None]:
            # Synchronous Store IO: worker thread, not the event loop.
            code = STORE.consume_oauth_authorization_code(str(form["code"]))
            if code is None:
                return _oauth_error("invalid_grant", "Authorization code is invalid, expired, or already used")
            if code.client_app_id != str(form["client_id"]) or code.callback_url != str(form["redirect_uri"]):
                return _oauth_error("invalid_grant", "Authorization code binding does not match")
            if code.code_challenge_method != "S256" or not _pkce_matches(code, verifier):
                return _oauth_error("invalid_grant", "code_verifier does not match")
            app = STORE.get_oauth_app(code.client_app_id)
            if not _oauth_app_is_available(app):
                return _oauth_error("invalid_grant", "OAuth app is unavailable")
            user = STORE.get_user(code.user_id) if code.user_id else None
            if user is not None and user.disabled:
                return _oauth_error("invalid_grant", "Authorization code is invalid, expired, or already used")
            _require_exchange_workspace(code.workspace_id)
            raw_key, _key = STORE.create_api_key(
                workspace_id=code.workspace_id, name=code.key_label,
                creator_user_id=code.user_id, management=False,
                limit_microdollars=code.limit_microdollars, limit_reset=code.limit_reset,
                expires_at=code.expires_at, scopes=code.scopes, app_id=code.client_app_id,
            )
            return code, raw_key, user

        minted = await run_in_threadpool(mint)
        if isinstance(minted, JSONResponse):
            return minted
        code, raw_key, user = minted
        identity = identity_payload(user, code.workspace_id) or {"verification_level": "none"}
        metadata = {"verification_level": identity["verification_level"], "app_id": code.client_app_id, "workspace_id": code.workspace_id}
        if SCOPE_PROFILE in code.scopes:
            profile = await enriched_identity_payload(user, code.workspace_id) or {}
            if profile.get("company_affiliations"):
                metadata["company_affiliations"] = profile["company_affiliations"]
        return JSONResponse({"access_token": raw_key, "token_type": "bearer", "scope": " ".join(code.scopes), "trustedrouter": metadata}, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


def _create_code(
    params: dict[str, Any], principal: Any, settings: Settings
) -> tuple[str, OAuthAuthorizationCode]:
    callback_url = _validate_callback_url(str(params.get("callback_url") or ""))
    code_challenge = _optional_str(params.get("code_challenge"))
    code_challenge_method = _pkce_method(
        params.get("code_challenge_method"), has_challenge=bool(code_challenge)
    )
    limit_microdollars = _limit_microdollars(params.get("limit"))
    limit_reset = _limit_reset(params.get("usage_limit_type"))
    expires_at = _expires_at(params.get("expires_at"))
    key_label = _key_label(params.get("key_label"), callback_url)
    oauth_app = _registered_oauth_app(params)
    user_id = _principal_user_id(principal)
    return STORE.create_oauth_authorization_code(
        workspace_id=principal.workspace.id,
        user_id=user_id,
        callback_url=callback_url,
        key_label=key_label,
        ttl_seconds=settings.oauth_authorization_code_ttl_seconds,
        app_id=_app_id(callback_url),
        limit_microdollars=limit_microdollars,
        limit_reset=limit_reset,
        expires_at=expires_at,
        code_challenge=code_challenge,
        code_challenge_method=code_challenge_method,
        spawn_agent=_optional_str(params.get("spawn_agent")),
        spawn_cloud=_optional_str(params.get("spawn_cloud")),
        client_app_id=oauth_app.id if oauth_app is not None else "",
        scopes=DEFAULT_DELEGATED_SCOPES,
    )


def _create_code_from_consent(
    consent: ConsentRequest,
    settings: Settings,
    *,
    agent_consent: bool = False,
) -> tuple[str, OAuthAuthorizationCode]:
    if agent_consent and not consent.code_challenge:
        raise api_error(400, "code_challenge is required", ErrorType.BAD_REQUEST)
    # Approving the same link again replaces the earlier approval because the
    # command asks again when the response with the key was lost; a key is only
    # made when the holder of the verifier collects it.
    return STORE.create_oauth_authorization_code(
        workspace_id=consent.workspace_id,
        user_id=consent.user_id,
        callback_url=consent.callback_url,
        key_label=consent.key_label,
        ttl_seconds=(
            AGENT_APPROVAL_TTL_SECONDS
            if agent_consent
            else settings.oauth_authorization_code_ttl_seconds
        ),
        app_id=_app_id(consent.callback_url),
        limit_microdollars=consent.limit_microdollars,
        limit_reset=consent.limit_reset,
        expires_at=consent.expires_at,
        code_challenge=consent.code_challenge,
        code_challenge_method=consent.code_challenge_method,
        client_app_id=consent.client_app_id,
        scopes=consent.scopes,
        raw_code=(f"{AGENT_CODE_PREFIX}{consent.code_challenge}" if agent_consent else None),
    )


def _agent_params_from_query(request: Request, settings: Settings) -> dict[str, Any]:
    challenge = str(request.query_params.get("code_challenge") or "")
    if not CODE_CHALLENGE_RE.fullmatch(challenge):
        raise api_error(
            400,
            "code_challenge must be a 43-character base64url S256 challenge",
            ErrorType.BAD_REQUEST,
        )
    raw_name = request.query_params.get("name")
    if raw_name is None:
        agent_name = AGENT_DEFAULT_NAME
    else:
        if any(not ch.isprintable() for ch in raw_name):
            raise api_error(
                400, "name must contain only printable characters", ErrorType.BAD_REQUEST
            )
        cleaned = raw_name.strip()
        if len(cleaned) > AGENT_NAME_MAX_LENGTH:
            raise api_error(
                400,
                f"name must be at most {AGENT_NAME_MAX_LENGTH} characters",
                ErrorType.BAD_REQUEST,
            )
        agent_name = cleaned or AGENT_DEFAULT_NAME
    return {
        "callback_url": f"{request_control_origin(request, settings)}{AGENT_DONE_ENDPOINT_PATH}",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "key_label": agent_name,
        "limit": AGENT_KEY_LIMIT_TEXT,
        "usage_limit_type": "",
        "scopes": AGENT_KEY_SCOPES,
    }


def _is_agent_consent(consent: ConsentRequest | None) -> bool:
    return (
        consent is not None
        and not consent.client_app_id
        and not consent.rfc_conformant
        # An ordinary request that names our done page as its callback gets the default scopes.
        and consent.scopes == AGENT_KEY_SCOPES
        and urlsplit(consent.callback_url).path == AGENT_DONE_ENDPOINT_PATH
    )


def _validate_agent_verifier(body: dict[str, Any]) -> str:
    if body.get("code_challenge_method") not in (None, "", "S256"):
        raise api_error(400, "code_challenge_method must be S256", ErrorType.BAD_REQUEST)
    raw = body.get("code_verifier")
    if not isinstance(raw, str) or not raw:
        raise api_error(400, "code_verifier is required", ErrorType.BAD_REQUEST)
    try:
        raw.encode("ascii")
    except UnicodeEncodeError as exc:
        raise api_error(400, "code_verifier must be ASCII", ErrorType.BAD_REQUEST) from exc
    if not CODE_VERIFIER_RE.fullmatch(raw):
        raise api_error(
            400, "code_verifier must be 43-128 RFC 7636 characters", ErrorType.BAD_REQUEST
        )
    return raw


def _pkce_challenge(verifier: str) -> str:
    return (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .decode("ascii")
        .rstrip("=")
    )


async def _oauth_params_from_json(request: Request) -> dict[str, Any]:
    body = await json_body(request)
    _validate_code_request(body)
    return body


def _oauth_params_from_query(request: Request) -> dict[str, Any]:
    params = dict(request.query_params)
    _validate_code_request(params)
    return params


def _oauth_params_from_form(form: Any) -> dict[str, Any]:
    params = dict(form)
    _validate_code_request(params)
    return params


def _validate_code_request(params: dict[str, Any]) -> None:
    callback_url = _validate_callback_url(str(params.get("callback_url") or ""))
    method = _pkce_method(
        params.get("code_challenge_method"), has_challenge=bool(params.get("code_challenge"))
    )
    if _is_native_callback(callback_url) and method != "S256":
        raise api_error(
            400,
            "native callback_url requires PKCE S256",
            ErrorType.BAD_REQUEST,
        )
    _limit_microdollars(params.get("limit"))
    _limit_reset(params.get("usage_limit_type"))
    _expires_at(params.get("expires_at"))
    _key_label(params.get("key_label"), str(params.get("callback_url") or ""))
    _registered_oauth_app(params)


def _registered_oauth_app(params: dict[str, Any]) -> OAuthApp | None:
    client_id = _optional_str(params.get("client_id"))
    if client_id is None:
        return None
    app = STORE.get_oauth_app(client_id)
    owner = STORE.get_user(app.owner_user_id) if app is not None else None
    if app is None or app.suspended or oauth_app_owner_is_blocked(owner):
        raise api_error(400, "client_id is unknown or suspended", ErrorType.BAD_REQUEST)
    if not oauth_app_can_authorize(app, owner):
        raise api_error(
            403,
            "This app cannot be presented because its owner's verified name is "
            "unavailable; the owner must re-verify.",
            ErrorType.VERIFICATION_REQUIRED,
        )
    callback_url = _validate_callback_url(str(params.get("callback_url") or ""))
    if callback_url not in app.redirect_uris:
        raise api_error(
            400,
            "callback_url is not registered for client_id",
            ErrorType.BAD_REQUEST,
        )
    return app


def _oauth_app_is_available(app: OAuthApp | None) -> bool:
    if app is None:
        return False
    return oauth_app_can_authorize(app, STORE.get_user(app.owner_user_id))


def _require_programmatic_app_ownership(
    params: dict[str, Any], principal: Principal
) -> None:
    """Prevent management programs from forging another app's attribution."""
    client_id = _optional_str(params.get("client_id"))
    if client_id is None:
        return
    app = STORE.get_oauth_app(client_id)
    actor_user_id = (
        principal.user.id
        if principal.user is not None
        else (
            principal.api_key.creator_user_id
            if principal.api_key is not None
            else None
        )
    )
    if app is None or actor_user_id != app.owner_user_id:
        raise api_error(
            403,
            "Only the OAuth app owner can mint a code with this client_id",
            ErrorType.FORBIDDEN,
        )


def _validate_callback_url(callback_url: str) -> str:
    if not callback_url:
        raise api_error(400, "callback_url is required", ErrorType.BAD_REQUEST)
    parsed = parse_url(callback_url, check_port=False)
    if parsed is None or not parsed.hostname:
        raise api_error(400, "callback_url must be an https URL", ErrorType.BAD_REQUEST)
    localhost_callback = parsed.scheme == "http" and parsed.hostname in {
        "localhost",
        "127.0.0.1",
        "::1",
    }
    if parsed.username or parsed.password:
        raise api_error(400, "callback_url cannot contain credentials", ErrorType.BAD_REQUEST)
    native_callback = _is_native_callback(callback_url)
    if parsed.scheme != "https" and not localhost_callback and not native_callback:
        raise api_error(400, "callback_url must be an https URL", ErrorType.BAD_REQUEST)
    try:
        port = parsed.port
    except ValueError as exc:
        raise api_error(400, "callback_url has an invalid port", ErrorType.BAD_REQUEST) from exc
    if native_callback:
        if port is not None:
            raise api_error(400, "native callback_url cannot contain a port", ErrorType.BAD_REQUEST)
        return callback_url
    if localhost_callback:
        # RFC 8252 section 7.3: a native app's loopback redirect may use any
        # port, chosen when the app binds its listener (pi and other CLI agents
        # bind port 0). The listener is on the user's own machine.
        return callback_url
    if port not in {None, 443, 3000}:
        raise api_error(400, "callback_url port must be 443 or 3000", ErrorType.BAD_REQUEST)
    return callback_url


def _is_native_callback(callback_url: str) -> bool:
    scheme = urlsplit(callback_url).scheme.lower()
    return bool(
        scheme
        and scheme not in {"http", "https", *UNSAFE_CALLBACK_SCHEMES}
        and NATIVE_CALLBACK_SCHEME.fullmatch(scheme)
    )


def _pkce_method(raw: Any, *, has_challenge: bool) -> str:
    if not has_challenge:
        raise api_error(400, "code_challenge is required for PKCE S256", ErrorType.BAD_REQUEST)
    if raw in {None, ""}:
        return "S256"
    method = str(raw)
    if method not in PKCE_METHODS:
        raise api_error(400, "code_challenge_method must be S256", ErrorType.BAD_REQUEST)
    return method


#: The consent page prints this straight after a "$", so it is app-supplied
#: text on our own page. An app that sends microdollars (or anything else)
#: must not be able to render "$20000000/month" as if the user were agreeing
#: to it. Anything not a plain dollar amount within the same bound as the
#: limit input is dropped rather than shown.
SUGGESTED_BUDGET_MAX_DOLLARS = 10_000


#: Digits, optionally a decimal point and one or two more digits. Deliberately
#: stricter than Decimal, which accepts "1e1", "+25" and " 25 " -- all of which
#: would render on the consent page as a figure the app never plainly wrote.
_PLAIN_DOLLARS = re.compile(r"^(0|[1-9][0-9]{0,4})(\.[0-9]{1,2})?$")


def _suggested_monthly_budget(raw: Any) -> str:
    """Normalise an app's budget hint to dollars, or drop it."""
    if raw in {None, ""}:
        return ""
    text = str(raw)
    if not _PLAIN_DOLLARS.match(text):
        return ""
    whole, _, cents = text.partition(".")
    dollars = int(whole)
    if dollars == 0 and int(cents.ljust(2, "0") or 0) == 0:
        return ""
    if dollars > SUGGESTED_BUDGET_MAX_DOLLARS:
        return ""
    # Match the preset labels ($5, $20, $100) for whole dollars; pad cents so a
    # fractional hint reads as money, not "$25.5". The regex bounds the cents
    # to two digits, so there is no rounding to carry.
    return str(dollars) if not cents else f"{dollars}.{cents.ljust(2, '0')}"


#: Ceiling for a limit typed into the consent page, matching the maximum the
#: input advertises client-side. UI policy only -- the programmatic paths keep
#: their documented no-maximum contract, bounded solely by storage safety.
CONSENT_FORM_LIMIT_MAX_DOLLARS = 10_000

#: Storage-safety ceiling for every path: the largest microdollar value the
#: BIGINT/INT64 limit columns can hold. Decimal happily parses 1e400 into an
#: integer that previously approved, burned the consent, and then failed (or
#: 500d outright via decimal.Overflow) when the key was serialized.
LIMIT_MAX_STORABLE_MICRODOLLARS = 2**63 - 1


def _limit_microdollars(
    raw: Any,
    *,
    maximum_microdollars: int = LIMIT_MAX_STORABLE_MICRODOLLARS,
) -> int | None:
    if raw in {None, ""}:
        return None
    try:
        value = dollars_to_microdollars(raw)
    except (ValueError, ArithmeticError) as exc:
        raise api_error(400, "limit must be a dollar amount", ErrorType.BAD_REQUEST) from exc
    if value < 0:
        raise api_error(400, "limit must be non-negative", ErrorType.BAD_REQUEST)
    if value > maximum_microdollars:
        raise api_error(
            400,
            f"limit must be at most ${maximum_microdollars // 1_000_000}",
            ErrorType.BAD_REQUEST,
        )
    return value


def _limit_reset(raw: Any) -> str | None:
    if raw in {None, ""}:
        return None
    value = str(raw)
    if value not in RESET_INTERVALS:
        raise api_error(
            400, "usage_limit_type must be daily, weekly, or monthly", ErrorType.BAD_REQUEST
        )
    return value


def _expires_at(raw: Any) -> str | None:
    if raw in {None, ""}:
        return None
    value = str(raw)
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise api_error(
            400, "expires_at must be an ISO 8601 timestamp", ErrorType.BAD_REQUEST
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    if parsed <= dt.datetime.now(dt.UTC):
        raise api_error(400, "expires_at must be in the future", ErrorType.BAD_REQUEST)
    return value


def _key_label(raw: Any, callback_url: str) -> str:
    value = str(raw or "").strip()
    if not value:
        host = urlsplit(callback_url).hostname or "Delegated app"
        value = f"{host} delegated key"
    if len(value) > 100:
        raise api_error(400, "key_label must be at most 100 characters", ErrorType.BAD_REQUEST)
    return value


def _verify_pkce(code: OAuthAuthorizationCode, body: dict[str, Any]) -> None:
    # Also reject legacy codes/consents issued before S256 became mandatory.
    if not code.code_challenge or code.code_challenge_method != "S256":
        raise api_error(400, "Authorization code requires PKCE S256; authorize again", ErrorType.BAD_REQUEST)
    supplied_method = body.get("code_challenge_method")
    if supplied_method not in {None, ""} and str(supplied_method) != code.code_challenge_method:
        raise api_error(
            400, "code_challenge_method does not match authorization code", ErrorType.BAD_REQUEST
        )
    verifier = str(body.get("code_verifier") or "")
    if not verifier:
        raise api_error(400, "code_verifier is required", ErrorType.BAD_REQUEST)
    try:
        verifier.encode("ascii")
    except UnicodeEncodeError as exc:
        raise api_error(400, "code_verifier must be ASCII", ErrorType.BAD_REQUEST) from exc
    if not CODE_VERIFIER_RE.fullmatch(verifier):
        raise api_error(400, "code_verifier must be 43-128 RFC 7636 characters", ErrorType.BAD_REQUEST)
    if not _pkce_matches(code, verifier):
        raise api_error(403, "Invalid code_verifier", ErrorType.FORBIDDEN)


def _principal_user_id(principal: Any) -> str | None:
    if principal.user is not None:
        return principal.user.id
    if principal.api_key is not None and principal.api_key.creator_user_id:
        return principal.api_key.creator_user_id
    return principal.workspace.owner_user_id


def _app_id(callback_url: str) -> int:
    digest = hashlib.sha256(callback_url.encode("utf-8")).hexdigest()
    return int(digest[:8], 16)


def _callback_with_code(callback_url: str, raw_code: str, user_id: str | None, *, state: str = "") -> str:
    parsed = urlsplit(callback_url)
    query = parse_qsl(parsed.query, keep_blank_values=True)
    query.append(("code", raw_code))
    if user_id:
        query.append(("user_id", user_id))
    if state:
        query.append(("state", state))
    return urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment)
    )


def _conformant_callback_with_code(callback_url: str, raw_code: str, *, state: str = "") -> str:
    parsed = urlsplit(callback_url)
    query = [("code", raw_code)]
    if state:
        query.append(("state", state))
    return urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment)
    )


def _optional_str(raw: Any) -> str | None:
    if raw in {None, ""}:
        return None
    return str(raw)


def _deny_scoped_delegator(principal: Any) -> None:
    if principal.api_key is not None and principal.scopes:
        raise api_error(
            403,
            "A delegated API key cannot mint delegation codes",
            ErrorType.INSUFFICIENT_SCOPE,
        )


def _create_consent(
    params: dict[str, Any],
    principal: Any,
    settings: Settings,
    *,
    oauth_app: OAuthApp | None,
    rfc_conformant: bool = False,
) -> ConsentRequest:
    callback_url = _validate_callback_url(str(params.get("callback_url") or ""))
    suggested = _suggested_monthly_budget(params.get("suggested_monthly_budget"))
    # A list comes from our own code; a string is a query parameter, which names
    # no scopes on this path.
    scopes = params.get("scopes")
    consent = ConsentRequest(
        id=f"consent_{secrets.token_urlsafe(24)}",
        csrf_token=secrets.token_urlsafe(32),
        user_id=str(_principal_user_id(principal) or ""),
        workspace_id=principal.workspace.id,
        client_app_id=oauth_app.id if oauth_app else "",
        callback_url=callback_url,
        scopes=list(scopes if isinstance(scopes, list) and scopes else DEFAULT_DELEGATED_SCOPES),
        code_challenge=_optional_str(params.get("code_challenge")),
        code_challenge_method=_pkce_method(params.get("code_challenge_method"), has_challenge=bool(params.get("code_challenge"))),
        key_label=_key_label(params.get("key_label"), callback_url),
        limit_microdollars=(dollars_to_microdollars(OAUTH_DEFAULT_KEY_LIMIT) if oauth_app else _limit_microdollars(params.get("limit"))),
        limit_reset=("monthly" if oauth_app else _limit_reset(params.get("usage_limit_type"))),
        expires_at=_expires_at(params.get("expires_at")),
        state=str(params.get("state") or ""),
        rfc_conformant=rfc_conformant,
        suggested_monthly_budget=suggested,
        consent_expires_at=(dt.datetime.now(dt.UTC) + dt.timedelta(seconds=settings.oauth_authorization_code_ttl_seconds)).isoformat().replace("+00:00", "Z"),
    )
    return STORE.create_consent_request(consent)


def _owned_consent(consent_id: str, principal: Any) -> ConsentRequest:
    consent = STORE.get_consent_request(consent_id)
    if consent is None:
        raise api_error(400, "Consent request is invalid", ErrorType.BAD_REQUEST)
    if consent.user_id != str(_principal_user_id(principal) or "") or consent.workspace_id != principal.workspace.id:
        raise api_error(403, "Consent request belongs to another user", ErrorType.FORBIDDEN)
    if consent.consumed_at is not None or _consent_expired(consent):
        raise api_error(400, "Consent request is expired or already used", ErrorType.BAD_REQUEST)
    return consent


def _consent_expired(consent: ConsentRequest) -> bool:
    if not consent.consent_expires_at:
        return True
    return dt.datetime.fromisoformat(consent.consent_expires_at.replace("Z", "+00:00")) <= dt.datetime.now(dt.UTC)


def _resume_consent(request: Request, settings: Settings) -> Response:
    try:
        principal = principal_from_request(request, settings)
    except HTTPException as exc:
        if exc.status_code != 401:
            raise
        raise api_error(401, "Sign in is required", ErrorType.UNAUTHORIZED) from exc
    consent = _owned_consent(str(request.query_params.get("consent") or ""), principal)
    app = STORE.get_oauth_app(consent.client_app_id) if consent.client_app_id else None
    return HTMLResponse(_consent_html_for_record(consent, principal.workspace.name, app, checkout=str(request.query_params.get("checkout") or "")))


def _consent_html_for_record(consent: ConsentRequest, workspace_name: str, app: OAuthApp | None, *, checkout: str = "") -> str:
    params: dict[str, Any] = {
        "callback_url": consent.callback_url, "client_id": consent.client_app_id,
        "key_label": consent.key_label, "checkout": checkout,
        "limit": (microdollars_to_decimal(consent.limit_microdollars) if consent.limit_microdollars is not None else ""),
        "usage_limit_type": consent.limit_reset or "",
    }
    return _consent_html(params, workspace_name=workspace_name, workspace_id=consent.workspace_id, oauth_app=app, consent=consent)


def _conformant_authorize_params(request: Request) -> tuple[dict[str, Any], OAuthApp | None, Response | None]:
    raw = dict(request.query_params)
    client_id = str(raw.get("client_id") or "")
    redirect_uri = str(raw.get("redirect_uri") or "")
    app = STORE.get_oauth_app(client_id) if client_id else None
    if app is None or not _oauth_app_is_available(app):
        return {}, None, _oauth_error("invalid_request", "client_id is unknown or suspended")
    if not redirect_uri or redirect_uri not in app.redirect_uris:
        return {}, None, _oauth_error("invalid_request", "redirect_uri is not registered")
    state = str(raw.get("state") or "")
    def redirected(error: str, description: str) -> tuple[dict[str, Any], OAuthApp | None, Response]:
        return {}, app, RedirectResponse(_oauth_error_redirect(redirect_uri, error, description, state), status_code=302)
    if raw.get("response_type") != "code":
        return redirected("unsupported_response_type", "response_type must be code")
    requested = str(raw.get("scope") or " ").split() if "scope" in raw else list(DEFAULT_DELEGATED_SCOPES)
    if not requested or set(requested) - KNOWN_SCOPES:
        return redirected("invalid_scope", "scope contains an unknown value")
    if not raw.get("code_challenge"):
        return redirected("invalid_request", "code_challenge is required")
    if raw.get("code_challenge_method") != "S256":
        return redirected("invalid_request", "code_challenge_method must be S256")
    return {"client_id": client_id, "callback_url": redirect_uri, "scopes": requested, "state": state, "code_challenge": str(raw["code_challenge"]), "code_challenge_method": "S256", "suggested_monthly_budget": _suggested_monthly_budget(raw.get("suggested_monthly_budget"))}, app, None


def _oauth_error_redirect(uri: str, error: str, description: str, state: str) -> str:
    parsed = urlsplit(uri)
    query = parse_qsl(parsed.query, keep_blank_values=True) + [("error", error), ("error_description", description)]
    if state:
        query.append(("state", state))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))


def _oauth_error(error: str, description: str, *, status: int = 400, headers: dict[str, str] | None = None) -> JSONResponse:
    response_headers = {"Cache-Control": "no-store", "Pragma": "no-cache"}
    if headers:
        response_headers.update(headers)
    return JSONResponse(
        {"error": error, "error_description": description},
        status_code=status,
        headers=response_headers,
    )


def _pkce_matches(code: OAuthAuthorizationCode, verifier: str) -> bool:
    expected = _pkce_challenge(verifier)
    # compare_digest(str, str) raises for non-ASCII input. A malformed stored
    # challenge is an authentication failure, not an internal server error.
    challenge = str(code.code_challenge or "")
    return challenge.isascii() and hmac.compare_digest(expected, challenge)


def _rate_limit_exchange(
    request: Request,
    settings: Settings,
    *,
    rfc: bool,
    polling: bool = False,
) -> JSONResponse | None:
    namespace = "oauth_agent_poll" if polling else "oauth_token"
    visitor = normalized_client_identity(request, settings, ingress=True)
    if visitor == UNTRUSTED_LOAD_BALANCER_SUBJECT and not polling and request.client:
        visitor = request.client.host  # No edge names the visitor here: the socket peer may.
    # App identity keeps independently-created TestClient applications from
    # sharing a bucket; production has one long-lived app per process.
    subject = f"{id(request.app)}:{visitor}"
    hit = enforce_rate_limit(namespace, subject, OAUTH_TOKEN_RATE_LIMIT, window_seconds=60)
    if hit is None or hit.allowed:
        return None
    headers = {"Retry-After": str(hit.retry_after_seconds)}
    if rfc:
        return _oauth_error("temporarily_unavailable", "Token exchange rate limit exceeded", status=429, headers=headers)
    return JSONResponse({"error": {"message": "Token exchange rate limit exceeded", "type": "rate_limited", "status": 429}}, status_code=429, headers=headers)


def _signin_html(
    request: Request,
    settings: Settings,
    params: dict[str, Any],
    *,
    oauth_app: OAuthApp | None,
    agent_mode: bool = False,
) -> str:
    next_path = str(request.url.path) + ("?" + str(request.url.query) if request.url.query else "")
    if agent_mode:
        # Only the two checked values: anything else in the link could make it too long to return to.
        query = urlencode({"code_challenge": params["code_challenge"], "name": params["key_label"]})
        next_path = f"{AGENT_AUTH_ENDPOINT_PATH}?{query}"
    return render_template(
        "auth/oauth_signin.html",
        page_title="Approve agent API key" if agent_mode else "Authorize TrustedRouter",
        agent_mode=agent_mode,
        app_name=(
            oauth_app.name
            if oauth_app is not None
            else _key_label(params.get("key_label"), str(params.get("callback_url") or ""))
        ),
        google_enabled=settings.google_oauth_enabled,
        github_enabled=settings.github_oauth_enabled,
        wallet_signin_href=settings.wallet_signin_href,
        # Use the same urllib.parse.quote shape the test asserts against —
        # Jinja's `urlencode` filter has different `safe=` defaults.
        next_path_encoded=urlencode({"next": next_path})[len("next=") :],
    )


def _consent_html(
    params: dict[str, Any],
    *,
    workspace_name: str,
    workspace_id: str,
    oauth_app: OAuthApp | None,
    consent: ConsentRequest | None = None,
) -> str:
    app_owner_line = ""
    if oauth_app is not None:
        owner = STORE.get_user(oauth_app.owner_user_id)
        verified_name = (owner.identity_verified_name or "").strip() if owner else ""
        if not verified_name:
            raise api_error(
                403,
                "This app cannot be presented because its owner's verified name is "
                "unavailable; the owner must re-verify.",
                ErrorType.VERIFICATION_REQUIRED,
            )
        app_owner_line = f"by {verified_name} (identity-verified)"

    callback_url = _validate_callback_url(str(params.get("callback_url") or ""))
    key_label = _key_label(params.get("key_label"), callback_url)
    consent_app_name = (
        f"{oauth_app.name} · {oauth_app.id}" if oauth_app is not None else key_label
    )
    limit = _limit_microdollars(params.get("limit"))
    # The consent input advertises max=10000 and the approve handler enforces
    # the same ceiling on posted values, so render any larger app suggestion
    # clamped: the user sees, edits, and approves the number that will actually
    # bind. (Un-clamped, a $20,000 suggestion pre-filled an unsubmittable field
    # -- and before posted values were honored at all, the browser forced the
    # user to type a smaller number and then minted the app's larger one.)
    # Headless callers who need more use the JSON path, which has no ceiling.
    effective_limit = OAUTH_DEFAULT_KEY_LIMIT if limit is None else microdollars_to_decimal(limit)
    if limit is not None and limit > CONSENT_FORM_LIMIT_MAX_DOLLARS * 1_000_000:
        effective_limit = microdollars_to_decimal(CONSENT_FORM_LIMIT_MAX_DOLLARS * 1_000_000)
    reset = _limit_reset(params.get("usage_limit_type")) or ""
    summary = live_credit_summary(workspace_id)
    available = summary["available"] if summary else 0
    hidden_fields = [("consent", consent.id), ("csrf_token", consent.csrf_token)] if consent else _hidden_authorization_fields(params, exclude={"limit", "usage_limit_type"})
    funding_hidden_fields = [("consent", consent.id)] if consent else _hidden_authorization_fields({**params, "limit": effective_limit, "usage_limit_type": reset})
    checkout_status = str(params.get("checkout") or "")
    if checkout_status not in {"success", "cancel", "mock"}:
        checkout_status = ""
    agent_mode = _is_agent_consent(consent)
    template_name = (
        "auth/oauth_consent_registered.html"
        if oauth_app is not None
        else "auth/oauth_consent.html"
    )
    return render_template(
        template_name,
        page_title="Approve agent API key" if agent_mode else f"Authorize {consent_app_name}",
        agent_mode=agent_mode,
        key_label=consent_app_name,
        callback_host="" if agent_mode else (urlsplit(callback_url).hostname or callback_url),
        app_logo_url=oauth_app.logo_url if oauth_app is not None else None,
        app_owner_line=app_owner_line,
        cancel_url=(
            f"{AGENT_DONE_ENDPOINT_PATH}?error=access_denied"
            if agent_mode
            else _callback_with_error(callback_url, "access_denied")
        ),
        workspace_name=workspace_name,
        available_display=format_money_display(available),
        needs_funding=available <= 0,
        checkout_status=checkout_status,
        effective_limit=effective_limit,
        effective_reset=reset,
        hidden_fields=hidden_fields,
        funding_hidden_fields=funding_hidden_fields,
        funding_amounts=("5", "20", "100"),
        default_funding_amount=OAUTH_DEFAULT_FUNDING_AMOUNT,
        consent=consent,
        suggested_monthly_budget=consent.suggested_monthly_budget if consent else "",
        markup_percent=(f"{oauth_app.markup_basis_points / 100:g}" if oauth_app and oauth_app.markup_basis_points else ""),
    )


def _authorization_params(values: dict[str, Any]) -> dict[str, Any]:
    return {
        name: values[name]
        for name in OAUTH_AUTHORIZATION_FIELDS
        if name in values and values[name] not in {None, ""}
    }


def _hidden_authorization_fields(
    values: dict[str, Any],
    *,
    exclude: set[str] | None = None,
) -> list[tuple[str, str]]:
    excluded = exclude or set()
    return [
        (name, str(values[name]))
        for name in OAUTH_AUTHORIZATION_FIELDS
        if name not in excluded and name in values and values[name] not in {None, ""}
    ]


def _authorization_return_url(origin: str, params: dict[str, Any], *, checkout: str) -> str:
    query = urlencode([*params.items(), ("checkout", checkout)])
    return f"{origin}/auth?{query}"


def _consent_return_url(origin: str, consent_id: str, *, checkout: str) -> str:
    return f"{origin}/auth?{urlencode({'consent': consent_id, 'checkout': checkout})}"


def _callback_with_error(callback_url: str, error: str) -> str:
    parsed = urlsplit(callback_url)
    query = parse_qsl(parsed.query, keep_blank_values=True)
    query.append(("error", error))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))


def agent_auth_md(settings: Settings) -> str:
    """Short markdown instructions written to a coding agent at /auth.md."""
    domain = settings.trusted_domain
    api_base = settings.api_base_url.rstrip("/")
    keys_url = f"https://{domain}/console/api-keys"
    # One file per project, so that two waiting logins do not get in each other's way.
    verifier_file = "file=~/.trustedrouter-login-$(pwd | cksum | cut -d' ' -f1)"
    return "\n".join(
        [
            "# Get a TrustedRouter API key",
            "",
            "1. If `TRUSTEDROUTER_API_KEY` is already set in the environment, `.env` or `.env.local`, use it and stop.",
            f"2. Otherwise run `{AGENT_SIGNUP_COMMAND}` and show your user the link it prints.",
            f"3. After they approve in the browser, run `{AGENT_SIGNUP_COMMAND}` again. The key is saved to `.env` (`.env.local` if the project has one).",
            "",
            "## Without Node (`openssl` and `curl`)",
            "",
            "```bash",
            verifier_file,
            "verifier=$(openssl rand -hex 32) &&",
            r"""challenge=$(printf %s "$verifier" | openssl dgst -sha256 -binary | openssl base64 | tr '+/' '-_' | tr -d '=\n') &&""",
            '[ ${#challenge} -eq 43 ] && rm -f "$file" &&',
            # Private from the start (mktemp), and readable for its owner whatever the umask is (chmod).
            'new=$(mktemp "$file.XXXXXX") && chmod 600 "$new" && echo "$verifier" >> "$new" && mv "$new" "$file" &&',
            f'echo "https://{domain}/auth/agent?code_challenge=$challenge&name=my-agent"',
            "```",
            "",
            "Run this once: after another run, only the new link leads to a key.",
            "",
            "Show the link to your user. After they approve:",
            "",
            "```bash",
            verifier_file,
            # First see that the key can be saved: it is given out only once.
            '([ -f .env ] || [ ! -e .env ] || { echo ".env is not a regular file"; false; }) && (umask 077 && touch .env) && [ -w .env ] &&',
            f"""answer=$(curl -sS -w '\\n%{{http_code}}' https://{domain}/v1/auth/keys -H 'Content-Type: application/json' -d "{{\\"code_verifier\\":\\"$(cat "$file")\\"}}") &&""",
            r"""key=$(printf '%s\n' "$answer" | sed -n 's/.*"key" *: *"\(sk-[^"]*\)".*/\1/p') &&""",
            'if [ -n "$key" ]; then',
            '  printf \'\\nTRUSTEDROUTER_API_KEY=%s\\n\' "$key" >> .env && rm "$file" && echo "The key is in .env"',
            "else",
            """  echo "No key yet: HTTP $(printf '%s\\n' "$answer" | tail -n 1) (202: no approval is waiting)"; false""",
            "fi",
            "```",
            "",
            '`POST /v1/auth/keys` answers `202` (`{"status":"pending"}`) while no approval is waiting. An approval waits one hour and is good for one key. If your user already approved, ask them to open the same link and approve it again.',
            "",
            "## What the key may do",
            "",
            f"- It can call every model on `{api_base}` and has a spending limit of `$0.03`. Start with a low-cost model such as `{AGENT_STARTER_MODEL}`: a request is refused when its estimated cost is more than what is left.",
            f"- Your user can set another limit on the approval page, and change the limit or revoke the key later at {keys_url}.",
            "",
            "## Rules",
            "",
            "- Never print or log the API key.",
            "- Never commit `.env` or `.env.local`.",
            "- Never open the approval link, sign in, or approve on the user's behalf.",
            "",
        ]
    )
