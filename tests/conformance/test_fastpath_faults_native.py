"""End-to-end native tests of Python's real handlers against real Go fastpath
nodes and a real Go auditor writing marked settles on the Spanner emulator
(docs/design/fast-admission-terminals.md, sections 4.1 to 4.5 and 8.1)."""

from __future__ import annotations

import contextvars
import datetime as dt
import json
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock
from uuid import NAMESPACE_URL, uuid4, uuid5

import anyio
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from google.cloud import spanner
from google.cloud.spanner_v1 import param_types as pt

import trusted_router.billing_snapshot as billing
from tests.conformance.fastpath_nodes import FastpathNodes, build_serve_binary
from tests.conformance.spanner_emulator import emulator_resources, emulator_store, require_emulators
from tests.fixture_routes import drop_routes, serve_on_fixture_route
from trusted_router import (
    storage_gcp,
    storage_gcp_async_settle,
    storage_gcp_io,
    storage_gcp_settle_outbox,
)
from trusted_router.catalog import MODELS
from trusted_router.catalog_data import Model, PriceTier
from trusted_router.config import Settings
from trusted_router.gateway_boot import GatewayBoot, boot_auth_digest
from trusted_router.main import create_app
from trusted_router.receipt_keys import b64url_encode
from trusted_router.routes import settlements
from trusted_router.routes.internal import gateway
from trusted_router.services import (
    async_settle,
    async_settle_handler,
    budget_alerts,
    fastpath_marked,
    fastpath_marks,
    settle_followup_drain,
    settle_outbox_apply,
    settle_outbox_drain,
)
from trusted_router.services import fastpath_frontdoor as fd
from trusted_router.services.auto_refill import AutoRefillOutcome
from trusted_router.services.settle_followup_drain import drain_settle_followups
from trusted_router.storage import InMemoryStore, configure_store
from trusted_router.storage_gcp_async_admission import HEALTH_ID, HEALTH_KIND
from trusted_router.storage_gcp_settle_followups import TURN_SECONDS, settle_followups
from trusted_router.storage_models import ApiKey, generation_id_for_authorization

pytestmark = pytest.mark.xdist_group("conformance-spanner-emulator")

MODEL = "anthropic/claude-haiku-4.5"
BOOT_DIGEST = "sha256:" + "11" * 32
INTERNAL_TOKEN = "test-internal-gateway-token"  # noqa: S105 - test fixture bearer token.
HANG_GUARD_SECONDS = 300.0
LONG_WAIT_SECONDS = 120.0

# Clock advances match serveConfig in fastpath/internal/service/serve_test.go
# (Window 24h, MaxLife 2h20m, Grace 2m, PublishDeadline 1m, Skew 2s,
# StreamReap 2h/300s). Spanner stamps tr_lease.expiry at real commit time plus
# 24h, while owners and the auditor read the injected clock. Step order matters
# in each of the three places time passes:
# 1. Owner reap (3h): crosses StreamReap (2h + Skew) and MaxLife + Grace (2h22m)
#    while staying below Window (24h), so the live owner stays within cutoff and
#    reaps or releases holds without the auditor expiring the lease.
# 2. Handed-off drain (24h3m): live settles are appended to tr_lease_drain
#    before advancing past fence_time + Skew (24h1m4s) so the auditor applies
#    drain rows ahead of any reap check, and staying below expiry + MaxLife +
#    Grace (26h22m) closes the lease by its hand-off hold list.
# 3. Killed owner close (26h25m): any abandoned heartbeat is committed by the
#    auditor (mirroring PublishDeadline) and any live settles land in
#    tr_lease_drain before advancing past expiry + MaxLife + Grace (26h22m), so
#    live settles win, abandoned holds reap, and the unlisted lease closes.
LEASE_WINDOW_SECONDS = 24 * 3600
OWNER_REAP_ADVANCE_SECONDS = 3 * 3600
HANDOFF_DRAIN_ADVANCE_SECONDS = LEASE_WINDOW_SECONDS + 3 * 60
KILLED_CLOSE_ADVANCE_SECONDS = LEASE_WINDOW_SECONDS + 2 * 3600 + 25 * 60
# auditor.Runtime.closeAt stamps endSince when a draining lease empties and
# requires a subsequent tick at least Skew (2s) later. Advancing past Skew
# closes the lease without waiting for elapsed wall time.
CLOSE_SKEW_ADVANCE_SECONDS = 3


@dataclass(frozen=True)
class Tenant:
    workspace_id: str
    raw_key: str
    api_key: ApiKey


@pytest.fixture(scope="session")
def serve_binary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    # Asked first: a job with no emulator skips every test here (emulator_resources), and builds no
    # node for a test that will not run. Such a job need not have the Go that the nodes are built by.
    require_emulators()
    return build_serve_binary(tmp_path_factory.mktemp("fastpath-serve"))


class _LongFailAfterAnyio:
    """Delegate anyio calls while raising fail_after waits in settlements.py."""

    def __getattr__(self, name: str) -> Any:
        return getattr(anyio, name)

    def fail_after(self, delay: float | None, shield: bool = False) -> Any:
        raised = None if delay is None else max(float(delay), LONG_WAIT_SECONDS)
        return anyio.fail_after(raised, shield=shield)


class _LongDeadlineVar:
    """Wrap storage_gcp_io._SPANNER_RPC_DEADLINE so every short RPC budget lasts
    at least LONG_WAIT_SECONDS."""

    def __init__(self, inner: contextvars.ContextVar[float | None]) -> None:
        self._inner = inner

    def get(self, *args: Any, **kwargs: Any) -> float | None:
        return self._inner.get(*args, **kwargs)

    def set(self, value: float | None) -> Any:
        if value is not None:
            value = max(float(value), time.monotonic() + LONG_WAIT_SECONDS)
        return self._inner.set(value)

    def reset(self, token: Any) -> None:
        self._inner.reset(token)


def _patch_long_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Extend Python-side wait budgets to at least LONG_WAIT_SECONDS without
    changing production code."""
    monkeypatch.setattr(fd, "CONNECT_TIMEOUT_SECONDS", LONG_WAIT_SECONDS)
    monkeypatch.setattr(fd, "BREAKER_THRESHOLD", 10**9)
    monkeypatch.setattr(fd, "BREAKER_COOLDOWN_SECONDS", 0.0)

    orig_fd_init = fd.FrontDoorClient.__init__

    def long_fd_init(self: Any, *args: Any, timeout_seconds: float, **kwargs: Any) -> None:
        orig_fd_init(self, *args, timeout_seconds=max(float(timeout_seconds), LONG_WAIT_SECONDS), **kwargs)

    monkeypatch.setattr(fd.FrontDoorClient, "__init__", long_fd_init)

    orig_budget_init = fastpath_marked.Budget.__init__

    def long_budget_init(self: Any, deadline: float, clock: Callable[[], float]) -> None:
        orig_budget_init(self, max(deadline, clock() + LONG_WAIT_SECONDS), clock)

    monkeypatch.setattr(fastpath_marked.Budget, "__init__", long_budget_init)

    monkeypatch.setattr(settlements, "anyio", _LongFailAfterAnyio())

    orig_handle = settlements.handle

    def long_handle(*args: Any, started: float, **kwargs: Any) -> Any:
        return orig_handle(*args, started=started + (LONG_WAIT_SECONDS - 2.0), **kwargs)

    monkeypatch.setattr(settlements, "handle", long_handle)

    monkeypatch.setattr(
        storage_gcp_io,
        "_SPANNER_RPC_DEADLINE",
        _LongDeadlineVar(storage_gcp_io._SPANNER_RPC_DEADLINE),
    )

    orig_configure_deadlines = storage_gcp.configure_spanner_rpc_deadlines

    def long_configure_deadlines(database: Any, *, max_seconds: float = LONG_WAIT_SECONDS) -> None:
        orig_configure_deadlines(database, max_seconds=max(float(max_seconds), LONG_WAIT_SECONDS))

    monkeypatch.setattr(storage_gcp, "configure_spanner_rpc_deadlines", long_configure_deadlines)
    monkeypatch.setattr(storage_gcp_io, "configure_spanner_rpc_deadlines", long_configure_deadlines)

    orig_run_txn = storage_gcp_io.run_in_transaction_with_retry

    def long_run_txn(
        database: Any,
        func: Any,
        *,
        total_budget_seconds: float = LONG_WAIT_SECONDS,
        **kwargs: Any,
    ) -> Any:
        return orig_run_txn(
            database,
            func,
            total_budget_seconds=max(float(total_budget_seconds), LONG_WAIT_SECONDS),
            **kwargs,
        )

    monkeypatch.setattr(storage_gcp_io, "TXN_BUDGET_SECONDS", LONG_WAIT_SECONDS)
    monkeypatch.setattr(storage_gcp_io, "run_in_transaction_with_retry", long_run_txn)
    for module_name, module in list(sys.modules.items()):
        if (
            module is not None
            and module_name.split(".")[0] == "trusted_router"
            and vars(module).get("run_in_transaction_with_retry") is orig_run_txn
        ):
            monkeypatch.setattr(module, "run_in_transaction_with_retry", long_run_txn)

    monkeypatch.setattr(settle_followup_drain, "PASS_SECONDS", int(LONG_WAIT_SECONDS))
    monkeypatch.setattr(async_settle, "CACHE_SECONDS", LONG_WAIT_SECONDS)


class _ControlledClock:
    """One controllable UTC wall clock shared across modules patched to read it."""

    def __init__(self, initial: dt.datetime | None = None) -> None:
        base = initial or dt.datetime.now(dt.UTC)
        if base.tzinfo is None:
            base = base.replace(tzinfo=dt.UTC)
        self._now = base.astimezone(dt.UTC).replace(microsecond=0)

    def now(self, tz: dt.tzinfo | None = None) -> dt.datetime:
        if tz is None:
            return self._now.replace(tzinfo=None)
        return self._now.astimezone(tz)

    def timestamp(self) -> float:
        return self._now.timestamp()

    def iso_now(self) -> str:
        return self._now.isoformat().replace("+00:00", "Z")

    def set(self, at: dt.datetime) -> None:
        if at.tzinfo is None:
            at = at.replace(tzinfo=dt.UTC)
        subsecond = at.microsecond or getattr(at, "nanosecond", 0)
        target = dt.datetime(
            at.year, at.month, at.day, at.hour, at.minute, at.second, tzinfo=at.tzinfo,
        ).astimezone(dt.UTC)
        if subsecond:
            target = target + dt.timedelta(seconds=1)
        if target > self._now:
            self._now = target

    def advance(self, seconds: float) -> None:
        if seconds > 0:
            self._now = self._now + dt.timedelta(seconds=seconds)


class _ControlledTime:
    """Delegate time calls while replacing time.time() with a controlled clock."""

    def __init__(self, clock: _ControlledClock) -> None:
        self._clock = clock

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)

    def time(self) -> float:
        return self._clock.timestamp()


def _controlled_dt_module(clock: _ControlledClock) -> Any:
    real_dt = dt

    class _ControlledDatetime(dt.datetime):
        @classmethod
        def now(cls, tz: dt.tzinfo | None = None) -> dt.datetime:
            return clock.now(tz)

    class _Module:
        def __getattr__(self, name: str) -> Any:
            return getattr(real_dt, name)

        UTC = real_dt.UTC
        datetime = _ControlledDatetime
        timedelta = real_dt.timedelta

    return _Module()


def _patch_clocks(monkeypatch: pytest.MonkeyPatch) -> tuple[_ControlledClock, _ControlledClock]:
    """Pin ticket issuance/verification and outbox/drain clocks to controlled
    wall clocks so elapsed real time cannot expire tickets or split queue and
    drain clocks."""
    ticket_clock = _ControlledClock()
    ticket_time = _ControlledTime(ticket_clock)
    monkeypatch.setattr(async_settle, "time", ticket_time)
    monkeypatch.setattr(async_settle_handler, "time", ticket_time)

    queue_clock = _ControlledClock()
    queue_dt = _controlled_dt_module(queue_clock)
    monkeypatch.setattr(storage_gcp_settle_outbox, "_iso_now", queue_clock.iso_now)
    monkeypatch.setattr(storage_gcp_async_settle, "_iso_now", queue_clock.iso_now)
    monkeypatch.setattr(settle_outbox_drain, "dt", queue_dt)
    monkeypatch.setattr(settle_outbox_drain, "time", _ControlledTime(queue_clock))
    monkeypatch.setattr(settle_outbox_apply, "dt", queue_dt)
    return ticket_clock, queue_clock


def _freeze_route(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin MODEL and its single route to fixed prices so catalog data refreshes
    cannot change routing or charges in this suite."""
    tier = PriceTier(
        max_prompt_tokens=None,
        prompt_price_microdollars_per_million_tokens=1_055_000,
        completion_price_microdollars_per_million_tokens=5_275_000,
        prompt_cached_price_microdollars_per_million_tokens=105_500,
    )
    frozen_model = Model(
        id=MODEL,
        name="Claude Haiku 4.5 (Fault Suite Fixture)",
        provider="anthropic",
        context_length=200_000,
        prepaid_available=True,
        byok_available=True,
        prompt_price_microdollars_per_million_tokens=1_055_000,
        completion_price_microdollars_per_million_tokens=5_275_000,
        published_prompt_price_microdollars_per_million_tokens=1_055_000,
        published_completion_price_microdollars_per_million_tokens=5_275_000,
        price_tiers=(tier,),
        published_price_tiers=(tier,),
    )
    drop_routes(monkeypatch, MODEL)
    monkeypatch.delitem(MODELS, MODEL, raising=False)
    serve_on_fixture_route(
        monkeypatch,
        MODEL,
        "anthropic",
        author="anthropic",
        usage_type="Credits",
        upstream_id="claude-haiku-4-5-20251001",
        model=frozen_model,
        prompt_price_microdollars_per_million_tokens=1_055_000,
        completion_price_microdollars_per_million_tokens=5_275_000,
        published_prompt_price_microdollars_per_million_tokens=1_055_000,
        published_completion_price_microdollars_per_million_tokens=5_275_000,
        price_tiers=(tier,),
        published_price_tiers=(tier,),
        supported_parameters=("tools", "max_tokens", "reasoning", "include_reasoning", "structured_outputs"),
    )


@pytest.fixture(scope="session")
def ticket_key_file(tmp_path_factory: pytest.TempPathFactory) -> Path:
    private = Ed25519PrivateKey.generate()
    path = tmp_path_factory.mktemp("ticket-key") / "ticket.pem"
    path.write_bytes(
        private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return path


_TABLE_COLUMNS: dict[tuple[str, str], tuple[str, ...]] = {}


def wait_until(
    predicate: Callable[[], Any],
    *,
    what: str,
    timeout: float = HANG_GUARD_SECONDS,
    interval: float = 0.25,
    detail: Callable[[], str] | None = None,
) -> Any:
    """Poll predicate until it returns a truthy value or fail after a hang guard."""
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= deadline:
            extra = f" ({detail()})" if detail is not None else ""
            raise AssertionError(f"timed out after {timeout:.0f}s waiting for {what}{extra}")
        time.sleep(interval)


class Harness:
    """Real FastAPI app, Spanner emulator store, and live Go nodes for one test."""

    def __init__(
        self,
        *,
        database: Any,
        store: Any,
        nodes: FastpathNodes,
        ticket_key_path: Path,
        ticket_clock: _ControlledClock,
        queue_clock: _ControlledClock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self.database = database
        self.store = store
        self.nodes = nodes
        self.ticket_key_path = ticket_key_path
        self.ticket_clock = ticket_clock
        self.queue_clock = queue_clock
        self.monkeypatch = monkeypatch

        self.boot_private = Ed25519PrivateKey.generate()
        self.boot_kid = f"boot-{uuid4().hex[:12]}"
        self.store.observe_gateway_boot(
            GatewayBoot(
                kid=self.boot_kid,
                jwk={
                    "kty": "OKP",
                    "crv": "Ed25519",
                    "x": b64url_encode(self.boot_private.public_key().public_bytes_raw()),
                },
                approved=True,
                verified=True,
                image_digest=BOOT_DIGEST,
                attestation_kind="gcp-cs-jwt",
                registered_at="2026-10-04T00:00:00Z",
                declares_usage_heartbeat=True,
            )
        )

        self.marked = self._seed_tenant("marked")
        self.unmarked = self._seed_tenant("unmarked")
        self._seed_drain_health()

        self.settings, self.app = self.make_app()
        self.client = TestClient(self.app)

    def make_app(
        self,
        *,
        authority_epoch: int = 1,
        primary_region: str = "us-central1",
        ticket_kid: str = "faults-v1",
        ticket_issuer: str = "router-faults",
        ticket_key_path: Path | None = None,
        ticket_public_keys: dict[str, str] | None = None,
    ) -> tuple[Settings, Any]:
        """Build a real FastAPI app against the shared emulator store with custom
        async-settle authority settings."""
        both = f"{self.marked.workspace_id},{self.unmarked.workspace_id}"
        settings = Settings(
            _env_file=None,
            environment="test",
            service_surface="combined",
            primary_region=primary_region,
            serving_region="us-central1",
            internal_gateway_token=INTERNAL_TOKEN,
            generation_records_enabled=True,
            request_record_write_mode="typed",
            settle_outbox_enabled=True,
            stage_d_eligibility_enabled=True,
            stage_d_pilot_workspace_ids=both,
            reap_snapshot_booking_enabled=True,
            spend_lease_accepted_gcp_image_digests=BOOT_DIGEST,
            fastpath_pilot_enabled=True,
            fastpath_pilot_workspaces=both,
            fastpath_pilot_regions="us-central1",
            fastpath_pilot_streams=True,
            fastpath_heartbeat_fields=True,
            fastpath_full_record=True,
            fastpath_marked_settles=True,
            fastpath_settle_followups=True,
            fastpath_settle_mark_workspaces=self.marked.workspace_id,
            fastpath_front_door_timeout_seconds=5.0,
            heartbeat_grace_seconds=300,
            request_body_read_timeout_seconds=LONG_WAIT_SECONDS,
            async_settle_enabled=True,
            async_settle_protection=True,
            async_settle_authority_epoch=authority_epoch,
            async_settle_ticket_kid=ticket_kid,
            async_settle_ticket_issuer=ticket_issuer,
            async_settle_ticket_audience="router-settlement",
            async_settle_ticket_private_key_file=str(ticket_key_path or self.ticket_key_path),
            async_settle_ticket_public_keys=(
                json.dumps(ticket_public_keys, separators=(",", ":")) if ticket_public_keys else ""
            ),
            async_settle_pilot_workspaces=both,
            async_settle_fastpath_overlap_workspaces=both,
            stripe_secret_key="",
            ses_enabled=False,
        )
        app = create_app(
            settings,
            configure_store_arg=False,
            init_observability=False,
        )
        runtime = getattr(app.state, "async_settle", None)
        if runtime is not None and runtime.admission is not None:
            runtime.admission.wall_clock = self.ticket_clock.timestamp
        return settings, app

    def _seed_tenant(self, label: str) -> Tenant:
        tag = uuid4().hex[:12]
        user = self.store.ensure_user(f"fp-{label}-{tag}", f"fp-{label}-{tag}@example.test")
        ws = self.store.create_workspace(
            user.id,
            f"fp-{label}-{tag}",
            trial_credit_microdollars=50_000_000,
        )
        raw_key, api_key = self.store.create_api_key(
            workspace_id=ws.id,
            name=f"key-{label}-{tag}",
            creator_user_id=user.id,
        )

        def enable(tx: Any) -> None:
            tx.execute_update(
                "UPDATE tr_credit_balance SET trust_tier = 3 WHERE workspace_id = @w",
                params={"w": ws.id},
                param_types={"w": pt.STRING},
            )
            tx.insert_or_update(
                "tr_fastpath_workspace",
                columns=("workspace_id", "enabled", "changed_at"),
                values=[(ws.id, True, spanner.COMMIT_TIMESTAMP)],
            )

        self.database.run_in_transaction(enable)
        return Tenant(workspace_id=ws.id, raw_key=raw_key, api_key=api_key)

    def _seed_drain_health(self) -> None:
        now = self.ticket_clock.timestamp()
        body = json.dumps(
            {
                "v": 1,
                "authority": "local",
                "complete": True,
                "sample_count": 0,
                "backlog_count": 0,
                "frozen_micro": 0,
                "dead_count": 0,
                "observed_at": now,
                "worker_heartbeat": now,
                "p50_age_seconds": 0,
                "p95_age_seconds": 0,
                "oldest_unresolved_age_seconds": 0,
            },
            separators=(",", ":"),
        )

        def write(tx: Any) -> None:
            tx.insert_or_update(
                "tr_entities",
                columns=("kind", "id", "body", "updated_at"),
                values=[(HEALTH_KIND, HEALTH_ID, body, spanner.COMMIT_TIMESTAMP)],
            )

        self.database.run_in_transaction(write)

    def _signed_headers(
        self,
        method: str,
        path: str,
        raw_body: bytes,
        extra: dict[str, str] | None = None,
    ) -> dict[str, str]:
        sig = self.boot_private.sign(boot_auth_digest(method, path, raw_body))
        headers = {
            "Authorization": f"Bearer {INTERNAL_TOKEN}",
            "Content-Type": "application/json",
            "X-TR-Boot-Auth": f"kid={self.boot_kid},sig={b64url_encode(sig)}",
        }
        if extra:
            headers.update(extra)
        return headers

    def post_raw(
        self,
        path: str,
        raw: bytes,
        *,
        signed: bool = True,
        extra_headers: dict[str, str] | None = None,
        client: TestClient | None = None,
    ) -> Any:
        if signed:
            headers = self._signed_headers("POST", path, raw, extra_headers)
        else:
            headers = {
                "Authorization": f"Bearer {INTERNAL_TOKEN}",
                "Content-Type": "application/json",
                **(extra_headers or {}),
            }
        return (client or self.client).post(path, content=raw, headers=headers)

    def authorize(
        self,
        tenant: Tenant,
        *,
        stream: bool = True,
        async_v1: bool = False,
        client: TestClient | None = None,
    ) -> tuple[dict[str, Any], str, str]:
        """Authorize a leased request, retrying while a fresh workspace's first
        lease grants or on a transient 503."""
        nonce = f"nonce-{uuid4().hex[:16]}"

        def attempt() -> tuple[dict[str, Any], str, str] | None:
            if async_v1:
                self._seed_drain_health()
            # Use a fresh trace id per attempt so refunded warmup rows do not
            # collide with the leased authorization on gateway_request_id lookups.
            trace_id = f"rlog_{uuid4().hex}"
            body: dict[str, Any] = {
                "api_key_hash": tenant.api_key.hash,
                "api_key_lookup_hash": tenant.api_key.lookup_hash,
                "model": MODEL,
                "estimated_input_tokens": 100,
                "max_output_tokens": 100,
                "stream": stream,
                "route_type": "chat.completions",
                "gateway_request_id": trace_id,
                "invocation_nonce": nonce,
            }
            raw = json.dumps(body, separators=(",", ":")).encode("utf-8")
            extra = {"X-TR-Settlement-Mode": "async-v1"} if async_v1 else None
            resp = self.post_raw("/internal/gateway/authorize", raw, extra_headers=extra, client=client)
            if resp.status_code == 503:
                assert "Retry-After" in resp.headers, resp.headers
                return None
            assert resp.status_code == 200, resp.text
            data = resp.json()["data"]
            row = self.store.get_gateway_authorization(data["authorization_id"])
            assert row is not None
            if row.fastpath_envelope is None:
                # The first call on a fresh workspace triggers the owner's lease grant;
                # refund this fallback row so the workspace keeps no open warmup rows.
                self.refund_older_final(data, streamed=stream, client=client)
                return None
            return data, trace_id, nonce

        return wait_until(attempt, what=f"leased authorize for {tenant.workspace_id}", interval=0.25)

    def heartbeat(
        self,
        auth_data: dict[str, Any],
        *,
        seq: int,
        input_tokens: int,
        output_tokens: int,
        started_at_ms: int,
        elapsed_ms: int,
        client: TestClient | None = None,
    ) -> dict[str, Any]:
        """Send a heartbeat with the exact same bytes on 503 retries until accepted."""
        payload = {
            "authorization_id": auth_data["authorization_id"],
            "seq": seq,
            "started_at_ms": started_at_ms,
            "selected_endpoint_id": auth_data["endpoint_id"],
            "usage": {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
                "price_tier_input_tokens": 0,
                "reasoning_tokens": 0,
            },
            "elapsed_ms": elapsed_ms,
            "stream": True,
        }
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")

        def send() -> dict[str, Any] | None:
            resp = self.post_raw("/internal/gateway/heartbeat", raw, signed=True, client=client)
            if resp.status_code == 503:
                assert "Retry-After" in resp.headers, resp.headers
                return None
            assert resp.status_code == 200, resp.text
            data = dict(resp.json())
            assert data["accepted"] is True, data
            return data

        return wait_until(send, what=f"accepted heartbeat seq={seq} for {auth_data['authorization_id']}", interval=0.2)

    def older_settle_bytes(
        self,
        auth_data: dict[str, Any],
        *,
        input_tokens: int,
        output_tokens: int,
        request_id: str = "req-plain",
        streamed: bool = True,
    ) -> bytes:
        payload = {
            "authorization_id": auth_data["authorization_id"],
            "actual_input_tokens": input_tokens,
            "actual_output_tokens": output_tokens,
            "request_id": request_id,
            "finish_reason": "stop",
            "status": "success",
            "streamed": streamed,
            "elapsed_seconds": 1.0,
            "route_type": "chat.completions",
            "selected_endpoint": auth_data["endpoint_id"],
        }
        return json.dumps(payload, separators=(",", ":")).encode("utf-8")

    def settle_older_raw(self, raw: bytes) -> Any:
        return self.post_raw("/internal/gateway/settle", raw, signed=False)

    def settle_older_final(
        self,
        auth_data: dict[str, Any],
        *,
        input_tokens: int,
        output_tokens: int,
        streamed: bool = True,
    ) -> dict[str, Any]:
        """Send an older-wire settle with the same bytes on 503 retries until final."""
        raw = self.older_settle_bytes(
            auth_data,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            streamed=streamed,
        )
        return self.settle_older_bytes_final(raw, what=f"older settle for {auth_data['authorization_id']}")

    def settle_older_bytes_final(self, raw: bytes, *, what: str = "older settle") -> dict[str, Any]:
        def send() -> dict[str, Any] | None:
            resp = self.settle_older_raw(raw)
            if resp.status_code == 503:
                assert "Retry-After" in resp.headers, resp.headers
                return None
            assert resp.status_code == 200, resp.text
            return dict(resp.json()["data"])

        return wait_until(send, what=what, interval=0.2)

    def refund_older_final(
        self,
        auth_data: dict[str, Any],
        *,
        streamed: bool = True,
        client: TestClient | None = None,
    ) -> dict[str, Any]:
        """Send an older-wire refund with the same bytes on 503 retries until final."""
        payload = {
            "authorization_id": auth_data["authorization_id"],
            "actual_input_tokens": 0,
            "actual_output_tokens": 0,
            "request_id": "req-refund",
            "finish_reason": "error",
            "status": "error",
            "streamed": streamed,
            "elapsed_seconds": 0.5,
            "route_type": "chat.completions",
            "selected_endpoint": auth_data["endpoint_id"],
            "error_status": 502,
            "error_type": "provider_error",
        }
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")

        def send() -> dict[str, Any] | None:
            resp = self.post_raw("/internal/gateway/refund", raw, signed=False, client=client)
            if resp.status_code == 503:
                assert "Retry-After" in resp.headers, resp.headers
                return None
            assert resp.status_code == 200, resp.text
            return dict(resp.json()["data"])

        return wait_until(send, what=f"older refund for {auth_data['authorization_id']}", interval=0.2)

    def build_async_body(
        self,
        tenant: Tenant,
        auth_data: dict[str, Any],
        nonce: str,
        *,
        input_tokens: int,
        output_tokens: int,
        epoch: int = 1,
        journal_region: str = "us-central1",
    ) -> dict[str, Any]:
        snapshot = billing.BillingSnapshot.model_validate(auth_data["billing_snapshot"])
        raw_usage = billing.RawUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=0,
            cache_creation_tokens=0,
            reasoning_tokens=0,
        )
        observed = billing.Eligibility(route_type="chat.completions", streamed=True)
        evaluated = billing.evaluate(snapshot, auth_data["endpoint_id"], raw_usage, observed)
        auth_id = auth_data["authorization_id"]
        return {
            "billing_snapshot": auth_data["billing_snapshot"],
            "settlement_ticket": auth_data["settlement_ticket"],
            "raw_usage": raw_usage.model_dump(mode="json"),
            "observed": observed.model_dump(mode="json"),
            "terminal": {
                "v": 1,
                "authorization_id": auth_id,
                "generation_id": generation_id_for_authorization(auth_id),
                "workspace_id": tenant.workspace_id,
                "key_id": tenant.api_key.hash,
                "invocation_nonce": nonce,
                "billing_authority": "local",
                "journal_region": journal_region,
                "epoch": epoch,
                "snapshot_version": 1,
                "snapshot_hash": auth_data["billing_snapshot_hash"],
                "route_type": "chat.completions",
                "streamed": True,
                "terminal_kind": "settle",
                "selected_endpoint": auth_data["endpoint_id"],
                "usage": evaluated.usage.model_dump(mode="json"),
                "charge_micro": evaluated.charge_micro,
            },
        }

    def settle_async_raw(
        self,
        raw: bytes,
        *,
        mode: str = "async-v1",
        client: TestClient | None = None,
    ) -> Any:
        return self.post_raw(
            "/internal/gateway/settle",
            raw,
            signed=False,
            extra_headers={"X-TR-Settlement-Mode": mode},
            client=client,
        )

    def settle_async_final(
        self,
        body: dict[str, Any],
        *,
        start_sync: bool = False,
        client: TestClient | None = None,
    ) -> dict[str, Any]:
        """Send an async-v1/sync settle with the exact same bytes until a final
        answer, following the gateway's switch to sync on sync_required or 409
        and retrying 503 with Retry-After."""
        raw = json.dumps(body, separators=(",", ":")).encode("utf-8")
        return self.settle_async_bytes_final(
            raw,
            start_sync=start_sync,
            what=f"async settle for {body['terminal']['authorization_id']}",
            client=client,
        )

    def settle_async_bytes_final(
        self,
        raw: bytes,
        *,
        start_sync: bool = False,
        what: str = "async settle",
        client: TestClient | None = None,
    ) -> dict[str, Any]:
        sync_mode = start_sync

        def send() -> dict[str, Any] | None:
            nonlocal sync_mode
            if not sync_mode:
                resp = self.settle_async_raw(raw, mode="async-v1", client=client)
                if resp.status_code == 503:
                    assert "Retry-After" in resp.headers, resp.headers
                    return None
                if resp.status_code == 409:
                    sync_mode = True
                    return None
                assert resp.status_code == 200, resp.text
                data = resp.json()["data"]
                if data["acceptance"]["status"] == "sync_required":
                    sync_mode = True
                    return None
                assert data["acceptance"]["status"] == "duplicate", data
                view = data["trusted_router_settlement"]
                assert view["settlement_status"] != "pending", data
                return {
                    "settled": True,
                    "finalization_outcome": view["settlement_status"],
                    "cost_microdollars": view["cost_microdollars"],
                }
            resp = self.settle_async_raw(raw, mode="sync", client=client)
            if resp.status_code == 503:
                assert "Retry-After" in resp.headers, resp.headers
                return None
            assert resp.status_code == 200, resp.text
            return dict(resp.json()["data"])

        return wait_until(send, what=what, interval=0.2)

    def get_billing(self, tenant: Tenant, trace_id: str) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {tenant.raw_key}"}

        def fetch() -> dict[str, Any] | None:
            resp = self.client.get(f"/v1/requests/{trace_id}/billing", headers=headers)
            if resp.status_code == 503:
                assert "Retry-After" in resp.headers, resp.headers
                return None
            assert resp.status_code == 200, resp.text
            return dict(resp.json()["data"])

        return wait_until(fetch, what=f"billing read for {trace_id}", interval=0.2)

    def get_settlement_status(self, tenant: Tenant, auth_id: str) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {tenant.raw_key}"}

        def fetch() -> dict[str, Any] | None:
            resp = self.client.get(f"/v1/settlements/{auth_id}.settle", headers=headers)
            if resp.status_code == 503:
                assert "Retry-After" in resp.headers, resp.headers
                return None
            assert resp.status_code == 200, resp.text
            return dict(resp.json()["data"]["trusted_router_settlement"])

        return wait_until(fetch, what=f"settlement status for {auth_id}.settle", interval=0.2)

    def append_pair_to_drain(
        self,
        *,
        workspace_id: str,
        lease_id: str,
        lease_auth_old: str,
        raw_old: bytes,
        lease_auth_async: str,
        raw_async: bytes,
        async_start_sync: bool = False,
    ) -> bool:
        """Send an older and an async settle until both land in tr_lease_drain,
        verifying each interim answer is a retry."""
        async_sync = async_start_sync

        def present_ids() -> set[str]:
            rows = self.read_rows(
                "tr_lease_drain",
                "workspace_id = @w AND lease_id = @l",
                {"w": workspace_id, "l": lease_id},
                {"w": pt.STRING, "l": pt.STRING},
            )
            return {str(r["authorization_id"]) for r in rows}

        def appended() -> bool:
            nonlocal async_sync
            present = present_ids()
            if lease_auth_old not in present:
                resp = self.settle_older_raw(raw_old)
                assert resp.status_code == 503 and "Retry-After" in resp.headers, (resp.status_code, resp.text)
            if lease_auth_async not in present:
                if not async_sync:
                    resp = self.settle_async_raw(raw_async, mode="async-v1")
                    if resp.status_code == 503:
                        assert "Retry-After" in resp.headers, resp.headers
                    elif resp.status_code == 409:
                        async_sync = True
                    else:
                        assert resp.status_code == 200, resp.text
                        assert resp.json()["data"]["acceptance"]["status"] == "sync_required", resp.text
                        async_sync = True
                else:
                    resp = self.settle_async_raw(raw_async, mode="sync")
                    assert resp.status_code == 503 and "Retry-After" in resp.headers, (resp.status_code, resp.text)
            return {lease_auth_old, lease_auth_async}.issubset(present_ids())

        wait_until(appended, what=f"drain log rows on lease {lease_id}", interval=0.2)
        return async_sync

    def read_rows(
        self,
        table: str,
        where_sql: str,
        params: dict[str, Any],
        types: dict[str, Any],
    ) -> list[dict[str, Any]]:
        cache_key = (self.database.name, table)
        columns = _TABLE_COLUMNS.get(cache_key)
        if columns is None:
            with self.database.snapshot() as snap:
                col_rows = list(
                    snap.execute_sql(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = @t ORDER BY ordinal_position",
                        params={"t": table},
                        param_types={"t": pt.STRING},
                    )
                )
            columns = tuple(str(r[0]) for r in col_rows)
            _TABLE_COLUMNS[cache_key] = columns
        sql = f"SELECT {', '.join(columns)} FROM {table} WHERE {where_sql}"  # noqa: S608 - fixed test table names.
        with self.database.snapshot() as snap:
            rows = list(snap.execute_sql(sql, params=params, param_types=types))
        return [dict(zip(columns, row, strict=True)) for row in rows]

    def end_shard(self, generation_id: str) -> int:
        """Where tr_generation_by_end has a generation: one of 16 places, by its id."""
        with self.database.snapshot() as snap:
            [(shard,)] = snap.execute_sql(
                "SELECT MOD(MOD(FARM_FINGERPRINT(@id), 16) + 16, 16)", params={"id": generation_id}, param_types={"id": pt.STRING})
        return int(shard)

@pytest.fixture(params=["spanner-emulator"])
def harness(
    request: pytest.FixtureRequest,
    serve_binary: Path,
    ticket_key_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Harness]:
    _freeze_route(monkeypatch)
    _patch_long_waits(monkeypatch)
    ticket_clock, queue_clock = _patch_clocks(monkeypatch)
    monkeypatch.setattr(fastpath_marks, "held_back", lambda *_args: False)
    with emulator_resources() as (database, instance_id):
        fastpath_nodes = FastpathNodes(serve_binary, database_path=database.name)
        try:
            with emulator_store(instance_id) as store:
                store.request_record_write_mode = "typed"
                store._generation_records_enabled = True
                store.generation_store._generation_records_enabled = True
                store.settle_outbox._async_fence = True
                configure_store(store)
                prev_client = gateway._fastpath_client
                gateway._fastpath_client = None
                built = Harness(
                    database=database,
                    store=store,
                    nodes=fastpath_nodes,
                    ticket_key_path=ticket_key_file,
                    ticket_clock=ticket_clock,
                    queue_clock=queue_clock,
                    monkeypatch=monkeypatch,
                )
                try:
                    yield built
                finally:
                    built.client.close()
                    client = gateway._fastpath_client
                    gateway._fastpath_client = prev_client
                    if client is not None:
                        client.close()
                    configure_store(InMemoryStore())
        finally:
            fastpath_nodes.close()
            _TABLE_COLUMNS.clear()


def _benchmark_id(generation_id: str) -> str:
    return f"bench-{uuid5(NAMESPACE_URL, generation_id).hex}"


def _normalize_row(
    table: str,
    row: dict[str, Any],
    *,
    workspace_id: str,
    key_hash: str,
    auth_id: str,
    reservation_id: str,
    generation_id: str,
    gateway_request_id: str,
    nonce: str,
) -> dict[str, Any]:
    """Normalize ids, timestamps, and expected mark/origin columns for comparison."""
    out = dict(row)
    bench_id = _benchmark_id(generation_id)
    default_req_id = f"req-{uuid5(NAMESPACE_URL, auth_id)}"

    def norm_str(value: Any) -> Any:
        if not isinstance(value, str):
            return value
        if value == auth_id:
            return "<AUTH_ID>"
        if value == workspace_id:
            return "<WORKSPACE_ID>"
        if value == key_hash:
            return "<KEY_HASH>"
        if value == reservation_id:
            return "<RESERVATION_ID>"
        if value == generation_id:
            return "<GENERATION_ID>"
        if value == bench_id:
            return "<BENCH_ID>"
        if value == default_req_id:
            return "<DEFAULT_REQUEST_ID>"
        if value == gateway_request_id:
            return "<GATEWAY_REQUEST_ID>"
        if value == nonce:
            return "<NONCE>"
        return value

    def norm_payload(raw: str | None) -> Any:
        if raw is None:
            return None
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            return parsed
        cleaned: dict[str, Any] = {}
        for k, v in parsed.items():
            if k in {
                "created_at",
                "started_at",
                "heartbeat_at",
                "fastpath_end_of_life",
                "fastpath_envelope",
                "lease_id",
                "heartbeat_hash",
                "tenant_id",
                "key_id",
            }:
                cleaned[k] = "<PRESENT>" if v is not None else None
            elif k == "lease_mark":
                # The marked row carries lease_mark="settle" while the unmarked
                # row omits it; both rows' lease_mark columns are asserted above.
                continue
            elif k == "idempotency_key":
                cleaned[k] = "<IDEMPOTENCY_KEY>" if v is not None else None
            elif k == "idempotency_fingerprint":
                cleaned[k] = "<IDEMPOTENCY_FINGERPRINT>" if v is not None else None
            else:
                cleaned[k] = norm_str(v)
        return cleaned

    for col, val in list(out.items()):
        if col in {"created_at", "terminal_at", "started_at", "heartbeat_at", "expires_at", "commit_ts", "updated_at", "source_updated_at"}:
            out[col] = "<TS>" if val is not None else None
        elif col in {"day_start", "week_start", "month_start"}:
            out[col] = "<WINDOW_START>" if val is not None else None
        elif col in {"lease_id", "fastpath_envelope", "heartbeat_hash"}:
            out[col] = "<PRESENT>" if val is not None else None
        elif col == "idempotency_fingerprint":
            out[col] = "<IDEMPOTENCY_FINGERPRINT>" if val is not None else None
        elif col == "idempotency_scope":
            assert isinstance(val, str) and val.startswith(f"{workspace_id}#{key_hash}#")
            out[col] = "<IDEMPOTENCY_SCOPE>"
        elif col in {"lease_mark", "settle_origins"}:
            out[col] = "<MARK_ONLY>"
        elif col == "shard" and table in {"tr_operational_analytics_outbox", "tr_analytics_outbox", "tr_key_limit"}:
            out[col] = "<SHARD>"
        elif col == "end_shard" and table == "tr_generation":
            # By the generation's own id, which the two rows do not share; held to it where the row is read.
            assert val in range(16), row
            out[col] = "<SHARD>"
        elif col == "open_shard" and table == "tr_reservation":
            # Empty once settled; otherwise one of 16 shards by reservation_id.
            assert val is None if row.get("settled") else val in range(16), row
            out[col] = None if val is None else "<SHARD>"
        elif col == "open_expires_at" and table == "tr_reservation":
            # Empty once settled; otherwise the row's expiry or the latest timestamp.
            assert (val is None) == bool(row.get("settled")), row
            out[col] = "<TS>" if val is not None else None
        elif col == "payload":
            out[col] = norm_payload(val)
        else:
            out[col] = norm_str(val)
    return out


def _collect_settled_rows(
    h: Harness,
    *,
    tenant: Tenant,
    auth_id: str,
    reservation_id: str,
    gateway_request_id: str,
    nonce: str,
) -> dict[str, dict[str, Any]]:
    gen_id = generation_id_for_authorization(auth_id)
    bench_id = _benchmark_id(gen_id)
    (auth_row,) = h.read_rows("tr_gateway_authorization", "authorization_id = @id", {"id": auth_id}, {"id": pt.STRING})
    (res_row,) = h.read_rows("tr_reservation", "reservation_id = @id", {"id": reservation_id}, {"id": pt.STRING})
    (gen_row,) = h.read_rows("tr_generation", "generation_id = @id", {"id": gen_id}, {"id": pt.STRING})
    (act_row,) = h.read_rows(
        "tr_operational_analytics_outbox",
        "event_id = @id AND event_kind = 'activity'",
        {"id": gen_id},
        {"id": pt.STRING},
    )
    (bench_row,) = h.read_rows(
        "tr_analytics_outbox",
        "event_id = @id",
        {"id": bench_id},
        {"id": pt.STRING},
    )
    key_rows = h.read_rows("tr_key_limit", "key_hash = @k", {"k": tenant.api_key.hash}, {"k": pt.STRING})
    used_shards = [r for r in key_rows if r["usage"] > 0]
    assert len(used_shards) == 1, f"expected usage on one shard, got {used_shards}"
    raw_map = {
        "tr_gateway_authorization": auth_row,
        "tr_reservation": res_row,
        "tr_generation": gen_row,
        "tr_operational_analytics_outbox": act_row,
        "tr_analytics_outbox": bench_row,
        "tr_key_limit": used_shards[0],
    }
    return {
        table: _normalize_row(
            table,
            row,
            workspace_id=tenant.workspace_id,
            key_hash=tenant.api_key.hash,
            auth_id=auth_id,
            reservation_id=reservation_id,
            generation_id=gen_id,
            gateway_request_id=gateway_request_id,
            nonce=nonce,
        )
        for table, row in raw_map.items()
    }


def _find_winner(books: dict[str, Any], lease_auth_id: str) -> dict[str, Any] | None:
    for lease in books["leases"]:
        for winner in lease["winners"]:
            if winner["authorization_id"] == lease_auth_id:
                return winner
    return None


def _wait_auditor_wrote(
    h: Harness,
    auth_id: str,
    lease_auth_id: str,
    *,
    what: str,
    detail: Callable[[], str] | None = None,
) -> tuple[Any, dict[str, Any]]:
    def done() -> Any:
        row = h.store.get_gateway_authorization(auth_id)
        if row is None or not row.settled:
            return None
        books = h.nodes.leases(h.marked.workspace_id)
        winner = _find_winner(books, lease_auth_id)
        if winner is None or not winner["work_done"]:
            return None
        return row, books

    return wait_until(done, what=what, detail=detail)


def _wait_lease_closed_and_written(
    h: Harness,
    lease_id: str,
    auth_ids: tuple[str, ...],
    *,
    what: str,
) -> dict[str, Any]:
    def done() -> dict[str, Any] | None:
        for aid in auth_ids:
            row = h.store.get_gateway_authorization(aid)
            if row is None or not row.settled:
                return None
        books = h.nodes.leases(h.marked.workspace_id)
        lease = next((item for item in books["leases"] if item["lease_id"] == lease_id), None)
        if lease is None or lease["state"] != "closed" or lease["pending_packs"] != 0:
            if lease is not None and lease["state"] == "draining" and lease["open_holds"] == 0:
                h.nodes.advance(CLOSE_SKEW_ADVANCE_SECONDS)
            return None
        return books

    return wait_until(done, what=what, interval=0.25)


def _open_marked_stream_pair(
    h: Harness,
) -> tuple[dict[str, Any], str, dict[str, Any], str, str, str, str, str, str]:
    """Authorize one older-wire and one async-v1 marked stream on the same
    lease and send two heartbeats on each."""
    started_ms = int(time.time() * 1000)
    auth_old, trace_old, _ = h.authorize(h.marked, stream=True, async_v1=False)
    auth_async, trace_async, nonce_async = h.authorize(h.marked, stream=True, async_v1=True)
    row_old = h.store.get_gateway_authorization(auth_old["authorization_id"])
    row_async = h.store.get_gateway_authorization(auth_async["authorization_id"])
    assert row_old is not None and row_old.lease_mark == "settle" and row_old.fastpath_envelope is not None
    assert row_async is not None and row_async.lease_mark == "settle" and row_async.fastpath_envelope is not None
    env_old = h.nodes.open_envelope(row_old.fastpath_envelope)
    env_async = h.nodes.open_envelope(row_async.fastpath_envelope)
    assert env_old["l"] == env_async["l"] and env_old["o"] == env_async["o"]
    for auth in (auth_old, auth_async):
        for seq, out_tok in ((1, 10), (2, 25)):
            h.heartbeat(
                auth, seq=seq, input_tokens=60, output_tokens=out_tok, started_at_ms=started_ms, elapsed_ms=seq * 100,
            )
    return auth_old, trace_old, auth_async, trace_async, nonce_async, env_old["l"], env_old["o"], env_old["a"], env_async["a"]


def _assert_workspace_whole(
    h: Harness,
    workspace_id: str,
    *,
    expected_booked: int,
    require_closed: bool = False,
) -> dict[str, Any]:
    """Assert that every lease's books are whole and every authorization row is settled."""
    books = h.nodes.leases(workspace_id)
    assert books["identity_problems"] == [], books["identity_problems"]
    assert books["winner_problems"] == [], books["winner_problems"]
    assert books["booked_usage_problems"] == [], books["booked_usage_problems"]
    assert books["booked"] == expected_booked, books
    assert books["sums"]["consumed"] == expected_booked, books
    assert books["sums"]["fault_usage"] == 0, books
    if require_closed:
        assert books["status"]["open"] == 0 and books["status"]["draining"] == 0, books
        for lease in books["leases"]:
            assert lease["state"] == "closed", lease
            assert lease["open_holds"] == 0 and lease["pending_packs"] == 0, lease
    else:
        for lease in books["leases"]:
            assert lease["state"] in {"open", "closed"}, lease
    rows = h.read_rows(
        "tr_gateway_authorization",
        "workspace_id = @w",
        {"w": workspace_id},
        {"w": pt.STRING},
    )
    assert rows, f"expected authorization rows for workspace {workspace_id}"
    for row in rows:
        assert row["settled"], f"unexpected open authorization {row['authorization_id']}: {row}"
        assert row["finalization_outcome"] in {"settled", "refunded", "reaped_snapshot"}, row
    return books


def _terminal_payload_hash(body: dict[str, Any]) -> str:
    """Compute the canonical SHA-256 hash of an async-v1 terminal envelope."""
    return billing.canonical_hash(billing.parse_envelope(json.dumps(body["terminal"])))


def _settle_async_v1_expect_duplicate(
    h: Harness,
    raw: bytes,
    *,
    auth_id: str,
    expected_hash: str,
    expected_charge: int,
    what: str,
) -> dict[str, Any]:
    """Send a marked async-v1 settle and require a direct 200 duplicate
    acceptance carrying the canonical terminal hash and settled status."""
    def send() -> dict[str, Any] | None:
        resp = h.settle_async_raw(raw, mode="async-v1")
        if resp.status_code == 503:
            assert "Retry-After" in resp.headers, resp.headers
            return None
        assert resp.status_code == 200, f"{what}: status={resp.status_code} body={resp.text}"
        data = dict(resp.json()["data"])
        acceptance = data["acceptance"]
        assert acceptance["status"] == "duplicate", data
        assert acceptance["payload_hash"] == expected_hash, data
        assert acceptance["settlement_status"] == "settled", data
        view = data["trusted_router_settlement"]
        assert view["v"] == 1, data
        assert view["settlement_id"] == f"{auth_id}.settle", data
        assert view["settlement_status"] == "settled", data
        assert int(view["cost_microdollars"]) == expected_charge, data
        assert view["poll_after_ms"] is None, data
        return data

    return wait_until(send, what=what, interval=0.2)


def _assert_settled_winner_response(
    data: dict[str, Any],
    *,
    auth_id: str,
    expected_charge: int,
    expected_input_tokens: int,
    expected_output_tokens: int,
    already_settled: bool,
) -> None:
    """Assert that a plain settle or replay answer carries the winning charge,
    generation, and token counts."""
    assert data["authorization_id"] == auth_id, data
    assert data["settled"] is True, data
    assert data["finalization_outcome"] == "settled", data
    assert int(data["cost_microdollars"]) == expected_charge, data
    assert data["generation_id"] == generation_id_for_authorization(auth_id), data
    assert data["model"] == MODEL, data
    assert int(data["input_tokens"]) == expected_input_tokens, data
    assert int(data["output_tokens"]) == expected_output_tokens, data
    assert int(data["reasoning_tokens"]) == 0, data
    assert int(data["cache_read_input_tokens"]) == 0, data
    if already_settled:
        assert data["already_settled"] is True, data
        assert data["disposition"] == "already_finalized", data
    else:
        assert data["disposition"] == "finalized", data


def _window_floor_choices(before: dt.datetime, after: dt.datetime) -> dict[str, set[dt.datetime]]:
    """Return the valid UTC window starts spanned between before and after."""
    from trusted_router.spend_windows import WINDOWS, window_floors

    lo = window_floors(before)
    hi = window_floors(after)
    return {window: {lo[window], hi[window]} for window in WINDOWS}


def _clear_warmup_key_window_starts(h: Harness, key_hash: str) -> None:
    """Clear window starts left by authorize's warmup refund so the settle under
    test must write day_start, week_start, and month_start itself."""
    def reset(tx: Any) -> None:
        updated = tx.execute_update(
            "UPDATE tr_key_limit "
            "SET day_start = NULL, week_start = NULL, month_start = NULL "
            "WHERE key_hash = @k AND usage = 0",
            params={"k": key_hash},
            param_types={"k": pt.STRING},
        )
        assert updated >= 1, f"expected unused tr_key_limit rows for {key_hash}"

    h.database.run_in_transaction(reset)


def _assert_key_limit_window_usage(
    h: Harness,
    *,
    key_hash: str,
    expected_charge: int,
    valid_floors: dict[str, set[dt.datetime]],
) -> dict[str, Any]:
    """Validate tr_key_limit totals and booking window starts before normalization."""
    from trusted_router.spend_windows import window_floors

    key_rows = h.read_rows("tr_key_limit", "key_hash = @k", {"k": key_hash}, {"k": pt.STRING})
    assert sum(int(r["usage"] or 0) for r in key_rows) == expected_charge, key_rows
    assert sum(int(r["day_usage"] or 0) for r in key_rows) == expected_charge, key_rows
    assert sum(int(r["week_usage"] or 0) for r in key_rows) == expected_charge, key_rows
    assert sum(int(r["month_usage"] or 0) for r in key_rows) == expected_charge, key_rows
    used_shards = [r for r in key_rows if int(r["usage"] or 0) > 0]
    assert len(used_shards) == 1, f"expected usage on one shard, got {used_shards}"
    used = used_shards[0]
    assert int(used["usage"]) == expected_charge, used
    assert int(used["day_usage"]) == expected_charge, used
    assert int(used["week_usage"]) == expected_charge, used
    assert int(used["month_usage"]) == expected_charge, used
    for col, window in (("day_start", "daily"), ("week_start", "weekly"), ("month_start", "monthly")):
        start = used[col]
        assert start is not None, f"expected non-null {col} on {used}"
        assert start in valid_floors[window], f"{col}={start!r} outside expected {valid_floors[window]!r}"
    coherent = window_floors(used["day_start"])
    assert used["week_start"] == coherent["weekly"], used
    assert used["month_start"] == coherent["monthly"], used
    return used


def _collect_and_validate_settled_rows(
    h: Harness,
    *,
    tenant: Tenant,
    auth_id: str,
    reservation_id: str,
    gateway_request_id: str,
    nonce: str,
    expected_charge: int,
    expected_lease_id: str,
    expected_envelope: str,
    expected_lease_mark: str | None,
    expected_settle_origins: list[str] | None,
    valid_floors: dict[str, set[dt.datetime]],
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Validate raw identities, booking windows, and wire origins across the six
    settled tables before normalizing them for the differential."""
    from trusted_router.storage_gcp_analytics_outbox import analytics_outbox_shard
    from trusted_router.storage_operational_analytics import (
        analytics_surrogate,
        operational_analytics_shard,
    )

    gen_id = generation_id_for_authorization(auth_id)
    bench_id = _benchmark_id(gen_id)
    (auth_row,) = h.read_rows("tr_gateway_authorization", "authorization_id = @id", {"id": auth_id}, {"id": pt.STRING})
    (res_row,) = h.read_rows("tr_reservation", "reservation_id = @id", {"id": reservation_id}, {"id": pt.STRING})
    (gen_row,) = h.read_rows("tr_generation", "generation_id = @id", {"id": gen_id}, {"id": pt.STRING})
    (act_row,) = h.read_rows(
        "tr_operational_analytics_outbox",
        "event_id = @id AND event_kind = 'activity'",
        {"id": gen_id},
        {"id": pt.STRING},
    )
    (bench_row,) = h.read_rows(
        "tr_analytics_outbox",
        "event_id = @id",
        {"id": bench_id},
        {"id": pt.STRING},
    )
    used_key_row = _assert_key_limit_window_usage(
        h,
        key_hash=tenant.api_key.hash,
        expected_charge=expected_charge,
        valid_floors=valid_floors,
    )

    assert auth_row["workspace_id"] == tenant.workspace_id, auth_row
    assert auth_row["key_hash"] == tenant.api_key.hash, auth_row
    assert auth_row["lease_id"] == expected_lease_id, auth_row
    assert auth_row["lease_mark"] == expected_lease_mark, auth_row
    assert auth_row["settle_origins"] == expected_settle_origins, auth_row
    auth_payload = json.loads(auth_row["payload"])
    assert auth_payload["id"] == auth_id, auth_payload
    assert auth_payload["workspace_id"] == tenant.workspace_id, auth_payload
    assert auth_payload["key_hash"] == tenant.api_key.hash, auth_payload
    assert auth_payload["fastpath_envelope"] == expected_envelope, auth_payload
    if expected_lease_mark is not None:
        assert auth_payload.get("lease_mark") == expected_lease_mark, auth_payload
    else:
        assert "lease_mark" not in auth_payload, auth_payload

    assert act_row["shard"] == operational_analytics_shard(f"activity:{gen_id}"), act_row
    act_payload = json.loads(act_row["payload"])
    assert act_payload["tenant_id"] == analytics_surrogate("workspace", tenant.workspace_id), act_payload
    assert act_payload["key_id"] == analytics_surrogate("api-key", tenant.api_key.hash), act_payload
    assert act_payload["workspace_id"] == tenant.workspace_id, act_payload
    assert act_payload["generation_id"] == gen_id, act_payload

    assert bench_row["shard"] == analytics_outbox_shard(bench_id), bench_row
    bench_payload = json.loads(bench_row["payload"])
    assert bench_payload["workspace_id"] == tenant.workspace_id, bench_payload
    assert bench_payload["id"] == bench_id, bench_payload

    assert res_row["open_shard"] is None, res_row
    assert res_row["open_expires_at"] is None, res_row

    assert gen_row["workspace_id"] == tenant.workspace_id, gen_row
    assert gen_row["key_hash"] == tenant.api_key.hash, gen_row
    assert gen_row["end_shard"] == h.end_shard(gen_id), gen_row
    gen_payload = json.loads(gen_row["payload"])
    assert gen_payload["workspace_id"] == tenant.workspace_id, gen_payload
    assert gen_payload["key_hash"] == tenant.api_key.hash, gen_payload

    raw_map = {
        "tr_gateway_authorization": auth_row,
        "tr_reservation": res_row,
        "tr_generation": gen_row,
        "tr_operational_analytics_outbox": act_row,
        "tr_analytics_outbox": bench_row,
        "tr_key_limit": used_key_row,
    }
    normalized = {
        table: _normalize_row(
            table,
            row,
            workspace_id=tenant.workspace_id,
            key_hash=tenant.api_key.hash,
            auth_id=auth_id,
            reservation_id=reservation_id,
            generation_id=gen_id,
            gateway_request_id=gateway_request_id,
            nonce=nonce,
        )
        for table, row in raw_map.items()
    }
    return normalized, used_key_row


@pytest.mark.parametrize("wire", ["older", "async-v1"])
def test_marked_stream_matches_python_rows_and_followups(harness: Harness, wire: str) -> None:
    """A marked stream settles through the lease and the Go auditor writes the
    same rows column-for-column as Python writes for an unmarked stream."""
    started_ms = int(time.time() * 1000)

    # 1. Marked workspace: authorize, two heartbeats, settle.
    auth_m, trace_m, nonce_m = harness.authorize(harness.marked, stream=True, async_v1=(wire == "async-v1"))
    auth_id_m = auth_m["authorization_id"]
    open_m = harness.store.get_gateway_authorization(auth_id_m)
    assert open_m is not None
    assert open_m.lease_mark == "settle"
    assert open_m.lease_id is not None
    assert open_m.fastpath_envelope is not None
    env_m = harness.nodes.open_envelope(open_m.fastpath_envelope)
    assert env_m["w"] == harness.marked.workspace_id and env_m["l"] == open_m.lease_id
    _clear_warmup_key_window_starts(harness, harness.marked.api_key.hash)

    for seq, out_tok in ((1, 10), (2, 25)):
        harness.heartbeat(
            auth_m,
            seq=seq,
            input_tokens=60,
            output_tokens=out_tok,
            started_at_ms=started_ms,
            elapsed_ms=seq * 100,
        )

    before_marked_settle = dt.datetime.now(dt.UTC)
    if wire == "older":
        settle_data = harness.settle_older_final(auth_m, input_tokens=90, output_tokens=40)
        charge = int(settle_data["cost_microdollars"])
        assert charge > 0
        _assert_settled_winner_response(
            settle_data,
            auth_id=auth_id_m,
            expected_charge=charge,
            expected_input_tokens=90,
            expected_output_tokens=40,
            already_settled=False,
        )
    else:
        async_body_m = harness.build_async_body(
            harness.marked, auth_m, nonce_m, input_tokens=90, output_tokens=40,
        )
        charge = int(async_body_m["terminal"]["charge_micro"])
        assert charge > 0
        raw_m = json.dumps(async_body_m, separators=(",", ":")).encode("utf-8")
        _settle_async_v1_expect_duplicate(
            harness,
            raw_m,
            auth_id=auth_id_m,
            expected_hash=_terminal_payload_hash(async_body_m),
            expected_charge=charge,
            what=f"marked async-v1 settle for {auth_id_m}",
        )
        # Marked async-v1 settles write no settle_outbox intent.
        assert not harness.read_rows("tr_settle_outbox", "authorization_id = @id", {"id": auth_id_m}, {"id": pt.STRING})

    settled_m, books_m = _wait_auditor_wrote(
        harness,
        auth_id_m,
        env_m["a"],
        what=f"auditor to write marked {wire} settle",
        detail=lambda: (
            f"row={harness.store.get_gateway_authorization(auth_id_m)!r}, "
            f"books={harness.nodes.leases(harness.marked.workspace_id)!r}, "
            f"quarantine={harness.read_rows('tr_lease_quarantine', 'authorization_id = @id', {'id': env_m['a']}, {'id': pt.STRING})!r}, "
            f"staged={harness.read_rows('tr_lease_staged', 'authorization_id = @id', {'id': env_m['a']}, {'id': pt.STRING})!r}, "
            f"alerts={harness.nodes.alerts()!r}"
        ),
    )
    after_marked_settle = dt.datetime.now(dt.UTC)
    marked_floors = _window_floor_choices(before_marked_settle, after_marked_settle)

    assert settled_m.finalization_outcome == "settled"
    assert settled_m.finalized_cost_microdollars == charge
    assert settled_m.credit_reservation_id is not None

    (res_m,) = harness.read_rows(
        "tr_reservation",
        "reservation_id = @id",
        {"id": settled_m.credit_reservation_id},
        {"id": pt.STRING},
    )
    assert res_m["settled"] is True and res_m["actual_micro"] == 0 and res_m["terminal_at"] is not None

    gen_id_m = generation_id_for_authorization(auth_id_m)
    gen_rows_m = harness.read_rows("tr_generation", "generation_id = @id", {"id": gen_id_m}, {"id": pt.STRING})
    assert len(gen_rows_m) == 1
    assert json.loads(gen_rows_m[0]["payload"])["total_cost_microdollars"] == charge

    auditor_rows, marked_key_row = _collect_and_validate_settled_rows(
        harness,
        tenant=harness.marked,
        auth_id=auth_id_m,
        reservation_id=settled_m.credit_reservation_id,
        gateway_request_id=trace_m,
        nonce=nonce_m,
        expected_charge=charge,
        expected_lease_id=env_m["l"],
        expected_envelope=open_m.fastpath_envelope,
        expected_lease_mark="settle",
        expected_settle_origins=["older" if wire == "older" else "async_v1"],
        valid_floors=marked_floors,
    )

    assert books_m["booked"] == charge
    assert books_m["sums"]["consumed"] == charge
    assert books_m["identity_problems"] == []
    assert books_m["winner_problems"] == []
    assert books_m["booked_usage_problems"] == []

    settlement_view = harness.get_settlement_status(harness.marked, auth_id_m)
    assert settlement_view["settlement_status"] == "settled"
    assert settlement_view["cost_microdollars"] == charge
    assert settlement_view["terminal_at"] is not None

    billing_data = harness.get_billing(harness.marked, trace_m)
    assert billing_data["billing_status"] == "settled"
    assert billing_data["cost_microdollars"] == charge
    assert billing_data["finalization_outcome"] == "settled"
    assert billing_data["generation_id"] == gen_id_m

    due_followups = harness.read_rows(
        "tr_settle_followup",
        "workspace_id = @w AND due_at IS NOT NULL",
        {"w": harness.marked.workspace_id},
        {"w": pt.STRING},
    )
    assert len(due_followups) == 4, due_followups
    by_window = {r["spend_window"]: r for r in due_followups}
    assert set(by_window) == {"", "daily", "weekly", "monthly"}, due_followups

    ws_followup = by_window[""]
    assert ws_followup["key_hash"] == "", ws_followup
    assert ws_followup["window_start"] == dt.datetime(1970, 1, 1, tzinfo=dt.UTC), ws_followup
    assert ws_followup["generation"] == 1, ws_followup
    assert ws_followup["refill_generation"] == 1, ws_followup
    assert ws_followup["model"] == MODEL, ws_followup
    assert ws_followup["provider"] == "anthropic", ws_followup
    assert ws_followup["called_at"] == gen_rows_m[0]["created_at"], ws_followup
    assert ws_followup["total"] is None, ws_followup
    assert ws_followup["alerted"] is False, ws_followup

    for window, start_col in (("daily", "day_start"), ("weekly", "week_start"), ("monthly", "month_start")):
        row = by_window[window]
        assert row["key_hash"] == harness.marked.api_key.hash, row
        assert row["window_start"] == marked_key_row[start_col], row
        assert row["window_start"] in marked_floors[window], row
        assert row["generation"] == 1, row
        assert row["total"] == charge, row
        assert row["refill_generation"] is None, row
        assert row["alerted"] is False, row

    refill_calls: list[tuple[str, str]] = []

    def fake_refill(workspace_id: str, *, settings: Any, idempotency_key: str) -> AutoRefillOutcome:
        del settings
        refill_calls.append((workspace_id, idempotency_key))
        return AutoRefillOutcome(fired=False, reason="disabled")

    harness.monkeypatch.setattr(settle_followup_drain, "maybe_charge_after_settle", fake_refill)
    harness.monkeypatch.setattr(
        budget_alerts,
        "get_email_service",
        lambda _settings: MagicMock(send=lambda *_a, **_kw: True, can_receive_product_email=lambda _to: True),
    )
    # By when any worker's turn for each has come.
    followup_now = max(dt.datetime.now(dt.UTC), *(r["due_at"] for r in due_followups)) + dt.timedelta(
        seconds=TURN_SECONDS)
    followup_queue = settle_followups()
    followup_queue.clock = lambda: followup_now
    ended = drain_settle_followups(harness.settings, queue=followup_queue)
    assert ended == {"finished": 4}, ended
    expected_refill_key = f"auto-refill-followup:{harness.marked.workspace_id}:1"
    assert refill_calls == [(harness.marked.workspace_id, expected_refill_key)], refill_calls
    assert not harness.read_rows(
        "tr_settle_followup",
        "workspace_id = @w AND due_at IS NOT NULL",
        {"w": harness.marked.workspace_id},
        {"w": pt.STRING},
    )

    # 2. Unmarked workspace: run the exact same stream so Python writes the rows.
    started_u_ms = int(time.time() * 1000)
    auth_u, trace_u, nonce_u = harness.authorize(harness.unmarked, stream=True, async_v1=(wire == "async-v1"))
    auth_id_u = auth_u["authorization_id"]
    open_u = harness.store.get_gateway_authorization(auth_id_u)
    assert open_u is not None and open_u.lease_mark is None and open_u.fastpath_envelope is not None
    env_u = harness.nodes.open_envelope(open_u.fastpath_envelope)
    _clear_warmup_key_window_starts(harness, harness.unmarked.api_key.hash)

    for seq, out_tok in ((1, 10), (2, 25)):
        harness.heartbeat(
            auth_u,
            seq=seq,
            input_tokens=60,
            output_tokens=out_tok,
            started_at_ms=started_u_ms,
            elapsed_ms=seq * 100,
        )

    before_unmarked_settle = dt.datetime.now(dt.UTC)
    if wire == "older":
        harness.settle_older_final(auth_u, input_tokens=90, output_tokens=40)
    else:
        async_body_u = harness.build_async_body(
            harness.unmarked, auth_u, nonce_u, input_tokens=90, output_tokens=40,
        )
        harness.settle_async_final(async_body_u, start_sync=True)
    after_unmarked_settle = dt.datetime.now(dt.UTC)
    unmarked_floors = _window_floor_choices(before_unmarked_settle, after_unmarked_settle)

    settled_u = harness.store.get_gateway_authorization(auth_id_u)
    assert settled_u is not None and settled_u.settled and settled_u.credit_reservation_id is not None

    # 3. Column-by-column comparison across all six tables.
    python_rows, _ = _collect_and_validate_settled_rows(
        harness,
        tenant=harness.unmarked,
        auth_id=auth_id_u,
        reservation_id=settled_u.credit_reservation_id,
        gateway_request_id=trace_u,
        nonce=nonce_u,
        expected_charge=charge,
        expected_lease_id=env_u["l"],
        expected_envelope=open_u.fastpath_envelope,
        expected_lease_mark=None,
        expected_settle_origins=None,
        valid_floors=unmarked_floors,
    )
    diffs = [
        (table, auditor_rows[table], python_rows[table])
        for table in auditor_rows
        if auditor_rows[table] != python_rows[table]
    ]
    assert not diffs, "\n\n".join(
        f"table {table} ({wire}) differs between Go auditor and Python:\n"
        f"auditor={a!r}\npython ={p!r}"
        for table, a, p in diffs
    )


def test_non_stream_request_is_unmarked_and_written_by_python(harness: Harness) -> None:
    """A non-stream request in a marked workspace is not marked and Python writes it."""
    auth, trace_id, _nonce = harness.authorize(harness.marked, stream=False)
    auth_id = auth["authorization_id"]
    open_row = harness.store.get_gateway_authorization(auth_id)
    assert open_row is not None and open_row.fastpath_envelope is not None and open_row.lease_mark is None
    assert open_row.credit_reservation_id is not None
    lease_auth_id = harness.nodes.open_envelope(open_row.fastpath_envelope)["a"]
    _clear_warmup_key_window_starts(harness, harness.marked.api_key.hash)

    before_settle = dt.datetime.now(dt.UTC)
    settle_data = harness.settle_older_final(auth, input_tokens=90, output_tokens=40, streamed=False)
    after_settle = dt.datetime.now(dt.UTC)
    charge = int(settle_data["cost_microdollars"])
    assert charge > 0
    _assert_settled_winner_response(
        settle_data,
        auth_id=auth_id,
        expected_charge=charge,
        expected_input_tokens=90,
        expected_output_tokens=40,
        already_settled=True,
    )

    # Written synchronously by Python, before any auditor pending work.
    settled = harness.store.get_gateway_authorization(auth_id)
    assert settled is not None and settled.settled
    assert settled.finalization_outcome == "settled"
    assert settled.finalized_cost_microdollars == charge
    assert settled.lease_mark is None
    assert settled.credit_reservation_id == open_row.credit_reservation_id
    (auth_row,) = harness.read_rows(
        "tr_gateway_authorization", "authorization_id = @id", {"id": auth_id}, {"id": pt.STRING},
    )
    assert auth_row["settle_origins"] is None, auth_row

    (res_row,) = harness.read_rows(
        "tr_reservation", "reservation_id = @id", {"id": settled.credit_reservation_id}, {"id": pt.STRING},
    )
    assert res_row["settled"] is True, res_row
    assert res_row["actual_micro"] == 0, res_row
    assert res_row["settled_usage_type"] == "Credits", res_row
    assert res_row["terminal_at"] is not None, res_row

    _assert_key_limit_window_usage(
        harness,
        key_hash=harness.marked.api_key.hash,
        expected_charge=charge,
        valid_floors=_window_floor_choices(before_settle, after_settle),
    )

    (intent_row,) = harness.read_rows(
        "tr_settle_outbox", "authorization_id = @id", {"id": auth_id}, {"id": pt.STRING},
    )
    assert intent_row["intent_kind"] == "settle", intent_row
    assert intent_row["status"] == "done", intent_row
    assert intent_row["actual_cost_micro"] == charge, intent_row
    assert intent_row["terminal_at"] is not None, intent_row

    gen_id = generation_id_for_authorization(auth_id)
    (gen_row,) = harness.read_rows("tr_generation", "generation_id = @id", {"id": gen_id}, {"id": pt.STRING})
    gen_payload = json.loads(gen_row["payload"])
    assert gen_payload["total_cost_microdollars"] == charge
    assert gen_payload["tokens_prompt"] == 90 and gen_payload["tokens_completion"] == 40

    def booked_and_done() -> dict[str, Any] | None:
        b = harness.nodes.leases(harness.marked.workspace_id)
        w = _find_winner(b, lease_auth_id)
        if b["booked"] != charge or w is None or not w["work_done"]:
            return None
        return b

    books = wait_until(booked_and_done, what="lease books for non-stream settle")
    matching = [w for lease in books["leases"] for w in lease["winners"] if w["authorization_id"] == lease_auth_id]
    assert len(matching) == 1 and matching[0]["kind"] == "settle" and matching[0]["charge"] == charge
    assert books["identity_problems"] == []
    assert books["winner_problems"] == []
    assert books["booked_usage_problems"] == []
    assert not harness.read_rows(
        "tr_settle_followup", "workspace_id = @w", {"w": harness.marked.workspace_id}, {"w": pt.STRING},
    )

    billing_data = harness.get_billing(harness.marked, trace_id)
    assert billing_data["billing_status"] == "settled"
    assert billing_data["cost_microdollars"] == charge


def test_marked_stream_refund_before_first_heartbeat(harness: Harness) -> None:
    """A marked stream refunded before any heartbeat settles as refunded with zero cost."""
    auth, trace_id, _nonce = harness.authorize(harness.marked, stream=True)
    auth_id = auth["authorization_id"]
    open_row = harness.store.get_gateway_authorization(auth_id)
    assert open_row is not None and open_row.lease_mark == "settle" and open_row.fastpath_envelope is not None
    assert open_row.credit_reservation_id is not None
    lease_auth_id = harness.nodes.open_envelope(open_row.fastpath_envelope)["a"]

    refund_data = harness.refund_older_final(auth, streamed=True)
    assert refund_data["authorization_id"] == auth_id, refund_data
    assert refund_data["settled"] is False, refund_data
    assert refund_data["already_settled"] is True, refund_data
    assert refund_data["disposition"] == "already_finalized", refund_data
    assert refund_data["finalization_outcome"] == "refunded", refund_data
    assert int(refund_data["cost_microdollars"]) == 0, refund_data
    assert "generation_id" not in refund_data, refund_data

    row = harness.store.get_gateway_authorization(auth_id)
    assert row is not None and row.settled
    assert row.finalization_outcome == "refunded"
    assert row.finalized_cost_microdollars == 0
    assert row.finalized_generation_id is None
    assert row.zero_reap_at is None
    assert row.credit_reservation_id == open_row.credit_reservation_id

    (res_row,) = harness.read_rows(
        "tr_reservation", "reservation_id = @id", {"id": row.credit_reservation_id}, {"id": pt.STRING},
    )
    assert res_row["settled"] is True, res_row
    assert res_row["actual_micro"] == 0, res_row
    assert res_row["settled_usage_type"] == "Credits", res_row
    assert res_row["terminal_at"] is not None, res_row

    (intent_row,) = harness.read_rows(
        "tr_settle_outbox", "authorization_id = @id", {"id": auth_id}, {"id": pt.STRING},
    )
    assert intent_row["intent_kind"] == "refund", intent_row
    assert intent_row["status"] == "done", intent_row
    assert intent_row["actual_cost_micro"] == 0, intent_row
    assert intent_row["terminal_at"] is not None, intent_row

    key_rows = harness.read_rows(
        "tr_key_limit", "key_hash = @k", {"k": harness.marked.api_key.hash}, {"k": pt.STRING},
    )
    assert sum(int(r["usage"] or 0) for r in key_rows) == 0, key_rows
    assert sum(int(r["day_usage"] or 0) for r in key_rows) == 0, key_rows
    assert sum(int(r["week_usage"] or 0) for r in key_rows) == 0, key_rows
    assert sum(int(r["month_usage"] or 0) for r in key_rows) == 0, key_rows

    assert not harness.read_rows(
        "tr_generation",
        "generation_id = @id",
        {"id": generation_id_for_authorization(auth_id)},
        {"id": pt.STRING},
    )

    _, books = _wait_auditor_wrote(harness, auth_id, lease_auth_id, what="auditor winner pack after refund")
    matching = [w for lease in books["leases"] for w in lease["winners"] if w["authorization_id"] == lease_auth_id]
    assert len(matching) == 1, matching
    assert matching[0]["kind"] == "refund", matching[0]
    assert matching[0]["charge"] == 0, matching[0]
    assert matching[0]["work_done"] is True, matching[0]
    assert books["booked"] == 0 and books["sums"]["consumed"] == 0
    assert books["identity_problems"] == []
    assert books["winner_problems"] == []
    assert books["booked_usage_problems"] == []
    assert not harness.read_rows(
        "tr_settle_followup", "workspace_id = @w", {"w": harness.marked.workspace_id}, {"w": pt.STRING},
    )

    billing_data = harness.get_billing(harness.marked, trace_id)
    assert billing_data["billing_status"] == "refunded"
    assert billing_data["cost_microdollars"] == 0
    assert billing_data["generation_id"] is None


@pytest.mark.parametrize("wire", ["older", "async-v1"])
def test_duplicate_and_competing_settle_keeps_first_winner(harness: Harness, wire: str) -> None:
    """A settle sent twice and sent again with another body answers with the
    stored winner and books one charge, on both wires."""
    started_ms = int(time.time() * 1000)
    auth, trace_id, nonce = harness.authorize(harness.marked, stream=True, async_v1=(wire == "async-v1"))
    auth_id = auth["authorization_id"]
    open_row = harness.store.get_gateway_authorization(auth_id)
    assert open_row is not None and open_row.lease_mark == "settle" and open_row.fastpath_envelope is not None
    lease_auth_id = harness.nodes.open_envelope(open_row.fastpath_envelope)["a"]

    for seq, out_tok in ((1, 10), (2, 25)):
        harness.heartbeat(
            auth, seq=seq, input_tokens=60, output_tokens=out_tok, started_at_ms=started_ms, elapsed_ms=seq * 100,
        )

    # Hold back auditor projection so the lease has decided while the row stays open.
    auditor_stopped = False
    harness.nodes.stop_auditor()
    auditor_stopped = True
    try:
        if wire == "older":
            raw_win = harness.older_settle_bytes(auth, input_tokens=90, output_tokens=40)
            raw_other = harness.older_settle_bytes(auth, input_tokens=180, output_tokens=75, request_id="req-other")
            first = harness.settle_older_bytes_final(raw_win, what="first older settle")
            charge = int(first["cost_microdollars"])
            assert charge > 0
            _assert_settled_winner_response(
                first,
                auth_id=auth_id,
                expected_charge=charge,
                expected_input_tokens=90,
                expected_output_tokens=40,
                already_settled=False,
            )

            still_open = harness.store.get_gateway_authorization(auth_id)
            assert still_open is not None and not still_open.settled

            # Same bytes sent again while the row is still open.
            second = harness.settle_older_bytes_final(raw_win, what="duplicate older settle while open")
            _assert_settled_winner_response(
                second,
                auth_id=auth_id,
                expected_charge=charge,
                expected_input_tokens=90,
                expected_output_tokens=40,
                already_settled=False,
            )

            # Competing body delivered while the lease has decided and the row is still open.
            competing_open = harness.settle_older_raw(raw_other)
            assert competing_open.status_code == 503, (competing_open.status_code, competing_open.text)
            assert "Retry-After" in competing_open.headers, competing_open.headers
        else:
            body_win = harness.build_async_body(harness.marked, auth, nonce, input_tokens=90, output_tokens=40)
            charge = int(body_win["terminal"]["charge_micro"])
            assert charge > 0
            win_hash = _terminal_payload_hash(body_win)
            raw_win = json.dumps(body_win, separators=(",", ":")).encode("utf-8")
            body_other = harness.build_async_body(harness.marked, auth, nonce, input_tokens=180, output_tokens=75)
            assert int(body_other["terminal"]["charge_micro"]) > charge
            raw_other = json.dumps(body_other, separators=(",", ":")).encode("utf-8")

            _settle_async_v1_expect_duplicate(
                harness,
                raw_win,
                auth_id=auth_id,
                expected_hash=win_hash,
                expected_charge=charge,
                what="first async-v1 settle",
            )

            still_open = harness.store.get_gateway_authorization(auth_id)
            assert still_open is not None and not still_open.settled

            # Same bytes sent again while the row is still open.
            _settle_async_v1_expect_duplicate(
                harness,
                raw_win,
                auth_id=auth_id,
                expected_hash=win_hash,
                expected_charge=charge,
                what="duplicate async-v1 settle while open",
            )

            # Competing body delivered while the lease has decided and the row is still open.
            def competing_sync_required() -> bool:
                resp = harness.settle_async_raw(raw_other, mode="async-v1")
                if resp.status_code == 503:
                    assert "Retry-After" in resp.headers, resp.headers
                    return False
                assert resp.status_code == 200, (resp.status_code, resp.text)
                acceptance = resp.json()["data"]["acceptance"]
                assert acceptance["status"] == "sync_required", acceptance
                assert acceptance["payload_hash"] is None, acceptance
                assert acceptance["settlement_status"] is None, acceptance
                return True

            wait_until(competing_sync_required, what="competing async-v1 sync_required while open", interval=0.2)

            competing_sync = harness.settle_async_raw(raw_other, mode="sync")
            assert competing_sync.status_code == 503, (competing_sync.status_code, competing_sync.text)
            assert "Retry-After" in competing_sync.headers, competing_sync.headers

        still_open = harness.store.get_gateway_authorization(auth_id)
        assert still_open is not None and not still_open.settled
        assert not harness.read_rows(
            "tr_generation",
            "generation_id = @id",
            {"id": generation_id_for_authorization(auth_id)},
            {"id": pt.STRING},
        )
        assert not harness.read_rows("tr_settle_outbox", "authorization_id = @id", {"id": auth_id}, {"id": pt.STRING})

        harness.nodes.start_auditor()
        auditor_stopped = False
    finally:
        if auditor_stopped:
            harness.nodes.start_auditor()

    settled_row, _ = _wait_auditor_wrote(
        harness, auth_id, lease_auth_id, what=f"auditor to write {wire} settle before duplicate checks",
    )
    assert settled_row.finalized_cost_microdollars == charge
    (settled_auth_row,) = harness.read_rows(
        "tr_gateway_authorization", "authorization_id = @id", {"id": auth_id}, {"id": pt.STRING},
    )
    assert settled_auth_row["settle_origins"] == ["older" if wire == "older" else "async_v1"], settled_auth_row

    # After the auditor wrote the row, both the original bytes and the larger
    # competing body must answer with the stored winner's full facts.
    if wire == "older":
        for label, replay_raw in (("winner replay", raw_win), ("competing replay", raw_other)):
            data = harness.settle_older_bytes_final(replay_raw, what=f"older {label} after write")
            _assert_settled_winner_response(
                data,
                auth_id=auth_id,
                expected_charge=charge,
                expected_input_tokens=90,
                expected_output_tokens=40,
                already_settled=True,
            )
    else:
        for label, replay_raw in (("winner replay", raw_win), ("competing replay", raw_other)):
            def replay_conflict(payload: bytes = replay_raw, name: str = label) -> bool:
                resp = harness.settle_async_raw(payload, mode="async-v1")
                if resp.status_code == 503:
                    assert "Retry-After" in resp.headers, resp.headers
                    return False
                assert resp.status_code == 409, (name, resp.status_code, resp.text)
                return True

            wait_until(replay_conflict, what=f"async-v1 409 for {label}", interval=0.2)
            data = harness.settle_async_bytes_final(
                replay_raw, start_sync=True, what=f"sync {label} after write",
            )
            _assert_settled_winner_response(
                data,
                auth_id=auth_id,
                expected_charge=charge,
                expected_input_tokens=90,
                expected_output_tokens=40,
                already_settled=True,
            )

    key_rows = harness.read_rows(
        "tr_key_limit", "key_hash = @k", {"k": harness.marked.api_key.hash}, {"k": pt.STRING},
    )
    assert sum(r["usage"] for r in key_rows) == charge
    gen_id = generation_id_for_authorization(auth_id)
    (gen_row,) = harness.read_rows("tr_generation", "generation_id = @id", {"id": gen_id}, {"id": pt.STRING})
    gen_payload = json.loads(gen_row["payload"])
    assert gen_payload["total_cost_microdollars"] == charge
    assert gen_payload["tokens_prompt"] == 90 and gen_payload["tokens_completion"] == 40

    books = _assert_workspace_whole(harness, harness.marked.workspace_id, expected_booked=charge)
    matching = [w for lease in books["leases"] for w in lease["winners"] if w["authorization_id"] == lease_auth_id]
    assert len(matching) == 1 and matching[0]["kind"] == "settle" and matching[0]["charge"] == charge

    billing_data = harness.get_billing(harness.marked, trace_id)
    assert billing_data["cost_microdollars"] == charge


def _expected_frozen_charge(*, input_tokens: int, output_tokens: int) -> int:
    """Compute expected microdollar cost independently from the frozen route prices."""
    prompt = (input_tokens * 1_055_000 + 500_000) // 1_000_000
    completion = (output_tokens * 5_275_000 + 500_000) // 1_000_000
    total = prompt + completion
    return max(total, 1) if (input_tokens > 0 or output_tokens > 0) else 0


def _advance_go_clock_to(h: Harness, target: dt.datetime) -> dt.datetime:
    """Advance the Go nodes' and auditor's injected clock until it reaches target."""
    target_utc = target.astimezone(dt.UTC) if target.tzinfo is not None else target.replace(tzinfo=dt.UTC)
    now = h.nodes.clock()
    delta = (target_utc - now).total_seconds()
    if delta > 0:
        h.nodes.advance(delta + 0.01)
    return h.nodes.clock()


def _send_unforwarded_heartbeat(
    h: Harness,
    auth_data: dict[str, Any],
    *,
    seq: int,
    input_tokens: int,
    output_tokens: int,
    started_at_ms: int,
    elapsed_ms: int,
    fail_forward: bool,
) -> None:
    """Commit a newer heartbeat locally in Python whose forward to Go fails so
    the authorization row holds later usage than the lease's last snapshot."""
    payload = {
        "authorization_id": auth_data["authorization_id"],
        "seq": seq,
        "started_at_ms": started_at_ms,
        "selected_endpoint_id": auth_data["endpoint_id"],
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "price_tier_input_tokens": 0,
            "reasoning_tokens": 0,
        },
        "elapsed_ms": elapsed_ms,
        "stream": True,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    if fail_forward:
        with h.monkeypatch.context() as mp:
            def unavailable_heartbeat(*_args: Any, **_kwargs: Any) -> Any:
                raise fd.FrontDoorUnavailable("simulated heartbeat forward failure")

            mp.setattr(fd.FrontDoorClient, "heartbeat", unavailable_heartbeat)
            resp = h.post_raw("/internal/gateway/heartbeat", raw, signed=True)
    else:
        resp = h.post_raw("/internal/gateway/heartbeat", raw, signed=True)
    assert resp.status_code == 503 and "Retry-After" in resp.headers, (resp.status_code, resp.text)
    local_row = h.store.get_gateway_authorization(auth_data["authorization_id"])
    assert local_row is not None and local_row.heartbeat_seq == seq, local_row
    assert local_row.delivered_usage is not None
    assert json.loads(local_row.delivered_usage)["output_tokens"] == output_tokens


def _assert_killed_lease_transitions(
    h: Harness,
    *,
    workspace_id: str,
    lease_id: str,
    wait_drained: Callable[[], Any],
) -> dict[str, Any]:
    """Step a killed owner's unlisted lease through expiry, protected draining,
    and eventual closure using separate injected clock advances."""
    (open_lease,) = h.read_rows(
        "tr_lease",
        "workspace_id = @w AND lease_id = @l",
        {"w": workspace_id, "l": lease_id},
        {"w": pt.STRING, "l": pt.STRING},
    )
    assert open_lease["state"] == "open", open_lease
    assert open_lease["drained_by"] is None, open_lease
    assert open_lease["holds_listed_seq"] is None, open_lease
    expiry = open_lease["expiry"]
    assert expiry is not None

    # Step 1: advance just past expiry + Skew (2s) and verify prompt expiration.
    _advance_go_clock_to(h, expiry + dt.timedelta(seconds=7))

    def lease_draining() -> dict[str, Any] | None:
        (row,) = h.read_rows(
            "tr_lease",
            "workspace_id = @w AND lease_id = @l",
            {"w": workspace_id, "l": lease_id},
            {"w": pt.STRING, "l": pt.STRING},
        )
        return row if row["state"] == "draining" else None

    draining_row = wait_until(lease_draining, what=f"auditor to mark expired lease {lease_id} draining")
    assert draining_row["drained_by"] == "auditor", draining_row
    assert draining_row["holds_listed_seq"] is None, draining_row
    fence_time = draining_row["fence_time"]
    assert fence_time is not None
    assert fence_time == expiry + dt.timedelta(seconds=62), (fence_time, expiry)

    # Step 2: advance past fence_time + Skew (2s) while staying well before
    # expiry + MaxLife (2h20m) + Grace (2m). Known holds finish draining, yet
    # the unlisted lease must remain draining across ticks past Skew.
    _advance_go_clock_to(h, fence_time + dt.timedelta(seconds=7))
    wait_drained()

    empty_at = h.nodes.clock()
    h.nodes.wait_tick(lease_id, empty_at)
    protected_at = expiry + dt.timedelta(hours=2, minutes=12)
    _advance_go_clock_to(h, protected_at)
    h.nodes.wait_tick(lease_id, protected_at)

    books_protected = h.nodes.leases(workspace_id)
    protected_lease = next(item for item in books_protected["leases"] if item["lease_id"] == lease_id)
    assert protected_lease["state"] == "draining", protected_lease
    assert protected_lease["open_holds"] == 0, protected_lease
    assert protected_lease["pending_packs"] == 0, protected_lease
    assert protected_lease["holds_listed_seq"] is None, protected_lease
    assert protected_lease["drained_by"] == "auditor", protected_lease

    # Step 3: advance past expiry + MaxLife (2h20m) + Grace (2m) so closeAt can
    # stamp endSince and close the unlisted lease once Skew passes.
    close_ready_at = expiry + dt.timedelta(hours=2, minutes=22, seconds=10)
    _advance_go_clock_to(h, close_ready_at)
    h.nodes.wait_tick(lease_id, close_ready_at)
    h.nodes.advance(CLOSE_SKEW_ADVANCE_SECONDS)

    def lease_closed() -> dict[str, Any] | None:
        b = h.nodes.leases(workspace_id)
        lease = next((item for item in b["leases"] if item["lease_id"] == lease_id), None)
        if lease is None or lease["state"] != "closed" or lease["open_holds"] != 0 or lease["pending_packs"] != 0:
            if lease is not None and lease["state"] == "draining" and lease["open_holds"] == 0:
                h.nodes.advance(CLOSE_SKEW_ADVANCE_SECONDS)
            return None
        return b

    return wait_until(lease_closed, what=f"killed unlisted lease {lease_id} to close after max hold life")


@pytest.mark.parametrize("wire", ["older", "async-v1"])
def test_late_settle_after_owner_reap_answers_reap_winner(harness: Harness, wire: str) -> None:
    """A settle sent after a snapshot reap answers with the stored reap winner
    and books only the reaped heartbeat's charge, and a settle sent and replayed
    after a zero-sequence reap writes one set of zero-cost records with a refund
    outcome and zero key usage, on both wires."""
    started_ms = int(time.time() * 1000)
    auth, trace_id, nonce = harness.authorize(harness.marked, stream=True, async_v1=(wire == "async-v1"))
    auth_id = auth["authorization_id"]
    open_row = harness.store.get_gateway_authorization(auth_id)
    assert open_row is not None and open_row.lease_mark == "settle" and open_row.fastpath_envelope is not None
    env = harness.nodes.open_envelope(open_row.fastpath_envelope)
    lease_id = env["l"]
    lease_auth_id = env["a"]

    hb1_charge = _expected_frozen_charge(input_tokens=60, output_tokens=10)
    reaped_charge = _expected_frozen_charge(input_tokens=60, output_tokens=25)
    assert reaped_charge > hb1_charge > 0

    hb1 = harness.heartbeat(auth, seq=1, input_tokens=60, output_tokens=10, started_at_ms=started_ms, elapsed_ms=100)
    assert int(hb1["running_micro"]) == hb1_charge
    hb2 = harness.heartbeat(auth, seq=2, input_tokens=60, output_tokens=25, started_at_ms=started_ms, elapsed_ms=200)
    assert int(hb2["running_micro"]) == reaped_charge

    def hb2_committed() -> bool:
        holds = harness.read_rows(
            "tr_lease_hold",
            "workspace_id = @w AND lease_id = @l AND authorization_id = @a",
            {"w": harness.marked.workspace_id, "l": lease_id, "a": lease_auth_id},
            {"w": pt.STRING, "l": pt.STRING, "a": pt.STRING},
        )
        return (
            len(holds) == 1
            and holds[0]["snapshot_seq"] == 2
            and holds[0]["running_charge"] == reaped_charge
        )

    wait_until(hb2_committed, what=f"auditor to commit heartbeat 2 for {wire} snapshot reap")

    # Commit a newer local heartbeat whose forward fails so Python's row holds
    # higher usage (45 output tokens) than the lease's last snapshot (25).
    _send_unforwarded_heartbeat(
        harness,
        auth,
        seq=3,
        input_tokens=60,
        output_tokens=45,
        started_at_ms=started_ms,
        elapsed_ms=300,
        fail_forward=True,
    )

    harness.nodes.advance(OWNER_REAP_ADVANCE_SECONDS)

    def reaped_and_done() -> Any:
        b = harness.nodes.leases(harness.marked.workspace_id)
        w = _find_winner(b, lease_auth_id)
        return (b, w) if (w is not None and w["work_done"]) else None

    _, winner = wait_until(reaped_and_done, what=f"owner reap of abandoned {wire} stream")
    assert winner["kind"] == "reap" and winner["charge"] == reaped_charge

    # Verify the lease's reap disposition carries heartbeat 2's counts and endpoint.
    from trusted_router.services import fastpath_settle

    open_before_settle = harness.store.get_gateway_authorization(auth_id)
    assert open_before_settle is not None and open_before_settle.fastpath_envelope is not None
    front_door = gateway._fastpath_front_door(harness.settings)
    assert front_door is not None
    disp = front_door.disposition(
        envelope=open_before_settle.fastpath_envelope,
        row=fastpath_settle.row_of(open_before_settle, every=True),
        decided=True,
    )
    assert disp.status == fd.SETTLED and disp.outcome == "reaped_snapshot", disp
    assert disp.snapshot_seq is not None and disp.snapshot_seq > 0, disp
    assert disp.snapshot is not None, disp
    assert disp.snapshot.charge == reaped_charge, disp
    assert disp.snapshot.endpoint == auth["endpoint_id"], disp
    assert disp.snapshot.counts["input_tokens"] == 60 and disp.snapshot.counts["output_tokens"] == 25, disp

    if wire == "older":
        data = harness.settle_older_final(auth, input_tokens=90, output_tokens=40)
        assert data["settled"] is True
        assert data["finalization_outcome"] == "reaped_snapshot"
        assert int(data["cost_microdollars"]) == reaped_charge
    else:
        late_body = harness.build_async_body(harness.marked, auth, nonce, input_tokens=90, output_tokens=40)
        assert late_body["terminal"]["charge_micro"] > reaped_charge
        data = harness.settle_async_final(late_body)
        assert data["settled"] is True
        assert data["finalization_outcome"] == "reaped_snapshot"
        assert int(data["cost_microdollars"]) == reaped_charge

    row = harness.store.get_gateway_authorization(auth_id)
    assert row is not None and row.settled and row.credit_reservation_id is not None
    assert row.finalization_outcome == "reaped_snapshot"
    assert row.finalized_cost_microdollars == reaped_charge
    assert row.zero_reap_at is None
    assert row.finalized_input_tokens == 60 and row.finalized_output_tokens == 25
    assert row.finalized_provider == "anthropic" and row.finalized_model_id == MODEL
    assert row.selected_endpoint_id == auth["endpoint_id"]
    gen_id = generation_id_for_authorization(auth_id)
    assert row.finalized_generation_id == gen_id
    (gen_row,) = harness.read_rows("tr_generation", "generation_id = @id", {"id": gen_id}, {"id": pt.STRING})
    gen_payload = json.loads(gen_row["payload"])
    assert gen_payload["total_cost_microdollars"] == reaped_charge
    assert gen_payload["tokens_prompt"] == 60 and gen_payload["tokens_completion"] == 25
    assert gen_payload["provider"] == "anthropic" and gen_payload["model"] == MODEL
    assert gen_payload["finish_reason"] == "reaped_snapshot"
    (res_row,) = harness.read_rows(
        "tr_reservation", "reservation_id = @id", {"id": row.credit_reservation_id}, {"id": pt.STRING},
    )
    assert res_row["settled"] is True and res_row["actual_micro"] == 0
    key_rows = harness.read_rows(
        "tr_key_limit", "key_hash = @k", {"k": harness.marked.api_key.hash}, {"k": pt.STRING},
    )
    assert sum(r["usage"] for r in key_rows) == reaped_charge

    billing_data = harness.get_billing(harness.marked, trace_id)
    assert billing_data["billing_status"] == "settled"
    assert billing_data["finalization_outcome"] == "reaped_snapshot"
    assert billing_data["cost_microdollars"] == reaped_charge

    status_view = harness.get_settlement_status(harness.marked, auth_id)
    assert status_view["settlement_status"] == "settled"
    assert status_view["cost_microdollars"] == reaped_charge

    books = _assert_workspace_whole(harness, harness.marked.workspace_id, expected_booked=reaped_charge)
    matching = [w for lease in books["leases"] for w in lease["winners"] if w["authorization_id"] == lease_auth_id]
    assert len(matching) == 1 and matching[0]["kind"] == "reap" and matching[0]["charge"] == reaped_charge

    # Part 2: zero-sequence reap on the same wire. Hand off a marked stream
    # before its first heartbeat, verify its hold is listed without a snapshot,
    # let the auditor reap it with snapshot_owner_seq 0, then deliver and replay
    # the late settle.
    auth_zero, trace_zero, nonce_zero = harness.authorize(
        harness.marked, stream=True, async_v1=(wire == "async-v1"),
    )
    auth_id_zero = auth_zero["authorization_id"]
    open_zero = harness.store.get_gateway_authorization(auth_id_zero)
    assert open_zero is not None and open_zero.lease_mark == "settle" and open_zero.fastpath_envelope is not None
    env_zero = harness.nodes.open_envelope(open_zero.fastpath_envelope)
    lease_id_zero = env_zero["l"]
    owner_zero = env_zero["o"]
    lease_auth_zero = env_zero["a"]

    harness.nodes.stop(owner_zero)

    def zero_hold_listed() -> dict[str, Any] | None:
        (lease_row,) = harness.read_rows(
            "tr_lease",
            "workspace_id = @w AND lease_id = @l",
            {"w": harness.marked.workspace_id, "l": lease_id_zero},
            {"w": pt.STRING, "l": pt.STRING},
        )
        if lease_row["state"] != "draining" or lease_row["holds_listed_seq"] is None:
            return None
        return lease_row

    zero_lease_row = wait_until(zero_hold_listed, what=f"hand-off manifest for {wire} zero-reap stream")
    assert zero_lease_row["drained_by"] == "owner", zero_lease_row
    (zero_hold,) = harness.read_rows(
        "tr_lease_hold",
        "workspace_id = @w AND lease_id = @l AND authorization_id = @a",
        {"w": harness.marked.workspace_id, "l": lease_id_zero, "a": lease_auth_zero},
        {"w": pt.STRING, "l": pt.STRING, "a": pt.STRING},
    )
    assert zero_hold["listed"] is True, zero_hold
    assert zero_hold["snapshot_seq"] is None, zero_hold
    assert zero_hold["snapshot_owner_seq"] is None, zero_hold
    assert zero_hold["running_charge"] is None, zero_hold
    assert zero_hold["snapshot_hash"] is None, zero_hold
    assert zero_hold["snapshot_usage"] is None, zero_hold
    assert zero_hold["reap_basis"] is None, zero_hold

    # Advance past fence_time + Skew (2s) and hold deadline + Grace (2m) while
    # staying below expiry + MaxLife + Grace so closure relies on the hand-off.
    reap_due = max(
        zero_lease_row["fence_time"] + dt.timedelta(seconds=2),
        zero_hold["deadline"] + dt.timedelta(minutes=2),
    ) + dt.timedelta(seconds=10)
    _advance_go_clock_to(harness, reap_due)

    def zero_reaped_and_closed() -> dict[str, Any] | None:
        b = harness.nodes.leases(harness.marked.workspace_id)
        lease = next((item for item in b["leases"] if item["lease_id"] == lease_id_zero), None)
        w = _find_winner(b, lease_auth_zero)
        if (
            lease is None
            or lease["state"] != "closed"
            or lease["open_holds"] != 0
            or lease["pending_packs"] != 0
            or w is None
            or not w["work_done"]
        ):
            if (
                lease is not None
                and lease["state"] == "draining"
                and lease["open_holds"] == 0
                and w is not None
            ):
                harness.nodes.advance(CLOSE_SKEW_ADVANCE_SECONDS)
            return None
        return b

    books_zero = wait_until(zero_reaped_and_closed, what=f"auditor zero reap of {wire} stream")
    w_zero = _find_winner(books_zero, lease_auth_zero)
    assert w_zero is not None and w_zero["kind"] == "reap" and w_zero["charge"] == 0 and w_zero["from_drain"]
    drain_zero_rows = harness.read_rows(
        "tr_lease_drain",
        "workspace_id = @w AND lease_id = @l AND authorization_id = @a",
        {"w": harness.marked.workspace_id, "l": lease_id_zero, "a": lease_auth_zero},
        {"w": pt.STRING, "l": pt.STRING, "a": pt.STRING},
    )
    assert len(drain_zero_rows) == 1, drain_zero_rows
    assert drain_zero_rows[0]["kind"] == "reap"
    assert drain_zero_rows[0]["charge"] == 0
    assert drain_zero_rows[0]["snapshot_owner_seq"] == 0

    gen_id_zero = generation_id_for_authorization(auth_id_zero)
    pre_zero = harness.store.get_gateway_authorization(auth_id_zero)
    assert pre_zero is not None and not pre_zero.settled and pre_zero.zero_reap_at is None
    assert not harness.read_rows("tr_generation", "generation_id = @id", {"id": gen_id_zero}, {"id": pt.STRING})

    # Deliver and replay the late settle with positive usage on the active wire.
    if wire == "older":
        raw_zero = harness.older_settle_bytes(auth_zero, input_tokens=90, output_tokens=40)
        first_zero = harness.settle_older_bytes_final(raw_zero, what="older late settle after zero reap")
        assert first_zero["settled"] is False
        assert first_zero["already_settled"] is True
        assert first_zero["finalization_outcome"] == "refunded"
        assert int(first_zero["cost_microdollars"]) == 0

        replay_zero = harness.settle_older_bytes_final(raw_zero, what="replay older late settle after zero reap")
        assert replay_zero["settled"] is False
        assert replay_zero["already_settled"] is True
        assert replay_zero["finalization_outcome"] == "refunded"
        assert int(replay_zero["cost_microdollars"]) == 0
    else:
        body_zero = harness.build_async_body(harness.marked, auth_zero, nonce_zero, input_tokens=90, output_tokens=40)
        assert body_zero["terminal"]["charge_micro"] > 0
        raw_zero = json.dumps(body_zero, separators=(",", ":")).encode("utf-8")

        first_async_resp = harness.settle_async_raw(raw_zero, mode="async-v1")
        assert first_async_resp.status_code == 409, first_async_resp.text
        first_zero = harness.settle_async_bytes_final(
            raw_zero, start_sync=True, what="sync late settle after zero reap",
        )
        assert first_zero["settled"] is False
        assert first_zero["already_settled"] is True
        assert first_zero["finalization_outcome"] == "refunded"
        assert int(first_zero["cost_microdollars"]) == 0

        replay_async_resp = harness.settle_async_raw(raw_zero, mode="async-v1")
        assert replay_async_resp.status_code == 409, replay_async_resp.text
        replay_zero = harness.settle_async_bytes_final(
            raw_zero, start_sync=True, what="replay sync late settle after zero reap",
        )
        assert replay_zero["settled"] is False
        assert replay_zero["already_settled"] is True
        assert replay_zero["finalization_outcome"] == "refunded"
        assert int(replay_zero["cost_microdollars"]) == 0

    row_zero = harness.store.get_gateway_authorization(auth_id_zero)
    assert row_zero is not None and row_zero.settled and row_zero.credit_reservation_id is not None
    assert row_zero.zero_reap_at is not None
    assert row_zero.finalization_outcome == "refunded"
    assert row_zero.finalized_cost_microdollars == 0
    assert row_zero.finalized_generation_id == gen_id_zero
    (raw_auth_zero,) = harness.read_rows(
        "tr_gateway_authorization", "authorization_id = @id", {"id": auth_id_zero}, {"id": pt.STRING},
    )
    assert raw_auth_zero["zero_reap_at"] is not None
    assert raw_auth_zero["finalized_generation_id"] == gen_id_zero
    (res_zero,) = harness.read_rows(
        "tr_reservation", "reservation_id = @id", {"id": row_zero.credit_reservation_id}, {"id": pt.STRING},
    )
    assert res_zero["settled"] is True and res_zero["actual_micro"] == 0 and res_zero["terminal_at"] is not None

    gen_zero_rows = harness.read_rows("tr_generation", "generation_id = @id", {"id": gen_id_zero}, {"id": pt.STRING})
    assert len(gen_zero_rows) == 1, gen_zero_rows
    gen_zero_payload = json.loads(gen_zero_rows[0]["payload"])
    assert gen_zero_payload["total_cost_microdollars"] == 0
    assert gen_zero_payload["tokens_prompt"] == 90 and gen_zero_payload["tokens_completion"] == 40
    assert gen_zero_payload["provider"] == "anthropic" and gen_zero_payload["model"] == MODEL

    act_zero_rows = harness.read_rows(
        "tr_operational_analytics_outbox",
        "event_id = @id AND event_kind = 'activity'",
        {"id": gen_id_zero},
        {"id": pt.STRING},
    )
    assert len(act_zero_rows) == 1, act_zero_rows
    act_zero_payload = json.loads(act_zero_rows[0]["payload"])
    assert act_zero_payload["total_cost_microdollars"] == 0
    assert act_zero_payload["tokens_prompt"] == 90 and act_zero_payload["tokens_completion"] == 40

    bench_zero_rows = harness.read_rows(
        "tr_analytics_outbox",
        "event_id = @id",
        {"id": _benchmark_id(gen_id_zero)},
        {"id": pt.STRING},
    )
    assert len(bench_zero_rows) == 1, bench_zero_rows

    # The zero-reap stream adds zero key usage on top of Part 1's snapshot reap.
    key_rows_after = harness.read_rows(
        "tr_key_limit", "key_hash = @k", {"k": harness.marked.api_key.hash}, {"k": pt.STRING},
    )
    assert sum(r["usage"] for r in key_rows_after) == reaped_charge
    assert sum(r["day_usage"] for r in key_rows_after) == reaped_charge
    assert sum(r["week_usage"] for r in key_rows_after) == reaped_charge
    assert sum(r["month_usage"] for r in key_rows_after) == reaped_charge

    billing_zero = harness.get_billing(harness.marked, trace_zero)
    assert billing_zero["billing_status"] == "refunded"
    assert billing_zero["cost_microdollars"] == 0
    assert billing_zero["generation_id"] == gen_id_zero

    status_zero = harness.get_settlement_status(harness.marked, auth_id_zero)
    assert status_zero["settlement_status"] == "refunded"
    assert status_zero["cost_microdollars"] == 0

    _assert_workspace_whole(
        harness,
        harness.marked.workspace_id,
        expected_booked=reaped_charge,
        require_closed=(lease_id_zero == lease_id),
    )


def test_graceful_owner_stop_hands_off_and_drains_without_alert(harness: Harness) -> None:
    """Stopping the lease's owner with streams open hands off its holds; settles
    sent afterwards through the surviving node are booked with no lost terminal
    and no alert."""
    alerts_before = harness.nodes.alerts()
    (
        auth_old, trace_old, auth_async, trace_async, nonce_async,
        lease_id, owner_node, lease_auth_old, lease_auth_async,
    ) = _open_marked_stream_pair(harness)

    harness.nodes.stop(owner_node)

    # Confirm the owner's hand-off marked the lease draining and that the
    # auditor committed both handed-off holds as listed with heartbeat 2's
    # snapshot before submitting either settle.
    expected_hb2_charge = _expected_frozen_charge(input_tokens=60, output_tokens=25)
    (post_stop_lease,) = harness.read_rows(
        "tr_lease",
        "workspace_id = @w AND lease_id = @l",
        {"w": harness.marked.workspace_id, "l": lease_id},
        {"w": pt.STRING, "l": pt.STRING},
    )
    assert post_stop_lease["state"] == "draining", post_stop_lease
    assert post_stop_lease["drained_by"] == "owner", post_stop_lease

    def manifest_committed() -> bool:
        (row,) = harness.read_rows(
            "tr_lease",
            "workspace_id = @w AND lease_id = @l",
            {"w": harness.marked.workspace_id, "l": lease_id},
            {"w": pt.STRING, "l": pt.STRING},
        )
        return row["holds_listed_seq"] is not None

    wait_until(manifest_committed, what=f"auditor to commit hand-off manifest for {lease_id}")

    for lease_auth_id in (lease_auth_old, lease_auth_async):
        holds = harness.read_rows(
            "tr_lease_hold",
            "workspace_id = @w AND lease_id = @l AND authorization_id = @a",
            {"w": harness.marked.workspace_id, "l": lease_id, "a": lease_auth_id},
            {"w": pt.STRING, "l": pt.STRING, "a": pt.STRING},
        )
        assert len(holds) == 1, f"missing handed-off hold {lease_auth_id}: {holds}"
        hold = holds[0]
        assert hold["listed"] is True, hold
        assert hold["snapshot_seq"] == 2, hold
        assert hold["snapshot_owner_seq"] is not None and hold["snapshot_owner_seq"] > 0, hold
        assert hold["running_charge"] == expected_hb2_charge, hold

    raw_old = harness.older_settle_bytes(auth_old, input_tokens=90, output_tokens=40)
    async_body = harness.build_async_body(
        harness.marked, auth_async, nonce_async, input_tokens=110, output_tokens=50,
    )
    charge_async = async_body["terminal"]["charge_micro"]
    assert charge_async > 0
    raw_async = json.dumps(async_body, separators=(",", ":")).encode("utf-8")

    async_sync = harness.append_pair_to_drain(
        workspace_id=harness.marked.workspace_id,
        lease_id=lease_id,
        lease_auth_old=lease_auth_old,
        raw_old=raw_old,
        lease_auth_async=lease_auth_async,
        raw_async=raw_async,
    )
    harness.nodes.advance(HANDOFF_DRAIN_ADVANCE_SECONDS)

    older_data = harness.settle_older_bytes_final(raw_old, what="older settle after graceful stop")
    async_data = harness.settle_async_bytes_final(
        raw_async, start_sync=async_sync, what="async settle after graceful stop",
    )
    charge_old = int(older_data["cost_microdollars"])
    assert charge_old > 0 and charge_old != charge_async
    assert older_data["finalization_outcome"] == "settled"
    assert async_data["finalization_outcome"] == "settled"
    assert int(async_data["cost_microdollars"]) == charge_async

    books = _wait_lease_closed_and_written(
        harness,
        lease_id,
        (auth_old["authorization_id"], auth_async["authorization_id"]),
        what="handed-off lease to close and write both settles",
    )
    handed = next(item for item in books["leases"] if item["lease_id"] == lease_id)
    assert handed["holds_listed_seq"] is not None
    assert handed["drained_by"] == "owner"

    total_charge = charge_old + charge_async
    _assert_workspace_whole(
        harness, harness.marked.workspace_id, expected_booked=total_charge, require_closed=True,
    )
    key_rows = harness.read_rows(
        "tr_key_limit", "key_hash = @k", {"k": harness.marked.api_key.hash}, {"k": pt.STRING},
    )
    assert sum(r["usage"] for r in key_rows) == total_charge

    for trace_id, expected in ((trace_old, charge_old), (trace_async, charge_async)):
        billing_data = harness.get_billing(harness.marked, trace_id)
        assert billing_data["billing_status"] == "settled"
        assert billing_data["cost_microdollars"] == expected

    assert harness.nodes.alerts() == alerts_before, f"unexpected alerts during graceful stop: {harness.nodes.alerts()}"


def test_killed_owner_drains_live_settles_and_closes_by_time(harness: Harness) -> None:
    """Killing the lease's owner with no hand-off while streams are open lets
    settled streams finish through the surviving node's drain log, keeps the
    unlisted lease protected from early closure, closes it once max hold life
    and grace have passed, and preserves the production 30-second expiry bound."""
    harness.nodes.verify_default_window_expiry()

    (
        auth_old, trace_old, auth_async, trace_async, nonce_async,
        lease_id, owner_node, lease_auth_old, lease_auth_async,
    ) = _open_marked_stream_pair(harness)

    harness.nodes.kill(owner_node)

    raw_old = harness.older_settle_bytes(auth_old, input_tokens=90, output_tokens=40)
    async_body = harness.build_async_body(
        harness.marked, auth_async, nonce_async, input_tokens=110, output_tokens=50,
    )
    charge_async = async_body["terminal"]["charge_micro"]
    assert charge_async > 0
    raw_async = json.dumps(async_body, separators=(",", ":")).encode("utf-8")

    async_sync = harness.append_pair_to_drain(
        workspace_id=harness.marked.workspace_id,
        lease_id=lease_id,
        lease_auth_old=lease_auth_old,
        raw_old=raw_old,
        lease_auth_async=lease_auth_async,
        raw_async=raw_async,
    )

    settled_answers: dict[str, dict[str, Any]] = {}

    def wait_live_settles_drained() -> None:
        settled_answers["older"] = harness.settle_older_bytes_final(
            raw_old, what="older settle after owner kill",
        )
        settled_answers["async"] = harness.settle_async_bytes_final(
            raw_async, start_sync=async_sync, what="async settle after owner kill",
        )

        def both_written() -> bool:
            for aid in (auth_old["authorization_id"], auth_async["authorization_id"]):
                row = harness.store.get_gateway_authorization(aid)
                if row is None or not row.settled:
                    return False
            b = harness.nodes.leases(harness.marked.workspace_id)
            lease = next((item for item in b["leases"] if item["lease_id"] == lease_id), None)
            if lease is None or lease["open_holds"] != 0 or lease["pending_packs"] != 0:
                return False
            wo = _find_winner(b, lease_auth_old)
            wa = _find_winner(b, lease_auth_async)
            return bool(wo is not None and wo["work_done"] and wa is not None and wa["work_done"])

        wait_until(both_written, what=f"killed lease {lease_id} drain winners to be written")

    books = _assert_killed_lease_transitions(
        harness,
        workspace_id=harness.marked.workspace_id,
        lease_id=lease_id,
        wait_drained=wait_live_settles_drained,
    )

    older_data = settled_answers["older"]
    async_data = settled_answers["async"]
    charge_old = int(older_data["cost_microdollars"])
    assert charge_old > 0 and charge_old != charge_async
    assert older_data["finalization_outcome"] == "settled"
    assert async_data["finalization_outcome"] == "settled"
    assert int(async_data["cost_microdollars"]) == charge_async

    killed_lease = next(item for item in books["leases"] if item["lease_id"] == lease_id)
    assert killed_lease["holds_listed_seq"] is None
    assert killed_lease["drained_by"] == "auditor"

    w_old = _find_winner(books, lease_auth_old)
    w_async = _find_winner(books, lease_auth_async)
    assert w_old is not None and w_old["kind"] == "settle" and w_old["charge"] == charge_old and w_old["from_drain"]
    assert w_async is not None and w_async["kind"] == "settle" and w_async["charge"] == charge_async and w_async["from_drain"]

    for trace_id, expected in ((trace_old, charge_old), (trace_async, charge_async)):
        billing_data = harness.get_billing(harness.marked, trace_id)
        assert billing_data["billing_status"] == "settled"
        assert billing_data["cost_microdollars"] == expected

    total_charge = charge_old + charge_async
    _assert_workspace_whole(
        harness,
        harness.marked.workspace_id,
        expected_booked=total_charge,
        require_closed=True,
    )
    key_rows = harness.read_rows(
        "tr_key_limit", "key_hash = @k", {"k": harness.marked.api_key.hash}, {"k": pt.STRING},
    )
    assert sum(r["usage"] for r in key_rows) == total_charge


class _RecordingTransport(fd.httpx.HTTPTransport):
    """Real HTTP transport that records every front-door address attempted."""

    def __init__(self) -> None:
        super().__init__()
        self.attempts: list[tuple[str, str, int | str]] = []

    def handle_request(self, request: fd.httpx.Request) -> fd.httpx.Response:
        addr = f"{request.url.host}:{request.url.port}"
        try:
            response = super().handle_request(request)
        except Exception as exc:
            self.attempts.append((addr, request.url.path, type(exc).__name__))
            raise
        self.attempts.append((addr, request.url.path, response.status_code))
        return response


def test_unreachable_front_doors_retry_then_settle_on_restart(harness: Harness) -> None:
    """With no front door reachable, each call tries both doors and answers as a
    retry per design section 4.2 with nothing written; when one door recovers,
    single-call failover reaches it, the production circuit breaker skips the
    dead door once tripped, and the breaker recovers after cooldown."""
    # Restore production circuit-breaker settings with an injected monotonic
    # clock and a recording HTTP transport on the real FrontDoorClient.
    harness.monkeypatch.setattr(fd, "BREAKER_THRESHOLD", 5)
    harness.monkeypatch.setattr(fd, "BREAKER_COOLDOWN_SECONDS", 30.0)
    breaker_now = [1000.0]

    def breaker_clock() -> float:
        return breaker_now[0]

    transport = _RecordingTransport()
    gateway._fastpath_client = fd.FrontDoorClient(
        fd.SpannerFrontDoors(harness.database, clock=breaker_clock),
        timeout_seconds=LONG_WAIT_SECONDS,
        clock=breaker_clock,
        transport=transport,
        names_every_row=True,
    )

    (
        auth_old, trace_old, auth_async, trace_async, nonce_async,
        lease_id, owner_node, lease_auth_old, lease_auth_async,
    ) = _open_marked_stream_pair(harness)
    other_node = next(addr for addr in harness.nodes.addresses if addr != owner_node)

    harness.nodes.kill(owner_node)
    harness.nodes.kill(other_node)

    # Check each wire's retry answer per design section 4.2 while no front door
    # is reachable, verifying every single call attempts both addresses.
    raw_old = harness.older_settle_bytes(auth_old, input_tokens=90, output_tokens=40)
    transport.attempts.clear()
    older_down = harness.settle_older_raw(raw_old)
    assert older_down.status_code == 503, older_down.text
    assert "Retry-After" in older_down.headers, older_down.headers
    assert len(transport.attempts) == 2, transport.attempts
    assert {(addr, path) for addr, path, _ in transport.attempts} == {
        (owner_node, "/v1/settle"),
        (other_node, "/v1/settle"),
    }, transport.attempts

    async_body = harness.build_async_body(
        harness.marked, auth_async, nonce_async, input_tokens=110, output_tokens=50,
    )
    charge_async = async_body["terminal"]["charge_micro"]
    assert charge_async > 0
    raw_async = json.dumps(async_body, separators=(",", ":")).encode("utf-8")

    transport.attempts.clear()
    async_down = harness.settle_async_raw(raw_async, mode="async-v1")
    assert async_down.status_code == 200, async_down.text
    assert async_down.json()["data"]["acceptance"]["status"] == "sync_required"
    assert len(transport.attempts) == 2, transport.attempts
    assert {(addr, path) for addr, path, _ in transport.attempts} == {
        (owner_node, "/v1/settle"),
        (other_node, "/v1/settle"),
    }, transport.attempts

    transport.attempts.clear()
    sync_down = harness.settle_async_raw(raw_async, mode="sync")
    assert sync_down.status_code == 503, sync_down.text
    assert "Retry-After" in sync_down.headers, sync_down.headers
    assert len(transport.attempts) == 2, transport.attempts
    assert {(addr, path) for addr, path, _ in transport.attempts} == {
        (owner_node, "/v1/settle"),
        (other_node, "/v1/settle"),
    }, transport.attempts

    # Nothing was written while no front door could be reached.
    for auth in (auth_old, auth_async):
        aid = auth["authorization_id"]
        current = harness.store.get_gateway_authorization(aid)
        assert current is not None and not current.settled and current.finalization_outcome is None
        assert current.credit_reservation_id is not None
        (res,) = harness.read_rows(
            "tr_reservation", "reservation_id = @id", {"id": current.credit_reservation_id}, {"id": pt.STRING},
        )
        assert res["settled"] is False and res["terminal_at"] is None
        assert not harness.read_rows("tr_settle_outbox", "authorization_id = @id", {"id": aid}, {"id": pt.STRING})
        assert not harness.read_rows(
            "tr_generation", "generation_id = @id", {"id": generation_id_for_authorization(aid)}, {"id": pt.STRING},
        )
    assert not harness.read_rows(
        "tr_lease_drain",
        "workspace_id = @w AND lease_id = @l",
        {"w": harness.marked.workspace_id, "l": lease_id},
        {"w": pt.STRING, "l": pt.STRING},
    )
    key_rows_before = harness.read_rows(
        "tr_key_limit", "key_hash = @k", {"k": harness.marked.api_key.hash}, {"k": pt.STRING},
    )
    assert sum(r["usage"] for r in key_rows_before) == 0

    # Restart only other_node while owner_node remains down. Both doors already
    # have 3 failures; verify single-call failover whenever a call starts on the
    # dead door and drive owner_node to BREAKER_THRESHOLD (5) failures.
    harness.nodes.start(other_node)
    owner_failovers = 0
    for _ in range(6):
        transport.attempts.clear()
        resp = harness.settle_older_raw(raw_old)
        assert resp.status_code == 503 and "Retry-After" in resp.headers, (resp.status_code, resp.text)
        call_attempts = list(transport.attempts)
        if call_attempts[0][0] == owner_node:
            assert len(call_attempts) == 2, call_attempts
            assert call_attempts[1] == (other_node, "/v1/settle", 200), call_attempts
            owner_failovers += 1
            if owner_failovers == 2:
                break
        else:
            assert call_attempts == [(other_node, "/v1/settle", 200)], call_attempts
    assert owner_failovers == 2

    # Advance inside the 30s breaker cooldown (29s) and restart owner_node.
    # While the breaker stays open, neither rotation slot may attempt owner_node.
    breaker_now[0] += 29.0
    harness.nodes.start(owner_node)
    transport.attempts.clear()
    for _ in range(2):
        resp = harness.settle_older_raw(raw_old)
        assert resp.status_code == 503 and "Retry-After" in resp.headers, (resp.status_code, resp.text)
    open_attempts = list(transport.attempts)
    assert len(open_attempts) == 2, open_attempts
    assert all(attempt == (other_node, "/v1/settle", 200) for attempt in open_attempts), open_attempts

    # Advance past the 30s cooldown (31s total) so the breaker closes and
    # owner_node is attempted again and succeeds.
    breaker_now[0] += 2.0
    transport.attempts.clear()
    for _ in range(2):
        resp = harness.settle_older_raw(raw_old)
        assert resp.status_code == 503 and "Retry-After" in resp.headers, (resp.status_code, resp.text)
    recovered_attempts = list(transport.attempts)
    assert (owner_node, "/v1/settle", 200) in recovered_attempts, recovered_attempts

    harness.append_pair_to_drain(
        workspace_id=harness.marked.workspace_id,
        lease_id=lease_id,
        lease_auth_old=lease_auth_old,
        raw_old=raw_old,
        lease_auth_async=lease_auth_async,
        raw_async=raw_async,
        async_start_sync=True,
    )
    harness.nodes.advance(KILLED_CLOSE_ADVANCE_SECONDS)

    older_data = harness.settle_older_bytes_final(raw_old, what="older settle after front door restart")
    async_data = harness.settle_async_bytes_final(
        raw_async, start_sync=True, what="async settle after front door restart",
    )
    charge_old = int(older_data["cost_microdollars"])
    assert charge_old > 0 and charge_old != charge_async
    assert older_data["finalization_outcome"] == "settled"
    assert async_data["finalization_outcome"] == "settled"
    assert int(async_data["cost_microdollars"]) == charge_async

    books = _wait_lease_closed_and_written(
        harness,
        lease_id,
        (auth_old["authorization_id"], auth_async["authorization_id"]),
        what="recovered lease to drain and close",
    )
    w_old = _find_winner(books, lease_auth_old)
    w_async = _find_winner(books, lease_auth_async)
    assert w_old is not None and w_old["kind"] == "settle" and w_old["charge"] == charge_old
    assert w_async is not None and w_async["kind"] == "settle" and w_async["charge"] == charge_async

    total_charge = charge_old + charge_async
    _assert_workspace_whole(
        harness, harness.marked.workspace_id, expected_booked=total_charge, require_closed=True,
    )
    key_rows_after = harness.read_rows(
        "tr_key_limit", "key_hash = @k", {"k": harness.marked.api_key.hash}, {"k": pt.STRING},
    )
    assert sum(r["usage"] for r in key_rows_after) == total_charge

    for trace_id, expected in ((trace_old, charge_old), (trace_async, charge_async)):
        billing_data = harness.get_billing(harness.marked, trace_id)
        assert billing_data["billing_status"] == "settled"
        assert billing_data["cost_microdollars"] == expected


@pytest.mark.parametrize("owner_state", ["serving", "killed"])
def test_abandoned_gateway_reaps_and_reconciles(harness: Harness, owner_state: str) -> None:
    """When a gateway stops before delivering any settle, a marked stream with
    two heartbeats is reaped at its last forwarded snapshot and closed by
    Python's reaper as reaped_snapshot, while a marked stream with no heartbeat
    and an unmarked leased non-stream close uncharged with nothing booked to the key."""
    started_ms = int(time.time() * 1000)

    auth_hb, trace_hb, _ = harness.authorize(harness.marked, stream=True, async_v1=False)
    auth_no_hb, trace_no_hb, _ = harness.authorize(harness.marked, stream=True, async_v1=False)
    auth_plain, trace_plain, _ = harness.authorize(harness.marked, stream=False, async_v1=False)

    id_hb = auth_hb["authorization_id"]
    id_no_hb = auth_no_hb["authorization_id"]
    id_plain = auth_plain["authorization_id"]
    row_hb = harness.store.get_gateway_authorization(id_hb)
    row_no_hb = harness.store.get_gateway_authorization(id_no_hb)
    row_plain = harness.store.get_gateway_authorization(id_plain)
    assert row_hb is not None and row_hb.lease_mark == "settle" and row_hb.fastpath_envelope is not None
    assert row_no_hb is not None and row_no_hb.lease_mark == "settle" and row_no_hb.fastpath_envelope is not None
    assert row_plain is not None and row_plain.lease_mark is None and row_plain.fastpath_envelope is not None

    env_hb = harness.nodes.open_envelope(row_hb.fastpath_envelope)
    env_no_hb = harness.nodes.open_envelope(row_no_hb.fastpath_envelope)
    env_plain = harness.nodes.open_envelope(row_plain.fastpath_envelope)
    lease_id = env_hb["l"]
    owner_node = env_hb["o"]
    assert env_no_hb["l"] == lease_id and env_no_hb["o"] == owner_node
    assert env_plain["l"] == lease_id and env_plain["o"] == owner_node
    lease_auth_hb, lease_auth_no_hb, lease_auth_plain = env_hb["a"], env_no_hb["a"], env_plain["a"]

    hb1_charge = _expected_frozen_charge(input_tokens=60, output_tokens=10)
    reaped_charge = _expected_frozen_charge(input_tokens=60, output_tokens=30)
    assert reaped_charge > hb1_charge > 0

    hb1 = harness.heartbeat(auth_hb, seq=1, input_tokens=60, output_tokens=10, started_at_ms=started_ms, elapsed_ms=100)
    assert int(hb1["running_micro"]) == hb1_charge
    hb2 = harness.heartbeat(auth_hb, seq=2, input_tokens=60, output_tokens=30, started_at_ms=started_ms, elapsed_ms=200)
    assert int(hb2["running_micro"]) == reaped_charge

    def hb2_committed() -> bool:
        holds = harness.read_rows(
            "tr_lease_hold",
            "workspace_id = @w AND lease_id = @l AND authorization_id = @a",
            {"w": harness.marked.workspace_id, "l": lease_id, "a": lease_auth_hb},
            {"w": pt.STRING, "l": pt.STRING, "a": pt.STRING},
        )
        return (
            len(holds) == 1
            and holds[0]["snapshot_seq"] == 2
            and holds[0]["running_charge"] == reaped_charge
        )

    wait_until(hb2_committed, what="auditor to commit heartbeat 2")

    if owner_state == "serving":
        # Commit a newer local heartbeat (45 output tokens) whose forward fails
        # so reconcile must use the lease's snapshot (30 output tokens).
        _send_unforwarded_heartbeat(
            harness,
            auth_hb,
            seq=3,
            input_tokens=60,
            output_tokens=45,
            started_at_ms=started_ms,
            elapsed_ms=300,
            fail_forward=True,
        )

        # Advance 3h past StreamReap (2h + Skew) and MaxLife + Grace (2h22m)
        # while staying inside the 24h lease window so the live owner reaps the
        # two-heartbeat stream and releases both zero-heartbeat holds itself.
        harness.nodes.advance(OWNER_REAP_ADVANCE_SECONDS)

        def owner_reaped_all() -> dict[str, Any] | None:
            b = harness.nodes.leases(harness.marked.workspace_id)
            w_hb = _find_winner(b, lease_auth_hb)
            w_no_hb = _find_winner(b, lease_auth_no_hb)
            w_plain = _find_winner(b, lease_auth_plain)
            if not (
                w_hb is not None and w_hb["work_done"]
                and w_no_hb is not None and w_no_hb["work_done"]
                and w_plain is not None and w_plain["work_done"]
            ):
                return None
            return b

        books = wait_until(owner_reaped_all, what="serving owner to reap and release all abandoned holds")
        lease_view = next(item for item in books["leases"] if item["lease_id"] == lease_id)
        assert lease_view["state"] == "open"
        w_hb = _find_winner(books, lease_auth_hb)
        w_no_hb = _find_winner(books, lease_auth_no_hb)
        w_plain = _find_winner(books, lease_auth_plain)
        assert w_hb is not None and w_hb["kind"] == "reap" and w_hb["charge"] == reaped_charge
        assert w_no_hb is not None and w_no_hb["kind"] == "release" and w_no_hb["charge"] == 0
        assert w_plain is not None and w_plain["kind"] == "release" and w_plain["charge"] == 0
    else:
        harness.nodes.kill(owner_node)
        # With the owner dead, heartbeat 3 commits locally in Python and fails
        # to forward naturally so the authorization row holds 45 output tokens
        # while the lease's committed hold retains heartbeat 2 (30 output tokens).
        _send_unforwarded_heartbeat(
            harness,
            auth_hb,
            seq=3,
            input_tokens=60,
            output_tokens=45,
            started_at_ms=started_ms,
            elapsed_ms=300,
            fail_forward=False,
        )

        def wait_hb_reaped() -> None:
            def reaped() -> bool:
                b = harness.nodes.leases(harness.marked.workspace_id)
                lease = next((item for item in b["leases"] if item["lease_id"] == lease_id), None)
                w_hb = _find_winner(b, lease_auth_hb)
                return bool(
                    lease is not None
                    and lease["open_holds"] == 0
                    and lease["pending_packs"] == 0
                    and w_hb is not None
                    and w_hb["work_done"]
                )

            wait_until(reaped, what="auditor to reap heartbeat 2 hold on killed lease")

        books = _assert_killed_lease_transitions(
            harness,
            workspace_id=harness.marked.workspace_id,
            lease_id=lease_id,
            wait_drained=wait_hb_reaped,
        )
        lease_view = next(item for item in books["leases"] if item["lease_id"] == lease_id)
        assert lease_view["holds_listed_seq"] is None
        assert lease_view["drained_by"] == "auditor"
        w_hb = _find_winner(books, lease_auth_hb)
        assert w_hb is not None and w_hb["kind"] == "reap" and w_hb["charge"] == reaped_charge
        assert _find_winner(books, lease_auth_no_hb) is None
        assert _find_winner(books, lease_auth_plain) is None

    # Before Python's reaper runs, all three authorization rows are still open
    # and nothing has been booked to the key yet.
    for aid in (id_hb, id_no_hb, id_plain):
        current = harness.store.get_gateway_authorization(aid)
        assert current is not None and not current.settled
    key_before = harness.read_rows(
        "tr_key_limit", "key_hash = @k", {"k": harness.marked.api_key.hash}, {"k": pt.STRING},
    )
    assert sum(r["usage"] for r in key_before) == 0

    # Verify the lease's disposition reports heartbeat 2's counts and endpoint.
    from trusted_router.services import fastpath_settle

    open_hb_before = harness.store.get_gateway_authorization(id_hb)
    assert open_hb_before is not None and open_hb_before.fastpath_envelope is not None
    front_door = gateway._fastpath_front_door(harness.settings)
    assert front_door is not None
    disp_hb = front_door.disposition(
        envelope=open_hb_before.fastpath_envelope,
        row=fastpath_settle.row_of(open_hb_before, every=True),
        decided=True,
    )
    assert disp_hb.status == fd.SETTLED and disp_hb.outcome == "reaped_snapshot", disp_hb
    assert disp_hb.snapshot_seq is not None and disp_hb.snapshot_seq > 0, disp_hb
    assert disp_hb.snapshot is not None, disp_hb
    assert disp_hb.snapshot.charge == reaped_charge, disp_hb
    assert disp_hb.snapshot.endpoint == auth_hb["endpoint_id"], disp_hb
    assert disp_hb.snapshot.counts["input_tokens"] == 60 and disp_hb.snapshot.counts["output_tokens"] == 30, disp_hb

    # Run Python's production leased-row reaper through the settle-outbox drain
    # route, which schedules reconcile_expired_leases (reconcile_each asking the
    # lease), moving the shared queue and drain clock past reservation expiry.
    harness.queue_clock.set(dt.datetime.now(dt.UTC) + dt.timedelta(seconds=OWNER_REAP_ADVANCE_SECONDS))
    target_ids = (id_hb, id_no_hb, id_plain)

    def run_drain() -> dict[str, Any] | None:
        open_res_ids = []
        for aid in target_ids:
            current = harness.store.get_gateway_authorization(aid)
            if current is not None and not current.settled and current.credit_reservation_id is not None:
                open_res_ids.append(current.credit_reservation_id)
        if open_res_ids:
            res_rows = harness.read_rows(
                "tr_reservation",
                "reservation_id IN UNNEST(@ids)",
                {"ids": open_res_ids},
                {"ids": pt.Array(pt.STRING)},
            )
            expiries = [r["expires_at"] for r in res_rows if r["expires_at"] is not None]
            if expiries:
                harness.queue_clock.set(max(expiries) + dt.timedelta(seconds=1))
        resp = harness.post_raw("/internal/gateway/settle-outbox/drain", b"", signed=False)
        if resp.status_code == 503:
            assert "Retry-After" in resp.headers, resp.headers
            return None
        assert resp.status_code == 200, resp.text
        data = dict(resp.json())
        assert data["reaped"] == 0, data
        if all((r := harness.store.get_gateway_authorization(aid)) is not None and r.settled for aid in target_ids):
            return data
        return None

    drain_data = wait_until(run_drain, what="production settle-outbox drain and leased reconcile")
    assert drain_data["reaped"] == 0

    # The marked stream with two heartbeats closes as reaped_snapshot at hb2's
    # running charge and counts (not hb3's unforwarded local usage) with its
    # generation, key usage, and customer billing read.
    settled_hb = harness.store.get_gateway_authorization(id_hb)
    assert settled_hb is not None and settled_hb.settled and settled_hb.credit_reservation_id is not None
    assert settled_hb.finalization_outcome == "reaped_snapshot"
    assert settled_hb.finalized_cost_microdollars == reaped_charge
    assert settled_hb.finalized_input_tokens == 60 and settled_hb.finalized_output_tokens == 30
    assert settled_hb.finalized_provider == "anthropic" and settled_hb.finalized_model_id == MODEL
    assert settled_hb.selected_endpoint_id == auth_hb["endpoint_id"]
    gen_id_hb = generation_id_for_authorization(id_hb)
    assert settled_hb.finalized_generation_id == gen_id_hb
    (res_hb,) = harness.read_rows(
        "tr_reservation", "reservation_id = @id", {"id": settled_hb.credit_reservation_id}, {"id": pt.STRING},
    )
    assert res_hb["settled"] is True and res_hb["actual_micro"] == 0 and res_hb["terminal_at"] is not None
    (gen_hb,) = harness.read_rows("tr_generation", "generation_id = @id", {"id": gen_id_hb}, {"id": pt.STRING})
    gen_hb_payload = json.loads(gen_hb["payload"])
    assert gen_hb_payload["total_cost_microdollars"] == reaped_charge
    assert gen_hb_payload["tokens_prompt"] == 60 and gen_hb_payload["tokens_completion"] == 30
    assert gen_hb_payload["provider"] == "anthropic" and gen_hb_payload["model"] == MODEL
    assert gen_hb_payload["finish_reason"] == "reaped_snapshot"

    billing_hb = harness.get_billing(harness.marked, trace_hb)
    assert billing_hb["billing_status"] == "settled"
    assert billing_hb["finalization_outcome"] == "reaped_snapshot"
    assert billing_hb["cost_microdollars"] == reaped_charge
    assert billing_hb["generation_id"] == gen_id_hb

    # The marked stream with no heartbeat and the unmarked non-stream both close
    # uncharged as refunded with no generation and nothing booked to the key.
    for aid, trace_id in ((id_no_hb, trace_no_hb), (id_plain, trace_plain)):
        settled = harness.store.get_gateway_authorization(aid)
        assert settled is not None and settled.settled and settled.credit_reservation_id is not None
        assert settled.finalization_outcome == "refunded"
        assert settled.finalized_cost_microdollars == 0
        assert settled.finalized_generation_id is None
        (res_row,) = harness.read_rows(
            "tr_reservation", "reservation_id = @id", {"id": settled.credit_reservation_id}, {"id": pt.STRING},
        )
        assert res_row["settled"] is True and res_row["actual_micro"] == 0 and res_row["terminal_at"] is not None
        assert not harness.read_rows(
            "tr_generation",
            "generation_id = @id",
            {"id": generation_id_for_authorization(aid)},
            {"id": pt.STRING},
        )
        billing_free = harness.get_billing(harness.marked, trace_id)
        assert billing_free["billing_status"] == "refunded"
        assert billing_free["cost_microdollars"] == 0
        assert billing_free["generation_id"] is None

    key_after = harness.read_rows(
        "tr_key_limit", "key_hash = @k", {"k": harness.marked.api_key.hash}, {"k": pt.STRING},
    )
    assert sum(r["usage"] for r in key_after) == reaped_charge
    assert sum(r["day_usage"] for r in key_after) == reaped_charge
    assert sum(r["week_usage"] for r in key_after) == reaped_charge
    assert sum(r["month_usage"] for r in key_after) == reaped_charge

    _assert_workspace_whole(
        harness,
        harness.marked.workspace_id,
        expected_booked=reaped_charge,
        require_closed=(owner_state == "killed"),
    )


@pytest.mark.parametrize("change", ["epoch", "journal_region"])
def test_authority_epoch_and_journal_region_change(
    harness: Harness,
    tmp_path: Path,
    change: str,
) -> None:
    """When the authority epoch or journal region changes while one router keeps
    the old setting under the same signing key, async-v1 refuses a live ticket
    of the other setting with 401 without asking the lease, a different legal
    terminal in sync mode wins, a cross-signer ticket with identical policy is
    accepted, and both competing orders leave one winner and one booked charge."""
    issuer = "router-faults"
    shared_priv = Ed25519PrivateKey.generate()
    peer_priv = Ed25519PrivateKey.generate()
    shared_key_path = tmp_path / "shared-ticket.pem"
    peer_key_path = tmp_path / "peer-ticket.pem"
    for path, priv in ((shared_key_path, shared_priv), (peer_key_path, peer_priv)):
        path.write_bytes(
            priv.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
    shared_pub_entry = f"{issuer}~{b64url_encode(shared_priv.public_key().public_bytes_raw())}"
    peer_pub_entry = f"{issuer}~{b64url_encode(peer_priv.public_key().public_bytes_raw())}"

    old_epoch, old_region = 1, "us-central1"
    if change == "epoch":
        new_epoch, new_region = 2, "us-central1"
    else:
        new_epoch, new_region = 1, "us-east4"

    # Both old_app and new_app use the exact same signing key and kid so only
    # the policy field (epoch or journal_region) differs between them. peer_app
    # shares new_app's policy with a different signing key as a cross-signer control.
    _, old_app = harness.make_app(
        authority_epoch=old_epoch,
        primary_region=old_region,
        ticket_kid="faults-shared",
        ticket_issuer=issuer,
        ticket_key_path=shared_key_path,
    )
    _, new_app = harness.make_app(
        authority_epoch=new_epoch,
        primary_region=new_region,
        ticket_kid="faults-shared",
        ticket_issuer=issuer,
        ticket_key_path=shared_key_path,
        ticket_public_keys={"faults-peer": peer_pub_entry},
    )
    _, peer_app = harness.make_app(
        authority_epoch=new_epoch,
        primary_region=new_region,
        ticket_kid="faults-peer",
        ticket_issuer=issuer,
        ticket_key_path=peer_key_path,
        ticket_public_keys={"faults-shared": shared_pub_entry},
    )
    assert old_app.state.async_settle.epoch == old_epoch
    assert old_app.state.async_settle.effective_journal_region == old_region
    assert new_app.state.async_settle.epoch == new_epoch
    assert new_app.state.async_settle.effective_journal_region == new_region
    assert peer_app.state.async_settle.epoch == new_epoch
    assert peer_app.state.async_settle.effective_journal_region == new_region

    # Record every call into FrontDoorClient._call so every 401 refusal proves
    # the lease was never asked (design section 4.2).
    frontdoor_calls: list[str] = []
    orig_fd_call = fd.FrontDoorClient._call

    def spy_fd_call(self: Any, path: str, *args: Any, **kwargs: Any) -> Any:
        frontdoor_calls.append(path)
        return orig_fd_call(self, path, *args, **kwargs)

    harness.monkeypatch.setattr(fd.FrontDoorClient, "_call", spy_fd_call)

    started_ms = int(time.time() * 1000)

    def open_marked_stream(client: TestClient) -> tuple[dict[str, Any], str, str, str]:
        auth, trace_id, nonce = harness.authorize(harness.marked, stream=True, async_v1=True, client=client)
        row = harness.store.get_gateway_authorization(auth["authorization_id"])
        assert row is not None and row.lease_mark == "settle" and row.fastpath_envelope is not None
        lease_auth_id = harness.nodes.open_envelope(row.fastpath_envelope)["a"]
        for seq, out_tok in ((1, 10), (2, 25)):
            harness.heartbeat(
                auth,
                seq=seq,
                input_tokens=60,
                output_tokens=out_tok,
                started_at_ms=started_ms,
                elapsed_ms=seq * 100,
                client=client,
            )
        return auth, trace_id, nonce, lease_auth_id

    def assert_nothing_written(auth_id: str, lease_auth_id: str, expected_key_usage: int) -> None:
        current = harness.store.get_gateway_authorization(auth_id)
        assert current is not None and not current.settled and current.finalization_outcome is None
        assert current.credit_reservation_id is not None
        (res_row,) = harness.read_rows(
            "tr_reservation", "reservation_id = @id", {"id": current.credit_reservation_id}, {"id": pt.STRING},
        )
        assert res_row["settled"] is False and res_row["terminal_at"] is None
        assert not harness.read_rows("tr_settle_outbox", "authorization_id = @id", {"id": auth_id}, {"id": pt.STRING})
        assert not harness.read_rows(
            "tr_generation", "generation_id = @id", {"id": generation_id_for_authorization(auth_id)}, {"id": pt.STRING},
        )
        assert _find_winner(harness.nodes.leases(harness.marked.workspace_id), lease_auth_id) is None
        key_rows = harness.read_rows(
            "tr_key_limit", "key_hash = @k", {"k": harness.marked.api_key.hash}, {"k": pt.STRING},
        )
        assert sum(r["usage"] for r in key_rows) == expected_key_usage

    with TestClient(old_app) as old_client, TestClient(new_app) as new_client, TestClient(peer_app) as peer_client:
        # 1. Stream admitted before the change: refused with 401 by the new
        # router on async-v1 without calling the lease, then a different legal
        # terminal wins in sync mode.
        auth_1, trace_1, nonce_1, lease_auth_1 = open_marked_stream(old_client)
        body_1_refused = harness.build_async_body(
            harness.marked,
            auth_1,
            nonce_1,
            input_tokens=90,
            output_tokens=40,
            epoch=old_epoch,
            journal_region=old_region,
        )
        body_1_win = harness.build_async_body(
            harness.marked,
            auth_1,
            nonce_1,
            input_tokens=150,
            output_tokens=65,
            epoch=old_epoch,
            journal_region=old_region,
        )
        charge_1 = int(body_1_win["terminal"]["charge_micro"])
        assert charge_1 > int(body_1_refused["terminal"]["charge_micro"]) > 0
        raw_1_refused = json.dumps(body_1_refused, separators=(",", ":")).encode("utf-8")
        raw_1_win = json.dumps(body_1_win, separators=(",", ":")).encode("utf-8")

        calls_before = len(frontdoor_calls)
        refused_1 = harness.settle_async_raw(raw_1_refused, mode="async-v1", client=new_client)
        assert refused_1.status_code == 401, refused_1.text
        assert frontdoor_calls[calls_before:] == [], frontdoor_calls[calls_before:]
        assert_nothing_written(auth_1["authorization_id"], lease_auth_1, expected_key_usage=0)

        calls_before = len(frontdoor_calls)
        won_1 = harness.settle_async_bytes_final(
            raw_1_win, start_sync=True, client=new_client, what="sync settle of old ticket on new router",
        )
        assert "/v1/settle" in frontdoor_calls[calls_before:], frontdoor_calls[calls_before:]
        assert won_1["settled"] is True and won_1["finalization_outcome"] == "settled"
        assert int(won_1["cost_microdollars"]) == charge_1

        # Wait until stream 1 is booked so key-usage checks on stream 2 are exact.
        _wait_auditor_wrote(harness, auth_1["authorization_id"], lease_auth_1, what="auditor to write stream 1")

        # 2. Stream admitted after the change: refused with 401 by the old
        # router on async-v1 without calling the lease, then a different legal
        # terminal wins in sync mode.
        auth_2, trace_2, nonce_2, lease_auth_2 = open_marked_stream(new_client)
        body_2_refused = harness.build_async_body(
            harness.marked,
            auth_2,
            nonce_2,
            input_tokens=100,
            output_tokens=45,
            epoch=new_epoch,
            journal_region=new_region,
        )
        body_2_win = harness.build_async_body(
            harness.marked,
            auth_2,
            nonce_2,
            input_tokens=160,
            output_tokens=70,
            epoch=new_epoch,
            journal_region=new_region,
        )
        charge_2 = int(body_2_win["terminal"]["charge_micro"])
        assert charge_2 > int(body_2_refused["terminal"]["charge_micro"]) > 0
        raw_2_refused = json.dumps(body_2_refused, separators=(",", ":")).encode("utf-8")
        raw_2_win = json.dumps(body_2_win, separators=(",", ":")).encode("utf-8")

        calls_before = len(frontdoor_calls)
        refused_2 = harness.settle_async_raw(raw_2_refused, mode="async-v1", client=old_client)
        assert refused_2.status_code == 401, refused_2.text
        assert frontdoor_calls[calls_before:] == [], frontdoor_calls[calls_before:]
        assert_nothing_written(auth_2["authorization_id"], lease_auth_2, expected_key_usage=charge_1)

        calls_before = len(frontdoor_calls)
        won_2 = harness.settle_async_bytes_final(
            raw_2_win, start_sync=True, client=old_client, what="sync settle of new ticket on old router",
        )
        assert "/v1/settle" in frontdoor_calls[calls_before:], frontdoor_calls[calls_before:]
        assert won_2["settled"] is True and won_2["finalization_outcome"] == "settled"
        assert int(won_2["cost_microdollars"]) == charge_2
        _wait_auditor_wrote(harness, auth_2["authorization_id"], lease_auth_2, what="auditor to write stream 2")

        # 3. Order 1: body A is taken by the old router on async-v1 first, then
        # the new router refuses both A and competing body B on async-v1 without
        # calling the lease and answers body A's winning charge in sync mode.
        auth_3, trace_3, nonce_3, lease_auth_3 = open_marked_stream(old_client)
        body_3a = harness.build_async_body(
            harness.marked,
            auth_3,
            nonce_3,
            input_tokens=90,
            output_tokens=40,
            epoch=old_epoch,
            journal_region=old_region,
        )
        body_3b = harness.build_async_body(
            harness.marked,
            auth_3,
            nonce_3,
            input_tokens=180,
            output_tokens=75,
            epoch=old_epoch,
            journal_region=old_region,
        )
        charge_3a = int(body_3a["terminal"]["charge_micro"])
        charge_3b = int(body_3b["terminal"]["charge_micro"])
        assert charge_3b > charge_3a > 0
        raw_3a = json.dumps(body_3a, separators=(",", ":")).encode("utf-8")
        raw_3b = json.dumps(body_3b, separators=(",", ":")).encode("utf-8")

        win_3 = harness.settle_async_bytes_final(raw_3a, client=old_client, what="order 1 body A on old router")
        assert int(win_3["cost_microdollars"]) == charge_3a

        calls_before = len(frontdoor_calls)
        assert harness.settle_async_raw(raw_3a, mode="async-v1", client=new_client).status_code == 401
        assert harness.settle_async_raw(raw_3b, mode="async-v1", client=new_client).status_code == 401
        assert frontdoor_calls[calls_before:] == [], frontdoor_calls[calls_before:]

        for label, payload, client, start_sync in (
            ("order 1 body B sync on new router", raw_3b, new_client, True),
            ("order 1 body A sync on new router", raw_3a, new_client, True),
            ("order 1 body B on old router", raw_3b, old_client, False),
        ):
            later = harness.settle_async_bytes_final(payload, start_sync=start_sync, client=client, what=label)
            assert later["settled"] is True and later["finalization_outcome"] == "settled"
            assert int(later["cost_microdollars"]) == charge_3a

        _wait_auditor_wrote(harness, auth_3["authorization_id"], lease_auth_3, what="auditor to write stream 3")

        # 4. Order 2: competing body B is refused with 401 on async-v1 by the
        # new router without calling the lease and then wins in sync mode; body A
        # sent to the old router on async-v1 then answers body B's winning charge.
        auth_4, trace_4, nonce_4, lease_auth_4 = open_marked_stream(old_client)
        body_4a = harness.build_async_body(
            harness.marked,
            auth_4,
            nonce_4,
            input_tokens=90,
            output_tokens=40,
            epoch=old_epoch,
            journal_region=old_region,
        )
        body_4b = harness.build_async_body(
            harness.marked,
            auth_4,
            nonce_4,
            input_tokens=180,
            output_tokens=75,
            epoch=old_epoch,
            journal_region=old_region,
        )
        charge_4a = int(body_4a["terminal"]["charge_micro"])
        charge_4b = int(body_4b["terminal"]["charge_micro"])
        assert charge_4b > charge_4a > 0
        raw_4a = json.dumps(body_4a, separators=(",", ":")).encode("utf-8")
        raw_4b = json.dumps(body_4b, separators=(",", ":")).encode("utf-8")

        calls_before = len(frontdoor_calls)
        assert harness.settle_async_raw(raw_4b, mode="async-v1", client=new_client).status_code == 401
        assert frontdoor_calls[calls_before:] == [], frontdoor_calls[calls_before:]
        assert_nothing_written(auth_4["authorization_id"], lease_auth_4, expected_key_usage=charge_1 + charge_2 + charge_3a)

        win_4 = harness.settle_async_bytes_final(raw_4b, start_sync=True, client=new_client, what="order 2 body B sync on new router")
        assert int(win_4["cost_microdollars"]) == charge_4b

        for label, payload, client, start_sync in (
            ("order 2 body A on old router", raw_4a, old_client, False),
            ("order 2 body A sync on new router", raw_4a, new_client, True),
            ("order 2 body B on old router", raw_4b, old_client, False),
        ):
            later = harness.settle_async_bytes_final(payload, start_sync=start_sync, client=client, what=label)
            assert later["settled"] is True and later["finalization_outcome"] == "settled"
            assert int(later["cost_microdollars"]) == charge_4b

        _wait_auditor_wrote(harness, auth_4["authorization_id"], lease_auth_4, what="auditor to write stream 4")

        # 5. Cross-signer control with identical policy: a ticket signed by
        # peer_client (different key and kid, same epoch and journal_region)
        # must be accepted directly on async-v1 by new_client.
        auth_5, trace_5, nonce_5, lease_auth_5 = open_marked_stream(peer_client)
        body_5 = harness.build_async_body(
            harness.marked,
            auth_5,
            nonce_5,
            input_tokens=120,
            output_tokens=55,
            epoch=new_epoch,
            journal_region=new_region,
        )
        charge_5 = int(body_5["terminal"]["charge_micro"])
        assert charge_5 > 0
        raw_5 = json.dumps(body_5, separators=(",", ":")).encode("utf-8")

        calls_before = len(frontdoor_calls)
        peer_resp = harness.settle_async_raw(raw_5, mode="async-v1", client=new_client)
        assert peer_resp.status_code == 200, peer_resp.text
        peer_data = peer_resp.json()["data"]
        assert peer_data["acceptance"]["status"] == "duplicate", peer_data
        assert peer_data["trusted_router_settlement"]["settlement_status"] == "settled", peer_data
        assert int(peer_data["trusted_router_settlement"]["cost_microdollars"]) == charge_5
        assert "/v1/settle" in frontdoor_calls[calls_before:], frontdoor_calls[calls_before:]
        _wait_auditor_wrote(harness, auth_5["authorization_id"], lease_auth_5, what="auditor to write stream 5")

    # Verify one winner per stream, exact winning charge in generation and
    # billing reads, and exactly one charge booked per stream.
    expected_streams = (
        (auth_1["authorization_id"], trace_1, lease_auth_1, charge_1, 150, 65),
        (auth_2["authorization_id"], trace_2, lease_auth_2, charge_2, 160, 70),
        (auth_3["authorization_id"], trace_3, lease_auth_3, charge_3a, 90, 40),
        (auth_4["authorization_id"], trace_4, lease_auth_4, charge_4b, 180, 75),
        (auth_5["authorization_id"], trace_5, lease_auth_5, charge_5, 120, 55),
    )
    total_charge = sum(charge for _, _, _, charge, _, _ in expected_streams)
    books = _assert_workspace_whole(harness, harness.marked.workspace_id, expected_booked=total_charge)
    for auth_id, trace_id, lease_auth_id, expected, exp_in, exp_out in expected_streams:
        matching = [w for lease in books["leases"] for w in lease["winners"] if w["authorization_id"] == lease_auth_id]
        assert len(matching) == 1 and matching[0]["kind"] == "settle" and matching[0]["charge"] == expected
        gen_id = generation_id_for_authorization(auth_id)
        (gen_row,) = harness.read_rows("tr_generation", "generation_id = @id", {"id": gen_id}, {"id": pt.STRING})
        gen_payload = json.loads(gen_row["payload"])
        assert gen_payload["total_cost_microdollars"] == expected
        assert gen_payload["tokens_prompt"] == exp_in and gen_payload["tokens_completion"] == exp_out
        billing_data = harness.get_billing(harness.marked, trace_id)
        assert billing_data["billing_status"] == "settled"
        assert billing_data["cost_microdollars"] == expected

    key_rows = harness.read_rows(
        "tr_key_limit", "key_hash = @k", {"k": harness.marked.api_key.hash}, {"k": pt.STRING},
    )
    assert sum(r["usage"] for r in key_rows) == total_charge




