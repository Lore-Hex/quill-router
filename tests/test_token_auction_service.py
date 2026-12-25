"""Tests for token-auction settings, service wiring, index levels, ticks, and CLIs."""

from __future__ import annotations

import dataclasses
import inspect
import json
import logging
import os
import re
import secrets
import socket
import ssl
import stat
import subprocess
import sys
import threading
import time
import types
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.x509.oid import NameOID
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg_pool import ConnectionPool, PoolClosed
from pydantic import ValidationError

import trusted_router.token_auction.book as book_mod
import trusted_router.token_auction.schema_cli as schema_cli
import trusted_router.token_auction.service as service_mod
import trusted_router.token_auction.tick_cli as tick_cli
from tests.fakes.production_storage import PRODUCTION_SPANNER_STORAGE
from tests.patience import HANG
from trusted_router.config import (
    AUCTION_MAX_OFFERED_GRANT_AGE_SECONDS,
    SERVICE_SURFACE_SECRET_OWNERS,
    Settings,
    auction_dsn_destinations_are_tcp,
    parse_auction_grades,
    validate_auction_ca_pem,
    validate_auction_database_schema,
)
from trusted_router.content import token_index as real_token_index
from trusted_router.storage import _STORE_PROXY, STORE, InMemoryStore, configure_store
from trusted_router.storage_postgres import _IamTokenConnectionPool
from trusted_router.synthetic import fleet as fleet_mod
from trusted_router.synthetic.fleet import BUILTIN_HEARTBEAT_TARGETS
from trusted_router.token_auction import GRADE_INDEX_CODES, is_open_grade, plain_grade
from trusted_router.token_auction.book import (
    DEFAULT_LAPSE_LIMIT,
    MAX_OFFERED_AGE_SECONDS,
    AuctionBook,
    ConflictError,
    LapseResult,
    NotFoundError,
    RestingOrders,
    Round,
    RoundResult,
    RuleError,
)
from trusted_router.token_auction.fence import FenceOutcome, FenceReport, TickFence
from trusted_router.token_auction.ledger import AuctionLedgerWorker, StoreAuctionLedger
from trusted_router.token_auction.lifecycle import OnDeadline
from trusted_router.token_auction.overload import (
    DEFAULT_COUNTED_STATUSES,
    OverloadWatch,
    email_delivery_available,
)
from trusted_router.token_auction.pricing import (
    MAX_INDEX_LEVEL,
    order_hold_microdollars,
    split_fee,
    usage_cost_microdollars,
)
from trusted_router.token_auction.service import (
    DEFAULT_DRAIN_LIMIT,
    DEFAULT_POOL_TIMEOUT_SECONDS,
    GCP_SQL_LOGIN_SCOPE,
    AuctionPoolConnectionError,
    AuctionService,
    AuctionUnavailable,
    GradeRoundReport,
    LedgerDrainReport,
    RoundOutcome,
    RoundRefusedReason,
    SchemaApplyReport,
    SweepReport,
    TickReport,
    _gcp_iam_token_provider,
    _SanitizedConnectionPool,
    _SanitizedIamTokenConnectionPool,
    build_auction_service,
    get_auction_service,
    reset_auction_service_for_tests,
)
from trusted_router.typed_balance import live_credit_summary

# Pool's money path with made-up sellers: see pool_sells_any_model in tests/conftest.py.
pytestmark = pytest.mark.usefixtures("pool_sells_any_model", "pool_pause_emails_on")


def _production_control_kwargs(**overrides: object) -> dict[str, object]:
    values: dict[str, object] = {
        "environment": "production",
        "service_surface": "control",
        **PRODUCTION_SPANNER_STORAGE,
        "attribution_cookie_secret": "attribution-only-" + "a" * 32,
        "stripe_webhook_secret": "whsec-test",
        "stripe_secret_key": "sk-test",
        "sentry_dsn": "https://example@example.ingest.sentry.io/1",
        "aws_access_key_id": "ses-access",
        "aws_secret_access_key": "ses-secret",
        "ses_from_email": "noreply@example.com",
        "byok_kms_key_name": (
            "projects/test/locations/global/keyRings/trusted-router/cryptoKeys/byok-envelope"
        ),
    }
    values.update(overrides)
    return values


def _production_internal_kwargs(**overrides: object) -> dict[str, object]:
    values: dict[str, object] = {
        "environment": "production",
        "service_surface": "internal",
        **PRODUCTION_SPANNER_STORAGE,
        "settle_outbox_enabled": True,
        "internal_gateway_token": "gateway-only-" + "g" * 32,
        "operator_token": "operator-only-" + "p" * 32,
        "operator_identities": "ops@example.com",
        "observer_internal_token": "observer-only-" + "o" * 32,
        "sentry_dsn": "https://example@example.ingest.sentry.io/1",
    }
    values.update(overrides)
    return values


def _make_test_ca_pem(common_name: str, *, seed_byte: int, serial: int) -> str:
    # Deterministic Ed25519 key + fixed serial so xdist workers collect identical node IDs.
    key = ed25519.Ed25519PrivateKey.from_private_bytes(bytes([seed_byte]) * 32)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime(2026, 1, 1, tzinfo=UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(serial)
        .not_valid_before(now)
        .not_valid_after(now + timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, None)
    )
    return cert.public_bytes(serialization.Encoding.PEM).decode("ascii")


def _fake_private_key_pem(kind: str = "") -> str:
    """PEM text shaped like a private key block, with the body ``AAAA`` and no key in it.

    The markers are joined from pieces so that this file holds no literal private
    key block: the repository's secret scan reads every added line.
    """
    marker = kind + "PRIVATE" + " " + "KEY"
    return "-----BEGIN " + marker + "-----\nAAAA\n-----END " + marker + "-----\n"


_TEST_CA_PEM_1 = _make_test_ca_pem("TrustedRouter Test Auction CA 1", seed_byte=1, serial=1001)
_TEST_CA_PEM_2 = _make_test_ca_pem("TrustedRouter Test Auction CA 2", seed_byte=2, serial=1002)
_TEST_CA_PEM_BUNDLE = _TEST_CA_PEM_1 + "\n" + _TEST_CA_PEM_2


def _worker_control_kwargs(**overrides: object) -> dict[str, object]:
    values: dict[str, object] = {
        "environment": "worker",
        "service_surface": "control",
        **PRODUCTION_SPANNER_STORAGE,
    }
    values.update(overrides)
    return values


def _deployed_env_kwargs(env_name: str, **overrides: object) -> dict[str, object]:
    if env_name.lower() == "worker":
        return _worker_control_kwargs(environment=env_name, **overrides)
    return _production_control_kwargs(environment=env_name, **overrides)


# --- Step 1: Settings --------------------------------------------------------


def test_config_import_is_light_and_matches_book_offered_age_bound() -> None:
    assert AUCTION_MAX_OFFERED_GRANT_AGE_SECONDS == MAX_OFFERED_AGE_SECONDS
    code = (
        "import sys, trusted_router.config; "
        "forbidden = ('psycopg', 'psycopg_pool', 'cryptography', 'trusted_router.token_auction.book'); "
        "loaded = [m for m in forbidden if m in sys.modules]; "
        "assert not loaded, f'unexpectedly imported: {loaded}'"
    )
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


class _ForbiddenCalls:
    """A stand-in for something a job must not call.

    The jobs catch ``Exception``, so an ``AssertionError`` raised inside one is
    swallowed and the job still returns its usual exit code. Every call is
    therefore recorded too, and the test asserts after ``main`` returns that
    ``calls`` is empty.
    """

    def __init__(self, message: str) -> None:
        self.message = message
        self.calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def __call__(self, *args: object, **kwargs: object) -> Any:
        self.calls.append((args, kwargs))
        raise AssertionError(self.message)


def _cold_subprocess_env(empty_dir: Path) -> dict[str, str]:
    src_dir = Path(__file__).resolve().parents[1] / "src"
    env = {k: v for k, v in os.environ.items() if not k.startswith("TR_")}
    env["HOME"] = str(empty_dir)
    env["PYTEST_CURRENT_TEST"] = "test_token_auction_service::cold_process"
    env["PYTHONPATH"] = str(src_dir)
    return env


@pytest.mark.parametrize(
    "code",
    [
        (
            "import sys, trusted_router.token_auction.tick_cli; "
            "assert 'trusted_router.storage' not in sys.modules"
        ),
        (
            "import sys, trusted_router.token_auction.schema_cli; "
            "assert 'trusted_router.storage' not in sys.modules"
        ),
        (
            "import sys; "
            "from trusted_router.config import Settings; "
            "from trusted_router.token_auction import tick_cli; "
            "cfg = Settings(_env_file=None, environment='test', auction_enabled=False, "
            "auction_database_url='postgresql://u:p@127.0.0.1:1/auction'); "
            "rc = tick_cli.main(['--no-align'], settings=cfg); "
            "assert rc == 0, f'expected 0, got {rc}'; "
            "assert 'trusted_router.storage' not in sys.modules"
        ),
        (
            "import sys; "
            "from trusted_router.config import Settings; "
            "from trusted_router.token_auction import tick_cli; "
            "cfg = Settings.model_construct(environment='test', auction_enabled=True, "
            "auction_database_url=None); "
            "rc = tick_cli.main(['--no-align'], settings=cfg); "
            "assert rc == 1, f'expected 1, got {rc}'; "
            "assert 'trusted_router.storage' not in sys.modules"
        ),
        (
            "import sys; "
            "from trusted_router.config import Settings; "
            "from trusted_router.token_auction import schema_cli; "
            "cfg = Settings(_env_file=None, environment='test', auction_enabled=False, "
            "auction_database_url='postgresql://u:p@127.0.0.1:1/auction'); "
            "rc = schema_cli.main([], settings=cfg); "
            "assert rc == 1, f'expected 1, got {rc}'; "
            "assert 'trusted_router.storage' not in sys.modules"
        ),
    ],
    ids=[
        "import_tick_cli",
        "import_schema_cli",
        "tick_cli_disabled",
        "tick_cli_missing_url",
        "schema_cli_disabled",
    ],
)
def test_cli_cold_process_does_not_import_storage(code: str, tmp_path: Path) -> None:
    empty_dir = tmp_path / "cold_home"
    empty_dir.mkdir()
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code],
        cwd=str(empty_dir),
        env=_cold_subprocess_env(empty_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_auction_settings_defaults() -> None:
    cfg = Settings(_env_file=None, environment="test")

    assert cfg.auction_enabled is False
    assert cfg.auction_database_url is None
    assert cfg.auction_database_auth == "password"
    assert cfg.auction_database_schema == "auction"
    assert cfg.auction_database_ca_pem is None
    assert cfg.auction_fee_bps == 550
    assert (
        cfg.auction_grades
        == "advanced,professional,efficient,advanced-open,professional-open,efficient-open"
    )
    assert cfg.auction_grade_list == (
        "advanced",
        "professional",
        "efficient",
        "advanced-open",
        "professional-open",
        "efficient-open",
    )
    assert cfg.auction_index_max_age_days == 7
    assert cfg.auction_offered_grant_max_age_seconds == 180
    assert not hasattr(cfg, "auction_round_min_interval_seconds")
    assert "auction_round_min_interval_seconds" not in Settings.model_fields
    assert cfg.auction_pool_max_size == 4
    assert not hasattr(cfg, "auction_lock_pool_max_size")
    assert SERVICE_SURFACE_SECRET_OWNERS["auction_database_url"] == frozenset(
        {"control", "internal"}
    )
    assert "auction_database_schema" not in SERVICE_SURFACE_SECRET_OWNERS
    assert "auction_database_ca_pem" not in SERVICE_SURFACE_SECRET_OWNERS


def test_auction_database_url_is_hidden_from_repr() -> None:
    dsn = "postgresql://auction:hidden-db-pw@db.example/auction"
    cfg = Settings(_env_file=None, environment="test", auction_database_url=dsn)
    assert "hidden-db-pw" not in repr(cfg)


@pytest.mark.parametrize(
    ("field", "valid_values", "invalid_values"),
    [
        ("auction_fee_bps", (0, 550, 10_000), (-1, 10_001)),
        ("auction_index_max_age_days", (1, 7, 365), (0, -5, 366)),
        (
            "auction_offered_grant_max_age_seconds",
            (60, 180, MAX_OFFERED_AGE_SECONDS),
            (0, 59, MAX_OFFERED_AGE_SECONDS + 1),
        ),
        ("auction_pool_max_size", (1, 4, 50), (0, -1, 51)),
        ("auction_database_auth", ("password", "gcp-iam"), ("", "aws-dsql", "iam")),
    ],
)
def test_auction_settings_bounds(
    field: str,
    valid_values: tuple[object, ...],
    invalid_values: tuple[object, ...],
) -> None:
    for value in valid_values:
        cfg = Settings(_env_file=None, environment="test", **{field: value})  # type: ignore[arg-type]
        assert getattr(cfg, field) == value
    for value in invalid_values:
        with pytest.raises(ValidationError):
            Settings(_env_file=None, environment="test", **{field: value})  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "schema_name",
    ["auction", "a", "_pool", "auction_2026_v1", "a" * 63],
)
def test_auction_database_schema_accepts_valid_identifiers(schema_name: str) -> None:
    assert validate_auction_database_schema(schema_name) == schema_name
    cfg = Settings(_env_file=None, environment="test", auction_database_schema=schema_name)
    assert cfg.auction_database_schema == schema_name


@pytest.mark.parametrize(
    "schema_name",
    [
        "",
        "   ",
        "public",
        "information_schema",
        "pg_",
        "pg_catalog",
        "pg_temp",
        "pg_toast",
        "Auction",
        "PUBLIC",
        "1auction",
        "auction-1",
        "auction.1",
        "auction 1",
        "auction;drop",
        "auction\n",
        "a" * 64,
    ],
)
def test_auction_database_schema_rejects_invalid_and_forbidden_names(schema_name: str) -> None:
    with pytest.raises(ValueError):
        validate_auction_database_schema(schema_name)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, environment="test", auction_database_schema=schema_name)


def test_parse_auction_grades_preserves_order_and_trims_whitespace() -> None:
    assert parse_auction_grades(
        "efficient, frontier, advanced , professional, professional-open"
    ) == (
        "efficient",
        "frontier",
        "advanced",
        "professional",
        "professional-open",
    )
    assert GRADE_INDEX_CODES == {
        "frontier": "AAA",
        "advanced": "A",
        "professional": "B",
        "efficient": "C",
        "advanced-open": "A",
        "professional-open": "B",
        "efficient-open": "C",
    }
    cfg = Settings(_env_file=None, environment="test", auction_grades="frontier, efficient, advanced-open")
    assert cfg.auction_grade_list == ("frontier", "efficient", "advanced-open")


def test_open_grade_helpers() -> None:
    for plain in ("frontier", "advanced", "professional", "efficient"):
        assert is_open_grade(plain) is False
        assert plain_grade(plain) == plain
    for plain in ("advanced", "professional", "efficient"):
        opened = f"{plain}-open"
        assert is_open_grade(opened) is True
        assert plain_grade(opened) == plain
        assert GRADE_INDEX_CODES[opened] == GRADE_INDEX_CODES[plain]
    assert is_open_grade("-open") is False
    assert plain_grade("-open") == "-open"
    assert is_open_grade("") is False
    assert plain_grade("") == ""


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        ",advanced",
        "advanced,",
        "advanced,,efficient",
        "advanced, ,efficient",
        "advanced,advanced",
        "advanced,professional,advanced",
        "unknown",
        "advanced,unknown",
        "Advanced",
    ],
)
def test_auction_grades_rejects_empty_duplicate_and_unknown(raw: str) -> None:
    with pytest.raises(ValueError):
        parse_auction_grades(raw)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, environment="test", auction_grades=raw)


@pytest.mark.parametrize("dsn", [None, "", "   "])
def test_auction_enabled_requires_database_url(dsn: str | None) -> None:
    with pytest.raises(ValidationError, match="TR_AUCTION_ENABLED requires TR_AUCTION_DATABASE_URL"):
        Settings(
            _env_file=None,
            environment="test",
            auction_enabled=True,
            auction_database_url=dsn,
        )


@pytest.mark.parametrize(
    ("bad_dsn", "secret_marker"),
    [
        ("not_a_valid_dsn_super_secret_token", "super_secret_token"),
        (
            "postgresql://auction:SUPER_SECRET_PW_999@[bad-ipv6/auction",
            "SUPER_SECRET_PW_999",
        ),
        (
            "postgresql://auction:SUPER_SECRET_SURROGATE_PW_\ud800@db.example/auction",
            "SUPER_SECRET_SURROGATE_PW",
        ),
        (
            # libpq percent-decodes %ff into a byte that is not UTF-8.
            "postgresql://auction:SUPER_SECRET_BYTE_PW_%ff@db.example/auction",
            "SUPER_SECRET_BYTE_PW",
        ),
    ],
    ids=["bad_dsn", "bad_ipv6", "lone_surrogate", "percent_encoded_non_utf8"],
)
def test_auction_database_url_rejects_malformed_libpq_and_hides_value(
    bad_dsn: str,
    secret_marker: str,
) -> None:
    with pytest.raises(ValidationError) as exc_info:
        Settings(
            _env_file=None,
            environment="test",
            auction_enabled=True,
            auction_database_url=bad_dsn,
        )
    assert "valid libpq connection string" in str(exc_info.value)
    assert secret_marker not in str(exc_info.value)
    inner_error = exc_info.value.errors()[0]["ctx"]["error"]
    assert isinstance(inner_error, ValueError)
    assert inner_error.__cause__ is None
    assert inner_error.__context__ is None
    assert secret_marker not in str(inner_error)
    assert type(inner_error) is ValueError
    assert secret_marker not in repr(inner_error)
    assert secret_marker.encode() not in b"".join(
        value if isinstance(value, bytes) else str(value).encode()
        for value in vars(inner_error).values()
    )


@pytest.mark.parametrize("env_name", ["test", "local", "worker", "production"])
@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql://auction:pw@db.example/auction?sslmode=verify-ca&sslrootcert=system",
        "postgresql://auction:pw@db.example/auction?sslmode=require&sslrootcert=system",
        "postgresql://auction:pw@db.example/auction?sslmode=disable&sslrootcert=system",
        "postgresql://auction:pw@db.example/auction?sslrootcert=system",
        "host=db.example dbname=auction user=auction sslmode=verify-ca sslrootcert=system",
    ],
)
def test_auction_refuses_sslrootcert_system_without_verify_full(
    env_name: str,
    dsn: str,
) -> None:
    kwargs = (
        {"environment": env_name}
        if env_name in {"local", "test"}
        else _deployed_env_kwargs(env_name)
    )
    with pytest.raises(ValidationError, match="sslrootcert=system requires sslmode=verify-full"):
        Settings(
            _env_file=None,
            auction_enabled=True,
            auction_database_url=dsn,
            **kwargs,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql://auction:static-pw@db.example/auction",
        "host=db.example dbname=auction user=auction password=static-pw",
        "postgresql://auction@db.example/auction?password=static-pw",
    ],
)
def test_auction_gcp_iam_refuses_static_password_in_url(dsn: str) -> None:
    with pytest.raises(ValidationError, match="must not include a static password"):
        Settings(
            _env_file=None,
            environment="test",
            auction_enabled=True,
            auction_database_auth="gcp-iam",
            auction_database_url=dsn,
        )
    # Without a static password, gcp-iam is accepted.
    ok_cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_auth="gcp-iam",
        auction_database_url="postgresql://auction@db.example/auction",
    )
    assert ok_cfg.auction_database_auth == "gcp-iam"


@pytest.mark.parametrize("env_name", ["local", "LOCAL", "test", "TEST"])
@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql://postgres@127.0.0.1:54329/postgres",
        "postgresql://postgres@127.0.0.1:54329/postgres?sslmode=disable",
        "postgresql://postgres@127.0.0.1:54329/postgres?sslmode=require",
        "postgresql://postgres@127.0.0.1:54329/postgres?sslmode=verify-ca",
        "postgresql://postgres@127.0.0.1:54329/postgres?sslmode=verify-full",
    ],
)
def test_auction_database_url_sslmode_in_local_and_test(env_name: str, dsn: str) -> None:
    cfg = Settings(
        _env_file=None,
        environment=env_name,
        auction_enabled=True,
        auction_database_url=dsn,
    )
    assert cfg.auction_enabled is True
    assert cfg.auction_database_url == dsn


@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql://auction:pw@db.example/auction?sslmode=verify-ca&sslrootcert=/etc/ssl/ca.pem",
        "postgresql://auction:pw@db.example/auction?sslmode=verify-full&sslrootcert=/etc/ssl/ca.pem",
        "host=db.example port=5432 dbname=auction user=auction sslmode=verify-ca sslrootcert=/etc/ssl/ca.pem",
        "host=db.example port=5432 dbname=auction user=auction sslmode=verify-full sslrootcert=system",
    ],
)
@pytest.mark.parametrize(
    "env_name",
    ["worker", "WORKER", "canary", "CANARY", "production", "PRODUCTION"],
)
def test_auction_deployed_environments_accept_verify_ca_and_verify_full(
    dsn: str,
    env_name: str,
) -> None:
    cfg = Settings(
        _env_file=None,
        **_deployed_env_kwargs(env_name, auction_enabled=True, auction_database_url=dsn),
    )
    assert cfg.auction_enabled is True
    assert cfg.auction_database_url == dsn


@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql://auction:pw@db.example/auction?sslmode=verify-ca",
        "postgresql://auction:pw@db.example/auction?sslmode=verify-full",
    ],
)
@pytest.mark.parametrize("env_name", ["worker", "canary", "production"])
def test_auction_deployed_environments_accept_ca_pem_authority(
    dsn: str,
    env_name: str,
) -> None:
    cfg = Settings(
        _env_file=None,
        **_deployed_env_kwargs(
            env_name,
            auction_enabled=True,
            auction_database_url=dsn,
            auction_database_ca_pem=_TEST_CA_PEM_1,
        ),
    )
    assert cfg.auction_enabled is True
    assert cfg.auction_database_ca_pem == _TEST_CA_PEM_1


@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql://auction:pw@db.example/auction?sslmode=verify-ca&sslrootcert=/etc/ssl/ca.pem",
        "postgresql://auction:pw@db.example/auction?sslmode=verify-full&sslrootcert=/etc/ssl/ca.pem",
    ],
)
def test_auction_production_internal_accepts_verify_ca_and_verify_full(dsn: str) -> None:
    cfg = Settings(
        _env_file=None,
        **_production_internal_kwargs(auction_enabled=True, auction_database_url=dsn),
    )
    assert cfg.auction_enabled is True
    assert cfg.auction_database_url == dsn


@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql://auction:pw@db.example/auction?sslmode=verify-ca",
        "postgresql://auction:pw@db.example/auction?sslmode=verify-full",
        "host=db.example dbname=auction user=auction sslmode=verify-full",
    ],
)
@pytest.mark.parametrize("env_name", ["worker", "canary", "production"])
def test_auction_deployed_environments_refuse_missing_certificate_authority(
    dsn: str,
    env_name: str,
) -> None:
    with pytest.raises(ValidationError, match="sslrootcert or TR_AUCTION_DATABASE_CA_PEM"):
        Settings(
            _env_file=None,
            **_deployed_env_kwargs(
                env_name,
                auction_enabled=True,
                auction_database_url=dsn,
            ),
        )


_SOCKET_DESTINATION_DSNS = [
    # A Unix socket directory as the host, as key/value pairs and as a URI.
    "host=/var/run/postgresql dbname=auction user=auction sslmode=verify-full sslrootcert=/etc/ssl/ca.pem",
    "postgresql://auction@%2Fvar%2Frun%2Fpostgresql/auction?sslmode=verify-full&sslrootcert=/etc/ssl/ca.pem",
    # No host at all: libpq's default destination is a Unix socket.
    "dbname=auction user=auction sslmode=verify-full sslrootcert=/etc/ssl/ca.pem",
    "postgresql:///auction?sslmode=verify-ca&sslrootcert=/etc/ssl/ca.pem",
    # An abstract socket.
    "host=@auction dbname=auction user=auction sslmode=verify-full sslrootcert=/etc/ssl/ca.pem",
    # Several destinations, one of them a socket or left empty.
    "host=db.example,/var/run/postgresql dbname=auction user=auction sslmode=verify-full sslrootcert=/etc/ssl/ca.pem",
    "host=db.example, dbname=auction user=auction sslmode=verify-full sslrootcert=/etc/ssl/ca.pem",
    "host=/var/run/postgresql,/run/pg hostaddr=10.0.0.5, dbname=auction user=auction sslmode=verify-ca sslrootcert=/etc/ssl/ca.pem",
]


@pytest.mark.parametrize("dsn", _SOCKET_DESTINATION_DSNS)
@pytest.mark.parametrize("env_name", ["worker", "canary", "production"])
def test_auction_deployed_environments_refuse_socket_destinations(
    dsn: str,
    env_name: str,
) -> None:
    """libpq makes no TLS handshake on a Unix socket, so a deployed environment that
    asked for a verified certificate would silently get none."""
    with pytest.raises(ValidationError, match="must name a TCP host for every destination"):
        Settings(
            _env_file=None,
            **_deployed_env_kwargs(
                env_name,
                auction_enabled=True,
                auction_database_url=dsn,
            ),
        )
    # The same connection string with a CA given by setting instead of by sslrootcert.
    without_rootcert = dsn.replace(" sslrootcert=/etc/ssl/ca.pem", "").replace(
        "&sslrootcert=/etc/ssl/ca.pem", ""
    )
    assert "sslrootcert" not in without_rootcert
    with pytest.raises(ValidationError, match="must name a TCP host for every destination"):
        Settings(
            _env_file=None,
            **_deployed_env_kwargs(
                env_name,
                auction_enabled=True,
                auction_database_url=without_rootcert,
                auction_database_ca_pem=_TEST_CA_PEM_1,
            ),
        )


@pytest.mark.parametrize(
    "dsn",
    [
        "hostaddr=10.0.0.5 dbname=auction user=auction sslmode=verify-ca sslrootcert=/etc/ssl/ca.pem",
        "host=db.example hostaddr=10.0.0.5 dbname=auction user=auction sslmode=verify-full sslrootcert=/etc/ssl/ca.pem",
        "host=db1.example,db2.example dbname=auction user=auction sslmode=verify-full sslrootcert=/etc/ssl/ca.pem",
        "host=/var/run/postgresql,db2.example hostaddr=10.0.0.5, dbname=auction user=auction sslmode=verify-ca sslrootcert=/etc/ssl/ca.pem",
        "postgresql://auction@db1.example:5432,db2.example:5432/auction?sslmode=verify-full&sslrootcert=/etc/ssl/ca.pem",
    ],
)
@pytest.mark.parametrize("env_name", ["worker", "canary", "production"])
def test_auction_deployed_environments_accept_tcp_by_address_and_several_hosts(
    dsn: str,
    env_name: str,
) -> None:
    cfg = Settings(
        _env_file=None,
        **_deployed_env_kwargs(env_name, auction_enabled=True, auction_database_url=dsn),
    )
    assert cfg.auction_database_url == dsn


@pytest.mark.parametrize("env_name", ["local", "test"])
@pytest.mark.parametrize("dsn", _SOCKET_DESTINATION_DSNS)
def test_auction_local_and_test_accept_socket_destinations(env_name: str, dsn: str) -> None:
    cfg = Settings(
        _env_file=None,
        environment=env_name,
        auction_enabled=True,
        auction_database_url=dsn,
    )
    assert cfg.auction_database_url == dsn


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({}, False),
        ({"host": ""}, False),
        ({"host": "db.example"}, True),
        ({"host": " db.example "}, True),
        ({"host": "/var/run/postgresql"}, False),
        ({"host": " /var/run/postgresql"}, False),
        ({"host": "@auction"}, False),
        ({"hostaddr": "10.0.0.5"}, True),
        ({"host": "/var/run/postgresql", "hostaddr": "10.0.0.5"}, True),
        ({"host": "db1.example,db2.example"}, True),
        ({"host": "db1.example,"}, False),
        ({"host": ",db2.example"}, False),
        ({"host": "db1.example,/run/pg"}, False),
        ({"host": "db1.example", "hostaddr": "10.0.0.5,"}, False),
        ({"host": "db1.example,/run/pg", "hostaddr": ",10.0.0.6"}, True),
        ({"host": "/run/pg,db2.example", "hostaddr": ",10.0.0.6"}, False),
    ],
)
def test_auction_dsn_destinations_are_tcp(params: dict[str, str], expected: bool) -> None:
    assert auction_dsn_destinations_are_tcp(params) is expected


@pytest.mark.parametrize("env_name", ["test", "local", "worker", "canary", "production"])
def test_auction_refuses_both_sslrootcert_and_ca_pem(env_name: str) -> None:
    dsn = "postgresql://auction:pw@db.example/auction?sslmode=verify-full&sslrootcert=/etc/ssl/ca.pem"
    kwargs = (
        {"environment": env_name}
        if env_name in {"local", "test"}
        else _deployed_env_kwargs(env_name)
    )
    with pytest.raises(ValidationError, match="must not both be set"):
        Settings(
            _env_file=None,
            auction_enabled=True,
            auction_database_url=dsn,
            auction_database_ca_pem=_TEST_CA_PEM_1,
            **kwargs,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    "pem",
    [
        _TEST_CA_PEM_1,
        _TEST_CA_PEM_1.strip(),
        _TEST_CA_PEM_1.replace("\n", "\r\n"),
        _TEST_CA_PEM_BUNDLE,
        # Adjacent blocks with no newline between END and BEGIN normalize to have a newline.
        _TEST_CA_PEM_1.strip() + _TEST_CA_PEM_2.strip(),
    ],
    ids=["single", "stripped", "crlf", "bundle", "adjacent_no_newline"],
)
def test_auction_ca_pem_accepts_valid_certificates_and_stays_in_repr(pem: str) -> None:
    normalized = validate_auction_ca_pem(pem)
    assert normalized.endswith("\n")
    assert "-----END CERTIFICATE----------BEGIN CERTIFICATE-----" not in normalized
    # OpenSSL accepts the validated PEM bundle directly.
    ctx = ssl.create_default_context()
    ctx.load_verify_locations(cadata=normalized)
    cfg = Settings(_env_file=None, environment="test", auction_database_ca_pem=pem)
    assert cfg.auction_database_ca_pem == normalized
    assert "BEGIN CERTIFICATE" in repr(cfg)
    assert "auction_database_ca_pem" not in SERVICE_SURFACE_SECRET_OWNERS


def _insert_into_pem_body(pem: str, insertion: str) -> str:
    lines = pem.splitlines()
    assert lines[0] == "-----BEGIN CERTIFICATE-----"
    assert lines[-1] == "-----END CERTIFICATE-----"
    body = lines[1:-1]
    assert len(body) >= 2
    mutated_body = [body[0][:16] + insertion + body[0][16:], *body[1:]]
    return "\n".join([lines[0], *mutated_body, lines[-1]]) + "\n"


@pytest.mark.parametrize(
    "insertion",
    [
        "\u00a0",
        "\n\n",
        "\n   \n",
        "\x0c",
    ],
    ids=["nbsp", "blank_line", "whitespace_only_line", "form_feed"],
)
def test_auction_ca_pem_reencodes_non_canonical_whitespace_to_canonical_ascii_pem(
    insertion: str,
) -> None:
    mutated = _insert_into_pem_body(_TEST_CA_PEM_1, insertion)
    returned = validate_auction_ca_pem(mutated)
    assert returned == _TEST_CA_PEM_1
    assert returned.isascii()

    ssl.create_default_context().load_verify_locations(cadata=returned)

    ca_path = service_mod._write_ca_pem_tempfile(mutated)
    try:
        assert Path(ca_path).read_text(encoding="utf-8") == _TEST_CA_PEM_1
        ssl.create_default_context().load_verify_locations(cafile=ca_path)
    finally:
        os.unlink(ca_path)


def test_auction_ca_pem_canonical_roundtrip_and_two_cert_order() -> None:
    # Already canonical single and pair come back unchanged.
    assert validate_auction_ca_pem(_TEST_CA_PEM_1) == _TEST_CA_PEM_1
    canonical_pair = _TEST_CA_PEM_1 + _TEST_CA_PEM_2
    assert validate_auction_ca_pem(canonical_pair) == canonical_pair

    # Two certificates in either order come back as canonical blocks in the same order.
    dirty_1 = _insert_into_pem_body(_TEST_CA_PEM_1, "\n\n")
    dirty_2 = _insert_into_pem_body(_TEST_CA_PEM_2, "\x0c")
    assert validate_auction_ca_pem(dirty_1 + "\n\n" + dirty_2) == _TEST_CA_PEM_1 + _TEST_CA_PEM_2
    assert validate_auction_ca_pem(dirty_2 + "\n" + dirty_1) == _TEST_CA_PEM_2 + _TEST_CA_PEM_1
    ssl.create_default_context().load_verify_locations(
        cadata=validate_auction_ca_pem(dirty_1 + "\n\n" + dirty_2)
    )


@pytest.mark.parametrize(
    "bad_pem",
    [
        "not a certificate at all",
        _fake_private_key_pem(),
        _fake_private_key_pem("RSA "),
        _fake_private_key_pem("EC "),
        "-----BEGIN CERTIFICATE-----\nMIIBIjANBgkq\n",
        "MIIBIjANBgkq\n-----END CERTIFICATE-----\n",
        "-----BEGIN CERTIFICATE-----\n-----END CERTIFICATE-----\n",
        "-----BEGIN CERTIFICATE-----\n   \n-----END CERTIFICATE-----\n",
        "-----BEGIN CERTIFICATE-----\n***not-base64***\n-----END CERTIFICATE-----\n",
        # Valid base64 bytes that are NOT an X.509 certificate.
        "-----BEGIN CERTIFICATE-----\neA==\n-----END CERTIFICATE-----\n",
        (
            "-----BEGIN CERTIFICATE-----\n"
            "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAtestcertbodyone12345\n"
            "-----END CERTIFICATE-----\n"
        ),
        _TEST_CA_PEM_1 + "\n-----BEGIN CERTIFICATE-----\neA==\n-----END CERTIFICATE-----\n",
        _TEST_CA_PEM_1 + _fake_private_key_pem(),
        _TEST_CA_PEM_1 + "-----BEGIN CERTIFICATE-----\ntruncated",
        "junk\n" + _TEST_CA_PEM_1,
    ],
    ids=[
        "plain_text",
        "private_key",
        "rsa_private_key",
        "ec_private_key",
        "missing_end",
        "missing_begin",
        "empty_block",
        "whitespace_block",
        "bad_base64",
        "single_byte_not_x509",
        "fake_pem_not_x509",
        "valid_plus_not_x509",
        "valid_plus_private_key",
        "valid_plus_truncated",
        "leading_junk",
    ],
)
def test_auction_ca_pem_rejects_keys_truncated_and_malformed_values(bad_pem: str) -> None:
    with pytest.raises(ValueError, match="TR_AUCTION_DATABASE_CA_PEM"):
        validate_auction_ca_pem(bad_pem)
    with pytest.raises(ValidationError, match="TR_AUCTION_DATABASE_CA_PEM"):
        Settings(_env_file=None, environment="test", auction_database_ca_pem=bad_pem)


@pytest.mark.parametrize("auth", ["password", "gcp-iam"])
def test_auction_ca_pem_writes_one_private_tempfile_passes_sslrootcert_and_removes_on_close(
    auth: str,
) -> None:
    dsn = "host=127.0.0.1 port=1 dbname=auction user=auction sslmode=verify-full"
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=dsn,
        auction_database_auth=auth,  # type: ignore[arg-type]
        auction_database_ca_pem=_TEST_CA_PEM_BUNDLE,
    )
    expected_iam_token = "fake-iam-token-value"  # noqa: S105
    service = build_auction_service(
        cfg,
        store=InMemoryStore(),
        token_provider=(lambda: expected_iam_token) if auth == "gcp-iam" else None,
    )
    ca_path: str | None = None
    try:
        assert service._book_pool is not None
        assert not hasattr(service, "_lock_pool")
        assert isinstance(service._book_pool.kwargs, dict)
        book_cert = service._book_pool.kwargs.get("sslrootcert")
        assert isinstance(book_cert, str) and book_cert
        ca_path = book_cert
        assert ca_path not in service._book_pool.conninfo
        assert cfg.auction_database_url == dsn
        assert ca_path not in cfg.auction_database_url

        # Mode is 0600 and content matches normalized PEM.
        st = os.stat(ca_path)
        assert stat.S_IMODE(st.st_mode) == 0o600
        assert Path(ca_path).read_text(encoding="utf-8") == validate_auction_ca_pem(
            _TEST_CA_PEM_BUNDLE
        )

        # Verify sslrootcert reaches psycopg's connect() keyword arguments.
        seen_kwargs: dict[str, Any] = {}

        class _FakeConn:
            _pool: Any = None
            pgconn: Any = None

            @classmethod
            def connect(cls, conninfo: str, **kwargs: Any) -> _FakeConn:
                assert ca_path is not None and ca_path not in conninfo
                seen_kwargs.update(kwargs)
                return cls()

        service._book_pool.connection_class = _FakeConn  # type: ignore[assignment]
        service._book_pool._configure = None
        service._book_pool._connect()
        assert seen_kwargs["sslrootcert"] == ca_path
        if auth == "gcp-iam":
            assert seen_kwargs["password"] == expected_iam_token
    finally:
        service.close()
        service.close()  # idempotent after temp file removal

    assert ca_path is not None
    assert not os.path.exists(ca_path)


@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql://auction:secretpw@db.example/auction",
        "postgresql://auction:secretpw@db.example/auction?sslmode=disable",
        "postgresql://auction:secretpw@db.example/auction?sslmode=allow",
        "postgresql://auction:secretpw@db.example/auction?sslmode=prefer",
        "postgresql://auction:secretpw@db.example/auction?sslmode=require",
        "postgresql://auction:secretpw@db.example/auction?sslmode=VERIFY-FULL",
        "host=db.example dbname=auction user=auction password=secretpw sslmode=require",
        "host=db.example dbname=auction user=auction password=secretpw",
    ],
)
@pytest.mark.parametrize(
    "env_name",
    ["worker", "WORKER", "canary", "CANARY", "production", "PRODUCTION"],
)
def test_auction_deployed_environments_refuse_weak_or_missing_sslmode(
    dsn: str,
    env_name: str,
) -> None:
    with pytest.raises(ValidationError) as exc_info:
        Settings(
            _env_file=None,
            **_deployed_env_kwargs(
                env_name,
                auction_enabled=True,
                auction_database_url=dsn,
            ),
        )
    message = str(exc_info.value)
    assert "verify-ca" in message and "verify-full" in message
    assert "authenticated" in message
    assert "secretpw" not in message


# --- Step 2: Service construction, pools, IAM auth, and schema ---------------


@pytest.fixture(autouse=True)
def _reset_auction_singleton() -> Iterator[None]:
    reset_auction_service_for_tests()
    try:
        yield
    finally:
        reset_auction_service_for_tests()


@pytest.fixture(scope="module")
def pg_dsn() -> str:
    dsn = os.environ.get("TR_CONFORMANCE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set TR_CONFORMANCE_POSTGRES_DSN to test AuctionService against PostgreSQL")
    return dsn


@pytest.fixture(scope="module")
def admin_conn(pg_dsn: str) -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        yield conn


@pytest.fixture()
def scratch_schema(admin_conn: psycopg.Connection[Any]) -> Iterator[str]:
    schema = f"auction_service_test_{uuid.uuid4().hex}"
    try:
        yield schema
    finally:
        admin_conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))


@pytest.fixture()
def scratch_dsn(pg_dsn: str, admin_conn: psycopg.Connection[Any]) -> Iterator[str]:
    schema = f"auction_service_test_{uuid.uuid4().hex}"
    admin_conn.execute(f'CREATE SCHEMA "{schema}"')
    dsn = make_conninfo(pg_dsn, options=f"-c search_path={schema}")
    try:
        yield dsn
    finally:
        admin_conn.execute(f'DROP SCHEMA "{schema}" CASCADE')


def test_build_and_get_auction_service_raise_when_disabled_or_unconfigured() -> None:
    for disabled_dsn in (None, "host=127.0.0.1 port=1 dbname=auction user=u password=pw"):
        disabled = Settings(
            _env_file=None,
            environment="test",
            auction_enabled=False,
            auction_database_url=disabled_dsn,
        )
        with pytest.raises(AuctionUnavailable, match="token auction is disabled"):
            build_auction_service(disabled, store=InMemoryStore())
        with pytest.raises(AuctionUnavailable, match="token auction is disabled"):
            get_auction_service(disabled)

    unconfigured = Settings.model_construct(
        environment="test",
        auction_enabled=True,
        auction_database_url=None,
    )
    with pytest.raises(AuctionUnavailable, match="TR_AUCTION_DATABASE_URL is not configured"):
        build_auction_service(unconfigured, store=InMemoryStore())
    with pytest.raises(AuctionUnavailable, match="TR_AUCTION_DATABASE_URL is not configured"):
        get_auction_service(unconfigured)


def test_get_auction_service_checks_enabled_and_url_before_returning_cached_instance() -> None:
    valid = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
    )
    cached = get_auction_service(valid)
    assert get_auction_service(valid) is cached

    for disabled_dsn in (None, "host=127.0.0.1 port=1 dbname=auction user=u password=pw"):
        disabled = Settings(
            _env_file=None,
            environment="test",
            auction_enabled=False,
            auction_database_url=disabled_dsn,
        )
        with pytest.raises(AuctionUnavailable, match="token auction is disabled"):
            get_auction_service(disabled)

    for missing_url in (None, "", "   "):
        unconfigured = Settings.model_construct(
            environment="test",
            auction_enabled=True,
            auction_database_url=missing_url,
        )
        with pytest.raises(AuctionUnavailable, match="TR_AUCTION_DATABASE_URL is not configured"):
            get_auction_service(unconfigured)


def test_build_auction_service_creates_lazy_book_pool_without_connecting() -> None:
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
        auction_fee_bps=600,
        auction_grades="frontier,efficient",
        auction_pool_max_size=7,
    )
    service = build_auction_service(cfg, store=InMemoryStore())
    try:
        assert isinstance(service._book, AuctionBook)
        assert isinstance(service._worker, AuctionLedgerWorker)
        assert service.fee_bps == 600
        assert service.grades == ("frontier", "efficient")
        assert service._book_pool is not None
        assert not hasattr(service, "_lock_pool")
        # Sanitized ConnectionPool subclass wrapping psycopg_pool connect failures.
        assert type(service._book_pool) is _SanitizedConnectionPool
        assert isinstance(service._book_pool, ConnectionPool)
        assert service._book_pool._check is service_mod._check_pool_connection
        assert service._book_pool.closed is True
        assert service._book_pool.max_size == 7
        assert service._book_pool.timeout == DEFAULT_POOL_TIMEOUT_SECONDS == 10.0
        assert service._book._pool is service._book_pool
        assert service._worker._book is service._book
    finally:
        service.close()
        service.close()  # idempotent

    assert service._book_pool is not None
    with pytest.raises(PoolClosed):
        service._book_pool.getconn()
    with pytest.raises(AuctionUnavailable):
        service.apply_schema()
    with pytest.raises(AuctionUnavailable):
        service.tick()
    with pytest.raises(AuctionUnavailable):
        service.open()
    with pytest.raises(AuctionUnavailable):
        service.index_level("advanced")
    with pytest.raises(AuctionUnavailable):
        _ = service.book
    with pytest.raises(AuctionUnavailable):
        _ = service.worker


def test_check_pool_connection_sanitizes_driver_error_and_is_wired_on_both_pools(
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    marker = "CHECKOUT_CHECK_SECRET_MARKER_S5_3344"

    class _FailingCheckConn:
        autocommit = True

        def execute(self, _query: str) -> Any:
            raise psycopg.OperationalError(f"server closed connection password={marker}")

    # Direct wrapper check: raises sanitized AuctionPoolConnectionError with no cause/context/log leak.
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(AuctionPoolConnectionError) as exc_info:
            service_mod._check_pool_connection(_FailingCheckConn())  # type: ignore[arg-type]
    assert exc_info.value.error_type == "OperationalError"
    assert str(exc_info.value) == "exchange database connection failed (error_type=OperationalError)"
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert marker not in str(exc_info.value)

    captured = capsys.readouterr()
    combined = (
        caplog.text
        + "\n"
        + "\n".join(r.getMessage() for r in caplog.records)
        + "\n"
        + captured.out
        + "\n"
        + captured.err
    )
    assert marker not in combined
    assert all(r.exc_info is None and r.exc_text is None for r in caplog.records)

    # Both password and gcp-iam pools wire _check_pool_connection as their checkout check.
    pw_cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_auth="password",
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
    )
    iam_cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_auth="gcp-iam",
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=svc-account",
    )
    pw_svc = build_auction_service(pw_cfg, store=InMemoryStore())
    iam_svc = build_auction_service(
        iam_cfg,
        store=InMemoryStore(),
        token_provider=lambda: "unused-token",
    )
    try:
        for svc in (pw_svc, iam_svc):
            assert svc._book_pool is not None
            assert svc._book_pool._check is service_mod._check_pool_connection
            caplog.clear()
            with caplog.at_level(logging.DEBUG):
                with pytest.raises(AuctionPoolConnectionError) as pool_exc:
                    svc._book_pool._check(_FailingCheckConn())  # type: ignore[arg-type]
            assert pool_exc.value.error_type == "OperationalError"
            assert (
                str(pool_exc.value)
                == "exchange database connection failed (error_type=OperationalError)"
            )
            assert pool_exc.value.__cause__ is None
            assert pool_exc.value.__context__ is None
            assert marker not in caplog.text
    finally:
        pw_svc.close()
        iam_svc.close()


def test_build_auction_service_gcp_iam_uses_iam_pool_and_injectable_provider(
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[int] = []
    issued_tokens = [
        "gcp-iam-token-do-not-log-11111",
        "gcp-iam-token-do-not-log-22222",
    ]

    def fake_token_provider() -> str:
        idx = len(calls)
        calls.append(idx + 1)
        return issued_tokens[idx]

    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_auth="gcp-iam",
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=svc-account",
    )
    with caplog.at_level(logging.DEBUG):
        service = build_auction_service(
            cfg,
            store=InMemoryStore(),
            token_provider=fake_token_provider,
        )
        try:
            assert service._book_pool is not None
            assert type(service._book_pool) is _SanitizedIamTokenConnectionPool
            assert isinstance(service._book_pool, _IamTokenConnectionPool)
            assert service._book_pool._check is service_mod._check_pool_connection
            assert service._book_pool.closed is True
            assert service._book_pool.timeout == DEFAULT_POOL_TIMEOUT_SECONDS == 10.0
            assert calls == []

            # Verify _connect invokes token_provider once per new connection (two connections -> two calls).
            seen_passwords: list[str] = []

            class _FakeConn:
                _pool: Any = None
                pgconn: Any = None

                @classmethod
                def connect(cls, conninfo: str, **kwargs: Any) -> _FakeConn:
                    _ = conninfo
                    seen_passwords.append(str(kwargs["password"]))
                    return cls()

            service._book_pool.connection_class = _FakeConn  # type: ignore[assignment]
            service._book_pool._configure = None
            service._book_pool._connect()
            service._book_pool._connect()
            assert calls == [1, 2]
            assert seen_passwords == issued_tokens
        finally:
            service.close()

    for tok in issued_tokens:
        assert tok not in caplog.text


def test_gcp_iam_token_provider_caches_and_refreshes_within_five_minutes(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    now_box = [datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)]
    default_calls: list[list[str]] = []
    refresh_count = [0]

    class _FakeCreds:
        def __init__(self) -> None:
            self.token: str | None = None
            self.expiry: datetime | None = None

        def refresh(self, request: Any) -> None:
            refresh_count[0] += 1
            self.token = f"iam-access-token-{refresh_count[0]}"
            # Standard google.auth sets naive UTC expiry on first refresh,
            # and aware UTC expiry on later refresh to test both shapes.
            if refresh_count[0] == 1:
                self.expiry = (now_box[0] + timedelta(minutes=60)).replace(tzinfo=None)
            else:
                self.expiry = now_box[0] + timedelta(minutes=60)

    fake_creds = _FakeCreds()

    def fake_default(*, scopes: list[str]) -> tuple[_FakeCreds, str]:
        default_calls.append(list(scopes))
        return fake_creds, "test-project"

    import google.auth

    monkeypatch.setattr(google.auth, "default", fake_default)

    with caplog.at_level(logging.DEBUG):
        provider = _gcp_iam_token_provider(now_fn=lambda: now_box[0])
        # Construction is lazy: no Google call yet.
        assert default_calls == []
        assert refresh_count[0] == 0

        # First call loads ADC with sqlservice.login scope and refreshes.
        t1 = provider()
        assert t1 == "iam-access-token-1"
        assert default_calls == [[GCP_SQL_LOGIN_SCOPE]]
        assert refresh_count[0] == 1

        # 5m01s before expiry: cached token reused without refresh.
        now_box[0] = datetime(2026, 12, 5, 12, 54, 59, tzinfo=UTC)
        assert provider() == "iam-access-token-1"
        assert refresh_count[0] == 1

        # Exactly 5m00s before expiry: refreshes.
        now_box[0] = datetime(2026, 12, 5, 12, 55, 0, tzinfo=UTC)
        t2 = provider()
        assert t2 == "iam-access-token-2"
        assert refresh_count[0] == 2

        # 5m01s before aware expiry: still cached.
        now_box[0] = datetime(2026, 12, 5, 13, 49, 59, tzinfo=UTC)
        assert provider() == "iam-access-token-2"
        assert refresh_count[0] == 2

        # 4m59s before aware expiry: refreshes again.
        now_box[0] = datetime(2026, 12, 5, 13, 50, 1, tzinfo=UTC)
        assert provider() == "iam-access-token-3"
        assert refresh_count[0] == 3

        # Missing expiry (expiry=None) triggers refresh even when token is populated.
        fake_creds.expiry = None
        assert provider() == "iam-access-token-4"
        assert refresh_count[0] == 4

        # Explicit expired=True triggers refresh even when expiry is far in the future.
        fake_creds.expired = True  # type: ignore[attr-defined]
        assert provider() == "iam-access-token-5"
        assert refresh_count[0] == 5

    assert "iam-access-token-" not in caplog.text


def test_get_auction_service_returns_singleton_and_resets() -> None:
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
        auction_database_ca_pem=_TEST_CA_PEM_1,
    )
    first = get_auction_service(cfg)
    second = get_auction_service(cfg)
    assert first is second
    assert first._book_pool is not None
    ca_path = first._ca_cert_path
    assert isinstance(ca_path, str) and os.path.exists(ca_path)

    # Open the singleton before resetting so reset must close the pool and delete the CA file.
    first.open()
    assert first._book_pool.closed is False

    reset_auction_service_for_tests()
    assert first._book_pool.closed is True
    assert not os.path.exists(ca_path)
    with pytest.raises(AuctionUnavailable):
        first.open()
    with pytest.raises(AuctionUnavailable):
        _ = first.book
    with pytest.raises(AuctionUnavailable):
        _ = first.worker
    with pytest.raises(AuctionUnavailable):
        first.tick()
    with pytest.raises(AuctionUnavailable):
        first.apply_schema()
    with pytest.raises(AuctionUnavailable):
        first.index_level("advanced")

    third = get_auction_service(cfg)
    assert third is not first
    assert third._book_pool is not None and third._book_pool.closed is True


def test_build_auction_service_removes_ca_file_when_pool_creation_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created_paths: list[str] = []
    real_write_ca = service_mod._write_ca_pem_tempfile

    def _spy_write_ca(ca_pem: str) -> str:
        path = real_write_ca(ca_pem)
        created_paths.append(path)
        return path

    def _boom_make_pool(**_kwargs: object) -> Any:
        raise RuntimeError("pool creation exploded")

    monkeypatch.setattr(service_mod, "_write_ca_pem_tempfile", _spy_write_ca)
    monkeypatch.setattr(service_mod, "_make_pool", _boom_make_pool)

    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
        auction_database_ca_pem=_TEST_CA_PEM_1,
    )
    with pytest.raises(RuntimeError, match="pool creation exploded"):
        build_auction_service(cfg, store=InMemoryStore())

    assert len(created_paths) == 1
    assert not os.path.exists(created_paths[0])


@pytest.mark.parametrize("auth", ["password", "gcp-iam"])
@pytest.mark.parametrize("ca_cert_path", [None, "/etc/ssl/ca.pem"])
def test_make_pool_turns_gssapi_encryption_off_so_that_sslmode_decides(
    monkeypatch: pytest.MonkeyPatch,
    auth: str,
    ca_cert_path: str | None,
) -> None:
    """GSSAPI encryption would replace TLS and skip the certificate check, so the
    option every connection is opened with must be ``disable``, over the URL's."""
    opened: list[dict[str, Any]] = []

    def _fake_connect(conninfo: str = "", **kwargs: Any) -> Any:
        opened.append(conninfo_to_dict(conninfo, **{k: v for k, v in kwargs.items() if k in {"gssencmode", "sslrootcert"}}))
        raise psycopg.OperationalError("not a real connection")

    pool = service_mod._make_pool(
        dsn="host=db.example dbname=auction user=auction sslmode=verify-full gssencmode=require",
        auth=auth,
        schema="auction",
        max_size=1,
        name=f"gss-{auth}",
        token_provider=(lambda: "token") if auth == "gcp-iam" else None,
        ca_cert_path=ca_cert_path,
    )
    monkeypatch.setattr(pool.connection_class, "connect", _fake_connect)
    with pytest.raises(service_mod.AuctionPoolConnectionError):
        pool._connect(timeout=1.0)
    assert [o["gssencmode"] for o in opened] == ["disable"]
    assert [o["sslmode"] for o in opened] == ["verify-full"]
    assert [o.get("sslrootcert") for o in opened] == [ca_cert_path]


@pytest.mark.parametrize("auth", ["password", "gcp-iam"])
def test_make_pool_sets_utc_and_the_exchange_schema_on_real_sessions_for_both_auth_modes(
    pg_dsn: str,
    scratch_schema: str,
    auth: str,
) -> None:
    """Both pool classes must run the session set-up on every physical connection.

    The connection asks for a non-UTC session zone through ``options``, so the
    zone can only read UTC if the pool's ``configure`` callback ran. With
    ``gcp-iam`` the password comes from the token provider alone.
    """
    params = conninfo_to_dict(pg_dsn)
    static_password = params.pop("password", None)
    if auth == "password" and static_password is not None:
        params["password"] = static_password
    dsn = make_conninfo(**params, options="-c TimeZone=America/Los_Angeles")
    provided: list[str] = []

    def _token_provider() -> str:
        # The scratch server has no IAM login: its own password, if it has one,
        # stands in for the token.
        provided.append("token")
        return str(static_password) if static_password is not None else "unused-token"

    pool = service_mod._make_pool(
        dsn=dsn,
        auth=auth,
        schema=scratch_schema,
        max_size=1,
        name=f"session-setup-{auth}",
        token_provider=_token_provider if auth == "gcp-iam" else None,
    )
    try:
        pool.open(wait=True, timeout=10.0)
        with pool.connection() as conn:
            zone = conn.execute("SHOW TimeZone").fetchone()
            search_path = conn.execute("SHOW search_path").fetchone()
        assert zone is not None and zone[0] == "UTC"
        assert search_path is not None and search_path[0] in {scratch_schema, f'"{scratch_schema}"'}
    finally:
        pool.close()
    assert (provided != []) is (auth == "gcp-iam")


def test_service_book_and_worker_open_lazy_pool_on_first_use_against_real_db(
    pg_dsn: str,
    scratch_schema: str,
) -> None:
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades="advanced",
    )
    setup = build_auction_service(cfg, store=InMemoryStore())
    try:
        setup.apply_schema()
    finally:
        setup.close()

    # First use via .book opens the lazy pool without calling open()/apply_schema()/tick().
    svc_book = build_auction_service(cfg, store=InMemoryStore())
    try:
        assert svc_book._book_pool is not None and svc_book._book_pool.closed is True
        grade = svc_book.book.get_grade("advanced")
        assert grade is not None and grade.grade == "advanced"
        assert svc_book._book_pool.closed is False
    finally:
        svc_book.close()

    # First use via .worker opens the lazy pool without calling open()/apply_schema()/tick().
    svc_worker = build_auction_service(cfg, store=InMemoryStore())
    try:
        assert svc_worker._book_pool is not None and svc_worker._book_pool.closed is True
        drain_rep = svc_worker.worker.drain(limit=10)
        assert drain_rep.applied == 0
        assert svc_worker._book_pool.closed is False
    finally:
        svc_worker.close()


def test_service_open_and_tick_do_not_create_missing_schema(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
    scratch_schema: str,
) -> None:
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades="advanced",
    )
    service = build_auction_service(cfg, store=InMemoryStore())
    try:
        service.open()
        assert (
            admin_conn.execute(
                "SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname = %s",
                [scratch_schema],
            ).fetchone()
            is None
        )
        report = service.tick(budget_seconds=10.0, clock=_FakeClock())
        assert report.all_failed is True
        assert (
            admin_conn.execute(
                "SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname = %s",
                [scratch_schema],
            ).fetchone()
            is None
        )
    finally:
        service.close()


def test_service_works_with_reserved_word_schema_user(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
) -> None:
    admin_conn.execute('DROP SCHEMA IF EXISTS "user" CASCADE')
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema="user",
        auction_grades="advanced",
    )
    service = build_auction_service(cfg, store=InMemoryStore())
    try:
        applied = service.apply_schema()
        assert applied.schema == "user"
        assert applied.schema_created is True
        assert applied.added_grades == ("advanced",)
        assert service._book_pool is not None
        with service._book_pool.connection() as conn:
            sp_row = conn.execute("SELECT current_schemas(false)").fetchone()
            tz_row = conn.execute("SHOW TIME ZONE").fetchone()
            assert sp_row == (["user"],)
            assert tz_row == ("UTC",)
        report = service.tick(budget_seconds=10.0, clock=_FakeClock())
        assert report.error_count == 0
        assert report.rounds[0].outcome is RoundOutcome.NO_TRADE
    finally:
        service.close()
        admin_conn.execute('DROP SCHEMA IF EXISTS "user" CASCADE')


def test_replacement_connection_after_pg_terminate_backend_keeps_search_path_and_utc(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
    scratch_schema: str,
) -> None:
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades="advanced",
        auction_pool_max_size=1,
    )
    service = build_auction_service(cfg, store=InMemoryStore())
    try:
        service.apply_schema()
        assert service._book_pool is not None
        with service._book_pool.connection() as conn:
            pid1_row = conn.execute("SELECT pg_backend_pid()").fetchone()
            assert pid1_row is not None
            pid1 = int(pid1_row[0])
            assert conn.execute("SHOW TIME ZONE").fetchone() == ("UTC",)
            assert conn.execute("SELECT current_schemas(false)").fetchone() == ([scratch_schema],)

        # Terminate the idle pooled backend from an independent admin connection.
        terminated = admin_conn.execute(
            "SELECT pg_terminate_backend(%s, 5000)",
            [pid1],
        ).fetchone()
        assert terminated == (True,)

        # The next checkout replaces the terminated connection and configures UTC + search_path.
        with service._book_pool.connection() as conn2:
            pid2_row = conn2.execute("SELECT pg_backend_pid()").fetchone()
            assert pid2_row is not None
            assert int(pid2_row[0]) != pid1
            assert conn2.execute("SHOW TIME ZONE").fetchone() == ("UTC",)
            assert conn2.execute("SELECT current_schemas(false)").fetchone() == ([scratch_schema],)
    finally:
        service.close()


def test_second_tick_on_same_service_restarts_drain_at_cursor_zero() -> None:
    class _HaltedBook:
        def run_round(
            self,
            grade: str,
            *,
            index_level: int | None = None,
            once_per_minute: bool = False,
        ) -> RoundResult:
            _ = (grade, index_level, once_per_minute)
            return RoundResult(
                round=None,
                halted=True,
                expired_order_ids=(),
                grants=(),
                self_match_blocked=(),
            )

        def lapse_grants(
            self,
            *,
            offered_max_age_seconds: int,
            limit: int = DEFAULT_LAPSE_LIMIT,
        ) -> LapseResult:
            _ = (offered_max_age_seconds, limit)
            return LapseResult(grants=(), has_more=False)

    clock = _FakeClock(start=100.0)
    worker = _FakeDrainWorker(
        [
            _FakeDrainPass(applied=2, next_after_outbox_id=100),
            _FakeDrainPass(applied=3, next_after_outbox_id=200),
            _FakeDrainPass(applied=1, next_after_outbox_id=None),
        ],
        on_call=lambda _limit, _cursor: clock.advance(20.0),
    )
    svc = _make_tick_service(_HaltedBook(), worker, grades=("advanced",))

    # First tick stops after one drain call (cursor 0 -> 100) because budget=15s is exhausted.
    rep1 = svc.tick(budget_seconds=15.0, clock=clock)
    assert rep1.ledger.calls == 1
    assert rep1.ledger.budget_exhausted is True
    assert rep1.ledger.reached_end is False
    assert worker.calls == [(DEFAULT_DRAIN_LIMIT, 0)]

    # Second tick on the SAME AuctionService instance must start again at cursor 0, NOT 100.
    rep2 = svc.tick(budget_seconds=100.0, clock=clock)
    assert rep2.ledger.calls == 2
    assert rep2.ledger.reached_end is True
    assert rep2.ledger.budget_exhausted is False
    assert worker.calls == [
        (DEFAULT_DRAIN_LIMIT, 0),
        (DEFAULT_DRAIN_LIMIT, 0),
        (DEFAULT_DRAIN_LIMIT, 200),
    ]


def test_service_opens_lazily_sets_utc_and_applies_schema_idempotently(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
    scratch_schema: str,
) -> None:
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades="advanced,professional,efficient",
    )
    service = build_auction_service(cfg, store=InMemoryStore())
    try:
        # Building made no connection and did not create or apply the schema.
        assert service._book_pool is not None
        assert service._book_pool.closed is True
        exists_before = admin_conn.execute(
            "SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname = %s",
            [scratch_schema],
        ).fetchone()
        assert exists_before is None

        first_report = service.apply_schema()
        assert re.fullmatch(r"[0-9a-f]{12}", first_report.book_id) is not None
        assert first_report == SchemaApplyReport(
            schema=scratch_schema,
            schema_created=True,
            added_grades=("advanced", "professional", "efficient"),
            book_id=first_report.book_id,
        )
        assert service._book_pool.closed is False

        # Tables land in the configured schema and never in public.
        expected_tables = {
            "auction_grades",
            "auction_offers",
            "auction_orders",
            "auction_clears",
            "auction_grants",
            "auction_ledger_outbox",
            "auction_events",
            "auction_book_identity",
        }
        in_schema = {
            row[0]
            for row in admin_conn.execute(
                "SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = %s",
                [scratch_schema],
            ).fetchall()
        }
        in_public = {
            row[0]
            for row in admin_conn.execute(
                "SELECT tablename FROM pg_catalog.pg_tables "
                "WHERE schemaname = 'public' AND tablename LIKE 'auction_%'"
            ).fetchall()
        }
        assert expected_tables <= in_schema
        assert in_public == set()

        # Second call is safe, does not recreate the schema, adds nothing, and keeps book_id.
        assert service.apply_schema() == SchemaApplyReport(
            schema=scratch_schema,
            schema_created=False,
            added_grades=(),
            book_id=first_report.book_id,
        )

        # Session timezone is UTC and search_path contains only the configured schema.
        with service._book_pool.connection() as conn:
            tz_row = conn.execute("SHOW TIME ZONE").fetchone()
            ts_row = conn.execute("SELECT clock_timestamp()").fetchone()
            sp_row = conn.execute("SELECT current_schemas(false)").fetchone()
            assert tz_row is not None and tz_row[0] == "UTC"
            assert ts_row is not None and ts_row[0].utcoffset() == timedelta(0)
            assert sp_row is not None and sp_row[0] == [scratch_schema]
    finally:
        service.close()

    # Adding a fourth configured grade against the existing schema inserts only the missing one.
    cfg_with_frontier = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades="frontier,advanced,professional,efficient",
    )
    service2 = build_auction_service(cfg_with_frontier, store=InMemoryStore())
    try:
        assert service2.apply_schema() == SchemaApplyReport(
            schema=scratch_schema,
            schema_created=False,
            added_grades=("frontier",),
            book_id=first_report.book_id,
        )
        assert service2.apply_schema() == SchemaApplyReport(
            schema=scratch_schema,
            schema_created=False,
            added_grades=(),
            book_id=first_report.book_id,
        )
    finally:
        service2.close()


def test_closed_service_after_real_use_refuses_further_calls_with_auction_unavailable(
    pg_dsn: str,
    scratch_schema: str,
) -> None:
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades="advanced",
    )
    service = build_auction_service(cfg, store=InMemoryStore())
    try:
        assert service._book_pool is not None and service._book_pool.closed is True
        service.apply_schema()
        assert service._book_pool.closed is False
        report = service.tick(budget_seconds=40.0, clock=_FakeClock())
        assert report.error_count == 0
    finally:
        service.close()
        service.close()  # idempotent

    assert service._book_pool is not None and service._book_pool.closed is True
    with pytest.raises(AuctionUnavailable):
        service.apply_schema()
    with pytest.raises(AuctionUnavailable):
        service.tick(budget_seconds=40.0, clock=_FakeClock())
    with pytest.raises(AuctionUnavailable):
        service.open()
    with pytest.raises(AuctionUnavailable):
        _ = service.book
    with pytest.raises(AuctionUnavailable):
        _ = service.worker


def test_apply_schema_one_time_create_grant_workflow_with_dedicated_role(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
) -> None:
    suffix = uuid.uuid4().hex[:16]
    role = f"auction_role_test_{suffix}"
    schema = f"auction_service_test_{suffix}"
    password = secrets.token_urlsafe(24)

    db_row = admin_conn.execute("SELECT current_database()").fetchone()
    assert db_row is not None
    current_db = str(db_row[0])

    base_params = conninfo_to_dict(pg_dsn)
    base_params["user"] = role
    base_params["password"] = password
    role_dsn = make_conninfo(**base_params)

    admin_conn.execute(
        sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
            sql.Identifier(role),
            sql.Literal(password),
        )
    )
    services: list[AuctionService] = []
    try:
        cfg = Settings(
            _env_file=None,
            environment="test",
            auction_enabled=True,
            auction_database_url=role_dsn,
            auction_database_schema=schema,
            auction_grades="advanced,efficient",
        )

        # Without CREATE ON DATABASE, a missing schema fails with a clear message
        # explaining the one-time grant, without leaking the connection string.
        svc_denied = build_auction_service(cfg, store=InMemoryStore())
        services.append(svc_denied)
        with pytest.raises(PermissionError) as exc_info:
            svc_denied.apply_schema()
        err_msg = str(exc_info.value)
        assert "lend" in err_msg or "grant" in err_msg.lower()
        assert "once" in err_msg.lower()
        assert password not in err_msg
        assert role_dsn not in err_msg
        svc_denied.close()

        # Lend CREATE ON DATABASE once: apply_schema creates the schema owned by the role.
        admin_conn.execute(
            sql.SQL("GRANT CREATE ON DATABASE {} TO {}").format(
                sql.Identifier(current_db),
                sql.Identifier(role),
            )
        )
        svc_first = build_auction_service(cfg, store=InMemoryStore())
        services.append(svc_first)
        first = svc_first.apply_schema()
        assert re.fullmatch(r"[0-9a-f]{12}", first.book_id) is not None
        assert first == SchemaApplyReport(
            schema=schema,
            schema_created=True,
            added_grades=("advanced", "efficient"),
            book_id=first.book_id,
        )
        svc_first.close()

        # Revoke CREATE ON DATABASE: apply_schema must STILL succeed on the existing schema.
        admin_conn.execute(
            sql.SQL("REVOKE CREATE ON DATABASE {} FROM {}").format(
                sql.Identifier(current_db),
                sql.Identifier(role),
            )
        )
        svc_second = build_auction_service(cfg, store=InMemoryStore())
        services.append(svc_second)
        second = svc_second.apply_schema()
        assert second == SchemaApplyReport(
            schema=schema,
            schema_created=False,
            added_grades=(),
            book_id=first.book_id,
        )

        # Role can still add a table in its own schema, and is refused one in public.
        assert svc_second._book_pool is not None
        with svc_second._book_pool.connection() as conn:
            with conn.transaction():
                conn.execute("CREATE TABLE role_probe_allowed (id integer)")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                with conn.transaction():
                    conn.execute("CREATE TABLE public.role_probe_denied (id integer)")
        own_table = admin_conn.execute(
            "SELECT schemaname FROM pg_catalog.pg_tables WHERE tablename = 'role_probe_allowed' "
            "AND schemaname = %s",
            [schema],
        ).fetchone()
        assert own_table == (schema,)
        svc_second.close()
    finally:
        for svc in services:
            svc.close()
        admin_conn.execute(
            sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema))
        )
        admin_conn.execute(
            sql.SQL("DROP OWNED BY {} CASCADE").format(sql.Identifier(role))
        )
        admin_conn.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


# --- Step 3: Grade index level lookup ----------------------------------------


class _OpenFence:
    """Stand-in fence that always reports an open book."""

    def check(self) -> FenceReport:
        return FenceReport(outcome=FenceOutcome.OPEN, book_mark=1, ledger_mark=1)

    def require_verified(self) -> None:
        return None


def _index_only_service(*, max_age_days: int = 7) -> AuctionService:
    return AuctionService(
        book=None,  # type: ignore[arg-type]
        worker=None,  # type: ignore[arg-type]
        fence=_OpenFence(),
        fee_bps=550,
        grades=("advanced", "professional", "efficient"),
        index_max_age_days=max_age_days,
    )


def test_index_level_reads_all_four_grades_from_real_token_index_shape(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Build a patched module mirroring the exact shape of content/token_index.py.
    patched = SimpleNamespace(
        AS_OF=real_token_index.AS_OF,
        AS_OF_ISO="2026-12-02",
        QUOTES={
            "ALL": {"label": "NYTE Token Index", "value": 320, "change_7d": 8.3},
            "AAA": {"label": "AAA Frontier", "value": 1922, "change_7d": 6.7},
            "A": {"label": "A Advanced", "value": 981.5, "change_7d": 10.7},
            "B": {"label": "B Professional", "value": 133, "change_7d": -4.9},
            "C": {"label": "C Efficient", "value": 32.125, "change_7d": 0.0},
        },
    )
    monkeypatch.setattr(service_mod, "token_index", patched)
    # Also confirm real module still carries all expected quote codes.
    assert set(GRADE_INDEX_CODES.values()) <= set(real_token_index.QUOTES)

    svc = _index_only_service(max_age_days=7)
    with caplog.at_level(logging.WARNING):
        assert svc.index_level("frontier", today=date(2026, 12, 5)) == 1_922_000_000
        assert svc.index_level("advanced", today=date(2026, 12, 5)) == 981_500_000
        assert svc.index_level("professional", today=date(2026, 12, 5)) == 133_000_000
        assert svc.index_level("efficient", today=date(2026, 12, 5)) == 32_125_000
    assert caplog.records == []


@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [
        (1, 1_000_000),
        (133, 133_000_000),
        (133.15, 133_150_000),
        (0.0000015, 2),  # 1.5 -> 2 (half up)
        (0.0000025, 3),  # 2.5 -> 3 (half up, NOT half-to-even 2)
        (0.0000005, 1),  # 0.5 -> 1 (minimum valid level)
        (1_000_000, MAX_INDEX_LEVEL),
        (1_000_000.0000004, MAX_INDEX_LEVEL),
    ],
)
def test_index_level_int_float_and_half_up_rounding(
    monkeypatch: pytest.MonkeyPatch,
    raw_value: int | float,
    expected: int,
) -> None:
    patched = SimpleNamespace(
        AS_OF_ISO="2026-12-05",
        QUOTES={"B": {"value": raw_value}},
    )
    monkeypatch.setattr(service_mod, "token_index", patched)

    svc = _index_only_service(max_age_days=7)
    result = svc.index_level("professional", today=date(2026, 12, 5))
    assert type(result) is int
    assert result == expected


def test_index_level_age_boundary_on_both_sides(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    patched = SimpleNamespace(
        AS_OF_ISO="2026-12-01",
        QUOTES={"A": {"value": 500}},
    )
    monkeypatch.setattr(service_mod, "token_index", patched)
    svc = _index_only_service(max_age_days=7)

    # Exactly max_age_days old -> valid, no warning.
    with caplog.at_level(logging.WARNING):
        assert svc.index_level("advanced", today=date(2026, 12, 8)) == 500_000_000
    assert caplog.records == []

    # One day older than max_age_days -> None and exactly one WARNING.
    with caplog.at_level(logging.WARNING):
        assert svc.index_level("advanced", today=date(2026, 12, 9)) is None
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "reason=stale_index" in warnings[0].getMessage()

    # One day in the future (age_days == -1) is still allowed; two days in the future is refused.
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert svc.index_level("advanced", today=date(2026, 11, 30)) == 500_000_000
    assert caplog.records == []

    with caplog.at_level(logging.WARNING):
        assert svc.index_level("advanced", today=date(2026, 11, 29)) is None
    future_warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(future_warnings) == 1
    assert "reason=future_date" in future_warnings[0].getMessage()


@pytest.mark.parametrize(
    ("grade", "module_attrs", "expected_reason"),
    [
        ("nonexistent", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": 100}}}, "unknown_grade"),
        ("advanced", {"AS_OF_ISO": None, "QUOTES": {"A": {"value": 100}}}, "invalid_as_of"),
        ("advanced", {"AS_OF_ISO": "not-a-date", "QUOTES": {"A": {"value": 100}}}, "invalid_as_of"),
        ("advanced", {"AS_OF_ISO": "2026-02-30", "QUOTES": {"A": {"value": 100}}}, "invalid_as_of"),
        ("advanced", {"AS_OF_ISO": "20261205", "QUOTES": {"A": {"value": 100}}}, "invalid_as_of"),
        ("advanced", {"AS_OF_ISO": 20261205, "QUOTES": {"A": {"value": 100}}}, "invalid_as_of"),
        ("advanced", {"AS_OF_ISO": "2099-01-01", "QUOTES": {"A": {"value": 100}}}, "future_date"),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": None}, "missing_quotes"),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {}}, "missing_quote"),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": "not-a-dict"}}, "missing_quote"),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {}}}, "missing_quote"),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": None}}}, "missing_value"),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": True}}}, "bool_value"),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": False}}}, "bool_value"),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": "100"}}}, "not_a_number"),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": [100]}}}, "not_a_number"),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": float("nan")}}}, "out_of_range"),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": float("inf")}}}, "out_of_range"),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": float("-inf")}}}, "out_of_range"),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": 0}}}, "out_of_range"),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": -10}}}, "out_of_range"),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": 0.0000004}}}, "out_of_range"),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": 1_000_000.0000005}}}, "out_of_range"),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": 1_000_001}}}, "out_of_range"),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": 1e300}}}, "out_of_range"),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": 10**400}}}, "out_of_range"),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": 10**5000}}}, "out_of_range"),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": -(10**400)}}}, "out_of_range"),
    ],
)
def test_index_level_returns_none_and_logs_one_warning_for_every_bad_input(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    grade: str,
    module_attrs: dict[str, object],
    expected_reason: str,
) -> None:
    monkeypatch.setattr(service_mod, "token_index", SimpleNamespace(**module_attrs))
    svc = _index_only_service(max_age_days=7)

    with caplog.at_level(logging.WARNING):
        result = svc.index_level(grade, today=date(2026, 12, 5))

    assert result is None
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert f"reason={expected_reason}" in warnings[0].getMessage()


def test_tick_with_stale_or_missing_index_runs_round_with_no_index_level(
    book_env: tuple[AuctionBook, ConnectionPool[Any], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    book, _, _ = book_env
    worker = _FakeDrainWorker([_FakeDrainPass(next_after_outbox_id=None)])
    service = _make_tick_service(book, worker, grades=("advanced",))
    service.apply_schema()

    db_now = [datetime(2030, 5, 1, 12, 0, 0, tzinfo=UTC)]
    monkeypatch.setattr(book_mod, "_clock_timestamp", lambda _conn: db_now[0])

    # Fixed offer and both a fixed order and a pegged order.
    book.place_offer(
        offer_id="off-fixed",
        grade="advanced",
        owner="seller-idx",
        provider="prov-idx",
        model="m/idx",
        limit_price=20_000_000,
        max_concurrency=10,
    )
    book.resume_offer("off-fixed")

    book.place_order(
        order_id="ord-fixed",
        grade="advanced",
        owner="buyer-idx",
        batch_id="batch-fixed",
        limit_price=40_000_000,
        quantity=2,
        hold_microdollars=1_000_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-fixed", refused=False)

    book.place_order(
        order_id="ord-pegged",
        grade="advanced",
        owner="buyer-idx",
        batch_id="batch-pegged",
        limit_price=50_000_000,
        limit_bps=10_000,
        quantity=3,
        hold_microdollars=1_000_000,
        lifetime_seconds=3600,
    )
    book.record_hold_result("ord-pegged", refused=False)

    # 1. Stale index -> round runs with index_level=None: fixed order clears, pegged sits out.
    monkeypatch.setattr(
        service_mod,
        "token_index",
        SimpleNamespace(AS_OF_ISO="2020-01-01", QUOTES={"A": {"value": 100}}),
    )
    db_now[0] = datetime(2030, 5, 1, 12, 1, 0, tzinfo=UTC)
    report_stale = service.tick(budget_seconds=40.0, clock=_FakeClock())
    assert report_stale.error_count == 0
    r_stale = report_stale.rounds[0]
    assert r_stale.index_level is None
    assert r_stale.outcome is RoundOutcome.CLEARED
    assert r_stale.volume == 2
    pegged_after_stale = book.get_order("ord-pegged")
    assert pegged_after_stale is not None and pegged_after_stale.state.open == 3

    # 2. Missing index quote -> round runs with index_level=None: pegged order still sits out.
    monkeypatch.setattr(
        service_mod,
        "token_index",
        SimpleNamespace(AS_OF_ISO=datetime.now(UTC).date().isoformat(), QUOTES={}),
    )
    db_now[0] = datetime(2030, 5, 1, 12, 2, 0, tzinfo=UTC)
    report_missing = service.tick(budget_seconds=40.0, clock=_FakeClock())
    assert report_missing.error_count == 0
    r_missing = report_missing.rounds[0]
    assert r_missing.index_level is None
    assert r_missing.outcome is RoundOutcome.NO_TRADE
    pegged_after_missing = book.get_order("ord-pegged")
    assert pegged_after_missing is not None and pegged_after_missing.state.open == 3


# --- Step 4: The market tick -------------------------------------------------


@dataclass(frozen=True)
class _FakeDrainPass:
    applied: int = 0
    refused: int = 0
    failed: int = 0
    next_after_outbox_id: int | None = None


class _FakeDrainWorker:
    def __init__(
        self,
        passes: list[_FakeDrainPass | Exception],
        *,
        on_call: Callable[[int, int], None] | None = None,
    ) -> None:
        self._passes = list(passes)
        self._on_call = on_call
        self.calls: list[tuple[int, int]] = []

    def drain(
        self,
        *,
        limit: int = 100,
        after_outbox_id: int = 0,
    ) -> _FakeDrainPass:
        self.calls.append((limit, after_outbox_id))
        if self._on_call is not None:
            self._on_call(limit, after_outbox_id)
        if not self._passes:
            return _FakeDrainPass(next_after_outbox_id=None)
        nxt = self._passes.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def __call__(self) -> float:
        return self.now


@pytest.fixture()
def book_env(scratch_dsn: str) -> Iterator[tuple[AuctionBook, ConnectionPool[Any], str]]:
    pool = ConnectionPool(
        conninfo=scratch_dsn,
        min_size=1,
        max_size=4,
        open=True,
    )
    book = AuctionBook(pool)
    try:
        book.apply_schema()
        yield book, pool, scratch_dsn
    finally:
        pool.close()


def _make_tick_service(
    book: Any,
    worker: _FakeDrainWorker,
    *,
    fence: TickFence | None = None,
    grades: tuple[str, ...] = ("advanced", "professional", "efficient"),
    offered_grant_max_age_seconds: int = 180,
) -> AuctionService:
    return AuctionService(
        book=book,
        worker=worker,
        fence=fence if fence is not None else _OpenFence(),
        fee_bps=550,
        grades=grades,
        index_max_age_days=7,
        offered_grant_max_age_seconds=offered_grant_max_age_seconds,
    )


def test_tick_on_empty_market(
    book_env: tuple[AuctionBook, ConnectionPool[Any], str],
) -> None:
    book, _, _ = book_env
    worker = _FakeDrainWorker([_FakeDrainPass(next_after_outbox_id=None)])
    service = _make_tick_service(book, worker)
    assert service.apply_schema().added_grades == ("advanced", "professional", "efficient")

    clock = _FakeClock(10.0)
    report = service.tick(budget_seconds=40.0, clock=clock)

    assert isinstance(report, TickReport)
    with pytest.raises(dataclasses.FrozenInstanceError):
        report.error_count = 99  # type: ignore[misc]
    assert report.error_count == 0
    assert report.has_errors is False
    assert report.all_failed is False
    assert [r.grade for r in report.rounds] == ["advanced", "professional", "efficient"]
    assert all(r.outcome is RoundOutcome.NO_TRADE for r in report.rounds)
    assert all(r.price is None and r.volume == 0 for r in report.rounds)
    assert report.sweep.lapsed_grants == 0
    assert report.sweep.calls == 1
    assert report.sweep.more_remain is False
    assert report.sweep.budget_exhausted is False
    assert report.sweep.error_type is None
    assert report.ledger.applied == 0
    assert report.ledger.calls == 1
    assert report.ledger.reached_end is True
    assert report.ledger.budget_exhausted is False
    assert report.ledger.error_type is None
    assert worker.calls == [(DEFAULT_DRAIN_LIMIT, 0)]

    serialized = json.dumps(report.as_dict(), sort_keys=True)
    assert json.loads(serialized)["error_count"] == 0


def test_tick_clears_round_reports_price_and_volume_without_leaking_identities(
    book_env: tuple[AuctionBook, ConnectionPool[Any], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    book, _, _ = book_env
    monkeypatch.setattr(
        service_mod,
        "token_index",
        SimpleNamespace(
            AS_OF_ISO=datetime.now(UTC).date().isoformat(),
            QUOTES={"A": {"value": 981}, "B": {"value": 133}},
        ),
    )
    worker = _FakeDrainWorker(
        [_FakeDrainPass(applied=2, refused=1, failed=0, next_after_outbox_id=None)]
    )
    service = _make_tick_service(book, worker, grades=("advanced", "professional"))
    service.apply_schema()

    seller_ws = "ws-seller-private-identity-99"
    buyer_ws = "ws-buyer-private-identity-88"
    offer_id = "off-private-identity-77"
    order_id = "ord-private-identity-66"
    batch_id = "batch-private-identity-55"

    book.place_offer(
        offer_id=offer_id,
        grade="advanced",
        owner=seller_ws,
        provider="prov-secret",
        model="m/large",
        limit_price=30_000_000,
        max_concurrency=10,
    )
    book.resume_offer(offer_id)

    buyer_limit = 77_777_777
    hold = order_hold_microdollars(buyer_limit, [(100_000, 10_000)] * 4)
    book.place_order(
        order_id=order_id,
        grade="advanced",
        owner=buyer_ws,
        batch_id=batch_id,
        limit_price=buyer_limit,
        quantity=4,
        hold_microdollars=hold,
        lifetime_seconds=3600,
        on_deadline=OnDeadline.SPOT,
    )
    book.record_hold_result(order_id, refused=False)

    report = service.tick(budget_seconds=40.0, clock=_FakeClock())

    assert report.error_count == 0
    adv, pro = report.rounds
    assert adv.grade == "advanced"
    assert adv.outcome is RoundOutcome.CLEARED
    assert adv.price == 30_000_000
    assert adv.volume == 4
    assert adv.grants == 1
    assert adv.index_level == 981_000_000
    assert pro.grade == "professional"
    assert pro.outcome is RoundOutcome.NO_TRADE
    assert report.ledger.applied == 2
    assert report.ledger.refused == 1
    assert report.ledger.reached_end is True

    # Nothing in the report names an order, offer, workspace, batch, or individual order limit.
    rendered = json.dumps(report.as_dict(), sort_keys=True)
    for forbidden in (seller_ws, buyer_ws, offer_id, order_id, batch_id, str(buyer_limit)):
        assert forbidden not in rendered


def test_tick_reports_halted_and_refused_grades(
    book_env: tuple[AuctionBook, ConnectionPool[Any], str],
) -> None:
    book, _, scratch_dsn = book_env
    worker = _FakeDrainWorker([_FakeDrainPass(next_after_outbox_id=None)])
    service = _make_tick_service(book, worker, grades=("advanced", "professional", "efficient"))
    service.apply_schema()
    book.halt_grade("advanced", "maintenance")

    # Hold the row lock on "professional" in a second connection so run_round raises ConflictError.
    with psycopg.connect(scratch_dsn, autocommit=False) as blocker:
        blocker.execute(
            "SELECT grade FROM auction_grades WHERE grade = %s FOR NO KEY UPDATE",
            ["professional"],
        )
        report = service.tick(budget_seconds=40.0, clock=_FakeClock())
        blocker.rollback()

    assert report.error_count == 0
    adv, pro, eff = report.rounds
    assert adv.outcome is RoundOutcome.HALTED
    assert adv.refused_reason is RoundRefusedReason.HALTED
    assert pro.outcome is RoundOutcome.REFUSED
    assert pro.refused_reason is RoundRefusedReason.CONFLICT
    assert eff.outcome is RoundOutcome.NO_TRADE


def test_tick_isolates_grade_error_and_continues_to_next_grade(
    book_env: tuple[AuctionBook, ConnectionPool[Any], str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    book, _, _ = book_env
    worker = _FakeDrainWorker([_FakeDrainPass(next_after_outbox_id=None)])
    service = _make_tick_service(book, worker, grades=("advanced", "professional"))
    service.apply_schema()

    class _ExplodingGradeBook:
        def __init__(self, inner: AuctionBook) -> None:
            self._inner = inner

        def run_round(
            self,
            grade: str,
            *,
            index_level: int | None = None,
            once_per_minute: bool = False,
        ) -> RoundResult:
            if grade == "advanced":
                raise RuntimeError("synthetic round failure")
            return self._inner.run_round(
                grade,
                index_level=index_level,
                once_per_minute=once_per_minute,
            )

        def lapse_grants(
            self,
            *,
            offered_max_age_seconds: int,
            limit: int = DEFAULT_LAPSE_LIMIT,
        ) -> LapseResult:
            return self._inner.lapse_grants(
                offered_max_age_seconds=offered_max_age_seconds,
                limit=limit,
            )

    wrapped_service = _make_tick_service(
        _ExplodingGradeBook(book),
        worker,
        grades=("advanced", "professional"),
    )
    with caplog.at_level(logging.ERROR):
        report = wrapped_service.tick(budget_seconds=40.0, clock=_FakeClock())

    assert report.error_count == 1
    assert report.has_errors is True
    assert report.all_failed is False
    adv, pro = report.rounds
    assert adv.outcome is RoundOutcome.ERROR
    assert adv.error_type == "RuntimeError"
    assert pro.outcome is RoundOutcome.NO_TRADE
    assert report.sweep.calls == 1
    assert report.ledger.calls == 1
    assert all(r.exc_info is None for r in caplog.records)
    assert "synthetic round failure" not in caplog.text
    assert any(
        "auction_tick.round_error grade=advanced error_type=RuntimeError where=" in r.getMessage()
        for r in caplog.records
    )


def test_tick_sweep_loops_while_has_more_and_respects_budget(
    book_env: tuple[AuctionBook, ConnectionPool[Any], str],
) -> None:
    book, pool, _ = book_env
    worker = _FakeDrainWorker([_FakeDrainPass(next_after_outbox_id=None)])
    service = _make_tick_service(book, worker, grades=("advanced",), offered_grant_max_age_seconds=60)
    service.apply_schema()

    # Create 5 offered grants and age all 5 past 60 seconds.
    book.place_offer(
        offer_id="off-sweep",
        grade="advanced",
        owner="seller-sweep",
        provider="p-sweep",
        model="m-sweep",
        limit_price=20,
        max_concurrency=20,
    )
    book.resume_offer("off-sweep")
    for idx in range(5):
        oid = f"ord-sweep-{idx}"
        book.place_order(
            order_id=oid,
            grade="advanced",
            owner="buyer-sweep",
            batch_id=f"b-sweep-{idx}",
            limit_price=50,
            quantity=1,
            hold_microdollars=100,
            lifetime_seconds=3600,
        )
        book.record_hold_result(oid, refused=False)

    initial_round = book.run_round("advanced")
    assert len(initial_round.grants) == 5
    with pool.connection() as conn, conn.transaction():
        conn.execute("UPDATE auction_grants SET created_at = now() - interval '120 seconds'")

    # Wrap book so each lapse_grants call uses limit=2 against real PostgreSQL,
    # forcing 3 batched calls (2 + 2 + 1) while checking DEFAULT_LAPSE_LIMIT was passed.
    seen_limits: list[tuple[int, int]] = []

    class _SmallBatchSweepBook:
        def __init__(self, inner: AuctionBook) -> None:
            self._inner = inner

        def run_round(
            self,
            grade: str,
            *,
            index_level: int | None = None,
            once_per_minute: bool = False,
        ) -> RoundResult:
            return self._inner.run_round(
                grade,
                index_level=index_level,
                once_per_minute=once_per_minute,
            )

        def lapse_grants(
            self,
            *,
            offered_max_age_seconds: int,
            limit: int = DEFAULT_LAPSE_LIMIT,
        ) -> LapseResult:
            seen_limits.append((offered_max_age_seconds, limit))
            return self._inner.lapse_grants(
                offered_max_age_seconds=offered_max_age_seconds,
                limit=2,
            )

    svc = _make_tick_service(
        _SmallBatchSweepBook(book),
        worker,
        grades=("advanced",),
        offered_grant_max_age_seconds=60,
    )
    report = svc.tick(budget_seconds=40.0, clock=_FakeClock())

    assert report.error_count == 0
    assert seen_limits == [(60, DEFAULT_LAPSE_LIMIT)] * 3
    assert report.sweep.calls == 3
    assert report.sweep.lapsed_grants == 5
    assert report.sweep.more_remain is False
    assert report.sweep.budget_exhausted is False

    # Case 2 (mid-sweep cutoff): the 5 lapsed orders returned to open; re-clear them into 5
    # offered grants, age them, and advance the clock by 20s per lapse_grants call with
    # budget_seconds=35.0 -> stops after 2 calls (4 lapsed, 1 remaining).
    second_round = book.run_round("advanced")
    assert len(second_round.grants) == 5
    with pool.connection() as conn, conn.transaction():
        conn.execute(
            "UPDATE auction_grants SET created_at = now() - interval '120 seconds' "
            "WHERE status = 'offered'"
        )

    advancing_clock = _FakeClock(start=500.0)
    mid_limits: list[tuple[int, int]] = []

    class _SlowBatchSweepBook:
        def __init__(self, inner: AuctionBook) -> None:
            self._inner = inner

        def run_round(
            self,
            grade: str,
            *,
            index_level: int | None = None,
            once_per_minute: bool = False,
        ) -> RoundResult:
            return self._inner.run_round(
                grade,
                index_level=index_level,
                once_per_minute=once_per_minute,
            )

        def lapse_grants(
            self,
            *,
            offered_max_age_seconds: int,
            limit: int = DEFAULT_LAPSE_LIMIT,
        ) -> LapseResult:
            mid_limits.append((offered_max_age_seconds, limit))
            advancing_clock.advance(20.0)
            return self._inner.lapse_grants(
                offered_max_age_seconds=offered_max_age_seconds,
                limit=2,
            )

    mid_worker = _FakeDrainWorker([_FakeDrainPass(next_after_outbox_id=None)])
    svc_mid = _make_tick_service(
        _SlowBatchSweepBook(book),
        mid_worker,
        grades=("advanced",),
        offered_grant_max_age_seconds=60,
    )
    mid_report = svc_mid.tick(budget_seconds=35.0, clock=advancing_clock)

    assert mid_report.error_count == 0
    assert mid_limits == [(60, DEFAULT_LAPSE_LIMIT)] * 2
    assert mid_report.sweep.calls == 2
    assert mid_report.sweep.lapsed_grants == 4
    assert mid_report.sweep.more_remain is True
    assert mid_report.sweep.budget_exhausted is True
    assert mid_report.ledger.calls == 0
    assert mid_report.ledger.budget_exhausted is True
    assert mid_worker.calls == []
    with pool.connection() as conn:
        remaining = conn.execute(
            "SELECT count(*) FROM auction_grants WHERE status = 'offered'"
        ).fetchone()
    assert remaining == (1,)


def test_tick_drain_follows_cursor_to_end_and_stops_at_budget(
    book_env: tuple[AuctionBook, ConnectionPool[Any], str],
) -> None:
    book, _, _ = book_env
    # Case 1: drain follows cursor 0 -> 10 -> 25 -> None.
    worker_full = _FakeDrainWorker(
        [
            _FakeDrainPass(applied=3, refused=1, failed=0, next_after_outbox_id=10),
            _FakeDrainPass(applied=4, refused=0, failed=1, next_after_outbox_id=25),
            _FakeDrainPass(applied=1, refused=0, failed=0, next_after_outbox_id=None),
        ]
    )
    svc = _make_tick_service(book, worker_full, grades=("advanced",))
    svc.apply_schema()

    report_full = svc.tick(budget_seconds=40.0, clock=_FakeClock())
    assert worker_full.calls == [(100, 0), (100, 10), (100, 25)]
    assert report_full.ledger.applied == 8
    assert report_full.ledger.refused == 1
    assert report_full.ledger.failed == 1
    assert report_full.error_count == 1
    assert report_full.has_errors is True
    assert report_full.all_failed is False
    assert "skipped" not in report_full.as_dict()["ledger"]
    assert report_full.ledger.calls == 3
    assert report_full.ledger.reached_end is True
    assert report_full.ledger.budget_exhausted is False

    # Case 2: drain stops when fake clock hits budget mid-cursor.
    clock = _FakeClock(start=1000.0)
    worker_budgeted = _FakeDrainWorker(
        [
            _FakeDrainPass(applied=5, next_after_outbox_id=100),
            _FakeDrainPass(applied=6, next_after_outbox_id=200),
            _FakeDrainPass(applied=7, next_after_outbox_id=None),
        ],
        on_call=lambda _limit, _cursor: clock.advance(20.0),
    )
    svc_budgeted = _make_tick_service(book, worker_budgeted, grades=("advanced",))
    report_budgeted = svc_budgeted.tick(budget_seconds=35.0, clock=clock)

    # First call advances to +20s (<35), second call advances to +40s (>=35), third skipped.
    assert worker_budgeted.calls == [(100, 0), (100, 100)]
    assert report_budgeted.ledger.applied == 11
    assert report_budgeted.ledger.calls == 2
    assert report_budgeted.ledger.reached_end is False
    assert report_budgeted.ledger.budget_exhausted is True


def test_tick_rounds_never_skipped_for_budget_while_sweep_and_drain_stop(
    book_env: tuple[AuctionBook, ConnectionPool[Any], str],
) -> None:
    book, _, _ = book_env
    clock = _FakeClock(start=50.0)
    worker = _FakeDrainWorker([_FakeDrainPass(applied=1, next_after_outbox_id=None)])
    svc_init = _make_tick_service(book, worker, grades=("advanced", "professional"))
    svc_init.apply_schema()

    class _SlowRoundBook:
        def __init__(self, inner: AuctionBook) -> None:
            self._inner = inner

        def run_round(
            self,
            grade: str,
            *,
            index_level: int | None = None,
            once_per_minute: bool = False,
        ) -> RoundResult:
            clock.advance(25.0)
            return self._inner.run_round(
                grade,
                index_level=index_level,
                once_per_minute=once_per_minute,
            )

        def lapse_grants(
            self,
            *,
            offered_max_age_seconds: int,
            limit: int = DEFAULT_LAPSE_LIMIT,
        ) -> LapseResult:
            raise AssertionError("sweep should have stopped before calling book")

    svc = _make_tick_service(
        _SlowRoundBook(book),
        worker,
        grades=("advanced", "professional"),
    )
    report = svc.tick(budget_seconds=40.0, clock=clock)

    assert [r.grade for r in report.rounds] == ["advanced", "professional"]
    assert all(r.outcome is RoundOutcome.NO_TRADE for r in report.rounds)
    assert report.sweep.calls == 0
    assert report.sweep.budget_exhausted is True
    assert report.ledger.calls == 0
    assert report.ledger.budget_exhausted is True
    assert report.ledger.reached_end is False
    assert worker.calls == []
    assert report.all_failed is False


def test_tick_sweep_exception_does_not_stop_ledger_drain(
    book_env: tuple[AuctionBook, ConnectionPool[Any], str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    book, _, _ = book_env
    worker = _FakeDrainWorker([_FakeDrainPass(applied=3, next_after_outbox_id=None)])
    svc_init = _make_tick_service(book, worker, grades=("advanced",))
    svc_init.apply_schema()

    class _FailingSweepBook:
        def __init__(self, inner: AuctionBook) -> None:
            self._inner = inner

        def run_round(
            self,
            grade: str,
            *,
            index_level: int | None = None,
            once_per_minute: bool = False,
        ) -> RoundResult:
            return self._inner.run_round(
                grade,
                index_level=index_level,
                once_per_minute=once_per_minute,
            )

        def lapse_grants(
            self,
            *,
            offered_max_age_seconds: int,
            limit: int = DEFAULT_LAPSE_LIMIT,
        ) -> LapseResult:
            raise RuntimeError("sweep exploded")

    svc = _make_tick_service(_FailingSweepBook(book), worker, grades=("advanced",))
    with caplog.at_level(logging.ERROR):
        report = svc.tick(budget_seconds=40.0, clock=_FakeClock())

    assert report.error_count == 1
    assert report.all_failed is False
    assert report.rounds[0].outcome is RoundOutcome.NO_TRADE
    assert report.sweep.error_type == "RuntimeError"
    assert report.ledger.applied == 3
    assert report.ledger.reached_end is True
    assert worker.calls == [(100, 0)]
    assert all(r.exc_info is None for r in caplog.records)
    assert "sweep exploded" not in caplog.text
    assert any(
        "auction_tick.sweep_error error_type=RuntimeError where=" in r.getMessage()
        for r in caplog.records
    )


def test_tick_all_parts_failing_sets_all_failed_and_base_exception_propagates() -> None:
    class _AlwaysFailingBook:
        def book_id(self) -> str:
            raise RuntimeError("db down")

        def run_round(
            self,
            grade: str,
            *,
            index_level: int | None = None,
            once_per_minute: bool = False,
        ) -> RoundResult:
            _ = (grade, index_level, once_per_minute)
            raise RuntimeError("db down")

        def lapse_grants(
            self,
            *,
            offered_max_age_seconds: int,
            limit: int = DEFAULT_LAPSE_LIMIT,
        ) -> LapseResult:
            raise RuntimeError("db down")

    # 1. Exchange-DB outage: real AuctionLedgerWorker raises from drain() when book_id/pending fails.
    failing_book = _AlwaysFailingBook()
    real_worker_on_down_db = AuctionLedgerWorker(
        failing_book,  # type: ignore[arg-type]
        StoreAuctionLedger(InMemoryStore()),
    )
    svc = _make_tick_service(
        failing_book,
        real_worker_on_down_db,  # type: ignore[arg-type]
        grades=("advanced", "efficient"),
    )
    report = svc.tick(budget_seconds=40.0, clock=_FakeClock())

    assert report.error_count == 4
    assert report.has_errors is True
    assert report.all_failed is True
    assert report.ledger.error_type == "RuntimeError"

    # 2. Returned ledger failures (applied=0, refused=0, failed>0, error_type=None) count as
    #    failed for both error_count and all_failed; partial success (applied>0) is not all_failed.
    returned_fail_worker = _FakeDrainWorker(
        [_FakeDrainPass(applied=0, refused=0, failed=2, next_after_outbox_id=None)]
    )
    svc_ret_fail = _make_tick_service(
        failing_book,
        returned_fail_worker,
        grades=("advanced", "efficient"),
    )
    ret_fail_report = svc_ret_fail.tick(budget_seconds=40.0, clock=_FakeClock())
    assert ret_fail_report.error_count == 4
    assert ret_fail_report.has_errors is True
    assert ret_fail_report.all_failed is True
    assert ret_fail_report.ledger.error_type is None
    assert ret_fail_report.ledger.failed == 2

    partial_worker = _FakeDrainWorker(
        [_FakeDrainPass(applied=1, refused=0, failed=2, next_after_outbox_id=None)]
    )
    svc_partial = _make_tick_service(
        failing_book,
        partial_worker,
        grades=("advanced", "efficient"),
    )
    partial_report = svc_partial.tick(budget_seconds=40.0, clock=_FakeClock())
    assert partial_report.error_count == 4
    assert partial_report.has_errors is True
    assert partial_report.all_failed is False

    refused_worker = _FakeDrainWorker(
        [_FakeDrainPass(applied=0, refused=1, failed=2, next_after_outbox_id=None)]
    )
    svc_refused = _make_tick_service(
        failing_book,
        refused_worker,
        grades=("advanced", "efficient"),
    )
    refused_report = svc_refused.tick(budget_seconds=40.0, clock=_FakeClock())
    assert refused_report.error_count == 4
    assert refused_report.has_errors is True
    assert refused_report.all_failed is False

    class _KeyboardInterruptBook:
        def run_round(
            self,
            grade: str,
            *,
            index_level: int | None = None,
            once_per_minute: bool = False,
        ) -> RoundResult:
            _ = (grade, index_level, once_per_minute)
            raise KeyboardInterrupt

    svc_kb = _make_tick_service(
        _KeyboardInterruptBook(),
        _FakeDrainWorker([]),
        grades=("advanced",),
    )
    with pytest.raises(KeyboardInterrupt):
        svc_kb.tick(budget_seconds=40.0, clock=_FakeClock())


def test_tick_and_cli_with_real_worker_and_failing_credit_store(
    pg_dsn: str,
    scratch_schema: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Real book + real AuctionLedgerWorker + failing CreditStore:
    (i) rounds and sweep fail too -> all_failed, exit 1, no heartbeat;
    (ii) only ledger fails -> exit 0, heartbeat, ERROR report with error_count > 0;
    (iii) real worker order_errors are counted the same way."""

    class _DownCreditStore:
        def __init__(self) -> None:
            self._marks = InMemoryStore()

        def debit_workspace_guarded(
            self,
            workspace_id: str,
            amount_microdollars: int,
            event_id: str,
            *,
            kind: str,
            remember_refusal: bool = False,
        ) -> str:
            _ = (workspace_id, amount_microdollars, event_id, kind, remember_refusal)
            raise ConnectionError("credit store unreachable")

        def credit_workspace_once(
            self,
            workspace_id: str,
            amount_microdollars: int,
            event_id: str,
        ) -> bool:
            _ = (workspace_id, amount_microdollars, event_id)
            raise ConnectionError("credit store unreachable")

        def get_pool_book_mark(self, book_id: str) -> int | None:
            return self._marks.get_pool_book_mark(book_id)

        def put_pool_book_mark(self, book_id: str, mark: int) -> None:
            self._marks.put_pool_book_mark(book_id, mark)

        def get_pool_rounds_paused(self) -> bool:
            return self._marks.get_pool_rounds_paused()

        def put_pool_rounds_paused(self, paused: bool) -> None:
            self._marks.put_pool_rounds_paused(paused)

    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades="advanced",
    )
    service = build_auction_service(cfg, store=_DownCreditStore())
    try:
        assert isinstance(service.worker, AuctionLedgerWorker)
        service.apply_schema()
        service.book.place_order(
            order_id="ord-credit-down",
            grade="advanced",
            owner="ws-buyer-down",
            batch_id="batch-credit-down",
            limit_price=50_000_000,
            quantity=1,
            hold_microdollars=10_000,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
        )

        # (ii) Only the ledger fails: rounds & sweep succeed, worker returns failed=1 (does not raise).
        #      CLI logs report at ERROR with error_count > 0, records heartbeat, exits 0.
        heartbeats_only_ledger: list[str] = []
        with caplog.at_level(logging.INFO):
            rc_partial = tick_cli.main(
                ["--no-align"],
                settings=cfg,
                service=service,
                heartbeat=lambda name, *, settings: heartbeats_only_ledger.append(name),
            )
        assert rc_partial == 0
        assert heartbeats_only_ledger == ["job:auction-tick"]
        report_records = [
            r for r in caplog.records if r.getMessage().startswith("auction_tick.report ")
        ]
        assert len(report_records) == 1
        assert report_records[0].levelno == logging.ERROR
        parsed_partial = json.loads(
            report_records[0].getMessage().removeprefix("auction_tick.report ")
        )
        assert parsed_partial["error_count"] == 1
        assert parsed_partial["ledger"]["applied"] == 0
        assert parsed_partial["ledger"]["refused"] == 0
        assert parsed_partial["ledger"]["failed"] == 1
        assert parsed_partial["ledger"]["error_type"] is None
    finally:
        service.close()

    # (i) Rounds and sweep fail too while real worker returns failed=1 from the down credit store:
    #     all_failed is True, CLI exits 1, no heartbeat.
    caplog.clear()
    service2 = build_auction_service(cfg, store=_DownCreditStore())
    try:
        service2.open()
        real_book = service2.book

        class _FailingRoundSweepBook:
            def __getattr__(self, name: str) -> Any:
                return getattr(real_book, name)

            def run_round(
                self,
                grade: str,
                *,
                index_level: int | None = None,
                once_per_minute: bool = False,
            ) -> RoundResult:
                _ = (grade, index_level, once_per_minute)
                raise RuntimeError("round failed")

            def lapse_grants(
                self,
                *,
                offered_max_age_seconds: int,
                limit: int = DEFAULT_LAPSE_LIMIT,
            ) -> LapseResult:
                _ = (offered_max_age_seconds, limit)
                raise RuntimeError("sweep failed")

        wrapped_svc = AuctionService(
            book=_FailingRoundSweepBook(),  # type: ignore[arg-type]
            worker=service2.worker,
            fence=_OpenFence(),
            fee_bps=service2.fee_bps,
            grades=service2.grades,
            schema=service2.schema,
        )
        direct_report = wrapped_svc.tick(budget_seconds=40.0, clock=_FakeClock())
        assert direct_report.error_count == 3
        assert direct_report.has_errors is True
        assert direct_report.all_failed is True
        assert direct_report.ledger.error_type is None
        assert direct_report.ledger.failed == 1

        caplog.clear()
        heartbeats_all_failed: list[str] = []
        with caplog.at_level(logging.INFO):
            rc_all = tick_cli.main(
                ["--no-align"],
                settings=cfg,
                service=wrapped_svc,
                heartbeat=lambda name, *, settings: heartbeats_all_failed.append(name),
                pending_pauses=lambda *_a, **_k: 0,
            )
        assert rc_all == 1
        assert heartbeats_all_failed == []
        err_records = [
            r for r in caplog.records if r.getMessage().startswith("auction_tick.report ")
        ]
        assert len(err_records) == 1
        assert err_records[0].levelno == logging.ERROR

        # (iii) Order-level error in real worker (order_errors=1, no per-kind failure):
        #       DrainReport.failed includes order_errors, so error_count and all_failed count it.
        class _OrderErrorBook:
            def __getattr__(self, name: str) -> Any:
                return getattr(real_book, name)

            def pending_ledger_instructions(
                self,
                *,
                limit: int = 100,
                order_id: str | None = None,
                after_outbox_id: int = 0,
            ) -> Any:
                if order_id is not None:
                    raise RuntimeError("order lookup exploded")
                return real_book.pending_ledger_instructions(
                    limit=limit,
                    order_id=None,
                    after_outbox_id=after_outbox_id,
                )

        order_err_worker = AuctionLedgerWorker(
            _OrderErrorBook(),  # type: ignore[arg-type]
            StoreAuctionLedger(InMemoryStore()),
        )
        # Confirm the real worker produces order_errors=1 and 0 per-kind failures.
        drain_rep = order_err_worker.drain(limit=10)
        assert drain_rep.order_errors == 1
        assert drain_rep.hold.failed == 0 and drain_rep.charge.failed == 0 and drain_rep.release.failed == 0
        assert drain_rep.failed == 1

        svc_order_err = AuctionService(
            book=_FailingRoundSweepBook(),  # type: ignore[arg-type]
            worker=order_err_worker,
            fence=_OpenFence(),
            fee_bps=service2.fee_bps,
            grades=service2.grades,
            schema=service2.schema,
        )
        ord_err_report = svc_order_err.tick(budget_seconds=40.0, clock=_FakeClock())
        assert ord_err_report.error_count == 3
        assert ord_err_report.has_errors is True
        assert ord_err_report.all_failed is True
        assert ord_err_report.ledger.failed == 1
        assert ord_err_report.ledger.error_type is None
    finally:
        service2.close()


def test_end_to_end_money_path_with_real_book_worker_and_credit_store(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = InMemoryStore()
    buyer_user = store.ensure_user("u-e2e-buyer", "e2e-buyer@example.com")
    buyer_ws = store.create_workspace(
        str(buyer_user.id),
        "e2e-buyer-ws",
        trial_credit_microdollars=0,
    )
    buyer_id = str(buyer_ws.id)
    initial_buyer_credits = 1_000_000
    assert store.credit_workspace_once(buyer_id, initial_buyer_credits, "seed-e2e-buyer") is True

    seller_user = store.ensure_user("u-e2e-seller", "e2e-seller@example.com")
    seller_ws = store.create_workspace(
        str(seller_user.id),
        "e2e-seller-ws",
        trial_credit_microdollars=0,
    )
    seller_id = str(seller_ws.id)

    def _all_balances() -> dict[str, int]:
        balances: dict[str, int] = {}
        for ws_id in store.credits:
            summary = live_credit_summary(ws_id, store=store)
            assert summary is not None
            balances[ws_id] = int(summary["total_credits"])
        return balances

    initial_balances = _all_balances()

    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades="advanced",
        auction_fee_bps=550,
    )
    service = build_auction_service(cfg, store=store)
    db_now = [datetime(2030, 5, 1, 12, 0, 0, tzinfo=UTC)]
    monkeypatch.setattr(book_mod, "_clock_timestamp", lambda _conn: db_now[0])
    try:
        assert isinstance(service.worker, AuctionLedgerWorker)
        assert service.fee_bps == 550
        assert service.apply_schema().added_grades == ("advanced",)

        offer_price = 37_000_000
        service.book.place_offer(
            offer_id="off-e2e",
            grade="advanced",
            owner=seller_id,
            provider="prov-e2e",
            model="m/e2e",
            limit_price=offer_price,
            max_concurrency=10,
        )
        service.book.resume_offer("off-e2e")

        buyer_limit = 60_000_000
        hold = order_hold_microdollars(buyer_limit, [(100_000, 10_000)] * 3)
        service.book.place_order(
            order_id="ord-e2e",
            grade="advanced",
            owner=buyer_id,
            batch_id="batch-e2e",
            limit_price=buyer_limit,
            quantity=3,
            hold_microdollars=hold,
            lifetime_seconds=3600,
            on_deadline=OnDeadline.SPOT,
        )

        # Tick 1: rounds run before ledger drain, so the pending_new order does not clear yet;
        # the real worker drains the hold outbox row, debiting the buyer and activating the order.
        db_now[0] = datetime(2030, 5, 1, 12, 0, 5, tzinfo=UTC)
        tick_hold = service.tick(budget_seconds=40.0, clock=_FakeClock())
        assert tick_hold.error_count == 0
        assert tick_hold.rounds[0].outcome is RoundOutcome.NO_TRADE
        assert tick_hold.ledger.applied == 1
        assert tick_hold.ledger.refused == 0
        assert tick_hold.ledger.failed == 0
        assert tick_hold.ledger.reached_end is True

        buyer_during_hold = live_credit_summary(buyer_id, store=store)
        seller_during_hold = live_credit_summary(seller_id, store=store)
        assert buyer_during_hold is not None and seller_during_hold is not None
        assert buyer_during_hold["available"] == initial_buyer_credits - hold
        assert seller_during_hold["available"] == 0

        # Tick 2 (next UTC minute): the funded order crosses the offer and clears into a grant.
        db_now[0] = datetime(2030, 5, 1, 12, 1, 5, tzinfo=UTC)
        tick_clear = service.tick(budget_seconds=40.0, clock=_FakeClock())
        assert tick_clear.error_count == 0
        assert tick_clear.rounds[0].outcome is RoundOutcome.CLEARED
        assert tick_clear.rounds[0].price == offer_price
        assert tick_clear.rounds[0].volume == 3
        assert tick_clear.rounds[0].grants == 1
        assert tick_clear.ledger.applied == 0

        # Claim the grant and settle it with service.fee_bps (550 bps) and usage that
        # exercises non-exact fee rounding and leaves a positive leftover hold.
        db_now[0] = datetime(2030, 5, 1, 12, 1, 10, tzinfo=UTC)
        claimed = service.book.claim_grants("gw-e2e", limit=1, lease_seconds=300, grade="advanced")
        assert len(claimed) == 1
        grant = claimed[0]
        assert grant.price == offer_price

        input_tokens = 123_456
        output_tokens = 7_891
        cached_tokens = 1_234
        expected_charge = usage_cost_microdollars(
            grant.price,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
        )
        expected_provider, expected_fee = split_fee(expected_charge, service.fee_bps)
        assert expected_charge * service.fee_bps % 10_000 != 0
        assert 0 < expected_charge < hold

        db_now[0] = datetime(2030, 5, 1, 12, 1, 20, tzinfo=UTC)
        settled = service.book.settle_grant(
            grant.grant_id,
            "gw-e2e",
            delivered_quantity=3,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
            fee_bps=service.fee_bps,
        )
        assert settled.charged_microdollars == expected_charge

        # Tick 3 (next UTC minute): the real worker applies the provider charge and releases the leftover hold.
        db_now[0] = datetime(2030, 5, 1, 12, 2, 5, tzinfo=UTC)
        tick_settle = service.tick(budget_seconds=40.0, clock=_FakeClock())
        assert tick_settle.error_count == 0
        assert tick_settle.ledger.applied == 2
        assert tick_settle.ledger.refused == 0
        assert tick_settle.ledger.failed == 0
        assert tick_settle.ledger.reached_end is True

        buyer_after = live_credit_summary(buyer_id, store=store)
        seller_after = live_credit_summary(seller_id, store=store)
        assert buyer_after is not None and seller_after is not None
        # Buyer paid exactly the charge; leftover hold (hold - charge) came back.
        assert buyer_after["total_credits"] == initial_buyer_credits - expected_charge
        assert buyer_after["available"] == initial_buyer_credits - expected_charge
        assert buyer_after["available"] - buyer_during_hold["available"] == hold - expected_charge
        # Provider received exactly charge - fee rounded per pricing.split_fee.
        assert seller_after["total_credits"] == expected_provider
        assert seller_after["available"] == expected_provider
        assert expected_provider + expected_fee == expected_charge
        # Fee went to nobody: no other workspace received credit and total credits dropped by fee.
        after_balances = _all_balances()
        assert set(after_balances) == set(initial_balances)
        for ws_id, before in initial_balances.items():
            if ws_id == buyer_id:
                assert after_balances[ws_id] == before - expected_charge
            elif ws_id == seller_id:
                assert after_balances[ws_id] == before + expected_provider
            else:
                assert after_balances[ws_id] == before
        assert sum(initial_balances.values()) - sum(after_balances.values()) == expected_fee
        assert service.book.pending_ledger_instructions() == ()

        # Extra tick (next UTC minute) moves nothing.
        db_now[0] = datetime(2030, 5, 1, 12, 3, 5, tzinfo=UTC)
        tick_noop = service.tick(budget_seconds=40.0, clock=_FakeClock())
        assert tick_noop.error_count == 0
        assert tick_noop.rounds[0].outcome is RoundOutcome.NO_TRADE
        assert tick_noop.sweep.lapsed_grants == 0
        assert tick_noop.ledger.applied == 0
        assert tick_noop.ledger.refused == 0
        assert tick_noop.ledger.failed == 0
        assert tick_noop.ledger.reached_end is True
        assert "skipped" not in tick_noop.as_dict()["ledger"]

        buyer_final = live_credit_summary(buyer_id, store=store)
        seller_final = live_credit_summary(seller_id, store=store)
        assert buyer_final == buyer_after
        assert seller_final == seller_after
    finally:
        service.close()


def test_tick_passes_once_per_minute_and_reports_too_soon_reason() -> None:
    class _SpyBook:
        def __init__(self, *, refused_grade: str | None = None) -> None:
            self.calls: list[tuple[str, int | None, bool]] = []
            self._refused_grade = refused_grade

        def run_round(
            self,
            grade: str,
            *,
            index_level: int | None = None,
            once_per_minute: bool = False,
        ) -> RoundResult:
            self.calls.append((grade, index_level, once_per_minute))
            if grade == self._refused_grade:
                return RoundResult(
                    round=None,
                    halted=False,
                    expired_order_ids=(),
                    grants=(),
                    self_match_blocked=(),
                    refused_reason="raw book detail that must not surface",
                    too_soon=True,
                )
            return RoundResult(
                round=None,
                halted=True,
                expired_order_ids=(),
                grants=(),
                self_match_blocked=(),
            )

        def lapse_grants(
            self,
            *,
            offered_max_age_seconds: int,
            limit: int = DEFAULT_LAPSE_LIMIT,
        ) -> LapseResult:
            _ = (offered_max_age_seconds, limit)
            return LapseResult(grants=(), has_more=False)

    # AuctionService always calls run_round(..., once_per_minute=True) and reports
    # a too-soon grade with the fixed reason code "too_soon" (not an error).
    spy_default = _SpyBook(refused_grade="professional")
    svc_default = AuctionService(
        book=spy_default,  # type: ignore[arg-type]
        worker=_FakeDrainWorker([_FakeDrainPass(next_after_outbox_id=None)]),
        fence=_OpenFence(),
        fee_bps=550,
        grades=("advanced", "professional"),
    )
    report = svc_default.tick(budget_seconds=40.0, clock=_FakeClock())
    assert [(g, opm) for g, _idx, opm in spy_default.calls] == [
        ("advanced", True),
        ("professional", True),
    ]
    assert report.error_count == 0
    assert report.has_errors is False
    assert report.rounds[1].outcome is RoundOutcome.REFUSED
    assert report.rounds[1].refused_reason == "too_soon"
    assert report.rounds[1].error_type is None

    # The old round_min_interval_seconds constructor argument is gone.
    with pytest.raises(TypeError):
        AuctionService(
            book=spy_default,  # type: ignore[arg-type]
            worker=_FakeDrainWorker([]),
            fence=_OpenFence(),
            fee_bps=550,
            grades=("advanced",),
            round_min_interval_seconds=45,  # type: ignore[call-arg]
        )

    # Built service also passes once_per_minute=True on every grade.
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
        auction_grades="frontier,efficient",
    )
    built = build_auction_service(cfg, store=InMemoryStore())
    try:
        spy_custom = _SpyBook()
        built._book = spy_custom  # type: ignore[assignment]
        built._worker = _FakeDrainWorker([_FakeDrainPass(next_after_outbox_id=None)])
        built._fence = _OpenFence()
        built._book_pool = None
        built.tick(budget_seconds=40.0, clock=_FakeClock())
        assert [(g, opm) for g, _idx, opm in spy_custom.calls] == [
            ("frontier", True),
            ("efficient", True),
        ]
    finally:
        built.close()


@pytest.mark.parametrize("bad_flag", [1, 0, -1, 1.5, "true", None])
def test_book_run_round_once_per_minute_validates_bool_and_rejects_old_param(
    bad_flag: object,
) -> None:
    book = AuctionBook(None)  # type: ignore[arg-type]
    with pytest.raises(RuleError, match="once_per_minute"):
        book.run_round("advanced", once_per_minute=bad_flag)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        book.run_round("advanced", min_interval_seconds=45)  # type: ignore[call-arg]


# --- Step 5: tick_cli and schema_cli entry points ----------------------------


def _sample_tick_report(
    *,
    round_outcomes: tuple[RoundOutcome, ...] = (RoundOutcome.NO_TRADE,),
    sweep_error: str | None = None,
    ledger_error: str | None = None,
) -> TickReport:
    rounds = tuple(
        GradeRoundReport(
            grade=f"grade-{idx}",
            outcome=outcome,
            index_level=100_000_000,
            price=30_000_000 if outcome is RoundOutcome.CLEARED else None,
            volume=4 if outcome is RoundOutcome.CLEARED else 0,
            grants=1 if outcome is RoundOutcome.CLEARED else 0,
            expired_orders=0,
            self_match_blocked=0,
            refused_reason=RoundRefusedReason.CONFLICT if outcome is RoundOutcome.REFUSED else None,
            error_type="RuntimeError" if outcome is RoundOutcome.ERROR else None,
            duration_ms=5,
        )
        for idx, outcome in enumerate(round_outcomes)
    )
    sweep = SweepReport(
        lapsed_grants=0,
        calls=0 if sweep_error else 1,
        more_remain=False,
        budget_exhausted=False,
        error_type=sweep_error,
        duration_ms=2,
    )
    ledger = LedgerDrainReport(
        applied=0,
        refused=0,
        failed=0,
        calls=0 if ledger_error else 1,
        reached_end=ledger_error is None,
        budget_exhausted=False,
        error_type=ledger_error,
        duration_ms=3,
    )
    error_count = (
        sum(1 for r in rounds if r.outcome is RoundOutcome.ERROR)
        + int(sweep_error is not None)
        + int(ledger_error is not None)
    )
    return TickReport(
        fence=FenceReport(outcome=FenceOutcome.OPEN, book_mark=1, ledger_mark=1),
        rounds=rounds,
        sweep=sweep,
        ledger=ledger,
        error_count=error_count,
        rounds_duration_ms=5 * len(rounds),
        duration_ms=10,
    )


class _FakeCliService:
    def __init__(
        self,
        *,
        report: TickReport | None = None,
        tick_error: Exception | None = None,
        added_grades: tuple[str, ...] = ("advanced", "professional", "efficient"),
        schema: str = "auction",
        schema_created: bool = False,
        schema_error: Exception | None = None,
        grades: tuple[str, ...] = ("advanced", "professional", "efficient"),
        book_id: str = "0123456789ab",
    ) -> None:
        self.report = report or _sample_tick_report()
        self.tick_error = tick_error
        self.added_grades = added_grades
        self.schema = schema
        self.schema_created = schema_created
        self.schema_error = schema_error
        self.grades = grades
        self.book_id = book_id
        self.tick_calls: list[float] = []
        self.apply_schema_calls = 0
        self.closed = False

    def tick(self, *, budget_seconds: float = 40.0, clock: Any = None) -> TickReport:
        self.tick_calls.append(budget_seconds)
        if self.tick_error is not None:
            raise self.tick_error
        return self.report

    def apply_schema(self) -> SchemaApplyReport:
        self.apply_schema_calls += 1
        if self.schema_error is not None:
            raise self.schema_error
        return SchemaApplyReport(
            schema=self.schema,
            schema_created=self.schema_created,
            added_grades=self.added_grades,
            book_id=self.book_id,
        )

    def close(self) -> None:
        self.closed = True


def test_heartbeat_target_is_registered_in_fleet_builtins() -> None:
    assert tick_cli.HEARTBEAT_TARGET == "job:auction-tick"
    assert "job:auction-tick" in BUILTIN_HEARTBEAT_TARGETS


@pytest.mark.parametrize(
    ("wall_time", "expected_wait"),
    [
        (datetime(2026, 12, 5, 12, 0, 0, 0, tzinfo=UTC), 0.0),
        (datetime(2026, 12, 5, 12, 0, 0, 500_000, tzinfo=UTC), 0.0),
        (datetime(2026, 12, 5, 12, 1, 5, 0, tzinfo=UTC), 0.0),
        (datetime(2026, 12, 5, 12, 1, 30, 0, tzinfo=UTC), 0.0),
        (datetime(2026, 12, 5, 12, 1, 54, 999_000, tzinfo=UTC), 0.0),
        (datetime(2026, 12, 5, 12, 1, 54, 999_999, tzinfo=UTC), 0.0),
        (datetime(2026, 12, 5, 12, 1, 55, 0, tzinfo=UTC), 5.0),
        (datetime(2026, 12, 5, 11, 59, 58, 0, tzinfo=UTC), 2.0),
        (datetime(2026, 12, 5, 12, 0, 58, 250_000, tzinfo=UTC), 1.75),
        (datetime(2026, 12, 5, 12, 0, 59, 0, tzinfo=UTC), 1.0),
        (datetime(2026, 12, 5, 12, 0, 59, 750_000, tzinfo=UTC), 0.25),
        # Non-UTC timezone offset converts cleanly to UTC.
        (datetime(2026, 12, 5, 7, 0, 59, 0, tzinfo=timezone(timedelta(hours=-5))), 1.0),
    ],
)
def test_tick_cli_alignment_arithmetic(wall_time: datetime, expected_wait: float) -> None:
    assert not hasattr(tick_cli, "MAX_ALIGN_WAIT_SECONDS")
    assert tick_cli.EARLY_START_WINDOW_SECONDS == 5.0
    doc = " ".join((tick_cli.align_wait_seconds.__doc__ or "").split())
    assert "after settings" in doc.lower()
    assert "construction" in doc.lower()
    assert tick_cli.align_wait_seconds(wall_time) == pytest.approx(expected_wait)


@pytest.mark.parametrize(
    ("wall_time", "expected_sleeps", "expected_run_at"),
    [
        (
            datetime(2026, 12, 5, 11, 59, 58, 0, tzinfo=UTC),
            [2.0],
            datetime(2026, 12, 5, 12, 0, 0, 0, tzinfo=UTC),
        ),
        (
            datetime(2026, 12, 5, 12, 1, 5, 0, tzinfo=UTC),
            [],
            datetime(2026, 12, 5, 12, 1, 5, 0, tzinfo=UTC),
        ),
        (
            datetime(2026, 12, 5, 12, 1, 30, 0, tzinfo=UTC),
            [],
            datetime(2026, 12, 5, 12, 1, 30, 0, tzinfo=UTC),
        ),
        (
            datetime(2026, 12, 5, 12, 1, 54, 999_000, tzinfo=UTC),
            [],
            datetime(2026, 12, 5, 12, 1, 54, 999_000, tzinfo=UTC),
        ),
        (
            datetime(2026, 12, 5, 12, 1, 55, 0, tzinfo=UTC),
            [5.0],
            datetime(2026, 12, 5, 12, 2, 0, 0, tzinfo=UTC),
        ),
    ],
)
def test_tick_cli_main_alignment_cases_with_injected_clock_and_sleep(
    wall_time: datetime,
    expected_sleeps: list[float],
    expected_run_at: datetime,
) -> None:
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="postgresql://user:pw@localhost/auction",
    )
    current_wall = [wall_time]
    sleeps: list[float] = []
    ran_at: list[datetime] = []

    def _sleep(seconds: float) -> None:
        sleeps.append(seconds)
        current_wall[0] = current_wall[0] + timedelta(seconds=seconds)

    class _RecordingService(_FakeCliService):
        def tick(self, *, budget_seconds: float = 40.0, clock: Any = None) -> TickReport:
            ran_at.append(current_wall[0])
            return super().tick(budget_seconds=budget_seconds, clock=clock)

    svc = _RecordingService()
    rc = tick_cli.main(
        [],
        settings=cfg,
        service=svc,
        now=lambda: current_wall[0],
        sleep=_sleep,
        heartbeat=lambda name, *, settings: None,
        pending_pauses=lambda *_a, **_k: 0,
    )
    assert rc == 0
    assert sleeps == pytest.approx(expected_sleeps)
    assert ran_at == [expected_run_at]


def test_tick_cli_off_switch_exits_zero_without_connecting_or_sleeping(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    forbid = _ForbiddenCalls(
        "must not init sentry, connect, write files, or build resources when disabled"
    )

    monkeypatch.setattr(tick_cli, "init_sentry", forbid)
    monkeypatch.setattr(service_mod, "_make_pool", forbid)
    monkeypatch.setattr(service_mod, "_write_ca_pem_tempfile", forbid)

    sleeps: list[float] = []
    heartbeats: list[str] = []
    for disabled_dsn in (None, "host=127.0.0.1 port=1 dbname=auction user=u password=pw"):
        caplog.clear()
        sleeps.clear()
        heartbeats.clear()
        cfg = Settings(
            _env_file=None,
            environment="test",
            auction_enabled=False,
            auction_database_url=disabled_dsn,
            auction_database_ca_pem=_TEST_CA_PEM_1,
        )

        with caplog.at_level(logging.INFO):
            rc = tick_cli.main(
                [],
                settings=cfg,
                store_factory=forbid,
                service_factory=forbid,
                sleep=sleeps.append,
                heartbeat=lambda name, *, settings: heartbeats.append(name),
            )

        assert rc == 0
        assert forbid.calls == []
        assert sleeps == []
        assert heartbeats == []
        disabled_logs = [r for r in caplog.records if r.getMessage() == "auction_tick.disabled"]
        assert len(disabled_logs) == 1
        assert disabled_logs[0].levelno == logging.INFO


def test_tick_cli_aligns_sleeps_logs_json_records_heartbeat_and_closes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="postgresql://user:pw@localhost/auction",
    )
    fake_service = _FakeCliService(report=_sample_tick_report(round_outcomes=(RoundOutcome.CLEARED,)))
    sleeps: list[float] = []
    heartbeats: list[tuple[str, Settings]] = []

    with caplog.at_level(logging.INFO):
        rc = tick_cli.main(
            [],
            settings=cfg,
            service=fake_service,
            now=lambda: datetime(2026, 12, 5, 11, 59, 57, 500_000, tzinfo=UTC),
            sleep=sleeps.append,
            heartbeat=lambda name, *, settings: heartbeats.append((name, settings)),
            pending_pauses=lambda *_a, **_k: 0,
        )

    assert rc == 0
    assert sleeps == [pytest.approx(2.5)]
    assert fake_service.tick_calls == [tick_cli.DEFAULT_BUDGET_SECONDS]
    assert fake_service.closed is True
    assert heartbeats == [("job:auction-tick", cfg)]

    report_records = [r for r in caplog.records if r.getMessage().startswith("auction_tick.report ")]
    assert len(report_records) == 1
    assert report_records[0].levelno == logging.INFO
    parsed = json.loads(report_records[0].getMessage().removeprefix("auction_tick.report "))
    assert parsed["rounds"][0]["outcome"] == "cleared"
    assert parsed["error_count"] == 0


def test_tick_cli_no_align_skips_sleep() -> None:
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="postgresql://user:pw@localhost/auction",
    )
    fake_service = _FakeCliService()
    sleeps: list[float] = []
    heartbeats: list[str] = []

    rc = tick_cli.main(
        ["--no-align"],
        settings=cfg,
        service=fake_service,
        now=lambda: datetime(2026, 12, 5, 11, 59, 58, 0, tzinfo=UTC),
        sleep=sleeps.append,
        heartbeat=lambda name, *, settings: heartbeats.append(name),
        pending_pauses=lambda *_a, **_k: 0,
    )

    assert rc == 0
    assert sleeps == []
    assert fake_service.closed is True
    assert heartbeats == ["job:auction-tick"]


def test_tick_cli_partial_failure_logs_error_records_heartbeat_and_exits_zero(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="postgresql://user:pw@localhost/auction",
    )
    partial = _sample_tick_report(
        round_outcomes=(RoundOutcome.ERROR, RoundOutcome.NO_TRADE),
    )
    fake_service = _FakeCliService(report=partial)
    heartbeats: list[str] = []

    with caplog.at_level(logging.INFO):
        rc = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            service=fake_service,
            heartbeat=lambda name, *, settings: heartbeats.append(name),
            pending_pauses=lambda *_a, **_k: 0,
        )

    assert rc == 0
    assert fake_service.closed is True
    assert heartbeats == ["job:auction-tick"]
    report_records = [r for r in caplog.records if r.getMessage().startswith("auction_tick.report ")]
    assert len(report_records) == 1
    assert report_records[0].levelno == logging.ERROR


def test_tick_cli_total_failure_logs_error_and_exits_one(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="postgresql://user:pw@localhost/auction",
    )
    total_fail = _sample_tick_report(
        round_outcomes=(RoundOutcome.ERROR, RoundOutcome.ERROR),
        sweep_error="OperationalError",
        ledger_error="OperationalError",
    )
    fake_service = _FakeCliService(report=total_fail)
    heartbeats: list[str] = []

    with caplog.at_level(logging.INFO):
        rc = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            service=fake_service,
            heartbeat=lambda name, *, settings: heartbeats.append(name),
            pending_pauses=lambda *_a, **_k: 0,
        )

    assert rc == 1
    assert fake_service.closed is True
    assert heartbeats == []
    report_records = [r for r in caplog.records if r.getMessage().startswith("auction_tick.report ")]
    assert len(report_records) == 1
    assert report_records[0].levelno == logging.ERROR


def test_tick_cli_closes_service_even_when_tick_raises(
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dsn_pw = "tick-crash-pw-marker-8811"
    dsn = f"postgresql://user:{dsn_pw}@localhost/auction"
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=dsn,
    )
    marker = "TICK_CRASH_SECRET_MARKER_9911"
    fake_service = _FakeCliService(tick_error=RuntimeError(f"unexpected crash {marker}"))
    heartbeats: list[str] = []

    with caplog.at_level(logging.DEBUG):
        rc = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            service=fake_service,
            heartbeat=lambda name, *, settings: heartbeats.append(name),
        )

    assert rc == 1
    assert fake_service.closed is True
    assert heartbeats == []
    captured = capsys.readouterr()
    combined = captured.out + captured.err + caplog.text
    for secret in (marker, dsn, dsn_pw):
        assert secret not in combined
    assert all(r.exc_info is None for r in caplog.records)
    assert any(
        "auction_tick.failed error_type=RuntimeError where=" in r.getMessage()
        for r in caplog.records
    )


def test_tick_cli_init_failure_exits_one_without_leaking_dsn_or_token(
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dsn_pw = "top-secret-db-password-98765"
    iam_tok = "top-secret-iam-token-54321"
    dsn = f"postgresql://auction:{dsn_pw}@db.example/auction"
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=dsn,
    )

    def broken_factory(*_args: object, **_kwargs: object) -> Any:
        raise RuntimeError(f"failed with {dsn} and {iam_tok}")

    with caplog.at_level(logging.DEBUG):
        rc = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            store=InMemoryStore(),
            service_factory=broken_factory,
        )

    assert rc == 1
    captured = capsys.readouterr()
    combined = captured.out + captured.err + caplog.text
    for leaked in (dsn, dsn_pw, iam_tok):
        assert leaked not in combined


def test_schema_cli_off_switch_exits_one_with_clear_message(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sig_params = inspect.signature(schema_cli.main).parameters
    assert "store_factory" not in sig_params
    assert "store" not in sig_params

    forbid = _ForbiddenCalls(
        "must not init sentry, connect, write files, or build resources when disabled"
    )

    monkeypatch.setattr(schema_cli, "init_sentry", forbid)
    monkeypatch.setattr(service_mod, "_make_pool", forbid)
    monkeypatch.setattr(service_mod, "_write_ca_pem_tempfile", forbid)

    for disabled_dsn in (None, "host=127.0.0.1 port=1 dbname=auction user=u password=pw"):
        caplog.clear()
        cfg = Settings(
            _env_file=None,
            environment="test",
            auction_enabled=False,
            auction_database_url=disabled_dsn,
            auction_database_ca_pem=_TEST_CA_PEM_1,
        )

        with caplog.at_level(logging.INFO):
            rc = schema_cli.main(
                [],
                settings=cfg,
                service_factory=forbid,
            )

        assert rc == 1
        assert forbid.calls == []
        assert any(
            "auction_schema.disabled" in r.getMessage() and "TR_AUCTION_ENABLED" in r.getMessage()
            for r in caplog.records
        )


def test_jobs_missing_database_url_is_config_error_before_sentry_and_factories(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    forbid = _ForbiddenCalls("must not run before settings/enabled/URL checks pass")

    monkeypatch.setattr(tick_cli, "init_sentry", forbid)
    monkeypatch.setattr(schema_cli, "init_sentry", forbid)

    # 1. Validated Settings refuses enabled + missing URL; both jobs log settings_error and exit 1.
    def _bad_settings_factory() -> Settings:
        return Settings(
            _env_file=None,
            environment="test",
            auction_enabled=True,
            auction_database_url=None,
        )

    with caplog.at_level(logging.INFO):
        rc_tick_val = tick_cli.main(
            ["--no-align"],
            settings_factory=_bad_settings_factory,
            store_factory=forbid,
            service_factory=forbid,
            heartbeat=forbid,
        )
        rc_schema_val = schema_cli.main(
            [],
            settings_factory=_bad_settings_factory,
            service_factory=forbid,
        )
    assert rc_tick_val == 1
    assert rc_schema_val == 1
    assert forbid.calls == []
    assert any(
        "auction_tick.settings_error error_type=ValidationError" in r.getMessage()
        for r in caplog.records
    )
    assert any(
        "auction_schema.settings_error error_type=ValidationError" in r.getMessage()
        for r in caplog.records
    )

    # 2. Injected unvalidated settings (enabled + URL None/blank) log config_error and exit 1
    #    BEFORE init_sentry, store_factory, and service_factory.
    for missing_url in (None, "", "   "):
        caplog.clear()
        injected = Settings.model_construct(
            environment="test",
            auction_enabled=True,
            auction_database_url=missing_url,
        )
        with caplog.at_level(logging.INFO):
            rc_tick = tick_cli.main(
                ["--no-align"],
                settings=injected,
                store_factory=forbid,
                service_factory=forbid,
                heartbeat=forbid,
            )
            rc_schema = schema_cli.main(
                [],
                settings=injected,
                service_factory=forbid,
            )
        assert rc_tick == 1
        assert rc_schema == 1
        assert forbid.calls == []
        assert any(
            "auction_tick.config_error reason=missing_database_url" in r.getMessage()
            for r in caplog.records
        )
        assert any(
            "auction_schema.config_error reason=missing_database_url" in r.getMessage()
            for r in caplog.records
        )

    # 3. Order on enabled + configured settings: settings -> enabled -> URL -> init_sentry -> factories.
    tick_order: list[str] = []
    schema_order: list[str] = []
    valid_cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="postgresql://auction:pw@db.example/auction",
    )

    monkeypatch.setattr(tick_cli, "init_sentry", lambda _s: tick_order.append("init_sentry"))
    monkeypatch.setattr(schema_cli, "init_sentry", lambda _s: schema_order.append("init_sentry"))

    def _tick_svc_factory(_s: Settings, *, store: Any) -> _FakeCliService:
        _ = store
        tick_order.append("service_factory")
        return _FakeCliService()

    def _schema_svc_factory(_s: Settings, *, store: Any) -> _FakeCliService:
        _ = store
        schema_order.append("service_factory")
        return _FakeCliService()

    assert (
        tick_cli.main(
            ["--no-align"],
            settings=valid_cfg,
            store=InMemoryStore(),
            service_factory=_tick_svc_factory,
            heartbeat=lambda name, *, settings: None,
            pending_pauses=lambda *_a, **_k: 0,
        )
        == 0
    )
    assert (
        schema_cli.main(
            [],
            settings=valid_cfg,
            service_factory=_schema_svc_factory,
        )
        == 0
    )
    assert tick_order == ["init_sentry", "service_factory"]
    assert schema_order == ["init_sentry", "service_factory"]


def test_schema_cli_applies_schema_logs_added_grades_and_closes(
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dsn_pw = "schema-secret-db-pw-112233"
    dsn = f"postgresql://auction:{dsn_pw}@db.example/auction"
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=dsn,
    )
    fake_service = _FakeCliService(
        added_grades=("advanced", "efficient"),
        schema="auction_custom_s8",
        schema_created=True,
    )

    with caplog.at_level(logging.DEBUG):
        rc = schema_cli.main([], settings=cfg, service=fake_service)

    assert rc == 0
    assert fake_service.apply_schema_calls == 1
    assert fake_service.closed is True
    applied_records = [
        r for r in caplog.records if r.getMessage().startswith("auction_schema.applied ")
    ]
    assert len(applied_records) == 1
    parsed = json.loads(applied_records[0].getMessage().removeprefix("auction_schema.applied "))
    assert parsed["added_grades"] == ["advanced", "efficient"]
    assert parsed["book_id"] == "0123456789ab"
    assert parsed["schema"] == "auction_custom_s8"
    assert parsed["schema_created"] is True

    captured = capsys.readouterr()
    combined = captured.out + captured.err + caplog.text
    assert dsn not in combined
    assert dsn_pw not in combined


def test_schema_cli_closes_service_on_error_and_hides_credentials_on_init_failure(
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dsn_pw = "schema-fail-secret-445566"
    iam_tok = "schema-iam-token-778899"
    dsn = f"postgresql://auction:{dsn_pw}@db.example/auction"
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=dsn,
    )

    ddl_marker = "SCHEMA_DDL_SECRET_MARKER_3344"
    failing_service = _FakeCliService(schema_error=RuntimeError(f"ddl failed {ddl_marker}"))
    with caplog.at_level(logging.DEBUG):
        rc_fail = schema_cli.main([], settings=cfg, service=failing_service)
    assert rc_fail == 1
    assert failing_service.closed is True
    captured_fail = capsys.readouterr()
    combined_fail = captured_fail.out + captured_fail.err + caplog.text
    for leaked in (ddl_marker, dsn, dsn_pw):
        assert leaked not in combined_fail
    assert all(r.exc_info is None for r in caplog.records)
    assert any(
        "auction_schema.failed error_type=RuntimeError where=" in r.getMessage()
        for r in caplog.records
    )
    caplog.clear()

    def broken_factory(*_args: object, **_kwargs: object) -> Any:
        raise RuntimeError(f"cannot init {dsn} token={iam_tok}")

    with caplog.at_level(logging.DEBUG):
        rc = schema_cli.main(
            [],
            settings=cfg,
            service_factory=broken_factory,
        )

    assert rc == 1
    captured = capsys.readouterr()
    combined = captured.out + captured.err + caplog.text
    for leaked in (dsn, dsn_pw, iam_tok):
        assert leaked not in combined


def test_schema_cli_against_real_scratch_postgres(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import trusted_router.storage as storage_mod

    def _forbid_credit_store(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("schema_cli must never construct or connect to the credit store")

    monkeypatch.setattr(storage_mod, "create_store", _forbid_credit_store)

    built_services: list[AuctionService] = []

    def _spy_service_factory(settings: Settings, *, store: Any) -> AuctionService:
        svc = build_auction_service(settings, store=store)
        built_services.append(svc)
        return svc

    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades="advanced,efficient",
    )
    with caplog.at_level(logging.INFO):
        assert schema_cli.main([], settings=cfg, service_factory=_spy_service_factory) == 0
        # Second run is idempotent and still exits 0.
        assert schema_cli.main([], settings=cfg, service_factory=_spy_service_factory) == 0

    assert len(built_services) == 2
    for svc in built_services:
        assert svc._book_pool is not None
        assert svc._book_pool.closed is True

    applied_records = [
        json.loads(r.getMessage().removeprefix("auction_schema.applied "))
        for r in caplog.records
        if r.getMessage().startswith("auction_schema.applied ")
    ]
    assert len(applied_records) == 2
    assert applied_records[0]["schema"] == scratch_schema
    assert applied_records[0]["schema_created"] is True
    assert applied_records[0]["added_grades"] == ["advanced", "efficient"]
    assert re.fullmatch(r"[0-9a-f]{12}", applied_records[0]["book_id"]) is not None
    assert applied_records[1]["schema"] == scratch_schema
    assert applied_records[1]["schema_created"] is False
    assert applied_records[1]["added_grades"] == []
    assert applied_records[1]["book_id"] == applied_records[0]["book_id"]


def test_book_id_in_schema_and_tick_logs_matches_persists_and_isolates_failure(
    pg_dsn: str,
    admin_conn: psycopg.Connection[Any],
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    schema_a = f"auction_bookid_a_{uuid.uuid4().hex}"
    schema_b = f"auction_bookid_b_{uuid.uuid4().hex}"
    try:
        cfg_a = Settings(
            _env_file=None,
            environment="test",
            auction_enabled=True,
            auction_database_url=pg_dsn,
            auction_database_schema=schema_a,
            auction_grades="advanced,efficient",
        )
        cfg_b = Settings(
            _env_file=None,
            environment="test",
            auction_enabled=True,
            auction_database_url=pg_dsn,
            auction_database_schema=schema_b,
            auction_grades="advanced",
        )

        # 1. Apply schema twice on schema_a and once on schema_b:
        #    same schema logs identical 12-hex book_id; two schemas log different book_ids.
        with caplog.at_level(logging.INFO):
            assert schema_cli.main([], settings=cfg_a) == 0
            assert schema_cli.main([], settings=cfg_a) == 0
            assert schema_cli.main([], settings=cfg_b) == 0
        schema_logs = [
            json.loads(r.getMessage().removeprefix("auction_schema.applied "))
            for r in caplog.records
            if r.getMessage().startswith("auction_schema.applied ")
        ]
        assert len(schema_logs) == 3
        book_id_a1 = schema_logs[0]["book_id"]
        book_id_a2 = schema_logs[1]["book_id"]
        book_id_b = schema_logs[2]["book_id"]
        for bid in (book_id_a1, book_id_a2, book_id_b):
            assert re.fullmatch(r"[0-9a-f]{12}", bid) is not None
        assert book_id_a1 == book_id_a2
        assert book_id_a1 != book_id_b

        # 2. tick_cli logs the same book_id as schema_cli for schema_a.
        caplog.clear()
        with caplog.at_level(logging.INFO):
            rc = tick_cli.main(
                ["--no-align"],
                settings=cfg_a,
                store=InMemoryStore(),
                heartbeat=lambda name, *, settings: None,
            )
        assert rc == 0
        tick_logs = [
            json.loads(r.getMessage().removeprefix("auction_tick.report "))
            for r in caplog.records
            if r.getMessage().startswith("auction_tick.report ")
        ]
        assert len(tick_logs) == 1
        assert tick_logs[0]["book_id"] == book_id_a1
    finally:
        admin_conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema_a)))
        admin_conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema_b)))

    # 3. The service itself reads book_id() once per tick for the report line (not once per grade);
    #    the real worker's own per-drain reads are pinned separately below.
    book_id_calls: list[int] = []

    class _CountingBookIdBook:
        def book_id(self) -> str:
            book_id_calls.append(1)
            return "abcdef012345"

        def run_round(
            self,
            grade: str,
            *,
            index_level: int | None = None,
            once_per_minute: bool = False,
        ) -> RoundResult:
            _ = (grade, index_level, once_per_minute)
            return RoundResult(
                round=None,
                halted=True,
                expired_order_ids=(),
                grants=(),
                self_match_blocked=(),
            )

        def lapse_grants(
            self,
            *,
            offered_max_age_seconds: int,
            limit: int = DEFAULT_LAPSE_LIMIT,
        ) -> LapseResult:
            _ = (offered_max_age_seconds, limit)
            return LapseResult(grants=(), has_more=False)

    svc_count = _make_tick_service(
        _CountingBookIdBook(),
        _FakeDrainWorker([_FakeDrainPass(next_after_outbox_id=None)]),
        grades=("advanced", "professional", "efficient"),
    )
    rep_count = svc_count.tick(budget_seconds=40.0, clock=_FakeClock())
    assert book_id_calls == [1]
    assert rep_count.book_id == "abcdef012345"
    assert rep_count.as_dict()["book_id"] == "abcdef012345"
    assert rep_count.error_count == 0

    # 4. Failed book_id() read sets book_id=None, is NOT counted as an error, does NOT stop
    #    the tick, and never leaks exception text.
    caplog.clear()
    marker = "BOOK_ID_READ_SECRET_MARKER_A13"

    class _FailingBookIdBook(_CountingBookIdBook):
        def book_id(self) -> str:
            raise RuntimeError(f"book_id exploded: {marker}")

    svc_fail_id = _make_tick_service(
        _FailingBookIdBook(),
        _FakeDrainWorker([_FakeDrainPass(applied=2, next_after_outbox_id=None)]),
        grades=("advanced", "efficient"),
    )
    with caplog.at_level(logging.DEBUG):
        rep_fail_id = svc_fail_id.tick(budget_seconds=40.0, clock=_FakeClock())
    assert rep_fail_id.book_id is None
    assert rep_fail_id.as_dict()["book_id"] is None
    assert rep_fail_id.error_count == 0
    assert rep_fail_id.has_errors is False
    assert rep_fail_id.all_failed is False
    assert len(rep_fail_id.rounds) == 2
    assert rep_fail_id.sweep.calls == 1
    assert rep_fail_id.ledger.applied == 2
    captured = capsys.readouterr()
    combined = (
        json.dumps(rep_fail_id.as_dict(), sort_keys=True)
        + "\n"
        + caplog.text
        + "\n"
        + captured.out
        + "\n"
        + captured.err
    )
    assert marker not in combined
    assert all(r.exc_info is None for r in caplog.records)


def test_tick_real_worker_book_id_read_count_and_multipage_drain(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = InMemoryStore()
    buyer_user = store.ensure_user("u-bookid-buyer", "bookid-buyer@example.com")
    buyer_ws = store.create_workspace(
        str(buyer_user.id),
        "bookid-buyer-ws",
        trial_credit_microdollars=0,
    )
    buyer_id = str(buyer_ws.id)
    assert store.credit_workspace_once(buyer_id, 1_000_000, "seed-bookid-buyer") is True

    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades="advanced",
    )
    base_svc = build_auction_service(cfg, store=store)
    db_now = [datetime(2030, 5, 2, 12, 0, 0, tzinfo=UTC)]
    monkeypatch.setattr(book_mod, "_clock_timestamp", lambda _conn: db_now[0])
    monkeypatch.setattr(service_mod, "DEFAULT_DRAIN_LIMIT", 2)
    try:
        base_svc.apply_schema()
        real_book = base_svc.book
        expected_book_id = real_book.book_id()
        book_id_calls: list[str] = []

        class _CountingRealBook:
            def __getattr__(self, name: str) -> Any:
                return getattr(real_book, name)

            def book_id(self) -> str:
                value = real_book.book_id()
                book_id_calls.append(value)
                return value

        counting_book = _CountingRealBook()
        real_worker = AuctionLedgerWorker(
            counting_book,  # type: ignore[arg-type]
            StoreAuctionLedger(store),
        )
        svc = AuctionService(
            book=counting_book,  # type: ignore[arg-type]
            worker=real_worker,
            fence=_OpenFence(),
            fee_bps=base_svc.fee_bps,
            grades=base_svc.grades,
            schema=base_svc.schema,
        )

        # 1. Empty queue: service reads book_id() once, worker's single drain call reads it once.
        report_empty = svc.tick(budget_seconds=40.0, clock=_FakeClock())
        assert report_empty.error_count == 0
        assert report_empty.book_id == expected_book_id
        assert report_empty.ledger.calls == 1
        assert report_empty.ledger.applied == 0
        assert report_empty.ledger.reached_end is True
        assert len(book_id_calls) == 2

        # 2. Five pending instructions with page size 2: 3 drain pages, 1 + 3 = 4 book_id() reads,
        #    and every pending instruction is applied across the pages.
        book_id_calls.clear()
        db_now[0] = datetime(2030, 5, 2, 12, 1, 0, tzinfo=UTC)
        for i in range(5):
            real_book.place_order(
                order_id=f"ord-paged-{i}",
                grade="advanced",
                owner=buyer_id,
                batch_id=f"batch-paged-{i}",
                limit_price=50_000_000,
                quantity=1,
                hold_microdollars=10_000,
                lifetime_seconds=3600,
                on_deadline=OnDeadline.SPOT,
            )
        assert len(real_book.pending_ledger_instructions(limit=20)) == 5

        report_paged = svc.tick(budget_seconds=40.0, clock=_FakeClock())
        assert report_paged.error_count == 0
        assert report_paged.book_id == expected_book_id
        assert report_paged.ledger.calls == 3
        assert report_paged.ledger.applied == 5
        assert report_paged.ledger.refused == 0
        assert report_paged.ledger.failed == 0
        assert report_paged.ledger.reached_end is True
        assert len(book_id_calls) == 1 + report_paged.ledger.calls == 4
        assert real_book.pending_ledger_instructions(limit=20) == ()
    finally:
        base_svc.close()


def test_tick_cli_passes_initialize_schema_false_and_configures_store_for_heartbeat() -> None:
    original_store = _STORE_PROXY.target
    fleet_mod.reset_for_tests()
    try:
        # Ensure global STORE starts as a distinct store so configure_store is genuinely tested.
        configure_store(InMemoryStore())
        built_store = InMemoryStore()
        factory_kwargs: list[dict[str, Any]] = []

        def _spy_store_factory(settings: Settings, **kwargs: Any) -> InMemoryStore:
            _ = settings
            factory_kwargs.append(dict(kwargs))
            return built_store

        cfg = Settings(
            _env_file=None,
            environment="test",
            auction_enabled=True,
            auction_database_url="postgresql://auction:pw@db.example/auction",
        )
        seen_stores: list[Any] = []

        def _fake_service_factory(settings: Settings, *, store: Any) -> _FakeCliService:
            _ = settings
            seen_stores.append(store)
            return _FakeCliService()

        rc = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            store_factory=_spy_store_factory,
            service_factory=_fake_service_factory,
            pending_pauses=lambda *_a, **_k: 0,
        )
        assert rc == 0
        assert factory_kwargs == [{"initialize_schema": False}]
        assert seen_stores == [built_store]
        samples = built_store.synthetic_probe_samples(
            target=tick_cli.HEARTBEAT_TARGET,
            probe_type=fleet_mod.HEARTBEAT_PROBE,
            limit=5,
        )
        assert len(samples) == 1
        assert samples[0].status == "up"
    finally:
        fleet_mod.reset_for_tests()
        configure_store(original_store)


def test_tick_cli_default_heartbeat_failure_sanitizes_log_and_returns_zero(
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    original_store = _STORE_PROXY.target
    fleet_mod.reset_for_tests()
    marker = "HEARTBEAT_STORE_SECRET_MARKER_S1_901"

    class _FailingHeartbeatStore(InMemoryStore):
        def record_synthetic_probe_sample(self, sample: Any) -> Any:
            _ = sample
            raise ConnectionError(f"password={marker}")

    try:
        configure_store(InMemoryStore())
        failing_store = _FailingHeartbeatStore()
        cfg = Settings(
            _env_file=None,
            environment="test",
            auction_enabled=True,
            auction_database_url="postgresql://auction:pw@db.example/auction",
        )
        with caplog.at_level(logging.DEBUG):
            rc = tick_cli.main(
                ["--no-align"],
                settings=cfg,
                store_factory=lambda _s, **_kw: failing_store,
                service_factory=lambda _s, *, store: _FakeCliService(),
            )
        assert rc == 0
        hb_records = [
            r for r in caplog.records if r.getMessage().startswith("auction_tick.heartbeat_failed ")
        ]
        assert len(hb_records) == 1
        assert hb_records[0].levelno == logging.ERROR
        assert (
            re.fullmatch(
                r"auction_tick\.heartbeat_failed error_type=ConnectionError where=[^:\s]+:[^:\s]+:\d+",
                hb_records[0].getMessage(),
            )
            is not None
        )
        captured = capsys.readouterr()
        combined = (
            caplog.text
            + "\n"
            + "\n".join(r.getMessage() for r in caplog.records)
            + "\n"
            + captured.out
            + "\n"
            + captured.err
        )
        assert marker not in combined
        assert "Traceback" not in combined
        assert all(r.exc_info is None and r.exc_text is None for r in caplog.records)
    finally:
        fleet_mod.reset_for_tests()
        configure_store(original_store)


def test_tick_cli_injected_heartbeat_failure_sanitizes_log_and_returns_zero(
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    marker = "INJECTED_HEARTBEAT_SECRET_MARKER_S1_902"

    def _boom_heartbeat(name: str, *, settings: Settings) -> None:
        _ = (name, settings)
        raise ConnectionError(f"password={marker}")

    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="postgresql://auction:pw@db.example/auction",
    )
    with caplog.at_level(logging.DEBUG):
        rc = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            service=_FakeCliService(),
            heartbeat=_boom_heartbeat,
        )
    assert rc == 0
    hb_records = [
        r for r in caplog.records if r.getMessage().startswith("auction_tick.heartbeat_failed ")
    ]
    assert len(hb_records) == 1
    assert hb_records[0].levelno == logging.ERROR
    assert (
        re.fullmatch(
            r"auction_tick\.heartbeat_failed error_type=ConnectionError where=[^:\s]+:[^:\s]+:\d+",
            hb_records[0].getMessage(),
        )
        is not None
    )
    captured = capsys.readouterr()
    combined = (
        caplog.text
        + "\n"
        + "\n".join(r.getMessage() for r in caplog.records)
        + "\n"
        + captured.out
        + "\n"
        + captured.err
    )
    assert marker not in combined
    assert "Traceback" not in combined
    assert all(r.exc_info is None and r.exc_text is None for r in caplog.records)


def test_tick_cli_default_heartbeat_writes_one_sample_to_working_store() -> None:
    original_store = _STORE_PROXY.target
    fleet_mod.reset_for_tests()
    try:
        configure_store(InMemoryStore())
        working_store = InMemoryStore()
        cfg = Settings(
            _env_file=None,
            environment="test",
            auction_enabled=True,
            auction_database_url="postgresql://auction:pw@db.example/auction",
        )
        rc = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            store_factory=lambda _s, **_kw: working_store,
            service_factory=lambda _s, *, store: _FakeCliService(),
        )
        assert rc == 0
        samples = working_store.synthetic_probe_samples(
            target="job:auction-tick",
            probe_type=fleet_mod.HEARTBEAT_PROBE,
            limit=10,
        )
        assert len(samples) == 1
        assert samples[0].target == "job:auction-tick"
        assert samples[0].probe_type == "heartbeat"
        assert samples[0].status == "up"
    finally:
        fleet_mod.reset_for_tests()
        configure_store(original_store)


def test_tick_cli_default_heartbeat_is_not_written_to_an_unconfigured_store(
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The credit store cannot be opened and the rest of the tick works.

    The default heartbeat writes through the module-level store. That store was
    never bound to the credit store, so a write would land in whatever store the
    process happens to hold and be lost. The job must not write it, and must say
    that the heartbeat failed.
    """
    error_text = "store-error-text-that-must-not-be-logged"
    original_store = _STORE_PROXY.target
    fleet_mod.reset_for_tests()
    try:
        process_store = InMemoryStore()
        configure_store(process_store)
        cfg = Settings(
            _env_file=None,
            environment="test",
            auction_enabled=True,
            auction_database_url="postgresql://auction:pw@db.example/auction",
        )

        def _failing_store_factory(_settings: Settings, **_kwargs: Any) -> Any:
            raise ConnectionError(f"credit store unreachable: {error_text}")

        service = _FakeCliService()
        assert service.report.all_failed is False
        with caplog.at_level(logging.DEBUG):
            rc = tick_cli.main(
                ["--no-align"],
                settings=cfg,
                store_factory=_failing_store_factory,
                service_factory=lambda _s, *, store: service,
            )
        assert rc == 0
        assert service.tick_calls != []
        assert _STORE_PROXY.target is process_store
        assert (
            process_store.synthetic_probe_samples(
                target="job:auction-tick",
                probe_type=fleet_mod.HEARTBEAT_PROBE,
                limit=10,
            )
            == []
        )
        heartbeat_failed = [
            r for r in caplog.records if r.getMessage().startswith("auction_tick.heartbeat_failed ")
        ]
        assert len(heartbeat_failed) == 1
        assert heartbeat_failed[0].levelno == logging.ERROR
        assert re.fullmatch(
            r"auction_tick\.heartbeat_failed error_type=ConnectionError where=[^:\s]+:[^:\s]+:\d+",
            heartbeat_failed[0].getMessage(),
        )
        captured = capsys.readouterr()
        assert error_text not in (caplog.text + captured.out + captured.err)
    finally:
        fleet_mod.reset_for_tests()
        configure_store(original_store)


def test_tick_cli_credit_store_failure_runs_no_part_against_real_db(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades="advanced",
        auction_offered_grant_max_age_seconds=60,
    )
    # Seed schema, one aged offered grant (for sweep), and one funded order + offer (for round).
    setup_svc = build_auction_service(cfg, store=InMemoryStore())
    try:
        setup_svc.apply_schema()
        setup_svc.book.place_offer(
            offer_id="off-a7",
            grade="advanced",
            owner="ws-seller-a7",
            provider="prov-a7",
            model="m/a7",
            limit_price=30_000_000,
            max_concurrency=10,
        )
        setup_svc.book.resume_offer("off-a7")

        # Create one grant in minute 12:00 and age it so sweep will lapse it.
        t_seed = datetime(2030, 5, 1, 12, 0, 0, tzinfo=UTC)
        with monkeypatch.context() as mp:
            mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_seed)
            setup_svc.book.place_order(
                order_id="ord-a7-aged",
                grade="advanced",
                owner="ws-buyer-a7",
                batch_id="batch-a7-aged",
                limit_price=50_000_000,
                quantity=1,
                hold_microdollars=1_000_000,
                lifetime_seconds=3600,
            )
            setup_svc.book.record_hold_result("ord-a7-aged", refused=False)
            seeded_round = setup_svc.book.run_round("advanced")
            assert len(seeded_round.grants) == 1
        assert setup_svc._book_pool is not None
        with setup_svc._book_pool.connection() as conn, conn.transaction():
            conn.execute("UPDATE auction_grants SET created_at = now() - interval '120 seconds'")

        # Place a second funded order to clear in minute 12:01 when tick_cli runs.
        with monkeypatch.context() as mp:
            mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_seed + timedelta(seconds=10))
            setup_svc.book.place_order(
                order_id="ord-a7-next",
                grade="advanced",
                owner="ws-buyer-a7",
                batch_id="batch-a7-next",
                limit_price=50_000_000,
                quantity=2,
                hold_microdollars=1_000_000,
                lifetime_seconds=3600,
            )
            setup_svc.book.record_hold_result("ord-a7-next", refused=False)
    finally:
        setup_svc.close()

    secret_marker = "CREDIT_STORE_INIT_SECRET_MARKER_A7"  # noqa: S105
    seen_kwargs: list[dict[str, Any]] = []

    def _failing_store_factory(settings: Settings, **kwargs: Any) -> Any:
        _ = settings
        seen_kwargs.append(dict(kwargs))
        raise ConnectionError(f"spanner unreachable: {secret_marker}")

    heartbeats: list[str] = []
    t_tick = datetime(2030, 5, 1, 12, 1, 5, tzinfo=UTC)
    with monkeypatch.context() as mp, caplog.at_level(logging.DEBUG):
        mp.setattr(book_mod, "_clock_timestamp", lambda _conn: t_tick)
        # Age grant relative to t_tick so lapse_grants sees it as aged > 60s.
        with psycopg.connect(pg_dsn, autocommit=True) as conn:
            conn.execute(
                sql.SQL("UPDATE {}.auction_grants SET created_at = %s").format(
                    sql.Identifier(scratch_schema)
                ),
                [t_tick - timedelta(seconds=120)],
            )
        rc = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            store_factory=_failing_store_factory,
            heartbeat=lambda name, *, settings: heartbeats.append(name),
        )

    assert rc == 1
    assert seen_kwargs == [{"initialize_schema": False}]
    # With a credit store that cannot be opened, the fence cannot verify the
    # book, so every part fails, no heartbeat is written or attempted, and
    # neither the round nor the sweep runs.
    assert heartbeats == []
    assert [
        r for r in caplog.records if r.getMessage().startswith("auction_tick.heartbeat_failed ")
    ] == []
    captured = capsys.readouterr()
    assert secret_marker not in (caplog.text + captured.out + captured.err)
    assert any(
        r.levelno == logging.ERROR
        and "auction_tick.credit_store_unavailable error_type=ConnectionError" in r.getMessage()
        for r in caplog.records
    )
    assert any(
        r.levelno == logging.ERROR
        and "auction_fence.unverified step=read_pause error_type=ConnectionError where="
        in r.getMessage()
        for r in caplog.records
    )
    report_records = [r for r in caplog.records if r.getMessage().startswith("auction_tick.report ")]
    assert len(report_records) == 1
    assert report_records[0].levelno == logging.ERROR
    parsed = json.loads(report_records[0].getMessage().removeprefix("auction_tick.report "))
    assert parsed["error_count"] == 3
    assert parsed["fence"] == {
        "outcome": "unverified",
        "book_mark": None,
        "ledger_mark": None,
        "stop_reason": None,
        "error_type": "ConnectionError",
    }
    assert parsed["rounds"][0]["outcome"] == "error"
    assert parsed["rounds"][0]["volume"] == 0
    assert parsed["rounds"][0]["error_type"] == "ConnectionError"
    assert parsed["sweep"]["lapsed_grants"] == 0
    assert parsed["sweep"]["calls"] == 0
    assert parsed["sweep"]["error_type"] == "ConnectionError"
    assert parsed["ledger"]["calls"] == 0
    assert parsed["ledger"]["error_type"] == "ConnectionError"
    assert parsed["resting"] == [
        {
            "grade": "advanced",
            "open_orders": 1,
            "open_quantity": 2,
            "pending_orders": 0,
        }
    ]
    # Neither the round nor the sweep mutated the exchange database.
    verify_svc = build_auction_service(cfg, store=InMemoryStore())
    try:
        unmatched = verify_svc.book.get_order("ord-a7-next")
        assert unmatched is not None and unmatched.state.open == 2
        aged_grants = verify_svc.book.list_order_grants("ord-a7-aged")
        assert len(aged_grants) == 1 and aged_grants[0].status.value == "offered"
    finally:
        verify_svc.close()

    # When exchange DB rounds and sweep ALSO fail alongside credit-store init failure:
    # all_failed is True -> exit 1, no heartbeat.
    caplog.clear()
    heartbeats_all_fail: list[str] = []

    def _failing_exchange_service_factory(settings: Settings, *, store: Any) -> AuctionService:
        svc = build_auction_service(settings, store=store)

        class _DownExchangeBook:
            def run_round(
                self,
                grade: str,
                *,
                index_level: int | None = None,
                once_per_minute: bool = False,
            ) -> RoundResult:
                _ = (grade, index_level, once_per_minute)
                raise RuntimeError("exchange down")

            def lapse_grants(
                self,
                *,
                offered_max_age_seconds: int,
                limit: int = DEFAULT_LAPSE_LIMIT,
            ) -> LapseResult:
                _ = (offered_max_age_seconds, limit)
                raise RuntimeError("exchange down")

        svc._book = _DownExchangeBook()  # type: ignore[assignment]
        svc._fence = _OpenFence()
        svc._book_pool = None
        return svc

    with caplog.at_level(logging.INFO):
        rc_all = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            store_factory=_failing_store_factory,
            service_factory=_failing_exchange_service_factory,
            heartbeat=lambda name, *, settings: heartbeats_all_fail.append(name),
            pending_pauses=lambda *_a, **_k: 0,
        )
    assert rc_all == 1
    assert heartbeats_all_fail == []
    rep2 = [r for r in caplog.records if r.getMessage().startswith("auction_tick.report ")]
    assert len(rep2) == 1 and rep2[0].levelno == logging.ERROR
    parsed2 = json.loads(rep2[0].getMessage().removeprefix("auction_tick.report "))
    assert parsed2["ledger"]["error_type"] == "ConnectionError"
    assert parsed2["error_count"] == 3


def test_tick_cli_happy_path_never_prints_or_logs_dsn_or_iam_token(
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dsn_pw = "tick-happy-db-secret-998877"
    iam_tok = "tick-happy-iam-token-665544"
    pw_dsn = f"postgresql://auction:{dsn_pw}@127.0.0.1:1/auction"
    iam_dsn = "postgresql://auction@127.0.0.1:1/auction"

    class _NoopBook:
        def run_round(
            self,
            grade: str,
            *,
            index_level: int | None = None,
            once_per_minute: bool = False,
        ) -> RoundResult:
            _ = (grade, index_level, once_per_minute)
            return RoundResult(
                round=None,
                halted=True,
                expired_order_ids=(),
                grants=(),
                self_match_blocked=(),
            )

        def lapse_grants(
            self,
            *,
            offered_max_age_seconds: int,
            limit: int = DEFAULT_LAPSE_LIMIT,
        ) -> LapseResult:
            _ = (offered_max_age_seconds, limit)
            return LapseResult(grants=(), has_more=False)

    class _FakeConn:
        _pool: Any = None
        pgconn: Any = None

        @classmethod
        def connect(cls, conninfo: str, **kwargs: Any) -> _FakeConn:
            _ = (conninfo, kwargs)
            return cls()

    # Exercise BOTH password auth and gcp-iam auth through real build_auction_service
    # and real pool._connect() so dsn, dsn_pw, and iam_tok actually flow through service.py.
    for auth, dsn in (("password", pw_dsn), ("gcp-iam", iam_dsn)):
        caplog.clear()
        cfg = Settings(
            _env_file=None,
            environment="test",
            auction_enabled=True,
            auction_database_auth=auth,  # type: ignore[arg-type]
            auction_database_url=dsn,
            auction_grades="advanced",
        )
        token_calls: list[int] = []

        def _token_provider(calls: list[int] = token_calls) -> str:
            calls.append(1)
            return iam_tok

        def _real_build_with_fake_conn(
            settings: Settings,
            *,
            store: Any,
            current_auth: str = auth,
        ) -> AuctionService:
            svc = build_auction_service(
                settings,
                store=store,
                token_provider=_token_provider if current_auth == "gcp-iam" else None,
            )
            assert svc._book_pool is not None
            svc._book_pool.connection_class = _FakeConn  # type: ignore[assignment]
            svc._book_pool._configure = None
            svc._book_pool._connect()
            svc._book_pool = None
            svc._book = _NoopBook()  # type: ignore[assignment]
            svc._worker = _FakeDrainWorker([_FakeDrainPass(next_after_outbox_id=None)])
            svc._fence = _OpenFence()
            return svc

        with caplog.at_level(logging.DEBUG):
            rc = tick_cli.main(
                ["--no-align"],
                settings=cfg,
                store=InMemoryStore(),
                service_factory=_real_build_with_fake_conn,
                heartbeat=lambda name, *, settings: None,
                pending_pauses=lambda *_a, **_k: 0,
            )

        assert rc == 0
        if auth == "gcp-iam":
            assert token_calls == [1]
        captured = capsys.readouterr()
        combined = captured.out + captured.err + caplog.text
        for secret in (dsn, dsn_pw, iam_tok):
            assert secret not in combined

@pytest.mark.parametrize("all_failed", [False, True])
def test_tick_cli_sends_no_pause_email_by_default(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, all_failed: bool
) -> None:
    """Nothing is sent, counted or logged about pause emails, and the exit
    status and the heartbeat are what they are with the emails on."""
    monkeypatch.delenv("TR_AUCTION_PAUSE_EMAILS")
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="postgresql://user:pw@localhost/auction",
    )
    failure = "OperationalError" if all_failed else None
    service = _FakeCliService(
        report=_sample_tick_report(
            round_outcomes=(RoundOutcome.ERROR if all_failed else RoundOutcome.CLEARED,),
            sweep_error=failure,
            ledger_error=failure,
        )
    )
    heartbeats: list[str] = []

    def _must_not_run(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("the email step ran")

    with caplog.at_level(logging.INFO):
        exit_code = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            store=InMemoryStore(),
            service_factory=lambda _s, *, store: service,
            heartbeat=lambda name, *, settings: heartbeats.append(name),
            announce_pauses=_must_not_run,
            pending_pauses=_must_not_run,
            sender_available=_must_not_run,
        )

    assert (exit_code, heartbeats) == ((1, []) if all_failed else (0, ["job:auction-tick"]))
    assert not any("announce" in record.getMessage() for record in caplog.records)


def test_tick_cli_runs_announce_step_after_success_partial_and_total_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="postgresql://user:pw@localhost/auction",
    )

    # 1. Successful tick with ready service and no store -> passes STORE proxy and logs pauses count.
    announce_calls: list[tuple[Settings, Any, Any, float]] = []
    heartbeats: list[str] = []

    def _recording_announce(
        settings: Settings,
        service: Any,
        *,
        store: Any,
        budget_seconds: float,
    ) -> int:
        announce_calls.append((settings, service, store, budget_seconds))
        return 2

    svc_ok = _FakeCliService(report=_sample_tick_report(round_outcomes=(RoundOutcome.CLEARED,)))
    with caplog.at_level(logging.INFO):
        rc_ok = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            service=svc_ok,
            heartbeat=lambda name, *, settings: heartbeats.append(name),
            announce_pauses=_recording_announce,
            sender_available=lambda _s: True,
        )
    assert rc_ok == 0
    assert heartbeats == ["job:auction-tick"]
    assert announce_calls == [(cfg, svc_ok, STORE, tick_cli.ANNOUNCE_BUDGET_SECONDS)]
    assert tick_cli.ANNOUNCE_BUDGET_SECONDS == 20.0
    assert any(
        r.levelno == logging.INFO and r.getMessage() == "auction_tick.announced pauses=2"
        for r in caplog.records
    )

    # 2. Partial-failure tick with explicit store -> passes given store, runs step, exits 0 + heartbeat.
    caplog.clear()
    announce_calls.clear()
    heartbeats.clear()
    explicit_store = InMemoryStore()
    svc_partial = _FakeCliService(
        report=_sample_tick_report(round_outcomes=(RoundOutcome.ERROR, RoundOutcome.NO_TRADE))
    )

    def _zero_announce(
        settings: Settings,
        service: Any,
        *,
        store: Any,
        budget_seconds: float,
    ) -> int:
        announce_calls.append((settings, service, store, budget_seconds))
        return 0

    with caplog.at_level(logging.INFO):
        rc_partial = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            store=explicit_store,
            service_factory=lambda _s, *, store: svc_partial,
            heartbeat=lambda name, *, settings: heartbeats.append(name),
            announce_pauses=_zero_announce,
            sender_available=lambda _s: True,
        )
    assert rc_partial == 0
    assert heartbeats == ["job:auction-tick"]
    assert announce_calls == [(cfg, svc_partial, explicit_store, tick_cli.ANNOUNCE_BUDGET_SECONDS)]
    assert not any("auction_tick.announced" in r.getMessage() for r in caplog.records)

    # 3. Total-failure tick (report.all_failed) -> still runs announce step, exits 1, no heartbeat.
    announce_calls.clear()
    heartbeats.clear()
    built_store = InMemoryStore()
    svc_all_fail = _FakeCliService(
        report=_sample_tick_report(
            round_outcomes=(RoundOutcome.ERROR,),
            sweep_error="OperationalError",
            ledger_error="OperationalError",
        )
    )
    rc_fail = tick_cli.main(
        ["--no-align"],
        settings=cfg,
        store_factory=lambda _s, **_kw: built_store,
        service_factory=lambda _s, *, store: svc_all_fail,
        heartbeat=lambda name, *, settings: heartbeats.append(name),
        announce_pauses=_zero_announce,
        sender_available=lambda _s: True,
    )
    assert rc_fail == 1
    assert heartbeats == []
    assert announce_calls == [(cfg, svc_all_fail, built_store, tick_cli.ANNOUNCE_BUDGET_SECONDS)]


def test_tick_cli_announce_exception_keeps_exit_status_heartbeat_and_hides_exception_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="postgresql://user:pw@localhost/auction",
    )
    recipient_addr = "ops-alert@provider.example"
    leaked_token = "sk-tick-secret-999"  # noqa: S105

    def _boom_announce(*_args: Any, **_kwargs: Any) -> int:
        raise RuntimeError(f"ses error for {recipient_addr} using {leaked_token}")

    # Successful tick: exit 0 and heartbeat recorded despite announce failure.
    heartbeats: list[str] = []
    with caplog.at_level(logging.DEBUG):
        rc_ok = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            service=_FakeCliService(),
            heartbeat=lambda name, *, settings: heartbeats.append(name),
            announce_pauses=_boom_announce,
            sender_available=lambda _s: True,
        )
    assert rc_ok == 0
    assert heartbeats == ["job:auction-tick"]
    err_records = [
        r for r in caplog.records if "auction_tick.announce_failed" in r.getMessage()
    ]
    assert len(err_records) == 1
    assert err_records[0].levelno == logging.ERROR
    assert err_records[0].exc_info is None
    assert err_records[0].getMessage() == "auction_tick.announce_failed error_type=RuntimeError"
    formatter = logging.Formatter()
    for record in caplog.records:
        rendered = formatter.format(record)
        assert recipient_addr not in rendered
        assert leaked_token not in rendered

    # Total-failure tick: exit 1 and no heartbeat despite announce failure.
    caplog.clear()
    heartbeats.clear()
    svc_fail = _FakeCliService(
        report=_sample_tick_report(
            round_outcomes=(RoundOutcome.ERROR,),
            sweep_error="OperationalError",
            ledger_error="OperationalError",
        )
    )
    with caplog.at_level(logging.DEBUG):
        rc_fail = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            service=svc_fail,
            heartbeat=lambda name, *, settings: heartbeats.append(name),
            announce_pauses=_boom_announce,
            sender_available=lambda _s: True,
        )
    assert rc_fail == 1
    assert heartbeats == []
    err_records_fail = [
        r for r in caplog.records if "auction_tick.announce_failed" in r.getMessage()
    ]
    assert len(err_records_fail) == 1
    assert err_records_fail[0].exc_info is None
    for record in caplog.records:
        rendered = formatter.format(record)
        assert recipient_addr not in rendered
        assert leaked_token not in rendered


def test_tick_cli_store_fallback_is_resolved_inside_the_guarded_email_step(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller's own service and no store: the process store is looked up inside
    the guarded email step. A storage import that fails there is logged as
    ``announce_failed`` after the tick and the heartbeat; the exit status stays 0
    and the service is closed."""
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="postgresql://user:pw@localhost/auction",
    )
    order: list[str] = []
    svc = _FakeCliService(report=_sample_tick_report(round_outcomes=(RoundOutcome.CLEARED,)))
    # A stand-in module without STORE: ``from trusted_router.storage import STORE``
    # raises ImportError for as long as this test runs.
    monkeypatch.setitem(
        sys.modules,
        "trusted_router.storage",
        types.ModuleType("trusted_router.storage"),
    )

    def _must_not_run(*_args: Any, **_kwargs: Any) -> int:
        order.append("email")
        return 0

    with caplog.at_level(logging.INFO):
        rc = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            service=svc,
            heartbeat=lambda name, *, settings: order.append("heartbeat"),
            announce_pauses=_must_not_run,
            pending_pauses=_must_not_run,
            sender_available=lambda _s: True,
        )

    assert rc == 0
    assert order == ["heartbeat"]
    assert len(svc.tick_calls) == 1
    assert svc.closed is True
    messages = [r.getMessage() for r in caplog.records]
    assert [m for m in messages if "announce_failed" in m] == [
        "auction_tick.announce_failed error_type=ImportError"
    ]
    assert not any(m.startswith("auction_tick.failed") for m in messages)
    assert not any("heartbeat_failed" in m for m in messages)


def test_tick_cli_counts_unsent_pauses_without_claiming_when_delivery_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="postgresql://user:pw@localhost/auction",
    )

    def _forbid(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("must not claim or send when email delivery is unavailable")

    monkeypatch.setattr(tick_cli, "watch_for", _forbid)
    monkeypatch.setattr(tick_cli, "announce_for", _forbid)
    assert tick_cli.announce_unsent_pauses(cfg, _FakeCliService(), store=InMemoryStore()) == 0

    pending_reads = 0

    class _CountingWatch:
        def pending_announcements(self) -> int:
            nonlocal pending_reads
            pending_reads += 1
            return 2

        def announce_unsent(self, *_args: Any, **_kwargs: Any) -> int:
            raise AssertionError("must not claim or send when email delivery is unavailable")

        def announce_offer(self, *_args: Any, **_kwargs: Any) -> bool:
            raise AssertionError("must not claim or send when email delivery is unavailable")

    open_calls = 0

    class _OpenableCliService(_FakeCliService):
        def open(self) -> None:
            nonlocal open_calls
            open_calls += 1

    monkeypatch.setattr(tick_cli, "watch_for", lambda _s, _svc: _CountingWatch())

    heartbeats: list[str] = []
    with caplog.at_level(logging.INFO):
        rc = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            service=_OpenableCliService(),
            heartbeat=lambda name, *, settings: heartbeats.append(name),
        )
    assert rc == 0
    assert heartbeats == ["job:auction-tick"]
    assert open_calls == 1
    assert pending_reads == 1
    unsent = [r for r in caplog.records if "auction_tick.announce_unsent" in r.getMessage()]
    assert len(unsent) == 1
    assert unsent[0].levelno == logging.ERROR
    assert unsent[0].getMessage() == "auction_tick.announce_unsent pending=2 reason=sender_disabled"


def test_tick_cli_counts_unsent_pauses_without_claiming_when_credit_store_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="postgresql://user:pw@localhost/auction",
    )

    def _failing_store_factory(settings: Settings, **kwargs: Any) -> Any:
        _ = (settings, kwargs)
        raise ConnectionError("credit store unreachable")

    announce_calls: list[Any] = []

    def _recording_announce(*args: Any, **kwargs: Any) -> int:
        announce_calls.append((args, kwargs))
        return 1

    pending_reads = 0

    class _CountingWatch:
        def pending_announcements(self) -> int:
            nonlocal pending_reads
            pending_reads += 1
            return 1

        def announce_unsent(self, *_args: Any, **_kwargs: Any) -> int:
            raise AssertionError("must not claim or send when credit store is unavailable")

    monkeypatch.setattr(tick_cli, "watch_for", lambda _s, _svc: _CountingWatch())
    monkeypatch.setattr(
        tick_cli,
        "announce_for",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("must not build announce")),
    )

    heartbeats: list[str] = []
    with caplog.at_level(logging.INFO):
        rc = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            store_factory=_failing_store_factory,
            service_factory=lambda _s, *, store: _FakeCliService(),
            heartbeat=lambda name, *, settings: heartbeats.append(name),
            announce_pauses=_recording_announce,
            sender_available=lambda _s: True,
        )
    assert rc == 0
    # No heartbeat without the credit store, and the email step still runs.
    assert heartbeats == []
    assert any("auction_tick.heartbeat_failed" in r.getMessage() for r in caplog.records)
    assert announce_calls == []
    assert pending_reads == 1
    unsent = [r for r in caplog.records if "auction_tick.announce_unsent" in r.getMessage()]
    assert len(unsent) == 1
    assert unsent[0].levelno == logging.ERROR
    assert (
        unsent[0].getMessage()
        == "auction_tick.announce_unsent pending=1 reason=credit_store_unavailable"
    )


def test_tick_cli_records_heartbeat_before_announce_step(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="postgresql://user:pw@localhost/auction",
    )

    # 1. Heartbeat is already recorded when announce_pauses runs.
    heartbeats: list[str] = []
    heartbeats_seen_by_announce: list[list[str]] = []

    def _inspecting_announce(*_args: Any, **_kwargs: Any) -> int:
        heartbeats_seen_by_announce.append(list(heartbeats))
        return 0

    rc = tick_cli.main(
        ["--no-align"],
        settings=cfg,
        service=_FakeCliService(),
        heartbeat=lambda name, *, settings: heartbeats.append(name),
        announce_pauses=_inspecting_announce,
        sender_available=lambda _s: True,
    )
    assert rc == 0
    assert heartbeats == [tick_cli.HEARTBEAT_TARGET]
    assert heartbeats_seen_by_announce == [[tick_cli.HEARTBEAT_TARGET]]

    # 2. Raising announce_pauses still leaves heartbeat recorded and exit status 0.
    heartbeats.clear()
    heartbeats_seen_by_announce.clear()

    def _raising_announce(*_args: Any, **_kwargs: Any) -> int:
        heartbeats_seen_by_announce.append(list(heartbeats))
        raise RuntimeError("mail down")

    with caplog.at_level(logging.INFO):
        rc_err = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            service=_FakeCliService(),
            heartbeat=lambda name, *, settings: heartbeats.append(name),
            announce_pauses=_raising_announce,
            sender_available=lambda _s: True,
        )
    assert rc_err == 0
    assert heartbeats == [tick_cli.HEARTBEAT_TARGET]
    assert heartbeats_seen_by_announce == [[tick_cli.HEARTBEAT_TARGET]]

    # 3. A heartbeat that cannot be written is logged and keeps exit status 0;
    # the announce step still runs, and only after the heartbeat was attempted.
    order: list[str] = []

    def _late_announce(*_args: Any, **_kwargs: Any) -> int:
        order.append("announce")
        return 0

    def _boom_heartbeat(_name: str, *, settings: Settings) -> None:
        _ = settings
        order.append("heartbeat")
        raise RuntimeError("heartbeat store down")

    caplog.clear()
    with caplog.at_level(logging.INFO):
        rc_hb_fail = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            service=_FakeCliService(),
            heartbeat=_boom_heartbeat,
            announce_pauses=_late_announce,
            sender_available=lambda _s: True,
        )
    assert rc_hb_fail == 0
    assert order == ["heartbeat", "announce"]
    assert any("auction_tick.heartbeat_failed" in r.getMessage() for r in caplog.records)
    assert not any("auction_tick.announce_failed" in r.getMessage() for r in caplog.records)


def test_tick_cli_unsent_pauses_logging_cases(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="postgresql://user:pw@localhost/auction",
    )

    # (i) 3 pending and sender disabled.
    heartbeats: list[str] = []
    announce_calls: list[Any] = []

    def _record_announce(*args: Any, **kwargs: Any) -> int:
        announce_calls.append((args, kwargs))
        return 0

    with caplog.at_level(logging.INFO):
        rc_i = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            service=_FakeCliService(),
            heartbeat=lambda name, *, settings: heartbeats.append(name),
            announce_pauses=_record_announce,
            pending_pauses=lambda _s, _svc: 3,
            sender_available=lambda _s: False,
        )
    assert rc_i == 0
    assert heartbeats == [tick_cli.HEARTBEAT_TARGET]
    assert announce_calls == []
    unsent_i = [
        r for r in caplog.records if "auction_tick.announce_unsent" in r.getMessage()
    ]
    assert len(unsent_i) == 1
    assert unsent_i[0].levelno == logging.ERROR
    assert unsent_i[0].getMessage() == "auction_tick.announce_unsent pending=3 reason=sender_disabled"

    # (ii) 0 pending and sender disabled -> no announce_unsent and no ERROR record.
    caplog.clear()
    heartbeats.clear()
    with caplog.at_level(logging.INFO):
        rc_ii = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            service=_FakeCliService(),
            heartbeat=lambda name, *, settings: heartbeats.append(name),
            announce_pauses=_record_announce,
            pending_pauses=lambda _s, _svc: 0,
            sender_available=lambda _s: False,
        )
    assert rc_ii == 0
    assert heartbeats == [tick_cli.HEARTBEAT_TARGET]
    assert announce_calls == []
    assert not any("auction_tick.announce_unsent" in r.getMessage() for r in caplog.records)
    assert not any(r.levelno >= logging.ERROR for r in caplog.records)

    # (iii) Sender available and announce stub returns 2 -> announced logged, pending not called.
    caplog.clear()
    heartbeats.clear()
    pending_calls = 0

    def _counting_pending(_s: Settings, _svc: Any) -> int:
        nonlocal pending_calls
        pending_calls += 1
        return 9

    with caplog.at_level(logging.INFO):
        rc_iii = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            service=_FakeCliService(),
            heartbeat=lambda name, *, settings: heartbeats.append(name),
            announce_pauses=lambda *_a, **_k: 2,
            pending_pauses=_counting_pending,
            sender_available=lambda _s: True,
        )
    assert rc_iii == 0
    assert heartbeats == [tick_cli.HEARTBEAT_TARGET]
    assert pending_calls == 0
    assert any(
        r.levelno == logging.INFO and r.getMessage() == "auction_tick.announced pauses=2"
        for r in caplog.records
    )
    assert not any("auction_tick.announce_unsent" in r.getMessage() for r in caplog.records)

    # (iv) Credit store unavailable and 1 pending.
    caplog.clear()
    heartbeats.clear()
    announce_calls.clear()

    def _down_store(_s: Settings, **_k: Any) -> Any:
        raise ConnectionError("store down")

    with caplog.at_level(logging.INFO):
        rc_iv = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            store_factory=_down_store,
            service_factory=lambda _s, *, store: _FakeCliService(),
            heartbeat=lambda name, *, settings: heartbeats.append(name),
            announce_pauses=_record_announce,
            pending_pauses=lambda _s, _svc: 1,
            sender_available=lambda _s: True,
        )
    assert rc_iv == 0
    # No heartbeat without the credit store, and the email step still runs.
    assert heartbeats == []
    assert any("auction_tick.heartbeat_failed" in r.getMessage() for r in caplog.records)
    assert announce_calls == []
    unsent_iv = [
        r for r in caplog.records if "auction_tick.announce_unsent" in r.getMessage()
    ]
    assert len(unsent_iv) == 1
    assert unsent_iv[0].levelno == logging.ERROR
    assert (
        unsent_iv[0].getMessage()
        == "auction_tick.announce_unsent pending=1 reason=credit_store_unavailable"
    )

    # (v) Pending stub raises with marker string -> announce_failed without leaking marker.
    caplog.clear()
    heartbeats.clear()
    marker = "PENDING_COUNT_SECRET_MARKER_R5"

    def _boom_pending(_s: Settings, _svc: Any) -> int:
        raise RuntimeError(f"count exploded: {marker}")

    with caplog.at_level(logging.DEBUG):
        rc_v = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            service=_FakeCliService(),
            heartbeat=lambda name, *, settings: heartbeats.append(name),
            pending_pauses=_boom_pending,
            sender_available=lambda _s: False,
        )
    assert rc_v == 0
    assert heartbeats == [tick_cli.HEARTBEAT_TARGET]
    failed_v = [
        r for r in caplog.records if "auction_tick.announce_failed" in r.getMessage()
    ]
    assert len(failed_v) == 1
    assert failed_v[0].levelno == logging.ERROR
    assert failed_v[0].exc_info is None
    assert failed_v[0].getMessage() == "auction_tick.announce_failed error_type=RuntimeError"
    formatter = logging.Formatter()
    for record in caplog.records:
        assert marker not in formatter.format(record)

    # (vi) Wholly failed tick with 2 pending -> exit 1, no heartbeat, unsent logged once.
    caplog.clear()
    heartbeats.clear()
    announce_calls.clear()
    svc_all_fail = _FakeCliService(
        report=_sample_tick_report(
            round_outcomes=(RoundOutcome.ERROR,),
            sweep_error="OperationalError",
            ledger_error="OperationalError",
        )
    )
    with caplog.at_level(logging.INFO):
        rc_vi = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            service=svc_all_fail,
            heartbeat=lambda name, *, settings: heartbeats.append(name),
            announce_pauses=_record_announce,
            pending_pauses=lambda _s, _svc: 2,
            sender_available=lambda _s: False,
        )
    assert rc_vi == 1
    assert heartbeats == []
    assert announce_calls == []
    unsent_vi = [
        r for r in caplog.records if "auction_tick.announce_unsent" in r.getMessage()
    ]
    assert len(unsent_vi) == 1
    assert unsent_vi[0].levelno == logging.ERROR
    assert (
        unsent_vi[0].getMessage()
        == "auction_tick.announce_unsent pending=2 reason=sender_disabled"
    )


def test_tick_cli_logs_unsent_pause_when_sender_disabled_against_real_db(
    pg_dsn: str,
    scratch_schema: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades="advanced",
    )
    assert email_delivery_available(cfg) is False

    setup_svc = build_auction_service(cfg, store=InMemoryStore())
    try:
        setup_svc.apply_schema()
        setup_svc.book.place_offer(
            offer_id="off-unsent-e2e",
            grade="advanced",
            owner="ws-seller-e2e",
            provider="prov-unsent-e2e",
            model="m/e2e",
            limit_price=30_000_000,
            max_concurrency=10,
        )
        setup_svc.book.resume_offer("off-unsent-e2e")
        setup_svc.book.place_order(
            order_id="ord-unsent-e2e",
            grade="advanced",
            owner="ws-buyer-e2e",
            batch_id="batch-unsent-e2e",
            limit_price=50_000_000,
            quantity=1,
            hold_microdollars=1_000_000,
            lifetime_seconds=3600,
        )
        setup_svc.book.record_hold_result("ord-unsent-e2e", refused=False)
        round_result = setup_svc.book.run_round("advanced")
        assert len(round_result.grants) == 1
        claimed = setup_svc.book.claim_grants("gw-e2e", limit=1, order_id="ord-unsent-e2e")
        assert len(claimed) == 1
        watch = OverloadWatch(
            book=setup_svc.book,
            pool=setup_svc.book_pool,
            threshold=1,
            window_seconds=300,
            counted_statuses=DEFAULT_COUNTED_STATUSES,
        )
        outcome = watch.report(
            grant_id=claimed[0].grant_id,
            gateway_id="gw-e2e",
            status_code=503,
            announce=None,
        )
        assert outcome.offer_paused is True
        with setup_svc.book_pool.connection() as conn, conn.transaction():
            pause_row = conn.execute(
                "SELECT pause_id FROM auction_overload_pauses WHERE offer_id = %s",
                ["off-unsent-e2e"],
            ).fetchone()
            assert pause_row is not None
            pause_id = int(pause_row[0])
    finally:
        setup_svc.close()

    heartbeats: list[str] = []
    with caplog.at_level(logging.INFO):
        rc = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            store=InMemoryStore(),
            heartbeat=lambda name, *, settings: heartbeats.append(name),
        )

    assert rc == 0
    assert heartbeats == [tick_cli.HEARTBEAT_TARGET]
    unsent_records = [
        r for r in caplog.records if "auction_tick.announce_unsent" in r.getMessage()
    ]
    assert len(unsent_records) == 1
    assert unsent_records[0].levelno == logging.ERROR
    assert (
        unsent_records[0].getMessage()
        == "auction_tick.announce_unsent pending=1 reason=sender_disabled"
    )

    with psycopg.connect(pg_dsn, options=f"-c search_path={scratch_schema}") as conn:
        state_row = conn.execute(
            """
            SELECT emailed_at, announce_claimed_at, announce_claim_token,
                   announce_attempted_at, recipients
            FROM auction_overload_pauses
            WHERE pause_id = %s
            """,
            [pause_id],
        ).fetchone()
        assert state_row == (None, None, None, None, None)
        email_count_row = conn.execute(
            "SELECT COUNT(*) FROM auction_overload_pause_emails WHERE pause_id = %s",
            [pause_id],
        ).fetchone()
        assert email_count_row == (0,)


def test_tick_report_omits_schema_dsn_and_ca_path_and_docstring_explains_heartbeat(
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert tick_cli.__doc__ is not None
    assert "staleness" in tick_cli.__doc__.lower()
    assert "all_failed" in tick_cli.__doc__

    schema_name = "auction_private_schema_s8"
    dsn_pw = "tick-report-secret-pw-13579"
    dsn = f"postgresql://auction:{dsn_pw}@db.example/auction?sslmode=verify-full"
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=dsn,
        auction_database_schema=schema_name,
        auction_database_ca_pem=_TEST_CA_PEM_1,
        auction_grades="advanced",
    )
    service = build_auction_service(cfg, store=InMemoryStore())
    try:
        assert service._book_pool is not None
        assert isinstance(service._book_pool.kwargs, dict)
        ca_path = service._book_pool.kwargs["sslrootcert"]
        assert isinstance(ca_path, str) and ca_path

        class _CleanBook:
            def run_round(
                self,
                grade: str,
                *,
                index_level: int | None = None,
                once_per_minute: bool = False,
            ) -> RoundResult:
                _ = (grade, index_level, once_per_minute)
                return RoundResult(
                    round=None,
                    halted=True,
                    expired_order_ids=(),
                    grants=(),
                    self_match_blocked=(),
                )

            def lapse_grants(
                self,
                *,
                offered_max_age_seconds: int,
                limit: int = DEFAULT_LAPSE_LIMIT,
            ) -> LapseResult:
                _ = (offered_max_age_seconds, limit)
                return LapseResult(grants=(), has_more=False)

        service._book_pool = None
        service._fence = _OpenFence()

        # Clean tick report never contains schema name, DSN, password, or CA path.
        service._book = _CleanBook()  # type: ignore[assignment]
        service._worker = _FakeDrainWorker([_FakeDrainPass(next_after_outbox_id=None)])
        clean_serialized = json.dumps(
            service.tick(budget_seconds=40.0, clock=_FakeClock()).as_dict(),
            sort_keys=True,
        )
        for forbidden in (schema_name, dsn, dsn_pw, ca_path):
            assert forbidden not in clean_serialized

        # Even if underlying operations raise messages containing schema, DSN, and CA path,
        # TickReport records only error_type and never leaks those strings.
        class _LeakyErrorBook:
            def run_round(
                self,
                grade: str,
                *,
                index_level: int | None = None,
                once_per_minute: bool = False,
            ) -> RoundResult:
                _ = (grade, index_level, once_per_minute)
                raise RuntimeError(f"boom schema={schema_name} dsn={dsn} ca={ca_path}")

            def lapse_grants(
                self,
                *,
                offered_max_age_seconds: int,
                limit: int = DEFAULT_LAPSE_LIMIT,
            ) -> LapseResult:
                _ = (offered_max_age_seconds, limit)
                raise RuntimeError(f"sweep schema={schema_name} dsn={dsn} ca={ca_path}")

        service._book = _LeakyErrorBook()  # type: ignore[assignment]
        service._worker = _FakeDrainWorker(
            [RuntimeError(f"drain schema={schema_name} dsn={dsn} ca={ca_path}")]
        )

        with caplog.at_level(logging.DEBUG):
            report = service.tick(budget_seconds=40.0, clock=_FakeClock())
        serialized = json.dumps(report.as_dict(), sort_keys=True)
        captured = capsys.readouterr()
        combined = serialized + "\n" + caplog.text + "\n" + captured.out + "\n" + captured.err
        for forbidden in (schema_name, dsn, dsn_pw, ca_path):
            assert forbidden not in combined
        assert all(r.exc_info is None for r in caplog.records)
    finally:
        service.close()
    assert not os.path.exists(ca_path)


def test_tick_sanitizes_markers_in_runtime_and_conflict_errors_across_logs_and_report(
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    round_marker = "ROUND_SECRET_MARKER_A3_101"
    conflict_marker = "CONFLICT_SECRET_MARKER_A3_202"
    book_refused_marker = "BOOK_REFUSED_SECRET_MARKER_A3_303"
    sweep_marker = "SWEEP_SECRET_MARKER_A3_404"
    drain_marker = "DRAIN_SECRET_MARKER_A3_505"

    class _MarkerBook:
        def run_round(
            self,
            grade: str,
            *,
            index_level: int | None = None,
            once_per_minute: bool = False,
        ) -> RoundResult:
            _ = (index_level, once_per_minute)
            if grade == "advanced":
                raise RuntimeError(f"round failed: {round_marker}")
            if grade == "professional":
                raise ConflictError(f"conflict detail: {conflict_marker}")
            return RoundResult(
                round=None,
                halted=False,
                expired_order_ids=(),
                grants=(),
                self_match_blocked=(),
                refused_reason=f"book limit detail: {book_refused_marker}",
                too_soon=False,
            )

        def lapse_grants(
            self,
            *,
            offered_max_age_seconds: int,
            limit: int = DEFAULT_LAPSE_LIMIT,
        ) -> LapseResult:
            _ = (offered_max_age_seconds, limit)
            raise RuntimeError(f"sweep failed: {sweep_marker}")

    worker = _FakeDrainWorker([RuntimeError(f"drain failed: {drain_marker}")])
    svc = _make_tick_service(
        _MarkerBook(),
        worker,
        grades=("advanced", "professional", "efficient"),
    )

    with caplog.at_level(logging.DEBUG):
        report = svc.tick(budget_seconds=40.0, clock=_FakeClock())

    captured = capsys.readouterr()
    rendered_report = json.dumps(report.as_dict(), sort_keys=True)
    combined = rendered_report + "\n" + caplog.text + "\n" + captured.out + "\n" + captured.err
    for marker in (
        round_marker,
        conflict_marker,
        book_refused_marker,
        sweep_marker,
        drain_marker,
    ):
        assert marker not in combined
    assert all(r.exc_info is None for r in caplog.records)

    adv, pro, eff = report.rounds
    assert adv.outcome is RoundOutcome.ERROR and adv.error_type == "RuntimeError"
    assert pro.outcome is RoundOutcome.REFUSED and pro.refused_reason is RoundRefusedReason.CONFLICT
    assert eff.outcome is RoundOutcome.REFUSED and eff.refused_reason is RoundRefusedReason.BOOK_REFUSED
    assert all(
        r.refused_reason is None or r.refused_reason in set(RoundRefusedReason)
        for r in report.rounds
    )

    messages = [r.getMessage() for r in caplog.records]
    assert any(
        "auction_tick.round_error grade=advanced error_type=RuntimeError where=" in m
        for m in messages
    )
    assert any(
        "auction_tick.round_refused grade=professional reason=conflict error_type=ConflictError" in m
        for m in messages
    )
    assert any("auction_tick.sweep_error error_type=RuntimeError where=" in m for m in messages)
    assert any("auction_tick.ledger_error error_type=RuntimeError where=" in m for m in messages)


def test_pool_connection_failures_sanitize_token_provider_and_closed_port_in_all_loggers(
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Token provider raising a secret marker with a real lazy gcp-iam pool.
    token_marker = "IAM_PROVIDER_SECRET_TOKEN_MARKER_7711"  # noqa: S105
    iam_dsn = "host=127.0.0.1 port=1 dbname=auction user=svc-account"

    def _failing_token_provider() -> str:
        raise RuntimeError(f"token mint boom: {token_marker}")

    iam_cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_auth="gcp-iam",
        auction_database_url=iam_dsn,
        auction_grades="advanced",
    )
    iam_service = build_auction_service(
        iam_cfg,
        store=InMemoryStore(),
        token_provider=_failing_token_provider,
    )
    try:
        assert iam_service._book_pool is not None
        with pytest.raises(AuctionPoolConnectionError) as iam_exc:
            iam_service._book_pool._connect()
        assert iam_exc.value.__cause__ is None
        assert iam_exc.value.__context__ is None
        assert iam_exc.value.error_type == "RuntimeError"
        assert "error_type=RuntimeError" in str(iam_exc.value)
        assert token_marker not in str(iam_exc.value)

        iam_service._book_pool.timeout = 0.25
        with caplog.at_level(logging.DEBUG):
            iam_report = iam_service.tick(budget_seconds=5.0, clock=_FakeClock())
        captured_iam = capsys.readouterr()
        iam_report_json = json.dumps(iam_report.as_dict(), sort_keys=True)
        iam_combined = (
            iam_report_json + "\n" + caplog.text + "\n" + captured_iam.out + "\n" + captured_iam.err
        )
        for secret in (token_marker, iam_dsn):
            assert secret not in iam_combined
        pool_msgs = [r.getMessage() for r in caplog.records if r.name == "psycopg.pool"]
        assert any(
            "exchange database connection failed (error_type=RuntimeError)" in m for m in pool_msgs
        )
    finally:
        iam_service.close()

    caplog.clear()

    # 2. Password DSN with a marker password pointed at a closed local TCP port.
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]
    finally:
        sock.close()

    pw_marker = "CLOSED_PORT_SECRET_PASSWORD_MARKER_8822"
    pw_dsn = f"postgresql://auction:{pw_marker}@127.0.0.1:{closed_port}/auction?connect_timeout=1"
    pw_cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_auth="password",
        auction_database_url=pw_dsn,
        auction_grades="advanced",
    )
    pw_service = build_auction_service(pw_cfg, store=InMemoryStore())
    try:
        assert pw_service._book_pool is not None
        with pytest.raises(AuctionPoolConnectionError) as pw_exc:
            pw_service._book_pool._connect()
        assert pw_exc.value.__cause__ is None
        assert pw_exc.value.__context__ is None
        assert pw_exc.value.error_type == "OperationalError"
        assert "error_type=OperationalError" in str(pw_exc.value)
        assert pw_marker not in str(pw_exc.value)
        assert pw_dsn not in str(pw_exc.value)

        pw_service._book_pool.timeout = 0.25
        with caplog.at_level(logging.DEBUG):
            pw_report = pw_service.tick(budget_seconds=5.0, clock=_FakeClock())
        captured_pw = capsys.readouterr()
        pw_report_json = json.dumps(pw_report.as_dict(), sort_keys=True)
        pw_combined = (
            pw_report_json + "\n" + caplog.text + "\n" + captured_pw.out + "\n" + captured_pw.err
        )
        for secret in (pw_marker, pw_dsn):
            assert secret not in pw_combined
        pool_msgs = [r.getMessage() for r in caplog.records if r.name == "psycopg.pool"]
        assert any(
            "exchange database connection failed (error_type=OperationalError)" in m
            for m in pool_msgs
        )
    finally:
        pw_service.close()


def test_jobs_catch_every_post_settings_exception_without_leaking_text(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dsn_pw = "post-settings-job-pw-6644"
    dsn = f"postgresql://auction:{dsn_pw}@db.example/auction"
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=dsn,
    )

    # 1. Exception in init_sentry after settings load in both jobs.
    sentry_marker = "SENTRY_POST_SETTINGS_SECRET_MARKER_11"

    def _boom_sentry(_settings: Settings) -> None:
        raise RuntimeError(f"sentry failed {sentry_marker}")

    monkeypatch.setattr(tick_cli, "init_sentry", _boom_sentry)
    monkeypatch.setattr(schema_cli, "init_sentry", _boom_sentry)

    with caplog.at_level(logging.DEBUG):
        assert tick_cli.main(["--no-align"], settings=cfg) == 1
        assert schema_cli.main([], settings=cfg) == 1
    captured = capsys.readouterr()
    combined = caplog.text + "\n" + captured.out + "\n" + captured.err
    for secret in (sentry_marker, dsn, dsn_pw):
        assert secret not in combined
    assert all(r.exc_info is None for r in caplog.records)
    assert any("auction_tick.failed error_type=RuntimeError where=" in r.getMessage() for r in caplog.records)
    assert any("auction_schema.failed error_type=RuntimeError where=" in r.getMessage() for r in caplog.records)

    # 2. Exception in service.close() in both jobs.
    monkeypatch.setattr(tick_cli, "init_sentry", lambda _s: None)
    monkeypatch.setattr(schema_cli, "init_sentry", lambda _s: None)
    caplog.clear()
    close_marker = "CLOSE_SECRET_MARKER_22"

    class _ExplodingCloseService(_FakeCliService):
        def close(self) -> None:
            raise OSError(f"close failed {close_marker}")

    with caplog.at_level(logging.DEBUG):
        assert tick_cli.main(
            ["--no-align"],
            settings=cfg,
            service=_ExplodingCloseService(),
            heartbeat=lambda name, *, settings: None,
            pending_pauses=lambda *_a, **_k: 0,
        ) == 1
        assert schema_cli.main([], settings=cfg, service=_ExplodingCloseService()) == 1
    captured2 = capsys.readouterr()
    combined2 = caplog.text + "\n" + captured2.out + "\n" + captured2.err
    for secret in (close_marker, dsn, dsn_pw):
        assert secret not in combined2
    assert all(r.exc_info is None for r in caplog.records)
    assert any("auction_tick.close_failed error_type=OSError where=" in r.getMessage() for r in caplog.records)
    assert any("auction_schema.close_failed error_type=OSError where=" in r.getMessage() for r in caplog.records)


def test_tick_contains_pool_open_failure_returns_all_failed_report_and_docstring_is_accurate(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    doc = " ".join((AuctionService.tick.__doc__ or "").split())
    assert "traceback" not in doc.lower()
    assert "AuctionUnavailable" in doc
    assert "pool startup" in doc.lower()

    marker = "POOL_OPEN_SECRET_MARKER_4499"
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
        auction_grades="advanced,efficient",
    )
    service = build_auction_service(cfg, store=InMemoryStore())
    assert service._book_pool is not None

    def _fail_open(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError(f"thread start failed: {marker}")

    monkeypatch.setattr(service._book_pool, "open", _fail_open)

    with caplog.at_level(logging.DEBUG):
        report = service.tick(budget_seconds=40.0, clock=_FakeClock())

    assert report.all_failed is True
    assert report.has_errors is True
    assert report.error_count == 4
    assert [r.grade for r in report.rounds] == ["advanced", "efficient"]
    assert all(r.outcome is RoundOutcome.ERROR and r.error_type == "RuntimeError" for r in report.rounds)
    assert report.sweep.error_type == "RuntimeError" and report.sweep.calls == 0
    assert report.ledger.error_type == "RuntimeError" and report.ledger.calls == 0

    captured = capsys.readouterr()
    combined = json.dumps(report.as_dict(), sort_keys=True) + "\n" + caplog.text + "\n" + captured.out + "\n" + captured.err
    assert marker not in combined
    assert all(r.exc_info is None for r in caplog.records)
    assert any(
        "auction_tick.pool_open_error error_type=RuntimeError where=" in r.getMessage()
        for r in caplog.records
    )

    # Through tick_cli: exits 1, records no heartbeat, logs report at ERROR, closes cleanly.
    caplog.clear()
    heartbeats: list[str] = []
    with caplog.at_level(logging.INFO):
        rc = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            service=service,
            heartbeat=lambda name, *, settings: heartbeats.append(name),
            pending_pauses=lambda *_a, **_k: 0,
        )
    assert rc == 1
    assert heartbeats == []
    report_records = [r for r in caplog.records if r.getMessage().startswith("auction_tick.report ")]
    assert len(report_records) == 1 and report_records[0].levelno == logging.ERROR

    # Closing again is idempotent, and a closed service still raises AuctionUnavailable.
    service.close()
    with pytest.raises(AuctionUnavailable):
        service.tick(budget_seconds=40.0, clock=_FakeClock())


@pytest.mark.parametrize(
    "bad_budget",
    [
        0,
        0.0,
        -1,
        -0.5,
        float("nan"),
        float("inf"),
        float("-inf"),
        True,
        False,
        "40",
        None,
        10**400,
    ],
)
def test_auction_service_tick_refuses_invalid_budget_seconds(bad_budget: object) -> None:
    class _ForbidBook:
        def run_round(self, *_args: object, **_kwargs: object) -> RoundResult:
            raise AssertionError("run_round must not run on invalid budget_seconds")

        def lapse_grants(self, *_args: object, **_kwargs: object) -> LapseResult:
            raise AssertionError("lapse_grants must not run on invalid budget_seconds")

    svc = _make_tick_service(_ForbidBook(), _FakeDrainWorker([]), grades=("advanced",))
    with pytest.raises(ValueError) as exc_info:
        svc.tick(budget_seconds=bad_budget, clock=_FakeClock())  # type: ignore[arg-type]
    assert str(exc_info.value) == "budget_seconds must be a finite number greater than zero"
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None


@pytest.mark.parametrize(
    "bad_arg",
    ["0", "-5", "-0.001", "nan", "NaN", "inf", "-inf", "abc"],
)
def test_tick_cli_refuses_invalid_budget_seconds_without_traceback(
    bad_arg: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    forbid = _ForbiddenCalls(
        "must reject bad --budget-seconds before loading settings or factories"
    )

    with pytest.raises(SystemExit) as exc_info:
        tick_cli.main(
            ["--budget-seconds", bad_arg],
            settings_factory=forbid,
            store_factory=forbid,
            service_factory=forbid,
            heartbeat=forbid,
        )
    assert exc_info.value.code == 2
    assert forbid.calls == []
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert "--budget-seconds" in captured.err


def test_service_tick_real_book_once_per_minute_and_adjacent_minute_clearing(
    pg_dsn: str,
    scratch_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pin _SpyBook against real AuctionBook: two ticks in one UTC minute clear once
    (second is REFUSED with too_soon, nothing written); ticks at 12:00:58 and 12:01:02 both clear."""
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades="advanced,professional",
    )
    service = build_auction_service(cfg, store=InMemoryStore())
    try:
        service.apply_schema()
        db_now = [datetime(2030, 5, 1, 11, 59, 0, tzinfo=UTC)]
        monkeypatch.setattr(book_mod, "_clock_timestamp", lambda _conn: db_now[0])

        for grade_name in ("advanced", "professional"):
            service.book.place_offer(
                offer_id=f"off-{grade_name}",
                grade=grade_name,
                owner="ws-seller-a14",
                provider=f"prov-{grade_name}",
                model="m/a14",
                limit_price=30_000_000,
                max_concurrency=10,
            )
            service.book.resume_offer(f"off-{grade_name}")

        # 1. Same UTC minute on "advanced": 12:00:00 clears, 12:00:46 is refused with too_soon.
        service.book.place_order(
            order_id="ord-adv-1",
            grade="advanced",
            owner="ws-buyer-a14",
            batch_id="batch-adv-1",
            limit_price=50_000_000,
            quantity=1,
            hold_microdollars=1_000_000,
            lifetime_seconds=3600,
        )
        service.book.record_hold_result("ord-adv-1", refused=False)

        db_now[0] = datetime(2030, 5, 1, 12, 0, 0, tzinfo=UTC)
        rep1 = service.tick(budget_seconds=40.0, clock=_FakeClock())
        assert rep1.error_count == 0
        assert rep1.rounds[0].grade == "advanced"
        assert rep1.rounds[0].outcome is RoundOutcome.CLEARED
        assert rep1.rounds[0].volume == 1

        service.book.place_order(
            order_id="ord-adv-2",
            grade="advanced",
            owner="ws-buyer-a14",
            batch_id="batch-adv-2",
            limit_price=50_000_000,
            quantity=1,
            hold_microdollars=1_000_000,
            lifetime_seconds=3600,
        )
        service.book.record_hold_result("ord-adv-2", refused=False)

        db_now[0] = datetime(2030, 5, 1, 12, 0, 46, tzinfo=UTC)
        rep2 = service.tick(budget_seconds=40.0, clock=_FakeClock())
        assert rep2.error_count == 0
        assert rep2.has_errors is False
        assert rep2.rounds[0].outcome is RoundOutcome.REFUSED
        assert rep2.rounds[0].refused_reason is RoundRefusedReason.TOO_SOON
        assert rep2.rounds[0].volume == 0
        ord2_still = service.book.get_order("ord-adv-2")
        assert ord2_still is not None and ord2_still.state.open == 1

        # 2. Adjacent UTC minutes on "professional": 12:01:58 and 12:02:02 both clear.
        db_now[0] = datetime(2030, 5, 1, 12, 1, 50, tzinfo=UTC)
        service.book.place_order(
            order_id="ord-pro-1",
            grade="professional",
            owner="ws-buyer-a14",
            batch_id="batch-pro-1",
            limit_price=50_000_000,
            quantity=1,
            hold_microdollars=1_000_000,
            lifetime_seconds=3600,
        )
        service.book.record_hold_result("ord-pro-1", refused=False)

        db_now[0] = datetime(2030, 5, 1, 12, 1, 58, tzinfo=UTC)
        rep_adj1 = service.tick(budget_seconds=40.0, clock=_FakeClock())
        assert rep_adj1.error_count == 0
        assert rep_adj1.rounds[1].grade == "professional"
        assert rep_adj1.rounds[1].outcome is RoundOutcome.CLEARED
        assert rep_adj1.rounds[1].volume == 1

        service.book.place_order(
            order_id="ord-pro-2",
            grade="professional",
            owner="ws-buyer-a14",
            batch_id="batch-pro-2",
            limit_price=50_000_000,
            quantity=1,
            hold_microdollars=1_000_000,
            lifetime_seconds=3600,
        )
        service.book.record_hold_result("ord-pro-2", refused=False)

        db_now[0] = datetime(2030, 5, 1, 12, 2, 2, tzinfo=UTC)
        rep_adj2 = service.tick(budget_seconds=40.0, clock=_FakeClock())
        assert rep_adj2.error_count == 0
        assert rep_adj2.rounds[1].grade == "professional"
        assert rep_adj2.rounds[1].outcome is RoundOutcome.CLEARED
        assert rep_adj2.rounds[1].volume == 1
    finally:
        service.close()


def test_index_level_utc_date_rollover_transitions_from_valid_to_stale(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(
        service_mod,
        "token_index",
        SimpleNamespace(AS_OF_ISO="2026-12-01", QUOTES={"A": {"value": 500}}),
    )
    now_box = [datetime(2026, 12, 8, 23, 59, 59, tzinfo=UTC)]

    class _FakeDatetime:
        @staticmethod
        def now(tz: Any = None) -> datetime:
            assert tz is UTC
            return now_box[0]

    monkeypatch.setattr(service_mod, "datetime", _FakeDatetime)
    svc = _index_only_service(max_age_days=7)

    with caplog.at_level(logging.WARNING):
        assert svc.index_level("advanced") == 500_000_000
    assert caplog.records == []

    now_box[0] = datetime(2026, 12, 9, 0, 0, 1, tzinfo=UTC)
    with caplog.at_level(logging.WARNING):
        assert svc.index_level("advanced") is None
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "reason=stale_index" in warnings[0].getMessage()


@pytest.mark.parametrize("bad_next_cursor", [50, 25])
def test_tick_drain_stops_with_error_when_cursor_does_not_advance(
    bad_next_cursor: int,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _HaltedBook:
        def run_round(
            self,
            grade: str,
            *,
            index_level: int | None = None,
            once_per_minute: bool = False,
        ) -> RoundResult:
            _ = (grade, index_level, once_per_minute)
            return RoundResult(
                round=None,
                halted=True,
                expired_order_ids=(),
                grants=(),
                self_match_blocked=(),
            )

        def lapse_grants(
            self,
            *,
            offered_max_age_seconds: int,
            limit: int = DEFAULT_LAPSE_LIMIT,
        ) -> LapseResult:
            _ = (offered_max_age_seconds, limit)
            return LapseResult(grants=(), has_more=False)

    worker = _FakeDrainWorker(
        [
            _FakeDrainPass(applied=1, next_after_outbox_id=50),
            _FakeDrainPass(applied=1, next_after_outbox_id=bad_next_cursor),
            _FakeDrainPass(applied=99, next_after_outbox_id=None),
        ]
    )
    svc = _make_tick_service(_HaltedBook(), worker, grades=("advanced",))
    with caplog.at_level(logging.ERROR):
        report = svc.tick(budget_seconds=40.0, clock=_FakeClock())

    assert worker.calls == [(DEFAULT_DRAIN_LIMIT, 0), (DEFAULT_DRAIN_LIMIT, 50)]
    assert report.ledger.calls == 2
    assert report.ledger.applied == 2
    assert report.ledger.reached_end is False
    assert report.ledger.error_type == "RuntimeError"
    assert report.error_count == 1
    assert report.has_errors is True
    assert all(r.exc_info is None for r in caplog.records)
    assert "did not advance" not in caplog.text
    assert any(
        "auction_tick.ledger_error error_type=RuntimeError where=" in r.getMessage()
        for r in caplog.records
    )


def test_tick_all_failed_when_failing_rounds_exhaust_budget_skipping_sweep_and_drain() -> None:
    clock = _FakeClock(start=100.0)

    class _SlowFailingRoundBook:
        def run_round(
            self,
            grade: str,
            *,
            index_level: int | None = None,
            once_per_minute: bool = False,
        ) -> RoundResult:
            _ = (grade, index_level, once_per_minute)
            clock.advance(25.0)
            raise RuntimeError("round timed out")

        def lapse_grants(
            self,
            *,
            offered_max_age_seconds: int,
            limit: int = DEFAULT_LAPSE_LIMIT,
        ) -> LapseResult:
            raise AssertionError("sweep must be skipped when budget is exhausted")

    worker = _FakeDrainWorker([_FakeDrainPass(applied=1, next_after_outbox_id=None)])
    svc = _make_tick_service(
        _SlowFailingRoundBook(),
        worker,
        grades=("advanced", "efficient"),
    )
    report = svc.tick(budget_seconds=40.0, clock=clock)

    assert report.error_count == 2
    assert report.has_errors is True
    assert report.sweep.calls == 0
    assert report.sweep.budget_exhausted is True
    assert report.sweep.error_type is None
    assert report.ledger.calls == 0
    assert report.ledger.budget_exhausted is True
    assert report.ledger.error_type is None
    assert worker.calls == []
    assert report.all_failed is True


def test_concurrent_get_auction_service_and_lazy_pool_open_initialize_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
    )

    # 1. Concurrent get_auction_service builds only one singleton under _SERVICE_LOCK.
    real_build = service_mod.build_auction_service
    build_count = [0]
    count_lock = threading.Lock()

    def _slow_build(settings: Settings, *, store: Any) -> AuctionService:
        time.sleep(0.05)
        with count_lock:
            build_count[0] += 1
        return real_build(settings, store=store)

    monkeypatch.setattr(service_mod, "build_auction_service", _slow_build)
    barrier1 = threading.Barrier(4)
    got_services: list[AuctionService] = []
    got_errors: list[BaseException] = []
    res_lock = threading.Lock()

    def _worker_singleton() -> None:
        try:
            barrier1.wait(timeout=HANG)
            svc = get_auction_service(cfg)
            with res_lock:
                got_services.append(svc)
        except BaseException as exc:
            with res_lock:
                got_errors.append(exc)

    threads1 = [threading.Thread(target=_worker_singleton) for _ in range(4)]
    for t in threads1:
        t.start()
    for t in threads1:
        t.join(timeout=HANG)
        assert not t.is_alive()

    assert not got_errors
    assert len(got_services) == 4
    assert build_count[0] == 1
    assert len({id(s) for s in got_services}) == 1

    # 2. Concurrent open() / .book / .worker opens the lazy pool once under _pool_lock.
    class _SlowLazyPool:
        def __init__(self) -> None:
            self.closed = True
            self.open_calls = 0

        def open(self) -> None:
            time.sleep(0.05)
            self.open_calls += 1
            self.closed = False

        def close(self) -> None:
            self.closed = True

    fake_pool = _SlowLazyPool()
    svc = AuctionService(
        book=None,  # type: ignore[arg-type]
        worker=_FakeDrainWorker([]),
        fence=_OpenFence(),
        fee_bps=550,
        grades=("advanced",),
        book_pool=fake_pool,  # type: ignore[arg-type]
    )
    barrier2 = threading.Barrier(4)
    open_errors: list[BaseException] = []

    def _worker_open(idx: int) -> None:
        try:
            barrier2.wait(timeout=HANG)
            if idx % 3 == 0:
                svc.open()
            elif idx % 3 == 1:
                _ = svc.book
            else:
                _ = svc.worker
        except BaseException as exc:
            with res_lock:
                open_errors.append(exc)

    threads2 = [threading.Thread(target=_worker_open, args=(i,)) for i in range(4)]
    for t in threads2:
        t.start()
    for t in threads2:
        t.join(timeout=HANG)
        assert not t.is_alive()

    assert not open_errors
    assert fake_pool.open_calls == 1
    assert fake_pool.closed is False
    svc.close()


def test_service_close_after_failed_open_and_when_pool_close_raises_still_unlinks_ca_file(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
        auction_database_ca_pem=_TEST_CA_PEM_1,
    )

    # 1. close() after a failed open() succeeds cleanly and removes the CA file.
    svc1 = build_auction_service(cfg, store=InMemoryStore())
    assert svc1._book_pool is not None
    ca1 = svc1._ca_cert_path
    assert isinstance(ca1, str) and os.path.exists(ca1)
    monkeypatch.setattr(
        svc1._book_pool,
        "open",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("open boom")),
    )
    with pytest.raises(RuntimeError, match="open boom"):
        svc1.open()
    svc1.close()
    svc1.close()  # idempotent
    assert not os.path.exists(ca1)

    # 2. close() when pool.close() raises STILL unlinks the CA file, logs sanitized error_type,
    #    re-raises, and a second close() is a clean idempotent no-op.
    marker = "POOL_CLOSE_SECRET_MARKER_A14"
    svc2 = build_auction_service(cfg, store=InMemoryStore())
    assert svc2._book_pool is not None
    ca2 = svc2._ca_cert_path
    assert isinstance(ca2, str) and os.path.exists(ca2)
    svc2.open()

    close_calls = [0]

    def _boom_close(*_args: object, **_kwargs: object) -> None:
        close_calls[0] += 1
        raise RuntimeError(f"close failed: {marker}")

    monkeypatch.setattr(svc2._book_pool, "close", _boom_close)
    try:
        with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError):
            svc2.close()
        assert not os.path.exists(ca2)
        assert close_calls == [1]
        assert marker not in caplog.text
        assert all(r.exc_info is None for r in caplog.records)
        assert any(
            "auction_service.pool_close_error error_type=RuntimeError" in r.getMessage()
            for r in caplog.records
        )
        # Second close() is idempotent and does not call pool.close() again.
        svc2.close()
        assert close_calls == [1]
    finally:
        # Cleanly stop the real background worker threads of svc2._book_pool.
        monkeypatch.undo()
        svc2._book_pool.close()


def test_tick_real_book_refused_maps_to_book_refused_reason(
    pg_dsn: str,
    scratch_schema: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = InMemoryStore()
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades="advanced",
    )
    base_svc = build_auction_service(cfg, store=store)
    try:
        base_svc.apply_schema()
        assert base_svc._book_pool is not None
        capped_book = AuctionBook(base_svc._book_pool, max_round_total=2)
        capped_book.place_offer(
            offer_id="off-over-cap",
            grade="advanced",
            owner="ws-seller-cap",
            provider="prov-cap",
            model="m/cap",
            limit_price=40_000_000,
            max_concurrency=3,
        )
        capped_book.resume_offer("off-over-cap")

        svc = AuctionService(
            book=capped_book,
            worker=AuctionLedgerWorker(capped_book, StoreAuctionLedger(store)),
            fence=_OpenFence(),
            fee_bps=base_svc.fee_bps,
            grades=base_svc.grades,
            schema=base_svc.schema,
        )
        with caplog.at_level(logging.DEBUG):
            report = svc.tick(budget_seconds=40.0, clock=_FakeClock())
        assert report.error_count == 0
        assert len(report.rounds) == 1
        round_report = report.rounds[0]
        assert round_report.outcome is RoundOutcome.REFUSED
        assert round_report.refused_reason is RoundRefusedReason.BOOK_REFUSED
        assert round_report.error_type is None
        rendered = json.dumps(report.as_dict(), sort_keys=True) + "\n" + caplog.text
        assert "max_round_total" not in rendered
        assert "book total exceeds" not in rendered
    finally:
        base_svc.close()


@pytest.mark.parametrize(
    ("fence_report", "expected_error_type", "expected_stop_reason"),
    [
        (
            FenceReport(
                outcome=FenceOutcome.STOPPED,
                book_mark=4,
                ledger_mark=7,
                stop_reason="restored",
            ),
            "BookStopped",
            "restored",
        ),
        (
            FenceReport(
                outcome=FenceOutcome.UNVERIFIED,
                book_mark=5,
                ledger_mark=4,
                error_type="StoreUnavailable",
            ),
            "StoreUnavailable",
            None,
        ),
        (
            FenceReport(
                outcome=FenceOutcome.UNVERIFIED,
                book_mark=None,
                ledger_mark=None,
                error_type=None,
            ),
            "BookUnverified",
            None,
        ),
    ],
    ids=["stopped", "unverified_with_type", "unverified_without_type"],
)
def test_tick_checks_fence_first_and_stops_all_parts_when_not_open(
    fence_report: FenceReport,
    expected_error_type: str,
    expected_stop_reason: str | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When the fence is stopped or unverified, no round, sweep, or drain runs and resting is still read."""
    sample_resting = (
        RestingOrders(grade="advanced", open_orders=2, open_quantity=5, pending_orders=1),
        RestingOrders(grade="efficient", open_orders=0, open_quantity=0, pending_orders=0),
    )
    trace: list[str] = []

    class _StandInFence:
        def __init__(self, result: FenceReport) -> None:
            self._result = result

        def check(self) -> FenceReport:
            trace.append("fence.check")
            return self._result

        def require_verified(self) -> None:
            return None

    class _GuardedBook:
        def book_id(self) -> str:
            trace.append("book.book_id")
            return "0123456789ab"

        def resting_orders(self) -> tuple[RestingOrders, ...]:
            trace.append("book.resting_orders")
            return sample_resting

        def run_round(self, *_args: object, **_kwargs: object) -> RoundResult:
            trace.append("book.run_round")
            raise AssertionError("run_round must not be called when fence is not OPEN")

        def lapse_grants(self, *_args: object, **_kwargs: object) -> LapseResult:
            trace.append("book.lapse_grants")
            raise AssertionError("lapse_grants must not be called when fence is not OPEN")

    class _GuardedWorker:
        def drain(self, *, limit: int = 100, after_outbox_id: int = 0) -> _FakeDrainPass:
            _ = (limit, after_outbox_id)
            trace.append("worker.drain")
            raise AssertionError("worker.drain must not be called when fence is not OPEN")

    svc = AuctionService(
        book=_GuardedBook(),  # type: ignore[arg-type]
        worker=_GuardedWorker(),
        fence=_StandInFence(fence_report),
        fee_bps=550,
        grades=("advanced", "efficient"),
    )
    report = svc.tick(budget_seconds=40.0, clock=_FakeClock())

    assert trace == ["fence.check", "book.book_id", "book.resting_orders"]
    assert report.all_failed is True
    assert report.has_errors is True
    assert report.error_count == 4
    assert report.book_id == "0123456789ab"
    assert report.fence == fence_report
    assert report.resting == sample_resting
    assert [r.grade for r in report.rounds] == ["advanced", "efficient"]
    assert all(
        r.outcome is RoundOutcome.ERROR and r.error_type == expected_error_type
        for r in report.rounds
    )
    assert report.sweep.calls == 0 and report.sweep.error_type == expected_error_type
    assert report.ledger.calls == 0 and report.ledger.error_type == expected_error_type

    serialized = report.as_dict()
    assert serialized["fence"] == {
        "outcome": fence_report.outcome.value,
        "book_mark": fence_report.book_mark,
        "ledger_mark": fence_report.ledger_mark,
        "stop_reason": expected_stop_reason,
        "error_type": fence_report.error_type,
    }
    assert serialized["resting"] == [
        {"grade": "advanced", "open_orders": 2, "open_quantity": 5, "pending_orders": 1},
        {"grade": "efficient", "open_orders": 0, "open_quantity": 0, "pending_orders": 0},
    ]

    # Through tick_cli: logs the report at ERROR, exits 1, and records no heartbeat.
    caplog.clear()
    heartbeats: list[str] = []
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="postgresql://user:pw@localhost/auction",
    )
    with caplog.at_level(logging.INFO):
        rc = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            service=svc,
            heartbeat=lambda name, *, settings: heartbeats.append(name),
            pending_pauses=lambda *_a, **_k: 0,
        )
    assert rc == 1
    assert heartbeats == []
    report_lines = [
        r for r in caplog.records if r.getMessage().startswith("auction_tick.report ")
    ]
    assert len(report_lines) == 1
    assert report_lines[0].levelno == logging.ERROR


def test_tick_handles_unexpected_fence_exception_without_leaking_text(
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An exception raised by fence.check is logged without text and handled as unverified."""
    marker = "FENCE_CHECK_BOOM_MARKER"
    resting = (RestingOrders(grade="advanced", open_orders=1, open_quantity=3, pending_orders=0),)

    class _BoomFence:
        def __init__(self, exc: BaseException) -> None:
            self._exc = exc

        def check(self) -> FenceReport:
            raise self._exc

        def require_verified(self) -> None:
            return None

    class _GuardedBook:
        def book_id(self) -> str:
            return "abcdef012345"

        def resting_orders(self) -> tuple[RestingOrders, ...]:
            return resting

        def run_round(self, *_args: object, **_kwargs: object) -> RoundResult:
            raise AssertionError("run_round must not run when fence raises")

        def lapse_grants(self, *_args: object, **_kwargs: object) -> LapseResult:
            raise AssertionError("lapse_grants must not run when fence raises")

    svc = AuctionService(
        book=_GuardedBook(),  # type: ignore[arg-type]
        worker=_FakeDrainWorker([AssertionError("drain must not run")]),  # type: ignore[list-item]
        fence=_BoomFence(RuntimeError(f"fence crashed: {marker}")),
        fee_bps=550,
        grades=("advanced",),
    )

    with caplog.at_level(logging.DEBUG):
        report = svc.tick(budget_seconds=40.0, clock=_FakeClock())

    assert report.all_failed is True
    assert report.error_count == 3
    assert report.fence == FenceReport(outcome=FenceOutcome.UNVERIFIED, error_type="RuntimeError")
    assert report.resting == resting
    assert report.rounds[0].outcome is RoundOutcome.ERROR
    assert report.rounds[0].error_type == "RuntimeError"
    assert report.sweep.error_type == "RuntimeError"
    assert report.ledger.error_type == "RuntimeError"

    fence_err_lines = [
        r for r in caplog.records if r.getMessage().startswith("auction_tick.fence_error ")
    ]
    assert len(fence_err_lines) == 1
    assert fence_err_lines[0].levelno == logging.ERROR
    assert re.fullmatch(
        r"auction_tick\.fence_error error_type=RuntimeError where=[^:\s]+:[^:\s]+:\d+",
        fence_err_lines[0].getMessage(),
    )
    captured = capsys.readouterr()
    combined = (
        json.dumps(report.as_dict(), sort_keys=True)
        + "\n"
        + caplog.text
        + "\n"
        + captured.out
        + "\n"
        + captured.err
    )
    assert marker not in combined
    assert all(r.exc_info is None for r in caplog.records)

    # BaseException subclasses still propagate.
    svc_kb = AuctionService(
        book=_GuardedBook(),  # type: ignore[arg-type]
        worker=_FakeDrainWorker([]),
        fence=_BoomFence(KeyboardInterrupt()),
        fee_bps=550,
        grades=("advanced",),
    )
    with pytest.raises(KeyboardInterrupt):
        svc_kb.tick(budget_seconds=40.0, clock=_FakeClock())


def test_tick_reads_resting_orders_after_drain_and_isolates_failure(
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Resting counts are read once after drain, skipped on pool-open failure, and isolated on error."""
    trace: list[str] = []
    sample_resting = (
        RestingOrders(grade="advanced", open_orders=3, open_quantity=11, pending_orders=1),
    )

    class _TracingFence:
        def check(self) -> FenceReport:
            trace.append("fence.check")
            return FenceReport(outcome=FenceOutcome.OPEN, book_mark=8, ledger_mark=8)

        def require_verified(self) -> None:
            return None

    class _TracingBook:
        def __init__(self, *, resting_exc: Exception | None = None) -> None:
            self._resting_exc = resting_exc

        def book_id(self) -> str:
            trace.append("book.book_id")
            return "112233445566"

        def run_round(
            self,
            grade: str,
            *,
            index_level: int | None = None,
            once_per_minute: bool = False,
        ) -> RoundResult:
            _ = (index_level, once_per_minute)
            trace.append(f"book.run_round:{grade}")
            return RoundResult(
                round=None,
                halted=True,
                expired_order_ids=(),
                grants=(),
                self_match_blocked=(),
            )

        def lapse_grants(
            self,
            *,
            offered_max_age_seconds: int,
            limit: int = DEFAULT_LAPSE_LIMIT,
        ) -> LapseResult:
            _ = (offered_max_age_seconds, limit)
            trace.append("book.lapse_grants")
            return LapseResult(grants=(), has_more=False)

        def resting_orders(self) -> tuple[RestingOrders, ...]:
            trace.append("book.resting_orders")
            if self._resting_exc is not None:
                raise self._resting_exc
            return sample_resting

    worker = _FakeDrainWorker(
        [_FakeDrainPass(next_after_outbox_id=None)],
        on_call=lambda _limit, _cursor: trace.append("worker.drain"),
    )
    svc = AuctionService(
        book=_TracingBook(),  # type: ignore[arg-type]
        worker=worker,
        fence=_TracingFence(),
        fee_bps=550,
        grades=("advanced",),
    )
    report = svc.tick(budget_seconds=40.0, clock=_FakeClock())
    assert trace == [
        "fence.check",
        "book.book_id",
        "book.run_round:advanced",
        "book.lapse_grants",
        "worker.drain",
        "book.resting_orders",
    ]
    assert report.error_count == 0
    assert report.resting == sample_resting
    serialized = report.as_dict()
    assert serialized["fence"] == {
        "outcome": "open",
        "book_mark": 8,
        "ledger_mark": 8,
        "stop_reason": None,
        "error_type": None,
    }
    assert serialized["resting"] == [
        {"grade": "advanced", "open_orders": 3, "open_quantity": 11, "pending_orders": 1}
    ]

    # A failure reading resting_orders logs WARNING without text, leaves resting null,
    # and changes neither error_count nor exit status.
    resting_marker = "RESTING_UNAVAILABLE_MARKER"
    trace.clear()
    svc_resting_err = AuctionService(
        book=_TracingBook(resting_exc=RuntimeError(f"query failed: {resting_marker}")),  # type: ignore[arg-type]
        worker=_FakeDrainWorker([_FakeDrainPass(next_after_outbox_id=None)]),
        fence=_TracingFence(),
        fee_bps=550,
        grades=("advanced",),
    )
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="postgresql://user:pw@localhost/auction",
    )
    heartbeats: list[str] = []
    with caplog.at_level(logging.DEBUG):
        rc = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            service=svc_resting_err,
            heartbeat=lambda name, *, settings: heartbeats.append(name),
            pending_pauses=lambda *_a, **_k: 0,
        )
    assert rc == 0
    assert heartbeats == [tick_cli.HEARTBEAT_TARGET]
    warn_lines = [
        r for r in caplog.records if r.getMessage().startswith("auction_tick.resting_unavailable ")
    ]
    assert len(warn_lines) == 1
    assert warn_lines[0].levelno == logging.WARNING
    assert re.fullmatch(
        r"auction_tick\.resting_unavailable error_type=RuntimeError where=[^:\s]+:[^:\s]+:\d+",
        warn_lines[0].getMessage(),
    )
    rep_lines = [r for r in caplog.records if r.getMessage().startswith("auction_tick.report ")]
    assert len(rep_lines) == 1
    assert rep_lines[0].levelno == logging.INFO
    parsed = json.loads(rep_lines[0].getMessage().removeprefix("auction_tick.report "))
    assert parsed["resting"] is None
    assert parsed["error_count"] == 0
    captured = capsys.readouterr()
    assert resting_marker not in (caplog.text + captured.out + captured.err)
    assert all(r.exc_info is None for r in caplog.records)

    # When pool startup fails, resting_orders, book_id, and fence.check are not called.
    trace.clear()

    class _FailingPool:
        closed = True

        def open(self) -> None:
            raise RuntimeError("pool cannot open")

        def close(self) -> None:
            return None

    svc_pool_err = AuctionService(
        book=_TracingBook(),  # type: ignore[arg-type]
        worker=_FakeDrainWorker([]),
        fence=_TracingFence(),
        fee_bps=550,
        grades=("advanced",),
        book_pool=_FailingPool(),  # type: ignore[arg-type]
    )
    pool_report = svc_pool_err.tick(budget_seconds=40.0, clock=_FakeClock())
    assert trace == []
    assert pool_report.all_failed is True
    assert pool_report.fence is None
    assert pool_report.resting is None
    assert pool_report.as_dict()["fence"] is None
    assert pool_report.as_dict()["resting"] is None


def test_tick_cli_credit_store_unavailable_exits_one_without_heartbeat_and_counts_unsent_emails(
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """When the credit store cannot be opened, tick_cli exits 1 without a heartbeat and runs no part."""
    assert tick_cli.__doc__ is not None
    assert "credit store could not be opened" in tick_cli.__doc__

    marker = "STORE_INIT_MARKER"
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="postgresql://user:pw@localhost/auction",
        auction_grades="advanced",
    )

    def _failing_store_factory(_settings: Settings, **_kwargs: Any) -> Any:
        raise ConnectionError(f"cannot reach store: {marker}")

    def _service_with_standin_fence(settings: Settings, *, store: Any) -> AuctionService:
        class _MarkReadingFence:
            def check(self) -> FenceReport:
                try:
                    store.get_pool_book_mark("0123456789ab")
                except Exception as exc:
                    return FenceReport(
                        outcome=FenceOutcome.UNVERIFIED,
                        error_type=getattr(exc, "error_type", type(exc).__name__),
                    )
                return FenceReport(outcome=FenceOutcome.OPEN, book_mark=1, ledger_mark=1)

            def require_verified(self) -> None:
                return None

        class _NoWorkBook:
            def book_id(self) -> str:
                return "0123456789ab"

            def resting_orders(self) -> tuple[RestingOrders, ...]:
                return (
                    RestingOrders(grade="advanced", open_orders=1, open_quantity=4, pending_orders=0),
                )

            # The service catches what its parts raise, so a part that ran is
            # remembered here and looked for at the end.
            def run_round(self, *_args: object, **_kwargs: object) -> RoundResult:
                parts_run.append("round")
                raise AssertionError("round must not run when credit store could not be opened")

            def lapse_grants(self, *_args: object, **_kwargs: object) -> LapseResult:
                parts_run.append("sweep")
                raise AssertionError("sweep must not run when credit store could not be opened")

        class _NoWorkWorker:
            def __getattr__(self, name: str) -> Any:
                parts_run.append(f"worker.{name}")
                raise AssertionError("drain must not run when credit store could not be opened")

        return AuctionService(
            book=_NoWorkBook(),  # type: ignore[arg-type]
            worker=_NoWorkWorker(),  # type: ignore[arg-type]
            fence=_MarkReadingFence(),
            fee_bps=settings.auction_fee_bps,
            grades=settings.auction_grade_list,
        )

    parts_run: list[str] = []
    heartbeats: list[str] = []
    pending_calls: list[int] = []

    def _pending(_s: Settings, _svc: Any) -> int:
        pending_calls.append(1)
        return 2

    with caplog.at_level(logging.DEBUG):
        rc = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            store_factory=_failing_store_factory,
            service_factory=_service_with_standin_fence,
            heartbeat=lambda name, *, settings: heartbeats.append(name),
            pending_pauses=_pending,
            sender_available=lambda _s: True,
        )

    assert rc == 1
    assert parts_run == []
    assert heartbeats == []
    assert pending_calls == [1]
    assert not any(
        r.getMessage().startswith("auction_tick.heartbeat_failed ") for r in caplog.records
    )
    assert any(
        r.levelno == logging.ERROR
        and r.getMessage() == "auction_tick.credit_store_unavailable error_type=ConnectionError"
        for r in caplog.records
    )
    assert any(
        r.levelno == logging.ERROR
        and r.getMessage() == "auction_tick.announce_unsent pending=2 reason=credit_store_unavailable"
        for r in caplog.records
    )
    report_lines = [r for r in caplog.records if r.getMessage().startswith("auction_tick.report ")]
    assert len(report_lines) == 1
    assert report_lines[0].levelno == logging.ERROR
    parsed = json.loads(report_lines[0].getMessage().removeprefix("auction_tick.report "))
    assert parsed["error_count"] == 3
    assert parsed["fence"] == {
        "outcome": "unverified",
        "book_mark": None,
        "ledger_mark": None,
        "stop_reason": None,
        "error_type": "ConnectionError",
    }
    assert parsed["resting"] == [
        {"grade": "advanced", "open_orders": 1, "open_quantity": 4, "pending_orders": 0}
    ]
    captured = capsys.readouterr()
    assert marker not in (caplog.text + captured.out + captured.err)
    assert all(r.exc_info is None for r in caplog.records)


@pytest.mark.parametrize(
    ("outcome", "sends"),
    [
        (FenceOutcome.OPEN, True),
        (FenceOutcome.STOPPED, False),
        (FenceOutcome.UNVERIFIED, False),
        (None, False),
    ],
)
def test_tick_cli_sends_owed_pause_emails_only_when_the_fence_opened_the_book(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    outcome: FenceOutcome | None,
    sends: bool,
) -> None:
    """A book that was put back may have lost the record of an email it has sent.

    ``None`` is a run that could not open the exchange, so the fence never looked.
    """

    class _Fence:
        def check(self) -> FenceReport:
            assert outcome is not None
            return FenceReport(outcome=outcome, book_mark=1, ledger_mark=1)

        def require_verified(self) -> None:
            return None

    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="postgresql://user:pw@localhost/auction",
        auction_grades="advanced",
    )
    service = AuctionService(
        book=_FailingPartsBook(),  # type: ignore[arg-type]
        worker=_FakeDrainWorker([RuntimeError("the drain is not what this is about")]),  # type: ignore[list-item]
        fence=_Fence(),
        fee_bps=cfg.auction_fee_bps,
        grades=cfg.auction_grade_list,
    )
    if outcome is None:

        def _no_exchange() -> None:
            raise ConnectionError("no exchange")

        monkeypatch.setattr(service, "_ensure_pool_open", _no_exchange)
    sent: list[int] = []

    def _announce(_settings: Settings, _service: Any, **_kwargs: Any) -> int:
        sent.append(1)
        return 1

    with caplog.at_level(logging.INFO):
        tick_cli.main(
            ["--no-align"],
            settings=cfg,
            store=InMemoryStore(),
            service=service,
            heartbeat=lambda name, *, settings: None,
            announce_pauses=_announce,
            pending_pauses=lambda _settings, _service: 2,
            sender_available=lambda _settings: True,
        )
    assert sent == ([1] if sends else [])
    unsent = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("auction_tick.announce_unsent")
    ]
    assert unsent == (
        [] if sends else ["auction_tick.announce_unsent pending=2 reason=book_not_open"]
    )


class _FailingPartsBook:
    """A book whose every part fails, for tests of what comes after the parts."""

    def book_id(self) -> str:
        return "0123456789ab"

    def __getattr__(self, name: str) -> Any:
        raise RuntimeError(f"no {name}")


def test_service_tick_when_fence_paused_runs_no_work_and_reports_no_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A paused fence touches no book methods, runs no work, and reports book_id and resting as None."""
    book_calls: list[str] = []

    class _PausedFence:
        def check(self) -> FenceReport:
            return FenceReport(outcome=FenceOutcome.PAUSED)

        def require_verified(self) -> None:
            return None

    class _DeadBook:
        def __getattr__(self, name: str) -> Any:
            def _fail(*_args: object, **_kwargs: object) -> Any:
                book_calls.append(name)
                raise psycopg.OperationalError(f"exchange down on {name}")

            return _fail

    class _DeadWorker:
        def drain(self, *_args: object, **_kwargs: object) -> Any:
            book_calls.append("drain")
            raise AssertionError("drain must not run when paused")

    service = AuctionService(
        book=_DeadBook(),  # type: ignore[arg-type]
        worker=_DeadWorker(),
        fence=_PausedFence(),
        fee_bps=200,
        grades=("advanced", "efficient"),
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        report = service.tick(budget_seconds=40.0, clock=_FakeClock())
    assert book_calls == []
    assert report.rounds == ()
    assert report.sweep == SweepReport(
        lapsed_grants=0,
        calls=0,
        more_remain=False,
        budget_exhausted=False,
        error_type=None,
        duration_ms=0,
    )
    assert report.ledger == LedgerDrainReport(
        applied=0,
        refused=0,
        failed=0,
        calls=0,
        reached_end=False,
        budget_exhausted=False,
        error_type=None,
        duration_ms=0,
    )
    assert report.error_count == 0
    assert report.has_errors is False
    assert report.all_failed is False
    assert report.book_id is None
    assert report.fence == FenceReport(outcome=FenceOutcome.PAUSED)
    assert report.resting is None
    assert not any(
        r.getMessage().startswith(("auction_tick.book_id_unavailable", "auction_tick.resting_unavailable"))
        for r in caplog.records
    )


def test_tick_cli_paused_report_logs_info_skips_heartbeat_and_email_and_exits_zero(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """After a paused report, tick_cli logs at INFO, skips heartbeat and email, and exits 0."""
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="postgresql://user:pw@localhost/auction",
    )
    paused_report = TickReport(
        rounds=(),
        sweep=SweepReport(
            lapsed_grants=0,
            calls=0,
            more_remain=False,
            budget_exhausted=False,
            error_type=None,
            duration_ms=0,
        ),
        ledger=LedgerDrainReport(
            applied=0,
            refused=0,
            failed=0,
            calls=0,
            reached_end=False,
            budget_exhausted=False,
            error_type=None,
            duration_ms=0,
        ),
        error_count=0,
        rounds_duration_ms=0,
        duration_ms=5,
        book_id="0123456789ab",
        fence=FenceReport(outcome=FenceOutcome.PAUSED, ledger_mark=3),
        resting=(),
    )
    fake_service = _FakeCliService(report=paused_report)
    forbid_heartbeat = _ForbiddenCalls("paused run must not write a heartbeat")
    forbid_announce = _ForbiddenCalls("paused run must not run announce_pauses")
    forbid_pending = _ForbiddenCalls("paused run must not run pending_pauses")
    forbid_sender = _ForbiddenCalls("paused run must not check sender_available")

    with caplog.at_level(logging.INFO):
        rc = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            service=fake_service,
            heartbeat=forbid_heartbeat,
            announce_pauses=forbid_announce,
            pending_pauses=forbid_pending,
            sender_available=forbid_sender,
        )
    assert rc == 0
    assert fake_service.closed is True
    assert forbid_heartbeat.calls == []
    assert forbid_announce.calls == []
    assert forbid_pending.calls == []
    assert forbid_sender.calls == []
    report_records = [r for r in caplog.records if r.getMessage().startswith("auction_tick.report ")]
    assert len(report_records) == 1
    assert report_records[0].levelno == logging.INFO
    parsed = json.loads(report_records[0].getMessage().removeprefix("auction_tick.report "))
    assert parsed["fence"]["outcome"] == "paused"
    assert parsed["rounds"] == []
    assert parsed["error_count"] == 0


def test_unavailable_and_unused_credit_stores_refuse_rounds_pause_methods() -> None:
    """Unavailable and schema-only credit store stand-ins raise on the pause switch methods."""
    from trusted_router.token_auction import schema_cli

    unavailable = service_mod._UnavailableCreditStore("ConnectionError")
    with pytest.raises(service_mod._UnavailableDrainError) as get_err:
        unavailable.get_pool_rounds_paused()
    assert get_err.value.error_type == "ConnectionError"
    with pytest.raises(service_mod._UnavailableDrainError) as put_err:
        unavailable.put_pool_rounds_paused(True)
    assert put_err.value.error_type == "ConnectionError"

    unused = schema_cli._UnusedCreditStore()
    with pytest.raises(RuntimeError):
        unused.get_pool_rounds_paused()
    with pytest.raises(RuntimeError):
        unused.put_pool_rounds_paused(True)


def test_tick_runner_runs_multiple_rounds_handles_raise_and_closes_in_order(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """TickRunner reuses one store and service across runs, returns (1, None) on raise, and reports close status."""
    original_store = _STORE_PROXY.target
    fleet_mod.reset_for_tests()
    try:
        configure_store(InMemoryStore())
        cfg = Settings(
            _env_file=None,
            environment="test",
            auction_enabled=True,
            auction_database_url="postgresql://user:pw@localhost/auction",
        )
        events: list[str] = []

        class _ClosableStore(InMemoryStore):
            def __init__(self, *, close_error: Exception | None = None) -> None:
                super().__init__()
                self._close_error = close_error

            def close(self) -> None:
                events.append("store.close")
                if self._close_error is not None:
                    raise self._close_error

        class _MultiRunService:
            def __init__(
                self,
                outcomes: list[TickReport | Exception],
                *,
                close_error: Exception | None = None,
            ) -> None:
                self._outcomes = list(outcomes)
                self._close_error = close_error
                self.calls = 0

            def tick(self, *, budget_seconds: float = 40.0, clock: Any = None) -> TickReport:
                _ = (budget_seconds, clock)
                self.calls += 1
                nxt = self._outcomes.pop(0)
                if isinstance(nxt, Exception):
                    raise nxt
                return nxt

            def close(self) -> None:
                events.append("service.close")
                if self._close_error is not None:
                    raise self._close_error

        built_store = _ClosableStore()
        ok_report = _sample_tick_report(round_outcomes=(RoundOutcome.CLEARED,))
        fail_report = _sample_tick_report(
            round_outcomes=(RoundOutcome.ERROR, RoundOutcome.ERROR),
            sweep_error="OperationalError",
            ledger_error="OperationalError",
        )
        svc = _MultiRunService([ok_report, RuntimeError("tick-boom"), fail_report])
        runner = tick_cli.build_tick_runner(
            cfg,
            store_factory=lambda _s, **_k: built_store,
            service_factory=lambda _s, *, store: svc,
        )
        assert runner is not None
        assert runner.store is built_store
        assert runner.built_store is built_store
        assert runner.store_failure is None
        assert _STORE_PROXY.target is built_store

        heartbeats: list[str] = []
        with caplog.at_level(logging.INFO):
            rc1, rep1 = runner.run_once(
                heartbeat=lambda target, *, settings: heartbeats.append(target),
                pending_pauses=lambda *_a, **_k: 0,
            )
            rc2, rep2 = runner.run_once(
                heartbeat=lambda target, *, settings: heartbeats.append(target),
                pending_pauses=lambda *_a, **_k: 0,
            )
            rc3, rep3 = runner.run_once(
                heartbeat=lambda target, *, settings: heartbeats.append(target),
                pending_pauses=lambda *_a, **_k: 0,
            )

        assert (rc1, rep1) == (0, ok_report)
        assert (rc2, rep2) == (1, None)
        assert (rc3, rep3) == (1, fail_report)
        assert svc.calls == 3
        assert heartbeats == [tick_cli.HEARTBEAT_TARGET]
        assert runner.close() is True
        assert events == ["service.close", "store.close"]

        # Close failure on service alone returns False while still closing built store.
        events.clear()
        ok_store_for_bad_svc = _ClosableStore()
        bad_svc = _MultiRunService([], close_error=OSError("svc-close-boom"))
        runner_bad_svc = tick_cli.build_tick_runner(
            cfg,
            store_factory=lambda _s, **_k: ok_store_for_bad_svc,
            service_factory=lambda _s, *, store: bad_svc,
        )
        assert runner_bad_svc is not None
        caplog.clear()
        with caplog.at_level(logging.ERROR):
            assert runner_bad_svc.close() is False
        assert events == ["service.close", "store.close"]
        assert any(r.getMessage().startswith("auction_tick.close_failed ") for r in caplog.records)
        assert not any(
            r.getMessage().startswith("auction_tick.store_close_failed ") for r in caplog.records
        )

        # Close failure on built store alone also returns False after closing service first.
        events.clear()
        bad_store = _ClosableStore(close_error=OSError("store-close-boom"))
        ok_svc_for_bad_store = _MultiRunService([])
        runner_bad_store = tick_cli.build_tick_runner(
            cfg,
            store_factory=lambda _s, **_k: bad_store,
            service_factory=lambda _s, *, store: ok_svc_for_bad_store,
        )
        assert runner_bad_store is not None
        caplog.clear()
        with caplog.at_level(logging.ERROR):
            assert runner_bad_store.close() is False
        assert events == ["service.close", "store.close"]
        assert not any(
            r.getMessage().startswith("auction_tick.close_failed ") for r in caplog.records
        )
        assert any(
            r.getMessage().startswith("auction_tick.store_close_failed ") for r in caplog.records
        )
    finally:
        fleet_mod.reset_for_tests()
        configure_store(original_store)


def test_tick_adds_missing_configured_grade_and_runs_round_in_same_tick(
    book_env: tuple[AuctionBook, ConnectionPool[Any], str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    book, _, _ = book_env
    # Seed only the plain grade (simulating a database before apply_schema adds the open grade).
    book.apply_schema()
    book.add_grade("advanced")
    assert book.get_grade("advanced-open") is None

    worker = _FakeDrainWorker([_FakeDrainPass(next_after_outbox_id=None)])
    service = _make_tick_service(book, worker, grades=("advanced", "advanced-open"))

    with caplog.at_level(logging.INFO, logger="trusted_router.token_auction.service"):
        report = service.tick(budget_seconds=40.0, clock=_FakeClock(10.0))

    assert report.error_count == 0
    assert report.has_errors is False
    assert [r.grade for r in report.rounds] == ["advanced", "advanced-open"]
    assert [r.outcome for r in report.rounds] == [RoundOutcome.NO_TRADE, RoundOutcome.NO_TRADE]
    assert book.get_grade("advanced-open") is not None

    added_logs = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.INFO and r.getMessage().startswith("auction_tick.grade_added ")
    ]
    assert added_logs == ["auction_tick.grade_added grade=advanced-open"]


def test_tick_missing_grade_concurrent_add_and_failing_second_try(
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)

    def _no_trade(grade: str) -> RoundResult:
        return RoundResult(
            round=Round(
                clear_id=1,
                grade=grade,
                cleared_at=now,
                index_level=100_000_000,
                price=None,
                volume=0,
                demand_at_price=0,
                supply_at_price=0,
            ),
            halted=False,
            expired_order_ids=(),
            grants=(),
            self_match_blocked=(),
        )

    # Case 1: concurrent process adds the grade (add_grade raises ConflictError); retry succeeds.
    class _ConcurrentAddBook:
        def __init__(self) -> None:
            self.run_calls = 0
            self.add_calls = 0
            self.minute_rule: list[bool] = []

        def book_id(self) -> str:
            return "0123456789ab"

        def resting_orders(self) -> tuple[RestingOrders, ...]:
            return ()

        def add_grade(self, grade: str) -> None:
            self.add_calls += 1
            raise ConflictError(f"grade {grade!r} already exists")

        def run_round(
            self,
            grade: str,
            *,
            index_level: int | None = None,
            once_per_minute: bool = False,
        ) -> RoundResult:
            _ = index_level
            self.run_calls += 1
            self.minute_rule.append(once_per_minute)
            if self.run_calls == 1:
                raise NotFoundError(f"grade {grade!r} does not exist")
            return _no_trade(grade)

        def lapse_grants(self, **_kwargs: object) -> LapseResult:
            return LapseResult(grants=(), has_more=False)

    concurrent_book = _ConcurrentAddBook()
    svc_concurrent = _make_tick_service(
        concurrent_book,
        _FakeDrainWorker([_FakeDrainPass(next_after_outbox_id=None)]),
        grades=("professional-open",),
    )
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="trusted_router.token_auction.service"):
        rep = svc_concurrent.tick(budget_seconds=40.0, clock=_FakeClock(10.0))

    assert rep.error_count == 0
    assert rep.rounds[0].outcome is RoundOutcome.NO_TRADE
    assert concurrent_book.add_calls == 1
    assert concurrent_book.run_calls == 2
    assert concurrent_book.minute_rule == [True, True]
    assert not any(
        r.getMessage().startswith("auction_tick.grade_added ") for r in caplog.records
    )

    # Case 2: second try fails (both NotFoundError and another error) -> reported as ERROR, no 3rd try.
    for second_exc, expected_type in (
        (NotFoundError("still missing"), "NotFoundError"),
        (RuntimeError("db broke"), "RuntimeError"),
    ):
        class _SecondFailBook:
            def __init__(self, exc: Exception) -> None:
                self._exc = exc
                self.run_calls = 0
                self.add_calls = 0

            def book_id(self) -> str:
                return "0123456789ab"

            def resting_orders(self) -> tuple[RestingOrders, ...]:
                return ()

            def add_grade(self, grade: str) -> None:
                _ = grade
                self.add_calls += 1

            def run_round(
                self,
                grade: str,
                *,
                index_level: int | None = None,
                once_per_minute: bool = False,
            ) -> RoundResult:
                _ = (grade, index_level, once_per_minute)
                self.run_calls += 1
                if self.run_calls == 1:
                    raise NotFoundError("missing first try")
                raise self._exc

            def lapse_grants(self, **_kwargs: object) -> LapseResult:
                return LapseResult(grants=(), has_more=False)

        failing_book = _SecondFailBook(second_exc)
        svc_fail = _make_tick_service(
            failing_book,
            _FakeDrainWorker([_FakeDrainPass(next_after_outbox_id=None)]),
            grades=("professional-open",),
        )
        rep_fail = svc_fail.tick(budget_seconds=40.0, clock=_FakeClock(10.0))
        assert rep_fail.error_count == 1
        assert rep_fail.rounds[0].outcome is RoundOutcome.ERROR
        assert rep_fail.rounds[0].error_type == expected_type
        assert failing_book.add_calls == 1
        assert failing_book.run_calls == 2


def test_tick_missing_grade_second_try_keeps_the_minute_rule(
    book_env: tuple[AuctionBook, ConnectionPool[Any], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another worker adds the grade and holds its round before this tick's second try.

    The second try must still be a once-a-minute round: it is refused as too
    soon, and the grade has cleared once in that minute, not twice.
    """
    book, pool, _ = book_env
    book.apply_schema()
    assert book.get_grade("advanced-open") is None
    db_now = [datetime(2030, 5, 1, 12, 0, 5, tzinfo=UTC)]
    monkeypatch.setattr(book_mod, "_clock_timestamp", lambda _conn: db_now[0])

    class _RacedBook:
        def __init__(self) -> None:
            self.minute_rule: list[bool] = []
            self.add_refused = 0

        def book_id(self) -> str:
            return book.book_id()

        def resting_orders(self) -> tuple[RestingOrders, ...]:
            return book.resting_orders()

        def add_grade(self, grade: str) -> Any:
            try:
                return book.add_grade(grade)
            except ConflictError:
                self.add_refused += 1
                raise

        def run_round(
            self,
            grade: str,
            *,
            index_level: int | None = None,
            once_per_minute: bool = False,
        ) -> RoundResult:
            self.minute_rule.append(once_per_minute)
            if len(self.minute_rule) == 1:
                # The other worker: it adds the grade and holds this minute's round.
                book.add_grade(grade)
                other = book.run_round(grade, index_level=index_level, once_per_minute=True)
                assert other.round is not None and other.too_soon is False
                db_now[0] = datetime(2030, 5, 1, 12, 0, 6, tzinfo=UTC)
                raise NotFoundError(f"grade {grade!r} does not exist")
            return book.run_round(grade, index_level=index_level, once_per_minute=once_per_minute)

        def lapse_grants(self, **kwargs: Any) -> LapseResult:
            return book.lapse_grants(**kwargs)

    raced = _RacedBook()
    service = _make_tick_service(
        raced,
        _FakeDrainWorker([_FakeDrainPass(next_after_outbox_id=None)]),
        grades=("advanced-open",),
    )
    report = service.tick(budget_seconds=40.0, clock=_FakeClock(10.0))

    assert raced.minute_rule == [True, True]
    assert raced.add_refused == 1
    assert report.error_count == 0
    assert [r.outcome for r in report.rounds] == [RoundOutcome.REFUSED]
    assert report.rounds[0].refused_reason == "too_soon"
    with pool.connection() as conn:
        rounds = conn.execute(
            "SELECT count(*) FROM auction_clears WHERE grade = %s", ["advanced-open"]
        ).fetchone()
    assert rounds is not None and rounds[0] == 1


@pytest.mark.parametrize(
    "fence_report",
    [
        FenceReport(outcome=FenceOutcome.PAUSED),
        FenceReport(outcome=FenceOutcome.STOPPED, stop_reason="stopped"),
        FenceReport(outcome=FenceOutcome.UNVERIFIED, error_type="RuntimeError"),
    ],
)
def test_tick_does_not_add_missing_grade_when_fence_is_closed(
    book_env: tuple[AuctionBook, ConnectionPool[Any], str],
    fence_report: FenceReport,
) -> None:
    book, _, _ = book_env
    book.apply_schema()
    assert book.get_grade("advanced-open") is None

    add_calls: list[str] = []
    attempts: list[str] = []

    class _TrackingBook:
        def book_id(self) -> str:
            return book.book_id()

        def resting_orders(self) -> tuple[RestingOrders, ...]:
            return book.resting_orders()

        def add_grade(self, grade: str) -> None:
            add_calls.append(grade)
            raise AssertionError("add_grade must not be called while fence is closed")

        def run_round(self, *_args: object, **_kwargs: object) -> RoundResult:
            # The tick turns an exception into an error report, so the attempt
            # itself is recorded: the assertion alone would not fail the test.
            attempts.append("run_round")
            raise AssertionError("run_round must not be called while fence is closed")

        def lapse_grants(self, *_args: object, **_kwargs: object) -> LapseResult:
            attempts.append("lapse_grants")
            raise AssertionError("lapse_grants must not be called while fence is closed")

    class _ClosedFence:
        def check(self) -> FenceReport:
            return fence_report

        def require_verified(self) -> None:
            return None

    svc = AuctionService(
        book=_TrackingBook(),  # type: ignore[arg-type]
        worker=_FakeDrainWorker([]),
        fence=_ClosedFence(),
        fee_bps=550,
        grades=("advanced-open",),
    )
    report = svc.tick(budget_seconds=40.0, clock=_FakeClock(10.0))
    assert add_calls == []
    assert attempts == []
    # A paused book reports no round; a stopped or unverified one reports each
    # grade as refused by the fence, never as an error the book itself raised.
    expected_error = {
        FenceOutcome.PAUSED: [],
        FenceOutcome.STOPPED: ["BookStopped"],
        FenceOutcome.UNVERIFIED: [fence_report.error_type],
    }[fence_report.outcome]
    assert [r.error_type for r in report.rounds] == expected_error
    assert book.get_grade("advanced-open") is None
