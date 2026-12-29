"""A workspace paused for abuse tells its owner to complete Level 4, and lets them.

The pause stops new credit, so the ordinary $25 funding minimum would leave a
small account with nothing it could do. An approval lifts no pause by itself.
"""

from __future__ import annotations

import re
from typing import Any

import pytest
from fastapi.testclient import TestClient

from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.money import MICRODOLLARS_PER_DOLLAR, VERIFF_ATTEMPT_FEE_MICRODOLLARS
from trusted_router.routes import identity_verify
from trusted_router.services.paused_topup import BILLING_PAUSED_MESSAGE
from trusted_router.storage import STORE
from trusted_router.storage_models import CreditProvenance
from trusted_router.typed_balance import live_credit_summary

OWNER = "paused-owner@example.com"
MEMBER = "paused-member@example.com"
API_HEADERS = {"x-trustedrouter-user": OWNER}
START = "/console/account/verification/identity/start"
VERIFY_LINK = 'href="/console/account/verification#identity"'
# Pages whose data loads differently; the line comes from the shared layout.
PAGES = ["/console/api-keys", "/console/credits", "/console/activity", "/console/settings",
         "/console/account/verification"]


def _signed_in() -> tuple[TestClient, Any, Any]:
    # One app per test: building another one starts an empty store.
    client = TestClient(create_app(Settings(environment="test"), init_observability=False))
    user = STORE.ensure_user(OWNER)
    workspace = STORE.list_workspaces_for_user(user.id)[0]
    _sign_in(client, user, workspace)
    return client, user, workspace


def _sign_in(client: TestClient, user: Any, workspace: Any) -> None:
    raw_session, _session = STORE.create_auth_session(
        user_id=user.id, provider="test", label="paused", ttl_seconds=3600, workspace_id=workspace.id,
    )
    client.cookies.set("tr_session", raw_session)


def _pause(workspace: Any) -> None:
    assert STORE.record_workspace_abuse_and_demote(
        workspace.id, abuse_ref="ops-level-4", operator_identity="ops", reason="internal note",
    )


def _notice(html: str) -> tuple[str, str] | None:
    found = re.findall(r'<p class="notice bad" role="status" style="margin-bottom:18px" data-paused-notice="(\w+)">(.*?)</p>', html, re.S)
    assert len(found) <= 1
    return (found[0][0], " ".join(found[0][1].split())) if found else None


def _start(client: TestClient) -> str:
    response = client.post(START, headers={"Origin": "http://testserver"}, follow_redirects=False)
    assert response.status_code == 303
    return response.headers["location"]


@pytest.mark.parametrize("page", PAGES)
def test_every_console_page_tells_the_owner_to_complete_level_4(page: str) -> None:
    client, _user, workspace = _signed_in()
    assert _notice(client.get(page).text) is None

    _pause(workspace)
    html = client.get(page).text

    state, line = _notice(html) or ("", "")
    assert state == "verify"
    assert "This workspace is paused." in line
    assert "complete Level 4 identity verification" in line
    assert VERIFY_LINK in line and 'href="/support"' in line
    # The operator's own note is never shown to the customer.
    assert "internal note" not in html


def test_the_line_and_the_waiver_go_when_an_operator_clears_the_pause() -> None:
    client, _user, workspace = _signed_in()
    _pause(workspace)
    assert _notice(client.get("/console/credits").text) is not None
    assert "data-funding-waived" in client.get("/console/account/verification").text
    assert STORE.clear_workspace_abuse_pause(
        workspace.id, abuse_ref="ops-level-4-clear", operator_identity="ops", reason="reviewed",
    )
    assert _notice(client.get("/console/credits").text) is None
    assert "Verification needs $25.00 more" in client.get("/console/credits?purpose=identity_verification").text
    assert "data-funding-waived" not in client.get("/console/account/verification").text
    assert _start(client).endswith("?error=prereqs")


@pytest.mark.parametrize("cause", ["migration", "principal_recovery"])
def test_other_pauses_do_not_ask_for_level_4(cause: str) -> None:
    client, _user, workspace = _signed_in()
    stored = STORE.get_workspace(workspace.id)
    assert stored is not None
    stored.billing_pause_causes, stored.billing_paused = [cause], True

    assert _notice(client.get("/console/credits").text) is None
    assert _start(client).endswith("?error=prereqs")


def test_a_member_is_told_that_the_owner_must_verify() -> None:
    client, owner, workspace = _signed_in()
    STORE.add_members(workspace.id, [MEMBER], role="admin")
    _pause(workspace)
    member = STORE.find_user_by_email(MEMBER)
    assert member is not None and member.id != owner.id
    _sign_in(client, member, workspace)

    state, line = _notice(client.get("/console/credits").text) or ("", "")

    assert state == "member"
    # True before and after the owner's approval, which a member cannot see.
    assert "Once its owner has completed Level 4 identity verification" in line
    assert 'href="/support"' in line and VERIFY_LINK not in line
    # Somebody else's pause does not waive a member's own funding minimum.
    assert _start(client).endswith("?error=prereqs")


def test_a_paused_owner_below_the_minimum_can_verify_and_stays_paused() -> None:
    client, user, workspace = _signed_in()
    assert _start(client).endswith("?error=prereqs")
    _pause(workspace)

    page = client.get("/console/account/verification").text
    assert "data-funding-waived" in page
    assert "Still needed:" not in page
    assert 'href="/console/credits?purpose=identity_verification"' not in page
    assert re.search(r'verification-start" type="submit"\s*>', page), "the button is enabled"
    credits = client.get("/console/credits?purpose=identity_verification").text
    assert "Verification needs" not in credits
    before = live_credit_summary(workspace.id)
    assert _start(client) == "/console/account/verification?dev=1"

    after, updated, stored = live_credit_summary(workspace.id), STORE.get_user(user.id), STORE.get_workspace(workspace.id)
    assert before is not None and after is not None
    assert before["available"] - after["available"] == VERIFF_ATTEMPT_FEE_MICRODOLLARS
    assert updated is not None and updated.identity_verified
    assert stored is not None and stored.billing_paused, "only an operator lifts the pause"
    state, line = _notice(client.get("/console/credits").text) or ("", "")
    assert state == "verified"
    assert "Contact support" in line and VERIFY_LINK not in line


def test_a_started_check_reads_as_pending() -> None:
    client, user, workspace = _signed_in()
    _pause(workspace)
    STORE.set_user_identity_status(user.id, status="pending")
    state, line = _notice(client.get("/console/credits").text) or ("", "")
    assert state == "pending"
    # Pending is also what a check reads as after its documents were sent.
    assert "verification is pending" in line and VERIFY_LINK in line
    assert "Continue" not in line


def test_the_button_says_when_a_pending_check_costs_another_fee() -> None:
    client, user, workspace = _signed_in()
    _pause(workspace)
    STORE.set_user_identity_status(
        user.id, status="pending", session_id="paid", session_url="https://verify.example/paid",
        increment_attempts=True,
    )
    page = client.get("/console/account/verification").text
    assert "Resume identity verification" in page and "Start again for" not in page

    stored = STORE.get_user(user.id)
    assert stored is not None
    stored.veriff_session_created_at = "2020-01-01T00:00:00Z"
    page = client.get("/console/account/verification").text
    assert "Start again for $5.00" in page and "Resume identity verification" not in page


@pytest.mark.parametrize("status", ["declined", "expired", "resubmission_requested"])
def test_a_failed_check_asks_again(status: str) -> None:
    client, user, workspace = _signed_in()
    _pause(workspace)
    STORE.set_user_identity_status(user.id, status=status)
    assert (_notice(client.get("/console/credits").text) or ("",))[0] == "verify"


def test_a_paused_owner_without_the_fee_is_sent_to_support_not_to_checkout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, user, workspace = _signed_in()
    sessions: list[str] = []
    monkeypatch.setattr(identity_verify, "VeriffSession", lambda **kwargs: sessions.append(kwargs["id"]))
    summary = live_credit_summary(workspace.id)
    assert summary is not None
    assert STORE.debit_workspace_guarded(
        workspace.id, summary["available"] - 3 * MICRODOLLARS_PER_DOLLAR, "drain-paused", kind="test_drain",
    ) == "accepted"
    _pause(workspace)

    location = _start(client)
    page = client.get(location).text

    assert location.endswith("?error=insufficient")
    assert "Identity verification costs $5.00, and a paused workspace can't add credits." in page
    assert "You need $5.00 in available credits" not in page
    # No provider session is made only to be thrown away.
    updated = STORE.get_user(user.id)
    assert sessions == [] and updated is not None and updated.veriff_attempt_count == 0


def test_the_api_agrees_with_the_console() -> None:
    with TestClient(create_app(Settings(environment="test"), init_observability=False)) as client:
        client.get("/v1/auth/verification-status", headers=API_HEADERS)
        user = STORE.find_user_by_email(OWNER)
        assert user is not None
        STORE.mark_user_email_verified(user.id)

        def status() -> tuple[list[str], str | None]:
            data = client.get("/v1/auth/verification-status", headers=API_HEADERS).json()["data"]
            return data["missing_requirements"], data["next_step"]

        assert status() == (["funding"], "funding")
        assert client.post("/v1/auth/identity/session", headers=API_HEADERS).status_code == 403
        _pause(STORE.list_workspaces_for_user(user.id)[0])
        assert status() == ([], "identity")
        refused = client.post(
            "/v1/billing/checkout", headers=API_HEADERS, json={"amount": 25, "payment_method": "auto"},
        )
        assert refused.status_code == 403
        assert refused.json()["error"]["message"] == BILLING_PAUSED_MESSAGE
        assert "Level 4 identity verification" in BILLING_PAUSED_MESSAGE
        assert client.post("/v1/auth/identity/session", headers=API_HEADERS).status_code == 201
        # Without any top-up the phone step is closed too, so it is not offered.
        assert status() == ([], None)


def test_a_verified_owner_without_any_topup_can_still_fund_the_phone_step() -> None:
    """Somebody else's top-up can pay the fee, so an approval does not prove one."""
    client, user, workspace = _signed_in()
    STORE.set_user_identity_status(user.id, status="approved")
    add_credits = 'class="btn" href="/console/credits?purpose=identity_verification"'
    page = client.get("/console/account/verification").text
    assert 'data-step="funding" data-step-state="incomplete"' in page and add_credits in page
    _pause(workspace)
    assert add_credits not in client.get("/console/account/verification").text


@pytest.mark.parametrize("status", ["pending", "resubmission_requested"])
def test_a_check_paid_for_under_the_waiver_can_be_finished_after_the_pause(status: str) -> None:
    client, user, workspace = _signed_in()
    _pause(workspace)
    STORE.set_user_identity_status(
        user.id, status=status, session_id="paid", session_url="https://verify.example/paid",
        increment_attempts=True,
    )
    assert STORE.clear_workspace_abuse_pause(
        workspace.id, abuse_ref="ops-level-4-clear", operator_identity="ops", reason="reviewed",
    )
    before = live_credit_summary(workspace.id)

    page = client.get("/console/account/verification").text
    assert re.search(r'verification-start" type="submit"\s*>', page), "the button is enabled"
    assert "Verification needs" not in client.get("/console/credits?purpose=identity_verification").text
    assert _start(client) == "https://verify.example/paid"
    assert live_credit_summary(workspace.id) == before, "no second fee"


def test_an_approval_under_the_waiver_outlives_the_pause() -> None:
    with TestClient(create_app(Settings(environment="test"), init_observability=False)) as client:
        client.get("/v1/auth/verification-status", headers=API_HEADERS)
        user = STORE.find_user_by_email(OWNER)
        assert user is not None
        STORE.mark_user_email_verified(user.id)
        workspace = STORE.list_workspaces_for_user(user.id)[0]
        assert STORE.credit_workspace_typed_direct(
            workspace.id, 5 * MICRODOLLARS_PER_DOLLAR, "small-topup",
            provenance=CreditProvenance.system_grant(), lifetime_topup_user_id=user.id,
        )

        def status() -> tuple[float, list[str], str | None]:
            data = client.get("/v1/auth/verification-status", headers=API_HEADERS).json()["data"]
            return data["lifetime_topup_required"], data["missing_requirements"], data["next_step"]

        assert status() == (25.0, ["funding"], "funding")
        _pause(workspace)
        assert status() == (0.0, [], "identity")
        STORE.set_user_identity_status(user.id, status="approved")
        assert status() == (0.0, [], "phone"), "a small top-up does open the phone step"
        assert STORE.clear_workspace_abuse_pause(
            workspace.id, abuse_ref="ops-level-4-clear", operator_identity="ops", reason="reviewed",
        )
        assert status() == (25.0, [], "phone")
        again = client.post("/v1/auth/identity/session", headers=API_HEADERS)
        assert (again.status_code, again.json()["error"]["message"]) == (409, "Identity is already verified")
        checkout = client.post(
            "/v1/billing/checkout", headers=API_HEADERS,
            json={"amount": 25, "payment_method": "auto", "purpose": "identity_verification"},
        )
        assert checkout.status_code == 201, checkout.text
        assert checkout.json()["data"]["verification_topup_remaining"] == 0

        _sign_in(client, user, workspace)
        assert "Verification needs" not in client.get("/console/credits?purpose=identity_verification").text
        page = client.get("/console/account/verification").text
        assert 'data-step="funding" data-step-state="complete"' in page
        assert "cumulative funding" not in page
