"""Write or lift the disposable-email identity gate for named accounts.

The gate (``trusted_router.identity_gate``) keeps itself current from the
moment it ships: identity decisions, key creation and the console verification
page all sync it. Two cases need this script:

* accounts that already had keys when the gate shipped, whose workspaces have
  never been synced, and
* accounts whose domain was added to the disposable list later.

Each named account costs one user read by id (or the email index), one read
of its workspace memberships, and, with ``--apply``, one workspace write per
workspace whose gate changes. It never scans a table: there is no index of
accounts by email domain, so the operator names the accounts.

Dry run is the default; it prints what would change.

  uv run python scripts/sync_identity_gate.py --user-id USER_ID
  uv run python scripts/sync_identity_gate.py --users-file ids.txt --apply
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

os.environ.setdefault("TR_STORAGE_BACKEND", "spanner-clickhouse")
os.environ.setdefault("TR_GCP_PROJECT_ID", "quill-cloud-proxy")
os.environ.setdefault("TR_SPANNER_INSTANCE_ID", "trusted-router-nam6")
os.environ.setdefault("TR_SPANNER_DATABASE_ID", "trusted-router")

from trusted_router.config import Settings
from trusted_router.identity_gate import (
    identity_paused,
    identity_verification_required,
    sync_workspace_identity_gate,
)
from trusted_router.storage import create_store


def _targets(args: argparse.Namespace) -> list[str]:
    targets = list(args.user_id or []) + list(args.email or [])
    if args.users_file:
        for line in Path(args.users_file).read_text(encoding="utf-8").splitlines():
            if line.strip() and not line.lstrip().startswith("#"):
                targets.append(line.strip())
    return targets


def main(argv: list[str] | None = None, *, store: Any | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user-id", action="append", help="repeatable")
    parser.add_argument("--email", action="append", help="repeatable; read through the email index")
    parser.add_argument("--users-file", help="one user id or email per line")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    targets = _targets(args)
    if not targets:
        parser.error("name at least one account")

    active = create_store(Settings()) if store is None else store
    changed = 0
    for target in targets:
        user = active.find_user_by_email(target) if "@" in target else active.get_user(target)
        if user is None:
            print(json.dumps({"target": target, "outcome": "no_such_user"}))
            continue
        required = identity_verification_required(user)
        for workspace in active.list_workspaces_for_user(user.id):
            if workspace.owner_user_id != user.id:
                continue
            record: dict[str, Any] = {
                "user_id": user.id,
                "workspace_id": workspace.id,
                "required": required,
                "gated": identity_paused(workspace),
            }
            if workspace.federated_home:
                record["outcome"] = "federated_shadow_skipped"
            elif record["gated"] == required:
                record["outcome"] = "in_sync"
            elif not args.apply:
                record["outcome"] = "would_apply" if required else "would_lift"
            else:
                sync_workspace_identity_gate(active, workspace, user)
                changed += 1
                record["outcome"] = "applied" if required else "lifted"
            print(json.dumps(record, sort_keys=True))
    print(json.dumps({"mode": "apply" if args.apply else "dry_run", "changed": changed}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
