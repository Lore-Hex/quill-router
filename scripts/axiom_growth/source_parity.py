"""Read the reference's bounded windows directly from upstream. Never ingest or update a live cursor."""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os

import google.auth
import httpx

from scripts.axiom_growth import model, partition_store, runtime, writer_witness


class SourceOnly(runtime.Sources):
    def __init__(self):
        if os.environ.get('GROWTH_AXIOM_TOKEN'):
            raise ValueError('marketing writer credential present')
        self.http = httpx.Client(timeout=60, follow_redirects=False)
        self.credentials, _ = google.auth.default(scopes=['https://www.googleapis.com/auth/cloud-platform'])
        self.project = 'quill-cloud-proxy'
        self.headers = {'Authorization': 'Bearer ' + os.environ['GROWTH_PARITY_SOURCE_TOKEN']}
        self.edge = 'https://' + model.EDGE_REGION

    def forbidden(self, *args, **kwargs):
        raise PermissionError('independent source transport cannot write')

    ingest = save = load = write_wire = read_wire = forbidden


def compare(ref, io, now):
    calls = ref['sources']
    names = {'events', 'usage', 'billing_owners', 'gateway_audits'}
    if (ref.get('event') != 'growth.writer_reference_v1' or not 4 <= len(calls) <= 64
            or {r['source'] for r in calls} != names):
        raise ValueError('missing source coverage')
    cycle = model.date(ref['cycle_at'])
    if not dt.timedelta(0) <= now - cycle <= dt.timedelta(minutes=15):
        raise ValueError('stale or future reference')
    planned = []
    counts = {k: 0 for k in names}
    for r in calls:
        name = r['source']
        counts[name] += 1
        if not partition_store.ID.fullmatch(r['sha256']) or type(r['rows']) is not int or r['rows'] < 0:
            raise ValueError('invalid source digest')
        args, kwargs = (), {}
        if name != 'billing_owners':
            lo, hi = model.date(r['start']), model.date(r['end'])
            max_span = dt.timedelta(days=33 if name == 'usage' else 3)
            if (hi < lo or hi-lo > max_span or lo < cycle-dt.timedelta(days=33)
                    or hi > (cycle + dt.timedelta(days=1) if name == 'usage' else cycle)):
                raise ValueError('unbounded source window')
            args = (lo, hi)
        if name == 'usage':
            low, high = r['bucket']
            if not (type(low) is type(high) is int and 0 <= low < high <= 65536):
                raise ValueError('invalid usage bucket')
            kwargs = {'bucket': (low, high)}
        planned.append((name, args, kwargs, r))
    if any(counts[n] != 1 for n in names - {'gateway_audits'}) or counts['gateway_audits'] > runtime.MAX_GATEWAY_WINDOWS:
        raise ValueError('source request budget exceeded')
    differences = []
    for name, args, kwargs, r in planned:
        actual = writer_witness.collection(getattr(io, name)(*args, **kwargs))
        if actual != {'rows': r['rows'], 'sha256': r['sha256']}:
            differences.append({'source': name, 'reference_rows': r['rows'], 'independent_rows': actual['rows']})
    return {'event': 'growth.independent_source_compared', 'committed_generation': ref['committed_generation'],
            'compared_calls': len(calls), 'differences': differences,
            'source_match': not differences, 'full_writer_parity': False}


def latest(io, now):
    view = 'projects/quill-cloud-proxy/locations/global/buckets/tr-growth-source/views/_AllLogs'
    query = ('resource.type="cloud_run_job" AND resource.labels.job_name="trusted-router-growth-sync" '
             'AND jsonPayload.event="growth.writer_reference_v1" AND timestamp>="'
             + (now-dt.timedelta(minutes=15)).isoformat() + '"')
    result = io.google('POST', 'https://logging.googleapis.com/v2/entries:list', json={
        'resourceNames': [view], 'filter': query, 'pageSize': 5, 'orderBy': 'timestamp desc'}).json()
    if not result.get('entries'):
        raise ValueError('no fresh committed writer reference')
    return result['entries'][0]['jsonPayload']


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--reference', help='base64-encoded hash-only reference for an operator smoke')
    args = p.parse_args()
    if args.reference and len(args.reference) > 48000:
        raise ValueError('oversized reference')
    io = SourceOnly()
    try:
        now = dt.datetime.now(dt.UTC)
        ref = json.loads(base64.b64decode(args.reference, validate=True)) if args.reference else latest(io, now)
        result = compare(ref, io, now)
        print(json.dumps(result), flush=True)
        return 0 if result['source_match'] else 2
    finally:
        io.http.close()


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(json.dumps({'event': 'growth.independent_source_failed', 'error_type': type(exc).__name__}), flush=True)
        raise SystemExit(1) from None
