import datetime as dt
from itertools import chain

import pytest

from scripts.axiom_growth import grouped_usage as g
from scripts.axiom_growth import incremental_projection as inc
from scripts.axiom_growth import model as m
from scripts.axiom_growth import partition_store as ps
from scripts.axiom_growth.partition_bench import LocalObjects
from scripts.axiom_growth.runtime import content_hash

END = dt.datetime(2026, 11, 28, tzinfo=dt.UTC)
WS = m.digest('test-ws')


def test_clean_pages_can_be_evicted_but_dirty_writes_keep_the_guard(tmp_path, monkeypatch):
    store = LocalObjects(tmp_path / 'cache.db')
    day = END.date().isoformat()
    keys = [str(i) + '0' * 63 for i in range(8)]
    try:
        tx = ps.Transaction(store)
        tx.apply(day, 'usage', {k:'x' * 4096 for k in keys})
        tx.commit({})
        monkeypatch.setattr(inc, 'MAX_CACHE_BYTES', 12000)
        tx = ps.Transaction(store)
        view = inc.Overlay(tx)
        for key in keys + keys[::-1]:
            assert view.get(day, 'usage', key) == 'x' * 4096
            assert view.size <= inc.MAX_CACHE_BYTES
        view.set(day, 'usage', keys[0], 'z' * 8000)
        for _ in range(5):
            view.set(day, 'usage', keys[0], 'q' * 8000)
        with pytest.raises(ValueError, match='working set exceeded'):
            view.set(day, 'usage', keys[1], 'y' * 8000)
        tx.close()
    finally:
        store.db.close()


def test_large_group_reassignment_tombstone_restart_and_visible_rollback(tmp_path, monkeypatch):
    monkeypatch.setattr(g, 'GROUP_AT', 2)
    monkeypatch.setattr(g, 'PAGE', 2)
    monkeypatch.setattr(inc, 'MAX_COMPONENT', 7)
    store = LocalObjects(tmp_path / 'qa.db')
    sources, visible, rebuilt = {}, {}, 0

    def fact(i):
        row = m.project_event({'event':'acquisition.signup_completed', '_time': END.isoformat(),
                               'anonymous_fingerprint':m.digest(f'visitor{i}'),
                               'account_fingerprint':m.digest(f'owner{i}'), 'workspace_fingerprint': WS,
                               'customer_domain':'test.example', 'customer_domain_verified':True,
                               'customer_domain_basis':'verified_oauth_email', 'utm_source':f'channel{i}'}, source='axiom')
        return 'fact', row['event_id'], row

    def usage(i):
        key = m.digest('usage' + str(i))
        return 'usage', key, {'_time':END.isoformat(), 'event_id':key, 'event':'growth.daily_usage',
                              'workspace_fingerprint':WS, 'input_tokens':23, 'output_tokens':2, 'successful_calls':1}

    def apply(changes):
        nonlocal rebuilt
        tx = ps.Transaction(store)
        old_watermarks = dict(tx.head['watermarks'])
        delta = inc.project(tx, changes, END)
        if delta:
            tx.stage_delivery([[{'key':k, 'value':v} for k,v in delta.items()]])
        stamp = (END + dt.timedelta(seconds=store.head()[0])).isoformat()
        tx.commit({'usage':stamp})
        while ps.decode(store.head()[1]).get('schema') == 'pending-reattribution-v1':
            assert ps.decode(store.head()[1])['watermarks'] == old_watermarks
            with pytest.raises(ValueError, match='resume pending'):
                ps.Transaction(store)
            generation, head = store.head()
            with monkeypatch.context() as patch:
                def fail(*_):
                    raise RuntimeError('simulated crash before CAS')
                patch.setattr(store, 'swap', fail)
                with pytest.raises(RuntimeError, match='before CAS'):
                    inc.resume_usage_rebuild(store, pages=1)
            assert store.head() == (generation, head)
            inc.resume_usage_rebuild(store, pages=1)
            rebuilt += 1
        assert ps.Transaction(store).head['watermarks'] == {'usage':stamp}
        for kind, key, row in changes:
            if row:
                sources[key] = (kind, row)
            else:
                sources.pop(key)
        batch = []
        ps.Transaction(store).drain(batch.extend)
        ids = set()
        for value in batch:
            key, row = (value['key'], value['value']) if 'key' in value else (value['event_id'], value)
            assert key not in ids
            ids.add(key)
            if row is None:
                visible.pop(key)
            else:
                visible[key] = content_hash(row)
        facts = [dict(row) for kind, row in sources.values() if kind == 'fact']
        daily = [dict(row) for kind, row in sources.values() if kind == 'usage']
        journeys = m.build_journeys(facts, daily, END)
        oracle = m.with_verified_domains(facts, journeys, chain(facts, daily, journeys))
        assert visible == {r['event_id']: content_hash(r) for r in oracle}
        assert inc.project(ps.Transaction(store), changes, END) == {}

    try:
        for i in range(0, 12, 4):
            apply([usage(n) for n in range(i, i+4)])
        apply([fact(1)])
        linked = dict(visible)
        apply([fact(2)])
        apply([('fact', fact(2)[1], None)])
        assert visible == linked
        _, key, raw = usage(0)
        apply([('usage', key, {**raw, 'input_tokens':900})])
        apply([('usage', key, {**raw, 'workspace_fingerprint':m.digest('destination')})])
        apply([('usage', key, None)])
        apply([('fact', fact(1)[1], None)])
        assert rebuilt >= 12
    finally:
        store.db.close()
