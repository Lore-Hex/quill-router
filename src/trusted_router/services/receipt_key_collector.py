"""Scheduled, fail-closed collection of per-re-mint enclave receipt evidence."""

from __future__ import annotations

import ipaddress
import json
import logging
import socket
import ssl
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import dns.exception
import dns.resolver
import httpx

from trusted_router.config import Settings, parse_gateway_region_targets
from trusted_router.enclave_regions import ENCLAVE_REGIONS
from trusted_router.receipt_keys import (
    GCP_ATTESTATION_KIND,
    attestation_commits_to_jwk,
    normalize_receipt_jwk,
    receipt_attestation_sha256,
    receipt_kid,
    verify_gcp_attestation_chain,
)
from trusted_router.regions import configured_regions
from trusted_router.storage import STORE
from trusted_router.storage_models import ReceiptKey, iso_now
from trusted_router.store_protocol import Store

logger = logging.getLogger(__name__)

RECEIPT_KEY_FETCH_TIMEOUT_SECONDS = 10.0
RECEIPT_KEY_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
RECEIPT_KEY_MAX_HISTORY_ENTRIES = 64
RECEIPT_KEY_MAX_TARGETS = 128
# The DNS reconciler's drain record, `_rollout-drain.<canonical API name>`,
# also carries the gateway load balancer's setting: `v1` and `v2` payloads (or
# no record) mean `off`, `v3;balancer=<mixed|only>;...` names the setting
# (quill-cloud-proxy tools/gcp_gateway_balancer.py, split_state_payload).
BALANCER_SETTING_RECORD_PREFIX = "_rollout-drain."
BALANCER_SETTING_LOOKUP_SECONDS = 3.0


@dataclass(frozen=True, order=True)
class ReceiptKeyTarget:
    host: str
    connect_ip: str


def _ipv4_addresses(host: str) -> list[str]:
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        return [str(literal)] if literal.version == 4 else []
    addresses = {
        str(sockaddr[0])
        for _family, _type, _proto, _canonname, sockaddr in socket.getaddrinfo(
            host,
            443,
            family=socket.AF_INET,
            type=socket.SOCK_STREAM,
        )
    }
    return sorted(addresses)


def _resolve(public_host: str, resolve_host: str) -> list[str]:
    """A name's IPv4 addresses. A failed lookup is a warning and no address."""

    try:
        return _ipv4_addresses(resolve_host)
    except OSError as exc:
        logger.warning(
            "receipt_key_dns_failed host=%s endpoint=%s error=%s",
            public_host,
            resolve_host,
            exc,
        )
        return []


def regional_gateway_hosts(settings: Settings) -> list[str]:
    """The GCP gateways' per-region names, one per enclave region.

    quill-cloud-proxy's DNS reconciler publishes each of these as the attested
    VMs of its own region, in every setting of the gateway load balancer
    (docs/design/gateway-load-balancer.md, step 3): the rollout's gates and the
    regional monitors need VM addresses there. A standalone deployment has no
    such names; TR_SYNTHETIC_REGIONAL_PROBES_ENABLED=false says so, as it does
    for the synthetic probes that derive the same names.
    """

    if not settings.synthetic_regional_probes_enabled:
        return []
    return [
        settings.regional_api_hostname_template.format(region=region)
        for region in configured_regions(settings)
        if region in ENCLAVE_REGIONS
    ]


@dataclass(frozen=True)
class RegionalAnswer:
    """One per-region name's IPv4 addresses, and whether they are its own.

    ``own_record`` is false when the resolver names another host as the
    canonical name (AI_CANONNAME): the name is an alias. A region that has not
    been promoted yet keeps its name as a CNAME to api.quillrouter.com, a
    mirror of the canonical API name, so it resolves to whatever the mirror
    holds, the balancer's address included. glibc, the control plane's
    resolver, always reports the canonical name. ``named`` is false when the
    answer carries none; such an answer is taken as the name's own
    (``own_record``), and counts_as_region_record and discover_receipt_keys
    decide what that is worth.
    """

    host: str
    addresses: frozenset[str]
    own_record: bool
    failed: bool
    named: bool


def _same_host(left: str, right: str) -> bool:
    return left.rstrip(".").casefold() == right.rstrip(".").casefold()


def _regional_answer(canonical_host: str, host: str) -> RegionalAnswer:
    try:
        answers = socket.getaddrinfo(
            host,
            443,
            family=socket.AF_INET,
            type=socket.SOCK_STREAM,
            flags=socket.AI_CANONNAME,
        )
    except OSError as exc:
        logger.warning(
            "receipt_key_dns_failed host=%s endpoint=%s error=%s",
            canonical_host,
            host,
            exc,
        )
        return RegionalAnswer(host, frozenset(), own_record=False, failed=True, named=False)
    canonname = next((answer[3] for answer in answers if answer[3]), "")
    return RegionalAnswer(
        host,
        frozenset(str(answer[4][0]) for answer in answers),
        own_record=not canonname or _same_host(canonname, host),
        failed=False,
        named=bool(canonname),
    )


def balancer_setting_from_txt(values: list[str]) -> str | None:
    """The balancer setting a drain record's TXT values carry, or None.

    No value is `off`, as the reconciler reads a missing record. More than
    one value, or a payload it would refuse, is None: unknown.
    """

    if not values:
        return "off"
    if len(values) != 1:
        return None
    parts = values[0].strip().strip('"').split(";")
    if parts[0] in {"v1", "v2"}:
        return "off"
    if parts[0] == "v3" and len(parts) >= 2:
        key, separator, mode = parts[1].partition("=")
        if key == "balancer" and separator and mode in {"mixed", "only"}:
            return mode
    return None


def _drain_record_values(name: str) -> list[str]:
    """A name's TXT values; none when the name or the record does not exist."""

    try:
        answer = dns.resolver.resolve(
            name.rstrip(".") + ".",
            "TXT",
            lifetime=BALANCER_SETTING_LOOKUP_SECONDS,
            search=False,
        )
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        return []
    return [
        b"".join(getattr(record, "strings", ())).decode("ascii", "replace") for record in answer
    ]


def balancer_setting(canonical_host: str) -> str | None:
    """The gateway load balancer's setting, from the reconciler's drain record.

    `off`, `mixed` or `only`; None when the record cannot be read or parsed.
    It is the record every reconciler pass reads together with the drains,
    and it is public DNS, so reading it needs no grant and no deploy setting.
    """

    name = BALANCER_SETTING_RECORD_PREFIX + canonical_host
    try:
        values = _drain_record_values(name)
    except (dns.exception.DNSException, OSError) as exc:
        logger.warning("receipt_key_balancer_setting_unread record=%s error=%s", name, exc)
        return None
    setting = balancer_setting_from_txt(values)
    if setting is None:
        logger.warning("receipt_key_balancer_setting_unread record=%s error=unsupported", name)
    return setting


def counts_as_region_record(
    answer: RegionalAnswer,
    canonical: frozenset[str],
    balancer: str | None = None,
) -> bool:
    """Whether a per-region answer counts as its region's own A record.

    An answer filed under another name is an alias and does not. One filed
    under the region's own name, or under none, does, except an answer that is
    exactly the canonical name's one address. A cold region's name is a CNAME
    to the api.quillrouter.com mirror of the canonical name, and a resolver
    that reports no canonical name, or a DNS provider that flattens the CNAME,
    files that answer under the region's own name or none. Under `only` it is
    the balancer's address, and it must not keep the collector on that
    address alone.

    The exact match holds only while the mirror equals the canonical name. The
    reconciler writes the mirror as a separate record, so for a moment it can
    differ (the balancer and a VM, against the balancer alone). So when the
    balancer's address is known (``balancer``, from the reconciler's setting:
    discover_receipt_keys), no answer that lists it is a region's record,
    whatever else it lists: a region's own record lists VMs only, in every
    setting. That catches a flattened answer of an out-of-sync mirror too. An
    unnamed answer is also reported by discover_receipt_keys whenever the
    canonical name is one address.

    With two or more canonical addresses (`off`, `mixed`) every own answer
    counts, as it always did; canonical_name_is_the_balancers is false there
    whatever the records say.
    """

    if not answer.own_record:
        return False
    if balancer is not None and balancer in answer.addresses:
        return False
    return len(canonical) != 1 or answer.addresses != canonical


def canonical_name_is_the_balancers(canonical: set[str], vm_records: list[set[str]]) -> bool:
    """Whether the canonical name is one address that no region's own record lists.

    That is the gateway load balancer's setting `only`: the canonical name
    holds the balancer's address alone, and a run through it reaches one VM.
    Under `off` and `mixed` the canonical name holds VM addresses, and the
    collector's targets must stay exactly what they were. Two conditions keep
    them so, either of which is enough:

    - The canonical name holds two or more addresses. The reconciler never
      shrinks it below two VMs, and `mixed` adds the balancer's beside them.
    - Its one address is a VM that its region's own A record lists.

    ``vm_records`` are the address sets of the per-region names that resolved
    to records of their own (counts_as_region_record). A cold region's CNAME
    is left out of them: it resolves to the canonical name's addresses, the
    balancer's included.
    """

    if len(canonical) != 1:
        return False
    return all(canonical.isdisjoint(addresses) for addresses in vm_records)


@dataclass(frozen=True)
class ReceiptKeyDiscovery:
    """One run's targets, and the per-region names it needed and could not use.

    ``unresolved`` did not resolve. ``unnamed`` resolved without a canonical
    name while the canonical name is one address, so the run cannot tell
    whether each is a region's own record or a cold region's CNAME, which is
    what deciding `only` rests on. ``setting_unread`` is true when the
    canonical name is one address and the balancer setting could not be read,
    so the run cannot tell whether that address is the balancer's.
    """

    targets: list[ReceiptKeyTarget]
    unresolved: tuple[str, ...] = ()
    unnamed: tuple[str, ...] = ()
    setting_unread: bool = False


def discover_receipt_keys(settings: Settings) -> ReceiptKeyDiscovery:
    """Resolve the gateway endpoints into one target per A record.

    The canonical name and every configured region target, as always. The GCP
    per-region names are added when the canonical name is the gateway load
    balancer's one address (canonical_name_is_the_balancers). Their targets
    carry the canonical name as SNI and Host, as a canonical target does, so
    an address both resolve to is one target. The balancer's address stays a
    target: the key it returns is one VM's, reached twice, and one document in
    the log, whose identity is (kid, att_sha256).

    While the per-region names are in use, a name that does not resolve is a
    region whose VMs this run misses: it is returned as unresolved, and the
    collection counts it as an error. Otherwise a failed lookup is a warning,
    as it always was.

    Whenever the canonical name is one address, the balancer setting is read
    from the reconciler's drain record. While it is `mixed` or `only` the
    reconciler never publishes the canonical name as one VM (under `mixed`
    the floor keeps VM addresses there), so that one address is the
    balancer's, and no answer that lists it counts as a region's record
    (counts_as_region_record). `mixed` counts too because the record changes
    before the canonical name does, and a cache can still hold it. A record
    that cannot be read is an error. Also whenever the canonical name is one
    address, every per-region answer that carries no canonical name is
    returned as unnamed, and the collection counts it as an error. Deciding
    `only` rests on telling a cold region's CNAME from a promoted region's
    record, which such an answer cannot show, so the run never accepts it
    silently, whichever way the decision went.
    Under `off` and `mixed` the canonical name holds two or more addresses,
    and nothing is reported.
    """

    canonical_host = urlsplit(settings.api_base_url).hostname
    if not canonical_host:
        raise ValueError("TR_API_BASE_URL has no hostname")
    canonical = _resolve(canonical_host, canonical_host)
    targets: set[ReceiptKeyTarget] = {
        ReceiptKeyTarget(host=canonical_host, connect_ip=address) for address in canonical
    }
    for entry in parse_gateway_region_targets(settings.synthetic_gateway_region_targets):
        public_host = entry.public_host or canonical_host
        for address in _resolve(public_host, entry.connect_host):
            targets.add(ReceiptKeyTarget(host=public_host, connect_ip=address))

    regional = [
        _regional_answer(canonical_host, regional_host)
        for regional_host in regional_gateway_hosts(settings)
    ]
    unresolved: tuple[str, ...] = ()
    unnamed: tuple[str, ...] = ()
    setting_unread = False
    balancer: str | None = None
    canonical_addresses = frozenset(canonical)
    if len(canonical_addresses) == 1 and regional:
        unnamed = tuple(
            answer.host for answer in regional if not answer.failed and not answer.named
        )
        setting = balancer_setting(canonical_host)
        if setting is None:
            setting_unread = True
        elif setting != "off":
            (balancer,) = canonical_addresses
    vm_records = [
        set(answer.addresses)
        for answer in regional
        if counts_as_region_record(answer, canonical_addresses, balancer)
    ]
    if canonical_name_is_the_balancers(set(canonical), vm_records):
        logger.info(
            "receipt_key_regional_names_added host=%s names=%d",
            canonical_host,
            len(regional),
        )
        for answer in regional:
            for address in answer.addresses:
                targets.add(ReceiptKeyTarget(host=canonical_host, connect_ip=address))
        unresolved = tuple(answer.host for answer in regional if answer.failed)
    ordered = sorted(targets)
    if len(ordered) > RECEIPT_KEY_MAX_TARGETS:
        logger.error(
            "receipt_key_target_limit_exceeded discovered=%d limit=%d",
            len(ordered),
            RECEIPT_KEY_MAX_TARGETS,
        )
    return ReceiptKeyDiscovery(
        ordered[:RECEIPT_KEY_MAX_TARGETS], unresolved, unnamed, setting_unread
    )


def discover_receipt_key_targets(settings: Settings) -> list[ReceiptKeyTarget]:
    """The targets of discover_receipt_keys."""

    return discover_receipt_keys(settings).targets


def _fetch_receipt_key(target: ReceiptKeyTarget, *, verify_tls: bool) -> dict[str, Any]:
    request_url = f"https://{target.connect_ip}/receipt-key"
    verify: bool | ssl.SSLContext = verify_tls
    if not verify_tls:
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        verify = context
    with httpx.Client(
        timeout=RECEIPT_KEY_FETCH_TIMEOUT_SECONDS,
        verify=verify,
        follow_redirects=False,
    ) as client:
        request = client.build_request(
            "GET",
            request_url,
            headers={"Host": target.host, "Accept": "application/json"},
            extensions={"sni_hostname": target.host},
        )
        response = client.send(request, stream=True)
        try:
            response.raise_for_status()
            body = bytearray()
            for chunk in response.iter_bytes(chunk_size=64 * 1024):
                body.extend(chunk)
                if len(body) > RECEIPT_KEY_MAX_RESPONSE_BYTES:
                    raise ValueError("receipt-key response exceeds size limit")
            payload = json.loads(body)
        finally:
            response.close()
    if not isinstance(payload, dict):
        raise ValueError("receipt-key response is not an object")
    return payload


def _fetch_receipt_key_with_retry(target: ReceiptKeyTarget, *, verify_tls: bool) -> dict[str, Any]:
    # GET only: retry one transient read/connect failure on a fresh connection.
    # Parsing, TLS verification, attestation and storage errors never retry.
    for attempt in range(2):
        try:
            return _fetch_receipt_key(target, verify_tls=verify_tls)
        except (httpx.ReadTimeout, httpx.ConnectTimeout, httpx.ReadError, httpx.RemoteProtocolError):
            if attempt:
                raise
            time.sleep(0.25)
    raise AssertionError("receipt-key retry exhausted without a result")


def _record_from_payload(
    payload: dict[str, Any],
    *,
    plane: str,
    seen_at: str,
    history: bool = False,
) -> ReceiptKey:
    kid = payload.get("kid")
    jwk = payload.get("jwk")
    att = payload.get("att")
    att_kind = payload.get("att_kind")
    if not isinstance(kid, str) or not kid:
        raise ValueError("receipt-key response has no kid")
    if not isinstance(jwk, dict):
        raise ValueError("receipt-key response has no JWK")
    if not isinstance(att, str) or not att:
        raise ValueError("receipt-key response has no attestation")
    if not isinstance(att_kind, str) or not att_kind:
        raise ValueError("receipt-key response has no attestation kind")
    narrowed_jwk = normalize_receipt_jwk(jwk)
    if kid != receipt_kid(narrowed_jwk):
        raise ValueError("receipt-key kid does not match JWK x")
    if not attestation_commits_to_jwk(att, att_kind, narrowed_jwk):
        raise ValueError("receipt-key attestation does not contain the key commitment")
    att_sha256 = receipt_attestation_sha256(att, att_kind)
    claimed_att_sha256 = payload.get("att_sha256")
    if claimed_att_sha256 is not None and claimed_att_sha256 != att_sha256:
        raise ValueError("receipt-key attestation hash does not match document bytes")

    verified = False
    if att_kind == GCP_ATTESTATION_KIND:
        if history:
            # History exists specifically to preserve past documents through a
            # collector outage.  Verify its issuer signature, chain, claims,
            # debug state, and key commitment exactly as current evidence, but
            # do not reject it merely because its validity window has ended.
            verify_gcp_attestation_chain(att, allow_expired=True)
        else:
            verify_gcp_attestation_chain(att)
        verified = True
    return ReceiptKey(
        kid=kid,
        jwk=narrowed_jwk,
        att=att,
        att_kind=att_kind,
        plane=plane,
        first_seen=seen_at,
        last_seen=seen_at,
        att_sha256=att_sha256,
        verified=verified,
    )


def _observe_record(
    store: Store,
    record: ReceiptKey,
    result: dict[str, int],
    *,
    refresh_last_seen: bool = True,
) -> None:
    outcome = store.observe_receipt_key(record, refresh_last_seen=refresh_last_seen)
    if outcome in {"appended", "refreshed"}:
        result[outcome] += 1
    elif outcome == "unchanged":
        result["unchanged"] += 1
    else:
        result["skipped"] += 1


def _collect_history(
    payload: dict[str, Any],
    *,
    plane: str,
    seen_at: str,
    store: Store,
    result: dict[str, int],
    target: ReceiptKeyTarget,
) -> None:
    if "att_history" not in payload:
        return
    history = payload.get("att_history")
    if not isinstance(history, list):
        result["skipped"] += 1
        logger.warning(
            "receipt_key_history_skipped host=%s ip=%s index=all error=not-a-list",
            target.host,
            target.connect_ip,
        )
        return
    if len(history) > RECEIPT_KEY_MAX_HISTORY_ENTRIES:
        result["skipped"] += 1
        logger.warning(
            "receipt_key_history_truncated host=%s ip=%s count=%d limit=%d",
            target.host,
            target.connect_ip,
            len(history),
            RECEIPT_KEY_MAX_HISTORY_ENTRIES,
        )
        history = history[:RECEIPT_KEY_MAX_HISTORY_ENTRIES]
    # The enclave history contains documents that stopped being current before
    # this response.  It does not carry an observation timestamp, so reserve
    # the immediately preceding second for newly discovered history.  More
    # importantly, do not refresh historical last_seen on every poll: otherwise
    # thousands of old versions can tie with and evict a live current document
    # from a bounded newest-first read.
    history_seen_at = (
        datetime.fromisoformat(seen_at.replace("Z", "+00:00")) - timedelta(seconds=1)
    ).isoformat().replace("+00:00", "Z")
    for index, item in enumerate(history):
        try:
            if not isinstance(item, dict):
                raise ValueError("history entry is not an object")
            history_payload = {
                "kid": payload.get("kid"),
                "jwk": payload.get("jwk"),
                "att": item.get("att"),
                "att_kind": item.get("att_kind"),
                "att_sha256": item.get("att_sha256"),
            }
            record = _record_from_payload(
                history_payload,
                plane=plane,
                seen_at=history_seen_at,
                history=True,
            )
        except ValueError as exc:
            result["skipped"] += 1
            logger.warning(
                "receipt_key_history_skipped host=%s ip=%s index=%d error=%s",
                target.host,
                target.connect_ip,
                index,
                exc,
            )
            continue
        # Storage faults are target failures, just as they are for the current
        # document.  Do not mislabel them as malformed enclave history.
        _observe_record(store, record, result, refresh_last_seen=False)


def collect_receipt_keys(
    settings: Settings,
    *,
    store: Store = STORE,
) -> dict[str, int]:
    """Collect one key from each live DNS endpoint without trusting failures."""

    discovery = discover_receipt_keys(settings)
    targets = discovery.targets
    result = {
        "discovered": len(targets),
        "fetched": 0,
        "appended": 0,
        "refreshed": 0,
        "unchanged": 0,
        "skipped": 0,
        "errors": 0,
    }
    for regional_host in discovery.unresolved:
        # The canonical name is the balancer's: this region's VMs are not
        # reached in this run, so the run is incomplete.
        result["errors"] += 1
        logger.warning(
            "receipt_key_collection_failed host=%s ip=none error=the per-region "
            "name did not resolve while the canonical name is the balancer's",
            regional_host,
        )
    for regional_host in discovery.unnamed:
        # The resolver named no canonical host for this region's answer, so
        # the run cannot tell its record from a cold region's CNAME, which is
        # what deciding `only` rests on. The run is incomplete.
        result["errors"] += 1
        logger.warning(
            "receipt_key_collection_failed host=%s ip=none error=the per-region "
            "answer carried no canonical name while the canonical name is one address",
            regional_host,
        )
    if discovery.setting_unread:
        # The canonical name is one address, and without the setting the run
        # cannot tell whether it is the balancer's. The run is incomplete.
        result["errors"] += 1
        logger.warning(
            "receipt_key_collection_failed host=%s ip=none error=the balancer setting "
            "could not be read while the canonical name is one address",
            BALANCER_SETTING_RECORD_PREFIX + (urlsplit(settings.api_base_url).hostname or ""),
        )
    plane = urlsplit(settings.api_base_url).hostname or settings.trusted_domain
    for target in targets:
        try:
            payload = _fetch_receipt_key_with_retry(
                target,
                verify_tls=not settings.synthetic_canonical_attested,
            )
            result["fetched"] += 1
            seen_at = iso_now()
            record = _record_from_payload(payload, plane=plane, seen_at=seen_at)
            _observe_record(store, record, result)
            _collect_history(
                payload,
                plane=plane,
                seen_at=seen_at,
                store=store,
                result=result,
                target=target,
            )
        except Exception as exc:
            # One bad or unreachable instance cannot suppress observations
            # from its siblings, but its key must fail closed.
            result["errors"] += 1
            logger.warning(
                "receipt_key_collection_failed host=%s ip=%s error=%s",
                target.host,
                target.connect_ip,
                exc,
            )
    return result
