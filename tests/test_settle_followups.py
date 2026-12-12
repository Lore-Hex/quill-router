"""Milestones and budget alerts for async-v1 settles, once booked
(services/settle_followups, async_settle_handler.note_followups)."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from tests.test_async_settle_handler import _drain_async, call, prepare
from tests.test_async_settle_handler import env as env  # noqa: F401 - the fixture
from trusted_router import acquisition, storage
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.routes.internal import gateway
from trusted_router.services import async_settle_handler as handler
from trusted_router.services import budget_alerts, settle_followups
from trusted_router.services import fastpath_frontdoor as frontdoor
from trusted_router.services.refill_followups import UNBOOKED_GIVE_UP_SECONDS, UNBOOKED_POLL_SECONDS
from trusted_router.services.settle_followups import (
    AUTHORIZATION_READS,
    CHECK_READS,
    DISPOSITION_READS,
    MAX_KEYS,
    MAX_WAITING,
    MAX_WAITING_PER_KEY,
    MILESTONE_READS,
    READS_PER_PASS,
    SETTING_READS,
    SETTING_TTL_SECONDS,
    SHARE_PER_PASS,
    SettleFollowUps,
)
from trusted_router.storage_models import AcquisitionAttribution, GatewayAuthorization, Workspace
from trusted_router.types import UsageType

WORKSPACE = "ws-budget"
KEY = "key-alerts"
AUTHORIZED_AT = "2026-12-01T00:00:00Z"
MILESTONE = ("model-a", "provider-a")
FIRST_POLL = UNBOOKED_POLL_SECONDS[0]
SES = {"aws_access_key_id": "AKIATEST", "aws_secret_access_key": "test", "ses_from_email": "a@example.com"}


def _key(*, alert_only: bool = True, daily: int | None = 1_000) -> Any:
    return SimpleNamespace(
        budget_alert_only=alert_only, limit_daily_microdollars=daily, limit_weekly_microdollars=None,
        limit_monthly_microdollars=None,
    )


def _authorization(authorization_id: str, **changes: Any) -> GatewayAuthorization:
    base = GatewayAuthorization(
        id=authorization_id, workspace_id=WORKSPACE, key_hash=KEY, model_id="m", provider="p",
        usage_type=UsageType.CREDITS, estimated_microdollars=306, created_at=AUTHORIZED_AT,
    )
    return replace(base, **changes)


def _charged(authorization_id: str, **changes: Any) -> GatewayAuthorization:
    return _authorization(
        authorization_id, settled=True, finalization_outcome="settled", finalized_cost_microdollars=306, **changes,
    )


def _disposition(outcome: str) -> frontdoor.Disposition:
    return frontdoor.Disposition(status=frontdoor.SETTLED, outcome=outcome, cost=306, cost_known=True)


class World:
    """The store and front door the pass reads, its clock, and the checks and
    claims it makes."""

    def __init__(self) -> None:
        self.clock = 1_000.0
        self.keys: dict[str, Any] = {KEY: _key()}
        self.authorizations: dict[str, GatewayAuthorization] = {}
        self.dispositions: dict[str, frontdoor.Disposition] = {}
        self.reads: list[tuple[str, str]] = []
        self.checks: list[tuple[str, str]] = []
        self.claims: list[tuple[str, str, str, str | None]] = []
        self.failing: set[str] = set()
        self.during_check: Any = None
        self.follow_ups = SettleFollowUps(clock=lambda: self.clock)
        self.follow_ups.enable()

    def get_key_by_hash(self, key_hash: str) -> Any:
        self.reads.append(("key", key_hash))
        if "key" in self.failing:
            raise RuntimeError("store unavailable")
        return self.keys.get(key_hash)

    def get_gateway_authorization(self, authorization_id: str) -> GatewayAuthorization | None:
        self.reads.append(("authorization", authorization_id))
        if "authorization" in self.failing:
            raise RuntimeError("store unavailable")
        return self.authorizations.get(authorization_id)

    def disposition(self, *, envelope: str) -> frontdoor.Disposition:
        self.reads.append(("disposition", envelope))
        return self.dispositions.get(
            envelope, frontdoor.Disposition(status=frontdoor.PENDING, outcome="", cost=0, cost_known=False),
        )

    def front_door(self, _settings: Any) -> World:
        return self

    def check(self, *, api_key_hash: str, workspace_id: str, settings: Settings) -> None:
        self.checks.append((api_key_hash, workspace_id))
        if self.during_check is not None:
            self.during_check()
        if "check" in self.failing:
            raise RuntimeError("ses unavailable")

    def claim(self, workspace_id: str, *, model: str, provider: str, occurred_at: str | None = None) -> None:
        self.claims.append((workspace_id, model, provider, occurred_at))

    def note(
        self, authorization_id: str, key_hash: str = KEY, workspace_id: str = WORKSPACE, *,
        milestone: tuple[str, str] | None = None,
    ) -> None:
        self.follow_ups.note(key_hash, workspace_id, authorization_id, milestone=milestone)

    def run(self, *, errors: int = 0) -> settle_followups.PassResult:
        result = self.follow_ups.run_pass(Settings(environment="test"))
        assert result.errors == errors, result
        return result

    def count(self, kind: str, key: str) -> int:
        return self.reads.count((kind, key))

    def waiting(self, key_hash: str = KEY) -> list[str]:
        followed = self.follow_ups._keys.get(key_hash)
        return [] if followed is None else list(followed.waiting)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    state = World()
    monkeypatch.setattr(storage, "STORE", state)
    monkeypatch.setattr(budget_alerts, "maybe_send_budget_alerts", state.check)
    monkeypatch.setattr(acquisition, "record_successful_api_call_safely", state.claim)
    monkeypatch.setattr(gateway, "_fastpath_front_door", state.front_door)
    return state


def test_a_note_does_nothing_where_no_pass_runs() -> None:
    follow_ups = SettleFollowUps()
    follow_ups.note(KEY, WORKSPACE, "auth-1", milestone=MILESTONE)
    assert follow_ups.pending() == 0


@pytest.mark.parametrize(("key_hash", "workspace_id", "authorization_id"), [
    ("", WORKSPACE, "auth-1"), (KEY, "", "auth-1"), (KEY, WORKSPACE, ""), (None, WORKSPACE, "auth-1"),
])
def test_a_note_missing_its_key_workspace_or_authorization_is_ignored(
    world: World, key_hash: Any, workspace_id: Any, authorization_id: Any,
) -> None:
    world.follow_ups.note(key_hash, workspace_id, authorization_id, milestone=MILESTONE)
    assert world.follow_ups.pending() == 0


def test_an_alert_key_is_checked_once_its_settle_reads_booked(world: World) -> None:
    world.note("auth-1")
    world.authorizations["auth-1"] = _charged("auth-1")
    # The setting is read at once; the settle is first read after its wait.
    world.run()
    assert world.count("key", KEY) == 1 and world.count("authorization", "auth-1") == 0
    assert world.checks == []
    world.clock += FIRST_POLL
    result = world.run()
    assert world.checks == [(KEY, WORKSPACE)] and result.checked == 1
    assert world.follow_ups.pending() == 0 and KEY not in world.follow_ups._keys
    world.clock += 3600
    world.run()
    assert world.checks == [(KEY, WORKSPACE)] and world.claims == []


def test_a_settle_not_yet_settled_is_read_on_its_backoff(world: World) -> None:
    world.note("auth-1")
    world.authorizations["auth-1"] = _authorization("auth-1")
    world.run()
    reads_at: list[float] = []
    start = world.clock
    for _ in range(int(200 / 0.5)):
        world.clock += 0.5
        before = world.count("authorization", "auth-1")
        world.run()
        if world.count("authorization", "auth-1") > before:
            reads_at.append(world.clock - start)
    expected, at = [], 0.0
    for wait in (*UNBOOKED_POLL_SECONDS, UNBOOKED_POLL_SECONDS[-1], UNBOOKED_POLL_SECONDS[-1]):
        at += wait
        if at <= 200:
            expected.append(at)
    assert reads_at == expected
    assert world.checks == []
    world.authorizations["auth-1"] = _charged("auth-1")
    world.clock += UNBOOKED_POLL_SECONDS[-1]
    world.run()
    assert world.checks == [(KEY, WORKSPACE)]


def test_a_settle_never_booked_stops_waiting(world: World, caplog: pytest.LogCaptureFixture) -> None:
    world.note("auth-1", milestone=MILESTONE)
    world.authorizations["auth-1"] = _authorization("auth-1")
    world.run()
    with caplog.at_level(logging.WARNING):
        while world.waiting():
            world.clock += UNBOOKED_POLL_SECONDS[-1]
            world.run()
    assert world.clock - 1_000.0 >= UNBOOKED_GIVE_UP_SECONDS
    assert world.clock - 1_000.0 < UNBOOKED_GIVE_UP_SECONDS + 2 * UNBOOKED_POLL_SECONDS[-1]
    assert "settle_follow_up.gave_up" in caplog.text
    assert world.checks == [] and world.claims == [] and KEY not in world.follow_ups._keys


def test_a_settle_whose_key_reads_keep_failing_still_stops_waiting(world: World) -> None:
    world.note("auth-1")
    world.failing.add("key")
    world.run(errors=1)
    failed = 0
    while world.waiting():
        world.clock += UNBOOKED_POLL_SECONDS[-1]
        failed += world.follow_ups.run_pass(Settings(environment="test")).errors
    assert failed > 0
    assert UNBOOKED_GIVE_UP_SECONDS <= world.clock - 1_000.0 < UNBOOKED_GIVE_UP_SECONDS + 2 * UNBOOKED_POLL_SECONDS[-1]
    assert KEY not in world.follow_ups._keys


@pytest.mark.parametrize("authorization", [
    None,
    _authorization("auth-1", settled=True, finalization_outcome="refunded", finalized_cost_microdollars=306),
    _authorization("auth-1", settled=True, finalization_outcome="settled", finalized_cost_microdollars=0),
])
def test_a_settle_that_ended_uncharged_is_dropped(world: World, authorization: Any) -> None:
    world.note("auth-1", milestone=MILESTONE)
    if authorization is not None:
        world.authorizations["auth-1"] = authorization
    world.run()
    world.clock += FIRST_POLL
    result = world.run()
    assert result.dropped == 1 and world.checks == [] and world.claims == []
    assert world.follow_ups.pending() == 0


def test_a_leased_settle_is_checked_and_claimed_only_once_its_auditor_has_booked_it(world: World) -> None:
    world.note("auth-1", milestone=MILESTONE)
    world.authorizations["auth-1"] = _charged("auth-1", fastpath_envelope="env-1")
    world.run()
    world.clock += FIRST_POLL
    world.run()
    assert world.count("disposition", "env-1") == 1 and world.checks == [] and world.claims == []
    world.dispositions["env-1"] = _disposition("settled")
    world.clock += UNBOOKED_POLL_SECONDS[1]
    world.run()
    assert world.checks == [(KEY, WORKSPACE)]
    assert world.claims == [(WORKSPACE, *MILESTONE, AUTHORIZED_AT)]


def test_a_reap_that_charged_a_snapshot_is_checked_but_claims_no_milestone(world: World) -> None:
    world.note("auth-1", milestone=MILESTONE)
    world.authorizations["auth-1"] = _charged("auth-1", fastpath_envelope="env-1")
    world.dispositions["env-1"] = _disposition("reaped_snapshot")
    world.run()
    world.clock += FIRST_POLL
    world.run()
    assert world.checks == [(KEY, WORKSPACE)] and world.claims == []


def test_a_leased_settle_its_lease_refunded_is_dropped(world: World) -> None:
    world.note("auth-1", milestone=MILESTONE)
    world.authorizations["auth-1"] = _charged("auth-1", fastpath_envelope="env-1")
    world.dispositions["env-1"] = _disposition("refunded")
    world.run()
    world.clock += FIRST_POLL
    assert world.run().dropped == 1
    assert world.checks == [] and world.claims == []


def test_milestones_are_claimed_once_booked_at_the_calls_authorization_time(world: World) -> None:
    world.keys[KEY] = _key(alert_only=False)
    world.note("auth-1", milestone=MILESTONE)
    world.authorizations["auth-1"] = _authorization("auth-1")
    world.run()
    world.clock += FIRST_POLL
    world.run()
    assert world.claims == [] and world.waiting() == ["auth-1"]
    world.authorizations["auth-1"] = _charged("auth-1")
    world.clock += UNBOOKED_POLL_SECONDS[1]
    result = world.run()
    assert world.claims == [(WORKSPACE, *MILESTONE, AUTHORIZED_AT)] and result.claimed == 1
    # The key does not alert: claimed, never checked.
    assert world.checks == [] and world.follow_ups.pending() == 0


def test_a_milestone_asked_for_by_a_second_note_is_kept(world: World) -> None:
    world.note("auth-1")
    world.note("auth-1", milestone=MILESTONE)
    world.note("auth-1")
    world.authorizations["auth-1"] = _charged("auth-1")
    world.run()
    world.clock += FIRST_POLL
    world.run()
    assert world.claims == [(WORKSPACE, *MILESTONE, AUTHORIZED_AT)] and world.follow_ups.pending() == 0


def test_a_claim_that_does_not_fit_leaves_its_settle_due(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.note("auth-1", milestone=MILESTONE)
    world.authorizations["auth-1"] = _charged("auth-1")
    world.run()
    world.clock += FIRST_POLL
    monkeypatch.setattr(settle_followups, "SHARE_PER_PASS", AUTHORIZATION_READS + MILESTONE_READS - 1)
    world.run()
    assert world.claims == [] and world.waiting() == ["auth-1"]
    monkeypatch.setattr(settle_followups, "SHARE_PER_PASS", SHARE_PER_PASS)
    world.run()
    assert world.claims == [(WORKSPACE, *MILESTONE, AUTHORIZED_AT)]
    assert world.count("authorization", "auth-1") == 2


@pytest.mark.parametrize("key", [None, _key(alert_only=False), _key(daily=None)])
def test_a_key_with_no_alert_budget_drops_its_settles_and_its_next_notes(world: World, key: Any) -> None:
    world.keys[KEY] = key
    world.note("auth-1")
    world.note("auth-2")
    world.note("auth-3", milestone=MILESTONE)
    result = world.run()
    assert result.dropped == 2 and world.waiting() == ["auth-3"]
    # While that read is fresh, a note asking for no milestone is dropped at
    # once, with no read.
    world.clock += SETTING_TTL_SECONDS - 1
    world.note("auth-4")
    assert world.waiting() == ["auth-3"]
    world.authorizations["auth-3"] = _charged("auth-3")
    world.run()
    assert world.count("key", KEY) == 1 and world.checks == []
    # Past it, the key is read again.
    world.clock += 1
    world.keys[KEY] = _key()
    world.note("auth-5")
    world.authorizations["auth-5"] = _charged("auth-5")
    world.run()
    assert world.count("key", KEY) == 2 and world.waiting() == ["auth-5"]
    world.clock += FIRST_POLL
    world.run()
    assert world.checks == [(KEY, WORKSPACE)]


def test_a_setting_read_is_trusted_for_exactly_its_ttl(world: World) -> None:
    world.note("auth-1")
    world.authorizations["auth-1"] = _authorization("auth-1")
    world.run()
    world.clock += SETTING_TTL_SECONDS - 0.5
    world.run()
    assert world.count("key", KEY) == 1
    world.clock += 0.5
    world.run()
    assert world.count("key", KEY) == 2


def test_a_settle_noted_during_a_read_that_answers_off_waits_unread_for_the_next(world: World) -> None:
    world.keys[KEY] = _key(alert_only=False)
    world.note("auth-1")
    world.clock += 1
    world.note("auth-2")
    world.authorizations["auth-2"] = _charged("auth-2")
    world.clock -= 1  # the pass's own time is before the second note
    world.run()
    assert world.waiting() == ["auth-2"]
    # Due, but the key's fresh setting is off: it is not read.
    world.clock += SETTING_TTL_SECONDS - 1
    world.run()
    assert world.count("authorization", "auth-2") == 0 and world.waiting() == ["auth-2"]
    # The next read drops it.
    world.clock += 1
    assert world.run().dropped == 1
    assert world.count("authorization", "auth-2") == 0 and world.follow_ups.pending() == 0


def test_one_check_answers_for_every_settle_booked_in_a_pass(world: World) -> None:
    for n in range(5):
        world.note(f"auth-{n}")
        world.authorizations[f"auth-{n}"] = _charged(f"auth-{n}")
    world.run()
    world.clock += FIRST_POLL
    result = world.run()
    assert world.checks == [(KEY, WORKSPACE)] and result.checked == 1
    assert world.follow_ups.pending() == 0


def test_a_key_is_checked_at_most_once_a_pass(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.note("auth-1")
    world.authorizations["auth-1"] = _charged("auth-1")
    world.clock += 1
    world.note("auth-2")
    world.authorizations["auth-2"] = _charged("auth-2")
    world.clock -= 1
    world.run()
    # auth-1 books, but the check does not fit its share.
    monkeypatch.setattr(settle_followups, "SHARE_PER_PASS", AUTHORIZATION_READS)
    world.clock += FIRST_POLL
    world.run()
    assert world.checks == []
    # Room for two: the due check is made, then auth-2 books, and its check
    # waits for the next pass.
    monkeypatch.setattr(settle_followups, "SHARE_PER_PASS", 2 * CHECK_READS + AUTHORIZATION_READS)
    world.clock += 1
    world.run()
    assert world.checks == [(KEY, WORKSPACE)]
    world.run()
    assert world.checks == [(KEY, WORKSPACE)] * 2


def test_a_settle_booked_after_the_passs_check_is_checked_in_the_next(world: World) -> None:
    world.note("auth-1")
    world.authorizations["auth-1"] = _charged("auth-1")
    world.run()
    world.clock += FIRST_POLL
    world.note("auth-2")
    world.authorizations["auth-2"] = _charged("auth-2")
    world.run()
    assert world.checks == [(KEY, WORKSPACE)]
    world.clock += FIRST_POLL
    world.run()
    assert world.checks == [(KEY, WORKSPACE)] * 2


def test_a_due_check_comes_before_the_keys_polls(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.note("auth-0")
    world.authorizations["auth-0"] = _charged("auth-0")
    world.run()
    world.clock += FIRST_POLL
    for n in range(1, 10):
        world.note(f"auth-{n}")
        world.authorizations[f"auth-{n}"] = _authorization(f"auth-{n}")
    # auth-0 books, but the share is spent before its check.
    monkeypatch.setattr(settle_followups, "SHARE_PER_PASS", AUTHORIZATION_READS)
    world.run()
    assert world.checks == []
    monkeypatch.setattr(settle_followups, "SHARE_PER_PASS", CHECK_READS + AUTHORIZATION_READS)
    world.clock += FIRST_POLL
    world.run()
    # The check is made first, then one poll fits.
    assert world.checks == [(KEY, WORKSPACE)]
    assert sum(1 for kind, _ in world.reads if kind == "authorization") == 2


def test_the_key_a_pass_stopped_on_is_served_first_in_the_next(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world.keys.update(k0=_key(), k1=_key(), k2=_key(), k3=_key())
    world.note("auth-k0", key_hash="k0")
    world.run()
    world.clock += 1
    for name in ("k1", "k2", "k3"):
        world.note(f"auth-{name}", key_hash=name)
    monkeypatch.setattr(settle_followups, "READS_PER_PASS", 2 * SETTING_READS)
    result = world.run()
    # k0 has nothing due; k1 and k2 are read; k3 does not fit.
    assert result.reads_used == 2 * SETTING_READS
    assert [key for _kind, key in world.reads] == ["k0", "k1", "k2"]
    # k0 comes due before the next pass; k3 is still served first.
    world.clock = 1_000.0 + FIRST_POLL
    world.run()
    assert world.reads[3] == ("key", "k3")


def test_a_key_that_stepped_goes_behind_one_that_did_not(world: World) -> None:
    world.keys.update(k1=_key(), k2=_key())
    world.note("auth-k1", key_hash="k1")
    world.authorizations["auth-k1"] = _authorization("auth-k1")
    world.clock += 1
    world.note("auth-k2", key_hash="k2")
    world.run()
    assert list(world.follow_ups._keys) == ["k1", "k2"]
    # Only k1's settle is due: it is read, and k1 goes behind k2.
    world.clock = 1_000.0 + FIRST_POLL
    world.run()
    assert world.count("authorization", "auth-k1") == 1 and world.count("authorization", "auth-k2") == 0
    assert list(world.follow_ups._keys) == ["k2", "k1"]


def test_a_key_steps_only_within_its_share(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settle_followups, "SHARE_PER_PASS", SETTING_READS + 2 * AUTHORIZATION_READS)
    world.keys["other"] = _key()
    for n in range(5):
        world.note(f"auth-{n}")
        world.authorizations[f"auth-{n}"] = _authorization(f"auth-{n}")
    world.note("auth-other", key_hash="other")
    world.authorizations["auth-other"] = _authorization("auth-other")
    world.run()
    world.clock += FIRST_POLL
    world.run()
    # The settings are fresh: two polls fit the key's share, then the other
    # key is served in the same pass.
    polled = [key for kind, key in world.reads if kind == "authorization"]
    assert polled == ["auth-0", "auth-1", "auth-other"]


def test_the_defaults_fit_every_step_of_one_settle_in_a_share() -> None:
    assert SHARE_PER_PASS <= READS_PER_PASS
    assert SETTING_READS + CHECK_READS + AUTHORIZATION_READS + DISPOSITION_READS + MILESTONE_READS <= SHARE_PER_PASS


def test_a_failed_read_is_told_and_its_settle_kept(world: World, caplog: pytest.LogCaptureFixture) -> None:
    world.note("auth-1")
    world.failing.add("key")
    with caplog.at_level(logging.WARNING):
        world.run(errors=1)
    assert "settle_follow_up.key_unread" in caplog.text and world.waiting() == ["auth-1"]
    world.failing = {"authorization"}
    world.clock += FIRST_POLL
    with caplog.at_level(logging.WARNING):
        world.run(errors=1)
    assert "settle_follow_up.authorization_unread" in caplog.text and world.waiting() == ["auth-1"]
    world.failing = set()
    world.authorizations["auth-1"] = _charged("auth-1")
    world.clock += UNBOOKED_POLL_SECONDS[1]
    world.run()
    assert world.checks == [(KEY, WORKSPACE)]


def test_a_key_whose_turn_fails_unforeseen_stops_no_other(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    real = settle_followups.booked_outcome

    def booked(authorization: Any, settings: Any, **kwargs: Any) -> Any:
        if authorization.id == "auth-bad":
            raise ValueError("unforeseen")
        return real(authorization, settings, **kwargs)

    monkeypatch.setattr(settle_followups, "booked_outcome", booked)
    world.keys["bad"] = _key()
    world.note("auth-bad", key_hash="bad")
    world.note("auth-1")
    world.authorizations["auth-bad"] = _charged("auth-bad")
    world.authorizations["auth-1"] = _charged("auth-1")
    world.run()
    world.clock += FIRST_POLL
    with caplog.at_level(logging.WARNING):
        world.run(errors=1)
    assert "settle_follow_up.key_failed error=ValueError" in caplog.text
    assert world.checks == [(KEY, WORKSPACE)] and world.waiting("bad") == ["auth-bad"]


def test_a_failed_check_is_told_and_not_made_again(world: World, caplog: pytest.LogCaptureFixture) -> None:
    world.note("auth-1")
    world.authorizations["auth-1"] = _charged("auth-1")
    world.failing.add("check")
    world.run()
    world.clock += FIRST_POLL
    with caplog.at_level(logging.WARNING):
        world.run(errors=1)
    assert "settle_follow_up.check_failed" in caplog.text
    # Best effort, as today's: the key's next settle checks it again.
    world.clock += 60
    world.run()
    assert len(world.checks) == 1


def test_a_settle_noted_twice_is_one_settle(world: World) -> None:
    world.note("auth-1")
    world.note("auth-1")
    assert world.follow_ups.pending() == 1


def test_a_settle_noted_during_its_check_is_kept(world: World) -> None:
    world.note("auth-1")
    world.authorizations["auth-1"] = _charged("auth-1")
    world.run()
    world.clock += FIRST_POLL
    world.during_check = lambda: world.note("auth-2")
    world.run()
    assert world.waiting() == ["auth-2"]


@pytest.mark.parametrize("bound", ["MAX_KEYS", "MAX_WAITING_PER_KEY", "MAX_WAITING"])
def test_the_follow_ups_keep_their_memory_bounded(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, bound: str,
) -> None:
    monkeypatch.setattr(settle_followups, bound, 2)
    world.keys.update(k2=_key(), k3=_key())
    if bound == "MAX_WAITING_PER_KEY":
        for n in range(3):
            world.note(f"auth-{n}")
    else:
        for name in (KEY, "k2", "k3"):
            world.note(f"auth-{name}", key_hash=name)
    assert world.follow_ups.pending() == 2
    with caplog.at_level(logging.WARNING):
        world.run()
        world.run()
    assert caplog.text.count("settle_follow_up.overflow dropped=1") == 1
    assert min(MAX_KEYS, MAX_WAITING_PER_KEY, MAX_WAITING) > 2


def test_the_waiting_count_returns_as_settles_finish(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settle_followups, "MAX_WAITING", 2)
    world.note("auth-1")
    world.note("auth-2")
    world.authorizations["auth-1"] = _charged("auth-1")
    world.authorizations["auth-2"] = _authorization("auth-2", settled=True, finalization_outcome="refunded")
    world.run()
    world.clock += FIRST_POLL
    world.run()
    world.note("auth-3")
    world.note("auth-4")
    assert world.waiting() == ["auth-3", "auth-4"]


def test_a_setting_is_forgotten_past_its_ttl_once_its_key_is_not_followed(world: World) -> None:
    world.keys[KEY] = _key(alert_only=False)
    world.note("auth-1")
    world.run()
    assert KEY in world.follow_ups._settings
    world.clock += SETTING_TTL_SECONDS
    world.run()
    assert KEY not in world.follow_ups._settings


# The real check and claim, over the async wire.


@pytest.fixture
def mailed(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[tuple[str, int, int]]]]:
    sent: list[tuple[str, list[tuple[str, int, int]]]] = []

    def deliver(api_key_hash: str, _name: str, _workspace: str, crossings: Any, _settings: Any) -> None:
        sent.append((api_key_hash, crossings))

    monkeypatch.setattr(budget_alerts, "_deliver", deliver)
    return sent


@pytest.fixture
def clocked(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    clock = SimpleNamespace(now=1_000.0)
    follow_ups = SettleFollowUps(clock=lambda: clock.now)
    follow_ups.enable()
    monkeypatch.setattr(settle_followups, "SETTLE_FOLLOW_UPS", follow_ups)
    clock.follow_ups = follow_ups
    return clock


@pytest.fixture
def claimed(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str, str | None]]:
    got: list[tuple[str, str, str, str | None]] = []
    monkeypatch.setattr(
        acquisition, "record_successful_api_call_safely",
        lambda workspace_id, *, model, provider, occurred_at=None: got.append(
            (workspace_id, model, provider, occurred_at)),
    )
    return got


def _alerting(env: Any, key_row: Any) -> None:
    env[0].update_key(key_row.hash, {"budget_alert_only": True, "limit_daily_microdollars": 1})


def _candidate(body: dict[str, Any]) -> dict[str, Any]:
    return next(c for c in body["billing_snapshot"]["candidates"]
                if c["endpoint_id"] == body["terminal"]["selected_endpoint"])


def test_an_accepted_settle_is_mailed_and_claimed_once_the_drain_books_it(
    env: Any, clocked: SimpleNamespace, mailed: list[Any], claimed: list[Any],
) -> None:
    body, auth, key_row = prepare(env)
    _alerting(env, key_row)
    assert call(env, body).status_code == 202
    assert list(clocked.follow_ups._keys) == [key_row.hash]
    settings = env[3]
    clocked.follow_ups.run_pass(settings)
    clocked.now += FIRST_POLL
    clocked.follow_ups.run_pass(settings)
    assert mailed == [] and claimed == []  # not yet booked
    _drain_async()
    assert env[0].get_gateway_authorization(auth.id).settled
    clocked.now += UNBOOKED_POLL_SECONDS[1]
    clocked.follow_ups.run_pass(settings)
    assert [(key, [window for window, _used, _limit in crossings]) for key, crossings in mailed] == [
        (key_row.hash, ["daily"]),
    ]
    candidate = _candidate(body)
    assert claimed == [(auth.workspace_id, candidate["model_id"], candidate["provider"], auth.created_at)]


def test_a_synchronous_settle_crossing_its_keys_budget_is_mailed(
    env: Any, clocked: SimpleNamespace, mailed: list[Any], claimed: list[Any],
) -> None:
    body, _auth, key_row = prepare(env)
    _alerting(env, key_row)
    assert call(env, body, synchronous=True).status_code == 200
    clocked.follow_ups.run_pass(env[3])
    clocked.now += FIRST_POLL
    clocked.follow_ups.run_pass(env[3])
    assert [key for key, _crossings in mailed] == [key_row.hash] and len(claimed) == 1


def test_a_settle_whose_milestones_are_not_due_and_key_does_not_alert_reads_nothing_more(
    env: Any, clocked: SimpleNamespace, mailed: list[Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(acquisition, "usage_check_due", lambda _workspace_id: False)
    body, _auth, _key_row = prepare(env)
    assert call(env, body, synchronous=True).status_code == 200
    clocked.follow_ups.run_pass(env[3])
    assert clocked.follow_ups.pending() == 0 and mailed == []


def test_an_async_refund_is_not_noted(env: Any, clocked: SimpleNamespace) -> None:
    body, _auth, _key_row = prepare(env, kind="refund")
    result = call(env, body)
    assert result.status_code == 202
    assert clocked.follow_ups.pending() == 0 and result.background is None


def test_a_settle_answered_otherwise_is_not_noted(env: Any, clocked: SimpleNamespace) -> None:
    answer = handler.sync_required("disabled")
    handler.note_followups(answer, {"claims": object(), "value": object()})
    assert clocked.follow_ups.pending() == 0 and answer.background is None


def test_a_note_that_fails_leaves_the_answer_as_it_was(
    env: Any, clocked: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("note")

    monkeypatch.setattr(clocked.follow_ups, "note", fail)
    body, _auth, _key_row = prepare(env)
    with caplog.at_level(logging.WARNING):
        assert call(env, body).status_code == 202
    assert "async settle follow-up note failed error=RuntimeError" in caplog.text


def test_the_answers_deadline_counts_the_notes(
    env: Any, clocked: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    late = SimpleNamespace(by=0.0)
    monkeypatch.setattr(handler, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + late.by,
                                                         time=time.time))
    note = clocked.follow_ups.note

    def slow(*args: Any, **kwargs: Any) -> None:
        note(*args, **kwargs)
        late.by = 3.0

    monkeypatch.setattr(clocked.follow_ups, "note", slow)
    body, _auth, _key_row = prepare(env)
    with pytest.raises(HTTPException) as exc:
        call(env, body)
    assert exc.value.status_code == 503


# The reads each step reserves, counted on the fake database.


def _sql(db: Any) -> int:
    return int(db.snapshot_execute_sql_calls + db.transaction_execute_sql_calls)


def test_each_step_reads_no_more_than_it_reserves(env: Any) -> None:
    store, db, _runtime, settings = env
    body, auth, key_row = prepare(env)
    assert call(env, body, synchronous=True).status_code == 200
    # The workspace has an owner with an address and an attribution, so the
    # alert reads its whole way to the send.
    owner = store.ensure_user("owner@example.com")
    store._database.run_in_transaction(lambda tx: store._write_entity_tx(
        tx, "workspace", auth.workspace_id, Workspace(id=auth.workspace_id, name="w", owner_user_id=owner.id)))
    store.create_acquisition_attribution(AcquisitionAttribution(
        workspace_id=auth.workspace_id, anonymous_id="anon", first_touch={}, last_touch={},
        signup_provider="email", signup_at="2026-01-01T00:00:00Z",
    ))
    _alerting(env, key_row)
    # No SES client here: the send reads the address's suppression, then
    # stops short of the network.
    assert budget_alerts.get_email_service(settings)._client is None

    def reads(step: Any) -> int:
        before = _sql(db)
        step()
        return _sql(db) - before

    assert reads(lambda: storage.STORE.get_key_by_hash(key_row.hash)) <= SETTING_READS
    assert reads(lambda: storage.STORE.get_gateway_authorization(auth.id)) <= AUTHORIZATION_READS
    assert reads(lambda: budget_alerts.maybe_send_budget_alerts(
        api_key_hash=key_row.hash, workspace_id=auth.workspace_id, settings=settings)) <= CHECK_READS
    assert storage.STORE.get_key_by_hash(key_row.hash).budget_alerted.get("daily")
    assert reads(lambda: acquisition.record_successful_api_call(
        auth.workspace_id, model="m", provider="p", occurred_at=auth.created_at)) <= MILESTONE_READS
    assert "first_successful_api_call" in storage.STORE.get_acquisition_attribution(auth.workspace_id).milestones


# Where the pass runs (main.py).


@pytest.mark.parametrize(("surface", "ses", "runs"), [
    ("combined", True, True),
    ("control", True, True),
    ("combined", False, False),
    ("internal", True, False),
])
def test_the_pass_runs_only_where_budget_emails_are_sent(surface: str, ses: bool, runs: bool) -> None:
    settings = Settings(environment="test", service_surface=surface, **(SES if ses else {}))
    app = create_app(settings, configure_store_arg=False, init_observability=False)
    names = [getattr(started, "__name__", "") for started in app.router.on_startup]
    assert ("_start_settle_follow_ups" in names) is runs


def test_the_started_pass_runs_every_interval_and_survives_a_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    settings = Settings(environment="test", service_surface="combined", **SES)
    app = create_app(settings, configure_store_arg=False, init_observability=False)
    (started,) = [s for s in app.router.on_startup if getattr(s, "__name__", "") == "_start_settle_follow_ups"]
    follow_ups = settle_followups.SETTLE_FOLLOW_UPS
    passes: list[Any] = []
    sleeps: list[float] = []
    tasks: list[Any] = []

    def run_pass(given: Any) -> settle_followups.PassResult:
        passes.append(given)
        if len(passes) == 1:
            raise RuntimeError("store unavailable")
        if len(passes) == 3:
            raise asyncio.CancelledError
        return settle_followups.PassResult()

    async def sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(follow_ups, "run_pass", run_pass)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setattr(asyncio, "create_task", tasks.append)
    asyncio.run(started())
    assert follow_ups.enabled and len(tasks) == 1
    with caplog.at_level(logging.ERROR), pytest.raises(asyncio.CancelledError):
        asyncio.run(tasks[0])
    assert passes == [settings] * 3
    assert sleeps == [settle_followups.PASS_INTERVAL_SECONDS] * 2
    assert "settle follow-up pass failed" in caplog.text
