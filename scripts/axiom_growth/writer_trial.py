"""Isolated partitioned-writer trial. No access to the live lock, checkpoint or marketing sink.

Bootstrap from a *single immutable*, explicitly staged seed. Publish a new
trial manifest only after all candidate source, state and delivery checks.
"""
import copy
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
# One trial stops 36 hours after its seed watermark, well before the bucket
# deletes objects at age two days (ops/growth-source-replay/trial.tf).
TRIAL_HORIZON = dt.timedelta(hours=36)
# Single place for how long one catch-up run may take. Kept under the 300-second
# schedule interval so runs do not collide on manifest CAS, and under both the
# 540-second job timeout (ops/growth-source-replay/trial.tf) and the export's
# 600-second lease (runtime.LEASE), while allowing two 2-minute steps per run.
RUN_SECONDS = 280
_GEN = re.compile(r'[1-9][0-9]{9,19}\Z')
_LOG_VIEW = 'projects/quill-cloud-proxy/locations/global/buckets/tr-growth-source/views/_AllLogs'
# How long the log view may take to show a reference that was written before
# another one it shows already.
LOG_DELAY = dt.timedelta(minutes=15)
# How many pages one search of the log view may read. A page without an entry can
# still name a next one: the view has then not looked through everything yet.
MAX_LOG_PAGES = 10


class NoNextCut(Exception):
    """The primary has not published the next exact generation in the log view yet."""

    def __init__(self, observed=None):
        super().__init__()
        self.observed = observed


class IncompleteSearch(NoNextCut):
    """The log view had more to look through than one search reads: neither found nor absent."""


class BrokenGenerationChain(ValueError):
    """An unreferenced primary commit (such as a capacity replan) moved past this generation."""

    def __init__(self, expected, observed):
        super().__init__('primary generation chain broken')
        self.expected = expected
        self.observed = observed


def step_reader(io):
    """Give each trial step its own gateway deadline and page counter."""
    if isinstance(io, runtime.Sources):
        reader = copy.copy(io)
        reader.__dict__.pop('gateway_deadline', None)
        reader.__dict__.pop('gateway_pages', None)
        return reader
    return io


def seed_prefix(seed):
    if not _GEN.fullmatch(seed):
        raise ValueError('invalid original seed generation')
    return PREFIX + seed + '/'


class PrivateData(ShadowObjects):
    def __init__(self, io, seed):
        super().__init__(io.http, io.credentials, BUCKET, seed_prefix(seed))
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
        gen, blob = self.read_version(self.prefix + 'manifest', 65536)
        return gen, json.loads(blob) if blob else {}

    def publish(self, gen, manifest):
        status, _ = self.write('manifest', gen, json.dumps(manifest, separators=(',', ':')).encode())
        if status != 200:
            raise ValueError('trial manifest generation conflict')

    def seed(self, generation):
        if not _GEN.fullmatch(generation):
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


def _log_base(now):
    since = (now - dt.timedelta(hours=48)).isoformat()
    return ('resource.type="cloud_run_job" AND resource.labels.job_name="trusted-router-growth-sync" '
            'AND jsonPayload.event="growth.writer_reference_v1" AND timestamp>="' + since + '"')


def _references(io, query, order, enough):
    """The first references of a search: `enough` of them, or all that there are."""
    body = {'resourceNames': [_LOG_VIEW], 'filter': query, 'pageSize': enough, 'orderBy': order}
    found = []
    for _ in range(MAX_LOG_PAGES):
        reply = io.google('POST', 'https://logging.googleapis.com/v2/entries:list', json=body).json()
        found += [entry['jsonPayload'] for entry in reply.get('entries', [])]
        if len(found) >= enough or not reply.get('nextPageToken'):
            return found
        body = {**body, 'pageToken': reply['nextPageToken']}
    raise IncompleteSearch


def find_cut(io, previous, now):
    if not _GEN.fullmatch(previous):
        raise ValueError('invalid generation')
    query = _log_base(now) + ' AND jsonPayload.source_generation="' + previous + '"'
    found = _references(io, query, 'timestamp asc', 2)
    if len(found) > 1:
        raise ValueError('ambiguous next primary generation')
    return found[0] if found else None


def next_cut(io, previous, now):
    ref = find_cut(io, previous, now)
    if ref is not None:
        return ref
    # A capacity replan or other unreferenced commit moves the primary to a
    # higher generation. Report any visible later reference so the caller can
    # time the grace period from first visibility instead of event timestamp.
    newer = _references(io, _log_base(now), 'timestamp desc', 1)
    if newer:
        source = str(newer[0].get('source_generation', ''))
        if not _GEN.fullmatch(source):
            raise ValueError('invalid generation')
        if int(source) > int(previous):
            raise NoNextCut(source)
    raise NoNextCut


def next_step(store, io, seed, utcnow, *, frozen=None):
    def expired(meta):
        return utcnow() >= model.date(meta['expires'])

    def publish(version, meta):
        # A step may begin before the end of the trial and be done after it.
        if expired(meta):
            raise ValueError('private trial horizon exceeded')
        store.publish(version, meta)

    version, meta = store.manifest()
    now = utcnow()
    if meta:
        if meta['schema'] != 1 or meta['seed'] != seed:
            raise ValueError('trial lineage changed')
        if meta.get('phase') == 'failed':
            if meta.get('reason') == 'generation_chain_broken':
                raise BrokenGenerationChain(meta.get('generation', ''), meta.get('observed_source_generation', ''))
            raise ValueError('trial already failed')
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
        age = now - model.date(state['watermark'])
        if not dt.timedelta(0) <= age < TRIAL_HORIZON:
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
                'expires': (end + TRIAL_HORIZON).isoformat(), 'root': store.put_wire(branch.root)}
        if last == len(events)+len(usage):
            if state.get('billing_owner_status') != 'current' or state.get('gateway_watermark') != state['watermark']:
                raise ValueError('seed does not have both current collectors')
            _, hashes, gateway = writer_replay.render(branch, state, end, end, state['billing_owners'], [], seed=True)
            if hashes != state['hashes']:
                raise ValueError('bootstrap projected bodies differ')
            state.update(gateway, hashes=hashes)
            physical = checkpoint_index.compact_rows(runtime.checkpoint_facts(state))
            meta.update(phase='active', generation=seed, control=store.put_wire(runtime.pack_checkpoint(physical)[0]))
        publish(version, meta)
        return {'event': 'growth.trial_bootstrap', 'phase': meta['phase'], 'seed_rows': last,
                'total_rows': len(events)+len(usage), 'full_writer_parity': False}
    reader = step_reader(io)
    # Sample before the lookup so a slow query cannot overcount LOG_DELAY.
    checked_at = utcnow()
    try:
        ref = next_cut(reader, meta['generation'], checked_at)
    except NoNextCut as waiting:
        if waiting.observed is None:
            raise
        seen_at = meta.get('later_reference_seen_at')
        if not seen_at:
            # Record first sight after the lookup returned.
            meta.update(later_reference_seen_at=utcnow().isoformat(),
                        observed_source_generation=waiting.observed)
            publish(version, meta)
            raise
        if checked_at - model.date(seen_at) < LOG_DELAY:
            raise
        # Ask for the expected generation once more after seeing the later one.
        ref = find_cut(reader, meta['generation'], checked_at)
        if ref is None:
            meta.update(phase='failed', passed=False, reason='generation_chain_broken',
                        observed_source_generation=waiting.observed)
            publish(version, meta)
            raise BrokenGenerationChain(meta['generation'], waiting.observed) from None
    if ref['source_generation'] != meta['generation'] or int(ref['committed_generation']) <= int(meta['generation']):
        raise ValueError('non-advancing writer reference')
    control = checkpoint_index.expand(runtime.unpack_checkpoint(store.get_wire(meta['control'])))
    dest = Destination(store)
    cut_at = model.date(ref['cycle_at'])
    after, hashes, gateway, receipt = writer_replay.run_cut(branch, control, control['hashes'], control, reader,
                                                           cut_at, ref, dest.send, dest.read)
    after.update(gateway, hashes=hashes)
    physical = checkpoint_index.compact_rows(runtime.checkpoint_facts(after))
    meta.pop('later_reference_seen_at', None)
    meta.pop('observed_source_generation', None)
    meta.update(generation=ref['committed_generation'], root=store.put_wire(branch.root),
                control=store.put_wire(runtime.pack_checkpoint(physical)[0]))
    publish(version, meta)
    lag = (utcnow() - model.date(ref['acquisition_through'])).total_seconds()
    return {'event': 'growth.independent_writer_verified', **receipt, 'seed_generation': seed,
            'source_generation': ref['source_generation'],
            'committed_generation': meta['generation'], 'acquisition_through': ref['acquisition_through'],
            'gateway_through': ref['gateway_through'], 'billing_read_at': ref['billing_read_at'],
            'source_lag_seconds': round(lag), 'full_writer_parity': 0 <= lag <= 900 and not expired(meta)}


def catch_up(store, io, seed, *, emit, clock=time.monotonic, utcnow=lambda: dt.datetime.now(dt.UTC)):
    # Go on with another step while the time left in RUN_SECONDS is enough for
    # one more as long as the longest so far.
    begun = last = clock()
    longest, frozen = 0, {}
    for _ in range(12):
        try:
            result = next_step(store, step_reader(io), seed, utcnow, frozen=frozen)
        except NoNextCut as waiting:
            cut_short = {'search': 'incomplete'} if isinstance(waiting, IncompleteSearch) else {}
            emit({'event': 'growth.trial_awaiting_reference', **cut_short, 'full_writer_parity': False})
            break
        emit(result)
        if result['event'] == 'growth.trial_seed_blocked':
            return 2
        now = clock()
        longest, last = max(longest, now - last), now
        if now - begun + longest > RUN_SECONDS or result.get('full_writer_parity'):
            break
    return 0


def main():
    io = SourceOnly()
    seed = os.environ['GROWTH_SEED_GENERATION']
    try:
        return catch_up(PrivateData(io, seed), io, seed,
                        emit=lambda result: print(json.dumps(result), flush=True))
    finally:
        io.http.close()


def failure(exc):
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
              'trial manifest generation conflict': 'manifest_cas',
              'private trial horizon exceeded': 'trial_expired',
              'primary generation chain broken': 'generation_chain_broken'}
    return {'event': 'growth.independent_writer_failed', 'stage': stages.get(str(exc), 'unclassified'),
            'error_type': type(exc).__name__, 'full_writer_parity': False}


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(json.dumps(failure(exc)), flush=True)
        raise SystemExit(1) from None
