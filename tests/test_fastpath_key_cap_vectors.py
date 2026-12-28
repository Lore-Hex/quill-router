"""The edge's key-cap vectors are what Python's cap check answers now.

fastpath/internal/keycap is held to fastpath/testdata/key_cap_vectors_v1.json;
this test holds the file to Python's own statement and functions
(scripts/fastpath/key_cap_vectors.py): a change to reserve_key_statement, to
reserve_key's classification, to the route's rule for when a key hold is
taken, to the hold's amount, or to the leased settle's key release fails
here until the vectors, and with them the Go port and
docs/design/fast-admission-e2-soft-caps.md, follow.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
VECTORS = ROOT / "fastpath" / "testdata" / "key_cap_vectors_v1.json"
GENERATOR = ROOT / "scripts" / "fastpath" / "key_cap_vectors.py"


def _vectors() -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(VECTORS.read_text())
    return loaded


def _cases() -> dict[str, dict[str, Any]]:
    return {case["name"]: case for case in _vectors()["decide"]}


def test_the_vectors_are_what_the_python_cap_check_answers_now() -> None:
    result = subprocess.run(  # noqa: S603 - fixed repository generator, no shell or caller input
        [sys.executable, str(GENERATOR), "--print"],
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")}, cwd=ROOT,
        capture_output=True, text=True, timeout=300, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert VECTORS.read_text() == result.stdout, (
        "fastpath/testdata/key_cap_vectors_v1.json is stale: run "
        "`uv run python scripts/fastpath/key_cap_vectors.py` and check fastpath/internal/keycap against it"
    )


def test_every_label_and_outcome_is_exercised_by_a_named_case() -> None:
    named = [case for case in _vectors()["decide"] if "random" not in case["labels"]]
    labels = Counter(label for case in named for label in case["labels"])
    for label in (
        "single_shard", "multi_shard", "max_shards", "exact_room", "under_by_one", "python_admits_edge_passes",
        "exhausted", "negative_room", "zero_hold", "zero_limit", "reserved", "include_byok", "exclude_byok",
        "one_shard_low", "uneven_limits", "config_drift_sum", "config_drift_null", "no_rows", "incomplete_shards",
        "shard_count_invalid", "malformed_row", "int64_edge", "pending",
    ):
        assert labels[label] >= 1, (label, labels)
    edges = Counter(case["edge"] for case in named)
    for edge in ("admit", "pass:key_cap.near", "pass:key_cap.busy", "pass:key_cap.rows",
                 "pass:key_cap.config_drift", "pass:key_cap.overflow"):
        assert edges[edge] >= 1, (edge, edges)
    random_edges = Counter(case["edge"] for case in _vectors()["decide"] if "random" in case["labels"])
    assert random_edges["admit"] >= 50 and random_edges["pass:key_cap.near"] >= 50, random_edges
    assert random_edges["pass:key_cap.busy"] >= 10, random_edges
    facts = Counter(label for case in _vectors()["facts"] for label in case["labels"])
    for label in ("cap", "key_limit", "uncapped", "key_shape", "strict", "windows", "alert_only", "multi_shard",
                  "float", "string", "bool", "negative", "int64_edge", "exclude_byok"):
        assert facts[label] >= 1, (label, facts)


def _took(answers: Any) -> bool:
    return isinstance(answers, list) and bool(answers) and set(answers) == {"accepted"}


def test_the_edge_admits_only_what_pythons_statement_takes_tenfold() -> None:
    """The rule in Python's own words: wherever the edge admits, Python's
    reserve statement took ten of the request's holds, and the pending sum on
    top, from every row of the key, and so takes the request's own hold from
    whichever row it tries. Wherever it took ten from every row and the edge
    still passes, the edge names a doubt about the rows, an overflow of the
    need, or the pending sum (busy), never the cap."""
    vectors = _vectors()
    assert vectors["factor"] == 10
    admitted = passed_with_room = busy = 0
    for case in vectors["decide"]:
        python = case["python"]
        tenfold = python["tenfold"]
        took_ten = _took(tenfold)
        if case["pending"] == 0:
            assert python["need"] == tenfold, case["name"]
        if case["edge"] == "admit":
            admitted += 1
            assert took_ten and _took(python["need"]), case["name"]
            assert set(python["reserve"]) == {"accepted"}, case["name"]
        elif case["edge"] == "pass:key_cap.busy":
            busy += 1
            # Ten holds fit every row; with the pending sum they do not.
            assert took_ten and case["pending"] > 0, case["name"]
            assert isinstance(python["need"], list) and "insufficient" in python["need"], case["name"]
        elif took_ten:
            passed_with_room += 1
            assert case["edge"] in {"pass:key_cap.rows", "pass:key_cap.config_drift", "pass:key_cap.overflow"}, \
                case["name"]
        if case["edge"] == "pass:key_cap.near":
            assert isinstance(tenfold, list) and "insufficient" in tenfold, case["name"]
    assert admitted >= 100 and passed_with_room >= 5 and busy >= 10


def test_pending_is_on_top_of_ten_holds() -> None:
    """The pending sum is the edge's alone (Python holds what it answers on
    the key's row), so its cases are plain arithmetic put to Python's
    statement: the room must take ten holds and the pending sum."""
    cases = _cases()
    assert cases["pending_fits_exactly"]["edge"] == "admit"
    assert cases["pending_one_over"]["edge"] == "pass:key_cap.busy"
    # A burst against room for exactly ten holds: the first is answered, the
    # second, with the first pending, is not. Against room for twenty, the
    # eleventh is answered and the twelfth is not.
    assert cases["exactly_ten_holds"]["edge"] == "admit"
    assert cases["pending_second_of_a_burst"]["edge"] == "pass:key_cap.busy"
    assert cases["pending_eleventh_of_a_burst"]["edge"] == "admit"
    assert cases["pending_twelfth_of_a_burst"]["edge"] == "pass:key_cap.busy"
    # Under ten holds the reason is near, whatever is pending.
    assert cases["pending_under_ten_holds_is_near"]["edge"] == "pass:key_cap.near"
    assert cases["pending_past_the_cap_is_near"]["edge"] == "pass:key_cap.near"
    # Python's own holds count in the room; the pending sum beside them.
    assert cases["pending_beside_python_holds"]["edge"] == "admit"
    assert cases["pending_beside_python_holds_one_over"]["edge"] == "pass:key_cap.busy"
    assert cases["pending_two_shards_least_row"]["edge"] == "admit"
    assert cases["pending_two_shards_least_row_one_over"]["edge"] == "pass:key_cap.busy"
    assert cases["pending_zero_hold_fits"]["edge"] == "admit"
    assert cases["pending_zero_hold_one_over"]["edge"] == "pass:key_cap.busy"
    # A doubt about the rows comes first; a need past int64 passes.
    assert cases["pending_negative"]["edge"] == "pass:key_cap.rows"
    assert cases["pending_rows_in_doubt"]["edge"] == "pass:key_cap.rows"
    assert cases["pending_cap_lowered"]["edge"] == "pass:key_cap.config_drift"
    assert cases["pending_need_overflows"]["edge"] == "pass:key_cap.overflow"
    assert cases["pending_at_int64_max"]["edge"] == "pass:key_cap.overflow"
    assert cases["pending_largest_need"]["edge"] == "admit"


def test_the_line_is_ten_holds_on_the_least_row() -> None:
    cases = _cases()
    assert cases["exactly_ten_holds"]["edge"] == "admit"
    assert cases["one_under_ten_holds"]["edge"] == "pass:key_cap.near"
    # Python itself still answers the request with room for one hold: the
    # edge hands it over, and Python takes its own key hold.
    one = cases["room_for_one_hold_only"]
    assert one["edge"] == "pass:key_cap.near" and one["python"]["reserve"] == ["accepted"]
    assert one["python"]["tenfold"] == ["insufficient"]
    assert cases["one_under_one_hold"]["python"]["reserve"] == ["insufficient"]
    # A sharded key: one row short is enough to pass, though Python's own
    # reserve finds room on the other row.
    low = cases["two_shards_one_spent"]
    assert low["edge"] == "pass:key_cap.near" and low["python"]["reserve"] == ["accepted", "insufficient"]
    # Python's in-flight holds and counted BYOK usage are in the room;
    # excluded BYOK usage is not.
    assert cases["holds_leave_ten"]["edge"] == "admit" and cases["holds_leave_under_ten"]["edge"] == "pass:key_cap.near"
    assert cases["byok_counted"]["edge"] == "pass:key_cap.near" and cases["byok_excluded"]["edge"] == "admit"
    assert cases["byok_excluded_past_the_cap"]["edge"] == "admit"
    # A row with no limit is Python's no_hold (it admits without a hold): the
    # edge calls it drift and passes.
    removed = cases["cap_removed"]
    assert removed["python"]["reserve"] == ["no_hold"] and removed["edge"] == "pass:key_cap.config_drift"
    assert cases["no_rows"]["python"]["reserve"] == ["missing"] and cases["no_rows"]["edge"] == "pass:key_cap.rows"


def test_the_rule_for_a_capped_key_is_pinned_to_the_source() -> None:
    pinned = _vectors()["pinned_source"]
    assert pinned["storage_gcp_authorize.authorize_atomic: key_hold ="] == "estimate if key_result == KEY_ACCEPTED else 0"
    assert "'key_reserved_micro': 0" in pinned["storage_gcp.typed_finalize_leased_result: key_release ="]
    assert pinned["gateway._authorize_gateway_sync_impl: key_capped="] == (
        "_fastpath.pilot_key_capped(settings.fastpath_pilot_key_windows, api_key)"
    )
    # The statement the generator ran is the header's, word for word: a
    # change to it makes the file stale.
    from tests.fakes.spanner import _ParamTypes
    from trusted_router.storage_gcp_counter_dml import reserve_key_statement

    statement, _params, _types = reserve_key_statement(_ParamTypes, "kh", 1, is_byok=False, exclusive=False)
    assert _vectors()["reserve_statement"] == statement
    assert "(limit_micro - usage - IF(include_byok, byok_usage, 0) - reserved) >= @est" in statement
