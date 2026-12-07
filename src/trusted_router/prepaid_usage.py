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
from collections.abc import Iterator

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
#: The only characters ``id`` and ``workspace_id`` may hold: ASCII letters
#: and digits, and ``. _ : -``. Two readers need that. The delivery
#: verification of the Activity rows refuses a generation id with any other
#: character, and stops there for every record. And the legacy Spanner
#: workspace index key is workspace, day, time and id joined by ``#``: with
#: it in either id, two different generations could share one key there.
#: Both ids are held to the one set; every id the stores make fits it.
_ID_FORM = re.compile(r"[A-Za-z0-9._:-]+")
#: The years the time column of the analytics store holds.
_FIRST_YEAR = 1900
_LAST_YEAR = 2299

_INT64_MAX = 2**63 - 1
_UINT32_MAX = 2**32 - 1
_UINT8_MAX = 2**8 - 1
_NUL = chr(0)
_CREATED_AT_FORM = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.[0-9]{3})?Z"
)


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


def _is_known_count(value: object, limit: int) -> bool:
    """``None``, which says the number is not known, or a count up to ``limit``."""
    return value is None or _is_count(value, limit)


def _counts_fit(generation: Generation) -> bool:
    """Whether every count of the record is in range.

    A token count is a required whole number. A duration or a
    client-telemetry number may be unknown; the largest accepted value is
    2**63 - 1 for a duration (what every store and reader takes; its
    analytics column alone would hold more) and the range of its analytics
    column for a client-telemetry number. The operator's cost and the
    video duration travel only in the stored record; they may be unknown
    and are held to 2**63 - 1 as well, so that no whole number of the
    record is left without a bound: the stores write the record as JSON,
    whose writer refuses a number of several thousand digits that the
    in-memory store would keep. The fields are read by name: this module
    reads no attribute through a computed name.
    """
    return (
        _is_count(generation.tokens_prompt)
        and _is_count(generation.tokens_completion)
        and _is_count(generation.cached_input_tokens)
        and _is_count(generation.reasoning_tokens)
        and _is_known_count(generation.elapsed_milliseconds, _INT64_MAX)
        and _is_known_count(generation.first_token_milliseconds, _INT64_MAX)
        and _is_known_count(generation.ttfb_milliseconds, _INT64_MAX)
        and _is_known_count(generation.client_timeout_ms, _UINT32_MAX)
        and _is_known_count(generation.client_attempt, _UINT8_MAX)
        and _is_known_count(generation.client_prev_elapsed_ms, _UINT32_MAX)
        and _is_known_count(generation.client_since_first_ms, _UINT32_MAX)
        and _is_known_count(generation.operator_cost_microdollars, _INT64_MAX)
        and _is_known_count(generation.video_duration_seconds, _INT64_MAX)
    )


def _is_speed(value: object) -> bool:
    """A finite number of at least zero; ``True`` and ``False`` are not speeds.

    A speed written as a whole number must be a count: it travels digit by
    digit, and its analytics column is a float. Negative zero is not a
    speed: the analytics store answers it back as zero, and the delivery
    verification would then see a row that changed.
    """
    if type(value) is float:
        return math.isfinite(value) and math.copysign(1.0, value) > 0
    return _is_count(value)


def _derived_time_fits(tokens_completion: int, speed: float) -> bool:
    """Whether the generation time a reader derives from the speed is in range.

    With no elapsed time given, ``Generation.to_openrouter_generation``
    answers ``int(1000 * (tokens_completion / speed))`` for a speed above
    zero. A speed small enough takes that to infinity, which ``int``
    refuses, so the derived time is held to the 2**63 - 1 of a duration
    that is given.
    """
    return speed == 0 or 1000 * (tokens_completion / speed) <= _INT64_MAX


def _is_text_list(value: object) -> bool:
    """Exactly a ``list``, with items that are all text.

    A subclass of ``list`` is refused, and of ``dict`` below: the stores
    write a record through ``dataclasses.asdict``, which rebuilds a
    subclass through its own constructor, and that need not keep the
    contents (a ``collections.Counter`` comes back counting pairs).
    """
    return type(value) is list and all(isinstance(item, str) for item in value)


def _is_text_mapping(value: object) -> bool:
    """Exactly a ``dict``, with keys and values that are all text."""
    return type(value) is dict and all(
        isinstance(key, str) and isinstance(item, str) for key, item in value.items()
    )


def _texts(generation: Generation) -> Iterator[str]:
    """Every text value the record holds: its text fields, the items of
    ``app_categories`` and the keys and values of ``tags``.

    Called once those two are known to be a list of text and a mapping of
    text to text, and ``tool_calls`` to be ``None``: nothing else nests.
    """
    for value in vars(generation).values():
        if isinstance(value, str):
            yield value
    yield from generation.app_categories
    for key, item in generation.tags.items():
        yield key
        yield item


def _is_storable_text(value: str) -> bool:
    """Text every store and the analytics pipeline can hold.

    No NUL character (PostgreSQL JSON has none) and no surrogate code point
    (it is not UTF-8, and the analytics store's JSON parser refuses a lone
    one).
    """
    if _NUL in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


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
    ``prepaid_generation_id_characters_not_allowed``
        ``id`` or ``workspace_id`` holds a character other than an ASCII
        letter, an ASCII digit, ``.``, ``_``, ``:`` or ``-``. The delivery
        verification of the Activity rows refuses any other generation id
        and stops there for every record; and ``#`` joins the parts of the
        legacy Spanner workspace index key, so with it in either id two
        different generations could share one key there. Both ids are
        held to the one set; every id the stores make fits it.
    ``prepaid_generation_nested_values_not_allowed``
        ``tool_calls`` is not ``None``, ``app_categories`` is not a list of
        text, or ``tags`` is not a ``dict`` of text to text (exactly a
        ``list`` and a ``dict``: a subclass of either is refused, because
        the stores' writer rebuilds it through its own constructor). A
        usage record
        keeps no tool calls: they hold model output, Spanner's generation
        records drop them, and what they may nest is not something every
        store can take. The other two travel to typed analytics columns
        (an array of text, a map of text to text).
    ``prepaid_generation_text_not_storable``
        some text in the record (any text field, any item of
        ``app_categories``, any key or value of ``tags``) holds a NUL
        character or a surrogate code point. PostgreSQL JSON has no NUL; a
        surrogate is not UTF-8, and the analytics store's JSON parser
        refuses a lone one. (In ``id`` and ``workspace_id`` the character
        rule above answers first.)
    ``prepaid_generation_cost_out_of_range``
        ``total_cost_microdollars`` is not a whole number from 0 to 2**63 - 1.
    ``prepaid_generation_counts_out_of_range``
        a token count (prompt, completion, cached input, reasoning) is not
        such a number; a duration (elapsed, first token, first byte) is
        neither ``None`` nor such a number; a client-telemetry number
        (timeout, attempt, previous elapsed, since first) is neither
        ``None`` nor a whole number its analytics column holds; the
        operator's cost or the video duration is neither ``None`` nor a
        whole number from 0 to 2**63 - 1; the speed is
        not a finite number of at least zero (written as a whole number, at
        most 2**63 - 1; negative zero is refused); or the speed is above
        zero and so small that the
        generation time readers derive from it,
        ``1000 * tokens_completion / speed``, is more than 2**63 - 1.
    ``prepaid_generation_must_be_credits``
        ``usage_type`` is not ``UsageType.CREDITS``.
    ``prepaid_generation_must_carry_no_markup``
        an app or custom-model markup other than zero, or a BYOK reference
        amount: the call pays nobody, so the record must name no payout.
    ``prepaid_generation_created_at_invalid``
        ``created_at`` is not a real UTC time written ``YYYY-MM-DDTHH:MM:SSZ``
        or ``YYYY-MM-DDTHH:MM:SS.mmmZ`` (what ``iso_now()`` and the gateway
        write), or its year is not from 1900 to 2299, which is what the
        time column of the analytics store holds.

    The numeric, text and time rules exist because the Activity row travels
    to the analytics store in a batch: a value its column or its parser
    refuses would hold back the whole batch, for every tenant. They also
    keep one store from refusing what another accepts. Every other field
    travels as given and must hold a value of its declared type, as for any
    other store call. No rule bounds the size of a record beyond the three
    lengths above: one too large for a backend's row fails there, as an
    oversized record of any other writer does.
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
    if not (
        _ID_FORM.fullmatch(generation.id)
        and _ID_FORM.fullmatch(generation.workspace_id)
    ):
        raise ValueError("prepaid_generation_id_characters_not_allowed")
    if not (
        generation.tool_calls is None
        and _is_text_list(generation.app_categories)
        and _is_text_mapping(generation.tags)
    ):
        raise ValueError("prepaid_generation_nested_values_not_allowed")
    if not all(_is_storable_text(text) for text in _texts(generation)):
        raise ValueError("prepaid_generation_text_not_storable")
    if not _is_count(generation.total_cost_microdollars):
        raise ValueError("prepaid_generation_cost_out_of_range")
    speed = generation.speed_tokens_per_second
    if not (
        _counts_fit(generation)
        and _is_speed(speed)
        and _derived_time_fits(generation.tokens_completion, speed)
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
    if not _FIRST_YEAR <= year <= _LAST_YEAR:
        raise ValueError("prepaid_generation_created_at_invalid")
    try:
        # Built from the parts, not parsed: what a parser accepts (hour 24,
        # for one) differs between interpreter versions.
        dt.datetime(year, month, day, hour, minute, second, tzinfo=dt.UTC)
    except ValueError as exc:
        raise ValueError("prepaid_generation_created_at_invalid") from exc
