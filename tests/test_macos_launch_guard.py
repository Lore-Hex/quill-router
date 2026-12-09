from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.macos_launch_guard import refusal

SCRIPT = "/repo/.venv/bin/pytest"
REPO_ROOT = Path(__file__).resolve().parents[1]


def test_the_script_is_refused_on_macos_with_the_command_to_run() -> None:
    message = refusal("darwin", [SCRIPT, "-q", "-k", "a and b"], {})
    assert message is not None
    assert "uv run python -m pytest -q -k 'a and b'" in message


@pytest.mark.parametrize(
    ("platform", "argv", "environ"),
    [
        ("linux", [SCRIPT], {}),
        ("darwin", ["/repo/.venv/lib/python3.12/site-packages/pytest/__main__.py"], {}),
        ("darwin", [SCRIPT], {"PYTEST_XDIST_WORKER": "gw0"}),
        ("darwin", [], {}),
    ],
)
def test_other_launches_are_allowed(
    platform: str, argv: list[str], environ: dict[str, str]
) -> None:
    assert refusal(platform, argv, environ) is None


@pytest.mark.skipif(sys.platform != "darwin", reason="the leak and the guard are macOS only")
@pytest.mark.parametrize("module", [False, True])
def test_the_suite_enforces_it(module: bool) -> None:
    script = Path(sys.executable).parent / "pytest"
    command = [sys.executable, "-m", "pytest"] if module else [str(script)]
    environ = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    result = subprocess.run(  # noqa: S603 - this interpreter's own pytest
        [*command, "--collect-only", "-q", "-p", "no:cacheprovider", f"{__file__}::test_other_launches_are_allowed"],
        capture_output=True, text=True, env=environ, cwd=REPO_ROOT, timeout=300,
    )
    output = result.stdout + result.stderr
    assert ("uv run python -m pytest" in output) is not module, output
    assert (result.returncode == 0) is module, output
