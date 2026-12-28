"""scripts/deploy/retire_generation_time_index.sh against a database that is not there:
a gcloud that takes these commands whole and no other, and works out the script's own
questions on tables with the names of Spanner's."""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.patience import HANG

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = "scripts/deploy/retire_generation_time_index.sh"
OLD, NEW = "tr_generation_by_terminal_at", "tr_generation_by_end"
WHERE = {"GCP_PROJECT_ID": "a-project", "SPANNER_INSTANCE_ID": "an-instance", "SPANNER_DATABASE_ID": "a-database"}
# The time is this, and the counts of the hours to 12:00 are there.
NOW = "2026-12-28T12:00:40Z"

_GCLOUD = r"""
import datetime as dt, json, os, re, sqlite3, sys
from pathlib import Path

at = Path(os.environ["FAKE_STATE"])
state = json.loads(at.read_text())
flags = dict(word[2:].split("=", 1) for word in sys.argv[1:] if word.startswith("--"))
words = [word for word in sys.argv[1:] if not word.startswith("--")]
assert flags.pop("project") == "a-project" and flags.pop("instance") == "an-instance", sys.argv
assert words.pop() == "a-database" and len(sys.argv) == 1 + len(words) + 1 + len(flags) + 2, sys.argv
state["calls"].append(" ".join(words))
at.write_text(json.dumps(state))
if len(state["calls"]) == state["fails"]:
    # What a call has printed before it fails is no answer.
    print(state["said"])
    sys.exit(1)
if words == ["spanner", "databases", "ddl", "update"]:
    assert flags.keys() == {"ddl"}
    drops = re.fullmatch(r"(?i)\s*DROP\s+INDEX\s+(\w+)\s*", flags["ddl"])
    index = next(one for one in state["indexes"] if one[1] == drops[1])
    state["indexes"].remove(index)
    at.write_text(json.dumps(state))
    sys.exit()
assert words == ["spanner", "databases", "execute-sql"] and flags.keys() == {"sql", "format"}, sys.argv
assert flags["format"] == "value(rows[0])"
now = dt.datetime.fromisoformat(state["now"])
sql = re.sub(r"(?i)\bTIMESTAMP_SUB\s*\(\s*CURRENT_TIMESTAMP\s*\(\s*\)\s*,\s*INTERVAL\s+(\d+)\s+HOUR\s*\)",
             lambda found: repr((now - dt.timedelta(hours=int(found[1]))).strftime("%Y-%m-%dT%H:%M:%SZ")), flags["sql"])
sql = re.sub(r"(?i)\bIF\s*\(", "IIF(", sql)
database = sqlite3.connect(":memory:")
database.execute("ATTACH ':memory:' AS INFORMATION_SCHEMA")
database.execute("ATTACH ':memory:' AS SPANNER_SYS")
database.execute("CREATE TABLE INFORMATION_SCHEMA.INDEXES (table_name, index_name, index_state)")
database.execute("CREATE TABLE SPANNER_SYS.TABLE_OPERATIONS_STATS_HOUR (interval_end, table_name, read_query_count)")
database.executemany("INSERT INTO INFORMATION_SCHEMA.INDEXES VALUES (?, ?, ?)", state["indexes"])
database.executemany("INSERT INTO SPANNER_SYS.TABLE_OPERATIONS_STATS_HOUR VALUES (?, ?, ?)", state["hours"])
rows = database.execute(sql).fetchall()
if rows:
    assert len(rows[0]) == 1
    print(rows[0][0])
"""


def _hours(reads: dict[int, int], *, of: str = OLD, there: int = 8) -> list[list[Any]]:
    """The counts of an index's last hours, newest first, none read but those named."""
    return [[f"2026-12-28T{12 - back:02d}:00:00Z", of, reads.get(back, 0)] for back in range(there)]


def _run(tmp_path: Path, *, indexes: dict[str, str] | None = None, hours: list[list[Any]] | None = None,
         fails: int = 0, said: str = "", command: str = SCRIPT, env: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
    """How the script ends, and what is there then. `fails`: which call to gcloud does.
    It stops at a command that fails, as a workflow's step does."""
    state = tmp_path / "state.json"
    indexes = {OLD: "READ_WRITE", NEW: "READ_WRITE"} if indexes is None else indexes
    # Another table's indexes and counts tell nothing of this one.
    state.write_text(json.dumps({
        "now": NOW, "calls": [], "fails": fails, "said": said,
        "indexes": [["tr_generation", name, of] for name, of in indexes.items()] + [["another", "another_by_end", "PREPARE"]],
        "hours": [*(_hours({}) if hours is None else hours), *_hours(dict.fromkeys(range(8), 9), of="tr_generation"),
                  *_hours(dict.fromkeys(range(8), 9), of=NEW)],
    }))
    (tmp_path / "gcloud.py").write_text(_GCLOUD, encoding="utf-8")
    gcloud = tmp_path / "gcloud"
    gcloud.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -IS {shlex.quote(str(tmp_path / "gcloud.py"))} "$@"\n')
    gcloud.chmod(0o755)
    done = subprocess.run(  # noqa: S603 - the repository's own script with a local stand-in
        ["/bin/bash", "-ec", command], cwd=ROOT, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=HANG, check=False,
        env={"PATH": f"{tmp_path}:/usr/bin:/bin", "FAKE_STATE": str(state), **(WHERE if env is None else env)})
    assert "Traceback" not in done.stderr, done.stderr
    return done.returncode, json.loads(state.read_text())


def _there(state: dict[str, Any]) -> set[str]:
    return {name for table, name, _ in state["indexes"] if table == "tr_generation"}


def _dropped(tmp_path: Path, **given: Any) -> bool:
    """It drops the old index alone and ends well, or changes nothing and ends with 1."""
    ended, state = _run(tmp_path, **given)
    before = given.get("indexes") or {OLD: "READ_WRITE", NEW: "READ_WRITE"}
    changed = state["calls"].count("spanner databases ddl update")
    assert (ended, _there(state), changed) in ((0, set(before) - {OLD}, 1), (1, set(before), 0)), (ended, state)
    return ended == 0


def test_an_index_that_nothing_reads_is_dropped_and_only_once(tmp_path: Path) -> None:
    assert _dropped(tmp_path)
    ended, state = _run(tmp_path, indexes={NEW: "READ_WRITE"})
    assert ended == 0 and state["calls"] == ["spanner databases execute-sql"]


@pytest.mark.parametrize("back", range(4))
def test_one_read_in_the_last_four_hours_keeps_it(tmp_path: Path, back: int) -> None:
    assert not _dropped(tmp_path, hours=_hours({back: 1}))


def test_reads_of_long_ago_do_not_keep_it(tmp_path: Path) -> None:
    assert _dropped(tmp_path, hours=_hours({6: 2, 7: 2}))


@pytest.mark.parametrize("there", [0, 1, 3, 4])
def test_it_takes_four_hours_on_record(tmp_path: Path, there: int) -> None:
    assert _dropped(tmp_path, hours=_hours({}, there=there)) is (there == 4)


def test_an_hour_that_is_not_counted_yet_is_not_waited_for(tmp_path: Path) -> None:
    assert _dropped(tmp_path, hours=_hours({})[1:])


@pytest.mark.parametrize("state", [None, "PREPARE", "WRITE_ONLY", "WRITE_ONLY_CLEANUP", "WRITE_ONLY_VALIDATE_UNIQUE"])
def test_it_stays_until_the_new_one_can_be_read(tmp_path: Path, state: str | None) -> None:
    assert not _dropped(tmp_path, indexes={OLD: "READ_WRITE"} | ({NEW: state} if state else {}))


@pytest.mark.parametrize(("fails", "said"), [(1, "1"), (1, "0"), (2, "READ_WRITE"), (3, "unread")])
def test_a_question_that_fails_keeps_it_whatever_it_printed(tmp_path: Path, fails: int, said: str) -> None:
    ended, state = _run(tmp_path, fails=fails, said=said)
    assert ended != 0 and _there(state) == {OLD, NEW}
    assert state["calls"] == ["spanner databases execute-sql"] * fails


def test_a_drop_that_fails_is_told(tmp_path: Path) -> None:
    ended, state = _run(tmp_path, fails=4)
    assert ended != 0 and _there(state) == {OLD, NEW} and len(state["calls"]) == 4


@pytest.mark.parametrize("name", WHERE)
def test_it_asks_nothing_without_being_told_where(tmp_path: Path, name: str) -> None:
    ended, state = _run(tmp_path, env={key: value for key, value in WHERE.items() if key != name})
    assert ended != 0 and state["calls"] == []


@pytest.mark.parametrize("reads", [{}, {1: 2}])
def test_a_deploy_runs_it_once_every_region_serves_and_does_not_fail_by_it(tmp_path: Path, reads: dict[int, int]) -> None:
    jobs = yaml.safe_load((ROOT / ".github/workflows/deploy-production.yml").read_text(encoding="utf-8"))["jobs"]
    [(job, at, step)] = [(name, at, step) for name, job in jobs.items() for at, step in enumerate(job.get("steps", []))
                         if Path(SCRIPT).name in str(step.get("run"))]
    before = [one.get("name", "") for one in jobs[job]["steps"][:at]]
    assert job == "rollout-secondaries" and "Smoke test prod" in before
    # No condition: it is passed over if a step before it failed.
    assert step["continue-on-error"] is True and "if" not in step
    # What follows in the deploy does not wait long for a database that does not answer.
    assert 0 < step["timeout-minutes"] <= 10
    assert step["env"] == {"GCP_PROJECT_ID": "quill-cloud-proxy", "SPANNER_INSTANCE_ID": "trusted-router-nam6",
                           "SPANNER_DATABASE_ID": "trusted-router"}
    # The step is red when the index was left, though the deploy is not.
    assert _dropped(tmp_path, command=step["run"], env={name: WHERE[name] for name in step["env"]}, hours=_hours(reads)) is (not reads)
