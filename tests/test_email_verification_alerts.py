"""The two email verification alerts (infra/email_verification_alerts.tf),
held to the lines they read: each filter's textPayload substrings are read
from the Terraform and matched against the lines the code writes, rendered by
the formatter whose output Cloud Run keeps as textPayload."""

from __future__ import annotations

import datetime as dt
import logging
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from trusted_router.config import Settings
from trusted_router.main import _ApplicationConsoleFormatter
from trusted_router.routes import ses_notifications
from trusted_router.services import verification_send_guard as send_guard

ROOT = Path(__file__).resolve().parents[1]
TERRAFORM = ROOT / "infra" / "email_verification_alerts.tf"


def _filters() -> dict[str, list[str]]:
    """Each local filter's textPayload substrings, as the Terraform carries them."""
    tf = TERRAFORM.read_text(encoding="utf-8")
    found: dict[str, list[str]] = {}
    for name, body in re.findall(r"\n  (email_verify_\w+_filter) = join\(\" AND \", \[\n(.*?)\n  \]\)", tf, re.S):
        found[name] = re.findall(r'"textPayload:\\"(.*?)\\""', body)
    assert set(found) == {
        "email_verify_breaker_filter", "email_verify_ceiling_filter", "email_verify_bounce_filter",
    }, found
    return found


def _matches(line: str, substrings: list[str]) -> bool:
    return bool(substrings) and all(part in line for part in substrings)


class _Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []
        self.setFormatter(_ApplicationConsoleFormatter("%(levelname)s %(name)s %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


@pytest.fixture
def rendered() -> Iterator[_Lines]:
    handler = _Lines()
    loggers = [logging.getLogger(name) for name in (send_guard.log.name, ses_notifications.log.name)]
    levels = [logger.level for logger in loggers]
    for logger in loggers:
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
    try:
        yield handler
    finally:
        for logger, level in zip(loggers, levels, strict=True):
            logger.setLevel(level)
            logger.removeHandler(handler)


def _bounce(bounce_type: str, mail_class: str) -> dict[str, Any]:
    return {
        "notificationType": "Bounce",
        "bounce": {"bounceType": bounce_type, "bouncedRecipients": [{"emailAddress": "x@example.org"}]},
        "mail": {"messageId": "ses-1", "tags": {"mail_class": [mail_class]}},
    }


def test_the_breaker_filter_matches_the_breaker_line_and_no_other(rendered: _Lines) -> None:
    breaker = _filters()["email_verify_breaker_filter"]
    assert send_guard.count_verification_bounce(
        Settings(environment="local", email_verify_bounce_breaker_threshold=1)
    )
    tripped = [line for line in rendered.lines if "breaker_tripped" in line]
    assert tripped == [
        "WARNING trusted_router.services.verification_send_guard "
        "email_verify.breaker_tripped threshold=1 window_seconds=3600 pause_seconds=3600"
    ]
    assert _matches(tripped[0], breaker)
    send_guard.log_refusal(send_guard.BREAKER_OPEN)
    assert not _matches(rendered.lines[-1], breaker)
    assert not _matches(tripped[0].replace("breaker_tripped ", "breaker_tripped_x "), breaker)
    assert not _matches(tripped[0].replace("WARNING", "INFO", 1), breaker)


def test_the_ceiling_filter_matches_the_ceiling_line_and_no_other(rendered: _Lines) -> None:
    ceiling = _filters()["email_verify_ceiling_filter"]
    settings = Settings(environment="local", email_verify_sends_per_hour=1)
    nobody = send_guard.ClientSource(None, None)
    at = dt.datetime(2026, 12, 2, 10, 15, tzinfo=dt.UTC)
    for _ in range(3):
        send_guard.budget_refusal(nobody, settings, at, trusted=lambda: False)
    reached = [line for line in rendered.lines if "global_ceiling_reached" in line]
    assert reached == [
        "WARNING trusted_router.services.verification_send_guard "
        "email_verify.global_ceiling_reached limit=1 window_seconds=3600"
    ]
    assert _matches(reached[0], ceiling)
    send_guard.log_refusal(send_guard.GLOBAL_RATE)
    assert not _matches(rendered.lines[-1], ceiling)
    assert not _matches(reached[0].replace("WARNING", "INFO", 1), ceiling)
    assert not any(_matches(line, ceiling) for line in rendered.lines if "breaker_tripped" in line)


def test_the_ceiling_policy_notifies_like_the_breaker() -> None:
    tf = TERRAFORM.read_text(encoding="utf-8")
    ceiling = tf.split('resource "google_monitoring_alert_policy" "email_verify_ceiling"', 1)[1].split("\nresource ", 1)[0]
    breaker = tf.split('resource "google_monitoring_alert_policy" "email_verify_breaker"', 1)[1].split("\nresource ", 1)[0]
    assert "filter = local.email_verify_ceiling_filter" in ceiling
    for setting in ('period = "3600s"', 'auto_close = "3600s"',
                    "notification_channels = [data.google_monitoring_notification_channel.security_alerts.name]"):
        assert setting in ceiling and setting in breaker


def test_the_bounce_filter_counts_permanent_verification_bounces_only(rendered: _Lines) -> None:
    bounces = _filters()["email_verify_bounce_filter"]
    for bounce_type, mail_class in (
        ("Permanent", "email_verification"),
        ("Transient", "email_verification"),
        ("Permanent", "email_in_use_notice"),
        ("Permanent", "receipt"),
    ):
        ses_notifications._log_feedback("Bounce", _bounce(bounce_type, mail_class), 1)
    assert [_matches(line, bounces) for line in rendered.lines] == [True, False, False, False]
    assert "x@example.org" not in " ".join(rendered.lines)


def test_the_bounce_policy_fires_at_five_in_any_hour_and_both_reach_a_channel() -> None:
    tf = TERRAFORM.read_text(encoding="utf-8")
    threshold = tf.split('resource "google_monitoring_alert_policy" "email_verify_bounces"', 1)[1]
    assert 'comparison      = "COMPARISON_GT"' in threshold
    assert "threshold_value = 4" in threshold
    assert 'alignment_period     = "3600s"' in threshold
    assert 'per_series_aligner   = "ALIGN_SUM"' in threshold
    assert "google_logging_metric.email_verify_permanent_bounces.name" in threshold
    assert tf.count("notification_channels = [data.google_monitoring_notification_channel.security_alerts.name]") == 3
    # The channel is read, not managed, and declared once in the root.
    declarations = [
        path.name for path in (ROOT / "infra").glob("*.tf")
        if 'data "google_monitoring_notification_channel" "security_alerts"' in path.read_text(encoding="utf-8")
    ]
    assert declarations == ["laptop_key_use_alert.tf"]
    # Additive: nothing here imports, moves or removes a resource.
    for block in ("import {", "moved {", "removed {"):
        assert block not in tf
