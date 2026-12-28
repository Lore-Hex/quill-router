"""Read-only post-flip checklist of the async settle pilot.

No discovery scans, configuration writes, inference calls or settles.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import time
from pathlib import Path
from typing import Any

if __package__:
    from .drain_capacity import timestamp
else:
    from drain_capacity import timestamp

# The R3 pilot's pins, which this tool's checks hold a serving roster to.
# rollout.sh has pinned an empty pilot set since 2026-11-10 (every workspace,
# docs/design/fast-admission-widening.md section 9.1); these describe the
# pilot and the way back to it, not the deployed pins.
PILOT = '45819281-0ce9-4811-a0cd-c660ab3a116d'
PILOT_WORKSPACES = PILOT + ',162e441a-5d13-414f-92bd-7c6cd805faa3'
# The operator workspace is in the fast-path pilot too (R3); without this pin
# admission would drop it silently (G15 section 4.5).
FASTPATH_OVERLAP_WORKSPACES = PILOT


def percentiles(values: list[int | None]) -> dict[str, Any]:
    known = sorted(v for v in values if v is not None)
    return {"count": len(known), "null_count": len(values)-len(known), **{
        name: known[math.ceil(len(known)*q)-1] if known else None
        for name, q in (("p50", .5), ("p95", .95), ("p99", .99))}}


def checklist(checks: dict[str, bool], **details: Any) -> dict[str, Any]:
    return dict(status='PASS' if checks and all(checks.values()) else 'BLOCKED',
                checklist={key: 'PASS' if value else 'BLOCKED' for key, value in checks.items()}, **details)


def artifact(item: dict[str, Any]) -> bool:
    """Hash actual local CI/export bytes, never accept a free-form PASS assertion."""
    return bool(item.get('path') and item.get('sha256')
        and hashlib.sha256(Path(item['path']).read_bytes()).hexdigest() == item['sha256'])


def live_database(project: str, instance: str, database: str) -> Any:
    """SDK database handle only; never construct a store or initialize a schema."""
    from google.cloud import spanner
    if not all((project, instance, database)):
        raise ValueError('explicit project, instance and database required for live reads')
    return spanner.Client(project=project).instance(instance).database(database)


def workspace_outbox(database: Any, workspace: str, limit: int) -> list[dict[str, Any]]:
    from google.cloud.spanner_v1 import param_types
    if workspace != PILOT or not 1 <= limit <= 1000:
        raise ValueError('pilot workspace and bounded limit required')
    columns = 'authorization_id,intent_kind,workspace_id,status,created_at,terminal_at,async_version'
    # Full leading workspace index key. Sentinel means incomplete, never PASS.
    with database.snapshot() as reader:
        found = list(reader.execute_sql(
            'SELECT authorization_id,intent_kind,workspace_id,status,created_at,terminal_at,async_version '
            'FROM tr_settle_outbox@{FORCE_INDEX=tr_settle_outbox_workspace_status} '
            'WHERE workspace_id=@ws LIMIT @limit',
            params={'ws': workspace, 'limit': limit + 1},
            param_types={'ws': param_types.STRING, 'limit': param_types.INT64},
            timeout=.2, retry=None, request_options={'priority': 'PRIORITY_LOW'}))
    if len(found) > limit:
        raise ValueError('outbox export truncated; narrow pilot observation/export before retry')
    return [dict(zip(columns.split(','), [v.isoformat() if hasattr(v, 'isoformat') else v for v in row], strict=True)) for row in found]


def serving(bundle: dict[str, Any]) -> bool:
    """Whether every reviewed instance runs with the pilot admitted."""
    roster = bundle['serving']
    expected = set(bundle['serving_instance_ids'])
    if not roster or len(expected) != len(roster) or {row['instance'] for row in roster} != expected:
        return False
    for row in roster:
        pins = row['pins']
        if not row['revision'] or not row['region']:
            return False
        if row['role'] == 'router':
            if (pins.get('TR_ASYNC_SETTLE_ENABLED') != 'true'
                    or pins.get('TR_ASYNC_SETTLE_PILOT_WORKSPACES') != PILOT_WORKSPACES
                    or pins.get('TR_ASYNC_SETTLE_FASTPATH_OVERLAP_WORKSPACES') != FASTPATH_OVERLAP_WORKSPACES
                    or pins.get('TR_ASYNC_SETTLE_PILOT_CAP_MICRO') != '5000000'
                    or pins.get('TR_ASYNC_SETTLE_PROTECTION') != 'true'):
                return False
        elif row['role'] == 'enclave':
            # The gateway still has its own settlement shadow switch.
            if pins.get('TR_ASYNC_SETTLE_NEGOTIATE') != 'on' or pins.get('TR_ASYNC_SETTLE_SHADOW') != 'off':
                return False
        else:
            return False
    return {row['role'] for row in roster} == {'router', 'enclave'}


def post_flip(bundle: dict[str, Any]) -> dict[str, Any]:
    checks = dict(pilot_only_admission=serving(bundle),
                  rollback_exercised=artifact(bundle['rollback']))
    rollback = json.loads(Path(bundle['rollback']['path']).read_text())
    checks['rollback_sequence'] = rollback.get('states') == [
        'admission_on', 'pending', 'admission_off', 'drained', 'protection_off'] and rollback.get('status') == 'PASS'
    exported = bundle['outbox']
    rows = [row for row in exported if row.get('async_version') == 1]
    timings = bundle['handoff']
    regions: dict[str, Any] = {}
    checks['bounded_pilot_rows'] = bool(rows) and len(exported) <= 1000 and all(row['workspace_id'] == PILOT for row in exported)
    checks['unique_intents'] = len({(row['authorization_id'], row['intent_kind']) for row in rows}) == len(rows)
    for row in rows:
        key = row['authorization_id'] + '.' + row['intent_kind']
        timing = timings.get(key)
        checks[key] = bool(timing and row['terminal_at'] is not None and row['status'] in {'done', 'release_approved'})
        if not timing:
            continue
        regional = regions.setdefault(timing['region'], {'handoff_us': [], 'drain_us': []})
        handoff = timing['handoff_us']
        if type(handoff) is not int or handoff < 0:
            checks[key] = False
            handoff = None
        regional['handoff_us'].append(handoff)
        drain = int((timestamp(row['terminal_at']) - timestamp(row['created_at'])) * 1e6) if row['terminal_at'] is not None else None
        if drain is not None and drain < 0:
            checks[key] = False
            drain = None
        regional['drain_us'].append(drain)
    checks['all_regions_measured'] = set(regions) == {r['region'] for r in bundle['serving'] if r['role'] == 'router'}
    checks['peak_concurrency_recorded'] = type(bundle.get('observed_peak_concurrency')) is int and bundle['observed_peak_concurrency'] > 0
    return checklist(checks, regional_percentiles={region: {key: percentiles(values)
        for key, values in metrics.items()} for region, metrics in regions.items()},
        observed_peak_concurrency=bundle.get('observed_peak_concurrency'))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    command = commands.add_parser('post-flip')
    command.add_argument('--bundle', type=Path, required=True)
    command.add_argument('--live', action='store_true', help='Read the pilot outbox from the named billing DB')
    for field in ('project', 'instance', 'database'):
        command.add_argument('--' + field, default='')
    args = parser.parse_args()
    try:
        bundle = json.loads(args.bundle.read_text())
        if args.live:
            bundle['outbox'] = workspace_outbox(live_database(args.project, args.instance, args.database), PILOT, 1000)
        result = post_flip(bundle)
    except Exception:
        # Exception text can contain credentials or request bodies.
        result = checklist({'complete_valid_evidence': False})
    result['completed_at_us'] = int(time.time() * 1e6)
    print(json.dumps(result, indent=2, allow_nan=False))
    raise SystemExit(0 if result['status'] == 'PASS' else 1)


if __name__ == '__main__':
    main()
