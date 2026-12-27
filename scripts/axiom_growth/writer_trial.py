"""Isolated partitioned-writer trial. No access to the live lock, checkpoint or marketing sink.

Bootstrap from a *single immutable*, explicitly staged seed. Publish a new
trial manifest only after all candidate source, state and delivery checks.
"""
import datetime as dt
import json
import os
import re
import time
from collections import OrderedDict

from scripts.axiom_growth import checkpoint_index, model, runtime, writer_replay
from scripts.axiom_growth import partition_store as ps
from scripts.axiom_growth.partition_shadow import ShadowObjects
from scripts.axiom_growth.source_parity import SourceOnly
from scripts.axiom_growth.writer_seed import inventory

BUCKET = 'quill-cloud-proxy-growth-writer-parity'
PREFIX = 'trial-v1/'
SEED_BATCH = 2048


class NoNextCut(Exception):
    """The primary has not published the next exact generation in the log view yet."""


class PrivateData(ShadowObjects):
    def __init__(self, io):
        super().__init__(io.http, io.credentials, BUCKET, PREFIX)
        self.pages = OrderedDict()
        self.page_bytes = 0

    def remember(self, ref, body):
        if ps.digest(body) != ref:
            raise ValueError('private page checksum differs')
        if ref in self.pages:
            self.pages.move_to_end(ref)
            return
        self.pages[ref] = body
        self.page_bytes += len(body)
        while self.page_bytes > 32*1024*1024 or len(self.pages) > 8192:
            self.page_bytes -= len(self.pages.popitem(last=False)[1])

    def get(self, ref):
        if ref not in self.pages:
            self.remember(ref, super().get(ref))
        self.pages.move_to_end(ref)
        return self.pages[ref]

    def put(self, ref, blob):
        if ref in self.pages and self.pages[ref] == blob:
            return
        super().put(ref, blob)
        self.remember(ref, blob)

    def get_wire(self, ref):
        if not ps.ID.fullmatch(ref):
            raise ValueError('invalid trial blob')
        _, data = self.read_version(self.prefix + 'wire/' + ref, runtime.MAX_COMPRESSED_BYTES)
        if data is None or ps.digest(data) != ref:
            raise ValueError('missing or corrupt immutable trial data')
        return data

    def put_wire(self, data):
        if len(data) > runtime.MAX_COMPRESSED_BYTES:
            raise ValueError('oversized trial blob')
        ref = ps.digest(data)
        status, _ = self.write('wire/' + ref, '0', data)
        if status != 200 and not (status == 412 and self.get_wire(ref) == data):
            raise ValueError('immutable trial write failed')
        return ref

    def manifest(self):
        gen, blob = self.read_version(self.prefix+'manifest', 65536)
        return gen, json.loads(blob) if blob else {}

    def publish(self, gen, manifest):
        status, _ = self.write('manifest', gen, json.dumps(manifest, separators=(',', ':')).encode())
        if status != 200:
            raise ValueError('trial manifest generation conflict')

    def seed(self, generation):
        if not re.fullmatch('[1-9][0-9]{9,19}', generation):
            raise ValueError('invalid original seed generation')
        version, data = self.read_version('seed/' + generation + '.json.gz', runtime.MAX_COMPRESSED_BYTES)
        if data is None:
            raise ValueError('immutable private seed is not staged')
        return version, data


class Destination:
    """Write exact JSON bodies to isolated immutable objects; reread after outbox ACK."""
    def __init__(self, objects):
        self.store = objects
        self.refs = []

    def send(self, rows):
        for _, wire in runtime.ingest_payloads(rows):
            self.refs.append(self.store.put_wire(wire))

    def read(self):
        for ref in self.refs:
            yield from json.loads(self.store.get_wire(ref))


def next_cut(io, previous, now):
    if not re.fullmatch('[1-9][0-9]{9,19}', previous):
        raise ValueError('invalid generation')
    view = 'projects/quill-cloud-proxy/locations/global/buckets/tr-growth-source/views/_AllLogs'
    query = ('resource.type="cloud_run_job" AND resource.labels.job_name="trusted-router-growth-sync" '
             'AND jsonPayload.event="growth.writer_reference_v1" AND jsonPayload.source_generation="'
             + previous + '" AND timestamp>="' + (now-dt.timedelta(hours=48)).isoformat() + '"')
    reply = io.google('POST', 'https://logging.googleapis.com/v2/entries:list', json={
        'resourceNames': [view], 'filter': query, 'pageSize': 2, 'orderBy': 'timestamp asc'}).json()
    entries = reply.get('entries', [])
    if not entries and not reply.get('nextPageToken'):
        raise NoNextCut
    if len(entries) != 1 or reply.get('nextPageToken'):
        raise ValueError('ambiguous next primary generation')
    return entries[0]['jsonPayload']


def next_step(store, io, seed, now, *, frozen=None):
    version, meta = store.manifest()
    if meta:
        if meta['schema'] != 1 or meta['seed'] != seed:
            raise ValueError('trial lineage changed')
        if now >= model.date(meta['expires']):
            raise ValueError('private trial horizon exceeded')
    branch = writer_replay.PrivateFork(store, store.get_wire(meta['root']) if meta.get('root') else None)
    if meta.get('phase') != 'active':
        if frozen is None or not frozen:
            frozen_version, data = store.seed(seed)
            state = checkpoint_index.expand(runtime.unpack_checkpoint(data))
            basis = inventory(state)
            if frozen is not None:
                frozen.update(version=frozen_version, state=state, basis=basis)
        else:
            frozen_version, state, basis = frozen['version'], frozen['state'], frozen['basis']
        if meta and frozen_version != meta['frozen_version']:
            raise ValueError('immutable bootstrap object changed')
        age = now-model.date(state['watermark'])
        if not dt.timedelta(0) <= age <= dt.timedelta(hours=36):
            raise ValueError('bootstrap exceeds private trial replay horizon')
        if not basis['seed_ids_covered']:
            return {'event': 'growth.trial_seed_blocked', **basis}
        old = meta.get('next', 0)
        events, usage = state['events'], state['daily']
        last = min(old + SEED_BATCH, len(events) + len(usage))
        raw = {'events': events[old:last], 'daily': usage[max(0, old-len(events)):max(0, last-len(events))]}
        end = model.date(state['watermark'])
        writer_replay.update_inputs(branch, {'events': [], 'daily': []}, raw, end)
        meta = {'schema': 1, 'phase': 'seed', 'seed': seed, 'frozen_version': frozen_version, 'next': last,
                'expires': (end + dt.timedelta(hours=36)).isoformat(), 'root': store.put_wire(branch.root)}
        if last == len(events)+len(usage):
            if state.get('billing_owner_status') != 'current' or state.get('gateway_watermark') != state['watermark']:
                raise ValueError('seed does not have both current collectors')
            _, hashes, gateway = writer_replay.render(branch, state, end, end, state['billing_owners'], [], seed=True)
            if hashes != state['hashes']:
                raise ValueError('bootstrap projected bodies differ')
            state.update(gateway, hashes=hashes)
            physical = checkpoint_index.compact_rows(runtime.checkpoint_facts(state))
            meta.update(phase='active', generation=seed, control=store.put_wire(runtime.pack_checkpoint(physical)[0]))
        store.publish(version, meta)
        return {'event': 'growth.trial_bootstrap', 'phase': meta['phase'], 'seed_rows': last,
                'total_rows': len(events)+len(usage), 'full_writer_parity': False}
    ref = next_cut(io, meta['generation'], now)
    if ref['source_generation'] != meta['generation'] or int(ref['committed_generation']) <= int(meta['generation']):
        raise ValueError('non-advancing writer reference')
    control = checkpoint_index.expand(runtime.unpack_checkpoint(store.get_wire(meta['control'])))
    dest = Destination(store)
    cut_at = model.date(ref['cycle_at'])
    after, hashes, gateway, receipt = writer_replay.run_cut(branch, control, control['hashes'], control, io,
                                                           cut_at, ref, dest.send, dest.read)
    after.update(gateway, hashes=hashes)
    physical = checkpoint_index.compact_rows(runtime.checkpoint_facts(after))
    meta.update(generation=ref['committed_generation'], root=store.put_wire(branch.root),
                control=store.put_wire(runtime.pack_checkpoint(physical)[0]))
    store.publish(version, meta)
    lag = (now - model.date(ref['acquisition_through'])).total_seconds()
    return {'event': 'growth.independent_writer_verified', **receipt, 'seed_generation': seed,
            'source_generation': ref['source_generation'],
            'committed_generation': meta['generation'], 'acquisition_through': ref['acquisition_through'],
            'gateway_through': ref['gateway_through'], 'billing_read_at': ref['billing_read_at'],
            'source_lag_seconds': round(lag), 'full_writer_parity': 0 <= lag <= 900}


def catch_up(store, io, seed, *, emit, clock=time.monotonic, utcnow=lambda: dt.datetime.now(dt.UTC)):
    # The next scheduled run begins after 300 seconds, and of two at the same cut one
    # fails: another step begins only if one as long as the longest still ends before.
    begun = last = clock()
    longest, frozen = 0, {}
    for _ in range(12):
        try:
            result = next_step(store, io, seed, utcnow(), frozen=frozen)
        except NoNextCut:
            emit({'event': 'growth.trial_awaiting_reference', 'full_writer_parity': False})
            break
        emit(result)
        if result['event'] == 'growth.trial_seed_blocked':
            return 2
        now = clock()
        longest, last = max(longest, now - last), now
        if now - begun + longest > 240 or result.get('full_writer_parity'):
            break
    return 0


def main():
    io = SourceOnly()
    try:
        return catch_up(PrivateData(io), io, os.environ['GROWTH_SEED_GENERATION'],
                        emit=lambda result: print(json.dumps(result), flush=True))
    finally:
        io.http.close()


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception as exc:
        # Only fixed local reasons leave the private boundary; never log a
        # generic exception message containing an upstream response or row.
        stages = {'bootstrap projected bodies differ': 'bootstrap_output',
                  'independent source cut or cursor differs': 'source_or_cursor',
                  'independent full control differs from committed writer': 'control_output',
                  'complete retained projections differ': 'candidate_retained',
                  'complete candidate revisions differ': 'candidate_revisions',
                  'candidate gateway state differs': 'candidate_gateway',
                  'isolated destination readback differs': 'destination_readback',
                  'ambiguous next primary generation': 'ambiguous_reference',
                  'trial manifest generation conflict': 'manifest_cas'}
        print(json.dumps({'event': 'growth.independent_writer_failed', 'stage': stages.get(str(exc), 'unclassified'),
                          'error_type': type(exc).__name__}), flush=True)
        raise SystemExit(1) from None
