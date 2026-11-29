"""Check whether a committed bootstrap has input evidence for every retained output ID.

Read-only admission check. It proves neither output content nor writer parity.
Only counts leave the private checkpoint boundary.
"""
import json
import os

import google.auth
import httpx

from scripts.axiom_growth import model
from scripts.axiom_growth.partition_shadow import ShadowObjects, load_checkpoint


def inventory(state):
    available = set()
    for row in state['events']:
        key = row['event_id']
        if key in available:
            raise ValueError('duplicate bootstrap fact')
        available.add(key)
    for row in state['daily']:
        key = row['event_id']
        if key in available:
            raise ValueError('duplicate bootstrap usage')
        available.add(key)
    journeys = {model.digest('journey:' + r['anonymous_fingerprint']) for r in state['events']
                if r['event'].startswith('acquisition.') and model.HASH.fullmatch(r.get('anonymous_fingerprint') or '')}
    attempts = {model.digest('gateway-attempt-snapshot:' + r['attempt_id']) for r in state.get('gateway_audits', [])}
    wanted = state['hashes'].keys()
    missing_base = len((available | journeys) - wanted)
    unbacked = len(wanted - available - journeys - attempts)
    return {'retained_outputs': len(wanted), 'facts_and_usage': len(available), 'journeys': len(journeys),
            'attempts_with_retained_audits': len(attempts & wanted),
            'outputs_without_retained_inputs': unbacked, 'inputs_without_oracle_output': missing_base,
            'seed_ids_covered': bool(available) and not (missing_base or unbacked), 'full_writer_parity': False}


def main():
    if os.environ.get('GROWTH_AXIOM_TOKEN') or os.environ['GROWTH_STATE_BUCKET'] != 'quill-cloud-proxy-growth-sync':
        raise ValueError('use the read-only checkpoint verifier, never the marketing writer')
    credentials, _ = google.auth.default(scopes=['https://www.googleapis.com/auth/cloud-platform'])
    with httpx.Client(timeout=20, follow_redirects=False) as http:
        generation, state, lag = load_checkpoint(ShadowObjects(http, credentials, os.environ['GROWTH_STATE_BUCKET']))
    result = inventory(state)
    print(json.dumps({'event': 'growth.writer_seed_inventory', 'committed_generation': generation,
                      'observed_through': state['watermark'], 'source_lag_seconds': lag, **result}), flush=True)
    return 0 if result['seed_ids_covered'] else 2


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(json.dumps({'event': 'growth.writer_seed_inventory_failed', 'error_type': type(exc).__name__}), flush=True)
        raise SystemExit(1) from None
