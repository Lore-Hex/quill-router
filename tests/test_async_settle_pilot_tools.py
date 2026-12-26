from __future__ import annotations

import hashlib
import json
import stat
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization

from scripts.async_settle import drain_settings as drain
from scripts.async_settle import pilot_enablement as pilot
from scripts.async_settle import ticket_keys
from tests.test_async_settle_ticket import CLAIMS, FIXTURE
from trusted_router.async_settle_ticket import PURPOSE, TicketSigner, verify_ticket
from trusted_router.config import Settings
from trusted_router.detached_jws import TrustedKey, b64encode


def artifact(tmp_path, name, value):
    path = tmp_path / name
    path.write_text(json.dumps(value))
    return dict(path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest())


def bundle(**router_pins):
    return dict(serving_instance_ids=['router', 'enclave'], serving=[
        dict(instance='router', revision='a'*40, region='us-central1', role='router', pins={
            'TR_ASYNC_SETTLE_ENABLED': 'true', 'TR_ASYNC_SETTLE_PROTECTION': 'true',
            'TR_ASYNC_SETTLE_PILOT_WORKSPACES': pilot.PILOT_WORKSPACES,
            'TR_ASYNC_SETTLE_PILOT_CAP_MICRO': '5000000',
            'TR_ASYNC_SETTLE_FASTPATH_OVERLAP_WORKSPACES': pilot.FASTPATH_OVERLAP_WORKSPACES, **router_pins}),
        dict(instance='enclave', revision='b'*40, region='us-central1', role='enclave', pins={
            'TR_ASYNC_SETTLE_NEGOTIATE': 'on', 'TR_ASYNC_SETTLE_SHADOW': 'off'})])


def trial(**changes):
    return dict(id='measured-1', poll_seconds=.1, batch=2, concurrency=2,
        lease_seconds=8, pass_seconds=5, service_rate=10, claim_seconds=.1,
        resolution_seconds=.1, work_seconds=3, booking_p95_seconds=4,
        completion_max_seconds=10, crash_reclaim_seconds=9, burst_clear_seconds=2,
        lease_losses=0, fence_misses=0, contention_acceptable=True,
        health_freshness_pass=True, repair_included=True, **changes)


def select(trials):
    return drain.select([dict(created_at=1, service_seconds=.1)], trials,
        start=0, end=10, bucket_seconds=1, margin=.5, backlog=2,
        target_seconds=10, rpc_room_seconds=.5)


def test_drain_selection_requires_measured_capacity_and_joint_rpc_room():
    value = select([trial()])
    assert value['status'] == 'PASS'
    assert 'TR_SETTLE_OUTBOX_LEASE_SECONDS=8' in value['pins']
    for key, bad in [('service_rate', .1), ('pass_seconds', 7.9), ('lease_losses', 1),
                     ('booking_p95_seconds', 5.1), ('repair_included', False),
                     ('burst_clear_seconds', 11), ('work_seconds', 5), ('crash_reclaim_seconds', 61)]:
        damaged = trial()
        damaged[key] = bad
        assert select([damaged])['status'] == 'BLOCKED', key
    with pytest.raises(ValueError, match='arrival'):
        drain.select([dict(service_seconds=1)], [], start=0, end=10, bucket_seconds=1,
            margin=.1, backlog=1, target_seconds=10, rpc_room_seconds=1)


def test_ticket_keys_roundtrip_pr_b_and_pr_e_wire(tmp_path, monkeypatch):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(FIXTURE['seed_hex']))
    monkeypatch.setattr(ticket_keys.Ed25519PrivateKey, 'generate', lambda: key)
    path = tmp_path / 'private.pem'
    output = ticket_keys.provision(path, kid='async-v1-fixture', issuer='router-fixture', epoch=1)
    assert output['enclave_keyring'] == {'async-v1-fixture': 'router-fixture~' + FIXTURE['public_key']}
    # PR E async_settlement_test.go fixtureKeyring, copied byte-for-byte.
    wire = (Path(__file__).parent / 'fixtures/async_settlement/enclave_keyring_v1.json').read_text().strip()
    assert json.dumps(output['enclave_keyring'], separators=(',', ':')) == wire
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    private = serialization.load_pem_private_key(path.read_bytes(), None)
    public = b64encode(private.public_key().public_bytes_raw())
    trusted = TrustedKey('async-v1-fixture', PURPOSE, public, 'router-fixture', 'router-settlement')
    signer = TicketSigner(private, trusted)
    assert verify_ticket(signer.sign(CLAIMS, CLAIMS['iat']), [trusted], CLAIMS, CLAIMS['iat']).epoch == 1
    assert signer.sign(CLAIMS, CLAIMS['iat']) == FIXTURE['response']['data']['settlement_ticket']
    assert 'PRIVATE KEY' not in json.dumps(output)
    with pytest.raises(FileExistsError):
        ticket_keys.provision(path, kid='async-v1-fixture', issuer='router-fixture', epoch=1)


@pytest.mark.parametrize('value', ['a b', ','.join(str(i) for i in range(33))])
def test_pilot_config_validation(value):
    with pytest.raises(ValueError):
        Settings(environment='test', async_settle_pilot_workspaces=value)


def test_pilot_config_environment(monkeypatch):
    monkeypatch.setenv('TR_ASYNC_SETTLE_PILOT_WORKSPACES', ' ws-v1, ws-v2, ws-v1, ')
    cfg = Settings(environment='test')
    assert cfg.async_settle_pilot_workspace_ids == frozenset({'ws-v1', 'ws-v2'})
    assert cfg.async_settle_pilot_allows('ws-v1') and cfg.async_settle_pilot_allows('ws-v2')
    assert not cfg.async_settle_pilot_allows('ws-v3')


@pytest.mark.parametrize('value', ['a b', ','.join(str(i) for i in range(33))])
def test_fastpath_overlap_config_validation(value):
    with pytest.raises(ValueError):
        Settings(environment='test', async_settle_fastpath_overlap_workspaces=value)


def test_fastpath_overlap_config_environment(monkeypatch):
    monkeypatch.setenv('TR_ASYNC_SETTLE_FASTPATH_OVERLAP_WORKSPACES', ' ws-v1, ws-v1, ')
    monkeypatch.setenv('TR_FASTPATH_PILOT_WORKSPACES', 'ws-v1,ws-fp')
    cfg = Settings(environment='test')
    assert cfg.async_settle_fastpath_overlap_workspace_ids == frozenset({'ws-v1'})
    assert cfg.async_settle_fastpath_excluded_workspace_ids == frozenset({'ws-fp'})
    assert Settings(environment='test', async_settle_fastpath_overlap_workspaces='').async_settle_fastpath_overlap_workspace_ids == frozenset()


@pytest.mark.parametrize('pilots', ['', 'ws-a', 'ws-a,ws-fp', 'ws-fp,ws-both'])
@pytest.mark.parametrize('overlap', ['', 'ws-fp', 'ws-both', 'ws-a'])
@pytest.mark.parametrize('fastpath', ['', 'ws-fp', 'ws-fp,ws-both'])
def test_pilot_allows_leaves_fastpath_workspaces_out_unless_overlapping(pilots, overlap, fastpath):
    """Async settle takes no request the fast path takes (G15 section 4.5):
    async_settle_pilot_allows is the pilot set's answer (empty: every
    workspace), less the fast-path set's workspaces that the overlap list
    does not name; the fast-path pilot's switch does not enter it."""
    for enabled in (False, True):
        cfg = Settings(environment='test', async_settle_pilot_workspaces=pilots,
                       async_settle_fastpath_overlap_workspaces=overlap, fastpath_pilot_workspaces=fastpath,
                       fastpath_pilot_enabled=enabled)
        listed = {ws for ws in pilots.split(',') if ws}
        on_fastpath = {ws for ws in fastpath.split(',') if ws}
        overlapping = {ws for ws in overlap.split(',') if ws}
        for ws in ('ws-a', 'ws-fp', 'ws-both', 'ws-neither'):
            by_pilot = not listed or ws in listed
            excluded = ws in on_fastpath and ws not in overlapping
            assert cfg.async_settle_pilot_allows(ws) is (by_pilot and not excluded), (ws, pilots, overlap, fastpath)
        assert cfg.async_settle_fastpath_excluded_workspace_ids == on_fastpath - overlapping


def test_the_production_read_is_bounded_by_the_workspace_index():
    calls = []
    def execute(sql, **kwargs):
        calls.append((sql, kwargs))
        return []
    db = SimpleNamespace(snapshot=lambda: nullcontext(SimpleNamespace(execute_sql=execute)))
    assert pilot.workspace_outbox(db, pilot.PILOT, 10) == []
    assert 'FORCE_INDEX=tr_settle_outbox_workspace_status' in calls[0][0]
    assert calls[0][1]['params'] == dict(ws=pilot.PILOT, limit=11)
    assert all(kwargs['timeout'] == .2 and kwargs['retry'] is None for _, kwargs in calls)
    with pytest.raises(ValueError):
        pilot.workspace_outbox(db, 'other', 10)


@pytest.mark.parametrize('workspaces,expected', [
    ('45819281-0ce9-4811-a0cd-c660ab3a116d,162e441a-5d13-414f-92bd-7c6cd805faa3', True),
    (pilot.PILOT, False),
    ('162e441a-5d13-414f-92bd-7c6cd805faa3', False),
    (pilot.PILOT_WORKSPACES + ',unapproved', False),
    (','.join(reversed(pilot.PILOT_WORKSPACES.split(','))), False),
])
def test_serving_requires_exact_rendered_pilot_list(workspaces, expected):
    assert pilot.serving(bundle(TR_ASYNC_SETTLE_PILOT_WORKSPACES=workspaces)) is expected


@pytest.mark.parametrize('overlap,expected', [
    (pilot.FASTPATH_OVERLAP_WORKSPACES, True),
    (None, False),
    ('', False),
    (pilot.PILOT_WORKSPACES, False),
    ('162e441a-5d13-414f-92bd-7c6cd805faa3', False),
])
def test_serving_requires_the_operator_fastpath_overlap(overlap, expected):
    data = bundle(TR_ASYNC_SETTLE_FASTPATH_OVERLAP_WORKSPACES=overlap)
    if overlap is None:
        del data['serving'][0]['pins']['TR_ASYNC_SETTLE_FASTPATH_OVERLAP_WORKSPACES']
    assert pilot.serving(data) is expected


@pytest.mark.parametrize('damage', ['ids', 'revision', 'region', 'role', 'enabled', 'protection', 'cap', 'negotiate', 'no_enclave'])
def test_serving_refuses_an_incomplete_roster_or_a_wrong_pin(damage):
    data = bundle()
    assert pilot.serving(data)
    router, enclave = data['serving']
    if damage == 'ids':
        data['serving_instance_ids'].append('unreviewed')
    elif damage in {'revision', 'region'}:
        router[damage] = ''
    elif damage == 'role':
        router['role'] = 'other'
    elif damage == 'negotiate':
        enclave['pins']['TR_ASYNC_SETTLE_NEGOTIATE'] = 'off'
    elif damage == 'no_enclave':
        data.update(serving=[router], serving_instance_ids=['router'])
    else:
        name, value = {'enabled': ('ENABLED', 'false'), 'protection': ('PROTECTION', 'false'),
                       'cap': ('PILOT_CAP_MICRO', '1')}[damage]
        router['pins']['TR_ASYNC_SETTLE_' + name] = value
    assert not pilot.serving(data)


def test_overlap_constant_matches_the_rollout_pin():
    rollout = (Path(__file__).resolve().parents[1] / 'scripts/deploy/rollout.sh').read_text()
    assert f'"TR_ASYNC_SETTLE_FASTPATH_OVERLAP_WORKSPACES={pilot.FASTPATH_OVERLAP_WORKSPACES}"' in rollout


def test_post_flip_real_timings_rollback_and_missing_data(tmp_path):
    data = bundle()
    data.update(rollback=artifact(tmp_path, 'rollback.json', dict(status='PASS', states=[
        'admission_on', 'pending', 'admission_off', 'drained', 'protection_off'])),
        outbox=[dict(authorization_id='a', intent_kind='settle', workspace_id=pilot.PILOT,
            status='done', created_at=100, terminal_at=102, async_version=1)],
        handoff={'a.settle': dict(region='us-central1', handoff_us=3000)}, observed_peak_concurrency=4)
    result = pilot.post_flip(data)
    assert result['status'] == 'PASS'
    data['serving'][1]['pins']['TR_ASYNC_SETTLE_SHADOW'] = 'on'
    assert pilot.post_flip(data)['status'] == 'BLOCKED'
    data['serving'][1]['pins']['TR_ASYNC_SETTLE_SHADOW'] = 'off'
    assert result['regional_percentiles']['us-central1']['drain_us']['p99'] == 2000000
    data['outbox'][0]['terminal_at'] = None
    assert pilot.post_flip(data)['status'] == 'BLOCKED'


def test_cli_missing_evidence_fails_closed(tmp_path, monkeypatch, capsys):
    path = tmp_path / 'empty.json'
    path.write_text('{}')
    monkeypatch.setattr('sys.argv', ['pilot_enablement', 'post-flip', '--bundle', str(path)])
    with pytest.raises(SystemExit) as exc:
        pilot.main()
    assert exc.value.code == 1
    assert json.loads(capsys.readouterr().out)['status'] == 'BLOCKED'


def test_drain_and_key_clis(tmp_path, monkeypatch, capsys):
    source = tmp_path / 'arrivals.jsonl'
    source.write_text(json.dumps(dict(created_at=1, service_seconds=.1)))
    trials = tmp_path / 'trials.json'
    trials.write_text(json.dumps([trial()]))
    monkeypatch.setattr('sys.argv', ['drain_settings', str(source), '--trials', str(trials),
        '--start', '0', '--end', '10', '--bucket-seconds', '1', '--margin', '.5',
        '--backlog', '2', '--target-seconds', '10', '--rpc-room-seconds', '.5'])
    with pytest.raises(SystemExit) as exc:
        drain.main()
    assert exc.value.code == 0
    selected = json.loads(capsys.readouterr().out)
    assert len(selected['exports']) == 2
    path = tmp_path / 'key.pem'
    monkeypatch.setattr('sys.argv', ['ticket_keys', '--private-key-file', str(path),
        '--kid', 'kid', '--issuer', 'issuer', '--epoch', '1'])
    ticket_keys.main()
    assert json.loads(capsys.readouterr().out)['enclave_keyring']['kid'].startswith('issuer~')


def test_live_database_requires_explicit_target_and_never_initializes(monkeypatch):
    from google.cloud import spanner
    calls = []
    def client(*, project):
        calls.append(project)
        return SimpleNamespace(instance=lambda instance: SimpleNamespace(database=lambda database: (instance, database)))
    monkeypatch.setattr(spanner, 'Client', client)
    assert pilot.live_database('p', 'i', 'd') == ('i', 'd')
    with pytest.raises(ValueError):
        pilot.live_database('', 'i', 'd')
    assert calls == ['p']
