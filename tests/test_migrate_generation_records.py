"""Execute scripts/deploy/migrate_generation_records.sh with real bash and strict gcloud/sleep stubs."""

from __future__ import annotations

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

EXPECTED_TABLE_DDL = (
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
EXPECTED_COLUMN_DDL = (
    "ALTER TABLE tr_generation ADD COLUMN end_shard INT64 "
    "AS (MOD(MOD(FARM_FINGERPRINT(generation_id), 16) + 16, 16))"
)
EXPECTED_OLD_INDEX_DDL = (
    "CREATE INDEX tr_generation_by_terminal_at ON tr_generation(terminal_at DESC) STORING (payload)"
)
EXPECTED_END_INDEX_DDL = (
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

  norm="$(printf '%s' "$sql" | tr '\n\t' '  ' | sed 's/  */ /g; s/^ //; s/ $//')"
  case "$norm" in
    "SELECT COUNT(*) FROM INFORMATION_SCHEMA.TABLES WHERE table_name='tr_generation'")
      [ "${FAKE_FAIL_QUERY:-}" != "table" ] || { printf 'ERROR: table query failed\n' >&2; exit 1; }
      if [ -e "$state/table" ]; then echo 1; else echo 0; fi
      ;;
    "SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS WHERE table_name='tr_generation' AND column_name='end_shard'")
      [ "${FAKE_FAIL_QUERY:-}" != "column" ] || { printf 'ERROR: column query failed\n' >&2; exit 1; }
      if [ -e "$state/column" ]; then echo 1; else echo 0; fi
      ;;
    "SELECT COUNT(*) FROM INFORMATION_SCHEMA.INDEXES WHERE index_name='tr_generation_by_terminal_at'")
      [ "${FAKE_FAIL_QUERY:-}" != "old_index" ] || { printf 'ERROR: old_index query failed\n' >&2; exit 1; }
      if [ -e "$state/old_index" ]; then echo 1; else echo 0; fi
      ;;
    "SELECT COUNT(*) FROM INFORMATION_SCHEMA.INDEXES WHERE index_name='tr_generation_by_end'")
      [ "${FAKE_FAIL_QUERY:-}" != "end_index" ] || { printf 'ERROR: end_index query failed\n' >&2; exit 1; }
      if [ -e "$state/end_index" ]; then echo 1; else echo 0; fi
      ;;
    "SELECT INDEX_STATE FROM INFORMATION_SCHEMA.INDEXES WHERE index_name='tr_generation_by_end'")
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
      if [ -e "$state/write_only_polls" ]; then
        rem="$(cat "$state/write_only_polls")"
        if [ "$rem" = "always" ]; then
          printf 'WRITE_ONLY\n'
          exit 0
        elif [ "$rem" -gt 0 ]; then
          printf '%s\n' "$((rem - 1))" > "$state/write_only_polls"
          printf 'WRITE_ONLY\n'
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
        printf '%s\n' "$FAKE_BACKFILL_ON_CREATE" > "$state/write_only_polls"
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
    state_dir: Path

    @property
    def ddl_statements(self) -> list[str]:
        statements: list[str] = []
        for argv in self.argvs:
            if len(argv) >= 6 and argv[2:6] == ["spanner", "databases", "ddl", "update"]:
                raw = next(arg.removeprefix("--ddl=") for arg in argv if arg.startswith("--ddl="))
                statements.append(" ".join(raw.split()))
        return statements

    @property
    def state_polls(self) -> list[list[str]]:
        return [
            argv
            for argv in self.argvs
            if len(argv) >= 5
            and argv[2:5] == ["spanner", "databases", "execute-sql"]
            and any("SELECT INDEX_STATE" in arg for arg in argv)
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


def _run_migration(
    tmp_path: Path,
    *,
    apply: bool = True,
    present: tuple[str, ...] = (),
    write_only_polls: int | str | None = None,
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
    for log_name in ("argvs.bin", "sleeps.log"):
        (state / log_name).unlink(missing_ok=True)
    for item in present:
        (state / item).touch()
    if write_only_polls is not None:
        (state / "write_only_polls").write_text(f"{write_only_polls}\n", encoding="utf-8")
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
        state_dir=state,
    )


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
    assert len(run.state_polls) == 1
    assert run.sleeps == []
    assert "tr_generation_by_end is read-write" in run.stderr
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
    assert len(run.state_polls) == 1
    assert run.sleeps == []


def test_table_and_column_adds_only_new_index_and_waits(tmp_path: Path) -> None:
    run = _run_migration(tmp_path, apply=True, present=("table", "column", "old_index"))
    assert run.returncode == 0, run.stderr
    assert run.ddl_statements == [EXPECTED_END_INDEX_DDL]
    assert len(run.state_polls) == 1
    assert run.sleeps == []


def test_repeated_run_when_all_there_applies_nothing_and_still_checks_read_write(tmp_path: Path) -> None:
    first = _run_migration(tmp_path, apply=True)
    assert first.returncode == 0, first.stderr
    second = _run_migration(tmp_path, apply=True, state_dir=first.state_dir)
    assert second.returncode == 0, second.stderr
    assert second.ddl_statements == []
    assert len(second.state_polls) == 1
    assert second.sleeps == []
    assert "tr_generation_by_end is read-write" in second.stderr


@pytest.mark.parametrize("resumed", [False, True], ids=["first-run", "rerun-after-interrupt"])
def test_waits_while_write_only_then_returns_when_read_write(tmp_path: Path, resumed: bool) -> None:
    if resumed:
        run = _run_migration(
            tmp_path,
            apply=True,
            present=("table", "column", "old_index", "end_index"),
            write_only_polls=3,
        )
        assert run.ddl_statements == []
    else:
        run = _run_migration(
            tmp_path,
            apply=True,
            present=("table", "column", "old_index"),
            backfill_on_create=3,
        )
        assert run.ddl_statements == [EXPECTED_END_INDEX_DDL]

    assert run.returncode == 0, run.stderr
    assert len(run.state_polls) == 4
    assert run.sleeps == ["5", "5", "5"]
    assert run.stderr.count("waiting for tr_generation_by_end backfill (state=WRITE_ONLY)") == 3
    assert "tr_generation_by_end is read-write" in run.stderr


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
    assert run.state_polls == []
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
    assert len(run.state_polls) == 360
    assert run.sleeps == ["5"] * 360
    assert "tr_generation_by_end is read-write" not in run.stderr
    assert "waiting for tr_generation_by_end backfill (state=unknown)" in run.stderr
    assert "timed out waiting for tr_generation_by_end to become read-write" in run.stderr


def test_transient_state_read_failure_retries_then_succeeds(tmp_path: Path) -> None:
    run = _run_migration(
        tmp_path,
        apply=True,
        present=("table", "column", "old_index", "end_index"),
        fail_state_once=True,
    )
    assert run.returncode == 0, run.stderr
    assert len(run.state_polls) == 2
    assert run.sleeps == ["5"]
    assert "waiting for tr_generation_by_end backfill (state=unknown)" in run.stderr
    assert "tr_generation_by_end is read-write" in run.stderr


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
    assert run.state_polls == []
    assert run.sleeps == []


@pytest.mark.parametrize(
    ("present", "expected_snippets", "absent_snippets"),
    [
        (
            (),
            [
                "CREATE TABLE tr_generation (",
                "end_shard INT64 AS (MOD(MOD(FARM_FINGERPRINT(generation_id), 16) + 16, 16))",
                EXPECTED_OLD_INDEX_DDL,
                EXPECTED_END_INDEX_DDL,
                "would wait for tr_generation_by_end to become read-write",
            ],
            ["ALTER TABLE tr_generation ADD COLUMN"],
        ),
        (
            ("table", "old_index"),
            [
                EXPECTED_COLUMN_DDL,
                EXPECTED_END_INDEX_DDL,
                "would wait for tr_generation_by_end to become read-write",
            ],
            ["CREATE TABLE tr_generation", EXPECTED_OLD_INDEX_DDL],
        ),
        (
            ("table", "column", "old_index", "end_index"),
            [
                "tr_generation exists",
                "tr_generation.end_shard exists",
                "tr_generation_by_terminal_at exists",
                "tr_generation_by_end exists",
                "would wait for tr_generation_by_end to become read-write",
            ],
            ["dry-run DDL:"],
        ),
    ],
    ids=["nothing-there", "table-and-old-index", "all-there"],
)
def test_dry_run_without_apply_prints_plan_and_mutates_nothing(
    tmp_path: Path,
    present: tuple[str, ...],
    expected_snippets: list[str],
    absent_snippets: list[str],
) -> None:
    run = _run_migration(tmp_path, apply=False, present=present)
    assert run.returncode == 0, run.stderr
    assert run.ddl_statements == []
    assert run.state_polls == []
    assert run.sleeps == []
    for snippet in expected_snippets:
        assert snippet in run.stderr
    for snippet in absent_snippets:
        assert snippet not in run.stderr
