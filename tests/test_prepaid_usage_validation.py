"""The rules a prepaid generation must meet before any backend stores it.

``validate_prepaid_generation`` is the one function every backend calls first,
so these tests need no store: they pin each rule's boundary, the text of each
refusal and the order the rules are checked in. Which backends call it, and
that a refusal leaves nothing behind, is pinned in tests/conformance.
"""
from __future__ import annotations

import collections
import dataclasses
import datetime as dt
import itertools
import math
import string
from types import MappingProxyType, SimpleNamespace
from typing import Any

import pytest

from trusted_router.prepaid_usage import validate_prepaid_generation
from trusted_router.storage_gcp_generation_records import generation_insert_statement
from trusted_router.storage_models import Generation, iso_now
from trusted_router.types import UsageType

INT64_MAX = 2**63 - 1

NEEDS_ID = "prepaid_generation_needs_id_and_workspace"
KEY_HASH = "prepaid_generation_key_hash_must_be_text"
TOO_LONG = "prepaid_generation_field_too_long"
ID_CHARACTERS = "prepaid_generation_id_characters_not_allowed"
NESTED = "prepaid_generation_nested_values_not_allowed"
TEXT = "prepaid_generation_text_not_storable"
COST = "prepaid_generation_cost_out_of_range"
COUNTS = "prepaid_generation_counts_out_of_range"
CREDITS = "prepaid_generation_must_be_credits"
MARKUP = "prepaid_generation_must_carry_no_markup"
CREATED_AT = "prepaid_generation_created_at_invalid"
#: The order the rules are checked in.
ORDER = (
    NEEDS_ID, KEY_HASH, TOO_LONG, ID_CHARACTERS, NESTED, TEXT, COST, COUNTS, CREDITS, MARKUP,
    CREATED_AT,
)

NUL = chr(0)
#: Not text: the first and the last surrogate, and a pair of them.
NOT_UTF8 = (chr(0xD800), chr(0xDFFF), chr(0xD83D) + chr(0xDE00))
#: The fields held to the id character rule, and what an id may hold.
ID_FIELDS = ("id", "workspace_id")
ID_ALLOWED = frozenset(string.ascii_letters + string.digits + "._:-")
#: The fields the nested-value rule is about.
NESTED_FIELDS = ("tool_calls", "app_categories", "tags")

#: One change per rule that breaks that rule and no other.
BREAKS: dict[str, dict[str, Any]] = {
    NEEDS_ID: {"id": ""},
    KEY_HASH: {"key_hash": None},
    TOO_LONG: {"key_hash": "k" * 129},
    ID_CHARACTERS: {"workspace_id": "ws#1"},
    NESTED: {"tool_calls": []},
    TEXT: {"app": "a" + NUL + "b"},
    COST: {"total_cost_microdollars": -1},
    COUNTS: {"tokens_prompt": -1},
    CREDITS: {"usage_type": UsageType.BYOK},
    MARKUP: {"app_markup_microdollars": 1},
    CREATED_AT: {"created_at": "2026-12-01T10:11:12+00:00"},
}


def _generation(**changes: Any) -> Generation:
    generation = Generation(
        id="gen-prepaid-1",
        request_id="req-prepaid-1",
        workspace_id="ws-prepaid-1",
        key_hash="kh-prepaid-1",
        model="openai/gpt-5.4-nano",
        provider_name="Pool",
        provider="pool",
        app="tests",
        tokens_prompt=1200,
        tokens_completion=340,
        total_cost_microdollars=4321,
        usage_type=UsageType.CREDITS,
        speed_tokens_per_second=0.0,
        finish_reason="stop",
        status="success",
        streamed=False,
        usage_estimated=False,
        created_at="2026-12-01T10:11:12Z",
    )
    # Set after construction: Generation coerces its usage type when built,
    # and a caller can change any field of the object it then passes in.
    for name, value in changes.items():
        setattr(generation, name, value)
    return generation


def _refusal(**changes: Any) -> str:
    with pytest.raises(ValueError) as caught:
        validate_prepaid_generation(_generation(**changes))
    return str(caught.value)


def test_a_complete_generation_is_accepted() -> None:
    assert validate_prepaid_generation(_generation()) is None


def test_every_rule_has_one_breaking_change_and_its_own_text() -> None:
    assert tuple(BREAKS) == ORDER
    for message, change in BREAKS.items():
        assert _refusal(**change) == message


@pytest.mark.parametrize(("earlier", "later"), list(itertools.combinations(ORDER, 2)))
def test_the_earlier_rule_answers_when_two_are_broken(earlier: str, later: str) -> None:
    changes = {**BREAKS[later], **BREAKS[earlier]}
    assert _refusal(**changes) == earlier


@pytest.mark.parametrize("field", ["id", "workspace_id"])
@pytest.mark.parametrize("value", ["", None, 7, b"gen-1", ["gen-1"]])
def test_id_and_workspace_must_be_non_empty_text(field: str, value: Any) -> None:
    assert _refusal(**{field: value}) == NEEDS_ID


@pytest.mark.parametrize("value", [None, 7, b"kh", ["kh"]])
def test_key_hash_must_be_text(value: Any) -> None:
    assert _refusal(key_hash=value) == KEY_HASH


def test_key_hash_may_be_empty() -> None:
    assert validate_prepaid_generation(_generation(key_hash="")) is None


@pytest.mark.parametrize(
    ("field", "limit"), [("id", 128), ("workspace_id", 64), ("key_hash", 128)],
)
def test_each_length_limit_is_the_column_width(field: str, limit: int) -> None:
    assert validate_prepaid_generation(_generation(**{field: "x" * limit})) is None
    assert _refusal(**{field: "x" * (limit + 1)}) == TOO_LONG


def test_a_key_hash_that_is_not_text_answers_before_a_length_limit() -> None:
    assert _refusal(key_hash=None, id="g" * 129) == KEY_HASH


@pytest.mark.parametrize("field", ID_FIELDS)
@pytest.mark.parametrize("value", ["#", "a#b", "#a", "a#", "a#b#c"])
def test_neither_id_may_hold_the_index_separator(field: str, value: str) -> None:
    assert _refusal(**{field: value}) == ID_CHARACTERS


@pytest.mark.parametrize("field", ID_FIELDS)
def test_an_id_holds_ascii_letters_digits_and_four_marks_only(field: str) -> None:
    assert len(ID_ALLOWED) == 26 + 26 + 10 + 4
    for code in range(128):
        character = chr(code)
        placed = (character, character + "ab", "a" + character + "b", "ab" + character)
        for value in placed:
            if character in ID_ALLOWED:
                assert validate_prepaid_generation(_generation(**{field: value})) is None, code
            else:
                assert _refusal(**{field: value}) == ID_CHARACTERS, (code, value)


@pytest.mark.parametrize("field", ID_FIELDS)
@pytest.mark.parametrize(
    "character",
    [
        chr(0x80), chr(0xE9), chr(0x661), chr(0x430), chr(0xFF21), chr(0x212A), chr(0x1F600),
        chr(0xD800),
    ],
    ids=[
        "first-after-ascii", "accented-letter", "arabic-indic-digit", "cyrillic-a",
        "fullwidth-a", "kelvin-sign", "outside-the-basic-plane", "surrogate",
    ],
)
def test_an_id_holds_no_character_outside_ascii(field: str, character: str) -> None:
    for value in (character, character + "ab", "a" + character + "b", "ab" + character):
        assert _refusal(**{field: value}) == ID_CHARACTERS


def test_the_ids_other_writers_make_are_accepted() -> None:
    generation = _generation(
        id="gen-0123456789abcdef0123456789abcdef",
        workspace_id="6f1e2d3c-4b5a-4978-8a6b-5c4d3e2f1a0b",
    )
    assert validate_prepaid_generation(generation) is None
    pool_fill = _generation(id="pool-" + "b" * 32 + "-" + "c" * 32, workspace_id="A.b_c:d-9")
    assert validate_prepaid_generation(pool_fill) is None


def test_the_character_rule_is_for_the_two_ids_only() -> None:
    generation = _generation(
        key_hash="kh#1 /+=", app="a#b c", model="m#1 (x)", request_id="req#1 2",
    )
    assert validate_prepaid_generation(generation) is None


@pytest.mark.parametrize("field", [field.name for field in dataclasses.fields(Generation)])
@pytest.mark.parametrize(
    "bad", [NUL, *NOT_UTF8], ids=["nul", "first-surrogate", "last-surrogate", "surrogate-pair"],
)
def test_text_no_store_can_hold_is_refused_in_any_field(field: str, bad: str) -> None:
    # In the two ids the character rule, which is checked first, answers;
    # and text is not what the three nested fields may hold at all.
    expected = ID_CHARACTERS if field in ID_FIELDS else NESTED if field in NESTED_FIELDS else TEXT
    assert _refusal(**{field: "a" + bad + "b"}) == expected


@pytest.mark.parametrize(
    "change",
    [
        {"tags": {"k": "v" + NUL}},
        {"tags": {"k" + NUL: "v"}},
        {"tags": {"k": "v", "last": NOT_UTF8[1]}},
        {"tags": {"k": "v", NOT_UTF8[2]: "last"}},
        {"app_categories": ["ok", NOT_UTF8[0]]},
        {"app_categories": [NUL, "ok"]},
    ],
    ids=[
        "map-value", "map-key", "last-map-value", "last-map-key", "last-list-item",
        "first-list-item",
    ],
)
def test_text_in_the_list_and_the_mapping_is_held_to_the_same_rule(
    change: dict[str, Any],
) -> None:
    assert _refusal(**change) == TEXT


def test_any_other_text_is_accepted() -> None:
    # an accent, a character outside the basic plane, controls other than
    # NUL, the last code point of the basic plane, and "#" outside the two ids
    text = "caf" + chr(0xE9) + " " + chr(0x1F600) + " # " + chr(0x1) + chr(0x7F) + chr(0xFFFF)
    generation = _generation(
        app=text, provider_name=text, model=text, key_hash="kh#" + chr(0xE9),
        tags={text: text}, app_categories=[text],
    )
    assert validate_prepaid_generation(generation) is None


@pytest.mark.parametrize(
    "value",
    [[], [{}], [{"function": {"name": "f", "arguments": "{}"}}], (), {}, "calls", 0, False],
)
def test_a_record_with_tool_calls_is_refused(value: Any) -> None:
    # even an empty list: Spanner's generation records would read it back as None
    assert _refusal(tool_calls=value) == NESTED


@pytest.mark.parametrize("value", [[], ["a"], ["a", "b", ""]])
def test_a_list_of_text_is_accepted_as_app_categories(value: Any) -> None:
    assert validate_prepaid_generation(_generation(app_categories=value)) is None


def _holds_itself() -> list[Any]:
    value: list[Any] = ["a"]
    value.append(value)
    return value


@pytest.mark.parametrize(
    "value",
    [
        None, ("a",), "a", {"a"}, {"a": "b"}, ["a", 1], [1, "a"], [None], [["a"]], [b"a"],
        [("a",)], [{"a": "b"}], _holds_itself(),
    ],
    ids=[
        "none", "tuple", "text", "set", "mapping", "last-item-a-number", "first-item-a-number",
        "item-none", "item-a-list", "item-bytes", "item-a-tuple", "item-a-mapping",
        "holds-itself",
    ],
)
def test_app_categories_that_are_not_a_list_of_text_are_refused(value: Any) -> None:
    assert _refusal(app_categories=value) == NESTED


@pytest.mark.parametrize(
    "value", [{}, {"k": "v"}, {"": ""}, {"k": "v", "other": "w"}],
)
def test_a_dict_of_text_to_text_is_accepted_as_tags(value: Any) -> None:
    assert validate_prepaid_generation(_generation(tags=value)) is None


@pytest.mark.parametrize(
    "value",
    [
        None, [("k", "v")], (("k", "v"),), "k=v", {"k": 1}, {1: "v"}, {"k": None}, {None: "v"},
        {"k": ["v"]}, {"k": {"n": "v"}}, {b"k": "v"}, {"k": b"v"}, {"k": "v", "last": 1},
        {"k": "v", 2: "last"}, collections.UserDict({"k": "v"}), MappingProxyType({"k": "v"}),
        collections.OrderedDict(k="v"), collections.Counter({"k": "v"}),
        collections.defaultdict(str, {"k": "v"}), collections.OrderedDict(),
    ],
    ids=[
        "none", "list-of-pairs", "tuple-of-pairs", "text", "value-a-number", "key-a-number",
        "value-none", "key-none", "value-a-list", "value-a-mapping", "key-bytes", "value-bytes",
        "last-value-a-number", "last-key-a-number", "a-mapping-that-is-not-a-dict",
        "a-read-only-view", "an-ordered-dict", "a-counter", "a-default-dict",
        "an-empty-ordered-dict",
    ],
)
def test_tags_that_are_not_a_dict_of_text_to_text_are_refused(value: Any) -> None:
    assert _refusal(tags=value) == NESTED


class _ListSubclass(list):  # type: ignore[type-arg]
    pass


@pytest.mark.parametrize("value", [_ListSubclass(), _ListSubclass(["a"])])
def test_a_subclass_of_list_is_refused_as_app_categories(value: Any) -> None:
    assert _refusal(app_categories=value) == NESTED


def test_a_dict_subclass_would_not_survive_the_writer_of_the_stores() -> None:
    # Why a subclass is refused: the stores write a record through
    # dataclasses.asdict, which rebuilds a subclass through its own
    # constructor. A Counter comes back counting pairs, not holding tags.
    counter = collections.Counter({"team": "demo"})
    generation = _generation()
    generation.tags = counter
    assert dataclasses.asdict(generation)["tags"] != {"team": "demo"}
    assert _refusal(tags=counter) == NESTED


def test_text_hidden_in_a_mapping_that_is_not_a_dict_is_refused() -> None:
    # no store is asked: the mapping itself is refused before its text is read
    assert _refusal(tags=collections.UserDict({"k": "v" + NUL})) == NESTED
    hidden = [{"function": collections.UserDict({"name": "f" + NUL})}]
    assert _refusal(tool_calls=hidden) == NESTED


@pytest.mark.parametrize("value", [0, 1, INT64_MAX])
def test_cost_in_range_is_accepted(value: int) -> None:
    assert validate_prepaid_generation(_generation(total_cost_microdollars=value)) is None


@pytest.mark.parametrize("value", [-1, INT64_MAX + 1, True, False, 1.0, "1", None])
def test_cost_out_of_range_is_refused(value: Any) -> None:
    assert _refusal(total_cost_microdollars=value) == COST


COUNT_FIELDS = ("tokens_prompt", "tokens_completion", "cached_input_tokens", "reasoning_tokens")
DURATION_FIELDS = ("elapsed_milliseconds", "first_token_milliseconds", "ttfb_milliseconds")
#: Whole numbers that travel only in the stored record; they may be unknown.
RECORD_ONLY_FIELDS = ("operator_cost_microdollars", "video_duration_seconds")
#: Client-telemetry numbers and the largest value their analytics column holds.
CLIENT_LIMITS = {
    "client_timeout_ms": 2**32 - 1,
    "client_attempt": 2**8 - 1,
    "client_prev_elapsed_ms": 2**32 - 1,
    "client_since_first_ms": 2**32 - 1,
}


@pytest.mark.parametrize("field", COUNT_FIELDS + DURATION_FIELDS + RECORD_ONLY_FIELDS)
@pytest.mark.parametrize("value", [0, 1, INT64_MAX])
def test_counts_and_durations_in_range_are_accepted(field: str, value: int) -> None:
    assert validate_prepaid_generation(_generation(**{field: value})) is None


@pytest.mark.parametrize("field", COUNT_FIELDS + DURATION_FIELDS + RECORD_ONLY_FIELDS)
@pytest.mark.parametrize("value", [-1, INT64_MAX + 1, True, False, 1.0, "1"])
def test_counts_and_durations_out_of_range_are_refused(field: str, value: Any) -> None:
    assert _refusal(**{field: value}) == COUNTS


@pytest.mark.parametrize("field", COUNT_FIELDS)
def test_a_token_count_is_required(field: str) -> None:
    assert _refusal(**{field: None}) == COUNTS


@pytest.mark.parametrize("field", DURATION_FIELDS + tuple(CLIENT_LIMITS) + RECORD_ONLY_FIELDS)
def test_a_duration_or_client_number_may_be_unknown(field: str) -> None:
    assert validate_prepaid_generation(_generation(**{field: None})) is None


def _fields_declared(kind: str) -> list[str]:
    return [field.name for field in dataclasses.fields(Generation) if kind in str(field.type)]


def test_the_number_fields_of_the_record_are_the_ones_the_rules_name() -> None:
    # A new number field needs a rule before a prepaid record may carry it:
    # this fails until the field is named here and, by the next test, bounded.
    assert sorted(_fields_declared("int")) == sorted(
        COUNT_FIELDS + DURATION_FIELDS + RECORD_ONLY_FIELDS + tuple(CLIENT_LIMITS) + (
            "total_cost_microdollars", "app_markup_microdollars",
            "custom_model_markup_microdollars", "rampart_byok_reference_microdollars",
        )
    )
    assert _fields_declared("float") == ["speed_tokens_per_second"]


@pytest.mark.parametrize("field", _fields_declared("int"))
def test_every_whole_number_field_of_the_record_is_bounded(field: str) -> None:
    # The stores write the record as JSON, whose writer refuses a number of
    # several thousand digits that the in-memory store would keep.
    for value in (INT64_MAX + 1, 10**5000, -(10**5000)):
        assert _refusal(**{field: value}) in (COST, COUNTS, MARKUP)


@pytest.mark.parametrize(("field", "limit"), sorted(CLIENT_LIMITS.items()))
def test_a_client_number_must_fit_its_analytics_column(field: str, limit: int) -> None:
    for accepted in (0, 1, limit):
        assert validate_prepaid_generation(_generation(**{field: accepted})) is None
    for refused in (-1, limit + 1, True, False, 1.0, "1"):
        assert _refusal(**{field: refused}) == COUNTS


@pytest.mark.parametrize("value", [0, 0.0, 3, 12.5, 1e300, 1.7976931348623157e308, INT64_MAX])
def test_a_finite_speed_of_at_least_zero_is_accepted(value: Any) -> None:
    assert validate_prepaid_generation(_generation(speed_tokens_per_second=value)) is None


@pytest.mark.parametrize(
    "value",
    [
        -0.5, -1, math.nan, math.inf, -math.inf, True, False, "1.0", None, INT64_MAX + 1,
        10**400, -(10**400), -5e-324,
    ],
)
def test_any_other_speed_is_refused(value: Any) -> None:
    assert _refusal(speed_tokens_per_second=value) == COUNTS


def test_negative_zero_is_not_a_speed() -> None:
    # The analytics store answers -0.0 back as 0, which the delivery
    # verification would read as a changed row. Zero itself is a speed.
    assert _refusal(speed_tokens_per_second=-0.0) == COUNTS
    assert _refusal(speed_tokens_per_second=float("-0")) == COUNTS
    assert validate_prepaid_generation(_generation(speed_tokens_per_second=0.0)) is None
    assert validate_prepaid_generation(_generation(speed_tokens_per_second=5e-324,
                                                   tokens_completion=0)) is None


def test_a_speed_too_small_for_the_derived_generation_time_is_refused() -> None:
    # Readers answer int(1000 * (tokens_completion / speed)) when no elapsed
    # time is given, and 2**63 - 1 is about 9.2234e18.
    in_range = _generation(tokens_completion=9223, speed_tokens_per_second=1e-12)
    assert validate_prepaid_generation(in_range) is None
    assert _refusal(tokens_completion=9224, speed_tokens_per_second=1e-12) == COUNTS
    # the smallest float above zero: the derived time is infinite
    assert _refusal(tokens_completion=1, speed_tokens_per_second=5e-324) == COUNTS
    # with no completion tokens there is no derived time to overflow
    no_tokens = _generation(tokens_completion=0, speed_tokens_per_second=5e-324)
    assert validate_prepaid_generation(no_tokens) is None
    # and an elapsed time that is given does not lift the rule
    assert _refusal(
        tokens_completion=1, speed_tokens_per_second=5e-324, elapsed_milliseconds=12,
    ) == COUNTS


@pytest.mark.parametrize(
    ("tokens", "speed"),
    [(9223, 1e-12), (0, 5e-324), (340, 0.0), (340, 0), (INT64_MAX, 1e300), (1, 3)],
)
def test_the_generation_time_derived_from_an_accepted_speed_is_in_range(
    tokens: int, speed: Any,
) -> None:
    generation = _generation(tokens_completion=tokens, speed_tokens_per_second=speed)
    validate_prepaid_generation(generation)
    assert 0 <= generation.to_openrouter_generation()["generation_time"] <= INT64_MAX


@pytest.mark.parametrize("value", [UsageType.BYOK, "Credits", "BYOK", None])
def test_only_the_credits_usage_type_is_accepted(value: Any) -> None:
    # The text "Credits" is refused too: a Generation holds the enum once
    # built, so anything else means the object was changed afterwards.
    assert _refusal(usage_type=value) == CREDITS


@pytest.mark.parametrize(
    "change",
    [
        {"app_markup_microdollars": 1},
        {"app_markup_microdollars": -1},
        {"app_markup_microdollars": False},
        {"app_markup_microdollars": 0.0},
        {"app_markup_microdollars": None},
        {"custom_model_markup_microdollars": 1},
        {"custom_model_markup_microdollars": -1},
        {"custom_model_markup_microdollars": False},
        {"custom_model_markup_microdollars": 0.0},
        {"custom_model_markup_microdollars": None},
        {"rampart_byok_reference_microdollars": 0},
        {"rampart_byok_reference_microdollars": 5},
    ],
)
def test_a_record_that_names_a_payout_is_refused(change: dict[str, Any]) -> None:
    assert _refusal(**change) == MARKUP


ACCEPTED_TIMES = [
    "2026-12-01T10:11:12Z",
    "2026-12-01T10:11:12.123Z",
    "2026-12-01T00:00:00Z",
    "2026-12-01T23:59:59.999Z",
    "2028-02-29T12:00:00Z",
    # the first and the last instant the analytics store's time column holds
    "1900-01-01T00:00:00Z",
    "1900-01-01T00:00:00.000Z",
    "2299-12-31T23:59:59Z",
    "2299-12-31T23:59:59.999Z",
]

REFUSED_TIMES = [
    "",
    "not a time",
    "2026-12-01",
    "2026-12-01T10:11:12",
    "2026-12-01T10:11:12+00:00",
    "2026-12-01T10:11:12-08:00",
    "2026-12-01 10:11:12Z",
    "2026-12-01t10:11:12Z",
    "2026-12-01T10:11:12z",
    "2026-12-01T10:11:12.1Z",
    "2026-12-01T10:11:12.12Z",
    "2026-12-01T10:11:12.1234Z",
    "2026-12-01T10:11:12.123456Z",
    "2026-12-01T10:11:12,123Z",
    "2026-12-01T10:11Z",
    "2026-12-1T10:11:12Z",
    "26-12-01T10:11:12Z",
    " 2026-12-01T10:11:12Z",
    "2026-12-01T10:11:12Z ",
    "2026-12-01T10:11:12Z\n",
    "2026-12-01T10:11:12ZZ",
    "2026-00-01T10:11:12Z",
    "2026-13-01T10:11:12Z",
    "2026-12-00T10:11:12Z",
    "2026-12-32T10:11:12Z",
    "2026-02-30T10:11:12Z",
    "2027-02-29T10:11:12Z",
    "2026-12-01T24:00:00Z",
    "2026-12-01T10:60:00Z",
    "2026-12-01T10:11:60Z",
    "0000-01-01T00:00:00Z",
    # real times in years the analytics store's time column does not hold
    "0001-01-01T00:00:00Z",
    "1899-12-31T23:59:59Z",
    "1899-12-31T23:59:59.999Z",
    "2300-01-01T00:00:00Z",
    "2300-01-01T00:00:00.000Z",
    "9999-12-31T23:59:59Z",
    # a digit that is not ASCII (ARABIC-INDIC DIGIT ONE) in the day
    "2026-12-0" + chr(0x661) + "T10:11:12Z",
]


@pytest.mark.parametrize("value", ACCEPTED_TIMES)
def test_a_utc_time_in_either_written_form_is_accepted(value: str) -> None:
    generation = _generation(created_at=value)
    assert validate_prepaid_generation(generation) is None
    # and the Spanner record writer, which parses the text for its
    # timestamp column, reads the same instant from every accepted form
    _sql, params, _types = generation_insert_statement(
        SimpleNamespace(STRING="STRING", TIMESTAMP="TIMESTAMP"), generation, terminal_at=None,
    )
    parsed = params["created_at"]
    assert parsed.utcoffset() == dt.timedelta(0)
    assert parsed.strftime("%Y-%m-%dT%H:%M:%S") == value[:19]
    assert parsed.microsecond == (int(value[20:23]) * 1000 if "." in value else 0)


@pytest.mark.parametrize("value", REFUSED_TIMES)
def test_any_other_time_text_is_refused(value: str) -> None:
    assert _refusal(created_at=value) == CREATED_AT


class _PrintsAsATime:
    """Not text, though it prints as an accepted time."""

    def __str__(self) -> str:
        return "2026-12-01T10:11:12Z"


@pytest.mark.parametrize(
    "value",
    [
        None, 1764583872, 1764583872.5, b"2026-12-01T10:11:12Z",
        dt.datetime(2026, 12, 1, tzinfo=dt.UTC), _PrintsAsATime(),
    ],
)
def test_a_time_that_is_not_text_is_refused(value: Any) -> None:
    assert _refusal(created_at=value) == CREATED_AT


def test_the_default_created_at_is_accepted() -> None:
    # What Generation fills in when the caller gives no time, and what
    # iso_now() returns: both must pass, or every default record is refused.
    assert validate_prepaid_generation(_generation(created_at=iso_now())) is None
    built = Generation(
        id="gen-default", request_id="req", workspace_id="ws", key_hash="kh", model="m",
        provider_name="Pool", app="tests", tokens_prompt=0, tokens_completion=0,
        total_cost_microdollars=0, usage_type=UsageType.CREDITS, speed_tokens_per_second=0.0,
        finish_reason="stop", status="success", streamed=False,
    )
    assert validate_prepaid_generation(built) is None


def test_validation_reads_and_changes_nothing_else() -> None:
    generation = _generation()
    before = dict(vars(generation))
    validate_prepaid_generation(generation)
    assert vars(generation) == before
