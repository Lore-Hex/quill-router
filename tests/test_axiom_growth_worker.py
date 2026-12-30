"""Continuity, replay, failure and privacy contracts for the off-path worker."""
import copy
import datetime as dt
import gzip
import json
import re
import sys
from functools import partial
from pathlib import Path

import httpx
import pytest

from scripts.axiom_growth import model as m
from scripts.axiom_growth import runtime
from scripts.axiom_growth.runtime import Sources, complete, content_hash, project

cycle = partial(runtime.cycle, generation='test-generation')

NOW = dt.datetime(2026, 9, 16, 22, tzinfo=dt.UTC)


def event(name='signup_completed', **kwargs):
    return project({'_time': '2026-09-16T21:55:00.000123456Z',
        'event': 'acquisition.' + name, 'anonymous_fingerprint': 'a'*64,
        'utm_source': 'google', **kwargs}, 'axiom')


@pytest.mark.parametrize('name', [
    'social_rewards_exposed', 'social_reward_clicked', 'social_reward_claimed',
])
def test_social_rewards_export_is_distinct_from_purchase_and_follower_verification(name):
    row = project({
        '_time': '2026-10-15T02:30:00Z', 'event': 'acquisition.' + name,
        'anonymous_fingerprint': 'a' * 64, 'amount_microdollars': 30_000,
    }, 'axiom' if name == 'social_reward_claimed' else 'cloud_logging')
    assert row['event'] == 'acquisition.' + name
    assert 'amount_microdollars' not in row  # Promotional grants are not purchases.
    assert 'verified' not in row


class FakeIO:
    def __init__(self, events=(), daily=(), fail=False):
        self.rows = list(events)
        self.daily = list(daily)
        self.fail = fail
        self.sent = []
        self.windows = []

    def save(self, name, value, generation, *, now=None, replanned=False):
        assert name == 'state.json.gz' and generation == 'test-generation'
        self.committed_through = value['watermark']
        self.replanned = replanned

    def events(self, start, end):
        self.windows.append((start, end))
        return copy.deepcopy(self.rows)

    def usage(self, start, end):
        return copy.deepcopy(self.daily)

    def ingest(self, rows):
        if self.fail:
            raise RuntimeError('test delivery failure')
        for row in rows:
            if row.get('event') == 'growth.sync_completed':
                assert self.committed_through == row['observed_through']
        self.sent.extend(rows)


def state():
    return {'watermark': (NOW-dt.timedelta(minutes=5)).isoformat(),
            'events': [], 'daily': [], 'hashes': {}, 'repair_day': NOW.date().isoformat()}


def test_repeat_export_never_duplicates_purchase_or_unchanged_journey():
    row = event('credit_purchase_completed', amount_microdollars=20_000_000)
    io = FakeIO([row, row])
    first, count = cycle(state(), io, NOW)
    assert count == 2
    journey = next(r for r in io.sent if r['event'] == 'growth.journey')
    assert journey['purchase_count'] == 1
    assert journey['purchase_microdollars'] == 20_000_000
    io.sent.clear()
    second, count = cycle(first, io, NOW + dt.timedelta(minutes=5))
    assert count == 0
    assert [r['event'] for r in io.sent] == ['growth.sync_completed']
    assert second['watermark'] > first['watermark']


@pytest.mark.parametrize('encoder', ['compact', 'compact_rows'])
def test_checkpoint_format_switch_neither_resends_history_nor_drops_late_corrections(encoder):
    from scripts.axiom_growth import checkpoint_index as idx

    original = event()
    checkpoint, _ = cycle(state(), FakeIO([original]), NOW)
    compact = getattr(idx, encoder)(runtime.checkpoint_facts(checkpoint))
    legacy_io = FakeIO()
    with pytest.raises(KeyError, match='watermark'):
        cycle(compact, legacy_io, NOW + dt.timedelta(minutes=5))
    assert legacy_io.sent == []
    for incoming in ([], [{**original, 'utm_campaign': 'late'}, event('api_key_created')]):
        left, right = FakeIO(incoming), FakeIO(incoming)
        next_run = NOW + dt.timedelta(minutes=5)
        restored = idx.expand(runtime.unpack_checkpoint(runtime.pack_checkpoint(compact)[0]))
        assert cycle(checkpoint, left, next_run) == cycle(restored, right, next_run)
        assert left.sent == right.sent
        if not incoming:
            assert [r['event'] for r in right.sent] == ['growth.sync_completed']
        else:
            assert any(r.get('utm_campaign') == 'late' for r in right.sent)


@pytest.mark.parametrize('limit', ['MAX_STATE_BYTES', 'MAX_COMPRESSED_BYTES'])
def test_checkpoint_capacity_retries_never_send_even_the_first_batch(monkeypatch, limit):
    from scripts.axiom_growth.writer_witness import Reference

    class Worker(FakeIO):
        compact_index = True
        preflight_checkpoint = Sources.preflight_checkpoint
        save = Sources.save

        def write_wire(self, *args):
            pytest.fail('preflight must not commit')

    monkeypatch.setattr(runtime, 'INGEST_BATCH', 1)
    monkeypatch.setattr(runtime, limit, 128)
    original = state()
    before = copy.deepcopy(original)
    io = Worker([event(), event('api_key_created')])
    for _ in range(2):
        with pytest.raises(ValueError, match='[Ss]tate.*limit exceeded'):
            cycle(original, Reference(io), NOW)
    assert original == before and io.sent == []


def test_save_commits_the_preflight_bytes_after_ack_only(monkeypatch):
    from scripts.axiom_growth import checkpoint_index as idx
    from scripts.axiom_growth.writer_witness import Reference

    class Worker(FakeIO):
        compact_index = True
        preflight_checkpoint = Sources.preflight_checkpoint
        save = Sources.save
        saved = None

        def write_wire(self, name, data, generation):
            assert self.sent and not any(row['event'] == 'growth.sync_completed' for row in self.sent)
            assert name == 'state.json.gz' and generation == 'test-generation'
            self.saved = idx.expand(runtime.unpack_checkpoint(data))
            self.committed_through = self.saved['watermark']
            return 'new-generation'

    io = Worker([event()])
    original_pack = runtime.pack_checkpoint
    packs = []

    def pack(value):
        assert not io.sent
        packs.append(1)
        return original_pack(value)

    monkeypatch.setattr(runtime, 'pack_checkpoint', pack)
    updated, changed = cycle(state(), Reference(io), NOW)
    assert changed == 2 and packs == [1]
    assert io.saved == runtime.checkpoint_facts(updated)
    assert io.sent[-1]['event'] == 'growth.sync_completed'


def test_row_layouts_roundtrip_key_order_presence_and_reject_corruption():
    from scripts.axiom_growth import checkpoint_index as idx

    a, b = 'a'*64, 'b'*64
    original = {**state(), 'events': [{'event_id': a, 'nested': [1, False], 'nullable': None}],
                'daily': [{'nested': {}, 'event_id': b}], 'hashes': {a: b, b: a}}
    physical = idx.compact_rows(original)
    restored = idx.expand(runtime.unpack_checkpoint(runtime.pack_checkpoint(physical)[0]))
    assert restored == original and list(restored['daily'][0]) == ['nested', 'event_id']
    for bad in ([-1, a], [True, a], [0, a], [10**9, a], [], ['0', a]):
        with pytest.raises(ValueError, match='row shape'):
            idx.expand({**physical, 'events': [bad]})
    physical[idx.MARKER]['layouts'][0].append('event_id')
    with pytest.raises(ValueError, match='row keys'):
        idx.expand(physical)


def test_failed_ingest_does_not_mutate_checkpoint_or_emit_success():
    original = state()
    before = copy.deepcopy(original)
    io = FakeIO([event()], fail=True)
    with pytest.raises(RuntimeError):
        cycle(original, io, NOW)
    assert original == before
    assert not io.sent


def test_failed_checkpoint_never_publishes_success_and_replay_converges():
    class Conflict(FakeIO):
        def save(self, name, value, generation, *, now=None, replanned=False):
            raise RuntimeError('generation conflict')

    original = state()
    before = copy.deepcopy(original)
    io = Conflict([event()])
    with pytest.raises(RuntimeError, match='generation conflict'):
        cycle(original, io, NOW)
    assert original == before
    assert io.sent and all(r['event'] != 'growth.sync_completed' for r in io.sent)
    retry = FakeIO([event()])
    cycle(original, retry, NOW)
    assert [r['event_id'] for r in retry.sent[:-1]] == [r['event_id'] for r in io.sent]
    assert retry.sent[-1]['event'] == 'growth.sync_completed'


def test_burst_of_ten_batches_is_bounded_and_replays_without_duplicates():
    class Bounded(FakeIO):
        def ingest(self, rows):
            assert len(rows) <= runtime.INGEST_BATCH
            super().ingest(rows)

    base = event()
    rows = [{**base, 'event_id': str(i)} for i in range(10 * runtime.INGEST_BATCH)]
    io = Bounded(rows)
    updated, count = cycle(state(), io, NOW)
    assert count == len(rows) + 1
    assert len({r['event_id'] for r in io.sent[:-1]}) == count
    io.sent.clear()
    assert cycle(updated, io, NOW + dt.timedelta(minutes=5))[1] == 0
    assert [r['event'] for r in io.sent] == ['growth.sync_completed']


def test_checkpoint_codec_roundtrip_and_both_size_limits(monkeypatch):
    value = {'rows': [{'value': '\u00e9' * 80000}]}
    packed, size = runtime.pack_checkpoint(value)
    assert size == len(gzip.decompress(packed))
    assert json.loads(gzip.decompress(packed)) == value
    with monkeypatch.context() as mp:
        mp.setattr(runtime, 'MAX_STATE_BYTES', 1024)
        with pytest.raises(ValueError, match='State size'):
            runtime.pack_checkpoint(value)
    monkeypatch.setattr(runtime, 'MAX_COMPRESSED_BYTES', len(packed) - 1)
    with pytest.raises(ValueError, match='Compressed state'):
        runtime.pack_checkpoint(value)


def test_the_gzip_limit_has_room_for_the_json_limit_at_the_measured_ratio():
    """On 2026-12-24 135.5 MB of JSON was 40 MB of gzip, and the limit on the gzip
    stopped the export with a quarter of the JSON's room unused."""
    assert runtime.MAX_STATE_BYTES * 40 / 135.5 < runtime.MAX_COMPRESSED_BYTES


def test_the_index_has_room_for_the_row_limits_with_every_visitor_another_one():
    """Each event and usage row has a hash, and so has each visitor's journey."""
    from scripts.axiom_growth import checkpoint_index

    assert 2 * runtime.MAX_EVENTS + runtime.MAX_DAILY <= checkpoint_index.MAX_HASHES


def test_the_capacity_limits_match_the_reviewed_contract():
    """Pin the actual numbers so reverting to an earlier limit set cannot pass."""
    from scripts.axiom_growth import (
        checkpoint_index,
        gateway_attempts,
        partition_backfill,
        partition_shadow,
    )

    assert runtime.MAX_EVENTS == 500_000
    assert runtime.MAX_DAILY == 150_000
    assert runtime.MAX_STATE_BYTES == 300_000_000
    assert runtime.MAX_COMPRESSED_BYTES == 130_000_000
    assert checkpoint_index.MAX_HASHES == 1_200_000
    assert gateway_attempts.MAX_AUDITS == 20_000
    assert gateway_attempts.MAX_MILESTONES == 50_000
    assert runtime.MAX_BILLING_OWNERS == 50_000
    assert runtime.MAX_BILLING_DIRECTORY_AGE == dt.timedelta(hours=1)
    assert runtime.MAX_BILLING_DIRECTORY_FUTURE == dt.timedelta(minutes=14)
    assert partition_backfill.MAX_HASHES == checkpoint_index.MAX_HASHES == 1_200_000
    assert partition_shadow.MAX_COMPONENT == runtime.MAX_EVENTS + runtime.MAX_DAILY == 650_000


def test_the_bench_runs_the_workers_own_cycle_and_limits(monkeypatch, tmp_path):
    from scripts.axiom_growth import checkpoint_bench as bench
    from scripts.axiom_growth import gateway_attempts

    monkeypatch.setenv('GROWTH_GATEWAY_ATTEMPTS_ENABLED', 'true')
    monkeypatch.setattr(gateway_attempts, 'collect', bench.no_audits)
    path = tmp_path / 'state.json.gz'
    bench.make(path, 400, 60, 4)
    before = path.read_bytes()
    receipt = bench.run(path)
    # 100 visitors with a journey each; then 180 new ones, each with an event and a journey.
    assert (receipt['event_rows'], receipt['usage_rows'], receipt['projections']) == (580, 60, 920)
    assert (receipt['changed_rows'], receipt['sent_rows']) == (360, 361)
    assert receipt['compressed_bytes'] == path.stat().st_size and path.read_bytes() != before
    path.write_bytes(before)
    monkeypatch.setattr(runtime, 'MAX_EVENTS', 579)
    with pytest.raises(ValueError, match='State bound reached'):
        bench.run(path)
    assert path.read_bytes() == before


def test_a_checkpoint_of_exactly_the_gzip_limit_is_written_and_read(monkeypatch):
    value = {'events': [{'event_id': content_hash({'n': n})} for n in range(2000)], 'daily': [], 'hashes': {}}
    packed, _ = runtime.pack_checkpoint(value)
    monkeypatch.setattr(runtime, 'MAX_COMPRESSED_BYTES', len(packed))
    assert runtime.pack_checkpoint(value)[0] == packed
    assert runtime.unpack_checkpoint(packed) == value
    monkeypatch.setattr(runtime, 'MAX_COMPRESSED_BYTES', len(packed) - 1)
    with pytest.raises(ValueError, match='Compressed state'):
        runtime.pack_checkpoint(value)
    with pytest.raises(ValueError, match='limit exceeded'):
        runtime.unpack_checkpoint(packed)


def test_a_failed_sync_exits_1_and_prints_only_where_it_failed(monkeypatch, capsys):
    import runpy
    import sys

    import google.auth

    def default(**_):
        raise ValueError('row data')

    monkeypatch.setattr(google.auth, 'default', default)
    monkeypatch.delitem(sys.modules, runtime.__name__)
    with pytest.raises(SystemExit) as ended:
        runpy.run_module(runtime.__name__, run_name='__main__')
    assert ended.value.code == 1 and ended.value.__suppress_context__
    out, err = capsys.readouterr()
    assert 'row data' not in out + err
    logged = json.loads(out)
    assert (logged['severity'], logged['event'], logged['error_type']) == ('ERROR', 'growth.sync_failed', 'ValueError')
    assert [at.rsplit(' ', 1)[1] for at in logged['failed_at']] == ['<module>', 'main', '__init__']


@pytest.mark.parametrize('value', [
    {'events': [], 'daily': [], 'hashes': {}},
    {'events': [{'path': '\u00e9/"quoted"', 'maybe': None, 'flag': False, 'n': 0}],
     'daily': [{'nested': ['x', 1, None]}], 'billing_owners': [{'large': 'x'*70_000}],
     'gateway_audits': [[], {'x': []}], 'hashes': {str(i).zfill(64): 'b'*64 for i in range(387)},
     'source_windows': {'pending': [[1, 2]]}},
    {'hashes': {2: False, 'a': [None, 'b']}, 'watermark': '2026-11-28T12:00:00Z'},
])
def test_fast_checkpoint_is_byte_identical_to_legacy_json(value):
    expected = json.dumps(value, ensure_ascii=True, separators=(',', ':')).encode('ascii')
    blob, size = runtime.pack_checkpoint(value)
    assert gzip.decompress(blob) == expected
    assert size == len(expected)


def test_compact_daily_replays_previous_projection_and_late_ambiguity():
    old = usage(event_id='usage', _time='2026-09-06T00:00:00Z', workspace_fingerprint='d'*64)
    signup = event(workspace_fingerprint='d'*64, account_fingerprint='b'*64)
    original = {**state(), 'daily': [old]}
    snapshot, _ = cycle(original, FakeIO([signup]), NOW)
    compact = runtime.checkpoint_facts(snapshot)
    assert 'account_fingerprint' in snapshot['daily'][0]
    assert 'account_fingerprint' not in compact['daily'][0]
    assert compact['hashes'] == snapshot['hashes']
    later = NOW + dt.timedelta(minutes=5)
    for incoming in ([], [event(anonymous_fingerprint='c'*64, account_fingerprint='e'*64,
                                workspace_fingerprint='d'*64)]):
        left, right = FakeIO(incoming), FakeIO(incoming)
        assert cycle(snapshot, left, later) == cycle(compact, right, later)
        assert left.sent == right.sent


def test_ingest_caps_uncompressed_bytes_and_receipts(monkeypatch):
    monkeypatch.setattr(runtime, 'INGEST_BYTES', 7000)
    rows = [{'payload': 'x'*5000} for _ in range(3)]
    received = []

    def accept(request):
        assert request.headers['content-encoding'] == 'gzip'
        body = gzip.decompress(request.content)
        assert len(body) <= runtime.INGEST_BYTES
        batch = json.loads(body)
        received.extend(batch)
        return httpx.Response(200, json={'failed': 0, 'ingested': len(batch)})

    io = object.__new__(Sources)
    io.edge, io.headers = 'https://example.test', {}
    with httpx.Client(transport=httpx.MockTransport(accept)) as io.http:
        io.ingest(rows)
    assert received == rows
    with pytest.raises(ValueError, match='byte budget'):
        list(runtime.ingest_payloads([{'payload': 'x'*7000}]))


def test_verified_domains_reproject_without_persisting_inferred_evidence():
    signup = event(account_fingerprint='b'*64, workspace_fingerprint='d'*64,
                   customer_domain='corp.example', customer_domain_verified=True,
                   customer_domain_basis='verified_oauth_email')
    purchase = event('credit_purchase_completed', amount_microdollars=100)
    io = FakeIO([signup, purchase], [usage(event_id='usage', workspace_fingerprint='d'*64)])
    snapshot, _ = cycle(state(), io, NOW)
    enriched = [r for r in io.sent if r.get('verified_account_domain') == 'corp.example']
    assert {r['event_id'] for r in enriched} == {
        signup['event_id'], purchase['event_id'], 'usage', m.digest('journey:'+'a'*64)}
    assert all('verified_account_domain' not in r for r in snapshot['events'] + snapshot['daily'])
    assert cycle(snapshot, io, NOW + dt.timedelta(minutes=5))[1] == 0


def test_domain_requires_agreeing_account_evidence_and_never_current_billing_ownership():
    account = 'b'*64
    signup = event(account_fingerprint=account, customer_domain='corp.example',
                   customer_domain_verified=True, customer_domain_basis='verified_oauth_email')
    attempt = {'record_type': 'gateway_attempt_snapshot', 'account_fingerprint': account}
    def project_attempt(sources, target=attempt):
        return next(m.with_verified_domains(sources, [], [target])).get('verified_account_domain')

    assert project_attempt([signup]) == 'corp.example'
    for value in ['first@corp.example', '192.0.2.1', 'host.internal', '']:
        assert not project_attempt([{**signup, 'customer_domain': value}])
    assert not project_attempt([signup, {**signup, 'customer_domain': 'other.example'}])
    assert not project_attempt([{**signup, 'customer_domain_verified': False}])
    assert not project_attempt([{**signup, 'customer_domain_basis': 'current_workspace_owner_email'}])
    assert not project_attempt([signup], {'billing_account_fingerprint': account})
    assert not project_attempt([signup], {**attempt, 'identity_link_status': 'ambiguous'})


def test_workspace_pair_identity_cache_matches_uncached_evidence_across_repairs():
    from itertools import product

    visitors = [m.digest(f'visitor:{i}') for i in range(4)]
    owners = [m.digest(f'owner:{i}') for i in range(2)]
    spaces = [m.digest(f'space:{i}') for i in range(3)]
    def fact(i, owner, w, alt):
        return {**event(anonymous_fingerprint=visitors[i]), 'event_id': m.digest(f'{i}:{owner}'),
                'account_fingerprint': owner, 'workspace_fingerprint': w, 'marketing_workspace_fingerprint': alt}
    events = [fact(0, owners[0], spaces[0], spaces[1]), fact(1, owners[0], spaces[1], ''),
              fact(2, '', spaces[2], ''), fact(3, owners[1], '', '')]
    pairs = list(product([*spaces, None], repeat=2))*4
    for repair in ([], [fact(0, owners[1], spaces[0], spaces[1])]):
        current = events + repair
        daily = [usage(workspace_fingerprint=w, marketing_workspace_fingerprint=a) for w, a in pairs]
        m.build_journeys(current, daily, NOW)
        for row, pair in zip(daily, pairs, strict=True):
            seen = {r['anonymous_fingerprint'] for r in current if any(
                r[f] and r[f] in pair for f in ('workspace_fingerprint', 'marketing_workspace_fingerprint'))}
            accounts = [{r['account_fingerprint'] for r in current if
                         r['anonymous_fingerprint'] == v and r['account_fingerprint']} for v in seen]
            unique = set().union(*accounts)
            account = next(iter(unique)) if len(unique) == 1 and all(accounts) else ''
            visitor = next(iter(seen)) if len(seen) == 1 and len(unique) <= 1 else ''
            status = 'linked' if account else 'ambiguous' if len(seen) > 1 or len(unique) > 1 else 'orphaned'
            assert (row['account_fingerprint'], row['anonymous_fingerprint'], row['identity_link_status']) == (
                account, visitor, status)


def test_overlap_cannot_upgrade_an_unverified_change_with_prior_verification():
    old = event(account_fingerprint='b'*64, customer_domain='old.example',
                customer_domain_verified=True, customer_domain_basis='verified_oauth_email')
    fresh = event(account_fingerprint='b'*64, customer_domain='other.example',
                  customer_domain_verified=False, customer_domain_basis='unverified_account_email')
    base = state()
    base['events'] = [old]
    io = FakeIO([fresh])
    updated, _ = cycle(base, io, NOW)
    assert updated['events'][0]['customer_domain_verified'] is False
    assert all('verified_account_domain' not in row for row in io.sent)


def test_requester_domain_is_only_self_reported_on_completed_downloads():
    raw = {'event': 'acquisition.enterprise_brief_delivered', '_time': NOW.isoformat(),
           'anonymous_fingerprint': 'a'*64, 'requester_domain': 'Example.COM'}
    projected = project(raw, 'cloud_logging')
    assert projected['requester_domain'] == 'example.com'
    assert not projected['customer_domain_verified']
    for overrides in [{'requester_domain': 'visitor@example.com'}, {'requester_domain': '192.0.2.1'},
                      {'event': 'acquisition.nyte.form_submitted'}]:
        assert 'requester_domain' not in project({**raw, **overrides}, 'cloud_logging')


def test_website_ip_does_not_follow_a_visitor_into_purchases_or_rollups():
    raw = {'_time': NOW.isoformat(), 'anonymous_fingerprint': 'a'*64,
           'event': 'acquisition.landing_engaged', 'website_client_ip': '2606:4700:4700:0000::1111'}
    observed = project(raw, 'cloud_logging')
    assert observed['website_client_ip'] == '2606:4700:4700::1111'
    for value in ['10.0.0.1', 'local@example.com', '2606:4700::1%en0', '8.8.8.8:42', '8.8.8.8,9.9.9.9']:
        assert 'website_client_ip' not in project({**raw, 'website_client_ip': value}, 'cloud_logging')
    for name, source in [('acquisition.credit_purchase_completed', 'axiom'),
                         ('acquisition.reserved_tokens_recorded', 'cloud_logging'),
                         ('acquisition.first_successful_api_call', 'axiom')]:
        assert 'website_client_ip' not in project({**raw, 'event': name, 'amount_microdollars': 10}, source)
    assert 'website_client_ip' not in m.build_journeys([observed], [], NOW)[0]


def test_partial_batch_replay_converges_after_failure():
    class Partial(FakeIO):
        def ingest(self, rows):
            if rows:
                self.sent.extend(rows[:1])
            raise RuntimeError('partial delivery')
    original = state()
    io = Partial([event()])
    with pytest.raises(RuntimeError):
        cycle(original, io, NOW)
    retry = FakeIO([event()])
    cycle(original, retry, NOW)
    assert io.sent[0]['event_id'] == retry.sent[0]['event_id']


def test_daily_repair_has_24h_overlap_and_catches_late_events():
    original = state()
    original['repair_day'] = '2026-09-15'
    io = FakeIO([event()])
    updated, _ = cycle(original, io, NOW)
    assert io.windows[0][0] == m.date(original['watermark'])-dt.timedelta(hours=24)
    assert updated['repair_day'] == '2026-09-16'


def test_backlog_and_retention_fail_closed():
    original = state()
    original['watermark'] = (NOW-dt.timedelta(days=3)).isoformat()
    io = FakeIO()
    updated, _ = cycle(original, io, NOW)
    assert m.date(updated['watermark']) == NOW-dt.timedelta(days=2)
    original['watermark'] = (NOW-dt.timedelta(days=30)).isoformat()
    with pytest.raises(ValueError, match='retention'):
        cycle(original, io, NOW)


def test_console_landings_are_named_as_landings_and_nowhere_else():
    row = event(landing_path='/console/api-keys', first_landing_path='/console/api-keys',
                signup_path='/console/api-keys')
    assert row['landing_path'] == row['first_landing_path'] == '/console/api-keys'
    assert row['signup_path'] == '(account flow)'
    [journey] = m.build_journeys([row], [], NOW)
    assert {journey[f] for f in ('landing_path', 'first_landing_path', 'last_tagged_landing')} == {'/console/api-keys'}
    for malformed in (['/console'], {'path': '/console'}, 7, None):
        assert event(landing_path=malformed)['landing_path'] == '(unknown)'
    for private in ('/console/credits', '/console/api-keys/management', '/console/api-keys?email=x@y.com'):
        assert event(landing_path=private)['landing_path'] == '(account flow)'


def test_a_stored_console_first_landing_is_not_replaced_by_a_later_keys_page_visit():
    # The visitor's first browser event is missing; only the later visit was seen.
    later = project({'_time': '2026-09-16T21:50:00Z', 'event': 'acquisition.landing_viewed',
                     'anonymous_fingerprint': 'a' * 64, 'landing_path': '/console/api-keys'}, 'cloud_logging')
    signup = event(landing_path='/console/api-keys', first_landing_path='/console',
                   first_utm_source='direct', first_touch_basis='stored_cookie')
    assert signup['first_landing_path'] == '/console'
    [journey] = m.build_journeys([later, signup], [], NOW)
    assert journey['first_landing_path'] == '/console'


def test_raw_content_and_identifiers_never_survive_projection():
    row = event(prompt='private', output='private', body={'text': 'private'},
                email='x@example.com', workspace_id='real-id',
                workspace_fingerprint='not-a-hash', landing_path='/console/secret',
                creative_id='sk-secret', first_landing_path='/blog/a?email=x@y.com')
    assert not {'prompt', 'output', 'body', 'email', 'workspace_id', 'workspace_fingerprint'} & row.keys()
    assert row['landing_path'] == '(account flow)'
    assert row['first_landing_path'] == '/blog/*'
    assert row['creative_id'] == '(redacted)'


@pytest.mark.parametrize('name', [
    'home.token_exchange_clicked', 'enterprise_brief_delivered', 'enterprise_security_pack_delivered',
])
def test_exchange_events_export_once_without_lead_contact_details(name):
    row = project({'_time': '2026-09-16T21:55:00Z', 'event': 'acquisition.' + name,
        'anonymous_fingerprint': 'a'*64, 'utm_source': 'trustedrouter.com',
        'utm_campaign': 'token-exchange-launch', 'creative_id': 'homepage-banner',
        'referer_host': 'nytokenexchange.com', 'email': 'lead@example.com',
        'body': {'email': 'lead@example.com'}}, 'cloud_logging')
    assert row['referrer_domain'] == 'nytokenexchange.com'
    assert row['creative_id'] == 'homepage-banner'
    assert row['utm_campaign'] == 'token-exchange-launch'
    assert not {'email', 'body'} & row.keys()
    io = FakeIO([row, row])
    updated, _ = cycle(state(), io, NOW)
    assert len([r for r in io.sent if r['event'] == row['event']]) == 1
    io.sent.clear()
    cycle(updated, io, NOW + dt.timedelta(minutes=5))
    assert not [r for r in io.sent if r['event'] == row['event']]


@pytest.mark.parametrize('status', [
    {'isPartial': True}, {'isEstimate': True},
    {'messages': [{'code': 'default_limit_warning'}]},
    {'messages': [{'code': 'max_limit_warning'}]},
])
def test_query_incompleteness_refused(status):
    with pytest.raises(ValueError):
        complete({'status': status})


def test_only_refresh_timestamps_excluded_from_change_hash():
    row = event()
    assert content_hash(row) == content_hash({**row, 'exported_at': 'later', 'observed_through': 'later'})
    assert content_hash(row) != content_hash({**row, 'utm_source': 'x'})


@pytest.mark.parametrize('response', [{'ingested': 0, 'failed': 1}, {'ingested': 0, 'failed': 0}])
def test_ingest_http_200_is_not_enough(response):
    sources = object.__new__(Sources)
    sources.http = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=response)))
    sources.edge = 'https://example.com'
    sources.headers = {}
    with pytest.raises(ValueError, match='complete batch'):
        sources.ingest([event()])


def test_bootstrap_private_field_refused_before_network():
    sources = object.__new__(Sources)
    with pytest.raises(ValueError, match='Private field'):
        sources.ingest([{**event(), 'prompt': 'do not export'}])


def test_history_identity_not_duplicate_conversion_and_ambiguous_usage_unlinked():
    first = event(workspace_fingerprint='b'*64)
    history = {**first, 'event': 'history.signup_completed', 'event_id': 'history',
               'marketing_workspace_fingerprint': 'd'*64}
    second = {**first, 'anonymous_fingerprint': 'c'*64, 'event_id': 'second'}
    daily = [{'_time': '2026-09-16T00:00:00Z', 'workspace_fingerprint': 'b'*64,
              'marketing_workspace_fingerprint': 'd'*64, 'successful_calls': 5,
              'input_tokens': 100, 'output_tokens': 20}]
    journeys = m.build_journeys([first, history, second], daily, NOW)
    assert len(journeys) == 2
    assert daily[0]['identity_link_status'] == 'ambiguous'
    assert daily[0]['anonymous_fingerprint'] == ''


def test_older_usage_days_are_preserved_when_recent_days_refresh():
    original = state()
    original['daily'] = [{'_time': '2026-08-24T00:00:00Z', 'event_id': 'older',
                          'workspace_fingerprint': '', 'marketing_workspace_fingerprint': ''}]
    updated, _ = cycle(original, FakeIO(), NOW)
    assert updated['daily'][0]['event_id'] == 'older'


def test_dashboards_use_live_cohort_age_and_source_watermark():
    from scripts.axiom_growth.dashboards import FRESH, JOURNEY, build
    assert 'Minutes_behind>15' in FRESH
    assert 'Observed_through' in FRESH
    assert "datetime_diff('day', now(), _time)" in JOURNEY
    for doc in build():
        assert doc['dashboard']['refreshTime'] == 300
        assert doc['dashboard']['owner'] == 'X-AXIOM-EVERYONE'


@pytest.mark.parametrize('name', ['DEVICE_QUERY', 'REWARDS_QUERY', 'REWARD_ACTIONS_QUERY', 'INTERNAL_QUERY', 'PAGES_QUERY', 'CLICKS_QUERY'])
def test_console_panels_reuse_the_filtered_event_snapshot(name):
    from scripts.axiom_growth import dashboards as d
    query = getattr(d, name)
    assert query.startswith(d.EVENTS)  # one dedupe, one filter chain, shared with every event panel
    assert d.FILTER in d.EVENTS and d.EVENTS.index('arg_max(exported_at') < d.EVENTS.index(d.FILTER)
    for column in ('account_fingerprint', 'workspace_fingerprint', 'device_category', 'reward_action', 'page_path', 'click_kind', 'destination_path'):
        assert column in d.EVENTS[:d.EVENTS.index(d.FILTER)]


def test_console_panels_exclude_only_tagged_internal_traffic_and_show_what_was_excluded():
    from scripts.axiom_growth import dashboards as d
    assert d.INTERNAL_TAG == "utm_medium == 'internal' or utm_source == 'test'"
    for name in ('DEVICE_QUERY', 'REWARDS_QUERY', 'REWARD_ACTIONS_QUERY'):
        assert '| where not(internal_tagged)' in getattr(d, name)
    assert '| where not(internal_tagged)' not in d.INTERNAL_QUERY
    assert 'Internal_tagged=countif(internal_tagged)' in d.INTERNAL_QUERY
    funnel = next(doc for doc in d.build() if doc['uid'] == 'tr-growth-funnel-v1')
    assert any('no staff account list exists' in c['name'] for c in funnel['dashboard']['charts'])
    assert 'no QA account list exists' in funnel['dashboard']['description']


def test_reward_panels_separate_views_impressions_opens_clicks_and_grants():
    from scripts.axiom_growth import dashboards as d
    stages = dict(d.REWARD_STAGES)
    assert stages['acquisition.social_reward_clicked'] == '4 Action clicks (not verified follows)'
    assert 'attributed workspaces only' in stages['acquisition.social_reward_claimed']
    # Console records carry account identity; grants carry workspace identity. Count both, never merge.
    for field in ('Accounts=dcountif(account_fingerprint', 'Workspaces=dcountif(workspace_fingerprint',
                  'Visitors=dcountif(anonymous_fingerprint'):
        assert field in d.REWARDS_QUERY
    assert 'Grants=countif' in d.REWARD_ACTIONS_QUERY and 'by reward_action' in d.REWARD_ACTIONS_QUERY
    funnel = next(doc for doc in d.build() if doc['uid'] == 'tr-growth-funnel-v1')
    assert any('clicks are not verified follows' in c['name'] for c in funnel['dashboard']['charts'])


def test_console_fixture_rows_match_their_columns_and_stages():
    from scripts.axiom_growth import validate_onboarding as v
    from scripts.axiom_growth.dashboards import REWARD_STAGES
    header, body = v.console_fixture()[len('datatable('):].rstrip(']').split(')[', 1)
    assert header.count(':') == len(v.CONSOLE_COLUMNS)
    rows = body.count("'acquisition.")  # no literal in the fixture contains a comma
    assert body.count(',') + 1 == rows * len(v.CONSOLE_COLUMNS)
    assert all(repr(name) in body for name, _ in REWARD_STAGES) and "'internal'" in body


def test_stale_alert_debounces_and_checks_observed_data_not_only_job_time():
    from scripts.axiom_growth.alerts import QUERY
    assert 'observed_through' in QUERY
    assert '999999' in QUERY  # An empty time window is stale, not healthy.


def test_clickhouse_formatted_day_does_not_shadow_date_predicate(monkeypatch):
    monkeypatch.setenv('GROWTH_CH_PASSWORD', 'test-only')
    queries = []
    def respond(request):
        queries.append(request.content.decode())
        return httpx.Response(200, text='')
    sources = object.__new__(Sources)
    sources.http = httpx.Client(transport=httpx.MockTransport(respond))
    assert sources.usage(NOW-dt.timedelta(days=1), NOW) == []
    assert "toString(day, 'UTC') AS usage_day" in queries[0]
    assert "toString(day, 'UTC') AS day," not in queries[0]
    assert 'FROM tr.growth_daily_usage' in queries[0]


def test_billing_owner_query_respects_locked_readonly_profile(monkeypatch):
    import json
    monkeypatch.setenv('GROWTH_CH_PASSWORD', 'test-only')
    owner = {'workspace_fingerprint': 'b'*64, 'billing_account_fingerprint': 'a'*64,
             'billing_owner_observed_at': '2026-09-22 16:38:10'}

    def respond(request):
        # Production readonly=1 forbids query-level resource setting changes.
        if any(name in request.url.params for name in
               ('max_threads', 'max_memory_usage', 'max_execution_time')):
            return httpx.Response(500, text='Code: 164. Cannot modify setting in readonly mode')
        assert request.url.params['readonly'] == '1'
        assert 'FROM tr.growth_billing_owners LIMIT 50001' in request.content.decode()
        return httpx.Response(200, text=json.dumps(owner)+'\n')

    sources = object.__new__(Sources)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        sources.http = client
        assert sources.billing_owners() == [
            {**owner, 'billing_owner_observed_at': '2026-09-22T16:38:10Z'}]


@pytest.mark.parametrize(
    ('age', 'expected_status', 'refreshes_read_at'),
    [
        (dt.timedelta(minutes=30), 'current', True),
        (dt.timedelta(hours=1), 'current', True),
        (dt.timedelta(hours=1, seconds=1), 'stale', False),
        (dt.timedelta(days=10), 'stale', False),
        # A refresh 5m30s after run start (within 540s task timeout + 5m clock skew) is current.
        (-dt.timedelta(minutes=5, seconds=30), 'current', True),
        (-dt.timedelta(minutes=14), 'current', True),
        (-dt.timedelta(minutes=14, seconds=1), 'stale', False),
    ],
)
def test_billing_directory_is_current_only_when_young_enough(monkeypatch, age, expected_status, refreshes_read_at):
    from scripts.axiom_growth.writer_witness import Reference

    monkeypatch.setenv('GROWTH_BILLING_OWNERS_ENABLED', 'true')
    monkeypatch.setenv('GROWTH_GATEWAY_ATTEMPTS_ENABLED', 'true')
    observed = (NOW - age).isoformat()
    owner_rows = [{'workspace_fingerprint': 'b' * 64, 'billing_account_fingerprint': 'a' * 64,
                   'billing_owner_observed_at': observed}]

    class IO(FakeIO):
        def billing_owners(self):
            return copy.deepcopy(owner_rows)

        def gateway_audits(self, start, end):
            return []

        def save(self, name, value, generation, *, now=None, replanned=False):
            self.committed_through = value['watermark']
            return '2'

    prior_read = (NOW - dt.timedelta(hours=2)).isoformat()
    checkpoint = {**state(), 'gateway_watermark': state()['watermark'], 'billing_directory_read_at': prior_read}
    ref = Reference(IO([event()]))
    updated, _ = runtime.cycle(checkpoint, ref, NOW, generation='1')
    assert updated['billing_owner_status'] == expected_status
    assert ref.ack['billing_owner_status'] == expected_status
    if refreshes_read_at:
        assert updated['billing_directory_read_at'] == NOW.isoformat()
        assert ref.receipt('1', updated)['billing_read_at'] == NOW.isoformat()
    else:
        assert updated['billing_directory_read_at'] == prior_read
        with pytest.raises(ValueError, match='incomplete committed writer evidence'):
            ref.receipt('1', updated)


def test_usage_has_its_billing_owner_however_old_the_directory_is(monkeypatch):
    """The same directory, read while it counts as current, or as stale, or not
    read, so that the kept one stands in: the same rows go out, and are kept."""
    monkeypatch.setenv('GROWTH_BILLING_OWNERS_ENABLED', 'true')
    monkeypatch.setenv('GROWTH_GATEWAY_ATTEMPTS_ENABLED', 'false')
    observed = (NOW - dt.timedelta(minutes=40)).isoformat()
    owners = [{'workspace_fingerprint': 'b' * 64, 'billing_account_fingerprint': 'c' * 64,
               'billing_owner_observed_at': observed}]
    signup = event(workspace_fingerprint='b' * 64, account_fingerprint='c' * 64)
    unowned = usage(event_id='unowned', workspace_fingerprint='e' * 64)
    came = {}
    for status, of_what in (('current', 'read'), ('stale', 'read'), ('stale', 'kept')):
        class IO(FakeIO):
            def billing_owners(self, of_what=of_what):
                if of_what == 'kept':
                    raise RuntimeError('test directory outage')
                return copy.deepcopy(owners)

        monkeypatch.setattr(runtime, 'MAX_BILLING_DIRECTORY_AGE', dt.timedelta(minutes=60 if status == 'current' else 30))
        io = IO([signup], [usage(event_id='owned'), unowned])
        checkpoint = {**state(), **({'billing_owners': copy.deepcopy(owners)} if of_what == 'kept' else {})}
        kept, _ = cycle(checkpoint, io, NOW)
        assert kept['billing_owner_status'] == status
        came[status, of_what] = ([row for row in io.sent if row.get('event') != 'growth.sync_completed'], kept['hashes'], kept['daily'])
    fresh = came['current', 'read']
    assert came['stale', 'read'] == came['stale', 'kept'] == fresh
    named = {row['event_id']: [row[name] for name in (
        'billing_account_fingerprint', 'billing_identity_basis', 'billing_owner_observed_at', 'billing_source')]
        for row in fresh[0] if row.get('event_id') in ('owned', 'unowned')}
    assert named == {'owned': ['c' * 64, 'current_workspace_owner', observed, 'google'],
                     'unowned': ['', 'unresolved', None, '(unattributed)']}
    assert fresh[1].keys() >= named.keys()


@pytest.mark.parametrize('reverse', [False, True])
def test_billing_directory_observed_at_uses_newest_row_not_oldest(monkeypatch, reverse):
    """The newest row counts: tr.workspace_directory FINAL can retain older rows
    for workspaces no longer refreshed alongside freshly refreshed active ones."""
    from scripts.axiom_growth.writer_witness import Reference

    monkeypatch.setenv('GROWTH_BILLING_OWNERS_ENABLED', 'true')
    monkeypatch.setenv('GROWTH_GATEWAY_ATTEMPTS_ENABLED', 'true')
    old = NOW - dt.timedelta(hours=5)
    fresh = NOW - dt.timedelta(minutes=15)
    rows = [
        {'workspace_fingerprint': '1' * 64, 'billing_account_fingerprint': 'a' * 64,
         'billing_owner_observed_at': old.isoformat()},
        {'workspace_fingerprint': '2' * 64, 'billing_account_fingerprint': 'c' * 64,
         'billing_owner_observed_at': ''},
        {'workspace_fingerprint': 'b' * 64, 'billing_account_fingerprint': 'a' * 64,
         'billing_owner_observed_at': fresh.isoformat()},
    ]
    if reverse:
        rows.reverse()

    assert runtime._billing_directory_observed_at(rows) == fresh

    class IO(FakeIO):
        def billing_owners(self):
            return copy.deepcopy(rows)

        def gateway_audits(self, start, end):
            return []

        def save(self, name, value, generation, *, now=None, replanned=False):
            self.committed_through = value['watermark']
            return '2'

    prior_read = (NOW - dt.timedelta(hours=2)).isoformat()
    checkpoint = {**state(), 'gateway_watermark': state()['watermark'], 'billing_directory_read_at': prior_read}
    ref = Reference(IO([event()]))
    updated, _ = runtime.cycle(checkpoint, ref, NOW, generation='1')
    # Choosing the oldest timestamp (min) would classify this healthy directory as stale.
    assert updated['billing_owner_status'] == 'current'
    assert updated['billing_directory_read_at'] == NOW.isoformat()
    assert ref.ack['billing_owners_observed_through'] == fresh.isoformat()
    assert ref.receipt('1', updated)['billing_read_at'] == NOW.isoformat()

    # When all rows are stale, the newest one still determines staleness age.
    stale_new = NOW - dt.timedelta(hours=2)
    stale_rows = [
        {'workspace_fingerprint': '1' * 64, 'billing_account_fingerprint': 'a' * 64,
         'billing_owner_observed_at': old.isoformat()},
        {'workspace_fingerprint': 'b' * 64, 'billing_account_fingerprint': 'a' * 64,
         'billing_owner_observed_at': stale_new.isoformat()},
    ]
    if reverse:
        stale_rows.reverse()
    assert runtime._billing_directory_observed_at(stale_rows) == stale_new
    logged = runtime._billing_directory_log(
        {'billing_owner_status': 'current', 'billing_owners': stale_rows}, NOW,
    )
    assert logged == {'billing_owner_status': 'stale', 'billing_directory_stale_seconds': 3600}


def test_billing_owners_over_cap_marks_directory_stale_without_advancing_read_at(monkeypatch):
    monkeypatch.setenv('GROWTH_BILLING_OWNERS_ENABLED', 'true')
    monkeypatch.setenv('GROWTH_CH_PASSWORD', 'test-only')
    monkeypatch.setattr(runtime, 'MAX_BILLING_OWNERS', 2)
    rows = [
        {'workspace_fingerprint': f'{i:064x}', 'billing_account_fingerprint': 'a' * 64,
         'billing_owner_observed_at': '2026-09-16 21:55:00'}
        for i in range(3)
    ]

    def respond(request):
        assert 'LIMIT 3 FORMAT JSONEachRow' in request.content.decode()
        return httpx.Response(200, text='\n'.join(json.dumps(r) for r in rows) + '\n')

    sources = object.__new__(Sources)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        sources.http = client
        with pytest.raises(ValueError, match='row cap exceeded'):
            sources.billing_owners()

        class IO(FakeIO):
            def billing_owners(self):
                return sources.billing_owners()

        prior_read = (NOW - dt.timedelta(hours=2)).isoformat()
        cached = [{'workspace_fingerprint': 'b' * 64, 'billing_account_fingerprint': 'a' * 64,
                   'billing_owner_observed_at': prior_read}]
        checkpoint = {**state(), 'billing_owners': cached, 'billing_directory_read_at': prior_read}
        io = IO([event()])
        updated, _ = cycle(checkpoint, io, NOW)
        assert updated['billing_owner_status'] == 'stale'
        assert updated['billing_directory_read_at'] == prior_read
        assert updated['billing_owners'] == cached


def test_logging_sink_uses_exact_event_allowlist_without_regex_escaping():
    from scripts.axiom_growth.provision import source_filter
    value = source_filter()
    assert '=~' not in value
    assert '\\' not in value
    reference = (' OR (resource.type="cloud_run_job" resource.labels.job_name="trusted-router-growth-sync" '
                 'jsonPayload.event="growth.writer_reference_v1")')
    assert value.endswith(reference)
    expected = m.BROWSER_EVENTS | m.CONVERSION_EVENTS | {'growth.gateway_attempt_v1'}
    assert value.removesuffix(reference).count('jsonPayload.event=') == len(expected)
    for name in expected:
        assert f'jsonPayload.event="{name}"' in value
    assert 'resource.type="cloud_run_revision"' in value


@pytest.mark.parametrize('ip_enabled', [False, True])
def test_control_plane_nyte_event_reaches_the_sanitized_worker_projection(monkeypatch, ip_enabled):
    from scripts.axiom_growth.provision import acquisition_filter, source_filter

    sources = object.__new__(Sources)
    sources.project = 'quill-cloud-proxy'
    monkeypatch.delenv('GROWTH_WEBSITE_IP_ENABLED', raising=False)
    if ip_enabled:
        monkeypatch.setenv('GROWTH_WEBSITE_IP_ENABLED', 'true')

    def query(self, apl, start, end):
        if '| summarize n=count()' in apl:
            return [{'n': 0}]
        assert ('website_client_ip' in apl) == ip_enabled
        return []

    monkeypatch.setattr(Sources, 'query', query)
    entry = {'timestamp': (NOW - dt.timedelta(minutes=1)).isoformat(), 'jsonPayload': {
        'event': 'acquisition.nyte.buy_completed', 'anonymous_fingerprint': 'a' * 64,
        'site_domain': 'nytokenexchange.com', 'page_path': '/buy',
        'unit': 'blocks', 'underlying_kind': 'facility', 'grade': 'none', 'website_client_ip': '8.8.8.8',
        'email': 'private@example.com', 'prompt': 'private', 'body': {'private': 'data'},
    }}

    def google(self, method, url, **kwargs):
        body = kwargs['json']
        services = set(re.findall(r'resource.labels.service_name="([^"]+)"', body['filter']))
        assert services == {'trusted-router', 'trusted-router-public', 'trusted-router-control'}
        assert source_filter().startswith(acquisition_filter() + ' OR ')
        assert services == set(re.findall(r'resource.labels.service_name="([^"]+)"', acquisition_filter()))
        assert set(re.findall(r'jsonPayload.event="([^"]+)"', body['filter'])) == m.BROWSER_EVENTS
        assert body['resourceNames'] == [
            'projects/quill-cloud-proxy/locations/global/buckets/tr-growth-source/views/_AllLogs',
        ]
        assert 'timestamp>=' in body['filter'] and 'timestamp<' in body['filter']
        return httpx.Response(200, json={'entries': [entry]})

    monkeypatch.setattr(Sources, 'google', google)
    rows = sources.events(NOW - dt.timedelta(minutes=5), NOW)
    assert len(rows) == 1
    assert rows[0]['event'] == 'acquisition.nyte.buy_completed'
    assert rows[0]['page_path'] == '/buy'
    assert rows[0]['source'] == 'cloud_logging'
    assert rows[0]['underlying_kind'] == 'facility'
    assert ('website_client_ip' in rows[0]) == ip_enabled
    assert not {'email', 'prompt', 'body'} & rows[0].keys()


def onboarding(name='succeeded', **kwargs):
    return project({'_time': '2026-09-16T21:55:00Z',
        'event': 'acquisition.onboarding_call_' + name,
        'anonymous_fingerprint': 'a'*64, 'flow': 'welcome_test',
        'attempt_id': 'cd0fb379-6d48-4660-bde1-7c80b7be174d',
        'http_status': 200, 'elapsed_ms': 1000, **kwargs}, 'cloud_logging')


def test_onboarding_replay_deduplicates_but_distinguishes_attempts_and_outcomes():
    row = onboarding()
    assert row['event_id'] == onboarding(_time='2026-09-16T21:55:01Z')['event_id']
    assert row['event_id'] != onboarding('started')['event_id']
    assert row['event_id'] != onboarding(attempt_id='cd0fb379-6d48-4660-bde1-7c80b7be174e')['event_id']


def test_onboarding_projection_exports_only_classified_metadata():
    row = onboarding('failed', failure_reason='output_budget_exhausted', finish_reason='length',
                     prompt='secret', output='secret', error='secret', api_key='sk-secret')
    assert row['http_status'] == 200
    assert row['failure_reason'] == 'output_budget_exhausted'
    assert not {'prompt', 'output', 'error', 'api_key'} & row.keys()
    assert onboarding(finish_reason='private provider message').get('finish_reason') is None


@pytest.mark.parametrize('details', [
    {'attempt_id': 'sk-secret'}, {'flow': 'private flow'},
    {'http_status': 99}, {'http_status': True}, {'elapsed_ms': -1},
    {'http_status': 500}, {'failure_reason': 'network_error'},
])
def test_onboarding_projection_rejects_invalid_metadata(details):
    with pytest.raises(ValueError):
        onboarding(**details)


def test_onboarding_dashboard_separates_attempts_from_server_activation():
    from scripts.axiom_growth.dashboards import ATTEMPTS, onboarding_query
    query = onboarding_query()
    assert 'first_successful_api_call' not in query
    assert 'first_call_started' not in query
    assert 'by anonymous_fingerprint, attempt_id' in ATTEMPTS
    assert 'Matched_completed>0' in query
    for field in ('Missing_outcome_5m', 'Pending', 'Orphan_outcomes', 'Conflicting_outcomes'):
        assert field in query


def usage(**overrides):
    return {'_time': '2026-09-16T00:00:00Z', 'workspace_fingerprint': 'b'*64,
            'marketing_workspace_fingerprint': 'd'*64, 'successful_calls': 5,
            'input_tokens': 100, 'output_tokens': 20, **overrides}


def test_account_fingerprint_reaches_daily_usage_without_changing_namespace():
    signup = event(workspace_fingerprint='b'*64, account_fingerprint='c'*64)
    daily = [usage()]
    journeys = m.build_journeys([signup, signup], daily, NOW)
    assert journeys[0]['account_fingerprint'] == daily[0]['account_fingerprint'] == 'c'*64
    assert daily[0]['identity_link_status'] == 'linked'
    assert journeys[0]['linked_input_tokens'] == 100


@pytest.mark.parametrize('account, expected', [('c'*64, 'linked'), ('e'*64, 'ambiguous'), ('', 'ambiguous')])
def test_account_match_requires_all_workspace_visitors_to_agree(account, expected):
    first = event(workspace_fingerprint='b'*64, account_fingerprint='c'*64)
    second = event(workspace_fingerprint='b'*64, account_fingerprint=account,
                   anonymous_fingerprint='f'*64)
    daily = [usage()]
    m.build_journeys([first, second], daily, NOW)
    assert daily[0]['identity_link_status'] == expected
    assert daily[0]['account_fingerprint'] == ('c'*64 if expected == 'linked' else '')


def test_journey_preserves_frozen_touch_domain_purchase_and_experiment():
    first = project({'_time': '2026-09-16T20:00:00Z', 'event': 'acquisition.landing_engaged',
                     'anonymous_fingerprint': 'a'*64, 'utm_source': 'www.google.com',
                     'landing_path': '/Vibe-Coders/?gclid=private'}, 'cloud_logging')
    signup = event(workspace_fingerprint='b'*64, account_fingerprint='c'*64,
                   first_utm_source='www.google.com', first_utm_medium='organic',
                   first_utm_campaign='launch', first_creative_id='message-a',
                   first_landing_path='/Vibe-Coders/', first_experiment_id='landing-v1',
                   first_experiment_cell_id='cell-a', first_referrer_domain='www.google.com',
                   utm_source='direct', customer_domain='example.com',
                   customer_domain_verified=True, customer_domain_basis='verified_oauth_email')
    purchase = event('credit_purchase_completed', amount_microdollars=10_000_000,
                     first_purchase_at='2026-09-16T21:00:00Z')
    journey = m.build_journeys([first, signup, purchase, purchase], [], NOW)[0]
    assert journey['first_source'] == journey['first_utm_source'] == 'google'
    assert journey['first_landing_path'] == '/vibe-coders'
    assert journey['first_referrer_domain'] == journey['first_referrer_host'] == 'www.google.com'
    assert journey['experiment_cell_id'] == 'cell-a'
    assert journey['first_utm_campaign'] == 'launch'
    assert journey['first_creative_id'] == 'message-a'
    assert journey['customer_domain_verified'] is True
    assert journey['customer_domain_basis'] == 'verified_oauth_email'
    assert journey['first_purchase_at'] == '2026-09-16T21:00:00+00:00'
    assert journey['purchase_microdollars'] == 10_000_000


@pytest.mark.parametrize('raw, expected', [
    ('/MODELS/Qwen/id?email=private#secret', '/models/*'),
    ('/vibe-coders/', '/vibe-coders'), ('/docs/private/key', '/docs/*'),
    ('/console/abcdef', '(account flow)'), ('https://evil.example/blog/a', '(unclassified)'),
    ('/users/private@example.com', '(unclassified)'), ('//evil.example/path', '(unclassified)'),
])
def test_paths_are_normalized_and_cardinality_bounded(raw, expected):
    assert m.safe_path(raw) == expected
    assert m.safe_path(expected) == expected


@pytest.mark.parametrize('raw, expected', [
    ('/compare/models/openai/gpt-5.5/vs/z-ai/glm-5.3', '/compare/models/*'),
    ('/compare/models', '/compare/models'), ('/compare/openrouter?ref=x', '/compare/*'),
    ('/deepseek-api-privacy', '/deepseek-api-privacy'), ('/Free-LLM-API/', '/free-llm-api'),
    # The provider marketplace keeps its own name; other provider pages stay grouped.
    ('/providers/marketplace', '/providers/marketplace'), ('/providers/tinfoil', '/providers/*'),
])
def test_model_comparisons_are_apart_from_competitor_pages_and_guides_are_named(raw, expected):
    assert m.safe_path(raw) == expected


def test_every_public_page_route_has_a_page_label(client):
    from fastapi.responses import HTMLResponse
    from fastapi.routing import APIRoute

    pages = {route.path for route in client.app.routes if isinstance(route, APIRoute)
             and route.response_class is HTMLResponse and 'GET' in route.methods}
    pages |= {'/notes', '/notes/a-note'}  # notes routes return their own response type
    unlabelled = sorted(p for p in pages if m.safe_path(re.sub(r'\{[^}]+\}', 'x', p)) == '(unclassified)')
    assert not unlabelled, 'Add these pages to PUBLIC_LANDINGS in scripts/axiom_growth/model.py'


def test_click_labels_match_what_the_app_accepts():
    from typing import get_args

    from trusted_router.routes.acquisition import PageClickDetails

    fields = PageClickDetails.model_fields
    assert m.CLICK_SECTIONS == set(get_args(fields['section'].annotation))
    assert m.CLICK_KINDS == set(get_args(fields['kind'].annotation))


def test_every_guide_and_comparison_page_is_classified():
    from trusted_router.competitor_comparisons import COMPETITOR_COMPARISONS
    from trusted_router.dashboard import PUBLIC_PAGES

    guides = {'/' + slug for slug, page in PUBLIC_PAGES.items() if page.template.startswith('public/seo_')}
    for path in guides:
        assert m.safe_path(path) == path
    for comparison in COMPETITOR_COMPARISONS:
        assert m.safe_path(comparison.href) == '/compare/*'


@pytest.mark.parametrize('raw, expected', [
    ('www.google.com', 'google'), ('www.google.com.hk', 'google'), ('cn.bing.com', 'bing'),
    ('gemini.google.com', 'gemini'), ('chatgpt.com', 'chatgpt'), ('t.co', 'x'),
    ('news.ycombinator.com', 'hackernews'), ('creator', 'creator'),
    ('forward_future', 'forward_future'), ('google.com.evil.example', 'google.com.evil.example'),
])
def test_canonical_source_keeps_explicit_campaigns(raw, expected):
    assert m.canonical_source(raw, 'www.google.com') == expected


def test_replay_preserves_historical_account_evidence():
    original = state()
    row = event(workspace_fingerprint='b'*64)
    original['events'] = [{**row, 'account_fingerprint': 'c'*64,
                           'customer_domain': 'example.com', 'customer_domain_verified': True,
                           'customer_domain_basis': 'current_account_email'}]
    updated, _ = cycle(original, FakeIO([row], [usage(event_id='usage')]), NOW)
    assert updated['daily'][0]['account_fingerprint'] == 'c'*64
    assert updated['events'][0]['customer_domain_verified'] is True


def test_dashboard_deduplicates_before_aggregation_without_raw_row_truncation():
    from scripts.axiom_growth.dashboards import ACCOUNT_JOURNEYS, USAGE
    assert 'by event_id' in ACCOUNT_JOURNEYS
    assert 'by journey_key' in ACCOUNT_JOURNEYS
    assert ACCOUNT_JOURNEYS.index('by event_id') < ACCOUNT_JOURNEYS.index('by journey_key')
    assert '| take ' not in ACCOUNT_JOURNEYS
    assert 'account_fingerprint' in USAGE


def test_evidence_repair_is_idempotent_and_never_invents_conversions():
    from scripts.axiom_growth.repair_evidence import recover
    rows = [event(workspace_fingerprint='b'*64)]
    history = [{**rows[0], 'event': 'history.signup_completed', 'account_fingerprint': 'c'*64,
                'customer_domain': 'example.com', 'customer_domain_verified': True,
                'customer_domain_basis': 'current_account_email',
                'domain_observed_at': NOW.isoformat()}]
    original_id = rows[0]['event_id']
    assert recover(rows, history) == 1
    assert recover(rows, history) == 0
    assert len(rows) == 1 and rows[0]['event_id'] == original_id
    assert rows[0]['event'] == 'acquisition.signup_completed'
    assert rows[0]['customer_domain_verified'] is True
    assert m.build_journeys(rows, [], NOW)[0]['customer_domain_verified'] is True
    ambiguous = [event()]
    assert recover(ambiguous, history + [{**history[0], 'account_fingerprint': 'd'*64}]) == 0


def test_evidence_repair_saves_the_facts_that_the_worker_saves(monkeypatch):
    from scripts.axiom_growth import repair_evidence as repair

    row = event(workspace_fingerprint='b'*64)
    history = [{'event_id': 'h', 'anonymous_fingerprint': row['anonymous_fingerprint'], 'account_fingerprint': 'c'*64}]
    stored = {**state(), 'events': [row], 'daily': [usage()]}
    assert stored == runtime.checkpoint_facts(stored)
    saved = {}
    monkeypatch.setattr(sys, 'argv', ['repair_evidence', '--apply'])
    monkeypatch.setattr(repair, 'api', lambda *_: [])
    monkeypatch.setattr(repair, 'query', lambda *_: None)
    monkeypatch.setattr(m, 'rows', lambda _: history)
    monkeypatch.setattr(repair, 'load', lambda name: (
        {'until': '2025-01-01T00:00:00Z'} if name == 'lock.json.gz' else copy.deepcopy(stored), '1', 3))
    monkeypatch.setattr(repair, 'save', lambda name, body, *_, **__: saved.update({name: copy.deepcopy(body)}))
    repair.main()
    after = saved['state.json.gz']
    assert after['events'][0]['account_fingerprint'] == 'c'*64
    assert after['daily'] == stored['daily'] == saved['backups/evidence-repair-1.json.gz']['daily']


def test_auto_refill_does_not_fabricate_checkout_started():
    purchase = event('credit_purchase_completed', amount_microdollars=10_000_000,
                     payment_method='stripe_auto_refill')
    assert purchase['purchase_path'] == 'auto_refill'
    journey = m.build_journeys([purchase], [], NOW)[0]
    assert journey['checkout_started_at'] is None
    assert journey['first_purchase_at']


def test_shared_browser_with_two_accounts_cannot_assign_usage_or_verified_domain():
    first = event(workspace_fingerprint='b'*64, account_fingerprint='c'*64,
                  customer_domain='example.com', customer_domain_verified=True,
                  customer_domain_basis='verified_oauth_email')
    second = {**first, 'account_fingerprint': 'e'*64, 'event_id': 'second-signup'}
    daily = [usage()]
    journey = m.build_journeys([first, second], daily, NOW)[0]
    assert daily[0]['identity_link_status'] == journey['identity_link_status'] == 'ambiguous'
    assert not daily[0]['anonymous_fingerprint']
    assert not daily[0]['account_fingerprint']
    assert journey['linked_usage_calls'] == 0
    assert not journey['customer_domain_verified']
    assert journey['customer_domain'] == ''


def _journey_with_a_kept_visit(visit=None, **stored):
    """A sign-up whose earliest kept page view may not be its first visit."""
    kept = project({'_time': '2026-09-16T21:50:00Z', 'event': 'acquisition.landing_viewed',
                    'anonymous_fingerprint': 'a'*64, 'landing_path': '/pricing', 'utm_source': 'chatgpt.com',
                    'utm_medium': 'referral', 'utm_campaign': 'later-campaign', 'creative_id': 'later-ad',
                    'referer_host': 'chatgpt.com', **(visit or {})}, 'cloud_logging')
    [journey] = m.build_journeys([kept, event(utm_source='chatgpt.com', referer_host='chatgpt.com', **stored)], [], NOW)
    return {k: journey[k] for k in ('first_source', 'first_medium', 'first_utm_campaign', 'first_creative_id',
                                    'first_landing_path', 'first_referrer_domain')}


@pytest.mark.parametrize('landing, reported', [('/', '/'), ('/console/credits', '(account flow)')])
def test_a_stored_direct_first_visit_borrows_nothing_from_a_later_referral(landing, reported):
    assert _journey_with_a_kept_visit(
        first_utm_source='direct', first_utm_medium='none', first_landing_path=landing,
        first_touch_basis='stored_cookie',
    ) == {'first_source': 'direct', 'first_medium': 'none', 'first_utm_campaign': '', 'first_creative_id': '',
          'first_landing_path': reported, 'first_referrer_domain': ''}


def test_a_stored_campaign_first_visit_does_not_gain_a_later_referrer_or_ad():
    journey = _journey_with_a_kept_visit(
        first_utm_source='newsletter', first_utm_medium='email', first_utm_campaign='launch',
        first_landing_path='/', first_touch_basis='stored_cookie')
    assert (journey['first_source'], journey['first_utm_campaign']) == ('newsletter', 'launch')
    assert (journey['first_referrer_domain'], journey['first_creative_id']) == ('', '')


def test_an_older_sign_up_does_not_borrow_from_a_different_visit():
    # No first_touch_basis: the source and campaign were stored, the referrer and ad were not.
    journey = _journey_with_a_kept_visit(first_utm_source='direct', first_utm_medium='none', first_landing_path='/')
    assert (journey['first_source'], journey['first_utm_campaign']) == ('direct', '')
    assert (journey['first_referrer_domain'], journey['first_creative_id']) == ('', '')


@pytest.mark.parametrize('stored, kept', [
    ({'first_utm_campaign': 'launch'}, {'utm_campaign': 'spring'}),
    ({'first_utm_campaign': 'launch'}, {}),
    ({}, {'utm_campaign': 'launch'}),
    # An ordinary Google visit, then a Google ad.
    ({}, {'utm_source': 'google', 'utm_medium': 'paid_search'}),
    # Two campaigns that are both hidden are not known to be the same one.
    ({'first_utm_campaign': 'launch|a'}, {'utm_campaign': 'launch|b'}),
])
def test_an_older_sign_up_needs_the_same_source_medium_and_campaign(stored, kept):
    visit = {'utm_source': 'www.google.com', 'utm_medium': 'referral', 'utm_campaign': '',
             'referer_host': 'www.google.com', **kept}
    journey = _journey_with_a_kept_visit(visit, **{
        'first_utm_source': 'www.google.com', 'first_utm_medium': 'referral', **stored})
    assert (journey['first_source'], journey['first_medium']) == ('google', 'referral')
    assert (journey['first_creative_id'], journey['first_landing_path'], journey['first_referrer_domain']) == (
        '', '(unknown)', '')


def test_an_older_sign_up_is_completed_from_its_own_first_visit():
    google = {'utm_source': 'www.google.com', 'referer_host': 'www.google.com', 'utm_campaign': 'launch',
              'creative_id': 'message-a', 'landing_path': '/vibe-coders'}
    journey = _journey_with_a_kept_visit(
        google, first_utm_source='www.google.com', first_utm_medium='referral', first_utm_campaign='launch')
    assert journey == {'first_source': 'google', 'first_medium': 'referral', 'first_utm_campaign': 'launch',
                       'first_creative_id': 'message-a', 'first_landing_path': '/vibe-coders',
                       'first_referrer_domain': 'www.google.com'}


def test_a_sign_up_with_no_stored_first_visit_uses_the_earliest_kept_one():
    assert _journey_with_a_kept_visit() == {
        'first_source': 'chatgpt', 'first_medium': 'referral', 'first_utm_campaign': 'later-campaign',
        'first_creative_id': 'later-ad', 'first_landing_path': '/pricing', 'first_referrer_domain': 'chatgpt.com'}


def test_missing_pre_auth_cookie_is_unknown_not_an_invented_direct_visit():
    row = event(account_fingerprint='c'*64, first_utm_source='direct',
                first_touch_basis='missing_pre_auth_touch', identity_link_status='orphaned')
    journey = m.build_journeys([row], [], NOW)[0]
    assert row['identity_link_status'] == 'orphaned'
    assert journey['first_touch_basis'] == 'missing_pre_auth_touch'
    assert journey['first_source'] == '(unknown)'
    assert journey['account_fingerprint'] == 'c'*64


@pytest.mark.parametrize('label', ['(unknown)', '(unattributed)', '(redacted)'])
def test_known_missing_source_labels_remain_explicit(label):
    assert m.canonical_source(label) == label


def test_console_observation_projection_replay_and_allowlist():
    raw = {'_time': '2026-10-15T02:30:00Z',
           'event': 'acquisition.social_reward_clicked', 'anonymous_fingerprint': 'a' * 64,
           'account_fingerprint': 'b' * 64, 'reward_action': 'github',
           'reward_placement': 'api_key_setup', 'device_category': 'mobile',
           'observation_id': '84c35821-8c8f-48ea-8aba-19724a965078',
           'user_agent': 'private browser data', 'email': 'private@example.com'}
    first = project(raw, 'cloud_logging')
    replay = project({**raw, '_time': '2026-10-15T02:31:00Z'}, 'cloud_logging')
    assert first['event_id'] == replay['event_id']
    assert first['reward_action'] == 'github'
    assert first['reward_placement'] == 'api_key_setup'
    assert first['device_category'] == 'mobile'
    assert 'user_agent' not in first and 'email' not in first
    invalid = project({**raw, 'reward_action': 'secret', 'device_category': 'raw UA',
                       'reward_placement': 'https://private'}, 'cloud_logging')
    assert not {'reward_action', 'device_category', 'reward_placement'} & invalid.keys()
    grant = event('social_reward_claimed', reward_action='github')
    assert grant['reward_action'] == 'github'


def test_exchange_domains_and_markets_match_the_site_registry():
    root = Path(__file__).resolve().parents[1]
    data = json.loads((root / 'src' / 'trusted_router' / 'data' / 'token_exchange_markets.json').read_text())
    markets = json.loads((root / 'sites' / 'token-exchange' / 'markets.json').read_text())
    assert m.EXCHANGE_MARKETS_BY_DOMAIN == data == {
        d: x['slug'] for x in markets for d in (x['domain'], x.get('canonical_domain', x['domain']))
    }


@pytest.mark.parametrize('value', [
    'nytokenexchange.com', 'www.londontoken.exchange', 'token-exchange-launch', 'token-exchange', 'nyte-launch',
])
def test_our_own_exchange_names_are_not_redacted(value):
    assert m.safe_label(value) == value
    assert m.canonical_source('nytokenexchange.com') == 'nytokenexchange.com'


@pytest.mark.parametrize('value', ['token=abc', 'sk-live-1', 'my token exchange secret', 'Bearer x', 'tokenexchange token'])
def test_secret_shaped_labels_still_redact(value):
    assert m.safe_label(value) == '(redacted)'


def test_exchange_pages_keep_their_slug_but_trustedrouter_paths_stay_classified():
    assert m.safe_path('/a-page-joseph-adds', exchange=True) == '/a-page-joseph-adds'
    assert m.safe_path('/a-page-joseph-adds') == '(unclassified)'
    assert m.safe_path('/buy?lots=3#x', exchange=True) == '/buy'
    assert m.safe_path('/', exchange=True) == '/'
    for raw in ('/two/segments', '/Has Spaces', '/' + 'a' * 41, '/console/secret'):
        assert m.safe_path(raw, exchange=True) in {'(unclassified)', '(account flow)'}


def test_exchange_visitor_fields_survive_projection_and_reach_journeys():
    visitor = 'c' * 64
    landing = project({
        '_time': '2026-11-02T17:00:00Z', 'event': 'acquisition.landing_viewed', 'anonymous_fingerprint': 'a' * 64,
        'utm_source': 'nytokenexchange.com', 'utm_medium': 'referral', 'landing_path': '/console/api-keys',
        'referer_host': 'nytokenexchange.com', 'exchange_market': 'new-york', 'exchange_visitor_fingerprint': visitor,
    }, 'cloud_logging')
    assert landing['utm_source'] == 'nytokenexchange.com'
    assert landing['referrer_domain'] == 'nytokenexchange.com'
    assert (landing['exchange_market'], landing['exchange_visitor_fingerprint']) == ('new-york', visitor)
    [journey] = m.build_journeys([landing], [], NOW)
    assert (journey['exchange_market'], journey['exchange_visitor_fingerprint']) == ('new-york', visitor)
    assert journey['first_source'] == 'nytokenexchange.com'
    bad = project({
        '_time': '2026-11-02T17:00:00Z', 'event': 'acquisition.landing_viewed', 'anonymous_fingerprint': 'a' * 64,
        'exchange_market': 'mars', 'exchange_visitor_fingerprint': 'not-a-hash',
    }, 'cloud_logging')
    assert not {'exchange_market', 'exchange_visitor_fingerprint'} & bad.keys()


def test_exchange_rows_name_their_market_and_device_and_never_raw_values():
    row = project({
        '_time': '2026-11-02T17:00:00Z', 'event': 'acquisition.exchange.landing_viewed', 'anonymous_fingerprint': 'a' * 64,
        'site_domain': 'chicagotokenexchange.com', 'page_path': '/a-new-page', 'market': 'chicago',
        'device_category': 'tablet', 'exchange_visitor_fingerprint': 'a' * 64,
    }, 'cloud_logging')
    assert (row['market'], row['exchange_market'], row['device_category'], row['page_path']) == (
        'chicago', 'chicago', 'tablet', '/a-new-page')
    fallback = project({
        '_time': '2026-11-02T17:00:00Z', 'event': 'acquisition.exchange.landing_viewed', 'anonymous_fingerprint': 'a' * 64,
        'site_domain': 'tokyotokenexchange.com', 'page_path': '/', 'market': 'mars', 'device_category': 'raw UA',
    }, 'cloud_logging')
    assert fallback['market'] == 'tokyo'
    assert 'device_category' not in fallback
