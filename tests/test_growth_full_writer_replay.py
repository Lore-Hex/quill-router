import copy
import datetime as dt
import gzip
import json
import re
import runpy
import sys

import httpx
import pytest

from scripts.axiom_growth import (
    checkpoint_index,
    model,
    partition_shadow,
    runtime,
    source_parity,
    writer_replay,
    writer_trial,
)
from scripts.axiom_growth import partition_store as ps
from scripts.axiom_growth.partition_bench import LocalObjects
from scripts.axiom_growth.writer_witness import Reference, collection
from tests import terraform_eval, terraform_text
from tests.test_logging_sampling import matches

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

    def save(self, _name, _state, gen, *, now=None, replanned=False):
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
        self.seeds = {'default': runtime.pack_checkpoint(runtime.checkpoint_facts(seed))[0]}
        self.manifest_data = {}
        self.version = 0
        self.directories = {}
        self.seed_reads = 0

    def stage(self, generation, state):
        self.seeds[generation] = runtime.pack_checkpoint(runtime.checkpoint_facts(state))[0]

    def seed(self, generation):
        self.seed_reads += 1
        blob = self.seeds.get(generation, self.seeds['default'])
        return f'frozen-{generation}', blob

    def put_wire(self, body):
        ref = ps.digest(body)
        self.put(ref, body)
        return ref

    get_wire = LocalObjects.get

    def get_directory(self, digest):
        return self.directories.get(digest)

    def put_directory(self, digest, data):
        assert digest not in self.directories
        self.directories[digest] = data

    def manifest(self):
        return self.version, copy.deepcopy(self.manifest_data)

    def publish(self, v, meta):
        if v != self.version:
            raise ValueError('conflict')
        self.manifest_data, self.version = copy.deepcopy(meta), v + 1


def _step(store, io, seed, now):
    return writer_trial.next_step(store, io, seed, lambda: now)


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
    assert _step(store, inp, generation, NOW)['phase'] == 'seed'
    receipt = _step(store, inp, generation, NOW)
    assert receipt['phase'] == 'active' and not receipt['full_writer_parity']
    prior = copy.deepcopy(store.manifest_data)
    second = Reference(inp)
    later = NOW+dt.timedelta(minutes=5)
    inp.calls = 3
    after, _ = runtime.cycle(base, second, later, generation=generation)
    ref = second.receipt(generation, after)
    monkeypatch.setattr(writer_trial, 'next_cut', lambda *a: ref)
    inp.calls = 4
    with pytest.raises(ValueError, match='source cut'):
        _step(store, inp, generation, later)
    assert store.manifest_data == prior
    inp.calls = 3
    done = _step(store, inp, generation, later)
    assert done['full_writer_parity'] and done['delivered_rows'] == 2
    assert store.manifest_data['generation'] == str(int(generation)+1)
    with pytest.raises(ValueError, match='non-advancing'):
        _step(store, inp, generation, later)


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
    assert _step(store, inp, g0, NOW)['phase'] == 'active'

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
                    if f'"{src_gen}"' in filt:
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


def test_broken_generation_chain_waits_from_first_visibility_and_rechecks_before_failing(
    tmp_path, monkeypatch, capsys,
):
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
    assert _step(store, inp, g0, NOW)['phase'] == 'active'

    class LoggingStub:
        billing_owners = inp.billing_owners

        def __init__(self, entries):
            self.entries = entries
            self.queries = []

        def google(self, method, url, **kwargs):
            body = kwargs['json']
            self.queries.append(body['filter'])
            if f'"{g0}"' in body['filter']:
                return httpx.Response(200, json={'entries': []})
            assert body['pageSize'] == 1
            assert 'timestamp<=' not in body['filter']
            # Honor orderBy so switching timestamp desc to asc returns the older entry and fails.
            ordered = sorted(
                self.entries, key=lambda e: e['timestamp'],
                reverse=(body['orderBy'] == 'timestamp desc'),
            )
            return httpx.Response(200, json={'entries': ordered[:1]})

    # Still waiting when only an earlier reference (source_generation < g0) exists.
    earlier = LoggingStub([{'timestamp': NOW.isoformat(),
                            'jsonPayload': {'source_generation': str(int(g0) - 1), 'committed_generation': g0}}])
    with pytest.raises(writer_trial.NoNextCut) as waiting:
        writer_trial.next_cut(earlier, g0, NOW + dt.timedelta(minutes=30))
    assert waiting.value.observed is None
    assert store.manifest_data['phase'] == 'active'
    assert 'later_reference_seen_at' not in store.manifest_data

    # A later reference whose own log timestamp is already 20 minutes old when
    # first visible must NOT immediately fail the trial. Include an older entry
    # too so orderBy='timestamp desc' is exercised against timestamp asc.
    first_sight = NOW + dt.timedelta(minutes=30)
    broken_log = LoggingStub([
        {'timestamp': (first_sight - dt.timedelta(minutes=25)).isoformat(),
         'jsonPayload': {'source_generation': str(int(g0) - 1), 'committed_generation': g0}},
        {'timestamp': (first_sight - dt.timedelta(minutes=20)).isoformat(),
         'jsonPayload': {'source_generation': g_replan, 'committed_generation': g_after}},
    ])
    seen = []
    assert writer_trial.catch_up(store, broken_log, g0, emit=seen.append, clock=lambda: 0.0, utcnow=lambda: first_sight) == 0
    assert seen == [{'event': 'growth.trial_awaiting_reference', 'full_writer_parity': False}]
    assert f'timestamp>="{(first_sight - dt.timedelta(hours=48)).isoformat()}"' in broken_log.queries[0]
    assert store.manifest_data['phase'] == 'active'
    assert store.manifest_data['later_reference_seen_at'] == first_sight.isoformat()
    assert store.manifest_data['observed_source_generation'] == g_replan

    # Hold LOG_DELAY to 15 minutes literally: 14m59s after first sight still waits.
    still_waiting = first_sight + dt.timedelta(minutes=14, seconds=59)
    with pytest.raises(writer_trial.NoNextCut):
        _step(store, broken_log, g0, still_waiting)
    assert store.manifest_data['phase'] == 'active'
    assert store.manifest_data['later_reference_seen_at'] == first_sight.isoformat()

    # At 15 minutes after first sight, the trial asks for g0, sees the later
    # reference, rechecks g0 once more, and only then persists phase=failed.
    broken_log.queries.clear()
    expired = first_sight + dt.timedelta(minutes=15)
    with pytest.raises(writer_trial.BrokenGenerationChain, match='primary generation chain broken'):
        writer_trial.catch_up(store, broken_log, g0, emit=lambda _: None, clock=lambda: 0.0, utcnow=lambda: expired)
    assert len(broken_log.queries) == 3
    assert f'"{g0}"' in broken_log.queries[0]
    assert f'"{g0}"' not in broken_log.queries[1]
    assert f'"{g0}"' in broken_log.queries[2]
    assert store.manifest_data['phase'] == 'failed'
    assert store.manifest_data['passed'] is False
    assert store.manifest_data['reason'] == 'generation_chain_broken'
    assert store.manifest_data['observed_source_generation'] == g_replan

    # A subsequent invocation fails immediately from persisted state without querying upstream.
    before_calls = len(broken_log.queries)
    with pytest.raises(writer_trial.BrokenGenerationChain):
        _step(store, broken_log, g0, expired + dt.timedelta(minutes=5))
    assert len(broken_log.queries) == before_calls

    # Running __main__ logs growth.independent_writer_failed with the fixed stage and exits 1.
    class StubSourceOnly:
        def __init__(self):
            self.http = type('H', (), {'close': lambda self: None})()
            self.credentials = None

    read_names = []

    def fake_read_version(self, name, limit):
        read_names.append(name)
        return str(store.version), json.dumps(store.manifest_data).encode()

    monkeypatch.setenv('GROWTH_SEED_GENERATION', g0)
    monkeypatch.setattr(source_parity, 'SourceOnly', StubSourceOnly)
    monkeypatch.setattr(partition_shadow.ShadowObjects, 'read_version', fake_read_version)
    monkeypatch.delitem(sys.modules, writer_trial.__name__)
    with pytest.raises(SystemExit) as ended:
        runpy.run_module(writer_trial.__name__, run_name='__main__')
    assert ended.value.code == 1 and ended.value.__suppress_context__
    assert read_names == [f'trial-v1/{g0}/manifest']
    logged = json.loads(capsys.readouterr().out)
    assert logged == {
        'event': 'growth.independent_writer_failed',
        'stage': 'generation_chain_broken',
        'error_type': 'BrokenGenerationChain',
        'full_writer_parity': False,
    }


def test_a_writer_that_is_over_its_budget_is_named_in_the_log():
    """What the runbook says of a seed that is too large for the trial."""
    with pytest.raises(ValueError) as over:
        ps.Transaction(writer_replay.PrivateFork(None), max_io_bytes=1).charge(2)
    assert writer_trial.failure(over.value)['stage'] == 'writer_io_budget'


def test_first_sight_and_log_delay_account_for_slow_lookups(tmp_path, monkeypatch):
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
    clock_now = [NOW]

    class SlowStore(PrivateStore):
        def manifest(self):
            clock_now[0] += dt.timedelta(seconds=15)
            return super().manifest()

    store = SlowStore(tmp_path / 'trial.sqlite', base)
    assert _step(store, inp, g0, NOW)['phase'] == 'active'

    class SlowLookup:
        billing_owners = inp.billing_owners

        def google(self, method, url, **kwargs):
            filt = kwargs['json']['filter']
            if f'"{g0}"' in filt:
                clock_now[0] += dt.timedelta(seconds=20)
                return httpx.Response(200, json={'entries': []})
            clock_now[0] += dt.timedelta(seconds=25)
            return httpx.Response(200, json={'entries': [
                {'timestamp': NOW.isoformat(),
                 'jsonPayload': {'source_generation': g_replan, 'committed_generation': g_after}},
            ]})

    io = SlowLookup()
    # First sight: manifest takes 15s and next_cut takes 45s (20s + 25s).
    # later_reference_seen_at must be sampled after next_cut returns (+60s).
    run1_start = NOW + dt.timedelta(minutes=30)
    clock_now[0] = run1_start
    seen = []
    assert writer_trial.catch_up(store, io, g0, emit=seen.append, clock=lambda: 0.0, utcnow=lambda: clock_now[0]) == 0
    seen_at = run1_start + dt.timedelta(seconds=60)
    assert store.manifest_data['later_reference_seen_at'] == seen_at.isoformat()

    # Subsequent check: before next_cut starts, elapsed is 14m59s (manifest took 15s).
    # Even though next_cut takes 45s and finishes at 15m44s after seen_at, the check
    # must use the time from before the lookup and keep waiting.
    clock_now[0] = seen_at + dt.timedelta(minutes=14, seconds=44)
    seen.clear()
    assert writer_trial.catch_up(store, io, g0, emit=seen.append, clock=lambda: 0.0, utcnow=lambda: clock_now[0]) == 0
    assert seen == [{'event': 'growth.trial_awaiting_reference', 'full_writer_parity': False}]
    assert clock_now[0] == seen_at + dt.timedelta(minutes=15, seconds=44)
    assert store.manifest_data['phase'] == 'active'

    # Once the time taken before next_cut reaches 15 minutes, recheck and fail.
    clock_now[0] = seen_at + dt.timedelta(minutes=14, seconds=45)
    with pytest.raises(writer_trial.BrokenGenerationChain):
        writer_trial.catch_up(store, io, g0, emit=lambda _: None, clock=lambda: 0.0, utcnow=lambda: clock_now[0])
    assert store.manifest_data['phase'] == 'failed'


class PagedLog:
    """The log view of a trial at G0, with what the primary job wrote there and
    much that is none of it, of which a search gives what its own filter has: how
    many pages without an entry come before what each search finds."""

    VIEW = 'projects/quill-cloud-proxy/locations/global/buckets/tr-growth-source/views/_AllLogs'

    def __init__(self, inp, *, exact=(), later=(), empty=0, split=False):
        self.inp, self.found = inp, {'exact': list(exact), 'later': list(later)}
        self.empty, self.split = {'exact': empty, 'later': empty}, split
        self.pages = {'exact': [], 'later': []}

    def _entries(self, body):
        """The references by when they were written, each a second after the one before."""
        def entry(at, payload, kind='cloud_run_job', job='trusted-router-growth-sync'):
            return {'resource': {'type': kind, 'labels': {'job_name': job}}, 'timestamp': at.isoformat(), 'jsonPayload': payload}

        began = NOW + dt.timedelta(minutes=5)
        there = [entry(began + dt.timedelta(seconds=n), ref) for n, ref in enumerate([*self.found['exact'], *self.found['later']])]
        other = {'event': 'growth.writer_reference_v1', 'source_generation': G0, 'committed_generation': '1'}
        there += [entry(began, other, job=job) for job in ('trusted-router-growth-writer-trial', 'trusted-router-growth-partition-shadow')]
        there += [entry(began, {**other, 'event': 'growth.sync_success'}), entry(began, other, kind='cloud_run_revision'),
                  entry(began - dt.timedelta(days=3), other)]
        by, _, way = body['orderBy'].partition(' ')
        assert by == 'timestamp' and way in ('', 'asc', 'desc')
        return sorted((one for one in there if matches(body['filter'], one)), key=lambda one: one[by], reverse=way == 'desc')

    def __getattr__(self, name):
        return getattr(self.inp, name)

    def google(self, method, url, **kwargs):
        assert (method, url) == ('POST', 'https://logging.googleapis.com/v2/entries:list')
        body = kwargs['json']
        assert body['resourceNames'] == [self.VIEW]
        search = 'exact' if G0 in body['filter'] else 'later'
        token = body.get('pageToken')
        self.pages[search].append(token)
        at = 0 if token is None else int(token.removeprefix(f'{search}-'))
        entries = self._entries(body)
        # A page after the empty ones holds all that is left, or a single entry.
        pages = [[]] * self.empty[search] + ([[entry] for entry in entries] + [[]] if self.split else [entries])
        reply = {'entries': pages[at]} if pages[at] else {}
        if at + 1 < len(pages):
            reply['nextPageToken'] = f'{search}-{at + 1}'
        return httpx.Response(200, json=reply)


G0, G1, G2 = '1795900000000000', '1795900000000001', '1795900000000002'


def _active_trial(tmp_path, monkeypatch):
    """A trial that waits for G0's reference, that reference, and the one after it."""
    monkeypatch.setenv('GROWTH_BILLING_OWNERS_ENABLED', 'true')
    monkeypatch.setenv('GROWTH_GATEWAY_ATTEMPTS_ENABLED', 'true')
    monkeypatch.setattr(writer_trial, 'SEED_BATCH', 100)
    inp = Inputs()
    start = (NOW - dt.timedelta(minutes=5)).isoformat()
    initial = {'events': [], 'daily': [], 'hashes': {}, 'watermark': start, 'gateway_watermark': start}
    base, _ = runtime.cycle(initial, Reference(inp), NOW, generation=str(int(G0) - 1))
    refs, state = [], base
    for source, committed, minutes in ((G0, G1, 5), (G1, G2, 10)):
        seen = Reference(inp)
        state, _ = runtime.cycle(state, seen, NOW + dt.timedelta(minutes=minutes), generation=source)
        refs.append({**seen.receipt(source, state), 'committed_generation': committed})
    store = PrivateStore(tmp_path / 'trial.sqlite', base)
    assert _step(store, inp, G0, NOW)['phase'] == 'active'
    return store, inp, *refs


@pytest.mark.parametrize(('empty', 'split'), [
    (0, False), (0, True), (1, False), (1, True), (8, True), (9, False)])  # On page ten, or on nine with a tenth after it.
def test_reference_after_empty_pages_is_found_and_a_second_one_refused(tmp_path, monkeypatch, empty, split):
    store, inp, ref, after = _active_trial(tmp_path, monkeypatch)
    now = NOW + dt.timedelta(minutes=6)
    twice = PagedLog(inp, exact=[ref, ref], empty=empty, split=split)
    with pytest.raises(ValueError, match='ambiguous next primary generation'):
        _step(store, twice, G0, now)
    log = PagedLog(inp, exact=[ref], later=[after], empty=empty, split=split)
    receipt = _step(store, log, G0, now)
    assert receipt['event'] == 'growth.independent_writer_verified' and receipt['full_writer_parity'] is True
    assert receipt['committed_generation'] == store.manifest_data['generation'] == G1
    # Each page is asked for once, by the token that the one before gave.
    assert log.pages == {'exact': [None, *(f'exact-{n}' for n in range(1, empty + 1 + split))], 'later': []}


def test_later_reference_after_empty_pages_breaks_the_chain(tmp_path, monkeypatch):
    store, inp, _, after = _active_trial(tmp_path, monkeypatch)
    log = PagedLog(inp, later=[after], empty=3)
    now = NOW + dt.timedelta(minutes=30)
    with pytest.raises(writer_trial.NoNextCut) as waiting:
        _step(store, log, G0, now)
    assert waiting.value.observed == G1 == store.manifest_data['observed_source_generation']
    assert log.pages == {name: [None, *(f'{name}-{n}' for n in (1, 2, 3))] for name in ('exact', 'later')}
    with pytest.raises(writer_trial.BrokenGenerationChain):
        _step(store, log, G0, now + dt.timedelta(minutes=15))
    assert store.manifest_data['phase'] == 'failed'


@pytest.mark.parametrize('search', ['exact', 'later', 'recheck'])
def test_search_that_is_cut_short_is_no_answer(tmp_path, monkeypatch, search):
    store, inp, ref, after = _active_trial(tmp_path, monkeypatch)
    now = NOW + dt.timedelta(minutes=30)
    log = PagedLog(inp, later=[after])
    if search == 'recheck':
        # The later one was seen 15 minutes ago, and only the last look at the view is cut short.
        with pytest.raises(writer_trial.NoNextCut):
            _step(store, log, G0, now)
        now += dt.timedelta(minutes=15)
        looks = []
        whole = writer_trial.find_cut

        def find_cut(*args):
            looks.append(args)
            log.empty['exact'] = 0 if len(looks) == 1 else 10
            return whole(*args)

        monkeypatch.setattr(writer_trial, 'find_cut', find_cut)
    else:
        log.empty[search] = 10  # So that what there is stands on page eleven.
        log.found['exact'] = [ref] if search == 'exact' else []
    before, version = copy.deepcopy(store.manifest_data), store.version
    log.pages = {'exact': [], 'later': []}
    seen = []
    assert writer_trial.catch_up(store, log, G0, emit=seen.append, clock=lambda: 0.0, utcnow=lambda: now) == 0
    assert seen == [{'event': 'growth.trial_awaiting_reference', 'search': 'incomplete', 'full_writer_parity': False}]
    # Neither a find nor an absence: the trial stands as it did.
    assert (store.manifest_data, store.version) == (before, version)
    assert {name: len(pages) for name, pages in log.pages.items()} == {
        'exact': {'exact': 10, 'later': 1, 'recheck': 11}[search],
        'later': {'exact': 0, 'later': 10, 'recheck': 1}[search],
    }


def test_one_reference_before_the_search_is_cut_short_is_not_yet_the_only_one(tmp_path, monkeypatch):
    store, inp, ref, _ = _active_trial(tmp_path, monkeypatch)
    log = PagedLog(inp, exact=[ref])

    def google(method, url, **kwargs):
        first = 'pageToken' not in kwargs['json']
        return httpx.Response(200, json={'nextPageToken': 'more', **({'entries': [{'jsonPayload': ref}]} if first else {})})

    log.google = google
    before = copy.deepcopy(store.manifest_data)
    with pytest.raises(writer_trial.IncompleteSearch):
        _step(store, log, G0, NOW + dt.timedelta(minutes=6))
    assert store.manifest_data == before


def minute(minutes):
    return NOW + dt.timedelta(minutes=minutes)


class Directory(Inputs):
    """The sources of a day on which the workspace directory is replaced: each
    version from its minute on, with whom it says the workspace belongs to."""

    def __init__(self, *versions):
        super().__init__()
        self.versions, self.at, self.reads = versions, NOW, 0

    def billing_owners(self):
        self.reads += 1
        since, owner = [one for one in self.versions if minute(one[0]) <= self.at][-1]
        return [{'workspace_fingerprint': 'b'*64, 'billing_account_fingerprint': owner*64,
                 'billing_owner_observed_at': minute(since).isoformat()}]


def _directory_day(tmp_path, monkeypatch, *versions, cuts=(5, 10, 15)):
    """A primary that has exported every few minutes since its seed, and the empty store of the seed's trial."""
    monkeypatch.setenv('GROWTH_BILLING_OWNERS_ENABLED', 'true')
    monkeypatch.setenv('GROWTH_GATEWAY_ATTEMPTS_ENABLED', 'true')
    monkeypatch.setattr(writer_trial, 'SEED_BATCH', 1)
    io, start = Directory(*versions), minute(-5).isoformat()
    initial = {'events': [], 'daily': [], 'hashes': {}, 'watermark': start, 'gateway_watermark': start}
    seed, _ = runtime.cycle(initial, Reference(io), NOW, generation=str(int(G0) - 1))
    state, refs, generation = seed, {}, int(G0)
    for minutes in cuts:
        io.at, seen = minute(minutes), Reference(io)
        state, _ = runtime.cycle(state, seen, io.at, generation=str(generation))
        refs[str(generation)] = {**seen.receipt(str(generation), state), 'committed_generation': str(generation + 1)}
        generation += 1

    def google(method, url, **kwargs):
        # Each reference is in the log view from its own cycle on.
        found = [ref for source, ref in refs.items()
                 if f'"{source}"' in kwargs['json']['filter'] and model.date(ref['cycle_at']) <= io.at]
        return httpx.Response(200, json={'entries': [{'jsonPayload': ref} for ref in found]})

    io.google, io.reads = google, 0
    return io, PrivateStore(tmp_path / 'trial.sqlite', seed), refs


def _run_at(io, store, minutes):
    """One run of the trial's job, and what it says."""
    io.at, said = minute(minutes), []
    # No step takes any time: how many there are is RUN_SECONDS's to say.
    assert writer_trial.catch_up(store, io, G0, emit=said.append, clock=lambda: 0.0, utcnow=lambda: io.at) == 0
    return [line.get('phase') or line.get('committed_generation') or line['event'] for line in said]


def test_directory_replaced_since_a_cut_is_the_one_that_the_trial_kept(tmp_path, monkeypatch):
    # New with nothing changed but its time, then with another owner, while the seed is still read and after.
    io, store, refs = _directory_day(tmp_path, monkeypatch, (0, 'c'), (12, 'c'), (31, 'd'), (58, 'e'), cuts=(5, 10, 15, 32, 40, 59, 62))
    monkeypatch.setattr(writer_trial, 'RUN_SECONDS', -1)  # One step a run.
    assert [_run_at(io, store, minutes) for minutes in (6, 11, 14)] == [['seed'], ['active'], [str(int(G0) + 1)]]
    assert len(store.directories) == 2
    # Behind by most of an hour: each run sees what the directory is then, and cuts older than that are still made with theirs.
    monkeypatch.setattr(writer_trial, 'RUN_SECONDS', 280)
    waiting = 'growth.trial_awaiting_reference'
    monkeypatch.setattr(writer_trial, 'find_cut', lambda *_args: None)
    monkeypatch.setattr(writer_trial, '_references', lambda *_args: [])
    assert [_run_at(io, store, minutes) for minutes in (33, 57)] == [[waiting], [waiting]]
    monkeypatch.undo()
    monkeypatch.setenv('GROWTH_BILLING_OWNERS_ENABLED', 'true')
    monkeypatch.setenv('GROWTH_GATEWAY_ATTEMPTS_ENABLED', 'true')
    io.reads = 0
    # Up to the first one that is fresh, with which a run ends.
    assert _run_at(io, store, 63) == [str(int(G0) + n) for n in range(2, 7)]
    assert len(store.directories) == 4 and io.reads == 1
    assert _run_at(io, store, 63) == [str(int(G0) + 7)]
    read_at = {ref['billing_read_at'] for ref in refs.values()}
    assert len(read_at) == 7 and store.manifest_data['generation'] == str(int(G0) + 7)
    # And what it certifies names the owner of then.
    control = checkpoint_index.expand(runtime.unpack_checkpoint(store.get_wire(store.manifest_data['control'])))
    assert [row['billing_account_fingerprint'] for row in control['billing_owners']] == ['e'*64]


def test_first_cut_has_the_directory_of_the_seed_when_the_first_run_does_not(tmp_path, monkeypatch):
    io, store, _refs = _directory_day(tmp_path, monkeypatch, (0, 'c'), (8, 'd'), cuts=(5, 10))
    assert _run_at(io, store, 11) == ['seed', 'active', str(int(G0) + 1)]
    assert store.seed_reads == 1  # A run reads the whole seed once, however many steps it takes of it.
    assert _run_at(io, store, 11) == [str(int(G0) + 2)]
    assert len(store.directories) == 2


def test_directory_that_was_there_only_while_the_seed_was_read_is_kept(tmp_path, monkeypatch):
    """Each of these runs has another one, and the cut has the first run's."""
    io, store, _refs = _directory_day(tmp_path, monkeypatch, (0, 'c'), (7, 'd'), (31, 'e'), (61, 'f'), cuts=(10,))
    monkeypatch.setattr(writer_trial, 'RUN_SECONDS', -1)  # One step a run.
    assert [_run_at(io, store, minutes) for minutes in (11, 33, 63)] == [['seed'], ['active'], [str(int(G0) + 1)]]
    assert len(store.directories) == 4


def test_directory_replaced_during_a_run_is_read_once_more(tmp_path, monkeypatch):
    io, store, _refs = _directory_day(tmp_path, monkeypatch, (0, 'c'), (9, 'd'), cuts=(5, 10))
    assert _run_at(io, store, 6)[-1] == str(int(G0) + 1)
    find_cut = writer_trial.find_cut

    def slow(*args):
        io.at = minute(10)
        return find_cut(*args)

    monkeypatch.setattr(writer_trial, 'find_cut', slow)
    io.reads = 0
    assert _run_at(io, store, 8) == [str(int(G0) + 2)]
    assert io.reads == 2 and len(store.directories) == 2


def test_cut_whose_directory_was_never_seen_is_not_certified(tmp_path, monkeypatch):
    io, store, _refs = _directory_day(tmp_path, monkeypatch, (0, 'c'), (9, 'd'), (36, 'd'), cuts=(5, 10))
    assert _run_at(io, store, 6)[-1] == str(int(G0) + 1)
    before, version = copy.deepcopy(store.manifest_data), store.version
    for _run in range(2):
        with pytest.raises(ValueError) as missed:
            _run_at(io, store, 37)
        assert writer_trial.failure(missed.value) == {
            'event': 'growth.independent_writer_failed', 'stage': 'directory_missed',
            'error_type': 'ValueError', 'full_writer_parity': False}
        assert (store.manifest_data, store.version) == (before, version)


@pytest.mark.parametrize('kept', ['another', 'fewer', 'none', 'cut short', 'empty', 'no gzip', 'broken gzip', 'no JSON', 'no list', 'no rows'])
def test_kept_directory_that_is_not_what_it_was_is_not_used(tmp_path, monkeypatch, kept):
    io, store, _refs = _directory_day(tmp_path, monkeypatch, (0, 'c'), (9, 'd'), cuts=(5, 10))
    assert _run_at(io, store, 6)[-1] == str(int(G0) + 1)
    monkeypatch.setattr(writer_trial, 'find_cut', lambda *_args: None)
    monkeypatch.setattr(writer_trial, '_references', lambda *_args: [])
    _run_at(io, store, 11)
    monkeypatch.undo()
    monkeypatch.setenv('GROWTH_BILLING_OWNERS_ENABLED', 'true')
    monkeypatch.setenv('GROWTH_GATEWAY_ATTEMPTS_ENABLED', 'true')
    one, two = store.directories
    rows = ps.decode(store.directories[two])
    whole = store.directories[two]
    store.directories[two] = {
        'another': store.directories[one], 'fewer': ps.encode([]), 'none': ps.encode([*rows, *rows]),
        'cut short': whole[:-9], 'empty': b'', 'no gzip': b'<html>', 'broken gzip': whole[:10] + b'\xff' * 9 + whole[19:],
        'no JSON': gzip.compress(b'['), 'no list': ps.encode({'rows': 1}), 'no rows': ps.encode([1]),
    }[kept]
    before = copy.deepcopy(store.manifest_data)
    with pytest.raises(ValueError) as differs:
        _run_at(io, store, 12)
    assert writer_trial.failure(differs.value)['stage'] == 'directory_kept' and store.manifest_data == before


def test_kept_directory_is_written_once_and_holds_the_most_there_can_be():
    objects, wrote = {}, []

    def respond(request):
        if request.method == 'POST':
            name = request.url.params['name']
            wrote.append(name)
            if request.url.params['ifGenerationMatch'] != '0' or name in objects:
                return httpx.Response(412)
            objects[name] = request.content
            return httpx.Response(200, json={'generation': '1'})
        body = objects.get(request.url.path.split('/o/', 1)[1])
        if body is None:
            return httpx.Response(404)
        media = request.url.params.get('alt') == 'media'
        return httpx.Response(200, content=body) if media else httpx.Response(200, json={'generation': '1', 'size': str(len(body))})

    io = Inputs()
    io.credentials = type('Credentials', (), {'valid': True, 'token': 'test'})()
    rows = [{'workspace_fingerprint': model.digest(f'w{n}'), 'billing_account_fingerprint': model.digest(f'a{n}'),
             'billing_owner_observed_at': '2026-11-29T01:00:00.123456Z'} for n in range(50_000)]
    read = {'source': 'billing_owners', **collection(rows)}
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        io.http = client
        store = writer_trial.PrivateData(io, G0)
        for _run in range(2):
            writer_trial.keep_directory(store, rows)
        assert wrote == [f'trial-v1/{G0}/owners/{read["sha256"]}'] == list(objects)
        # Another run may have written it since this one looked.
        store.put_directory(read['sha256'], b'')
        # Any other answer is said at once, and not by a cut that finds nothing.
        for refused, said in ((404, 'workspace directory write failed'), (403, 'HTTP 403'), (503, 'HTTP 503')):
            with httpx.Client(transport=httpx.MockTransport(
                lambda request, status=refused: httpx.Response(404 if request.method == 'GET' else status),
            )) as io.http, pytest.raises((ValueError, RuntimeError), match=said):
                writer_trial.keep_directory(writer_trial.PrivateData(io, G0), rows[:1])
        assert writer_trial.directory_of(store, io, {'sources': [read]}) == rows
        assert len(rows) == runtime.MAX_BILLING_OWNERS


@pytest.mark.parametrize('sources', [[], [{'source': 'billing_owners', 'rows': 1, 'sha256': '../manifest'}], 'twice'])
def test_reference_without_one_directory_is_no_cut(tmp_path, monkeypatch, sources):
    store, inp, ref, _ = _active_trial(tmp_path, monkeypatch)
    owners = [read for read in ref['sources'] if read['source'] == 'billing_owners']
    others = [read for read in ref['sources'] if read['source'] != 'billing_owners']
    log = PagedLog(inp, exact=[{**ref, 'sources': others + (owners * 2 if sources == 'twice' else sources)}])
    before = copy.deepcopy(store.manifest_data)
    with pytest.raises(ValueError, match='independent source cut or cursor differs'):
        _step(store, log, G0, NOW + dt.timedelta(minutes=6))
    assert store.manifest_data == before


@pytest.mark.parametrize('over', ['expired', 'failed', 'seed too old'])
def test_trial_that_is_over_keeps_no_more_of_the_directory(tmp_path, monkeypatch, over):
    io, store, _refs = _directory_day(tmp_path, monkeypatch, (0, 'c'), (9, 'd'), cuts=(5,))
    if over != 'seed too old':
        _run_at(io, store, 6)
        store.manifest_data.update({'expired': {'expires': minute(10).isoformat()}, 'failed': {'phase': 'failed'}}[over])
    kept, io.reads = dict(store.directories), 0
    with pytest.raises(ValueError):
        _run_at(io, store, 10 if over != 'seed too old' else 36 * 60)
    assert store.directories == kept and io.reads == 0


class Clock:
    """Stands at a time until a test moves it on."""

    def __init__(self, at):
        self.at = at

    def __call__(self):
        return self.at


@pytest.mark.parametrize('done', ['before', 'at the end', 'after', 'while it is published'])
def test_step_that_ends_with_the_trial_or_later_qualifies_nothing(tmp_path, monkeypatch, done):
    store, inp, ref, _ = _active_trial(tmp_path, monkeypatch)
    now = NOW + dt.timedelta(minutes=6)
    end = now + dt.timedelta(seconds=25)
    store.manifest_data['expires'] = end.isoformat()
    clock, log = Clock(now), PagedLog(inp, exact=[ref])
    run_cut, publish = writer_replay.run_cut, store.publish

    def slow_cut(*args):
        cut = run_cut(*args)
        clock.at = {'before': end - dt.timedelta(microseconds=1), 'at the end': end,
                    'after': end + dt.timedelta(seconds=25)}.get(done, now)
        return cut

    def slow_publish(*args):
        publish(*args)
        if done == 'while it is published':
            clock.at = end

    monkeypatch.setattr(writer_replay, 'run_cut', slow_cut)
    monkeypatch.setattr(store, 'publish', slow_publish)
    before = copy.deepcopy(store.manifest_data)
    if done in ('at the end', 'after'):
        with pytest.raises(ValueError, match='private trial horizon exceeded') as ended:
            writer_trial.next_step(store, log, G0, clock)
        assert writer_trial.failure(ended.value)['stage'] == 'trial_expired'
        assert store.manifest_data == before
        return
    receipt = writer_trial.next_step(store, log, G0, clock)
    assert receipt['event'] == 'growth.independent_writer_verified'
    assert store.manifest_data['generation'] == G1 and receipt['source_lag_seconds'] <= 900
    assert receipt['full_writer_parity'] is (done == 'before')


@pytest.mark.parametrize('ends', ['first sight', 'failure'])
def test_trial_that_ended_during_a_search_records_nothing_more(tmp_path, monkeypatch, ends):
    store, inp, _, after = _active_trial(tmp_path, monkeypatch)
    now = NOW + dt.timedelta(minutes=30)
    if ends == 'failure':
        with pytest.raises(writer_trial.NoNextCut):
            _step(store, PagedLog(inp, later=[after]), G0, now)
        now += dt.timedelta(minutes=15)
    end = now + dt.timedelta(seconds=25)
    store.manifest_data['expires'] = end.isoformat()
    clock, log = Clock(now), PagedLog(inp, later=[after])
    google = log.google

    def slow(*args, **kwargs):
        clock.at = end
        return google(*args, **kwargs)

    log.google = slow
    before = copy.deepcopy(store.manifest_data)
    with pytest.raises(ValueError, match='private trial horizon exceeded'):
        writer_trial.next_step(store, log, G0, clock)
    assert store.manifest_data == before


@pytest.mark.parametrize(('age', 'done', 'error'), [
    (dt.timedelta(hours=36), dt.timedelta(), 'bootstrap exceeds private trial replay horizon'),
    (dt.timedelta(hours=36, microseconds=-1), dt.timedelta(), None),
    (dt.timedelta(hours=36, microseconds=-1), dt.timedelta(microseconds=1), 'private trial horizon exceeded'),
])
def test_seed_starts_no_trial_at_its_36_hours(tmp_path, monkeypatch, age, done, error):
    monkeypatch.setenv('GROWTH_BILLING_OWNERS_ENABLED', 'true')
    monkeypatch.setenv('GROWTH_GATEWAY_ATTEMPTS_ENABLED', 'true')
    monkeypatch.setattr(writer_trial, 'SEED_BATCH', 1)
    inp = Inputs()
    start = (NOW - dt.timedelta(minutes=5)).isoformat()
    initial = {'events': [], 'daily': [], 'hashes': {}, 'watermark': start, 'gateway_watermark': start}
    base, _ = runtime.cycle(initial, Reference(inp), NOW, generation=str(int(G0) - 1))
    store = PrivateStore(tmp_path / 'trial.sqlite', base)
    clock = Clock(model.date(base['watermark']) + age)
    put_wire = store.put_wire

    def slow(body):
        clock.at = model.date(base['watermark']) + age + done
        return put_wire(body)

    monkeypatch.setattr(store, 'put_wire', slow)
    if error:
        with pytest.raises(ValueError, match=error):
            writer_trial.next_step(store, inp, G0, clock)
        assert store.manifest_data == {}
    else:
        assert writer_trial.next_step(store, inp, G0, clock)['phase'] == 'seed'


@pytest.mark.parametrize('arrive_during_recheck', [False, True])
def test_late_expected_reference_clears_gap_fields_and_completes_trial(
    tmp_path, monkeypatch, arrive_during_recheck,
):
    monkeypatch.setenv('GROWTH_BILLING_OWNERS_ENABLED', 'true')
    monkeypatch.setenv('GROWTH_GATEWAY_ATTEMPTS_ENABLED', 'true')
    monkeypatch.setattr(writer_trial, 'SEED_BATCH', 100)
    inp = Inputs()
    start = (NOW - dt.timedelta(minutes=5)).isoformat()
    initial = {'events': [], 'daily': [], 'hashes': {}, 'watermark': start, 'gateway_watermark': start}
    g0 = '1795900000000000'
    g1 = '1795900000000001'
    base, _ = runtime.cycle(initial, Reference(inp), NOW, generation=str(int(g0) - 1))
    w1 = Reference(inp)
    after1, _ = runtime.cycle(base, w1, NOW + dt.timedelta(minutes=5), generation=g0)
    ref_g0 = w1.receipt(g0, after1)
    w2 = Reference(inp)
    after2, _ = runtime.cycle(after1, w2, NOW + dt.timedelta(minutes=10), generation=g1)
    ref_g1 = w2.receipt(g1, after2)

    store = PrivateStore(tmp_path / 'trial.sqlite', base)
    assert _step(store, inp, g0, NOW)['phase'] == 'active'

    class OutOfOrderIO:
        def __init__(self):
            self.expected_visible = False
            self.reveal_on_recheck = False
            self.g0_queries = 0

        events = inp.events
        usage = inp.usage
        gateway_audits = inp.gateway_audits
        billing_owners = inp.billing_owners

        def google(self, method, url, **kwargs):
            filt = kwargs['json']['filter']
            if f'"{g0}"' in filt:
                self.g0_queries += 1
                if self.expected_visible or (self.reveal_on_recheck and self.g0_queries >= 2):
                    return httpx.Response(200, json={'entries': [{'jsonPayload': ref_g0}]})
                return httpx.Response(200, json={'entries': []})
            return httpx.Response(200, json={'entries': [
                {'timestamp': (NOW + dt.timedelta(minutes=10)).isoformat(), 'jsonPayload': ref_g1},
            ]})

    io = OutOfOrderIO()
    # At t0 (20m after ref_g1's timestamp), ref_g1 is visible before ref_g0.
    first_sight = NOW + dt.timedelta(minutes=30)
    with pytest.raises(writer_trial.NoNextCut):
        _step(store, io, g0, first_sight)
    assert store.manifest_data['later_reference_seen_at'] == first_sight.isoformat()
    assert store.manifest_data['observed_source_generation'] == g1

    io.g0_queries = 0
    if arrive_during_recheck:
        # At first_sight + 15m, ref_g0 appears only on the recheck query.
        io.reveal_on_recheck = True
        when = first_sight + dt.timedelta(minutes=15)
    else:
        # One minute later (well before 15m), ref_g0 becomes visible.
        io.expected_visible = True
        when = first_sight + dt.timedelta(minutes=1)
    receipt = _step(store, io, g0, when)
    assert receipt['event'] == 'growth.independent_writer_verified'
    assert receipt['committed_generation'] == g1
    assert store.manifest_data['phase'] == 'active'
    assert store.manifest_data['generation'] == g1
    assert 'later_reference_seen_at' not in store.manifest_data
    assert 'observed_source_generation' not in store.manifest_data
    if arrive_during_recheck:
        assert io.g0_queries == 2


def _times_of(cron: str) -> list[set[int]]:
    """The minutes, hours, days, months and weekdays at which a cron line starts, or a ValueError for one that is none."""
    fields = cron.upper().split()
    months, days = ({name: at for at, name in enumerate(names.split(), start)} for start, names in (
        (1, 'JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC'), (0, 'SUN MON TUE WED THU FRI SAT')))
    times = []
    for field, (first, last, names) in zip(
            fields, ((0, 59, {}), (0, 23, {}), (1, 31, {}), (1, 12, months), (0, 6, days)), strict=True):
        found: set[int] = set()
        for part in field.split(','):
            read = re.fullmatch(r'(?:\*|([0-9]+|[A-Z]{3})(?:-([0-9]+|[A-Z]{3}))?)(?:/([0-9]+))?', part, re.ASCII)
            if read is None:
                raise ValueError(f'no cron line: {cron}')
            low, high, step = read.groups()
            start = first if low is None else int(names.get(low, low))
            # With a step, a single number goes on to the end of its field.
            end = int(names.get(high, high)) if high else last if low is None or step else start
            if not first <= start <= end <= last or step and not int(step):
                raise ValueError(f'no cron line: {cron}')
            found |= set(range(start, end + 1, int(step or 1)))
        times.append(found)
    return times


# Each slot that writer_soak.writer_audit asks a run of: :04 and every five minutes, all day.
TRIAL_SLOTS = [set(range(4, 60, 5)), set(range(24)), set(range(1, 32)), set(range(1, 13)), set(range(7))]


@pytest.mark.parametrize('line', [
    '4-59/5 * * * *', '4/5 */1 1-31 * 0-6', '4,9,14,19,24,29,34-59/5 * * 1-12 *', '4-59/5 0-23 * jan-dec SUN-SAT'])
def test_the_ways_to_write_the_trials_slots_are_read_alike(line):
    assert _times_of(line) == TRIAL_SLOTS


@pytest.mark.parametrize('line', [
    '4-60/5 * * * *', '4-59/0 * * * *', '59-4/5 * * * *', '4-59/5 24 * * *', '4-59/5 * 0 * *', '4-59/5 * * 13 *',
    '4-59/5 * * * SUM', '4-59/ * * * *', '4-/5 * * * *', '-4 * * * *', '4,,9 * * * *', '4-59/5 * * *', '4-59/5 * * * * *'])
def test_a_line_that_is_no_schedule_is_refused(line):
    with pytest.raises(ValueError):
        _times_of(line)


def test_each_seed_has_its_own_prefix_and_survives_prior_seed_expiry(monkeypatch):
    from pathlib import Path
    from urllib.parse import unquote

    monkeypatch.setenv('GROWTH_BILLING_OWNERS_ENABLED', 'true')
    monkeypatch.setenv('GROWTH_GATEWAY_ATTEMPTS_ENABLED', 'true')
    monkeypatch.setattr(writer_trial, 'SEED_BATCH', 100)
    inp = Inputs()
    start = (NOW - dt.timedelta(minutes=5)).isoformat()
    initial = {'events': [], 'daily': [], 'hashes': {}, 'watermark': start, 'gateway_watermark': start}
    g0 = '1795900000000000'
    g_new = '1795900000000010'
    base, _ = runtime.cycle(initial, Reference(inp), NOW, generation=str(int(g0) - 1))

    # Build a second seed 46 hours later with the same retained history, plus one advancing cut.
    restart_at = NOW + dt.timedelta(hours=46)
    restarted_base = copy.deepcopy(base)
    restarted_base['watermark'] = (restart_at - dt.timedelta(minutes=1)).isoformat()
    restarted_base['gateway_watermark'] = restarted_base['watermark']
    restarted_base['billing_directory_read_at'] = restart_at.isoformat()
    restarted_base['billing_owners'] = [{
        'workspace_fingerprint': 'b' * 64, 'billing_account_fingerprint': inp.owner,
        'billing_owner_observed_at': restart_at.isoformat(),
    }]
    restarted_base['repair_day'] = restart_at.date().isoformat()
    # Keep hashes matching the retained facts/usage/journey at restart_at.
    end2 = model.date(restarted_base['watermark'])
    journeys2 = model.build_journeys(restarted_base['events'], restarted_base['daily'], end2)
    model.link_billing_accounts(restarted_base['daily'], restarted_base['billing_owners'], journeys2)
    all2 = model.with_verified_domains(
        restarted_base['events'], journeys2, [*restarted_base['events'], *restarted_base['daily'], *journeys2],
    )
    restarted_base['hashes'] = {r['event_id']: runtime.content_hash(r) for r in all2}

    # Build three advancing cuts from 46h across the 48h bucket expiry boundary
    # (each gap <= 50m so gateway stays current in a single cycle).
    cuts = []
    current_primary = copy.deepcopy(restarted_base)
    current_gen = g_new
    for offset_min, calls, anon_hex in ((50, 2, 'e'), (100, 3, 'f'), (125, 4, '9')):
        cut_time = restart_at + dt.timedelta(minutes=offset_min)

        class StepInputs(Inputs):
            def __init__(self, when, count, anon):
                super().__init__()
                self.when = when
                self.calls = count
                self.fact = model.project_event({
                    '_time': (when - dt.timedelta(minutes=3)).isoformat(),
                    'event': 'acquisition.signup_completed', 'anonymous_fingerprint': anon * 64,
                    'workspace_fingerprint': 'b' * 64, 'account_fingerprint': 'c' * 64,
                }, source='axiom')

            def usage(self, *args, **kwargs):
                return [{'event_id': '1' * 64, 'event': 'growth.daily_usage',
                         '_time': self.when.date().isoformat() + 'T00:00:00Z',
                         'workspace_fingerprint': 'b' * 64, 'first_call_at': self.when.isoformat(),
                         'successful_calls': self.calls, 'input_tokens': 5, 'output_tokens': 2}]

            def billing_owners(self):
                return [{'workspace_fingerprint': 'b' * 64, 'billing_account_fingerprint': self.owner,
                         'billing_owner_observed_at': self.when.isoformat()}]

        step_inp = StepInputs(cut_time, calls, anon_hex)
        witness = Reference(step_inp)
        current_primary, _ = runtime.cycle(current_primary, witness, cut_time, generation=current_gen)
        ref = witness.receipt(current_gen, current_primary)
        cuts.append((cut_time, step_inp, ref))
        current_gen = ref['committed_generation']

    # Simulate GCS bucket with per-object creation timestamps and 2-day lifecycle deletion.
    bucket_clock = [NOW]
    objects: dict[str, tuple[str, bytes, dt.datetime]] = {}
    gen_seq = [1]

    def put_seed(gen_id, state_obj):
        blob = runtime.pack_checkpoint(runtime.checkpoint_facts(state_obj))[0]
        objects[f'seed/{gen_id}.json.gz'] = (str(gen_seq[0]), blob, bucket_clock[0])
        gen_seq[0] += 1

    def expire_bucket(now_at):
        cutoff = now_at - dt.timedelta(days=2)
        for name in [k for k, (_, _, created) in objects.items() if created <= cutoff]:
            del objects[name]

    def gcs_respond(req):
        if req.method == 'POST':
            name = req.url.params['name']
            assert name.startswith('trial-v1/')
            expected = req.url.params['ifGenerationMatch']
            current = objects.get(name)
            current_gen_str = current[0] if current else '0'
            if expected != current_gen_str:
                return httpx.Response(412)
            gen_seq[0] += 1
            objects[name] = (str(gen_seq[0]), req.content, bucket_clock[0])
            return httpx.Response(200, json={'generation': str(gen_seq[0])})
        name = unquote(req.url.path.split('/o/', 1)[1])
        item = objects.get(name)
        if item is None:
            return httpx.Response(404)
        obj_gen, body, _ = item
        if req.url.params.get('alt') == 'media':
            return httpx.Response(200, content=body)
        return httpx.Response(200, json={'generation': obj_gen, 'size': str(len(body))})

    class FakeCreds:
        valid = True
        token = 'test'  # noqa: S105 - mock transport only.

    put_seed(g0, base)
    with httpx.Client(transport=httpx.MockTransport(gcs_respond)) as http:
        io_stub = type('IO', (), {'http': http, 'credentials': FakeCreds()})()

        # Trial 1 runs at t=0; every object it writes sits under trial-v1/<g0>/.
        store1 = writer_trial.PrivateData(io_stub, g0)
        assert _step(store1, inp, g0, NOW)['phase'] == 'active'
        g0_written = {k for k in objects if k.startswith('trial-v1/')}
        assert g0_written and all(k.startswith(f'trial-v1/{g0}/') for k in g0_written)
        assert f'trial-v1/{g0}/manifest' in g0_written
        assert any(k.startswith(f'trial-v1/{g0}/wire/') for k in g0_written)
        assert any(ps.ID.fullmatch(k.removeprefix(f'trial-v1/{g0}/')) for k in g0_written)
        g0_manifest_before = objects[f'trial-v1/{g0}/manifest'][1]

        # 46 hours later, restart with a fresh seed in the same bucket.
        bucket_clock[0] = restart_at
        put_seed(g_new, restarted_base)
        store2 = writer_trial.PrivateData(io_stub, g_new)
        assert _step(store2, cuts[0][1], g_new, restart_at)['phase'] == 'active'
        g_new_written = {k for k in objects if k.startswith(f'trial-v1/{g_new}/')}
        assert g_new_written and f'trial-v1/{g_new}/manifest' in g_new_written
        assert any(ps.ID.fullmatch(k.removeprefix(f'trial-v1/{g_new}/')) for k in g_new_written)
        # Old trial's manifest stays untouched; new trial's objects all have the new timestamp.
        assert objects[f'trial-v1/{g0}/manifest'][1] == g0_manifest_before
        assert all(objects[k][2] == restart_at for k in g_new_written)

        # Advance Trial 2 across the 48-hour mark; expire t=0 objects at each step.
        for cut_time, step_inp, ref in cuts:
            bucket_clock[0] = cut_time
            expire_bucket(cut_time)
            # Cold PrivateData cache forces every retained page and wire read from the bucket.
            cold_store2 = writer_trial.PrivateData(io_stub, g_new)
            monkeypatch.setattr(writer_trial, 'next_cut', lambda *a, r=ref: r)
            verified = _step(cold_store2, step_inp, g_new, cut_time)
            assert verified['event'] == 'growth.independent_writer_verified'
            assert verified['committed_generation'] == ref['committed_generation']
        assert not any(k.startswith(f'trial-v1/{g0}/') for k in objects)
        # The seed's workspace directory and that of each cut, beside the rest and by the reference's own digests.
        kept = {k.removeprefix(f'trial-v1/{g_new}/owners/') for k in objects if '/owners/' in k}
        assert len(kept) == 4 and kept > {
            read['sha256'] for _, _, ref in cuts for read in ref['sources'] if read['source'] == 'billing_owners'}

        # Lineage check still rejects a manifest whose internal seed does not match.
        ver, meta = cold_store2.manifest()
        cold_store2.publish(ver, {**meta, 'seed': g0})
        with pytest.raises(ValueError, match='trial lineage changed'):
            _step(cold_store2, cuts[-1][1], g_new, cuts[-1][0])

    # seed_prefix addresses trial-v1/<seed>/ and rejects invalid seeds.
    assert writer_trial.seed_prefix(g_new) == f'trial-v1/{g_new}/'
    for bad in ('', '0123456789', '../manifest', 'abc'):
        with pytest.raises(ValueError, match='invalid original seed generation'):
            writer_trial.seed_prefix(bad)

    # Whose each grant is, on which bucket, as what, and on which of its objects: a manifest
    # that is replaced needs more than one that is made.
    folder = Path(__file__).resolve().parents[1] / 'ops/growth-source-replay'
    names = ['.'.join(names[1:]) for names, _ in terraform_text.read((folder / 'trial.tf').read_text()).blocks if names[0] == 'resource']
    # Without a seed there is no trial, and nobody is given anything.
    assert names and not any(terraform_eval.Infra(folder=folder).of(name) for name in names)
    trial = terraform_eval.Infra(folder=folder, var={'trial_seed_generation': g_new})
    grants = []
    for name in (name for name in names if '_iam_' in name):
        for grant in trial.of(name).values():
            given = {what: grant.get(what) for what in grant.body.given if what != 'for_each'}
            grants.append((name.split('.')[0], given, [terraform_text.tokens(only.get('expression')) for only in grant.blocks('condition')]))
    bucket = 'quill-cloud-proxy-growth-writer-parity'
    objects_of = f'projects/_/buckets/{bucket}/objects/'
    exactly = ['resource.name', '=', '=']
    data = ['resource.name.startsWith', '(', f"'{objects_of}trial-v1/'", ')']
    wanted = [('google_storage_bucket_iam_member',
               {'bucket': bucket, 'role': f'roles/storage.{role}', 'member': 'google_service_account.reader.member'}, [only])
              for role, only in (
                  ('objectViewer', [*exactly, f"'{objects_of}seed/{g_new}.json.gz'"]),
                  ('objectViewer', data),
                  ('objectCreator', data),
                  ('objectUser', [*exactly, f"'{objects_of}trial-v1/{g_new}/manifest'"]))]
    # The schedule may start the trial's job, and that is all it may.
    wanted.append(('google_cloud_run_v2_job_iam_member', {
        'name': 'trusted-router-growth-writer-trial', 'location': 'us-central1',
        'role': 'roles/run.invoker', 'member': 'google_service_account.trigger.member'}, []))
    assert sorted(json.dumps(one, sort_keys=True) for one in grants) == sorted(json.dumps(one, sort_keys=True) for one in wanted)

    # And what the job runs with: this seed, both collectors, and the two secrets that it reads.
    [job] = trial.of('google_cloud_run_v2_job.trial').values()
    [outer] = job.blocks('template')
    [inner] = outer.blocks('template')
    # As the one that the grants above are given to, started by the one that may.
    assert inner.get('service_account') == 'google_service_account.reader.email'
    [schedule] = trial.of('google_cloud_scheduler_job.trial').values()
    # A seed alone starts nothing: the first run is made by hand.
    assert 'paused' in schedule.body.given and schedule.get('paused') is True
    assert _times_of(schedule.get('schedule')) == TRIAL_SLOTS
    [target] = schedule.blocks('http_target')
    [caller] = target.blocks('oauth_token')
    assert caller.get('service_account_email') == 'google_service_account.trigger.email'
    # It starts this job, and only once the trial's own switch is on: the reader beside it has another.
    assert (target.get('http_method'), target.get('uri')) == ('POST', (
        'https://run.googleapis.com/v2/projects/quill-cloud-proxy/locations/us-central1/jobs/trusted-router-growth-writer-trial:run'))
    for on in (False, True):
        for readers in (False, True):
            [schedule] = terraform_eval.Infra(folder=folder, var={
                'trial_seed_generation': g_new, 'trial_schedule': on, 'enable_schedule': readers,
            }).of('google_cloud_scheduler_job.trial').values()
            assert ('paused' in schedule.body.given and schedule.get('paused')) is (not on)
            assert _times_of(schedule.get('schedule')) == TRIAL_SLOTS
    [worker] = inner.blocks('containers')
    env = []
    for one in worker.blocks('env'):
        source = [{what: secret.get(what) for what in secret.body.given}
                  for of in one.blocks('value_source') for secret in of.blocks('secret_key_ref')]
        env.append((one.get('name'), source[0] if source else one.get('value')))
    assert sorted(env, key=lambda one: one[0]) == [
        ('GROWTH_BILLING_OWNERS_ENABLED', 'true'),
        ('GROWTH_CH_PASSWORD', {'secret': 'trustedrouter-growth-clickhouse-password', 'version': 'latest'}),
        ('GROWTH_GATEWAY_ATTEMPTS_ENABLED', 'true'),
        ('GROWTH_PARITY_SOURCE_TOKEN', {'secret': 'trustedrouter-growth-parity-source', 'version': 'latest'}),
        ('GROWTH_SEED_GENERATION', g_new),
    ]
    assert (worker.get('command'), worker.get('args')) == (['python'], ['-m', 'scripts.axiom_growth.writer_trial'])


def test_single_trial_stops_at_36_hour_horizon_before_bucket_expiry(tmp_path, monkeypatch):
    from pathlib import Path

    monkeypatch.setenv('GROWTH_BILLING_OWNERS_ENABLED', 'true')
    monkeypatch.setenv('GROWTH_GATEWAY_ATTEMPTS_ENABLED', 'true')
    monkeypatch.setattr(writer_trial, 'SEED_BATCH', 100)
    tf = (Path(__file__).resolve().parents[1] / 'ops/growth-source-replay/trial.tf').read_text()
    rule = terraform_text.read(tf).only('resource', 'google_storage_bucket', 'trial').only('lifecycle_rule')
    assert rule.only('action').string('type') == 'Delete' and rule.only('condition').given == {'age': '2'}
    bucket_delete_age = dt.timedelta(days=2)
    assert writer_trial.TRIAL_HORIZON == dt.timedelta(hours=36) < dt.timedelta(hours=46) < bucket_delete_age

    inp = Inputs()
    start = (NOW - dt.timedelta(minutes=5)).isoformat()
    initial = {'events': [], 'daily': [], 'hashes': {}, 'watermark': start, 'gateway_watermark': start}
    g0 = '1795900000000000'
    base, _ = runtime.cycle(initial, Reference(inp), NOW, generation=str(int(g0) - 1))
    end = model.date(base['watermark'])

    # Bootstrap refuses a seed older than 36 hours without writing a manifest.
    cold = PrivateStore(tmp_path / 'cold.sqlite', base)
    with pytest.raises(ValueError, match='bootstrap exceeds private trial replay horizon'):
        _step(cold, inp, g0, end + dt.timedelta(hours=36, seconds=1))
    assert cold.manifest_data == {}

    # Active trial sets expires = end + 36h; allows 35h59m59s and refuses 36h before reading pages.
    store = PrivateStore(tmp_path / 'active.sqlite', base)
    assert _step(store, inp, g0, NOW)['phase'] == 'active'
    assert store.manifest_data['expires'] == (end + dt.timedelta(hours=36)).isoformat()

    class EmptyLog:
        billing_owners = inp.billing_owners

        def google(self, method, url, **kwargs):
            return httpx.Response(200, json={'entries': []})

    with pytest.raises(writer_trial.NoNextCut):
        _step(store, EmptyLog(), g0, end + dt.timedelta(hours=35, minutes=59, seconds=59))

    def forbid_wire(*_args):
        pytest.fail('horizon check must stop before reading trial objects')

    monkeypatch.setattr(store, 'get_wire', forbid_wire)
    with pytest.raises(ValueError, match='private trial horizon exceeded'):
        _step(store, EmptyLog(), g0, end + dt.timedelta(hours=36))


def test_waiting_is_not_a_qualifying_receipt(monkeypatch):
    def pending(*args, **kwargs):
        raise writer_trial.NoNextCut
    monkeypatch.setattr(writer_trial, 'next_step', pending)
    seen = []
    assert writer_trial.catch_up(None, None, '1', emit=seen.append, clock=lambda: 0.0) == 0
    assert seen == [{'event': 'growth.trial_awaiting_reference', 'full_writer_parity': False}]
