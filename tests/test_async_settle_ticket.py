from __future__ import annotations

import base64
import copy
import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from trusted_router.async_settle_ticket import (
    PURPOSE,
    TYP,
    TicketSigner,
    validate_claims,
    verify_lookup_ticket,
    verify_ticket,
)
from trusted_router.billing_snapshot import BillingSnapshot, Eligibility, canonical_hash
from trusted_router.catalog_data import ModelEndpoint
from trusted_router.config import Settings
from trusted_router.detached_jws import TrustedKey, b64encode, canonical
from trusted_router.services.async_settle import (
    Admission,
    AdmissionCache,
    DrainHealth,
    Runtime,
    load_runtime,
    projection,
    snapshot_projection,
)
from trusted_router.storage_models import GatewayAuthorization
from trusted_router.types import UsageType

FIXTURE = json.loads((Path(__file__).parent / 'fixtures/async_settlement/authorize_v1.json').read_text())
CLAIMS = FIXTURE['claims']


def signer():
    key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(FIXTURE['seed_hex']))
    return TicketSigner(key, TrustedKey('async-v1-fixture', PURPOSE, FIXTURE['public_key'],
                                       'router-fixture', 'router-settlement'))


def authorization():
    return GatewayAuthorization(id='auth-v1', workspace_id='ws-v1', key_hash='key-v1',
                                model_id='openai/billing-v1', provider='openai',
                                usage_type=UsageType.CREDITS, estimated_microdollars=2,
                                credit_reservation_id='res-v1', invocation_nonce='nonce-v1')


def endpoint(**changes):
    return replace(ModelEndpoint(id='openai/billing-v1@openai/prepaid', model_id='openai/billing-v1',
                                 provider='openai', usage_type='Credits',
                                 prompt_price_microdollars_per_million_tokens=500000,
                                 completion_price_microdollars_per_million_tokens=500000), **changes)


def runtime():
    cache = AdmissionCache(lambda ws: Admission(0, 2), clock=lambda: 10.0)
    cache.health = DrainHealth(10.0, 0)
    return Runtime(signer(), cache, 'us-central1', 1)


def settings(**kwargs):
    return Settings(environment='test', **{
        'async_settle_enabled': True, 'async_settle_protection': True, 'async_settle_activity': False, **kwargs})


@pytest.mark.parametrize("decide_enabled", [False, True])
def test_literal_wire_and_fixture_signature(decide_enabled):
    assert hashlib.sha256((Path(__file__).parent / 'fixtures/async_settlement/authorize_v1.json').read_bytes()).hexdigest() == '3f8f7b08aeb89e35bdcecd85848fc5bb95b181e103f8473459af7065a79458e0'
    # Keep the frozen wire fixture byte-identical; issue 60s into its window.
    rt = runtime()
    snapshot = BillingSnapshot.model_validate(FIXTURE['response']['data']['billing_snapshot'])
    additions = snapshot_projection(authorization=authorization(), snapshot=snapshot,
                                   requested=Eligibility(), runtime=rt, settings=settings(async_settle_decide_route=decide_enabled),
                                   now=CLAIMS['iat'] + 60)
    response = {'data': {'authorization_id': 'auth-v1', 'generation_id': CLAIMS['generation_id'], **additions}}
    assert canonical(response) == canonical(FIXTURE['response'])  # signature also deterministic
    ticket = additions['settlement_ticket']
    assert verify_ticket(ticket, [rt.signer.trusted], CLAIMS, FIXTURE['verify_at']).model_dump() == CLAIMS
    assert signer().sign(CLAIMS, CLAIMS['iat']) == ticket


def test_literal_is_not_the_catalog_builder_cache_policy():
    # Explicit design discrepancy, never patch the builder to manufacture parity.
    output = projection(authorization=authorization(), endpoints=[endpoint()], requested=Eligibility(),
                        runtime=runtime(), settings=settings(), now=CLAIMS['iat'] + 60)
    rates = output['billing_snapshot']['candidates'][0]['rates']
    assert rates['cached_input_micro_per_million'] == 250000
    assert rates['cache_creation_micro_per_million'] == 625000
    assert output['billing_snapshot_hash'] != CLAIMS['snapshot_hash']
    builder = json.loads((Path(__file__).parent / 'fixtures/async_settlement/authorize_v1_builder.json').read_text())
    assert canonical({'data': {'authorization_id': 'auth-v1', 'generation_id': CLAIMS['generation_id'], **output}}) == canonical(builder['response'])
    assert verify_ticket(output['settlement_ticket'], [signer().trusted], builder['claims'], CLAIMS['iat'])
    assert output['billing_snapshot_hash'] == canonical_hash(BillingSnapshot.model_validate(output['billing_snapshot']))


@pytest.mark.parametrize('field', list(CLAIMS))
def test_every_claim_is_bound(field):
    expected = copy.deepcopy(CLAIMS)
    value = expected[field]
    expected[field] = not value if type(value) is bool else value + 1 if type(value) is int else value + '-other'
    with pytest.raises(ValueError):
        verify_ticket(signer().sign(CLAIMS, CLAIMS['iat']), [signer().trusted], expected, CLAIMS['iat'])


@pytest.mark.parametrize('field', list(CLAIMS))
def test_every_claim_required(field):
    claims = dict(CLAIMS)
    del claims[field]
    with pytest.raises(ValueError):
        signer().sign(claims, CLAIMS['iat'])
    with pytest.raises(ValueError):
        verify_ticket(FIXTURE['response']['data']['settlement_ticket'], [signer().trusted], claims, CLAIMS['iat'])


@pytest.mark.parametrize('now', [CLAIMS['iat'] - 1, CLAIMS['exp'], CLAIMS['exp'] + 1])
def test_expiry(now):
    with pytest.raises(ValueError):
        verify_ticket(FIXTURE['response']['data']['settlement_ticket'], [signer().trusted], CLAIMS, now)


@pytest.mark.parametrize('change', ['aud', 'iss', 'purpose', 'key', 'kid', 'altered'])
def test_bad_signatures_and_trust(change):
    token = FIXTURE['response']['data']['settlement_ticket']
    key = signer().trusted
    if change in {'aud', 'iss', 'purpose', 'kid'}:
        key = replace(key, **{change: 'shadow-grant' if change == 'purpose' else 'wrong'})
    elif change == 'key':
        public = Ed25519PrivateKey.from_private_bytes(bytes([2]) * 32).public_key().public_bytes_raw()
        key = replace(key, public_key_b64url=base64.urlsafe_b64encode(public).rstrip(b'=').decode())
    else:
        parts = token.split('.')
        parts[1] = base64.urlsafe_b64encode(canonical({**CLAIMS, 'workspace_id': 'wrong'})).rstrip(b'=').decode()
        token = '.'.join(parts)
    with pytest.raises(ValueError):
        verify_ticket(token, [key], CLAIMS, CLAIMS['iat'])


@pytest.mark.parametrize('config', ['missing', 'invalid', 'shadow_path', 'shadow_copy', 'shadow_kid', 'valid'])
def test_key_load_outside_request_and_no_secrets(tmp_path, caplog, config):
    private = signer().private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                            serialization.NoEncryption())
    path = tmp_path / 'ticket.pem'
    path.write_bytes(private if config != 'invalid' else b'sensitive invalid material')
    shadow = tmp_path / 'shadow.pem'
    shadow.write_bytes(private)
    opts = dict(async_settle_ticket_private_key_file=str(path), async_settle_ticket_kid='async-v1-fixture',
                async_settle_ticket_issuer='router-fixture', async_settle_ticket_audience='router-settlement',
                async_settle_authority_epoch=1)
    if config == 'missing':
        opts['async_settle_ticket_private_key_file'] = str(tmp_path / 'absent')
    if config in {'shadow_path', 'shadow_copy'}:
        opts['speculation_shadow_private_key_file'] = str(path if config == 'shadow_path' else shadow)
    if config == 'shadow_kid':
        opts['speculation_shadow_kid'] = 'async-v1-fixture'
    rt = load_runtime(settings(**opts), None)
    assert (rt.signer is not None) == (config == 'valid')
    assert not caplog.text
    path.unlink()
    if config == 'valid':
        assert rt.signer.sign(CLAIMS, CLAIMS['iat'])


def _listed(seed: int, issuer: str = 'router-fixture') -> tuple[TicketSigner, str]:
    """Another key, and its entry in the list of public keys."""
    private = Ed25519PrivateKey.from_private_bytes(bytes([seed]) * 32)
    public = b64encode(private.public_key().public_bytes_raw())
    return (TicketSigner(private, TrustedKey(f'key-{seed}', PURPOSE, public, issuer, 'router-settlement')),
            f'{issuer}~{public}')


def test_the_runtime_takes_the_tickets_of_the_listed_keys_beside_its_own(tmp_path):
    path = tmp_path / 'ticket.pem'
    path.write_bytes(signer().private.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    (retired, entry), (_, other) = _listed(1, 'issuer-of-its-own'), _listed(2)
    rt = load_runtime(settings(
        async_settle_ticket_private_key_file=str(path), async_settle_ticket_kid='async-v1-fixture',
        async_settle_ticket_issuer='router-fixture', async_settle_ticket_audience='router-settlement',
        # The signer's kid is the signer's key, though the list has another for it.
        async_settle_ticket_public_keys=json.dumps({'key-1': entry, 'async-v1-fixture': other})), None)
    assert rt.ticket_keys == (signer().trusted, retired.trusted)
    assert replace(rt, signer=None).ticket_keys == ()
    assert load_runtime(settings(), None).other_ticket_keys == ()


_ENTRY = _listed(1)[1]


@pytest.mark.parametrize('text', [
    '[]', '[["kid", "a~b"]]', '"kid"', '{', '{} {}', '{"kid": 1}', '{"kid": null}',
    f'{{"kid": "{_ENTRY}", "kid": "{_ENTRY}"}}', f'{{"": "{_ENTRY}"}}', f'{{"a b": "{_ENTRY}"}}',
    json.dumps({'kid': _ENTRY.partition('~')[2]}), json.dumps({'kid': '~' + _ENTRY.partition('~')[2]}),
    json.dumps({'kid': _ENTRY + '='}), json.dumps({'kid': _ENTRY[:-4]}), json.dumps({'kid': 'router-fixture~'}),
    json.dumps({'kid': _ENTRY, 'another': 'bad'}),
])
def test_a_list_of_keys_with_a_bad_entry_is_refused_at_the_start(text):
    with pytest.raises(ValueError, match='invalid async settle ticket public keys'):
        settings(async_settle_ticket_public_keys=text)
    assert settings(async_settle_ticket_public_keys='{}').async_settle_ticket_public_keys_by_kid == {}


def test_no_key_or_authority_never_invalidates_authorize():
    for rt in [None, Runtime(None, None, 'us-central1', 1), Runtime(signer(), None, '', 1),
               Runtime(signer(), None, 'us-central1', 0)]:
        assert projection(authorization=authorization(), endpoints=[endpoint()], requested=Eligibility(),
                          runtime=rt, settings=settings()) == {'async_eligible': False}


def test_rollout_never_inherits_key_file():
    source = Path('scripts/deploy/rollout.sh').read_text()
    lines = [line.strip() for line in source.splitlines() if 'TR_ASYNC_SETTLE_TICKET_PRIVATE_KEY_FILE' in line]
    # One literal mount path: never `${...}` inherited from the environment or a previous revision.
    assert lines == ['"TR_ASYNC_SETTLE_TICKET_PRIVATE_KEY_FILE=/secrets/async-settle/ticket.pem"']
    pins = dict(line.strip().strip('"').split('=', 1) for line in source.splitlines()
                if line.strip().startswith('"TR_ASYNC_SETTLE_'))
    assert not any('$' in value for value in pins.values())
    # The mandatory secret block mounts the same path as a file, so a missing secret fails the deploy.
    mandatory_secrets = source.split('SECRET_ENVS=(', 1)[1].split(')', 1)[0]
    mounts = dict(line.strip().strip('"').split('=', 1) for line in mandatory_secrets.splitlines()
                  if line.strip().startswith('"/'))
    assert mounts == {pins['TR_ASYNC_SETTLE_TICKET_PRIVATE_KEY_FILE']: 'trustedrouter-async-settle-ticket-key:latest'}
    assert 'add_secret_env_if_exists' not in source.split('trustedrouter-async-settle-ticket-key')[0].rsplit('\n', 2)[-2]
    # Public identity of the purpose key: distinct from the speculation shadow kid, enclave-checked audience,
    # provisioned (positive) epoch.
    assert pins['TR_ASYNC_SETTLE_TICKET_KID'] == 'tr-async-settle-2026-10a'
    assert pins['TR_ASYNC_SETTLE_TICKET_KID'] != Settings().speculation_shadow_kid
    assert pins['TR_ASYNC_SETTLE_TICKET_ISSUER'] == 'https://api.trustedrouter.com'
    assert pins['TR_ASYNC_SETTLE_TICKET_AUDIENCE'] == 'router-settlement'
    assert pins['TR_ASYNC_SETTLE_AUTHORITY_EPOCH'] == '1'
    # Accepted-work protection stays on in every stage while async work can
    # exist: admission toggles, protection does not.
    assert pins['TR_ASYNC_SETTLE_PROTECTION'] == 'true'
    assert Settings().async_settle_enabled is False
    assert Settings().async_settle_protection is False
    assert [line.strip() for line in source.splitlines() if 'TR_ASYNC_SETTLE_PROTECTION' in line] == [
        '"TR_ASYNC_SETTLE_PROTECTION=true"']
    # The reserved list is an all-mode setting (widening section 9.1), so the
    # pins parse beside the mode and the exclude list rollout.sh renders.
    from tests.test_fastpath_lists import resolved_lists
    assert '"TR_FASTPATH_PILOT_ALL=true"' in [line.strip() for line in source.splitlines()]
    config = Settings(environment='test', storage_backend='spanner-clickhouse', fastpath_pilot_all=True,
                      fastpath_pilot_exclude=resolved_lists()['TR_FASTPATH_PILOT_EXCLUDE'], **{
        key.removeprefix('TR_').lower(): value for key, value in pins.items()
    })
    # Whatever stage the rollout pins are at, admission leaves out every
    # reserved workspace.
    reserved = config.async_settle_fastpath_reserved_workspace_ids
    assert reserved == frozenset(pins['TR_ASYNC_SETTLE_FASTPATH_RESERVED_WORKSPACES'].split(',')) and reserved
    assert not any(config.async_settle_pilot_allows(workspace) for workspace in reserved)



@pytest.mark.parametrize('field', ['authorization_id', 'workspace_id', 'key_id', 'reservation_id'])
def test_ticket_preserves_native_identity_bounds(field):
    claims = {**CLAIMS, field: 'x' * 65}
    with pytest.raises(ValueError):
        signer().sign(claims, CLAIMS['iat'])


def test_status_url_encodes_identity_as_one_path_component():
    auth = authorization()
    auth.id = 'auth/v1'
    output = projection(authorization=auth, endpoints=[endpoint()], requested=Eligibility(),
                        runtime=runtime(), settings=settings(), now=CLAIMS['iat'])
    assert output['settlement_status_url'] == '/v1/settlements/auth%2Fv1.settle'


def test_shadow_grant_as_ticket_rejected():
    from trusted_router import detached_jws as jws
    from trusted_router import speculation_protocol as protocol
    from trusted_router.services.speculation_shadow import ShadowSigner

    bundle = json.loads((Path(__file__).parent / 'fixtures/speculation_v1/grant-permit-tokens.json').read_text())
    private = signer().private
    shadow_key = protocol.TrustedKey(
        'shadow-test', 'shadow-grant', FIXTURE['public_key'],
        **{field: bundle['grant_claims'][field] for field in ('iss', 'aud', 'environment', 'plane')},
    )
    token = ShadowSigner(private, shadow_key).sign(bundle['grant_claims'], bundle['context'], bundle['now'])
    trusted = jws.TrustedKey(shadow_key.kid, shadow_key.purpose, shadow_key.public_key_b64url,
                             shadow_key.iss, shadow_key.aud)
    with pytest.raises(ValueError, match='^type$'):
        verify_ticket(token, [trusted], CLAIMS, CLAIMS['iat'])
    # Exercise purpose independently of typ and schema. A valid shadow grant
    # cannot acquire ticket authority even if its wire type is allowed here.
    with pytest.raises(ValueError, match='^purpose$'):
        jws.verify(token, [trusted], protocol.SHADOW_TYP, PURPOSE)
    ticket = signer().sign(CLAIMS, CLAIMS['iat'])
    with pytest.raises(protocol.ProtocolError, match='^type$'):
        protocol.verify_grant(ticket, [shadow_key], bundle['context'], bundle['now'], shadow=True)


@pytest.mark.parametrize('seed', range(256))
def test_jws_canonical_and_base64_differential(seed):
    import random

    from trusted_router import detached_jws as jws
    from trusted_router import speculation_protocol as protocol

    rng = random.Random(seed)  # noqa: S311 - deterministic serialization corpus
    alphabet = 'abcXYZ09"\\\n\t é漢😀'
    words = [''.join(rng.choices(alphabet, k=rng.randrange(1, 40))) for _ in range(8)]
    items = [(str(i) + word, [words[::-1], rng.randrange(-(1 << 100), 1 << 100),
                            bool(i % 2), None, {'z': i, 'a': words[i]}])
             for i, word in enumerate(words)]
    rng.shuffle(items)
    claims = dict(items)
    reordered = {key: [value[0], value[1], value[2], value[3], dict(reversed(list(value[4].items())))]
                 for key, value in reversed(items)}
    raw = jws.canonical(claims)
    assert raw == protocol._canonical(claims) == jws.canonical(reordered)
    assert raw.isascii()
    assert jws.canonical(True) != jws.canonical(1)
    assert jws.b64encode(raw) == protocol._b64encode(raw)
    assert jws.b64decode(jws.b64encode(raw)) == raw
    binary = bytes(rng.randrange(256) for _ in range(seed + 1))
    assert jws.b64encode(binary) == protocol._b64encode(binary)
    assert jws.b64decode(jws.b64encode(binary)) == binary


def raw_jws(header=None, payload=None):
    from trusted_router import detached_jws as jws
    from trusted_router.async_settle_ticket import TYP

    header = jws.canonical({'alg': 'EdDSA', 'kid': signer().trusted.kid, 'typ': TYP}) if header is None else header
    payload = jws.canonical(CLAIMS) if payload is None else payload
    material = jws.b64encode(header) + '.' + jws.b64encode(payload)
    return material + '.' + jws.b64encode(signer().private.sign(material.encode('ascii')))


@pytest.mark.parametrize(('header', 'reason'), [
    ({'extra': 'field'}, 'fields'), ({'alg': 'none'}, 'algorithm'),
    ({'alg': 'HS256'}, 'algorithm'), ({'kid': 'wrong'}, 'key'),
    ({'typ': 'wrong'}, 'type'), ({'kid': ''}, 'string'), ({'kid': True}, 'string'),
    ({'kid': '<bad>'}, 'string'),
    (b'{"typ":"tr-async-settle-v1","kid":"async-v1-fixture","alg":"EdDSA"}', 'canonical_header'),
    (b'[]', 'fields'),
])
def test_jws_rejects_headers(header, reason):
    from trusted_router import detached_jws as jws
    from trusted_router.async_settle_ticket import TYP

    if isinstance(header, dict):
        header = jws.canonical({'alg': 'EdDSA', 'kid': signer().trusted.kid, 'typ': TYP, **header})
    with pytest.raises(ValueError, match='^' + reason + '$'):
        verify_ticket(raw_jws(header=header), [signer().trusted], CLAIMS, CLAIMS['iat'])


@pytest.mark.parametrize('encoded', ['', 'Zg=', 'Zg==', 'Zh', 'Zm9', 'A', 'a+b', 'a/b', 'Zg\n', 'é'])
def test_jws_rejects_noncanonical_base64(encoded):
    from trusted_router import detached_jws as jws
    from trusted_router import speculation_protocol as protocol

    for decode in (jws.b64decode, protocol._b64decode):
        with pytest.raises(ValueError, match='^base64$'):
            decode(encoded)


@pytest.mark.parametrize(('payload', 'reason'), [
    (b'{"a":1,"a":2}', 'duplicate_key'), (b'{"a":', 'json'),
    (b'{"a":NaN}', 'integer'), (b'{"a":Infinity}', 'integer'),
    (b'{"a":1.5}', 'integer'), (b'{"a":-1}', 'integer'),
    (b'{"a":9223372036854775808}', 'integer'), (b'{"a":100000000000000000000}', 'integer'),
    (b'{"a":"\\u0061"}', 'json'), (b'{"a":"\xff"}', 'json'),
    (b'[' * 17 + b']' * 17, 'json'), (b'[]', 'fields'),
])
def test_jws_malformed_payload_parity(payload, reason):
    from trusted_router import detached_jws as jws
    from trusted_router import speculation_protocol as protocol
    from trusted_router.async_settle_ticket import TYP

    trusted = signer().trusted
    old_key = protocol.TrustedKey(trusted.kid, trusted.purpose, trusted.public_key_b64url)
    token = raw_jws(payload=payload)
    for verify, key in ((jws.verify, trusted), (protocol._verify, old_key)):
        with pytest.raises(ValueError, match='^' + reason + '$'):
            verify(token, [key], TYP, PURPOSE)


@pytest.mark.parametrize('change', ['not-string', 'too-long', 'parts', 'duplicate-kid', 'truncated',
                                    'bad-public-key', 'reordered-payload', 'padded-header',
                                    'padded-payload', 'padded-signature'])
def test_jws_remaining_negative_cases(change):
    from trusted_router import detached_jws as jws

    token = raw_jws()
    keys = [signer().trusted]
    if change == 'not-string':
        token = None
    elif change == 'too-long':
        token = 'a' * 65537 + '.b.c'
    elif change == 'parts':
        token += '.extra'
    elif change == 'duplicate-kid':
        keys *= 2
    elif change == 'truncated':
        h, p, s = token.split('.')
        token = h + '.' + p + '.' + jws.b64encode(jws.b64decode(s)[:-1])
    elif change == 'bad-public-key':
        keys = [replace(keys[0], public_key_b64url=jws.b64encode(b'short'))]
    elif change == 'reordered-payload':
        token = raw_jws(payload=json.dumps(CLAIMS).encode('ascii'))
    else:
        parts = token.split('.')
        parts[{'padded-header': 0, 'padded-payload': 1, 'padded-signature': 2}[change]] += '='
        token = '.'.join(parts)
    with pytest.raises(ValueError):
        verify_ticket(token, keys, CLAIMS, CLAIMS['iat'])


@pytest.mark.parametrize('value', [float('nan'), float('inf'), float('-inf')])
def test_canonical_rejects_nonfinite_numbers(value):
    from trusted_router.detached_jws import canonical

    with pytest.raises(ValueError):
        canonical({'value': value})


@pytest.mark.parametrize('ttl', [301, 86400, 0, -1])
def test_ticket_lifetime_above_300s_is_rejected_at_signing_and_verification(ttl):
    s = signer()
    claims = {**CLAIMS, 'exp': CLAIMS['iat'] + ttl}
    with pytest.raises(ValueError):
        s.sign(claims, claims['iat'])
    # A hand-built, correctly signed long-lived ticket must fail verification too.
    header = {'alg': 'EdDSA', 'kid': s.trusted.kid, 'typ': TYP}
    material = b64encode(canonical(header)) + '.' + b64encode(canonical(claims))
    token = material + '.' + b64encode(s.private.sign(material.encode('ascii')))
    with pytest.raises(ValueError):
        verify_ticket(token, [s.trusted], claims, claims['iat'] + 1)


def test_ticket_lifetime_of_exactly_300s_is_accepted():
    s = signer()
    claims = {**CLAIMS, 'exp': CLAIMS['iat'] + 300}
    token = s.sign(claims, claims['iat'])
    assert verify_ticket(token, [s.trusted], claims, claims['iat'] + 299).exp == claims['exp']


@pytest.mark.parametrize('admission,protection', [(False, False), (False, True), (True, False)])
def test_runtime_admission_issues_no_ticket_or_admission_read(monkeypatch, admission, protection):
    config = settings()
    config.async_settle_enabled = admission
    config.async_settle_protection = protection
    rt = runtime()

    def forbidden(*args, **kwargs):
        raise AssertionError('disabled admission must neither sign nor read')

    # Snapshot projection is best-effort: record calls outside its exception handler.
    calls = []
    monkeypatch.setattr(rt.admission, 'eligible', lambda *a: calls.append('read') or forbidden())
    monkeypatch.setattr(type(rt.signer), 'sign', lambda *a: calls.append('sign') or forbidden())
    result = projection(authorization=authorization(), endpoints=[endpoint()], requested=Eligibility(),
                        runtime=rt, settings=config)
    assert not result['async_eligible']
    assert 'settlement_ticket' not in result
    assert not calls


@pytest.mark.parametrize(('ttl', 'expires'), [(61, 2001), (120, 2060), (300, 2240)])
@pytest.mark.parametrize('use_wall_clock', [False, True])
def test_backdated_ticket_literal_window(monkeypatch, ttl, expires, use_wall_clock):
    from trusted_router.services import async_settle

    monkeypatch.setattr(async_settle.time, 'time', lambda: 2000)
    rt = runtime()
    snapshot = BillingSnapshot.model_validate(FIXTURE['response']['data']['billing_snapshot'])
    output = snapshot_projection(
        authorization=authorization(), snapshot=snapshot, requested=Eligibility(),
        runtime=rt, settings=settings(async_settle_ticket_ttl_seconds=ttl),
        now=None if use_wall_clock else 2000,
    )
    expected = {**CLAIMS, 'iat': 1940, 'exp': expires}
    token = output['settlement_ticket']
    parsed = verify_ticket(token, [rt.signer.trusted], expected, 2000)
    assert parsed.model_dump() == expected  # Every other claim stays identical.
    assert parsed.exp - parsed.iat == ttl <= 300
    assert parsed.exp - 2000 == ttl - 60 > 0
    # Entire signed window, including issue time and the final forward second.
    for now in range(1940, expires):
        assert validate_claims(expected, now) == parsed
        assert verify_lookup_ticket(token, [rt.signer.trusted], now) == parsed
    for now in (1939, expires):
        with pytest.raises(ValueError, match='ticket validity'):
            validate_claims(expected, now)
        with pytest.raises(ValueError, match='ticket validity'):
            verify_ticket(token, [rt.signer.trusted], expected, now)
    with pytest.raises(ValueError, match='ticket lookup validity'):
        verify_lookup_ticket(token, [rt.signer.trusted], 1939)
    # Lookup may identify previously accepted work even after expiration.
    assert verify_lookup_ticket(token, [rt.signer.trusted], expires) == parsed


@pytest.mark.parametrize(('offset', 'accepted'), [
    (0, True), (-10, True), (-59, True), (-60, True), (-61, False), (10, True),
])
def test_backdated_ticket_enclave_clock_contract(offset, accepted):
    snapshot = BillingSnapshot.model_validate(FIXTURE['response']['data']['billing_snapshot'])
    output = snapshot_projection(
        authorization=authorization(), snapshot=snapshot, requested=Eligibility(),
        runtime=runtime(), settings=settings(), now=2000,
    )
    # Decode the actual signed router claims, not a synthetic ticket.
    claims = verify_lookup_ticket(output['settlement_ticket'], [signer().trusted], 2000)
    now = 2000 + offset
    # enclave-go/internal/trustedrouter/async_ticket_claims.go, parseAsyncTicketClaims:
    # if c.Iat > now || now >= c.Exp || c.Exp <= c.Iat || c.Exp-c.Iat > 300 { return c, false }
    rejected = (claims.iat > now or now >= claims.exp
                or claims.exp <= claims.iat or claims.exp - claims.iat > 300)
    assert (not rejected) is accepted


@pytest.mark.parametrize('ttl', [1, 59, 60, 61, 120, 300])
def test_ticket_clock_skew_configuration_fails_closed(tmp_path, ttl):
    path = tmp_path / 'ticket.pem'
    path.write_bytes(signer().private.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ))
    config = settings(
        async_settle_ticket_private_key_file=str(path),
        async_settle_ticket_kid='async-v1-fixture',
        async_settle_ticket_issuer='router-fixture',
        async_settle_ticket_audience='router-settlement',
        async_settle_ticket_ttl_seconds=ttl,
        async_settle_authority_epoch=1,
    )
    rt = load_runtime(config, None)
    assert (rt.signer is not None) is (ttl > 60)
    rt.admission = runtime().admission
    output = projection(authorization=authorization(), endpoints=[endpoint()],
                        requested=Eligibility(), runtime=rt, settings=config, now=2000)
    assert ('settlement_ticket' in output) is (ttl > 60)
    if ttl <= 60:
        assert output == {'async_eligible': False}
