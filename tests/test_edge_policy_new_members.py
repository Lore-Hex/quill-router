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
    # The deploy's own files do not name it, whichever way it would be written:
    # only a line that is all a remark may.
    given = {}
    for path in sorted([*(ROOT / "scripts" / "deploy").rglob("*"), *(ROOT / ".github").rglob("*")]):
        if path.is_file() and "__pycache__" not in path.parts:
            lines = [line for line in path.read_text(encoding="utf-8").splitlines() if not line.lstrip().startswith("#")]
            given[str(path.relative_to(ROOT))] = re.sub(r"[\"'\\]", "", "\n".join(lines)).upper()
    assert "TR_FASTPATH_EDGE_SETTLES=" in given["scripts/deploy/rollout.sh"]
    # In whatever folder, and whatever its file is called.
    assert given.keys() >= {
        ".github/workflows/deploy.yml", "scripts/deploy/spanner_backup_copy_workflow.yaml",
        "scripts/deploy/clickhouse-worker-role/role-check",
    }
    assert [path for path, text in given.items() if name.upper() in text] == []
