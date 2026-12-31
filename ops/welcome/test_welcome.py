import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import boto3
import pytest
from botocore.awsrequest import AWSResponse

import mailing
import reporting
import worker
from source import Account, Reader, valid
from worker import DAY, HOUR, due, enroll, fingerprint, ledger, tick

T = 1_800_000_000
A = Account("test-user", "ws-test", "person@sample.invalidmail", T, None, None, None)
RUN = {"cursor": T + 40 * DAY, "start": T, "allow_new": False}


@pytest.fixture(autouse=True)
def preview_address(monkeypatch):
    for module in (worker, mailing, reporting):
        monkeypatch.setattr(module, "TEST_TO", "preview@nytex.com")


class Clock:
    def __init__(self):
        self.now, self.events = 0, []

    def sleep(self, seconds):
        self.events.append(seconds)
        self.now += seconds


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(mailing, "time", SimpleNamespace(sleep=clock.sleep))
    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: clock.now, time=lambda: T))
    return clock


class Missing(Exception):
    pass


class Throttled(Exception):
    pass


class FakeSES:
    exceptions = SimpleNamespace(
        NotFoundException=Missing, TooManyRequestsException=Throttled
    )
    blocked = False
    events = ()
    enabled = False

    def __init__(self):
        self.contact = {}
        self.sent = []

    def get_suppressed_destination(self, **kw):
        if self.blocked:
            return {}
        raise Missing

    def get_contact(self, **kw):
        assert kw["ContactListName"] == mailing.LIST
        if self.contact is None:
            raise Missing
        return self.contact

    def put_configuration_set_sending_options(self, ConfigurationSetName, SendingEnabled):
        assert ConfigurationSetName == mailing.CONFIG
        self.enabled = SendingEnabled

    def get_configuration_set(self, **kw):
        return {"SendingOptions": {"SendingEnabled": self.enabled}}

    def send_email(self, Destination, **message):
        assert self.enabled
        assert len(Destination["ToAddresses"]) == 1
        self.sent.append((Destination["ToAddresses"][0], message))
        return {"MessageId": "mid-" + str(len(self.sent))}

    def get_message_insights(self, **kw):
        return {
            "Insights": [
                {"Destination": mailing.TEST_TO, "Events": [{"Type": e} for e in self.events]}
            ]
        }


def sample(step, test=False):
    title, n = mailing.FILES[step][1:]
    links = '<a href="https://trustedrouter.com/docs">Read</a>' * n
    return mailing.render(
        f"<title>{title}</title><body><p>{links}Test fixture</p>"
        '<p><a href="{unsubscribe_url}">Unsubscribe</a> {postal_address}</p></body>',
        step,
        test=test,
    )


@pytest.fixture
def ctx(monkeypatch):
    db = ledger(":memory:")
    monkeypatch.setattr(worker.secrets, "randbits", lambda n: 1)
    enroll(db, A, T)
    reader = SimpleNamespace(accounts=lambda ws: [A] if A.workspace in ws else [])
    return db, reader, FakeSES(), {n: sample(n) for n in mailing.FILES}


@pytest.mark.parametrize("step", [1, 2, 3, 4])
def test_multipart_tracking(step):
    msg = sample(step, True)
    assert msg["ReplyToAddresses"] == ["replies@trustedrouter.com"]
    assert msg["FromEmailAddress"].endswith("<joseph@welcome.trustedrouter.com>")
    assert msg["ListManagementOptions"] == {"ContactListName": "trustedrouter-marketing"}
    for block in msg["Content"]["Simple"]["Body"].values():
        text = block["Data"]
        assert text.count(mailing.UNSUB) == 1 and mailing.POSTAL in text
        assert text.count(f"utm_campaign=welcome-v1-test-{step}") == mailing.FILES[step][2]
        assert "Unsubscribe from all" in text
    assert "ses:no-track" in msg["Content"]["Simple"]["Body"]["Html"]["Data"]


def test_all_production_templates_include_postal_address_and_unsubscribe_once():
    messages = mailing.messages(False)
    assert set(messages) == {1, 2, 3, 4}
    for message in messages.values():
        body = message["Content"]["Simple"]["Body"]
        assert set(body) == {"Html", "Text"}
        for part in body.values():
            assert part["Data"].count("Lore Hex Corp, 1111 Brickell Ave, FL 10, Miami, FL 33131") == 1
            assert part["Data"].count(mailing.UNSUB) == 1


def test_pinned_welcome_and_reject_unreviewed_links():
    src = (mailing.BASE / "templates" / mailing.FILES[1][0]).read_text()
    assert "utm_campaign=welcome-v1-treatment-1" in str(mailing.render(src, 1, test=False))
    for changed in [
        src.replace("youtu.be", "trustedrouter.com.other.org"),
        src.replace("{postal_address}", ""),
        src + '<img src="external">',
    ]:
        with pytest.raises(RuntimeError):
            mailing.render(changed, 1, test=True)


def test_preview_idempotence_and_test_recipient(ctx, monkeypatch):
    db, reader, ses, _batch = ctx
    reader.blocked = lambda email: False
    monkeypatch.setattr(worker, "preflight", lambda client: None)
    for _ in range(2):
        worker.preview(db, ses, reader, [1])
    assert [e for e, _ in ses.sent] == ["preview@nytex.com"] and not ses.enabled
    with pytest.raises(RuntimeError):
        worker.send_once(db, ses, "preview", 2, A.address, sample(2, True), T)
    with pytest.raises(RuntimeError):
        worker.send_once(db, ses, fingerprint(A.uid), 2, A.address, sample(2, True), T)


def test_no_staff_address_no_preview_but_customer_metrics_continue(ctx, monkeypatch):
    db, reader, ses, batch = ctx
    monkeypatch.setattr(worker, "TEST_TO", "")
    monkeypatch.setattr(reporting, "TEST_TO", "")
    with pytest.raises(RuntimeError, match="no internal preview"):
        worker.preview(db, ses, reader, [1])
    db.execute("INSERT INTO delivery VALUES('preview',1,?,'accepted','staff','digest')", (T,))
    assert tick(db, reader, ses, RUN, batch, T + 900) == 1
    ses.events = ["DELIVERY"]
    reporting.refresh(db, ses, T + 1000)
    assert [tuple(r) for r in db.execute("SELECT * FROM events")] == [("mid-1", "DELIVERY")]


def test_fresh_checkout_cannot_start_local_customer_sender(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(worker, "STATE", tmp_path)
    monkeypatch.setenv("WELCOME_LIVE", mailing.EXPERIMENT)
    monkeypatch.setattr(worker, "connect", Mock(side_effect=AssertionError))
    monkeypatch.setattr("sys.argv", ["worker.py", "run"])
    worker.main()
    assert "disabled" in capsys.readouterr().out
    assert not (tmp_path / "welcome.sqlite").exists()


def test_signup_cutoff_replay_and_distribution(ctx):
    db, reader, ses, _batch = ctx
    db.execute("DELETE FROM members")
    db.execute("INSERT INTO run VALUES(1,?,?,?,0)", (T, T, "x"))
    accounts = [
        replace(A, uid=str(i), workspace=str(i), address=f"p{i}@sample.invalidmail", signup=T + i)
        for i in range(-1, 101)
    ]
    reader.recent = lambda lo, hi: [a.workspace for a in accounts]
    reader.accounts = lambda ws: accounts
    for i in range(2):
        worker.discover(db, reader, ses, {"start": T, "cursor": T, "allow_new": False}, T + 700)
    assert db.execute("SELECT cursor FROM run").fetchone()[0] == T + 100
    assert dict(db.execute("SELECT arm,count(*) FROM members GROUP BY arm")) == {
        "control": 50,
        "treatment": 50,
    }
    assert db.execute("SELECT min(signup) FROM members").fetchone()[0] == T
    enroll(db, replace(accounts[1], uid="duplicate", workspace="copy"), T)
    assert db.execute("SELECT count(*) FROM members").fetchone()[0] == 100


@pytest.mark.parametrize(
    "age,changes,history,reply,expected",
    [
        (15 * 60 - 1, {}, {}, False, None),
        (15 * 60, {}, {}, False, 1),
        (15 * 60, {"activated": T + 14 * 60}, {}, False, None),
        (15 * 60, {"paid": T + 14 * 60}, {}, False, 4),
        (2 * HOUR - 1, {}, {}, False, 1),
        (2 * HOUR, {}, {}, False, 1),
        (6 * HOUR, {}, {}, False, None),
        (2 * HOUR, {"activated": T + 10}, {}, False, None),
        (2 * HOUR, {"paid": T + 10}, {}, False, 4),
        (2 * DAY, {}, {1: T + 2 * HOUR}, False, 2),
        (2 * DAY, {}, {}, True, None),
        (6 * DAY, {}, {2: T + 2 * DAY}, True, 3),
        (7 * DAY, {}, {}, False, None),
        (6 * DAY, {"paid": T + 6 * DAY}, {}, False, 4),
        (6 * DAY, {"paid": T + 6 * DAY}, {4: T + 6 * DAY}, False, None),
        (9 * DAY, {"paid": T + 7 * DAY}, {}, False, None),
        (31 * DAY, {"paid": T + 31 * DAY}, {}, False, None),
    ],
)
def test_schedule(age, changes, history, reply, expected):
    assert due(replace(A, **changes), T + age, history, reply) == expected


def test_first_due_priority_and_unsubscribe(ctx):
    db, reader, ses, batch = ctx
    assert tick(db, reader, ses, RUN, batch, T + 10 * 60) == 0
    assert tick(db, reader, ses, RUN, batch, T + 15 * 60 - 1) == 0
    assert tick(db, reader, ses, RUN, batch, T + 15 * 60) == 1
    assert ses.sent == [(A.address, batch[1])]
    assert tick(db, reader, ses, RUN, batch, T + 15 * 60) == 0
    for hours in [1.9, 2, 2.1, 4]:
        assert tick(db, reader, ses, RUN, batch, T + int(hours * HOUR)) == 0
    assert len(ses.sent) == 1 and not ses.enabled
    ses.contact = {"UnsubscribeAll": True}
    for days in (2, 6):
        assert tick(db, reader, ses, RUN, batch, T + days * DAY, lambda *args: False) == 0
    reader.accounts = lambda ws: [replace(A, paid=T + 7 * DAY)]
    assert tick(db, reader, ses, RUN, batch, T + 7 * DAY) == 0
    assert len(ses.sent) == 1


def test_control_never_sent_but_counted(ctx):
    db, reader, ses, batch = ctx
    db.execute("UPDATE members SET arm='control'")
    reader.accounts = lambda ws: [replace(A, activated=T + HOUR, paid=T + 2 * HOUR)]
    assert tick(db, reader, ses, RUN, batch, T + 2 * HOUR) == 0
    with pytest.raises(RuntimeError):
        worker.send_once(db, ses, fingerprint(A.uid), 4, A.address, batch[4], T)
    metrics = reporting.summary(db, T + 8 * DAY)["outcomes"]["control"]
    assert metrics["activated_24h"]["pct"] == metrics["purchased_7d"]["pct"] == 100
    assert metrics["retained_days_7_14"]["pct"] is None


def test_day_two_fails_closed_on_outage_or_reply(ctx):
    db, reader, ses, batch = ctx
    assert not tick(db, reader, ses, RUN, batch, T + 2 * DAY, Mock(side_effect=TimeoutError))
    assert not tick(db, reader, ses, RUN, batch, T + 2 * DAY + HOUR, lambda *args: True)
    assert not tick(db, reader, ses, RUN, batch, T + 2 * DAY + 2 * HOUR, lambda *args: False)
    assert db.execute("SELECT replied FROM members").fetchone()[0] == 1
    assert tick(db, reader, ses, RUN, batch, T + 6 * DAY) == 1


@pytest.mark.parametrize(
    "case", ["normal", "control", "unsubscribe", "suppressed", "hold", "expired"]
)
def test_day_two_without_reader_still_protects_audience(ctx, case):
    db, reader, ses, batch = ctx
    run = {**RUN, "digest": worker.digest(batch), "allow_new": 1}
    db.execute("INSERT INTO run VALUES(1,?,?,?,1)", (T, run["cursor"], run["digest"]))
    db.execute("INSERT INTO day_two_without_reader VALUES(1,?,?,?)", (T, run["digest"], T))
    if case == "control":
        db.execute("UPDATE members SET arm='control'")
    if case == "unsubscribe":
        ses.contact = {"UnsubscribeAll": True}
    if case == "suppressed":
        ses.blocked = True
    if case == "hold":
        db.execute("INSERT INTO holds VALUES(2)")
    reply = Mock(side_effect=AssertionError("no inbox lookup expected"))
    when = T + (3 if case == "expired" else 2) * DAY
    assert not tick(db, reader, ses, run, batch, T + 2 * DAY - 60, reply)
    assert tick(db, reader, ses, run, batch, when, reply) == int(case == "normal")
    assert not tick(db, reader, ses, run, batch, when + HOUR, reply)
    assert ses.sent == ([(A.address, batch[2])] if case == "normal" else [])
    reply.assert_not_called()
    assert not ses.enabled


def test_late_activation_and_closed_account(ctx):
    db, reader, ses, batch = ctx
    reader.accounts = Mock(side_effect=[[A], [replace(A, activated=T + 2 * HOUR)], []])
    assert not tick(db, reader, ses, RUN, batch, T + 2 * HOUR)
    assert not tick(db, reader, ses, RUN, batch, T + 3 * HOUR)
    assert db.execute("SELECT ws FROM members").fetchone()[0] is None


def test_unknown_send_result_holds_instead_of_resending(ctx):
    db, reader, ses, batch = ctx
    ses.send_email = Mock(side_effect=TimeoutError)
    with pytest.raises(TimeoutError):
        tick(db, reader, ses, RUN, batch, T + 2 * HOUR)
    assert not ses.enabled
    assert db.execute("SELECT status FROM delivery").fetchone()[0] == "pending"
    assert not tick(db, reader, ses, RUN, batch, T + 3 * HOUR)
    assert ses.send_email.call_count == 1


def test_suppression_and_absent_optin():
    s = FakeSES()
    s.contact = None
    assert not mailing.eligible(s, A.address)
    assert mailing.eligible(s, A.address, allow_new=True)
    s.contact = {"TopicPreferences": [{"SubscriptionStatus": "OPT_OUT"}]}
    assert not mailing.eligible(s, A.address, allow_new=True)
    s.contact = {}
    s.blocked = True
    assert not mailing.eligible(s, A.address, allow_new=True)


def follow(ses, clock, throttled=(), seconds=0):
    """Each lookup is noted beside the clock's waits, takes time, and is throttled as often as said."""
    left = dict(throttled)

    def followed(name, ask):
        def call(EmailAddress, **kw):
            assert kw == ({"ContactListName": mailing.LIST} if name == "get_contact" else {})
            clock.events.append((name, EmailAddress))
            clock.now += seconds
            if left.get(name):
                left[name] -= 1
                raise Throttled
            return ask(EmailAddress=EmailAddress, **kw)

        return call

    for name in ("get_suppressed_destination", "get_contact"):
        setattr(ses, name, followed(name, getattr(ses, name)))


def asked(name, times=0, address=A.address):
    """The lookup, throttled so often: each wait comes before the next question."""
    return [(name, address), *(e for wait in [1, 2, 4][:times] for e in (wait, (name, address)))]


@pytest.mark.parametrize("allow_new", [False, True])
@pytest.mark.parametrize("contact", [{}, {"UnsubscribeAll": True}, None])
@pytest.mark.parametrize("suppressed", [False, True])
@pytest.mark.parametrize("first", range(4))
@pytest.mark.parametrize("second", range(4))
def test_a_throttled_lookup_is_asked_again(clock, first, second, suppressed, contact, allow_new):
    s = FakeSES()
    s.blocked, s.contact = suppressed, contact
    follow(s, clock, {"get_suppressed_destination": first, "get_contact": second})
    may = not suppressed and (contact == {} or contact is None and allow_new)
    assert mailing.eligible(s, A.address, allow_new=allow_new) is may
    then = [] if suppressed else asked("get_contact", second)
    assert clock.events == asked("get_suppressed_destination", first) + then


@pytest.mark.parametrize("allow_new", [False, True])
@pytest.mark.parametrize("name", ["get_suppressed_destination", "get_contact"])
def test_a_lookup_that_stays_throttled_stops_the_run_before_a_send(ctx, clock, name, allow_new):
    db, reader, ses, batch = ctx
    follow(ses, clock, {name: 4})
    with pytest.raises(Throttled):
        tick(db, reader, ses, {**RUN, "allow_new": allow_new}, batch, T + 2 * HOUR)
    before = [] if name == "get_suppressed_destination" else asked("get_suppressed_destination")
    assert clock.events == before + asked(name, 3)
    assert not ses.sent and not db.execute("SELECT 1 FROM delivery").fetchone()


@pytest.mark.parametrize("name", ["get_suppressed_destination", "get_contact"])
def test_another_lookup_failure_is_not_asked_again(clock, name):
    s = FakeSES()
    setattr(s, name, Mock(side_effect=TimeoutError))
    with pytest.raises(TimeoutError):
        mailing.eligible(s, A.address, allow_new=True)
    assert getattr(s, name).call_count == 1 and not clock.events


class Wire:
    """Amazon's own client, as mailing.connect sets it up, with answers instead of a network.
    The calls with these numbers are throttled, or fail, counted from 1. The sender is seen
    as open, or closed, whatever it was told."""

    def __init__(self, throttled, failing=(), seen_open=False):
        self.throttled, self.failing, self.seen_open, self.asked = throttled, failing, seen_open, []

    def client(self, service, config=None):
        if service == "sts":
            return SimpleNamespace(get_caller_identity=lambda: {"Account": "330422590279"})
        client = boto3.client(
            service,
            region_name="us-east-1",
            aws_access_key_id="x",
            aws_secret_access_key="x",
            config=config,
        )
        client.meta.events.register("before-send." + service, self.answer)
        client.meta.events.register("before-call." + service, self.note)
        return client

    def note(self, model, **_kw):
        self.name = model.name

    def answer(self, request, **_kw):
        name = self.name
        if name == "PutConfigurationSetSendingOptions":
            name = {True: "open", False: "close"}[json.loads(request.body)["SendingEnabled"]]
        self.asked.append(name)
        seen = {"SendingEnabled": self.seen_open}
        status, body = 200, {"SendingOptions": seen, "MessageId": "mid"}
        if len(self.asked) in self.throttled:
            status, body = 429, {"__type": "TooManyRequestsException"}
        elif len(self.asked) in self.failing:
            status, body = 500, {"__type": "InternalServiceErrorException"}
        elif self.name == "GetSuppressedDestination":
            status, body = 404, {"__type": "NotFoundException"}
        raw = SimpleNamespace(stream=lambda *_args, **_kwargs: iter([json.dumps(body).encode()]))
        headers = {"x-amzn-ErrorType": body.get("__type", "")}
        return AWSResponse(request.url, status, headers, raw)


SEND, LOOK = "SendEmail", "GetConfigurationSet"


def sending(*args, **kw):
    """Amazon's own client for all that a send asks, with the lookups before it answered."""
    wire = Wire(*args, **kw)
    ses = mailing.connect(wire)
    return wire, SimpleNamespace(
        exceptions=ses.exceptions,
        get_suppressed_destination=Mock(side_effect=ses.exceptions.NotFoundException({}, "x")),
        get_contact=lambda **_kw: {},
        put_configuration_set_sending_options=ses.put_configuration_set_sending_options,
        get_configuration_set=ses.get_configuration_set,
        send_email=ses.send_email,
    )


def statuses(db):
    assert not db.in_transaction  # no ledger is stored in the middle of a change (cloud.py)
    return [row[0] for row in db.execute("SELECT status FROM delivery")]


@pytest.mark.parametrize("times", [1, 2, 3])
@pytest.mark.parametrize("which", range(4))
def test_a_refused_call_of_a_send_is_asked_again(ctx, clock, which, times):
    db, reader, _ses, batch = ctx
    wire, ses = sending(range(which + 1, which + 1 + times))
    assert tick(db, reader, ses, RUN, batch, T + 2 * HOUR) == 1
    calls = ["open", SEND, "close", LOOK]
    assert wire.asked == calls[:which] + [calls[which]] * times + calls[which:]
    assert clock.events == [1, 2, 4][:times]
    assert statuses(db) == ["accepted"]


@pytest.mark.parametrize(
    ("throttled", "asked_for", "sent"),
    [
        # Nothing is out, and the sender is closed again: the intent is taken back.
        (range(1, 5), ["open"] * 4 + ["close", LOOK], False),
        (range(2, 6), ["open"] + [SEND] * 4 + ["close", LOOK], False),
        # The email is out, whatever was refused after it: that is for a person.
        (range(3, 7), ["open", SEND] + ["close"] * 4, True),
        (range(4, 8), ["open", SEND, "close"] + [LOOK] * 4, True),
    ],
)
def test_only_an_email_that_is_not_out_is_taken_back(ctx, clock, throttled, asked_for, sent):
    db, reader, _ses, batch = ctx
    wire, ses = sending(throttled)
    stored = []
    refused = ses.exceptions.TooManyRequestsException if sent else mailing.NotSent
    with pytest.raises(refused):
        tick(
            db, reader, ses, RUN, batch, T + 2 * HOUR, checkpoint=lambda d: stored.append(statuses(d))
        )
    assert wire.asked == asked_for and clock.events == [1, 2, 4]
    assert stored == [["pending"]] + [[]] * (not sent)
    assert statuses(db) == ["pending"] * sent
    # A later run sends what was taken back, once, and never what may be out.
    before = wire.asked.count(SEND)
    assert tick(db, reader, ses, RUN, batch, T + 3 * HOUR) == int(not sent)
    assert tick(db, reader, ses, RUN, batch, T + 4 * HOUR) == 0
    assert wire.asked.count(SEND) == before + (not sent)


@pytest.mark.parametrize("times", range(4))
def test_a_send_that_fails_otherwise_is_neither_repeated_nor_taken_back(ctx, clock, times):
    """Refused so often, and then a 500: SES may have accepted it."""
    db, reader, _ses, batch = ctx
    wire, ses = sending(range(2, 2 + times), failing=[2 + times])
    with pytest.raises(ses.exceptions.ClientError, match="InternalServiceError"):
        tick(db, reader, ses, RUN, batch, T + 2 * HOUR)
    assert wire.asked == ["open"] + [SEND] * (times + 1) + ["close", LOOK]
    assert clock.events == [1, 2, 4][:times]
    assert statuses(db) == ["pending"]


@pytest.mark.parametrize("throttled", [(), range(2, 6)])
def test_a_sender_that_is_seen_open_leaves_the_email_to_a_person(ctx, throttled):
    db, reader, _ses, batch = ctx
    wire, ses = sending(throttled, seen_open=True)
    with pytest.raises(RuntimeError, match="CRITICAL: check welcome sender pause"):
        tick(db, reader, ses, RUN, batch, T + 2 * HOUR)
    assert wire.asked[-2:] == ["close", LOOK]
    assert statuses(db) == ["pending"]


def test_a_sender_that_does_not_close_leaves_the_refused_email_to_a_person(ctx):
    db, reader, _ses, batch = ctx
    _wire, ses = sending(range(2, 10))
    with pytest.raises(ses.exceptions.TooManyRequestsException):
        tick(db, reader, ses, RUN, batch, T + 2 * HOUR)
    assert statuses(db) == ["pending"]


def test_only_the_refused_email_is_taken_back(ctx):
    db, reader, _ses, batch = ctx
    aid = db.execute("SELECT aid FROM members").fetchone()[0]
    others = [(aid, 1, T, "accepted", "mid-1", "x"), ("another", 3, T, "accepted", "mid-2", "x")]
    db.executemany("INSERT INTO delivery VALUES (?,?,?,?,?,?)", others)
    _wire, ses = sending(range(2, 6))
    with pytest.raises(mailing.NotSent):
        tick(db, reader, ses, RUN, batch, T + 6 * DAY)
    assert [tuple(row) for row in db.execute("SELECT * FROM delivery ORDER BY step")] == others


@pytest.mark.parametrize("name", ["GetSuppressedDestination", "GetContact"])
def test_the_real_client_asks_a_throttled_lookup_four_times(clock, name):
    first = 1 if name == "GetSuppressedDestination" else 2
    wire = Wire(range(first, 9))
    ses = mailing.connect(wire)
    with pytest.raises(ses.exceptions.TooManyRequestsException):
        mailing.eligible(ses, A.address)
    assert wire.asked == ["GetSuppressedDestination"][: first - 1] + [name] * 4
    assert clock.events == [1, 2, 4]


def person(name, signup=T):
    return replace(A, uid=name, workspace=name, address=f"{name}@sample.invalidmail", signup=signup)


def slow_reader(reader, clock, people, seconds):
    def accounts(keys):
        clock.now += seconds
        return [a for a in people if a.workspace in keys]

    reader.accounts = accounts
    reader.recent = lambda lo, hi: [a.workspace for a in people if lo <= a.signup < hi]


@pytest.mark.parametrize(
    ("start", "seconds", "sent"),
    [
        (0, 0, 2),
        (119, 0, 2),
        (120, 0, 0),
        (121, 0, 0),
        # One read of all accounts, then a read and two lookups a turn: the second turn
        # begins at 119, 120 and 121.
        (79, 10, 2),
        (80, 10, 1),
        (81, 10, 1),
        # A turn that has begun is carried through, wherever the time runs out in it.
        (119, 1, 0),
        (118, 1, 1),
        (117, 1, 1),
        (116, 1, 1),
    ],
)
def test_no_turn_begins_after_the_deadline(ctx, clock, start, seconds, sent):
    db, reader, ses, batch = ctx
    second = person("second", T + 1)
    enroll(db, second, T)
    db.execute("UPDATE members SET arm='treatment'")
    slow_reader(reader, clock, [A, second], seconds)
    follow(ses, clock, seconds=seconds)
    clock.now = start
    assert tick(db, reader, ses, RUN, batch, T + 2 * HOUR, until=120) == sent == len(ses.sent)
    looked_up = [event[1] for event in clock.events if event[0] == "get_contact"]
    assert looked_up == [A.address, second.address][:sent]
    # Who had no turn has it in the next run, five minutes later.
    assert tick(db, reader, ses, RUN, batch, T + 2 * HOUR + 300) == 2 - sent


@pytest.mark.parametrize(
    ("due", "until", "sent"),
    [
        (2, 1000, 2),
        (9, 10_000, 8),  # a run is full with eight
        (2, 100, 1),  # the second turn has no time left
        (2, 0, 0),
    ],
)
def test_all_emails_of_a_run_are_stored_before_it_enrolls(ctx, clock, due, until, sent):
    db, reader, ses, batch = ctx
    db.execute("DELETE FROM members")
    db.execute("INSERT INTO run VALUES(1,?,?,'',1)", (T, T + 20))
    db.execute("INSERT INTO rollout VALUES(1,?)", (T,))
    old = [person(f"old{i}", T + i) for i in range(due)]
    for one in old:
        enroll(db, one, T)
    new = [person(f"new{i}", T + 20 + i) for i in range(5)]
    slow_reader(reader, clock, [*old, *new], 0)
    follow(ses, clock, seconds=100)
    send = ses.send_email

    def noted(**kw):
        clock.events.append(("send", kw["Destination"]["ToAddresses"][0]))
        return send(**kw)

    def stored(ledger):
        clock.events.append(
            ("stored", *[r[0] for r in ledger.execute("SELECT status FROM delivery ORDER BY rowid")])
        )

    ses.send_email = noted
    run = db.execute("SELECT * FROM run").fetchone()
    assert tick(db, reader, ses, run, batch, T + 1200, checkpoint=stored, until=until) == sent
    want = []
    for number, one in enumerate(old[:sent]):
        before = ["accepted"] * number
        want += [
            *asked("get_suppressed_destination", 0, one.address),
            *asked("get_contact", 0, one.address),
            ("stored", *before, "pending"),
            ("send", one.address),
            ("stored", *before, "accepted"),
        ]
    # Then every new account, however long that takes.
    for one in new:
        want += asked("get_suppressed_destination", 0, one.address)
        want += asked("get_contact", 0, one.address)
    assert clock.events == want
    assert db.execute("SELECT cursor FROM run").fetchone()[0] == T + 600
    assert db.execute("SELECT count(*) FROM members").fetchone()[0] == due + 5
    # Who is still due has a turn in the next run, and the new ones after them.
    run = db.execute("SELECT * FROM run").fetchone()
    assert tick(db, reader, ses, run, batch, T + 1500) == min(due - sent + 5, 8)


def test_metrics_dedup_and_preview_separation(ctx):
    db, _reader, ses, _batch = ctx
    worker.send_once(db, ses, "preview", 1, mailing.TEST_TO, sample(1, True), T)
    ses.events = ["DELIVERY", "CLICK", "CLICK", "OPEN", "SUBSCRIPTION"]
    ses.contact = {"UnsubscribeAll": True}
    for ts in [T, T + DAY]:
        reporting.refresh(db, ses, ts)
    results = reporting.summary(db, T + DAY)
    assert not results["treatment"]
    assert results["preview"][1]["click_pct"] == 100
    assert results["preview"][1]["unsubscribed"] == 1


def test_safe_defaults_and_window_limit(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(worker, "STATE", tmp_path / "state")
    monkeypatch.delenv("WELCOME_LIVE", raising=False)
    monkeypatch.setattr(worker, "connect", Mock(side_effect=AssertionError))
    monkeypatch.setattr("sys.argv", ["worker.py", "run"])
    worker.main()
    assert "disabled" in capsys.readouterr().out
    reader = Reader()
    reader.read = Mock(return_value=[()] * 257)
    with pytest.raises(RuntimeError):
        reader.recent(T, T + 100)
    assert not valid("preview@nytex.com")
    assert not valid("admin@example.com")
    assert not valid("a@b.c.")


def test_held_step_never_sent_even_after_restart(ctx):
    db, reader, ses, batch = ctx
    db.execute("INSERT INTO holds VALUES (2)")
    reply = Mock(return_value=False)
    assert tick(db, reader, ses, RUN, batch, T + 2 * HOUR, reply) == 1
    assert not tick(db, reader, ses, RUN, batch, T + 2 * DAY, reply)
    reply.assert_not_called()
    with pytest.raises(RuntimeError, match="on hold"):
        worker.send_once(db, ses, fingerprint(A.uid), 2, A.address, batch[2], T + 2 * DAY)
    assert tick(db, reader, ses, RUN, batch, T + 6 * DAY, reply) == 1
    assert len(ses.sent) == 2


@pytest.mark.parametrize("case", ["missing", "changed", "bounce", "no_approval", "ready", "hold"])
def test_activation_gate_requires_exact_successful_tests(case, monkeypatch, tmp_path):
    monkeypatch.setattr(worker, "STATE", tmp_path / "state")
    monkeypatch.setenv("WELCOME_LIVE", mailing.EXPERIMENT)
    monkeypatch.delenv("WELCOME_SIGNUP_CONSENT", raising=False)
    monkeypatch.setattr("sys.argv", ["worker.py", "start"])
    if case == "hold":
        monkeypatch.setattr("sys.argv", ["worker.py", "start", "--hold-day-two"])
    ses = FakeSES()
    monkeypatch.setattr(worker, "connect", lambda: ses)
    monkeypatch.setattr(
        worker, "messages", lambda test: {n: sample(n, test) for n in mailing.FILES}
    )
    monkeypatch.setattr(worker, "preflight", lambda s: None)
    monkeypatch.setattr(worker, "reputation_gate", lambda: None)
    reply = Mock(return_value=False)
    monkeypatch.setattr(worker, "has_reply", reply)
    monkeypatch.setenv(
        "WELCOME_APPROVED", "" if case == "no_approval" else worker.digest(worker.messages(False))
    )
    worker.STATE.mkdir(mode=0o700)
    db = ledger(worker.STATE / "welcome.sqlite")
    for n, msg in worker.messages(True).items():
        worker.send_once(db, ses, "preview", n, mailing.TEST_TO, msg, T)
        if n == 4 and case == "missing":
            continue
        db.execute("INSERT INTO events VALUES(?, 'DELIVERY')", (f"mid-{n}",))
    if case == "changed":
        db.execute("UPDATE delivery SET digest='old' WHERE step=3")
    if case == "bounce":
        db.execute("INSERT INTO events VALUES('mid-3','BOUNCE')")
    db.commit()
    if case == "ready":
        worker.main()
        assert db.execute("SELECT allow_new FROM run").fetchone()[0] == 0
        reply.assert_called_once()
    elif case == "hold":
        worker.main()
        reply.assert_not_called()
        assert db.execute("SELECT step FROM holds").fetchone()[0] == 2
        monkeypatch.setattr("sys.argv", ["worker.py", "enable-reply-step"])
        with pytest.raises(RuntimeError, match="stays on hold"):
            worker.main()
        assert db.execute("SELECT step FROM holds").fetchone()[0] == 2
        reply.return_value = True
        worker.main()
        assert not db.execute("SELECT step FROM holds").fetchone()
    else:
        with pytest.raises(RuntimeError):
            worker.main()
        assert not db.execute("SELECT 1 FROM run").fetchone()
        reply.assert_not_called()
    assert len(ses.sent) == 4 and all(a == mailing.TEST_TO for a, _ in ses.sent)
    assert not db.execute("SELECT 1 FROM members").fetchone()


def test_day_two_activation_scoped_to_approved_run(tmp_path, monkeypatch):
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    monkeypatch.setattr(worker, "STATE", root)
    monkeypatch.setenv("WELCOME_LIVE", mailing.EXPERIMENT)
    monkeypatch.setattr("sys.argv", ["worker.py", "enable-day-two-without-reader"])
    ses = FakeSES()
    monkeypatch.setattr(worker, "connect", lambda: ses)
    monkeypatch.setattr(worker, "preflight", lambda s: None)
    monkeypatch.setattr(worker, "reputation_gate", lambda: None)
    monkeypatch.setattr(
        worker, "messages", lambda test: {n: sample(n, test) for n in mailing.FILES}
    )
    db = ledger(root / "welcome.sqlite")
    digest = worker.digest(worker.messages(False))
    db.execute("INSERT INTO run VALUES(1,?,?,?,1)", (T, T + HOUR, digest))
    db.execute("INSERT INTO holds VALUES(2)")
    for n, msg in worker.messages(True).items():
        worker.send_once(db, ses, "preview", n, mailing.TEST_TO, msg, T)
        db.execute("INSERT INTO events VALUES(?, 'DELIVERY')", (f"mid-{n}",))
    db.commit()
    monkeypatch.setenv("WELCOME_APPROVED", "stale")
    with pytest.raises(RuntimeError, match="approve exact"):
        worker.main()
    assert worker.day_two_mode(db) == "held"
    monkeypatch.setenv("WELCOME_APPROVED", digest)
    worker.main()
    assert worker.day_two_mode(db) == "without-reader"
    assert tuple(db.execute("SELECT * FROM run").fetchone()) == (1, T, T + HOUR, digest, 1)
    assert len(ses.sent) == 4
    db.execute("UPDATE run SET digest='other'")
    assert worker.day_two_mode(db) == "check-replies"
    db.rollback()
    monkeypatch.setattr(worker, "has_reply", lambda *args: True)
    worker.verify_reply_route(db, T + HOUR)
    assert worker.day_two_mode(db) == "check-replies"
    with pytest.raises(RuntimeError, match="only a held step"):
        worker.main()


def test_inbox_only_fetches_presence(monkeypatch, tmp_path):
    path = tmp_path / "reader"
    path.touch(mode=0o600)
    monkeypatch.setenv("WELCOME_REPLY_CREDENTIAL_FILE", str(path))
    monkeypatch.setenv("WELCOME_REPLY_INBOX", "inbox@sample.invalidmail")
    creds = SimpleNamespace(scopes=["https://www.googleapis.com/auth/gmail.readonly"])
    monkeypatch.setattr(worker.Credentials, "from_authorized_user_file", lambda p: creds)
    from unittest.mock import MagicMock

    session = MagicMock()
    get = session.return_value.__enter__.return_value.get
    get.side_effect = [
        SimpleNamespace(status_code=200, json=lambda: {"emailAddress": "inbox@sample.invalidmail"}),
        SimpleNamespace(status_code=200, json=lambda: {"messages": [{"id": "x"}]}),
    ]
    monkeypatch.setattr(worker, "AuthorizedSession", session)
    assert worker.has_reply(A.address, T)
    params = get.call_args.kwargs["params"]
    assert params["fields"] == "messages/id,resultSizeEstimate" and params["maxResults"] == 1
    assert params["includeSpamTrash"] == "true"
    assert f"to:{mailing.REPLY}" in params["q"]
    get.side_effect = [
        SimpleNamespace(status_code=200, json=lambda: {"emailAddress": "inbox@sample.invalidmail"}),
        SimpleNamespace(status_code=200, json=lambda: {"resultSizeEstimate": 0}),
    ]
    assert worker.has_reply(A.address, T) is False
    get.side_effect = [
        SimpleNamespace(status_code=200, json=lambda: {"emailAddress": "inbox@sample.invalidmail"}),
        SimpleNamespace(status_code=200, json=dict),
    ]
    with pytest.raises(RuntimeError, match="unconfirmed empty"):
        worker.has_reply(A.address, T)


def test_consent_applies_to_new_addresses_but_never_overrides_a_block(ctx):
    db, reader, ses, batch = ctx
    db.execute("DELETE FROM members")
    db.execute("INSERT INTO run VALUES(1,?,?,?,1)", (T, T, "x"))
    rows = [
        replace(A, uid=str(i), workspace=str(i), address=f"p{i}@sample.invalidmail", signup=T + i)
        for i in range(-1, 4)
    ]
    reader.recent = lambda lo, hi: [a.workspace for a in rows]
    reader.accounts = lambda keys: [a for a in rows if a.workspace in keys]

    def contact(**kw):
        if kw["EmailAddress"] == rows[-1].address:
            return {"UnsubscribeAll": True}
        raise Missing

    def suppression(**kw):
        if kw["EmailAddress"] == rows[-2].address:
            return {}
        raise Missing

    ses.get_contact = contact
    ses.get_suppressed_destination = suppression
    run = db.execute("SELECT * FROM run").fetchone()
    worker.discover(db, reader, ses, run, T + 900)
    assert dict(db.execute("SELECT arm,count(*) FROM members GROUP BY arm")) == {
        "control": 1,
        "treatment": 1,
    }
    assert {r[0] for r in db.execute("SELECT ws FROM members")} == {"0", "1"}
    assert tick(db, reader, ses, {**RUN, "allow_new": 1}, batch, T + 2 * HOUR + 300) == 1


def test_reply_signal_required_after_delivery(ctx, monkeypatch):
    db, _reader, ses, _batch = ctx
    db.execute("INSERT INTO holds VALUES(2)")
    worker.send_once(db, ses, "preview", 1, mailing.TEST_TO, sample(1, True), T)
    check = Mock(return_value=True)
    monkeypatch.setattr(worker, "has_reply", check)
    with pytest.raises(RuntimeError, match="delivered preview required"):
        worker.verify_reply_route(db, T + 600)
    check.assert_not_called()
    db.execute("INSERT INTO events VALUES('mid-1','DELIVERY')")
    worker.verify_reply_route(db, T + 600)
    check.assert_called_once_with(mailing.TEST_TO, T)
    assert not db.execute("SELECT * FROM holds").fetchone()


@pytest.mark.parametrize("mode", ["wrong_account", "waiting", "received"])
def test_reply_setup_keeps_hold_until_real_signal(tmp_path, monkeypatch, mode):
    import connect_replies as link

    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    monkeypatch.setattr(worker, "STATE", root)
    monkeypatch.setattr(link, "STATE", root)
    monkeypatch.setattr(
        "sys.argv", ["connect_replies.py", "inbox@sample.invalidmail", "desktop.json"]
    )
    monkeypatch.setattr(link, "authorize", lambda *_: {"account": "inbox@sample.invalidmail"})
    db = ledger(root / "welcome.sqlite")
    db.execute("INSERT INTO holds VALUES(2)")
    worker.send_once(db, FakeSES(), "preview", 1, mailing.TEST_TO, sample(1, True), T)
    db.execute("INSERT INTO events VALUES('mid-1','DELIVERY')")
    db.commit()
    mock = Mock(return_value=mode == "received")
    monkeypatch.setattr(link, "has_reply", mock)
    monkeypatch.setattr(worker, "has_reply", mock)
    path = root / "reply-reader.json"
    if mode == "wrong_account":
        mock.side_effect = RuntimeError("unexpected reply mailbox")
        with pytest.raises(RuntimeError, match="unexpected reply mailbox"):
            link.main()
        assert not path.exists()
    else:
        link.main()
        assert path.stat().st_mode & 0o777 == 0o600
    assert bool(db.execute("SELECT step FROM holds").fetchone()) == (mode != "received")
