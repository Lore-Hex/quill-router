"""Execute scripts/deploy/migrate_typed_counters.sh with strict gcloud and sleep stubs."""

from __future__ import annotations

import inspect
import json
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from copy import deepcopy
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from tests.conformance import spanner_ddl
from tests.patience import HANG

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/deploy/migrate_typed_counters.sh"
PROJECT = "test-project"
INSTANCE = "test-instance"
DATABASE = "test-database"

_TOKEN = re.compile(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|`[^`]*`|\w+|[^\w\s]")
KEYWORDS = frozenset(
    "ADD ALL ALTER AND ARRAY AS BOOL BYTES CHECK COALESCE COLUMN CONCAT CONSTRAINT CREATE DEFAULT "
    "DESC FALSE FARM_FINGERPRINT IF IN INDEX INT64 IS KEY MAX MOD NOT NULL NULL_FILTERED ON "
    "OPTIONS OR PRIMARY SET STORED STORING STRING TABLE TIMESTAMP TRUE UNIQUE".split()
)


def _words(text: str) -> str:
    """A statement's words, however it is laid out. GoogleSQL's own are read in
    any letter case; names and quoted literals stay as written."""
    out: list[str] = []
    for token in _TOKEN.findall(text):
        if token[0] in "'\"`":
            out.append(token)
        elif token.upper() in KEYWORDS:
            out.append(token.upper())
        else:
            out.append(token)
    return " ".join(out)


EXPECTED_OPEN_SHARD_COL = (
    "open_shard INT64 AS (IF(settled, NULL, MOD(MOD(FARM_FINGERPRINT(reservation_id), 16) + 16, 16)))"
)
EXPECTED_OPEN_EXPIRES_AT_COL = (
    "open_expires_at TIMESTAMP AS (IF(settled, NULL, COALESCE(expires_at, TIMESTAMP '9999-12-31T23:59:59.999999999Z')))"
)
EXPECTED_TABLE_DDL = _words(
    "CREATE TABLE tr_reservation ( "
    "reservation_id STRING(64) NOT NULL, "
    "workspace_id STRING(64), "
    "key_hash STRING(64), "
    "ws_shard INT64, "
    "credit_shard INT64 NOT NULL DEFAULT (0), "
    "key_shard INT64, "
    "credit_reserved_micro INT64, "
    "key_reserved_micro INT64, "
    "actual_micro INT64, "
    "hold_usage_type STRING(16), "
    "settled_usage_type STRING(16), "
    "authorization_id STRING(64), "
    "settled BOOL NOT NULL DEFAULT (false), "
    "idempotency_scope STRING(256), "
    "idempotency_fingerprint STRING(64), "
    "created_at TIMESTAMP OPTIONS (allow_commit_timestamp=true), "
    "expires_at TIMESTAMP, "
    "terminal_at TIMESTAMP, "
    f"{EXPECTED_OPEN_SHARD_COL}, "
    f"{EXPECTED_OPEN_EXPIRES_AT_COL}, "
    ") PRIMARY KEY (reservation_id)"
)
EXPECTED_OPEN_SHARD_DDL = _words(f"ALTER TABLE tr_reservation ADD COLUMN {EXPECTED_OPEN_SHARD_COL}")
EXPECTED_OPEN_EXPIRES_AT_DDL = _words(f"ALTER TABLE tr_reservation ADD COLUMN {EXPECTED_OPEN_EXPIRES_AT_COL}")
EXPECTED_IDEMP_INDEX_DDL = _words(
    "CREATE UNIQUE NULL_FILTERED INDEX tr_reservation_by_idemp ON tr_reservation (idempotency_scope)"
)
EXPECTED_EXPIRY_INDEX_DDL = _words(
    "CREATE INDEX tr_reservation_by_expiry ON tr_reservation (settled, expires_at)"
)
EXPECTED_AUTH_INDEX_DDL = _words(
    "CREATE NULL_FILTERED INDEX tr_reservation_by_authorization ON tr_reservation (authorization_id)"
)
EXPECTED_TERMINAL_AT_DDL = _words("ALTER TABLE tr_reservation ADD COLUMN terminal_at TIMESTAMP")
EXPECTED_TERMINAL_INDEX_DDL = _words(
    "CREATE NULL_FILTERED INDEX tr_reservation_by_terminal ON tr_reservation (settled, terminal_at) "
    "STORING (hold_usage_type, actual_micro, credit_reserved_micro)"
)
EXPECTED_OPEN_INDEX_DDL = _words(
    "CREATE NULL_FILTERED INDEX tr_reservation_open_by_expiry ON tr_reservation (open_shard, open_expires_at)"
)
EXPECTED_CREDIT_SHARD_DDL = _words("ALTER TABLE tr_reservation ADD COLUMN credit_shard INT64 DEFAULT (0)")

PRE_EXISTING_RESERVATION_COLUMNS = [
    "reservation_id", "workspace_id", "key_hash", "ws_shard", "credit_shard", "key_shard",
    "credit_reserved_micro", "key_reserved_micro", "actual_micro", "hold_usage_type",
    "settled_usage_type", "authorization_id", "settled", "idempotency_scope",
    "idempotency_fingerprint", "created_at", "expires_at", "terminal_at",
]

OLD_RESERVATION_INDEXES = [
    "tr_reservation_by_idemp",
    "tr_reservation_by_expiry",
    "tr_reservation_by_authorization",
    "tr_reservation_by_terminal",
]


def _command_and_flags(argv: list[str]) -> tuple[list[str], dict[str, str]]:
    """The words of a gcloud command, and each flag once with its value, which
    stands after `=` or as the next word, wherever gcloud takes it."""
    command, flags, rest = [], {}, iter(argv)
    for arg in rest:
        name, equals, value = arg.partition("=")
        if not arg.startswith("--"):
            command.append(arg)
            continue
        if name in flags:
            raise ValueError(f"{name} twice")
        flags[name] = value if equals else next(rest, "")
    return command, flags


# Strict stateful stand-in for gcloud: records every complete argument vector,
# refuses unknown commands, flags, formats, queries or statements (exit 4),
# enforces Spanner table/column/index preconditions, and answers from $FAKE_STATE/db.json.
_FAKE_GCLOUD = r"""
import json, os, re, sys
from pathlib import Path

state_dir = Path(os.environ["FAKE_STATE"])
project, instance, database = (os.environ[name] for name in ("FAKE_PROJECT", "FAKE_INSTANCE", "FAKE_DATABASE"))
with (state_dir / "argvs.bin").open("ab") as log:
    log.write("".join(f"{one}\0" for one in sys.argv[1:]).encode() + b"\x1e")


def refuse(why):
    print(f"fake gcloud refuses: {why}", file=sys.stderr)
    sys.exit(4)


def fail(what):
    print(f"ERROR: {what} failed", file=sys.stderr)
    sys.exit(1)


def load_db():
    return json.loads((state_dir / "db.json").read_text(encoding="utf-8"))


def save_db(db):
    (state_dir / "db.json").write_text(json.dumps(db), encoding="utf-8")


def split_top_level(body):
    items, start, depth, quote = [], 0, 0, ""
    i = 0
    while i < len(body):
        ch = body[i]
        if quote:
            if ch == "\\" and quote != "'":
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch in ("'", '"', "`"):
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            items.append(body[start:i].strip())
            start = i + 1
        i += 1
    tail = body[start:].strip()
    if tail:
        items.append(tail)
    return items


def parse_create_table(ddl):
    m = re.match(r"CREATE\s+TABLE\s+(\w+)\s*\(", ddl, flags=re.I)
    if not m:
        return None
    table = m.group(1)
    open_pos = m.end() - 1
    depth, quote, i, close_pos = 0, "", open_pos, -1
    while i < len(ddl):
        ch = ddl[i]
        if quote:
            if ch == quote:
                quote = ""
        elif ch in ("'", '"', "`"):
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                close_pos = i
                break
        i += 1
    if close_pos < 0:
        refuse(f"unclosed CREATE TABLE: {ddl}")
    tail = ddl[close_pos + 1:].strip()
    if not re.match(r"PRIMARY\s+KEY\s*\(", tail, flags=re.I):
        refuse(f"missing PRIMARY KEY: {ddl}")
    cols, commit_ts = [], []
    for item in split_top_level(ddl[open_pos + 1:close_pos]):
        if not item or re.match(r"(?:CONSTRAINT|PRIMARY\s+KEY)\b", item, flags=re.I):
            continue
        col = item.split()[0]
        cols.append(col)
        if re.search(r"allow_commit_timestamp\s*=\s*true", item, flags=re.I):
            commit_ts.append([table, col])
    return table, cols, commit_ts


try:
    command, flags = _command_and_flags(sys.argv[1:])
except ValueError as error:
    refuse(error)
if flags.pop("--project", None) != project:
    refuse("the project")
if command[:2] != ["spanner", "databases"] or command[-1] != database or flags.pop("--instance", None) != instance:
    refuse(f"{command} {flags}")

db = load_db()

if command[2:-1] == ["execute-sql"]:
    fmt = flags.get("--format")
    if flags.keys() != {"--sql", "--format"} or fmt not in {"value(rows[0])", "json"}:
        refuse(flags)
    sql = flags["--sql"]
    words = " ".join(one if one[0] == "'" else one.upper() for one in re.findall(r"'[^']*'|\w+|[^\w\s]", sql))

    if fmt == "json":
        batch = re.fullmatch(
            r"SELECT C \. TABLE_NAME , C \. COLUMN_NAME FROM INFORMATION_SCHEMA \. COLUMNS AS C "
            r"JOIN INFORMATION_SCHEMA \. TABLES AS T USING \( TABLE_CATALOG , TABLE_SCHEMA , TABLE_NAME \) "
            r"WHERE C \. TABLE_SCHEMA = '' AND C \. TABLE_NAME IN \( ([^)]+) \) "
            r"AND T \. TABLE_TYPE = 'BASE TABLE' AND T \. SPANNER_STATE = 'COMMITTED' "
            r"AND C \. SPANNER_STATE = 'COMMITTED'",
            words,
        )
        if not batch:
            refuse(words)
        requested = re.findall(r"'([^']+)'", batch[1])
        rows = [[t, c] for t in requested if t in db["tables"] for c in db["tables"][t]]
        print(json.dumps({"rows": rows}))
        sys.exit()

    # "fails" or "says" what (perhaps nothing), then the query's name.
    how, _, rest = os.environ["FAKE_FAIL_QUERY"].partition(" ")
    said, _, fail_query = rest.rpartition(" ")

    def counted(target, count):
        if fail_query == target:
            (state_dir / "failed_query").touch()
            print(said, end="\n" if said else "")
            if how == "fails":
                fail(f"{target} query")
            sys.exit()
        print(int(count))
        sys.exit()

    m_table = re.fullmatch(r"SELECT COUNT \( \* \) FROM INFORMATION_SCHEMA \. TABLES WHERE TABLE_NAME = '(\w+)'", words)
    if m_table:
        counted(f"table:{m_table[1]}", m_table[1] in db["tables"])

    m_col = re.fullmatch(
        r"SELECT COUNT \( \* \) FROM INFORMATION_SCHEMA \. COLUMNS WHERE TABLE_NAME = '(\w+)' AND COLUMN_NAME = '(\w+)'",
        words,
    )
    if m_col:
        counted(f"column:{m_col[1]}.{m_col[2]}", m_col[2] in db["tables"].get(m_col[1], []))

    m_opt = re.fullmatch(
        r"SELECT COUNT \( \* \) FROM INFORMATION_SCHEMA \. COLUMN_OPTIONS WHERE TABLE_NAME = '(\w+)' "
        r"AND COLUMN_NAME = '(\w+)' AND OPTION_NAME = 'allow_commit_timestamp' AND OPTION_VALUE = 'TRUE'",
        words,
    )
    if m_opt:
        counted(f"option:{m_opt[1]}.{m_opt[2]}", [m_opt[1], m_opt[2]] in db["commit_ts"])

    m_idx = re.fullmatch(r"SELECT COUNT \( \* \) FROM INFORMATION_SCHEMA \. INDEXES WHERE INDEX_NAME = '(\w+)'", words)
    if m_idx:
        counted(f"index:{m_idx[1]}", m_idx[1] in db["indexes"])

    m_col_state = re.fullmatch(
        r"SELECT SPANNER_STATE FROM INFORMATION_SCHEMA \. COLUMNS WHERE TABLE_NAME = '(\w+)' AND COLUMN_NAME = '(\w+)'",
        words,
    )
    if m_col_state:
        polled = f"{m_col_state[1]}.{m_col_state[2]}"
        db["state_polls"][polled] = db["state_polls"].get(polled, 0) + 1
        save_db(db)
        if fail_query == f"state:{polled}":
            print(said, end="\n" if said else "")
            fail(f"state query for {polled}")
        if polled in db["fail_state_once"]:
            db["fail_state_once"].remove(polled)
            save_db(db)
            fail(f"state query for {polled}, once")
        if m_col_state[2] in db["tables"].get(m_col_state[1], []):
            print("COMMITTED")
        sys.exit()

    m_idx_state = re.fullmatch(
        r"SELECT INDEX_STATE FROM INFORMATION_SCHEMA \. INDEXES WHERE INDEX_NAME = '(\w+)'",
        words,
    )
    if m_idx_state:
        idx = m_idx_state[1]
        db["state_polls"][idx] = db["state_polls"].get(idx, 0) + 1
        save_db(db)
        if fail_query == f"state:{idx}":
            print(said, end="\n" if said else "")
            fail(f"state query for {idx}")
        if idx in db["fail_state_once"]:
            db["fail_state_once"].remove(idx)
            save_db(db)
            fail(f"state query for {idx}, once")
        if idx not in db["indexes"]:
            sys.exit()
        left = db["not_ready_polls"].get(idx, 0)
        if left == 0:
            print("READ_WRITE")
        else:
            if left != "always":
                db["not_ready_polls"][idx] = int(left) - 1
                save_db(db)
            not_ready = os.environ["FAKE_NOT_READY"]
            print(not_ready, end="\n" if not_ready else "")
        sys.exit()

    refuse(words)

if command[2:-1] != ["ddl", "update"] or flags.keys() != {"--ddl"}:
    refuse(f"{command} {flags}")
if (state_dir / "failed_query").exists():
    (state_dir / "ddl_after_a_failed_query").touch()

ddl = " ".join(flags["--ddl"].split())
fail_ddl = os.environ["FAKE_FAIL_DDL"]

created_table = parse_create_table(ddl)
if created_table is not None:
    table, cols, commit_ts = created_table
    key = f"create_table:{table}"
    if fail_ddl == key:
        fail(key)
    if table in db["tables"]:
        refuse(f"duplicate table {table}")
    db["tables"][table] = cols
    for pair in commit_ts:
        if pair not in db["commit_ts"]:
            db["commit_ts"].append(pair)
    save_db(db)
    sys.exit()

m_add = re.match(r"ALTER\s+TABLE\s+(\w+)\s+ADD\s+COLUMN\s+(\w+)\s+(.+)$", ddl, flags=re.I)
if m_add:
    table, col = m_add[1], m_add[2]
    key = f"add_column:{table}.{col}"
    if fail_ddl == key:
        fail(key)
    if table not in db["tables"] or col in db["tables"][table]:
        refuse(f"cannot add {table}.{col}")
    db["tables"][table].append(col)
    save_db(db)
    sys.exit()

m_alt_opt = re.match(
    r"ALTER\s+TABLE\s+(\w+)\s+ALTER\s+COLUMN\s+(\w+)\s+SET\s+OPTIONS\s*\(\s*allow_commit_timestamp\s*=\s*true\s*\)$",
    ddl,
    flags=re.I,
)
if m_alt_opt:
    table, col = m_alt_opt[1], m_alt_opt[2]
    key = f"alter_option:{table}.{col}"
    if fail_ddl == key:
        fail(key)
    if table not in db["tables"] or col not in db["tables"][table]:
        refuse(f"cannot alter option {table}.{col}")
    if [table, col] not in db["commit_ts"]:
        db["commit_ts"].append([table, col])
    save_db(db)
    sys.exit()

m_cidx = re.match(
    r"CREATE\s+(?:UNIQUE\s+)?(?:NULL_FILTERED\s+)?INDEX\s+(\w+)\s+ON\s+(\w+)\s*\(([^)]+)\)(?:\s+STORING\s*\(([^)]+)\))?$",
    ddl,
    flags=re.I,
)
if m_cidx:
    idx, table, key_cols_raw, store_cols_raw = m_cidx[1], m_cidx[2], m_cidx[3], m_cidx[4]
    key = f"create_index:{idx}"
    if fail_ddl == key:
        fail(key)
    if table not in db["tables"] or idx in db["indexes"]:
        refuse(f"cannot create index {idx} on {table}")
    referenced = [part.strip().split()[0] for part in key_cols_raw.split(",") if part.strip()]
    if store_cols_raw:
        referenced += [part.strip().split()[0] for part in store_cols_raw.split(",") if part.strip()]
    missing = [col for col in referenced if col not in db["tables"][table]]
    if missing:
        refuse(f"index {idx} references missing columns {missing} on {table}")
    db["indexes"].append(idx)
    if idx in db["backfill_on_create"]:
        db["not_ready_polls"][idx] = db["backfill_on_create"][idx]
    save_db(db)
    sys.exit()

refuse(ddl)
"""

_PATIENT_PYTHON = """import runpy
import subprocess
import sys

run = subprocess.run
subprocess.run = lambda *args, timeout, **given: run(*args, **given)
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""

_FAKE_SLEEP = """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "${FAKE_STATE:?}/sleeps.log"
"""


@dataclass
class MigrationRun:
    returncode: int
    stdout: str
    stderr: str
    argvs: list[list[str]]
    sleeps: list[str]
    state_polls: dict[str, int]
    ddl_after_a_failed_query: bool
    state_dir: Path

    @property
    def ddl_statements(self) -> list[str]:
        calls = [_command_and_flags(argv) for argv in self.argvs]
        return [
            _words(flags["--ddl"])
            for command, flags in calls
            if command[:4] == ["spanner", "databases", "ddl", "update"]
        ]


def _parse_argvs(path: Path) -> list[list[str]]:
    if not path.is_file():
        return []
    raw = path.read_bytes()
    records: list[list[str]] = []
    for chunk in raw.split(b"\x1e"):
        if not chunk:
            continue
        tokens = [token.decode("utf-8") for token in chunk.split(b"\x00")[:-1]]
        records.append(tokens)
    return records


def _fake_gcloud(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (tmp_path / "gcloud.py").write_text(inspect.getsource(_command_and_flags) + _FAKE_GCLOUD, encoding="utf-8")
    gcloud = bin_dir / "gcloud"
    gcloud.write_text(
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -IS {shlex.quote(str(tmp_path / 'gcloud.py'))} \"$@\"\n",
        encoding="utf-8",
    )
    gcloud.chmod(0o755)
    return gcloud


@cache
def _other_objects() -> dict[str, Any]:
    """What the script itself makes of nothing beside tr_reservation, so that a
    change to another table is no matter of these tests."""
    with tempfile.TemporaryDirectory() as folder:
        run = _run_migration(Path(folder), db=_db_state(empty_all=True))
        assert run.returncode == 0, run.stderr
        made = json.loads((run.state_dir / "db.json").read_text(encoding="utf-8"))
    return {
        "tables": {table: cols for table, cols in made["tables"].items() if table != "tr_reservation"},
        "commit_ts": [pair for pair in made["commit_ts"] if pair[0] != "tr_reservation"],
        "indexes": [index for index in made["indexes"] if not index.startswith("tr_reservation_")],
    }


def _db_state(
    *,
    empty_all: bool = False,
    reservation_columns: list[str] | None = None,
    reservation_indexes: list[str] | None = None,
    not_ready_polls: dict[str, int | str] | None = None,
    backfill_on_create: dict[str, int | str] | None = None,
) -> dict[str, Any]:
    db = (
        {"tables": {}, "commit_ts": [], "indexes": []}
        if empty_all
        else deepcopy(_other_objects())
    )
    if reservation_columns is not None:
        db["tables"]["tr_reservation"] = list(reservation_columns)
    if reservation_indexes is not None:
        db["indexes"].extend(reservation_indexes)
    db["not_ready_polls"] = dict(not_ready_polls or {})
    db["backfill_on_create"] = dict(backfill_on_create or {})
    db["fail_state_once"] = []
    db["state_polls"] = {}
    return db


def _run_migration(
    tmp_path: Path,
    *,
    db: dict[str, Any] | None = None,
    state_dir: Path | None = None,
    batch_checks: bool = False,
    not_ready: str = "WRITE_ONLY",
    fail_query: str = "",
    fail_ddl: str = "",
) -> MigrationRun:
    bin_dir = _fake_gcloud(tmp_path).parent
    sleep_bin = bin_dir / "sleep"
    sleep_bin.write_text(_FAKE_SLEEP, encoding="utf-8")
    sleep_bin.chmod(0o755)
    # The script's own helper, with no limit of real time on its question.
    (tmp_path / "python3.py").write_text(_PATIENT_PYTHON, encoding="utf-8")
    py3 = bin_dir / "python3"
    py3.write_text(
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -IS {shlex.quote(str(tmp_path / 'python3.py'))} \"$@\"\n",
        encoding="utf-8",
    )
    py3.chmod(0o755)

    state = state_dir or (tmp_path / "state")
    state.mkdir(exist_ok=True)
    for log_name in ("argvs.bin", "sleeps.log", "failed_query", "ddl_after_a_failed_query"):
        (state / log_name).unlink(missing_ok=True)
    db_file = state / "db.json"
    if db is not None:
        db_file.write_text(json.dumps(db), encoding="utf-8")
    else:
        existing = json.loads(db_file.read_text(encoding="utf-8"))
        existing["state_polls"] = {}
        db_file.write_text(json.dumps(existing), encoding="utf-8")

    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "GCP_PROJECT_ID": PROJECT,
        "SPANNER_INSTANCE_ID": INSTANCE,
        "SPANNER_DATABASE_ID": DATABASE,
        "FAKE_STATE": str(state),
        "FAKE_PROJECT": PROJECT,
        "FAKE_INSTANCE": INSTANCE,
        "FAKE_DATABASE": DATABASE,
        "FAKE_FAIL_QUERY": fail_query,
        "FAKE_FAIL_DDL": fail_ddl,
        "FAKE_NOT_READY": not_ready,
        **({"TR_BATCH_SCHEMA_CHECKS": "true"} if batch_checks else {}),
    }
    bash = shutil.which("bash") or "/bin/bash"
    completed = subprocess.run(  # noqa: S603 - fixed repository script with local stubs
        [bash, str(SCRIPT)],
        cwd=ROOT,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=HANG,
        check=False,
    )
    sleep_path = state / "sleeps.log"
    sleeps = sleep_path.read_text(encoding="utf-8").splitlines() if sleep_path.is_file() else []
    saved = json.loads(db_file.read_text(encoding="utf-8"))
    return MigrationRun(
        returncode=completed.returncode,
        stdout=completed.stdout,
        stderr=completed.stderr,
        argvs=_parse_argvs(state / "argvs.bin"),
        sleeps=sleeps,
        state_polls=dict(saved.get("state_polls", {})),
        ddl_after_a_failed_query=(state / "ddl_after_a_failed_query").exists(),
        state_dir=state,
    )


def _statements(sql: str) -> list[str]:
    pieces = re.compile(r"""('[^']*'|"[^"]*"|`[^`]*`)|--[^\r\n]*|#[^\r\n]*|/\*.*?\*/|;""", flags=re.S)
    code = pieces.sub(lambda found: found[1] or ("\0" if found[0] == ";" else " "), sql)
    return [_words(one) for one in code.split("\0") if one.strip()]


def test_the_go_tests_schema_and_conformance_ddl_match_reservation_statements() -> None:
    """spanner_ddl.py and fastpath.sql match the exact tr_reservation table,
    computed columns, and indexes that migrate_typed_counters.sh makes."""
    of_reservation = re.compile(r"(?:(?:CREATE|ALTER|DROP) (?:\w+ )*?|.*? ON )tr_reservation\b", flags=re.I)
    made = [one for one in map(_words, spanner_ddl.DDL) if of_reservation.match(one)]
    policy = _words("ALTER TABLE tr_reservation ADD ROW DELETION POLICY (OLDER_THAN(terminal_at, INTERVAL 30 DAY))")
    assert made == [
        EXPECTED_TABLE_DDL,
        EXPECTED_IDEMP_INDEX_DDL,
        EXPECTED_EXPIRY_INDEX_DDL,
        EXPECTED_AUTH_INDEX_DDL,
        EXPECTED_TERMINAL_INDEX_DDL,
        EXPECTED_OPEN_INDEX_DDL,
        policy,
    ]
    there = _statements((ROOT / "fastpath/schema/fastpath.sql").read_text(encoding="utf-8"))
    assert [one for one in there if of_reservation.match(one)] == [
        EXPECTED_TABLE_DDL,
        EXPECTED_EXPIRY_INDEX_DDL,
        EXPECTED_IDEMP_INDEX_DDL,
        EXPECTED_AUTH_INDEX_DDL,
        EXPECTED_OPEN_INDEX_DDL,
    ]
    assert f" {_words(EXPECTED_OPEN_SHARD_COL)} , " in EXPECTED_TABLE_DDL
    assert f" {_words(EXPECTED_OPEN_EXPIRES_AT_COL)} , " in EXPECTED_TABLE_DDL


@pytest.mark.parametrize(
    "change",
    [
        "as it is",
        "an unknown flag",
        "a flag twice",
        "no --ddl",
        "no --instance",
        "another database",
        "index before column",
    ],
)
def test_the_fake_refuses_bad_commands_and_missing_prerequisites(tmp_path: Path, change: str) -> None:
    ddl = "--ddl=CREATE NULL_FILTERED INDEX tr_reservation_open_by_expiry ON tr_reservation (open_shard, open_expires_at)"
    where = f"--instance={INSTANCE}"
    words = ["spanner", "databases", "ddl", "update", DATABASE, where, "--project", PROJECT, ddl]
    state = tmp_path / "state"
    state.mkdir()
    cols = list(PRE_EXISTING_RESERVATION_COLUMNS)
    if change != "index before column":
        cols += ["open_shard", "open_expires_at"]
    (state / "db.json").write_text(json.dumps(_db_state(reservation_columns=cols)), encoding="utf-8")
    changed = {
        "as it is": words,
        "an unknown flag": [*words, "--async=1"],
        "a flag twice": [*words, where],
        "no --ddl": words[:-1],
        "no --instance": [w for w in words if w != where],
        "another database": ["other" if w == DATABASE else w for w in words],
        "index before column": words,
    }[change]
    done = subprocess.run(  # noqa: S603 - local stub
        [str(_fake_gcloud(tmp_path)), *changed],
        env={
            "PATH": "/usr/bin:/bin",
            "FAKE_STATE": str(state),
            "FAKE_PROJECT": PROJECT,
            "FAKE_INSTANCE": INSTANCE,
            "FAKE_DATABASE": DATABASE,
            "FAKE_FAIL_DDL": "",
            "FAKE_FAIL_QUERY": "",
            "FAKE_NOT_READY": "WRITE_ONLY",
        },
        capture_output=True,
        text=True,
        timeout=HANG,
        check=False,
    )
    saved = json.loads((state / "db.json").read_text(encoding="utf-8"))
    created = "tr_reservation_open_by_expiry" in saved["indexes"]
    assert (done.returncode, created) == ((0, True) if change == "as it is" else (4, False)), done


def test_nothing_there_creates_fresh_tables_with_computed_columns_and_indexes(tmp_path: Path) -> None:
    run = _run_migration(tmp_path, db=_db_state(empty_all=True))
    assert run.returncode == 0, run.stderr
    of_reservation = re.compile(r"(?:(?:CREATE|ALTER|DROP) (?:\w+ )*?|.*? ON )tr_reservation\b", flags=re.I)
    reservation_ddls = [stmt for stmt in run.ddl_statements if of_reservation.match(stmt)]
    assert reservation_ddls == [
        EXPECTED_TABLE_DDL,
        EXPECTED_IDEMP_INDEX_DDL,
        EXPECTED_EXPIRY_INDEX_DDL,
        EXPECTED_AUTH_INDEX_DDL,
        EXPECTED_TERMINAL_INDEX_DDL,
        EXPECTED_OPEN_INDEX_DDL,
    ]
    assert run.state_polls["tr_reservation_open_by_expiry"] == 1
    assert run.sleeps == []
    spanner_calls = [
        (command, flags) for command, flags in map(_command_and_flags, run.argvs) if command[0] == "spanner"
    ]
    assert spanner_calls
    for command, flags in spanner_calls:
        assert command[-1] == DATABASE and (flags["--project"], flags["--instance"]) == (PROJECT, INSTANCE)


def test_nothing_of_reservation_there_creates_table_and_all_five_indexes(tmp_path: Path) -> None:
    run = _run_migration(tmp_path, db=_db_state())
    assert run.returncode == 0, run.stderr
    assert run.ddl_statements == [
        EXPECTED_TABLE_DDL,
        EXPECTED_IDEMP_INDEX_DDL,
        EXPECTED_EXPIRY_INDEX_DDL,
        EXPECTED_AUTH_INDEX_DDL,
        EXPECTED_TERMINAL_INDEX_DDL,
        EXPECTED_OPEN_INDEX_DDL,
    ]
    assert run.state_polls["tr_reservation_open_by_expiry"] == 1
    assert run.sleeps == []


@pytest.mark.parametrize("batch_checks", [False, True], ids=["direct", "batched"])
def test_table_alone_adds_both_columns_then_index_in_order(tmp_path: Path, batch_checks: bool) -> None:
    db = _db_state(
        reservation_columns=PRE_EXISTING_RESERVATION_COLUMNS,
        reservation_indexes=OLD_RESERVATION_INDEXES,
    )
    run = _run_migration(tmp_path, db=db, batch_checks=batch_checks)
    assert run.returncode == 0, run.stderr
    assert run.ddl_statements == [
        EXPECTED_OPEN_SHARD_DDL,
        EXPECTED_OPEN_EXPIRES_AT_DDL,
        EXPECTED_OPEN_INDEX_DDL,
    ]
    assert run.state_polls["tr_reservation_open_by_expiry"] == 1
    assert run.sleeps == []


def test_minimal_table_alone_without_old_indexes_adds_missing_columns_and_indexes(tmp_path: Path) -> None:
    minimal_cols = [c for c in PRE_EXISTING_RESERVATION_COLUMNS if c not in {"terminal_at", "credit_shard"}]
    run = _run_migration(tmp_path, db=_db_state(reservation_columns=minimal_cols, reservation_indexes=[]))
    assert run.returncode == 0, run.stderr
    assert run.ddl_statements == [
        EXPECTED_IDEMP_INDEX_DDL,
        EXPECTED_EXPIRY_INDEX_DDL,
        EXPECTED_AUTH_INDEX_DDL,
        EXPECTED_TERMINAL_AT_DDL,
        EXPECTED_TERMINAL_INDEX_DDL,
        EXPECTED_OPEN_SHARD_DDL,
        EXPECTED_OPEN_EXPIRES_AT_DDL,
        EXPECTED_OPEN_INDEX_DDL,
        EXPECTED_CREDIT_SHARD_DDL,
    ]
    assert run.state_polls["tr_reservation_open_by_expiry"] == 1
    assert run.sleeps == []


@pytest.mark.parametrize(
    ("present_col", "expected_ddls"),
    [
        ("open_shard", [EXPECTED_OPEN_EXPIRES_AT_DDL, EXPECTED_OPEN_INDEX_DDL]),
        ("open_expires_at", [EXPECTED_OPEN_SHARD_DDL, EXPECTED_OPEN_INDEX_DDL]),
    ],
    ids=["has-open_shard", "has-open_expires_at"],
)
def test_table_and_one_column_adds_missing_column_then_index(
    tmp_path: Path, present_col: str, expected_ddls: list[str],
) -> None:
    db = _db_state(
        reservation_columns=[*PRE_EXISTING_RESERVATION_COLUMNS, present_col],
        reservation_indexes=OLD_RESERVATION_INDEXES,
    )
    run = _run_migration(tmp_path, db=db)
    assert run.returncode == 0, run.stderr
    assert run.ddl_statements == expected_ddls
    assert run.state_polls["tr_reservation_open_by_expiry"] == 1
    assert run.sleeps == []


def test_both_columns_present_adds_only_new_index_and_waits(tmp_path: Path) -> None:
    db = _db_state(
        reservation_columns=[*PRE_EXISTING_RESERVATION_COLUMNS, "open_shard", "open_expires_at"],
        reservation_indexes=OLD_RESERVATION_INDEXES,
    )
    run = _run_migration(tmp_path, db=db)
    assert run.returncode == 0, run.stderr
    assert run.ddl_statements == [EXPECTED_OPEN_INDEX_DDL]
    assert run.state_polls["tr_reservation_open_by_expiry"] == 1
    assert run.sleeps == []


@pytest.mark.parametrize("batch_checks", [False, True], ids=["direct", "batched"])
def test_repeated_run_when_all_there_does_nothing_and_still_checks_read_write(
    tmp_path: Path, batch_checks: bool,
) -> None:
    first = _run_migration(tmp_path, db=_db_state(empty_all=True), batch_checks=batch_checks)
    assert first.returncode == 0, first.stderr
    second = _run_migration(tmp_path, state_dir=first.state_dir, batch_checks=batch_checks)
    assert second.returncode == 0, second.stderr
    assert second.ddl_statements == []
    assert second.state_polls["tr_reservation_open_by_expiry"] == 1
    assert second.sleeps == []
    if batch_checks:
        # One question for all the tables and their columns, and none for any one of them.
        asked = [
            (flags["--format"], _words(flags["--sql"]))
            for command, flags in map(_command_and_flags, second.argvs)
            if command == ["spanner", "databases", "execute-sql", DATABASE]
        ]
        assert [form for form, _ in asked].count("json") == 1, asked
        each = re.compile(r"SELECT COUNT \( \* \) FROM INFORMATION_SCHEMA \. (TABLES|COLUMNS) ", re.I)
        assert not [sql for _, sql in asked if each.match(sql)]


NOT_READY = ["", "PREPARE", "WRITE_ONLY", "WRITE_ONLY_CLEANUP", "WRITE_ONLY_VALIDATE_UNIQUE"]


@pytest.mark.parametrize("not_ready", NOT_READY)
@pytest.mark.parametrize("resumed", [False, True], ids=["first-run", "rerun-after-interrupt"])
def test_waits_until_new_index_is_read_write(tmp_path: Path, resumed: bool, not_ready: str) -> None:
    cols = [*PRE_EXISTING_RESERVATION_COLUMNS, "open_shard", "open_expires_at"]
    if resumed:
        db = _db_state(
            reservation_columns=cols,
            reservation_indexes=[*OLD_RESERVATION_INDEXES, "tr_reservation_open_by_expiry"],
            not_ready_polls={"tr_reservation_open_by_expiry": 3},
        )
    else:
        db = _db_state(
            reservation_columns=cols,
            reservation_indexes=OLD_RESERVATION_INDEXES,
            backfill_on_create={"tr_reservation_open_by_expiry": 3},
        )
    run = _run_migration(tmp_path, db=db, not_ready=not_ready)
    assert run.returncode == 0, run.stderr
    assert run.ddl_statements == ([] if resumed else [EXPECTED_OPEN_INDEX_DDL])
    assert run.state_polls["tr_reservation_open_by_expiry"] == 4
    assert run.sleeps == ["5", "5", "5"]


def test_index_never_ready_times_out_and_stops(tmp_path: Path) -> None:
    db = _db_state(
        reservation_columns=[*PRE_EXISTING_RESERVATION_COLUMNS, "open_shard", "open_expires_at"],
        reservation_indexes=[*OLD_RESERVATION_INDEXES, "tr_reservation_open_by_expiry"],
        not_ready_polls={"tr_reservation_open_by_expiry": "always"},
    )
    run = _run_migration(tmp_path, db=db, not_ready="WRITE_ONLY")
    assert run.returncode == 1, run.stderr
    assert run.ddl_statements == []
    assert run.state_polls["tr_reservation_open_by_expiry"] == 360
    assert run.sleeps in (["5"] * 359, ["5"] * 360)


@pytest.mark.parametrize(
    ("fail_query", "expected_before"),
    [
        ("table:tr_reservation", []),
        ("column:tr_reservation.open_shard", []),
        ("column:tr_reservation.open_expires_at", [EXPECTED_OPEN_SHARD_DDL]),
        ("index:tr_reservation_open_by_expiry", [EXPECTED_OPEN_SHARD_DDL, EXPECTED_OPEN_EXPIRES_AT_DDL]),
    ],
    ids=["table", "open_shard", "open_expires_at", "open_index"],
)
@pytest.mark.parametrize("how", ["fails", "fails 0", "fails 1", "says"])
def test_unreadable_existence_state_stops_without_sending_more_ddl(
    tmp_path: Path, how: str, fail_query: str, expected_before: list[str],
) -> None:
    if fail_query == "table:tr_reservation":
        db = _db_state()
    else:
        db = _db_state(
            reservation_columns=PRE_EXISTING_RESERVATION_COLUMNS,
            reservation_indexes=OLD_RESERVATION_INDEXES,
        )
    run = _run_migration(tmp_path, db=db, fail_query=f"{how} {fail_query}")
    assert run.returncode not in (0, 4), run.stderr
    assert not run.ddl_after_a_failed_query
    assert run.ddl_statements == expected_before
    assert run.state_polls.get("tr_reservation_open_by_expiry", 0) == 0
    assert run.sleeps == []


@pytest.mark.parametrize("how", ["fails", "fails 0", "fails 1", "says"])
def test_an_unreadable_option_of_a_column_stops_the_script(tmp_path: Path, how: str) -> None:
    run = _run_migration(
        tmp_path,
        db=_db_state(reservation_columns=PRE_EXISTING_RESERVATION_COLUMNS, reservation_indexes=OLD_RESERVATION_INDEXES),
        fail_query=f"{how} option:tr_key_limit.source_updated_at",
    )
    assert run.returncode not in (0, 4), run.stderr
    assert (run.ddl_statements, run.sleeps) == ([], [])


@pytest.mark.parametrize("state", [
    "tr_settle_outbox.queue_shard", "tr_reservation_by_authorization", "tr_reservation_open_by_expiry",
])
def test_a_failed_state_read_is_tried_again(tmp_path: Path, state: str) -> None:
    first = _run_migration(tmp_path, db=_db_state(empty_all=True))
    assert first.returncode == 0, first.stderr
    db = json.loads((first.state_dir / "db.json").read_text(encoding="utf-8"))
    run = _run_migration(tmp_path, db=db | {"state_polls": {}, "fail_state_once": [state]})
    assert run.returncode == 0, run.stderr
    assert (run.ddl_statements, run.state_polls[state], run.sleeps) == ([], 2, ["5"])


def test_a_failed_read_of_a_columns_state_is_never_committed(tmp_path: Path) -> None:
    first = _run_migration(tmp_path, db=_db_state(empty_all=True))
    assert first.returncode == 0, first.stderr
    db = json.loads((first.state_dir / "db.json").read_text(encoding="utf-8"))
    run = _run_migration(
        tmp_path, db=db | {"state_polls": {}}, fail_query="fails COMMITTED state:tr_settle_outbox.queue_shard",
    )
    assert run.returncode == 1, run.stderr
    assert (run.ddl_statements, run.state_polls["tr_settle_outbox.queue_shard"]) == ([], 360)
    assert run.sleeps in (["5"] * 359, ["5"] * 360)


def test_failed_index_state_read_is_never_read_write_and_hits_bound(tmp_path: Path) -> None:
    db = _db_state(
        reservation_columns=[*PRE_EXISTING_RESERVATION_COLUMNS, "open_shard", "open_expires_at"],
        reservation_indexes=[*OLD_RESERVATION_INDEXES, "tr_reservation_open_by_expiry"],
    )
    run = _run_migration(
        tmp_path,
        db=db,
        fail_query="fails READ_WRITE state:tr_reservation_open_by_expiry",
    )
    assert run.returncode == 1, run.stderr
    assert run.ddl_statements == []
    assert run.state_polls["tr_reservation_open_by_expiry"] == 360
    assert run.sleeps in (["5"] * 359, ["5"] * 360)


@pytest.mark.parametrize(
    ("cols", "indexes", "fail_ddl", "expected_sent"),
    [
        (None, None, "create_table:tr_reservation", [EXPECTED_TABLE_DDL]),
        (
            PRE_EXISTING_RESERVATION_COLUMNS,
            OLD_RESERVATION_INDEXES,
            "add_column:tr_reservation.open_shard",
            [EXPECTED_OPEN_SHARD_DDL],
        ),
        (
            PRE_EXISTING_RESERVATION_COLUMNS,
            OLD_RESERVATION_INDEXES,
            "add_column:tr_reservation.open_expires_at",
            [EXPECTED_OPEN_SHARD_DDL, EXPECTED_OPEN_EXPIRES_AT_DDL],
        ),
        (
            PRE_EXISTING_RESERVATION_COLUMNS,
            OLD_RESERVATION_INDEXES,
            "create_index:tr_reservation_open_by_expiry",
            [EXPECTED_OPEN_SHARD_DDL, EXPECTED_OPEN_EXPIRES_AT_DDL, EXPECTED_OPEN_INDEX_DDL],
        ),
    ],
    ids=["create_table", "add_open_shard", "add_open_expires_at", "create_open_index"],
)
def test_failed_ddl_update_stops_immediately_without_sending_more(
    tmp_path: Path,
    cols: list[str] | None,
    indexes: list[str] | None,
    fail_ddl: str,
    expected_sent: list[str],
) -> None:
    db = _db_state(reservation_columns=cols, reservation_indexes=indexes)
    run = _run_migration(tmp_path, db=db, fail_ddl=fail_ddl)
    assert run.returncode == 1, run.stderr
    assert run.ddl_statements == expected_sent
    assert run.state_polls.get("tr_reservation_open_by_expiry", 0) == 0
    assert run.sleeps == []
