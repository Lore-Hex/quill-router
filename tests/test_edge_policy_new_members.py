"""Members of the edge's policy that a node of an older release refuses.

A file of its own: it reads all of the deploy's files, and a module that the
heavy tests import from would have every change of those run them too
(scripts/ci/commit_scope.py heavy_closure)."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from tests.deploy_script_harness import DeployScriptHarness, summarise
from tests.test_fastpath_lists import code_of, env_vars_of
from tests.test_fastpath_p1 import _source_at
from trusted_router.config import Settings

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = [ROOT / "scripts" / "deploy", ROOT / ".github"]
IMAGES = "TR_ASYNC_SETTLE_IMAGE_INPUT"
ROLLOUT = ROOT / "scripts" / "deploy" / "rollout.sh"
REGIONS = ("us-central1", "us-east4", "europe-west4", "southamerica-east1")
ACTIVITY = "TR_ASYNC_SETTLE_ACTIVITY"
# What every region's router is given. The way back changes it here and in rollout.sh.
ACTIVITY_DEPLOYED = "true"
# The vectors that the edge's Go tests read: a router's answers, and settles.
VECTORS, TICKET, SETTLES = ROOT / "fastpath" / "testdata", "edge_ticket_wire_v1.json", "edge_settles_v1.json"

# The pinned-source check may fetch into the same shallow checkout.
pytestmark = pytest.mark.xdist_group("fastpath-pinned-source")


def _named_in(folders: list[Path], name: str) -> list[Path]:
    """The files anywhere in the folders that name the setting, whichever way it
    would be written: only a line that is all a remark may, which no backslash
    continues. They are read as bytes, for a folder on somebody's machine holds
    more than text."""
    return sorted(
        path for folder in folders for path in folder.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts and name.upper().encode() in re.sub(
            rb"\\\n|[\"'\\]", b"", b"\n".join(line for line in path.read_bytes().splitlines() if not line.lstrip().startswith(b"#")),
        ).upper()
    )


def test_a_setting_is_found_in_whatever_file_names_it(tmp_path: Path) -> None:
    setting, name = "TR_FASTPATH_STRICT_STREAMS", "fastpath_strict_streams"
    named = {
        "rollout.sh": f'  "{setting}=true"\n', "a/b/c/no-suffix": f"x={setting}", ".hidden/env.yml": f"# why\n{setting}: on # off\n",
        "split.sh": 'P=TR_FASTPATH_\nX="TR_FASTPATH_""STRICT_STREAMS"=1', "lower.json": f'{{"{name}": true}}',
        "octets": f"\xff\x00{setting}\xfe",
        "continued.sh": 'X="TR_FASTPATH_\\\nSTRICT_STREAMS=1"', "after-a-remark.sh": f"# why \\\n{setting}=1",
    }
    for file, text in named.items():
        (tmp_path / file).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / file).write_bytes(text.encode("latin-1"))
    (tmp_path / "remark.sh").write_text(f"#{setting}=1\n  # {name}\n")
    (tmp_path / ".DS_Store").write_bytes(b"\x00\xff\xfe" * 9)
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "rollout.pyc").write_bytes(setting.encode())
    assert _named_in([tmp_path], name) == sorted(tmp_path / file for file in named)


def _clear(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Takes the setting off the machine's environment, whichever letters name it there."""
    for given in [given for given in os.environ if given.upper() == name]:
        monkeypatch.delenv(given)


@pytest.mark.parametrize("name", ["fastpath_strict_streams", "async_settle_image_input", "async_settle_activity"])
def test_a_member_that_older_nodes_refuse_is_off_by_default(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    _clear(monkeypatch, f"TR_{name.upper()}")
    assert getattr(Settings(_env_file=None, environment="test", sentry_dsn=None), name) is False  # type: ignore[call-arg]
    monkeypatch.setenv(f"TR_{name.upper()}", "true")
    assert getattr(Settings(_env_file=None, environment="test", sentry_dsn=None), name) is True  # type: ignore[call-arg]


def test_no_deploy_has_the_strict_streams() -> None:
    """A node that does not know a member refuses the whole policy, so no
    deploy may carry it before every node reads it."""
    assert ROOT / "scripts" / "deploy" / "rollout.sh" in _named_in(DEPLOY, "fastpath_edge_settles")
    assert _named_in(DEPLOY, "fastpath_strict_streams") == []


@pytest.fixture(scope="module")
def deploy(tmp_path_factory: pytest.TempPathFactory) -> DeployScriptHarness:
    return DeployScriptHarness(tmp_path_factory.mktemp("activity"))


def _activity_given(deploy: DeployScriptHarness, rollout: str, regions: tuple[str, ...] = REGIONS) -> dict[str, list[str]]:
    """Runs the script once for each region, as warm_region of deploy-production.yml
    does, with stand-ins for the cloud's commands: each region's router, and the
    values that it gets of the setting, whichever letters name it."""
    script, given = deploy.write_script("scripts/deploy/rollout.sh", rollout), {}
    for region in regions:
        run = deploy.run(script, extra_env={
            "TR_DEPLOY_TARGET_REGIONS": region, "TR_DEPLOY_NO_TRAFFIC": "1", "TR_DEPLOY_RECONCILE_LB": "1" if region == REGIONS[0] else "0"})
        assert run.returncode == 0, summarise(run)
        [call] = [call for call in run.calls if call[0] == "gcloud" and call[3:6] == ["run", "deploy", "trusted-router"]]
        assert call[call.index("--region") + 1] == region
        settings = call[call.index("--set-env-vars") + 1].removeprefix("^|^").split("|")
        given[region] = [value for name, _, value in (setting.partition("=") for setting in settings) if name.upper() == ACTIVITY]
    return given


def _not_read(ticket: str, settles: str) -> list[str]:
    """What a node release doesn't read of an activity, by the vectors in its own
    commit. A release is built only of a commit whose CI passed
    (.github/workflows/fastpath-release.yml), where the edge's Go tests read both
    files: one that holds these vectors reads them."""
    def members(text: str) -> set[str]:
        return {name for case in json.loads(text) if case["name"] == "activity_whole" for name in json.loads(case["body"])["activity"]}

    ours = {name: (VECTORS / name).read_text(encoding="utf-8") for name in (TICKET, SETTLES)}
    allowed = json.loads(ours[TICKET])["issued_activity"]
    assert allowed["settlement_activity"] is True and members(ours[SETTLES])
    return ["an answer that allows one"] * (json.loads(ticket).get("issued_activity", {}).keys() != allowed.keys()) + [
        f"its {name}" for name in sorted(members(ours[SETTLES]) - members(settles))]


def test_a_settle_may_have_an_activity_only_while_the_nodes_read_one(monkeypatch: pytest.MonkeyPatch, deploy: DeployScriptHarness) -> None:
    """Step 3 of "The order" in docs/design/async-settle-activity.md."""
    assert _named_in(DEPLOY, ACTIVITY) == [ROLLOUT]
    assert _activity_given(deploy, ROLLOUT.read_text(encoding="utf-8")) == {region: [ACTIVITY_DEPLOYED] for region in REGIONS}
    _clear(monkeypatch, ACTIVITY)
    monkeypatch.setenv(ACTIVITY, ACTIVITY_DEPLOYED)
    on = Settings(_env_file=None, environment="test", sentry_dsn=None).async_settle_activity  # type: ignore[call-arg]
    assert on is {"true": True, "false": False}[ACTIVITY_DEPLOYED]
    [pinned] = re.findall(r'^\s*fastpath_release\s*=\s*"([0-9a-f]{40})"', (ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8"), re.M)
    not_read = _not_read(*(_source_at(pinned, f"fastpath/testdata/{name}") for name in (TICKET, SETTLES)))
    assert not (on and not_read), not_read


def test_a_routers_setting_is_read_from_what_the_deploy_gives_it(deploy: DeployScriptHarness) -> None:
    text, end = ROLLOUT.read_text(encoding="utf-8"), 'SET_ENV_VARS="$('
    assert text.count(end) == 1
    # However the script writes it, as often as it gives it, and to one region alone.
    added = f'[ "$TR_DEPLOY_TARGET_REGIONS" != us-east4 ] || ENV_VARS+=("{ACTIVITY}=true" "tr_async_""settle_activity=false")\n'
    assert _activity_given(deploy, text.replace(end, added + end), ("us-central1", "us-east4")) == {
        "us-central1": [ACTIVITY_DEPLOYED], "us-east4": [ACTIVITY_DEPLOYED, "true", "false"]}


def test_a_release_that_reads_no_activity_is_known_by_its_vectors() -> None:
    ticket, settles = (json.loads((VECTORS / name).read_text(encoding="utf-8")) for name in (TICKET, SETTLES))
    assert _not_read(json.dumps(ticket), json.dumps(settles)) == []
    older = {name: answer for name, answer in ticket.items() if name != "issued_activity"}
    assert _not_read(json.dumps(older), json.dumps(settles)) == ["an answer that allows one"]
    assert _not_read(json.dumps({**older, "issued_activity": ticket["issued"]}), json.dumps(settles)) == ["an answer that allows one"]
    [whole] = [case for case in settles if case["name"] == "activity_whole"]
    body = json.loads(whole["body"])
    assert _not_read(json.dumps(ticket), json.dumps([case for case in settles if case is not whole])) == [f"its {name}" for name in sorted(body["activity"])]
    del body["activity"]["finish_reason"]
    whole["body"] = json.dumps(body)
    assert _not_read(json.dumps(ticket), json.dumps(settles)) == ["its finish_reason"]


PERCENT = "TR_FASTPATH_NOT_STREAMING_PERCENT"
ANSWERS = "TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING"
# The same two of step 15.
MESSAGES_PERCENT = "TR_FASTPATH_MESSAGES_PERCENT"
MESSAGES_ANSWERS = "TR_FASTPATH_EDGE_SETTLE_MESSAGES"


def _wrong(rollout: str, lists: str, policy: str) -> list[str]:
    """What is wrong with steps 15 and 17 in a deploy, by rollout.sh, by fastpath_lists.sh
    and by the source of the policy that the nodes read, which has to have each
    member that the deploy publishes."""
    settings = env_vars_of(rollout)
    given = [value for name, value in settings if name == IMAGES]
    if len(re.findall(IMAGES, code_of(rollout), re.I)) != len(given) or len(given) > 1 or not set(given) <= {"true", "false"}:
        return ["it is not one element of ENV_VARS, true or false"]
    percent, messages = (re.findall(rf'^{name}="(\d+)"$', lists, re.M) for name in (PERCENT, MESSAGES_PERCENT))
    published = {
        "fastpath_not_streaming_percent": percent not in ([], ["0"]),
        "fastpath_edge_settle_not_streaming": (ANSWERS, "true") in settings,
        "fastpath_messages_percent": messages not in ([], ["0"]),
        "fastpath_edge_settle_messages": (MESSAGES_ANSWERS, "true") in settings,
        "image_input": given == ["true"],
    }
    return ["some workspace is not marked"] * (published["image_input"] and percent != ["100"]) + [
        f"the nodes refuse a policy with {member}" for member, on in published.items()
        if on and not re.search(rf'json:"{member}[,"]', policy)]


def test_a_deploy_has_images_only_once_it_may() -> None:
    """As "Then images" in "Requests that do not stream" has it (docs/runbooks/fastpath-deploy.md)."""
    rollout = ROOT / "scripts" / "deploy" / "rollout.sh"
    text, lists = (path.read_text(encoding="utf-8") for path in (rollout, ROOT / "scripts" / "deploy" / "fastpath_lists.sh"))
    [pinned] = re.findall(r'^\s*fastpath_release\s*=\s*"([0-9a-f]{40})"', (ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8"), re.M)
    given = any(name == IMAGES for name, _ in env_vars_of(text))
    assert _named_in(DEPLOY, IMAGES) == [rollout] * given
    # Each name that is looked for here is the one that the deploy has.
    assert {ANSWERS, MESSAGES_ANSWERS} <= dict(env_vars_of(text)).keys()
    assert all(len(re.findall(rf'^{name}="\d+"$', lists, re.M)) == 1 for name in (PERCENT, MESSAGES_PERCENT))
    assert _wrong(text, lists, _source_at(pinned, "fastpath/internal/routingsnapshot/edgepolicy.go")) == []

    # And of a deploy that has this step on, whatever this one has.
    beside = '  "TR_ASYNC_SETTLE_DECIDE_ROUTE=true"\n'
    bare = "".join(line for line in text.splitlines(keepends=True) if not any(name in line for name in (IMAGES, ANSWERS, MESSAGES_ANSWERS)))
    assert bare.count(beside) == 1
    members = ("fastpath_not_streaming_percent", "fastpath_edge_settle_not_streaming", "image_input",
               "fastpath_messages_percent", "fastpath_edge_settle_messages")

    def wrong(added: str, percent: str = f'{PERCENT}="100"\n', without: str = "", instead: str = "") -> list[str]:
        policy = "".join(f'`json:"{instead if member == without else member},omitempty"`\n' for member in members)
        return _wrong(bare.replace(beside, beside + added), percent, policy)

    none, half = f'{PERCENT}="0"\n', f'{PERCENT}="50"\n'
    on, off, answers = f'  "{IMAGES}=true"\n', f'  "{IMAGES}=false"\n', f'  "{ANSWERS}=true"\n'
    # Step 15 has no part in what images need.
    messages_none, messages_half = f'{none}{MESSAGES_PERCENT}="0"\n', f'{none}{MESSAGES_PERCENT}="50"\n'
    messages_answers = f'  "{MESSAGES_ANSWERS}=true"\n'
    assert wrong(on) == wrong(off, none) == wrong("", none) == wrong(on + answers) == wrong("", half) == []
    assert wrong("", messages_none) == wrong("", messages_half) == wrong(messages_answers, messages_half) == []
    assert wrong(on, messages_half) == ["some workspace is not marked"]
    # A remark may name it, on its line or on one of its own.
    assert wrong(f"  # {on}{off.rstrip()}  # not {IMAGES}=true\n", none) == []
    assert wrong(on, half) == ["some workspace is not marked"] == wrong(on, "") == wrong(on, none)
    for two in (on + off, on.replace("true", "yes"), on.replace("TR_", "tr_"), on + on):
        assert wrong(two) == ["it is not one element of ENV_VARS, true or false"], two
    # Each member that is published is one that the pinned release reads: a release from
    # before them is no way back for the nodes while its setting is on, and is one after.
    for member, added, percent in ((members[0], "", half), (members[0], on, f'{PERCENT}="100"\n'),
                                   (members[1], answers, none), (members[2], on, f'{PERCENT}="100"\n'),
                                   (members[3], "", messages_half), (members[4], messages_answers, messages_none)):
        # One of a longer name, or of one that ends in it, is another member.
        for instead in ("", f"{member}s", f"{member}_percent", f"a_{member}"):
            assert wrong(added, percent, member, instead) == [f"the nodes refuse a policy with {member}"], instead
    for member in members:
        assert wrong(off + (answers + messages_answers).replace("true", "false"), messages_none, member) == []
