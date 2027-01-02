from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from trusted_router.acquisition import record_signup_attribution
from trusted_router.auth import SettingsDep
from trusted_router.errors import api_error
from trusted_router.schemas import SignupRequest
from trusted_router.signup_gate import (
    require_new_account_creation,
    require_non_disposable_email,
    starter_credit_domain_limit,
    starter_credit_for_email,
)
from trusted_router.storage import STORE
from trusted_router.types import ErrorType


def register_signup_routes(router: APIRouter) -> None:
    @router.post("/signup")
    def signup(
        body: SignupRequest,
        request: Request,
        settings: SettingsDep,
    ) -> JSONResponse:
        require_new_account_creation(settings)
        if not settings.email_signup_enabled:
            # Closed to stop credit-farming via disposable emails. Real users
            # sign up with Google or GitHub.
            raise api_error(
                403,
                "Email signup is closed. Create an account with Google or GitHub.",
                ErrorType.FORBIDDEN,
            )
        require_non_disposable_email(str(body.email))
        result = STORE.signup(
            email=str(body.email).lower(),
            workspace_name=body.name,
            trial_credit_microdollars=starter_credit_for_email(
                str(body.email), settings.signup_trial_credit_microdollars
            ),
            credit_domain_limit=starter_credit_domain_limit(str(body.email)),
        )
        if result is None:
            raise api_error(
                409,
                "This email is already registered. Sign in with your saved management key.",
                ErrorType.ALREADY_REGISTERED,
            )
        record_signup_attribution(
            request,
            workspace_id=result.workspace.id,
            signup_provider="email",
            starter_credit_microdollars=result.trial_credit_microdollars,
            user_id=result.user.id,
        )
        return JSONResponse(
            {
                "data": {
                    "key": result.raw_key,
                    "key_id": result.api_key.hash,
                    "user_id": result.user.id,
                    "email": result.user.email,
                    "workspace_id": result.workspace.id,
                    "workspace_name": result.workspace.name,
                    "trial_credit_microdollars": result.trial_credit_microdollars,
                    "management": True,
                }
            },
            status_code=201,
        )
