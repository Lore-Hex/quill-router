from __future__ import annotations

import json
import re
from typing import Any

from scripts.generate_marked_settle_answers import DESTINATION, render

# Literal cells of the second table in docs/design/fast-admission-terminals.md
# section 4.2, with every distinct answer under decided_otherwise expanded.
EXPECTED_ENTRIES: list[tuple[str, str, str]] = [
    ("finished_this_body_won", "async_v1", "settled_duplicate"),
    ("finished_this_body_won", "sync", "settled"),
    ("finished_this_body_won", "older_wire", "settled"),
    ("decided_otherwise", "async_v1", "conflict"),
    ("decided_otherwise", "sync", "refunded"),
    ("decided_otherwise", "sync", "released"),
    ("decided_otherwise", "sync", "reaped_snapshot"),
    ("decided_otherwise", "sync", "another_body_won"),
    ("decided_otherwise", "older_wire", "refunded"),
    ("decided_otherwise", "older_wire", "released"),
    ("decided_otherwise", "older_wire", "reaped_snapshot"),
    ("decided_otherwise", "older_wire", "another_body_won"),
    ("no_durable_decision_yet", "async_v1", "sync_required"),
    ("no_durable_decision_yet", "sync", "unavailable"),
    ("no_durable_decision_yet", "older_wire", "unavailable"),
    ("ticket_refused_epoch_or_region", "async_v1", "unauthorized"),
    ("ticket_refused_signature_or_binding", "async_v1", "unauthorized"),
    ("ticket_refused_signature_or_binding", "sync", "unauthorized"),
    ("pending_never_given", "async_v1", "accepted"),
    ("pending_never_given", "sync", "accepted"),
    ("pending_never_given", "older_wire", "accepted"),
]

EXPECTED_STATUSES: dict[tuple[str, str, str], int] = {
    ("finished_this_body_won", "async_v1", "settled_duplicate"): 200,
    ("finished_this_body_won", "sync", "settled"): 200,
    ("finished_this_body_won", "older_wire", "settled"): 200,
    ("decided_otherwise", "async_v1", "conflict"): 409,
    ("decided_otherwise", "sync", "refunded"): 200,
    ("decided_otherwise", "sync", "released"): 200,
    ("decided_otherwise", "sync", "reaped_snapshot"): 200,
    ("decided_otherwise", "sync", "another_body_won"): 200,
    ("decided_otherwise", "older_wire", "refunded"): 200,
    ("decided_otherwise", "older_wire", "released"): 200,
    ("decided_otherwise", "older_wire", "reaped_snapshot"): 200,
    ("decided_otherwise", "older_wire", "another_body_won"): 200,
    ("no_durable_decision_yet", "async_v1", "sync_required"): 200,
    ("no_durable_decision_yet", "sync", "unavailable"): 503,
    ("no_durable_decision_yet", "older_wire", "unavailable"): 503,
    ("ticket_refused_epoch_or_region", "async_v1", "unauthorized"): 401,
    ("ticket_refused_signature_or_binding", "async_v1", "unauthorized"): 401,
    ("ticket_refused_signature_or_binding", "sync", "unauthorized"): 401,
    ("pending_never_given", "async_v1", "accepted"): 202,
    ("pending_never_given", "sync", "accepted"): 202,
    ("pending_never_given", "older_wire", "accepted"): 202,
}

TIMESTAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)
FORBIDDEN_KEYS = frozenset({"created_at", "updated_at", "terminal_at", "zero_reap_at", "request_id", "trace_id"})


def _assert_no_volatile_values(value: Any, path: str) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            assert key not in FORBIDDEN_KEYS, f"unexpected volatile key {path}.{key}"
            _assert_no_volatile_values(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _assert_no_volatile_values(item, f"{path}[{index}]")
    elif isinstance(value, str):
        assert not TIMESTAMP_RE.search(value), f"timestamp at {path}: {value!r}"
        assert not UUID_RE.search(value), f"uuid at {path}: {value!r}"


def test_marked_settle_answers_match_generator_and_table() -> None:
    rendered_first = render()
    rendered_second = render()
    assert rendered_first == rendered_second
    assert DESTINATION.read_bytes() == rendered_first.encode(), (
        "the router's answers have changed: run the generator, and change the gateway's copy "
        "of the file too, which its own test reads"
    )

    cases = json.loads(rendered_first)
    keys = [(case["row"], case["mode"], case["name"]) for case in cases]
    assert keys == EXPECTED_ENTRIES
    assert set(EXPECTED_STATUSES) == set(EXPECTED_ENTRIES)

    for case in cases:
        key = (case["row"], case["mode"], case["name"])
        assert case["mode"] in {"async_v1", "sync", "older_wire"}
        assert case["status"] == EXPECTED_STATUSES[key], key
        assert bool(case.get("never_given")) == (case["row"] == "pending_never_given"), key
        expected_fields = {"row", "mode", "name", "status", "body"}
        if case["row"] == "pending_never_given":
            expected_fields.add("never_given")
        assert set(case) == expected_fields, key
        _assert_no_volatile_values(case["body"], "/".join(key))
        if key[0] == "decided_otherwise" and key[2] in {"refunded", "released"}:
            assert case["body"]["data"]["cost_microdollars"] == 0, key
