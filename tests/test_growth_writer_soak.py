import datetime as dt

from scripts.axiom_growth import writer_soak as w

START = w.part.date('2026-11-29T01:04:00Z')
IMAGE = 'sha256:' + 'a'*64


def fixture():
    ex, logs = [], []
    for i in range(145):
        t = (START+i*w.part.STEP).isoformat()
        ex.append({'metadata': {'name': str(i), 'creationTimestamp': t,
                   'annotations': {'run.googleapis.com/creator': w.TRIGGER}},
                   'status': {'succeededCount': 1, 'completionTime': t},
                   'spec': {'template': {'spec': {'containers': [{'image': 'img@'+IMAGE}]}}}})
        logs.append({'labels': {'run.googleapis.com/execution_name': str(i)}, 'jsonPayload': {
            'event': w.OK, 'full_writer_parity': True, 'retained_rows': 12, 'delivered_rows': 0,
            'source_generation': str(i+1), 'committed_generation': str(i+2), 'source_lag_seconds': 0,
            'seed_generation': '1', 'acquisition_through': t, 'gateway_through': t, 'billing_read_at': t}})
    return ex, logs


def test_only_a_complete_independent_chained_schedule_passes():
    ex, logs = fixture()
    t = START + dt.timedelta(hours=12, minutes=6)
    assert w.writer_audit(START, t, IMAGE, ex, logs)['full_writer_soak_passed']
    assert w.writer_audit(START, t-w.part.STEP, IMAGE, ex, logs)['verified_slots'] == 144
    logs[72]['jsonPayload']['source_generation'] = '1'
    assert not w.writer_audit(START, t, IMAGE, ex, logs)['full_writer_soak_passed']
    ex, logs = fixture()
    logs[40]['jsonPayload']['full_writer_parity'] = False
    ex[1]['metadata']['annotations']['run.googleapis.com/creator'] = 'manual'
    logs[90]['jsonPayload']['seed_generation'] = 'different'
    slots = w.writer_audit(START, t, IMAGE, ex, logs)['failures']
    assert {'missing or duplicate scheduled execution', 'broken generation chain, seed or watermark',
            'expected exactly one fresh full-writer receipt'} <= {r['reason'] for r in slots}
