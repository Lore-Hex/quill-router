from __future__ import annotations

import base64
import binascii
import datetime
import hmac
import ipaddress
import json
import logging
import os
import re
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal, NamedTuple
from urllib.parse import urlsplit

from pydantic import Field, PrivateAttr, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from trusted_router.enclave_regions import ENCLAVE_REGIONS
from trusted_router.money import DEFAULT_SIGNUP_CREDIT_MICRODOLLARS
from trusted_router.token_auction import GRADE_INDEX_CODES
from trusted_router.trust_ownership import (
    TRUST_OWNER_MUTATION_BUDGET,
    TRUST_REPLICATED_COLUMN_COUNT,
)

logger = logging.getLogger(__name__)

# One expiry covers the whole evidence window; renewal deploys are unacceptable.
# Stop early via the runtime stop marker / CLI (#2053) or an opt-out PR; this
# upper bound turns a forgotten canary off.
SHADOW_CANARY_MAX_SECONDS = 14 * 86400
_LOGGED_SHADOW_EXPIRY_ERRORS: set[str] = set()


def parse_shadow_expiry(raw: str, now: float | None = None) -> float:
    """Strictly parse a shadow canary expiry; raises ValueError when invalid.

    Deploy tests and the activation tool use this directly. Settings instead
    treat an invalid value as already expired, so a shadow-only typo can never
    fail a production revision's configuration.
    """
    try:
        instant = datetime.datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError("async settle shadow expiry must be an ISO-8601 instant") from error
    if instant.tzinfo is None:
        raise ValueError("async settle shadow expiry needs an explicit UTC offset")
    expiry = instant.timestamp()
    if expiry - (time.time() if now is None else now) > SHADOW_CANARY_MAX_SECONDS:
        raise ValueError("async settle shadow expiry exceeds the canary maximum")
    return expiry

# Target names the synthetic monitor already assigns itself. A configured
# entry reusing one would quietly merge two different measurements into one
# status component, so it is rejected instead.
_RESERVED_SYNTHETIC_TARGET_NAMES = frozenset({"canonical", "control-plane"})
_GATEWAY_REGION_TARGET_NAME_CHARACTERS = set("abcdefghijklmnopqrstuvwxyz0123456789-_.")
_GATEWAY_REGION_CONNECT_HOST_CHARACTERS = set("abcdefghijklmnopqrstuvwxyz0123456789-.")
# An entry name that LOOKS like a cloud region ("eu-west-1", or the zonal
# "eu-west-1a") is published to the world as that region's health, so it has
# to actually be that region's endpoint. Names that are not region-shaped
# ("ireland") are left alone — there is nothing to cross-check them against.
_REGION_SHAPED_NAME = re.compile(r"^[a-z]{2}(?:-[a-z]+)+-\d+[a-z]?$")


def _elb_region(connect_host: str) -> str | None:
    """Region an AWS ELB hostname lives in, or None if it is not one.

    ``<lb>-<id>.elb.<region>.amazonaws.com`` and the per-AZ zonal form
    ``<az>.<lb>-<id>.elb.<region>.amazonaws.com``.
    """
    labels = connect_host.split(".")
    if labels[-2:] != ["amazonaws", "com"] or "elb" not in labels:
        return None
    region_index = labels.index("elb") + 1
    if region_index >= len(labels) - 2:
        return None
    return labels[region_index]


_SETTLEMENT_PLANE_NAME_CHARACTERS = set("abcdefghijklmnopqrstuvwxyz0123456789-")


def parse_settlement_inbound_tokens(raw: str) -> dict[str, str]:
    """Parse ``TR_FEDERATION_SETTLEMENT_INBOUND_TOKENS`` into {token: plane}.

    Keyed by TOKEN because that is the lookup the request handler performs:
    which token authenticated decides which plane is speaking. Every
    malformed entry RAISES — a skipped entry is a peer that silently cannot
    settle, which surfaces weeks later as a backlog nobody can explain.

    Duplicate token values are rejected outright: one secret matching two
    plane names would make source identity ambiguous, and the insert-once
    key (source_plane, authorization_id) is only as strong as that identity.
    """
    if not raw.strip():
        return {}
    by_token: dict[str, str] = {}
    seen_planes: set[str] = set()
    for chunk in raw.split(","):
        entry = chunk.strip()
        plane, separator, token = entry.partition("=")
        plane = plane.strip().casefold()
        token = token.strip()
        if not separator or not plane or not token:
            raise ValueError(
                "TR_FEDERATION_SETTLEMENT_INBOUND_TOKENS entries must be "
                "'plane=token'; got a malformed entry"
            )
        if not set(plane) <= _SETTLEMENT_PLANE_NAME_CHARACTERS:
            raise ValueError(
                "TR_FEDERATION_SETTLEMENT_INBOUND_TOKENS plane names may only "
                f"contain lowercase letters, digits and '-'; got {plane!r}"
            )
        if plane in seen_planes:
            raise ValueError(
                f"TR_FEDERATION_SETTLEMENT_INBOUND_TOKENS plane {plane!r} is duplicated"
            )
        if token in by_token:
            raise ValueError(
                "TR_FEDERATION_SETTLEMENT_INBOUND_TOKENS has two planes sharing "
                "one token; source identity would be ambiguous"
            )
        if len(token) < 32:
            raise ValueError(
                "TR_FEDERATION_SETTLEMENT_INBOUND_TOKENS tokens must be at "
                "least 32 characters; this secret authorizes ledger debits"
            )
        seen_planes.add(plane)
        by_token[token] = plane
    return by_token


class GatewayRegionTarget(NamedTuple):
    """One region's probe endpoint.

    ``public_host`` is the name the probe puts in SNI and Host. It is empty for
    the normal case — every replica serving one shared public name, which is
    how GCP and AWS are built — and the probe then uses the canonical
    ``api_base_url``.

    It exists because Azure is NOT built that way yet. Each Azure region serves
    its own hostname (``api-azure`` / ``api-azure-syd``) because the shared
    ACME cache is disabled there, so probing australiaeast with the canonical
    SNI asks it for a certificate it does not hold: the handshake fails and a
    perfectly healthy region reports DOWN. A status page that cries wolf is not
    a safer failure than one that stays quiet — it is a page nobody reads.

    When the shared cache lands and both Azure regions serve one name, this
    field simply goes unset again and the canonical path takes over.
    """

    name: str
    connect_host: str
    public_host: str = ""


def parse_gateway_region_targets(raw: str) -> tuple[GatewayRegionTarget, ...]:
    """Parse ``TR_SYNTHETIC_GATEWAY_REGION_TARGETS`` into region targets.

    Format: ``name=connect_host`` or ``name=connect_host@public_host``,
    comma-separated. Blank/unset yields an empty tuple — the
    single-canonical-target behaviour every deployment had before this setting
    existed.

    Every malformed entry RAISES. Skipping one would publish a status page
    that silently stops measuring an enclave: the component would vanish (its
    probe target is gone) rather than go red, which is the failure mode this
    whole feature exists to remove.
    """
    if not raw.strip():
        return ()
    entries: list[GatewayRegionTarget] = []
    seen: set[str] = set()
    for chunk in raw.split(","):
        entry = chunk.strip()
        name, separator, endpoint = entry.partition("=")
        name = name.strip().casefold()
        connect_host, _, public_host = endpoint.strip().casefold().partition("@")
        connect_host = connect_host.strip().rstrip(".")
        public_host = public_host.strip().rstrip(".")
        if not separator or not name or not connect_host:
            raise ValueError(
                "TR_SYNTHETIC_GATEWAY_REGION_TARGETS entries must be "
                f"'name=connect_host' or 'name=connect_host@public_host'; got {entry!r}"
            )
        if not set(name) <= _GATEWAY_REGION_TARGET_NAME_CHARACTERS:
            raise ValueError(
                "TR_SYNTHETIC_GATEWAY_REGION_TARGETS name may only contain "
                f"letters, digits, '-', '_' and '.'; got {name!r}"
            )
        if name in _RESERVED_SYNTHETIC_TARGET_NAMES:
            raise ValueError(f"TR_SYNTHETIC_GATEWAY_REGION_TARGETS name {name!r} is reserved")
        if name in seen:
            raise ValueError(f"TR_SYNTHETIC_GATEWAY_REGION_TARGETS name {name!r} is duplicated")
        # A bare hostname or IP literal only: a scheme, port, or path here
        # would be silently dropped by the connect path (it dials host:443 of
        # the canonical URL), i.e. a probe measuring something other than what
        # the operator wrote.
        if not set(connect_host) <= _GATEWAY_REGION_CONNECT_HOST_CHARACTERS:
            raise ValueError(
                "TR_SYNTHETIC_GATEWAY_REGION_TARGETS connect host must be a bare "
                f"hostname or IPv4 literal; got {connect_host!r}"
            )
        # An empty public host means "@" was written with nothing after it,
        # which reads as an override and silently is not one.
        if "@" in endpoint and not public_host:
            raise ValueError(
                "TR_SYNTHETIC_GATEWAY_REGION_TARGETS public host after '@' must not "
                f"be empty; got {entry!r}"
            )
        if public_host and not set(public_host) <= _GATEWAY_REGION_CONNECT_HOST_CHARACTERS:
            raise ValueError(
                "TR_SYNTHETIC_GATEWAY_REGION_TARGETS public host must be a bare "
                f"hostname; got {public_host!r}"
            )
        # THE name/endpoint binding, cross-checked. Everything downstream —
        # the target name, its target_region, its public status component —
        # comes from `name`, and nothing else ever re-derives it from the
        # endpoint. Two sibling NLB hostnames differ only in a 16-hex-char
        # middle segment, so transposing them is an easy edit to get wrong
        # and its consequence is the worst one available: the page reports
        # Ireland's health under Paris's name, so an operator failing over
        # reads the page and evacuates the region that is actually healthy.
        elb_region = _elb_region(connect_host)
        if (
            elb_region is not None
            and _REGION_SHAPED_NAME.match(name)
            and not name.startswith(elb_region)
        ):
            raise ValueError(
                f"TR_SYNTHETIC_GATEWAY_REGION_TARGETS name {name!r} does not match "
                f"its connect host's region {elb_region!r} ({connect_host!r}); the "
                "name is what the public status page calls this endpoint"
            )
        seen.add(name)
        entries.append(GatewayRegionTarget(name, connect_host, public_host))
    return tuple(entries)


def _comma_set(raw: str, *, primary: str | None = None) -> tuple[str, ...]:
    """Parse a comma-separated setting into a de-duplicated ordered tuple.

    ``primary`` is prepended when given, so the value that should be serving
    leads the set regardless of where it appears in the configured string.
    """
    values = [primary.strip()] if primary and primary.strip() else []
    values.extend(value.strip() for value in raw.split(",") if value.strip())
    return tuple(dict.fromkeys(values))


# Upper bound for TR_AUCTION_OFFERED_GRANT_MAX_AGE_SECONDS (31 days, matching
# token_auction.book.MAX_OFFERED_AGE_SECONDS). Kept as a literal here so
# importing trusted_router.config never imports token_auction.book or psycopg.
AUCTION_MAX_OFFERED_GRANT_AGE_SECONDS = 31 * 24 * 3600

_AUCTION_SCHEMA_RE = re.compile(r"\A[a-z_][a-z0-9_]*\Z")
_AUCTION_SCHEMA_MAX_BYTES = 63
_AUCTION_FORBIDDEN_SCHEMAS = frozenset({"public", "information_schema"})
_PEM_CERT_BLOCK_RE = re.compile(
    r"-----BEGIN CERTIFICATE-----\n([A-Za-z0-9+/=\s]+?)\n-----END CERTIFICATE-----"
)


def auction_dsn_destinations_are_tcp(params: Mapping[str, Any]) -> bool:
    """True when every destination of a parsed libpq connection string is TCP.

    libpq takes ``host`` and ``hostaddr`` as comma-separated lists, one entry
    per destination. A destination is TCP when its ``hostaddr`` is set, or when
    its ``host`` is set and is not a socket: a ``host`` that begins with ``/``
    is a Unix socket directory and one that begins with ``@`` is an abstract
    socket. A destination with neither is libpq's default, which is a Unix
    socket. On a socket libpq makes no TLS handshake, so ``sslmode`` and the
    certificate authority are ignored there.
    """
    hosts = str(params.get("host") or "").split(",")
    addrs = str(params.get("hostaddr") or "").split(",")
    for index in range(max(len(hosts), len(addrs))):
        host = hosts[index].strip() if index < len(hosts) else ""
        addr = addrs[index].strip() if index < len(addrs) else ""
        if addr:
            continue
        if not host or host.startswith(("/", "@")):
            return False
    return True


def validate_auction_ca_pem(raw: str) -> str:
    """Validate ``TR_AUCTION_DATABASE_CA_PEM`` as one or more X.509 PEM certificates."""
    if not isinstance(raw, str):
        raise ValueError("TR_AUCTION_DATABASE_CA_PEM must be a PEM certificate string")
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        raise ValueError("TR_AUCTION_DATABASE_CA_PEM must not be empty")
    matches = list(_PEM_CERT_BLOCK_RE.finditer(normalized))
    if not matches:
        raise ValueError(
            "TR_AUCTION_DATABASE_CA_PEM must contain one or more PEM certificates "
            "(-----BEGIN CERTIFICATE----- ... -----END CERTIFICATE-----)"
        )
    # Lazy import so importing trusted_router.config does not pull in cryptography.
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    blocks: list[str] = []
    pos = 0
    for match in matches:
        if normalized[pos : match.start()].strip():
            raise ValueError(
                "TR_AUCTION_DATABASE_CA_PEM must contain only PEM certificates "
                "(no private keys, truncated blocks, or extra text)"
            )
        payload = "".join(match.group(1).split())
        if not payload:
            raise ValueError("TR_AUCTION_DATABASE_CA_PEM contains an empty certificate block")
        try:
            decoded = base64.b64decode(payload, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError(
                "TR_AUCTION_DATABASE_CA_PEM contains a malformed base64 certificate body"
            ) from exc
        if not decoded:
            raise ValueError("TR_AUCTION_DATABASE_CA_PEM contains an empty certificate block")
        cert: x509.Certificate | None = None
        try:
            cert = x509.load_der_x509_certificate(decoded)
        except ValueError:
            cert = None
        if cert is None:
            raise ValueError(
                "TR_AUCTION_DATABASE_CA_PEM contains a block that is not a valid X.509 certificate"
            )
        blocks.append(cert.public_bytes(serialization.Encoding.PEM).decode("ascii").rstrip("\n"))
        pos = match.end()
    if normalized[pos:].strip():
        raise ValueError(
            "TR_AUCTION_DATABASE_CA_PEM must contain only complete PEM certificates "
            "(no private keys, truncated blocks, or trailing text)"
        )
    return "\n".join(blocks) + "\n"


def validate_auction_database_schema(raw: str) -> str:
    """Validate ``TR_AUCTION_DATABASE_SCHEMA`` as a dedicated PostgreSQL schema name."""
    if not isinstance(raw, str) or not _AUCTION_SCHEMA_RE.fullmatch(raw):
        raise ValueError(
            "TR_AUCTION_DATABASE_SCHEMA must be a plain lowercase PostgreSQL identifier "
            "matching [a-z_][a-z0-9_]*"
        )
    if len(raw.encode("utf-8")) > _AUCTION_SCHEMA_MAX_BYTES:
        raise ValueError(
            f"TR_AUCTION_DATABASE_SCHEMA must be at most {_AUCTION_SCHEMA_MAX_BYTES} bytes"
        )
    if raw in _AUCTION_FORBIDDEN_SCHEMAS or raw.startswith("pg_"):
        raise ValueError(
            "TR_AUCTION_DATABASE_SCHEMA must name a dedicated schema (not public, "
            "information_schema, or a pg_* system schema)"
        )
    return raw


def parse_auction_grades(raw: str) -> tuple[str, ...]:
    """Parse ``TR_AUCTION_GRADES`` into an ordered tuple of known grade names.

    Rejects empty strings, empty entries, duplicates, and names outside
    ``GRADE_INDEX_CODES``.
    """
    if not isinstance(raw, str):
        raise ValueError("TR_AUCTION_GRADES must be a comma-separated string")
    grades: list[str] = []
    seen: set[str] = set()
    for chunk in raw.split(","):
        name = chunk.strip()
        if not name:
            raise ValueError("TR_AUCTION_GRADES must not contain empty grade names")
        if name not in GRADE_INDEX_CODES:
            allowed = ", ".join(GRADE_INDEX_CODES)
            raise ValueError(
                f"TR_AUCTION_GRADES contains unknown grade {name!r}; expected one of: {allowed}"
            )
        if name in seen:
            raise ValueError(f"TR_AUCTION_GRADES contains duplicate grade {name!r}")
        seen.add(name)
        grades.append(name)
    return tuple(grades)


_AUCTION_OVERLOAD_STATUS_ITEM_RE = re.compile(r"\A([0-9]+)(?:\s*-\s*([0-9]+))?\Z")


def parse_auction_overload_statuses(raw: str) -> frozenset[int]:
    """Parse ``TR_AUCTION_OVERLOAD_STATUSES`` into HTTP status codes (100..599).

    Accepts comma-separated whole numbers and inclusive ranges ``A-B`` (spaces
    around the dash allowed), dropping empty items between commas. Rejects
    non-numeric items, reversed ranges, out-of-range codes, and values that
    name no status code at all.
    """
    if not isinstance(raw, str):
        raise ValueError("TR_AUCTION_OVERLOAD_STATUSES must be a comma-separated string")
    statuses: set[int] = set()
    for chunk in raw.split(","):
        item = chunk.strip()
        if not item:
            continue
        match = _AUCTION_OVERLOAD_STATUS_ITEM_RE.fullmatch(item)
        if match is None:
            raise ValueError(
                "TR_AUCTION_OVERLOAD_STATUSES entries must be whole numbers or ranges "
                f"'A-B'; got {item!r}"
            )
        lo = int(match.group(1))
        hi = lo if match.group(2) is None else int(match.group(2))
        if not (100 <= lo <= 599 and 100 <= hi <= 599):
            raise ValueError(
                f"TR_AUCTION_OVERLOAD_STATUSES codes must be between 100 and 599; got {item!r}"
            )
        if lo > hi:
            raise ValueError(
                f"TR_AUCTION_OVERLOAD_STATUSES range must have start <= end; got {item!r}"
            )
        statuses.update(range(lo, hi + 1))
    if not statuses:
        raise ValueError("TR_AUCTION_OVERLOAD_STATUSES must name at least one status code")
    return frozenset(statuses)


def parse_auction_allowed_workspaces(raw: str) -> frozenset[str]:
    """Parse ``TR_AUCTION_ALLOWED_WORKSPACES`` into a set of workspace ids.

    An empty (or whitespace-only) value returns the empty set, meaning every
    workspace is allowed. A non-empty value that contains no workspace ids
    after splitting on commas (for example ``","`` or ``" , "``) raises
    ``ValueError`` so a misconfiguration cannot silently open Pool to everyone.
    """
    if not isinstance(raw, str):
        raise ValueError("TR_AUCTION_ALLOWED_WORKSPACES must be a comma-separated string")
    if not raw.strip():
        return frozenset()
    workspaces = frozenset(item.strip() for item in raw.split(",") if item.strip())
    if not workspaces:
        raise ValueError(
            "TR_AUCTION_ALLOWED_WORKSPACES must name at least one workspace id when set"
        )
    return workspaces


# Credential-bearing settings are owned by explicit process surfaces.  This
# table is intentionally importable by the mutation-sensitive contract test:
# adding a credential requires naming every process allowed to receive it.
SERVICE_SURFACE_SECRET_OWNERS: dict[str, frozenset[str]] = {
    "postgres_dsn": frozenset({"public", "control", "internal", "observer"}),
    "postgres_iam_auth": frozenset({"public", "control", "internal", "observer"}),
    "auction_database_url": frozenset({"control", "internal"}),
    "clickhouse_url": frozenset({"control", "internal"}),
    "clickhouse_password": frozenset({"control", "internal"}),
    "provider_analytics_clickhouse_url": frozenset({"control"}),
    "provider_analytics_clickhouse_password": frozenset({"control"}),
    "operational_analytics_clickhouse_url": frozenset(
        {"public", "control", "internal", "observer"}
    ),
    # The write USER is not in this map: it is a username with a non-empty
    # default, not a secret, exactly like the read user above it. Only the
    # credential is surface-restricted.
    "operational_analytics_clickhouse_write_password": frozenset({"control", "internal"}),
    "operational_analytics_clickhouse_password": frozenset(
        {"public", "control", "internal", "observer"}
    ),
    "sentry_dsn": frozenset({"public", "control", "internal", "observer", "settle-drain"}),
    "google_data_manager_kms_key_name": frozenset({"control"}),
    "attribution_cookie_key": frozenset({"public", "control"}),
    "attribution_cookie_secret": frozenset({"public", "control"}),
    "internal_gateway_token": frozenset({"internal"}),
    "managed_key_funding_token": frozenset({"internal"}),
    "operator_token": frozenset({"internal"}),
    # Internal owns this only for synthetic/Sentry routes; its billing routes
    # still select internal_gateway_token by path.
    "observer_internal_token": frozenset({"internal", "observer"}),
    "stripe_webhook_secret": frozenset({"control"}),
    "stripe_secret_key": frozenset({"control", "actions"}),
    "gift_card_secret": frozenset({"control"}),
    "paypal_client_id": frozenset({"control"}),
    "paypal_client_secret": frozenset({"control"}),
    "paypal_webhook_id": frozenset({"control"}),
    "routable_enabled": frozenset({"control"}),
    "routable_api_token": frozenset({"control"}),
    "routable_webhook_secret": frozenset({"control"}),
    "routable_company_id": frozenset({"control"}),
    "routable_team_member_id": frozenset({"control"}),
    "routable_withdraw_from_account_id": frozenset({"control"}),
    "adyen_enabled": frozenset({"control"}),
    "adyen_api_key": frozenset({"control"}),
    "adyen_client_key": frozenset({"control"}),
    "adyen_hmac_key": frozenset({"control"}),
    "adyen_reference_key": frozenset({"control"}),
    "byok_kms_key_name": frozenset({"control"}),
    "byok_envelope_key_b64": frozenset({"control"}),
    "google_client_id": frozenset({"control"}),
    "google_client_secret": frozenset({"control"}),
    "google_alias_credentials_json": frozenset({"control"}),
    "github_client_id": frozenset({"control"}),
    "github_client_secret": frozenset({"control"}),
    "github_alias_credentials_json": frozenset({"control"}),
    "x402_enabled": frozenset({"control"}),
    "notify_enabled": frozenset({"control"}),
    "veriff_enabled": frozenset({"control"}),
    "veriff_api_key": frozenset({"control"}),
    "veriff_shared_secret_key": frozenset({"control"}),
    "telnyx_api_key": frozenset({"control"}),
    "twilio_account_sid": frozenset({"control"}),
    "twilio_auth_token": frozenset({"control"}),
    "twilio_api_key_secret": frozenset({"control"}),
    "turnstile_secret_key": frozenset({"control"}),
    "aws_access_key_id": frozenset({"control", "actions"}),
    "aws_secret_access_key": frozenset({"control", "actions"}),
    "synthetic_monitor_api_key": frozenset({"internal", "observer"}),
    "stage_d_probe_api_key": frozenset({"internal"}),
    "async_settle_shadow_probe_api_key": frozenset({"internal"}),
    "federation_peer_token": frozenset({"internal"}),
    "federation_home_token": frozenset({"internal"}),
    "federation_credit_inbound_token": frozenset({"internal"}),
    "federation_credit_peer_token": frozenset({"internal"}),
    "federation_settlement_inbound_tokens": frozenset({"internal"}),
    "federation_settlement_home_token": frozenset({"internal"}),
}

_OPERATOR_CREDENTIAL_PREFIXES = (
    "internal_",
    "observer_",
    "synthetic_",
    "federation_",
)
_OPERATOR_CREDENTIAL_SUFFIXES = ("_token", "_tokens", "_api_key")


def operator_credential_setting_names(settings_type: type[BaseSettings]) -> frozenset[str]:
    """Fields whose values must never share the operator credential."""

    discovered = set(SERVICE_SURFACE_SECRET_OWNERS)
    discovered.update(
        name
        for name in settings_type.model_fields
        if name.startswith(_OPERATOR_CREDENTIAL_PREFIXES)
        and name.endswith(_OPERATOR_CREDENTIAL_SUFFIXES)
    )
    discovered.discard("operator_token")
    return frozenset(discovered)


def validate_shadow_probe_key(settings: Any, key: str) -> None:
    """One inventory for startup and mounted credentials, using each structured credential's runtime parser."""
    if not key:
        return

    names = set(SERVICE_SURFACE_SECRET_OWNERS) | {"bootstrap_management_key"}
    names.discard("async_settle_shadow_probe_api_key")
    credentials = []
    for name in names:
        value = getattr(settings, name, None)
        if not isinstance(value, str) or not value:
            continue
        credentials.append(value)
        if name == "federation_settlement_inbound_tokens":
            credentials.extend(parse_settlement_inbound_tokens(value))
        elif name in {"google_alias_credentials_json", "github_alias_credentials_json"}:
            credentials.extend(secret for pair in _parse_oauth_alias_credentials(value, name).values()
                               for secret in pair)
        elif name in {"postgres_dsn", "auction_database_url"}:
            from trusted_router.postgres_dsn import dsn_field
            credentials.append(dsn_field(value, "password"))
        elif name in {"clickhouse_url", "provider_analytics_clickhouse_url", "operational_analytics_clickhouse_url"}:
            import httpx

            from trusted_router.clickhouse_endpoints import parse_endpoints
            for endpoint in parse_endpoints(value):
                url = httpx.URL(endpoint)
                credentials.extend((url.username, url.password))
        elif name == "sentry_dsn":
            from sentry_sdk.utils import Dsn
            dsn = Dsn(value)
            credentials.extend((dsn.public_key, dsn.secret_key or ""))
        elif name == "byok_envelope_key_b64":
            # The same URL-safe decoder used by byok_crypto and key_management.
            from trusted_router.byok_crypto import _unb64
            credentials.append(_unb64(value).decode("utf-8", errors="replace"))
        elif name in {"attribution_cookie_key", "adyen_hmac_key"}:
            decoded = bytes.fromhex(value) if name == "adyen_hmac_key" else base64.b64decode(value, validate=True)
            credentials.append(decoded.decode("utf-8", errors="replace"))
    if key and (any(char.isspace() for char in key) or any(
        secret and hmac.compare_digest(key.encode(), secret.encode()) for secret in credentials
    )):
        raise ValueError("TR_ASYNC_SETTLE_SHADOW_PROBE_API_KEY must be distinct and whitespace-free")


def _sensitive_setting_is_configured(field_name: str, value: object) -> bool:
    if field_name in {"google_alias_credentials_json", "github_alias_credentials_json"}:
        return value != "{}"
    return bool(value)


def operational_analytics_sink_problems(settings: Any) -> list[str]:
    """Fail-closed checks for HOW operational telemetry leaves the process.

    Pure and duck-typed so the contract is testable without constructing a
    full production Settings. Called from production_is_fail_closed for the
    spanner-clickhouse backend.
    """
    problems: list[str] = []
    sink = settings.operational_analytics_sink
    if sink not in ("outbox", "direct"):
        problems.append(
            f"TR_OPERATIONAL_ANALYTICS_SINK must be 'outbox' or 'direct' (got {sink!r})"
        )
    if not (settings.operational_analytics_outbox_enabled or sink == "direct"):
        problems.append(
            "TR_OPERATIONAL_ANALYTICS_OUTBOX_ENABLED=true (or TR_OPERATIONAL_ANALYTICS_SINK=direct)"
        )
    if sink == "direct" and not (
        settings.operational_analytics_clickhouse_url
        and settings.operational_analytics_clickhouse_write_password
    ):
        problems.append(
            "TR_OPERATIONAL_ANALYTICS_SINK=direct requires "
            "TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_URL and "
            "TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_WRITE_PASSWORD"
        )
    # The read clients accept an ordered comma-separated endpoint list for
    # failover (clickhouse_endpoints.py); the direct sink posts to one URL.
    if sink == "direct" and "," in (settings.operational_analytics_clickhouse_url or ""):
        problems.append(
            "TR_OPERATIONAL_ANALYTICS_SINK=direct writes to a single "
            "TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_URL; a comma-separated endpoint "
            "list is only supported by the read clients"
        )
    return problems


class Settings(BaseSettings):
    """Runtime configuration, including independent async admission/protection.

    Safe disable order: turn admission off; wait until no tr_settle_outbox row
    with async_version=1 is pending/dead (keep draining); then turn protection
    off. Admission requires protection, including for runtime-mutated settings.
    """

    model_config = SettingsConfigDict(
        env_prefix="TR_",
        env_file=".env",
        extra="ignore",
        hide_input_in_errors=True,
    )

    environment: str = "local"
    managed_key_generations: dict[str, str] = Field(default_factory=dict)
    # Arm only after every serving gateway has the exact fal pair loaded.
    fal_primary_402_enabled: bool = False
    managed_key_receipt_public_key: str = ""
    managed_key_receipt_audience: str = ""
    managed_key_funding_token: str | None = Field(default=None, repr=False)
    release: str = "local"
    source_revision: str = Field(default="", pattern=r"^(?:[0-9a-f]{40})?$")
    service_name: str = "trusted-router"
    # One image serves several deliberately disjoint process roles. ``combined``
    # preserves the local/test developer experience. Deployed use requires the
    # separate, temporary migration opt-in below so a missing env var cannot
    # silently put the anonymous site, account control plane, and gateway
    # billing authority back into one autoscaling/concurrency failure domain.
    service_surface: Literal[
        "combined",
        "public",
        "actions",
        "control",
        "internal",
        "observer",
        "settle-drain",
    ] = "combined"
    # Temporary compatibility bridge for the pre-split GCP service.  This is
    # deliberately separate from ``service_surface`` so a missing surface env
    # var remains fail-closed.  Remove the flag and its sole production opt-in
    # when the six-service rollout in #712 replaces the legacy service.
    allow_deployed_combined_surface: bool = False
    api_base_url: str = "https://api.trustedrouter.com/v1"
    trusted_domain: str = "trustedrouter.com"
    # Additional first-party control-plane domains. They serve the same
    # application without redirecting to the canonical domain, so they remain
    # usable as independent operational aliases. SEO canonicals still point at
    # ``trusted_domain``. The corresponding inference hostname is derived as
    # ``api.<alias>/v1`` and still terminates inside the attested gateway.
    trusted_domain_aliases: str = "allyrouter.com,uptimerouter.com"
    legal_entity_name: str = "Lore Hex Corp"
    legal_entity_type: str = "Delaware C Corporation"
    legal_entity_address: str = "1111 Brickell Ave, Floor 10, Miami, FL 33131"
    # Structured components of the same address. schema.org PostalAddress wants
    # them separately, and splitting the display string at runtime would be a
    # parser guessing at commas -- wrong the first time somebody adds a suite
    # number. Kept beside the display string so the two are edited together.
    legal_entity_street: str = "1111 Brickell Ave, Floor 10"
    legal_entity_city: str = "Miami"
    legal_entity_region: str = "FL"
    legal_entity_postal_code: str = "33131"
    legal_entity_country: str = "US"
    legal_entity_phone: str = "+1-305-239-7350"
    legal_entity_ein: str = "41-5339728"
    legal_entity_duns: str = "144992055"
    legal_entity_date_established: str | None = None
    legal_signatory_name: str = "Joseph Perla"
    legal_signatory_title: str = "CEO"
    security_contact_email: str = "security@trustedrouter.com"
    support_email: str = "help@trustedrouter.com"

    enable_live_providers: bool = False
    local_keys_file: Path = Path("~/.quill_cloud_keys.private").expanduser()
    storage_backend: str = "memory"
    # Postgres-wire system of record for the non-GCP deployments. One
    # implementation covers Azure (Flexible Server / Citus), AWS (Aurora DSQL)
    # and Spanner's PostgreSQL dialect — see
    # docs/storage-portability/multi-cloud-separation.md.
    postgres_dsn: str = ""
    # Aurora DSQL passwords are short-lived IAM tokens. ``aws-dsql`` refreshes
    # the token for every physical pool connection; empty preserves ordinary
    # static-password Postgres behaviour.
    postgres_iam_auth: str = ""
    # Normally inferred from ``<id>.dsql.<region>.on.aws``. This override is
    # available for endpoints whose hostname does not encode the AWS region.
    postgres_iam_region: str = ""
    # Token auction ("Pool"): exchange database connection and minute-tick
    # parameters. Disabled by default until an environment opts in.
    auction_enabled: bool = False
    auction_docs_enabled: bool = False
    auction_database_url: str | None = Field(default=None, repr=False)
    auction_database_auth: Literal["password", "gcp-iam"] = "password"
    auction_database_schema: str = "auction"
    auction_database_ca_pem: str | None = None
    auction_fee_bps: int = Field(default=550, ge=0, le=10_000)
    auction_grades: str = (
        "advanced,professional,efficient,"
        "advanced-open,professional-open,efficient-open"
    )
    auction_index_max_age_days: int = Field(default=7, ge=1, le=365)
    auction_offered_grant_max_age_seconds: int = Field(
        default=180,
        ge=60,
        le=AUCTION_MAX_OFFERED_GRANT_AGE_SECONDS,
    )
    auction_pool_max_size: int = Field(default=4, ge=1, le=50)
    auction_overload_reports: int = Field(default=3, ge=1, le=1000)
    auction_overload_window_seconds: int = Field(default=300, ge=1, le=86_400)
    auction_overload_statuses: str = "401,402,403,404,408,429,500-599"
    # Email a provider's portal contacts when Pool pauses its offer after an
    # upstream error. Off: the pause ends by itself, the portal shows it, and
    # operators still get the Sentry error. Turned on, it also sends the
    # emails owed for pauses of the past day.
    auction_pause_emails: bool = False
    auction_allowed_workspaces: str = ""
    # The providers that may create a Pool offer or turn one on: slugs,
    # separated by commas. Empty means none. A provider is listed once we pay it
    # after the work is done, with Pool work left off that bill.
    auction_selling_providers: str = ""
    # Hold Pool orders against the placing API key's spend limits (lifetime
    # and daily/weekly/monthly) as well as the workspace balance, so keys
    # with limits may place orders. Every running worker understands key
    # holds (token_auction.book.key_hold_idempotency_key) whatever this says.
    # Key holds also need the exchange database's release trigger (the schema
    # job installs it); until it is there, keys with limits are still refused
    # (403 pool_key_capped). TR_AUCTION_KEY_BUDGETS=false turns them off.
    auction_key_budgets: bool = True
    gcp_project_id: str = "quill-cloud-proxy"
    spanner_instance_id: str | None = None
    spanner_database_id: str | None = None
    generation_records_enabled: bool = False
    # Legacy in-process ClickHouse mirror. Empty URL keeps it disabled.
    clickhouse_url: str = ""
    clickhouse_user: str = ""
    clickhouse_password: str = ""
    clickhouse_benchmark_table: str = "provider_benchmark_samples"
    # Private, read-only provider portal connection. This intentionally uses a
    # separate ClickHouse account from ingestion and is reachable only through
    # the service's VPC egress path. This URL and the operational one below
    # take one URL or an ordered comma-separated list (load balancer first,
    # then replicas); see clickhouse_endpoints.py for when a read fails over.
    provider_analytics_clickhouse_url: str = ""
    provider_analytics_clickhouse_user: str = "tr_provider_read"
    provider_analytics_clickhouse_password: str = ""
    provider_analytics_clickhouse_database: str = "tr"
    provider_analytics_clickhouse_table: str = "provider_benchmark_samples"
    operational_analytics_clickhouse_url: str = ""
    operational_analytics_clickhouse_user: str = "tr_control_read"
    operational_analytics_clickhouse_password: str = ""
    operational_analytics_clickhouse_database: str = "tr"
    # Postgres-plane record reads. "postgres" keeps the existing behaviour;
    # "clickhouse" enables the shared activity and usage readers per plane.
    record_read_backend: str = "postgres"
    # Stage 1 live analytics outbox. This is intentionally off by default and
    # must remain off until the shadow ingester and reconciler are observed.
    analytics_outbox_enabled: bool = False
    # Durable tenant-activity and synthetic-status stream. Kept independent
    # from provider analytics so its privacy and cutover can be controlled.
    operational_analytics_outbox_enabled: bool = False
    # HOW operational telemetry leaves the process. "outbox" is the historical
    # path: rows into the billing database, polled out by a drainer -- a
    # standing tax on the money path that on 2026-08-25 measured ~25% of the
    # whole Spanner instance while idle. "direct" writes canonical rows
    # straight to ClickHouse from a bounded in-process buffer
    # (operational_analytics_direct.py) and needs a WRITE-capable ClickHouse
    # credential below. Per-cloud cutover: flip this only where that
    # credential is provisioned.
    operational_analytics_sink: str = "outbox"
    operational_analytics_clickhouse_write_user: str = "tr"
    operational_analytics_clickhouse_write_password: str = ""
    # Client-observed figures include upstream provider-caused failures and can
    # understate a healthy gateway. Keep them off public surfaces until
    # per-provider attribution makes the number fair to publish.
    public_client_observed_enabled: bool = False
    # Client-observed reliability beacons remain off until the ClickHouse node
    # runbook has been completed. Every setting is available as TR_CLIENT_EVENTS_*.
    client_events_enabled: bool = False
    # Sampling policy returned to SDKs for ordinary successful requests.
    client_events_success_sample_rate: float = 0.01
    # A positive value pauses SDK delivery without reading or storing a body.
    client_events_pause_seconds: int = 0
    # Workspaces whose beacons are synthetic regardless of the client bit.
    client_events_synthetic_workspace_ids: list[str] = []
    # Hard request and abuse-control bounds for the fire-and-forget endpoint.
    client_events_max_body_bytes: int = 65_536
    client_events_key_per_minute: int = 60
    client_events_workspace_per_minute: int = 300
    # Bounds blocking outbox writes so telemetry cannot consume the money path's pool.
    client_events_write_concurrency: int = 4
    # Flush cadence returned to SDKs in the accepted policy.
    client_events_flush_seconds: int = 30

    # Starter credit granted exactly once with a new email/social OAuth account's
    # first workspace. Wallet-only and secondary workspaces receive no grant.
    # This default is the deployed value in every cloud (rollout.sh does not
    # override it). Social enrollment never increases the starter amount.
    # The value lives in money.py, which the stores' default grant also reads.
    signup_trial_credit_microdollars: int = DEFAULT_SIGNUP_CREDIT_MICRODOLLARS
    # Enabled explicitly in the primary deployment configuration.
    # Only the explicitly named issuing plane can enroll or pay claims.
    social_rewards_enabled: bool = False
    social_rewards_plane_id: str = ""
    social_rewards_issuer_id: str = "gcp-primary"
    # YouTube stays hidden and unclaimable until an official channel is configured.
    social_rewards_youtube_url: str = ""
    # Shared account request throttle; not a campaign spend cap.
    social_rewards_claims_per_minute: int = Field(default=30, ge=5)

    # Global, creation-only operational brake. Returning Google/GitHub/wallet
    # users continue to sign in; only the branches that would create a new
    # account are refused. Rollout preserves the live value and the dedicated
    # operator script can flip it without rebuilding an image.
    new_signups_enabled: bool = True

    # Site-wide visual theme for every server-rendered page. "nyte" adds
    # data-brand="nyte" to <html> and loads static/nyte-theme.css after the
    # other sheets, which re-points the shared --tr-* tokens at the NY Token
    # Exchange palette. Look only: markup, copy and behaviour are unchanged.
    # On by default; TR_BRAND_THEME=trustedrouter restores the previous look.
    brand_theme: Literal["trustedrouter", "nyte"] = "nyte"

    # Plain-email `POST /v1/signup` (no OAuth) is a credit-farming vector: an
    # open endpoint that mints a management key + trial credit for ANY email,
    # including disposable addresses. Closed by default. This switch controls
    # the email channel; ``new_signups_enabled`` is the global creation brake
    # across email, Google/GitHub, wallet, and delegated signup.
    email_signup_enabled: bool = False

    # Creating an account with a wallet signature costs nothing and needs no
    # mailbox, so it is the cheapest account to make in bulk. Closed by
    # default. Wallets that already have an account still sign in; this
    # switch and ``new_signups_enabled`` must both be on to create one.
    wallet_signup_enabled: bool = False

    # Hourly abuse tripwires (services/abuse_tripwires.py): shared client
    # sessions across workspaces and first-week single-model spend. Alert
    # only unless abuse_tripwire_auto_latch_linked is on. Needs the
    # ClickHouse reader.
    abuse_tripwires_enabled: bool = True
    # When a funded shared-session ring includes an abuse-latched workspace,
    # also latch its unpaused siblings. Off: the sweep only names them in the
    # linked_to_latched alert, for an operator to review.
    abuse_tripwire_auto_latch_linked: bool = False

    # PayPal top-up guard (services/paypal_topup_guard.py). PayPal buyers can
    # reverse a payment weeks after the credit was spent, so new workspaces
    # get tighter limits. "enforce" refuses on the enforced rules, "log" only
    # logs what it would refuse, "off" skips the guard. Rules named in
    # paypal_topup_guard_log_only_rules are logged instead of enforced.
    paypal_topup_guard_mode: str = "enforce"
    paypal_topup_guard_log_only_rules: str = ""
    # Largest single PayPal top-up (credit amount) for a workspace that is not
    # yet established.
    paypal_new_workspace_max_topup_cents: int = 2_500
    # Per-rule switches for workspaces not yet established; off means the rule
    # is not evaluated (an unverified phone is still logged). To log a rule
    # without enforcing it, name it in paypal_topup_guard_log_only_rules.
    # No PayPal until the workspace has a completed top-up on another rail.
    paypal_require_prior_topup: bool = True
    # Refuse a payer PayPal reports UNVERIFIED (checked before capture).
    paypal_require_verified_payer: bool = True
    # Refuse when the PayPal payer email is not the owner's or the payer's
    # account email (checked before capture).
    paypal_require_payer_email_match: bool = True
    # Refuse when the owner has not verified a phone number.
    paypal_require_phone_verified: bool = True
    # Refuse account or payer emails at a typo TLD or misspelled big-provider
    # domain (services/email_typos.py).
    paypal_reject_impossible_email: bool = True
    # PayPal captures per rolling day for a workspace / owner not established.
    paypal_new_workspace_daily_captures: int = 2
    paypal_new_owner_daily_captures: int = 3
    # Established: the owner is identity-verified, or the owner account is at
    # least this old AND has topped up at least this much in total.
    paypal_established_min_owner_age_days: int = 30
    paypal_established_min_lifetime_topup_cents: int = 5_000
    # Latch a non-established workspace when PayPal reports a dispute or a
    # reversal on one of its captures. Established workspaces only alert.
    paypal_adverse_auto_latch: bool = True
    # Refuse a never-funded new workspace's request whose client session_id
    # another never-funded workspace already used (services/starter_session_gate.py).
    starter_session_gate_enabled: bool = True

    sentry_dsn: str | None = None
    sentry_traces_sample_rate: float = 0.05
    sentry_local_enabled: bool = False

    # Axiom log shipping. Token + org-id read from env at startup
    # (`AXIOM_API_TOKEN`, `AXIOM_ORG_ID`) since those names match
    # axiom-py / axiom-cli conventions; dataset is plain config so it
    # can be overridden per environment (e.g. `staging-trusted-router`).
    # Empty token at startup → handler is not registered (graceful no-op).
    axiom_dataset: str = "trusted-router-logs"
    axiom_url: str = "https://api.axiom.co"
    # Levels at and above this go to Axiom. This sets both the Axiom
    # handler threshold and the `trusted_router` package logger level;
    # root stays at uvicorn's WARNING, so third-party loggers are
    # unaffected and their INFO does not ship. INFO captures rate-limit
    # decisions, structured business events, and the analytics swallowed-
    # error log lines we just enriched. DEBUG would flood; ERROR alone
    # would miss the request_id correlation in 429s.
    axiom_log_level: str = "INFO"
    # Metadata-only Google Ads conversion delivery. The application writes an
    # encrypted outbox; a separate scheduled worker decrypts only Google's own
    # click ID and sends signup, activation, and settled-purchase events.
    google_data_manager_enabled: bool = False
    google_data_manager_account_id: str | None = None
    google_data_manager_login_account_id: str | None = None
    google_data_manager_signup_action_id: str | None = None
    google_data_manager_activated_action_id: str | None = None
    google_data_manager_purchase_action_id: str | None = None
    google_data_manager_kms_key_name: str | None = None
    google_data_manager_batch_size: int = 500
    google_data_manager_lease_seconds: int = 300
    google_data_manager_max_attempts: int = 20
    google_data_manager_timeout_seconds: float = 20.0
    google_data_manager_repair_lookback_days: int = 90
    google_data_manager_status_poll_attempts: int = 6
    google_data_manager_status_poll_seconds: float = 2.0
    enable_sentry_test_route: bool = False
    sentry_floodgate_enabled: bool = True
    sentry_floodgate_window_seconds: int = 60 * 60
    sentry_floodgate_max_events_per_fingerprint: int = 3
    sentry_floodgate_max_events_per_window: int = 50
    sentry_floodgate_max_fingerprints: int = 2048

    trust_gcp_source_commit: str | None = None
    trust_gcp_image_reference: str | None = None
    trust_gcp_image_digest: str | None = None
    # Production control-plane trust aliases resolve the current gateway
    # release from this canonical, independently published record. The
    # deploy-time values above remain the offline/local fallback.
    trust_gcp_release_url: str = ""
    # Independently hosted copies keep the backup-domain trust pages live when
    # the canonical DNS zone is unavailable. Every fetched record is subjected
    # to the same strict release validation before it enters the cache.
    trust_gcp_release_fallback_urls: str = ""

    # AWS and Azure measure a different artifact than GCP does. AWS Nitro
    # measures the enclave image file into PCR0 (SHA-384); Azure Confidential
    # Containers measure the SEV-SNP hostdata, which is sha256 over the decoded
    # CCE policy. Neither plane publishes a release record the control plane can
    # fetch the way it fetches the GCP gateway's, so both are supplied at deploy
    # time.
    #
    # An unset measurement publishes "not-configured" and serves 503 rather than
    # a number that may no longer be running. That failure mode is not
    # hypothetical: trust.trustedrouter.com/pcr0.txt has served the same PCR0
    # since the initial commit and it matches no running enclave. Nothing caught
    # it because no code ever compared the published value to a live
    # attestation. scripts/verify_trust_measurements.py is that comparison, and
    # .github/workflows/trust-drift.yml is what makes it happen: for a while
    # this comment named a script that nothing in the repo ever executed, which
    # is the same "nobody compared them" failure one level up.
    #
    # Both are SETS, not scalars. During a bind window the released key is bound
    # to the old and the new measurement at once — quill-cloud-proxy's
    # tools/deploy-azure-aci.sh emits an anyOf over BOTH hostdata values so the
    # outgoing enclave keeps serving while the incoming one comes up. A verifier
    # pinned to a single value fails exactly when a rollout is in flight, which
    # is when it is least helpful to fail. The primary is what should be
    # serving; the accepted set is what a verifier should tolerate.
    trust_aws_source_commit: str | None = None
    trust_aws_image_reference: str | None = None
    trust_aws_pcr0: str | None = None
    trust_aws_accepted_pcr0s: str = ""
    trust_azure_source_commit: str | None = None
    trust_azure_image_reference: str | None = None
    trust_azure_hostdata: str | None = None
    trust_azure_accepted_hostdata: str = ""
    # Azure serves from more than one region and each region has its own MAA
    # instance, so the issuer a verifier sees depends on which region answered.
    # Comma-separated; a verifier should accept any of them.
    trust_azure_attestation_issuers: str = ""
    # Where each plane's AUTHORITATIVE record lives. The control plane mirrors
    # these; the values above are only the offline fallback for when the
    # authoritative source cannot be reached. Keeping the fallback means a
    # Sigstore or Pages outage degrades to a stale-but-verified measurement
    # rather than to no measurement, and the scheduled drift check catches it
    # either way.
    trust_aws_release_url: str = ""
    trust_azure_release_url: str = ""

    rate_limit_enabled: bool = True
    rate_limit_window_seconds: int = 60
    rate_limit_ip_per_window: int = 240
    rate_limit_key_per_window: int = 1200
    rate_limit_internal_per_window: int = 6000
    # GET /status.json's own source bucket (middleware.STATUS_DOCUMENT_PATH).
    # Its readers are the fleet's peer monitors, a few fetches a minute per
    # cloud, and status-page viewers; the response is cached.
    rate_limit_status_document_per_window: int = 240
    # A contended Spanner authorize can occupy a worker for the full RPC
    # budget. Keep one API key from filling every worker in a service instance
    # while still allowing ordinary low-latency traffic to scale horizontally.
    # 12 of an instance's 16 request slots (TR_CLOUD_RUN_CONCURRENCY): a heavy
    # key no longer meets 429s at ordinary batch rates (4 refused about 0.3% of
    # one customer's ~3.5 req/s), and other keys keep a quarter of the instance.
    gateway_authorize_max_in_flight_per_key: int = 12
    # Only synchronous Spanner reserves that bypass their own crowded row gate.
    gateway_authorize_reserve_backpressure: bool = False
    # Settlement has a wider gate because it closes already-issued holds, but
    # one hot key must not consume every Spanner session in an instance.
    settle_per_key_inflight_limit: int = 16
    # A workspace with one credit shard writes one tr_credit_balance row on
    # every synchronous authorize, settle and refund. This many of its
    # credit-row transactions from one process may be inside Spanner at a
    # time; the rest wait in the process, settles and refunds ahead of
    # reserves and otherwise in arrival order, then start ungated. It changes
    # when a transaction starts, and so how much of its deadline is left, and
    # nothing else about it (workspace_billing_gate.py). 0 is off.
    workspace_billing_gate_width: int = Field(default=0, ge=0, le=4)
    # One wait is at most a quarter of the Spanner budget the caller has
    # left (five seconds of a reserve's twenty, a second and a quarter of a
    # one-commit settle's five, half a second of the snapshot settle's two),
    # and all of one request's waits together are at most this. Not lower:
    # a reserve that reaches it goes around into Spanner and competes with
    # the settles for the row, and in the storm model every step below five
    # seconds cost snapshot settles once the row was saturated
    # (docs/spanner-reliability.md, "One workspace on one credit row").
    workspace_billing_gate_wait_ms: int = Field(default=5000, ge=1, le=5000)
    # Callers of one workspace parked at the gate in one process; one more
    # starts at once. It bounds the queue, not the instance's request slots.
    workspace_billing_gate_max_waiters: int = Field(default=8, ge=1, le=8)
    # Only front doors that overwrite X-TrustedRouter-Client-IP may opt into
    # edge_header. Public origins that cannot perform that overwrite must stay
    # on the safe default and aggregate into the untrusted_lb bucket.
    rate_limit_client_ip_mode: str = "untrusted"

    # Split public/control services may hold the base64-encoded, already-derived
    # cookie key without receiving the legacy root that also authorizes gateway
    # calls. A dedicated secret remains supported for independent deployments.
    attribution_cookie_key: str | None = None
    attribution_cookie_secret: str | None = None
    internal_gateway_token: str | None = None
    # Dedicated to the externally reachable observer/status processes.  It
    # authenticates only their synthetic/Sentry internal endpoints and must
    # never be accepted by billing authorize/settle/refund routes.
    observer_internal_token: str | None = None
    stripe_webhook_secret: str | None = None
    stripe_secret_key: str | None = None
    # The issuing ledger alone holds the keyring. Stopping sales must not
    # prevent a buyer from retrieving a paid card or a friend redeeming it.
    gift_card_secret: str | None = Field(default=None, repr=False, exclude=True)
    gift_card_sales_enabled: bool = False
    # Checkout A/B test disabling Stripe Link on dynamic-payment-method sessions
    # via a Stripe PaymentMethodConfiguration ID. Empty ID or 0% leaves checkout
    # behavior unchanged.
    stripe_no_link_payment_method_configuration: str = ""
    stripe_no_link_test_percent: int = 0
    # Standard US Stripe processing schedules. These are grossed up against
    # the complete charge so the requested credit principal remains intact.
    # They are explicit config because negotiated Stripe pricing can differ.
    stripe_card_fee_basis_points: int = 290
    stripe_card_fee_fixed_cents: int = 30
    # Card-style rails have a purchase-fee floor. ACH and stablecoin retain
    # their lower rail-specific schedules and deliberately do not use it.
    checkout_card_fee_minimum_cents: int = 80
    stripe_stablecoin_fee_basis_points: int = 150
    stripe_stablecoin_fee_fixed_cents: int = 0
    stripe_ach_fee_basis_points: int = 80
    stripe_ach_fee_fixed_cents: int = 0
    stripe_ach_fee_max_cents: int = 500
    # Customer surcharge is 1.5x the grossed-up fee, including its floor/cap.
    # Keep processor schedules unchanged; Adyen does not use this multiplier.
    # This default is the deployed value in every cloud (rollout.sh does not
    # override it).
    stripe_paypal_fee_multiplier_basis_points: int = 15_000
    paypal_client_id: str | None = None
    paypal_client_secret: str | None = None
    paypal_webhook_id: str | None = None
    paypal_api_base_url: str = "https://api-m.paypal.com"
    # Creator USD cash-outs. This stays dark until every required Routable
    # identifier and secret is configured. Enabling it never changes earnings
    # accounting; it only permits an already-durable cash-out reservation to
    # be submitted to Routable.
    routable_enabled: bool = False
    routable_api_token: str | None = None
    routable_webhook_secret: str | None = None
    routable_company_id: str | None = None
    routable_team_member_id: str | None = None
    routable_withdraw_from_account_id: str | None = None
    routable_api_base_url: str = "https://api.routable.com"
    # Adyen is staged dark until the test merchant, HMAC webhook, and end-to-end
    # checkout canary are all green. Keep checkout enablement separate from
    # credentials so late webhooks remain verifiable after an operator disables
    # new Adyen sessions.
    adyen_enabled: bool = False
    adyen_api_key: str | None = None
    adyen_client_key: str | None = None
    adyen_hmac_key: str | None = None
    adyen_reference_key: str | None = None
    adyen_merchant_account: str | None = None
    adyen_environment: str = "test"
    adyen_live_endpoint_prefix: str | None = None
    adyen_checkout_api_version: int = 72
    adyen_web_version: str = "6.41.0"
    # Keep processor pricing explicit. The test deployment leaves this at zero;
    # production must use the rates from the signed Adyen agreement.
    adyen_card_fee_basis_points: int = 0
    adyen_card_fee_fixed_cents: int = 0
    bootstrap_management_key: str | None = None
    byok_kms_key_name: str | None = None
    byok_envelope_key_b64: str | None = None
    byok_envelope_key_ref: str = "trustedrouter/byok-envelope-key/v1"
    # BYOK key REGISTRATION wraps the secret with the byok-envelope KMS key.
    # Production is GCP-primary and encrypt-enabled; set False on any future
    # read-only replica so registration is refused cleanly.
    byok_registration_enabled: bool = True

    auth_session_ttl_seconds: int = 60 * 60 * 24 * 30
    oauth_authorization_code_ttl_seconds: int = 10 * 60

    # OAuth providers — independently optional. Each is enabled iff both
    # client_id and client_secret are present. Routes 404 if disabled.
    google_client_id: str | None = None
    google_client_secret: str | None = None
    google_oauth_redirect_url: str | None = None
    # The public service must render login links without receiving the OAuth
    # client secrets owned by the control service. These are deliberately
    # non-secret presentation flags, set from the same rollout manifest that
    # configures the control service. ``None`` is rejected on a deployed public
    # surface so a split rollout cannot silently remove a login method.
    google_oauth_login_available: bool | None = None
    # Backup domains use independent provider credentials so login remains
    # available even if the canonical domain or its OAuth app is unavailable.
    # Each provider has its own Secret Manager value so credentials can rotate
    # independently without exposing one provider while updating the other.
    google_alias_credentials_json: str = "{}"
    github_client_id: str | None = None
    github_client_secret: str | None = None
    github_oauth_redirect_url: str | None = None
    github_oauth_login_available: bool | None = None
    # GitHub OAuth Apps permit exactly one callback URL. Each independent
    # first-party domain therefore has its own app credentials, supplied as a
    # single Secret Manager JSON value:
    # {"allyrouter.com":{"client_id":"...","client_secret":"..."}}
    github_alias_credentials_json: str = "{}"
    # MetaMask uses public-key crypto (no shared secret). The SIWE message
    # carries this domain so wallet UIs show the right hostname.
    siwe_domain: str | None = None
    # Wallet sign-in runs only where the same origin reaches a control
    # service's /auth/wallet/*: the GCP load balancer does that for a public
    # service. A public service with no control service behind it (the Azure
    # canary) sets this false; its MetaMask button then links to the canonical
    # site, as an observer's always does. Unset keeps the button on public.
    wallet_login_available: bool | None = None

    # Amazon SES — used for optional wallet email attach/verification.
    aws_access_key_id: str | None = None
    aws_secret_access_key: str | None = None
    aws_region: str = "us-east-1"
    # The default sender profile: account and form mail. Production sends it
    # from the account.trustedrouter.com subdomain (infra/ses_auth.tf), never
    # the bare domain; a message without its own Reply-To gets support_email,
    # because this address receives no mail.
    ses_from_email: str | None = None
    ses_from_name: str = "TrustedRouter"
    # Configuration set used on every SendEmail call so SES emits bounce +
    # complaint events to our SNS topic (subscribed at /internal/ses/notifications).
    ses_configuration_set: str | None = "trustedrouter-account"
    # Email verification codes and address-in-use notices: the only mail sent
    # to addresses a stranger chose, and the mail that bounces most. They send
    # from their own authenticated subdomain and configuration set so their
    # bounces never weigh on account mail, and like alerts and notices they
    # never fall back to the default sender.
    ses_auth_from_email: str | None = "verify@auth.trustedrouter.com"
    ses_auth_from_name: str = "TrustedRouter"
    ses_auth_configuration_set: str | None = "trustedrouter-auth"
    # The SNS topics whose signed messages /internal/ses/notifications acts on,
    # comma-separated. A valid signature only proves AWS sent the message; any
    # AWS account can create a topic and subscribe this endpoint to it. Every
    # topic actually subscribed must be listed, or its feedback is refused and
    # bounce suppression silently stops. Default: the ses-feedback topic every
    # configuration set publishes to (infra/ses_notices.tf).
    ses_feedback_topic_arns: str = "arn:aws:sns:us-east-1:330422590279:ses-feedback"
    # Operational alerts use a dedicated authenticated subdomain and
    # configuration set. This keeps their mailbox-domain reputation and
    # telemetry distinct from sign-in and support mail. EmailService refuses
    # to fall back to the default sender for an alert-profile message.
    ses_alert_from_email: str | None = "alerts@alerts.trustedrouter.com"
    ses_alert_from_name: str = "TrustedRouter Alerts"
    ses_alert_configuration_set: str | None = "trustedrouter-alerts"
    # Customer product notices (route retirements) send from their own
    # authenticated subdomain and configuration set, separate from sign-in
    # mail and operator alerts. Like alerts, a notice never falls back to the
    # default sender.
    ses_notices_from_email: str | None = "notices@notices.trustedrouter.com"
    ses_notices_from_name: str = "TrustedRouter"
    ses_notices_configuration_set: str | None = "trustedrouter-notices"
    # Destination for TrustedOS partner-inquiry form submissions (/trustedos).
    # Falls back to the enterprise inbox when unset so the lead never drops.
    partner_inquiry_email: str | None = None
    # Email verification sends (routes/email_verify.py and
    # services/verification_send_guard.py). Every send leaves from the one SES
    # account, so hard bounces from codes sent to made-up addresses count
    # against receipts and alerts too.
    # The service's own mail and product domains, comma-separated. No customer
    # verifies an address at one of them or at a subdomain of one (support,
    # alerts and notices mail all lives under them), so a code is never sent
    # there. Addresses listed in the allowlist below (operator test accounts)
    # are the only exception.
    email_verify_own_domains: str = (
        "trustedrouter.com,quillrouter.com,nytokenexchange.com,allyrouter.com,uptimerouter.com"
    )
    email_verify_own_domain_allowlist: str = ""
    # Code sends per hour per client address and per client network (IPv4 /24,
    # IPv6 /48). Counted only when the surface knows the client address
    # (rate_limit_client_ip_mode=edge_header, or the peer in local/test).
    email_verify_sends_per_ip_per_hour: int = Field(default=5, ge=1)
    email_verify_sends_per_network_per_hour: int = Field(default=20, ge=1)
    # Code sends per clock hour across the whole service. Organic volume is a
    # handful a day, so this only binds during abuse.
    email_verify_sends_per_hour: int = Field(default=60, ge=1)
    # Permanent bounces of verification codes in one clock hour that pause
    # sends for an hour to accounts with no sign of payment or verification.
    email_verify_bounce_breaker_threshold: int = Field(default=5, ge=1)
    # Cloudflare Turnstile human check before a wallet session can make the
    # service send a verification code (services/turnstile.py). Off until a
    # widget exists. "enforce" needs both keys, or these settings refuse to
    # load: a missing key never quietly lets requests through. The site key
    # is public (it is in the page); the secret comes from Secret Manager.
    turnstile_mode: Literal["off", "enforce"] = "off"
    turnstile_site_key: str = ""
    turnstile_secret_key: str | None = Field(default=None, repr=False)
    # The same check before a sign-in can create a wallet account (wallet
    # challenges ask the browser to solve it). Its own switch, so it can be
    # turned on only after the public service serves a client that solves it,
    # and off without dropping the email-form check. Needs turnstile_mode
    # "enforce" (for the keys).
    turnstile_wallet_signup: Literal["off", "enforce"] = "off"
    # Durable post-signup activation reminders. Zero keeps the in-process
    # worker disabled in local/test environments. Production runs one bounded
    # pass per minute; an atomic milestone claim prevents duplicate sends when
    # several warm regional replicas inspect the same due task.
    activation_reminder_interval_seconds: int = 0
    # Daily route-retirement notices. Preview never claims customer notices.
    retirement_notices_mode: Literal["off", "preview", "send"] = "off"
    retirement_notices_preview_email: str | None = None

    resale_enabled: bool = False
    resale_fee_bps: int = 500
    reserved_tokens_checkout_enabled: bool = False
    reserved_tokens_discount_bps: int | None = Field(default=None, ge=0, lt=10_000)
    reserved_tokens_exchange_fee_bps: int | None = None
    reserved_tokens_max_lots_per_checkout: int = Field(default=100, ge=1)
    reserved_tokens_max_price_age_days: int = Field(default=45, ge=1)
    stablecoin_checkout_enabled: bool = True
    x402_enabled: bool = False
    x402_allow_mock_payments: bool = False
    x402_network: str = "base"
    x402_network_id: str = "eip155:8453"
    x402_stripe_api_version: str = "2026-03-04.preview"
    x402_max_fund_dollars: str = "500"
    x402_rate_limit_window_seconds: int = 60
    x402_rate_limit_key_per_window: int = 10
    x402_rate_limit_workspace_per_window: int = 30
    x402_settle_rate_limit_per_window: int = 30
    x402_settle_workspace_per_window: int = 120
    multi_region_enabled: bool = True
    # ---- notifications (email / sms / voice to the account owner) ----------
    # Delivery credentials. TrustedRouter is the registered A2P 10DLC brand and
    # every customer's notification sends from these numbers, so a customer
    # never registers anything — and sender reputation becomes a shared asset,
    # which is why notify requires a verified phone and is metered.
    notify_enabled: bool = False
    phone_verification_requires_funding: bool | None = None
    custom_models_require_verification: bool | None = None
    # Whether the gateway will AUTHORIZE requests against user-provided
    # models. Off until the settle/refund half of their billing exists:
    # authorizing without it takes a credit hold that nothing can release,
    # and the deployed enclave authorizes any custom id before it resolves,
    # so this must never default on ahead of that. Registration, probing and
    # the public section work regardless; only serving is gated.
    user_models_dispatch_enabled: bool = False
    veriff_enabled: bool = False
    veriff_api_key: str | None = None
    veriff_shared_secret_key: str | None = None
    veriff_base_url: str = "https://stationapi.veriff.com"
    identity_session_stale_after_days: int = 7
    # Flip to True once A2P 10DLC is approved on the primary SMS carrier;
    # voice needs no registration.
    notify_sms_available: bool = False
    telnyx_api_key: str | None = None
    telnyx_from_number: str | None = None
    # The ORGANIZATION id from Telnyx /v2/whoami — not the number's connection
    # id and not the TeXML application id, both of which answer 404 here.
    # Which carrier leads, per channel. These differ because A2P 10DLC
    # registration is PER CARRIER: an unregistered carrier cannot deliver a US
    # SMS at all (Telnyx answers 40010, Twilio 30034), while voice needs no
    # registration and simply goes to whoever is cheaper. Preference only
    # reorders — the other carrier is still tried, so a wrong value here costs
    # a wasted attempt, never a lost page.
    # Repeat an unanswered voice page once. iOS and Do Not Disturb both let a
    # second call from the same number within three minutes ring through, which
    # is the only reliable way to wake someone from an unsaved number.
    notify_voice_repeat_unanswered: bool = True
    notify_sms_primary_carrier: str = "twilio"
    notify_voice_primary_carrier: str = "telnyx"
    telnyx_texml_account_id: str | None = None
    # The TeXML application, which is where the outbound voice profile hangs.
    telnyx_texml_application_id: str | None = None
    twilio_account_sid: str | None = None
    twilio_auth_token: str | None = None
    twilio_api_key_sid: str | None = None
    twilio_api_key_secret: str | None = None
    twilio_from_number: str | None = None
    # ONE price per notification, whatever the channel.
    #
    # Email costs us far less than a phone call, but pricing it lower makes it
    # the obvious channel to abuse, and a customer reasoning about "which
    # notification is cheap" is a customer being trained to route around the
    # expensive one. Uniform pricing keeps the product explainable.
    #
    # Set from the WORST case, not the typical one. Approximate carrier cost per
    # notification (verify against current rate cards before launch):
    #
    #     email via SES        ~$0.0001
    #     sms via Telnyx       ~$0.004 + ~$0.003 A2P carrier pass-through
    #     sms via Twilio       ~$0.008 + pass-through
    #     voice, 1-min minimum ~$0.007 Telnyx, ~$0.014 Twilio
    #
    # A price set on the typical case loses money exactly when it matters: the
    # expensive path is the FALLBACK, which fires during an incident, when
    # volume spikes.
    #
    # $0.02 is positive on every path, thinnest on a Twilio VOICE fallback
    # (~$0.006 margin on a one-minute minimum). That is a deliberate choice, not
    # an oversight — the cheap path is the common one. Two things to watch: the
    # fixed monthly 10DLC campaign fee needs volume to amortize, and a sustained
    # Telnyx outage pushes every send onto the thin path at once.
    notify_price_microdollars: int = 20_000  # $0.02 per notification
    # PUSH IS FREE, deliberately.
    #
    # Push costs us essentially nothing (APNs is free), and it is delivered by
    # our own SREChat app — so a free push channel is distribution: the cheapest
    # way for a customer's agent to reach them is to install our client. Charging
    # two cents to send an APNs payload would be pricing away the funnel.
    #
    # It is also the only channel with no carrier and no regulator in the path,
    # which makes it the one we can offer on day one without 10DLC or a
    # sandbox exit.
    notify_push_price_microdollars: int = 0
    # Per-workspace ceilings. The pager equivalent of the leash: an agent in a
    # loop must not be able to spend a customer's balance overnight.
    notify_max_per_hour: int = 30
    notify_max_voice_per_hour: int = 4

    # PR3 observes only; rollout pins this false. All cohort identities are explicit.
    speculative_provider_shadow_enabled: bool = False
    speculation_shadow_workspaces: list[str] = []
    speculation_shadow_routes: list[str] = []
    speculation_shadow_images: list[str] = []
    speculation_shadow_producers: list[str] = []
    speculation_shadow_producer: str = ""
    speculation_shadow_slots: dict[str, dict[str, str]] = {}
    speculation_shadow_image_policy_version: int = 0
    speculation_shadow_policy_expires_at: int = 0
    speculation_shadow_plane: str = "gcp"
    speculation_shadow_issuer: str = ""
    speculation_shadow_audience: str = ""
    speculation_shadow_kid: str = ""
    # Independently provisioned mounted file. Never a receipt/real issuer key.
    speculation_shadow_private_key_file: str = ""

    # Dormant async v1 authorize metadata; activation requires later PR gates.
    async_settle_shadow_attachment_bucket: str = ""
    async_settle_shadow_policy: str = ""
    async_settle_shadow_health_region: str = ""
    # Optional comma-separated serving-region allowlist for shadow v2 only.
    # Empty preserves fleet-wide behavior; otherwise TR_SERVING_REGION must
    # be explicit and listed. The health publisher region must also be listed.
    async_settle_shadow_regions: str = ""
    _async_settle_shadow_region_ids: frozenset[str] = PrivateAttr(default=frozenset())
    # Enclave regions whose settlement router meets the async handoff budget.
    # Empty preserves fleet-wide negotiation; this is not the serving region.
    async_settle_negotiation_regions: str = ""
    _async_settle_negotiation_region_ids: frozenset[str] = PrivateAttr(default=frozenset())
    async_settle_shadow_workspaces: str = ""
    _async_settle_shadow_workspace_ids: frozenset[str] = PrivateAttr(default=frozenset())
    # Runtime stop for a shadow v2 canary: an ISO-8601 instant with an explicit
    # UTC offset. Checked on every request and owner tick, so a canary turns
    # itself off without a deploy. Deployed environments treat an absent value
    # as already expired; at most SHADOW_CANARY_MAX_SECONDS ahead of start-up.
    # An invalid value counts as expired (logged once). It gates shadow v2 only:
    # v1 still installs when workspaces are set and the raw policy is empty.
    async_settle_shadow_expires_at: str = ""
    _async_settle_shadow_expiry: float | None = PrivateAttr(default=None)
    _async_settle_shadow_stopped: bool = PrivateAttr(default=False)
    async_settle_pilot_workspaces: str = ""
    _async_settle_pilot_workspace_ids: frozenset[str] = PrivateAttr(default=frozenset())
    # Async settle takes no request the fast path takes
    # (docs/design/fast-admission-and-batched-settlement.md section 4.13;
    # docs/design/fast-admission-e2-g15-async.md section 4.5): a workspace in
    # the fast-path pilot set is outside async admission, even when the pilot
    # set above is empty (every workspace), unless it is listed here. The
    # list exists for the async-settle lane's own test workspace, which runs
    # in both pilots; comma-separated, at most 32, empty by default.
    async_settle_fastpath_overlap_workspaces: str = ""
    _async_settle_fastpath_overlap_workspace_ids: frozenset[str] = PrivateAttr(default=frozenset())
    # All mode with the pilot set above empty: async admission covers every
    # workspace, and the rule holds per request instead of per workspace
    # (docs/design/fast-admission-widening.md section 9.1). A request the
    # pilot leased takes no ticket from Python's own answer
    # (async_settle_admits_request), and the
    # workspaces listed here stay outside admission altogether, so the edge
    # may answer their async-v1 authorizes. The edge passes every other
    # workspace's to Python, the one ticket signer, unless the edge ticket
    # switch covers the workspace (fastpath_edge_async_ticket_workspaces):
    # then the edge answers and asks Python for the signature. Without that
    # switch and with fastpath_edge_async_leased, the edge also answers a
    # request it leases itself off the overlap list, with no ticket.
    # Comma-separated,
    # at most 32, all mode only, none of them on the overlap list; empty by
    # default.
    async_settle_fastpath_reserved_workspaces: str = ""
    _async_settle_fastpath_reserved_workspace_ids: frozenset[str] = PrivateAttr(default=frozenset())
    # Optional comma-separated serving-region allowlist for NEW async-v1
    # acceptance (the 500 ms durable handoff, D2). Empty keeps every region;
    # otherwise TR_SERVING_REGION must be explicit and listed. A region outside
    # it answers sync_required before opening the enqueue transaction, so a
    # region whose round trips to the Spanner leader cannot fit the handoff
    # never strands a timed-out transaction's locks on the authorization.
    # Snapshot-sync recovery and duplicates of accepted intents are unaffected.
    async_settle_accept_regions: str = ""
    _async_settle_accept_region_ids: frozenset[str] = PrivateAttr(default=frozenset())
    async_settle_enabled: bool = False
    # Permit ordinary decide async eligibility; off preserves the previous answer.
    async_settle_decide_route: bool = False
    async_settle_protection: bool = False
    async_settle_admission_refresh_enabled: bool = False
    async_settle_handoff_mode: Literal["outbox", "memory"] = "outbox"
    async_settle_ticket_kid: str = ""
    async_settle_ticket_issuer: str = ""
    async_settle_ticket_audience: str = ""
    # Independently mounted purpose key. Empty by default; rollout.sh NEVER
    # inherits this path from a previous revision (like the image break-glass).
    async_settle_ticket_private_key_file: str = ""
    # The public keys whose tickets are taken, beside the signer's own: the key
    # that comes next, and one that is retired, for 55 hours after it last
    # signed (docs/design/fast-admission-terminals.md section 5.1). The same text
    # as the gateway's setting of this name, {"kid":"issuer~base64url_key"}.
    async_settle_ticket_public_keys: str = ""
    _async_settle_ticket_public_keys: dict[str, tuple[str, str]] = PrivateAttr(default_factory=dict)
    async_settle_pilot_cap_micro: int = Field(default=0, ge=0)
    async_settle_ticket_ttl_seconds: int = Field(default=300, ge=1, le=300)
    # Operator-owned local settlement epoch, NOT the billing pause epoch or
    # shadow grant generation. Zero means authority has not been provisioned.
    async_settle_authority_epoch: int = Field(default=0, ge=0)

    # E2 routing snapshot publication (docs/design/routing-snapshot-v1.md,
    # "Publishing"). Off by default: the internal route is not registered and
    # neither snapshot module is imported. The key file is a Secret Manager
    # version mounted by rollout.sh, pinned by its number; the public key and
    # kid are its public identity, the trust anchor Go will be given, and the
    # publisher refuses a mounted key that is not the pinned one.
    routing_snapshot_publish_enabled: bool = False
    routing_snapshot_private_key_file: str = ""
    routing_snapshot_public_key: str = ""
    routing_snapshot_kid: str = ""
    # E2 edge policy publication (docs/design/routing-snapshot-v1.md, "The
    # edge policy"): the live settings and accepted image digests the edge
    # gates on, signed with the routing snapshot's key above. Off by default:
    # the route is not registered and no edge-policy module is imported.
    edge_policy_publish_enabled: bool = False
    # Published in the edge policy as async_settle.edge_decide
    # (docs/design/fast-admission-e2-g15-async.md section 6.2): whether the
    # edge may answer an async-v1 authorize itself. Off by default; rollout.sh
    # renders it as a literal false until the I4 step.
    fastpath_edge_decide_async: bool = False
    fastpath_edge_async_ticket_workspaces: str = ""
    _fastpath_edge_async_ticket_workspace_ids: frozenset[str] = PrivateAttr(default=frozenset())
    # Published in the edge policy as async_settle.edge_leased, with the
    # overlap workspaces admission covers as async_settle.overlap_workspaces
    # (docs/design/fast-admission-e2-g15-async.md, "Leased answers"): the
    # edge answers an async-v1 authorize of a workspace async admission
    # covers when it leases the request itself, with this process's answer to
    # a leased authorization (async_settle_admits_request with leased=True:
    # the admission-off answer off the overlap list). Off by default, and
    # only with admission on, so the policy bytes are unchanged until it is
    # set; the nodes must read the members first.
    fastpath_edge_async_leased: bool = False

    # Audited break-glass addition to the signed Stage D runtime policy. This
    # is deliberately empty and rollout.sh never inherits it from a revision.
    spend_lease_accepted_gcp_image_digests: str = ""
    # Arms the authorize-time billing-pause gate (trust_eligibility
    # .billing_paused_tx). The name predates the spend-lease pilot's removal;
    # production renders it true.
    spend_lease_trust_eligibility_enabled: bool = False
    trust_qualifying_providers: str = "stripe,x402"
    # Same account pin used by the deployed backfill and reconciliation jobs.
    trust_stripe_account_id: str = ""
    trust_tier3_min_days: int = 30
    trust_tier3_min_paid_microdollars: int = 50_000_000
    # Workspaces the trust-tier job recomputes at once. Each worker holds one
    # Spanner session, so the job's TR_SPANNER_POOL_SIZE must be at least this.
    trust_tier_job_concurrency: int = Field(default=1, ge=1, le=32)
    # Shadow the per-workspace pass with one bulk snapshot (trust_tier_bulk.py)
    # and log any workspace it acted on that the bulk selection missed. Reads
    # only; never changes what the pass does.
    trust_tier_shadow_enabled: bool = True
    max_workspaces_per_owner: int = 25
    operator_token: str = ""
    operator_identities: str = ""
    trust_reconcile_interval_seconds: int = 900
    trust_reconcile_max_age_seconds: int = 3_600
    # Stage D is inert until an attested enclave calls the new endpoint. Keep a
    # runtime kill switch so heartbeat writes can be stopped independently of a
    # code rollout while authorize continues to expose cohort metadata.
    stage_d_heartbeat_enabled: bool = True
    # Off until every accepted enclave image declares its heartbeats at boot
    # registration. On, a stream joins the heartbeat cohort only when its boot
    # declared them: a verified boot alone does not prove the enclave heartbeats.
    stage_d_require_heartbeat_declaration: bool = False
    # Emergency kill added 2026-09-03: declares no request Stage D eligible.
    stage_d_eligibility_enabled: bool = False
    stage_d_pilot_workspace_ids: str = "45819281-0ce9-4811-a0cd-c660ab3a116d"
    # The fast path's pilot (docs/design/fast-admission-pilot.md): an authorize
    # for a workspace in the set, from a control plane in one of the regions,
    # is admitted by the fast path's front door instead of a reservation, and
    # its terminal forwarded there. Off by default; the set is empty by
    # default; the front door's own switch (tr_fastpath_workspace) must also
    # be on, or it answers `off` and the request takes today's path.
    fastpath_pilot_enabled: bool = False
    fastpath_pilot_workspaces: str = ""
    fastpath_pilot_regions: str = "us-central1"
    # Which cells of nodes this control plane asks (docs/design/
    # fast-admission-regions.md section 5 rule 7): each a region and the range
    # of its nodes' addresses, as "us-central1=10.128.0.0/20". Its own region's
    # is asked first, then the others as listed. A control plane with no cell of
    # its own region here admits nothing under a lease, and still asks the listed
    # ones what a lease decides. Empty, there is one cell, and every serving
    # member is of it.
    fastpath_cells: str = ""
    # All mode (docs/design/fast-admission-widening.md sections 1, 9 and 11,
    # PR 5): the pilot covers every workspace but those on the exclude list,
    # instead of the explicit list above, which must then be empty. A request
    # is still leased only for a workspace the switch enables: this process
    # reads a copy of the enabled rows every 5 s (fastpath_frontdoor
    # .EnabledWorkspaceCopy), only in all mode and only in a pilot region.
    # Needs the typed Spanner store, and every async pilot workspace on the
    # exclude list or the overlap list (validate_fastpath_pilot_all). The
    # exclude list (comma-separated, at most 64) is read in either mode but
    # published, and acted on by the pilot, only in all mode; rollout.sh
    # takes it from scripts/deploy/fastpath_lists.sh. Off by default.
    fastpath_pilot_all: bool = False
    fastpath_pilot_exclude: str = ""
    # The 503 for headroom in leases (docs/design/fast-admission-widening.md
    # section 11 item 7; fast-admission-and-batched-settlement.md section
    # 4.4): on the typed Spanner authorize, a hold the credit rows cannot
    # cover, though the workspace's live fast-path leases hold enough that its
    # balance would, is answered 503 with Retry-After instead of the
    # insufficient_credits 402, in the reserve and in the insufficient-credit
    # precheck. The precheck's per-process memory keeps the workspace, as for
    # a 402, and re-reads its rows and leases on each hit, lock-free: 503
    # while leases hold the shortfall, 402 once the balance is exhausted, and
    # the request let through once headroom is back. Off, no lease is read and
    # every authorize answer is today's. Activation (PR 8) turns it on before WS6.
    fastpath_lease_headroom_503: bool = False
    # The fast path nodes' floor, in microdollars (infra/fastpath.tf
    # fastpath_floor, the node's -floor), for the 503 above: it is answered
    # only for a workspace whose headroom, counting what its live leases
    # hold, is at least this. Under it no lease can be topped up (a node
    # refuses one unless the headroom outside leases is at least the floor
    # plus the amount asked), what the leases hold comes back only when they
    # close, and the workspace can spend the rest before that, so a retry
    # cannot help: the answer is the insufficient_credits 402, as with the
    # 503 off (2026-11-21: after the floor went from $20 to $2, a workspace
    # within cents of empty was answered the 503 until it bought credit).
    # It changes which refusal is returned, never whether a request is
    # refused. 0, the default, compares nothing: every answer is as before
    # this setting. Not read with the 503 off. rollout.sh carries the value;
    # tests/test_fastpath_lease_headroom_floor.py holds it to the nodes'.
    fastpath_lease_headroom_503_floor_micro: int = Field(default=0, ge=0)
    # The enabler (docs/design/fast-admission-widening.md section 5): a
    # Cloud Run job, trusted_router.fastpath_enabler, which turns the
    # switch (tr_fastpath_workspace) on for eligible workspaces and off for
    # those no longer eligible. `off` reads and writes nothing; `dry-run`
    # reads one snapshot and logs its report; `apply` also writes, and then
    # only once an operator has armed it (fastpathctl enabler arm). The job's
    # own script renders these (scripts/deploy/fastpath_enabler_job.sh); the
    # include list (at most 32, exempt from the rank and from the bypass
    # exclusion) comes from scripts/deploy/fastpath_lists.sh. A workspace
    # joins with unspent credit of at least the enable balance and leaves
    # under the disable balance (section 4(b)). It joins at the required
    # tier or above, 3 by default: that must never be below the fast path
    # nodes' required tier in effect (infra/fastpath.tf
    # fastpath_required_tier, the node's -required-tier), or the enabler
    # would turn on workspaces every grant refuses; it is lowered only after
    # the nodes' is, and the nodes' raised only after it is.
    fastpath_enabler_mode: Literal["off", "dry-run", "apply"] = "off"
    fastpath_enabler_max_rank: int = Field(default=0, ge=0)
    fastpath_enabler_include: str = ""
    fastpath_enabler_enable_balance_micro: int = Field(default=100_000_000, gt=0)
    fastpath_enabler_disable_balance_micro: int = Field(default=40_000_000, gt=0)
    fastpath_enabler_required_tier: int = Field(default=3, ge=1, le=3)
    _fastpath_enabler_include_ids: frozenset[str] = PrivateAttr(default=frozenset())
    # Which keys with day, week or month spend windows the pilot covers
    # (docs/design/fast-admission-e2-key-windows.md section 5): `off` none,
    # `alert` the alert-only keys, `enforce` the alert-only and the enforcing
    # keys. One definition, read by this process's pilot cohort and published
    # in the edge policy for the Go edge. A lifetime cap or a strict budget
    # still keeps a key out. Any other spelling refuses to start.
    fastpath_pilot_key_windows: Literal["off", "alert", "enforce"] = "off"
    # Whether the Go edge decides a budget_strict key with no lifetime limit
    # and no spend window (docs/design/fast-admission-e2-strict-keys.md
    # section 5): `off` passes every strict key to Python, `shadow` has the
    # edge compose such a key's answer for its decide shadow to compare and
    # still pass it, `enforce` has it decide the key as an uncapped one, with
    # no key hold. Published in the edge policy only when not off. Python's
    # own pilot keeps every strict key out whatever this says: its leased
    # branch reads no tr_key_limit row, so it could not keep the strict
    # path's 402 for a missing one. Any other spelling refuses to start.
    fastpath_pilot_strict_keys: Literal["off", "shadow", "enforce"] = "off"
    # Whether the Go edge decides a key with a lifetime cap that is not
    # budget_strict while the key is far from its cap
    # (docs/design/fast-admission-e2-soft-caps.md section 5): `off` passes
    # every capped key to Python, `shadow` has the edge compose and check such
    # a key's request for its decide shadow to compare and still pass it,
    # `enforce` has it answer the request when the room under the cap is at
    # least ten of the request's holds, with no key hold, and pass it
    # otherwise. Published in the edge policy only when not off. Python's own
    # pilot keeps every capped key out whatever this says (pilot_key_capped):
    # its leased branch reads no tr_key_limit row. Any other spelling refuses
    # to start.
    fastpath_pilot_soft_caps: Literal["off", "shadow", "enforce"] = "off"
    # Streams on the lease (docs/design/fast-admission-streams.md section
    # 5.4). `fastpath_pilot_streams`: this process's pilot admits a stream the
    # enclave heartbeats under a lease (section 5.1's rule). It moves only
    # once increment 2b's release is pinned on every owner and front door
    # (docs/runbooks/fastpath-streams.md). `fastpath_edge_streams`: the Go
    # edge may decide streams too; published in the edge policy only when it,
    # `fastpath_pilot_streams` and `reap_snapshot_booking_enabled` are all
    # on, and turned on only after gate E. Both off by default.
    fastpath_pilot_streams: bool = False
    fastpath_edge_streams: bool = False
    # The Go edge may answer exact hosted decision models on route decide.
    # Published as optional fastpath_edge_hosted_decide and, when Python
    # supports decide tickets, async_settle.decide_route. Keep off until
    # every node reads both members; then shadow until agreement, then on.
    fastpath_edge_hosted_decide: Literal["off", "shadow", "on"] = "off"
    # A stream's ceiling beside its hold (docs/design/fast-admission-streams.md
    # section 12.4, PR 4): a stream whose reservation is below its estimate is
    # admitted under a lease with the estimate as its Ceiling, so its owner
    # cuts it where Stage D does, instead of passing over as `stream.hold`.
    # Read by this process's pilot and published in the edge policy as
    # `fastpath_stream_ceiling` for the Go edge. Off by default; it moves only
    # once every owner, front door and auditor runs PR 3's release and every
    # node reads the policy member (docs/runbooks/fastpath-streams.md), since
    # a node from before refuses the whole policy.
    fastpath_stream_ceiling: bool = False
    # A leased stream's heartbeat also tells the lease's owner the request's
    # token counts so far and the endpoint serving it. Off until every node
    # runs the release that keeps them and gives them back with a reap
    # (docs/runbooks/fastpath-deploy.md). The one before it takes them and
    # drops them, and any older one refuses the heartbeat.
    fastpath_heartbeat_fields: bool = False
    # A leased stream's heartbeat asks the lease's owner for its Hold verdict
    # (Tell) and checks row rule refusals against the owner (Check). Off until
    # every node runs the release that takes both members, since an older one
    # refuses a heartbeat carrying a member it does not know. It needs
    # fastpath_heartbeat_fields, so the owner keeps the counts and endpoint the
    # rules check.
    fastpath_heartbeat_rules: bool = False
    # A leased settle sends its versioned full record (the rows it would have
    # written) and the origin beside it to the front door. Off until every node
    # runs the release that takes the origin, since an older front door refuses
    # a field it does not know.
    fastpath_full_record: bool = False
    # An async settle reads its authorization, and a marked one's is asked of its
    # lease (services/fastpath_marked.py). The older wire reads it already. On in
    # every router before the first mark, and off only once none is open, none can
    # still be inserted (the lease census) and no ticket of one is left
    # (docs/design/fast-admission-terminals.md section 8): a router that does not
    # read the mark answers such a settle from its own intent, in memory, which a
    # crash loses. It needs fastpath_full_record, whose record the auditor writes
    # the settle from. With it on, the calls of every leased row say what the row
    # was admitted with, so every node first runs the release that takes that: an
    # older front door refuses a member it does not know, and no call is answered.
    fastpath_marked_settles: bool = False
    # The control plane makes the checks that follow the settles a lease's
    # auditor wrote: refills, budget emails and milestones
    # (services/settle_followup_drain.py). On before the first mark, and off only
    # once no marked row is open and tr_settle_followup has no row with a
    # pending_since: due, claimed or put off.
    fastpath_settle_followups: bool = False
    # Whose settles the lease's auditor records, in place of this service
    # (docs/design/fast-admission-terminals.md section 4.1,
    # services/fastpath_marks): the workspaces named, and a percent of all
    # workspaces, by a hash of the id. Read at admission only, by this
    # process and, through the edge policy, by the Go edge: a row keeps the
    # mark it was admitted with. Each workspace named is one the pilot covers,
    # and neither moves without fastpath_marked_settles. They move only once every node runs the release that reads
    # the policy's members, since an older one refuses the whole policy, and
    # every auditor the one that writes settles, with its switch on.
    fastpath_settle_mark_workspaces: str = ""
    fastpath_settle_mark_percent: int = Field(default=0, ge=0, le=100)
    # Whether this service reads the second mark (stream heartbeats live in the
    # lease) and permits the heartbeat mark admission switches
    # (docs/design/fast-admission-terminals.md section 5.2, step 12). Requires
    # fastpath_heartbeat_rules and fastpath_marked_settles.
    fastpath_marked_heartbeats: bool = False
    # Whose leased stream authorizations also get the second mark at admission
    # (docs/design/fast-admission-terminals.md section 5.2, step 12): the
    # workspaces named, and a percent of all workspaces, by a hash of the id at
    # step 12. Read at admission only, by this process and, through the edge
    # policy, by the Go edge: a row keeps the mark it was admitted with. They
    # move only once every node runs the release that reads the policy's
    # members, since an older one refuses the whole policy.
    fastpath_heartbeat_mark_workspaces: str = ""
    fastpath_heartbeat_mark_percent: int = Field(default=0, ge=0, le=100)
    # Whether the Go edge works marked async-v1 settles out beside Python, and
    # whose settles it also answers itself (docs/design/
    # fast-admission-terminals.md section 5.1, steps 10 and 11). Published in
    # the edge policy as fastpath_edge_settles only when this switch and async
    # admission are on and this process holds ticket authority. Both answer
    # settings require fastpath_edge_settles, which requires
    # fastpath_marked_settles and async_settle_admission_enabled.
    fastpath_edge_settles: bool = False
    fastpath_edge_settle_workspaces: str = ""
    fastpath_edge_settle_percent: int = Field(default=0, ge=0, le=100)
    # Whether the Go edge checks and prices heartbeats beside Python, and whose
    # second-marked heartbeats it would answer (docs/design/
    # fast-admission-terminals.md section 5.2, steps 13 and 14). Published in
    # the edge policy as fastpath_edge_heartbeats only when this switch is on.
    # Both answer settings require fastpath_edge_heartbeats, which requires
    # fastpath_marked_heartbeats.
    fastpath_edge_heartbeats: bool = False
    fastpath_edge_heartbeat_workspaces: str = ""
    fastpath_edge_heartbeat_percent: int = Field(default=0, ge=0, le=100)
    # The front door answers an admitted authorize in a few milliseconds, and
    # any call within 1.2 s however slow its owner and peer are (its
    # AnswerWithin), which this budget, the connection's 0.25 s included,
    # must outlast (tests/test_fastpath_frontdoor.py). A request past this
    # budget takes today's path, so the budget is spent inline on a customer
    # request.
    fastpath_front_door_timeout_seconds: float = 1.5
    _fastpath_pilot_workspace_ids: frozenset[str] = PrivateAttr(default=frozenset())
    _fastpath_pilot_region_ids: frozenset[str] = PrivateAttr(default=frozenset({"us-central1"}))
    _fastpath_cell_ranges: dict[str, ipaddress.IPv4Network] = PrivateAttr(default_factory=dict)
    _fastpath_pilot_exclude_ids: frozenset[str] = PrivateAttr(default=frozenset())
    _fastpath_settle_mark_workspace_ids: frozenset[str] = PrivateAttr(default=frozenset())
    _fastpath_heartbeat_mark_workspace_ids: frozenset[str] = PrivateAttr(default=frozenset())
    _fastpath_edge_settle_workspace_ids: frozenset[str] = PrivateAttr(default=frozenset())
    _fastpath_edge_heartbeat_workspace_ids: frozenset[str] = PrivateAttr(default=frozenset())
    stage_d_policy_refresh_seconds: int = 60
    stage_d_policy_cert_identity: str = (
        "https://github.com/Lore-Hex/quill-cloud-proxy/.github/workflows/"
        "publish-trust-gcp.yml@refs/heads/main"
    )
    stage_d_policy_oidc_issuer: str = "https://token.actions.githubusercontent.com"
    heartbeat_grace_seconds: int = 300
    # Decision 70's billing change. Heartbeats and guarded zero refunds ship
    # first; only an explicit rollout may book a crashed request's last durable
    # usage snapshot.
    reap_snapshot_booking_enabled: bool = False
    # Operational read-only flag. When set, write paths (credit
    # reservations, gateway authorize, signup, etc.) return 503 with
    # `Retry-After`; reads keep working. Used for the Spanner →
    # nam6 migration and any future maintenance window that needs
    # writes paused without dropping connections. Off in production
    # by default; flipped via `gcloud run services update --update-env-vars
    # TR_READ_ONLY=1` per region during a planned cutover. See the
    # multi-region expansion plan for the cutover sequence.
    read_only: bool = False
    # Durable settle outbox (docs/design/durable-settle-outbox.md). Default OFF:
    # the settle path is byte-identical and nothing is enqueued. When True, the
    # settle handler durably records each settle intent before applying it, and
    # the /internal/gateway/settle-outbox/drain worker recovers any that were
    # lost so the reaper never releases a completed request for free. Enabling is
    # a billing prod-behavior change — flip deliberately, per the design's
    # rollout section, after the shadow metrics are clean.
    settle_outbox_fast_drain_enabled: bool = False
    # Exceeds the unchanged 20s RPC cap plus at most 5s front-door work
    # between RPC starts, with one second scheduling margin.
    settle_outbox_stall_seconds: float = Field(default=26, ge=26, le=30)
    settle_outbox_poll_interval_seconds: float = Field(default=300, gt=0, le=300)
    settle_outbox_health_publish_interval_seconds: float = Field(default=2, gt=0, le=5)
    settle_outbox_claim_batch: int = Field(default=500, ge=1, le=500)
    settle_outbox_worker_concurrency: int = Field(default=1, ge=1, le=32)
    # Rows held per workspace in the fast drain; their money applies take turns.
    settle_outbox_workspace_slots: int = Field(default=1, ge=1, le=4)
    settle_outbox_lease_seconds: int = Field(default=300, ge=2, le=300)
    settle_outbox_pass_budget_seconds: float = Field(default=240, gt=0, le=240)
    settle_outbox_enabled: bool = False
    # A settle whose one-commit attempt failed with a transient store error
    # leaves its durably inserted intent to the drain instead of finalizing
    # inline on the same hot counter rows (docs/design/durable-settle-outbox.md
    # §7, "A contended one commit defers to the drain"). False keeps the inline
    # two-commit fallback.
    settle_contention_defers_to_drain: bool = False
    # Expand/contract switch for per-request Spanner records. ``legacy`` keeps
    # writing gateway authorizations and generation repair rows to tr_entities
    # while every region learns to read the typed table. ``typed`` moves new
    # authorizations to tr_gateway_authorization and uses the settle outbox as
    # the bounded repair source for ClickHouse activity delivery.
    request_record_write_mode: str = "legacy"
    # Local/test drains broadcast jobs opportunistically after settlement so
    # tests and demos are deterministic. Production should leave this false:
    # settlement enqueues durable jobs and a separate internal worker drains
    # them via /v1/internal/broadcast/drain.
    broadcast_inline_drain_enabled: bool = False
    # Attested gateway regions. Each entry is a Confidential Space VM
    # that terminates TLS *inside the enclave* — the trust property the
    # product is sold on (no third party ever sees prompt plaintext, not
    # even GCP edge). VMs run 24/7 (~$144/mo each), so we only enumerate
    # regions where we've actually deployed a VM. Adding a region here
    # without an actual VM in that region is dishonest — the cert SAN
    # mismatch breaks TLS and the attestation page lies.
    regions: str = ",".join(ENCLAVE_REGIONS)
    marketing_regions: str = (
        "us-central1,europe-west4,us-east4,us-west1,"
        "asia-northeast1,asia-east2,asia-southeast1,"
        # Standalone deployments on other clouds (multi-cloud-separation.md).
        "aws-eu-west-1,aws-eu-west-3,aws-eu-north-1,azure-australiaeast"
    )
    # Non-GCP deployments that have PASSED their own end-to-end smoke
    # (verify_deployment.sh --expect-monitor). Listing here turns the map dot
    # from "staged" to "live", so an entry is a factual claim, not decoration.
    # Stockholm (aws-eu-north-1) is deliberately absent: it replicates the
    # AWS-EU database but has no compute yet.
    external_live_regions: str = "aws-eu-west-1,aws-eu-west-3,azure-australiaeast"
    primary_region: str = "us-central1"
    # TR_SERVING_REGION identifies this process's deployment, not the primary
    # Spanner/journal region. Empty preserves primary_region as the fallback.
    serving_region: str = ""
    regional_api_hostname_template: str = "api-{region}.quillrouter.com"
    synthetic_monitor_region: str | None = None
    synthetic_monitor_api_key: str | None = None
    # Second internal probe credential, used by the enclave rollout gate
    # for the Stage D cohort. Empty leaves only the synthetic monitor key.
    stage_d_probe_api_key: str = ""
    async_settle_shadow_probe_api_key: str = Field(default="", repr=False)
    async_settle_shadow_probe_repetitions: int = Field(default=1, ge=1, le=8)
    async_settle_shadow_probe_cadence_minutes: int = Field(default=4, ge=1, le=30)
    synthetic_monitor_model: str = "trustedrouter/monitor"
    # Exact HTTPS control-plane origin synthetic canaries exercise. None falls
    # back to the canonical GCP plane. Observer-authenticated requests cannot
    # override it; otherwise an internal service could be induced to send its
    # monitor or gateway credentials to an attacker-selected destination.
    synthetic_control_plane_base_url: str | None = None
    # --- Lazy API-key federation -------------------------------------------
    # HOME side: the token peers present to /internal/federation/resolve-key.
    # Its OWN secret, never internal_gateway_token: anything holding that one
    # can already authorize and settle, i.e. move money. Empty disables
    # federation serving entirely (403), so a plane cannot become a user
    # directory by accident.
    federation_peer_token: str = ""
    # Expose writes only after every inference/edge plane enforces the policy.
    workspace_origin_controls_enabled: bool = False
    workspace_origin_peer_checks_enabled: bool = False
    # PEER side: the home plane this deployment resolves unknown keys from,
    # and the token it presents. Both empty = no federation, unknown key is
    # simply unknown.
    federation_home_base_url: str = ""
    federation_home_token: str = ""
    # --- Cross-plane credit transfer ---------------------------------------
    # A THIRD token, deliberately not either of the two above.
    #
    # federation_peer_token must never move money — that is the stated reason
    # it is not the internal gateway token (see routes/internal/federation.py).
    # If accepting credits were gated on it, the low-trust directory secret
    # would silently gain the power to change a balance. So credit transfer
    # gets its own secret, and the direction of the call follows the direction
    # of the value: the plane that HOLDS the credits pushes them.
    #
    # INBOUND: what this plane requires to be credited. Empty = this plane
    # refuses every inbound transfer, so a deployment cannot be funded by
    # accident or by a leaked directory token.
    federation_credit_inbound_token: str = ""
    # OUTBOUND: the plane this deployment may push credits TO, and the token it
    # presents there. Both empty = this plane cannot send credits anywhere.
    federation_credit_peer_base_url: str = ""
    federation_credit_peer_token: str = ""

    # --- Deferred settlement -----------------------------------------------
    # Lets a PEER plane serve a federated key's CREDITS traffic while the home
    # plane is unreachable: the spend is admitted against a transactional
    # outstanding cap, recorded durably as debt, and forwarded to the home
    # ledger when home returns. Identity federates and credits do not; usage
    # is the third category — a debt record, safe to apply late because
    # applying it only ever moves a home balance DOWN and an insert-once claim
    # at home makes double application impossible.
    #
    # OFF by default. A plane with this unset behaves exactly as before: a
    # federated key with no local balance gets 402 CREDITS_NOT_ON_THIS_PLANE.
    federation_deferred_settlement_enabled: bool = False
    # The bound on how much unsettled debt one workspace may run up on this
    # plane. Enforced by a conditional UPDATE at authorize, not a read-then-
    # check — 200 concurrent authorizes must not all see the same stale total.
    # This IS the worst-case exposure per workspace per outage (plus in-flight
    # estimate-vs-actual drift). $25.
    federation_deferred_max_outstanding_microdollars: int = 25_000_000
    # How long a deferred authorization may sit unsettled before the reaper
    # reclaims its estimate and releases the key-limit escrow. The enclave
    # dying between authorize and settle is routine (every deploy); without a
    # reaper the counter inflates permanently and the cap becomes a
    # self-inflicted, unrecoverable 402. Matches the 2h idempotency horizon.
    federation_deferred_authorization_ttl_seconds: int = 7_200
    # HOME side: which peers may apply usage to this plane's ledger, as
    # "plane=token,plane=token". The plane NAME is derived from WHICH token
    # authenticated — the request body never carries it — so one peer can
    # never claim under another's identity, and the insert-once key
    # (source_plane, authorization_id) is anchored in possession of a secret
    # rather than in text on the wire. Empty = this plane accepts no
    # federated settlements. NOT the resolve-key token (directory reads must
    # never gain money powers) and NOT the credit-transfer tokens (those
    # CREDIT a plane; this DEBITS usage — different power, different secret).
    federation_settlement_inbound_tokens: str = ""
    # PEER side: the token this plane presents to the home plane's
    # apply-usage endpoint. The target is federation_home_base_url.
    federation_settlement_home_token: str = ""
    # HOME's aggregate clamp: maximum usage one peer may apply to one
    # workspace per UTC day. Per-row ceilings bound nothing when the sender
    # controls row count; this is the number that actually caps a
    # compromised peer's damage per workspace per day. Default 4x the peer's
    # own outstanding cap.
    federation_settlement_workspace_daily_cap_microdollars: int = 100_000_000
    # Same-plane user-to-user transfers are final. This per-sender UTC-day
    # ceiling is enforced inside the balance transaction, alongside the debit.
    user_credit_transfer_daily_cap_microdollars: int = 100_000_000
    # The canonical target serves a self-signed cert minted inside the
    # TEE (AWS Nitro standalone deployments): probes skip CA verification
    # and the attestation probe instead verifies the document binds the
    # cert served on its own connection. Leave False wherever the
    # canonical gateway has a CA-issued cert (GCP).
    synthetic_canonical_attested: bool = False
    # In-process synthetic monitor. Every cloud schedules the monitor
    # differently — GCP has Cloud Scheduler driving a Cloud Run Job, AWS has an
    # EventBridge rule calling /internal/synthetic/run — and Azure Container
    # Apps has no equivalent that survives the CLI's argument handling. A
    # per-cloud scheduler is also one more thing that can silently stop: an
    # EventBridge connection whose stored token went stale flipped to
    # DEAUTHORIZED and the status page just went quiet, with the app healthy
    # and the rule ENABLED.
    #
    # Azure temporarily runs the pass in its serving process so the monitor
    # arrives with the deployment and no new scheduled resource. Its deploy
    # must therefore pin exactly one replica. AWS keeps this disabled and its
    # one existing EventBridge rule calls the authenticated app route.
    #
    # 0 = disabled (the default, so GCP/AWS keep their existing schedulers and
    # nothing double-runs).
    # MUST stay comfortably under the status page's staleness threshold
    # (monitor_freshness.stale_after_seconds, 300s). An interval EQUAL to the
    # threshold guarantees intermittent "Monitor Data Stale" banners: a pass
    # takes 10-17s, so the newest sample is always older than the interval by
    # the time the next one lands. 0 = disabled.
    synthetic_scheduler_interval_seconds: int = 0
    # Completions per pass. This IS real inference and it costs real money;
    # it is also the only thing that puts model/provider rows on the
    # leaderboard, because a model with no sample shows no verdict at all —
    # not green, not red, absent. Matches the AWS EventBridge rule's value.
    synthetic_scheduler_rotation_count: int = 8
    # Pin the enclave's PCR0 (EIF measurement). Set at deploy time from
    # the same value tools/deploy-aws-nitro.sh pins, so the probe turns
    # trust_degraded (pcr0_mismatch) if the serving enclave ever differs
    # from the deployed measurement. None = binding-only.
    attestation_expected_pcr0: str | None = None
    # Per-region alias/Cloud-Run probing is a GCP-topology concept: it
    # derives api-{region}.quillrouter.com aliases and *.run.app direct
    # URLs from templates. On a standalone single-gateway deployment
    # those templates produce hostnames that DO NOT EXIST, painting
    # permanent failures onto the status page. False = probe only the
    # canonical target.
    synthetic_regional_probes_enabled: bool = True
    # Image generation is sampled by a SEPARATE scheduled job
    # (-m trusted_router.synthetic.image_generation), not by the 1-minute
    # synthetic run. Only scripts/deploy/synthetic.sh creates that job, so
    # a deployment without it can never produce an image sample and must
    # not publish the component at all — an "unknown" row on a public
    # status page reads as "we are not sure our own service works".
    # Defaults True (the GCP shape); standalone deployments set it False.
    synthetic_image_probe_enabled: bool = True
    # Public readers describe the monitor plane, not their own credentials.
    # Explicit expectations also keep a stopped probe visible as stale/down.
    synthetic_status_probe_types: str = ""
    # Explicit control-plane /health URL attached to the canonical
    # target. Standalone deployments set this to their own control plane
    # (e.g. the App Runner URL) so control_plane_health measures the
    # RIGHT cloud; on GCP the per-region Cloud Run URLs already cover it.
    synthetic_control_plane_health_url: str | None = None
    # Extra gateway targets that share the canonical hostname but are
    # addressed at a SPECIFIC TCP endpoint: "name=connect_host,..." (e.g.
    # "eu-west-1=quill-enclave-nlb-....elb.eu-west-1.amazonaws.com").
    #
    # Why an endpoint instead of a hostname: an anycast/global record
    # (api-aws.trustedrouter.com -> AWS Global Accelerator) routes to
    # WHICHEVER region it prefers, so every probe lands on one of them and
    # a dead sibling is invisible. The enclave mints its cert inside the
    # TEE with a single SAN — the canonical hostname — so addressing a
    # region by its own load-balancer hostname would (correctly) fail
    # hostname validation. The probes therefore connect to connect_host
    # while SNI and the Host header stay derived from api_base_url.
    #
    # Empty = today's behaviour, exactly one canonical target.
    synthetic_gateway_region_targets: str = ""
    # Per-probe HTTP timeout for real provider-effective synthetic checks.
    # Keep this aligned with the gateway's first-byte budget. A successful
    # /responses probe in europe-west4 can legitimately take >10s on slow
    # cheap monitor routes, so 10s creates false downtime.
    synthetic_monitor_timeout_seconds: float = 20.0
    # Hard wall-clock ceiling for one admitted synthetic run. Eight provider
    # calls under the billing-concurrency limit of two take four ~20s p99
    # waves; adding the normal 10-17s probe work gives ~97s. 240s is ~2.47x
    # that budget while ensuring a wedged read cannot own the run slot forever.
    synthetic_run_deadline_seconds: float = 240.0
    # Remediation is an observe-only monitor read running through an internal
    # HTTP surface during the service split. Keep its request budget far below
    # the general synthetic pass budget so an unavailable analytics replica
    # cannot occupy control-plane request capacity for minutes.
    synthetic_remediator_deadline_seconds: float = 15.0
    # Ceiling on each analytics read inside one remediator pass. A healthy
    # pass makes ~13 small ClickHouse reads of ~0.1 s each (whole pass
    # 1.6-2.0 s). The reads run concurrently in at most two dependent rounds,
    # so a pass whose reads all hit this cap still ends near 2x it, inside the
    # request deadline above. Without it each read kept the client's 20 s
    # default and one slow answer outlived the whole 15 s deadline.
    synthetic_remediator_read_timeout_seconds: float = 5.0
    # Monthly self-funding for the monitor workspace, applied lazily on its
    # own gateway-authorize path (synthetic/funding.py). Each deployment has
    # its own database, so each cloud's monitor funds itself from config —
    # no cron, no per-cloud manual grant to forget. 0 disables.
    synthetic_monitor_monthly_grant_dollars: float = 200.0
    synthetic_status_sample_limit: int = 5000
    synthetic_status_raw_retention_days: int = 14
    synthetic_status_rollup_retention_months: int = 24
    synthetic_status_us_url: str = "https://status-us.trustedrouter.com/status.json"
    synthetic_status_eu_url: str = "https://status-eu.trustedrouter.com/status.json"
    # Fleet peer list ("name=base_url,..."): every deployment watches every
    # deployment's public status page — its own included, which proves the
    # local public serving path end to end. Feeds /fleet.json and the
    # peer_monitor probes (synthetic/fleet.py). Config-as-code default on
    # purpose: a peer added here reaches all clouds on their next image roll
    # with no per-cloud env edits. Empty disables (tests set environment=test,
    # which also gates the probes off — see run_synthetic_once).
    # The standing remediator (synthetic/remediator.py): "off" | "observe" |
    # "act". "off" is the kill switch: it stops the in-process loop AND every
    # pass a scheduler requests over HTTP. Observe-first is the contract — a
    # week of recorded decisions calibrates flap rates before any actuator
    # moves traffic. "act" is accepted now so the flip is config-only later,
    # but until actuators ship it behaves as observe.
    remediator_mode: str = "observe"
    remediator_interval_seconds: int = 120
    # Cloud Run request-based CPU may pause background coroutines between
    # requests. GCP drives remediation from its scheduled synthetic worker;
    # AWS reuses its existing EventBridge synthetic rule. Both disable this
    # loop. Azure retains it only while its observer is pinned to one replica.
    remediator_in_process_enabled: bool = True
    synthetic_fleet_peers: str = (
        "gcp=https://trustedrouter.com"
        ",aws=https://aws.trustedrouter.com"
        ",azure=https://azure.trustedrouter.com"
    )
    # Deliberately empty: the auto ladder lives in exactly one place,
    # DEFAULT_AUTO_MODEL_ORDER in catalog_data.py, and an empty setting is what
    # lets that default through in auto_candidate_models().
    #
    # This used to hold its own copy of the ladder. Because the setting was
    # always non-empty it always won, so the "default" in catalog_data.py never
    # applied to routing and the two silently drifted apart — the copy here
    # still led with claude-opus-4.7 and named retired model versions. Editing
    # the documented ladder changed the advertised catalog and nothing else.
    # Keep this empty; set TR_AUTO_MODEL_ORDER to override at runtime.
    #
    # IDs follow OpenRouter naming exactly to line up with the ingest
    # snapshot — `moonshotai/...` not `kimi/...`, `mistralai/...` not
    # `mistral/...`, `meta-llama/...` for Cerebras-served Llama, etc.
    auto_model_order: str = ""

    max_request_body_bytes: int = 4 * 1024 * 1024
    max_in_flight_request_body_bytes: int = 64 * 1024 * 1024
    max_concurrent_request_bodies: int = 16
    request_body_read_timeout_seconds: float = 30.0

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # Order = priority (highest first). Init kwargs and env vars still
        # win; the local key file is a fallback when neither is set, before
        # built-in defaults take over.
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            _LocalKeyFileSource(settings_cls),
            file_secret_settings,
        )

    @field_validator("reserved_tokens_exchange_fee_bps")
    @classmethod
    def reserved_tokens_exchange_fee_matches_terms(cls, value: int | None) -> int | None:
        if value is not None and value != 10:
            raise ValueError("TR_RESERVED_TOKENS_EXCHANGE_FEE_BPS must equal 10; a fee change needs a new terms version")
        return value

    @field_validator("resale_fee_bps")
    @classmethod
    def resale_fee_matches_terms(cls, value: int) -> int:
        if value != 500:
            raise ValueError("TR_RESALE_FEE_BPS must equal 500; a fee change needs a new terms version")
        return value

    @field_validator("ses_feedback_topic_arns")
    @classmethod
    def ses_feedback_topics_are_sns_arns(cls, value: str) -> str:
        # An empty or malformed list would refuse every SES feedback message
        # and silently stop bounce suppression; refuse to start instead.
        topics = [item.strip() for item in value.split(",") if item.strip()]
        if not topics or any(
            re.fullmatch(r"arn:aws[a-z-]*:sns:[a-z0-9-]+:[0-9]{12}:[A-Za-z0-9_-]{1,256}", topic) is None
            for topic in topics
        ):
            raise ValueError("TR_SES_FEEDBACK_TOPIC_ARNS must list one or more SNS topic ARNs")
        return value

    @property
    def ses_feedback_topic_arn_set(self) -> frozenset[str]:
        return frozenset(item.strip() for item in self.ses_feedback_topic_arns.split(",") if item.strip())

    @field_validator("remediator_mode")
    @classmethod
    def remediator_mode_is_known(cls, value: str) -> str:
        # A kill switch must not have a silent spelling. The readers compare
        # with "off" exactly, so "OFF" or "disabled" used to mean "not off":
        # the remediator kept running while the operator believed it stopped.
        # A misspelt "observe" is no better the other way. Refuse to start, so
        # the mistake is an error on the operator's screen and the previous
        # revision keeps serving.
        mode = value.strip().lower()
        if mode not in {"off", "observe", "act"}:
            raise ValueError("TR_REMEDIATOR_MODE must be one of: off, observe, act")
        return mode

    @field_validator("stripe_no_link_payment_method_configuration")
    @classmethod
    def strip_stripe_no_link_payment_method_configuration(cls, value: str) -> str:
        return value.strip()

    @field_validator("stripe_no_link_test_percent")
    @classmethod
    def clamp_stripe_no_link_test_percent(cls, value: int) -> int:
        return max(0, min(100, value))

    @model_validator(mode="after")
    def turnstile_enforce_has_keys(self) -> Settings:
        # Refuse to start rather than serve a check that cannot pass or,
        # worse, one that is skipped because a key is missing.
        if self.turnstile_mode == "enforce" and not (
            self.turnstile_site_key.strip() and (self.turnstile_secret_key or "").strip()
        ):
            raise ValueError(
                "TR_TURNSTILE_MODE=enforce requires TR_TURNSTILE_SITE_KEY and TR_TURNSTILE_SECRET_KEY"
            )
        if self.turnstile_wallet_signup == "enforce" and self.turnstile_mode != "enforce":
            raise ValueError("TR_TURNSTILE_WALLET_SIGNUP=enforce requires TR_TURNSTILE_MODE=enforce")
        return self

    @model_validator(mode="after")
    def drain_budget_within_lease(self) -> Settings:
        if (self.settle_outbox_fast_drain_enabled
                and self.settle_outbox_pass_budget_seconds >= self.settle_outbox_lease_seconds):
            raise ValueError("fast drain pass budget must be below its lease")
        if self.service_surface == "settle-drain" and self.settle_outbox_fast_drain_enabled:
            if self.settle_outbox_poll_interval_seconds > 1:
                raise ValueError("warm drain poll interval must be at most one second")
            if self.settle_outbox_lease_seconds > 30:
                raise ValueError("warm drain lease must be at most 30 seconds for crash reclaim")
            if self.settle_outbox_health_publish_interval_seconds > 2:
                raise ValueError("warm drain health interval must be at most two seconds")
        return self

    @model_validator(mode="after")
    def parse_shadow_workspaces(self) -> Settings:
        ids = frozenset(part.strip() for part in self.async_settle_shadow_workspaces.split(",") if part.strip())
        if len(ids) > 32 or any(re.fullmatch(r"[A-Za-z0-9_./:@+\-]{1,64}", value) is None for value in ids):
            raise ValueError("invalid async settle shadow workspace set")
        self._async_settle_shadow_workspace_ids = ids
        return self

    @property
    def async_settle_shadow_workspace_ids(self) -> frozenset[str]:
        return self._async_settle_shadow_workspace_ids

    @model_validator(mode="after")
    def parse_shadow_regions(self) -> Settings:
        regions = frozenset(part.strip() for part in self.async_settle_shadow_regions.split(",") if part.strip())
        if any(re.fullmatch(r"[a-z0-9\-]{1,32}", value) is None for value in regions):
            raise ValueError("invalid async settle shadow region set")
        if (regions and self.async_settle_shadow_health_region
                and self.async_settle_shadow_health_region not in regions):
            raise ValueError("TR_ASYNC_SETTLE_SHADOW_HEALTH_REGION must be in TR_ASYNC_SETTLE_SHADOW_REGIONS "
                             "so the shadow health publisher is not excluded")
        self._async_settle_shadow_region_ids = regions
        return self

    @model_validator(mode="after")
    def parse_negotiation_regions(self) -> Settings:
        regions = frozenset(part.strip() for part in self.async_settle_negotiation_regions.split(",") if part.strip())
        if any(re.fullmatch(r"[a-z0-9\-]{1,32}", value) is None for value in regions):
            raise ValueError("invalid async settle negotiation region set")
        self._async_settle_negotiation_region_ids = regions
        return self

    def async_settle_negotiation_region_allowed(self, region: str | None) -> bool:
        return not self._async_settle_negotiation_region_ids or (
            bool(region) and region in self._async_settle_negotiation_region_ids)

    @property
    def async_settle_shadow_region_ids(self) -> frozenset[str]:
        return self._async_settle_shadow_region_ids

    def async_settle_shadow_region_allowed(self) -> bool:
        # Fastpath uses this same process-region resolver. Require the explicit
        # serving pin here: its primary_region fallback must not opt a boot in.
        return not self._async_settle_shadow_region_ids or (
            bool(self.serving_region) and self.effective_serving_region in self._async_settle_shadow_region_ids)

    def regional_async_settle_shadow_policy(self) -> str:
        """Region-filtered raw pin; preserve existing expiry checks at each layer."""
        return self.async_settle_shadow_policy if self.async_settle_shadow_region_allowed() else ""

    @model_validator(mode="after")
    def parse_shadow_expiry(self) -> Settings:
        raw = self.async_settle_shadow_expires_at.strip()
        if not raw:
            self._async_settle_shadow_expiry = None
            return self
        try:
            self._async_settle_shadow_expiry = parse_shadow_expiry(raw)
        except ValueError as error:
            # Fail closed, never fail the revision: an invalid expiry is expired.
            self._async_settle_shadow_expiry = float("-inf")
            reason = str(error)
            if reason not in _LOGGED_SHADOW_EXPIRY_ERRORS:
                _LOGGED_SHADOW_EXPIRY_ERRORS.add(reason)
                logger.warning("async settle shadow expiry invalid; shadow pins are off reason=%s", reason)
        return self

    def stop_async_settle_shadow(self) -> None:
        """Process-local terminal latch shared by every shadow entry point."""
        self._async_settle_shadow_stopped = True

    def async_settle_shadow_live(self, now: float | None = None) -> bool:
        """Whether shadow pins may act now. Monotone: once False, never True again.

        Local and test environments without an expiry run unbounded; every
        deployed environment needs an unexpired ``async_settle_shadow_expires_at``.
        """
        if self._async_settle_shadow_stopped or not self.async_settle_shadow_region_allowed():
            return False
        expiry = self._async_settle_shadow_expiry
        if expiry is None:
            return self.environment.lower() in {"local", "test"}
        return (time.time() if now is None else now) < expiry

    def effective_async_settle_shadow_policy(self, now: float | None = None) -> str:
        """The shadow policy pin, or "" outside its region, expiry or stop gates."""
        return self.async_settle_shadow_policy if self.async_settle_shadow_live(now) else ""

    @model_validator(mode="after")
    def parse_fastpath_pilot(self) -> Settings:
        ids = frozenset(part.strip() for part in self.fastpath_pilot_workspaces.split(",") if part.strip())
        if len(ids) > 32 or any(re.fullmatch(r"[A-Za-z0-9_./:@+\-]{1,64}", value) is None for value in ids):
            raise ValueError("invalid fast path pilot workspace set")
        regions = frozenset(part.strip() for part in self.fastpath_pilot_regions.split(",") if part.strip())
        if any(re.fullmatch(r"[a-z0-9\-]{1,32}", value) is None for value in regions):
            raise ValueError("invalid fast path pilot region set")
        cells: dict[str, ipaddress.IPv4Network] = {}
        for part in filter(None, (part.strip(" ") for part in self.fastpath_cells.split(","))):
            region, _, addresses = part.partition("=")
            try:
                found = ipaddress.IPv4Network(addresses)
            except ValueError as exc:
                raise ValueError("a fast path cell is a region and the range of its nodes' addresses") from exc
            # As the nodes' own -region-range is written, and not as a mask.
            if re.fullmatch(r"[a-z0-9\-]{1,32}", region) is None or str(found) != addresses:
                raise ValueError("a fast path cell is a region and the range of its nodes' addresses")
            if not found.prefixlen or region in cells or any(found.overlaps(other) for other in cells.values()):
                raise ValueError("a fast path cell of every address, or two of one region or with one address")
            cells[region] = found
        if self.fastpath_pilot_enabled and len(regions) > 1 and not cells:
            raise ValueError("a fast path pilot in several regions requires fastpath_cells")
        self._fastpath_cell_ranges = cells
        if not 0 < self.fastpath_front_door_timeout_seconds <= 5:
            raise ValueError("fast path front door timeout must be within (0, 5] seconds")
        # The edge policy's fastpath_pilot_exclude bound (edge_policy
        # .MAX_PILOT_EXCLUDE, Go's maxPilotExclude) and id rule.
        exclude = frozenset(part.strip() for part in self.fastpath_pilot_exclude.split(",") if part.strip())
        if len(exclude) > 64 or any(re.fullmatch(r"[A-Za-z0-9_./:@+\-]{1,64}", value) is None for value in exclude):
            raise ValueError("invalid fast path pilot exclude set")
        self._fastpath_pilot_workspace_ids = ids
        self._fastpath_pilot_region_ids = regions
        self._fastpath_pilot_exclude_ids = exclude
        marked = frozenset(part.strip() for part in self.fastpath_settle_mark_workspaces.split(",") if part.strip())
        if len(marked) > 32 or any(re.fullmatch(r"[A-Za-z0-9_./:@+\-]{1,64}", value) is None for value in marked):
            raise ValueError("invalid fast path settle mark workspace set")
        # The settle drain's worker admits nothing and publishes no policy. It has
        # the marks of the router's revision that it was deployed from
        # (scripts/deploy/settle_drain_config.py), which passed this, only to count
        # whose settle was left with Python (fastpath_marks.held_back_of), and has
        # not the pilot's lists to check them by.
        if self.service_surface != "settle-drain" and not all(self.fastpath_covers(value) for value in marked):
            raise ValueError("a fast path settle mark workspace is one the pilot covers")
        if marked.intersection(self._async_settle_shadow_workspace_ids):
            raise ValueError("a fast path settle mark workspace is not one async settle shadows")
        if self.fastpath_heartbeat_rules and not self.fastpath_heartbeat_fields:
            raise ValueError("fast path heartbeat rules require fastpath_heartbeat_fields")
        if self.fastpath_marked_settles and not self.fastpath_full_record:
            raise ValueError("fast path marked settles require fastpath_full_record")
        if marked or self.fastpath_settle_mark_percent:
            if not self.fastpath_marked_settles:
                raise ValueError("fast path settle marks require fastpath_marked_settles")
            if not self.fastpath_settle_followups:
                raise ValueError("fast path settle marks require fastpath_settle_followups")
            # A percent marks the settles of whoever the pilot leases. The probes
            # wait for a row that this service settles (section 5.2), so the pilot
            # leases none of theirs, and, where it names its workspaces, none on
            # the exclude list, which it does not read there. The enabler turns a
            # probe's workspace off too, but later, and not on every pass.
            if any(self.fastpath_covers(value) for value in exclude.union(self.client_events_synthetic_workspace_ids)):
                raise ValueError("with settles marked, the fast path covers no probe's workspace and none it excludes")
        self._fastpath_settle_mark_workspace_ids = marked
        heartbeat_marked = frozenset(
            part.strip() for part in self.fastpath_heartbeat_mark_workspaces.split(",") if part.strip()
        )
        if len(heartbeat_marked) > 32 or any(
            re.fullmatch(r"[A-Za-z0-9_./:@+\-]{1,64}", value) is None for value in heartbeat_marked
        ):
            raise ValueError("invalid fast path heartbeat mark workspace set")
        if not all(self.fastpath_covers(value) for value in heartbeat_marked):
            raise ValueError("a fast path heartbeat mark workspace is one the pilot covers")
        if heartbeat_marked.intersection(self._async_settle_shadow_workspace_ids):
            raise ValueError("a fast path heartbeat mark workspace is not one async settle shadows")
        if not all(self.fastpath_marks_settles_of(value) for value in heartbeat_marked):
            raise ValueError("a fast path heartbeat mark workspace is one whose settles are marked")
        if self.fastpath_marked_heartbeats:
            if not self.fastpath_heartbeat_rules:
                raise ValueError("fast path marked heartbeats require fastpath_heartbeat_rules")
            if not self.fastpath_marked_settles:
                raise ValueError("fast path marked heartbeats require fastpath_marked_settles")
        if heartbeat_marked or self.fastpath_heartbeat_mark_percent:
            if not self.fastpath_marked_heartbeats:
                raise ValueError("fast path heartbeat marks require fastpath_marked_heartbeats")
            if self.fastpath_heartbeat_mark_percent and self.fastpath_settle_mark_percent != 100:
                raise ValueError("fast path heartbeat mark percent requires fastpath_settle_mark_percent of 100")
        self._fastpath_heartbeat_mark_workspace_ids = heartbeat_marked
        return self

    @property
    def fastpath_pilot_workspace_ids(self) -> frozenset[str]:
        return self._fastpath_pilot_workspace_ids

    @property
    def fastpath_pilot_region_ids(self) -> frozenset[str]:
        return self._fastpath_pilot_region_ids

    @property
    def fastpath_admission_region_ids(self) -> frozenset[str]:
        """The pilot regions whose control plane may have a request admitted under
        a lease: those with a cell of their own to ask."""
        cells = self._fastpath_cell_ranges
        return self._fastpath_pilot_region_ids.intersection(cells) if cells else self._fastpath_pilot_region_ids

    @property
    def fastpath_cells_to_ask(self) -> tuple[ipaddress.IPv4Network, ...]:
        """The cells' ranges, this control plane's own region's first. None with
        fastpath_cells empty: every serving member is asked."""
        ranges = self._fastpath_cell_ranges
        return tuple(ranges[region] for region in sorted(ranges, key=self.effective_serving_region.__ne__))

    @property
    def fastpath_pilot_exclude_ids(self) -> frozenset[str]:
        return self._fastpath_pilot_exclude_ids

    @property
    def fastpath_settle_mark_workspace_ids(self) -> frozenset[str]:
        return self._fastpath_settle_mark_workspace_ids

    @property
    def fastpath_heartbeat_mark_workspace_ids(self) -> frozenset[str]:
        return self._fastpath_heartbeat_mark_workspace_ids

    def fastpath_marks_settles_of(self, workspace_id: str) -> bool:
        """Whether a leased settle of the workspace is to be marked
        (services/fastpath_shares), as the edge's EdgePolicy.MarksSettles."""
        from trusted_router.services.fastpath_shares import marks_settles_of

        return marks_settles_of(
            workspace_id, workspaces=self._fastpath_settle_mark_workspace_ids,
            percent=self.fastpath_settle_mark_percent,
        )

    def fastpath_marks_heartbeats_of(self, workspace_id: str) -> bool:
        """Whether a leased stream of the workspace is to get the second mark
        (services/fastpath_shares), as the edge's EdgePolicy.MarksHeartbeats."""
        from trusted_router.services.fastpath_shares import marks_heartbeats_of

        return marks_heartbeats_of(
            workspace_id, workspaces=self._fastpath_heartbeat_mark_workspace_ids,
            percent=self.fastpath_heartbeat_mark_percent,
        )

    def fastpath_covers(self, workspace_id: str) -> bool:
        """Whether the pilot's policy covers the workspace (fast-admission-
        widening.md section 9): in all mode, not on the exclude list;
        otherwise in the explicit set. The policy alone, never the switch:
        the edge's EdgePolicy.Covers reads the same members."""
        from trusted_router.services.fastpath_frontdoor import fastpath_covers

        return fastpath_covers(
            pilot_all=self.fastpath_pilot_all, pilot_workspace_ids=self._fastpath_pilot_workspace_ids,
            pilot_exclude_ids=self._fastpath_pilot_exclude_ids, workspace_id=workspace_id,
        )

    @model_validator(mode="after")
    def parse_pilot_workspaces(self) -> Settings:
        ids = frozenset(part.strip() for part in self.async_settle_pilot_workspaces.split(",") if part.strip())
        if len(ids) > 32 or any(re.fullmatch(r"[A-Za-z0-9_./:@+\-]{1,64}", value) is None for value in ids):
            raise ValueError("invalid async settle pilot workspace set")
        self._async_settle_pilot_workspace_ids = ids
        return self

    @property
    def async_settle_pilot_workspace_ids(self) -> frozenset[str]:
        return self._async_settle_pilot_workspace_ids

    @model_validator(mode="after")
    def parse_fastpath_edge_async_ticket_workspaces(self) -> Settings:
        ids = frozenset(
            part.strip() for part in self.fastpath_edge_async_ticket_workspaces.split(",") if part.strip()
        )
        if ids != {"*"} and (len(ids) > 32 or any(
            re.fullmatch(r"[A-Za-z0-9_./:@+\-]{1,64}", value) is None for value in ids
        )):
            raise ValueError("invalid fast path edge async ticket workspace set")
        if self.fastpath_edge_async_ticket_workspaces and not ids:
            raise ValueError("empty fast path edge async ticket workspace set")
        self._fastpath_edge_async_ticket_workspace_ids = ids
        return self

    @property
    def fastpath_edge_async_ticket_workspace_ids(self) -> frozenset[str]:
        return self._fastpath_edge_async_ticket_workspace_ids

    @property
    def fastpath_edge_async_tickets_enabled(self) -> bool:
        return bool(self.fastpath_edge_async_ticket_workspaces)

    def fastpath_edge_async_ticket_allows(self, workspace_id: str) -> bool:
        return (
            self.fastpath_edge_async_tickets_enabled
            and self.async_settle_admission_enabled
            and self.async_settle_pilot_allows(workspace_id)
            and ("*" in self._fastpath_edge_async_ticket_workspace_ids
                 or workspace_id in self._fastpath_edge_async_ticket_workspace_ids)
        )

    @model_validator(mode="after")
    def parse_async_settle_ticket_public_keys(self) -> Settings:
        """By kid, the issuer and the key, as the gateway reads them
        (qcp:enclave-go/internal/trustedrouter/async_settlement.go,
        parseAsyncPublicKeys). One bad entry refuses the whole setting."""
        from trusted_router.detached_jws import b64decode

        def once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            if len(dict(pairs)) != len(pairs):
                raise ValueError("duplicate kid")
            return dict(pairs)

        keys: dict[str, tuple[str, str]] = {}
        if self.async_settle_ticket_public_keys:
            identity = re.compile(r"[A-Za-z0-9_./:@+\-]{1,512}")
            try:
                for kid, entry in json.loads(self.async_settle_ticket_public_keys, object_pairs_hook=once).items():
                    issuer, _, key = entry.partition("~")
                    if not (identity.fullmatch(kid) and identity.fullmatch(issuer) and len(b64decode(key)) == 32):
                        raise ValueError("entry")
                    keys[kid] = (issuer, key)
            except (ValueError, AttributeError) as exc:
                raise ValueError("invalid async settle ticket public keys") from exc
        self._async_settle_ticket_public_keys = keys
        return self

    @property
    def async_settle_ticket_public_keys_by_kid(self) -> dict[str, tuple[str, str]]:
        return self._async_settle_ticket_public_keys

    @model_validator(mode="after")
    def parse_fastpath_overlap_workspaces(self) -> Settings:
        ids = frozenset(
            part.strip() for part in self.async_settle_fastpath_overlap_workspaces.split(",") if part.strip()
        )
        if len(ids) > 32 or any(re.fullmatch(r"[A-Za-z0-9_./:@+\-]{1,64}", value) is None for value in ids):
            raise ValueError("invalid async settle fast path overlap workspace set")
        self._async_settle_fastpath_overlap_workspace_ids = ids
        return self

    @property
    def async_settle_fastpath_overlap_workspace_ids(self) -> frozenset[str]:
        return self._async_settle_fastpath_overlap_workspace_ids

    @model_validator(mode="after")
    def parse_fastpath_reserved_workspaces(self) -> Settings:
        """The reserved list (fast-admission-widening.md section 9.1), bounded
        as the pilot set is. All mode only: under the explicit list the
        fast-path pilot set already says which workspaces admission leaves
        out. Never an overlap workspace, which is admitted by definition."""
        ids = frozenset(
            part.strip() for part in self.async_settle_fastpath_reserved_workspaces.split(",") if part.strip()
        )
        if len(ids) > 32 or any(re.fullmatch(r"[A-Za-z0-9_./:@+\-]{1,64}", value) is None for value in ids):
            raise ValueError("invalid async settle fast path reserved workspace set")
        if ids and not self.fastpath_pilot_all:
            raise ValueError("TR_ASYNC_SETTLE_FASTPATH_RESERVED_WORKSPACES requires TR_FASTPATH_PILOT_ALL")
        both = ids & self._async_settle_fastpath_overlap_workspace_ids
        if both:
            # Counted, not named: the ids are the operator's to look up.
            raise ValueError(f"{len(both)} TR_ASYNC_SETTLE_FASTPATH_RESERVED_WORKSPACES also on "
                             "TR_ASYNC_SETTLE_FASTPATH_OVERLAP_WORKSPACES")
        self._async_settle_fastpath_reserved_workspace_ids = ids
        return self

    @property
    def async_settle_fastpath_reserved_workspace_ids(self) -> frozenset[str]:
        return self._async_settle_fastpath_reserved_workspace_ids

    @model_validator(mode="after")
    def validate_fastpath_pilot_all(self) -> Settings:
        """All mode's preconditions (fast-admission-widening.md sections 9
        and 11, PR 5), each refusing to start the process:

        - the typed Spanner store: the AWS and Azure planes' Postgres store
          has neither the debt rules nor the covering pass (section 2);
        - an empty explicit list, the policy's one encoding of all mode;
        - every async pilot workspace on the exclude list or the overlap
          list, so the operator says which path each takes and turning all
          mode on never moves one silently;
        - every reserved workspace one the pilot covers (off the exclude
          list): a workspace the fast path never takes has nothing to
          reserve.

        An empty async pilot set with admission on is allowed (section 9.1):
        admission then covers every workspace but the reserved list, which is
        the policy's bounded exclusion, and a leased request takes no ticket
        (async_settle_admits_request).
        """
        if not self.fastpath_pilot_all:
            return self
        if self.storage_backend != "spanner-clickhouse":
            raise ValueError("TR_FASTPATH_PILOT_ALL requires TR_STORAGE_BACKEND=spanner-clickhouse")
        if self._fastpath_pilot_workspace_ids:
            raise ValueError("TR_FASTPATH_PILOT_ALL requires an empty TR_FASTPATH_PILOT_WORKSPACES")
        unplaced = (self._async_settle_pilot_workspace_ids - self._fastpath_pilot_exclude_ids
                    - self._async_settle_fastpath_overlap_workspace_ids)
        if unplaced:
            # Counted, not named: the ids are the operator's to look up.
            raise ValueError(f"TR_FASTPATH_PILOT_ALL: {len(unplaced)} TR_ASYNC_SETTLE_PILOT_WORKSPACES "
                             "on neither TR_FASTPATH_PILOT_EXCLUDE nor TR_ASYNC_SETTLE_FASTPATH_OVERLAP_WORKSPACES")
        uncovered = self._async_settle_fastpath_reserved_workspace_ids & self._fastpath_pilot_exclude_ids
        if uncovered:
            raise ValueError(f"TR_FASTPATH_PILOT_ALL: {len(uncovered)} TR_ASYNC_SETTLE_FASTPATH_RESERVED_WORKSPACES "
                             "on TR_FASTPATH_PILOT_EXCLUDE")
        return self

    @model_validator(mode="after")
    def parse_fastpath_enabler(self) -> Settings:
        """The enabler's include list, as the pilot set is bounded (at most
        32 workspace ids), and its two balances in order: the disable
        balance below the enable balance, so a workspace near the line does
        not join and leave on alternate runs."""
        include = frozenset(part.strip() for part in self.fastpath_enabler_include.split(",") if part.strip())
        if len(include) > 32 or any(re.fullmatch(r"[A-Za-z0-9_./:@+\-]{1,64}", value) is None for value in include):
            raise ValueError("invalid fast path enabler include set")
        if self.fastpath_enabler_disable_balance_micro >= self.fastpath_enabler_enable_balance_micro:
            raise ValueError("TR_FASTPATH_ENABLER_DISABLE_BALANCE_MICRO must be below "
                             "TR_FASTPATH_ENABLER_ENABLE_BALANCE_MICRO")
        self._fastpath_enabler_include_ids = include
        return self

    @property
    def fastpath_enabler_include_ids(self) -> frozenset[str]:
        return self._fastpath_enabler_include_ids

    @property
    def async_settle_fastpath_excluded_workspace_ids(self) -> frozenset[str]:
        """The fast-path pilot set less the overlap list: the workspaces async
        admission leaves out whatever its own pilot set says (section 4.13 of
        fast-admission-and-batched-settlement.md), under the explicit list.
        The pilot's set, not its switch, so turning the fast path off never
        changes async admission. All mode with an empty async pilot set
        (section 9.1 of fast-admission-widening.md) leaves out the reserved
        list alone. All mode with a pilot set has no such finite set (it is
        every workspace but the exclude list's): read
        async_settle_fastpath_excludes per workspace instead."""
        if self.fastpath_pilot_all:
            if self._async_settle_pilot_workspace_ids:
                raise ValueError("all mode has no finite fast-path excluded set; use async_settle_fastpath_excludes")
            return self._async_settle_fastpath_reserved_workspace_ids
        return self._fastpath_pilot_workspace_ids - self._async_settle_fastpath_overlap_workspace_ids

    def async_settle_fastpath_excludes(self, workspace_id: str) -> bool:
        """Whether async admission leaves the workspace out for the fast
        path's sake (fast-admission-widening.md section 9): the pilot's
        policy covers it (fastpath_covers) and the overlap list does not name
        it. Coverage, not the switch, so the enabler turning a workspace on
        or off never moves async admission.

        All mode with an empty async pilot set (section 9.1) is the one
        exception: every workspace is covered, so the workspaces left out are
        the reserved list's and nothing else, and the rule moves to the
        request (async_settle_admits_request). Still never the switch."""
        if workspace_id in self._async_settle_fastpath_overlap_workspace_ids:
            return False
        if self.fastpath_pilot_all and not self._async_settle_pilot_workspace_ids:
            return workspace_id in self._async_settle_fastpath_reserved_workspace_ids
        return self.fastpath_covers(workspace_id)

    def async_settle_pilot_allows(self, workspace_id: str) -> bool:
        """Whether async admission covers the workspace (with admission on):
        not a fast-path workspace outside the overlap list
        (async_settle_fastpath_excludes), and the pilot set empty (every
        workspace) or naming it. Every admission decision reads this, and the
        edge policy publishes both halves
        (edge_policy_publisher.admission_workspaces), so the edge's
        AsyncSettle.Admits agrees per workspace."""
        if self.async_settle_fastpath_excludes(workspace_id):
            return False
        return not self._async_settle_pilot_workspace_ids or workspace_id in self._async_settle_pilot_workspace_ids

    def async_settle_admits_request(self, workspace_id: str, *, leased: bool) -> bool:
        """Whether async admission covers this request (with admission on):
        its workspace is covered (async_settle_pilot_allows), and the pilot
        did not lease it (the authorization's fastpath_envelope), unless the
        workspace is on the overlap list. "Async settle takes no request the
        fast path takes", said of the request itself: a leased authorization
        settles through its lease, synchronously, and gets the admission-off
        answer. With a named pilot set or the explicit list this adds
        nothing, since a leased workspace outside the overlap list is already
        left out; with every workspace admitted (section 9.1 of
        fast-admission-widening.md) it is what keeps the two paths apart.
        Python's own authorize answer reads it at the ticket's issue
        (async_settle.snapshot_projection). The edge ticket route
        (async_settle.edge_ticket) does not: every id the edge asks it to
        sign is one the edge minted for its own leased commit, the edge releases the ticket
        only once that leased row is durable, and the route's rule is
        fastpath_edge_async_ticket_allows. The settle's acceptance has only
        the ticket's claims and checks the workspace, and a ticketed leased
        authorization (the overlap list's, or one the edge got a ticket for)
        finishes through its lease in the drain. A marked one does not wait for
        it: with fastpath_marked_settles the acceptance reads the authorization
        and asks the lease itself, and a settle that won leaves no intent."""
        if leased and workspace_id not in self._async_settle_fastpath_overlap_workspace_ids:
            return False
        return self.async_settle_pilot_allows(workspace_id)

    @model_validator(mode="after")
    def parse_accept_regions(self) -> Settings:
        regions = frozenset(part.strip() for part in self.async_settle_accept_regions.split(",") if part.strip())
        if any(re.fullmatch(r"[a-z0-9\-]{1,32}", value) is None for value in regions):
            raise ValueError("invalid async settle accept region set")
        self._async_settle_accept_region_ids = regions
        return self

    @property
    def async_settle_accept_region_ids(self) -> frozenset[str]:
        return self._async_settle_accept_region_ids

    def async_settle_accept_region_allowed(self) -> bool:
        # Like the shadow region gate: require the explicit serving pin, so the
        # primary_region fallback cannot opt an unpinned boot in.
        return not self._async_settle_accept_region_ids or (
            bool(self.serving_region) and self.effective_serving_region in self._async_settle_accept_region_ids)

    @property
    def async_settle_admission_enabled(self) -> bool:
        """Fail closed even when callers mutate settings without validation."""
        return self.async_settle_enabled and self.async_settle_protection

    @model_validator(mode="after")
    def async_settle_requires_protection(self) -> Settings:
        if self.async_settle_enabled and not self.async_settle_protection:
            raise ValueError("TR_ASYNC_SETTLE_ENABLED requires TR_ASYNC_SETTLE_PROTECTION")
        return self

    @model_validator(mode="after")
    def parse_fastpath_edge_settles(self) -> Settings:
        workspaces = frozenset(part.strip() for part in self.fastpath_edge_settle_workspaces.split(",") if part.strip())
        if len(workspaces) > 32 or any(re.fullmatch(r"[A-Za-z0-9_./:@+\-]{1,64}", value) is None for value in workspaces):
            raise ValueError("invalid fast path edge settle workspace set")
        if workspaces or self.fastpath_edge_settle_percent:
            if not self.fastpath_edge_settles:
                raise ValueError("fast path edge settle answers require fastpath_edge_settles")
        if self.fastpath_edge_settles:
            if not self.fastpath_marked_settles:
                raise ValueError("fast path edge settles require fastpath_marked_settles")
            if not self.async_settle_admission_enabled:
                raise ValueError("fast path edge settles require async_settle_admission_enabled")
            # The policy caps fastpath_edge_settles.keys at 4, so refuse more
            # distinct ticket keys at startup rather than at policy publish.
            kids = set(self._async_settle_ticket_public_keys)
            if self.async_settle_ticket_kid:
                kids.add(self.async_settle_ticket_kid)
            if len(kids) > 4:
                raise ValueError(
                    "TR_FASTPATH_EDGE_SETTLES allows at most 4 ticket keys "
                    "(TR_ASYNC_SETTLE_TICKET_KID and TR_ASYNC_SETTLE_TICKET_PUBLIC_KEYS)"
                )
            # EdgeSettles.epoch is a signed 64-bit positive integer (edge_policy.py),
            # so refuse an epoch past 2**63 - 1 at startup rather than at policy publish.
            if self.async_settle_authority_epoch > (1 << 63) - 1:
                raise ValueError(
                    "TR_FASTPATH_EDGE_SETTLES requires TR_ASYNC_SETTLE_AUTHORITY_EPOCH "
                    f"to be at most {(1 << 63) - 1}"
                )
        if not all(self.fastpath_covers(value) for value in workspaces):
            raise ValueError("a fast path edge settle workspace is one the pilot covers")
        if workspaces.intersection(self._async_settle_shadow_workspace_ids):
            raise ValueError("a fast path edge settle workspace is not one async settle shadows")
        if workspaces or self.fastpath_edge_settle_percent:
            if any(
                self.fastpath_covers(value)
                for value in self._fastpath_pilot_exclude_ids.union(self.client_events_synthetic_workspace_ids)
            ):
                raise ValueError("with edge settles answered, the fast path covers no probe's workspace and none it excludes")
        self._fastpath_edge_settle_workspace_ids = workspaces
        return self

    @property
    def fastpath_edge_settle_workspace_ids(self) -> frozenset[str]:
        return self._fastpath_edge_settle_workspace_ids

    def fastpath_answers_settles_of(self, workspace_id: str) -> bool:
        """Whether the edge answers the workspace's settles itself
        (services/fastpath_shares), as the edge's EdgePolicy.AnswersSettles. None
        are while the router is read-only (services/edge_policy_publisher)."""
        if not self.fastpath_edge_settles or self.read_only:
            return False
        from trusted_router.services.fastpath_shares import answers_settles_of

        return answers_settles_of(
            workspace_id, workspaces=self._fastpath_edge_settle_workspace_ids,
            percent=self.fastpath_edge_settle_percent,
        )

    @model_validator(mode="after")
    def parse_fastpath_edge_heartbeats(self) -> Settings:
        workspaces = frozenset(
            part.strip() for part in self.fastpath_edge_heartbeat_workspaces.split(",") if part.strip()
        )
        if len(workspaces) > 32 or any(re.fullmatch(r"[A-Za-z0-9_./:@+\-]{1,64}", value) is None for value in workspaces):
            raise ValueError("invalid fast path edge heartbeat workspace set")
        if workspaces or self.fastpath_edge_heartbeat_percent:
            if not self.fastpath_edge_heartbeats:
                raise ValueError("fast path edge heartbeat answers require fastpath_edge_heartbeats")
        if self.fastpath_edge_heartbeats:
            if not self.fastpath_marked_heartbeats:
                raise ValueError("fast path edge heartbeats require fastpath_marked_heartbeats")
        if not all(self.fastpath_covers(value) for value in workspaces):
            raise ValueError("a fast path edge heartbeat workspace is one the pilot covers")
        if workspaces.intersection(self._async_settle_shadow_workspace_ids):
            raise ValueError("a fast path edge heartbeat workspace is not one async settle shadows")
        if workspaces or self.fastpath_edge_heartbeat_percent:
            if any(
                self.fastpath_covers(value)
                for value in self._fastpath_pilot_exclude_ids.union(self.client_events_synthetic_workspace_ids)
            ):
                raise ValueError(
                    "with edge heartbeats answered, the fast path covers no probe's workspace and none it excludes"
                )
        self._fastpath_edge_heartbeat_workspace_ids = workspaces
        return self

    @property
    def fastpath_edge_heartbeat_workspace_ids(self) -> frozenset[str]:
        return self._fastpath_edge_heartbeat_workspace_ids

    def fastpath_answers_heartbeats_of(self, workspace_id: str) -> bool:
        """Whether the edge answers the workspace's second-marked heartbeats
        itself (services/fastpath_shares), as the edge's
        EdgePolicy.AnswersHeartbeats, going by what is configured: the
        publisher withholds the answers while the router is read-only, rate
        limits are on, or the body limits are not the edge's
        (services/edge_policy)."""
        if not self.fastpath_edge_heartbeats:
            return False
        from trusted_router.services.fastpath_shares import answers_heartbeats_of

        return answers_heartbeats_of(
            workspace_id, workspaces=self._fastpath_edge_heartbeat_workspace_ids,
            percent=self.fastpath_edge_heartbeat_percent,
        )

    @model_validator(mode="after")
    def record_reads_require_clickhouse(self) -> Settings:
        if self.record_read_backend not in {"postgres", "clickhouse"}:
            raise ValueError("TR_RECORD_READ_BACKEND must be 'postgres' or 'clickhouse'")
        if self.record_read_backend == "clickhouse" and not (
            self.operational_analytics_clickhouse_url.strip()
            and self.operational_analytics_clickhouse_password
        ):
            # Without either, the store has no reader and every record read
            # fails; refuse the plane at startup instead.
            raise ValueError(
                "TR_RECORD_READ_BACKEND=clickhouse requires TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_URL "
                "and TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_PASSWORD"
            )
        return self

    @model_validator(mode="after")
    def validate_auction_settings(self) -> Settings:
        validate_auction_database_schema(self.auction_database_schema)
        parse_auction_grades(self.auction_grades)
        parse_auction_overload_statuses(self.auction_overload_statuses)
        parse_auction_allowed_workspaces(self.auction_allowed_workspaces)
        has_ca_pem = False
        if self.auction_database_ca_pem is not None and self.auction_database_ca_pem.strip():
            self.auction_database_ca_pem = validate_auction_ca_pem(self.auction_database_ca_pem)
            has_ca_pem = True
        dsn = (self.auction_database_url or "").strip()
        if self.auction_enabled and not dsn:
            raise ValueError("TR_AUCTION_ENABLED requires TR_AUCTION_DATABASE_URL")
        if dsn:
            import psycopg
            from psycopg.conninfo import conninfo_to_dict

            parse_failed = False
            params: dict[str, Any] = {}
            try:
                params = conninfo_to_dict(dsn)
            except (psycopg.ProgrammingError, UnicodeError):
                parse_failed = True
            if parse_failed:
                raise ValueError(
                    "TR_AUCTION_DATABASE_URL must be a valid libpq connection string or URI"
                )
            if self.auction_database_auth == "gcp-iam" and "password" in params:
                raise ValueError(
                    "TR_AUCTION_DATABASE_URL must not include a static password when "
                    "TR_AUCTION_DATABASE_AUTH=gcp-iam"
                )
            dsn_sslrootcert = str(params.get("sslrootcert") or "").strip()
            sslmode = str(params.get("sslmode") or "")
            if dsn_sslrootcert == "system" and sslmode != "verify-full":
                raise ValueError(
                    "TR_AUCTION_DATABASE_URL sslrootcert=system requires sslmode=verify-full"
                )
            if dsn_sslrootcert and has_ca_pem:
                raise ValueError(
                    "TR_AUCTION_DATABASE_URL sslrootcert and TR_AUCTION_DATABASE_CA_PEM "
                    "must not both be set"
                )
            if self.environment.lower() not in {"local", "test"}:
                if sslmode not in {"verify-ca", "verify-full"}:
                    raise ValueError(
                        "TR_AUCTION_DATABASE_URL must set sslmode=verify-ca or "
                        "sslmode=verify-full outside local/test so the server certificate "
                        "is authenticated, not only the channel encrypted"
                    )
                if not dsn_sslrootcert and not has_ca_pem:
                    raise ValueError(
                        "outside local/test, TR_AUCTION_DATABASE_URL requires a server "
                        "certificate authority via sslrootcert or TR_AUCTION_DATABASE_CA_PEM"
                    )
                if not auction_dsn_destinations_are_tcp(params):
                    raise ValueError(
                        "outside local/test, TR_AUCTION_DATABASE_URL must name a TCP host "
                        "for every destination: libpq ignores sslmode on a Unix socket, "
                        "and a connection string with no host uses one"
                    )
        return self

    @model_validator(mode="after")
    def production_is_fail_closed(self) -> Settings:
        if 60 % self.async_settle_shadow_probe_cadence_minutes:
            raise ValueError("TR_ASYNC_SETTLE_SHADOW_PROBE_CADENCE_MINUTES must divide 60")
        validate_shadow_probe_key(self, self.async_settle_shadow_probe_api_key)
        environment = self.environment.lower()
        surface = self.service_surface
        if self.gift_card_secret and not re.fullmatch(
            r"[0-9a-f]{64}(?:,[0-9a-f]{64})*", self.gift_card_secret
        ):
            raise ValueError("TR_GIFT_CARD_SECRET requires comma-separated 32-byte hex keys")
        if self.gift_card_sales_enabled and surface in {"combined", "control"}:
            if not self.gift_card_secret or not self.stripe_secret_key:
                raise ValueError("Gift sales require TR_GIFT_CARD_SECRET and TR_STRIPE_SECRET_KEY")
            if environment not in {"test", "local"} and (
                self.storage_backend != "spanner-clickhouse" or not self.stripe_webhook_secret
            ):
                raise ValueError("Gift sales require the issuing Spanner ledger and Stripe webhooks")
            if environment in {"test", "local"} and not self.stripe_secret_key.startswith(("sk_test_", "rk_test_")):
                raise ValueError("Local gift sales require a Stripe test key")
        public_probe_types = {
            value.strip() for value in self.synthetic_status_probe_types.split(",") if value.strip()
        }
        if public_probe_types - {
            "gateway_authorize",
            "gateway_settle",
            "gateway_authorize_settle",
            "provider_fallback",
            "openai_sdk_pong",
            "responses_pong",
            "confidential_alias_pong",
            "trusted_alias_pong",
        }:
            raise ValueError(
                "TR_SYNTHETIC_STATUS_PROBE_TYPES contains an unknown transaction probe"
            )
        self.synthetic_status_probe_types = ",".join(sorted(public_probe_types))
        if self.attribution_cookie_key and self.attribution_cookie_secret:
            raise ValueError(
                "TR_ATTRIBUTION_COOKIE_KEY and TR_ATTRIBUTION_COOKIE_SECRET must not both be set"
            )
        attribution_cookie_key_bytes: bytes | None = None
        if self.attribution_cookie_key:
            try:
                attribution_cookie_key_bytes = base64.b64decode(
                    self.attribution_cookie_key,
                    validate=True,
                )
            except (binascii.Error, ValueError) as exc:
                raise ValueError("TR_ATTRIBUTION_COOKIE_KEY must be valid base64") from exc
            if len(attribution_cookie_key_bytes) != 32:
                raise ValueError("TR_ATTRIBUTION_COOKIE_KEY must decode to exactly 32 bytes")
        deployed_combined_bridge = (
            surface == "combined"
            and environment not in {"local", "test"}
            and self.allow_deployed_combined_surface
        )
        if self.allow_deployed_combined_surface and surface != "combined":
            raise ValueError(
                "TR_ALLOW_DEPLOYED_COMBINED_SURFACE may only be set with "
                "TR_SERVICE_SURFACE=combined"
            )
        if (
            surface == "combined"
            and environment not in {"local", "test"}
            and not deployed_combined_bridge
        ):
            raise ValueError(
                "TR_SERVICE_SURFACE=combined is restricted to local/test unless the "
                "temporary TR_ALLOW_DEPLOYED_COMBINED_SURFACE=true migration bridge "
                "is explicitly enabled"
            )
        ingress_edge = self.rate_limit_client_ip_mode == "ingress_edge_header"
        if ingress_edge and not (
            deployed_combined_bridge and environment == "production" and self.rate_limit_enabled
        ):
            raise ValueError(
                "TR_RATE_LIMIT_CLIENT_IP_MODE=ingress_edge_header requires the production "
                "combined bridge with its ingress limiter enabled"
            )
        if deployed_combined_bridge and self.rate_limit_enabled and not ingress_edge:
            raise ValueError(
                "the temporary deployed combined bridge requires "
                "TR_RATE_LIMIT_ENABLED=false unless the ingress_edge_header contract "
                "is verified"
            )
        if self.synthetic_control_plane_base_url:
            parsed_control_plane = urlsplit(self.synthetic_control_plane_base_url)
            if (
                parsed_control_plane.scheme != "https"
                or not parsed_control_plane.hostname
                or parsed_control_plane.username is not None
                or parsed_control_plane.password is not None
                or parsed_control_plane.path not in {"", "/"}
                or parsed_control_plane.query
                or parsed_control_plane.fragment
            ):
                raise ValueError(
                    "TR_SYNTHETIC_CONTROL_PLANE_BASE_URL must be an exact HTTPS origin"
                )
        if self.max_request_body_bytes <= 0:
            raise ValueError("TR_MAX_REQUEST_BODY_BYTES must be positive")
        if self.synthetic_run_deadline_seconds <= 0:
            raise ValueError("TR_SYNTHETIC_RUN_DEADLINE_SECONDS must be positive")
        if self.synthetic_remediator_deadline_seconds <= 0:
            raise ValueError("TR_SYNTHETIC_REMEDIATOR_DEADLINE_SECONDS must be positive")
        if self.synthetic_remediator_read_timeout_seconds <= 0:
            raise ValueError("TR_SYNTHETIC_REMEDIATOR_READ_TIMEOUT_SECONDS must be positive")
        if self.max_in_flight_request_body_bytes < self.max_request_body_bytes:
            raise ValueError(
                "TR_MAX_IN_FLIGHT_REQUEST_BODY_BYTES must be at least TR_MAX_REQUEST_BODY_BYTES"
            )
        if self.max_concurrent_request_bodies <= 0:
            raise ValueError("TR_MAX_CONCURRENT_REQUEST_BODIES must be positive")
        if not 0 < self.request_body_read_timeout_seconds <= 300:
            raise ValueError("TR_REQUEST_BODY_READ_TIMEOUT_SECONDS must be between 0 and 300")
        if self.rate_limit_window_seconds <= 0:
            raise ValueError("TR_RATE_LIMIT_WINDOW_SECONDS must be positive")
        for name, value in (
            ("TR_RATE_LIMIT_IP_PER_WINDOW", self.rate_limit_ip_per_window),
            ("TR_RATE_LIMIT_KEY_PER_WINDOW", self.rate_limit_key_per_window),
            ("TR_RATE_LIMIT_INTERNAL_PER_WINDOW", self.rate_limit_internal_per_window),
            (
                "TR_RATE_LIMIT_STATUS_DOCUMENT_PER_WINDOW",
                self.rate_limit_status_document_per_window,
            ),
            (
                "TR_GATEWAY_AUTHORIZE_MAX_IN_FLIGHT_PER_KEY",
                self.gateway_authorize_max_in_flight_per_key,
            ),
            ("TR_SETTLE_PER_KEY_INFLIGHT_LIMIT", self.settle_per_key_inflight_limit),
        ):
            if value <= 0:
                raise ValueError(f"{name} must be positive")
        if self.rate_limit_client_ip_mode not in {"untrusted", "edge_header", "ingress_edge_header"}:
            raise ValueError("invalid TR_RATE_LIMIT_CLIENT_IP_MODE")
        if self.signup_trial_credit_microdollars < 0:
            raise ValueError("TR_SIGNUP_TRIAL_CREDIT_MICRODOLLARS cannot be negative")
        if self.stripe_paypal_fee_multiplier_basis_points < 10_000:
            raise ValueError("TR_STRIPE_PAYPAL_FEE_MULTIPLIER_BASIS_POINTS must be at least 10000")
        if self.paypal_topup_guard_mode not in {"off", "log", "enforce"}:
            raise ValueError("TR_PAYPAL_TOPUP_GUARD_MODE must be 'off', 'log' or 'enforce'")
        for name, value in (
            ("TR_PAYPAL_NEW_WORKSPACE_MAX_TOPUP_CENTS", self.paypal_new_workspace_max_topup_cents),
            ("TR_PAYPAL_NEW_WORKSPACE_DAILY_CAPTURES", self.paypal_new_workspace_daily_captures),
            ("TR_PAYPAL_NEW_OWNER_DAILY_CAPTURES", self.paypal_new_owner_daily_captures),
        ):
            if value <= 0:
                raise ValueError(f"{name} must be positive")
        if (
            self.paypal_established_min_owner_age_days < 0
            or self.paypal_established_min_lifetime_topup_cents < 0
        ):
            raise ValueError("TR_PAYPAL_ESTABLISHED_* thresholds cannot be negative")
        for name, value in (
            ("TR_STRIPE_CARD_FEE_BASIS_POINTS", self.stripe_card_fee_basis_points),
            (
                "TR_STRIPE_STABLECOIN_FEE_BASIS_POINTS",
                self.stripe_stablecoin_fee_basis_points,
            ),
            ("TR_STRIPE_ACH_FEE_BASIS_POINTS", self.stripe_ach_fee_basis_points),
        ):
            if not 0 <= value < 10_000:
                raise ValueError(f"{name} must be between 0 and 9999")
        for name, value in (
            ("TR_STRIPE_CARD_FEE_FIXED_CENTS", self.stripe_card_fee_fixed_cents),
            (
                "TR_CHECKOUT_CARD_FEE_MINIMUM_CENTS",
                self.checkout_card_fee_minimum_cents,
            ),
            (
                "TR_STRIPE_STABLECOIN_FEE_FIXED_CENTS",
                self.stripe_stablecoin_fee_fixed_cents,
            ),
            ("TR_STRIPE_ACH_FEE_FIXED_CENTS", self.stripe_ach_fee_fixed_cents),
            ("TR_STRIPE_ACH_FEE_MAX_CENTS", self.stripe_ach_fee_max_cents),
        ):
            if value < 0:
                raise ValueError(f"{name} cannot be negative")
        if self.storage_backend not in {"memory", "postgres", "spanner-clickhouse"}:
            raise ValueError(
                "TR_STORAGE_BACKEND must be memory, postgres, or spanner-clickhouse"
            )
        if self.request_record_write_mode not in {"legacy", "typed"}:
            raise ValueError("TR_REQUEST_RECORD_WRITE_MODE must be 'legacy' or 'typed'")
        if not self.trust_qualifying_provider_set:
            raise ValueError("TR_TRUST_QUALIFYING_PROVIDERS must not be empty")
        if not self.trust_qualifying_provider_set <= {"stripe", "paypal", "adyen", "x402"}:
            raise ValueError("TR_TRUST_QUALIFYING_PROVIDERS contains an unsupported provider")
        if self.trust_tier3_min_days < 0:
            raise ValueError("TR_TRUST_TIER3_MIN_DAYS must not be negative")
        if self.trust_tier3_min_paid_microdollars <= 0:
            raise ValueError("TR_TRUST_TIER3_MIN_PAID_MICRODOLLARS must be positive")
        if self.max_workspaces_per_owner <= 0:
            raise ValueError("TR_MAX_WORKSPACES_PER_OWNER must be positive")
        if (
            self.max_workspaces_per_owner * 64 * TRUST_REPLICATED_COLUMN_COUNT
            > TRUST_OWNER_MUTATION_BUDGET
        ):
            raise ValueError(
                "TR_MAX_WORKSPACES_PER_OWNER × TR_CREDIT_SHARDS_MAX × 7 "
                "must not exceed the pinned 20000-mutation trust budget"
            )
        if self.operator_token and not self.operator_identities.strip():
            raise ValueError(
                "TR_OPERATOR_IDENTITIES must be set when TR_OPERATOR_TOKEN is set"
            )
        if self.trust_reconcile_interval_seconds <= 0:
            raise ValueError("TR_TRUST_RECONCILE_INTERVAL_SECONDS must be positive")
        # The scope pins 15 minutes for Stripe/x402 and three hours for PayPal.
        # Adyen's report source has no additional provider-side delay here.
        consistency_delays = {
            "stripe": 900,
            "x402": 900,
            "paypal": 10_800,
            "adyen": 0,
        }
        enabled_consistency_delay = max(
            consistency_delays[provider]
            for provider in self.trust_qualifying_provider_set
        )
        minimum_reconcile_age = (
            enabled_consistency_delay + 2 * self.trust_reconcile_interval_seconds
        )
        if self.trust_reconcile_max_age_seconds < minimum_reconcile_age:
            raise ValueError(
                "TR_TRUST_RECONCILE_MAX_AGE_SECONDS must cover the provider "
                f"consistency delay plus two reconciliation cadences: "
                f"enabled={','.join(sorted(self.trust_qualifying_provider_set))}, "
                f"delay={enabled_consistency_delay}, minimum={minimum_reconcile_age}; "
                "the default 3600 is invalid when PayPal is enabled"
            )
        configured_spend_digests = self.spend_lease_accepted_gcp_image_digests.split(",")
        for digest in configured_spend_digests:
            digest = digest.strip()
            if digest and not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
                raise ValueError(
                    "TR_SPEND_LEASE_ACCEPTED_GCP_IMAGE_DIGESTS entries must be sha256 digests"
                )
        if self.stage_d_policy_refresh_seconds <= 0:
            raise ValueError("TR_STAGE_D_POLICY_REFRESH_SECONDS must be positive")
        if not self.stage_d_policy_cert_identity.strip():
            raise ValueError("TR_STAGE_D_POLICY_CERT_IDENTITY must not be empty")
        if not self.stage_d_policy_oidc_issuer.strip():
            raise ValueError("TR_STAGE_D_POLICY_OIDC_ISSUER must not be empty")
        # Parse for effect: a malformed entry must fail the process at
        # construction, not degrade into "no extra targets" that nobody
        # notices until a dead enclave goes unreported.
        parse_gateway_region_targets(self.synthetic_gateway_region_targets)
        # Same rule for the settlement token map: a malformed entry must not
        # degrade into "that peer silently cannot settle".
        settlement_tokens = parse_settlement_inbound_tokens(
            self.federation_settlement_inbound_tokens
        )
        if self.operator_token or self.managed_key_funding_token:
            for field_name in sorted(operator_credential_setting_names(type(self))):
                raw_value = getattr(self, field_name)
                values: tuple[str, ...]
                if field_name == "federation_settlement_inbound_tokens":
                    values = tuple(settlement_tokens)
                elif isinstance(raw_value, str):
                    values = (raw_value,) if raw_value else ()
                else:
                    values = ()
                if self.operator_token and any(value and hmac.compare_digest(self.operator_token, value) for value in values):
                    raise ValueError(
                        "TR_OPERATOR_TOKEN must differ from "
                        f"TR_{field_name.upper()}"
                    )
                if (
                    self.managed_key_funding_token and field_name != "managed_key_funding_token"
                    and any(value and hmac.compare_digest(self.managed_key_funding_token, value) for value in values)
                ):
                    raise ValueError(f"TR_MANAGED_KEY_FUNDING_TOKEN must differ from TR_{field_name.upper()}")
        if self.federation_settlement_home_token and not self.federation_home_base_url:
            raise ValueError(
                "TR_FEDERATION_SETTLEMENT_HOME_TOKEN is set but "
                "TR_FEDERATION_HOME_BASE_URL is not; the forwarder would have "
                "a token and nowhere to present it"
            )
        # ENFORCED credential separation, not just documented. The whole token
        # doctrine (routes/internal/federation.py docstring) is that no single
        # secret grants both directory reads and money movement — but a config
        # that reuses the resolve-key token as a settlement-map value would
        # quietly hand every peer holding the directory secret the power to
        # debit arbitrary workspaces up to the clamp. Reuse fails startup.
        if settlement_tokens:
            other_credentials: dict[str, str] = {
                cred_name: cred_value
                for cred_name, cred_value in (
                    ("TR_FEDERATION_PEER_TOKEN", self.federation_peer_token),
                    ("TR_FEDERATION_HOME_TOKEN", self.federation_home_token),
                    ("TR_FEDERATION_CREDIT_INBOUND_TOKEN", self.federation_credit_inbound_token),
                    ("TR_FEDERATION_CREDIT_PEER_TOKEN", self.federation_credit_peer_token),
                    ("TR_FEDERATION_SETTLEMENT_HOME_TOKEN", self.federation_settlement_home_token),
                    ("TR_INTERNAL_GATEWAY_TOKEN", self.internal_gateway_token or ""),
                )
                if cred_value
            }
            for token in settlement_tokens:
                for cred_name, cred_value in other_credentials.items():
                    if token == cred_value:
                        raise ValueError(
                            "TR_FEDERATION_SETTLEMENT_INBOUND_TOKENS reuses the value "
                            f"of {cred_name}; a settlement token must be a dedicated "
                            "secret — reuse would let a directory or gateway "
                            "credential debit workspaces"
                        )
        if not 1 <= self.google_data_manager_batch_size <= 2_000:
            raise ValueError("TR_GOOGLE_DATA_MANAGER_BATCH_SIZE must be between 1 and 2000")
        if self.google_data_manager_lease_seconds < 30:
            raise ValueError("TR_GOOGLE_DATA_MANAGER_LEASE_SECONDS must be at least 30")
        if not 1 <= self.google_data_manager_max_attempts <= 20:
            raise ValueError("TR_GOOGLE_DATA_MANAGER_MAX_ATTEMPTS must be between 1 and 20")
        if not 1.0 <= self.google_data_manager_timeout_seconds <= 120.0:
            raise ValueError("TR_GOOGLE_DATA_MANAGER_TIMEOUT_SECONDS must be between 1 and 120")
        if not 1 <= self.google_data_manager_repair_lookback_days <= 90:
            raise ValueError("TR_GOOGLE_DATA_MANAGER_REPAIR_LOOKBACK_DAYS must be between 1 and 90")
        if not 1 <= self.google_data_manager_status_poll_attempts <= 30:
            raise ValueError("TR_GOOGLE_DATA_MANAGER_STATUS_POLL_ATTEMPTS must be between 1 and 30")
        if not 0.1 <= self.google_data_manager_status_poll_seconds <= 30.0:
            raise ValueError(
                "TR_GOOGLE_DATA_MANAGER_STATUS_POLL_SECONDS must be between 0.1 and 30"
            )
        if self.google_data_manager_enabled:
            if environment not in {"local", "test"}:
                raise ValueError(
                    "TR_GOOGLE_DATA_MANAGER_ENABLED is forbidden outside local/test; "
                    "TrustedRouter's no-sharing policy disables outbound advertising uploads"
                )
            missing_google_data_manager = [
                name
                for name, value in (
                    ("TR_GOOGLE_DATA_MANAGER_ACCOUNT_ID", self.google_data_manager_account_id),
                    (
                        "TR_GOOGLE_DATA_MANAGER_SIGNUP_ACTION_ID",
                        self.google_data_manager_signup_action_id,
                    ),
                    (
                        "TR_GOOGLE_DATA_MANAGER_ACTIVATED_ACTION_ID",
                        self.google_data_manager_activated_action_id,
                    ),
                    (
                        "TR_GOOGLE_DATA_MANAGER_PURCHASE_ACTION_ID",
                        self.google_data_manager_purchase_action_id,
                    ),
                )
                if not value
            ]
            if environment not in {"local", "test"} and not self.google_data_manager_kms_key_name:
                missing_google_data_manager.append("TR_GOOGLE_DATA_MANAGER_KMS_KEY_NAME")
            if missing_google_data_manager:
                raise ValueError(
                    "Google Data Manager is enabled but missing "
                    + ", ".join(missing_google_data_manager)
                )
        if self.x402_allow_mock_payments and environment not in {"local", "test"}:
            raise ValueError("TR_X402_ALLOW_MOCK_PAYMENTS is only allowed in local/test")
        if self.identity_session_stale_after_days <= 0:
            raise ValueError("TR_IDENTITY_SESSION_STALE_AFTER_DAYS must be positive")
        if self.veriff_enabled and environment not in {"local", "test"}:
            missing_veriff = [
                name
                for name, value in (
                    ("TR_VERIFF_API_KEY", self.veriff_api_key),
                    ("TR_VERIFF_SHARED_SECRET_KEY", self.veriff_shared_secret_key),
                )
                if not value
            ]
            if missing_veriff:
                raise ValueError("TR_VERIFF_ENABLED requires " + ", ".join(missing_veriff))
        if self.routable_enabled:
            missing_routable = [
                name
                for name, value in (
                    ("TR_ROUTABLE_API_TOKEN", self.routable_api_token),
                    ("TR_ROUTABLE_WEBHOOK_SECRET", self.routable_webhook_secret),
                    ("TR_ROUTABLE_COMPANY_ID", self.routable_company_id),
                    ("TR_ROUTABLE_TEAM_MEMBER_ID", self.routable_team_member_id),
                    (
                        "TR_ROUTABLE_WITHDRAW_FROM_ACCOUNT_ID",
                        self.routable_withdraw_from_account_id,
                    ),
                )
                if not value
            ]
            if missing_routable:
                raise ValueError(
                    "TR_ROUTABLE_ENABLED requires " + ", ".join(missing_routable)
                )
        if not self.routable_api_base_url.startswith("https://"):
            raise ValueError("TR_ROUTABLE_API_BASE_URL must use https")
        if self.adyen_environment not in {"test", "live"}:
            raise ValueError("TR_ADYEN_ENVIRONMENT must be test or live")
        if not 0 <= self.adyen_card_fee_basis_points < 10_000:
            raise ValueError("TR_ADYEN_CARD_FEE_BASIS_POINTS must be between 0 and 9999")
        if self.adyen_card_fee_fixed_cents < 0:
            raise ValueError("TR_ADYEN_CARD_FEE_FIXED_CENTS cannot be negative")
        if not 1 <= self.adyen_checkout_api_version <= 999:
            raise ValueError("TR_ADYEN_CHECKOUT_API_VERSION must be between 1 and 999")
        if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", self.adyen_web_version):
            raise ValueError("TR_ADYEN_WEB_VERSION must be an exact semantic version")
        if self.adyen_hmac_key:
            try:
                adyen_hmac_bytes = bytes.fromhex(self.adyen_hmac_key)
            except ValueError as exc:
                raise ValueError("TR_ADYEN_HMAC_KEY must be a hexadecimal key") from exc
            if len(adyen_hmac_bytes) != 32:
                raise ValueError("TR_ADYEN_HMAC_KEY must be exactly 32 bytes")
        if self.adyen_reference_key and len(self.adyen_reference_key.encode("utf-8")) < 32:
            raise ValueError("TR_ADYEN_REFERENCE_KEY must be at least 32 bytes")
        if self.adyen_enabled:
            missing_adyen = [
                name
                for name, value in (
                    ("TR_ADYEN_API_KEY", self.adyen_api_key),
                    ("TR_ADYEN_CLIENT_KEY", self.adyen_client_key),
                    ("TR_ADYEN_HMAC_KEY", self.adyen_hmac_key),
                    ("TR_ADYEN_REFERENCE_KEY", self.adyen_reference_key),
                    ("TR_ADYEN_MERCHANT_ACCOUNT", self.adyen_merchant_account),
                )
                if not value
            ]
            if self.adyen_environment == "live" and not self.adyen_live_endpoint_prefix:
                missing_adyen.append("TR_ADYEN_LIVE_ENDPOINT_PREFIX")
            if missing_adyen:
                raise ValueError("TR_ADYEN_ENABLED requires " + ", ".join(missing_adyen))
        if (
            self.x402_enabled
            and environment not in {"local", "test"}
            and (not self.stripe_secret_key or not self.stripe_webhook_secret)
        ):
            raise ValueError(
                "TR_X402_ENABLED requires TR_STRIPE_SECRET_KEY and "
                "TR_STRIPE_WEBHOOK_SECRET outside local/test"
            )
        if environment in {"local", "test"}:
            return self
        production = environment == "production"
        missing = []
        # Every deployed control plane (production, and the canary planes on
        # AWS and Azure) serves /trust and mirrors the three plane-owned release
        # records, so each gets the canonical record URLs unless it names others.
        for field, default in (
            ("trust_gcp_release_url", "https://trust.trustedrouter.com/trust/gcp-release.json"),
            ("trust_aws_release_url", "https://trust.trustedrouter.com/trust/aws-release.json"),
            ("trust_azure_release_url", "https://trust.trustedrouter.com/trust/azure-release.json"),
        ):
            if not getattr(self, field):
                setattr(self, field, default)
            elif not getattr(self, field).startswith("https://"):
                missing.append(f"TR_{field.upper()}=https://...")
        if environment != "worker" and surface in {"control", "public"}:
            if not self.attribution_cookie_key and not self.attribution_cookie_secret:
                missing.append("TR_ATTRIBUTION_COOKIE_KEY or TR_ATTRIBUTION_COOKIE_SECRET")
            elif (
                self.attribution_cookie_secret
                and len(self.attribution_cookie_secret.encode("utf-8")) < 32
            ):
                missing.append("TR_ATTRIBUTION_COOKIE_SECRET (at least 32 bytes)")
        if environment != "worker" and surface == "public":
            if self.google_oauth_login_available is None:
                missing.append("TR_GOOGLE_OAUTH_LOGIN_AVAILABLE")
            if self.github_oauth_login_available is None:
                missing.append("TR_GITHUB_OAUTH_LOGIN_AVAILABLE")
        if environment != "worker" and surface == "control":
            for provider, advertised, configured in (
                (
                    "GOOGLE",
                    self.google_oauth_login_available,
                    self.google_oauth_credentials_configured,
                ),
                (
                    "GITHUB",
                    self.github_oauth_login_available,
                    self.github_oauth_credentials_configured,
                ),
            ):
                if advertised is not None and advertised != configured:
                    missing.append(
                        f"TR_{provider}_OAUTH_LOGIN_AVAILABLE must match the control "
                        f"service's {provider} OAuth credential capability"
                    )
        if (
            self.attribution_cookie_secret
            and self.internal_gateway_token
            and hmac.compare_digest(
                self.attribution_cookie_secret.encode("utf-8"),
                self.internal_gateway_token.encode("utf-8"),
            )
        ):
            missing.append(
                "TR_ATTRIBUTION_COOKIE_SECRET must differ from TR_INTERNAL_GATEWAY_TOKEN"
            )
        if (
            attribution_cookie_key_bytes
            and self.internal_gateway_token
            and hmac.compare_digest(
                attribution_cookie_key_bytes,
                self.internal_gateway_token.encode("utf-8"),
            )
        ):
            missing.append("TR_ATTRIBUTION_COOKIE_KEY must differ from TR_INTERNAL_GATEWAY_TOKEN")
        if (
            self.observer_internal_token
            and self.internal_gateway_token
            and hmac.compare_digest(
                self.observer_internal_token.encode("utf-8"),
                self.internal_gateway_token.encode("utf-8"),
            )
        ):
            missing.append("TR_OBSERVER_INTERNAL_TOKEN must differ from TR_INTERNAL_GATEWAY_TOKEN")
        if (
            self.observer_internal_token
            and self.synthetic_monitor_api_key
            and hmac.compare_digest(
                self.observer_internal_token.encode("utf-8"),
                self.synthetic_monitor_api_key.encode("utf-8"),
            )
        ):
            missing.append(
                "TR_OBSERVER_INTERNAL_TOKEN must differ from TR_SYNTHETIC_MONITOR_API_KEY"
            )

        # #712 removes the temporary combined bridge.  Until then it retains
        # the legacy service's complete authority and therefore its complete
        # pre-split startup requirements.
        gateway_surfaces = {"internal"}
        sentry_surfaces = {"combined", "control", "internal", "observer", "settle-drain"}
        account_surfaces = {"combined", "control"}
        email_surfaces = {"combined", "control", "actions"}
        if (surface in gateway_surfaces or deployed_combined_bridge) and not (
            self.internal_gateway_token
        ):
            missing.append("TR_INTERNAL_GATEWAY_TOKEN")
        if surface in {"internal", "observer"} and not self.observer_internal_token:
            missing.append("TR_OBSERVER_INTERNAL_TOKEN")
        if (surface == "control" or deployed_combined_bridge) and environment != "worker":
            if not self.stripe_webhook_secret:
                missing.append("TR_STRIPE_WEBHOOK_SECRET")
            if not self.stripe_secret_key:
                missing.append("TR_STRIPE_SECRET_KEY")
        paypal_fields = [
            self.paypal_client_id,
            self.paypal_client_secret,
            self.paypal_webhook_id,
        ]
        if any(paypal_fields) and not all(paypal_fields):
            missing.append(
                "TR_PAYPAL_CLIENT_ID, TR_PAYPAL_CLIENT_SECRET, and "
                "TR_PAYPAL_WEBHOOK_ID must all be set or all unset"
            )
        if production:
            if surface in sentry_surfaces and not self.sentry_dsn:
                missing.append("TR_SENTRY_DSN")
            if surface in email_surfaces and not self.aws_access_key_id:
                missing.append("TR_AWS_ACCESS_KEY_ID")
            if surface in email_surfaces and not self.aws_secret_access_key:
                missing.append("TR_AWS_SECRET_ACCESS_KEY")
            if surface in email_surfaces and not self.ses_from_email:
                missing.append("TR_SES_FROM_EMAIL")
        if self.fastpath_settle_followups and surface in account_surfaces and not (
            self.storage_backend == "spanner-clickhouse" and all(
                (value or "").strip() for value in (
                    self.stripe_secret_key, self.aws_access_key_id, self.aws_secret_access_key,
                    self.ses_from_email, self.ses_alert_from_email, self.ses_alert_configuration_set))
        ):
            # A process that takes a check must be able to read it, to charge, and
            # to mail as the sender of the budget alerts.
            missing.append(
                "Spanner, the Stripe key and SES with its alert sender, for TR_FASTPATH_SETTLE_FOLLOWUPS")

        for field_name, owners in SERVICE_SURFACE_SECRET_OWNERS.items():
            configured_value = getattr(self, field_name)
            if (
                not deployed_combined_bridge
                and surface not in owners
                and _sensitive_setting_is_configured(field_name, configured_value)
            ):
                environment_name = f"TR_{field_name.upper()}"
                missing.append(f"unset {environment_name} for TR_SERVICE_SURFACE={surface}")
        if self.bootstrap_management_key:
            missing.append("unset TR_BOOTSTRAP_MANAGEMENT_KEY")
        if surface == "settle-drain":
            for name, key_path in (
                ("async_settle_ticket_private_key_file", self.async_settle_ticket_private_key_file),
                ("routing_snapshot_private_key_file", self.routing_snapshot_private_key_file),
                ("speculation_shadow_private_key_file", self.speculation_shadow_private_key_file),
            ):
                if key_path:
                    missing.append(f"unset TR_{name.upper()} for TR_SERVICE_SURFACE=settle-drain")
            if self.storage_backend != "spanner-clickhouse":
                missing.append("TR_STORAGE_BACKEND=spanner-clickhouse for TR_SERVICE_SURFACE=settle-drain")
            if not self.async_settle_protection:
                missing.append("TR_ASYNC_SETTLE_PROTECTION=true for TR_SERVICE_SURFACE=settle-drain")
            if self.operational_analytics_sink != "outbox":
                missing.append("TR_OPERATIONAL_ANALYTICS_SINK=outbox for TR_SERVICE_SURFACE=settle-drain")
        storage_required = surface != "actions"
        if surface == "actions" and self.storage_backend != "memory":
            missing.append("TR_STORAGE_BACKEND=memory for TR_SERVICE_SURFACE=actions")
        if not production:
            if missing:
                joined = ", ".join(missing)
                raise ValueError(f"deployed configuration is not fail-closed: {joined}")
            return self
        if storage_required and self.storage_backend == "memory":
            missing.append("TR_STORAGE_BACKEND=spanner-clickhouse or postgres")
        if storage_required and self.storage_backend == "spanner-clickhouse":
            if not self.spanner_instance_id:
                missing.append("TR_SPANNER_INSTANCE_ID")
            if not self.spanner_database_id:
                missing.append("TR_SPANNER_DATABASE_ID")
            if not self.generation_records_enabled:
                missing.append("TR_GENERATION_RECORDS_ENABLED=true")
            missing.extend(operational_analytics_sink_problems(self))
            if not self.analytics_outbox_enabled:
                missing.append("TR_ANALYTICS_OUTBOX_ENABLED=true")
            if self.request_record_write_mode != "typed":
                missing.append("TR_REQUEST_RECORD_WRITE_MODE=typed")
            # Tenant activity, usage and provider analytics are read from
            # ClickHouse alone; without the reader the surface has no data.
            # The drain only writes the durable outbox, never reads analytics.
            if surface != "settle-drain" and not self.operational_analytics_clickhouse_url:
                missing.append("TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_URL")
            if surface != "settle-drain" and not self.operational_analytics_clickhouse_password:
                missing.append("TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_PASSWORD")
        if (
            storage_required
            and (self.request_record_write_mode == "typed" or surface == "internal")
            and not self.settle_outbox_enabled
        ):
            missing.append(
                "TR_SETTLE_OUTBOX_ENABLED=true for typed request records and the internal surface"
            )
        if surface in account_surfaces and not self.byok_kms_key_name:
            missing.append("TR_BYOK_KMS_KEY_NAME")
        invalid_release_fallbacks = [
            url
            for url in self.trust_gcp_release_fallback_url_list
            if not url.startswith("https://")
        ]
        if invalid_release_fallbacks:
            missing.append("TR_TRUST_GCP_RELEASE_FALLBACK_URLS must contain HTTPS URLs")
        # OAuth providers are independently optional in production. We DO
        # enforce that no provider is half-configured: a client_id without
        # the matching client_secret would cause silent runtime failures.
        if bool(self.google_client_id) != bool(self.google_client_secret):
            missing.append(
                "TR_GOOGLE_CLIENT_ID and TR_GOOGLE_CLIENT_SECRET must both be set or both unset"
            )
        if bool(self.github_client_id) != bool(self.github_client_secret):
            missing.append(
                "TR_GITHUB_CLIENT_ID and TR_GITHUB_CLIENT_SECRET must both be set or both unset"
            )
        configured_aliases = {
            value.strip().lower().rstrip(".")
            for value in self.trusted_domain_aliases.split(",")
            if value.strip()
        }
        for provider, canonical_enabled, raw_credentials in (
            (
                "GOOGLE",
                self.google_oauth_credentials_configured,
                self.google_alias_credentials_json,
            ),
            (
                "GITHUB",
                self.github_oauth_credentials_configured,
                self.github_alias_credentials_json,
            ),
        ):
            setting_name = f"TR_{provider}_ALIAS_CREDENTIALS_JSON"
            try:
                alias_credentials = _parse_oauth_alias_credentials(
                    raw_credentials,
                    setting_name,
                )
            except ValueError as exc:
                missing.append(str(exc))
                alias_credentials = {}
            unknown_oauth_aliases = sorted(set(alias_credentials) - configured_aliases)
            if unknown_oauth_aliases:
                missing.append(
                    f"{setting_name} contains unconfigured domain(s): "
                    + ", ".join(unknown_oauth_aliases)
                )
            if alias_credentials and not canonical_enabled:
                missing.append(
                    f"{setting_name} requires canonical TR_{provider}_CLIENT_ID and "
                    f"TR_{provider}_CLIENT_SECRET"
                )
            if canonical_enabled:
                missing_oauth_aliases = sorted(configured_aliases - set(alias_credentials))
                if missing_oauth_aliases:
                    missing.append(
                        f"{setting_name} is missing configured domain(s): "
                        + ", ".join(missing_oauth_aliases)
                    )
        if missing:
            joined = ", ".join(missing)
            raise ValueError(f"production configuration is not fail-closed: {joined}")
        return self

    @property
    def effective_serving_region(self) -> str:
        return self.serving_region or self.primary_region

    @property
    def google_oauth_enabled(self) -> bool:
        if self.service_surface == "public":
            if self.google_oauth_login_available is not None:
                return self.google_oauth_login_available
            return self.google_oauth_credentials_configured
        if self.service_surface == "observer":
            return False
        return self.google_oauth_credentials_configured

    @property
    def github_oauth_enabled(self) -> bool:
        if self.service_surface == "public":
            if self.github_oauth_login_available is not None:
                return self.github_oauth_login_available
            return self.github_oauth_credentials_configured
        if self.service_surface == "observer":
            return False
        return self.github_oauth_credentials_configured

    @property
    def wallet_signin_href(self) -> str | None:
        """Where the MetaMask button goes instead of signing in on this origin.

        ``None`` means this origin serves the wallet endpoints (GCP), so the
        button runs the SIWE handshake here. The AWS and Azure observers
        register no wallet route, so wallet sign-in and sign-up happen only on
        the canonical site, and the button links there.
        """
        if self.service_surface == "observer" or (
            self.service_surface == "public" and self.wallet_login_available is False
        ):
            return f"https://{self.trusted_domain}/?reason=signin"
        return None

    @property
    def google_oauth_credentials_configured(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret)

    @property
    def github_oauth_credentials_configured(self) -> bool:
        return bool(self.github_client_id and self.github_client_secret)

    @property
    def trust_gcp_release_fallback_url_list(self) -> tuple[str, ...]:
        return _comma_set(self.trust_gcp_release_fallback_urls)

    @property
    def trust_aws_accepted_pcr0_list(self) -> tuple[str, ...]:
        """Every PCR0 a verifier should accept, primary first.

        The primary is always a member. A bind window that widened the accepted
        set but forgot the currently-serving value would otherwise publish a set
        that rejects the enclave answering the request.
        """
        return _comma_set(self.trust_aws_accepted_pcr0s, primary=self.trust_aws_pcr0)

    @property
    def trust_azure_accepted_hostdata_list(self) -> tuple[str, ...]:
        return _comma_set(self.trust_azure_accepted_hostdata, primary=self.trust_azure_hostdata)

    @property
    def trust_azure_attestation_issuer_list(self) -> tuple[str, ...]:
        return _comma_set(self.trust_azure_attestation_issuers)

    @property
    def google_alias_credentials(self) -> dict[str, tuple[str, str]]:
        return _parse_oauth_alias_credentials(
            self.google_alias_credentials_json,
            "TR_GOOGLE_ALIAS_CREDENTIALS_JSON",
        )

    @property
    def github_alias_credentials(self) -> dict[str, tuple[str, str]]:
        return _parse_oauth_alias_credentials(
            self.github_alias_credentials_json,
            "TR_GITHUB_ALIAS_CREDENTIALS_JSON",
        )

    @property
    def paypal_enabled(self) -> bool:
        return bool(self.paypal_client_id and self.paypal_client_secret)

    @property
    def routable_configured(self) -> bool:
        return bool(self.routable_enabled and self.routable_credentials_configured)

    @property
    def routable_credentials_configured(self) -> bool:
        return bool(
            self.routable_api_token
            and self.routable_webhook_secret
            and self.routable_company_id
            and self.routable_team_member_id
            and self.routable_withdraw_from_account_id
        )

    @property
    def phone_verification_funding_enforced(self) -> bool:
        if self.phone_verification_requires_funding is not None:
            return self.phone_verification_requires_funding
        return self.environment.lower() not in {"local", "test"}

    @property
    def custom_models_verification_enforced(self) -> bool:
        if self.custom_models_require_verification is not None:
            return self.custom_models_require_verification
        return self.environment.lower() not in {"local", "test"}

    @property
    def veriff_configured(self) -> bool:
        return bool(self.veriff_api_key and self.veriff_shared_secret_key)

    @property
    def adyen_checkout_ready(self) -> bool:
        return bool(
            self.adyen_enabled
            and self.adyen_api_key
            and self.adyen_client_key
            and self.adyen_hmac_key
            and self.adyen_reference_key
            and self.adyen_merchant_account
            and (self.adyen_environment == "test" or self.adyen_live_endpoint_prefix)
        )

    @property
    def adyen_webhook_ready(self) -> bool:
        return bool(
            self.adyen_hmac_key and self.adyen_reference_key and self.adyen_merchant_account
        )

    @property
    def paypal_topup_guard_log_only_rule_set(self) -> frozenset[str]:
        return frozenset(
            rule.strip().lower()
            for rule in self.paypal_topup_guard_log_only_rules.split(",")
            if rule.strip()
        )

    @property
    def trust_qualifying_provider_set(self) -> frozenset[str]:
        return frozenset(
            provider.strip().lower()
            for provider in self.trust_qualifying_providers.split(",")
            if provider.strip()
        )

    @property
    def operator_identity_set(self) -> frozenset[str]:
        return frozenset(
            identity.strip()
            for identity in self.operator_identities.split(",")
            if identity.strip()
        )

    @property
    def stage_d_accepted_gcp_digests(self) -> frozenset[str]:
        return frozenset(
            digest.strip()
            for digest in self.spend_lease_accepted_gcp_image_digests.split(",")
            if digest.strip()
        )

    @property
    def stage_d_pilot_workspaces(self) -> frozenset[str]:
        return frozenset(
            workspace_id.strip()
            for workspace_id in self.stage_d_pilot_workspace_ids.split(",")
            if workspace_id.strip()
        )

    @property
    def auction_grade_list(self) -> tuple[str, ...]:
        return parse_auction_grades(self.auction_grades)

    @property
    def auction_overload_status_set(self) -> frozenset[int]:
        return parse_auction_overload_statuses(self.auction_overload_statuses)

    @property
    def auction_allowed_workspace_ids(self) -> frozenset[str]:
        return parse_auction_allowed_workspaces(self.auction_allowed_workspaces)

    @property
    def auction_selling_provider_slugs(self) -> frozenset[str]:
        slugs = (slug.strip() for slug in self.auction_selling_providers.split(","))
        return frozenset(slug for slug in slugs if slug)

    @property
    def auction_docs_visible(self) -> bool:
        return self.auction_enabled or self.auction_docs_enabled

    @property
    def ses_enabled(self) -> bool:
        return bool(self.aws_access_key_id and self.aws_secret_access_key and self.ses_from_email)


def _parse_oauth_alias_credentials(
    raw_json: str,
    setting_name: str,
) -> dict[str, tuple[str, str]]:
    try:
        payload = json.loads(raw_json or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError(f"{setting_name} must be valid JSON") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"{setting_name} must be a JSON object")

    credentials: dict[str, tuple[str, str]] = {}
    for raw_domain, raw_config in payload.items():
        domain = str(raw_domain).strip().lower().rstrip(".")
        if not domain or not isinstance(raw_config, dict):
            raise ValueError(f"{setting_name} has an invalid entry")
        client_id = raw_config.get("client_id")
        client_secret = raw_config.get("client_secret")
        if not isinstance(client_id, str) or not client_id.strip():
            raise ValueError(f"{setting_name} entry is missing client_id")
        if not isinstance(client_secret, str) or not client_secret.strip():
            raise ValueError(f"{setting_name} entry is missing client_secret")
        credentials[domain] = (client_id.strip(), client_secret.strip())
    return credentials


# Names that flow from `~/.quill_cloud_keys.private` into Settings as a
# fallback when the matching `TR_<UPPER>` env var isn't set. Provider API
# keys (ANTHROPIC_API_KEY, OPENAI_API_KEY, etc.) stay in the LocalKeyFile
# flow used by ProviderClient — those don't belong in Settings.
_LOCAL_KEY_FALLBACKS: tuple[str, ...] = (
    "google_client_id",
    "google_client_secret",
    "google_oauth_redirect_url",
    "google_alias_credentials_json",
    "github_client_id",
    "github_client_secret",
    "github_oauth_redirect_url",
    "github_alias_credentials_json",
    "siwe_domain",
    "aws_access_key_id",
    "aws_secret_access_key",
    "aws_region",
    "ses_from_email",
    "ses_from_name",
    "ses_alert_from_email",
    "ses_alert_from_name",
    "ses_alert_configuration_set",
    "ses_notices_from_email",
    "ses_notices_from_name",
    "ses_notices_configuration_set",
    "ses_auth_from_email",
    "ses_auth_from_name",
    "ses_auth_configuration_set",
    "attribution_cookie_key",
    "attribution_cookie_secret",
    "internal_gateway_token",
    "stripe_webhook_secret",
    "stripe_secret_key",
    "gift_card_secret",
    "veriff_enabled",
    "veriff_api_key",
    "veriff_shared_secret_key",
    "veriff_base_url",
    "paypal_client_id",
    "paypal_client_secret",
    "paypal_webhook_id",
    "paypal_api_base_url",
    "routable_enabled",
    "routable_api_token",
    "routable_webhook_secret",
    "routable_company_id",
    "routable_team_member_id",
    "routable_withdraw_from_account_id",
    "routable_api_base_url",
    "adyen_api_key",
    "adyen_client_key",
    "adyen_hmac_key",
    "adyen_reference_key",
    "adyen_merchant_account",
    "adyen_live_endpoint_prefix",
    "sentry_dsn",
    "bootstrap_management_key",
    "byok_kms_key_name",
    "byok_envelope_key_b64",
    "byok_envelope_key_ref",
    "synthetic_monitor_api_key",
    "async_settle_shadow_probe_api_key",
)


class _LocalKeyFileSource(PydanticBaseSettingsSource):
    """Pydantic settings source that reads `~/.quill_cloud_keys.private` so
    a single dotenv-style file can carry OAuth + SES creds for local dev
    without us mutating `os.environ` from a getter. Lower-priority than
    env vars and `.env`, so a developer can still override anything
    locally without touching the keys file."""

    def __init__(self, settings_cls: type[BaseSettings]) -> None:
        super().__init__(settings_cls)
        self._values: dict[str, str] = {}
        if _running_under_pytest() and os.environ.get("TR_ALLOW_LOCAL_KEY_FILE_IN_TESTS") != "1":
            return
        path = settings_cls.model_fields["local_keys_file"].default
        if isinstance(path, Path) and path.exists():
            from trusted_router.secrets import LocalKeyFile

            keys = LocalKeyFile(path)
            for field in _LOCAL_KEY_FALLBACKS:
                value = keys.get(field.upper())
                if value:
                    self._values[field] = value

    def get_field_value(
        self,
        field: Any,  # FieldInfo — typed loosely so we don't depend on pydantic-internal symbols.
        field_name: str,
    ) -> tuple[Any, str, bool]:
        return self._values.get(field_name), field_name, False

    def __call__(self) -> dict[str, Any]:
        return dict(self._values)


def _running_under_pytest() -> bool:
    return "pytest" in sys.modules or bool(os.environ.get("PYTEST_CURRENT_TEST"))


def get_settings() -> Settings:
    """Build Settings. The LocalKeyFile source is wired in via
    `_settings_customise_sources` on Settings itself, so this is now a
    pure factory with no side effects."""
    return Settings()


def in_v2_cohort(pin: str, workspace: str, money_flag: bool, cohort: frozenset[str] | set[str]) -> bool:
    """The only v2 request dormancy gate; capability is a separate protocol fact."""
    return pin == "shadow-v2" and workspace in cohort and not money_flag
