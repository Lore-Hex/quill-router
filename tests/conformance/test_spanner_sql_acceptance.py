"""Production SQL acceptance by the native GoogleSQL server, never the Python fake.

Missing opt-in skips the server cases with an explicit reason; the completeness,
parameter-binding and builder-coverage guards always run, including on laptops.
The only SQL accommodation is the DDL-derived null-filtered-index hint.
"""
from __future__ import annotations

import json
import re
import sys
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
from google.cloud.spanner_v1 import param_types as pt

from tests.conformance.spanner_emulator import (
    NULL_FILTERED_HINT,
    NULL_FILTERED_INDEXES,
    emulator_sql,
    names_null_filtered_index,
    sql_code,
)
from tests.conformance.spanner_sql_builders import Capture, SQLCase, builder_cases
from tests.conformance.spanner_sql_inventory import (
    assert_complete,
    builders,
    discover,
    evaluate,
    load_manifest,
    parameter_types,
    typed_parameters,
)
from trusted_router import sealed_budget

pytestmark = pytest.mark.xdist_group("conformance-spanner-emulator")

_BUDGET = sealed_budget.Budget("a" * 64, "b" * 64, "c" * 64, "batch_" + "d" * 32, 2, 7)


def _budget_parent(held=0):
    return (
        "INSERT INTO tr_sealed_budget "
        "(run_id, authority, owner, limit_micro, per_item_maximum, held_micro, enabled, opens, expires) "
        "VALUES (@run_id, @authority, @owner, 14, @maximum, @held, TRUE, "
        "TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 1 DAY), "
        "TIMESTAMP_ADD(CURRENT_TIMESTAMP(), INTERVAL 1 DAY))",
        {"run_id": _BUDGET.run_id, "authority": _BUDGET.authority, "owner": _BUDGET.owner,
         "maximum": _BUDGET.per_item_maximum, "held": held},
        {"run_id": pt.STRING, "authority": pt.STRING, "owner": pt.STRING,
         "maximum": pt.INT64, "held": pt.INT64},
    )


def _sealed_cases():
    class CaptureReservation(Capture):
        def execute_update(self, sql, *, params, param_types):
            super().execute_update(sql, params=params, param_types=param_types)
            return 1  # Capture the dependent exposure INSERT as well.

    capture = CaptureReservation()
    sealed_budget.reserve(capture, pt, _BUDGET)
    sealed_budget.covered(capture, pt, _BUDGET, active=False)
    sealed_budget.covered(capture, pt, _BUDGET, active=True)
    update, insert, historical, active = capture.statements
    assert active[0] != historical[0]
    return {
        "reserve": (update, [_budget_parent()], [1]),
        "exposure": (insert, [_budget_parent(14)], [1]),
        "historical": (historical, [_budget_parent(14), insert], None),
        "active": (active, [_budget_parent(14), insert], None),
    }


def _held_start_case(budget=_BUDGET):
    from datetime import UTC, datetime, timedelta

    from trusted_router.sealed_start import Hold, start_held

    hold = Hold(
        reservation="sbc-" + "1" * 32, authorization="auth-example", workspace="example",
        account="e" * 64, run_id=budget.run_id, reference="f" * 64,
        fingerprint="3" * 64, commitment="4" * 64, model_id="example-model",
        provider="example-provider", maximum=budget.per_item_maximum,
    )
    until = datetime.now(UTC) + timedelta(hours=1)
    capture = Capture()
    assert start_held(capture, pt, hold=hold, until=until) is None
    statement, = capture.statements

    def seed(sql, **values):
        types = {name: pt.INT64 if type(v) is int else pt.STRING for name, v in values.items()}
        return sql, values, types

    credit = seed(
        "INSERT INTO tr_credit_balance (workspace_id, shard, total_credits, reserved) "
        "VALUES (@ws, 0, @cap, @cap)", ws=hold.workspace, cap=hold.maximum,
    )
    common = dict(
        rid=hold.reservation, aid=hold.authorization, ws=hold.workspace, account=hold.account,
        cap=hold.maximum, fp=hold.fingerprint,
    )
    authorization = seed(
        "INSERT INTO tr_gateway_authorization (authorization_id, workspace_id, key_hash, "
        "reservation_id, model_id, provider, usage_type, estimated_microdollars, settled, "
        "created_at, idempotency_fingerprint) VALUES (@aid, @ws, @account, @rid, @model, "
        "@provider, 'Credits', @cap, FALSE, CURRENT_TIMESTAMP(), @fp)",
        **common, provider=hold.provider, model=hold.model_id,
    )
    reservation = seed(
        "INSERT INTO tr_reservation (reservation_id, workspace_id, key_hash, credit_shard, "
        "authorization_id, credit_reserved_micro, key_reserved_micro, hold_usage_type, "
        "idempotency_fingerprint, idempotency_scope, expires_at, settled, sealed_run, "
        "sealed_ref, sealed_cap, sealed_commitment) VALUES (@rid, @ws, @account, 0, @aid, "
        "@cap, @cap, 'Credits', @fp, CONCAT('tr-sealed-v1:', @ref), "
        "TIMESTAMP_ADD(CURRENT_TIMESTAMP(), INTERVAL 1 DAY), FALSE, @run, @ref, @cap, @commitment)",
        **common, run=hold.run_id, ref=hold.reference, commitment=hold.commitment,
    )
    sql, params, types = _budget_parent(14 if budget == _BUDGET else 0)
    params.update(run_id=budget.run_id, owner=budget.owner, maximum=budget.per_item_maximum)
    return statement, [(sql, params, types), credit, authorization, reservation], hold, until


def literal_cases():
    sources = discover()
    sealed = _sealed_cases()
    for key, registration in load_manifest()["expressions"].items():
        if key not in sources:
            continue  # completeness guard reports stale registrations separately
        for index, scenario in enumerate(registration["scenarios"]):
            sql = evaluate(sources[key], scenario["bindings"])
            if scenario.get("wrapper"):
                sql = scenario["wrapper"].format(sql=sql)
            params, types = typed_parameters(scenario["types"])
            params.update(scenario.get("values", {}))
            if key.startswith("sealed_start:"):
                statement, seed, _, _ = _held_start_case()
                assert statement[0] == sql.strip() and statement[2] == types
                yield SQLCase(f"{key}/{index}", [statement], seed=seed, expected_counts=[1])
                continue
            if key.startswith("sealed_budget:"):
                # The active query extends the discovered literal. Capture
                # the full emitted SQL in both modes without copying its tail.
                variant = scenario["sealed_case"]
                statement, seed, counts = sealed.pop(variant)
                emitted, _, emitted_types = statement
                assert emitted.startswith(sql.strip()) if variant == "active" else emitted == sql.strip()
                assert emitted_types == types
                yield SQLCase(f"{key}/{index}", [statement], seed=seed, expected_counts=counts)
                continue
            seed = []
            for entity in scenario.get("entities", []):
                values = {"kind": entity["kind"], "id": entity["id"],
                          "body": json.dumps(entity["body"])}
                _, seed_types = typed_parameters(dict.fromkeys(values, "STRING"))
                seed.append((
                    "INSERT INTO tr_entities (kind, id, body, updated_at) "
                    "VALUES (@kind, @id, @body, CURRENT_TIMESTAMP())",
                    values, seed_types,
                ))
            for credit in scenario.get("credit_rows", []):
                _, seed_types = typed_parameters({
                    "ws": "STRING", "shard": "INT64", "total": "INT64",
                    "causes": "ARRAY<STRING>", "epoch": "INT64",
                })
                seed.append((
                    "INSERT INTO tr_credit_balance "
                    "(workspace_id, shard, total_credits, total_usage, reserved, billing_pause_causes, pause_epoch) "
                    "VALUES (@ws, @shard, @total, 0, 0, @causes, @epoch)",
                    credit, seed_types,
                ))
            yield SQLCase(f"{key}/{index}", [(sql, params, types)], seed=seed or None,
                          expected_rows=scenario.get("expected_rows"))
    assert not sealed, f"Missing sealed SQL scenarios: {sorted(sealed)}"


def all_cases():
    return [*literal_cases(), *builder_cases()]


def query_kind(sql):
    # Leading comments are production SQL, too.
    sql = re.sub(r"/\*.*?\*/|--[^\n]*", "", sql, flags=re.S).lstrip(" \n\t(")
    # So is a leading statement hint; the kind is the statement after it.
    sql = re.sub(r"^(?:@\{[^}]*\}\s*)+", "", sql)
    return sql.split()[0].upper()


def test_null_filtered_hint_set_matches_registered_statements():
    statements = [statement for case in all_cases()
                  for statement in [*(case.seed or []), *case.statements]]
    expected = {sql for sql, _, _ in statements if names_null_filtered_index(sql)}
    actual = {original[0] for original in statements
              if NULL_FILTERED_HINT in sql_code(emulator_sql(original[0]))}
    assert actual == expected and expected
    for sql, _, _ in statements:
        code = sql_code(sql)
        # Independent of the rewrite regex: every index-name occurrence must be
        # the FORCE_INDEX value inside a hint, not merely somewhere in the SQL.
        covered = []
        replacements = []
        for block in re.finditer(r"@\{[^{}]*\}", code):
            has_index = False
            for force in re.finditer(r"(?:\{|,)\s*FORCE_INDEX\s*=\s*(\w+)\s*(?=,|\})", block[0], re.I):
                if force[1].lower() in NULL_FILTERED_INDEXES:
                    has_index = True
                    covered.append((block.start() + force.start(1), block.start() + force.end(1)))
                    rewritten = emulator_sql(sql[block.start():block.end()])
                    assert rewritten.startswith("@{") and rewritten.endswith("}")
                    assert NULL_FILTERED_HINT in rewritten
            if has_index:
                replacements.append((block.start(), block.end(), rewritten))
        references = [token.span() for token in re.finditer(r"\b\w+\b", code)
                      if token[0].lower() in NULL_FILTERED_INDEXES]
        assert references == covered, sql
        expected_sql = sql
        for start, end, replacement in reversed(replacements):
            expected_sql = expected_sql[:start] + replacement + expected_sql[end:]
        # Checking just the set of index references can hide changes to data.
        assert emulator_sql(sql) == expected_sql, sql


def test_timestamp_string_bindings_use_utc_z():
    from google.cloud.spanner_v1 import param_types

    for case in all_cases():
        for _, params, types in [*(case.seed or []), *case.statements]:
            for name, value in params.items():
                if types[name] == param_types.TIMESTAMP and isinstance(value, str):
                    assert value.endswith("Z"), (case.name, name, value)


def test_spanner_sql_inventory_is_complete():
    assert_complete()


def test_every_registered_case_has_exact_typed_bindings():
    sources = discover()
    for key, registration in load_manifest()["expressions"].items():
        production_types = parameter_types(sources[key])
        for scenario in registration["scenarios"]:
            for name, kind in scenario["types"].items():
                if name in production_types:
                    assert kind == production_types[name], (key, name, kind, production_types[name])
    cases = all_cases()
    assert len(cases) >= 300, "SQL acceptance inventory unexpectedly empty"
    for case in cases:
        assert case.statements, case.name
        for sql, params, types in [*(case.seed or []), *case.statements]:
            required = set(re.findall(r"@([A-Za-z_]\w*)", sql))
            assert required == params.keys() == types.keys(), (case.name, required, params.keys(), types.keys())
            assert query_kind(sql) in {"SELECT", "WITH", "UPDATE", "INSERT", "DELETE"}


def test_registered_builders_are_actually_called():
    returned = {}
    expected = builders()

    def record(frame, event, arg):
        module = frame.f_globals.get("__name__", "").removeprefix("trusted_router.")
        key = f"{module}:{frame.f_code.co_name}"
        if event == "return" and key in expected:
            returned.setdefault(key, []).append(arg)

    previous = sys.getprofile()
    try:
        # Production builders stamp the clock: freeze it so repeated equivalent
        # output can be compared without normalizing away parameter differences.
        from tests.conformance.spanner_sql_builders import NOW
        with patch("trusted_router.storage_gcp_settle_outbox._iso_now",
                   return_value=NOW.isoformat().replace("+00:00", "Z")):
            sys.setprofile(record)
            cases = builder_cases()
    finally:
        sys.setprofile(previous)
    assert expected.keys() <= returned.keys(), f"Unexercised builders: {expected.keys() - returned.keys()}"
    carried = [statement for case in cases for statement in [*(case.seed or []), *case.statements]]
    for key, outputs in returned.items():
        for output in outputs:
            statements = output if isinstance(output, list) else [output]
            for statement in statements:
                if isinstance(statement, str):
                    assert any(statement in sql for sql, _, _ in carried), key
                else:
                    assert statement in carried, f"Discarded builder output: {key}: {statement}"


@pytest.fixture(scope="session")
def sql_database(native_emulator_resources):
    return _apply_draft(native_emulator_resources[0])


def _apply_draft(database):
    # Only the disposable loopback emulator gets this draft schema. It is
    # deliberately outside the production migration and schema manifests.
    draft = Path(__file__).resolve().parents[2] / "docs/design/sealed-budget.sql"
    statements = [part.strip() for part in draft.read_text().split(";") if part.strip()]
    assert [sql.split(" (", 1)[0] for sql in statements] == [
        "CREATE TABLE tr_sealed_budget", "CREATE TABLE tr_sealed_exposure",
    ]
    start = draft.with_name("sealed-start.sql")
    additions = [part.strip() for part in start.read_text().split(";") if part.strip()]
    assert len(additions) == 7 and all(part.startswith("ALTER TABLE tr_reservation ADD ") for part in additions)
    position = draft.with_name("sealed-position.sql")
    assignments = [part.strip() for part in position.read_text().split(";") if part.strip()]
    assert [sql.split(" (", 1)[0] for sql in assignments] == [
        "CREATE TABLE tr_sealed_position",
        "CREATE UNIQUE INDEX tr_sealed_position_by_ref ON tr_sealed_position",
    ]
    database.update_ddl(statements + additions + assignments).result(timeout=120)
    return database


@contextmanager
def rolled_back(database):
    """Explicit SDK transaction, no run_in_transaction/implicit commit anywhere."""
    session = database.session()
    transaction = None
    original_error = None
    try:
        session.create()
        transaction = session.transaction()
        transaction.begin()
        yield transaction
    except BaseException as exc:
        original_error = exc
        raise
    finally:
        cleanup_errors = []
        for cleanup in ([transaction.rollback] if transaction is not None else []) + [session.delete]:
            try:
                cleanup()
            except BaseException as exc:
                cleanup_errors.append(exc)
        if cleanup_errors and original_error is None:
            raise cleanup_errors[0]


def execute_dml(transaction, statements, *, batch):
    if batch:
        status, counts = transaction.batch_update(statements)
        assert status.code == 0, f"Batch DML rejected: {status}"
        assert len(counts) == len(statements), "Batch DML did not execute every statement"
    else:
        counts = []
        for sql, params, types in statements:
            if "THEN RETURN" in sql:
                counts.append(len(list(transaction.execute_sql(sql, params=params, param_types=types))))
            else:
                counts.append(transaction.execute_update(sql, params=params, param_types=types))

    return counts


@pytest.mark.parametrize("case", all_cases(), ids=lambda case: case.name)
def test_production_sql_acceptance(sql_database, case):
    try:
        if len(case.statements) == 1 and query_kind(case.statements[0][0]) in {"SELECT", "WITH"}:
            sql, params, types = case.statements[0]
            if case.seed:
                with rolled_back(sql_database) as transaction:
                    execute_dml(transaction, case.seed, batch=False)
                    rows = list(transaction.execute_sql(sql, params=params, param_types=types))
                    assert rows, "seeded query must exercise its target row"
                    if case.expected_rows is not None:
                        assert rows == case.expected_rows
            else:
                with sql_database.snapshot() as snapshot:
                    list(snapshot.execute_sql(sql, params=params, param_types=types))
        else:
            with rolled_back(sql_database) as transaction:
                if case.seed:
                    execute_dml(transaction, case.seed, batch=False)
                if case.expected_rows is not None:
                    assert len(case.statements) == 1 and not case.batch
                    sql, params, types = case.statements[0]
                    rows = list(transaction.execute_sql(sql, params=params, param_types=types))
                    assert rows == case.expected_rows
                    counts = [len(rows)]
                else:
                    counts = execute_dml(transaction, case.statements, batch=case.batch)
                if case.expected_counts is not None:
                    assert counts == case.expected_counts, "seeded statement did not exercise its target row"
    except Exception as exc:
        pytest.fail(f"GoogleSQL acceptance failed for {case.name}: {type(exc).__name__}: {exc}", pytrace=True)


@pytest.mark.parametrize("case", [case for case in literal_cases()
                                 if query_kind(case.statements[0][0]) in {"UPDATE", "INSERT", "DELETE"}
                                 and "THEN RETURN" not in case.statements[0][0]], ids=lambda case: case.name)
def test_production_batch_dml_acceptance(sql_database, case):
    # DML the adapter currently executes sequentially is checked in batch form
    # too: promotion to a batch must not introduce an untested SQL dialect path.
    with rolled_back(sql_database) as transaction:
        if case.name.startswith("sealed_budget:"):
            # The exposure references the parent even in batch DML.
            assert execute_dml(transaction, case.seed, batch=False) == [1]
        if case.name.startswith("sealed_start:"):
            assert execute_dml(transaction, case.seed, batch=False) == [1] * len(case.seed)
            assert execute_dml(transaction, case.statements, batch=True) == [1]
        else:
            execute_dml(transaction, case.statements, batch=True)


def test_sealed_budget_native_rollback(sql_database):
    another = replace(_BUDGET, batch="batch_" + "e" * 32)
    run = {"params": {"run_id": _BUDGET.run_id}, "param_types": {"run_id": pt.STRING}}
    held = "SELECT held_micro FROM tr_sealed_budget WHERE run_id=@run_id"
    with rolled_back(sql_database) as transaction:
        assert execute_dml(transaction, [_budget_parent()], batch=False) == [1]
        assert not sealed_budget.covered(transaction, pt, _BUDGET, active=False)
        sealed_budget.reserve(transaction, pt, _BUDGET)
        assert list(transaction.execute_sql(held, **run)) == [[14]]
        assert sealed_budget.covered(transaction, pt, _BUDGET, active=True)
        assert sealed_budget.covered(transaction, pt, _BUDGET, active=False)
        assert not sealed_budget.covered(transaction, pt, another, active=False)
        with pytest.raises(sealed_budget.BudgetError, match="budget reservation rejected"):
            sealed_budget.reserve(transaction, pt, another)

    # Re-open after rollback to prove neither the parent nor exposure survived.
    with rolled_back(sql_database) as transaction:
        assert not list(transaction.execute_sql(held, **run))
        assert not list(transaction.execute_sql(
            "SELECT batch FROM tr_sealed_exposure WHERE run_id=@run_id", **run,
        ))
        assert execute_dml(transaction, [_budget_parent()], batch=False) == [1]
        sealed_budget.reserve(transaction, pt, _BUDGET)
        assert transaction.execute_update(
            "UPDATE tr_sealed_budget SET enabled=FALSE WHERE run_id=@run_id", **run,
        ) == 1
        assert not sealed_budget.covered(transaction, pt, _BUDGET, active=True)
        assert sealed_budget.covered(transaction, pt, _BUDGET, active=False)


def function_limit_sql(count):
    return "SELECT [" + ",".join("IF(id='x',body,id)" for _ in range(count)) + "] FROM tr_entities"  # noqa: S608 - server-limit controls


# Same table, column expression and function in each pair; only the prohibited
# argument (or repetition count) changes. Error matching is restriction-specific.
CANARIES = [
    ("row-dependent-create-if-missing",
     "SELECT JSON_SET(PARSE_JSON(body), '$.x', 1, create_if_missing => (id='x')) FROM tr_entities",
     "SELECT JSON_SET(PARSE_JSON(body), '$.x', 1, create_if_missing => true) FROM tr_entities",
     r"(?is)(?=.*create_if_missing)(?=.*(?:literal|query parameter))"),
    ("row-dependent-json-remove-path",
     "SELECT JSON_REMOVE(PARSE_JSON(body), CONCAT('$.',id)) FROM tr_entities",
     "SELECT JSON_REMOVE(PARSE_JSON(body), '$.x') FROM tr_entities",
     r"(?i)\bArgument 2 to JSON_REMOVE must be (?:a constant expression|a literal or query parameter)\b"),
    ("over-1000-functions", function_limit_sql(520), function_limit_sql(450),
     r"Number of functions exceeds the maximum allowed limit of 1000"),
]


@pytest.mark.parametrize(("name", "sql", "control", "pattern"), CANARIES, ids=[case[0] for case in CANARIES])
def test_emulator_rejects_known_production_failures(sql_database, name, sql, control, pattern):
    from google.api_core.exceptions import InvalidArgument

    with pytest.raises(InvalidArgument, match=pattern):
        with sql_database.snapshot() as snapshot:
            list(snapshot.execute_sql(sql))


@pytest.mark.parametrize(("name", "sql", "control", "pattern"), CANARIES, ids=[case[0] for case in CANARIES])
def test_emulator_accepts_controls_for_production_regressions(sql_database, name, sql, control, pattern):
    with sql_database.snapshot() as snapshot:
        list(snapshot.execute_sql(control))


@pytest.mark.parametrize("case", CANARIES, ids=[case[0] for case in CANARIES])
def test_canary_rejection_is_specific(case):
    from google.api_core.exceptions import InvalidArgument

    unrelated = InvalidArgument("Unsupported function PARSE_JSON on a column expression; invalid argument path")
    assert re.search(case[3], str(unrelated)) is None


def test_frozen_fragments_are_inside_fingerprinted_scopes():
    import ast

    sources = discover()
    fragments = {"where", "arms", "sibling", "suffix_sql", "tail", "suffix"}
    seen = set()
    for key, registration in load_manifest()["expressions"].items():
        source = sources[key]
        assigned = {node.id for node in ast.walk(source.scope)
                    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)}
        for scenario in registration["scenarios"]:
            for name in fragments & scenario["bindings"].keys():
                assert name in assigned, f"Frozen fragment outside fingerprinted scope: {key}: {name}"
                assert source.fingerprint == registration["fingerprint"], key
                seen.add(name)
    assert fragments <= seen


@pytest.mark.parametrize("message", [
    "Argument 2 to JSON_REMOVE must be a constant expression",
    "Argument 2 to JSON_REMOVE must be a literal or query parameter [at 1:38]",
], ids=["production", "emulator-run-2"])
def test_json_remove_reported_restriction_texts(message):
    # Supplied diagnostic fixtures verify the matcher, not live server wording.
    pattern = next(case[3] for case in CANARIES if case[0] == "row-dependent-json-remove-path")
    assert re.search(pattern, message)
    for unrelated in ("Argument 2 to JSON_REMOVE must be constant",
                      "Argument 1 to JSON_REMOVE must be a constant expression",
                      "Argument 2 to JSON_SET must be a literal or query parameter"):
        assert re.search(pattern, unrelated) is None




def test_fixed_booking_dispatch_requires_active_exposure(sql_database):
    from datetime import UTC, datetime
    from functools import partial

    from tests import test_batch_dispatch as cases
    from trusted_router.services.batch_booking import Booking, consume_booking
    from trusted_router.storage_batch_runs import _scope

    case = cases.TestBatchDispatch()
    case.setUp()
    q = case.query()
    budget = sealed_budget.Budget(
        _scope(case.job.binding), _BUDGET.authority, q.api_key_lookup_hash, q.batch_id, case.job.quantity, 1,
    )
    booking = Booking(
        job=case.job, index=q.index, record_digest=q.record_digest,
        request_sha256=q.request_sha256, permit_sha256=q.permit_sha256,
        boot_id=q.boot_id, sequence=q.sequence, claim_generation=q.claim_generation,
        expires_at=q.expires_at, budget=budget, route_sha256="e" * 64,
        authorization_id="example-auth", reservation_id="example-hold",
    )
    starts = []

    def start(tx, saved):
        starts.append((tx, saved))
        return datetime.fromtimestamp(q.expires_at, UTC)

    consume = partial(
        consume_booking, booking=booking, authority=budget.authority, route_sha256=booking.route_sha256,
        unit_maximum=1, pt=pt, start=start,
    )
    with rolled_back(sql_database) as tx:
        sql, params, types = _budget_parent()
        params.update(run_id=budget.run_id, owner=budget.owner, maximum=1)
        assert tx.execute_update(sql, params=params, param_types=types) == 1
        assert not consume(tx, q)
        assert not starts
        sealed_budget.reserve(tx, pt, budget)
        assert not consume(tx, q, unit_maximum=2)
        assert not consume(tx, q, route_sha256="f" * 64)
        assert not starts
        assert consume(tx, q)
        assert starts == [(tx, booking)]
        assert tx.execute_update(
            "UPDATE tr_sealed_budget SET enabled=FALSE WHERE run_id=@run_id",
            params={"run_id": budget.run_id}, param_types={"run_id": pt.STRING},
        ) == 1
        assert not consume(tx, q)
        assert starts == [(tx, booking)]

    with rolled_back(sql_database) as tx:
        assert not sealed_budget.covered(tx, pt, budget, active=False)


def test_single_start_checks_exact_hold_before_commit(sql_database):
    from datetime import timedelta

    from trusted_router.sealed_start import start_held

    _, seed, hold, until = _held_start_case()
    with rolled_back(sql_database) as tx:
        assert execute_dml(tx, seed, batch=False) == [1] * len(seed)

        def start(saved, end=until):
            return start_held(tx, pt, hold=saved, until=end)

        for changes in (
            {"reservation": "sbc-" + "2" * 32}, {"authorization": "other"}, {"workspace": "other"},
            {"account": "5" * 64}, {"run_id": "5" * 64}, {"reference": "5" * 64},
            {"commitment": "5" * 64}, {"fingerprint": "5" * 64}, {"maximum": 8},
            {"provider": "other"}, {"model_id": "other"},
        ):
            assert start(replace(hold, **changes)) is None
        assert start(hold, until + timedelta(days=2)) is None
        assert start(hold, until - timedelta(days=2)) is None
        assert start(hold) == until
        assert start(hold) is None
    # All staged updates, including a successful start, rolled back.
    with rolled_back(sql_database) as tx:
        assert start_held(tx, pt, hold=hold, until=until) is None


@pytest.mark.parametrize("update", [
    "UPDATE tr_credit_balance SET in_debt=TRUE WHERE workspace_id='example' AND shard=0",
    "UPDATE tr_credit_balance SET billing_pause_causes=['manual'] WHERE workspace_id='example' AND shard=0",
    "UPDATE tr_gateway_authorization SET settled=TRUE WHERE authorization_id='auth-example'",
    "UPDATE tr_sealed_budget SET enabled=FALSE WHERE run_id=@run",
    "UPDATE tr_reservation SET sealed_review_micro=10 WHERE reservation_id=@rid",
    "UPDATE tr_reservation SET credit_reserved_micro=1 WHERE reservation_id=@rid",
    "UPDATE tr_reservation SET key_reserved_micro=1 WHERE reservation_id=@rid",
    "UPDATE tr_reservation SET expires_at=CURRENT_TIMESTAMP() WHERE reservation_id=@rid",
])
def test_held_start_refuses_changed_accounting(sql_database, update):
    from trusted_router.sealed_start import start_held

    _, seed, hold, until = _held_start_case()
    with rolled_back(sql_database) as tx:
        assert execute_dml(tx, seed, batch=False) == [1] * len(seed)
        args = {k: v for k, v in {"run": hold.run_id, "rid": hold.reservation}.items() if "@" + k in update}
        assert tx.execute_update(update, params=args, param_types=dict.fromkeys(args, pt.STRING)) == 1
        assert start_held(tx, pt, hold=hold, until=until) is None
