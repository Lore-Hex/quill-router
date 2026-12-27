import copy
import datetime as dt
import json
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

    def save(self, _name, _state, gen, *, now=None):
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
        self.manifests = {}
        self.versions = {}

    def stage(self, generation, state):
        self.seeds[generation] = runtime.pack_checkpoint(runtime.checkpoint_facts(state))[0]

    def seed(self, generation):
        blob = self.seeds.get(generation, self.seeds['default'])
        return f'frozen-{generation}', blob

    def put_wire(self, body):
        ref = ps.digest(body)
        self.put(ref, body)
        return ref

    get_wire = LocalObjects.get

    def manifest(self, seed):
        return self.versions.get(seed, 0), copy.deepcopy(self.manifests.get(seed, {}))

    def publish(self, seed, v, meta):
        if v != self.versions.get(seed, 0):
            raise ValueError('conflict')
        self.manifests[seed], self.versions[seed] = copy.deepcopy(meta), v + 1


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
    prior = copy.deepcopy(store.manifests[generation])
    second = Reference(inp)
    later = NOW+dt.timedelta(minutes=5)
    inp.calls = 3
    after, _ = runtime.cycle(base, second, later, generation=generation)
    ref = second.receipt(generation, after)
    monkeypatch.setattr(writer_trial, 'next_cut', lambda *a: ref)
    inp.calls = 4
    with pytest.raises(ValueError, match='source cut'):
        writer_trial.next_step(store, inp, generation, later)
    assert store.manifests[generation] == prior
    inp.calls = 3
    done = writer_trial.next_step(store, inp, generation, later)
    assert done['full_writer_parity'] and done['delivered_rows'] == 2
    assert store.manifests[generation]['generation'] == str(int(generation)+1)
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
    assert writer_trial.next_step(store, inp, g0, NOW)['phase'] == 'active'

    class LoggingStub:
        def __init__(self, latest_entries):
            self.latest_entries = latest_entries
            self.queries = []

        def google(self, method, url, **kwargs):
            body = kwargs['json']
            self.queries.append(body['filter'])
            if f'source_generation="{g0}"' in body['filter']:
                return httpx.Response(200, json={'entries': []})
            assert body['orderBy'] == 'timestamp desc' and body['pageSize'] == 1
            assert 'timestamp<=' not in body['filter']
            return httpx.Response(200, json={'entries': self.latest_entries[:1]})

    # Still waiting when only an earlier reference (source_generation < g0) exists.
    earlier = LoggingStub([{'timestamp': NOW.isoformat(),
                            'jsonPayload': {'source_generation': str(int(g0) - 1), 'committed_generation': g0}}])
    with pytest.raises(writer_trial.NoNextCut) as waiting:
        writer_trial.next_cut(earlier, g0, NOW + dt.timedelta(minutes=30))
    assert waiting.value.observed is None
    assert store.manifests[g0]['phase'] == 'active'
    assert 'later_reference_seen_at' not in store.manifests[g0]

    # A later reference whose own log timestamp is already 20 minutes old when
    # first visible must NOT immediately fail the trial.
    first_sight = NOW + dt.timedelta(minutes=30)
    broken_log = LoggingStub([{'timestamp': (first_sight - dt.timedelta(minutes=20)).isoformat(),
                               'jsonPayload': {'source_generation': g_replan, 'committed_generation': g_after}}])
    seen = []
    assert writer_trial.catch_up(store, broken_log, g0, emit=seen.append, utcnow=lambda: first_sight) == 0
    assert seen == [{'event': 'growth.trial_awaiting_reference', 'full_writer_parity': False}]
    assert store.manifests[g0]['phase'] == 'active'
    assert store.manifests[g0]['later_reference_seen_at'] == first_sight.isoformat()
    assert store.manifests[g0]['observed_source_generation'] == g_replan

    # Before LOG_DELAY has elapsed from first sight, the trial keeps waiting
    # without moving later_reference_seen_at forward.
    still_waiting = first_sight + writer_trial.LOG_DELAY - dt.timedelta(minutes=1)
    with pytest.raises(writer_trial.NoNextCut):
        writer_trial.next_step(store, broken_log, g0, still_waiting)
    assert store.manifests[g0]['phase'] == 'active'
    assert store.manifests[g0]['later_reference_seen_at'] == first_sight.isoformat()

    # At LOG_DELAY after first sight, the trial asks for g0, sees the later
    # reference, rechecks g0 once more, and only then persists phase=failed.
    broken_log.queries.clear()
    expired = first_sight + writer_trial.LOG_DELAY
    with pytest.raises(writer_trial.BrokenGenerationChain, match='primary generation chain broken'):
        writer_trial.catch_up(store, broken_log, g0, emit=lambda _: None, utcnow=lambda: expired)
    assert len(broken_log.queries) == 3
    assert f'source_generation="{g0}"' in broken_log.queries[0]
    assert f'source_generation="{g0}"' not in broken_log.queries[1]
    assert f'source_generation="{g0}"' in broken_log.queries[2]
    assert store.manifests[g0]['phase'] == 'failed'
    assert store.manifests[g0]['passed'] is False
    assert store.manifests[g0]['reason'] == 'generation_chain_broken'
    assert store.manifests[g0]['observed_source_generation'] == g_replan

    # A subsequent invocation fails immediately from persisted state without querying upstream.
    before_calls = len(broken_log.queries)
    with pytest.raises(writer_trial.BrokenGenerationChain):
        writer_trial.next_step(store, broken_log, g0, expired + dt.timedelta(minutes=5))
    assert len(broken_log.queries) == before_calls

    # Running __main__ logs growth.independent_writer_failed with the fixed stage and exits 1.
    class StubSourceOnly:
        def __init__(self):
            self.http = type('H', (), {'close': lambda self: None})()
            self.credentials = None

    read_names = []

    def fake_read_version(self, name, limit):
        read_names.append(name)
        return str(store.versions[g0]), json.dumps(store.manifests[g0]).encode()

    monkeypatch.setenv('GROWTH_SEED_GENERATION', g0)
    monkeypatch.setattr(source_parity, 'SourceOnly', StubSourceOnly)
    monkeypatch.setattr(partition_shadow.ShadowObjects, 'read_version', fake_read_version)
    monkeypatch.delitem(sys.modules, writer_trial.__name__)
    with pytest.raises(SystemExit) as ended:
        runpy.run_module(writer_trial.__name__, run_name='__main__')
    assert ended.value.code == 1 and ended.value.__suppress_context__
    assert read_names == [f'trial-v1/manifest-{g0}']
    logged = json.loads(capsys.readouterr().out)
    assert logged == {
        'event': 'growth.independent_writer_failed',
        'stage': 'generation_chain_broken',
        'error_type': 'BrokenGenerationChain',
        'full_writer_parity': False,
    }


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
    assert writer_trial.next_step(store, inp, g0, NOW)['phase'] == 'active'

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
            if f'source_generation="{g0}"' in filt:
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
        writer_trial.next_step(store, io, g0, first_sight)
    assert store.manifests[g0]['later_reference_seen_at'] == first_sight.isoformat()
    assert store.manifests[g0]['observed_source_generation'] == g1

    io.g0_queries = 0
    if arrive_during_recheck:
        # At first_sight + LOG_DELAY, ref_g0 appears only on the recheck query.
        io.reveal_on_recheck = True
        when = first_sight + writer_trial.LOG_DELAY
    else:
        # One minute later (well before LOG_DELAY), ref_g0 becomes visible.
        io.expected_visible = True
        when = first_sight + dt.timedelta(minutes=1)
    receipt = writer_trial.next_step(store, io, g0, when)
    assert receipt['event'] == 'growth.independent_writer_verified'
    assert receipt['committed_generation'] == g1
    assert store.manifests[g0]['phase'] == 'active'
    assert store.manifests[g0]['generation'] == g1
    assert 'later_reference_seen_at' not in store.manifests[g0]
    assert 'observed_source_generation' not in store.manifests[g0]
    if arrive_during_recheck:
        assert io.g0_queries == 2


def test_each_seed_has_its_own_manifest_and_lineage_guard_stays(tmp_path, monkeypatch):
    from pathlib import Path

    monkeypatch.setenv('GROWTH_BILLING_OWNERS_ENABLED', 'true')
    monkeypatch.setenv('GROWTH_GATEWAY_ATTEMPTS_ENABLED', 'true')
    monkeypatch.setattr(writer_trial, 'SEED_BATCH', 100)
    inp = Inputs()
    start = (NOW - dt.timedelta(minutes=5)).isoformat()
    initial = {'events': [], 'daily': [], 'hashes': {}, 'watermark': start, 'gateway_watermark': start}
    g0 = '1795900000000000'
    g_new = '1795900000000010'
    base, _ = runtime.cycle(initial, Reference(inp), NOW, generation=str(int(g0) - 1))
    later_base, _ = runtime.cycle(base, Reference(inp), NOW + dt.timedelta(minutes=5), generation=str(int(g_new) - 1))
    store = PrivateStore(tmp_path / 'trial.sqlite', base)
    store.stage(g_new, later_base)

    # First trial starts and fails.
    assert writer_trial.next_step(store, inp, g0, NOW)['phase'] == 'active'
    store.manifests[g0].update(phase='failed', passed=False, reason='generation_chain_broken',
                               observed_source_generation='1795900000000005')
    failed_snapshot = copy.deepcopy(store.manifests[g0])

    # Fresh seed starts a new trial of its own while leaving the failed manifest untouched.
    started = writer_trial.next_step(store, inp, g_new, NOW + dt.timedelta(minutes=5))
    assert started['phase'] == 'active'
    assert store.manifests[g_new]['seed'] == g_new
    assert store.manifests[g0] == failed_snapshot

    # Lineage check still rejects a manifest whose internal seed does not match.
    store.manifests[g_new]['seed'] = g0
    with pytest.raises(ValueError, match='trial lineage changed'):
        writer_trial.next_step(store, inp, g_new, NOW + dt.timedelta(minutes=10))

    # manifest_name and PrivateData address trial-v1/manifest-<seed> and reject invalid seeds.
    assert writer_trial.manifest_name(g_new) == f'manifest-{g_new}'
    for bad in ('', '0123456789', '../manifest', 'abc'):
        with pytest.raises(ValueError, match='invalid original seed generation'):
            writer_trial.manifest_name(bad)

    requests = []

    def respond(req):
        requests.append((req.method, str(req.url)))
        if req.method == 'GET':
            return httpx.Response(404)
        return httpx.Response(200, json={'generation': '1'})

    class FakeCreds:
        valid = True
        token = 'test'  # noqa: S105 - mock transport only.

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        io = type('IO', (), {'http': http, 'credentials': FakeCreds()})()
        data = writer_trial.PrivateData(io)
        assert data.manifest(g_new) == ('0', {})
        data.publish(g_new, '0', {'schema': 1, 'seed': g_new})
    assert any(f'trial-v1%2Fmanifest-{g_new}' in url for method, url in requests if method == 'GET')
    assert any(f'name=trial-v1%2Fmanifest-{g_new}' in url for method, url in requests if method == 'POST')

    # Terraform IAM condition matches the per-seed manifest path.
    tf = (Path(__file__).resolve().parents[1] / 'ops/growth-source-replay/trial.tf').read_text()
    assert "resource.name == '${local.trial_obj}trial-v1/manifest-${var.trial_seed_generation}'" in tf
    assert "trial-v1/manifest'" not in tf


def test_waiting_is_not_a_qualifying_receipt(monkeypatch):
    def pending(*args, **kwargs):
        raise writer_trial.NoNextCut
    monkeypatch.setattr(writer_trial, 'next_step', pending)
    seen = []
    assert writer_trial.catch_up(None, None, '1', emit=seen.append) == 0
    assert seen == [{'event': 'growth.trial_awaiting_reference', 'full_writer_parity': False}]
