"""Check overlapping component and independently delivered full-writer evidence. No writes."""
import argparse
import datetime as dt
import json
import re
from collections import defaultdict

from scripts.axiom_growth import partition_soak as part

TRIAL = 'trusted-router-growth-writer-trial'
TRIGGER = 'tr-growth-parity-trigger@quill-cloud-proxy.iam.gserviceaccount.com'
OK = 'growth.independent_writer_verified'
FAIL = 'growth.independent_writer_failed'


def writer_audit(start, now, digest, executions, logs):
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', digest) or start.minute % 5 != 4 or start.second or start.microsecond or start > now:
        raise ValueError('expected digest and first scheduled :04 + five-minute slot')
    slots, records = defaultdict(list), defaultdict(list)
    for ex in executions:
        meta = ex['metadata']
        if meta['annotations'].get('run.googleapis.com/creator') == TRIGGER:
            elapsed = part.date(meta['creationTimestamp']) - start
            slots[elapsed // part.STEP].append(ex)
    for log in logs:
        records[log.get('labels', {}).get('run.googleapis.com/execution_name')].append(log)
    previous = seed = mark = None
    good, failures = 0, []
    for i in range(145):
        slot = start + i*part.STEP
        if now < slot + dt.timedelta(minutes=6):
            break
        reason = 'missing or duplicate scheduled execution'
        if len(slots[i]) == 1:
            ex = slots[i][0]
            found = records[ex['metadata']['name']]
            success = [r['jsonPayload'] for r in found if r.get('jsonPayload', {}).get('event') == OK]
            status = ex['status']
            if not ex['spec']['template']['spec']['containers'][0]['image'].endswith('@'+digest):
                reason = 'image changed'
            elif (status.get('succeededCount') != 1 or status.get('failedCount', 0) or not status.get('completionTime')
                  or any(r.get('severity') in ('ERROR', 'CRITICAL', 'ALERT', 'EMERGENCY') or
                         r.get('jsonPayload', {}).get('event') == FAIL for r in found)):
                reason = 'scheduled verification failed'
            elif len(success) != 1 or success[0].get('full_writer_parity') is not True:
                reason = 'expected exactly one fresh full-writer receipt'
            else:
                p = success[0]
                cut = part.date(p['acquisition_through'])
                source, committed = int(p['source_generation']), int(p['committed_generation'])
                if (not 0 < source < committed or (previous is not None and source != previous)
                        or (seed is not None and p['seed_generation'] != seed)
                        or (mark is not None and cut <= mark)):
                    reason = 'broken generation chain, seed or watermark'
                elif (not 0 <= p['source_lag_seconds'] <= 900 or not 0 <= (
                        part.date(status['completionTime'])-cut).total_seconds() <= 900
                      or p['retained_rows'] <= 0 or not 0 <= p['delivered_rows'] <= p['retained_rows']
                      or not 0 <= (cut-part.date(p['gateway_through'])).total_seconds() <= 900
                      or abs((cut-part.date(p['billing_read_at'])).total_seconds()) > 900):
                    reason = 'stale or incomplete writer evidence'
                else:
                    previous, seed, mark, reason = committed, p['seed_generation'], cut, None
        if reason:
            failures.append({'slot': slot.isoformat(), 'reason': reason})
        else:
            good += 1
    return {'verified_slots': good, 'required_slots': 145, 'failures': failures,
            'full_writer_soak_passed': good == 145 and not failures}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--writer-start', type=part.date, required=True)
    p.add_argument('--component-digest', required=True)
    p.add_argument('--writer-digest', required=True)
    args = p.parse_args()
    now, start = dt.datetime.now(dt.UTC), args.writer_start
    first = start - dt.timedelta(minutes=2)
    stop = first + dt.timedelta(hours=12, minutes=11)
    comps = part.evidence(part.JOB, first, stop, ('growth.partition_shadow_verified', 'growth.partition_shadow_failed'))
    # The component runs two minutes earlier. Check the extra ending slot so
    # the *intersection* covers twelve complete hours, rather than 11h58m.
    a = part.audit(first, now, args.component_digest, *comps, hours=12)
    b = (part.audit(first+part.STEP, now, args.component_digest, *comps, hours=12)
         if now >= first+part.STEP else {'component_soak_passed': False, 'failures': []})
    trial = writer_audit(start, now, args.writer_digest, *part.evidence(TRIAL, start, stop, (OK, FAIL)))
    ready = a['component_soak_passed'] and b['component_soak_passed'] and trial['full_writer_soak_passed']
    print(json.dumps({'component': a, 'component_end_coverage': b, 'writer': trial,
                      'overlapping_12h_passed': ready, 'writer_switch_performed': False}))
    return 0 if ready else 1 if any(r['failures'] for r in (a, b, trial)) else 2


if __name__ == '__main__':
    raise SystemExit(main())
