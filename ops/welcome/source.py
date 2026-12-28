"""Only a bounded (kind, id) queue range and exact, low priority point reads."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from google.cloud.spanner_v1.services.spanner import SpannerClient
from google.oauth2 import service_account

from mailing import require

DB = "projects/quill-cloud-proxy/instances/trusted-router-nam6/databases/trusted-router"
KINDS = {
    "workspace": ("owner_user_id", "deleted", "federated_home"),
    "user": ("email", "created_at", "email_verified", "disabled", "suspended", "account_closed_at"),
    "email_user": ("user_id",),
    "email_block": (),
    "acquisition_attribution": (
        "signup_at",
        "milestones.first_successful_api_call",
        "first_purchase_at",
        "milestones.retained_api_usage_7d",
        "purchase_count",
    ),
}
OFF_LIMITS = {
    "trustedrouter.com",
    "nytex.com",
    "lorehex.co",
    "jperla.com",
    "nytokenexchange.com",
    "users.noreply.github.com",
    "simulator.amazonses.com",
    "example.com",
    "example.org",
    "example.net",
}


def stamp(s):
    if not s:
        return None
    at = datetime.fromisoformat(s)
    require(at.tzinfo is not None, "timezone required")
    return int(at.timestamp())


def iso(t):
    return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def valid(addr):
    return bool(
        len(addr) <= 254
        and ".." not in addr
        and re.fullmatch(r"[a-z0-9][a-z0-9._+'%-]{0,63}@[a-z0-9.-]+\.[a-z]{2,63}", addr)
        and not addr.split("@")[0].endswith(".")
        and addr.split("@")[1] not in OFF_LIMITS
        and not addr.endswith((".invalid", ".test", ".example", ".localhost"))
        and all(
            len(l) <= 63 and not l.startswith("-") and not l.endswith("-")
            for l in addr.split("@")[1].split(".")
        )
    )


@dataclass(frozen=True)
class Account:
    uid: str
    workspace: str
    address: str
    signup: int
    activated: int | None
    paid: int | None
    retained: int | None


class Reader:
    cloud = False

    def __enter__(self):
        if self.cloud:
            self.client = SpannerClient()
            self.session = self.client.create_session(
                request={"database": DB, "session": {"creator_role": "tr_welcome_reader"}},
                timeout=8,
                retry=None,
            ).name
            return self
        credentials = service_account.Credentials.from_service_account_file(
            Path.home() / ".config/gcloud/tr-ops-local.json",
            scopes=["https://www.googleapis.com/auth/spanner.data"],
        )
        self.client = SpannerClient(credentials=credentials)
        self.session = self.client.create_session(database=DB, timeout=8, retry=None).name
        return self

    def __exit__(self, *args):
        try:
            self.client.delete_session(name=self.session, timeout=8, retry=None)
        finally:
            self.client.transport.close()

    def read(self, sql, params, types):
        response = self.client.execute_sql(
            request={
                "session": self.session,
                "sql": sql,
                "params": params,
                "param_types": types,
                "transaction": {"single_use": {"read_only": {"strong": True}}},
                "request_options": {"priority": "PRIORITY_LOW", "request_tag": "tr_welcome_v1"},
            },
            timeout=8,
            retry=None,
        )
        return [list(r) for r in response.rows]

    def recent(self, since, until):
        # 10m tasks are inserted at signup; the old reminder sender stays disabled.
        # Range is on due_at#workspace_id#stage. Never advance past an incomplete page.
        start, stop = iso(since + 600) + "#", iso(until + 600) + "#"
        sql = """SELECT id,JSON_VALUE(body,'$.workspace_id'),JSON_VALUE(body,'$.stage')
            FROM tr_entities WHERE kind='activation_reminder' AND id>=@lo AND id<@hi
            ORDER BY id LIMIT 257"""
        if self.cloud:
            sql = """SELECT id, workspace_id, stage FROM tr_welcome_queue
                     WHERE id>=@lo AND id<@hi ORDER BY id LIMIT 257"""
        rows = self.read(
            sql,
            {"lo": start, "hi": stop},
            {k: {"code": "STRING"} for k in ["lo", "hi"]},
        )
        require(len(rows) <= 256, "queue window overflow; reprocess smaller interval")
        return [ws for key, ws, stage in rows if stage == "10m" and key.endswith("#" + ws + "#10m")]

    def points(self, kind, ids):
        ids = sorted(set(ids))
        fields = KINDS[kind]
        projection = "id" + "".join(f",JSON_VALUE(body,'$.{key}')" for key in fields)
        out = {}
        for i in range(0, len(ids), 32):
            params = {"ids": ids[i : i + 32]}
            types = {"ids": {"code": "ARRAY", "array_element_type": {"code": "STRING"}}}
            if self.cloud:
                require(
                    kind in ("workspace", "user", "acquisition_attribution"), "unsupported view"
                )
                columns = ",".join(f.split(".")[-1] for f in fields)
                sql = f"SELECT id,{columns} FROM tr_welcome_{kind} WHERE id IN UNNEST(@ids)"
            else:
                params["kind"] = kind
                types["kind"] = {"code": "STRING"}
                sql = (
                    f"SELECT {projection} FROM tr_entities WHERE kind=@kind AND id IN UNNEST(@ids)"
                )
            rows = self.read(sql, params, types)
            for key, *values in rows:
                out[key] = dict(zip(fields, values, strict=True))
        return out

    def blocked(self, address):
        return address in self.points("email_block", [address])

    def accounts(self, workspaces):
        homes = self.points("workspace", workspaces)
        owners = {
            ws: w["owner_user_id"]
            for ws, w in homes.items()
            if w["owner_user_id"] and w["deleted"] != "true" and not w["federated_home"]
        }
        users = self.points("user", owners.values())
        email = {
            uid: (u["email"] or "").strip().lower()
            for uid, u in users.items()
            if u["email_verified"] == "true"
            and u["disabled"] != "true"
            and u["suspended"] != "true"
            and not u["account_closed_at"]
        }
        email = {uid: e for uid, e in email.items() if valid(e)}
        eligible = {ws: uid for ws, uid in owners.items() if uid in email}
        # In production both checks are inside the user view. The cloud identity
        # cannot enumerate the email directory or the suppression table.
        if not self.cloud:
            addresses = self.points("email_user", email.values())
            blocks = self.points("email_block", email.values())
            eligible = {
                ws: uid
                for ws, uid in eligible.items()
                if email[uid] not in blocks and addresses.get(email[uid], {}).get("user_id") == uid
            }
        for ws, record in self.points("acquisition_attribution", eligible).items():
            uid = eligible[ws]
            signup = stamp(record["signup_at"])
            created = stamp(users[uid]["created_at"])
            if not created or not signup or not 0 <= signup - created <= 600:
                continue
            paid = stamp(record["first_purchase_at"])
            if int(record["purchase_count"] or "0") and not paid:
                continue
            yield Account(
                uid,
                ws,
                email[uid],
                signup,
                stamp(record["milestones.first_successful_api_call"]),
                paid,
                stamp(record["milestones.retained_api_usage_7d"]),
            )
