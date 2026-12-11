"""Differential runner for the partitioned writer on a common, private source cut.

Only an isolated backend and destination may be supplied. No transport here
has production marketing ingest credentials. Expected outputs are never fed
into the incremental projector or copied into its visible index.
"""
import copy
import json
import tempfile
from collections import defaultdict
from itertools import chain, islice

from scripts.axiom_growth import (
    gateway_attempts,
    incremental_projection,
    model,
    partition_store,
    runtime,
)
from scripts.axiom_growth.partition_shadow import _BILLING_FIELDS
from scripts.axiom_growth.writer_witness import Reference, collection, projection_index

SLICES = 16
WRITE_BATCH = 256


class PrivateFork:
    """Child transactions may CAS locally; only the caller can publish the verified root."""
    def __init__(self, objects, root=None):
        self.objects, self.root, self.version = objects, root, 0

    def head(self):
        return self.version, self.root

    def swap(self, expected, blob):
        if self.version != expected:
            raise ValueError('private branch generation conflict')
        self.version += 1
        self.root = blob
        return self.version

    def put(self, ref, blob):
        self.objects.put(ref, blob)

    def get(self, ref):
        return self.objects.get(ref)


def sources(state):
    raw = {r['event_id']: ('fact', r) for r in state['events']}
    raw.update({r['event_id']: ('usage', {k: v for k, v in r.items() if k not in runtime._DERIVED_DAILY | _BILLING_FIELDS})
                for r in state['daily']})
    if len(raw) != len(state['events']) + len(state['daily']):
        raise ValueError('duplicate input key')
    return raw


def materialize(tx, changes):
    bins = defaultdict(dict)
    for key, row in changes.items():
        bins['index-output-' + key[0]][key] = row
    for partition, values in bins.items():
        tx.apply(partition, 'projection', values)


def update_inputs(backend, previous, current, end):
    before, after = sources(previous), sources(current)
    # Preserve the source insertion order used by the ordinary projector on
    # timestamp ties. Expiry is an input deletion, not a copied oracle hash.
    deletes = ((kind, key, None) for key, (kind, _) in before.items() if key not in after)
    updates = ((kind, key, row) for key, (kind, row) in after.items() if before.get(key) != (kind, row))
    stream = chain(deletes, updates)
    while batch := list(islice(stream, WRITE_BATCH)):
        tx = partition_store.Transaction(backend)
        try:
            delta = incremental_projection.project(tx, batch, end)
            materialize(tx, delta)
            tx.commit({})
        finally:
            tx.close()
        # Resumed reattribution emits additional replacements through the real
        # durable outbox, never through the uncommitted candidate's return value.
        _, blob = backend.head()
        if partition_store.decode(blob).get('schema') == 'pending-reattribution-v1':
            while incremental_projection.resume_usage_rebuild(backend)['remaining_groups']:
                pass
            with tempfile.TemporaryFile(mode='w+t') as scratch:
                def stage(rows, dest=scratch):
                    if dest.tell() > partition_store.MAX_IO_BYTES:
                        raise ValueError('qualification rebuild spool exceeded')
                    dest.write(json.dumps(rows, separators=(',', ':')) + '\n')
                partition_store.Transaction(backend).drain(stage)
                scratch.seek(0)
                for line in scratch:
                    replacements = {r['event_id']: r for r in json.loads(line)}
                    tx = partition_store.Transaction(backend)
                    try:
                        materialize(tx, replacements)
                        tx.commit({})
                    finally:
                        tx.close()


def retained(backend):
    result = {}
    for i in range(SLICES):
        tx = partition_store.Transaction(backend)
        try:
            for name, refs in tx.day(f'index-output-{i:x}').items():
                if not name.startswith('projection:'):
                    continue
                values = tx.fold(refs)
                if result.keys() & values.keys():
                    raise ValueError('duplicate retained candidate output')
                result.update(values)
        finally:
            tx.close()
    return result


class AuditReplay:
    def __init__(self, calls):
        self.calls = iter(calls)

    def gateway_audits(self, lo, hi):
        left, right, rows = next(self.calls)
        if (left, right) != (lo, hi):
            raise ValueError('independent gateway cursor did not request the witnessed interval')
        return copy.deepcopy(rows)


def render(backend, prior, end, now, owners, audit_calls, *, seed=False):
    base = retained(backend)
    groups = defaultdict(list)
    for row in base.values():
        kind = row['event']
        groups[kind if kind in {'growth.journey', 'growth.daily_usage'} else 'fact'].append(row)
    facts, daily, journeys = groups['fact'], groups['growth.daily_usage'], groups['growth.journey']
    model.link_billing_accounts(daily, owners, journeys)
    checkpoint = {k: copy.deepcopy(v) for k, v in prior.items() if k.startswith('gateway_')}
    if seed:
        attempts = gateway_attempts.snapshots(checkpoint.get('gateway_audits', []), journeys, end)
        attempts = gateway_attempts.pre_activation_attempts(attempts, daily, journeys)
        model.link_billing_accounts(attempts, owners, journeys)
        gateway_attempts.link_first_attempts(journeys, attempts)
    else:
        source = AuditReplay(audit_calls)
        attempts, status = runtime.collect_gateway(checkpoint, source, now, end, journeys, daily, owners)
        if status != 'current' or next(source.calls, None) is not None:
            raise ValueError('independent gateway did not complete the source cut')
    gateway_attempts.preserve_milestones(checkpoint, journeys)
    for j in journeys:
        j['observed_through'] = end.isoformat()
    output = list(model.with_verified_domains(facts, journeys, chain(facts, daily, journeys, attempts)))
    hashes = {r['event_id']: runtime.content_hash(r) for r in output}
    if len(output) != len(hashes):
        raise ValueError('ambiguous candidate output ID')
    return output, hashes, checkpoint


def compare_delivery(backend, outputs, hashes, prior_hashes, now, sink, read_back, reference):
    # Never publish an unverified retained state or send from an uncommitted root.
    if projection_index(hashes) != reference['retained']:
        raise ValueError('complete retained projections differ')
    changes = [{**r, 'exported_at': now.isoformat()} for r in outputs if prior_hashes.get(r['event_id']) != hashes[r['event_id']]]
    if collection(changes) != reference['delivery']:
        raise ValueError('complete candidate revisions differ')
    tx = partition_store.Transaction(backend)
    try:
        tx.stage_delivery(changes[i:i+WRITE_BATCH] for i in range(0, len(changes), WRITE_BATCH))
        tx.commit({'acquisition': reference['acquisition_through'], 'gateway': reference['gateway_through']})
    finally:
        tx.close()
    partition_store.Transaction(backend).drain(sink)
    if collection(read_back()) != reference['delivery']:
        raise ValueError('isolated destination readback differs')
    return {'retained_rows': len(hashes), 'delivered_rows': len(changes)}


class RecordCut:
    """Run the independent collectors once. Replay gateway responses, not the control's output."""
    def __init__(self, io):
        self.events, self.usage, self.billing_owners = io.events, io.usage, io.billing_owners
        self.fetch = io.gateway_audits
        self.audit_calls = []

    def gateway_audits(self, lo, hi):
        rows = self.fetch(lo, hi)
        self.audit_calls.append((lo, hi, copy.deepcopy(rows)))
        return rows

    def ingest(self, _rows):
        # Legacy control only. It never holds a token capable of ingesting.
        pass


def run_cut(backend, previous, previous_candidate_hashes, previous_gateway, io, now, reference, sink, read_back):
    """Use a *private fork*; discard it on failure. Parent roots must not be advanced here."""
    if now.isoformat() != reference['cycle_at']:
        raise ValueError('cycle clocks differ')
    capture = RecordCut(io)
    reads = Reference(capture)
    current, heartbeat = runtime.prepare_cycle(previous, reads, now)
    if (not heartbeat or reads.invalid or reads.reads != reference['sources']
            or heartbeat['billing_owner_status'] != 'current' or heartbeat['gateway_status'] != 'current'
            or current['watermark'] != reference['acquisition_through']
            or current['gateway_watermark'] != reference['gateway_through']
            or current.get('billing_directory_read_at') != reference['billing_read_at']):
        raise ValueError('independent source cut or cursor differs')
    if projection_index(current['hashes']) != reference['retained']:
        raise ValueError('independent full control differs from committed writer')
    end = model.date(current['watermark'])
    update_inputs(backend, previous, current, end)
    outputs, hashes, gateway = render(backend, previous_gateway, end, now, current['billing_owners'], capture.audit_calls)
    if any(gateway.get(k) != current.get(k) for k in ('gateway_audits', 'gateway_watermark',
           'gateway_settled_through', 'gateway_milestones')):
        raise ValueError('candidate gateway state differs')
    receipt = compare_delivery(backend, outputs, hashes, previous_candidate_hashes, now, sink, read_back, reference)
    return current, hashes, gateway, receipt
