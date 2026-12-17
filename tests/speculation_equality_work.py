"""The work of one comparison of the speculation protocol, counted.

Work, not time: a slow machine does as much of it as a fast one. tracemalloc traces
every thread of a process, so the comparison runs in an interpreter of its own, as in
shadow_v2_pack_round5_peaks. This module imports only the code under test, so that
interpreter starts in well under a second.
"""
from __future__ import annotations

import multiprocessing
import operator
import sys
import threading
import tracemalloc
from typing import Any, NamedTuple

from trusted_router import speculation_protocol as protocol


class Work(NamedTuple):
    equal: bool
    # Lines run, the comparison's own and those of what it calls.
    lines: int
    # Bytes that each line allocates at its most, summed: a copy made in one line.
    allocated: int
    # Places in the comparison's lists that hold another item than a line before: a
    # list that closes up over an item taken from its front moves all the others.
    moved: int


def work_alone(shape: str, nodes: int) -> Work:
    """Count the comparison of two equal inputs in a fresh spawned interpreter."""
    with multiprocessing.get_context("spawn").Pool(1) as pool:
        return pool.apply_async(_count, (shape, nodes)).get(timeout=120)


def _tree(shape: str, nodes: int) -> Any:
    if shape == "wide":
        return [[] for _ in range(nodes)]
    value: Any = 0
    for _ in range(nodes):
        value = [value]
    return value


def _count(shape: str, nodes: int) -> Work:
    assert threading.active_count() == 1, threading.enumerate()
    tracemalloc.stop()  # The child may inherit PYTHONTRACEMALLOC.
    left, right = _tree(shape, nodes), _tree(shape, nodes)
    depth = lines = allocated = moved = held = 0
    before: dict[str, list[Any]] = {}

    def trace(frame: Any, event: str, _arg: Any) -> Any:
        nonlocal depth, lines, allocated, moved, held, before
        if depth:
            allocated += tracemalloc.get_traced_memory()[1] - held
        elif frame.f_code is not protocol._equal.__code__:
            return None
        depth += {"call": 1, "return": -1}.get(event, 0)
        lines += event == "line"
        if frame.f_code is protocol._equal.__code__:
            now = {name: list(value) for name, value in frame.f_locals.items() if type(value) is list}
            for name, items in now.items():
                moved += sum(map(operator.is_not, before.get(name, ()), items))
            before = now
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
