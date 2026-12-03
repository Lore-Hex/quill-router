"""Which identity each message is sent from, and where replies go.

No profile sends from the bare domain. Verification codes and address-in-use
notices send from the auth subdomain and never fall back to another sender;
the rest of the default profile sends from the account subdomain with a
Reply-To that reaches a person; no form sends to the sender's own address.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, get_args

import pytest
from eth_account import Account
from eth_account.messages import encode_defunct
from fastapi.testclient import TestClient

from tests.test_wallet_email_attach import _csrf
from tests.wallet_email_helpers import WalletMailbox
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.routes import email_verify
from trusted_router.routes import public as public_routes
from trusted_router.services.email import (
    EmailMessage,
    EmailService,
    SenderProfile,
    build_email_in_use_notice,
    build_verification_email,
)
from trusted_router.storage import STORE

ROOT = Path(__file__).resolve().parents[1]


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "environment": "test",
        "aws_access_key_id": "AKIA_TEST",
        "aws_secret_access_key": "secret",  # noqa: S105 - test fixture secret.
        "support_email": "help@example.com",
        "ses_from_email": "hello@account.example.com",
        "ses_from_name": "Example",
        "ses_configuration_set": "example-account",
        "ses_auth_from_email": "verify@auth.example.com",
        "ses_auth_from_name": "Example Auth",
        "ses_auth_configuration_set": "example-auth",
        "ses_alert_from_email": "alerts@alerts.example.com",
        "ses_alert_from_name": "Example Alerts",
        "ses_alert_configuration_set": "example-alerts",
        "ses_notices_from_email": "notices@notices.example.com",
        "ses_notices_from_name": "Example Notices",
        "ses_notices_configuration_set": "example-notices",
    }
    values.update(overrides)
    return Settings(**values)


def _service(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> tuple[EmailService, list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []

    class FakeSESClient:
        def send_email(self, **kwargs: Any) -> dict[str, str]:
            calls.append(kwargs)
            return {"MessageId": f"ses-{len(calls)}"}

    monkeypatch.setattr("boto3.client", lambda *_args, **_kwargs: FakeSESClient())
    return EmailService(settings), calls


def _message(profile: Any, *, mail_class: str = "transactional", reply_to: str | None = None) -> EmailMessage:
    return EmailMessage(
        to="owner@example.com",
        subject="Subject",
        text_body="Body.",
        mail_class=mail_class,
        sender_profile=profile,
        reply_to=reply_to,
    )


@pytest.mark.parametrize(
    ("profile", "source", "configuration_set"),
    [
        ("default", "Example <hello@account.example.com>", "example-account"),
        ("auth", "Example Auth <verify@auth.example.com>", "example-auth"),
        ("alerts", "Example Alerts <alerts@alerts.example.com>", "example-alerts"),
        ("notices", "Example Notices <notices@notices.example.com>", "example-notices"),
    ],
)
def test_each_profile_sends_from_its_own_identity_and_configuration_set(
    monkeypatch: pytest.MonkeyPatch, profile: str, source: str, configuration_set: str
) -> None:
    service, calls = _service(monkeypatch, _settings())

    assert service.send(_message(profile))

    [call] = calls
    assert call["Source"] == source
    assert call["ConfigurationSetName"] == configuration_set
    assert {tag["Name"]: tag["Value"] for tag in call["Tags"]}["sender_profile"] == profile


def test_verification_codes_and_in_use_notices_send_from_the_auth_sender(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, calls = _service(monkeypatch, _settings())
    messages = [
        build_verification_email(to="new@example.com", code="01234567", ttl_minutes=10),
        build_email_in_use_notice(to="taken@example.com"),
    ]

    for message in messages:
        assert message.sender_profile == "auth"
        assert service.send(message)

    assert [call["Source"] for call in calls] == ["Example Auth <verify@auth.example.com>"] * 2
    assert [call["ConfigurationSetName"] for call in calls] == ["example-auth"] * 2
    assert [
        {tag["Name"]: tag["Value"] for tag in call["Tags"]}["mail_class"] for call in calls
    ] == ["email_verification", "email_in_use_notice"]
    # No Reply-To: these go to addresses a stranger may have typed.
    assert all("ReplyToAddresses" not in call for call in calls)


@pytest.mark.parametrize(
    "missing",
    [{"ses_auth_from_email": None}, {"ses_auth_configuration_set": None}],
)
def test_auth_mail_never_falls_back_to_the_default_sender(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    missing: dict[str, None],
) -> None:
    service, calls = _service(monkeypatch, _settings(**missing))

    with caplog.at_level(logging.ERROR, logger="trusted_router.services.email"):
        sent = service.send(build_verification_email(to="new@example.com", code="01234567", ttl_minutes=10))
        notice_sent = service.send(build_email_in_use_notice(to="taken@example.com"))

    assert sent is False and notice_sent is False
    assert calls == []
    refusals = [r.getMessage() for r in caplog.records if r.getMessage().startswith("email_send.sender_unconfigured ")]
    assert len(refusals) == 2
    assert all("profile=auth" in message for message in refusals)
    assert all("new@example.com" not in message and "taken@example.com" not in message for message in refusals)


@pytest.mark.parametrize(
    "mail_class",
    ["nyte_holder", "reserved_tokens", "nyte_resale", "transactional"],
)
def test_default_mail_without_its_own_reply_to_replies_to_support(
    monkeypatch: pytest.MonkeyPatch, mail_class: str
) -> None:
    service, calls = _service(monkeypatch, _settings())

    assert service.send(_message("default", mail_class=mail_class))

    [call] = calls
    assert call["Source"] == "Example <hello@account.example.com>"
    assert call["ReplyToAddresses"] == ["help@example.com"]


def test_a_message_keeps_its_own_reply_to(monkeypatch: pytest.MonkeyPatch) -> None:
    service, calls = _service(monkeypatch, _settings())

    assert service.send(_message("default", mail_class="support_inquiry", reply_to="customer@example.com"))
    assert service.send(_message("notices", reply_to="help@example.com"))

    assert [call["ReplyToAddresses"] for call in calls] == [["customer@example.com"], ["help@example.com"]]


@pytest.mark.parametrize("profile", ["auth", "alerts", "notices"])
def test_only_the_default_profile_gets_the_support_reply_to(
    monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    service, calls = _service(monkeypatch, _settings())

    assert service.send(_message(profile))

    assert "ReplyToAddresses" not in calls[0]


def test_an_empty_support_address_adds_no_reply_to(monkeypatch: pytest.MonkeyPatch) -> None:
    service, calls = _service(monkeypatch, _settings(support_email=""))

    assert service.send(_message("default"))

    assert "ReplyToAddresses" not in calls[0]


def test_sender_defaults_are_the_subdomain_identities() -> None:
    fields = Settings.model_fields
    assert fields["ses_auth_from_email"].default == "verify@auth.trustedrouter.com"
    assert fields["ses_auth_configuration_set"].default == "trustedrouter-auth"
    assert fields["ses_configuration_set"].default == "trustedrouter-account"


def _partner_inquiry_recipient(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> str:
    sent: list[EmailMessage] = []

    class CapturingEmailService:
        def send(self, message: EmailMessage) -> bool:
            sent.append(message)
            return True

    monkeypatch.setattr(public_routes, "get_email_service", lambda _settings: CapturingEmailService())
    with public_routes._INQUIRY_RATE_LOCK:
        public_routes._INQUIRY_HITS.clear()
        public_routes._INQUIRY_GLOBAL_HITS.clear()
    client = TestClient(create_app(settings, init_observability=False))
    response = client.post(
        "/trustedos/inquiry",
        json={"name": "Ada", "email": "ada@example.com", "company": "Engines", "message": "Hello"},
    )
    assert response.status_code == 200, response.text
    [message] = sent
    assert message.mail_class == "partner_inquiry"
    # Replies reach the person who asked, as on the support and enterprise forms.
    assert message.reply_to == "ada@example.com"
    return message.to


def test_partner_inquiries_without_an_inbox_go_to_the_enterprise_inbox_not_the_sender(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The sender address takes no mail; it used to be the fallback here.
    settings = Settings(environment="test", ses_from_email="hello@account.example.com", partner_inquiry_email=None)
    assert _partner_inquiry_recipient(monkeypatch, settings) == "enterprise@trustedrouter.com"


def test_partner_inquiries_go_to_the_configured_inbox(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(environment="test", ses_from_email="hello@account.example.com", partner_inquiry_email="leads@example.com")
    assert _partner_inquiry_recipient(monkeypatch, settings) == "leads@example.com"


@contextmanager
def _wallet_session(settings: Settings) -> Iterator[TestClient]:
    private_key = "0x" + "5" * 64
    with TestClient(create_app(settings, init_observability=False)) as client:
        address = Account.from_key(private_key).address
        challenge = client.post("/v1/auth/wallet/challenge", json={"address": address})
        assert challenge.status_code == 200, challenge.text
        data = challenge.json()["data"]
        signature = Account.sign_message(encode_defunct(text=data["message"]), private_key=private_key).signature.hex()
        verify = client.post(
            "/v1/auth/wallet/verify",
            json={"address": address, "signature": "0x" + signature, "nonce": data["nonce"]},
        )
        assert verify.status_code == 200, verify.text
        yield client


def test_the_verification_route_names_auth_mail_after_the_auth_sender(monkeypatch: pytest.MonkeyPatch) -> None:
    box = WalletMailbox()
    monkeypatch.setattr(email_verify, "get_email_service", lambda _settings: box)
    settings = Settings(
        environment="local",
        wallet_signup_enabled=True,
        ses_from_name="Account Brand",
        ses_auth_from_name="Auth Brand",
    )
    with _wallet_session(settings) as client:
        STORE.ensure_user("taken-brand@example.com", email="taken-brand@example.com", email_verified=True)
        for address in ("new-brand@example.com", "taken-brand@example.com"):
            response = client.post("/auth/wallet/email", data={"email": address, "csrf_token": _csrf(client)})
            assert response.status_code == 200, response.text

    assert [(message.mail_class, message.sender_profile, message.subject) for message in box.sent] == [
        ("email_verification", "auth", "Your Auth Brand email verification code"),
        ("email_in_use_notice", "auth", "Your email address and Auth Brand"),
    ]


def test_no_code_sends_mail_to_a_sender_address() -> None:
    # A sender address names an identity, not an inbox. Only the settings and
    # the sender selection may read one.
    readers = sorted(
        str(path.relative_to(ROOT))
        for path in (ROOT / "src").rglob("*.py")
        if re.search(r"\bses_(?:auth_|alert_|notices_)?from_email\b", path.read_text(encoding="utf-8"))
    )
    assert readers == ["src/trusted_router/config.py", "src/trusted_router/services/email.py"]


def test_rollout_sends_from_the_subdomains_and_never_the_bare_domain() -> None:
    rollout = (ROOT / "scripts/deploy/rollout.sh").read_text()
    env = dict(re.findall(r'^\s*"(TR_SES_[A-Z_]+)=([^"]*)"\s*$', rollout, re.M))
    assert env == {
        "TR_SES_FROM_EMAIL": "hello@account.trustedrouter.com",
        "TR_SES_FROM_NAME": "TrustedRouter",
        "TR_SES_CONFIGURATION_SET": "trustedrouter-account",
        "TR_SES_AUTH_FROM_EMAIL": "verify@auth.trustedrouter.com",
        "TR_SES_AUTH_FROM_NAME": "TrustedRouter",
        "TR_SES_AUTH_CONFIGURATION_SET": "trustedrouter-auth",
        "TR_SES_ALERT_FROM_EMAIL": "alerts@alerts.trustedrouter.com",
        "TR_SES_ALERT_FROM_NAME": "TrustedRouter Alerts",
        "TR_SES_ALERT_CONFIGURATION_SET": "trustedrouter-alerts",
        "TR_SES_NOTICES_FROM_EMAIL": "notices@notices.trustedrouter.com",
        "TR_SES_NOTICES_FROM_NAME": "TrustedRouter",
        "TR_SES_NOTICES_CONFIGURATION_SET": "trustedrouter-notices",
    }
    assert "noreply@" not in rollout
    for name, value in env.items():
        if name.endswith("_FROM_EMAIL"):
            assert not value.endswith("@trustedrouter.com"), name
    assert '"TR_SUPPORT_EMAIL=help@trustedrouter.com"' in rollout


def _terraform_senders() -> dict[str, dict[str, str]]:
    """infra/ses_auth.tf's ses_account_senders map, comments dropped."""
    text = "\n".join(
        line for line in (ROOT / "infra/ses_auth.tf").read_text().splitlines() if not line.lstrip().startswith("#")
    )
    block = re.search(r"^  ses_account_senders = \{\n(.*?)^  \}$", text, re.M | re.S)
    assert block
    return {
        name: dict(re.findall(r'^\s+(\w+)\s*=\s*"([^"]+)"$', body, re.M))
        for name, body in re.findall(r"^    (\w+) = \{\n(.*?)^    \}$", block.group(1), re.M | re.S)
    }


def _policy(name: str) -> tuple[str, str, str]:
    """(From address, identity, configuration set) one IAM policy file allows."""
    [statement] = json.loads((ROOT / "scripts/ops/policies" / name).read_text())["Statement"]
    identities = [arn.split(":identity/", 1)[1] for arn in statement["Resource"] if ":identity/" in arn]
    sets = [arn.split(":configuration-set/", 1)[1] for arn in statement["Resource"] if ":configuration-set/" in arn]
    assert len(identities) == 1 and len(sets) == 1 and len(statement["Resource"]) == 2
    return statement["Condition"]["StringEquals"]["ses:FromAddress"], identities[0], sets[0]


def test_sender_names_agree_across_settings_rollout_terraform_and_iam() -> None:
    # A sender is named in four places: the settings defaults, rollout.sh,
    # the Terraform that verifies its identity and creates its configuration
    # set, and the IAM policy that lets the send-only user use both. Renaming
    # it in one place alone either sends from an identity SES has not verified
    # or one the user may not send from, and every send of that profile fails.
    rollout = dict(
        re.findall(r'^\s*"(TR_SES_[A-Z_]+)=([^"]*)"\s*$', (ROOT / "scripts/deploy/rollout.sh").read_text(), re.M)
    )
    defaults = {name: field.default for name, field in Settings.model_fields.items()}
    terraform = _terraform_senders()
    assert set(terraform) == {"auth", "account"}
    places = {
        "auth": {
            "rollout": (rollout["TR_SES_AUTH_FROM_EMAIL"], rollout["TR_SES_AUTH_CONFIGURATION_SET"]),
            "settings": (defaults["ses_auth_from_email"], defaults["ses_auth_configuration_set"]),
            "policy": _policy("ses-auth-sender.json"),
        },
        "account": {
            # The default profile's address is production configuration only;
            # its settings default is unset, its configuration set is not.
            "rollout": (rollout["TR_SES_FROM_EMAIL"], rollout["TR_SES_CONFIGURATION_SET"]),
            "settings": (rollout["TR_SES_FROM_EMAIL"], defaults["ses_configuration_set"]),
            "policy": _policy("ses-account-sender.json"),
        },
    }
    assert defaults["ses_from_email"] is None
    for sender, named in places.items():
        domain, configuration_set = terraform[sender]["domain"], terraform[sender]["configuration"]
        address = named["rollout"][0]
        assert address.rpartition("@")[2] == domain, sender
        assert named["rollout"] == named["settings"] == (address, configuration_set), sender
        assert named["policy"] == (address, domain, configuration_set), sender
        # The reputation metric's default sender_profile is a profile the
        # application sends with.
        assert terraform[sender]["sender_profile"] in get_args(SenderProfile), sender
