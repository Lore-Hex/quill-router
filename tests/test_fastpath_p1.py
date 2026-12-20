"""P1's run, held to what the nodes carry for it (the release workflow, the
startup script, the load mix)."""

from __future__ import annotations

import base64
import fcntl
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# The pinned-source checks may fetch into the same shallow checkout.
pytestmark = pytest.mark.xdist_group("fastpath-pinned-source")


def test_release_ships_the_load_generator_and_its_mix() -> None:
    workflow = (ROOT / ".github" / "workflows" / "fastpath-release.yml").read_text(encoding="utf-8")
    assert '-o "$out/loadgen" ./cmd/loadgen' in workflow
    assert '-o "$out/fastpathwatch" ./cmd/fastpathwatch' in workflow
    assert 'cp testdata/load-mix.json "$out/load-mix.json"' in workflow
    assert "sha256sum fastpath fastpathctl loadgen fastpathwatch load-mix.json > SHA256SUMS" in workflow
    assert "for file in fastpath fastpathctl loadgen fastpathwatch load-mix.json SHA256SUMS; do" in workflow


def test_node_installs_the_load_generator_when_the_release_carries_it() -> None:
    script = (ROOT / "infra" / "fastpath_node_startup.sh.tftpl").read_text(encoding="utf-8")
    assert "for tool in loadgen fastpathwatch load-mix.json; do" in script
    # A release from before P1 has none of them; the node still runs.
    assert "carries no $tool; P1's tools are not installed" in script
    assert script.index("for tool in loadgen") < script.index('echo "$release" > /opt/fastpath/release')


def test_load_mix_is_a_histogram_the_generator_takes() -> None:
    mix = json.loads((ROOT / "fastpath" / "testdata" / "load-mix.json").read_text(encoding="utf-8"))
    assert 0 <= mix["stream_share"] <= 1 and 0 <= mix["refund_share"] <= 1
    for name in ("heartbeats", "estimates", "bill_permill"):
        weights = mix[name]
        assert weights and all(w["value"] >= 0 and w["weight"] > 0 for w in weights), name
        assert abs(sum(w["weight"] for w in weights) - 1) < 0.01, name
    assert all(w["value"] >= 1 for w in mix["estimates"])
    # The generator takes no field but the mix's, so where the numbers come
    # from, and which are assumed until measured, is the runbook's to say.
    assert set(mix) == {"stream_share", "heartbeats", "refund_share", "estimates", "bill_permill"}
    runbook = (ROOT / "docs" / "runbooks" / "fastpath-p1.md").read_text(encoding="utf-8")
    assert "tr_reservation_by_terminal" in runbook and "assumptions" in runbook


def _commands(runbook: str) -> list[str]:
    """Every command line of the runbook, in the document's order: the lines
    of its fenced blocks and the inline commands in backticks that start
    with a path or a tool."""
    commands: list[tuple[int, str]] = []
    for block in re.finditer(r"```bash\n(.*?)```", runbook, re.S):
        at = block.start(1)
        for line in block.group(1).splitlines(keepends=True):
            if line.strip():
                commands.append((at, line.strip()))
            at += len(line)
    for inline in re.finditer(r"`((?:/opt/fastpath/|fastpathctl |loadgen |fastpathwatch |gcloud |uv run )[^`]*)`", runbook):
        commands.append((inline.start(), inline.group(1)))
    commands.sort(key=lambda c: c[0])
    return [command for _, command in commands]


def test_runbook_runs_the_load_under_the_watch_and_names_every_binary_by_its_path() -> None:
    runbook = (ROOT / "docs" / "runbooks" / "fastpath-p1.md").read_text(encoding="utf-8")
    commands = _commands(runbook)
    assert len(commands) >= 8, commands
    # No command starts with a bare binary: a fresh IAP login has no
    # /opt/fastpath on its PATH (curl is the image's, for the floor).
    for command in commands:
        assert not re.match(r"(fastpathctl|loadgen|fastpathwatch)\b", command), command
        assert re.match(r"(/opt/fastpath/|gcloud |uv run |curl |FRONT=)", command), command
    # The load runs only under the watch: one command, the watch's, with
    # every ceiling of P1's, and the generator after -run; no generator
    # runs on its own, in the background or by PID.
    watches = [c for c in commands if c.startswith("/opt/fastpath/fastpathwatch ")]
    loads = [c for c in commands if c.startswith("/opt/fastpath/loadgen ")]
    assert len(watches) == 1 and not loads and "-stop-pid" not in runbook and "$!" not in runbook
    watch = watches[0]
    for flag in ("-max-cpu 0.35", "-max-undelivered 1000", "-max-oldest 2m", "-overdue 5m", "-max-overdue 0",
                 "-max-spend $((FUNDED / 10))", "-subscriptions auditor,stager ",
                 "-workspace $WS", "-run /opt/fastpath/loadgen "):
        assert flag in watch, flag
    # The archives batch for up to a minute (`max_duration`) and their
    # writer is Pub/Sub's, so their message age is not the stage's: the
    # watch must not name them.
    assert "archive" not in watch
    load = watch.split("-run ", 1)[1]
    for flag in ("-workspace $WS", "-database $DB", "-mix /opt/fastpath/load-mix.json", "-rate 1", "-front $FRONT"):
        assert flag in load, flag
    # The front doors are read from the nodes, never written down: a node
    # keeps its IP only until it is replaced.
    assert not re.search(r"10\.128\.\d+\.\d+", runbook)
    (front,) = [c for c in commands if c.startswith("FRONT=")]
    assert "FROM tr_fastpath_member WHERE state = 'serving' AND 'frontdoor' IN UNNEST(roles)" in front
    # Before the first run, in this order: the override that puts the
    # workspace at the tier, and the role the watch's Monitoring reads
    # need, both before the watch's command; before the rate rises, each
    # stop exercised.
    override = next(i for i, c in enumerate(commands)
                    if "scripts/provision_fastpath_p1_workspace.py" in c and "--apply" in c)
    # The audit's baseline is what the provisioner printed the rows hold,
    # an owned workspace's earlier funding included: never a figure the
    # runbook wrote down.
    assert re.search(r"`FUNDED` the `credits_total_microdollars` the\s+provisioner printed", runbook)
    assert "prints the workspace's ID and `credits_total_microdollars`" in runbook
    assert "FUNDED=100000000" not in runbook and not re.search(r"`100000000` micro-credits,\s+the `-funded`", runbook)
    role = next(i for i, c in enumerate(commands) if "roles/monitoring.viewer" in c and "tr-fastpath-node@" in c)
    assert max(override, role) < commands.index(watch)
    exercised = runbook.index("the stops P1 can produce are exercised once")
    raised = re.search(r"raises\s+`-rate` by a step", runbook)
    assert raised is not None and raised.start() > exercised
    # The exercises breach once the generator runs, each confirmed by the
    # generations sent and the watch naming the load; a lost view at the
    # start starts no load, exit 1, and no stop to confirm by status; the
    # CPU ceiling is not exercised in production.
    exercises = runbook[exercised:raised.start()]
    for phrase in ("`-max-spend 1`", "the generation log named by `-log` has a line before", '(`"load": "exited"`)',
                   "status $WS` at exit 0", "A lost view: the one `-run` gives, at the start", "exits 1 before any",
                   "not exercised live, a stated deviation", "The CPU ceiling", "The backlog and pending-work ceilings",
                   "stopping one node's `fastpath` unit leaves the other"):
        assert phrase in exercises, phrase
    # No exercise waits on the report, which comes only once the load has
    # ended, and none stops a node's unit as if that stopped a worker.
    for phrase in ("-max-cpu 0.01", "once the report shows generations", "`systemctl stop`"):
        assert phrase not in runbook, phrase


def test_commands_keep_their_order_within_a_block() -> None:
    doc = "```bash\nuv run b\ngcloud a\n/opt/fastpath/c\n```\n`/opt/fastpath/d`\n"
    assert _commands(doc) == ["uv run b", "gcloud a", "/opt/fastpath/c", "/opt/fastpath/d"]


def test_node_ships_its_journal_to_cloud_logging() -> None:
    """The unit writes its alerts as structured JSON to journald; W7's
    alerting reads them in Cloud Logging, so the node runs the Ops Agent
    with a journald receiver whose parser reads the journal's MESSAGE and
    whose fields processor names the unit (P1's second run
    found the alerts stopping in journald), behind a filter that drops the
    agent's own parse warnings. The agent is set up before the
    release is looked up, so a node with no release still ships its journal,
    and restarted on its configuration, its logging collector seen running,
    before the unit starts."""
    import yaml

    script = (ROOT / "infra" / "fastpath_node_startup.sh.tftpl").read_text(encoding="utf-8")
    assert "add-google-cloud-ops-agent-repo.sh" in script and "--also-install" in script
    config = yaml.safe_load(_agent_heredoc(script))
    logging = config["logging"]
    receiver = next(iter(logging["receivers"].values()))
    assert receiver == {"type": "systemd_journald"}
    parser = logging["processors"]["fastpath_json"]
    assert parser == {"type": "parse_json", "field": "MESSAGE"}
    fields = logging["processors"]["fastpath_fields"]
    assert fields["type"] == "modify_fields"
    # The unit is always in a journal record, and the entry's severity is
    # the journal's priority (a severity in the JSON, the agent's special
    # field included, is outranked by it), so the service writes its alerts
    # with the err priority prefix systemd reads, and the agent moves no
    # severity.
    assert set(fields["fields"]) == {'labels."unit"'}
    assert fields["fields"]['labels."unit"'] == {"move_from": "jsonPayload._SYSTEMD_UNIT"}
    service = (ROOT / "fastpath" / "internal" / "service" / "service.go").read_text(encoding="utf-8")
    assert '"<3>"+string(line)' in service and '"logging.googleapis.com/severity"' not in service
    pipeline = logging["service"]["pipelines"]["fastpath"]
    assert pipeline == {
        "receivers": list(logging["receivers"]),
        "processors": ["fastpath_agent_parse_warnings", "fastpath_json", "fastpath_fields"],
    }
    # The agent drops each of its own warnings that a line was not JSON
    # before parse_json, so it never warns about it again; one rule, scoped
    # to the collector's unit, which no line of the service carries
    # (tests/test_logging_sampling.py checks it against the lines).
    warnings = logging["processors"]["fastpath_agent_parse_warnings"]
    assert set(warnings) == {"type", "match_any"} and warnings["type"] == "exclude_logs"
    (rule,) = warnings["match_any"]
    assert rule.startswith('jsonPayload._SYSTEMD_UNIT = "google-cloud-ops-agent-opentelemetry-collector.service" AND ')
    # The YAML reads the rule as it is written: a single-quoted scalar with
    # no quote doubled in it (test_the_agent_config_is_written_as_it_stands
    # checks the template and bash leave the heredoc as it is).
    assert f"\n      - '{rule}'\n" in _agent_heredoc(script) and "'" not in rule
    # Order: install, then the configuration written, then the agent
    # restarted on it and its collector seen running, then the release
    # looked up (and its early exit), then the unit started.
    order = [script.index(step) for step in (
        "--also-install", "/etc/google-cloud-ops-agent/config.yaml <<'AGENT'", "systemctl restart google-cloud-ops-agent",
        "if ! collector_running; then", 'release="$(', 'if [ -z "$release" ]', "systemctl enable --now fastpath")]
    assert order == sorted(order), order


_AGENT_OPEN = "cat > /etc/google-cloud-ops-agent/config.yaml <<'AGENT'\n"


def _agent_heredoc(script: str) -> str:
    """The Ops Agent's configuration as the template holds it: the heredoc's
    body, the text between its quoted delimiters."""
    assert script.count(_AGENT_OPEN) == 1
    start = script.index(_AGENT_OPEN) + len(_AGENT_OPEN)
    return script[start:script.index("\nAGENT\n", start)]


def test_the_agent_config_is_written_as_it_stands() -> None:
    """The template renders the heredoc unchanged (no interpolation in it),
    and bash, its delimiter quoted, writes it byte for byte: run as the
    node runs it, with names in the environment that an unquoted delimiter
    would expand, the file holds the heredoc's text."""
    script = (ROOT / "infra" / "fastpath_node_startup.sh.tftpl").read_text(encoding="utf-8")
    body = _agent_heredoc(script)
    assert "${" not in body and "%{" not in body
    start = script.index(_AGENT_OPEN)
    block = script[start:script.index("\nAGENT\n", start) + len("\nAGENT\n")]
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "config.yaml"
        bash = shutil.which("bash")
        assert bash
        ran = subprocess.run(  # noqa: S603 - bash on the repository's own script
            [bash, "-c", "set -euo pipefail\n" + block.replace("/etc/google-cloud-ops-agent/config.yaml", '"$OUT"', 1)],
            capture_output=True, text=True, check=False,
            env={"PATH": "/usr/bin:/bin", "OUT": str(out), "HOME": "/nonexistent", "unit": "x", "jsonPayload": "x"},
        )
        assert ran.returncode == 0, ran.stderr
        assert out.read_text(encoding="utf-8") == body + "\n"


def test_a_dollar_in_a_quoted_heredoc_is_written_as_it_stands() -> None:
    """The check above is not vacuous: bash expands a `$` under an unquoted
    delimiter and leaves it under a quoted one."""
    bash = shutil.which("bash")
    assert bash
    for delimiter, expected in (("AGENT", "x-y\n"), ("'AGENT'", "x-$HOME\n")):
        ran = subprocess.run(  # noqa: S603 - bash on a fixed string
            [bash, "-c", f"cat <<{delimiter}\nx-$HOME\nAGENT\n"],
            capture_output=True, text=True, check=True, env={"PATH": "/usr/bin:/bin", "HOME": "y"},
        )
        assert ran.stdout == expected, delimiter


def _run_collector_check(
    tmp_path: Path, active: list[str], restarts: list[str],
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """The startup script's wait for the agent's logging collector, run by
    bash with systemctl answering from the lists in turn (the last answer
    repeating), sleep recorded rather than slept. Returns the run and the
    calls made, in order."""
    script = (ROOT / "infra" / "fastpath_node_startup.sh.tftpl").read_text(encoding="utf-8")
    start = script.index("collector_running() {")
    block = script[start:script.index('release="$(', start)]
    # Rendered as it stands: the block has no template interpolation.
    assert "${" not in block and "%{" not in block
    (tmp_path / "active").write_text("\n".join(active) + "\n", encoding="utf-8")
    (tmp_path / "restarts").write_text("\n".join(restarts) + "\n", encoding="utf-8")
    stub = (
        # Counters live in files: each answer is read in a subshell.
        'answer() { local n; n=$(( $(cat "$STUB/$1.n" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$STUB/$1.n"; '
        'sed -n "${n}p" "$STUB/$1" | grep . || tail -n 1 "$STUB/$1"; }\n'
        'systemctl() { echo "systemctl $*" >> "$STUB/calls"; case "$1" in '
        'is-active) [ "$(answer active)" = active ] ;; '
        'show) answer restarts ;; '
        '*) return 1 ;; esac; }\n'
        'sleep() { echo "sleep $1" >> "$STUB/calls"; }\n'
        "systemd-cat() { cat >&2; }\n"
    )
    bash = shutil.which("bash")
    assert bash
    ran = subprocess.run(  # noqa: S603 - bash on the repository's own script
        [bash, "-c", "set -euo pipefail\n" + stub + block + "echo reached\n"],
        capture_output=True, text=True, check=False, env={"PATH": "/usr/bin:/bin", "STUB": str(tmp_path)},
    )
    calls = (tmp_path / "calls").read_text(encoding="utf-8").splitlines() if (tmp_path / "calls").exists() else []
    return ran, calls


_COLLECTOR = "google-cloud-ops-agent-opentelemetry-collector.service"


def _slept(calls: list[str]) -> int:
    return sum(int(call.split()[1]) for call in calls if call.startswith("sleep "))


def test_the_script_goes_on_once_the_agents_collector_is_running(tmp_path: Path) -> None:
    """A collector running, and still running with no restart after the
    wait, lets the script go on to the release; so does one that comes up
    after a few looks."""
    ran, calls = _run_collector_check(tmp_path, ["active"], ["0"])
    assert (ran.returncode, ran.stdout, ran.stderr) == (0, "reached\n", "")
    assert calls == [
        f"systemctl is-active --quiet {_COLLECTOR}", f"systemctl show -p NRestarts --value {_COLLECTOR}",
        "sleep 10",
        f"systemctl is-active --quiet {_COLLECTOR}", f"systemctl show -p NRestarts --value {_COLLECTOR}",
    ]
    late = tmp_path / "late"
    late.mkdir()
    ran, calls = _run_collector_check(late, ["activating", "activating", "inactive", "active"], ["2"])
    assert (ran.returncode, ran.stdout, ran.stderr) == (0, "reached\n", "")
    assert calls.count(f"systemctl is-active --quiet {_COLLECTOR}") == 5


@pytest.mark.parametrize(("case", "active", "restarts"), [
    # Never comes up (failed to start, or the start limit reached).
    ("never", ["failed"], ["0"]),
    # Keeps exiting and being restarted: running at each look, but its
    # restart count moves between them.
    ("restarting", ["active"], [str(n) for n in range(100)]),
    # Comes up, then exits during the wait and stays down.
    ("exits", ["active", "inactive"], ["0"]),
])
def test_the_script_stops_when_the_agents_collector_is_not_running(
    tmp_path: Path, case: str, active: list[str], restarts: list[str],
) -> None:
    """A collector not running, or not staying up, stops the script before
    the release is read, with the reason in the node's journal, after a
    bounded wait."""
    ran, calls = _run_collector_check(tmp_path, active, restarts)
    assert ran.returncode == 1, case
    assert "reached" not in ran.stdout, case
    assert "logging collector (google-cloud-ops-agent-opentelemetry-collector) is not running" in ran.stderr, case
    assert "the startup script stops here" in ran.stderr, case
    assert calls.count(f"systemctl is-active --quiet {_COLLECTOR}") >= 20, case
    assert 60 <= _slept(calls) <= 300, (case, _slept(calls))
    assert all(call.split()[-1] == _COLLECTOR for call in calls if call.startswith("systemctl ")), case


# Exact boolean spellings accepted by Go's strconv.ParseBool.
_GO_BOOL_TRUE = frozenset({"1", "t", "T", "TRUE", "true", "True"})
_GO_BOOL_FALSE = frozenset({"0", "f", "F", "FALSE", "false", "False"})
_FLAGS_VAR = re.compile(r"^\$(?:\{[a-z][a-z0-9_]*_flags\}|[a-z][a-z0-9_]*_flags)$")


def _unit_flag_entries(script: str) -> list[tuple[str, str | None, str | None]]:
    """Every flag the unit's ExecStart (and edge_flags) passes, in order, as
    (name, separator, value) under Go's flag syntax."""
    import shlex

    lines = script.splitlines()
    starts = [i for i, line in enumerate(lines) if re.match(r"^ExecStart=/opt/fastpath/fastpath(?:\s|$)", line)]
    assert len(starts) == 1, starts
    i = starts[0]
    parts = [lines[i].removeprefix("ExecStart=")]
    while parts[-1].endswith("\\"):
        parts[-1] = parts[-1][:-1]
        i += 1
        assert i < len(lines), "ExecStart line continuation reaches end of script"
        parts.append(lines[i])
    raw_tokens = shlex.split(" ".join(parts))
    assert raw_tokens and raw_tokens[0] == "/opt/fastpath/fastpath", raw_tokens

    # Flags the script adds from the instance's metadata (the edge's) are
    # the unit's too, on a node given them.
    edge_tokens: list[str] = []
    for line in lines:
        matched = re.match(r"^\s*edge_flags=(.+)$", line)
        if not matched:
            continue
        rhs = " ".join(shlex.split(matched.group(1), comments=True))
        edge_tokens.extend(tok for tok in shlex.split(rhs) if tok not in ("$edge_flags", "${edge_flags}"))

    tokens: list[str] = []
    expanded_edge = False
    for tok in raw_tokens[1:]:
        if tok in ("$edge_flags", "${edge_flags}"):
            tokens.extend(edge_tokens)
            expanded_edge = True
        else:
            tokens.append(tok)
    if edge_tokens and not expanded_edge:
        tokens.extend(edge_tokens)

    entries: list[tuple[str, str | None, str | None]] = []
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if _FLAGS_VAR.match(tok):
            idx += 1
            continue
        if tok == "--":
            if idx + 1 < len(tokens):
                raise ValueError(f"arguments after '--' in ExecStart: {tokens[idx + 1:]!r}")
            break
        if len(tok) < 2 or tok[0] != "-":
            raise ValueError(f"unexpected argument in ExecStart: {tok!r}")
        body = tok[2:] if tok[1] == "-" else tok[1:]
        if not body or body[0] in ("-", "="):
            raise ValueError(f"bad flag syntax in ExecStart: {tok!r}")
        if "=" in body:
            name, value = body.split("=", 1)
            entries.append((name, "=", value))
            idx += 1
            continue
        name = body
        if idx + 1 < len(tokens) and not tokens[idx + 1].startswith("-") and not _FLAGS_VAR.match(tokens[idx + 1]):
            entries.append((name, " ", tokens[idx + 1]))
            idx += 2
        else:
            entries.append((name, None, None))
            idx += 1
    return entries


def _unit_flags(script: str) -> set[str]:
    """The flags the unit's ExecStart passes the command."""
    return {name for name, _, _ in _unit_flag_entries(script)}


def _unit_bool_flag(script: str, name: str, *, default: bool = False) -> tuple[bool, int]:
    """The effective value Go's flag parser ends with for boolean flag `name`
    in the unit's ExecStart, and how many times the flag occurs. Raises
    ValueError for any syntax or boolean spelling Go's flag package refuses."""
    values: list[bool] = []
    for flag_name, sep, raw in _unit_flag_entries(script):
        if flag_name != name:
            continue
        if sep is None:
            values.append(True)
        elif sep == "=":
            if raw in _GO_BOOL_TRUE:
                values.append(True)
            elif raw in _GO_BOOL_FALSE:
                values.append(False)
            else:
                raise ValueError(f"invalid boolean value {raw!r} for -{name}")
        else:
            raise ValueError(f"boolean flag -{name} cannot take separate argument {raw!r}")
    return (values[-1] if values else default), len(values)


def _command_flags(source: str) -> set[str]:
    """The flags the command's main.go declares, on the command line or on
    a flag set a helper is given (fs)."""
    return set(re.findall(r'(?:flag|fs)\.\w+\((?:[^,"()]+, )?"([a-z][a-z0-9-]*)"', source))


def _source_at(commit: str, path: str) -> str:
    """The file at the commit, fetched when the checkout is shallow."""
    show = ["git", "-C", str(ROOT), "show", f"{commit}:{path}"]
    shown = subprocess.run(show, capture_output=True, text=True)  # noqa: S603 - git on the pinned SHA
    if shown.returncode != 0:
        # pytest-xdist workers share the checkout, and two fetches at once
        # collide on .git/shallow.lock (exit 128 on CI). One fetch at a
        # time; a worker that waited finds the commit already fetched.
        with (Path(tempfile.gettempdir()) / "tr-p1-fetch.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            shown = subprocess.run(show, capture_output=True, text=True)  # noqa: S603 - as above
            if shown.returncode != 0:
                fetch = ["git", "-C", str(ROOT), "fetch", "--depth=1", "origin", commit]
                subprocess.run(fetch, check=True)  # noqa: S603 - git on the pinned SHA
                shown = subprocess.run(show, capture_output=True, text=True, check=True)  # noqa: S603 - as above
    return shown.stdout


def test_the_unit_passes_only_flags_the_pinned_release_takes() -> None:
    """The node starts the pinned release's command with the unit's flags:
    one that command does not take stops it before either role starts, on
    both nodes, restarted into the same refusal. So the unit's flags are
    held to the pinned command's, not HEAD's (docs/runbooks/fastpath-deploy.md)."""
    script = (ROOT / "infra" / "fastpath_node_startup.sh.tftpl").read_text(encoding="utf-8")
    pinned = re.search(r'fastpath_release\s*=\s*"([0-9a-f]{40})"', (ROOT / "infra" / "fastpath.tf").read_text())
    assert pinned
    passed = _unit_flags(script)
    assert {"roles", "address", "database"} <= passed
    taken = _command_flags(_source_at(pinned.group(1), "fastpath/cmd/fastpath/main.go"))
    assert passed <= taken, sorted(passed - taken)
    deploy = (ROOT / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8")
    assert "## A flag the unit passes" in deploy
    assert "two releases, and no flag" in " ".join(deploy.split())  # wherever its lines break


@pytest.mark.parametrize(("args", "expected"), [
    # Absent flag returns its default and zero occurrences.
    ("-roles admission", (False, 0)),
    ("-roles admission --", (False, 0)),
    ("-roles admission -Write-Settles", (False, 0)),
    # Bare flag and every true spelling Go's strconv.ParseBool accepts.
    ("-roles admission -write-settles", (True, 1)),
    ("-roles admission --write-settles", (True, 1)),
    ("-roles admission -write-settles --", (True, 1)),
    ("-roles admission -write-settles $snapshot_flags", (True, 1)),
    ("-roles admission -write-settles=1", (True, 1)),
    ("-roles admission -write-settles=t", (True, 1)),
    ("-roles admission -write-settles=T", (True, 1)),
    ("-roles admission -write-settles=TRUE", (True, 1)),
    ("-roles admission -write-settles=true", (True, 1)),
    ("-roles admission -write-settles=True", (True, 1)),
    ("-roles admission --write-settles=true", (True, 1)),
    ("-roles admission --write-settles=1", (True, 1)),
    # Every false spelling Go's strconv.ParseBool accepts.
    ("-roles admission -write-settles=0", (False, 1)),
    ("-roles admission -write-settles=f", (False, 1)),
    ("-roles admission -write-settles=F", (False, 1)),
    ("-roles admission -write-settles=FALSE", (False, 1)),
    ("-roles admission -write-settles=false", (False, 1)),
    ("-roles admission -write-settles=False", (False, 1)),
    ("-roles admission --write-settles=false", (False, 1)),
    ("-roles admission --write-settles=0", (False, 1)),
    # Multiple occurrences: last one wins and every occurrence is counted.
    ("-roles admission \\\n  -write-settles \\\n  -write-settles=false", (False, 2)),
    ("-roles admission -write-settles -write-settles=false", (False, 2)),
    ("-roles admission \\\n  -write-settles=false \\\n  -write-settles", (True, 2)),
    ("-roles admission -write-settles -write-settles=0 --write-settles=T", (True, 3)),
    ("-roles admission -write-settles -write-settles", (True, 2)),
])
def test_unit_bool_flag_follows_go_flag_rules(args: str, expected: tuple[bool, int]) -> None:
    """Boolean flag parsing matches Go's flag package and strconv.ParseBool."""
    unit = f"[Service]\nExecStart=/opt/fastpath/fastpath {args}\nKillSignal=SIGTERM\n"
    assert _unit_bool_flag(unit, "write-settles") == expected


def test_unit_bool_flag_reads_default_and_edge_overrides() -> None:
    """Absent flags return the given default, and edge_flags overrides in place."""
    unit = "[Service]\nExecStart=/opt/fastpath/fastpath \\\n  -roles admission\nKillSignal=SIGTERM\n"
    assert _unit_bool_flag(unit, "compare-records", default=True) == (True, 0)
    overridden = (
        'edge_flags="-edge-address $x:8081 -write-settles=false"\n'
        "[Service]\nExecStart=/opt/fastpath/fastpath \\\n  -write-settles \\\n  -roles admission $edge_flags\n"
    )
    assert _unit_bool_flag(overridden, "write-settles") == (False, 2)
    assert _unit_flags(overridden) == {"write-settles", "roles", "edge-address"}
    inline = "[Service]\nExecStart=/opt/fastpath/fastpath --roles=admission -allowance-tier2 10000000 -write-settles\n"
    assert _unit_flags(inline) == {"roles", "allowance-tier2", "write-settles"}


@pytest.mark.parametrize("args", [
    "-roles admission -write-settles=",
    "-roles admission -write-settles=yes",
    "-roles admission -write-settles=no",
    "-roles admission -write-settles=on",
    "-roles admission -write-settles=off",
    "-roles admission -write-settles=2",
    "-roles admission -write-settles=tRuE",
    "-roles admission -write-settles=fAlSe",
    '-roles admission "-write-settles= true"',
    "-roles admission -write-settles=true=false",
    "-roles admission -write-settles=bogus -write-settles=true",
    "-roles admission ---write-settles",
    "-roles admission ---write-settles=true",
    "-roles admission -=true",
    "-roles admission --=true",
    "-roles admission -write-settles false",
    "-roles admission -write-settles true",
    "-roles admission -- -write-settles",
    "-roles admission -write-settles -- -write-settles=false",
    "-roles admission - -write-settles",
    "-roles admission extra -write-settles",
])
def test_unit_bool_flag_refuses_invalid_go_flag_syntax(args: str) -> None:
    """Any spelling or flag syntax Go's flag package or fastpath refuses is a fault."""
    unit = f"[Service]\nExecStart=/opt/fastpath/fastpath {args}\nKillSignal=SIGTERM\n"
    with pytest.raises(ValueError):
        _unit_bool_flag(unit, "write-settles")


_SNAPSHOT_ATTRIBUTES = (
    "fastpath-edge-snapshot-url",
    "fastpath-edge-snapshot-public-key",
    "fastpath-edge-snapshot-kid",
    "fastpath-edge-snapshot-plane",
    "fastpath-edge-shadow",
    "fastpath-edge-policy-url",
    "fastpath-edge-decide-shadow",
    "fastpath-edge-decide",
)

# The node's own decide cache wait in its metadata, exactly as
# infra/fastpath.tf merges it: the for_each entry's cache_wait, absent when "".
NODE_CACHE_WAIT = ('{ for name, value in { fastpath-edge-decide-cache-wait = each.value.cache_wait } '
                   ': name => value if value != "" }')


def _snapshot_flags(script: str) -> set[str]:
    """The flags the script adds for the edge's routing snapshot and shadow
    (E2), from the instance's metadata alone."""
    flags: set[str] = set()
    for line in script.splitlines():
        if "snapshot_flags=" in line:
            flags.update(re.findall(r"(?:^|[\s\"])-([a-z][a-z-]*)", line.split("snapshot_flags=", 1)[1]))
    return flags


def test_the_snapshot_flags_wait_for_metadata_and_a_release_that_takes_them() -> None:
    """The routing snapshot's flags reach the unit only from instance
    metadata, which infra/fastpath.tf sets on the nodes it names alone, so
    any other node polls and compares nothing. Once Terraform sets any of
    those attributes, the pinned release must take every flag they add, as
    for the edge's own."""
    script = (ROOT / "infra" / "fastpath_node_startup.sh.tftpl").read_text(encoding="utf-8")
    flags = _snapshot_flags(script)
    assert flags == {
        "edge-snapshot-url", "edge-snapshot-public-key", "edge-snapshot-kid", "edge-snapshot-plane", "edge-shadow",
        "edge-policy-url", "edge-decide-shadow", "edge-decide",
    }
    for attribute in _SNAPSHOT_ATTRIBUTES:
        assert f"$(attribute {attribute})" in script, attribute
    assert "-subscriptions auditor,stager $edge_flags $snapshot_flags" in script
    # Not among the unit's unconditional flags.
    assert not flags & _unit_flags(script)
    head = _command_flags((ROOT / "fastpath" / "cmd" / "fastpath" / "main.go").read_text(encoding="utf-8"))
    assert flags <= head, sorted(flags - head)
    tf = (ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8")
    if any(attribute in tf for attribute in _SNAPSHOT_ATTRIBUTES):
        pinned = re.search(r'fastpath_release\s*=\s*"([0-9a-f]{40})"', tf)
        assert pinned
        taken = _command_flags(_source_at(pinned.group(1), "fastpath/cmd/fastpath/main.go"))
        assert flags <= taken, sorted(flags - taken)


def _run_snapshot_block(
    script: str, upstream: str = "https://trusted-router-x.a.run.app", **attributes: str,
) -> subprocess.CompletedProcess[str]:
    """The startup script's routing snapshot block, run by bash with the
    instance's attributes given, the edge's upstream and flags set."""
    start = script.index('snapshot_url="$(attribute fastpath-edge-snapshot-url)"')
    block = script[start:script.index("install -d /opt/fastpath", start)]
    # Rendered as it stands: the block has no template interpolation.
    assert "${" not in block and "%{" not in block
    stub = (
        'attribute() { local name="A_${1//-/_}"; printf "%s" "${!name:-}"; }\n'
        "systemd-cat() { cat >&2; }\n"
        f'edge_upstream="{upstream}"\nedge_flags="-edge-address 10.0.0.1:8081"\n'
    )
    env = {"PATH": "/usr/bin:/bin", **{"A_" + name.replace("-", "_"): value for name, value in attributes.items()}}
    bash = shutil.which("bash")
    assert bash
    return subprocess.run(  # noqa: S603 - bash on the repository's own script
        [bash, "-c", "set -euo pipefail\n" + stub + block + 'printf "%s" "$snapshot_flags"'],
        capture_output=True, text=True, env=env, check=False,
    )


def test_the_script_refuses_a_snapshot_url_off_the_edges_upstream() -> None:
    """edge.New refuses a snapshot URL on another scheme or host than the
    upstream, which would end the whole process, admission included; the
    startup script refuses it first, and passes one on the upstream."""
    script = (ROOT / "infra" / "fastpath_node_startup.sh.tftpl").read_text(encoding="utf-8")
    key = "A" * 43
    given = {
        "fastpath-edge-snapshot-public-key": key,
        "fastpath-edge-snapshot-kid": "routing-snapshot-1",
        "fastpath-edge-snapshot-plane": "gcp/us-central1",
    }
    ok = _run_snapshot_block(
        script, **given, **{"fastpath-edge-snapshot-url": "https://trusted-router-x.a.run.app/internal/fastpath/routing-snapshot"},
        **{"fastpath-edge-shadow": "true"},
    )
    assert ok.returncode == 0, ok.stderr
    assert ok.stdout == (
        "-edge-snapshot-url https://trusted-router-x.a.run.app/internal/fastpath/routing-snapshot "
        f"-edge-snapshot-public-key {key} -edge-snapshot-kid routing-snapshot-1 -edge-snapshot-plane gcp/us-central1 "
        "-edge-shadow"
    )
    for url in (
        "https://elsewhere.example/internal/fastpath/routing-snapshot",
        "http://trusted-router-x.a.run.app/internal/fastpath/routing-snapshot",
        "https://trusted-router-x.a.run.app:8443/internal/fastpath/routing-snapshot",
        "https://trusted-router-x.a.run.app.elsewhere.example/internal/fastpath/routing-snapshot",
        "https:/trusted-router-x.a.run.app/x",
    ):
        refused = _run_snapshot_block(script, **given, **{"fastpath-edge-snapshot-url": url})
        assert refused.returncode == 1, url
        assert "not on the edge's upstream" in refused.stderr, (url, refused.stderr)
    # An upstream with userinfo, which the edge refuses beside a snapshot.
    userinfo = _run_snapshot_block(
        script, upstream="https://u@trusted-router-x.a.run.app", **given,
        **{"fastpath-edge-snapshot-url": "https://trusted-router-x.a.run.app/internal/fastpath/routing-snapshot"},
    )
    assert userinfo.returncode == 1 and "carries userinfo" in userinfo.stderr, userinfo.stderr
    # None set: nothing passed.
    none = _run_snapshot_block(script)
    assert none.returncode == 0 and none.stdout == "", none.stderr


def test_the_script_passes_the_edge_policy_and_decide_shadow_only_with_what_they_need() -> None:
    """The edge policy is polled on the edge's upstream with the snapshot's
    key, kid and plane, and the decide shadow decides from both (service.go
    refuses either without them, which would stop the whole process,
    admission included, restarted into the same refusal): the startup script
    refuses first, and passes them in the order the unit takes them."""
    script = (ROOT / "infra" / "fastpath_node_startup.sh.tftpl").read_text(encoding="utf-8")
    key = "A" * 43
    upstream = "https://trusted-router-x.a.run.app"
    snapshot = {
        "fastpath-edge-snapshot-url": f"{upstream}/internal/fastpath/routing-snapshot",
        "fastpath-edge-snapshot-public-key": key,
        "fastpath-edge-snapshot-kid": "routing-snapshot-1",
        "fastpath-edge-snapshot-plane": "gcp/us-central1",
    }
    flags = (
        f"-edge-snapshot-url {upstream}/internal/fastpath/routing-snapshot -edge-snapshot-public-key {key} "
        "-edge-snapshot-kid routing-snapshot-1 -edge-snapshot-plane gcp/us-central1"
    )
    policy = {"fastpath-edge-policy-url": f"{upstream}/internal/fastpath/edge-policy"}
    both = _run_snapshot_block(script, **snapshot, **policy, **{"fastpath-edge-decide-shadow": "true"})
    assert both.returncode == 0, both.stderr
    assert both.stdout == f"{flags} -edge-policy-url {upstream}/internal/fastpath/edge-policy -edge-decide-shadow"
    for off in ("false", ""):
        polled = _run_snapshot_block(script, **snapshot, **policy, **{"fastpath-edge-decide-shadow": off})
        assert polled.returncode == 0, polled.stderr
        assert polled.stdout == f"{flags} -edge-policy-url {upstream}/internal/fastpath/edge-policy"
    # The decide path (I2) rides the same way: after the shadow's flag, with
    # the policy, true, false or absent.
    decide = _run_snapshot_block(script, **snapshot, **policy, **{"fastpath-edge-decide": "true"})
    assert decide.returncode == 0, decide.stderr
    assert decide.stdout == f"{flags} -edge-policy-url {upstream}/internal/fastpath/edge-policy -edge-decide"
    both_on = _run_snapshot_block(
        script, **snapshot, **policy, **{"fastpath-edge-decide-shadow": "true", "fastpath-edge-decide": "true"},
    )
    assert both_on.returncode == 0, both_on.stderr
    assert both_on.stdout == (
        f"{flags} -edge-policy-url {upstream}/internal/fastpath/edge-policy -edge-decide-shadow -edge-decide"
    )
    for off in ("false", ""):
        polled = _run_snapshot_block(script, **snapshot, **policy, **{"fastpath-edge-decide": off})
        assert polled.returncode == 0, polled.stderr
        assert polled.stdout == f"{flags} -edge-policy-url {upstream}/internal/fastpath/edge-policy"
    refusals = [
        ({**snapshot, "fastpath-edge-decide-shadow": "true"}, "needs the edge policy's URL"),
        ({**snapshot, **policy, "fastpath-edge-decide-shadow": "yes"}, "fastpath-edge-decide-shadow is true, false"),
        ({**policy}, "need the routing snapshot"),
        ({"fastpath-edge-decide-shadow": "true"}, "need the routing snapshot"),
        ({**snapshot, "fastpath-edge-decide": "true"}, "decide path needs the edge policy's URL"),
        ({**snapshot, **policy, "fastpath-edge-decide": "yes"}, "fastpath-edge-decide is true, false"),
        ({"fastpath-edge-decide": "true"}, "need the routing snapshot"),
        ({**snapshot, "fastpath-edge-policy-url": f"{upstream}/internal/fastpath/edge-policy x"},
         "a routing snapshot or edge policy attribute holds a character the unit cannot carry"),
    ]
    for url in (
        "https://elsewhere.example/internal/fastpath/edge-policy",
        "http://trusted-router-x.a.run.app/internal/fastpath/edge-policy",
        "https://trusted-router-x.a.run.app:8443/internal/fastpath/edge-policy",
        "https:/trusted-router-x.a.run.app/x",
    ):
        refusals.append(({**snapshot, "fastpath-edge-policy-url": url}, "edge policy's URL is not on the edge's upstream"))
    for given, why in refusals:
        refused = _run_snapshot_block(script, **given)
        assert refused.returncode == 1, given
        assert why in refused.stderr, (given, refused.stderr)
    # Neither set: the snapshot alone, as before I1.
    alone = _run_snapshot_block(script, **snapshot, **{"fastpath-edge-decide-shadow": "false"})
    assert alone.returncode == 0 and alone.stdout == flags, alone.stderr


def test_the_snapshot_attributes_terraform_sets_pass_the_startup_script() -> None:
    """The attributes infra/fastpath.tf gives the snapshot's nodes, rendered
    as Terraform renders them, pass the startup script's own checks (all
    four, on the edge's upstream, characters the unit can carry) and turn
    the shadow on; a value the script refused would leave a new node
    stopped. Every node Terraform declares is given them."""
    tf = (ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8")
    script = (ROOT / "infra" / "fastpath_node_startup.sh.tftpl").read_text(encoding="utf-8")
    upstream = re.search(r'^\s*fastpath_edge_upstream\s*=\s*"([^"]+)"', tf, re.M)
    region = re.search(r'^\s*fastpath_region\s*=\s*"([^"]+)"', tf, re.M)
    assert upstream and region
    start = tf.index("fastpath_edge_snapshot = tomap({")
    block = tf[start:tf.index("})", start)]
    rendered = {
        name: value.replace("${local.fastpath_edge_upstream}", upstream.group(1))
        .replace("${local.fastpath_region}", region.group(1))
        for name, value in re.findall(r'^\s*(fastpath-edge-[a-z-]+)\s*=\s*"([^"]*)"', block, re.M)
    }
    assert set(rendered) == set(_SNAPSHOT_ATTRIBUTES), sorted(rendered)
    assert not any("${" in value for value in rendered.values()), rendered
    assert rendered["fastpath-edge-snapshot-plane"] == "gcp/us-central1"
    # The key and kid are the ones the control plane signs with (rollout.sh's
    # pin): a different valid key fails every verification, and a key that is
    # not 32 bytes stops the binary at start, admission and all.
    rollout = (ROOT / "scripts" / "deploy" / "rollout.sh").read_text(encoding="utf-8")
    for attribute, literal in (
        ("fastpath-edge-snapshot-public-key", "ROUTING_SNAPSHOT_PUBLIC_KEY"),
        ("fastpath-edge-snapshot-kid", "ROUTING_SNAPSHOT_KID"),
    ):
        pinned = re.search(rf'^{literal}="([^"]+)"$', rollout, re.M)
        assert pinned and rendered[attribute] == pinned.group(1), (attribute, pinned)
    key = rendered["fastpath-edge-snapshot-public-key"]
    assert len(base64.urlsafe_b64decode(key + "=" * (-len(key) % 4))) == 32, key
    assert rendered["fastpath-edge-decide-shadow"] in {"true", "false"}
    assert rendered["fastpath-edge-decide"] in {"true", "false"}
    ran = _run_snapshot_block(script, upstream=upstream.group(1), **rendered)
    assert ran.returncode == 0, ran.stderr
    assert ran.stdout == (
        f"-edge-snapshot-url {upstream.group(1)}/internal/fastpath/routing-snapshot "
        f"-edge-snapshot-public-key {rendered['fastpath-edge-snapshot-public-key']} "
        f"-edge-snapshot-kid {rendered['fastpath-edge-snapshot-kid']} -edge-snapshot-plane gcp/us-central1 -edge-shadow "
        f"-edge-policy-url {upstream.group(1)}/internal/fastpath/edge-policy"
        + (" -edge-decide-shadow" if rendered["fastpath-edge-decide-shadow"] == "true" else "")
        + (" -edge-decide" if rendered["fastpath-edge-decide"] == "true" else "")
    )
    # Every node: the for_each declares at least one, and the metadata merges
    # the snapshot's attributes in with no condition on the node's name.
    resource = tf[tf.index('resource "google_compute_instance" "fastpath_node"'):]
    resource = resource[:resource.index("\n}\n")]
    # Each entry names its zone, machine type and its own decide cache wait,
    # one shape for all: { zone = ..., machine_type = ..., cache_wait = ... }.
    for_each = re.search(r"^\s*for_each\s*=\s*\{\n(.*?)^\s*\}$", resource, re.M | re.S)
    assert for_each
    nodes = re.findall(r'^\s*"tr-fastpath-\d+"\s*=', for_each.group(1), re.M)
    placed = re.findall(
        r'^\s*"tr-fastpath-\d+"\s*=\s*\{\s*zone\s*=\s*"us-central1-[a-z]",\s*machine_type\s*=\s*"[a-z0-9-]+",'
        r'\s*cache_wait\s*=\s*"[^"]*"\s*\}$',
        for_each.group(1), re.M)
    assert nodes and len(placed) == len(nodes), (nodes, placed)
    # The node's own decide cache wait is the one attribute that depends on
    # the node, and it names nothing of the snapshot's; it merges in after
    # the fleet's, so it takes that value's place on that node alone
    # (test_fastpath_edge_decide_cache_wait.py).
    assert resource.count(NODE_CACHE_WAIT) == 1 and resource.count("each.value.cache_wait") == 1
    metadata = re.search(r"^\s*metadata\s*=\s*merge\(\{[^}]*\},\s*([^\n]*)\)$",
                         resource.replace(NODE_CACHE_WAIT, "NODE_CACHE_WAIT"), re.M)
    # The starved-leases, decide cache wait and settle log's hedge
    # attributes merge in after it, as unconditionally (each empty unless
    # set, test_fastpath_starved_leases.py,
    # test_fastpath_edge_decide_cache_wait.py and test_fastpath_settle_hedge.py).
    assert metadata and metadata.group(1).split(", ") == [
        "local.fastpath_edge_snapshot", "local.fastpath_starved_leases_metadata",
        "local.fastpath_edge_decide_cache_wait_metadata", "NODE_CACHE_WAIT",
        "local.fastpath_settle_hedge_metadata"], metadata


def test_the_snapshot_flags_are_found() -> None:
    """The control: the reader finds the flags in each line that adds them."""
    script = (
        'snapshot_flags="-edge-snapshot-url $u -edge-snapshot-kid $k"\n'
        '    true) snapshot_flags="$snapshot_flags -edge-shadow" ;;\n'
        'edge_flags="-edge-address $x"\n'
    )
    assert _snapshot_flags(script) == {"edge-snapshot-url", "edge-snapshot-kid", "edge-shadow"}


def test_a_flag_the_pinned_command_lacks_is_found() -> None:
    """The control: the check reads the unit's flags and the command's."""
    unit = "[Service]\nExecStart=/opt/fastpath/fastpath \\\n  -roles admission \\\n  -hold-boot\nKillSignal=SIGTERM\n"
    command = 'r := flag.String("roles", "", "")\nflag.BoolVar(&b, "boot", false, "")\nflag.Parse()\n'
    assert _unit_flags(unit) == {"roles", "hold-boot"}
    assert _command_flags(command) == {"roles", "boot"}
    assert _command_flags(command + '\tfs.Int64Var(&cfg.Floor, "floor", cfg.Floor, "")\n') == {"roles", "boot", "floor"}
    money = '\tfs.Var(service.Money{P: &cfg.Allowance}, "allowance", "")\n'
    assert _command_flags(command + money) == {"roles", "boot", "allowance"}
    tiered = '\tfs.Var(service.Money{P: &cfg.AllowanceTier2}, "allowance-tier2", "")\n'
    assert _command_flags(command + tiered) == {"roles", "boot", "allowance-tier2"}
    assert _unit_flags(unit) - _command_flags(command) == {"hold-boot"}
    given = 'edge_flags="-edge-address $x:8081 -edge-upstream $u"\n' + unit
    assert _unit_flags(given) == {"roles", "hold-boot", "edge-address", "edge-upstream"}
