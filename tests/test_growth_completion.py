"""Regression contracts for off-path attempt and commercial-account linkage."""
import ast
import copy
import datetime as dt
import json
import logging
import re
from typing import NamedTuple

import pytest

from clickhouse.refresh_workspace_directory import _project_workspace
from scripts.axiom_growth import gateway_attempts as ga
from scripts.axiom_growth import model as m
from scripts.axiom_growth import runtime
from tests.test_axiom_growth_worker import NOW, FakeIO, cycle, event, state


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
    signup = event(workspace_fingerprint=m.digest('ws-private'), account_fingerprint='b'*64,
                   _time=(NOW-dt.timedelta(minutes=4)).isoformat())
    pair = [ga.project(audit('start')), ga.project(audit('end', status=429))]
    class IO(FakeIO):
        def __init__(self, **given):
            super().__init__([signup], **given)
            self.read = []
        def gateway_audits(self, start, end):
            found = [r for r in pair if start <= m.date(r['_time']) < end]
            self.read += found
            return copy.deepcopy(found)
        def attempts(self):
            return [r for r in self.sent if r['event'] == 'growth.gateway_attempt']
    original = state()
    original['watermark'] = (NOW-dt.timedelta(minutes=5)).isoformat()
    before = copy.deepcopy(original)
    with pytest.raises(RuntimeError):
        cycle(original, IO(fail=True), NOW)
    assert original == before
    io = IO()
    updated, _ = cycle(original, io, NOW)
    assert updated['gateway_watermark'] == (NOW-dt.timedelta(minutes=1)).isoformat()
    sent, = io.attempts()
    assert sent['event_id'] == m.digest('gateway-attempt-snapshot:' + pair[0]['attempt_id'])
    assert (sent['paired'], sent['http_status']) == (True, 429)
    assert (sent['started_at'], sent['finished_at']) == (pair[0]['_time'], pair[1]['_time'])
    # The next run reads the pair once more, and has nothing new to send.
    io = IO()
    again, changed = cycle(updated, io, NOW+dt.timedelta(minutes=5))
    assert io.read == pair and changed == 0 and not io.attempts()
    assert io.sent[-1]['gateway_status'] == 'current'
    assert again['gateway_watermark'] == (NOW+dt.timedelta(minutes=4)).isoformat()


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
    now = NOW

    class Bucket:
        def __init__(self):
            self.generations = {'lock.json.gz': '1'}

        def load(self, name):
            if name != 'lock.json.gz':
                raise ValueError('the run fails here')
            return {'until': (now - dt.timedelta(seconds=1)).isoformat()}, self.generations[name]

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
        runtime.main(utcnow=lambda: now)
    (acq_old, acq_new, held), (rel_old, rel_new, given_back) = saved
    assert (acq_old, acq_new) == ('1', '2')
    assert (rel_old, rel_new) == ('2', '3')
    assert held == now + dt.timedelta(minutes=10)
    assert given_back == now
    assert held - given_back == runtime.LEASE == dt.timedelta(minutes=10)


def _options(args: list[str]) -> list[tuple[str, str | bool]]:
    options: list[tuple[str, str | bool]] = []
    i = 0
    while i < len(args):
        token = args[i]
        assert token.startswith('--'), f'unexpected positional argument: {token!r}'
        if '=' in token:
            key, val = token.split('=', 1)
            options.append((key, val))
            i += 1
        elif i + 1 < len(args) and not args[i + 1].startswith('--'):
            options.append((token, args[i + 1]))
            i += 2
        else:
            options.append((token, True))
            i += 1
    return options


def _parse_gcloud_flags(args: list[str]) -> dict[str, str | bool]:
    options = _options(args)
    flags = dict(options)
    assert len(flags) == len(options), f'a flag twice: {args}'  # gcloud takes the last one and says nothing.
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
        text = re.sub(r'\$\{\{\s*(?:github\.event\.)?inputs\.([A-Za-z0-9_]+)\s*\}\}', lambda m: inputs.get(m[1], ''), text)
        text = re.sub(r'\$\{\{\s*github\.sha\s*\}\}', _SHA, text)
        text = re.sub(r'\$\{\{\s*(?:github\.token|secrets\.GITHUB_TOKEN)\s*\}\}', 'test-token', text)
        assert '${{' not in text, f'unevaluated expression in workflow env {key}: {text!r}'
        resolved[key] = text
    return resolved


def _dispatched(workflow, given: dict[str, str], *, offered: tuple[str, ...] = ()) -> dict[str, str]:
    """The inputs that a run has which is started by hand with these. One that does
    not fit what the workflow declares is not started. `offered` are choices beside
    those that it has today: what the steps do with one is a question of its own."""
    declared = workflow[True]['workflow_dispatch']['inputs']
    assert given.keys() <= declared.keys(), f'unexpected inputs: {given.keys() - declared.keys()}'
    inputs = {}
    for name, spec in declared.items():
        default = spec.get('default', '')
        inputs[name] = given.get(name, str(default).lower() if isinstance(default, bool) else str(default))
        assert inputs[name] or name in given or not spec.get('required'), f'{name} is not given'
        kind = spec.get('type', 'string')
        assert kind in ('string', 'choice', 'boolean'), f'{name}: {kind} is not read here'
        fits = {'string': True, 'choice': inputs[name] in (*spec.get('options', ()), *offered), 'boolean': inputs[name] in ('true', 'false')}
        assert fits[kind], f'{name}: {inputs[name]!r} is no {kind}'
    return inputs


_ON_MAIN = {'repository': 'Lore-Hex/quill-router', 'ref': 'refs/heads/main', 'event_name': 'workflow_dispatch'}


def _holds(condition: str, github: dict[str, str], *, succeeded: bool = True) -> bool:
    """Whether an `if:` lets its job or step run, for a run of this commit and as what is before it went."""
    text = re.sub(r'^\s*\$\{\{(.*)\}\}\s*$', r'\1', str(condition), flags=re.S)
    text = re.sub(r"('[^']*')|&&|\|\||!(?!=)|\s+", lambda m: m[1] or {'&&': ' and ', '||': ' or ', '!': ' not '}.get(m[0], ' '), text)
    states = {'success': succeeded, 'failure': not succeeded, 'always': True, 'cancelled': False}
    asked = []

    def worth(node: ast.expr):
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.BoolOp):
            values = [worth(value) for value in node.values]
            assert all(isinstance(value, bool) for value in values), condition
            return all(values) if isinstance(node.op, ast.And) else any(values)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return not worth(node.operand)
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], ast.Eq | ast.NotEq):
            return (worth(node.left) == worth(node.comparators[0])) is isinstance(node.ops[0], ast.Eq)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == 'github':
            return github[node.attr]
        assert isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.args, condition
        asked.append(node.func.id)
        return states[node.func.id]

    said = worth(ast.parse(text.strip(), mode='eval').body)
    assert isinstance(said, bool), condition
    # Where it does not ask how what is before it went, that has to have succeeded.
    return said and (succeeded or bool(asked))


def _load_growth_deploy_workflow():
    from pathlib import Path

    import yaml

    workflow = yaml.safe_load(Path('.github/workflows/deploy-growth-sync.yml').read_text())
    job = workflow['jobs']['deploy']
    # A job has the workflow's environment too, and its own before that.
    job['env'] = {**(workflow.pop('env', None) or {}), **(job.get('env') or {})}
    return workflow, job


def _before_job_fixture(
    *, image: str, cpu: str, memory: str, timeout: int | str,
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


class _Ran(NamedTuple):
    failed: str | None  # The id of the step that failed, and with it the job.
    output: str
    calls: list[list[str]]  # Of gcloud, for Cloud Run jobs.
    others: list[list[str]]  # The other commands, their names first, but for how often the clock was read.
    new_image: str


_COMMANDS = '''
import json, os, pathlib, subprocess, sys
name, args = os.environ["FAKE_NAME"], sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps([name, *args]) + "\\n")
said = json.loads(os.environ["FAKE_ANSWERS"])
def option(name):
    for i, arg in enumerate(args):
        if arg == name:
            return args[i + 1]
        if arg.startswith(name + "="):
            return arg.split("=", 1)[1]
def answer(what, usual=""):
    """What this call says and its exit code: the next of those a test gave, the last one from then on."""
    given = said.get(what, [usual])
    seen = pathlib.Path(os.environ["FAKE_LOG"] + "." + what.replace(" ", "_"))
    nth = len(seen.read_text()) if seen.exists() else 0
    seen.write_text("x" * (nth + 1))
    one = given[min(nth, len(given) - 1)]
    if isinstance(one, int):
        raise SystemExit(one)
    return one
clock = pathlib.Path(os.environ["FAKE_LOG"] + ".clock")
now = int(clock.read_text()) if clock.exists() else 1_800_000_000
if name == "sleep":
    # What time passes is the time that is slept, and a build is asked for in no time.
    clock.write_text(str(now + int(args[0])))
    # One that would wait for ever ends here.
    raise SystemExit(now > 1_800_000_000 + 3600)
if name == "date":
    if args != ["+%s"]:
        raise SystemExit(2)
    print(now)
    raise SystemExit(0)
if name == "gh":
    if (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")) != "test-token":
        print("gh: To use GitHub CLI in a GitHub Actions workflow, set the GH_TOKEN environment variable.", file=sys.stderr)
        raise SystemExit(4)
    runs = answer("gh", [{"status": "completed", "conclusion": "success", "event": "push"}])
    raise SystemExit(subprocess.run(["jq", "-c", option("--jq") or "."], input=json.dumps(runs), text=True).returncode)
if name != "gcloud":
    print(answer(name))
elif args[:3] == ["run", "jobs", "describe"]:
    # Without the format gcloud prints YAML.
    job = pathlib.Path(os.environ["FAKE_BEFORE_JSON"]).read_text()
    print(answer("describe", job if option("--format") == "json" else "metadata:\\n  name: " + args[3]))
elif args[:2] == ["builds", "submit"]:
    print(answer("submit", "build-1"))
elif args[:2] == ["builds", "describe"]:
    print(answer("build", "SUCCESS"))
elif args[:4] == ["artifacts", "docker", "images", "describe"]:
    print(answer("digest", os.environ["FAKE_DIGEST"]))
elif args[:2] == ["run", "jobs"] and args[2] in ("update", "execute"):
    print(answer(args[2] + " " + args[3]))
else:
    raise SystemExit(2)
'''


def _made_ready(step):
    """What a step that is another repository's gives: the one that checks out the
    code gives this commit alone, also to a release that is run once more after main moved."""
    name, ref = step['uses'].split('@')
    assert re.fullmatch('[0-9a-f]{40}', ref), step
    assert step.keys() <= {'name', 'id', 'if', 'continue-on-error', 'uses', 'with', 'timeout-minutes'}, step
    given = {what: str(said).replace(' ', '') for what, said in (step.get('with') or {}).items()}
    if name == 'actions/checkout':
        # Which is what it takes when nothing is said.
        given.setdefault('ref', '${{github.sha}}')
        assert given.pop('ref') == '${{github.sha}}', step
        for what in ('fetch-depth', 'persist-credentials'):  # What of it is taken, and what stays there of it.
            given.pop(what, None)
    if name.endswith('/gcp-auth'):
        # Without either it refuses, and as another it may not deploy.
        assert given.pop('workload_identity_provider', '') == (
            'projects/44325983244/locations/global/workloadIdentityPools/github-actions/providers/github'), step
        assert given.pop('service_account', '') == 'tr-deploy@quill-cloud-proxy.iam.gserviceaccount.com', step
    assert not given, step
    return name.rsplit('/', 1)[-1]


def _run_release(
    tmp_path, *, before_job, inputs: dict[str, str] | None = None,
    answers: dict[str, list[object]] | None = None, offered: tuple[str, ...] = (),
) -> _Ran:
    """The job as GitHub runs it, for one who has confirmed it if the inputs say no
    other: each step in its order, until one fails."""
    import shutil
    import subprocess
    import sys

    workflow, job = _load_growth_deploy_workflow()
    # Nothing beside a step's own text says how it runs, or that the job may go on without it.
    assert not (job.keys() | workflow.keys()) & {'defaults', 'continue-on-error', 'container', 'strategy', 'services'}
    # To check out, to ask what CI said, and to sign in.
    may = job.get('permissions', workflow.get('permissions'))
    assert may == {'contents': 'read', 'actions': 'read', 'id-token': 'write'}
    workflow_inputs = _dispatched(workflow, {'confirmation': 'APPLY'} if inputs is None else inputs, offered=offered)
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir(parents=True)
    log, github_env, summary = (tmp_path / name for name in ('commands.jsonl', 'github-env', 'summary.md'))
    for path in (log, github_env, summary):
        path.write_text('')
    (tmp_path / 'before.json').write_text(json.dumps(before_job))
    (tmp_path / 'commands.py').write_text(_COMMANDS)
    for name in ('date', 'gcloud', 'gh', 'git', 'sleep', 'uv'):
        command = bin_dir / name
        command.write_text(f'#!/bin/sh\nFAKE_NAME={name} exec "{sys.executable}" "{tmp_path / "commands.py"}" "$@"\n')
        command.chmod(0o755)
    # Beside those, what reads and writes text: any other command is one that no test has seen.
    for name in ('awk', 'bash', 'cat', 'cp', 'cut', 'env', 'grep', 'head', 'jq', 'mkdir', 'mktemp', 'mv', 'rm', 'sed', 'sort', 'tail', 'tee', 'tr', 'wc'):
        (bin_dir / name).symlink_to(shutil.which(name) or name)

    digest = 'sha256:' + 'b' * 64
    env = {
        # Nothing that whoever runs the tests has: a run has what is said here.
        'PATH': str(bin_dir),
        'HOME': str(tmp_path),
        **_eval_workflow_env(job.get('env'), workflow_inputs),
        'GITHUB_REPOSITORY': 'Lore-Hex/quill-router',
        'GITHUB_SHA': _SHA,
        'GITHUB_ENV': str(github_env),
        'GITHUB_STEP_SUMMARY': str(summary),
        'RUNNER_TEMP': str(tmp_path),
        'FAKE_LOG': str(log),
        'FAKE_ANSWERS': json.dumps(answers or {}),
        'FAKE_BEFORE_JSON': str(tmp_path / 'before.json'),
        'FAKE_DIGEST': digest,
    }
    failed, output = None, ''
    ready = set()
    for step in job['steps']:
        # A step runs when, and only when, all before it have succeeded, and ends the job when it fails.
        assert [_holds(step.get('if', 'success()'), _ON_MAIN, succeeded=went) for went in (True, False)] == [True, False], step
        assert step.get('continue-on-error', False) is False, step
        assert step.get('timeout-minutes', 360) >= _STEP_MINUTES.get(step.get('id'), 2), step
        if 'run' not in step:
            ready.add(_made_ready(step))
            continue
        assert 'checkout' in ready or not re.search(r'\bscripts[./]', step['run']), 'nothing is checked out yet'
        assert {'gcp-auth', 'setup-gcloud'} <= ready or not re.search(r'\bgcloud ', step['run']), 'no gcloud yet'
        assert 'setup-uv' in ready or not re.search(r'\buv ', step['run']), 'no uv yet'
        assert step.keys() <= {'name', 'id', 'if', 'continue-on-error', 'env', 'run', 'timeout-minutes'}, step
        ran = subprocess.run(  # noqa: S603
            [shutil.which('bash') or '/bin/bash', '-e', '-c', step['run']],
            env={**env, **_eval_workflow_env(step.get('env'), workflow_inputs)},
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300,
        )
        output += ran.stdout + ran.stderr
        if ran.returncode:
            failed = step['id']
            break
        env.update(line.split('=', 1) for line in github_env.read_text().splitlines())
    commands = [json.loads(line) for line in log.read_text().splitlines()]
    of_jobs = [command[1:] for command in commands if command[:3] == ['gcloud', 'run', 'jobs']]
    return _Ran(failed, output, of_jobs, [command for command in commands if command[0] != 'date' and command[1:] not in of_jobs],
                'us-central1-docker.pkg.dev/quill-cloud-proxy/trusted-router/growth-sync@' + digest)


_SHA = '1234567890' * 4
# A quarter of an hour for the build and as long as the worker may run, and a minute to begin each.
_RELEASE_MINUTES = 15 + 9 + 2
# A step that has a time of its own: the build and the worker's run are the long ones.
_STEP_MINUTES = {'build': 15 + 1, 'update': 9 + 1}


def test_worker_release_preserves_main_ci_gate_and_existing_configuration():
    from pathlib import Path

    from scripts.axiom_growth import writer_trial
    from tests import terraform_text

    workflow, job = _load_growth_deploy_workflow()
    assert set(workflow[True]) == {'workflow_dispatch'}
    assert _holds(job['if'], _ON_MAIN)
    for other in ({'repository': 'someone/quill-router'}, {'ref': 'refs/heads/other'}, {'ref': 'refs/tags/main'},
                  {'repository': 'someone/quill-router', 'ref': 'refs/heads/other'}):
        assert not _holds(job['if'], {**_ON_MAIN, **other}), other
    assert job.get('timeout-minutes', 360) >= _RELEASE_MINUTES
    # Two releases never run beside each other, and one that has begun is not stopped half way.
    assert workflow['concurrency'] == {'group': 'deploy-growth-sync', 'cancel-in-progress': False}
    assert 'concurrency' not in job
    # A plain redeploy must not switch a collector off; only an explicit choice changes it.
    for field in ('gateway_attempts', 'billing_owners'):
        spec = workflow[True]['workflow_dispatch']['inputs'][field]
        assert spec['default'] == 'keep' and spec['options'] == ['keep', 'true', 'false']

    # Terraform limits stay aligned with the workflow, lease, and trial run budget.
    def job_of(path, name):
        of = terraform_text.read(Path(path).read_text())
        return of, of.only('resource', 'google_cloud_run_v2_job', name), of.only('resource', 'google_cloud_run_v2_job', name).only('template').only('template')

    def limits(worker):
        return worker.only('containers').only('resources').mapping('limits')

    shadow, shadow_job, shadow_run = job_of('ops/growth-partition-shadow/main.tf', 'shadow')
    assert limits(shadow_run) == {'cpu': '"2"', 'memory': '"8Gi"'} and shadow_run.string('timeout') == '540s'
    _, seed_job, seed_run = job_of('ops/growth-source-replay/main.tf', 'seed')
    assert seed_job.string('name') == 'trusted-router-growth-seed-inventory' and limits(seed_run) == {'cpu': '"1"', 'memory': '"4Gi"'}
    _, _, trial_run = job_of('ops/growth-source-replay/trial.tf', 'trial')
    assert limits(trial_run) == {'cpu': '"2"', 'memory': '"8Gi"'} and trial_run.string('timeout') == '540s'
    trial_timeout = int(trial_run.string('timeout').removesuffix('s'))
    assert 2 * 121 <= writer_trial.RUN_SECONDS < 300 < trial_timeout < runtime.LEASE.total_seconds()
    assert job['env']['SHADOW_JOB'] == 'trusted-router-growth-partition-shadow' == shadow_job.string('name')

    # The shadow runs what the worker runs, by a digest.
    assert shadow_run.only('containers').given['image'] == 'local.image'
    [image] = [body.given['image'] for names, body in shadow.blocks if names == ('locals',) and 'image' in body.given]
    assert image == 'data.google_cloud_run_v2_job.sync.template[0].template[0].containers[0].image'
    assert shadow.only('data', 'google_cloud_run_v2_job', 'sync').string('name') == job['env']['JOB']
    kept = shadow_job.only('lifecycle')
    assert set(kept.given['ignore_changes'].strip('[]').split(',')) == {'client', 'client_version'}  # What a gcloud update leaves behind.
    pinned = re.fullmatch(r'can\(regex\((".*"),local\.image\)\)', kept.only('precondition').given['condition'])
    assert pinned is not None
    image = 'us-central1-docker.pkg.dev/quill-cloud-proxy/trusted-router/growth-sync'
    assert [bool(re.search(json.loads(pinned[1]), image + tag)) for tag in ('@sha256:' + 'a' * 64, '@sha256:' + 'a' * 63, ':latest')] == [True, False, False]


@pytest.mark.parametrize(
    ('image_suffix', 'cpu', 'memory', 'timeout', 'gateway', 'owners', 'reverse_env', 'with_decoy'),
    [
        # gcloud prints the time as text. The service has it as a number.
        ('@sha256:' + 'a' * 64, '1', '4Gi', '240', 'true', 'false', False, True),
        ('@sha256:' + 'c' * 64, '4', '16Gi', 480, 'false', 'true', True, True),
        ('@sha256:' + 'd' * 64, '2', '8Gi', '300', 'true', 'true', False, False),
        (':2026.12.26-rc_1', '1000m', '512Mi', 1, 'false', 'false', True, False),
    ],
)
def test_worker_release_updates_and_rolls_back_varied_configurations(
    tmp_path, image_suffix, cpu, memory, timeout, gateway, owners, reverse_env, with_decoy,
):
    job = _load_growth_deploy_workflow()[1]
    old_image = 'us-central1-docker.pkg.dev/quill-cloud-proxy/trusted-router/growth-sync' + image_suffix
    before_job = _before_job_fixture(
        image=old_image, cpu=cpu, memory=memory, timeout=timeout,
        gateway=gateway, owners=owners, reverse_env=reverse_env, with_decoy=with_decoy,
    )

    # Happy path: updates worker, runs with --wait, does not roll back, updates shadow.
    ran = _run_release(tmp_path / 'ok', before_job=before_job)
    calls, new_image = ran.calls, ran.new_image
    assert ran.failed is None, ran.output
    gh, uv, submit, build, digest = ran.others
    assert gh[:3] == ['gh', 'run', 'list']
    gh_flags = _parse_gcloud_flags(gh[3:])
    assert gh_flags.pop('--jq') and set(str(gh_flags.pop('--json')).split(',')) == {'status', 'conclusion', 'event'}
    assert gh_flags == {'--repo': 'Lore-Hex/quill-router', '--workflow': 'ci.yml', '--commit': _SHA}
    # The job has no environment of the project: what the command needs is given to it.
    python = uv.index('python')
    assert uv[:2] == ['uv', 'run'] and uv[python:] == ['python', '-m', 'scripts.axiom_growth.provision', 'source-filter']
    assert sorted(_options(uv[2:python])) == [
        ('--no-project', True), ('--with', 'google-auth'), ('--with', 'httpx'), ('--with', 'requests')]
    assert submit[:4] == ['gcloud', 'builds', 'submit', 'scripts/axiom_growth']
    assert _parse_gcloud_flags(submit[4:]) == {
        '--project': 'quill-cloud-proxy', '--config': 'scripts/axiom_growth/cloudbuild.yaml',
        '--substitutions': f'_GROWTH_TAG={_SHA}', '--async': True, '--format': 'value(id)',
    }
    assert build[:4] == ['gcloud', 'builds', 'describe', 'build-1']
    assert _parse_gcloud_flags(build[4:]) == {'--project': 'quill-cloud-proxy', '--format': 'value(status)'}
    assert digest[:6] == ['gcloud', 'artifacts', 'docker', 'images', 'describe', f'{new_image.split("@")[0]}:{_SHA}']
    assert _parse_gcloud_flags(digest[6:]) == {
        '--project': 'quill-cloud-proxy', '--format': 'value(image_summary.digest)',
    }
    assert len(calls) == 4
    assert calls[0][:4] == ['run', 'jobs', 'describe', job['env']['JOB']]
    assert _parse_gcloud_flags(calls[0][4:]) == {
        '--project': 'quill-cloud-proxy', '--region': 'us-central1', '--format': 'json',
    }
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
    assert runtime.MAX_BILLING_DIRECTORY_FUTURE == dt.timedelta(seconds=timeout_s) + dt.timedelta(minutes=5)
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
    ran = _run_release(
        tmp_path / 'fail', before_job=before_job,
        inputs={'confirmation': 'APPLY', 'gateway_attempts': flipped_gw, 'billing_owners': flipped_ow},
        answers={f'execute {job["env"]["JOB"]}': [1]},
    )
    calls = ran.calls
    assert ran.failed == _UPDATE, ran.output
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


_GATE, _KEEP, _BUILD, _UPDATE, _SHADOW = 'gate', 'keep', 'build', 'update', 'shadow'
_JOB, _SHADOW_JOB = 'trusted-router-growth-sync', 'trusted-router-growth-partition-shadow'
_GREEN = {'status': 'completed', 'conclusion': 'success', 'event': 'push'}


@pytest.mark.parametrize(
    ('step', 'answers', 'of_jobs'),
    [
        (_GATE, {'gh': [1]}, []),
        (_GATE, {'gh': [[]]}, []),
        (_GATE, {'gh': [[{**_GREEN, 'event': 'pull_request'}]]}, []),
        (_GATE, {'gh': [[{**_GREEN, 'status': 'in_progress'}]]}, []),
        (_GATE, {'gh': [[{**_GREEN, 'event': 'pull_request'}, {**_GREEN, 'conclusion': 'failure'}, _GREEN]]}, []),
        (_KEEP, {'describe': [1]}, ['describe']),
        (_KEEP, {'uv': [1]}, ['describe']),
        (_BUILD, {'submit': [1]}, ['describe']),
        (_BUILD, {'build': [1]}, ['describe']),
        (_BUILD, {'build': ['QUEUED', 'WORKING', 'FAILURE', 'SUCCESS']}, ['describe']),
        (_BUILD, {'digest': [1]}, ['describe']),
        (_BUILD, {'digest': ['']}, ['describe']),
        (_BUILD, {'digest': ['sha256:' + 'b' * 63]}, ['describe']),
        (_UPDATE, {f'update {_JOB}': [1]}, ['describe', 'update']),
        (_UPDATE, {f'execute {_JOB}': [1]}, ['describe', 'update', 'execute', 'update']),
        (_UPDATE, {f'execute {_JOB}': [1], f'update {_JOB}': ['', 1]}, ['describe', 'update', 'execute', 'update']),
        (_SHADOW, {f'update {_SHADOW_JOB}': [1]}, ['describe', 'update', 'execute', 'update']),
    ],
)
def test_worker_release_stops_at_the_command_that_fails(tmp_path, step, answers, of_jobs):
    before_job = _before_job_fixture(
        image='us-central1-docker.pkg.dev/quill-cloud-proxy/trusted-router/growth-sync@sha256:' + 'a' * 64,
        cpu='1', memory='4Gi', timeout='240',
    )
    ran = _run_release(tmp_path, before_job=before_job, answers=answers)
    assert ran.failed == step, ran.output
    assert [call[2] for call in ran.calls] == of_jobs
    assert [call[3] for call in ran.calls] == [_JOB] * (len(of_jobs) - (step == _SHADOW)) + [_SHADOW_JOB] * (step == _SHADOW)


def test_worker_release_waits_for_its_build_and_takes_a_run_of_ci_by_hand(tmp_path):
    before_job = _before_job_fixture(
        image='us-central1-docker.pkg.dev/quill-cloud-proxy/trusted-router/growth-sync@sha256:' + 'a' * 64,
        cpu='1', memory='4Gi', timeout='240',
    )
    ran = _run_release(tmp_path, before_job=before_job, answers={
        'gh': [[{**_GREEN, 'event': 'pull_request', 'conclusion': 'failure'}, {**_GREEN, 'event': 'workflow_dispatch'}]],
        'build': ['QUEUED', 'PENDING', 'WORKING', 'SUCCESS'],
    })
    assert ran.failed is None, ran.output
    assert [command[0] for command in ran.others].count('sleep') == 3
    assert [call[2] for call in ran.calls] == ['describe', 'update', 'execute', 'update']


def test_worker_release_waits_a_quarter_of_an_hour_for_its_build_and_no_longer(tmp_path):
    """By the clock of the sleeps, and without asking more than some times a minute."""
    def waited(answers):
        before_job = _before_job_fixture(
            image='us-central1-docker.pkg.dev/quill-cloud-proxy/trusted-router/growth-sync@sha256:' + 'a' * 64,
            cpu='1', memory='4Gi', timeout='240',
        )
        ran = _run_release(tmp_path / str(len(answers)), before_job=before_job, answers={'build': answers})
        slept = [int(command[1]) for command in ran.others if command[0] == 'sleep']
        asked = [command for command in ran.others if command[:3] == ['gcloud', 'builds', 'describe']]
        assert len(asked) in (len(slept), len(slept) + 1)
        return ran, slept

    ran, slept = waited(['WORKING'])
    assert ran.failed == _BUILD and [call[2] for call in ran.calls] == ['describe']
    assert min(slept) >= 5 and max(slept) <= 60 and 900 <= sum(slept) < 900 + 60
    # One that ends just before that is taken.
    enough = 899 // slept[0]
    ran, slept = waited(['WORKING'] * enough + ['SUCCESS'])
    assert ran.failed is None and len(slept) == enough


def test_a_release_is_started_only_with_what_its_inputs_take():
    workflow, _ = _load_growth_deploy_workflow()
    for given in ({'gateway_attempts': 'maybe'}, {'billing_owners': ''}, {'other': 'true'}, {}):
        with pytest.raises(AssertionError):
            _dispatched(workflow, {'confirmation': 'APPLY', **given} if given else {})
    workflow[True]['workflow_dispatch']['inputs']['confirmation']['type'] = 'boolean'
    with pytest.raises(AssertionError, match="'APPLY' is no boolean"):
        _dispatched(workflow, {'confirmation': 'APPLY'})


@pytest.mark.parametrize('confirmation', ['', 'apply', 'APPLY '])
def test_worker_release_needs_its_confirmation(tmp_path, confirmation):
    ran = _run_release(tmp_path, before_job={}, inputs={'confirmation': confirmation})
    assert ran.failed == _GATE and not ran.calls and not ran.others


def test_worker_release_is_not_confirmed_by_who_says_nothing(tmp_path):
    """Whether GitHub does not start such a run or its first step ends it."""
    workflow = _load_growth_deploy_workflow()[0]
    assert workflow[True]['workflow_dispatch']['inputs']['confirmation'].get('default', '') == ''
    try:
        ran = _run_release(tmp_path, before_job={}, inputs={})
    except AssertionError as refused:
        assert str(refused).startswith('confirmation is not given')
    else:
        assert ran.failed == _GATE and not ran.calls and not ran.others


def test_worker_release_asks_what_ci_said_as_the_run_that_it_is(tmp_path, monkeypatch):
    """A developer's own token is none that a run has."""
    monkeypatch.setenv('GH_TOKEN', 'of-a-developer')
    before_job = _before_job_fixture(
        image='us-central1-docker.pkg.dev/quill-cloud-proxy/trusted-router/growth-sync@sha256:' + 'a' * 64,
        cpu='1', memory='4Gi', timeout='240',
    )
    ran = _run_release(tmp_path, before_job=before_job)
    assert ran.failed is None, ran.output


@pytest.mark.parametrize(('old_gateway', 'old_owners'), [('true', 'false'), ('false', 'true'), (None, None)])
@pytest.mark.parametrize('gateway_input', ['keep', 'true', 'false'])
@pytest.mark.parametrize('owners_input', ['keep', 'true', 'false'])
def test_worker_release_wires_collector_flag_inputs(
    tmp_path, old_gateway, old_owners, gateway_input, owners_input,
):
    old_image = 'us-central1-docker.pkg.dev/quill-cloud-proxy/trusted-router/growth-sync@sha256:' + 'a' * 64
    before_job = _before_job_fixture(
        image=old_image, cpu='2', memory='8Gi', timeout='540',
        gateway=old_gateway, owners=old_owners, with_decoy=True,
    )
    ran = _run_release(
        tmp_path, before_job=before_job,
        inputs={'confirmation': 'APPLY', 'gateway_attempts': gateway_input, 'billing_owners': owners_input},
    )
    assert ran.failed is None, ran.output
    expected_old_gw = old_gateway if old_gateway is not None else 'false'
    expected_old_ow = old_owners if old_owners is not None else 'false'
    flags = _parse_gcloud_flags(ran.calls[1][4:])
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
        ('non_string_image', None),
        ('wrong_project_image', None),
        ('wrong_region_image', None),
        ('wrong_repo_image', None),
        ('unpinned_image', None),
        ('short_digest_image', None),
        ('uppercase_digest_image', None),
        ('empty_tag_image', None),
        ('bad_tag_space_image', None),
        ('bad_tag_dash_image', None),
        ('newline_image', None),
        ('missing_cpu', None),
        ('null_cpu', None),
        ('empty_cpu', None),
        ('non_string_cpu', None),
        ('zero_cpu', None),
        ('zero_milli_cpu', None),
        ('decimal_cpu', None),
        ('negative_cpu', None),
        ('uppercase_milli_cpu', None),
        ('word_cpu', None),
        ('newline_cpu', None),
        ('missing_memory', None),
        ('null_memory', None),
        ('empty_memory', None),
        ('non_string_memory', None),
        ('zero_gi_memory', None),
        ('zero_mi_memory', None),
        ('bad_unit_g_memory', None),
        ('bad_unit_gb_memory', None),
        ('bad_unit_ki_memory', None),
        ('lowercase_unit_memory', None),
        ('decimal_memory', None),
        ('negative_memory', None),
        ('bare_number_memory', None),
        ('newline_memory', None),
        ('missing_timeout', None),
        ('null_timeout', None),
        ('empty_timeout', None),
        ('zero_timeout', None),
        ('decimal_timeout', None),
        ('bool_timeout', None),
        ('newline_timeout', None),
        ('malformed_timeout_suffix', None),
        ('malformed_timeout_negative', None),
        ('number_zero_timeout', None),
        ('number_decimal_timeout', None),
        ('number_negative_timeout', None),
        ('malformed_old_gateway', None),
        ('empty_old_gateway', None),
        ('no_value_old_gateway', None),
        ('null_value_old_gateway', None),
        ('secret_ref_old_gateway', None),
        ('value_and_secret_ref_old_gateway', None),
        ('duplicate_old_gateway', None),
        ('bool_true_old_gateway', None),
        ('bool_false_old_gateway', None),
        ('int_old_gateway', None),
        ('malformed_old_owners', None),
        ('empty_old_owners', None),
        ('no_value_old_owners', None),
        ('null_value_old_owners', None),
        ('secret_ref_old_owners', None),
        ('value_and_secret_ref_old_owners', None),
        ('duplicate_old_owners', None),
        ('bool_true_old_owners', None),
        ('bool_false_old_owners', None),
        ('int_old_owners', None),
        ('non_array_env', None),
        ('non_object_env_entry', None),
        ('missing_name_old_gateway', None),
        ('null_name_old_gateway', None),
        ('empty_name_old_gateway', None),
        ('number_name_old_gateway', None),
        ('space_name_old_gateway', None),
        ('newline_name_old_gateway', None),
        ('missing_name_old_owners', None),
        ('null_name_old_owners', None),
        ('empty_name_old_owners', None),
        ('number_name_old_owners', None),
        ('space_name_old_owners', None),
        ('newline_name_old_owners', None),
        ('none', {'gateway_attempts': 'maybe'}),
        ('none', {'gateway_attempts': ''}),
        ('none', {'billing_owners': 'maybe'}),
        ('none', {'billing_owners': ''}),
    ],
)
def test_worker_release_stops_before_update_on_missing_or_malformed_field(tmp_path, defect, inputs):
    repo = 'us-central1-docker.pkg.dev/quill-cloud-proxy/trusted-router/growth-sync'
    old_image = repo + '@sha256:' + 'a' * 64
    before_job = _before_job_fixture(
        image=old_image, cpu='2', memory='8Gi', timeout='300',
        gateway='true', owners='false', with_decoy=False,
    )
    spec = before_job['spec']['template']['spec']['template']['spec']
    container = spec['containers'][0]
    limits = container['resources']['limits']
    image_cases = {
        'null_image': None,
        'empty_image': '',
        'non_string_image': 123,
        'wrong_project_image': 'us-central1-docker.pkg.dev/other-project/trusted-router/growth-sync@sha256:' + 'a' * 64,
        'wrong_region_image': 'us-east1-docker.pkg.dev/quill-cloud-proxy/trusted-router/growth-sync@sha256:' + 'a' * 64,
        'wrong_repo_image': 'us-central1-docker.pkg.dev/quill-cloud-proxy/trusted-router/other@sha256:' + 'a' * 64,
        'unpinned_image': repo,
        'short_digest_image': repo + '@sha256:' + 'a' * 63,
        'uppercase_digest_image': repo + '@sha256:' + 'A' * 64,
        'empty_tag_image': repo + ':',
        'bad_tag_space_image': repo + ':bad tag',
        'bad_tag_dash_image': repo + ':-bad',
        'newline_image': repo + ':v1\n',
    }
    cpu_cases = {
        'null_cpu': None, 'empty_cpu': '', 'non_string_cpu': 2, 'zero_cpu': '0',
        'zero_milli_cpu': '0m', 'decimal_cpu': '1.5', 'negative_cpu': '-1',
        'uppercase_milli_cpu': '2000M', 'word_cpu': '2cores', 'newline_cpu': '2\n',
    }
    memory_cases = {
        'null_memory': None, 'empty_memory': '', 'non_string_memory': 8, 'zero_gi_memory': '0Gi',
        'zero_mi_memory': '0Mi', 'bad_unit_g_memory': '8G', 'bad_unit_gb_memory': '8GB',
        'bad_unit_ki_memory': '8Ki', 'lowercase_unit_memory': '8gi', 'decimal_memory': '1.5Gi',
        'negative_memory': '-8Gi', 'bare_number_memory': '8192', 'newline_memory': '8Gi\n',
    }
    timeout_cases = {
        'null_timeout': None, 'empty_timeout': '', 'zero_timeout': '0', 'decimal_timeout': '300.5',
        'bool_timeout': True, 'newline_timeout': '300\n',
        'malformed_timeout_suffix': '300s', 'malformed_timeout_negative': '-1',
        'number_zero_timeout': 0, 'number_decimal_timeout': 300.5, 'number_negative_timeout': -1,
    }
    if defect == 'missing_image':
        del container['image']
    elif defect in image_cases:
        container['image'] = image_cases[defect]
    elif defect == 'missing_cpu':
        del limits['cpu']
    elif defect in cpu_cases:
        limits['cpu'] = cpu_cases[defect]
    elif defect == 'missing_memory':
        del limits['memory']
    elif defect in memory_cases:
        limits['memory'] = memory_cases[defect]
    elif defect == 'missing_timeout':
        del spec['timeoutSeconds']
    elif defect in timeout_cases:
        spec['timeoutSeconds'] = timeout_cases[defect]
    elif defect == 'non_array_env':
        container['env'] = {'GROWTH_GATEWAY_ATTEMPTS_ENABLED': 'true'}
    elif defect == 'non_object_env_entry':
        container['env'].append('not-an-entry')
    elif defect != 'none':
        idx = 0 if defect.endswith('_old_gateway') else 1
        kind = defect.removesuffix('_old_gateway').removesuffix('_old_owners')
        name = container['env'][idx]['name']
        if kind == 'malformed':
            container['env'][idx]['value'] = 'yes'
        elif kind == 'empty':
            container['env'][idx]['value'] = ''
        elif kind == 'no_value':
            container['env'][idx] = {'name': name}
        elif kind == 'null_value':
            container['env'][idx] = {'name': name, 'value': None}
        elif kind == 'secret_ref':
            container['env'][idx] = {'name': name, 'valueFrom': {'secretKeyRef': {'name': 's', 'key': 'latest'}}}
        elif kind == 'value_and_secret_ref':
            container['env'][idx] = {
                'name': name, 'value': 'true', 'valueFrom': {'secretKeyRef': {'name': 's', 'key': 'latest'}},
            }
        elif kind == 'duplicate':
            container['env'].append({'name': name, 'value': 'true'})
        elif kind == 'bool_true':
            container['env'][idx]['value'] = True
        elif kind == 'bool_false':
            container['env'][idx]['value'] = False
        elif kind == 'int':
            container['env'][idx]['value'] = 1
        elif kind == 'missing_name':
            del container['env'][idx]['name']
        elif kind.endswith('_name'):
            container['env'][idx]['name'] = {
                'null_name': None, 'empty_name': '', 'number_name': 7, 'space_name': f' {name}', 'newline_name': f'{name}\n',
            }[kind]
        else:
            pytest.fail(f'unhandled defect: {defect}')

    ran = _run_release(tmp_path, before_job=before_job, inputs={'confirmation': 'APPLY', **(inputs or {})}, offered=('maybe', ''))
    assert ran.failed == _UPDATE, ran.output
    assert [call[2] for call in ran.calls] == ['describe']


def test_worker_release_defaults_absent_env_list_to_false(tmp_path):
    old_image = 'us-central1-docker.pkg.dev/quill-cloud-proxy/trusted-router/growth-sync@sha256:' + 'a' * 64
    before_job = _before_job_fixture(
        image=old_image, cpu='2', memory='8Gi', timeout='540',
        gateway=None, owners=None, with_decoy=False,
    )
    del before_job['spec']['template']['spec']['template']['spec']['containers'][0]['env']
    ran = _run_release(tmp_path, before_job=before_job)
    assert ran.failed is None, ran.output
    flags = _parse_gcloud_flags(ran.calls[1][4:])
    assert _parse_env_vars(str(flags['--update-env-vars'])) == {
        'GROWTH_GATEWAY_ATTEMPTS_ENABLED': 'false',
        'GROWTH_BILLING_OWNERS_ENABLED': 'false',
    }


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
