"""Shadow acquisition/usage projector. The live scheduler must not publish from this module."""
import base64
import json
from collections import Counter, OrderedDict, defaultdict, deque
from itertools import chain

from scripts.axiom_growth import gateway_attempts, grouped_usage
from scripts.axiom_growth import model as m
from scripts.axiom_growth import partition_store as ps
from scripts.axiom_growth.runtime import _DERIVED_DAILY, content_hash

MAX_COMPONENT = 20_000
MAX_CACHE_BYTES = 64 * 1024 * 1024


def index(key):
    return 'index-' + key[:2]


def edges(row):
    if not row:
        return set()
    fields = {'anonymous_fingerprint': 'visitor', 'account_fingerprint': 'account',
              'workspace_fingerprint': 'workspace', 'marketing_workspace_fingerprint': 'workspace'}
    return {m.digest(label + ':' + row[k]) for k, label in fields.items()
            if row.get(k) and ps.ID.fullmatch(row[k])}


class Overlay:
    """A bounded read-your-writes view. Flush only modified entries into touched partitions."""
    def __init__(self, tx, *, max_cache_bytes=None):
        self.tx = tx
        self.max_cache_bytes = MAX_CACHE_BYTES if max_cache_bytes is None else max_cache_bytes
        self.cache, self.manifests, self.filters = OrderedDict(), {}, {}
        self.changed = defaultdict(dict)
        self.size = 0

    def charge(self, size):
        self.size += size
        while self.cache and self.size > self.max_cache_bytes:
            _, (_, released) = self.cache.popitem(last=False)
            self.size -= released
        if self.size > self.max_cache_bytes:
            raise ValueError('incremental projection working set exceeded')

    @staticmethod
    def weight(row):
        return len(json.dumps(row, separators=(',', ':')))

    def get(self, day, kind, key):
        delta = self.changed.get((day, kind), {})
        if key in delta:
            return delta[key]
        slot = ps.slot_for(day, kind, key)
        if day not in self.manifests:
            self.manifests[day] = self.tx.day(day)
            self.charge(self.weight(self.manifests[day]))
        pages = self.manifests[day]
        for ref in reversed(pages.get(slot, [])):
            checksum = ref if isinstance(ref, str) else ref[3]
            if checksum not in self.cache:
                encoded = pages.get('filter:' + slot, {}).get(checksum)
                if encoded:
                    if checksum not in self.filters:
                        bits = base64.b64decode(encoded, validate=True)
                        self.charge(len(bits))
                        self.filters[checksum] = bits
                    if not ps.might_contain(self.filters[checksum], key):
                        continue
                page, size = self.tx.read_sized(ref)
                self.charge(size)
                self.cache[checksum] = page, size
            else:
                self.cache.move_to_end(checksum)
                page = self.cache[checksum][0]
            if key in page:
                return page[key]
        return None

    def set(self, day, kind, key, value):
        delta = self.changed[day, kind]
        self.charge(self.weight(value) - (self.weight(delta[key]) if key in delta else 0))
        delta[key] = value

    def location(self, key):
        return self.get(index(key), 'dependency', m.digest('location:' + key))

    def members(self, edge):
        return self.get(index(edge), 'dependency', edge) or []

    def flush(self):
        for day, kind in sorted(self.changed, key=lambda p: (ps.compaction_phase(p[0]), *p)):
            self.tx.apply(day, kind, self.changed[day, kind])


def project(tx, changes, end, *, milestones=None, max_component=None, max_cache_bytes=None):
    """Return replacements/tombstones by stable ID, never send from a candidate.

    Inputs are complete normalized fact/usage replacements, or None for expiry.
    Both sides of removed edges must be revisited, even months after an event.
    Commercial ownership and gateway milestones are not in this projector yet.
    """
    component_limit = MAX_COMPONENT if max_component is None else max_component
    cache_limit = MAX_CACHE_BYTES if max_cache_bytes is None else max_cache_bytes
    try:
        return _project(tx, changes, end, milestones, component_limit, cache_limit)
    except Exception:
        tx.failed = True
        tx.close()
        raise


def _project(tx, changes, end, milestones, max_component, max_cache_bytes):
    view = Overlay(tx, max_cache_bytes=max_cache_bytes)
    # Preserve streamed input validation. Buffer at most one ordinary change window.
    changes = list(_bounded(changes, max_component))
    changes = [(kind, key, {k: v for k, v in row.items() if k not in _DERIVED_DAILY}
                if kind == 'usage' and row is not None else row) for kind, key, row in changes]
    counts = Counter(r.get('workspace_fingerprint') for kind, _, r in changes if kind == 'usage' and r)
    grouped = grouped_usage.Groups(view, index, max_component)
    graph = []
    for kind, key, row in changes:
        if kind != 'usage' or not grouped.replace(key, row, counts):
            graph.append((kind, key, row))
    delta = _graph(tx, view, chain(graph, grouped.summaries()), end, milestones, max_component)
    grouped.expand(delta)
    if view.changed:
        tx.head['projection_epoch'] = tx.head.get('projection_epoch', 0) + 1
    view.flush()
    return delta


def _bounded(changes, max_component):
    for n, (kind, key, row) in enumerate(changes):
        if kind not in {'fact', 'usage'} or not ps.ID.fullmatch(key):
            raise ValueError('invalid incremental source key')
        if row is not None and (row['event_id'] != key or '_partition_usage_count' in row):
            raise ValueError('source row ID mismatch or reserved field')
        if n >= max_component:
            raise ValueError('incremental change budget exceeded')
        yield kind, key, row


def resume_usage_rebuild(backend, *, pages=2):
    """Advance a fenced, private candidate; no send or source reread on retry."""
    if not 1 <= pages <= 8:
        raise ValueError('invalid rebuild page count')
    tx = ps.Transaction(backend, resume=True)
    try:
        view = Overlay(tx)
        groups = grouped_usage.Groups(view, index, MAX_COMPONENT)
        todo, rows = tx.head['usage_rebuild'], []
        for _ in range(pages):
            gid, page, end = todo[0]
            template = groups.get(m.digest('usage-labels:' + gid))
            if template is None:
                raise ValueError('missing usage rebuild template')
            for offset, record in groups.page(gid, page).items():
                raw, old_hash = record
                key = raw['event_id']
                loc = view.location(key)
                if not loc or loc[0] != 'leaf' or loc[2:] != [gid, page * grouped_usage.PAGE + int(offset)]:
                    raise ValueError('dangling usage rebuild membership')
                out = {**raw, **template}
                checksum = content_hash(out)
                if old_hash != checksum:
                    groups.record(loc, key, dirty=True)[1] = checksum
                    rows.append(out)
            if (page + 1) * grouped_usage.PAGE >= end:
                todo.pop(0)
            else:
                todo[0][1] += 1
            if not todo:
                tx.head.pop('usage_rebuild')
                break
        groups.flush_pages()
        view.flush()
        for n in range(0, len(rows), grouped_usage.PAGE):
            tx.head.setdefault('outbox', []).append(tx.put(rows[n:n + grouped_usage.PAGE]))
        tx.commit({})
        return {'remaining_groups': len(todo), 'new_outputs': len(rows)}
    finally:
        tx.close()


def _graph(tx, view, changes, end, milestones, max_component):
    sequence = tx.head.get('source_sequence', 0)
    dirty, dirty_edges, visitors = set(), set(), set()
    memberships = {}
    for kind, key, row in changes:
        if kind not in {'fact', 'usage'} or not ps.ID.fullmatch(key):
            raise ValueError('invalid incremental source key')
        loc = view.location(key)
        if loc and loc[0] != kind:
            raise ValueError('source key reused across streams')
        old = view.get(loc[1], kind, key) if loc else None
        if loc and old is None:
            raise ValueError('dangling source location')
        if row is not None:
            if row['event_id'] != key:
                raise ValueError('source row ID mismatch')
            if kind == 'usage':
                row = {k: v for k, v in row.items() if k not in _DERIVED_DAILY}
        if old == row:
            continue
        before, after = edges(old), edges(row)
        for edge in before | after:
            if edge not in (before & after):
                if edge not in memberships:
                    memberships[edge] = set(view.members(edge))
                members = memberships[edge]
                if edge in before:
                    members.discard(key)
                else:
                    members.add(key)
                if len(members) > max_component:
                    raise ValueError('identity fanout exceeds projection budget')
        dirty_edges.update(before | after)
        dirty.add(key)
        if len(dirty) > max_component:
            raise ValueError('incremental change budget exceeded')
        for value in (old, row):
            if value and value.get('anonymous_fingerprint'):
                visitors.add(value['anonymous_fingerprint'])
        day = m.date(row['_time']).date().isoformat() if row else None
        if loc and loc[1] != day:
            view.set(loc[1], kind, key, None)
        if row:
            view.set(day, kind, key, row)
        if row and not loc:
            sequence += 1
        view.set(index(key), 'dependency', m.digest('location:' + key),
                 [kind, day, loc[2] if loc else sequence] if row else None)

    for edge, members in memberships.items():
        view.set(index(edge), 'dependency', edge, sorted(members) or None)
    todo = deque(dirty)
    for edge in dirty_edges:
        todo.extend(view.members(edge))
    visited, expanded = set(), set(dirty_edges)
    facts, usage, order = [], [], {}
    while todo:
        key = todo.popleft()
        if key in visited:
            continue
        visited.add(key)
        if len(visited) > max_component:
            raise ValueError('identity component exceeds projection budget')
        loc = view.location(key)
        if not loc:
            continue
        row = view.get(loc[1], loc[0], key)
        if row is None:
            raise ValueError('dangling identity index')
        (usage if loc[0] == 'usage' else facts).append(dict(row))
        order[key] = loc[2]
        if row.get('anonymous_fingerprint'):
            visitors.add(row['anonymous_fingerprint'])
        for edge in edges(row) - expanded:
            expanded.add(edge)
            todo.extend(view.members(edge))
    # The legacy projector breaks exact timestamp ties by source insertion order.
    facts.sort(key=lambda r: order[r['event_id']])
    journeys = m.build_journeys(facts, usage, end)
    if milestones is not None:
        gateway_attempts.preserve_milestones({'gateway_milestones': milestones}, journeys)
    outputs = {r['event_id']: r for r in m.with_verified_domains(facts, journeys, chain(facts, usage, journeys))}
    candidates = visited | {m.digest('journey:' + a) for a in visitors}
    delta = {}
    for key in candidates:
        value = outputs.get(key)
        new = content_hash(value) if value else None
        if view.get(index(key), 'projection', key) != new:
            view.set(index(key), 'projection', key, new)
            delta[key] = value
    tx.head['source_sequence'] = sequence
    return delta
