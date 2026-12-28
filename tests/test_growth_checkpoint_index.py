import copy
import datetime as dt
import gzip
import json

import pytest

from scripts.axiom_growth import checkpoint_index as idx
from scripts.axiom_growth import checkpoint_migrate as migration
from scripts.axiom_growth import model as m
from scripts.axiom_growth import partition_shadow as shadow
from scripts.axiom_growth import runtime as rt


def snapshot(n=1300):
    keys = [m.digest(str(i)) for i in range(2*n)]
    return {'watermark': dt.datetime.now(dt.UTC).isoformat(), 'events': [{'event_id': k} for k in keys[:n]],
            'daily': [{'event_id': k} for k in keys[n:n+2]], 'hashes': {k:m.digest(k) for k in reversed(keys)},
            'gateway_watermark': '2026-11-27T10:00:00Z', 'source_windows': {'pending': [1, None]}}


class Storage(rt.Sources):
    def __init__(self, state):
        self.wire, _ = rt.pack_checkpoint(state)
        self.gen = '2'
        self.lock = {'until': '2025-01-01T00:00:00Z'}
        self.lock_gen = '1'
        self.writes = []

    def read_wire(self, name):
        if name == migration.LOCK:
            return rt.pack_checkpoint(self.lock)[0], self.lock_gen
        assert name == migration.STATE
        return self.wire, self.gen

    def read_version(self, name, limit):
        assert name == migration.STATE and len(self.wire) <= limit
        return self.gen, self.wire

    def write_wire(self, name, data, generation):
        if name == migration.LOCK:
            assert generation == self.lock_gen
            self.lock = rt.unpack_checkpoint(data)
            self.lock_gen = str(int(generation) + 1)
            return self.lock_gen
        assert name == migration.STATE
        if self.gen != generation:
            raise ValueError('generation conflict')
        self.writes.append(data)
        self.wire, self.gen = data, str(int(generation)+1)
        return self.gen


@pytest.mark.parametrize('n', [0, 1, 511, 512, 513, 1300])
def test_codec_preserves_every_pair_and_order_of_both_source_streams(n):
    logical = snapshot(n)
    physical = idx.compact(logical)
    assert 'watermark' not in physical and 'hashes' not in physical
    assert idx.expand(rt.unpack_checkpoint(rt.pack_checkpoint(physical)[0])) == logical
    assert idx.expand(logical) is logical


@pytest.mark.parametrize('damage', ['reorder', 'duplicate', 'truncate', 'extra', 'unknown', 'count', 'mixed'])
def test_corrupt_index_is_never_treated_as_an_empty_hash_map(damage):
    physical = idx.compact(snapshot())
    header = physical[idx.MARKER]
    if damage == 'reorder':
        physical['events'].reverse()
    elif damage == 'duplicate':
        physical['events'][0] = physical['events'][1]
    elif damage == 'truncate':
        header['values'][0] = header['values'][0][:-4]
    elif damage == 'extra':
        header['pairs'].append('')
    elif damage == 'unknown':
        header['version'] = 3
    elif damage == 'count':
        header['count'] = idx.MAX_HASHES+1
    else:
        physical['hashes'] = {}
    with pytest.raises(ValueError):
        idx.expand(physical)


def test_live_writer_preserves_loaded_mode_and_shadow_observes_same_state():
    state = snapshot()
    for initial in [state, idx.compact(state)]:
        io = Storage(initial)
        restored, generation = io.load(migration.STATE)
        assert restored == state
        restored['gateway_watermark'] = restored['watermark']
        io.save(migration.STATE, restored, generation)
        assert (idx.MARKER in rt.unpack_checkpoint(io.wire)) == (idx.MARKER in initial)
        assert shadow.load_checkpoint(io)[:2] == (io.gen, restored)


def test_migration_rehearses_actual_storage_rollback_and_never_resends():
    state = snapshot()
    io = Storage(state)
    original = io.wire
    proof = migration.migrate(io, 'verify')
    assert proof['after_bytes'] < proof['before_bytes'] == len(gzip.decompress(original))
    assert not io.writes and io.lock_gen == '1'
    receipt = migration.migrate(io, 'compact')
    compact = io.wire
    assert receipt['original_bytes_restored_and_verified']
    assert io.writes == [compact, original, compact]
    assert io.load(migration.STATE)[0] == state
    assert migration.migrate(io, 'compact')['action'] == 'verified'
    assert len(io.writes) == 3
    assert migration.migrate(io, 'inline')['action'] == 'inline'
    assert json.loads(gzip.decompress(io.wire)) == state


def test_bad_readback_and_concurrent_writer_do_not_advance_or_clobber_state(monkeypatch):
    io = Storage(snapshot())
    original = io.wire
    read = io.read_wire
    def incorrect(name):
        data, gen = read(name)
        if name == migration.STATE and gen == '3':
            return b'incorrect', gen
        return data, gen
    monkeypatch.setattr(io, 'read_wire', incorrect)
    with pytest.raises(ValueError, match='readback'):
        migration.migrate(io, 'compact')
    assert io.wire == original
    newer = rt.pack_checkpoint(snapshot(100))[0]
    io = Storage(snapshot())
    write = io.write_wire
    def race(name, data, gen):
        if name == migration.STATE:
            io.gen, io.wire = '999', newer
        return write(name, data, gen)
    monkeypatch.setattr(io, 'write_wire', race)
    with pytest.raises(ValueError, match='conflict'):
        migration.migrate(io, 'compact')
    assert io.wire == newer and not io.writes


def test_busy_lease_and_rollback_above_inline_limit_are_non_mutating(monkeypatch):
    io = Storage(snapshot())
    io.lock['until'] = (dt.datetime.now(dt.UTC) + dt.timedelta(minutes=1)).isoformat()
    with pytest.raises(ValueError, match='lease active'):
        migration.migrate(io, 'compact')
    assert not io.writes
    state = snapshot()
    io = Storage(idx.compact(state))
    monkeypatch.setattr(rt, 'MAX_STATE_BYTES', len(gzip.decompress(io.wire)) + 25)
    with pytest.raises(ValueError, match='State size'):
        migration.migrate(io, 'inline')
    assert not io.writes


@pytest.mark.parametrize('room', [0, -1])
def test_the_inline_format_is_written_only_where_an_older_image_can_read_it(monkeypatch, room):
    state = snapshot()
    io = Storage(idx.compact(state))
    inline = rt.pack_checkpoint(idx.expand(rt.unpack_checkpoint(io.wire)))[0]
    monkeypatch.setattr(migration, 'MAX_INLINE_COMPRESSED_BYTES', len(inline) + room)
    if room < 0:
        for mode in ('verify', 'inline'):
            with pytest.raises(ValueError, match='older reader'):
                migration.migrate(io, mode)
        assert not io.writes
    else:
        assert migration.migrate(io, 'inline')['action'] == 'inline'
    # The compact format is not for that image.
    assert migration.migrate(Storage(state), 'verify')['after'] == 'compact'


def test_missing_and_duplicate_source_keys_fail_before_compaction():
    state = snapshot(4)
    bad = copy.deepcopy(state)
    bad['daily'].extend(bad['events'])
    with pytest.raises(ValueError, match='duplicate'):
        idx.compact(bad)
    del state['hashes'][state['events'][0]['event_id']]
    with pytest.raises(ValueError, match='missing'):
        idx.compact(state)
