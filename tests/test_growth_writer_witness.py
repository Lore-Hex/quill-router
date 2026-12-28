import copy
import datetime as dt
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.axiom_growth import provision, source_parity
from scripts.axiom_growth.writer_witness import Reference, collection, projection_index

NOW = dt.datetime(2026, 11, 29, tzinfo=dt.UTC)
STAMP = NOW.isoformat()
STATE = {'watermark': STAMP, 'gateway_watermark': STAMP, 'billing_directory_read_at': STAMP,
         'hashes': {'ab' * 32: '01' * 32, 'bc' * 32: '02' * 32}}


def ready():
    def source(*args, **kwargs):
        return [{'private': 'not-in-the-receipt'}]

    r = Reference(SimpleNamespace(events=source, usage=source, gateway_audits=source, billing_owners=source,
                                  ingest=lambda rows: None, save=lambda *args, now=None, replanned=False: '2'))
    r.events(NOW, NOW)[0]['private'] = 'annotation'
    r.usage(NOW, NOW, bucket=(1, 2))
    r.billing_owners()
    r.gateway_audits(NOW, NOW)
    r.ingest([{'event': 'test', 'private': 'never-log-this'}])
    r.save('state.json.gz', STATE, '1')
    r.ingest([{'event': 'growth.sync_completed', '_time': STAMP, 'changed_rows': 1, 'observed_through': STAMP,
               'gateway_status': 'current', 'billing_owner_status': 'current'}])
    return r


def test_full_reference_binds_input_before_mutation_and_discloses_only_counts_and_hashes():
    receipt = ready().receipt('1', STATE)
    assert receipt['sources'][0]['sha256'] == collection([{'private': 'not-in-the-receipt'}])['sha256']
    assert receipt['sources'][1]['bucket'] == [1, 2]
    assert receipt['retained'] == projection_index(dict(reversed(STATE['hashes'].items())))
    assert receipt['delivery'] == collection([{'event': 'test', 'private': 'never-log-this'}])
    assert 'private' not in json.dumps(receipt) and 'never-log-this' not in json.dumps(receipt)
    assert collection([{}, {}]) != collection([{}])
    assert collection([{}, {'a': 1}]) == collection([{'a': 1}, {}])
    other = copy.deepcopy(STATE['hashes'])
    other['ab' * 32], other['bc' * 32] = other['bc' * 32], other['ab' * 32]
    assert projection_index(other) != receipt['retained']


@pytest.mark.parametrize('failure', ['commit', 'ack', 'source', 'stale', 'count', 'invalid'])
def test_no_qualification_from_partial_cycle(failure):
    ref = ready()
    if failure == 'commit':
        ref.committed = '1'
    elif failure == 'ack':
        ref.ack = None
    elif failure == 'source':
        ref.reads.pop()
    elif failure == 'stale':
        ref.ack['billing_owner_status'] = 'stale'
    elif failure == 'count':
        ref.ack['changed_rows'] = 0
    else:
        ref.invalid = True
    with pytest.raises(ValueError, match='incomplete'):
        ref.receipt('1', STATE)


def test_sink_failure_never_records_success():
    def fail(rows):
        raise RuntimeError('not accepted')

    ref = Reference(SimpleNamespace(ingest=fail))
    with pytest.raises(RuntimeError):
        ref.ingest([{'event': 'growth.sync_completed'}])
    assert not ref.ack and not ref.delivered


def test_separate_source_reader_rejects_equal_counts_but_changed_content():
    receipt = ready().receipt('1', STATE)
    independent = ready().source
    assert source_parity.compare(receipt, independent, NOW)['source_match']
    independent.billing_owners = lambda: [{'private': 'changed'}]
    result = source_parity.compare(receipt, independent, NOW)
    assert not result['source_match'] and not result['full_writer_parity']
    assert result['differences'] == [{'source': 'billing_owners', 'reference_rows': 1, 'independent_rows': 1}]


def test_replay_rejects_invalid_bounds_before_any_source_call():
    receipt = ready().receipt('1', STATE)
    receipt['sources'][2]['source'] = 'save'
    with pytest.raises(ValueError, match='coverage'):
        source_parity.compare(receipt, object(), NOW)
    receipt = ready().receipt('1', STATE)
    receipt['sources'][-1]['start'] = '2025-01-01T00:00:00Z'
    with pytest.raises(ValueError, match='unbounded'):
        source_parity.compare(receipt, object(), NOW)
    with pytest.raises(ValueError, match='stale'):
        source_parity.compare(receipt, object(), NOW + dt.timedelta(hours=1))


def test_candidate_never_reuses_marketing_writer_credential(monkeypatch):
    monkeypatch.setenv('GROWTH_AXIOM_TOKEN', 'not-allowed')
    with pytest.raises(ValueError, match='writer credential'):
        source_parity.SourceOnly()
    reader = object.__new__(source_parity.SourceOnly)
    for op in ('ingest', 'save', 'load', 'write_wire', 'read_wire'):
        with pytest.raises(PermissionError):
            getattr(reader, op)('anything')


def test_source_token_only_queries_one_dataset_and_revokes_on_failed_secret_write(monkeypatch):
    calls = []

    def api(method, url, body=None):
        calls.append((method, url, body))
        return {'id': 'temporary', 'token': 'test-only'}

    def failed(*args):
        raise RuntimeError('not stored')

    monkeypatch.setattr(provision, 'api', api)
    monkeypatch.setattr(provision, 'new_secret', failed)
    with pytest.raises(RuntimeError):
        provision.provision_parity_source()
    body = calls[0][2]
    assert body['datasetCapabilities'] == {'trusted-router-logs': {'query': ['read']}}
    assert body['orgCapabilities'] == {}
    assert dt.timedelta(hours=47) < dt.datetime.fromisoformat(body['expiresAt']) - dt.datetime.now(dt.UTC) <= dt.timedelta(hours=48)
    assert calls[1] == ('DELETE', '/v2/tokens/temporary', None)


def test_independent_identity_cannot_write_to_production_or_read_the_live_token():
    root = Path(__file__).resolve().parents[1]
    tf = (root / 'ops/growth-source-replay/main.tf').read_text()
    assert 'trustedrouter-growth-axiom-token' not in tf
    assert 'roles/storage.' not in tf and 'roles/spanner.' not in tf and 'google_project_iam' not in tf
    assert 'roles/logging.viewAccessor' in tf and 'bucket   = "tr-growth-source"' in tf
    assert 'paused    = !var.enable_schedule' in tf
    alerts = (root / 'infra/secret_reader_alert.tf').read_text()
    exceptions = [line for line in alerts.splitlines() if 'tr-growth-parity-source@' in line]
    assert len(exceptions) == 1 and 'NOT (protoPayload.authenticationInfo.principalEmail=' in exceptions[0]
    assert '/secrets/(trustedrouter-growth-parity-source|trustedrouter-growth-clickhouse-password)/versions/[^/]+$' in exceptions[0]
