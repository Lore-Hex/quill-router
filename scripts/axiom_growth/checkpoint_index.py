"""Physical projection-index codec; source events, order, hashes and cursors are unchanged."""
import base64
import hashlib
import re
from itertools import chain, islice

MARKER = 'growth_index_v2'
HEX = re.compile(r'[0-9a-f]{64}\Z')
# One for each event and usage row, and for each visitor's journey: up to one an event.
MAX_HASHES = 1_200_000
BLOCK = 512


def identity(value):
    if not isinstance(value, str) or not HEX.fullmatch(value):
        raise ValueError('invalid checkpoint digest')
    return bytes.fromhex(value)


def known_keys(state):
    return (row['event_id'] for row in chain(state['events'], state['daily']))


def pack_blocks(records):
    result = []
    while group := list(islice(records, BLOCK)):
        result.append(base64.b64encode(b''.join(group)).decode('ascii'))
    return result


def unpack_blocks(groups, count, width):
    if not isinstance(groups, list) or len(groups) != (count + BLOCK - 1) // BLOCK:
        raise ValueError('incorrect checkpoint block count')
    for i, encoded in enumerate(groups):
        size = min(count - i * BLOCK, BLOCK) * width
        if type(encoded) is not str or len(encoded) != 4*((size+2)//3):
            raise ValueError('incorrect checkpoint block length')
        raw = base64.b64decode(encoded, validate=True)
        if len(raw) != size:
            raise ValueError('incorrect decoded checkpoint length')
        for offset in range(0, size, width):
            yield raw[offset:offset+width]


def compact(state):
    if MARKER in state or len(state['hashes']) > MAX_HASHES:
        raise ValueError('unexpected checkpoint marker or hash count')
    hashes = state['hashes']
    seen = set()
    checksum = hashlib.sha256()

    def known():
        for key in known_keys(state):
            if key in seen or key not in hashes:
                raise ValueError('missing or duplicate retained source key')
            seen.add(key)
            value = identity(hashes[key])
            checksum.update(identity(key) + value)
            yield value

    def extra():
        for key, value in hashes.items():
            if key not in seen:
                record = identity(key) + identity(value)
                checksum.update(record)
                yield record

    values = pack_blocks(known())
    pairs = pack_blocks(extra())
    # No legacy watermark: an old binary must stop before publishing anything,
    # not interpret the absent inline map as an empty delivery history.
    return {**{k:v for k,v in state.items() if k not in ('hashes', 'watermark')},
            MARKER: {'version': 2, 'watermark': state['watermark'], 'count': len(hashes),
                     'values': values, 'pairs': pairs, 'sha256': checksum.hexdigest()}}


def compact_rows(state):
    """Keep source row order and field presence; store repeated field names only once."""
    result = compact(state)
    layouts = {}
    for field in ('events', 'daily'):
        rows = []
        for row in result[field]:
            keys = tuple(row)
            index = layouts.setdefault(keys, len(layouts))
            rows.append([index, *row.values()])
        result[field] = rows
    result[MARKER].update(version=3, layouts=[list(keys) for keys in layouts])
    return result


def restore_rows(state, header):
    layouts = header.get('layouts')
    if not isinstance(layouts, list) or len(layouts) > MAX_HASHES:
        raise ValueError('invalid checkpoint row layouts')
    for keys in layouts:
        if (not isinstance(keys, list) or 'event_id' not in keys or
                not all(type(k) is str for k in keys) or len(set(keys)) != len(keys)):
            raise ValueError('invalid checkpoint row keys')
    result = dict(state)
    for field in ('events', 'daily'):
        rows = []
        for row in state[field]:
            if (not isinstance(row, list) or not row or type(row[0]) is not int or
                    not 0 <= row[0] < len(layouts) or len(row) != 1 + len(layouts[row[0]])):
                raise ValueError('invalid checkpoint row shape')
            rows.append(dict(zip(layouts[row[0]], islice(row, 1, None), strict=True)))
        result[field] = rows
    return result


def expand(state):
    if MARKER not in state:
        return state
    header = state[MARKER]
    if (not isinstance(header, dict) or header.get('version') not in (2, 3) or
            'watermark' in state or 'hashes' in state):
        raise ValueError('ambiguous or unknown growth checkpoint format')
    known = len(state['events']) + len(state['daily'])
    count = header['count']
    if type(count) is not int or not known <= count <= MAX_HASHES:
        raise ValueError('invalid checkpoint index count')
    if header['version'] == 3:
        state = restore_rows(state, header)
    hashes = {}
    checksum = hashlib.sha256()
    for key, value in zip(known_keys(state), unpack_blocks(header['values'], known, 32), strict=True):
        checksum.update(identity(key) + value)
        hashes[key] = value.hex()
    for record in unpack_blocks(header['pairs'], count-known, 64):
        checksum.update(record)
        hashes[record[:32].hex()] = record[32:].hex()
    if len(hashes) != count or checksum.hexdigest() != header['sha256']:
        raise ValueError('checkpoint index checksum or unique count mismatch')
    return {**{k:v for k,v in state.items() if k != MARKER}, 'watermark': header['watermark'], 'hashes': hashes}
