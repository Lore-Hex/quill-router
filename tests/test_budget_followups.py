"""Budget alerts and milestones for async-v1 settles (services/budget_followups,
async_settle_handler.note_followups)."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from tests.test_async_settle_handler import call, prepare
from tests.test_async_settle_handler import env as env  # noqa: F401 - the fixture
from trusted_router import acquisition, storage
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.routes.internal import gateway
from trusted_router.services import budget_alerts, budget_followups
from trusted_router.services import fastpath_frontdoor as frontdoor
from trusted_router.services.budget_followups import (
    AUTHORIZATION_READS,
    CHECK_READS,
    MAX_KEYS,
    MAX_WAITING_PER_KEY,
    READS_PER_PASS,
    SETTING_READS,
    SETTING_TTL_SECONDS,
    SHARE_PER_PASS,
    BudgetFollowUps,
)
from trusted_router.services.refill_followups import UNBOOKED_GIVE_UP_SECONDS, UNBOOKED_POLL_SECONDS
from trusted_router.storage_models import GatewayAuthorization
from trusted_router.types import UsageType

WORKSPACE = "ws-budget"
KEY = "key-alerts"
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
        usage_type=UsageType.CREDITS, estimated_microdollars=306,
    )
    return replace(base, **changes)


def _charged(authorization_id: str, **changes: Any) -> GatewayAuthorization:
    return _authorization(
        authorization_id, settled=True, finalization_outcome="settled", finalized_cost_microdollars=306, **changes,
    )


class World:
    """The store and front door the pass reads, its clock, and the checks it
    makes."""

    def __init__(self) -> None:
        self.clock = 1_000.0
        self.keys: dict[str, Any] = {KEY: _key()}
        self.authorizations: dict[str, GatewayAuthorization] = {}
        self.dispositions: dict[str, frontdoor.Disposition] = {}
        self.reads: list[tuple[str, str]] = []
        self.checks: list[tuple[str, str]] = []
        self.failing: set[str] = set()
        self.during_check: Any = None
        self.follow_ups = BudgetFollowUps(clock=lambda: self.clock)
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

    def note(self, authorization_id: str, key_hash: str = KEY, workspace_id: str = WORKSPACE) -> None:
        self.follow_ups.note(key_hash, workspace_id, authorization_id)

    def run(self, *, errors: int = 0) -> budget_followups.PassResult:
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
    monkeypatch.setattr(gateway, "_fastpath_front_door", state.front_door)
    return state


def test_a_note_does_nothing_where_no_pass_runs() -> None:
    follow_ups = BudgetFollowUps()
    follow_ups.note(KEY, WORKSPACE, "auth-1")
    assert follow_ups.pending() == 0


@pytest.mark.parametrize(("key_hash", "workspace_id", "authorization_id"), [
    ("", WORKSPACE, "auth-1"), (KEY, "", "auth-1"), (KEY, WORKSPACE, ""), (None, WORKSPACE, "auth-1"),
])
def test_a_note_missing_its_key_workspace_or_authorization_is_ignored(
    world: World, key_hash: Any, workspace_id: Any, authorization_id: Any,
) -> None:
    world.follow_ups.note(key_hash, workspace_id, authorization_id)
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
    assert world.checks == [(KEY, WORKSPACE)]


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
    world.note("auth-1")
    world.authorizations["auth-1"] = _authorization("auth-1")
    world.run()
    with caplog.at_level(logging.WARNING):
        while world.waiting():
            world.clock += UNBOOKED_POLL_SECONDS[-1]
            world.run()
    assert world.clock - 1_000.0 >= UNBOOKED_GIVE_UP_SECONDS
    assert world.clock - 1_000.0 < UNBOOKED_GIVE_UP_SECONDS + 2 * UNBOOKED_POLL_SECONDS[-1]
    assert "budget_alert.follow_up_gave_up" in caplog.text
    assert world.checks == []


@pytest.mark.parametrize("authorization", [
    None,
    _authorization("auth-1", settled=True, finalization_outcome="refunded", finalized_cost_microdollars=306),
    _authorization("auth-1", settled=True, finalization_outcome="settled", finalized_cost_microdollars=0),
])
def test_a_settle_that_ended_uncharged_is_dropped(world: World, authorization: Any) -> None:
    world.note("auth-1")
    if authorization is not None:
        world.authorizations["auth-1"] = authorization
    world.run()
    world.clock += FIRST_POLL
    result = world.run()
    assert result.dropped == 1 and world.checks == [] and world.follow_ups.pending() == 0


def test_a_leased_settle_is_checked_only_once_its_auditor_has_booked_it(world: World) -> None:
    world.note("auth-1")
    world.authorizations["auth-1"] = _charged("auth-1", fastpath_envelope="env-1")
    world.run()
    world.clock += FIRST_POLL
    world.run()
    assert world.count("disposition", "env-1") == 1 and world.checks == []
    world.dispositions["env-1"] = frontdoor.Disposition(
        status=frontdoor.SETTLED, outcome="settled", cost=306, cost_known=True,
    )
    world.clock += UNBOOKED_POLL_SECONDS[1]
    world.run()
    assert world.checks == [(KEY, WORKSPACE)]


def test_a_leased_settle_its_lease_refunded_is_dropped(world: World) -> None:
    world.note("auth-1")
    world.authorizations["auth-1"] = _charged("auth-1", fastpath_envelope="env-1")
    world.dispositions["env-1"] = frontdoor.Disposition(
        status=frontdoor.SETTLED, outcome="refunded", cost=0, cost_known=True,
    )
    world.run()
    world.clock += FIRST_POLL
    assert world.run().dropped == 1
    assert world.checks == []


@pytest.mark.parametrize("key", [None, _key(alert_only=False), _key(daily=None)])
def test_a_key_with_no_alert_budget_drops_its_settles_and_its_next_notes(world: World, key: Any) -> None:
    world.keys[KEY] = key
    world.note("auth-1")
    world.note("auth-2")
    result = world.run()
    assert result.dropped == 2 and world.follow_ups.pending() == 0
    # While that read is fresh, a note is dropped at once, with no read.
    world.clock += SETTING_TTL_SECONDS - 1
    world.note("auth-3")
    assert world.follow_ups.pending() == 0
    world.run()
    assert world.count("key", KEY) == 1
    # Past it, the key is read again.
    world.clock += 1
    world.keys[KEY] = _key()
    world.note("auth-4")
    world.authorizations["auth-4"] = _charged("auth-4")
    world.run()
    assert world.count("key", KEY) == 2 and world.waiting() == ["auth-4"]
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


def test_settles_noted_after_the_settings_read_are_kept_when_it_answers_off(world: World) -> None:
    world.keys[KEY] = _key(alert_only=False)
    world.note("auth-1")
    world.clock += 1
    world.note("auth-2")
    world.clock -= 1  # the pass's own time is before the second note

    world.run()
    assert world.waiting() == ["auth-2"]


def test_one_check_answers_for_every_settle_booked_in_a_pass(world: World) -> None:
    for n in range(5):
        world.note(f"auth-{n}")
        world.authorizations[f"auth-{n}"] = _charged(f"auth-{n}")
    world.run()
    world.clock += FIRST_POLL
    result = world.run()
    assert world.checks == [(KEY, WORKSPACE)] and result.checked == 1
    assert world.follow_ups.pending() == 0


def test_a_settle_booked_after_the_passs_check_is_checked_in_the_next(world: World) -> None:
    world.note("auth-1")
    world.authorizations["auth-1"] = _charged("auth-1")
    world.run()
    world.clock += FIRST_POLL
    world.note("auth-2")
    world.authorizations["auth-2"] = _charged("auth-2")
    # auth-1's check is due this pass; it is made before auth-2's poll, which
    # comes due later, and books then.
    world.run()
    assert world.checks == [(KEY, WORKSPACE)]
    world.clock += FIRST_POLL
    world.run()
    assert world.checks == [(KEY, WORKSPACE)] * 2


def test_a_due_check_comes_before_the_keys_polls(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(budget_followups, "SHARE_PER_PASS", CHECK_READS + AUTHORIZATION_READS)
    world.note("auth-0")
    world.authorizations["auth-0"] = _charged("auth-0")
    world.run()
    world.clock += FIRST_POLL
    for n in range(1, 10):
        world.note(f"auth-{n}")
        world.authorizations[f"auth-{n}"] = _authorization(f"auth-{n}")
    # auth-0 books, but the share is spent before its check.
    monkeypatch.setattr(budget_followups, "SHARE_PER_PASS", AUTHORIZATION_READS)
    world.run()
    assert world.checks == []
    monkeypatch.setattr(budget_followups, "SHARE_PER_PASS", CHECK_READS + AUTHORIZATION_READS)
    world.clock += FIRST_POLL
    world.run()
    # The check is made first, then one poll fits.
    assert world.checks == [(KEY, WORKSPACE)]


def test_a_pass_reads_within_its_budget_and_serves_first_the_key_it_stopped_on(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(budget_followups, "READS_PER_PASS", 2 * SETTING_READS)
    for name in ("k1", "k2", "k3"):
        world.keys[name] = _key()
        world.note(f"auth-{name}", key_hash=name)
    result = world.run()
    assert result.reads_used == 2 * SETTING_READS
    assert [key for kind, key in world.reads] == ["k1", "k2"]
    world.run()
    # k3, which the last pass did not reach, is first.
    assert world.reads[2] == ("key", "k3")


def test_a_key_steps_only_within_its_share(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(budget_followups, "SHARE_PER_PASS", SETTING_READS + 2 * AUTHORIZATION_READS)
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


def test_the_defaults_fit_a_check_and_a_leased_poll_in_a_share() -> None:
    assert SHARE_PER_PASS <= READS_PER_PASS
    assert SETTING_READS + CHECK_READS + AUTHORIZATION_READS + budget_followups.DISPOSITION_READS <= SHARE_PER_PASS


def test_a_failed_read_is_told_and_its_settle_kept(world: World, caplog: pytest.LogCaptureFixture) -> None:
    world.note("auth-1")
    world.failing.add("key")
    with caplog.at_level(logging.WARNING):
        world.run(errors=1)
    assert "budget_alert.follow_up_key_unread" in caplog.text and world.waiting() == ["auth-1"]
    world.failing = {"authorization"}
    world.clock += FIRST_POLL
    with caplog.at_level(logging.WARNING):
        world.run(errors=1)
    assert "budget_alert.follow_up_authorization_unread" in caplog.text and world.waiting() == ["auth-1"]
    world.failing = set()
    world.authorizations["auth-1"] = _charged("auth-1")
    world.clock += UNBOOKED_POLL_SECONDS[1]
    world.run()
    assert world.checks == [(KEY, WORKSPACE)]


def test_a_failed_check_is_told_and_not_made_again(world: World, caplog: pytest.LogCaptureFixture) -> None:
    world.note("auth-1")
    world.authorizations["auth-1"] = _charged("auth-1")
    world.failing.add("check")
    world.run()
    world.clock += FIRST_POLL
    with caplog.at_level(logging.WARNING):
        world.run(errors=1)
    assert "budget_alert.follow_up_check_failed" in caplog.text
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


def test_the_follow_ups_keep_their_memory_bounded(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(budget_followups, "MAX_KEYS", 2)
    monkeypatch.setattr(budget_followups, "MAX_WAITING_PER_KEY", 2)
    for n in range(3):
        world.note(f"auth-{n}")
    world.note("auth-k2", key_hash="k2")
    world.note("auth-k3", key_hash="k3")
    assert world.follow_ups.pending() == 3
    world.keys["k2"] = _key()
    with caplog.at_level(logging.WARNING):
        world.run()
        world.run()
    assert caplog.text.count("budget_alert.follow_up_overflow dropped=2") == 1
    assert MAX_KEYS > 2 and MAX_WAITING_PER_KEY > 2


def test_a_setting_is_forgotten_past_its_ttl_once_its_key_is_not_followed(world: World) -> None:
    world.keys[KEY] = _key(alert_only=False)
    world.note("auth-1")
    world.run()
    assert KEY in world.follow_ups._settings
    world.clock += SETTING_TTL_SECONDS
    world.run()
    assert KEY not in world.follow_ups._settings


# The real check, over the async wire.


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
    follow_ups = BudgetFollowUps(clock=lambda: clock.now)
    follow_ups.enable()
    monkeypatch.setattr(budget_followups, "BUDGET_FOLLOW_UPS", follow_ups)
    clock.follow_ups = follow_ups
    return clock


def _alerting(env: Any, key_row: Any) -> None:
    env[0].update_key(key_row.hash, {"budget_alert_only": True, "limit_daily_microdollars": 1})


def test_an_accepted_settle_crossing_its_keys_budget_is_mailed_once_booked(
    env: Any, clocked: SimpleNamespace, mailed: list[Any],
) -> None:
    body, auth, key_row = prepare(env)
    _alerting(env, key_row)
    assert call(env, body).status_code == 202
    assert list(clocked.follow_ups._keys) == [key_row.hash]
    settings = env[3]
    clocked.follow_ups.run_pass(settings)
    clocked.now += FIRST_POLL
    clocked.follow_ups.run_pass(settings)
    assert mailed == []  # not yet booked
    # The settle is booked (here by a synchronous retry, as the drain would).
    assert call(env, body, synchronous=True).status_code == 200
    clocked.now += UNBOOKED_POLL_SECONDS[1]
    clocked.follow_ups.run_pass(settings)
    assert [(key, [window for window, _used, _limit in crossings]) for key, crossings in mailed] == [
        (key_row.hash, ["daily"]),
    ]


def test_a_synchronous_settle_crossing_its_keys_budget_is_mailed(
    env: Any, clocked: SimpleNamespace, mailed: list[Any],
) -> None:
    body, _auth, key_row = prepare(env)
    _alerting(env, key_row)
    assert call(env, body, synchronous=True).status_code == 200
    clocked.follow_ups.run_pass(env[3])
    clocked.now += FIRST_POLL
    clocked.follow_ups.run_pass(env[3])
    assert [key for key, _crossings in mailed] == [key_row.hash]


def test_a_settle_whose_key_does_not_alert_reads_nothing_more(
    env: Any, clocked: SimpleNamespace, mailed: list[Any],
) -> None:
    body, _auth, key_row = prepare(env)
    assert call(env, body, synchronous=True).status_code == 200
    clocked.follow_ups.run_pass(env[3])
    assert clocked.follow_ups.pending() == 0 and mailed == []


def test_an_async_refund_is_not_noted(env: Any, clocked: SimpleNamespace) -> None:
    body, _auth, _key_row = prepare(env, kind="refund")
    result = call(env, body)
    assert result.status_code == 202
    assert clocked.follow_ups.pending() == 0 and result.background is None


def test_an_accepted_settle_claims_its_milestones_after_the_answer(
    env: Any, clocked: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    claimed: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        acquisition, "record_successful_api_call_safely",
        lambda workspace_id, *, model, provider: claimed.append((workspace_id, model, provider)),
    )
    body, auth, _key_row = prepare(env)
    result = call(env, body)
    assert result.status_code == 202 and claimed == []
    asyncio.run(result.background())
    candidate = next(c for c in body["billing_snapshot"]["candidates"]
                     if c["endpoint_id"] == body["terminal"]["selected_endpoint"])
    assert claimed == [(auth.workspace_id, candidate["model_id"], candidate["provider"])]


def test_a_settle_answered_otherwise_does_neither(env: Any, clocked: SimpleNamespace) -> None:
    from trusted_router.services import async_settle_handler as handler

    handler.note_followups(handler.sync_required("disabled"), {})
    assert clocked.follow_ups.pending() == 0


# Where the pass runs (main.py).


@pytest.mark.parametrize(("surface", "ses", "runs"), [
    ("combined", True, True),
    ("control", True, True),
    ("combined", False, False),
    ("internal", True, False),
])
def test_the_pass_runs_only_where_budget_emails_are_sent(surface: str, ses: bool, runs: bool) -> None:
    fields = {key: value for key, value in SES.items() if surface != "internal"} if ses else {}
    settings = Settings(environment="test", service_surface=surface, **fields)
    app = create_app(settings, configure_store_arg=False, init_observability=False)
    names = [getattr(started, "__name__", "") for started in app.router.on_startup]
    assert ("_start_budget_follow_ups" in names) is runs


def test_the_started_pass_runs_every_interval_and_survives_a_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    settings = Settings(environment="test", service_surface="combined", **SES)
    app = create_app(settings, configure_store_arg=False, init_observability=False)
    (started,) = [s for s in app.router.on_startup if getattr(s, "__name__", "") == "_start_budget_follow_ups"]
    follow_ups = budget_followups.BUDGET_FOLLOW_UPS
    passes: list[Any] = []
    sleeps: list[float] = []
    tasks: list[Any] = []

    def run_pass(given: Any) -> budget_followups.PassResult:
        passes.append(given)
        if len(passes) == 1:
            raise RuntimeError("store unavailable")
        if len(passes) == 3:
            raise asyncio.CancelledError
        return budget_followups.PassResult()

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
    assert sleeps == [budget_followups.PASS_INTERVAL_SECONDS] * 2
    assert "budget alert follow-up pass failed" in caplog.text
