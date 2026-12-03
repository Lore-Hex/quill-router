"""The SES feedback route acts only on its own SNS topics.

A valid SNS signature proves only that AWS sent the message. Any AWS account
can create a topic, subscribe /internal/ses/notifications to it and publish
signed messages, so without a topic check a stranger could suppress any
recipient's mail with a fake bounce. These tests sign real messages with the
same self-signed certificate the signature tests use (tests/
test_ses_notifications.py), served as the SNS signing certificate, and run
them through the real verifier and the real route.
"""

from __future__ import annotations

import base64
import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from tests.test_ses_notifications import _bounce_message, _envelope, _self_signed_cert_and_key
from trusted_router import sns_verify
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.routes import ses_notifications
from trusted_router.storage import STORE

ROOT = Path(__file__).resolve().parents[1]
OURS = "arn:aws:sns:us-east-1:330422590279:ses-feedback"
STRANGERS = "arn:aws:sns:us-east-1:111122223333:ses-feedback"
REFUSED_LINE = "ses_notification.topic_refused reason=topic_not_allowed type={}"

Signer = Callable[[dict[str, Any]], dict[str, Any]]


@pytest.fixture
def sign(monkeypatch: pytest.MonkeyPatch) -> Signer:
    """Sign an envelope as AWS would (SignatureVersion 2) with a certificate
    the verifier fetches as the SNS signing certificate."""
    cert, key = _self_signed_cert_and_key()
    pem = cert.public_bytes(serialization.Encoding.PEM)
    monkeypatch.setattr(sns_verify, "_httpx_cert_fetcher", lambda _url: pem)

    def signed(envelope: dict[str, Any]) -> dict[str, Any]:
        fields = (
            sns_verify._NOTIFICATION_FIELDS if envelope["Type"] == "Notification"
            else sns_verify._SUBSCRIPTION_FIELDS
        )
        envelope = {**envelope, "SignatureVersion": "2", "Signature": ""}
        signature = key.sign(
            sns_verify._canonical_string(envelope, fields).encode("utf-8"),
            padding.PKCS1v15(), hashes.SHA256(),
        )
        envelope["Signature"] = base64.b64encode(signature).decode("ascii")
        # The signature is real: the verifier itself accepts it.
        sns_verify.verify_sns_message(envelope)
        return envelope

    return signed


@pytest.fixture
def no_confirmation(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    confirmed: list[str] = []
    monkeypatch.setattr(ses_notifications, "_confirm_subscription", confirmed.append)
    return confirmed


def _app(**overrides: Any) -> FastAPI:
    return create_app(Settings(environment="local", **overrides), init_observability=False)


def _refusals(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage() for r in caplog.records
        if r.name == ses_notifications.log.name and "topic_refused" in r.getMessage()
    ]


def _bounce(topic: str, recipient: str, message_id: str) -> dict[str, Any]:
    return _envelope(TopicArn=topic, MessageId=message_id, Message=_bounce_message([recipient]))


def _subscription(topic: str, message_id: str) -> dict[str, Any]:
    return _envelope(
        Type="SubscriptionConfirmation", TopicArn=topic, MessageId=message_id, Message="Hello",
        Token="token-1",  # noqa: S106 - an SNS confirmation token field, test value
        SubscribeURL="https://sns.us-east-1.amazonaws.com/?Action=ConfirmSubscription&Token=t",
    )


def test_a_signed_bounce_from_a_strangers_topic_is_refused_and_suppresses_nothing(
    sign: Signer, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=ses_notifications.log.name)
    client = TestClient(_app())
    response = client.post("/internal/ses/notifications", json=sign(_bounce(STRANGERS, "victim@example.org", "s-1")))
    assert response.status_code == 403
    assert "SNS topic is not allowed" in response.text
    assert not STORE.is_email_blocked("victim@example.org")
    # Nothing written for it: its message id was never claimed.
    assert STORE.record_sns_message_once("s-1") is True
    assert _refusals(caplog) == [REFUSED_LINE.format("Notification")]
    assert STRANGERS not in caplog.text


def test_the_same_signed_bounce_from_our_topic_is_applied(sign: Signer) -> None:
    client = TestClient(_app())
    response = client.post("/internal/ses/notifications", json=sign(_bounce(OURS, "gone@example.org", "o-1")))
    assert response.status_code == 200, response.text
    assert response.json()["data"]["blocked_count"] == 1
    assert STORE.is_email_blocked("gone@example.org")


def test_a_signed_subscription_to_a_strangers_topic_is_never_confirmed(
    sign: Signer, no_confirmation: list[str], caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=ses_notifications.log.name)
    client = TestClient(_app())
    response = client.post("/internal/ses/notifications", json=sign(_subscription(STRANGERS, "s-2")))
    assert response.status_code == 403
    assert no_confirmation == []
    assert _refusals(caplog) == [REFUSED_LINE.format("SubscriptionConfirmation")]


def test_a_signed_subscription_to_our_topic_is_confirmed(sign: Signer, no_confirmation: list[str]) -> None:
    client = TestClient(_app())
    response = client.post("/internal/ses/notifications", json=sign(_subscription(OURS, "o-2")))
    assert response.status_code == 200, response.text
    assert no_confirmation == ["https://sns.us-east-1.amazonaws.com/?Action=ConfirmSubscription&Token=t"]


def test_an_unsubscribe_from_a_strangers_topic_is_refused_too(sign: Signer) -> None:
    client = TestClient(_app())
    envelope = sign(_envelope(
        Type="UnsubscribeConfirmation", TopicArn=STRANGERS, MessageId="s-3", Message="Bye",
        Token="token-2",  # noqa: S106 - an SNS confirmation token field, test value
        SubscribeURL="https://sns.us-east-1.amazonaws.com/?Action=ConfirmSubscription&Token=u",
    ))
    assert client.post("/internal/ses/notifications", json=envelope).status_code == 403
    assert STORE.record_sns_message_once("s-3") is True


def test_every_listed_topic_is_accepted_and_no_other(sign: Signer) -> None:
    second = "arn:aws:sns:eu-west-1:330422590279:ses-feedback-eu"
    client = TestClient(_app(ses_feedback_topic_arns=f" {OURS} , {second} "))
    for n, topic in enumerate((OURS, second)):
        response = client.post("/internal/ses/notifications", json=sign(_bounce(topic, f"r{n}@example.org", f"m-{n}")))
        assert response.status_code == 200, response.text
    assert client.post("/internal/ses/notifications",
                       json=sign(_bounce(STRANGERS, "r9@example.org", "m-9"))).status_code == 403


def test_the_signature_is_checked_before_the_topic(sign: Signer, caplog: pytest.LogCaptureFixture) -> None:
    """A forged message from an unknown topic still gets the signature
    refusal (scripts/verify_webhook_signatures.py posts exactly that), and
    the topic line is written only for messages AWS really signed."""
    caplog.set_level(logging.INFO, logger=ses_notifications.log.name)
    client = TestClient(_app())
    forged = {**_bounce("arn:aws:sns:us-east-1:000000000000:tr-signature-check", "x@example.org", "f-1"),
              "SignatureVersion": "2", "Signature": base64.b64encode(b"not a signature").decode()}
    response = client.post("/internal/ses/notifications", json=forged)
    assert response.status_code == 403
    assert "SNS signature verification failed" in response.text
    assert _refusals(caplog) == []


def test_the_default_is_the_topic_the_infra_publishes_to() -> None:
    infra = (ROOT / "infra" / "ses_notices.tf").read_text(encoding="utf-8")
    match = re.search(r'ses_feedback_topic_arn\s*=\s*"([^"]+)"', infra)
    assert match is not None
    assert Settings(environment="local").ses_feedback_topic_arn_set == frozenset({match[1]}) == frozenset({OURS})


def test_every_ses_event_destination_in_infra_publishes_to_an_allowed_topic() -> None:
    """A configuration set that sends feedback to a topic outside the
    allowlist would have its bounces refused and stop suppressing."""
    infra = {path.name: path.read_text(encoding="utf-8") for path in (ROOT / "infra").glob("*.tf")}
    local = re.search(r'ses_feedback_topic_arn\s*=\s*"([^"]+)"', infra["ses_notices.tf"])
    assert local is not None
    allowed = Settings(environment="local").ses_feedback_topic_arn_set
    destinations = [
        (name, value.strip())
        for name, text in infra.items()
        for value in re.findall(r"sns_destination\s*\{\s*topic_arn\s*=\s*([^\n]+)", text)
    ]
    assert destinations, "no SES SNS destinations found"
    for name, value in destinations:
        topic = local[1] if value == "local.ses_feedback_topic_arn" else value.strip('"')
        assert topic in allowed, (name, value)


@pytest.mark.parametrize("value", ["", " , ", "ses-feedback", "arn:aws:sqs:us-east-1:330422590279:q",
                                   f"{OURS},not-an-arn"])
def test_an_empty_or_malformed_allowlist_refuses_to_start(value: str) -> None:
    with pytest.raises(ValidationError, match="TR_SES_FEEDBACK_TOPIC_ARNS"):
        Settings(environment="local", ses_feedback_topic_arns=value)
