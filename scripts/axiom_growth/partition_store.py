"""Copy-on-write growth checkpoint. No source credentials, delivery, or serving-store access."""
from __future__ import annotations

import base64
import copy
import datetime as dt
import gzip
import hashlib
import io
import json
import re
import tempfile
from collections import OrderedDict, defaultdict
from functools import lru_cache

SCHEMA = 1
GROUP_SCHEMA = 3
PAGE_BYTES = 8 * 1024 * 1024
MAX_DEPTH = 8
MAX_OPS = 2048
MAX_IO_BYTES = 96 * 1024 * 1024
PACK_BYTES = 1024 * 1024
CACHE_BYTES = 12 * PACK_BYTES
KINDS = {'fact', 'usage', 'projection', 'dependency'}
ID = re.compile('[0-9a-f]{64}')


def encode(value, *, max_bytes=None):
    limit = PAGE_BYTES if max_bytes is None else max_bytes
    raw = json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii')
    if len(raw) > limit:
        raise ValueError('partition page exceeds raw budget')
    return gzip.compress(raw, compresslevel=1, mtime=0)


def decode_sized(blob, *, max_bytes=None):
    limit = PAGE_BYTES if max_bytes is None else max_bytes
    if len(blob) > limit + 65536:
        raise ValueError('partition page exceeds wire budget')
    with gzip.GzipFile(fileobj=io.BytesIO(blob)) as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('partition page exceeds raw budget')
    return json.loads(raw), len(raw)


def decode(blob, *, max_bytes=None):
    return decode_sized(blob, max_bytes=max_bytes)[0]


def digest(blob):
    return hashlib.sha256(blob).hexdigest()


def empty():
    return {'schema': SCHEMA, 'days': {}, 'watermarks': {}}


def slot_for(day, kind, key):
    # Directory partitions already consume the first two hex digits. Using
    # the first digit again would funnel an entire directory into one page.
    return kind + ':' + key[2 if day.startswith('index-') else 0]


@lru_cache(maxsize=512)
def compaction_phase(day):
    # Pack directories due for compaction together. A broad arrival batch must
    # not force every retained directory to compact on the same eighth commit.
    return hashlib.sha256(day.encode('ascii')).digest()[0] % MAX_DEPTH


def bit_positions(key, size):
    raw = bytes.fromhex(key)
    for i in (0, 4, 8, 12, 16, 20):
        yield int.from_bytes(raw[i:i+4], 'big') % (8*size)


def key_filter(keys, *, bytes_per_key=2):
    bits = bytearray(max(8, bytes_per_key*len(keys)))
    for key in keys:
        for pos in bit_positions(key, len(bits)):
            bits[pos//8] |= 1 << (pos % 8)
    return base64.b64encode(bits).decode('ascii')


def might_contain(bits, key):
    return all(bits[pos//8] & (1 << (pos % 8)) for pos in bit_positions(key, len(bits)))


class Transaction:
    """Objects are immutable. Only a successful root CAS grants visibility.

    backend: head() -> (generation, bytes or None), get(digest), put(digest, bytes),
    swap(expected_generation, bytes). A transaction that raised must be discarded.
    """

    def __init__(self, backend, *, resume=False, max_io_bytes=None, page_bytes=None):
        self.backend = backend
        self.max_io_bytes = MAX_IO_BYTES if max_io_bytes is None else max_io_bytes
        self.page_bytes = PAGE_BYTES if page_bytes is None else page_bytes
        self.version, blob = backend.head()
        self.head = decode(blob, max_bytes=self.page_bytes) if blob is not None else empty()
        pending = self.head.get('schema') == 'pending-reattribution-v1'
        if pending and not resume:
            raise ValueError('resume pending reattribution before advancing or delivering')
        if resume and not pending:
            raise ValueError('no pending reattribution')
        if not pending and self.head['schema'] not in (SCHEMA, GROUP_SCHEMA):
            raise ValueError('unknown partition schema')
        self.original = copy.deepcopy(self.head)
        self.ops = 1
        self.transferred = len(blob or b'')
        self.dirty_days = {}
        self.failed = False
        self.pending = bytearray()
        self.refs = []
        self.cache = OrderedDict()
        self.cache_size = 0
        self.spill = None
        self.offsets = {}
        self.base_ref = None
        if pending:
            self.base_ref = self.head['base']
            self.original = self.read(self.base_ref)
            self.head = self.read(self.head['candidate'])
            if self.head['schema'] != GROUP_SCHEMA or not self.head.get('usage_rebuild'):
                raise ValueError('invalid pending candidate')

    def charge(self, size=0, ops=1):
        self.ops += ops
        self.transferred += size
        if self.ops > MAX_OPS or self.transferred > self.max_io_bytes:
            raise ValueError('partition transaction exceeds IO budget')

    def blob(self, ref):
        if not ID.fullmatch(ref):
            raise ValueError('invalid partition reference')
        if ref in self.cache:
            self.cache.move_to_end(ref)
            return self.cache[ref]
        if ref in self.offsets:
            offset, size = self.offsets[ref]
            self.spill.seek(offset)
            blob = self.spill.read(size)
        else:
            self.charge()
            blob = self.backend.get(ref)
            self.charge(len(blob), 0)
        if digest(blob) != ref:
            raise ValueError('partition content digest mismatch')
        if len(blob) <= CACHE_BYTES:
            while self.cache_size + len(blob) > CACHE_BYTES:
                old_ref, old = self.cache.popitem(last=False)
                self.cache_size -= len(old)
                if old_ref not in self.offsets:
                    if self.spill is None:
                        self.spill = tempfile.TemporaryFile()
                    self.spill.seek(0, io.SEEK_END)
                    self.offsets[old_ref] = self.spill.tell(), len(old)
                    self.spill.write(old)
            self.cache[ref] = blob
            self.cache_size += len(blob)
        return blob

    def read_sized(self, ref):
        if isinstance(ref, str):
            piece = self.blob(ref)
        else:
            pack, start, length, checksum = ref
            data = self.pending if pack is None else self.blob(pack)
            if start < 0 or length <= 0 or start + length > len(data):
                raise ValueError('invalid packed page range')
            piece = data[start:start+length]
            if digest(piece) != checksum:
                raise ValueError('packed page digest mismatch')
        return decode_sized(piece, max_bytes=self.page_bytes)

    def read(self, ref):
        return self.read_sized(ref)[0]

    def flush_pack(self):
        """Resolve all pending page references before serializing their parent."""
        if not self.refs:
            return
        blob = bytes(self.pending)
        key = digest(blob)
        self.charge(len(blob))
        self.backend.put(key, blob)
        for ref in self.refs:
            ref[0] = key
        self.refs.clear()
        self.pending.clear()

    def put(self, value):
        blob = encode(value, max_bytes=self.page_bytes)
        if len(self.pending) + len(blob) > PACK_BYTES:
            self.flush_pack()
        ref = [None, len(self.pending), len(blob), digest(blob)]
        self.pending.extend(blob)
        self.refs.append(ref)
        return ref

    def day(self, day):
        if not re.fullmatch('index-(?:[0-9a-f]{2}|output-[0-9a-f])', day) and dt.date.fromisoformat(day).isoformat() != day:
            raise ValueError('invalid partition day')
        if day in self.dirty_days:
            return self.dirty_days[day]
        ref = self.head['days'].get(day)
        return self.read(ref) if ref else {}

    def fold(self, chain):
        if len(chain) > MAX_DEPTH:
            raise ValueError('partition depth exceeded')
        values = {}
        for ref in chain:
            for key, value in self.read(ref).items():
                if value is None:
                    values.pop(key, None)
                else:
                    values[key] = value
        return values

    def apply(self, day, kind, changes):
        """Patch stable IDs. None deletes a row. Only compact the touched key ranges."""
        if self.failed:
            raise ValueError('transaction already closed')
        self.failed = True
        if kind not in KINDS:
            raise ValueError('unknown partition kind')
        groups = defaultdict(dict)
        for key, value in changes.items():
            if not ID.fullmatch(key):
                raise ValueError('invalid partition key')
            groups[slot_for(day, kind, key)][key] = value
        pages = self.day(day)
        for slot, patch in groups.items():
            refs = pages.get(slot, [])
            epoch = self.head.get('projection_epoch')
            due = epoch is not None and epoch % MAX_DEPTH == compaction_phase(day)
            if len(refs) == MAX_DEPTH or (due and len(refs) >= 2):
                compact = self.fold(refs)
                for key, value in patch.items():
                    if value is None:
                        compact.pop(key, None)
                    else:
                        compact[key] = value
                refs = []
                patch = compact
                pages.pop('filter:' + slot, None)
            if patch:
                ref = self.put(patch)
                pages[slot] = [*refs, ref]
                if day.startswith('index-'):
                    # Bind the negative summary to the immutable page digest.
                    # Older writers cannot accidentally reuse a stale filter.
                    # A false positive on the large leaf directory can pull a
                    # whole historical pack. Readers already derive bit width
                    # from the encoded filter, including older 2-byte layouts.
                    width = 5 if self.head['schema'] == GROUP_SCHEMA and kind == 'dependency' else 2
                    pages.setdefault('filter:' + slot, {})[ref[3]] = key_filter(patch, bytes_per_key=width)
            else:
                pages[slot] = refs
        self.dirty_days[day] = pages
        self.failed = False

    def remove_day(self, day):
        if self.failed:
            raise ValueError('transaction already closed')
        self.dirty_days.pop(day, None)
        self.head['days'].pop(day, None)

    def stage_delivery(self, batches):
        """Only committed refs can be delivered. Keep a failed acknowledgement replayable."""
        if self.failed or self.head.get('outbox'):
            raise ValueError('pending or closed transaction')
        self.failed = True
        self.head['outbox'] = [self.put(batch) for batch in batches]
        self.failed = False

    def drain(self, send):
        current, drained = self, 0
        while True:
            try:
                n, remaining, version = current._drain(send)
                drained += n
            finally:
                current.close()
            if not remaining:
                return drained
            current = Transaction(self.backend)
            if current.version != version:
                current.close()
                raise ValueError('delivery root generation conflict')

    def _drain(self, send):
        # Never send from a candidate transaction, even if its uploads succeeded.
        if self.failed or self.dirty_days or self.head != self.original:
            raise ValueError('delivery requires a fresh committed root')
        refs = self.head.get('outbox', [])
        if not refs:
            return 0, False, self.version
        self.failed = True
        # Bound both acknowledgement replay and object I/O for a large rebuild.
        batch, rest = refs[:8], refs[8:]
        for ref in batch:
            send(self.read(ref))
        self.head['outbox'] = rest
        body = encode(self.head, max_bytes=self.page_bytes)
        self.charge(len(body))
        version = self.backend.swap(self.version, body)
        return len(batch), bool(rest), version

    def commit(self, watermarks):
        try:
            return self._commit(watermarks)
        finally:
            self.close()

    def _commit(self, watermarks):
        if self.failed:
            raise ValueError('transaction already closed')
        self.failed = True
        if self.original.get('outbox'):
            raise ValueError('drain committed delivery before advancing')
        for key, stamp in watermarks.items():
            new = dt.datetime.fromisoformat(stamp)
            old = self.head['watermarks'].get(key)
            if new.tzinfo is None or (old and new < dt.datetime.fromisoformat(old)):
                raise ValueError('invalid or regressing partition watermark')
        self.flush_pack()
        for day, pages in self.dirty_days.items():
            self.head['days'][day] = self.put(pages)
        self.flush_pack()
        self.head['watermarks'].update(watermarks)
        if self.head.get('usage_rebuild'):
            # Old readers reject the envelope. Neither a candidate cursor nor its
            # outbox is reachable by normal readers until the final CAS.
            base = self.base_ref or self.put(self.original)
            candidate = self.put(self.head)
            self.flush_pack()
            body = encode({'schema': 'pending-reattribution-v1', 'base': base, 'candidate': candidate,
                           'watermarks': self.original.get('watermarks', {})}, max_bytes=self.page_bytes)
            self.charge(len(body))
            return self.backend.swap(self.version, body)
        body = encode(self.head, max_bytes=self.page_bytes)
        self.charge(len(body))
        return self.backend.swap(self.version, body)

    def close(self):
        if self.spill is not None:
            self.spill.close()
            self.spill = None
            self.offsets.clear()
