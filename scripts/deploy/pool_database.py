#!/usr/bin/env python3
"""Parse a Cloud SQL instance description for Pool's private DSN and CA PEM."""

from __future__ import annotations

import argparse
import ipaddress
import json
import re
import ssl
import sys
from collections.abc import Mapping
from typing import Any, NoReturn

# Cloud SQL private IPv4 addresses live inside RFC 1918 or RFC 6598 (CGNAT).
# Test membership explicitly rather than using IPv4Address.is_private, whose
# definition varies across Python patch releases.
_PRIVATE_IPV4_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
)

_LOGIN_RE = re.compile(r"\A[A-Za-z0-9._-]+@[A-Za-z0-9._-]+\.iam\Z", re.ASCII)
_DATABASE_RE = re.compile(r"\A[A-Za-z0-9_-]+\Z", re.ASCII)
_PEM_CERT_BLOCK_RE = re.compile(
    r"-----BEGIN CERTIFICATE-----\n([A-Za-z0-9+/=\s]+?)\n-----END CERTIFICATE-----",
    re.ASCII,
)
_BASE64_BODY_RE = re.compile(r"\A[A-Za-z0-9+/]+={0,2}\Z", re.ASCII)


class _StrictArgumentParser(argparse.ArgumentParser):
    """Raise ValueError instead of printing multi-line usage text."""

    def error(self, message: str) -> NoReturn:
        raise ValueError(message)


def validate_login(login: str) -> str:
    """Validate a Cloud SQL IAM user login for safe inclusion in a libpq DSN."""
    if not isinstance(login, str) or not _LOGIN_RE.fullmatch(login):
        raise ValueError("login must match <account>@<project>.iam using ASCII identifier characters")
    return login


def validate_database(database: str) -> str:
    """Validate a PostgreSQL database name for safe inclusion in a libpq DSN."""
    if not isinstance(database, str) or not _DATABASE_RE.fullmatch(database):
        raise ValueError("database name must contain only ASCII letters, digits, underscores, and hyphens")
    return database


def resolve_private_address(instance: Mapping[str, Any]) -> str:
    """Return the sole PRIVATE IPv4 address from a Cloud SQL instance document."""
    raw_addresses = instance.get("ipAddresses")
    if not isinstance(raw_addresses, list):
        raise ValueError("the instance document has no ipAddresses list")

    private_entries: list[Mapping[str, Any]] = []
    for entry in raw_addresses:
        if not isinstance(entry, Mapping):
            raise ValueError("the instance ipAddresses list contains a non-object entry")
        if entry.get("type") == "PRIVATE":
            private_entries.append(entry)

    if not private_entries:
        raise ValueError("the instance lists no PRIVATE address")
    if len(private_entries) != 1:
        raise ValueError(f"the instance lists {len(private_entries)} PRIVATE addresses")

    raw_ip = private_entries[0].get("ipAddress")
    if not isinstance(raw_ip, str) or not raw_ip:
        raise ValueError("the instance PRIVATE entry has no string ipAddress")

    try:
        address = ipaddress.IPv4Address(raw_ip)
    except ValueError as exc:
        raise ValueError("the instance PRIVATE address is not a dotted IPv4 literal") from exc

    if str(address) != raw_ip:
        raise ValueError("the instance PRIVATE address is not a canonical dotted IPv4 literal")

    if not any(address in network for network in _PRIVATE_IPV4_NETWORKS):
        raise ValueError(
            "the instance PRIVATE address is outside 10.0.0.0/8, 172.16.0.0/12, "
            "192.168.0.0/16, and 100.64.0.0/10"
        )
    return raw_ip


def build_dsn(instance: Mapping[str, Any], *, login: str, database: str) -> str:
    """Build the libpq connection string for the Cloud SQL instance."""
    validated_login = validate_login(login)
    validated_database = validate_database(database)
    address = resolve_private_address(instance)
    return (
        f"host={address} port=5432 dbname={validated_database} "
        f"user={validated_login} sslmode=verify-ca connect_timeout=10"
    )


def resolve_ca_pem(instance: Mapping[str, Any]) -> str:
    """Extract and validate serverCaCert.cert as one or more PEM certificates."""
    server_ca = instance.get("serverCaCert")
    if not isinstance(server_ca, Mapping):
        raise ValueError("the instance document has no serverCaCert object")
    raw_cert = server_ca.get("cert")
    if not isinstance(raw_cert, str):
        raise ValueError("the instance serverCaCert.cert field is missing or not a string")

    normalized = raw_cert.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        raise ValueError("the instance serverCaCert.cert field is empty")

    matches = list(_PEM_CERT_BLOCK_RE.finditer(normalized))
    if not matches:
        raise ValueError("serverCaCert.cert does not contain a valid PEM certificate block")

    blocks: list[str] = []
    position = 0
    for match in matches:
        if normalized[position : match.start()].strip():
            raise ValueError(
                "serverCaCert.cert contains unexpected text or a non-certificate block"
            )
        compact_body = "".join(match.group(1).split())
        if (
            not compact_body
            or len(compact_body) % 4 != 0
            or not _BASE64_BODY_RE.fullmatch(compact_body)
        ):
            raise ValueError("serverCaCert.cert contains an invalid base64 certificate body")
        blocks.append(match.group(0))
        position = match.end()

    if normalized[position:].strip():
        raise ValueError(
            "serverCaCert.cert contains trailing text, a truncated block, or a non-certificate block"
        )
    pem_text = "\n".join(blocks)
    try:
        ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cadata=pem_text)
    except (ssl.SSLError, ValueError) as exc:
        raise ValueError(
            "the server certificate authority is not a certificate that can be loaded"
        ) from exc
    return pem_text


def _read_instance_document() -> Mapping[str, Any]:
    try:
        document = json.load(sys.stdin)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError("standard input is not valid JSON") from exc
    if not isinstance(document, Mapping):
        raise ValueError("standard input JSON must be an object")
    return document


def _build_parser() -> _StrictArgumentParser:
    parser = _StrictArgumentParser(prog="pool_database", add_help=False)
    subparsers = parser.add_subparsers(dest="command")
    subparsers.required = True

    dsn_parser = subparsers.add_parser("dsn", add_help=False)
    dsn_parser.add_argument("--login", required=True)
    dsn_parser.add_argument("--database", required=True)

    subparsers.add_parser("ca", add_help=False)
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        args = _build_parser().parse_args(argv)
        if args.command == "dsn":
            validate_login(args.login)
            validate_database(args.database)
            document = _read_instance_document()
            print(build_dsn(document, login=args.login, database=args.database))
        elif args.command == "ca":
            document = _read_instance_document()
            print(resolve_ca_pem(document))
        else:  # pragma: no cover - argparse enforces subcommands
            raise ValueError("unknown command")
    except ValueError as exc:
        message = " ".join(str(exc).splitlines()).strip() or "invalid input"
        print(f"pool_database: {message}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
