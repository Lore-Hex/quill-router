"""Synthetic-match request generator for the async-v1 settle/refund wire.

Public facade over the concern-split modules:
- `async_v1_fixtures`: declarative fixtures, validators, case builders, and
  expected-answer prediction.
- `async_v1_cases`: representative discovery, pairwise covering arrays,
  boundaries, exclusions, lexical variants, and counted case generation.
- `async_v1_refused`: pre-count refused cases, reproducible replay state
  outcomes, and declared storage faults.
- `async_v1_inverse`: `signature_of`, `case_for`, and count-line gap checking.

Environment and file isolation:
`make_settings()` constructs `Settings` via `BaseModel.__init__`, skipping
`BaseSettings` source initialization completely so importing or running this
module never reads `.env`, process `TR_*` settings, or any file under `HOME`
(including `~/.quill_cloud_keys.private`). Two transitive imports still read
process environment variables at import time:
- `trusted_router.catalog_registry` (via `trusted_router.services.async_settle`
  and `trusted_router.billing_snapshot`): `provider_lifecycle._utc_now()` reads
  `TR_LIFECYCLE_CLOCK_OVERRIDE`, and `apply_gateway_admission_holds()` via
  `trusted_router.catalog_deployment` reads `TR_PRIMARY_REGION`,
  `TR_SERVING_REGION`, and `TR_ENVIRONMENT`.
- `trusted_router.design_billing` (via `trusted_router.services.async_settle`):
  reads `TR_JUICE_DESIGNS_ENABLED`.

Interpreter configuration:
Corpus generation requires Python's default integer string conversion limit
(`sys.get_int_max_str_digits() == 4300`, `REQUIRED_INT_MAX_STR_DIGITS`) so the
over-limit wire case always emits the same 4,301-digit payload across machines
and is never silently downgraded when the limit is disabled or changed.
`generate_cases()` and `generate_refused_cases()` refuse to generate under any
other limit.
"""

from __future__ import annotations

from tests.terminal_corpus.async_v1_cases import baseline_case, generate_cases
from tests.terminal_corpus.async_v1_fixtures import (
    AUTH_ID,
    CORPUS_FIXTURE,
    EPOCH,
    EXCLUDES_CACHE_ENDPOINT_ID,
    EXPIRED_TICKET_NOW,
    INCLUDES_CACHE_ENDPOINT_ID,
    INHERIT_ADMISSION,
    INT64_MAX,
    INT64_OVER,
    INVOCATION_NONCE,
    JOURNAL_REGION,
    KEY_ID,
    MAX_EVALUATED_CHARGE_MICRO,
    NOW,
    OTHER_KEY_SEED_HEX,
    REQUIRED_INT_MAX_STR_DIGITS,
    RESERVATION_ID,
    STALE_EPOCH,
    WORKSPACE_ID,
    Admission,
    AdmissionCache,
    AdmissionState,
    AsyncV1Case,
    AuthorizationRequirement,
    DrainHealthRecord,
    ExpectedAnswer,
    HandlerFixture,
    HandoffFixtureName,
    Mode,
    ModelName,
    Runtime,
    TicketSigner,
    build_case,
    build_counted_case,
    cause_label,
    default_endpoints,
    determine_expected_answer,
    is_int_max_str_digits_error,
    make_endpoint,
    make_memory_handoff,
    make_signer,
    require_default_int_max_str_digits,
    sign_ticket,
    ticket_is_live,
    verify_accepted_case,
)
from tests.terminal_corpus.async_v1_inverse import (
    CountLineError,
    case_for,
    diagnose_gaps,
    gaps,
    signature_of,
)
from tests.terminal_corpus.async_v1_refused import (
    REPLAY_STATE_OUTCOMES,
    REPLAY_STORAGE_FAULTS,
    RefusedCase,
    ReplayStateOutcome,
    ReplayStorageFault,
    check_refused_case,
    generate_refused_cases,
)
from trusted_router.async_settle_ticket import MAX_TTL_SECONDS
from trusted_router.storage_models import generation_id_for_authorization

__all__ = [
    "AUTH_ID", "Admission", "AdmissionCache", "AdmissionState", "AsyncV1Case",
    "AuthorizationRequirement", "CORPUS_FIXTURE", "CountLineError",
    "DrainHealthRecord", "EPOCH", "EXCLUDES_CACHE_ENDPOINT_ID", "EXPIRED_TICKET_NOW",
    "ExpectedAnswer", "HandlerFixture", "HandoffFixtureName",
    "INCLUDES_CACHE_ENDPOINT_ID", "INHERIT_ADMISSION", "INT64_MAX", "INT64_OVER",
    "INVOCATION_NONCE", "JOURNAL_REGION", "KEY_ID", "MAX_EVALUATED_CHARGE_MICRO",
    "MAX_TTL_SECONDS", "Mode", "ModelName", "NOW", "OTHER_KEY_SEED_HEX",
    "REPLAY_STATE_OUTCOMES", "REPLAY_STORAGE_FAULTS", "REQUIRED_INT_MAX_STR_DIGITS",
    "RESERVATION_ID", "RefusedCase", "ReplayStateOutcome", "ReplayStorageFault",
    "Runtime", "STALE_EPOCH", "TicketSigner", "WORKSPACE_ID", "baseline_case",
    "build_case", "build_counted_case", "case_for", "cause_label",
    "check_refused_case", "default_endpoints", "determine_expected_answer",
    "diagnose_gaps", "gaps", "generate_cases", "generate_refused_cases",
    "generation_id_for_authorization", "is_int_max_str_digits_error",
    "make_endpoint", "make_memory_handoff", "make_signer",
    "require_default_int_max_str_digits", "sign_ticket", "signature_of",
    "ticket_is_live", "verify_accepted_case",
]
