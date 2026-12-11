"""An emulator store closes its gRPC channels when its test ends.

A SpannerStore watches its channel's connectivity, and gRPC closes a watched
channel only after the watch's current poll (up to 200 ms) returns. A store
left open is freed later by the cyclic garbage collector, inside whichever
test triggers the collection, and that test's thread waits for every watched
close: the native shadow observation tests lost their real-time deadlines to
such pauses. See close_store_channels in spanner_emulator.py.

The teardown always runs both cleanups, and what propagates follows
raise_teardown_errors: an abort first, then the test's own failure, then the
first cleanup failure. Skips, xfails and generator closes pass through a clean
teardown untouched and never hide a failing one.
"""
from __future__ import annotations

import traceback
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tests.conformance.spanner_emulator import emulator_store

ORIGINAL_NOTE = "emulator_store teardown began while this propagated: {!r}"
CLEANUP_NOTE = "emulator_store teardown also failed: {!r}"
UNFINISHED = "emulator_store teardown did not finish: a cleanup raised {!r}"
CLEANUPS = ("sessions", "channels")


def _install(monkeypatch, errors):
    """Fake the store; errors maps "reader", "sessions" or "channels" to what it raises."""
    calls: list[str] = []

    def step(name):
        calls.append(name)
        if errors.get(name) is not None:
            raise errors[name]

    class Transport:
        def close(self):
            step("channels")

    class Database:
        spanner_api = SimpleNamespace(transport=Transport())

        def close(self):
            step("sessions")

    class Store:
        def __init__(self, **kwargs):
            self._database = Database()

    def reader(**kwargs):
        if errors.get("reader") is not None:
            raise errors["reader"]
        return SimpleNamespace(**kwargs)

    monkeypatch.setattr("trusted_router.storage_gcp.SpannerStore", Store)
    monkeypatch.setattr("tests.fakes.analytics_pipeline.OutboxAnalyticsReader", reader)
    return calls


def _exit_of(run):
    """What run() raised, any BaseException included, or None."""
    try:
        run()
    except BaseException as exc:
        return exc
    return None


def _run_store(monkeypatch, errors):
    calls = _install(monkeypatch, errors)
    entered: list[bool] = []

    def use():
        with emulator_store("offline"):
            entered.append(True)
            if errors.get("body") is not None:
                raise errors["body"]

    return _exit_of(use), calls, bool(entered)


def _check(raised, errors, calls, entered, winner, noted):
    """winner: the step whose exception propagates; "unfinished:<step>" for the
    failure raised because that cleanup ended in a skip, an xfail or a
    GeneratorExit; or None. noted: the other steps whose exceptions ride on
    the winner as notes, in the order they happened."""
    # Both cleanups ran, sessions first, whatever happened; the body ran
    # only when the setup did not fail.
    assert calls == ["sessions", "channels"]
    assert entered is (errors.get("reader") is None)
    if winner is None:
        assert raised is None
        return
    original = errors.get("reader") or errors.get("body")
    if winner.startswith("unfinished:"):
        # A cleanup that stopped on an outcome is a failure, chained from it.
        outcome = errors[winner.removeprefix("unfinished:")]
        assert type(raised) is RuntimeError
        assert str(raised) == UNFINISHED.format(outcome)
        assert raised.__cause__ is outcome
        assert raised.__context__ is original
    else:
        # The very instance propagates, so its type, and with it pytest's
        # reported outcome, and its traceback are the original's.
        assert raised is errors[winner]
        if winner in CLEANUPS:
            # Raised while the test's exit propagated, and shown with it.
            assert raised.__context__ is original
            assert not raised.__suppress_context__
    assert getattr(raised, "__notes__", []) == [
        (CLEANUP_NOTE if step in CLEANUPS else ORIGINAL_NOTE).format(errors[step]) for step in noted
    ]
    names = [frame.name for frame in traceback.extract_tb(raised.__traceback__)]
    assert names[-1] == {"reader": "reader", "body": "use"}.get(winner, "step" if winner in CLEANUPS else
                                                                 "raise_teardown_errors")
    if winner in ("reader", "body"):
        # Propagated by the except clause's bare raise, never re-raised: a
        # setup failure keeps the one emulator_store frame it was raised in,
        # and contextlib restores a test failure's own traceback.
        assert "raise_teardown_errors" not in names
        assert names.count("emulator_store") == (1 if winner == "reader" else 0)


# Each case lists the failing steps in the order they happen: the reader is
# built before the body runs, the sessions close after it, the channels last.
@pytest.mark.parametrize("failing", [
    (),
    ("reader",),
    ("body",),
    ("sessions",),
    ("channels",),
    ("reader", "channels"),
    ("body", "sessions"),
    ("body", "channels"),
    ("sessions", "channels"),
    ("body", "sessions", "channels"),
], ids=lambda failing: "+".join(failing) or "clean")
def test_the_first_failure_propagates_with_later_ones_as_notes(monkeypatch, failing):
    errors = {step: RuntimeError(step) for step in failing}
    raised, calls, entered = _run_store(monkeypatch, errors)
    _check(raised, errors, calls, entered, failing[0] if failing else None, failing[1:])


def _skip():
    return pytest.skip.Exception("skipped")


def _xfail():
    return pytest.xfail.Exception("xfailed")


def _fail():
    return pytest.fail.Exception("failed")


def _error(name):
    return lambda: RuntimeError(name)


ABORTS = {
    "interrupt": KeyboardInterrupt,
    "system-exit": lambda: SystemExit(3),
    "pytest-exit": lambda: pytest.exit.Exception("exit"),
}


# (id, what each step raises, winner, noted)
CASES = [
    # pytest.fail is a real failure: it wins over the teardown's.
    ("fail+teardown", {"body": _fail, "sessions": _error("sessions"), "channels": _error("channels")},
     "body", ["sessions", "channels"]),
    ("fail", {"body": _fail}, "body", []),
    # Skips and xfails pass a clean teardown untouched, and lose to a
    # failing one: pytest would report them without the notes.
    ("skip", {"body": _skip}, "body", []),
    ("skip+teardown", {"body": _skip, "sessions": _error("sessions"), "channels": _error("channels")},
     "sessions", ["body", "channels"]),
    ("xfail", {"body": _xfail}, "body", []),
    ("xfail+teardown", {"body": _xfail, "channels": _error("channels")}, "channels", ["body"]),
]
for name, abort in ABORTS.items():
    CASES += [
        # An abort wins wherever it happens, and both cleanups still run.
        (f"{name}", {"body": abort}, "body", []),
        (f"{name}+teardown", {"body": abort, "sessions": _error("sessions")}, "body", ["sessions"]),
        (f"body+{name}-in-sessions", {"body": _error("body"), "sessions": abort}, "sessions", ["body"]),
        (f"body+{name}-in-channels", {"body": _error("body"), "channels": abort}, "channels", ["body"]),
        (f"sessions+{name}-in-channels", {"sessions": _error("sessions"), "channels": abort},
         "channels", ["sessions"]),
        (f"{name}-in-sessions", {"sessions": abort}, "sessions", []),
        (f"reader+{name}-in-channels", {"reader": _error("reader"), "channels": abort}, "channels", ["reader"]),
        (f"skip+{name}-in-channels", {"body": _skip, "channels": abort}, "channels", ["body"]),
        (f"xfail+{name}-in-sessions", {"body": _xfail, "sessions": abort}, "sessions", ["body"]),
    ]
# The first abort wins over a later one.
CASES.append(("interrupt+pytest-exit-in-channels",
              {"body": KeyboardInterrupt, "channels": ABORTS["pytest-exit"]}, "body", ["channels"]))

OUTCOMES = {"skip": _skip, "xfail": _xfail, "generator-exit": GeneratorExit}
FAILURES = {"error": _error("failure"), "fail": _fail}
for name, outcome in OUTCOMES.items():
    for failure_name, failure in FAILURES.items():
        CASES += [
            # A cleanup's outcome never hides the other cleanup's failure,
            # in either order.
            (f"{name}-in-sessions+{failure_name}-in-channels", {"sessions": outcome, "channels": failure},
             "channels", ["sessions"]),
            (f"{failure_name}-in-sessions+{name}-in-channels", {"sessions": failure, "channels": outcome},
             "sessions", ["channels"]),
        ]
    CASES += [
        # Nor the test's own failure.
        (f"body+{name}-in-sessions", {"body": _error("body"), "sessions": outcome}, "body", ["sessions"]),
        # Alone, or behind the test's own skip, it is a failure of its own.
        (f"{name}-in-sessions", {"sessions": outcome}, "unfinished:sessions", []),
        (f"{name}-in-channels", {"channels": outcome}, "unfinished:channels", []),
        (f"skip+{name}-in-channels", {"body": _skip, "channels": outcome}, "unfinished:channels", ["body"]),
        # And an abort still wins over it.
        (f"{name}-in-sessions+interrupt-in-channels", {"sessions": outcome, "channels": KeyboardInterrupt},
         "channels", ["sessions"]),
    ]
# With an outcome in each cleanup, the first one is the cause.
CASES.append(("skip-in-sessions+xfail-in-channels", {"sessions": _skip, "channels": _xfail},
              "unfinished:sessions", ["channels"]))


@pytest.mark.parametrize(("raises", "winner", "noted"), [case[1:] for case in CASES], ids=[case[0] for case in CASES])
def test_aborts_win_and_outcomes_never_hide_a_failing_teardown(monkeypatch, raises, winner, noted):
    errors = {step: make() for step, make in raises.items()}
    raised, calls, entered = _run_store(monkeypatch, errors)
    _check(raised, errors, calls, entered, winner, noted)


@pytest.mark.parametrize("teardown_fails", [False, True], ids=["clean", "failing"])
def test_a_closed_generator_never_swallows_a_failing_teardown(monkeypatch, teardown_fails):
    # generator.close() throws GeneratorExit at the yield and discards it, so
    # a teardown failure recorded only as its note would vanish.
    failure = RuntimeError("channels")
    calls = _install(monkeypatch, {"channels": failure if teardown_fails else None})

    def holder():
        with emulator_store("offline"):
            yield

    generator = holder()
    next(generator)
    raised = _exit_of(generator.close)
    assert calls == ["sessions", "channels"]
    if teardown_fails:
        assert raised is failure
        assert raised.__notes__ == [ORIGINAL_NOTE.format(raised.__context__)]
        assert isinstance(raised.__context__, GeneratorExit)
        assert not raised.__suppress_context__
        assert traceback.extract_tb(raised.__traceback__)[-1].name == "step"
    else:
        assert raised is None


@pytest.mark.xdist_group("conformance-spanner-emulator")
@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_exited_store_refuses_calls_on_its_watched_channel(native_emulator_resources, backend):
    _, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        assert store.get_user("absent-" + uuid4().hex) is None
        api = store._database.spanner_api
        session = store._database.name + "/sessions/absent"
    # The real SDK transport reaches the store's channels: nothing is left
    # open for the garbage collector to close in a later test.
    with pytest.raises(ValueError, match="[Cc]losed"):
        api.get_session(name=session, timeout=1)
