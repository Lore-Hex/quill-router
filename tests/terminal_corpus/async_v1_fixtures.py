"""Declarative fixtures, validators, case builders, and expected-answer predictor for async-v1."""

from __future__ import annotations

import copy
import enum
import functools
import json
import math
import re
import sys
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any, Final, Literal, cast

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import HTTPException
from pydantic import BaseModel, ValidationError

from trusted_router import async_settle_timing as timing
from trusted_router import billing_snapshot as billing
from trusted_router.async_settle_ticket import (
    PURPOSE,
    TicketClaims,
    TicketSigner,
    verify_lookup_ticket,
    verify_ticket,
)
from trusted_router.catalog_data import ModelEndpoint
from trusted_router.config import Settings
from trusted_router.detached_jws import TrustedKey, b64encode
from trusted_router.pricing import PriceTier
from trusted_router.services import async_settle_handler as handler
from trusted_router.services.async_settle import (
    Admission,
    AdmissionCache,
    DrainHealth,
    Runtime,
    sign_ticket,
)
from trusted_router.services.async_settle_memory import MemoryHandoff
from trusted_router.storage import _STORE_PROXY, configure_store
from trusted_router.storage_models import generation_id_for_authorization

Kind = Literal["settle", "refund"]
Mode = Literal["async", "sync"]
CandidatesWord = Literal["1", "s"]
PromptConvention = Literal["includes_cache", "excludes_cache"]
ModelName = Literal["raw", "usage", "observed"]
PreCountStage = Literal["parse", "verify", "authority"]
PostCountStage = Literal["accepted", "exclusion", "price", "intent", "fresh_ticket", "admission"]
OutcomeKind = Literal["accepted", "sync_required", "error"]
HoldRelation = Literal["default", "under", "at", "over"]
EndpointLifecycle = Literal["unchanged", "retired", "repriced"]
HandoffFixtureName = Literal["memory", "outbox", "memory_writer_stopped", "memory_no_queue"]

# Fixed deterministic clock, key material, and identity constants.
NOW: int = 1_791_244_801
# Issued 340s before NOW: sign_ticket backdates iat by 60s (NOW - 400) with a
# 300s lifetime (exp = NOW - 100), so the ticket is expired at NOW.
EXPIRED_TICKET_NOW: int = NOW - 340
KEY_SEED_HEX: str = "11" * 32
OTHER_KEY_SEED_HEX: str = "22" * 32
TICKET_KID: str = "async-v1-corpus"
TICKET_ISS: str = "router-corpus"
TICKET_AUD: str = "router-settlement"
JOURNAL_REGION: str = "us-central1"
OTHER_JOURNAL_REGION: str = "us-east1"
EPOCH: int = 2
STALE_EPOCH: int = 1
AUTH_ID: str = "auth-corpus-v1"
WORKSPACE_ID: str = "ws-corpus-v1"
KEY_ID: str = "key-corpus-v1"
RESERVATION_ID: str = "res-corpus-v1"
INVOCATION_NONCE: str = "nonce-corpus-v1"

INT64_MAX: int = billing.MAX_INT
INT64_OVER: int = billing.MAX_INT + 1
INTENT_ID_MAX_LEN: int = 128
REQUIRED_INT_MAX_STR_DIGITS: int = 4300
# Largest charge billing.evaluate can reach: 4 token components each bounded by
# checked(tokens * rate + 500_000) // 1_000_000 <= MAX_INT // 1_000_000, with
# candidate.request_fee_micro required to be 0.
MAX_EVALUATED_CHARGE_MICRO: int = 4 * (billing.MAX_INT // 1_000_000)

INCLUDES_CACHE_PROVIDER: str = "fixture-provider"
INCLUDES_CACHE_MODEL_ID: str = "fixture-lab/billing-v1"
INCLUDES_CACHE_ENDPOINT_ID: str = f"{INCLUDES_CACHE_MODEL_ID}@{INCLUDES_CACHE_PROVIDER}/prepaid"

EXCLUDES_CACHE_PROVIDER: str = "anthropic"
EXCLUDES_CACHE_MODEL_ID: str = f"{EXCLUDES_CACHE_PROVIDER}/billing-v1"
EXCLUDES_CACHE_ENDPOINT_ID: str = f"{EXCLUDES_CACHE_MODEL_ID}@{EXCLUDES_CACHE_PROVIDER}/prepaid"

RESELLER_PROVIDER: str = "amazon-bedrock"
RESELLER_EXCLUDES_CACHE_ENDPOINT_ID: str = f"{EXCLUDES_CACHE_MODEL_ID}@{RESELLER_PROVIDER}/prepaid"
RESELLER_INCLUDES_CACHE_ENDPOINT_ID: str = f"{INCLUDES_CACHE_MODEL_ID}@{RESELLER_PROVIDER}/prepaid"

DEFAULT_PROMPT_PRICE: int = 500_000
DEFAULT_COMPLETION_PRICE: int = 500_000


class _UnsetType:
    """Sentinel marking an optional field omitted from the JSON object (class '-')."""

    def __repr__(self) -> str:
        return "UNSET"


UNSET: Any = _UnsetType()


@functools.lru_cache(maxsize=64)
def _cached_key_material(seed_hex: str, kid: str, iss: str, aud: str) -> tuple[bytes, TrustedKey]:
    raw_private = bytes.fromhex(seed_hex)
    private = Ed25519PrivateKey.from_private_bytes(raw_private)
    public_b64 = b64encode(private.public_key().public_bytes_raw())
    return raw_private, TrustedKey(kid, PURPOSE, public_b64, iss, aud)


def make_signer(
    seed_hex: str = KEY_SEED_HEX,
    *,
    kid: str = TICKET_KID,
    iss: str = TICKET_ISS,
    aud: str = TICKET_AUD,
) -> TicketSigner:
    """Build a fresh deterministic Ed25519 TicketSigner from cached immutable key material."""
    raw_private, trusted = _cached_key_material(seed_hex, kid, iss, aud)
    return TicketSigner(Ed25519PrivateKey.from_private_bytes(raw_private), trusted)


class _RunningWriterThread(threading.Thread):
    """Non-spawning thread stub marking an empty MemoryHandoff fixture as running."""

    def __init__(self) -> None:
        super().__init__(name="async-settle-memory-writer-fixture", daemon=True)

    def is_alive(self) -> bool:
        return True


def make_memory_handoff(*, running: bool = True) -> MemoryHandoff:
    """Build an empty deterministic `MemoryHandoff` fixture without starting a thread."""
    queue = MemoryHandoff(clock=lambda: 10.0)
    if running:
        queue.thread = _RunningWriterThread()
    return queue


@contextmanager
def swap_store(store: Any) -> Iterator[None]:
    """Install `store` globally and restore the previous store on exit."""
    previous = _STORE_PROXY.target
    configure_store(store)
    try:
        yield
    finally:
        configure_store(previous)


def make_settings(**overrides: Any) -> Settings:
    """Build deterministic test Settings without running any settings sources.

    Constructing `Settings` through `BaseModel.__init__` runs all Pydantic
    defaults, field validators, model validators, and private attributes while
    skipping `BaseSettings._settings_init_sources`, so `.env`, process
    environment variables, and `~/.quill_cloud_keys.private` are never read.
    """
    unknown = set(overrides) - set(Settings.model_fields)
    if unknown:
        raise ValueError(f"unknown Settings override(s): {sorted(unknown)!r}")
    values: dict[str, Any] = {
        "environment": "test",
        "async_settle_enabled": True,
        "async_settle_protection": True,
        "async_settle_decide_route": True,
        "async_settle_handoff_mode": "memory",
    }
    values.update(overrides)
    instance = Settings.__new__(Settings)
    BaseModel.__init__(instance, **values)
    return instance


ServiceSurface = Literal[
    "combined", "public", "actions", "control", "internal", "observer", "settle-drain"
]
HandoffMode = Literal["outbox", "memory"]

_SETTINGS_BOOL_FIELDS: tuple[str, ...] = (
    "async_settle_enabled", "async_settle_protection", "async_settle_decide_route", "fastpath_pilot_all",
)
_SETTINGS_INT_FIELDS: tuple[str, ...] = (
    "async_settle_pilot_cap_micro", "async_settle_ticket_ttl_seconds",
)
_SETTINGS_STR_FIELDS: tuple[str, ...] = (
    "environment", "service_surface", "async_settle_handoff_mode", "async_settle_accept_regions",
    "serving_region", "primary_region", "async_settle_pilot_workspaces",
    "async_settle_fastpath_overlap_workspaces", "async_settle_fastpath_reserved_workspaces",
    "fastpath_pilot_workspaces", "fastpath_pilot_exclude", "storage_backend",
)
SUPPORTED_SETTINGS_FIELDS: tuple[str, ...] = (
    "environment", "service_surface", "async_settle_enabled", "async_settle_protection",
    "async_settle_decide_route", "async_settle_handoff_mode", "async_settle_accept_regions",
    "serving_region", "primary_region", "async_settle_pilot_workspaces",
    "async_settle_pilot_cap_micro", "async_settle_fastpath_overlap_workspaces",
    "async_settle_fastpath_reserved_workspaces", "async_settle_ticket_ttl_seconds",
    "fastpath_pilot_all", "fastpath_pilot_workspaces", "fastpath_pilot_exclude", "storage_backend",
)
assert (
    set(_SETTINGS_BOOL_FIELDS) | set(_SETTINGS_INT_FIELDS) | set(_SETTINGS_STR_FIELDS)
    == set(SUPPORTED_SETTINGS_FIELDS)
)
_VALID_SERVICE_SURFACES: frozenset[str] = frozenset({
    "combined", "public", "actions", "control", "internal", "observer", "settle-drain",
})
_VALID_HANDOFF_MODES: frozenset[str] = frozenset({"outbox", "memory"})
_VALID_FIXTURE_NAMES: frozenset[str] = frozenset({
    "memory", "outbox", "memory_writer_stopped", "memory_no_queue",
})
_VALID_KINDS: frozenset[str] = frozenset({"settle", "refund"})
_VALID_MODES: frozenset[str] = frozenset({"async", "sync"})
_VALID_CANDIDATES_WORDS: frozenset[str] = frozenset({"1", "s"})
_VALID_PROMPT_CONVENTIONS: frozenset[str] = frozenset({"includes_cache", "excludes_cache"})
_VALID_PRE_COUNT_STAGES: frozenset[str] = frozenset({"parse", "verify", "authority"})
_VALID_POST_COUNT_STAGES: frozenset[str] = frozenset({
    "accepted", "exclusion", "price", "intent", "fresh_ticket", "admission",
})
_VALID_OUTCOME_KINDS: frozenset[str] = frozenset({"accepted", "sync_required", "error"})
_VALID_REFUSED_OUTCOMES: frozenset[str] = frozenset({"error", "sync_required"})
_HEX_SEED_RE: re.Pattern[str] = re.compile(r"^[0-9a-fA-F]{64}$")


def _require_in(label: str, value: Any, valid: frozenset[str]) -> str:
    if type(value) is not str or value not in valid:
        raise ValueError(f"unsupported {label}: {value!r} (expected one of {sorted(valid)})")
    return value


def _require_exact_type(owner: str, name: str, value: Any, expected: type) -> None:
    if type(value) is not expected:
        raise ValueError(
            f"{owner}.{name} requires exact {expected.__name__}, got {value!r} ({type(value).__name__})"
        )


def _validate_kind(kind: Any) -> Kind:
    return cast(Kind, _require_in("kind", kind, _VALID_KINDS))


def _validate_mode(mode: Any) -> Mode:
    return cast(Mode, _require_in("mode", mode, _VALID_MODES))


def _mode_is_synchronous(mode: Any) -> bool:
    """Validate `mode` and derive synchronous behavior once."""
    return _validate_mode(mode) == "sync"


def _validate_candidates_word(candidates: Any) -> CandidatesWord:
    return cast(CandidatesWord, _require_in("candidates", candidates, _VALID_CANDIDATES_WORDS))


def _validate_prompt_convention(prompt_convention: Any) -> PromptConvention:
    return cast(
        PromptConvention,
        _require_in("prompt_convention", prompt_convention, _VALID_PROMPT_CONVENTIONS),
    )


def _is_finite_number(value: Any) -> bool:
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _is_entry_timestamp(value: Any) -> bool:
    return type(value) is int or (
        type(value) is float and (math.isfinite(value) or value == float("-inf"))
    )


def _check_age_arithmetic(label: str, minuend: int | float, subtrahend: int | float) -> None:
    try:
        _ = minuend - subtrahend
    except OverflowError as exc:
        raise ValueError(
            f"AdmissionState.{label} mixes huge integer and float timestamps beyond float range"
        ) from exc


class _InheritAdmission(enum.Enum):
    """Sentinel meaning settlement reuses the ticket-issue admission state."""

    INHERIT = "INHERIT_ADMISSION"

    def __repr__(self) -> str:
        return "INHERIT_ADMISSION"


INHERIT_ADMISSION: Final[Literal[_InheritAdmission.INHERIT]] = _InheritAdmission.INHERIT


_DRAIN_HEALTH_INT_FIELDS: tuple[str, ...] = (
    "v", "sample_count", "backlog_count", "frozen_micro", "dead_count",
)
_DRAIN_HEALTH_NUM_FIELDS: tuple[str, ...] = (
    "observed_at", "worker_heartbeat", "p50_age_seconds",
    "p95_age_seconds", "oldest_unresolved_age_seconds",
)
_DRAIN_HEALTH_ALL_FIELDS: tuple[str, ...] = (
    "v", "authority", "complete", *_DRAIN_HEALTH_INT_FIELDS[1:], *_DRAIN_HEALTH_NUM_FIELDS,
)


@dataclass(frozen=True)
class DrainHealthRecord:
    """Deterministic drain health payload returned by `AdmissionCache.health_read`."""

    v: int = 1
    authority: str = "local"
    complete: bool = True
    sample_count: int = 1
    backlog_count: int = 1
    frozen_micro: int = 100
    dead_count: int = 0
    observed_at: int | float = NOW - 1
    worker_heartbeat: int | float = NOW
    p50_age_seconds: int | float = 1.0
    p95_age_seconds: int | float = 4.0
    oldest_unresolved_age_seconds: int | float = 4.5

    def __post_init__(self) -> None:
        _require_exact_type("DrainHealthRecord", "authority", self.authority, str)
        _require_exact_type("DrainHealthRecord", "complete", self.complete, bool)
        for name in _DRAIN_HEALTH_INT_FIELDS:
            _require_exact_type("DrainHealthRecord", name, getattr(self, name), int)
        for name in _DRAIN_HEALTH_NUM_FIELDS:
            if not _is_finite_number(getattr(self, name)):
                raise ValueError(f"unsupported DrainHealthRecord.{name}: {getattr(self, name)!r}")

    def to_dict(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in _DRAIN_HEALTH_ALL_FIELDS}


@dataclass(frozen=True)
class AdmissionState:
    """Deterministic admission cache state for one phase (ticket issue or settlement).

    All-integer timestamps (including integers above `sys.float_info.max`)
    preserve exact integer arithmetic when not mixed with floats. Combinations
    that would raise `OverflowError` in `AdmissionCache.eligible` or
    `observe_health` (such as a huge integer `clock` paired with float
    timestamps or a `health_record` refresh) are rejected at construction.
    When `health_record` is supplied, `wall_clock` must also be supplied so
    outbox admission exercises `health_read` deterministically.
    """

    clock: int | float = 10.0
    health_observed_at: int | float | None = 10.0
    health_p95_age_seconds: int | float | None = 0.0
    workspace_id: str = WORKSPACE_ID
    entry_cached_at: int | float | None = 10.0
    pending_micro: int | None = 0
    tier: int | None = 2
    read_pending_micro: int = 0
    read_tier: int = 2
    health_record: DrainHealthRecord | None = None
    wall_clock: int | float | None = None

    def __post_init__(self) -> None:
        if not _is_finite_number(self.clock):
            raise ValueError(f"unsupported AdmissionState.clock: {self.clock!r}")
        for name in ("health_observed_at", "health_p95_age_seconds"):
            val = getattr(self, name)
            if val is not None and not _is_finite_number(val):
                raise ValueError(f"unsupported AdmissionState.{name}: {val!r}")
        if (self.health_observed_at is None) != (self.health_p95_age_seconds is None):
            raise ValueError(
                "AdmissionState.health_observed_at and health_p95_age_seconds "
                "must both be set or both be None"
            )
        _require_exact_type("AdmissionState", "workspace_id", self.workspace_id, str)
        if self.entry_cached_at is not None and not _is_entry_timestamp(self.entry_cached_at):
            raise ValueError(f"unsupported AdmissionState.entry_cached_at: {self.entry_cached_at!r}")
        for name in ("pending_micro", "tier"):
            val = getattr(self, name)
            if val is not None:
                _require_exact_type("AdmissionState", name, val, int)
        if (self.pending_micro is None) != (self.tier is None):
            raise ValueError("AdmissionState.pending_micro and tier must both be set or both be None")
        if self.entry_cached_at is None and (self.pending_micro is not None or self.tier is not None):
            raise ValueError("AdmissionState cannot set pending_micro or tier when entry_cached_at is None")
        for name in ("read_pending_micro", "read_tier"):
            _require_exact_type("AdmissionState", name, getattr(self, name), int)
        if self.health_observed_at is not None:
            _check_age_arithmetic("health_observed_at", self.clock, self.health_observed_at)
        if self.entry_cached_at is not None:
            _check_age_arithmetic("entry_cached_at", self.clock, self.entry_cached_at)
        if self.health_record is not None:
            _require_exact_type("AdmissionState", "health_record", self.health_record, DrainHealthRecord)
            if self.wall_clock is None or not _is_finite_number(self.wall_clock):
                raise ValueError(f"unsupported AdmissionState.wall_clock: {self.wall_clock!r}")
            # Health refresh starts with health_read_at=-inf and checks math.isfinite
            # on clock, wall_clock, and record numbers inside observe_health.
            _check_age_arithmetic("clock", self.clock, float("-inf"))
            try:
                math.isfinite(self.clock)
                math.isfinite(self.wall_clock)
                for field_name in _DRAIN_HEALTH_NUM_FIELDS:
                    math.isfinite(getattr(self.health_record, field_name))
                wall_age = self.wall_clock - self.health_record.observed_at
                _ = self.wall_clock - self.health_record.worker_heartbeat
                _ = self.clock - wall_age
            except OverflowError as exc:
                raise ValueError(
                    "AdmissionState health_record timestamps exceed float range for health refresh"
                ) from exc
        elif self.wall_clock is not None:
            raise ValueError("AdmissionState.wall_clock requires health_record")

    def build_cache(self) -> AdmissionCache:
        """Build a fresh deterministic `AdmissionCache` preserving exact numeric values."""
        read_pending = self.read_pending_micro
        read_tier = self.read_tier
        clock_val = self.clock
        if self.health_record is not None:
            record_payload = self.health_record.to_dict()
            assert self.wall_clock is not None
            wall_val = self.wall_clock

            def _read_health() -> dict[str, Any]:
                return dict(record_payload)

            def _wall_clock() -> int | float:
                return wall_val

            cache = AdmissionCache(
                lambda _ws: Admission(read_pending, read_tier),
                clock=lambda: clock_val,
                health_read=_read_health,
                wall_clock=_wall_clock,
            )
        else:
            cache = AdmissionCache(
                lambda _ws: Admission(read_pending, read_tier),
                clock=lambda: clock_val,
            )
        if self.health_observed_at is not None:
            assert self.health_p95_age_seconds is not None
            cache.health = DrainHealth(self.health_observed_at, self.health_p95_age_seconds)
        if self.entry_cached_at is not None:
            entry_val: Admission | None = None
            if self.pending_micro is not None:
                assert self.tier is not None
                entry_val = Admission(self.pending_micro, self.tier)
            cache.entries[self.workspace_id] = (self.entry_cached_at, entry_val)
        return cache


DEFAULT_ADMISSION: AdmissionState = AdmissionState()


@dataclass(frozen=True)
class HandlerFixture:
    """Declarative specification of the Runtime and Settings built for a case.

    Names one of the fixed handoff fixtures (`memory`, `outbox`,
    `memory_writer_stopped`, `memory_no_queue`) alongside the signing key,
    authority, per-phase admission state (`admission` at ticket issue and
    optional `settlement_admission` at settlement), and supported `Settings`
    fields. `Runtime`, `TicketSigner`, and `Settings` instances are always
    built fresh from this immutable fixture rather than captured from live
    objects.

    Construction (`__post_init__`) strictly validates fixture inputs and rejects
    unsupported combinations:
    - exact Python types on every field (rejecting bool-as-int, str-as-bool,
      float-as-int, and any Pydantic Settings coercion);
    - known fixture `name`, `service_surface`, `async_settle_handoff_mode`, and
      their pairing (`outbox` <-> `outbox`, memory variants <-> `memory`);
    - `runtime_present=False` coupling (`signer_present=False`, `admission=None`,
      `settlement_admission=INHERIT_ADMISSION`);
    - Ed25519 key material and `TrustedKey` metadata via `build_signer()` when
      `signer_present=True`; and
    - `Settings` invariants via `build_settings()` with exact round-trip equality.

    Invalid authority states are deliberately representable on `HandlerFixture`
    so callers can describe authority configurations that fail later during
    ticket signing, case building, or handler execution:
    - empty `region` or `journal_region` strings;
    - non-positive `epoch` values (such as `0` or `-1`); and
    - `async_settle_ticket_ttl_seconds` values accepted by `Settings` (1..300)
      whose signing lifetime is at or below `TICKET_CLOCK_SKEW_ALLOWANCE_SECONDS`
      (failing `signer.sign` / `load_runtime` rather than `Settings`).
    """

    name: HandoffFixtureName = "memory"
    runtime_present: bool = True
    signer_present: bool = True
    signer_seed_hex: str = KEY_SEED_HEX
    signer_kid: str = TICKET_KID
    signer_iss: str = TICKET_ISS
    signer_aud: str = TICKET_AUD
    region: str = JOURNAL_REGION
    epoch: int = EPOCH
    journal_region: str | None = None
    admission: AdmissionState | None = DEFAULT_ADMISSION
    settlement_admission: AdmissionState | None | Literal[_InheritAdmission.INHERIT] = INHERIT_ADMISSION
    environment: str = "test"
    service_surface: ServiceSurface = "combined"
    async_settle_enabled: bool = True
    async_settle_protection: bool = True
    async_settle_decide_route: bool = True
    async_settle_handoff_mode: HandoffMode = "memory"
    async_settle_accept_regions: str = ""
    serving_region: str = ""
    primary_region: str = "us-central1"
    async_settle_pilot_workspaces: str = ""
    async_settle_pilot_cap_micro: int = 0
    async_settle_fastpath_overlap_workspaces: str = ""
    async_settle_fastpath_reserved_workspaces: str = ""
    async_settle_ticket_ttl_seconds: int = 300
    fastpath_pilot_all: bool = False
    fastpath_pilot_workspaces: str = ""
    fastpath_pilot_exclude: str = ""
    storage_backend: str = "memory"

    def __post_init__(self) -> None:
        _require_in("fixture name", self.name, _VALID_FIXTURE_NAMES)
        for name in ("runtime_present", "signer_present", *_SETTINGS_BOOL_FIELDS):
            _require_exact_type("HandlerFixture", name, getattr(self, name), bool)
        for name in ("signer_seed_hex", "signer_kid", "signer_iss", "signer_aud", "region", *_SETTINGS_STR_FIELDS):
            _require_exact_type("HandlerFixture", name, getattr(self, name), str)
        for name in ("epoch", *_SETTINGS_INT_FIELDS):
            _require_exact_type("HandlerFixture", name, getattr(self, name), int)
        if self.journal_region is not None:
            _require_exact_type("HandlerFixture", "journal_region", self.journal_region, str)
        if self.admission is not None:
            _require_exact_type("HandlerFixture", "admission", self.admission, AdmissionState)
        if self.settlement_admission is not INHERIT_ADMISSION and self.settlement_admission is not None:
            _require_exact_type("HandlerFixture", "settlement_admission", self.settlement_admission, AdmissionState)
        if not self.runtime_present:
            if self.signer_present:
                raise ValueError("fixture with runtime_present=False requires signer_present=False")
            if self.admission is not None or self.settlement_admission is not INHERIT_ADMISSION:
                raise ValueError(
                    "fixture with runtime_present=False requires admission=None "
                    "and settlement_admission=INHERIT_ADMISSION"
                )
        if self.signer_present:
            if _HEX_SEED_RE.fullmatch(self.signer_seed_hex) is None:
                raise ValueError("signer_seed_hex must be 64 hex characters encoding 32 Ed25519 bytes")
            self.build_signer()
        _require_in("service_surface", self.service_surface, _VALID_SERVICE_SURFACES)
        _require_in("async_settle_handoff_mode", self.async_settle_handoff_mode, _VALID_HANDOFF_MODES)
        expected_handoff = "outbox" if self.name == "outbox" else "memory"
        if self.async_settle_handoff_mode != expected_handoff:
            raise ValueError(f"{self.name} fixture requires async_settle_handoff_mode={expected_handoff!r}")

        try:
            rebuilt = self.build_settings()
        except (TypeError, ValueError, ValidationError) as exc:
            raise ValueError("invalid HandlerFixture Settings combination") from exc
        for field_name in SUPPORTED_SETTINGS_FIELDS:
            actual_val = getattr(self, field_name)
            rebuilt_val = getattr(rebuilt, field_name)
            if type(actual_val) is not type(rebuilt_val) or actual_val != rebuilt_val:
                raise ValueError(
                    f"HandlerFixture.{field_name} ({actual_val!r} of type {type(actual_val).__name__}) "
                    f"did not match rebuilt Settings ({rebuilt_val!r} of type {type(rebuilt_val).__name__})"
                )

    def issue_admission_state(self) -> AdmissionState | None:
        """Admission cache state used at ticket issue."""
        return self.admission

    def effective_settlement_admission(self) -> AdmissionState | None:
        """Admission cache state used at settlement (independent of ticket issue when set)."""
        if self.settlement_admission is INHERIT_ADMISSION:
            return self.admission
        return self.settlement_admission

    def build_signer(self) -> TicketSigner:
        """Rebuild the deterministic `TicketSigner` described by this fixture."""
        if not self.signer_present:
            raise ValueError("fixture has no TicketSigner")
        return make_signer(
            self.signer_seed_hex,
            kid=self.signer_kid,
            iss=self.signer_iss,
            aud=self.signer_aud,
        )

    def _build_runtime_with_admission(self, admission_state: AdmissionState | None) -> Runtime:
        if not self.runtime_present:
            raise ValueError("fixture has no Runtime")
        signer = self.build_signer() if self.signer_present else None
        cache = admission_state.build_cache() if admission_state is not None else None
        memory = make_memory_handoff(running=(self.name == "memory")) if self.name in ("memory", "memory_writer_stopped") else None
        return Runtime(signer, cache, self.region, self.epoch, journal_region=self.journal_region, memory=memory)

    def build_signing_runtime(self) -> Runtime:
        return self._build_runtime_with_admission(self.issue_admission_state())

    def build_runtime(self) -> Runtime:
        return self._build_runtime_with_admission(self.effective_settlement_admission())

    def build_optional_runtime(self) -> Runtime | None:
        return self.build_runtime() if self.runtime_present else None

    @classmethod
    def memory(cls, **overrides: Any) -> HandlerFixture:
        return cls(name="memory", async_settle_handoff_mode="memory", **overrides)

    @classmethod
    def outbox(cls, **overrides: Any) -> HandlerFixture:
        return cls(name="outbox", async_settle_handoff_mode="outbox", **overrides)

    @classmethod
    def memory_writer_stopped(cls, **overrides: Any) -> HandlerFixture:
        return cls(name="memory_writer_stopped", async_settle_handoff_mode="memory", **overrides)

    @classmethod
    def memory_no_queue(cls, **overrides: Any) -> HandlerFixture:
        return cls(name="memory_no_queue", async_settle_handoff_mode="memory", **overrides)

    @classmethod
    def no_runtime(cls, **overrides: Any) -> HandlerFixture:
        return cls(runtime_present=False, signer_present=False, admission=None, **overrides)

    @classmethod
    def no_signer(cls, **overrides: Any) -> HandlerFixture:
        return cls(runtime_present=True, signer_present=False, **overrides)

    @classmethod
    def named(cls, name: HandoffFixtureName, **overrides: Any) -> HandlerFixture:
        _require_in("named fixture", name, _VALID_FIXTURE_NAMES)
        mode: HandoffMode = "outbox" if name == "outbox" else "memory"
        return cls(name=name, async_settle_handoff_mode=mode, **overrides)

    def build_settings(self) -> Settings:
        """Rebuild the deterministic `Settings` described by this fixture."""
        return make_settings(**{name: getattr(self, name) for name in SUPPORTED_SETTINGS_FIELDS})


CORPUS_FIXTURE: HandlerFixture = HandlerFixture()
NAMED_FIXTURES: dict[HandoffFixtureName, HandlerFixture] = {
    "memory": CORPUS_FIXTURE,
    "outbox": HandlerFixture.outbox(),
    "memory_writer_stopped": HandlerFixture.memory_writer_stopped(),
    "memory_no_queue": HandlerFixture.memory_no_queue(),
}


def _resolve_fixture(
    fixture: HandlerFixture | HandoffFixtureName | None,
    *,
    workspace_id: str = WORKSPACE_ID,
) -> HandlerFixture:
    """Resolve a declarative `HandlerFixture` or named fixture strictly."""
    if fixture is None:
        if workspace_id == WORKSPACE_ID:
            return CORPUS_FIXTURE
        return HandlerFixture(admission=AdmissionState(workspace_id=workspace_id))
    if type(fixture) is str:
        if fixture not in NAMED_FIXTURES:
            raise ValueError(f"unsupported named fixture: {fixture!r}")
        resolved = NAMED_FIXTURES[cast(HandoffFixtureName, fixture)]
        if workspace_id != WORKSPACE_ID and resolved.admission is not None:
            return replace(
                resolved,
                admission=replace(resolved.admission, workspace_id=workspace_id),
            )
        return resolved
    if type(fixture) is HandlerFixture:
        return fixture
    raise ValueError(
        "builders accept only a declarative HandlerFixture or named fixture, "
        f"got {type(fixture).__name__}"
    )


@dataclass(frozen=True)
class ExpectedAnswer:
    """Expected answer from `async_settle_handler.handle` for a counted case.

    `outcome="accepted"` is a corpus outcome category meaning the request
    passed every post-count gate; it is not the literal JSON
    `acceptance.status` string. Accepted async cases return HTTP 202 with
    `acceptance.status="accepted"` and `settlement_status="pending"`, while
    accepted synchronous cases finish immediately via `finish()` and
    `response(row, duplicate=True)`, returning HTTP 200 with
    `acceptance.status="duplicate"` and `settlement_status="settled"` or
    `"refunded"`.
    """

    outcome: OutcomeKind
    status_code: int
    stage: PostCountStage
    sync_required_reason: str | None = None
    exclusion_reason: str | None = None
    error_type: str | None = None
    error_message: str | None = None
    cause: str | None = None
    expected_cost_microdollars: int | None = None
    claimed_cost_microdollars: int | None = None
    mutation: str = ""

    def __post_init__(self) -> None:
        _require_in("ExpectedAnswer.outcome", self.outcome, _VALID_OUTCOME_KINDS)
        _require_in("ExpectedAnswer.stage", self.stage, _VALID_POST_COUNT_STAGES)
        _require_exact_type("ExpectedAnswer", "status_code", self.status_code, int)


@dataclass(frozen=True)
class AuthorizationRequirement:
    """Store-side and catalog lifecycle fixture requirements honored during replay.

    The generator runs without a store; the replay harness seeds the
    authorization hold and installs the live catalog state described here before
    calling `handler.handle`:
    - `hold_relation`: how the case's charge relates to the authorization's
      reserved hold (`"default"` an ordinary covering hold, `"under"` hold =
      charge + 1, `"at"` hold = charge, `"over"` hold = charge - 1).
    - `endpoint_lifecycle`: catalog state change between authorize (when the
      snapshot was frozen) and settle (`"unchanged"`, `"retired"` meaning the
      selected endpoint left the live catalog after authorize, or `"repriced"`
      meaning the live catalog's rates changed after authorize while the frozen
      snapshot's rates still govern settle).
    """

    hold_relation: HoldRelation = "default"
    endpoint_lifecycle: EndpointLifecycle = "unchanged"
    repriced_prompt_price: int | None = None
    repriced_completion_price: int | None = None
    app_id: str = ""
    tags: tuple[tuple[str, str], ...] = ()
    created_at_offset_seconds: int = 0

    def __post_init__(self) -> None:
        if type(self.hold_relation) is not str or self.hold_relation not in ("default", "under", "at", "over"):
            raise ValueError(f"unsupported hold_relation: {self.hold_relation!r}")
        if type(self.endpoint_lifecycle) is not str or self.endpoint_lifecycle not in ("unchanged", "retired", "repriced"):
            raise ValueError(f"unsupported endpoint_lifecycle: {self.endpoint_lifecycle!r}")
        if self.endpoint_lifecycle == "repriced":
            for attr_name in ("repriced_prompt_price", "repriced_completion_price"):
                val = getattr(self, attr_name)
                if type(val) is not int or not (0 <= val <= INT64_MAX):
                    raise ValueError(
                        f"repriced AuthorizationRequirement requires exact int UInt {attr_name}, got {val!r}"
                    )
        elif self.repriced_prompt_price is not None or self.repriced_completion_price is not None:
            raise ValueError(
                "repriced prices are only valid when endpoint_lifecycle='repriced'"
            )
        _require_exact_type("AuthorizationRequirement", "app_id", self.app_id, str)
        _require_exact_type("AuthorizationRequirement", "created_at_offset_seconds", self.created_at_offset_seconds, int)
        if self.created_at_offset_seconds < 0:
            raise ValueError(f"created_at_offset_seconds must be non-negative, got {self.created_at_offset_seconds!r}")
        if type(self.tags) is not tuple or any(
            type(item) is not tuple or len(item) != 2 or type(item[0]) is not str or type(item[1]) is not str
            for item in self.tags
        ):
            raise ValueError(f"AuthorizationRequirement.tags must be tuple of (str, str) pairs, got {self.tags!r}")


DEFAULT_AUTHORIZATION_REQUIREMENT: AuthorizationRequirement = AuthorizationRequirement()


def ticket_is_live(
    ticket: str,
    *,
    fixture: HandlerFixture | HandoffFixtureName = CORPUS_FIXTURE,
    now: int = NOW,
) -> bool:
    """Derive ticket liveness from its signed `iat` and `exp` claims at `now`."""
    resolved = _resolve_fixture(fixture)
    signer = resolved.build_signer()
    claims = verify_lookup_ticket(ticket, [signer.trusted], now)
    return claims.iat <= now < claims.exp


@dataclass(frozen=True)
class AsyncV1Case:
    """One counted async-v1 settle or refund case.

    Every `AsyncV1Case` passes `async_settle_handler.parse` and
    `async_settle_handler.verify` and so reaches `shape_counts.async_settle` in
    `_handle`. `body` is the full JSON-serializable dict read by `parse`
    (`billing_snapshot`, `settlement_ticket`, `raw_usage`, `observed`,
    `terminal`). `kind` and `mode` carry what `async_settle_signature` reads
    beside the body. `expected` holds the answer `handler.handle` returns for
    the case's own numbers. `fixture` stores the deterministic runtime and
    settings description required to replay the case. `authorization_requirement`
    declares store-side fixture requirements for later replay. When `raw_body`
    is set, it holds an alternate raw JSON byte spelling of `body` accepted by
    `parse`.
    """

    body: dict[str, Any]
    kind: Kind = "settle"
    mode: Mode = "async"
    counted: bool = True
    expected: ExpectedAnswer = ExpectedAnswer(
        outcome="accepted",
        status_code=202,
        stage="accepted",
    )
    authorization_requirement: AuthorizationRequirement = DEFAULT_AUTHORIZATION_REQUIREMENT
    fixture: HandlerFixture = CORPUS_FIXTURE
    tag: str = ""
    ticket_live: bool = True
    raw_body: bytes | None = None

    def __post_init__(self) -> None:
        _validate_kind(self.kind)
        _validate_mode(self.mode)
        if type(self.counted) is not bool:
            raise ValueError(f"unsupported AsyncV1Case.counted: {self.counted!r}")
        if type(self.ticket_live) is not bool:
            raise ValueError(f"unsupported AsyncV1Case.ticket_live: {self.ticket_live!r}")
        if type(self.expected) is not ExpectedAnswer:
            raise ValueError(f"unsupported AsyncV1Case.expected: {type(self.expected).__name__}")
        if type(self.authorization_requirement) is not AuthorizationRequirement:
            raise ValueError(
                "unsupported AsyncV1Case.authorization_requirement: "
                f"{type(self.authorization_requirement).__name__}"
            )
        if type(self.fixture) is not HandlerFixture:
            raise ValueError(f"unsupported AsyncV1Case.fixture: {type(self.fixture).__name__}")

    @property
    def synchronous(self) -> bool:
        return _mode_is_synchronous(self.mode)

    @property
    def accepted(self) -> bool:
        return self.expected.outcome == "accepted"

    @property
    def handoff_fixture(self) -> HandoffFixtureName:
        return self.fixture.name

    def wire_bytes(self) -> bytes:
        if self.raw_body is not None:
            return self.raw_body
        return json.dumps(self.body, separators=(",", ":")).encode("utf-8")

    def handler_runtime(self) -> Runtime:
        """Fresh Runtime rebuilt from `self.fixture` for replaying this case."""
        return self.fixture.build_runtime()

    def handler_settings(self) -> Settings:
        """Settings rebuilt from `self.fixture` for replaying this case."""
        return self.fixture.build_settings()


def make_endpoint(
    *,
    prompt_convention: PromptConvention = "includes_cache",
    prompt_price: int = DEFAULT_PROMPT_PRICE,
    completion_price: int = DEFAULT_COMPLETION_PRICE,
    price_tiers: tuple[PriceTier, ...] = (),
    endpoint_id: str | None = None,
    model_id: str | None = None,
    provider: str | None = None,
) -> ModelEndpoint:
    """Build a deterministic Credits ModelEndpoint for `billing.build_snapshot`."""
    validated_convention = _validate_prompt_convention(prompt_convention)
    if validated_convention == "excludes_cache":
        default_provider = EXCLUDES_CACHE_PROVIDER
        default_model_id = EXCLUDES_CACHE_MODEL_ID
        default_id = EXCLUDES_CACHE_ENDPOINT_ID
    else:
        default_provider = INCLUDES_CACHE_PROVIDER
        default_model_id = INCLUDES_CACHE_MODEL_ID
        default_id = INCLUDES_CACHE_ENDPOINT_ID
    return ModelEndpoint(
        id=endpoint_id or default_id,
        model_id=model_id or default_model_id,
        provider=provider or default_provider,
        usage_type="Credits",
        prompt_price_microdollars_per_million_tokens=prompt_price,
        completion_price_microdollars_per_million_tokens=completion_price,
        price_tiers=price_tiers,
    )


def _endpoint_id_of_len(length: int) -> str:
    prefix = f"{INCLUDES_CACHE_MODEL_ID}@{INCLUDES_CACHE_PROVIDER}/"
    assert length > len(prefix)
    return prefix + "e" * (length - len(prefix))


def _model_id_of_len(length: int) -> str:
    prefix = "fixture-lab/"
    assert length > len(prefix)
    return prefix + "m" * (length - len(prefix))


def default_endpoints(
    *,
    candidates: CandidatesWord = "1",
    prompt_convention: PromptConvention = "includes_cache",
    prompt_price: int = DEFAULT_PROMPT_PRICE,
    completion_price: int = DEFAULT_COMPLETION_PRICE,
    price_tiers: tuple[PriceTier, ...] = (),
) -> tuple[tuple[ModelEndpoint, ...], str]:
    """Return `(endpoints, selected_endpoint_id)` for a 1- or multi-candidate snapshot."""
    validated_candidates = _validate_candidates_word(candidates)
    validated_convention = _validate_prompt_convention(prompt_convention)
    primary = make_endpoint(
        prompt_convention=validated_convention,
        prompt_price=prompt_price,
        completion_price=completion_price,
        price_tiers=price_tiers,
    )
    if validated_candidates == "1":
        return (primary,), primary.id
    if validated_convention == "includes_cache":
        other = make_endpoint(
            prompt_convention="excludes_cache",
            prompt_price=DEFAULT_PROMPT_PRICE,
            completion_price=DEFAULT_COMPLETION_PRICE,
        )
    else:
        other = make_endpoint(
            prompt_convention="includes_cache",
            prompt_price=DEFAULT_PROMPT_PRICE,
            completion_price=DEFAULT_COMPLETION_PRICE,
        )
    return (primary, other), primary.id


def require_default_int_max_str_digits() -> int:
    """Require Python's default 4300 integer string conversion digit limit."""
    limit = sys.get_int_max_str_digits()
    if limit != REQUIRED_INT_MAX_STR_DIGITS:
        raise RuntimeError(
            "async-v1 corpus requires Python's default int_max_str_digits="
            f"{REQUIRED_INT_MAX_STR_DIGITS}, got {limit}; unset PYTHONINTMAXSTRDIGITS "
            f"or call sys.set_int_max_str_digits({REQUIRED_INT_MAX_STR_DIGITS})"
        )
    return limit


@functools.lru_cache(maxsize=8)
def _int_str_digits_error_template(limit: int) -> tuple[str, str] | None:
    """Derive the current interpreter's integer digit-limit ValueError prefix and suffix."""
    if limit <= 0:
        return None
    a = limit + 1
    b = a + 1
    while str(b)[0] == str(a)[0] or str(b)[-1] == str(a)[-1]:
        b += 1
    messages: list[str] = []
    for digits in (a, b):
        try:
            int("9" * digits)
        except ValueError as exc:
            messages.append(str(exc))
    if len(messages) != 2:
        return None
    m1, m2 = messages
    if m1 == m2:
        return m1, ""
    prefix_len = 0
    while prefix_len < min(len(m1), len(m2)) and m1[prefix_len] == m2[prefix_len]:
        prefix_len += 1
    suffix_len = 0
    while (
        suffix_len < min(len(m1) - prefix_len, len(m2) - prefix_len)
        and m1[len(m1) - 1 - suffix_len] == m2[len(m2) - 1 - suffix_len]
    ):
        suffix_len += 1
    prefix = m1[:prefix_len]
    suffix = m1[len(m1) - suffix_len :] if suffix_len else ""
    return prefix, suffix


def is_int_max_str_digits_error(exc: BaseException | None) -> bool:
    """True when `exc` is the interpreter's integer string-digit limit ValueError."""
    if type(exc) is not ValueError:
        return False
    limit = sys.get_int_max_str_digits()
    template = _int_str_digits_error_template(limit)
    if template is None:
        return False
    prefix, suffix = template
    msg = str(exc)
    if not suffix and msg == prefix:
        return True
    if not msg.startswith(prefix) or (suffix and not msg.endswith(suffix)):
        return False
    end = len(msg) - len(suffix) if suffix else len(msg)
    if end < len(prefix):
        return False
    middle = msg[len(prefix) : end]
    return middle.isdigit() and int(middle) > limit


def cause_label(exc: BaseException | None) -> str:
    """Short canonical cause label extracted from an underlying exception."""
    if exc is None:
        return ""
    if isinstance(exc, ValidationError):
        errors = exc.errors()
        if errors:
            first = errors[0]
            ctx = first.get("ctx")
            if first.get("type") == "value_error" and isinstance(ctx, dict) and "error" in ctx:
                return str(ctx["error"])
            loc = ".".join(str(part) for part in first.get("loc", ()))
            err_type = str(first.get("type", "validation_error"))
            return f"{err_type}:{loc}" if loc else err_type
    if isinstance(exc, json.JSONDecodeError):
        return "json_decode_error"
    if is_int_max_str_digits_error(exc):
        return "int_max_str_digits"
    return str(exc)


def _sync_required_answer(
    stage: PostCountStage,
    reason: str,
    *,
    cause: str | None = None,
    exclusion_reason: str | None = None,
    mutation: str = "",
) -> ExpectedAnswer:
    return ExpectedAnswer(
        outcome="sync_required",
        status_code=200,
        stage=stage,
        sync_required_reason=reason,
        exclusion_reason=exclusion_reason,
        cause=reason if cause is None else cause,
        mutation=mutation,
    )


def _error_answer(
    stage: PostCountStage,
    status_code: int,
    error_type: str,
    error_message: str,
    cause: str,
    *,
    expected_cost: int | None = None,
    claimed_cost: int | None = None,
    mutation: str = "",
) -> ExpectedAnswer:
    return ExpectedAnswer(
        outcome="error",
        status_code=status_code,
        stage=stage,
        error_type=error_type,
        error_message=error_message,
        cause=cause,
        expected_cost_microdollars=expected_cost,
        claimed_cost_microdollars=claimed_cost,
        mutation=mutation,
    )


def _accepted_answer(
    status_code: int,
    amount: int,
    claimed: int,
    *,
    mutation: str = "",
) -> ExpectedAnswer:
    return ExpectedAnswer(
        outcome="accepted",
        status_code=status_code,
        stage="accepted",
        expected_cost_microdollars=amount,
        claimed_cost_microdollars=claimed,
        mutation=mutation,
    )


def _intent_failure_cause(parsed: handler.Input, exc: HTTPException) -> str:
    candidate = next(
        c for c in parsed.snapshot.candidates if c.endpoint_id == parsed.terminal.selected_endpoint
    )
    over_ep = len(candidate.endpoint_id) > INTENT_ID_MAX_LEN
    over_model = len(candidate.model_id) > INTENT_ID_MAX_LEN
    if over_ep and over_model:
        return "endpoint_id_and_model_id_length"
    if over_ep:
        return "endpoint_id_length"
    if over_model:
        return "model_id_length"
    return cause_label(exc.__cause__)


def determine_expected_answer(
    body: dict[str, Any],
    *,
    kind: Kind,
    mode: Mode,
    fixture: HandlerFixture | HandoffFixtureName = CORPUS_FIXTURE,
    now: int = NOW,
    raw_body: bytes | None = None,
    mutation: str = "",
) -> ExpectedAnswer:
    """Compute a counted case's `ExpectedAnswer` in `async_settle_handler._handle`'s order."""
    validated_kind = _validate_kind(kind)
    synchronous = _mode_is_synchronous(mode)
    _require_exact_type("determine_expected_answer", "now", now, int)
    resolved_fixture = _resolve_fixture(fixture)
    runtime = resolved_fixture.build_runtime()
    settings = resolved_fixture.build_settings()
    raw_bytes = raw_body if raw_body is not None else json.dumps(body, separators=(",", ":")).encode("utf-8")
    parsed = handler.parse(raw_bytes)
    claims = handler.verify(parsed, runtime, validated_kind, now)

    excluded = billing.exclusion(parsed.observed)
    if not synchronous and claims.route_type == "decide" and not settings.async_settle_decide_route:
        excluded = "unsupported_route"
    if excluded is not None:
        return _sync_required_answer(
            "exclusion", "unsupported_cohort", cause=excluded, exclusion_reason=excluded, mutation=mutation
        )

    try:
        amount = handler.price(parsed)
    except HTTPException as exc:
        if exc.status_code == 409:
            err = cast(dict[str, Any], exc.detail)["error"]
            return _error_answer(
                "price", 409, "conflict", "Async settlement amount mismatch", "amount_mismatch",
                expected_cost=int(err["expected_cost_microdollars"]),
                claimed_cost=int(err["claimed_cost_microdollars"]),
                mutation=mutation,
            )
        if exc.status_code != 400:
            raise AssertionError(f"unexpected price() status {exc.status_code}") from exc
        return _error_answer(
            "price", 400, "bad_request", "Invalid async settlement snapshot",
            cause_label(exc.__cause__), mutation=mutation,
        )

    try:
        row = handler.intent(parsed, claims, amount, refill=settings.service_surface == "internal")
    except HTTPException as exc:
        if exc.status_code != 400:
            raise AssertionError(f"unexpected intent() status {exc.status_code}") from exc
        return _error_answer(
            "intent", 400, "bad_request", "Invalid async settlement snapshot",
            _intent_failure_cause(parsed, exc), mutation=mutation,
        )

    if not synchronous and now >= claims.exp:
        return _sync_required_answer("fresh_ticket", "ticket_expired", cause="ticket validity", mutation=mutation)
    if not synchronous and not settings.async_settle_admission_enabled:
        return _sync_required_answer("admission", "disabled", mutation=mutation)

    if synchronous:
        if row.auto_refill_workspace_id is not None:
            return _error_answer(
                "admission", 503, "service_unavailable",
                "Persistent storage is temporarily unavailable; retry.",
                "refill_unattached", mutation=mutation,
            )
        return _accepted_answer(200, amount, parsed.terminal.charge_micro, mutation=mutation)

    assert runtime.signer is not None
    expected_claims = claims.model_dump(mode="json")
    expected_claims.update(
        journal_region=runtime.effective_journal_region,
        epoch=runtime.epoch,
        iss=runtime.signer.trusted.iss,
        aud="router-settlement",
    )
    try:
        verify_ticket(parsed.ticket, [runtime.signer.trusted], expected_claims, now)
    except ValueError as exc:
        return _error_answer(
            "fresh_ticket", 401, "unauthorized", "Invalid settlement ticket", str(exc), mutation=mutation
        )

    for allowed, reason, cause in (
        (settings.async_settle_accept_region_allowed(), "unsupported_cohort", "region_not_accepting"),
        (settings.async_settle_pilot_allows(claims.workspace_id), "not_eligible", "pilot_not_allowed"),
        (claims.async_eligible, "not_eligible", "ticket_not_eligible"),
    ):
        if not allowed:
            return _sync_required_answer("admission", reason, cause=cause, mutation=mutation)

    memory_mode = settings.async_settle_handoff_mode == "memory"
    queued_micro = runtime.memory.pending(claims.workspace_id) if (memory_mode and runtime.memory is not None) else 0
    if runtime.admission is None or not timing.eligible(
        runtime.admission,
        claims.workspace_id,
        settings.async_settle_pilot_cap_micro,
        queued_micro=queued_micro,
        cached_only=memory_mode,
    ):
        reason = handler.admission_reason(
            runtime, claims.workspace_id, settings.async_settle_pilot_cap_micro, queued_micro=queued_micro
        )
        return _sync_required_answer("admission", reason, mutation=mutation)

    if memory_mode:
        if resolved_fixture.name == "memory_no_queue":
            return _sync_required_answer("admission", "handoff_unhealthy", mutation=mutation)
        # Probe on a fresh discarded MemoryHandoff so no work is ever left queued.
        mem_resp = make_memory_handoff(running=(resolved_fixture.name == "memory")).accept(row)
        if mem_resp.status_code == 200:
            reason = str(json.loads(bytes(mem_resp.body))["data"]["reason"])
            return _sync_required_answer("admission", reason, mutation=mutation)
        if mem_resp.status_code != 202:
            raise AssertionError(f"unexpected MemoryHandoff.accept() status {mem_resp.status_code}")

    return _accepted_answer(202, amount, parsed.terminal.charge_micro, mutation=mutation)


def _resolve_endpoints(
    *,
    endpoints: Sequence[ModelEndpoint] | None,
    selected_endpoint: str | None,
    candidates: CandidatesWord,
    prompt_convention: PromptConvention,
    prompt_price: int,
    completion_price: int,
    price_tiers: tuple[PriceTier, ...],
) -> tuple[tuple[ModelEndpoint, ...], str]:
    if endpoints is None:
        ep_tuple, default_selected = default_endpoints(
            candidates=candidates,
            prompt_convention=prompt_convention,
            prompt_price=prompt_price,
            completion_price=completion_price,
            price_tiers=price_tiers,
        )
        return ep_tuple, (selected_endpoint if selected_endpoint is not None else default_selected)
    ep_tuple = tuple(endpoints)
    return ep_tuple, (selected_endpoint if selected_endpoint is not None else ep_tuple[0].id)


def _route_literal(route_type: str) -> Literal["chat.completions", "responses", "messages", "decide"]:
    if route_type == "chat.completions":
        return "chat.completions"
    if route_type == "responses":
        return "responses"
    if route_type == "messages":
        return "messages"
    if route_type == "decide":
        return "decide"
    raise ValueError(f"unsupported async-v1 route_type: {route_type!r}")


def build_counted_case(
    *,
    raw_usage: dict[str, Any],
    usage: billing.NormalizedUsage,
    charge_micro: int,
    observed: dict[str, Any] | None = None,
    endpoints: Sequence[ModelEndpoint] | None = None,
    selected_endpoint: str | None = None,
    kind: Kind = "settle",
    mode: Mode = "async",
    candidates: CandidatesWord = "1",
    prompt_convention: PromptConvention = "includes_cache",
    prompt_price: int = DEFAULT_PROMPT_PRICE,
    completion_price: int = DEFAULT_COMPLETION_PRICE,
    price_tiers: tuple[PriceTier, ...] = (),
    ticket_now: int = NOW,
    ticket_epoch: int | None = None,
    ticket_journal_region: str | None = None,
    fixture: HandlerFixture | HandoffFixtureName | None = None,
    settlement_admission: AdmissionState | None | Literal[_InheritAdmission.INHERIT] = INHERIT_ADMISSION,
    authorization_id: str = AUTH_ID,
    workspace_id: str = WORKSPACE_ID,
    key_id: str = KEY_ID,
    reservation_id: str = RESERVATION_ID,
    invocation_nonce: str = INVOCATION_NONCE,
    authorization_requirement: AuthorizationRequirement = DEFAULT_AUTHORIZATION_REQUIREMENT,
    mutation: str = "",
    tag: str = "",
) -> AsyncV1Case:
    """Build any counted `AsyncV1Case` (passing `parse` and `verify`).

    Builds the eligible authorization snapshot and signs the ticket
    independently of `observed` (matching only `route_type` and `streamed`,
    which `verify` binds), and allows `raw_usage`, `usage`, `charge_micro`,
    `selected_endpoint`, `ticket_epoch`, `ticket_journal_region`, and
    `settlement_admission` to vary independently of `billing.evaluate` or
    ticket-issue admission state. Runtime and settings are always constructed
    from a declarative `HandlerFixture` or named fixture.
    """
    validated_kind, validated_mode = _validate_kind(kind), _validate_mode(mode)
    validated_candidates = _validate_candidates_word(candidates)
    validated_convention = _validate_prompt_convention(prompt_convention)
    _require_exact_type("build_counted_case", "authorization_requirement", authorization_requirement, AuthorizationRequirement)
    _require_exact_type("build_counted_case", "ticket_now", ticket_now, int)
    if ticket_epoch is not None:
        _require_exact_type("build_counted_case", "ticket_epoch", ticket_epoch, int)
    case_fixture = _resolve_fixture(fixture, workspace_id=workspace_id)
    if settlement_admission is not INHERIT_ADMISSION:
        if settlement_admission is not None:
            _require_exact_type("build_counted_case", "settlement_admission", settlement_admission, AdmissionState)
        case_fixture = replace(case_fixture, settlement_admission=settlement_admission)
    if not case_fixture.runtime_present or not case_fixture.signer_present:
        raise ValueError("counted case requires a fixture with runtime_present=True and signer_present=True")

    raw_dict = copy.deepcopy(raw_usage)
    observed_dict = copy.deepcopy(observed) if observed is not None else {}
    billing.RawUsage.model_validate(raw_dict)
    observed_model = billing.parse_eligibility(json.dumps(observed_dict, separators=(",", ":")))
    route_type = _route_literal(observed_model.route_type)
    requested_model = billing.Eligibility(route_type=route_type, streamed=observed_model.streamed)
    ep_tuple, chosen_endpoint = _resolve_endpoints(
        endpoints=endpoints, selected_endpoint=selected_endpoint, candidates=validated_candidates,
        prompt_convention=validated_convention, prompt_price=prompt_price,
        completion_price=completion_price, price_tiers=price_tiers,
    )
    snapshot = billing.build_snapshot(ep_tuple, requested_model)
    snapshot_hash = billing.canonical_hash(snapshot)

    working_settings = case_fixture.build_settings()
    signing_base_runtime = case_fixture.build_signing_runtime()
    signing_runtime = signing_base_runtime
    if ticket_epoch is not None or ticket_journal_region is not None:
        signing_runtime = Runtime(
            signer=signing_base_runtime.signer,
            admission=signing_base_runtime.admission,
            region=ticket_journal_region or signing_base_runtime.region,
            epoch=ticket_epoch if ticket_epoch is not None else signing_base_runtime.epoch,
            journal_region=ticket_journal_region or signing_base_runtime.effective_journal_region,
            memory=signing_base_runtime.memory,
        )

    terminal = billing.TerminalEnvelope(
        v=1, authorization_id=authorization_id,
        generation_id=generation_id_for_authorization(authorization_id),
        workspace_id=workspace_id, key_id=key_id, invocation_nonce=invocation_nonce,
        billing_authority="local", journal_region=signing_runtime.effective_journal_region,
        epoch=signing_runtime.epoch, selected_endpoint=chosen_endpoint,
        snapshot_version=1, snapshot_hash=snapshot_hash, usage=usage,
        charge_micro=charge_micro, terminal_kind=validated_kind,
        route_type=route_type, streamed=observed_model.streamed,
    )
    _eligible, ticket, _status_url = sign_ticket(
        authorization_id=authorization_id, workspace_id=workspace_id, key_hash=key_id,
        invocation_nonce=invocation_nonce, reservation_id=reservation_id,
        requested=requested_model, digest=snapshot_hash,
        runtime=signing_runtime, settings=working_settings, now=ticket_now,
    )
    body: dict[str, Any] = {
        "billing_snapshot": snapshot.model_dump(mode="json"),
        "settlement_ticket": ticket,
        "raw_usage": raw_dict,
        "observed": observed_dict,
        "terminal": terminal.model_dump(mode="json"),
    }
    live = ticket_is_live(ticket, fixture=case_fixture, now=NOW)
    expected = determine_expected_answer(
        body, kind=validated_kind, mode=validated_mode, fixture=case_fixture, now=NOW, mutation=mutation
    )
    return AsyncV1Case(
        body=body, kind=validated_kind, mode=validated_mode, counted=True, expected=expected,
        authorization_requirement=authorization_requirement, fixture=case_fixture, tag=tag, ticket_live=live,
    )


def build_case(
    *,
    raw_usage: dict[str, Any],
    observed: dict[str, Any] | None = None,
    endpoints: Sequence[ModelEndpoint] | None = None,
    selected_endpoint: str | None = None,
    kind: Kind = "settle",
    mode: Mode = "async",
    candidates: CandidatesWord = "1",
    prompt_convention: PromptConvention = "includes_cache",
    prompt_price: int = DEFAULT_PROMPT_PRICE,
    completion_price: int = DEFAULT_COMPLETION_PRICE,
    price_tiers: tuple[PriceTier, ...] = (),
    ticket_now: int = NOW,
    ticket_epoch: int | None = None,
    ticket_journal_region: str | None = None,
    fixture: HandlerFixture | HandoffFixtureName | None = None,
    settlement_admission: AdmissionState | None | Literal[_InheritAdmission.INHERIT] = INHERIT_ADMISSION,
    authorization_id: str = AUTH_ID,
    workspace_id: str = WORKSPACE_ID,
    key_id: str = KEY_ID,
    reservation_id: str = RESERVATION_ID,
    invocation_nonce: str = INVOCATION_NONCE,
    authorization_requirement: AuthorizationRequirement = DEFAULT_AUTHORIZATION_REQUIREMENT,
    mutation: str = "",
    tag: str = "",
) -> AsyncV1Case:
    """Build an `AsyncV1Case` whose usage and charge come from `billing.evaluate`.

    Validates raw usage and observed eligibility, builds the frozen snapshot,
    evaluates terminal usage and charge (0 for refund), and signs the ticket
    binding the fields `verify` compares.
    """
    validated_kind, validated_mode = _validate_kind(kind), _validate_mode(mode)
    validated_candidates = _validate_candidates_word(candidates)
    validated_convention = _validate_prompt_convention(prompt_convention)
    raw_dict = copy.deepcopy(raw_usage)
    observed_dict = copy.deepcopy(observed) if observed is not None else {}
    raw_model = billing.RawUsage.model_validate(raw_dict)
    observed_model = billing.parse_eligibility(json.dumps(observed_dict, separators=(",", ":")))
    ep_tuple, chosen_endpoint = _resolve_endpoints(
        endpoints=endpoints, selected_endpoint=selected_endpoint, candidates=validated_candidates,
        prompt_convention=validated_convention, prompt_price=prompt_price,
        completion_price=completion_price, price_tiers=price_tiers,
    )
    evaluated = billing.evaluate(billing.build_snapshot(ep_tuple, observed_model), chosen_endpoint, raw_model, observed_model)
    charge_micro = evaluated.charge_micro if validated_kind == "settle" else 0
    return build_counted_case(
        raw_usage=raw_dict, usage=evaluated.usage, charge_micro=charge_micro, observed=observed_dict,
        endpoints=ep_tuple, selected_endpoint=chosen_endpoint, kind=validated_kind, mode=validated_mode,
        candidates=validated_candidates, prompt_convention=validated_convention, ticket_now=ticket_now,
        ticket_epoch=ticket_epoch, ticket_journal_region=ticket_journal_region, fixture=fixture,
        settlement_admission=settlement_admission, authorization_id=authorization_id,
        workspace_id=workspace_id, key_id=key_id, reservation_id=reservation_id,
        invocation_nonce=invocation_nonce, authorization_requirement=authorization_requirement,
        mutation=mutation, tag=tag,
    )


def verify_accepted_case(
    case: AsyncV1Case,
    *,
    fixture: HandlerFixture | HandoffFixtureName | None = None,
    now: int = NOW,
) -> tuple[handler.Input, TicketClaims, int]:
    """Verify `case` is accepted across `parse`, `verify`, `price`, `intent`, and admission gates."""
    if not case.accepted:
        raise ValueError(
            f"case {case.tag!r} is not accepted: outcome={case.expected.outcome!r} "
            f"status={case.expected.status_code} reason={case.expected.sync_required_reason!r}"
        )
    resolved_fixture = case.fixture if fixture is None else _resolve_fixture(fixture)
    actual_expected = determine_expected_answer(
        case.body,
        kind=case.kind,
        mode=case.mode,
        fixture=resolved_fixture,
        now=now,
        raw_body=case.raw_body,
        mutation=case.expected.mutation,
    )
    if actual_expected.outcome != "accepted":
        raise ValueError(
            f"case {case.tag!r} failed acceptance gates: outcome={actual_expected.outcome!r} "
            f"status={actual_expected.status_code} reason={actual_expected.sync_required_reason!r}"
        )
    expected_status = 200 if _mode_is_synchronous(case.mode) else 202
    if case.expected.status_code != expected_status or actual_expected.status_code != expected_status:
        raise ValueError(
            f"case {case.tag!r} expected status {expected_status} for mode={case.mode!r}, "
            f"got declared={case.expected.status_code} actual={actual_expected.status_code}"
        )
    resolved_runtime = resolved_fixture.build_runtime()
    resolved_settings = resolved_fixture.build_settings()
    parsed = handler.parse(case.wire_bytes())
    claims = handler.verify(parsed, resolved_runtime, case.kind, now)
    amount = handler.price(parsed)
    handler.intent(parsed, claims, amount, refill=resolved_settings.service_surface == "internal")
    return parsed, claims, amount
