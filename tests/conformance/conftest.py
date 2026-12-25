"""Backend registry for the storage conformance suite.

Every test in this package talks to the `Store` Protocol and nothing else —
no backend-specific imports, no GCP types, no SQL. That is the whole point:
a new backend becomes conformant by being added to `BACKENDS` below and
passing this suite unchanged.

Why this exists
---------------
`tests/test_store_protocol_conformance.py` checks that both backends declare
the same method *names* and signatures. It cannot see behaviour, so a backend
whose `credit_workspace_once` double-credits on retry, or whose
`consume_verification_token` allows a token to be redeemed twice, passes it
happily. Those are exactly the divergences that cost money or leak access.

This suite pins the *semantics* instead, so they are an executable contract
rather than tribal knowledge living in one implementation.

Backend availability
--------------------
`memory` always runs. Backends that need a live server (the Spanner/Bigtable
emulators or a Postgres container) are opt-in: their factory calls
`pytest.skip()` when the backend is not configured. Once native emulator
coverage is explicitly enabled, missing or unreachable servers fail the test. A backend that is
skipped proves nothing, which is why `test_memory_backend_is_always_runnable`
deliberately does NOT depend on the parametrized `store` fixture — a guard
that can itself be skipped guards nothing.

Test isolation
--------------
`InMemoryStore` is constructed fresh per test, so it is isolated for free.
Native GoogleSQL provisions one disposable instance/database/table per session,
and constructs a fresh store per test. Server backends share their database.
Tests therefore must not reuse fixed
identifiers across tests — every id is namespaced with the per-test `unique`
fixture below, so a shared emulator database stays order-independent and
uncontaminated between runs.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any

import pytest

from tests.patience import HANG
from trusted_router.store_protocol import Store

if TYPE_CHECKING:
    from trusted_router.storage_postgres import PostgresStore

# --------------------------------------------------------------------------
# Backend factories
# --------------------------------------------------------------------------


def _memory_store() -> Store:
    from trusted_router.storage import InMemoryStore

    return InMemoryStore()


@pytest.fixture(scope="session")
def native_emulator_resources():
    """One disposable schema/table per session; identifiers are unique per test."""
    from tests.conformance.spanner_emulator import emulator_resources

    with emulator_resources() as resources:
        yield resources


def _spanner_emulator_store() -> Store:
    raise AssertionError("use the session-owned native_emulator_resources fixture")


def _backend(request: pytest.FixtureRequest) -> Store:
    if request.param != "spanner-emulator":
        return BACKENDS[request.param]()
    from tests.conformance.spanner_emulator import emulator_store

    _, instance_id = request.getfixturevalue("native_emulator_resources")
    context = emulator_store(instance_id)
    backend = context.__enter__()
    backend.close = lambda: context.__exit__(None, None, None)
    return backend


def _spanner_fake_store() -> Store:
    """The REAL `SpannerStore`, over the in-process Spanner fake.

    This backend executes `storage_gcp.py` without an external service and
    runs unconditionally in CI. That combination is the
    point of it.

    WHY IT EXISTS, since the obvious objection is "a fake proves nothing":
    `spanner-pg` below constructs a **PostgresStore**. It points that store at a
    Spanner server, which tests Spanner's SQL DIALECT — genuinely valuable — but
    it never executes one line of the native-Spanner store, so it cannot cover
    the sharded money code GCP actually runs in production. `spanner-emulator`
    now constructs that store against provisioned emulators in CI. Previously
    the native store had no runnable semantic coverage, which is how its cross-plane credit transfer sat
    unimplemented behind a comment saying it could not be tested.

    `tests/fakes/spanner.py` is not a stub: it models the read-set validation
    and abort-retry that make Spanner transactions serialize, duplicate-PK
    ALREADY_EXISTS, the DML/mutation mixing ban, and single-use snapshot
    exhaustion — each added because the corresponding real-Spanner behaviour
    leaked a production bug. `tests/test_fake_spanner_fidelity.py` guards those.
    It is the same harness ~28 existing test modules already use for the typed
    counter money path.

    WHAT IT DOES NOT PROVE, stated so nobody reads more into a green run: it is
    not the Spanner query planner and not its lock manager. It cannot catch an
    unsupported SQL construct, a DDL/schema mismatch, or a real ABORTED storm.
    Passing here means the STORE'S LOGIC is right; `spanner-emulator` is still
    the backend that validates SQL on the native GoogleSQL emulator in CI.
    """
    from tests.fakes.analytics_pipeline import OutboxAnalyticsReader
    from tests.fakes.spanner import make_fake_store

    # Production delivers benchmark and synthetic analytics through the two
    # durable outboxes and reads them back from ClickHouse. Both outboxes are
    # the real Spanner code over the fake; the reader stands in for ClickHouse.
    store, database = make_fake_store(
        operational_analytics_outbox_enabled=True, analytics_outbox_enabled=True,
    )
    store._operational_analytics = OutboxAnalyticsReader(
        operational_rows=lambda: [
            (row["event_kind"], row["event_id"], row["payload"])
            for row in database.operational_analytics_outbox
        ],
        benchmark_rows=lambda: [
            (row["event_id"], row["payload"]) for row in database.analytics_outbox
        ],
    )
    return store


def _with_connect_timeout(dsn: str, seconds: int = 10) -> str:
    """Bound connection ESTABLISHMENT against a wedged server.

    On 2026-08-26 CI shard `test (6)` hung for 2.5 hours: PGAdapter's log shows
    a connection handshake beginning at 09:58:16 and nothing ever again, while
    psycopg waited forever -- its default connect timeout is infinite -- and
    every xdist worker eventually parked behind the same dead emulator. A
    conformance backend that cannot accept a connection within seconds is
    DOWN, and the honest outcome is a failed test naming the backend, not a
    silent six-hour runner burn.
    """
    if "connect_timeout" in dsn:
        return dsn
    separator = "&" if "?" in dsn else "?"
    return f"{dsn}{separator}connect_timeout={seconds}"


def _wait_for_a_connection(store: PostgresStore) -> None:
    """However long the others take. Eight threads share the store's four
    connections, and the Spanner emulator runs one transaction at a time: a
    race of eight orders takes 10 to 20 seconds in CI. Twice in one day a
    thread waited longer than the pool's 30, and the race failed with
    StoreUnavailable."""
    store._pool.timeout = HANG


def _postgres_store() -> Store:
    """A PostgresStore pointed at the conformance database.

    Honours the SAME IAM-auth switches production uses
    (TR_POSTGRES_IAM_AUTH / TR_POSTGRES_IAM_REGION). Without them this
    harness could only ever reach a password-authenticated Postgres, so
    Aurora DSQL — the backend the EU deployment actually runs on — was
    unreachable and every DSQL run died in the fixture with
    `fe_sendauth: no password supplied`, before exercising a single
    behaviour. A conformance suite that cannot connect to the real
    backend proves nothing about it, which is exactly how "Postgres-wire
    compatible" hid three DSQL incompatibilities previously.
    """
    dsn = os.environ.get("TR_CONFORMANCE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Postgres conformance backend not configured (set TR_CONFORMANCE_POSTGRES_DSN)")
    from trusted_router.storage_postgres import PostgresStore

    store = PostgresStore(
        _with_connect_timeout(dsn),
        postgres_iam_auth=os.environ.get("TR_POSTGRES_IAM_AUTH", ""),
        postgres_iam_region=os.environ.get("TR_POSTGRES_IAM_REGION", ""),
    )
    _wait_for_a_connection(store)
    store.apply_schema()
    return store


def _spanner_pg_store() -> Store:
    """`PostgresStore` against **Spanner's PostgreSQL dialect**, via PGAdapter.

    This is the same implementation as the `postgres` backend, pointed at a
    different server — which is the whole claim being tested. Spanner PG is a
    *subset* of PostgreSQL, so "passes on Postgres 17" does not imply "passes
    on Spanner", and the difference lands on the credit path: exactly-once
    credit depends on `INSERT ... ON CONFLICT DO NOTHING` reporting rowcount
    correctly, and entities are stored as `jsonb`.

    If this backend passes, one implementation covers GCP, AWS and Azure, and
    the two-backends-with-different-money-code risk disappears instead of
    multiplying.

    Stand it up with no GCP credentials at all:

        docker run -d --rm --name tr-spanner-pg -p 5434:5432 \\
          gcr.io/cloud-spanner-pg-adapter/pgadapter-emulator:latest
        export TR_CONFORMANCE_SPANNER_PG_DSN=postgresql://localhost:5434/tr-conformance
    """
    dsn = os.environ.get("TR_CONFORMANCE_SPANNER_PG_DSN")
    if not dsn:
        pytest.skip(
            "Spanner PG-dialect conformance backend not configured "
            "(set TR_CONFORMANCE_SPANNER_PG_DSN — see this factory's docstring)"
        )
    from trusted_router.storage_postgres import PostgresStore

    store = PostgresStore(_with_connect_timeout(dsn))
    _wait_for_a_connection(store)
    store.apply_schema()
    return store


#: Add a backend here and it must pass every test in this package.
BACKENDS: dict[str, Callable[[], Store]] = {
    "memory": _memory_store,
    "postgres": _postgres_store,
    "spanner-fake": _spanner_fake_store,
    "spanner-pg": _spanner_pg_store,
    "spanner-emulator": _spanner_emulator_store,
}


# Server-backed backends are marked into one xdist_group each: the Spanner PG
# emulator rejects CONCURRENT schema changes, and every server-backed store
# fixture applies schema on construction. Measured: plain `-n 4` against the
# real containers produced 14 setup errors on backend=spanner-pg; a serial run
# passed 53/53. With `--dist loadgroup` each backend's tests share one worker
# (DDL serialized) while memory-backend tests parallelize freely. The per-test
# `unique` fixture keeps the shared database ORDER-independent; this keeps it
# CONCURRENCY-safe too. Marks ride the fixture params (not
# collection_modifyitems) so xdist's scheduler sees them reliably.
#: Backends with no shared server: a fresh instance per test, so they need no
#: DDL serialization and parallelize freely.
_IN_PROCESS_BACKENDS = frozenset({"memory", "spanner-fake"})

_BACKEND_PARAMS = [
    name
    if name in _IN_PROCESS_BACKENDS
    else pytest.param(name, marks=pytest.mark.xdist_group(f"conformance-{name}"))
    for name in sorted(BACKENDS)
]


_C1_LEGACY_MONEY = (
    "native-Spanner store deliberately removed the legacy JSON reserve/settle/"
    "refund/finalize path (billing phase C1): GCP runs the TYPED authorize+settle "
    "path instead (storage_gcp_authorize.py / storage_gcp_counter_dml.py), which "
    "these Store-protocol methods do not route to. This is a real divergence "
    "from the Store contract, not a gap in the fake — the typed path has its own "
    "tests (tests/test_billing_typed_*.py), but it is NOT this suite's assertions."
)
_NATIVE_ROLLUPS_FROM_CLICKHOUSE_WORKER = (
    "native-Spanner store serves synthetic rollups from ClickHouse, where the "
    "rollup worker (clickhouse/rollup_synthetic.py) computes them from ingested "
    "samples (Bigtable analytics retired 2026-09-29). The conformance backends "
    "carry samples through the real outboxes but run no rollup worker, so this "
    "read raises by design; the worker has its own tests."
)

#: Tests the native STORE is KNOWN not to satisfy, each with the
#: reason. Applied as **strict xfail**, deliberately, not skip:
#:
#:   * a skip is invisible in a green run and would let this backend read as
#:     coverage it does not have — the exact failure mode this suite exists to
#:     prevent (see the module docstring);
#:   * strict xfail fails the run if one of these starts PASSING, so the list
#:     cannot silently rot into a permanent excuse after somebody fixes the
#:     underlying divergence.
#:
#: Anything not listed here is genuinely asserted against the native Spanner
#: store, cross-plane credit transfer included.
_NATIVE_STORE_KNOWN_GAPS: dict[tuple[str, str], str] = {
    ("store", "test_store_semantics.py::test_synthetic_rollups_apply_ranges_order_limit_and_histogram_option"): _NATIVE_ROLLUPS_FROM_CLICKHOUSE_WORKER,
    ("store", "test_store_semantics.py::test_reserve_then_settle_less_releases_unused_hold"): _C1_LEGACY_MONEY,
    ("store", "test_store_semantics.py::test_reserve_then_settle_more_books_full_actual"): _C1_LEGACY_MONEY,
    ("store", "test_store_semantics.py::test_reserve_then_refund_restores_exact_balance"): _C1_LEGACY_MONEY,
    ("store", "test_store_semantics.py::test_settle_is_idempotent"): _C1_LEGACY_MONEY,
    ("store", "test_store_semantics.py::test_refund_is_idempotent"): _C1_LEGACY_MONEY,
    ("store", "test_store_semantics.py::test_concurrent_reserves_cannot_oversubscribe"): _C1_LEGACY_MONEY,
    ("store", "test_store_semantics.py::test_insufficient_reserve_does_not_mutate_balance"): _C1_LEGACY_MONEY,
    ("store", "test_store_semantics.py::test_finalize_gateway_authorization_is_exactly_once"): _C1_LEGACY_MONEY,
    ("store", "test_store_semantics.py::test_finalize_unknown_authorization_is_false_not_error"): _C1_LEGACY_MONEY,
    ("store", "test_store_semantics.py::test_authorization_frozen_zero_hold_releases_zero"): _C1_LEGACY_MONEY,
}

_FAKE_ONLY_GAPS: dict[tuple[str, str], str] = {}

_SPANNER_PG_ABUSE_LATCH = (
    "PostgresStore's abuse latch inserts its trust event ON CONFLICT on the "
    "partial index tr_trust_event_adverse_dedup; the Spanner PG adapter rejects "
    "a null-filtered index as a conflict target, so the latch cannot run there"
)

#: PostgresStore pointed at the Spanner PG adapter, under the same strict-xfail
#: contract as the native gaps above.
_SPANNER_PG_KNOWN_GAPS: dict[tuple[str, str], str] = {
    ("store", "test_store_semantics.py::test_abuse_latch_keeps_an_earlier_migration_pause"): _SPANNER_PG_ABUSE_LATCH,
    ("store", "test_store_semantics.py::test_abuse_clear_keeps_a_later_migration_pause"): _SPANNER_PG_ABUSE_LATCH,
}


# These tests currently have exactly ONE parameter: the backend. Enumerate
# those full IDs explicitly. Additional parameters/IDs require registry review;
# never derive the registered variants from collected items.
_BACKEND_KNOWN_GAPS = {
    backend: {(fixture, f"{test_id}[backend={backend}]"): reason
              for (fixture, test_id), reason in gaps.items()}
    for backend, gaps in (
        ("spanner-fake", {**_NATIVE_STORE_KNOWN_GAPS, **_FAKE_ONLY_GAPS}),
        ("spanner-emulator", _NATIVE_STORE_KNOWN_GAPS),
        ("spanner-pg", _SPANNER_PG_KNOWN_GAPS),
    )
}


_COLLECTED_NODEID = pytest.StashKey[str]()


@pytest.hookimpl(tryfirst=True)
def pytest_itemcollected(item):
    # Record each item's node id as collection produced it. A later
    # pytest_collection_modifyitems hook may rewrite it: under
    # `--dist loadgroup` an xdist worker appends "@<group>" to every item
    # that carries an xdist_group mark, and whether that hook runs before
    # this file's depends on whether a conformance path was on the command
    # line. Gap registrations are keyed on the id as collected.
    item.stash[_COLLECTED_NODEID] = item.nodeid


def _collected_nodeid(item):
    stash = getattr(item, "stash", None)
    return item.nodeid if stash is None else stash.get(_COLLECTED_NODEID, item.nodeid)


def gap_test_id(item):
    return _collected_nodeid(item).removeprefix("tests/conformance/")


def validate_gap_registrations(items, *, require_all=True):
    """Check exact variants, and optionally every registration in a full collection.

    Partial invocations still reject new variants of registered tests. The
    offline full-collection guard additionally rejects dead registrations.
    """
    matched = set()
    for item in items:
        params = getattr(getattr(item, "callspec", None), "params", {})
        test_id = gap_test_id(item)
        for backend, registrations in _BACKEND_KNOWN_GAPS.items():
            for fixture, registered_id in registrations:
                if params.get(fixture) != backend:
                    continue
                if test_id.split("[", 1)[0] == registered_id.split("[", 1)[0]:
                    assert (fixture, test_id) in registrations, (
                        f"Unregistered gap variant: {_collected_nodeid(item)}"
                    )
                if test_id == registered_id:
                    matched.add((backend, fixture, registered_id))
    if require_all:
        expected = {(backend, fixture, test_id)
                    for backend, registrations in _BACKEND_KNOWN_GAPS.items()
                    for fixture, test_id in registrations}
        assert matched == expected, f"Dead gap registration: {sorted(expected - matched)}"


@pytest.hookimpl(specname="pytest_collection_modifyitems")
def pytest_nyte_emulator_selection(config, items):
    # NYTE keeps the full service matrix on all other backends. Deselect
    # native duplicates before store/schema fixtures run (also visible in
    # --collect-only); each retained tuple and rationale lives in its test file.
    omitted = []
    for item in items:
        if item.path.name != "test_nyte_resale_ledger.py":
            continue
        params = getattr(getattr(item, "callspec", None), "params", {})
        reason = item.module.emulator_case_reason(item.originalname, params)
        if reason is None:
            omitted.append(item)
        elif params.get("store") == "spanner-emulator":
            item.user_properties.append(("native_storage_contract", reason))
    if omitted:
        omitted_set = set(omitted)
        items[:] = [item for item in items if item not in omitted_set]
        config.hook.pytest_deselected(items=omitted)


@pytest.hookimpl(specname="pytest_collection_modifyitems")
def pytest_native_tests_have_a_job(items):
    # The native jobs choose their tests by this word; the SQL acceptance has a
    # job of its own. Every other job skips them for want of an emulator.
    unnamed = [item.nodeid for item in items if "native_emulator_resources" in getattr(item, "fixturenames", ())
               and "spanner-emulator" not in item.name and item.path.name != "test_spanner_sql_acceptance.py"]
    assert not unnamed, f"No CI job would run these: name their backend spanner-emulator: {unnamed}"


def pytest_collection_modifyitems(items):
    validate_gap_registrations(items, require_all=False)
    for item in items:
        params = getattr(getattr(item, "callspec", None), "params", {})
        for fixture in ("store", "user_credit_transfer_store"):
            backend = params.get(fixture)
            gap = _BACKEND_KNOWN_GAPS.get(backend, {}).get((fixture, gap_test_id(item)))
            if gap is not None:
                item.add_marker(pytest.mark.xfail(reason=gap, strict=True))


@pytest.fixture(params=_BACKEND_PARAMS, ids=lambda name: f"backend={name}")
def store(request: pytest.FixtureRequest) -> Iterator[Store]:
    """A live store for each registered backend.

    The factory may `pytest.skip()` when its server isn't available; that is
    reported per-backend so a skipped backend is visible rather than silently
    counted as a pass.
    """
    backend = _backend(request)
    try:
        yield backend
    finally:
        close = getattr(backend, "close", None)
        if close is not None:
            close()


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


@pytest.fixture
def unique() -> str:
    """A per-test identifier namespace.

    Server-backed backends share one database across the whole run and cannot
    be reset (see "Test isolation" above), so every id a test invents must be
    unique or tests contaminate each other — e.g. one test consuming event
    `evt-A` would make the next test's "this event is new" assertion fail
    purely because of ordering.
    """
    return uuid.uuid4().hex[:12]


@pytest.fixture
def user_id(store: Store, unique: str) -> str:
    """A REAL user, created through the store.

    Tests must not invent dangling foreign keys. Spanner's generic entity
    table happens to accept a fabricated `user_id`, but a backend with
    referential integrity (any SQL port with an FK, which is the likely shape
    of a Postgres backend) would correctly reject it — and would then fail
    this suite for being correct. Accepting orphaned rows is not a contract we
    want to freeze in.
    """
    user = store.ensure_user(f"conformance-user-{unique}", f"conf-{unique}@example.com")
    return str(user.id)


@pytest.fixture
def workspace_id(store: Store, user_id: str, unique: str) -> str:
    """A workspace with an explicit ZERO starter credit.

    Explicit is load-bearing twice over. The repo-root `auto_credit_test_
    workspaces` autouse fixture grants $10 to any workspace created without an
    explicit amount, which would make credit assertions here measure the
    fixture instead of the backend. And a backend-neutral test must not depend
    on any backend's default granting policy.
    """
    ws = store.create_workspace(user_id, f"conformance-{unique}", trial_credit_microdollars=0)
    return str(ws.id)


def make_benchmark_sample(
    *,
    sample_id: str,
    provider: str,
    model: str,
    status: str = "success",
    created_at: str | None = None,
) -> Any:
    """A minimal `ProviderBenchmarkSample`.

    Only the fields the index contract depends on are set; everything else
    keeps its dataclass default so this helper doesn't quietly encode
    assumptions about unrelated columns.
    """
    from trusted_router.storage_models import ProviderBenchmarkSample
    from trusted_router.types import UsageType

    kwargs: dict[str, Any] = {
        "id": sample_id,
        "model": model,
        "provider": provider,
        "provider_name": provider,
        "status": status,
        "usage_type": UsageType.CREDITS,
        "streamed": True,
        "source": "synthetic",
    }
    if created_at is not None:
        kwargs["created_at"] = created_at
    return ProviderBenchmarkSample(**kwargs)


def make_synthetic_probe_sample(
    *,
    sample_id: str,
    target: str,
    probe_type: str,
    monitor_region: str,
    created_at: str,
    status: str = "up",
    latency_milliseconds: int | None = 50,
    ttfb_milliseconds: int | None = 25,
) -> Any:
    """A privacy-safe synthetic sample for the public-status contract."""
    from trusted_router.storage_models import SyntheticProbeSample

    return SyntheticProbeSample(
        id=sample_id,
        probe_type=probe_type,
        target=target,
        target_url=f"https://{target}.example.com/v1",
        monitor_region=monitor_region,
        status=status,
        latency_milliseconds=latency_milliseconds,
        ttfb_milliseconds=ttfb_milliseconds,
        created_at=created_at,
    )


@pytest.fixture(
    params=[*_BACKEND_PARAMS, "postgres-fake"], ids=lambda name: f"backend={name}",
)
def user_credit_transfer_store(request: pytest.FixtureRequest) -> Iterator[Store]:
    """Run the daily-cap contract on registered backends plus the Postgres SQL fake."""
    if request.param == "postgres-fake":
        from tests.fakes.postgres import postgres_store_on, sqlite_postgres_conn

        conn = sqlite_postgres_conn()
        try:
            yield postgres_store_on(conn)
        finally:
            conn._raw.close()
        return
    backend = _backend(request)
    try:
        yield backend
    finally:
        close = getattr(backend, "close", None)
        if close is not None:
            close()
