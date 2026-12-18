"""One comparison of the speculation protocol on an input of millions of nodes.

It runs in an interpreter of its own, which can be ended if it does not end. That
interpreter runs this file on the protocol module file it is given, so
tests/fixtures/speculation_v1/_mutate.py compares with its edited copy.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from types import ModuleType
from typing import Any


def equal_alone(module: ModuleType, shape: str, nodes: int) -> bool:
    """Compare two equal inputs: a second or two of work. The limit only ends a
    comparison that hangs or does far too much. How much real time passed says
    nothing of the comparison, so meeting the limit is an OSError, as an
    interpreter that cannot be started is: the test fails, and the mutation run
    does not count it as a mutant found. The tests with equality_work_budget
    count the work itself."""
    assert module.__file__
    try:
        done = subprocess.run(  # noqa: S603 - this file, in this interpreter
            [sys.executable, __file__, module.__file__, shape, str(nodes)],
            env={**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))},
            stdout=subprocess.PIPE, timeout=120, check=False,
        )
    except subprocess.TimeoutExpired as late:
        raise OSError("the comparison's interpreter did not end") from late
    ready, line_end, equal = done.stdout.partition(b"\n")
    if ready + line_end != b"ready\n":
        raise OSError(f"the interpreter ended before the comparison, with {done.returncode}")
    assert done.returncode == 0, "the comparison failed in its interpreter"
    return json.loads(equal)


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
    spec = importlib.util.spec_from_file_location("compared_protocol", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


if __name__ == "__main__":
    path, shape, nodes = sys.argv[1:]
    equal, left, right = _load(path)._equal, _tree(shape, int(nodes)), _tree(shape, int(nodes))
    print("ready", flush=True)
    print(json.dumps(equal(left, right)))
