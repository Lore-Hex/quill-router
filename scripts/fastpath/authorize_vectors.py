"""Golden authorize vectors for the Go edge's decide path (E2 P1,
docs/design/fast-admission-e2-decide.md §10.1 and §10.2).

Both files are what the ASGI app answers (FastAPI's body read and
content-type rule, the validation handler, the timing decorator, the
exception handlers, `_authorize_gateway_sync_impl`), over httpx's ASGI
transport with the internal token, over the routing-snapshot fixture catalog
(scripts/fastpath/routing_snapshot_vectors.py), the Spanner fake
(tests/fakes/spanner.make_fake_store, typed request records) and the
pilot's front-door fake (tests/test_fastpath_frontdoor._Door):

fastpath/testdata/authorize_cases_v1.json, one authorize a line, each in its
own world: the stored key, workspace, credit rows, boot, BYOK and broadcast
ids, the edge policy (the header's, patched), the ids and envelope Go would
use, and the request's exact headers and body. A case expects Go's
`answer` (Python's exact 200 bytes and the two rows it wrote), Python's
`unavailable` 503, or a `pass` with the §3 reason the case trips and what
Python then answered.

fastpath/testdata/authorize_async_cases_v1.json, cases as the first file's,
each sent with `X-TR-Settlement-Mode` (docs/design/fast-admission-e2-g15-async.md
§6.1, P6): over the snapshot fixture's catalog plus a few openai and anthropic
routes (the header carries the snapshot compiled over both), with a TEST
async-settle runtime (a ticket key from a fixed seed, epoch 1, the primary
region as the journal region) and admission off, every async-settle setting
pinned. Each records Python's 200 with its async members (§2.2's shape A, B,
or none) and which shape that is. Edge-ticket cases pin the signing clock
and record shape C from Python's leased answer. Leased-answer cases
(":leased", G15 "Leased answers") run in all mode with admission on and no
async pilot set, Python's switch copy enabling the cohort workspace, so
Python's leased answer is the admission-off one the edge composes. The
original admission-on cases record only that it passes and that Python's
answer carried a ticket (shape C), never the ticket, whose iat, exp and
signature are not reproducible. No Go code reads
it before G15b.

fastpath/testdata/authorize_fingerprint_v1.json, one request a line (its
headers and body), each sent through the app in a fresh world on the
cohort path (a pilot workspace, a signed boot, the owner admitting): the
fingerprint and scope from the reservation row it wrote (§7), or Python's
refusal, and labelled with what it carries; §10.2's pass-required labels
are the ones on which Go passes.

Everything is pinned: the clock (each case's instant, inside the snapshot's
window), every uuid4, key ids and salts, the boot key (a TEST Ed25519 key
from a fixed seed below; the signatures are real), the envelope, and the
route's timing clock (data.timing's milliseconds are 0; spanner_rpcs is the
fake's count). Every workspace, key, digest and envelope is synthetic. The
script installs the fixture catalog and patches clocks in its own process;
run it as a script, never import it.

    uv run python scripts/fastpath/authorize_vectors.py            # write the three files
    uv run python scripts/fastpath/authorize_vectors.py --print cases|fingerprints|async
    uv run python scripts/fastpath/authorize_vectors.py --out DIR  # all three, under DIR
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import dataclasses
import datetime as real_dt
import hashlib
import importlib.util
import json
import os
import random
import re
import shutil
import sys
import tempfile
import time
import types
import uuid
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))
# Settings must not take routing inputs from the shell that runs this, and it
# reads a name in small letters too.
for _name in [name for name in os.environ if name.upper().startswith("TR_")]:
    del os.environ[_name]
os.environ["TR_TEST_CATALOG"] = "frozen"
os.environ["TR_ENVIRONMENT"] = "test"
os.environ["TR_STORAGE_BACKEND"] = "memory"

import httpx  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402
from google.api_core.exceptions import (  # noqa: E402
    Aborted,
    DeadlineExceeded,
    FailedPrecondition,
    InvalidArgument,
)
from pydantic import ValidationError  # noqa: E402

from scripts.fastpath import affinity_rule, vector_files  # noqa: E402
from tests.fakes.spanner import _FakeTransaction, _SpannerModule, make_fake_store  # noqa: E402
from tests.test_fastpath_frontdoor import _Door, _transport  # noqa: E402
from trusted_router import (  # noqa: E402
    gateway_timing,
    request_body_limit,
    routing_state,
    storage_gcp,
    storage_gcp_io,
    storage_gcp_keys,
)
from trusted_router.auth import is_api_key_expired  # noqa: E402
from trusted_router.authorize_candidates import HOLD_OUTPUT_TOKENS  # noqa: E402
from trusted_router.catalog_data import MONITOR_MODEL_ID, PROVIDERS, Model, ModelEndpoint  # noqa: E402
from trusted_router.catalog_registry import MODEL_ENDPOINTS, MODELS  # noqa: E402
from trusted_router.config import Settings  # noqa: E402
from trusted_router.gateway_boot import BOOT_AUTH_DOMAIN, GATEWAY_BOOT_KIND, boot_auth_digest  # noqa: E402
from trusted_router.main import create_app  # noqa: E402
from trusted_router.model_aliases import canonical_router_model_id  # noqa: E402
from trusted_router.polyphemus import MODEL_ID as POLYPHEMUS_MODEL_ID  # noqa: E402
from trusted_router.pricing import PriceTier  # noqa: E402
from trusted_router.provider_contracts import (  # noqa: E402
    CACHE_EXCLUSIVE_INPUT_PROVIDERS,
    CACHE_EXCLUSIVE_INPUT_PUBLISHER_PREFIX,
    CACHE_EXCLUSIVE_INPUT_RESELLERS,
    PRIVATE_PRICE_TIER_BASIS_PROVIDER_MODELS,
    provider_input_excludes_cache,
)
from trusted_router.receipt_keys import b64url_encode, normalize_receipt_jwk, receipt_kid  # noqa: E402
from trusted_router.regions import configured_regions  # noqa: E402
from trusted_router.routes.internal import gateway  # noqa: E402
from trusted_router.routing_snapshot import (  # noqa: E402
    Plane,
    canonical_snapshot_bytes,
    compile_routing_snapshot,
)
from trusted_router.routing_state import RoutingState  # noqa: E402
from trusted_router.schemas import GatewayAuthorizeRequest  # noqa: E402
from trusted_router.scopes import SCOPE_INFERENCE  # noqa: E402
from trusted_router.services import async_settle as async_settle_service  # noqa: E402
from trusted_router.services import fastpath_frontdoor as fd  # noqa: E402
from trusted_router.services import fastpath_marks  # noqa: E402
from trusted_router.services.async_settle import (  # noqa: E402
    ORDINARY_PARAMETERS,
    PROGRAM_MODEL_PREFIXES,
    names_program_model,
)
from trusted_router.services.edge_policy_publisher import (  # noqa: E402
    admission_workspaces,
    edge_leased,
    edge_streams_on,
    heartbeat_marks,
    messages_marks,
    not_streaming_marks,
    settle_marks,
    ticket_authority,
    typed_records,
)
from trusted_router.services.fastpath_shares import (  # noqa: E402
    STEP_HEARTBEATS,
    STEP_MESSAGES,
    STEP_NOT_STREAMING,
    STEP_SETTLES,
    held_back,
    share,
)
from trusted_router.spend_windows import enforced_window_limits, key_window_limits  # noqa: E402
from trusted_router.stage_d import ESTIMATED_USAGE_SNAPSHOT_MODELS  # noqa: E402
from trusted_router.storage import configure_store, typed_billing_store  # noqa: E402
from trusted_router.storage_gcp_counters import (  # noqa: E402
    CREDIT_BALANCE_TABLE,
    KEY_LIMIT_TABLE,
    partition_key_limit,
)
from trusted_router.storage_models import CreditAccount, GatewayBoot, Workspace  # noqa: E402

CASES_OUTPUT = "fastpath/testdata/authorize_cases_v1.json"
FINGERPRINT_OUTPUT = "fastpath/testdata/authorize_fingerprint_v1.json"
ASYNC_OUTPUT = "fastpath/testdata/authorize_async_cases_v1.json"
GENERATOR = "scripts/fastpath/authorize_vectors.py"
SNAPSHOT = "fastpath/testdata/routing_snapshot_v3.body.json"
PATH = "/internal/gateway/authorize"
# A reservation row's created_at in the goldens: the commit's timestamp (§5).
RESERVATION_CREATED_AT = "commit_timestamp"
PLANE = {"cloud": "gcp", "region": "us-central1"}


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / "fastpath" / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ROUTING = _load("routing_cases_vectors")
SNAPSHOT_VECTORS = _load("routing_snapshot_vectors")
REGIONS, PRIMARY_REGION, INSTANTS = ROUTING.REGIONS, ROUTING.PRIMARY_REGION, ROUTING.INSTANTS
FLASH, TENCENT_FLASH, GLM, GEMINI = ROUTING.FLASH, ROUTING.TENCENT_FLASH, ROUTING.GLM, ROUTING.GEMINI
FUGU, BEDROCK, INKLING = ROUTING.FUGU, ROUTING.BEDROCK, ROUTING.INKLING

# Synthetic identities: never a real workspace, key, image or envelope.
COHORT_WS, OTHER_WS, FINGERPRINT_WS = "ws_e2_cohort", "ws_e2_other", "ws_e2_fingerprint"
# The enclave's request-log id, as it sends one with every authorize
# (schemas.GatewayAuthorizeRequest.gateway_request_id): synthetic.
REQUEST_LOG_ID, OTHER_REQUEST_LOG_ID = "rlog_" + "5a" * 16, "rlog_" + "6b" * 16
# A requested parameter outside async_settle.ORDINARY_PARAMETERS: a name no
# enclave validator reports, standing for one a later adapter might.
UNLISTED_PARAMETER = "web_search_options"
DIGEST = "sha256:" + hashlib.sha256(b"e2 p1 synthetic accepted image").hexdigest()
OTHER_DIGEST = "sha256:" + hashlib.sha256(b"e2 p1 synthetic other image").hexdigest()
# A TEST boot key, public by construction: the seed is this repository's text.
BOOT_SEED_PREIMAGE = b"trustedrouter authorize vectors v1 boot TEST key; not a secret"
BOOT_SEED = hashlib.sha256(BOOT_SEED_PREIMAGE).digest()
BOOT_KEY = Ed25519PrivateKey.from_private_bytes(BOOT_SEED)
BOOT_JWK = normalize_receipt_jwk(
    {"kty": "OKP", "crv": "Ed25519", "x": b64url_encode(BOOT_KEY.public_key().public_bytes_raw())},
)
BOOT_KID = receipt_kid(BOOT_JWK)
ENVELOPE, END_OF_LIFE = "sealed-e2-p1-test-envelope", "2026-10-19T05:00:00Z"
ADMIT = {"Status": "admitted", "Envelope": ENVELOPE, "EndOfLife": END_OF_LIFE}
# The same from an owner that names its lease, which the row keeps: the only
# kind whose authorization may have a mark (_run_case opens the lease).
ADMIT_LEASE = {**ADMIT, "Lease": "lease-e2-marks-0000000"}
# How many ids are looked at for one of a share or of none: a hundredth is found within a few hundred.
ID_TRIES = 100_000
# The edge policy's members that say whose settles and heartbeats are marked.
SETTLE_MARK_MEMBERS = ("fastpath_settle_mark_workspaces", "fastpath_settle_mark_percent")
HEARTBEAT_MARK_MEMBERS = ("fastpath_heartbeat_mark_workspaces", "fastpath_heartbeat_mark_percent")
NOT_STREAMING_MARK_MEMBERS = ("fastpath_not_streaming_percent",)
MESSAGES_MARK_MEMBERS = ("fastpath_messages_percent",)
REFUND_WON = {"Status": "won", "Kind": "refund", "Charge": 0}
SALT = hashlib.sha256(b"e2 p1 synthetic salt").hexdigest()
FRONT_DOOR = "10.0.0.1:8080"
INTERNAL_TOKEN = "e2-p1-synthetic-internal-token"  # noqa: S105 - a TEST value; the edge forwards the real one
# The async-settle runtime's TEST ticket key (P6), public by construction like
# the boot key; with admission off it signs nothing the files record.
TICKET_SEED = hashlib.sha256(b"trustedrouter authorize vectors v1 async-settle ticket TEST key; not a secret").digest()
TICKET_KID, TICKET_ISSUER, TICKET_AUDIENCE = "tr-async-settle-test", "https://trustedrouter.test", "router-settlement-test"
SETTLEMENT_MODE = "x-tr-settlement-mode"
ASYNC_V1 = ((SETTLEMENT_MODE, "async-v1"),)


def _us(stamp: str | real_dt.datetime | None) -> int | None:
    if stamp is None:
        return None
    when = stamp if isinstance(stamp, real_dt.datetime) else real_dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    delta = when - real_dt.datetime(1970, 1, 1, tzinfo=real_dt.UTC)
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


def _seeded_uuid(seed: str) -> uuid.UUID:
    return uuid.UUID(bytes=hashlib.sha256(seed.encode()).digest()[:16], version=4)


def case_ids(name: str) -> dict[str, str]:
    """The ids a case's request is given: Go's inputs, Python's own mint."""
    return {
        "authorization_id": f"gwa-{_seeded_uuid(f'{name}#authorization').hex}",
        "reservation_id": str(_seeded_uuid(f"{name}#reservation")),
        "minted_idempotency_key": str(_seeded_uuid(f"{name}#idempotency_key")),
    }


# ---------------------------------------------------------------- pinning --

class _InstantMeta(type):
    # isinstance(any datetime, the pinned class) holds, as for the real one.
    def __instancecheck__(cls, obj: object) -> bool:
        return isinstance(obj, real_dt.datetime)


@contextlib.contextmanager
def patched(target: Any, name: str, value: Any) -> Iterator[None]:
    original = getattr(target, name)
    setattr(target, name, value)
    try:
        yield
    finally:
        setattr(target, name, original)


MONOTONIC = 1_000_000.0


@contextlib.contextmanager
def pinned(at: real_dt.datetime, seed: str) -> Iterator[None]:
    """Pin the route's clock readings to ``at`` and every uuid4 to ``seed``.

    The route reads the clock through its module's ``dt`` and through a
    function-local ``import datetime``; both see a datetime module whose
    ``datetime.now`` answers ``at``. The store's budget for its calls and the
    routing state's session ages read ``time.monotonic``, which stands still,
    and the time a request's body may take is never up, so a slow machine spends
    none of them. uuid4 answers a sequence derived from the seed, so a case's ids
    do not depend on the cases before it.
    """

    class _Pinned(real_dt.datetime, metaclass=_InstantMeta):
        @classmethod
        def now(cls, tz: real_dt.tzinfo | None = None) -> real_dt.datetime:  # type: ignore[override]
            return at if tz is None else at.astimezone(tz)

    pinned_module = types.ModuleType("datetime")
    pinned_module.__dict__.update(real_dt.__dict__)
    pinned_module.datetime = _Pinned  # type: ignore[attr-defined]
    counter = iter(range(1 << 30))
    saved = sys.modules["datetime"], gateway.dt, uuid.uuid4
    sys.modules["datetime"], gateway.dt = pinned_module, pinned_module  # type: ignore[assignment]
    uuid.uuid4 = lambda: _seeded_uuid(f"{seed}#{next(counter)}")  # type: ignore[assignment]
    still = types.SimpleNamespace(**{**vars(time), "monotonic": lambda: MONOTONIC})

    async def in_time(received: Awaitable[Any], *, timeout: float) -> Any:
        return await received

    uploads = types.SimpleNamespace(wait_for=in_time,
                                    get_running_loop=lambda: types.SimpleNamespace(time=lambda: MONOTONIC))
    try:
        with ROUTING.fixture_catalog(at), patched(storage_gcp_io, "time", still), \
                patched(routing_state, "time", still), patched(request_body_limit, "asyncio", uploads):
            yield
    finally:
        sys.modules["datetime"], gateway.dt, uuid.uuid4 = saved  # type: ignore[assignment]


@contextlib.contextmanager
def given_ids(ids: dict[str, str]) -> Iterator[None]:
    """The route mints exactly these: the authorization id, the reservation
    id (the leased insert's), and the idempotency key when none is presented."""
    minted = uuid.UUID(ids["minted_idempotency_key"])
    reservation = uuid.UUID(ids["reservation_id"])
    with patched(gateway, "_new_gateway_authorization_id", lambda: ids["authorization_id"]), \
            patched(gateway, "uuid", types.SimpleNamespace(uuid4=lambda: minted)), \
            patched(storage_gcp, "uuid", types.SimpleNamespace(uuid4=lambda: reservation)), \
            patched(fastpath_marks, "uuid", types.SimpleNamespace(uuid4=lambda: reservation)):
        yield


class _Recorder:
    """The fingerprints the route computed, and the exact JSON each hashed."""

    def __init__(self, then: Callable[[], None] | None = None) -> None:
        self.seen: list[tuple[str, str]] = []
        self.then = then

    def __call__(self, **kwargs: Any) -> str:
        tap = _JsonTap()
        with patched(gateway, "json", tap):
            fingerprint = _REAL_FINGERPRINT(**kwargs)
        (material,) = tap.encoded
        if hashlib.sha256(material.encode()).hexdigest() != fingerprint:
            raise AssertionError("the tapped material is not what the route hashed")
        self.seen.append((fingerprint, material))
        if self.then is not None:
            self.then()
        return fingerprint


class _JsonTap:
    def __init__(self) -> None:
        self.encoded: list[str] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(json, name)

    def dumps(self, *args: Any, **kwargs: Any) -> str:
        encoded = json.dumps(*args, **kwargs)
        self.encoded.append(encoded)
        return encoded


_REAL_FINGERPRINT = gateway._gateway_authorize_fingerprint
_REAL_TRANSACTION = storage_gcp.run_in_transaction_with_retry
_REAL_ADDITIONS = async_settle_service.authorize_additions
gateway_timing.perf_counter = lambda: 100.0  # data.timing's milliseconds are 0


def scope_of(workspace_id: str, key_hash: str, idempotency_key: str) -> str:
    return f"{workspace_id}#{key_hash}#{hashlib.sha256(idempotency_key.encode()).hexdigest()}"


# ------------------------------------------------------------------ world --

# The harness's policy: the edge policy's inputs (published as §4's body)
# and the two settings records_durable folds together.
DEFAULT_POLICY: dict[str, Any] = {
    "fastpath_pilot_enabled": True,
    "fastpath_pilot_workspaces": [COHORT_WS],
    "fastpath_pilot_regions": ["us-central1"],
    "settle_outbox_enabled": True,
    "activity_outbox_enabled": True,
    "stage_d": {
        "eligibility_enabled": True, "heartbeat_enabled": True,
        "require_heartbeat_declaration": False, "pilot_workspaces": [COHORT_WS],
    },
    "accepted_image_digests": [DIGEST],
    "gateway_authorize_max_in_flight_per_key": 4,
    "monitor_key": False,
    "async_settle_shadow_policy": "",
    "async_settle_shadow_workspaces": [],
    "configured_regions": list(REGIONS),
    "primary_region": PRIMARY_REGION,
    "multi_region_enabled": True,
}
# The async-settle facts the edge policy publishes (§3.4 of the G15 design).
# authorize_cases_v1.json's world has none: no ticket authority, admission
# off, a typed store. The async file's default is a runtime that can issue
# tickets, admission off and the edge's async switch on.
NO_ASYNC_AUTHORITY: dict[str, bool] = {
    "admission_enabled": False, "edge_decide": False, "ticket_authority": False, "typed_records": True,
}
# Admission on for every workspace, the cohort's (a fast-path pilot
# workspace) included through the overlap list (G15 section 4.5).
OVERLAP_ADMISSION: dict[str, Any] = {"admission_enabled": True, "fastpath_overlap_workspaces": [COHORT_WS]}
# All mode (docs/design/fast-admission-widening.md sections 1 and 9.1): the
# pilot covers every workspace, the explicit list empty, its switch copy
# enabling the cohort's workspace (_run_case). With admission on and no
# async pilot set, admission covers the cohort workspace too, and Python
# answers a request its pilot leased as with admission off
# (async_settle_admits_request); with the edge's leased-answer switch on,
# the policy says so (async_settle.edge_leased).
ALL_MODE: dict[str, Any] = {"fastpath_pilot_all": True, "fastpath_pilot_exclude": [], "fastpath_pilot_workspaces": []}
LEASED_ADMISSION: dict[str, Any] = {"admission_enabled": True, "edge_leased": True}
ASYNC_POLICY: dict[str, Any] = {
    **DEFAULT_POLICY,
    "async_settle": {"admission_enabled": False, "edge_decide": True, "ticket_authority": True,
                     "typed_records": True},
}
# The edge's streams (docs/design/fast-admission-streams.md section 5.4):
# the three switches fastpath_edge_streams needs, and the async-settle object
# the publisher always carries, whose typed_records is Stage D's
# settlement_backend (the cases' world is a typed store).
STREAMS_POLICY: dict[str, Any] = {
    "fastpath_pilot_streams": True, "fastpath_edge_streams": True, "reap_snapshot_booking_enabled": True,
    "async_settle": NO_ASYNC_AUTHORITY,
}
DEFAULT_KEY: dict[str, Any] = {
    "hash": "key_e2_cohort", "name": "cohort", "disabled": False, "expires_at": None,
    "scopes": [], "app_id": "", "federated_home": "", "limit_microdollars": None,
    "limit_daily_microdollars": None, "limit_weekly_microdollars": None,
    "limit_monthly_microdollars": None, "budget_strict": False, "budget_alert_only": False,
    "include_byok_in_limit": True, "tags": {},
}
DEFAULT_WORLD: dict[str, Any] = {
    "workspace": {"id": COHORT_WS, "billing_pause_causes": [], "federated_home": "", "deleted": False},
    "credit_micro": 50_000_000,
    "key": DEFAULT_KEY,
    "boot": {"kid": BOOT_KID, "verified": True, "image_digest": DIGEST, "declares_usage_heartbeat": True},
    "byok_providers": [],
    "broadcast_destinations": 0,
}


def _raw_key(key_hash: str) -> str:
    # The key's secret, derived from its synthetic id; never written out.
    return f"e2-p1-synthetic-raw-key:{key_hash}"


def lookup_hash(key_hash: str) -> str:
    return hashlib.sha256(_raw_key(key_hash).encode()).hexdigest()


_TICKET_KEY_FILE: list[str] = []


def ticket_key_file() -> str:
    """The TEST ticket key as the PEM file load_runtime reads, written once
    per process to a private temporary directory, removed at exit (the path
    is in no file)."""
    if not _TICKET_KEY_FILE:
        pem = Ed25519PrivateKey.from_private_bytes(TICKET_SEED).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        directory = tempfile.mkdtemp(prefix="authorize-vectors-")
        atexit.register(shutil.rmtree, directory, True)
        path = Path(directory) / "async-settle-ticket.pem"
        path.write_bytes(pem)
        _TICKET_KEY_FILE.append(str(path))
    return _TICKET_KEY_FILE[0]


def async_settle_of(policy: dict[str, Any]) -> dict[str, Any]:
    """The case's async-settle facts: the four booleans, and optionally
    admission_workspaces, the async-settle pilot set (absent: empty),
    fastpath_overlap_workspaces, the fast-path workspaces admission still
    covers (absent: none; the cohort workspace is a fast-path one, G15
    section 4.5), fastpath_reserved_workspaces, all mode's reserved list
    (widening section 9.1; absent: none), and edge_leased, the leased-answer
    switch fastpath_edge_async_leased (absent: off). The policy publishes
    what they decide, as the publisher does (admission_workspaces and
    edge_leased): the overlap list only as the overlap workspaces admission
    covers, and only with the switch."""
    return policy.get("async_settle", NO_ASYNC_AUTHORITY)


def settings_for(policy: dict[str, Any], key: dict[str, Any]) -> Settings:
    stage_d = policy["stage_d"]
    facts = async_settle_of(policy)
    return Settings(
        _env_file=None,
        # Every async-settle setting, pinned (the environment and a .env must
        # not change what an async-v1 authorize answers): admission is the
        # pair below; ticket authority is a mounted TEST key and epoch 1, or
        # neither; the journal region is primary_region; the edge's switch.
        async_settle_enabled=facts["admission_enabled"],
        async_settle_decide_route=facts.get("decide_route", False),
        async_settle_image_input=facts.get("image_input", False),
        async_settle_activity=False,
        fastpath_edge_hosted_decide="on" if policy.get("fastpath_edge_hosted_decide", False) else "off",
        async_settle_negotiation_regions=facts.get("negotiation_regions", ""),
        async_settle_protection=facts["admission_enabled"],
        async_settle_pilot_workspaces=",".join(facts.get("admission_workspaces", ())),
        async_settle_fastpath_overlap_workspaces=",".join(facts.get("fastpath_overlap_workspaces", ())),
        async_settle_fastpath_reserved_workspaces=",".join(facts.get("fastpath_reserved_workspaces", ())),
        fastpath_edge_async_leased=facts.get("edge_leased", False),
        async_settle_pilot_cap_micro=0,
        async_settle_ticket_ttl_seconds=300,
        async_settle_ticket_kid=TICKET_KID,
        async_settle_ticket_issuer=TICKET_ISSUER,
        async_settle_ticket_audience=TICKET_AUDIENCE,
        async_settle_ticket_private_key_file=ticket_key_file() if facts["ticket_authority"] else "",
        async_settle_authority_epoch=1 if facts["ticket_authority"] else 0,
        speculation_shadow_kid="",
        speculation_shadow_private_key_file="",
        fastpath_edge_decide_async=facts["edge_decide"],
        environment="test",
        service_surface="internal",
        internal_gateway_token=INTERNAL_TOKEN,
        regions=",".join(policy["configured_regions"]),
        primary_region=policy["primary_region"],
        multi_region_enabled=policy["multi_region_enabled"],
        auto_model_order="",
        # No signed digest policy to fetch: the accepted digests are the
        # policy's own (the break-glass list). The ingress rate-limit
        # backstop, which counts every request this process sends, is off.
        trust_gcp_release_url="",
        trust_gcp_release_fallback_urls="",
        rate_limit_ip_per_window=1_000_000_000,
        rate_limit_internal_per_window=1_000_000_000,
        fastpath_pilot_enabled=policy["fastpath_pilot_enabled"],
        fastpath_pilot_workspaces=",".join(policy["fastpath_pilot_workspaces"]),
        fastpath_pilot_regions=",".join(policy["fastpath_pilot_regions"]),
        # All mode (docs/design/fast-admission-widening.md sections 1 and
        # 9.1), off unless the case's policy names it; it requires the typed
        # Spanner store, which the cases' fake is, and its switch copy enables
        # the case's workspace (_run_case).
        fastpath_pilot_all=policy.get("fastpath_pilot_all", False),
        fastpath_pilot_exclude=",".join(policy.get("fastpath_pilot_exclude", ())),
        **({"storage_backend": "spanner-clickhouse"} if policy.get("fastpath_pilot_all") else {}),
        settle_outbox_enabled=policy["settle_outbox_enabled"],
        stage_d_eligibility_enabled=stage_d["eligibility_enabled"],
        stage_d_heartbeat_enabled=stage_d["heartbeat_enabled"],
        stage_d_require_heartbeat_declaration=stage_d["require_heartbeat_declaration"],
        stage_d_pilot_workspace_ids=",".join(stage_d["pilot_workspaces"]),
        spend_lease_accepted_gcp_image_digests=",".join(policy["accepted_image_digests"]),
        gateway_authorize_max_in_flight_per_key=policy["gateway_authorize_max_in_flight_per_key"],
        synthetic_monitor_api_key=_raw_key(key["hash"]) if policy["monitor_key"] else None,
        async_settle_shadow_policy=policy["async_settle_shadow_policy"],
        async_settle_shadow_workspaces=",".join(policy["async_settle_shadow_workspaces"]),
        # The three switches the edge policy's fastpath_edge_streams needs
        # (docs/design/fast-admission-streams.md section 5.4), off unless the
        # case's policy names them.
        fastpath_pilot_streams=policy.get("fastpath_pilot_streams", False),
        fastpath_edge_streams=policy.get("fastpath_edge_streams", False),
        reap_snapshot_booking_enabled=policy.get("reap_snapshot_booking_enabled", False),
        # A stream's ceiling beside its hold (docs/design/fast-admission-streams.md
        # section 12.4, PR 4), off unless the case's policy names it.
        fastpath_stream_ceiling=policy.get("fastpath_stream_ceiling", False),
        # Whether a strict key with no limit may stream on a lease (docs/
        # design/fast-admission-e2-strict-keys.md section 10), off unless the
        # case's policy names it.
        fastpath_strict_streams=policy.get("fastpath_strict_streams", False),
        # Whose settles and stream heartbeats are marked (docs/design/
        # fast-admission-terminals.md sections 4.1 and 5.2), nobody's unless
        # the case's policy names a workspace or a percent.
        fastpath_settle_mark_workspaces=",".join(policy.get("fastpath_settle_mark_workspaces", ())),
        fastpath_settle_mark_percent=policy.get("fastpath_settle_mark_percent", 0),
        fastpath_heartbeat_mark_workspaces=",".join(policy.get("fastpath_heartbeat_mark_workspaces", ())),
        fastpath_heartbeat_mark_percent=policy.get("fastpath_heartbeat_mark_percent", 0),
        fastpath_not_streaming_percent=policy.get("fastpath_not_streaming_percent", 0),
        fastpath_messages_percent=policy.get("fastpath_messages_percent", 0),
        fastpath_heartbeat_fields=any(name in policy for name in HEARTBEAT_MARK_MEMBERS),
        fastpath_heartbeat_rules=any(name in policy for name in HEARTBEAT_MARK_MEMBERS),
        fastpath_marked_heartbeats=any(name in policy for name in HEARTBEAT_MARK_MEMBERS),
        fastpath_full_record=any(
            name in policy
            for name in (*SETTLE_MARK_MEMBERS, *HEARTBEAT_MARK_MEMBERS, *NOT_STREAMING_MARK_MEMBERS, *MESSAGES_MARK_MEMBERS)
        ),
        fastpath_marked_settles=any(
            name in policy
            for name in (*SETTLE_MARK_MEMBERS, *HEARTBEAT_MARK_MEMBERS, *NOT_STREAMING_MARK_MEMBERS, *MESSAGES_MARK_MEMBERS)
        ),
        fastpath_settle_followups=any(
            name in policy
            for name in (*SETTLE_MARK_MEMBERS, *HEARTBEAT_MARK_MEMBERS, *NOT_STREAMING_MARK_MEMBERS, *MESSAGES_MARK_MEMBERS)
        ),
    )


def edge_policy_body(policy: dict[str, Any], key: dict[str, Any], at: real_dt.datetime) -> dict[str, Any]:
    """§4's body for this policy, issued ten seconds before the instant."""
    settings = settings_for(policy, key)
    issued_at = int(at.timestamp()) - 10
    # The async file's body carries §3.4's object: the two settings as the
    # publisher reads them, the two runtime facts as the case's world has
    # them (_run_case checks them against the app and store it builds).
    # authorize_cases_v1.json's body predates it and is left as it is.
    async_settle = {"async_settle": {
        "admission_enabled": settings.async_settle_admission_enabled,
        "edge_decide": settings.fastpath_edge_decide_async,
        "ticket_authority": policy["async_settle"]["ticket_authority"],
        "typed_records": policy["async_settle"]["typed_records"],
        # The pilot set and the excluded fast-path workspaces as the
        # publisher writes them: only with admission on.
        **admission_workspaces(settings),
        **{name: policy["async_settle"][name] for name in ("edge_tickets", "edge_ticket_workspaces")
           if name in policy["async_settle"]},
        # The leased-answer members as the publisher writes them: only with
        # the switch and admission on.
        **edge_leased(settings),
        **({"decide_route": True}
           if settings.fastpath_edge_hosted_decide in ("shadow", "on") and settings.async_settle_decide_route else {}),
        **({"image_input": True} if settings.async_settle_image_input else {}),
    }} if "async_settle" in policy else {}
    return {
        **async_settle,
        "v": 1, "kind": "tr-edge-policy", "plane": dict(PLANE),
        "issued_at": issued_at, "not_after": issued_at + 60, "refresh_at": issued_at + 15,
        "accepted_image_digests": sorted(settings.stage_d_accepted_gcp_digests),
        "stage_d": {
            "eligibility_enabled": settings.stage_d_eligibility_enabled,
            "heartbeat_enabled": settings.stage_d_heartbeat_enabled,
            "require_heartbeat_declaration": settings.stage_d_require_heartbeat_declaration,
            "pilot_workspaces": sorted(settings.stage_d_pilot_workspaces),
        },
        "records_durable": policy["settle_outbox_enabled"] and policy["activity_outbox_enabled"],
        "fastpath_pilot_enabled": settings.fastpath_pilot_enabled,
        "fastpath_pilot_workspaces": sorted(settings.fastpath_pilot_workspace_ids),
        "fastpath_pilot_regions": sorted(settings.fastpath_pilot_region_ids),
        # Optional, together: only in all mode, as the publisher writes them.
        **({"fastpath_pilot_all": True, "fastpath_pilot_exclude": sorted(settings.fastpath_pilot_exclude_ids)}
           if settings.fastpath_pilot_all else {}),
        "gateway_authorize_max_in_flight_per_key": settings.gateway_authorize_max_in_flight_per_key,
        "monitor_lookup_hash": lookup_hash(key["hash"]) if policy["monitor_key"] else None,
        "async_settle_shadow_policy": settings.async_settle_shadow_policy,
        "async_settle_shadow_workspaces": sorted(settings.async_settle_shadow_workspace_ids),
        "configured_regions": list(configured_regions(settings)),
        "primary_region": settings.primary_region,
        "multi_region_enabled": settings.multi_region_enabled,
        "internal_models": internal_models(),
        # Optional: only when the publisher would carry them.
        **({"fastpath_edge_streams": True} if edge_streams_on(settings) else {}),
        **({"fastpath_edge_hosted_decide": True} if settings.fastpath_edge_hosted_decide == "on" else {}),
        **({"fastpath_stream_ceiling": True} if settings.fastpath_stream_ceiling else {}),
        **({"fastpath_strict_streams": True} if settings.fastpath_strict_streams else {}),
        **settle_marks(settings),
        **heartbeat_marks(settings),
        **not_streaming_marks(settings),
        **messages_marks(settings),
    }


def build_world(world: dict[str, Any], policy: dict[str, Any]) -> tuple[Any, Any]:
    store, database = make_fake_store(
        request_record_write_mode="typed" if async_settle_of(policy)["typed_records"] else "legacy",
        operational_analytics_outbox_enabled=policy["activity_outbox_enabled"],
        generation_records_enabled=True,
        analytics_outbox_enabled=True,
    )
    spec = world["workspace"]
    workspace = Workspace(
        id=spec["id"], name="E2 vectors", owner_user_id="user_e2", created_at="2026-10-01T00:00:00Z",
        deleted=spec["deleted"], billing_pause_causes=list(spec["billing_pause_causes"]),
        federated_home=spec["federated_home"],
    )
    store._write_entity("workspace", workspace.id, workspace)
    store._write_entity("credit", workspace.id, CreditAccount(workspace_id=workspace.id))
    database.typed.setdefault(CREDIT_BALANCE_TABLE, {})[(workspace.id, 0)] = {
        "workspace_id": workspace.id, "shard": 0, "total_credits": world["credit_micro"],
        "total_usage": 0, "reserved": 0, "in_debt": False, "trust_tier": 3, "trust_latched_at": None,
        "billing_pause_causes": [], "source_updated_at": None, "updated_at": None,
        **world.get("credit_row", {}),
    }
    key = world["key"]
    with patched(storage_gcp_keys, "new_key_id", lambda: key["hash"]), \
            patched(storage_gcp_keys, "new_hash_salt", lambda: SALT):
        _raw, created = store.api_keys.create(
            workspace_id=workspace.id, name=key["name"], creator_user_id="user_e2",
            raw_key=_raw_key(key["hash"]), expires_at=key["expires_at"], scopes=key["scopes"] or None,
            app_id=key["app_id"], limit_microdollars=key["limit_microdollars"],
            limit_daily_microdollars=key["limit_daily_microdollars"],
            limit_weekly_microdollars=key["limit_weekly_microdollars"],
            limit_monthly_microdollars=key["limit_monthly_microdollars"],
            budget_strict=key["budget_strict"], budget_alert_only=key["budget_alert_only"],
            include_byok_in_limit=key["include_byok_in_limit"], tags=dict(key["tags"]),
        )
    # The stored key as the case gives it, created at a fixed instant.
    store._write_entity("api_key", created.hash, dataclasses.replace(
        created, disabled=key["disabled"], federated_home=key["federated_home"],
        created_at=(gateway.dt.datetime.now(real_dt.UTC).isoformat() if key["federated_home"]
                    else "2026-10-01T00:00:00Z"),
        # A shard count the store would refuse to create (a strict key with
        # two shards, which a reshard that failed after its commit could
        # leave), written behind its back.
        **({"usage_shard_count": key["usage_shard_count"]} if "usage_shard_count" in key else {}),
    ))
    # A strict key's counter row as the case gives it: "missing" removes
    # shard 0 (Python's strict reserve then answers KEY_MISSING), a mapping
    # changes its mirrored limits behind the entity's back
    # (docs/design/fast-admission-e2-strict-keys.md section 7).
    if key["limit_microdollars"] is not None and not key["budget_strict"] and key.get("usage_shard_count", 1) > 1:
        # A capped key with several usage shards: a row for each, the cap
        # split over them by the store's own partition, as a reshard leaves a
        # key nothing has spent on (docs/design/key-usage-row-sharding.md).
        shards = key["usage_shard_count"]
        base = database.typed[KEY_LIMIT_TABLE][(created.hash, 0)]
        limits = partition_key_limit(
            key["limit_microdollars"], usage_parts=[0] * shards, byok_usage_parts=[0] * shards,
            reserved_parts=[0] * shards, include_byok=bool(key["include_byok_in_limit"]),
        )
        for shard in range(shards):
            database.typed[KEY_LIMIT_TABLE][(created.hash, shard)] = {**base, "shard": shard, "limit_micro": limits[shard]}
    # A capped key's shard 0 takes the same changes: its usage, its BYOK
    # usage, Python's holds, or a limit the entity does not carry
    # (docs/design/fast-admission-e2-soft-caps.md section 7).
    row_change = world.get("key_limit_row")
    if row_change == "missing":
        del database.typed[KEY_LIMIT_TABLE][(created.hash, 0)]
    elif row_change is not None:
        database.typed[KEY_LIMIT_TABLE][(created.hash, 0)].update(row_change)
    boot = world["boot"]
    if boot is not None:
        store._write_entity(GATEWAY_BOOT_KIND, boot["kid"], GatewayBoot(
            kid=boot["kid"], jwk=BOOT_JWK, approved=True, verified=boot["verified"],
            image_digest=boot["image_digest"], attestation_kind="gcp",
            registered_at="2026-10-18T23:00:00Z", declares_usage_heartbeat=boot["declares_usage_heartbeat"],
        ))
    for provider in world["byok_providers"]:
        store.upsert_byok_provider(
            workspace_id=workspace.id, provider=provider, secret_ref=f"ref-e2-{provider}", key_hint=None,
        )
    for index in range(world["broadcast_destinations"]):
        store.create_broadcast_destination(
            workspace_id=workspace.id, type="webhook", name=f"e2-{index}",
            endpoint=f"https://broadcast-{index}.example.invalid/hook",
        )
    configure_store(store)
    return store, database


def stored(database: Any, world: dict[str, Any]) -> dict[str, Any]:
    """The world as Go reads it: entity bodies, credit rows, ids, facts."""
    key, workspace_id = world["key"], world["workspace"]["id"]

    def body(kind: str, entity_id: str) -> str | None:
        row = database.rows.get((kind, entity_id))
        return row.body if row is not None else None

    def ids(kind: str) -> list[str]:
        return sorted(eid for (row_kind, eid) in database.rows if row_kind == kind and eid.startswith(f"{workspace_id}#"))

    credit_rows = [
        {"shard": row["shard"], "in_debt": bool(row.get("in_debt")), "trust_tier": row.get("trust_tier") or 0,
         "trust_latched": row.get("trust_latched_at") is not None,
         "billing_pause_causes": list(row.get("billing_pause_causes") or [])}
        for (candidate, _shard), row in sorted(database.typed[CREDIT_BALANCE_TABLE].items())
        if candidate == workspace_id
    ]
    # BYOK entities are kind "byok" (storage_gcp.py's auth-context query and
    # get_byok_providers), the kind Go's key-context read ranges over.
    byok, broadcast = ids("byok"), ids("broadcast_destination_by_workspace")
    spec = world["workspace"]
    causes = sorted(set(spec["billing_pause_causes"]).union(*(row["billing_pause_causes"] for row in credit_rows)))
    key_body, workspace_body = body("api_key", key["hash"]), body("workspace", workspace_id)
    # A strict key's tr_key_limit shard 0 as Python's strict reserve reads
    # it, and as the edge's key-context read reads it with the key
    # (store.StrictKeyLimit): its four mirrored limits, null when the row is
    # missing. Recorded for strict keys alone, the only keys it is read for.
    strict_row: dict[str, Any] = {}
    if key["budget_strict"]:
        row = database.typed.get(KEY_LIMIT_TABLE, {}).get((key["hash"], 0))
        strict_row = {"key_limit_row": None if row is None else {
            column: row.get(column) for column in ("limit_micro", "day_limit_micro", "week_limit_micro",
                                                   "month_limit_micro")
        }}
    # A capped key's tr_key_limit rows, every shard, as the edge's cap check
    # reads them for each request (store.ReadKeyCap): the columns Python's
    # reserve computes a row's room from, and each window's usage, start and
    # mirrored limit. Recorded for keys with a lifetime cap that are not
    # strict, the only keys the check is made for, as the rows stood before
    # the case's request.
    cap_rows: dict[str, Any] = {}
    if key["limit_microdollars"] is not None and not key["budget_strict"]:
        cap_rows = {"key_cap_rows": [
            {
                "shard": shard,
                **{column: row.get(column) for column in ("limit_micro", "usage", "byok_usage", "reserved",
                                                           "include_byok")},
                **{f"{prefix}_{column}": row.get(f"{prefix}_{column}")
                   for prefix in ("day", "week", "month") for column in ("usage", "limit_micro")},
                **{f"{prefix}_start_us": _us(row.get(f"{prefix}_start")) for prefix in ("day", "week", "month")},
            }
            for (candidate, shard), row in sorted(database.typed.get(KEY_LIMIT_TABLE, {}).items())
            if candidate == key["hash"]
        ]}
    return {
        **strict_row,
        **cap_rows,
        "key": {"lookup_body": body("api_key_lookup", lookup_hash(key["hash"])), "key_body": key_body},
        "workspace": {"body": workspace_body, "credit_rows": credit_rows},
        "byok_entity_ids": byok,
        "broadcast_pointer_ids": broadcast,
        "facts": {
            "key": key_facts(key, workspace_id, key_body),
            "workspace": {
                "workspace_id": workspace_id, "missing": workspace_body is None, "pause_causes": causes,
                "in_debt": any(row["in_debt"] for row in credit_rows),
                "trust_tier": min(0 if row["trust_latched"] else row["trust_tier"] for row in credit_rows),
                "federated": bool(spec["federated_home"]), "deleted": spec["deleted"],
                "byok_slugs": sorted(eid.split("#", 1)[1] for eid in byok),
                "broadcast_pointer": bool(broadcast),
            },
        },
    }


def key_facts(key: dict[str, Any], workspace_id: str, key_body: str | None) -> dict[str, Any]:
    """§8.1's KeyFacts, the reasons in Python's order, by Python's predicates.

    Tags are the stored body's, in its order (json_body sorts the keys, and
    Python merges what it decodes from there): an object's entries, none
    for anything else (merge_tags counts it absent), and usable only when
    every entry is a string pair of printable ASCII (§6)."""
    reasons = (
        ("disabled", key["disabled"]),
        ("expired", is_api_key_expired(key["expires_at"])),
        ("scope", bool(key["scopes"]) and SCOPE_INFERENCE not in key["scopes"]),
        ("federated", bool(key["federated_home"])),
        ("app", bool(key["app_id"])),
        ("key_cap", key["limit_microdollars"] is not None),
        # Enforcing windows, then alert-only ones (enforced_window_limits {}).
        ("key_window", bool(enforced_window_limits(types.SimpleNamespace(**key)))),
        ("key_window_alert", bool(key_window_limits(types.SimpleNamespace(**key)))),
        ("budget_strict", key["budget_strict"]),
    )
    reason = next((name for name, holds in reasons if holds), "")
    stored_tags = json.loads(key_body).get("tags", {}) if key_body is not None else {}
    tags = stored_tags if isinstance(stored_tags, dict) else {}
    return {
        "lookup_hash": lookup_hash(key["hash"]), "eligible": not reason, "reason": reason,
        "hash": key["hash"], "workspace_id": workspace_id, "expires_at_us": _us(key["expires_at"]),
        "tags": [[k, v] for k, v in tags.items()],
        "tags_usable": all(isinstance(v, str) and _printable_ascii(k) and _printable_ascii(v) for k, v in tags.items()),
    }


def sign(body: bytes) -> str:
    return b64url_encode(BOOT_KEY.sign(boot_auth_digest("POST", PATH, body)))


def boot_headers(mode: str, body: bytes) -> list[list[str]]:
    if mode == "absent":
        return []
    if mode == "signed":
        return [["x-tr-boot-auth", f"kid={BOOT_KID},sig={sign(body)}"]]
    if mode == "bad_signature":
        return [["x-tr-boot-auth", f"kid={BOOT_KID},sig={sign(body + b' ')}"]]
    if mode == "unknown_kid":
        return [["x-tr-boot-auth", f"kid=boot-e2-unknown,sig={sign(body)}"]]
    if mode == "malformed":
        return [["x-tr-boot-auth", f"kid={BOOT_KID}"]]
    if mode == "repeated":
        header = ["x-tr-boot-auth", f"kid={BOOT_KID},sig={sign(body)}"]
        return [header, list(header)]
    raise ValueError(mode)


# ------------------------------------------------------------------- run --

class _App:
    """The app over httpx's ASGI transport, driven by one event loop: no
    lifespan (so no background loop touches the store) and no thread hop
    per request beyond the route's own. An unhandled error is the app's
    500, as a server answers it."""

    _loop = asyncio.new_event_loop()

    def __init__(self, settings: Settings) -> None:
        app = create_app(settings, configure_store_arg=False, init_observability=False)
        self.app = app
        self._client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://testserver",
        )

    def post(self, path: str, *, content: bytes, headers: list[tuple[bytes, bytes]]) -> httpx.Response:
        return self._loop.run_until_complete(self._client.post(path, content=content, headers=headers))


_APPS: dict[str, _App] = {}


def _client(settings: Settings) -> _App:
    """One app per distinct settings (an app is built over its settings)."""
    cache_key = settings.model_dump_json()
    if cache_key not in _APPS:
        _APPS[cache_key] = _App(settings)
    return _APPS[cache_key]


def request_body(request: dict[str, Any]) -> str:
    """The body as sent: a body_expand replaces its marker, once, with
    count repeats of repeat (so a 4 MiB body is a line, not 4 MiB)."""
    expand = request.get("body_expand")
    if expand is None:
        return request["body"]
    return request["body"].replace(expand["marker"], expand["repeat"] * expand["count"], 1)


def send(client: _App, request: dict[str, Any]) -> Any:
    return client.post(request["path"], content=request_body(request).encode(),
                       headers=[(name.encode(), value.encode()) for name, value in request["headers"]])


@contextlib.contextmanager
def front_door(answers: dict[str, Any] | None) -> Iterator[_Door]:
    """The pilot's front door: one fake answering ``answers``, or none
    reachable (``None``)."""
    door = _Door({"/v1/authorize": dict(answers or {}), "/v1/refund": dict(REFUND_WON)})
    transport = _transport({FRONT_DOOR: door}, down=frozenset() if answers is not None else {FRONT_DOOR})
    with patched(gateway, "_fastpath_client", fd.FrontDoorClient(
        # The budget is real time, whatever the clock says, so it is a hang's alone.
        lambda _budget: (FRONT_DOOR,), timeout_seconds=120.0, clock=lambda: 0.0, transport=transport,
    )):
        yield door


@contextlib.contextmanager
def leased_insert(insert: str) -> Iterator[None]:
    """The leased insert's commit: as it is; applied, or not, with its answer
    lost to a deadline, which Python resolves by reading back; or refused
    with nothing applied. Go classifies a refusal by its code and how many
    times its callback ran (§8.4, store.ClassifyInsert): invalid_argument
    (InvalidArgument, the callback run once) proves nothing applied, Go's
    `Failed`; failed_precondition (FailedPrecondition, run once: possibly a
    re-sent commit's answer) and aborted (Aborted once the client's re-runs
    are spent, run more than once) prove nothing, Go's `Unknown`, which reads
    back, finds no row and answers decision 1's 503.

    Python classifies by whether a run of the callback finished its
    statements, so that a commit could have been sent: before one has, a
    failure proves nothing applied and the route gives the hold back; after,
    it reads back. So the cases whose commit was sent (aborted, and a lost
    answer applied or not) run the statements first, on a transaction that
    is never committed unless the case says the commit applied; the
    refusals Go cannot resolve without a read stay statement failures in
    Python (failed_precondition is answered below with Python's 503 for the
    same request)."""
    if insert == "inserted":
        yield
        return

    def lost(database: Any, txn: Any, **kwargs: Any) -> Any:
        if kwargs.get("transaction_tag") != "tr_authorize_leased":
            return _REAL_TRANSACTION(database, txn, **kwargs)
        # Refused before a commit could be sent (the statements never
        # returned): nothing applied, in Python's terms, whatever the code.
        if insert == "invalid_argument":
            raise InvalidArgument("the statements were refused; no commit was sent")
        if insert == "failed_precondition":
            raise FailedPrecondition("the statements were refused; no commit was sent")
        if insert == "aborted":
            txn(_FakeTransaction(database))
            raise Aborted("the commit lost its retries; nothing applied")
        if insert == "unknown_landed":
            _REAL_TRANSACTION(database, txn, **kwargs)
        else:
            txn(_FakeTransaction(database))
        raise DeadlineExceeded("the commit's answer was lost")

    with patched(storage_gcp, "run_in_transaction_with_retry", lost):
        yield


def _error(body: str) -> dict[str, Any]:
    """An error body's error object; {} for one that is not JSON (a bare 500)."""
    try:
        return json.loads(body).get("error") or {}
    except ValueError:
        return {}


def _eol(answer: dict[str, Any]) -> str:
    """An owner end of life as Python reads it: at most microseconds."""
    text = answer.get("EndOfLife", END_OF_LIFE)
    return re.sub(r"(\.\d{6})\d+", r"\1", text)


def _authorization_row(row: dict[str, Any]) -> dict[str, Any]:
    """The authorization's columns as the insert wrote them, its mark only when
    it has one. Its lease's id is left out: the edge has it from the admission,
    and the store's own tests hold it."""
    written = {k: v for k, v in row.items() if k != "lease_id" and (k != "lease_mark" or v is not None)}
    return _row_timestamps(written, ("created_at", "terminal_at", "started_at", "heartbeat_at"))


def _row_timestamps(row: dict[str, Any], names: tuple[str, ...]) -> dict[str, Any]:
    return {f"{name}_us" if name in names else name: _us(value) if name in names else value
            for name, value in row.items()}


def _reservation_row(row: dict[str, Any]) -> dict[str, Any]:
    """The reservation's columns as the insert wrote them. created_at is the
    commit's timestamp (PENDING_COMMIT_TIMESTAMP(), §5), which has no value
    before the commit: the golden says so rather than name an instant."""
    if row["created_at"] != _SpannerModule.COMMIT_TIMESTAMP:
        raise AssertionError(f"the reservation's created_at is {row['created_at']!r}, not the commit's timestamp")
    written = {k: v for k, v in row.items() if k not in {"settled", "settled_usage_type", "actual_micro", "terminal_at"}}
    return {**_row_timestamps(written, ("expires_at",)), "created_at": RESERVATION_CREATED_AT}


def _session_key(world: dict[str, Any], body: dict[str, Any], region: str) -> tuple[str, str, str, str]:
    """The route's affinity session (gateway.py, ``rerank``): the key's hash,
    body.model, the region it chose and the cache affinity key."""
    return (world["key"]["hash"], body["model"], region, body["cache_affinity_key"])


def _seeded_routing_state(case: dict[str, Any], sessions: tuple[tuple[str, float], ...],
                          region: str | None) -> RoutingState:
    """A fresh process-local routing state (the route's is per process and
    seeded only by settle), remembering each (endpoint, age in seconds) under
    the case's session. ``rank`` reads the pinned monotonic clock, so an age past
    600 s is an expired session."""
    state = RoutingState()
    if sessions:
        body = json.loads(case["request"]["body"])
        assert region is not None
        for endpoint_id, age in sessions:
            state.remember(_session_key(case["_world"], body, region), endpoint_id, now=MONOTONIC - age)
    return state


def run_case(case: dict[str, Any]) -> dict[str, Any]:
    if case["_affinity"] is None:
        return {k: v for k, v in _run_case(case, ()).items() if k not in ("_models", "_async")}
    # A cache affinity key: Python's order with no session (the cold order,
    # which Go composes) and then with the case's sessions remembered.
    cold = _run_case(case, ())
    if cold["expect"]["outcome"] != "answer":
        raise AssertionError(f"{case['name']}: an affinity case Python did not answer: {cold['expect']}")
    data = json.loads(cold["expect"]["response"])["data"]
    warm = _run_case(case, case["_affinity"], region=data["region"])
    if warm["expect"]["outcome"] != "answer":
        raise AssertionError(f"{case['name']}: a seeded affinity case Python did not answer: {warm['expect']}")
    cold_ids = [c["endpoint_id"] for c in data["route_candidates"]]
    warm_data = json.loads(warm["expect"]["response"])["data"]
    warm_ids = [c["endpoint_id"] for c in warm_data["route_candidates"]]
    # The class, or a refusal: Python's warm candidates must be rank's
    # re-rank of the cold order (provider.order and the sort partition
    # respected, the session's age too), with nothing but the first
    # candidate's members (and, with fallbacks off, the estimate) changed.
    affinity_class = affinity_rule.affinity_class(
        case["name"], json.loads(case["request"]["body"]), cold["expect"]["response"], warm["expect"]["response"],
        case["_affinity"], cold["_models"].__getitem__, (cold["_async"], warm["_async"]))
    for field in ("fingerprint", "fingerprint_material", "idempotency_scope", "decide_region"):
        if cold["expect"][field] != warm["expect"][field]:
            raise AssertionError(f"{case['name']}: the session changed {field}")
    expect = {**cold["expect"],
              "affinity": {"class": affinity_class, "sessions": [list(s) for s in case["_affinity"]],
                           **{field: cold["expect"][field] for field in
                              ("fingerprint", "fingerprint_material", "idempotency_scope", "decide_region")},
                           "response": warm["expect"]["response"], "cold_response": cold["expect"]["response"],
                           "timing": warm["expect"]["timing"], "cold_timing": cold["expect"]["timing"],
                           "candidates": warm_ids, "cold_candidates": cold_ids,
                           "estimate_microdollars": warm_data["estimated_cost_microdollars"],
                           "cold_estimate_microdollars": data["estimated_cost_microdollars"],
                           # The lease's hold (§5, "The two figures") in each run.
                           "reservation_microdollars": warm["expect"]["reservation_microdollars"],
                           "cold_reservation_microdollars": cold["expect"]["reservation_microdollars"]}}
    return {**{k: v for k, v in cold.items() if k not in ("expect", "_models", "_async")}, "expect": expect}


def python_async_additions(store: Any, call: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    """Python's own async additions for an answer: authorize_additions with
    the arguments the route passed it (the request, the body, typed,
    federated, replay, the price instant, the settings), the authorization
    Python wrote, read back from the store, and the answer's own candidates."""
    authorization = store.get_gateway_authorization(data["authorization_id"])
    if authorization is None:
        raise AssertionError(f"no authorization {data['authorization_id']} to read back")
    endpoints = [MODEL_ENDPOINTS[c["endpoint_id"]] for c in data["route_candidates"]]
    additions: dict[str, Any] = _REAL_ADDITIONS(**{**call, "authorization": authorization, "endpoints": endpoints})
    return additions


def _admission_admits(cache: Any, workspace: str, cap: int, **_: Any) -> bool:
    """async_settle_timing.eligible for a case whose admission admits: the
    runtime has an admission to ask, and it says yes."""
    if cache is None:
        raise AssertionError("an admitting case needs a runtime with an admission")
    return True


def _run_case(case: dict[str, Any], sessions: tuple[tuple[str, float], ...], *,
              region: str | None = None) -> dict[str, Any]:
    at = ROUTING._instant(case["_at"])
    world, policy = case["_world"], case["_policy"]
    with pinned(at, case["name"]), contextlib.ExitStack() as stack:
        if world["key"]["federated_home"]:
            directory = gateway.get_settings().model_copy(update={
                "federation_home_base_url": world["key"]["federated_home"],
                "federation_home_token": "vector-directory",
            })
            stack.enter_context(patched(gateway, "get_settings", lambda: directory))
        if policy.get("async_settle", {}).get("edge_tickets"):
            # Pin only these new cases' signing clock; existing vectors keep their bytes.
            stack.enter_context(patched(async_settle_service, "time",
                                        types.SimpleNamespace(**{**vars(time), "time": lambda: at.timestamp()})))
        if case["_admits"]:
            # The admission's verdict alone: what it reads (the drain's health
            # record, the workspace's rows) is no input of the edge's. With it
            # true Python signs an eligible ticket and its 200 carries
            # invocation_nonce beside async_eligible true, which the enclave
            # checks against the ticket's before it binds async settlement.
            stack.enter_context(patched(async_settle_service.timing, "eligible", _admission_admits))
        for model, endpoint in (_catalog_addition(model_id) for model_id in case["_catalog"]):
            MODELS[model.id] = model
            MODEL_ENDPOINTS[endpoint.id] = endpoint
        if "async_settle" in policy:
            # The async file's catalog: the fixture's plus its routes, as the
            # snapshot in its header is compiled (async_snapshot_inputs).
            for async_model in ASYNC_MODELS:
                MODELS[async_model.id] = async_model
            for async_endpoint in ASYNC_ENDPOINTS:
                MODEL_ENDPOINTS[async_endpoint.id] = async_endpoint
        # A key with several usage shards has its rows tried in an order
        # the store draws at random (SystemRandom): shard order here, so a
        # case's answer and rows do not depend on the draw. A key with one
        # shard, every case but the two-shard ones, never reaches the draw.
        draw = storage_gcp.randomized_credit_shards
        stack.enter_context(patched(storage_gcp, "randomized_credit_shards",
                                    lambda count, **kwargs: tuple(sorted(draw(count, **kwargs)))))
        # The route's process-local routing state, fresh for every case.
        stack.enter_context(patched(gateway, "ROUTING_STATE", _seeded_routing_state(case, sessions, region)))
        store, database = build_world(world, policy)
        if case["_stored_key_tags"] is not None:
            # Tags as a corrupt row holds them: writes validate, this does not.
            key = store.api_keys.get_by_hash(world["key"]["hash"])
            store._write_entity("api_key", key.hash, dataclasses.replace(key, tags=case["_stored_key_tags"]))
        if not case["_workspace_row"]:
            database.rows.pop(("workspace", world["workspace"]["id"]))
        gateway._BROADCAST_EMPTY_CACHE.clear()
        if policy.get("fastpath_pilot_all"):
            # All mode's copy of the switch, fresh and enabling the case's
            # workspace (fastpath_frontdoor.EnabledWorkspaceCopy): Python's
            # pilot leases only a workspace it enables. Its clock stands
            # still, so the copy never ages.
            switch = fd.EnabledWorkspaceCopy(lambda: frozenset({world["workspace"]["id"]}), clock=lambda: 0.0)
            switch.refresh()
            stack.enter_context(patched(gateway, "_fastpath_switch", switch))
        client = _client(settings_for(policy, world["key"]))
        if "async_settle" in policy:
            # The two runtime facts the policy body says, as the publisher
            # reads them from this app's runtime and this world's store.
            facts = policy["async_settle"]
            if ticket_authority(getattr(client.app.state, "async_settle", None)) != facts["ticket_authority"]:
                raise AssertionError(f"{case['name']}: the runtime's ticket authority is not the policy's")
            if typed_records(typed_billing_store(store)) != facts["typed_records"]:
                raise AssertionError(f"{case['name']}: the store's typed records are not the policy's")
        for index, (prior, answer) in enumerate(case["_prior"]):
            with front_door(answer), given_ids(case_ids(f"{case['name']}#prior{index}")):
                response = send(client, prior)
            if response.status_code != 200:
                raise AssertionError(f"{case['name']}: a prior request failed: {response.text}")
        world_rows = stored(database, world)
        if "Lease" in (case["_front_door"] or {}):
            database.fastpath_leases[case["_front_door"]["Lease"]] = {
                "workspace_id": world["workspace"]["id"], "state": "open", "retire_at": None, "admit_floor": None}
        door = stack.enter_context(front_door(case["_front_door"]))
        recorder = _Recorder()
        stack.enter_context(patched(gateway, "_gateway_authorize_fingerprint", recorder))
        stack.enter_context(given_ids(case["ids"]))
        stack.enter_context(leased_insert(case["insert"]))
        authorizations_before, reservations_before = set(database.gateway_authorizations), set(database.reservations)
        # The fixture catalog's endpoint models (installed by pinned), for
        # the affinity rule, which run_case applies outside it.
        models = {endpoint_id: endpoint.model_id for endpoint_id, endpoint in MODEL_ENDPOINTS.items()}
        # The arguments the route passes authorize_additions, for the
        # affinity rule's expected async members (python_async_additions).
        calls: list[dict[str, Any]] = []

        def spy(**kwargs: Any) -> dict[str, Any]:
            calls.append(kwargs)
            additions: dict[str, Any] = _REAL_ADDITIONS(**kwargs)
            return additions

        stack.enter_context(patched(async_settle_service, "authorize_additions", spy))
        response = send(client, case["request"])
        expected_async = (python_async_additions(store, calls[-1], json.loads(response.content)["data"])
                          if case["_affinity"] is not None and calls and response.status_code == 200 else {})
        authorizations = [row for k, row in database.gateway_authorizations.items() if k not in authorizations_before]
        reservations = [row for k, row in database.reservations.items() if k not in reservations_before]
    if response.headers.get("content-encoding"):
        raise AssertionError("the response was compressed")
    body = response.content.decode()
    leased = bool(authorizations and json.loads(authorizations[0]["payload"]).get("fastpath_envelope"))
    reason = case["_reason"]

    def answered() -> dict[str, Any]:
        """Python's leased answer: its 200, its rows and what Go decides
        them from."""
        (authorization,), (reservation,) = authorizations, reservations
        # Today's path mints its reservation id in the store; the shadow
        # reads Python's ids from its 200 (Restage).
        if leased and (authorization["authorization_id"], reservation["reservation_id"]) != (
                case["ids"]["authorization_id"], case["ids"]["reservation_id"]):
            raise AssertionError(f"{case['name']}: the route minted other ids")
        data = json.loads(body)["data"]
        fingerprint, material = recorder.seen[-1]
        return {
            "status": 200, "response": body,
            "generation_id": data["generation_id"],
            "estimate_microdollars": data["estimated_cost_microdollars"],
            # The credit reservation the lease held (the front door's
            # Estimate): at most HOLD_OUTPUT_TOKENS of the output budget,
            # where the estimate above prices the whole budget
            # (authorize_candidates.hold_output_tokens), or all of it for a
            # stream; without a lease, the hold Python's typed store wrote.
            "reservation_microdollars": door.seen[0][1]["Estimate"] if leased
            else reservation["credit_reserved_micro"],
            # A stream's ceiling above its hold, the front door's Ceiling,
            # recorded only when the authorize carried one
            # (docs/design/fast-admission-streams.md section 12.4, PR 4).
            **({"ceiling_microdollars": door.seen[0][1]["Ceiling"]}
               if leased and "Ceiling" in door.seen[0][1] else {}),
            # What the lease seals of the row, where its settles are marked.
            **({"admission": door.seen[0][1]["Admission"]} if leased and "Admission" in door.seen[0][1] else {}),
            "decide_region": data["region"],
            "fingerprint": fingerprint,
            "fingerprint_material": material,
            "idempotency_scope": reservation["idempotency_scope"],
            "timing": data["timing"],
            "authorization_row": _authorization_row(authorization),
            "reservation_row": _reservation_row(reservation),
        }

    if reason is not None:
        error = _error(body) if response.status_code != 200 else {}
        # The credit reservation Python's typed store wrote for a request it
        # answered without a lease (a stream, say): at most HOLD_OUTPUT_TOKENS
        # of the output budget, a stream's too (§5, "The two figures").
        reserved = (
            {"reservation_microdollars": reservations[0]["credit_reserved_micro"]}
            if len(reservations) == 1 and not leased else {}
        )
        expect: dict[str, Any] = {"outcome": "pass", "reason": reason, "python": {
            "status": response.status_code, "type": error.get("type"), "leased": leased, **reserved}}
        if reason == "body.stream" and response.status_code == 200 and json.loads(body)["data"]["stage_d"]["eligible"]:
            # A stream Stage D lets in, which Go composes for the shadow
            # alone when the edge policy carries no fastpath_edge_streams
            # (docs/design/fast-admission-streams.md section 8.4): the
            # answer and rows the shadow compares Go's with, leased (the
            # pilot's) or not (python.leased says).
            expect["shadow"] = answered()
        if reason == "key.budget_strict" and response.status_code == 200 and not leased:
            # A strict key Python answered on its strict path, which the edge
            # composes under fastpath_pilot_strict_keys shadow or enforce when
            # the key has no limit (docs/design/fast-admission-e2-strict-keys.md
            # section 7): Python's 200, byte for byte Go's, and its rows,
            # today's path's (its key hold), not the edge's.
            expect["shadow"] = answered()
        if reason == "key.key_cap" and response.status_code == 200 and not leased \
                and not world["key"]["budget_strict"] and "settlement_ticket" not in json.loads(body)["data"]:
            # A capped key that is not strict, which Python answered on
            # today's path with its key hold, and which the edge composes
            # under fastpath_pilot_soft_caps shadow or enforce
            # (docs/design/fast-admission-e2-soft-caps.md section 7):
            # Python's 200, byte for byte Go's, and its rows, today's path's
            # (the estimate held on the key), not the edge's. Not an answer
            # that carries a ticket (the async file's admission cases): its
            # iat, exp and signature are not reproducible, and the file
            # records only that Python answered with one.
            expect["shadow"] = answered()
        return {**world_rows, "_models": models, "_response": body, "expect": expect}
    if case["insert"] == "failed_precondition" and response.status_code != 503:
        # From the statements, before a commit could be sent, Python fails
        # the request (after a commit could be sent it would read back); Go
        # counts a callback run when it begins and cannot tell this code from
        # the refusal of a re-sent commit whose first applied (§8.4), so it
        # answers as for an outcome not known and not landed:
        # Python's own 503 for the same request, recorded with what Python
        # answered here.
        error = _error(body) if response.status_code != 200 else {}
        unknown = _run_case({**case, "insert": "unknown_not_landed"}, sessions, region=region)
        unknown["expect"]["python"] = {"status": response.status_code, "type": error.get("type"), "leased": leased}
        return unknown
    if response.status_code == 503:
        if authorizations or [path for path, _sent in door.seen] != ["/v1/authorize"]:
            raise AssertionError(f"{case['name']}: a 503 that wrote or refunded")
        return {**world_rows, "_models": models, "expect": {"outcome": "unavailable", "status": 503,
                                         "headers": [["retry-after", response.headers["retry-after"]]],
                                         "response": body, "timing": json.loads(body)["data"]["timing"]}}
    if not (response.status_code == 200 and leased):
        raise AssertionError(f"{case['name']}: an answer case Python did not lease: {response.status_code} {body}")
    return {**world_rows, "_models": models, "_async": expected_async, "expect": {"outcome": "answer", **answered()}}


def _catalog_addition(model_id: str) -> tuple[Model, ModelEndpoint]:
    """A route outside the snapshot fixture, for the cases that name one."""
    if model_id not in ESTIMATED_USAGE_SNAPSHOT_MODELS:
        raise ValueError(model_id)
    model = Model(id=model_id, name=model_id, provider="abliterate", context_length=131_072)
    endpoint = ModelEndpoint(
        id=f"{model_id}@abliterate/prepaid", model_id=model_id, provider="abliterate", usage_type="Credits",
        upstream_id=None, supported_parameters=("max_tokens",), input_modalities=("text",),
        prompt_price_microdollars_per_million_tokens=300_000,
        completion_price_microdollars_per_million_tokens=1_200_000,
        published_prompt_price_microdollars_per_million_tokens=300_000,
        published_completion_price_microdollars_per_million_tokens=1_200_000,
        price_tiers=(PriceTier(None, 300_000, 1_200_000, 30_000),),
    )
    return model, endpoint


def case_labels(case: dict[str, Any], expect: dict[str, Any]) -> list[str]:
    """§10.1's labels."""
    if expect["outcome"] == "pass":
        return [f"pass.{expect['reason']}"]
    labels = {f"insert.{case['insert']}"}
    if "affinity" in expect:
        labels.add(expect["affinity"]["class"].replace("_", ".", 1))
    if expect["outcome"] == "unavailable":
        return sorted(labels)
    data = json.loads(expect["response"])["data"]
    body = json.loads(case["request"]["body"])
    labels.add(f"stage_d.{data['stage_d']['reason']}")
    if any(c.get("wafer_zdr_required") for c in data["route_candidates"]):
        labels.add("wafer_zdr")
    if len(data["route_candidates"]) > 1:
        labels.add("multi_candidate")
    key_tags, request_tags = case["_world"]["key"]["tags"], body.get("tags") or {}
    if key_tags and not request_tags:
        labels.add("tags.key_only")
    if request_tags and not key_tags:
        labels.add("tags.request_only")
    if set(key_tags) & set(request_tags):
        labels.add("tags.merge_overwrite")
    estimate = re.search(r'"estimated_cost":([^,]+),', expect["response"])
    if estimate is not None and "e" in estimate.group(1):
        labels.add("float.exponent")
    if data["estimated_cost_microdollars"] % 1_000_000 == 0:
        labels.add("float.integral")
    headers = dict((name, value) for name, value in case["request"]["headers"])
    if (body.get("idempotency_key") or "").strip():
        labels.add("idempotency.presented_body")
    elif headers.get("idempotency-key", "").strip():
        labels.add("idempotency.presented_header")
    else:
        labels.add("idempotency.minted")
    if body.get("invocation_nonce"):
        labels.add("invocation_nonce")
    labels.add("region.requested" if (body.get("region") or "").strip() in REGIONS else "region.default")
    if case["insert"] == "unknown_landed" and data["tags"]:
        labels.add("read_back.sorted_tags")
    if not case["admitted"]["end_of_life"].endswith("Z"):
        labels.add("end_of_life.offset")
    return sorted(labels)


# ----------------------------------------------------------------- cases --

def _merge(base: dict[str, Any], overrides: dict[str, Any] | None) -> dict[str, Any]:
    out = json.loads(json.dumps(base))
    for name, value in (overrides or {}).items():
        if isinstance(value, dict) and isinstance(out.get(name), dict):
            out[name] = _merge(out[name], value)
        else:
            out[name] = value
    return out


def _request(world: dict[str, Any], body: Any, *, boot: str = "signed",
             headers: tuple[tuple[str, str], ...] = (), content_type: str | None = "application/json",
             body_expand: dict[str, Any] | None = None) -> dict[str, Any]:
    if isinstance(body, dict):
        body = {"api_key_lookup_hash": lookup_hash(world["key"]["hash"]), **body}
        body = json.dumps({k: v for k, v in body.items() if v is not None}, separators=(",", ":"), ensure_ascii=False)
    request = {"path": PATH, "body": body, **({"body_expand": body_expand} if body_expand else {})}
    # Identity: the bytes before Python's GZip middleware, which Go never applies.
    request["headers"] = [*([["content-type", content_type]] if content_type is not None else []),
                          ["accept-encoding", "identity"], ["x-trustedrouter-internal-token", INTERNAL_TOKEN],
                          *boot_headers(boot, request_body(request).encode()), *[[k, v] for k, v in headers]]
    return request


PLAIN_TAIL = '"max_output_tokens":512,"stream":false,"route_type":"chat.completions"'


def raw_body(lookup: str, *fields: str) -> str:
    """A body written by hand, for what a dict cannot spell (a repeated key,
    1000.0, NaN, a lone surrogate escape)."""
    return '{"api_key_lookup_hash":"' + lookup + '",' + ",".join(fields) + "}"


BASE_BODY: dict[str, Any] = {
    "model": GLM, "estimated_input_tokens": 1_000, "max_output_tokens": 512,
    "stream": False, "route_type": "chat.completions",
}


def make_case(name: str, reason: str | None = None, body: dict[str, Any] | str | None = None, *,
              at: str = "peak", world: dict[str, Any] | None = None, policy: dict[str, Any] | None = None,
              boot: str = "signed", headers: tuple[tuple[str, str], ...] = (),
              door: dict[str, Any] | None = ADMIT, insert: str = "inserted",
              prior: tuple[tuple[dict[str, Any], dict[str, Any]], ...] = (),
              catalog: tuple[str, ...] = (), content_type: str | None = "application/json",
              stored_key_tags: Any = None, workspace_row: bool = True,
              body_expand: dict[str, Any] | None = None,
              affinity: tuple[tuple[str, float], ...] | None = None,
              base_policy: dict[str, Any] = DEFAULT_POLICY,
              base_body: dict[str, Any] = BASE_BODY, admits: bool = False) -> dict[str, Any]:
    # admits: Python's async admission admits the workspace (its drain is
    # healthy and the workspace is within its cap), so the ticket it signs
    # is an eligible one (_run_case).
    # affinity: a body with cache_affinity_key, run cold and then with
    # these (endpoint, age in seconds) sessions remembered; () is cold.
    if (affinity is not None) != ("cache_affinity_key" in (body if isinstance(body, dict) else {})):
        raise AssertionError(f"{name}: an affinity case is one with cache_affinity_key, and vice versa")
    case_world = _merge(DEFAULT_WORLD, world)
    admitted = door if door is not None and "Envelope" in door else ADMIT
    request_body = body if isinstance(body, str) else {**base_body, **(body or {})}
    boot_record = case_world["boot"]
    return {
        "name": name, "ids": case_ids(name), "insert": insert,
        # end_of_life: the owner's text as it answered (Go's JSON for a
        # time.Time), which Python parses and writes back (§5).
        "admitted": {"envelope": admitted["Envelope"], "end_of_life_us": _us(_eol(admitted)),
                     "end_of_life": admitted["EndOfLife"]},
        "request": _request(case_world, request_body, boot=boot, headers=headers, content_type=content_type,
                            body_expand=body_expand),
        "boot": None if boot_record is None else {**boot_record, "signature_ok": boot == "signed"},
        "_at": INSTANTS[at], "_world": case_world, "_policy": _merge(base_policy, policy),
        "_front_door": door, "_reason": reason, "_catalog": catalog,
        "_stored_key_tags": stored_key_tags, "_workspace_row": workspace_row,
        "_prior": [(_request(case_world, {**base_body, **p}), answer) for p, answer in prior],
        "_affinity": affinity, "_admits": admits,
    }


def streams_cases(add: Any) -> None:
    """The edge's streams (docs/design/fast-admission-streams.md sections 5
    and 8): Python leases a stream its pilot admits, and Go composes and
    decides one only when the edge policy carries fastpath_edge_streams."""
    streams = STREAMS_POLICY
    # Dark without the member: Python's pilot leases the stream, Go passes it
    # as body.stream whatever else is on.
    add("pass:body.stream:member_absent", "body.stream", body={"stream": True, "model": GEMINI},
        policy={**streams, "fastpath_edge_streams": False})
    add("pass:body.stream:member_absent:no_booking", "body.stream", body={"stream": True, "model": GEMINI},
        policy={**streams, "reap_snapshot_booking_enabled": False})
    # Every fixture model at every instant, streamed as Python leases it.
    for model, region in ((FLASH, None), (TENCENT_FLASH, None), (GLM, None), (GEMINI, None),
                          (FUGU, None), (BEDROCK, "us-east4"), (INKLING, None)):
        for at in INSTANTS:
            add(f"answer:stream:model:{model}@{at}", body={"model": model, "region": region, "stream": True},
                at=at, policy=streams)
    # A stream's reservation prices at most HOLD_OUTPUT_TOKENS of its budget,
    # as any catalog request's does. A lease cuts its stream at the hold, so a
    # stream whose hold is below its estimate stays out of the lease cohort on
    # both sides: Python's pilot and Go's streamGate pass it as stream.hold.
    add(f"answer:stream:hold_cap:{FLASH}:1000+{HOLD_OUTPUT_TOKENS}", policy=streams,
        body={"model": FLASH, "stream": True, "estimated_input_tokens": 1_000, "max_output_tokens": HOLD_OUTPUT_TOKENS})
    for tokens_out in (HOLD_OUTPUT_TOKENS + 1, 131_072):
        add(f"pass:stream.hold:{FLASH}:1000+{tokens_out}", "stream.hold", policy=streams,
            body={"model": FLASH, "stream": True, "estimated_input_tokens": 1_000, "max_output_tokens": tokens_out})
    # The same streams with the policy's fastpath_stream_ceiling
    # (docs/design/fast-admission-streams.md section 12.4, PR 4): leased on
    # both sides, the hold the reservation and the admission's Ceiling the
    # estimate (expect.ceiling_microdollars). At the bound, where the hold is
    # the estimate, and for a request that does not stream, no Ceiling is
    # sent.
    ceiling = {**streams, "fastpath_stream_ceiling": True}
    for tokens_out in (HOLD_OUTPUT_TOKENS, HOLD_OUTPUT_TOKENS + 1, 131_072):
        add(f"answer:stream:ceiling:{FLASH}:1000+{tokens_out}", policy=ceiling,
            body={"model": FLASH, "stream": True, "estimated_input_tokens": 1_000, "max_output_tokens": tokens_out})
    add(f"answer:estimate:hold_cap:ceiling:{FLASH}:1000+131072", policy=ceiling,
        body={"model": FLASH, "estimated_input_tokens": 1_000, "max_output_tokens": 131_072})
    add("answer:stream:fallback_models", body={"model": FLASH, "models": [GLM, GEMINI], "stream": True},
        policy=streams)
    add("answer:stream:route_responses", body={"model": GEMINI, "stream": True, "route_type": "responses"},
        policy=streams)
    add("answer:stream:tags", body={"model": GEMINI, "stream": True, "tags": {"team": "e2"}}, policy=streams,
        world={"key": {"tags": {"team": "key", "env": "test"}}})
    add("answer:stream:every_workspace_pilot", body={"model": GEMINI, "stream": True},
        policy={**streams, "stage_d": {"pilot_workspaces": []}})
    add("answer:stream:declared_and_required", body={"model": GEMINI, "stream": True},
        policy={**streams, "stage_d": {"require_heartbeat_declaration": True}})
    # The leased insert's outcomes: read back (a stream's row carries its
    # pricing snapshot and heartbeat_seq 0), not landed, refused.
    add("answer:stream:insert:unknown_landed", body={"model": GEMINI, "stream": True}, policy=streams,
        insert="unknown_landed")
    add("unavailable:stream:insert:unknown_not_landed", body={"model": GEMINI, "stream": True}, policy=streams,
        insert="unknown_not_landed")
    add("pass:insert.failed:invalid_argument:stream", "insert.failed", body={"model": GEMINI, "stream": True},
        policy=streams, insert="invalid_argument")
    # A stream Stage D does not let in passes with Python's pilot reason
    # (fastpath_frontdoor.pilot_stream_reason): stream.stage_d:<reason>, or
    # stream.undeclared for a boot that did not declare heartbeats whatever
    # require_heartbeat_declaration says.
    for reason, policy, world, body in (
        ("stage_d_disabled", {"stage_d": {"eligibility_enabled": False}}, None, {}),
        ("workspace_not_pilot", {"stage_d": {"pilot_workspaces": [OTHER_WS]}}, None, {}),
        ("heartbeats_disabled", {"stage_d": {"heartbeat_enabled": False}}, None, {}),
        ("heartbeat_undeclared", {"stage_d": {"require_heartbeat_declaration": True}},
         {"boot": {"declares_usage_heartbeat": False}}, {}),
        ("route", None, None, {"route_type": "messages"}),
        ("settlement_backend", {"async_settle": {**NO_ASYNC_AUTHORITY, "typed_records": False}}, None, {}),
    ):
        add(f"pass:stream.stage_d:{reason}", f"stream.stage_d:{reason}",
            body={"model": GEMINI, "stream": True, **body}, policy=_merge(streams, policy), world=world)
    add("pass:stream.undeclared", "stream.undeclared", body={"model": GEMINI, "stream": True}, policy=streams,
        world={"boot": {"declares_usage_heartbeat": False}})
    # A stream the request's other reasons pass, past body.stream.
    add("pass:body.service_tier:stream", "body.service_tier",
        body={"model": GEMINI, "stream": True, "service_tier": "priority"}, policy=streams)
    add("pass:body.api_key_hash:stream", "body.api_key_hash",
        body={"api_key_hash": DEFAULT_KEY["hash"], "api_key_lookup_hash": None, "stream": True}, policy=streams)


def settle_mark_cases(add: Any) -> None:
    """Whose settles the auditor records (docs/design/fast-admission-terminals.md
    section 4.1): a leased stream of a workspace that the policy names, or of
    its percent, has its row marked, but for one in a hundred by the
    authorization's id. The ids come of the cases' names."""
    named = {**STREAMS_POLICY, "fastpath_settle_mark_workspaces": [COHORT_WS]}
    stream = {"model": GEMINI, "stream": True}

    def mark(name: str, *, policy: dict[str, Any], body: dict[str, Any], held: bool = False, **more: Any) -> None:
        tries = (f"answer:mark:{name}:{n}" for n in range(ID_TRIES))
        case = next(c for c in tries if held_back(case_ids(c)["authorization_id"], STEP_SETTLES) is held)
        add(case, body=body, policy=policy, door=ADMIT_LEASE, **more)

    mark("named", policy=named, body=stream)
    mark("named:held_back", policy=named, body=stream, held=True)
    mark("named:route_responses", policy=named, body={**stream, "route_type": "responses"})
    mark("named:not_streamed", policy=named, body={"model": GEMINI})
    mark("named:read_back", policy=named, body=stream, insert="unknown_landed")
    edge = share(COHORT_WS, STEP_SETTLES)
    for percent in (edge, edge + 1, 100):
        mark(f"percent:{percent}", policy={**STREAMS_POLICY, "fastpath_settle_mark_percent": percent}, body=stream)
    mark("named:and_percent", policy={**named, "fastpath_settle_mark_percent": 1}, body=stream)

    # Step 12: second mark beside the first for stream heartbeats (section 5.2).
    both = {**named, "fastpath_heartbeat_mark_workspaces": [COHORT_WS]}

    def hb_mark(
        name: str,
        *,
        policy: dict[str, Any],
        body: dict[str, Any],
        held_settles: bool = False,
        held_heartbeats: bool = False,
        **more: Any,
    ) -> None:
        tries = (f"answer:mark:hb:{name}:{n}" for n in range(ID_TRIES))
        case = next(
            c for c in tries
            if held_back(case_ids(c)["authorization_id"], STEP_SETTLES) is held_settles
            and held_back(case_ids(c)["authorization_id"], STEP_HEARTBEATS) is held_heartbeats
        )
        door = more.pop("door", ADMIT_LEASE)
        add(case, body=body, policy=policy, door=door, **more)

    hb_mark("named", policy=both, body=stream)
    hb_mark("named:held_back_step12", policy=both, body=stream, held_heartbeats=True)
    hb_mark("named:held_back_step8", policy=both, body=stream, held_settles=True)
    hb_mark("named:not_streamed", policy=both, body={"model": GEMINI})
    hb_mark("named:route_responses", policy=both, body={**stream, "route_type": "responses"})
    hb_mark("named:read_back", policy=both, body=stream, insert="unknown_landed")
    hb_mark(
        "named:end_of_life_offset",
        policy=both,
        body=stream,
        door={**ADMIT_LEASE, "EndOfLife": "2026-10-19T07:00:00.123456+02:00"},
    )
    hb_edge = share(COHORT_WS, STEP_HEARTBEATS)
    for percent in (hb_edge, hb_edge + 1, 100):
        hb_mark(
            f"percent:{percent}",
            policy={
                **STREAMS_POLICY,
                "fastpath_settle_mark_percent": 100,
                "fastpath_heartbeat_mark_percent": percent,
            },
            body=stream,
        )
    hb_mark(
        "named:and_percent",
        policy={**both, "fastpath_settle_mark_percent": 100, "fastpath_heartbeat_mark_percent": 1},
        body=stream,
    )

    # Step 17: leased non-streaming chat and responses requests freeze prices
    # and take lease_mark="settle" alone (never settle,hb), governed by
    # step 17's workspace share and hundredth (never step 8's).
    ns_base = {**STREAMS_POLICY, "fastpath_settle_mark_percent": 100}
    ns_all = {**ns_base, "fastpath_not_streaming_percent": 100}
    plain = {"model": GEMINI}

    def ns_mark(
        name: str,
        *,
        policy: dict[str, Any],
        body: dict[str, Any],
        held_step17: bool = False,
        held_step8: bool = False,
        **more: Any,
    ) -> None:
        tries = (f"answer:mark:ns:{name}:{n}" for n in range(ID_TRIES))
        case = next(
            c for c in tries
            if held_back(case_ids(c)["authorization_id"], STEP_NOT_STREAMING) is held_step17
            and held_back(case_ids(c)["authorization_id"], STEP_SETTLES) is held_step8
        )
        add(case, body=body, policy=policy, door=ADMIT_LEASE, **more)

    ns_edge = share(COHORT_WS, STEP_NOT_STREAMING)
    for percent in (ns_edge, ns_edge + 1, 100):
        ns_mark(
            f"percent:{percent}",
            policy={**ns_base, "fastpath_not_streaming_percent": percent},
            body=plain,
        )
    ns_mark("held_back_step17", policy=ns_all, body=plain, held_step17=True)
    ns_mark("held_back_step8", policy=ns_all, body=plain, held_step8=True)
    ns_mark(
        "with_hb_percent",
        policy={**ns_all, "fastpath_heartbeat_mark_percent": 100},
        body=plain,
    )
    ns_mark(
        "stage_d_disabled",
        policy={**ns_all, "stage_d": {"eligibility_enabled": False}},
        body=plain,
    )
    ns_mark("route_responses", policy=ns_all, body={**plain, "route_type": "responses"})
    ns_mark("route_messages", policy=ns_all, body={**plain, "route_type": "messages"})
    ns_mark("two_candidates_tiers", policy=ns_all, body={"model": GEMINI, "models": [FLASH]})
    ns_mark("read_back", policy=ns_all, body=plain, insert="unknown_landed")

    # Step 15: leased messages requests (streaming or not) freeze prices
    # and take lease_mark="settle" alone (never settle,hb), governed by
    # step 15's workspace share and hundredth (never step 8's). Streams are
    # admitted with Stream false and Ceiling 0.
    msg_base = {**STREAMS_POLICY, "fastpath_settle_mark_percent": 100}
    msg_all = {**msg_base, "fastpath_messages_percent": 100}
    msg_plain = {"model": GEMINI, "route_type": "messages"}
    msg_stream = {"model": GEMINI, "route_type": "messages", "stream": True}

    def msg_mark(
        name: str,
        *,
        policy: dict[str, Any],
        body: dict[str, Any],
        held_step15: bool = False,
        held_step8: bool = False,
        **more: Any,
    ) -> None:
        tries = (f"answer:mark:msg:{name}:{n}" for n in range(ID_TRIES))
        case = next(
            c for c in tries
            if held_back(case_ids(c)["authorization_id"], STEP_MESSAGES) is held_step15
            and held_back(case_ids(c)["authorization_id"], STEP_SETTLES) is held_step8
        )
        add(case, body=body, policy=policy, door=ADMIT_LEASE, **more)

    msg_edge = share(COHORT_WS, STEP_MESSAGES)
    for percent in (msg_edge, msg_edge + 1, 100):
        msg_mark(
            f"percent:{percent}",
            policy={**msg_base, "fastpath_messages_percent": percent},
            body=msg_plain,
        )
    add(
        f"pass:stream.stage_d:route:msg_percent:{msg_edge}",
        "stream.stage_d:route",
        body=msg_stream,
        policy={**msg_base, "fastpath_messages_percent": msg_edge},
        door=ADMIT_LEASE,
    )
    for percent in (msg_edge + 1, 100):
        msg_mark(
            f"stream:percent:{percent}",
            policy={**msg_base, "fastpath_messages_percent": percent},
            body=msg_stream,
        )
    msg_mark("held_back_step15", policy=msg_all, body=msg_plain, held_step15=True)
    msg_mark("stream:held_back_step15", policy=msg_all, body=msg_stream, held_step15=True)
    msg_mark("held_back_step8", policy=msg_all, body=msg_stream, held_step8=True)
    msg_mark(
        "stream:with_hb_percent",
        policy={**msg_all, "fastpath_heartbeat_mark_percent": 100},
        body=msg_stream,
    )
    msg_mark(
        "stream:stage_d_disabled",
        policy={**msg_all, "stage_d": {"eligibility_enabled": False}},
        body=msg_stream,
    )
    msg_mark(
        "stream:ceiling_not_sent",
        policy={**msg_all, "fastpath_stream_ceiling": True},
        body={
            "model": FLASH,
            "route_type": "messages",
            "stream": True,
            "estimated_input_tokens": 1_000,
            "max_output_tokens": HOLD_OUTPUT_TOKENS + 1,
        },
    )
    msg_mark("route_chat", policy=msg_all, body={"model": GEMINI})
    msg_mark(
        "two_candidates_tiers",
        policy=msg_all,
        body={"model": GEMINI, "models": [FLASH], "route_type": "messages", "stream": True},
    )
    msg_mark("stream:read_back", policy=msg_all, body=msg_stream, insert="unknown_landed")


def cases() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []

    def add(*args: Any, **kwargs: Any) -> None:
        out.append(make_case(*args, **kwargs))

    # Answers: every fixture model at every instant, as Python leases it.
    for model, region in ((FLASH, None), (TENCENT_FLASH, None), (GLM, None), (GEMINI, None),
                          (FUGU, None), (BEDROCK, "us-east4"), (INKLING, None)):
        for at in INSTANTS:
            add(f"answer:model:{model}@{at}", body={"model": model, "region": region}, at=at)
    # Every Stage D reason an answered request carries.
    for reason, policy, world in (
        ("not_streaming", None, None),
        ("stage_d_disabled", {"stage_d": {"eligibility_enabled": False}}, None),
        ("workspace_not_pilot", {"stage_d": {"pilot_workspaces": [OTHER_WS]}}, None),
        ("heartbeats_disabled", {"stage_d": {"heartbeat_enabled": False}}, None),
        ("heartbeat_undeclared", {"stage_d": {"require_heartbeat_declaration": True}},
         {"boot": {"declares_usage_heartbeat": False}}),
        ("declared_and_required", {"stage_d": {"require_heartbeat_declaration": True}}, None),
        ("every_workspace_pilot", {"stage_d": {"pilot_workspaces": []}}, None),
    ):
        for model in (GLM, GEMINI, FLASH):
            add(f"answer:stage_d:{reason}:{model}", body={"model": model}, policy=policy, world=world)
    # Estimates on both sides of the float spellings' thresholds.
    small = ((0, 1), (1, 1), (0, 2), (3, 7), (10, 10), (100, 1), (99, 99), (1_000, 1), (12_345, 678),
             (60_000, 4_096))
    large = ((199_999, 1), (200_000, 1), (200_001, 1), (500_000, 4_096), (1_000_000, 1), (2_000_000_000, 1),
             (474, 79), (4_740, 790))
    for model, sizes in ((FLASH, small), (GLM, small), (TENCENT_FLASH, small[:6]), (GEMINI, small + large)):
        for tokens_in, tokens_out in sizes:
            add(f"answer:estimate:{model}:{tokens_in}+{tokens_out}",
                body={"model": model, "estimated_input_tokens": tokens_in, "max_output_tokens": tokens_out})
    # max_output_tokens prices but does not count toward the window. DeepSeek
    # charges 633,000 (off peak) or 1,266,000 (peak) per million completion
    # tokens: a billion of them is a whole number of dollars.
    for at in INSTANTS:
        for tokens_out in (1_000_000_000, 1_562_500, 15_625_000):
            add(f"answer:estimate:{FLASH}:0+{tokens_out}@{at}", at=at,
                body={"model": FLASH, "estimated_input_tokens": 0, "max_output_tokens": tokens_out})
    # The reservation (reservation_microdollars, the lease's hold) prices at
    # most HOLD_OUTPUT_TOKENS of the budget while the estimate prices it all:
    # both sides of the bound, and the production shape that motivated it, a
    # max_tokens of 131,072 (which counts toward the window, so only Gemini's
    # unknown window admits it).
    for tokens_out in (HOLD_OUTPUT_TOKENS - 1, HOLD_OUTPUT_TOKENS, HOLD_OUTPUT_TOKENS + 1, 131_072):
        add(f"answer:estimate:hold_cap:{FLASH}:1000+{tokens_out}",
            body={"model": FLASH, "estimated_input_tokens": 1_000, "max_output_tokens": tokens_out})
    add(f"answer:estimate:hold_cap:{GEMINI}:8000+max_tokens:131072",
        body={"model": GEMINI, "estimated_input_tokens": 8_000, "max_output_tokens": None, "max_tokens": 131_072})
    # A stream's reservation is bounded as the answers' are: Go passes a
    # stream to Python (body.stream), whose typed store writes the bounded
    # price into the reservation row, recorded as the pass case's
    # python.reservation_microdollars.
    for tokens_out in (HOLD_OUTPUT_TOKENS, 131_072):
        add(f"pass:body.stream:hold_cap:{FLASH}:1000+{tokens_out}", "body.stream",
            body={"model": FLASH, "stream": True, "estimated_input_tokens": 1_000, "max_output_tokens": tokens_out})
    for field in ("max_tokens", "max_completion_tokens", "max_output_tokens"):
        add(f"answer:output_field:{field}", body={"max_output_tokens": None, field: 2_048})
    add("answer:output_default_512", body={"max_output_tokens": None})
    add("answer:input_default_1", body={"estimated_input_tokens": None})
    add("answer:equal_output_limits", body={"max_tokens": 64, "max_completion_tokens": 64, "max_output_tokens": 64})
    add("pass:body.refused:output_limits", "body.refused",
        body={"max_tokens": 64, "max_completion_tokens": 128, "max_output_tokens": 256})
    # Candidates: several, across models, filtered and ordered by the body.
    add("answer:fallback_models", body={"model": FLASH, "models": [GLM, GEMINI]})
    add("answer:fallback_models_no_fallbacks",
        body={"model": GLM, "models": [FLASH], "provider": {"allow_fallbacks": False}})
    for option, provider in (
        ("order", {"order": ["fireworks", "together"]}), ("only", {"only": ["wafer", "together"]}),
        ("ignore", {"ignore": ["wafer"]}), ("sort_price", {"sort": "price"}),
        ("sort_latency", {"sort": "latency"}), ("sort_throughput", {"sort": "throughput"}),
        ("zdr", {"zdr": True}), ("deny_collection", {"data_collection": "deny"}),
        ("credits_only", {"usage": "credits"}), ("max_price", {"max_price": {"prompt": 1, "completion": 4}}),
        # Python answers it; Go's evaluator passes it (evaluate.pass), the
        # goldens' one answer Go passes.
        ("preferred_max_latency", {"preferred_max_latency": 2}),
    ):
        add(f"answer:provider:{option}", body={"provider": provider})
    # provider.max_price with floats, which Go reads from their literals (at
    # most nine digits before the point and six after it): GLM 5.3's hosts
    # are Tinfoil 0.80/2.80, Chutes 0.85/2.70, Together 0.95/3.30, Wafer
    # 1.00/3.20 and Fireworks 1.10/3.00, so each limit leaves another set of
    # candidates, and the estimate and the reservation are the largest
    # survivor's. The region is a Google one, where Chutes is sold. The
    # fingerprint holds each float as Python's repr.
    for name, limits in (
        ("float_at_a_price", {"prompt": 0.95}),
        ("floats_at_their_prices", {"prompt": 1.0, "completion": 3.2}),
        ("null_and_float", {"prompt": None, "completion": 2.8}),
        ("largest_go_reads", {"prompt": 999999999.999999}),
    ):
        add(f"answer:provider:max_price:{name}", body={"region": "us-central1", "provider": {"max_price": limits}})
    add("answer:provider:max_price:hold_cap", body={"max_output_tokens": HOLD_OUTPUT_TOKENS + 1,
                                                    "provider": {"max_price": {"completion": 3.0}}})
    add("answer:provider:max_price:flash@off_peak", at="off_peak",
        body={"model": FLASH, "provider": {"max_price": {"prompt": 0.2}}})
    # A spelling json.dumps does not write: trailing zeros (0.950000 and
    # 3.30), which the fingerprint holds as Python's repr, 0.95 and 3.3.
    add("answer:provider:max_price:trailing_zeros", body=raw_body(
        lookup_hash(DEFAULT_KEY["hash"]), f'"model":"{GLM}"', '"estimated_input_tokens":1000',
        '"provider":{"max_price":{"prompt":0.950000,"completion":3.30}}', PLAIN_TAIL))
    add("answer:top_level_no_fallbacks", body={"allow_fallbacks": False})
    add("answer:variant_floor", body={"model": f"{GLM}:floor"})
    add("answer:variant_nitro", body={"model": f"{FLASH}:nitro"})
    add("answer:image_input", body={"model": TENCENT_FLASH, "input_modalities": ["text", "image"]})
    add("answer:required_parameters",
        body={"model": GEMINI, "requested_parameters": ["tools"], "provider": {"require_parameters": True}})
    # G14: the snapshot carries the parameter tables and the privacy
    # spellings, so these are answered: a capability-required parameter drops
    # the GLM 5.3 route that does not declare it; require_parameters holds
    # every route to the requested names through their aliases; min_privacy
    # keeps the hosts of its tier (Chutes, the one Confidential host that is
    # not Trusted, is sold to a request that names a Google gateway's region).
    add("answer:requested_parameters:tools", body={"requested_parameters": ["tools"]})
    add("answer:require_parameters:structured_alias",
        body={"requested_parameters": ["response_format"], "provider": {"require_parameters": True}})
    for spelling in ("zdr", "confidential", "trusted", " E2E "):
        add(f"answer:provider:min_privacy:{spelling.strip().lower()}", body={"region": "us-central1", "provider": {"min_privacy": spelling}})
    add("answer:provider:min_privacy_and_order",
        body={"region": "us-central1", "provider": {"min_privacy": "zdr", "order": ["chutes", "together"]}})
    # The region a request routes to, and the regions payload.
    for region in ("us-east4", "europe-west4", "us-west1", " us-east4 ", "", "unknown-region"):
        add(f"answer:region:{region.strip() or 'empty'}{':spaced' if region != region.strip() else ''}",
            body={"model": GLM, "region": region})
    add("answer:region:single_region_plane", policy={"multi_region_enabled": False})
    add("answer:route:responses", body={"route_type": "responses"})
    add("answer:route:messages", body={"route_type": "messages"})
    add("answer:route:absent", body={"route_type": None})
    # Tags: the key's stored ones, then the request's, in merge order. The
    # stored ones are in sorted order whatever order they were set in
    # (json_body sorts the key's body); the request's keep the body's order.
    for name, key_tags, request_tags in (
        ("key_only", {"team": "core", "env": "prod"}, None),
        ("request_only", {}, {"env": "dev", "app": "cli"}),
        ("overlap", {"team": "core", "env": "prod"}, {"env": "dev", "app": "cli"}),
        ("request_empty", {"team": "core"}, {}),
        ("portable_punctuation", {}, {"a+b": "c=d", "path/x": "u@h:1.0", "space key": "v v"}),
        ("stored_sorted_then_request_order", {"z": "1", "a": "2"}, {"m": "3", "b": "4"}),
    ):
        add(f"answer:tags:{name}", body={"tags": request_tags}, world={"key": {"tags": key_tags}})
    # Idempotency: the body's key first, then the header's, stripped.
    add("answer:idempotency:header", headers=(("idempotency-key", "client-key-1"),))
    add("answer:idempotency:body", body={"idempotency_key": "client-key-2"})
    add("answer:idempotency:header_spaced", headers=(("idempotency-key", "  client-key-3 "),))
    add("answer:idempotency:body_spaced", body={"idempotency_key": " client-key-4  "})
    add("answer:idempotency:body_and_header", body={"idempotency_key": "body-key"},
        headers=(("idempotency-key", "header-key"),))
    add("answer:idempotency:empty_header", headers=(("idempotency-key", "   "),))
    add("answer:idempotency:enclave_shape", body={"idempotency_key": "tr-gateway-" + "ab" * 16})
    add("answer:idempotency:256_chars", body={"idempotency_key": "k" * 256})
    add("answer:idempotency:fresh_key_after_another", body={"idempotency_key": "second"},
        prior=(({"idempotency_key": "first"}, ADMIT),))
    add("answer:invocation_nonce", body={"invocation_nonce": "nonce-e2-1"})
    # The request-log id is a declared member, correlation and not identity:
    # the row carries it and the fingerprint does not.
    add("answer:gateway_request_id", body={"gateway_request_id": REQUEST_LOG_ID})
    add("answer:gateway_request_id:read_back",
        body={"gateway_request_id": REQUEST_LOG_ID, "invocation_nonce": "nonce-e2-1"}, insert="unknown_landed")
    add("answer:attribution", body={"user": "user-1", "session_id": "s-1", "trace": {"trace_id": "t-1", "n": 3},
                                    "app": "My App", "http_referer": "https://example.com/x",
                                    "app_categories": ["cli-agent"]})
    add("answer:referer_strict_without_app", body={"http_referer": "https://Example.COM:8443/path?q=1"})
    add("answer:metadata", body={"metadata": {"k": "v", "n": 2}})
    add("answer:extras_kept", body={"temperature_hint": "low", "nested_extra": {"a": [1, 2]}})
    add("answer:credits_short_owner_admits", world={"credit_micro": 0})
    add("answer:cache_affinity_explicit_without_key", body={"cache_affinity_explicit": True})
    add("answer:key_not_yet_expired", world={"key": {"expires_at": "2099-01-01T00:00:00Z"}})
    add("answer:key_inference_scope", world={"key": {"scopes": ["inference"]}})
    # The insert's outcome unknown: read back, landed (answer) or not (503).
    add("answer:insert_unknown_landed", insert="unknown_landed")
    add("unavailable:insert_unknown_not_landed", insert="unknown_not_landed")

    # Passes, each tripping one §3 reason, with Python's outcome.
    lookup = lookup_hash(DEFAULT_KEY["hash"])
    add("pass:body.unparseable", "body.unparseable", '["not an object"]')
    add("pass:body.duplicate_key", "body.duplicate_key",
        raw_body(lookup, f'"model":"{FLASH}"', f'"model":"{GLM}"', '"estimated_input_tokens":1000', PLAIN_TAIL))
    add("pass:body.float", "body.float", body={"metadata": {"temperature": 0.7}})
    add("pass:body.float:integral_spelling", "body.float",
        raw_body(lookup, f'"model":"{GLM}"', '"estimated_input_tokens":1000.0', PLAIN_TAIL))
    # A float beside a max_price Go reads, or inside a limit, still passes.
    add("pass:body.float:beside_max_price", "body.float",
        body={"provider": {"max_price": {"prompt": 0.95}}, "metadata": {"temperature": 0.7}})
    add("pass:body.float:inside_a_limit", "body.float", body={"provider": {"max_price": {"prompt": [0.5]}}})
    # The provider.max_price spellings Go does not read, each with its
    # reason: Python answers the string, the exponent and the trailing zeros
    # past the sixth place, and refuses the rest with a 400.
    add("pass:evaluate.max_price.not_object", "evaluate.max_price.not_object", body={"provider": {"max_price": 1.5}})
    add("pass:evaluate.max_price.option", "evaluate.max_price.option",
        body={"provider": {"max_price": {"prompt": 1, "image": 0.5}}})
    add("pass:evaluate.max_price.type", "evaluate.max_price.type", body={"provider": {"max_price": {"prompt": "0.95"}}})
    add("pass:evaluate.max_price.type:boolean", "evaluate.max_price.type",
        body={"provider": {"max_price": {"completion": True}}})
    add("pass:evaluate.max_price.negative", "evaluate.max_price.negative",
        body={"provider": {"max_price": {"completion": -1.5}}})
    add("pass:evaluate.max_price.exponent", "evaluate.max_price.exponent", raw_body(
        lookup, f'"model":"{GLM}"', '"estimated_input_tokens":1000', '"provider":{"max_price":{"prompt":1E0}}',
        PLAIN_TAIL))
    add("pass:evaluate.max_price.digits", "evaluate.max_price.digits",
        body={"provider": {"max_price": {"prompt": 0.9500001}}})
    add("pass:evaluate.max_price.digits:trailing_zeros", "evaluate.max_price.digits", raw_body(
        lookup, f'"model":"{GLM}"', '"estimated_input_tokens":1000',
        '"provider":{"max_price":{"prompt":0.95000000}}', PLAIN_TAIL))
    add("pass:evaluate.refused:max_price_excludes_every_route", "evaluate.refused",
        body={"provider": {"max_price": {"prompt": 0.5}}})
    add("pass:evaluate.refused:max_price_at_peak", "evaluate.refused",
        body={"model": FLASH, "provider": {"max_price": {"prompt": 0.2}}})
    add("pass:body.lax_type", "body.lax_type",
        raw_body(lookup, f'"model":"{GLM}"', '"estimated_input_tokens":"1000"', PLAIN_TAIL))
    add("pass:body.lax_type:bool", "body.lax_type", body={"stream": 0})
    add("pass:body.strip_ambiguous", "body.strip_ambiguous", body={"user": "ünï"})
    add("pass:body.strip_ambiguous:tab", "body.strip_ambiguous", body={"session_id": "\ts-1"})
    add("pass:body.refused:schema", "body.refused", body={"estimated_input_tokens": -1})
    add("pass:body.refused:tags", "body.refused", body={"tags": {"bad!": "x"}})
    add("pass:body.refused:reserved_tag", "body.refused", body={"tags": {"trustedrouter:x": "y"}})
    add("pass:body.refused:referer", "body.refused", body={"http_referer": "ftp://example.com"})
    add("pass:body.api_key_hash", "body.api_key_hash",
        body={"api_key_hash": DEFAULT_KEY["hash"], "api_key_lookup_hash": None})
    add("pass:body.api_key_hash:both", "body.api_key_hash", body={"api_key_hash": DEFAULT_KEY["hash"]})
    add("pass:body.stream", "body.stream", body={"stream": True})
    add("pass:body.stream:stage_d_ok", "body.stream", body={"stream": True, "model": GEMINI})
    streams_cases(add)
    settle_mark_cases(add)
    for tier in ("auto", "priority", "flex", "default"):
        add(f"pass:body.service_tier:{tier}", "body.service_tier", body={"model": GEMINI, "service_tier": tier})
    # A cache affinity key (G13, §1 item 5): Python's order comes from a
    # per-process session table that only settle seeds, so Go decides the
    # cold order, Python's answer with no session (the case's answer), and
    # the shadow compares Python's bytes with the sessions remembered
    # against it (agree_full when they are the same, a differ named
    # differ.affinity_warm when they are a re-rank).
    key = {"cache_affinity_key": "c" * 64}
    glm_wafer, glm_together, glm_fireworks = (f"{GLM}@{p}/prepaid" for p in ("wafer", "together", "fireworks"))
    add("answer:cache_affinity", body=key, affinity=())
    add("answer:cache_affinity:cold:fallback_models",
        body={**key, "model": FLASH, "models": [GLM, GEMINI]}, affinity=())
    add("answer:cache_affinity:cold:explicit",
        body={**key, "cache_affinity_explicit": True}, affinity=())
    add("answer:cache_affinity:cold:expired", body=key,
        affinity=((glm_fireworks, 601.0),))
    add("answer:cache_affinity:cold:other_key", body=key,
        affinity=((f"{FLASH}@deepseek/prepaid", 1.0),))
    add("answer:cache_affinity:cold:order",
        body={**key, "provider": {"order": ["fireworks", "together"]}}, affinity=((glm_together, 1.0),))
    add("answer:cache_affinity:warm", body=key, affinity=((glm_fireworks, 1.0),))
    add("answer:cache_affinity:warm:second", body=key, affinity=((glm_together, 599.0),))
    add("answer:cache_affinity:cold:already_first", body=key, affinity=((glm_wafer, 1.0),))
    add("answer:cache_affinity:warm:fallback_models",
        body={**key, "model": FLASH, "models": [GLM, GEMINI]}, affinity=((glm_fireworks, 1.0),))
    add("answer:cache_affinity:warm:no_fallbacks",
        body={**key, "provider": {"allow_fallbacks": False}}, affinity=((glm_fireworks, 1.0),))
    add("answer:cache_affinity:warm:top_level_no_fallbacks",
        body={**key, "allow_fallbacks": False}, affinity=((glm_together, 1.0),))
    add("answer:cache_affinity:warm:sort_price",
        body={**key, "provider": {"sort": "price"}}, affinity=((glm_together, 1.0),))
    # An empty provider.order names no provider: Python re-ranks as with none.
    add("answer:cache_affinity:warm:empty_order",
        body={**key, "provider": {"order": []}}, affinity=((glm_fireworks, 1.0),))
    add("answer:cache_affinity:warm:no_fallbacks:empty_order",
        body={**key, "provider": {"allow_fallbacks": False, "order": []}}, affinity=((glm_fireworks, 1.0),))
    add("answer:cache_affinity:warm:top_level_no_fallbacks:empty_order",
        body={**key, "allow_fallbacks": False, "provider": {"order": []}}, affinity=((glm_together, 1.0),))
    # The sort partitioned by model (the default) keeps the remembered
    # endpoint within its model's run; partition none moves it to the front
    # of the whole list.
    add("answer:cache_affinity:warm:partition_none:fallback_models",
        body={**key, "model": FLASH, "models": [GLM, GEMINI], "provider": {"sort": {"sort": "price", "partition": "none"}}},
        affinity=((glm_together, 1.0),))
    add("answer:cache_affinity:warm:partition_model:fallback_models",
        body={**key, "model": FLASH, "models": [GLM, GEMINI], "provider": {"sort": {"sort": "price", "partition": "model"}}},
        affinity=((glm_together, 1.0),))
    add("pass:body.priced_extra:additional_cost", "body.priced_extra",
        body={"additional_cost_reservation_microdollars": 5_000})
    add("pass:body.priced_extra:inference_receipt", "body.priced_extra", body={"inference_receipt": True})
    add("pass:body.canonical_model", "body.canonical_model", body={"model": "nyte/auto"})
    add("pass:body.canonical_model:fallback", "body.canonical_model",
        body={"model": GLM, "models": ["trustedrouter/auto-routing"]})
    add("pass:body.custom_model", "body.custom_model", body={"model": "tr-custom-model/e2-missing"})
    for prefix in ("tr-custom-model/", "tr-user-model/", "trustedrouter/user-", "nyte/user-"):
        for field in ("model", "models"):
            retired = prefix + "e2-missing"
            reason = "body.canonical_model" if prefix == "nyte/user-" else "body.custom_model"
            add(f"pass:{reason}:retired:{prefix}:{field}", reason,
                body={field: retired if field == "model" else [retired]})
    for field in ("custom_model_id", "custom_model_revision", "user_provided_model_id", "user_provided_model_revision"):
        add(f"pass:body.custom_model:{field}", "body.custom_model",
            body={field: 0 if field.endswith("revision") else "retired"})
    add("pass:body.tags", "body.tags", body={"tags": {"k": "café"}})
    add("pass:body.referer", "body.referer", body={"http_referer": "https://user@example.com/x"})
    add("pass:body.referer:space", "body.referer", body={"http_referer": "https://example.com/a b"})
    add("pass:body.evaluator_input", "body.evaluator_input", body={"route_type": "x.unknown"})
    add("pass:header.idempotency_key:too_long", "header.idempotency_key", headers=(("idempotency-key", "k" * 257),))
    add("pass:header.idempotency_key:native_batch", "header.idempotency_key",
        body={"idempotency_key": "tr-native-batch:e2-1"})
    add("pass:header.idempotency_key:partner", "header.idempotency_key",
        body={"idempotency_key": "partner:parasail-liberty-2.0:e2-1"})
    # Any present header list but exactly ["async-v1"] passes; that one the
    # edge composes (G15c), and its cases are the async file's.
    add("pass:header.settlement_async", "header.settlement_async", headers=(("x-tr-settlement-mode", "sync"),))
    add("pass:header.video_providers", "header.video_providers",
        headers=(("x-quill-video-allowed-providers", "wafer"),))
    # The boot: E1's signature check and decision 8.
    for mode in ("absent", "bad_signature", "malformed", "repeated"):
        add(f"pass:boot.signature:{mode}", "boot.signature", boot=mode)
    # A kid with no boot row is boot.missing (§3), whether the row is gone or
    # the header names a kid never registered: the edge sees the same miss.
    add("pass:boot.missing:unknown_kid", "boot.missing", boot="unknown_kid")
    add("pass:boot.unverified", "boot.unverified", world={"boot": {"verified": False}})
    add("pass:boot.missing", "boot.missing", world={"boot": None})
    add("pass:policy.digest_not_accepted", "policy.digest_not_accepted",
        policy={"accepted_image_digests": [OTHER_DIGEST]})
    add("pass:policy.digest_not_accepted:none", "policy.digest_not_accepted", policy={"accepted_image_digests": []})
    # Key and workspace facts.
    add("pass:key.missing", "key.missing", body={"api_key_lookup_hash": "f" * 64})
    add("pass:key.disabled", "key.disabled", world={"key": {"disabled": True}})
    add("pass:key.expired", "key.expired", world={"key": {"expires_at": "2026-01-01T00:00:00Z"}})
    add("pass:key.scope", "key.scope", world={"key": {"scopes": ["profile"]}})
    add("pass:key.app", "key.app", world={"key": {"app_id": "app_e2_missing"}})
    add("pass:key.key_cap", "key.key_cap", world={"key": {"limit_microdollars": 10_000_000}})
    add("pass:key.key_window", "key.key_window", world={"key": {"limit_daily_microdollars": 10_000_000}})
    add("pass:key.key_window_alert", "key.key_window_alert",
        world={"key": {"limit_daily_microdollars": 1_000, "budget_alert_only": True}})
    add("pass:key.budget_strict", "key.budget_strict", world={"key": {"budget_strict": True}})
    # A strict key with no limit under step 17: Python does not lease it
    # (unfrozen row, stage_d_disabled); Go under enforce leases it, matches
    # Python's 200 byte for byte, and freezes and marks its row.
    add(
        "pass:key.budget_strict:frozen",
        "key.budget_strict",
        world={"key": {"budget_strict": True}},
        policy={
            "async_settle": NO_ASYNC_AUTHORITY,
            "fastpath_settle_mark_percent": 100,
            "fastpath_not_streaming_percent": 100,
        },
        body={"model": GEMINI},
        door=ADMIT_LEASE,
    )
    # A strict key with no limit whose counter row Python's strict reserve
    # would not match as limitless: no shard 0 (KEY_MISSING, a 402), or a
    # mirrored limit the entity does not carry (KEY_INSUFFICIENT, a 402).
    # The edge passes both under every fastpath_pilot_strict_keys mode.
    add("pass:key.budget_strict:no_row", "key.budget_strict",
        world={"key": {"budget_strict": True}, "key_limit_row": "missing"})
    add("pass:key.budget_strict:mirror_limit", "key.budget_strict",
        world={"key": {"budget_strict": True}, "key_limit_row": {"limit_micro": 1}})
    # A strict key with no limit and two usage shards: Python's authorize
    # answers it 500 (key_usage_shard_count), and the edge passes it under
    # every mode.
    add("pass:key.budget_strict:two_shards", "key.budget_strict",
        world={"key": {"budget_strict": True, "usage_shard_count": 2}})
    # A strict key's stream (docs/design/fast-admission-e2-strict-keys.md
    # section 10): with fastpath_strict_streams the key with no limit is in
    # Stage D's cohort, without it Stage D is disabled for it. Python answers
    # both on its strict path, and records its 200 for the edge to match.
    add("pass:key.budget_strict:stream", "key.budget_strict", body={"stream": True, "model": GEMINI},
        world={"key": {"budget_strict": True}}, policy={**STREAMS_POLICY, "fastpath_strict_streams": True})
    add("pass:key.budget_strict:stream_disabled", "key.budget_strict", body={"stream": True, "model": GEMINI},
        world={"key": {"budget_strict": True}}, policy=STREAMS_POLICY)
    # The same key's request that does not stream, with the switch: Stage D says
    # not_streaming of it, as of an uncapped key's.
    add("pass:key.budget_strict:not_streaming", "key.budget_strict", body={"model": GEMINI},
        world={"key": {"budget_strict": True}}, policy={**STREAMS_POLICY, "fastpath_strict_streams": True})
    # A strict key with a lifetime limit: key.key_cap, whatever the mode.
    add("pass:key.key_cap:strict", "key.key_cap",
        world={"key": {"budget_strict": True, "limit_microdollars": 10_000_000}})
    # A key with a lifetime cap that is not strict
    # (docs/design/fast-admission-e2-soft-caps.md section 7). pass:key.key_cap
    # above is one far from its cap. The base request's estimate is 2,640
    # microdollars, so ten holds are 26,400: a key with exactly that much
    # room, with one microdollar less, with room for one hold only, and
    # spent, by settled usage, by Python's in-flight holds, and by BYOK usage
    # the row counts or does not.
    cap = 10_000_000
    capped = {"limit_microdollars": cap}
    add("pass:key.key_cap:ten_holds", "key.key_cap", world={"key": capped, "key_limit_row": {"usage": cap - 26_400}})
    add("pass:key.key_cap:under_ten_holds", "key.key_cap",
        world={"key": capped, "key_limit_row": {"usage": cap - 26_399}})
    add("pass:key.key_cap:one_hold", "key.key_cap", world={"key": capped, "key_limit_row": {"usage": cap - 2_640}})
    add("pass:key.key_cap:under_one_hold", "key.key_cap", world={"key": capped, "key_limit_row": {"usage": cap - 2_639}})
    add("pass:key.key_cap:held", "key.key_cap",
        world={"key": capped, "key_limit_row": {"usage": 4_000_000, "reserved": cap - 4_000_000 - 26_399}})
    add("pass:key.key_cap:byok_counted", "key.key_cap",
        world={"key": capped, "key_limit_row": {"byok_usage": cap - 26_399}})
    add("pass:key.key_cap:byok_excluded", "key.key_cap",
        world={"key": {**capped, "include_byok_in_limit": False}, "key_limit_row": {"byok_usage": 3 * cap}})
    # Rows the edge does not answer on: none (Python's KEY_MISSING, a 402),
    # one with no limit (Python takes no hold and admits), and one whose
    # limit is not the entity's.
    add("pass:key.key_cap:no_row", "key.key_cap", world={"key": capped, "key_limit_row": "missing"})
    add("pass:key.key_cap:row_uncapped", "key.key_cap",
        world={"key": capped, "key_limit_row": {"limit_micro": None}})
    add("pass:key.key_cap:row_limit_differs", "key.key_cap",
        world={"key": capped, "key_limit_row": {"limit_micro": cap // 2}})
    # Two usage shards, each with half the cap; and the same key with one
    # shard spent, where Python's reserve finds room on the other.
    add("pass:key.key_cap:two_shards", "key.key_cap", world={"key": {**capped, "usage_shard_count": 2}})
    add("pass:key.key_cap:two_shards:one_spent", "key.key_cap",
        world={"key": {**capped, "usage_shard_count": 2}, "key_limit_row": {"usage": cap // 2}})
    # A cap with spend windows: enforcing ones, checked on the same rows,
    # and alert-only ones, which Python's authorize never checks.
    add("pass:key.key_cap:windows", "key.key_cap",
        world={"key": {**capped, "limit_daily_microdollars": 5_000_000}})
    add("pass:key.key_cap:alert_only", "key.key_cap",
        world={"key": {**capped, "limit_daily_microdollars": 1_000, "budget_alert_only": True}})
    add("pass:workspace.paused", "workspace.paused", world={"workspace": {"billing_pause_causes": ["abuse"]}})
    add("pass:workspace.deleted", "workspace.deleted", world={"workspace": {"deleted": True}})
    add("pass:workspace.federated", "workspace.federated",
        world={"workspace": {"federated_home": "https://home.example.invalid"}})
    add("pass:workspace.broadcast", "workspace.broadcast", world={"broadcast_destinations": 1})
    # Policy.
    add("pass:policy.pilot_off", "policy.pilot_off", policy={"fastpath_pilot_enabled": False})
    add("pass:policy.not_pilot_workspace", "policy.not_pilot_workspace",
        policy={"fastpath_pilot_workspaces": [OTHER_WS]})
    add("pass:policy.pilot_region", "policy.pilot_region", policy={"fastpath_pilot_regions": ["europe-west4"]})
    add("pass:policy.records_not_durable:settle_outbox", "policy.records_not_durable",
        policy={"settle_outbox_enabled": False})
    add("pass:policy.records_not_durable:activity_outbox", "policy.records_not_durable",
        policy={"activity_outbox_enabled": False})
    add("pass:policy.async_settle_shadow", "policy.async_settle_shadow",
        policy={"async_settle_shadow_workspaces": [COHORT_WS]})
    add("pass:policy.monitor_key", "policy.monitor_key", policy={"monitor_key": True})
    # Evaluation.
    add("pass:evaluate.refused:unknown_model", "evaluate.refused", body={"model": "nope/unknown-model"})
    add("pass:evaluate.refused:region_denied", "evaluate.refused", body={"model": FUGU, "region": "europe-west4"})
    add("pass:evaluate.refused:no_origin", "evaluate.refused", body={"model": BEDROCK})
    add("pass:evaluate.refused:context", "evaluate.refused", body={"model": FLASH, "estimated_input_tokens": 70_000})
    add("pass:evaluate.refused:unknown_provider", "evaluate.refused", body={"provider": {"only": ["nope-provider"]}})
    add("pass:evaluate.refused:min_privacy_spelling", "evaluate.refused", body={"provider": {"min_privacy": "secret"}})
    add("pass:evaluate.refused:min_privacy_empties", "evaluate.refused",
        body={"model": FLASH, "provider": {"min_privacy": "confidential"}})
    add("pass:evaluate.refused:unsupported_parameter", "evaluate.refused",
        body={"requested_parameters": ["tools"], "provider": {"only": ["together"]}})
    add("pass:evaluate.refused:require_parameters_not_boolean", "evaluate.refused",
        body={"provider": {"require_parameters": "true"}})
    add("pass:candidates.byok", "candidates.byok", body={"model": GEMINI}, world={"byok_providers": ["google-ai-studio"]})
    add("pass:candidates.byok:only", "candidates.byok", body={"model": GEMINI, "provider": {"usage": "byok"}},
        world={"byok_providers": ["google-ai-studio"]})
    for model_id in sorted(ESTIMATED_USAGE_SNAPSHOT_MODELS):
        add(f"pass:candidates.estimated_usage:{model_id}", "candidates.estimated_usage",
            body={"model": model_id}, catalog=(model_id,))
    add("pass:candidates.private_proxy", "candidates.private_proxy", body={"model": "trustedrouter/dev-1.0"})
    # Admission and insert.
    for status in ("busy", "off", "invalid", "failed"):
        add(f"pass:owner.{status}", f"owner.{status}", door={"Status": status})
    add("pass:owner.unreachable", "owner.unreachable", door=None)
    leased_first = (({"idempotency_key": "replayed"}, ADMIT),)
    todays_first = (({"idempotency_key": "replayed"}, {"Status": "busy"}),)
    add("pass:insert.scope_taken:same_body", "insert.scope_taken", body={"idempotency_key": "replayed"},
        prior=leased_first)
    add("pass:insert.scope_taken:header", "insert.scope_taken", headers=(("idempotency-key", "replayed"),),
        prior=leased_first)
    add("pass:insert.scope_taken:body_over_header", "insert.scope_taken", body={"idempotency_key": "replayed"},
        headers=(("idempotency-key", "other"),), prior=leased_first)
    add("pass:insert.scope_taken:different_body", "insert.scope_taken",
        body={"idempotency_key": "replayed", "max_output_tokens": 7}, prior=leased_first)
    add("pass:insert.scope_taken:todays_path", "insert.scope_taken", body={"idempotency_key": "replayed"},
        prior=todays_first)
    add("pass:insert.scope_taken:todays_path_different_body", "insert.scope_taken",
        body={"idempotency_key": "replayed", "max_output_tokens": 7}, prior=todays_first)

    # §3's content-type rule: exactly one application/json, optionally
    # charset=utf-8.
    add("answer:content_type_json_charset", content_type="application/json; charset=utf-8")
    add("pass:body.content_type:missing", "body.content_type", content_type=None)
    add("pass:body.content_type:text", "body.content_type", content_type="text/plain")
    add("pass:body.content_type:latin1", "body.content_type", content_type="application/json; charset=latin-1")
    add("pass:body.content_type:repeated", "body.content_type", headers=(("content-type", "application/json"),))
    # body.unparseable, each cause: not an object (above), a UTF-8 BOM,
    # nesting past 128, an integer over 4,000 digits, a body over 4 MiB.
    # Python's json refuses an integer over 4,300 digits and nesting past
    # its recursion limit (400 http_error); 5,000 levels and 4,001 digits it
    # takes.
    plain = (f'"model":"{GLM}"', '"estimated_input_tokens":1000', PLAIN_TAIL)
    add("pass:body.unparseable:bom", "body.unparseable", "\ufeff" + raw_body(lookup, *plain))
    add("pass:body.unparseable:depth_129", "body.unparseable",
        raw_body(lookup, *plain, '"x_deep":' + "[" * 128 + "1" + "]" * 128))
    add("pass:body.unparseable:depth_5000", "body.unparseable",
        raw_body(lookup, *plain, '"x_deep":' + "[" * 5000 + "1" + "]" * 5000))
    add("pass:body.unparseable:depth_100000", "body.unparseable",
        raw_body(lookup, *plain, '"x_deep":' + "[" * 100_000 + "1" + "]" * 100_000))
    add("answer:depth_128", None, raw_body(lookup, *plain, '"x_deep":' + "[" * 127 + "1" + "]" * 127))
    add("pass:body.unparseable:int_4001_digits", "body.unparseable", raw_body(lookup, *plain, '"x_big":' + "9" * 4001))
    add("pass:body.unparseable:int_4301_digits", "body.unparseable", raw_body(lookup, *plain, '"x_big":' + "9" * 4301))
    add("answer:int_4000_digits", None, raw_body(lookup, *plain, '"x_big":' + "9" * 4000))
    add("pass:body.unparseable:over_4_mib", "body.unparseable",
        raw_body(lookup, *plain, '"x_pad":"@@PAD@@"'),
        body_expand={"marker": "@@PAD@@", "repeat": "p", "count": 4 * 1024 * 1024})
    # An estimate past int64: the fake store keeps it (a real Spanner INT64
    # column would refuse the commit), so Python's answer here is the fake's.
    add("pass:evaluate.estimate_overflow", "evaluate.estimate_overflow",
        body={"model": GEMINI, "max_output_tokens": 2**63 - 1})
    # The schema strips the top-level keys of dict fields (str_strip_whitespace
    # on dict[str, Any]); keys that collide after the strip keep the last
    # value. Go passes on any such key, or one outside printable ASCII.
    add("pass:body.dict_key_strip:metadata", "body.dict_key_strip", body={"metadata": {" k ": "v"}})
    add("pass:body.dict_key_strip:trace", "body.dict_key_strip", body={"trace": {" id": "t"}})
    add("pass:body.dict_key_strip:provider", "body.dict_key_strip", body={"provider": {" sort": "price"}})
    add("pass:body.dict_key_strip:collide", "body.dict_key_strip", body={"metadata": {"k": "first", " k": "last"}})
    add("pass:body.dict_key_strip:non_ascii_key", "body.dict_key_strip", body={"metadata": {"clé": "v"}})
    add("pass:body.dict_key_strip:tags", "body.dict_key_strip", body={"tags": {" env ": "dev"}})
    add("pass:body.dict_key_strip:tags_collide", "body.dict_key_strip", body={"tags": {"env": "a", "env ": "b"}})
    add("answer:extra_null_dropped", None, raw_body(lookup, *plain, '"x_null":null,"x_kept":"v"'))
    add("answer:nested_null_kept", body={"metadata": {"k": None}, "x_list": [None]})
    add("answer:app_categories_empty", body={"app_categories": []})
    # Idempotency-Key header edges: a byte outside ASCII (Starlette decodes
    # the header as latin-1) and the header sent twice (Starlette reads the first).
    add("pass:header.idempotency_key:non_ascii", "header.idempotency_key", headers=(("idempotency-key", "clé-1"),))
    add("pass:header.idempotency_key:repeated", "header.idempotency_key",
        headers=(("idempotency-key", "first-key"), ("idempotency-key", "second-key")))
    # Internal-only models with an ordinary key (decision 19).
    add("pass:body.internal_model:monitor", "body.internal_model", body={"model": "trustedrouter/monitor"})
    add("pass:body.internal_model:fortanix_test", "body.internal_model", body={"model": "trustedrouter/fortanix-test"})
    add("pass:body.internal_model:fallback", "body.internal_model", body={"models": ["trustedrouter/monitor"]})
    # Merged tags Python refuses: count, bytes, corrupt stored tags.
    add("pass:tags.merged_invalid:over_50", "tags.merged_invalid", body={"tags": {f"r{i}": "v" for i in range(25)}},
        world={"key": {"tags": {f"k{i}": "v" for i in range(30)}}})
    add("pass:tags.merged_invalid:over_4096_bytes", "tags.merged_invalid",
        body={"tags": {f"r{i}": "v" * 250 for i in range(9)}},
        world={"key": {"tags": {f"k{i}": "v" * 250 for i in range(9)}}})
    add("pass:tags.merged_invalid:corrupt_stored", "tags.merged_invalid", stored_key_tags={"bad!": "x"})
    # Facts Python reads strongly and the leased path does not refuse on.
    add("pass:workspace.missing", "workspace.missing", workspace_row=False)
    add("pass:workspace.in_debt", "workspace.in_debt", world={"credit_row": {"in_debt": True}})
    add("pass:workspace.tier:low", "workspace.tier", world={"credit_row": {"trust_tier": 0}})
    add("pass:workspace.tier:latched", "workspace.tier",
        world={"credit_row": {"trust_latched_at": "2026-10-18T00:00:00Z"}})
    # A freshly resolved shadow on a plane with a configured home needs no remote call.
    add("pass:key.federated", "key.federated", world={"key": {"federated_home": "https://home.example.invalid"}})
    # The leased insert refused with nothing applied: proven (§8.4's Failed),
    # and not provably (Go's Unknown, the 503).
    add("pass:insert.failed:invalid_argument", "insert.failed", insert="invalid_argument")
    add("unavailable:insert_failed_precondition", insert="failed_precondition")
    add("unavailable:insert_aborted", insert="aborted")
    # A read-back answers from the stored authorization: tags sorted (§6).
    add("answer:insert_unknown_landed_tags", insert="unknown_landed", body={"tags": {"zeta": "1", "alpha": "2"}},
        world={"key": {"tags": {"mid": "k", "beta": "k"}}})
    # The owner's end of life: another offset, and a fraction past microseconds.
    add("answer:end_of_life_offset", door={**ADMIT, "EndOfLife": "2026-10-19T07:00:00+02:00"})
    add("answer:end_of_life_nanoseconds", door={**ADMIT, "EndOfLife": "2026-10-19T05:00:00.123456789Z"})
    add("answer:end_of_life_offset_nanoseconds", door={**ADMIT, "EndOfLife": "2026-10-18T23:30:00.987654321-05:30"})
    return out


# ------------------------------------------------------------------ async --

# The async file's routes (G15 design §6.1, P6): billing_snapshot.Candidate
# takes every provider's Credits endpoint, and the snapshot fixture has no
# openai or anthropic route, so the file's snapshot is the fixture's catalog
# plus these: both publishers' direct routes, and resold ones. Synthetic prices.
GPT41, GPT41_MINI, GPT41_NANO = "openai/gpt-4.1", "openai/gpt-4.1-mini", "openai/gpt-4.1-nano"
GPT5_MINI, SONNET = "openai/gpt-5-mini", "anthropic/claude-sonnet-4.5"
# Fixture-only model ids, so no lifecycle rule for a real one moves them.
OPEN_WEIGHTS, OPUS = "openai/open-weights-fixture", "anthropic/claude-opus-fixture"
ASYNC_MODELS: tuple[Model, ...] = (
    SNAPSHOT_VECTORS._model(GPT41, "openai"), SNAPSHOT_VECTORS._model(GPT41_MINI, "openai"),
    SNAPSHOT_VECTORS._model(GPT41_NANO, "openai"), SNAPSHOT_VECTORS._model(GPT5_MINI, "openai"),
    SNAPSHOT_VECTORS._model(SONNET, "anthropic", context_length=1_000_000),
    SNAPSHOT_VECTORS._model(OPEN_WEIGHTS, "openai"),
    SNAPSHOT_VECTORS._model(OPUS, "anthropic", context_length=1_000_000),
)
ASYNC_ENDPOINTS: tuple[ModelEndpoint, ...] = (
    SNAPSHOT_VECTORS._endpoint(GPT41, "openai", "Credits", 2_000_000, 8_000_000),
    SNAPSHOT_VECTORS._endpoint(GPT41_MINI, "openai", "Credits", 400_000, 1_600_000),
    # A request price build_snapshot refuses: published as 0 in the price
    # and billing_valid false (§3.2, "The lost fact").
    SNAPSHOT_VECTORS._endpoint(GPT41_NANO, "openai", "Credits", 100_000, 400_000, request_price_microdollars=0.5),
    SNAPSHOT_VECTORS._endpoint(GPT5_MINI, "openai", "Credits", 250_000, 2_000_000),
    # The same model through azure with a request fee, which Candidate
    # refuses (§4.4): an integer, so billing_valid stays true.
    SNAPSHOT_VECTORS._endpoint(GPT5_MINI, "azure", "Credits", 250_000, 2_000_000, request_price_microdollars=1),
    # Two tiers, split at 200,000 prompt tokens.
    SNAPSHOT_VECTORS._endpoint(SONNET, "anthropic", "Credits", 3_000_000, 15_000_000, price_tiers=(
        PriceTier(200_000, 3_000_000, 15_000_000, 300_000), PriceTier(None, 6_000_000, 22_500_000, 600_000))),
    # An openai/ model only resellers serve: neither route is its publisher's.
    # amazon-bedrock among them relays an inclusive count for it.
    SNAPSHOT_VECTORS._endpoint(OPEN_WEIGHTS, "together", "Credits", 150_000, 600_000),
    SNAPSHOT_VECTORS._endpoint(OPEN_WEIGHTS, "fireworks", "Credits", 160_000, 620_000),
    SNAPSHOT_VECTORS._endpoint(OPEN_WEIGHTS, "amazon-bedrock", "Credits", 170_000, 640_000),
    # An anthropic/ model direct and resold: anthropic's input count excludes
    # cached tokens, and so do google-vertex's and amazon-bedrock's for an
    # anthropic/ model, which the enclave relays Anthropic-native usage for
    # (the convention follows the provider slug and the model id). The
    # google-vertex reseller has two tiers with explicit cached rates.
    SNAPSHOT_VECTORS._endpoint(OPUS, "anthropic", "Credits", 5_000_000, 25_000_000),
    SNAPSHOT_VECTORS._endpoint(OPUS, "google-vertex", "Credits", 5_000_000, 25_000_000, price_tiers=(
        PriceTier(200_000, 5_000_000, 25_000_000, 500_000), PriceTier(None, 10_000_000, 37_500_000, 1_000_000))),
    SNAPSHOT_VECTORS._endpoint(OPUS, "amazon-bedrock", "Credits", 5_000_000, 25_000_000),
)
# (provider, model) pairs for which the async file's header records
# provider_contracts.provider_input_excludes_cache: the rule's two keys, in
# every combination the catalog and the fixture reach.
CONVENTION_PAIRS: tuple[tuple[str, str], ...] = (
    ("anthropic", SONNET), ("anthropic", OPUS), ("anthropic", GPT41), ("anthropic", "x"),
    ("amazon-bedrock", OPUS), ("amazon-bedrock", "anthropic/claude-sonnet-5"), ("amazon-bedrock", OPEN_WEIGHTS),
    ("amazon-bedrock", GLM), ("amazon-bedrock", "anthropic"), ("amazon-bedrock", "Anthropic/claude-x"),
    ("google-vertex", OPUS), ("google-vertex", "anthropic/claude-sonnet-4.6"), ("google-vertex", GEMINI),
    ("google-vertex", "anthropic/"), ("openai", GPT41), ("openai", OPUS), ("azure", GPT5_MINI), ("together", OPUS),
    ("together", OPEN_WEIGHTS), ("fireworks", OPEN_WEIGHTS), ("deepinfra", "anthropic/claude-opus-5"),
    ("google-ai-studio", GEMINI), ("sakana", FUGU), ("", OPUS), ("anthropic ", OPUS), ("amazon-bedrock ", OPUS),
)
ASYNC_SNAPSHOT_REVISION = "golden-fixture-async"
# Spellings of requested models, programs and not, for which the async file's
# header records async_settle.names_program_model: printable ASCII, as every
# model string the edge reads is.
PROGRAM_NAME_SPELLINGS: tuple[str, ...] = (
    "trustedrouter/auto", "trustedrouter/auto:nitro", "trustedrouter/auto-routing", "trustedrouter/zdr",
    "trustedrouter/dev-1.0", "trustedrouter/monitor", "trustedrouter/polyphemus-1.0", "trustedrouter/not-listed",
    "trustedrouter/", "trustedrouter", "nyte/auto", "nyte/auto-routing:floor", "nyte/not-listed", "nyte/", "nyte",
    "TrustedRouter/auto", "TRUSTEDROUTER/AUTO", "NYTE/auto", "Nyte/Auto-Routing", " trustedrouter/auto ",
    "parasail/liberty-2.0", "parasail/liberty-2.0:nitro", "parasail/liberty-2.0-2026-01-01",
    "Parasail/Liberty-2.0", "parasail/liberty-2", "parasail/liberty", "parasail/another-model",
    "trustedrouterx/auto", "xtrustedrouter/auto", "trusted/router", "openai/trustedrouter/auto",
    "system1models/a-model", "system1models-eu/a-model", "minimax/minimax-m3-1-flash", "",
    GPT41, GPT41 + ":nitro", GPT41 + "-2026-01-01", "gpt-4.1", GPT5_MINI, SONNET, OPEN_WEIGHTS, OPUS,
    FLASH, TENCENT_FLASH, GLM, GLM + ":floor", GEMINI, FUGU, BEDROCK, INKLING, "Qwen/a-model",
)
# The members an async-v1 answer can add, in the order they can appear (§2.2).
ASYNC_MEMBERS = ("async_eligible", "billing_snapshot", "billing_snapshot_hash", "settlement_ticket",
                 "settlement_status_url")
# §2.2's shapes by the members present: none, A (false only), B (admission
# off: the frozen snapshot and its hash), C (admission on: a ticket).
ASYNC_SHAPES = {
    (): "none", ASYNC_MEMBERS[:1]: "A", ASYNC_MEMBERS[:3]: "B", ASYNC_MEMBERS: "C",
}
# The members a stream Stage D lets in carries right after stage_d.
STREAM_PRICING = ["candidate_prices", "cap_micro"]


def async_snapshot_inputs() -> Any:
    inputs = SNAPSHOT_VECTORS.fixture_inputs()
    return dataclasses.replace(
        inputs,
        providers={**inputs.providers, **{slug: PROVIDERS[slug] for slug in (
            "anthropic", "azure", "google-vertex", "openai")}},
        models=(*inputs.models, *ASYNC_MODELS), endpoints=(*inputs.endpoints, *ASYNC_ENDPOINTS),
    )


def async_snapshot_body() -> bytes:
    """The routing snapshot the async cases are composed over: the fixture's
    compile (routing_snapshot_vectors.py: instant, horizon, settings, plane)
    over the fixture's catalog plus the async routes."""
    return canonical_snapshot_bytes(compile_routing_snapshot(
        at=SNAPSHOT_VECTORS.COMPILED_AT, horizon=SNAPSHOT_VECTORS.HORIZON_SECONDS,
        settings=SNAPSHOT_VECTORS.fixture_settings(), source_revision=ASYNC_SNAPSHOT_REVISION,
        plane=Plane(cloud="gcp", region="us-central1"), inputs=async_snapshot_inputs(),
    ))


def async_shape(response: str) -> str:
    """§2.2's shape of a 200's async members; they sit, in order, between
    stage_d and tags (§2.1), after the frozen pricing a stream Stage D lets
    in carries beside stage_d (candidate_prices and cap_micro,
    docs/design/fast-admission-streams.md section 8.4)."""
    data = json.loads(response)["data"]
    keys = list(data)
    present = tuple(key for key in keys if key in ASYNC_MEMBERS)
    if present not in ASYNC_SHAPES:
        raise AssertionError(f"async members {present} are none of §2.2's shapes")
    if present:
        start = keys.index("stage_d") + 1
        if keys[start:start + 2] == STREAM_PRICING:
            start += 2
        if tuple(keys[start:start + len(present)]) != present or keys[start + len(present)] != "tags":
            raise AssertionError("the async members are not between stage_d and tags")
    return ASYNC_SHAPES[present]


ASYNC_BODY: dict[str, Any] = {**BASE_BODY, "model": GPT41}


def async_cases() -> list[dict[str, Any]]:
    """§6.1's P6 cases. A name carries the shape Python answers (async.A,
    async.B, async.C or async.none; an affinity case async.warm_<shape>.cold_<shape>)
    and, for shape A, the §2.3 branch."""
    out: list[dict[str, Any]] = []

    def add(name: str, reason: str | None = None, body: dict[str, Any] | str | None = None, *,
            headers: tuple[tuple[str, str], ...] = ASYNC_V1, **kwargs: Any) -> None:
        out.append(make_case(name, reason, body, headers=headers, base_policy=ASYNC_POLICY, base_body=ASYNC_BODY,
                             **kwargs))

    lookup = lookup_hash(DEFAULT_KEY["hash"])
    # Shape B: every check passes, admission off.
    add(f"answer:async.B:single:{GPT41}")
    add(f"answer:async.B:single:{GPT41}@late", at="late")
    add(f"answer:async.B:single:{GPT41_MINI}", body={"model": GPT41_MINI})
    add(f"answer:async.B:tiered:{SONNET}", body={"model": SONNET})
    add(f"answer:async.B:tiered:{SONNET}:over_first_tier", body={"model": SONNET, "estimated_input_tokens": 250_000})
    # Several candidates, and the mixed-provider set build_snapshot accepts
    # (each candidate is validated alone); the snapshot lists them sorted by
    # endpoint_id, not in route order: openai first in the route, anthropic
    # first in the snapshot. The route_order_sorted case is the same set
    # routed anthropic first, where both orders agree.
    add(f"answer:async.B:mixed_provider:{GPT41}+{SONNET}", body={"models": [SONNET]})
    add(f"answer:async.B:several:{GPT41}+{GPT41_MINI}+{SONNET}", body={"models": [GPT41_MINI, SONNET]})
    add(f"answer:async.B:route_order_sorted:{SONNET}+{GPT41}", body={"model": SONNET, "models": [GPT41]})
    add("answer:async.B:invocation_nonce", body={"invocation_nonce": "nonce-e2-async-1"})
    # Every enclave authorize carries the request-log id: a declared member,
    # so the request keeps shape B (an undeclared one is shape A, below).
    add("answer:async.B:gateway_request_id", body={"gateway_request_id": REQUEST_LOG_ID})
    add("answer:async.B:route_type:responses", body={"route_type": "responses"})
    add("answer:async.B:ordinary_parameters", body={"requested_parameters": sorted(ORDINARY_PARAMETERS)})
    add("pass:body.service_tier:async.B:default", "body.service_tier", body={"service_tier": "default"})
    # Shape A, each §2.3 branch the fixture can express.
    add("answer:async.A:undeclared_member", body={"x_extra": "v"})
    add("answer:async.A:route_type:messages", body={"route_type": "messages"})
    add("answer:async.A:route_type:absent", body={"route_type": None})
    add("answer:async.A:route_type:embeddings", body={"route_type": "embeddings"})
    add("answer:async.A:route_type:decide", body={"route_type": "decide"})
    add("answer:async.A:input_modalities:text", body={"input_modalities": ["text"]})
    add("answer:async.A:input_modalities:null", None, raw_body(
        lookup, f'"model":"{GPT41}"', '"estimated_input_tokens":1000', '"input_modalities":null', PLAIN_TAIL))
    # An image, without async_settle_image_input and with it: then a list of
    # nothing but text and images no longer keeps a ticket from the request.
    # (No fixture route takes audio or video; the tests of the rule have those.)
    pictures = {"model": TENCENT_FLASH, "input_modalities": ["text", "image"]}
    images: dict[str, Any] = {"async_settle": {"image_input": True}}
    add("answer:async.A:input_modalities:text+image", body=pictures)
    add("answer:async.B:image_input:text+image", body=pictures, policy=images)
    add("answer:async.B:image_input:image", body={**pictures, "input_modalities": ["image"]}, policy=images)
    add("answer:async.B:image_input:text", body={"input_modalities": ["text"]}, policy=images)
    add("answer:async.B:image_input:responses", body={**pictures, "route_type": "responses"}, policy=images)
    add("answer:async.A:input_modalities:empty:image_input", body={"input_modalities": []}, policy=images)
    add("answer:async.A:input_modalities:null:image_input", None, raw_body(
        lookup, f'"model":"{GPT41}"', '"estimated_input_tokens":1000', '"input_modalities":null', PLAIN_TAIL),
        policy=images)
    # A requested parameter outside ORDINARY_PARAMETERS, alone and among
    # ordinary ones: shape A. Tools, a reasoning setting and the sampling
    # parameters are ordinary (shape B). A cost reservation beside them
    # cannot be recorded here: authorize answers 400 for one on a chat or
    # responses route, which a hosted tool never uses.
    add(f"answer:async.A:requested_parameter:{UNLISTED_PARAMETER}",
        body={"requested_parameters": [UNLISTED_PARAMETER]})
    add(f"answer:async.A:requested_parameter:{UNLISTED_PARAMETER}_among_ordinary",
        body={"requested_parameters": ["temperature", "tools", UNLISTED_PARAMETER]})
    add("answer:async.B:requested_parameters:tools",
        body={"requested_parameters": ["parallel_tool_calls", "tool_choice", "tools"]})
    add("answer:async.B:requested_parameters:reasoning", body={"requested_parameters": ["reasoning"]})
    # Every provider's Credits endpoint is a candidate the snapshot takes,
    # whatever the model's publisher: a model only resellers serve (one of
    # them amazon-bedrock, from a qualified gateway region), a publisher that
    # is neither openai nor anthropic serving its own, another provider's
    # tiers, an anthropic/ model direct and resold by the two resellers
    # relaying Anthropic-native usage (every candidate cache-exclusive), and
    # a fallback that adds five resellers to an openai route.
    add(f"answer:async.B:resold:{GLM}", body={"model": GLM})
    add(f"answer:async.B:resold:{OPEN_WEIGHTS}", body={"model": OPEN_WEIGHTS, "region": "us-central1"})
    add(f"answer:async.B:own_publisher:{FLASH}", body={"model": FLASH})
    add(f"answer:async.B:tiered:{GEMINI}", body={"model": GEMINI})
    add(f"answer:async.B:resold_claude:{OPUS}", body={"model": OPUS, "region": "us-central1"})
    add(f"answer:async.B:several_providers:{GPT41}+{GLM}", body={"models": [GLM]})
    # Eligibility's partner: a TrustedRouter program or alias named as the
    # model or as a fallback (async_settle.names_program_model). The edge's
    # evaluator passes a request naming one before the compose
    # (evaluate.pass), so each records Python's shape A beside that pass.
    add("pass:evaluate.pass:async.A:partner:trustedrouter/auto", "evaluate.pass",
        body={"model": "trustedrouter/auto"})
    add("pass:evaluate.pass:async.A:partner:trustedrouter/zdr", "evaluate.pass",
        body={"model": "trustedrouter/zdr"})
    add(f"pass:evaluate.pass:async.A:partner:fallback:{GPT41}+trustedrouter/auto", "evaluate.pass",
        body={"models": ["trustedrouter/auto"]})
    # Eligibility's private_tier_basis: a candidate whose provider reports its
    # own price tier basis, alone or among others.
    add(f"answer:async.A:private_tier_basis:{FUGU}", body={"model": FUGU})
    add(f"answer:async.A:private_tier_basis:{GPT41}+{FUGU}", body={"models": [FUGU]})
    add(f"answer:async.A:candidate_refused:{GPT5_MINI}@azure", body={"model": GPT5_MINI})
    add(f"answer:async.A:candidate_refused:{GPT41}+{GPT5_MINI}@azure", body={"models": [GPT5_MINI]})
    add(f"answer:async.A:billing_valid_false:{GPT41_NANO}", body={"model": GPT41_NANO})
    add(f"answer:async.A:billing_valid_false:{GPT41}+{GPT41_NANO}", body={"models": [GPT41_NANO]})
    add("answer:async.A:ticket_authority_false", policy={"async_settle": {"ticket_authority": False}})
    # Shape A where the edge passes: Python's answer is recorded with its
    # bytes. typed_records false (Eligibility's untyped): Python leases only
    # with typed request records (storage_gcp._authorize_gateway_leased raises
    # without them), so the case runs with the pilot off, which the edge
    # passes as policy.pilot_off, and Python answers unleased.
    add("pass:policy.pilot_off:async.A:typed_records_false", "policy.pilot_off",
        policy={"async_settle": {"typed_records": False}, "fastpath_pilot_enabled": False})
    # A replay, and authorization facts Eligibility excludes.
    add("pass:insert.scope_taken:async.A:replay", "insert.scope_taken", body={"idempotency_key": "async-replayed"},
        prior=(({"idempotency_key": "async-replayed"}, ADMIT),))
    add("pass:body.priced_extra:async.A:receipt_fee", "body.priced_extra", body={"inference_receipt": True})
    add("pass:key.federated:async.A", "key.federated",
        world={"key": {"federated_home": "https://home.example.invalid"}})
    # §4.4's affinity case: fallbacks off, the cold choice openai (shape B),
    # the remembered azure endpoint (its request fee refused by Candidate,
    # shape A).
    add(f"answer:cache_affinity:async.warm_A.cold_B:{GPT5_MINI}",
        body={"model": GPT5_MINI, "cache_affinity_key": "c" * 64, "provider": {"allow_fallbacks": False}},
        affinity=((f"{GPT5_MINI}@azure/prepaid", 1.0),))
    # A re-rank that keeps the set (fallbacks on, partition none moves the
    # remembered gpt-4.1-mini first): shape B both ways, the same snapshot.
    add(f"answer:cache_affinity:async.warm_B.cold_B:{GPT41}+{GPT41_MINI}",
        body={"models": [GPT41_MINI], "cache_affinity_key": "c" * 64,
              "provider": {"sort": {"sort": "latency", "partition": "none"}}},
        affinity=((f"{GPT41_MINI}@openai/prepaid", 1.0),))
    # The edge passes these on its policy: admission on (Python tickets the
    # request: recorded as shape C, never the ticket; the ticket's claims
    # need the body's invocation_nonce, without which Python answers shape
    # A), and its async switch off. The cohort workspace is a fast-path
    # pilot one, so admission covers it only through the overlap list (§4.5).
    add("pass:policy.async_admission:async.C", "policy.async_admission",
        body={"invocation_nonce": "nonce-e2-async-admission"}, policy={"async_settle": OVERLAP_ADMISSION})
    add("pass:policy.async_admission:async.A:no_invocation_nonce", "policy.async_admission",
        policy={"async_settle": OVERLAP_ADMISSION})
    # Admission on for a pilot set (§4.1, per workspace): the policy names it
    # in async_settle.admission_workspaces. A set naming the key's workspace
    # passes as above (Python tickets it); one leaving it out is answered as
    # with admission off, Python's own shape B or A for that workspace (no
    # ticket, no status URL, even with an invocation_nonce to sign with).
    add("pass:policy.async_admission:async.C:admission_workspaces_named", "policy.async_admission",
        body={"invocation_nonce": "nonce-e2-async-admission"},
        policy={"async_settle": {**OVERLAP_ADMISSION, "admission_workspaces": [COHORT_WS, OTHER_WS]}})
    # Async settle takes no request the fast path takes (§4.5): without the
    # overlap list, admission leaves the fast-path cohort workspace out with
    # no pilot set (every workspace) or one naming it. The policy says so in
    # async_settle.admission_excluded_workspaces, and the edge answers as
    # with admission off, Python's own shape B or A.
    add("answer:async.B:fastpath_excluded", body={"invocation_nonce": "nonce-e2-async-admission"},
        policy={"async_settle": {"admission_enabled": True}})
    add("answer:async.B:fastpath_excluded:admission_workspaces_named",
        body={"invocation_nonce": "nonce-e2-async-admission"},
        policy={"async_settle": {"admission_enabled": True, "admission_workspaces": [COHORT_WS, OTHER_WS]}})
    add("answer:async.A:route_type:embeddings:fastpath_excluded",
        body={"route_type": "embeddings", "invocation_nonce": "nonce-e2-async-admission"},
        policy={"async_settle": {"admission_enabled": True}})
    add("answer:async.B:admission_workspaces_other", body={"invocation_nonce": "nonce-e2-async-admission"},
        policy={"async_settle": {"admission_enabled": True, "admission_workspaces": [OTHER_WS]}})
    add("answer:async.A:route_type:embeddings:admission_workspaces_other",
        body={"route_type": "embeddings", "invocation_nonce": "nonce-e2-async-admission"},
        policy={"async_settle": {"admission_enabled": True, "admission_workspaces": [OTHER_WS]}})
    add("pass:async.off:async.B", "async.off", policy={"async_settle": {"edge_decide": False}})
    # Python itself leases and signs these answers. Publication facts are
    # explicit here; they do not depend on the new Python setting.
    add("answer:async.C:edge_tickets", body={"invocation_nonce": "nonce-e2-async-admission"},
        policy={"async_settle": {**OVERLAP_ADMISSION, "edge_tickets": True}})
    add("answer:async.C:edge_tickets:gateway_request_id",
        body={"invocation_nonce": "nonce-e2-async-admission", "gateway_request_id": REQUEST_LOG_ID},
        policy={"async_settle": {**OVERLAP_ADMISSION, "edge_tickets": True}})
    add("answer:async.C:edge_tickets:listed:read_back",
        body={"invocation_nonce": "nonce-e2-async-admission", "route_type": "responses"},
        insert="unknown_landed",
        policy={"async_settle": {**OVERLAP_ADMISSION, "edge_tickets": True,
                                 "edge_ticket_workspaces": [COHORT_WS]}})
    add("answer:async.C:edge_tickets:stream", body={"stream": True, "invocation_nonce": "nonce-e2-async-admission"},
        policy={"fastpath_edge_streams": True, "fastpath_pilot_streams": True, "reap_snapshot_booking_enabled": True,
                "async_settle": {**OVERLAP_ADMISSION, "edge_tickets": True}})
    # The same answers with Python's admission admitting the workspace: the
    # ticket is eligible, async_eligible is true and the 200 carries
    # invocation_nonce after idempotent_replay (gateway.py), which the
    # enclave holds to the ticket's claim before it settles asynchronously.
    # Fresh, read back after an insert whose outcome was not known, and a
    # stream. A body that sends no nonce is not recorded with them: the
    # enclave sends one with every authorize, Python signs no ticket
    # without it (it answers async_eligible false alone), and the edge,
    # which asks for a ticket Python then declines, keeps its snapshot
    # answer; both are ineligible.
    add("answer:async.C:edge_tickets:eligible", body={"invocation_nonce": "nonce-e2-async-admission"},
        policy={"async_settle": {**OVERLAP_ADMISSION, "edge_tickets": True}}, admits=True)
    add("answer:async.C:edge_tickets:eligible:read_back",
        body={"invocation_nonce": "nonce-e2-async-admission", "route_type": "responses"},
        insert="unknown_landed",
        policy={"async_settle": {**OVERLAP_ADMISSION, "edge_tickets": True}}, admits=True)
    add("answer:async.C:edge_tickets:eligible:stream",
        body={"stream": True, "invocation_nonce": "nonce-e2-async-admission"},
        policy={"fastpath_edge_streams": True, "fastpath_pilot_streams": True, "reap_snapshot_booking_enabled": True,
                "async_settle": {**OVERLAP_ADMISSION, "edge_tickets": True}}, admits=True)
    # The same with an image in the request.
    for label, stream, admits in (("", False, False), (":eligible", False, True), (":eligible:responses", False, True),
                                  (":eligible:stream", True, True)):
        add(f"answer:async.C:edge_tickets:image_input{label}",
            body={**pictures, "invocation_nonce": "nonce-e2-async-admission", **({"stream": True} if stream else {}),
                  **({"route_type": "responses"} if label.endswith(":responses") else {})},
            policy={**({"fastpath_edge_streams": True, "fastpath_pilot_streams": True,
                        "reap_snapshot_booking_enabled": True} if stream else {}),
                    "async_settle": {**OVERLAP_ADMISSION, "edge_tickets": True, "image_input": True}}, admits=admits)
    leased_cases(add)
    async_streams_cases(add)
    async_messages_cases(add)
    # Any header list but exactly ["async-v1"] adds nothing (§2.1). With no
    # header the edge answers; any present header but exactly async-v1 it
    # passes (header.settlement_async, which G15c keeps for these), and the
    # case records Python's no-additions bytes.
    add("answer:async.none:header:absent", headers=())
    for label, headers in (
        ("sync", ((SETTLEMENT_MODE, "sync"),)),
        ("repeated", (*ASYNC_V1, *ASYNC_V1)),
        ("repeated_with_sync", (*ASYNC_V1, (SETTLEMENT_MODE, "sync"))),
        ("upper_case", ((SETTLEMENT_MODE, "ASYNC-V1"),)),
        ("mixed_case", ((SETTLEMENT_MODE, "Async-v1"),)),
        ("leading_space", ((SETTLEMENT_MODE, " async-v1"),)),
        ("trailing_space", ((SETTLEMENT_MODE, "async-v1 "),)),
        ("surrounding_tabs", ((SETTLEMENT_MODE, "\tasync-v1\t"),)),
        ("async-v2", ((SETTLEMENT_MODE, "async-v2"),)),
        ("empty", ((SETTLEMENT_MODE, ""),)),
    ):
        add(f"pass:header.settlement_async:async.none:{label}", "header.settlement_async", headers=headers)
    # The header's name is case-insensitive; only its value is exact.
    add("answer:async.B:header_name_case", headers=(("X-TR-Settlement-Mode", "async-v1"),))
    return out


def leased_cases(add: Any) -> None:
    """Leased answers (docs/design/fast-admission-e2-g15-async.md, "Leased
    answers"; fast-admission-widening.md section 9.1). In all mode with
    admission on and no async pilot set, admission covers the cohort
    workspace, yet Python's answer to a request its pilot leased is the
    admission-off one: shape B or A, no ticket, even with an invocation_nonce
    to sign with. Without the policy's edge_leased the edge passes it
    (policy.async_admission) and Python answers that; with it, the edge
    composes and answers it, Python's leased bytes. The overlap list's
    workspace is still ticketed, so the edge passes it; the reserved list's
    is outside admission, answered as before. A later gate passes with its
    own reason, as for a workspace outside admission: a key cap (Python does
    not lease it, so it tickets it), the async switch off (Python leases it)."""
    nonce = {"invocation_nonce": "nonce-e2-async-admission"}
    streams = {"fastpath_pilot_streams": True, "fastpath_edge_streams": True, "reap_snapshot_booking_enabled": True}
    leased = {**ALL_MODE, "async_settle": LEASED_ADMISSION}
    add("pass:policy.async_admission:async.B:all_mode:leased_member_absent", "policy.async_admission", body=nonce,
        policy={**ALL_MODE, "async_settle": {"admission_enabled": True}})
    add("answer:async.B:leased", body=nonce, policy=leased)
    add(f"answer:async.B:leased:tiered:{SONNET}", body={**nonce, "model": SONNET}, policy=leased)
    add("answer:async.A:route_type:embeddings:leased", body={**nonce, "route_type": "embeddings"}, policy=leased)
    add(f"answer:async.A:requested_parameter:{UNLISTED_PARAMETER}:leased",
        body={"requested_parameters": [UNLISTED_PARAMETER]}, policy=leased)
    add("answer:async.B:leased:stream", body={**nonce, "stream": True}, policy={**leased, **streams})
    add("answer:async.B:leased:reserved", body=nonce,
        policy={**ALL_MODE, "async_settle": {**LEASED_ADMISSION, "fastpath_reserved_workspaces": [COHORT_WS]}})
    add("pass:policy.async_admission:async.C:leased:overlap", "policy.async_admission", body=nonce,
        policy={**ALL_MODE, "async_settle": {**LEASED_ADMISSION, "fastpath_overlap_workspaces": [COHORT_WS]}})
    add("pass:key.key_cap:async.C:leased", "key.key_cap", body=nonce, policy=leased,
        world={"key": {"limit_microdollars": 10_000_000}})
    add("pass:async.off:async.B:leased", "async.off", body=nonce,
        policy={**ALL_MODE, "async_settle": {**LEASED_ADMISSION, "edge_decide": False}})
    add("pass:body.stream:async.B:leased:member_absent", "body.stream", body={**nonce, "stream": True},
        policy={**leased, **streams, "fastpath_edge_streams": False})
    # Edge tickets beside the leased answers: a workspace edge tickets cover
    # takes the ticket path whatever edge_leased says. On the overlap list,
    # so Python's own leased answer is the signed shape C the edge splices.
    add("answer:async.C:edge_tickets:leased:overlap_listed", body=nonce,
        policy={**ALL_MODE, "async_settle": {**LEASED_ADMISSION, "fastpath_overlap_workspaces": [COHORT_WS],
                                             "edge_tickets": True}})


def async_messages_cases(add: Any) -> None:
    """Async-v1 /v1/messages requests of a workspace that step 15 covers
    (docs/design/fast-admission-messages.md section 2), streamed and not. One
    that Python leases carries the snapshot that it froze (shape B). One that it
    does not, a key with a lifetime cap here, has none to carry, and its answer
    is async_eligible false alone (shape A), while Go composes the leased one
    for the shadow under fastpath_pilot_soft_caps: the shadow compares it with
    Go's own decision without a lease."""
    policy = {"fastpath_pilot_streams": True, "fastpath_edge_streams": True, "reap_snapshot_booking_enabled": True,
              "fastpath_settle_mark_percent": 100, "fastpath_messages_percent": 100}
    for name, body in (("", {"route_type": "messages"}), (":stream", {"route_type": "messages", "stream": True})):
        add(f"answer:async.B:messages{name}", body=body, policy=policy, door=ADMIT_LEASE)
        add(f"pass:key.key_cap:async.A:messages{name}", "key.key_cap", body=body, policy=policy,
            world={"key": {"limit_microdollars": 10_000_000}})


def async_streams_cases(add: Any) -> None:
    """Async-v1 streams (docs/design/fast-admission-streams.md section 8.5.1).
    Python answers an async-v1 stream for a workspace its admission leaves
    out as it answers the same request without stream: authorize_additions
    reads body.stream only into Eligibility.streamed, which no exclusion and
    no snapshot member reads (only a ticket's claims carry it, and a ticket
    is admission's), so the stream's leased 200 carries the same shape A or
    B members. Go composes it as it composes the non-stream one; a workspace
    admission covers passes policy.async_admission, and a stream the pilot
    would not lease passes with the pilot's reason, as without the header."""
    streams = {"fastpath_pilot_streams": True, "fastpath_edge_streams": True, "reap_snapshot_booking_enabled": True}
    add("answer:async.B:stream", body={"stream": True}, policy=streams)
    add("answer:async.B:stream:route_type:responses", body={"stream": True, "route_type": "responses"},
        policy=streams)
    add(f"answer:async.B:stream:mixed_provider:{GPT41}+{SONNET}", body={"stream": True, "models": [SONNET]},
        policy=streams)
    add(f"answer:async.B:stream:resold:{GLM}", body={"stream": True, "model": GLM}, policy=streams)
    add("pass:evaluate.pass:async.A:partner:trustedrouter/auto:stream", "evaluate.pass",
        body={"stream": True, "model": "trustedrouter/auto"}, policy=streams)
    add(f"answer:async.A:requested_parameter:{UNLISTED_PARAMETER}:stream",
        body={"stream": True, "requested_parameters": [UNLISTED_PARAMETER]}, policy=streams)
    add("answer:async.B:stream:admission_workspaces_other",
        body={"stream": True, "invocation_nonce": "nonce-e2-async-admission"},
        policy={**streams, "async_settle": {"admission_enabled": True, "admission_workspaces": [OTHER_WS]}})
    # Without fastpath_edge_streams the stream passes as body.stream,
    # composed for the shadow alone: Python's leased answer recorded beside it.
    add("pass:body.stream:async.B:member_absent", "body.stream", body={"stream": True},
        policy={**streams, "fastpath_edge_streams": False})
    add("answer:async.B:stream:fastpath_excluded",
        body={"stream": True, "invocation_nonce": "nonce-e2-async-admission"},
        policy={**streams, "async_settle": {"admission_enabled": True}})
    # Python's admission covers the workspace: a ticket is Python's.
    add("pass:policy.async_admission:async.C:stream", "policy.async_admission",
        body={"stream": True, "invocation_nonce": "nonce-e2-async-admission"},
        policy={**streams, "async_settle": OVERLAP_ADMISSION})
    # A stream Stage D does not let in: Python answers it unleased, its
    # async members as ever.
    add("pass:stream.stage_d:stage_d_disabled:async.B", "stream.stage_d:stage_d_disabled", body={"stream": True},
        policy={**streams, "stage_d": {"eligibility_enabled": False}})


def run_async_case(case: dict[str, Any]) -> dict[str, Any]:
    """run_case, plus the shape of Python's async members: on an answer,
    the 200 recorded (and, for a cache affinity key, Python's answers with
    sessions and without); on a pass, Python's bytes as well, but for shape
    C, whose ticket is not reproducible (§6.1: only that the edge passes it)."""
    result = run_case(case)
    expect = result["expect"]
    if expect["outcome"] == "answer":
        expect["async_shape"] = async_shape(expect["response"])
    if "affinity" in expect:
        expect["affinity"]["async_shape"] = async_shape(expect["affinity"]["response"])
        expect["affinity"]["cold_async_shape"] = async_shape(expect["affinity"]["cold_response"])
    elif expect["outcome"] == "pass":
        response, python = result["_response"], expect["python"]
        if python["status"] != 200:
            raise AssertionError(f"{case['name']}: an async pass case Python refused: {response}")
        python["async_shape"] = async_shape(response)
        if python["async_shape"] != "C":
            python["response"] = response
    return result


def render_async(selected: list[dict[str, Any]] | None = None) -> str:
    header_policy = edge_policy_body(ASYNC_POLICY, DEFAULT_KEY, ROUTING._instant(INSTANTS["peak"]))
    rows = []
    for case in sorted(async_cases() if selected is None else selected, key=lambda c: c["name"]):
        at = ROUTING._instant(case["_at"])
        policy = edge_policy_body(case["_policy"], case["_world"]["key"], at)
        result = run_async_case(case)
        row = {k: v for k, v in case.items() if not k.startswith("_")}
        row.update({k: v for k, v in result.items() if not k.startswith("_")})
        row["at_us"] = _us(at)
        row["policy_patch"] = {k: v for k, v in policy.items() if k not in header_policy or v != header_policy[k]}
        row["labels"] = case_labels(case, result["expect"])
        rows.append(row)
    names = [row["name"] for row in rows]
    if len(set(names)) != len(names):
        raise AssertionError("case names must be unique")
    snapshot = async_snapshot_body()
    return _lines({
        "generator": GENERATOR,
        # The routing snapshot these cases compose over, as its exact
        # canonical bytes (unsigned: the fixture's catalog plus the async
        # routes, compiled as routing_snapshot_vectors.py compiles the fixture).
        "snapshot_body": snapshot.decode(), "snapshot_sha256": hashlib.sha256(snapshot).hexdigest(),
        "plane": PLANE, "policy": header_policy, "boot_test_key": BOOT_TEST_KEY, "boot_auth": BOOT_AUTH_RULE,
        "internal_token": INTERNAL_TOKEN,
        "internal_models": internal_models(),
        # async_settle.authorize_additions: a requested parameter outside
        # these makes the answer shape A. Go holds its set equal to this.
        "ordinary_parameters": sorted(ORDINARY_PARAMETERS),
        # The provider and model rules Go holds its own copies equal to: the
        # requested-model prefixes of Eligibility's partner, and Python's
        # own answer (async_settle.names_program_model) for each of these
        # spellings; the selector's model; the providers whose input count
        # excludes cached tokens (a candidate's prompt convention); and the
        # endpoints with a provider-private tier basis.
        "program_model_prefixes": list(PROGRAM_MODEL_PREFIXES),
        "program_model_names": {name: names_program_model(name) for name in PROGRAM_NAME_SPELLINGS},
        "polyphemus_model": POLYPHEMUS_MODEL_ID,
        "cache_exclusive_input_providers": sorted(CACHE_EXCLUSIVE_INPUT_PROVIDERS),
        "cache_exclusive_input_resellers": sorted(CACHE_EXCLUSIVE_INPUT_RESELLERS),
        "cache_exclusive_input_publisher_prefix": CACHE_EXCLUSIVE_INPUT_PUBLISHER_PREFIX,
        "input_excludes_cache": [[provider, model, provider_input_excludes_cache(provider, model)]
                                 for provider, model in CONVENTION_PAIRS],
        "private_tier_basis_models": sorted(list(pair) for pair in PRIVATE_PRICE_TIER_BASIS_PROVIDER_MODELS),
        "async_members": list(ASYNC_MEMBERS),
        # Python's runtime in these cases (the policy's ticket_authority):
        # a TEST key, epoch 1, the primary region as the journal region.
        "async_runtime": {"epoch": 1, "journal_region": PRIMARY_REGION, "ticket_kid": TICKET_KID,
                          "ticket_issuer": TICKET_ISSUER, "ticket_audience": TICKET_AUDIENCE,
                          "ticket_ttl_seconds": 300},
        "volatile": ["data.timing"],
    }, rows)


# ---------------------------------------------------------- fingerprints --

FINGERPRINT_KEY = {**DEFAULT_KEY, "hash": "key_e2_fingerprint", "name": "fingerprint", "tags": {"team": "e2"}}
FINGERPRINT_WORLD = _merge(DEFAULT_WORLD, {"workspace": {"id": FINGERPRINT_WS}, "key": FINGERPRINT_KEY})
FINGERPRINT_POLICY = _merge(DEFAULT_POLICY, {"fastpath_pilot_workspaces": [FINGERPRINT_WS]})
# §10.2 asks about 20,000 under 10 MB; at these bodies' size (an enclave
# body with a 64-hex lookup hash, about 280 bytes) the size bounds it first.
FINGERPRINT_COUNT = 14_000
# §10.2's labels on which Go passes (decision 4 and §3), and one more: a
# lone surrogate escape, which Go's decoder cannot keep (§10.4 refuses it).
PASS_REQUIRED = frozenset({
    "float_present", "lax_coercion", "duplicate_key", "strip_ambiguous", "dict_key_strip",
    "non_ascii_tag", "referer_not_strict", "canonical_model_rewrite", "native_batch_key", "partner_key",
    "idempotency_key_too_long", "idempotency_header_repeated", "idempotency_header_non_ascii",
    "content_type", "deep_nesting", "int_over_4000_digits", "bom",
    "lone_surrogate",
    # Beyond §10.2: Python wrote an estimate past int64, which the fake store
    # keeps and a real Spanner INT64 column refuses (evaluate.estimate_overflow).
    "estimate_overflow",
})
INT64_MAX = 2**63 - 1
STRICT_REFERER = re.compile(r"^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?([/?#][\x21-\x7e]*)?$")
JSON_CONTENT_TYPE = re.compile(r"^application/json(;\s*charset=utf-8)?$", re.IGNORECASE)
# Declared str and list[str] fields (str_strip_whitespace); input_modalities
# is a Literal list, not stripped.
_DECLARED_STRINGS = ("model", "models", "region", "service_tier", "route_type", "user", "session_id", "app",
                     "http_referer", "app_categories", "requested_parameters", "idempotency_key",
                     "invocation_nonce", "video_resolution", "api_key_hash", "api_key_lookup_hash",
                     "request_fingerprint", "cache_affinity_key", "gateway_request_id")
_SENT_WITH_EVERY_BODY = [("x-trustedrouter-internal-token", INTERNAL_TOKEN), ("accept-encoding", "identity")]


# A provider.max_price limit Go reads from its literal
# (fastpath/internal/routingsnapshot/max_price.go, plainLimit): no sign, no
# exponent, at most nine digits before the point and six after it.
MAX_PRICE_LIMIT = re.compile(r"(0|[1-9][0-9]{0,8})(\.[0-9]{1,6})?")


class _Literal(float):
    """A float that keeps the literal json.loads read it from."""

    literal: str


def _max_price_limit_floats(raw: str) -> int:
    """How many of the body's floats are provider.max_price limits Go reads:
    the value of prompt or completion in a provider.max_price object, written
    as MAX_PRICE_LIMIT. Go does not pass for those (max_price_float); it
    passes for every other float (float_present)."""

    def literal(token: str) -> _Literal:
        number = _Literal(token)
        number.literal = token
        return number

    value = json.loads(raw.removeprefix("﻿"), parse_float=literal)
    provider = value.get("provider") if isinstance(value, dict) else None
    limits = provider.get("max_price") if isinstance(provider, dict) else None
    if not isinstance(limits, dict):
        return 0
    return sum(
        1 for name, number in limits.items()
        if name in ("prompt", "completion") and isinstance(number, _Literal)
        and MAX_PRICE_LIMIT.fullmatch(number.literal)
    )


def _decoded(raw: str) -> tuple[Any, set[str]]:
    """json.loads as the route's body parser runs it, and what the text holds."""
    found: set[str] = set()
    floats = 0

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        if len({k for k, _v in items}) != len(items):
            found.add("duplicate_key")
        return dict(items)

    def parse_float(token: str) -> float:
        nonlocal floats
        floats += 1
        return float(token)

    def parse_int(token: str) -> int:
        if len(token.lstrip("-")) > 4_000:
            found.add("int_over_4000_digits")
        value = int(token)
        if abs(value) >= 1 << 63:
            found.add("int_beyond_2_63")
        elif abs(value) >= 1 << 53:
            found.add("int_near_2_63")
        return value

    def parse_constant(token: str) -> float:
        found.add("float_present")  # NaN, Infinity: a float, and no JSON Go parses
        return float(token)

    if raw.startswith("\ufeff"):
        found.add("bom")
        raw = raw[1:]
    value = json.loads(raw, object_pairs_hook=pairs, parse_float=parse_float, parse_int=parse_int,
                       parse_constant=parse_constant)
    limits = _max_price_limit_floats(raw) if floats else 0
    if limits:
        found.add("max_price_float")
    if floats > limits:
        found.add("float_present")
    return value, found


def _depth(raw: str) -> int:
    """The deepest nesting in the text, strings skipped."""
    depth = deepest = 0
    in_string = escaped = False
    for ch in raw:
        if in_string:
            escaped, in_string = (False, True) if escaped else (ch == "\\", ch != '"')
        elif ch == '"':
            in_string = True
        elif ch in "[{":
            depth += 1
            deepest = max(deepest, depth)
        elif ch in "]}":
            depth -= 1
    return deepest


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _has_nested_null(value: Any) -> bool:
    stack = [value]
    while stack:
        item = stack.pop()
        children = item.values() if isinstance(item, dict) else item if isinstance(item, list) else ()
        for child in children:
            if child is None:
                return True
            stack.append(child)
    return False


def _printable_ascii(text: str) -> bool:
    return all(" " <= ch <= "~" for ch in text)


def body_labels(raw: str, headers: list[list[str]]) -> list[str]:
    """§10.2's labels for one request's headers and body."""
    labels: set[str] = set()
    content_types = [v for k, v in headers if k == "content-type"]
    if len(content_types) != 1 or not JSON_CONTENT_TYPE.match(content_types[0].strip()):
        labels.add("content_type")
    header_keys = [v for k, v in headers if k == "idempotency-key"]
    if header_keys:
        labels.add("idempotency_header")
    if len(header_keys) > 1:
        labels.add("idempotency_header_repeated")
    if any(not _printable_ascii(v) for v in header_keys):
        labels.add("idempotency_header_non_ascii")
    if _depth(raw) > 128:
        labels.add("deep_nesting")
    try:
        value, found = _decoded(raw)
    except (ValueError, RecursionError):
        # Undecodable as Python decodes it: what the text shows is all there is.
        if raw.startswith("\ufeff"):
            labels.add("bom")
        if re.search(r"\d{4001}", raw):
            labels.add("int_over_4000_digits")
        return sorted(labels)
    labels |= found
    if not isinstance(value, dict):
        return sorted(labels)
    fields = GatewayAuthorizeRequest.model_fields
    extras = [k for k in value if k not in fields]
    if extras:
        labels.add("extras")
        if any(not _printable_ascii(s) for k in extras for s in [k, *_strings(value[k])]):
            labels.add("unicode_extra")
    if any(value[k] is None for k in extras):
        labels.add("null_extra")
    if any(isinstance(v, dict | list) and _has_nested_null(v) for v in value.values()):
        labels.add("null_nested")
    if any(0xD800 <= ord(ch) <= 0xDFFF for s in _strings(value) for ch in s):
        labels.add("lone_surrogate")
    declared = [s for name in _DECLARED_STRINGS for s in _strings(value.get(name))]
    if any(not _printable_ascii(s) for s in declared):
        labels.add("strip_ambiguous")
    if any(s != s.strip() for s in declared):
        labels.add("whitespace")
    if any(isinstance(value.get(name), dict) and any(k != k.strip() or not _printable_ascii(k) for k in value[name])
           for name in ("provider", "trace", "metadata", "tags")):
        labels.add("dict_key_strip")
    for name, label in (("provider", "nested_provider"), ("trace", "nested_trace"), ("metadata", "nested_metadata")):
        if isinstance(value.get(name), dict) and value[name]:
            labels.add(label)
    if any(value.get(name) is not None for name in ("user", "session_id", "trace", "app", "http_referer", "app_categories")):
        labels.add("attribution")
    if value.get("app_categories") == []:
        labels.add("app_categories_empty")
    if value.get("input_modalities") is not None:
        labels.add("input_modalities")
    if value.get("tags") is not None:
        labels.add("tags" if value["tags"] != {} else "tags_empty")
        if any(not _printable_ascii(s) for s in _strings(value["tags"])):
            labels.add("non_ascii_tag")
    referer = value.get("http_referer")
    if isinstance(referer, str) and value.get("app") is None and not STRICT_REFERER.match(referer.strip()):
        labels.add("referer_not_strict")
    if isinstance(value.get("models"), list):
        labels.add("models_list")
    if "allow_fallbacks" in value or (isinstance(value.get("provider"), dict) and "allow_fallbacks" in value["provider"]):
        labels.add("allow_fallbacks_spelling")
    if value.get("invocation_nonce") is not None:
        labels.add("invocation_nonce")
    if "estimated_input_tokens" not in value:
        labels.add("defaults")
    models = [value.get("model"), *(value["models"] if isinstance(value.get("models"), list) else [])]
    if any(isinstance(m, str) and canonical_router_model_id(m.strip()) != m.strip() for m in models):
        labels.add("canonical_model_rewrite")
    if value.get("idempotency_key") is not None:
        labels.add("idempotency_body")
    presented = [k.strip() for k in (value.get("idempotency_key"), *header_keys[:1]) if isinstance(k, str)]
    if any(k.startswith("tr-native-batch:") for k in presented):
        labels.add("native_batch_key")
    if any(k.startswith("partner:") for k in presented):
        labels.add("partner_key")
    if any(len(k) > 256 for k in presented):
        labels.add("idempotency_key_too_long")
    try:
        GatewayAuthorizeRequest.model_validate(value, strict=True)
    except ValidationError:
        try:
            GatewayAuthorizeRequest.model_validate(value)
        except ValidationError:
            pass
        else:
            labels.add("lax_coercion")
    return sorted(labels)


_FINGERPRINT_SETTINGS = settings_for(FINGERPRINT_POLICY, FINGERPRINT_KEY)

# Building blocks for the bodies. A few fields of a plain enclave body are
# drawn from these per body (a fixed seed); each body is then written one
# of several ways and sent with one of several header sets.
_UNICODE = ("café", "日本語", "emoji 😀", "zero\u0000width", "line\u2028sep", "tab\tquote\"", "slash/\\back",
            "\u007f del", "ñ", "Ω≈ç√", "\ufeffbom")
_INTS = (0, 1, 7, 512, 1_000, 65_536, 2**31 - 1, 2**31, 2**53 - 1, 2**53, 2**53 + 1, 2**62,
         2**63 - 1, 2**63, 2**64, -1, -(2**63))
_FLOATS = (0.0, 1.0, 0.5, 0.1, 1e-05, 1.5e-7, 2.5, 100.0, 1e16, 1.7976931348623157e308, -0.0, 123456.789)


def _random_value(rng: random.Random, depth: int = 0) -> Any:
    kind = rng.randrange(9 if depth < 3 else 6)
    if kind == 0:
        return rng.choice(_INTS)
    if kind == 1:
        return rng.choice(_FLOATS)
    if kind == 2:
        return rng.choice(_UNICODE)
    if kind == 3:
        return rng.choice(("plain", "  padded  ", "", "x" * rng.randrange(1, 40)))
    if kind == 4:
        return rng.choice((True, False, None))
    if kind == 5:
        return rng.choice(_INTS + ("a", "b"))
    if kind in (6, 7):
        return {f"k{index}{rng.choice(('', 'é', '_x'))}": _random_value(rng, depth + 1)
                for index in range(rng.randrange(0, 4))}
    return [_random_value(rng, depth + 1) for _ in range(rng.randrange(0, 4))]


def _field_options() -> dict[str, tuple[Any, ...]]:
    """Per field, values to choose among (``...`` = leave it out)."""
    absent = ...
    return {
        "model": (FLASH, GEMINI, f"  {GLM} ", f"{GLM}:floor", "nyte/auto", "trustedrouter/auto",
                  f"{FLASH}:nitro", f"{GLM}-2025-04-14", "nope/unknown-model", "", 7, "glm\t5"),
        "models": (absent, None, [], [FLASH], [FLASH, GEMINI], [f" {FLASH} "], ["trustedrouter/auto-routing"],
                   "not-a-list", [1]),
        "estimated_input_tokens": (absent, 0, 1, 100_000, 2**31, 2**53 + 1, 2**63 - 1, 2**63,
                                   "1000", 1000.0, 1.5, -1, True, None),
        "max_output_tokens": (absent, 1, 4_096, 2**63 - 1, "512", 512.0, 0, None),
        "max_tokens": (64, "64", None),
        "max_completion_tokens": (128, 128.0),
        "stream": (False, True, None, "false", 0, 1, "yes"),
        "route_type": ("chat.completions", " responses ", "messages", None),
        "region": ("us-east4", " us-east4 ", "", "unknown-region", None),
        "service_tier": ("auto", " flex ", "default", ""),
        "provider": (None, {}, {"order": ["wafer", "together"]}, {"sort": "price"},
                     {"sort": {"by": "latency", "partition": "none"}}, {"allow_fallbacks": False},
                     {"allow_fallbacks": "false"}, {"allow_fallbacks": 0},
                     {"max_price": {"prompt": 0.5, "completion": 2}},
                     {"only": ["wafer"], "note": "é"}, {"big": 2**63}, {"zdr": True}, {" sort": "price"},
                     {"sort": "price", " sort ": "latency"}, {"sort": None}),
        "allow_fallbacks": (True, False, "false", 0, 1, None),
        "requested_parameters": (["tools"], [], [" tools "]),
        "input_modalities": (["text"], ["text", "image"], ["sound"], [" text"]),
        "user": ("user-1", "  user-2  ", "ü", "u" * 257),
        "session_id": ("s-1", " s-2 "),
        "trace": ({"trace_id": "t"}, {"n": 1.25}, {"deep": {"a": {"b": [1, "é"]}}}, {"x": 2**63}, {" id ": "t"},
                  {"span": None}),
        "metadata": ({"k": "v"}, {"temperature": 0.7}, {"u": "日本"}, {"big": -(2**63)}, {},
                     {"k": "first", " k": "last"}, {" k ": {" inner ": 1}}, {"clé": "v"}, {"n": [None]}),
        "tags": (None, {}, {"team": "a"}, {"env": "prod", "team": "b"}, {"équipe": "x"},
                 {"k": "café"}, {"bad!": "x"}, {"k": 1}, {"aws:x": "y"}, {"sp ace": "v v"},
                 {f"t{i}": "v" for i in range(50)}, {" env ": "x"}, {"env": "a", "env ": "b"}),
        "app": ("My App", "  padded app  ", "Ünicode App"),
        "http_referer": ("https://example.com/x", "https://Example.COM:8443/p?q=1", "http://exämple.com/",
                         "https://user@example.com/", "ftp://example.com", "https://"),
        "app_categories": (["cli-agent"], ["Bad Category"], []),
        "idempotency_key": ("client-key", "  spaced  ", "k" * 256, "k" * 257, "tr-native-batch:x",
                            "partner:parasail-liberty-2.0:x", "", "é-key"),
        "invocation_nonce": ("nonce-1",),
        "inference_receipt": (False, True),
        "additional_cost_reservation_microdollars": (0, 5_000),
        "cache_affinity_key": ("a" * 64, "not-hex"),
        "cache_affinity_explicit": (True, False),
    }


def _write(value: dict[str, Any], rng: random.Random) -> str:
    """The body's text in one of several spellings: the same JSON value
    each way except where a spelling changes it (a duplicated key)."""
    style = rng.randrange(8)
    items = list(value.items())
    if style == 1:
        rng.shuffle(items)
        return json.dumps(dict(items), separators=(",", ":"))
    if style == 2:
        return json.dumps(value, separators=(", ", ":"), ensure_ascii=rng.random() < 0.5).replace(", ", ",\n", 2)
    if style == 3:
        return json.dumps(value, separators=(", ", ": "))
    if style == 4 and items:
        # A key written twice; the decoder keeps the last.
        name, last = rng.choice(items)
        first = rng.choice((last, "shadowed", 0, None))
        head = json.dumps({name: first}, separators=(",", ":"))[:-1]
        return head + "," + json.dumps(value, separators=(",", ":"), ensure_ascii=False)[1:]
    if style == 5:
        # Integral numbers in another spelling: 1000.0, 1e3, 1E+0.
        text = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
        for name in ("estimated_input_tokens", "max_output_tokens"):
            number = value.get(name)
            if type(number) is int and 0 < number < 10**15:
                spelled = rng.choice((f"{number}.0", f"{number}e0", f"{number / 1000:g}e3", f"{number}E+0"))
                text = text.replace(f'"{name}":{number}', f'"{name}":{spelled}', 1)
        return text
    if style == 6:
        # Escapes JSON allows anywhere: \/ and ..
        text = json.dumps(value, separators=(",", ":"))
        return text.replace("chat.completions", "chat\\u002ecompletions").replace("/", "\\/")
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


_CONTENT_TYPES = (("application/json",) * 24 + (None, "text/plain", "application/json; charset=utf-8",
                                                 "application/json; charset=latin-1", "APPLICATION/JSON"))
_IDEMPOTENCY_HEADERS: tuple[tuple[str, ...], ...] = (
    ((),) * 22 + (("hdr-key",), (" hdr-spaced ",), ("k" * 257,), ("tr-native-batch:h",), ("",), ("\t",),
                  ("first", "second"), ("clé",), ("日本",))
)


def _headers(rng: random.Random) -> list[list[str]]:
    content_type = rng.choice(_CONTENT_TYPES)
    headers = [] if content_type is None else [["content-type", content_type]]
    if rng.random() < 0.01:
        headers.append(["content-type", "application/json"])  # sent twice
    headers += [["idempotency-key", value] for value in rng.choice(_IDEMPOTENCY_HEADERS)]
    return headers


def _nested(depth: int) -> Any:
    value: Any = 1
    for _ in range(depth):
        value = [value]
    return value


def fingerprint_bodies() -> list[dict[str, Any]]:
    rng = random.Random(20261019)  # noqa: S311 - fixed: the file is a function of this text
    lookup = lookup_hash(FINGERPRINT_KEY["hash"])
    options = _field_options()
    fields = list(options)
    json_only = [["content-type", "application/json"]]
    out: list[dict[str, Any]] = []
    while len(out) < FINGERPRINT_COUNT:
        value: dict[str, Any] = {"api_key_lookup_hash": lookup, "model": GLM, "estimated_input_tokens": 1_000,
                                 "max_output_tokens": 512}
        for name in rng.sample(fields, rng.choice((0, 1, 1, 2, 2, 3, 3, 4, 5, 7))):
            choice = rng.choice(options[name])
            if choice is ...:
                value.pop(name, None)
            else:
                value[name] = choice
        for _ in range(rng.choice((0, 0, 0, 0, 1, 1, 2))):
            value[f"x_{rng.choice(('extra', 'opt', 'é', 'nested'))}_{rng.randrange(100)}"] = _random_value(rng)
        if rng.random() < 0.03:
            value = {"api_key_hash": FINGERPRINT_KEY["hash"],
                     **{k: v for k, v in value.items() if k != "api_key_lookup_hash"}}
        draw = rng.random()
        if draw < 0.002:
            # Nesting around §3's 128 levels, and integers around 4,000 digits.
            value["x_deep"] = _nested(rng.randrange(120, 200))
        elif draw < 0.004:
            value["x_digits"] = int("9" * rng.randrange(3_990, 4_100))
        body = _write(value, rng)
        if rng.random() < 0.005:
            body = "\ufeff" + body
        out.append({"body": body, "headers": _headers(rng)})
    # Bodies no draw spells: non-finite numbers, lone surrogates, integers
    # around Python's digit limit, nesting around 128 levels and past the
    # recursion limit, a body that is not an object, invalid JSON, nothing.
    for raw in (
        raw_body(lookup, f'"model":"{GLM}"', '"metadata":{"x":NaN}'),
        raw_body(lookup, f'"model":"{GLM}"', '"metadata":{"x":Infinity}'),
        raw_body(lookup, f'"model":"{GLM}"', '"user":"\\ud800"'),
        raw_body(lookup, f'"model":"{GLM}"', '"x_extra":"\\udfff\\ud83d\\ude00"'),
        raw_body(lookup, f'"model":"{GLM}"', '"estimated_input_tokens":-0'),
        raw_body(lookup, f'"model":"{GLM}"', '"estimated_input_tokens":1e400'),
        raw_body(lookup, f'"model":"{GLM}"', '"max_output_tokens":1.0000000000000001'),
        raw_body(lookup, f'"model":"{GLM}"', '"x":12345678901234567890123'),
        raw_body(lookup, f'"model":"{GLM}"', '"x":' + "9" * 4000),
        raw_body(lookup, f'"model":"{GLM}"', '"x":' + "9" * 4001),
        raw_body(lookup, f'"model":"{GLM}"', '"x":' + "9" * 4300),
        raw_body(lookup, f'"model":"{GLM}"', '"x":' + "9" * 4301),
        raw_body(lookup, f'"model":"{GLM}"', '"x":' + "[" * 127 + "1" + "]" * 127),
        raw_body(lookup, f'"model":"{GLM}"', '"x":' + "[" * 128 + "1" + "]" * 128),
        raw_body(lookup, f'"model":"{GLM}"', '"x":' + "[" * 900 + "1" + "]" * 900),
        raw_body(lookup, f'"model":"{GLM}"', '"x":' + "[" * 100_000 + "1" + "]" * 100_000),
        raw_body(lookup, f'"model":"{GLM}"', '"x_null":null,"tags":{" a ":"1","a":"2"}'),
        "\ufeff" + raw_body(lookup, f'"model":"{GLM}"'),
        '["not", "an", "object"]', '"text"', "null", '{"api_key_lookup_hash":', "",
        # The request-log id: declared and excluded, so one body sent under
        # two ids, a padded id, null and none at all share a fingerprint,
        # and an id off the pattern or of another type is refused.
        raw_body(lookup, f'"model":"{GLM}"'),
        raw_body(lookup, f'"model":"{GLM}"', f'"gateway_request_id":"{REQUEST_LOG_ID}"'),
        raw_body(lookup, f'"model":"{GLM}"', f'"gateway_request_id":"{OTHER_REQUEST_LOG_ID}"'),
        raw_body(lookup, f'"model":"{GLM}"', f'"gateway_request_id":"  {REQUEST_LOG_ID} "'),
        raw_body(lookup, f'"model":"{GLM}"', '"gateway_request_id":null'),
        raw_body(lookup, f'"model":"{GLM}"', '"gateway_request_id":"rlog_5a5a"'),
        raw_body(lookup, f'"model":"{GLM}"', f'"gateway_request_id":"{REQUEST_LOG_ID.upper()}"'),
        raw_body(lookup, f'"model":"{GLM}"', '"gateway_request_id":""'),
        raw_body(lookup, f'"model":"{GLM}"', '"gateway_request_id":7'),
        raw_body(lookup, f'"model":"{GLM}"', f'"gateway_request_id":["{REQUEST_LOG_ID}"]'),
        # provider.max_price limits in spellings the draws do not make. Go
        # reads the first four (the fingerprint holds Python's repr: 0.95,
        # 3.3, 1.0, 2.8, 999999999.999999) and the fifth, whose one
        # microdollar no route meets (Python refuses it); it passes the
        # exponents, the eighth place and the float beside the limit.
        raw_body(lookup, f'"model":"{GLM}"', '"provider":{"max_price":{"prompt":0.950000,"completion":3.30}}'),
        raw_body(lookup, f'"model":"{GLM}"', '"provider":{"max_price":{"prompt":1.0}}'),
        raw_body(lookup, f'"model":"{GLM}"', '"provider":{"max_price":{"completion":2.800000}}'),
        raw_body(lookup, f'"model":"{GLM}"', '"provider":{"max_price":{"prompt":999999999.999999,"completion":null}}'),
        raw_body(lookup, f'"model":"{GLM}"', '"provider":{"max_price":{"prompt":0.000001}}'),
        raw_body(lookup, f'"model":"{GLM}"', '"provider":{"max_price":{"prompt":1e-6}}'),
        raw_body(lookup, f'"model":"{GLM}"', '"provider":{"max_price":{"prompt":1E0}}'),
        raw_body(lookup, f'"model":"{GLM}"', '"provider":{"max_price":{"prompt":0.95000000}}'),
        raw_body(lookup, f'"model":"{GLM}"', '"provider":{"max_price":{"prompt":0.95},"preferred_max_latency":2.5}'),
    ):
        out.append({"body": raw, "headers": json_only})
    return out


def fingerprint_vectors() -> list[dict[str, Any]]:
    """Every body through the app, each in a fresh world: the fingerprint
    and scope from the reservation row it wrote, or the refusal."""
    key_hash = FINGERPRINT_KEY["hash"]
    entries: list[dict[str, Any]] = []
    with pinned(ROUTING._instant(INSTANTS["peak"]), "fingerprints"), front_door(ADMIT):
        client = _client(_FINGERPRINT_SETTINGS)
        for index, entry in enumerate(fingerprint_bodies()):
            name = f"fp-{index:05d}"
            ids = case_ids(name)
            _store, database = build_world(FINGERPRINT_WORLD, FINGERPRINT_POLICY)
            gateway._BROADCAST_EMPTY_CACHE.clear()
            with given_ids(ids):
                # The cohort path (§10.2: sent as §10.1's are): every body
                # carries the TEST boot's signature over its exact bytes.
                response = client.post(PATH, content=entry["body"].encode(), headers=[
                    (k.encode(), v.encode())
                    for k, v in [*entry["headers"], *_SENT_WITH_EVERY_BODY, *boot_headers("signed", entry["body"].encode())]])
            if response.status_code == 200:
                (reservation,) = database.reservations.values()
                (authorization,) = database.gateway_authorizations.values()
                key = json.loads(authorization["payload"])["idempotency_key"]
                presented = None if key == ids["minted_idempotency_key"] else key
                expect = {"outcome": "fingerprint", "fingerprint": reservation["idempotency_fingerprint"],
                          "idempotency_key": presented,
                          "idempotency_scope": reservation["idempotency_scope"] if presented else None}
                if presented and reservation["idempotency_scope"] != scope_of(FINGERPRINT_WS, key_hash, presented):
                    raise AssertionError(f"{name}: the scope is not the presented key's")
                overflow = authorization["estimated_microdollars"] > INT64_MAX
            else:
                overflow = False
                expect = {"outcome": "refused", "status": response.status_code,
                          "type": _error(response.text).get("type")}
            labels = body_labels(entry["body"], entry["headers"])
            entries.append({
                "name": name, "labels": sorted([*labels, "estimate_overflow"]) if overflow else labels,
                "workspace_id": FINGERPRINT_WS, "key_hash": key_hash,
                "headers": entry["headers"], "body": entry["body"], "expect": expect,
            })
    return entries


# ---------------------------------------------------------------- render --

def _lines(header: dict[str, Any], rows: list[dict[str, Any]]) -> str:
    """One case a line, as routing_cases_v1.json, so a change shows as the
    cases it changes; UTF-8 text as itself (§10: a body's bytes as a string)."""
    head = json.dumps(header, sort_keys=True, separators=(",", ":"), ensure_ascii=False)[:-1]
    lines = [json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False) for row in rows]
    return head + ',\n "cases": [\n  ' + ",\n  ".join(lines) + "\n ]}\n"


# The TEST boot key and the signature every signed request carries, so Go
# can make the same bytes (src/trusted_router/gateway_boot.py:53-58).
BOOT_TEST_KEY = {
    "kid": BOOT_KID, "jwk": BOOT_JWK,
    "seed_hex": BOOT_SEED.hex(), "seed": "sha256 of seed_preimage (UTF-8): the Ed25519 private key's 32-byte seed",
    "seed_preimage": BOOT_SEED_PREIMAGE.decode(),
}
BOOT_AUTH_RULE = {
    "source": "src/trusted_router/gateway_boot.py:53-58 (boot_auth_digest)",
    "digest": "sha256(domain || method || path || sha256(body)): domain the ASCII bytes of domain, method "
              "\"POST\", path the request path, both UTF-8, sha256(body) the 32 raw bytes of the body's "
              "digest; concatenated with no separators",
    "domain": BOOT_AUTH_DOMAIN.decode(), "method": "POST", "path": PATH,
    "signature": "Ed25519 (RFC 8032, deterministic) over the 32-byte digest, as base64url without padding",
    "header": "x-tr-boot-auth: kid=<kid>,sig=<signature>",
}


def internal_models() -> list[str]:
    """Decision 19: the monitor model and every internal_only catalog model."""
    return sorted({MONITOR_MODEL_ID, *(m.id for m in MODELS.values() if m.internal_only)})


def render_cases(part: int = 1, parts: int = 1) -> str:
    """The file, or with `parts` what it would be with every parts-th case only."""
    header_policy = edge_policy_body(DEFAULT_POLICY, DEFAULT_KEY, ROUTING._instant(INSTANTS["peak"]))
    rows = []
    selected = sorted(cases(), key=lambda c: c["name"])
    names = [case["name"] for case in selected]
    if len(set(names)) != len(names):
        raise AssertionError("case names must be unique")
    for case in selected[part - 1::parts]:
        at = ROUTING._instant(case["_at"])
        policy = edge_policy_body(case["_policy"], case["_world"]["key"], at)
        result = run_case(case)
        row = {k: v for k, v in case.items() if not k.startswith("_")}
        row.update({k: v for k, v in result.items() if not k.startswith("_")})
        row["at_us"] = _us(at)
        row["policy_patch"] = {k: v for k, v in policy.items() if k not in header_policy or v != header_policy[k]}
        row["labels"] = case_labels(case, result["expect"])
        rows.append(row)
    snapshot = (ROOT / SNAPSHOT).read_bytes()
    return _lines({
        "generator": GENERATOR, "snapshot": SNAPSHOT, "snapshot_sha256": hashlib.sha256(snapshot).hexdigest(),
        "plane": PLANE, "policy": header_policy, "boot_test_key": BOOT_TEST_KEY, "boot_auth": BOOT_AUTH_RULE,
        "internal_token": INTERNAL_TOKEN,
        "body_expand": ("a request with body_expand is sent with its body's marker, which occurs exactly "
                        "once, replaced by repeat written count times; the boot signature and the "
                        "request are over those expanded bytes"),
        "internal_models": internal_models(),
        "estimated_usage_models": sorted(ESTIMATED_USAGE_SNAPSHOT_MODELS),
        # @timed_gateway_async ends every answer's data, and the 503's
        # top-level data, with timing: its shape is fixed, its values are
        # Python's own measurements (pinned here to 0 ms; spanner_rpcs is the
        # fake's count). Compare it by shape, not value.
        "volatile": ["data.timing"],
    }, rows)


def render_fingerprints() -> str:
    return _lines({
        "generator": GENERATOR,
        # Sent in this order: the case's headers, then these three.
        "sent_with_every_body": [*(list(pair) for pair in _SENT_WITH_EVERY_BODY),
                                 ["x-tr-boot-auth", "kid=<boot_test_key.kid>,sig=<boot_auth.signature>"]],
        "boot_test_key": BOOT_TEST_KEY,
        "boot_auth": BOOT_AUTH_RULE,
        "policy": edge_policy_body(FINGERPRINT_POLICY, FINGERPRINT_KEY, ROUTING._instant(INSTANTS["peak"])),
    }, fingerprint_vectors())


HOSTED_OUTPUT = "fastpath/testdata/authorize_hosted_decide_v1.json"
HOSTED_MODEL = "fixture.invalid/hosted-decision"


def hosted_cases() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    base = {"model": HOSTED_MODEL, "estimated_input_tokens": 1234, "max_output_tokens": 1,
            "region": "us-central1", "route_type": "decide", "idempotency_key": "hosted-decide",
            "user": "fixture-user", "session_id": "fixture-session"}
    policy = _merge(ASYNC_POLICY, {"fastpath_edge_hosted_decide": True,
                                  "async_settle": {"decide_route": True}})

    def add(name: str, reason: str | None = None, **kwargs: Any) -> None:
        headers = kwargs.pop("headers", ASYNC_V1)
        out.append(make_case(name, reason, base_policy=policy, base_body=base, headers=headers, **kwargs))

    add("answer:hosted:none", headers=())
    add("answer:hosted:A:route_off", policy={"async_settle": {"decide_route": False}})
    add("answer:hosted:B")
    add("answer:hosted:A:parameters", body={"requested_parameters": [UNLISTED_PARAMETER]})
    add("answer:hosted:A:modalities", body={"input_modalities": ["text"]})
    add("answer:hosted:A:modalities:image_input", body={"input_modalities": ["text"]},
        policy={"async_settle": {"image_input": True}})
    add("answer:hosted:A:undeclared", body={"future_feature": True})
    add("pass:hosted:receipt", "body.priced_extra", body={"inference_receipt": True})
    add("pass:hosted:tier", "body.service_tier", body={"service_tier": "default"})
    add("pass:hosted:stream", "body.stream", body={"stream": True})
    add("pass:hosted:off", "hosted_decide.off", headers=(), policy={"fastpath_edge_hosted_decide": False})
    add("pass:hosted:replay", "insert.scope_taken",
        prior=(({"idempotency_key": "hosted-decide"}, ADMIT),))
    ticket_policy = {"async_settle": {**OVERLAP_ADMISSION, "edge_tickets": True}}
    # The repository's scan for schema-change carriers reads this golden as
    # text, and a ticket's base64 can spell one of its tokens by chance. This
    # nonce gives a ticket that does not; if a regeneration trips the scan
    # (tests/test_fastpath_authorize_vectors.py says so), choose another.
    add("answer:hosted:C:eligible", body={"invocation_nonce": "nonce-hosted-a"}, policy=ticket_policy, admits=True)
    add("answer:hosted:C:ineligible", body={"invocation_nonce": "nonce-hosted"}, policy=ticket_policy)
    add("pass:hosted:nonce_absent", "compose.refused", policy=ticket_policy)
    add("pass:hosted:nonce_invalid", "compose.refused", body={"invocation_nonce": "space nonce"}, policy=ticket_policy)
    add("pass:hosted:nonce_out_of_region", "compose.refused",
        policy={"async_settle": {**ticket_policy["async_settle"], "negotiation_regions": "europe-west1"}})
    add("answer:hosted:B:leased", policy={**ALL_MODE, "async_settle": LEASED_ADMISSION})
    add("answer:native:A:route_off", body={"model": GPT41}, policy={"async_settle": {"decide_route": False}})
    add("answer:native:B", body={"model": GPT41})
    add("answer:native:C:eligible", body={"model": GPT41, "invocation_nonce": "nonce-native"},
        policy=ticket_policy, admits=True)
    add("pass:native:stream", "body.stream", body={"model": GPT41, "stream": True})
    return out


def render_hosted() -> str:
    model = Model(id=HOSTED_MODEL, name=HOSTED_MODEL, provider="openai", context_length=8,
                  supports_chat=False, supports_decide=True)
    endpoint = SNAPSHOT_VECTORS._endpoint(HOSTED_MODEL, "openai", "Credits", 1_234_567, 0)
    with patched(sys.modules[__name__], "ASYNC_MODELS", (*ASYNC_MODELS, model)), \
            patched(sys.modules[__name__], "ASYNC_ENDPOINTS", (*ASYNC_ENDPOINTS, endpoint)):
        return render_async(hosted_cases())


RENDERS = {"cases": (CASES_OUTPUT, render_cases), "fingerprints": (FINGERPRINT_OUTPUT, render_fingerprints),
           "async": (ASYNC_OUTPUT, render_async), "hosted": (HOSTED_OUTPUT, render_hosted)}

if __name__ == "__main__":
    vector_files.write(sys.argv[1:], RENDERS, ROOT)
