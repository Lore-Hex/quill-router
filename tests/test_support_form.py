from __future__ import annotations

import logging
import re
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from trusted_router.config import Settings
from trusted_router.routes import public as public_routes
from trusted_router.services.email import EmailMessage, EmailService
from trusted_router.services.support_mail import support_display
from trusted_router.storage import STORE


@pytest.fixture(autouse=True)
def reset_support_rate_limit() -> None:
    public_routes._INQUIRY_HITS.clear()
    public_routes._INQUIRY_GLOBAL_HITS.clear()


def _payload(**overrides: str) -> dict[str, str]:
    payload = {
        "name": "Ada Lovelace",
        "email": "ada@example.com",
        "category": "api",
        "request_id": "req_support_123",
        "subject": "Streaming request failed",
        "message": "The request returned 503 at 12:05 UTC.",
        "website": "",
    }
    payload.update(overrides)
    return payload


def test_inquiry_delivery_has_a_process_wide_cost_ceiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(public_routes, "_INQUIRY_GLOBAL_MAX_PER_WINDOW", 2)

    assert public_routes._inquiry_rate_ok("198.51.100.1", now=100.0)
    assert public_routes._inquiry_rate_ok("198.51.100.2", now=100.0)
    assert not public_routes._inquiry_rate_ok("198.51.100.3", now=100.0)
    assert public_routes._inquiry_rate_ok(
        "198.51.100.3",
        now=100.0 + public_routes._INQUIRY_WINDOW_SECONDS + 1,
    )


@pytest.mark.parametrize(
    ("category", "label"), [("api", "API and routing"), ("model", "Model request")]
)
def test_support_submission_sends_to_help_with_reply_to(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    category: str,
    label: str,
) -> None:
    sent_messages: list[EmailMessage] = []

    class FakeEmailService:
        def send(self, message: EmailMessage) -> bool:
            sent_messages.append(message)
            return True

    monkeypatch.setattr(
        public_routes,
        "get_email_service",
        lambda _settings: FakeEmailService(),
    )
    support_text = "Sensitive support marker that must not enter application logs."
    with caplog.at_level(logging.INFO, logger="trusted_router.routes.public"):
        response = client.post(
            "/support/inquiry",
            json=_payload(category=category, message=support_text, verified_account_email="fake@example.com"),
        )

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert len(sent_messages) == 1
    message = sent_messages[0]
    assert message.to == "help@trustedrouter.com"
    assert message.reply_to == "ada@example.com"
    assert "Verified account email: (not verified for this request)" in message.text_body
    assert "fake@example.com" not in message.text_body
    assert re.fullmatch(rf"TrustedRouter support: {label} \[[0-9a-f]{{16}}\]", message.subject)
    assert "Subject: Streaming request failed" in message.text_body
    assert "req_support_123" in message.text_body
    assert support_text in message.text_body
    assert all(support_text not in record.getMessage() for record in caplog.records)
    assert any(
        record.getMessage().startswith(f"support_inquiry.sent category={category} ")
        for record in caplog.records
    )


@pytest.mark.parametrize("verified", [True, False])
def test_console_support_separates_session_email_from_contact(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, verified: bool,
) -> None:
    sent: list[EmailMessage] = []

    class Mail:
        def send(self, message: EmailMessage) -> bool:
            sent.append(message)
            return True

    monkeypatch.setattr(public_routes, "get_email_service", lambda _: Mail())
    user = STORE.ensure_user("account@example.org", email_verified=verified)
    token, _ = STORE.create_auth_session(
        user_id=user.id, workspace_id=STORE.list_workspaces_for_user(user.id)[0].id,
        state="active", provider="test", label="support", ttl_seconds=600,
    )
    client.cookies.set("tr_session", token)
    for origin, expected in [("https://other.example", 403), (str(client.base_url).rstrip("/"), 200)]:
        response = client.post("/console/support/inquiry", headers={"Origin": origin},
                               json=_payload(verified_account_email="fake@example.com"))
        assert response.status_code == expected
    assert response.json() == {"ok": True}
    assert len(sent) == 1
    assert sent[0].to == "help@trustedrouter.com"
    assert sent[0].reply_to == "ada@example.com"
    assert "fake@example.com" not in sent[0].text_body
    assert "account@example.org" not in sent[0].text_body
    expected_email = "account [at] example [dot] org" if verified else "(not verified for this request)"
    assert sent[0].text_body.splitlines()[2] == f"Verified account email: {expected_email}"
    assert "account@example.org" not in caplog.text


def test_console_support_rejects_stale_or_forged_session_before_sending(client: TestClient) -> None:
    client.cookies.set("tr_signed_in", "1")
    client.cookies.set("tr_session", "expired-or-invalid")
    response = client.post("/console/support/inquiry", headers={"Origin": "http://testserver"}, json=_payload(), follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "/?reason=signin"


def test_feature_request_uses_the_support_delivery_path(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent_messages: list[EmailMessage] = []

    class FakeEmailService:
        def send(self, message: EmailMessage) -> bool:
            sent_messages.append(message)
            return True

    monkeypatch.setattr(
        public_routes,
        "get_email_service",
        lambda _settings: FakeEmailService(),
    )

    response = client.post(
        "/support/inquiry",
        json=_payload(
            category="feature",
            subject="Add a route comparison export",
            message="Please add a machine-readable comparison export.",
        ),
    )

    assert response.status_code == 200
    assert len(sent_messages) == 1
    message = sent_messages[0]
    assert message.to == "help@trustedrouter.com"
    assert re.fullmatch(r"TrustedRouter support: Feature request \[[0-9a-f]{16}\]", message.subject)
    assert "Subject: Add a route comparison export" in message.text_body


def test_support_mail_defangs_all_fields_in_the_actual_ses_payload(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ses = Mock()
    ses.send_email.return_value = {"MessageId": "test-only"}

    def get_service(settings: Settings) -> EmailService:
        mail = EmailService(settings.model_copy(update={"ses_from_email": "support-form@example.com"}))
        monkeypatch.setattr(mail, "_client", ses)
        return mail

    monkeypatch.setattr(public_routes, "get_email_service", get_service)
    response = client.post("/support/inquiry", json=_payload(
        name="Ada\r\nwww.name.example",
        email="Help+Reply@contact.example.com",
        request_id="//ticket.example/123",
        subject="Read https://subject.example now",
        message='[read](https://body.example)\n<a href="https://markup.example">Read</a>',
    ))
    assert response.status_code == 200
    ses.send_email.assert_called_once()
    envelope = ses.send_email.call_args.kwargs
    assert envelope["Destination"] == {"ToAddresses": ["help@trustedrouter.com"]}
    assert envelope["ReplyToAddresses"] == ["Help+Reply@contact.example.com"]
    content = envelope["Message"]
    assert re.fullmatch(r"TrustedRouter support: API and routing \[[0-9a-f]{16}\]", content["Subject"]["Data"])
    assert set(content["Body"]) == {"Text"}
    body = content["Body"]["Text"]["Data"]
    for fragment in ("Ada www [dot] name", "Help+Reply [at] contact", "ticket [dot] example",
                     "subject [dot] example", "body [dot] example", "markup [dot] example"):
        assert fragment in body
    for syntax in ("@", ".example", "://", "//", "<a", "</", "\r"):
        assert syntax not in body


@pytest.mark.parametrize("value", [
    "www\uff0eexample\u3002org", "https\uff1a\uff0f\uff0ffullwidth\uff61example",
    "mailto:person@example.org", "custom:identifier", "file:///reports",
    r"\\\\files.example\share", "//[2001:db8::1]:80", "http://192.0.2.1",
    "a\u202eb\u200b.example", "&#46;%2f",
])
def test_support_display_breaks_address_syntax(value: str) -> None:
    display = support_display(value)
    assert not set(".@:/\\<>&%\u202e\u200b").intersection(display)


@pytest.mark.parametrize(
    "overrides",
    (
        {"name": ""},
        {"email": "not-an-email"},
        {"email": "Ada<ada@example.com>"},
        {"email": "ada@example.com,another@example.org"},
        {"email": "ada@example.com\r\nBcc:other@example.org"},
        {"subject": ""},
        {"message": ""},
        {"category": "unsupported"},
    ),
)
def test_support_submission_rejects_invalid_fields(
    client: TestClient,
    overrides: dict[str, str],
) -> None:
    response = client.post("/support/inquiry", json=_payload(**overrides))

    assert response.status_code == 422
    assert response.json() == {"ok": False, "error": "missing_fields"}


def test_support_honeypot_is_accepted_without_sending(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FailingIfCalledEmailService:
        def send(self, _message: EmailMessage) -> bool:
            raise AssertionError("honeypot submission must not send email")

    monkeypatch.setattr(
        public_routes,
        "get_email_service",
        lambda _settings: FailingIfCalledEmailService(),
    )

    response = client.post(
        "/support/inquiry",
        json=_payload(website="https://spam.example"),
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_support_delivery_failure_tells_user_to_use_email(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class RefusingEmailService:
        def send(self, _message: EmailMessage) -> bool:
            return False

    monkeypatch.setattr(
        public_routes,
        "get_email_service",
        lambda _settings: RefusingEmailService(),
    )

    response = client.post("/support/inquiry", json=_payload())

    assert response.status_code == 503
    assert response.json() == {"ok": False, "error": "delivery_unavailable"}


def test_support_submission_is_rate_limited(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeEmailService:
        def send(self, _message: EmailMessage) -> bool:
            return True

    monkeypatch.setattr(
        public_routes,
        "get_email_service",
        lambda _settings: FakeEmailService(),
    )

    for index in range(5):
        response = client.post(
            "/support/inquiry",
            json=_payload(subject=f"Support request {index}"),
        )
        assert response.status_code == 200

    limited = client.post("/support/inquiry", json=_payload())
    assert limited.status_code == 429
    assert limited.json() == {"ok": False, "error": "rate_limited"}
