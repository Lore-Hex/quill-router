from __future__ import annotations

import os

# The per-test footprint recorder, opt-in (the Test map workflow's shards set
# TR_TESTMAP_OUT). Imported before anything else so the application's
# import-time reads and memoized functions are recorded; see the module.
if os.environ.get("TR_TESTMAP_OUT"):
    import scripts.ci.testmap_recorder  # noqa: F401

    pytest_plugins = ["scripts.ci.testmap_recorder"]

# Before anything slow (after the footprint recorder, which must see it run):
# on macOS the `pytest` script leaks kernel memory.
import tests.macos_launch_guard  # noqa: E402,F401 - import-time side effect

# Before the application, which keeps references of its own to time.sleep.
import tests.metered_waits  # noqa: E402,F401 - import-time side effect

# In GitHub Actions, the session records its failed test IDs for the shadow
# selection's comparison (scripts/ci/failure_record.py; ci.yml's test job
# uploads the record whatever the outcome).
if os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("RUNNER_TEMP"):
    pytest_plugins = [*globals().get("pytest_plugins", []), "scripts.ci.failure_record"]

import functools
import threading
from collections.abc import Callable, Iterator

import pytest
from fastapi.testclient import TestClient

# The developer/operator shell may export production storage settings. Unit tests
# must stay offline unless a test explicitly opts into a spanner-shaped Settings
# object with configure_store_arg=False or a fake store.
os.environ["TR_STORAGE_BACKEND"] = "memory"
# Nor does that shell's fast path reach them: the settings refuse many of its
# values beside the pilots that tests make up, some as the tests are collected.
if _fastpath := [name for name in os.environ if name.upper().startswith("TR_FASTPATH_")]:
    for _name in _fastpath:
        del os.environ[_name]

# One lifecycle clock for the whole process: the catalog build, the
# lifecycle_clock helper and every request-time retirement filter must read
# the same instant, or a run that crosses a scheduled cutover disagrees with
# itself. Importing the module pins TR_LIFECYCLE_CLOCK_OVERRIDE before the
# trusted_router imports below resolve the catalog; an override CI already
# exported is kept (see tests/lifecycle_freeze.py).
import tests.lifecycle_freeze  # noqa: F401 - import-time side effect, see above

# Likewise one catalog-freshness instant, pinned before trusted_router.main
# builds its app and prewarms the public catalog (see the module). Then any
# vehicle route a provider delisted is put back, also before the app is built:
# the money-path tests ride on a few real routes (tests/catalog_vehicles.py).
from tests import (
    catalog_freshness_freeze,
    catalog_vehicles,  # import-time side effect, see above
)
from tests.fixture_routes import (
    clear_catalog_caches,
    record_the_session_catalog,
    start_from_the_session_catalog,
)

# Fortanix's 2026-11-27 suspension: live-route tests opt in by name.
from tests.fortanix_live import fortanix_route_live  # noqa: F401 - shared fixture

# The day a test settles in does not end while it runs.
from tests.settle_clock import one_settle_day  # noqa: F401 - shared fixture
from trusted_router import catalog_data, catalog_registry, post_commit
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.money import MICRODOLLARS_PER_DOLLAR
from trusted_router.routes import catalog as catalog_routes
from trusted_router.storage import STORE, InMemoryStore, configure_store


def pytest_sessionstart(session: pytest.Session) -> None:
    # Before path/marker/shard selection: every CI pytest job checks the pin.
    from tests.python_pin import require_pinned_python

    require_pinned_python()

# The session's catalog is complete: the data, and the vehicles put back above.
record_the_session_catalog()


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    """Every test starts from the session's catalog, before any of its fixtures
    runs: the registry in the session's order, and in each process-wide cache
    the session's own projection of it (tests/fixture_routes.py).

    The order, because undoing a monkeypatch.delitem puts a route back at the
    end of the registry, and a route's place there is the order a model's
    routes are listed and tried in. The projections, because a test that
    filled a cache from its own catalog would otherwise leave that to every
    test after it in the process."""
    start_from_the_session_catalog()


class InlinePostCommitExecutor(post_commit.PostCommitExecutor):
    """Same admission, exception and drop accounting, with no deferred writes."""

    def _dispatch(self, kind: str, task: Callable[[], None]) -> None:
        self._run(kind, task)


@pytest.fixture(autouse=True)
def optional_executor(monkeypatch: pytest.MonkeyPatch, reset_store: None):
    # TestClient waits for submission, not threaded mirror completion. Complete
    # each admitted task here before assertions or a later test replaces STORE.
    executor = InlinePostCommitExecutor()
    monkeypatch.setattr(post_commit, "POST_COMMIT", executor)
    yield executor
    executor.close()
    assert executor.in_flight == 0


def _sentry_threads() -> dict[int | None, str]:
    return {t.ident: t.name for t in threading.enumerate() if t.name.startswith("sentry")}


@pytest.fixture(autouse=True)
def no_sentry_thread_outlives_its_test() -> Iterator[None]:
    """A Sentry SDK thread a test starts must be gone when the test ends.

    The SDK's threads (sentry.monitor, the transport's BackgroundWorker) are
    process-wide. One left running lands in whichever test the xdist worker
    runs next: the async-settle oracle's execution guard rightly refuses any
    pre-existing worker thread, so a leak here showed up there as unrelated,
    order-dependent failures. Fail the test that started the thread instead.
    A real client in a test should pass enable_backpressure_handling=False
    (Client.close() only flags the monitor thread, which then sleeps for up to
    its 10 s interval) and a transport that runs no worker, and close() it.
    """
    before = _sentry_threads()
    yield
    leaked = {ident: name for ident, name in _sentry_threads().items() if ident not in before}
    assert not leaked, f"Sentry SDK thread(s) outlived the test: {sorted(leaked.values())}"


@pytest.fixture(autouse=True)
def lock_order_guard(request: pytest.FixtureRequest):
    """Check read-write transactions reaching the two instrumented funnels.

    These funnels are not the only way to reach the database; paths listed in
    tests.fakes.lock_order.KNOWN_UNCOVERED_PATHS are not covered. The window is
    after this fixture's reset and before its teardown check. Broader-scoped
    fixture setup is erased by reset; broader-scoped teardown happens after
    check. Neither window is protected. Spanner's eager fake also cannot
    establish the execution order of the real SDK's lazy streams.
    """
    from tests.fakes import lock_order

    lock_order.install()
    lock_order.recorder.reset()
    yield
    lock_order.recorder.check(request.node.nodeid)


@pytest.fixture(autouse=True)
def clear_agent_cost_guide_caches() -> Iterator[None]:
    """No guide context or expiry schedule may outlive a test's catalog inputs."""
    from trusted_router import agent_cost_guides

    caches = (agent_cost_guides._opencode_context, agent_cost_guides._gateway_cost_context,
              agent_cost_guides._claude_code_context, agent_cost_guides._catalog_expiries)
    for cache in caches:
        cache.cache_clear()
    yield
    for cache in caches:
        cache.cache_clear()


def reset_process_memory() -> None:
    """What a settle leaves in the process, which no store reset reaches."""
    # The auto-refill follow-ups: each test starts with none noted, turned
    # off as on a surface that owns no payments.
    from trusted_router.services import refill_followups

    refill_followups.FOLLOW_UPS = refill_followups.RefillFollowUps()
    from trusted_router.services import settle_followups

    settle_followups.SETTLE_FOLLOW_UPS = settle_followups.SettleFollowUps()
    # The milestone gate: a settle in one test must not close it for the
    # same workspace id in the next.
    from trusted_router import acquisition

    with acquisition._usage_check_lock:
        acquisition._usage_check_after.clear()
    # The minute's counts of settle and heartbeat kinds.
    from trusted_router.services import shape_counts

    for counts in shape_counts.ALL:
        counts.clear()


@pytest.fixture(autouse=True, scope="session")
def no_minute_counts_are_left_for_the_process_to_log() -> Iterator[None]:
    """The minute's counts (services/shape_counts.py) are written to the
    process's standard error by a daemon thread started at application
    startup. No test's startup or count keeps that thread running, which
    would write a later test's counts from under it; any thread started
    when main.py was imported is stopped here, and remaining counts are
    dropped on teardown. A test of the thread starts its own."""
    from trusted_router.services import shape_counts

    shape_counts.FLUSHER.enabled = False
    shape_counts.FLUSHER.stop()
    shape_counts.OUT.close()
    yield
    shape_counts.FLUSHER.stop()
    shape_counts.OUT.close()
    for counts in shape_counts.ALL:
        counts.clear()


@pytest.fixture(autouse=True)
def reset_store() -> None:
    if not isinstance(STORE.target, InMemoryStore):
        configure_store(InMemoryStore())
    STORE.reset()
    reset_process_memory()


@pytest.fixture(autouse=True)
def live_monitors_judge_catalog_freshness_on_the_real_clock(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Lift the catalog-freshness pin for live provider-health monitors.

    They compare the catalog with artifacts generated on the real clock, such
    as the social cards. The public catalog cache is rebuilt on each side so
    that neither clock's projection outlives the test.
    """
    if request.node.get_closest_marker("provider_health") is None:
        yield
        return
    monkeypatch.setattr(catalog_data, "_utc_now", catalog_freshness_freeze.REAL_CATALOG_CLOCK)
    catalog_routes._public_catalog_payload.cache_clear()
    yield
    catalog_routes._public_catalog_payload.cache_clear()


@pytest.fixture(autouse=True)
def the_catalog_as_built_has_no_vehicles(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """The vehicle routes and models this session put back
    (tests/catalog_vehicles.py) are taken out for a test that asks about the
    catalog the data built, where a vehicle would otherwise pass: a
    provider_health test (does a provider still serve a route) and a
    catalog_as_built test (is every member of a fixed list still cataloged).
    The cached catalog projections are emptied on each side, so that neither
    view of the catalog outlives the test."""
    if not catalog_vehicles.VEHICLES_ADDED or not any(
        request.node.get_closest_marker(marker) for marker in ("provider_health", "catalog_as_built")
    ):
        yield
        return
    for key in catalog_vehicles.VEHICLES_ADDED:
        for registry in (catalog_registry.MODEL_ENDPOINTS, catalog_registry.MODELS):
            if key in registry:
                monkeypatch.delitem(registry, key)
    clear_catalog_caches()
    yield
    clear_catalog_caches()


@pytest.fixture(autouse=True)
def reset_analytics_status_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    from trusted_router.routes import public

    monkeypatch.setattr(public, "_STATUS_ANALYTICS_CACHE", None)


@pytest.fixture(autouse=True)
def fresh_routing_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Process-local routing hints (provider funding holds, affinity) never
    outlive the test that created them."""
    from trusted_router.routes.internal import gateway
    from trusted_router.routing_state import RoutingState

    monkeypatch.setattr(gateway, "ROUTING_STATE", RoutingState())


@pytest.fixture(autouse=True)
def offline_mail_domains() -> Iterator[None]:
    """No test asks real DNS whether a domain takes mail: every domain has an
    MX record, and the cache starts empty. Tests of the check itself install
    their own lookup (tests/test_mail_domain.py)."""
    from trusted_router.services import mail_domain

    mail_domain.set_mail_domain_checker(
        mail_domain.MailDomainChecker(
            lambda _name, rdtype, _timeout: ("10 mx.mail.test.",) if rdtype == "MX" else (),
        )
    )
    yield
    mail_domain.set_mail_domain_checker(None)


@pytest.fixture(autouse=True)
def auto_credit_test_workspaces(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pre-credit every workspace created during a test with starter credit.

    Production grants starter credit only to the first account workspace.
    Older tests create workspaces directly and assume enough balance for an
    inference request, so this fixture preserves that convenience. Explicit
    values, including zero for secondary workspaces, are always respected.

    The wrap targets `InMemoryStore.create_workspace` at the CLASS
    level so it survives `configure_store(...)` calls inside tests
    that build their own `create_app(...)` — those tests rebuild the
    backing store from scratch, and a per-instance patch wouldn't
    follow them. A class-level patch applies to every InMemoryStore
    instance, including freshly-constructed ones.

    We also can't patch `STORE.create_workspace` directly: STORE is a
    `_StoreProxy` that forwards via `__getattr__`, so a proxy-level
    attribute only intercepts external callers — self-calls inside
    the store's own methods (e.g. `ensure_user` calling
    `self.create_workspace(...)`) bind `self` to the underlying
    InMemoryStore, not the proxy, and would bypass the patch.
    """
    original = InMemoryStore.create_workspace

    @functools.wraps(original)
    def wrapped(  # type: ignore[no-untyped-def]
        self,
        owner_user_id,
        name,
        *,
        trial_credit_microdollars=None,
    ):
        ws = original(
            self,
            owner_user_id,
            name,
            trial_credit_microdollars=trial_credit_microdollars,
        )
        # Only auto-grant when the caller did not specify a policy amount.
        if trial_credit_microdollars is None:
            self.credit_workspace_once(
                ws.id,
                # This is test execution budget, not the product's ordinary
                # signup grant. Some billing tests reserve more than ten
                # cents to exercise large-request and tool-cost paths.
                10 * MICRODOLLARS_PER_DOLLAR,
                f"test-starter:{ws.id}",
            )
        return ws

    monkeypatch.setattr(InMemoryStore, "create_workspace", wrapped)


@pytest.fixture
def test_settings() -> Settings:
    return Settings(
        environment="test",
        sentry_dsn=None,
        internal_gateway_token=None,
        stripe_secret_key=None,
        stripe_webhook_secret=None,
        google_client_id=None,
        google_client_secret=None,
        google_oauth_redirect_url=None,
        github_client_id=None,
        github_client_secret=None,
        github_oauth_redirect_url=None,
        email_signup_enabled=True,
        wallet_signup_enabled=True,
    )


@pytest.fixture
def client(test_settings: Settings) -> TestClient:
    return TestClient(create_app(test_settings, init_observability=False))


@pytest.fixture
def user_headers() -> dict[str, str]:
    return {"x-trustedrouter-user": "alice@example.com"}


@pytest.fixture
def inference_key(client: TestClient, user_headers: dict[str, str]) -> str:
    resp = client.post("/v1/keys", headers=user_headers, json={"name": "test key"})
    assert resp.status_code == 201, resp.text
    # Trial credit is granted by the auto_credit_test_workspaces autouse
    # fixture above (which patches InMemoryStore.create_workspace).
    return str(resp.json()["key"])


@pytest.fixture
def inference_headers(inference_key: str) -> dict[str, str]:
    return {"authorization": f"Bearer {inference_key}"}


@pytest.hookimpl(hookwrapper=True)
def pytest_collection_modifyitems(items):
    # Inspect real pytest markers before -m / pytest-split remove any items.
    # This runs in every collection, even a shard without test_ci_workflow.py.
    from tests.proof_oracle_ci import check_proof_oracle_paths

    paths = {item.path for item in items if item.get_closest_marker('proof_oracle')}
    if paths:
        check_proof_oracle_paths(paths)
    yield


@pytest.fixture
def shadow_deadline_clock(monkeypatch):
    """Deterministic budgets for fake shadow I/O, without freezing asyncio.

    Patch module references, not the process-wide time module: Runtime, the
    evidence adapter and the shared Spanner RPC wrapper must use one domain.
    UTC/counter clocks remain independently controlled by each witness.
    """
    import time

    from trusted_router import (
        storage_gcp_async_admission,
        storage_gcp_async_settle_shadow,
        storage_gcp_io,
    )
    from trusted_router.services import async_settle_shadow, async_settle_shadow_cohort_runtime

    class Clock:
        now = 16.0

        def monotonic(self):
            return self.now

        def __getattr__(self, name):
            return getattr(time, name)

    clock = Clock()
    for module in (async_settle_shadow, async_settle_shadow_cohort_runtime, storage_gcp_async_settle_shadow,
                   storage_gcp_async_admission, storage_gcp_io):
        monkeypatch.setattr(module, 'time', clock)
    return clock


# Files that drive the settle handler and route through the 0.5 s handoff.
# test_settle_drain_recovery.py and test_missing_key_usage.py enqueue through
# test_async_settle_handler's call(); on main's run 43661558442 a slow shard
# spent the handoff inside the outbox enqueue, before its transaction
# callback, and the setup call answered 503. The hosted-decide edge-row test
# posts directly to the async-v1 route, bypassing call()'s clock pin. Under
# eight-worker load it answered 503 (enqueue_unconfirmed). A 0.7 s delay
# before enqueue reproduces the failure without this pin. The zero-hold decide
# test posts to the same route, and the same 0.7 s delay answers it 503.
# The leased terminals' files settle through the gateway's own Spanner budget
# as well: 20 s spent while the lease answers leaves the settle's records to
# the drain, and the answer says intent_durable.
_SETTLE_HANDLER_BUDGET_FILES = frozenset({
    'test_async_settle_handler.py', 'test_async_settle_proof.py', 'test_async_settle_proof_faults.py',
    'test_async_settle_tier_caps.py', 'test_settle_drain_recovery.py', 'test_missing_key_usage.py',
    'test_fastpath_edge_rows_settle.py', 'test_async_settle_decide.py',
    'test_terminal_corpus_async_v1_answers.py', 'test_terminal_corpus_async_v1_cases.py',
    'test_terminal_corpus_async_v1_fixtures.py', 'test_terminal_corpus_async_v1_inverse.py',
    'test_terminal_corpus_async_v1_refused.py',
    'test_zero_reap_writers.py', 'test_fastpath_streams_terminals.py', 'test_leased_wire.py',
    'test_leased_and_async_refill.py', 'test_fastpath_pilot_route.py', 'test_zero_reap_settle_readers.py',
    'test_fastpath_soft_cap_settle.py', 'test_leased_key_usage_sharding.py', 'test_settle_outbox_drain.py',
    'test_settle_outbox_guard.py', 'test_fastpath_marks.py', 'test_fastpath_heartbeat.py', 'test_stage_d_heartbeat.py', 'test_resold_claude_cache_accounting.py',
})


def _pin_settle_handler_budgets(monkeypatch, package='trusted_router'):
    """The settle handler's handoff budget (0.5 s async, 2 s sync) is spent
    only by time a test injects, never by runner load: CI run 39489912697 spent
    840 ms of a slow shard in one async handoff and answered 503.

    The handler, the route and the outbox enqueue read one fixed instant. A
    test that sets time.monotonic itself still drives all three, because the
    patched function wins over the fixed instant.

    The route also bounds each request with anyio.fail_after(2), which reads
    the event loop's clock rather than that instant, so runner load can spend
    it: on main's run 42388410550 a stalled worker spent the two seconds before
    the handler ran, and an invalid ticket answered 503 instead of 401. Here
    that deadline is lifted; test_the_route_deadline_answers_the_storage_503
    spends it on purpose.

    package names the copy of the four modules to pin. The proof oracle's
    protected-header differential pins both of its legs, the live modules and
    their frozen-main copies: both legs' budgets read the fixed instant, and
    neither route arms its loop deadline. Timing stamps stay on real clocks.
    """
    from tests.settle_budget_clock import pin_settle_handler_budgets

    pin_settle_handler_budgets(monkeypatch, package=package)


@pytest.fixture
def pin_settle_handler_budgets():
    """The budget pin above, for a test that runs a second copy of the settle path."""
    return _pin_settle_handler_budgets


@pytest.fixture
def shadow_witness_dates(monkeypatch, shadow_deadline_clock):
    """The shadow witnesses' UTC date, inside the window of their fixed days.

    The evidence store and the runtime keep a day for 30 days by the UTC date
    they read. The witnesses write days from 2026-10-06 (NOW) and sign their
    bindings then, so both read 2026-10-06 12:00 plus the injected monotonic
    time, not the calendar, which left them on 2026-11-06. A witness that
    patches time.time or dt.datetime keeps its own clock.
    """
    import datetime as dt
    import time

    from trusted_router import storage_gcp_async_settle_shadow

    wall = dt.datetime(2026, 10, 6, 12, tzinfo=dt.UTC).timestamp()
    real_time, real_datetime = time.time, dt.datetime
    clock = shadow_deadline_clock
    monkeypatch.setattr(type(clock), 'time',
                        lambda self: wall + self.now if time.time is real_time else time.time(), raising=False)

    class StoreDateTime(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(clock.time(), dt.UTC).astimezone(tz)

    class StoreDates:
        def __getattr__(self, name):
            if name == 'datetime' and dt.datetime is real_datetime:
                return StoreDateTime
            return getattr(dt, name)

    monkeypatch.setattr(storage_gcp_async_settle_shadow, 'dt', StoreDates())


@pytest.fixture(autouse=True, scope='session')
def drain_budgets_stand_still():
    """The outbox drain's budget, the leased pass's after it and a claim's lease
    are spent only by time a test sets. For the session, so that a test's patch,
    and its monkeypatch.undo(), go back to these pins."""
    from tests.drain_pass_clock import PassClock, is_real_monotonic, pin_every_drain
    from trusted_router.services import settle_outbox_drain

    clock = settle_outbox_drain._monotonic
    if isinstance(getattr(clock, '__self__', None), PassClock):
        yield  # A session that a test runs inside this one: its pins hold here.
        return
    assert is_real_monotonic(clock), "production's own clock"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(settle_outbox_drain, '_monotonic', PassClock().monotonic)
        pin_every_drain(patch)
        yield


@pytest.fixture(autouse=True, scope='session')
def what_is_here_already_is_waited_for():
    """The app gives a request's body 30 s to arrive and a DNS lookup 5 s. A
    test's client has sent its body and a test's lookup is a function, so only a
    busy machine could make them late, and here neither limit runs out. A test
    of one of them has asyncio back (tests/test_request_body_limit.py,
    tests/test_user_model_rules.py)."""
    import asyncio
    from types import SimpleNamespace

    from trusted_router import request_body_limit
    from trusted_router.services import safe_egress

    async def wait_for(awaitable, timeout):
        # One that is spent already ends at once, as asyncio.wait_for's does.
        if timeout is not None and timeout <= 0:
            awaitable.close()
            raise TimeoutError
        return await awaitable

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(request_body_limit, 'asyncio', SimpleNamespace(
            get_running_loop=lambda: SimpleNamespace(time=lambda: 16.0), wait_for=wait_for))
        patch.setattr(safe_egress, 'asyncio', SimpleNamespace(to_thread=asyncio.to_thread, wait_for=wait_for))
        yield


@pytest.fixture(autouse=True, scope='session')
def front_door_default_clock():
    """A front door call's caller waits for its worker's answer for the call's
    budget, 1.5 s in most tests. Here it waits until the worker is done, and a
    client given no clock has one that stands still: a worker that a busy
    machine runs late changes no result. A test of the budget sets its own
    event or clock, and goes back to this one. Yields the clock that production
    gives a client."""
    from tests.real_time_free import PatientThreading, StillTime
    from trusted_router.services import fastpath_frontdoor

    defaults = fastpath_frontdoor.FrontDoorClient.__init__.__kwdefaults__
    clock = defaults['clock']
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(fastpath_frontdoor, 'threading', PatientThreading())
        patch.setitem(defaults, 'clock', StillTime.monotonic)
        yield clock


@pytest.fixture(autouse=True, scope='session')
def cold_shard_counts_wait_for_their_read():
    """The first settle of a leased key waits 0.1 s for another thread to read
    the key's shard count, and books on shard 0 without it. Here it waits until
    the read is done, however late the thread starts, and a count read once
    does not expire unless the test moves a clock of its own: a busy machine
    changes neither the shard nor the reads a test counts. Yields the clock
    that production gives the cache."""
    from tests.real_time_free import PatientThreading, StillTime
    from trusted_router import storage_gcp_leased_key_usage as usage

    defaults = usage.LeasedKeyUsageShardCache.__init__.__kwdefaults__
    clock = defaults['clock']
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(usage, 'threading', PatientThreading())
        patch.setattr(usage, 'time', StillTime())
        patch.setitem(defaults, 'clock', StillTime.monotonic)
        yield clock


@pytest.fixture(autouse=True)
def no_worker_waits_longer_than_its_caller():
    """What the two fixtures above would hide: a worker whose own timed waits
    are as long as its caller waits for it, or longer."""
    from tests.real_time_free import take_late_answers

    take_late_answers()
    yield
    late = take_late_answers()
    assert not late, f"a worker's own waits outlasted its caller's: {late}"


@pytest.fixture(autouse=True)
def deterministic_shadow_budgets(request, monkeypatch):
    """Fake shadow I/O consumes only injected time.

    Do not patch the event loop's clock or process-wide asyncio/time objects.
    """
    name = request.node.path.name
    if request.node.path.parent.name != 'tests' or not (
            name.startswith('test_async_settle_shadow') or name in _SETTLE_HANDLER_BUDGET_FILES):
        return
    if name.startswith('test_async_settle_shadow'):
        request.getfixturevalue('shadow_witness_dates')
    if name in _SETTLE_HANDLER_BUDGET_FILES:
        _pin_settle_handler_budgets(monkeypatch)


@pytest.fixture(scope='module', autouse=True)
def _p5_cache_counts(request):
    """Check module teardown independently of the data-release fixture."""
    from tests.shadow_v2_gate_cache import (
        PACKAGE_MODULES,
        assert_released_data,
        installed_lookups,
        live_objects,
        reachable_objects,
    )

    if request.node.path.name not in PACKAGE_MODULES:
        yield
        return
    # Count after importing the common function-fixture support. Its SDK and
    # fake classes are permanent imports, not P5 fixture data. No fixture data
    # is built or cached here.
    from importlib import import_module
    for name in ('tests.fakes.postgres', 'tests.fakes.spanner',
                 'trusted_router.storage_postgres',
                 'trusted_router.storage_gcp_async_admission',
                 'trusted_router.storage_gcp_async_settle_shadow',
                 'trusted_router.services.async_settle_shadow'):
        import_module(name)
    # This is the default-selection object budget. Oracle selections retain
    # long-family graphs while their teardown reports are still alive; their
    # separate CI job has a time cap, not this default-suite object margin.
    oracle_selection = any(item.path == request.node.path and
                           item.get_closest_marker('proof_oracle')
                           for item in request.session.items)
    lookups_before = installed_lookups()
    # Module roots in a shared worker can reach the whole application heap.
    # Walking it retains those objects and can exhaust memory before a budget
    # assertion runs. Restrict both heap measurements to package-only sessions;
    # xdist workers each see the whole session selection, not just their tasks.
    measure_objects = all(item.path.name in PACKAGE_MODULES for item in request.session.items)
    if measure_objects:
        reachable_before = reachable_objects()
        before = live_objects()
        baseline = getattr(request.session, '_p5_objects_before', before)
        request.session._p5_objects_before = baseline
    else:
        print(f'P5 {request.node.path.name}: reachable_objects and live_objects '
              'budget checks skipped (mixed session; heap measurements are package-only)')
    yield
    if measure_objects:
        after = live_objects()
        reachable_after = reachable_objects()
        reachable_margin = 5000
        print(f'P5 reachable {request.node.path.name}: before={reachable_before} '
              f'after={reachable_after} margin={reachable_margin}')
        assert reachable_after <= reachable_before + reachable_margin, (
            request.node.path.name, reachable_before, reachable_after, reachable_margin)
    assert installed_lookups() == lookups_before
    assert_released_data()
    if not measure_objects:
        return
    # A fixed allowance for pytest reports and modules first imported by tests.
    module_margin = package_margin = 35000
    print(f'P5 objects {request.node.path.name}: baseline={baseline} before={before} after={after} '
          f'module_margin={module_margin} package_margin={package_margin} oracle={oracle_selection}')
    if oracle_selection:
        return
    assert after <= before + module_margin, (request.node.path.name, before, after, module_margin)
    assert after <= baseline + package_margin, (request.node.path.name, baseline, after, package_margin)


@pytest.fixture(scope='module', autouse=True)
def _p5_cache_lifetime(request, _p5_cache_counts):
    """Release module data before the separate count fixture checks teardown."""
    from tests.shadow_v2_gate_cache import PACKAGE_MODULES, release_data_caches

    yield
    if request.node.path.name in PACKAGE_MODULES:
        oracle_selection = any(item.path == request.node.path and
                               item.get_closest_marker('proof_oracle')
                               for item in request.session.items)
        release_data_caches(shared=oracle_selection)


@pytest.fixture
def nonreservation_stripe_payment(monkeypatch):
    """Keep generic refund/dispute webhook ownership checks explicit and offline."""
    from trusted_router.services import resale

    monkeypatch.setattr(resale.stripe.PaymentIntent, "retrieve", lambda payment, **kw: {
        "id": payment, "metadata": {"kind": "billing"},
    })


@pytest.fixture(autouse=True)
def leased_key_usage_reads_finish(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # Depend on monkeypatch so worker methods/slots stay installed until idle.
    yield
    import sys

    cache = sys.modules.get("trusted_router.storage_gcp_leased_key_usage")
    if cache is not None:
        assert cache._wait_for_idle_reads(120.0), (
            "Leaked leased key usage read: background reader still in flight after 120 s at test teardown"
        )


@pytest.fixture
def previous_theme(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Render with the look the site had before the NYTE theme became the default."""
    from trusted_router.brand_theme import brand_theme

    monkeypatch.setenv("TR_BRAND_THEME", "trustedrouter")
    brand_theme.cache_clear()
    yield
    brand_theme.cache_clear()


# The grade lists as they stood when the Pool portal tests were written. Pool's
# real lists follow the index every day (data/grade_members.json); tests of the
# portal's behaviour, not of the grades, pin these so a refresh cannot move them.
FROZEN_POOL_GRADES: dict[str, tuple[str, ...]] = {
    "trustedrouter/frontier": (
        "anthropic/claude-opus-5.5",
        "openai/gpt-6-astra",
        "anthropic/claude-fable-5.1",
    ),
    "trustedrouter/advanced": (
        "moonshotai/kimi-k3",
        "anthropic/claude-opus-5",
        "openai/gpt-6-sol",
        "anthropic/claude-fable-5",
    ),
    "trustedrouter/professional": (
        "deepseek/deepseek-v4.1-flash-1017",
        "z-ai/glm-5.3-flash",
        "z-ai/glm-5.2",
        "google/gemini-3.8-flash",
    ),
    "trustedrouter/efficient": (
        "google/gemini-2.5-flash-lite",
        "anthropic/claude-haiku-5.5",
        "openai/gpt-6-luna",
        "deepseek/deepseek-v4-flash-0731",
    ),
}


@pytest.fixture
def frozen_pool_grades(monkeypatch: pytest.MonkeyPatch) -> None:
    from trusted_router.token_auction import offerable

    monkeypatch.setattr(offerable, "GRADE_MEMBERS", FROZEN_POOL_GRADES)


class _EveryTriple(frozenset):
    """Contains every (grade, provider, model): Pool may sell anything."""

    def __contains__(self, item: object) -> bool:
        return True


@pytest.fixture
def pool_sells_any_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """For tests of Pool's money path that use made-up providers and models: the
    service's book then matches every live offer, as it did before the grade lists
    followed the index (AuctionBook offerable_now)."""
    from trusted_router.token_auction import service

    monkeypatch.setattr(service, "_offerable_triples", lambda: _EveryTriple())
