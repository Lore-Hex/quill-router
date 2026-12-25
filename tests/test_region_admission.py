"""us-central1 first, then the other regions beside its drain.

The real coordinator, ramp and traffic scripts run here against a Cloud Run of
files: one per region with its traffic split and tags. Only gcloud, the
watchdog, the billing gate, the deploy fence and `sleep` are stand-ins. A
stand-in watch ends when what its plan names is there, never after some time,
and every change and watch goes into one log, in order.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "scripts" / "deploy"
PRIMARY = "us-central1"
OTHERS = ("europe-west4", "us-east4", "southamerica-east1")
OLD, NEW = "trusted-router-00001-old", "trusted-router-00002-new"
ON_OLD: tuple[dict[str, int], dict[str, str]] = ({OLD: 100}, {})
ON_NEW: tuple[dict[str, int], dict[str, str]] = ({NEW: 100}, {})
HANG_GUARD_SECONDS = 120
WITH_PRIMARY = "us-central1 did not pass its own rollout"
BEFORE_THE_WARM_UP = "2026-12-24T23:50:00Z"
PIN = "trusted-router-00009-pin"
PINNED = json.dumps({"split": {PIN: 100}, "tags": {}})
ONE_ANSWER = "1" + "0" * 99  # Cloud Run answers once more: who looks a second time learns nothing.

COMMON = '''#!{python}
import fcntl, json, os, pathlib, signal, sys, time
cloud = pathlib.Path(os.environ["FAKE_CLOUD"])

def record(*entry):
    with open(cloud / "log", "a") as log:
        fcntl.flock(log, fcntl.LOCK_EX)
        log.write(json.dumps(entry) + "\\n")

def do(name):
    """What the plan has happen here: it waits for files, and then writes some."""
    plan = json.loads(os.environ["PLAN"]).get(name, {{}})
    (cloud / ("began-" + name.replace("/", "-"))).touch()
    deadline = time.monotonic() + {guard}
    if plan.get("kills_all"):  # As the coordinator does once its grace is over.
        os.killpg(0, signal.SIGKILL)
    if plan.get("stops"):  # It hears no request to end.
        os.kill(os.getpid(), signal.SIGSTOP)
    if plan.get("kills_worker"):  # The ramp script, which leads the group, and not the traffic script under it.
        os.kill(os.getpgid(0), signal.SIGKILL)
    for awaited in plan.get("until", []):
        while not (cloud / os.path.expandvars(awaited)).exists():
            if time.monotonic() > deadline:
                record("hung", name)
                sys.exit(1)
            time.sleep(.01)
        (cloud / ("saw-" + name.replace("/", "-"))).touch()
    for path, text in plan.get("write", {{}}).items():
        # Whole, as the coordinator does it: others read these while it runs.
        whole = cloud / ("writing-" + str(os.getpid()))
        whole.write_text(text)
        whole.replace(cloud / os.path.expandvars(path))
    return plan.get("exit", 0)

def watch(region, kind):
    """One watch or gate, as its plan says: when it ends, and how."""
    name = region + "/" + kind
    record("start", region, kind)
    (cloud / ("start-" + name.replace("/", "-"))).touch()
    status = do(name)
    record("end", region, kind)
    (cloud / ("end-" + name.replace("/", "-"))).write_text(str(os.getpid()))
    sys.exit(status)
'''

GCLOUD = COMMON + '''
args = sys.argv[1:]
option = {{key[2:]: value for key, value in zip(args, args[1:]) if key.startswith("--") and "=" not in key}}
option |= dict(arg[2:].split("=", 1) for arg in args if arg.startswith("--") and "=" in arg)
if args[:3] == ["run", "revisions", "describe"]:
    print(json.dumps({{"metadata": {{"annotations": {{"autoscaling.knative.dev/minScale": "2"}}}},
                      "status": {{"conditions": [{{"type": "Ready", "status": "True"}}]}}}}))
    sys.exit(0)
assert args[:2] == ["run", "services"], args
region = option["region"]
if os.environ.get("HANGS"):
    do("hangs")
back = option.get("to-revisions") == {old!r} + "=100"
if back:
    do(region + "/back")
with open(cloud / "lock", "w") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    path = cloud / (region + ".json")
    state = json.loads(path.read_text())
    if args[2] == "describe":
        # A test can say which of the next reads fail: "1" is answered, "0" not.
        answers = cloud / ("answers-" + region)
        if answers.exists() and (left := answers.read_text()):
            answers.write_text(left[1:])
            if left[0] == "0":
                sys.exit("no answer")
        entries = [{{"revisionName": name, "percent": share}} for name, share in state["split"].items()]
        entries += [{{"revisionName": name, "percent": 0, "tag": tag}} for tag, name in state["tags"].items()]
        fcntl.flock(lock, fcntl.LOCK_UN)
        if os.environ.get("CALL", "").startswith("45 "):
            if len(state["split"]) == 2 and (cloud / ("end-" + region + "-at-50")).exists():
                do(region + "/read-before-drain")
            (cloud / ("read-" + region + "-at-" + str(state["split"].get({new!r}, 0)))).touch()
        if os.environ.get("CALL", "").startswith("10 "):  # A look at the serving revision.
            for last in ("canary-billing", "handoff-billing", "baseline", "at-50"):
                if (cloud / ("end-" + region + "-" + last)).exists():
                    do(region + "/look-after-" + last)
                    break
        print(json.dumps({{"metadata": {{"annotations": {{"run.googleapis.com/ingress": "internal"}}}},
                          "status": {{"traffic": entries}}}}))
        sys.exit(0)
    assert args[2] == "update-traffic", args
    if "to-revisions" in option:
        state["split"] = {{name: int(share) for name, share in
                          (part.split("=") for part in option["to-revisions"].split(","))}}
    if "update-tags" in option:
        tag, name = option["update-tags"].split("=")
        state["tags"][tag] = name
    if "remove-tags" in option:
        state["tags"].pop(option["remove-tags"], None)
    path.with_suffix(".tmp").write_text(json.dumps(state))
    path.with_suffix(".tmp").replace(path)
    record("traffic", region, state["split"], state["tags"])
if back:
    (cloud / ("back-" + region)).touch()
if "remove-tags" in option:
    sys.exit(do(region + ("/untag" if option["remove-tags"] == "staged-drain" else "/untag-probe")))
'''

PYTHON = COMMON + '''
args = sys.argv[1:]
name = pathlib.Path(args[0]).name if args else ""
if name == "cloud_rollout.py":
    # The deploy fence holds. A test can have it answer only after a watch that
    # had begun is over, its process included.
    if os.environ.get("FENCE_LOST") or (cloud / "fence-lost").exists():
        sys.exit("deploy fence lost")
    once = cloud / "fence-lost-once"
    if once.exists():
        once.unlink()
        sys.exit("the deploy fence did not answer")
    ended = cloud / json.loads(os.environ["PLAN"]).get("fence", {{}}).get("after", "none")
    if ended.exists():
        do("fence")
    while ended.exists():
        try:
            os.kill(int(ended.read_text() or os.getpid()), 0)
        except ProcessLookupError:
            break
        time.sleep(.01)
    sys.exit(0)
if name == "with_deadline.py":
    os.environ["CALL"] = " ".join(args[1:])
    region = next(arg.removeprefix("--region=") for arg in args if arg.startswith("--region="))
    hangs = json.loads(os.environ["PLAN"]).get(region + "/hangs", {{}})
    share = json.loads((cloud / (region + ".json")).read_text())["split"].get({new!r}, 0)
    if hangs and hangs["what"] in os.environ["CALL"] and share >= hangs.get("from", 0) and (
            cloud / hangs.get("after", "")).exists():
        os.environ["HANGS"] = "1"
        args[1] = "0"  # Its seconds are over.
if name != "watchdog.py":
    os.execv({python!r}, [{python!r}, *args])
option = {{}}
for key, value in zip(args, args[1:]):
    option.setdefault(key[2:], value)  # The first: hotfix mode repeats some.
region = option["regions"]
if "baseline-output" in option:
    if (cloud / ("end-" + region + "-at-50")).exists():
        do(region + "/baseline")
    pathlib.Path(option["baseline-output"]).write_text(json.dumps({{region: "up"}}))
    (cloud / ("end-" + region + "-baseline")).touch()
    sys.exit(0)
if "start-gate-file" in option:
    deadline = time.monotonic() + {guard}
    while not pathlib.Path(option["start-gate-file"]).exists():
        if time.monotonic() > deadline:
            sys.exit("the traffic never shifted")
        time.sleep(.01)
    split = json.loads((cloud / (region + ".json")).read_text())["split"]
    watch(region, "at-" + str(split.get({new!r}, 0)))  # 0: it has gone back already.
if option["duration-min"] == "15":
    watch(region, "drain")
assert option["duration-min"] == ("3" if region == {primary!r} else "1"), args
record("canary", region, args[args.index("--slo-class") + 2:])
watch(region, {{"1": "handoff", "2": "canary"}}[option["rollback-after"]])
'''

BILLING = COMMON + '''
region, revision = sys.argv[1], sys.argv[3]
assert revision == {new!r}, sys.argv
record("since", region, sys.argv[2])
watch(region, "canary-billing" if (cloud / ("start-" + region + "-canary")).exists() else "handoff-billing")
'''


class Cloud:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.directory, self.bin, self.deploy = (tmp_path / name for name in ("cloud", "bin", "deploy"))
        for directory in (self.directory, self.bin, self.deploy):
            directory.mkdir()
        for region in (PRIMARY, *OTHERS):
            self.write(region, {OLD: 100}, {})
        values = {"python": sys.executable, "guard": HANG_GUARD_SECONDS, "primary": PRIMARY, "new": NEW, "old": OLD}
        (self.directory / "billing.py").write_text(BILLING.format(**values))
        for name, text in (("gcloud", GCLOUD.format(**values)), ("python3", PYTHON.format(**values)),
                           ("sleep", "#!/bin/bash\nexec /bin/sleep 0.01\n")):
            program = self.bin / name
            program.write_text(text)
            program.chmod(0o755)
        for script in DEPLOY.iterdir():
            if script.name != "assert_no_billing_5xx.sh":
                (self.deploy / script.name).symlink_to(script)
        (self.deploy / "assert_no_billing_5xx.sh").write_text(
            f'exec "{sys.executable}" "$FAKE_CLOUD/billing.py" "$@"\n')

    def warm(self) -> None:
        """rollout.sh's own tag on each warmed revision."""
        for region in (PRIMARY, *OTHERS):
            self.write(region, self.read(region)[0], {"staged-probe": NEW})

    def write(self, region: str, split: dict[str, int], tags: dict[str, str]) -> None:
        (self.directory / f"{region}.json").write_text(json.dumps({"split": split, "tags": tags}))

    def read(self, region: str) -> tuple[dict[str, int], dict[str, str]]:
        state = json.loads((self.directory / f"{region}.json").read_text())
        return state["split"], state["tags"]

    def log(self) -> list[list[Any]]:
        path = self.directory / "log"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def shifts(self, *regions: str) -> list[tuple[int, str, dict[str, int], dict[str, str]]]:
        """Each new traffic split of these regions, with its place in the log."""
        last: dict[str, dict[str, int]] = {}
        found = []
        for at, (kind, region, *rest) in enumerate(self.log()):
            if kind == "traffic" and region in regions and last.get(region, {OLD: 100}) != rest[0]:
                last[region] = rest[0]
                found.append((at, region, rest[0], rest[1]))
        return found

    def at(self, *entry: str) -> int:
        return self.log().index(list(entry))

    def run(self, plan: dict[str, dict[str, Any]] | None = None, *, by_hand: tuple[str, ...] = (),
            **extra: str | None) -> subprocess.CompletedProcess[str]:
        """The coordinator, or a script of the deploy directory as somebody would run it by hand."""
        command = (["bash", str(self.deploy / by_hand[0]), *by_hand[1:]] if by_hand
                   else [sys.executable, str(self.deploy / "coordinate_secondaries.py")])
        env: dict[str, str | None] = {
            **os.environ, "PATH": f"{self.bin}:/bin:/usr/bin", "FAKE_CLOUD": str(self.directory),
            "PLAN": json.dumps(plan or {}), "RUNNER_TEMP": str(self.tmp_path),
            "GITHUB_OUTPUT": str(self.tmp_path / "output"),
            "PROJECT_ID": "test-project", "SERVICE": "trusted-router",
            "TR_DEPLOY_MUTEX_OPERATION": "operation1", "TR_DEPLOY_MUTEX_GENERATION": "42",
            "TR_DEPLOY_MUTEX_CREATED_AT": "2026-12-25T00:00:00Z",
            "TR_WATCHDOG_SLO_CLASS": "router_core", "TR_DEPLOY_HOLD_REGIONS": "",
            "TR_DEPLOY_SECONDARIES_SERIAL": "", "TR_PRIMARY_STARTED_AT": BEFORE_THE_WARM_UP, "WD_EXTRA": "",
            "PREV_US_CENTRAL1": OLD, "PREV_EU": OLD, "PREV_US_EAST4": OLD, "PREV_SOUTHAMERICA_EAST1": OLD,
            "NEW_US_CENTRAL1": NEW, "NEW_EU": NEW, "NEW_US_EAST4": NEW, "NEW_SOUTHAMERICA_EAST1": NEW,
            **extra,
        }
        return subprocess.run(  # noqa: S603 - the repository's own script, with stand-ins on PATH
            command, env={key: value for key, value in env.items() if value is not None},
            capture_output=True, text=True, timeout=2 * HANG_GUARD_SECONDS, check=False)


@pytest.fixture
def cloud(tmp_path: Path) -> Cloud:
    return Cloud(tmp_path)


def each(kind: str, **plan: Any) -> dict[str, dict[str, Any]]:
    return {f"{region}/{kind}": plan for region in OTHERS}


def begun(kind: str) -> list[str]:
    return [f"start-{region}-{kind}" for region in OTHERS]


LOOK = "10 gcloud run services describe"  # with_deadline.py's arguments for a look at the serving revision.
NEVER = ["never"]  # The scripts end this watch: at its own limit it would record that it hung.


def test_the_others_ramp_beside_the_primarys_drain(cloud: Cloud) -> None:
    # Its drain goes on until each of the others has begun its own, and every
    # region's next watch does not end before its drain has begun.
    cloud.warm()
    run = cloud.run({f"{region}/handoff": {"until": [f"start-{region}-drain"]} for region in (PRIMARY, *OTHERS)} |
                    {f"{PRIMARY}/drain": {"until": begun("drain")}})
    assert run.returncode == 0, run.stdout + run.stderr
    assert [split for _, _, split, _ in cloud.shifts(PRIMARY)] == [{NEW: 10, OLD: 90}, {NEW: 50, OLD: 50}, {NEW: 100}]
    # None had traffic before the primary's three minutes and billing gate.
    first = cloud.shifts(*OTHERS)[0][0]
    assert cloud.at("end", PRIMARY, "handoff") < cloud.at("end", PRIMARY, "handoff-billing") < first
    assert first < cloud.at("end", PRIMARY, "drain")
    for region in (PRIMARY, *OTHERS):
        assert cloud.read(region) == ON_NEW
        # Watched from the cutover on, and still through the last canary and gate.
        ran = [kind for what, name, kind, *_ in cloud.log() if what == "start" and name == region]
        assert set(ran[:2]) == {"at-10", "at-50"} and set(ran[2:4]) == {"drain", "handoff"}
        assert ran[4:] == ["handoff-billing", "canary", "canary-billing"]
        since = {entry[2] for entry in cloud.log() if entry[:2] == ["since", region]}
        assert len(since) == 1 and (since == {BEFORE_THE_WARM_UP}) == (region == PRIMARY)
    seconds = (cloud.tmp_path / "output").read_text()
    assert seconds.startswith("primary_live_seconds=") and int(seconds.split("=")[1]) > 0


@pytest.mark.parametrize("last", ["drain", "canary", "canary-billing"])
def test_no_region_gives_its_old_revision_up_before_the_primary_has_passed(cloud: Cloud, last: str) -> None:
    # The others' own 15 minutes are over first here.
    run = cloud.run({f"{PRIMARY}/{last}": {"until": [f"end-{region}-drain" for region in OTHERS]}})
    assert run.returncode == 0, run.stdout + run.stderr
    passed = cloud.at("end", PRIMARY, "canary-billing")
    for region in (PRIMARY, *OTHERS):
        assert cloud.read(region) == ON_NEW
        untagged = next(at for at, entry in enumerate(cloud.log())
                        if entry[:3] == ["traffic", region, {NEW: 100}] and "staged-drain" not in entry[3])
        assert untagged > passed


@pytest.mark.parametrize("failing", ["at-10", "at-50", "handoff", "handoff-billing"])
def test_a_primary_that_fails_before_its_handoff_is_the_only_region_touched(cloud: Cloud, failing: str) -> None:
    run = cloud.run({f"{PRIMARY}/{failing}": {"exit": 1}, f"{PRIMARY}/drain": {"until": NEVER}})
    assert run.returncode == 1, run.stdout + run.stderr
    assert {region for what, region, *_ in cloud.log() if what == "traffic"} == {PRIMARY}
    assert [cloud.read(region) for region in (PRIMARY, *OTHERS)] == [ON_OLD] * 4
    assert "hung" not in {entry[0] for entry in cloud.log()}


def test_the_minutes_before_the_handoff_are_watched_by_the_drain_too(cloud: Cloud) -> None:
    # Its canary has not ended, and would not: the drain's watch is enough.
    run = cloud.run({f"{PRIMARY}/drain": {"until": [f"start-{PRIMARY}-handoff"], "exit": 1},
                     f"{PRIMARY}/handoff": {"until": NEVER}})
    assert run.returncode == 1, run.stdout + run.stderr
    assert "router health failed during the old-revision routing drain" in run.stdout
    assert [cloud.read(region) for region in (PRIMARY, *OTHERS)] == [ON_OLD] * 4
    assert cloud.shifts(*OTHERS) == []
    assert "hung" not in {entry[0] for entry in cloud.log()}


def test_a_primary_that_fails_while_the_others_ramp_takes_them_back(cloud: Cloud) -> None:
    # Their first watch goes on until the coordinator has told of the primary's end.
    run = cloud.run({f"{PRIMARY}/drain": {"until": begun("at-10"), "exit": 1},
                     **each("at-10", until=["$TR_PRIMARY_RESULT_FILE"])})
    assert run.returncode == 1, run.stdout + run.stderr
    failed = cloud.at("end", PRIMARY, "drain")
    for region in OTHERS:
        shifts = cloud.shifts(region)
        assert [split for _, _, split, _ in shifts] == [{NEW: 10, OLD: 90}, {OLD: 100}]
        assert shifts[0][0] < failed < shifts[1][0]
    assert [cloud.read(region) for region in (PRIMARY, *OTHERS)] == [ON_OLD] * 4


@pytest.mark.parametrize("failing", ["drain", "canary", "canary-billing"])
@pytest.mark.parametrize("others_at", ["handoff", "handoff-billing", "drain"])
def test_a_primary_that_fails_late_takes_back_regions_already_at_100(
    cloud: Cloud, failing: str, others_at: str,
) -> None:
    # Each of the others is in a watch or gate that would not end by itself.
    # For the drain that is after their handoff.
    reached = begun(others_at) if others_at != "drain" else [f"saw-{region}-drain" for region in OTHERS]
    run = cloud.run({f"{PRIMARY}/{failing}": {"until": reached, "exit": 1}, **each(others_at, until=NEVER),
                     **each("drain", until=["$TR_SECONDARY_READY_FILE", *NEVER])})
    assert run.returncode == 1, run.stdout + run.stderr
    # One that has just passed its gates learns it from the coordinator instead.
    assert sum(run.stdout.count(f"ROLLBACK — {reason}")
               for reason in (WITH_PRIMARY, "another region failed before handoff")) == 3
    assert "hung" not in {entry[0] for entry in cloud.log()}
    for region in (PRIMARY, *OTHERS):
        *_, cutover, back = cloud.shifts(region)
        assert cutover[2] == {NEW: 100} and back[2] == {OLD: 100}
        # Back while the old revision is still held warm by its tag.
        assert back[3]["staged-drain"] == OLD
    assert [cloud.read(region) for region in (PRIMARY, *OTHERS)] == [ON_OLD] * 4


@pytest.mark.parametrize("failing", ["drain", "canary", "canary-billing"])
def test_a_primary_that_fails_last_takes_back_regions_whose_own_watch_is_over(cloud: Cloud, failing: str) -> None:
    # Each has handed over before its watch ends. It only waits for the
    # primary's result by then, and looks at it before it gives its old
    # revision up.
    run = cloud.run({f"{PRIMARY}/{failing}": {"until": [f"end-{region}-drain" for region in OTHERS], "exit": 1},
                     **each("drain", until=["$TR_SECONDARY_READY_FILE"])})
    assert run.returncode == 1, run.stdout + run.stderr
    assert run.stdout.count(f"ROLLBACK — {WITH_PRIMARY}") == 3
    for region in OTHERS:
        *_, back = cloud.shifts(region)
        assert back[2] == {OLD: 100} and back[3]["staged-drain"] == OLD
    assert [cloud.read(region) for region in (PRIMARY, *OTHERS)] == [ON_OLD] * 4


def test_a_drain_that_fails_in_the_last_moment_before_the_handoff_admits_no_region(cloud: Cloud) -> None:
    # Both gates have passed. The watch ends while the deploy fence is asked.
    run = cloud.run({f"{PRIMARY}/drain": {"until": [f"end-{PRIMARY}-handoff-billing"], "exit": 1},
                     f"{PRIMARY}/handoff-billing": {"write": {f"end-{PRIMARY}-drain": ""}},
                     "fence": {"after": f"end-{PRIMARY}-drain"}})
    assert run.returncode == 1, run.stdout + run.stderr
    # Nor was there a handoff that the coordinator only saw too late: at its end it looks at all.
    assert f"{PRIMARY}: canary passed" not in run.stdout
    assert cloud.shifts(*OTHERS) == []
    assert cloud.read(PRIMARY) == ON_OLD


@pytest.mark.parametrize("given_up_at", ["drain", "canary", "canary-billing", "last look"])
def test_a_primary_that_is_given_up_goes_back_with_the_others(cloud: Cloud, given_up_at: str) -> None:
    # As the coordinator says it at its time limit. The primary itself would
    # have passed, and at the last look all its gates have.
    ready = [f"saw-{region}-drain" for region in OTHERS]
    said = {"write": {"$TR_PRIMARY_RESULT_FILE": "failed\n"}}
    at = ({"fence": {"after": f"end-{PRIMARY}-canary-billing", **said}} if given_up_at == "last look"
          else {f"{PRIMARY}/{given_up_at}": {"until": ready, **said}})
    run = cloud.run({f"{PRIMARY}/drain": {"until": ready}, **each("drain", until=["$TR_SECONDARY_READY_FILE"]), **at})
    assert run.returncode == 1, run.stdout + run.stderr
    assert [cloud.read(region) for region in (PRIMARY, *OTHERS)] == [ON_OLD] * 4
    for region in (PRIMARY, *OTHERS):
        assert cloud.shifts(region)[-1][3]["staged-drain"] == OLD


def test_a_primary_that_has_passed_does_not_go_back_alone(cloud: Cloud) -> None:
    # Its old revision is free to go by then, and so are the others'.
    run = cloud.run({f"{PRIMARY}/untag": {"until": [f"end-{region}-canary-billing" for region in OTHERS], "exit": 1}})
    assert run.returncode == 1, run.stdout + run.stderr
    assert "CRITICAL: probe tag staged-drain may still be addressable" in run.stderr
    assert f"{PRIMARY} passed its rollout and stays on the new revision" in run.stdout
    assert "has those it admitted roll back" not in run.stdout
    assert [cloud.read(region)[0] for region in (PRIMARY, *OTHERS)] == [{NEW: 100}] * 4


def test_a_primary_that_somebody_moves_before_its_handoff_admits_no_region(cloud: Cloud) -> None:
    moved = {f"{PRIMARY}.json": PINNED, f"answers-{PRIMARY}": ONE_ANSWER}
    run = cloud.run({f"{PRIMARY}/handoff-billing": {"write": moved},
                     f"{PRIMARY}/drain": {"until": NEVER}})
    assert run.returncode == 1, run.stdout + run.stderr
    assert cloud.shifts(*OTHERS) == []
    assert cloud.read(PRIMARY)[0] == {PIN: 100}


@pytest.mark.parametrize("moved_at", ["at-10", "at-50", "drain"])
def test_a_failed_primary_leaves_a_region_where_somebody_put_it(cloud: Cloud, moved_at: str) -> None:
    moved: dict[str, Any] = {"write": {"europe-west4.json": PINNED, "moved": ""}}
    if moved_at == "drain":
        moved["write"]["answers-europe-west4"] = "0" + ONE_ANSWER  # And that late.
        moved["until"] = ["$TR_SECONDARY_READY_FILE"]
    else:
        moved["exit"] = 1
    run = cloud.run({f"europe-west4/{moved_at}": moved, f"{PRIMARY}/drain": {"until": ["moved"], "exit": 1}})
    assert run.returncode == 1, run.stdout + run.stderr
    assert cloud.read("europe-west4")[0] == {PIN: 100}
    assert "europe-west4 operator intervention: " + PIN in run.stdout
    assert [cloud.read(region) for region in (PRIMARY, "us-east4", "southamerica-east1")] == [ON_OLD] * 3


@pytest.mark.parametrize("watch", ["at-10", "at-50"])
def test_a_ramp_stops_where_somebody_put_the_region_meanwhile(cloud: Cloud, watch: str) -> None:
    run = cloud.run({f"{PRIMARY}/{watch}": {"write": {f"{PRIMARY}.json": PINNED}}})
    assert run.returncode == 1, run.stdout + run.stderr
    assert cloud.read(PRIMARY)[0] == {PIN: 100}
    assert f"{PRIMARY} operator intervention: {PIN}" in run.stdout
    assert cloud.shifts(*OTHERS) == []


def test_a_region_does_not_go_on_if_the_primary_fails_while_it_looks(cloud: Cloud) -> None:
    # Cloud Run answers the look before the shift to 100% only after that.
    run = cloud.run({"europe-west4/look-after-baseline": {"until": ["$TR_PRIMARY_RESULT_FILE"]},
                     f"{PRIMARY}/drain": {"until": ["began-europe-west4-look-after-baseline"], "exit": 1}})
    assert run.returncode == 1, run.stdout + run.stderr
    assert {NEW: 100} not in [split for _, _, split, _ in cloud.shifts("europe-west4")]
    assert [cloud.read(region) for region in (PRIMARY, *OTHERS)] == [ON_OLD] * 4


def test_a_region_does_not_go_on_if_the_fence_is_lost_while_it_looks(cloud: Cloud) -> None:
    run = cloud.run({"europe-west4/look-after-baseline": {"write": {"fence-lost": ""}},
                     f"{PRIMARY}/drain": {"until": ["fence-lost"]}})
    assert run.returncode == 1, run.stdout + run.stderr
    assert cloud.read("europe-west4")[0] == {NEW: 50, OLD: 50}


@pytest.mark.parametrize("gate", ["handoff-billing", "canary-billing"])
def test_a_primary_whose_fence_is_lost_while_it_looks_has_not_passed(cloud: Cloud, gate: str) -> None:
    last = gate == "canary-billing"
    run = cloud.run({f"{PRIMARY}/look-after-{gate}": {"write": {"fence-lost": ""}},
                     f"{PRIMARY}/drain": {"until": [f"saw-{region}-drain" for region in OTHERS] if last else []},
                     **each("drain", until=["$TR_SECONDARY_READY_FILE"])})
    assert run.returncode == 1, run.stdout + run.stderr
    assert (f"{PRIMARY}: canary passed" in run.stdout) is last  # Its handoff.
    # Nobody may move traffic now, and nobody gives an old revision up.
    regions = (PRIMARY, *OTHERS) if last else (PRIMARY,)
    assert [cloud.read(region) for region in regions] == [({NEW: 100}, {"staged-drain": OLD})] * len(regions)
    assert last or cloud.shifts(*OTHERS) == []


def test_an_interrupted_drain_is_reported_before_a_slow_cleanup(cloud: Cloud) -> None:
    # It may not go back without the fence, and is killed while it removes the probe's tag.
    run = cloud.run({f"{PRIMARY}/drain": {"write": {"fence-lost": ""}, "exit": 1},
                     f"{PRIMARY}/untag-probe": {"kills_all": True}})
    assert run.returncode == 1, run.stdout + run.stderr
    assert cloud.read(PRIMARY) == ({NEW: 100}, {"staged-drain": OLD})
    assert f"CRITICAL: routing drain interrupted; retaining staged-drain={OLD}" in run.stdout


@pytest.mark.parametrize("fails", [False, True])
def test_looks_that_hang_keep_no_region_from_going_on_or_back(cloud: Cloud, fails: bool) -> None:
    # Without an answer after its ramp another region goes back, as it always has.
    hang = {f"{region}/hangs": {"what": LOOK, "from": 10} for region in ((PRIMARY, *OTHERS) if fails else (PRIMARY,))}
    run = cloud.run({"hangs": {"until": NEVER}, **hang, **each("drain", until=["$TR_SECONDARY_READY_FILE"]),
                     f"{PRIMARY}/drain": {"until": [f"saw-{region}-drain" for region in OTHERS], "exit": int(fails)}})
    assert run.returncode == int(fails), run.stdout + run.stderr
    assert [cloud.read(region) for region in (PRIMARY, *OTHERS)] == [ON_OLD if fails else ON_NEW] * 4
    assert "hung" not in {entry[0] for entry in cloud.log()}


def test_a_primary_already_on_the_new_revision_passes_without_an_answer(cloud: Cloud) -> None:
    cloud.write(PRIMARY, *ON_NEW)
    run = cloud.run({"hangs": {"until": NEVER},
                     f"{PRIMARY}/hangs": {"what": "describe", "after": f"end-{PRIMARY}-canary-billing"}})
    assert run.returncode == 0, run.stdout + run.stderr
    assert [cloud.read(region) for region in (PRIMARY, *OTHERS)] == [ON_NEW] * 4
    assert "hung" not in {entry[0] for entry in cloud.log()}


@pytest.mark.parametrize(("hangs", "cause"), [
    *(({"from": share}, f"could not determine Cloud Run ingress after {share}% shift") for share in (10, 50, 100)),
    ({"after": "end-europe-west4-at-50"}, "could not protect the old revision during routing propagation")])
def test_a_region_whose_reads_hang_goes_back(cloud: Cloud, hangs: dict[str, Any], cause: str) -> None:
    # By itself, before the primary has failed. The ingress is read beside the watch at 50%.
    run = cloud.run({"hangs": {"until": NEVER}, "europe-west4/hangs": {"what": "describe", **hangs},
                     "europe-west4/at-50": {"until": ["read-europe-west4-at-50"]},
                     f"{PRIMARY}/drain": {"until": ["back-europe-west4"], "exit": 1}})
    assert run.returncode == 1, run.stdout + run.stderr
    assert f"[staged-traffic europe-west4] ROLLBACK — {cause}" in run.stdout
    assert [cloud.read(region)[0] for region in (PRIMARY, *OTHERS)] == [{OLD: 100}] * 4
    assert "hung" not in {entry[0] for entry in cloud.log()}


def test_a_drain_tag_that_cannot_be_looked_up_is_reported(cloud: Cloud) -> None:
    regions = (PRIMARY, *OTHERS)
    run = cloud.run({"hangs": {"until": NEVER}, **each("drain", until=["$TR_SECONDARY_READY_FILE"]),
                     f"{PRIMARY}/canary-billing": {"until": [f"saw-{region}-drain" for region in OTHERS], "exit": 1},
                     **{f"{region}/hangs": {"what": "describe", "after": f"back-{region}"} for region in regions}})
    assert run.returncode == 1, run.stdout + run.stderr
    for region in regions:
        assert cloud.read(region) == ({OLD: 100}, {"staged-drain": OLD})
        assert f"[staged-traffic {region}] CRITICAL: cannot look the drain tag up; staged-drain={OLD}" in run.stdout
    assert "hung" not in {entry[0] for entry in cloud.log()}


@pytest.mark.parametrize("split", [{NEW: 10, OLD: 90}, {PIN: 100}])
def test_a_primary_that_this_rollout_never_moved_stays_where_somebody_puts_it(
    cloud: Cloud, split: dict[str, int],
) -> None:
    # On the new revision from the start, and moved while its probe tag goes. The
    # tag's readback and the next look are answered; the one before a rollback is not.
    cloud.write(PRIMARY, *ON_NEW)
    cloud.warm()
    run = cloud.run({f"{PRIMARY}/untag-probe": {"write": {
        f"{PRIMARY}.json": json.dumps({"split": split, "tags": {}}), f"answers-{PRIMARY}": "11" + "0" * 99}}})
    assert run.returncode == 1, run.stdout + run.stderr
    assert cloud.read(PRIMARY)[0] == split
    assert cloud.shifts(*OTHERS) == []


@pytest.mark.parametrize("share", [10, 50, 100])
def test_a_shift_that_hangs_ends_the_rollout_on_the_old_revisions(cloud: Cloud, share: int) -> None:
    # It may have happened, or not: the region goes back in both cases.
    run = cloud.run({"hangs": {"until": NEVER}, f"{PRIMARY}/hangs": {"what": f"--to-revisions={NEW}={share}"}})
    assert run.returncode == 1, run.stdout + run.stderr
    assert cloud.read(PRIMARY) == ON_OLD
    assert cloud.shifts(*OTHERS) == []
    assert "hung" not in {entry[0] for entry in cloud.log()}


def test_a_region_does_not_go_back_if_the_fence_is_lost_while_it_looks(cloud: Cloud) -> None:
    run = cloud.run({"us-east4/at-50": {"exit": 1}, "us-east4/look-after-at-50": {"write": {"fence-lost": ""}},
                     f"{PRIMARY}/drain": {"until": ["fence-lost"]}})
    assert run.returncode == 1, run.stdout + run.stderr
    assert cloud.read("us-east4")[0] == {NEW: 50, OLD: 50}


def test_a_watch_that_does_not_end_keeps_no_region_from_going_back(cloud: Cloud) -> None:
    run = cloud.run({"us-east4/drain": {"stops": True},
                     f"{PRIMARY}/drain": {"until": ["began-us-east4-drain", "end-us-east4-handoff-billing"], "exit": 1}})
    assert run.returncode == 1, run.stdout + run.stderr
    assert "[staged-traffic us-east4] ROLLBACK" in run.stdout
    assert [cloud.read(region) for region in (PRIMARY, *OTHERS)] == [ON_OLD] * 4


def test_a_job_killed_in_its_cleanup_has_said_which_tags_it_leaves(cloud: Cloud) -> None:
    # GitHub kills a cancelled job after some ten seconds, and a tag can take longer.
    cloud.warm()
    run = cloud.run({f"{PRIMARY}/canary": {"exit": 1}, f"{PRIMARY}/untag": {"kills_all": True}})
    assert run.returncode != 0, run.stdout + run.stderr
    assert f"[staged-traffic {PRIMARY}] tags still to remove: staged-drain={OLD}" in run.stdout
    assert f"[staged-traffic {PRIMARY}] removed staged-drain" not in run.stdout
    for region in OTHERS:
        assert f"[staged-traffic {region}] removed staged-probe" in run.stdout


@pytest.mark.parametrize(("region", "failing"), [(PRIMARY, "drain"), ("us-east4", "at-50")])
def test_a_region_that_has_gone_back_is_not_taken_back_again(cloud: Cloud, region: str, failing: str) -> None:
    # Somebody puts it on a third revision during its cleanup, and then Cloud Run
    # answers the tag's readback and nothing more: a second rollback would not see that.
    run = cloud.run({f"{region}/{failing}": {"exit": 1}, f"{region}/untag-probe": {"write": {
        f"{region}.json": PINNED, f"answers-{region}": ONE_ANSWER}}})
    assert run.returncode == 1, run.stdout + run.stderr
    assert {OLD: 100} in [split for _, _, split, _ in cloud.shifts(region)]
    assert cloud.read(region)[0] == {PIN: 100}


def test_a_region_does_not_start_its_drain_tag_once_the_primary_has_failed(cloud: Cloud) -> None:
    # The tag takes minutes, and at the coordinator's time limit there are few.
    run = cloud.run({"europe-west4/at-50": {"until": ["read-europe-west4-at-50"]},
                     "europe-west4/read-before-drain": {"until": ["$TR_PRIMARY_RESULT_FILE"]},
                     f"{PRIMARY}/drain": {"until": ["began-europe-west4-read-before-drain"], "exit": 1}})
    assert run.returncode == 1, run.stdout + run.stderr
    assert "[staged-traffic europe-west4] ROLLBACK — another region failed;" in run.stdout
    assert not [tags for _, _, _, tags in cloud.shifts("europe-west4") if "staged-drain" in tags]
    assert [cloud.read(region) for region in (PRIMARY, *OTHERS)] == [ON_OLD] * 4


@pytest.mark.parametrize("primary", ["watch", "fence"])
def test_the_others_go_back_while_the_primary_is_still_at_it(cloud: Cloud, primary: str) -> None:
    fails = ({f"{PRIMARY}/drain": {"until": begun("at-10"), "exit": 1}} if primary == "watch" else
             # Its last question to the fence, and only that, gets no answer.
             {f"{PRIMARY}/canary-billing": {"until": begun("at-10"), "write": {"fence-lost-once": ""}}})
    run = cloud.run({**each("at-10", until=["$TR_PRIMARY_RESULT_FILE"]), **fails,
                     f"{PRIMARY}/back": {"until": [f"back-{region}" for region in OTHERS]}})
    assert run.returncode == 1, run.stdout + run.stderr
    assert "hung" not in {entry[0] for entry in cloud.log()}
    # Without the fence's answer the primary keeps its old revision's tag, too.
    assert [cloud.read(region)[0] for region in (PRIMARY, *OTHERS)] == [{OLD: 100}] * 4


@pytest.mark.parametrize("watch", ["at-10", "at-50", "baseline"])
def test_a_region_whose_watch_does_not_end_goes_back_with_the_primary(cloud: Cloud, watch: str) -> None:
    run = cloud.run({**each(watch, until=NEVER),
                     f"{PRIMARY}/drain": {"until": [f"began-{region}-{watch}" for region in OTHERS], "exit": 1}})
    assert run.returncode == 1, run.stdout + run.stderr
    assert "hung" not in {entry[0] for entry in cloud.log()}
    assert [cloud.read(region) for region in (PRIMARY, *OTHERS)] == [ON_OLD] * 4


@pytest.mark.parametrize(("region", "gate"), [
    (PRIMARY, "handoff-billing"), (PRIMARY, "canary-billing"), ("us-east4", "handoff-billing")])
def test_a_look_that_fails_after_a_gate_has_passed_is_no_failure(cloud: Cloud, region: str, gate: str) -> None:
    run = cloud.run({f"{region}/{gate}": {"write": {f"answers-{region}": "000"}}})
    assert run.returncode == 0, run.stdout + run.stderr
    assert [cloud.read(name) for name in (PRIMARY, *OTHERS)] == [ON_NEW] * 4
    assert (cloud.directory / f"answers-{region}").read_text() == ""


@pytest.mark.parametrize("at", ["drain", "canary"])
def test_serially_too_a_primary_that_is_given_up_goes_back(cloud: Cloud, at: str) -> None:
    # As the coordinator says it at its time limit, with the old revision still warm.
    run = cloud.run({f"{PRIMARY}/{at}": {"write": {"$TR_PRIMARY_RESULT_FILE": "failed\n"}}},
                    TR_DEPLOY_SECONDARIES_SERIAL="1")
    assert run.returncode == 1, run.stdout + run.stderr
    assert cloud.read(PRIMARY) == ON_OLD
    assert cloud.shifts(*OTHERS) == []


@pytest.mark.parametrize(("region", "pinned"), [(PRIMARY, False), ("europe-west4", False), ("europe-west4", True)])
def test_a_look_that_fails_after_the_last_gates_moves_nothing(cloud: Cloud, region: str, pinned: bool) -> None:
    cloud.write(region, *ON_NEW)
    after = {f"answers-{region}": "0" * 99} | ({f"{region}.json": PINNED} if pinned else {})
    run = cloud.run({f"{region}/canary-billing": {"write": after}})
    assert run.returncode == 0, run.stdout + run.stderr
    assert cloud.read(region)[0] == {PIN if pinned else NEW: 100}
    assert [cloud.read(other)[0] for other in {PRIMARY, *OTHERS} - {region}] == [{NEW: 100}] * 3


@pytest.mark.parametrize(("word", "ended"), [
    (None, "neither"), ("passed", "passed"), ("failed", "failed"), ("", "failed"), ("cannot be read", "failed")])
def test_only_the_word_passed_is_a_pass(tmp_path: Path, word: str | None, ended: str) -> None:
    result = tmp_path / "result"
    if word == "cannot be read":
        result.mkdir()
    elif word is not None:
        result.write_text(word + "\n")
    said = subprocess.run(  # noqa: S603 - the repository's own script
        ["bash", "-euo", "pipefail", "-c", 'source "$0"; if primary_passed; then echo passed; '  # noqa: S607
         "elif primary_failed; then echo failed; else echo neither; fi", str(DEPLOY / "_primary_result.sh")],
        env={**os.environ, "TR_PRIMARY_RESULT_FILE": str(result)}, capture_output=True, text=True, check=True)
    assert said.stdout == ended + "\n"


def test_a_ramp_script_that_dies_does_not_leave_its_region_split(cloud: Cloud) -> None:
    # The traffic script under it goes on, and goes back at its next shift.
    run = cloud.run({f"{PRIMARY}/at-50": {"kills_worker": True, "until": ["$TR_PRIMARY_RESULT_FILE"]}})
    assert run.returncode == 1, run.stdout + run.stderr
    assert [cloud.read(region) for region in (PRIMARY, *OTHERS)] == [ON_OLD] * 4


@pytest.mark.parametrize("serial", ["", "1"])
def test_a_primary_that_somebody_moves_during_its_last_gate_admits_no_region(cloud: Cloud, serial: str) -> None:
    # Without a handoff: on the new revision from the start, or the serial order.
    if not serial:
        cloud.write(PRIMARY, *ON_NEW)
    moved = {f"{PRIMARY}.json": PINNED, f"answers-{PRIMARY}": ONE_ANSWER}
    run = cloud.run({f"{PRIMARY}/canary-billing": {"write": moved}},
                    TR_DEPLOY_SECONDARIES_SERIAL=serial)
    assert run.returncode == 1, run.stdout + run.stderr
    assert cloud.shifts(*OTHERS) == []
    assert cloud.read(PRIMARY)[0] == {PIN: 100}


def test_a_primary_that_somebody_moves_after_its_handoff_has_not_passed(cloud: Cloud) -> None:
    moved = {f"{PRIMARY}.json": PINNED, f"answers-{PRIMARY}": ONE_ANSWER}
    run = cloud.run({f"{PRIMARY}/canary-billing": {"until": [f"saw-{region}-drain" for region in OTHERS],
                                                   "write": moved},
                     **each("drain", until=["$TR_SECONDARY_READY_FILE"])})
    assert run.returncode == 1, run.stdout + run.stderr
    assert cloud.read(PRIMARY)[0] == {PIN: 100}
    assert [cloud.read(region) for region in OTHERS] == [ON_OLD] * 3


def test_a_probe_tag_that_cannot_be_looked_up_is_reported(cloud: Cloud) -> None:
    cloud.write(PRIMARY, *ON_NEW)
    (cloud.directory / f"answers-{PRIMARY}").write_text("10")  # The tag's lookup is the second read.
    run = cloud.run()
    assert run.returncode == 0, run.stdout + run.stderr
    assert f"::warning::{PRIMARY}: {NEW} may still have its staged-probe tag" in run.stdout


def test_hotfix_mode_reaches_every_canary(cloud: Cloud) -> None:
    extra = "--skip-baseline --rollback-after 99 --baseline-grace-sec 0"
    run = cloud.run(WD_EXTRA=extra)
    assert run.returncode == 0, run.stdout + run.stderr
    canaries = [entry for entry in cloud.log() if entry[0] == "canary"]
    assert len(canaries) == 8
    assert all(" ".join(entry[2]).endswith(extra) for entry in canaries)


def test_another_region_that_fails_leaves_the_primarys_drain_to_end(cloud: Cloud) -> None:
    run = cloud.run({"us-east4/at-10": {"exit": 1},
                     f"{PRIMARY}/drain": {"until": ["end-us-east4-at-10"]},
                     "europe-west4/at-10": {"until": ["end-us-east4-at-10"]},
                     "southamerica-east1/at-10": {"until": ["end-us-east4-at-10"]}})
    assert run.returncode == 1, run.stdout + run.stderr
    assert cloud.read(PRIMARY) == ON_NEW
    assert cloud.read("us-east4") == ON_OLD
    assert WITH_PRIMARY not in run.stdout


def test_the_serial_variable_ends_the_primary_before_another_region_starts(cloud: Cloud) -> None:
    run = cloud.run(TR_DEPLOY_SECONDARIES_SERIAL="1")
    assert run.returncode == 0, run.stdout + run.stderr
    assert cloud.at("end", PRIMARY, "canary-billing") < cloud.shifts(*OTHERS)[0][0]
    assert ["start", PRIMARY, "handoff"] not in cloud.log()
    assert [cloud.read(region) for region in (PRIMARY, *OTHERS)] == [ON_NEW] * 4


@pytest.mark.parametrize("failing", ["drain", "canary", "canary-billing"])
def test_the_serial_variable_moves_no_other_region_after_a_failed_primary(cloud: Cloud, failing: str) -> None:
    run = cloud.run({f"{PRIMARY}/{failing}": {"exit": 1}}, TR_DEPLOY_SECONDARIES_SERIAL="1")
    assert run.returncode == 1, run.stdout + run.stderr
    assert cloud.shifts(*OTHERS) == []
    assert [cloud.read(region) for region in (PRIMARY, *OTHERS)] == [ON_OLD] * 4


@pytest.mark.parametrize("serial", ["", "1"])
def test_a_held_primary_is_left_alone_and_the_others_ramp(cloud: Cloud, serial: str) -> None:
    run = cloud.run(TR_DEPLOY_HOLD_REGIONS=PRIMARY, PREV_US_CENTRAL1="held", TR_DEPLOY_SECONDARIES_SERIAL=serial)
    assert run.returncode == 0, run.stdout + run.stderr
    assert PRIMARY not in {region for _, region, *_ in cloud.log()}
    assert [cloud.read(region) for region in OTHERS] == [ON_NEW] * 3


def test_a_primary_that_an_operator_moved_is_left_alone(cloud: Cloud) -> None:
    cloud.write(PRIMARY, {PIN: 100}, {})
    cloud.warm()
    run = cloud.run()
    assert run.returncode == 0, run.stdout + run.stderr
    assert "us-central1 operator intervention" in run.stdout
    # Only the tag of this release's own revision goes, which costs instances.
    assert cloud.read(PRIMARY) == ({PIN: 100}, {})
    assert "start" not in {what for what, region, *_ in cloud.log() if region == PRIMARY}
    assert [cloud.read(region) for region in OTHERS] == [ON_NEW] * 3


def test_a_primary_already_on_the_new_revision_passes_its_canary_first(cloud: Cloud) -> None:
    cloud.write(PRIMARY, *ON_NEW)
    cloud.warm()
    run = cloud.run()
    assert run.returncode == 0, run.stdout + run.stderr
    assert [entry[2] for entry in cloud.log() if entry[:2] == ["start", PRIMARY]] == ["canary", "canary-billing"]
    assert cloud.at("end", PRIMARY, "canary-billing") < cloud.shifts(*OTHERS)[0][0]
    assert cloud.read(PRIMARY) == ON_NEW


@pytest.mark.parametrize("missing", ["TR_PRIMARY_STARTED_AT", *(
    f"{which}_{region}" for which in ("NEW", "PREV")
    for region in ("US_CENTRAL1", "EU", "US_EAST4", "SOUTHAMERICA_EAST1"))])
@pytest.mark.parametrize("serial", ["", "1"])
def test_an_output_that_the_workflow_lost_moves_no_region(cloud: Cloud, missing: str, serial: str) -> None:
    run = cloud.run(**{missing: "", "TR_DEPLOY_SECONDARIES_SERIAL": serial})
    assert run.returncode == 1, run.stdout + run.stderr
    assert f"the deploy job gave no {missing}" in run.stderr
    assert cloud.log() == []


@pytest.mark.parametrize("missing", ["PREV_EU", "NEW_EU"])
def test_the_ramp_script_run_by_hand_needs_both_revisions(cloud: Cloud, missing: str) -> None:
    run = cloud.run(by_hand=("ramp_secondaries.sh", "--region", "europe-west4"), **{missing: ""})
    assert run.returncode != 0, run.stdout + run.stderr
    assert f"{missing} is required" in run.stderr
    assert cloud.log() == []


@pytest.mark.parametrize("wrong", ["split traffic", "older revision"])
def test_a_refused_primary_moves_no_region(cloud: Cloud, wrong: str) -> None:
    before: dict[str, int] = {OLD: 100}
    extra = {"NEW_US_CENTRAL1": "trusted-router-00000-older"}
    if wrong == "split traffic":
        before, extra = {OLD: 50, "trusted-router-00000-other": 50}, {}
        cloud.write(PRIMARY, before, {})
    run = cloud.run(**extra)
    assert run.returncode == 1, run.stdout + run.stderr
    assert cloud.log() == []
    assert cloud.read(PRIMARY) == (before, {})


def test_a_workflow_that_ramped_the_primary_itself_has_only_the_others_ramped(cloud: Cloud) -> None:
    # A release may be newer than the workflow file that rolls it out.
    cloud.write(PRIMARY, *ON_NEW)
    run = cloud.run(NEW_US_CENTRAL1=None, PREV_US_CENTRAL1=None, TR_PRIMARY_STARTED_AT=None)
    assert run.returncode == 0, run.stdout + run.stderr
    assert PRIMARY not in {region for _, region, *_ in cloud.log()}
    assert [cloud.read(region) for region in OTHERS] == [ON_NEW] * 3


def _job(name: str) -> dict[str, Any]:
    return yaml.safe_load((ROOT / ".github/workflows/deploy-production.yml").read_text())["jobs"][name]


def test_the_workflow_gives_the_primarys_gates_the_time_before_the_warm_up() -> None:
    ramp = next(step for step in _job("rollout-secondaries")["steps"] if step.get("id") == "ramp")
    assert ramp["env"]["TR_PRIMARY_STARTED_AT"] == "${{ needs.deploy.outputs.primary_started_at }}"
    deploy = _job("deploy")
    assert deploy["outputs"]["primary_started_at"] == "${{ steps.warm_all.outputs.primary_started_at }}"
    warm = next(step for step in deploy["steps"] if step.get("id") == "warm_all")["run"]
    assert warm.count('primary_started_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"') == 1
    assert warm.index('primary_started_at="$(date') < warm.index('(run_warm "')
    assert 'echo "primary_started_at=${primary_started_at}" >> "$GITHUB_OUTPUT"' in warm


@pytest.mark.parametrize("fence_lost", ["", "1"])
@pytest.mark.parametrize("job", ["deploy", "rollout-secondaries"])
def test_the_sweep_after_a_failure_leaves_a_held_region_alone(cloud: Cloud, job: str, fence_lost: str) -> None:
    cloud.warm()
    sweep = next(step for step in _job(job)["steps"] if step.get("name", "").startswith("Sweep staged-probe"))
    subprocess.run(  # noqa: S603 - the workflow's own step, with stand-ins on PATH
        ["bash", "-euo", "pipefail", "-c", sweep["run"]], cwd=ROOT, check=True, capture_output=True, timeout=HANG_GUARD_SECONDS,  # noqa: S607
        env={**os.environ, "PATH": f"{cloud.bin}:/bin:/usr/bin", "FAKE_CLOUD": str(cloud.directory), "PLAN": "{}",
             "PROJECT_ID": "test-project", "TR_DEPLOY_HOLD_REGIONS": "us-east4", "FENCE_LOST": fence_lost})
    left = {"staged-probe": NEW}
    others = left if fence_lost else {}  # Another release may be using them.
    assert {region: cloud.read(region)[1] for region in (PRIMARY, *OTHERS)} == {
        PRIMARY: others, "europe-west4": others, "southamerica-east1": others, "us-east4": left}


def test_the_sweep_needs_the_deployment_fence() -> None:
    sweep = next(step for step in _job("rollout-secondaries")["steps"]
                 if step.get("name", "").startswith("Sweep staged-probe"))
    assert sweep["if"] == "${{ (failure() || cancelled()) && env.TR_DEPLOY_MUTEX_OPERATION != '' }}"
