"""Members of the edge's policy that a node of an older release refuses.

A file of its own: it reads all of the deploy's files, and a module that the
heavy tests import from would have every change of those run them too
(scripts/ci/commit_scope.py heavy_closure)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.test_fastpath_lists import code_of, env_vars_of
from tests.test_fastpath_p1 import _source_at
from trusted_router.config import Settings

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = [ROOT / "scripts" / "deploy", ROOT / ".github"]
IMAGES = "TR_ASYNC_SETTLE_IMAGE_INPUT"
ACTIVITY = "TR_ASYNC_SETTLE_ACTIVITY"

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


@pytest.mark.parametrize("name", ["fastpath_strict_streams", "async_settle_image_input", "async_settle_activity"])
def test_a_member_that_older_nodes_refuse_is_off_by_default(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.delenv(f"TR_{name.upper()}", raising=False)
    assert getattr(Settings(_env_file=None, environment="test", sentry_dsn=None), name) is False  # type: ignore[call-arg]
    monkeypatch.setenv(f"TR_{name.upper()}", "true")
    assert getattr(Settings(_env_file=None, environment="test", sentry_dsn=None), name) is True  # type: ignore[call-arg]


def test_no_deploy_has_the_strict_streams() -> None:
    """A node that does not know a member refuses the whole policy, so no
    deploy may carry it before every node reads it."""
    assert ROOT / "scripts" / "deploy" / "rollout.sh" in _named_in(DEPLOY, "fastpath_edge_settles")
    assert _named_in(DEPLOY, "fastpath_strict_streams") == []


def _activity_wrong(rollout: str, ticket: str, body: str) -> list[str]:
    """What is wrong with a deploy that lets a settle have an activity, by
    rollout.sh and by the sources with which the nodes read a router's ticket
    and the body of a settle."""
    given = [value for name, value in env_vars_of(rollout) if name == ACTIVITY]
    if len(re.findall(ACTIVITY, code_of(rollout), re.I)) != len(given) or len(given) > 1 or not set(given) <= {"true", "false"}:
        return ["it is not one element of ENV_VARS, true or false"]
    if given != ["true"]:
        return []
    return ["the nodes take no ticket that allows one"] * ('fields["settlement_activity"]' not in ticket) + [
        "the nodes refuse a settle with one"] * ('case "activity":' not in body)


def test_a_deploy_lets_a_settle_have_an_activity_only_once_the_nodes_read_one() -> None:
    """Step 3 of "The order" in docs/design/async-settle-activity.md."""
    rollout = ROOT / "scripts" / "deploy" / "rollout.sh"
    text = rollout.read_text(encoding="utf-8")
    [pinned] = re.findall(r'^\s*fastpath_release\s*=\s*"([0-9a-f]{40})"', (ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8"), re.M)
    assert _named_in(DEPLOY, ACTIVITY) == [rollout] * any(name == ACTIVITY for name, _ in env_vars_of(text))
    assert _activity_wrong(text, _source_at(pinned, "fastpath/internal/edge/ticket.go"),
                           _source_at(pinned, "fastpath/internal/asyncsettle/price.go")) == []

    beside = '  "TR_ASYNC_SETTLE_DECIDE_ROUTE=true"\n'
    bare = "".join(line for line in text.splitlines(keepends=True) if ACTIVITY not in line)
    assert bare.count(beside) == 1
    on, off = f'  "{ACTIVITY}=true"\n', f'  "{ACTIVITY}=false"\n'
    ticket, body = 'fields["settlement_activity"]', 'case "activity":'

    def wrong(added: str, ticket: str = ticket, body: str = body) -> list[str]:
        return _activity_wrong(bare.replace(beside, beside + added), ticket, body)

    assert wrong(on) == wrong(off, "", "") == wrong("", "", "") == wrong(f"  # {on}", "", "") == []
    assert wrong(on, ticket="") == ["the nodes take no ticket that allows one"]
    assert wrong(on, body="") == ["the nodes refuse a settle with one"]
    for other in (on + off, on + on, on.replace("true", "yes"), on.replace("TR_", "tr_")):
        assert wrong(other) == ["it is not one element of ENV_VARS, true or false"], other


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
