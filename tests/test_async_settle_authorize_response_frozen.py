"""The authorize response is main's, field for field, for every way a request can
ask for async settlement: the header absent, right, doubled or wrong, with and
without a signer, switched on or off, fresh or replayed, eligible or not.

The reference is the pinned copy of main's route that
tests/test_authorize_candidates_differential.py loads."""
# ruff: noqa: F811 - imported pytest fixture
from __future__ import annotations

import os
import time
from collections import OrderedDict
from types import SimpleNamespace

import pytest

from tests.test_async_settle_admission import request
from tests.test_async_settle_ticket import runtime, settings
from tests.test_authorize_candidates_differential import FROZEN_GATEWAY
from tests.test_gateway_authorize_spanner_operations import (
    _body,
    _seed_typed_gateway_store,
    fixed_operation_catalog,  # noqa: F401
)
from tests.test_spanner_batch_dml import _state
from trusted_router.config import Settings
from trusted_router.detached_jws import canonical
from trusted_router.routes.internal import gateway
from trusted_router.services import async_settle


def responses(monkeypatch, *, headers, has_signer, enabled, replay, eligible):
    """(this commit's response, the frozen one's with the one reviewed change)."""
    # Every name Settings reads, in either case, and no other: the suite's
    # pinned clock is a TR_ name too.
    read = {'TR_' + field.upper() for field in Settings.model_fields} | {'TR_ALLOW_LOCAL_KEY_FILE_IN_TESTS'}
    for name in [name for name in os.environ if name.upper() in read]:
        monkeypatch.delenv(name)
    monkeypatch.setattr(gateway, '_BROADCAST_EMPTY_CACHE', OrderedDict())
    _, db, key = _seed_typed_gateway_store()
    cfg = settings(_env_file=None, async_settle_enabled=enabled)
    rt = runtime()
    if not has_signer:
        rt.signer = None
    req = request(rt)
    req.scope['headers'] = [(b'x-tr-settlement-mode', value) for value in headers]
    original = gateway._gateway_authorize_response
    captured = {}

    def capture(**kwargs):
        captured.update(kwargs)
        return original(**kwargs)

    monkeypatch.setattr(gateway, '_gateway_authorize_response', capture)
    monkeypatch.setattr(gateway, '_new_gateway_authorization_id', lambda: 'auth-frozen')
    monkeypatch.setattr(async_settle, 'time', SimpleNamespace(time=lambda: 1791244801, monotonic=time.monotonic))
    body = _body(key.hash)
    body.route_type = 'chat.completions' if eligible else None
    body.invocation_nonce = 'nonce-frozen'
    gateway._authorize_gateway_sync(req, body, cfg)
    if replay:  # what _replay_response passes
        captured.update(idempotent_replay=True, stage_d_reason_override='replayed', async_effective_at=None)
    before = _state(db)
    # Later than the frozen copy: the answer to a standard-only request. It is
    # off for the ordinary requests compared here, and then changes nothing.
    known_to_frozen = {name: captured[name] for name in captured if name != 'standard_only'}
    assert captured['standard_only'] is False
    current, frozen = original(**captured), FROZEN_GATEWAY._gateway_authorize_response(**known_to_frozen)
    assert _state(db) == before, 'building a response wrote something'
    # Pull request 2219, later than the frozen copy: the enclave's terminal
    # identity binding needs the stored nonce on a fresh async answer too. It
    # is the authorization's, and nothing else about the answer changed.
    if frozen['data'].get('async_eligible') is True:
        assert 'invocation_nonce' not in frozen['data']
        frozen['data']['invocation_nonce'] = captured['authorization'].invocation_nonce
    return current, frozen


@pytest.mark.usefixtures('fixed_operation_catalog')
@pytest.mark.parametrize('headers', [[], [b'async-v1'], [b'async-v1', b'async-v1'], [b'wrong']])
@pytest.mark.parametrize('has_signer', [False, True])
@pytest.mark.parametrize('enabled', [False, True])
@pytest.mark.parametrize('replay', [False, True])
@pytest.mark.parametrize('eligible', [False, True])
def test_authorize_response_is_mains(monkeypatch, headers, has_signer, enabled, replay, eligible):
    current, frozen = responses(monkeypatch, headers=headers, has_signer=has_signer, enabled=enabled,
                                replay=replay, eligible=eligible)
    assert canonical(current) == canonical(frozen)
    # The matrix reaches both answers: only one exact header, on a fresh and
    # eligible request with a signer and the switch on, is async.
    is_async = headers == [b'async-v1'] and has_signer and enabled and eligible and not replay
    assert (current['data'].get('async_eligible') is True) == is_async
