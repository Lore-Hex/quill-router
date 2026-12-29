from __future__ import annotations

import json
import sys
import types
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpcore
import httpx
import pytest

from tests.fakes.spanner import make_fake_store
from tests.patience import HANG, HOLD
from trusted_router.config import Settings
from trusted_router.stage_d_policy import (
    PolicyWatermark,
    SigstoreBundleVerifier,
    StageDPolicyResolver,
    StorePolicyWatermark,
    parse_stage_d_policy,
)

FIXTURE = Path(__file__).parent / "fixtures" / "stage_d" / "stage-d-accepted.json"
FIXTURE_BYTES = FIXTURE.read_bytes()
POLICY_URL = "https://trust.example/trust/gcp/stage-d-accepted.json"


class FakeVerifier:
    def __init__(self) -> None:
        self.calls: list[tuple[bytes, bytes, str, str]] = []
        self.failure: Exception | None = None

    def verify(
        self,
        document: bytes,
        bundle: bytes,
        *,
        certificate_identity: str,
        oidc_issuer: str,
    ) -> None:
        self.calls.append((document, bundle, certificate_identity, oidc_issuer))
        if self.failure is not None:
            raise self.failure


class FakeWatermark:
    def __init__(self) -> None:
        self.highest = 0

    def advance(self, *, plane: str, sequence: int, updated_at: datetime) -> bool:
        assert plane == "gcp"
        assert updated_at.tzinfo is not None
        if sequence <= self.highest:
            return False
        self.highest = sequence
        return True

    def highest_sequence(self, *, plane: str) -> int | None:
        assert plane == "gcp"
        return self.highest or None


def _client_factory(documents: dict[str, bytes]) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        body = documents.get(str(request.url))
        if body is None:
            return httpx.Response(404, request=request)
        return httpx.Response(200, content=body, request=request)

    def factory(**kwargs: Any) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(handler), **kwargs)

    return factory


def _resolver(
    verifier: FakeVerifier,
    watermark: PolicyWatermark,
    documents: dict[str, bytes],
) -> StageDPolicyResolver:
    return StageDPolicyResolver(
        Settings(
            environment="test",
            trust_gcp_release_url="https://trust.example/trust/gcp-release.json",
            trust_gcp_release_fallback_urls="",
        ),
        watermark,
        verifier=verifier,
        wall_clock=lambda: datetime(2026, 9, 3, 22, tzinfo=UTC),
        client_factory=_client_factory(documents),
    )


def _policy_document(sequence: int) -> bytes:
    value = json.loads(FIXTURE_BYTES)
    value["sequence"] = sequence
    return json.dumps(value).encode()


def test_literal_cross_repo_fixture_is_verified_before_becoming_live() -> None:
    verifier = FakeVerifier()
    watermark = FakeWatermark()
    resolver = _resolver(
        verifier,
        watermark,
        {POLICY_URL: FIXTURE_BYTES, POLICY_URL + ".bundle": b"literal-bundle"},
    )

    assert resolver.accepted_image_digests() == frozenset()
    assert resolver.refresh() is True
    assert resolver.current_policy() is not None
    assert resolver.current_policy().sequence == 1200  # type: ignore[union-attr]
    assert resolver.accepted_image_digests() == frozenset(
        json.loads(FIXTURE_BYTES)["image_digests"]
    )
    settings = Settings(environment="test")
    assert verifier.calls == [
        (
            FIXTURE_BYTES,
            b"literal-bundle",
            settings.stage_d_policy_cert_identity,
            settings.stage_d_policy_oidc_issuer,
        )
    ]


@pytest.mark.parametrize(
    "mutation",
    [
        lambda value: value.update(extra=True),
        lambda value: value.update(schema="tr.stage-d-accepted/2"),
        lambda value: value.update(plane="aws"),
        lambda value: value.update(sequence=True),
        lambda value: value.update(kind="other"),
        lambda value: value.update(issued_at="not-a-time"),
        lambda value: value.update(issued_at="2026-09-03 21:00:00Z"),
        lambda value: value.update(image_digests=[]),
        lambda value: value.update(image_digests=["sha256:bad"]),
        lambda value: value.update(image_digests=list(reversed(value["image_digests"]))),
        lambda value: value.update(image_digests=value["image_digests"] * 2),
    ],
)
def test_policy_schema_is_strict(mutation: Any) -> None:
    value = json.loads(FIXTURE_BYTES)
    mutation(value)
    with pytest.raises(ValueError):
        parse_stage_d_policy(
            json.dumps(value).encode(),
            now=datetime(2026, 9, 3, 22, tzinfo=UTC),
        )


def test_policy_schema_rejects_duplicate_keys_and_non_utf8_json() -> None:
    duplicate = FIXTURE_BYTES.rstrip().removesuffix(b"}") + b',"plane":"gcp"}\n'
    with pytest.raises(ValueError, match="duplicate key"):
        parse_stage_d_policy(duplicate, now=datetime(2026, 9, 3, 22, tzinfo=UTC))
    with pytest.raises(ValueError, match="UTF-8"):
        parse_stage_d_policy(
            FIXTURE_BYTES.decode().encode("utf-16"),
            now=datetime(2026, 9, 3, 22, tzinfo=UTC),
        )


def test_signature_schema_and_rollback_failures_retain_last_verified_policy() -> None:
    verifier = FakeVerifier()
    watermark = FakeWatermark()
    documents = {
        POLICY_URL: FIXTURE_BYTES,
        POLICY_URL + ".bundle": b"bundle",
    }
    resolver = _resolver(verifier, watermark, documents)
    assert resolver.refresh() is True
    accepted = resolver.accepted_image_digests()

    verifier.failure = ValueError("bad signature")
    assert resolver.refresh() is False
    assert resolver.accepted_image_digests() == accepted

    verifier.failure = None
    documents.pop(POLICY_URL + ".bundle")
    assert resolver.refresh() is False
    assert resolver.accepted_image_digests() == accepted
    documents[POLICY_URL + ".bundle"] = b"bundle"

    invalid = json.loads(FIXTURE_BYTES)
    invalid["sequence"] = 1201
    invalid["unknown"] = True
    documents[POLICY_URL] = json.dumps(invalid).encode()
    assert resolver.refresh() is False
    assert resolver.accepted_image_digests() == accepted

    documents[POLICY_URL] = _policy_document(1199)
    assert resolver.refresh() is False
    assert resolver.accepted_image_digests() == accepted

    future = json.loads(FIXTURE_BYTES)
    future["sequence"] = 1201
    future["issued_at"] = "2026-09-04T00:00:00Z"
    documents[POLICY_URL] = json.dumps(future).encode()
    assert resolver.refresh() is False
    assert resolver.accepted_image_digests() == accepted


def test_sigstore_adapter_verifies_literal_bytes_with_pinned_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: dict[str, Any] = {}

    class Bundle:
        @classmethod
        def from_json(cls, raw: str) -> object:
            calls["bundle_json"] = raw
            return object()

    class VerifierInstance:
        def verify_artifact(self, **kwargs: Any) -> None:
            calls["verify"] = kwargs

    class Verifier:
        @classmethod
        def production(cls) -> VerifierInstance:
            calls["production"] = True
            return VerifierInstance()

    class Identity:
        def __init__(self, *, identity: str, issuer: str) -> None:
            calls["identity"] = (identity, issuer)

    sigstore = types.ModuleType("sigstore")
    sigstore.__path__ = []
    models = types.ModuleType("sigstore.models")
    models.Bundle = Bundle  # type: ignore[attr-defined]
    verify = types.ModuleType("sigstore.verify")
    verify.__path__ = []
    verify.Verifier = Verifier  # type: ignore[attr-defined]
    policy = types.ModuleType("sigstore.verify.policy")
    policy.Identity = Identity  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sigstore", sigstore)
    monkeypatch.setitem(sys.modules, "sigstore.models", models)
    monkeypatch.setitem(sys.modules, "sigstore.verify", verify)
    monkeypatch.setitem(sys.modules, "sigstore.verify.policy", policy)

    settings = Settings(environment="test")
    SigstoreBundleVerifier().verify(
        FIXTURE_BYTES,
        b'{"mediaType":"bundle"}',
        certificate_identity=settings.stage_d_policy_cert_identity,
        oidc_issuer=settings.stage_d_policy_oidc_issuer,
    )

    assert calls["production"] is True
    assert calls["bundle_json"] == '{"mediaType":"bundle"}'
    assert calls["identity"] == (
        settings.stage_d_policy_cert_identity,
        settings.stage_d_policy_oidc_issuer,
    )
    assert calls["verify"]["input_"] == FIXTURE_BYTES


def test_missing_durable_watermark_fails_closed() -> None:
    class MissingWatermark:
        def advance(self, **_kwargs: Any) -> bool:
            return False

        def highest_sequence(self, **_kwargs: Any) -> int | None:
            return None

    resolver = StageDPolicyResolver(
        Settings(
            environment="test",
            trust_gcp_release_url="https://trust.example/trust/gcp-release.json",
            trust_gcp_release_fallback_urls="",
        ),
        MissingWatermark(),
        verifier=FakeVerifier(),
        wall_clock=lambda: datetime(2026, 9, 3, 22, tzinfo=UTC),
        client_factory=_client_factory(
            {POLICY_URL: FIXTURE_BYTES, POLICY_URL + ".bundle": b"bundle"}
        ),
    )
    assert resolver.refresh() is False
    assert resolver.accepted_image_digests() == frozenset()


def test_stage_d_settings_defaults_are_fail_closed_and_contract_pinned() -> None:
    settings = Settings(environment="test")
    assert settings.stage_d_eligibility_enabled is False
    assert settings.stage_d_heartbeat_enabled is True
    assert settings.stage_d_pilot_workspaces == {
        "45819281-0ce9-4811-a0cd-c660ab3a116d"
    }
    assert settings.stage_d_policy_refresh_seconds == 60
    assert settings.stage_d_policy_cert_identity == (
        "https://github.com/Lore-Hex/quill-cloud-proxy/.github/workflows/"
        "publish-trust-gcp.yml@refs/heads/main"
    )
    assert settings.stage_d_policy_oidc_issuer == (
        "https://token.actions.githubusercontent.com"
    )
    assert settings.stage_d_accepted_gcp_digests == frozenset()
    assert settings.reap_snapshot_booking_enabled is False


def test_deployed_internal_surface_registers_nonblocking_policy_warm() -> None:
    from trusted_router.main import create_app

    settings = Settings(environment="test", service_surface="internal")
    # Build the validated test fixture first, then model a deployed worker so
    # this test proves the production-only startup wiring without credentials.
    settings.environment = "worker"
    app = create_app(
        settings,
        configure_store_arg=False,
        init_observability=False,
    )

    assert "_warm_stage_d_policy" in {
        handler.__name__ for handler in app.router.on_startup
    }


def test_spanner_typed_watermark_is_strictly_monotonic() -> None:
    store, db = make_fake_store(request_record_write_mode="typed")
    watermark = StorePolicyWatermark(store)
    now = datetime(2026, 9, 3, 22, tzinfo=UTC)

    assert watermark.highest_sequence(plane="gcp") is None
    assert watermark.advance(plane="gcp", sequence=1200, updated_at=now) is True
    assert watermark.highest_sequence(plane="gcp") == 1200
    assert watermark.advance(plane="gcp", sequence=1200, updated_at=now) is False
    assert watermark.advance(plane="gcp", sequence=1199, updated_at=now) is False
    assert watermark.advance(plane="gcp", sequence=1201, updated_at=now) is True
    assert db.stage_d_policy_watermarks["gcp"]["highest_sequence"] == 1201


def test_two_replicas_accept_same_verified_sequence_without_second_advance() -> None:
    verifier = FakeVerifier()
    store, db = make_fake_store(request_record_write_mode="typed")
    documents = {
        POLICY_URL: _policy_document(852),
        POLICY_URL + ".bundle": b"bundle",
    }
    replica_a = _resolver(verifier, StorePolicyWatermark(store), documents)
    replica_b = _resolver(verifier, StorePolicyWatermark(store), documents)

    assert replica_a.refresh() is True
    watermark_version = db.stage_d_policy_watermark_versions["gcp"]
    assert replica_b.refresh() is True
    assert replica_a.current_policy().sequence == 852  # type: ignore[union-attr]
    assert replica_b.current_policy().sequence == 852  # type: ignore[union-attr]
    assert db.stage_d_policy_watermarks["gcp"]["highest_sequence"] == 852
    assert db.stage_d_policy_watermark_versions["gcp"] == watermark_version


def test_sequence_below_durable_watermark_is_rejected() -> None:
    verifier = FakeVerifier()
    watermark = FakeWatermark()
    documents = {
        POLICY_URL: _policy_document(852),
        POLICY_URL + ".bundle": b"bundle",
    }
    resolver = _resolver(verifier, watermark, documents)
    assert resolver.refresh() is True
    accepted = resolver.current_policy()

    documents[POLICY_URL] = _policy_document(851)
    assert resolver.refresh() is False
    assert resolver.current_policy() is accepted
    assert watermark.highest == 852


class ManualClock:
    """A served resolver's monotonic clock, which its fetch deadlines run on,
    moved only by the test. A healthy fetch cannot pass its deadline however
    long the runner stalls the process: on real time, run 49390712274 failed
    a priming refresh with WriteTimeout (a deadline found already passed
    before the request was written) while dozens of that shard's tests ran
    2 to 7 s slower than on its retry, and run 42185972310 failed one on a
    shortened deadline. A hang ends where the test says (expire_each_drip)."""

    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


def expire_each_drip(host: Any, clock: ManualClock) -> list[float]:
    """Each time ``host`` starts to hang a fetch, move ``clock`` to that
    fetch's deadline, so the fetch fails there: ordered by the hang itself,
    not by how fast the runner is. Returns the readings at which the drips
    began."""
    import trusted_router.stage_d_policy as stage_d_policy

    began: list[float] = []

    def expire() -> None:
        began.append(clock.now)
        clock.now += stage_d_policy._FETCH_TIMEOUT_SECONDS

    host.on_drip = expire
    return began


@pytest.fixture
def hosts() -> Any:
    """Release hosts on 127.0.0.1, closed (threads joined) after the test."""
    from tests.fakes.release_host import ReleaseHost

    started: list[ReleaseHost] = []

    def start(sequence: int = 1200) -> ReleaseHost:
        host = ReleaseHost(_policy_document(sequence))
        started.append(host)
        return host

    yield start
    for host in started:
        host.close()


@pytest.fixture
def release_host(hosts: Any) -> Any:
    return hosts()


class EventJoin:
    """A served resolver's join of a refresh's network part, ended by an
    event, not by real time. It records every join's timeout. A join waits
    for the thread as Thread.join does, unless ``runs_out_at`` is set: then
    it returns once that event is set (and clears it), as if the timeout ran
    out at that moment, however slow the runner. On real time (a join shrunk
    to 1.5 s, checked against 5 s) a runner stall like run 49390712274's
    could fail a refresh that gave up correctly."""

    def __init__(self) -> None:
        self.timeouts: list[float] = []
        self.runs_out_at: Any = None

    def __call__(self, thread: Any, timeout: float) -> None:
        self.timeouts.append(timeout)
        runs_out_at, self.runs_out_at = self.runs_out_at, None
        if runs_out_at is None:
            thread.join(timeout)
        else:
            # Bounded only so the thread of a failed test does not wait forever.
            runs_out_at.wait(60)


class BlockingVerifier(FakeVerifier):
    """Verifies once ``gate`` is open: a Sigstore TUF refresh that hangs.
    While the gate is closed only its own wait (HOLD) ends a verification, so
    a refresh that waited for one could return no sooner: hang detection
    around such a refresh is shorter than that (20 s)."""

    def __init__(self) -> None:
        import threading

        super().__init__()
        self.gate = threading.Event()
        self.gate.set()
        self.waiting = threading.Event()

    def verify(self, document: bytes, bundle: bytes, **kwargs: Any) -> None:
        super().verify(document, bundle, **kwargs)
        if not self.gate.is_set():
            self.waiting.set()
        self.gate.wait(HOLD)


def _served_resolver(urls: list[str], watermark: PolicyWatermark,
                     verifier: FakeVerifier | None = None,
                     clock: ManualClock | None = None,
                     join: EventJoin | None = None) -> StageDPolicyResolver:
    from tests.fakes.release_host import plain_http_client_factory

    return StageDPolicyResolver(
        Settings(environment="test"),
        watermark,
        verifier=verifier or FakeVerifier(),
        release_urls=urls,
        monotonic=ManualClock() if clock is None else clock,
        wall_clock=lambda: datetime(2026, 9, 3, 22, tzinfo=UTC),
        client_factory=plain_http_client_factory,
        join=EventJoin() if join is None else join,
    )


def _within(seconds: float, target: Any) -> Any:
    """target() in a thread: its outcome, failing when it is still running
    after ``seconds``."""
    import threading

    outcome: list[Any] = []
    thread = threading.Thread(target=lambda: outcome.append(target()), daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), "still running"
    return outcome[0]


def _network_thread(resolver: StageDPolicyResolver) -> Any:
    """The thread of the resolver's latest network part."""
    run = resolver._network
    thread = getattr(run, "thread", run)  # a bare Thread before _NetworkRun
    assert thread is not None
    return thread


@pytest.mark.parametrize(("counted", "late", "asked", "error"), [
    # Two stops, of which the suite's clock counts 0.25 s each: it goes on.
    ([0.25, 0.25], False, [5.0, 4.75, 4.5], None),
    # One stop, then no answer in the rest of its limit either.
    ([0.25, 4.75], False, [5.0, 4.75], "ReadTimeout"),
    # The fetch's deadline passed during the stop.
    ([0.25], True, [5.0], "ReadTimeout"),
    # No stop.
    ([5.0], False, [5.0], "ReadTimeout"),
])
def test_a_read_goes_on_for_what_a_stop_of_the_process_took_of_its_limit(
    release_host: Any, counted: list[float], late: bool, asked: list[float], error: str | None,
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """The served tests' sockets have production's real limit, 5 s, and a busy
    runner can stop the process for longer. A read that timed out goes on for
    what is left of that limit on the suite's clock. With nothing left there,
    or past the fetch's deadline, it ends as in production."""
    import logging

    from httpcore._backends.sync import SyncStream

    import trusted_router.stage_d_policy as stage_d_policy
    from tests.fakes import release_host as fake

    caplog.set_level(logging.WARNING, logger="trusted_router.stage_d_policy")
    monkeypatch.setattr(stage_d_policy, "_FETCH_TIMEOUT_SECONDS", 5.0)
    suite_clock, fetch_clock = ManualClock(), ManualClock()
    limits, read = [], SyncStream.read

    def scripted(stream: Any, max_bytes: int, timeout: Any = None) -> bytes:
        limits.append(timeout)
        if len(limits) > len(counted):
            return read(stream, max_bytes, timeout)
        suite_clock.now += counted[len(limits) - 1]
        fetch_clock.now += 5.0 if late else 0.0
        raise httpcore.ReadTimeout("timed out")

    monkeypatch.setattr(SyncStream, "read", scripted)
    monkeypatch.setattr(fake, "time", types.SimpleNamespace(monotonic=suite_clock))
    resolver = _served_resolver([release_host.release_url], FakeWatermark(), clock=fetch_clock)
    assert resolver.refresh() is (error is None)
    assert limits[:len(counted) + 1] == asked
    assert [record.getMessage() for record in caplog.records] == (
        [] if error is None else [f"stage_d.policy_refresh_failed error_class={error}"])


HANGS = ["header-drip", "deflate-forever"]


@pytest.mark.parametrize("mode", HANGS)
def test_a_release_host_that_never_finishes_fails_the_refresh_within_its_timeout(
    release_host: Any, mode: str, caplog: pytest.LogCaptureFixture,
) -> None:
    """Through the real httpx client, neither a header drip nor endless empty
    deflate blocks trips any httpx timeout. The refresh still fails within
    its timeout, keeps the verified policy and releases _refresh_lock, so
    kick's worker queued behind it finishes too.

    On a ManualClock: the priming refresh and the positive control cannot
    pass their fetch deadlines however slow the runner, and each hung
    fetch's deadline passes when the host starts to hang it. The refresh's
    join keeps its production timeout, so a refresh fails on its fetch
    deadline (ReadTimeout) or not at all within the bounds below."""
    import logging
    import threading

    caplog.set_level(logging.WARNING, logger="trusted_router.stage_d_policy")
    watermark = FakeWatermark()
    clock = ManualClock()
    resolver = _served_resolver([release_host.release_url], watermark, clock=clock)
    assert resolver.refresh_now() is True
    verified = resolver.current_policy()
    release_host.mode = mode
    release_host.document = _policy_document(1201)
    drips = expire_each_drip(release_host, clock)
    try:
        refreshing: list[bool] = []
        publisher = threading.Thread(
            target=lambda: refreshing.append(resolver.refresh_now()), daemon=True)
        publisher.start()
        resolver.kick()
        kick_worker = resolver._worker
        assert kick_worker is not None
        # Hang detection only, far past the milliseconds each refresh takes
        # once its drip begins.
        publisher.join(60)
        kick_worker.join(60)
        assert not publisher.is_alive() and not kick_worker.is_alive(), "a refresh hung"
        assert refreshing == [False]
        # One after the other, each fetched the document, hung, and failed
        # at its own fetch deadline: not at the join (TimeoutError), and not
        # skipped behind an abandoned fetch (PreviousFetchRunning).
        assert (len(drips), release_host.requests) == (2, 4)
        assert [record.getMessage() for record in caplog.records] == [
            "stage_d.policy_refresh_failed error_class=ReadTimeout"] * 2
        assert resolver.current_policy() is verified and watermark.highest == 1200
        assert resolver._refresh_lock.acquire(timeout=HANG)
        resolver._refresh_lock.release()
    finally:
        release_host.end_drips()
    # Positive control: once the host stops, the next refresh accepts the new policy.
    release_host.mode = "ok"
    network = _network_thread(resolver)
    network.join(HANG)
    assert not network.is_alive()
    assert resolver.refresh() is True
    assert resolver.current_policy().sequence == 1201  # type: ignore[union-attr]


@pytest.mark.parametrize("mode", HANGS)
def test_a_primary_that_never_finishes_falls_back_within_one_refresh(
    hosts: Any, mode: str,
) -> None:
    """Each release URL has its own fetch deadline: a hung primary times out
    and the fallback serves the policy in the same refresh, so a primary
    that never finishes cannot keep a healthy fallback out.

    On a ManualClock: the primary's deadline passes when it starts to hang,
    so the fallback's fetches run after it, on a deadline of their own (one
    shared with the primary would already have passed)."""
    import trusted_router.stage_d_policy as stage_d_policy

    # Room in the refresh's join for the primary's whole fetch deadline and
    # the fallback's.
    assert stage_d_policy.REFRESH_TIMEOUT_SECONDS >= 2 * stage_d_policy._FETCH_TIMEOUT_SECONDS
    primary, fallback = hosts(1200), hosts(1201)
    primary.mode = mode
    watermark = FakeWatermark()
    clock = ManualClock()
    drips = expire_each_drip(primary, clock)
    resolver = _served_resolver([primary.release_url, fallback.release_url], watermark,
                                clock=clock)
    try:
        # True only if the network part returned within the refresh's join.
        assert _within(stage_d_policy.REFRESH_TIMEOUT_SECONDS + 5, resolver.refresh) is True
        # The primary was reached and held until its fetch deadline, not refused.
        assert len(drips) == 1
        assert resolver.current_policy().sequence == 1201  # type: ignore[union-attr]
        assert (primary.requests, fallback.requests, watermark.highest) == (1, 2, 1201)
    finally:
        primary.end_drips()
    network = _network_thread(resolver)
    network.join(HANG)
    assert not network.is_alive()


def test_a_primary_below_the_watermark_falls_back_to_a_newer_release(
    hosts: Any,
) -> None:
    """The watermark is read before the network part and passed in as a
    floor: a validly signed primary below it is skipped for the fallback, so
    a fresh instance does not end up with an empty set."""
    import trusted_router.stage_d_policy as stage_d_policy

    # Healthy fetches only: wait out the whole refresh timeout before
    # calling one hung.
    bound = stage_d_policy.REFRESH_TIMEOUT_SECONDS + 5
    primary, fallback = hosts(1199), hosts(1201)
    watermark = FakeWatermark()
    watermark.highest = 1200
    resolver = _served_resolver([primary.release_url, fallback.release_url], watermark)
    assert resolver.current_policy() is None
    assert _within(bound, resolver.refresh) is True
    assert resolver.current_policy().sequence == 1201  # type: ignore[union-attr]
    assert watermark.highest == 1201
    assert (primary.requests, fallback.requests) == (2, 2)
    # Positive control: with every release below the watermark, nothing is accepted.
    fallback.document = _policy_document(1198)
    watermark.highest = 1202
    assert _within(bound, resolver.refresh) is False
    assert resolver.current_policy().sequence == 1201  # type: ignore[union-attr]
    assert watermark.highest == 1202


def test_a_verification_that_hangs_fails_the_refresh_and_its_late_result_is_discarded(
    release_host: Any,
) -> None:
    import trusted_router.stage_d_policy as stage_d_policy

    watermark = FakeWatermark()
    verifier = BlockingVerifier()
    join = EventJoin()
    resolver = _served_resolver([release_host.release_url], watermark, verifier, join=join)
    assert resolver.refresh() is True
    verified = resolver.current_policy()
    release_host.document = _policy_document(1201)
    verifier.gate.clear()
    try:
        # The refresh's timeout runs out once the verification hangs.
        join.runs_out_at = verifier.waiting
        assert _within(20, resolver.refresh) is False
        # It gave up at its timeout, the verification still hanging.
        assert verifier.waiting.is_set() and _network_thread(resolver).is_alive()
        assert join.timeouts == [stage_d_policy.REFRESH_TIMEOUT_SECONDS] * 2
        assert resolver.current_policy() is verified and watermark.highest == 1200
    finally:
        verifier.gate.set()
    # The abandoned verification completes with a valid newer policy: it
    # changes nothing, neither the policy nor the watermark.
    network = _network_thread(resolver)
    network.join(HANG)
    assert not network.is_alive() and len(verifier.calls) == 2
    assert resolver.current_policy() is verified and watermark.highest == 1200
    # Positive control: the next refresh accepts it.
    assert resolver.refresh() is True
    assert resolver.current_policy().sequence == 1201  # type: ignore[union-attr]
    assert watermark.highest == 1201


def test_no_second_fetch_starts_while_an_abandoned_one_runs(
    release_host: Any, caplog: pytest.LogCaptureFixture,
) -> None:
    """A hang the fetch deadlines do not cover costs one thread, not one per
    refresh, and is logged once, then once more when it ends."""
    import logging

    import trusted_router.stage_d_policy as stage_d_policy

    caplog.set_level(logging.INFO, logger="trusted_router.stage_d_policy")
    verifier = BlockingVerifier()
    join = EventJoin()
    resolver = _served_resolver([release_host.release_url], FakeWatermark(), verifier,
                                join=join)
    verifier.gate.clear()
    try:
        # The refresh's timeout runs out once its fetches are done and it is
        # stuck in the verification.
        join.runs_out_at = verifier.waiting
        assert _within(20, resolver.refresh) is False
        assert verifier.waiting.is_set()
        assert join.timeouts == [stage_d_policy.REFRESH_TIMEOUT_SECONDS]
        abandoned = _network_thread(resolver)
        assert abandoned.is_alive()
        requests, verifications = release_host.requests, len(verifier.calls)
        # Failed at once, read from the order of events, not a stopwatch:
        # with the refresh timeout longer than the test may run (pytest's is
        # 600 s), a refresh that waited on the abandoned thread could return
        # only once that thread ends, which takes the gate opening below or
        # BlockingVerifier's own wait (HOLD) running out.
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(stage_d_policy, "REFRESH_TIMEOUT_SECONDS", 3600.0)
            for _ in range(3):
                # Hang detection: short of the verifier's HOLD, far past the
                # moment a skip takes.
                assert _within(20, resolver.refresh) is False
                # No join, no fetch, no verification, no thread.
                assert _network_thread(resolver) is abandoned and abandoned.is_alive()
        assert (release_host.requests, len(verifier.calls)) == (requests, verifications)
        assert len(join.timeouts) == 1
    finally:
        verifier.gate.set()
    abandoned.join(HANG)
    assert not abandoned.is_alive()
    messages = [record.getMessage() for record in caplog.records]
    assert messages.count("stage_d.policy_refresh_failed error_class=PreviousFetchRunning") == 1
    assert messages.count("stage_d.policy_abandoned_fetch_ended error_class=StageDPolicy") == 1
    # Positive control: with the abandoned fetch gone, a refresh fetches again.
    assert resolver.refresh() is True
    assert release_host.requests == requests + 2
    latest = _network_thread(resolver)
    assert latest is not abandoned
    latest.join(HANG)
    assert not latest.is_alive()
