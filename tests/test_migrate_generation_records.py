"""Execute scripts/deploy/migrate_generation_records.sh as a deploy does, with strict gcloud/sleep stubs."""

from __future__ import annotations

import inspect
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.conformance import spanner_ddl
from tests.patience import HANG

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/deploy/migrate_generation_records.sh"
PROJECT = "test-project"
INSTANCE = "test-instance"
DATABASE = "test-database"


KEYWORDS = frozenset(
    "ADD ALTER AS COLUMN CREATE DAY DELETION DESC FARM_FINGERPRINT INDEX INT64 INTERVAL KEY MAX MOD NOT NULL "
    "OLDER_THAN ON POLICY PRIMARY ROW STORING STRING TABLE TIMESTAMP".split())


def _words(text: str) -> str:
    """A statement's words, however it is laid out. GoogleSQL's own are read in any
    letter case; a name is as it is written."""
    return " ".join(one.upper() if one.upper() in KEYWORDS else one for one in re.findall(r"\w+|[^\w\s]", text))


EXPECTED_TABLE_DDL = _words(
    "CREATE TABLE tr_generation ( "
    "generation_id STRING(128) NOT NULL, "
    "workspace_id STRING(64) NOT NULL, "
    "key_hash STRING(128) NOT NULL, "
    "created_at TIMESTAMP NOT NULL, "
    "terminal_at TIMESTAMP NOT NULL, "
    "payload STRING(MAX) NOT NULL, "
    "end_shard INT64 AS (MOD(MOD(FARM_FINGERPRINT(generation_id), 16) + 16, 16)), "
    ") PRIMARY KEY (generation_id), "
    "ROW DELETION POLICY (OLDER_THAN(terminal_at, INTERVAL 30 DAY))"
)
EXPECTED_COLUMN_DDL = _words(
    "ALTER TABLE tr_generation ADD COLUMN end_shard INT64 "
    "AS (MOD(MOD(FARM_FINGERPRINT(generation_id), 16) + 16, 16))"
)
EXPECTED_OLD_INDEX_DDL = _words(
    "CREATE INDEX tr_generation_by_terminal_at ON tr_generation(terminal_at DESC) STORING (payload)"
)
EXPECTED_END_INDEX_DDL = _words(
    "CREATE INDEX tr_generation_by_end ON tr_generation(end_shard, terminal_at DESC)"
)

def _command_and_flags(argv: list[str]) -> tuple[list[str], dict[str, str]]:
    """The words of a gcloud command, and each flag once with its value, which
    stands after a `=` or as the next word, wherever gcloud takes it."""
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


# Strict stand-in for gcloud: records every complete argument vector, refuses any
# unknown command, flag, format, query or statement (exit 4), enforces Spanner
# table/column/index preconditions, and answers from $FAKE_STATE.
_FAKE_GCLOUD = r"""
import os, re, sys
from pathlib import Path

state = Path(os.environ["FAKE_STATE"])
project, instance, database = (os.environ[name] for name in ("FAKE_PROJECT", "FAKE_INSTANCE", "FAKE_DATABASE"))
with (state / "argvs.bin").open("ab") as log:
    log.write("".join(f"{one}\0" for one in sys.argv[1:]).encode() + b"\x1e")


def refuse(why):
    print(f"fake gcloud refuses: {why}", file=sys.stderr)
    sys.exit(4)


def fail(what):
    print(f"ERROR: {what} failed", file=sys.stderr)
    sys.exit(1)


def there(name):
    return (state / name).exists()


try:
    command, flags = _command_and_flags(sys.argv[1:])
except ValueError as error:
    refuse(error)
if flags.pop("--project", None) != project:
    refuse("the project")
if command == ["projects", "describe", project]:
    if flags != {"--format": "value(projectNumber)"}:
        refuse(flags)
    print("123456789012")
    sys.exit()
if command[:2] != ["spanner", "databases"] or command[-1] != database or flags.pop("--instance", None) != instance:
    refuse(f"{command} {flags}")

if command[2:-1] == ["execute-sql"]:
    if flags.keys() != {"--sql", "--format"} or flags["--format"] != "value(rows[0])":
        refuse(flags)
    # Words in any letter case and spacing; what stands in quotes is a name as Spanner has it.
    words = " ".join(one if one[0] == "'" else one.upper() for one in re.findall(r"'[^']*'|\w+|[^\w\s]", flags["--sql"]))
    asked = re.fullmatch(r"SELECT (COUNT \( \* \)|INDEX_STATE) FROM INFORMATION_SCHEMA \. (\w+) WHERE (.*)", words)
    if not asked:
        refuse(words)
    # Conditions in any order. The default schema, and an index's table, may be named or not.
    where = sorted(asked[3].split(" AND "))
    for may in ("TABLE_SCHEMA = ''", *(["TABLE_NAME = 'tr_generation'"] if asked[2] == "INDEXES" else [])):
        if may in where:
            where.remove(may)
    of = {
        ("TABLES", "TABLE_NAME = 'tr_generation'"): "table",
        ("COLUMNS", "COLUMN_NAME = 'end_shard'", "TABLE_NAME = 'tr_generation'"): "column",
        ("INDEXES", "INDEX_NAME = 'tr_generation_by_terminal_at'"): "old_index",
        ("INDEXES", "INDEX_NAME = 'tr_generation_by_end'"): "end_index",
    }.get((asked[2], *where))
    if of is None or (asked[1] == "INDEX_STATE" and of != "end_index"):
        refuse(words)
    if asked[1] != "INDEX_STATE":
        if os.environ["FAKE_FAIL_QUERY"] == of:
            (state / "failed_query").touch()
            fail(f"{of} query")
        print(int(there(of)))
        sys.exit()
    with (state / "state_polls").open("a") as polls:
        polls.write("x")
    if os.environ["FAKE_FAIL_QUERY"] == "state":
        print(os.environ["FAKE_FAIL_STATE_STDOUT"])
        fail("state query")
    if there("fail_state_once"):
        (state / "fail_state_once").unlink()
        fail("state query, once,")
    if not there("end_index"):
        sys.exit()
    left = (state / "not_ready_polls").read_text().strip() if there("not_ready_polls") else "0"
    if left == "0":
        print("READ_WRITE")
    else:
        if left != "always":
            (state / "not_ready_polls").write_text(str(int(left) - 1))
        # A read of no row prints nothing and succeeds.
        print(os.environ["FAKE_NOT_READY"], end="\n" if os.environ["FAKE_NOT_READY"] else "")
    sys.exit()

if command[2:-1] != ["ddl", "update"] or flags.keys() != {"--ddl"}:
    refuse(f"{command} {flags}")
if there("failed_query"):
    (state / "ddl_after_a_failed_query").touch()
words = " ".join(re.findall(r"\w+|[^\w\s]", flags["--ddl"]))
for makes, begins, needs in (
    ("table", r"(?i:CREATE TABLE) tr_generation \(", ()),
    ("column", r"(?i:ALTER TABLE) tr_generation (?i:ADD COLUMN) end_shard ", ("table",)),
    ("old_index", r"(?i:CREATE INDEX) tr_generation_by_terminal_at (?i:ON) tr_generation \(", ("table",)),
    ("end_index", r"(?i:CREATE INDEX) tr_generation_by_end (?i:ON) tr_generation \(", ("table", "column")),
):
    if re.match(begins, words):
        break
else:
    refuse(words)
if os.environ["FAKE_FAIL_DDL"] == makes:
    fail(f"{makes} ddl")
if there(makes) or not all(map(there, needs)):
    refuse(f"{makes}: {sorted(one.name for one in state.iterdir())}")
(state / makes).touch()
if makes == "table" and re.search(r"\bend_shard (?i:INT64 AS) ", words):
    (state / "column").touch()
if makes == "end_index" and os.environ["FAKE_BACKFILL_ON_CREATE"]:
    (state / "not_ready_polls").write_text(os.environ["FAKE_BACKFILL_ON_CREATE"])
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
    # How often the state of the new index was asked for.
    state_polls: int
    ddl_after_a_failed_query: bool
    state_dir: Path

    @property
    def ddl_statements(self) -> list[str]:
        calls = [_command_and_flags(argv) for argv in self.argvs]
        return [_words(flags["--ddl"]) for command, flags in calls if command[:4] == ["spanner", "databases", "ddl", "update"]]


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
    # A `#!` line would end at a blank in the interpreter's own path.
    gcloud.write_text(f"""#!/bin/sh
exec {shlex.quote(sys.executable)} -IS {shlex.quote(str(tmp_path / "gcloud.py"))} "$@"
""", encoding="utf-8")
    gcloud.chmod(0o755)
    return gcloud


def _run_migration(
    tmp_path: Path,
    *,
    apply: bool = True,
    arguments: list[str] | None = None,
    present: tuple[str, ...] = (),
    not_ready: str = "WRITE_ONLY",
    not_ready_polls: int | str | None = None,
    backfill_on_create: int | str | None = None,
    fail_query: str = "",
    fail_state_stdout: str = "",
    fail_state_once: bool = False,
    fail_ddl: str = "",
    state_dir: Path | None = None,
) -> MigrationRun:
    bin_dir = _fake_gcloud(tmp_path).parent
    sleep_bin = bin_dir / "sleep"
    sleep_bin.write_text(_FAKE_SLEEP, encoding="utf-8")
    sleep_bin.chmod(0o755)

    state = state_dir or (tmp_path / "state")
    state.mkdir(exist_ok=True)
    for log_name in ("argvs.bin", "sleeps.log", "state_polls", "failed_query", "ddl_after_a_failed_query"):
        (state / log_name).unlink(missing_ok=True)
    for item in present:
        (state / item).touch()
    if not_ready_polls is not None:
        (state / "not_ready_polls").write_text(f"{not_ready_polls}\n", encoding="utf-8")
    if fail_state_once:
        (state / "fail_state_once").touch()

    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "PROJECT_ID": PROJECT,
        "TR_SPANNER_INSTANCE_ID": INSTANCE,
        "TR_SPANNER_DATABASE_ID": DATABASE,
        "TR_LOCAL_KEYS_FILE": str(tmp_path / "no-keys"),
        "TR_TRUST_STRIPE_ACCOUNT_ID": "acct_test",
        "TR_REGIONS": "us-central1",
        "FAKE_STATE": str(state),
        "FAKE_PROJECT": PROJECT,
        "FAKE_INSTANCE": INSTANCE,
        "FAKE_DATABASE": DATABASE,
        "FAKE_FAIL_QUERY": fail_query,
        "FAKE_FAIL_STATE_STDOUT": fail_state_stdout,
        "FAKE_FAIL_DDL": fail_ddl,
        "FAKE_NOT_READY": not_ready,
        "FAKE_BACKFILL_ON_CREATE": "" if backfill_on_create is None else str(backfill_on_create),
    }
    if arguments is None:
        arguments = ["--apply"] if apply else []
    # By its own name, as the deploy and the ClickHouse installer run it.
    completed = subprocess.run(  # noqa: S603 - fixed repository script with local stubs
        [str(SCRIPT), *arguments],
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
    return MigrationRun(
        returncode=completed.returncode,
        stdout=completed.stdout,
        stderr=completed.stderr,
        argvs=_parse_argvs(state / "argvs.bin"),
        sleeps=sleeps,
        state_polls=polls.stat().st_size if (polls := state / "state_polls").is_file() else 0,
        ddl_after_a_failed_query=(state / "ddl_after_a_failed_query").exists(),
        state_dir=state,
    )


def _statements(sql: str) -> list[str]:
    """What stands between the semicolons, without the comments: `--`, `#` and `/* */`,
    none of which begins one inside quotes."""
    pieces = re.compile(r"""('[^']*'|"[^"]*"|`[^`]*`)|--[^\r\n]*|#[^\r\n]*|/\*.*?\*/|;""", flags=re.S)
    code = pieces.sub(lambda found: found[1] or ("\0" if found[0] == ";" else " "), sql)
    return [_words(one) for one in code.split("\0") if one.strip()]


def test_the_go_tests_schema_is_production_s() -> None:
    """fastpath.sql has all that production's schema says of the table, whichever
    script says it, but for the policy that deletes rows and the index by
    terminal_at alone; and a table that was there gets the same column. The tests
    below hold that the script sends these statements."""
    of_generations = re.compile(r"(?:(?:CREATE|ALTER|DROP) (?:\w+ )*?|.*? ON )tr_generation\b", flags=re.I)
    made = [one for one in map(_words, spanner_ddl.DDL) if of_generations.match(one)]
    assert made == [EXPECTED_TABLE_DDL, EXPECTED_OLD_INDEX_DDL, EXPECTED_END_INDEX_DDL]
    policy = " , ROW DELETION POLICY ( OLDER_THAN ( terminal_at , INTERVAL 30 DAY ) )"
    assert EXPECTED_TABLE_DDL.endswith(policy)
    table = EXPECTED_TABLE_DDL.removesuffix(policy)
    there = _statements((ROOT / "fastpath/schema/fastpath.sql").read_text(encoding="utf-8"))
    assert [one for one in there if of_generations.match(one)] == [table, EXPECTED_END_INDEX_DDL]
    assert f" {EXPECTED_COLUMN_DDL.removeprefix('ALTER TABLE tr_generation ADD COLUMN ')} , " in table


@pytest.mark.parametrize("comment", ["-- one; two\n", "# one; two\n", "/* one;\n two */"])
def test_comments_are_no_part_of_a_statement(comment: str) -> None:
    assert _statements(f"CREATE a {comment} b ;{comment}\nDROP c;\n") == ["CREATE a b", "DROP c"]
    assert _statements(f"CREATE a DEFAULT ('{comment}');") == [_words(f"CREATE a DEFAULT ('{comment}')")]


@pytest.mark.parametrize("argument", ["", "apply", "--dry-run", "--apply=false", "--Apply", "-a"])
def test_any_other_argument_changes_nothing(tmp_path: Path, argument: str) -> None:
    run = _run_migration(tmp_path, arguments=[argument])
    assert run.returncode not in (0, 4), run.stderr
    assert run.ddl_statements == [] and run.state_polls == 0


@pytest.mark.parametrize("change", [
    "as it is", "an unknown flag", "a flag twice", "no --ddl", "no --instance", "another database", "two words as one", "no value",
])
def test_the_fake_takes_a_whole_command_and_no_other(tmp_path: Path, change: str) -> None:
    ddl, where = "--ddl=CREATE TABLE tr_generation (x INT64) PRIMARY KEY (x)", f"--instance={INSTANCE}"
    words = ["--project", PROJECT, "spanner", "databases", "ddl", "update", DATABASE, where, ddl]
    changed = {
        "as it is": words,
        "an unknown flag": [*words, "--async=1"],
        "a flag twice": [*words, where],
        "no --ddl": words[:-1],
        "no --instance": [*words[:-2], ddl],
        "another database": ["other" if word == DATABASE else word for word in words],
        "two words as one": ["--project", PROJECT, "spanner databases", *words[4:]],
        "no value": [*words[:-1], "--ddl"],
    }[change]
    state = tmp_path / "state"
    state.mkdir()
    done = subprocess.run(  # noqa: S603 - local stub
        [str(_fake_gcloud(tmp_path)), *changed],
        env={"PATH": "/usr/bin:/bin", "FAKE_STATE": str(state), "FAKE_PROJECT": PROJECT, "FAKE_INSTANCE": INSTANCE,
             "FAKE_DATABASE": DATABASE, "FAKE_FAIL_DDL": ""},
        capture_output=True, text=True, timeout=HANG, check=False,
    )
    assert (done.returncode, (state / "table").exists()) == ((0, True) if change == "as it is" else (4, False)), done


def test_nothing_there_creates_table_with_column_both_indexes_and_waits(tmp_path: Path) -> None:
    run = _run_migration(tmp_path, apply=True)
    assert run.returncode == 0, run.stderr
    assert run.ddl_statements == [
        EXPECTED_TABLE_DDL,
        EXPECTED_OLD_INDEX_DDL,
        EXPECTED_END_INDEX_DDL,
    ]
    assert run.state_polls == 1
    assert run.sleeps == []
    # Every recorded call carried the configured project and database.
    spanner_calls = [(command, flags) for command, flags in map(_command_and_flags, run.argvs) if command[0] == "spanner"]
    assert spanner_calls
    for command, flags in spanner_calls:
        assert command[-1] == DATABASE and (flags["--project"], flags["--instance"]) == (PROJECT, INSTANCE)


@pytest.mark.parametrize("old_index_present", [False, True], ids=["without-old-index", "with-old-index"])
def test_table_alone_adds_column_before_new_index_and_keeps_old_index(
    tmp_path: Path, old_index_present: bool,
) -> None:
    present = ("table", "old_index") if old_index_present else ("table",)
    run = _run_migration(tmp_path, apply=True, present=present)
    assert run.returncode == 0, run.stderr
    expected = [EXPECTED_COLUMN_DDL, EXPECTED_END_INDEX_DDL]
    if not old_index_present:
        expected.insert(1, EXPECTED_OLD_INDEX_DDL)
    assert run.ddl_statements == expected
    assert run.ddl_statements.index(EXPECTED_COLUMN_DDL) < run.ddl_statements.index(EXPECTED_END_INDEX_DDL)
    assert run.state_polls == 1
    assert run.sleeps == []


def test_table_and_column_adds_only_new_index_and_waits(tmp_path: Path) -> None:
    run = _run_migration(tmp_path, apply=True, present=("table", "column", "old_index"))
    assert run.returncode == 0, run.stderr
    assert run.ddl_statements == [EXPECTED_END_INDEX_DDL]
    assert run.state_polls == 1
    assert run.sleeps == []


def test_repeated_run_when_all_there_applies_nothing_and_still_checks_read_write(tmp_path: Path) -> None:
    first = _run_migration(tmp_path, apply=True)
    assert first.returncode == 0, first.stderr
    second = _run_migration(tmp_path, apply=True, state_dir=first.state_dir)
    assert second.returncode == 0, second.stderr
    assert second.ddl_statements == []
    assert second.state_polls == 1
    assert second.sleeps == []


# What Spanner says of an index that can not be read yet, and nothing at all, which is what a
# read prints that finds no row.
NOT_READY = ["", "PREPARE", "WRITE_ONLY", "WRITE_ONLY_CLEANUP", "WRITE_ONLY_VALIDATE_UNIQUE"]


@pytest.mark.parametrize("not_ready", NOT_READY)
@pytest.mark.parametrize("resumed", [False, True], ids=["first-run", "rerun-after-interrupt"])
def test_waits_until_the_index_can_be_read(tmp_path: Path, resumed: bool, not_ready: str) -> None:
    there = ("table", "column", "old_index")
    if resumed:
        run = _run_migration(tmp_path, present=(*there, "end_index"), not_ready=not_ready, not_ready_polls=3)
    else:
        run = _run_migration(tmp_path, present=there, not_ready=not_ready, backfill_on_create=3)
    assert run.returncode == 0, run.stderr
    assert run.ddl_statements == ([] if resumed else [EXPECTED_END_INDEX_DDL])
    assert run.state_polls == 4
    assert run.sleeps == ["5", "5", "5"]


@pytest.mark.parametrize("not_ready", NOT_READY)
def test_an_index_that_is_never_ready_ends_the_deploy(tmp_path: Path, not_ready: str) -> None:
    run = _run_migration(
        tmp_path, present=("table", "column", "old_index", "end_index"), not_ready=not_ready, not_ready_polls="always")
    assert run.returncode == 1, run.stderr
    assert run.ddl_statements == []
    assert run.state_polls == 360
    # After the last look there may be a wait or none.
    assert run.sleeps in (["5"] * 359, ["5"] * 360)


@pytest.mark.parametrize("which", ["table", "column", "old_index", "end_index"])
def test_unreadable_existence_state_stops_without_applying_after_it(tmp_path: Path, which: str) -> None:
    present = ("table",) if which != "table" else ()
    run = _run_migration(tmp_path, apply=True, present=present, fail_query=which)
    assert run.returncode not in (0, 4), run.stderr
    # What is sent before it is a matter of the order in which the script asks.
    assert not run.ddl_after_a_failed_query
    before = {"table": [], "column": [], "old_index": [EXPECTED_COLUMN_DDL],
              "end_index": [EXPECTED_COLUMN_DDL, EXPECTED_OLD_INDEX_DDL]}[which]
    assert run.ddl_statements == [one for one in before if one in run.ddl_statements]
    assert run.state_polls == 0
    assert run.sleeps == []


def test_failed_index_state_read_is_never_read_write_and_hits_bound(tmp_path: Path) -> None:
    # Even if a failing gcloud call wrote READ_WRITE to stdout before exiting 1,
    # the wait must not treat it as ready and must time out after 360 polls.
    run = _run_migration(
        tmp_path,
        apply=True,
        present=("table", "column", "old_index", "end_index"),
        fail_query="state",
        fail_state_stdout="READ_WRITE",
    )
    assert run.returncode == 1, run.stderr
    assert run.ddl_statements == []
    assert run.state_polls == 360
    # After the last look there may be a wait or none.
    assert run.sleeps in (["5"] * 359, ["5"] * 360)


def test_transient_state_read_failure_retries_then_succeeds(tmp_path: Path) -> None:
    run = _run_migration(
        tmp_path,
        apply=True,
        present=("table", "column", "old_index", "end_index"),
        fail_state_once=True,
    )
    assert run.returncode == 0, run.stderr
    assert run.state_polls == 2
    assert run.sleeps == ["5"]


@pytest.mark.parametrize(
    ("present", "fail_ddl", "expected_sent"),
    [
        ((), "table", [EXPECTED_TABLE_DDL]),
        (("table",), "column", [EXPECTED_COLUMN_DDL]),
        (("table", "column"), "old_index", [EXPECTED_OLD_INDEX_DDL]),
        (("table", "column", "old_index"), "end_index", [EXPECTED_END_INDEX_DDL]),
    ],
    ids=["table", "column", "old_index", "end_index"],
)
def test_failed_ddl_update_stops_immediately(
    tmp_path: Path, present: tuple[str, ...], fail_ddl: str, expected_sent: list[str],
) -> None:
    run = _run_migration(tmp_path, apply=True, present=present, fail_ddl=fail_ddl)
    assert run.returncode == 1, run.stderr
    assert run.ddl_statements == expected_sent
    assert run.state_polls == 0
    assert run.sleeps == []


@pytest.mark.parametrize(
    ("present", "planned"),
    [
        ((), [EXPECTED_TABLE_DDL, EXPECTED_OLD_INDEX_DDL, EXPECTED_END_INDEX_DDL]),
        (("table", "old_index"), [EXPECTED_COLUMN_DDL, EXPECTED_END_INDEX_DDL]),
        (("table", "column", "old_index", "end_index"), []),
    ],
    ids=["nothing-there", "table-and-old-index", "all-there"],
)
def test_dry_run_prints_the_statements_and_changes_nothing(
    tmp_path: Path, present: tuple[str, ...], planned: list[str],
) -> None:
    run = _run_migration(tmp_path, apply=False, present=present)
    assert run.returncode == 0, run.stderr
    assert run.ddl_statements == []
    assert run.state_polls == 0
    assert run.sleeps == []
    told = _words(run.stdout + run.stderr)
    every = [EXPECTED_TABLE_DDL, EXPECTED_COLUMN_DDL, EXPECTED_OLD_INDEX_DDL, EXPECTED_END_INDEX_DDL]
    assert [statement for statement in every if statement in told] == planned
