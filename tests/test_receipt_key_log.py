from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import logging
import pathlib
from collections import OrderedDict
from contextlib import contextmanager
from types import SimpleNamespace
from typing import cast

import cbor2
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient

from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.receipt_keys import (
    GCP_AUDIENCE,
    GCP_ISSUER,
    b64url_encode,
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


def _gcp_payload(
    jwk: dict[str, str],
    *,
    kid: str | None = None,
    include_commitment: bool = True,
    marker: str | None = None,
) -> dict[str, object]:
    nonces = [receipt_key_commitment(jwk).hex()] if include_commitment else ["00" * 32]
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


def _dns(
    monkeypatch: pytest.MonkeyPatch,
    records: dict[str, list[str] | str],
    *,
    canonical_names: bool = True,
    drain: tuple[str, ...] | Exception = (),
) -> list[str]:
    """Answer A lookups from ``records``; any other name fails as DNS does.

    A list is the name's own A records. A string is a CNAME to that name, and
    the answer is the target's records under the target's name, which
    getaddrinfo reports as the canonical name of the first entry when asked
    (AI_CANONNAME). ``canonical_names=False`` is a resolver that reports none.
    ``drain`` is the TXT values of the reconciler's drain record, which
    carries the balancer setting (none: no record, `off`), or the error its
    lookup raises. Returns the names looked up, in order, a TXT lookup as
    ``"TXT <name>"``.
    """
    looked_up: list[str] = []

    def drain_record_values(name: str) -> list[str]:
        looked_up.append(f"TXT {name}")
        if isinstance(drain, Exception):
            raise drain
        return list(drain)

    def getaddrinfo(host: str, *_args, flags: int = 0, **_kwargs):
        looked_up.append(host)
        name = host
        while isinstance(records.get(name), str):
            name = cast(str, records[name])
        addresses = records.get(name)
        if not isinstance(addresses, list):
            raise collector.socket.gaierror(8, "nodename nor servname provided, or not known")
        canonname = name if canonical_names and flags & collector.socket.AI_CANONNAME else ""
        return [
            (2, 1, 6, canonname if index == 0 else "", (address, 443))
            for index, address in enumerate(addresses)
        ]

    monkeypatch.setattr(collector.socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(collector, "_drain_record_values", drain_record_values)
    return looked_up


def test_discovery_resolves_canonical_and_regional_a_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _dns(
        monkeypatch,
        {
            "api.example": ["192.0.2.1", "192.0.2.2"],
            "regional-endpoint.example": ["198.51.100.7"],
        },
    )
    settings = Settings(
        environment="test",
        api_base_url="https://api.example/v1",
        synthetic_gateway_region_targets=(
            "region-a=regional-endpoint.example@api-region-a.example"
        ),
    )

    assert collector.discover_receipt_key_targets(settings) == [
        collector.ReceiptKeyTarget("api-region-a.example", "198.51.100.7"),
        collector.ReceiptKeyTarget("api.example", "192.0.2.1"),
        collector.ReceiptKeyTarget("api.example", "192.0.2.2"),
    ]


# The GCP gateways' per-region names, as quill-cloud-proxy's DNS reconciler
# publishes them (regional_host there: api-<region>.quillrouter.com), each
# holding its own region's attested VMs in every balancer setting. Addresses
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
US_CENTRAL = ["192.0.2.11", "192.0.2.12"]
US_WEST = ["192.0.2.41", "192.0.2.42"]
BALANCER = "203.0.113.80"
# A rollout of europe-west4: the region is drained from the canonical name, and
# its own name lists the replacements the rollout's gates test by address.
EU_REPLACEMENTS = ["192.0.2.33", "192.0.2.34"]
DRAINED_EU = {**REGIONAL_RECORDS, "api-europe-west4.quillrouter.com": EU_REPLACEMENTS}
SERVING_OUTSIDE_EU = [address for address in FLEET if not address.startswith("192.0.2.3")]
# Two regions promoted (their own A records) and two still cold: their names
# are CNAMEs to the canonical name. A rollout drains us-west1, whose own name
# lists its replacements.
WEST_REPLACEMENTS = ["192.0.2.43", "192.0.2.44"]
TWO_HOT_TWO_COLD_ROLLOUT: dict[str, list[str] | str] = {
    "api-us-central1.quillrouter.com": US_CENTRAL,
    "api-us-east4.quillrouter.com": "api.example",
    "api-europe-west4.quillrouter.com": "api.example",
    "api-us-west1.quillrouter.com": WEST_REPLACEMENTS,
}
TWO_HOT_TWO_COLD = {**TWO_HOT_TWO_COLD_ROLLOUT, "api-us-west1.quillrouter.com": US_WEST}


def _canonical_targets(addresses: list[str]) -> list[collector.ReceiptKeyTarget]:
    return sorted(collector.ReceiptKeyTarget("api.example", address) for address in addresses)


def _gcp_settings(**overrides: object) -> Settings:
    return Settings(environment="test", api_base_url="https://api.example/v1", **overrides)


def test_regional_gateway_hosts_are_the_reconcilers_per_region_names() -> None:
    assert collector.regional_gateway_hosts(_gcp_settings()) == list(REGIONAL_RECORDS)
    # A standalone deployment has none, whatever its regions are called.
    assert collector.regional_gateway_hosts(
        _gcp_settings(synthetic_regional_probes_enabled=False)
    ) == []
    assert collector.regional_gateway_hosts(
        _gcp_settings(regions="eu-west-3", primary_region="eu-west-3")
    ) == []


def test_the_receipts_page_names_every_per_region_hostname() -> None:
    # The page tells clients to resolve these instead of the default API
    # hostname, which can resolve to the load balancer.
    page = (
        pathlib.Path(__file__).resolve().parents[1]
        / "src/trusted_router/templates/public/receipts.html"
    ).read_text()
    for host in collector.regional_gateway_hosts(_gcp_settings()):
        assert f"<code>{host}</code>" in page


@pytest.mark.parametrize("canonical_names", [True, False], ids=["canonname", "no-canonname"])
@pytest.mark.parametrize(
    ("canonical", "regional"),
    [
        (FLEET, REGIONAL_RECORDS),
        (SERVING_OUTSIDE_EU, DRAINED_EU),
        ([*FLEET, BALANCER], REGIONAL_RECORDS),
        ([*SERVING_OUTSIDE_EU, BALANCER], DRAINED_EU),
        # Three regions out of the canonical name (drains, exclusions, or an
        # outage where the floor keeps one region), their names on last-good
        # VMs. With GEO routing a control plane in us-central1 sees the same.
        (US_CENTRAL, REGIONAL_RECORDS),
        # One VM in the canonical name, its region's name listing it and one more.
        (["192.0.2.11"], REGIONAL_RECORDS),
        (US_CENTRAL, TWO_HOT_TWO_COLD_ROLLOUT),
        ([*US_CENTRAL, *US_WEST, BALANCER], TWO_HOT_TWO_COLD),
    ],
    ids=[
        "off",
        "off-rollout-drains-a-region",
        "mixed",
        "mixed-rollout-drains-a-region",
        "off-one-region-left",
        "off-one-vm",
        "off-two-hot-two-cold-rollout",
        "mixed-two-hot-two-cold",
    ],
)
def test_vm_addresses_under_the_canonical_name_keep_todays_targets(
    monkeypatch: pytest.MonkeyPatch,
    canonical: list[str],
    regional: dict[str, list[str] | str],
    canonical_names: bool,
) -> None:
    # The balancer settings `off` and `mixed`: the canonical name holds VM
    # addresses. Today's targets are the canonical name's addresses (under
    # `mixed` the balancer's among them), which is also what a deployment
    # without regional names gets. Nothing a regional name alone lists is
    # added: a drained region's replacements, or the last-good VMs of regions
    # the canonical name has dropped. Also with a resolver that reports no
    # canonical names, which cannot tell a cold region's CNAME from a record.
    looked_up = _dns(
        monkeypatch, {"api.example": canonical, **regional}, canonical_names=canonical_names
    )

    discovery = collector.discover_receipt_keys(_gcp_settings())

    assert discovery.targets == _canonical_targets(canonical)
    assert discovery.unresolved == ()
    # An answer without a canonical name is reported only while the canonical
    # name is one address: here only the single VM, a state the reconciler's
    # floor does not publish. Its targets are still today's.
    unnamed = tuple(REGIONAL_RECORDS) if len(canonical) == 1 and not canonical_names else ()
    assert discovery.unnamed == unnamed
    # The balancer setting is read only for one canonical address.
    setting = ["TXT _rollout-drain.api.example"] if len(canonical) == 1 else []
    assert looked_up == ["api.example", *REGIONAL_RECORDS, *setting]
    assert discovery.targets == collector.discover_receipt_key_targets(
        _gcp_settings(synthetic_regional_probes_enabled=False)
    )


@pytest.mark.parametrize(
    ("regional", "expected"),
    [
        (REGIONAL_RECORDS, [BALANCER, *FLEET]),
        (DRAINED_EU, [BALANCER, *SERVING_OUTSIDE_EU, *EU_REPLACEMENTS]),
        (TWO_HOT_TWO_COLD_ROLLOUT, [BALANCER, *US_CENTRAL, *WEST_REPLACEMENTS]),
    ],
    ids=["only", "only-rollout-drains-a-region", "only-two-cold-cnames"],
)
def test_a_canonical_name_of_one_balancer_address_adds_the_regional_names(
    monkeypatch: pytest.MonkeyPatch,
    regional: dict[str, list[str] | str],
    expected: list[str],
) -> None:
    # Under `only` the canonical name is the balancer's one address, and a run
    # through it alone would reach one VM. Every VM a regional name lists is a
    # target of its own, under the canonical name as SNI and Host. The
    # balancer's address stays a target, as it is today under `mixed`. A cold
    # region's CNAME resolves to the balancer's address too, and does not
    # count as a region listing it. Every answer names its canonical host, as
    # glibc's do, so nothing is reported.
    _dns(monkeypatch, {"api.example": [BALANCER], **regional})

    discovery = collector.discover_receipt_keys(_gcp_settings())

    assert discovery == collector.ReceiptKeyDiscovery(_canonical_targets(expected), (), ())


@pytest.mark.parametrize(
    ("regional", "expected"),
    [
        (REGIONAL_RECORDS, [BALANCER, *FLEET]),
        # Without canonical names the cold CNAMEs' answers are the balancer's
        # one address, exactly the canonical name's: they must not read as a
        # region listing it, which would leave the run on the balancer alone.
        (TWO_HOT_TWO_COLD_ROLLOUT, [BALANCER, *US_CENTRAL, *WEST_REPLACEMENTS]),
    ],
    ids=["only-no-canonname", "only-two-cold-cnames-no-canonname"],
)
def test_an_answer_without_a_canonical_name_is_an_error_under_only(
    monkeypatch: pytest.MonkeyPatch,
    regional: dict[str, list[str] | str],
    expected: list[str],
) -> None:
    # A resolver that reports no canonical names cannot tell a cold region's
    # CNAME from a promoted region's record, and under `only` the run rests on
    # that. Each such answer is reported, so the run counts it as an error,
    # and its addresses are still targets.
    _dns(monkeypatch, {"api.example": [BALANCER], **regional}, canonical_names=False)

    discovery = collector.discover_receipt_keys(_gcp_settings())

    assert discovery == collector.ReceiptKeyDiscovery(
        _canonical_targets(expected), (), tuple(REGIONAL_RECORDS)
    )


# Cold regions are CNAMEs to api.quillrouter.com, a mirror of the canonical
# name that the reconciler writes as a separate record. For a moment it can
# hold the balancer and a VM while the canonical name holds the balancer alone.
MIRROR_OUT_OF_SYNC: dict[str, list[str] | str] = {
    "api.quillrouter.com": [BALANCER, "192.0.2.21"],
    "api-us-central1.quillrouter.com": US_CENTRAL,
    "api-us-east4.quillrouter.com": "api.quillrouter.com",
    "api-europe-west4.quillrouter.com": "api.quillrouter.com",
    "api-us-west1.quillrouter.com": US_WEST,
}


def test_a_cold_answer_from_a_mirror_out_of_sync_is_never_accepted_silently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A named answer is an alias whatever the mirror holds: `only`, every VM.
    _dns(monkeypatch, {"api.example": [BALANCER], **MIRROR_OUT_OF_SYNC})
    assert collector.discover_receipt_keys(_gcp_settings()) == collector.ReceiptKeyDiscovery(
        _canonical_targets([BALANCER, "192.0.2.21", *US_CENTRAL, *US_WEST]), (), ()
    )

    # Unnamed, the cold answers are the balancer and a VM, not exactly the
    # canonical name's address, so they read as a region listing the
    # balancer and the run stays on the balancer alone. It must not pass:
    # every unnamed answer is reported because the canonical name is one
    # address, whichever way the decision went.
    _dns(monkeypatch, {"api.example": [BALANCER], **MIRROR_OUT_OF_SYNC}, canonical_names=False)
    assert collector.discover_receipt_keys(_gcp_settings()) == collector.ReceiptKeyDiscovery(
        _canonical_targets([BALANCER]), (), tuple(REGIONAL_RECORDS)
    )


def test_a_flattened_cold_answer_does_not_hide_only(monkeypatch: pytest.MonkeyPatch) -> None:
    # A DNS provider that flattens the CNAME answers the cold names with the
    # mirror's addresses under their own names. Exactly the canonical name's
    # one address is never a region's record, named or not.
    flattened = {
        **TWO_HOT_TWO_COLD,
        "api-us-east4.quillrouter.com": [BALANCER],
        "api-europe-west4.quillrouter.com": [BALANCER],
    }
    _dns(monkeypatch, {"api.example": [BALANCER], **flattened})

    discovery = collector.discover_receipt_keys(_gcp_settings())

    assert discovery == collector.ReceiptKeyDiscovery(
        _canonical_targets([BALANCER, *US_CENTRAL, *US_WEST]), (), ()
    )


# During the move from `mixed` to `only`, with a DNS provider that flattens
# the cold regions' CNAMEs: the canonical name is already the balancer alone,
# and the mirror the cold names follow still holds the balancer and a VM. The
# cold answers come back under their own names.
FLATTENED_MIRROR_SKEW: dict[str, list[str] | str] = {
    "api-us-central1.quillrouter.com": US_CENTRAL,
    "api-us-east4.quillrouter.com": [BALANCER, "192.0.2.21"],
    "api-europe-west4.quillrouter.com": [BALANCER, "192.0.2.21"],
    "api-us-west1.quillrouter.com": US_WEST,
}


@pytest.mark.parametrize("canonical_names", [True, False], ids=["canonname", "no-canonname"])
@pytest.mark.parametrize(
    "drain",
    [("v3;balancer=only;us-west1=rollout:7",), ("v3;balancer=mixed",)],
    # The record changes before the canonical name, so a cache can still
    # hold `mixed` while the canonical name is the balancer alone.
    ids=["setting-only", "setting-mixed-cached"],
)
def test_a_flattened_answer_of_an_out_of_sync_mirror_does_not_hide_only(
    monkeypatch: pytest.MonkeyPatch,
    canonical_names: bool,
    drain: tuple[str, ...],
) -> None:
    # Neither exact match nor the canonical names can tell these answers from
    # regions' records. The setting can: with the balancer published, the
    # canonical name's one address is the balancer's, and no region's own
    # record lists it.
    looked_up = _dns(
        monkeypatch,
        {"api.example": [BALANCER], **FLATTENED_MIRROR_SKEW},
        canonical_names=canonical_names,
        drain=drain,
    )

    discovery = collector.discover_receipt_keys(_gcp_settings())

    assert discovery == collector.ReceiptKeyDiscovery(
        _canonical_targets([BALANCER, "192.0.2.21", *US_CENTRAL, *US_WEST]),
        (),
        () if canonical_names else tuple(REGIONAL_RECORDS),
    )
    assert looked_up[-1] == "TXT _rollout-drain.api.example"


@pytest.mark.parametrize(
    "drain",
    [collector.dns.exception.Timeout(), OSError("no resolver"), ("v9;balancer=only",), ("v2", "v2")],
    ids=["timeout", "os-error", "unsupported", "two-values"],
)
def test_an_unreadable_balancer_setting_fails_a_run_with_one_canonical_address(
    monkeypatch: pytest.MonkeyPatch,
    drain: tuple[str, ...] | Exception,
) -> None:
    _dns(
        monkeypatch, {"api.example": [BALANCER], **FLATTENED_MIRROR_SKEW}, drain=drain
    )
    monkeypatch.setattr(
        collector,
        "_fetch_receipt_key",
        lambda target, **_kwargs: _gcp_payload(_jwk(target.connect_ip.encode())),
    )
    monkeypatch.setattr(collector, "verify_gcp_attestation_chain", lambda _att, **_kwargs: None)

    discovery = collector.discover_receipt_keys(_gcp_settings())
    result = collector.collect_receipt_keys(_gcp_settings(), store=InMemoryStore())

    # The run falls back to the rules without the setting and reports itself
    # incomplete: one error for the setting, none of its targets failing.
    assert discovery.setting_unread is True
    assert discovery.targets == _canonical_targets([BALANCER])
    assert result["errors"] == 1


def test_the_balancer_setting_is_read_only_for_one_canonical_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `off` and `mixed`: two or more canonical addresses, no read, so an
    # unreadable record is no new way for those runs to fail.
    for canonical in (FLEET, [*FLEET, BALANCER]):
        looked_up = _dns(
            monkeypatch, {"api.example": canonical, **REGIONAL_RECORDS}, drain=OSError("down")
        )
        discovery = collector.discover_receipt_keys(_gcp_settings())
        assert discovery == collector.ReceiptKeyDiscovery(_canonical_targets(canonical))
        assert not any(name.startswith("TXT ") for name in looked_up)


def test_the_balancer_setting_is_the_drain_records_payload_version() -> None:
    parse = collector.balancer_setting_from_txt
    assert parse([]) == "off"
    assert parse(["v1;us-west1"]) == "off"
    assert parse(["v2"]) == "off"
    assert parse(["v2;us-west1=operator"]) == "off"
    assert parse(["v3;balancer=mixed"]) == "mixed"
    assert parse(['"v3;balancer=only;europe-west4=rollout:12"']) == "only"
    for unknown in (["v3;balancer=off"], ["v3"], ["v3;mode=only"], ["v4;balancer=only"], ["v2", "v2"]):
        assert parse(unknown) is None


def test_the_drain_record_is_read_as_txt_without_a_search_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[tuple[str, str, bool]] = []

    def resolve(name: str, rdtype: str, *, lifetime: float, search: bool):
        asked.append((name, rdtype, search))
        if name.startswith("_rollout-drain.missing"):
            raise collector.dns.resolver.NXDOMAIN()
        return [SimpleNamespace(strings=(b"v3;balancer=", b"only"))]

    monkeypatch.setattr(collector.dns.resolver, "resolve", resolve)

    assert collector.balancer_setting("api.example") == "only"
    assert collector.balancer_setting("missing.example") == "off"
    assert asked == [
        ("_rollout-drain.api.example.", "TXT", False),
        ("_rollout-drain.missing.example.", "TXT", False),
    ]


def test_a_failed_regional_lookup_counts_only_while_the_regional_names_are_in_use(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    without_eu = dict(REGIONAL_RECORDS)
    del without_eu["api-europe-west4.quillrouter.com"]

    # `off`: a warning, as a failed lookup always was, and today's targets,
    # with one regional lookup failing or all of them.
    _dns(monkeypatch, {"api.example": FLEET, **without_eu})
    with caplog.at_level(logging.WARNING, logger=collector.__name__):
        discovery = collector.discover_receipt_keys(_gcp_settings())
    assert discovery == collector.ReceiptKeyDiscovery(_canonical_targets(FLEET), ())
    assert "receipt_key_dns_failed host=api.example endpoint=api-europe-west4.quillrouter.com" in caplog.text
    _dns(monkeypatch, {"api.example": FLEET})
    assert collector.discover_receipt_keys(_gcp_settings()) == collector.ReceiptKeyDiscovery(
        _canonical_targets(FLEET), ()
    )

    # `only`: that region's VMs are missed in this run, which the run reports.
    _dns(monkeypatch, {"api.example": [BALANCER], **without_eu})
    assert collector.discover_receipt_keys(_gcp_settings()) == collector.ReceiptKeyDiscovery(
        _canonical_targets([BALANCER, *SERVING_OUTSIDE_EU]),
        ("api-europe-west4.quillrouter.com",),
    )
    _dns(monkeypatch, {"api.example": [BALANCER]})
    assert collector.discover_receipt_keys(_gcp_settings()) == collector.ReceiptKeyDiscovery(
        _canonical_targets([BALANCER]), tuple(REGIONAL_RECORDS)
    )


def test_a_deployment_without_regional_names_looks_none_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    looked_up = _dns(monkeypatch, {"api.example": [BALANCER], **REGIONAL_RECORDS})

    targets = collector.discover_receipt_key_targets(
        _gcp_settings(synthetic_regional_probes_enabled=False)
    )

    assert targets == _canonical_targets([BALANCER])
    assert looked_up == ["api.example"]


def test_the_regional_names_are_added_only_for_one_address_no_region_lists() -> None:
    records = [set(cast(list[str], addresses)) for addresses in REGIONAL_RECORDS.values()]
    is_the_balancers = collector.canonical_name_is_the_balancers
    assert is_the_balancers(set(FLEET), records) is False
    assert is_the_balancers(set(US_CENTRAL), records) is False
    assert is_the_balancers({BALANCER, *FLEET}, records) is False
    # Two or more addresses are never `only`, whatever the regional records say.
    assert is_the_balancers({BALANCER, "198.51.100.9"}, records) is False
    assert is_the_balancers(set(US_CENTRAL), []) is False
    # One VM its region's own record lists.
    assert is_the_balancers({"192.0.2.11"}, records) is False
    assert is_the_balancers({BALANCER}, records) is True
    assert is_the_balancers({BALANCER}, []) is True
    # Nothing resolved for the canonical name: nothing to add to, as today.
    assert is_the_balancers(set(), records) is False


def test_a_regional_answer_is_its_own_only_under_its_own_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _dns(
        monkeypatch,
        {
            "api.example": [BALANCER],
            "api-us-central1.quillrouter.com": US_CENTRAL,
            "api-us-east4.quillrouter.com": "api.example",
        },
    )
    hot = collector._regional_answer("api.example", "api-us-central1.quillrouter.com")  # noqa: SLF001
    cold = collector._regional_answer("api.example", "api-us-east4.quillrouter.com")  # noqa: SLF001
    gone = collector._regional_answer("api.example", "api-us-west1.quillrouter.com")  # noqa: SLF001
    assert (hot.addresses, hot.own_record, hot.failed, hot.named) == (
        frozenset(US_CENTRAL),
        True,
        False,
        True,
    )
    assert (cold.addresses, cold.own_record, cold.failed, cold.named) == (
        frozenset({BALANCER}),
        False,
        False,
        True,
    )
    assert (gone.addresses, gone.own_record, gone.failed, gone.named) == (
        frozenset(),
        False,
        True,
        False,
    )
    # Case and the root's trailing dot do not make a name another.
    assert collector._same_host("API-us-central1.quillrouter.com.", "api-us-central1.quillrouter.com")  # noqa: SLF001
    # A resolver that names no canonical host: the answer is taken as the
    # name's own, which keeps the targets of `off` and `mixed` today's.
    _dns(monkeypatch, {"api-us-east4.quillrouter.com": US_CENTRAL}, canonical_names=False)
    unnamed = collector._regional_answer("api.example", "api-us-east4.quillrouter.com")  # noqa: SLF001
    assert (unnamed.own_record, unnamed.failed, unnamed.named) == (True, False, False)


def test_exactly_the_canonical_names_one_address_is_no_region_record() -> None:
    counts = collector.counts_as_region_record
    balancer = frozenset({BALANCER})

    def answer(addresses: list[str], *, own: bool, named: bool) -> collector.RegionalAnswer:
        return collector.RegionalAnswer(
            "api-us-east4.quillrouter.com", frozenset(addresses), own, False, named
        )

    # An alias never is.
    assert counts(answer([BALANCER], own=False, named=True), balancer) is False
    assert counts(answer(US_CENTRAL, own=False, named=True), balancer) is False
    for named in (True, False):
        # Exactly the canonical name's one address is what a cold region's
        # CNAME resolves to, unnamed or flattened under the region's own name.
        assert counts(answer([BALANCER], own=True, named=named), balancer) is False
        # Anything else of its own is a record, a mirror out of sync included
        # (discover_receipt_keys reports that one when unnamed).
        assert counts(answer(US_CENTRAL, own=True, named=named), balancer) is True
        assert counts(answer([BALANCER, "192.0.2.21"], own=True, named=named), balancer) is True
        assert counts(answer(US_CENTRAL, own=True, named=named), frozenset({US_CENTRAL[0]})) is True
        # Two or more canonical addresses: every own answer counts, as always.
        assert counts(answer(US_CENTRAL, own=True, named=named), frozenset(US_CENTRAL)) is True
        # With the balancer known, no answer that lists it is a record.
        skewed = answer([BALANCER, "192.0.2.21"], own=True, named=named)
        assert counts(skewed, balancer, BALANCER) is False
        assert counts(answer(US_CENTRAL, own=True, named=named), balancer, BALANCER) is True


def test_collection_through_the_balancer_records_each_vm_once_and_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _dns(monkeypatch, {"api.example": [BALANCER], **REGIONAL_RECORDS})
    payloads = {address: _gcp_payload(_jwk(address.encode())) for address in FLEET}
    # Through the balancer the run reaches one VM, whichever it chooses.
    payloads[BALANCER] = payloads[FLEET[3]]
    unreachable: set[str] = set()

    def fetch(target: collector.ReceiptKeyTarget, *, verify_tls: bool) -> dict[str, object]:
        assert target.host == "api.example"
        if target.connect_ip in unreachable:
            raise collector.httpx.ConnectError("connection refused")
        return payloads[target.connect_ip]

    monkeypatch.setattr(collector, "_fetch_receipt_key", fetch)
    monkeypatch.setattr(collector, "verify_gcp_attestation_chain", lambda _att, **_kwargs: None)
    store = InMemoryStore()

    result = collector.collect_receipt_keys(_gcp_settings(), store=store)

    assert result["discovered"] == len(FLEET) + 1
    assert result["errors"] == 0
    # One document per VM: the balancer's answer is a VM's own key again.
    assert result["appended"] == len(FLEET)
    assert result["refreshed"] == 1
    assert sorted(row.kid for row in store.list_receipt_keys()) == sorted(
        _kid(_jwk(address.encode())) for address in FLEET
    )

    # A VM that only a regional name reaches fails closed like any target.
    unreachable.add(FLEET[0])
    failing = InMemoryStore()
    result = collector.collect_receipt_keys(_gcp_settings(), store=failing)
    assert result["errors"] == 1
    assert _kid(_jwk(FLEET[0].encode())) not in {row.kid for row in failing.list_receipt_keys()}
    assert len(failing.list_receipt_keys()) == len(FLEET) - 1

    # A regional name that does not resolve is a region missed: an error, so
    # the pass is incomplete, while the other regions' keys are still kept.
    unreachable.clear()
    without_eu = {name: value for name, value in REGIONAL_RECORDS.items() if "europe" not in name}
    _dns(monkeypatch, {"api.example": [BALANCER], **without_eu})
    missed = InMemoryStore()
    result = collector.collect_receipt_keys(_gcp_settings(), store=missed)
    assert result["errors"] == 1
    assert result["discovered"] == len(SERVING_OUTSIDE_EU) + 1
    assert len(missed.list_receipt_keys()) == len(SERVING_OUTSIDE_EU)


@pytest.mark.parametrize(
    ("canonical", "errors"),
    [([BALANCER], len(REGIONAL_RECORDS)), ([*US_CENTRAL, *US_WEST, BALANCER], 0)],
    ids=["only", "mixed"],
)
def test_answers_without_canonical_names_fail_collection_only_under_only(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    canonical: list[str],
    errors: int,
) -> None:
    _dns(
        monkeypatch,
        {"api.example": canonical, **TWO_HOT_TWO_COLD},
        canonical_names=False,
    )
    payloads = {address: _gcp_payload(_jwk(address.encode())) for address in FLEET}
    payloads[BALANCER] = payloads[US_CENTRAL[0]]
    monkeypatch.setattr(
        collector, "_fetch_receipt_key", lambda target, **_kwargs: payloads[target.connect_ip]
    )
    monkeypatch.setattr(collector, "verify_gcp_attestation_chain", lambda _att, **_kwargs: None)
    store = InMemoryStore()

    with caplog.at_level(logging.WARNING, logger=collector.__name__):
        result = collector.collect_receipt_keys(_gcp_settings(), store=store)

    # Under `only` one error per unnamed answer, so the pass is incomplete,
    # and every VM the regional names list is still collected. Under `mixed`
    # the same resolver changes nothing.
    assert result["errors"] == errors
    assert ("carried no canonical name" in caplog.text) is bool(errors)
    assert sorted(row.kid for row in store.list_receipt_keys()) == sorted(
        _kid(_jwk(address.encode())) for address in [*US_CENTRAL, *US_WEST]
    )


def test_an_out_of_sync_mirror_without_canonical_names_fails_collection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The run reads as `off` and reaches one VM through the balancer. It
    # keeps that key but reports itself incomplete, so no heartbeat is sent.
    _dns(monkeypatch, {"api.example": [BALANCER], **MIRROR_OUT_OF_SYNC}, canonical_names=False)
    key = _gcp_payload(_jwk(US_CENTRAL[0].encode()))
    monkeypatch.setattr(collector, "_fetch_receipt_key", lambda _target, **_kwargs: key)
    monkeypatch.setattr(collector, "verify_gcp_attestation_chain", lambda _att, **_kwargs: None)
    store = InMemoryStore()

    result = collector.collect_receipt_keys(_gcp_settings(), store=store)

    assert result["discovered"] == 1
    assert result["errors"] == len(REGIONAL_RECORDS)
    assert [row.kid for row in store.list_receipt_keys()] == [_kid(_jwk(US_CENTRAL[0].encode()))]


def test_a_failed_regional_lookup_does_not_fail_collection_under_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    without_eu = {name: value for name, value in REGIONAL_RECORDS.items() if "europe" not in name}
    _dns(monkeypatch, {"api.example": FLEET, **without_eu})
    monkeypatch.setattr(
        collector,
        "_fetch_receipt_key",
        lambda target, **_kwargs: _gcp_payload(_jwk(target.connect_ip.encode())),
    )
    monkeypatch.setattr(collector, "verify_gcp_attestation_chain", lambda _att, **_kwargs: None)

    result = collector.collect_receipt_keys(_gcp_settings(), store=InMemoryStore())

    assert result["errors"] == 0
    assert result["discovered"] == result["appended"] == len(FLEET)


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
        "eat_nonce": [receipt_key_commitment(jwk).hex()],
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
