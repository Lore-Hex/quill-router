"""Step 1 of docs/design/fast-admission-terminals.md: which wire a leased
settle came on, and what its authorize said of a ticket.

Two kinds in the minute's counts, checked here on the module alone and
where each is counted: by the request that settles, and by the drain that
settles for it.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.requests import Request

from tests import test_async_settle_handler as async_harness
from tests import test_fastpath_marks as marks
from tests import test_fastpath_pilot_route as pilot
from tests.drain_pass_clock import injected_claim_time, injected_pass_time
from tests.test_async_settle_handler import env  # noqa: F401 - the async harness's fixture
from tests.test_fastpath_pilot_route import door  # noqa: F401 - the pilot harness's fixture
from trusted_router import billing_snapshot as billing
from trusted_router.config import Settings
from trusted_router.routes.internal import gateway
from trusted_router.services import leased_wire, shape_counts
from trusted_router.services.async_settle import snapshot_projection

LOGGER = "trusted_router.services.shape_counts"
# Everything a kind may be: fixed words and classes, and nothing else.
SETTLE = re.compile(
    r"settle(_already_decided)? wire=(async-v1|older) age=(live|expired|unknown) seq=(0|1|2-9|10\+|lease)"
)
AUTHORIZE = re.compile(r"authorize async=(ticket|ticket_ineligible|not_admitted|false_only|replay|no_header)")
SETTINGS = Settings(environment="test")
TTL = SETTINGS.async_settle_ticket_ttl_seconds
# How long after it is issued a ticket verifies: its life less the minute
# its window is backdated by.
GOOD = TTL - 60
CREATED = "2026-12-12T10:00:00Z"


def _counted(kind: str) -> dict[str, int]:
    pattern = SETTLE if kind == "settle" else AUTHORIZE
    counted = shape_counts.LEASED.pending()
    assert all(SETTLE.fullmatch(name) or AUTHORIZE.fullmatch(name) for name in counted), counted
    return {name: count for name, count in counted.items() if pattern.fullmatch(name)}


def _settles() -> dict[str, int]:
    return _counted("settle")


def _authorizes() -> dict[str, int]:
    return _counted("authorize")


def _hold(
    *, leased: bool = True, created_at: str | None = CREATED, seq: int | None = 0, lease_mark: str | None = None,
) -> Any:
    return SimpleNamespace(
        fastpath_envelope="sealed" if leased else None, created_at=created_at, heartbeat_seq=seq,
        lease_mark=lease_mark, id="gwa-4d2e9a17", workspace_id="ws-31337",
    )


def _after(seconds: float) -> str:
    created = dt.datetime.fromisoformat(CREATED.replace("Z", "+00:00"))
    return (created + dt.timedelta(seconds=seconds)).isoformat()


# -- the module --------------------------------------------------------------


def test_a_ticket_is_good_for_its_life_less_the_minute_it_is_backdated_by() -> None:
    assert TTL == 300 and leased_wire.ticket_seconds(SETTINGS) == GOOD == 240
    assert leased_wire.ticket_seconds(Settings(environment="test", async_settle_ticket_ttl_seconds=120)) == 60


def test_a_real_ticket_stops_verifying_when_the_age_reads_expired(env: Any) -> None:  # noqa: F811
    """The age is an estimate of a real ticket's window, so the two are held
    together: a ticket signed at an instant verifies until that instant plus
    what `ticket_seconds` says, and not after."""
    from trusted_router.async_settle_ticket import verify_lookup_ticket, verify_ticket

    _store, _db, rt, cfg = env
    body, _auth, _key = async_harness.prepare(env)
    issued = async_harness.NOW
    token, keys = body["settlement_ticket"], [rt.signer.trusted]
    claims = verify_lookup_ticket(token, keys, issued).model_dump()
    assert claims["exp"] - issued == leased_wire.ticket_seconds(cfg)
    began = dt.datetime.fromtimestamp(issued, tz=dt.UTC)
    hold = _hold(created_at=began.isoformat())
    last = began + dt.timedelta(seconds=claims["exp"] - issued)
    # The verifier a fresh settle goes through, not the one that looks up an
    # intent already written (which takes an expired ticket).
    assert verify_ticket(token, keys, claims, claims["exp"] - 1).exp == claims["exp"]
    assert leased_wire.ticket_age(hold, cfg, arrived_at=last - dt.timedelta(seconds=1)) == "live"
    with pytest.raises(ValueError):
        verify_ticket(token, keys, claims, claims["exp"])
    assert leased_wire.ticket_age(hold, cfg, arrived_at=last) == "expired"


@pytest.mark.parametrize(
    ("arrived", "expected"),
    [
        (_after(0), "live"), (_after(GOOD - 0.001), "live"), (_after(GOOD), "expired"),
        # Within the ticket's life as it is signed, and past what is left of
        # it once it is issued.
        (_after(TTL - 1), "expired"), (_after(86_400), "expired"),
        # A time with no zone is UTC, as the rows' are.
        ("2026-12-12T10:03:59", "live"), ("2026-12-12T10:04:00", "expired"),
        # A time in another zone is the instant it names, not its digits.
        ("2026-12-12T15:03:59+05:00", "live"), ("2026-12-12T15:04:00+05:00", "expired"),
        ("2026-12-12T02:03:59-08:00", "live"), ("2026-12-12T10:03:59Z", "live"), ("2026-12-12T10:04:00Z", "expired"),
        ("not a time", "unknown"), ("", "unknown"),
    ],
)
def test_a_holds_age_when_its_settle_arrived(arrived: str, expected: str) -> None:
    assert leased_wire.ticket_age(_hold(), SETTINGS, arrived_at=arrived) == expected


def test_an_arrival_may_be_a_time_itself_with_or_without_a_zone() -> None:
    began = dt.datetime(2026, 12, 12, 10, 0, tzinfo=dt.UTC)
    assert leased_wire.ticket_age(_hold(), SETTINGS, arrived_at=began + dt.timedelta(seconds=GOOD - 1)) == "live"
    assert leased_wire.ticket_age(_hold(), SETTINGS, arrived_at=began + dt.timedelta(seconds=GOOD)) == "expired"
    naive = dt.datetime(2026, 12, 12, 10, 3, 59)  # noqa: DTZ001 - a time with no zone is the case
    assert leased_wire.ticket_age(_hold(), SETTINGS, arrived_at=naive) == "live"
    assert leased_wire.ticket_age(_hold(), SETTINGS, arrived_at=naive + dt.timedelta(seconds=1)) == "expired"
    # In another zone it is the instant it names: 15:03:59 at +05:00 is 10:03:59 UTC.
    east = dt.timezone(dt.timedelta(hours=5))
    assert leased_wire.ticket_age(_hold(), SETTINGS, arrived_at=dt.datetime(2026, 12, 12, 15, 3, 59, tzinfo=east)) == "live"
    assert leased_wire.ticket_age(_hold(), SETTINGS, arrived_at=dt.datetime(2026, 12, 12, 15, 4, 0, tzinfo=east)) == "expired"


def test_a_holds_start_in_another_zone_is_the_instant_it_names() -> None:
    # 15:00 at +05:00 is the 10:00 UTC the other tests start at.
    hold = _hold(created_at="2026-12-12T15:00:00+05:00")
    assert leased_wire.ticket_age(hold, SETTINGS, arrived_at=_after(GOOD - 1)) == "live"
    assert leased_wire.ticket_age(hold, SETTINGS, arrived_at=_after(GOOD)) == "expired"


@pytest.mark.parametrize("created", [None, "", "not a time"])
def test_a_hold_with_no_readable_start_has_an_unknown_age(created: str | None) -> None:
    assert leased_wire.ticket_age(_hold(created_at=created), SETTINGS, arrived_at=_after(1)) == "unknown"


def test_with_no_arrival_given_a_holds_age_is_read_now() -> None:
    now = dt.datetime.now(dt.UTC)
    fresh = _hold(created_at=(now - dt.timedelta(seconds=GOOD - 30)).isoformat())
    stale = _hold(created_at=(now - dt.timedelta(seconds=GOOD + 30)).isoformat())
    assert leased_wire.ticket_age(fresh, SETTINGS) == "live"
    assert leased_wire.ticket_age(stale, SETTINGS) == "expired"


@pytest.mark.parametrize(
    ("seq", "expected"),
    [(None, "0"), (0, "0"), (-3, "0"), (1, "1"), (2, "2-9"), (9, "2-9"), (10, "10+"), (48_213, "10+")],
)
def test_a_streams_last_heartbeat_by_class(seq: int | None, expected: str) -> None:
    assert leased_wire.heartbeats(seq) == expected


@pytest.mark.parametrize(
    ("header", "replay", "additions", "expected"),
    [
        (False, False, {}, "no_header"),
        # No header is the whole answer, whatever else is true.
        (False, True, {"async_eligible": True, "settlement_ticket": "t"}, "no_header"),
        (True, True, {"async_eligible": False}, "replay"),
        (True, False, {"async_eligible": True, "settlement_ticket": "t", "billing_snapshot": {}}, "ticket"),
        (True, False, {"async_eligible": False, "settlement_ticket": "t", "billing_snapshot": {}}, "ticket_ineligible"),
        (True, False, {"async_eligible": False, "billing_snapshot": {}, "billing_snapshot_hash": "h"}, "not_admitted"),
        (True, False, {"async_eligible": False}, "false_only"),
        (True, False, {}, "false_only"),
        # Only the value true is a ticket to use.
        (True, False, {"async_eligible": "true", "settlement_ticket": "t"}, "ticket_ineligible"),
    ],
)
def test_what_an_authorize_said_of_a_ticket(
    header: bool, replay: bool, additions: dict[str, Any], expected: str,
) -> None:
    assert leased_wire.authorize_outcome(header=header, replay=replay, additions=additions) == expected


def test_a_leased_settle_is_counted_by_its_wire_its_age_and_its_streams_length() -> None:
    leased_wire.settled(_hold(seq=4), wire=leased_wire.WIRE_ASYNC, settings=SETTINGS, arrived_at=_after(10))
    leased_wire.settled(_hold(seq=0), wire=leased_wire.WIRE_OLDER, settings=SETTINGS, arrived_at=_after(900))
    leased_wire.settled(_hold(seq=0), wire=leased_wire.WIRE_OLDER, settings=SETTINGS, arrived_at=_after(901))
    assert shape_counts.LEASED.pending() == {
        "settle wire=async-v1 age=live seq=2-9": 1, "settle wire=older age=expired seq=0": 2,
    }


def _of_a_marked_workspace(*, held: bool = True, **changes: Any) -> Any:
    """A leased stream that froze its prices, of a workspace whose settles are marked."""
    return marks._authorization(
        marks._first_of_share(zero=held), **{"fastpath_envelope": "sealed", "created_at": CREATED, **changes})


def test_a_settle_of_the_hundredth_is_counted_beside_its_settle() -> None:
    """Step 8 leaves a hundredth of what it would mark with Python, and a size's gate
    counts those (section 8.1): nothing else says whose a settle was."""
    for count in (1, 2):
        leased_wire.settled(
            _of_a_marked_workspace(), wire=leased_wire.WIRE_ASYNC, settings=marks._settings(), arrived_at=_after(1))
        # In totals of its own, from the process's start, and not in the minute's
        # counts, which are carried from one line to the next. By the hour in
        # which its request was admitted, whenever its settle is written.
        assert shape_counts.HELD_BACK.totals() == {"step=8 admitted=2026-12-12T10": count}
        assert shape_counts.LEASED.pending() == {"settle wire=async-v1 age=live seq=0": count}
    assert shape_counts.LEASED.names is not None
    assert shape_counts.LEASED.names()("settle_held_back step=8") is False


@pytest.mark.parametrize(("created", "name"), [
    ("2026-12-12T10:59:59.999999Z", "step=8 admitted=2026-12-12T10"),
    ("2026-12-12T11:00:00Z", "step=8 admitted=2026-12-12T11"),
    # The hour is UTC's, whatever offset the time was written with.
    ("2026-12-12T01:30:00+02:00", "step=8 admitted=2026-12-11T23"),
    ("2026-12-31T23:30:00-01:00", "step=8 admitted=2027-01-01T00"),
    ("2026-12-12T10:00:00", "step=8 admitted=2026-12-12T10"),
    # Of one width, so the names are in the order of their hours.
    ("0999-01-02T03:04:05Z", "step=8 admitted=0999-01-02T03"),
])
def test_the_hundredths_settle_is_counted_under_the_hour_of_its_admission(created: str, name: str) -> None:
    """A size's gate takes the hours after its start (scripts/fastpath/close_off.py):
    a settle that was admitted before it may have been compared before it."""
    from scripts.fastpath import close_off

    leased_wire.settled(
        _of_a_marked_workspace(created_at=created), wire=leased_wire.WIRE_ASYNC, settings=marks._settings(),
        arrived_at=_after(90_000))
    assert shape_counts.HELD_BACK.totals() == {name: 1}
    assert close_off.HELD_BACK_NAME.fullmatch(name)


@pytest.mark.parametrize("created", [None, "", "soon", "2026-12-12"[:7]])
def test_a_hundredths_settle_that_says_no_time_of_admission_is_in_no_hour(created: str | None) -> None:
    """No hour is guessed for it: the gate's count is of what was surely admitted after the size began."""
    leased_wire.settled(
        _of_a_marked_workspace(created_at=created), wire=leased_wire.WIRE_ASYNC, settings=marks._settings(),
        arrived_at=_after(1))
    assert shape_counts.HELD_BACK.totals() == {} and sum(shape_counts.LEASED.pending().values()) == 1


@pytest.mark.parametrize(("held", "changes", "options", "closed"), [
    # Not the hundredth's id.
    (False, {}, {}, False),
    # A marked row is the auditor's, whatever its id.
    (True, {"lease_mark": "settle"}, {}, False),
    # Nobody's settles are marked, or not this workspace's.
    (True, {}, {"fastpath_settle_mark_workspaces": ""}, False),
    (True, {"workspace_id": marks.OTHER}, {}, False),
    # One that no mark would have been given: no stream that froze its prices.
    (True, {"stage_d_reason": "not_streaming"}, {}, False),
    (True, {"pricing_snapshot": None}, {}, False),
    # One whose answer was the authorization's disposition: it is counted as decided before, and not as the
    # hundredth's, whether or not an earlier try counted it.
    (True, {}, {}, True),
], ids=["another id", "marked", "no marks", "another workspace", "no stream", "no prices", "decided before"])
def test_no_other_settle_is_counted_as_the_hundredths(
    held: bool, changes: dict[str, Any], options: dict[str, Any], closed: bool,
) -> None:
    leased_wire.settled(
        _of_a_marked_workspace(held=held, **changes), wire=leased_wire.WIRE_OLDER,
        settings=marks._settings(**options), arrived_at=_after(1), closed=closed)
    assert shape_counts.HELD_BACK.totals() == {} and sum(shape_counts.LEASED.pending().values()) == 1


def test_a_second_marked_settle_emits_seq_lease_while_first_marked_and_unmarked_keep_row_seq(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    written: list[str] = []
    monkeypatch.setattr(shape_counts, "emit", lambda text: (written.append(text), len(text))[1])

    # Second-marked rows emit seq=lease on both wires and both settle/already_decided kinds.
    leased_wire.settled(
        _hold(seq=0, lease_mark="settle,hb"), wire=leased_wire.WIRE_ASYNC, settings=SETTINGS, arrived_at=_after(10),
    )
    leased_wire.settled(
        _hold(seq=0, lease_mark="settle,hb"),
        wire=leased_wire.WIRE_OLDER,
        settings=SETTINGS,
        arrived_at=_after(900),
        closed=True,
    )
    # First-marked ("settle") and unmarked (None) rows keep 0|1|2-9|10+ from heartbeat_seq.
    leased_wire.settled(
        _hold(seq=0, lease_mark="settle"), wire=leased_wire.WIRE_ASYNC, settings=SETTINGS, arrived_at=_after(10),
    )
    leased_wire.settled(
        _hold(seq=1, lease_mark="settle"), wire=leased_wire.WIRE_OLDER, settings=SETTINGS, arrived_at=_after(10),
    )
    leased_wire.settled(
        _hold(seq=5, lease_mark=None), wire=leased_wire.WIRE_OLDER, settings=SETTINGS, arrived_at=_after(10),
    )
    leased_wire.settled(
        _hold(seq=12, lease_mark=None), wire=leased_wire.WIRE_ASYNC, settings=SETTINGS, arrived_at=_after(10),
    )

    assert _settles() == {
        "settle wire=async-v1 age=live seq=lease": 1,
        "settle_already_decided wire=older age=expired seq=lease": 1,
        "settle wire=async-v1 age=live seq=0": 1,
        "settle wire=older age=live seq=1": 1,
        "settle wire=older age=live seq=2-9": 1,
        "settle wire=async-v1 age=live seq=10+": 1,
    }
    shape_counts.LEASED.flush()
    assert len(written) == 1
    assert "invalid" not in written[0]
    assert "seq=lease" in written[0]


def test_a_settle_its_closed_lease_had_decided_is_counted_apart() -> None:
    leased_wire.settled(_hold(), wire=leased_wire.WIRE_OLDER, settings=SETTINGS, arrived_at=_after(1), closed=True)
    leased_wire.settled(_hold(seq=3), wire=leased_wire.WIRE_ASYNC, settings=SETTINGS, arrived_at=_after(1), closed=True)
    leased_wire.settled(_hold(), wire=leased_wire.WIRE_OLDER, settings=SETTINGS, arrived_at=_after(1))
    assert shape_counts.LEASED.pending() == {
        "settle_already_decided wire=older age=live seq=0": 1, "settle_already_decided wire=async-v1 age=live seq=2-9": 1,
        "settle wire=older age=live seq=0": 1,
    }
    assert shape_counts.LEASED.names is not None
    allowed = shape_counts.LEASED.names()
    assert all(allowed(name) is True for name in shape_counts.LEASED.pending())
    assert allowed("invalid") is False
    assert allowed("settle wire=older age=live seq=7") is False


def test_a_leased_authorize_is_counted_by_what_it_said() -> None:
    leased_wire.authorized(_hold(), header=True, replay=False, additions={"async_eligible": True})
    leased_wire.authorized(_hold(), header=False, replay=False, additions={})
    assert shape_counts.LEASED.pending() == {"authorize async=ticket": 1, "authorize async=no_header": 1}


def test_the_minutes_line_reads_as_the_runbook_says(monkeypatch: pytest.MonkeyPatch) -> None:
    written: list[str] = []

    def record(text: str) -> int:
        written.append(text)
        return len(text)

    monkeypatch.setattr(shape_counts, "emit", record)
    leased_wire.settled(_hold(seq=1), wire=leased_wire.WIRE_OLDER, settings=SETTINGS, arrived_at=_after(1))
    leased_wire.authorized(_hold(), header=True, replay=True, additions={})
    shape_counts.LEASED.flush()
    assert len(written) == 1
    assert written[0] == (
        f"INFO {LOGGER} metric=leased_wire more=0 "
        'counts={"settle wire=older age=live seq=1":1,"authorize async=replay":1}\n'
    )


def test_a_hold_that_is_not_leased_is_not_counted() -> None:
    leased_wire.settled(_hold(leased=False), wire=leased_wire.WIRE_OLDER, settings=SETTINGS)
    leased_wire.authorized(_hold(leased=False), header=True, replay=False, additions={"async_eligible": True})
    assert shape_counts.LEASED.pending() == {}


def test_a_kind_does_not_say_whose_the_hold_is() -> None:
    hold = _hold(seq=48_213)
    leased_wire.settled(hold, wire=leased_wire.WIRE_ASYNC, settings=SETTINGS, arrived_at=_after(1))
    leased_wire.authorized(
        hold, header=True, replay=False,
        additions={"async_eligible": True, "settlement_ticket": "eyJ0aWNrZXQ", "generation_id": "gen-77aa"},
    )
    assert _settles() == {"settle wire=async-v1 age=live seq=10+": 1}
    assert _authorizes() == {"authorize async=ticket": 1}
    text = " ".join(shape_counts.LEASED.pending())
    for said in (hold.id, hold.workspace_id, "sealed", "eyJ0aWNrZXQ", "gen-77aa", "48213", CREATED):
        assert said not in text


def test_a_wire_outside_the_two_is_counted_as_the_older() -> None:
    leased_wire.settled(_hold(), wire="gwa-4d2e9a17", settings=SETTINGS, arrived_at=_after(1))
    assert _settles() == {"settle wire=older age=live seq=0": 1}


class _Raises:
    def __getattr__(self, name: str) -> Any:
        raise RuntimeError(name)


@pytest.mark.parametrize("bad", [None, object(), _Raises()], ids=["none", "object", "raises"])
def test_a_hold_that_cannot_be_read_fails_no_caller(bad: Any) -> None:
    leased_wire.settled(bad, wire=leased_wire.WIRE_OLDER, settings=SETTINGS)
    leased_wire.authorized(bad, header=True, replay=False, additions={})
    leased_wire.settled(_hold(), wire=leased_wire.WIRE_OLDER, settings=bad, arrived_at=_after(1))
    leased_wire.authorized(_hold(), header=True, replay=False, additions=bad)
    assert shape_counts.LEASED.pending() == {}


def test_a_tally_that_fails_fails_no_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_name: str) -> None:
        raise OSError("the tally is broken")

    monkeypatch.setattr(shape_counts.LEASED, "add", broken)
    leased_wire.settled(_hold(), wire=leased_wire.WIRE_OLDER, settings=SETTINGS, arrived_at=_after(1))
    leased_wire.authorized(_hold(), header=True, replay=False, additions={})


# -- where a leased settle is written ----------------------------------------


def _begins_a_day_ahead(database: Any, authorization_id: str) -> None:
    """The hold starts a day from now. Its settle arrives by the real calendar,
    and no stall of the runner before it outlasts a ticket's good time."""
    row = database.gateway_authorizations[authorization_id]
    row["created_at"] += dt.timedelta(days=1)
    began = row["created_at"].isoformat().replace("+00:00", "Z")
    row["payload"] = json.dumps({**json.loads(row["payload"]), "created_at": began})


def _authorize(key: Any, *, headers: dict[str, str] | None = None) -> dict[str, Any]:
    request = pilot._request()
    if headers:
        raw = list(request.scope["headers"]) + [(name.lower().encode(), value.encode()) for name, value in headers.items()]
        request = Request({**request.scope, "headers": raw})
    authorized = gateway._authorize_gateway_sync(request, pilot._body(key.hash), pilot._pilot())["data"]
    _begins_a_day_ahead(gateway.spanner_settle_outbox()._database, authorized["authorization_id"])
    return authorized


def test_a_leased_settle_on_the_older_wire_writes_its_line_once(door: Any) -> None:  # noqa: F811
    _store, _database, key = pilot._seed()
    authorized = _authorize(key)
    body = pilot._settle_body(authorized)
    gateway._settle_gateway_authorization(body, success=True, settings=pilot._pilot())
    assert _settles() == {"settle wire=older age=live seq=0": 1}
    # Sent again it is a replay of a settled row: no second settle won.
    gateway._settle_gateway_authorization(body, success=True, settings=pilot._pilot())
    assert sum(_settles().values()) == 1


def test_a_leased_refund_writes_no_settle_line(door: Any) -> None:  # noqa: F811
    _store, _database, key = pilot._seed()
    authorized = _authorize(key)
    gateway._settle_gateway_authorization(pilot._settle_body(authorized, success=False), success=False, settings=pilot._pilot())
    assert _settles() == {}


def test_a_settle_the_lease_has_not_decided_writes_no_line_until_the_drain_finishes_it(door: Any) -> None:  # noqa: F811
    from trusted_router.services import settle_outbox_drain

    _store, database, key = pilot._seed()
    authorized = _authorize(key)
    door.answers["/v1/settle"] = {"Status": "recorded"}
    gateway._settle_gateway_authorization(pilot._settle_body(authorized), success=True, settings=pilot._pilot())
    assert _settles() == {}

    door.answers["/v1/settle"] = {"Status": "won", "Kind": "settle", "Charge": 306}
    row = pilot._pending_intents(database, authorized["authorization_id"])[0]
    row["next_attempt_at"] = "2020-01-01T00:00:00Z"
    row["lease_owner"] = row["leased_until"] = None
    settle_outbox_drain.drain_settle_outbox(10)
    assert pilot._pending_intents(database, authorized["authorization_id"])[0]["status"] == "done"
    # The older wire's intent, settled by the drain: still the older wire.
    assert _settles() == {"settle wire=older age=live seq=0": 1}


def test_a_refund_the_drain_finishes_writes_no_settle_line(door: Any) -> None:  # noqa: F811
    from trusted_router.services import settle_outbox_drain

    store, database, key = pilot._seed()
    authorized = _authorize(key)
    door.answers["/v1/refund"] = {"Status": "recorded"}
    gateway._settle_gateway_authorization(pilot._settle_body(authorized, success=False), success=False, settings=pilot._pilot())
    door.answers["/v1/refund"] = {"Status": "won", "Kind": "refund", "Charge": 0}
    row = pilot._pending_intents(database, authorized["authorization_id"])[0]
    assert row["intent_kind"] == "refund" and row["status"] == "pending"
    row["next_attempt_at"] = "2020-01-01T00:00:00Z"
    row["lease_owner"] = row["leased_until"] = None
    settle_outbox_drain.drain_settle_outbox(10)
    assert pilot._pending_intents(database, authorized["authorization_id"])[0]["status"] == "done"
    hold = store.get_gateway_authorization(authorized["authorization_id"])
    assert hold is not None and hold.settled and hold.finalization_outcome == "refunded"
    assert _settles() == {}


def test_a_refunds_intent_that_finds_the_settle_won_writes_no_settle_line_of_its_own(door: Any) -> None:  # noqa: F811
    """Both kinds' intents can be waiting on one hold. The settle's own row
    counts the settle; the refund's row, told the settle won, counts none."""
    from trusted_router.services import settle_outbox_drain

    store, database, key = pilot._seed()
    authorized = _authorize(key)
    door.answers["/v1/refund"] = {"Status": "recorded"}
    gateway._settle_gateway_authorization(pilot._settle_body(authorized, success=False), success=False, settings=pilot._pilot())
    door.answers["/v1/refund"] = {"Status": "won", "Kind": "settle", "Charge": 306}
    row = pilot._pending_intents(database, authorized["authorization_id"])[0]
    assert row["intent_kind"] == "refund" and row["status"] == "pending"
    row["next_attempt_at"] = "2020-01-01T00:00:00Z"
    row["lease_owner"] = row["leased_until"] = None
    settle_outbox_drain.drain_settle_outbox(10)
    # The refund's row writes nothing for the settle: it waits, and the
    # hold is the settle's own row's to finish.
    hold = store.get_gateway_authorization(authorized["authorization_id"])
    assert hold is not None and not hold.settled
    assert pilot._pending_intents(database, authorized["authorization_id"])[0]["status"] != "done"
    assert _settles() == {}


def test_a_drains_line_ages_the_hold_by_when_its_settle_arrived_not_by_when_it_is_written(door: Any) -> None:  # noqa: F811
    from trusted_router.services import settle_outbox_drain

    store, database, key = pilot._seed()
    authorized = _authorize(key)
    door.answers["/v1/settle"] = {"Status": "recorded"}
    gateway._settle_gateway_authorization(pilot._settle_body(authorized), success=True, settings=pilot._pilot())
    door.answers["/v1/settle"] = {"Status": "won", "Kind": "settle", "Charge": 306}
    row = pilot._pending_intents(database, authorized["authorization_id"])[0]
    row["next_attempt_at"] = "2020-01-01T00:00:00Z"
    row["lease_owner"] = row["leased_until"] = None
    # The settle arrived after a ticket's good time from the hold's start,
    # though the drain writes its records now, within it.
    hold = store.get_gateway_authorization(authorized["authorization_id"])
    began = dt.datetime.fromisoformat(hold.created_at.replace("Z", "+00:00"))
    arrived = (began + dt.timedelta(seconds=GOOD + 1)).isoformat().replace("+00:00", "Z")
    row["created_at"] = arrived
    settle_outbox_drain.drain_settle_outbox(10)
    assert _settles() == {"settle wire=older age=expired seq=0": 1}


def test_the_older_wire_reads_the_arrival_before_it_asks_the_lease(
    door: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    """Asking the lease can take what a ticket has left: the age is of the
    settle's arrival, not of when its records were written."""
    from trusted_router.services import fastpath_settle

    asked: list[dt.datetime] = []
    counted: list[Any] = []
    forward = fastpath_settle.forward_terminal

    def slow(*args: Any, **kwargs: Any) -> Any:
        asked.append(dt.datetime.now(dt.UTC))
        return forward(*args, **kwargs)

    monkeypatch.setattr(fastpath_settle, "forward_terminal", slow)
    monkeypatch.setattr(leased_wire, "settled", lambda _hold, **kwargs: counted.append(kwargs))
    _store, _database, key = pilot._seed()
    authorized = _authorize(key)
    gateway._settle_gateway_authorization(pilot._settle_body(authorized), success=True, settings=pilot._pilot())
    (kwargs,) = counted
    (asked_at,) = asked
    assert isinstance(kwargs["arrived_at"], dt.datetime) and kwargs["arrived_at"].tzinfo is not None
    assert kwargs["arrived_at"] <= asked_at
    assert kwargs["wire"] == leased_wire.WIRE_OLDER and kwargs["closed"] is False


# What a closed lease answers when a settle's earlier try already landed:
# settled, with outcome settled. A closed lease's zero reap (SnapshotSeq 0) is
# recorded as a refund and is not counted as settle or settle_already_decided.
SETTLED_AT_CLOSE = {"Status": "settled", "Outcome": "settled", "Cost": 306, "CostKnown": True}
ZERO_REAP_AT_CLOSE = {
    "Status": "settled", "Outcome": "reaped_snapshot", "Cost": 0, "CostKnown": True, "SnapshotSeq": 0,
}


def test_a_settle_its_closed_lease_had_reaped_is_not_counted_as_one_that_won(door: Any) -> None:  # noqa: F811
    store, _database, key = pilot._seed()
    authorized = _authorize(key)
    door.answers["/v1/settle"] = SETTLED_AT_CLOSE
    data = gateway._settle_gateway_authorization(
        pilot._settle_body(authorized), success=True, settings=pilot._pilot(),
    )["data"]
    hold = store.get_gateway_authorization(authorized["authorization_id"])
    assert data["settled"] is True and hold is not None and hold.settled
    assert _settles() == {"settle_already_decided wire=older age=live seq=0": 1}

    zero_auth = _authorize(key)
    door.answers["/v1/settle"] = ZERO_REAP_AT_CLOSE
    zero_data = gateway._settle_gateway_authorization(
        pilot._settle_body(zero_auth), success=True, settings=pilot._pilot(),
    )["data"]
    zero_hold = store.get_gateway_authorization(zero_auth["authorization_id"])
    assert zero_data["settled"] is False and zero_data["finalization_outcome"] == "refunded"
    assert zero_hold is not None and zero_hold.settled and zero_hold.zero_reap_at is not None
    assert _settles() == {"settle_already_decided wire=older age=live seq=0": 1}


def test_a_settle_the_drain_finishes_after_its_lease_closed_is_counted_apart(
    door: Any, caplog: pytest.LogCaptureFixture,  # noqa: F811
) -> None:
    from trusted_router.services import settle_outbox_drain

    caplog.set_level(logging.INFO, logger="trusted_router.services.settle_outbox_drain")
    store, database, key = pilot._seed()
    authorized = _authorize(key)
    door.answers["/v1/settle"] = {"Status": "recorded"}
    gateway._settle_gateway_authorization(pilot._settle_body(authorized), success=True, settings=pilot._pilot())
    door.answers["/v1/settle"] = SETTLED_AT_CLOSE
    row = pilot._pending_intents(database, authorized["authorization_id"])[0]
    row["next_attempt_at"] = "2020-01-01T00:00:00Z"
    row["lease_owner"] = row["leased_until"] = None
    settled_drain = settle_outbox_drain.drain_settle_outbox(10)
    assert settled_drain["recovered_micro"] == 306
    assert settled_drain["outcomes"] == {"settled_now": 1}
    assert pilot._pending_intents(database, authorized["authorization_id"])[0]["status"] == "done"
    assert _settles() == {"settle_already_decided wire=older age=live seq=0": 1}

    caplog.clear()
    zero_auth = _authorize(key)
    door.answers["/v1/settle"] = {"Status": "recorded"}
    gateway._settle_gateway_authorization(pilot._settle_body(zero_auth), success=True, settings=pilot._pilot())
    door.answers["/v1/settle"] = ZERO_REAP_AT_CLOSE
    zero_row = pilot._pending_intents(database, zero_auth["authorization_id"])[0]
    zero_row["next_attempt_at"] = "2020-01-01T00:00:00Z"
    zero_row["lease_owner"] = zero_row["leased_until"] = None
    zero_drain = settle_outbox_drain.drain_settle_outbox(10)
    assert zero_drain["recovered_micro"] == 0
    assert zero_drain["outcomes"] == {"already_settled_with_charge": 1}
    assert "recovered settle charge" not in caplog.text
    assert pilot._pending_intents(database, zero_auth["authorization_id"])[0]["status"] == "done"
    zero_hold = store.get_gateway_authorization(zero_auth["authorization_id"])
    assert zero_hold is not None and zero_hold.finalization_outcome == "refunded"
    assert _settles() == {"settle_already_decided wire=older age=live seq=0": 1}


@pytest.mark.parametrize(
    ("kind", "charge"),
    [
        ("won_reap", 77),
        ("closed_reap", 55),
        ("written_first", 66),
    ],
    ids=["won_reap", "closed_reap", "written_first"],
)
def test_a_reaped_snapshot_the_drain_finishes_is_not_counted_as_a_settle(
    door: Any, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    kind: str, charge: int,
) -> None:
    """When a heartbeated stream is finalized via reaped_snapshot in the drain,
    _apply_leased emits no leased_wire.settled count, reports REAPED_SNAPSHOT,
    and adds nothing to recovered_micro. Its snapshot's charge is booked, so
    the workspace still gets its auto-refill check. So too when another
    writer records the same end between this row's answer and its commit."""
    from trusted_router.services import refill_followups, settle_outbox_drain

    noted: list[str] = []
    monkeypatch.setattr(refill_followups, "FOLLOW_UPS", SimpleNamespace(
        note=lambda _workspace_id, authorization_id: noted.append(authorization_id), note_unplaced=noted.append,
    ))
    caplog.set_level(logging.INFO, logger="trusted_router.services.settle_outbox_drain")
    store, database, key = pilot._seed()
    authorized = _authorize(key)
    usage = {
        "input_tokens": 100,
        "output_tokens": 40,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
        "price_tier_input_tokens": 0,
        "reasoning_tokens": 0,
    }
    auth_row = database.gateway_authorizations[authorized["authorization_id"]]
    auth_row["heartbeat_seq"] = 1
    auth_row["started_at"] = dt.datetime.now(dt.UTC)
    auth_row["selected_endpoint_id"] = authorized["endpoint_id"]
    auth_row["delivered_usage"] = json.dumps(usage, sort_keys=True, separators=(",", ":"))
    snapshot = {"counts": dict(usage), "endpoint": authorized["endpoint_id"], "charge": charge}
    answer = (
        {"Status": "won", "Kind": "reap", "Charge": charge, "SnapshotSeq": 1, "Snapshot": snapshot}
        if kind == "won_reap"
        else {
            "Status": "settled", "Outcome": "reaped_snapshot", "Cost": charge,
            "CostKnown": True, "SnapshotSeq": 1, "Snapshot": snapshot,
        }
    )
    door.answers["/v1/settle"] = {"Status": "recorded"}
    gateway._settle_gateway_authorization(pilot._settle_body(authorized), success=True, settings=pilot._pilot())
    door.answers["/v1/settle"] = answer
    row = pilot._pending_intents(database, authorized["authorization_id"])[0]
    assert int(row["actual_cost_micro"]) == 306 > charge
    row["next_attempt_at"] = "2020-01-01T00:00:00Z"
    row["lease_owner"] = row["leased_until"] = None
    noted.clear()  # the request's own note
    finalize, writers = store.typed_finalize_leased_result, []

    def finalized_after_another(*args: Any, **kwargs: Any) -> Any:
        writers.append(finalize(*args, **kwargs))
        return finalize(*args, **kwargs)

    if kind == "written_first":
        monkeypatch.setattr(type(store), "typed_finalize_leased_result", staticmethod(finalized_after_another))
    drained = settle_outbox_drain.drain_settle_outbox(10)
    assert [writer[0].finalized for writer in writers] == ([True] if kind == "written_first" else [])
    assert drained["recovered_micro"] == 0
    assert drained["outcomes"] == {"reaped_snapshot": 1}
    assert "recovered settle charge" not in caplog.text
    assert "gateway.settle_lost" in caplog.text and "disposition=reaped_snapshot" in caplog.text
    assert pilot._pending_intents(database, authorized["authorization_id"])[0]["status"] == "done"
    hold = store.get_gateway_authorization(authorized["authorization_id"])
    assert hold is not None and hold.finalization_outcome == "reaped_snapshot"
    assert noted == [hold.id]
    assert _settles() == {}


def _worker_pass() -> dict[str, Any]:
    """One pass of the dedicated worker, whose budget and lease only a test's
    own clock could spend."""
    from trusted_router.services import settle_outbox_worker

    with injected_pass_time(pytest.MonkeyPatch()), injected_claim_time():
        return settle_outbox_worker.drain_pass(
            10, settings=pilot._pilot(settle_outbox_fast_drain_enabled=True, settle_outbox_worker_concurrency=1),
        )


@pytest.mark.parametrize("runner", ["drain", "worker"])
def test_an_earlier_deliverys_price_is_recorded_and_not_counted_as_recovered(
    door: Any, caplog: pytest.LogCaptureFixture, runner: str,  # noqa: F811
) -> None:
    """The lease settled an earlier delivery at 55 and its answer was lost. A
    later one, at 306, is told 55: that is booked, and 306 recovered nothing."""
    from trusted_router.services import settle_outbox_drain

    caplog.set_level(logging.INFO, logger="trusted_router.services.settle_outbox_drain")
    store, database, key = pilot._seed()
    authorized = _authorize(key)
    door.answers["/v1/settle"] = {"Status": "recorded"}
    gateway._settle_gateway_authorization(pilot._settle_body(authorized), success=True, settings=pilot._pilot())
    door.answers["/v1/settle"] = {"Status": "won", "Kind": "settle", "Charge": 55}
    row = pilot._pending_intents(database, authorized["authorization_id"])[0]
    assert int(row["actual_cost_micro"]) == 306
    row["next_attempt_at"] = "2020-01-01T00:00:00Z"
    row["lease_owner"] = row["leased_until"] = None
    if runner == "drain":
        drained = settle_outbox_drain.drain_settle_outbox(10)
    else:
        drained = _worker_pass()
    assert drained["recovered_micro"] == 0
    assert drained["outcomes"] == {"already_settled_with_charge": 1}
    assert "recovered settle charge" not in caplog.text
    assert pilot._pending_intents(database, authorized["authorization_id"])[0]["status"] == "done"
    hold = store.get_gateway_authorization(authorized["authorization_id"])
    assert hold is not None and hold.finalization_outcome == "settled" and hold.finalized_cost_microdollars == 55
    assert _settles() == {"settle wire=older age=live seq=0": 1}


def test_drain_and_worker_do_not_count_non_own_leased_decisions_as_recovered(
    door: Any, caplog: pytest.LogCaptureFixture,  # noqa: F811
) -> None:
    """Only a terminal's own recorded decision returns SETTLED_NOW and adds to
    recovered_micro across the drain and the dedicated worker."""
    from trusted_router.services import settle_outbox_drain

    caplog.set_level(logging.INFO, logger="trusted_router.services.settle_outbox_drain")
    store, database, key = pilot._seed()

    # Worker: snapshot reap cheaper than the settle's asked 306 adds 0.
    snap_auth = _authorize(key)
    usage = {
        "input_tokens": 100, "output_tokens": 40, "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0, "price_tier_input_tokens": 0, "reasoning_tokens": 0,
    }
    snapshot = {"counts": usage, "endpoint": snap_auth["endpoint_id"], "charge": 55}
    door.answers["/v1/settle"] = {"Status": "recorded"}
    gateway._settle_gateway_authorization(pilot._settle_body(snap_auth), success=True, settings=pilot._pilot())
    door.answers["/v1/settle"] = {
        "Status": "won", "Kind": "reap", "Charge": 55, "SnapshotSeq": 1, "Snapshot": snapshot,
    }
    snap_row = pilot._pending_intents(database, snap_auth["authorization_id"])[0]
    snap_row["next_attempt_at"] = "2020-01-01T00:00:00Z"
    snap_row["lease_owner"] = snap_row["leased_until"] = None
    worker_res = _worker_pass()
    assert worker_res["recovered_micro"] == 0
    assert worker_res["outcomes"] == {"reaped_snapshot": 1}
    assert "recovered settle charge" not in caplog.text

    # Drain: settle lost to a refund or release adds 0 and marks done.
    for answer in (
        {"Status": "won", "Kind": "refund", "Charge": 0},
        {"Status": "settled", "Outcome": "released", "Cost": 0, "CostKnown": True},
    ):
        caplog.clear()
        auth = _authorize(key)
        door.answers["/v1/settle"] = {"Status": "recorded"}
        gateway._settle_gateway_authorization(pilot._settle_body(auth), success=True, settings=pilot._pilot())
        door.answers["/v1/settle"] = answer
        row = pilot._pending_intents(database, auth["authorization_id"])[0]
        row["next_attempt_at"] = "2020-01-01T00:00:00Z"
        row["lease_owner"] = row["leased_until"] = None
        drained = settle_outbox_drain.drain_settle_outbox(10)
        assert drained["recovered_micro"] == 0
        assert drained["outcomes"] == {"already_settled_with_charge": 1}
        assert "recovered settle charge" not in caplog.text
        assert pilot._pending_intents(database, auth["authorization_id"])[0]["status"] == "done"

    # Drain: refund told a zero reap returns ALREADY_RELEASED_FREE, marks done.
    caplog.clear()
    ref_auth = _authorize(key)
    door.answers["/v1/refund"] = {"Status": "recorded"}
    gateway._settle_gateway_authorization(pilot._settle_body(ref_auth, success=False), success=False, settings=pilot._pilot())
    door.answers["/v1/refund"] = ZERO_REAP_AT_CLOSE
    ref_row = pilot._pending_intents(database, ref_auth["authorization_id"])[0]
    ref_row["next_attempt_at"] = "2020-01-01T00:00:00Z"
    ref_row["lease_owner"] = ref_row["leased_until"] = None
    ref_drain = settle_outbox_drain.drain_settle_outbox(10)
    assert ref_drain["recovered_micro"] == 0
    assert ref_drain["outcomes"] == {"already_released_free": 1}
    assert "recovered settle charge" not in caplog.text
    assert pilot._pending_intents(database, ref_auth["authorization_id"])[0]["status"] == "done"
    hold = store.get_gateway_authorization(ref_auth["authorization_id"])
    assert hold is not None and hold.finalization_outcome == "refunded" and hold.zero_reap_at is not None


def test_the_leases_decision_says_when_the_lease_had_closed_first() -> None:
    from trusted_router.services import fastpath_settle

    assert fastpath_settle.Decision(success=True, charge=1, generation=None).closed is False


def test_the_drain_reads_its_settings_once_and_a_count_cannot_fail_the_settle(
    door: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    """The count is given the settings the apply already holds. Reading them
    again, after the charge is booked, was a second place to fail: a settle
    answered 401 with its row settled."""
    from trusted_router.services import fastpath_settle, settle_outbox_drain

    _store, database, key = pilot._seed()
    authorized = _authorize(key)
    door.answers["/v1/settle"] = {"Status": "recorded"}
    gateway._settle_gateway_authorization(pilot._settle_body(authorized), success=True, settings=pilot._pilot())
    door.answers["/v1/settle"] = {"Status": "won", "Kind": "settle", "Charge": 306}
    row = pilot._pending_intents(database, authorized["authorization_id"])[0]
    row["next_attempt_at"] = "2020-01-01T00:00:00Z"
    row["lease_owner"] = row["leased_until"] = None

    import sys

    from trusted_router import config

    real = config.get_settings
    asked: list[int] = []
    forward = fastpath_settle.forward_terminal

    def forwarded(*args: Any, **kwargs: Any) -> Any:
        asked.append(1)
        return forward(*args, **kwargs)

    def settings() -> Any:
        # Only the leased apply's own reads: what it calls reads its own.
        if asked and sys._getframe(1).f_code.co_name == "_apply_leased":
            raise ValueError("settings read after the lease was asked")
        return real()

    monkeypatch.setattr(config, "get_settings", settings)
    monkeypatch.setattr(fastpath_settle, "forward_terminal", forwarded)
    settle_outbox_drain.drain_settle_outbox(10)
    assert pilot._pending_intents(database, authorized["authorization_id"])[0]["status"] == "done"
    assert asked and _settles() == {"settle wire=older age=live seq=0": 1}


def test_a_settled_streams_line_says_how_long_a_stream_it_was(door: Any) -> None:  # noqa: F811
    _store, database, key = pilot._seed()
    authorized = _authorize(key)
    database.gateway_authorizations[authorized["authorization_id"]]["heartbeat_seq"] = 12
    gateway._settle_gateway_authorization(pilot._settle_body(authorized), success=True, settings=pilot._pilot())
    assert _settles() == {"settle wire=older age=live seq=10+": 1}


def test_a_settle_that_is_not_leased_writes_no_line(door: Any) -> None:  # noqa: F811
    _store, _database, key = pilot._seed()
    settings = pilot._pilot(fastpath_pilot_enabled=False)
    authorized = gateway._authorize_gateway_sync(pilot._request(), pilot._body(key.hash), settings)["data"]
    gateway._settle_gateway_authorization(pilot._settle_body(authorized), success=True, settings=settings)
    assert shape_counts.LEASED.pending() == {}


def test_a_leased_settle_on_async_v1_writes_its_line_from_the_drain(
    env: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    from tests.test_fastpath_frontdoor import _Door, _transport
    from trusted_router.services import fastpath_frontdoor as fd

    _store, _db, _rt, cfg = env
    cfg.fastpath_pilot_workspaces = "ws-v1"
    cfg.parse_fastpath_pilot()
    cfg.async_settle_fastpath_overlap_workspaces = "ws-v1"
    cfg.parse_fastpath_overlap_workspaces()
    body, auth, _key = async_harness.prepare(env, authorize=async_harness.LEASED)
    _begins_a_day_ahead(_db, auth.id)
    charge = body["terminal"]["charge_micro"]
    lease = _Door({"/v1/settle": {"Status": "won", "Kind": "settle", "Charge": charge, "Outcome": "", "Cost": 0, "CostKnown": False}})
    client = fd.FrontDoorClient(
        lambda _budget: ("10.0.0.1:8080",), timeout_seconds=60.0, clock=lambda: 0.0,
        transport=_transport({"10.0.0.1:8080": lease}),
    )
    monkeypatch.setattr(gateway, "_fastpath_client", client)

    assert async_harness.call(env, body).status_code == 202
    assert _settles() == {}  # accepted, not yet settled
    assert async_harness._drain_async()["outcomes"] == {"settled_now": 1}
    assert _settles() == {"settle wire=async-v1 age=live seq=0": 1}
    # A replay of the accepted settle settles nothing more.
    assert async_harness.call(env, body).status_code == 200
    assert sum(_settles().values()) == 1


# -- where a leased authorize is written -------------------------------------


def test_a_leased_authorize_the_gateway_did_not_ask_a_ticket_of(door: Any) -> None:  # noqa: F811
    _store, _database, key = pilot._seed()
    _authorize(key)
    assert _authorizes() == {"authorize async=no_header": 1}


def test_a_leased_authorize_that_asked_and_was_not_admitted(door: Any) -> None:  # noqa: F811
    _store, _database, key = pilot._seed()
    data = _authorize(key, headers={"X-TR-Settlement-Mode": "async-v1"})
    # This control plane has no authority to sign one: false and no more.
    assert data["async_eligible"] is False and "settlement_ticket" not in data and "billing_snapshot" not in data
    assert _authorizes() == {"authorize async=false_only": 1}


def test_an_authorize_that_is_not_leased_writes_no_line(door: Any) -> None:  # noqa: F811
    _store, _database, key = pilot._seed()
    settings = pilot._pilot(fastpath_pilot_enabled=False)
    gateway._authorize_gateway_sync(pilot._request(), pilot._body(key.hash), settings)
    assert _authorizes() == {}


def test_what_the_real_projection_says_reads_as_a_ticket_or_as_not_admitted(env: Any) -> None:  # noqa: F811
    """The outcome is read from what authorize adds to its answer, so the
    real projection's two answers for a leased hold are read here."""
    _store, _db, rt, cfg = env
    cfg.fastpath_pilot_workspaces = "ws-v1"
    cfg.parse_fastpath_pilot()
    cfg.async_settle_fastpath_overlap_workspaces = "ws-v1"
    cfg.parse_fastpath_overlap_workspaces()
    _body, auth, _key = async_harness.prepare(env, authorize=async_harness.LEASED)
    snapshot = billing.parse_snapshot(async_harness.json.dumps(async_harness.WIRE["billing_snapshot"]))

    def projected() -> dict[str, Any]:
        return snapshot_projection(
            authorization=auth, snapshot=snapshot, requested=billing.Eligibility(), runtime=rt, settings=cfg,
            now=async_harness.NOW,
        )

    assert leased_wire.authorize_outcome(header=True, replay=False, additions=projected()) == "ticket"
    cfg.async_settle_fastpath_overlap_workspaces = ""
    cfg.parse_fastpath_overlap_workspaces()
    assert leased_wire.authorize_outcome(header=True, replay=False, additions=projected()) == "not_admitted"


def test_authorize_response_without_request_skips_leased_wire_count(door: Any) -> None:  # noqa: F811
    """Calling _gateway_authorize_response with async_request=None must not
    read request headers or count a leased authorize."""
    from trusted_router.catalog_data import Model, ModelEndpoint
    from trusted_router.types import UsageType

    store, _database, key = pilot._seed()
    authorized = _authorize(key)
    shape_counts.LEASED.clear()
    hold = store.get_gateway_authorization(authorized["authorization_id"])
    assert hold is not None and hold.fastpath_envelope is not None
    model = Model(id=pilot.MODEL, name="Test", provider="anthropic", context_length=4096)
    endpoint = ModelEndpoint(id=hold.endpoint_id, model_id=model.id, provider="anthropic", usage_type="Credits")
    response = gateway._gateway_authorize_response(
        authorization=hold,
        workspace_id=hold.workspace_id,
        key_hash=hold.key_hash,
        model=model,
        endpoint=endpoint,
        requested_model_id=model.id,
        model_usage_type=UsageType.CREDITS,
        limit_usage_type=UsageType.CREDITS,
        estimate=hold.estimated_microdollars,
        credit_reservation_id=hold.credit_reservation_id,
        byok_config=None,
        region="us-central1",
        settings=pilot._pilot(),
        broadcast_destinations=[],
        endpoint_candidates=[(model, endpoint)],
        idempotent_replay=False,
        custom_model=None,
        async_request=None,
    )
    assert response["data"]["authorization_id"] == hold.id
    assert shape_counts.LEASED.pending() == {}


def test_step_17_held_back_settle_logs_step_17_and_is_not_counted_as_step_8() -> None:
    """A settle of step 17's hundredth logs under step=17 admitted=... on
    HELD_BACK, never under step=8, and close_off reads it as step 17's alone."""
    from scripts.fastpath import close_off
    from trusted_router.stage_d import NOT_STREAMING_SNAPSHOT_REASON

    cfg = marks._not_streaming_settings()
    held17 = marks._first_of_share(zero=True, step=17)
    not_held17 = marks._first_of_share(zero=False, step=17)
    row = marks._authorization(
        held17,
        stage_d_reason=NOT_STREAMING_SNAPSHOT_REASON,
        fastpath_envelope="sealed",
        created_at=CREATED,
    )
    leased_wire.settled(row, wire=leased_wire.WIRE_ASYNC, settings=cfg, arrived_at=_after(1))
    expected_name = "step=17 admitted=2026-12-12T10"
    assert shape_counts.HELD_BACK.totals() == {expected_name: 1}
    name = close_off.HELD_BACK_NAME.fullmatch(expected_name)
    assert name and name[1] == close_off.HELD_BACK_NOT_STREAMING_STEP

    # Closed, marked, non-held-back, or step-17-off settles are not added.
    leased_wire.settled(row, wire=leased_wire.WIRE_ASYNC, settings=cfg, arrived_at=_after(1), closed=True)
    leased_wire.settled(
        marks._authorization(
            held17, stage_d_reason=NOT_STREAMING_SNAPSHOT_REASON, lease_mark="settle",
            fastpath_envelope="sealed", created_at=CREATED,
        ),
        wire=leased_wire.WIRE_ASYNC, settings=cfg, arrived_at=_after(1),
    )
    leased_wire.settled(
        marks._authorization(
            not_held17, stage_d_reason=NOT_STREAMING_SNAPSHOT_REASON,
            fastpath_envelope="sealed", created_at=CREATED,
        ),
        wire=leased_wire.WIRE_ASYNC, settings=cfg, arrived_at=_after(1),
    )
    leased_wire.settled(
        row, wire=leased_wire.WIRE_ASYNC, settings=marks._not_streaming_settings(fastpath_not_streaming_percent=0),
        arrived_at=_after(1),
    )
    assert shape_counts.HELD_BACK.totals() == {expected_name: 1}


def test_step_15_held_back_settle_logs_step_15_and_is_not_counted_as_step_8_or_17() -> None:
    """A settle of step 15's hundredth logs under step=15 admitted=... on
    HELD_BACK, never under step=8 or step=17, and close_off reads it as step 15's alone."""
    from scripts.fastpath import close_off
    from trusted_router.stage_d import MESSAGES_SNAPSHOT_REASON

    cfg = marks._messages_settings()
    held15 = marks._first_of_share(zero=True, step=15)
    not_held15 = marks._first_of_share(zero=False, step=15)
    row = marks._authorization(
        held15,
        stage_d_reason=MESSAGES_SNAPSHOT_REASON,
        fastpath_envelope="sealed",
        created_at=CREATED,
    )
    leased_wire.settled(row, wire=leased_wire.WIRE_ASYNC, settings=cfg, arrived_at=_after(1))
    expected_name = "step=15 admitted=2026-12-12T10"
    assert shape_counts.HELD_BACK.totals() == {expected_name: 1}
    name = close_off.HELD_BACK_NAME.fullmatch(expected_name)
    assert name and name[1] == close_off.HELD_BACK_MESSAGES_STEP

    # Closed, marked, non-held-back, or step-15-off settles are not added.
    leased_wire.settled(row, wire=leased_wire.WIRE_ASYNC, settings=cfg, arrived_at=_after(1), closed=True)
    leased_wire.settled(
        marks._authorization(
            held15, stage_d_reason=MESSAGES_SNAPSHOT_REASON, lease_mark="settle",
            fastpath_envelope="sealed", created_at=CREATED,
        ),
        wire=leased_wire.WIRE_ASYNC, settings=cfg, arrived_at=_after(1),
    )
    leased_wire.settled(
        marks._authorization(
            not_held15, stage_d_reason=MESSAGES_SNAPSHOT_REASON,
            fastpath_envelope="sealed", created_at=CREATED,
        ),
        wire=leased_wire.WIRE_ASYNC, settings=cfg, arrived_at=_after(1),
    )
    leased_wire.settled(
        row, wire=leased_wire.WIRE_ASYNC, settings=marks._messages_settings(fastpath_messages_percent=0),
        arrived_at=_after(1),
    )
    assert shape_counts.HELD_BACK.totals() == {expected_name: 1}
