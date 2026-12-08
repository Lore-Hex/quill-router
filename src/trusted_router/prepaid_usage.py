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
#: The most text a record may hold in all (its text fields, its app
#: categories, the keys and values of its tags), in characters, and the most
#: app categories and the most tags. A store writes the record, and its
#: Activity row, as JSON: at most twelve ASCII characters for one character
#: of text. These limits keep either under half of the smallest cell a
#: store offers: the 1 MiB one column of Aurora DSQL holds (its documented
#: quota; no test here reaches that store), against the 2,621,440
#: characters of a Spanner string cell.
MAX_TEXT_CHARACTERS = 32_768
MAX_NESTED_ITEMS = 1_000
#: The largest speed, float or whole number. Up to here every whole number
#: is exactly a float, which is what the analytics column holds, and a
#: float is written with a decimal point, which the JSON type of PostgreSQL
#: keeps. From 1e16 on a float is written with an exponent and no decimal
#: point, and that type answers such a number back as a whole number: the
#: record read back would hold an ``int`` where the other stores hold a
#: ``float``.
_SPEED_LIMIT = 2**53

#: Every field of the record, by what it holds. A record with an attribute
#: that is not named here is refused, so a new field needs a rule before a
#: prepaid record can carry it (a test compares these with the dataclass).
_TEXT_FIELDS = frozenset({
    "id", "request_id", "workspace_id", "key_hash", "model", "provider_name", "app",
    "finish_reason", "status", "app_id", "created_at", "requested_model",
})
#: Text that may be unknown (``None``).
_OPTIONAL_TEXT_FIELDS = frozenset({
    "settled_from", "provider", "region", "user", "session_id", "http_referer",
    "gateway_request_id", "client_source", "client_sdk", "client_sdk_version", "client_lang",
    "client_runtime", "client_os", "client_arch", "client_prev_outcome",
    "client_prev_error_class", "client_prev_host", "custom_model_id", "route_type",
    "video_input_mode", "video_resolution", "video_aspect_ratio",
})
_FLAG_FIELDS = frozenset({"streamed", "usage_estimated", "synthetic"})
#: Flags that may be unknown (``None``).
_OPTIONAL_FLAG_FIELDS = frozenset({"client_stream", "client_failover_used", "video_generate_audio"})
#: Fields with a rule of their own: the whole numbers, the speed, the usage
#: type and the three that could nest.
_RULED_FIELDS = frozenset({
    "tokens_prompt", "tokens_completion", "cached_input_tokens", "reasoning_tokens",
    "total_cost_microdollars", "app_markup_microdollars", "custom_model_markup_microdollars",
    "rampart_byok_reference_microdollars", "elapsed_milliseconds", "first_token_milliseconds",
    "ttfb_milliseconds", "client_timeout_ms", "client_attempt", "client_prev_elapsed_ms",
    "client_since_first_ms", "operator_cost_microdollars", "video_duration_seconds",
    "speed_tokens_per_second", "usage_type", "tool_calls", "app_categories", "tags",
})
_FIELDS = (
    _TEXT_FIELDS | _OPTIONAL_TEXT_FIELDS | _FLAG_FIELDS | _OPTIONAL_FLAG_FIELDS | _RULED_FIELDS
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
    """A float or a whole number from zero to 2**53.

    ``True`` and ``False`` are not speeds. Negative zero is not a speed:
    the analytics store answers it back as zero, and the delivery
    verification would then see a row that changed. Nor is anything
    above 2**53 (infinity and not-a-number included): a larger whole
    number may not be exactly the float its analytics column holds, and
    a float of 1e16 or more is answered back by PostgreSQL as a whole
    number, see ``_SPEED_LIMIT``.
    """
    if type(value) is float:
        return math.copysign(1.0, value) > 0 and value <= _SPEED_LIMIT
    return _is_count(value, _SPEED_LIMIT)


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
    return type(value) is list and all(type(item) is str for item in value)


def _is_text_mapping(value: object) -> bool:
    """Exactly a ``dict``, with keys and values that are all text."""
    return type(value) is dict and all(
        type(key) is str and type(item) is str for key, item in value.items()
    )


def _holds_plain_values(generation: Generation) -> bool:
    """Whether every text field holds text and every flag a flag.

    Exactly ``str`` and exactly ``bool``, or ``None`` where the field may
    be unknown. The numbers, the usage type and the fields that could nest
    have rules of their own.
    """
    for name, value in vars(generation).items():
        if name in _TEXT_FIELDS:
            plain = type(value) is str
        elif name in _OPTIONAL_TEXT_FIELDS:
            plain = value is None or type(value) is str
        elif name in _FLAG_FIELDS:
            plain = type(value) is bool
        elif name in _OPTIONAL_FLAG_FIELDS:
            plain = value is None or type(value) is bool
        else:
            plain = True
        if not plain:
            return False
    return True


def _fits(generation: Generation) -> bool:
    """Whether the record is small enough for every store to write."""
    return (
        len(generation.app_categories) <= MAX_NESTED_ITEMS
        and len(generation.tags) <= MAX_NESTED_ITEMS
        and sum(len(text) for text in _texts(generation)) <= MAX_TEXT_CHARACTERS
    )


def _texts(generation: Generation) -> Iterator[str]:
    """Every text value the record holds: its text fields, the items of
    ``app_categories`` and the keys and values of ``tags``.

    Called once those two are known to be a list of text and a mapping of
    text to text, ``tool_calls`` to be ``None`` and every text field to
    hold text or nothing: nothing else nests, and only text itself is
    read. Text found in a field that should hold a number is read as
    well; the rule of that field refuses the record afterwards.
    """
    for value in vars(generation).values():
        if type(value) is str:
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
    them refuse the same inputs with the same ``ValueError`` text. What it
    accepts is a record of plain values that every store writes, and reads
    back, the same way; the end of this text walks the fields. Text below
    means exactly ``str``, a whole number exactly ``int`` and a flag exactly
    ``bool``: an instance of a subclass is refused, whatever it holds. The
    rules, in the order they are checked:

    ``prepaid_generation_must_be_a_plain_record``
        the object is not exactly a ``Generation``, or its attributes are
        not exactly the fields of one. A subclass, an added attribute or a
        missing one could carry what a copy or a JSON writer cannot take.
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
        usage record keeps no tool calls: they hold model output, Spanner's
        generation records drop them, and what they may nest is not
        something every store can take. The other two travel to typed
        analytics columns (an array of text, a map of text to text).
    ``prepaid_generation_value_type_not_allowed``
        a text field holds something other than text, or a flag something
        other than a flag (``None`` is accepted where the field may be
        unknown).
    ``prepaid_generation_record_too_large``
        more than 1,000 app categories, more than 1,000 tags, or more than
        32,768 characters of text in all (the text fields, the app
        categories, the keys and values of the tags).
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
        whole number from 0 to 2**63 - 1; the speed is neither a float nor
        a whole number from zero to 2**53 (negative zero is refused); or
        the speed is above zero and so small that
        the generation time readers derive from it,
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

    What an accepted record holds, and why every store takes all of it. The
    in-memory store keeps a deep copy. Spanner and PostgreSQL write
    ``dataclasses.asdict`` of the record as JSON, PostgreSQL into a ``jsonb``
    column, and read it back into a ``Generation``. The Activity row is a
    projection of the same fields, written as JSON, and travels to typed
    columns of the analytics store in a batch: a value a column or its parser
    refused would hold back the whole batch, for every tenant.

    - The record is exactly a ``Generation`` with exactly its fields, so a
      copy and ``asdict`` see the same values and nothing else.
    - Text (12 fields, and 22 that may be ``None``; the app categories; the
      keys and values of the tags) is exactly ``str``, with no NUL and no
      surrogate, and at most 32,768 characters in all. JSON writes any such
      text and reads it back unchanged; ``jsonb`` takes every character but
      NUL; the analytics text columns take any UTF-8. The size limit keeps
      the record, and its Activity row, under half of the smallest cell a
      store offers (see ``MAX_TEXT_CHARACTERS``). ``id``, ``workspace_id``
      and ``key_hash`` also fit their Spanner columns, and the two ids the
      character set above.
    - A whole number (17 fields) is exactly ``int``, never a flag, in the
      range of its rule, none beyond 2**63 - 1: JSON digits, ``jsonb`` and
      the integer columns of the analytics store hold each one exactly.
    - The speed is exactly ``float`` or exactly ``int``, from zero to
      2**53 and not negative zero. In that range Python writes a float
      with a decimal point (or with a negative exponent, which ``jsonb``
      writes out as one), so it is read back as the same float; a whole
      number is written in digits and read back as the same ``int``, and
      is exactly the float the analytics column holds for it.
    - A flag (3 fields, and 3 that may be ``None``) is exactly ``bool``.
    - ``usage_type`` is ``UsageType.CREDITS`` itself; ``tool_calls`` is
      ``None``; ``app_categories`` is exactly a ``list`` of at most 1,000
      texts and ``tags`` exactly a ``dict`` of at most 1,000 texts to texts.
      A store answers back the same tags, in an order of its own: a JSON
      object has none.
    - ``created_at`` is text in one of two exact forms, a real time, in a
      year the Spanner timestamp column and the analytics time column hold.
    """
    if type(generation) is not Generation or vars(generation).keys() != _FIELDS:
        raise ValueError("prepaid_generation_must_be_a_plain_record")
    if not (
        type(generation.id) is str
        and generation.id
        and type(generation.workspace_id) is str
        and generation.workspace_id
    ):
        raise ValueError("prepaid_generation_needs_id_and_workspace")
    if type(generation.key_hash) is not str:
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
    if not _holds_plain_values(generation):
        raise ValueError("prepaid_generation_value_type_not_allowed")
    if not _fits(generation):
        raise ValueError("prepaid_generation_record_too_large")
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
    form = _CREATED_AT_FORM.fullmatch(generation.created_at)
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
