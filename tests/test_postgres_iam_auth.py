from __future__ import annotations

import sys
import types
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg_pool import ConnectionPool

import trusted_router.storage_postgres as storage_postgres
from trusted_router.config import Settings
from trusted_router.storage import create_store
from trusted_router.storage_postgres import (
    PostgresStore,
    _aws_dsql_connection_details,
    _aws_dsql_token_provider,
    _IamTokenConnectionPool,
)


def test_iam_pool_refreshes_token_before_every_physical_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    generated = 0
    observed: list[tuple[str, float | None]] = []

    def token_provider() -> str:
        nonlocal generated
        generated += 1
        return f"token-{generated}"

    def fake_connect(self: ConnectionPool[Any], timeout: float | None = None) -> object:
        assert isinstance(self.kwargs, dict)
        observed.append((str(self.kwargs["password"]), timeout))
        return object()

    monkeypatch.setattr(ConnectionPool, "_connect", fake_connect)
    pool = _IamTokenConnectionPool(
        conninfo="postgresql://admin@cluster.example/postgres",
        token_provider=token_provider,
        min_size=0,
        max_size=1,
        open=False,
    )

    pool._connect()
    pool._connect(2.5)

    assert generated == 2
    assert observed == [("token-1", None), ("token-2", 2.5)]


def test_empty_iam_auth_does_not_import_boto3(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakePool:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        def close(self) -> None:
            pass

    monkeypatch.delitem(sys.modules, "boto3", raising=False)
    monkeypatch.setattr(storage_postgres, "ConnectionPool", FakePool)

    store = PostgresStore("postgresql://postgres.example/test")
    try:
        assert "boto3" not in sys.modules
        assert isinstance(store._pool, FakePool)
    finally:
        store.close()


@pytest.mark.parametrize("iam_auth", ["", "aws-dsql"])
def test_every_pool_kind_loads_timestamptz_in_utc(
    monkeypatch: pytest.MonkeyPatch,
    iam_auth: str,
) -> None:
    """Both pools pass the callback that makes TIMESTAMPTZ values load in UTC.

    The Aurora DSQL pool cannot be opened without AWS, so the PostgreSQL
    conformance tests only ever exercise the plain pool.
    """
    pools: list[dict[str, Any]] = []

    class FakePool:
        def __init__(self, **kwargs: Any) -> None:
            pools.append(kwargs)

        def close(self) -> None:
            pass

    monkeypatch.setattr(storage_postgres, "ConnectionPool", FakePool)
    monkeypatch.setattr(storage_postgres, "_IamTokenConnectionPool", FakePool)
    monkeypatch.setattr(
        storage_postgres,
        "_aws_dsql_token_provider",
        lambda hostname, region, *, admin=True: lambda: "token",
    )

    store = PostgresStore(
        "postgresql://admin@cluster.dsql.us-west-2.on.aws/postgres",
        postgres_iam_auth=iam_auth,
    )
    try:
        assert [kwargs["configure"] for kwargs in pools] == [
            storage_postgres._configure_utc_timestamptz
        ]
    finally:
        store.close()


@pytest.mark.parametrize("iam_auth", ["", "aws-dsql"])
def test_every_pool_kind_gives_up_on_a_dead_connection_within_half_a_minute(
    monkeypatch: pytest.MonkeyPatch,
    iam_auth: str,
) -> None:
    """Without these options a silently dropped connection blocks for ~15 minutes."""
    opened: list[dict[str, Any]] = []

    class NeverFilledPool(ConnectionPool[Any]):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**{**kwargs, "open": False})

    class NeverFilledIamPool(_IamTokenConnectionPool):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**{**kwargs, "open": False})

    def connect(conninfo: str = "", **kwargs: Any) -> Any:
        # libpq itself parses the result, so a misspelled option fails here.
        opened.append(conninfo_to_dict(make_conninfo(
            conninfo, **{k: v for k, v in kwargs.items() if k not in {"autocommit", "row_factory"}}
        )))
        raise psycopg.OperationalError("no server in this test")

    monkeypatch.setattr(storage_postgres, "ConnectionPool", NeverFilledPool)
    monkeypatch.setattr(storage_postgres, "_IamTokenConnectionPool", NeverFilledIamPool)
    monkeypatch.setattr(psycopg.Connection, "connect", connect)
    monkeypatch.setattr(
        storage_postgres,
        "_aws_dsql_token_provider",
        lambda hostname, region, *, admin=True: lambda: "token",
    )

    store = PostgresStore(
        "postgresql://admin@cluster.dsql.us-west-2.on.aws/postgres",
        postgres_iam_auth=iam_auth,
    )
    try:
        with pytest.raises(psycopg.OperationalError, match="no server"):
            store._pool._connect()
    finally:
        store.close()

    (options,) = opened
    assert options["host"] == "cluster.dsql.us-west-2.on.aws"
    assert options["keepalives"] == "1"
    silent = int(options["keepalives_idle"]) + (
        int(options["keepalives_interval"]) * int(options["keepalives_count"])
    )
    assert 0 < silent <= 30
    assert 0 < int(options["tcp_user_timeout"]) <= 30_000


def test_dsql_token_provider_uses_expected_client_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    class FakeClient:
        def generate_db_connect_admin_auth_token(self, **kwargs: Any) -> str:
            calls.append(kwargs)
            return f"token-{len(calls)}"

    fake_boto3 = types.ModuleType("boto3")

    def client(service: str, *, region_name: str) -> FakeClient:
        assert service == "dsql"
        assert region_name == "us-west-2"
        return FakeClient()

    fake_boto3.client = client  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)

    provider = _aws_dsql_token_provider(
        "cluster.dsql.us-west-2.on.aws",
        "us-west-2",
    )

    assert provider() == "token-1"
    assert provider() == "token-2"
    assert calls == [
        {
            "Hostname": "cluster.dsql.us-west-2.on.aws",
            "Region": "us-west-2",
            "ExpiresIn": 900,
        },
        {
            "Hostname": "cluster.dsql.us-west-2.on.aws",
            "Region": "us-west-2",
            "ExpiresIn": 900,
        },
    ]


def test_dsql_connection_details_infer_region_and_reject_password() -> None:
    dsn = (
        "postgresql://admin@cluster.dsql.eu-west-1.on.aws/postgres"
        "?sslmode=require"
    )

    assert _aws_dsql_connection_details(dsn) == (
        "cluster.dsql.eu-west-1.on.aws",
        "eu-west-1",
    )
    assert _aws_dsql_connection_details(
        "postgresql://admin@custom.example/postgres",
        region_override="ap-southeast-2",
    ) == ("custom.example", "ap-southeast-2")

    with pytest.raises(ValueError, match="must not contain a password"):
        _aws_dsql_connection_details(
            "postgresql://admin:secret@cluster.dsql.us-east-1.on.aws/postgres"
        )


def test_settings_and_create_store_pass_iam_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    class FakeStore:
        def __init__(self, dsn: str, **kwargs: Any) -> None:
            captured["dsn"] = dsn
            captured.update(kwargs)

        def apply_schema(self) -> None:
            captured["schema_applied"] = True

    monkeypatch.setenv("TR_POSTGRES_IAM_AUTH", "aws-dsql")
    monkeypatch.setenv("TR_POSTGRES_IAM_REGION", "us-east-2")
    settings = Settings(_env_file=None)
    assert settings.postgres_iam_auth == "aws-dsql"
    assert settings.postgres_iam_region == "us-east-2"

    monkeypatch.setattr(storage_postgres, "PostgresStore", FakeStore)
    store_settings = SimpleNamespace(
        storage_backend="postgres",
        postgres_dsn="postgresql://admin@cluster.example/postgres",
        postgres_iam_auth="aws-dsql",
        postgres_iam_region="us-east-2",
    )
    result = create_store(store_settings)

    assert isinstance(result, FakeStore)
    assert captured == {
        "trust_settings": store_settings,
        "dsn": "postgresql://admin@cluster.example/postgres",
        "postgres_iam_auth": "aws-dsql",
        "postgres_iam_region": "us-east-2",
        # Absent from the SimpleNamespace above, so this pins the *default*:
        # the operational-analytics outbox stays off unless a deployment turns
            # it on, exactly like the Spanner path.
            "operational_analytics_outbox_enabled": False,
            "record_read_backend": "postgres",
            "operational_analytics_clickhouse_url": "",
            "operational_analytics_clickhouse_user": "tr_control_read",
            "operational_analytics_clickhouse_password": "",
            "operational_analytics_clickhouse_database": "tr",
            "max_workspaces_per_owner": 25,
            "trust_qualifying_providers": frozenset({"stripe", "x402"}),
            "trust_tier3_min_days": 30,
            "trust_tier3_min_paid_microdollars": 50_000_000,
            "schema_applied": True,
    }
