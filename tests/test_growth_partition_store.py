import gzip
import hashlib
import json

import pytest

from scripts.axiom_growth import partition_shadow as shadow
from scripts.axiom_growth import partition_store as p
from scripts.axiom_growth import runtime
from scripts.axiom_growth.partition_bench import LocalObjects

DAY = '2026-11-27'
A, B = 'a'*64, 'b'*64
MARK = DAY + 'T12:00:00+00:00'


@pytest.fixture
def store(tmp_path):
    db = LocalObjects(tmp_path / 'objects.db')
    yield db
    db.db.close()


def test_loser_and_crashed_candidate_are_invisible_and_committed_replay_is_stable(store):
    winner, loser = p.Transaction(store), p.Transaction(store)
    for tx, label in [(winner, 'winner'), (loser, 'loser')]:
        tx.apply(DAY, 'fact', {A: label})
        tx.stage_delivery([[{'event_id': A, 'exported_at': MARK, 'label': label}]])
        with pytest.raises(ValueError, match='fresh committed'):
            tx.drain(lambda _: pytest.fail('candidate visible'))
    assert p.Transaction(store).head == p.empty()
    winner.commit({'acquisition': MARK})
    with pytest.raises(ValueError, match='conflict'):
        loser.commit({'acquisition': MARK})
    with pytest.raises(ValueError, match='drain'):
        p.Transaction(store).commit({})
    attempts = []

    def interrupted(rows):
        attempts.extend(rows)
        raise ConnectionError('no acknowledgement')

    with pytest.raises(ConnectionError):
        p.Transaction(store).drain(interrupted)
    assert p.Transaction(store).drain(attempts.extend) == 1
    assert attempts[0] == attempts[1] == {'event_id': A, 'exported_at': MARK, 'label': 'winner'}
    assert p.Transaction(store).drain(attempts.extend) == 0


def test_compaction_deletes_late_changes_other_days_untouched(store, monkeypatch):
    monkeypatch.setattr(p, 'MAX_DEPTH', 2)
    tx = p.Transaction(store)
    tx.apply(DAY, 'fact', {A: '1', 'aa'*31 + '00': 'other'})
    tx.apply('2026-11-26', 'fact', {B: 'historical'})
    tx.commit({'gateway': MARK})
    cold = p.Transaction(store).head['days']['2026-11-26']
    tx = p.Transaction(store)
    tx.apply(DAY, 'fact', {A: '2'})
    tx.commit({'acquisition': MARK})
    tx = p.Transaction(store)
    tx.apply(DAY, 'fact', {A: None})
    tx.commit({})
    check = p.Transaction(store)
    assert check.head['days']['2026-11-26'] == cold
    refs = check.day(DAY)['fact:a']
    assert len(refs) == 1 and check.fold(refs) == {'aa'*31 + '00': 'other'}
    assert check.head['watermarks'] == {'acquisition': MARK, 'gateway': MARK}
    with pytest.raises(ValueError, match='regressing'):
        check.commit({'gateway': '2026-11-01T00:00:00+00:00'})


def test_corruption_budget_and_oversized_payload_fail_without_advancing(store, monkeypatch):
    tx = p.Transaction(store)
    tx.apply(DAY, 'fact', {A: 'good'})
    tx.commit({})
    good = store.head()
    with monkeypatch.context() as mp:
        mp.setattr(store, 'get', lambda _: b'bad')
        with pytest.raises(ValueError, match='digest'):
            p.Transaction(store).day(DAY)
    with monkeypatch.context() as mp:
        mp.setattr(p, 'MAX_OPS', 1)
        tx = p.Transaction(store)
        with pytest.raises(ValueError, match='IO budget'):
            tx.apply(DAY, 'fact', {B: 'extra'})
        with pytest.raises(ValueError, match='closed'):
            tx.commit({})
    monkeypatch.setattr(p, 'PAGE_BYTES', 90)
    with pytest.raises(ValueError, match='raw budget'):
        p.decode(gzip.compress(b'x'*1000))
    assert store.head() == good


def test_hash_only_shadow_reconciles_source_changes_removals_and_expiry(store):
    snapshot = {'watermark': MARK, 'events': [{'event_id': A, '_time': MARK, 'customer_domain': 'private.example'}],
                'daily': [{'event_id': B, '_time': MARK}], 'hashes': {A: A, B: B}}
    first = shadow.reconcile(store, snapshot)
    assert (first['checked'], first['changed']) == (2, 2)
    assert shadow.reconcile(store, snapshot)['changed'] == 0
    snapshot['events'] = []
    snapshot['hashes'][B] = A
    assert shadow.reconcile(store, snapshot)['changed'] == 2
    for (blob,) in store.db.execute('SELECT b FROM objects'):
        assert b'private.example' not in gzip.decompress(blob)
    snapshot['watermark'] = '2026-11-30T12:00:00+00:00'
    assert shadow.reconcile(store, snapshot)['checked'] == 0
    assert not p.Transaction(store).head['days']


@pytest.mark.parametrize('same_rows', [True, False])
def test_shadow_window_full_of_new_rows_is_within_its_budget_through_compaction(store, monkeypatch, same_rows):
    """Measured at a small size, by the row: the most that a checkpoint can hold,
    each with another hash every time, or each another row."""
    monkeypatch.setattr(p, 'MAX_IO_BYTES', 100_000)  # The writer's own, which is less than one of these.

    def snapshot(check):
        of = 0 if same_rows else check
        rows = {kind: [{'event_id': hashlib.sha256(f'{kind}:{of}:{n}'.encode()).hexdigest(), '_time': MARK}
                       for n in range(count)] for kind, count in (('events', 3_000), ('daily', 1_000))}
        return {'watermark': MARK, **rows, 'hashes': {
            row['event_id']: hashlib.sha256(f'{check}:{row["event_id"]}'.encode()).hexdigest() for kind in rows.values() for row in kind}}

    moved = []
    for check in range(p.MAX_DEPTH + 3):
        receipt = shadow.reconcile(store, snapshot(check))
        assert receipt['checked'] == 4_000 and receipt['changed'] == (4_000 if same_rows or not check else 8_000)
        moved.append(receipt['bytes'])
    # More with each layer, and little again after the layers were made one.
    assert moved.index(max(moved)) == p.MAX_DEPTH and moved[p.MAX_DEPTH + 1] < moved[p.MAX_DEPTH] / 2
    whole = runtime.MAX_EVENTS + runtime.MAX_DAILY
    assert max(moved) / 4_000 * whole < shadow.RECONCILE_IO_BYTES
    # It has a budget all the same, and one that goes over it changes nothing.
    before = store.head()
    monkeypatch.setattr(shadow, 'RECONCILE_IO_BYTES', max(moved) // 4)
    with pytest.raises(ValueError, match='IO budget'):
        shadow.reconcile(store, snapshot(99))
    assert store.head() == before


def test_shadow_gcs_never_writes_to_legacy_and_checks_preconditions():
    import httpx

    class Credentials:
        valid = True
        token = 'dummy'  # noqa: S105 - MockTransport fixture, no network.

    objs = {}
    version = 0

    def respond(req):
        nonlocal version
        params = req.url.params
        if req.method == 'POST':
            name = params['name']
            assert name.startswith(shadow.PREFIX)
            old = objs.get(name, ('0', b''))
            if params['ifGenerationMatch'] != old[0]:
                return httpx.Response(412)
            version += 1
            objs[name] = (str(version), req.content)
            return httpx.Response(200, json={'generation': str(version)})
        name = req.url.path.split('/o/', 1)[1]
        if name not in objs:
            return httpx.Response(404)
        gen, body = objs[name]
        if params.get('alt') == 'media':
            assert params.get('generation', gen) == gen
            return httpx.Response(200, content=body)
        return httpx.Response(200, json={'generation': gen, 'size': str(len(body))})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        backend = shadow.ShadowObjects(http, Credentials(), 'test')
        assert backend.head() == ('0', None)
        blob = json.dumps({'a': 2}).encode()
        ref = hashlib.sha256(blob).hexdigest()
        backend.put(ref, blob)
        backend.put(ref, blob)
        ver = backend.swap('0', blob)
        assert backend.head() == (ver, blob)
        with pytest.raises(ValueError, match='conflict'):
            backend.swap('0', blob)


def test_dirty_projection_matches_reference_on_late_link_ambiguity_and_expiry(store):
    import datetime as dt
    from itertools import chain

    from scripts.axiom_growth import incremental_projection as inc
    from scripts.axiom_growth import model as m
    from scripts.axiom_growth.runtime import content_hash

    end = dt.datetime.fromisoformat(MARK)
    u = m.digest('daily')
    usage = {'event_id': u, 'event': 'growth.daily_usage', '_time': '2026-05-01T00:00:00Z',
             'workspace_fingerprint': A, 'successful_calls': 2, 'input_tokens': 22, 'output_tokens': 4}
    facts = [m.project_event({'event': 'acquisition.signup_completed', '_time': MARK,
             'anonymous_fingerprint': m.digest(f'visitor:{i}'), 'account_fingerprint': m.digest(f'account:{i}'),
             'workspace_fingerprint': A, 'utm_source': f'campaign{i}'}, source='axiom') for i in range(2)]
    history, daily, delivered = {}, {}, {}
    for changes in [[('usage', u, usage)], [('fact', facts[0]['event_id'], facts[0])],
                    [('fact', facts[1]['event_id'], facts[1])],
                    [('fact', facts[0]['event_id'], None)], [('fact', facts[1]['event_id'], None)],
                    [('usage', u, None)]]:
        for kind, key, row in changes:
            collection = history if kind == 'fact' else daily
            if row is None:
                del collection[key]
            else:
                collection[key] = row
        tx = p.Transaction(store)
        delta = inc.project(tx, changes, end)
        tx.commit({'acquisition': MARK})
        for key, value in delta.items():
            if value is None:
                del delivered[key]
            else:
                delivered[key] = content_hash(value)
        rows = [dict(r) for r in daily.values()]
        journeys = m.build_journeys(list(history.values()), rows, end)
        reference = m.with_verified_domains(history.values(), journeys, chain(history.values(), rows, journeys))
        assert delivered == {r['event_id']: content_hash(r) for r in reference}
        snapshot = {'watermark': MARK, 'events': list(history.values()), 'daily': rows, 'hashes': delivered}
        assert shadow.component_receipt(snapshot)['component_projections_checked'] == len(delivered)
        if delivered:
            with pytest.raises(ValueError, match='oracle'):
                shadow.component_receipt({**snapshot, 'hashes': {}})
        assert inc.project(p.Transaction(store), changes, end) == {}


@pytest.mark.parametrize('ambiguous', [False, True])
def test_commercial_projection_rebuilt_even_when_cached_billing_fields_lie(ambiguous):
    from scripts.axiom_growth import model as m
    from scripts.axiom_growth.runtime import checkpoint_facts, content_hash

    owner, workspace = m.digest('commercial-owner'), m.digest('caller-workspace')
    facts = [m.project_event({'event': 'acquisition.signup_completed', '_time': MARK,
             'anonymous_fingerprint': m.digest(str(i)), 'workspace_fingerprint': m.digest(f'other{i}'),
             'account_fingerprint': owner, 'utm_source': f'campaign{i}'}, source='axiom')
             for i in range(2 if ambiguous else 1)]
    pivot = int(m.digest(m.date(MARK).isoformat()), 16)
    for i in range(4):
        # The four ordinary seeds select unrelated visitors, not the owner's facts.
        other = m.project_event({'event': 'acquisition.landing_viewed', '_time': MARK,
                                 'anonymous_fingerprint': m.digest(f'decoy{i}')}, source='cloud_logging')
        facts.append({**other, 'event_id': f'{pivot+i:064x}'})
    daily = [{'event_id': m.digest('usage'), 'event': 'growth.daily_usage', '_time': MARK,
              'workspace_fingerprint': workspace, 'successful_calls': 3, 'input_tokens': 12, 'output_tokens': 6}]
    owners = [{'workspace_fingerprint': workspace, 'billing_account_fingerprint': owner,
               'billing_owner_observed_at': MARK}]
    journeys = m.build_journeys(facts, daily, m.date(MARK))
    m.link_billing_accounts(daily, owners, journeys)
    assert daily[0]['billing_source'] == ('(unattributed)' if ambiguous else 'campaign0')
    hashes = {r['event_id']: content_hash(r) for r in [*facts, *daily, *journeys]}
    bad = {**daily[0], 'billing_source': 'wrong'}
    state = checkpoint_facts({'events': facts, 'daily': [bad], 'watermark': MARK, 'hashes': hashes,
                              'billing_directory_read_at': MARK, 'billing_owner_status': 'current',
                              'billing_owners': owners})
    receipt = shadow.component_receipt(state)
    assert (receipt['billing_usage_checked'], receipt['billing_linked_checked']) == (1, 1)
    assert receipt['billing_directory_read_at'] == MARK
    with pytest.raises(ValueError, match='oracle'):
        shadow.component_receipt({**state, 'hashes': {**hashes, bad['event_id']: content_hash(bad)}})
    with pytest.raises(ValueError, match='read evidence'):
        shadow.component_receipt({**state, 'billing_directory_read_at': None})
    with pytest.raises(ValueError, match='oracle'):
        shadow.component_receipt({**state, 'billing_owners': []})


def test_shadow_on_code_that_lacks_a_page_mismatches_and_logs_only_where(store, monkeypatch):
    """Why deploy-growth-sync gives both jobs one image: the shadow labels landing pages itself."""
    from scripts.axiom_growth import model as m
    from scripts.axiom_growth.runtime import checkpoint_facts, content_hash

    visitor = m.digest('visitor')
    with monkeypatch.context() as worker:
        worker.setattr(m, 'PUBLIC_LANDINGS', m.PUBLIC_LANDINGS | {'/page-added-later'})
        facts = [m.project_event({'event': 'acquisition.landing_viewed', '_time': MARK,
                 'anonymous_fingerprint': visitor, 'landing_path': '/page-added-later'}, source='cloud_logging')]
        rows = [*facts, *m.build_journeys(facts, [], m.date(MARK))]
        state = checkpoint_facts({'events': facts, 'daily': [], 'watermark': MARK,
                                  'hashes': {r['event_id']: content_hash(r) for r in rows}})
        assert shadow.component_receipt(state)['component_projections_checked'] == len(rows) == 2
    with pytest.raises(ValueError, match='differs from committed legacy oracle') as caught:
        shadow.component_receipt(state)
    logged = shadow.failure(caught.value)
    assert logged['event'] == 'growth.partition_shadow_failed' and logged['error_type'] == 'ValueError'
    assert [at.rsplit(' ', 1)[1] for at in logged['failed_at']] == ['component_receipt']
    assert logged['failed_at'][0].startswith('partition_shadow.py:')
    # An error whose text holds the value it was given.
    with pytest.raises(ValueError, match=visitor) as caught:
        p.Transaction(store).day(visitor)
    logged = shadow.failure(caught.value)
    assert [at.rsplit(' ', 1)[1] for at in logged['failed_at']] == ['day'] and visitor not in json.dumps(logged)


@pytest.mark.parametrize('unprintable', [False, True])
def test_a_failed_run_exits_1_and_prints_only_where_it_failed(monkeypatch, capsys, unprintable):
    import runpy
    import sys
    import traceback

    import google.auth

    def default(**_):
        raise ValueError('row data')

    monkeypatch.setattr(google.auth, 'default', default)
    if unprintable:
        monkeypatch.setattr(traceback, 'walk_tb', default)
    monkeypatch.delitem(sys.modules, shadow.__name__)
    with pytest.raises(SystemExit) as ended:
        runpy.run_module(shadow.__name__, run_name='__main__')
    assert ended.value.code == 1 and ended.value.__suppress_context__
    out, err = capsys.readouterr()
    assert 'row data' not in out + err
    if not unprintable:
        logged = json.loads(out)
        assert (logged['severity'], logged['error_type']) == ('ERROR', 'ValueError')
        assert [at.rsplit(' ', 1)[1] for at in logged['failed_at']] == ['<module>', 'main']


def test_broad_dirty_identity_fanout_is_packed_without_raising_io_guard(store):
    import datetime as dt

    from scripts.axiom_growth import incremental_projection as inc
    from scripts.axiom_growth import model as m

    end = dt.datetime.fromisoformat(MARK)
    rows = [m.project_event({'event': 'acquisition.signup_completed', '_time': MARK,
                             'anonymous_fingerprint': m.digest(f'v:{i}'),
                             'workspace_fingerprint': m.digest(f'w:{i}'),
                             'account_fingerprint': m.digest(f'a:{i}')}, source='axiom') for i in range(730)]
    for campaign in ('first', 'late'):
        tx = p.Transaction(store)
        delta = inc.project(tx, [('fact', r['event_id'], {**r, 'utm_campaign': campaign}) for r in rows], end)
        assert len(delta) == 2*len(rows)
        tx.commit({'acquisition': MARK})
        assert tx.ops <= 16


def test_verified_pack_eviction_never_refetches_or_leaks_a_temp_path(store, monkeypatch):
    monkeypatch.setattr(p, 'CACHE_BYTES', 20)
    bodies = [b'a'*15, b'b'*16]
    for body in bodies:
        store.put(p.digest(body), body)
    tx = p.Transaction(store)
    for _ in range(4):
        for body in bodies:
            assert tx.blob(p.digest(body)) == body
    assert tx.ops == 3
    assert tx.spill is not None
    tx.commit({})
    assert tx.spill is None


def test_index_summary_never_masks_updates_tombstones_or_legacy_pages(store):
    import base64

    from scripts.axiom_growth.incremental_projection import Overlay

    keys = [hashlib.sha256(str(i).encode()).hexdigest() for i in range(1000)]
    bits = base64.b64decode(p.key_filter(keys))
    assert all(p.might_contain(bits, k) for k in keys)
    tx = p.Transaction(store)
    day = 'index-aa'
    tx.apply(day, 'dependency', {A: 'old'})
    tx.commit({})
    tx = p.Transaction(store)
    tx.apply(day, 'dependency', {A: None})
    tx.commit({})
    tx = p.Transaction(store)
    view = Overlay(tx)
    assert view.get(day, 'dependency', A) is None
    # An old writer makes a layer without a summary; it must always be read.
    pages = tx.day(day)
    slot = p.slot_for(day, 'dependency', A)
    pages[slot].append(tx.put({A: 'new'}))
    tx.dirty_days[day] = pages
    tx.commit({})
    assert Overlay(p.Transaction(store)).get(day, 'dependency', A) == 'new'


def test_component_receipt_verifies_hot_workspace_above_per_transaction_ceiling(monkeypatch):
    from scripts.axiom_growth import gateway_attempts, runtime
    from scripts.axiom_growth import incremental_projection as inc
    from scripts.axiom_growth import model as m

    assert shadow.MAX_COMPONENT == runtime.MAX_EVENTS + runtime.MAX_DAILY
    ws, owner, visitor = m.digest('hot-ws'), m.digest('hot-owner'), m.digest('hot-visitor')
    signup = m.project_event({
        'event': 'acquisition.signup_completed', '_time': MARK,
        'anonymous_fingerprint': visitor, 'account_fingerprint': owner,
        'workspace_fingerprint': ws, 'utm_source': 'google',
    }, source='axiom')
    # Reproduce finding 4: one signup and > 20,000 usage rows in one workspace.
    n_usage = inc.MAX_COMPONENT + 5
    daily = [{
        'event_id': m.digest(f'hot-u:{i}'), 'event': 'growth.daily_usage',
        '_time': f'2026-11-{(i % 28) + 1:02d}T00:00:00Z',
        'workspace_fingerprint': ws, 'marketing_workspace_fingerprint': ws,
        'model': f'm{i}', 'provider': 'p',
        'successful_calls': 1, 'input_tokens': 10, 'output_tokens': 2,
    } for i in range(n_usage)]
    owners = [{'workspace_fingerprint': ws, 'billing_account_fingerprint': owner,
               'billing_owner_observed_at': MARK}]
    end = m.date(MARK)
    journeys = m.build_journeys([signup], daily, end)
    m.link_billing_accounts(daily, owners, journeys)
    milestones = {journeys[0]['event_id']: {
        'account_fingerprint': owner, 'workspace_fingerprint': ws,
        'first_gateway_attempt_at': MARK,
    }}
    gateway_attempts.preserve_milestones({'gateway_milestones': milestones}, journeys)
    hashes = {r['event_id']: runtime.content_hash(r) for r in [signup, *daily, *journeys]}
    snapshot = runtime.checkpoint_facts({
        'watermark': MARK, 'events': [signup], 'daily': daily, 'hashes': hashes,
        'billing_owner_status': 'current', 'billing_directory_read_at': MARK,
        'billing_owners': owners, 'gateway_milestones': milestones,
    })
    receipt = shadow.component_receipt(snapshot)
    assert receipt['component_projections_checked'] == n_usage + 2
    assert receipt['billing_usage_checked'] == n_usage
    assert receipt['billing_linked_checked'] == n_usage

    # Parity check stays strict on the large component.
    bad_hashes = {**hashes, daily[-1]['event_id']: m.digest('wrong')}
    with pytest.raises(ValueError, match='oracle'):
        shadow.component_receipt({**snapshot, 'hashes': bad_hashes})

    # Exceeding the export-derived ceiling still fails closed.
    monkeypatch.setattr(shadow, 'MAX_COMPONENT', n_usage)
    with pytest.raises(ValueError, match='qualification budget'):
        shadow.component_receipt(snapshot)


def test_project_and_transaction_keep_default_guards_and_accept_explicit_bounds(store, monkeypatch):
    from scripts.axiom_growth import incremental_projection as inc
    from scripts.axiom_growth import model as m

    end = m.date(MARK)
    ws, owner, visitor = m.digest('lim-ws'), m.digest('lim-owner'), m.digest('lim-vis')
    signup = m.project_event({
        'event': 'acquisition.signup_completed', '_time': MARK,
        'anonymous_fingerprint': visitor, 'account_fingerprint': owner,
        'workspace_fingerprint': ws, 'utm_source': 'google',
    }, source='axiom')
    usage_rows = [{
        'event_id': m.digest(f'lim-u:{i}'), 'event': 'growth.daily_usage',
        '_time': f'2026-11-{(i % 20) + 1:02d}T00:00:00Z',
        'workspace_fingerprint': ws, 'marketing_workspace_fingerprint': ws,
        'model': f'm{i}', 'provider': 'p',
        'successful_calls': 1, 'input_tokens': 10, 'output_tokens': 2,
    } for i in range(12)]
    changes = [('fact', signup['event_id'], signup), *(('usage', r['event_id'], r) for r in usage_rows)]

    # Default callers still enforce incremental_projection's guards.
    with monkeypatch.context() as mp:
        mp.setattr(inc, 'MAX_COMPONENT', 5)
        with pytest.raises(ValueError, match='budget exceeded'):
            inc.project(p.Transaction(store), changes, end)
        tx = p.Transaction(store)
        try:
            delta = inc.project(tx, changes, end, max_component=20)
            assert len(delta) == len(changes) + 1
        finally:
            tx.close()

    with monkeypatch.context() as mp:
        mp.setattr(inc, 'MAX_CACHE_BYTES', 500)
        with pytest.raises(ValueError, match='working set exceeded'):
            inc.project(p.Transaction(store), changes, end)
        tx = p.Transaction(store)
        try:
            delta = inc.project(tx, changes, end, max_cache_bytes=1024 * 1024)
            assert len(delta) == len(changes) + 1
        finally:
            tx.close()

    # Default Transaction still enforces MAX_IO_BYTES and PAGE_BYTES unless overridden.
    big_patch = {m.digest(f'k:{i}'): 'x' * 64 for i in range(40)}
    with monkeypatch.context() as mp:
        mp.setattr(p, 'PAGE_BYTES', 500)
        tx = p.Transaction(store)
        try:
            with pytest.raises(ValueError, match='raw budget'):
                tx.apply(DAY, 'fact', big_patch)
        finally:
            tx.close()
        tx = p.Transaction(store, page_bytes=64 * 1024)
        try:
            tx.apply(DAY, 'fact', big_patch)
            tx.flush_pack()
        finally:
            tx.close()

    with monkeypatch.context() as mp:
        mp.setattr(p, 'MAX_IO_BYTES', 100)
        tx = p.Transaction(store)
        try:
            tx.apply(DAY, 'fact', big_patch)
            with pytest.raises(ValueError, match='IO budget'):
                tx.flush_pack()
        finally:
            tx.close()
        tx = p.Transaction(store, max_io_bytes=64 * 1024)
        try:
            tx.apply(DAY, 'fact', big_patch)
            tx.flush_pack()
        finally:
            tx.close()


def test_component_receipt_verifies_interleaved_days_multi_workspace_and_few_days_in_one_tx(monkeypatch):
    from scripts.axiom_growth import grouped_usage as g
    from scripts.axiom_growth import incremental_projection as inc
    from scripts.axiom_growth import model as m
    from scripts.axiom_growth import runtime

    assert shadow.MAX_WORKING_SET == 4 * runtime.MAX_STATE_BYTES
    end = m.date(MARK)

    def build_snapshot(events, daily, owners):
        journeys = m.build_journeys(events, daily, end)
        m.link_billing_accounts(daily, owners, journeys)
        hashes = {r['event_id']: runtime.content_hash(r) for r in [*events, *daily, *journeys]}
        return runtime.checkpoint_facts({
            'watermark': MARK, 'events': events, 'daily': daily, 'hashes': hashes,
            'billing_owner_status': 'current', 'billing_directory_read_at': MARK,
            'billing_owners': owners,
        }), hashes

    # Tight production-writer guards: every case below overflows them, proving
    # component_receipt runs in one transaction under its own saved-state bounds.
    monkeypatch.setattr(g, 'GROUP_AT', 10)
    monkeypatch.setattr(inc, 'MAX_COMPONENT', 40)
    monkeypatch.setattr(inc, 'MAX_CACHE_BYTES', 8_000)
    monkeypatch.setattr(p, 'MAX_IO_BYTES', 8_000)
    monkeypatch.setattr(p, 'PAGE_BYTES', 4_000)

    tx_opens = []
    real_tx = p.Transaction

    class CountingTransaction(real_tx):
        def __init__(self, *args, **kwargs):
            tx_opens.append(kwargs)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(p, 'Transaction', CountingTransaction)

    # Case 1 (review finding 1): one signup and interleaved daily usage across many days.
    ws1, owner1, vis1 = m.digest('c1-ws'), m.digest('c1-owner'), m.digest('c1-vis')
    signup1 = m.project_event({
        'event': 'acquisition.signup_completed', '_time': MARK,
        'anonymous_fingerprint': vis1, 'account_fingerprint': owner1,
        'workspace_fingerprint': ws1, 'utm_source': 'google',
    }, source='axiom')
    daily1 = [{
        'event_id': m.digest(f'c1-u:{i}'), 'event': 'growth.daily_usage',
        '_time': f'2026-{(i % 10) + 1:02d}-{(i % 25) + 1:02d}T00:00:00Z',
        'workspace_fingerprint': ws1, 'marketing_workspace_fingerprint': ws1,
        'model': f'm{i}', 'provider': 'p',
        'successful_calls': 1, 'input_tokens': 10, 'output_tokens': 2,
    } for i in range(180)]
    owners1 = [{'workspace_fingerprint': ws1, 'billing_account_fingerprint': owner1,
                'billing_owner_observed_at': MARK}]
    snap1, hashes1 = build_snapshot([signup1], daily1, owners1)
    tx_opens.clear()
    receipt1 = shadow.component_receipt(snap1)
    assert receipt1['component_projections_checked'] == 182
    assert len(tx_opens) == 1
    with pytest.raises(ValueError, match='oracle'):
        shadow.component_receipt({**snap1, 'hashes': {**hashes1, daily1[-1]['event_id']: m.digest('bad')}})

    # Case 2 (review finding 2): multi-workspace account whose usage summaries exceed inc.MAX_COMPONENT.
    owner2 = m.digest('c2-owner')
    events2, daily2, owners2 = [], [], []
    for w in range(6):
        ws = m.digest(f'c2-ws:{w}')
        events2.append(m.project_event({
            'event': 'acquisition.signup_completed', '_time': MARK,
            'anonymous_fingerprint': m.digest(f'c2-vis:{w}'), 'account_fingerprint': owner2,
            'workspace_fingerprint': ws, 'utm_source': 'google',
        }, source='axiom'))
        owners2.append({'workspace_fingerprint': ws, 'billing_account_fingerprint': owner2,
                        'billing_owner_observed_at': MARK})
        for d in range(15):
            daily2.append({
                'event_id': m.digest(f'c2-u:{w}:{d}'), 'event': 'growth.daily_usage',
                '_time': f'2026-11-{d + 1:02d}T00:00:00Z',
                'workspace_fingerprint': ws, 'marketing_workspace_fingerprint': ws,
                'model': 'm0', 'provider': 'p',
                'successful_calls': 1, 'input_tokens': 10, 'output_tokens': 2,
            })
    snap2, hashes2 = build_snapshot(events2, daily2, owners2)
    tx_opens.clear()
    receipt2 = shadow.component_receipt(snap2)
    assert receipt2['component_projections_checked'] == 6 + 90 + 6
    assert len(tx_opens) == 1
    with pytest.raises(ValueError, match='oracle'):
        shadow.component_receipt({**snap2, 'hashes': {**hashes2, daily2[0]['event_id']: m.digest('bad')}})

    # Case 3: hot workspace on few days plus wide event edge exceeding PAGE_BYTES.
    ws3, owner3, vis3 = m.digest('c3-ws'), m.digest('c3-owner'), m.digest('c3-vis')
    events3 = [m.project_event({
        'event': 'acquisition.signup_completed' if i == 0 else 'acquisition.landing_viewed',
        '_time': f'2026-11-27T12:{i // 60:02d}:{i % 60:02d}Z',
        'anonymous_fingerprint': vis3, 'account_fingerprint': owner3,
        'workspace_fingerprint': ws3, 'utm_source': 'google',
    }, source='axiom' if i == 0 else 'cloud_logging') for i in range(80)]
    daily3 = [{
        'event_id': m.digest(f'c3-u:{i}'), 'event': 'growth.daily_usage',
        '_time': f'2026-11-{26 + (i % 2):02d}T00:00:00Z',
        'workspace_fingerprint': ws3, 'marketing_workspace_fingerprint': ws3,
        'model': f'm{i}', 'provider': 'p',
        'successful_calls': 1, 'input_tokens': 10, 'output_tokens': 2,
    } for i in range(180)]
    owners3 = [{'workspace_fingerprint': ws3, 'billing_account_fingerprint': owner3,
                'billing_owner_observed_at': MARK}]
    snap3, hashes3 = build_snapshot(events3, daily3, owners3)
    tx_opens.clear()
    receipt3 = shadow.component_receipt(snap3)
    assert receipt3['component_projections_checked'] == 80 + 180 + 1
    assert len(tx_opens) == 1
    with pytest.raises(ValueError, match='oracle'):
        shadow.component_receipt({**snap3, 'hashes': {**hashes3, events3[-1]['event_id']: m.digest('bad')}})

    # The shadow's own working-set ceiling still fails closed if exceeded.
    monkeypatch.setattr(shadow, 'MAX_WORKING_SET', 1_000)
    with pytest.raises(ValueError, match='working set exceeded'):
        shadow.component_receipt(snap1)
