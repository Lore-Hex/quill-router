"""The work of one comparison of the speculation protocol, counted.

Work, not time: a slow machine does as much of it as a fast one. tracemalloc traces
every thread of a process, so the comparison runs in an interpreter of its own, as in
shadow_v2_pack_round5_peaks. That interpreter runs this file on the protocol module
file it is given, so tests/fixtures/speculation_v1/_mutate.py counts its edited copy.
"""
from __future__ import annotations

import importlib.util
import json
import operator
import os
import subprocess
import sys
import threading
import tracemalloc
from types import ModuleType
from typing import Any, NamedTuple


class Work(NamedTuple):
    equal: bool
    # Lines run, the comparison's own and those of what it calls.
    lines: int
    # Bytes that each line allocates at its most, summed: a copy made in one line.
    allocated: int
    # Places in the lists of the comparison, and of what it calls, that hold another
    # item than a line before: a list that closes up over an item taken from its
    # front, or makes room for one there, moves all the others.
    moved: int


def work_alone(module: ModuleType, shape: str, nodes: int) -> Work:
    """Count the comparison of two equal inputs in a fresh interpreter."""
    assert module.__file__
    done = subprocess.run(  # noqa: S603 - this file, in this interpreter
        [sys.executable, __file__, module.__file__, shape, str(nodes)],
        env={**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))},
        stdout=subprocess.PIPE, text=True, timeout=120, check=False,
    )
    assert done.returncode == 0, "the comparison failed as it was counted"
    return Work(*json.loads(done.stdout))


def _tree(shape: str, nodes: int) -> Any:
    if shape == "wide":
        return [[] for _ in range(nodes)]
    value: Any = 0
    for _ in range(nodes):
        value = [value]
    return value


def _lists(frame: Any, top: Any) -> dict[tuple[int, str], list[Any]]:
    """What the lists hold that the frames from top to frame have in their variables."""
    frames = [frame]
    while frames[-1] is not top:
        frames.append(frames[-1].f_back)
    return {
        (depth, name): list(value)
        for depth, held in enumerate(reversed(frames))
        for name, value in held.f_locals.items() if type(value) is list
    }


def _count(protocol: Any, shape: str, nodes: int) -> Work:
    assert threading.active_count() == 1, threading.enumerate()
    tracemalloc.stop()  # PYTHONTRACEMALLOC may have started it.
    left, right = _tree(shape, nodes), _tree(shape, nodes)
    top: Any = None
    lines = allocated = moved = held = 0
    before: dict[tuple[int, str], list[Any]] = {}

    def trace(frame: Any, event: str, _arg: Any) -> Any:
        nonlocal top, lines, allocated, moved, held, before
        if top is not None:
            allocated += tracemalloc.get_traced_memory()[1] - held
        elif frame.f_code is protocol._equal.__code__:
            top = frame
        else:
            return None
        lines += event == "line"
        now = _lists(frame, top)
        for place, items in now.items():
            moved += sum(map(operator.is_not, before.get(place, ()), items))
        before = now
        if frame is top and event == "return":
            top = None
        tracemalloc.reset_peak()
        held = tracemalloc.get_traced_memory()[0]
        return trace

    tracemalloc.start()
    sys.settrace(trace)
    try:
        equal = protocol._equal(left, right)
    finally:
        sys.settrace(None)
        tracemalloc.stop()
    return Work(equal, lines, allocated, moved)


if __name__ == "__main__":
    path, shape, nodes = sys.argv[1:]
    spec = importlib.util.spec_from_file_location("counted_protocol", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    print(json.dumps(_count(module, shape, int(nodes))))
