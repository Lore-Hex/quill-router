"""One run of the live export over a made-up checkpoint; no GCS, ClickHouse or Axiom traffic.

    python -m scripts.axiom_growth.checkpoint_bench --events 240000 --daily 38500
    python -m scripts.axiom_growth.checkpoint_bench --events 499000 --daily 100000 --per-visitor 1.05

A first process makes the checkpoint and a second one runs a cycle over it, so that the
peak memory is the cycle's: the load, the projection, the check of the bytes and the save.
Memory follows the JSON. The seconds are this computer's, and leave out every network call,
the gateway's audits and the billing owners.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import io as streams
import json
import os
import random
import resource
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from scripts.axiom_growth import gateway_attempts, runtime

NOW = dt.datetime(2026, 12, 25, 20, tzinfo=dt.UTC)
STAGES = ('landing', 'landing_engaged', 'sign_in_opened', 'signup_completed', 'api_key_created',
          'first_successful_api_call', 'landing')


class Rows:
    def __init__(self, seed):
        self.random = random.Random(seed)  # noqa: S311 - made-up rows, the same each time.

    def digest(self):
        return f'{self.random.getrandbits(256):064x}'

    def visitor(self):
        return self.digest(), self.digest(), self.digest()

    def event(self, visitor, stage, at):
        pick = self.random.randrange
        anonymous, account, workspace = visitor
        row = {'event': 'acquisition.' + STAGES[stage % len(STAGES)], 'event_id': self.digest(),
               '_time': at.isoformat(), 'exported_at': at.isoformat(), 'source': 'cloud_logging',
               'anonymous_fingerprint': anonymous, 'landing_path': f'/models/m{pick(400)}',
               'page_path': f'/models/m{pick(400)}', 'utm_source': 'google', 'utm_medium': 'cpc',
               'utm_campaign': f'c{pick(60)}', 'first_utm_source': 'google', 'first_utm_medium': 'cpc',
               'first_utm_campaign': f'c{pick(60)}', 'first_landing_path': f'/models/m{pick(400)}',
               'referrer_domain': f'example{pick(900)}.com', 'device_category': 'desktop', 'cloud_scope': 'gcp',
               'schema_version': 6, 'first_touch_basis': 'stored_first_touch'}
        if stage % 4 == 3:
            row.update(account_fingerprint=account, workspace_fingerprint=workspace, identity_link_status='linked')
        return row

    def checkpoint(self, events, daily, per_visitor):
        visitors = [self.visitor() for _ in range(max(1, int(events / per_visitor)))]
        before = NOW - dt.timedelta(minutes=5)
        return {
            'watermark': before.isoformat(), 'gateway_watermark': before.isoformat(), 'hashes': {},
            'repair_day': NOW.date().isoformat(),
            'events': [self.event(visitors[i % len(visitors)], i // len(visitors) + i % 7,
                                  before - dt.timedelta(seconds=25 * (events - i) % (100 * 86400)))
                       for i in range(events)],
            'daily': [{'event': 'growth.daily_usage', 'event_id': self.digest(), 'cloud_scope': 'gcp',
                       '_time': (NOW - dt.timedelta(days=2 + i % 90, hours=20)).isoformat(),
                       'workspace_fingerprint': visitors[i % len(visitors)][2],
                       'marketing_workspace_fingerprint': visitors[i % len(visitors)][2],
                       'model': f'vendor/model-{i % 300}', 'provider': f'p{i % 40}', 'schema_version': 6,
                       'successful_calls': i % 90, 'input_tokens': 7 * i, 'output_tokens': i} for i in range(daily)]}


class Disk(runtime.Sources):
    """The worker's own load, checks and save, with a file for the bucket."""

    def __init__(self, path, incoming=()):
        self.path, self.incoming, self.sent = path, list(incoming), 0

    def events(self, start, end):
        return self.incoming

    def usage(self, start, end):
        return []

    def ingest(self, rows):
        self.sent += sum(count for count, _ in runtime.ingest_payloads(rows))

    def read_wire(self, name):
        return self.path.read_bytes(), 'g'

    def write_wire(self, name, data, generation):
        self.path.write_bytes(data)
        return 'g'


def no_audits(state, io, now, end):
    state.update(gateway_audits=[], gateway_watermark=end.isoformat(), gateway_settled_through=end.isoformat(),
                 gateway_milestones=state.get('gateway_milestones', {}))
    return []


def make(path, events, daily, per_visitor):
    io = Disk(path)
    io.compact_index = True
    with contextlib.redirect_stdout(streams.StringIO()):
        runtime.cycle(Rows(7).checkpoint(events, daily, per_visitor), io, NOW, generation='g')


def run(path):
    rows, later = Rows(8), NOW + dt.timedelta(minutes=5)
    io = Disk(path, [rows.event(rows.visitor(), i, later - dt.timedelta(minutes=3)) for i in range(180)])
    started, log = time.process_time(), streams.StringIO()
    state, generation = io.load('state.json.gz')
    with contextlib.redirect_stdout(log):
        updated, changed = runtime.cycle(state, io, later, generation=generation)
    saved = next(line for line in map(json.loads, log.getvalue().splitlines())
                 if line['event'] == 'growth.checkpoint_committed')
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (2**30 if sys.platform == 'darwin' else 2**20)
    return {'event_rows': saved['event_rows'], 'usage_rows': saved['usage_rows'], 'projections': len(updated['hashes']),
            'state_bytes': saved['state_bytes'], 'compressed_bytes': saved['compressed_bytes'],
            'max_limit_pct': saved['max_limit_pct'], 'changed_rows': changed, 'sent_rows': io.sent,
            'peak_gib': round(peak, 2), 'cpu_seconds': round(time.process_time() - started, 1)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--events', type=int, required=True)
    parser.add_argument('--daily', type=int, required=True)
    parser.add_argument('--per-visitor', type=float, default=3.25, help='events for each visitor; near 1 is the dearest')
    parser.add_argument('--checkpoint', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    os.environ.update(GROWTH_GATEWAY_ATTEMPTS_ENABLED='true', GROWTH_BILLING_OWNERS_ENABLED='false')
    gateway_attempts.collect = no_audits
    if args.checkpoint:
        print(json.dumps(run(args.checkpoint)))
        return
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / 'state.json.gz'
        make(path, args.events, args.daily, args.per_visitor)
        subprocess.run([sys.executable, '-m', 'scripts.axiom_growth.checkpoint_bench',  # noqa: S603 - fixed words.
                        '--events', '0', '--daily', '0', '--checkpoint', str(path)], check=True)


if __name__ == '__main__':
    main()
