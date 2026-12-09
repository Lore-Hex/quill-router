"""The rules a prepaid generation must meet before any backend stores it.

``checked_prepaid_generation`` is the one function every backend calls first,
so these tests need no store: they pin each rule's boundary, the text of each
refusal, the order the rules are checked in, and the fresh record returned.
Which backends call it, and that a refusal leaves nothing behind, is pinned
in tests/conformance.
"""
from __future__ import annotations

import collections
import copy
import dataclasses
import datetime as dt
import decimal
import itertools
import json
import math
import string
from types import MappingProxyType, SimpleNamespace
from typing import Any

import pytest

from tests.prepaid_records import (
    CLIENT_LIMITS,
    INT64_MAX,
    LARGEST_SPEED,
    MAX_NESTED_ITEMS,
    MAX_TEXT_CHARACTERS,
    SPEEDS,
    WIDE,
    assert_same_record,
    narrowest_prepaid_generation,
    text_held,
    widest_prepaid_generation,
    with_a_tag_key_that_acts_as_another,
    with_changed_copy_dict,
    with_hidden_bad_model,
    with_renamed_model_key,
    with_tags_that_raise_when_copied,
    with_unreadable_model,
)
from trusted_router import prepaid_usage
from trusted_router.prepaid_usage import checked_prepaid_generation
from trusted_router.storage_codec import json_body
from trusted_router.storage_gcp_generation_records import (
    generation_insert_statement,
    generation_record_body,
)
from trusted_router.storage_models import Generation, iso_now
from trusted_router.storage_operational_analytics import activity_payload
from trusted_router.types import UsageType

PLAIN_RECORD = "prepaid_generation_must_be_a_plain_record"
NEEDS_ID = "prepaid_generation_needs_id_and_workspace"
KEY_HASH = "prepaid_generation_key_hash_must_be_text"
TOO_LONG = "prepaid_generation_field_too_long"
ID_CHARACTERS = "prepaid_generation_id_characters_not_allowed"
NESTED = "prepaid_generation_nested_values_not_allowed"
VALUE_TYPE = "prepaid_generation_value_type_not_allowed"
TOO_LARGE = "prepaid_generation_record_too_large"
TEXT = "prepaid_generation_text_not_storable"
COST = "prepaid_generation_cost_out_of_range"
COUNTS = "prepaid_generation_counts_out_of_range"
CREDITS = "prepaid_generation_must_be_credits"
MARKUP = "prepaid_generation_must_carry_no_markup"
CREATED_AT = "prepaid_generation_created_at_invalid"
#: The order the rules are checked in.
ORDER = (
    PLAIN_RECORD, NEEDS_ID, KEY_HASH, TOO_LONG, ID_CHARACTERS, NESTED, VALUE_TYPE, TOO_LARGE,
    TEXT, COST, COUNTS, CREDITS, MARKUP, CREATED_AT,
)

NUL = chr(0)
#: Not text: the first and the last surrogate, and a pair of them.
NOT_UTF8 = (chr(0xD800), chr(0xDFFF), chr(0xD83D) + chr(0xDE00))
#: The fields held to the id character rule, and what an id may hold.
ID_FIELDS = ("id", "workspace_id")
ID_ALLOWED = frozenset(string.ascii_letters + string.digits + "._:-")
#: The fields the nested-value rule is about.
NESTED_FIELDS = ("tool_calls", "app_categories", "tags")


def _declared(*kinds: str) -> tuple[str, ...]:
    """The fields of the record whose declared type is one of ``kinds``."""
    return tuple(
        field.name for field in dataclasses.fields(Generation) if str(field.type) in kinds
    )


#: The fields of the record by what they are declared to hold, read from
#: the dataclass, not from the code under test.
ALL_FIELDS = tuple(field.name for field in dataclasses.fields(Generation))
TEXT_FIELDS = _declared("str")
OPTIONAL_TEXT_FIELDS = _declared("str | None")
FLAG_FIELDS = _declared("bool")
OPTIONAL_FLAG_FIELDS = _declared("bool | None")


class _Text(str):
    """Text by inheritance only."""


class _Whole(int):
    """A whole number by inheritance only."""


class _Fraction(float):
    """A float by inheritance only."""


class _List(list):  # type: ignore[type-arg]
    """A list by inheritance only."""


class _Mapping(dict):  # type: ignore[type-arg]
    """A dict by inheritance only."""

#: Sentinel instructing ``_generation`` to delete an attribute.
_DELETE = object()

#: One change per rule that breaks that rule and no other.
BREAKS: dict[str, dict[str, Any]] = {
    PLAIN_RECORD: {"request_id": _DELETE},
    NEEDS_ID: {"id": ""},
    KEY_HASH: {"key_hash": None},
    TOO_LONG: {"key_hash": "k" * 129},
    ID_CHARACTERS: {"workspace_id": "ws#1"},
    NESTED: {"tool_calls": []},
    VALUE_TYPE: {"streamed": 1},
    TOO_LARGE: {"model": "m" * (MAX_TEXT_CHARACTERS + 1)},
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
    # and a caller can change or delete any field of the object it passes in.
    for name, value in changes.items():
        if value is _DELETE:
            delattr(generation, name)
        else:
            setattr(generation, name, value)
    return generation


def _assert_accepted(given: Generation) -> Generation:
    fresh = checked_prepaid_generation(given)
    assert fresh is not given
    assert_same_record(fresh, given)
    return fresh


def _refusal(**changes: Any) -> str:
    with pytest.raises(ValueError) as caught:
        checked_prepaid_generation(_generation(**changes))
    return str(caught.value)


def test_a_complete_generation_is_accepted() -> None:
    _assert_accepted(_generation())


def test_every_rule_has_one_breaking_change_and_its_own_text() -> None:
    assert tuple(BREAKS) == ORDER
    for message, change in BREAKS.items():
        assert _refusal(**change) == message


@pytest.mark.parametrize(("earlier", "later"), list(itertools.combinations(ORDER, 2)))
def test_the_earlier_rule_answers_when_two_are_broken(earlier: str, later: str) -> None:
    changes = {**BREAKS[later], **BREAKS[earlier]}
    assert _refusal(**changes) == earlier


@pytest.mark.parametrize("field", ["id", "workspace_id"])
@pytest.mark.parametrize("value", ["", None, 7, b"gen-1", ["gen-1"], _Text("gen-1")])
def test_id_and_workspace_must_be_non_empty_text(field: str, value: Any) -> None:
    assert _refusal(**{field: value}) == NEEDS_ID


@pytest.mark.parametrize("value", [None, 7, b"kh", ["kh"], _Text("kh")])
def test_key_hash_must_be_text(value: Any) -> None:
    assert _refusal(key_hash=value) == KEY_HASH


def test_key_hash_may_be_empty() -> None:
    _assert_accepted(_generation(key_hash=""))


@pytest.mark.parametrize(
    ("field", "limit"), [("id", 128), ("workspace_id", 64), ("key_hash", 128)],
)
def test_each_length_limit_is_the_column_width(field: str, limit: int) -> None:
    _assert_accepted(_generation(**{field: "x" * limit}))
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
                _assert_accepted(_generation(**{field: value}))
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
    _assert_accepted(generation)
    pool_fill = _generation(id="pool-" + "b" * 32 + "-" + "c" * 32, workspace_id="A.b_c:d-9")
    _assert_accepted(pool_fill)


def test_the_character_rule_is_for_the_two_ids_only() -> None:
    generation = _generation(
        key_hash="kh#1 /+=", app="a#b c", model="m#1 (x)", request_id="req#1 2",
    )
    _assert_accepted(generation)


@pytest.mark.parametrize("field", [field.name for field in dataclasses.fields(Generation)])
@pytest.mark.parametrize(
    "bad", [NUL, *NOT_UTF8], ids=["nul", "first-surrogate", "last-surrogate", "surrogate-pair"],
)
def test_text_no_store_can_hold_is_refused_in_any_field(field: str, bad: str) -> None:
    # In the two ids the character rule, which is checked first, answers;
    # and text is not what the three nested fields or a flag may hold at
    # all. In a number field the text is still read, and refused as text.
    if field in ID_FIELDS:
        expected = ID_CHARACTERS
    elif field in NESTED_FIELDS:
        expected = NESTED
    elif field in FLAG_FIELDS + OPTIONAL_FLAG_FIELDS:
        expected = VALUE_TYPE
    else:
        expected = TEXT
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
    _assert_accepted(generation)


@pytest.mark.parametrize(
    "value",
    [[], [{}], [{"function": {"name": "f", "arguments": "{}"}}], (), {}, "calls", 0, False],
)
def test_a_record_with_tool_calls_is_refused(value: Any) -> None:
    # even an empty list: Spanner's generation records would read it back as None
    assert _refusal(tool_calls=value) == NESTED


@pytest.mark.parametrize("value", [[], ["a"], ["a", "b", ""]])
def test_a_list_of_text_is_accepted_as_app_categories(value: Any) -> None:
    _assert_accepted(_generation(app_categories=value))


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
    _assert_accepted(_generation(tags=value))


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
    _assert_accepted(_generation(total_cost_microdollars=value))


@pytest.mark.parametrize("value", [-1, INT64_MAX + 1, True, False, 1.0, "1", None])
def test_cost_out_of_range_is_refused(value: Any) -> None:
    assert _refusal(total_cost_microdollars=value) == COST


COUNT_FIELDS = ("tokens_prompt", "tokens_completion", "cached_input_tokens", "reasoning_tokens")
DURATION_FIELDS = ("elapsed_milliseconds", "first_token_milliseconds", "ttfb_milliseconds")
#: Whole numbers that travel only in the stored record; they may be unknown.
RECORD_ONLY_FIELDS = ("operator_cost_microdollars", "video_duration_seconds")


@pytest.mark.parametrize("field", COUNT_FIELDS + DURATION_FIELDS + RECORD_ONLY_FIELDS)
@pytest.mark.parametrize("value", [0, 1, INT64_MAX])
def test_counts_and_durations_in_range_are_accepted(field: str, value: int) -> None:
    _assert_accepted(_generation(**{field: value}))


@pytest.mark.parametrize("field", COUNT_FIELDS + DURATION_FIELDS + RECORD_ONLY_FIELDS)
@pytest.mark.parametrize("value", [-1, INT64_MAX + 1, True, False, 1.0, "1"])
def test_counts_and_durations_out_of_range_are_refused(field: str, value: Any) -> None:
    assert _refusal(**{field: value}) == COUNTS


@pytest.mark.parametrize("field", COUNT_FIELDS)
def test_a_token_count_is_required(field: str) -> None:
    assert _refusal(**{field: None}) == COUNTS


@pytest.mark.parametrize("field", DURATION_FIELDS + tuple(CLIENT_LIMITS) + RECORD_ONLY_FIELDS)
def test_a_duration_or_client_number_may_be_unknown(field: str) -> None:
    _assert_accepted(_generation(**{field: None}))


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
        _assert_accepted(_generation(**{field: accepted}))
    for refused in (-1, limit + 1, True, False, 1.0, "1"):
        assert _refusal(**{field: refused}) == COUNTS


@pytest.mark.parametrize("value", SPEEDS)
def test_a_speed_every_store_answers_back_as_given_is_accepted(value: Any) -> None:
    generation = _generation(speed_tokens_per_second=value, tokens_completion=0)
    _assert_accepted(generation)


def test_a_speed_is_a_number_every_store_holds_exactly() -> None:
    # Why a speed stops at 2**53. Up to there every whole number is exactly
    # a float, the type of the analytics column. And a float below 1e16 is
    # written in digits with a decimal point, or with a negative exponent
    # that a JSON column writes out with one; from 1e16 on it is written
    # with a positive exponent (with or without a decimal point before
    # it), the number that stands for has no fractional digit, and a JSON
    # column answers it back as a whole number.
    assert LARGEST_SPEED == 9_007_199_254_740_992
    assert float(LARGEST_SPEED) == LARGEST_SPEED < 1e16
    assert float(LARGEST_SPEED + 1) != LARGEST_SPEED + 1
    assert json.dumps(float(LARGEST_SPEED)) == "9007199254740992.0"
    assert json.dumps(math.nextafter(1e16, 0.0)) == "9999999999999998.0"
    assert json.dumps(1e16) == "1e+16"
    assert json.dumps(1.5e16) == "1.5e+16"
    for value in SPEEDS:
        written = json.dumps(value)
        if type(value) is float:
            assert "e+" not in written and ("." in written or "e-" in written), value
            assert type(json.loads(written)) is float
        else:
            assert written.isdigit(), value
            assert float(value) == value
        assert json.loads(written) == value
    for accepted in (LARGEST_SPEED, float(LARGEST_SPEED)):
        _assert_accepted(_generation(speed_tokens_per_second=accepted))
    for refused in (
        LARGEST_SPEED + 1, LARGEST_SPEED + 2, math.nextafter(float(LARGEST_SPEED), math.inf),
        math.nextafter(1e16, 0.0), 1e16, 1e17, 1e300, INT64_MAX, 10**16,
    ):
        assert _refusal(speed_tokens_per_second=refused) == COUNTS


@pytest.mark.parametrize(
    "value",
    [
        -0.5, -1, math.nan, math.inf, -math.inf, True, False, "1.0", None, INT64_MAX + 1,
        10**400, -(10**400), -5e-324, 1e16, 1.7976931348623157e308, _Fraction(12.5),
        _Whole(3), decimal.Decimal("12.5"), complex(12.5, 0),
    ],
)
def test_any_other_speed_is_refused(value: Any) -> None:
    assert _refusal(speed_tokens_per_second=value) == COUNTS


def test_negative_zero_is_not_a_speed() -> None:
    # The analytics store answers -0.0 back as 0, which the delivery
    # verification would read as a changed row. Zero itself is a speed.
    assert _refusal(speed_tokens_per_second=-0.0) == COUNTS
    assert _refusal(speed_tokens_per_second=float("-0")) == COUNTS
    _assert_accepted(_generation(speed_tokens_per_second=0.0))
    _assert_accepted(_generation(speed_tokens_per_second=5e-324, tokens_completion=0))


def test_a_speed_too_small_for_the_derived_generation_time_is_refused() -> None:
    # Readers answer int(1000 * (tokens_completion / speed)) when no elapsed
    # time is given, and 2**63 - 1 is about 9.2234e18.
    in_range = _generation(tokens_completion=9223, speed_tokens_per_second=1e-12)
    _assert_accepted(in_range)
    assert _refusal(tokens_completion=9224, speed_tokens_per_second=1e-12) == COUNTS
    # the smallest float above zero: the derived time is infinite
    assert _refusal(tokens_completion=1, speed_tokens_per_second=5e-324) == COUNTS
    # with no completion tokens there is no derived time to overflow
    no_tokens = _generation(tokens_completion=0, speed_tokens_per_second=5e-324)
    _assert_accepted(no_tokens)
    # and an elapsed time that is given does not lift the rule
    assert _refusal(
        tokens_completion=1, speed_tokens_per_second=5e-324, elapsed_milliseconds=12,
    ) == COUNTS


@pytest.mark.parametrize(
    ("tokens", "speed"),
    [
        (9223, 1e-12), (0, 5e-324), (340, 0.0), (340, 0), (INT64_MAX, float(LARGEST_SPEED)),
        (INT64_MAX, LARGEST_SPEED), (1, 3),
    ],
)
def test_the_generation_time_derived_from_an_accepted_speed_is_in_range(
    tokens: int, speed: Any,
) -> None:
    generation = _generation(tokens_completion=tokens, speed_tokens_per_second=speed)
    fresh = _assert_accepted(generation)
    assert 0 <= fresh.to_openrouter_generation()["generation_time"] <= INT64_MAX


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
        {"app_markup_microdollars": _Whole(0)},
        {"custom_model_markup_microdollars": 1},
        {"custom_model_markup_microdollars": -1},
        {"custom_model_markup_microdollars": False},
        {"custom_model_markup_microdollars": 0.0},
        {"custom_model_markup_microdollars": None},
        {"custom_model_markup_microdollars": _Whole(0)},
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
    fresh = _assert_accepted(generation)
    # and the Spanner record writer, which parses the text for its
    # timestamp column, reads the same instant from every accepted form
    _sql, params, _types = generation_insert_statement(
        SimpleNamespace(STRING="STRING", TIMESTAMP="TIMESTAMP"), fresh, terminal_at=None,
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
        _Text("2026-12-01T10:11:12Z"),
    ],
)
def test_a_time_that_is_not_text_is_refused(value: Any) -> None:
    # the rule that a text field holds text answers before the time is read
    assert _refusal(created_at=value) == VALUE_TYPE


def test_the_default_created_at_is_accepted() -> None:
    # What Generation fills in when the caller gives no time, and what
    # iso_now() returns: both must pass, or every default record is refused.
    _assert_accepted(_generation(created_at=iso_now()))
    built = Generation(
        id="gen-default", request_id="req", workspace_id="ws", key_hash="kh", model="m",
        provider_name="Pool", app="tests", tokens_prompt=0, tokens_completion=0,
        total_cost_microdollars=0, usage_type=UsageType.CREDITS, speed_tokens_per_second=0.0,
        finish_reason="stop", status="success", streamed=False,
    )
    _assert_accepted(built)


def test_validation_reads_and_changes_nothing_else() -> None:
    generation = _generation()
    before = dict(vars(generation))
    _assert_accepted(generation)
    assert vars(generation) == before


# --------------------------------------------------------------------------
# A record holds plain values only, and every field is named by a rule
# --------------------------------------------------------------------------


def test_every_field_of_the_record_is_named_by_one_rule() -> None:
    # A new field needs a rule before a prepaid record may carry it: this
    # fails until the field is named in the code, under what it holds.
    assert prepaid_usage._TEXT_FIELDS == set(TEXT_FIELDS)
    assert prepaid_usage._OPTIONAL_TEXT_FIELDS == set(OPTIONAL_TEXT_FIELDS)
    assert prepaid_usage._FLAG_FIELDS == set(FLAG_FIELDS)
    assert prepaid_usage._OPTIONAL_FLAG_FIELDS == set(OPTIONAL_FLAG_FIELDS)
    by_kind = TEXT_FIELDS + OPTIONAL_TEXT_FIELDS + FLAG_FIELDS + OPTIONAL_FLAG_FIELDS
    ruled = set(ALL_FIELDS) - set(by_kind)
    assert prepaid_usage._RULED_FIELDS == ruled
    assert prepaid_usage._FIELDS == set(ALL_FIELDS)
    assert len(by_kind) + len(ruled) == len(ALL_FIELDS) == 62
    # and the fields with a rule of their own are the ones these tests name
    assert ruled == {
        *_fields_declared("int"), "speed_tokens_per_second", "usage_type", *NESTED_FIELDS,
    }


def _rule_of(field: str) -> str:
    """The rule that answers when ``field`` holds what no field may hold."""
    if field in ID_FIELDS:
        return NEEDS_ID
    if field == "key_hash":
        return KEY_HASH
    if field in NESTED_FIELDS:
        return NESTED
    if field in TEXT_FIELDS + OPTIONAL_TEXT_FIELDS + FLAG_FIELDS + OPTIONAL_FLAG_FIELDS:
        return VALUE_TYPE
    if field == "total_cost_microdollars":
        return COST
    if field == "usage_type":
        return CREDITS
    if field in (
        "app_markup_microdollars", "custom_model_markup_microdollars",
        "rampart_byok_reference_microdollars",
    ):
        return MARKUP
    return COUNTS


#: What no field of a record may hold, whatever it is declared to hold.
NOT_PLAIN: dict[str, Any] = {
    "an-object": object(),
    "a-subclass-of-text": _Text("text"),
    "a-subclass-of-int": _Whole(1),
    "a-subclass-of-float": _Fraction(1.5),
    "a-subclass-of-list": _List(["a"]),
    "a-subclass-of-dict": _Mapping({"k": "v"}),
    "bytes": b"bytes",
    "a-bytearray": bytearray(b"bytes"),
    "a-tuple": ("a",),
    "a-set": {"a"},
    "a-frozen-set": frozenset({"a"}),
    "a-range": range(3),
    "a-complex-number": complex(1, 2),
    "a-decimal": decimal.Decimal("1.5"),
}


@pytest.mark.parametrize("field", ALL_FIELDS)
@pytest.mark.parametrize("value", list(NOT_PLAIN.values()), ids=list(NOT_PLAIN))
def test_no_field_holds_a_value_that_is_not_plain(field: str, value: Any) -> None:
    assert _refusal(**{field: value}) == _rule_of(field)


@pytest.mark.parametrize("field", TEXT_FIELDS + OPTIONAL_TEXT_FIELDS)
def test_a_text_field_holds_text_only(field: str) -> None:
    for refused in (7, 1.5, True, False, b"text", ["text"], {"text": "text"}, _Text("text")):
        assert _refusal(**{field: refused}) == _rule_of(field)
    if field in OPTIONAL_TEXT_FIELDS:
        _assert_accepted(_generation(**{field: None}))
        _assert_accepted(_generation(**{field: ""}))
        _assert_accepted(_generation(**{field: "text"}))
    else:
        assert _refusal(**{field: None}) == _rule_of(field)


@pytest.mark.parametrize("field", FLAG_FIELDS + OPTIONAL_FLAG_FIELDS)
def test_a_flag_field_holds_a_flag_only(field: str) -> None:
    for refused in (0, 1, 0.0, 1.0, "", "true", "False", [], [True], _Whole(1)):
        assert _refusal(**{field: refused}) == VALUE_TYPE
    for accepted in (True, False):
        _assert_accepted(_generation(**{field: accepted}))
    if field in OPTIONAL_FLAG_FIELDS:
        _assert_accepted(_generation(**{field: None}))
    else:
        assert _refusal(**{field: None}) == VALUE_TYPE


def test_the_items_of_the_nested_fields_are_text_itself() -> None:
    assert _refusal(app_categories=["a", _Text("b")]) == NESTED
    assert _refusal(app_categories=[_Text("a")]) == NESTED
    assert _refusal(tags={"k": _Text("v")}) == NESTED
    assert _refusal(tags={_Text("k"): "v"}) == NESTED
    assert _refusal(tags={"k": "v", "last": _Text("v")}) == NESTED
    assert _refusal(tags={"k": "v", _Text("last"): "v"}) == NESTED


class _GenerationSubclass(Generation):
    """A record by inheritance only."""


def _refused_as_a_record(value: Any) -> str:
    with pytest.raises(ValueError) as caught:
        checked_prepaid_generation(value)
    return str(caught.value)


#: Fields with no class-level default (including default_factory fields).
FIELDS_WITHOUT_CLASS_DEFAULT = tuple(
    field.name
    for field in dataclasses.fields(Generation)
    if field.default is dataclasses.MISSING
)
#: Fields with a class-level default attribute on Generation.
FIELDS_WITH_CLASS_DEFAULT = tuple(
    (field.name, field.default)
    for field in dataclasses.fields(Generation)
    if field.default is not dataclasses.MISSING
)

#: One other accepted value (different from ``_generation()``) for every field
#: that admits more than one accepted value.
OTHER_FIELD_VALUES: dict[str, Any] = {
    "id": "gen-other-2",
    "request_id": "req-other-2",
    "workspace_id": "ws-other-2",
    "key_hash": "kh-other-2",
    "model": "anthropic/claude-haiku-4.5",
    "provider_name": "Acme via Pool",
    "app": "other-app",
    "tokens_prompt": 77,
    "tokens_completion": 88,
    "total_cost_microdollars": 9999,
    "speed_tokens_per_second": 12.5,
    "finish_reason": "length",
    "status": "error",
    "streamed": True,
    "app_id": "app-other",
    "usage_estimated": True,
    "settled_from": "heartbeat",
    "cached_input_tokens": 15,
    "reasoning_tokens": 25,
    "created_at": "2026-12-02T03:04:05.678Z",
    "provider": "anthropic",
    "elapsed_milliseconds": 1234,
    "first_token_milliseconds": 234,
    "ttfb_milliseconds": 123,
    "region": "us-east-1",
    "user": "user-other",
    "session_id": "sess-other",
    "http_referer": "https://example.invalid/",
    "app_categories": ["coding", "chat"],
    "tags": {"env": "prod", "team": "core"},
    "gateway_request_id": "gwreq-other",
    "synthetic": True,
    "client_source": "sdk",
    "client_sdk": "python",
    "client_sdk_version": "1.2.3",
    "client_lang": "python",
    "client_runtime": "cpython",
    "client_os": "linux",
    "client_arch": "arm64",
    "client_timeout_ms": 30_000,
    "client_attempt": 2,
    "client_prev_outcome": "timeout",
    "client_prev_error_class": "TimeoutError",
    "client_prev_host": "api.example.invalid",
    "client_prev_elapsed_ms": 500,
    "client_since_first_ms": 600,
    "client_stream": True,
    "client_failover_used": True,
    "operator_cost_microdollars": 555,
    "custom_model_id": "cm-other",
    "route_type": "chat",
    "video_input_mode": "text",
    "video_duration_seconds": 5,
    "video_resolution": "1280x720",
    "video_aspect_ratio": "16:9",
    "video_generate_audio": True,
    "requested_model": "nyte/fast",
}

#: The five fields that have a single accepted value, paired with the rule
#: that fixes each and one refusing value.
FIXED_VALUE_FIELDS: dict[str, tuple[Any, str, Any]] = {
    "usage_type": (UsageType.CREDITS, CREDITS, UsageType.BYOK),
    "tool_calls": (None, NESTED, []),
    "app_markup_microdollars": (0, MARKUP, 1),
    "custom_model_markup_microdollars": (0, MARKUP, 1),
    "rampart_byok_reference_microdollars": (None, MARKUP, 0),
}


def test_only_a_generation_itself_is_a_record() -> None:
    plain = _generation()
    look_alikes = [
        _GenerationSubclass(**vars(plain)), SimpleNamespace(**vars(plain)), dict(vars(plain)),
        None, "gen-prepaid-1", Generation,
    ]
    for value in look_alikes:
        assert _refused_as_a_record(value) == PLAIN_RECORD
    _assert_accepted(dataclasses.replace(plain))


@pytest.mark.parametrize("field", FIELDS_WITHOUT_CLASS_DEFAULT)
def test_deleting_a_field_without_class_default_is_refused(field: str) -> None:
    short = _generation()
    delattr(short, field)
    assert _refused_as_a_record(short) == PLAIN_RECORD
    # Even with an extra attribute restoring the attribute count, still refused.
    short.not_a_field = None  # type: ignore[attr-defined]
    assert _refused_as_a_record(short) == PLAIN_RECORD


@pytest.mark.parametrize(("field", "default"), FIELDS_WITH_CLASS_DEFAULT)
def test_deleting_a_field_with_class_default_reads_the_default(
    field: str, default: Any,
) -> None:
    initial = OTHER_FIELD_VALUES.get(field, default)
    short = _generation(**{field: initial})
    delattr(short, field)
    assert field not in vars(short)
    fresh = checked_prepaid_generation(short)
    assert fresh is not short
    expected = _generation(**{field: default})
    assert_same_record(fresh, expected)


def test_added_attributes_are_not_read_and_not_stored() -> None:
    baseline = _generation()
    for extra in (
        {"not_a_field": None},
        {"not_a_field": object()},
        # an attribute that hides a method of the class
        {"to_openrouter_generation": None},
    ):
        given = _generation(**extra)
        fresh = checked_prepaid_generation(given)
        assert fresh is not given
        assert vars(fresh).keys() == set(ALL_FIELDS)
        assert_same_record(fresh, baseline)
        assert fresh.to_openrouter_generation()["id"] == fresh.id


def test_the_plain_record_rule_answers_before_any_field_is_read() -> None:
    # every other rule is broken as well, and a required field cannot be read
    every_other = {
        key: value
        for rule, change in BREAKS.items()
        if rule != PLAIN_RECORD
        for key, value in change.items()
    }
    broken_deleted = _generation(**every_other)
    delattr(broken_deleted, "id")
    assert _refused_as_a_record(broken_deleted) == PLAIN_RECORD
    broken_subclass = _GenerationSubclass(**vars(_generation(**every_other)))
    assert _refused_as_a_record(broken_subclass) == PLAIN_RECORD


# --------------------------------------------------------------------------
# Wiring, read-once, container isolation, and structural defect reproductions
# --------------------------------------------------------------------------


def test_wiring_table_and_fixed_fields_cover_every_generation_field() -> None:
    assert set(OTHER_FIELD_VALUES).isdisjoint(FIXED_VALUE_FIELDS)
    assert set(OTHER_FIELD_VALUES) | set(FIXED_VALUE_FIELDS) == set(ALL_FIELDS)
    assert set(FIELDS_WITHOUT_CLASS_DEFAULT) | {name for name, _ in FIELDS_WITH_CLASS_DEFAULT} == (
        set(ALL_FIELDS)
    )
    fresh = _assert_accepted(_generation())
    for field, (only_value, rule, refused_value) in FIXED_VALUE_FIELDS.items():
        assert getattr(fresh, field) == only_value
        assert type(getattr(fresh, field)) is type(only_value)
        assert _refusal(**{field: refused_value}) == rule


@pytest.mark.parametrize(("field", "other"), sorted(OTHER_FIELD_VALUES.items()))
def test_changing_one_field_changes_only_that_field_on_the_fresh_record(
    field: str, other: Any,
) -> None:
    base = _generation()
    assert getattr(base, field) != other
    changed = _generation(**{field: other})
    fresh = checked_prepaid_generation(changed)
    assert fresh is not changed
    assert type(getattr(fresh, field)) is type(other)
    assert getattr(fresh, field) == other
    for name in ALL_FIELDS:
        if name == field:
            continue
        expected = getattr(base, name)
        answered = getattr(fresh, name)
        assert type(answered) is type(expected), name
        assert answered == expected, name
    assert_same_record(fresh, changed)


@pytest.mark.parametrize("record", ["usual", "widest", "narrowest"])
def test_checked_prepaid_generation_reads_each_field_once(
    record: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The widest record sets every field and the narrowest empties every
    # one that may be empty: a second read made only for a value that is
    # set, or only for one that is not, shows on one of them.
    given = {
        "usual": _generation(app_categories=["coding"], tags={"env": "test"}),
        "widest": widest_prepaid_generation("g" * 128, "w" * 64),
        "narrowest": narrowest_prepaid_generation("g", "w"),
    }[record]
    assert list(prepaid_usage._read_fields(given)) == list(ALL_FIELDS)

    counts: dict[str, int] = {}

    def counting(self: object, name: str) -> Any:
        if self is given:
            counts[name] = counts.get(name, 0) + 1
        return object.__getattribute__(self, name)

    with monkeypatch.context() as patch:
        patch.setattr(Generation, "__getattribute__", counting, raising=False)
        fresh = checked_prepaid_generation(given)

    assert counts == {name: 1 for name in ALL_FIELDS}
    assert fresh is not given
    assert_same_record(fresh, given)


def test_fresh_record_does_not_share_containers_or_state_with_caller() -> None:
    given = _generation(app_categories=["coding"], tags={"env": "prod", "team": "core"})
    pristine = _generation(app_categories=["coding"], tags={"env": "prod", "team": "core"})

    fresh = checked_prepaid_generation(given)

    assert fresh is not given
    assert type(fresh.app_categories) is list
    assert fresh.app_categories is not given.app_categories
    assert type(fresh.tags) is dict
    assert fresh.tags is not given.tags

    given.app_categories.append("extra")
    given.tags["env"] = "mutated"
    given.tags["added"] = "yes"
    given.model = "mutated/model"
    given.total_cost_microdollars = 999_999

    assert_same_record(fresh, pristine)


def test_reproduction_a_changed_copy_dict_keeps_the_read_model() -> None:
    pristine = _generation()
    given = with_changed_copy_dict(_generation())

    fresh = checked_prepaid_generation(given)

    assert fresh is not given
    assert type(vars(fresh)) is dict
    assert fresh.model == pristine.model
    assert fresh.model != "changed"
    assert_same_record(fresh, pristine)


def test_reproduction_b_hidden_bad_value_is_refused() -> None:
    given = with_hidden_bad_model(_generation())
    assert vars(given).items() == ()
    assert _refused_as_a_record(given) == VALUE_TYPE


def test_a_field_whose_read_raises_is_refused_as_a_record() -> None:
    # Not only a missing attribute: here the key the attribute is kept
    # under raises when it is compared, so the read raises RuntimeError.
    given = with_unreadable_model(_generation())
    with pytest.raises(RuntimeError):
        str(given.model)
    with pytest.raises(ValueError) as caught:
        checked_prepaid_generation(given)
    assert str(caught.value) == PLAIN_RECORD
    assert type(caught.value.__cause__) is RuntimeError
    # and it answers before every other rule, as a missing field does
    every_other = {
        key: value
        for rule, change in BREAKS.items()
        if rule != PLAIN_RECORD
        for key, value in change.items()
    }
    assert _refused_as_a_record(with_unreadable_model(_generation(**every_other))) == (
        PLAIN_RECORD
    )


class _Interrupt(BaseException):
    """Stands for an exit or an interrupt: not an ``Exception``."""


def test_an_exit_or_interrupt_raised_by_a_read_passes_through() -> None:
    # Only an Exception is turned into the refusal. What asks the whole
    # process to stop is not swallowed and not renamed.
    given = with_unreadable_model(_generation(), _Interrupt("stop"))
    with pytest.raises(_Interrupt):
        checked_prepaid_generation(given)


def test_tags_whose_keys_raise_when_copied_are_refused_as_nested_values() -> None:
    # Copying a dict can compare its keys, and these raise when compared.
    # The answer is the nested-values rule, not the keys' own error ...
    assert _refused_as_a_record(with_tags_that_raise_when_copied(_generation())) == NESTED
    # ... in its usual place: an earlier rule that is broken as well answers
    # first, and a later one does not
    earlier = with_tags_that_raise_when_copied(_generation(**BREAKS[ID_CHARACTERS]))
    assert _refused_as_a_record(earlier) == ID_CHARACTERS
    later = with_tags_that_raise_when_copied(_generation(**BREAKS[VALUE_TYPE]))
    assert _refused_as_a_record(later) == NESTED


def test_a_tag_key_that_acts_as_another_is_refused_and_not_merged() -> None:
    # A copy that compared keys would fold the key that is not text into
    # the text key it equals, and the record would pass every rule with
    # the other value under that key.
    given = with_a_tag_key_that_acts_as_another(_generation())
    assert len(given.tags) == 2
    assert _refused_as_a_record(given) == NESTED


def test_the_read_copies_only_tags_whose_keys_are_all_text() -> None:
    # What keeps a key's own code from running, whenever an interpreter
    # compares keys to copy a dict: the read copies a dict only when
    # every key is exactly str, and leaves any other as read for the
    # nested-values rule.
    plain = _generation(tags={"k": "v", "other": "w"})
    copied = prepaid_usage._read_fields(plain)["tags"]
    assert type(copied) is dict and copied == plain.tags and copied is not plain.tags
    for tags in (
        {1: "v"}, {"k": "v", 2: "last"}, {None: "v"}, {_Text("k"): "v"},
        {"k": "v", _Text("m"): "w"}, {_Text("m"): "w", "k": "v"},
    ):
        given = _generation(tags=tags)
        assert prepaid_usage._read_fields(given)["tags"] is tags
        assert _refused_as_a_record(given) == NESTED
    raising = with_tags_that_raise_when_copied(_generation())
    assert prepaid_usage._read_fields(raising)["tags"] is raising.tags


def test_reproduction_c_renamed_key_keeps_plain_model_and_all_fields() -> None:
    pristine = _generation()
    given = with_renamed_model_key(_generation())

    fresh = checked_prepaid_generation(given)

    assert fresh is not given
    assert len(vars(fresh)) == 62
    assert vars(fresh).keys() == set(ALL_FIELDS)
    assert all(type(key) is str for key in vars(fresh))
    assert "renamed" not in vars(fresh)
    assert fresh.model == pristine.model
    assert_same_record(fresh, pristine)


# --------------------------------------------------------------------------
# Size
# --------------------------------------------------------------------------


def _filled(where: str, beyond: int) -> Generation:
    """A record ``beyond`` characters past the most text a record may hold."""
    generation = _generation()
    room = MAX_TEXT_CHARACTERS - text_held(generation) + beyond
    if where == "a-text-field":
        generation.model += "x" * room
    elif where == "a-text-field-that-may-be-unknown":
        generation.user = "x" * room
    elif where == "characters-outside-the-basic-plane":
        generation.session_id = WIDE * room
    elif where == "app-categories":
        generation.app_categories = ["x" * (room - 1), "x"]
    elif where == "the-keys-of-the-tags":
        generation.tags = {"x" * (room - 1): "", "x": ""}
    else:
        generation.tags = {"": "x" * (room - 2), "k": "x"}
    return generation


@pytest.mark.parametrize(
    "where",
    [
        "a-text-field", "a-text-field-that-may-be-unknown", "characters-outside-the-basic-plane",
        "app-categories", "the-keys-of-the-tags", "the-values-of-the-tags",
    ],
)
def test_a_record_holds_a_bounded_amount_of_text_in_all(where: str) -> None:
    assert MAX_TEXT_CHARACTERS == 32_768
    at_the_limit = _filled(where, 0)
    assert text_held(at_the_limit) == MAX_TEXT_CHARACTERS
    _assert_accepted(at_the_limit)
    beyond = _filled(where, 1)
    assert text_held(beyond) == MAX_TEXT_CHARACTERS + 1
    assert _refused_as_a_record(beyond) == TOO_LARGE


def test_app_categories_and_tags_hold_a_bounded_number_of_entries() -> None:
    assert MAX_NESTED_ITEMS == 1_000
    most = [""] * MAX_NESTED_ITEMS
    _assert_accepted(_generation(app_categories=most))
    assert _refusal(app_categories=[*most, ""]) == TOO_LARGE
    tags = {str(number): "" for number in range(MAX_NESTED_ITEMS)}
    _assert_accepted(_generation(tags=tags))
    assert _refusal(tags={**tags, "one-more": ""}) == TOO_LARGE


def test_the_size_rule_answers_before_the_text_is_read() -> None:
    too_much = "a" + NUL + "m" * MAX_TEXT_CHARACTERS
    assert _refusal(model=too_much) == TOO_LARGE
    assert _refusal(app_categories=[NUL] * (MAX_NESTED_ITEMS + 1)) == TOO_LARGE


# --------------------------------------------------------------------------
# The widest and the narrowest record, through the writers of the stores
# --------------------------------------------------------------------------

#: The smallest cell any store offers the written record: 1 MiB.
SMALLEST_CELL = 1024 * 1024


def _edges() -> list[Generation]:
    return [
        widest_prepaid_generation("g" * 128, "w" * 64),
        narrowest_prepaid_generation("g", "w"),
    ]


def test_the_widest_and_the_narrowest_record_are_accepted() -> None:
    widest, narrowest = _edges()
    _assert_accepted(widest)
    _assert_accepted(narrowest)
    assert text_held(widest) == MAX_TEXT_CHARACTERS
    assert len(widest.app_categories) == len(widest.tags) == MAX_NESTED_ITEMS
    # one character more of text anywhere, or one more entry, is refused
    widest.user += "x"
    assert _refused_as_a_record(widest) == TOO_LARGE


def test_the_stores_writers_answer_back_the_record_they_were_given() -> None:
    # What Spanner and PostgreSQL write is this JSON; read back, it must be
    # the record given, each value of the type given.
    for given in _edges():
        as_given = copy.deepcopy(given)
        assert_same_record(Generation(**json.loads(json_body(given))), as_given)
        record = json.loads(generation_record_body(given))
        assert_same_record(Generation(**record), as_given)
        payload = json.loads(json.dumps(activity_payload(given)))
        assert payload == activity_payload(as_given)


def test_what_is_written_for_the_widest_record_fits_the_smallest_cell_twice() -> None:
    widest = _edges()[0]
    for written in (
        json_body(widest), generation_record_body(widest), json.dumps(activity_payload(widest)),
    ):
        # ASCII-only JSON with spaces: the longest form a writer may use
        longest = json.dumps(json.loads(written))
        assert len(written.encode()) <= len(longest) <= SMALLEST_CELL // 2
        # and most of it is the text: twelve characters for each one
        assert len(longest) >= 11 * MAX_TEXT_CHARACTERS


def test_the_comparison_of_records_tells_a_whole_number_from_a_float() -> None:
    # The check the store tests rely on must itself fail when a store
    # answers back a value that is equal and of another type.
    given = narrowest_prepaid_generation("g", "w")
    assert_same_record(dataclasses.replace(given), given)
    for name, other in (
        ("speed_tokens_per_second", 0), ("streamed", 0), ("tokens_prompt", 0.0),
        ("tokens_prompt", False), ("region", ""), ("key_hash", None),
    ):
        answered = dataclasses.replace(given)
        setattr(answered, name, other)
        with pytest.raises(AssertionError):
            assert_same_record(answered, given)
    with pytest.raises(AssertionError):
        assert_same_record(None, given)
    widest = widest_prepaid_generation("g" * 128, "w" * 64)
    # the order of the tags is not part of the record; the tags are
    in_another_order = dict(reversed(list(widest.tags.items())))
    assert list(in_another_order) != list(widest.tags)
    assert_same_record(dataclasses.replace(widest, tags=in_another_order), widest)
    one_fewer = dict(list(widest.tags.items())[:-1])
    with pytest.raises(AssertionError):
        assert_same_record(dataclasses.replace(widest, tags=one_fewer), widest)
    with pytest.raises(AssertionError):
        assert_same_record(dataclasses.replace(widest, user=widest.user[:-1]), widest)
