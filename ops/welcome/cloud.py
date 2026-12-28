"""Welcome job: one CAS-protected SQLite snapshot, no local runtime state."""

import argparse
import json
import os
import re
import sqlite3
import sys
import time
import traceback
from datetime import UTC, datetime

import boto3
import google.auth
from google.auth.transport.requests import AuthorizedSession, Request
from google.oauth2.id_token import fetch_id_token

from mailing import EXPERIMENT, connect, deliver, eligible, messages, preflight, require
from reporting import refresh, summary
from source import Reader
from worker import day_two_mode, digest, reputation_gate, tick

BUCKET = "tr-welcome-quill-cloud-proxy"
# Cloud Storage accepts about one write a second to a single object. A tick that
# sends several emails writes the ledger twice per email, so space the writes
# and retry a 429. A 429 is a refusal: nothing was stored, and the generation
# check still guards the retry. Other failures stay fatal.
WRITE_SPACING = 1.05
RETRY_429 = (1, 2, 4, 8)
# The task is stopped after 270 seconds (infra/main.tf). A send that is cut off by
# that has to be reconciled by hand, so no member's turn begins later than this into
# the run: the other 150 seconds are for one turn with every wait it can have.
TURNS_BEGIN_WITHIN = 120
ROLE = "arn:aws:iam::330422590279:role/tr-welcome-cloud-run"


class LedgerStore:
    def __init__(self, key, http=None):
        require(key in {"candidate", "live"}, "unknown ledger")
        self.name = key + ".sqlite"
        if http is None:
            creds, _ = google.auth.default(
                scopes=["https://www.googleapis.com/auth/devstorage.read_write"]
            )
            http = AuthorizedSession(creds)
        self.http = http
        self.generation = 0
        self.last_write = None

    def load(self, db):
        r = self.http.get(
            f"https://storage.googleapis.com/storage/v1/b/{BUCKET}/o/{self.name}",
            params={"alt": "media"},
            timeout=20,
            allow_redirects=False,
        )
        require(r.status_code == 200, f"ledger read {r.status_code}")
        self.generation = int(r.headers["x-goog-generation"])
        require(self.generation > 0, "missing stored generation")
        db.deserialize(r.content)

    def checkpoint(self, db):
        require(not db.in_transaction, "uncommitted ledger")
        body = db.serialize()
        for backoff in (*RETRY_429, None):
            if self.last_write is not None:
                time.sleep(max(0.0, self.last_write + WRITE_SPACING - time.monotonic()))
            r = self.http.post(
                f"https://storage.googleapis.com/upload/storage/v1/b/{BUCKET}/o",
                params={
                    "uploadType": "media",
                    "name": self.name,
                    "ifGenerationMatch": str(self.generation),
                },
                data=body,
                headers={"Content-Type": "application/octet-stream"},
                timeout=25,
                allow_redirects=False,
            )
            self.last_write = time.monotonic()
            if r.status_code != 429 or backoff is None:
                break
            time.sleep(backoff)
        require(r.status_code in (200, 201), f"ledger commit {r.status_code}")
        new = int(r.json()["generation"])
        require(new > 0 and new != self.generation, "invalid generation")
        self.generation = new


def counts(db):
    row = db.execute("""
        SELECT count(*), sum(arm='control'),sum(signup>=since),
               sum(signup>=since AND arm<>'treatment')
        FROM members CROSS JOIN rollout
    """).fetchone()
    return {
        "members": row[0],
        "controls": row[1],
        "all_new": row[2],
        "invalid_new": row[3],
        "deliveries": db.execute("SELECT count(*) FROM delivery WHERE aid!='preview'").fetchone()[0],
        "pending": db.execute("SELECT count(*) FROM delivery WHERE status='pending'").fetchone()[0],
        "cursor": db.execute("SELECT cursor FROM run").fetchone()[0],
    }


def validate(db):
    require(db.execute("PRAGMA quick_check").fetchone()[0] == "ok", "invalid ledger")
    run = db.execute("SELECT * FROM run WHERE id=1").fetchone()
    require(run and run["start"] == 1797032960 and run["allow_new"] == 1, "wrong ledger")
    require(run["digest"] == digest(messages(False)), "unapproved template change")
    require(
        db.execute("SELECT since FROM rollout WHERE id=1").fetchone()[0] == 1798054576,
        "rollout changed",
    )
    require(day_two_mode(db) == "without-reader", "unexpected email 2 authorization")
    c = counts(db)
    require(c["members"] >= 1621 and c["deliveries"] >= 1255, "incomplete migration")
    require(not c["pending"] and not c["invalid_new"], "unresolved send or cohort mismatch")
    return run


def session():
    token = fetch_id_token(Request(), ROLE)
    sts = boto3.client("sts", region_name="us-east-1")
    c = sts.assume_role_with_web_identity(
        RoleArn=ROLE,
        RoleSessionName="tr-welcome",
        WebIdentityToken=token,
        DurationSeconds=900,
    )["Credentials"]
    return boto3.Session(
        region_name="us-east-1",
        aws_access_key_id=c["AccessKeyId"],
        aws_secret_access_key=c["SecretAccessKey"],
        aws_session_token=c["SessionToken"],
    )


class CloudReader(Reader):
    cloud = True


def verify_insights(db, ses, now):
    # Newly accepted messages may not be indexed yet. Recheck a known delivery.
    row = db.execute(
        """SELECT d.message_id FROM delivery AS d JOIN events AS e ON e.mid=d.message_id
           WHERE d.status='accepted' AND d.aid!='preview' AND e.event='DELIVERY'
             AND d.ts>=? ORDER BY d.ts DESC, d.message_id LIMIT 1""",
        (now - 14 * 86400,),
    ).fetchone()
    require(row, "no recent confirmed delivery to verify")
    items = ses.get_message_insights(MessageId=row[0])["Insights"]
    require(
        len(items) == 1 and any(event["Type"] == "DELIVERY" for event in items[0]["Events"]),
        "could not confirm SES delivery history",
    )


def run_job(mode):
    until = time.monotonic() + TURNS_BEGIN_WITHIN
    live = mode == "live"
    require(mode in {"stage", "verify", "canary", "live"}, "invalid phase")
    require(os.getenv("CLOUD_RUN_JOB") == "trusted-router-welcome", "not hosted job")
    require(not live or os.getenv("WELCOME_LIVE") == EXPERIMENT, "live switch off")
    if mode == "canary":
        require(os.getenv("WELCOME_LIVE") == "off", "canary requires live switch off")
        aws = session()
        ses = connect(aws)
        preflight(ses)
        reputation_gate(aws)
        mail = messages(True)[1]
        require(mail["Content"]["Simple"]["Subject"]["Data"].startswith("[TEST] "), "not test")
        mid = deliver(ses, "success@simulator.amazonses.com", mail)
        require(mid, "missing SES simulator acceptance")
        print(json.dumps({"mode": mode, "simulator_accepted": True, "sent": 0}))
        return
    store = LedgerStore("candidate" if mode == "stage" else "live")
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    store.load(db)
    run = validate(db)
    aws = session()
    ses = connect(aws)
    preflight(ses)
    reputation_gate(aws)
    now = int(time.time())
    with CloudReader() as reader:
        if not live:
            # Check real bounded signup reads, suppression access, SES event access
            # and CAS with an unchanged snapshot. No enrollments or sending.
            window = reader.recent(now - 2400, now - 600)
            recent = [
                r[0]
                for r in db.execute(
                    "SELECT ws FROM members WHERE ws IS NOT NULL ORDER BY signup DESC LIMIT 8"
                )
            ]
            accounts = list(reader.accounts(recent))
            require(accounts, "could not verify eligibility")
            eligible(ses, accounts[0].address, allow_new=True)
            verify_insights(db, ses, now)
            store.checkpoint(db)
            print(
                json.dumps(
                    dict(
                        mode=mode,
                        sent=0,
                        queue=len(window),
                        verified_accounts=len(accounts),
                        generation=store.generation,
                        **counts(db),
                    )
                )
            )
            return
        sent = tick(
            db, reader, ses, run, messages(False), now, checkpoint=store.checkpoint, until=until
        )
    store.checkpoint(db)
    refresh(db, ses, int(time.time()))
    with db:
        db.execute("INSERT OR REPLACE INTO heartbeat VALUES (1,?)", (int(time.time()),))
    store.checkpoint(db)
    print(json.dumps(dict(mode=mode, sent=sent, generation=store.generation, **counts(db))))


def report():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    store = LedgerStore("live")
    store.load(db)
    print(
        json.dumps(
            dict(
                generation=store.generation,
                **counts(db),
                completed=datetime.fromtimestamp(
                    db.execute("SELECT completed FROM heartbeat").fetchone()[0], UTC
                ).isoformat(),
                report=summary(db, int(time.time())),
            ),
            indent=2,
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["stage", "verify", "canary", "live", "report"])
    mode = parser.parse_args().mode
    def safe_error(exc_type, exc, tb):
        # SDK exceptions can include recipient addresses and request details.
        info = getattr(exc, "response", {})
        detail = info.get("Error", {}).get("Code") if isinstance(info, dict) else None
        denial = {}
        if detail in ("AccessDenied", "AccessDeniedException"):
            message = info["Error"].get("Message", "")
            denial["actions"] = re.findall(r"ses:[A-Za-z]+", message)
            denial["resources"] = re.findall(
                r"arn:aws:ses:us-east-1:330422590279:([a-z-]+)(?:/|$)", message
            )
            for label, suffix in {
                "domain": "identity/welcome.trustedrouter.com",
                "sender": "identity/joseph@welcome.trustedrouter.com",
                "list": "contact-list/trustedrouter-marketing",
                "config": "configuration-set/trustedrouter-welcome",
                "parent": "identity/trustedrouter.com",
            }.items():
                if ":" + suffix in message:
                    denial["target"] = label
        print(
            json.dumps(
                {
                    "mode": mode,
                    "error": exc_type.__name__,
                    "code": detail,
                    **denial,
                    "at": [f"{frame.name}:{frame.lineno}" for frame in traceback.extract_tb(tb)[-8:]],
                    "reason": str(exc) if type(exc) is RuntimeError else None,
                }
            ),
            file=sys.stderr,
        )

    sys.excepthook = safe_error
    if mode == "report":
        report()
    else:
        run_job(mode)
