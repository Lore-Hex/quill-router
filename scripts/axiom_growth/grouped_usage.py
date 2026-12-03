"""Bounded usage membership and exact additive inputs to the acquisition projector."""
from scripts.axiom_growth import model as m
from scripts.axiom_growth.partition_store import GROUP_SCHEMA
from scripts.axiom_growth.runtime import _DERIVED_DAILY, content_hash

GROUP_AT = 128
PAGE = 256
SUMS = ('successful_calls', 'input_tokens', 'output_tokens')


class Groups:
    def __init__(self, view, index, limit):
        self.view, self.index, self.limit = view, index, limit
        self.groups, self.changed, self.hot, self.decisions = {}, {}, {}, {}
        self.pages, self.original_hash, self.dirty_pages = {}, {}, set()

    def get(self, key):
        return self.view.get(self.index(key), 'dependency', key)

    def put(self, key, value):
        self.view.set(self.index(key), 'dependency', key, value)

    def is_hot(self, ws, counts):
        if not ws:
            return False
        if ws not in self.hot:
            flag = m.digest('grouped-workspace:' + ws)
            if self.get(flag):
                self.hot[ws] = True
            elif counts[ws] >= GROUP_AT or len(self.view.members(m.digest('workspace:' + ws))) >= GROUP_AT:
                self.put(flag, True)
                self.view.tx.head['schema'] = GROUP_SCHEMA
                self.hot[ws] = True
            else:
                self.hot[ws] = False
        return self.hot[ws]

    def group(self, gid):
        if gid not in self.groups:
            state = self.get(m.digest('group-state:' + gid))
            self.groups[gid] = dict(state) if state else {}
        return self.groups[gid]

    def page(self, gid, number, *, dirty=False):
        key = m.digest(f'group-page:{gid}:{number}')
        if key not in self.pages:
            ref = self.get(key)
            page, size = self.view.tx.read_sized(ref) if ref else ({}, 0)
            self.view.charge(size)
            self.pages[key] = page
        if dirty:
            self.dirty_pages.add(key)
        return self.pages[key]

    def record(self, loc, key, *, dirty=False):
        record = self.page(loc[2], loc[3] // PAGE, dirty=dirty).get(str(loc[3] % PAGE))
        if not record or record[0]['event_id'] != key:
            raise ValueError('dangling usage membership')
        return record

    def flush_pages(self):
        refs = {}
        for key in sorted(self.dirty_pages):
            page = self.pages[key]
            refs[key] = self.view.tx.put(page) if page else None
        # Keep large usage bodies out of packs used by negative index lookups.
        self.view.tx.flush_pack()
        for key, ref in refs.items():
            self.put(key, ref)

    def replace(self, key, row, counts):
        loc = self.view.location(key)
        if key not in self.decisions:
            self.decisions[key] = (loc[0] == 'leaf' if loc else
                                   bool(row and self.is_hot(row.get('workspace_fingerprint'), counts)))
        if not self.decisions[key]:
            return False
        old, checksum = self.record(loc, key) if loc else (None, None)
        if old == row:
            return True
        self.original_hash.setdefault(key, checksum)
        # build_journeys links by this exact pair and counts distinct literal _time values.
        gid = (m.digest('usage-summary:' + repr((row.get('workspace_fingerprint'),
                        row.get('marketing_workspace_fingerprint'), row['_time']))) if row else None)
        if loc:
            state = self.group(loc[2])
            state['count'] -= 1
            for f in SUMS:
                state[f] -= old[f]
            if gid != loc[2]:
                del self.page(loc[2], loc[3] // PAGE, dirty=True)[str(loc[3] % PAGE)]
        day = m.date(row['_time']).date().isoformat() if row else None
        if row:
            state = self.group(gid)
            if not state:
                state.update(count=0, next=0, **dict.fromkeys(SUMS, 0),
                             base={f: row[f] for f in ('_time', 'workspace_fingerprint',
                                   'marketing_workspace_fingerprint') if f in row})
            state['count'] += 1
            for f in SUMS:
                state[f] += row[f]
            if loc and gid == loc[2]:
                ordinal = loc[3]
            else:
                ordinal = state['next']
                state['next'] += 1
            self.view.charge(self.view.weight(row) - (self.view.weight(old) if old else 0))
            self.page(gid, ordinal // PAGE, dirty=True)[str(ordinal % PAGE)] = [row, checksum]
        self.view.set(self.index(key), 'dependency', m.digest('location:' + key),
                      ['leaf', day, gid, ordinal] if row else None)
        self.changed[key] = row
        return True

    def summaries(self):
        for gid, s in self.groups.items():
            self.put(m.digest('group-state:' + gid), s if s['count'] else None)
            yield ('usage', gid, {**s['base'], **{f: s[f] for f in SUMS}, 'event_id': gid,
                                  'event': 'growth.daily_usage', '_partition_usage_count': s['count']}
                   if s['count'] else None)

    def expand(self, delta):
        labels = {}
        for gid, out in list(delta.items()):
            if not (out and '_partition_usage_count' in out or gid in self.groups and out is None):
                continue
            del delta[gid]
            template_key = m.digest('usage-labels:' + gid)
            previous = self.get(template_key)
            labels[gid] = {f: out[f] for f in (*_DERIVED_DAILY, 'verified_account_domain')
                           if f in out} if out else None
            self.put(template_key, labels[gid])
            if out and previous is not None and previous != labels[gid]:
                state = self.group(gid)
                if len(self.changed) + state['count'] > self.limit or state['next'] > self.limit * 2:
                    self.view.tx.head.setdefault('usage_rebuild', []).append([gid, 0, state['next']])
                    continue
                for n in range((state['next'] + PAGE - 1) // PAGE):
                    for raw, checksum in self.page(gid, n).values():
                        key = raw['event_id']
                        if key not in self.changed:
                            if len(self.changed) >= self.limit:
                                raise ValueError('usage reattribution requires paged rebuild')
                            self.original_hash[key] = checksum
                            self.changed[key] = raw
        for key, row in self.changed.items():
            out = None
            if row is not None:
                gid = self.view.location(key)[2]
                if gid not in labels:
                    labels[gid] = self.get(m.digest('usage-labels:' + gid))
                if labels[gid] is None:
                    raise ValueError('missing usage projection template')
                out = {**row, **labels[gid]}
            checksum = content_hash(out) if out else None
            if row is not None:
                loc = self.view.location(key)
                if self.record(loc, key)[1] != checksum:
                    self.record(loc, key, dirty=True)[1] = checksum
                    self.view.charge(64 if not self.original_hash[key] else 0)
            if self.original_hash[key] != checksum:
                delta[key] = out
        self.flush_pages()
