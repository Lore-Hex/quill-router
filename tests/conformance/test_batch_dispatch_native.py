"""A signed dispatch starts its exact hold and records the item in a single commit."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from threading import Barrier

import pytest
from google.cloud.spanner_v1 import param_types as pt

from tests import test_batch_classification as identity
from tests import test_batch_dispatch as cases
from tests.conformance.spanner_emulator import emulator_resources, emulator_store
from tests.conformance.test_spanner_sql_acceptance import (
    _apply_draft,
    _held_start_case,
    execute_dml,
    rolled_back,
)
from tests.patience import HANG
from trusted_router import sealed_assigned, sealed_budget, sealed_pending
from trusted_router import storage_batch_runs as br
from trusted_router.services.batch_booking import Booking, consume_held, route_digest
from trusted_router.services.batch_dispatch import DISPATCH_KIND, _dispatch_key
from trusted_router.services.batch_history import pending_dispatch
from trusted_router.services.batch_runs import RunRefused
from trusted_router.storage_codec import json_body
from trusted_router.storage_gcp_counter_dml import insert_entity_dml_at

pytestmark = pytest.mark.xdist_group("conformance-spanner-emulator")


@pytest.fixture
def isolated_draft():
    # Committed draft holds must not change the shared conformance database.
    with emulator_resources() as (database, instance_id):
        _apply_draft(database)
        yield instance_id


def _current_case(now):
    case = cases.TestBatchDispatch()
    case.setUp()
    fixture = case.fixture
    binding = replace(case.job.binding, work_deadline=now + 150)
    job = case.job = replace(case.job, binding=binding)
    expiry = datetime.fromtimestamp(binding.work_deadline, UTC).isoformat()
    fixture.now = now
    fixture.pin = replace(fixture.pin, valid_until=now + 180)
    case.issuer = replace(case.issuer, valid_from=now - 1, valid_until=now + 180)
    fixture.db.rows = {
        k: v for k, v in fixture.db.rows.items() if not k[0].startswith("batch_run_")
    }
    fixture.db.rows[identity._KEY] = json_body(replace(identity._RESERVED, expires_at=expiry))
    fixture.db.seed(identity._ASSIGNMENT, binding)
    fixture.db.seed(identity._HISTORY, br.WorkspaceHistory(binding))
    fixture.db.seed(identity._ROLE, br.WorkspaceRole(binding, True))
    fixture.db.seed(identity._POLICY, br.Policy(binding, now - 5, now + 60, identity._LIMITS, 30))
    run = br.RunState(binding, now - 5, now + 60, identity._LIMITS, permission_seconds=30)
    fixture.db.seed(("batch_run", br._scope(binding)), run)
    fixture.db.seed(
        cases._slot(cases._MANAGED, binding), br.Slot(binding, job.kind, job.quantity, cases._MANAGED, None),
    )
    fixture.api.reserve_pinned(job, cases._MANAGED, record_digest=cases._DIGEST)
    fixture.api.issue(binding, cases._BOOT, 1, now + 30)
    return case


def _booked_position(budget, hold, query, now):
    sql = (
        "INSERT INTO tr_sealed_position "
        "(owner_lookup_hash,batch_id,item_index,item_count,position_ref,workspace_id,key_hash,"
        "ledger_authority,restricted,allow_from,allow_until,close_from,assignment_until,"
        "position_state,decision_at,request_until,claim_generation,authorization_id,reservation_id) "
        "VALUES (@owner,@batch,@idx,@qty,@ref,@ws,@account,@authority,TRUE,"
        "TIMESTAMP_SECONDS(@at-5),TIMESTAMP_SECONDS(@end_at+10),TIMESTAMP_SECONDS(@end_at+15),"
        "TIMESTAMP_SECONDS(@end_at+95),'booked',TIMESTAMP_SECONDS(@at),TIMESTAMP_SECONDS(@end_at),"
        "@generation,@auth,@rid)"
    )
    values = dict(
        owner=budget.owner, batch=budget.batch, idx=query.index, qty=budget.count, ref=hold.reference,
        ws=hold.workspace, account=hold.account, authority=budget.authority, at=now,
        end_at=query.expires_at, generation=query.claim_generation, auth=hold.authorization, rid=hold.reservation,
    )
    return sql, values, {k: pt.INT64 if type(v) is int else pt.STRING for k, v in values.items()}


def _check_pending_rows(database, budget, hold, query):
    def read(tx):
        return sealed_pending.read_pending(
            tx, pt, budget=budget, workspace=hold.workspace, index=query.index,
            generation=query.claim_generation, expires_at=query.expires_at,
            provider=hold.provider, model_id=hold.model_id,
        )

    # Each alternative is rolled back separately. Check the actual changed row count.
    for statement in (
        "UPDATE tr_sealed_position SET restricted=FALSE WHERE position_ref=@ref",
        "UPDATE tr_sealed_position SET claim_generation=claim_generation+1 WHERE position_ref=@ref",
        "UPDATE tr_sealed_position SET ledger_authority=owner_lookup_hash WHERE position_ref=@ref",
        "UPDATE tr_sealed_position SET request_until=TIMESTAMP_SUB(request_until, INTERVAL 1 SECOND) "
        "WHERE position_ref=@ref",
        "UPDATE tr_reservation SET sealed_started=NULL WHERE sealed_ref=@ref",
        "UPDATE tr_reservation SET key_reserved_micro=0 WHERE sealed_ref=@ref",
        "UPDATE tr_reservation SET credit_reserved_micro=0 WHERE sealed_ref=@ref",
        "UPDATE tr_reservation SET sealed_review_micro=sealed_cap+1 WHERE sealed_ref=@ref",
        "UPDATE tr_reservation SET expires_at=TIMESTAMP_SECONDS(1) WHERE sealed_ref=@ref",
        "UPDATE tr_gateway_authorization SET settled=TRUE WHERE authorization_id=@aid",
        "UPDATE tr_gateway_authorization SET model_id='changed' WHERE authorization_id=@aid",
        "UPDATE tr_gateway_authorization SET provider='changed' WHERE authorization_id=@aid",
        "UPDATE tr_gateway_authorization SET estimated_microdollars=2 WHERE authorization_id=@aid",
        "UPDATE tr_gateway_authorization SET idempotency_fingerprint=@ref WHERE authorization_id=@aid",
        "UPDATE tr_sealed_budget SET opens=expires, expires=TIMESTAMP_ADD(expires, INTERVAL 1 SECOND) WHERE run_id=@run",
        "UPDATE tr_sealed_budget SET expires=TIMESTAMP_SUB(expires, INTERVAL 1 SECOND) WHERE run_id=@run",
    ):
        values = {"aid": hold.authorization, "ref": hold.reference, "run": budget.run_id}
        params = {name: value for name, value in values.items() if "@" + name in statement}
        with rolled_back(database) as tx:
            assert read(tx) is not None
            assert tx.execute_update(statement, params=params, param_types=dict.fromkeys(params, pt.STRING)) == 1
            assert read(tx) is None, statement


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_single_dispatch_across_native_sessions(isolated_draft, backend):
    now = int(time.time())
    case = _current_case(now)
    query = case.query(expires_at=now + 25)
    job = case.job
    owner = job.binding.api_key_lookup_hash
    marker = _dispatch_key(owner, job.batch_id, query.index)
    accounting = case.consume_key(query.index)
    budget = sealed_budget.Budget(br._scope(job.binding), "b" * 64, owner, job.batch_id, job.quantity, 1)
    _, seeds, hold, _ = _held_start_case(budget)
    seeds.append(_booked_position(budget, hold, query, now))
    until = datetime.fromtimestamp(query.expires_at, UTC)
    booking = Booking(
        job=job, index=query.index, record_digest=query.record_digest, request_sha256=query.request_sha256,
        permit_sha256=query.permit_sha256, boot_id=query.boot_id, sequence=query.sequence,
        claim_generation=query.claim_generation, expires_at=query.expires_at, budget=budget,
        route_sha256=route_digest(hold.provider, hold.model_id, "v1", hold.maximum),
        authorization_id=hold.authorization, reservation_id=hold.reservation,
    )

    def connect(store):
        return br.BatchRuns(store, job.binding.workspace_id, owner, lambda tx: int(time.time()))

    def read_pair(api):
        def check(tx):
            read = api._store._read_entity_tx
            rows = list(tx.execute_sql(
                "SELECT sealed_started FROM tr_reservation WHERE reservation_id=@rid",
                params={"rid": hold.reservation}, param_types={"rid": pt.STRING},
            ))
            assert len(rows) == 1
            return read(tx, DISPATCH_KIND, marker, dict), read(tx, *accounting, dict), rows[0][0]

        return api._store._run_in_transaction(check)

    def consume(tx, item):
        if not consume_held(
            tx, item, booking=booking, authority=budget.authority, provider=hold.provider,
            model=hold.model_id, revision="v1", unit_maximum=hold.maximum, pt=pt,
            resolve=lambda current, saved: (hold, until) if current is tx and saved is booking else None,
        ):
            return False
        insert_entity_dml_at(
            tx, pt, *accounting, json_body({"nonce": item.nonce}), datetime.fromtimestamp(now, UTC),
        )
        return True

    with emulator_store(isolated_draft) as first:
        def seed(tx):
            for (kind, name), raw in case.fixture.db.rows.items():
                first._write_entity_tx(tx, kind, name, json.loads(raw))

        def fund(tx):
            assert execute_dml(tx, seeds, batch=False) == [1] * len(seeds)
            sealed_budget.reserve(tx, pt, budget)

        first._run_in_transaction(seed)
        first._run_in_transaction(fund)
        initial = connect(first)
        staged = []

        def refuse(tx, item):
            staged.append(consume(tx, item))
            return False

        with pytest.raises(RunRefused):
            case.dispatch(query, runs=initial, consume=refuse)
        assert staged and all(staged)
        assert read_pair(initial) == (None, None, None)

        start = Barrier(2)

        def attempt(nonce):
            api = connect(first)
            item = replace(query, nonce=nonce)
            start.wait(timeout=HANG)
            try:
                reply, proof = case.dispatch(item, runs=api, consume=consume)
            except RunRefused:
                return None
            case.verify_proof(item.encode(), reply, proof)
            return nonce

        candidates = ("a" * 32, "b" * 32)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, candidates))
        assert results.count(None) == 1
        winner, = (value for value in results if value is not None)
        assert winner in candidates

    with emulator_store(isolated_draft) as second:
        fresh = connect(second)
        recorded, payment, started = read_pair(fresh)
        assert started is True
        assert recorded["value"]["record_digest"] == query.record_digest
        assert recorded["value"]["request_sha256"] == query.request_sha256
        assert payment == {"nonce": winner}
        invoked = []

        def refuse_replay(tx, item):
            invoked.append(item)
            return True

        with pytest.raises(RunRefused):
            case.dispatch(replace(query, nonce="c" * 32), runs=fresh, consume=refuse_replay)
        assert not invoked
        assert read_pair(fresh) == (recorded, payment, started)

        def reconcile(runs):
            return pending_dispatch(
                runs=runs, pt=pt, binding=job.binding, batch_id=job.batch_id, index=query.index,
                authority=budget.authority, provider=hold.provider, model_id=hold.model_id, maximum=hold.maximum,
            )

        observed = reconcile(fresh)
        assert observed.row == sealed_pending.PendingRow(
            reference=hold.reference, authorization=hold.authorization, reservation=hold.reservation,
        )
        assert observed.record.request_sha256 == query.request_sha256
        fresh.halt(job.binding)

        def disable(tx):
            assert tx.execute_update(
                "UPDATE tr_sealed_budget SET enabled=FALSE, expires=@end_at WHERE run_id=@run",
                params={"end_at": until, "run": budget.run_id},
                param_types={"end_at": pt.TIMESTAMP, "run": pt.STRING},
            ) == 1

        second._run_in_transaction(disable)
        assert read_pair(fresh) == (recorded, payment, started)

    with emulator_store(isolated_draft) as third:
        historical = connect(third)
        assert reconcile(historical) == observed
        _check_pending_rows(third._database, budget, hold, query)
        assert reconcile(historical) == observed
        assert read_pair(historical) == (recorded, payment, started)


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_exact_position_required_before_start(isolated_draft, backend):
    with emulator_store(isolated_draft) as store:
        now = int(time.time())
        case = _current_case(now)
        job = case.job
        owner = job.binding.api_key_lookup_hash
        budget = sealed_budget.Budget(br._scope(job.binding), "b" * 64, owner, job.batch_id, job.quantity, 1)
        _, _, hold, _ = _held_start_case(budget)
        # Exercise only the SQL position window here. Leave time for a
        # slow emulator without changing the signed dispatch lifetime.
        query = case.query(expires_at=now + 120)
        sql, values, types = _booked_position(budget, hold, query, now)

        def matches(tx):
            return sealed_assigned.assigned(
                tx, pt, budget=budget, hold=hold, index=query.index, generation=query.claim_generation,
                until=datetime.fromtimestamp(query.expires_at, UTC),
            )

        # A well-formed hold is insufficient without exactly this booking.
        with rolled_back(store._database) as tx:
            assert matches(tx) is False
            assert tx.execute_update(sql, params=values, param_types=types) == 1
            assert matches(tx) is True

        for change in (
            {"owner": "d" * 64},
            {"batch": "batch_" + "e" * 32},
            {"idx": query.index + 1},
            {"qty": job.quantity + 1},
            {"ref": "7" * 64},
            {"ws": "other"},
            {"account": "other"},
            {"authority": "c" * 64},
            {"generation": query.claim_generation + 1},
            {"auth": "other"},
            {"rid": "sbc-" + "2" * 32},
            {"at": now + 90},
            {"end_at": query.expires_at - 1},
        ):
            with rolled_back(store._database) as tx:
                assert tx.execute_update(sql, params=values | change, param_types=types) == 1
                assert matches(tx) is False, change

        with rolled_back(store._database) as tx:
            assert tx.execute_update(sql, params=values, param_types=types) == 1
            assert tx.execute_update(
                "UPDATE tr_sealed_position SET restricted=FALSE WHERE position_ref=@ref",
                params={"ref": hold.reference}, param_types={"ref": pt.STRING},
            ) == 1
            assert matches(tx) is False
