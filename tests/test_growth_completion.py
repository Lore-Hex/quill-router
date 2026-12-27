"""Regression contracts for off-path attempt and commercial-account linkage."""
import copy
import datetime as dt
import json
import logging
import re

import pytest

from clickhouse.refresh_workspace_directory import _project_workspace
from scripts.axiom_growth import gateway_attempts as ga
from scripts.axiom_growth import model as m
from scripts.axiom_growth import runtime
from tests.test_axiom_growth_worker import NOW, FakeIO, cycle, state


def audit(stage, *, status=200, workspace='ws-private', instance='vm-1', route='/v1/responses'):
    message = (f'enclave.request_{stage} request_log_id="req-1" method="POST" '
               f'route="{route}" body_bytes=123 credential_fingerprint="{"c" * 64}"')
    if stage == 'end':
        message += (f' status={status} outcome="success" elapsed_ms=250 '
                    f'workspace_id="{workspace}" credential_id="private-key-hash" response_bytes=99')
    return {'timestamp': (NOW-dt.timedelta(minutes=2, seconds=1 if stage == 'start' else 0)).isoformat(),
            'resource': {'labels': {'instance_id': instance}}, 'jsonPayload': {'MESSAGE': message},
            'email': 'private@example.com', 'prompt': 'do not export', 'output': 'private'}


@pytest.mark.parametrize('status,outcome', [(200, 'http_response'), (400, 'http_error'),
    (401, 'http_error'), (429, 'http_error'), (502, 'http_error'), (0, 'connection_closed')])
def test_gateway_pairs_are_actual_records_and_http_is_not_inference_success(status, outcome):
    rows = [ga.project(audit('start')), ga.project(audit('end', status=status))]
    result = ga.snapshots(rows, [], NOW)[0]
    assert result['paired'] is True
    assert result['http_status'] == status and result['gateway_outcome'] == outcome
    assert result['started_at'] < result['finished_at']
    serialized = json.dumps(result)
    for forbidden in ('private', 'req-1', 'vm-1', 'prompt', 'credential', 'output', 'body'):
        assert forbidden not in serialized
    assert 'finish_reason' not in result  # HTTP status cannot supply the provider's stop reason.


@pytest.mark.parametrize('field', ['message', 'MESSAGE'])
def test_gateway_projects_both_launcher_message_fields(field):
    # Confidential Space launchers wrote MESSAGE until 2026-10-06, message since.
    entry = audit('end')
    entry['jsonPayload'] = {field: entry['jsonPayload']['MESSAGE']}
    row = ga.project(entry)
    assert row is not None and row['http_status'] == 200


@pytest.mark.parametrize('other', ['', None, 'unrelated launcher line'])
def test_gateway_projects_the_field_that_holds_the_audit(other):
    entry = audit('end')
    entry['jsonPayload']['message'] = other
    row = ga.project(entry)
    assert row is not None and row['http_status'] == 200


def test_missing_start_never_synthesized_from_elapsed_time():
    row = ga.snapshots([ga.project(audit('end', status=403))], [], NOW)[0]
    assert row['started_at'] is None and not row['paired']
    assert row['gateway_outcome'] == 'missing_start'


def test_gateway_retry_and_cross_instance_request_ids_are_distinct():
    one, two = ga.project(audit('start')), ga.project(audit('start', instance='vm-2'))
    assert one['attempt_id'] != two['attempt_id']


def test_gateway_disagreeing_ends_or_reversed_timestamps_are_conflicting():
    start = ga.project(audit('start'))
    end = ga.project(audit('end'))
    failed = ga.project(audit('end', status=500))
    assert ga.snapshots([start, end, failed], [], NOW)[0]['gateway_outcome'] == 'conflicting'
    start['_time'] = (NOW + dt.timedelta(seconds=1)).isoformat()
    assert ga.snapshots([start, end], [], NOW)[0]['gateway_outcome'] == 'conflicting'


def test_gateway_health_and_user_controlled_routes_are_not_marketing_events():
    assert ga.project(audit('start', route='/health')) is None
    assert ga.project(audit('start', route='/v1/responses?key=private')) is None
    invalid = audit('end')
    invalid['jsonPayload']['MESSAGE'] += ' unparseable'
    assert ga.project(invalid) is None


def test_gateway_failed_delivery_keeps_watermark_and_replay_ids(monkeypatch):
    monkeypatch.setenv('GROWTH_GATEWAY_ATTEMPTS_ENABLED', 'true')
    class IO(FakeIO):
        def gateway_audits(self, start, end):
            return [ga.project(audit('start')), ga.project(audit('end', status=429))]
    original = state()
    original['watermark'] = (NOW-dt.timedelta(minutes=5)).isoformat()
    before = copy.deepcopy(original)
    with pytest.raises(RuntimeError):
        cycle(original, IO(fail=True), NOW)
    assert original == before
    io = IO()
    updated, _ = cycle(original, io, NOW)
    assert len(updated['gateway_audits']) == 2
    again, changed = cycle(updated, IO(), NOW+dt.timedelta(minutes=5))
    assert changed == 0 and len(again['gateway_audits']) == 2


def test_billing_owner_projection_never_claims_historical_caller():
    raw = {'id': 'ws-private', 'name': 'Workspace', 'owner_user_id': 'user-private',
           'created_at': NOW.isoformat(), 'email': 'secret@example.com'}
    projected = _project_workspace(raw, refreshed_at=NOW)
    owner = m.digest('tr-account:user-private')
    assert projected['billing_account_fingerprint'] == owner
    assert 'user-private' not in json.dumps(projected) and 'email' not in json.dumps(projected)
    daily = [{'workspace_fingerprint': m.digest('ws-private'), 'account_fingerprint': ''}]
    m.link_billing_accounts(daily, [{'workspace_fingerprint': m.digest('ws-private'),
        'billing_account_fingerprint': owner, 'billing_owner_observed_at': NOW.isoformat()}],
        [{'account_fingerprint': owner, 'first_source': 'google'}])
    assert daily[0]['account_fingerprint'] == ''  # Do not relabel lost historical identity.
    assert daily[0]['billing_source'] == 'google'
    assert daily[0]['billing_identity_basis'] == 'current_workspace_owner'
    for field in ('deleted', 'federated_home'):
        assert _project_workspace({**raw, field: True}, refreshed_at=NOW)['billing_account_fingerprint'] == ''


def test_billing_conflicting_source_is_unknown_and_ownership_is_validated():
    owner = {'workspace_fingerprint': 'b'*64, 'billing_account_fingerprint': 'a'*64}
    daily = [{'workspace_fingerprint': 'b'*64}]
    journeys = [{'account_fingerprint': 'a'*64, 'first_source': s} for s in ('google', 'x')]
    m.link_billing_accounts(daily, [owner], journeys)
    assert daily[0]['billing_source'] == '(unattributed)'
    with pytest.raises(ValueError, match='Conflicting'):
        m.link_billing_accounts(daily, [owner, {**owner, 'billing_account_fingerprint': 'c'*64}], [])


@pytest.mark.parametrize('host', ['www.yahoo.com', 'search.yahoo.com', 'search.yahoo.co.jp'])
def test_yahoo_is_one_channel(host):
    assert m.canonical_source(host) == 'yahoo'


def test_onboarding_assignment_is_balanced_and_stable():
    from trusted_router.marketing_experiments import assigned_onboarding_cell
    cells = [assigned_onboarding_cell(f'{i:032x}') for i in range(2000)]
    assert set(cells) == {'run_request', 'get_answer'}
    assert 900 <= cells.count('run_request') <= 1100
    assert cells == [assigned_onboarding_cell(f'{i:032x}') for i in range(2000)]


@pytest.mark.parametrize('cell', ['run_request', 'get_answer'])
def test_onboarding_experiment_roundtrip_and_projection(cell, caplog):
    from starlette.requests import Request

    from trusted_router import acquisition as a
    from trusted_router.config import Settings
    from trusted_router.main import _ApplicationConsoleFormatter
    from trusted_router.marketing_experiments import ONBOARDING_EXPERIMENT_ID
    settings = Settings()
    now = dt.datetime.now(dt.UTC).isoformat()
    touch = {'utm_source': 'qa', 'utm_campaign': 'attribution_test', 'landing_path': '/',
             'captured_at': now, 'experiment_id': ONBOARDING_EXPERIMENT_ID, 'experiment_cell_id': cell}
    context = a.AttributionContext('a'*32, touch, touch, now)
    request = Request({'type': 'http', 'headers': []})
    request.state.acquisition_attribution = context
    snapshot = a.oauth_attribution_snapshot(request, settings, 'state')
    callback = Request({'type': 'http', 'headers': []})
    a.restore_oauth_attribution(callback, settings, 'state', snapshot)
    caplog.set_level(logging.INFO, logger='trusted_router.acquisition')
    assert a.onboarding_exposure(callback, user_id='private', workspace_id='ws-private') == cell
    record = next(r for r in caplog.records if r.getMessage() == 'acquisition.experiment_exposed')
    payload = json.loads(_ApplicationConsoleFormatter().format(record))
    assert payload['account_fingerprint'] == m.digest('tr-account:private')
    assert payload['workspace_fingerprint'] == m.digest('ws-private')
    projected = m.project_event({**payload, '_time': now}, source='cloud_logging')
    assert projected['experiment_cell_id'] == cell and projected['utm_source'] == 'qa'
    assert 'private' not in json.dumps(projected)


def test_cloud_acquisition_formatter_rejects_raw_identity():
    from trusted_router.main import _ApplicationConsoleFormatter
    record = logging.makeLogRecord({'name': 'trusted_router.acquisition',
        'levelname': 'INFO', 'msg': 'acquisition.experiment_exposed',
        'event': 'acquisition.experiment_exposed', 'account_fingerprint': 'user_private',
        'workspace_fingerprint': 'ws_private', 'prompt': 'secret'})
    payload = json.loads(_ApplicationConsoleFormatter().format(record))
    assert not {'account_fingerprint', 'workspace_fingerprint', 'prompt'} & payload.keys()


def test_first_attempt_milestones_survive_short_buffer_and_do_not_cross_accounts():
    signup = (NOW-dt.timedelta(days=10)).isoformat()
    journey = {'event_id': 'journey', 'account_fingerprint': 'a'*64,
               'workspace_fingerprint': m.digest('ws-private'), 'signup_completed_at': signup,
               'first_successful_api_call_at': NOW.isoformat()}
    attempt = ga.snapshots([ga.project(audit('start')), ga.project(audit('end', status=429))], [], NOW)
    ga.link_first_attempts([journey], attempt)
    checkpoint = {}
    ga.preserve_milestones(checkpoint, [journey])
    later = {k: v for k, v in journey.items() if not k.startswith('first_gateway_')}
    ga.preserve_milestones(checkpoint, [later])
    assert later['first_gateway_attempt_at'] == journey['first_gateway_attempt_at']
    assert later['first_gateway_http_status'] == 429
    new_owner = {k: v for k, v in later.items() if not k.startswith('first_gateway_')}
    new_owner['account_fingerprint'] = 'b'*64
    ga.preserve_milestones(checkpoint, [new_owner])
    assert 'first_gateway_attempt_at' not in new_owner


def test_gateway_source_failure_does_not_stop_conversion_export(monkeypatch, capsys):
    from tests.test_axiom_growth_worker import event
    monkeypatch.setenv('GROWTH_GATEWAY_ATTEMPTS_ENABLED', 'true')
    class IO(FakeIO):
        def gateway_audits(self, start, end):
            raise RuntimeError('secret private response')
    io = IO([event()])
    updated, _ = cycle(state(), io, NOW)
    assert updated['watermark'] != state()['watermark']
    assert 'gateway_watermark' not in updated
    assert io.sent[-1]['gateway_status'] == 'unavailable'
    assert any(r['event'] == 'acquisition.signup_completed' for r in io.sent)
    assert 'secret' not in capsys.readouterr().out


def test_established_traffic_is_not_reexported_as_acquisition_attempts():
    attempt = ga.snapshots([ga.project(audit('start')), ga.project(audit('end'))], [], NOW)
    workspace = m.digest('ws-private')
    journeys = [{'workspace_fingerprint': workspace,
                 'signup_completed_at': (NOW-dt.timedelta(days=3)).isoformat()}]
    assert ga.pre_activation_attempts(attempt, [], journeys) == attempt
    earlier = [{'workspace_fingerprint': workspace, 'first_call_at': (NOW-dt.timedelta(days=2)).isoformat()}]
    assert not ga.pre_activation_attempts(attempt, earlier, journeys)
    first_call = [{'workspace_fingerprint': workspace, 'first_call_at': NOW.isoformat()}]
    assert ga.pre_activation_attempts(attempt, first_call, journeys) == attempt


def test_monitors_without_organic_usage_are_not_customer_first_attempts():
    attempts = ga.snapshots([ga.project(audit('start')), ga.project(audit('end'))], [], NOW)
    assert not ga.pre_activation_attempts(attempts, [], [])
    assert not ga.pre_activation_attempts(attempts, [], [{'workspace_fingerprint': m.digest('ws-private')}])
    later_signup = [{'workspace_fingerprint': m.digest('ws-private'), 'signup_completed_at': NOW.isoformat()}]
    assert not ga.pre_activation_attempts(attempts, [], later_signup)


def test_owner_refresh_time_alone_does_not_reexport_years_of_usage():
    from scripts.axiom_growth.runtime import content_hash
    row = {'billing_account_fingerprint': 'a'*64, 'billing_owner_observed_at': NOW.isoformat()}
    later = {**row, 'billing_owner_observed_at': (NOW+dt.timedelta(hours=1)).isoformat()}
    assert content_hash(row) == content_hash(later)
    assert content_hash(row) != content_hash({**later, 'billing_account_fingerprint': 'b'*64})


@pytest.mark.parametrize('has_cache', [False, True])
def test_directory_failure_preserves_verified_snapshot_and_conversion_export(monkeypatch, capsys, has_cache):
    from tests.test_axiom_growth_worker import event
    monkeypatch.setenv('GROWTH_BILLING_OWNERS_ENABLED', 'true')
    class IO(FakeIO):
        def billing_owners(self):
            raise RuntimeError('private directory error')
    original = state()
    owners = [{'workspace_fingerprint': 'b'*64, 'billing_account_fingerprint': 'a'*64,
               'billing_owner_observed_at': NOW.isoformat()}] if has_cache else []
    original['billing_owners'] = owners
    if has_cache:
        original['billing_directory_read_at'] = (NOW-dt.timedelta(days=1)).isoformat()
    io = IO([event()])
    updated, _ = cycle(original, io, NOW)
    assert updated['billing_owners'] == owners
    assert updated['billing_owner_status'] == io.sent[-1]['billing_owner_status']
    assert updated.get('billing_directory_read_at') == original.get('billing_directory_read_at')
    assert io.sent[-1]['billing_owner_status'] == ('stale' if has_cache else 'unavailable')
    assert any(r['event'] == 'acquisition.signup_completed' for r in io.sent)
    assert 'private' not in capsys.readouterr().out


def test_completed_audits_expire_but_unmatched_are_retained():
    start, end = ga.project(audit('start')), ga.project(audit('end'))
    unmatched = ga.project(audit('start', instance='vm-2'))
    for row in (start, end, unmatched):
        row['_time'] = (NOW-dt.timedelta(hours=1)).isoformat()
    expired = {**unmatched, 'event_id': 'expired', 'attempt_id': 'expired',
               '_time': (NOW-dt.timedelta(days=4)).isoformat()}
    checkpoint = {'gateway_audits': [start, end, unmatched, expired]}
    class IO:
        def gateway_audits(self, start, end):
            return []
    assert ga.collect(checkpoint, IO(), NOW, NOW) == [unmatched]


def test_schema_registration_is_not_a_fake_customer_or_conversion():
    from scripts.axiom_growth.register_schema import registration
    one, two = registration(NOW), registration(NOW+dt.timedelta(minutes=1))
    assert one['event_id'] == two['event_id']
    assert one['record_type'] == 'schema_registration'
    assert one['event'] not in m.BROWSER_EVENTS | m.CONVERSION_EVENTS
    assert not {'account_fingerprint', 'anonymous_fingerprint', 'amount_microdollars',
                'input_tokens', 'output_tokens'} & one.keys()


def test_a_run_holds_the_lease_and_gives_it_back(monkeypatch):
    saved = []

    class Bucket:
        def __init__(self):
            self.generations = {'lock.json.gz': '1'}

        def load(self, name):
            if name != 'lock.json.gz':
                raise ValueError('the run fails here')
            return {'until': '2025-01-01T00:00:00Z'}, self.generations[name]

        def save(self, name, value, generation):
            expected = self.generations.get(name)
            if generation != expected:
                raise ValueError(f'generation precondition failed: expected {expected}, got {generation}')
            new_gen = str(int(generation) + 1)
            self.generations[name] = new_gen
            saved.append((generation, new_gen, m.date(value['until'])))
            return new_gen
    monkeypatch.setattr(runtime, 'Sources', Bucket)
    with pytest.raises(ValueError, match='fails here'):
        runtime.main()
    (acq_old, acq_new, held), (rel_old, rel_new, given_back) = saved
    assert (acq_old, acq_new) == ('1', '2')
    assert (rel_old, rel_new) == ('2', '3')
    assert held - given_back == runtime.LEASE == dt.timedelta(minutes=10)


def _parse_gcloud_flags(args: list[str]) -> dict[str, str | bool]:
    flags: dict[str, str | bool] = {}
    i = 0
    while i < len(args):
        token = args[i]
        assert token.startswith('--'), f'unexpected positional argument: {token!r}'
        if '=' in token:
            key, val = token.split('=', 1)
            flags[key] = val
            i += 1
        elif i + 1 < len(args) and not args[i + 1].startswith('--'):
            flags[token] = args[i + 1]
            i += 2
        else:
            flags[token] = True
            i += 1
    return flags


def _parse_env_vars(value: str) -> dict[str, str]:
    pairs = [item.split('=', 1) for item in value.split(',')]
    assert all(len(pair) == 2 for pair in pairs), value
    result = dict(pairs)
    assert len(result) == len(pairs), f'duplicate env assignment: {value!r}'
    return result


def _eval_workflow_env(env_map: dict[str, object] | None, inputs: dict[str, str]) -> dict[str, str]:
    resolved: dict[str, str] = {}
    for key, raw in (env_map or {}).items():
        text = str(raw)
        text = re.sub(r'\$\{\{\s*inputs\.([A-Za-z0-9_]+)\s*\}\}', lambda m: inputs.get(m[1], ''), text)
        text = re.sub(r'\$\{\{\s*github\.token\s*\}\}', 'test-token', text)
        assert '${{' not in text, f'unevaluated expression in workflow env {key}: {text!r}'
        resolved[key] = text
    return resolved


def _load_growth_deploy_workflow():
    from pathlib import Path

    import yaml

    workflow = yaml.safe_load(Path('.github/workflows/deploy-growth-sync.yml').read_text())
    return workflow, workflow['jobs']['deploy']


def _before_job_fixture(
    *, image: str, cpu: str, memory: str, timeout: int,
    gateway: str | None = 'true', owners: str | None = 'false',
    reverse_env: bool = False, with_decoy: bool = True,
) -> dict:
    env = []
    if gateway is not None:
        env.append({'name': 'GROWTH_GATEWAY_ATTEMPTS_ENABLED', 'value': gateway})
    if owners is not None:
        env.append({'name': 'GROWTH_BILLING_OWNERS_ENABLED', 'value': owners})
    if reverse_env:
        env.reverse()
    containers = [{
        'image': image,
        'resources': {'limits': {'cpu': cpu, 'memory': memory}},
        'env': env,
    }]
    if with_decoy:
        containers.append({
            'image': 'us-central1-docker.pkg.dev/quill-cloud-proxy/trusted-router/sidecar@sha256:' + '9' * 64,
            'resources': {'limits': {'cpu': '9', 'memory': '1Gi'}},
            'env': [
                {'name': 'GROWTH_GATEWAY_ATTEMPTS_ENABLED', 'value': 'false' if gateway == 'true' else 'true'},
                {'name': 'GROWTH_BILLING_OWNERS_ENABLED', 'value': 'false' if owners == 'true' else 'true'},
            ],
        })
    return {'spec': {'template': {'spec': {'template': {'spec': {
        'timeoutSeconds': timeout,
        'containers': containers,
    }}}}}}


def _run_workflow_steps(
    tmp_path, job, *, before_job, inputs: dict[str, str] | None = None, execute_exit: int = 0,
    run_shadow: bool = True,
):
    import os
    import shutil
    import subprocess
    import sys

    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir(parents=True, exist_ok=True)
    gcloud_log = tmp_path / 'gcloud.jsonl'
    uv_log = tmp_path / 'uv.jsonl'
    before_path = tmp_path / 'before-fixture.json'
    runner_temp = tmp_path / 'runner-temp'
    runner_temp.mkdir(parents=True, exist_ok=True)
    summary = tmp_path / 'summary.md'
    summary.write_text('')
    before_path.write_text(json.dumps(before_job))
    gcloud_log.write_text('')
    uv_log.write_text('')

    fake_gcloud_py = tmp_path / 'fake_gcloud.py'
    fake_gcloud_py.write_text(
        'import json, os, pathlib, sys\n'
        'args = sys.argv[1:]\n'
        'with open(os.environ["FAKE_GCLOUD_LOG"], "a", encoding="utf-8") as fh:\n'
        '    fh.write(json.dumps(args) + "\\n")\n'
        'if args[:3] == ["run", "jobs", "describe"]:\n'
        '    sys.stdout.write(pathlib.Path(os.environ["FAKE_BEFORE_JSON"]).read_text())\n'
        '    raise SystemExit(0)\n'
        'if args[:3] == ["run", "jobs", "execute"]:\n'
        '    raise SystemExit(int(os.environ["FAKE_EXECUTE_EXIT"]))\n'
        'if args[:3] == ["run", "jobs", "update"]:\n'
        '    raise SystemExit(0)\n'
        'raise SystemExit(2)\n'
    )
    gcloud_bin = bin_dir / 'gcloud'
    gcloud_bin.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_gcloud_py}" "$@"\n')
    gcloud_bin.chmod(0o755)

    fake_uv_py = tmp_path / 'fake_uv.py'
    fake_uv_py.write_text(
        'import json, os, sys\n'
        'with open(os.environ["FAKE_UV_LOG"], "a", encoding="utf-8") as fh:\n'
        '    fh.write(json.dumps(sys.argv[1:]) + "\\n")\n'
    )
    uv_bin = bin_dir / 'uv'
    uv_bin.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_uv_py}" "$@"\n')
    uv_bin.chmod(0o755)

    workflow_inputs = {'confirmation': 'APPLY', 'gateway_attempts': 'keep', 'billing_owners': 'keep', **(inputs or {})}
    new_image = 'us-central1-docker.pkg.dev/quill-cloud-proxy/trusted-router/growth-sync@sha256:' + 'b' * 64
    base_env = {
        **os.environ,
        'PATH': f'{bin_dir}:{os.environ["PATH"]}',
        **_eval_workflow_env(job.get('env'), workflow_inputs),
        'GROWTH_IMAGE': new_image,
        'RUNNER_TEMP': str(runner_temp),
        'GITHUB_STEP_SUMMARY': str(summary),
        'FAKE_GCLOUD_LOG': str(gcloud_log),
        'FAKE_UV_LOG': str(uv_log),
        'FAKE_BEFORE_JSON': str(before_path),
        'FAKE_EXECUTE_EXIT': str(execute_exit),
    }
    bash = shutil.which('bash') or '/bin/bash'
    steps = job['steps']
    preserve = next(s for s in steps if s.get('name', '').startswith('Preserve the existing'))
    update = next(s for s in steps if s.get('name', '').startswith('Update image'))
    shadow = steps[-1]

    results = []
    for step in (preserve, update, *([shadow] if run_shadow else [])):
        step_env = {**base_env, **_eval_workflow_env(step.get('env'), workflow_inputs)}
        proc = subprocess.run([bash, '-c', step['run']], env=step_env, capture_output=True, text=True, timeout=60)  # noqa: S603
        results.append(proc)
        if proc.returncode != 0:
            break
    calls = [json.loads(line) for line in gcloud_log.read_text().splitlines() if line]
    uv_calls = [json.loads(line) for line in uv_log.read_text().splitlines() if line]
    return results, calls, uv_calls, new_image


def test_worker_release_preserves_main_ci_gate_and_existing_configuration():
    from pathlib import Path

    from scripts.axiom_growth import writer_trial

    workflow, job = _load_growth_deploy_workflow()
    assert "github.ref == 'refs/heads/main'" in job['if']
    steps = job['steps']
    gate = next(s['run'] for s in steps if s.get('name', '').startswith('Require confirmation'))
    assert '--commit "$GITHUB_SHA"' in gate and '= success' in gate and '= APPLY' in gate
    run = '\n'.join(s.get('run', '') for s in steps)
    assert 'sha256:' in run
    for forbidden in ('--set-env-vars', '--set-secrets', '--service-account', 'add-iam-policy-binding', '--hotfix'):
        assert forbidden not in run
    # A plain redeploy must not switch a collector off; only an explicit choice changes it.
    for field in ('gateway_attempts', 'billing_owners'):
        spec = workflow[True]['workflow_dispatch']['inputs'][field]
        assert spec['default'] == 'keep' and spec['options'] == ['keep', 'true', 'false']

    # Terraform limits stay aligned with the workflow, lease, and trial run budget.
    shadow = Path('ops/growth-partition-shadow/main.tf').read_text()
    assert 'limits = { cpu = "2", memory = "8Gi" }' in shadow
    assert 'timeout         = "540s"' in shadow
    replay = Path('ops/growth-source-replay')
    seed = (replay / 'main.tf').read_text().split('"trusted-router-growth-seed-inventory"')[1]
    assert seed.count('limits = {') == 1 and 'limits = { cpu = "1", memory = "4Gi" }' in seed
    trial = (replay / 'trial.tf').read_text()
    assert 'limits = { cpu = "2", memory = "8Gi" }' in trial
    trial_timeouts = re.findall(r'timeout\s*=\s*"(\d+)s"', trial)
    assert trial_timeouts == ['540']
    trial_timeout = int(trial_timeouts[0])
    assert 2 * 121 <= writer_trial.RUN_SECONDS < 300 < trial_timeout < runtime.LEASE.total_seconds()
    assert job['env']['SHADOW_JOB'] == 'trusted-router-growth-partition-shadow'
    assert 'continue-on-error' not in steps[-1] and 'if' not in steps[-1]
    assert steps[-1]['run'].startswith('set -euo pipefail\n')  # A failed update fails the run.
    assert 'image   = local.image' in shadow and f'name     = "{job["env"]["JOB"]}"' in shadow
    assert 'data.google_cloud_run_v2_job.sync.template[0].template[0].containers[0].image' in shadow
    assert 'ignore_changes = [client, client_version]' in shadow  # What a gcloud update leaves behind.
    assert 'growth-sync@sha256:[0-9a-f]{64}$", local.image' in shadow


@pytest.mark.parametrize(
    ('tag', 'cpu', 'memory', 'timeout', 'gateway', 'owners', 'reverse_env', 'with_decoy'),
    [
        ('a', '1', '4Gi', 240, 'true', 'false', False, True),
        ('c', '4', '16Gi', 480, 'false', 'true', True, True),
        ('d', '2', '8Gi', 300, 'true', 'true', False, False),
        ('e', '1', '2Gi', 180, 'false', 'false', True, False),
    ],
)
def test_worker_release_updates_and_rolls_back_varied_configurations(
    tmp_path, tag, cpu, memory, timeout, gateway, owners, reverse_env, with_decoy,
):
    _, job = _load_growth_deploy_workflow()
    old_image = 'us-central1-docker.pkg.dev/quill-cloud-proxy/trusted-router/growth-sync@sha256:' + tag * 64
    before_job = _before_job_fixture(
        image=old_image, cpu=cpu, memory=memory, timeout=timeout,
        gateway=gateway, owners=owners, reverse_env=reverse_env, with_decoy=with_decoy,
    )

    # Happy path: updates worker, runs with --wait, does not roll back, updates shadow.
    results, calls, uv_calls, new_image = _run_workflow_steps(
        tmp_path / 'ok', job, before_job=before_job, execute_exit=0,
    )
    assert [r.returncode for r in results] == [0, 0, 0], [r.stderr for r in results]
    assert len(uv_calls) == 1 and uv_calls[0][-2:] == ['scripts.axiom_growth.provision', 'source-filter']
    assert len(calls) == 4
    assert calls[0][:4] == ['run', 'jobs', 'describe', job['env']['JOB']]
    assert calls[1][:4] == ['run', 'jobs', 'update', job['env']['JOB']]
    forward_flags = _parse_gcloud_flags(calls[1][4:])
    forward_env = _parse_env_vars(str(forward_flags.pop('--update-env-vars')))
    assert forward_flags == {
        '--project': 'quill-cloud-proxy',
        '--region': 'us-central1',
        '--image': new_image,
        '--cpu': '2',
        '--memory': '8Gi',
        '--task-timeout': '540s',
    }
    assert forward_env == {
        'GROWTH_GATEWAY_ATTEMPTS_ENABLED': gateway,
        'GROWTH_BILLING_OWNERS_ENABLED': owners,
    }
    timeout_s = int(str(forward_flags['--task-timeout']).removesuffix('s'))
    assert timeout_s + 60 == runtime.LEASE.total_seconds()
    assert calls[2][:4] == ['run', 'jobs', 'execute', job['env']['JOB']]
    assert _parse_gcloud_flags(calls[2][4:]) == {
        '--project': 'quill-cloud-proxy', '--region': 'us-central1', '--wait': True,
    }
    assert calls[3][:4] == ['run', 'jobs', 'update', job['env']['SHADOW_JOB']]
    assert _parse_gcloud_flags(calls[3][4:]) == {
        '--project': 'quill-cloud-proxy', '--region': 'us-central1',
        '--image': new_image, '--cpu': '2', '--memory': '8Gi', '--task-timeout': '540s',
    }

    # Failed execution path: rolls back to the exact previous image, CPU, memory, timeout, and flags.
    flipped_gw = 'false' if gateway == 'true' else 'true'
    flipped_ow = 'false' if owners == 'true' else 'true'
    results, calls, _, _ = _run_workflow_steps(
        tmp_path / 'fail', job, before_job=before_job,
        inputs={'gateway_attempts': flipped_gw, 'billing_owners': flipped_ow}, execute_exit=1,
    )
    assert [r.returncode for r in results] == [0, 1], [r.stderr for r in results]
    assert len(calls) == 4
    attempt_flags = _parse_gcloud_flags(calls[1][4:])
    assert _parse_env_vars(str(attempt_flags['--update-env-vars'])) == {
        'GROWTH_GATEWAY_ATTEMPTS_ENABLED': flipped_gw,
        'GROWTH_BILLING_OWNERS_ENABLED': flipped_ow,
    }
    assert calls[2][:4] == ['run', 'jobs', 'execute', job['env']['JOB']]
    assert calls[3][:4] == ['run', 'jobs', 'update', job['env']['JOB']]
    rollback_flags = _parse_gcloud_flags(calls[3][4:])
    rollback_env = _parse_env_vars(str(rollback_flags.pop('--update-env-vars')))
    assert rollback_flags == {
        '--project': 'quill-cloud-proxy',
        '--region': 'us-central1',
        '--image': old_image,
        '--cpu': cpu,
        '--memory': memory,
        '--task-timeout': f'{timeout}s',
    }
    assert rollback_env == {
        'GROWTH_GATEWAY_ATTEMPTS_ENABLED': gateway,
        'GROWTH_BILLING_OWNERS_ENABLED': owners,
    }


@pytest.mark.parametrize(('old_gateway', 'old_owners'), [('true', 'false'), ('false', 'true'), (None, None)])
@pytest.mark.parametrize('gateway_input', ['keep', 'true', 'false'])
@pytest.mark.parametrize('owners_input', ['keep', 'true', 'false'])
def test_worker_release_wires_collector_flag_inputs(
    tmp_path, old_gateway, old_owners, gateway_input, owners_input,
):
    _, job = _load_growth_deploy_workflow()
    old_image = 'us-central1-docker.pkg.dev/quill-cloud-proxy/trusted-router/growth-sync@sha256:' + 'a' * 64
    before_job = _before_job_fixture(
        image=old_image, cpu='2', memory='8Gi', timeout=540,
        gateway=old_gateway, owners=old_owners, with_decoy=True,
    )
    results, calls, _, _ = _run_workflow_steps(
        tmp_path, job, before_job=before_job,
        inputs={'gateway_attempts': gateway_input, 'billing_owners': owners_input},
        execute_exit=0, run_shadow=False,
    )
    assert [r.returncode for r in results] == [0, 0], [r.stderr for r in results]
    expected_old_gw = old_gateway if old_gateway is not None else 'false'
    expected_old_ow = old_owners if old_owners is not None else 'false'
    flags = _parse_gcloud_flags(calls[1][4:])
    assert _parse_env_vars(str(flags['--update-env-vars'])) == {
        'GROWTH_GATEWAY_ATTEMPTS_ENABLED': expected_old_gw if gateway_input == 'keep' else gateway_input,
        'GROWTH_BILLING_OWNERS_ENABLED': expected_old_ow if owners_input == 'keep' else owners_input,
    }


@pytest.mark.parametrize(
    ('defect', 'inputs'),
    [
        ('missing_image', None),
        ('null_image', None),
        ('empty_image', None),
        ('missing_cpu', None),
        ('null_cpu', None),
        ('empty_cpu', None),
        ('missing_memory', None),
        ('null_memory', None),
        ('empty_memory', None),
        ('missing_timeout', None),
        ('null_timeout', None),
        ('empty_timeout', None),
        ('malformed_timeout_suffix', None),
        ('malformed_timeout_negative', None),
        ('malformed_old_gateway', None),
        ('empty_old_gateway', None),
        ('malformed_old_owners', None),
        ('empty_old_owners', None),
        ('none', {'gateway_attempts': 'maybe'}),
        ('none', {'gateway_attempts': ''}),
        ('none', {'billing_owners': 'maybe'}),
        ('none', {'billing_owners': ''}),
    ],
)
def test_worker_release_stops_before_update_on_missing_or_malformed_field(tmp_path, defect, inputs):
    _, job = _load_growth_deploy_workflow()
    old_image = 'us-central1-docker.pkg.dev/quill-cloud-proxy/trusted-router/growth-sync@sha256:' + 'a' * 64
    before_job = _before_job_fixture(
        image=old_image, cpu='2', memory='8Gi', timeout=300,
        gateway='true', owners='false', with_decoy=False,
    )
    spec = before_job['spec']['template']['spec']['template']['spec']
    container = spec['containers'][0]
    limits = container['resources']['limits']
    if defect == 'missing_image':
        del container['image']
    elif defect == 'null_image':
        container['image'] = None
    elif defect == 'empty_image':
        container['image'] = ''
    elif defect == 'missing_cpu':
        del limits['cpu']
    elif defect == 'null_cpu':
        limits['cpu'] = None
    elif defect == 'empty_cpu':
        limits['cpu'] = ''
    elif defect == 'missing_memory':
        del limits['memory']
    elif defect == 'null_memory':
        limits['memory'] = None
    elif defect == 'empty_memory':
        limits['memory'] = ''
    elif defect == 'missing_timeout':
        del spec['timeoutSeconds']
    elif defect == 'null_timeout':
        spec['timeoutSeconds'] = None
    elif defect == 'empty_timeout':
        spec['timeoutSeconds'] = ''
    elif defect == 'malformed_timeout_suffix':
        spec['timeoutSeconds'] = '300s'
    elif defect == 'malformed_timeout_negative':
        spec['timeoutSeconds'] = -1
    elif defect == 'malformed_old_gateway':
        container['env'][0]['value'] = 'yes'
    elif defect == 'empty_old_gateway':
        container['env'][0]['value'] = ''
    elif defect == 'malformed_old_owners':
        container['env'][1]['value'] = 'yes'
    elif defect == 'empty_old_owners':
        container['env'][1]['value'] = ''

    results, calls, _, _ = _run_workflow_steps(
        tmp_path, job, before_job=before_job, inputs=inputs, execute_exit=0,
    )
    assert [r.returncode for r in results] == [0, 1]
    assert len(calls) == 1 and calls[0][:3] == ['run', 'jobs', 'describe']


@pytest.mark.parametrize('cell,label', [('run_request', 'Run my first API request'),
                                      ('get_answer', 'Get my first AI answer')])
def test_welcome_renders_actual_assigned_treatment(client, cell, label, caplog, monkeypatch):
    from trusted_router.acquisition import (
        ATTRIBUTION_COOKIE_NAME,
        AttributionContext,
        encode_attribution_cookie,
    )
    from trusted_router.marketing_experiments import ONBOARDING_EXPERIMENT_ID
    from trusted_router.routes.console import welcome
    from trusted_router.storage import STORE
    user = STORE.ensure_user('experiment@example.test')
    token, _ = STORE.create_auth_session(user_id=user.id, provider='google',
        label='experiment', ttl_seconds=3600, state='active')
    client.cookies.set('tr_session', token)
    client.cookies.set('tr_pending_reveal', 'sk-tr-test-only')
    now = dt.datetime.now(dt.UTC).isoformat()
    touch = {'utm_source': 'qa', 'utm_campaign': 'test', 'landing_path': '/', 'captured_at': now,
             'experiment_id': ONBOARDING_EXPERIMENT_ID, 'experiment_cell_id': cell}
    client.cookies.set(ATTRIBUTION_COOKIE_NAME,
        encode_attribution_cookie(AttributionContext('a'*32, touch, touch, now), client.app.state.settings))
    monkeypatch.setattr(welcome, 'live_credit_summary', lambda _: {'total_credits': 300000, 'available': 300000})
    caplog.set_level(logging.INFO, logger='trusted_router.acquisition')
    response = client.get('/console/welcome?first=1')
    assert response.status_code == 200 and label in response.text
    assert 'data-copy-template-target="welcome-agent-message"' in response.text
    assert len([r for r in caplog.records if r.getMessage() == 'acquisition.experiment_exposed']) == 1
    caplog.clear()
    monkeypatch.setattr(welcome, 'live_credit_summary', lambda _: {'total_credits': 0, 'available': 0})
    client.cookies.set('tr_pending_reveal', 'sk-tr-test-only')
    unfunded = client.get('/console/welcome?first=1')
    assert unfunded.status_code == 200 and 'data-action="run-first-call"' not in unfunded.text
    assert not any(r.getMessage() == 'acquisition.experiment_exposed' for r in caplog.records)
    client.cookies.delete('tr_pending_reveal')
    assert client.get('/console/welcome').status_code == 200
    assert not any(r.getMessage() == 'acquisition.experiment_exposed' for r in caplog.records)
