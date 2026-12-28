import sqlite3
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

import cloud
import worker
from test_welcome import A, FakeSES, T, sample


class Object:
    def __init__(self):
        self.gen = 0
        self.data = None

    def get(self, url, **kwargs):
        return SimpleNamespace(
            content=self.data,
            headers={"x-goog-generation": str(self.gen)},
            status_code=200 if self.data else 404,
        )

    def post(self, url, params, data, **kwargs):
        if int(params["ifGenerationMatch"]) != self.gen:
            return SimpleNamespace(status_code=412)
        self.data = data
        self.gen += 1
        return SimpleNamespace(status_code=200, json=lambda: {"generation": str(self.gen)})


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    naps = []
    monkeypatch.setattr(cloud.time, "sleep", naps.append)
    return naps


class Throttled(Object):
    """Refuses the next `refusals` writes with 429, as Cloud Storage does."""

    def __init__(self, refusals):
        super().__init__()
        self.refusals = refusals
        self.posts = 0

    def post(self, url, params, data, **kwargs):
        self.posts += 1
        if self.refusals:
            self.refusals -= 1
            return SimpleNamespace(status_code=429)
        return super().post(url, params, data, **kwargs)


def test_ledger_write_retries_429_then_commits(no_sleep):
    db = worker.ledger(":memory:")
    http = Throttled(2)
    store = cloud.LedgerStore("live", http)
    store.checkpoint(db)
    assert (http.posts, http.gen, store.generation) == (3, 1, 1)
    assert no_sleep[:1] == [1] and 2 in no_sleep


def test_ledger_write_gives_up_after_bounded_429s():
    db = worker.ledger(":memory:")
    http = Throttled(99)
    store = cloud.LedgerStore("live", http)
    with pytest.raises(RuntimeError, match="ledger commit 429"):
        store.checkpoint(db)
    assert http.posts == len(cloud.RETRY_429) + 1 and http.gen == 0


def test_ledger_writes_are_spaced_and_other_errors_stay_fatal(no_sleep, monkeypatch):
    db = worker.ledger(":memory:")
    clock = iter([100.0, 100.2, 101.3, 200.0, 200.0])
    monkeypatch.setattr(cloud.time, "monotonic", lambda: next(clock))
    http = Object()
    store = cloud.LedgerStore("live", http)
    store.checkpoint(db)  # first write: no wait
    store.checkpoint(db)  # 0.2s after the first: waits the rest of the spacing
    assert no_sleep == [pytest.approx(cloud.WRITE_SPACING - 0.2)]
    stale = cloud.LedgerStore("live", http)  # generation 0 is now stale
    with pytest.raises(RuntimeError, match="ledger commit 412"):
        stale.checkpoint(db)
    assert http.gen == 2


def replica(http):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    store = cloud.LedgerStore("live", http)
    store.load(db)
    return store, db


@pytest.mark.parametrize("crash", ["before", "after", "accepted"])
def test_single_winner_with_concurrent_stale_job_and_replay(crash):
    db = worker.ledger(":memory:")
    db.execute("INSERT INTO rollout VALUES (1,?)", (T,))
    worker.enroll(db, A, T)
    http = Object()
    cloud.LedgerStore("live", http).checkpoint(db)
    a, b = replica(http), replica(http)
    ses = FakeSES()

    def send(pair):
        return worker.send_once(
            pair[1],
            ses,
            worker.fingerprint(A.uid),
            1,
            A.address,
            sample(1),
            T,
            checkpoint=pair[0].checkpoint,
        )

    def interrupt(receiver, recipient, message):
        if crash == "after":
            receiver.sent.append(recipient)
        raise TimeoutError

    if crash == "accepted":
        assert send(a)
    else:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(worker, "deliver", interrupt)
            with pytest.raises(TimeoutError):
                send(a)
    with pytest.raises(RuntimeError, match="412"):
        send(b)
    with pytest.raises(RuntimeError, match="412"):
        cloud.LedgerStore("live", http).checkpoint(db)
    reopened = replica(http)
    assert not send(reopened)
    assert len(ses.sent) == int(crash != "before")
    status = reopened[1].execute("SELECT status FROM delivery").fetchone()[0]
    assert status == ("accepted" if crash == "accepted" else "pending")


def test_no_bootstrap_if_ledger_missing():
    with pytest.raises(RuntimeError, match="404"):
        replica(Object())


def test_canary_only_uses_ses_simulator(monkeypatch):
    monkeypatch.setenv("CLOUD_RUN_JOB", "trusted-router-welcome")
    monkeypatch.setenv("WELCOME_LIVE", "welcome-v1")
    monkeypatch.setattr(cloud, "LedgerStore", Mock(side_effect=AssertionError))
    monkeypatch.setattr(cloud, "CloudReader", Mock(side_effect=AssertionError))
    for name in ["session", "connect", "reputation_gate", "preflight"]:
        monkeypatch.setattr(cloud, name, Mock())
    ses = FakeSES()
    cloud.connect.return_value = ses
    with pytest.raises(RuntimeError, match="live switch off"):
        cloud.run_job("canary")
    assert not ses.sent
    monkeypatch.setenv("WELCOME_LIVE", "off")
    cloud.run_job("canary")
    assert ses.sent == [("success@simulator.amazonses.com", cloud.messages(True)[1])]
    assert not ses.enabled


def test_cloud_reader_view_only():
    reader = cloud.CloudReader()
    reader.read = Mock(return_value=[])
    reader.recent(T, T + 60)
    reader.points("workspace", ["sample"])
    reader.points("user", ["test-user"])
    reader.points("acquisition_attribution", ["sample"])
    for call in reader.read.call_args_list:
        sql = call.args[0]
        assert "tr_welcome_" in sql and "tr_entities" not in sql
        assert "id IN UNNEST(@ids)" in sql or "id>=@lo AND id<@hi" in sql
    with pytest.raises(RuntimeError):
        reader.points("email_user", [A.address])


@pytest.mark.parametrize("mode", ["verify", "stage"])
def test_verify_does_not_send_or_enroll(monkeypatch, mode):
    db = worker.ledger(":memory:")
    worker.enroll(db, A, T)
    db.execute("INSERT INTO delivery VALUES('a',1,?,'accepted','confirmed','digest')", (T-100,))
    db.execute("INSERT INTO events VALUES ('confirmed','DELIVERY')")
    db.execute("INSERT INTO delivery VALUES('b',1,?,'accepted','new','digest')", (T-10,))
    db.execute("INSERT INTO delivery VALUES('preview',1,?,'accepted','test-mid','digest')", (T,))
    db.commit()
    store = Mock(generation=17)
    store.load.side_effect = lambda target: target.deserialize(db.serialize())
    reader = Mock()
    reader.accounts.return_value = [A]
    reader.recent.return_value = []
    reader.__enter__ = Mock(return_value=reader)
    reader.__exit__ = Mock(return_value=False)
    monkeypatch.setenv("CLOUD_RUN_JOB", "trusted-router-welcome")
    monkeypatch.setenv("WELCOME_LIVE", "welcome-v1")
    monkeypatch.setattr(cloud, "CloudReader", lambda: reader)
    monkeypatch.setattr(cloud, "LedgerStore", lambda key: store)
    for name in ["session", "connect", "reputation_gate", "preflight", "eligible", "validate"]:
        monkeypatch.setattr(cloud, name, Mock())
    monkeypatch.setattr(cloud, "time", SimpleNamespace(time=lambda: T, monotonic=lambda: 0))
    ses = cloud.connect.return_value
    ses.get_message_insights.return_value = {"Insights": [{"Events": [{"Type": "DELIVERY"}]}]}
    monkeypatch.setattr(cloud, "tick", Mock(side_effect=AssertionError))
    monkeypatch.setattr(cloud, "counts", lambda db: {})
    cloud.run_job(mode)
    ses.get_message_insights.assert_called_once_with(MessageId="confirmed")
    store.checkpoint.assert_called_once()
    assert store.checkpoint.call_args.args[0].serialize() == db.serialize()


def test_a_live_run_begins_no_turn_two_minutes_after_it_began(monkeypatch):
    db = worker.ledger(":memory:")
    db.commit()
    store = Mock(generation=17)
    store.load.side_effect = lambda target: target.deserialize(db.serialize())
    now, tick = [1000], Mock(return_value=3)

    def slow(answer=None):
        """What comes before the first turn takes some of the two minutes, whatever it is."""

        def call(*_args, **_kw):
            now[0] += 10
            return answer

        return call

    monkeypatch.setenv("CLOUD_RUN_JOB", "trusted-router-welcome")
    monkeypatch.setenv("WELCOME_LIVE", "welcome-v1")
    monkeypatch.setattr(cloud, "time", SimpleNamespace(time=lambda: T, monotonic=lambda: now[0]))
    monkeypatch.setattr(cloud, "CloudReader", slow(MagicMock()))
    monkeypatch.setattr(cloud, "LedgerStore", slow(store))
    for name in ["session", "connect", "preflight", "reputation_gate", "refresh", "validate"]:
        monkeypatch.setattr(cloud, name, slow())
    monkeypatch.setattr(cloud, "counts", lambda db: {})
    monkeypatch.setattr(cloud, "tick", tick)
    cloud.run_job("live")
    assert tick.call_count == 1 and tick.call_args.kwargs["until"] == 1120


def test_verification_requires_real_delivery_history():
    db = worker.ledger(":memory:")
    ses = Mock()
    db.execute("INSERT INTO delivery VALUES ('a',1,?,'accepted','mid','digest')", (T,))
    with pytest.raises(RuntimeError, match="no recent confirmed"):
        cloud.verify_insights(db, ses, T)
    ses.get_message_insights.assert_not_called()
    db.execute("INSERT INTO events VALUES ('mid','DELIVERY')")
    ses.get_message_insights.return_value = {"Insights": [{"Events": [{"Type": "SEND"}]}]}
    with pytest.raises(RuntimeError, match="could not confirm"):
        cloud.verify_insights(db, ses, T)
