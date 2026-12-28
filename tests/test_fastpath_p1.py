"""P1's run, held to what the nodes carry for it (the release workflow, the
startup script, the load mix)."""

from __future__ import annotations

import base64
import fcntl
import json
import os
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
    # In whatever order, the sums last. What is in the sums, and in which order,
    # tests/test_fastpath_release_integrity.py sees by making them.
    [*sent, last] = re.findall(r"for file in ([\w. -]+); do", workflow)[0].split()
    assert sorted(sent) == sorted(["fastpath", "fastpathctl", "loadgen", "fastpathwatch", "load-mix.json"]) and last == "SHA256SUMS"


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
        assert re.match(r"(/opt/fastpath/|gcloud |uv run |curl |systemctl |FRONT=)", command), command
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
    for flag in ("-workspace $WS", "-database $DB", "-mix /opt/fastpath/load-mix.json", "-rate 1", "-front $FRONT",
                 "-required-tier $TIER", "-floor $FLOOR", "-allowance-tier2 $ALLOWANCE2",
                 "-allowance-tier1 $ALLOWANCE1"):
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
    # The load machine's account holds nothing of the database or Monitoring
    # but for a run: each grant to it, of one database or for a role that has
    # no narrower scope, ends by itself.
    ends = "--condition=\"expression=request.time < timestamp('$END'),title=fastpath-load-run\""
    member = "--member=serviceAccount:tr-fastpath-loadgen@quill-cloud-proxy.iam.gserviceaccount.com"
    granted = [c for c in commands if "tr-fastpath-loadgen@" in c]
    assert granted == [
        "gcloud spanner databases add-iam-policy-binding trusted-router --instance=trusted-router-nam6"
        f" --project=quill-cloud-proxy {member} --role=projects/quill-cloud-proxy/roles/trustedRouterFastpathData {ends}",
        "gcloud projects add-iam-policy-binding quill-cloud-proxy"
        f" {member} --role=roles/monitoring.viewer {ends} --quiet",
    ]
    # Before the grants the start script is over and the release checked;
    # after them, and before the workspace is on, both rights are seen to work.
    started = commands.index("systemctl is-system-running --wait; systemctl show google-startup-scripts -p ActiveState --value")
    reads = next(i for i, c in enumerate(commands) if c.endswith('--sql="SELECT 1"'))
    views = next(i for i, c in enumerate(commands) if "monitoring.googleapis.com/v3/projects/quill-cloud-proxy" in c)
    enabled = commands.index("/opt/fastpath/fastpathctl -database $DB enable $WS")
    first, second = (commands.index(c) for c in granted)
    assert started < first < second < reads < views < commands.index(front) < enabled < commands.index(watch)
    assert (runbook.index("systemctl is-system-running --wait")
            < runbook.index("Then run the check of `/opt/fastpath/release`")
            < runbook.index(granted[0].split(" --instance")[0]))
    before = " ".join(runbook[runbook.index("## Before a run"):runbook.index("## Each run")].split())
    for phrase in (
        "A run of at most 128 a second can go from a serving node (\"Each run\"), and then nothing of this section is done.",
        "If one has not, remove whichever of step 3's bindings was made and stop the machine",
        "stop the watch, see that `pgrep -a 'loadgen|fastpathwatch'` on the machine prints nothing, turn the workspace off"
        " from a serving node with `disable $WS`, and only then remove the bindings and stop the machine.",
    ):
        assert phrase in before, phrase
    each = " ".join(runbook[runbook.index("## Each run"):].split())
    assert 'Stop if `echo "$FRONT"` shows nothing' in each
    assert "A watch that ends with exit 1 may have left the workspace on: turn it off with `disable $WS`" in each
    assert "If it had started the generator, the run is audited like any other." in each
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


def _active_terraform(text: str) -> str:
    """The configuration without its comments, wherever one begins: a block's can
    leave every line in place and none of them in force. A comment's sign in a
    string or a heredoc is text."""
    kept = r'<<-?\s*(?P<end>\w+)\n.*?\n\s*(?P=end)\b|"(?:\\.|[^"\\\n])*"'
    return re.sub(rf"(?P<kept>{kept})|/\*.*?\*/|(?:#|//)[^\n]*", lambda m: m["kept"] or "", text, flags=re.S)


def test_the_load_machine_has_its_own_account_and_is_off_between_runs() -> None:
    """The generator's machine does not hold the nodes' identity, which reads
    the envelope key and the gateway token and writes the database. Its own
    account reads the release bucket, and nothing in infra/ grants it more.
    An apply starts or stops it as the one switch says."""
    named = {}
    for path in sorted((ROOT / "infra").glob("*.tf")):
        text = _active_terraform(path.read_text(encoding="utf-8"))
        # An account's name is written whole, so the search below finds it.
        assert "tr-fastpath-$" not in text, path.name
        lines = [" ".join(line.split()) for line in text.splitlines() if re.search(r"fastpath\w*[_-]loadgen", line)]
        if lines:
            named[path.name] = lines
    # Every line of infra/ that names the machine or its account, the switch's
    # value apart: a grant, or a local that holds the account for one, is a
    # line more. The nodes' firewall names the account as a caller and grants
    # it nothing.
    switch = [line for line in named["fastpath.tf"] if re.fullmatch(r"fastpath_loadgen_running = (true|false)", line)]
    assert len(switch) == 1, switch
    named["fastpath.tf"].remove(switch[0])
    assert named == {"fastpath.tf": [
        "fastpath_loadgen = true",
        'resource "google_service_account" "fastpath_loadgen" {',
        'account_id = "tr-fastpath-loadgen"',
        'resource "google_storage_bucket_iam_member" "fastpath_releases_loadgen_reader" {',
        "member = google_service_account.fastpath_loadgen.member",
        'resource "google_compute_instance" "fastpath_loadgen" {',
        "count = local.fastpath_loadgen ? 1 : 0",
        'name = "tr-fastpath-loadgen"',
        'desired_status = local.fastpath_loadgen_running ? "RUNNING" : "TERMINATED"',
        "email = google_service_account.fastpath_loadgen.email",
        'echo "fastpath-loadgen: release $release failed verification: $1; nothing installed" | systemd-cat -t fastpath-loadgen -p err',
        "google_storage_bucket_iam_member.fastpath_releases_loadgen_reader,",
    ], "fastpath_door_firewall.tf": ["google_service_account.fastpath_loadgen.email,"]}, named
    tf = _active_terraform((ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8"))

    def block(kind: str, name: str) -> str:
        start = tf.index(f'resource "{kind}" "{name}" {{\n')
        return tf[start:tf.index("\n}\n", start)]

    assert re.findall(r"^  (\w+)\s*= (.+)$", block("google_storage_bucket_iam_member", "fastpath_releases_loadgen_reader"),
                      re.M) == [
        ("bucket", "google_storage_bucket.fastpath_releases.name"),
        ("role", '"roles/storage.objectViewer"'),
        ("member", "google_service_account.fastpath_loadgen.member"),
    ]
    machine = block("google_compute_instance", "fastpath_loadgen")
    assert re.findall(r"google_service_account\.(\w+)", machine) == ["fastpath_loadgen"]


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


# Go's flag package takes one dash or two.
_FLAG = re.compile(r"--?([a-z][a-z0-9-]*)(=.*)?")


def _unit_command(script: str) -> list[str]:
    """The words of the unit's ExecStart after the command, its continuation
    lines joined."""
    lines = script.splitlines()
    starts = [i for i, line in enumerate(lines) if line.startswith("ExecStart=/opt/fastpath/fastpath")]
    assert len(starts) == 1, starts
    i = starts[0]
    command = [lines[i]]
    while command[-1].endswith("\\"):
        i += 1
        command.append(lines[i])
    # As the script's unquoted heredoc joins them: the backslash and the line's
    # end go, and nothing takes their place, so a line that does not begin with
    # a space runs into the word before it.
    words = "".join(line.removesuffix("\\") for line in command).split()
    # The node's own command, whole: fastpathctl, beside it, begins the same.
    assert words[0] == "ExecStart=/opt/fastpath/fastpath", words[0]
    words = words[1:]
    # Each word is a flag, the one value of the flag before it, or a variable of
    # flags: the command refuses a word that is none of these.
    for before, word in zip(["-"] + words, words, strict=False):
        value_of_flag = bool(_FLAG.fullmatch(before)) and "=" not in before
        assert _FLAG.fullmatch(word) or re.fullmatch(r"\$[a-z_]+_flags", word) or value_of_flag, (before, word)
    return words


def _unit_sections(script: str) -> dict[str, list[tuple[str, str]]]:
    """The unit's assignments by the section that each is in, a continued line
    with the one it continues. systemd reads a directive in its own section
    only: one that is in another is ignored, with a warning that nobody sees."""
    unit = script[script.index("cat > /etc/systemd/system/fastpath.service <<UNIT\n"):]
    unit = unit[unit.index("\n") + 1: unit.index("\nUNIT\n")]
    # As the script's unquoted heredoc writes it: a backslash at a line's end
    # goes with the line's end, whatever the line is. So a comment that ends
    # in one takes the next line into itself, and a directive there is lost.
    assert "\\\\" not in unit
    written = unit.replace("\\\n", "")
    sections: dict[str, list[tuple[str, str]]] = {}
    name = ""
    for line in written.splitlines():
        if not line.strip() or line.lstrip().startswith(("#", ";")):
            continue
        header = re.fullmatch(r"\[(\w+)\]", line)
        if header:
            name = header.group(1)
            assert name not in sections, name
            sections[name] = []
            continue
        key, equals, value = line.partition("=")
        assert equals and name and key == key.strip(), line
        sections[name].append((key, value.strip()))
    return sections


def _flags_in(words: list[str]) -> list[str]:
    """The flags among a command's words, in either form (`-flag value` or
    `-flag=value`), each as often as it is given."""
    return [found.group(1) for word in words if (found := _FLAG.fullmatch(word))]


_FLAGS_VARIABLE = re.compile(r"\$([a-z_]+_flags)")


def _flag_assignments(script: str) -> dict[str, list[list[str]]]:
    """The words the script may set each variable of flags to. A variable of
    flags is written in three forms alone, on a line of its own or after a
    case's pattern: `name=""`, `name="-flag ..."` and `name="$name -flag ..."`,
    which adds to what it held. Any other line that names one reads it (`$name`):
    one that set it another way (`+=`, a command's output, `read`) would pass
    words that nothing here has seen."""
    sets: dict[str, list[list[str]]] = {}
    for line in script.splitlines():
        text = line.strip()
        if text.startswith("#") or not re.search(r"[a-z_]+_flags", text):
            continue
        found = re.fullmatch(r'(?:[a-z0-9|*]+\)\s*)?([a-z_]+_flags)="([^"]*)"(?:\s*;;)?', text)
        if not found:
            assert not re.search(r"(?<!\$)\b[a-z_]+_flags", text), text
            continue
        name, words = found.group(1), found.group(2).split()
        if words[:1] == ["$" + name]:
            words = words[1:]
            assert words, text
        assert not [word for word in words if _FLAGS_VARIABLE.fullmatch(word)], text
        sets.setdefault(name, []).append(words)
    return sets


def _unit_flags(script: str) -> set[str]:
    """The flags the unit's ExecStart passes the command, wherever on a line.
    The command takes the last of a flag given twice: none is."""
    given = _flags_in(_unit_command(script))
    assert len(set(given)) == len(given), given
    flags = set(given)
    # Flags the script adds from the instance's metadata (the edge's) are
    # the unit's too, on a node given them, however the line adds them.
    for words in _flag_assignments(script).get("edge_flags", []):
        flags.update(_flags_in(words))
    return flags


def _command_flags(source: str) -> set[str]:
    """The flags the command's main.go declares, on the command line or on
    a flag set a helper is given (fs)."""
    return set(_flag_takes_a_word(source))


def _flag_takes_a_word(source: str) -> dict[str, bool]:
    """The command's flags, and whether each takes the word after it. Go's flag
    package gives a boolean none: it is `-flag` alone, or `-flag=value`."""
    declared = re.findall(r'(?:flag|fs)\.(\w+)\((?:[^,"()]+, )?"([a-z][a-z0-9-]*)"', source)
    return {name: not kind.startswith("Bool") for kind, name in declared}


def _read_as_the_command(words: list[str], takes_a_word: dict[str, bool]) -> list[str]:
    """The flags among the words, read as Go's flag package reads them: a
    boolean takes no word after it, any other flag its `=value` or the next
    word, whatever that is. At a word that is neither a flag nor a flag's value
    the parse stops, and the command refuses what is left; a flag with its value
    gone takes the next flag for it. So each word is a flag that the command
    declares, the one value of the flag before it, or a variable of flags."""
    flags, left = [], list(words)
    while left:
        word = left.pop(0)
        if _FLAGS_VARIABLE.fullmatch(word):
            continue
        found = _FLAG.fullmatch(word)
        assert found, f"{word} is no flag, and the flag before it takes no word"
        name = found.group(1)
        assert name in takes_a_word, f"the command declares no -{name}"
        # Nothing after the `=` is a value too, and an empty one: the script
        # writes none.
        assert found.group(2) != "=", f"-{name} is given nothing"
        flags.append(name)
        if takes_a_word[name] and found.group(2) is None:
            assert left, f"-{name} has no value"
            value = left.pop(0)
            assert not _FLAG.fullmatch(value) and not _FLAGS_VARIABLE.fullmatch(value), f"-{name} takes {value}"
    return flags


def _every_unit_flag(script: str, takes_a_word: dict[str, bool]) -> list[str]:
    """Every flag the unit can pass, read as the command reads them: those
    written on its ExecStart and those of each variable it expands, which the
    script sets from the instance's metadata, each as often as it is given over
    them all. The variables it expands are the ones the script sets."""
    words = _unit_command(script)
    given = _read_as_the_command(words, takes_a_word)
    variables = [word[1:] for word in words if _FLAGS_VARIABLE.fullmatch(word)]
    assert variables and len(set(variables)) == len(variables), variables
    sets = _flag_assignments(script)
    assert sorted(sets) == sorted(variables), (sorted(sets), sorted(variables))
    for variable in variables:
        for value in sets[variable]:
            given += _read_as_the_command(value, takes_a_word)
    return given


def _source_at(commit: str, path: str) -> str:
    """The file at the commit, which is fetched if the checkout, as CI's, is without
    it. Only into a shallow checkout by depth: in a whole one that would cut off the
    history of every worktree at the commit."""
    git = ["git", "-C", str(ROOT)]

    def missing() -> bool:
        return subprocess.run([*git, "cat-file", "-e", f"{commit}^{{commit}}"], capture_output=True).returncode != 0  # noqa: S603 - git on the pinned SHA

    if missing():
        # pytest-xdist workers share the checkout, and two fetches at once
        # collide on .git/shallow.lock (exit 128 on CI). One fetch at a
        # time; a worker that waited finds the commit already fetched.
        with (Path(tempfile.gettempdir()) / "tr-p1-fetch.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if missing():
                shallow = subprocess.run([*git, "rev-parse", "--is-shallow-repository"], capture_output=True, text=True, check=True).stdout  # noqa: S603 - as above
                depth = ["--depth=1"] if shallow.strip() == "true" else []
                subprocess.run([*git, "fetch", *depth, "origin", commit], check=True)  # noqa: S603 - as above
    return subprocess.run([*git, "show", f"{commit}:{path}"], capture_output=True, text=True, check=True).stdout  # noqa: S603 - as above


def test_an_old_file_is_read_without_cutting_off_a_whole_checkouts_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # No setting of the machine's git, nor of a git command that runs these tests.
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    settings = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    for name in ("AUTHOR", "COMMITTER"):
        settings |= {f"GIT_{name}_NAME": "test", f"GIT_{name}_EMAIL": "test@example.com"}
    for name, value in settings.items():
        monkeypatch.setenv(name, value)

    def git(where: Path, *words: str) -> str:
        return subprocess.run(["git", "-C", str(where), *words], capture_output=True, text=True, check=True).stdout.strip()  # noqa: S603, S607

    def commit(text: str) -> str:
        (origin / "file").write_text(text, encoding="utf-8")
        git(origin, "add", "file")
        git(origin, "commit", "-q", "-m", text)
        return git(origin, "rev-parse", "HEAD")

    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q")
    older, newer = commit("older"), commit("newer")
    git(tmp_path, "clone", "-q", origin.as_uri(), "whole")
    git(tmp_path, "clone", "-q", "--depth=1", origin.as_uri(), "shallow")
    latest = commit("latest")

    def fetches() -> list[list[str]]:
        """The words of each fetch that a git command began since the checkout's turn."""
        events = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
        begun = {event["sid"]: event["argv"] for event in events if event["event"] == "start"}
        return [begun[event["sid"]] for event in events if event["event"] == "cmd_name" and event["name"] == "fetch"]

    for checkout, history, lacking in (("whole", 3, 1), ("shallow", 1, 2)):
        monkeypatch.setitem(globals(), "ROOT", tmp_path / checkout)
        trace = tmp_path / f"{checkout}.trace"
        monkeypatch.setenv("GIT_TRACE2_EVENT", str(trace))
        assert [_source_at(at, "file") for at in (older, newer, latest)] == ["older", "newer", "latest"]
        first = fetches()
        assert len(first) == lacking, checkout
        # What is there is not asked for again, nor is a file that its commit is without,
        # whether the remote answers or not.
        for remote in (origin, tmp_path / "nowhere"):
            git(tmp_path / checkout, "remote", "set-url", "origin", remote.as_uri())
            assert [_source_at(at, "file") for at in (older, newer, latest)] == ["older", "newer", "latest"]
            with pytest.raises(subprocess.CalledProcessError):
                _source_at(newer, "another")
        assert fetches() == first, checkout
        assert git(tmp_path / checkout, "rev-list", "--count", latest) == str(history), checkout
        # The whole one stays whole, however long its history is.
        if checkout == "whole":
            assert git(tmp_path / checkout, "rev-parse", "--is-shallow-repository") == "false"
            assert not [word for words in first for word in words if re.match("--(depth|deepen|shallow)", word)]


def test_the_unit_is_written_with_the_shells_values_and_one_command() -> None:
    """The script writes the unit through a heredoc whose word is not quoted,
    so the shell puts the node's address and each variable of flags into it.
    Quoted, the unit would hold their names, which systemd expands to nothing:
    the command would start with no address and none of the instance's flags."""
    script = (ROOT / "infra" / "fastpath_node_startup.sh.tftpl").read_text(encoding="utf-8")
    assert re.findall(r"^cat > /etc/systemd/system/fastpath\.service <<(.*)$", script, re.MULTILINE) == ["UNIT"]
    unit = script[script.index("cat > /etc/systemd/system/fastpath.service <<UNIT\n"):]
    unit = unit[: unit.index("\nUNIT\n")]
    # One command, and nothing run before or after it: a service that is not a
    # oneshot takes one ExecStart, and systemd refuses a unit that has two.
    assert re.findall(r"^\s*(Exec\w*)\s*=", unit, re.MULTILINE) == ["ExecStart"]
    assert re.findall(r"^\s*Type\s*=", unit, re.MULTILINE) == []
    # Each directive is in the section that systemd reads it in.
    sections = _unit_sections(script)
    assert list(sections) == ["Unit", "Service", "Install"]
    assert [key for key, _ in sections["Unit"]] == ["Description", "After", "Wants"]
    words = _unit_command(script)
    # The command is the one line that the shell writes of its lines, and each
    # other directive is still a line of its own.
    start, command = sections["Service"][0]
    assert start == "ExecStart" and command.split() == ["/opt/fastpath/fastpath", *words]
    assert sections["Service"][1:] == [
        ("KillSignal", "SIGTERM"), ("TimeoutStopSec", "60"), ("Restart", "on-failure"), ("RestartSec", "5"),
        # As a user of its own, with no capability and nothing to write.
        ("DynamicUser", "yes"), ("CapabilityBoundingSet", ""), ("PrivateDevices", "yes"),
        ("ProtectControlGroups", "yes"), ("ProtectKernelModules", "yes"), ("ProtectKernelTunables", "yes")]
    assert sections["Install"] == [("WantedBy", "multi-user.target")]
    # The values that no flag's parse holds.
    tf = (ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8")

    def named(kind: str, label: str) -> list[tuple[str, str]]:
        block = tf[tf.index(f'resource "{kind}" "{label}" {{\n'):]
        return re.findall(r"^  (name|topic)\s*=\s*(.+)$", block[: block.index("\n}\n")], re.MULTILINE)

    # Each by the name that Terraform gives it, and each subscription of its
    # own topic: with the two names changed about, the auditor would read the
    # records and the stager the settle log.
    assert named("google_pubsub_topic", "fastpath_settle_log") == [("name", '"settle-log"')]
    assert named("google_pubsub_topic", "fastpath_records") == [("name", '"records"')]
    assert named("google_pubsub_subscription", "fastpath_auditor") == [
        ("name", '"auditor"'), ("topic", "google_pubsub_topic.fastpath_settle_log.id")]
    assert named("google_pubsub_subscription", "fastpath_stager") == [
        ("name", '"stager"'), ("topic", "google_pubsub_topic.fastpath_records.id")]
    # The region's own names in the code are the same (a Go test of the same file says so).
    names = json.loads((ROOT / "fastpath" / "testdata" / "region_names_v1.json").read_text(encoding="utf-8"))
    assert [(own["region"], own["settle_topic"], own["record_topic"], own["auditor"], own["stager"]) for own in names["regions"]
            if [own["region"]] == re.findall(r'^\s*fastpath_region\s*=\s*"(.+)"$', tf, re.MULTILINE)] == [
        ("us-central1", "settle-log", "records", "auditor", "stager")]
    assert words[words.index("-address") + 1] == "$address"
    # The node's own address at the port that members are known by, which is
    # not its edge's: the two listen on one machine.
    assert [line for line in script.splitlines() if re.match(r"\s*address=", line)] == [
        "address=\"$(curl -sf -H 'Metadata-Flavor: Google' "
        "'http://metadata.google.internal/computeMetadata/v1/instance/network-interfaces/0/ip'):8080\""]
    assert re.findall(r"^\s*fastpath_edge_port\s*=\s*(.+)$", tf, re.MULTILINE) == ["8081"]
    # Each of the template's own values goes to the flag that it is named for,
    # and Terraform gives each its own.
    for flag, value in (("-region", "${region}"), ("-database", "${database}"), ("-project", "${project}"),
                        ("-key-secret", "${key_secret}"), ("-topics", "${topics}"),
                        ("-subscriptions", "${subscriptions}")):
        assert words[words.index(flag) + 1] == value, flag
    node = tf[tf.index('resource "google_compute_instance" "fastpath_node" {\n'):]
    # The script that the tests here read is the one that a new machine is given.
    assert re.findall(r"templatefile\(([^,]+),", node[: node.index("\n}\n")]) == [
        '"${path.module}/fastpath_node_startup.sh.tftpl"']
    given = node[node.index("  metadata_startup_script = templatefile("):]
    given = given[given.index("\n") + 1: given.index("\n  })\n")]
    cell = "local.fastpath_zones[each.value.zone]"  # tests/test_fastpath_region_nodes.py
    assert re.findall(r"^    (\w+)\s*=\s*(.+)$", given, re.MULTILINE) == [
        ("release_bucket", f"{cell}.release_bucket"),
        ("region", f"{cell}.region"),
        ("topics", f'join(",", {cell}.topics)'),
        ("subscriptions", f'join(",", {cell}.subscriptions)'),
        ("database", "local.fastpath_database"),
        ("project", "local.gcp_project_id"),
        ("key_secret", '"projects/${local.gcp_project_id}/secrets/'
                       '${google_secret_manager_secret.fastpath_envelope_key.secret_id}/versions/1"'),
        ("edge_port", "local.fastpath_edge_port"),
    ]
    assert re.findall(r"^\s*fastpath_database\s*=\s*(.+)$", tf, re.MULTILINE) == [
        '"projects/${local.gcp_project_id}/instances/trusted-router-nam6/databases/trusted-router"']
    assert re.findall(r"^\s*fastpath_region\s*=\s*(.+)$", tf, re.MULTILINE) == ['"us-central1"']
    # The edge's three take the node's own address at the edge's port, and the
    # two attributes of the instance, each its own.
    assert _flag_assignments(script)["edge_flags"] == [[], [
        "-edge-address", "$${address%:*}:${edge_port}", "-edge-upstream", "$edge_upstream",
        "-edge-token-secret", "$edge_token_secret"]]
    for name, attribute in (("edge_upstream", "fastpath-edge-upstream"), ("edge_token_secret", "fastpath-edge-token-secret")):
        sets = [line for line in script.splitlines() if re.match(rf"\s*{name}=", line)]
        assert sets == [f'{name}="$(attribute {attribute})" || exit 1'], sets
    # And Terraform gives each attribute of a node the value of its own name:
    # the secret's name under the upstream's attribute, say, is a command
    # that fails as it starts.
    node = tf[tf.index('resource "google_compute_instance" "fastpath_node" {\n'):]
    own = node[node.index("  metadata = merge({\n"):]
    own = dict(re.findall(r"^    (fastpath-[a-z0-9-]+)\s*=\s*(.+)$", own[: own.index("\n  }, ")], re.MULTILINE))
    assert {"fastpath-edge-upstream", "fastpath-edge-token-secret", "fastpath-release"} <= set(own)
    for attribute, value in own.items():
        local = "local." + attribute.replace("-", "_")
        # One is a switch, written out as the script reads it.
        whole_value = local + ' ? "true" : "false"' if attribute == "fastpath-fleet-audit" else local
        assert value == whole_value, (attribute, value)


def test_the_unit_passes_only_flags_the_pinned_release_takes() -> None:
    """The node starts the pinned release's command with the unit's flags:
    one that command does not take stops it before either role starts, on
    both nodes, restarted into the same refusal. So the unit's flags are
    held to the pinned command's, not HEAD's (docs/runbooks/fastpath-deploy.md)."""
    script = (ROOT / "infra" / "fastpath_node_startup.sh.tftpl").read_text(encoding="utf-8")
    tf = (ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8")
    pinned = re.search(r'fastpath_release\s*=\s*"([0-9a-f]{40})"', tf)
    assert pinned
    # The pin is set once, and it is what each machine is told to install: the
    # node and the load generator each take it as the attribute that their
    # script reads. One told another release would refuse it, by its digests.
    assert re.findall(r"^\s*fastpath_release\s*=\s*(.+)$", tf, re.MULTILINE) == [f'"{pinned.group(1)}"']
    assert re.findall(r"^\s*fastpath-release\s*=\s*(.+)$", tf, re.MULTILINE) == ["local.fastpath_release"] * 2
    assert [line for line in script.splitlines() if re.match(r"\s*release=", line)] == [
        "release=\"$(curl -sf -H 'Metadata-Flavor: Google' "
        "'http://metadata.google.internal/computeMetadata/v1/instance/attributes/fastpath-release' || true)\""]
    passed = _unit_flags(script)
    assert {"roles", "address", "database", "topics", "write-settles", "subscriptions"} <= passed
    # The writer is an auditor's, and the service refuses it of a node that is none.
    # No flag is given twice, on the command or by a variable it expands, so
    # this is the one roles assignment.
    # Each word of the command and of a variable it expands is read as the
    # command reads it: a flag that it declares, with its one value if it takes
    # one. The variables' flags are held to the command here; whether the pinned
    # release has them yet is their own tests', below.
    here = _flag_takes_a_word((ROOT / "fastpath" / "cmd" / "fastpath" / "main.go").read_text(encoding="utf-8"))
    every = _every_unit_flag(script, here)
    assert sorted({flag for flag in every if every.count(flag) > 1}) == []
    words = _unit_command(script)
    assert words[words.index("-roles") + 1] == "admission,auditor", words
    # A line of its own, with no value that would turn it off.
    assert [line.strip() for line in script.splitlines() if "-write-settles" in line] == ["-write-settles \\"]
    pinned_takes = _flag_takes_a_word(_source_at(pinned.group(1), "fastpath/cmd/fastpath/main.go"))
    taken = set(pinned_takes)
    assert passed <= taken, sorted(passed - taken)
    # And the unit's own words, and the edge's, are ones the pinned command reads so.
    read = _read_as_the_command(words, pinned_takes)
    for value in _flag_assignments(script)["edge_flags"]:
        read += _read_as_the_command(value, pinned_takes)
    assert set(read) == passed, sorted(set(read) ^ passed)
    # The edge's three go together, in one assignment: the command refuses an
    # address without its token's secret, and the edge serves nothing without
    # what it passes requests on to.
    assert [_flags_in(value) for value in _flag_assignments(script)["edge_flags"]] == [
        [], ["edge-address", "edge-upstream", "edge-token-secret"]]
    # The variables are the ones whose flags wait for an attribute of the
    # instance: each starts empty, and a test of its own holds its flags to the
    # pinned release once Terraform sets the attribute. Another variable would
    # pass flags that nothing compares.
    variables = [word[1:] for word in words if re.fullmatch(r"\$[a-z_]+_flags", word)]
    assert variables == [
        "edge_flags", "snapshot_flags", "money_flags", "fleet_flags", "starved_flags", "cache_wait_flags",
        "hedge_flags", "cell_flags",
    ]
    for variable in variables:
        first = re.search(rf"^\s*(?:[a-z0-9|]+\)\s*)?{variable}=(.*)$", script, re.M)
        assert first and first.group(1) == '""', variable
    deploy = (ROOT / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8")
    assert "## A flag the unit passes" in deploy
    assert "two releases, and no flag" in " ".join(deploy.split())  # wherever its lines break


def test_a_stopping_node_has_time_to_finish_what_it_passes_on() -> None:
    """The limits that follow one another at a stop, each past what it waits
    for: the balancer's timeout of the edge's routes, the servers' wait for
    their requests, the unit's stop and the balancer's draining."""
    service = (ROOT / "fastpath" / "internal" / "service" / "service.go").read_text(encoding="utf-8")
    url_map = (ROOT / "infra" / "control_lb_url_map.tf").read_text(encoding="utf-8")
    backend = (ROOT / "infra" / "fastpath_edge_backend.tf").read_text(encoding="utf-8")
    script = (ROOT / "infra" / "fastpath_node_startup.sh.tftpl").read_text(encoding="utf-8")

    named = dict(re.findall(r"^const (\w+) = (\d+) \* time\.Second$", service, re.MULTILINE))

    def seconds(name: str) -> int:
        """A default of the service's, written out or by a constant that is."""
        (found,) = set(re.findall(rf"\b{name}:\s+(\d+ \* time\.Second|\w+),", service))
        return int(named[found] if found in named else found.removesuffix(" * time.Second"))

    routes = [int(found) for found in re.findall(r"timeout \{\s*seconds = (\d+)", url_map)]
    (unit,) = re.findall(r"^TimeoutStopSec=(\d+)$", script, re.MULTILINE)
    (draining,) = re.findall(r"connection_draining_timeout_sec = (\d+)", backend)
    assert routes and seconds("Stopping") > max(routes)
    assert int(unit) >= seconds("LiveFor") + seconds("HandOff") + seconds("Stopping") + 5
    assert int(draining) >= int(unit)


def _goes_in_order(named: set[str]) -> bool:
    """None of a pair of nodes is gone from the map before both of the next pair are in it."""
    return any({f"tr-fastpath-{first}", f"tr-fastpath-{first + 1}"} <= named for first in (17, 19, 21, 23))


def test_a_node_is_added_only_where_a_run_asks_first_whether_it_is_of_main() -> None:
    """Making a machine deletes nothing, so the guard against deletions does
    not refuse a run of an earlier commit that somebody starts again, and such
    a run of a commit that names a node would make that node anew after it
    was taken out. The apply workflow's first check of a plan asks whether
    main still has what the run's commit has
    (scripts/deploy/check_apply_is_of_main.py). So the map names a node
    beyond 17 and 18 only in a tree whose workflow asks that first: this
    change is merged after that check's, and a run of any commit that names
    19 has it."""
    tf = (ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8")
    resource = tf[tf.index('resource "google_compute_instance" "fastpath_node"'):]
    resource = resource[: resource.index("\n}\n")]
    for_each = re.search(r"^\s*for_each\s*=\s*\{\n(.*?)^\s*\}$", resource, re.M | re.S)
    assert for_each
    named = re.findall(r'^\s*"(tr-fastpath-\d+)"\s*=', for_each.group(1), re.M)
    # A node beyond 17 and 18, whichever of those two the map still has: the hand-over takes
    # them out, one at a time, and this holds of each tree on the way.
    assert set(named) - {"tr-fastpath-17", "tr-fastpath-18"}, named
    # And neither of a pair goes before both of those that take their place are there.
    assert _goes_in_order(set(named)), named
    for nodes, in_order in ((("17", "18", "19"), True), (("17", "18", "19", "20"), True), (("17", "19", "20"), True),
                            (("18", "19", "20"), True), (("19", "20"), True), (("17", "19"), False),
                            (("18", "19"), False), (("18", "20"), False), (("19",), False), (("20",), False),
                            (("20", "21", "22"), True), (("21", "22"), True), (("20", "21"), False),
                            (("20", "22"), False), (("21",), False), (("22",), False), (("21", "22", "23"), True),
                            (("22", "23", "24"), True), (("23", "24"), True), (("22", "23"), False),
                            (("22", "24"), False), (("23",), False), (("24",), False)):
        assert _goes_in_order({f"tr-fastpath-{node}" for node in nodes}) is in_order, nodes
    workflow = (ROOT / ".github" / "workflows" / "infra-apply.yml").read_text(encoding="utf-8")
    asks = 'python3 src/scripts/deploy/check_apply_is_of_main.py src "$GITHUB_REPOSITORY"'
    guard = workflow[workflow.index("          guard_plan() {\n"):]
    guard = guard[: guard.index("\n          }\n")]
    commands = [line.strip() for line in guard.splitlines()[1:] if line.strip() and not line.strip().startswith("#")]
    assert commands[0] == asks and workflow.count(asks) == 1
    # Every plan that is applied goes through it: no apply of a plan is but after the guards.
    lines = [line.strip() for line in workflow.splitlines()]
    applies = [number for number, line in enumerate(lines) if line.startswith("terraform -chdir=src/infra apply tfplan")]
    assert len(applies) == 2 and all(lines[number - 1] == "guard_plan" for number in applies)
    assert (ROOT / "scripts" / "deploy" / "check_apply_is_of_main.py").is_file()


def test_a_stopping_node_has_a_minute() -> None:
    """For its hand-off and its requests; and the balancer drains it for as long."""
    script = (ROOT / "infra" / "fastpath_node_startup.sh.tftpl").read_text(encoding="utf-8")
    backend = (ROOT / "infra" / "fastpath_edge_backend.tf").read_text(encoding="utf-8")
    # Every assignment of it, in any spelling: systemd takes the last.
    assert re.findall(r"^\s*TimeoutStopSec\s*=(.*)$", script, re.MULTILINE) == ["60"]
    # And in the section that systemd reads it in: elsewhere it is ignored,
    # and the stop has the default's limit.
    assert ("TimeoutStopSec", "60") in _unit_sections(script)["Service"]
    # TimeoutSec sets the stop's limit as well as the start's.
    assert re.findall(r"^\s*TimeoutSec\s*=", script, re.MULTILINE) == []
    assert re.findall(r"^  connection_draining_timeout_sec = (\d+)$", backend, re.MULTILINE) == ["60"]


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
    assert "-subscriptions ${subscriptions} $edge_flags $snapshot_flags" in script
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
    on what they say; a value the script refused would leave a new node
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
    assert rendered["fastpath-edge-shadow"] in {"true", "false"}
    assert rendered["fastpath-edge-decide-shadow"] in {"true", "false"}
    assert rendered["fastpath-edge-decide"] in {"true", "false"}
    ran = _run_snapshot_block(script, upstream=upstream.group(1), **rendered)
    assert ran.returncode == 0, ran.stderr
    assert ran.stdout == (
        f"-edge-snapshot-url {upstream.group(1)}/internal/fastpath/routing-snapshot "
        f"-edge-snapshot-public-key {rendered['fastpath-edge-snapshot-public-key']} "
        f"-edge-snapshot-kid {rendered['fastpath-edge-snapshot-kid']} -edge-snapshot-plane gcp/us-central1"
        + (" -edge-shadow" if rendered["fastpath-edge-shadow"] == "true" else "")
        + f" -edge-policy-url {upstream.group(1)}/internal/fastpath/edge-policy"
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
    nodes = [line for line in for_each.group(1).splitlines() if line.strip() and not line.strip().startswith("#")]
    placed = re.findall(
        r'^\s*"tr-fastpath-\d+"\s*=\s*\{\s*zone\s*=\s*"us-(?:central1|east4)-[a-z]",\s*machine_type\s*=\s*"[a-z0-9-]+",'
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
    # test_fastpath_edge_decide_cache_wait.py and test_fastpath_settle_hedge.py),
    # and last what the node's region gives it (test_fastpath_region_nodes.py).
    assert metadata and metadata.group(1).split(", ") == [
        "local.fastpath_edge_snapshot", "local.fastpath_starved_leases_metadata",
        "local.fastpath_edge_decide_cache_wait_metadata", "NODE_CACHE_WAIT",
        "local.fastpath_settle_hedge_metadata", "local.fastpath_zones[each.value.zone].metadata"], metadata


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
    # However a line adds to the edge's, and in no form but the three.
    more = given + '  true) edge_flags="$edge_flags --edge-extra" ;;\n'
    assert _unit_flags(more) == {"roles", "hold-boot", "edge-address", "edge-upstream", "edge-extra"}
    assert _flag_assignments(more) == {
        "edge_flags": [["-edge-address", "$x:8081", "-edge-upstream", "$u"], ["--edge-extra"]]}
    for line in ('edge_flags+=" --roles=admission"', "edge_flags=$(cat /run/flags)", "read -r edge_flags",
                 'edge_flags="$other_flags -x"', 'edge_flags="$edge_flags"', "unset edge_flags"):
        with pytest.raises(AssertionError):
            _flag_assignments(given + line + "\n")
    assert _flag_assignments('if [ -z "$edge_flags" ]; then\n# edge_flags+=x\n') == {}


def test_the_units_words_are_read_as_the_command_reads_them() -> None:
    """The control: a boolean takes no word, any other flag takes one."""
    takes = _flag_takes_a_word(
        'flag.String("roles", "", "")\nflag.BoolVar(&b, "boot", false, "")\nflag.DurationVar(&d, "wait", 0, "")\n'
        'fs.Var(service.Money{P: &cfg.Floor}, "floor", "")\n')
    assert takes == {"roles": True, "boot": False, "wait": True, "floor": True}
    read = _read_as_the_command("-roles a,b -boot --wait=5s -floor -1 $edge_flags -boot=false".split(), takes)
    assert read == ["roles", "boot", "wait", "floor", "boot"]
    for words in ("-boot false", "-roles -boot", "-roles", "-wait $edge_flags", "-other", "word", "-roles a b"):
        with pytest.raises(AssertionError):
            _read_as_the_command(words.split(), takes)
