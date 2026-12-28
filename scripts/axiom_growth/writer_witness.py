"""Hash-only reference for independently replaying a committed growth cycle."""
import hashlib
import json


def _digest(row):
    return hashlib.sha256(json.dumps(row, sort_keys=True, separators=(',', ':'),
                                     allow_nan=False).encode()).digest()


def collection(rows):
    # A multiset, not XOR: two equal rows must not cancel. Upstream result
    # ordering is not guaranteed. Timestamp-tie semantics are checked in output.
    values = sorted(_digest(row) for row in rows)
    return {'rows': len(values), 'sha256': hashlib.sha256(b''.join(values)).hexdigest()}


def projection_index(hashes):
    h = hashlib.sha256()
    for key in sorted(hashes):
        k, v = bytes.fromhex(key), bytes.fromhex(hashes[key])
        if len(k) != 32 or len(v) != 32:
            raise ValueError('invalid projection index digest')
        h.update(k)
        h.update(v)
    return {'rows': len(hashes), 'sha256': h.hexdigest()}


class Reference:
    """Observe bounded reads before the projector annotates rows; never provide data or credentials."""

    def __init__(self, source):
        self.source = source
        self.reads = []
        self.delivered = []
        self.committed = None
        self.ack = None
        self.invalid = False

    def _read(self, name, args, meta, **kwargs):
        values = getattr(self.source, name)(*args, **kwargs)
        try:
            if len(self.reads) >= 64:
                raise ValueError('too many source windows')
            self.reads.append({'source': name, **meta, **collection(values)})
        except (TypeError, ValueError, OverflowError):
            self.invalid = True
        return values

    def events(self, start, end):
        return self._read('events', (start, end), {'start': start.isoformat(), 'end': end.isoformat()})

    def usage(self, start, end, **kwargs):
        return self._read('usage', (start, end), {'start': start.isoformat(), 'end': end.isoformat(),
                          'bucket': list(kwargs.get('bucket', (0, 65536)))}, **kwargs)

    def gateway_audits(self, start, end):
        return self._read('gateway_audits', (start, end), {'start': start.isoformat(), 'end': end.isoformat()})

    def billing_owners(self):
        return self._read('billing_owners', (), {})

    def save(self, name, value, generation, *, now=None, replanned=False):
        committed = self.source.save(name, value, generation, now=now, replanned=replanned)
        self.committed = committed
        return committed

    def preflight_checkpoint(self, value):
        if prepare := getattr(self.source, 'preflight_checkpoint', None):
            prepare(value)

    def ingest(self, rows):
        self.source.ingest(rows)
        if len(rows) == 1 and rows[0]['event'] == 'growth.sync_completed':
            self.ack = rows[0]
        else:
            try:
                self.delivered.extend(_digest(row) for row in rows)
            except (TypeError, ValueError, OverflowError):
                self.invalid = True

    def receipt(self, generation, state):
        hb = self.ack
        if (self.invalid or not hb or not self.committed or str(generation) == str(self.committed)
                or len(self.delivered) != hb['changed_rows'] or hb['observed_through'] != state['watermark']
                or hb.get('gateway_status') != 'current' or hb.get('billing_owner_status') != 'current'
                or {r['source'] for r in self.reads} != {'events', 'usage', 'gateway_audits', 'billing_owners'}):
            raise ValueError('incomplete committed writer evidence')
        return {'event': 'growth.writer_reference_v1', 'source_generation': str(generation),
                'committed_generation': str(self.committed), 'cycle_at': hb['_time'],
                'acquisition_through': state['watermark'], 'gateway_through': state['gateway_watermark'],
                'billing_read_at': state['billing_directory_read_at'], 'sources': self.reads,
                'retained': projection_index(state['hashes']),
                'delivery': {'rows': len(self.delivered),
                             'sha256': hashlib.sha256(b''.join(sorted(self.delivered))).hexdigest()}}
