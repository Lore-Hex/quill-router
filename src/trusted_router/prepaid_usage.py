"""Prepaid usage: the label of a Pool fill and what a record must look like.

``Store.record_prepaid_generation`` records usage that was paid for earlier
(one generation record and its Activity row, no money moved). Every backend
calls ``validate_prepaid_generation`` first, so all of them refuse the same
inputs with the same text. The constants and ``pool_provider_name`` are the
one place that says how a fill of the Pool (the auction for spare capacity)
is labelled; the store method's docstring states the whole field contract.
"""

from __future__ import annotations

import datetime as dt
import math
import re

from trusted_router.storage_models import Generation
from trusted_router.types import UsageType

#: ``Generation.provider`` of a Pool fill: the marker an analytics query
#: filters on. Never a key of the provider registry, and no buyer-visible
#: shape shows it (they show ``provider_name``).
POOL_PROVIDER = "pool"
#: ``Generation.provider_name`` of a Pool fill whose seller stays hidden.
POOL_PROVIDER_NAME = "Pool"

#: Widths of the Spanner columns that hold these fields. Every backend
#: enforces them, so no backend stores what another refuses.
MAX_GENERATION_ID_LEN = 128
MAX_WORKSPACE_ID_LEN = 64
MAX_KEY_HASH_LEN = 128

_INT64_MAX = 2**63 - 1
_UINT32_MAX = 2**32 - 1
_UINT8_MAX = 2**8 - 1
_CREATED_AT_FORM = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.[0-9]{3})?Z"
)
#: Token counts: required whole numbers.
_COUNT_FIELDS = ("tokens_prompt", "tokens_completion", "cached_input_tokens", "reasoning_tokens")
#: Whole numbers that may be unknown (``None``), each with the largest value
#: its analytics column holds.
_OPTIONAL_COUNT_LIMITS = {
    "elapsed_milliseconds": _INT64_MAX,
    "first_token_milliseconds": _INT64_MAX,
    "ttfb_milliseconds": _INT64_MAX,
    "client_timeout_ms": _UINT32_MAX,
    "client_attempt": _UINT8_MAX,
    "client_prev_elapsed_ms": _UINT32_MAX,
    "client_since_first_ms": _UINT32_MAX,
}


def pool_provider_name(revealed_name: str | None = None) -> str:
    """The provider name a buyer sees on a Pool fill.

    ``"Pool"`` while the seller stays hidden, which is the default;
    ``"<name> via Pool"`` once the seller has chosen to be named.
    """
    name = (revealed_name or "").strip()
    if not name:
        return POOL_PROVIDER_NAME
    return f"{name} via {POOL_PROVIDER_NAME}"


def _is_count(value: object, limit: int = _INT64_MAX) -> bool:
    """A whole number from 0 to ``limit``; ``True`` and ``False`` are not counts."""
    return type(value) is int and 0 <= value <= limit


def validate_prepaid_generation(generation: Generation) -> None:
    """Refuse a generation ``record_prepaid_generation`` must not store.

    Every backend calls this before it reads or writes anything, so all of
    them refuse the same inputs with the same ``ValueError`` text. The rules,
    in the order they are checked:

    ``prepaid_generation_needs_id_and_workspace``
        ``id`` or ``workspace_id`` is not non-empty text.
    ``prepaid_generation_key_hash_must_be_text``
        ``key_hash`` is not text (it may be empty).
    ``prepaid_generation_field_too_long``
        ``id`` longer than 128 characters, ``workspace_id`` longer than 64 or
        ``key_hash`` longer than 128.
    ``prepaid_generation_cost_out_of_range``
        ``total_cost_microdollars`` is not a whole number from 0 to 2**63 - 1.
    ``prepaid_generation_counts_out_of_range``
        a token count (prompt, completion, cached input, reasoning) is not
        such a number; a duration (elapsed, first token, first byte) or a
        client-telemetry number (timeout, attempt, previous elapsed, since
        first) is neither ``None`` nor a whole number its analytics column
        holds; or the speed is not a finite number of at least zero.
    ``prepaid_generation_must_be_credits``
        ``usage_type`` is not ``UsageType.CREDITS``.
    ``prepaid_generation_must_carry_no_markup``
        an app or custom-model markup other than zero, or a BYOK reference
        amount: the call pays nobody, so the record must name no payout.
    ``prepaid_generation_created_at_invalid``
        ``created_at`` is not a real UTC time written ``YYYY-MM-DDTHH:MM:SSZ``
        or ``YYYY-MM-DDTHH:MM:SS.mmmZ`` (what ``iso_now()`` and the gateway
        write).

    The numeric and time rules exist because the Activity row travels to the
    analytics store in a batch: a value its column refuses would hold back
    the whole batch, for every tenant. Every other field travels as given and
    must hold a value of its declared type, as for any other store call.
    """
    if not (
        isinstance(generation.id, str)
        and generation.id
        and isinstance(generation.workspace_id, str)
        and generation.workspace_id
    ):
        raise ValueError("prepaid_generation_needs_id_and_workspace")
    if not isinstance(generation.key_hash, str):
        raise ValueError("prepaid_generation_key_hash_must_be_text")
    if (
        len(generation.id) > MAX_GENERATION_ID_LEN
        or len(generation.workspace_id) > MAX_WORKSPACE_ID_LEN
        or len(generation.key_hash) > MAX_KEY_HASH_LEN
    ):
        raise ValueError("prepaid_generation_field_too_long")
    if not _is_count(generation.total_cost_microdollars):
        raise ValueError("prepaid_generation_cost_out_of_range")
    speed = generation.speed_tokens_per_second
    if not (
        all(_is_count(getattr(generation, name)) for name in _COUNT_FIELDS)
        and all(
            getattr(generation, name) is None or _is_count(getattr(generation, name), limit)
            for name, limit in _OPTIONAL_COUNT_LIMITS.items()
        )
        and type(speed) in (int, float)
        and math.isfinite(speed)
        and speed >= 0
    ):
        raise ValueError("prepaid_generation_counts_out_of_range")
    if generation.usage_type is not UsageType.CREDITS:
        raise ValueError("prepaid_generation_must_be_credits")
    if not (
        type(generation.app_markup_microdollars) is int
        and generation.app_markup_microdollars == 0
        and type(generation.custom_model_markup_microdollars) is int
        and generation.custom_model_markup_microdollars == 0
        and generation.rampart_byok_reference_microdollars is None
    ):
        raise ValueError("prepaid_generation_must_carry_no_markup")
    created_at = generation.created_at
    form = _CREATED_AT_FORM.fullmatch(created_at) if isinstance(created_at, str) else None
    if form is None:
        raise ValueError("prepaid_generation_created_at_invalid")
    year, month, day, hour, minute, second = (int(part) for part in form.groups())
    try:
        # Built from the parts, not parsed: what a parser accepts (hour 24,
        # for one) differs between interpreter versions.
        dt.datetime(year, month, day, hour, minute, second, tzinfo=dt.UTC)
    except ValueError as exc:
        raise ValueError("prepaid_generation_created_at_invalid") from exc
