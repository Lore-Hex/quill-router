"""The verification-code route only hands SES a single bare addr-spec.

Sentry QUILL-ROUTER-M9: an address SES parses as more than one route-addr
("Extra route-addr") reached SendEmail and the route answered 500. Malformed
input must get a 4xx before SES is called, and an SES InvalidParameterValue
rejection must map to a 4xx instead of an unhandled error.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

from tests.test_wallet_email_attach import _csrf, mailbox, wallet_client  # noqa: F401
from tests.wallet_email_helpers import WalletMailbox
from trusted_router.billing_policy import is_wallet_only_user
from trusted_router.config import Settings
from trusted_router.routes import email_verify
from trusted_router.services.email import EmailService, sendable_address
from trusted_router.storage import STORE, User

MALFORMED = [
    "Name <a@example.com>",
    "a@example.com, c@example.org",
    "a@example.com,c@example.org",
    "a@example.com;c@example.org",
    "<a@example.com>",
    "a@example.com>",
    "x<a@example.com>",
    "a@example.com\r\nBcc: c@example.org",
    "a@example.com\nBcc: c@example.org",
    "a\r\n@example.com",
    'a"b@example.com',
    '"a"@example.com',
    "a(comment)@example.com",
    "a@[127.0.0.1]",
    "a\x00b@example.com",
    "a\tb@example.com",
    "a@b@example.com",
    "a..b@example.com",
    "a@example",
    "@example.com",
    "ab@",
    "x" * 65 + "@example.com",
    "a@" + "b" * 250 + ".com",
]


@pytest.mark.parametrize("address", MALFORMED)
def test_malformed_address_is_refused_before_ses(
    wallet_client: tuple[TestClient, User],  # noqa: F811
    mailbox: WalletMailbox,  # noqa: F811
    address: str,
) -> None:
    client, user = wallet_client
    response = client.post("/auth/wallet/email", data={"email": address, "csrf_token": _csrf(client)})
    assert response.status_code == 400, response.text
    assert "Enter a valid, non-disposable email address." in response.text
    assert mailbox.sent == []
    assert is_wallet_only_user(STORE.get_user(user.id))


def test_valid_address_still_sends(
    wallet_client: tuple[TestClient, User],  # noqa: F811
    mailbox: WalletMailbox,  # noqa: F811
) -> None:
    client, _user = wallet_client
    response = client.post(
        "/auth/wallet/email", data={"email": " First.Last+tag@Example.co.uk ", "csrf_token": _csrf(client)}
    )
    assert response.status_code == 200, response.text
    assert [message.to for message in mailbox.sent] == ["first.last+tag@example.co.uk"]


class _RejectingSes:
    def __init__(self, code: str) -> None:
        self.code = code
        self.calls: list[dict[str, Any]] = []

    def send_email(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        raise ClientError(
            {"Error": {"Code": self.code, "Message": "Extra route-addr"}}, "SendEmail"
        )


def _ses_service(monkeypatch: pytest.MonkeyPatch, code: str) -> _RejectingSes:
    service = EmailService(Settings(environment="local", ses_from_email="noreply@example.com"))
    ses = _RejectingSes(code)
    service._client = ses  # type: ignore[assignment]
    monkeypatch.setattr(email_verify, "get_email_service", lambda _settings: service)
    return ses


def test_ses_invalid_parameter_value_maps_to_400(
    wallet_client: tuple[TestClient, User],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, _user = wallet_client
    ses = _ses_service(monkeypatch, "InvalidParameterValue")
    with caplog.at_level(logging.DEBUG):
        response = client.post(
            "/auth/wallet/email", data={"email": "someone@example.com", "csrf_token": _csrf(client)}
        )
    assert response.status_code == 400, response.text
    assert "Enter a valid, non-disposable email address." in response.text
    assert len(ses.calls) == 1
    assert ses.calls[0]["Destination"] == {"ToAddresses": ["someone@example.com"]}
    # Logged for diagnosis, but below ERROR so it is not a Sentry event,
    # and without the raw recipient.
    rejected = [r for r in caplog.records if "email_send.address_rejected" in r.getMessage()]
    assert rejected and all(r.levelno < logging.ERROR for r in rejected)
    assert all("someone@example.com" not in r.getMessage() for r in caplog.records)


def test_other_ses_errors_still_raise(
    wallet_client: tuple[TestClient, User],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _user = wallet_client
    _ses_service(monkeypatch, "Throttling")
    with pytest.raises(ClientError):
        client.post("/auth/wallet/email", data={"email": "someone@example.com", "csrf_token": _csrf(client)})


@pytest.mark.parametrize("address", MALFORMED)
def test_sendable_address_rejects_malformed(address: str) -> None:
    assert sendable_address(address) is None


def test_sendable_address_returns_lowercase_bare_address() -> None:
    assert sendable_address("A.B+c@Example.COM") == "a.b+c@example.com"
