from __future__ import annotations

import asyncio
import logging
import random
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from trusted_router import provider_lifecycle
from trusted_router.catalog_data import ModelEndpoint
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.provider_lifecycle import _Retirement
from trusted_router.services import retirement_notices as notices
from trusted_router.services.email import EmailMessage, EmailService
from trusted_router.storage import STORE

NOW = datetime(2026, 9, 1, 12, tzinfo=UTC)
MODEL = "deepseek/deepseek-v4-flash"


class CapturingEmailService(EmailService):
    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self.messages: list[EmailMessage] = []
        self.accepted = True
        self.error = False
        self._lock = threading.Lock()

    def send(self, message: EmailMessage) -> bool:
        with self._lock:
            self.messages.append(message)
        if self.error:
            raise RuntimeError("send failed")
        return self.accepted


@pytest.fixture
def setup_notice(monkeypatch, test_settings):
    settings = test_settings.model_copy(update={"retirement_notices_mode": "send"})
    retirement = _Retirement("tinfoil", frozenset({MODEL}), frozenset({"upstream"}), NOW + timedelta(days=14))
    monkeypatch.setattr(provider_lifecycle, "_RETIREMENTS", (retirement,))
    endpoints = {
        "tinfoil": ModelEndpoint("tinfoil", MODEL, "tinfoil", "Credits", "upstream"),
        "near-ai": ModelEndpoint("near-ai", MODEL, "near-ai", "Credits", "upstream"),
    }
    monkeypatch.setattr(notices, "MODEL_ENDPOINTS", endpoints)
    user = STORE.ensure_user("owner@example.com", email_verified=True)
    workspace = STORE.create_workspace(user.id, "Private workspace name")
    analytics = SimpleNamespace(route_workspaces=Mock(return_value=[workspace.id]))
    email = CapturingEmailService(settings)
    return SimpleNamespace(
        settings=settings, retirement=retirement, endpoints=endpoints, user=user,
        workspace=workspace, analytics=analytics, email=email, sleep=Mock(),
    )


def run(case, *, now=NOW):
    return notices.run_retirement_notice_pass(
        case.settings, now=now, analytics=case.analytics, email_service=case.email, sleep=case.sleep,
    )


def test_send_groups_models_and_retirements_per_workspace_and_retries_once(setup_notice, monkeypatch):
    case = setup_notice
    second_model = "qwen/qwen3.6-27b"
    first = replace(case.retirement, model_ids=frozenset({MODEL, second_model}))
    second = replace(case.retirement, provider="near-ai", effective_at=NOW + timedelta(days=16))
    monkeypatch.setattr(provider_lifecycle, "_RETIREMENTS", (first, second))
    result = run(case)
    assert result == notices.RetirementNoticePassResult(workspaces=1, claimed=2, sent=1)
    assert run(case, now=NOW + timedelta(days=1)) == notices.RetirementNoticePassResult(workspaces=1)
    assert len(case.email.messages) == 1
    message = case.email.messages[0]
    assert message.to == "owner@example.com"
    assert message.mail_class == "retirement_notice"
    assert message.sender_profile == "notices"
    assert message.text_body.count("retires at") == 3
    assert second_model in message.text_body
    assert "Tinfoil (tinfoil)" in message.text_body
    assert "2026-09-15 12:00:00 UTC" in message.text_body
    assert "2026-09-17 12:00:00 UTC" in message.text_body
    assert "last 30 days" in message.text_body
    assert "/models" in message.text_body
    assert case.workspace.id in message.text_body
    assert message.html_body.count("<li>") == 3
    assert len(case.analytics.route_workspaces.call_args_list) == 6
    assert case.analytics.route_workspaces.call_args_list[0].kwargs == {
        "provider": "tinfoil", "model": MODEL,
        "start_at": (NOW - timedelta(days=30, hours=2)).isoformat(), "end_at": NOW.isoformat(),
    }


def test_concurrent_passes_claim_the_entire_group(setup_notice, monkeypatch):
    case = setup_notice
    monkeypatch.setattr(provider_lifecycle, "_RETIREMENTS", (
        case.retirement, replace(case.retirement, provider="near-ai"),
    ))
    barrier = threading.Barrier(6)

    def concurrent_run(days):
        barrier.wait()
        # A day apart, so each pass discovers and the claims are what decide.
        return run(case, now=NOW + timedelta(days=days))

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(concurrent_run, range(6)))
    assert sum(result.sent for result in results) == 1
    assert sum(result.claimed for result in results) == 2
    assert len(case.email.messages) == 1
    assert case.email.messages[0].text_body.count("retires at") == 2


def test_each_workspace_only_hears_about_the_models_it_used(setup_notice, monkeypatch):
    case = setup_notice
    other_model = "qwen/qwen3.6-27b"
    second_user = STORE.ensure_user("second@example.com", email_verified=True)
    second = STORE.create_workspace(second_user.id, "Second")
    retirement = replace(case.retirement, model_ids=frozenset({MODEL, other_model}))
    monkeypatch.setattr(provider_lifecycle, "_RETIREMENTS", (retirement,))
    case.analytics.route_workspaces.side_effect = lambda **kwargs: (
        [case.workspace.id] if kwargs["model"] == MODEL else [second.id]
    )
    assert run(case) == notices.RetirementNoticePassResult(workspaces=2, claimed=2, sent=2)
    messages = {message.to: message.text_body for message in case.email.messages}
    assert MODEL in messages["owner@example.com"]
    assert other_model not in messages["owner@example.com"]
    assert other_model in messages["second@example.com"]
    assert MODEL not in messages["second@example.com"]


@pytest.mark.parametrize("error", [False, True])
def test_delivery_failure_remains_claimed(setup_notice, error):
    case = setup_notice
    case.email.accepted = False
    case.email.error = error
    first = run(case)
    assert first.claimed == 1
    assert first.sent == 0
    assert first.failed == 1
    case.email.accepted = True
    case.email.error = False
    assert run(case, now=NOW + timedelta(days=1)).claimed == 0
    assert len(case.email.messages) == 1


def test_claim_is_durable_before_send(setup_notice):
    case = setup_notice
    original_send = case.email.send

    def check_claim(message):
        assert STORE.claim_retirement_notices(
            case.workspace.id, [case.retirement.notice_id], occurred_at=NOW.isoformat(),
        ) == []
        return original_send(message)

    case.email.send = check_claim
    assert run(case).sent == 1


@pytest.mark.parametrize(("until", "expected"), [
    (timedelta(days=-1), 0), (timedelta(0), 0),
    (timedelta(hours=1, microseconds=-1), 0), (timedelta(hours=1), 1),
    (timedelta(days=45), 1), (timedelta(days=45, microseconds=1), 0),
])
def test_timing_window_edges(setup_notice, monkeypatch, until, expected):
    case = setup_notice
    monkeypatch.setattr(provider_lifecycle, "_RETIREMENTS", (replace(case.retirement, effective_at=NOW + until),))
    assert run(case).sent == expected
    assert len(case.email.messages) == expected
    assert case.analytics.route_workspaces.call_count == expected


def test_off_does_no_discovery_or_claiming(setup_notice):
    case = setup_notice
    case.settings.retirement_notices_mode = "off"
    assert run(case) == notices.RetirementNoticePassResult()
    case.analytics.route_workspaces.assert_not_called()
    assert case.email.messages == []
    assert STORE.in_memory_target.retirement_notices == {}


def test_preview_sends_only_one_operator_summary_without_customer_claims(setup_notice):
    case = setup_notice
    second_user = STORE.ensure_user("second@example.com", email_verified=True)
    second_workspace = STORE.create_workspace(second_user.id, "Second secret workspace")
    case.analytics.route_workspaces.return_value.append(second_workspace.id)
    case.settings.retirement_notices_mode = "preview"
    case.settings.retirement_notices_preview_email = "operator@example.com"
    with ThreadPoolExecutor(max_workers=4) as pool:
        # An hour apart, so each pass discovers and the preview's claim decides.
        results = list(pool.map(lambda hours: run(case, now=NOW + timedelta(hours=hours)), range(4)))
    assert sum(result.preview_sent for result in results) == 1
    assert sum(result.sent for result in results) == 0
    [message] = case.email.messages
    assert message.to == "operator@example.com"
    assert message.mail_class == "retirement_notice_preview"
    assert message.text_body.count("1 eligible recipients") == 2
    for workspace in (case.workspace, second_workspace):
        assert workspace.id in message.text_body
        assert workspace.name not in message.text_body
    assert MODEL in message.text_body
    assert "2026-09-15 12:00:00 UTC" in message.text_body
    assert "fail over automatically" in message.text_body
    assert "owner@example.com" not in message.text_body
    assert "second@example.com" not in message.text_body
    assert STORE.in_memory_target.retirement_notices == {}
    assert run(case, now=NOW + timedelta(days=1)).preview_sent == 1
    case.settings.retirement_notices_mode = "send"
    assert run(case).sent == 2


def test_preview_without_operator_logs_ids_only(setup_notice, caplog):
    case = setup_notice
    case.settings.retirement_notices_mode = "preview"
    case.settings.retirement_notices_preview_email = None
    with caplog.at_level(logging.INFO):
        assert run(case).sent == 0
    assert case.email.messages == []
    assert case.workspace.id in caplog.text
    assert "1 eligible recipients" in caplog.text
    assert case.workspace.name not in caplog.text
    assert case.user.email not in caplog.text


def test_empty_preview_sends_nothing(setup_notice, monkeypatch):
    case = setup_notice
    case.settings.retirement_notices_mode = "preview"
    case.settings.retirement_notices_preview_email = "operator@example.com"
    monkeypatch.setattr(provider_lifecycle, "_RETIREMENTS", ())
    assert run(case).preview_sent == 0
    assert case.email.messages == []
    case.analytics.route_workspaces.assert_not_called()


def test_only_eligible_owners_and_admins_receive_notices(setup_notice):
    case = setup_notice
    for email, role in [
        ("admin@example.com", "admin"), ("member@example.com", "member"),
        ("blocked@example.com", "admin"),
        ("disabled@example.com", "admin"), ("suspended@example.com", "admin"),
        ("unverified@example.com", "admin"), ("no-email@example.com", "admin"),
    ]:
        [member] = STORE.add_members(case.workspace.id, [email], role)
        user = STORE.get_user(member.user_id)
        user.email_verified = email != "unverified@example.com"
        user.disabled = email == "disabled@example.com"
        user.suspended = email == "suspended@example.com"
        if email == "no-email@example.com":
            user.email = None
    STORE.block_email_sending(email="BLOCKED@example.com", reason="complaint")
    assert run(case).sent == 2
    assert sorted(message.to for message in case.email.messages) == ["admin@example.com", "owner@example.com"]


@pytest.mark.parametrize("state", ["deleted", "federated_home", "missing", "blocked"])
def test_no_eligible_recipient_does_not_claim(setup_notice, state):
    case = setup_notice
    if state == "missing":
        case.analytics.route_workspaces.return_value = ["ws-missing"]
    elif state == "blocked":
        STORE.block_email_sending(email=case.user.email, reason="bounce")
    else:
        setattr(case.workspace, state, True if state == "deleted" else "aws")
    assert run(case) == notices.RetirementNoticePassResult(workspaces=1)
    assert case.email.messages == []
    assert STORE.in_memory_target.retirement_notices == {}


def test_analytics_failure_does_not_consume_notices(setup_notice):
    case = setup_notice
    case.analytics.route_workspaces.side_effect = RuntimeError("analytics unavailable")
    with pytest.raises(RuntimeError, match="analytics unavailable"):
        run(case)
    assert STORE.in_memory_target.retirement_notices == {}
    assert case.email.messages == []


def test_one_discovery_per_hour_for_the_fleet(setup_notice):
    case = setup_notice
    inside, release = threading.Event(), threading.Event()

    def discover(**_):
        # Only the first discovery waits, so a second one fails the count
        # below at once instead of waiting here.
        if not inside.is_set():
            inside.set()
            assert release.wait(timeout=60)  # hang guard only
        return [case.workspace.id]

    case.analytics.route_workspaces.side_effect = discover
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(run, case)
        try:
            assert inside.wait(timeout=60)  # hang guard only
            # Another instance starts while the first discovers: the hour is claimed.
            second = run(case, now=NOW + timedelta(minutes=5))
        finally:
            release.set()
        assert second == notices.RetirementNoticePassResult()
        assert first.result(timeout=60).sent == 1
    assert case.analytics.route_workspaces.call_count == 1
    # Later in the same hour: no analytics read at all.
    assert run(case, now=NOW + timedelta(minutes=59)) == notices.RetirementNoticePassResult()
    assert case.analytics.route_workspaces.call_count == 1
    # The next hour discovers again; the customer claim keeps it to one mail.
    assert run(case, now=NOW + timedelta(hours=1)) == notices.RetirementNoticePassResult(workspaces=1)
    assert case.analytics.route_workspaces.call_count == 2
    assert len(case.email.messages) == 1


@pytest.mark.parametrize("mode", ["send", "preview"])
def test_a_workspace_first_seen_after_a_discovery_is_found_the_next_hour(setup_notice, mode):
    case = setup_notice
    case.settings.retirement_notices_mode = mode
    case.settings.retirement_notices_preview_email = "operator@example.com"
    case.analytics.route_workspaces.side_effect = [[], [case.workspace.id]]
    assert run(case) == notices.RetirementNoticePassResult()
    assert case.email.messages == []
    later = run(case, now=NOW + timedelta(hours=1))
    assert (later.preview_sent if mode == "preview" else later.sent) == 1
    assert len(case.email.messages) == 1


def test_the_last_discovery_before_notices_stop_tells_a_workspace_seen_since_the_one_before(setup_notice, monkeypatch):
    case = setup_notice
    # Cutover at 15:30, so notices stop at 14:30.
    monkeypatch.setattr(provider_lifecycle, "_RETIREMENTS", (
        replace(case.retirement, effective_at=NOW + timedelta(hours=3, minutes=30)),
    ))
    case.analytics.route_workspaces.side_effect = [[], [case.workspace.id]]
    assert run(case, now=NOW + timedelta(hours=1, minutes=50)) == notices.RetirementNoticePassResult()
    assert run(case, now=NOW + timedelta(hours=2, minutes=20)).sent == 1
    assert len(case.email.messages) == 1
    # The closing hours are like any other: another pass in the hour reads nothing.
    assert run(case, now=NOW + timedelta(hours=2, minutes=25)) == notices.RetirementNoticePassResult()
    # Once notices stop, a pass reads nothing.
    assert run(case, now=NOW + timedelta(hours=3, minutes=5)) == notices.RetirementNoticePassResult()
    assert case.analytics.route_workspaces.call_count == 2


def test_a_revision_that_knows_other_routes_discovers_in_the_same_hour(setup_notice, monkeypatch):
    case = setup_notice
    case.analytics.route_workspaces.return_value = []
    assert run(case) == notices.RetirementNoticePassResult()
    assert case.analytics.route_workspaces.call_count == 1
    # A rollout brings a retirement added at short notice: the new revision
    # discovers in the same hour, once, and the old one does not again.
    added = _Retirement("near-ai", frozenset({MODEL}), frozenset({"upstream"}), NOW + timedelta(hours=3))
    old = provider_lifecycle._RETIREMENTS
    monkeypatch.setattr(provider_lifecycle, "_RETIREMENTS", (*old, added))
    case.analytics.route_workspaces.return_value = [case.workspace.id]
    assert run(case, now=NOW + timedelta(minutes=20)).sent == 1
    calls = case.analytics.route_workspaces.call_count
    assert calls == 3
    assert run(case, now=NOW + timedelta(minutes=40)) == notices.RetirementNoticePassResult()
    monkeypatch.setattr(provider_lifecycle, "_RETIREMENTS", old)
    assert run(case, now=NOW + timedelta(minutes=50)) == notices.RetirementNoticePassResult()
    assert case.analytics.route_workspaces.call_count == calls


def test_preview_reads_nothing_after_the_days_preview(setup_notice):
    case = setup_notice
    case.settings.retirement_notices_mode = "preview"
    case.settings.retirement_notices_preview_email = "operator@example.com"
    case.analytics.route_workspaces.return_value = [case.workspace.id]
    assert run(case).preview_sent == 1
    assert run(case, now=NOW + timedelta(hours=1)) == notices.RetirementNoticePassResult()
    assert case.analytics.route_workspaces.call_count == 1
    assert run(case, now=NOW + timedelta(days=1)).preview_sent == 1
    assert case.analytics.route_workspaces.call_count == 2


def test_a_failed_pass_retries_itself_in_its_hour(setup_notice):
    case = setup_notice
    case.analytics.route_workspaces.side_effect = [RuntimeError("analytics unavailable"), [case.workspace.id]]
    assert run(case).sent == 1
    assert case.sleep.call_args_list == [call(60.0)]
    # It held the hour, so the hour's other passes read nothing.
    assert run(case, now=NOW + timedelta(minutes=59)) == notices.RetirementNoticePassResult()
    assert case.analytics.route_workspaces.call_count == 2


def test_a_pass_tries_three_times_then_leaves_the_next_hour(setup_notice):
    case = setup_notice
    case.analytics.route_workspaces.side_effect = RuntimeError("analytics unavailable")
    with pytest.raises(RuntimeError, match="analytics unavailable"):
        run(case)
    assert case.analytics.route_workspaces.call_count == 3
    assert case.sleep.call_args_list == [call(60.0), call(60.0)]
    assert run(case, now=NOW + timedelta(minutes=59)) == notices.RetirementNoticePassResult()
    assert case.analytics.route_workspaces.call_count == 3
    case.analytics.route_workspaces.side_effect = None
    assert run(case, now=NOW + timedelta(hours=1)).sent == 1


def test_a_pass_that_fails_after_its_claims_sends_nothing_twice(setup_notice, monkeypatch):
    case = setup_notice
    second_user = STORE.ensure_user("second@example.com", email_verified=True)
    second = STORE.create_workspace(second_user.id, "Second")
    case.analytics.route_workspaces.return_value = [case.workspace.id, second.id]
    claim = type(STORE.target).claim_retirement_notices
    claims: list[str] = []

    def store_fails_on_the_second_claim(store, workspace_id, *args, **kwargs):
        claims.append(workspace_id)
        if len(claims) == 2:
            raise RuntimeError("store unavailable")
        return claim(store, workspace_id, *args, **kwargs)

    monkeypatch.setattr(type(STORE.target), "claim_retirement_notices", store_fails_on_the_second_claim)
    # The retry finds the first workspace's notices claimed and sends the rest;
    # the pass counts what each attempt sent.
    assert run(case).sent == 2
    assert sorted(message.to for message in case.email.messages) == ["owner@example.com", "second@example.com"]
    assert case.analytics.route_workspaces.call_count == 1
    # The second claim failed once and the pass retried: both workspaces were claimed again.
    assert len(claims) == 4 and claims[:2] == claims[2:]
    case.sleep.assert_called_once_with(notices._DISCOVERY_RETRY_SECONDS)


def test_a_retry_keeps_the_discovery_that_completed(setup_notice, monkeypatch):
    case = setup_notice
    recipients = notices._recipients
    calls: list[str] = []

    def lookup_fails_once(workspace_id, service):
        calls.append(workspace_id)
        if len(calls) == 1:
            raise RuntimeError("store unavailable")
        return recipients(workspace_id, service)

    monkeypatch.setattr(notices, "_recipients", lookup_fails_once)
    assert run(case).sent == 1
    # The retry tells what the first attempt found; it does not read analytics again.
    assert case.analytics.route_workspaces.call_count == 1


def test_a_retry_after_the_notices_stopped_sends_nothing(setup_notice, monkeypatch):
    case = setup_notice
    soon = replace(case.retirement, effective_at=NOW + timedelta(hours=1, seconds=30))
    monkeypatch.setattr(provider_lifecycle, "_RETIREMENTS", (soon,))
    elapsed = [0.0]
    monkeypatch.setattr(notices, "pass_clock", lambda: elapsed[0])
    case.sleep.side_effect = lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds)
    claim = type(STORE.target).claim_retirement_notices
    claims: list[str] = []

    def store_fails_on_the_first_claim(store, workspace_id, *args, **kwargs):
        claims.append(workspace_id)
        if len(claims) == 1:
            raise RuntimeError("store unavailable")
        return claim(store, workspace_id, *args, **kwargs)

    monkeypatch.setattr(type(STORE.target), "claim_retirement_notices", store_fails_on_the_first_claim)
    # The retry comes a minute later, when the cutover is under an hour away.
    assert run(case) == notices.RetirementNoticePassResult(workspaces=1)
    assert claims == [case.workspace.id]
    assert case.email.messages == []


@pytest.mark.parametrize(("claim_seconds", "sent"), [(1.0, 1), (3.0, 0)])
def test_a_retry_counts_the_time_before_the_hour_claim(setup_notice, monkeypatch, claim_seconds, sent):
    case = setup_notice
    soon = replace(case.retirement, effective_at=NOW + timedelta(hours=1, seconds=62))
    monkeypatch.setattr(provider_lifecycle, "_RETIREMENTS", (soon,))
    elapsed = [0.0]
    monkeypatch.setattr(notices, "pass_clock", lambda: elapsed[0])
    case.sleep.side_effect = lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds)
    hold = type(STORE.target).record_webhook_event_once

    def slow_hour_claim(store, *args, **kwargs):
        elapsed[0] += claim_seconds
        return hold(store, *args, **kwargs)

    claim = type(STORE.target).claim_retirement_notices
    claims: list[str] = []

    def store_fails_on_the_first_claim(store, workspace_id, *args, **kwargs):
        claims.append(workspace_id)
        if len(claims) == 1:
            raise RuntimeError("store unavailable")
        return claim(store, workspace_id, *args, **kwargs)

    monkeypatch.setattr(type(STORE.target), "record_webhook_event_once", slow_hour_claim)
    monkeypatch.setattr(type(STORE.target), "claim_retirement_notices", store_fails_on_the_first_claim)
    # The notices stop 62 s after the pass's time. The retry begins the hour
    # claim's time plus a minute after it: before the stop after a 1 s claim,
    # after it after a 3 s one.
    assert run(case).sent == sent
    assert len(case.email.messages) == sent


def test_partial_analytics_discovery_is_not_sent_or_claimed(setup_notice, monkeypatch):
    case = setup_notice
    monkeypatch.setattr(provider_lifecycle, "_RETIREMENTS", (
        case.retirement, replace(case.retirement, provider="near-ai"),
    ))
    # The first route is read once and kept; each of the pass's three attempts fails on the second.
    case.analytics.route_workspaces.side_effect = [[case.workspace.id]] + [RuntimeError("query failed")] * 3
    with pytest.raises(RuntimeError, match="query failed"):
        run(case)
    assert case.analytics.route_workspaces.call_count == 4
    assert case.email.messages == []
    assert STORE.in_memory_target.retirement_notices == {}


def test_a_retry_keeps_each_route_read_that_succeeded(setup_notice, monkeypatch):
    case = setup_notice
    monkeypatch.setattr(provider_lifecycle, "_RETIREMENTS", (
        case.retirement, replace(case.retirement, provider="near-ai"),
    ))
    calls: list[str] = []

    def lagging_replica(*, provider, **_kwargs):
        # The first route read (near-ai) shows the use only on its first read, as a
        # replica behind on the retry would; the second route's first read fails.
        calls.append(provider)
        if provider == case.retirement.provider:
            if calls.count(provider) == 1:
                raise RuntimeError("query failed")
            return []
        return [case.workspace.id] if calls.count(provider) == 1 else []

    case.analytics.route_workspaces.side_effect = lagging_replica
    assert run(case).sent == 1
    assert calls == ["near-ai", case.retirement.provider, case.retirement.provider]
    assert [message.to for message in case.email.messages] == ["owner@example.com"]


def test_impact_last_route_and_named_replacement(setup_notice):
    case = setup_notice
    del case.endpoints["near-ai"]
    retirement = replace(case.retirement, replacement_model_ids=("deepseek/deepseek-v4.1-flash",))
    impact = notices.retirement_impact(retirement, MODEL, now=NOW)
    assert "No routes remain" in impact
    assert "will stop working" in impact
    assert "deepseek/deepseek-v4.1-flash" in impact
    assert "not an automatic substitution" in impact
    assert "fail over automatically" not in impact


def test_impact_failover_preserves_confidential(setup_notice):
    impact = notices.retirement_impact(setup_notice.retirement, MODEL, now=NOW)
    assert "fail over automatically" in impact
    assert "near-ai (Credits)" in impact
    assert "last confidential" not in impact
    assert "No routes remain" not in impact


def test_last_confidential_route_after_other_scheduled_cutovers(setup_notice, monkeypatch):
    case = setup_notice
    # Both confidential routes still exist today. Tinfoil goes first; at the
    # later NEAR cutover it must not be advertised as a surviving alternative.
    later = replace(case.retirement, provider="near-ai", effective_at=NOW + timedelta(days=16))
    monkeypatch.setattr(provider_lifecycle, "_RETIREMENTS", (case.retirement, later))
    case.endpoints["deepseek"] = ModelEndpoint("direct", MODEL, "deepseek", "Credits")
    earlier_impact = notices.retirement_impact(case.retirement, MODEL, now=NOW)
    assert "near-ai (Credits)" in earlier_impact
    assert "last confidential" not in earlier_impact
    impact = notices.retirement_impact(later, MODEL, now=NOW)
    assert 'last Confidential (provider.min_privacy="confidential") route' in impact
    assert 'Requests requiring Confidential (provider.min_privacy="confidential") will fail' in impact
    assert "will not lower their privacy requirement" in impact
    assert "deepseek (Credits)" in impact
    assert "tinfoil (Credits)" not in impact
    assert "near-ai (Credits)" not in impact


def test_impact_excludes_simultaneous_retirements_and_expired_catalog_routes(setup_notice, monkeypatch):
    case = setup_notice
    near = replace(case.retirement, provider="near-ai")
    monkeypatch.setattr(provider_lifecycle, "_RETIREMENTS", (case.retirement, near))
    case.endpoints["expired"] = ModelEndpoint("expired", MODEL, "openai", "Credits", catalog_valid_until=NOW)
    assert "No routes remain" in notices.retirement_impact(case.retirement, MODEL, now=NOW)


def test_manifest_refresh_deadline_is_not_a_future_retirement(setup_notice):
    case = setup_notice
    case.endpoints["near-ai"] = replace(case.endpoints["near-ai"], catalog_valid_until=NOW + timedelta(hours=1))
    assert "near-ai (Credits)" in notices.retirement_impact(case.retirement, MODEL, now=NOW)


def test_impact_last_zdr_route_and_byok_qualification(setup_notice):
    case = setup_notice
    del case.endpoints["near-ai"]
    case.endpoints["openai"] = ModelEndpoint("byok", MODEL, "openai", "BYOK")
    impact = notices.retirement_impact(case.retirement, MODEL, now=NOW)
    assert 'last ZDR (provider.min_privacy="zdr") route' in impact
    assert "BYOK; requires your provider key" in impact
    assert "provider and credential settings allow them" in impact


def test_upstream_aliases_and_html_escaping(setup_notice):
    case = setup_notice
    alias = "test/<model>&alias"
    case.endpoints["alias"] = ModelEndpoint("alias", alias, "tinfoil", "Credits", "upstream")
    assert run(case).sent == 1
    [message] = case.email.messages
    assert alias in message.text_body
    assert alias not in message.html_body
    assert "test/&lt;model&gt;&amp;alias" in message.html_body
    assert message.text_body.count("retires at") == 2


def test_retirement_identity_survives_advice_and_model_list_edits(setup_notice):
    retirement = setup_notice.retirement
    assert retirement.notice_id == replace(
        retirement, model_ids=frozenset({"new-model"}), replacement_model_ids=("replacement",),
    ).notice_id
    assert retirement.notice_id != replace(retirement, effective_at=NOW).notice_id


@pytest.mark.parametrize(("mode", "surface", "enabled"), [
    ("off", "combined", False), ("preview", "combined", True),
    ("send", "control", True), ("send", "internal", False), ("send", "public", False),
])
def test_worker_registration(test_settings, mode, surface, enabled):
    settings = test_settings.model_copy(update={"retirement_notices_mode": mode, "service_surface": surface})
    app = create_app(settings, configure_store_arg=False, init_observability=False)
    workers = [callback for callback in app.router.on_startup if callback.__name__ == "_start_retirement_notice_loop"]
    assert len(workers) == int(enabled)


def test_worker_runs_at_startup_and_hourly(test_settings, monkeypatch):
    settings = test_settings.model_copy(update={"retirement_notices_mode": "preview"})
    app = create_app(settings, configure_store_arg=False, init_observability=False)
    [startup] = [callback for callback in app.router.on_startup if callback.__name__ == "_start_retirement_notice_loop"]
    tasks = []
    sleeps = []
    clock = [datetime(2026, 12, 24, 14, 10, tzinfo=UTC)]
    starts = []
    # A failed pass that took 20 s, one that ran past the next hour's time, then one of 10 s.
    outcomes = iter([(20.0, RuntimeError("temporary failure")), (4000.0, None), (10.0, None)])

    def run_pass(_settings):
        starts.append(clock[0])
        took, error = next(outcomes)
        clock[0] += timedelta(seconds=took)
        if error is not None:
            raise error

    def uniform(low, high):
        # The instance's time in each hour is drawn from 1 to 15 minutes past.
        return {(5, 30): 12.0, (60.0, 900.0): 300.0}[(low, high)]

    passes = Mock(side_effect=run_pass)
    monkeypatch.setattr(notices, "run_retirement_notice_pass", passes)
    monkeypatch.setattr(notices, "pass_now", lambda: clock[0])
    monkeypatch.setattr(random, "uniform", uniform)
    monkeypatch.setattr(asyncio, "create_task", tasks.append)

    async def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 4:
            raise asyncio.CancelledError
        clock[0] += timedelta(seconds=seconds)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    asyncio.run(startup())
    assert len(tasks) == 1
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(tasks[0])
    # Notices stop an hour before a cutover and one instance discovers in each
    # UTC hour for the fleet, so every instance passes once in every hour, at its
    # own time in it (five minutes here), whatever its last pass took; one that
    # ran past that time is followed at once, in the hour under way.
    assert [start.strftime("%H:%M:%S") for start in starts] == ["14:10:12", "15:05:00", "16:11:40"]
    assert sleeps == [12.0, 3268.0, 0.0, 3190.0]


@pytest.mark.parametrize(("last", "at", "expected"), [
    ("14:10:12", "14:10:32", 3268.0),
    ("14:59:59", "15:00:01", 299.0),
    ("15:05:00", "16:11:40", 0.0),
    ("15:05:00", "16:05:00", 0.0),
    ("15:05:00", "16:04:59", 1.0),
    ("15:05:00", "17:30:00", 0.0),
])
def test_next_pass_keeps_to_the_hours(last, at, expected):
    day = "2026-12-24T"
    assert notices.seconds_to_next_pass(
        datetime.fromisoformat(f"{day}{last}+00:00"), datetime.fromisoformat(f"{day}{at}+00:00"), 300.0,
    ) == expected


def test_default_is_off_and_production_rollout_previews():
    assert Settings(_env_file=None).retirement_notices_mode == "off"
    rollout = (Path(__file__).resolve().parents[1] / "scripts/deploy/rollout.sh").read_text()
    # Production previews to the operator; customer delivery is a reviewed switch.
    assert '"TR_RETIREMENT_NOTICES_MODE=preview"' in rollout
    assert "TR_RETIREMENT_NOTICES_MODE=send" not in rollout
    # The preview address comes from Secret Manager, never plain env or the repository.
    mandatory_secrets = rollout.split("SECRET_ENVS=(", 1)[1].split(")", 1)[0]
    assert (
        '"TR_RETIREMENT_NOTICES_PREVIEW_EMAIL='
        'trustedrouter-retirement-notices-preview-email:latest"'
    ) in mandatory_secrets
    assert "TR_RETIREMENT_NOTICES_PREVIEW_EMAIL=${" not in rollout
    runbook = (Path(__file__).resolve().parents[1] / "docs/runbook.md").read_text(encoding="utf-8")
    section = runbook.split('<a id="retirement-notices"></a>', 1)[1].split("\n## ", 1)[0]
    normalized = " ".join(section.split())
    assert "defaults to `off`, including in `scripts/deploy/rollout.sh`" not in normalized
    assert "`scripts/deploy/rollout.sh` sets it to `preview`" in normalized
    with pytest.raises(ValueError, match="retirement_notices_mode"):
        Settings(_env_file=None, retirement_notices_mode="invalid")
