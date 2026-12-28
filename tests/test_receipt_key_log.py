from __future__ import annotations

import base64
import binascii
import dataclasses
import hashlib
import itertools
import json
import logging
import pathlib
from collections import OrderedDict
from collections.abc import Callable
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, cast

import cbor2
import dns.message
import dns.name
import dns.rdataclass
import dns.rdatatype
import dns.resolver
import dns.rrset
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient

from trusted_router import receipt_keys as receipt_keys_module
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.receipt_keys import (
    AWS_ATTESTATION_KIND,
    AZURE_ATTESTATION_KIND,
    GCP_ATTESTATION_KIND,
    GCP_AUDIENCE,
    GCP_ISSUER,
    RECEIPT_KEY_GCP_NONCE_LABEL,
    attestation_commits_to_jwk,
    b64url_encode,
    gcp_attestation_image_digest,
    receipt_attestation_sha256,
    receipt_key_commitment,
    verify_gcp_attestation_chain,
)
from trusted_router.routes import public as public_routes
from trusted_router.services import receipt_key_collector as collector
from trusted_router.storage import InMemoryStore, configure_store
from trusted_router.storage_gcp import SpannerStore
from trusted_router.storage_models import ReceiptKey
from trusted_router.storage_postgres import PostgresStore


@pytest.fixture(autouse=True)
def _page_reads_spend_no_wall_clock(monkeypatch):
    """The route bounds each page read by 3 s of wall clock (asyncio.wait_for).
    These tests check paging, not that bound, and a page takes about 10 ms;
    on a starved CI shard the 5,001-key walk still timed out and a cursor read
    answered 503 (CI run 39489912697). Degraded paths here are driven by store
    errors, never by the timeout."""
    import asyncio

    class _Asyncio:
        @staticmethod
        async def wait_for(awaitable, timeout):
            return await awaitable

        def __getattr__(self, name):
            return getattr(asyncio, name)

    monkeypatch.setattr(public_routes, "asyncio", _Asyncio())


@pytest.mark.parametrize("error_class", [
    collector.httpx.ReadTimeout, collector.httpx.ConnectTimeout,
    collector.httpx.ReadError, collector.httpx.RemoteProtocolError,
])
def test_receipt_fetch_retries_one_transient_failure(monkeypatch, error_class) -> None:
    calls = []
    sleeps = []
    target = collector.ReceiptKeyTarget("api.example", "192.0.2.10")

    def fetch(got, *, verify_tls):
        calls.append((got, verify_tls))
        if len(calls) == 1:
            raise error_class("transient")
        return {"kid": "sample"}

    monkeypatch.setattr(collector, "_fetch_receipt_key", fetch)
    monkeypatch.setattr(collector.time, "sleep", sleeps.append)
    assert collector._fetch_receipt_key_with_retry(target, verify_tls=True) == {"kid": "sample"}
    assert calls == [(target, True), (target, True)]
    assert sleeps == [0.25]


@pytest.mark.parametrize("error,attempts", [
    (collector.httpx.ReadTimeout("unavailable"), 2),
    (ValueError("malformed receipt"), 1),
    (collector.httpx.ConnectError("certificate failure"), 1),
])
def test_receipt_fetch_failure_stays_fail_closed(monkeypatch, error, attempts) -> None:
    calls = []

    def fetch(*args, **kwargs):
        calls.append(1)
        raise error

    monkeypatch.setattr(collector, "_fetch_receipt_key", fetch)
    monkeypatch.setattr(collector.time, "sleep", lambda _: None)
    with pytest.raises(type(error)):
        collector._fetch_receipt_key_with_retry(
            collector.ReceiptKeyTarget("api.example", "192.0.2.10"), verify_tls=True,
        )
    assert len(calls) == attempts


def _jwk(seed: bytes = b"receipt-key") -> dict[str, str]:
    return {
        "kty": "OKP",
        "crv": "Ed25519",
        "x": b64url_encode(hashlib.sha256(seed).digest()),
    }


def _kid(jwk: dict[str, str]) -> str:
    return collector.receipt_kid(jwk)


def _att(payload: dict[str, object]) -> str:
    return cast(str, payload["att"])


def _jwt(payload: dict[str, object]) -> str:
    header = b64url_encode(json.dumps({"alg": "RS256", "kid": "issuer-key"}).encode())
    body = b64url_encode(json.dumps(payload).encode())
    return f"{header}.{body}.c2ln"


def _signed_gcp_jwt(
    private_key: rsa.RSAPrivateKey,
    payload: dict[str, object],
) -> tuple[str, dict[str, object]]:
    header_segment = b64url_encode(
        json.dumps({"alg": "RS256", "kid": "issuer-key"}).encode()
    )
    payload_segment = b64url_encode(json.dumps(payload).encode())
    signing_input = f"{header_segment}.{payload_segment}".encode()
    signature = private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    numbers = private_key.public_key().public_numbers()

    def integer_bytes(value: int) -> bytes:
        return value.to_bytes((value.bit_length() + 7) // 8, "big")

    jwks: dict[str, object] = {
        "keys": [
            {
                "kty": "RSA",
                "kid": "issuer-key",
                "n": b64url_encode(integer_bytes(numbers.n)),
                "e": b64url_encode(integer_bytes(numbers.e)),
            }
        ]
    }
    return f"{header_segment}.{payload_segment}.{b64url_encode(signature)}", jwks


def _gcp_nonces(jwk: dict[str, str]) -> list[str]:
    commitment_hex = receipt_key_commitment(jwk).hex()
    return [
        "11" * 32,
        "22" * 32,
        commitment_hex,
        f"{RECEIPT_KEY_GCP_NONCE_LABEL}{commitment_hex}",
    ]


def _gcp_payload(
    jwk: dict[str, str],
    *,
    kid: str | None = None,
    include_commitment: bool = True,
    marker: str | None = None,
) -> dict[str, object]:
    nonces = _gcp_nonces(jwk) if include_commitment else ["00" * 32]
    att_payload: dict[str, object] = {"eat_nonce": nonces}
    if marker is not None:
        att_payload["marker"] = marker
    return {
        "kid": kid or _kid(jwk),
        "jwk": jwk,
        "att": _jwt(att_payload),
        "att_kind": "gcp-cs-jwt",
    }


def _aws_payload(jwk: dict[str, str]) -> dict[str, object]:
    user_data = bytes(96) + receipt_key_commitment(jwk)
    cose = cbor2.dumps(
        [
            b"protected",
            {},
            cbor2.dumps({"user_data": user_data}),
            b"signature",
        ]
    )
    return {
        "kid": _kid(jwk),
        "jwk": jwk,
        "att": b64url_encode(cose),
        "att_kind": "aws-nitro-cose",
    }


def _azure_payload(jwk: dict[str, str]) -> dict[str, object]:
    runtime = base64.b64encode(
        json.dumps({"receipt_key_fp": receipt_key_commitment(jwk).hex()}).encode()
    ).decode()
    return {
        "kid": _kid(jwk),
        "jwk": jwk,
        "att": _jwt({"x-ms-runtime": runtime}),
        "att_kind": "azure-maa-jwt",
    }


def _one_target(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        collector,
        "discover_receipt_keys",
        lambda _settings: collector.ReceiptKeyDiscovery(
            [collector.ReceiptKeyTarget("api.example", "192.0.2.10")]
        ),
    )


# The collector's clock in these tests.
NOW = 1_800_000_000.0
Marker = list[str | tuple[bytes, ...]] | BaseException | None
# What _dns serves as the freshness marker unless told otherwise: one a
# minute old, for the set the membership's A record holds.
CURRENT: Marker = cast(Marker, object())


def _digest(addresses: list[str] | tuple[str, ...]) -> str:
    """The set digest, computed here from the format both repositories
    document (quill-cloud-proxy docs/runbooks/gateway-balancer.md), not by
    the collector."""
    return hashlib.sha256("\n".join(sorted(set(addresses))).encode()).hexdigest()[:16]


def _marker(at: int | float, addresses: list[str] | tuple[str, ...]) -> list[str | tuple[bytes, ...]]:
    return [f"v2 at={int(at)} set={_digest(addresses)}"]


def _txt_text(value: str | tuple[bytes, ...]) -> str:
    """One TXT value in zone-file text: each string quoted, bytes escaped."""
    strings = (value.encode(),) if isinstance(value, str) else value
    return " ".join(
        '"' + "".join(chr(b) if 0x20 <= b < 0x7F and b not in b'"\\' else f"\\{b:03d}" for b in string) + '"'
        for string in strings
    )


def _answer(qname: str, rdtype: str, values: list[str], via: str | None = None) -> dns.resolver.Answer:
    """dnspython's own Answer to one query for `qname`: the name's own
    records, or, `via` another name, a CNAME to it and that name's records,
    as a resolver returns them after following the alias."""
    query = dns.message.make_query(qname, rdtype)
    response = dns.message.make_response(query)

    def add(rrset: dns.rrset.RRset) -> None:
        # Through find_rrset, so the message's index holds it as a parsed
        # response's would.
        response.find_rrset(
            response.answer, rrset.name, rrset.rdclass, rrset.rdtype, create=True
        ).update(rrset)

    owner = qname
    if via is not None:
        add(dns.rrset.from_text(qname, 60, "IN", "CNAME", via + "."))
        owner = via + "."
    add(dns.rrset.from_text_list(owner, 60, "IN", rdtype, values))
    return dns.resolver.Answer(
        dns.name.from_text(qname), dns.rdatatype.from_text(rdtype), dns.rdataclass.IN,
        cast(dns.message.QueryMessage, response),
    )


def _dns(
    monkeypatch: pytest.MonkeyPatch,
    records: dict[str, list[str] | str | BaseException | None],
    *,
    marker: Marker = CURRENT,
    now: float = NOW,
    via: dict[str, str] | None = None,
) -> list[str]:
    """Answer lookups from ``records``; any other name fails as DNS does.

    For getaddrinfo (the canonical name and the region targets), a list is
    the name's own A records and a string is a CNAME to that name. The
    membership record is looked up through dnspython, and answered with
    dnspython's own Answer: a list is its A records, None (or no entry) a
    name that does not exist (NXDOMAIN), and an exception is raised as the
    resolver raises it. Its freshness marker, the TXT record at the same
    name, is ``marker``: a list of TXT values (a string, or the strings of
    one value as bytes), None for none (NXDOMAIN), an exception to raise, or
    by default one a minute old for the set the A record holds. ``via`` maps
    "A" or "TXT" to a name that query's answer comes through, as a CNAME:
    that name's A records from ``records``, or the marker. ``now`` is the
    collector's clock. Returns the names looked up, in order, a TXT lookup
    as "TXT <name>".
    """
    looked_up: list[str] = []
    aliases = via or {}
    monkeypatch.setattr(collector, "_now", lambda: now)

    def getaddrinfo(host: str, *_args, **_kwargs):
        looked_up.append(host)
        name = host
        while isinstance(records.get(name), str):
            name = cast(str, records[name])
        addresses = records.get(name)
        if not isinstance(addresses, list):
            raise collector.socket.gaierror(8, "nodename nor servname provided, or not known")
        return [(2, 1, 6, "", (address, 443)) for address in addresses]

    def resolve(qname: str, rdtype: str, *, lifetime: float, search: bool):
        # One query for the absolute name, never a search domain appended.
        assert (search, lifetime) == (False, collector.MEMBERSHIP_LOOKUP_SECONDS)
        assert rdtype in ("A", "TXT")
        assert qname.endswith(".")
        name = qname[:-1]
        if rdtype == "TXT":
            looked_up.append(f"TXT {name}")
            assert name.startswith(collector.MEMBERSHIP_PREFIX)
            values = marker
            if values is CURRENT:
                members = records.get(name)
                values = _marker(int(now) - 60, members if isinstance(members, list) else [])
            if isinstance(values, BaseException):
                raise values
            if values is None:
                raise collector.dns.resolver.NXDOMAIN()
            return _answer(qname, "TXT", [_txt_text(value) for value in values], aliases.get("TXT"))
        looked_up.append(name)
        answer = records.get(aliases.get("A", name))
        if isinstance(answer, BaseException):
            raise answer
        if not isinstance(answer, list):
            raise collector.dns.resolver.NXDOMAIN()
        return _answer(qname, "A", answer, aliases.get("A"))

    monkeypatch.setattr(collector.socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(collector.dns.resolver, "resolve", resolve)
    return looked_up


# The GCP gateways' per-region names, as quill-cloud-proxy's DNS reconciler
# publishes them (regional_host there: api-<region>.quillrouter.com). Addresses
# are documentation ranges; BALANCER stands for the load balancer's address.
REGIONAL_RECORDS: dict[str, list[str] | str] = {
    "api-us-central1.quillrouter.com": ["192.0.2.11", "192.0.2.12"],
    "api-us-east4.quillrouter.com": ["192.0.2.21", "192.0.2.22"],
    "api-europe-west4.quillrouter.com": ["192.0.2.31", "192.0.2.32"],
    "api-us-west1.quillrouter.com": ["192.0.2.41", "192.0.2.42"],
}
FLEET = sorted(
    address for addresses in REGIONAL_RECORDS.values() for address in cast(list[str], addresses)
)
BALANCER = "203.0.113.80"
# The attested membership the reconciler publishes beside the canonical name
# (collector.gateway_membership_name, quill-cloud-proxy reconcile_membership).
MEMBERSHIP = "_gateway-vms.api.example"
MARKER_LOOKUP = f"TXT {MEMBERSHIP}"
# A rollout of europe-west4: the region is drained, so it is no member, and its
# own name lists the replacements the rollout's gates test by address.
EU_REPLACEMENTS = ["192.0.2.33", "192.0.2.34"]
DRAINED_EU = {**REGIONAL_RECORDS, "api-europe-west4.quillrouter.com": EU_REPLACEMENTS}
SERVING_OUTSIDE_EU = [address for address in FLEET if not address.startswith("192.0.2.3")]


def _canonical_targets(addresses: list[str]) -> list[collector.ReceiptKeyTarget]:
    return sorted(collector.ReceiptKeyTarget("api.example", address) for address in addresses)


def _gcp_settings(**overrides: object) -> Settings:
    return Settings(environment="test", api_base_url="https://api.example/v1", **overrides)


def test_discovery_reads_the_membership_and_the_region_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    looked_up = _dns(
        monkeypatch,
        {
            MEMBERSHIP: ["192.0.2.1", "192.0.2.2"],
            "api.example": [BALANCER],
            "regional-endpoint.example": ["198.51.100.7"],
        },
    )
    settings = _gcp_settings(
        synthetic_gateway_region_targets="region-a=regional-endpoint.example@api-region-a.example",
    )

    assert collector.discover_receipt_keys(settings) == collector.ReceiptKeyDiscovery([
        collector.ReceiptKeyTarget("api-region-a.example", "198.51.100.7"),
        collector.ReceiptKeyTarget("api.example", "192.0.2.1"),
        collector.ReceiptKeyTarget("api.example", "192.0.2.2"),
    ])
    assert looked_up == [MARKER_LOOKUP, MEMBERSHIP, "regional-endpoint.example"]


def test_the_receipts_page_names_every_per_region_hostname() -> None:
    # The page tells clients to resolve these instead of the default API
    # hostname, which can resolve to the load balancer.
    page = (
        pathlib.Path(__file__).resolve().parents[1]
        / "src/trusted_router/templates/public/receipts.html"
    ).read_text()
    for host in collector.regional_gateway_hosts(_gcp_settings()):
        assert f"<code>{host}</code>" in page


def test_regional_gateway_hosts_are_the_reconcilers_per_region_names() -> None:
    assert collector.regional_gateway_hosts(_gcp_settings()) == list(REGIONAL_RECORDS)
    # A standalone deployment has none, whatever its regions are called.
    assert collector.regional_gateway_hosts(
        _gcp_settings(synthetic_regional_probes_enabled=False)
    ) == []
    assert collector.regional_gateway_hosts(
        _gcp_settings(regions="eu-west-3", primary_region="eu-west-3")
    ) == []


@pytest.mark.parametrize(
    "canonical",
    [FLEET, [*FLEET, BALANCER], [BALANCER], []],
    ids=["off", "mixed", "only", "canonical-name-gone"],
)
def test_the_membership_is_the_gateways_in_every_balancer_setting(
    monkeypatch: pytest.MonkeyPatch,
    canonical: list[str],
) -> None:
    # Whatever the canonical name holds (the instances, the balancer beside
    # them, the balancer alone), the targets are the membership's, each under
    # the canonical name as SNI and Host. Neither the canonical name nor a
    # per-region name is read.
    looked_up = _dns(monkeypatch, {MEMBERSHIP: FLEET, "api.example": canonical, **REGIONAL_RECORDS})

    discovery = collector.discover_receipt_keys(_gcp_settings())

    assert discovery == collector.ReceiptKeyDiscovery(_canonical_targets(FLEET), ())
    assert looked_up == [MARKER_LOOKUP, MEMBERSHIP]


@pytest.mark.parametrize(
    ("membership", "regional"),
    [
        # A drained region is no member; its own name lists the replacements.
        (SERVING_OUTSIDE_EU, DRAINED_EU),
        # A region that stopped qualifying keeps its last-good regional record.
        (SERVING_OUTSIDE_EU, REGIONAL_RECORDS),
        # A member no regional name lists: its regional certificate is not
        # ready yet, or its region's name is a cached alias.
        ([*FLEET, "192.0.2.13"], {**REGIONAL_RECORDS, "api-us-east4.quillrouter.com": "api.example"}),
    ],
    ids=["drained-region", "region-stopped-qualifying", "member-no-regional-name-lists"],
)
def test_only_members_are_targets_whatever_the_regional_names_say(
    monkeypatch: pytest.MonkeyPatch,
    membership: list[str],
    regional: dict[str, list[str] | str],
) -> None:
    _dns(monkeypatch, {MEMBERSHIP: membership, "api.example": [BALANCER], **regional})

    discovery = collector.discover_receipt_keys(_gcp_settings())

    assert discovery == collector.ReceiptKeyDiscovery(_canonical_targets(membership), ())


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (None, "the gateway membership record was refused: the record does not exist"),
        (collector.dns.resolver.NoAnswer(), "the gateway membership record was refused: it has no A record"),
        (collector.dns.resolver.LifetimeTimeout(timeout=3.0, errors=[]),
         "the gateway membership record could not be read"),
        (collector.dns.resolver.NoNameservers(), "the gateway membership record could not be read"),
        (collector.dns.resolver.NoResolverConfiguration(), "the gateway membership record could not be read"),
        (OSError("network is unreachable"), "the gateway membership record could not be read"),
        # DNS never sends an empty RRset (the resolver raises NoAnswer); this
        # is a resolver that returned one anyway.
        ([], "the gateway membership record could not be read"),
    ],
    ids=["nxdomain", "no-answer", "timeout", "no-nameservers", "no-resolver", "socket-error",
         "empty-rrset"],
)
def test_an_unreadable_membership_fails_the_run(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    answer: list[str] | BaseException | None,
    reason: str,
) -> None:
    # The run cannot know which gateways it should have read. It reads the
    # region targets, falls back to nothing, and reports itself incomplete,
    # so it answers 503 and records no heartbeat. (An address that is not
    # IPv4 cannot reach the collector: dnspython parses A rdata as IPv4.)
    looked_up = _dns(monkeypatch, {
        MEMBERSHIP: answer, "api.example": [BALANCER, *FLEET], **REGIONAL_RECORDS,
        "regional-endpoint.example": ["198.51.100.7"],
    })
    settings = _gcp_settings(
        synthetic_gateway_region_targets="region-a=regional-endpoint.example@api-region-a.example",
    )

    with caplog.at_level(logging.WARNING, logger=collector.__name__):
        discovery = collector.discover_receipt_keys(settings)

    assert discovery == collector.ReceiptKeyDiscovery(
        [collector.ReceiptKeyTarget("api-region-a.example", "198.51.100.7")],
        ((MEMBERSHIP, reason),),
    )
    assert looked_up == [MARKER_LOOKUP, MEMBERSHIP, "regional-endpoint.example"]
    assert f"receipt_key_membership_unreadable name={MEMBERSHIP}" in caplog.text

    monkeypatch.setattr(
        collector,
        "_fetch_receipt_key",
        lambda target, **_kwargs: _gcp_payload(_jwk(target.connect_ip.encode())),
    )
    monkeypatch.setattr(collector, "verify_gcp_attestation_chain", lambda _att, **_kwargs: None)
    result = collector.collect_receipt_keys(settings, store=InMemoryStore())
    assert (result["errors"], result["appended"]) == (1, 1)


@pytest.mark.parametrize(
    ("marker", "now", "refusal"),
    [
        (None, NOW, "the record does not exist"),
        (collector.dns.resolver.NoAnswer(), NOW, "it has no freshness marker"),
        (_marker(NOW - 901, FLEET), NOW, "its freshness marker is 901 s old, over the 900 s limit"),
        (_marker(NOW - 7200, FLEET), NOW, "its freshness marker is 7200 s old, over the 900 s limit"),
        (_marker(NOW + 301, FLEET), NOW, "its freshness marker is 301 s ahead of this clock"),
        # The clock is taken down to a whole second: at+901 is 901 s old,
        # and a marker 300 s ahead is 301 s ahead of a clock half a second
        # behind it.
        (_marker(NOW, FLEET), NOW + 901.0, "its freshness marker is 901 s old, over the 900 s limit"),
        (_marker(NOW + 300, FLEET), NOW - 0.5, "its freshness marker is 301 s ahead of this clock"),
        ([*_marker(NOW, FLEET), *_marker(NOW, FLEET[:-1])], NOW, "its freshness marker has 2 values, not one"),
        ([f"v2 at= set={_digest(FLEET)}"], NOW, "its freshness marker is malformed"),
        ([f"v1 at={int(NOW)} set={_digest(FLEET)}"], NOW, "its freshness marker is malformed"),
        ([f"v1 at={int(NOW)}"], NOW, "its freshness marker is malformed"),
        ([f"v2 at={int(NOW)}"], NOW, "its freshness marker is malformed"),
        ([f"v2 at={int(NOW)} set="], NOW, "its freshness marker is malformed"),
        ([f"v2 at={int(NOW)} set={_digest(FLEET)[:15]}"], NOW, "its freshness marker is malformed"),
        ([f"v2 at={int(NOW)} set={_digest(FLEET)}0"], NOW, "its freshness marker is malformed"),
        ([f"v2 at={int(NOW)} set={_digest(FLEET).upper()}"], NOW, "its freshness marker is malformed"),
        ([f"v2 at={int(NOW)} set={_digest(FLEET)} "], NOW, "its freshness marker is malformed"),
        ([f"v2  at={int(NOW)} set={_digest(FLEET)}"], NOW, "its freshness marker is malformed"),
        ([f"v2 set={_digest(FLEET)} at={int(NOW)}"], NOW, "its freshness marker is malformed"),
        ([f"v2 at=-{int(NOW)} set={_digest(FLEET)}"], NOW, "its freshness marker is malformed"),
        ([(b"v2 at=\xff set=" + _digest(FLEET).encode(),)], NOW, "its freshness marker is malformed"),
    ],
    ids=["nxdomain", "no-txt", "just-stale", "hours-stale", "ahead", "stale-fractional-now",
         "ahead-fractional-now", "two-values", "empty-time", "other-version", "v1", "no-set",
         "empty-set", "short-set", "long-set", "upper-case-set", "trailing-space", "padded",
         "reordered", "negative", "not-ascii"],
)
def test_a_membership_without_a_current_marker_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    marker: Marker,
    now: float,
    refusal: str,
) -> None:
    # The record may still be readable, and even right: it is not known to
    # be what the reconciler last verified, so the run does not use it, and
    # does not read it. A name with no TXT record at all (NXDOMAIN) has no A
    # record either; one with other records but no marker (NoAnswer) is
    # refused as such.
    looked_up = _dns(monkeypatch, {MEMBERSHIP: FLEET, "api.example": [BALANCER]}, marker=marker, now=now)

    with caplog.at_level(logging.WARNING, logger=collector.__name__):
        discovery = collector.discover_receipt_keys(_gcp_settings())

    assert discovery == collector.ReceiptKeyDiscovery(
        [], ((MEMBERSHIP, f"the gateway membership record was refused: {refusal}"),)
    )
    assert looked_up == [MARKER_LOOKUP]
    assert f"receipt_key_membership_unreadable name={MEMBERSHIP} error={refusal}" in caplog.text


@pytest.mark.parametrize(
    ("marker", "now", "age"),
    [
        (_marker(NOW, FLEET), NOW, 0),
        (_marker(NOW - collector.MEMBERSHIP_MARKER_MAX_AGE_SECONDS, FLEET), NOW, 900),
        (_marker(NOW + collector.MEMBERSHIP_MARKER_MAX_AHEAD_SECONDS, FLEET), NOW, -300),
        # Whole seconds: 900.9 s after the marker is 900 s, and a marker 300 s
        # ahead of a clock 0.9 s on is 300 s ahead.
        (_marker(NOW, FLEET), NOW + 900.9, 900),
        (_marker(NOW + 300, FLEET), NOW + 0.9, -300),
        ([(b"v2 at=", str(int(NOW) - 60).encode(), b" set=", _digest(FLEET).encode())], NOW, 60),
    ],
    ids=["now", "at-the-age-limit", "at-the-ahead-limit", "age-limit-fractional-now",
         "ahead-limit-fractional-now", "split-strings"],
)
def test_a_current_marker_vouches_for_the_membership(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    marker: Marker,
    now: float,
    age: int,
) -> None:
    _dns(monkeypatch, {MEMBERSHIP: FLEET}, marker=marker, now=now)

    with caplog.at_level(logging.INFO, logger=collector.__name__):
        discovery = collector.discover_receipt_keys(_gcp_settings())

    assert discovery == collector.ReceiptKeyDiscovery(_canonical_targets(FLEET), ())
    assert f"receipt_key_membership name={MEMBERSHIP} members={len(FLEET)} marker_age={age}\n" in (
        caplog.text
    )
    assert collector.MEMBERSHIP_MARKER_MAX_AGE_SECONDS == 900
    assert collector.MEMBERSHIP_MARKER_MAX_AHEAD_SECONDS == 300


@pytest.mark.parametrize(
    ("addresses", "digest"),
    [
        (["203.0.113.1", "203.0.113.2"], "1cf425381635d6d6"),
        (["203.0.113.2", "203.0.113.1", "203.0.113.2"], "1cf425381635d6d6"),
        (["203.0.113.1"], "a1ceb3dc7b127ea2"),
        # Sorted as strings: .10 before .9.
        (["203.0.113.9", "203.0.113.10"], "90693cea8a0f4ff3"),
        (["203.0.113.1", "203.0.113.2", "203.0.113.3"], "3316a1ea984f5649"),
    ],
)
def test_the_set_digest_is_the_reconcilers(addresses: list[str], digest: str) -> None:
    # The same vectors as quill-cloud-proxy's tools/test_reconcile_enclave_dns.py,
    # which writes the marker.
    assert collector.membership_set_digest(addresses) == digest
    assert _digest(addresses) == digest


@pytest.mark.parametrize(
    "marker",
    [
        _marker(NOW - 60, FLEET[:-1]),
        _marker(NOW - 60, [*FLEET, "192.0.2.99"]),
        _marker(NOW - 60, [*FLEET[:-1], "192.0.2.99"]),
        _marker(NOW - 60, []),
    ],
    ids=["one-member-fewer", "one-member-more", "one-member-replaced", "no-members"],
)
def test_a_marker_for_another_set_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    marker: Marker,
) -> None:
    # A current marker vouches only for the set the reconciler verified
    # before writing it; the A record now holds another (a write since
    # that the reconciler did not verify, or a resolver that cached the two
    # at different times).
    looked_up = _dns(monkeypatch, {MEMBERSHIP: FLEET, "api.example": [BALANCER]}, marker=marker)

    with caplog.at_level(logging.WARNING, logger=collector.__name__):
        discovery = collector.discover_receipt_keys(_gcp_settings())

    refusal = "its A record holds another set of addresses than its freshness marker names"
    assert discovery == collector.ReceiptKeyDiscovery(
        [], ((MEMBERSHIP, f"the gateway membership record was refused: {refusal}"),)
    )
    assert looked_up == [MARKER_LOOKUP, MEMBERSHIP]
    assert f"receipt_key_membership_unreadable name={MEMBERSHIP} error={refusal}" in caplog.text


def test_the_set_is_compared_whatever_order_the_record_answers_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _dns(monkeypatch, {MEMBERSHIP: list(reversed(FLEET))}, marker=_marker(NOW - 60, FLEET))

    assert collector.discover_receipt_keys(_gcp_settings()) == collector.ReceiptKeyDiscovery(
        _canonical_targets(FLEET), ()
    )


@pytest.mark.parametrize(
    ("via", "looked_up_names", "refusal"),
    [
        ({"TXT": "elsewhere.example"}, [MARKER_LOOKUP],
         "its freshness marker came through an alias, not from the name itself"),
        ({"A": "elsewhere.example"}, [MARKER_LOOKUP, MEMBERSHIP],
         "its A record came through an alias, not from the name itself"),
        ({"TXT": "elsewhere.example", "A": "elsewhere.example"}, [MARKER_LOOKUP],
         "its freshness marker came through an alias, not from the name itself"),
    ],
    ids=["marker-through-cname", "a-record-through-cname", "both-through-cname"],
)
def test_a_membership_answered_through_an_alias_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    via: dict[str, str],
    looked_up_names: list[str],
    refusal: str,
) -> None:
    # The name the reconciler writes is a flat A record and a TXT record,
    # never an alias. An answer through a CNAME is another name's records:
    # even one that holds the right set, under a current marker for it, is
    # not what the reconciler verified at this name.
    looked_up = _dns(
        monkeypatch,
        {MEMBERSHIP: FLEET, "elsewhere.example": FLEET},
        marker=_marker(NOW - 60, FLEET),
        via=via,
    )

    assert collector.discover_receipt_keys(_gcp_settings()) == collector.ReceiptKeyDiscovery(
        [], ((MEMBERSHIP, f"the gateway membership record was refused: {refusal}"),)
    )
    assert looked_up == looked_up_names


def test_a_marker_that_cannot_be_read_fails_the_run_like_the_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for error in (
        collector.dns.resolver.LifetimeTimeout(timeout=3.0, errors=[]),
        collector.dns.resolver.NoNameservers(),
        OSError("network is unreachable"),
    ):
        looked_up = _dns(monkeypatch, {MEMBERSHIP: FLEET}, marker=error)
        assert collector.discover_receipt_keys(_gcp_settings()) == collector.ReceiptKeyDiscovery(
            [], ((MEMBERSHIP, "the gateway membership record could not be read"),)
        )
        assert looked_up == [MARKER_LOOKUP]


def test_a_failed_publication_fails_collection_once_the_marker_is_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The reconciler's membership write fails from some pass on: canonical
    # DNS moves on without it, the record keeps the old set (here a gateway
    # since replaced), and its marker stops being refreshed. While the marker
    # is current the run reads the old set; once it is stale, the scheduler
    # route answers 503 and records no heartbeat, so the collector's
    # staleness alert fires instead of a success that read the wrong set.
    from trusted_router.routes.internal import gateway

    published_at = int(NOW)
    old_set = FLEET[:-1] + ["192.0.2.99"]
    payloads = {address: _gcp_payload(_jwk(address.encode())) for address in [*FLEET, "192.0.2.99"]}
    monkeypatch.setattr(collector, "_fetch_receipt_key", lambda target, **_: payloads[target.connect_ip])
    monkeypatch.setattr(collector, "verify_gcp_attestation_chain", lambda _att, **_kwargs: None)
    monkeypatch.setattr(
        gateway,
        "collect_receipt_keys",
        lambda settings: collector.collect_receipt_keys(settings, store=InMemoryStore()),
    )
    heartbeats: list[str] = []
    monkeypatch.setattr(gateway, "record_heartbeat", lambda name, *, settings: heartbeats.append(name))
    token = "receipt-collector-test-token"  # noqa: S105
    client = TestClient(
        create_app(
            Settings(environment="test", internal_gateway_token=token, api_base_url="https://api.example/v1"),
            configure_store_arg=False,
            init_observability=False,
        )
    )

    def collect(minutes_since_last_publication: int) -> int:
        _dns(
            monkeypatch,
            {MEMBERSHIP: old_set},
            marker=_marker(published_at, old_set),
            now=NOW + 60 * minutes_since_last_publication,
        )
        response = client.post(
            "/v1/internal/gateway/receipt-keys/collect",
            headers={"x-trustedrouter-internal-token": token},
        )
        return response.status_code

    assert collect(14) == 200
    assert heartbeats == ["job:receipt-key-collector"]
    assert collect(16) == 503
    assert heartbeats == ["job:receipt-key-collector"]


def test_targets_past_the_limit_make_the_run_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limit = collector.RECEIPT_KEY_MAX_TARGETS
    assert limit == 128
    members = [f"192.0.2.{host}" for host in range(1, limit + 2)]
    _dns(monkeypatch, {MEMBERSHIP: members})

    discovery = collector.discover_receipt_keys(_gcp_settings())

    assert len(discovery.targets) == limit
    assert discovery.targets == _canonical_targets(members)[:limit]
    assert discovery.incomplete == (
        ("api.example", "129 targets discovered; the 1 past the limit of 128 were not read"),
    )
    monkeypatch.setattr(
        collector,
        "_fetch_receipt_key",
        lambda target, **_kwargs: _gcp_payload(_jwk(target.connect_ip.encode())),
    )
    monkeypatch.setattr(collector, "verify_gcp_attestation_chain", lambda _att, **_kwargs: None)
    result = collector.collect_receipt_keys(_gcp_settings(), store=InMemoryStore())
    assert (result["discovered"], result["appended"], result["errors"]) == (limit, limit, 1)

    # At the limit itself every target is read and nothing is missing.
    _dns(monkeypatch, {MEMBERSHIP: members[:limit]})
    assert collector.discover_receipt_keys(_gcp_settings()) == collector.ReceiptKeyDiscovery(
        _canonical_targets(members[:limit]), ()
    )


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (None, "the name could not be resolved"),
        ([], "the name has no IPv4 address"),
    ],
    ids=["failed", "empty"],
)
def test_a_region_target_without_an_address_makes_the_run_incomplete(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    answer: list[str] | None,
    reason: str,
) -> None:
    _dns(monkeypatch, {
        MEMBERSHIP: ["192.0.2.1"],
        "regional-endpoint.example": answer,
        "other-endpoint.example": ["198.51.100.8"],
    })
    settings = _gcp_settings(
        synthetic_gateway_region_targets=(
            "region-a=regional-endpoint.example@api-region-a.example,"
            "region-b=other-endpoint.example@api-region-b.example"
        ),
    )

    with caplog.at_level(logging.WARNING, logger=collector.__name__):
        discovery = collector.discover_receipt_keys(settings)

    assert discovery == collector.ReceiptKeyDiscovery(
        [
            collector.ReceiptKeyTarget("api-region-b.example", "198.51.100.8"),
            collector.ReceiptKeyTarget("api.example", "192.0.2.1"),
        ],
        (("regional-endpoint.example", f"region target region-a: {reason}"),),
    )
    assert "receipt_key_dns_failed host=api-region-a.example endpoint=regional-endpoint.example" in caplog.text


def test_a_standalone_deployment_reads_the_canonical_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No reconciler, no membership record: the canonical name's A records, as
    # always. No marker is asked for either.
    looked_up = _dns(
        monkeypatch, {"api.example": ["192.0.2.1", "192.0.2.2"], MEMBERSHIP: FLEET}, marker=None
    )
    settings = _gcp_settings(synthetic_regional_probes_enabled=False)

    discovery = collector.discover_receipt_keys(settings)

    assert discovery == collector.ReceiptKeyDiscovery(
        _canonical_targets(["192.0.2.1", "192.0.2.2"]), ()
    )
    assert looked_up == ["api.example"]

    # A canonical name that cannot be resolved, or has no IPv4 address, is
    # an incomplete run there too.
    for answer, reason in ((None, "the name could not be resolved"), ([], "the name has no IPv4 address")):
        _dns(monkeypatch, {"api.example": answer})
        assert collector.discover_receipt_keys(settings) == collector.ReceiptKeyDiscovery(
            [], (("api.example", reason),)
        )


def test_the_membership_name_is_derived_from_the_canonical_name() -> None:
    assert collector.gateway_membership_name("api.example") == MEMBERSHIP
    assert collector.gateway_membership_name("api.trustedrouter.com.") == (
        "_gateway-vms.api.trustedrouter.com"
    )


def test_collection_reads_every_member_once_and_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _dns(monkeypatch, {MEMBERSHIP: FLEET, "api.example": [BALANCER], **REGIONAL_RECORDS})
    payloads = {address: _gcp_payload(_jwk(address.encode())) for address in FLEET}
    unreachable: set[str] = set()

    def fetch(target: collector.ReceiptKeyTarget, *, verify_tls: bool) -> dict[str, object]:
        assert target.host == "api.example"
        assert target.connect_ip != BALANCER
        if target.connect_ip in unreachable:
            raise collector.httpx.ConnectError("connection refused")
        return payloads[target.connect_ip]

    monkeypatch.setattr(collector, "_fetch_receipt_key", fetch)
    monkeypatch.setattr(collector, "verify_gcp_attestation_chain", lambda _att, **_kwargs: None)
    store = InMemoryStore()

    result = collector.collect_receipt_keys(_gcp_settings(), store=store)

    assert result["discovered"] == result["appended"] == len(FLEET)
    assert result["errors"] == 0
    assert sorted(row.kid for row in store.list_receipt_keys()) == sorted(
        _kid(_jwk(address.encode())) for address in FLEET
    )

    # A member that cannot be read fails closed like any target, and the
    # run is incomplete, while the other members' keys are still kept.
    unreachable.add(FLEET[0])
    failing = InMemoryStore()
    result = collector.collect_receipt_keys(_gcp_settings(), store=failing)
    assert result["errors"] == 1
    assert _kid(_jwk(FLEET[0].encode())) not in {row.kid for row in failing.list_receipt_keys()}
    assert len(failing.list_receipt_keys()) == len(FLEET) - 1


def test_instance_fetch_connects_by_ip_with_gateway_sni_and_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class Response:
        def raise_for_status(self) -> None:
            return None

        def iter_bytes(self, *, chunk_size: int):
            assert chunk_size == 64 * 1024
            yield b'{"kid":"sample"}'

        def close(self) -> None:
            captured["closed"] = True

    class Client:
        def __init__(self, **kwargs) -> None:
            captured["client"] = kwargs

        def __enter__(self):
            return self

        def __exit__(self, *_args) -> None:
            return None

        def build_request(self, method: str, url: str, **kwargs):
            captured.update({"method": method, "url": url, **kwargs})
            return object()

        def send(self, _request: object, *, stream: bool) -> Response:
            assert stream is True
            return Response()

    monkeypatch.setattr(collector.httpx, "Client", Client)

    assert collector._fetch_receipt_key(  # noqa: SLF001 - transport contract
        collector.ReceiptKeyTarget("api.example", "192.0.2.10"),
        verify_tls=True,
    ) == {"kid": "sample"}
    assert captured["url"] == "https://192.0.2.10/receipt-key"
    assert captured["headers"] == {"Host": "api.example", "Accept": "application/json"}
    assert captured["extensions"] == {"sni_hostname": "api.example"}
    assert captured["closed"] is True


def test_instance_fetch_enforces_size_limit_while_streaming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chunks_read = 0

    class Response:
        @property
        def content(self) -> bytes:
            raise AssertionError("response must not be buffered")

        def raise_for_status(self) -> None:
            return None

        def iter_bytes(self, *, chunk_size: int):
            nonlocal chunks_read
            assert chunk_size == 64 * 1024
            for _ in range(100):
                chunks_read += 1
                yield b"x" * chunk_size

        def close(self) -> None:
            return None

    class Client:
        def __init__(self, **_kwargs) -> None:
            return None

        def __enter__(self):
            return self

        def __exit__(self, *_args) -> None:
            return None

        def build_request(self, *_args, **_kwargs) -> object:
            return object()

        def send(self, _request: object, *, stream: bool) -> Response:
            assert stream is True
            return Response()

    monkeypatch.setattr(collector.httpx, "Client", Client)

    with pytest.raises(ValueError, match="exceeds size limit"):
        collector._fetch_receipt_key(  # noqa: SLF001 - transport contract
            collector.ReceiptKeyTarget("api.example", "192.0.2.10"),
            verify_tls=True,
        )
    assert chunks_read == 33


@pytest.mark.parametrize(
    "payload",
    [
        _gcp_payload(_jwk(), kid="wrong-kid"),
        _gcp_payload(_jwk(), include_commitment=False),
    ],
    ids=["bad-kid", "commitment-absent"],
)
def test_collector_rejects_bad_key_material(
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, object],
) -> None:
    _one_target(monkeypatch)
    monkeypatch.setattr(collector, "_fetch_receipt_key", lambda *_args, **_kwargs: payload)
    monkeypatch.setattr(
        collector, "verify_gcp_attestation_chain", lambda _att, **_kwargs: None
    )
    store = InMemoryStore()

    result = collector.collect_receipt_keys(
        Settings(environment="test", api_base_url="https://api.example/v1"),
        store=store,
    )

    assert result["errors"] == 1
    assert store.list_receipt_keys() == []


@pytest.mark.parametrize("payload", [_aws_payload(_jwk()), _azure_payload(_jwk())])
def test_unverifiable_chain_kind_is_logged_as_unverified(
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, object],
) -> None:
    _one_target(monkeypatch)
    monkeypatch.setattr(collector, "_fetch_receipt_key", lambda *_args, **_kwargs: payload)
    store = InMemoryStore()

    result = collector.collect_receipt_keys(
        Settings(environment="test", api_base_url="https://api.example/v1"),
        store=store,
    )

    assert result["appended"] == 1
    assert store.list_receipt_keys()[0].verified is False


def test_failed_gcp_chain_is_not_appended(monkeypatch: pytest.MonkeyPatch) -> None:
    _one_target(monkeypatch)
    payload = _gcp_payload(_jwk())
    monkeypatch.setattr(collector, "_fetch_receipt_key", lambda *_args, **_kwargs: payload)

    def reject(_att: str) -> None:
        raise ValueError("bad issuer signature")

    monkeypatch.setattr(collector, "verify_gcp_attestation_chain", reject)
    store = InMemoryStore()

    result = collector.collect_receipt_keys(
        Settings(environment="test", api_base_url="https://api.example/v1"),
        store=store,
    )

    assert result["errors"] == 1
    assert store.list_receipt_keys() == []


def test_gcp_chain_verifier_checks_signature_validity_and_debug_state() -> None:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = 1_777_000_000
    claims: dict[str, object] = {
        "iss": GCP_ISSUER,
        "aud": GCP_AUDIENCE,
        "iat": now - 10,
        "nbf": now - 10,
        "exp": now + 60,
        "dbgstat": "disabled-since-boot",
    }
    token, jwks = _signed_gcp_jwt(private_key, claims)
    verify_gcp_attestation_chain(token, now=now, jwks=jwks)

    debug_token, _ = _signed_gcp_jwt(private_key, {**claims, "dbgstat": "enabled"})
    with pytest.raises(ValueError, match="debug status is enabled"):
        verify_gcp_attestation_chain(debug_token, now=now, jwks=jwks)

    expired_token, _ = _signed_gcp_jwt(private_key, {**claims, "exp": now - 301})
    with pytest.raises(ValueError, match="expired"):
        verify_gcp_attestation_chain(expired_token, now=now, jwks=jwks)


def test_good_key_appends_once_and_reobservation_only_advances_last_seen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _one_target(monkeypatch)
    payload = _gcp_payload(_jwk())
    monkeypatch.setattr(collector, "_fetch_receipt_key", lambda *_args, **_kwargs: payload)
    monkeypatch.setattr(
        collector, "verify_gcp_attestation_chain", lambda _att, **_kwargs: None
    )
    seen = iter(["2026-08-26T00:00:00Z", "2026-08-26T00:05:00Z"])
    monkeypatch.setattr(collector, "iso_now", lambda: next(seen))
    store = InMemoryStore()
    settings = Settings(environment="test", api_base_url="https://api.example/v1")

    first = collector.collect_receipt_keys(settings, store=store)
    second = collector.collect_receipt_keys(settings, store=store)

    assert first["appended"] == 1
    assert second["appended"] == 0
    assert second["refreshed"] == 1
    assert len(store.list_receipt_keys()) == 1
    row = store.list_receipt_keys()[0]
    assert row.first_seen == "2026-08-26T00:00:00Z"
    assert row.last_seen == "2026-08-26T00:05:00Z"
    assert row.verified is True


def test_attestation_hash_uses_raw_decoded_document_bytes() -> None:
    raw_document = b"known raw attestation bytes\x00\xff"
    encoded_document = b64url_encode(raw_document)

    assert receipt_attestation_sha256(encoded_document, "aws-nitro-cose") == b64url_encode(
        hashlib.sha256(raw_document).digest()
    )
    assert receipt_attestation_sha256(encoded_document, "aws-nitro-cose") != b64url_encode(
        hashlib.sha256(encoded_document.encode()).digest()
    )


def test_collector_observes_current_and_every_history_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _one_target(monkeypatch)
    jwk = _jwk()
    current = _gcp_payload(jwk, marker="current")
    history = [_gcp_payload(jwk, marker=f"history-{index}") for index in range(3)]
    current["att_history"] = [
        {
            "att": _att(item),
            "att_kind": item["att_kind"],
            "att_sha256": receipt_attestation_sha256(
                _att(item), str(item["att_kind"])
            ),
        }
        for item in history
    ]
    monkeypatch.setattr(collector, "_fetch_receipt_key", lambda *_args, **_kwargs: current)
    monkeypatch.setattr(
        collector, "verify_gcp_attestation_chain", lambda _att, **_kwargs: None
    )
    store = InMemoryStore()

    result = collector.collect_receipt_keys(
        Settings(environment="test", api_base_url="https://api.example/v1"),
        store=store,
    )

    assert result["appended"] == 4
    assert result["errors"] == 0
    assert len(store.list_receipt_keys(kid=_kid(jwk))) == 4


def test_collector_processes_at_most_64_history_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _one_target(monkeypatch)
    jwk = _jwk()
    current = _gcp_payload(jwk, marker="current")
    history = [_gcp_payload(jwk, marker=f"history-{index}") for index in range(65)]
    current["att_history"] = [
        {
            "att": _att(item),
            "att_kind": item["att_kind"],
            "att_sha256": receipt_attestation_sha256(
                _att(item), str(item["att_kind"])
            ),
        }
        for item in history
    ]
    monkeypatch.setattr(collector, "_fetch_receipt_key", lambda *_args, **_kwargs: current)
    monkeypatch.setattr(
        collector, "verify_gcp_attestation_chain", lambda _att, **_kwargs: None
    )
    store = InMemoryStore()

    result = collector.collect_receipt_keys(
        Settings(environment="test", api_base_url="https://api.example/v1"),
        store=store,
    )

    assert result["appended"] == 65
    assert result["skipped"] == 1
    assert len(store.list_receipt_keys(kid=_kid(jwk))) == 65


def test_history_never_refreshes_over_the_current_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _one_target(monkeypatch)
    jwk = _jwk()
    current = _gcp_payload(jwk, marker="current")
    history = _gcp_payload(jwk, marker="history")
    current["att_history"] = [
        {
            "att": _att(history),
            "att_kind": history["att_kind"],
            "att_sha256": receipt_attestation_sha256(
                _att(history), str(history["att_kind"])
            ),
        }
    ]
    monkeypatch.setattr(collector, "_fetch_receipt_key", lambda *_args, **_kwargs: current)
    monkeypatch.setattr(
        collector, "verify_gcp_attestation_chain", lambda _att, **_kwargs: None
    )
    times = iter(["2026-08-26T00:00:10Z", "2026-08-26T00:05:00Z"])
    monkeypatch.setattr(collector, "iso_now", lambda: next(times))
    store = InMemoryStore()
    settings = Settings(environment="test", api_base_url="https://api.example/v1")

    collector.collect_receipt_keys(settings, store=store)
    collector.collect_receipt_keys(settings, store=store)

    rows = store.list_receipt_keys(kid=_kid(jwk))
    current_row = next(row for row in rows if row.att == _att(current))
    history_row = next(row for row in rows if row.att == _att(history))
    assert current_row.last_seen == "2026-08-26T00:05:00Z"
    assert history_row.last_seen == "2026-08-26T00:00:09Z"
    assert rows[0] == current_row


def test_six_thousand_historical_refreshes_are_no_writes_and_keep_current_first() -> None:
    jwk = _jwk()
    kid = _kid(jwk)
    history_payload = _gcp_payload(jwk, marker="history")
    current_payload = _gcp_payload(jwk, marker="current")
    history = ReceiptKey(
        kid=kid,
        jwk=jwk,
        att=_att(history_payload),
        att_kind="gcp-cs-jwt",
        plane="api.example",
        first_seen="2026-08-26T00:00:00Z",
        last_seen="2026-08-26T00:00:00Z",
        verified=True,
    )
    current = ReceiptKey(
        kid=kid,
        jwk=jwk,
        att=_att(current_payload),
        att_kind="gcp-cs-jwt",
        plane="api.example",
        first_seen="2026-08-26T00:00:01Z",
        last_seen="2026-08-26T00:00:01Z",
        verified=True,
    )
    store = InMemoryStore()
    assert store.observe_receipt_key(history, refresh_last_seen=False) == "appended"
    assert store.observe_receipt_key(current) == "appended"

    outcomes = {
        store.observe_receipt_key(
            dataclasses.replace(history, last_seen=f"2099-01-01T00:{index // 60:02d}:{index % 60:02d}Z"),
            refresh_last_seen=False,
        )
        for index in range(6_000)
    }

    assert outcomes == {"unchanged"}
    assert store.list_receipt_keys(kid=kid)[0].att == current.att


def test_collector_accepts_an_expired_but_authentic_history_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _one_target(monkeypatch)
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = _jwk()
    now = 1_777_000_000
    common_claims: dict[str, object] = {
        "iss": GCP_ISSUER,
        "aud": GCP_AUDIENCE,
        "iat": now - 600,
        "nbf": now - 600,
        "dbgstat": "disabled-since-boot",
        "eat_nonce": _gcp_nonces(jwk),
    }
    current_att, jwks = _signed_gcp_jwt(
        private_key, {**common_claims, "exp": now + 60}
    )
    historical_att, _ = _signed_gcp_jwt(
        private_key, {**common_claims, "exp": now - 301}
    )
    payload: dict[str, object] = {
        "kid": _kid(jwk),
        "jwk": jwk,
        "att": current_att,
        "att_kind": "gcp-cs-jwt",
        "att_history": [
            {
                "att": historical_att,
                "att_kind": "gcp-cs-jwt",
                "att_sha256": receipt_attestation_sha256(
                    historical_att, "gcp-cs-jwt"
                ),
            }
        ],
    }

    def verify(att: str, *, allow_expired: bool = False) -> None:
        verify_gcp_attestation_chain(
            att,
            now=now,
            jwks=jwks,
            allow_expired=allow_expired,
        )

    monkeypatch.setattr(collector, "_fetch_receipt_key", lambda *_args, **_kwargs: payload)
    monkeypatch.setattr(collector, "verify_gcp_attestation_chain", verify)
    store = InMemoryStore()

    result = collector.collect_receipt_keys(
        Settings(environment="test", api_base_url="https://api.example/v1"),
        store=store,
    )

    assert result["appended"] == 2
    assert result["errors"] == 0
    rows = store.list_receipt_keys(kid=_kid(jwk))
    assert len(rows) == 2
    assert all(row.verified for row in rows)


def test_collector_skips_one_bad_history_document_without_losing_current(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _one_target(monkeypatch)
    jwk = _jwk()
    current = _gcp_payload(jwk, marker="current")
    bad = _gcp_payload(_jwk(b"different-key"), marker="bad-history")
    current["att_history"] = [
        {
            "att": _att(bad),
            "att_kind": bad["att_kind"],
            "att_sha256": receipt_attestation_sha256(_att(bad), str(bad["att_kind"])),
        }
    ]
    monkeypatch.setattr(collector, "_fetch_receipt_key", lambda *_args, **_kwargs: current)
    monkeypatch.setattr(
        collector, "verify_gcp_attestation_chain", lambda _att, **_kwargs: None
    )
    store = InMemoryStore()

    with caplog.at_level(logging.WARNING, logger=collector.__name__):
        result = collector.collect_receipt_keys(
            Settings(environment="test", api_base_url="https://api.example/v1"),
            store=store,
        )

    assert result["appended"] == 1
    assert result["skipped"] == 1
    assert result["errors"] == 0
    assert len(store.list_receipt_keys(kid=_kid(jwk))) == 1
    assert "receipt_key_history_skipped" in caplog.text


def test_history_store_failure_is_counted_as_a_target_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _one_target(monkeypatch)
    jwk = _jwk()
    current = _gcp_payload(jwk, marker="current")
    history = _gcp_payload(jwk, marker="history")
    current["att_history"] = [
        {
            "att": _att(history),
            "att_kind": history["att_kind"],
            "att_sha256": receipt_attestation_sha256(
                _att(history), str(history["att_kind"])
            ),
        }
    ]
    monkeypatch.setattr(collector, "_fetch_receipt_key", lambda *_args, **_kwargs: current)
    monkeypatch.setattr(
        collector, "verify_gcp_attestation_chain", lambda _att, **_kwargs: None
    )

    class StoreFailsOnHistory(InMemoryStore):
        observations = 0

        def observe_receipt_key(
            self,
            record: ReceiptKey,
            *,
            refresh_last_seen: bool = True,
        ):
            self.observations += 1
            if self.observations > 1:
                raise RuntimeError("database unavailable")
            return super().observe_receipt_key(
                record, refresh_last_seen=refresh_last_seen
            )

    store = StoreFailsOnHistory()

    result = collector.collect_receipt_keys(
        Settings(environment="test", api_base_url="https://api.example/v1"),
        store=store,
    )

    assert result["appended"] == 1
    assert result["skipped"] == 0
    assert result["errors"] == 1
    assert len(store.list_receipt_keys()) == 1


def test_collector_without_att_history_remains_compatible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _one_target(monkeypatch)
    payload = _gcp_payload(_jwk(), marker="legacy-enclave")
    monkeypatch.setattr(collector, "_fetch_receipt_key", lambda *_args, **_kwargs: payload)
    monkeypatch.setattr(collector, "verify_gcp_attestation_chain", lambda _att: None)
    store = InMemoryStore()

    result = collector.collect_receipt_keys(
        Settings(environment="test", api_base_url="https://api.example/v1"),
        store=store,
    )

    assert result["appended"] == 1
    assert result["errors"] == 0
    assert len(store.list_receipt_keys()) == 1


def test_legacy_row_is_served_with_lazy_attestation_hash() -> None:
    jwk = _jwk()
    att = _att(_gcp_payload(jwk, marker="legacy"))
    legacy = ReceiptKey(
        kid=_kid(jwk),
        jwk=jwk,
        att=att,
        att_kind="gcp-cs-jwt",
        plane="api.example",
        first_seen="2026-08-26T00:00:00Z",
        last_seen="2026-08-26T00:05:00Z",
    )
    store = InMemoryStore()
    store.receipt_keys[legacy.kid] = legacy

    row = store.list_receipt_keys()[0]

    assert row.att_sha256 == receipt_attestation_sha256(att, legacy.att_kind)


def test_durable_receipt_key_reads_filter_and_limit_in_the_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbidden(*_args, **_kwargs) -> None:
        pytest.fail("unbounded entity scan")

    pg_calls: list[tuple[str, tuple[object, ...]]] = []

    class PgCursor:
        def fetchall(self) -> list[tuple[object]]:
            return []

    class PgConn:
        def execute(self, query: str, params: tuple[object, ...]) -> PgCursor:
            pg_calls.append((query, params))
            return PgCursor()

    pg = PostgresStore.__new__(PostgresStore)
    pg._run_transaction = lambda operation: operation(PgConn())  # type: ignore[method-assign]
    monkeypatch.setattr(pg, "_list_entities", forbidden)

    after = ("after-kid", "after-hash")
    assert pg.list_receipt_keys(kid="missing-kid", after=after, limit=7) == []
    assert "WITH versioned AS" in pg_calls[0][0]
    assert "WHERE kid = %s AND kid IS NOT NULL" in pg_calls[0][0]
    assert "att_sha256 IS NOT NULL AND kind = %s" in pg_calls[0][0]
    assert "(kid > %s OR (kid = %s AND att_sha256 > %s))" in pg_calls[0][0]
    assert "ORDER BY kid, att_sha256" in pg_calls[0][0]
    assert "LIMIT %s" in pg_calls[0][0]
    assert "legacy AS" in pg_calls[0][0]
    assert "kind = %s AND id = %s" in pg_calls[0][0]
    assert "kid IS NULL OR att_sha256 IS NULL" in pg_calls[0][0]
    assert "UNION ALL" in pg_calls[0][0]
    assert pg_calls[0][1] == (
        "missing-kid",
        "receipt_key",
        after[0],
        after[0],
        after[1],
        7,
        "receipt_key",
        "missing-kid",
        7,
    )
    assert pg.list_receipt_keys(after=after, limit=7, phase="v") == []
    assert "WHERE kid IS NOT NULL AND att_sha256 IS NOT NULL" in pg_calls[1][0]
    assert "(kid > %s OR (kid = %s AND att_sha256 > %s))" in pg_calls[1][0]
    assert "legacy" not in pg_calls[1][0]
    assert pg_calls[1][1] == ("receipt_key", after[0], after[0], after[1], 7)
    assert pg.list_receipt_keys(legacy_after=after[0], limit=7, phase="l") == []
    assert "AND id > %s" in pg_calls[2][0]
    assert "ORDER BY id LIMIT %s" in pg_calls[2][0]
    assert pg_calls[2][1] == ("receipt_key", after[0], 7)

    spanner_calls: list[tuple[str, dict[str, object]]] = []

    class Snapshot:
        def execute_sql(self, query: str, *, params, param_types) -> list[tuple[object]]:
            del param_types
            spanner_calls.append((query, params))
            return []

    class Database:
        @contextmanager
        def snapshot(self):
            yield Snapshot()

    spanner = SpannerStore.__new__(SpannerStore)
    spanner._database = Database()
    spanner._param_types = SimpleNamespace(STRING="STRING", INT64="INT64")
    monkeypatch.setattr(spanner, "_list_entities", forbidden)

    assert spanner.list_receipt_keys(kid="missing-kid", after=after, limit=7) == []
    assert (
        "tr_entities@{FORCE_INDEX=tr_receipt_key_versions}" in spanner_calls[0][0]
    )
    assert "kid=@kid AND kid IS NOT NULL AND att_sha256 IS NOT NULL" in spanner_calls[0][0]
    assert (
        "kid>@after_kid OR (kid=@after_kid AND att_sha256>@after_att_sha256)"
        in spanner_calls[0][0]
    )
    assert "ORDER BY kid, att_sha256" in spanner_calls[0][0]
    assert "LIMIT @limit" in spanner_calls[0][0]
    assert "legacy AS" in spanner_calls[0][0]
    assert "kind=@kind AND id=@kid" in spanner_calls[0][0]
    assert "kid IS NULL OR att_sha256 IS NULL" in spanner_calls[0][0]
    assert "UNION ALL" in spanner_calls[0][0]
    assert spanner_calls[0][1] == {
        "kind": "receipt_key",
        "kid": "missing-kid",
        "limit": 7,
        "after_kid": "after-kid",
        "after_att_sha256": "after-hash",
    }
    assert spanner.list_receipt_keys(after=after, limit=7, phase="v") == []
    assert "WHERE kid IS NOT NULL AND att_sha256 IS NOT NULL" in spanner_calls[1][0]
    assert "legacy" not in spanner_calls[1][0]
    assert spanner_calls[1][1] == {
        "kind": "receipt_key",
        "limit": 7,
        "after_kid": "after-kid",
        "after_att_sha256": "after-hash",
    }
    assert (
        spanner.list_receipt_keys(legacy_after=after[0], limit=7, phase="l") == []
    )
    assert "AND id>@legacy_after" in spanner_calls[2][0]
    assert "ORDER BY id LIMIT @limit" in spanner_calls[2][0]
    assert spanner_calls[2][1] == {
        "kind": "receipt_key",
        "limit": 7,
        "legacy_after": "after-kid",
    }


def test_durable_receipt_key_reads_union_legacy_and_versioned_rows() -> None:
    legacy_jwk = _jwk(b"legacy-durable-reader")
    legacy = ReceiptKey(
        kid=_kid(legacy_jwk),
        jwk=legacy_jwk,
        att="legacy-attestation",
        att_kind="gcp-cs-jwt",
        plane="api.example",
        first_seen="2026-08-26T00:00:00Z",
        last_seen="2026-08-26T00:01:00Z",
    )
    current = dataclasses.replace(
        legacy,
        att="versioned-attestation",
        att_sha256=receipt_attestation_sha256(
            "versioned-attestation", "gcp-cs-jwt"
        ),
    )
    raw_rows = [
        (json.dumps(dataclasses.asdict(current)),),
        (json.dumps(dataclasses.asdict(legacy)),),
    ]

    class PgCursor:
        def fetchall(self) -> list[tuple[str]]:
            return raw_rows

    class PgConn:
        def execute(self, query: str, params: tuple[object, ...]) -> PgCursor:
            assert "UNION ALL" in query
            del params
            return PgCursor()

    pg = PostgresStore.__new__(PostgresStore)
    pg._run_transaction = lambda operation: operation(PgConn())  # type: ignore[method-assign]

    class Snapshot:
        def execute_sql(self, query: str, *, params, param_types) -> list[tuple[str]]:
            assert "UNION ALL" in query
            del params, param_types
            return raw_rows

    class Database:
        @contextmanager
        def snapshot(self):
            yield Snapshot()

    spanner = SpannerStore.__new__(SpannerStore)
    spanner._database = Database()
    spanner._param_types = SimpleNamespace(STRING="STRING", INT64="INT64")

    legacy_expected = dataclasses.replace(
        legacy,
        att_sha256=receipt_attestation_sha256(legacy.att, legacy.att_kind),
    )
    expected = sorted(
        [legacy_expected, current],
        key=lambda row: (row.kid, row.att_sha256),
    )
    for store in (pg, spanner):
        assert store.list_receipt_keys() == expected
        assert store.list_receipt_keys(kid=legacy.kid) == expected


def _two_phase_rows() -> tuple[list[tuple[str, ReceiptKey]], list[ReceiptKey]]:
    legacy: list[tuple[str, ReceiptKey]] = []
    for index in range(6):
        kid = b64url_encode(index.to_bytes(32, "big"))
        legacy.append(
            (
                kid,
                ReceiptKey(
                    kid=kid,
                    jwk=_jwk(f"k{index:02d}".encode()),
                    att=f"legacy-k{index:02d}",
                    att_kind="gcp-cs-jwt",
                    plane="api.example",
                    first_seen="2026-08-26T00:00:00Z",
                    last_seen="2026-08-26T00:01:00Z",
                ),
            )
        )
    versioned_kid = b64url_encode((6).to_bytes(32, "big"))
    versioned_att = "versioned-k06"
    versioned = [
        ReceiptKey(
            kid=versioned_kid,
            jwk=_jwk(b"k06"),
            att=versioned_att,
            att_kind="gcp-cs-jwt",
            plane="api.example",
            first_seen="2026-08-26T00:00:00Z",
            last_seen="2026-08-26T00:01:00Z",
            att_sha256=receipt_attestation_sha256(versioned_att, "gcp-cs-jwt"),
        )
    ]
    return legacy, versioned


def _two_phase_store(backend: str):
    legacy, versioned = _two_phase_rows()
    if backend == "memory":
        store = InMemoryStore()
        store.receipt_keys = {
            **{entity_id: row for entity_id, row in legacy},
            **{
                f"{row.kid}#{row.att_sha256}": row
                for row in versioned
            },
        }
        return store

    def selected_rows(query: str, params: object) -> list[tuple[str]]:
        if "tr_receipt_key_versions" in query or (
            # "kid > %s" contains the substring "id >", so key the legacy
            # phase off its ORDER BY instead.
            "att_sha256 IS NOT NULL" in query and "ORDER BY id" not in query
        ):
            if isinstance(params, dict):
                after = (str(params["after_kid"]), str(params["after_att_sha256"]))
                limit = int(params["limit"])
            else:
                # Postgres feeds the expanded, portable predicate:
                # (kind, kid, kid, att_sha256, limit)
                values = cast(tuple[object, ...], params)
                after = (str(values[1]), str(values[3]))
                limit = int(values[4])
            rows = [row for row in versioned if (row.kid, row.att_sha256) > after]
        else:
            if isinstance(params, dict):
                after_id = str(params["legacy_after"])
                limit = int(params["limit"])
                inclusive = "id>=@legacy_after" in query
            else:
                values = cast(tuple[object, ...], params)
                after_id = str(values[1])
                limit = int(values[2])
                inclusive = "id >= %s" in query
            rows = [
                row
                for entity_id, row in legacy
                if (entity_id >= after_id if inclusive else entity_id > after_id)
            ]
        return [(json.dumps(dataclasses.asdict(row)),) for row in rows[:limit]]

    if backend == "postgres":
        class PgCursor:
            def __init__(self, rows: list[tuple[str]]) -> None:
                self._rows = rows

            def fetchall(self) -> list[tuple[str]]:
                return self._rows

        class PgConn:
            def execute(self, query: str, params: tuple[object, ...]) -> PgCursor:
                return PgCursor(selected_rows(query, params))

        store = PostgresStore.__new__(PostgresStore)
        store._run_transaction = lambda operation: operation(PgConn())  # type: ignore[method-assign]
        return store

    class Snapshot:
        def execute_sql(self, query: str, *, params, param_types) -> list[tuple[str]]:
            del param_types
            return selected_rows(query, params)

    class Database:
        @contextmanager
        def snapshot(self):
            yield Snapshot()

    store = SpannerStore.__new__(SpannerStore)
    store._database = Database()
    store._param_types = SimpleNamespace(STRING="STRING", INT64="INT64")
    return store


@pytest.mark.parametrize("backend", ["memory", "postgres", "spanner"])
def test_two_phase_pages_visit_legacy_rows_once_after_versioned(backend: str) -> None:
    legacy, versioned = _two_phase_rows()
    configure_store(_two_phase_store(backend))
    cursor = None
    seen: list[str] = []
    page_cursors: list[str] = []
    while True:
        rows, cursors = public_routes._unfiltered_receipt_key_page(  # noqa: SLF001
            limit=3,
            after=cursor,
        )
        seen.extend(row.kid for row in rows)
        if len(rows) < 3:
            break
        page_cursors.append(cursors[-1])
        cursor = public_routes._parse_unfiltered_receipt_key_cursor(  # noqa: SLF001
            cursors[-1]
        )
        assert cursor is not None

    assert seen == [versioned[0].kid, *(entity_id for entity_id, _ in legacy)]
    assert len(seen) == len(set(seen)) == 7
    assert page_cursors[0] == f"l.{legacy[1][0]}"


@pytest.mark.parametrize("backend", ["memory", "postgres", "spanner"])
def test_legacy_phase_cursor_is_strict_on_every_store(backend: str) -> None:
    legacy, _ = _two_phase_rows()
    configure_store(_two_phase_store(backend))
    cursor = public_routes._UnfilteredReceiptKeyCursor("l", legacy[2][0])  # noqa: SLF001

    rows, _ = public_routes._unfiltered_receipt_key_page(  # noqa: SLF001
        limit=3,
        after=cursor,
    )

    assert [row.kid for row in rows] == [entity_id for entity_id, _ in legacy[3:6]]


def test_public_routes_list_versions_with_hash_and_filter_by_kid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    jwk = _jwk()
    other_jwk = _jwk(b"other-key")
    records = [
        ReceiptKey(
            kid=_kid(jwk),
            jwk={**jwk, "d": "private-material-must-not-escape"},
            att=_att(_gcp_payload(jwk, marker="newest")),
            att_kind="gcp-cs-jwt",
            plane="api.example",
            first_seen="2026-08-26T00:05:00Z",
            last_seen="2026-08-26T00:10:00Z",
            verified=True,
        ),
        ReceiptKey(
            kid=_kid(jwk),
            jwk=jwk,
            att=_att(_gcp_payload(jwk, marker="older")),
            att_kind="gcp-cs-jwt",
            plane="api.example",
            first_seen="2026-08-26T00:00:00Z",
            last_seen="2026-08-26T00:05:00Z",
            verified=True,
        ),
        ReceiptKey(
            kid=_kid(other_jwk),
            jwk=other_jwk,
            att=_att(_gcp_payload(other_jwk, marker="other")),
            att_kind="gcp-cs-jwt",
            plane="api.example",
            first_seen="2026-08-26T00:00:00Z",
            last_seen="2026-08-26T00:01:00Z",
            verified=True,
        ),
    ]
    store = InMemoryStore()
    configure_store(store)

    def list_records(
        _self, *, limit: int, kid: str | None = None, phase: str | None = None, **_kwargs
    ):
        if phase == "l":
            return []
        selected = [record for record in records if kid is None or record.kid == kid]
        return selected[:limit]

    monkeypatch.setattr(InMemoryStore, "list_receipt_keys", list_records)
    client = TestClient(
        create_app(
            Settings(environment="test"),
            configure_store_arg=False,
            init_observability=False,
        )
    )

    well_known = client.get("/.well-known/inference-receipt-keys")
    mirror = client.get("/trust/receipt-keys.json")

    assert well_known.status_code == 200
    assert mirror.status_code == 200
    payload = well_known.json()
    assert payload["spec"] == "inference-receipt/1"
    assert payload["degraded"] is False
    assert payload["keys"] == mirror.json()["keys"]
    assert len(payload["keys"]) == 3
    assert set(payload["keys"][0]) == {
        "kid",
        "jwk",
        "att",
        "att_kind",
        "att_sha256",
        "plane",
        "first_seen",
        "last_seen",
        "revoked",
        "verified",
    }
    assert payload["keys"][0]["jwk"] == jwk
    assert payload["keys"][0]["att_sha256"] == receipt_attestation_sha256(
        str(records[0].att), records[0].att_kind
    )
    assert len({(item["kid"], item["att_sha256"]) for item in payload["keys"]}) == len(
        payload["keys"]
    )
    assert "s-maxage=300" in well_known.headers["cache-control"]
    assert "s-maxage=3600" not in well_known.headers["cache-control"]
    assert well_known.headers["etag"].startswith('W/"')

    revalidated = client.get(
        "/.well-known/inference-receipt-keys",
        headers={"if-none-match": well_known.headers["etag"]},
    )
    assert revalidated.status_code == 304
    assert revalidated.headers["etag"] == well_known.headers["etag"]

    filtered = client.get("/trust/receipt-keys.json", params={"kid": _kid(jwk)})
    assert filtered.status_code == 200
    assert len(filtered.json()["keys"]) == 2
    assert {item["kid"] for item in filtered.json()["keys"]} == {_kid(jwk)}
    assert [item["att_sha256"] for item in filtered.json()["keys"]] == [
        receipt_attestation_sha256(str(record.att), record.att_kind)
        for record in records[:2]
    ]

    def unavailable(_self, *, limit: int, kid: str | None = None):
        raise RuntimeError(f"storage unavailable at limit {limit}")

    monkeypatch.setattr(InMemoryStore, "list_receipt_keys", unavailable)
    degraded = client.get("/.well-known/inference-receipt-keys")
    assert degraded.status_code == 200
    assert degraded.json()["degraded"] is True
    assert degraded.json()["keys"] == payload["keys"]


def _public_records(count: int, *, attestation_bytes: int = 0) -> list[ReceiptKey]:
    records = []
    for index in range(count):
        jwk = _jwk(f"public-page-{index}".encode())
        att = f"att-{index}-" + ("x" * attestation_bytes)
        records.append(
            ReceiptKey(
                kid=_kid(jwk),
                jwk=jwk,
                att=att,
                att_kind="gcp-cs-jwt",
                plane="api.example",
                first_seen=f"2026-08-26T00:00:00.{index:05d}Z",
                last_seen=f"2026-08-26T00:00:00.{index:05d}Z",
                verified=True,
            )
        )
    return records


def test_unfiltered_receipt_key_pages_walk_5001_keys_once_despite_refreshes() -> None:
    records = _public_records(5_001)
    store = InMemoryStore()
    store.receipt_keys = {f"raw-{index}": record for index, record in enumerate(records)}
    configure_store(store)
    client = TestClient(
        create_app(
            Settings(environment="test"),
            configure_store_arg=False,
            init_observability=False,
        )
    )
    cursor: str | None = None
    seen: list[tuple[str, str]] = []
    refreshed = False
    while True:
        params = {} if cursor is None else {"cursor": cursor}
        response = client.get("/.well-known/inference-receipt-keys", params=params)
        assert response.status_code == 200
        assert len(response.content) <= 1024 * 1024
        payload = response.json()
        assert payload["page_size"] == 250
        assert len(payload["keys"]) <= payload["page_size"]
        seen.extend((item["kid"], item["att_sha256"]) for item in payload["keys"])
        cursor = payload["next_cursor"]
        if cursor is not None and not refreshed:
            # Change the mutable field that used to control pagination on both
            # sides of the cursor. Immutable tuple order must make this inert.
            store.receipt_keys = {
                entity_id: dataclasses.replace(
                    record,
                    last_seen=f"2099-01-01T00:00:00.{index:05d}Z",
                )
                for index, (entity_id, record) in enumerate(
                    reversed(list(store.receipt_keys.items()))
                )
            }
            refreshed = True
        if cursor is None:
            break

    expected = sorted(
        (record.kid, receipt_attestation_sha256(record.att, record.att_kind))
        for record in records
    )
    assert len(seen) == 5_001
    assert len(set(seen)) == 5_001
    assert seen == expected


def test_unfiltered_five_thousand_key_response_obeys_byte_ceiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = _public_records(5_000, attestation_bytes=8 * 1024)
    configure_store(InMemoryStore())

    def list_records(
        _self, *, limit: int, kid: str | None = None, phase: str | None = None, **_kwargs
    ):
        assert kid is None
        if phase == "l":
            return []
        return records[:limit]

    monkeypatch.setattr(InMemoryStore, "list_receipt_keys", list_records)
    client = TestClient(
        create_app(
            Settings(environment="test"),
            configure_store_arg=False,
            init_observability=False,
        )
    )

    response = client.get("/trust/receipt-keys.json")

    assert response.status_code == 200
    assert len(response.content) <= 1024 * 1024
    assert len(response.json()["keys"]) < 250
    assert response.json()["next_cursor"] is not None


def test_degraded_receipt_key_cache_only_serves_requests_without_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = _public_records(251)
    configure_store(InMemoryStore())

    def list_records(
        _self,
        *,
        limit: int,
        kid: str | None = None,
        after: tuple[str, str] | None = None,
        phase: str | None = None,
        **_kwargs,
    ):
        assert kid is None
        if phase == "l":
            return []
        return records[:limit] if after is None else records[limit:]

    monkeypatch.setattr(InMemoryStore, "list_receipt_keys", list_records)
    client = TestClient(
        create_app(
            Settings(environment="test"),
            configure_store_arg=False,
            init_observability=False,
        )
    )
    first = client.get("/trust/receipt-keys.json")
    cursor = first.json()["next_cursor"]
    assert first.status_code == 200
    assert cursor is not None
    second = client.get("/trust/receipt-keys.json", params={"cursor": cursor})
    assert second.status_code == 200
    assert len(second.json()["keys"]) == 1

    def unavailable(_self, **_kwargs):
        raise RuntimeError("storage unavailable")

    monkeypatch.setattr(InMemoryStore, "list_receipt_keys", unavailable)
    degraded_first = client.get("/trust/receipt-keys.json")
    assert degraded_first.status_code == 200
    assert degraded_first.headers["x-trustedrouter-key-log-status"] == "degraded"
    assert degraded_first.json()["degraded"] is True
    assert degraded_first.json()["keys"] == first.json()["keys"]

    degraded_later = client.get(
        "/trust/receipt-keys.json",
        params={"cursor": cursor},
    )
    assert degraded_later.status_code == 503
    assert degraded_later.headers["x-trustedrouter-key-log-status"] == "degraded"


def test_public_route_rejects_noncanonical_kids_before_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = InMemoryStore()
    configure_store(store)
    calls = 0

    def list_records(_self, *, limit: int, kid: str | None = None):
        nonlocal calls
        del limit, kid
        calls += 1
        return []

    monkeypatch.setattr(InMemoryStore, "list_receipt_keys", list_records)
    client = TestClient(
        create_app(
            Settings(environment="test"),
            configure_store_arg=False,
            init_observability=False,
        )
    )

    for malformed in ("short", f"{_kid(_jwk())}=", "!" * 43):
        response = client.get("/trust/receipt-keys.json", params={"kid": malformed})
        assert response.status_code == 400
    assert calls == 0


def test_malformed_or_kid_mismatched_cursor_is_rejected_before_the_store(monkeypatch) -> None:
    """Both immutable cursor components are canonical and match a kid filter."""
    store = InMemoryStore()
    configure_store(store)
    calls = 0

    def list_records(_self, *, limit: int, kid: str | None = None, **_kw):
        nonlocal calls
        del limit, kid
        calls += 1
        return []

    monkeypatch.setattr(InMemoryStore, "list_receipt_keys", list_records)
    client = TestClient(
        create_app(
            Settings(environment="test"),
            configure_store_arg=False,
            init_observability=False,
        )
    )

    for malformed in ("short", f"{_kid(_jwk())}=", "!" * 43):
        response = client.get("/trust/receipt-keys.json", params={"cursor": malformed})
        assert response.status_code == 400, malformed
    response = client.get(
        "/trust/receipt-keys.json",
        params={"cursor": "l.not-a-canonical-kid"},
    )
    assert response.status_code == 400
    good_part = _kid(_jwk())
    good = f"{good_part}.{good_part}"
    response = client.get(
        "/trust/receipt-keys.json",
        params={"cursor": good, "kid": _kid(_jwk(b"other"))},
    )
    assert response.status_code == 400
    assert calls == 0


def test_filtered_versions_obey_byte_ceiling_and_are_all_cursor_reachable() -> None:
    jwk = _jwk(b"many-large-versions")
    kid = _kid(jwk)
    records = [
        ReceiptKey(
            kid=kid,
            jwk=jwk,
            att=f"att-{index}-" + ("x" * (20 * 1024)),
            att_kind="gcp-cs-jwt",
            plane="api.example",
            first_seen=f"2026-08-26T00:00:00.{index:05d}Z",
            last_seen=f"2026-08-26T00:00:00.{index:05d}Z",
            verified=True,
        )
        for index in range(64)
    ]
    store = InMemoryStore()
    store.receipt_keys = {f"raw-{index}": record for index, record in enumerate(records)}
    configure_store(store)
    client = TestClient(
        create_app(
            Settings(environment="test"),
            configure_store_arg=False,
            init_observability=False,
        )
    )

    cursor: str | None = None
    seen: list[str] = []
    while True:
        params = {"kid": kid}
        if cursor is not None:
            params["cursor"] = cursor
        response = client.get("/trust/receipt-keys.json", params=params)
        assert response.status_code == 200
        assert len(response.content) <= 1024 * 1024
        payload = response.json()
        assert payload["page_size"] == 250
        seen.extend(item["att_sha256"] for item in payload["keys"])
        cursor = payload["next_cursor"]
        if cursor is None:
            break

    assert seen == sorted(
        receipt_attestation_sha256(record.att, record.att_kind) for record in records
    )



def test_per_kid_receipt_cache_ignores_unknowns_and_is_bounded() -> None:
    cache: OrderedDict[str, list[ReceiptKey]] = OrderedDict()
    public_routes._remember_receipt_key_records(cache, _kid(_jwk(b"unknown")), [])
    assert cache == {}

    first_kid = ""
    for index in range(public_routes._RECEIPT_KEY_CACHE_MAX_KIDS + 1):
        jwk = _jwk(f"cache-{index}".encode())
        kid = _kid(jwk)
        if index == 0:
            first_kid = kid
        public_routes._remember_receipt_key_records(
            cache,
            kid,
            [
                ReceiptKey(
                    kid=kid,
                    jwk=jwk,
                    att=_att(_gcp_payload(jwk)),
                    att_kind="gcp-cs-jwt",
                    plane="api.example",
                    first_seen="2026-08-26T00:00:00Z",
                    last_seen="2026-08-26T00:00:00Z",
                )
            ],
        )

    assert len(cache) == public_routes._RECEIPT_KEY_CACHE_MAX_KIDS
    assert first_kid not in cache


def test_scheduler_route_rejects_anonymous() -> None:
    client = TestClient(
        create_app(
            Settings(
                environment="test",
                internal_gateway_token="receipt-collector-test-token",  # noqa: S106
            ),
            configure_store_arg=False,
            init_observability=False,
        )
    )

    response = client.post("/internal/gateway/receipt-keys/collect")

    assert response.status_code == 401


def test_scheduler_route_collects_and_records_heartbeat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trusted_router.routes.internal import gateway

    heartbeats: list[str] = []
    monkeypatch.setattr(
        gateway,
        "collect_receipt_keys",
        lambda _settings: {
            "discovered": 1,
            "fetched": 1,
            "appended": 1,
            "refreshed": 0,
            "skipped": 0,
            "errors": 0,
        },
    )
    monkeypatch.setattr(
        gateway,
        "record_heartbeat",
        lambda name, *, settings: heartbeats.append(name),
    )
    token = "receipt-collector-test-token"  # noqa: S105
    client = TestClient(
        create_app(
            Settings(environment="test", internal_gateway_token=token),
            configure_store_arg=False,
            init_observability=False,
        )
    )

    response = client.post(
        "/v1/internal/gateway/receipt-keys/collect",
        headers={"x-trustedrouter-internal-token": token},
    )

    assert response.status_code == 200
    assert response.json()["appended"] == 1
    assert heartbeats == ["job:receipt-key-collector"]


def test_scheduler_route_fails_without_heartbeat_when_collection_has_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trusted_router.routes.internal import gateway

    heartbeats: list[str] = []
    monkeypatch.setattr(
        gateway,
        "collect_receipt_keys",
        lambda _settings: {
            "discovered": 2,
            "fetched": 1,
            "appended": 1,
            "refreshed": 0,
            "unchanged": 0,
            "skipped": 0,
            "errors": 1,
        },
    )
    monkeypatch.setattr(
        gateway,
        "record_heartbeat",
        lambda name, *, settings: heartbeats.append(name),
    )
    token = "receipt-collector-test-token"  # noqa: S105
    client = TestClient(
        create_app(
            Settings(environment="test", internal_gateway_token=token),
            configure_store_arg=False,
            init_observability=False,
        )
    )

    response = client.post(
        "/v1/internal/gateway/receipt-keys/collect",
        headers={"x-trustedrouter-internal-token": token},
    )

    assert response.status_code == 503
    assert response.json()["error"]["type"] == "service_unavailable"
    assert heartbeats == []


def test_degraded_cache_keeps_phase_tagged_cursors_for_mixed_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cached first page that crossed from versioned into legacy rows must hand back
    the legacy row's `l.` cursor while degraded, not a reconstructed `v.` cursor that
    would replay the page after recovery."""
    versioned = _public_records(1)
    legacy = _public_records(7)[1:]          # six legacy rows, ids distinct from the versioned one
    legacy = sorted(legacy, key=lambda record: record.kid)
    configure_store(InMemoryStore())
    monkeypatch.setattr(public_routes, "_RECEIPT_KEY_PUBLIC_PAGE_SIZE", 3)

    def list_records(_self, *, limit, kid=None, after=None, phase=None, legacy_after=None, **_kwargs):
        assert kid is None
        if phase == "v":
            return [] if after is not None else versioned[:limit]
        rows = [row for row in legacy if legacy_after is None or row.kid > legacy_after]
        return rows[:limit]

    monkeypatch.setattr(InMemoryStore, "list_receipt_keys", list_records)
    client = TestClient(
        create_app(Settings(environment="test"), configure_store_arg=False, init_observability=False)
    )
    live = client.get("/trust/receipt-keys.json")
    assert live.status_code == 200
    live_cursor = live.json()["next_cursor"]
    assert live_cursor == f"l.{legacy[1].kid}", live_cursor   # page = [v, l0, l1]

    def unavailable(_self, **_kwargs):
        raise RuntimeError("storage unavailable")

    monkeypatch.setattr(InMemoryStore, "list_receipt_keys", unavailable)
    degraded = client.get("/trust/receipt-keys.json")
    assert degraded.status_code == 200 and degraded.json()["degraded"] is True
    assert degraded.json()["next_cursor"] == live_cursor, (
        "the cached page must carry the cursor it was served with"
    )

    monkeypatch.setattr(InMemoryStore, "list_receipt_keys", list_records)
    following = client.get("/trust/receipt-keys.json", params={"cursor": degraded.json()["next_cursor"]})
    assert [key["kid"] for key in following.json()["keys"]] == [row.kid for row in legacy[2:5]], (
        "following the degraded page's cursor must continue, never replay"
    )


def test_postgres_pagination_avoids_row_value_comparisons() -> None:
    """Spanner's PostgreSQL dialect rejects `(a, b) > (x, y)` (RowCompareExpr), which
    CI's spanner-pg conformance backend exercises and local runs skip. The cursor
    predicate must be the expanded, portable form on every Postgres query."""
    source = pathlib.Path("src/trusted_router/storage_postgres.py").read_text(encoding="utf-8")
    assert "(kid, att_sha256) >" not in source
    assert source.count("(kid > %s OR (kid = %s AND att_sha256 > %s))") == 3


def test_a_page_read_past_its_time_bound_degrades_like_a_store_error(monkeypatch) -> None:
    """The route's 3 s bound itself, on the unfiltered and the kid-filtered
    read: a first page that times out is served from the cache as degraded,
    and a cursor page that times out answers 503."""
    import asyncio

    jwk = _jwk(b"one-key-many-versions")
    kid = _kid(jwk)
    store = InMemoryStore()
    store.receipt_keys = {
        f"raw-{index}": ReceiptKey(
            kid=kid,
            jwk=jwk,
            att=f"att-{index}",
            att_kind="gcp-cs-jwt",
            plane="api.example",
            first_seen=f"2026-08-26T00:00:00.{index:05d}Z",
            last_seen=f"2026-08-26T00:00:00.{index:05d}Z",
            verified=True,
        )
        for index in range(300)
    }
    configure_store(store)
    client = TestClient(
        create_app(Settings(environment="test"), configure_store_arg=False, init_observability=False)
    )
    route = "/.well-known/inference-receipt-keys"
    first = {"all": client.get(route), "kid": client.get(route, params={"kid": kid})}
    for response in first.values():
        assert response.status_code == 200 and response.json()["degraded"] is False
        assert response.json()["next_cursor"]
    bounds: list[float] = []

    class _TimedOut:
        @staticmethod
        async def wait_for(awaitable, timeout):
            bounds.append(timeout)
            awaitable.close()  # never scheduled: no "never awaited" warning
            raise TimeoutError

        def __getattr__(self, name):
            return getattr(asyncio, name)

    monkeypatch.setattr(public_routes, "asyncio", _TimedOut())
    for scope, params in (("all", {}), ("kid", {"kid": kid})):
        cached = client.get(route, params=params)
        assert cached.status_code == 200
        assert cached.json()["degraded"] is True
        assert cached.json()["keys"] == first[scope].json()["keys"]
        paged = client.get(route, params={**params, "cursor": first[scope].json()["next_cursor"]})
        assert paged.status_code == 503
        assert paged.headers["x-trustedrouter-key-log-status"] == "degraded"
    assert bounds == [3.0] * 4


def _labelled_gcp_commitment(jwk: dict[str, str]) -> str:
    return RECEIPT_KEY_GCP_NONCE_LABEL + receipt_key_commitment(jwk).hex()


def test_gcp_commitment_accepts_labelled_entry_last_in_four_entry_list() -> None:
    jwk = _jwk()
    c_hex = receipt_key_commitment(jwk).hex()
    token = _jwt({"eat_nonce": ["11" * 32, "22" * 32, c_hex, _labelled_gcp_commitment(jwk)]})
    assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is True


def test_gcp_commitment_accepts_labelled_entry_last_in_five_entry_list() -> None:
    jwk = _jwk()
    c_hex = receipt_key_commitment(jwk).hex()
    token = _jwt(
        {"eat_nonce": ["11" * 32, "22" * 32, "33" * 32, c_hex, _labelled_gcp_commitment(jwk)]}
    )
    assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is True


def test_gcp_commitment_accepts_labelled_entry_first_in_list() -> None:
    jwk = _jwk()
    c_hex = receipt_key_commitment(jwk).hex()
    token = _jwt({"eat_nonce": [_labelled_gcp_commitment(jwk), "11" * 32, "22" * 32, c_hex]})
    assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is True


def test_gcp_commitment_rejects_bare_hex_at_index_0() -> None:
    jwk = _jwk()
    c_hex = receipt_key_commitment(jwk).hex()
    token = _jwt({"eat_nonce": [c_hex, "11" * 32, "22" * 32, "33" * 32]})
    assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False


def test_gcp_commitment_rejects_bare_hex_at_index_2() -> None:
    jwk = _jwk()
    c_hex = receipt_key_commitment(jwk).hex()
    token = _jwt({"eat_nonce": ["11" * 32, "22" * 32, c_hex, "33" * 32]})
    assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False


def test_gcp_commitment_rejects_bare_hex_at_last_index() -> None:
    jwk = _jwk()
    c_hex = receipt_key_commitment(jwk).hex()
    token = _jwt({"eat_nonce": ["11" * 32, "22" * 32, "33" * 32, c_hex]})
    assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False


def test_gcp_commitment_rejects_labelled_entry_of_different_key() -> None:
    jwk = _jwk(b"receipt-key-a")
    other_jwk = _jwk(b"receipt-key-b")
    token = _jwt({"eat_nonce": _gcp_nonces(other_jwk)})
    assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False


def test_gcp_commitment_ignores_top_level_nonces_claim() -> None:
    jwk = _jwk()
    token = _jwt({"nonces": _gcp_nonces(jwk)})
    assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False


def test_gcp_commitment_ignores_nested_eat_nonce_in_submods() -> None:
    jwk = _jwk()
    token = _jwt({"submods": {"x": {"eat_nonce": _gcp_nonces(jwk)}}})
    assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False


def test_gcp_commitment_ignores_labelled_entry_inside_nested_list() -> None:
    jwk = _jwk()
    token = _jwt({"eat_nonce": ["11" * 32, "22" * 32, [_labelled_gcp_commitment(jwk)]]})
    assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False


def test_gcp_commitment_rejects_eat_nonce_as_bare_labelled_string() -> None:
    jwk = _jwk()
    token = _jwt({"eat_nonce": _labelled_gcp_commitment(jwk)})
    assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False


def test_gcp_commitment_rejects_missing_eat_nonce() -> None:
    jwk = _jwk()
    token = _jwt({"iss": GCP_ISSUER})
    assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False


def test_gcp_commitment_rejects_numeric_eat_nonce() -> None:
    jwk = _jwk()
    token = _jwt({"eat_nonce": 12345})
    assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False


def test_gcp_commitment_rejects_object_eat_nonce() -> None:
    jwk = _jwk()
    token = _jwt({"eat_nonce": {"value": _labelled_gcp_commitment(jwk)}})
    assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False


def test_gcp_commitment_rejects_uppercase_label_prefix() -> None:
    jwk = _jwk()
    c_hex = receipt_key_commitment(jwk).hex()
    token = _jwt({"eat_nonce": ["11" * 32, "22" * 32, "RKV1" + c_hex]})
    assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False


def test_gcp_commitment_rejects_uppercase_commitment_hex() -> None:
    jwk = _jwk()
    c_hex = receipt_key_commitment(jwk).hex()
    assert c_hex != c_hex.upper()
    token = _jwt({"eat_nonce": ["11" * 32, "22" * 32, RECEIPT_KEY_GCP_NONCE_LABEL + c_hex.upper()]})
    assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False


def test_gcp_commitment_rejects_leading_whitespace() -> None:
    jwk = _jwk()
    token = _jwt({"eat_nonce": ["11" * 32, "22" * 32, " " + _labelled_gcp_commitment(jwk)]})
    assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False


def test_gcp_commitment_rejects_trailing_whitespace() -> None:
    jwk = _jwk()
    token = _jwt({"eat_nonce": ["11" * 32, "22" * 32, _labelled_gcp_commitment(jwk) + " "]})
    assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False


def test_gcp_commitment_rejects_truncated_labelled_entry() -> None:
    jwk = _jwk()
    token = _jwt({"eat_nonce": ["11" * 32, "22" * 32, _labelled_gcp_commitment(jwk)[:-1]]})
    assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False


def test_gcp_commitment_rejects_labelled_entry_with_extra_character() -> None:
    jwk = _jwk()
    token = _jwt({"eat_nonce": ["11" * 32, "22" * 32, _labelled_gcp_commitment(jwk) + "0"]})
    assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False


def test_gcp_commitment_ignores_numeric_list_element() -> None:
    jwk = _jwk()
    token = _jwt({"eat_nonce": [123, 456]})
    assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False


def test_gcp_commitment_ignores_null_list_element() -> None:
    jwk = _jwk()
    token = _jwt({"eat_nonce": [None]})
    assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False


def test_gcp_commitment_ignores_object_list_element_holding_labelled_string() -> None:
    jwk = _jwk()
    token = _jwt({"eat_nonce": [{"value": _labelled_gcp_commitment(jwk)}]})
    assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False


def _independent_commitment_hex(jwk: dict[str, str]) -> str:
    raw_public_key = base64.urlsafe_b64decode(jwk["x"] + "=" * (-len(jwk["x"]) % 4))
    return hashlib.sha256(b"inference-receipt-key-v1\x00" + raw_public_key).hexdigest()


def _flip_hex_char(char: str) -> str:
    return "0" if char != "0" else "1"


def test_gcp_commitment_label_constant_is_literal_rkv1() -> None:
    assert RECEIPT_KEY_GCP_NONCE_LABEL == "rkv1"


@pytest.mark.parametrize(
    "build_nonces",
    [
        pytest.param(lambda labelled: [labelled], id="alone-in-one-element-list"),
        pytest.param(
            lambda labelled: ["11" * 32, labelled, "22" * 32],
            id="interior-index-without-bare-hex",
        ),
        pytest.param(
            lambda labelled: ["11" * 32, labelled, "22" * 32, "33" * 32, "44" * 32, "55" * 32],
            id="second-of-six-without-bare-hex",
        ),
        pytest.param(
            lambda labelled: [123, None, ["nested"], {"a": 1}, labelled],
            id="beside-non-string-elements",
        ),
        pytest.param(
            lambda labelled: ["11" * 32, "22" * 32, labelled, "33" * 32],
            id="third-of-four-without-bare-hex",
        ),
        pytest.param(
            lambda labelled: ["11" * 32, "22" * 32, "33" * 32, labelled, "44" * 32, "55" * 32],
            id="fourth-of-six-without-bare-hex",
        ),
    ],
)
def test_gcp_commitment_accepts_literal_rkv1_in_valid_list_shapes(build_nonces) -> None:
    jwk = _jwk(b"f2-accept-key")
    labelled = "rkv1" + _independent_commitment_hex(jwk)
    token = _jwt({"eat_nonce": build_nonces(labelled)})
    assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is True


@pytest.mark.parametrize(
    "build_payload",
    [
        pytest.param(lambda own, other: {"eat_nonce": [own, own]}, id="the-entry-twice"),
        pytest.param(lambda own, other: {"eat_nonce": [own, own, own]}, id="the-entry-three-times"),
        pytest.param(
            lambda own, other: {"eat_nonce": [own, other]},
            id="before-another-keys-labelled-entry",
        ),
        pytest.param(
            lambda own, other: {"eat_nonce": [other, own]},
            id="after-another-keys-labelled-entry",
        ),
        pytest.param(
            lambda own, other: {"eat_nonce": [other, own, other]},
            id="between-two-labelled-entries-of-another-key",
        ),
        pytest.param(
            lambda own, other: {"eat_nonce": [own, own + "0", own[:-1], "rkv1", own.upper()]},
            id="beside-malformed-copies-of-itself",
        ),
        pytest.param(
            lambda own, other: {"eat_nonce": [own], "nonces": ["wrong"]},
            id="beside-a-nonces-claim",
        ),
        pytest.param(
            lambda own, other: {"eat_nonce": [own], "nonces": [other]},
            id="beside-a-nonces-claim-holding-another-keys-entry",
        ),
        pytest.param(
            lambda own, other: {"eat_nonce": [own], "nonce": "wrong"},
            id="beside-a-singular-nonce-claim",
        ),
        pytest.param(
            lambda own, other: {"eat_nonce": [own], "EAT_NONCE": [other]},
            id="beside-a-differently-cased-claim",
        ),
        pytest.param(
            lambda own, other: {
                "eat_nonce": [own],
                "submods": {"container": {"eat_nonce": [other], "nonces": [other]}},
            },
            id="beside-nested-claims-of-the-same-names",
        ),
    ],
)
def test_gcp_commitment_accepts_the_exact_entry_whatever_else_the_token_carries(
    build_payload,
) -> None:
    # The rule is "some direct string element equals the labelled entry". It
    # is not "exactly one", not "the last labelled entry", and no other claim
    # in the token can turn the answer into a refusal.
    jwk = _jwk(b"f3-accept-key")
    other_jwk = _jwk(b"f3-other-key")
    third_jwk = _jwk(b"f3-third-key")
    own = "rkv1" + _independent_commitment_hex(jwk)
    other = "rkv1" + _independent_commitment_hex(other_jwk)
    assert own != other
    payload = build_payload(own, other)
    token = _jwt(payload)
    assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is True
    # The same token speaks for another key only if that key's own entry is a
    # direct element of the top-level list, and never for a third key.
    assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, other_jwk) is (
        other in payload["eat_nonce"]
    )
    assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, third_jwk) is False


@pytest.mark.parametrize(
    "build_nonces",
    [
        pytest.param(lambda c_hex: ["aaaa" + c_hex], id="four-lowercase-hex-prefix"),
        pytest.param(lambda c_hex: ["rkv2" + c_hex], id="rkv2-prefix"),
        pytest.param(lambda c_hex: ["rkv" + c_hex], id="rkv-prefix"),
        pytest.param(lambda c_hex: ["RKV1" + c_hex], id="uppercase-rkv1-prefix"),
        pytest.param(
            lambda c_hex: ["rkv1" + c_hex[:-1] + _flip_hex_char(c_hex[-1])],
            id="last-hex-char-changed",
        ),
        pytest.param(
            lambda c_hex: ["rkv1" + _flip_hex_char(c_hex[0]) + c_hex[1:]],
            id="first-hex-char-changed",
        ),
        pytest.param(lambda c_hex: ["0" + "rkv1" + c_hex], id="leading-zero-prefix"),
        pytest.param(lambda c_hex: ["rkv1" + c_hex + "0"], id="trailing-zero-suffix"),
        pytest.param(
            lambda c_hex: [c_hex, c_hex, c_hex, c_hex],
            id="bare-hex-in-every-position",
        ),
        pytest.param(
            lambda c_hex: [c_hex, "11" * 32, c_hex, "22" * 32, c_hex],
            id="bare-hex-every-position-with-unrelated-hex",
        ),
        pytest.param(lambda c_hex: [], id="empty-list"),
        pytest.param(
            lambda c_hex: ["rkv1" + c_hex[:31] + _flip_hex_char(c_hex[31]) + c_hex[32:]],
            id="interior-hex-char-changed",
        ),
        pytest.param(lambda c_hex: ["rxx1" + c_hex], id="label-middle-characters-changed"),
        pytest.param(lambda c_hex: ["rkx1" + c_hex], id="label-third-character-changed"),
        pytest.param(lambda c_hex: ["rxv1" + c_hex], id="label-second-character-changed"),
        pytest.param(lambda c_hex: ["\trkv1" + c_hex], id="leading-tab"),
        pytest.param(lambda c_hex: ["rkv1" + c_hex + "\t"], id="trailing-tab"),
        pytest.param(lambda c_hex: ["\nrkv1" + c_hex], id="leading-newline"),
        pytest.param(lambda c_hex: ["rkv1" + c_hex + "\n"], id="trailing-newline"),
        pytest.param(lambda c_hex: ["rkv1" + c_hex + "\r\n"], id="trailing-crlf"),
        pytest.param(lambda c_hex: ["rkv1" + c_hex + "\x00"], id="trailing-nul"),
    ],
)
def test_gcp_commitment_rejects_malformed_literal_entries(build_nonces) -> None:
    jwk = _jwk(b"f2-reject-entry-key")
    c_hex = _independent_commitment_hex(jwk)
    token = _jwt({"eat_nonce": build_nonces(c_hex)})
    assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False


@pytest.mark.parametrize(
    "claim_name",
    [
        pytest.param("nonce", id="nonce"),
        pytest.param("nonces", id="nonces"),
        pytest.param("EAT_NONCE", id="EAT_NONCE"),
        pytest.param("Eat_Nonce", id="Eat_Nonce"),
    ],
)
def test_gcp_commitment_rejects_wrong_top_level_claim_names(claim_name: str) -> None:
    jwk = _jwk(b"f2-claim-name-key")
    labelled = "rkv1" + _independent_commitment_hex(jwk)
    token = _jwt({claim_name: [labelled]})
    assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False


@pytest.mark.parametrize(
    "build_claim_value",
    [
        pytest.param(lambda _labelled: 1.5, id="float-1.5"),
        pytest.param(lambda _labelled: True, id="bool-true"),
        pytest.param(lambda _labelled: None, id="null-none"),
        pytest.param(lambda labelled: labelled, id="bare-labelled-string"),
        pytest.param(
            lambda labelled: {"value": labelled},
            id="object-holding-labelled-value",
        ),
        pytest.param(
            lambda labelled: {labelled: True},
            id="object-with-labelled-key",
        ),
    ],
)
def test_gcp_commitment_rejects_non_list_eat_nonce_types(build_claim_value) -> None:
    jwk = _jwk(b"f2-claim-type-key")
    labelled = "rkv1" + _independent_commitment_hex(jwk)
    token = _jwt({"eat_nonce": build_claim_value(labelled)})
    assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False


def test_gcp_commitment_accepts_the_labelled_entry_at_every_index() -> None:
    # Position is not part of the rule: wherever the entry sits among the
    # list's direct elements, and however long the list is, it counts.
    jwk = _jwk(b"every-index-key")
    labelled = "rkv1" + _independent_commitment_hex(jwk)
    for length in range(1, 11):
        for index in range(length):
            nonces = [f"{filler:02x}" * 32 for filler in range(length)]
            nonces[index] = labelled
            token = _jwt({"eat_nonce": nonces})
            assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is True, (
                length,
                index,
            )
            nonces[index] = labelled[4:]  # the bare hex in the same place
            token = _jwt({"eat_nonce": nonces})
            assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False, (
                length,
                index,
            )


# Lengths for lists far longer than any real token carries (Google's token
# holds at most six nonces). They sit on both sides of ten, a hundred and a
# thousand, so reading only part of a list shows whichever part is left out.
_LONG_LIST_LENGTHS = (11, 12, 13, 17, 33, 100, 101, 257, 1_000, 1_001, 2_000, 10_000)


def _long_list_indexes(length: int) -> list[int]:
    """Places to try in a list of ``length`` entries: both ends, the middle,
    odd and even places and, up to two thousand entries, the entries either
    side of ten, a hundred and a thousand."""
    wanted = {0, 1, length // 2, length - 2, length - 1}
    if length <= 2_000:
        wanted |= {2, 9, 10, 11, 99, 100, 101, 999, 1_000, 1_001, length - 3}
    return sorted(index for index in wanted if 0 <= index < length)


def test_long_list_indexes_cover_both_ends_and_each_boundary() -> None:
    assert _long_list_indexes(11) == [0, 1, 2, 5, 8, 9, 10]
    assert _long_list_indexes(2_000) == [
        0, 1, 2, 9, 10, 11, 99, 100, 101, 999, 1_000, 1_001, 1_997, 1_998, 1_999,
    ]  # fmt: skip
    assert _long_list_indexes(10_000) == [0, 1, 5_000, 9_998, 9_999]
    for length in _LONG_LIST_LENGTHS:
        indexes = _long_list_indexes(length)
        assert indexes[0] == 0 and indexes[-1] == length - 1
        assert any(index % 2 for index in indexes) and any(not index % 2 for index in indexes)


def test_gcp_commitment_accepts_the_labelled_entry_anywhere_in_a_long_list() -> None:
    # Neither the place of the entry nor the length of the list is part of
    # the rule: reading does not stop after ten entries, or a hundred, or a
    # thousand, and it skips neither the first entry nor the last.
    jwk = _jwk(b"long-list-key")
    labelled = "rkv1" + _independent_commitment_hex(jwk)
    for length in _LONG_LIST_LENGTHS:
        fillers = [f"{filler:064x}" for filler in range(length)]
        token = _jwt({"eat_nonce": fillers})
        assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False, length
        for index in _long_list_indexes(length):
            nonces = list(fillers)
            nonces[index] = labelled
            token = _jwt({"eat_nonce": nonces})
            assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is True, (
                length,
                index,
            )
            nonces[index] = labelled[4:]  # the bare hex in the same place
            token = _jwt({"eat_nonce": nonces})
            assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False, (
                length,
                index,
            )
    # Entries that are not strings take up places like any other entry, and
    # the label inside one of them is not a direct element of the list.
    not_strings: list[object] = [5, None, True, 2.5, [labelled], {"eat_nonce": [labelled]}] * 4
    token = _jwt({"eat_nonce": not_strings})
    assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False
    for index in (0, 11, len(not_strings)):
        mixed = list(not_strings)
        mixed.insert(index, labelled)
        token = _jwt({"eat_nonce": mixed})
        assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is True, index
    # The claim is found wherever it stands among the token's other claims.
    for length in (11, 101, 1_001):
        others = [(f"claim-{number}", "rkv1" + "0" * 64) for number in range(length)]
        for index in _long_list_indexes(length):
            claims = list(others)
            claims[index] = ("eat_nonce", ["11" * 32, labelled])
            token = _jwt(dict(claims))
            assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is True, (
                length,
                index,
            )
        token = _jwt(dict(others))
        assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False, length


def test_gcp_commitment_rejects_every_single_character_change() -> None:
    # The comparison is of the whole string: a change to any one of the 68
    # characters (label or hex) makes it a different string.
    jwk = _jwk(b"every-character-key")
    labelled = "rkv1" + _independent_commitment_hex(jwk)
    assert len(labelled) == 68
    # Letters among the 68, so "the other letter case" below is a real change.
    assert sum(1 for char in labelled if char.swapcase() != char) >= 4
    for index, char in enumerate(labelled):
        for replacement in ("0", "f", "r", "R", " ", char.swapcase()):
            if replacement == char:
                continue
            changed = labelled[:index] + replacement + labelled[index + 1 :]
            token = _jwt({"eat_nonce": ["11" * 32, changed, "22" * 32]})
            assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False, (
                index,
                replacement,
            )
        removed = labelled[:index] + labelled[index + 1 :]
        token = _jwt({"eat_nonce": [removed]})
        assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False, index
        doubled = labelled[:index] + char + labelled[index:]
        token = _jwt({"eat_nonce": [doubled]})
        assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False, index


@pytest.mark.parametrize(
    "padding_text",
    [" ", "\t", "\n", "\r", "\r\n", "\x00", "\x0b", "\x0c", "\u00a0", "\u2028", "\ufeff"],
    ids=[
        "space",
        "tab",
        "newline",
        "carriage-return",
        "crlf",
        "nul",
        "vertical-tab",
        "form-feed",
        "no-break-space",
        "line-separator",
        "byte-order-mark",
    ],
)
def test_gcp_commitment_rejects_any_character_around_the_entry(padding_text: str) -> None:
    jwk = _jwk(b"padding-key")
    labelled = "rkv1" + _independent_commitment_hex(jwk)
    for padded in (
        padding_text + labelled,
        labelled + padding_text,
        padding_text + labelled + padding_text,
        labelled[:4] + padding_text + labelled[4:],
    ):
        token = _jwt({"eat_nonce": [padded]})
        assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is False
        # The exact entry beside it still counts; the padded copy changes nothing.
        token = _jwt({"eat_nonce": [padded, labelled]})
        assert attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk) is True


@pytest.mark.parametrize(
    "build_payload",
    [
        pytest.param(
            lambda labelled, c_hex: {"eat_nonce": ["11" * 32], "nonces": [labelled]},
            id="list-without-the-entry-beside-nonces-holding-it",
        ),
        pytest.param(
            lambda labelled, c_hex: {"eat_nonce": ["11" * 32], "nonce": labelled},
            id="list-without-the-entry-beside-singular-nonce-holding-it",
        ),
        pytest.param(
            lambda labelled, c_hex: {
                "eat_nonce": ["11" * 32],
                "submods": {"x": {"eat_nonce": [labelled]}},
            },
            id="list-without-the-entry-beside-nested-eat-nonce-holding-it",
        ),
        pytest.param(
            lambda labelled, c_hex: {
                "eat_nonce": ["11" * 32, "22" * 32, c_hex],
                "nonces": [labelled],
                "submods": {"container": {"eat_nonce": [labelled], "nonces": [labelled]}},
            },
            id="old-shape-list-beside-every-other-claim-holding-it",
        ),
        pytest.param(
            lambda labelled, c_hex: {"eat_nonce": [], "nonces": [labelled]},
            id="empty-list-beside-nonces-holding-it",
        ),
        pytest.param(
            lambda labelled, c_hex: {"eat_nonce": [c_hex], "EAT_NONCE": [labelled]},
            id="bare-hex-list-beside-differently-cased-claim-holding-it",
        ),
        pytest.param(
            lambda labelled, c_hex: {"eat_nonce": [["11" * 32, labelled]], "nonces": [labelled]},
            id="entry-inside-a-nested-list-and-in-nonces",
        ),
        pytest.param(
            lambda labelled, c_hex: {"eat_nonce": [{"eat_nonce": [labelled]}]},
            id="entry-inside-an-object-element-named-eat-nonce",
        ),
        pytest.param(
            lambda labelled, c_hex: {"eat_nonce": [{labelled: labelled}, [labelled], [[labelled]]]},
            id="entry-only-as-key-value-and-nested-elements",
        ),
    ],
)
def test_gcp_commitment_refuses_when_only_other_places_hold_the_labelled_entry(
    build_payload,
) -> None:
    # A well-formed top-level eat_nonce list is present, so a verifier that
    # checks the claim's type and then looks elsewhere for the entry (another
    # claim, a nested claim, a nested element) would say yes. The rule reads
    # the top-level list's direct string elements and nothing else.
    jwk = _jwk(b"coexistence-key")
    c_hex = _independent_commitment_hex(jwk)
    labelled = "rkv1" + c_hex
    payload = build_payload(labelled, c_hex)
    assert isinstance(payload["eat_nonce"], list)
    assert labelled not in [entry for entry in payload["eat_nonce"] if isinstance(entry, str)]
    assert attestation_commits_to_jwk(_jwt(payload), GCP_ATTESTATION_KIND, jwk) is False
    # Control: the same token with the entry added as a direct element is accepted.
    payload["eat_nonce"] = [*payload["eat_nonce"], labelled]
    assert attestation_commits_to_jwk(_jwt(payload), GCP_ATTESTATION_KIND, jwk) is True


def _raw_jwt(payload: bytes, header: bytes = b'{"alg":"RS256","kid":"issuer-key"}') -> str:
    """A compact JWT from literal header and payload bytes.

    For shapes ``json.dumps`` cannot write: a payload that is not an object,
    or one nested deeper than the encoder goes.
    """
    return f"{b64url_encode(header)}.{b64url_encode(payload)}.c2ln"


def _characters_a_reader_might_drop() -> list[str]:
    """Every character ``str.strip()`` removes, then four invisible ones it
    does not: NUL, DEL, a zero-width space and a byte-order mark."""
    whitespace = [chr(code) for code in range(0x3001) if chr(code).isspace()]
    for code in (0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x1C, 0x1F, 0x20, 0x85, 0xA0, 0x2003, 0x2028, 0x3000):
        assert chr(code) in whitespace, hex(code)
    not_whitespace = [chr(code) for code in (0x00, 0x7F, 0x200B, 0xFEFF)]
    assert not any(character.isspace() for character in not_whitespace)
    return whitespace + not_whitespace


def _shaped_for_base64(make: Callable[[int], bytes]) -> bytes:
    """The first ``make(length)`` whose base64 takes two padding characters
    and has both characters the two alphabets spell differently ("+" and
    "/" in the standard one, "-" and "_" in the URL-safe one)."""
    for length in range(1, 200):
        value = make(length)
        standard = base64.b64encode(value)
        if standard.endswith(b"==") and b"+" in standard and b"/" in standard:
            return value
    raise AssertionError("no value with the wanted base64 form")


def _base64_spellings(value: bytes) -> dict[str, str]:
    """``value`` in both base64 alphabets, with none, one and both of the
    two padding characters its length calls for."""
    standard = base64.b64encode(value).decode("ascii")
    url_safe = base64.urlsafe_b64encode(value).decode("ascii")
    assert standard.endswith("==") and standard != url_safe
    assert "+" in standard and "/" in standard and "-" in url_safe and "_" in url_safe
    return {
        "URL-safe, no padding": url_safe[:-2],
        "URL-safe, one padding character of two": url_safe[:-1],
        "URL-safe, both padding characters": url_safe,
        "standard, no padding": standard[:-2],
        "standard, one padding character of two": standard[:-1],
        "standard, both padding characters": standard,
    }


def _nested(value: bytes, depth: int) -> bytes:
    """``value`` wrapped in ``depth`` JSON lists."""
    return b"[" * depth + value + b"]" * depth


def _decoder_accepts(document: bytes) -> bool:
    """Whether this interpreter's JSON decoder parses the document at all.

    Its nesting limit is an interpreter detail (just under 10,000 levels on
    CPython 3.12, far above Python's own call-stack limit of 1,000), so the
    tests below ask instead of assuming.
    """
    try:
        json.loads(document)
    except RecursionError:
        return False
    return True


def _without_recursing(call: Callable[[], Any]) -> Any:
    """The call's result, with a RecursionError turned into a one-line failure.

    Left to propagate, it makes pytest compare the locals of a thousand
    frames, each holding a deeply nested list, to find where the recursion
    repeats: about ten seconds for every failing case.
    """
    try:
        return call()
    except RecursionError:
        pass
    # Outside the handler, so the failure does not carry the RecursionError
    # as its context (pytest would render that too).
    pytest.fail("RecursionError: a deeply nested value was walked by recursion", pytrace=False)


# Below Python's call-stack limit there is nothing to see. From about 1,000
# levels up to the JSON decoder's own limit the document parses and a
# recursive walk of the result overflows; past that limit the decoder refuses.
_DEEP_NESTING_DEPTHS = (1_100, 1_500, 5_000, 100_000)


@pytest.mark.parametrize("segment", ["payload", "header"])
@pytest.mark.parametrize(
    "document",
    [b"[]", b'["eat_nonce"]', b'"text"', b"7", b"1.5", b"null", b"true"],
    ids=["empty-list", "list", "string", "integer", "float", "null", "boolean"],
)
def test_token_whose_header_or_payload_is_not_an_object_is_refused(
    segment: str, document: bytes
) -> None:
    jwk = _jwk(b"non-object-token")
    labelled = "rkv1" + _independent_commitment_hex(jwk)
    good_payload = json.dumps(
        {"eat_nonce": [labelled], "image_digest": "sha256:" + "ab" * 32}
    ).encode()
    if segment == "payload":
        token = _raw_jwt(document)
    else:
        token = _raw_jwt(good_payload, header=document)
    message = "header and payload must be objects"
    for kind in (GCP_ATTESTATION_KIND, AZURE_ATTESTATION_KIND):
        with pytest.raises(ValueError, match=message):
            attestation_commits_to_jwk(token, kind, jwk)
    with pytest.raises(ValueError, match=message):
        gcp_attestation_image_digest(token)
    with pytest.raises(ValueError, match=message):
        verify_gcp_attestation_chain(token, jwks={"keys": []})
    # Control: with an object in that segment the same token is read.
    control = _raw_jwt(good_payload)
    assert attestation_commits_to_jwk(control, GCP_ATTESTATION_KIND, jwk) is True
    assert gcp_attestation_image_digest(control) == "sha256:" + "ab" * 32


def _kinds_near_a_known_one() -> list[str]:
    known = (GCP_ATTESTATION_KIND, AWS_ATTESTATION_KIND, AZURE_ATTESTATION_KIND)
    near = {"", "gcp", "azure", "aws", "aws-nitro", "x"}
    for kind in known:
        near |= {
            kind + " ",
            " " + kind,
            "\t" + kind + "\n",
            kind + "\u00a0",
            kind + "x",
            "x" + kind,
            kind[:-1],
            kind[1:],
            kind + kind,
            kind.upper(),
            kind.title(),
            kind.replace("-", "_"),
        }
    assert not near & set(known)
    return sorted(near)


@pytest.mark.parametrize("kind", _kinds_near_a_known_one())
def test_commitment_check_refuses_an_attestation_kind_it_does_not_know(kind: str) -> None:
    # An unknown kind is an error, never a fall-through to one cloud's rule:
    # each document below is one its own cloud's rule accepts for this key.
    jwk = _jwk(b"unknown-kind-key")
    documents = {
        GCP_ATTESTATION_KIND: _att(_gcp_payload(jwk)),
        AWS_ATTESTATION_KIND: _att(_aws_payload(jwk)),
        AZURE_ATTESTATION_KIND: _att(_azure_payload(jwk)),
    }
    for known_kind, document in documents.items():
        assert attestation_commits_to_jwk(document, known_kind, jwk) is True
        with pytest.raises(ValueError, match="unsupported receipt attestation kind"):
            attestation_commits_to_jwk(document, kind, jwk)


def _aws_att(user_data: object, *, claim: str = "user_data") -> str:
    cose = cbor2.dumps([b"protected", {}, cbor2.dumps({claim: user_data}), b"signature"])
    return b64url_encode(cose)


def test_aws_commitment_needs_128_bytes_with_the_commitment_in_the_last_slot() -> None:
    jwk = _jwk(b"aws-slot-key")
    commitment = receipt_key_commitment(jwk)
    assert len(commitment) == 32
    accepted = {
        "zeros before": bytes(96) + commitment,
        "other bytes before": b"\x07" * 96 + commitment,
        "the commitment in every slot": commitment * 4,
    }
    for name, user_data in accepted.items():
        assert (
            attestation_commits_to_jwk(_aws_att(user_data), AWS_ATTESTATION_KIND, jwk) is True
        ), name
    refused: dict[str, object] = {
        "160 bytes, commitment at 96..128": bytes(96) + commitment + bytes(32),
        "160 bytes, commitment last": bytes(128) + commitment,
        "129 bytes, commitment at 96..128": bytes(96) + commitment + b"\x00",
        "129 bytes, commitment last": bytes(97) + commitment,
        "127 bytes, commitment last": bytes(95) + commitment,
        "256 bytes, commitment at 96..128": bytes(96) + commitment + bytes(128),
        "96 bytes": bytes(96),
        "the commitment alone": commitment,
        "empty": b"",
        "first slot only": commitment + bytes(96),
        "second slot only": bytes(32) + commitment + bytes(64),
        "third slot only": bytes(64) + commitment + bytes(32),
        "first three slots": commitment * 3 + bytes(32),
        "one byte early": bytes(95) + commitment + b"\x00",
        "first byte of the slot changed": bytes(96) + bytes([commitment[0] ^ 1]) + commitment[1:],
        "middle byte of the slot changed": (
            bytes(96) + commitment[:16] + bytes([commitment[16] ^ 1]) + commitment[17:]
        ),
        "last byte of the slot changed": bytes(96) + commitment[:-1] + bytes([commitment[-1] ^ 1]),
        "text of the right length": "0" * 96 + "1" * 32,
        "hex text of the bytes": (bytes(96) + commitment).hex(),
        "a list of the byte values": list(bytes(96) + commitment),
        "an integer": 128,
        "null": None,
        "an object": {"value": bytes(96) + commitment},
    }
    for name, user_data in refused.items():
        assert (
            attestation_commits_to_jwk(_aws_att(user_data), AWS_ATTESTATION_KIND, jwk) is False
        ), name
    # The claim is read by its exact name, and its absence is a refusal.
    for claim in ("userdata", "USER_DATA", "public_key", "nonce"):
        assert (
            attestation_commits_to_jwk(
                _aws_att(bytes(96) + commitment, claim=claim), AWS_ATTESTATION_KIND, jwk
            )
            is False
        ), claim
    # Nor is a name that only resembles it read: one with a space around it,
    # with more before or after it, a letter short, spelled another way, or
    # given as CBOR bytes in place of CBOR text.
    near_names: tuple[object, ...] = (
        " user_data", "user_data ", " user_data ", "user_data" + chr(10), chr(9) + "user_data",
        "user_data_extra", "x_user_data", "user_dat", "ser_data", "user_data2", "user-data",
        "userData", "User_Data", "user_data" + chr(0), b"user_data", b" user_data ",
    )  # fmt: skip
    for near in near_names:
        cose = cbor2.dumps([b"protected", {}, cbor2.dumps({near: bytes(96) + commitment}), b"signature"])
        assert attestation_commits_to_jwk(b64url_encode(cose), AWS_ATTESTATION_KIND, jwk) is False, near
        # Beside the claim itself the near name changes nothing, either way.
        both = cbor2.dumps(
            [b"protected", {}, cbor2.dumps({near: bytes(96) + commitment, "user_data": bytes(128)}), b"signature"]
        )
        assert attestation_commits_to_jwk(b64url_encode(both), AWS_ATTESTATION_KIND, jwk) is False, near
        both = cbor2.dumps(
            [b"protected", {}, cbor2.dumps({near: bytes(128), "user_data": bytes(96) + commitment}), b"signature"]
        )
        assert attestation_commits_to_jwk(b64url_encode(both), AWS_ATTESTATION_KIND, jwk) is True, near


def test_aws_document_is_a_four_part_array_whose_third_part_holds_an_object() -> None:
    # Unchanged older behaviour, written down. The document is a COSE_Sign1
    # structure: an array of four parts, bare or inside the COSE_Sign1 tag
    # (18), whose third part is bytes that decode to an object. Anything
    # else is refused with a ValueError and never with another exception.
    jwk = _jwk(b"aws-document-shape-key")
    commitment = receipt_key_commitment(jwk)
    claims = {"user_data": bytes(96) + commitment}
    payload = cbor2.dumps(claims)
    empty = cbor2.dumps({})
    parts: list[object] = [b"protected", {}, payload, b"signature"]

    def with_third(third: object) -> list[object]:
        return [b"protected", {}, third, b"signature"]

    def answer(att: str) -> object:
        try:
            return attestation_commits_to_jwk(att, AWS_ATTESTATION_KIND, jwk)
        except ValueError as exc:
            return f"ValueError: {exc}"

    def document(value: object) -> str:
        return b64url_encode(cbor2.dumps(value))

    assert answer(document(parts)) is True
    assert answer(document(cbor2.CBORTag(18, parts))) is True
    # The tag's number is not looked at (older behaviour): the four parts
    # inside one tag of any number the CBOR decoder gives no meaning of its
    # own are read the same way. (55799 only says "this is CBOR"; the
    # decoder removes it.)
    for number in (16, 17, 19, 24, 61, 98, 99, 1_000, 55_799, 2**32):
        assert answer(document(cbor2.CBORTag(number, parts))) is True, number
        assert answer(document(cbor2.CBORTag(number, with_third(empty)))) is False, number
    # The claims are read from the third part and from nowhere else.
    elsewhere: dict[str, object] = {
        "the claims in the first part": [payload, {}, empty, b"signature"],
        "the claims in the second part": [b"protected", claims, empty, b"signature"],
        "the claims in the fourth part": [b"protected", {}, empty, payload],
        "an object without the claim": with_third(empty),
        "the claim one object down": with_third(cbor2.dumps({"more": claims})),
    }
    for name, value in elsewhere.items():
        assert answer(document(value)) is False, name
        assert answer(document(cbor2.CBORTag(18, value))) is False, name
    # Only the third part is read. Each of the other three may hold a value
    # of any type, an empty one or null: no signature is checked here, so
    # nothing is asked of the parts that carry one.
    any_value: dict[str, object] = {
        "null": None,
        "true": True,
        "false": False,
        "a number": 1,
        "a fraction": 1.5,
        "text": "sig",
        "empty text": "",
        "bytes": b"other",
        "empty bytes": b"",
        "a list": [b"protected"],
        "an empty list": [],
        "an object": {"alg": -35},
        "an empty object": {},
    }
    for name, value in any_value.items():
        for place in (0, 1, 3):
            changed = list(parts)
            changed[place] = value
            assert answer(document(changed)) is True, (name, place)
            assert answer(document(cbor2.CBORTag(18, changed))) is True, (name, place)
            changed[2] = empty
            assert answer(document(changed)) is False, (name, place)
        assert answer(document([value, value, payload, value])) is True, name
        assert answer(document([value, value, empty, value])) is False, name
    not_cose = "ValueError: AWS attestation is not valid COSE_Sign1"
    not_an_object = "ValueError: AWS attestation payload is not an object"
    refused: dict[str, tuple[object, str]] = {
        "no parts": ([], not_cose),
        "two parts": (parts[:2], not_cose),
        "three parts": (parts[:3], not_cose),
        "five parts": ([*parts, b"extra"], not_cose),
        "eight parts": ([*parts, *parts], not_cose),
        "an object, not an array": ({"parts": parts}, not_cose),
        "the claims themselves": (claims, not_cose),
        "a number": (4, not_cose),
        "null": (None, not_cose),
        "the payload bytes alone": (payload, not_cose),
        "text": ("COSE_Sign1", not_cose),
        "the tag around a tag": (cbor2.CBORTag(18, cbor2.CBORTag(18, parts)), not_cose),
        "the tag around the claims": (cbor2.CBORTag(18, claims), not_cose),
        "the tag around three parts": (cbor2.CBORTag(18, parts[:3]), not_cose),
        "third part the claims object, not bytes": (with_third(claims), not_cose),
        "third part text": (with_third("user_data"), not_cose),
        "third part null": (with_third(None), not_cose),
        "third part a number": (with_third(128), not_cose),
        "third part a list of the byte values": (with_third(list(payload)), not_cose),
        "third part a tag around the bytes": (with_third(cbor2.CBORTag(24, payload)), not_cose),
        "third part empty": (with_third(b""), not_cose),
        "third part not CBOR": (with_third(b"\xff\xff"), not_cose),
        "third part cut short": (with_third(payload[:-1]), not_cose),
        "payload a list": (with_third(cbor2.dumps([1, 2])), not_an_object),
        "payload a list holding the claims": (with_third(cbor2.dumps([claims])), not_an_object),
        "payload text": (with_third(cbor2.dumps("user_data")), not_an_object),
        "payload a number": (with_third(cbor2.dumps(128)), not_an_object),
        "payload null": (with_third(cbor2.dumps(None)), not_an_object),
        "payload the user data itself": (
            with_third(cbor2.dumps(bytes(96) + commitment)),
            not_an_object,
        ),
        "payload a tag around the claims": (
            with_third(cbor2.dumps(cbor2.CBORTag(18, claims))),
            not_an_object,
        ),
    }
    for name, (value, refusal) in refused.items():
        assert answer(document(value)) == refusal, name
    # Every other tag number as well. The reader looks at no number: what a
    # number means is the CBOR decoder's business. Whatever the decoder
    # leaves as a tag around the array, or removes so that the array is
    # bare, is read; a number to which the decoder gives a meaning that an
    # array of four parts does not fit is no document. (The decoder is
    # asked here, not the reader under test.)
    kept: list[int] = []
    removed: list[int] = []
    unfit: list[int] = []
    for number in (*range(1_100), 43_000, 55_799, 65_535, 65_536, 2**32 - 1, 2**64 - 1):
        tagged = cbor2.dumps(cbor2.CBORTag(number, parts))
        try:
            made = cbor2.loads(tagged)
        except cbor2.CBORDecodeError:
            made = None
        if isinstance(made, cbor2.CBORTag):
            kept.append(number)
        elif isinstance(made, (list, tuple)):
            removed.append(number)
        else:
            unfit.append(number)
            assert answer(b64url_encode(tagged)) == not_cose, number
            continue
        assert answer(b64url_encode(tagged)) is True, number
        assert answer(document(cbor2.CBORTag(number, with_third(empty)))) is False, number
    # All three happen, and numbers on both sides of 16 are left as tags.
    assert removed and unfit and 18 in kept
    assert min(kept) < 16 < max(kept)
    # A tag around the claims INSIDE the third part: again what the decoder
    # makes of it decides. A plain object is read. Anything else is no
    # payload: the tag left in place, or the decoder's read-only mapping
    # (which is what it makes of the claims inside tag 55799 today).
    plain = 0
    for number in (6, 18, 24, 28, 256, 55_799, 2**32):
        third = cbor2.dumps(cbor2.CBORTag(number, claims))
        if isinstance(cbor2.loads(third), dict):
            plain += 1
            assert answer(document(with_third(third))) is True, number
        else:
            assert answer(document(with_third(third))) == not_an_object, number
    assert 0 < plain < 7
    whole = cbor2.dumps(parts)
    not_documents = {
        "empty": "",
        "a space": " ",
        "not base64": "!!!",
        "base64 with a space in it": document(parts)[:8] + " " + document(parts)[8:],
        # Nothing is trimmed from the text and no padding is dropped from it.
        "a space before the document": " " + document(parts),
        "a space after the document": document(parts) + " ",
        "a tab before the document": "\t" + document(parts),
        "a line end after the document": document(parts) + "\n",
        "a line end before the document": "\n" + document(parts),
        "three padding characters after the document": document(parts) + "===",
        "four padding characters after the document": document(parts) + "====",
        "not CBOR": b64url_encode(b"\xff\xff\xff"),
        "cut short by one byte": b64url_encode(whole[:-1]),
        "cut short by half": b64url_encode(whole[: len(whole) // 2]),
        "arrays nested 1,500 deep": b64url_encode(b"\x81" * 1_500 + b"\x00"),
        "arrays nested 100,000 deep": b64url_encode(b"\x81" * 100_000 + b"\x00"),
        "a payload nested 100,000 deep": document(with_third(b"\x81" * 100_000 + b"\x00")),
    }
    for name, att in not_documents.items():
        assert _without_recursing(lambda att=att: answer(att)) == not_cose, name
    # Nor is anything dropped from either end of the document's text: not
    # one of the characters str.strip() removes, and not an invisible one.
    for character in _characters_a_reader_might_drop():
        assert answer(character + document(parts)) == not_cose, hex(ord(character))
        assert answer(document(parts) + character) == not_cose, hex(ord(character))


def test_aws_document_is_read_as_the_cbor_decoder_reads_it_by_default() -> None:
    # Unchanged older behaviour, written down. Both CBOR reads (the document,
    # then the claims inside its third part) take the decoder as it comes,
    # with none of its stricter options. So a length left open, a name given
    # twice (the last one counts), a name that is neither text nor bytes, a
    # value the document refers to instead of repeating, and nesting as deep
    # as the decoder itself allows are all read. Text that is not UTF-8 is
    # refused: nothing is dropped from it and nothing is put in its place.
    jwk = _jwk(b"aws-decoder-defaults-key")
    commitment = receipt_key_commitment(jwk)
    user_data = bytes(96) + commitment
    zeros = bytes(128)
    enc = cbor2.dumps
    claim_name = enc("user_data")
    claim = claim_name + enc(user_data)
    claims = b"\xa1" + claim
    other_claims = b"\xa1" + claim_name + enc(zeros)
    assert claims == enc({"user_data": user_data})
    not_cose = "ValueError: AWS attestation is not valid COSE_Sign1"

    def answer(raw: bytes) -> object:
        try:
            return attestation_commits_to_jwk(b64url_encode(raw), AWS_ATTESTATION_KIND, jwk)
        except ValueError as exc:
            return f"ValueError: {exc}"

    def document(
        payload: bytes = claims,
        *,
        header: bytes = b"\xa0",
        third: bytes | None = None,
        fourth: bytes | None = None,
    ) -> bytes:
        # Four parts in an array of a stated length. `payload` is the claims'
        # own CBOR, wrapped here as the third part's byte string unless the
        # caller gives that part's encoding itself.
        return (
            b"\x84"
            + enc(b"protected")
            + header
            + (enc(payload) if third is None else third)
            + (enc(b"signature") if fourth is None else fourth)
        )

    def says_the_same(raw: bytes) -> bool:
        # The decoder is asked, not the reader under test: four parts, the
        # third of them bytes that decode to the plain claims.
        made = cbor2.loads(raw)
        return (
            isinstance(made, list)
            and len(made) == 4
            and isinstance(made[2], bytes)
            and cbor2.loads(made[2]) == {"user_data": user_data}
        )

    assert document() == enc([b"protected", {}, claims, b"signature"])
    assert says_the_same(document())
    assert answer(document()) is True
    assert answer(document(other_claims)) is False

    # A length left open (CBOR's "indefinite length"): an array, an object,
    # bytes or text given in pieces up to a stop mark.
    stop = b"\xff"
    open_lengths: dict[str, bytes] = {
        "the four parts in an array left open": b"\x9f" + document()[1:] + stop,
        "the header an object left open": document(header=b"\xbf" + stop),
        "the third part's bytes in two pieces": document(
            third=b"\x5f" + enc(claims[:7]) + enc(claims[7:]) + stop
        ),
        "the third part's bytes in one piece, left open": document(
            third=b"\x5f" + enc(claims) + stop
        ),
        "the fourth part's bytes in two pieces": document(
            fourth=b"\x5f" + enc(b"sig") + enc(b"nature") + stop
        ),
        "the claims an object left open": document(b"\xbf" + claim + stop),
        "the claim's name in two pieces": document(
            b"\xa1" + b"\x7f" + enc("user_") + enc("data") + stop + enc(user_data)
        ),
        "the claim's value in two pieces": document(
            b"\xa1" + claim_name + b"\x5f" + enc(user_data[:96]) + enc(user_data[96:]) + stop
        ),
        "the claim's value a byte at a time": document(
            b"\xa1"
            + claim_name
            + b"\x5f"
            + b"".join(enc(user_data[index : index + 1]) for index in range(128))
            + stop
        ),
    }
    for label, raw in open_lengths.items():
        assert raw != document() and says_the_same(raw), label
        assert answer(raw) is True, label
    # The pieces are joined in the order given, and every one of them counts.
    pieces: dict[str, bytes] = {
        "the commitment's piece first": enc(user_data[96:]) + enc(user_data[:96]),
        "the commitment's piece replaced": enc(user_data[:96]) + enc(bytes(32)),
        "one piece too few": enc(user_data[:96]),
        "one piece too many": enc(user_data[:96]) + enc(user_data[96:]) + enc(b"\x00"),
    }
    for label, value in pieces.items():
        in_pieces = document(b"\xa1" + claim_name + b"\x5f" + value + stop)
        assert answer(in_pieces) is False, label

    # A name given twice: the last one counts, as in the JSON documents.
    twice: dict[str, tuple[bytes, bool]] = {
        "a header name twice": (
            document(header=b"\xa2" + enc("x") + enc(0) + enc("x") + enc(1)),
            True,
        ),
        "the claim twice, the commitment last": (
            document(b"\xa2" + claim_name + enc(zeros) + claim),
            True,
        ),
        "the claim twice, the commitment first": (
            document(b"\xa2" + claim + claim_name + enc(zeros)),
            False,
        ),
        "the claim twice, the commitment both times": (document(b"\xa2" + claim + claim), True),
        "the claim three times, the commitment in the middle": (
            document(b"\xa3" + claim_name + enc(zeros) + claim + claim_name + enc(zeros)),
            False,
        ),
        "the claim three times, the commitment last": (
            document(b"\xa3" + claim_name + enc(zeros) + claim_name + enc(zeros) + claim),
            True,
        ),
        "another name twice beside the claim": (
            document(b"\xa3" + enc("pcrs") + enc(0) + claim + enc("pcrs") + enc(1)),
            True,
        ),
    }
    for label, (raw, expected) in twice.items():
        assert answer(raw) is expected, label

    # Names that are neither text nor bytes. A real document has them: the
    # measurements under `pcrs` are numbered, and so are COSE's header names.
    odd_names: dict[str, bytes] = {
        "numbered measurements beside the claim": document(
            enc({"pcrs": {0: bytes(48), 1: bytes(48), 2: bytes(48)}, "user_data": user_data})
        ),
        "a number as a name beside the claim": document(b"\xa2" + enc(0) + enc(0) + claim),
        "a negative number as a name": document(b"\xa2" + enc(-1) + enc(0) + claim),
        "a fraction as a name": document(b"\xa2" + enc(1.5) + enc(0) + claim),
        "null as a name": document(b"\xa2" + enc(None) + enc(0) + claim),
        "true as a name": document(b"\xa2" + enc(True) + enc(0) + claim),
        "a list as a name": document(b"\xa2" + enc([1, 2]) + enc(0) + claim),
        "an object as a name": document(b"\xa2" + enc({"a": 1}) + enc(0) + claim),
        "a number as a header name": document(header=enc({1: -35})),
        "a list as a header name": document(header=b"\xa1" + enc([1, 2]) + enc(0)),
        "an object as a header name": document(header=b"\xa1" + enc({"a": 1}) + enc(0)),
    }
    for label, raw in odd_names.items():
        assert answer(raw) is True, label

    def text(raw_text: bytes) -> bytes:
        # A CBOR text string holding exactly these bytes, UTF-8 or not.
        assert len(raw_text) < 24
        return bytes([0x60 + len(raw_text)]) + raw_text

    assert text(b"user_data") == claim_name
    # Text that is not UTF-8, anywhere in either read, makes the document no
    # document. Above all a name is not repaired into `user_data`.
    not_utf8: dict[str, bytes] = {
        "a stray byte after the claim's name": document(
            b"\xa1" + text(b"user_data\xff") + enc(user_data)
        ),
        "a stray byte before the claim's name": document(
            b"\xa1" + text(b"\xffuser_data") + enc(user_data)
        ),
        "a stray byte inside the claim's name": document(
            b"\xa1" + text(b"user\xff_data") + enc(user_data)
        ),
        "half a character after the claim's name": document(
            b"\xa1" + text(b"user_data\xc3") + enc(user_data)
        ),
        "half a surrogate pair after the claim's name": document(
            b"\xa1" + text(b"user_data\xed\xa0\x80") + enc(user_data)
        ),
        "the name's first letter spelled in two bytes": document(
            b"\xa1" + text(b"\xc1\xb5ser_data") + enc(user_data)
        ),
        "another name that is not UTF-8, beside the claim": document(
            b"\xa2" + text(b"\xff") + enc(0) + claim
        ),
        "a value that is not UTF-8, beside the claim": document(
            b"\xa2" + enc("note") + text(b"\xff\xfe") + claim
        ),
        "a header name that is not UTF-8": document(header=b"\xa1" + text(b"\xff") + enc(0)),
        "a header value that is not UTF-8": document(
            header=b"\xa1" + enc("k") + text(b"\xff\xfe")
        ),
    }
    for label, raw in not_utf8.items():
        assert answer(raw) == not_cose, label
    # Text that is UTF-8 is read whatever its characters, and a longer name
    # is another name.
    accented = enc("user_data" + chr(0xE9))
    assert answer(document(b"\xa1" + accented + enc(user_data))) is False
    assert answer(document(b"\xa2" + accented + enc(zeros) + claim)) is True

    # A value the document refers to instead of repeating (CBOR's tags 28
    # and 29): the decoder puts the marked value in its place, and that is
    # what is read. A document may even hold itself.
    marked = b"\xd8\x1c"

    def referred(index: int) -> bytes:
        return b"\xd8\x1d" + enc(index)

    by_reference: dict[str, tuple[bytes, object]] = {
        "the fourth part refers to the first": (
            b"\x84" + marked + enc(b"protected") + b"\xa0" + enc(claims) + referred(0),
            True,
        ),
        "the third part refers to bytes kept in the header": (
            document(header=b"\xa1" + enc(0) + marked + enc(claims), third=referred(0)),
            True,
        ),
        "the third part refers to other bytes kept in the header": (
            document(header=b"\xa1" + enc(0) + marked + enc(other_claims), third=referred(0)),
            False,
        ),
        "the claim's value refers to bytes given earlier": (
            document(b"\xa2" + enc("first") + marked + enc(user_data) + claim_name + referred(0)),
            True,
        ),
        "the claim's value refers to other bytes given earlier": (
            document(b"\xa2" + enc("first") + marked + enc(zeros) + claim_name + referred(0)),
            False,
        ),
        "the document is its own fourth part": (
            marked + b"\x84" + enc(b"protected") + b"\xa0" + enc(claims) + referred(0),
            True,
        ),
        "the header holds itself": (
            document(header=marked + b"\xa1" + enc(0) + referred(0)),
            True,
        ),
        "a list in the header holds itself": (
            document(header=marked + b"\x81" + referred(0)),
            True,
        ),
        "the claims hold themselves": (
            document(marked + b"\xa2" + claim + enc("self") + referred(0)),
            True,
        ),
        "a list in the claims holds itself": (
            document(b"\xa2" + claim + enc("loop") + marked + b"\x81" + referred(0)),
            True,
        ),
        "the fourth part refers to a value never marked": (
            document(fourth=referred(5)),
            not_cose,
        ),
        "the claim's value refers to a value never marked": (
            document(b"\xa1" + claim_name + referred(5)),
            not_cose,
        ),
    }
    for label, (raw, expected) in by_reference.items():
        if isinstance(expected, bool):
            assert answer(raw) is expected, label
        else:
            assert answer(raw) == expected, label

    def nested(depth: int) -> bytes:
        return b"\x81" * depth + b"\x00"

    # Nesting is read as deep as the decoder itself goes and no deeper, in
    # the claims and in the document alike. The decoder is asked where its
    # own limit lies; the reader agrees with it at every depth.
    for where in ("claims", "header"):
        read: list[int] = []
        too_deep: list[int] = []
        for depth in range(1, 1_101):
            if where == "claims":
                asked = b"\xa2" + claim + enc("deep") + nested(depth)
                raw = document(asked)
            else:
                raw = document(header=b"\xa1" + enc("deep") + nested(depth))
                asked = raw
            try:
                cbor2.loads(asked)
            except cbor2.CBORDecodeError:
                too_deep.append(depth)
                assert answer(raw) == not_cose, (where, depth)
            else:
                read.append(depth)
                assert answer(raw) is True, (where, depth)
        assert read and too_deep, where
        assert read == list(range(1, min(too_deep))), where


def test_azure_commitment_skips_a_runtime_value_the_json_decoder_refuses() -> None:
    # An integer of 5,000 digits makes json.loads raise a plain ValueError,
    # not a JSONDecodeError. That runtime value names no key, and a later
    # runtime claim in the same token is still read.
    jwk = _jwk(b"azure-big-int-runtime")
    big_int_document = b'{"x":' + b"1" * 5_000 + b"}"
    with pytest.raises(ValueError) as decoder_error:
        json.loads(big_int_document)
    assert not isinstance(decoder_error.value, json.JSONDecodeError)
    big_int_runtime = base64.b64encode(big_int_document).decode("ascii")
    assert (
        attestation_commits_to_jwk(
            _jwt({"x-ms-runtime": big_int_runtime}), AZURE_ATTESTATION_KIND, jwk
        )
        is False
    )
    token = _jwt(
        {
            "x-ms-runtime": big_int_runtime,
            "runtime_data": {"receipt_key_fp": receipt_key_commitment(jwk).hex()},
        }
    )
    assert attestation_commits_to_jwk(token, AZURE_ATTESTATION_KIND, jwk) is True
    other_jwk = _jwk(b"azure-big-int-runtime-other")
    assert attestation_commits_to_jwk(token, AZURE_ATTESTATION_KIND, other_jwk) is False


def _azure_runtime_document(jwk: dict[str, str]) -> bytes:
    """Runtime JSON naming ``jwk``'s commitment, padded so that its standard
    base64 form has a ``+`` or ``/`` in it and ends with ``=``: the standard
    and the URL-safe spelling then differ, with and without padding."""
    commitment = receipt_key_commitment(jwk).hex()
    for length in range(1, 64):
        # "?" is 0x3F: as the third byte of a group it encodes to "/".
        document = json.dumps({"filler": "?" * length, "receipt_key_fp": commitment}).encode()
        standard = base64.b64encode(document)
        if (b"+" in standard or b"/" in standard) and standard.endswith(b"="):
            return document
    raise AssertionError("no runtime document with the wanted base64 form")


def test_azure_commitment_reads_each_spelling_of_the_runtime_claim() -> None:
    jwk = _jwk(b"azure-runtime-spellings")
    other_jwk = _jwk(b"azure-runtime-spellings-other")
    document = _azure_runtime_document(jwk)
    standard = base64.b64encode(document).decode("ascii")
    url_safe = base64.urlsafe_b64encode(document).decode("ascii")
    assert standard != url_safe and standard.endswith("=")
    spellings: dict[str, object] = {
        "an object": json.loads(document),
        "standard base64 with padding": standard,
        "URL-safe base64 with padding": url_safe,
        "URL-safe base64 without padding": url_safe.rstrip("="),
        # Older behaviour: the URL-safe reader takes "+" and "/" as well, so
        # the standard spelling is read with its padding left off too.
        "standard base64 without padding": standard.rstrip("="),
    }
    assert "+" in standard or "/" in standard
    for claim in ("x-ms-runtime", "runtime_data", "runtimeData"):
        for name, runtime in spellings.items():
            token = _jwt({claim: runtime})
            assert attestation_commits_to_jwk(token, AZURE_ATTESTATION_KIND, jwk) is True, (
                claim,
                name,
            )
            assert attestation_commits_to_jwk(token, AZURE_ATTESTATION_KIND, other_jwk) is False, (
                claim,
                name,
            )


def test_azure_commitment_ignores_a_runtime_claim_that_is_not_an_object() -> None:
    # A runtime claim names a key only as a JSON object, given directly or
    # as base64 of one. Anything else names no key and raises nothing, and a
    # later runtime claim in the same token is still read.
    jwk = _jwk(b"azure-runtime-not-an-object")
    commitment = receipt_key_commitment(jwk).hex()
    names_the_key = {"receipt_key_fp": commitment}

    def encoded(value: object) -> str:
        return base64.b64encode(json.dumps(value).encode()).decode("ascii")

    not_objects: dict[str, object] = {
        "a number": 5,
        "true": True,
        "null": None,
        "a list": ["x"],
        "a list holding the object": [names_the_key],
        "text that is not base64": "receipt_key_fp " + commitment,
        "the commitment itself": commitment,
        # The object as JSON text is not the object and not base64 of it.
        "the object as JSON text": json.dumps(names_the_key),
        "the object as JSON text without spaces": json.dumps(
            names_the_key, separators=(",", ":")
        ),
        "the object as JSON text with a line end": json.dumps(names_the_key) + "\n",
        "base64 of a list holding the object": encoded([names_the_key]),
        "base64 of a string": encoded(commitment),
        "base64 of a number": encoded(5),
        "base64 of null": encoded(None),
        "base64 of base64 of the object": base64.b64encode(encoded(names_the_key).encode()).decode(
            "ascii"
        ),
        # Base64 of the object is read only as exactly that: a decoder that
        # skips what is not base64 would read each of these.
        "base64 with whitespace and punctuation around it": (
            " !@#\n" + encoded(names_the_key) + " !@#\n"
        ),
        "base64 with punctuation before it": "!" + encoded(names_the_key),
        "base64 with punctuation after it": encoded(names_the_key) + "!",
        "base64 with punctuation inside": (
            encoded(names_the_key)[:16] + "!" + encoded(names_the_key)[16:]
        ),
        "base64 with a space before it": " " + encoded(names_the_key),
        "base64 with a space after it": encoded(names_the_key) + " ",
        "base64 without its padding and with a space after it": (
            encoded(names_the_key).rstrip("=") + " "
        ),
        "base64 with three more padding characters": encoded(names_the_key) + "===",
        "base64 without its padding and with four padding characters": (
            encoded(names_the_key).rstrip("=") + "===="
        ),
        "base64 with a line end after it": encoded(names_the_key) + "\n",
        "base64 broken into lines": (
            encoded(names_the_key)[:16] + "\n" + encoded(names_the_key)[16:]
        ),
    }
    for name, runtime in not_objects.items():
        alone = _jwt({"x-ms-runtime": runtime})
        assert attestation_commits_to_jwk(alone, AZURE_ATTESTATION_KIND, jwk) is False, name
        followed = _jwt({"x-ms-runtime": runtime, "runtime_data": names_the_key})
        assert attestation_commits_to_jwk(followed, AZURE_ATTESTATION_KIND, jwk) is True, name
    # Nothing is dropped from either end of the text: not one of the
    # characters str.strip() removes, and not an invisible one.
    unpadded = base64.urlsafe_b64encode(json.dumps(names_the_key).encode()).decode("ascii").rstrip("=")
    assert attestation_commits_to_jwk(_jwt({"x-ms-runtime": unpadded}), AZURE_ATTESTATION_KIND, jwk) is True
    for character in _characters_a_reader_might_drop():
        for text in (encoded(names_the_key), unpadded):
            for runtime in (character + text, text + character):
                how = (hex(ord(character)), runtime.startswith(character), text == unpadded)
                alone = _jwt({"x-ms-runtime": runtime})
                assert attestation_commits_to_jwk(alone, AZURE_ATTESTATION_KIND, jwk) is False, how
                followed = _jwt({"x-ms-runtime": runtime, "runtime_data": names_the_key})
                assert attestation_commits_to_jwk(followed, AZURE_ATTESTATION_KIND, jwk) is True, how
    # Control: the same object, directly and as base64, does name the key.
    for runtime in (names_the_key, encoded(names_the_key)):
        token = _jwt({"x-ms-runtime": runtime})
        assert attestation_commits_to_jwk(token, AZURE_ATTESTATION_KIND, jwk) is True


def test_azure_commitment_reads_only_strings_under_receipt_key_fp() -> None:
    # The Azure field has always been read leniently: lists are flattened,
    # and case and surrounding whitespace are ignored. That is unchanged.
    # What is not a string is skipped, and an object's keys are not values.
    jwk = _jwk(b"azure-receipt-key-fp-shapes")
    commitment = receipt_key_commitment(jwk).hex()

    def answer(value: object) -> bool:
        token = _jwt({"x-ms-runtime": {"receipt_key_fp": value}})
        return attestation_commits_to_jwk(token, AZURE_ATTESTATION_KIND, jwk)

    accepted: dict[str, object] = {
        "the commitment": commitment,
        "in capitals": commitment.upper(),
        "with surrounding whitespace": f" \t{commitment}\n",
        # Whitespace of any kind is trimmed, not only the ASCII kind.
        "with whitespace that is not ASCII around it": f"\u2003{commitment}\u00a0\u2028",
        "in a list": [commitment],
        "in a list beside values that are not strings": [5, None, True, {"x": 1}, commitment, 2.5],
        "in a list inside a list": [[["other"], [commitment]]],
        "after another key's commitment": ["0" * 64, commitment],
    }
    for name, value in accepted.items():
        assert answer(value) is True, name

    # Every character str.strip() removes is trimmed, at either end; an
    # invisible character it does not remove stays part of the value.
    for character in _characters_a_reader_might_drop():
        trimmed = character.isspace()
        for value in (character + commitment, commitment + character, character + commitment + character):
            how = (hex(ord(character)), value.index(commitment), len(value))
            assert answer(value) is trimmed, how
            assert answer(["0" * 64, value]) is trimmed, how

    refused: dict[str, object] = {
        "a number": 5,
        "true": True,
        "null": None,
        "an empty list": [],
        "a list of values that are not strings": [5, None, True, 2.5, {"x": 1}],
        "an object keyed by the commitment": {commitment: 1},
        "a list holding an object keyed by the commitment": [{commitment: 1}],
        "an object holding the commitment under another name": {"value": commitment},
        "the commitment with a character inside changed": commitment[:32] + " " + commitment[33:],
        "a longer string that contains the commitment": "x" + commitment,
        "two commitments in one string": f"{commitment},{commitment}",
        "another key's commitment": "0" * 64,
    }
    for name, value in refused.items():
        assert answer(value) is False, name


def test_azure_commitment_finds_the_value_anywhere_in_a_long_list() -> None:
    # The Azure field is read whole: however many values it lists, however
    # many lists they are spread over, the commitment counts wherever it is.
    jwk = _jwk(b"azure-long-list-key")
    commitment = receipt_key_commitment(jwk).hex()

    def answer(value: object) -> bool:
        token = _jwt({"x-ms-runtime": {"receipt_key_fp": value}})
        return attestation_commits_to_jwk(token, AZURE_ATTESTATION_KIND, jwk)

    for length in _LONG_LIST_LENGTHS:
        fillers = [f"{filler:064x}" for filler in range(length)]
        assert answer(fillers) is False, length
        assert answer([[filler] for filler in fillers]) is False, length
        for index in _long_list_indexes(length):
            values = list(fillers)
            values[index] = commitment
            assert answer(values) is True, (length, index)
            # One list of that many lists, each holding one value.
            assert answer([[value] for value in values]) is True, (length, index)
            # The whole list one level down, after and before another list.
            assert answer([fillers, values]) is True, (length, index)
            assert answer([values, fillers]) is True, (length, index)


def test_azure_commitment_finds_the_claims_anywhere_among_many_others() -> None:
    # The runtime claim and the field inside it are looked up by name
    # through the whole token: after any number of other claims, before
    # them, and inside any one of a long list of objects.
    jwk = _jwk(b"azure-many-claims-key")
    other_jwk = _jwk(b"azure-many-claims-other-key")
    commitment = receipt_key_commitment(jwk).hex()
    names_the_key = {"receipt_key_fp": commitment}

    def commits(payload: dict[str, object]) -> bool:
        token = _jwt(payload)
        assert attestation_commits_to_jwk(token, AZURE_ATTESTATION_KIND, other_jwk) is False
        return attestation_commits_to_jwk(token, AZURE_ATTESTATION_KIND, jwk)

    for length in (11, 12, 101, 1_001, 2_000):
        others = [(f"claim-{number}", number) for number in range(length)]
        assert commits(dict(others)) is False, length
        assert commits({"x-ms-runtime": dict(others)}) is False, length
        objects: list[object] = [{"other": number} for number in range(length)]
        assert commits({"list": objects}) is False, length
        for index in _long_list_indexes(length):
            where = (length, index)
            # The runtime claim among that many top-level claims.
            claims = list(others)
            claims[index] = ("x-ms-runtime", names_the_key)
            assert commits(dict(claims)) is True, where
            # The field among that many fields of the runtime claim.
            fields = list(others)
            fields[index] = ("receipt_key_fp", commitment)
            assert commits({"x-ms-runtime": dict(fields)}) is True, where
            # The runtime claim inside one object of a long list of objects.
            holders = list(objects)
            holders[index] = {"x-ms-runtime": names_the_key}
            assert commits({"list": holders}) is True, where
            # The field inside one object of a long list in the runtime claim.
            holders[index] = names_the_key
            assert commits({"x-ms-runtime": {"list": holders}}) is True, where
            # A runtime claim that is not an object in every other place: the
            # one that is an object is still the one that is read.
            unreadable: list[object] = [{"x-ms-runtime": number} for number in range(length)]
            unreadable[index] = {"x-ms-runtime": names_the_key}
            assert commits({"list": unreadable}) is True, where
            # The field named that many times, the commitment under one name.
            named: list[object] = [{"receipt_key_fp": f"{number:064x}"} for number in range(length)]
            named[index] = names_the_key
            assert commits({"x-ms-runtime": {"list": named}}) is True, where


def test_azure_commitment_reads_the_first_runtime_claim_that_is_an_object() -> None:
    # Unchanged older behaviour, written down: the three spellings are
    # tried in a fixed order whatever order the token has them in, a
    # spelling is taken from the first place it is an object, and what a
    # later runtime claim says is not read.
    jwk = _jwk(b"azure-first-runtime-key")
    commitment = receipt_key_commitment(jwk).hex()
    names_the_key = {"receipt_key_fp": commitment}
    names_another = {"receipt_key_fp": "0" * 64}

    def commits(payload: dict[str, object]) -> bool:
        return attestation_commits_to_jwk(_jwt(payload), AZURE_ATTESTATION_KIND, jwk)

    spellings = ("x-ms-runtime", "runtime_data", "runtimeData")
    for first_index, first in enumerate(spellings):
        for second in spellings[first_index + 1 :]:
            for order in ((first, second), (second, first)):
                payload_kept = {name: names_the_key if name == first else names_another for name in order}
                assert commits(payload_kept) is True, order
                payload_lost = {name: names_another if name == first else names_the_key for name in order}
                assert commits(payload_lost) is False, order
    for length in (2, 11, 12, 101, 1_001):
        # The same spelling in every object of a list: the first one wins.
        first_names_it: list[object] = [{"x-ms-runtime": names_another} for _ in range(length)]
        first_names_it[0] = {"x-ms-runtime": names_the_key}
        assert commits({"list": first_names_it}) is True, length
        for index in _long_list_indexes(length)[1:]:
            later_names_it: list[object] = [{"x-ms-runtime": names_another} for _ in range(length)]
            later_names_it[index] = {"x-ms-runtime": names_the_key}
            assert commits({"list": later_names_it}) is False, (length, index)
    # An object with nothing in it is still the first object: it names no key,
    # and a later runtime claim that does name one is not read. "e30=" and
    # "e30" are base64 of "{}", with and without padding.
    assert base64.b64decode("e30=") == b"{}"
    empty_objects: tuple[object, ...] = ({}, "e30=", "e30")
    for empty in empty_objects:
        assert commits({"x-ms-runtime": empty}) is False, empty
        for later in spellings[1:]:
            assert commits({"x-ms-runtime": empty, later: names_the_key}) is False, (empty, later)
            assert commits({later: names_the_key, "x-ms-runtime": empty}) is False, (empty, later)
        assert commits({"runtime_data": empty, "runtimeData": names_the_key}) is False, empty
        in_a_list: list[object] = [{"x-ms-runtime": empty}, {"x-ms-runtime": names_the_key}]
        assert commits({"list": in_a_list}) is False, empty
        # Control: the other way round, the claim that names the key is first.
        assert commits({"list": list(reversed(in_a_list))}) is True, empty
        assert commits({"x-ms-runtime": names_the_key, "runtime_data": empty}) is True, empty
    # Control: what is not an object at all is passed over (the test above).
    assert commits({"x-ms-runtime": "e3", "runtime_data": names_the_key}) is True
    assert commits({"x-ms-runtime": None, "runtime_data": names_the_key}) is True
    # Inside the runtime claim that is read, every place the field is named counts.
    assert commits({"x-ms-runtime": {"receipt_key_fp": "0" * 64, "more": names_the_key}}) is True
    assert commits({"x-ms-runtime": {"more": names_the_key, "receipt_key_fp": "0" * 64}}) is True
    # "First" is first in the token's own order, depth first: a runtime
    # claim inside an earlier member is read before a top-level one after it.
    assert commits({"other": {"x-ms-runtime": names_another}, "x-ms-runtime": names_the_key}) is False
    assert commits({"other": {"x-ms-runtime": names_the_key}, "x-ms-runtime": names_another}) is True
    assert commits({"x-ms-runtime": names_the_key, "other": {"x-ms-runtime": names_another}}) is True
    assert commits({"x-ms-runtime": names_another, "other": {"x-ms-runtime": names_the_key}}) is False
    deeper: list[object] = [{"deeper": {"x-ms-runtime": names_another}}]
    assert commits({"list": deeper, "x-ms-runtime": names_the_key}) is False
    assert commits({"x-ms-runtime": names_the_key, "list": deeper}) is True


def test_named_claims_are_read_twelve_objects_down_and_no_further() -> None:
    # Unchanged older behaviour, written down: a claim is looked up by name
    # down to twelve levels below the token's own claims, and what lies
    # deeper is not read. A real token is three levels deep at most.
    jwk = _jwk(b"walk-depth-key")
    commitment = receipt_key_commitment(jwk).hex()
    digest = "sha256:" + "ab" * 32
    other = "sha256:" + "cd" * 32

    def under(levels: int, claims: dict[str, object], wrap: str = "object") -> dict[str, object]:
        """``claims`` placed ``levels`` objects (or lists) below the token's claims."""
        node: dict[str, object] = claims
        for _ in range(levels):
            node = {"inner": node} if wrap == "object" else {"inner": [node]}
        return node

    def commits(payload: dict[str, object]) -> bool:
        return attestation_commits_to_jwk(_jwt(payload), AZURE_ATTESTATION_KIND, jwk)

    def digest_of(payload: dict[str, object]) -> str:
        try:
            return gcp_attestation_image_digest(_jwt(payload))
        except ValueError as exc:
            return f"ValueError: {exc}"

    none = "ValueError: GCP attestation must carry exactly one image digest"
    for levels in range(0, 13):
        assert digest_of(under(levels, {"image_digest": digest})) == digest, levels
        assert commits(under(levels, {"x-ms-runtime": {"receipt_key_fp": commitment}})) is True
    for levels in range(1, 13):  # a second digest that deep is still a second digest
        assert digest_of({"image_digest": digest, **under(levels, {"image_digest": other})}) == (
            none
        ), levels
    for levels in (13, 14, 20):
        assert digest_of(under(levels, {"image_digest": digest})) == none, levels
        assert digest_of({"image_digest": digest, **under(levels, {"image_digest": other})}) == (
            digest
        ), levels
        assert commits(under(levels, {"x-ms-runtime": {"receipt_key_fp": commitment}})) is False
    # A list between two objects is a level like an object is.
    for levels in range(0, 7):
        assert digest_of(under(levels, {"image_digest": digest}, wrap="list")) == digest, levels
    for levels in (7, 8, 12):
        assert digest_of(under(levels, {"image_digest": digest}, wrap="list")) == none, levels
    # The field is counted from the runtime claim, not from the token.
    for levels in range(0, 13):
        runtime = under(levels, {"receipt_key_fp": commitment})
        assert commits({"x-ms-runtime": runtime}) is True, levels
        assert commits(under(12, {"x-ms-runtime": runtime})) is True, levels
    for levels in (13, 14, 20):
        assert commits({"x-ms-runtime": under(levels, {"receipt_key_fp": commitment})}) is False


def _other_letter_cases(name: str) -> list[str]:
    cases = {name, name.upper(), name.lower(), name.title(), name.swapcase(), name.capitalize()}
    assert len(cases) >= 3, name
    # Letter case as Unicode case folding has it: a long s is an s and the
    # Kelvin sign is a k.
    cases |= {name.replace("s", "\u017f"), name.replace("k", "\u212a")}
    for spelled in cases:
        assert spelled.casefold() == name.casefold(), spelled
    return sorted(cases)


def _near_names(name: str) -> dict[str, str]:
    """Names that are not ``name`` in any letter case, each one change away."""
    near = {
        "a character added after": name + "x",
        "a character added before": "x" + name,
        "the last character missing": name[:-1],
        "the first character missing": name[1:],
        "only its middle": name[1:-1],
        "written twice": name + name,
        "a space before": " " + name,
        "a space after": name + " ",
        "a tab before and a line end after": "\t" + name + "\n",
        "a no-break space after": name + "\u00a0",
        "a NUL after": name + "\x00",
        "the empty name": "",
        # Not the same letter under case folding, though it has the same capital.
        "a dotless i in place of its first i": name.replace("i", "\u0131", 1),
    }
    assert near["a dotless i in place of its first i"].upper() == name.upper(), name
    for how, other in near.items():
        assert other.casefold() != name.casefold(), how
    return near


def test_named_claims_are_matched_by_their_whole_name_in_any_letter_case() -> None:
    # Unchanged older behaviour, written down: a claim's name is compared
    # whole, ignoring letter case and nothing else. A name that starts
    # with, ends with, contains or is part of the wanted one, or has
    # whitespace around it, is another claim: it is not read, and it does
    # not stand in the way of the claim that is.
    jwk = _jwk(b"claim-name-key")
    commitment = receipt_key_commitment(jwk).hex()
    names_the_key = {"receipt_key_fp": commitment}
    names_another = {"receipt_key_fp": "0" * 64}
    digest = "sha256:" + "ab" * 32
    other = "sha256:" + "cd" * 32
    none = "ValueError: GCP attestation must carry exactly one image digest"

    def commits(payload: dict[str, object]) -> bool:
        return attestation_commits_to_jwk(_jwt(payload), AZURE_ATTESTATION_KIND, jwk)

    def digest_of(payload: dict[str, object]) -> str:
        try:
            return gcp_attestation_image_digest(_jwt(payload))
        except ValueError as exc:
            return f"ValueError: {exc}"

    runtime_names = ("x-ms-runtime", "runtime_data", "runtimeData")
    for runtime_name in runtime_names:
        for spelled in _other_letter_cases(runtime_name):
            assert commits({spelled: names_the_key}) is True, spelled
            assert commits({"outer": [{"inner": {spelled: names_the_key}}]}) is True, spelled
            assert commits({spelled: names_another}) is False, spelled
        for how, near in _near_names(runtime_name).items():
            where = (runtime_name, how)
            assert near.casefold() not in {name.casefold() for name in runtime_names}, where
            assert commits({near: names_the_key}) is False, where
            assert commits({"outer": [{"inner": {near: names_the_key}}]}) is False, where
            assert commits({near: names_another, runtime_name: names_the_key}) is True, where
            assert commits({runtime_name: names_the_key, near: names_another}) is True, where
            assert commits({near: names_the_key, runtime_name: names_another}) is False, where
    # The field inside the runtime claim.
    for spelled in _other_letter_cases("receipt_key_fp"):
        assert commits({"x-ms-runtime": {spelled: commitment}}) is True, spelled
        assert commits({"x-ms-runtime": {"more": [{spelled: commitment}]}}) is True, spelled
        assert commits({"x-ms-runtime": {spelled: "0" * 64}}) is False, spelled
    for how, near in _near_names("receipt_key_fp").items():
        assert commits({"x-ms-runtime": {near: commitment}}) is False, how
        assert commits({"x-ms-runtime": {"more": [{near: commitment}]}}) is False, how
        assert commits({"x-ms-runtime": {near: commitment, "receipt_key_fp": "0" * 64}}) is False, how
        assert commits({"x-ms-runtime": {near: "0" * 64, "receipt_key_fp": commitment}}) is True, how
        assert commits({"x-ms-runtime": {"receipt_key_fp": commitment, near: "0" * 64}}) is True, how
    # The image digest.
    for spelled in _other_letter_cases("image_digest"):
        assert digest_of({spelled: digest}) == digest, spelled
        assert digest_of({"submods": {"container": {spelled: digest}}}) == digest, spelled
        # Under any letter case a second digest is a second digest.
        assert digest_of({"image_digest": digest, "submods": {spelled: other}}) == none, spelled
    for how, near in _near_names("image_digest").items():
        assert digest_of({near: digest}) == none, how
        assert digest_of({"submods": {"container": {near: digest}}}) == none, how
        assert digest_of({"image_digest": digest, near: other}) == digest, how
        assert digest_of({near: other, "image_digest": digest}) == digest, how
        assert (
            digest_of({"submods": {"container": {near: other, "image_digest": digest}}}) == digest
        ), how


@pytest.mark.parametrize("depth", _DEEP_NESTING_DEPTHS)
@pytest.mark.parametrize("form", ["base64-runtime", "inline-runtime"])
@pytest.mark.parametrize("holds", ["the-commitment", "another-value", "nothing"])
def test_azure_commitment_answers_a_deeply_nested_receipt_key_fp_without_recursing(
    depth: int, form: str, holds: str
) -> None:
    # However deep, a nested list is still a list of strings to the Azure
    # check: the answer is the one a shallow list gives, or a clean refusal
    # where the JSON decoder itself gives up. Never a RecursionError.
    jwk = _jwk(b"azure-deep-receipt-key-fp")
    inner = {
        "the-commitment": json.dumps(receipt_key_commitment(jwk).hex()).encode(),
        "another-value": b'"x"',
        "nothing": b"",
    }[holds]
    runtime = b'{"receipt_key_fp":' + _nested(inner, depth) + b"}"
    if form == "base64-runtime":
        payload = json.dumps(
            {"x-ms-runtime": base64.b64encode(runtime).decode("ascii")}
        ).encode()
        decodable = _decoder_accepts(runtime)
    else:
        payload = b'{"x-ms-runtime":' + runtime + b"}"
        decodable = _decoder_accepts(payload)
    token = _raw_jwt(payload)
    shallow_token = _raw_jwt(
        b'{"x-ms-runtime":{"receipt_key_fp":' + _nested(inner, 3) + b"}}"
    )
    shallow_answer = attestation_commits_to_jwk(shallow_token, AZURE_ATTESTATION_KIND, jwk)
    assert shallow_answer is (holds == "the-commitment")
    def deep_answer() -> object:
        try:
            return attestation_commits_to_jwk(token, AZURE_ATTESTATION_KIND, jwk)
        except ValueError as exc:
            return f"ValueError: {exc}"

    if decodable:
        assert _without_recursing(deep_answer) is shallow_answer
    elif form == "base64-runtime":
        # The token parses, its runtime value does not: it names no key.
        assert _without_recursing(deep_answer) is False
    else:
        assert _without_recursing(deep_answer) == (
            "ValueError: attestation is not a valid compact JWT"
        )


@pytest.mark.parametrize("depth", _DEEP_NESTING_DEPTHS)
@pytest.mark.parametrize("place", ["top-level", "container"])
@pytest.mark.parametrize("holds", ["a-digest", "a-malformed-digest", "nothing"])
def test_gcp_image_digest_reads_a_deeply_nested_claim_without_recursing(
    depth: int, place: str, holds: str
) -> None:
    digest = "sha256:" + "ab" * 32
    inner = {
        "a-digest": json.dumps(digest).encode(),
        "a-malformed-digest": b'"sha256:short"',
        "nothing": b"",
    }[holds]

    def token_at(nesting: int) -> tuple[str, bytes]:
        nested = _nested(inner, nesting)
        if place == "top-level":
            payload = b'{"image_digest":' + nested + b"}"
        else:
            payload = b'{"submods":{"container":{"image_digest":' + nested + b"}}}"
        return _raw_jwt(payload), payload

    def answer(token: str) -> str:
        try:
            return gcp_attestation_image_digest(token)
        except ValueError as exc:
            return f"ValueError: {exc}"

    shallow_token, _ = token_at(3)
    shallow_answer = answer(shallow_token)
    assert shallow_answer == {
        "a-digest": digest,
        "a-malformed-digest": "ValueError: GCP attestation image digest is malformed",
        "nothing": "ValueError: GCP attestation must carry exactly one image digest",
    }[holds]
    token, payload = token_at(depth)
    deep_answer = _without_recursing(lambda: answer(token))
    if _decoder_accepts(payload):
        assert deep_answer == shallow_answer
    else:
        assert deep_answer == "ValueError: attestation is not a valid compact JWT"


def test_gcp_image_digest_reads_every_value_however_many_there_are() -> None:
    # One digest named any number of times is that digest. A second one
    # anywhere among them, however far down a list or however many claims
    # away, is two digests, and the token is refused.
    digest = "sha256:" + "ab" * 32
    other = "sha256:" + "cd" * 32
    refusal = "GCP attestation must carry exactly one image digest"

    def refused(payload: dict[str, object]) -> bool:
        with pytest.raises(ValueError) as raised:
            gcp_attestation_image_digest(_jwt(payload))
        return str(raised.value) == refusal

    for length in _LONG_LIST_LENGTHS:
        same = [digest] * length
        objects: list[object] = [{"image_digest": digest} for _ in range(length)]
        others = [(f"claim-{number}", number) for number in range(length)]
        assert gcp_attestation_image_digest(_jwt({"image_digest": same})) == digest
        assert gcp_attestation_image_digest(_jwt({"image_digest": [[value] for value in same]})) == (
            digest
        )
        assert gcp_attestation_image_digest(_jwt({"submods": objects})) == digest
        assert refused(dict(others)), length
        for index in _long_list_indexes(length):
            where = (length, index)
            # The digest among that many other claims.
            claims = list(others)
            claims[index] = ("image_digest", digest)
            assert gcp_attestation_image_digest(_jwt(dict(claims))) == digest, where
            # A second digest among that many other claims, after or before the first.
            claims[index] = ("submods", {"container": {"image_digest": other}})
            assert refused({"image_digest": digest, **dict(claims)}), where
            assert refused({**dict(claims), "image_digest": digest}), where
            # A second digest in one place of a long list of the first.
            values: list[object] = list(same)
            values[index] = other
            assert refused({"image_digest": values}), where
            assert refused({"image_digest": [[value] for value in values]}), where
            # A second digest in one object of a long list of objects.
            holders = list(objects)
            holders[index] = {"image_digest": other}
            assert refused({"submods": holders}), where
            # The only digest in one object of a long list of other objects.
            holders = [{"other": number} for number in range(length)]
            holders[index] = {"image_digest": digest}
            assert gcp_attestation_image_digest(_jwt({"submods": holders})) == digest, where


def test_aws_commitment_check_is_unchanged() -> None:
    jwk = _jwk(b"aws-key")
    other_jwk = _jwk(b"aws-other-key")
    assert attestation_commits_to_jwk(_att(_aws_payload(jwk)), AWS_ATTESTATION_KIND, jwk) is True
    assert (
        attestation_commits_to_jwk(_att(_aws_payload(other_jwk)), AWS_ATTESTATION_KIND, jwk)
        is False
    )


def test_azure_commitment_check_is_unchanged() -> None:
    jwk = _jwk(b"azure-key")
    other_jwk = _jwk(b"azure-other-key")
    assert (
        attestation_commits_to_jwk(_att(_azure_payload(jwk)), AZURE_ATTESTATION_KIND, jwk) is True
    )
    assert (
        attestation_commits_to_jwk(_att(_azure_payload(other_jwk)), AZURE_ATTESTATION_KIND, jwk)
        is False
    )


def test_collector_rejects_old_shape_current_document_while_keeping_new_shape_sibling(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    old_target = collector.ReceiptKeyTarget("api.example", "192.0.2.10")
    new_target = collector.ReceiptKeyTarget("api.example", "192.0.2.11")
    monkeypatch.setattr(
        collector,
        "discover_receipt_keys",
        lambda _settings: collector.ReceiptKeyDiscovery([old_target, new_target]),
    )
    old_jwk = _jwk(b"old-shape-sibling")
    new_jwk = _jwk(b"new-shape-sibling")
    old_payload: dict[str, object] = {
        "kid": _kid(old_jwk),
        "jwk": old_jwk,
        "att": _jwt({"eat_nonce": ["11" * 32, "22" * 32, receipt_key_commitment(old_jwk).hex()]}),
        "att_kind": GCP_ATTESTATION_KIND,
    }
    new_payload = _gcp_payload(new_jwk, marker="new-shape-sibling")
    payloads = {
        old_target.connect_ip: old_payload,
        new_target.connect_ip: new_payload,
    }
    monkeypatch.setattr(
        collector,
        "_fetch_receipt_key",
        lambda target, **_kwargs: payloads[target.connect_ip],
    )
    monkeypatch.setattr(
        collector, "verify_gcp_attestation_chain", lambda _att, **_kwargs: None
    )
    store = InMemoryStore()

    with caplog.at_level(logging.WARNING, logger=collector.__name__):
        result = collector.collect_receipt_keys(
            Settings(environment="test", api_base_url="https://api.example/v1"),
            store=store,
        )

    assert result["discovered"] == 2
    assert result["fetched"] == 2
    assert result["errors"] == 1
    assert result["appended"] == 1
    assert [row.kid for row in store.list_receipt_keys()] == [_kid(new_jwk)]
    assert store.list_receipt_keys(kid=_kid(old_jwk)) == []
    assert "receipt_key_collection_failed" in caplog.text
    assert old_target.connect_ip in caplog.text


def test_collector_skips_old_shape_history_entry_while_storing_new_shape_and_current(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _one_target(monkeypatch)
    jwk = _jwk(b"mixed-history-key")
    current = _gcp_payload(jwk, marker="current")
    old_history_att = _jwt(
        {
            "eat_nonce": ["11" * 32, "22" * 32, receipt_key_commitment(jwk).hex()],
            "marker": "old-history",
        }
    )
    new_history = _gcp_payload(jwk, marker="new-history")
    current["att_history"] = [
        {
            "att": old_history_att,
            "att_kind": GCP_ATTESTATION_KIND,
            "att_sha256": receipt_attestation_sha256(old_history_att, GCP_ATTESTATION_KIND),
        },
        {
            "att": _att(new_history),
            "att_kind": new_history["att_kind"],
            "att_sha256": receipt_attestation_sha256(
                _att(new_history), str(new_history["att_kind"])
            ),
        },
    ]
    monkeypatch.setattr(collector, "_fetch_receipt_key", lambda *_args, **_kwargs: current)
    monkeypatch.setattr(
        collector, "verify_gcp_attestation_chain", lambda _att, **_kwargs: None
    )
    store = InMemoryStore()

    with caplog.at_level(logging.WARNING, logger=collector.__name__):
        result = collector.collect_receipt_keys(
            Settings(environment="test", api_base_url="https://api.example/v1"),
            store=store,
        )

    assert result["appended"] == 2
    assert result["skipped"] == 1
    assert result["errors"] == 0
    assert "receipt_key_history_skipped" in caplog.text
    rows = store.list_receipt_keys(kid=_kid(jwk))
    assert {row.att for row in rows} == {_att(current), _att(new_history)}
    assert old_history_att not in {row.att for row in rows}


def _deep_gcp_jwt(depth: int = 100_000) -> str:
    header = b64url_encode(json.dumps({"alg": "RS256", "kid": "issuer-key"}).encode())
    payload = b64url_encode(b'{"eat_nonce":' + b"[" * depth + b"]" * depth + b"}")
    return f"{header}.{payload}.c2ln"


@pytest.mark.parametrize("segment", ["payload", "header"])
def test_gcp_commitment_raises_value_error_on_deeply_nested_token(segment: str) -> None:
    jwk = _jwk()
    if segment == "payload":
        deep_token = _deep_gcp_jwt(100_000)
    else:
        deep_header = b64url_encode(b'{"alg":' + b"[" * 100_000 + b"]" * 100_000 + b"}")
        payload = b64url_encode(b'{"eat_nonce":[]}')
        deep_token = f"{deep_header}.{payload}.c2ln"
    with pytest.raises(ValueError, match="valid compact JWT"):
        attestation_commits_to_jwk(deep_token, GCP_ATTESTATION_KIND, jwk)


def test_azure_commitment_returns_false_on_deeply_nested_runtime_value() -> None:
    jwk = _jwk(b"azure-deep-runtime")
    deep_runtime = base64.b64encode(
        b'{"receipt_key_fp":' + b"[" * 100_000 + b"]" * 100_000 + b"}"
    ).decode("ascii")
    token = _jwt({"x-ms-runtime": deep_runtime})
    assert attestation_commits_to_jwk(token, AZURE_ATTESTATION_KIND, jwk) is False


def test_collector_skips_deeply_nested_history_entry_while_storing_surrounding_entries(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _one_target(monkeypatch)
    jwk = _jwk(b"deep-history-key")
    current = _gcp_payload(jwk, marker="current")
    older_first = _gcp_payload(jwk, marker="older-first")
    deep_history_att = _deep_gcp_jwt(100_000)
    older_second = _gcp_payload(jwk, marker="older-second")
    current["att_history"] = [
        {
            "att": _att(older_first),
            "att_kind": older_first["att_kind"],
            "att_sha256": receipt_attestation_sha256(
                _att(older_first), str(older_first["att_kind"])
            ),
        },
        {
            "att": deep_history_att,
            "att_kind": GCP_ATTESTATION_KIND,
            "att_sha256": receipt_attestation_sha256(
                deep_history_att, GCP_ATTESTATION_KIND
            ),
        },
        {
            "att": _att(older_second),
            "att_kind": older_second["att_kind"],
            "att_sha256": receipt_attestation_sha256(
                _att(older_second), str(older_second["att_kind"])
            ),
        },
    ]
    monkeypatch.setattr(collector, "_fetch_receipt_key", lambda *_args, **_kwargs: current)
    monkeypatch.setattr(
        collector, "verify_gcp_attestation_chain", lambda _att, **_kwargs: None
    )
    store = InMemoryStore()

    with caplog.at_level(logging.WARNING, logger=collector.__name__):
        result = collector.collect_receipt_keys(
            Settings(environment="test", api_base_url="https://api.example/v1"),
            store=store,
        )

    assert result["appended"] == 3
    assert result["skipped"] == 1
    assert result["errors"] == 0
    assert "receipt_key_history_skipped" in caplog.text
    rows = store.list_receipt_keys(kid=_kid(jwk))
    assert {row.att for row in rows} == {
        _att(current),
        _att(older_first),
        _att(older_second),
    }
    assert deep_history_att not in {row.att for row in rows}


def _unreadable_documents(jwk: dict[str, str]) -> dict[str, tuple[str, str]]:
    """Documents no caller may crash on, by name: (attestation, attestation kind).

    Each is refused by the commitment check, either with ``False`` or with a
    ``ValueError``; none may surface as any other exception.
    """
    labelled = json.dumps("rkv1" + _independent_commitment_hex(jwk)).encode()
    commitment_text = json.dumps(_independent_commitment_hex(jwk)).encode()
    deep_runtime = b'{"receipt_key_fp":' + _nested(b'"x"', 1_500) + b"}"
    aws_claims = {"user_data": bytes(96) + bytes.fromhex(_independent_commitment_hex(jwk))}
    return {
        "gcp-eat-nonce-100000-deep": (
            _raw_jwt(b'{"eat_nonce":' + _nested(b"", 100_000) + b"}"),
            GCP_ATTESTATION_KIND,
        ),
        "gcp-eat-nonce-1500-deep-holding-the-entry": (
            _raw_jwt(b'{"eat_nonce":' + _nested(labelled, 1_500) + b"}"),
            GCP_ATTESTATION_KIND,
        ),
        "gcp-payload-is-a-list": (
            _raw_jwt(b"[" + labelled + b"]"),
            GCP_ATTESTATION_KIND,
        ),
        "gcp-header-is-a-list": (
            _raw_jwt(b'{"eat_nonce":[' + labelled + b"]}", header=b"[]"),
            GCP_ATTESTATION_KIND,
        ),
        "azure-receipt-key-fp-1500-deep-inline": (
            _raw_jwt(b'{"x-ms-runtime":' + deep_runtime + b"}"),
            AZURE_ATTESTATION_KIND,
        ),
        "azure-receipt-key-fp-1500-deep-base64": (
            _jwt({"x-ms-runtime": base64.b64encode(deep_runtime).decode("ascii")}),
            AZURE_ATTESTATION_KIND,
        ),
        "azure-receipt-key-fp-100000-deep-base64": (
            _jwt(
                {
                    "x-ms-runtime": base64.b64encode(
                        b'{"receipt_key_fp":' + _nested(commitment_text, 100_000) + b"}"
                    ).decode("ascii")
                }
            ),
            AZURE_ATTESTATION_KIND,
        ),
        "azure-runtime-with-a-5000-digit-integer": (
            _jwt(
                {
                    "x-ms-runtime": base64.b64encode(
                        b'{"x":' + b"1" * 5_000 + b"}"
                    ).decode("ascii")
                }
            ),
            AZURE_ATTESTATION_KIND,
        ),
        "azure-payload-is-a-list": (
            _raw_jwt(b"[" + commitment_text + b"]"),
            AZURE_ATTESTATION_KIND,
        ),
        "aws-payload-is-a-list-holding-the-claims": (
            b64url_encode(cbor2.dumps([b"protected", {}, cbor2.dumps([aws_claims]), b"signature"])),
            AWS_ATTESTATION_KIND,
        ),
        "aws-third-part-is-the-claims-not-bytes": (
            b64url_encode(cbor2.dumps([b"protected", {}, aws_claims, b"signature"])),
            AWS_ATTESTATION_KIND,
        ),
        "aws-three-parts": (
            b64url_encode(cbor2.dumps([b"protected", {}, cbor2.dumps(aws_claims)])),
            AWS_ATTESTATION_KIND,
        ),
        "aws-document-cut-short": (
            b64url_encode(
                cbor2.dumps([b"protected", {}, cbor2.dumps(aws_claims), b"signature"])[:-1]
            ),
            AWS_ATTESTATION_KIND,
        ),
        "aws-arrays-100000-deep": (
            b64url_encode(b"\x81" * 100_000 + b"\x00"),
            AWS_ATTESTATION_KIND,
        ),
    }


_UNREADABLE_DOCUMENT_NAMES = sorted(_unreadable_documents(_jwk(b"names-only")))


@pytest.mark.parametrize("name", _UNREADABLE_DOCUMENT_NAMES)
def test_commitment_check_refuses_an_unreadable_document_cleanly(name: str) -> None:
    jwk = _jwk(b"unreadable-document-key")
    att, att_kind = _unreadable_documents(jwk)[name]

    def commitment_answer() -> object:
        try:
            return attestation_commits_to_jwk(att, att_kind, jwk)
        except ValueError as exc:
            return f"ValueError: {exc}"

    answer = _without_recursing(commitment_answer)
    assert answer is False or str(answer).startswith(
        ("ValueError: attestation", "ValueError: AWS attestation")
    ), answer
    # The store's own gate says "invalid" and keeps nothing.
    store = InMemoryStore()
    record = ReceiptKey(
        kid=_kid(jwk),
        jwk=jwk,
        att=att,
        att_kind=att_kind,
        plane="api.example",
        first_seen="2026-08-26T00:00:00Z",
        last_seen="2026-08-26T00:00:00Z",
        verified=False,
    )
    assert _without_recursing(lambda: store.observe_receipt_key(record)) == "invalid"
    assert store.list_receipt_keys(kid=_kid(jwk)) == []


@pytest.mark.parametrize("name", _UNREADABLE_DOCUMENT_NAMES)
def test_collector_skips_an_unreadable_history_entry_and_stores_the_entries_after_it(
    name: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _one_target(monkeypatch)
    jwk = _jwk(b"unreadable-history-key")
    current = _gcp_payload(jwk, marker="current")
    older_first = _gcp_payload(jwk, marker="older-first")
    older_second = _gcp_payload(jwk, marker="older-second")
    bad_att, bad_kind = _unreadable_documents(jwk)[name]

    def entry(att: str, att_kind: str) -> dict[str, object]:
        return {
            "att": att,
            "att_kind": att_kind,
            "att_sha256": receipt_attestation_sha256(att, att_kind),
        }

    current["att_history"] = [
        entry(_att(older_first), GCP_ATTESTATION_KIND),
        entry(bad_att, bad_kind),
        entry(_att(older_second), GCP_ATTESTATION_KIND),
    ]
    monkeypatch.setattr(collector, "_fetch_receipt_key", lambda *_args, **_kwargs: current)
    monkeypatch.setattr(
        collector, "verify_gcp_attestation_chain", lambda _att, **_kwargs: None
    )
    store = InMemoryStore()

    with caplog.at_level(logging.WARNING, logger=collector.__name__):
        result = collector.collect_receipt_keys(
            Settings(environment="test", api_base_url="https://api.example/v1"),
            store=store,
        )

    assert result["appended"] == 3
    assert result["skipped"] == 1
    assert result["errors"] == 0
    assert "receipt_key_history_skipped" in caplog.text
    assert "index=1" in caplog.text
    assert "receipt_key_collection_failed" not in caplog.text
    rows = store.list_receipt_keys(kid=_kid(jwk))
    assert {row.att for row in rows} == {
        _att(current),
        _att(older_first),
        _att(older_second),
    }


@pytest.mark.parametrize("name", _UNREADABLE_DOCUMENT_NAMES)
def test_collector_fails_one_instance_on_an_unreadable_current_document_and_keeps_its_sibling(
    name: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bad_target = collector.ReceiptKeyTarget("api.example", "192.0.2.10")
    good_target = collector.ReceiptKeyTarget("api.example", "192.0.2.11")
    monkeypatch.setattr(
        collector,
        "discover_receipt_keys",
        lambda _settings: collector.ReceiptKeyDiscovery([bad_target, good_target]),
    )
    bad_jwk = _jwk(b"unreadable-current-key")
    good_jwk = _jwk(b"readable-sibling-key")
    bad_att, bad_kind = _unreadable_documents(bad_jwk)[name]
    # The bad instance also offers a perfectly good history: none of it is
    # read once its current document is refused.
    bad_history = _gcp_payload(bad_jwk, marker="history-of-the-bad-instance")
    payloads: dict[str, dict[str, object]] = {
        bad_target.connect_ip: {
            "kid": _kid(bad_jwk),
            "jwk": bad_jwk,
            "att": bad_att,
            "att_kind": bad_kind,
            "att_history": [
                {
                    "att": _att(bad_history),
                    "att_kind": GCP_ATTESTATION_KIND,
                    "att_sha256": receipt_attestation_sha256(
                        _att(bad_history), GCP_ATTESTATION_KIND
                    ),
                }
            ],
        },
        good_target.connect_ip: _gcp_payload(good_jwk, marker="sibling"),
    }
    monkeypatch.setattr(
        collector,
        "_fetch_receipt_key",
        lambda target, **_kwargs: payloads[target.connect_ip],
    )
    monkeypatch.setattr(
        collector, "verify_gcp_attestation_chain", lambda _att, **_kwargs: None
    )
    store = InMemoryStore()

    with caplog.at_level(logging.WARNING, logger=collector.__name__):
        result = collector.collect_receipt_keys(
            Settings(environment="test", api_base_url="https://api.example/v1"),
            store=store,
        )

    assert result["discovered"] == 2
    assert result["fetched"] == 2
    assert result["errors"] == 1
    assert result["appended"] == 1
    assert result["skipped"] == 0
    assert [row.kid for row in store.list_receipt_keys()] == [_kid(good_jwk)]
    assert store.list_receipt_keys(kid=_kid(bad_jwk)) == []
    assert "receipt_key_collection_failed" in caplog.text
    assert bad_target.connect_ip in caplog.text
    assert "maximum recursion depth" not in caplog.text


def test_older_claim_helpers_are_unchanged() -> None:
    # Unchanged helpers, written down where a whole document cannot show it:
    # the commitment check gathers what they yield into a set, so their order
    # never reaches a verdict, and no JSON document holds a tuple.
    flatten = receipt_keys_module._flatten_strings
    assert list(flatten("a")) == ["a"]
    assert list(flatten("")) == [""]
    # Each string is yielded as it is: nothing is trimmed from it and no
    # letter in it changes case.
    tab_b_no_break_space = chr(9) + "B" + chr(0xA0)
    long_s = chr(0x17F)
    assert list(flatten([" A ", [tab_b_no_break_space, long_s], "Mixed Case "])) == [
        " A ",
        tab_b_no_break_space,
        long_s,
        "Mixed Case ",
    ]
    nested = ["a", ["b", ["c", 7, None, {"d": "e"}, True], "f"], [], "g"]
    assert list(flatten(nested)) == ["a", "b", "c", "f", "g"]
    assert list(flatten(("a", ["b", ("c", ["d"])], "e"))) == ["a", "b", "c", "d", "e"]
    for not_text in (None, 7, 2.5, True, {"a": "b"}, b"bytes"):
        assert list(flatten(not_text)) == []
    many = [str(number) for number in range(1_200)]
    assert list(flatten(many)) == many
    assert list(flatten([many, [many]])) == many + many

    walk = receipt_keys_module._walk_named_values
    document = {"n": 1, "other": {"N": 2, "list": [{"n": 3}, [{"n": 4}]]}}
    assert list(walk(document, "n")) == [1, 2, 3, 4]
    # Depth first, in the document's own order: what is inside an earlier
    # member comes before a later member, whatever their depths.
    assert list(walk({"other": {"n": 1}, "n": 2}, "n")) == [1, 2]
    assert list(walk({"a": [{"b": {"n": 1}}], "n": 2, "c": {"n": 3}, "N": 4}, "n")) == [1, 2, 3, 4]
    assert list(walk(({"n": 1}, [({"N": 2},)], {"m": ({"n": 3},)}), "n")) == [1, 2, 3]
    assert list(walk("n", "n")) == []
    assert list(walk({"m": "n"}, "n")) == []
    # A name is matched whole, spaces included: nothing is trimmed from the
    # name in the document or from the wanted one.
    assert list(walk({"n": 1}, " n ")) == []
    assert list(walk({" n ": 1}, "n")) == []
    assert list(walk({" n ": 1}, " n ")) == [1]
    assert list(walk({"n" + chr(0xA0): 1, chr(9) + "n": 2, "n ": 3}, "n")) == []
    # A claim of the wanted name is yielded before what is inside it.
    inner = {"n": "inner"}
    assert list(walk({"n": inner}, "n")) == [inner, "inner"]
    # More of them than any short list: 1,200 inside one claim, in order.
    assert list(walk({"holder": [{"n": number} for number in range(1_200)]}, "n")) == list(range(1_200))
    assert list(walk([[{"n": number} for number in range(1_200)]], "n")) == list(range(1_200))
    # A key that is not text is matched by its text form. (No JSON document
    # has such a key.)
    assert list(walk({1: "one", "n": "ok"}, "n")) == ["ok"]
    assert list(walk({1: "one", "n": "ok"}, "1")) == ["one"]
    assert list(walk({None: "nothing", True: "yes"}, "none")) == ["nothing"]
    assert list(walk({None: "nothing", True: "yes"}, "true")) == ["yes"]
    assert list(walk({None: "nothing", False: "no"}, "false")) == ["no"]
    assert list(walk({1.5: "a fraction", 2: "two"}, "1.5")) == ["a fraction"]
    assert list(walk({1.5: "a fraction", 2: "two"}, "2")) == ["two"]
    # Both names are case-folded, the wanted one as well: a long s folds to "s".
    assert "\u017f".casefold() == "s" and "\u017f".lower() == "\u017f"
    assert list(walk({"s": 1}, "\u017f")) == [1]
    assert list(walk({"S": 1}, "\u017f")) == [1]
    assert list(walk({"\u017f": 1}, "s")) == [1]
    assert list(walk({"\u017f": 1}, "S")) == [1]
    # Every container on the way down is one level, a tuple as much as a
    # list or an object: a claim under twelve of any of them is read, under
    # thirteen it is not, and under a mixture the levels add up.
    def under(levels: int, wrap: Callable[[object], object]) -> object:
        node: object = {"n": 1}
        for _ in range(levels):
            node = wrap(node)
        return node

    wraps: dict[str, Callable[[object], object]] = {
        "tuples": lambda inner: (inner,),
        "lists": lambda inner: [inner],
        "objects": lambda inner: {"m": inner},
    }
    for kind, wrap in wraps.items():
        for levels in range(13):
            assert list(walk(under(levels, wrap), "n")) == [1], (kind, levels)
        for levels in (13, 14, 20):
            assert list(walk(under(levels, wrap), "n")) == [], (kind, levels)
        for other_kind, other_wrap in wraps.items():
            assert list(walk(other_wrap(under(11, wrap)), "n")) == [1], (kind, other_kind)
            assert list(walk(other_wrap(under(12, wrap)), "n")) == [], (kind, other_kind)
            assert list(walk(under(6, lambda inner, a=wrap, b=other_wrap: a(b(inner))), "n")) == [1]
            assert list(walk(under(7, lambda inner, a=wrap, b=other_wrap: a(b(inner))), "n")) == []
    # Started from further down than twelve levels, nothing is read.
    assert list(walk({"n": 1}, "n", depth=12)) == [1]
    for too_deep in (13, 14, 15, 100, 1_000):
        assert list(walk({"n": 1}, "n", depth=too_deep)) == [], too_deep

    runtime = receipt_keys_module._azure_runtime
    assert runtime({}) is None
    assert runtime({"x-ms-runtime": "not base64 of JSON", "runtime_data": 7, "runtimeData": [1]}) is None
    assert runtime({"x-ms-runtime": {"a": 1}}) == {"a": 1}
    # An object with nothing in it is an object, given directly or as base64.
    for empty in ({}, "e30=", "e30"):
        assert runtime({"x-ms-runtime": empty}) == {}, empty
        assert runtime({"x-ms-runtime": empty, "runtime_data": {"a": 1}}) == {}, empty
        assert runtime({"runtime_data": {"a": 1}, "x-ms-runtime": empty}) == {}, empty
    decode = receipt_keys_module._decode_json_runtime_value
    assert decode({}) == {} and decode("e30=") == {} and decode("e30") == {}
    assert decode("") is None and decode("{}") is None and decode(None) is None


@pytest.mark.parametrize("kind", [GCP_ATTESTATION_KIND, AZURE_ATTESTATION_KIND])
def test_a_token_that_is_not_three_base64url_json_parts_is_refused_by_one_name(kind: str) -> None:
    jwk = _jwk(b"token-shape-key")
    good = _att(_gcp_payload(jwk)) if kind == GCP_ATTESTATION_KIND else _att(_azure_payload(jwk))
    assert attestation_commits_to_jwk(good, kind, jwk) is True
    header, payload, signature = good.split(".")
    shapes = {
        "nothing": "",
        "only dots": "..",
        "one part": header,
        "two parts": f"{header}.{payload}",
        "four parts": f"{good}.extra",
        "an empty header": f".{payload}.{signature}",
        "an empty payload": f"{header}..{signature}",
        "an empty signature": f"{header}.{payload}.",
        "a space inside the payload": f"{header}.{payload[:4]} {payload[4:]}.{signature}",
        "a line end after the token": good + "\n",
        "a character outside base64url in the header": f"{header[:-1]}*.{payload}.{signature}",
        "a character outside base64url in the payload": f"{header}.{payload[:-1]}!.{signature}",
        "a character outside base64url in the signature": f"{header}.{payload}.{signature[:-1]}$",
        "a payload that is not JSON": f"{header}.{b64url_encode(b'not json')}.{signature}",
        "a payload that is not UTF-8": f"{header}.{b64url_encode(bytes([0x80, 0x81]))}.{signature}",
        "a header that is not UTF-8": f"{b64url_encode(bytes([0x80, 0x81]))}.{payload}.{signature}",
        "a payload that is only a UTF-16 byte-order mark": (
            f"{header}.{b64url_encode(bytes([0xFF, 0xFE]))}.{signature}"
        ),
        "five parts": f"{good}.extra.more",
        "a fourth part that is empty": f"{good}.",
        "an empty part before the token": f".{good}",
        "a space before the token": " " + good,
        "a space after the header": f"{header} .{payload}.{signature}",
        "a line end after the payload": f"{header}.{payload}\n.{signature}",
        "a header that is not JSON": f"{b64url_encode(b'{')}.{payload}.{signature}",
        "a space after the token": good + " ",
        "a tab after the token": good + "\t",
        "a space after the payload": f"{header}.{payload} .{signature}",
        "a space before the payload": f"{header}. {payload}.{signature}",
        "three padding characters after the signature": good + "===",
        "three padding characters after the payload": f"{header}.{payload}===.{signature}",
        "three padding characters after the header": f"{header}===.{payload}.{signature}",
        "four padding characters after the signature": good + "====",
    }
    # The two cases named for it do fail in the UTF-8 decoder, not in the JSON one.
    with pytest.raises(UnicodeDecodeError):
        json.loads(bytes([0x80, 0x81]))
    with pytest.raises(json.JSONDecodeError):
        json.loads(bytes([0xFF, 0xFE]))
    for name, token in shapes.items():
        with pytest.raises(ValueError) as refusal:
            attestation_commits_to_jwk(token, kind, jwk)
        assert str(refusal.value) == "attestation is not a valid compact JWT", name
        if kind == GCP_ATTESTATION_KIND:
            with pytest.raises(ValueError) as refusal:
                gcp_attestation_image_digest(token)
            assert str(refusal.value) == "attestation is not a valid compact JWT", name
    # Nothing is dropped from either end of the token or of a part: not one
    # of the characters str.strip() removes, and not an invisible one.
    for character in _characters_a_reader_might_drop():
        around = {
            "before the header": f"{character}{header}.{payload}.{signature}",
            "after the header": f"{header}{character}.{payload}.{signature}",
            "before the payload": f"{header}.{character}{payload}.{signature}",
            "after the payload": f"{header}.{payload}{character}.{signature}",
            "before the signature": f"{header}.{payload}.{character}{signature}",
            "after the signature": f"{header}.{payload}.{signature}{character}",
        }
        for where, token in around.items():
            how = (hex(ord(character)), where)
            with pytest.raises(ValueError) as refusal:
                attestation_commits_to_jwk(token, kind, jwk)
            assert str(refusal.value) == "attestation is not a valid compact JWT", how
            if kind == GCP_ATTESTATION_KIND:
                with pytest.raises(ValueError) as refusal:
                    gcp_attestation_image_digest(token)
                assert str(refusal.value) == "attestation is not a valid compact JWT", how


def _two_members(name: str, first: object, second: object) -> bytes:
    """A JSON object that holds one name twice, in this order."""
    quoted = json.dumps(name).encode()
    return b"{" + quoted + b":" + json.dumps(first).encode() + b"," + quoted + b":" + json.dumps(second).encode() + b"}"


def test_of_two_json_members_with_one_name_the_last_is_the_one_read() -> None:
    # Unchanged older behaviour, written down: the JSON decoder keeps the
    # last of two members that share a name, in a token's payload and in an
    # Azure runtime document alike. No issuer writes such a document; the
    # point is that the verdict comes from one known member, never from
    # whichever a reader happens to prefer.
    assert json.loads(b'{"a":1,"a":2}') == {"a": 2}
    assert _two_members("a", 1, [2]) == b'{"a":1,"a":[2]}'
    jwk = _jwk(b"two-members-key")
    other = receipt_key_commitment(_jwk(b"two-members-other")).hex()
    commitment = receipt_key_commitment(jwk).hex()
    label = "rkv1" + commitment

    def gcp(first: object, second: object) -> bool:
        token = _raw_jwt(_two_members("eat_nonce", first, second))
        return attestation_commits_to_jwk(token, GCP_ATTESTATION_KIND, jwk)

    assert gcp([label], [commitment]) is False
    assert gcp([commitment], [label]) is True
    assert gcp([label], []) is False
    assert gcp([], [label]) is True
    assert gcp([label], ["rkv1" + other]) is False
    assert gcp(["rkv1" + other], [label]) is True
    assert gcp([label], label) is False
    assert gcp(label, [label]) is True

    def azure(payload: bytes) -> bool:
        return attestation_commits_to_jwk(_raw_jwt(payload), AZURE_ATTESTATION_KIND, jwk)

    names, names_other = {"receipt_key_fp": commitment}, {"receipt_key_fp": other}
    # The runtime claim twice in the payload.
    assert azure(_two_members("x-ms-runtime", names, names_other)) is False
    assert azure(_two_members("x-ms-runtime", names_other, names)) is True
    # The field twice in a runtime object given directly.
    assert azure(b'{"x-ms-runtime":' + _two_members("receipt_key_fp", commitment, other) + b"}") is False
    assert azure(b'{"x-ms-runtime":' + _two_members("receipt_key_fp", other, commitment) + b"}") is True

    # The field twice in a runtime document given as base64.
    def as_base64(document: bytes) -> bytes:
        return json.dumps(base64.b64encode(document).decode("ascii")).encode()

    first_ours = as_base64(_two_members("receipt_key_fp", commitment, other))
    last_ours = as_base64(_two_members("receipt_key_fp", other, commitment))
    assert azure(b'{"x-ms-runtime":' + first_ours + b"}") is False
    assert azure(b'{"x-ms-runtime":' + last_ours + b"}") is True

    # The image digest twice.
    one, two = "sha256:" + "ab" * 32, "sha256:" + "cd" * 32
    assert gcp_attestation_image_digest(_raw_jwt(_two_members("image_digest", one, two))) == two
    assert gcp_attestation_image_digest(_raw_jwt(_two_members("image_digest", two, one))) == one


def test_of_two_header_members_with_one_name_the_last_is_the_one_read() -> None:
    # Unchanged older behaviour, written down: in a token's header too the
    # JSON decoder keeps the last of two members that share a name. The
    # header names the algorithm and the issuer's key, so this is shown
    # through the chain verifier with a real signature: the same signed
    # token verifies or not by which member comes last.
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = 1_777_000_000
    claims: dict[str, object] = {
        "iss": GCP_ISSUER,
        "aud": GCP_AUDIENCE,
        "iat": now - 10,
        "nbf": now - 10,
        "exp": now + 60,
        "dbgstat": "disabled-since-boot",
    }
    _plain, jwks = _signed_gcp_jwt(private_key, claims)

    def signed(header: bytes) -> str:
        header_segment = b64url_encode(header)
        payload_segment = b64url_encode(json.dumps(claims).encode())
        signing_input = f"{header_segment}.{payload_segment}".encode()
        signature = private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
        return f"{header_segment}.{payload_segment}.{b64url_encode(signature)}"

    def header_with(first: bytes, second: bytes, rest: bytes) -> bytes:
        return b"{" + first + b"," + second + b"," + rest + b"}"

    kid, alg = b'"kid":"issuer-key"', b'"alg":"RS256"'
    verify_gcp_attestation_chain(signed(b"{" + alg + b"," + kid + b"}"), now=now, jwks=jwks)
    accepted = {
        "the algorithm, the right one last": header_with(b'"alg":"none"', alg, kid),
        "the algorithm twice the same": header_with(alg, alg, kid),
        "the key, the right one last": header_with(b'"kid":"another-key"', kid, alg),
        "the key, an empty one first": header_with(b'"kid":""', kid, alg),
        "the key, a number first": header_with(b'"kid":7', kid, alg),
    }
    for name, header in accepted.items():
        assert json.loads(header) == {"alg": "RS256", "kid": "issuer-key"}, name
        parsed_header, _payload, _signing_input, _signature = receipt_keys_module._parse_jwt(signed(header))
        assert parsed_header == {"alg": "RS256", "kid": "issuer-key"}, name
        verify_gcp_attestation_chain(signed(header), now=now, jwks=jwks)
    refused = {
        "the algorithm, another one last": (header_with(alg, b'"alg":"none"', kid), "algorithm is not RS256"),
        "the algorithm, a number last": (header_with(alg, b'"alg":256', kid), "algorithm is not RS256"),
        "the key, another one last": (
            header_with(kid, b'"kid":"another-key"', alg),
            "kid is absent from issuer JWKS",
        ),
        "the key, an empty one last": (header_with(kid, b'"kid":""', alg), "has no kid"),
        "the key, a number last": (header_with(kid, b'"kid":7', alg), "has no kid"),
    }
    for name, (header, message) in refused.items():
        with pytest.raises(ValueError) as refusal:
            verify_gcp_attestation_chain(signed(header), now=now, jwks=jwks)
        assert message in str(refusal.value), name


def test_json_numbers_in_a_token_or_a_runtime_document_are_read_as_python_reads_them() -> None:
    # Unchanged older behaviour, written down: a number in a claim the rule
    # does not look at is read by Python's JSON decoder and changes nothing.
    # A fraction, an exponent, a number too large for a float and the three
    # constants the decoder takes (NaN and the infinities) are all read. An
    # INTEGER with more digits than Python turns into a number is not: the
    # decoder refuses it, so a token that holds one is no token, and an
    # Azure runtime document that holds one names no key.
    import sys as _sys

    limit = _sys.get_int_max_str_digits()
    assert limit, "this interpreter reads integers of any length: the refusals below would pin nothing"
    huge = b"9" * (limit + 700)
    under = b"9" * (limit - 300)
    with pytest.raises(ValueError):
        json.loads(b'{"n":' + huge + b"}")
    assert isinstance(json.loads(b'{"n":' + under + b"}")["n"], int)
    assert json.loads(b'{"n":' + huge + b".5}")["n"] == float("inf")

    jwk = _jwk(b"json-numbers-key")
    commitment = receipt_key_commitment(jwk).hex()
    label = "rkv1" + commitment
    read = (
        b"0", b"-1", b"1.5", b"-0.0", b"1e3", b"1E-3", b"1.5e300", b"1e999", b"-1e999",
        b"NaN", b"Infinity", b"-Infinity", under, b"-" + under, huge + b".5", huge + b"e0",
    )
    not_read = (huge, b"-" + huge)
    plain_header = b'{"alg":"RS256","kid":"issuer-key"}'

    def header_with(number: bytes) -> bytes:
        return b'{"alg":"RS256","kid":"issuer-key","unrelated":' + number + b"}"

    def gcp_payload(number: bytes) -> bytes:
        entries = json.dumps([commitment, label]).encode()
        return b'{"unrelated":' + number + b',"eat_nonce":' + entries + b',"image_digest":"sha256:' + b"ab" * 32 + b'"}'

    def gcp(payload: bytes, header: bytes) -> bool:
        return attestation_commits_to_jwk(_raw_jwt(payload, header=header), GCP_ATTESTATION_KIND, jwk)

    for number in read:
        assert gcp(gcp_payload(number), plain_header) is True, number[:24]
        assert gcp(gcp_payload(b"0"), header_with(number)) is True, number[:24]
        digest = gcp_attestation_image_digest(_raw_jwt(gcp_payload(number), header=header_with(number)))
        assert digest == "sha256:" + "ab" * 32, number[:24]
    for number in not_read:
        for payload, header in (
            (gcp_payload(number), plain_header),
            (gcp_payload(b"0"), header_with(number)),
        ):
            with pytest.raises(ValueError) as refusal:
                gcp(payload, header)
            assert str(refusal.value) == "attestation is not a valid compact JWT", number[:24]
            with pytest.raises(ValueError) as refusal:
                gcp_attestation_image_digest(_raw_jwt(payload, header=header))
            assert str(refusal.value) == "attestation is not a valid compact JWT", number[:24]

    # Azure: the runtime document given as base64 is decoded on its own, and
    # the same holds for it. A document that holds such an integer names no
    # key, and a later runtime claim in the same token is still read.
    def runtime_document(number: bytes) -> bytes:
        return b'{"unrelated":' + number + b',"receipt_key_fp":"' + commitment.encode() + b'"}'

    def azure(payload: bytes) -> bool:
        return attestation_commits_to_jwk(_raw_jwt(payload), AZURE_ATTESTATION_KIND, jwk)

    def quoted_base64(document: bytes) -> bytes:
        return json.dumps(base64.b64encode(document).decode("ascii")).encode()

    for number in read:
        assert azure(b'{"x-ms-runtime":' + quoted_base64(runtime_document(number)) + b"}") is True, number[:24]
        assert azure(b'{"x-ms-runtime":' + runtime_document(number) + b"}") is True, number[:24]
    for number in not_read:
        refused_document = quoted_base64(runtime_document(number))
        assert azure(b'{"x-ms-runtime":' + refused_document + b"}") is False, number[:24]
        later = quoted_base64(runtime_document(b"0"))
        assert azure(b'{"x-ms-runtime":' + refused_document + b',"runtime_data":' + later + b"}") is True
        # Given inline, the integer is in the token's own payload: no token.
        with pytest.raises(ValueError) as refusal:
            azure(b'{"x-ms-runtime":' + runtime_document(number) + b"}")
        assert str(refusal.value) == "attestation is not a valid compact JWT", number[:24]

    # The value and the type each of those numbers is read as, pinned
    # directly: every answer above would stay the same if a number were read
    # as text or as another kind of number, so the answers do not show it.
    # `repr` tells NaN from a number and -0.0 from 0.0.
    def read_as(value: object) -> tuple[type, str]:
        return type(value), repr(value)

    expected_as: dict[bytes, tuple[type, str]] = {
        b"0": (int, "0"),
        b"-1": (int, "-1"),
        b"1.5": (float, "1.5"),
        b"-0.0": (float, "-0.0"),
        b"1e3": (float, "1000.0"),
        b"1E-3": (float, "0.001"),
        b"1.5e300": (float, "1.5e+300"),
        b"1e999": (float, "inf"),
        b"-1e999": (float, "-inf"),
        b"NaN": (float, "nan"),
        b"Infinity": (float, "inf"),
        b"-Infinity": (float, "-inf"),
        under: (int, under.decode("ascii")),
        b"-" + under: (int, "-" + under.decode("ascii")),
        huge + b".5": (float, "inf"),
        huge + b"e0": (float, "inf"),
    }
    assert set(expected_as) == set(read)
    for number, expected in expected_as.items():
        parsed_header, parsed_payload, _signing_input, _signature = receipt_keys_module._parse_jwt(
            _raw_jwt(gcp_payload(number), header=header_with(number))
        )
        assert read_as(parsed_header["unrelated"]) == expected, number[:24]
        assert read_as(parsed_payload["unrelated"]) == expected, number[:24]
        # Azure: the runtime document, decoded on its own from base64 text.
        for text in (
            base64.b64encode(runtime_document(number)).decode("ascii"),
            b64url_encode(runtime_document(number)),
        ):
            document = receipt_keys_module._decode_json_runtime_value(text)
            assert read_as(document["unrelated"]) == expected, number[:24]
            assert document["receipt_key_fp"] == commitment, number[:24]
    # One short token spelled out: its payload is {"n":1.5}.
    spelled = receipt_keys_module._parse_jwt("e30.eyJuIjoxLjV9.c2ln")
    assert spelled[0] == {} and read_as(spelled[1]["n"]) == (float, "1.5") and list(spelled[1]) == ["n"]


def test_a_signed_token_may_give_its_times_as_fractions_and_they_are_read_as_fractions() -> None:
    # Unchanged older behaviour, written down, with real signatures: the
    # chain verifier takes `exp`, `nbf` and `iat` as JSON numbers, a fraction
    # included, and compares the fraction as it stands: it is not cut off,
    # not rounded and not read as text. Each refusal below sits half a second
    # past its limit, each acceptance half a second inside it.
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = 1_777_000_000
    skew = receipt_keys_module.GCP_CLOCK_SKEW_SECONDS
    assert isinstance(skew, int) and skew > 1
    # Five minutes each way, written down: a longer allowance keeps an
    # expired token acceptable for longer.
    assert type(skew) is int and skew == 300

    def verify(
        at: float = now,
        *,
        allow_expired: bool = False,
        without: tuple[str, ...] = (),
        **times: object,
    ) -> None:
        claims: dict[str, object] = {
            "iss": GCP_ISSUER,
            "aud": GCP_AUDIENCE,
            "iat": now - 10,
            "nbf": now - 10,
            "exp": now + 60,
            "dbgstat": "disabled-since-boot",
        }
        claims.update(times)
        for name in without:
            del claims[name]
        token, jwks = _signed_gcp_jwt(private_key, claims)
        _header, payload, _signing_input, _signature = receipt_keys_module._parse_jwt(token)
        for name in without:
            assert name not in payload, name
        for name, value in times.items():
            # By `repr`, which tells NaN from a number.
            assert type(payload[name]) is type(value) and repr(payload[name]) == repr(value), name
        verify_gcp_attestation_chain(token, now=at, jwks=jwks, allow_expired=allow_expired)

    verify()
    verify(exp=now + 60.5, nbf=now - 10.5, iat=now - 10.25)
    verify(exp=now - skew + 0.5)
    verify(exp=float(now - skew))
    verify(nbf=now + skew - 0.5)
    verify(nbf=float(now + skew))
    verify(iat=now + skew - 0.5)
    verify(iat=float(now + skew))
    # `nbf` and `iat` may be null: that is read as the claim being absent.
    verify(nbf=None)
    verify(iat=None)
    verify(nbf=None, iat=None)
    # A token that does not have the claim at all is read the same way,
    # whichever way the verifier is called. `exp` is the one time a token
    # must have.
    for allow in (False, True):
        verify(allow_expired=allow, without=("nbf",))
        verify(allow_expired=allow, without=("iat",))
        verify(allow_expired=allow, without=("nbf", "iat"))
        for missing in (("exp",), ("exp", "nbf", "iat")):
            with pytest.raises(ValueError) as no_exp:
                verify(allow_expired=allow, without=missing)
            assert str(no_exp.value) == "GCP attestation JWT has no numeric exp", (allow, missing)
    # Nought and one are numbers here; false and true (below) are not.
    verify(nbf=0)
    verify(iat=0)
    verify(nbf=1, iat=1)
    refused: dict[str, tuple[dict[str, object], str]] = {
        "expired by half a second": ({"exp": now - skew - 0.5}, "GCP attestation JWT is expired"),
        "valid from half a second later": ({"nbf": now + skew + 0.5}, "GCP attestation JWT is not valid yet"),
        "issued half a second later": ({"iat": now + skew + 0.5}, "GCP attestation JWT was issued in the future"),
        "a time given as text": ({"exp": str(now + 60)}, "GCP attestation JWT has no numeric exp"),
        "a fraction given as text": ({"exp": str(now + 60.5)}, "GCP attestation JWT has no numeric exp"),
        "nbf given as text": ({"nbf": str(now - 10.5)}, "GCP attestation JWT has a non-numeric nbf"),
        "iat given as text": ({"iat": str(now - 10.25)}, "GCP attestation JWT has a non-numeric iat"),
        # True and false are no numbers here, and `exp` may not be null.
        "exp given as true": ({"exp": True}, "GCP attestation JWT has no numeric exp"),
        "exp given as false": ({"exp": False}, "GCP attestation JWT has no numeric exp"),
        "exp given as null": ({"exp": None}, "GCP attestation JWT has no numeric exp"),
        "nbf given as true": ({"nbf": True}, "GCP attestation JWT has a non-numeric nbf"),
        "nbf given as false": ({"nbf": False}, "GCP attestation JWT has a non-numeric nbf"),
        "iat given as true": ({"iat": True}, "GCP attestation JWT has a non-numeric iat"),
        "iat given as false": ({"iat": False}, "GCP attestation JWT has a non-numeric iat"),
        # Nought and one are numbers: a time long past, not a missing one.
        "exp given as nought": ({"exp": 0}, "GCP attestation JWT is expired"),
        "exp given as one": ({"exp": 1}, "GCP attestation JWT is expired"),
    }
    for name, (times, message) in refused.items():
        with pytest.raises(ValueError) as refusal:
            verify(**times)
        assert str(refusal.value) == message, name

    # The collector's way of calling (`allow_expired=True`) lifts the expiry
    # limit and nothing else. A token that ran out half a second or half a
    # century before the allowance is then accepted, and so is `exp` nought
    # or one; every other refusal above stands word for word, the ones about
    # what `exp` is included (false is not nought and true is not one).
    verify(allow_expired=True)
    verify(allow_expired=True, exp=now - 50 * 365 * 86_400)
    lifted: list[str] = []
    for name, (times, message) in refused.items():
        if message == "GCP attestation JWT is expired":
            lifted.append(name)
            verify(allow_expired=True, **times)
            continue
        with pytest.raises(ValueError) as refusal:
            verify(allow_expired=True, **times)
        assert str(refusal.value) == message, name
    assert lifted == ["expired by half a second", "exp given as nought", "exp given as one"]

    # Not rules to lean on, only what the code does today with numbers no
    # real token carries (JSON as Python reads it has NaN and the two
    # infinities). Each time is made a float and then compared:
    # - NaN is neither earlier nor later than anything, so a token whose
    #   `exp`, `nbf` or `iat` is NaN is accepted, and one whose `exp` is NaN
    #   never runs out;
    # - an endless `exp` never runs out, and an `nbf` or `iat` endlessly far
    #   back is in the past; the other way round each is refused like any
    #   other time on that side of the limit.
    nan, endless = float("nan"), float("inf")
    for allow in (False, True):
        verify(allow_expired=allow, exp=nan)
        verify(allow_expired=allow, nbf=nan)
        verify(allow_expired=allow, iat=nan)
        verify(allow_expired=allow, exp=nan, nbf=nan, iat=nan)
        verify(allow_expired=allow, exp=endless)
        verify(allow_expired=allow, nbf=-endless)
        verify(allow_expired=allow, iat=-endless)
        verify(allow_expired=allow, exp=endless, nbf=-endless, iat=-endless)
        endless_refusals: dict[str, tuple[dict[str, object], str]] = {
            "valid from never": ({"nbf": endless}, "GCP attestation JWT is not valid yet"),
            "issued never": ({"iat": endless}, "GCP attestation JWT was issued in the future"),
        }
        for name, (times, message) in endless_refusals.items():
            with pytest.raises(ValueError) as refusal:
                verify(allow_expired=allow, **times)
            assert str(refusal.value) == message, (name, allow)
    with pytest.raises(ValueError) as refusal:
        verify(exp=-endless)
    assert str(refusal.value) == "GCP attestation JWT is expired"
    verify(allow_expired=True, exp=-endless)
    # - a whole number too large for a float is not refused with a
    #   ValueError: making it a float raises OverflowError. `exp` is made a
    #   float only where expiry is checked, so the collector's way of
    #   calling takes such an `exp`, and never such an `nbf` or `iat`. The
    #   largest power of two a float holds is read like any other time.
    fits, too_large = 2**1023, 2**1024
    assert float(fits) == fits
    with pytest.raises(OverflowError):
        float(too_large)
    for allow in (False, True):
        verify(allow_expired=allow, exp=fits)
        verify(allow_expired=allow, nbf=-fits, iat=-fits)
        for name, message in (
            ("nbf", "GCP attestation JWT is not valid yet"),
            ("iat", "GCP attestation JWT was issued in the future"),
        ):
            with pytest.raises(ValueError) as refusal:
                verify(allow_expired=allow, **{name: fits})
            assert str(refusal.value) == message, (name, allow)
            for number in (too_large, -too_large, 10**400, -(10**400)):
                with pytest.raises(OverflowError):
                    verify(allow_expired=allow, **{name: number})
    for number in (too_large, -too_large, 10**400, -(10**400)):
        with pytest.raises(OverflowError):
            verify(exp=number)
        verify(allow_expired=True, exp=number)
    with pytest.raises(ValueError) as refusal:
        verify(exp=-fits)
    assert str(refusal.value) == "GCP attestation JWT is expired"

    # The clock is a fraction too (it is the machine's own time when none
    # is given), and it is compared as one: a quarter of a second past the
    # whole second decides each of these.
    clock = now + 0.25
    verify(clock, exp=now - skew + 0.5)
    verify(clock, exp=now - skew + 0.25)
    verify(clock, nbf=now + skew + 0.125)
    verify(clock, nbf=now + skew + 0.25)
    verify(clock, iat=now + skew + 0.125)
    verify(clock, iat=now + skew + 0.25)
    by_the_clock: dict[str, tuple[dict[str, object], str]] = {
        "expired an eighth of a second ago": ({"exp": now - skew + 0.125}, "GCP attestation JWT is expired"),
        "expired on a whole second": ({"exp": now - skew}, "GCP attestation JWT is expired"),
        "valid from a quarter of a second later": ({"nbf": now + skew + 0.5}, "GCP attestation JWT is not valid yet"),
        "valid from the next whole second": ({"nbf": now + skew + 1}, "GCP attestation JWT is not valid yet"),
        "issued a quarter of a second later": ({"iat": now + skew + 0.5}, "GCP attestation JWT was issued in the future"),
        "issued in the next whole second": ({"iat": now + skew + 1}, "GCP attestation JWT was issued in the future"),
    }
    for name, (times, message) in by_the_clock.items():
        with pytest.raises(ValueError) as refusal:
            verify(clock, **times)
        assert str(refusal.value) == message, name


def test_base64_reader_names_whitespace_and_reads_both_alphabets_in_one_text() -> None:
    # Unchanged older behaviour, written down, for the one reader every
    # base64 text here goes through. It refuses an empty text, and a text
    # with whitespace anywhere in it, under one message; every other text it
    # cannot read, under another. A key's `x` shows which (the token and
    # document readers put their own message over both).
    read = receipt_keys_module.b64url_decode
    whitespace = "ValueError: empty or whitespace-bearing base64url value"
    invalid = "ValueError: invalid base64url value"

    def answer(text: str) -> bytes | str:
        try:
            return read(text)
        except ValueError as exc:
            return f"ValueError: {exc}"

    three = bytes([0xFB, 0xFF, 0xBF])
    assert answer("-_-_") == three and answer("-_-_" * 3) == three * 3
    assert answer("") == whitespace
    key = _jwk(b"base64-reader-key")
    x = str(key["x"])
    assert len(x) == 43 and answer(x) == base64.urlsafe_b64decode(x + "=")
    for character in _characters_a_reader_might_drop():
        code = hex(ord(character))
        expected = whitespace if character.isspace() else invalid
        places = {
            "alone": character,
            "three of it": character * 3,
            "first": character + "-_-_",
            "last": "-_-_" + character,
            "second": "-" + character + "_-_",
            "in the middle": "-_" + character + "-_",
            "last but one": "-_-" + character + "_",
            "deep in a long text": "-_-_" * 40 + character + "-_-_" * 40,
            "first of a key": character + x,
            "last of a key": x + character,
            "in the middle of a key": x[:21] + character + x[21:],
        }
        for place, text in places.items():
            assert answer(text) == expected, (code, place)
        # The key readers hand the reader's message on as it is.
        for text in (character + x, x + character, x[:21] + character + x[21:]):
            with pytest.raises(ValueError) as refusal:
                receipt_key_commitment({**key, "x": text})
            assert f"ValueError: {refusal.value}" == expected, code
    # Padding belongs at the end and nowhere else: before the text or
    # inside it, it is not passed over.
    for text in ("=", "==", "===", "====", "=-_-_", "==-_-_", "-=_-_", "-_=-_", "-_-=_", "-_-_=-_-_", "=" + x, x[:21] + "=" + x[21:]):
        assert answer(text) == invalid, text
    # The two alphabets may be mixed in one text: at each place either
    # spelling of the character is read.
    spellings = [a + b + c + d for a in "-+" for b in "_/" for c in "-+" for d in "_/"]
    assert len(set(spellings)) == 16 and "-_-_" in spellings and "+/+/" in spellings
    for spelling in spellings:
        assert answer(spelling) == three, spelling
        assert answer(spelling + "-_-_") == three * 2 and answer("+/+/" + spelling) == three * 2, spelling
    # Not a rule to lean on, only what the reader does today: where a
    # text's last character carries more bits than its bytes need, the bits
    # left over are not looked at, so sixteen two-character texts read as
    # one byte and four three-character texts as two.
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    assert len(alphabet) == 64 and all(b64url_encode(bytes([place << 2]))[0] == alphabet[place] for place in range(64))
    assert b64url_encode(b"a") == "YQ" and b64url_encode(b"ab") == "YWI"
    one_byte = ["Y" + alphabet[alphabet.index("Q") + spare] for spare in range(16)]
    two_bytes = ["YW" + alphabet[alphabet.index("I") + spare] for spare in range(4)]
    assert one_byte[0] == "YQ" and one_byte[1] == "YR" and len(set(one_byte)) == 16
    assert two_bytes[0] == "YWI" and len(set(two_bytes)) == 4
    for text in one_byte:
        assert answer(text) == b"a" and answer(text + "==") == b"a" and answer(text + "=") == b"a", text
    for text in two_bytes:
        assert answer(text) == b"ab" and answer(text + "=") == b"ab", text
    # A character more is another text: the next one on from the sixteen
    # (or the four) is another byte.
    assert answer("Y" + alphabet[alphabet.index("Q") + 16]) == b"b"
    assert answer("YW" + alphabet[alphabet.index("I") + 4]) == b"ac"


def _decoder_that_passes_surplus_padding_over() -> Callable[..., bytes]:
    """A stand-in for ``binascii.a2b_base64`` that takes any number of "=" at
    the end of its text.

    Python releases differ on "=" characters that follow a whole number of
    base64 groups: the strict decoder of CPython 3.12.3 passes them over,
    and that of 3.12.13 refuses them. This one passes over every surplus
    "=", so that whatever refuses them in a test is the reader itself.
    """
    real = binascii.a2b_base64

    def decode(data: Any, /, *, strict_mode: bool = False) -> bytes:
        text = data.encode("ascii") if isinstance(data, str) else bytes(data)
        body = text.rstrip(b"=")
        return real(body + b"=" * (-len(body) % 4), strict_mode=strict_mode)

    return decode


_EITHER_DECODER = pytest.mark.parametrize(
    "lenient_decoder",
    [False, True],
    ids=["the-interpreters-own-decoder", "a-decoder-that-passes-surplus-padding-over"],
)


@_EITHER_DECODER
def test_base64_is_read_in_either_alphabet_with_all_some_or_none_of_its_padding(
    monkeypatch: pytest.MonkeyPatch, lenient_decoder: bool
) -> None:
    # Wherever base64 is read (the three parts of a token, an AWS document,
    # an Azure runtime value given as text) the text may be in the URL-safe
    # or in the standard alphabet, and may carry all, some or none of the
    # padding its length calls for. More padding than that is refused, and
    # by the reader itself: the answers below are the same when the
    # interpreter's decoder would pass surplus padding over.
    if lenient_decoder:
        monkeypatch.setattr(binascii, "a2b_base64", _decoder_that_passes_surplus_padding_over())
        assert base64.b64decode("YWJj====", validate=True) == b"abc"
    jwk = _jwk(b"base64-spellings-key")
    other_jwk = _jwk(b"base64-spellings-other")
    commitment = receipt_key_commitment(jwk)
    digest = "sha256:" + "ab" * 32
    # As the third byte of a group ">" (0x3E) encodes to "+" ("-") and "?"
    # (0x3F) to "/" ("_"): a run of the two puts both characters, in either
    # alphabet, into every text below.
    header_bytes = _shaped_for_base64(
        lambda length: json.dumps({"alg": "RS256", "kid": "issuer-key", "pad": ">?" * length}).encode()
    )
    signature_bytes = _shaped_for_base64(lambda length: bytes([0xFB, 0xFF, 0xBF]) * length + bytes([0xFB]))
    payloads = {
        GCP_ATTESTATION_KIND: _shaped_for_base64(
            lambda length: json.dumps(
                {"pad": ">?" * length, "eat_nonce": ["rkv1" + commitment.hex()], "image_digest": digest}
            ).encode()
        ),
        AZURE_ATTESTATION_KIND: _shaped_for_base64(
            lambda length: json.dumps(
                {"pad": ">?" * length, "x-ms-runtime": {"receipt_key_fp": commitment.hex()}}
            ).encode()
        ),
    }
    for kind, payload_bytes in payloads.items():
        for header_name, header in _base64_spellings(header_bytes).items():
            for payload_name, payload in _base64_spellings(payload_bytes).items():
                for signature_name, signature in _base64_spellings(signature_bytes).items():
                    how = (kind, header_name, payload_name, signature_name)
                    token = f"{header}.{payload}.{signature}"
                    assert attestation_commits_to_jwk(token, kind, jwk) is True, how
                    assert attestation_commits_to_jwk(token, kind, other_jwk) is False, how
                    if kind == GCP_ATTESTATION_KIND:
                        assert gcp_attestation_image_digest(token) == digest, how
                    # The parts are decoded, and the signed bytes are the
                    # first two parts exactly as they were given.
                    assert receipt_keys_module._parse_jwt(token) == (
                        json.loads(header_bytes),
                        json.loads(payload_bytes),
                        f"{header}.{payload}".encode("ascii"),
                        signature_bytes,
                    ), how

    # An AWS document.
    aws_bytes = _shaped_for_base64(
        lambda length: cbor2.dumps(
            [b"protected", {}, cbor2.dumps({"user_data": bytes(96) + commitment}), b">?" * length]
        )
    )
    for name, document in _base64_spellings(aws_bytes).items():
        assert attestation_commits_to_jwk(document, AWS_ATTESTATION_KIND, jwk) is True, name
        assert attestation_commits_to_jwk(document, AWS_ATTESTATION_KIND, other_jwk) is False, name

    # An Azure runtime value given as text.
    runtime_bytes = _shaped_for_base64(
        lambda length: json.dumps({"pad": ">?" * length, "receipt_key_fp": commitment.hex()}).encode()
    )
    for claim in ("x-ms-runtime", "runtime_data", "runtimeData"):
        for name, runtime in _base64_spellings(runtime_bytes).items():
            token = _jwt({claim: runtime})
            assert attestation_commits_to_jwk(token, AZURE_ATTESTATION_KIND, jwk) is True, (claim, name)
            assert attestation_commits_to_jwk(token, AZURE_ATTESTATION_KIND, other_jwk) is False, (claim, name)

    # More padding than the length calls for is refused, by one character as
    # by eight, in either alphabet, whatever the length calls for (none, one
    # or two), wherever base64 is read.
    def needing(make: Callable[[int], bytes], called_for: int) -> bytes:
        for length in range(1, 200):
            value = make(length)
            if (-len(value)) % 3 == called_for:
                return value
        raise AssertionError("no value with the wanted length")

    def over_padded(value: bytes) -> dict[str, str]:
        called_for = (-len(value)) % 3
        spellings: dict[str, str] = {}
        for alphabet, encode in (("URL-safe", base64.urlsafe_b64encode), ("standard", base64.b64encode)):
            unpadded = encode(value).decode("ascii").rstrip("=")
            assert len(unpadded) % 4 == (0, 3, 2)[called_for]
            for extra in range(1, 9):
                spellings[f"{alphabet}, {called_for} called for, {extra} more"] = unpadded + "=" * (called_for + extra)
        assert len(spellings) == 16
        return spellings

    not_compact = "attestation is not a valid compact JWT"
    for called_for in (0, 1, 2):
        plain_header = b64url_encode(header_bytes)
        plain_signature = b64url_encode(signature_bytes)
        gcp_bytes = needing(
            lambda length: json.dumps(
                {"pad": "?" * length, "eat_nonce": ["rkv1" + commitment.hex()], "image_digest": digest}
            ).encode(),
            called_for,
        )
        azure_bytes = needing(
            lambda length: json.dumps(
                {"pad": "?" * length, "x-ms-runtime": {"receipt_key_fp": commitment.hex()}}
            ).encode(),
            called_for,
        )
        for kind, payload_bytes in ((GCP_ATTESTATION_KIND, gcp_bytes), (AZURE_ATTESTATION_KIND, azure_bytes)):
            plain_payload = b64url_encode(payload_bytes)
            assert attestation_commits_to_jwk(f"{plain_header}.{plain_payload}.{plain_signature}", kind, jwk) is True
            tokens: dict[str, str] = {}
            for name, header in over_padded(
                needing(lambda length: json.dumps({"alg": "RS256", "kid": "issuer-key", "pad": "?" * length}).encode(), called_for)
            ).items():
                tokens[f"header: {name}"] = f"{header}.{plain_payload}.{plain_signature}"
            for name, payload in over_padded(payload_bytes).items():
                tokens[f"payload: {name}"] = f"{plain_header}.{payload}.{plain_signature}"
            for name, signature in over_padded(needing(lambda length: bytes([0xFB, 0xFF, 0xBF]) * 2 + b"s" * length, called_for)).items():
                tokens[f"signature: {name}"] = f"{plain_header}.{plain_payload}.{signature}"
            assert len(tokens) == 48
            for name, token in tokens.items():
                with pytest.raises(ValueError) as refusal:
                    attestation_commits_to_jwk(token, kind, jwk)
                assert str(refusal.value) == not_compact, (kind, name)
                with pytest.raises(ValueError) as refusal:
                    receipt_keys_module._parse_jwt(token)
                assert str(refusal.value) == not_compact, (kind, name)
                if kind == GCP_ATTESTATION_KIND:
                    with pytest.raises(ValueError) as refusal:
                        gcp_attestation_image_digest(token)
                    assert str(refusal.value) == not_compact, name
        # An AWS document.
        aws_document = needing(
            lambda length: cbor2.dumps(
                [b"protected", {}, cbor2.dumps({"user_data": bytes(96) + commitment}), b"?" * length]
            ),
            called_for,
        )
        assert attestation_commits_to_jwk(b64url_encode(aws_document), AWS_ATTESTATION_KIND, jwk) is True
        for name, document in over_padded(aws_document).items():
            with pytest.raises(ValueError) as refusal:
                attestation_commits_to_jwk(document, AWS_ATTESTATION_KIND, jwk)
            assert str(refusal.value) == "AWS attestation is not valid COSE_Sign1", name
        # An Azure runtime value given as text: it names no key, and a later
        # runtime claim in the same token is still read.
        runtime_document = needing(
            lambda length: json.dumps({"pad": "?" * length, "receipt_key_fp": commitment.hex()}).encode(), called_for
        )
        assert attestation_commits_to_jwk(
            _jwt({"x-ms-runtime": b64url_encode(runtime_document)}), AZURE_ATTESTATION_KIND, jwk
        ) is True
        for name, runtime in over_padded(runtime_document).items():
            assert receipt_keys_module._decode_json_runtime_value(runtime) is None, name
            for claim in ("x-ms-runtime", "runtime_data", "runtimeData"):
                assert attestation_commits_to_jwk(_jwt({claim: runtime}), AZURE_ATTESTATION_KIND, jwk) is False, (claim, name)
            later = _jwt({"x-ms-runtime": runtime, "runtime_data": {"receipt_key_fp": commitment.hex()}})
            assert attestation_commits_to_jwk(later, AZURE_ATTESTATION_KIND, jwk) is True, name


_BASE64_PLACES = {
    char: place
    for alphabet in (
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/",
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_",
    )
    for place, char in enumerate(alphabet)
}


def _base64_read_by_hand(text: str) -> bytes | None:
    """What the reader is to make of ``text``, worked out without a decoder;
    None stands for a refusal.

    A text is characters of either alphabet, then at most the padding its
    length calls for. One character more than a whole number of groups is
    no text. Bits left over in the last character are not looked at.
    """
    body = text.rstrip("=")
    if not body or len(body) % 4 == 1 or len(text) - len(body) > -len(body) % 4:
        return None
    if any(char not in _BASE64_PLACES for char in body):
        return None
    bits = 0
    for char in body:
        bits = (bits << 6) | _BASE64_PLACES[char]
    return (bits >> (len(body) * 6 % 8)).to_bytes(len(body) * 6 // 8, "big")


@_EITHER_DECODER
def test_base64_reader_answers_as_a_reading_by_hand_does(
    monkeypatch: pytest.MonkeyPatch, lenient_decoder: bool
) -> None:
    # The reader leans on the interpreter's strict decoder, and releases of
    # the interpreter have differed on what that decoder takes. So the
    # reader's answers are compared with a reading worked out by hand: for
    # every text of up to five characters from a small set (characters of
    # both alphabets, the padding character, a space, a character of
    # neither alphabet, one outside ASCII), and for longer texts with none
    # to nine padding characters.
    if lenient_decoder:
        monkeypatch.setattr(binascii, "a2b_base64", _decoder_that_passes_surplus_padding_over())
    assert _base64_read_by_hand("YWJj") == b"abc" and _base64_read_by_hand("YQ") == b"a"
    assert _base64_read_by_hand("YQ==") == b"a" and _base64_read_by_hand("YWI=") == b"ab"
    assert _base64_read_by_hand("YQ===") is None and _base64_read_by_hand("YWJj=") is None
    assert _base64_read_by_hand("Y") is None and _base64_read_by_hand("") is None
    assert _base64_read_by_hand("=") is None and _base64_read_by_hand("=YQ") is None
    assert _base64_read_by_hand("-_-_") == _base64_read_by_hand("+/+/") == bytes([0xFB, 0xFF, 0xBF])

    def answer(text: str) -> bytes | str:
        try:
            return receipt_keys_module.b64url_decode(text)
        except ValueError as refusal:
            return str(refusal)

    characters = "AQ/_+-= *" + chr(0xE9)
    texts = ["".join(chosen) for length in range(6) for chosen in itertools.product(characters, repeat=length)]
    texts += [("AQ/_+-" * 2)[:length] + "=" * pads for length in range(1, 13) for pads in range(10)]
    assert len(texts) == 111_111 + 120
    read = 0
    for text in texts:
        expected = _base64_read_by_hand(text)
        if expected is None:
            # A refusal is a ValueError, by one of the reader's two names.
            empty_or_spaced = not text or " " in text
            refusal = "empty or whitespace-bearing base64url value" if empty_or_spaced else "invalid base64url value"
            assert answer(text) == refusal, text
        else:
            assert answer(text) == expected, text
            read += 1
    assert 1_000 < read < len(texts) - 1_000


@_EITHER_DECODER
def test_base64_reader_takes_any_character_of_either_alphabet_at_the_end_of_a_text(
    monkeypatch: pytest.MonkeyPatch, lenient_decoder: bool
) -> None:
    # Only the padding character is taken off the end of a text before its
    # padding is judged. So a text may end in a run of any length of any
    # character of either alphabet, after none to three other characters
    # and before none to three padding characters.
    if lenient_decoder:
        monkeypatch.setattr(binascii, "a2b_base64", _decoder_that_passes_surplus_padding_over())
    assert len(_BASE64_PLACES) == 66
    assert _base64_read_by_hand("xxxx") == bytes([0xC7, 0x1C, 0x71])
    read = 0
    for char in _BASE64_PLACES:
        for lead in ("", "A", "AA", "AAA"):
            for run in range(1, 9):
                for pads in range(4):
                    text = lead + char * run + "=" * pads
                    expected = _base64_read_by_hand(text)
                    if expected is None:
                        with pytest.raises(ValueError, match="^invalid base64url value$"):
                            receipt_keys_module.b64url_decode(text)
                    else:
                        assert receipt_keys_module.b64url_decode(text) == expected, text
                        read += 1
    # Of the 128 texts a character has, 48 are texts: a whole number of
    # groups takes no padding, two characters over take up to two, three
    # over take up to one, and one over is no text.
    assert read == 66 * 48


@_EITHER_DECODER
def test_an_azure_runtime_value_given_as_text_is_read_as_a_reading_by_hand_does(
    monkeypatch: pytest.MonkeyPatch, lenient_decoder: bool
) -> None:
    # The same comparison where an Azure runtime value given as text is
    # read: every text of up to six characters from the characters of
    # "e30=" (an empty JSON object, with its padding) and from those of
    # "eyB9=" ("eyB9" is an object with a space in it and takes no
    # padding). Then one longer text that uses both alphabets at once.
    if lenient_decoder:
        monkeypatch.setattr(binascii, "a2b_base64", _decoder_that_passes_surplus_padding_over())
    assert _base64_read_by_hand("e30") == _base64_read_by_hand("e30=") == b"{}"
    assert _base64_read_by_hand("eyB9") == b"{ }"

    def by_hand(text: str) -> object:
        raw = _base64_read_by_hand(text)
        if raw is None:
            return None
        try:
            value = json.loads(raw)
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    assert by_hand("e30") == {} and by_hand("e30=") == {} and by_hand("eyB9") == {}
    assert by_hand("e30==") is None and by_hand("eyB9=") is None and by_hand("eyB9====") is None
    objects = 0
    for characters in ("e30=", "eyB9="):
        for length in range(7):
            for chosen in itertools.product(characters, repeat=length):
                text = "".join(chosen)
                expected = by_hand(text)
                assert receipt_keys_module._decode_json_runtime_value(text) == expected, text
                objects += expected is not None
    assert objects >= 3
    both_alphabets = "eyJwIjogIj4/Pj8-PyJ9"
    assert "/" in both_alphabets and "-" in both_alphabets
    assert by_hand(both_alphabets) == {"p": ">?>?>?"}
    assert receipt_keys_module._decode_json_runtime_value(both_alphabets) == {"p": ">?>?>?"}


_RAW_CONTROL_CHARACTERS = (0x00, 0x09, 0x0A, 0x0D, 0x1F)


@pytest.mark.parametrize("kind", [GCP_ATTESTATION_KIND, AZURE_ATTESTATION_KIND])
def test_a_raw_control_character_inside_json_text_makes_the_token_no_token(kind: str) -> None:
    # Unchanged older behaviour, written down: JSON text holds a control
    # character only as an escape. A raw one, in the payload or in the
    # header, makes the whole token malformed, whatever else it says.
    jwk = _jwk(b"raw-control-character-key")
    commitment = receipt_key_commitment(jwk).hex()
    claims: dict[str, object] = (
        {"eat_nonce": ["rkv1" + commitment]}
        if kind == GCP_ATTESTATION_KIND
        else {"x-ms-runtime": {"receipt_key_fp": commitment}}
    )
    payload_text = json.dumps({**claims, "note": "a@@b"}).encode()
    header_text = json.dumps({"alg": "RS256", "kid": "issuer-key", "note": "a@@b"}).encode()
    digest = "sha256:" + "ab" * 32
    digest_text = json.dumps({"image_digest": digest, "note": "a@@b"}).encode()
    assert payload_text.count(b"@@") == 1 and header_text.count(b"@@") == 1 and digest_text.count(b"@@") == 1
    for code in _RAW_CONTROL_CHARACTERS:
        raw = bytes([code])
        escaped = json.dumps(chr(code)).encode()[1:-1]
        assert len(escaped) > 1 and escaped[:1] == bytes([0x5C]), code
        with pytest.raises(json.JSONDecodeError):
            json.loads(payload_text.replace(b"@@", raw))
        # Control: with the escape in the same place the token is read.
        good = _raw_jwt(payload_text.replace(b"@@", escaped), header=header_text.replace(b"@@", escaped))
        assert attestation_commits_to_jwk(good, kind, jwk) is True, code
        tokens = {
            "in the payload": _raw_jwt(payload_text.replace(b"@@", raw)),
            "in the header": _raw_jwt(payload_text.replace(b"@@", escaped), header=header_text.replace(b"@@", raw)),
        }
        for where, token in tokens.items():
            with pytest.raises(ValueError) as refusal:
                attestation_commits_to_jwk(token, kind, jwk)
            assert str(refusal.value) == "attestation is not a valid compact JWT", (code, where)
        if kind == GCP_ATTESTATION_KIND:
            assert gcp_attestation_image_digest(_raw_jwt(digest_text.replace(b"@@", escaped))) == digest
            with pytest.raises(ValueError) as refusal:
                gcp_attestation_image_digest(_raw_jwt(digest_text.replace(b"@@", raw)))
            assert str(refusal.value) == "attestation is not a valid compact JWT", code


def test_azure_runtime_document_with_a_raw_control_character_names_no_key() -> None:
    # The same rule one level down: base64 of a runtime document with a raw
    # control character in its text is not a runtime document. It names no
    # key and raises nothing, and a later runtime claim is still read.
    jwk = _jwk(b"raw-control-character-runtime")
    commitment = receipt_key_commitment(jwk).hex()
    beside = b'{"note":"a@@b","receipt_key_fp":"' + commitment.encode() + b'"}'
    before = b'{"receipt_key_fp":"@@' + commitment.encode() + b'"}'
    after = b'{"receipt_key_fp":"' + commitment.encode() + b'@@"}'

    def runtime(document: bytes) -> str:
        return base64.b64encode(document).decode("ascii")

    def commits(payload: dict[str, object]) -> bool:
        return attestation_commits_to_jwk(_jwt(payload), AZURE_ATTESTATION_KIND, jwk)

    for code in _RAW_CONTROL_CHARACTERS:
        raw = bytes([code])
        escaped = json.dumps(chr(code)).encode()[1:-1]
        # Control: with the escape beside the field, the document names the key.
        assert commits({"x-ms-runtime": runtime(beside.replace(b"@@", escaped))}) is True, code
        for where, document in {"beside": beside, "before": before, "after": after}.items():
            broken = runtime(document.replace(b"@@", raw))
            assert commits({"x-ms-runtime": broken}) is False, (code, where)
            assert commits({"x-ms-runtime": broken, "runtime_data": {"receipt_key_fp": commitment}}) is True, (code, where)


_JSON_ENCODINGS = ("utf-8-sig", "utf-16", "utf-16-le", "utf-16-be", "utf-32", "utf-32-le", "utf-32-be")


def test_a_json_document_in_utf_16_or_utf_32_is_read_like_one_in_utf_8() -> None:
    # Unchanged older behaviour, written down: the JSON decoder is handed the
    # decoded bytes and works out their encoding itself, so a header, a
    # payload or an Azure runtime document in UTF-16 or UTF-32, with or
    # without a byte-order mark, or in UTF-8 after one, is read like plain
    # UTF-8.
    jwk = _jwk(b"json-encodings-key")
    other_jwk = _jwk(b"json-encodings-other")
    commitment = receipt_key_commitment(jwk).hex()
    claims_of: dict[str, dict[str, object]] = {
        GCP_ATTESTATION_KIND: {"eat_nonce": ["rkv1" + commitment]},
        AZURE_ATTESTATION_KIND: {"x-ms-runtime": {"receipt_key_fp": commitment}},
    }
    header = {"alg": "RS256", "kid": "issuer-key"}
    digest = "sha256:" + "ab" * 32
    for encoding in _JSON_ENCODINGS:
        for kind, claims in claims_of.items():
            plain = json.dumps(claims).encode()
            encoded = json.dumps(claims).encode(encoding)
            assert encoded != plain and json.loads(encoded) == claims, encoding
            for token in (
                _raw_jwt(encoded),
                _raw_jwt(plain, header=json.dumps(header).encode(encoding)),
                _raw_jwt(encoded, header=json.dumps(header).encode(encoding)),
            ):
                assert attestation_commits_to_jwk(token, kind, jwk) is True, (encoding, kind)
                assert attestation_commits_to_jwk(token, kind, other_jwk) is False, (encoding, kind)
        runtime = base64.b64encode(json.dumps({"receipt_key_fp": commitment}).encode(encoding)).decode("ascii")
        token = _jwt({"x-ms-runtime": runtime})
        assert attestation_commits_to_jwk(token, AZURE_ATTESTATION_KIND, jwk) is True, encoding
        assert attestation_commits_to_jwk(token, AZURE_ATTESTATION_KIND, other_jwk) is False, encoding
        in_encoding = _raw_jwt(json.dumps({"image_digest": digest}).encode(encoding))
        assert gcp_attestation_image_digest(in_encoding) == digest, encoding


class _PrintsAs:
    """A value that is not text and whose text form is the given text."""

    def __init__(self, text: str) -> None:
        self._text = text

    def __str__(self) -> str:
        return self._text


def test_commitment_is_computed_only_for_a_well_formed_ed25519_key() -> None:
    # The key is checked before anything is hashed: a key of another type,
    # of another curve, of another length, or with no usable `x` has no
    # commitment, whatever a document says.
    good = _jwk(b"well-formed-key")
    assert receipt_key_commitment(good).hex() == _independent_commitment_hex(good)
    not_ed25519 = "receipt JWK must be an OKP Ed25519 public key"
    malformed: dict[str, tuple[dict[str, object], str]] = {
        "another key type": ({**good, "kty": "RSA"}, not_ed25519),
        "a key type in small letters": ({**good, "kty": "okp"}, not_ed25519),
        "no key type": ({name: value for name, value in good.items() if name != "kty"}, not_ed25519),
        "another curve": ({**good, "crv": "X25519"}, not_ed25519),
        "no curve": ({name: value for name, value in good.items() if name != "crv"}, not_ed25519),
        # The type and the curve are compared as they stand, letter for
        # letter: no case is folded, nothing is trimmed, and nothing before
        # or after the name is passed over.
        "a key type in mixed case": ({**good, "kty": "Okp"}, not_ed25519),
        "a curve in small letters": ({**good, "crv": "ed25519"}, not_ed25519),
        "a curve in capitals": ({**good, "crv": "ED25519"}, not_ed25519),
        "a key type with a space before it": ({**good, "kty": " OKP"}, not_ed25519),
        "a key type with a space after it": ({**good, "kty": "OKP "}, not_ed25519),
        "a key type with a line end after it": ({**good, "kty": "OKP" + chr(10)}, not_ed25519),
        "a key type with a no-break space before it": ({**good, "kty": chr(0xA0) + "OKP"}, not_ed25519),
        "a curve with a space before it": ({**good, "crv": " Ed25519"}, not_ed25519),
        "a curve with a space after it": ({**good, "crv": "Ed25519 "}, not_ed25519),
        "a curve with a tab before it": ({**good, "crv": chr(9) + "Ed25519"}, not_ed25519),
        "a curve with a no-break space after it": ({**good, "crv": "Ed25519" + chr(0xA0)}, not_ed25519),
        "a key type with more after it": ({**good, "kty": "OKPx"}, not_ed25519),
        "a key type with more before it": ({**good, "kty": "xOKP"}, not_ed25519),
        "a curve with more after it": ({**good, "crv": "Ed25519x"}, not_ed25519),
        "a curve with more before it": ({**good, "crv": "xEd25519"}, not_ed25519),
        "an empty key type": ({**good, "kty": ""}, not_ed25519),
        "an empty curve": ({**good, "crv": ""}, not_ed25519),
        "a key type that is null": ({**good, "kty": None}, not_ed25519),
        "a curve that is null": ({**good, "crv": None}, not_ed25519),
        "a key type in a list": ({**good, "kty": ["OKP"]}, not_ed25519),
        "a curve in a list": ({**good, "crv": ["Ed25519"]}, not_ed25519),
        # Nor are they read through a text form: a value that is not text
        # is not the name it would print as.
        "a key type that only prints as OKP": ({**good, "kty": _PrintsAs("OKP")}, not_ed25519),
        "a curve that only prints as Ed25519": ({**good, "crv": _PrintsAs("Ed25519")}, not_ed25519),
        "a key of 16 bytes": ({**good, "x": b64url_encode(b"\x01" * 16)}, "receipt JWK x must decode to 32 bytes"),
        "a key of 31 bytes": ({**good, "x": b64url_encode(b"\x01" * 31)}, "receipt JWK x must decode to 32 bytes"),
        "a key of 33 bytes": ({**good, "x": b64url_encode(b"\x01" * 33)}, "receipt JWK x must decode to 32 bytes"),
        "an empty key": ({**good, "x": ""}, "empty or whitespace-bearing base64url value"),
        "a key with a space in it": ({**good, "x": " " + str(good["x"])}, "empty or whitespace-bearing base64url value"),
        "x that is a number": ({**good, "x": 7}, "receipt JWK x must be a string"),
        "x that is a list": ({**good, "x": [good["x"]]}, "receipt JWK x must be a string"),
        "no x": ({name: value for name, value in good.items() if name != "x"}, "receipt JWK x must be a string"),
        "x that is not base64url": ({**good, "x": str(good["x"])[:-1] + "*"}, "invalid base64url value"),
    }
    for name, (jwk, why) in malformed.items():
        with pytest.raises(ValueError) as refusal:
            receipt_key_commitment(jwk)
        assert str(refusal.value) == why, name
        # What an unchecked key would hash to, when its `x` decodes at all:
        # documents that carry exactly that are refused with the key.
        x = jwk.get("x")
        try:
            raw = base64.urlsafe_b64decode(x + "=" * (-len(x) % 4)) if isinstance(x, str) else None
        except ValueError:
            raw = None
        unchecked = hashlib.sha256(b"inference-receipt-key-v1\x00" + raw).digest() if raw is not None else b"\x00" * 32
        documents = {
            GCP_ATTESTATION_KIND: _jwt({"eat_nonce": ["rkv1" + unchecked.hex()]}),
            AZURE_ATTESTATION_KIND: _jwt({"x-ms-runtime": {"receipt_key_fp": unchecked.hex()}}),
            AWS_ATTESTATION_KIND: _aws_att(bytes(96) + unchecked),
        }
        for kind, document in documents.items():
            with pytest.raises(ValueError) as refusal:
                attestation_commits_to_jwk(document, kind, jwk)
            assert str(refusal.value) == why, (name, kind)
        # The key is looked at first: with a kind the check does not know as
        # well, it is still the key that is refused.
        for kind in ("", "unknown", GCP_ATTESTATION_KIND + " "):
            with pytest.raises(ValueError) as refusal:
                attestation_commits_to_jwk(documents[GCP_ATTESTATION_KIND], kind, jwk)
            assert str(refusal.value) == why, (name, kind)
    # Control: the same documents built for the well-formed key are accepted.
    commitment = receipt_key_commitment(good)
    assert attestation_commits_to_jwk(_jwt({"eat_nonce": ["rkv1" + commitment.hex()]}), GCP_ATTESTATION_KIND, good)
    assert attestation_commits_to_jwk(
        _jwt({"x-ms-runtime": {"receipt_key_fp": commitment.hex()}}), AZURE_ATTESTATION_KIND, good
    )
    assert attestation_commits_to_jwk(_aws_att(bytes(96) + commitment), AWS_ATTESTATION_KIND, good)
    # Members of the key other than these three are not part of it.
    assert receipt_key_commitment({**good, "kid": "anything", "use": "sig"}) == commitment
    # Unchanged older behaviour, written down: `x` is read like any other
    # base64 here, in either alphabet and with or without its padding, and
    # every spelling of one key has that key's one commitment and one id.
    raw_key = bytes([0xFB, 0xFF, 0xBF]) * 10 + bytes([0xFB, 0xFF])
    assert len(raw_key) == 32
    url_safe = base64.urlsafe_b64encode(raw_key).decode("ascii")
    standard = base64.b64encode(raw_key).decode("ascii")
    assert url_safe.endswith("=") and not url_safe.endswith("==") and "-" in url_safe and "_" in url_safe
    assert "+" in standard and "/" in standard and standard != url_safe
    one_commitment = hashlib.sha256(b"inference-receipt-key-v1" + bytes(1) + raw_key).digest()
    one_kid = b64url_encode(hashlib.sha256(raw_key).digest())
    for spelling in (url_safe[:-1], url_safe, standard[:-1], standard):
        spelled = {"kty": "OKP", "crv": "Ed25519", "x": spelling}
        assert receipt_key_commitment(spelled) == one_commitment, spelling
        assert receipt_keys_module.receipt_kid(spelled) == one_kid, spelling
        # The key is handed on as it was spelled.
        assert receipt_keys_module.normalize_receipt_jwk(spelled) == spelled, spelling
        assert attestation_commits_to_jwk(
            _jwt({"eat_nonce": ["rkv1" + one_commitment.hex()]}), GCP_ATTESTATION_KIND, spelled
        ), spelling
    # More padding than the length calls for is no spelling: the key check
    # itself refuses it, and so do the id and the commitment, which run that
    # check first.
    readers = (
        receipt_keys_module.normalize_receipt_jwk,
        receipt_keys_module.receipt_kid,
        receipt_key_commitment,
    )
    for spelling in (url_safe + "=", standard + "=", url_safe + "==", url_safe[:-1] + "===="):
        over = {"kty": "OKP", "crv": "Ed25519", "x": spelling}
        for reader in readers:
            with pytest.raises(ValueError) as refusal:
                reader(over)
            assert str(refusal.value) == "invalid base64url value", spelling
    # The padding is judged before the length: a 31-byte value with one
    # padding character too many is refused for its padding, and with the
    # padding it calls for, for its length.
    short = base64.urlsafe_b64encode(raw_key[:31]).decode("ascii")
    assert short.endswith("==") and not short.endswith("===")
    for reader in readers:
        with pytest.raises(ValueError) as refusal:
            reader({"kty": "OKP", "crv": "Ed25519", "x": short + "="})
        assert str(refusal.value) == "invalid base64url value"
        with pytest.raises(ValueError) as refusal:
            reader({"kty": "OKP", "crv": "Ed25519", "x": short})
        assert str(refusal.value) == "receipt JWK x must decode to 32 bytes"


def test_gcp_commitment_reads_no_claim_whose_name_is_near_eat_nonce() -> None:
    # The claim is `eat_nonce`, top level, in exactly these letters. A name
    # one change away is another claim: it is not read, and it hides nothing.
    jwk = _jwk(b"near-claim-name-key")
    labelled = "rkv1" + _independent_commitment_hex(jwk)
    near = {
        "capitals": "EAT_NONCE",
        "a capital first letter": "Eat_nonce",
        "capitals after the underscore": "eat_Nonce",
        "a character added after": "eat_noncex",
        "a character added before": "xeat_nonce",
        "the last character missing": "eat_nonc",
        "the first character missing": "at_nonce",
        "written twice": "eat_nonceeat_nonce",
        "a space before": " eat_nonce",
        "a space after": "eat_nonce ",
        "a tab before and a line end after": "\teat_nonce\n",
        "a no-break space after": "eat_nonce ",
        "a NUL after": "eat_nonce\x00",
        "a hyphen for the underscore": "eat-nonce",
        "no underscore": "eatnonce",
        "the plural": "eat_nonces",
        "nonce alone": "nonce",
        "nonces alone": "nonces",
        "the empty name": "",
    }
    for how, name in near.items():
        assert attestation_commits_to_jwk(_jwt({name: [labelled]}), GCP_ATTESTATION_KIND, jwk) is False, how
        both = _jwt({name: ["another entry"], "eat_nonce": [labelled]})
        assert attestation_commits_to_jwk(both, GCP_ATTESTATION_KIND, jwk) is True, how
        both = _jwt({"eat_nonce": [labelled], name: ["another entry"]})
        assert attestation_commits_to_jwk(both, GCP_ATTESTATION_KIND, jwk) is True, how


def test_a_token_with_an_empty_header_or_no_claims_is_still_a_token() -> None:
    # An object with nothing in it is an object. A token whose header is
    # `{}` is read like any other (nothing here reads the header), and a
    # token with no claims commits to no key: it is answered, not refused.
    jwk = _jwk(b"empty-objects-key")
    good = _att(_gcp_payload(jwk))
    _header, payload, signature = good.split(".")
    empty = b64url_encode(b"{}")
    assert attestation_commits_to_jwk(f"{empty}.{payload}.{signature}", GCP_ATTESTATION_KIND, jwk) is True
    parsed = receipt_keys_module._parse_jwt(f"{empty}.{empty}.{signature}")
    assert parsed[0] == {} and parsed[1] == {}
    assert parsed[2] == f"{empty}.{empty}".encode("ascii")
    for kind in (GCP_ATTESTATION_KIND, AZURE_ATTESTATION_KIND):
        assert attestation_commits_to_jwk(f"{empty}.{empty}.{signature}", kind, jwk) is False, kind
        assert attestation_commits_to_jwk(_jwt({}), kind, jwk) is False, kind
    with pytest.raises(ValueError) as refusal:
        gcp_attestation_image_digest(_jwt({}))
    assert str(refusal.value) == "GCP attestation must carry exactly one image digest"
    # The bytes the signature is checked over are the first two parts as received.
    header_part, payload_part, _signature_part = good.split(".")
    assert receipt_keys_module._parse_jwt(good)[2] == f"{header_part}.{payload_part}".encode("ascii")


def test_azure_field_is_case_folded() -> None:
    # Unchanged older behaviour, written down: the Azure field's value is
    # case-folded, not only lowered, so the ff ligature is read as "ff".
    for number in range(200):
        jwk = _jwk(f"azure-folded-{number}".encode())
        commitment = receipt_key_commitment(jwk).hex()
        if "ff" in commitment:
            break
    else:
        raise AssertionError("no commitment with ff in it among 200 keys")
    folded = commitment.replace("ff", "ﬀ", 1)
    assert folded != commitment and folded.casefold() == commitment and folded.lower() != commitment
    for value in (commitment, commitment.upper(), folded, f" {folded}\n", [folded], ["x", [folded]]):
        token = _jwt({"x-ms-runtime": {"receipt_key_fp": value}})
        assert attestation_commits_to_jwk(token, AZURE_ATTESTATION_KIND, jwk) is True, value
    # Control: the GCP entry is compared as it is, never folded.
    gcp = _jwt({"eat_nonce": ["rkv1" + folded]})
    assert attestation_commits_to_jwk(gcp, GCP_ATTESTATION_KIND, jwk) is False


def _pre_label_gcp_receipt_key(seed: bytes = b"pre-label-gcp-key") -> ReceiptKey:
    jwk = _jwk(seed)
    c_hex = _independent_commitment_hex(jwk)
    att = _jwt(
        {
            "iss": GCP_ISSUER,
            "aud": GCP_AUDIENCE,
            "iat": 1_750_000_000,
            "nbf": 1_750_000_000,
            "exp": 1_750_003_600,
            "dbgstat": "disabled-since-boot",
            "eat_nonce": ["11" * 32, "22" * 32, c_hex],
        }
    )
    return ReceiptKey(
        kid=_kid(jwk),
        jwk=jwk,
        att=att,
        att_kind=GCP_ATTESTATION_KIND,
        plane="api.example",
        first_seen="2026-08-26T00:00:00Z",
        last_seen="2026-08-26T00:05:00Z",
        verified=True,
    )


def _legacy_tr_entity_row(record: ReceiptKey) -> dict[str, object]:
    body = dataclasses.asdict(record)
    body.pop("att_sha256")
    return {
        "kind": "receipt_key",
        "id": record.kid,
        "body": json.dumps(body),
        "kid": None,
        "att_sha256": None,
    }


def test_pre_label_bare_hex_gcp_row_remains_readable_served_and_backfillable() -> None:
    legacy = _pre_label_gcp_receipt_key()
    expected_sha256 = receipt_attestation_sha256(legacy.att, legacy.att_kind)
    expected = dataclasses.replace(legacy, att_sha256=expected_sha256)

    assert attestation_commits_to_jwk(legacy.att, GCP_ATTESTATION_KIND, legacy.jwk) is False
    assert InMemoryStore().observe_receipt_key(legacy) == "invalid"

    # (a) list_receipt_keys on InMemoryStore returns the already-stored pre-label row.
    memory_store = InMemoryStore()
    memory_store.receipt_keys[legacy.kid] = legacy
    assert memory_store.list_receipt_keys() == [expected]
    assert memory_store.list_receipt_keys(kid=legacy.kid) == [expected]

    # (b) GET /.well-known/inference-receipt-keys still serves the pre-label row.
    endpoint_store = InMemoryStore()
    endpoint_store.receipt_keys[legacy.kid] = legacy
    configure_store(endpoint_store)
    try:
        client = TestClient(
            create_app(
                Settings(environment="test"),
                configure_store_arg=False,
                init_observability=False,
            )
        )
        unfiltered = client.get("/.well-known/inference-receipt-keys")
        filtered = client.get(
            "/.well-known/inference-receipt-keys", params={"kid": legacy.kid}
        )
    finally:
        configure_store(InMemoryStore())

    for response in (unfiltered, filtered):
        assert response.status_code == 200
        body = response.json()
        assert body["degraded"] is False
        assert len(body["keys"]) == 1
        assert body["keys"][0]["kid"] == legacy.kid
        assert body["keys"][0]["att"] == legacy.att
        assert body["keys"][0]["att_sha256"] == expected_sha256
        assert body["keys"][0]["att_kind"] == GCP_ATTESTATION_KIND
        assert body["keys"][0]["jwk"] == legacy.jwk
        assert body["keys"][0]["verified"] is True

    # (a) + (c) Durable stores return the pre-label row before and after
    # backfill_receipt_key_versions_page runs.
    spanner_rows: dict[str, dict[str, object]] = {legacy.kid: _legacy_tr_entity_row(legacy)}

    class SpannerSession:
        def execute_sql(self, query: str, *, params, param_types, **_kwargs):
            del param_types
            if "SELECT id, body FROM tr_entities" in query:
                ids = sorted(
                    entity_id
                    for entity_id, row in spanner_rows.items()
                    if entity_id > str(params["after"])
                    and (row["kid"] is None or row["att_sha256"] is None)
                )[: int(params["limit"])]
                return [(entity_id, str(spanner_rows[entity_id]["body"])) for entity_id in ids]
            if "UNION ALL" not in query and "id>@legacy_after" in query:
                # phase "l": rows the backfill has not projected yet.
                return [
                    (str(row["body"]),)
                    for row in spanner_rows.values()
                    if (row["kid"] is None or row["att_sha256"] is None)
                    and str(row["id"]) > str(params["legacy_after"])
                ]
            if "UNION ALL" not in query:
                # phase "v": projected versions only, read through their index.
                assert "tr_receipt_key_versions" in query
                return [
                    (str(row["body"]),)
                    for row in spanner_rows.values()
                    if row["kid"] is not None and row["att_sha256"] is not None
                ]
            kid_filter = params.get("kid")
            return [
                (str(row["body"]),)
                for row in spanner_rows.values()
                if kid_filter is None or row["kid"] == kid_filter or row["id"] == kid_filter
            ]

        def insert_or_update(self, *, table: str, columns, values) -> None:
            assert table == "tr_entities"
            update = dict(zip(columns, values[0], strict=True))
            spanner_rows[str(update["id"])].update(update)

    class SpannerDatabase:
        @contextmanager
        def snapshot(self):
            yield SpannerSession()

    spanner = SpannerStore.__new__(SpannerStore)
    spanner._database = SpannerDatabase()
    spanner._param_types = SimpleNamespace(STRING="STRING", INT64="INT64")
    spanner._spanner = SimpleNamespace(COMMIT_TIMESTAMP="commit-timestamp")
    spanner._run_in_transaction = lambda operation: operation(SpannerSession())  # type: ignore[method-assign]

    assert spanner.list_receipt_keys() == [expected]
    assert spanner.list_receipt_keys(kid=legacy.kid) == [expected]
    # The two paged reads the public route makes when no kid is given: before
    # the backfill the pre-label row is a legacy row, after it a version.
    assert spanner.list_receipt_keys(phase="v") == []
    assert spanner.list_receipt_keys(phase="l") == [expected]
    assert spanner.backfill_receipt_key_versions_page(limit=10) == [legacy.kid]
    assert spanner_rows[legacy.kid]["kid"] == legacy.kid
    assert spanner_rows[legacy.kid]["att_sha256"] == expected_sha256
    assert spanner.backfill_receipt_key_versions_page(limit=10) == []
    assert spanner.list_receipt_keys() == [expected]
    assert spanner.list_receipt_keys(kid=legacy.kid) == [expected]
    assert spanner.list_receipt_keys(phase="v") == [expected]
    assert spanner.list_receipt_keys(phase="l") == []

    pg_rows: dict[str, dict[str, object]] = {legacy.kid: _legacy_tr_entity_row(legacy)}

    class PgCursor:
        def __init__(self, rows: list[tuple[object, ...]]) -> None:
            self._rows = rows

        def fetchall(self) -> list[tuple[object, ...]]:
            return self._rows

    class PgConn:
        def execute(self, query: str, params: tuple[object, ...]) -> PgCursor:
            if "SELECT id, body FROM tr_entities" in query:
                after_id = str(params[1])
                limit = int(cast(int, params[2]))
                ids = sorted(
                    entity_id
                    for entity_id, row in pg_rows.items()
                    if entity_id > after_id
                    and (row["kid"] is None or row["att_sha256"] is None)
                )[:limit]
                return PgCursor([(entity_id, str(pg_rows[entity_id]["body"])) for entity_id in ids])
            if query.startswith("INSERT INTO tr_entities"):
                _kind, entity_id, body_json, row_kid, row_sha = params
                pg_rows[str(entity_id)].update(
                    {
                        "body": str(body_json),
                        "kid": str(row_kid),
                        "att_sha256": str(row_sha),
                    }
                )
                return PgCursor([])
            if "UNION ALL" not in query and "AND id > %s" in query:
                # phase "l": rows the backfill has not projected yet.
                _kind, legacy_after, _limit = params
                return PgCursor(
                    [
                        (str(row["body"]),)
                        for row in pg_rows.values()
                        if (row["kid"] is None or row["att_sha256"] is None)
                        and str(row["id"]) > str(legacy_after)
                    ]
                )
            if "UNION ALL" not in query:
                # phase "v": projected versions only.
                assert query.startswith("SELECT body FROM tr_entities WHERE kid IS NOT NULL")
                return PgCursor(
                    [
                        (str(row["body"]),)
                        for row in pg_rows.values()
                        if row["kid"] is not None and row["att_sha256"] is not None
                    ]
                )
            kid_filter = str(params[0]) if "WHERE kid = %s" in query else None
            return PgCursor(
                [
                    (str(row["body"]),)
                    for row in pg_rows.values()
                    if kid_filter is None or row["kid"] == kid_filter or row["id"] == kid_filter
                ]
            )

    pg = PostgresStore.__new__(PostgresStore)
    pg._run_transaction = lambda operation: operation(PgConn())  # type: ignore[method-assign]

    assert pg.list_receipt_keys() == [expected]
    assert pg.list_receipt_keys(kid=legacy.kid) == [expected]
    assert pg.list_receipt_keys(phase="v") == []
    assert pg.list_receipt_keys(phase="l") == [expected]
    assert pg.backfill_receipt_key_versions_page(limit=10) == [legacy.kid]
    assert pg_rows[legacy.kid]["kid"] == legacy.kid
    assert pg_rows[legacy.kid]["att_sha256"] == expected_sha256
    assert pg.backfill_receipt_key_versions_page(limit=10) == []
    assert pg.list_receipt_keys() == [expected]
    assert pg.list_receipt_keys(kid=legacy.kid) == [expected]
    assert pg.list_receipt_keys(phase="v") == [expected]
    assert pg.list_receipt_keys(phase="l") == []


def test_in_memory_list_receipt_keys_deduplicates_pre_label_dual_representations() -> None:
    legacy = _pre_label_gcp_receipt_key(b"pre-label-dual-key")
    expected_sha256 = receipt_attestation_sha256(legacy.att, legacy.att_kind)
    versioned = dataclasses.replace(legacy, att_sha256=expected_sha256)
    versioned_id = f"{legacy.kid}#{expected_sha256}"

    store = InMemoryStore()
    store.receipt_keys[legacy.kid] = legacy
    store.receipt_keys[versioned_id] = versioned

    rows = store.list_receipt_keys()

    assert rows == [versioned]
    assert store.list_receipt_keys(kid=legacy.kid) == [versioned]
    assert list(store.receipt_keys) == [versioned_id]


def test_gcp_image_digest_is_trimmed_lowercased_and_shaped_sha256_and_64_hex() -> None:
    # Unchanged older behaviour, written down.
    digest = "sha256:" + "ab" * 32

    def answer(value: object, **more: object) -> str:
        try:
            return gcp_attestation_image_digest(_jwt({"image_digest": value, **more}))
        except ValueError as exc:
            return f"ValueError: {exc}"

    # Whitespace around the value and its letter case are not part of it.
    for spelling in (
        digest,
        digest.upper(),
        "SHA256:" + "ab" * 32,
        "sha256:" + "AB" * 32,
        f"  {digest}",
        f"{digest}\n",
        f"\t{digest.upper()} \u00a0",
    ):
        assert answer(spelling) == digest, spelling
    # Whitespace is whatever str.strip() removes, at either end: a no-break
    # space, an em space, an ideographic space, a next-line character, a
    # vertical tab, a form feed, a file separator.
    for code in (0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x1C, 0x20, 0x85, 0xA0, 0x2003, 0x3000):
        assert chr(code).isspace(), hex(code)
        assert answer(chr(code) + digest) == digest, hex(code)
        assert answer(digest + chr(code)) == digest, hex(code)
        assert answer(chr(code) + digest.upper() + chr(code)) == digest, hex(code)
    # Two spellings of one digest are one digest.
    assert answer([digest, digest.upper(), f" {digest} "]) == digest
    # The case is folded, not only lowered: a letter that folds to ASCII
    # letters is read as them (a long s as "s", the ff ligature as "ff").
    assert answer("\u017fha256:" + "ab" * 32) == digest
    assert answer("\u017fHA256:" + "AB" * 32) == digest
    assert answer("sha256:\ufb00" + "ab" * 31) == "sha256:ff" + "ab" * 31
    assert answer([digest, "\u017fha256:" + "ab" * 32]) == digest
    # An empty value, or one of only whitespace, names no image and is passed over.
    none = "ValueError: GCP attestation must carry exactly one image digest"
    for blank in ("", " ", "\n\t", "\u00a0"):
        assert answer([blank, digest]) == digest, repr(blank)
        assert answer(digest, submods={"container": {"image_digest": blank}}) == digest, repr(blank)
        assert answer(blank) == none, repr(blank)
    # The one value must be "sha256:" and 64 hex characters.
    malformed = "ValueError: GCP attestation image digest is malformed"
    for name, value in {
        "62 hex characters": "sha256:" + "ab" * 31,
        "66 hex characters": "sha256:" + "ab" * 33,
        "no hex characters": "sha256:",
        "64 hex characters without the prefix": "ab" * 32,
        "70 hex characters around a space, without the prefix": "ab" * 17 + " " + "ab" * 18,
        "another prefix of the same length": "sha512:" + "ab" * 32,
        "the prefix twice": "sha256:sha256:" + "ab" * 32,
        "64 characters that are not hex": "sha256:" + "zz" * 32,
        "one character that is not hex": "sha256:" + "ab" * 31 + "ag",
        "a full stop for the colon": "sha256." + "ab" * 32,
        # Every one of the 64 places is looked at, not some of them.
        "hex only in the last two places": "sha256:" + "zz" * 31 + "ab",
        "hex only after the first two places": "sha256:zz" + "ab" * 31,
        "hex only in the first two places": "sha256:ab" + "zz" * 31,
        "hex only before the last two places": "sha256:" + "ab" * 31 + "zz",
        "hex only in the first half": "sha256:" + "ab" * 16 + "zz" * 16,
        "hex only in the second half": "sha256:" + "zz" * 16 + "ab" * 16,
        "hex only at the even places": "sha256:" + "az" * 32,
        "hex only at the odd places": "sha256:" + "za" * 32,
        # It is 64 hex characters, not a number written in hex.
        "a minus sign first": "sha256:-" + "a" * 63,
        "a plus sign first": "sha256:+" + "a" * 63,
        "0x first": "sha256:0x" + "a" * 62,
        "an underscore between the digits": "sha256:" + "a" * 31 + "_" + "a" * 32,
        "a full stop between the digits": "sha256:" + "a" * 31 + "." + "a" * 32,
    }.items():
        assert answer(value) == malformed, name
        assert answer(digest, submods={"container": {"image_digest": value}}) == none, name
    for place in range(64):
        one_wrong = "sha256:" + "ab" * 32
        one_wrong = one_wrong[: 7 + place] + "g" + one_wrong[8 + place :]
        assert len(one_wrong) == 71 and answer(one_wrong) == malformed, place
    # Every character str.strip() removes is trimmed at either end, and a
    # value of nothing else is no value. An invisible character it does not
    # remove stays in the value, and alone it is a value.
    for character in _characters_a_reader_might_drop():
        code = hex(ord(character))
        if character.isspace():
            assert answer(character + digest) == digest, code
            assert answer(digest + character) == digest, code
            for blank in (character, character * 2, " " + character):
                assert answer([blank, digest]) == digest, code
                assert answer(blank) == none, code
        else:
            assert answer(character + digest) == malformed, code
            assert answer(digest + character) == malformed, code
            assert answer([character, digest]) == none, code
            assert answer(character) == malformed, code
    # Not a rule to lean on, only what the reader does today: the hex is
    # read with bytes.fromhex, which passes over ASCII whitespace between
    # pairs of digits, so 71 characters with spaces among them are returned
    # as they are, though they hold fewer than 64 digits.
    spaced = "sha256:" + "ab " * 20 + "abab"
    assert len(spaced) == 71 and answer(spaced) == spaced
    assert answer("sha256:" + "ab" * 20 + chr(9) * 24) == malformed  # stripped first: 47 characters
    assert answer("sha256:" + "a b" * 21 + "a") == malformed  # a space inside a pair of digits
    # bytes.fromhex passes over the six ASCII whitespace characters between
    # pairs of digits and over nothing else.
    passed_over = _ASCII_WHITESPACE_BYTES.decode("ascii")
    assert len(passed_over) == 6
    for character in _characters_a_reader_might_drop():
        between = "sha256:" + ("ab" + character) * 20 + "abab"
        assert len(between) == 71
        if character in passed_over:
            assert answer(between) == between, hex(ord(character))
        else:
            assert answer(between) == malformed, hex(ord(character))
    # All sixteen hex digits are digits, in either case.
    every_digit = "sha256:" + "0123456789abcdef" * 4
    assert answer(every_digit) == every_digit
    assert answer("sha256:" + "0123456789ABCDEF" * 4) == every_digit
    assert answer("sha256:" + "fedcba9876543210" * 4) == "sha256:" + "fedcba9876543210" * 4
    for hex_digit in "0123456789abcdef":
        assert answer("sha256:" + hex_digit * 64) == "sha256:" + hex_digit * 64, hex_digit
    # Only text names an image. A value of another JSON type is passed over
    # like an empty one: it is not read through its text form, and beside a
    # digest it changes nothing.
    not_text: dict[str, object] = {
        "a number": 123,
        "a fraction": 1.5,
        "true": True,
        "false": False,
        "null": None,
        "an object": {"other": 1},
        "an empty object": {},
        "an empty list": [],
        "a list of numbers": [1, 2],
        "a list of null": [None],
    }
    for name, value in not_text.items():
        assert answer(value) == none, name
        assert answer(digest, submods={"container": {"image_digest": value}}) == digest, name
        assert answer(value, submods={"container": {"image_digest": digest}}) == digest, name
        assert answer([value, digest]) == digest, name
        assert answer([digest, value]) == digest, name
    # ASCII whitespace right after the prefix is passed over like whitespace
    # between pairs of digits (see the note above: not a rule to lean on).
    # Any other character there is not hex, whitespace or invisible as it
    # may be.
    for character in _characters_a_reader_might_drop():
        code = hex(ord(character))
        after_prefix = "sha256:" + character * 2 + "ab" * 31
        assert len(after_prefix) == 71
        assert answer(after_prefix) == (after_prefix if character in passed_over else malformed), code
        one_after_prefix = "sha256:" + character + "ab" * 31 + "a"
        assert len(one_after_prefix) == 71 and answer(one_after_prefix) == malformed, code
    # Inside a pair of digits nothing is passed over, ASCII whitespace
    # included, even where taking it out would leave whole pairs (44 digits
    # here, 22 pairs).
    for character in _characters_a_reader_might_drop():
        inside_pairs = "sha256:" + ("a" + character + "b") * 20 + "abab"
        assert len(inside_pairs) == 71 and answer(inside_pairs) == malformed, hex(ord(character))


_ASCII_WHITESPACE_BYTES = b" \t\n\r\x0b\x0c"


def test_aws_commitment_slot_is_compared_byte_for_byte() -> None:
    # The slot holds 32 raw bytes. A byte that is the other letter case of
    # the commitment's byte, read as ASCII, is another byte, and a
    # whitespace byte at either end is part of the value.
    tried = {"letter bytes": 0, "a whitespace byte first": 0, "a whitespace byte last": 0}
    for number in range(4_000):
        jwk = _jwk(f"aws-bytes-{number}".encode())
        commitment = receipt_key_commitment(jwk)
        letters = [
            index
            for index, byte in enumerate(commitment)
            if 0x41 <= byte <= 0x5A or 0x61 <= byte <= 0x7A
        ]
        with_letters = bool(letters) and tried["letter bytes"] < 6
        first = commitment[0] in _ASCII_WHITESPACE_BYTES and tried["a whitespace byte first"] < 3
        last = commitment[-1] in _ASCII_WHITESPACE_BYTES and tried["a whitespace byte last"] < 3
        if not (with_letters or first or last):
            continue

        def commits(slot: bytes, jwk: dict[str, str] = jwk) -> bool:
            return attestation_commits_to_jwk(_aws_att(bytes(96) + slot), AWS_ATTESTATION_KIND, jwk)

        assert commits(commitment) is True, number
        slots: dict[str, bytes] = {}
        if with_letters:
            tried["letter bytes"] += 1
            for index in letters:
                slots[f"byte {index} in the other letter case"] = (
                    commitment[:index] + bytes([commitment[index] ^ 0x20]) + commitment[index + 1 :]
                )
            slots["every letter byte in the other case"] = commitment.swapcase()
            slots["every letter byte a small letter"] = commitment.lower()
            slots["every letter byte a capital"] = commitment.upper()
        if first or last:
            tried["a whitespace byte first"] += 1 if first else 0
            tried["a whitespace byte last"] += 1 if last else 0
            trimmed = commitment.strip()
            assert len(trimmed) < 32
            slots["the first byte moved to the end"] = commitment[1:] + commitment[:1]
            slots["the last byte moved to the front"] = commitment[-1:] + commitment[:-1]
            slots["trimmed, then zeros after"] = trimmed.ljust(32, b"\x00")
            slots["trimmed, then zeros before"] = trimmed.rjust(32, b"\x00")
            slots["trimmed, then spaces after"] = trimmed.ljust(32, b" ")
            slots["trimmed, then spaces before"] = trimmed.rjust(32, b" ")
        for name, slot in slots.items():
            if slot != commitment:
                assert len(slot) == 32
                assert commits(slot) is False, (number, name)
        if tried == {"letter bytes": 6, "a whitespace byte first": 3, "a whitespace byte last": 3}:
            break
    assert tried == {"letter bytes": 6, "a whitespace byte first": 3, "a whitespace byte last": 3}


def test_azure_commitment_needs_the_whole_value() -> None:
    jwk = _jwk(b"azure-whole-value")
    hex_c = receipt_key_commitment(jwk).hex()

    def commits(value: object) -> bool:
        return attestation_commits_to_jwk(
            _jwt({"x-ms-runtime": {"receipt_key_fp": value}}), AZURE_ATTESTATION_KIND, jwk
        )

    assert commits(hex_c) is True
    assert commits([hex_c]) is True
    for name, value in {
        "empty": "",
        "only whitespace": " \t\u00a0",
        "its first half": hex_c[:32],
        "its last half": hex_c[32:],
        "all but its last character": hex_c[:-1],
        "all but its first character": hex_c[1:],
        "one character of it": hex_c[0],
        "itself twice": hex_c * 2,
        "itself and more": hex_c + "00",
        "its halves as two values": [hex_c[:32], hex_c[32:]],
        "an empty string in a list": [""],
        "an empty string and another commitment": ["", "0" * 64],
    }.items():
        assert commits(value) is False, name
