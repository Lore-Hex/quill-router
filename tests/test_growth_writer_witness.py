import copy
import datetime as dt
import json
from types import SimpleNamespace

import pytest

from scripts.axiom_growth.writer_witness import Reference, collection, projection_index

NOW = dt.datetime(2026, 11, 29, tzinfo=dt.UTC)
STAMP = NOW.isoformat()
STATE = {'watermark': STAMP, 'gateway_watermark': STAMP, 'billing_directory_read_at': STAMP,
         'hashes': {'ab' * 32: '01' * 32, 'bc' * 32: '02' * 32}}


def ready():
    def source(*args, **kwargs):
        return [{'private': 'not-in-the-receipt'}]

    r = Reference(SimpleNamespace(events=source, usage=source, gateway_audits=source, billing_owners=source,
                                  ingest=lambda rows: None, save=lambda *args: '2'))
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
