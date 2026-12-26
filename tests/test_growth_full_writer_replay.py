import copy
import datetime as dt
import json
import re
import runpy
import sys

import httpx
import pytest

from scripts.axiom_growth import (
    model,
    partition_shadow,
    runtime,
    source_parity,
    writer_replay,
    writer_trial,
)
from scripts.axiom_growth import partition_store as ps
from scripts.axiom_growth.partition_bench import LocalObjects
from scripts.axiom_growth.writer_witness import Reference

NOW = dt.datetime(2026, 11, 29, 1, tzinfo=dt.UTC)


class Inputs:
    def __init__(self):
        self.calls = 1
        self.owner = 'c' * 64
        self.fact = model.project_event({'_time': (NOW - dt.timedelta(minutes=3)).isoformat(),
            'event': 'acquisition.signup_completed', 'anonymous_fingerprint': 'a'*64,
            'workspace_fingerprint': 'b'*64, 'account_fingerprint': 'c'*64}, source='axiom')

    def usage(self, *args, **kwargs):
        return [{'event_id': '1'*64, 'event': 'growth.daily_usage', '_time': '2026-11-29T00:00:00Z',
                 'workspace_fingerprint': 'b'*64, 'first_call_at': NOW.isoformat(),
                 'successful_calls': self.calls, 'input_tokens': 5, 'output_tokens': 2}] if self.calls else []

    def events(self, start, end):
        return [dict(self.fact)] if start <= model.date(self.fact['_time']) < end else []

    def gateway_audits(self, lo, hi):
        return []

    def billing_owners(self):
        return [{'workspace_fingerprint': 'b'*64, 'billing_account_fingerprint': self.owner,
                 'billing_owner_observed_at': NOW.isoformat()}]

    def ingest(self, rows):
        pass

    def save(self, _name, _state, gen):
        return str(int(gen)+1)


def qualify(tmp_path, monkeypatch, *, bad_sink=False, alter=False):
    monkeypatch.setenv('GROWTH_BILLING_OWNERS_ENABLED', 'true')
    monkeypatch.setenv('GROWTH_GATEWAY_ATTEMPTS_ENABLED', 'true')
    inp = Inputs()
    db = LocalObjects(tmp_path / 'objects.sqlite')
    initial = {'events': [], 'daily': [], 'hashes': {}, 'watermark': (NOW-dt.timedelta(minutes=5)).isoformat(),
               'gateway_watermark': (NOW-dt.timedelta(minutes=5)).isoformat(), 'repair_day': NOW.date().isoformat()}
    primary, candidate, hashes, gateway = initial, copy.deepcopy(initial), {}, dict(initial)
    totals = []
    for i, count in enumerate((1, 3, 3, 0)):
        inp.calls = count
        now = NOW + i*dt.timedelta(minutes=5)
        writer = Reference(inp)
        primary, _ = runtime.cycle(primary, writer, now, generation=str(i+1))
        reference = writer.receipt(str(i+1), primary)
        visible = []
        if alter:
            inp.owner = 'd'*64
        candidate, hashes, gateway, receipt = writer_replay.run_cut(
            db, candidate, hashes, gateway, inp, now, reference,
            visible.extend, lambda rows=visible: rows + ([{}] if bad_sink else []))
        assert hashes == primary['hashes']
        totals.append(receipt)
    return totals


def test_actual_partition_candidate_compares_all_outputs_and_replays_corrections(tmp_path, monkeypatch):
    first, correction, replay, removal = qualify(tmp_path, monkeypatch)
    assert first['retained_rows'] == first['delivered_rows'] == 3
    assert correction['delivered_rows'] == 2 and replay['delivered_rows'] == 0
    assert removal['retained_rows'] == 2 and removal['delivered_rows'] == 1


@pytest.mark.parametrize(('fault', 'error'), [('alter', 'independent source'), ('bad_sink', 'readback differs')])
def test_never_certifies_mutable_input_or_incomplete_delivery(tmp_path, monkeypatch, fault, error):
    with pytest.raises(ValueError, match=error):
        qualify(tmp_path, monkeypatch, **{fault: True})


class PrivateStore(LocalObjects):
    def __init__(self, path, seed):
        super().__init__(path)
        self.frozen = runtime.pack_checkpoint(runtime.checkpoint_facts(seed))[0]
        self.meta = {}
        self.version = 0

    def seed(self, _generation):
        return 'frozen1', self.frozen

    def put_wire(self, body):
        ref = ps.digest(body)
        self.put(ref, body)
        return ref

    get_wire = LocalObjects.get

    def manifest(self):
        return self.version, copy.deepcopy(self.meta)

    def publish(self, v, meta):
        if v != self.version:
            raise ValueError('conflict')
        self.meta, self.version = copy.deepcopy(meta), v+1


def test_frozen_seed_and_private_cas_only_advance_after_end_to_end_parity(tmp_path, monkeypatch):
    monkeypatch.setenv('GROWTH_BILLING_OWNERS_ENABLED', 'true')
    monkeypatch.setenv('GROWTH_GATEWAY_ATTEMPTS_ENABLED', 'true')
    monkeypatch.setattr(writer_trial, 'SEED_BATCH', 1)
    inp = Inputs()
    first = Reference(inp)
    start = (NOW-dt.timedelta(minutes=5)).isoformat()
    initial = {'events': [], 'daily': [], 'hashes': {}, 'watermark': start, 'gateway_watermark': start}
    generation = '1795900000000000'
    base, _ = runtime.cycle(initial, first, NOW, generation=str(int(generation)-1))
    store = PrivateStore(tmp_path/'trial.sqlite', base)
    assert writer_trial.next_step(store, inp, generation, NOW)['phase'] == 'seed'
    receipt = writer_trial.next_step(store, inp, generation, NOW)
    assert receipt['phase'] == 'active' and not receipt['full_writer_parity']
    prior = copy.deepcopy(store.meta)
    second = Reference(inp)
    later = NOW+dt.timedelta(minutes=5)
    inp.calls = 3
    after, _ = runtime.cycle(base, second, later, generation=generation)
    ref = second.receipt(generation, after)
    monkeypatch.setattr(writer_trial, 'next_cut', lambda *a: ref)
    inp.calls = 4
    with pytest.raises(ValueError, match='source cut'):
        writer_trial.next_step(store, inp, generation, later)
    assert store.meta == prior
    inp.calls = 3
    done = writer_trial.next_step(store, inp, generation, later)
    assert done['full_writer_parity'] and done['delivered_rows'] == 2
    assert store.meta['generation'] == str(int(generation)+1)
    with pytest.raises(ValueError, match='non-advancing'):
        writer_trial.next_step(store, inp, generation, later)


@pytest.mark.parametrize('seconds,steps', [(10, 12), (60, 4), (120, 2), (121, 2), (140, 2), (141, 1), (290, 1)])
def test_a_step_begins_only_if_it_would_end_before_the_next_run(monkeypatch, seconds, steps):
    time = [1000]

    def step(*args, **kwargs):
        time[0] += seconds
        return {'event': 'growth.independent_writer_verified', 'full_writer_parity': False}
    monkeypatch.setattr(writer_trial, 'next_step', step)
    seen = []
    assert writer_trial.catch_up(None, None, '1', emit=seen.append, clock=lambda: time[0]) == 0
    assert len(seen) == steps


def test_the_longest_step_counts_and_not_the_last(monkeypatch):
    time, lasts = [0], iter((100, *[30] * 11))

    def step(*args, **kwargs):
        time[0] += next(lasts)
        return {'event': 'growth.independent_writer_verified', 'full_writer_parity': False}
    monkeypatch.setattr(writer_trial, 'next_step', step)
    seen = []
    assert writer_trial.catch_up(None, None, '1', emit=seen.append, clock=lambda: time[0]) == 0
    assert len(seen) == 4


def test_two_minute_steps_shrink_a_backlog_over_scheduled_invocations(monkeypatch):
    backlog = 12
    clock_s = [0]

    def step(*args, **kwargs):
        nonlocal backlog
        clock_s[0] += 121
        backlog -= 1
        return {'event': 'growth.independent_writer_verified', 'full_writer_parity': backlog == 0}

    monkeypatch.setattr(writer_trial, 'next_step', step)
    for _ in range(10):
        clock_s[0] = 0
        seen = []
        assert writer_trial.catch_up(None, None, '1', emit=seen.append, clock=lambda: clock_s[0]) == 0
        assert len(seen) == 2 and clock_s[0] <= writer_trial.RUN_SECONDS < 300
        # One new primary generation lands before the next 5-minute invocation.
        backlog += 1
    assert backlog == 2


def test_each_catch_up_step_gets_its_own_gateway_deadline_and_page_budget(tmp_path, monkeypatch):
    monkeypatch.setenv('GROWTH_BILLING_OWNERS_ENABLED', 'true')
    monkeypatch.setenv('GROWTH_GATEWAY_ATTEMPTS_ENABLED', 'true')
    monkeypatch.setattr(writer_trial, 'SEED_BATCH', 100)
    inp = Inputs()
    start = (NOW - dt.timedelta(minutes=5)).isoformat()
    initial = {'events': [], 'daily': [], 'hashes': {}, 'watermark': start, 'gateway_watermark': start}
    g0 = '1795900000000000'
    base, _ = runtime.cycle(initial, Reference(inp), NOW, generation=str(int(g0) - 1))
    # Produce two consecutive primary references g0 -> g1 -> g2.
    refs = {}
    current, gen = base, g0
    for step_idx in (1, 2):
        later = NOW + step_idx * dt.timedelta(minutes=5)
        w = Reference(inp)
        current, _ = runtime.cycle(current, w, later, generation=gen)
        refs[gen] = w.receipt(gen, current)
        gen = str(int(gen) + 1)

    store = PrivateStore(tmp_path / 'trial.sqlite', base)
    assert writer_trial.next_step(store, inp, g0, NOW)['phase'] == 'active'

    # Build a real SourceOnly whose gateway_audits reads 15 paginated pages per step
    # (30 total > MAX_GATEWAY_PAGES=20) while monotonic time advances 61s between steps
    # (> GATEWAY_SECONDS=60). Reusing one reader across steps fails with AuditBudgetExceeded.
    monotonic_now = [1000.0]
    monkeypatch.setattr(runtime.time, 'monotonic', lambda: monotonic_now[0])
    page_counter = {'count': 0}

    class FakeCreds:
        valid = True
        token = 'test-token'  # noqa: S105 - mock transport only.

    class PagedSourceOnly(source_parity.SourceOnly):
        def __init__(self):
            self.http = None
            self.credentials = FakeCreds()
            self.project = 'quill-cloud-proxy'
            self.headers = {}
            self.edge = 'https://example.test'

        def events(self, lo, hi):
            return inp.events(lo, hi)

        def usage(self, lo, hi, **kwargs):
            return inp.usage(lo, hi, **kwargs)

        def billing_owners(self):
            return inp.billing_owners()

        def google(self, method, url, **kwargs):
            filt = kwargs['json']['filter']
            if 'growth.writer_reference_v1' in filt:
                for src_gen, payload in refs.items():
                    if f'source_generation="{src_gen}"' in filt:
                        return httpx.Response(200, json={'entries': [{'jsonPayload': payload}]})
                return httpx.Response(200, json={'entries': []})
            # Paginated gateway_audits response: 15 pages per step.
            page_counter['count'] += 1
            in_step = (page_counter['count'] - 1) % 15
            if in_step < 14:
                return httpx.Response(200, json={'entries': [], 'nextPageToken': f'p{in_step + 1}'})
            return httpx.Response(200, json={'entries': []})

    reader = PagedSourceOnly()
    seen = []

    def advance_clock():
        # Advance 61s after each step completes (so step 2 starts past step 1's 60s gateway deadline).
        if seen:
            monotonic_now[0] += 61.0
        return monotonic_now[0]

    rc = writer_trial.catch_up(
        store, reader, g0, emit=seen.append,
        clock=advance_clock, utcnow=lambda: NOW + dt.timedelta(hours=1),
    )
    assert rc == 0
    verified = [r for r in seen if r['event'] == 'growth.independent_writer_verified']
    assert len(verified) == 2
    assert [r['committed_generation'] for r in verified] == [str(int(g0) + 1), str(int(g0) + 2)]
    assert seen[-1]['event'] == 'growth.trial_awaiting_reference'
    assert page_counter['count'] == 30 > runtime.MAX_GATEWAY_PAGES
    assert not hasattr(reader, 'gateway_deadline') and not hasattr(reader, 'gateway_pages')


def test_broken_generation_chain_ends_trial_with_clear_state_line_and_exit_code(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('GROWTH_BILLING_OWNERS_ENABLED', 'true')
    monkeypatch.setenv('GROWTH_GATEWAY_ATTEMPTS_ENABLED', 'true')
    monkeypatch.setattr(writer_trial, 'SEED_BATCH', 100)
    inp = Inputs()
    start = (NOW - dt.timedelta(minutes=5)).isoformat()
    initial = {'events': [], 'daily': [], 'hashes': {}, 'watermark': start, 'gateway_watermark': start}
    g0 = '1795900000000000'
    g_replan = '1795900000000001'
    g_after = '1795900000000002'
    base, _ = runtime.cycle(initial, Reference(inp), NOW, generation=str(int(g0) - 1))
    store = PrivateStore(tmp_path / 'trial.sqlite', base)
    assert writer_trial.next_step(store, inp, g0, NOW)['phase'] == 'active'

    class LoggingStub:
        def __init__(self, latest_entries):
            self.latest_entries = latest_entries
            self.calls = 0

        def google(self, method, url, **kwargs):
            self.calls += 1
            body = kwargs['json']
            if f'source_generation="{g0}"' in body['filter']:
                return httpx.Response(200, json={'entries': []})
            assert body['orderBy'] == 'timestamp desc' and body['pageSize'] == 1
            (until,) = re.findall(r' AND timestamp<="([^"]+)"', body['filter'])
            return httpx.Response(200, json={'entries': [
                entry for entry in self.latest_entries if model.date(entry['timestamp']) <= model.date(until)][:1]})

    # Still waiting when only an earlier reference (source_generation < g0) exists.
    earlier = LoggingStub([{'timestamp': NOW.isoformat(),
                            'jsonPayload': {'source_generation': str(int(g0) - 1), 'committed_generation': g0}}])
    with pytest.raises(writer_trial.NoNextCut):
        writer_trial.next_cut(earlier, g0, NOW + dt.timedelta(minutes=30))
    assert store.meta['phase'] == 'active'

    # A segmented capacity replan committed g_replan without a reference; the next
    # reference starts from g_replan > g0, breaking the chain permanently.
    broken_log = LoggingStub([{'timestamp': (NOW + dt.timedelta(minutes=10)).isoformat(),
                               'jsonPayload': {'source_generation': g_replan, 'committed_generation': g_after}}])
    # The view can show it before an earlier one: for a quarter of an hour it proves nothing.
    with pytest.raises(writer_trial.NoNextCut):
        writer_trial.next_step(store, broken_log, g0, NOW + dt.timedelta(minutes=24))
    assert store.meta['phase'] == 'active'
    with pytest.raises(writer_trial.BrokenGenerationChain, match='primary generation chain broken'):
        writer_trial.catch_up(store, broken_log, g0, emit=lambda _: None, utcnow=lambda: NOW + dt.timedelta(minutes=25))
    assert store.meta['phase'] == 'failed'
    assert store.meta['passed'] is False
    assert store.meta['reason'] == 'generation_chain_broken'
    assert store.meta['observed_source_generation'] == g_replan

    # A subsequent invocation fails immediately from persisted state without querying upstream.
    before_calls = broken_log.calls
    with pytest.raises(writer_trial.BrokenGenerationChain):
        writer_trial.next_step(store, broken_log, g0, NOW + dt.timedelta(minutes=30))
    assert broken_log.calls == before_calls

    # Running __main__ logs growth.independent_writer_failed with the fixed stage and exits 1.
    class StubSourceOnly:
        def __init__(self):
            self.http = type('H', (), {'close': lambda self: None})()
            self.credentials = None

    monkeypatch.setenv('GROWTH_SEED_GENERATION', g0)
    monkeypatch.setattr(source_parity, 'SourceOnly', StubSourceOnly)
    monkeypatch.setattr(
        partition_shadow.ShadowObjects,
        'read_version',
        lambda self, name, limit: (str(store.version), json.dumps(store.meta).encode()),
    )
    monkeypatch.delitem(sys.modules, writer_trial.__name__)
    with pytest.raises(SystemExit) as ended:
        runpy.run_module(writer_trial.__name__, run_name='__main__')
    assert ended.value.code == 1 and ended.value.__suppress_context__
    logged = json.loads(capsys.readouterr().out)
    assert logged == {
        'event': 'growth.independent_writer_failed',
        'stage': 'generation_chain_broken',
        'error_type': 'BrokenGenerationChain',
        'full_writer_parity': False,
    }


def test_waiting_is_not_a_qualifying_receipt(monkeypatch):
    def pending(*args, **kwargs):
        raise writer_trial.NoNextCut
    monkeypatch.setattr(writer_trial, 'next_step', pending)
    seen = []
    assert writer_trial.catch_up(None, None, '1', emit=seen.append) == 0
    assert seen == [{'event': 'growth.trial_awaiting_reference', 'full_writer_parity': False}]
