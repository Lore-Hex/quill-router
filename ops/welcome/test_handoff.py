from dataclasses import replace
from unittest.mock import Mock

import pytest

import handoff
import reporting
import worker
from test_welcome import A, FakeSES, T, sample


def test_cutoff_and_replay(monkeypatch):
    db = worker.ledger(":memory:")
    db.execute(
        "INSERT INTO run VALUES(1,?,?,?,1)",
        (T - 100, T - 10, worker.digest(worker.messages(False))),
    )
    monkeypatch.setattr(worker.secrets, "randbits", lambda n: 0)
    past = replace(A, signup=T - 5)
    worker.enroll(db, past, T)
    handoff.rollout(db, T)
    worker.enroll(db, A, T + 10)
    for n in range(10):
        worker.enroll(
            db,
            replace(
                A,
                uid=str(n),
                address=f"example{n}@sample.invalidmail",
                signup=T + n,
                workspace=str(n),
            ),
            T + 10,
        )
    assert db.execute("SELECT arm FROM members WHERE signup<?", (T,)).fetchone()[0] == "control"
    assert (
        db.execute(
            "SELECT count(*) FROM members WHERE arm='treatment' AND signup>=?", (T,)
        ).fetchone()[0]
        == 10
    )
    assert reporting.summary(db, T + 100)["outcomes"]["treatment"]["assigned"] == 0


def test_failed_persist_never_calls_ses(monkeypatch):
    db = worker.ledger(":memory:")
    monkeypatch.setattr(worker.secrets, "randbits", lambda n: 1)
    worker.enroll(db, A, T)
    ses = FakeSES()
    with pytest.raises(TimeoutError):
        worker.send_once(
            db,
            ses,
            worker.fingerprint(A.uid),
            1,
            A.address,
            sample(1),
            T,
            checkpoint=Mock(side_effect=TimeoutError),
        )
    assert not ses.sent


def test_retired_host_never_sends(monkeypatch, tmp_path):
    monkeypatch.setattr(worker, "STATE", tmp_path)
    monkeypatch.setenv("WELCOME_LIVE", "welcome-v1")
    monkeypatch.setattr("sys.argv", ["worker.py", "run"])
    monkeypatch.setattr(worker, "connect", Mock(side_effect=AssertionError))
    (tmp_path / "retired").touch()
    with pytest.raises(SystemExit, match="retired"):
        worker.main()
