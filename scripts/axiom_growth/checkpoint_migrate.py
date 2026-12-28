"""Change checkpoint encoding only; no source queries, projection, or Axiom writes."""
import argparse
import datetime as dt
import hashlib
import json

from scripts.axiom_growth import checkpoint_index as idx
from scripts.axiom_growth import model as m
from scripts.axiom_growth.runtime import (
    Sources,
    checkpoint_chunks,
    pack_checkpoint,
    unpack_checkpoint,
    unpack_checkpoint_with_size,
)

STATE = 'state.json.gz'
LOCK = 'lock.json.gz'
# The gzip that an image from before December 24, 2026 reads. The inline format
# is for such an image.
MAX_INLINE_COMPRESSED_BYTES = 40_000_000


def logical_digest(state):
    h = hashlib.sha256()
    for chunk in checkpoint_chunks({k:state[k] for k in sorted(state) if k != 'hashes'}):
        h.update(chunk.encode('ascii'))
    h.update(b'\x00')
    for key in sorted(state['hashes']):
        h.update(idx.identity(key) + idx.identity(state['hashes'][key]))
    return h.digest()


def prepare(original, mode):
    physical, original_size = unpack_checkpoint_with_size(original)
    was_compact = idx.MARKER in physical
    state = idx.expand(physical)
    del physical
    expected = logical_digest(state)
    use_compact = not was_compact if mode == 'verify' else mode == 'compact'
    info = {'before': 'compact' if was_compact else 'inline', 'after': 'compact' if use_compact else 'inline',
            'rows': len(state['hashes']), 'through': state['watermark'], 'before_bytes': original_size,
            'before_compressed': len(original)}
    candidate, size = pack_checkpoint(idx.compact(state) if use_compact else state)
    if not use_compact and len(candidate) > MAX_INLINE_COMPRESSED_BYTES:
        raise ValueError('Compressed state limit of the older reader exceeded')
    del state
    if logical_digest(idx.expand(unpack_checkpoint(candidate))) != expected:
        raise ValueError('checkpoint logical roundtrip differs')
    return candidate, {**info, 'after_bytes': size, 'after_compressed': len(candidate)}


def migrate(io, mode, *, clock=lambda: dt.datetime.now(dt.UTC)):
    if mode not in {'verify', 'compact', 'inline'}:
        raise ValueError('unknown migration action')
    original, generation = io.read_wire(STATE)
    target, receipt = prepare(original, mode)
    if not 0 <= (clock() - m.date(receipt['through'])).total_seconds() <= 900:
        raise ValueError('checkpoint outside freshness window')
    if mode == 'verify' or receipt['before'] == receipt['after']:
        return {**receipt, 'action': 'verified', 'generation': generation}
    lock, version = io.load(LOCK)
    now = clock()
    if m.date(lock['until']) > now:
        raise ValueError('export lease active')
    until = now + dt.timedelta(minutes=10)
    version = io.save(LOCK, {'until': until.isoformat()}, version)
    latest = generation
    def write_checked(data):
        nonlocal latest
        if clock() >= until - dt.timedelta(minutes=2):
            raise TimeoutError('migration lease nearing expiry')
        latest = io.write_wire(STATE, data, latest)
        saved, observed = io.read_wire(STATE)
        if observed != latest or saved != data:
            raise ValueError('migration readback mismatch')
    try:
        write_checked(target)
        if mode == 'compact':
            # Restore the original *bytes* and read them back before leaving
            # the compact representation active at a new GCS generation.
            write_checked(original)
            write_checked(target)
    except Exception:
        if latest != generation and clock() < until - dt.timedelta(minutes=2):
            # Only CAS from our last acknowledged write. Never overwrite a
            # newer generation, including one with an unknown write outcome.
            write_checked(original)
        raise
    finally:
        io.save(LOCK, {'until': clock().isoformat()}, version)
    return {**receipt, 'action': mode, 'generation': latest, 'original_generation': generation,
            'original_bytes_restored_and_verified': mode == 'compact'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('verify', 'compact', 'inline'))
    try:
        result = migrate(Sources(), parser.parse_args().action)
        print(json.dumps({'event': 'growth.checkpoint_migration', **result}), flush=True)
    except Exception as exc:
        print(json.dumps({'severity': 'ERROR', 'event': 'growth.checkpoint_migration_failed',
                          'error_type': type(exc).__name__,
                          'lease_busy': type(exc) is ValueError and str(exc) == 'export lease active'}), flush=True)
        raise SystemExit(1) from None
