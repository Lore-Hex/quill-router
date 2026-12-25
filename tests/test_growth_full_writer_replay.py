import copy
import datetime as dt

import pytest

from scripts.axiom_growth import model, runtime, writer_replay, writer_trial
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


@pytest.mark.parametrize('seconds,steps', [(10, 12), (60, 4), (120, 2), (121, 1), (290, 1)])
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
    assert len(seen) == 3


def test_waiting_is_not_a_qualifying_receipt(monkeypatch):
    def pending(*args, **kwargs):
        raise writer_trial.NoNextCut
    monkeypatch.setattr(writer_trial, 'next_step', pending)
    seen = []
    assert writer_trial.catch_up(None, None, '1', emit=seen.append) == 0
    assert seen == [{'event': 'growth.trial_awaiting_reference', 'full_writer_parity': False}]
