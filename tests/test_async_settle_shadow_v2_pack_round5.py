"""Round five source windows and bounded transport regressions."""
from __future__ import annotations

import copy
import json
import threading
import tracemalloc

import pytest

from scripts.async_settle import shadow_v2_window as command
from tests.patience import HANG
from tests.shadow_v2_gate_cache import payloadgraph_shared_lookup_cache  # noqa: F401
from tests.shadow_v2_pack_round5_captures import captured_day
from tests.shadow_v2_pack_round5_peaks import (
    isolated_peak,
    materialised_lookup,
    native_transport,
    record_spool,
    whole_file_transport,
)
from tests.test_async_settle_shadow_v2_pack_window import make_predecessor
from trusted_router.async_settle_shadow_v2_pack_plan import PackFiles
from trusted_router.detached_jws import canonical


@pytest.fixture(scope='module')
def eight_day_sources(tmp_path_factory):
    root = tmp_path_factory.mktemp('eight-real-days')
    days = [f'2026-10-{n:02d}' for n in range(7, 17)]
    plans = {}
    for day in days:
        plans[day] = captured_day(root / day, day)
        plans[day]['source_root'] = day + '/capture'
    files = PackFiles(root)
    previous = []
    for stage in ('transport', 'fleet-budgets-pre', 'shadow-serving', 'fleet-budgets'):
        previous = [make_predecessor(files, 'prior/' + stage, previous)]
    bundle = json.loads((root / days[0] / 'writer/native-complete/bundle.json').read_bytes())
    row = max((row for row in bundle['rows'] if 'sample' in row['kind']),
        key=lambda row: json.loads(row['raw'])['observed_at_us'])
    seed = files.put('window/seed', row['raw'].encode())
    start = json.loads(row['raw'])['observed_at_us']
    selected = dict(interval=dict(seed=seed, start_us=start, end_us=start + 7 * 86400000000), days=days[:8], day_plans=plans, predecessors=previous,
        checkpoint='shadow-serving', required_stages=plans[days[0]]['required_stages'],
        verifiers=plans[days[0]]['verifiers'])
    plan = dict(default_stage='window', stages=dict(window=selected))
    (root / 'plan.json').write_bytes(canonical(plan))
    return root, plan


def test_short_daily_captures_block_declared_seven_day_window(tmp_path, eight_day_sources):
    source, plan = eight_day_sources
    collected = tmp_path / 'collected'
    result = command.window('collect', plan, source=source, out=collected)
    assert result.get('kind') == 'window', result
    assert len(result['inputs']['days']) == 10
    assert result['manifest_complete'] is False and result['proof_complete'] is False
    assert 'WindowWriterCoverage:us-central1' in result['missing']
    assert 'FiniteWindowSchedule' in result['missing']
    assert not (collected / 'day-inputs').exists()
    assert len(result['inputs']['predecessors']) == 4
    for operation in ('review-inputs', 'pack'):
        later = command.window(operation, plan, source=collected, out=tmp_path / operation)
        assert later['complete'] is False
        assert 'IncompleteCapture' in later['missing']
        assert 'WindowWriterCoverage:us-central1' in later['missing']


def test_real_window_missing_support_is_recorded(tmp_path, eight_day_sources):
    source, plan = eight_day_sources
    plan = copy.deepcopy(plan)
    del plan['stages']['window']['day_plans']['2026-10-16']
    result = command.window('collect', plan, source=source, out=tmp_path / 'out')
    assert not result['complete']
    assert 'MissingSupportDay:2026-10-16' in result['missing']
    assert '2026-10-16' in result['inputs']['days']


# The tracer counts every thread in the process. These run in their own interpreter
# (tests/shadow_v2_pack_round5_peaks.py) so threads that earlier tests left in this
# xdist worker cannot add their allocations to the peak.
def test_record_spool_memory_and_repeatable_lookup(tmp_path):
    peak = isolated_peak(record_spool, tmp_path)
    assert peak < 2_000_000, peak


def test_native_transport_is_repeatable_and_bounded(tmp_path):
    peak = isolated_peak(native_transport, tmp_path)
    assert peak < 2_000_000, peak


@pytest.mark.parametrize('regression', [materialised_lookup, whole_file_transport])
def test_isolated_peak_still_fails_a_reader_that_holds_every_row(tmp_path, regression):
    # Negative control: the child traces the reader's own heap, so keeping all
    # 512 bodies of 32 KiB resident at once is far over the 2 MB bound.
    peak = isolated_peak(regression, tmp_path)
    assert peak > 16_000_000, peak


def test_worker_threads_inflate_an_in_process_peak_but_not_the_isolated_one(tmp_path):
    # Stands in for a thread an earlier test left running in this worker.
    stop, first, allocations = threading.Event(), threading.Event(), [0]

    def leftover() -> None:
        while not stop.is_set():
            block = bytearray(8_000_000)
            allocations[0] += 1
            first.set()
            del block
            stop.wait(0.01)

    thread = threading.Thread(target=leftover, daemon=True)
    call = record_spool(tmp_path / 'in-process')
    try:
        tracemalloc.start()
        try:
            thread.start()
            assert first.wait(HANG)
            call()  # The measurement these guards used to make, in this worker.
            _, in_process = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        before = allocations[0]
        isolated = isolated_peak(record_spool, tmp_path / 'isolated')
        assert allocations[0] > before, 'the thread stopped before the child measured'
    finally:
        stop.set()
        if thread.is_alive():
            thread.join()
    assert in_process > 8_000_000, in_process
    assert isolated < 2_000_000, isolated


@pytest.mark.parametrize('day', [f'2026-10-{n:02d}' for n in range(7, 15)])
@pytest.mark.parametrize('producer', ['NativeExport', 'Inventory', 'Readiness', 'Shutdown', 'Budget', 'ExternalPack', 'History'])
def test_every_daily_producer_is_required(tmp_path, eight_day_sources, day, producer):
    source, plan = eight_day_sources
    plan = copy.deepcopy(plan)
    ref = plan['stages']['window']['day_plans'][day]['captures'][producer]
    ref['path'] = 'absent/' + ref['path']
    result = command.window('collect', plan, source=source, out=tmp_path / 'out')
    assert not result['complete']
    assert result['missing'] == ['MissingLaterFilePlan', 'MissingProducer:' + producer]


def test_distinct_idle_and_terminated_original_histories(tmp_path):
    from tests.shadow_v2_pack_round5_captures import lifecycle_capture
    populations = {}
    for state, name in [('idle', 'idle'), ('terminated', 'killed')]:
        original, result, found = lifecycle_capture(tmp_path / state, state)
        assert original[-1]['jsonPayload']['event'] == ('stop' if state == 'idle' else 'kill')
        assert found.complete and not result.missing
        populations[state] = found.boots
        assert len(found.boots) == 1 and found.boots[0]['boot'] == name
        (tmp_path / (state + '.json')).write_bytes(canonical(original))
    assert populations['idle'] != populations['terminated']
