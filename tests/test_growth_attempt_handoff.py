"""Production-source handoff: preserve the legacy cohort without carrying content."""
import datetime as dt
import json
import time

import pytest
from fastapi.testclient import TestClient

from scripts.axiom_growth import gateway_attempts as ga
from scripts.axiom_growth import model as m
from tests.test_growth_completion import audit
from trusted_router.config import Settings
from trusted_router.main import create_app


def frame(stage, at, status=401):
    return {'stage': stage, 'attempt_id': m.digest('gateway-attempt:gcp:123:req-1'),
            'route': '/v1/responses', 'at_ms': at, 'http_status': status if stage == 'end' else 0,
            'elapsed_ms': 250 if stage == 'end' else 0,
            'credential_fingerprint': m.digest('tr-marketing-credential:' + 'c'*64),
            'workspace_fingerprint': m.digest('ws-private') if stage == 'end' else '',
            'marketing_workspace_fingerprint': m.digest('tr-marketing-workspace:ws-private') if stage == 'end' else ''}


@pytest.fixture
def client(optional_executor):
    # App shutdown closes POST_COMMIT. Exit inside the test's executor fixture,
    # never after its monkeypatch restores the process-wide production pool.
    settings = Settings(environment='test', internal_gateway_token='fixture-only')  # noqa: S106
    with TestClient(create_app(settings, configure_store_arg=False, init_observability=False)) as value:
        yield value


URL = '/v1/internal/gateway/growth-attempts'
AUTH = {'x-trustedrouter-internal-token': 'fixture-only'}


def entry(payload):
    return {'jsonPayload': payload, 'resource': {'type': 'cloud_run_revision',
            'labels': {'service_name': 'trusted-router-internal'}}}


@pytest.mark.parametrize('status', [0, 200, 400, 401, 429, 502])
def test_receiver_to_projection_matches_both_real_legacy_boundaries(client, capfd, status):
    at = int(time.time()) * 1000
    frames = [frame('start', at), frame('end', at + 250, status)]
    assert client.post(URL, headers=AUTH, json={'frames': frames}).status_code == 204
    payloads = [json.loads(line) for line in capfd.readouterr().out.splitlines() if ga.FRAME_EVENT in line]
    assert payloads == [dict(f, event=ga.FRAME_EVENT) for f in frames]
    for f, payload in zip(frames, payloads, strict=True):
        old = audit(f['stage'], instance='123', status=status)
        old['timestamp'] = dt.datetime.fromtimestamp(f['at_ms']/1000, dt.UTC).isoformat()
        assert ga.project(entry(payload)) == ga.project(old)


@pytest.mark.parametrize('change', [{'prompt': 'private-marker'}, {'route': '/unknown'}, {'at_ms': True},
                                   {'stage': 'settle'}, {'credential_fingerprint': 'raw-key'},
                                   {'http_status': 200}, {'at_ms': 1}])
def test_entire_bad_batch_rejected_without_logging(client, capfd, change):
    good = frame('start', int(time.time()*1000))
    result = client.post(URL, headers=AUTH, json={'frames': [good, {**good, **change}]})
    assert result.status_code == 400 and 'private-marker' not in result.text
    assert ga.FRAME_EVENT not in capfd.readouterr().out


def test_bounds_and_auth_before_body(client):
    assert client.post(URL, content=b'bad').status_code == 401
    assert client.post(URL, headers=AUTH, content=b'a'*100_000).status_code == 413
    assert client.post(URL, headers={**AUTH, 'content-encoding': 'gzip'}, content=b'x').status_code == 415


def test_loss_is_operational_not_a_growth_event(client, capfd):
    r = {'source': 'c'*64, 'observed': 513, 'delivered': 512, 'lost': 1}
    assert client.post(URL, headers=AUTH, json={'frames': [], 'report': r}).status_code == 204
    values = [json.loads(line) for line in capfd.readouterr().out.splitlines() if 'gateway_attempt' in line]
    assert values == [{'event': 'growth.gateway_attempt_delivery_v1', **r}]
    assert ga.project(entry(values[0])) is None
    assert client.post(URL, headers=AUTH, json={'frames': []}).status_code == 400


def test_collector_requires_exact_schema_and_production_service():
    payload = dict(frame('end', 1790000000123), event=ga.FRAME_EVENT)
    assert ga.project(entry({**payload, 'prompt': 'private'})) is None
    assert ga.project({**entry(payload), 'resource': {'type': 'cloud_run_revision',
                      'labels': {'service_name': 'other'}}}) is None
    assert ga.project(entry({**payload, 'elapsed_ms': True})) is None
    assert ga.project(entry({**payload, 'workspace_fingerprint': 'private'})) is None


def test_window_filters_structured_frames_by_occurrence_not_delivery():
    start = dt.datetime(2026, 11, 28, 23, 59, 59, 999999, dt.UTC)
    end = start + dt.timedelta(milliseconds=500)
    query = ga.window_filter(start, end)
    assert 'jsonPayload.at_ms>=1795910400000 jsonPayload.at_ms<1795910400500' in query
    assert f'timestamp<"{(end+dt.timedelta(minutes=11)).isoformat()}"' in query
    assert f'timestamp<"{end.isoformat()}"' in query
