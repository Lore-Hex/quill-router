"""TrustedRouter welcome v1. One scheduled process, one persistent private ledger."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

import boto3
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
from google.oauth2.credentials import Credentials
from requests.exceptions import RequestException

from mailing import (
    BASE,
    EXPERIMENT,
    FILES,
    REPLY,
    TEST_TO,
    NotSent,
    connect,
    deliver,
    eligible,
    messages,
    preflight,
    render,
    require,
)
from source import Reader, valid

HOUR = 3600
DAY = 24 * HOUR
FIRST_EMAIL_DELAY = 15 * 60
HORIZON = 30 * DAY
STATE = BASE / "state"
GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
REPLY_ERRORS = (GoogleAuthError, RequestException, OSError, KeyError, ValueError, RuntimeError)


def fingerprint(value):
    return hashlib.sha256((EXPERIMENT + ":" + value).encode()).hexdigest()


@contextmanager
def locked():
    os.umask(0o077)
    STATE.mkdir(mode=0o700, exist_ok=True)
    require(not STATE.stat().st_mode & 0o077, "state directory not private")
    with (STATE / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def ledger(path):
    db = sqlite3.connect(path, timeout=2)
    db.row_factory = sqlite3.Row
    db.executescript("""
    PRAGMA synchronous=FULL;
    CREATE TABLE IF NOT EXISTS run(id INTEGER PRIMARY KEY CHECK (id=1),start INTEGER,
         cursor INTEGER, digest TEXT, allow_new INTEGER);
    CREATE TABLE IF NOT EXISTS members(
        aid TEXT PRIMARY KEY, email_hash TEXT UNIQUE NOT NULL, ws TEXT UNIQUE,
        signup INTEGER NOT NULL, arm TEXT NOT NULL CHECK(arm IN ('control','treatment')),
        checked INTEGER NOT NULL, activated INTEGER, paid INTEGER, retained INTEGER, replied INTEGER);
    CREATE TABLE IF NOT EXISTS delivery(
        aid TEXT, step INTEGER, ts INTEGER, status TEXT, message_id TEXT UNIQUE, digest TEXT,
        PRIMARY KEY(aid,step));
    CREATE TABLE IF NOT EXISTS events(
        mid TEXT, event TEXT, PRIMARY KEY(mid,event));
    CREATE TABLE IF NOT EXISTS holds(step INTEGER PRIMARY KEY CHECK(step=2));
    CREATE TABLE IF NOT EXISTS day_two_without_reader(
        id INTEGER PRIMARY KEY CHECK(id=1), start INTEGER NOT NULL,
        digest TEXT NOT NULL, approved INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS heartbeat(id INTEGER PRIMARY KEY CHECK(id=1), completed INTEGER);
    CREATE TABLE IF NOT EXISTS rollout(id INTEGER PRIMARY KEY CHECK(id=1), since INTEGER NOT NULL);
    CREATE INDEX IF NOT EXISTS active ON members(checked,signup);
    """)
    return db


def digest(msg):
    return fingerprint(json.dumps(msg, sort_keys=True, separators=(",", ":")))


def send_once(db, ses, aid, step, address, msg, now, *, checkpoint=None):
    test = aid == "preview"
    require(
        (test and bool(TEST_TO) and address == TEST_TO) or (not test and address != TEST_TO),
        "wrong recipient class",
    )
    require(
        msg["Content"]["Simple"]["Subject"]["Data"].startswith("[TEST] ") == test,
        "test routing mismatch",
    )
    if not test:
        require(
            not db.execute("SELECT 1 FROM holds WHERE step=?", (step,)).fetchone(),
            "email step is on hold",
        )
        require(
            valid(address)
            and db.execute(
                "SELECT 1 FROM members WHERE aid=? AND email_hash=? AND arm='treatment' AND ws IS NOT NULL",
                (aid, fingerprint(address)),
            ).fetchone(),
            "recipient not in active treatment group",
        )
    # An ambiguous network failure is a hold for reconciliation, not a retry.
    with db:
        inserted = db.execute(
            "INSERT OR IGNORE INTO delivery VALUES (?,?,?,'pending',NULL,?)",
            (aid, step, now, digest(msg)),
        ).rowcount
    if not inserted:
        return False
    # Remote jobs must win the generation race and persist the intent before SES.
    if checkpoint:
        checkpoint(db)
    try:
        mid = deliver(ses, address, msg)
    except NotSent:
        # Nothing to reconcile: the intent is taken back. A later run sends the email if it
        # is due then.
        with db:
            db.execute("DELETE FROM delivery WHERE aid=? AND step=?", (aid, step))
        if checkpoint:
            checkpoint(db)
        raise
    with db:
        db.execute(
            "UPDATE delivery SET status='accepted', message_id=? WHERE aid=? AND step=?",
            (mid, aid, step),
        )
    if checkpoint:
        checkpoint(db)
    return True


def preview(db, ses, reader, steps):
    require(TEST_TO, "no internal preview recipient configured")
    batch = {n: render((BASE / "templates" / FILES[n][0]).read_text(), n, test=True) for n in steps}
    preflight(ses)
    for step, msg in batch.items():
        existing = db.execute(
            "SELECT status,digest FROM delivery WHERE aid='preview' AND step=?", (step,)
        ).fetchone()
        if existing:
            require(
                existing["status"] == "accepted" and existing["digest"] == digest(msg),
                "preview changed or pending; inspect before retry",
            )
            continue
        require(eligible(ses, TEST_TO) and not reader.blocked(TEST_TO), "test recipient blocked")
        send_once(db, ses, "preview", step, TEST_TO, msg, int(time.time()))
        print("SES accepted test", step, flush=True)


def due(a, now, history, replied):
    age = now - a.signup
    if age < 0 or age > HORIZON + DAY:
        return None
    # A purchase replaces any overlapping nudge. Never send a burst of missed steps.
    if (
        a.paid
        and a.signup <= a.paid <= min(now, a.signup + HORIZON)
        and 4 not in history
        and now - a.paid < DAY
    ):
        return 4
    if history and now - max(history.values()) < DAY:
        return None
    if FIRST_EMAIL_DELAY <= age < 6 * HOUR and not a.activated and not a.paid and 1 not in history:
        return 1
    if 2 * DAY <= age < 3 * DAY and not replied and 2 not in history:
        return 2
    if 6 * DAY <= age < 7 * DAY and 3 not in history:
        return 3
    return None


def enroll(db, a, now):
    # Randomized pairs balance small cohorts; neither the address nor behavior influences the arm.
    aid = fingerprint(a.uid)
    with db:
        cutoff = db.execute("SELECT since FROM rollout WHERE id=1").fetchone()
        arm = "treatment"
        if not cutoff or a.signup < cutoff[0]:
            delta = db.execute(
                "SELECT coalesce(sum(CASE WHEN arm='control' THEN -1 ELSE 1 END),0) FROM members "
                "WHERE signup < ?",
                (cutoff[0] if cutoff else 2**63 - 1,),
            ).fetchone()[0]
            arm = "treatment" if delta < 0 or (not delta and secrets.randbits(1)) else "control"
        db.execute(
            "INSERT OR IGNORE INTO members VALUES(?,?,?,?,?,?,?,?,?,NULL)",
            (
                aid,
                fingerprint(a.address),
                a.workspace,
                a.signup,
                arm,
                0,
                a.activated,
                a.paid,
                a.retained,
            ),
        )


def discover(db, reader, ses, run, now):
    # The end is exclusive. Advance only after the whole window is durably assigned.
    lo = run["cursor"]
    hi = min(now - 600, lo + HOUR)
    if lo >= hi:
        return
    workspaces = reader.recent(lo, hi)
    for a in reader.accounts(workspaces):
        if (
            lo <= a.signup < hi
            and a.signup >= run["start"]
            and not db.execute(
                "SELECT 1 FROM members WHERE aid=? OR email_hash=?",
                (fingerprint(a.uid), fingerprint(a.address)),
            ).fetchone()
            and eligible(ses, a.address, allow_new=bool(run["allow_new"]))
        ):
            enroll(db, a, now)
    with db:
        db.execute("UPDATE run SET cursor=? WHERE id=1 AND cursor=?", (hi, lo))


def has_reply(address, since, *, credential_file=None, inbox=None):
    # Read only message presence, never subject, body or attachments. Use a dedicated
    # read-only token for the actual recipient inbox, not the sending application.
    path = Path(
        credential_file or os.getenv("WELCOME_REPLY_CREDENTIAL_FILE") or STATE / "reply-reader.json"
    )
    require(
        path.is_file()
        and not path.is_symlink()
        and path.stat().st_uid == os.getuid()
        and not path.stat().st_mode & 0o077,
        "reply credential must be private",
    )
    inbox = inbox or os.getenv("WELCOME_REPLY_INBOX") or json.loads(path.read_text())["account"]
    require(bool(inbox and address) and (address == TEST_TO or valid(address)), "invalid mailbox lookup")
    creds = Credentials.from_authorized_user_file(str(path))
    require(
        set(creds.scopes or []) == {GMAIL_SCOPE},
        "use a dedicated read-only mailbox credential",
    )
    with AuthorizedSession(creds) as http:
        url = "https://gmail.googleapis.com/gmail/v1/users/me/"
        profile_resp = http.get(url + "profile", timeout=8)
        require(profile_resp.status_code == 200, "reply mailbox unavailable")
        profile = profile_resp.json()
        require(profile["emailAddress"].lower() == inbox.lower(), "unexpected reply mailbox")
        resp = http.get(
            url + "messages",
            params={
                "fields": "messages/id,resultSizeEstimate",
                "maxResults": 1,
                "includeSpamTrash": "true",
                "q": f"from:{address} to:{REPLY} after:{since - 1} -in:sent -in:drafts",
            },
            timeout=8,
        )
        require(resp.status_code == 200, "reply check unavailable")
        result = resp.json()
        require(isinstance(result, dict) and "error" not in result, "invalid mailbox response")
        if result.get("messages"):
            require(bool(result["messages"][0].get("id")), "malformed message identifier")
            return True
        require(result.get("resultSizeEstimate") == 0, "unconfirmed empty reply lookup")
        return False


def day_two_mode(db):
    if db.execute("SELECT 1 FROM holds WHERE step=2").fetchone():
        return "held"
    if db.execute(
        "SELECT 1 FROM day_two_without_reader JOIN run USING(id,start,digest)"
    ).fetchone():
        return "without-reader"
    return "check-replies"


def verify_reply_route(db, now):
    preview_row = db.execute("""SELECT min(ts) FROM delivery d JOIN events e ON e.mid=d.message_id
                             WHERE aid='preview' AND d.status='accepted' AND e.event='DELIVERY'""").fetchone()
    require(preview_row and preview_row[0] is not None, "delivered preview required")
    require(
        has_reply(TEST_TO, preview_row[0]), "no matching preview reply; held mail stays on hold"
    )
    with db:
        db.execute("DELETE FROM holds WHERE step=2")
        db.execute("DELETE FROM day_two_without_reader")
        db.execute(
            "CREATE TABLE IF NOT EXISTS reply_verified(id INTEGER PRIMARY KEY,verified INTEGER)"
        )
        db.execute("INSERT OR REPLACE INTO reply_verified VALUES(1,?)", (now,))


def tick(
    db, reader, ses, run, batch, now, reply_check=has_reply, *, checkpoint=None, until=math.inf
):
    """Send what is due, then enroll. No member's turn begins once time.monotonic() has
    reached `until`; enrolling comes last, so that it takes no time from the turns."""
    # No unbounded history walk. Keep the identifiers only while the account is active.
    with db:
        db.execute(
            "UPDATE members SET ws=NULL WHERE signup<? AND ws IS NOT NULL",
            (now - HORIZON - 2 * DAY,),
        )
    # Prioritize the first tick crossing either scheduled threshold.
    mode = day_two_mode(db)
    rows = db.execute(
        """SELECT *, (arm='treatment' AND (
                       (signup<=:cutoff AND checked<signup+:delay AND signup>:expiry)
                       OR (:day_two AND signup<=:second AND checked<signup+:second_delay
                           AND signup>:second_expiry))) AS first_due
                       FROM members WHERE ws IS NOT NULL AND signup>=:lo
                       AND (first_due OR checked<=:last)
                       ORDER BY first_due DESC,checked,signup LIMIT 64""",
        {
            "cutoff": now - FIRST_EMAIL_DELAY,
            "delay": FIRST_EMAIL_DELAY,
            "expiry": now - 6 * HOUR,
            "day_two": mode != "held",
            "second": now - 2 * DAY,
            "second_delay": 2 * DAY,
            "second_expiry": now - 3 * DAY,
            "lo": now - HORIZON - DAY,
            "last": now - 1800,
        },
    ).fetchall()
    pending = {r["ws"]: r for r in rows}
    found = {a.workspace: a for a in reader.accounts(pending)}
    count = 0
    for ws, m in pending.items():
        if time.monotonic() >= until:
            break
        aid = m["aid"]
        a = found.get(ws)
        if (
            not a
            or fingerprint(a.uid) != aid
            or fingerprint(a.address) != m["email_hash"]
            or a.signup != m["signup"]
        ):
            with db:
                db.execute("UPDATE members SET ws=NULL WHERE aid=?", (aid,))
            continue
        with db:
            db.execute(
                """UPDATE members SET checked=?,activated=coalesce(?,activated),paid=coalesce(?,paid),
                          retained=coalesce(?,retained) WHERE aid=?""",
                (now, a.activated, a.paid, a.retained, aid),
            )
        if m["arm"] != "treatment":
            continue
        history = {
            r["step"]: r["ts"]
            for r in db.execute("SELECT step,ts FROM delivery WHERE aid=?", (aid,))
        }
        if any(
            r[0] == "pending" for r in db.execute("SELECT status FROM delivery WHERE aid=?", (aid,))
        ):
            continue
        step = due(a, now, history, m["replied"])
        if not step:
            continue
        if step == 2 and mode == "held":
            continue
        if step == 2 and mode == "check-replies":
            try:
                replied = reply_check(a.address, a.signup)
            except REPLY_ERRORS:
                print("day-two reply check unavailable; holding", flush=True)
                continue
            if replied:
                with db:
                    db.execute("UPDATE members SET replied=1 WHERE aid=?", (aid,))
                continue
        # Re-read after any slow mailbox call. An opt-out anywhere in the common
        # marketing list blocks all later steps, including the purchase check-in.
        fresh = next(iter(reader.accounts([ws])), None)
        if (
            not fresh
            or fresh != a
            or not eligible(ses, a.address, allow_new=bool(run["allow_new"]))
        ):
            continue
        count += int(
            send_once(db, ses, aid, step, a.address, batch[step], now, checkpoint=checkpoint)
        )
        if count >= 8:
            break
    discover(db, reader, ses, run, now)
    return count


def reputation_gate(aws=boto3):
    points = aws.client("ses", region_name="us-east-1").get_send_statistics()["SendDataPoints"]
    recent = [p for p in points if p["Timestamp"].timestamp() >= time.time() - 7 * DAY]
    sent = sum(p["DeliveryAttempts"] for p in recent)
    require(
        sent > 0
        and sum(p["Bounces"] for p in recent) * 100 < sent * 2
        and sum(p["Complaints"] for p in recent) == 0,
        "SES reputation hold",
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action",
        choices=[
            "preview",
            "run",
            "report",
            "start",
            "status",
            "check",
            "enable-reply-step",
            "enable-day-two-without-reader",
        ],
    )
    parser.add_argument(
        "--hold-day-two",
        action="store_true",
        help="start with email 2 disabled, even after a restart",
    )
    parser.add_argument("--steps", nargs="+", choices=tuple(FILES), type=int, default=list(FILES))
    args = parser.parse_args()
    if args.hold_day_two and args.action != "start":
        parser.error("--hold-day-two is only for start")
    with locked():
        if (STATE / "retired").exists() and args.action != "status":
            raise SystemExit("Local worker retired; cloud ledger is authoritative")
        # A new checkout has neither the retired laptop's marker nor its ledger.
        if args.action == "run":
            print("Local sending disabled; only the hosted job may send to customers")
            return
        db = ledger(STATE / "welcome.sqlite")
        if args.action == "status":
            missing = [f for f, _, _ in FILES.values() if not (BASE / "templates" / f).is_file()]
            print("Missing templates:", missing)
            if not missing:
                print("Content digest:", digest(messages(False)))
            print("Experiment started:", bool(db.execute("SELECT 1 FROM run").fetchone()))
            print(
                "Start, cursor, signup consent:",
                [tuple(r) for r in db.execute("SELECT start,cursor,allow_new FROM run")],
            )
            print("Held steps:", [r[0] for r in db.execute("SELECT step FROM holds")])
            print("Day two:", day_two_mode(db))
            print(
                "Last successful tick:",
                [r[0] for r in db.execute("SELECT completed FROM heartbeat")],
            )
            print("This shell's live switch:", os.getenv("WELCOME_LIVE") == EXPERIMENT)
            print(
                "Preview events:",
                [
                    tuple(r)
                    for r in db.execute(
                        "SELECT step,status,group_concat(event) FROM delivery LEFT JOIN events "
                        "ON mid=message_id WHERE aid='preview' GROUP BY step"
                    )
                ],
            )
            return
        if args.action == "report":
            from reporting import report

            report(db, connect())
            return
        if args.action == "preview":
            with Reader() as reader:
                preview(db, connect(), reader, args.steps)
            return
        if args.action == "check":
            preflight(connect())
            reputation_gate()
            with Reader() as reader:
                require(not reader.blocked(TEST_TO), "test address blocked")
            print("Sender, reputation and signup source ready. No enrollment or send.")
            return
        if os.getenv("WELCOME_LIVE") != EXPERIMENT:
            print("customer enrollment disabled")
            return
        batch = messages(False)
        ses = connect()
        preflight(ses)
        reputation_gate()
        require(
            not db.execute("SELECT 1 FROM delivery WHERE status='pending'").fetchone(),
            "unreconciled SES send; hold",
        )
        now = int(time.time())
        if args.action in ("start", "enable-day-two-without-reader"):
            tests = messages(True)
            for n, msg in tests.items():
                require(
                    db.execute(
                        """SELECT 1 FROM delivery d JOIN events e ON e.mid=d.message_id
                            WHERE aid='preview' AND step=? AND digest=? AND event='DELIVERY'
                            AND NOT EXISTS (SELECT 1 FROM events err WHERE err.mid=d.message_id
                            AND err.event IN ('BOUNCE','REJECT','COMPLAINT','RENDERING_FAILURE'))""",
                        (n, digest(msg)),
                    ).fetchone(),
                    "all four current previews must be delivered",
                )
            require(
                os.getenv("WELCOME_APPROVED") == digest(batch),
                "approve exact tested template digest",
            )
        if args.action == "start":
            if not args.hold_day_two:
                has_reply(TEST_TO, now - DAY)
            with db:
                if args.hold_day_two:
                    db.execute("INSERT INTO holds VALUES(2)")
                # Never include a signup from the fractional second before start.
                cutoff = int(time.time()) + 1
                db.execute(
                    "INSERT INTO run VALUES(1,?,?,?,?)",
                    (
                        cutoff,
                        cutoff,
                        digest(batch),
                        int(os.getenv("WELCOME_SIGNUP_CONSENT") == "confirmed"),
                    ),
                )
            print("Started at", cutoff, "day two held:", args.hold_day_two)
            return
        run = db.execute("SELECT * FROM run WHERE id=1").fetchone()
        require(run and run["digest"] == digest(batch), "missing experiment or content changed")
        if args.action == "enable-day-two-without-reader":
            with db:
                require(
                    db.execute("DELETE FROM holds WHERE step=2").rowcount == 1,
                    "only a held step can be enabled without a reader",
                )
                db.execute(
                    "INSERT INTO day_two_without_reader VALUES(1,?,?,?)",
                    (run["start"], run["digest"], now),
                )
            print("Day two enabled without mailbox lookups. No send or enrollment.")
            return
        if args.action == "enable-reply-step":
            verify_reply_route(db, now)
            return


if __name__ == "__main__":
    main()
