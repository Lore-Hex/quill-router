"""Interactive, one-time Gmail authorization. Never import this from the scheduler."""

import argparse
import json
import os
import time
from pathlib import Path
from tempfile import NamedTemporaryFile

from google_auth_oauthlib.flow import InstalledAppFlow

from worker import (
    GMAIL_SCOPE,
    REPLY_ERRORS,
    STATE,
    TEST_TO,
    day_two_mode,
    has_reply,
    ledger,
    locked,
    require,
    verify_reply_route,
)


def authorize(client_path, inbox):
    config = json.loads(client_path.read_text()).get("installed", {})
    require(
        config.get("auth_uri") == "https://accounts.google.com/o/oauth2/auth"
        and config.get("token_uri") == "https://oauth2.googleapis.com/token"
        and config.get("client_id", "").endswith(".apps.googleusercontent.com")
        and config.get("project_id") != "trustedrouter-youtube",
        "Use a dedicated Google Desktop app JSON for the reply reader",
    )
    flow = InstalledAppFlow.from_client_config(
        {"installed": config}, [GMAIL_SCOPE], autogenerate_code_verifier=True
    )
    creds = flow.run_local_server(
        host="127.0.0.1",
        port=0,
        prompt="consent",
        access_type="offline",
        login_hint=inbox,
        timeout_seconds=240,
        authorization_prompt_message="Approve the reply reader in your browser.",
        success_message="Return to the reply reader to check mailbox verification.",
    )
    granted = creds.granted_scopes if creds.granted_scopes is not None else creds.scopes
    require(set(granted or []) == {GMAIL_SCOPE} and creds.refresh_token, "unexpected Gmail grant")
    data = json.loads(creds.to_json())
    data["account"] = inbox
    data["scopes"] = [GMAIL_SCOPE]
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inbox", help="Primary Gmail address receiving replies@trustedrouter.com")
    parser.add_argument(
        "client", type=Path, help="Path to dedicated Google Desktop OAuth client JSON"
    )
    args = parser.parse_args()
    inbox = args.inbox.lower().strip()
    require(inbox.count("@") == 1 and not any(c.isspace() for c in inbox), "invalid inbox")
    dest = STATE / "reply-reader.json"
    with locked():
        db = ledger(STATE / "welcome.sqlite")
        require(day_two_mode(db) != "check-replies", "reply filtering already active")
        require(not dest.exists(), "reply reader already installed")
    # Never hold the campaign lock during login. Verify profile and search before
    # atomically installing any grant. Nothing sensitive is written to stdout.
    data = authorize(args.client, inbox)
    with NamedTemporaryFile(dir=STATE, mode="w", encoding="utf-8") as tmp:
        json.dump(data, tmp)
        tmp.flush()
        os.fsync(tmp.fileno())
        has_reply(TEST_TO, int(time.time()) - 86400, credential_file=tmp.name, inbox=inbox)
        with locked():
            require(day_two_mode(db) != "check-replies", "reply filtering already active")
            os.link(tmp.name, dest)
            try:
                verify_reply_route(db, int(time.time()))
            except REPLY_ERRORS:
                print("Reader connected. Waiting for preview reply. Day two:", day_two_mode(db))
            else:
                print("Verified the preview reply. Email 2 reply filtering is enabled.")


if __name__ == "__main__":
    try:
        main()
    except REPLY_ERRORS as exc:
        raise SystemExit(
            f"Connection not verified ({type(exc).__name__}). Check the account and Desktop OAuth app."
        ) from None
