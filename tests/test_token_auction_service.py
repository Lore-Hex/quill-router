"""Tests for token-auction settings, service wiring, index levels, ticks, and CLIs."""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import secrets
import stat
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg_pool import ConnectionPool, PoolClosed
from pydantic import ValidationError

import trusted_router.token_auction.schema_cli as schema_cli
import trusted_router.token_auction.service as service_mod
import trusted_router.token_auction.tick_cli as tick_cli
from tests.fakes.production_storage import PRODUCTION_SPANNER_STORAGE
from trusted_router.config import (
    AUCTION_MAX_OFFERED_GRANT_AGE_SECONDS,
    SERVICE_SURFACE_SECRET_OWNERS,
    Settings,
    parse_auction_grades,
    validate_auction_ca_pem,
    validate_auction_database_schema,
)
from trusted_router.content import token_index as real_token_index
from trusted_router.storage import InMemoryStore
from trusted_router.storage_postgres import _IamTokenConnectionPool
from trusted_router.synthetic.fleet import BUILTIN_HEARTBEAT_TARGETS
from trusted_router.token_auction import GRADE_INDEX_CODES
from trusted_router.token_auction.book import (
    DEFAULT_LAPSE_LIMIT,
    MAX_OFFERED_AGE_SECONDS,
    AuctionBook,
    LapseResult,
    RoundResult,
    RuleError,
)
from trusted_router.token_auction.ledger import AuctionLedgerWorker
from trusted_router.token_auction.lifecycle import OnDeadline
from trusted_router.token_auction.pricing import (
    MAX_INDEX_LEVEL,
    order_hold_microdollars,
    split_fee,
    usage_cost_microdollars,
)
from trusted_router.token_auction.service import (
    DEFAULT_DRAIN_LIMIT,
    GCP_SQL_LOGIN_SCOPE,
    AuctionService,
    AuctionUnavailable,
    GradeRoundReport,
    LedgerDrainReport,
    RoundOutcome,
    SchemaApplyReport,
    SweepReport,
    TickReport,
    _gcp_iam_token_provider,
    build_auction_service,
    get_auction_service,
    reset_auction_service_for_tests,
)
from trusted_router.typed_balance import live_credit_summary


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


_TEST_CA_PEM_1 = (
    "-----BEGIN CERTIFICATE-----\n"
    "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAtestcertbodyone12345\n"
    "-----END CERTIFICATE-----\n"
)
_TEST_CA_PEM_BUNDLE = (
    _TEST_CA_PEM_1
    + "\n-----BEGIN CERTIFICATE-----\n"
    + "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAtestcertbodytwo67890\n"
    + "-----END CERTIFICATE-----\n"
)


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
        "forbidden = ('psycopg', 'psycopg_pool', 'trusted_router.token_auction.book'); "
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


def test_auction_settings_defaults() -> None:
    cfg = Settings(_env_file=None, environment="test")

    assert cfg.auction_enabled is False
    assert cfg.auction_database_url is None
    assert cfg.auction_database_auth == "password"
    assert cfg.auction_database_schema == "auction"
    assert cfg.auction_database_ca_pem is None
    assert cfg.auction_fee_bps == 550
    assert cfg.auction_grades == "advanced,professional,efficient"
    assert cfg.auction_grade_list == ("advanced", "professional", "efficient")
    assert cfg.auction_index_max_age_days == 7
    assert cfg.auction_offered_grant_max_age_seconds == 180
    assert cfg.auction_round_min_interval_seconds == 45
    assert cfg.auction_pool_max_size == 4
    assert cfg.auction_lock_pool_max_size == 2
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
        ("auction_round_min_interval_seconds", (0, 45, 3600), (-1, 3601)),
        ("auction_pool_max_size", (1, 4, 50), (0, -1, 51)),
        ("auction_lock_pool_max_size", (1, 2, 10), (0, -1, 11)),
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
    assert parse_auction_grades("efficient, frontier, advanced , professional") == (
        "efficient",
        "frontier",
        "advanced",
        "professional",
    )
    assert set(GRADE_INDEX_CODES) == {"frontier", "advanced", "professional", "efficient"}
    cfg = Settings(_env_file=None, environment="test", auction_grades="frontier, efficient")
    assert cfg.auction_grade_list == ("frontier", "efficient")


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


def test_auction_database_url_rejects_malformed_libpq_and_hides_value() -> None:
    bad = "not_a_valid_dsn_super_secret_token"
    with pytest.raises(ValidationError) as exc_info:
        Settings(
            _env_file=None,
            environment="test",
            auction_enabled=True,
            auction_database_url=bad,
        )
    assert "valid libpq connection string" in str(exc_info.value)
    assert "super_secret_token" not in str(exc_info.value)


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
    ],
)
def test_auction_ca_pem_accepts_valid_certificates_and_stays_in_repr(pem: str) -> None:
    normalized = validate_auction_ca_pem(pem)
    assert normalized.endswith("\n")
    cfg = Settings(_env_file=None, environment="test", auction_database_ca_pem=pem)
    assert "BEGIN CERTIFICATE" in repr(cfg)
    assert "auction_database_ca_pem" not in SERVICE_SURFACE_SECRET_OWNERS


@pytest.mark.parametrize(
    "bad_pem",
    [
        "not a certificate at all",
        "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n",
        "-----BEGIN RSA PRIVATE KEY-----\nAAAA\n-----END RSA PRIVATE KEY-----\n",
        "-----BEGIN EC PRIVATE KEY-----\nAAAA\n-----END EC PRIVATE KEY-----\n",
        "-----BEGIN CERTIFICATE-----\nMIIBIjANBgkq\n",
        "MIIBIjANBgkq\n-----END CERTIFICATE-----\n",
        "-----BEGIN CERTIFICATE-----\n-----END CERTIFICATE-----\n",
        "-----BEGIN CERTIFICATE-----\n   \n-----END CERTIFICATE-----\n",
        "-----BEGIN CERTIFICATE-----\n***not-base64***\n-----END CERTIFICATE-----\n",
        _TEST_CA_PEM_1 + "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n",
        _TEST_CA_PEM_1 + "-----BEGIN CERTIFICATE-----\ntruncated",
        "junk\n" + _TEST_CA_PEM_1,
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
        assert service._lock_pool is not None
        assert isinstance(service._book_pool.kwargs, dict)
        assert isinstance(service._lock_pool.kwargs, dict)
        book_cert = service._book_pool.kwargs.get("sslrootcert")
        lock_cert = service._lock_pool.kwargs.get("sslrootcert")
        assert isinstance(book_cert, str) and book_cert
        # Created ONCE and shared by both pools, never injected into stored conninfo.
        assert book_cert == lock_cert
        ca_path = book_cert
        assert ca_path not in service._book_pool.conninfo
        assert ca_path not in service._lock_pool.conninfo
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
    disabled = Settings(_env_file=None, environment="test", auction_enabled=False)
    with pytest.raises(AuctionUnavailable):
        build_auction_service(disabled, store=InMemoryStore())
    with pytest.raises(AuctionUnavailable):
        get_auction_service(disabled)

    unconfigured = Settings.model_construct(
        environment="test",
        auction_enabled=True,
        auction_database_url=None,
    )
    with pytest.raises(AuctionUnavailable):
        build_auction_service(unconfigured, store=InMemoryStore())


def test_build_auction_service_creates_two_separate_lazy_pools_without_connecting() -> None:
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
        auction_fee_bps=600,
        auction_grades="frontier,efficient",
        auction_pool_max_size=7,
        auction_lock_pool_max_size=3,
    )
    service = build_auction_service(cfg, store=InMemoryStore())
    try:
        assert isinstance(service.book, AuctionBook)
        assert isinstance(service.worker, AuctionLedgerWorker)
        assert service.fee_bps == 600
        assert service.grades == ("frontier", "efficient")
        assert service._book_pool is not None
        assert service._lock_pool is not None
        assert service._book_pool is not service._lock_pool
        # Ordinary ConnectionPool instances, never subclasses reaching into internals.
        assert type(service._book_pool) is ConnectionPool
        assert type(service._lock_pool) is ConnectionPool
        assert service._book_pool.closed is True
        assert service._lock_pool.closed is True
        assert service._book_pool.max_size == 7
        assert service._lock_pool.max_size == 3
        assert service.book._pool is service._book_pool
        assert service.worker._book is service.book
        assert service.worker._lock_pool is service._lock_pool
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


def test_build_auction_service_gcp_iam_uses_iam_pool_and_injectable_provider(
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[int] = []
    issued = "gcp-iam-token-do-not-log-12345"

    def fake_token_provider() -> str:
        calls.append(1)
        return issued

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
            assert type(service._book_pool) is _IamTokenConnectionPool
            assert type(service._lock_pool) is _IamTokenConnectionPool
            assert service._book_pool.closed is True
            assert service._lock_pool.closed is True
            assert calls == []

            # Verify _connect invokes token_provider and sets password without real DB I/O.
            seen_kwargs: dict[str, Any] = {}

            class _FakeConn:
                _pool: Any = None
                pgconn: Any = None

                @classmethod
                def connect(cls, conninfo: str, **kwargs: Any) -> _FakeConn:
                    seen_kwargs.update(kwargs)
                    return cls()

            service._book_pool.connection_class = _FakeConn  # type: ignore[assignment]
            service._book_pool._configure = None
            service._book_pool._connect()
            assert calls == [1]
            assert seen_kwargs["password"] == issued
        finally:
            service.close()

    assert issued not in caplog.text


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

    assert "iam-access-token-" not in caplog.text


def test_get_auction_service_returns_singleton_and_resets() -> None:
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
    )
    first = get_auction_service(cfg)
    second = get_auction_service(cfg)
    assert first is second

    reset_auction_service_for_tests()
    third = get_auction_service(cfg)
    assert third is not first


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
        assert service._lock_pool is not None
        assert service._book_pool.closed is True
        assert service._lock_pool.closed is True
        exists_before = admin_conn.execute(
            "SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname = %s",
            [scratch_schema],
        ).fetchone()
        assert exists_before is None

        first_report = service.apply_schema()
        assert first_report == SchemaApplyReport(
            schema=scratch_schema,
            schema_created=True,
            added_grades=("advanced", "professional", "efficient"),
        )
        assert service._book_pool.closed is False
        # Lock pool stays closed until the worker actually uses it.
        assert service._lock_pool.closed is True

        # Tables land in the configured schema and never in public.
        expected_tables = {
            "auction_grades",
            "auction_offers",
            "auction_orders",
            "auction_clears",
            "auction_grants",
            "auction_ledger_outbox",
            "auction_events",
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

        # Second call is safe, does not recreate the schema, and adds nothing.
        assert service.apply_schema() == SchemaApplyReport(
            schema=scratch_schema,
            schema_created=False,
            added_grades=(),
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
        )
        assert service2.apply_schema() == SchemaApplyReport(
            schema=scratch_schema,
            schema_created=False,
            added_grades=(),
        )
    finally:
        service2.close()


def test_lock_pool_resolves_auction_orders_to_configured_schema(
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
    )
    service = build_auction_service(cfg, store=InMemoryStore())
    try:
        service.apply_schema()
        expected_oid_row = admin_conn.execute(
            """
            SELECT c.oid
            FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = %s AND c.relname = 'auction_orders'
            """,
            [scratch_schema],
        ).fetchone()
        assert expected_oid_row is not None
        expected_oid = int(expected_oid_row[0])

        assert service._lock_pool is not None
        # Still closed after apply_schema; first tick opens the lock pool for ledger drain.
        assert service._lock_pool.closed is True
        report = service.tick(budget_seconds=40.0, clock=_FakeClock())
        assert report.error_count == 0
        assert service._lock_pool.closed is False

        with service._lock_pool.connection() as conn:
            row = conn.execute(
                """
                SELECT 'auction_orders'::regclass::oid,
                       c.relnamespace::regnamespace::text,
                       current_schemas(false),
                       current_setting('TIMEZONE')
                FROM pg_catalog.pg_class c
                WHERE c.oid = 'auction_orders'::regclass
                """
            ).fetchone()
            assert row is not None
            assert int(row[0]) == expected_oid
            assert row[1] == scratch_schema
            assert row[2] == [scratch_schema]
            assert row[3] == "UTC"
    finally:
        service.close()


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
        assert service._lock_pool is not None and service._lock_pool.closed is True
        service.apply_schema()
        assert service._book_pool.closed is False
        assert service._lock_pool.closed is True
        report = service.tick(budget_seconds=40.0, clock=_FakeClock())
        assert report.error_count == 0
        assert service._lock_pool.closed is False
    finally:
        service.close()
        service.close()  # idempotent

    assert service._book_pool is not None and service._book_pool.closed is True
    assert service._lock_pool is not None and service._lock_pool.closed is True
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
        assert first == SchemaApplyReport(
            schema=schema,
            schema_created=True,
            added_grades=("advanced", "efficient"),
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


def _index_only_service(*, max_age_days: int = 7) -> AuctionService:
    return AuctionService(
        book=None,  # type: ignore[arg-type]
        worker=None,  # type: ignore[arg-type]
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
    assert "stale_index" in warnings[0].getMessage()


@pytest.mark.parametrize(
    ("grade", "module_attrs"),
    [
        ("nonexistent", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": 100}}}),
        ("advanced", {"AS_OF_ISO": None, "QUOTES": {"A": {"value": 100}}}),
        ("advanced", {"AS_OF_ISO": "not-a-date", "QUOTES": {"A": {"value": 100}}}),
        ("advanced", {"AS_OF_ISO": "2026-02-30", "QUOTES": {"A": {"value": 100}}}),
        ("advanced", {"AS_OF_ISO": "20261205", "QUOTES": {"A": {"value": 100}}}),
        ("advanced", {"AS_OF_ISO": 20261205, "QUOTES": {"A": {"value": 100}}}),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": None}),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {}}),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": "not-a-dict"}}),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {}}}),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": None}}}),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": True}}}),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": False}}}),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": "100"}}}),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": [100]}}}),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": float("nan")}}}),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": float("inf")}}}),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": float("-inf")}}}),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": 0}}}),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": -10}}}),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": 0.0000004}}}),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": 1_000_000.0000005}}}),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": 1_000_001}}}),
        ("advanced", {"AS_OF_ISO": "2026-12-05", "QUOTES": {"A": {"value": 1e300}}}),
    ],
)
def test_index_level_returns_none_and_logs_one_warning_for_every_bad_input(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    grade: str,
    module_attrs: dict[str, object],
) -> None:
    monkeypatch.setattr(service_mod, "token_index", SimpleNamespace(**module_attrs))
    svc = _index_only_service(max_age_days=7)

    with caplog.at_level(logging.WARNING):
        result = svc.index_level(grade, today=date(2026, 12, 5))

    assert result is None
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "reason=" in warnings[0].getMessage()


# --- Step 4: The market tick -------------------------------------------------


@dataclass(frozen=True)
class _FakeDrainPass:
    applied: int = 0
    refused: int = 0
    skipped: int = 0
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
    grades: tuple[str, ...] = ("advanced", "professional", "efficient"),
    offered_grant_max_age_seconds: int = 180,
) -> AuctionService:
    return AuctionService(
        book=book,
        worker=worker,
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
        [_FakeDrainPass(applied=2, refused=1, skipped=0, failed=0, next_after_outbox_id=None)]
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
    assert pro.outcome is RoundOutcome.REFUSED
    assert pro.refused_reason is not None and "busy" in pro.refused_reason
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
            min_interval_seconds: int = 0,
        ) -> RoundResult:
            if grade == "advanced":
                raise RuntimeError("synthetic round failure")
            return self._inner.run_round(
                grade,
                index_level=index_level,
                min_interval_seconds=min_interval_seconds,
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
    assert any(r.exc_info is not None for r in caplog.records)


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
            min_interval_seconds: int = 0,
        ) -> RoundResult:
            return self._inner.run_round(
                grade,
                index_level=index_level,
                min_interval_seconds=min_interval_seconds,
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


def test_tick_drain_follows_cursor_to_end_and_stops_at_budget(
    book_env: tuple[AuctionBook, ConnectionPool[Any], str],
) -> None:
    book, _, _ = book_env
    # Case 1: drain follows cursor 0 -> 10 -> 25 -> None.
    worker_full = _FakeDrainWorker(
        [
            _FakeDrainPass(applied=3, refused=1, skipped=0, failed=0, next_after_outbox_id=10),
            _FakeDrainPass(applied=4, refused=0, skipped=2, failed=1, next_after_outbox_id=25),
            _FakeDrainPass(applied=1, refused=0, skipped=0, failed=0, next_after_outbox_id=None),
        ]
    )
    svc = _make_tick_service(book, worker_full, grades=("advanced",))
    svc.apply_schema()

    report_full = svc.tick(budget_seconds=40.0, clock=_FakeClock())
    assert worker_full.calls == [(100, 0), (100, 10), (100, 25)]
    assert report_full.ledger.applied == 8
    assert report_full.ledger.refused == 1
    assert report_full.ledger.skipped == 2
    assert report_full.ledger.failed == 1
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
            min_interval_seconds: int = 0,
        ) -> RoundResult:
            clock.advance(25.0)
            return self._inner.run_round(
                grade,
                index_level=index_level,
                min_interval_seconds=min_interval_seconds,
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
            min_interval_seconds: int = 0,
        ) -> RoundResult:
            return self._inner.run_round(
                grade,
                index_level=index_level,
                min_interval_seconds=min_interval_seconds,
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
    assert any(r.exc_info is not None for r in caplog.records)


def test_tick_all_parts_failing_sets_all_failed_and_base_exception_propagates() -> None:
    class _AlwaysFailingBook:
        def run_round(
            self,
            grade: str,
            *,
            index_level: int | None = None,
            min_interval_seconds: int = 0,
        ) -> RoundResult:
            _ = (grade, index_level, min_interval_seconds)
            raise RuntimeError("db down")

        def lapse_grants(
            self,
            *,
            offered_max_age_seconds: int,
            limit: int = DEFAULT_LAPSE_LIMIT,
        ) -> LapseResult:
            raise RuntimeError("db down")

    failing_worker = _FakeDrainWorker([RuntimeError("ledger down")])
    svc = _make_tick_service(_AlwaysFailingBook(), failing_worker, grades=("advanced", "efficient"))
    report = svc.tick(budget_seconds=40.0, clock=_FakeClock())

    assert report.error_count == 4
    assert report.has_errors is True
    assert report.all_failed is True

    class _KeyboardInterruptBook:
        def run_round(
            self,
            grade: str,
            *,
            index_level: int | None = None,
            min_interval_seconds: int = 0,
        ) -> RoundResult:
            _ = (grade, index_level, min_interval_seconds)
            raise KeyboardInterrupt

    svc_kb = _make_tick_service(
        _KeyboardInterruptBook(),
        _FakeDrainWorker([]),
        grades=("advanced",),
    )
    with pytest.raises(KeyboardInterrupt):
        svc_kb.tick(budget_seconds=40.0, clock=_FakeClock())


def test_end_to_end_money_path_with_real_book_worker_and_credit_store(
    pg_dsn: str,
    scratch_schema: str,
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
        auction_round_min_interval_seconds=0,
    )
    service = build_auction_service(cfg, store=store)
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

        # Tick 2: the funded order crosses the offer and clears into a grant.
        tick_clear = service.tick(budget_seconds=40.0, clock=_FakeClock())
        assert tick_clear.error_count == 0
        assert tick_clear.rounds[0].outcome is RoundOutcome.CLEARED
        assert tick_clear.rounds[0].price == offer_price
        assert tick_clear.rounds[0].volume == 3
        assert tick_clear.rounds[0].grants == 1
        assert tick_clear.ledger.applied == 0

        # Claim the grant and settle it with service.fee_bps (550 bps) and usage that
        # exercises non-exact fee rounding and leaves a positive leftover hold.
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

        # Tick 3: the real worker applies the provider charge and releases the leftover hold.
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

        # Extra tick moves nothing.
        tick_noop = service.tick(budget_seconds=40.0, clock=_FakeClock())
        assert tick_noop.error_count == 0
        assert tick_noop.rounds[0].outcome is RoundOutcome.NO_TRADE
        assert tick_noop.sweep.lapsed_grants == 0
        assert tick_noop.ledger.applied == 0
        assert tick_noop.ledger.refused == 0
        assert tick_noop.ledger.skipped == 0
        assert tick_noop.ledger.failed == 0
        assert tick_noop.ledger.reached_end is True

        buyer_final = live_credit_summary(buyer_id, store=store)
        seller_final = live_credit_summary(seller_id, store=store)
        assert buyer_final == buyer_after
        assert seller_final == seller_after
    finally:
        service.close()


def test_tick_passes_round_min_interval_seconds_and_reports_refused_reason() -> None:
    class _SpyBook:
        def __init__(self, *, refused_grade: str | None = None) -> None:
            self.calls: list[tuple[str, int | None, int | None]] = []
            self._refused_grade = refused_grade

        def run_round(
            self,
            grade: str,
            *,
            index_level: int | None = None,
            min_interval_seconds: int | None = None,
        ) -> RoundResult:
            self.calls.append((grade, index_level, min_interval_seconds))
            if grade == self._refused_grade:
                return RoundResult(
                    round=None,
                    halted=False,
                    expired_order_ids=(),
                    grants=(),
                    self_match_blocked=(),
                    refused_reason="last round too recent",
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

    # Default min interval (45s) is forwarded on every run_round call.
    spy_default = _SpyBook(refused_grade="professional")
    svc_default = AuctionService(
        book=spy_default,  # type: ignore[arg-type]
        worker=_FakeDrainWorker([_FakeDrainPass(next_after_outbox_id=None)]),
        fee_bps=550,
        grades=("advanced", "professional"),
    )
    report = svc_default.tick(budget_seconds=40.0, clock=_FakeClock())
    assert [(g, mi) for g, _idx, mi in spy_default.calls] == [
        ("advanced", 45),
        ("professional", 45),
    ]
    assert report.error_count == 0
    assert report.rounds[1].outcome is RoundOutcome.REFUSED
    assert report.rounds[1].refused_reason == "last round too recent"

    # Configured value from Settings flows through build_auction_service into AuctionService.
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="host=127.0.0.1 port=1 dbname=auction user=u password=pw",
        auction_grades="frontier,efficient",
        auction_round_min_interval_seconds=120,
    )
    built = build_auction_service(cfg, store=InMemoryStore())
    try:
        spy_custom = _SpyBook()
        built._book = spy_custom  # type: ignore[assignment]
        built._worker = _FakeDrainWorker([_FakeDrainPass(next_after_outbox_id=None)])
        built._book_pool = None
        built._lock_pool = None
        built.tick(budget_seconds=40.0, clock=_FakeClock())
        assert [(g, mi) for g, _idx, mi in spy_custom.calls] == [
            ("frontier", 120),
            ("efficient", 120),
        ]
    finally:
        built.close()


@pytest.mark.parametrize("bad_interval", [-1, 3601, True, False, 1.5, "45"])
def test_book_run_round_min_interval_placeholder_validates_bounds(bad_interval: object) -> None:
    book = AuctionBook(None)  # type: ignore[arg-type]
    with pytest.raises(RuleError, match="min_interval_seconds"):
        book.run_round("advanced", min_interval_seconds=bad_interval)  # type: ignore[arg-type]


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
            refused_reason="busy" if outcome is RoundOutcome.REFUSED else None,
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
        skipped=0,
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
    ) -> None:
        self.report = report or _sample_tick_report()
        self.tick_error = tick_error
        self.added_grades = added_grades
        self.schema = schema
        self.schema_created = schema_created
        self.schema_error = schema_error
        self.grades = grades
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
        (datetime(2026, 12, 5, 12, 0, 4, 999_999, tzinfo=UTC), 0.0),
        (datetime(2026, 12, 5, 12, 0, 5, 0, tzinfo=UTC), 55.0),
        (datetime(2026, 12, 5, 12, 0, 15, 0, tzinfo=UTC), 45.0),
        (datetime(2026, 12, 5, 12, 0, 30, 500_000, tzinfo=UTC), 29.5),
        (datetime(2026, 12, 5, 12, 0, 58, 250_000, tzinfo=UTC), 1.75),
        (datetime(2026, 12, 5, 12, 0, 59, 0, tzinfo=UTC), 1.0),
        (datetime(2026, 12, 5, 12, 0, 59, 750_000, tzinfo=UTC), 0.25),
        # Non-UTC timezone offset converts cleanly to UTC.
        (datetime(2026, 12, 5, 7, 0, 59, 0, tzinfo=timezone(timedelta(hours=-5))), 1.0),
    ],
)
def test_tick_cli_alignment_arithmetic(wall_time: datetime, expected_wait: float) -> None:
    assert tick_cli.align_wait_seconds(wall_time) == pytest.approx(expected_wait)


def test_tick_cli_off_switch_exits_zero_without_connecting_or_sleeping(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg = Settings(_env_file=None, environment="test", auction_enabled=False)
    sleeps: list[float] = []
    heartbeats: list[str] = []

    def forbid(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("must not connect or build resources when disabled")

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
    assert sleeps == []
    assert heartbeats == []
    disabled_logs = [r for r in caplog.records if "auction_tick.disabled" in r.getMessage()]
    assert len(disabled_logs) == 1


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
            now=lambda: datetime(2026, 12, 5, 12, 0, 52, 500_000, tzinfo=UTC),
            sleep=sleeps.append,
            heartbeat=lambda name, *, settings: heartbeats.append((name, settings)),
        )

    assert rc == 0
    assert sleeps == [pytest.approx(7.5)]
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
        now=lambda: datetime(2026, 12, 5, 12, 0, 30, 0, tzinfo=UTC),
        sleep=sleeps.append,
        heartbeat=lambda name, *, settings: heartbeats.append(name),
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
        )

    assert rc == 1
    assert fake_service.closed is True
    assert heartbeats == []
    report_records = [r for r in caplog.records if r.getMessage().startswith("auction_tick.report ")]
    assert len(report_records) == 1
    assert report_records[0].levelno == logging.ERROR


def test_tick_cli_closes_service_even_when_tick_raises() -> None:
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url="postgresql://user:pw@localhost/auction",
    )
    fake_service = _FakeCliService(tick_error=RuntimeError("unexpected crash"))
    heartbeats: list[str] = []

    with pytest.raises(RuntimeError, match="unexpected crash"):
        tick_cli.main(
            ["--no-align"],
            settings=cfg,
            service=fake_service,
            heartbeat=lambda name, *, settings: heartbeats.append(name),
        )

    assert fake_service.closed is True
    assert heartbeats == []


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
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg = Settings(_env_file=None, environment="test", auction_enabled=False)

    def forbid(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("must not connect or build resources when disabled")

    with caplog.at_level(logging.INFO):
        rc = schema_cli.main(
            [],
            settings=cfg,
            store_factory=forbid,
            service_factory=forbid,
        )

    assert rc == 1
    assert any("TR_AUCTION_ENABLED" in r.getMessage() for r in caplog.records)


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

    failing_service = _FakeCliService(schema_error=RuntimeError("ddl failed"))
    with pytest.raises(RuntimeError, match="ddl failed"):
        schema_cli.main([], settings=cfg, service=failing_service)
    assert failing_service.closed is True

    def broken_factory(*_args: object, **_kwargs: object) -> Any:
        raise RuntimeError(f"cannot init {dsn} token={iam_tok}")

    with caplog.at_level(logging.DEBUG):
        rc = schema_cli.main(
            [],
            settings=cfg,
            store=InMemoryStore(),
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
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_url=pg_dsn,
        auction_database_schema=scratch_schema,
        auction_grades="advanced,efficient",
    )
    with caplog.at_level(logging.INFO):
        assert schema_cli.main([], settings=cfg, store=InMemoryStore()) == 0
        # Second run is idempotent and still exits 0.
        assert schema_cli.main([], settings=cfg, store=InMemoryStore()) == 0

    applied_records = [
        json.loads(r.getMessage().removeprefix("auction_schema.applied "))
        for r in caplog.records
        if r.getMessage().startswith("auction_schema.applied ")
    ]
    assert len(applied_records) == 2
    assert applied_records[0]["schema"] == scratch_schema
    assert applied_records[0]["schema_created"] is True
    assert applied_records[0]["added_grades"] == ["advanced", "efficient"]
    assert applied_records[1]["schema"] == scratch_schema
    assert applied_records[1]["schema_created"] is False
    assert applied_records[1]["added_grades"] == []


def test_tick_cli_happy_path_never_prints_or_logs_dsn_or_iam_token(
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dsn_pw = "tick-happy-db-secret-998877"
    iam_tok = "tick-happy-iam-token-665544"
    dsn = f"postgresql://auction:{dsn_pw}@db.example/auction"
    cfg = Settings(
        _env_file=None,
        environment="test",
        auction_enabled=True,
        auction_database_auth="gcp-iam",
        auction_database_url=dsn,
    )
    fake_service = _FakeCliService(report=_sample_tick_report(round_outcomes=(RoundOutcome.CLEARED,)))

    def fake_service_factory(settings: Settings, *, store: Any) -> _FakeCliService:
        _ = (settings, store, iam_tok)
        return fake_service

    with caplog.at_level(logging.DEBUG):
        rc = tick_cli.main(
            ["--no-align"],
            settings=cfg,
            store=InMemoryStore(),
            service_factory=fake_service_factory,
            heartbeat=lambda name, *, settings: None,
        )

    assert rc == 0
    captured = capsys.readouterr()
    combined = captured.out + captured.err + caplog.text
    for secret in (dsn, dsn_pw, iam_tok):
        assert secret not in combined


def test_tick_report_omits_schema_dsn_and_ca_path_and_docstring_explains_heartbeat() -> None:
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
                min_interval_seconds: int = 0,
            ) -> RoundResult:
                _ = (grade, index_level, min_interval_seconds)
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
        service._lock_pool = None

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
                min_interval_seconds: int = 0,
            ) -> RoundResult:
                _ = (grade, index_level, min_interval_seconds)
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

        report = service.tick(budget_seconds=40.0, clock=_FakeClock())
        serialized = json.dumps(report.as_dict(), sort_keys=True)
        for forbidden in (schema_name, dsn, dsn_pw, ca_path):
            assert forbidden not in serialized
    finally:
        service.close()
    assert not os.path.exists(ca_path)
