"""Records at the edges of what ``record_prepaid_generation`` accepts.

The validation tests and the tests of each store build these, so every store
is given the same widest and the same narrowest record the rules admit, and
is asked to answer back exactly what it was given. The limits are written out
here, not read from the code under test.
"""

from __future__ import annotations

import dataclasses
from typing import Any

from trusted_router.storage_models import Generation
from trusted_router.types import UsageType

INT64_MAX = 2**63 - 1
#: The most text a record may hold in all, in characters, and the most
#: entries ``app_categories`` and ``tags`` may each hold.
MAX_TEXT_CHARACTERS = 32_768
MAX_NESTED_ITEMS = 1_000
#: The largest speed, as a whole number or as a float: up to here every
#: whole number is exactly a float.
LARGEST_SPEED = 2**53
#: Client-telemetry numbers and the largest value their analytics column holds.
CLIENT_LIMITS = {
    "client_timeout_ms": 2**32 - 1,
    "client_attempt": 2**8 - 1,
    "client_prev_elapsed_ms": 2**32 - 1,
    "client_since_first_ms": 2**32 - 1,
}
#: A character outside the basic plane: twelve characters in ASCII-only JSON,
#: four bytes in UTF-8.
WIDE = chr(0x1F600)
#: A quote, a backslash, an accent, controls other than NUL, the last code
#: point of the basic plane and a character outside it.
ODD_TEXT = '"' + "\\" + " caf" + chr(0xE9) + " " + chr(0x1) + chr(0x7F) + chr(0xFFFF) + WIDE
#: Speeds that are written differently as JSON: zero, the smallest float,
#: floats written with a negative exponent, with a fraction, whole floats up
#: to the largest accepted, and whole numbers up to the same.
SPEEDS: tuple[float | int, ...] = (
    0.0, 5e-324, 1.5e-07, 1e-05, 0.1, 12.5, 3.0, 1234567890123456.0, float(LARGEST_SPEED),
    0, 3, 1234567890123456, LARGEST_SPEED,
)


def text_held(generation: Generation) -> int:
    """How many characters of text the record holds in all."""
    return (
        sum(len(value) for value in vars(generation).values() if type(value) is str)
        + sum(len(item) for item in generation.app_categories)
        + sum(len(key) + len(item) for key, item in generation.tags.items())
    )


def widest_prepaid_generation(generation_id: str, workspace_id: str) -> Generation:
    """The most of everything the rules admit.

    Every field set, every number at the top of its range, every flag set,
    the last accepted instant, 1,000 app categories, 1,000 tags, and 32,768
    characters of text in all, most of them outside the basic plane.
    """
    generation = Generation(
        id=generation_id,
        request_id=ODD_TEXT,
        workspace_id=workspace_id,
        key_hash="k" * 128,
        model=ODD_TEXT,
        provider_name=ODD_TEXT,
        app=ODD_TEXT,
        tokens_prompt=INT64_MAX,
        tokens_completion=INT64_MAX,
        total_cost_microdollars=INT64_MAX,
        usage_type=UsageType.CREDITS,
        speed_tokens_per_second=float(LARGEST_SPEED),
        finish_reason=ODD_TEXT,
        status=ODD_TEXT,
        streamed=True,
        usage_estimated=True,
        app_id=ODD_TEXT,
        requested_model=ODD_TEXT,
        cached_input_tokens=INT64_MAX,
        reasoning_tokens=INT64_MAX,
        created_at="2299-12-31T23:59:59.999Z",
    )
    for field in dataclasses.fields(Generation):
        declared = str(field.type)
        if declared == "str | None":
            setattr(generation, field.name, ODD_TEXT)
        elif declared in ("bool", "bool | None"):
            setattr(generation, field.name, True)
        elif declared == "int | None" and field.name != "rampart_byok_reference_microdollars":
            setattr(generation, field.name, CLIENT_LIMITS.get(field.name, INT64_MAX))
    generation.app_categories = [WIDE] * MAX_NESTED_ITEMS
    generation.tags = {chr(0x10000 + number): WIDE for number in range(MAX_NESTED_ITEMS)}
    generation.user = ""
    generation.user = WIDE * (MAX_TEXT_CHARACTERS - text_held(generation))
    return generation


def narrowest_prepaid_generation(generation_id: str, workspace_id: str) -> Generation:
    """The least of everything the rules admit.

    Empty text wherever text may be empty, zeros, every flag clear, every
    value that may be unknown left unknown, and the first accepted instant.
    """
    return Generation(
        id=generation_id,
        request_id="",
        workspace_id=workspace_id,
        key_hash="",
        model="",
        provider_name="",
        app="",
        tokens_prompt=0,
        tokens_completion=0,
        total_cost_microdollars=0,
        usage_type=UsageType.CREDITS,
        speed_tokens_per_second=0.0,
        finish_reason="",
        status="",
        streamed=False,
        usage_estimated=False,
        created_at="1900-01-01T00:00:00Z",
    )


def assert_same_record(read: Generation | None, given: Generation) -> None:
    """The record a store answers back is, field by field, the one it was given.

    Each value equal and of exactly the same type: a speed given as a float
    is not answered back as a whole number, nor a flag as a number.
    """
    assert read is not None
    assert type(read) is Generation
    assert vars(read).keys() == vars(given).keys()
    for name, value in vars(given).items():
        answered = getattr(read, name)
        assert type(answered) is type(value), name
        assert answered == value, name
    assert all(type(item) is str for item in read.app_categories)
    assert all(type(key) is str and type(item) is str for key, item in read.tags.items())


class _ChangedCopyState(dict):  # type: ignore[type-arg]
    def __deepcopy__(self, memo: dict[int, Any]) -> dict[str, Any]:
        return {**self, "model": "changed"}


class _HiddenItemsState(dict):  # type: ignore[type-arg]
    def items(self) -> Any:
        return ()


class _RenamedKey(str):
    def __deepcopy__(self, memo: dict[int, Any]) -> str:
        return "renamed"


def with_changed_copy_dict(generation: Generation) -> Generation:
    """Replace ``__dict__`` with a dict subclass whose deepcopy alters ``model``."""
    generation.__dict__ = _ChangedCopyState(vars(generation))
    return generation


def with_hidden_bad_model(generation: Generation) -> Generation:
    """Replace ``__dict__`` with a dict subclass whose ``items()`` hides ``model = b'x'``."""
    generation.__dict__ = _HiddenItemsState(vars(generation))
    generation.model = b"x"  # type: ignore[assignment]
    return generation


def with_renamed_model_key(generation: Generation) -> Generation:
    """Replace the ``'model'`` key in ``__dict__`` with a str subclass renamed by deepcopy."""
    state = vars(generation)
    model = state.pop("model")
    state[_RenamedKey("model")] = model
    return generation
