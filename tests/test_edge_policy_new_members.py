"""Members of the edge's policy that a node of an older release refuses.

A file of its own: it reads all of the deploy's files, and a module that the
heavy tests import from would have every change of those run them too
(scripts/ci/commit_scope.py heavy_closure)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from trusted_router.config import Settings

ROOT = Path(__file__).resolve().parents[1]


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


@pytest.mark.parametrize("name", ["fastpath_strict_streams", "async_settle_image_input"])
def test_a_member_that_older_nodes_refuse_is_off_by_default_and_in_every_deploy(
    monkeypatch: pytest.MonkeyPatch, name: str,
) -> None:
    """A node that does not know the member refuses the whole policy, so no
    deploy may carry it before every node reads it."""
    monkeypatch.delenv(f"TR_{name.upper()}", raising=False)
    assert getattr(Settings(_env_file=None, environment="test", sentry_dsn=None), name) is False  # type: ignore[call-arg]
    monkeypatch.setenv(f"TR_{name.upper()}", "true")
    assert getattr(Settings(_env_file=None, environment="test", sentry_dsn=None), name) is True  # type: ignore[call-arg]
    deploy = [ROOT / "scripts" / "deploy", ROOT / ".github"]
    assert ROOT / "scripts" / "deploy" / "rollout.sh" in _named_in(deploy, "fastpath_edge_settles")
    assert _named_in(deploy, name) == []
