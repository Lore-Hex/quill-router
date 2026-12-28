"""Bounded historical recovery must preserve evidence and fail closed on gaps."""
import bisect
import copy
import datetime as dt
import json

import httpx
import pytest

from scripts.axiom_growth import gateway_attempts as ga
from scripts.axiom_growth import model as m
from scripts.axiom_growth.runtime import (
    MAX_GATEWAY_PAGES,
    Sources,
    collect_gateway,
)
from tests.test_axiom_growth_worker import NOW, FakeIO, cycle, state
from tests.test_growth_completion import audit


def projected(stage, when, *, instance='vm-1', status=200):
    entry = audit(stage, instance=instance, status=status)
    entry['timestamp'] = when.isoformat()
    return ga.project(entry)


class GatewayIO(FakeIO):
    def __init__(self, records=(), *, fail=False):
        super().__init__(fail=fail)
        self.records = records
        self.gateway_windows = []

    def gateway_audits(self, start, end):
        self.gateway_windows.append((start, end))
        return copy.deepcopy([r for r in self.records if start <= m.date(r['_time']) < end])


def journey(signup):
    return {'event_id': 'journey', 'account_fingerprint': 'a'*64,
            'workspace_fingerprint': m.digest('ws-private'),
            'signup_completed_at': signup.isoformat()}


def test_month_backlog_replays_one_hour_at_most_without_resetting_current_feed(monkeypatch):
    monkeypatch.setenv('GROWTH_GATEWAY_ATTEMPTS_ENABLED', 'true')
    previous = NOW-dt.timedelta(days=30)
    original = {**state(), 'gateway_watermark': previous.isoformat(),
                'gateway_settled_through': previous.isoformat()}
    before = copy.deepcopy(original)
    io = GatewayIO()
    updated, _ = cycle(original, io, NOW)
    assert original == before
    assert m.date(updated['watermark']) == NOW-dt.timedelta(minutes=1)
    assert m.date(updated['gateway_watermark']) == previous+dt.timedelta(hours=1)
    assert len(io.gateway_windows) == 12
    # Settled history: every window is its own five minutes, no overlap.
    assert io.gateway_windows[0][0] == previous
    assert all(right-left == ga.RECOVERY_STEP for left, right in io.gateway_windows)
    assert io.sent[-1]['gateway_status'] == 'catching_up'
    assert io.sent[-1]['gateway_observed_through'] == updated['gateway_watermark']


def test_recovery_can_reach_present_and_status_is_then_current():
    previous = NOW-dt.timedelta(minutes=11)
    checkpoint = {'gateway_watermark': previous.isoformat()}
    io = GatewayIO()
    _, status = collect_gateway(checkpoint, io, NOW, NOW, [], [], None)
    assert status == 'current'
    assert checkpoint['gateway_watermark'] == NOW.isoformat()
    assert len(io.gateway_windows) == 3
    # Near the present, late deliveries are still possible: keep the overlap.
    assert io.gateway_windows[0][0] == previous-ga.OVERLAP
    assert io.gateway_windows[-1][1] == NOW


def test_dense_settled_history_fits_the_audit_cap_and_advances():
    # Production stall from 2026-09-28: the checkpoint held ~14,500 completed
    # audits from the ten minutes before the cursor, and re-reading that overlap
    # with the next window exceeded the 20,000-audit cap on every run.
    previous = NOW-dt.timedelta(days=30)
    def pair(i, at):
        return [projected(stage, at+dt.timedelta(seconds=s), instance=f'vm-{i}')
                for stage, s in (('start', 0), ('end', 1))]
    buffered = [r for i in range(7_000)
                for r in pair(i, previous-ga.KEPT+dt.timedelta(milliseconds=80*i))]
    window = [r for i in range(7_000, 14_000)
              for r in pair(i, previous+dt.timedelta(milliseconds=40*(i-7_000)))]
    io = GatewayIO(buffered+window)
    # Production's checkpoint predates the flag: its tail was read near the
    # present, so the tail is re-read once (it fits), then replay advances.
    checkpoint = {'gateway_watermark': previous.isoformat(), 'gateway_audits': buffered}
    assert len(ga.collect(checkpoint, io, NOW, NOW)) == len(buffered)
    assert checkpoint['gateway_watermark'] == checkpoint['gateway_settled_through'] == previous.isoformat()
    audits = ga.collect(checkpoint, io, NOW, NOW)
    assert io.gateway_windows == [(previous-ga.OVERLAP, previous), (previous, previous+ga.RECOVERY_STEP)]
    assert len(audits) == len(window)
    assert checkpoint['gateway_watermark'] == (previous+ga.RECOVERY_STEP).isoformat()


def test_replay_skips_history_before_the_floor_and_drops_its_buffer():
    # Production's cursor sat at 2026-09-28 with a buffer from that hour.
    now = ga.REPLAY_FLOOR+dt.timedelta(hours=4)
    previous = dt.datetime(2026, 9, 28, 6, 30, tzinfo=dt.UTC)
    stale = projected('start', previous-dt.timedelta(minutes=1))
    fresh = projected('end', ga.REPLAY_FLOOR+dt.timedelta(minutes=1))
    io = GatewayIO([projected('start', ga.REPLAY_FLOOR-dt.timedelta(minutes=1)), fresh])
    checkpoint = {'gateway_watermark': previous.isoformat(), 'gateway_settled_through': previous.isoformat(),
                  'gateway_audits': [stale]}
    assert ga.collect(checkpoint, io, now, now) == [fresh]
    assert io.gateway_windows == [(ga.REPLAY_FLOOR, ga.REPLAY_FLOOR+ga.RECOVERY_STEP)]
    # The 09-28 buffer expired; the window's settled end was projected, then compacted.
    assert checkpoint['gateway_audits'] == []
    assert checkpoint['gateway_watermark'] == (ga.REPLAY_FLOOR+ga.RECOVERY_STEP).isoformat()
    assert checkpoint['gateway_settled_through'] == checkpoint['gateway_watermark']
    # A legacy checkpoint without the flag jumps the same way.
    io = GatewayIO()
    checkpoint = {'gateway_watermark': previous.isoformat()}
    ga.collect(checkpoint, io, now, now)
    assert io.gateway_windows == [(ga.REPLAY_FLOOR, ga.REPLAY_FLOOR+ga.RECOVERY_STEP)]


def test_late_start_in_a_near_present_tail_is_recovered_after_a_gap():
    # A run checkpoints near the present; a start for its tail is delivered
    # late; the next run comes more than an hour later. The tail is re-read.
    previous = NOW-dt.timedelta(minutes=70)
    start = projected('start', previous-dt.timedelta(seconds=90))
    end = projected('end', previous-dt.timedelta(seconds=60))
    checkpoint = {'gateway_watermark': previous.isoformat(),
                  'gateway_settled_through': (previous-dt.timedelta(hours=1)).isoformat(),
                  'gateway_audits': [end]}
    io = GatewayIO([start, end])
    attempts, _ = collect_gateway(checkpoint, io, NOW, previous+ga.RECOVERY_STEP,
                                  [journey(previous-dt.timedelta(hours=1))], [], None)
    assert io.gateway_windows[0] == (previous-ga.OVERLAP, previous)
    assert attempts and all(a['paired'] for a in attempts)


def test_pair_survives_the_switch_from_settled_to_near_present_windows():
    # The first window is settled; the second ends near the present. Settled
    # history left no late tail, so the second reads no overlap and cannot
    # re-read an end whose start was compacted.
    edge, minute = NOW-ga.SETTLED, dt.timedelta(minutes=1)
    start = projected('start', edge-6*minute)
    end = projected('end', edge-4*minute)
    checkpoint = {'gateway_watermark': (edge-ga.RECOVERY_STEP).isoformat(),
                  'gateway_settled_through': (edge-ga.RECOVERY_STEP).isoformat(),
                  'gateway_audits': [start, end]}
    io = GatewayIO([start, end])
    attempts, status = collect_gateway(checkpoint, io, NOW, edge+5*minute,
                                      [journey(NOW-dt.timedelta(hours=2))], [], None)
    assert status == 'current'
    assert io.gateway_windows == [
        (edge-ga.RECOVERY_STEP, edge), (edge, edge+5*minute)]
    assert checkpoint['gateway_settled_through'] == edge.isoformat()
    assert [a['paired'] for a in attempts] == [True]


def test_resumed_overlap_never_reaches_into_compacted_settled_history():
    # A settled window pairs and compacts an attempt; later near-present
    # windows re-read their overlap only back to the settled boundary, so the
    # end is never read again without its start.
    edge, minute = NOW-ga.SETTLED, dt.timedelta(minutes=1)
    previous = edge-ga.RECOVERY_STEP
    start = projected('start', previous-minute)
    end = projected('end', edge-minute)
    checkpoint = {'gateway_watermark': previous.isoformat(),
                  'gateway_settled_through': previous.isoformat(), 'gateway_audits': [start]}
    io = GatewayIO([start, end])
    attempts, status = collect_gateway(checkpoint, io, NOW, edge+2*ga.RECOVERY_STEP,
                                      [journey(NOW-dt.timedelta(hours=2))], [], None)
    assert status == 'current'
    assert io.gateway_windows == [
        (previous, edge),
        (edge, edge+ga.RECOVERY_STEP),
        (edge+ga.RECOVERY_STEP-ga.OVERLAP, edge+2*ga.RECOVERY_STEP)]
    assert attempts and all(a['paired'] for a in attempts)
    assert attempts and all(a['paired'] for a in attempts)


class BudgetedIO(GatewayIO):
    """The source as a run meets it: so many records to a page, so many pages to a run."""
    def __init__(self, records):
        super().__init__(records)
        self.times = [m.date(r['_time']) for r in records]
        self.pages = 0

    def gateway_audits(self, start, end):
        found = self.records[bisect.bisect_left(self.times, start):bisect.bisect_left(self.times, end)]
        self.pages += max(1, -(-len(found) // 1000))
        if self.pages > MAX_GATEWAY_PAGES:
            raise ga.AuditBudgetExceeded('Gateway audit pagination budget exceeded')
        self.gateway_windows.append((start, end))
        return found


def pairs(first, last, audits):
    """`audits` of them from `first` to `last`, each start with its end a millisecond on."""
    each = (last-first) / (audits // 2)
    one = [projected('start', NOW), projected('end', NOW)]
    return [{**row, 'attempt_id': str(i), 'event_id': f'{i} {row["stage"]}',
             '_time': (first+i*each+n*dt.timedelta(milliseconds=1)).isoformat()}
            for i in range(audits // 2) for n, row in enumerate(one)]


def lags(records, first, last):
    """The minutes from the cursor to each run: a run every five, which reads to the
    minute before it and goes on from what the one before saved."""
    state = {'gateway_watermark': first.isoformat(), 'gateway_settled_through': first.isoformat()}
    now, found = first+dt.timedelta(minutes=6), []
    while now <= last:
        state = json.loads(json.dumps(state))
        collect_gateway(state, BudgetedIO(records), now, now-dt.timedelta(minutes=1), [], [], None)
        found.append((now-m.date(state['gateway_watermark'])).total_seconds()/60)
        now += dt.timedelta(minutes=5)
    return found


def test_a_burst_that_fills_a_runs_pages_leaves_no_lag():
    """76,000 audits in 28 minutes: seven minutes of them, a window and its overlap, are nineteen pages."""
    burst = pairs(NOW, NOW+dt.timedelta(minutes=28), 76_000)
    assert lags(burst, NOW, NOW+dt.timedelta(minutes=36)) == [1]*7


def test_a_burst_too_dense_to_read_is_caught_up_well_before_the_alert():
    """64,000 audits in 15 minutes: not even a window alone fits. It is read in halves once it
    has settled, and the alert, at 60 minutes, does not fire."""
    burst = pairs(NOW, NOW+dt.timedelta(minutes=15), 64_000)
    found = lags(burst, NOW, NOW+dt.timedelta(minutes=71))
    assert 1 < max(found) <= 40
    assert found[-1] == 1


@pytest.mark.parametrize('late,seen', [(dt.timedelta(0), True), (dt.timedelta(microseconds=1), False)])
def test_the_next_run_finds_what_came_late(late, seen):
    """An audit of two minutes before the cursor that Logging had not yet given when its window was read."""
    state = {'gateway_watermark': NOW.isoformat()}
    records = [projected('end', NOW-dt.timedelta(minutes=2)-late)]
    attempts, status = collect_gateway(state, GatewayIO(records), NOW, NOW+dt.timedelta(minutes=5),
                                       [journey(NOW-dt.timedelta(hours=1))], [], None)
    assert status == 'current' and len(attempts) == seen


def runs(records, state, ends, *, release=lambda n: None):
    """Chained runs with a cursor at each of `ends`: each run's attempts, and the last journey."""
    found = []
    for n, end in enumerate(ends):
        release(n)
        journeys, state = [journey(NOW-dt.timedelta(hours=9))], json.loads(json.dumps(state))
        attempts, status = collect_gateway(state, GatewayIO(records), end, end, journeys, [], None)
        assert status == 'current'
        found.append(attempts)
    return found, journeys[0]


@pytest.mark.parametrize('before,linked', [(dt.timedelta(0), True), (dt.timedelta(microseconds=1), False)])
def test_a_refusal_without_its_workspace_is_told_by_the_credentials_next_request(before, linked):
    """Refused before its workspace was known, and ten minutes behind the cursor when the
    window with the next request of its credential is read. Nothing came late."""
    minute = dt.timedelta(minutes=1)
    refused = {**projected('end', NOW-before, instance='vm-1', status=503), 'workspace_fingerprint': ''}
    known = projected('end', NOW+14*minute, instance='vm-2', status=429)
    found, last = runs([refused, known], {'gateway_watermark': (NOW-5*minute).isoformat()},
                       [NOW+n*minute for n in (0, 5, 10, 15)] if before else [NOW+n*minute for n in (5, 10, 15)])
    assert not any(found[:-1])
    assert sorted(a['http_status'] for a in found[-1]) == ([429, 503] if linked else [429])


@pytest.mark.parametrize('settled', [None, dt.timedelta(hours=1)])
@pytest.mark.parametrize('order', ['new new', 'old new', 'new old', 'old new old new old'])
def test_no_pair_is_torn_apart_by_a_deploy_or_a_rollback(monkeypatch, order, settled):
    """The release before read ten minutes again, and took history as final after an hour."""
    minute = dt.timedelta(minutes=1)
    times = {'new': (ga.OVERLAP, ga.SETTLED), 'old': (10*minute, 60*minute)}
    # A request every 7 seconds, 3 seconds long: one lies across every edge there is.
    records = [projected(stage, NOW-20*minute+dt.timedelta(seconds=7*n+s), instance=f'vm-{n}')
               for n in range(500) for stage, s in (('start', 0), ('end', 3))]
    state = {'gateway_watermark': (NOW-20*minute).isoformat()}
    if settled:
        state['gateway_settled_through'] = (NOW-20*minute-settled).isoformat()
    kinds = [kind for kind in order.split() for _ in range(2)]
    def release(n):
        overlap, settled_after = times[kinds[n]]
        monkeypatch.setattr(ga, 'OVERLAP', overlap)
        monkeypatch.setattr(ga, 'SETTLED', settled_after)
    found, _ = runs(records, state, [NOW+(5*n-15)*minute for n in range(len(kinds))], release=release)
    sent = {}
    for attempts in found:
        assert attempts
        for a in attempts:
            # Only the last request may still be open; what was once whole stays whole.
            assert a['started_at'] and a['paired'] >= sent.get(a['event_id'], False)
            sent[a['event_id']] = a['paired']
    assert sum(not paired for paired in sent.values()) <= 1


def test_the_overlap_stops_at_final_history_a_moment_before_the_cursor():
    """The cursor is a minute past what is settled: the two minutes before it reach into
    history that was compacted, where an end would stand without its start."""
    settled = NOW-dt.timedelta(minutes=1)
    records = [projected('start', NOW-dt.timedelta(seconds=121)), projected('end', NOW-dt.timedelta(seconds=90))]
    io = GatewayIO(records)
    state = {'gateway_watermark': NOW.isoformat(), 'gateway_settled_through': settled.isoformat()}
    attempts, status = collect_gateway(state, io, NOW, NOW+dt.timedelta(minutes=5),
                                       [journey(NOW-dt.timedelta(hours=1))], [], None)
    assert status == 'current' and attempts == []
    assert io.gateway_windows == [(settled, NOW+dt.timedelta(minutes=5))]


def test_retention_expired_history_is_not_silently_skipped():
    previous = NOW-dt.timedelta(days=90)
    checkpoint = {'gateway_watermark': previous.isoformat()}
    io = GatewayIO()
    _, status = collect_gateway(checkpoint, io, NOW, NOW, [], [], None)
    assert status == 'unavailable'
    assert checkpoint['gateway_watermark'] == previous.isoformat()
    assert not io.gateway_windows


def test_future_checkpoint_is_not_rewound():
    previous = NOW+dt.timedelta(minutes=5)
    checkpoint = {'gateway_watermark': previous.isoformat()}
    io = GatewayIO()
    with pytest.raises(ValueError, match='ahead'):
        ga.collect(checkpoint, io, NOW, NOW)
    assert checkpoint['gateway_watermark'] == previous.isoformat()
    assert not io.gateway_windows


def test_historical_start_survives_until_end_in_a_later_window():
    previous = NOW-dt.timedelta(days=30)
    start = projected('start', previous-dt.timedelta(seconds=1))
    end = projected('end', previous+dt.timedelta(minutes=7), status=429)
    checkpoint = {'gateway_watermark': previous.isoformat(), 'gateway_audits': [start]}
    journeys = [journey(previous-dt.timedelta(minutes=2))]
    attempts, status = collect_gateway(checkpoint, GatewayIO([end]), NOW,
                                      previous+dt.timedelta(minutes=10), journeys, [], None)
    assert status == 'current'
    assert len(attempts) == 1
    assert attempts[0]['paired'] and attempts[0]['http_status'] == 429
    assert attempts[0]['started_at'] == start['_time']
    assert journeys[0]['first_gateway_attempt_at'] == start['_time']
    assert journeys[0]['first_gateway_http_status'] == 429


def test_existing_checkpoint_evidence_is_projected_before_compaction():
    previous = NOW-dt.timedelta(days=30)
    start = projected('start', previous-dt.timedelta(minutes=30))
    end = projected('end', previous-dt.timedelta(minutes=29), status=403)
    checkpoint = {'gateway_watermark': previous.isoformat(), 'gateway_audits': [start, end]}
    journeys = [journey(previous-dt.timedelta(hours=1))]
    attempts, _ = collect_gateway(checkpoint, GatewayIO(), NOW, NOW, journeys, [], None)
    assert len(attempts) == 1 and attempts[0]['paired']
    assert not checkpoint['gateway_audits']
    assert journeys[0]['first_gateway_attempt_at'] == start['_time']
    assert checkpoint['gateway_milestones']['journey']['first_gateway_http_status'] == 403


def test_first_milestone_does_not_move_forward_across_recovery_windows():
    previous = NOW-dt.timedelta(days=2)
    records = [projected(stage, previous+dt.timedelta(minutes=minute, seconds=offset),
                         instance=str(minute), status=429)
               for minute in (1, 8, 16) for offset, stage in enumerate(('start', 'end'))]
    checkpoint = {'gateway_watermark': previous.isoformat()}
    journeys = [journey(previous)]
    attempts, _ = collect_gateway(checkpoint, GatewayIO(records), NOW,
                                 previous+dt.timedelta(minutes=20), journeys, [], None)
    assert len(attempts) == 3
    assert journeys[0]['first_gateway_attempt_at'] == records[0]['_time']
    assert journeys[0]['first_gateway_http_error_at'] == records[1]['_time']


@pytest.mark.parametrize('failure,status', [
    (ga.AuditBudgetExceeded('bounded'), 'catching_up'),
    (RuntimeError('private response must not be logged'), 'unavailable'),
])
def test_incomplete_next_window_keeps_only_complete_cursor(failure, status, capsys):
    previous = NOW-dt.timedelta(days=2)
    class Partial(GatewayIO):
        def gateway_audits(self, start, end):
            if self.gateway_windows:
                raise failure
            return super().gateway_audits(start, end)
    checkpoint = {'gateway_watermark': previous.isoformat(), 'gateway_settled_through': previous.isoformat()}
    _, actual = collect_gateway(checkpoint, Partial(), NOW, NOW, [], [], None)
    assert actual == status
    assert m.date(checkpoint['gateway_watermark']) == previous+ga.RECOVERY_STEP
    assert 'gateway_recovery_seconds' not in checkpoint
    assert 'private response' not in capsys.readouterr().out


def test_failed_delivery_replays_the_same_historical_windows(monkeypatch):
    monkeypatch.setenv('GROWTH_GATEWAY_ATTEMPTS_ENABLED', 'true')
    previous = NOW-dt.timedelta(days=2)
    original = {**state(), 'gateway_watermark': previous.isoformat()}
    before = copy.deepcopy(original)
    failed = GatewayIO(fail=True)
    with pytest.raises(RuntimeError):
        cycle(original, failed, NOW)
    assert original == before
    retry = GatewayIO()
    cycle(original, retry, NOW)
    assert retry.gateway_windows == failed.gateway_windows


def test_dense_first_window_retries_same_cursor_and_recovers_pairs_across_slices():
    previous = NOW - dt.timedelta(days=2)
    boundary = previous + dt.timedelta(seconds=75)
    records = [projected('start', boundary-dt.timedelta(seconds=1)), projected('end', boundary)]
    class Dense(GatewayIO):
        def gateway_audits(self, start, end):
            if end-start > dt.timedelta(seconds=75):
                self.gateway_windows.append((start, end))
                raise ga.AuditBudgetExceeded('bounded')
            return super().gateway_audits(start, end)
    checkpoint = {'gateway_watermark': previous.isoformat(), 'gateway_settled_through': previous.isoformat()}
    end = previous + ga.RECOVERY_STEP
    for width in (150, 75):
        io = Dense(records)
        attempts, status = collect_gateway(checkpoint, io, NOW, end, [], [], None)
        assert not attempts and status == 'unavailable'
        assert checkpoint == {'gateway_watermark': previous.isoformat(),
                              'gateway_settled_through': previous.isoformat(), 'gateway_recovery_seconds': width,
                              'gateway_milestones': {}}
        assert io.gateway_windows == [(previous, previous+dt.timedelta(seconds=width*2))]
    io = Dense(records)
    attempts, status = collect_gateway(checkpoint, io, NOW, end, [journey(previous)], [], None)
    assert io.gateway_windows == [(previous+dt.timedelta(seconds=i*75), previous+dt.timedelta(seconds=(i+1)*75))
                                  for i in range(4)]
    assert status == 'current' and len(attempts) == 1 and attempts[0]['paired']
    assert checkpoint['gateway_watermark'] == end.isoformat() and 'gateway_recovery_seconds' not in checkpoint


def test_replan_never_trims_late_tail_or_applies_to_unexpected_errors():
    previous = NOW - dt.timedelta(days=2)
    class Failing:
        def __init__(self, exc):
            self.exc = exc
        def gateway_audits(self, start, end):
            raise self.exc
    for floor, exc in [(None, ga.AuditBudgetExceeded('tail')), (previous.isoformat(), RuntimeError('auth'))]:
        checkpoint = {'gateway_watermark': previous.isoformat(), 'gateway_settled_through': floor,
                      'gateway_milestones': {}}
        old = copy.deepcopy(checkpoint)
        _, status = collect_gateway(checkpoint, Failing(exc), NOW, NOW, [], [], None)
        assert status == 'unavailable' and checkpoint == old


def test_dense_replay_width_recovers_and_never_shrinks_below_one_second():
    previous = NOW - dt.timedelta(days=2)
    checkpoint = {'gateway_watermark': previous.isoformat(), 'gateway_settled_through': previous.isoformat(),
                  'gateway_recovery_seconds': 10}
    _, status = collect_gateway(checkpoint, GatewayIO(), NOW, NOW, [], [], None)
    assert status == 'catching_up' and checkpoint['gateway_recovery_seconds'] == 20
    class Exhausted:
        def gateway_audits(self, start, end):
            assert end-start == dt.timedelta(seconds=1)
            raise ga.AuditBudgetExceeded('page limit')
    checkpoint['gateway_recovery_seconds'] = 1
    before = copy.deepcopy(checkpoint)
    _, status = collect_gateway(checkpoint, Exhausted(), NOW, NOW, [], [], None)
    assert status == 'unavailable' and checkpoint == before


def test_out_of_window_source_records_cannot_advance_gateway_checkpoint():
    previous = NOW-dt.timedelta(days=2)
    original = {'gateway_watermark': previous.isoformat()}
    class Invalid:
        def gateway_audits(self, start, end):
            return [projected('start', end)]
    with pytest.raises(ValueError, match='outside'):
        ga.collect(original, Invalid(), NOW, NOW)
    assert original == {'gateway_watermark': previous.isoformat()}


def test_audit_state_cap_still_fails_without_truncation(monkeypatch):
    monkeypatch.setattr(ga, 'MAX_AUDITS', 2)
    previous = NOW-dt.timedelta(minutes=5)
    records = [projected('start', previous, instance=str(i)) for i in range(3)]
    original = {'gateway_watermark': previous.isoformat()}
    with pytest.raises(ValueError, match='state bound'):
        ga.collect(original, GatewayIO(records), NOW, NOW)
    assert original == {'gateway_watermark': previous.isoformat()}


def test_source_page_budget_is_shared_across_recovery_windows():
    sources = object.__new__(Sources)
    sources.project = 'test-project'
    calls = []
    def google(method, url, **kwargs):
        calls.append(kwargs)
        assert 0 < kwargs['timeout'] <= 10
        return httpx.Response(200, json={})
    sources.google = google
    for _ in range(MAX_GATEWAY_PAGES):
        assert sources.gateway_audits(NOW-dt.timedelta(minutes=1), NOW) == []
    with pytest.raises(ga.AuditBudgetExceeded, match='pagination'):
        sources.gateway_audits(NOW-dt.timedelta(minutes=1), NOW)
    assert len(calls) == MAX_GATEWAY_PAGES
    assert all('tr-growth-source/views/_AllLogs' in c['json']['resourceNames'][0] for c in calls)


def test_partial_paginated_window_never_returns_partial_rows():
    sources = object.__new__(Sources)
    sources.project = 'test-project'
    calls = []
    def google(method, url, **kwargs):
        calls.append(copy.deepcopy(kwargs))
        return httpx.Response(200, json={'entries': [audit('start')], 'nextPageToken': 'more'})
    sources.google = google
    with pytest.raises(ga.AuditBudgetExceeded):
        sources.gateway_audits(NOW-dt.timedelta(minutes=5), NOW)
    assert len(calls) == MAX_GATEWAY_PAGES
    assert calls[1]['json']['pageToken'] == 'more'


def test_time_budget_prevents_another_source_request(monkeypatch):
    sources = object.__new__(Sources)
    sources.project = 'test-project'
    sources.gateway_deadline = 100
    sources.gateway_pages = 0
    monkeypatch.setattr('scripts.axiom_growth.runtime.time.monotonic', lambda: 101)
    sources.google = lambda *a, **kw: pytest.fail('No request after deadline')
    with pytest.raises(ga.AuditBudgetExceeded, match='time'):
        sources.gateway_audits(NOW-dt.timedelta(minutes=1), NOW)
    assert sources.gateway_pages == 0


def test_only_content_free_projected_fields_reach_recovery_output():
    previous = NOW-dt.timedelta(minutes=5)
    records = [ga.project(audit(stage)) for stage in ('start', 'end')]
    attempts, _ = collect_gateway({'gateway_watermark': previous.isoformat()},
        GatewayIO(records), NOW, NOW, [journey(previous)], [], None)
    assert attempts
    for forbidden in ('ws-private', 'req-1', 'vm-1', 'private@example.com', 'do not export'):
        assert forbidden not in json.dumps(attempts)
