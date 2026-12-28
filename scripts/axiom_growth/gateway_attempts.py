"""Project existing gateway audits into content-free, matched HTTP attempts.

This is an off-path GCP collector, not a new inference logger. HTTP 200 is
deliberately not called a successful generation: a stream can fail after headers.
"""
import datetime as dt
import json
import re
import shlex
from collections import defaultdict

from scripts.axiom_growth import model as m

ROUTES = ('/v1/chat/completions', '/v1/responses', '/v1/messages',
          '/v1/embeddings', '/v1/images/generations', '/v1/audio/speech')
# A run's pages hold seven minutes of at most ~2,850 audits each, and the
# checkpoint keeps up to fifteen minutes of them (KEPT and the window).
MAX_AUDITS = 50_000
RETENTION_DAYS = 3
# Each window near the present reads this much of the time before it again, for late
# deliveries. A window ends a minute before its run, so whatever comes within three
# minutes is found; the latest of the 58 days to 2026-12-28 came after 78 seconds.
# What is read again counts against a run's budget: with ten minutes, a burst let a
# run read one window, or none, and the cursor fell an hour behind.
OVERLAP = dt.timedelta(minutes=2)
# How long a completed pair stays in the checkpoint behind the cursor. A request
# refused before its workspace was known is attributed by another one of the same
# credential within this time, and an earlier release, which reads this far back,
# finds no end without its start.
KEPT = dt.timedelta(minutes=10)
MAX_MILESTONES = 50_000
RECOVERY_STEP = dt.timedelta(minutes=5)
# History read when it was this old is final, and replay never reaches back into
# it (gateway_settled_through): at 2026-09-28 density an overlap of ten minutes
# alone was ~14,500 audits, so no historical window fit the source budget and the
# cursor never moved. A window too dense to be read with its overlap waits until
# it is this old, so this stays well under the hour of the lag's alert.
SETTLED = dt.timedelta(minutes=20)
# The Confidential Space launcher wrote the line as MESSAGE until the image
# that VMs picked up on 2026-10-06; it now writes message. History needs both.
MESSAGE_FIELDS = ('message', 'MESSAGE')
# Replay never starts before the sink began routing message (2026-10-29
# 20:43Z). Before it, 2026-10-06 onward was never routed, and walking the
# 2026-09-28..10-06 remainder at the source budget would take days for
# month-old analytics, so that span joins the recorded coverage gap.
REPLAY_FLOOR = dt.datetime(2026, 10, 29, 20, 40, tzinfo=dt.UTC)
SOURCE_RETENTION_DAYS = 90


class AuditBudgetExceeded(ValueError):
    """The current window is incomplete; retry it on the next execution."""


class DenseHistoricalWindow(AuditBudgetExceeded):
    def __init__(self, seconds: int):
        super().__init__('Complete historical audit slice exceeded the read budget')
        self.retry_seconds = max(1, seconds // 2)


FRAME_EVENT = 'growth.gateway_attempt_v1'
FRAME_SERVICES = ('trusted-router', 'trusted-router-internal')
FINGERPRINTS = ('workspace_fingerprint', 'marketing_workspace_fingerprint', 'credential_fingerprint')


def _legacy_filter():
    def field(name):
        names = ' OR '.join(f'jsonPayload.{name}:' + json.dumps('enclave.request_' + s + ' ')
                           for s in ('start', 'end'))
        routes = ' OR '.join(f'jsonPayload.{name}:' + json.dumps(r) for r in ROUTES)
        return f'(({names}) ({routes}))'
    return 'resource.type="gce_instance" (' + ' OR '.join(map(field, MESSAGE_FIELDS)) + ')'


def _frame_filter():
    services = ' OR '.join(f'resource.labels.service_name="{name}"' for name in FRAME_SERVICES)
    return f'resource.type="cloud_run_revision" ({services}) jsonPayload.event="{FRAME_EVENT}"'


def source_filter():
    return f'(({_legacy_filter()}) OR ({_frame_filter()}))'


def window_filter(start, end):
    old = f'{_legacy_filter()} timestamp>="{start.isoformat()}" timestamp<"{end.isoformat()}"'
    # Received batches can straddle a window. Bound the indexed Logging time
    # as well as selecting by occurrence time; the receiver enforces freshness.
    early, late = start - dt.timedelta(minutes=1), end + dt.timedelta(minutes=11)
    new = (f'{_frame_filter()} timestamp>="{early.isoformat()}" timestamp<"{late.isoformat()}" '
           f'jsonPayload.at_ms>={-(-micros(start) // 1000)} jsonPayload.at_ms<{-(-micros(end) // 1000)}')
    return f'(({old}) OR ({new}))'


def micros(value):
    return (value - dt.datetime(1970, 1, 1, tzinfo=dt.UTC)) // dt.timedelta(microseconds=1)


def _project_frame(entry, payload):
    resource = entry.get('resource') or {}
    if (resource.get('type') != 'cloud_run_revision'
            or resource.get('labels', {}).get('service_name') not in FRAME_SERVICES
            or set(payload) != {'event', 'route', 'stage', 'attempt_id', 'at_ms',
                                'http_status', 'elapsed_ms', *FINGERPRINTS}):
        return None
    stage, attempt, at = payload['stage'], payload['attempt_id'], payload['at_ms']
    status, elapsed = payload['http_status'], payload['elapsed_ms']
    if (stage not in ('start', 'end') or payload['route'] not in ROUTES
            or not isinstance(attempt, str) or not m.HASH.fullmatch(attempt)
            or type(at) is not int or not 946684800000 <= at <= 4102444800000
            or type(status) is not int or not (status == 0 or 100 <= status <= 599)
            or type(elapsed) is not int or not 0 <= elapsed <= 86400000
            or any(not isinstance(payload[k], str) or (payload[k] and not m.HASH.fullmatch(payload[k]))
                   for k in FINGERPRINTS)
            or bool(payload[FINGERPRINTS[0]]) != bool(payload[FINGERPRINTS[1]])
            or (stage == 'start' and (status or elapsed or payload[FINGERPRINTS[0]]))):
        return None
    when = dt.datetime(1970, 1, 1, tzinfo=dt.UTC) + dt.timedelta(milliseconds=at)
    row = {'_time': when.isoformat(), 'stage': stage, 'route': payload['route'], 'cloud_scope': 'gcp',
           'attempt_id': attempt, 'event_id': m.digest(attempt + ':' + stage),
           **{k: payload[k] for k in FINGERPRINTS}}
    if stage == 'end':
        row.update(http_status=status, elapsed_ms=elapsed)
    return row


def project(entry):
    """Discard the entire operational payload after selecting fixed metadata."""
    payload = entry.get('jsonPayload', {})
    if payload.get('event') == FRAME_EVENT:
        return _project_frame(entry, payload)
    message, match = '', None
    for field in MESSAGE_FIELDS:
        value = payload.get(field)
        if isinstance(value, str) and (match := re.search(r'\benclave\.request_(start|end) ', value)):
            message = value
            break
    if not match or len(message) > 8192:
        return None
    try:
        fields = dict(part.split('=', 1) for part in shlex.split(message[match.end():]))
    except ValueError:
        return None
    if fields.get('route') not in ROUTES or fields.get('method') != 'POST':
        return None
    request_id = fields.get('request_log_id', '')
    instance = entry.get('resource', {}).get('labels', {}).get('instance_id', '')
    if not request_id or len(request_id) > 128 or not instance:
        return None
    stage = match[1]
    attempt = m.digest('gateway-attempt:gcp:' + str(instance) + ':' + request_id)
    workspace = fields.get('workspace_id', '')
    credential = fields.get('credential_fingerprint', '')
    row = {'_time': m.timestamp(entry.get('timestamp')), 'stage': stage,
           'attempt_id': attempt, 'event_id': m.digest(attempt + ':' + stage),
           'route': fields['route'], 'cloud_scope': 'gcp',
           'workspace_fingerprint': m.digest(workspace) if workspace else '',
           'marketing_workspace_fingerprint': m.digest('tr-marketing-workspace:' + workspace) if workspace else '',
           'credential_fingerprint': m.digest('tr-marketing-credential:' + credential) if m.HASH.fullmatch(credential) else ''}
    if stage == 'end':
        try:
            status, elapsed = int(fields.get('status', '0')), int(fields.get('elapsed_ms', '0'))
        except ValueError:
            return None
        if status not in range(100, 600) and status != 0 or not 0 <= elapsed <= 86_400_000:
            return None
        row.update(http_status=status, elapsed_ms=elapsed)
    return row


def snapshots(audits, journeys, observed_through):
    grouped = defaultdict(list)
    owners = defaultdict(set)
    credentials = defaultdict(set)
    for j in journeys:
        if j.get('account_fingerprint') and j.get('workspace_fingerprint'):
            owners[j['workspace_fingerprint']].add(j['account_fingerprint'])
    for row in audits:
        grouped[row['attempt_id']].append(row)
        if row.get('credential_fingerprint') and row.get('workspace_fingerprint'):
            credentials[row['credential_fingerprint']].add(row['workspace_fingerprint'])
    result = []
    for attempt, group in grouped.items():
        starts = [r for r in group if r['stage'] == 'start']
        ends = [r for r in group if r['stage'] == 'end']
        start = min(starts, key=lambda r: m.date(r['_time'])) if starts else None
        end = max(ends, key=lambda r: m.date(r['_time'])) if ends else None
        row = end or start
        workspaces = {r['workspace_fingerprint'] for r in group if r['workspace_fingerprint']}
        if not workspaces:
            workspaces = set().union(*(credentials.get(r.get('credential_fingerprint'), set()) for r in group))
        accounts = set().union(*(owners[w] for w in workspaces))
        status = (end or {}).get('http_status', 0)
        conflict = len(workspaces) > 1 or len({r.get('http_status') for r in ends}) > 1
        if start and end and m.date(start['_time']) > m.date(end['_time']):
            conflict = True
        paired = bool(start and end and not conflict)
        outcome = ('conflicting' if conflict else 'missing_start' if not start else
                   'pending' if not end else 'http_error' if status >= 400 else
                   'http_response' if status >= 200 else 'connection_closed')
        result.append({
            '_time': (start or end)['_time'], 'event': 'growth.gateway_attempt',
            'event_id': m.digest('gateway-attempt-snapshot:' + attempt),
            'record_type': 'gateway_attempt_snapshot', 'schema_version': 6,
            'attempt_id': attempt, 'route': row['route'], 'cloud_scope': 'gcp',
            'started_at': start['_time'] if start else None,
            'finished_at': end['_time'] if end else None,
            'http_status': status, 'elapsed_ms': (end or {}).get('elapsed_ms', 0),
            'paired': paired, 'gateway_outcome': outcome,
            'workspace_fingerprint': next(iter(workspaces)) if len(workspaces) == 1 else '',
            'account_fingerprint': next(iter(accounts)) if len(accounts) == 1 and not conflict else '',
            'identity_link_status': 'ambiguous' if len(accounts) > 1 or conflict else 'linked' if accounts else 'orphaned',
            'observed_through': observed_through.isoformat(),
        })
    return result


def collect(state, io, now, end):
    """Short overlap, separate bounded checkpoint. Never fabricate a lost start."""
    previous = m.date(state.get('gateway_watermark', end.isoformat()))
    if previous > end:
        raise ValueError('Gateway audit watermark is ahead of the export target')
    settled = now - SETTLED
    floor = state.get('gateway_settled_through')
    floor = m.date(floor) if floor else None
    if previous < REPLAY_FLOOR <= end:
        previous = floor = REPLAY_FLOOR
    settled_forward = floor == previous and previous + RECOVERY_STEP <= settled
    def before(at, by):
        """That much before it, never into final history."""
        return at - by if floor is None else max(at - by, floor)
    kept = before(previous, KEPT)
    if (floor is None or floor < previous) and previous <= settled:
        # The tail was read near the present and may have had late deliveries
        # since. Re-read only that tail, once, before settled replay continues.
        start, end = before(previous, OVERLAP), previous
    else:
        step = RECOVERY_STEP
        if settled_forward:
            seconds = state.get('gateway_recovery_seconds', int(step.total_seconds()))
            if type(seconds) is not int or not 1 <= seconds <= step.total_seconds():
                raise ValueError('Invalid gateway recovery width')
            step = dt.timedelta(seconds=seconds)
        end = min(end, previous + step)
        start = before(previous, OVERLAP)
    if end <= settled:
        floor = end
    horizon = before(end, KEPT)
    if start < now - dt.timedelta(days=SOURCE_RETENTION_DAYS - 1):
        raise ValueError('Gateway audit backlog exceeds source retention; explicit recovery required')
    try:
        incoming = io.gateway_audits(start, end)
    except AuditBudgetExceeded as exc:
        seconds = int((end - start).total_seconds())
        if settled_forward and start == previous and seconds > 1:
            raise DenseHistoricalWindow(seconds) from exc
        raise
    # Buffer expiry follows the replay cursor, not wall time: historical starts
    # must remain available to pair with ends in the following recovery window.
    cutoff = end - dt.timedelta(days=RETENTION_DAYS)
    recent = state.get('gateway_audits', [])
    completed = {r['attempt_id'] for r in recent if r['stage'] == 'end'
                 and m.date(r['_time']) < min(kept, horizon)}
    rows = {r['event_id']: r for r in recent if m.date(r['_time']) >= cutoff
            and r['attempt_id'] not in completed}
    for row in incoming:
        if not start <= m.date(row['_time']) < end:
            raise ValueError('Gateway audit outside requested interval')
        prior = rows.get(row['event_id'])
        # Duplicate delivery is normal. Conflicting end records must stay visible.
        if prior and prior != row and {**prior, '_time': row['_time']} == row:
            # Same observation from both transports. Legacy launcher time can
            # differ from the frame's millisecond clock. Keep one boundary.
            pick = min if row['stage'] == 'start' else max
            row = pick((prior, row), key=lambda value: m.date(value['_time']))
        elif prior and prior != row:
            row = {**row, 'event_id': m.digest(row['event_id'] + json.dumps(row, sort_keys=True))}
        rows[row['event_id']] = row
    if len(rows) > MAX_AUDITS:
        raise ValueError('Gateway audit state bound reached; partition before continuing')
    audits = list(rows.values())
    completed = {r['attempt_id'] for r in audits if r['stage'] == 'end'
                 and m.date(r['_time']) < horizon}
    # Return the entire window for projection before compacting its checkpoint.
    # Completed snapshots/milestones survive in Axiom; unmatched starts keep the
    # existing three-day pairing horizon.
    retained = [r for r in audits if r['attempt_id'] not in completed]
    state.update(gateway_audits=retained, gateway_watermark=end.isoformat(),
                 gateway_settled_through=floor.isoformat() if floor else None)
    return audits


def pre_activation_attempts(attempts, daily, journeys):
    """Keep observed signup cohorts, not monitors absent from organic usage."""
    signups = {}
    for journey in journeys:
        workspace, signup = journey.get('workspace_fingerprint'), journey.get('signup_completed_at')
        if workspace and signup:
            when = m.date(signup)
            signups[workspace] = min(when, signups.get(workspace, when))
    successful_at = {}
    for row in daily:
        workspace, first = row.get('workspace_fingerprint'), row.get('first_call_at')
        if workspace and first:
            when = m.date(first)
            successful_at[workspace] = min(when, successful_at.get(workspace, when))
    return [row for row in attempts if row['workspace_fingerprint'] in signups and
            m.date(row['started_at'] or row['finished_at']) >= signups[row['workspace_fingerprint']] and
            (row['workspace_fingerprint'] not in successful_at or
             m.date(row['started_at'] or row['finished_at']) <= successful_at[row['workspace_fingerprint']])]


def link_first_attempts(journeys, attempts):
    """Only observed starts between signup and the first recorded settlement."""
    by_workspace = defaultdict(list)
    for attempt in attempts:
        if attempt.get('workspace_fingerprint') and attempt.get('started_at'):
            by_workspace[attempt['workspace_fingerprint']].append(attempt)
    for journey in journeys:
        signup = journey.get('signup_completed_at')
        success = journey.get('first_successful_api_call_at')
        eligible = [r for r in by_workspace.get(journey.get('workspace_fingerprint'), [])
                    if signup and m.date(r['started_at']) >= m.date(signup)
                    and (not success or m.date(r['started_at']) <= m.date(success))]
        if not eligible:
            continue
        first = min(eligible, key=lambda r: m.date(r['started_at']))
        journey['first_gateway_attempt_at'] = first['started_at']
        failures = [r for r in eligible if r['paired'] and r['http_status'] >= 400]
        if failures:
            failure = min(failures, key=lambda r: m.date(r['started_at']))
            journey['first_gateway_http_error_at'] = failure['finished_at']
            journey['first_gateway_http_status'] = failure['http_status']


def preserve_milestones(state, journeys):
    """Compact milestones outlive the short audit-pair buffer, with identity checks."""
    retained = state.get('gateway_milestones', {})
    updated = {}
    for journey in journeys:
        key = journey['event_id']
        prior = retained.get(key, {})
        identity = {f: journey.get(f, '') for f in ('account_fingerprint', 'workspace_fingerprint')}
        if any(prior.get(f, '') != value for f, value in identity.items()):
            prior = {}
        for name in ('first_gateway_attempt_at', 'first_gateway_http_error_at'):
            old, new = prior.get(name), journey.get(name)
            if old and (not new or m.date(old) < m.date(new)):
                journey[name] = old
                if name == 'first_gateway_http_error_at':
                    journey['first_gateway_http_status'] = prior['first_gateway_http_status']
        values = {f: journey[f] for f in ('first_gateway_attempt_at', 'first_gateway_http_error_at',
                                          'first_gateway_http_status') if f in journey}
        if values:
            updated[key] = {**identity, **values}
    if len(updated) > MAX_MILESTONES:
        raise ValueError('Gateway milestone bound exceeded')
    state['gateway_milestones'] = updated
