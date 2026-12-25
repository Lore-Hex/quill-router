"""Golden vectors for the Go edge's soft check of a key's lifetime spend cap
(fastpath/internal/keycap, docs/design/fast-admission-e2-soft-caps.md
section 7).

Python checks a lifetime cap with one conditional UPDATE,
``storage_gcp_counter_dml.reserve_key_statement``, on one ``tr_key_limit``
row of the key. This script never re-implements that statement's arithmetic.
For every row of every ``decide`` case it calls Python's own ``reserve_key``
over a transaction that executes the statement's own text, and the read that
classifies a refusal, on that row in an in-memory SQLite table (with
Spanner's ``IF`` spelling, as tests/fakes/spanner.py executes the release
statement), twice:

* ``python.reserve``: for the request's hold, Python's answer were it to try
  that row (``accepted``, ``insufficient``, ``no_hold`` or ``missing``);
* ``python.tenfold``: for ``FACTOR`` holds. This is the edge's rule in
  Python's own words: the edge answers a request only when Python's
  statement would take ten of its holds from every row of the key;
* ``python.need``: for ``FACTOR`` holds and the case's ``pending`` on top
  (the same answers as ``tenfold`` where nothing is pending).

``pending`` is the edge's alone: what the answering node itself answered on
the key lately, which may not be in the key's usage yet (the design's
section 4.5). Python has no counterpart: it holds every request it answers
on the key's row, where its next reserve reads it. So a case's ``pending``
is a number this script picks, and what it asks of the edge is plain
arithmetic, put to the same statement: the room must take ten holds and the
pending sum from every row.

Where a sum would leave int64 the statement is not run (SQLite would compute
in floating point): the case says ``not_run`` and the edge passes.

The edge's outcome (``admit`` or ``pass:<reason>``) is the edge's own policy,
written out here (``_edge``): which rows it refuses to read, what it calls
drift, where it passes for an overflow. Only the splits between ``admit``,
``key_cap.busy`` and ``key_cap.near`` are the statement's: every row
``accepted`` for the need admits, every row ``accepted`` tenfold but not for
the need is busy, anything less is near.

What the route and the stores do with a capped key is read from the source
and must equal PINNED_SOURCE, or this script fails, so a change to the rule
fails CI until the vectors and the design follow: the route reserves on the
key unless it has no lifetime cap, Python's own pilot keeps every capped key
off a lease, the key's hold is the estimate, and a leased settle releases no
key hold. The reserve statement's own text is recorded in the file's header
(``reserve_statement``), so a change to it makes the file stale.

The ``facts`` cases are ``api_key`` bodies: whether Python's route takes a
key hold for them, and what ``gwstate.ParseKey`` must read (its ``Cap``, or
the reason the key stays outside the soft-cap cohort).

No key is real.

    uv run python scripts/fastpath/key_cap_vectors.py
"""

from __future__ import annotations

import ast
import json
import os
import random
import sqlite3
import sys
import types
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
# Settings must not take inputs from the shell that runs this.
for _name in [name for name in os.environ if name.startswith("TR_")]:
    del os.environ[_name]
os.environ["TR_TEST_CATALOG"] = "frozen"

from trusted_router.services.fastpath_frontdoor import pilot_key_python_only  # noqa: E402
from trusted_router.storage_codec import json_body  # noqa: E402
from trusted_router.storage_gcp_counter_dml import (  # noqa: E402
    EXCLUSIVE_SCAN_HINT,
    reserve_key,
    reserve_key_statement,
)
from trusted_router.storage_gcp_counters import (  # noqa: E402
    KEY_LIMIT_TABLE,
    MAX_KEY_USAGE_SHARDS,
    key_usage_shard_count,
)
from trusted_router.storage_models import ApiKey, decode_auth_record  # noqa: E402

OUTPUT = ROOT / "fastpath" / "testdata" / "key_cap_vectors_v1.json"
GATEWAY = ROOT / "src" / "trusted_router" / "routes" / "internal" / "gateway.py"
STORAGE_GCP = ROOT / "src" / "trusted_router" / "storage_gcp.py"
AUTHORIZE = ROOT / "src" / "trusted_router" / "storage_gcp_authorize.py"

# keycap.Factor: the edge answers only when the room is this many holds.
FACTOR = 10
INT64_MIN, INT64_MAX = -(2**63), 2**63 - 1
SYNTHETIC_HASH = "kh_synthetic_cap_0001"

# The rule for a capped key, as the source states it today.
PINNED_SOURCE = {
    # The route reserves on the key unless it has no lifetime cap.
    "gateway._authorize_gateway_sync_impl: skip_key_limit=": (
        "api_key.limit_microdollars is None and (not api_key.budget_strict)"
    ),
    "gateway._authorize_gateway_sync_impl: speculate_key_limit=": (
        "api_key.limit_microdollars is not None and (has_credit_candidate or api_key.include_byok_in_limit)"
    ),
    # Python's own pilot leases no capped key, under any mode: only the edge
    # answers one without a key hold.
    "gateway._authorize_gateway_sync_impl: key_capped=": (
        "_fastpath.pilot_key_capped(settings.fastpath_pilot_key_windows, api_key)"
    ),
    # The key's hold is the estimate, never the credit reservation.
    "storage_gcp_authorize.authorize_atomic: key_hold =": "estimate if key_result == KEY_ACCEPTED else 0",
    # A leased settle releases no key hold and books the charge.
    "storage_gcp.typed_finalize_leased_result: key_release =": (
        "{'reservation_id': authorization.credit_reservation_id, 'key_hash': authorization.key_hash, "
        "'key_reserved_micro': 0, 'key_shard': key_shard}"
    ),
}

COLUMNS = ("key_hash", "shard", "limit_micro", "usage", "byok_usage", "reserved", "include_byok")
PARAM_TYPES = types.SimpleNamespace(STRING="STRING", INT64="INT64", BOOL="BOOL")


def _function(path: Path, name: str) -> ast.FunctionDef:
    found = [node for node in ast.walk(ast.parse(path.read_text()))
             if isinstance(node, ast.FunctionDef) and node.name == name]
    assert len(found) == 1, (path, name, len(found))
    return found[0]


def _assigned(function: ast.FunctionDef, target: str) -> list[str]:
    return [ast.unparse(node.value) for node in ast.walk(function) if isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == target for t in node.targets)]


def source_rule() -> dict[str, str]:
    """The pinned expressions as the source states them now."""
    route = _function(GATEWAY, "_authorize_gateway_sync_impl")
    keywords: dict[str, list[str]] = {"skip_key_limit": [], "speculate_key_limit": [], "key_capped": []}
    for node in ast.walk(route):
        if isinstance(node, ast.keyword) and node.arg in keywords:
            keywords[node.arg].append(ast.unparse(node.value))
    found = {
        "gateway._authorize_gateway_sync_impl: skip_key_limit=": keywords["skip_key_limit"],
        "gateway._authorize_gateway_sync_impl: speculate_key_limit=": keywords["speculate_key_limit"],
        "gateway._authorize_gateway_sync_impl: key_capped=": keywords["key_capped"],
        "storage_gcp_authorize.authorize_atomic: key_hold =": _assigned(
            _function(AUTHORIZE, "authorize_atomic"), "key_hold"),
        "storage_gcp.typed_finalize_leased_result: key_release =": _assigned(
            _function(STORAGE_GCP, "typed_finalize_leased_result"), "key_release"),
    }
    for name, values in found.items():
        assert len(values) == 1, (name, values)
    return {name: values[0] for name, values in found.items()}


# ---------------------------------------------------------------- python


def _scratch_table(row: dict[str, Any] | None) -> sqlite3.Connection:
    """An in-memory SQLite table of the key-limit table's name and the
    columns the reserve reads, holding the one row given (or none): where
    the statements below run. Arithmetic evidence only, not a model of
    Spanner's locking; nothing here reaches a database of ours."""
    connection = sqlite3.connect(":memory:")
    connection.create_function("IF", 3, lambda condition, yes, no: yes if condition else no)
    connection.execute(f"CREATE TABLE {KEY_LIMIT_TABLE} ({', '.join(COLUMNS)})")
    if row is not None:
        connection.execute(
            f"INSERT INTO {KEY_LIMIT_TABLE} VALUES ({', '.join('?' for _ in COLUMNS)})",  # noqa: S608
            (SYNTHETIC_HASH, *(row[column] for column in COLUMNS[1:])),
        )
    return connection


class _RowTransaction:
    """A transaction over one scratch row (or none): it runs what reserve_key
    gives it, the reserve statement and the read that classifies a refusal,
    as given."""

    def __init__(self, row: dict[str, Any] | None) -> None:
        self.row = row

    def _run(self, sql: str, params: dict[str, Any]) -> tuple[int, list[tuple[Any, ...]]]:
        connection = _scratch_table(self.row)
        try:
            cursor = connection.execute(sql.removeprefix(EXCLUSIVE_SCAN_HINT), params)
            return cursor.rowcount, cursor.fetchall()
        finally:
            connection.close()

    def execute_update(self, sql: str, params: dict[str, Any], param_types: dict[str, Any]) -> int:
        assert set(params) == set(param_types) == {"est", "kh", "shard", "is_byok"}, params
        return self._run(sql, params)[0]

    def execute_sql(self, sql: str, params: dict[str, Any], param_types: dict[str, Any]) -> list[tuple[Any, ...]]:
        assert sql.lstrip().upper().startswith("SELECT "), sql
        return self._run(sql, params)[1]


def _int64(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and INT64_MIN <= value <= INT64_MAX


def _rows_overflow(rows: list[dict[str, Any]]) -> bool:
    """Whether a sum the statement or the edge makes over the rows leaves
    int64: the statement's left-to-right difference on a row, or the rows'
    limits added up."""
    total = 0
    for row in rows:
        values = [row["limit_micro"], row["usage"], row["byok_usage"], row["reserved"]]
        if any(value is None for value in values):
            continue
        total += values[0]
        left = values[0] - values[1]
        steps = [total, left]
        if row["include_byok"]:
            left -= values[2]
            steps.append(left)
        steps.append(left - values[3])
        if not all(_int64(step) for step in steps):
            return True
    return False


def _python(shards: int, rows: list[dict[str, Any]], hold: int, pending: int) -> dict[str, Any]:
    by_shard = {row["shard"]: row for row in rows}
    if _rows_overflow(rows):
        return {"reserve": "not_run", "tenfold": "not_run", "need": "not_run"}

    def answers(amount: int) -> list[str] | str:
        # An amount past int64 is one the statement cannot be given.
        if not _int64(amount) or amount < 0:
            return "not_run"
        return [
            reserve_key(_RowTransaction(by_shard.get(shard)), PARAM_TYPES, SYNTHETIC_HASH, amount, is_byok=False,
                        shard=shard)
            for shard in range(max(shards, 0))
        ]

    tenfold = answers(hold * FACTOR)
    # The pending sum on top of ten holds; a negative one is no sum of
    # estimates, and nothing is asked for it.
    need = "not_run" if pending < 0 or tenfold == "not_run" else answers(hold * FACTOR + pending)
    return {"reserve": answers(hold), "tenfold": tenfold, "need": need}


# ------------------------------------------------------------------ edge


def _accepted(answers: Any) -> bool:
    return isinstance(answers, list) and all(answer == "accepted" for answer in answers)


def _edge(limit: Any, shards: int, rows: list[dict[str, Any]], hold: int, pending: int,
          python: dict[str, Any]) -> str:
    """keycap.Check's expected outcome, the edge's own rules in its
    order: the rows it reads, a row with no limit, a sum over the rows that
    overflows, limits that do not add up to the cap, a need that overflows,
    and then the statement's own answers, tenfold and for the need."""
    if not _int64(shards) or not 1 <= shards <= MAX_KEY_USAGE_SHARDS or len(rows) != shards \
            or not _int64(limit) or limit < 0 or hold < 0 or pending < 0:
        return "pass:key_cap.rows"
    if [row["shard"] for row in rows] != list(range(shards)):
        return "pass:key_cap.rows"
    for row in rows:
        counters = (row["usage"], row["byok_usage"], row["reserved"])
        if any(value is None or value < 0 for value in counters) or row["include_byok"] is None \
                or row["include_byok"] != rows[0]["include_byok"] \
                or (row["limit_micro"] is not None and row["limit_micro"] < 0):
            return "pass:key_cap.rows"
    if any(row["limit_micro"] is None for row in rows):
        return "pass:key_cap.config_drift"
    if python["reserve"] == "not_run":
        return "pass:key_cap.overflow"
    if sum(row["limit_micro"] for row in rows) != limit:
        return "pass:key_cap.config_drift"
    if python["tenfold"] == "not_run" or python["need"] == "not_run":
        return "pass:key_cap.overflow"
    if not _accepted(python["tenfold"]):
        return "pass:key_cap.near"
    if not _accepted(python["need"]):
        return "pass:key_cap.busy"
    return "admit"


def decide_case(name: str, labels: tuple[str, ...], *, limit: Any, rows: list[dict[str, Any]], hold: int,
                shards: int | None = None, pending: int = 0) -> dict[str, Any]:
    shards = len(rows) if shards is None else shards
    python = _python(shards, rows, hold, pending)
    edge = _edge(limit, shards, rows, hold, pending, python)
    if edge == "admit":
        # Where the edge answers, Python's reserve takes the request's own
        # hold from whichever row it tries.
        assert set(python["reserve"]) == {"accepted"}, (name, python)
    if pending == 0:
        assert python["need"] == python["tenfold"], (name, python)
    outcome = "admit" if edge == "admit" else edge.removeprefix("pass:key_cap.")
    if pending:
        labels = (*labels, "pending")
    return {
        "name": name, "labels": sorted({*labels, outcome}), "limit": limit, "usage_shard_count": shards,
        "rows": rows, "hold": hold, "pending": pending, "python": python, "edge": edge,
    }


def _row(shard: int, limit_micro: Any, usage: Any = 0, *, byok_usage: Any = 0, reserved: Any = 0,
         include_byok: Any = True) -> dict[str, Any]:
    return {"shard": shard, "limit_micro": limit_micro, "usage": usage, "byok_usage": byok_usage,
            "reserved": reserved, "include_byok": include_byok}


def named_decide_cases() -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []

    def add(name: str, labels: tuple[str, ...], **kwargs: Any) -> None:
        cases.append(decide_case(name, labels, **kwargs))

    cap = 10_000_000
    # One row: the room against ten holds, each side of the line.
    add("fresh_key", ("single_shard",), limit=cap, rows=[_row(0, cap)], hold=1_000)
    add("exactly_ten_holds", ("single_shard", "exact_room"), limit=cap, rows=[_row(0, cap, cap - 10_000)],
        hold=1_000)
    add("one_under_ten_holds", ("single_shard", "under_by_one"), limit=cap, rows=[_row(0, cap, cap - 9_999)],
        hold=1_000)
    add("room_for_one_hold_only", ("single_shard", "python_admits_edge_passes"), limit=cap,
        rows=[_row(0, cap, cap - 1_000)], hold=1_000)
    add("one_under_one_hold", ("single_shard",), limit=cap, rows=[_row(0, cap, cap - 999)], hold=1_000)
    add("spent", ("single_shard", "exhausted"), limit=cap, rows=[_row(0, cap, cap)], hold=1_000)
    add("overshot", ("single_shard", "exhausted", "negative_room"), limit=cap, rows=[_row(0, cap, cap + 5_000)],
        hold=1_000)
    add("zero_hold_with_room", ("single_shard", "zero_hold"), limit=cap, rows=[_row(0, cap, cap)], hold=0)
    add("zero_hold_overshot", ("single_shard", "zero_hold", "negative_room"), limit=cap,
        rows=[_row(0, cap, cap + 1)], hold=0)
    add("zero_cap", ("single_shard", "zero_limit"), limit=0, rows=[_row(0, 0)], hold=1)
    add("zero_cap_zero_hold", ("single_shard", "zero_limit", "zero_hold"), limit=0, rows=[_row(0, 0)], hold=0)
    # Python's in-flight key holds count against the room.
    add("holds_leave_ten", ("single_shard", "reserved"), limit=cap, rows=[_row(0, cap, 4_000_000, reserved=5_990_000)],
        hold=1_000)
    add("holds_leave_under_ten", ("single_shard", "reserved"), limit=cap,
        rows=[_row(0, cap, 4_000_000, reserved=5_990_001)], hold=1_000)
    # BYOK usage counts exactly when the row's include_byok says so.
    add("byok_counted", ("single_shard", "include_byok"), limit=cap,
        rows=[_row(0, cap, 1_000_000, byok_usage=8_995_000)], hold=1_000)
    add("byok_counted_with_room", ("single_shard", "include_byok"), limit=cap,
        rows=[_row(0, cap, 1_000_000, byok_usage=8_990_000)], hold=1_000)
    add("byok_excluded", ("single_shard", "exclude_byok"), limit=cap,
        rows=[_row(0, cap, 1_000_000, byok_usage=8_995_000, include_byok=False)], hold=1_000)
    add("byok_excluded_past_the_cap", ("single_shard", "exclude_byok"), limit=cap,
        rows=[_row(0, cap, 0, byok_usage=3 * cap, include_byok=False)], hold=1_000)
    # Several rows: every row must hold ten.
    add("two_shards_fresh", ("multi_shard",), limit=cap, rows=[_row(0, cap // 2), _row(1, cap // 2)], hold=1_000)
    add("two_shards_one_low", ("multi_shard", "one_shard_low"), limit=cap,
        rows=[_row(0, cap // 2, cap // 2 - 9_999), _row(1, cap // 2)], hold=1_000)
    add("two_shards_one_spent", ("multi_shard", "one_shard_low", "python_admits_edge_passes"), limit=cap,
        rows=[_row(0, cap // 2), _row(1, cap // 2, cap // 2)], hold=1_000)
    add("two_shards_one_overshot", ("multi_shard", "one_shard_low", "negative_room"), limit=cap,
        rows=[_row(0, cap // 2, cap // 2 + 70_000), _row(1, cap // 2)], hold=1_000)
    add("four_shards_uneven_limits", ("multi_shard", "uneven_limits"), limit=cap,
        rows=[_row(0, 7_000_000, 6_900_000), _row(1, 1_000_000, 900_000), _row(2, 1_000_000, 900_000),
              _row(3, 1_000_000, 900_000)], hold=10_000)
    add("four_shards_uneven_one_under", ("multi_shard", "uneven_limits", "one_shard_low"), limit=cap,
        rows=[_row(0, 7_000_000, 6_900_000), _row(1, 1_000_000, 900_001), _row(2, 1_000_000, 900_000),
              _row(3, 1_000_000, 900_000)], hold=10_000)
    add("sixty_four_shards", ("multi_shard", "max_shards"), limit=64 * 1_000_000,
        rows=[_row(shard, 1_000_000) for shard in range(64)], hold=1_000)
    # The cap moved since the edge read the key, or the rows are not the
    # cap's: drift.
    add("cap_lowered", ("single_shard", "config_drift_sum"), limit=cap, rows=[_row(0, cap // 2)], hold=1_000)
    add("cap_raised", ("single_shard", "config_drift_sum"), limit=cap, rows=[_row(0, cap * 2)], hold=1_000)
    add("cap_removed", ("single_shard", "config_drift_null"), limit=cap, rows=[_row(0, None)], hold=1_000)
    add("one_shard_uncapped", ("multi_shard", "config_drift_null"), limit=cap,
        rows=[_row(0, cap), _row(1, None)], hold=1_000)
    add("two_shards_sum_differs", ("multi_shard", "config_drift_sum"), limit=cap,
        rows=[_row(0, cap // 2), _row(1, cap // 2 + 1)], hold=1_000)
    # Rows the edge does not read.
    add("no_rows", ("no_rows",), limit=cap, rows=[], hold=1_000, shards=1)
    add("a_shard_missing", ("multi_shard", "incomplete_shards"), limit=cap, rows=[_row(0, cap // 2)], hold=1_000,
        shards=2)
    add("the_shards_grew", ("multi_shard", "incomplete_shards"), limit=cap,
        rows=[_row(0, cap // 2), _row(1, cap // 2)], hold=1_000, shards=1)
    add("shard_one_alone", ("incomplete_shards",), limit=cap, rows=[_row(1, cap)], hold=1_000, shards=1)
    add("shard_count_zero", ("shard_count_invalid",), limit=cap, rows=[], hold=1_000, shards=0)
    add("shard_count_sixty_five", ("shard_count_invalid",), limit=65 * 1_000,
        rows=[_row(shard, 1_000) for shard in range(65)], hold=1)
    add("null_usage", ("malformed_row",), limit=cap, rows=[_row(0, cap, None)], hold=1_000)
    add("null_reserved", ("malformed_row",), limit=cap, rows=[_row(0, cap, reserved=None)], hold=1_000)
    add("null_byok_usage", ("malformed_row",), limit=cap, rows=[_row(0, cap, byok_usage=None)], hold=1_000)
    add("null_include_byok", ("malformed_row",), limit=cap, rows=[_row(0, cap, include_byok=None)], hold=1_000)
    add("negative_usage", ("malformed_row",), limit=cap, rows=[_row(0, cap, -1)], hold=1_000)
    add("negative_reserved", ("malformed_row",), limit=cap, rows=[_row(0, cap, reserved=-1)], hold=1_000)
    add("negative_row_limit", ("malformed_row",), limit=cap, rows=[_row(0, cap + 1), _row(1, -1)], hold=1_000)
    add("include_byok_disagrees", ("multi_shard", "malformed_row"), limit=cap,
        rows=[_row(0, cap // 2), _row(1, cap // 2, include_byok=False)], hold=1_000)
    add("negative_cap", ("malformed_row",), limit=-1, rows=[_row(0, -1)], hold=1)
    # int64's edges.
    add("hold_times_ten_overflows", ("int64_edge",), limit=INT64_MAX, rows=[_row(0, INT64_MAX)],
        hold=INT64_MAX // FACTOR + 1)
    add("largest_hold", ("int64_edge",), limit=INT64_MAX, rows=[_row(0, INT64_MAX)], hold=INT64_MAX // FACTOR)
    add("limits_sum_overflows", ("int64_edge", "multi_shard"), limit=INT64_MAX,
        rows=[_row(0, INT64_MAX), _row(1, 1)], hold=1)
    add("largest_cap_spent", ("int64_edge",), limit=INT64_MAX, rows=[_row(0, INT64_MAX, INT64_MAX)], hold=1)
    add("room_below_int64", ("int64_edge",), limit=1, rows=[_row(0, 1, INT64_MAX, reserved=INT64_MAX)], hold=1)
    # What the answering node answered on the key lately (pending) is on top
    # of the ten holds: enough room for both admits, room for the ten holds
    # alone is busy, and under ten holds is near whatever is pending.
    add("pending_fits_exactly", ("single_shard", "exact_room"), limit=cap, rows=[_row(0, cap, cap - 20_000)],
        hold=1_000, pending=10_000)
    add("pending_one_over", ("single_shard", "under_by_one"), limit=cap, rows=[_row(0, cap, cap - 20_000)],
        hold=1_000, pending=10_001)
    add("pending_second_of_a_burst", ("single_shard",), limit=cap, rows=[_row(0, cap, cap - 10_000)], hold=1_000,
        pending=1_000)
    add("pending_eleventh_of_a_burst", ("single_shard", "exact_room"), limit=cap, rows=[_row(0, cap, cap - 20_000)],
        hold=1_000, pending=10 * 1_000)
    add("pending_twelfth_of_a_burst", ("single_shard",), limit=cap, rows=[_row(0, cap, cap - 20_000)], hold=1_000,
        pending=11 * 1_000)
    add("pending_under_ten_holds_is_near", ("single_shard",), limit=cap, rows=[_row(0, cap, cap - 9_999)],
        hold=1_000, pending=5)
    add("pending_past_the_cap_is_near", ("single_shard", "negative_room"), limit=cap,
        rows=[_row(0, cap, cap + 5_000)], hold=1_000, pending=1_000_000)
    add("pending_beside_python_holds", ("single_shard", "reserved"), limit=cap,
        rows=[_row(0, cap, 4_000_000, reserved=5_980_000)], hold=1_000, pending=10_000)
    add("pending_beside_python_holds_one_over", ("single_shard", "reserved"), limit=cap,
        rows=[_row(0, cap, 4_000_000, reserved=5_980_001)], hold=1_000, pending=10_000)
    add("pending_two_shards_least_row", ("multi_shard", "exact_room"), limit=cap,
        rows=[_row(0, cap // 2), _row(1, cap // 2, cap // 2 - 11_000)], hold=1_000, pending=1_000)
    add("pending_two_shards_least_row_one_over", ("multi_shard", "one_shard_low"), limit=cap,
        rows=[_row(0, cap // 2), _row(1, cap // 2, cap // 2 - 11_000)], hold=1_000, pending=1_001)
    add("pending_zero_hold_fits", ("single_shard", "zero_hold"), limit=cap, rows=[_row(0, cap, cap - 5)], hold=0,
        pending=5)
    add("pending_zero_hold_one_over", ("single_shard", "zero_hold"), limit=cap, rows=[_row(0, cap, cap - 5)],
        hold=0, pending=6)
    add("pending_negative", ("malformed_row",), limit=cap, rows=[_row(0, cap)], hold=1_000, pending=-1)
    add("pending_rows_in_doubt", ("no_rows",), limit=cap, rows=[], hold=1_000, shards=1, pending=5)
    add("pending_cap_lowered", ("single_shard", "config_drift_sum"), limit=cap, rows=[_row(0, cap // 2)],
        hold=1_000, pending=5)
    add("pending_need_overflows", ("int64_edge",), limit=INT64_MAX, rows=[_row(0, INT64_MAX)],
        hold=INT64_MAX // FACTOR, pending=8)
    add("pending_largest_need", ("int64_edge",), limit=INT64_MAX, rows=[_row(0, INT64_MAX)],
        hold=INT64_MAX // FACTOR, pending=7)
    add("pending_at_int64_max", ("int64_edge",), limit=INT64_MAX, rows=[_row(0, INT64_MAX)], hold=1,
        pending=INT64_MAX)
    return cases


def random_decide_cases() -> list[dict[str, Any]]:
    rng = random.Random(20261202)  # noqa: S311 - seeded test vectors, not security
    # The pending sums are drawn apart, so the rows of a case do not move
    # with them.
    pending_rng = random.Random(20261203)  # noqa: S311 - seeded test vectors, not security
    cases: list[dict[str, Any]] = []
    for i in range(300):
        shards = rng.choice([1, 1, 1, 2, 3, 4, 16])
        scale = rng.choice([10_000, 1_000_000, 500_000_000])
        include = rng.random() < 0.7
        limits = [rng.randint(0, scale) for _ in range(shards)]
        rows = []
        for shard in range(shards):
            usage = rng.randint(0, limits[shard] + (scale // 50 if rng.random() < 0.1 else 0))
            rows.append(_row(
                shard, limits[shard] if rng.random() < 0.98 else None, usage,
                byok_usage=rng.choice([0, 0, rng.randint(0, scale // 4)]),
                reserved=rng.choice([0, 0, rng.randint(0, scale // 10)]),
                include_byok=include if rng.random() < 0.98 else not include,
            ))
        limit = sum(limits) if rng.random() < 0.95 else rng.randint(0, scale * shards)
        if rng.random() < 0.03 and rows:
            rows.pop(rng.randrange(len(rows)))
        hold = rng.choice([0, rng.randint(0, scale // 5), rng.randint(0, scale // 200 + 1), rng.randint(0, 50)])
        pending = pending_rng.choice([0, 0, pending_rng.randint(0, scale // 4), pending_rng.randint(0, 10 * hold + 1)])
        cases.append(decide_case(f"random_{i:03d}", ("random",), limit=limit, rows=rows, hold=hold, shards=shards,
                                 pending=pending))
    return cases


# ----------------------------------------------------------------- facts

# A field the body leaves out, unlike null.
ABSENT = object()


class Raw(str):
    """A JSON value written into a body verbatim (``5.0``, ``1e3``)."""


def _facts_key() -> ApiKey:
    return ApiKey(
        hash=SYNTHETIC_HASH, salt="salt-synthetic",
        secret_hash="secret-hash-synthetic",  # noqa: S106 - synthetic test vector, no credential
        lookup_hash="lh_synthetic_cap_0001", name="synthetic key", label="synthetic-cap-0001",
        workspace_id="ws_synthetic_0001", creator_user_id="user_synthetic_0001",
        created_at="2026-01-01T00:00:00Z",
    )


def _body(**fields: Any) -> str:
    """A stored api_key body: the synthetic key as production stores it
    (``storage_codec.json_body``), with ``fields`` replaced, added, or left
    out (ABSENT); a Raw value is written verbatim."""
    data = json.loads(json_body(_facts_key()))
    raws: dict[str, str] = {}
    for name, value in fields.items():
        if value is ABSENT:
            data.pop(name, None)
        elif isinstance(value, Raw):
            marker = f"raw-{len(raws)}"
            raws[marker] = str(value)
            data[name] = marker
        else:
            data[name] = value
    text = json.dumps(data, sort_keys=True, separators=(",", ":"))
    for marker, value in raws.items():
        text = text.replace(json.dumps(marker), value)
    return text


WINDOW_FIELDS = ("limit_daily_microdollars", "limit_weekly_microdollars", "limit_monthly_microdollars")


def _python_facts(body: str) -> dict[str, Any]:
    """Python's reading of the body, as the route reads it: whether the
    authorize reserves on the key (the negation of its skip_key_limit),
    whether the key is strict, and whether Python admits it alone
    (``pilot_key_python_only``, which keeps it off a lease)."""
    try:
        key = decode_auth_record(body, ApiKey)
        shards = key_usage_shard_count(key)
    except (TypeError, ValueError, OverflowError) as exc:
        return {"error": type(exc).__name__}
    capped = key.limit_microdollars is not None
    return {"error": None, "capped": capped, "strict": bool(key.budget_strict),
            "key_hold": capped or bool(key.budget_strict), "shards": shards,
            "python_only": pilot_key_python_only(key)}


def _go_facts(body: str) -> str | dict[str, Any]:
    """gwstate.ParseKey's expected reading of a key with a lifetime limit set,
    the edge's own rule: its Cap when the limit is a JSON integer from 0 to
    int64's largest, the key is not strict, and its windows are ones Go
    reads; else "key_limit", today's reason, whatever the windows say. A key
    carrying python_admission_only true is "key_limit" with a limit or
    without one. "uncapped" is a key with no lifetime limit, "key_shape:<field>"
    one whose earlier fields Go does not read (python_admission_only anything
    but a JSON bool among them)."""
    data = json.loads(body)
    strict = data.get("budget_strict", False)
    if not isinstance(strict, bool):
        return "key_shape:budget_strict"
    python_only = data.get("python_admission_only", False)
    if not isinstance(python_only, bool):
        return "key_shape:python_admission_only"
    shards = data.get("usage_shard_count", 1)
    if "usage_shard_count" in data and (not _int64(shards) or not 1 <= shards <= MAX_KEY_USAGE_SHARDS):
        return "key_shape:usage_shard_count"
    limit = data.get("limit_microdollars")
    if python_only:
        return "key_limit"
    if limit is None:
        return "uncapped"
    if not _int64(limit) or limit < 0 or strict:
        return "key_limit"
    windows = [data.get(field) for field in WINDOW_FIELDS]
    if any(value is not None and not _int64(value) for value in windows):
        return "key_limit"
    windowed = any(value is not None for value in windows)
    if windowed and not isinstance(data.get("budget_alert_only", False), bool):
        return "key_limit"
    return {"limit": limit, "shards": shards, "windows": windowed}


def facts_case(name: str, labels: tuple[str, ...] = (), **fields: Any) -> dict[str, Any]:
    body = _body(**fields)
    python = _python_facts(body)
    go = _go_facts(body)
    if isinstance(go, dict):
        # Where Go reads a cap, Python's route reserves on the key for it,
        # the key is not strict, and the two read one shard count.
        assert python["error"] is None and python["capped"] and not python["strict"], (name, python)
        assert not python["python_only"], (name, python)
        assert python["shards"] == go["shards"], (name, python, go)
    outcome = "cap" if isinstance(go, dict) else go.split(":")[0]
    return {"name": name, "labels": sorted({*labels, outcome}), "body": body, "python": python, "go": go}


def facts_cases() -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []

    def add(name: str, labels: tuple[str, ...] = (), **fields: Any) -> None:
        cases.append(facts_case(name, labels, **fields))

    add("no_limit", ("null",))
    add("limit_null", ("null",), limit_microdollars=None)
    add("limit_absent", ("absent",), limit_microdollars=ABSENT)
    add("limit_integer", ("integer",), limit_microdollars=10_000_000)
    add("limit_zero", ("integer", "zero_limit"), limit_microdollars=0)
    add("limit_int64_max", ("integer", "int64_edge"), limit_microdollars=INT64_MAX)
    add("limit_past_int64", ("int64_edge",), limit_microdollars=INT64_MAX + 1)
    add("limit_negative", ("negative",), limit_microdollars=-1)
    add("limit_float", ("float",), limit_microdollars=Raw("10000000.0"))
    add("limit_exponent", ("float",), limit_microdollars=Raw("1e7"))
    add("limit_string", ("string",), limit_microdollars="10000000")
    add("limit_true", ("bool",), limit_microdollars=True)
    add("limit_false", ("bool",), limit_microdollars=False)
    add("limit_list", ("other_type",), limit_microdollars=[1])
    # Strict keys with a cap stay on Python.
    add("strict_with_limit", ("strict",), limit_microdollars=10_000_000, budget_strict=True)
    add("strict_no_limit", ("strict",), budget_strict=True)
    add("strict_as_string", ("strict",), limit_microdollars=10_000_000, budget_strict="true")
    # The shard count.
    add("limit_two_shards", ("integer", "multi_shard"), limit_microdollars=10_000_000, usage_shard_count=2)
    add("limit_sixty_four_shards", ("integer", "multi_shard"), limit_microdollars=10_000_000, usage_shard_count=64)
    add("limit_sixty_five_shards", ("shard_count_invalid",), limit_microdollars=10_000_000, usage_shard_count=65)
    add("limit_zero_shards", ("shard_count_invalid",), limit_microdollars=10_000_000, usage_shard_count=0)
    # A cap with windows: both are read, or the key stays key_limit.
    add("limit_and_daily", ("integer", "windows"), limit_microdollars=10_000_000, limit_daily_microdollars=1_000)
    add("limit_and_all_windows", ("integer", "windows"), limit_microdollars=10_000_000,
        limit_daily_microdollars=1, limit_weekly_microdollars=2, limit_monthly_microdollars=3)
    add("limit_and_alert_only_window", ("integer", "windows", "alert_only"), limit_microdollars=10_000_000,
        limit_monthly_microdollars=5, budget_alert_only=True)
    add("limit_and_alert_only_no_window", ("integer", "alert_only"), limit_microdollars=10_000_000,
        budget_alert_only=True)
    add("limit_and_alert_only_string_no_window", ("integer", "alert_only"), limit_microdollars=10_000_000,
        budget_alert_only="yes")
    add("limit_and_float_window", ("windows", "float"), limit_microdollars=10_000_000,
        limit_weekly_microdollars=Raw("2.5"))
    add("limit_and_string_window", ("windows", "string"), limit_microdollars=10_000_000,
        limit_daily_microdollars="5")
    add("limit_and_window_alert_only_string", ("windows", "alert_only"), limit_microdollars=10_000_000,
        limit_daily_microdollars=5, budget_alert_only="yes")
    # include_byok_in_limit decides nothing at the edge: the row's
    # include_byok is what Python's reserve and the edge's check read.
    add("limit_byok_excluded", ("integer", "exclude_byok"), limit_microdollars=10_000_000,
        include_byok_in_limit=False)
    add("limit_byok_as_string", ("integer", "exclude_byok"), limit_microdollars=10_000_000,
        include_byok_in_limit="no")
    # python_admission_only: true keeps the key on Python, capped or not;
    # false or absent leaves it as it was; anything else Go does not read.
    add("python_only_with_limit", ("python_only",), limit_microdollars=10_000_000, python_admission_only=True)
    add("python_only_no_limit", ("python_only",), python_admission_only=True)
    add("python_only_with_limit_and_window", ("python_only", "windows"), limit_microdollars=10_000_000,
        limit_daily_microdollars=1_000, python_admission_only=True)
    add("python_only_two_shards", ("python_only", "multi_shard"), limit_microdollars=10_000_000,
        usage_shard_count=2, python_admission_only=True)
    add("python_only_chat_member_key", ("python_only",), limit_microdollars=5_000_000,
        include_byok_in_limit=True, expires_at="2026-12-03T12:00:00Z", python_admission_only=True)
    add("python_only_false", ("integer", "python_only"), limit_microdollars=10_000_000,
        python_admission_only=False)
    add("python_only_absent", ("integer", "python_only"), limit_microdollars=10_000_000,
        python_admission_only=ABSENT)
    add("python_only_null", ("python_only",), limit_microdollars=10_000_000, python_admission_only=None)
    add("python_only_string", ("python_only",), limit_microdollars=10_000_000, python_admission_only="true")
    add("python_only_number", ("python_only",), limit_microdollars=10_000_000, python_admission_only=1)
    add("python_only_list", ("python_only",), limit_microdollars=10_000_000, python_admission_only=[True])
    return cases


# ------------------------------------------------------------------ file


def vectors() -> dict[str, Any]:
    rule = source_rule()
    assert rule == PINNED_SOURCE, (
        "Python's rule for a capped key changed: update the vectors, fastpath/internal/keycap and "
        f"docs/design/fast-admission-e2-soft-caps.md with it: {rule}"
    )
    statement, _params, _types = reserve_key_statement(PARAM_TYPES, SYNTHETIC_HASH, 1, is_byok=False, exclusive=False)
    return {
        "generator": "scripts/fastpath/key_cap_vectors.py",
        "factor": FACTOR,
        "max_shards": MAX_KEY_USAGE_SHARDS,
        "reserve_statement": statement,
        "pinned_source": PINNED_SOURCE,
        "decide": named_decide_cases() + random_decide_cases(),
        "facts": facts_cases(),
    }


def render() -> str:
    """The file's text: one case a line, so a change shows as the cases it changes."""
    v = vectors()

    def lines(cases: list[dict[str, Any]]) -> str:
        return ",\n  ".join(json.dumps(c, sort_keys=True, separators=(",", ":")) for c in cases)

    return (
        "{\"generator\": " + json.dumps(v["generator"]) + ",\n"
        + " \"factor\": " + json.dumps(v["factor"]) + ",\n"
        + " \"max_shards\": " + json.dumps(v["max_shards"]) + ",\n"
        + " \"reserve_statement\": " + json.dumps(v["reserve_statement"]) + ",\n"
        + " \"pinned_source\": " + json.dumps(v["pinned_source"], sort_keys=True) + ",\n"
        + " \"decide\": [\n  " + lines(v["decide"]) + "\n ],\n"
        + " \"facts\": [\n  " + lines(v["facts"]) + "\n ]}\n"
    )


if __name__ == "__main__":
    if sys.argv[1:] == ["--print"]:
        sys.stdout.write(render())
    else:
        OUTPUT.write_text(render())
        print(f"wrote {OUTPUT.relative_to(ROOT)}")
