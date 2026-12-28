"""Refuse the ``pytest`` launcher script on macOS; ask for ``python -m pytest``.

``.venv/bin/pytest`` is a script with a ``#!`` line. On macOS (measured on
15.6.1) every script executed by path anywhere beneath a process that started
that way leaks one 1 KB kernel block (zone ``data.kalloc.1024``), which only a
reboot frees. The deploy tests execute scripts by the thousand, and the kernel
panics once the zone is full. Beneath ``python -m pytest`` there is no such
leak. Re-executing from here cannot help: the state survives fork, exec and
posix_spawn, so the command itself has to change.
"""

from __future__ import annotations

import shlex
import sys
from collections.abc import Sequence
from pathlib import PurePath


def refusal(platform: str, argv: Sequence[str]) -> str | None:
    """Why this launch is refused, or None. An xdist worker starts as `python -c`, so it
    passes, and a `pytest` script a test launches is refused like any other."""
    if platform != "darwin" or not argv:
        return None
    if PurePath(argv[0]).name not in {"pytest", "py.test"}:
        return None
    return (
        "On macOS, starting the suite through the `pytest` script leaks kernel memory "
        "until the machine panics (see tests/macos_launch_guard.py). Run instead:\n"
        f"  uv run {shlex.join(['python', '-m', 'pytest', *argv[1:]])}\n"
        "(A debugger or profiler wrapping the script: give it `-m pytest` instead.)"
    )


def enforce() -> None:
    message = refusal(sys.platform, sys.argv)
    if message is not None:
        import pytest

        raise pytest.UsageError(message)


enforce()
