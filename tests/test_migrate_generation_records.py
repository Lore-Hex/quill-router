"""Execute scripts/deploy/migrate_generation_records.sh with real bash and strict gcloud/sleep stubs."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.patience import HANG

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/deploy/migrate_generation_records.sh"
PROJECT = "test-project"
INSTANCE = "test-instance"
DATABASE = "test-database"


def _words(text: str) -> str:
    """A statement's words, however it is laid out."""
    return " ".join(re.findall(r"\w+|[^\w\s]", text))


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

# Strict stand-in for gcloud: records every complete argument vector, refuses any
# unknown command, flag, format, query or statement (exit 4), enforces Spanner
# table/column/index preconditions, and answers from $FAKE_STATE.
_FAKE_GCLOUD = r"""#!/usr/bin/env bash
set -euo pipefail
set -f
state="${FAKE_STATE:?}"

# Record the complete argument vector as NUL-separated tokens, terminated by RS (0x1e).
printf '%s\0' "$@" >> "$state/argvs.bin"
printf '\x1e' >> "$state/argvs.bin"

refuse() {
  printf 'fake gcloud refuses: %s\n' "$1" >&2
  exit 4
}

project="${FAKE_PROJECT:?}"
instance="${FAKE_INSTANCE:?}"
database="${FAKE_DATABASE:?}"

[ $# -ge 4 ] || refuse "too few arguments: $*"
[ "$1" = "--project" ] && [ "$2" = "$project" ] || refuse "project flags: $*"

if [ "$3" = "projects" ] && [ "$4" = "describe" ]; then
  [ $# -eq 6 ] && [ "$5" = "$project" ] && [ "$6" = "--format=value(projectNumber)" ] || refuse "projects describe: $*"
  printf '123456789012\n'
  exit 0
fi

if [ "$3" = "spanner" ] && [ "$4" = "databases" ] && [ "${5:-}" = "execute-sql" ]; then
  [ $# -eq 9 ] || refuse "execute-sql arity: $*"
  [ "$6" = "$database" ] || refuse "database: $6"
  sql=""
  format=""
  seen_instance=0
  seen_sql=0
  seen_format=0
  for flag in "$7" "$8" "$9"; do
    case "$flag" in
      --instance=*)
        [ "$seen_instance" -eq 0 ] || refuse "duplicate --instance"
        [ "${flag#--instance=}" = "$instance" ] || refuse "instance: $flag"
        seen_instance=1
        ;;
      --sql=*)
        [ "$seen_sql" -eq 0 ] || refuse "duplicate --sql"
        sql="${flag#--sql=}"
        seen_sql=1
        ;;
      --format=*)
        [ "$seen_format" -eq 0 ] || refuse "duplicate --format"
        format="${flag#--format=}"
        seen_format=1
        ;;
      *)
        refuse "unknown execute-sql flag: $flag"
        ;;
    esac
  done
  [ "$seen_instance" -eq 1 ] && [ "$seen_sql" -eq 1 ] && [ "$seen_format" -eq 1 ] || refuse "missing execute-sql flags: $*"
  [ "$format" = "value(rows[0])" ] || refuse "unsupported format: $format"

  # Words in any letter case and spacing; what stands in quotes is a name as Spanner has it.
  norm="$(printf '%s' "$sql" | tr '\n\t' '  ' | awk -F"'" -v OFS="'" '{for (i = 1; i <= NF; i += 2) $i = toupper($i)} 1' | sed 's/  */ /g; s/ *= */=/g; s/^ //; s/ $//')"
  case "$norm" in
    "SELECT COUNT(*) FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_NAME='tr_generation'")
      [ "${FAKE_FAIL_QUERY:-}" != "table" ] || { printf 'ERROR: table query failed\n' >&2; exit 1; }
      if [ -e "$state/table" ]; then echo 1; else echo 0; fi
      ;;
    "SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_NAME='tr_generation' AND COLUMN_NAME='end_shard'" | \
    "SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS WHERE COLUMN_NAME='end_shard' AND TABLE_NAME='tr_generation'")
      [ "${FAKE_FAIL_QUERY:-}" != "column" ] || { printf 'ERROR: column query failed\n' >&2; exit 1; }
      if [ -e "$state/column" ]; then echo 1; else echo 0; fi
      ;;
    "SELECT COUNT(*) FROM INFORMATION_SCHEMA.INDEXES WHERE INDEX_NAME='tr_generation_by_terminal_at'")
      [ "${FAKE_FAIL_QUERY:-}" != "old_index" ] || { printf 'ERROR: old_index query failed\n' >&2; exit 1; }
      if [ -e "$state/old_index" ]; then echo 1; else echo 0; fi
      ;;
    "SELECT COUNT(*) FROM INFORMATION_SCHEMA.INDEXES WHERE INDEX_NAME='tr_generation_by_end'")
      [ "${FAKE_FAIL_QUERY:-}" != "end_index" ] || { printf 'ERROR: end_index query failed\n' >&2; exit 1; }
      if [ -e "$state/end_index" ]; then echo 1; else echo 0; fi
      ;;
    "SELECT INDEX_STATE FROM INFORMATION_SCHEMA.INDEXES WHERE INDEX_NAME='tr_generation_by_end'")
      printf 'x' >> "$state/state_polls"
      if [ "${FAKE_FAIL_QUERY:-}" = "state" ]; then
        if [ -n "${FAKE_FAIL_STATE_STDOUT:-}" ]; then
          printf '%s\n' "$FAKE_FAIL_STATE_STDOUT"
        fi
        printf 'ERROR: state query failed\n' >&2
        exit 1
      fi
      if [ -e "$state/fail_state_once" ]; then
        rm -f "$state/fail_state_once"
        printf 'ERROR: transient state query failed\n' >&2
        exit 1
      fi
      if [ ! -e "$state/end_index" ]; then
        exit 0
      fi
      if [ -e "$state/not_ready_polls" ]; then
        rem="$(cat "$state/not_ready_polls")"
        if [ "$rem" = "always" ] || [ "$rem" -gt 0 ]; then
          [ "$rem" = "always" ] || printf '%s\n' "$((rem - 1))" > "$state/not_ready_polls"
          # A read of no row prints nothing and succeeds.
          [ -z "${FAKE_NOT_READY:-}" ] || printf '%s\n' "$FAKE_NOT_READY"
          exit 0
        fi
      fi
      printf 'READ_WRITE\n'
      ;;
    *)
      refuse "unexpected sql: $norm"
      ;;
  esac
  exit 0
fi

if [ "$3" = "spanner" ] && [ "$4" = "databases" ] && [ "${5:-}" = "ddl" ] && [ "${6:-}" = "update" ]; then
  [ $# -eq 9 ] || refuse "ddl update arity: $*"
  [ "$7" = "$database" ] || refuse "database: $7"
  ddl=""
  seen_instance=0
  seen_ddl=0
  for flag in "$8" "$9"; do
    case "$flag" in
      --instance=*)
        [ "$seen_instance" -eq 0 ] || refuse "duplicate --instance"
        [ "${flag#--instance=}" = "$instance" ] || refuse "instance: $flag"
        seen_instance=1
        ;;
      --ddl=*)
        [ "$seen_ddl" -eq 0 ] || refuse "duplicate --ddl"
        ddl="${flag#--ddl=}"
        seen_ddl=1
        ;;
      *)
        refuse "unknown ddl update flag: $flag"
        ;;
    esac
  done
  [ "$seen_instance" -eq 1 ] && [ "$seen_ddl" -eq 1 ] || refuse "missing ddl update flags: $*"

  norm="$(printf '%s' "$ddl" | tr '\n\t' '  ' | sed 's/  */ /g; s/^ //; s/ $//')"
  case "$norm" in
    "CREATE TABLE tr_generation ("*)
      [ "${FAKE_FAIL_DDL:-}" != "table" ] || { printf 'ERROR: table ddl failed\n' >&2; exit 1; }
      [ ! -e "$state/table" ] || refuse "tr_generation already exists"
      : > "$state/table"
      if [[ "$norm" == *"end_shard INT64 AS"* ]]; then
        : > "$state/column"
      fi
      ;;
    "ALTER TABLE tr_generation ADD COLUMN end_shard "*)
      [ "${FAKE_FAIL_DDL:-}" != "column" ] || { printf 'ERROR: column ddl failed\n' >&2; exit 1; }
      [ -e "$state/table" ] || refuse "add column without table"
      [ ! -e "$state/column" ] || refuse "end_shard already exists"
      : > "$state/column"
      ;;
    "CREATE INDEX tr_generation_by_terminal_at "*)
      [ "${FAKE_FAIL_DDL:-}" != "old_index" ] || { printf 'ERROR: old_index ddl failed\n' >&2; exit 1; }
      [ -e "$state/table" ] || refuse "old index without table"
      [ ! -e "$state/old_index" ] || refuse "tr_generation_by_terminal_at already exists"
      : > "$state/old_index"
      ;;
    "CREATE INDEX tr_generation_by_end "*)
      [ "${FAKE_FAIL_DDL:-}" != "end_index" ] || { printf 'ERROR: end_index ddl failed\n' >&2; exit 1; }
      [ -e "$state/table" ] || refuse "end index without table"
      [ -e "$state/column" ] || refuse "end index without end_shard column"
      [ ! -e "$state/end_index" ] || refuse "tr_generation_by_end already exists"
      : > "$state/end_index"
      if [ -n "${FAKE_BACKFILL_ON_CREATE:-}" ]; then
        printf '%s\n' "$FAKE_BACKFILL_ON_CREATE" > "$state/not_ready_polls"
      fi
      ;;
    *)
      refuse "unexpected ddl: $norm"
      ;;
  esac
  exit 0
fi

refuse "unknown gcloud command: $*"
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
    state_dir: Path

    @property
    def ddl_statements(self) -> list[str]:
        statements: list[str] = []
        for argv in self.argvs:
            if len(argv) >= 6 and argv[2:6] == ["spanner", "databases", "ddl", "update"]:
                raw = next(arg.removeprefix("--ddl=") for arg in argv if arg.startswith("--ddl="))
                statements.append(_words(raw))
        return statements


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


def _run_migration(
    tmp_path: Path,
    *,
    apply: bool = True,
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
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    gcloud = bin_dir / "gcloud"
    gcloud.write_text(_FAKE_GCLOUD, encoding="utf-8")
    gcloud.chmod(0o755)
    sleep_bin = bin_dir / "sleep"
    sleep_bin.write_text(_FAKE_SLEEP, encoding="utf-8")
    sleep_bin.chmod(0o755)

    state = state_dir or (tmp_path / "state")
    state.mkdir(exist_ok=True)
    for log_name in ("argvs.bin", "sleeps.log", "state_polls"):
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
    args = ["/bin/bash", str(SCRIPT), *(["--apply"] if apply else [])]
    completed = subprocess.run(  # noqa: S603 - fixed repository script with local stubs
        args,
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
        state_dir=state,
    )


def test_the_go_tests_schema_is_what_the_script_makes() -> None:
    """fastpath.sql has the table as the script makes it, but for the policy that
    deletes rows, and the index by end; and a table that was there gets the same
    column. The tests below hold that the script sends these statements."""
    policy = " , ROW DELETION POLICY ( OLDER_THAN ( terminal_at , INTERVAL 30 DAY ) )"
    assert EXPECTED_TABLE_DDL.endswith(policy)
    table = EXPECTED_TABLE_DDL.removesuffix(policy)
    code = re.sub(r"--[^\n]*", "", (ROOT / "fastpath/schema/fastpath.sql").read_text(encoding="utf-8"))
    of_generations = re.compile(r"(?:(?:CREATE|ALTER|DROP) (?:\w+ )*?|.*? ON )tr_generation\b")
    assert [one for one in map(_words, code.split(";")) if of_generations.match(one)] == [table, EXPECTED_END_INDEX_DDL]
    assert f" {EXPECTED_COLUMN_DDL.removeprefix('ALTER TABLE tr_generation ADD COLUMN ')} , " in table
    # Nor does another file change the table. The list has each line of a script that could.
    reviewed = json.loads((ROOT / "tests/conformance/spanner_ddl_exemptions.json").read_text(encoding="utf-8"))
    changes = {path for path, lines in reviewed["lines"].items() for line in lines
               if re.search(r"(?i)(?:alter|ensure_column|add\s+column).*\btr_generation\b|\btr_generation\b.*(?:ensure_column|add\s+column)", line)}
    assert changes == {str(SCRIPT.relative_to(ROOT))}


def test_fake_gcloud_refuses_unknown_flags(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gcloud = bin_dir / "gcloud"
    gcloud.write_text(_FAKE_GCLOUD, encoding="utf-8")
    gcloud.chmod(0o755)
    state = tmp_path / "state"
    state.mkdir()
    res = subprocess.run(  # noqa: S603 - local stub
        [
            str(gcloud),
            "--project", PROJECT,
            "spanner", "databases", "ddl", "update", DATABASE,
            f"--instance={INSTANCE}", "--unknown-flag=1",
        ],
        env={
            "PATH": "/usr/bin:/bin",
            "FAKE_STATE": str(state),
            "FAKE_PROJECT": PROJECT,
            "FAKE_INSTANCE": INSTANCE,
            "FAKE_DATABASE": DATABASE,
        },
        capture_output=True,
        text=True,
        timeout=HANG,
        check=False,
    )
    assert res.returncode == 4
    assert "unknown ddl update flag" in res.stderr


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
    spanner_calls = [argv for argv in run.argvs if len(argv) > 2 and argv[2] == "spanner"]
    assert spanner_calls
    for argv in spanner_calls:
        assert argv[:2] == ["--project", PROJECT]
        assert f"--instance={INSTANCE}" in argv
        assert DATABASE in argv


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
    assert run.returncode == 1, run.stderr
    if which == "table":
        assert run.ddl_statements == []
    elif which == "column":
        assert run.ddl_statements == []
    elif which == "old_index":
        assert run.ddl_statements == [EXPECTED_COLUMN_DDL]
    else:
        assert run.ddl_statements == [EXPECTED_COLUMN_DDL, EXPECTED_OLD_INDEX_DDL]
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
