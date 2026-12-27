"""Scheduled, metadata-only growth export. Never imports the application STORE."""
from __future__ import annotations

import copy
import datetime as dt
import gzip
import io as streams
import json
import math
import os
import time
import traceback
from itertools import chain, islice
from urllib.parse import quote

import google.auth
import httpx
from google.auth.transport.requests import Request

from scripts.axiom_growth import checkpoint_index, gateway_attempts, writer_witness
from scripts.axiom_growth import model as m
from scripts.axiom_growth import source_windows as windows

# The limits of the saved state go together, and with the memory and the time of the
# jobs that read it: docs/marketing/axiom-growth-refresh.md, "Growth capacity", names
# them all and has the runs at them.
MAX_EVENTS = 500_000
MAX_DAILY = 150_000
MAX_BILLING_OWNERS = 50_000
# clickhouse/tr-clickhouse-workspace-directory.timer runs every 30 minutes with up to
# 5 minutes of randomized delay and a 5-minute service timeout (40 minutes worst case).
# One hour leaves 20 minutes of margin for a healthy cycle and marks a missed refresh stale.
MAX_BILLING_DIRECTORY_AGE = dt.timedelta(hours=1)
# A run may read the directory up to its 540-second task timeout after startup,
# plus 5 minutes for clock skew between hosts.
MAX_BILLING_DIRECTORY_FUTURE = dt.timedelta(seconds=540) + dt.timedelta(minutes=5)
LIMIT_RESOURCES = (
    'state_bytes',
    'compressed_bytes',
    'events',
    'usage',
    'hashes',
    'gateway_milestones',
    'gateway_audits',
    'billing_owners',
)
LEASE = dt.timedelta(minutes=10)  # Longer than the job's own limit: a run that was stopped holds it to its end.
MAX_GATEWAY_WINDOWS = 12
MAX_GATEWAY_PAGES = 20
GATEWAY_SECONDS = 60
INGEST_BATCH = 500
INGEST_BYTES = 1024 * 1024
MAX_STATE_BYTES = 300_000_000
# 300 MB of JSON is 89 MB at the 3.4 to 1 measured on 2026-12-24, and 128 MB when
# nearly every visitor is another one.
MAX_COMPRESSED_BYTES = 130_000_000

# build_journeys recomputes these from the retained source facts on every load.
_DERIVED_DAILY = frozenset(('account_fingerprint', 'anonymous_fingerprint', 'identity_link_status',
    'utm_source', 'utm_medium', 'utm_campaign', 'landing_path', 'creative_id', 'experiment_id',
    'experiment_cell_id'))


def checkpoint_facts(state):
    return {**state, 'daily': [{k: v for k, v in row.items() if k not in _DERIVED_DAILY}
                               for row in state['daily']]}


def ingest_payloads(rows):
    batch = []
    size = 2  # JSON array brackets
    for row in rows:
        item = json.dumps(row, separators=(',', ':'), allow_nan=False).encode('ascii')
        if len(item) + 2 > INGEST_BYTES:
            raise ValueError('Single growth row exceeds ingest byte budget')
        if batch and (len(batch) == INGEST_BATCH or size + 1 + len(item) > INGEST_BYTES):
            yield len(batch), b'[' + b','.join(batch) + b']'
            batch, size = [], 2
        size += bool(batch) + len(item)
        batch.append(item)
    if batch:
        yield len(batch), b'[' + b','.join(batch) + b']'


def checkpoint_chunks(value):
    """Use the C encoder on bounded records, not on the entire retained history."""
    encoder = json.JSONEncoder(separators=(',', ':'), ensure_ascii=True)
    if not isinstance(value, dict) or not all(type(k) is str for k in value):
        yield from encoder.iterencode(value)
        return
    yield '{'
    for i, (key, part) in enumerate(value.items()):
        yield (',' if i else '') + encoder.encode(key) + ':'
        if key in {'events', 'daily', 'billing_owners', 'gateway_audits'} and isinstance(part, list):
            yield '['
            for n, row in enumerate(part):
                if n:
                    yield ','
                # Unusual, nested or large records retain the streaming path.
                if (type(row) is list and 0 < len(row) <= 81 and type(row[0]) is int and all(
                    type(v) is str and len(v) <= 512 or type(v) in (int, float, bool, type(None))
                    for v in row
                )) or type(row) is dict and len(row) <= 80 and all(
                    type(k) is str and len(k) <= 80 and
                    (type(v) is str and len(v) <= 512 or type(v) in (int, float, bool, type(None)))
                    for k, v in row.items()
                ):
                    yield encoder.encode(row)
                else:
                    yield from encoder.iterencode(row)
            yield ']'
        elif key == 'hashes' and type(part) is dict and all(
                type(k) is str and type(v) is str and len(k) == len(v) == 64 for k, v in part.items()):
            yield '{'
            items = iter(part.items())
            separator = ''
            while chunk := dict(islice(items, 128)):
                yield separator + encoder.encode(chunk)[1:-1]
                separator = ','
            yield '}'
        else:
            yield from encoder.iterencode(part)
    yield '}'


def pack_checkpoint(value):
    """Write the existing gzip/JSON format without simultaneous full JSON text and bytes."""
    packed = streams.BytesIO()
    size = 0
    parts = []
    pending = 0
    with gzip.GzipFile(fileobj=packed, mode='wb', compresslevel=3, mtime=0) as dest:
        for part in checkpoint_chunks(value):
            size += len(part)  # ASCII JSON: characters and bytes have identical lengths.
            if size > MAX_STATE_BYTES:
                raise ValueError('State size limit exceeded')
            parts.append(part)
            pending += len(part)
            if pending >= 64 * 1024:
                dest.write(''.join(parts).encode('ascii'))
                parts.clear()
                pending = 0
                if packed.tell() > MAX_COMPRESSED_BYTES:
                    raise ValueError('Compressed state limit exceeded')
        if parts:
            dest.write(''.join(parts).encode('ascii'))
    if packed.tell() > MAX_COMPRESSED_BYTES:
        raise ValueError('Compressed state limit exceeded')
    return packed.getvalue(), size


def complete(result):
    status = result.get('status', {})
    if status.get('isPartial') or status.get('isEstimate') or any(
        x.get('code') in {'default_limit_warning', 'max_limit_warning'}
        for x in status.get('messages', [])
    ):
        raise ValueError('Incomplete Axiom source result')
    return m.rows(result)


def unpack_checkpoint_with_size(data):
    if len(data) > MAX_COMPRESSED_BYTES:
        raise ValueError('Compressed state limit exceeded')
    with gzip.GzipFile(fileobj=streams.BytesIO(data)) as src:
        raw = src.read(MAX_STATE_BYTES + 1)
    if len(raw) > MAX_STATE_BYTES:
        raise ValueError('State size limit exceeded')
    return json.loads(raw), len(raw)


def unpack_checkpoint(data):
    return unpack_checkpoint_with_size(data)[0]


def project(row, source):
    return m.project_event(row, source=source)


def content_hash(row):
    # Progress timestamps must not cause every unchanged journey to be reingested.
    body = {k: v for k, v in row.items() if k not in {'exported_at', 'observed_through', 'billing_owner_observed_at'}}
    return m.digest(json.dumps(body, sort_keys=True, separators=(',', ':')))


def _billing_directory_observed_at(owners):
    stamps = [m.date(row['billing_owner_observed_at']) for row in owners if row.get('billing_owner_observed_at')]
    return max(stamps) if stamps else None


def _billing_directory_stale_since(value):
    """When what a saved state has of the directory was too old, or None if it cannot say.

    That is an hour after its rows' own time, or after its last healthy read if
    that was earlier: rows that are old whenever they come are not newer for
    coming again. So a read that fails, one that gives old rows, and a run that
    reads nothing all count from the same moment."""
    known = [_billing_directory_observed_at(value.get('billing_owners', ()))]
    if value.get('billing_directory_read_at'):
        known.append(m.date(value['billing_directory_read_at']))
    known = [at for at in known if at is not None]
    return min(known) + MAX_BILLING_DIRECTORY_AGE if known else None


def _billing_directory_log(value, run_at):
    """Logged billing-directory freshness for all statuses; never mutates the saved state."""
    status = value.get('billing_owner_status')
    if not status:
        return {}
    if os.environ.get('GROWTH_BILLING_OWNERS_ENABLED') != 'true':
        # A run that only replans saves the state of the last one that read it.
        return {'billing_owner_status': 'disabled'}
    if status == 'current':
        observed = _billing_directory_observed_at(value.get('billing_owners', ()))
        if observed is None or run_at - observed <= MAX_BILLING_DIRECTORY_AGE:
            return {'billing_owner_status': 'current', 'billing_directory_stale_seconds': 0}
        status = 'stale'
    fields = {'billing_owner_status': status}
    stale_since = _billing_directory_stale_since(value)
    if status in {'stale', 'unavailable'} and stale_since is not None:
        fields['billing_directory_stale_seconds'] = max(0, int((run_at - stale_since).total_seconds()))
    return fields


def collect_gateway(state, io, now, end, journeys, daily, owners):
    """Replay complete windows only, within the original per-run source budget."""
    candidates = {}

    def project_audits(checkpoint, audits, observed_through):
        updated = copy.deepcopy(journeys)
        attempts = gateway_attempts.snapshots(audits, updated, observed_through)
        attempts = gateway_attempts.pre_activation_attempts(attempts, daily, updated)
        if owners is not None:
            m.link_billing_accounts(attempts, owners, updated)
        gateway_attempts.link_first_attempts(updated, attempts)
        gateway_attempts.preserve_milestones(checkpoint, updated)
        return updated, attempts

    status = 'unavailable'
    complete_windows = 0
    try:
        # Preserve evidence already in a stalled checkpoint before any pruning.
        updated, attempts = project_audits(state, state.get('gateway_audits', []),
            m.date(state.get('gateway_watermark', end.isoformat())))
        journeys[:] = updated
        candidates.update({r['event_id']: r for r in attempts})
        for _ in range(MAX_GATEWAY_WINDOWS):
            checkpoint = dict(state)
            audits = gateway_attempts.collect(checkpoint, io, now, end)
            observed = m.date(checkpoint['gateway_watermark'])
            updated, attempts = project_audits(checkpoint, audits, observed)
            state.update(gateway_audits=checkpoint['gateway_audits'],
                         gateway_watermark=checkpoint['gateway_watermark'],
                         gateway_settled_through=checkpoint['gateway_settled_through'],
                         gateway_milestones=checkpoint['gateway_milestones'])
            journeys[:] = updated
            candidates.update({r['event_id']: r for r in attempts})
            complete_windows += 1
            status = 'current' if observed >= end else 'catching_up'
            if status == 'current':
                state.pop('gateway_recovery_seconds', None)
                break
        if complete_windows == MAX_GATEWAY_WINDOWS and 'gateway_recovery_seconds' in state:
            state['gateway_recovery_seconds'] = min(int(gateway_attempts.RECOVERY_STEP.total_seconds()),
                                                    2 * state['gateway_recovery_seconds'])
    except Exception as exc:  # noqa: BLE001 - acquisition keeps running during audit-source failure.
        # A partial window never advances its cursor. Earlier complete windows
        # may commit, but only after the shared ingest and checkpoint succeed.
        if isinstance(exc, gateway_attempts.DenseHistoricalWindow) and not complete_windows:
            # A full, fresh budget failed. Persist only a narrower query plan, never partial rows.
            state['gateway_recovery_seconds'] = exc.retry_seconds
            print(json.dumps({'event': 'growth.gateway_replanned', 'retry_seconds': exc.retry_seconds}))
        if not isinstance(exc, gateway_attempts.AuditBudgetExceeded):
            status = 'unavailable'
        print(json.dumps({'event': 'growth.gateway_collection_failed',
                          'error_class': type(exc).__name__,
                          'failed_at': failed_at(exc)}), flush=True)
    return list(candidates.values()), status


def prepare_cycle(state, io, now):
    # Historical event and audit rows are immutable. Usage rows below are
    # copy-on-write because attribution annotates them during projection.
    state = dict(state)
    previous = m.date(state['watermark'])
    end = min(now - dt.timedelta(minutes=1), previous + dt.timedelta(days=1))
    if previous < now - dt.timedelta(days=29):
        raise ValueError('Watermark older than source retention; explicit recovery required')
    if end <= previous:
        return state, None
    repair = state.get('repair_day') != now.date().isoformat()
    if state.get('source_windows'):
        start, source_end, end, incoming, fresh_daily, replaced = windows.read(state, io, previous, end, now)
    else:
        start = previous - dt.timedelta(hours=24 if repair else 1)
        source_end = end
        incoming = io.events(start, end)
        if len(incoming) > m.MAX_ROWS:
            raise windows.Capacity('events', 'Event budget exceeded')
        usage_start = (end - dt.timedelta(days=30 if repair else 1)).replace(
            hour=0, minute=0, second=0, microsecond=0)
        fresh_daily = io.usage(usage_start, end)
        def replaced(row):
            return m.date(row['_time']) >= usage_start
        state['repair_day'] = now.date().isoformat()
    cutoff = now - dt.timedelta(days=365)
    events = {r['event_id']: r for r in state['events'] if m.date(r['_time']) >= cutoff}
    for row in incoming:
        if not start <= m.date(row['_time']) < source_end:
            raise ValueError('Event outside requested interval')
        # Preserve previously recovered domain evidence on an overlapping refresh.
        prior = events.get(row['event_id'], {})
        if not row.get('customer_domain') and prior.get('customer_domain') and (
                not row.get('account_fingerprint') or row.get('account_fingerprint') == prior.get('account_fingerprint')):
            for key in ('customer_domain', 'domain_observed_at', 'customer_domain_basis', 'customer_domain_verified'):
                if key in prior:
                    row[key] = prior[key]
        for key in ('first_referrer_domain', *m.IDENTITY_FIELDS):
            if prior.get(key) and (not row.get(key) or row.get(key) == 'not_linked'):
                row[key] = prior[key]
        events[row['event_id']] = row
    if len(events) > MAX_EVENTS:
        raise ValueError('State bound reached; partition before continuing')
    daily = {r['event_id']: dict(r) for r in state['daily'] if cutoff <= m.date(r['_time']) and not replaced(r)}
    daily.update({r['event_id']: r for r in fresh_daily})
    if len(daily) > MAX_DAILY:
        raise ValueError('Usage state bound reached')
    daily_rows = list(daily.values())
    journeys = m.build_journeys(list(events.values()), daily_rows, end)
    owners = None
    billing_status = 'disabled'
    if os.environ.get('GROWTH_BILLING_OWNERS_ENABLED') == 'true':
        try:
            owners = io.billing_owners()
            observed = _billing_directory_observed_at(owners)
            m.link_billing_accounts(daily_rows, owners, journeys)
            state['billing_owners'] = owners
            if observed is not None and -MAX_BILLING_DIRECTORY_FUTURE <= now - observed <= MAX_BILLING_DIRECTORY_AGE:
                state['billing_directory_read_at'] = now.isoformat()
                billing_status = 'current'
            else:
                billing_status = 'stale' if owners else 'unavailable'
        except Exception as exc:  # noqa: BLE001 - a directory outage must not stop conversion export.
            owners = state.get('billing_owners', [])
            m.link_billing_accounts(daily_rows, owners, journeys)
            billing_status = 'stale' if owners else 'unavailable'
            print(json.dumps({'event': 'growth.billing_directory_failed',
                              'error_class': type(exc).__name__,
                              'failed_at': failed_at(exc)}), flush=True)
    gateway_status = 'disabled'
    attempts = []
    if os.environ.get('GROWTH_GATEWAY_ATTEMPTS_ENABLED') == 'true':
        attempts, gateway_status = collect_gateway(state, io, now, end, journeys, daily_rows, owners)
    gateway_attempts.preserve_milestones(state, journeys)
    def projected():
        candidates = chain(events.values(), daily_rows, journeys, attempts)
        return m.with_verified_domains(events.values(), journeys, candidates)

    prior = state['hashes']
    hashes = {row['event_id']: content_hash(row) for row in projected()}
    count = sum(prior.get(key) != digest for key, digest in hashes.items())
    heartbeat = {'_time': now.isoformat(), 'event': 'growth.sync_completed',
                 'event_id': m.digest('sync:' + end.isoformat()),
                 'exported_at': now.isoformat(), 'observed_through': end.isoformat(),
                 'event_rows': len(events), 'usage_rows': len(daily_rows),
                 'journey_rows': len(journeys), 'changed_rows': count,
                 'source': 'scheduled_incremental', 'cloud_scope': 'gcp',
                 'schema_version': 6, 'gateway_status': gateway_status,
                 'billing_owner_status': billing_status,
                 'gateway_observed_through': state.get('gateway_watermark'),
                 'billing_owners_observed_through': max((r.get('billing_owner_observed_at', '') for r in owners or []), default='')}
    state.update(events=list(events.values()), daily=daily_rows, hashes=hashes, billing_owner_status=billing_status,
                 watermark=end.isoformat())
    # Check the exact bytes that will be committed before the first irreversible send.
    # Replay the in-memory projection, not the sources; retain only one delivery batch.
    if preflight := getattr(io, 'preflight_checkpoint', None):
        preflight(state)
    if count:
        changed = ({**row, 'exported_at': now.isoformat()} for row in projected()
                   if prior.get(row['event_id']) != hashes[row['event_id']])
        while batch := list(islice(changed, INGEST_BATCH)):
            io.ingest(batch)
    if plan := state.get('source_windows'):
        heartbeat.update(source_window_mode='segmented', acquisition_repair_next=plan['event_next'],
                         usage_repair_next=plan['usage_next'], usage_live_day=plan.get('last_live_usage_day'))
        heartbeat['event_id'] = m.digest('sync:' + now.isoformat() + ':' + end.isoformat())
    return state, heartbeat


def cycle(state, io, now, *, generation):
    """Publish success only after accepted data AND a durable compare-and-swap."""
    try:
        updated, heartbeat = prepare_cycle(state, io, now)
    except windows.Capacity as exc:
        updated = {**state, 'source_windows': windows.narrower(state.get('source_windows'),
                                                               m.date(state['watermark']), exc)}
        io.save('state.json.gz', updated, generation, now=now, replanned=True)
        print(json.dumps({'event': 'growth.source_replanned', 'source': exc.source,
                          'observed_through': state['watermark']}), flush=True)
        return updated, 0
    if heartbeat is None:
        return updated, 0
    io.save('state.json.gz', updated, generation, now=now)
    io.ingest([heartbeat])
    return updated, heartbeat['changed_rows']


class Sources:
    def __init__(self):
        self.http = httpx.Client(timeout=60, follow_redirects=False)
        self.credentials, _ = google.auth.default(scopes=['https://www.googleapis.com/auth/cloud-platform'])
        self.project = os.environ.get('GOOGLE_CLOUD_PROJECT', 'quill-cloud-proxy')
        self.bucket = os.environ['GROWTH_STATE_BUCKET']
        self.headers = {'Authorization': 'Bearer ' + os.environ['GROWTH_AXIOM_TOKEN']}
        self.edge = 'https://' + m.EDGE_REGION

    def google(self, method, url, **kwargs):
        if not self.credentials.valid:
            self.credentials.refresh(Request())
        return self.checked(self.http.request(method, url, headers={
            'Authorization': 'Bearer ' + self.credentials.token}, **kwargs))

    @staticmethod
    def checked(response):
        if response.status_code >= 400:
            # Do not log response bodies, request headers, source rows or credentials.
            print(json.dumps({'event': 'growth.upstream_failed',
                              'upstream': response.request.url.host,
                              'http_status': response.status_code}), flush=True)
            raise RuntimeError(f'Analytics upstream HTTP {response.status_code}')
        return response

    def query(self, apl, start, end):
        result = self.checked(self.http.post(self.edge + '/v1/query/_apl?format=tabular',
            headers=self.headers, json={'apl': apl, 'startTime': start.isoformat(),
                                       'endTime': end.isoformat()})).json()
        return complete(result)

    def events(self, start, end):
        # Recovery deploys must not opt a dataset into raw website IP collection.
        fields = tuple(f for f in m.FIELDS if f != 'website_client_ip'
                       or os.environ.get('GROWTH_WEBSITE_IP_ENABLED') == 'true')
        def default(field):
            if field == 'customer_domain_verified':
                return 'false'
            return '0' if field in {'amount_microdollars', 'http_status', 'elapsed_ms'} else "''"
        projection = ', '.join(f"{f}=column_ifexists('{f}', {default(f)})" for f in fields)
        filters = ','.join(repr(e) for e in sorted(m.CONVERSION_EVENTS))
        base = f"['{m.SOURCE_DATASET}'] | where event in ({filters})"
        pending, rows, queries = [(start, end)], [], 0
        while pending:
            left, right = pending.pop()
            queries += 2
            if queries > 126:
                raise windows.Capacity('events', 'Query budget exceeded')
            count = self.query(base + ' | summarize n=count()', left, right)[0]['n']
            if count >= 1000:
                if right - left < dt.timedelta(seconds=1):
                    raise windows.Capacity('events', 'Source too dense for bounded query')
                mid = left + (right - left)/2
                pending.extend([(left, mid), (mid, right)])
                continue
            batch = self.query(base + f' | project _time, {projection} | take 1000', left, right)
            if len(batch) != count:
                raise ValueError('Source changed or truncated; retry window')
            rows.extend(project(row, 'axiom') for row in batch)
            if len(rows) > m.MAX_ROWS:
                raise windows.Capacity('events', 'Source row cap exceeded')
        browser = ' OR '.join(f'jsonPayload.event="{e}"' for e in sorted(m.BROWSER_EVENTS))
        log_filter = ('resource.type="cloud_run_revision" '
            f'{m.ACQUISITION_SERVICE_FILTER} '
            f'({browser}) timestamp>="{start.isoformat()}" timestamp<"{end.isoformat()}"')
        view = f'projects/{self.project}/locations/global/buckets/tr-growth-source/views/_AllLogs'
        body = {'resourceNames': [view], 'filter': log_filter,
                'pageSize': 1000, 'orderBy': 'timestamp asc'}
        for _ in range(25):
            result = self.google('POST', 'https://logging.googleapis.com/v2/entries:list', json=body).json()
            for entry in result.get('entries', []):
                raw = entry['jsonPayload']
                row = {f: raw.get(f) for f in fields}
                rows.append(project({**row, '_time': entry['timestamp']}, 'cloud_logging'))
            if len(rows) > m.MAX_ROWS:
                raise windows.Capacity('events', 'Source row cap exceeded')
            if not result.get('nextPageToken'):
                return rows
            body['pageToken'] = result['nextPageToken']
        raise windows.Capacity('events', 'Cloud Logging pagination budget exceeded')

    def usage(self, start, end, *, bucket=(0, windows.SPACE)):
        lo, hi = bucket
        if not (isinstance(lo, int) and isinstance(hi, int) and 0 <= lo < hi <= windows.SPACE):
            raise ValueError('Invalid usage shard interval')
        extra = ''
        if bucket != (0, windows.SPACE):
            # Same first two big-endian SHA bytes as windows.usage_bucket.
            b = "lower(substring(hex(SHA256(concat(workspace_fingerprint, ':', model, ':', provider))), 1, 4))"
            extra = f" AND {b} >= '{lo:04x}'"
            if hi < windows.SPACE:
                extra += f" AND {b} < '{hi:04x}'"
        sql = f"""SELECT toString(day, 'UTC') AS usage_day, workspace_fingerprint,
        marketing_workspace_fingerprint, model, provider, successful_calls,
        input_tokens, output_tokens, usage_microdollars,
        toString(first_call_at, 'UTC') AS first_call_at, toString(last_call_at, 'UTC') AS last_call_at
        FROM tr.growth_daily_usage
        WHERE day >= toDateTime('{start:%Y-%m-%d %H:%M:%S}', 'UTC')
        AND day < toStartOfDay(toDateTime('{end:%Y-%m-%d %H:%M:%S}', 'UTC')) + INTERVAL 1 DAY
        {extra} LIMIT 50001 FORMAT JSONEachRow"""  # noqa: S608 - bounded integers and aware datetime values only.
        result = self.checked(self.http.post('http://10.128.0.96:8123', content=sql,
            auth=('tr_growth_read', os.environ['GROWTH_CH_PASSWORD']),
            params={'readonly': 1, 'max_execution_time': 45, 'max_threads': 2,
                    'max_memory_usage': 536870912})).text
        values = [json.loads(line) for line in result.splitlines() if line]
        if len(values) > 50000:
            raise windows.Capacity('usage', 'ClickHouse aggregate cap exceeded')
        for row in values:
            for f in ('successful_calls', 'input_tokens', 'output_tokens', 'usage_microdollars'):
                row[f] = int(row[f])
            row['_time'] = row.pop('usage_day').replace(' ', 'T') + 'Z'
            for f in ('first_call_at', 'last_call_at'):
                row[f] = row[f].replace(' ', 'T') + 'Z'
            row.update(event='growth.daily_usage', record_type='daily_usage_snapshot',
                       source='clickhouse_gcp', schema_version=3)
            row['event_id'] = m.digest('|'.join(str(row[k]) for k in
                ('event', '_time', 'workspace_fingerprint', 'model', 'provider')))
        return values

    def gateway_audits(self, start, end):
        if not hasattr(self, 'gateway_deadline'):
            self.gateway_deadline = time.monotonic() + GATEWAY_SECONDS
            self.gateway_pages = 0
        view = f'projects/{self.project}/locations/global/buckets/tr-growth-source/views/_AllLogs'
        body = {'resourceNames': [view], 'filter': gateway_attempts.window_filter(start, end),
                'pageSize': 1000, 'orderBy': 'timestamp asc'}
        rows = []
        while self.gateway_pages < MAX_GATEWAY_PAGES:
            remaining = self.gateway_deadline - time.monotonic()
            if remaining <= 0:
                raise gateway_attempts.AuditBudgetExceeded('Gateway audit time budget exceeded')
            self.gateway_pages += 1
            result = self.google('POST', 'https://logging.googleapis.com/v2/entries:list',
                                 json=body, timeout=min(10, remaining)).json()
            for entry in result.get('entries', []):
                row = gateway_attempts.project(entry)
                if row is not None:
                    rows.append(row)
            if not result.get('nextPageToken'):
                return rows
            body['pageToken'] = result['nextPageToken']
        raise gateway_attempts.AuditBudgetExceeded('Gateway audit pagination budget exceeded')

    def billing_owners(self):
        sql = f"""SELECT workspace_fingerprint, billing_account_fingerprint,
            toString(billing_owner_observed_at, 'UTC') AS billing_owner_observed_at
            FROM tr.growth_billing_owners LIMIT {MAX_BILLING_OWNERS + 1} FORMAT JSONEachRow"""  # noqa: S608 - constant cap.
        # readonly=1 locks settings. Keep the role's server-enforced resource
        # caps instead of trying to override them through HTTP query parameters.
        result = self.checked(self.http.post('http://10.128.0.96:8123', content=sql,
            auth=('tr_growth_read', os.environ['GROWTH_CH_PASSWORD']),
            params={'readonly': 1})).text
        rows = [json.loads(line) for line in result.splitlines() if line]
        if len(rows) > MAX_BILLING_OWNERS:
            raise ValueError('Billing owner row cap exceeded')
        for row in rows:
            row['billing_owner_observed_at'] = row['billing_owner_observed_at'].replace(' ', 'T') + 'Z'
        return rows

    def ingest(self, values):
        forbidden = {'email', 'workspace_id', 'user_id', 'api_key', 'prompt', 'output',
                     'body', 'request', 'headers', 'ip', 'textPayload', 'jsonPayload'}
        for row in values:
            if forbidden.intersection(row):
                raise ValueError('Private field in growth projection')
            for key, value in row.items():
                if key.endswith('_fingerprint') and value and not m.HASH.fullmatch(str(value)):
                    raise ValueError('Invalid growth fingerprint')
        for count, body in ingest_payloads(values):
            headers = {**self.headers, 'Content-Type': 'application/json'}
            if len(body) >= 4096:
                body = gzip.compress(body, compresslevel=1, mtime=0)
                headers['Content-Encoding'] = 'gzip'
            result = self.checked(self.http.post(self.edge + '/v1/ingest/' + m.DATASET,
                                  headers=headers, content=body)).json()
            if result.get('failed') != 0 or result.get('ingested') != count:
                raise ValueError('Axiom did not accept the complete batch')

    def read_wire(self, name):
        path = f'https://storage.googleapis.com/storage/v1/b/{self.bucket}/o/{quote(name, safe="")}'
        meta = self.google('GET', path).json()
        if int(meta['size']) > MAX_COMPRESSED_BYTES:
            raise ValueError('Compressed state limit exceeded')
        data = self.google('GET', path, params={'alt': 'media', 'generation': meta['generation']}).content
        if len(data) != int(meta['size']):
            raise ValueError('Checkpoint download size mismatch')
        return data, meta['generation']

    def load(self, name):
        data, generation = self.read_wire(name)
        state = unpack_checkpoint(data)
        if name == 'state.json.gz':
            self.compact_index = checkpoint_index.MARKER in state
            state = checkpoint_index.expand(state)
        return state, generation

    def write_wire(self, name, data, generation):
        if len(data) > MAX_COMPRESSED_BYTES:
            raise ValueError('Compressed state limit exceeded')
        result = self.google('POST', f'https://storage.googleapis.com/upload/storage/v1/b/{self.bucket}/o',
            params={'name': name, 'uploadType': 'media', 'ifGenerationMatch': generation},
            content=data).json()
        return result['generation']

    def preflight_checkpoint(self, value):
        started = time.monotonic()
        physical = checkpoint_facts(value)
        if self.compact_index:
            physical = checkpoint_index.compact_rows(physical)
        data, raw_size = pack_checkpoint(physical)
        pack_ms = round(1000 * (time.monotonic() - started))
        self._prepared = (value, data, raw_size, pack_ms)

    def save(self, name, value, generation, *, now=None, replanned=False):
        if name == 'state.json.gz':
            pending = getattr(self, '_prepared', None)
            if pending is None or pending[0] is not value:
                self.preflight_checkpoint(value)
            _, data, raw_size, pack_ms = self._prepared
            self._prepared = None
        else:
            data, _ = pack_checkpoint(value)
        version = self.write_wire(name, data, generation)
        if name == 'state.json.gz':
            events, daily = len(value['events']), len(value['daily'])
            # Track every state and collector ceiling; limiting_resource names the nearest one.
            ratios = {
                'state_bytes': raw_size / MAX_STATE_BYTES,
                'compressed_bytes': len(data) / MAX_COMPRESSED_BYTES,
                'events': events / MAX_EVENTS,
                'usage': daily / MAX_DAILY,
                'hashes': len(value.get('hashes', ())) / checkpoint_index.MAX_HASHES,
                'gateway_milestones': len(value.get('gateway_milestones', ())) / gateway_attempts.MAX_MILESTONES,
                'gateway_audits': len(value.get('gateway_audits', ())) / gateway_attempts.MAX_AUDITS,
                'billing_owners': len(value.get('billing_owners', ())) / MAX_BILLING_OWNERS,
            }
            limiting, utilization = max(ratios.items(), key=lambda item: item[1])
            watermark = m.date(value['watermark'])
            run_at = dt.datetime.now(dt.UTC) if now is None else now
            record = {
                'event': 'growth.checkpoint_committed',
                'severity': 'WARNING' if utilization >= 0.7 else 'INFO',
                'observed_through': value['watermark'], 'state_bytes': raw_size,
                'checkpoint_format': 'compact_rows_v3' if self.compact_index else 'inline',
                'checkpoint_pack_ms': pack_ms,
                'compressed_bytes': len(data), 'event_rows': events,
                'usage_rows': daily, 'max_limit_pct': math.floor(1000 * utilization) / 10,
                'limiting_resource': limiting,
            }
            if replanned:
                record['replanned'] = True
            if os.environ.get('GROWTH_GATEWAY_ATTEMPTS_ENABLED') == 'true' and value.get('gateway_watermark'):
                gateway_mark = m.date(value['gateway_watermark'])
                record['gateway_lag_seconds'] = (
                    max(0, int((run_at - gateway_mark).total_seconds()))
                    if gateway_mark < watermark else 0
                )
            record.update(_billing_directory_log(value, run_at))
            print(json.dumps(record), flush=True)
        return version


def failed_at(exc):
    """Where it failed, as code positions. An error's text can hold row data; it is never logged."""
    here = os.path.dirname(__file__)
    ours = [(frame.f_code, line) for frame, line in traceback.walk_tb(exc.__traceback__)
            if os.path.dirname(frame.f_code.co_filename) == here]
    return [f'{os.path.basename(code.co_filename)}:{line} {code.co_name}' for code, line in ours[-3:]]


def main(*, utcnow=lambda: dt.datetime.now(dt.UTC)):
    started = time.monotonic()
    io = Sources()
    now = utcnow()
    lock, version = io.load('lock.json.gz')
    if m.date(lock['until']) > now:
        print(json.dumps({'event': 'growth.sync_skipped', 'reason': 'lease_active'}))
        return
    version = io.save('lock.json.gz', {'until': (now + LEASE).isoformat()}, version)
    try:
        state, generation = io.load('state.json.gz')
        reference = writer_witness.Reference(io)
        updated, changed = cycle(state, reference, now, generation=generation)
        if reference.ack:
            # The receipt is ancillary and is emitted only after both sink
            # acknowledgement and checkpoint CAS. Never retry a committed cycle for it.
            try:
                print(json.dumps(reference.receipt(generation, updated)), flush=True)
            except (TypeError, KeyError, ValueError, OverflowError):
                print(json.dumps({'event': 'growth.writer_reference_incomplete'}), flush=True)
        event = 'growth.sync_success' if updated.get('watermark') != state.get('watermark') else 'growth.sync_no_forward_progress'
        print(json.dumps({'event': event, 'changed_rows': changed,
                          'observed_through': updated['watermark'],
                          'seconds': round(time.monotonic()-started, 2)}))
    finally:
        io.save('lock.json.gz', {'until': now.isoformat()}, version)


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        try:
            print(json.dumps({'severity': 'ERROR', 'event': 'growth.sync_failed',
                              'error_type': type(exc).__name__, 'failed_at': failed_at(exc)}), flush=True)
        finally:
            # However the line above ends, no traceback shows the error's text.
            raise SystemExit(1) from None
