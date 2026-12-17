"""The work of one comparison of the speculation protocol, counted.

Work, not time: a slow machine does as much of it as a fast one. tracemalloc traces
every thread of a process, so the comparison runs in an interpreter of its own, as in
shadow_v2_pack_round5_peaks. That interpreter runs this file on the protocol module
file it is given, so tests/fixtures/speculation_v1/_mutate.py counts its edited copy.
"""
from __future__ import annotations

import gc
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
    # Places, in every list but those compared, that hold another item than a line
    # before: a list that closes up over an item taken from its front, or makes
    # room for one there, moves all the others.
    moved: int


def _alone(module: ModuleType, what: str, shape: str, nodes: int) -> Any:
    """Compare two equal inputs in a fresh interpreter. Only a comparison that
    hangs, or does work for each node that grows with the nodes, meets the limit."""
    assert module.__file__
    done = subprocess.run(  # noqa: S603 - this file, in this interpreter
        [sys.executable, __file__, module.__file__, what, shape, str(nodes)],
        env={**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))},
        stdout=subprocess.PIPE, text=True, timeout=120, check=False,
    )
    assert done.returncode == 0, "the comparison failed in its interpreter"
    return json.loads(done.stdout)


def work_alone(module: ModuleType, shape: str, nodes: int) -> Work:
    """Count the comparison of two equal inputs."""
    return Work(*_alone(module, "count", shape, nodes))


def equal_alone(module: ModuleType, shape: str, nodes: int) -> bool:
    """Compare two equal inputs, not counted: for the work that no count shows,
    such as a dict that looks past the entries deleted before."""
    return _alone(module, "compare", shape, nodes)


def _tree(shape: str, nodes: int) -> Any:
    if shape == "scalars":
        return [0] * nodes
    if shape == "wide":
        return [[] for _ in range(nodes)]
    if shape == "lists":
        return [[0] for _ in range(nodes)]
    if shape == "dicts":
        return [{"": 0} for _ in range(nodes)]
    if shape == "keys":
        return dict.fromkeys(map(str, range(nodes)), 0)
    assert shape == "deep"
    value: Any = 0
    for _ in range(nodes):
        value = [value]
    return value


def _load(path: str) -> Any:
    spec = importlib.util.spec_from_file_location("counted_protocol", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _count(path: str, shape: str, nodes: int) -> Work:
    assert threading.active_count() == 1, threading.enumerate()
    tracemalloc.stop()  # PYTHONTRACEMALLOC may have started it.
    _load(path)  # For what it imports.
    left, right = _tree(shape, nodes), _tree(shape, nodes)
    # gc.get_objects() gives only what is made after this, whatever holds it: the
    # module, a variable of any function, an attribute of an object.
    gc.disable()
    gc.freeze()
    protocol = _load(path)
    top: Any = None
    lines = allocated = moved = held = 0
    before: dict[int, tuple[list[Any], tuple[Any, ...]]] = {}

    def trace(frame: Any, event: str, _arg: Any) -> Any:
        nonlocal top, lines, allocated, moved, held, before
        if top is not None:
            allocated += tracemalloc.get_traced_memory()[1] - held
        elif frame.f_code is protocol._equal.__code__:
            top = frame
        else:
            return None
        lines += event == "line"
        now = {}
        for value in gc.get_objects():
            if isinstance(value, list):
                _value, was = before.get(id(value), (value, ()))
                others = sum(map(operator.is_not, was, value))
                moved += others
                same = not others and len(was) == len(value)
                now[id(value)] = value, was if same else tuple(value)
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
    path, what, shape, number = sys.argv[1:]
    nodes = int(number)
    if what == "count":
        print(json.dumps(_count(path, shape, nodes)))
    else:
        print(json.dumps(_load(path)._equal(_tree(shape, nodes), _tree(shape, nodes))))
