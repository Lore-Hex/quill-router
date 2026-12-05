"""Round five bounded-memory workloads, traced in an interpreter of their own.

tracemalloc traces every thread of a process, not one call. A pytest-xdist worker
keeps the threads that earlier tests in it started, and whatever they allocate while
the tracer runs counts toward the peak, so a 2 MB guard measured in the worker can
fail on another test's allocation. isolated_peak() runs the measured call in a
spawned interpreter: one thread, none of the worker's heap, and the same tracer and
bound as before. This module imports only the code under test, so the child starts
in well under a second.
"""
from __future__ import annotations

import json
import multiprocessing
import threading
import tracemalloc
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

from trusted_router import async_settle_shadow_v2_pack_records as records
from trusted_router.detached_jws import canonical

Workload = Callable[[Path], Callable[[], None]]


def traced_peak(call: Callable[[], None]) -> int:
    """Peak bytes this interpreter traced while call ran."""
    tracemalloc.start()
    try:
        call()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def isolated_peak(workload: Workload, root: Path) -> int:
    """Prepare workload under root and trace its call in a fresh spawned interpreter."""
    with multiprocessing.get_context('spawn').Pool(1) as pool:
        return pool.apply_async(_measure_alone, (workload, root)).get(timeout=120)


def _measure_alone(workload: Workload, root: Path) -> int:
    assert threading.active_count() == 1, threading.enumerate()
    tracemalloc.stop()  # The child may inherit PYTHONTRACEMALLOC.
    return traced_peak(workload(root))


def record_spool(root: Path) -> Callable[[], None]:
    """Spool 512 bodies of 32 KiB and read them back twice, one record at a time."""
    spool = records.RecordSpool(root / 'records')

    def call() -> None:
        for index in range(512):
            spool.append(dict(index=index, body=str(index) + 'x' * 32768), keys=('all',))
        assert sum(len(record['body']) for record in spool.lookup('all')) > 16_000_000
        assert [record['index'] for record in spool.lookup('all')] == list(range(512))
    return call


def native_transport(root: Path) -> Callable[[], None]:
    """Write a 16 MiB transport file, then read its rows twice through the spool."""
    path = root / 'native.json'
    with path.open('w') as stream:
        stream.write('{"days":["2026-10-12"],"rows":[')
        for index in range(512):
            if index:
                stream.write(',')
            stream.write(canonical(dict(kind='sample', id=str(index), raw='x' * 32768)).decode())
        stream.write('],"attachments":[],"ledgers":[],"preimages":[]}')

    def call() -> None:
        native = records.captured_native(path, root / 'spool')
        assert sum(1 for _ in native['rows']) == 512
        assert sum(1 for _ in native['rows']) == 512
    return call


def materialised_lookup(root: Path) -> Callable[[], None]:
    """record_spool with a lookup that decodes every record before yielding one."""
    call = record_spool(root)
    lookup = records.RecordSpool.lookup

    def whole(self: records.RecordSpool, key: str) -> Iterator[Any]:
        return iter(list(lookup(self, key)))

    def regressed() -> None:
        with patch.object(records.RecordSpool, 'lookup', whole):
            call()
    return regressed


def whole_file_transport(root: Path) -> Callable[[], None]:
    """native_transport with a reader that parses the whole transport file at once."""
    call = native_transport(root)

    def captured(path: Path, spool: Path) -> dict[str, Any]:
        value = json.loads(path.read_bytes())
        arrays = {name: records.RecordSpool(spool / name)
                  for name in ('rows', 'attachments', 'ledgers', 'preimages')}
        for name, array in arrays.items():
            for item in value.pop(name):
                array.append(item)
        return {**value, **arrays}

    def regressed() -> None:
        with patch.object(records, 'captured_native', captured):
            call()
    return regressed
