"""One-way handoff. No invocation of this tool sends email."""

import argparse
import hashlib
import sqlite3
import time

from worker import STATE, digest, ledger, locked, messages, require


def rollout(db, since):
    with db:
        run = db.execute("SELECT * FROM run WHERE id=1").fetchone()
        require(run and run["allow_new"] and run["digest"] == digest(messages(False)), "run drift")
        require(run["cursor"] <= since, "cannot reassign enrolled users")
        db.execute("INSERT INTO rollout VALUES(1,?)", (since,))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["all-new", "stage", "retire", "transfer", "verify"])
    action = parser.parse_args().action
    with locked():
        require((STATE / "welcome.sqlite").is_file(), "missing original database")
        stopped = STATE / "retired"
        db = ledger(STATE / "welcome.sqlite")
        if action == "all-new":
            require(not stopped.exists(), "already retired")
            rollout(db, int(time.time()) + 1)
            print(
                "All eligible signups from", db.execute("SELECT since FROM rollout").fetchone()[0]
            )
            return
        from cloud import LedgerStore, counts, validate

        validate(db)
        before = counts(db)
        print("local", before)
        if action == "retire":
            with stopped.open("x") as marker:
                marker.write("Cloud handoff started. Do not restart or replay.\n")
            return
        key = "candidate" if action == "stage" else "live"
        require(stopped.exists() == (key == "live"), "wrong migration phase")
        store = LedgerStore(key)
        if action != "verify":
            store.checkpoint(db)  # creation only; never overwrite a running ledger
        other = sqlite3.connect(":memory:")
        other.row_factory = sqlite3.Row
        store.load(other)
        validate(other)
        require(
            hashlib.sha256(db.serialize()).digest() == hashlib.sha256(other.serialize()).digest(),
            "remote data does not exactly match frozen local ledger",
        )
        print(key, "byte-for-byte verified", store.generation, counts(other))


if __name__ == "__main__":
    main()
