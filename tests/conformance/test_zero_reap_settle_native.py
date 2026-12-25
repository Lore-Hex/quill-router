"""Native Spanner emulator conformance for typed_record_zero_reap_settle.

Exercises the real GoogleSQL statements against Spanner's commit-timestamp
semantics (zero_reap_at with allow_commit_timestamp=true), the null-filtered
index tr_gateway_authorization_by_zero_reap, the conditional UPDATE guard,
atomic intent done-mark and retention arming, deleted-generation replay safety,
and concurrent serializable races.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any
from uuid import uuid4

import httpx
import pytest
from google.api_core.exceptions import Aborted
from google.cloud.spanner_v1 import KeySet
from google.cloud.spanner_v1 import param_types as pt

from tests.conformance.spanner_emulator import emulator_store
from tests.zero_reap_read_trace import FROZEN_INTENT_INPUT_FIELDS, FROZEN_INTENT_INVALID_INPUTS
from trusted_router.config import Settings
from trusted_router.routes.internal import gateway
from trusted_router.services import async_settle_handler, settle_outbox_drain
from trusted_router.services import fastpath_frontdoor as fd
from trusted_router.storage import InMemoryStore, configure_store
from trusted_router.storage_errors import (
    ZeroReapAuthorizationSettled,
    ZeroReapIntentConflict,
)
from trusted_router.storage_gcp import SpannerStore
from trusted_router.storage_gcp_async_settle import (
    ReservationNotOpen,
    admit_zero_reap_settle,
    enqueue,
)
from trusted_router.storage_gcp_counter_dml import reservation_insert_statement
from trusted_router.storage_gcp_request_records import (
    gateway_authorization_insert_statement,
    read_gateway_authorization,
)
from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox
from trusted_router.storage_models import (
    GatewayAuthorization,
    Generation,
    SettleOutboxRow,
    generation_id_for_authorization,
)
from trusted_router.types import UsageType

pytestmark = pytest.mark.xdist_group("conformance-spanner-emulator")

FIXED_NOW = dt.datetime(2026, 12, 12, 12, 0, 0, tzinfo=dt.UTC)
TRACE_AUTH = "rlog_00001111222233334444555566667777"
TRACE_SETTLE = "rlog_88889999aaaabbbbccccddddeeeeffff"


def _seed_leased_row(
    database: Any,
    *,
    suffix: str,
    gateway_request_id: str | None = None,
    key_hash: str | None = None,
    expires_at: dt.datetime | None = None,
) -> tuple[GatewayAuthorization, str]:
    aid = "gwa-zr-" + suffix
    rid = "res-zr-" + suffix
    ws = "ws-zr-" + suffix
    kh = key_hash if key_hash is not None else "kh-zr-" + suffix
    auth = GatewayAuthorization(
        id=aid,
        workspace_id=ws,
        key_hash=kh,
        model_id="anthropic/claude-haiku-4.5",
        provider="anthropic",
        usage_type=UsageType.CREDITS,
        estimated_microdollars=500,
        credit_reservation_id=rid,
        region="us-central1",
        endpoint_id="anthropic/claude-haiku-4.5@anthropic/prepaid",
        candidate_endpoint_ids=["anthropic/claude-haiku-4.5@anthropic/prepaid"],
        fastpath_envelope="sealed-native-" + suffix,
        gateway_request_id=gateway_request_id,
        created_at=FIXED_NOW.isoformat().replace("+00:00", "Z"),
    )

    def txn(tx: Any) -> None:
        sql, params, types = gateway_authorization_insert_statement(pt, auth, created_at=FIXED_NOW)
        tx.execute_update(sql, params=params, param_types=types)
        rsql, rparams, rtypes = reservation_insert_statement(
            pt,
            reservation_id=rid,
            workspace_id=ws,
            key_hash=kh,
            ws_shard=0,
            credit_shard=0,
            key_shard=0,
            credit_reserved_micro=0,
            key_reserved_micro=0,
            hold_usage_type="Credits",
            authorization_id=aid,
            idempotency_scope=f"{ws}#{kh}#{suffix}",
            idempotency_fingerprint="fp-" + suffix,
            expires_at=expires_at if expires_at is not None else FIXED_NOW + dt.timedelta(hours=2),
        )
        tx.execute_update(rsql, params=rparams, param_types=rtypes)
        if key_hash is None:
            tx.execute_update(
                "INSERT INTO tr_key_limit (key_hash, shard, usage, byok_usage, reserved) "
                "VALUES (@kh, 0, 0, 0, 0)",
                params={"kh": kh},
                param_types={"kh": pt.STRING},
            )

    database.run_in_transaction(txn)
    return auth, rid


def _mark_zero_reap(
    database: Any,
    auth: GatewayAuthorization,
    rid: str,
    *,
    mark: bool = True,
    typed_generation_id: str | None = None,
) -> None:
    payload: dict[str, Any] = {
        "id": auth.id,
        "workspace_id": auth.workspace_id,
        "key_hash": auth.key_hash,
        "model_id": auth.model_id,
        "provider": auth.provider,
        "usage_type": "Credits",
        "estimated_microdollars": auth.estimated_microdollars,
        "credit_reservation_id": rid,
        "region": auth.region,
        "endpoint_id": auth.endpoint_id,
        "candidate_endpoint_ids": auth.candidate_endpoint_ids,
        "fastpath_envelope": auth.fastpath_envelope,
        "created_at": auth.created_at,
        "settled": True,
        "settlement": "local",
        "finalization_outcome": "refunded",
        "finalized_cost_microdollars": 0,
        "finalized_usage_type": "Credits",
    }
    if auth.gateway_request_id is not None:
        payload["gateway_request_id"] = auth.gateway_request_id
    if typed_generation_id is not None:
        payload["finalized_generation_id"] = typed_generation_id
    mark_sql = "zero_reap_at=PENDING_COMMIT_TIMESTAMP(), " if mark else ""

    def txn(tx: Any) -> None:
        tx.execute_update(
            "UPDATE tr_reservation SET settled=true, actual_micro=0, settled_usage_type='Credits' "
            "WHERE reservation_id=@rid",
            params={"rid": rid},
            param_types={"rid": pt.STRING},
        )
        tx.execute_update(
            f"UPDATE tr_gateway_authorization SET settled=true, payload=@payload, "  # noqa: S608
            f"finalization_outcome='refunded', finalized_cost_microdollars=0, "
            f"{mark_sql}finalized_generation_id=@gen_id WHERE authorization_id=@aid",
            params={
                "aid": auth.id,
                "payload": json.dumps(payload, sort_keys=True, separators=(",", ":")),
                "gen_id": typed_generation_id,
            },
            param_types={"aid": pt.STRING, "payload": pt.STRING, "gen_id": pt.STRING},
        )

    database.run_in_transaction(txn)


def _sample_generation(
    auth: GatewayAuthorization,
    *,
    gateway_request_id: str | None = TRACE_SETTLE,
) -> Generation:
    return Generation.from_settle_body(
        authorization=auth,
        provider_name="Anthropic",
        model_id=auth.model_id,
        usage_type=UsageType.CREDITS,
        provider=auth.provider,
        body={
            "request_id": "req-native-" + auth.id,
            "elapsed_seconds": 1.25,
            "status": "success",
            "finish_reason": "stop",
            "gateway_request_id": gateway_request_id,
        },
        input_tokens=120,
        output_tokens=45,
        actual_cost_microdollars=420,
    )


def _benchmark_id(store: Any, auth: GatewayAuthorization, gen: Generation) -> str:
    zeroed = dataclasses.replace(
        gen, id=generation_id_for_authorization(auth.id), total_cost_microdollars=0
    )
    sample = store.generation_store.benchmark_sample(zeroed)
    assert sample is not None
    return str(sample.id)


def _table_counts(database: Any, generation_id: str, benchmark_id: str) -> tuple[int, int, int]:
    with database.snapshot(multi_use=True) as snap:
        (gen_count,) = next(iter(snap.execute_sql(
            "SELECT COUNT(*) FROM tr_generation WHERE generation_id=@gid",
            params={"gid": generation_id},
            param_types={"gid": pt.STRING},
        )))
        (act_count,) = next(iter(snap.execute_sql(
            "SELECT COUNT(*) FROM tr_operational_analytics_outbox "
            "WHERE event_kind='activity' AND event_id=@gid",
            params={"gid": generation_id},
            param_types={"gid": pt.STRING},
        )))
        (bench_count,) = next(iter(snap.execute_sql(
            "SELECT COUNT(*) FROM tr_analytics_outbox WHERE event_id=@bid",
            params={"bid": benchmark_id},
            param_types={"bid": pt.STRING},
        )))
    return int(gen_count), int(act_count), int(bench_count)


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_reap_commit_timestamp_index_and_settle_transaction(
    native_emulator_resources: tuple[Any, str],
    backend: str,
) -> None:
    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True

        auth, rid = _seed_leased_row(database, suffix=uuid4().hex[:12])
        control_auth, control_rid = _seed_leased_row(database, suffix=uuid4().hex[:12])
        _mark_zero_reap(database, auth, rid, mark=True)
        _mark_zero_reap(database, control_auth, control_rid, mark=False)

        stored = store.get_gateway_authorization(auth.id)
        assert stored is not None and stored.settled is True
        assert stored.zero_reap_at is not None and stored.zero_reap_at.endswith("Z")
        assert stored.finalized_generation_id is None
        control_stored = store.get_gateway_authorization(control_auth.id)
        assert control_stored is not None and control_stored.zero_reap_at is None

        with database.snapshot() as snap:
            indexed_ids = {
                row[0]
                for row in snap.execute_sql(
                    "SELECT authorization_id FROM "
                    "tr_gateway_authorization@{FORCE_INDEX=tr_gateway_authorization_by_zero_reap} "
                    "WHERE zero_reap_at IS NOT NULL"
                )
            }
        assert auth.id in indexed_ids and control_auth.id not in indexed_ids

        outbox = SpannerSettleOutbox(database, pt)
        outbox.enqueue(
            SettleOutboxRow(
                authorization_id=auth.id,
                intent_kind="settle",
                settle_origin="typed",
                actual_cost_micro=420,
                reservation_id=rid,
                selected_endpoint_id=auth.endpoint_id,
                model_id=auth.model_id,
                selected_usage_type="Credits",
                settle_body=_native_older_body(auth, 40).model_copy(
                    update={"gateway_request_id": TRACE_SETTLE}
                ).model_dump_json(exclude_none=True),
            ),
            initial_delay_seconds=60,
        )

        gen = _sample_generation(auth, gateway_request_id=TRACE_SETTLE)
        expected_gid = generation_id_for_authorization(auth.id)
        bench_id = _benchmark_id(store, auth, gen)

        res = store.typed_record_zero_reap_settle(
            auth.id, generation=gen, mark_intent="settle", now=FIXED_NOW
        )
        assert res is not None
        finalize_result, updated = res
        assert finalize_result.finalized is True and finalize_result.outbox_marked is True
        assert updated.finalized_generation_id == expected_gid
        assert updated.finalization_outcome == "refunded"
        assert updated.finalized_cost_microdollars == 0
        assert updated.gateway_request_id == TRACE_SETTLE
        assert _table_counts(database, expected_gid, bench_id) == (1, 1, 1)

        with database.snapshot(multi_use=True) as snap:
            (
                settled,
                outcome,
                cost,
                zero_reap_at,
                typed_gid,
                trace_id,
                terminal_at,
                payload_str,
            ) = next(iter(snap.execute_sql(
                "SELECT settled, finalization_outcome, finalized_cost_microdollars, "
                "zero_reap_at, finalized_generation_id, gateway_request_id, terminal_at, payload "
                "FROM tr_gateway_authorization WHERE authorization_id=@aid",
                params={"aid": auth.id},
                param_types={"aid": pt.STRING},
            )))
            (key_usage, key_byok) = next(iter(snap.execute_sql(
                "SELECT usage, byok_usage FROM tr_key_limit WHERE key_hash=@kh AND shard=0",
                params={"kh": auth.key_hash},
                param_types={"kh": pt.STRING},
            )))
            (gen_payload_str,) = next(iter(snap.execute_sql(
                "SELECT payload FROM tr_generation WHERE generation_id=@gid",
                params={"gid": expected_gid},
                param_types={"gid": pt.STRING},
            )))

        assert settled is True and outcome == "refunded" and cost == 0
        assert zero_reap_at is not None and typed_gid == expected_gid
        assert trace_id == TRACE_SETTLE and terminal_at is not None
        assert "zero_reap_at" not in json.loads(payload_str)
        assert json.loads(payload_str)["finalized_generation_id"] == expected_gid
        assert (key_usage, key_byok) == (0, 0)
        assert json.loads(gen_payload_str)["total_cost_microdollars"] == 0

        intent = outbox.get(auth.id, "settle")
        assert intent is not None and intent.status == "done" and intent.settle_body is None

        # Second call sees finalized_generation_id set and writes nothing.
        assert (
            store.typed_record_zero_reap_settle(
                auth.id, generation=gen, mark_intent=None, now=FIXED_NOW
            )
            is None
        )
        assert _table_counts(database, expected_gid, bench_id) == (1, 1, 1)

        # Delete tr_generation (retention) and replay: still writes nothing.
        database.run_in_transaction(
            lambda tx: tx.execute_update(
                "DELETE FROM tr_generation WHERE generation_id=@gid",
                params={"gid": expected_gid},
                param_types={"gid": pt.STRING},
            )
        )
        assert (
            store.typed_record_zero_reap_settle(
                auth.id, generation=gen, mark_intent=None, now=FIXED_NOW
            )
            is None
        )
        assert _table_counts(database, expected_gid, bench_id) == (0, 1, 1)

        # Exercise the mark transaction itself via typed_finalize_leased_result(zero_reap=True):
        # settle-first with a pending intent, reaper with start_retention=True, and a plain refund,
        # followed by a settle call after each.
        def _zero_reap_indexed_ids() -> set[str]:
            with database.snapshot() as snap:
                return {
                    row[0]
                    for row in snap.execute_sql(
                        "SELECT authorization_id FROM "
                        "tr_gateway_authorization@{FORCE_INDEX=tr_gateway_authorization_by_zero_reap} "
                        "WHERE zero_reap_at IS NOT NULL"
                    )
                }

        for mode in ("settle_first", "reaper", "plain_refund"):
            m_auth, m_rid = _seed_leased_row(database, suffix=uuid4().hex[:12])
            m_gid = generation_id_for_authorization(m_auth.id)
            m_trace = f"rlog_{uuid4().hex}" if mode == "settle_first" else None
            m_gen = _sample_generation(m_auth, gateway_request_id=m_trace)
            m_bench_id = _benchmark_id(store, m_auth, m_gen)
            if mode == "settle_first":
                outbox.enqueue(
                    SettleOutboxRow(
                        authorization_id=m_auth.id,
                        intent_kind="settle",
                        settle_origin="typed",
                        actual_cost_micro=420,
                        reservation_id=m_rid,
                        selected_endpoint_id=m_auth.endpoint_id,
                        model_id=m_auth.model_id,
                        selected_usage_type="Credits",
                        settle_body=_native_older_body(m_auth, 45).model_copy(
                            update={"actual_input_tokens": 120, "gateway_request_id": m_trace}
                        ).model_dump_json(exclude_none=True),
                    ),
                    initial_delay_seconds=60,
                )
            if mode == "settle_first":
                with pytest.raises(ValueError, match="no generation"):
                    store.typed_finalize_leased_result(
                        m_auth.id,
                        success=False,
                        actual_microdollars=0,
                        selected_usage_type=UsageType.CREDITS,
                        generation=m_gen,
                        mark_intent=None,
                        zero_reap=True,
                    )
            marked = store.typed_finalize_leased_result(
                m_auth.id,
                success=False,
                actual_microdollars=0,
                selected_usage_type=UsageType.CREDITS,
                generation=None,
                mark_intent=None,
                start_retention=(mode == "reaper"),
                zero_reap=True,
            )
            assert marked is not None and marked[0].finalized is True
            assert m_auth.id in _zero_reap_indexed_ids()
            reread = store.get_gateway_authorization(m_auth.id)
            assert reread is not None and reread.settled is True
            assert reread.finalization_outcome == "refunded"
            assert reread.finalized_cost_microdollars == 0
            assert reread.finalized_usage_type == "Credits"
            assert reread.zero_reap_at is not None and reread.zero_reap_at.endswith("Z")
            assert reread.finalized_generation_id is None

            with database.snapshot(multi_use=True) as snap:
                (m_zra, m_typed_gid, m_auth_term, m_payload) = next(iter(snap.execute_sql(
                    "SELECT zero_reap_at, finalized_generation_id, terminal_at, payload "
                    "FROM tr_gateway_authorization WHERE authorization_id=@aid",
                    params={"aid": m_auth.id},
                    param_types={"aid": pt.STRING},
                )))
                (m_res_settled, m_res_actual, m_res_sut, m_res_term) = next(iter(snap.execute_sql(
                    "SELECT settled, actual_micro, settled_usage_type, terminal_at "
                    "FROM tr_reservation WHERE reservation_id=@rid",
                    params={"rid": m_rid},
                    param_types={"rid": pt.STRING},
                )))
                (m_ku, m_kbyok) = next(iter(snap.execute_sql(
                    "SELECT usage, byok_usage FROM tr_key_limit WHERE key_hash=@kh AND shard=0",
                    params={"kh": m_auth.key_hash},
                    param_types={"kh": pt.STRING},
                )))
            assert m_zra is not None and "zero_reap_at" not in json.loads(m_payload)
            assert m_typed_gid is None
            assert (m_res_settled, m_res_actual, m_res_sut) == (True, 0, "Credits")
            assert (m_ku, m_kbyok) == (0, 0)
            expect_retention = mode == "reaper"
            assert (m_auth_term is not None) is expect_retention
            assert (m_res_term is not None) is expect_retention
            assert _table_counts(database, m_gid, m_bench_id) == (0, 0, 0)

            after = store.typed_record_zero_reap_settle(
                m_auth.id,
                generation=m_gen,
                mark_intent="settle" if mode == "settle_first" else None,
                now=FIXED_NOW,
            )
            assert after is not None and after[0].finalized is True
            assert after[1].finalized_generation_id == m_gid
            assert after[1].finalization_outcome == "refunded"
            assert after[1].finalized_cost_microdollars == 0
            if mode == "settle_first":
                m_intent = outbox.get(m_auth.id, "settle")
                assert m_intent is not None and m_intent.status == "done"
                with database.snapshot(multi_use=True) as snap:
                    (sf_gen_payload,) = next(iter(snap.execute_sql(
                        "SELECT payload FROM tr_generation WHERE generation_id=@gid",
                        params={"gid": m_gid},
                        param_types={"gid": pt.STRING},
                    )))
                    (sf_auth_term,) = next(iter(snap.execute_sql(
                        "SELECT terminal_at FROM tr_gateway_authorization WHERE authorization_id=@aid",
                        params={"aid": m_auth.id},
                        param_types={"aid": pt.STRING},
                    )))
                    (sf_res_term,) = next(iter(snap.execute_sql(
                        "SELECT terminal_at FROM tr_reservation WHERE reservation_id=@rid",
                        params={"rid": m_rid},
                        param_types={"rid": pt.STRING},
                    )))
                assert json.loads(sf_gen_payload)["total_cost_microdollars"] == 0
                assert sf_auth_term is not None and sf_res_term is not None
            assert (
                store.typed_record_zero_reap_settle(
                    m_auth.id, generation=m_gen, mark_intent=None, now=FIXED_NOW
                )
                is None
            )
            assert _table_counts(database, m_gid, m_bench_id) == (1, 1, 1)


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize("zero_reap", [True, False])
def test_native_the_reapers_commit_leaves_a_row_with_an_intent_open(
    native_emulator_resources: tuple[Any, str],
    backend: str,
    zero_reap: bool,
) -> None:
    """`unless_intent` reads the row's intents in the commit: while one is
    pending or dead nothing is written, and once it is done the same call
    writes."""
    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        outbox = SpannerSettleOutbox(database, pt)
        auth, rid = _seed_leased_row(database, suffix="unl-" + uuid4().hex[:8])
        outbox.enqueue(
            SettleOutboxRow(
                authorization_id=auth.id,
                intent_kind="refund",
                settle_origin="typed",
                actual_cost_micro=0,
                reservation_id=rid,
                selected_endpoint_id=auth.endpoint_id,
                model_id=auth.model_id,
                selected_usage_type="Credits",
                settle_body=_native_older_body(auth, 0).model_dump_json(exclude_none=True),
            ),
            initial_delay_seconds=60,
        )

        def status(value: str) -> None:
            assert database.run_in_transaction(lambda tx: tx.execute_update(
                "UPDATE tr_settle_outbox SET status=@status WHERE authorization_id=@aid",
                params={"status": value, "aid": auth.id},
                param_types={"status": pt.STRING, "aid": pt.STRING},
            )) == 1

        def reap() -> Any:
            return store.typed_finalize_leased_result(
                auth.id, success=False, actual_microdollars=0, selected_usage_type=UsageType.CREDITS,
                start_retention=True, unless_intent=True, zero_reap=zero_reap,
            )

        for waiting in ("pending", "dead"):
            status(waiting)
            assert reap() is None
            left = store.get_gateway_authorization(auth.id)
            assert left is not None and not left.settled and left.zero_reap_at is None
        status("done")
        assert reap() is not None
        ended = store.get_gateway_authorization(auth.id)
        assert ended is not None and ended.settled and ended.finalization_outcome == "refunded"


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_reap_guards_and_trace_preservation(
    native_emulator_resources: tuple[Any, str],
    backend: str,
) -> None:
    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True

        for tag, seed_mark in (
            ("unmk", lambda a, r: _mark_zero_reap(database, a, r, mark=False)),
            ("open", lambda _a, _r: None),
            (
                "done",
                lambda a, r: _mark_zero_reap(
                    database, a, r, mark=True, typed_generation_id="gen-preexisting"
                ),
            ),
        ):
            auth, rid = _seed_leased_row(database, suffix=f"{tag}-{uuid4().hex[:8]}")
            seed_mark(auth, rid)
            gen = _sample_generation(auth)
            bench_id = _benchmark_id(store, auth, gen)
            assert store.typed_record_zero_reap_settle(auth.id, generation=gen, now=FIXED_NOW) is None
            assert _table_counts(database, generation_id_for_authorization(auth.id), bench_id) == (0, 0, 0)

        # Deleting a zero-reaped authorization row removes its zero-reap mark
        # from tr_gateway_authorization_by_zero_reap and makes later zero-reap
        # settle writes a no-op.
        deleted_auth, deleted_rid = _seed_leased_row(database, suffix="del-" + uuid4().hex[:8])
        _mark_zero_reap(database, deleted_auth, deleted_rid, mark=True)
        index_sql = (
            "SELECT authorization_id "
            "FROM tr_gateway_authorization@{FORCE_INDEX=tr_gateway_authorization_by_zero_reap} "
            "WHERE zero_reap_at IS NOT NULL AND authorization_id=@aid"
        )
        with database.snapshot() as snap:
            indexed = list(
                snap.execute_sql(index_sql, params={"aid": deleted_auth.id}, param_types={"aid": pt.STRING})
            )
        assert indexed == [[deleted_auth.id]]
        with database.batch() as batch:
            batch.delete("tr_gateway_authorization", KeySet(keys=[[deleted_auth.id]]))
            batch.delete("tr_reservation", KeySet(keys=[[deleted_rid]]))
        with database.snapshot() as snap:
            indexed_after = list(
                snap.execute_sql(index_sql, params={"aid": deleted_auth.id}, param_types={"aid": pt.STRING})
            )
        assert indexed_after == []
        del_gen = _sample_generation(deleted_auth)
        del_bench_id = _benchmark_id(store, deleted_auth, del_gen)
        assert store.typed_record_zero_reap_settle(deleted_auth.id, generation=del_gen, now=FIXED_NOW) is None
        assert _table_counts(database, generation_id_for_authorization(deleted_auth.id), del_bench_id) == (0, 0, 0)

        # Existing authorize-time gateway_request_id is preserved by COALESCE.
        traced, traced_rid = _seed_leased_row(
            database, suffix="trc-" + uuid4().hex[:8], gateway_request_id=TRACE_AUTH
        )
        _mark_zero_reap(database, traced, traced_rid, mark=True)
        res = store.typed_record_zero_reap_settle(
            traced.id,
            generation=_sample_generation(traced, gateway_request_id=TRACE_SETTLE),
            now=FIXED_NOW,
        )
        assert res is not None
        with database.snapshot() as snap:
            reread = read_gateway_authorization(snap, pt, traced.id)
        assert reread is not None and reread.gateway_request_id == TRACE_AUTH


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_reap_settle_concurrent_race_writes_once(
    native_emulator_resources: tuple[Any, str],
    backend: str,
) -> None:
    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        auth, rid = _seed_leased_row(database, suffix="race-" + uuid4().hex[:10])
        _mark_zero_reap(database, auth, rid, mark=True)
        gen = _sample_generation(auth)
        expected_gid = generation_id_for_authorization(auth.id)
        bench_id = _benchmark_id(store, auth, gen)

        ready = Barrier(2)

        class _BarrierAfterAuthReadTx:
            def __init__(self, inner: Any, state: dict[str, bool]) -> None:
                self._inner = inner
                self._state = state

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

            def execute_sql(self, sql: str, *args: Any, **kwargs: Any) -> Any:
                if self._state["armed"] and "FROM tr_gateway_authorization" in sql:
                    self._state["armed"] = False
                    try:
                        rows = list(self._inner.execute_sql(sql, *args, **kwargs))
                    except Aborted:
                        # The Spanner emulator admits one active read-write
                        # transaction at a time and aborts the second reader;
                        # release the barrier so the first transaction can
                        # commit before this worker retries.
                        ready.wait(timeout=20)
                        raise
                    ready.wait(timeout=20)
                    return rows
                return self._inner.execute_sql(sql, *args, **kwargs)

        class _RacingDatabase:
            def __init__(self, inner: Any) -> None:
                self._inner = inner
                self._state = {"armed": True}

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

            def run_in_transaction(self, callback: Any, **kwargs: Any) -> Any:
                def run(tx: Any) -> Any:
                    return callback(_BarrierAfterAuthReadTx(tx, self._state))

                return self._inner.run_in_transaction(run, **kwargs)

        def worker(_index: int) -> Any:
            with emulator_store(instance_id) as worker_store:
                worker_store.request_record_write_mode = "typed"
                worker_store._generation_records_enabled = True
                worker_db = worker_store._database
                racing = _RacingDatabase(worker_db)
                worker_store._database = racing
                try:
                    return worker_store.typed_record_zero_reap_settle(
                        auth.id, generation=gen, mark_intent=None, now=FIXED_NOW
                    )
                except BaseException:
                    if racing._state["armed"]:
                        ready.abort()
                    raise
                finally:
                    worker_store._database = worker_db

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(worker, range(2)))

        assert len([o for o in outcomes if o is not None]) == 1
        assert len([o for o in outcomes if o is None]) == 1
        assert _table_counts(database, expected_gid, bench_id) == (1, 1, 1)


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_reap_admission_and_intent_conflict(
    native_emulator_resources: tuple[Any, str],
    backend: str,
) -> None:
    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        outbox = SpannerSettleOutbox(database, pt)

        def _row(auth: GatewayAuthorization, rid: str, *, payload_hash: str) -> SettleOutboxRow:
            return SettleOutboxRow(
                authorization_id=auth.id,
                intent_kind="settle",
                settle_origin="typed",
                actual_cost_micro=420,
                reservation_id=rid,
                selected_endpoint_id=auth.endpoint_id,
                model_id=auth.model_id,
                selected_usage_type="Credits",
                settle_body=_native_older_body(auth, 40).model_dump_json(exclude_none=True),
                async_version=1,
                workspace_id=auth.workspace_id,
                snapshot_hash="s" * 64,
                payload_hash=payload_hash,
            )

        # Memory-handoff zero-reap admission admits marked rows without a
        # generation and rejects unmarked closed rows and rows with a generation.
        marked_auth, marked_rid = _seed_leased_row(database, suffix="adm-m-" + uuid4().hex[:8])
        _mark_zero_reap(database, marked_auth, marked_rid, mark=True)
        with admit_zero_reap_settle(True):
            enqueue(outbox, _row(marked_auth, marked_rid, payload_hash="h" * 64), time.monotonic() + 30)
        assert outbox.get(marked_auth.id, "settle") is not None

        for tag, seed in (
            ("unmk", lambda a, r: _mark_zero_reap(database, a, r, mark=False)),
            ("done", lambda a, r: _mark_zero_reap(database, a, r, mark=True, typed_generation_id="gen-done")),
        ):
            closed_auth, closed_rid = _seed_leased_row(database, suffix=f"adm-{tag}-" + uuid4().hex[:8])
            seed(closed_auth, closed_rid)
            with admit_zero_reap_settle(True), pytest.raises(ReservationNotOpen):
                enqueue(outbox, _row(closed_auth, closed_rid, payload_hash="h" * 64), time.monotonic() + 30)
            assert outbox.get(closed_auth.id, "settle") is None

        # Conflicting async-v1 payload hash rolls back the zero-reap write.
        gen = _sample_generation(marked_auth)
        expected_gid = generation_id_for_authorization(marked_auth.id)
        bench_id = _benchmark_id(store, marked_auth, gen)
        with pytest.raises(ZeroReapIntentConflict):
            store.typed_record_zero_reap_settle(
                marked_auth.id,
                generation=gen,
                mark_intent="settle",
                intent_payload_hash="x" * 64,
                now=FIXED_NOW,
            )
        assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)
        reread = store.get_gateway_authorization(marked_auth.id)
        assert reread is not None and reread.finalized_generation_id is None

        # Matching payload hash commits records and marks the pending intent done in one commit.
        res = store.typed_record_zero_reap_settle(
            marked_auth.id,
            generation=gen,
            mark_intent="settle",
            intent_payload_hash="h" * 64,
            now=FIXED_NOW,
        )
        assert res is not None and res[0].outbox_marked is True
        intent = outbox.get(marked_auth.id, "settle")
        assert intent is not None and intent.status == "done"
        assert _table_counts(database, expected_gid, bench_id) == (1, 1, 1)


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize(
    "path",
    ["older_reconcile_async", "async_sync", "memory_dead_duplicate"],
)
def test_native_zero_reap_abandonment_guard_at_transaction_boundary(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    path: str,
) -> None:
    """Should-fix 3 on native Spanner: flipping a matching dead async-v1 intent
    to release_approved after the caller's last lookup and immediately before
    typed_record_zero_reap_settle rejects and commits zero records across all
    three reconciliation paths."""
    import copy

    from fastapi import HTTPException

    from tests.test_async_settle_handler import WIRE
    from tests.test_async_settle_memory import ParkedThread
    from tests.test_async_settle_ticket import runtime as async_runtime
    from tests.test_async_settle_ticket import settings as async_settings
    from tests.test_zero_reap_settle_readers import CATALOG_CASE
    from trusted_router import billing_snapshot as billing
    from trusted_router.schemas import GatewaySettleRequest
    from trusted_router.services import async_settle_memory as async_memory
    from trusted_router.services.async_settle import (
        Admission,
        AdmissionCache,
        DrainHealth,
        snapshot_projection,
    )

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        handoff_mode = "memory" if path == "memory_dead_duplicate" else "outbox"
        cfg = async_settings(
            settle_outbox_enabled=True,
            service_surface="combined",
            async_settle_handoff_mode=handoff_mode,
        )
        store.trust_settings = cfg
        configure_store(store)
        try:
            rt = async_runtime()
            now_epoch = int(time.time())
            suffix = f"sf3-{path[:8]}-{uuid4().hex[:8]}"
            auth, rid = _seed_leased_row(
                database,
                suffix=suffix,
                expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
            )
            cfg.fastpath_pilot_workspaces = auth.workspace_id
            cfg.parse_fastpath_pilot()
            cfg.async_settle_fastpath_overlap_workspaces = auth.workspace_id
            cfg.parse_fastpath_overlap_workspaces()
            auth.invocation_nonce = "nonce-v1"
            snapshot = billing.parse_snapshot(json.dumps(CATALOG_CASE["snapshot"]))
            context = billing.Eligibility()
            projection = snapshot_projection(
                authorization=auth,
                snapshot=snapshot,
                requested=context,
                runtime=rt,
                settings=cfg,
                now=now_epoch,
            )
            expected_gid = generation_id_for_authorization(auth.id)
            body = copy.deepcopy(WIRE)
            body.update(
                billing_snapshot=snapshot.model_dump(mode="json"),
                settlement_ticket=projection["settlement_ticket"],
                raw_usage=copy.deepcopy(CATALOG_CASE["raw_usage"]),
                observed=context.model_dump(),
            )
            body["terminal"].update(
                authorization_id=auth.id,
                generation_id=expected_gid,
                workspace_id=auth.workspace_id,
                key_id=auth.key_hash,
                snapshot_hash=projection["billing_snapshot_hash"],
                selected_endpoint=CATALOG_CASE["selected_endpoint"],
                route_type=context.route_type,
                streamed=context.streamed,
                terminal_kind="settle",
                usage=copy.deepcopy(CATALOG_CASE["expected_normalized_usage"]),
                charge_micro=CATALOG_CASE["expected_charge_micro"],
            )
            parsed = async_settle_handler.parse(json.dumps(body).encode())
            claims = async_settle_handler.verify(parsed, rt, "settle", now_epoch)
            row = async_settle_handler.intent(parsed, claims, async_settle_handler.price(parsed))
            outbox = SpannerSettleOutbox(database, pt, async_fence=True)
            enqueue(outbox, row, time.monotonic() + 30)
            database.run_in_transaction(
                lambda tx: tx.execute_update(
                    "UPDATE tr_settle_outbox SET status='dead', attempts=8, "
                    "last_error='exhausted', next_attempt_at=NULL "
                    "WHERE authorization_id=@aid AND intent_kind='settle'",
                    params={"aid": auth.id},
                    param_types={"aid": pt.STRING},
                )
            )
            _mark_zero_reap(database, auth, rid, mark=True)

            orig_record = SpannerStore.typed_record_zero_reap_settle
            flipped = {"n": 0}

            def abandon_at_txn_boundary(
                self: Any, authorization_id: str, *args: Any, **kwargs: Any
            ) -> Any:
                if authorization_id == auth.id and kwargs.get("intent_payload_hash") is not None:
                    flipped["n"] += 1
                    database.run_in_transaction(
                        lambda tx: tx.execute_update(
                            "UPDATE tr_settle_outbox SET status='release_approved', next_attempt_at=NULL "
                            "WHERE authorization_id=@aid AND intent_kind='settle'",
                            params={"aid": auth.id},
                            param_types={"aid": pt.STRING},
                        )
                    )
                return orig_record(self, authorization_id, *args, **kwargs)

            monkeypatch.setattr(SpannerStore, "typed_record_zero_reap_settle", abandon_at_txn_boundary)

            if path == "memory_dead_duplicate":
                now_mono = time.monotonic()
                cache = AdmissionCache(lambda _ws: Admission(0, 2), clock=time.monotonic)
                cache.health = DrainHealth(now_mono, 0)
                cache.entries[auth.workspace_id] = (now_mono, Admission(0, 2))
                rt.admission = cache
                writer = async_memory.MemoryHandoff(clock=time.monotonic)
                writer.thread = ParkedThread()
                rt.memory = writer
                resp = async_settle_handler.handle(
                    json.dumps(body).encode(),
                    kind="settle",
                    runtime=rt,
                    settings=cfg,
                    started=time.monotonic() + 28,
                    synchronous=False,
                )
                assert resp.status_code == 202
                assert writer.write_once() is True
                assert not writer.index and writer.lost == 0
            elif path == "older_reconcile_async":
                older_body = GatewaySettleRequest(
                    authorization_id=auth.id,
                    request_id=f"req-sf3-{auth.id}",
                    elapsed_seconds=1.25,
                    status="success",
                    finish_reason="stop",
                    gateway_request_id=TRACE_SETTLE,
                    actual_input_tokens=90,
                    actual_output_tokens=40,
                    selected_model=auth.model_id,
                    selected_endpoint=auth.endpoint_id,
                )
                with pytest.raises(HTTPException) as caught:
                    gateway._settle_gateway_authorization(older_body, success=True, settings=cfg)
                assert caught.value.status_code == 409
                assert "abandoned" in str(caught.value.detail).lower()
            else:
                with pytest.raises(HTTPException) as caught:
                    async_settle_handler.handle(
                        json.dumps(body).encode(),
                        kind="settle",
                        runtime=rt,
                        settings=cfg,
                        started=time.monotonic() + 28,
                        synchronous=True,
                    )
                assert caught.value.status_code == 409
                assert "abandoned" in str(caught.value.detail).lower()

            assert flipped["n"] == 1
            bench_id = _benchmark_id(store, auth, _sample_generation(auth))
            assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)
            reread = store.get_gateway_authorization(auth.id)
            assert reread is not None and reread.finalized_generation_id is None
            intent = outbox.get(auth.id, "settle")
            assert intent is not None and intent.status == "release_approved"
        finally:
            configure_store(InMemoryStore())


def _front_door_client(charge: int) -> fd.FrontDoorClient:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/settle":
            return httpx.Response(200, json={"Status": "won", "Kind": "settle", "Charge": charge})
        if request.url.path == "/v1/refund":
            return httpx.Response(200, json={"Status": "won", "Kind": "refund", "Charge": 0})
        return httpx.Response(200, json={"Status": "pending"})

    return fd.FrontDoorClient(
        lambda _budget: ("10.0.0.1:8080",),
        timeout_seconds=60.0,
        clock=lambda: 0.0,
        transport=httpx.MockTransport(handle),
    )


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize("path", ["older", "async_sync", "drain"])
def test_native_zero_reap_lost_race_duplicate_generation_recovers_all_paths(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    path: str,
) -> None:
    """When a competing zero-reap refund and zero-reap settle both commit before
    typed_finalize_leased_result, the duplicate generation INSERT fails the batch;
    recovery reads outside the rolled-back transaction on real emulator semantics."""
    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        configure_store(store)
        try:
            monkeypatch.setattr(gateway, "_fastpath_client", _front_door_client(420))
            cfg = Settings(
                environment="test",
                service_surface="combined",
                settle_outbox_enabled=True,
                settle_outbox_fast_drain_enabled=False,
            )
            suffix = f"lr-{path}-{uuid4().hex[:8]}"
            ws = "ws-zr-" + suffix
            _raw, api_key = store.api_keys.create(
                workspace_id=ws,
                name="zr-" + suffix,
                creator_user_id=None,
                usage_shard_count=1,
            )
            auth, rid = _seed_leased_row(
                database,
                suffix=suffix,
                key_hash=api_key.hash,
                expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
            )
            gen = _sample_generation(auth)
            expected_gid = generation_id_for_authorization(auth.id)
            bench_id = _benchmark_id(store, auth, gen)
            settle_body_json = json.dumps(
                {
                    "authorization_id": auth.id,
                    "request_id": "req-native-" + auth.id,
                    "elapsed_seconds": 1.25,
                    "status": "success",
                    "finish_reason": "stop",
                    "gateway_request_id": TRACE_SETTLE,
                    "actual_input_tokens": 120,
                    "actual_output_tokens": 45,
                    "selected_model": auth.model_id,
                    "selected_endpoint": auth.endpoint_id,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            outbox = SpannerSettleOutbox(database, pt)
            orig_finalize = SpannerStore.typed_finalize_leased_result
            saw_race = {"n": 0}

            def competing_refund_and_settle(
                self: Any, authorization_id: str, *args: Any, **kwargs: Any
            ) -> Any:
                if authorization_id == auth.id and saw_race["n"] == 0:
                    _mark_zero_reap(database, auth, rid, mark=True)
                    assert (
                        store.typed_record_zero_reap_settle(
                            auth.id, generation=gen, mark_intent=None, now=FIXED_NOW
                        )
                        is not None
                    )
                    try:
                        return orig_finalize(self, authorization_id, *args, **kwargs)
                    except ZeroReapAuthorizationSettled:
                        saw_race["n"] += 1
                        raise
                return orig_finalize(self, authorization_id, *args, **kwargs)

            monkeypatch.setattr(
                SpannerStore, "typed_finalize_leased_result", competing_refund_and_settle
            )

            if path == "older":
                intent = SettleOutboxRow(
                    authorization_id=auth.id,
                    intent_kind="settle",
                    settle_origin="typed",
                    actual_cost_micro=420,
                    reservation_id=rid,
                    selected_endpoint_id=auth.endpoint_id,
                    model_id=auth.model_id,
                    selected_usage_type="Credits",
                    settle_body=settle_body_json,
                )
                data = gateway._settle_leased_authorization(
                    auth,
                    settings=cfg,
                    success=True,
                    actual_cost=420,
                    selected_usage_type=UsageType.CREDITS,
                    generation=gen,
                    refund_benchmark=None,
                    settle_intent=intent,
                    typed_store=store,
                    background_tasks=None,
                    customer_billing_event=False,
                    generation_model_id=auth.model_id,
                    generation_provider=auth.provider,
                )["data"]
                assert data["already_settled"] is True
                assert data["finalization_outcome"] == "refunded"
                assert data["cost_microdollars"] == 0
                # The race recovery leaves the older wire's enqueued settle
                # intent pending; draining it resolves the row without writing
                # a second generation, activity row, or benchmark.
                pending_intent = outbox.get(auth.id, "settle")
                assert pending_intent is not None and pending_intent.status == "pending"
                database.run_in_transaction(
                    lambda tx: tx.execute_update(
                        "UPDATE tr_settle_outbox SET next_attempt_at=@due "
                        "WHERE authorization_id=@aid AND intent_kind='settle'",
                        params={"due": dt.datetime(2020, 1, 1, tzinfo=dt.UTC), "aid": auth.id},
                        param_types={"due": pt.TIMESTAMP, "aid": pt.STRING},
                    )
                )
                drain_result = settle_outbox_drain.drain_settle_outbox(10, settings=cfg)
                assert drain_result["outcomes"]["already_settled_with_charge"] >= 1
                assert drain_result["outcomes"].get("error", 0) == 0
                intent_after = outbox.get(auth.id, "settle")
                assert (
                    intent_after is not None
                    and intent_after.status == "done"
                    and intent_after.last_error is None
                )
                assert _table_counts(database, expected_gid, bench_id) == (1, 1, 1)
            elif path == "async_sync":
                async_row = SettleOutboxRow(
                    authorization_id=auth.id,
                    intent_kind="settle",
                    settle_origin="typed",
                    actual_cost_micro=420,
                    reservation_id=rid,
                    selected_endpoint_id=auth.endpoint_id,
                    model_id=auth.model_id,
                    selected_usage_type="Credits",
                    settle_body=settle_body_json,
                    async_version=1,
                    workspace_id=auth.workspace_id,
                    snapshot_hash="s" * 64,
                    payload_hash="p" * 64,
                )
                resp = async_settle_handler.finish(async_row, outbox, surface="combined")
                assert resp.status_code == 200
                view = json.loads(resp.body)["data"]["trusted_router_settlement"]
                assert view["settlement_status"] == "refunded"
                assert view["cost_microdollars"] == 0
            else:
                drain_row = SettleOutboxRow(
                    authorization_id=auth.id,
                    intent_kind="settle",
                    settle_origin="typed",
                    actual_cost_micro=420,
                    reservation_id=rid,
                    selected_endpoint_id=auth.endpoint_id,
                    model_id=auth.model_id,
                    selected_usage_type="Credits",
                    settle_body=settle_body_json,
                )
                outbox.enqueue(drain_row, initial_delay_seconds=0)
                database.run_in_transaction(
                    lambda tx: tx.execute_update(
                        "UPDATE tr_settle_outbox SET next_attempt_at=@due "
                        "WHERE authorization_id=@aid AND intent_kind='settle'",
                        params={"due": dt.datetime(2020, 1, 1, tzinfo=dt.UTC), "aid": auth.id},
                        param_types={"due": pt.TIMESTAMP, "aid": pt.STRING},
                    )
                )
                drain_result = settle_outbox_drain.drain_settle_outbox(10, settings=cfg)
                assert drain_result["outcomes"]["already_settled_with_charge"] >= 1
                assert drain_result["outcomes"].get("error", 0) == 0
                intent_after = outbox.get(auth.id, "settle")
                assert (
                    intent_after is not None
                    and intent_after.status == "done"
                    and intent_after.last_error is None
                )

            assert saw_race["n"] == 1
            assert _table_counts(database, expected_gid, bench_id) == (1, 1, 1)
        finally:
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize("existing_status", ["pending", "dead"])
def test_native_excluded_cohort_duplicate_reconciles_zero_reap(
    native_emulator_resources: tuple[Any, str],
    backend: str,
    existing_status: str,
) -> None:
    """An excluded-cohort async duplicate on a zero-reaped authorization must
    reconcile and write all three records before answering 200 refunded on the
    native emulator."""
    import copy

    from tests.test_async_settle_handler import WIRE
    from tests.test_async_settle_ticket import runtime as async_runtime
    from tests.test_async_settle_ticket import settings as async_settings
    from tests.test_zero_reap_settle_readers import CATALOG_CASE
    from trusted_router import billing_snapshot as billing
    from trusted_router.services.async_settle import snapshot_projection

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = async_settings(
            settle_outbox_enabled=True,
            service_surface="combined",
            async_settle_handoff_mode="outbox",
        )
        store.trust_settings = cfg
        configure_store(store)
        try:
            rt = async_runtime()
            now_epoch = int(time.time())
            suffix = f"excl-{existing_status}-{uuid4().hex[:8]}"
            auth, rid = _seed_leased_row(
                database,
                suffix=suffix,
                expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
            )
            cfg.fastpath_pilot_workspaces = auth.workspace_id
            cfg.parse_fastpath_pilot()
            cfg.async_settle_fastpath_overlap_workspaces = auth.workspace_id
            cfg.parse_fastpath_overlap_workspaces()
            auth.invocation_nonce = "nonce-v1"
            snapshot = billing.parse_snapshot(json.dumps(CATALOG_CASE["snapshot"]))
            context = billing.Eligibility()
            projection = snapshot_projection(
                authorization=auth,
                snapshot=snapshot,
                requested=context,
                runtime=rt,
                settings=cfg,
                now=now_epoch,
            )
            expected_gid = generation_id_for_authorization(auth.id)
            body = copy.deepcopy(WIRE)
            body.update(
                billing_snapshot=snapshot.model_dump(mode="json"),
                settlement_ticket=projection["settlement_ticket"],
                raw_usage=copy.deepcopy(CATALOG_CASE["raw_usage"]),
                observed=context.model_dump(),
            )
            body["terminal"].update(
                authorization_id=auth.id,
                generation_id=expected_gid,
                workspace_id=auth.workspace_id,
                key_id=auth.key_hash,
                snapshot_hash=projection["billing_snapshot_hash"],
                selected_endpoint=CATALOG_CASE["selected_endpoint"],
                route_type=context.route_type,
                streamed=context.streamed,
                terminal_kind="settle",
                usage=copy.deepcopy(CATALOG_CASE["expected_normalized_usage"]),
                charge_micro=CATALOG_CASE["expected_charge_micro"],
            )
            parsed = async_settle_handler.parse(json.dumps(body).encode())
            claims = async_settle_handler.verify(parsed, rt, "settle", now_epoch)
            row = async_settle_handler.intent(parsed, claims, async_settle_handler.price(parsed))
            outbox = SpannerSettleOutbox(database, pt)
            enqueue(outbox, row, time.monotonic() + 30)
            if existing_status == "dead":
                database.run_in_transaction(
                    lambda tx: tx.execute_update(
                        "UPDATE tr_settle_outbox SET status='dead', attempts=8, "
                        "last_error='exhausted', next_attempt_at=NULL "
                        "WHERE authorization_id=@aid AND intent_kind='settle'",
                        params={"aid": auth.id},
                        param_types={"aid": pt.STRING},
                    )
                )
            _mark_zero_reap(database, auth, rid, mark=True)

            excluded_body = copy.deepcopy(body)
            excluded_body["observed"]["tool_cost"] = True
            resp = async_settle_handler.handle(
                json.dumps(excluded_body).encode(),
                kind="settle",
                runtime=rt,
                settings=cfg,
                started=time.monotonic() + 28,
                synchronous=False,
            )

            assert resp.status_code == 200
            view = json.loads(resp.body)["data"]["trusted_router_settlement"]
            assert view["settlement_status"] == "refunded"
            assert view["cost_microdollars"] == 0
            bench_id = _benchmark_id(store, auth, _sample_generation(auth))
            assert _table_counts(database, expected_gid, bench_id) == (1, 1, 1)
            reread = store.get_gateway_authorization(auth.id)
            assert reread is not None and reread.finalized_generation_id == expected_gid
            if existing_status == "pending":
                intent = outbox.get(auth.id, "settle")
                assert intent is not None and intent.status == "done"
        finally:
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize("rejection", ["region", "pilot_overlap", "admission"])
@pytest.mark.parametrize("existing_status", ["pending", "dead"])
def test_native_find_duplicate_rejection_reconciles_zero_reap(
    native_emulator_resources: tuple[Any, str],
    backend: str,
    rejection: str,
    existing_status: str,
) -> None:
    """Region rejection, pilot overlap removal, and admission rejection must
    reconcile a previously accepted async duplicate on a zero-reaped
    authorization and write one generation, activity row, and benchmark before
    answering 200 refunded on the native emulator."""
    import copy

    from tests.test_async_settle_handler import WIRE
    from tests.test_async_settle_ticket import runtime as async_runtime
    from tests.test_async_settle_ticket import settings as async_settings
    from tests.test_zero_reap_settle_readers import CATALOG_CASE
    from trusted_router import billing_snapshot as billing
    from trusted_router.services.async_settle import (
        Admission,
        AdmissionCache,
        DrainHealth,
        admission_cap,
        snapshot_projection,
    )

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = async_settings(
            settle_outbox_enabled=True,
            service_surface="combined",
            async_settle_handoff_mode="outbox",
        )
        store.trust_settings = cfg
        configure_store(store)
        try:
            rt = async_runtime()
            now_epoch = int(time.time())
            suffix = f"fdup-{rejection}-{existing_status}-{uuid4().hex[:8]}"
            auth, rid = _seed_leased_row(
                database,
                suffix=suffix,
                expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
            )
            cfg.fastpath_pilot_workspaces = auth.workspace_id
            cfg.parse_fastpath_pilot()
            cfg.async_settle_fastpath_overlap_workspaces = auth.workspace_id
            cfg.parse_fastpath_overlap_workspaces()
            auth.invocation_nonce = "nonce-v1"
            snapshot = billing.parse_snapshot(json.dumps(CATALOG_CASE["snapshot"]))
            context = billing.Eligibility()
            projection = snapshot_projection(
                authorization=auth,
                snapshot=snapshot,
                requested=context,
                runtime=rt,
                settings=cfg,
                now=now_epoch,
            )
            expected_gid = generation_id_for_authorization(auth.id)
            body = copy.deepcopy(WIRE)
            body.update(
                billing_snapshot=snapshot.model_dump(mode="json"),
                settlement_ticket=projection["settlement_ticket"],
                raw_usage=copy.deepcopy(CATALOG_CASE["raw_usage"]),
                observed=context.model_dump(),
            )
            body["terminal"].update(
                authorization_id=auth.id,
                generation_id=expected_gid,
                workspace_id=auth.workspace_id,
                key_id=auth.key_hash,
                snapshot_hash=projection["billing_snapshot_hash"],
                selected_endpoint=CATALOG_CASE["selected_endpoint"],
                route_type=context.route_type,
                streamed=context.streamed,
                terminal_kind="settle",
                usage=copy.deepcopy(CATALOG_CASE["expected_normalized_usage"]),
                charge_micro=CATALOG_CASE["expected_charge_micro"],
            )
            parsed = async_settle_handler.parse(json.dumps(body).encode())
            claims = async_settle_handler.verify(parsed, rt, "settle", now_epoch)
            row = async_settle_handler.intent(parsed, claims, async_settle_handler.price(parsed))
            outbox = SpannerSettleOutbox(database, pt)
            enqueue(outbox, row, time.monotonic() + 30)
            if existing_status == "dead":
                database.run_in_transaction(
                    lambda tx: tx.execute_update(
                        "UPDATE tr_settle_outbox SET status='dead', attempts=8, "
                        "last_error='exhausted', next_attempt_at=NULL "
                        "WHERE authorization_id=@aid AND intent_kind='settle'",
                        params={"aid": auth.id},
                        param_types={"aid": pt.STRING},
                    )
                )
            _mark_zero_reap(database, auth, rid, mark=True)

            if rejection == "region":
                cfg.serving_region = "europe-west4"
                cfg.async_settle_accept_regions = "us-central1"
                cfg.parse_accept_regions()
                assert not cfg.async_settle_accept_region_allowed()
            elif rejection == "pilot_overlap":
                cfg.async_settle_fastpath_overlap_workspaces = ""
                cfg.parse_fastpath_overlap_workspaces()
                assert cfg.async_settle_accept_region_allowed()
                assert not cfg.async_settle_pilot_allows(auth.workspace_id)
            elif rejection == "admission":
                assert cfg.async_settle_accept_region_allowed()
                assert cfg.async_settle_pilot_allows(auth.workspace_id)
                cap = admission_cap(2, cfg.async_settle_pilot_cap_micro)
                assert cap is not None
                cache = AdmissionCache(lambda _ws: Admission(cap + 1, 2), clock=lambda: 10.0)
                cache.health = DrainHealth(10.0, 0)
                rt.admission = cache
                assert not cache.eligible(auth.workspace_id, cfg.async_settle_pilot_cap_micro)
            else:
                raise AssertionError(f"unexpected rejection: {rejection}")

            resp = async_settle_handler.handle(
                json.dumps(body).encode(),
                kind="settle",
                runtime=rt,
                settings=cfg,
                started=time.monotonic() + 28,
                synchronous=False,
            )

            assert resp.status_code == 200
            view = json.loads(resp.body)["data"]["trusted_router_settlement"]
            assert view["settlement_status"] == "refunded"
            assert view["cost_microdollars"] == 0
            bench_id = _benchmark_id(store, auth, _sample_generation(auth))
            assert _table_counts(database, expected_gid, bench_id) == (1, 1, 1)
            reread = store.get_gateway_authorization(auth.id)
            assert reread is not None and reread.finalized_generation_id == expected_gid
            if existing_status == "pending":
                intent = outbox.get(auth.id, "settle")
                assert intent is not None and intent.status == "done"
        finally:
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize(
    "case",
    ["refreshed_before_claim", "competing_retry_during_lease", "control_unchanged"],
)
def test_native_zero_reap_older_wire_frozen_facts_and_lease_interleavings(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    case: str,
) -> None:
    """Must-fix 1 on native Spanner: stale drain candidate refreshed before
    claim retries against the current 40-token body, and an active drain lease's
    frozen 40-token facts win over a competing older-wire 9-token request."""
    from trusted_router.schemas import GatewaySettleRequest
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED, ENQ_REFRESHED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        try:
            suffix = f"mf1-{case[:8]}-{uuid4().hex[:8]}"
            auth, rid = _seed_leased_row(
                database,
                suffix=suffix,
                expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
            )
            outbox = SpannerSettleOutbox(database, pt)

            def _body(output_tokens: int) -> GatewaySettleRequest:
                return GatewaySettleRequest(
                    authorization_id=auth.id,
                    request_id=f"req-mf1-{auth.id}",
                    elapsed_seconds=1.25,
                    status="success",
                    finish_reason="stop",
                    gateway_request_id=TRACE_SETTLE,
                    actual_input_tokens=90,
                    actual_output_tokens=output_tokens,
                    selected_model=auth.model_id,
                    selected_endpoint=auth.endpoint_id,
                )

            def _older_row(output_tokens: int, cost: int) -> SettleOutboxRow:
                return SettleOutboxRow(
                    authorization_id=auth.id,
                    intent_kind="settle",
                    settle_origin="typed",
                    actual_cost_micro=cost,
                    reservation_id=rid,
                    selected_endpoint_id=auth.endpoint_id,
                    model_id=auth.model_id,
                    selected_usage_type="Credits",
                    settle_body=_body(output_tokens).model_dump_json(exclude_none=True),
                )

            def _make_due() -> None:
                database.run_in_transaction(
                    lambda tx: tx.execute_update(
                        "UPDATE tr_settle_outbox SET next_attempt_at=@due "
                        "WHERE authorization_id=@aid AND intent_kind='settle'",
                        params={"due": dt.datetime(2020, 1, 1, tzinfo=dt.UTC), "aid": auth.id},
                        param_types={"due": pt.TIMESTAMP, "aid": pt.STRING},
                    )
                )

            hook_fired = {"n": 0}
            if case == "refreshed_before_claim":
                assert outbox.enqueue(_older_row(9, 142), initial_delay_seconds=0) == ENQ_INSERTED
                _make_due()
                orig_claim_one = SpannerSettleOutbox._claim_one

                def refresh_and_zero_reap_before_claim(
                    self: SpannerSettleOutbox,
                    row: SettleOutboxRow,
                    *,
                    owner: str,
                    lease_until: str,
                ) -> bool:
                    if row.authorization_id == auth.id and hook_fired["n"] == 0:
                        hook_fired["n"] += 1
                        assert json.loads(row.settle_body or "{}")["actual_output_tokens"] == 9
                        assert outbox.enqueue(_older_row(40, 306), initial_delay_seconds=0) == ENQ_REFRESHED
                        _mark_zero_reap(database, auth, rid, mark=True)
                    return orig_claim_one(self, row, owner=owner, lease_until=lease_until)

                monkeypatch.setattr(SpannerSettleOutbox, "_claim_one", refresh_and_zero_reap_before_claim)
                drained = settle_outbox_drain.drain_settle_outbox(10, settings=cfg)
                assert hook_fired["n"] == 1
                assert drained["outcomes"].get("already_settled_with_charge", 0) >= 1
                assert drained["outcomes"].get("error", 0) == 0
            elif case == "competing_retry_during_lease":
                assert outbox.enqueue(_older_row(40, 306), initial_delay_seconds=0) == ENQ_INSERTED
                _make_due()
                orig_apply = settle_outbox_drain.apply_frozen_settle

                def competing_older_retry_before_apply(row: SettleOutboxRow) -> str:
                    if row.authorization_id == auth.id and hook_fired["n"] == 0:
                        hook_fired["n"] += 1
                        assert row.lease_owner is not None
                        _mark_zero_reap(database, auth, rid, mark=True)
                        retry_data = gateway._settle_gateway_authorization(
                            _body(9), success=True, settings=cfg,
                        )["data"]
                        assert retry_data["finalization_outcome"] == "refunded"
                        assert retry_data["cost_microdollars"] == 0
                        leased = outbox.get(auth.id, "settle")
                        assert leased is not None and leased.status == "pending"
                        assert leased.lease_owner == row.lease_owner
                    return orig_apply(row)

                monkeypatch.setattr(
                    settle_outbox_drain, "apply_frozen_settle", competing_older_retry_before_apply,
                )
                drained = settle_outbox_drain.drain_settle_outbox(10, settings=cfg)
                assert hook_fired["n"] == 1
                assert drained["outcomes"].get("already_settled_with_charge", 0) >= 1
                assert drained["outcomes"].get("error", 0) == 0
            else:
                assert outbox.enqueue(_older_row(40, 306), initial_delay_seconds=0) == ENQ_INSERTED
                _make_due()
                _mark_zero_reap(database, auth, rid, mark=True)
                drained = settle_outbox_drain.drain_settle_outbox(10, settings=cfg)
                assert drained["outcomes"].get("already_settled_with_charge", 0) >= 1
                assert drained["outcomes"].get("error", 0) == 0

            expected_gid = generation_id_for_authorization(auth.id)
            bench_id = _benchmark_id(store, auth, _sample_generation(auth))
            assert _table_counts(database, expected_gid, bench_id) == (1, 1, 1)
            with database.snapshot(multi_use=True) as snap:
                gen_rows = list(snap.execute_sql(
                    "SELECT payload FROM tr_generation WHERE generation_id=@gid",
                    params={"gid": expected_gid},
                    param_types={"gid": pt.STRING},
                ))
                act_rows = list(snap.execute_sql(
                    "SELECT payload FROM tr_operational_analytics_outbox "
                    "WHERE event_kind='activity' AND event_id=@gid",
                    params={"gid": expected_gid},
                    param_types={"gid": pt.STRING},
                ))
                bench_rows = list(snap.execute_sql(
                    "SELECT payload FROM tr_analytics_outbox WHERE event_id=@bid",
                    params={"bid": bench_id},
                    param_types={"bid": pt.STRING},
                ))
            assert (len(gen_rows), len(act_rows), len(bench_rows)) == (1, 1, 1)
            gen_payload = json.loads(gen_rows[0][0])
            act_payload = json.loads(act_rows[0][0])
            bench_payload = json.loads(bench_rows[0][0])
            assert gen_payload["tokens_completion"] == 40
            assert gen_payload["total_cost_microdollars"] == 0
            assert act_payload["tokens_completion"] == 40
            assert act_payload["total_cost_microdollars"] == 0
            assert bench_payload["output_tokens"] == 40
            reread = store.get_gateway_authorization(auth.id)
            assert reread is not None
            assert reread.finalized_generation_id == expected_gid
            assert reread.finalized_output_tokens == 40
            assert reread.finalized_cost_microdollars == 0
            assert reread.finalization_outcome == "refunded"
            intent = outbox.get(auth.id, "settle")
            assert intent is not None and intent.status == "done" and intent.settle_body is None
        finally:
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_expired_drain_worker_does_not_record_abandoned_async_intent(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    """Must-fix 2 on native Spanner: Worker A claims an async settle, auth gets
    zero-reap mark, A pauses right before recording, lease expires, Worker B
    claims and marks dead, operator sets release_approved, A resumes and commits
    nothing while intent stays release_approved."""
    import copy
    import threading

    from tests.test_async_settle_handler import WIRE
    from tests.test_async_settle_ticket import runtime as async_runtime
    from tests.test_async_settle_ticket import settings as async_settings
    from tests.test_zero_reap_settle_readers import CATALOG_CASE
    from trusted_router import billing_snapshot as billing
    from trusted_router.services import settle_outbox_worker
    from trusted_router.services.async_settle import snapshot_projection
    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = async_settings(
            settle_outbox_enabled=True,
            service_surface="combined",
            async_settle_handoff_mode="outbox",
        )
        store.trust_settings = cfg
        configure_store(store)
        try:
            rt = async_runtime()
            now_epoch = int(time.time())
            suffix = f"mf2-{uuid4().hex[:10]}"
            auth, rid = _seed_leased_row(
                database,
                suffix=suffix,
                expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
            )
            cfg.fastpath_pilot_workspaces = auth.workspace_id
            cfg.parse_fastpath_pilot()
            cfg.async_settle_fastpath_overlap_workspaces = auth.workspace_id
            cfg.parse_fastpath_overlap_workspaces()
            auth.invocation_nonce = "nonce-v1"
            snapshot = billing.parse_snapshot(json.dumps(CATALOG_CASE["snapshot"]))
            context = billing.Eligibility()
            projection = snapshot_projection(
                authorization=auth,
                snapshot=snapshot,
                requested=context,
                runtime=rt,
                settings=cfg,
                now=now_epoch,
            )
            expected_gid = generation_id_for_authorization(auth.id)
            body = copy.deepcopy(WIRE)
            body.update(
                billing_snapshot=snapshot.model_dump(mode="json"),
                settlement_ticket=projection["settlement_ticket"],
                raw_usage=copy.deepcopy(CATALOG_CASE["raw_usage"]),
                observed=context.model_dump(),
            )
            body["terminal"].update(
                authorization_id=auth.id,
                generation_id=expected_gid,
                workspace_id=auth.workspace_id,
                key_id=auth.key_hash,
                snapshot_hash=projection["billing_snapshot_hash"],
                selected_endpoint=CATALOG_CASE["selected_endpoint"],
                route_type=context.route_type,
                streamed=context.streamed,
                terminal_kind="settle",
                usage=copy.deepcopy(CATALOG_CASE["expected_normalized_usage"]),
                charge_micro=CATALOG_CASE["expected_charge_micro"],
            )
            parsed = async_settle_handler.parse(json.dumps(body).encode())
            claims = async_settle_handler.verify(parsed, rt, "settle", now_epoch)
            row = async_settle_handler.intent(parsed, claims, async_settle_handler.price(parsed))
            outbox = SpannerSettleOutbox(database, pt, async_fence=True)
            enqueue(outbox, row, time.monotonic() + 30)
            database.run_in_transaction(
                lambda tx: tx.execute_update(
                    "UPDATE tr_settle_outbox SET next_attempt_at=@due "
                    "WHERE authorization_id=@aid AND intent_kind='settle'",
                    params={"due": dt.datetime(2020, 1, 1, tzinfo=dt.UTC), "aid": auth.id},
                    param_types={"due": pt.TIMESTAMP, "aid": pt.STRING},
                )
            )

            # 1. Worker A claims the pending async settle through the real claim path.
            candidates_a = [
                r for r in outbox.due(limit=100)
                if r.authorization_id == auth.id and r.async_version == 1
            ]
            claimed_a = outbox.claim_candidates(candidates_a, lease_seconds=300)
            assert len(claimed_a) == 1
            row_a = claimed_a[0]
            assert row_a.lease_owner is not None

            # 2. The authorization receives its zero-reap mark.
            _mark_zero_reap(database, auth, rid, mark=True)

            # 3. Worker A passes _apply_claimed's lease check and pauses right before recording.
            paused_before_record = threading.Event()
            resume_worker_a = threading.Event()
            orig_record = SpannerStore.typed_record_zero_reap_settle

            def pause_before_record(
                self: Any, authorization_id: str, *args: Any, **kwargs: Any
            ) -> Any:
                if authorization_id == auth.id and not paused_before_record.is_set():
                    paused_before_record.set()
                    assert resume_worker_a.wait(timeout=15)
                return orig_record(self, authorization_id, *args, **kwargs)

            def run_worker_a() -> tuple[int, str, int]:
                assert settle_outbox_worker._WORKSPACES.enter(row_a.workspace_id, 1)
                try:
                    return settle_outbox_worker._apply_claimed(
                        outbox,
                        row_a,
                        (None, None),
                        time.monotonic() + 60.0,
                        None,
                        0.0,
                        "combined",
                    )
                finally:
                    settle_outbox_worker._WORKSPACES.leave(row_a.workspace_id)

            monkeypatch.setattr(SpannerStore, "typed_record_zero_reap_settle", pause_before_record)
            with ThreadPoolExecutor(max_workers=1) as pool:
                future_a = pool.submit(run_worker_a)
                try:
                    assert paused_before_record.wait(timeout=15)
                    # 4. Lease expires; Worker B claims the row and marks it dead.
                    database.run_in_transaction(
                        lambda tx: tx.execute_update(
                            "UPDATE tr_settle_outbox SET leased_until=@expired, next_attempt_at=@expired "
                            "WHERE authorization_id=@aid AND intent_kind='settle'",
                            params={"expired": dt.datetime(2020, 1, 1, tzinfo=dt.UTC), "aid": auth.id},
                            param_types={"expired": pt.TIMESTAMP, "aid": pt.STRING},
                        )
                    )
                    candidates_b = [
                        r for r in outbox.due(limit=100)
                        if r.authorization_id == auth.id and r.async_version == 1
                    ]
                    claimed_b = outbox.claim_candidates(candidates_b, lease_seconds=300)
                    assert len(claimed_b) == 1
                    row_b = claimed_b[0]
                    assert row_b.lease_owner is not None and row_b.lease_owner != row_a.lease_owner
                    assert outbox.mark(
                        auth.id,
                        "settle",
                        done=False,
                        error="exhausted",
                        lease_owner=row_b.lease_owner,
                        force_dead=True,
                    ) == "dead"
                    # 5. Operator approves release.
                    database.run_in_transaction(
                        lambda tx: tx.execute_update(
                            "UPDATE tr_settle_outbox SET status='release_approved', next_attempt_at=NULL "
                            "WHERE authorization_id=@aid AND intent_kind='settle'",
                            params={"aid": auth.id},
                            param_types={"aid": pt.STRING},
                        )
                    )
                finally:
                    # 6. Worker A resumes.
                    resume_worker_a.set()
                claimed_count, outcome, recovered = future_a.result(timeout=15)

            assert claimed_count == 1
            assert outcome == ApplyOutcome.ERROR
            assert recovered == 0
            bench_id = _benchmark_id(store, auth, _sample_generation(auth))
            assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)
            reread = store.get_gateway_authorization(auth.id)
            assert reread is not None and reread.finalized_generation_id is None
            intent = outbox.get(auth.id, "settle")
            assert intent is not None and intent.status == "release_approved"
        finally:
            configure_store(InMemoryStore())


def _native_older_body(auth: GatewayAuthorization, output_tokens: int) -> Any:
    from trusted_router.schemas import GatewaySettleRequest

    return GatewaySettleRequest(
        authorization_id=auth.id,
        request_id=f"req-r7-{auth.id}",
        elapsed_seconds=1.25,
        status="success",
        finish_reason="stop",
        gateway_request_id=TRACE_SETTLE,
        actual_input_tokens=90,
        actual_output_tokens=output_tokens,
        selected_model=auth.model_id,
        selected_endpoint=auth.endpoint_id,
    )


def _native_older_row(
    auth: GatewayAuthorization,
    rid: str,
    output_tokens: int,
    cost: int,
    *,
    settle_body: str | None = None,
) -> SettleOutboxRow:
    return SettleOutboxRow(
        authorization_id=auth.id,
        intent_kind="settle",
        settle_origin="typed",
        actual_cost_micro=cost,
        reservation_id=rid,
        selected_endpoint_id=auth.endpoint_id,
        model_id=auth.model_id,
        selected_usage_type="Credits",
        settle_body=(
            settle_body
            if settle_body is not None
            else _native_older_body(auth, output_tokens).model_dump_json(exclude_none=True)
        ),
    )


def _native_make_due(database: Any, auth_id: str) -> None:
    database.run_in_transaction(
        lambda tx: tx.execute_update(
            "UPDATE tr_settle_outbox SET next_attempt_at=@due "
            "WHERE authorization_id=@aid AND intent_kind='settle'",
            params={"due": dt.datetime(2020, 1, 1, tzinfo=dt.UTC), "aid": auth_id},
            param_types={"due": pt.TIMESTAMP, "aid": pt.STRING},
        )
    )


def _native_cleanup_outbox(database: Any, auth_id: str) -> None:
    database.run_in_transaction(
        lambda tx: tx.execute_update(
            "DELETE FROM tr_settle_outbox WHERE authorization_id=@aid",
            params={"aid": auth_id},
            param_types={"aid": pt.STRING},
        )
    )


def _native_assert_recorded_tokens(
    database: Any,
    store: SpannerStore,
    auth: GatewayAuthorization,
    *,
    output_tokens: int,
    expect_done: bool = True,
) -> None:
    expected_gid = generation_id_for_authorization(auth.id)
    bench_id = _benchmark_id(store, auth, _sample_generation(auth))
    assert _table_counts(database, expected_gid, bench_id) == (1, 1, 1)
    with database.snapshot(multi_use=True) as snap:
        gen_rows = list(snap.execute_sql(
            "SELECT payload FROM tr_generation WHERE generation_id=@gid",
            params={"gid": expected_gid},
            param_types={"gid": pt.STRING},
        ))
        act_rows = list(snap.execute_sql(
            "SELECT payload FROM tr_operational_analytics_outbox "
            "WHERE event_kind='activity' AND event_id=@gid",
            params={"gid": expected_gid},
            param_types={"gid": pt.STRING},
        ))
        bench_rows = list(snap.execute_sql(
            "SELECT payload FROM tr_analytics_outbox WHERE event_id=@bid",
            params={"bid": bench_id},
            param_types={"bid": pt.STRING},
        ))
    assert (len(gen_rows), len(act_rows), len(bench_rows)) == (1, 1, 1)
    gen_payload = json.loads(gen_rows[0][0])
    act_payload = json.loads(act_rows[0][0])
    bench_payload = json.loads(bench_rows[0][0])
    assert gen_payload["tokens_completion"] == output_tokens
    assert gen_payload["total_cost_microdollars"] == 0
    assert act_payload["tokens_completion"] == output_tokens
    assert act_payload["total_cost_microdollars"] == 0
    assert bench_payload["output_tokens"] == output_tokens
    reread = store.get_gateway_authorization(auth.id)
    assert reread is not None
    assert reread.finalized_generation_id == expected_gid
    assert reread.finalized_output_tokens == output_tokens
    assert reread.finalized_cost_microdollars == 0
    assert reread.finalization_outcome == "refunded"
    if expect_done:
        intent = SpannerSettleOutbox(database, pt).get(auth.id, "settle")
        assert intent is not None and intent.status == "done" and intent.settle_body is None


def _native_seed_async_row(
    database: Any,
    store: SpannerStore,
    cfg: Settings,
    auth: GatewayAuthorization,
) -> tuple[Any, SettleOutboxRow]:
    import copy

    from tests.test_async_settle_handler import WIRE
    from tests.test_async_settle_ticket import runtime as async_runtime
    from tests.test_zero_reap_settle_readers import CATALOG_CASE
    from trusted_router import billing_snapshot as billing
    from trusted_router.services.async_settle import snapshot_projection

    rt = async_runtime()
    now_epoch = int(time.time())
    cfg.fastpath_pilot_workspaces = auth.workspace_id
    cfg.parse_fastpath_pilot()
    cfg.async_settle_fastpath_overlap_workspaces = auth.workspace_id
    cfg.parse_fastpath_overlap_workspaces()
    auth.invocation_nonce = "nonce-v1"
    snapshot = billing.parse_snapshot(json.dumps(CATALOG_CASE["snapshot"]))
    context = billing.Eligibility()
    projection = snapshot_projection(
        authorization=auth,
        snapshot=snapshot,
        requested=context,
        runtime=rt,
        settings=cfg,
        now=now_epoch,
    )
    expected_gid = generation_id_for_authorization(auth.id)
    body = copy.deepcopy(WIRE)
    body.update(
        billing_snapshot=snapshot.model_dump(mode="json"),
        settlement_ticket=projection["settlement_ticket"],
        raw_usage=copy.deepcopy(CATALOG_CASE["raw_usage"]),
        observed=context.model_dump(),
    )
    body["terminal"].update(
        authorization_id=auth.id,
        generation_id=expected_gid,
        workspace_id=auth.workspace_id,
        key_id=auth.key_hash,
        snapshot_hash=projection["billing_snapshot_hash"],
        selected_endpoint=CATALOG_CASE["selected_endpoint"],
        route_type=context.route_type,
        streamed=context.streamed,
        terminal_kind="settle",
        usage=copy.deepcopy(CATALOG_CASE["expected_normalized_usage"]),
        charge_micro=CATALOG_CASE["expected_charge_micro"],
    )
    parsed = async_settle_handler.parse(json.dumps(body).encode())
    claims = async_settle_handler.verify(parsed, rt, "settle", now_epoch)
    row = async_settle_handler.intent(parsed, claims, async_settle_handler.price(parsed))
    outbox = SpannerSettleOutbox(database, pt, async_fence=True)
    enqueue(outbox, row, time.monotonic() + 30)
    _native_make_due(database, auth.id)
    return outbox, row


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_reap_concurrent_older_wire_refresh_records_corrected_tokens(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    """Must-fix 1 on native Spanner: two concurrent older-wire requests read
    open auth, zero-reap commits, A enqueues 9 and pauses, B refreshes to 40
    and pauses, A resumes first, then B resumes. Records 40 at cost 0."""
    import threading

    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED, ENQ_REFRESHED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r7mf1-{uuid4().hex[:8]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox = SpannerSettleOutbox(database, pt)
            body_nine = _native_older_body(auth, 9)
            body_forty = _native_older_body(auth, 40)

            both_read_open = threading.Event()
            mark_committed = threading.Event()
            a_enqueued = threading.Event()
            b_refreshed = threading.Event()
            resume_a = threading.Event()
            resume_b = threading.Event()
            reads_lock = threading.Lock()
            reads = {"n": 0}

            orig_get_auth = SpannerStore.get_gateway_authorization
            orig_enqueue = SpannerSettleOutbox.enqueue

            def coordinated_get_auth(self: Any, authorization_id: str) -> Any:
                found = orig_get_auth(self, authorization_id)
                if authorization_id == auth.id and found is not None and not found.settled:
                    with reads_lock:
                        if reads["n"] < 2:
                            reads["n"] += 1
                            is_initial = True
                            if reads["n"] == 2:
                                both_read_open.set()
                        else:
                            is_initial = False
                    if is_initial:
                        assert mark_committed.wait(timeout=20)
                return found

            def coordinated_enqueue(
                self: SpannerSettleOutbox,
                row: SettleOutboxRow,
                *args: Any,
                **kwargs: Any,
            ) -> str:
                tokens = json.loads(row.settle_body or "{}").get("actual_output_tokens")
                if row.authorization_id == auth.id and tokens == 9:
                    outcome = orig_enqueue(self, row, *args, **kwargs)
                    assert outcome == ENQ_INSERTED
                    a_enqueued.set()
                    assert resume_a.wait(timeout=20)
                    return outcome
                if row.authorization_id == auth.id and tokens == 40:
                    assert a_enqueued.wait(timeout=20)
                    outcome = orig_enqueue(self, row, *args, **kwargs)
                    assert outcome == ENQ_REFRESHED
                    b_refreshed.set()
                    assert resume_b.wait(timeout=20)
                    return outcome
                return orig_enqueue(self, row, *args, **kwargs)

            monkeypatch.setattr(SpannerStore, "get_gateway_authorization", coordinated_get_auth)
            monkeypatch.setattr(SpannerSettleOutbox, "enqueue", coordinated_enqueue)
            with ThreadPoolExecutor(max_workers=2) as pool:
                fut_a = pool.submit(
                    gateway._settle_gateway_with_admission_sync, body_nine, settings=cfg,
                )
                fut_b = pool.submit(
                    gateway._settle_gateway_with_admission_sync, body_forty, settings=cfg,
                )
                try:
                    assert both_read_open.wait(timeout=20)
                    _mark_zero_reap(database, auth, rid, mark=True)
                    mark_committed.set()
                    assert b_refreshed.wait(timeout=20)
                    durable = outbox.get(auth.id, "settle")
                    assert durable is not None and durable.status == "pending"
                    assert json.loads(durable.settle_body or "{}")["actual_output_tokens"] == 40
                    resume_a.set()
                    data_a = fut_a.result(timeout=20)["data"]
                    resume_b.set()
                    data_b = fut_b.result(timeout=20)["data"]
                finally:
                    mark_committed.set()
                    a_enqueued.set()
                    b_refreshed.set()
                    resume_a.set()
                    resume_b.set()

            for data in (data_a, data_b):
                assert data["already_settled"] is True
                assert data["finalization_outcome"] == "refunded"
                assert data["cost_microdollars"] == 0
            _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=True)

            replay = gateway._settle_gateway_with_admission_sync(body_forty, settings=cfg)["data"]
            assert replay["already_settled"] is True
            assert replay["finalization_outcome"] == "refunded"
            assert replay["cost_microdollars"] == 0
            _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=True)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize(
    "ordering",
    ["mark_on_initial_read", "mark_before_enqueue_leased", "open_control"],
)
def test_native_zero_reap_enq_leased_orderings_and_shape_count(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    ordering: str,
) -> None:
    """Should-fix 2 and should-fix 5 (shape count) on native Spanner."""
    from trusted_router.services import shape_counts
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED, ENQ_LEASED

    fresh_settles = shape_counts.MinuteCounts("settle_shapes", names=shape_counts.SETTLES.names)
    monkeypatch.setattr(shape_counts, "SETTLES", fresh_settles)

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r7sf2-{ordering[:6]}-{uuid4().hex[:6]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox = SpannerSettleOutbox(database, pt)
            body_nine = _native_older_body(auth, 9)
            assert outbox.enqueue(_native_older_row(auth, rid, 40, 306), initial_delay_seconds=0) == ENQ_INSERTED
            _native_make_due(database, auth.id)
            candidates = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
            [claimed] = outbox.claim_candidates(candidates, lease_seconds=300)
            assert claimed.lease_owner is not None

            refill_charges: list[int] = []
            monkeypatch.setattr(
                gateway,
                "_note_leased_refill",
                lambda _auth, charge, **_kw: refill_charges.append(int(charge)),
            )

            if ordering == "mark_on_initial_read":
                _mark_zero_reap(database, auth, rid, mark=True)
                auth_before = store.get_gateway_authorization(auth.id)
                assert auth_before is not None
                expected_sig = shape_counts.older_settle_signature(body_nine, auth_before, success=True)
                data = gateway._settle_gateway_authorization(body_nine, success=True, settings=cfg)["data"]
                assert data["already_settled"] is True
                assert data["finalization_outcome"] == "refunded"
                assert data["cost_microdollars"] == 0
                assert refill_charges == []
                assert fresh_settles.pending() == {expected_sig: 1}
                leased = outbox.get(auth.id, "settle")
                assert leased is not None and leased.status == "pending" and leased.lease_owner == claimed.lease_owner
                _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=False)
            elif ordering == "mark_before_enqueue_leased":
                auth_before = store.get_gateway_authorization(auth.id)
                assert auth_before is not None
                expected_sig = shape_counts.older_settle_signature(body_nine, auth_before, success=True)
                orig_enqueue = SpannerSettleOutbox.enqueue
                seen_enq: list[str] = []

                def mark_then_enq_leased(
                    self: SpannerSettleOutbox, row: SettleOutboxRow, *args: Any, **kwargs: Any,
                ) -> str:
                    if row.authorization_id == auth.id and not seen_enq:
                        _mark_zero_reap(database, auth, rid, mark=True)
                    outcome = orig_enqueue(self, row, *args, **kwargs)
                    if row.authorization_id == auth.id:
                        seen_enq.append(outcome)
                    return outcome

                monkeypatch.setattr(SpannerSettleOutbox, "enqueue", mark_then_enq_leased)
                data = gateway._settle_gateway_authorization(body_nine, success=True, settings=cfg)["data"]
                assert seen_enq == [ENQ_LEASED]
                assert data["already_settled"] is True
                assert data["finalization_outcome"] == "refunded"
                assert data["cost_microdollars"] == 0
                assert refill_charges == []
                assert fresh_settles.pending() == {expected_sig: 1}
                leased = outbox.get(auth.id, "settle")
                assert leased is not None and leased.status == "pending" and leased.lease_owner == claimed.lease_owner
                _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=False)
            else:
                auth_before = store.get_gateway_authorization(auth.id)
                assert auth_before is not None
                expected_sig = shape_counts.older_settle_signature(body_nine, auth_before, success=True)
                data = gateway._settle_gateway_authorization(body_nine, success=True, settings=cfg)["data"]
                assert data["disposition"] == "intent_durable"
                assert len(refill_charges) == 1 and refill_charges[0] > 0
                assert fresh_settles.pending() == {expected_sig: 1}
                expected_gid = generation_id_for_authorization(auth.id)
                bench_id = _benchmark_id(store, auth, _sample_generation(auth))
                assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize("router_offset", [-1, 0, 1])
def test_native_zero_reap_clock_skew_rows_always_record_intent_tokens(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    router_offset: int,
) -> None:
    """Should-fix 3 on native Spanner: router clocks T-1, T, T+1 against drain
    clock T-1 all record 40 tokens while preserving the drain's lease."""
    from trusted_router import storage_gcp_settle_outbox
    from trusted_router.services.settle_outbox_apply import ApplyOutcome, apply_frozen_settle
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r7sf3-{router_offset+1}-{uuid4().hex[:6]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox = SpannerSettleOutbox(database, pt)
            body_nine = _native_older_body(auth, 9)
            expiry = dt.datetime(2026, 12, 12, 12, 5, 0, tzinfo=dt.UTC)
            expiry_iso = expiry.isoformat().replace("+00:00", "Z")
            drain_clock_iso = (expiry - dt.timedelta(seconds=1)).isoformat().replace("+00:00", "Z")
            router_clock_iso = (expiry + dt.timedelta(seconds=router_offset)).isoformat().replace("+00:00", "Z")

            assert outbox.enqueue(_native_older_row(auth, rid, 40, 306), initial_delay_seconds=0) == ENQ_INSERTED
            _native_make_due(database, auth.id)
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(storage_gcp_settle_outbox, "_iso_now", lambda: drain_clock_iso)
                candidates = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
                [claimed] = outbox.claim_candidates(candidates, lease_seconds=1)
            assert claimed.lease_owner is not None and claimed.leased_until == expiry_iso
            _mark_zero_reap(database, auth, rid, mark=True)

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(storage_gcp_settle_outbox, "_iso_now", lambda: router_clock_iso)
                data = gateway._settle_gateway_authorization(body_nine, success=True, settings=cfg)["data"]

            assert data["already_settled"] is True
            assert data["finalization_outcome"] == "refunded"
            assert data["cost_microdollars"] == 0
            leased = outbox.get(auth.id, "settle")
            assert leased is not None and leased.status == "pending" and leased.lease_owner == claimed.lease_owner
            _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=False)

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(storage_gcp_settle_outbox, "_iso_now", lambda: drain_clock_iso)
                outcome = apply_frozen_settle(claimed)
                assert outcome == ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE
                settle_outbox_drain._resolve_row(outbox, claimed, outcome, error_note=None)
            _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=True)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize("delegation", ["leased_older", "async_intent"])
@pytest.mark.parametrize("exc_kind", ["unknown", "deadline"])
@pytest.mark.parametrize("phase", ["after_commit", "before_commit"])
def test_native_zero_reap_delegated_uncertain_commit_reconciliation(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    delegation: str,
    exc_kind: str,
    phase: str,
) -> None:
    """Should-fix 4 on native Spanner: Unknown and DeadlineExceeded after commit
    reconcile to refunded at zero; before commit answer 503."""
    from fastapi import HTTPException
    from google.api_core.exceptions import DeadlineExceeded, Unknown

    from tests.test_async_settle_ticket import settings as async_settings
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = async_settings(
            settle_outbox_enabled=True,
            service_surface="combined",
            async_settle_handoff_mode="outbox",
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r7sf4-{delegation[:3]}-{exc_kind[:2]}-{phase[:2]}-{uuid4().hex[:5]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            body_nine = _native_older_body(auth, 9)
            if delegation == "leased_older":
                outbox = SpannerSettleOutbox(database, pt)
                assert outbox.enqueue(_native_older_row(auth, rid, 40, 306), initial_delay_seconds=0) == ENQ_INSERTED
                _native_make_due(database, auth.id)
                candidates = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
                [claimed] = outbox.claim_candidates(candidates, lease_seconds=300)
                assert claimed.lease_owner is not None
            else:
                _native_seed_async_row(database, store, cfg, auth)
            _mark_zero_reap(database, auth, rid, mark=True)

            exc_cls = Unknown if exc_kind == "unknown" else DeadlineExceeded
            orig_record = SpannerStore.typed_record_zero_reap_settle
            injected = {"n": 0}

            def inject_fault(self: Any, authorization_id: str, *args: Any, **kwargs: Any) -> Any:
                if authorization_id == auth.id and injected["n"] == 0:
                    if phase == "before_commit":
                        is_committing_call = (
                            kwargs.get("intent_payload_hash") is not None
                            if delegation == "async_intent"
                            else True
                        )
                        if is_committing_call:
                            injected["n"] += 1
                            raise exc_cls("injected before commit")
                    else:
                        committed = orig_record(self, authorization_id, *args, **kwargs)
                        if committed is not None:
                            injected["n"] += 1
                            raise exc_cls("injected after commit")
                        return committed
                return orig_record(self, authorization_id, *args, **kwargs)

            monkeypatch.setattr(SpannerStore, "typed_record_zero_reap_settle", inject_fault)
            if phase == "after_commit":
                data = gateway._settle_gateway_authorization(body_nine, success=True, settings=cfg)["data"]
                assert data["already_settled"] is True
                assert data["finalization_outcome"] == "refunded"
                assert data["cost_microdollars"] == 0
                _native_assert_recorded_tokens(
                    database, store, auth, output_tokens=40, expect_done=(delegation == "async_intent"),
                )
            else:
                with pytest.raises(HTTPException) as caught:
                    gateway._settle_gateway_authorization(body_nine, success=True, settings=cfg)
                assert caught.value.status_code == 503
                expected_gid = generation_id_for_authorization(auth.id)
                bench_id = _benchmark_id(store, auth, _sample_generation(auth))
                assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)
                reread = store.get_gateway_authorization(auth.id)
                assert reread is not None and reread.finalized_generation_id is None
            assert injected["n"] == 1
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize("malformed_kind", ["invalid_json", "missing_auth_id"])
@pytest.mark.parametrize("replaced", [True, False])
def test_native_zero_reap_invalid_advisory_candidate_superseded_vs_live_dead(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    malformed_kind: str,
    replaced: bool,
) -> None:
    """Should-fix 6 on native Spanner: invalid JSON or missing authorization_id
    replaced before claim releases the candidate and records 40 tokens on the
    next claim; live malformed body is marked dead as today."""
    from trusted_router.services.settle_outbox_apply import ApplyOutcome
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED, ENQ_REFRESHED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r7sf6-{malformed_kind[:4]}-{int(replaced)}-{uuid4().hex[:5]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox = SpannerSettleOutbox(database, pt)
            bad_body = "{not-json" if malformed_kind == "invalid_json" else '{"actual_output_tokens":9}'
            assert outbox.enqueue(
                _native_older_row(auth, rid, 9, 142, settle_body=bad_body), initial_delay_seconds=0,
            ) == ENQ_INSERTED
            _native_make_due(database, auth.id)

            if not replaced:
                _mark_zero_reap(database, auth, rid, mark=True)
                drained = settle_outbox_drain.drain_settle_outbox(10, settings=cfg)
                assert drained["outcomes"].get(ApplyOutcome.INVALID_ROW, 0) >= 1
                dead = outbox.get(auth.id, "settle")
                assert dead is not None and dead.status == "dead" and dead.last_error == "invalid_row"
                expected_gid = generation_id_for_authorization(auth.id)
                bench_id = _benchmark_id(store, auth, _sample_generation(auth))
                assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)
                return

            orig_claim_one = SpannerSettleOutbox._claim_one
            hook_fired = {"n": 0}

            def refresh_valid_before_claim(
                self: SpannerSettleOutbox,
                row: SettleOutboxRow,
                *,
                owner: str,
                lease_until: str,
            ) -> bool:
                if row.authorization_id == auth.id and hook_fired["n"] == 0:
                    hook_fired["n"] += 1
                    assert row.settle_body == bad_body
                    assert outbox.enqueue(
                        _native_older_row(auth, rid, 40, 306), initial_delay_seconds=0,
                    ) == ENQ_REFRESHED
                    _mark_zero_reap(database, auth, rid, mark=True)
                return orig_claim_one(self, row, owner=owner, lease_until=lease_until)

            monkeypatch.setattr(SpannerSettleOutbox, "_claim_one", refresh_valid_before_claim)
            pass_one = settle_outbox_drain.drain_settle_outbox(10, settings=cfg)
            assert hook_fired["n"] == 1
            assert pass_one["outcomes"].get(ApplyOutcome.INVALID_ROW, 0) == 0
            released = outbox.get(auth.id, "settle")
            assert released is not None
            assert released.status == "pending"
            assert released.lease_owner is None
            assert released.leased_until is None
            assert released.attempts == 0
            assert json.loads(released.settle_body or "{}")["actual_output_tokens"] == 40
            expected_gid = generation_id_for_authorization(auth.id)
            bench_id = _benchmark_id(store, auth, _sample_generation(auth))
            assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)
            assert pass_one["outcomes"].get(ApplyOutcome.CANDIDATE_SUPERSEDED, 0) >= 1

            pass_two = settle_outbox_drain.drain_settle_outbox(10, settings=cfg)
            assert pass_two["outcomes"].get(ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE, 0) >= 1
            _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=True)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize("condition", ["owner", "expiry", "status", "abandonment", "payload_hash"])
def test_native_zero_reap_guard_isolated_single_conditions(
    native_emulator_resources: tuple[Any, str],
    backend: str,
    condition: str,
) -> None:
    """Should-fix 5 on native Spanner: isolate owner, expiry, status,
    abandonment, and leased payload hash checks one condition at a time."""
    from tests.test_async_settle_ticket import settings as async_settings
    from trusted_router.services.settle_outbox_apply import apply_frozen_settle
    from trusted_router.storage_errors import ZeroReapIntentLeaseLost
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED, frozen_intent_inputs

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = async_settings(
            settle_outbox_enabled=True,
            service_surface="combined",
            async_settle_handoff_mode="outbox",
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r7iso-{condition[:5]}-{uuid4().hex[:6]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            if condition == "payload_hash":
                outbox, _row = _native_seed_async_row(database, store, cfg, auth)
                candidates = [
                    r for r in outbox.due(limit=100)
                    if r.authorization_id == auth.id and r.async_version == 1
                ]
                [row_a] = outbox.claim_candidates(candidates, lease_seconds=300)
                assert row_a.lease_owner is not None
                _mark_zero_reap(database, auth, rid, mark=True)
                database.run_in_transaction(
                    lambda tx: tx.execute_update(
                        "UPDATE tr_settle_outbox SET payload_hash=@ph "
                        "WHERE authorization_id=@aid AND intent_kind='settle'",
                        params={"ph": "0" * 64, "aid": auth.id},
                        param_types={"ph": pt.STRING, "aid": pt.STRING},
                    )
                )
                with pytest.raises(ZeroReapIntentConflict, match="different payload"):
                    apply_frozen_settle(row_a)
            else:
                outbox = SpannerSettleOutbox(database, pt)
                assert outbox.enqueue(_native_older_row(auth, rid, 40, 306), initial_delay_seconds=0) == ENQ_INSERTED
                _native_make_due(database, auth.id)
                candidates = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
                [row_a] = outbox.claim_candidates(candidates, lease_seconds=300)
                assert row_a.lease_owner is not None
                _mark_zero_reap(database, auth, rid, mark=True)

                if condition == "owner":
                    database.run_in_transaction(
                        lambda tx: tx.execute_update(
                            "UPDATE tr_settle_outbox SET leased_until=@exp "
                            "WHERE authorization_id=@aid AND intent_kind='settle'",
                            params={"exp": dt.datetime(2020, 1, 1, tzinfo=dt.UTC), "aid": auth.id},
                            param_types={"exp": pt.TIMESTAMP, "aid": pt.STRING},
                        )
                    )
                    reclaim = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
                    [row_b] = outbox.claim_candidates(reclaim, lease_seconds=300)
                    assert row_b.lease_owner is not None and row_b.lease_owner != row_a.lease_owner
                    with pytest.raises(ZeroReapIntentLeaseLost):
                        store.typed_record_zero_reap_settle(
                            auth.id,
                            generation=_sample_generation(auth),
                            expected_lease_owner=row_a.lease_owner,
                            expected_intent_inputs=frozen_intent_inputs(row_a),
                            now=dt.datetime.now(dt.UTC),
                        )
                elif condition == "expiry":
                    database.run_in_transaction(
                        lambda tx: tx.execute_update(
                            "UPDATE tr_settle_outbox SET leased_until=@exp "
                            "WHERE authorization_id=@aid AND intent_kind='settle'",
                            params={"exp": dt.datetime(2020, 1, 1, tzinfo=dt.UTC), "aid": auth.id},
                            param_types={"exp": pt.TIMESTAMP, "aid": pt.STRING},
                        )
                    )
                    with pytest.raises(ZeroReapIntentLeaseLost):
                        store.typed_record_zero_reap_settle(
                            auth.id,
                            generation=_sample_generation(auth),
                            expected_lease_owner=row_a.lease_owner,
                            expected_intent_inputs=frozen_intent_inputs(row_a),
                            now=FIXED_NOW,
                        )
                elif condition == "status":
                    database.run_in_transaction(
                        lambda tx: tx.execute_update(
                            "UPDATE tr_settle_outbox SET status='dead', leased_until=@fut "
                            "WHERE authorization_id=@aid AND intent_kind='settle'",
                            params={"fut": dt.datetime(2099, 1, 1, tzinfo=dt.UTC), "aid": auth.id},
                            param_types={"fut": pt.TIMESTAMP, "aid": pt.STRING},
                        )
                    )
                    with pytest.raises(ZeroReapIntentLeaseLost):
                        store.typed_record_zero_reap_settle(
                            auth.id,
                            generation=_sample_generation(auth),
                            expected_lease_owner=row_a.lease_owner,
                            expected_intent_inputs=frozen_intent_inputs(row_a),
                            now=FIXED_NOW,
                        )
                else:
                    database.run_in_transaction(
                        lambda tx: tx.execute_update(
                            "UPDATE tr_settle_outbox SET status='release_approved', leased_until=@fut "
                            "WHERE authorization_id=@aid AND intent_kind='settle'",
                            params={"fut": dt.datetime(2099, 1, 1, tzinfo=dt.UTC), "aid": auth.id},
                            param_types={"fut": pt.TIMESTAMP, "aid": pt.STRING},
                        )
                    )
                    with pytest.raises(ZeroReapIntentConflict, match="abandoned"):
                        store.typed_record_zero_reap_settle(
                            auth.id,
                            generation=_sample_generation(auth),
                            expected_lease_owner=row_a.lease_owner,
                            expected_intent_inputs=frozen_intent_inputs(row_a),
                            now=FIXED_NOW,
                        )

            expected_gid = generation_id_for_authorization(auth.id)
            bench_id = _benchmark_id(store, auth, _sample_generation(auth))
            assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)
            reread = store.get_gateway_authorization(auth.id)
            assert reread is not None and reread.finalized_generation_id is None
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_reap_same_cost_body_refresh(
    native_emulator_resources: tuple[Any, str],
    backend: str,
) -> None:
    """Round 8 nit 2 (split 1/4): same-cost body refresh (9 -> 40 with
    identical actual_cost_micro=306) records 40 on native Spanner."""
    from trusted_router.services.settle_outbox_apply import ApplyOutcome
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED, ENQ_REFRESHED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database, suffix=f"r7sc-{uuid4().hex[:8]}", expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox = SpannerSettleOutbox(database, pt)
            assert outbox.enqueue(_native_older_row(auth, rid, 9, 306), initial_delay_seconds=0) == ENQ_INSERTED
            _native_make_due(database, auth.id)
            orig_claim_one = SpannerSettleOutbox._claim_one
            fired = {"n": 0}

            def refresh_same_cost(
                self: SpannerSettleOutbox, row: SettleOutboxRow, *, owner: str, lease_until: str,
            ) -> bool:
                if row.authorization_id == auth.id and fired["n"] == 0:
                    fired["n"] += 1
                    assert outbox.enqueue(_native_older_row(auth, rid, 40, 306), initial_delay_seconds=0) == ENQ_REFRESHED
                    _mark_zero_reap(database, auth, rid, mark=True)
                return orig_claim_one(self, row, owner=owner, lease_until=lease_until)

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(SpannerSettleOutbox, "_claim_one", refresh_same_cost)
                drained = settle_outbox_drain.drain_settle_outbox(10, settings=cfg)
            assert fired["n"] == 1
            assert drained["outcomes"].get(ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE, 0) >= 1
            _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=True)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_reap_exact_expiry_boundary_keeps_active_lease(
    native_emulator_resources: tuple[Any, str],
    backend: str,
) -> None:
    """Round 8 nit 2 (split 2/4): exact >= expiry boundary with SQL refusing
    refresh and claim lets the active lease holder record 40."""
    from trusted_router import storage_gcp_settle_outbox
    from trusted_router.services.settle_outbox_apply import ApplyOutcome, apply_frozen_settle
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED, ENQ_LEASED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database, suffix=f"r7ge-{uuid4().hex[:8]}", expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox = SpannerSettleOutbox(database, pt)
            boundary = dt.datetime(2026, 12, 12, 12, 5, 0, tzinfo=dt.UTC)
            boundary_iso = boundary.isoformat().replace("+00:00", "Z")
            claim_iso = (boundary - dt.timedelta(seconds=1)).isoformat().replace("+00:00", "Z")
            assert outbox.enqueue(_native_older_row(auth, rid, 40, 306), initial_delay_seconds=0) == ENQ_INSERTED
            _native_make_due(database, auth.id)
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(storage_gcp_settle_outbox, "_iso_now", lambda: claim_iso)
                cands = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
                [claimed] = outbox.claim_candidates(cands, lease_seconds=1)
            assert claimed.lease_owner is not None and claimed.leased_until == boundary_iso
            _mark_zero_reap(database, auth, rid, mark=True)
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(storage_gcp_settle_outbox, "_iso_now", lambda: boundary_iso)
                assert outbox.enqueue(_native_older_row(auth, rid, 9, 142), initial_delay_seconds=0) == ENQ_LEASED
                assert outbox.claim_candidates([claimed], lease_seconds=60) == []
                outcome = apply_frozen_settle(claimed)
                assert outcome == ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE
                settle_outbox_drain._resolve_row(outbox, claimed, outcome, error_note=None)
            _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=True)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_reap_lease_loss_parks_without_clearing_intent(
    native_emulator_resources: tuple[Any, str],
    backend: str,
) -> None:
    """Round 8 nit 2 (split 3/4): lease loss before recording parks with zero
    attempts without clearing the intent or writing records."""
    from trusted_router.services.settle_outbox_apply import ApplyOutcome
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database, suffix=f"r7ll-{uuid4().hex[:8]}", expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox = SpannerSettleOutbox(database, pt)
            assert outbox.enqueue(_native_older_row(auth, rid, 40, 306), initial_delay_seconds=0) == ENQ_INSERTED
            _native_make_due(database, auth.id)
            _mark_zero_reap(database, auth, rid, mark=True)
            orig_record = SpannerStore.typed_record_zero_reap_settle
            expired = {"done": False}

            def expire_before_record(self: Any, authorization_id: str, *args: Any, **kwargs: Any) -> Any:
                if authorization_id == auth.id and not expired["done"]:
                    expired["done"] = True
                    database.run_in_transaction(
                        lambda tx: tx.execute_update(
                            "UPDATE tr_settle_outbox SET leased_until=@exp "
                            "WHERE authorization_id=@aid AND intent_kind='settle'",
                            params={"exp": dt.datetime(2020, 1, 1, tzinfo=dt.UTC), "aid": auth.id},
                            param_types={"exp": pt.TIMESTAMP, "aid": pt.STRING},
                        )
                    )
                return orig_record(self, authorization_id, *args, **kwargs)

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(SpannerStore, "typed_record_zero_reap_settle", expire_before_record)
                drained = settle_outbox_drain.drain_settle_outbox(10, settings=cfg)
            assert expired["done"] is True
            assert drained["outcomes"].get(ApplyOutcome.PARK_TYPED_UNAVAILABLE, 0) >= 1
            intent = outbox.get(auth.id, "settle")
            assert intent is not None and intent.status == "pending" and intent.attempts == 0
            assert json.loads(intent.settle_body or "{}")["actual_output_tokens"] == 40
            assert _table_counts(
                database, generation_id_for_authorization(auth.id), _benchmark_id(store, auth, _sample_generation(auth)),
            ) == (0, 0, 0)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_reap_second_supersession_parks_and_recovers(
    native_emulator_resources: tuple[Any, str],
    backend: str,
) -> None:
    """Round 8 nit 2 (split 4/4): second supersession (9 -> 40 -> 53) parks
    with 0 attempts and recovers 53 on the next claim."""
    from trusted_router import storage_gcp_settle_outbox
    from trusted_router.services.settle_outbox_apply import ApplyOutcome
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED, ENQ_REFRESHED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database, suffix=f"r7ss-{uuid4().hex[:8]}", expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox = SpannerSettleOutbox(database, pt)
            assert outbox.enqueue(_native_older_row(auth, rid, 9, 142), initial_delay_seconds=0) == ENQ_INSERTED
            _native_make_due(database, auth.id)
            orig_claim_one = SpannerSettleOutbox._claim_one
            orig_record = SpannerStore.typed_record_zero_reap_settle
            state = {"claimed": 0, "record_calls": 0}

            def refresh_40(
                self: SpannerSettleOutbox, row: SettleOutboxRow, *, owner: str, lease_until: str,
            ) -> bool:
                if row.authorization_id == auth.id and state["claimed"] == 0:
                    state["claimed"] += 1
                    assert outbox.enqueue(_native_older_row(auth, rid, 40, 306), initial_delay_seconds=0) == ENQ_REFRESHED
                    _mark_zero_reap(database, auth, rid, mark=True)
                return orig_claim_one(self, row, owner=owner, lease_until=lease_until)

            def refresh_53(self: Any, authorization_id: str, *args: Any, **kwargs: Any) -> Any:
                if authorization_id == auth.id:
                    state["record_calls"] += 1
                    if state["record_calls"] == 2:
                        with pytest.MonkeyPatch.context() as clock_patch:
                            clock_patch.setattr(storage_gcp_settle_outbox, "_iso_now", lambda: "2099-01-01T00:00:00Z")
                            assert outbox.enqueue(_native_older_row(auth, rid, 53, 375), initial_delay_seconds=0) == ENQ_REFRESHED
                return orig_record(self, authorization_id, *args, **kwargs)

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(SpannerSettleOutbox, "_claim_one", refresh_40)
                patch.setattr(SpannerStore, "typed_record_zero_reap_settle", refresh_53)
                pass1 = settle_outbox_drain.drain_settle_outbox(10, settings=cfg)
            assert state == {"claimed": 1, "record_calls": 2}
            assert pass1["outcomes"].get(ApplyOutcome.PARK_TYPED_UNAVAILABLE, 0) >= 1
            parked = outbox.get(auth.id, "settle")
            assert parked is not None and parked.status == "pending" and parked.lease_owner is None
            assert parked.attempts == 0
            assert json.loads(parked.settle_body or "{}")["actual_output_tokens"] == 53
            assert _table_counts(
                database, generation_id_for_authorization(auth.id), _benchmark_id(store, auth, _sample_generation(auth)),
            ) == (0, 0, 0)

            _native_make_due(database, auth.id)
            pass2 = settle_outbox_drain.drain_settle_outbox(10, settings=cfg)
            assert pass2["outcomes"].get(ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE, 0) >= 1
            _native_assert_recorded_tokens(database, store, auth, output_tokens=53, expect_done=True)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize("delegation", ["leased_older", "async_intent"])
def test_native_zero_reap_delegated_conflict_passes_through_unchanged(
    native_emulator_resources: tuple[Any, str],
    backend: str,
    delegation: str,
) -> None:
    """Should-fix 4 on native Spanner: intentional HTTP 409 conflicts pass
    through unchanged on both older-wire and delegated async-v1 paths."""
    from fastapi import HTTPException

    from tests.test_async_settle_ticket import settings as async_settings
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = async_settings(
            settle_outbox_enabled=True,
            service_surface="combined",
            async_settle_handoff_mode="outbox",
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r7c409-{delegation[:3]}-{uuid4().hex[:6]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            body_nine = _native_older_body(auth, 9)
            if delegation == "leased_older":
                outbox = SpannerSettleOutbox(database, pt)
                assert outbox.enqueue(_native_older_row(auth, rid, 40, 306), initial_delay_seconds=0) == ENQ_INSERTED
            else:
                _native_seed_async_row(database, store, cfg, auth)
            database.run_in_transaction(
                lambda tx: tx.execute_update(
                    "UPDATE tr_settle_outbox SET status='release_approved', next_attempt_at=NULL "
                    "WHERE authorization_id=@aid AND intent_kind='settle'",
                    params={"aid": auth.id},
                    param_types={"aid": pt.STRING},
                )
            )
            _mark_zero_reap(database, auth, rid, mark=True)

            with pytest.raises(HTTPException) as caught:
                gateway._settle_gateway_authorization(body_nine, success=True, settings=cfg)
            assert caught.value.status_code == 409
            expected_gid = generation_id_for_authorization(auth.id)
            bench_id = _benchmark_id(store, auth, _sample_generation(auth))
            assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_reap_dead_letter_releases_when_refreshed_after_validation(
    native_emulator_resources: tuple[Any, str],
    backend: str,
) -> None:
    """Round 8 must-fix 1 on native Spanner: the six-step refresh between
    validation returning INVALID_ROW and _resolve_row executing releases the
    replacement without consuming an attempt instead of marking it dead."""
    from trusted_router.services.settle_outbox_apply import ApplyOutcome, apply_frozen_settle
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED, ENQ_REFRESHED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r8mf1-{uuid4().hex[:8]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox = SpannerSettleOutbox(database, pt)
            malformed = SettleOutboxRow(
                authorization_id=auth.id,
                intent_kind="settle",
                settle_origin="typed",
                actual_cost_micro=142,
                reservation_id=rid,
                selected_endpoint_id=auth.endpoint_id,
                model_id=auth.model_id,
                selected_usage_type="Credits",
                settle_body="not-json{",
            )
            assert outbox.enqueue(malformed, initial_delay_seconds=0) == ENQ_INSERTED
            _native_make_due(database, auth.id)

            # 1. Worker A claims the malformed pending intent.
            cands = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
            [claimed] = outbox.claim_candidates(cands, lease_seconds=60)
            assert claimed.lease_owner is not None
            # 2. The authorization is zero-reaped.
            _mark_zero_reap(database, auth, rid, mark=True)
            # 3. A validates the candidate against the still-malformed live row.
            outcome = apply_frozen_settle(claimed)
            assert outcome == ApplyOutcome.INVALID_ROW
            # 4. A's lease expires before _resolve_row runs.
            database.run_in_transaction(
                lambda tx: tx.execute_update(
                    "UPDATE tr_settle_outbox SET leased_until=@exp "
                    "WHERE authorization_id=@aid AND intent_kind='settle'",
                    params={"exp": dt.datetime(2020, 1, 1, tzinfo=dt.UTC), "aid": auth.id},
                    param_types={"exp": pt.TIMESTAMP, "aid": pt.STRING},
                )
            )
            # 5. Corrected 40-token delivery refreshes the pending row (retaining A's owner token).
            assert (
                outbox.enqueue(_native_older_row(auth, rid, 40, 306), initial_delay_seconds=0)
                == ENQ_REFRESHED
            )
            # 6. A resumes and runs resolution.
            settle_outbox_drain._resolve_row(outbox, claimed, outcome, error_note=None)

            released = outbox.get(auth.id, "settle")
            assert released is not None
            assert released.status == "pending"
            assert released.attempts == 0
            assert released.lease_owner is None
            assert released.leased_until is None
            assert json.loads(released.settle_body or "{}")["actual_output_tokens"] == 40
            expected_gid = generation_id_for_authorization(auth.id)
            bench_id = _benchmark_id(store, auth, _sample_generation(auth))
            assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)

            # Next claim succeeds immediately and records 40 tokens.
            drained = settle_outbox_drain.drain_settle_outbox(10, settings=cfg)
            assert drained["outcomes"].get(ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE, 0) >= 1
            _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=True)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize("path_kind", ["enq_leased", "adjacent_fallback"])
@pytest.mark.parametrize("reread_fault", ["deadline", "missing"])
def test_native_zero_reap_leased_uncertain_reread_returns_503_and_preserves_drop_safe_refill(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    path_kind: str,
    reread_fault: str,
) -> None:
    """Round 8 / Round 9 should-fix 2 on native Spanner: ENQ_LEASED and the
    adjacent post-enqueue read fallback return 503 with Retry-After: 1 while
    recording a refill follow-up that drops zero-reaped refunded outcomes."""
    from fastapi import HTTPException
    from google.api_core.exceptions import DeadlineExceeded

    from trusted_router.services import refill_followups
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r8sf2-{path_kind[:3]}-{reread_fault[:3]}-{uuid4().hex[:5]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox = SpannerSettleOutbox(database, pt)
            body_nine = _native_older_body(auth, 9)
            if path_kind == "enq_leased":
                assert outbox.enqueue(_native_older_row(auth, rid, 40, 306), initial_delay_seconds=0) == ENQ_INSERTED
                _native_make_due(database, auth.id)
                cands = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
                [claimed] = outbox.claim_candidates(cands, lease_seconds=300)
                assert claimed.lease_owner is not None

            follow_ups = refill_followups.RefillFollowUps()
            follow_ups.enable()
            monkeypatch.setattr(refill_followups, "FOLLOW_UPS", follow_ups)
            orig_enqueue = SpannerSettleOutbox.enqueue
            orig_get_auth = SpannerStore.get_gateway_authorization
            state = {"enqueued": 0, "faulted": 0}

            def mark_then_enqueue(
                self: SpannerSettleOutbox, row: SettleOutboxRow, *args: Any, **kwargs: Any,
            ) -> str:
                if row.authorization_id == auth.id and state["enqueued"] == 0:
                    _mark_zero_reap(database, auth, rid, mark=True)
                result = orig_enqueue(self, row, *args, **kwargs)
                if row.authorization_id == auth.id:
                    state["enqueued"] += 1
                return result

            def fault_post_enqueue_read(self: Any, authorization_id: str) -> Any:
                if authorization_id == auth.id and state["enqueued"] > 0 and state["faulted"] == 0:
                    state["faulted"] += 1
                    if reread_fault == "deadline":
                        raise DeadlineExceeded("injected reread timeout")
                    return None
                return orig_get_auth(self, authorization_id)

            monkeypatch.setattr(SpannerSettleOutbox, "enqueue", mark_then_enqueue)
            monkeypatch.setattr(SpannerStore, "get_gateway_authorization", fault_post_enqueue_read)
            with pytest.raises(HTTPException) as caught:
                gateway._settle_gateway_authorization(body_nine, success=True, settings=cfg)

            assert state == {"enqueued": 1, "faulted": 1}
            assert caught.value.status_code == 503
            assert (caught.value.headers or {}).get("Retry-After") == "1"
            assert list(follow_ups._work[auth.workspace_id].unbooked) == [auth.id]
            stored_zero_reap = store.get_gateway_authorization(auth.id)
            assert stored_zero_reap is not None
            assert refill_followups.booking_evidence(stored_zero_reap, cfg) == refill_followups.DROP
            expected_gid = generation_id_for_authorization(auth.id)
            bench_id = _benchmark_id(store, auth, _sample_generation(auth))
            assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize("caller", ["drain_worker", "async_finish"])
@pytest.mark.parametrize("exc_kind", ["unknown", "deadline"])
@pytest.mark.parametrize("phase", ["after_commit", "before_commit"])
def test_native_zero_reap_ambiguous_commit_in_shared_apply(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    caller: str,
    exc_kind: str,
    phase: str,
) -> None:
    """Round 8 should-fix 3 on native Spanner: Unknown and DeadlineExceeded in
    the shared zero-reap apply operation confirm committed winners at 7
    attempts without dead-lettering or alerting, and park/503 without consuming
    attempts when unconfirmed."""
    from fastapi import HTTPException
    from google.api_core.exceptions import DeadlineExceeded, Unknown

    from tests.test_async_settle_ticket import settings as async_settings
    from trusted_router.services import settle_outbox_worker
    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = async_settings(
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=True,
            settle_outbox_worker_concurrency=1,
            settle_outbox_claim_batch=1,
            service_surface="combined",
            async_settle_handoff_mode="outbox",
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r8sf3-{caller[:2]}{exc_kind[:2]}{phase[:2]}-{uuid4().hex[:5]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox, row = _native_seed_async_row(database, store, cfg, auth)
            database.run_in_transaction(
                lambda tx: tx.execute_update(
                    "UPDATE tr_settle_outbox SET attempts=7 "
                    "WHERE authorization_id=@aid AND intent_kind='settle'",
                    params={"aid": auth.id},
                    param_types={"aid": pt.STRING},
                )
            )
            _mark_zero_reap(database, auth, rid, mark=True)

            alerts: list[Any] = []
            monkeypatch.setattr(
                settle_outbox_drain,
                "ops_alert",
                lambda *args, **kwargs: alerts.append((args, kwargs)),
            )
            exc_cls = Unknown if exc_kind == "unknown" else DeadlineExceeded
            orig_record = SpannerStore.typed_record_zero_reap_settle
            injected = {"n": 0}

            def inject_ambiguous(self: Any, authorization_id: str, *args: Any, **kwargs: Any) -> Any:
                if authorization_id == auth.id and injected["n"] == 0:
                    injected["n"] += 1
                    if phase == "before_commit":
                        raise exc_cls("injected before commit")
                    committed = orig_record(self, authorization_id, *args, **kwargs)
                    assert committed is not None
                    raise exc_cls("injected after commit")
                return orig_record(self, authorization_id, *args, **kwargs)

            monkeypatch.setattr(SpannerStore, "typed_record_zero_reap_settle", inject_ambiguous)
            if caller == "drain_worker":
                cands = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
                [claimed] = outbox.claim_candidates(cands, lease_seconds=300)
                assert settle_outbox_worker._WORKSPACES.enter(claimed.workspace_id, 1)
                try:
                    _count, worker_outcome, _amt = settle_outbox_worker._apply_claimed(
                        outbox,
                        claimed,
                        (None, None),
                        time.monotonic() + 60.0,
                        None,
                        0.0,
                        cfg.service_surface,
                    )
                finally:
                    settle_outbox_worker._WORKSPACES.leave(claimed.workspace_id)
            elif phase == "after_commit":
                resp = async_settle_handler.finish(row, outbox, surface=cfg.service_surface)
            else:
                with pytest.raises(HTTPException) as caught:
                    async_settle_handler.finish(row, outbox, surface=cfg.service_surface)

            assert injected["n"] == 1
            assert alerts == []
            intent = outbox.get(auth.id, "settle")
            assert intent is not None
            if phase == "after_commit":
                if caller == "drain_worker":
                    assert worker_outcome == ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE
                else:
                    assert resp.status_code == 200
                    view = json.loads(resp.body)["data"]["trusted_router_settlement"]
                    assert view["settlement_status"] == "refunded" and view["cost_microdollars"] == 0
                assert intent.status == "done"
                _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=True)
            else:
                if caller == "drain_worker":
                    assert worker_outcome == ApplyOutcome.PARK_TYPED_UNAVAILABLE
                else:
                    assert caught.value.status_code == 503
                assert intent.status == "pending"
                assert intent.attempts == 7
                expected_gid = generation_id_for_authorization(auth.id)
                bench_id = _benchmark_id(store, auth, _sample_generation(auth))
                assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)
                stored = store.get_gateway_authorization(auth.id)
                assert stored is not None and stored.finalized_generation_id is None
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize("call_mode", ["unleased", "owned", "both_flags_omitted"])
def test_native_zero_reap_storage_boundary_always_records_pending_intent_facts(
    native_emulator_resources: tuple[Any, str],
    backend: str,
    call_mode: str,
) -> None:
    """Round 8 should-fix 4 on native Spanner: direct storage calls with a
    9-token generation against a 40-token pending intent record 40 for
    unleased, owned, and both-flags-omitted calls."""
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r8sf4-{call_mode[:4]}-{uuid4().hex[:6]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox = SpannerSettleOutbox(database, pt)
            assert outbox.enqueue(_native_older_row(auth, rid, 40, 306), initial_delay_seconds=0) == ENQ_INSERTED
            claimed_owner: str | None = None
            if call_mode == "owned":
                _native_make_due(database, auth.id)
                cands = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
                [claimed] = outbox.claim_candidates(cands, lease_seconds=300)
                assert claimed.lease_owner is not None
                claimed_owner = claimed.lease_owner
            _mark_zero_reap(database, auth, rid, mark=True)

            nine_gen = dataclasses.replace(_sample_generation(auth), tokens_completion=9)
            if call_mode == "both_flags_omitted":
                res = store.typed_record_zero_reap_settle(
                    auth.id,
                    generation=nine_gen,
                    now=FIXED_NOW,
                )
            else:
                res = store.typed_record_zero_reap_settle(
                    auth.id,
                    generation=nine_gen,
                    mark_intent="settle",
                    now=FIXED_NOW,
                )
            assert res is not None
            finalize_result, updated = res
            assert finalize_result.finalized is True
            assert updated.finalized_output_tokens == 40
            if call_mode == "unleased":
                assert finalize_result.outbox_marked is True
                _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=True)
            elif call_mode == "owned":
                assert finalize_result.outbox_marked is False
                _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=False)
                intent = outbox.get(auth.id, "settle")
                assert intent is not None and intent.status == "pending" and intent.lease_owner == claimed_owner
                assert json.loads(intent.settle_body or "{}")["actual_output_tokens"] == 40
            else:
                assert finalize_result.outbox_marked is None
                _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=False)
                intent = outbox.get(auth.id, "settle")
                assert intent is not None and intent.status == "pending" and intent.lease_owner is None
                assert json.loads(intent.settle_body or "{}")["actual_output_tokens"] == 40
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize("direction", ["synthetic_intent_ordinary_caller", "ordinary_intent_synthetic_caller"])
def test_native_zero_reap_benchmark_capability_evaluated_on_effective_generation(
    native_emulator_resources: tuple[Any, str],
    backend: str,
    direction: str,
) -> None:
    """Round 8 should-fix 5 (and planted change 1) on native Spanner: check
    benchmark availability after choosing the effective generation in both
    directions."""
    from fastapi import HTTPException

    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED
    from trusted_router.storage_models import SYNTHETIC_APP_NAME

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r8sf5-{direction[:3]}-{uuid4().hex[:6]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox = SpannerSettleOutbox(database, pt)
            if direction == "synthetic_intent_ordinary_caller":
                intent_body = _native_older_body(auth, 40).model_copy(update={"app": SYNTHETIC_APP_NAME})
                caller_body = _native_older_body(auth, 9).model_copy(update={"app": None})
            else:
                intent_body = _native_older_body(auth, 40).model_copy(update={"app": None})
                caller_body = _native_older_body(auth, 9).model_copy(update={"app": SYNTHETIC_APP_NAME})
            assert outbox.enqueue(
                _native_older_row(
                    auth, rid, 40, 306, settle_body=intent_body.model_dump_json(exclude_none=True),
                ),
                initial_delay_seconds=0,
            ) == ENQ_INSERTED
            _mark_zero_reap(database, auth, rid, mark=True)
            store.generation_store._analytics_outbox = None
            store.generation_store._analytics_outbox_enabled = False

            expected_gid = generation_id_for_authorization(auth.id)
            bench_id = _benchmark_id(store, auth, _sample_generation(auth))
            if direction == "synthetic_intent_ordinary_caller":
                data = gateway._settle_gateway_authorization(caller_body, success=True, settings=cfg)["data"]
                assert data["already_settled"] is True
                assert data["finalization_outcome"] == "refunded"
                assert data["cost_microdollars"] == 0
                assert _table_counts(database, expected_gid, bench_id) == (1, 1, 0)
                stored = store.get_gateway_authorization(auth.id)
                assert stored is not None and stored.finalized_output_tokens == 40
                intent = outbox.get(auth.id, "settle")
                assert intent is not None and intent.status == "done" and intent.settle_body is None
            else:
                with pytest.raises(HTTPException) as caught:
                    gateway._settle_gateway_authorization(caller_body, success=True, settings=cfg)
                assert caught.value.status_code == 503
                assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)
                stored = store.get_gateway_authorization(auth.id)
                assert stored is not None and stored.finalized_generation_id is None
                intent = outbox.get(auth.id, "settle")
                assert intent is not None and intent.status == "pending"
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_reap_invalid_pending_body_does_not_fall_back_to_caller(
    native_emulator_resources: tuple[Any, str],
    backend: str,
) -> None:
    """Round 8 should-fix 6 (planted change 2) on native Spanner: pending '{}'
    with a valid 9-token caller fails closed without recording 9 or clearing
    the intent."""
    from fastapi import HTTPException

    from trusted_router.storage_errors import StoreUnavailable
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r8m2-{uuid4().hex[:8]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox = SpannerSettleOutbox(database, pt)
            assert outbox.enqueue(
                _native_older_row(auth, rid, 9, 142, settle_body="{}"),
                initial_delay_seconds=0,
            ) == ENQ_INSERTED
            _mark_zero_reap(database, auth, rid, mark=True)

            nine_gen = dataclasses.replace(_sample_generation(auth), tokens_completion=9)
            with pytest.raises(StoreUnavailable):
                store.typed_record_zero_reap_settle(
                    auth.id, generation=nine_gen, mark_intent="settle", now=FIXED_NOW,
                )
            with pytest.raises(HTTPException) as caught:
                gateway._settle_gateway_authorization(_native_older_body(auth, 9), success=True, settings=cfg)
            assert caught.value.status_code == 503
            expected_gid = generation_id_for_authorization(auth.id)
            bench_id = _benchmark_id(store, auth, _sample_generation(auth))
            assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)
            intent = outbox.get(auth.id, "settle")
            assert intent is not None and intent.status == "pending" and intent.settle_body == "{}"
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_reap_unleased_async_frozen_input_mismatch_raises_superseded(
    native_emulator_resources: tuple[Any, str],
    backend: str,
) -> None:
    """Round 8 should-fix 6 (planted change 3) on native Spanner: stale 9-token
    unleased async candidate with matching hash and live 40-token body raises
    ZeroReapIntentSuperseded."""
    from tests.test_async_settle_ticket import settings as async_settings
    from trusted_router.storage_errors import ZeroReapIntentSuperseded
    from trusted_router.storage_gcp_settle_outbox import frozen_intent_inputs

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = async_settings(
            settle_outbox_enabled=True,
            service_surface="combined",
            async_settle_handoff_mode="outbox",
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r8m3-{uuid4().hex[:8]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox, _row = _native_seed_async_row(database, store, cfg, auth)
            _mark_zero_reap(database, auth, rid, mark=True)
            live = outbox.get(auth.id, "settle")
            assert live is not None and live.payload_hash is not None and live.lease_owner is None
            stale_body = _native_older_body(auth, 9).model_dump_json(exclude_none=True)
            stale_candidate = dataclasses.replace(live, settle_body=stale_body)
            nine_gen = dataclasses.replace(_sample_generation(auth), tokens_completion=9)

            with pytest.raises(ZeroReapIntentSuperseded) as exc_info:
                store.typed_record_zero_reap_settle(
                    auth.id,
                    generation=nine_gen,
                    mark_intent="settle",
                    intent_payload_hash=live.payload_hash,
                    expected_intent_inputs=frozen_intent_inputs(stale_candidate),
                    now=FIXED_NOW,
                )
            assert json.loads(exc_info.value.intent.settle_body or "{}")["actual_output_tokens"] == 40
            expected_gid = generation_id_for_authorization(auth.id)
            bench_id = _benchmark_id(store, auth, _sample_generation(auth))
            assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_reap_async_caller_rejects_older_wire_row_with_matching_hash(
    native_emulator_resources: tuple[Any, str],
    backend: str,
) -> None:
    """Round 8 should-fix 6 (planted change 4) on native Spanner: older-wire
    row carrying an otherwise matching payload_hash raises
    ZeroReapIntentConflict."""
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r8m4-{uuid4().hex[:8]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox = SpannerSettleOutbox(database, pt)
            assert outbox.enqueue(_native_older_row(auth, rid, 40, 306), initial_delay_seconds=0) == ENQ_INSERTED
            matching_hash = "h" * 64
            database.run_in_transaction(
                lambda tx: tx.execute_update(
                    "UPDATE tr_settle_outbox SET async_version=NULL, payload_hash=@ph "
                    "WHERE authorization_id=@aid AND intent_kind='settle'",
                    params={"ph": matching_hash, "aid": auth.id},
                    param_types={"ph": pt.STRING, "aid": pt.STRING},
                )
            )
            _mark_zero_reap(database, auth, rid, mark=True)

            with pytest.raises(ZeroReapIntentConflict):
                store.typed_record_zero_reap_settle(
                    auth.id,
                    generation=_sample_generation(auth),
                    mark_intent="settle",
                    intent_payload_hash=matching_hash,
                    now=FIXED_NOW,
                )
            expected_gid = generation_id_for_authorization(auth.id)
            bench_id = _benchmark_id(store, auth, _sample_generation(auth))
            assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_reap_expected_owner_rejects_missing_intent(
    native_emulator_resources: tuple[Any, str],
    backend: str,
) -> None:
    """Round 8 should-fix 6 (planted change 5) on native Spanner: missing
    intent for an expected owner raises ZeroReapIntentLeaseLost."""
    from trusted_router.storage_errors import ZeroReapIntentLeaseLost
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED, frozen_intent_inputs

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r8m5-{uuid4().hex[:8]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox = SpannerSettleOutbox(database, pt)
            assert outbox.enqueue(_native_older_row(auth, rid, 40, 306), initial_delay_seconds=0) == ENQ_INSERTED
            _native_make_due(database, auth.id)
            cands = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
            [claimed] = outbox.claim_candidates(cands, lease_seconds=300)
            assert claimed.lease_owner is not None
            _mark_zero_reap(database, auth, rid, mark=True)
            _native_cleanup_outbox(database, auth.id)

            with pytest.raises(ZeroReapIntentLeaseLost):
                store.typed_record_zero_reap_settle(
                    auth.id,
                    generation=_sample_generation(auth),
                    expected_lease_owner=claimed.lease_owner,
                    expected_intent_inputs=frozen_intent_inputs(claimed),
                    now=FIXED_NOW,
                )
            expected_gid = generation_id_for_authorization(auth.id)
            bench_id = _benchmark_id(store, auth, _sample_generation(auth))
            assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_reap_mismatched_body_authorization_id_rejected(
    native_emulator_resources: tuple[Any, str],
    backend: str,
) -> None:
    """Round 8 nit 1 on native Spanner: a settle_body naming a different
    authorization_id is rejected as malformed, writing zero records and
    dead-lettering in the drain."""
    from trusted_router.services.settle_outbox_apply import ApplyOutcome
    from trusted_router.storage_errors import StoreUnavailable
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r8nit1-{uuid4().hex[:8]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox = SpannerSettleOutbox(database, pt)
            wrong_body = _native_older_body(auth, 40).model_copy(
                update={"authorization_id": "gwa-different-authorization"}
            )
            assert outbox.enqueue(
                _native_older_row(auth, rid, 40, 306, settle_body=wrong_body.model_dump_json(exclude_none=True)),
                initial_delay_seconds=0,
            ) == ENQ_INSERTED
            _native_make_due(database, auth.id)
            _mark_zero_reap(database, auth, rid, mark=True)

            with pytest.raises(StoreUnavailable):
                store.typed_record_zero_reap_settle(
                    auth.id, generation=_sample_generation(auth), mark_intent="settle", now=FIXED_NOW,
                )
            drained = settle_outbox_drain.drain_settle_outbox(10, settings=cfg)
            assert drained["outcomes"].get(ApplyOutcome.INVALID_ROW, 0) >= 1
            dead = outbox.get(auth.id, "settle")
            assert dead is not None and dead.status == "dead" and dead.last_error == "invalid_row"
            expected_gid = generation_id_for_authorization(auth.id)
            bench_id = _benchmark_id(store, auth, _sample_generation(auth))
            assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


# -- Round 9 step 1: unified uncertain store errors and mark comparison ------


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize("exc_kind", ["unknown", "cancelled"])
def test_native_zero_reap_valid_to_valid_unknown_on_auth_read_parks_at_seven_attempts(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    exc_kind: str,
) -> None:
    """Valid 9-token intent at 7 attempts refreshed to 40 before claim, then
    SDK Unknown or Cancelled on the initial authorization read parks at 7
    attempts without dead-lettering or alerting, and next pass records 40."""
    from google.api_core.exceptions import Cancelled, Unknown

    from trusted_router.services import settle_outbox_worker
    from trusted_router.services.settle_outbox_apply import ApplyOutcome
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED, ENQ_REFRESHED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"v2vu-{exc_kind[:3]}-{uuid4().hex[:5]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox = SpannerSettleOutbox(database, pt)
            assert outbox.enqueue(_native_older_row(auth, rid, 9, 142), initial_delay_seconds=0) == ENQ_INSERTED
            database.run_in_transaction(
                lambda tx: tx.execute_update(
                    "UPDATE tr_settle_outbox SET attempts=7, last_error='prior error', "
                    "next_attempt_at=@due WHERE authorization_id=@aid AND intent_kind='settle'",
                    params={"due": dt.datetime(2020, 1, 1, tzinfo=dt.UTC), "aid": auth.id},
                    param_types={"due": pt.TIMESTAMP, "aid": pt.STRING},
                )
            )
            cands = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
            assert outbox.enqueue(_native_older_row(auth, rid, 40, 306), initial_delay_seconds=0) == ENQ_REFRESHED
            [claimed] = outbox.claim_candidates(cands, lease_seconds=300)
            _mark_zero_reap(database, auth, rid, mark=True)

            alerts: list[Any] = []
            monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))
            orig_get_auth = SpannerStore.get_gateway_authorization
            exc_cls = Unknown if exc_kind == "unknown" else Cancelled
            injected = {"n": 0}

            def fail_auth_uncertain(self: Any, authorization_id: str) -> Any:
                if authorization_id == auth.id and injected["n"] == 0:
                    injected["n"] += 1
                    raise exc_cls(f"{exc_kind} on native auth read")
                return orig_get_auth(self, authorization_id)

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(SpannerStore, "get_gateway_authorization", fail_auth_uncertain)
                assert settle_outbox_worker._WORKSPACES.enter(claimed.workspace_id, 1)
                try:
                    _count, worker_outcome, _amt = settle_outbox_worker._apply_claimed(
                        outbox, claimed, (None, None), time.monotonic() + 60.0, None, 0.0, cfg.service_surface,
                    )
                finally:
                    settle_outbox_worker._WORKSPACES.leave(claimed.workspace_id)

            assert injected["n"] == 1
            assert worker_outcome == ApplyOutcome.PARK_TYPED_UNAVAILABLE
            assert alerts == []
            parked = outbox.get(auth.id, "settle")
            assert parked is not None
            assert parked.status == "pending"
            assert parked.attempts == 7
            assert parked.lease_owner is None
            assert json.loads(parked.settle_body or "{}")["actual_output_tokens"] == 40
            expected_gid = generation_id_for_authorization(auth.id)
            bench_id = _benchmark_id(store, auth, _sample_generation(auth))
            assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)

            _native_make_due(database, auth.id)
            drained = settle_outbox_drain.drain_settle_outbox(10, settings=cfg)
            assert drained["outcomes"].get(ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE, 0) >= 1
            _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=True)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_reap_valid_to_valid_apply_error_releases_superseded_row_at_seven_attempts(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    """Round 9 must-fix 1 on native Spanner: a non-uncertain apply error on a
    stale 9-token candidate after a 40-token refresh compares frozen inputs in
    mark and releases with attempts and last_error unchanged."""
    from trusted_router.services import settle_outbox_worker
    from trusted_router.services.settle_outbox_apply import ApplyOutcome
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED, ENQ_REFRESHED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r9v2ve-{uuid4().hex[:6]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox = SpannerSettleOutbox(database, pt)
            assert outbox.enqueue(_native_older_row(auth, rid, 9, 142), initial_delay_seconds=0) == ENQ_INSERTED
            database.run_in_transaction(
                lambda tx: tx.execute_update(
                    "UPDATE tr_settle_outbox SET attempts=7, last_error='prior error', "
                    "next_attempt_at=@due WHERE authorization_id=@aid AND intent_kind='settle'",
                    params={"due": dt.datetime(2020, 1, 1, tzinfo=dt.UTC), "aid": auth.id},
                    param_types={"due": pt.TIMESTAMP, "aid": pt.STRING},
                )
            )
            cands = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
            assert outbox.enqueue(_native_older_row(auth, rid, 40, 306), initial_delay_seconds=0) == ENQ_REFRESHED
            [claimed] = outbox.claim_candidates(cands, lease_seconds=300)
            _mark_zero_reap(database, auth, rid, mark=True)

            alerts: list[Any] = []
            monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))
            orig_get_auth = SpannerStore.get_gateway_authorization
            injected = {"n": 0}

            def fail_auth_runtime(self: Any, authorization_id: str) -> Any:
                if authorization_id == auth.id and injected["n"] == 0:
                    injected["n"] += 1
                    raise RuntimeError("unexpected validation error")
                return orig_get_auth(self, authorization_id)

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(SpannerStore, "get_gateway_authorization", fail_auth_runtime)
                assert settle_outbox_worker._WORKSPACES.enter(claimed.workspace_id, 1)
                try:
                    _count, worker_outcome, _amt = settle_outbox_worker._apply_claimed(
                        outbox, claimed, (None, None), time.monotonic() + 60.0, None, 0.0, cfg.service_surface,
                    )
                finally:
                    settle_outbox_worker._WORKSPACES.leave(claimed.workspace_id)

            assert injected["n"] == 1
            assert worker_outcome == ApplyOutcome.ERROR
            assert alerts == []
            released = outbox.get(auth.id, "settle")
            assert released is not None
            assert released.status == "pending"
            assert released.attempts == 7
            assert released.last_error == "prior error"
            assert released.lease_owner is None
            assert json.loads(released.settle_body or "{}")["actual_output_tokens"] == 40
            expected_gid = generation_id_for_authorization(auth.id)
            bench_id = _benchmark_id(store, auth, _sample_generation(auth))
            assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)

            drained = settle_outbox_drain.drain_settle_outbox(10, settings=cfg)
            assert drained["outcomes"].get(ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE, 0) >= 1
            _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=True)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize("exc_kind", ["unknown", "cancelled"])
def test_native_zero_reap_malformed_to_valid_unknown_on_invalid_check_read_parks_at_seven_attempts(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    exc_kind: str,
) -> None:
    """Malformed advisory candidate at 7 attempts refreshed to 40, then SDK
    Unknown or Cancelled on _invalid_or_superseded's read parks at 7 attempts
    without dead-lettering or alerting."""
    from google.api_core.exceptions import Cancelled, Unknown

    from trusted_router.services import settle_outbox_worker
    from trusted_router.services.settle_outbox_apply import ApplyOutcome
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED, ENQ_REFRESHED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"m2v-{exc_kind[:3]}-{uuid4().hex[:5]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox = SpannerSettleOutbox(database, pt)
            malformed = SettleOutboxRow(
                authorization_id=auth.id,
                intent_kind="settle",
                settle_origin="typed",
                actual_cost_micro=142,
                reservation_id=rid,
                selected_endpoint_id=auth.endpoint_id,
                model_id=auth.model_id,
                selected_usage_type="Credits",
                settle_body="not-json{",
            )
            assert outbox.enqueue(malformed, initial_delay_seconds=0) == ENQ_INSERTED
            database.run_in_transaction(
                lambda tx: tx.execute_update(
                    "UPDATE tr_settle_outbox SET attempts=7, last_error='prior error', "
                    "next_attempt_at=@due WHERE authorization_id=@aid AND intent_kind='settle'",
                    params={"due": dt.datetime(2020, 1, 1, tzinfo=dt.UTC), "aid": auth.id},
                    param_types={"due": pt.TIMESTAMP, "aid": pt.STRING},
                )
            )
            cands = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
            assert outbox.enqueue(_native_older_row(auth, rid, 40, 306), initial_delay_seconds=0) == ENQ_REFRESHED
            [claimed] = outbox.claim_candidates(cands, lease_seconds=300)
            _mark_zero_reap(database, auth, rid, mark=True)

            alerts: list[Any] = []
            monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))
            orig_get = SpannerSettleOutbox.get
            exc_cls = Unknown if exc_kind == "unknown" else Cancelled
            injected = {"n": 0}

            def fail_outbox_get(self: SpannerSettleOutbox, authorization_id: str, intent_kind: str) -> Any:
                if authorization_id == auth.id and intent_kind == "settle" and injected["n"] == 0:
                    injected["n"] += 1
                    raise exc_cls(f"{exc_kind} on native _invalid_or_superseded read")
                return orig_get(self, authorization_id, intent_kind)

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(SpannerSettleOutbox, "get", fail_outbox_get)
                assert settle_outbox_worker._WORKSPACES.enter(claimed.workspace_id, 1)
                try:
                    _count, worker_outcome, _amt = settle_outbox_worker._apply_claimed(
                        outbox, claimed, (None, None), time.monotonic() + 60.0, None, 0.0, cfg.service_surface,
                    )
                finally:
                    settle_outbox_worker._WORKSPACES.leave(claimed.workspace_id)

            assert injected["n"] == 1
            assert worker_outcome == ApplyOutcome.PARK_TYPED_UNAVAILABLE
            assert alerts == []
            parked = outbox.get(auth.id, "settle")
            assert parked is not None
            assert parked.status == "pending"
            assert parked.attempts == 7
            assert parked.lease_owner is None
            assert json.loads(parked.settle_body or "{}")["actual_output_tokens"] == 40
            expected_gid = generation_id_for_authorization(auth.id)
            bench_id = _benchmark_id(store, auth, _sample_generation(auth))
            assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)

            _native_make_due(database, auth.id)
            drained = settle_outbox_drain.drain_settle_outbox(10, settings=cfg)
            assert drained["outcomes"].get(ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE, 0) >= 1
            _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=True)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize(
    "failure_resolution",
    [
        "activity_repair_expired",
        "already_released_free",
        "reservation_missing",
        "invalid_row",
        "error",
        "unknown_outcome",
    ],
)
def test_native_zero_reap_correction_after_failed_read_before_resolution_releases_without_dead_letter(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    failure_resolution: str,
) -> None:
    """Payload-only replacement (9 -> 40 output tokens at constant cost 306)
    arriving before any of the six failure-resolution mark calls on a 7-attempt
    row releases with attempts and last_error unchanged and no alert."""
    from trusted_router.services.settle_outbox_apply import ApplyOutcome, apply_frozen_settle
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED, ENQ_REFRESHED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"post-{failure_resolution[:3]}-{uuid4().hex[:5]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox = SpannerSettleOutbox(database, pt)
            assert outbox.enqueue(_native_older_row(auth, rid, 9, 306), initial_delay_seconds=0) == ENQ_INSERTED
            if failure_resolution == "activity_repair_expired":
                expired_since = (
                    dt.datetime.now(dt.UTC)
                    - dt.timedelta(seconds=settle_outbox_drain._ACTIVITY_REPAIR_MAX_AGE_SECONDS + 60)
                ).isoformat().replace("+00:00", "Z")
                prior_error = f"{settle_outbox_drain._ACTIVITY_PARK_NOTE} since={expired_since}"
            else:
                prior_error = "prior error"
            database.run_in_transaction(
                lambda tx: tx.execute_update(
                    "UPDATE tr_settle_outbox SET attempts=7, last_error=@err, "
                    "next_attempt_at=@due WHERE authorization_id=@aid AND intent_kind='settle'",
                    params={"err": prior_error, "due": dt.datetime(2020, 1, 1, tzinfo=dt.UTC), "aid": auth.id},
                    param_types={"err": pt.STRING, "due": pt.TIMESTAMP, "aid": pt.STRING},
                )
            )
            cands = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
            [claimed] = outbox.claim_candidates(cands, lease_seconds=60)
            _mark_zero_reap(database, auth, rid, mark=True)
            alerts: list[Any] = []
            monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))

            error_note: str | None = None
            apply_error: Exception | None = None
            if failure_resolution == "activity_repair_expired":
                outcome = ApplyOutcome.ACTIVITY_PENDING
            elif failure_resolution == "already_released_free":
                outcome = ApplyOutcome.ALREADY_RELEASED_FREE
            elif failure_resolution == "reservation_missing":
                outcome = ApplyOutcome.RESERVATION_MISSING
            elif failure_resolution == "invalid_row":
                outcome = ApplyOutcome.INVALID_ROW
            elif failure_resolution == "error":
                with pytest.MonkeyPatch.context() as patch:
                    patch.setattr(
                        SpannerStore,
                        "get_gateway_authorization",
                        lambda _self, _aid: (_ for _ in ()).throw(RuntimeError("read failure before correction")),
                    )
                    try:
                        apply_frozen_settle(claimed)
                        raise AssertionError("expected RuntimeError")
                    except RuntimeError as exc:
                        outcome = ApplyOutcome.ERROR
                        apply_error = exc
                        error_note = f"{type(exc).__name__}: {exc}"
            else:
                outcome = "unexpected_custom_outcome"

            database.run_in_transaction(
                lambda tx: tx.execute_update(
                    "UPDATE tr_settle_outbox SET leased_until=@exp "
                    "WHERE authorization_id=@aid AND intent_kind='settle'",
                    params={"exp": dt.datetime(2020, 1, 1, tzinfo=dt.UTC), "aid": auth.id},
                    param_types={"exp": pt.TIMESTAMP, "aid": pt.STRING},
                )
            )
            assert outbox.enqueue(_native_older_row(auth, rid, 40, 306), initial_delay_seconds=0) == ENQ_REFRESHED

            settle_outbox_drain._resolve_row(
                outbox, claimed, outcome, error_note=error_note, apply_error=apply_error,
            )

            assert alerts == []
            released = outbox.get(auth.id, "settle")
            assert released is not None
            assert released.status == "pending"
            assert released.attempts == 7
            assert released.last_error == prior_error
            assert released.lease_owner is None
            assert json.loads(released.settle_body or "{}")["actual_output_tokens"] == 40
            expected_gid = generation_id_for_authorization(auth.id)
            bench_id = _benchmark_id(store, auth, _sample_generation(auth))
            assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)

            drained = settle_outbox_drain.drain_settle_outbox(10, settings=cfg)
            assert drained["outcomes"].get(ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE, 0) >= 1
            _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=True)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_reap_seven_attempt_unknown_ack_then_confirm_then_next_pass_auth_read(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    """Round 9 should-fix 3 row 1 on native Spanner: commit succeeds with
    Unknown on acknowledgement, Unknown on confirmation reread, and Unknown on
    the next pass's initial authorization read; stays pending at 7 attempts
    with records 1/1/1 and no exhausted-retries alert."""
    from google.api_core.exceptions import Unknown

    from tests.test_async_settle_ticket import settings as async_settings
    from trusted_router.services import settle_outbox_worker
    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = async_settings(
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=True,
            settle_outbox_worker_concurrency=1,
            settle_outbox_claim_batch=1,
            service_surface="combined",
            async_settle_handoff_mode="outbox",
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r9sf3a-{uuid4().hex[:6]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox, _row = _native_seed_async_row(database, store, cfg, auth)
            database.run_in_transaction(
                lambda tx: tx.execute_update(
                    "UPDATE tr_settle_outbox SET attempts=7 "
                    "WHERE authorization_id=@aid AND intent_kind='settle'",
                    params={"aid": auth.id},
                    param_types={"aid": pt.STRING},
                )
            )
            _mark_zero_reap(database, auth, rid, mark=True)
            alerts: list[Any] = []
            monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))
            orig_record = SpannerStore.typed_record_zero_reap_settle
            orig_get_auth = SpannerStore.get_gateway_authorization
            state = {"rec": 0, "confirm_unknown": 0, "next_pass_unknown": 0}

            def commit_then_unknown(self: Any, authorization_id: str, *args: Any, **kwargs: Any) -> Any:
                if authorization_id == auth.id and state["rec"] == 0:
                    state["rec"] += 1
                    committed = orig_record(self, authorization_id, *args, **kwargs)
                    assert committed is not None
                    raise Unknown("unknown on native ack")
                return orig_record(self, authorization_id, *args, **kwargs)

            def fail_confirm_then_next_pass(self: Any, authorization_id: str) -> Any:
                if authorization_id == auth.id and state["rec"] == 1:
                    if state["confirm_unknown"] == 0:
                        state["confirm_unknown"] += 1
                        raise Unknown("unknown on native confirmation reread")
                    if state["next_pass_unknown"] == 0:
                        state["next_pass_unknown"] += 1
                        raise Unknown("unknown on native next pass initial auth read")
                return orig_get_auth(self, authorization_id)

            def run_one_worker_claim() -> str:
                _native_make_due(database, auth.id)
                cands = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
                [claimed] = outbox.claim_candidates(cands, lease_seconds=300)
                assert settle_outbox_worker._WORKSPACES.enter(claimed.workspace_id, 1)
                try:
                    _count, outcome, _amt = settle_outbox_worker._apply_claimed(
                        outbox, claimed, (None, None), time.monotonic() + 60.0, None, 0.0, cfg.service_surface,
                    )
                finally:
                    settle_outbox_worker._WORKSPACES.leave(claimed.workspace_id)
                return outcome

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(SpannerStore, "typed_record_zero_reap_settle", commit_then_unknown)
                patch.setattr(SpannerStore, "get_gateway_authorization", fail_confirm_then_next_pass)
                assert run_one_worker_claim() == ApplyOutcome.PARK_TYPED_UNAVAILABLE
                assert run_one_worker_claim() == ApplyOutcome.PARK_TYPED_UNAVAILABLE

            assert state == {"rec": 1, "confirm_unknown": 1, "next_pass_unknown": 1}
            assert alerts == []
            parked = outbox.get(auth.id, "settle")
            assert parked is not None and parked.status == "pending" and parked.attempts == 7
            expected_gid = generation_id_for_authorization(auth.id)
            bench_id = _benchmark_id(store, auth, _sample_generation(auth))
            assert _table_counts(database, expected_gid, bench_id) == (1, 1, 1)

            assert run_one_worker_claim() == ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE
            _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=True)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize("caller", ["drain_worker", "async_finish"])
@pytest.mark.parametrize("phase", ["after_commit", "before_commit"])
def test_native_zero_reap_seven_attempt_sdk_cancelled_in_shared_apply(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    caller: str,
    phase: str,
) -> None:
    """Round 9 should-fix 3 row 2 on native Spanner: SDK Cancelled right after
    commit confirms the winner (done in drain, 200 refunded on direct async-v1
    finish, no dead row, no alert); before commit it parks at 7 or answers 503."""
    from fastapi import HTTPException
    from google.api_core.exceptions import Cancelled

    from tests.test_async_settle_ticket import settings as async_settings
    from trusted_router.services import settle_outbox_worker
    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = async_settings(
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=True,
            settle_outbox_worker_concurrency=1,
            settle_outbox_claim_batch=1,
            service_surface="combined",
            async_settle_handoff_mode="outbox",
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r9can-{caller[:2]}{phase[:2]}-{uuid4().hex[:5]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox, row = _native_seed_async_row(database, store, cfg, auth)
            database.run_in_transaction(
                lambda tx: tx.execute_update(
                    "UPDATE tr_settle_outbox SET attempts=7 "
                    "WHERE authorization_id=@aid AND intent_kind='settle'",
                    params={"aid": auth.id},
                    param_types={"aid": pt.STRING},
                )
            )
            _mark_zero_reap(database, auth, rid, mark=True)
            alerts: list[Any] = []
            monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))
            orig_record = SpannerStore.typed_record_zero_reap_settle
            injected = {"n": 0}

            def inject_cancelled(self: Any, authorization_id: str, *args: Any, **kwargs: Any) -> Any:
                if authorization_id == auth.id and injected["n"] == 0:
                    injected["n"] += 1
                    if phase == "before_commit":
                        raise Cancelled("native rpc cancelled before commit")
                    committed = orig_record(self, authorization_id, *args, **kwargs)
                    assert committed is not None
                    raise Cancelled("native rpc cancelled right after commit")
                return orig_record(self, authorization_id, *args, **kwargs)

            monkeypatch.setattr(SpannerStore, "typed_record_zero_reap_settle", inject_cancelled)
            if caller == "drain_worker":
                cands = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
                [claimed] = outbox.claim_candidates(cands, lease_seconds=300)
                assert settle_outbox_worker._WORKSPACES.enter(claimed.workspace_id, 1)
                try:
                    _count, worker_outcome, _amt = settle_outbox_worker._apply_claimed(
                        outbox, claimed, (None, None), time.monotonic() + 60.0, None, 0.0, cfg.service_surface,
                    )
                finally:
                    settle_outbox_worker._WORKSPACES.leave(claimed.workspace_id)
            elif phase == "after_commit":
                resp = async_settle_handler.finish(row, outbox, surface=cfg.service_surface)
            else:
                with pytest.raises(HTTPException) as caught:
                    async_settle_handler.finish(row, outbox, surface=cfg.service_surface)

            assert injected["n"] == 1
            assert alerts == []
            intent = outbox.get(auth.id, "settle")
            assert intent is not None
            if phase == "after_commit":
                if caller == "drain_worker":
                    assert worker_outcome == ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE
                else:
                    assert resp.status_code == 200
                    view = json.loads(resp.body)["data"]["trusted_router_settlement"]
                    assert view["settlement_status"] == "refunded" and view["cost_microdollars"] == 0
                assert intent.status == "done"
                _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=True)
            else:
                if caller == "drain_worker":
                    assert worker_outcome == ApplyOutcome.PARK_TYPED_UNAVAILABLE
                else:
                    assert caught.value.status_code == 503
                assert intent.status == "pending"
                assert intent.attempts == 7
                expected_gid = generation_id_for_authorization(auth.id)
                bench_id = _benchmark_id(store, auth, _sample_generation(auth))
                assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize("exc_kind", ["unknown", "cancelled"])
def test_native_zero_reap_direct_async_finish_maps_uncertain_reads_to_503(
    native_emulator_resources: tuple[Any, str],
    backend: str,
    exc_kind: str,
) -> None:
    """Round 9 step 1 on native Spanner: direct async_settle_handler.finish
    maps uncertain store errors on outbox reads to HTTP 503."""
    from fastapi import HTTPException
    from google.api_core.exceptions import Cancelled, Unknown

    from tests.test_async_settle_ticket import settings as async_settings

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = async_settings(
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=True,
            service_surface="combined",
            async_settle_handoff_mode="outbox",
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r9fin-{exc_kind[:3]}-{uuid4().hex[:5]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox, row = _native_seed_async_row(database, store, cfg, auth)
            _mark_zero_reap(database, auth, rid, mark=True)
            exc_cls = Unknown if exc_kind == "unknown" else Cancelled
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(
                    SpannerSettleOutbox,
                    "get",
                    lambda _self, _aid, _kind: (_ for _ in ()).throw(exc_cls("native outbox read failed")),
                )
                with pytest.raises(HTTPException) as caught:
                    async_settle_handler.finish(row, outbox, surface=cfg.service_surface)
            assert caught.value.status_code == 503
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


# -- Round 9 step 2: auto-refill preservation on faulted/reconciled leased ---


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_reap_three_faulted_leased_deliveries_then_dedicated_drain_preserves_refill(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    """Round 9 should-fix 2 ordering 1 on native Spanner: three faulted
    post-enqueue reads answer 503 while preserving one authorization-id refill
    note; a paymentless dedicated drain settles for 306 and replay succeeds."""
    from fastapi import HTTPException
    from google.api_core.exceptions import DeadlineExceeded

    from trusted_router.services import refill_followups
    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, _rid = _seed_leased_row(
            database,
            suffix=f"r9ref1-{uuid4().hex[:6]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            def _handle_door(request: httpx.Request) -> httpx.Response:
                if request.url.path == "/v1/settle":
                    return httpx.Response(200, json={"Status": "won", "Kind": "settle", "Charge": 306})
                if request.url.path == "/v1/disposition":
                    return httpx.Response(
                        200,
                        json={"Status": "settled", "Outcome": "settled", "Cost": 306, "CostKnown": True},
                    )
                return httpx.Response(200, json={"Status": "pending"})

            monkeypatch.setattr(
                gateway,
                "_fastpath_client",
                fd.FrontDoorClient(
                    lambda _b: ("10.0.0.1:8080",),
                    timeout_seconds=60.0,
                    clock=lambda: 0.0,
                    transport=httpx.MockTransport(_handle_door),
                ),
            )
            owner_follow_ups = refill_followups.RefillFollowUps()
            owner_follow_ups.enable()
            monkeypatch.setattr(refill_followups, "FOLLOW_UPS", owner_follow_ups)

            body = _native_older_body(auth, 40)
            orig_enqueue = SpannerSettleOutbox.enqueue
            orig_get_auth = SpannerStore.get_gateway_authorization
            state = {"enqueued": 0, "faulted": 0}

            def track_enqueue(self: SpannerSettleOutbox, row: SettleOutboxRow, *args: Any, **kwargs: Any) -> str:
                res = orig_enqueue(self, row, *args, **kwargs)
                if row.authorization_id == auth.id:
                    state["enqueued"] += 1
                return res

            def fault_after_enqueue(self: Any, authorization_id: str) -> Any:
                if authorization_id == auth.id and state["enqueued"] > state["faulted"]:
                    state["faulted"] += 1
                    raise DeadlineExceeded("native post-enqueue read failed")
                return orig_get_auth(self, authorization_id)

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(SpannerSettleOutbox, "enqueue", track_enqueue)
                patch.setattr(SpannerStore, "get_gateway_authorization", fault_after_enqueue)
                for _ in range(3):
                    with pytest.raises(HTTPException) as caught:
                        gateway._settle_gateway_authorization(body, success=True, settings=cfg)
                    assert caught.value.status_code == 503
                    assert (caught.value.headers or {}).get("Retry-After") == "1"

            assert state == {"enqueued": 3, "faulted": 3}
            assert list(owner_follow_ups._work[auth.workspace_id].unbooked) == [auth.id]

            worker_follow_ups = refill_followups.RefillFollowUps()
            drain_cfg = cfg.model_copy(update={"service_surface": "settle-drain"})
            _native_make_due(database, auth.id)
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(refill_followups, "FOLLOW_UPS", worker_follow_ups)
                drained = settle_outbox_drain.drain_settle_outbox(10, settings=drain_cfg)
            assert drained["outcomes"].get(ApplyOutcome.SETTLED_NOW, 0) >= 1
            assert worker_follow_ups.pending() == 0

            replay = gateway._settle_gateway_authorization(body, success=True, settings=cfg)["data"]
            assert replay["already_settled"] is True
            assert replay["disposition"] == "already_finalized"
            assert replay["cost_microdollars"] == 306
            assert list(owner_follow_ups._work[auth.workspace_id].unbooked) == [auth.id]
            stored = store.get_gateway_authorization(auth.id)
            assert stored is not None and stored.settled and stored.finalized_cost_microdollars == 306
            assert stored.zero_reap_at is None
            assert refill_followups.booking_evidence(stored, cfg) == refill_followups.BOOKED
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_reap_enq_leased_worker_completes_positive_settle_before_reread_preserves_refill(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    """Round 9 should-fix 2 ordering 2 on native Spanner: an ENQ_LEASED worker
    completes an ordinary positive-cost settle before a successful reread; the
    payment-owning gateway preserves the authorization-id refill note."""
    from trusted_router.services import refill_followups
    from trusted_router.services.settle_outbox_apply import ApplyOutcome
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED, ENQ_LEASED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r9ref2-{uuid4().hex[:6]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            monkeypatch.setattr(gateway, "_fastpath_client", _front_door_client(306))
            outbox = SpannerSettleOutbox(database, pt)
            assert outbox.enqueue(_native_older_row(auth, rid, 40, 306), initial_delay_seconds=0) == ENQ_INSERTED
            _native_make_due(database, auth.id)
            cands = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
            [claimed] = outbox.claim_candidates(cands, lease_seconds=300)
            assert claimed.lease_owner is not None

            owner_follow_ups = refill_followups.RefillFollowUps()
            owner_follow_ups.enable()
            monkeypatch.setattr(refill_followups, "FOLLOW_UPS", owner_follow_ups)

            orig_enqueue = SpannerSettleOutbox.enqueue
            seen_enq: list[str] = []

            def settle_after_enq_leased(self: SpannerSettleOutbox, row: SettleOutboxRow, *args: Any, **kwargs: Any) -> str:
                res = orig_enqueue(self, row, *args, **kwargs)
                if row.authorization_id == auth.id:
                    seen_enq.append(res)
                    worker_follow_ups = refill_followups.RefillFollowUps()
                    with pytest.MonkeyPatch.context() as inner:
                        inner.setattr(refill_followups, "FOLLOW_UPS", worker_follow_ups)
                        outcome = settle_outbox_drain.apply_frozen_settle(claimed)
                        assert outcome == ApplyOutcome.SETTLED_NOW
                        settle_outbox_drain._resolve_row(outbox, claimed, outcome, error_note=None)
                    assert worker_follow_ups.pending() == 0
                return res

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(SpannerSettleOutbox, "enqueue", settle_after_enq_leased)
                data = gateway._settle_gateway_authorization(
                    _native_older_body(auth, 40), success=True, settings=cfg,
                )["data"]

            assert seen_enq == [ENQ_LEASED]
            assert data["already_settled"] is True
            assert data["disposition"] == "already_finalized"
            assert data["cost_microdollars"] == 306
            assert list(owner_follow_ups._work[auth.workspace_id].unbooked) == [auth.id]
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


# -- Round 9 step 3: mark_intent always reads settle and rejects non-settle --


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_reap_mark_intent_refund_rejected_and_drain_records_40(
    native_emulator_resources: tuple[Any, str],
    backend: str,
) -> None:
    """Round 9 should-fix 4 on native Spanner: typed_record_zero_reap_settle
    rejects mark_intent='refund' instead of bypassing the pending 40-token
    settle intent, so 0 records are written and the drain records 40."""
    from trusted_router.services.settle_outbox_apply import ApplyOutcome
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r9sf4-{uuid4().hex[:6]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox = SpannerSettleOutbox(database, pt)
            assert outbox.enqueue(_native_older_row(auth, rid, 40, 306), initial_delay_seconds=0) == ENQ_INSERTED
            _native_make_due(database, auth.id)
            _mark_zero_reap(database, auth, rid, mark=True)

            gen_nine = dataclasses.replace(_sample_generation(auth), tokens_completion=9)
            with pytest.raises(ValueError, match="settle"):
                store.typed_record_zero_reap_settle(
                    auth.id,
                    generation=gen_nine,
                    mark_intent="refund",
                    now=FIXED_NOW,
                )

            expected_gid = generation_id_for_authorization(auth.id)
            bench_id = _benchmark_id(store, auth, _sample_generation(auth))
            assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)
            stored = store.get_gateway_authorization(auth.id)
            assert stored is not None and stored.finalized_generation_id is None
            intent = outbox.get(auth.id, "settle")
            assert intent is not None and intent.status == "pending"

            drained = settle_outbox_drain.drain_settle_outbox(10, settings=cfg)
            assert drained["outcomes"].get(ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE, 0) >= 1
            _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=True)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


# -- Round 9 step 4: native planted-change regressions -----------------------


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_reap_payout_validation_failure_checks_supersession(
    native_emulator_resources: tuple[Any, str],
    backend: str,
) -> None:
    """Round 9 should-fix 5 (original planted change 6 on native): a candidate
    failing frozen operator-cost/payout validation whose live row was corrected
    before claim returns CANDIDATE_SUPERSEDED (not INVALID_ROW)."""
    from trusted_router.partner_billing import PARTNER_OPERATOR_COST_SETTLE_FIELD
    from trusted_router.services.settle_outbox_apply import ApplyOutcome
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED, ENQ_REFRESHED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r9p6-{uuid4().hex[:6]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox = SpannerSettleOutbox(database, pt)
            bad_payload = _native_older_body(auth, 40).model_dump(exclude_none=True)
            bad_payload[PARTNER_OPERATOR_COST_SETTLE_FIELD] = -1
            assert outbox.enqueue(
                _native_older_row(auth, rid, 40, 306, settle_body=json.dumps(bad_payload)),
                initial_delay_seconds=0,
            ) == ENQ_INSERTED
            _native_make_due(database, auth.id)

            orig_claim_one = SpannerSettleOutbox._claim_one
            fired = {"n": 0}

            def correct_before_claim(
                self: SpannerSettleOutbox, row: SettleOutboxRow, *, owner: str, lease_until: str,
            ) -> bool:
                if row.authorization_id == auth.id and fired["n"] == 0:
                    fired["n"] += 1
                    assert outbox.enqueue(_native_older_row(auth, rid, 40, 306), initial_delay_seconds=0) == ENQ_REFRESHED
                    _mark_zero_reap(database, auth, rid, mark=True)
                return orig_claim_one(self, row, owner=owner, lease_until=lease_until)

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(SpannerSettleOutbox, "_claim_one", correct_before_claim)
                pass_one = settle_outbox_drain.drain_settle_outbox(10, settings=cfg)

            assert fired["n"] == 1
            assert pass_one["outcomes"].get(ApplyOutcome.CANDIDATE_SUPERSEDED, 0) >= 1
            assert pass_one["outcomes"].get(ApplyOutcome.INVALID_ROW, 0) == 0
            released = outbox.get(auth.id, "settle")
            assert released is not None and released.status == "pending" and released.attempts == 0
            expected_gid = generation_id_for_authorization(auth.id)
            bench_id = _benchmark_id(store, auth, _sample_generation(auth))
            assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)

            pass_two = settle_outbox_drain.drain_settle_outbox(10, settings=cfg)
            assert pass_two["outcomes"].get(ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE, 0) >= 1
            _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=True)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_reap_valid_candidate_replaced_by_malformed_body_does_not_mark_done(
    native_emulator_resources: tuple[Any, str],
    backend: str,
) -> None:
    """Round 9 should-fix 5 (original planted change 7 on native): when a
    valid claimed candidate is superseded by a malformed live body, apply
    returns INVALID_ROW (marking dead with zero records) rather than done."""
    from trusted_router.services.settle_outbox_apply import ApplyOutcome
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED, ENQ_REFRESHED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r9p7-{uuid4().hex[:6]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox = SpannerSettleOutbox(database, pt)
            assert outbox.enqueue(_native_older_row(auth, rid, 9, 142), initial_delay_seconds=0) == ENQ_INSERTED
            _native_make_due(database, auth.id)
            malformed = _native_older_row(auth, rid, 9, 142, settle_body="{}")

            orig_claim_one = SpannerSettleOutbox._claim_one
            fired = {"n": 0}

            def replace_with_malformed(
                self: SpannerSettleOutbox, row: SettleOutboxRow, *, owner: str, lease_until: str,
            ) -> bool:
                if row.authorization_id == auth.id and fired["n"] == 0:
                    fired["n"] += 1
                    assert outbox.enqueue(malformed, initial_delay_seconds=0) == ENQ_REFRESHED
                    _mark_zero_reap(database, auth, rid, mark=True)
                return orig_claim_one(self, row, owner=owner, lease_until=lease_until)

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(SpannerSettleOutbox, "_claim_one", replace_with_malformed)
                drained = settle_outbox_drain.drain_settle_outbox(10, settings=cfg)

            assert fired["n"] == 1
            assert drained["outcomes"].get(ApplyOutcome.INVALID_ROW, 0) >= 1
            dead = outbox.get(auth.id, "settle")
            assert dead is not None and dead.status == "dead" and dead.settle_body == "{}"
            expected_gid = generation_id_for_authorization(auth.id)
            bench_id = _benchmark_id(store, auth, _sample_generation(auth))
            assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)
            stored = store.get_gateway_authorization(auth.id)
            assert stored is not None and stored.finalized_generation_id is None
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_reap_invalid_candidate_supersession_compares_body_at_unchanged_cost(
    native_emulator_resources: tuple[Any, str],
    backend: str,
) -> None:
    """Round 9 should-fix 5 (original planted change 8 on native): replacing a
    malformed body with a valid body at identical actual_cost_micro and
    metadata still triggers CANDIDATE_SUPERSEDED (not INVALID_ROW)."""
    from trusted_router.services.settle_outbox_apply import ApplyOutcome
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED, ENQ_REFRESHED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r9p8-{uuid4().hex[:6]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox = SpannerSettleOutbox(database, pt)
            assert outbox.enqueue(
                _native_older_row(auth, rid, 40, 306, settle_body="{not-json"),
                initial_delay_seconds=0,
            ) == ENQ_INSERTED
            _native_make_due(database, auth.id)

            orig_claim_one = SpannerSettleOutbox._claim_one
            fired = {"n": 0}

            def replace_body_only(
                self: SpannerSettleOutbox, row: SettleOutboxRow, *, owner: str, lease_until: str,
            ) -> bool:
                if row.authorization_id == auth.id and fired["n"] == 0:
                    fired["n"] += 1
                    assert outbox.enqueue(_native_older_row(auth, rid, 40, 306), initial_delay_seconds=0) == ENQ_REFRESHED
                    _mark_zero_reap(database, auth, rid, mark=True)
                return orig_claim_one(self, row, owner=owner, lease_until=lease_until)

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(SpannerSettleOutbox, "_claim_one", replace_body_only)
                pass_one = settle_outbox_drain.drain_settle_outbox(10, settings=cfg)

            assert fired["n"] == 1
            assert pass_one["outcomes"].get(ApplyOutcome.CANDIDATE_SUPERSEDED, 0) >= 1
            assert pass_one["outcomes"].get(ApplyOutcome.INVALID_ROW, 0) == 0
            released = outbox.get(auth.id, "settle")
            assert released is not None and released.status == "pending" and released.attempts == 0
            pass_two = settle_outbox_drain.drain_settle_outbox(10, settings=cfg)
            assert pass_two["outcomes"].get(ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE, 0) >= 1
            _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=True)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_reap_inline_async_retry_does_not_adopt_drain_owner(
    native_emulator_resources: tuple[Any, str],
    backend: str,
) -> None:
    """Round 9 should-fix 5 (original planted change 9 on native): an inline
    async retry after ZeroReapIntentSuperseded must not adopt an expired drain
    lease_owner from the refreshed row."""
    from tests.test_async_settle_ticket import settings as async_settings
    from trusted_router.services.settle_outbox_apply import ApplyOutcome, apply_frozen_settle

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = async_settings(
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=True,
            service_surface="combined",
            async_settle_handoff_mode="outbox",
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r9p9-{uuid4().hex[:6]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox, _row = _native_seed_async_row(database, store, cfg, auth)
            _mark_zero_reap(database, auth, rid, mark=True)
            database.run_in_transaction(
                lambda tx: tx.execute_update(
                    "UPDATE tr_settle_outbox SET lease_owner='drain-worker-other', leased_until=@exp "
                    "WHERE authorization_id=@aid AND intent_kind='settle'",
                    params={"exp": dt.datetime(2020, 1, 1, tzinfo=dt.UTC), "aid": auth.id},
                    param_types={"exp": pt.TIMESTAMP, "aid": pt.STRING},
                )
            )
            live = outbox.get(auth.id, "settle")
            assert live is not None
            stale_body = _native_older_body(auth, 9).model_dump_json(exclude_none=True)
            inline_stale_row = dataclasses.replace(
                live, lease_owner=None, leased_until=None, settle_body=stale_body,
            )

            outcome = apply_frozen_settle(inline_stale_row)
            assert outcome == ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE
            _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=False)
            after = outbox.get(auth.id, "settle")
            assert after is not None and after.status == "pending" and after.lease_owner == "drain-worker-other"
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_reap_delegated_async_5xx_after_commit_reconciles(
    native_emulator_resources: tuple[Any, str],
    backend: str,
) -> None:
    """Round 9 should-fix 5 (original planted change 10 on native): delegated
    async-v1 finish that commits and then raises HTTP 503 reconciles to
    refunded at zero instead of propagating 503."""
    from fastapi import HTTPException

    from tests.test_async_settle_ticket import settings as async_settings

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = async_settings(
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=True,
            service_surface="combined",
            async_settle_handoff_mode="outbox",
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r9p10-{uuid4().hex[:5]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            _native_seed_async_row(database, store, cfg, auth)
            _mark_zero_reap(database, auth, rid, mark=True)
            body_nine = _native_older_body(auth, 9)
            orig_finish = async_settle_handler.finish
            fired = {"n": 0}

            def commit_then_503(*args: Any, **kwargs: Any) -> Any:
                fired["n"] += 1
                orig_finish(*args, **kwargs)
                raise HTTPException(status_code=503, detail="post-commit delegated 503")

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(async_settle_handler, "finish", commit_then_503)
                data = gateway._settle_gateway_authorization(body_nine, success=True, settings=cfg)["data"]

            assert fired["n"] == 1
            assert data["already_settled"] is True
            assert data["finalization_outcome"] == "refunded"
            assert data["cost_microdollars"] == 0
            _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=True)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_reap_delegated_async_non_409_4xx_propagates_unchanged(
    native_emulator_resources: tuple[Any, str],
    backend: str,
) -> None:
    """Round 9 should-fix 5 (original planted change 11 on native): delegated
    async-v1 finish raising HTTP 400 propagates HTTP 400 unchanged rather than
    being swallowed into 503."""
    from fastapi import HTTPException

    from tests.test_async_settle_ticket import settings as async_settings

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = async_settings(
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=True,
            service_surface="combined",
            async_settle_handoff_mode="outbox",
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r9p11-{uuid4().hex[:5]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            _native_seed_async_row(database, store, cfg, auth)
            _mark_zero_reap(database, auth, rid, mark=True)
            body_nine = _native_older_body(auth, 9)

            def raise_400(*_args: Any, **_kwargs: Any) -> Any:
                raise HTTPException(status_code=400, detail="bad delegated payload")

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(async_settle_handler, "finish", raise_400)
                with pytest.raises(HTTPException) as caught:
                    gateway._settle_gateway_authorization(body_nine, success=True, settings=cfg)

            assert caught.value.status_code == 400
            expected_gid = generation_id_for_authorization(auth.id)
            bench_id = _benchmark_id(store, auth, _sample_generation(auth))
            assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)
            stored = store.get_gateway_authorization(auth.id)
            assert stored is not None and stored.finalized_generation_id is None
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_reap_mark_transactional_comparison_detects_body_only_correction_at_same_cost(
    native_emulator_resources: tuple[Any, str],
    backend: str,
) -> None:
    """Round 9 should-fix 5 (additional planted change 1 on native): correcting
    only settle_body after validation at unchanged cost must be detected inside
    mark's transaction and released instead of dead-lettered."""
    from trusted_router.services.settle_outbox_apply import ApplyOutcome, apply_frozen_settle
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED, ENQ_REFRESHED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r9a1-{uuid4().hex[:6]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox = SpannerSettleOutbox(database, pt)
            assert outbox.enqueue(
                _native_older_row(auth, rid, 40, 306, settle_body="not-json{"),
                initial_delay_seconds=0,
            ) == ENQ_INSERTED
            _native_make_due(database, auth.id)
            cands = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
            [claimed] = outbox.claim_candidates(cands, lease_seconds=60)
            _mark_zero_reap(database, auth, rid, mark=True)
            outcome = apply_frozen_settle(claimed)
            assert outcome == ApplyOutcome.INVALID_ROW

            database.run_in_transaction(
                lambda tx: tx.execute_update(
                    "UPDATE tr_settle_outbox SET leased_until=@exp "
                    "WHERE authorization_id=@aid AND intent_kind='settle'",
                    params={"exp": dt.datetime(2020, 1, 1, tzinfo=dt.UTC), "aid": auth.id},
                    param_types={"exp": pt.TIMESTAMP, "aid": pt.STRING},
                )
            )
            assert outbox.enqueue(_native_older_row(auth, rid, 40, 306), initial_delay_seconds=0) == ENQ_REFRESHED
            settle_outbox_drain._resolve_row(outbox, claimed, outcome, error_note=None)

            released = outbox.get(auth.id, "settle")
            assert released is not None
            assert released.status == "pending"
            assert released.lease_owner is None
            assert json.loads(released.settle_body or "{}")["actual_output_tokens"] == 40
            drained = settle_outbox_drain.drain_settle_outbox(10, settings=cfg)
            assert drained["outcomes"].get(ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE, 0) >= 1
            _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=True)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_reap_mark_superseded_release_preserves_seven_attempts_and_last_error(
    native_emulator_resources: tuple[Any, str],
    backend: str,
) -> None:
    """Round 9 should-fix 5 (additional planted change 2 on native): releasing
    a superseded claim from 7 attempts with an existing last_error preserves
    both attempts=7 and last_error unchanged."""
    from trusted_router.services.settle_outbox_apply import ApplyOutcome, apply_frozen_settle
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED, ENQ_REFRESHED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r9a2-{uuid4().hex[:6]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox = SpannerSettleOutbox(database, pt)
            assert outbox.enqueue(
                _native_older_row(auth, rid, 9, 142, settle_body="not-json{"),
                initial_delay_seconds=0,
            ) == ENQ_INSERTED
            database.run_in_transaction(
                lambda tx: tx.execute_update(
                    "UPDATE tr_settle_outbox SET attempts=7, last_error='existing error note', "
                    "next_attempt_at=@due WHERE authorization_id=@aid AND intent_kind='settle'",
                    params={"due": dt.datetime(2020, 1, 1, tzinfo=dt.UTC), "aid": auth.id},
                    param_types={"due": pt.TIMESTAMP, "aid": pt.STRING},
                )
            )
            cands = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
            [claimed] = outbox.claim_candidates(cands, lease_seconds=60)
            _mark_zero_reap(database, auth, rid, mark=True)
            outcome = apply_frozen_settle(claimed)
            assert outcome == ApplyOutcome.INVALID_ROW

            database.run_in_transaction(
                lambda tx: tx.execute_update(
                    "UPDATE tr_settle_outbox SET leased_until=@exp "
                    "WHERE authorization_id=@aid AND intent_kind='settle'",
                    params={"exp": dt.datetime(2020, 1, 1, tzinfo=dt.UTC), "aid": auth.id},
                    param_types={"exp": pt.TIMESTAMP, "aid": pt.STRING},
                )
            )
            assert outbox.enqueue(_native_older_row(auth, rid, 40, 306), initial_delay_seconds=0) == ENQ_REFRESHED
            settle_outbox_drain._resolve_row(outbox, claimed, outcome, error_note=None)

            released = outbox.get(auth.id, "settle")
            assert released is not None
            assert released.status == "pending"
            assert released.attempts == 7
            assert released.last_error == "existing error note"
            assert released.lease_owner is None
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize("exc_kind", ["unknown", "cancelled"])
def test_native_zero_reap_outer_handle_maps_unknown_on_sync_duplicate_lookup_to_503(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    exc_kind: str,
) -> None:
    """SDK Unknown or Cancelled on the synchronous duplicate lookup inside
    async_settle_handler.handle answers HTTP 503 instead of escaping."""
    import copy

    from fastapi import HTTPException
    from google.api_core.exceptions import Cancelled, Unknown

    from tests.test_async_settle_handler import WIRE
    from tests.test_async_settle_ticket import runtime as async_runtime
    from tests.test_async_settle_ticket import settings as async_settings
    from tests.test_zero_reap_settle_readers import CATALOG_CASE
    from trusted_router import billing_snapshot as billing
    from trusted_router.services.async_settle import snapshot_projection

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = async_settings(
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=True,
            service_surface="combined",
            async_settle_handoff_mode="outbox",
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, _rid = _seed_leased_row(
            database,
            suffix=f"hdl-{exc_kind[:3]}-{uuid4().hex[:5]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            rt = async_runtime()
            now_epoch = int(time.time())
            cfg.fastpath_pilot_workspaces = auth.workspace_id
            cfg.parse_fastpath_pilot()
            cfg.async_settle_fastpath_overlap_workspaces = auth.workspace_id
            cfg.parse_fastpath_overlap_workspaces()
            auth.invocation_nonce = "nonce-v1"
            snapshot = billing.parse_snapshot(json.dumps(CATALOG_CASE["snapshot"]))
            context = billing.Eligibility()
            projection = snapshot_projection(
                authorization=auth,
                snapshot=snapshot,
                requested=context,
                runtime=rt,
                settings=cfg,
                now=now_epoch,
            )
            body_dict = copy.deepcopy(WIRE)
            body_dict.update(
                billing_snapshot=snapshot.model_dump(mode="json"),
                settlement_ticket=projection["settlement_ticket"],
                raw_usage=copy.deepcopy(CATALOG_CASE["raw_usage"]),
                observed=context.model_dump(),
            )
            body_dict["terminal"].update(
                authorization_id=auth.id,
                generation_id=generation_id_for_authorization(auth.id),
                workspace_id=auth.workspace_id,
                key_id=auth.key_hash,
                snapshot_hash=projection["billing_snapshot_hash"],
                selected_endpoint=CATALOG_CASE["selected_endpoint"],
                route_type=context.route_type,
                streamed=context.streamed,
                terminal_kind="settle",
                usage=copy.deepcopy(CATALOG_CASE["expected_normalized_usage"]),
                charge_micro=CATALOG_CASE["expected_charge_micro"],
            )
            raw = json.dumps(body_dict).encode("utf-8")
            monkeypatch.setattr(time, "time", lambda: now_epoch)
            exc_cls = Unknown if exc_kind == "unknown" else Cancelled
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(
                    SpannerSettleOutbox,
                    "get",
                    lambda _self, _aid, _kind: (_ for _ in ()).throw(exc_cls(f"native sync dup lookup {exc_kind}")),
                )
                with pytest.raises(HTTPException) as caught:
                    async_settle_handler.handle(
                        raw, kind="settle", runtime=rt, settings=cfg, started=time.monotonic(), synchronous=True,
                    )
            assert caught.value.status_code == 503
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_reap_enq_leased_unmarked_settled_winner_returns_already_finalized_not_pending(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    """Round 9 should-fix 5 (additional planted change 4 on native): an
    ordinary unmarked positive-cost settlement completing between ENQ_LEASED
    enqueue and reread returns already_finalized (not intent_durable)."""
    from trusted_router.services.settle_outbox_apply import ApplyOutcome
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED, ENQ_LEASED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"r9a4-{uuid4().hex[:6]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            monkeypatch.setattr(gateway, "_fastpath_client", _front_door_client(306))
            outbox = SpannerSettleOutbox(database, pt)
            assert outbox.enqueue(_native_older_row(auth, rid, 40, 306), initial_delay_seconds=0) == ENQ_INSERTED
            _native_make_due(database, auth.id)
            cands = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
            [claimed] = outbox.claim_candidates(cands, lease_seconds=300)

            orig_enqueue = SpannerSettleOutbox.enqueue
            seen_enq: list[str] = []

            def complete_between_enqueue_and_reread(
                self: SpannerSettleOutbox, row: SettleOutboxRow, *args: Any, **kwargs: Any,
            ) -> str:
                res = orig_enqueue(self, row, *args, **kwargs)
                if row.authorization_id == auth.id:
                    seen_enq.append(res)
                    outcome = settle_outbox_drain.apply_frozen_settle(claimed)
                    assert outcome == ApplyOutcome.SETTLED_NOW
                    settle_outbox_drain._resolve_row(outbox, claimed, outcome, error_note=None)
                return res

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(SpannerSettleOutbox, "enqueue", complete_between_enqueue_and_reread)
                data = gateway._settle_gateway_authorization(
                    _native_older_body(auth, 40), success=True, settings=cfg,
                )["data"]

            assert seen_enq == [ENQ_LEASED]
            assert data["already_settled"] is True
            assert data["disposition"] == "already_finalized"
            assert data["cost_microdollars"] == 306
            stored = store.get_gateway_authorization(auth.id)
            assert stored is not None and stored.settled and stored.zero_reap_at is None
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize("exc_kind", ["unknown", "cancelled"])
def test_native_zero_reap_unknown_on_confirmation_reread_parks_at_seven_attempts(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    exc_kind: str,
) -> None:
    """SDK Unknown or Cancelled after commit followed by SDK Unknown or
    Cancelled on the confirmation reread parks at 7 attempts with records
    1/1/1 and no exhausted-retries alert."""
    from google.api_core.exceptions import Cancelled, Unknown

    from tests.test_async_settle_ticket import settings as async_settings
    from trusted_router.services import settle_outbox_worker
    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = async_settings(
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=True,
            settle_outbox_worker_concurrency=1,
            settle_outbox_claim_batch=1,
            service_surface="combined",
            async_settle_handoff_mode="outbox",
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"cf-{exc_kind[:3]}-{uuid4().hex[:5]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox, _row = _native_seed_async_row(database, store, cfg, auth)
            database.run_in_transaction(
                lambda tx: tx.execute_update(
                    "UPDATE tr_settle_outbox SET attempts=7 "
                    "WHERE authorization_id=@aid AND intent_kind='settle'",
                    params={"aid": auth.id},
                    param_types={"aid": pt.STRING},
                )
            )
            _mark_zero_reap(database, auth, rid, mark=True)
            alerts: list[Any] = []
            monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))
            orig_record = SpannerStore.typed_record_zero_reap_settle
            orig_get_auth = SpannerStore.get_gateway_authorization
            exc_cls = Unknown if exc_kind == "unknown" else Cancelled
            state = {"rec": 0, "reread": 0}

            def commit_then_uncertain(self: Any, authorization_id: str, *args: Any, **kwargs: Any) -> Any:
                if authorization_id == auth.id and state["rec"] == 0:
                    state["rec"] += 1
                    committed = orig_record(self, authorization_id, *args, **kwargs)
                    assert committed is not None
                    raise exc_cls(f"native commit ack {exc_kind}")
                return orig_record(self, authorization_id, *args, **kwargs)

            def fail_confirm_reread(self: Any, authorization_id: str) -> Any:
                if authorization_id == auth.id and state["rec"] == 1 and state["reread"] == 0:
                    state["reread"] += 1
                    raise exc_cls(f"native confirm reread {exc_kind}")
                return orig_get_auth(self, authorization_id)

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(SpannerStore, "typed_record_zero_reap_settle", commit_then_uncertain)
                patch.setattr(SpannerStore, "get_gateway_authorization", fail_confirm_reread)
                _native_make_due(database, auth.id)
                cands = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
                [claimed] = outbox.claim_candidates(cands, lease_seconds=300)
                assert settle_outbox_worker._WORKSPACES.enter(claimed.workspace_id, 1)
                try:
                    _count, worker_outcome, _amt = settle_outbox_worker._apply_claimed(
                        outbox, claimed, (None, None), time.monotonic() + 60.0, None, 0.0, cfg.service_surface,
                    )
                finally:
                    settle_outbox_worker._WORKSPACES.leave(claimed.workspace_id)

            assert state == {"rec": 1, "reread": 1}
            assert worker_outcome == ApplyOutcome.PARK_TYPED_UNAVAILABLE
            assert alerts == []
            parked = outbox.get(auth.id, "settle")
            assert parked is not None and parked.status == "pending" and parked.attempts == 7
            expected_gid = generation_id_for_authorization(auth.id)
            bench_id = _benchmark_id(store, auth, _sample_generation(auth))
            assert _table_counts(database, expected_gid, bench_id) == (1, 1, 1)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize("failure_mode", ["unknown", "cancelled", "missing_benchmark_capability"])
def test_native_zero_reap_persistent_typed_parking_writes_plain_note_without_per_row_alert_and_recovers(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    failure_mode: str,
) -> None:
    """Native check: persistent typed parking on an old row keeps the plain
    park note with no per-row marker or alert, leaves attempts unchanged, and
    recovers 1/1/1."""
    from google.api_core.exceptions import Cancelled, Unknown

    from tests.test_async_settle_ticket import settings as async_settings
    from trusted_router.services import settle_outbox_worker
    from trusted_router.services.settle_outbox_apply import ApplyOutcome

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = async_settings(
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=True,
            settle_outbox_worker_concurrency=1,
            settle_outbox_claim_batch=1,
            service_surface="combined",
            async_settle_handoff_mode="outbox",
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"sp-{failure_mode[:3]}-{uuid4().hex[:5]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox, _row = _native_seed_async_row(database, store, cfg, auth)
            aged_created = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=360)
            database.run_in_transaction(
                lambda tx: tx.execute_update(
                    "UPDATE tr_settle_outbox SET attempts=7, created_at=@created "
                    "WHERE authorization_id=@aid AND intent_kind='settle'",
                    params={"created": aged_created, "aid": auth.id},
                    param_types={"created": pt.TIMESTAMP, "aid": pt.STRING},
                )
            )
            _mark_zero_reap(database, auth, rid, mark=True)
            alerts: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
            monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))
            orig_get_auth = SpannerStore.get_gateway_authorization
            orig_bench = store.generation_store._analytics_outbox
            fault_active = {"on": True}

            def fault_auth_read(self: Any, authorization_id: str) -> Any:
                if authorization_id == auth.id and fault_active["on"]:
                    if failure_mode == "unknown":
                        raise Unknown("native persistent unknown")
                    if failure_mode == "cancelled":
                        raise Cancelled("native persistent cancelled")
                return orig_get_auth(self, authorization_id)

            def run_one_claim() -> str:
                _native_make_due(database, auth.id)
                cands = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
                [claimed] = outbox.claim_candidates(cands, lease_seconds=300)
                assert settle_outbox_worker._WORKSPACES.enter(claimed.workspace_id, 1)
                try:
                    _count, worker_outcome, _amt = settle_outbox_worker._apply_claimed(
                        outbox, claimed, (None, None), time.monotonic() + 60.0, None, 0.0, cfg.service_surface,
                    )
                finally:
                    settle_outbox_worker._WORKSPACES.leave(claimed.workspace_id)
                return worker_outcome

            with pytest.MonkeyPatch.context() as patch:
                if failure_mode in {"unknown", "cancelled"}:
                    patch.setattr(SpannerStore, "get_gateway_authorization", fault_auth_read)
                else:
                    store.generation_store._analytics_outbox = None
                for _ in range(4):
                    assert run_one_claim() == ApplyOutcome.PARK_TYPED_UNAVAILABLE
                fault_active["on"] = False
                store.generation_store._analytics_outbox = orig_bench

            assert alerts == []
            parked = outbox.get(auth.id, "settle")
            assert parked is not None and parked.status == "pending" and parked.attempts == 7
            assert parked.last_error == "typed store unavailable"
            expected_gid = generation_id_for_authorization(auth.id)
            bench_id = _benchmark_id(store, auth, _sample_generation(auth))
            assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)

            assert run_one_claim() == ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE
            assert alerts == []
            _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=True)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


def _seed_ordinary_typed_row(
    database: Any,
    *,
    suffix: str,
    settled_reservation: bool = False,
) -> tuple[GatewayAuthorization, str]:
    aid = "gwa-ord-" + suffix
    rid = "res-ord-" + suffix
    ws = "ws-ord-" + suffix
    kh = "kh-ord-" + suffix
    auth = GatewayAuthorization(
        id=aid,
        workspace_id=ws,
        key_hash=kh,
        model_id="anthropic/claude-haiku-4.5",
        provider="anthropic",
        usage_type=UsageType.CREDITS,
        estimated_microdollars=500,
        credit_reservation_id=rid,
        region="us-central1",
        endpoint_id="anthropic/claude-haiku-4.5@anthropic/prepaid",
        candidate_endpoint_ids=["anthropic/claude-haiku-4.5@anthropic/prepaid"],
        fastpath_envelope=None,
        created_at=FIXED_NOW.isoformat().replace("+00:00", "Z"),
    )

    def txn(tx: Any) -> None:
        sql, params, types = gateway_authorization_insert_statement(pt, auth, created_at=FIXED_NOW)
        tx.execute_update(sql, params=params, param_types=types)
        rsql, rparams, rtypes = reservation_insert_statement(
            pt,
            reservation_id=rid,
            workspace_id=ws,
            key_hash=kh,
            ws_shard=0,
            credit_shard=0,
            key_shard=0,
            credit_reserved_micro=500,
            key_reserved_micro=500,
            hold_usage_type="Credits",
            authorization_id=aid,
            idempotency_scope=f"{ws}#{kh}#{suffix}",
            idempotency_fingerprint="fp-" + suffix,
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        tx.execute_update(rsql, params=rparams, param_types=rtypes)
        tx.execute_update(
            "INSERT INTO tr_credit_balance (workspace_id, shard, total_credits, total_usage, reserved) "
            "VALUES (@ws, 0, 1000000, 0, 500)",
            params={"ws": ws},
            param_types={"ws": pt.STRING},
        )
        tx.execute_update(
            "INSERT INTO tr_key_limit (key_hash, shard, usage, byok_usage, reserved) "
            "VALUES (@kh, 0, 0, 0, 500)",
            params={"kh": kh},
            param_types={"kh": pt.STRING},
        )
        if settled_reservation:
            tx.execute_update(
                "UPDATE tr_reservation SET settled=true, actual_micro=306, settled_usage_type='Credits' "
                "WHERE reservation_id=@rid",
                params={"rid": rid},
                param_types={"rid": pt.STRING},
            )

    database.run_in_transaction(txn)
    return auth, rid


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize("exc_kind", ["unknown", "cancelled"])
@pytest.mark.parametrize(
    "boundary",
    [
        "typed_finalize",
        "typed_reservation_lookup",
        "typed_outbox_lookup",
        "leased_finalize",
        "leased_race_reconcile",
    ],
)
def test_native_ordinary_typed_and_leased_boundaries_park_on_uncertain_sdk_errors(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    exc_kind: str,
    boundary: str,
) -> None:
    """SDK Unknown and Cancelled at ordinary typed and leased store boundaries
    return PARK_TYPED_UNAVAILABLE and keep a 7-attempt row pending through real
    worker resolution with no alert."""
    from google.api_core.exceptions import Cancelled, Unknown

    from tests.test_async_settle_ticket import settings as async_settings
    from trusted_router.services import settle_outbox_worker
    from trusted_router.services.settle_outbox_apply import ApplyOutcome, apply_frozen_settle

    exc_cls = Unknown if exc_kind == "unknown" else Cancelled
    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = async_settings(
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=True,
            settle_outbox_worker_concurrency=1,
            settle_outbox_claim_batch=1,
            service_surface="combined",
            async_settle_handoff_mode="outbox",
        )
        store.trust_settings = cfg
        configure_store(store)
        suffix = f"ob-{boundary[:3]}-{exc_kind[:2]}-{uuid4().hex[:4]}"
        if boundary.startswith("typed_"):
            auth, rid = _seed_ordinary_typed_row(database, suffix=suffix)
        else:
            auth, rid = _seed_leased_row(
                database,
                suffix=suffix,
                expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
            )
        try:
            monkeypatch.setattr(gateway, "_fastpath_client", _front_door_client(306))
            outbox, _row = _native_seed_async_row(database, store, cfg, auth)
            if boundary in {"typed_reservation_lookup", "typed_outbox_lookup"}:
                database.run_in_transaction(
                    lambda tx: tx.execute_update(
                        "UPDATE tr_reservation SET settled=true, actual_micro=306, settled_usage_type='Credits' "
                        "WHERE reservation_id=@rid",
                        params={"rid": rid},
                        param_types={"rid": pt.STRING},
                    )
                )
            database.run_in_transaction(
                lambda tx: tx.execute_update(
                    "UPDATE tr_settle_outbox SET attempts=7 "
                    "WHERE authorization_id=@aid AND intent_kind='settle'",
                    params={"aid": auth.id},
                    param_types={"aid": pt.STRING},
                )
            )
            _native_make_due(database, auth.id)
            cands = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
            [claimed] = outbox.claim_candidates(cands, lease_seconds=300)
            alerts: list[Any] = []
            monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))

            orig_get_auth = SpannerStore.get_gateway_authorization
            orig_get_outbox = SpannerSettleOutbox.get
            reread_calls = {"n": 0}

            def fail_on_race_reread(self: Any, authorization_id: str) -> Any:
                if authorization_id == auth.id:
                    reread_calls["n"] += 1
                    if reread_calls["n"] >= 2:
                        raise exc_cls(f"native {exc_kind} on leased race reconcile")
                return orig_get_auth(self, authorization_id)

            def fail_async_outbox_lookup(self: SpannerSettleOutbox, authorization_id: str, intent_kind: str) -> Any:
                if authorization_id == auth.id and intent_kind == "settle":
                    raise exc_cls(f"native {exc_kind} on typed outbox lookup")
                return orig_get_outbox(self, authorization_id, intent_kind)

            with pytest.MonkeyPatch.context() as patch:
                if boundary == "typed_finalize":
                    patch.setattr(
                        SpannerStore,
                        "typed_finalize_gateway",
                        lambda _self, *a, **kw: (_ for _ in ()).throw(exc_cls(f"native {exc_kind} on typed finalize")),
                    )
                elif boundary == "typed_reservation_lookup":
                    patch.setattr(
                        SpannerStore,
                        "read_typed_reservation",
                        lambda _self, _rid: (_ for _ in ()).throw(exc_cls(f"native {exc_kind} on reservation lookup")),
                    )
                elif boundary == "typed_outbox_lookup":
                    patch.setattr(SpannerSettleOutbox, "get", fail_async_outbox_lookup)
                elif boundary == "leased_finalize":
                    patch.setattr(
                        SpannerStore,
                        "typed_finalize_leased_result",
                        lambda _self, *a, **kw: (_ for _ in ()).throw(exc_cls(f"native {exc_kind} on leased finalize")),
                    )
                else:
                    patch.setattr(
                        SpannerStore,
                        "typed_finalize_leased_result",
                        lambda _self, *a, **kw: None,
                    )
                    patch.setattr(SpannerStore, "get_gateway_authorization", fail_on_race_reread)

                assert apply_frozen_settle(claimed) == ApplyOutcome.PARK_TYPED_UNAVAILABLE
                reread_calls["n"] = 0
                assert settle_outbox_worker._WORKSPACES.enter(claimed.workspace_id, 1)
                try:
                    _count, worker_outcome, _amt = settle_outbox_worker._apply_claimed(
                        outbox, claimed, (None, None), time.monotonic() + 60.0, None, 0.0, cfg.service_surface,
                    )
                finally:
                    settle_outbox_worker._WORKSPACES.leave(claimed.workspace_id)

            assert worker_outcome == ApplyOutcome.PARK_TYPED_UNAVAILABLE
            assert alerts == []
            parked = outbox.get(auth.id, "settle")
            assert parked is not None and parked.status == "pending" and parked.attempts == 7 and parked.lease_owner is None
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize("exc_kind", ["unknown", "cancelled"])
def test_native_legacy_apply_maps_uncertain_sdk_errors_to_error(
    native_emulator_resources: tuple[Any, str],
    backend: str,
    exc_kind: str,
) -> None:
    """Legacy outbox rows return ApplyOutcome.ERROR directly on SDK Unknown and
    Cancelled rather than letting raw SDK errors escape apply."""
    from google.api_core.exceptions import Cancelled, Unknown

    from trusted_router.services.settle_outbox_apply import ApplyOutcome, apply_frozen_settle

    exc_cls = Unknown if exc_kind == "unknown" else Cancelled
    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"leg-{exc_kind[:3]}-{uuid4().hex[:5]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            legacy_row = dataclasses.replace(_native_older_row(auth, rid, 40, 306), settle_origin="legacy")
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(
                    SpannerStore,
                    "finalize_gateway_authorization",
                    lambda _self, *a, **kw: (_ for _ in ()).throw(exc_cls(f"native legacy {exc_kind}")),
                )
                assert apply_frozen_settle(legacy_row) == ApplyOutcome.ERROR
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_priced_delivery_on_enq_leased_uses_positive_winner_cost_for_refill(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    """Zero-priced delivery encountering an already claimed 306-microdollar
    settle on ENQ_LEASED records one refill note using the winner's 306 cost."""
    from trusted_router.services import refill_followups
    from trusted_router.services.settle_outbox_apply import ApplyOutcome
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED, ENQ_LEASED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"refz-{uuid4().hex[:6]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            monkeypatch.setattr(gateway, "_fastpath_client", _front_door_client(306))
            outbox = SpannerSettleOutbox(database, pt)
            assert outbox.enqueue(_native_older_row(auth, rid, 40, 306), initial_delay_seconds=0) == ENQ_INSERTED
            _native_make_due(database, auth.id)
            cands = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
            [claimed] = outbox.claim_candidates(cands, lease_seconds=300)

            owner_follow_ups = refill_followups.RefillFollowUps()
            owner_follow_ups.enable()
            monkeypatch.setattr(refill_followups, "FOLLOW_UPS", owner_follow_ups)

            zero_body = _native_older_body(auth, 0).model_copy(
                update={
                    "actual_input_tokens": 0,
                    "actual_output_tokens": 0,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                    "reasoning_tokens": 0,
                }
            )
            orig_enqueue = SpannerSettleOutbox.enqueue
            seen_enq: list[str] = []
            seen_candidate_cost: list[int] = []

            def settle_after_enq_leased(self: SpannerSettleOutbox, row: SettleOutboxRow, *args: Any, **kwargs: Any) -> str:
                res = orig_enqueue(self, row, *args, **kwargs)
                if row.authorization_id == auth.id:
                    seen_enq.append(res)
                    seen_candidate_cost.append(int(row.actual_cost_micro))
                    worker_follow_ups = refill_followups.RefillFollowUps()
                    with pytest.MonkeyPatch.context() as inner:
                        inner.setattr(refill_followups, "FOLLOW_UPS", worker_follow_ups)
                        outcome = settle_outbox_drain.apply_frozen_settle(claimed)
                        assert outcome == ApplyOutcome.SETTLED_NOW
                        settle_outbox_drain._resolve_row(outbox, claimed, outcome, error_note=None)
                    assert worker_follow_ups.pending() == 0
                return res

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(SpannerSettleOutbox, "enqueue", settle_after_enq_leased)
                data = gateway._settle_gateway_authorization(zero_body, success=True, settings=cfg)["data"]

            assert seen_enq == [ENQ_LEASED]
            assert seen_candidate_cost == [0]
            assert data["already_settled"] is True
            assert data["disposition"] == "already_finalized"
            assert data["cost_microdollars"] == 306
            assert list(owner_follow_ups._work[auth.workspace_id].unbooked) == [auth.id]
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_worker_completes_before_enqueue_terminal_preserves_refill(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    """When a paymentless worker completes an ordinary positive-cost settle
    before the gateway's enqueue executes (so enqueue returns
    ENQ_EXISTS_TERMINAL), the gateway still records the refill note."""
    from trusted_router.services import refill_followups
    from trusted_router.services.settle_outbox_apply import ApplyOutcome
    from trusted_router.storage_gcp_settle_outbox import ENQ_EXISTS_TERMINAL, ENQ_INSERTED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"reft-{uuid4().hex[:6]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            monkeypatch.setattr(gateway, "_fastpath_client", _front_door_client(306))
            outbox = SpannerSettleOutbox(database, pt)
            assert outbox.enqueue(_native_older_row(auth, rid, 40, 306), initial_delay_seconds=0) == ENQ_INSERTED
            _native_make_due(database, auth.id)
            cands = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
            [claimed] = outbox.claim_candidates(cands, lease_seconds=300)

            owner_follow_ups = refill_followups.RefillFollowUps()
            owner_follow_ups.enable()
            monkeypatch.setattr(refill_followups, "FOLLOW_UPS", owner_follow_ups)

            orig_enqueue = SpannerSettleOutbox.enqueue
            seen_enq: list[str] = []

            def complete_before_enqueue(self: SpannerSettleOutbox, row: SettleOutboxRow, *args: Any, **kwargs: Any) -> str:
                if row.authorization_id == auth.id:
                    worker_follow_ups = refill_followups.RefillFollowUps()
                    with pytest.MonkeyPatch.context() as inner:
                        inner.setattr(refill_followups, "FOLLOW_UPS", worker_follow_ups)
                        outcome = settle_outbox_drain.apply_frozen_settle(claimed)
                        assert outcome == ApplyOutcome.SETTLED_NOW
                        settle_outbox_drain._resolve_row(outbox, claimed, outcome, error_note=None)
                    assert worker_follow_ups.pending() == 0
                res = orig_enqueue(self, row, *args, **kwargs)
                if row.authorization_id == auth.id:
                    seen_enq.append(res)
                return res

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(SpannerSettleOutbox, "enqueue", complete_before_enqueue)
                data = gateway._settle_gateway_authorization(
                    _native_older_body(auth, 40), success=True, settings=cfg,
                )["data"]

            assert seen_enq == [ENQ_EXISTS_TERMINAL]
            assert data["already_settled"] is True
            assert data["disposition"] == "already_finalized"
            assert data["cost_microdollars"] == 306
            assert list(owner_follow_ups._work[auth.workspace_id].unbooked) == [auth.id]
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize("missing_capability", ["generation_records", "activity_outbox"])
def test_native_zero_reap_invalid_mark_intent_raises_value_error_before_capability_check(
    native_emulator_resources: tuple[Any, str],
    backend: str,
    missing_capability: str,
) -> None:
    """Invalid mark_intent raises ValueError unconditionally even on an
    incapable store before any StoreUnavailable capability check."""
    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = missing_capability != "generation_records"
        if missing_capability == "activity_outbox":
            store._operational_analytics_outbox = None
        configure_store(store)
        auth, _rid = _seed_leased_row(
            database,
            suffix=f"miv-{missing_capability[:3]}-{uuid4().hex[:5]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            with pytest.raises(ValueError, match="settle"):
                store.typed_record_zero_reap_settle(
                    auth.id,
                    generation=_sample_generation(auth),
                    mark_intent="refund",
                    now=FIXED_NOW,
                )
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize("field_name", FROZEN_INTENT_INPUT_FIELDS)
def test_native_zero_reap_cost_only_correction_releases_instead_of_dead_before_failure_resolution(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    field_name: str,
) -> None:
    """Native check: when a corrected delivery refreshes exactly one field of
    frozen_intent_inputs before a 7-attempt failure resolution, the claimed row
    is released at 7 attempts with no alert rather than marked dead at 8."""
    from dataclasses import fields as dataclass_fields
    from dataclasses import replace

    from trusted_router.services.settle_outbox_apply import ApplyOutcome, apply_frozen_settle
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED, ENQ_REFRESHED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"f{field_name[-4:].replace('_', '')}-{uuid4().hex[:6]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox = SpannerSettleOutbox(database, pt)
            valid_row = _native_older_row(auth, rid, 40, 306)
            initial_overrides: dict[str, Any] = {
                "settle_origin": "legacy",
                "reservation_id": None,
                "actual_cost_micro": 142,
                "selected_endpoint_id": None,
                "model_id": None,
                "selected_usage_type": "BYOK",
                "settle_body": _native_older_body(auth, 20).model_dump_json(exclude_none=True),
            }
            assert tuple(initial_overrides) == FROZEN_INTENT_INPUT_FIELDS
            initial_row = replace(valid_row, **{field_name: initial_overrides[field_name]})
            differing = [
                f.name
                for f in dataclass_fields(SettleOutboxRow)
                if getattr(initial_row, f.name) != getattr(valid_row, f.name)
            ]
            assert differing == [field_name]
            assert outbox.enqueue(initial_row, initial_delay_seconds=0) == ENQ_INSERTED
            database.run_in_transaction(
                lambda tx: tx.execute_update(
                    "UPDATE tr_settle_outbox SET attempts=7, last_error=@err, "
                    "next_attempt_at=@due WHERE authorization_id=@aid AND intent_kind='settle'",
                    params={"err": "prior error", "due": dt.datetime(2020, 1, 1, tzinfo=dt.UTC), "aid": auth.id},
                    param_types={"err": pt.STRING, "due": pt.TIMESTAMP, "aid": pt.STRING},
                )
            )
            cands = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
            [claimed] = outbox.claim_candidates(cands, lease_seconds=60)
            assert getattr(claimed, field_name) == initial_overrides[field_name]
            _mark_zero_reap(database, auth, rid, mark=True)
            alerts: list[Any] = []
            monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(
                    SpannerStore,
                    "get_gateway_authorization",
                    lambda _self, _aid: (_ for _ in ()).throw(RuntimeError(f"read failure before {field_name} correction")),
                )
                try:
                    apply_frozen_settle(claimed)
                    raise AssertionError("expected RuntimeError")
                except RuntimeError as exc:
                    apply_error = exc
                    error_note = f"{type(exc).__name__}: {exc}"

            database.run_in_transaction(
                lambda tx: tx.execute_update(
                    "UPDATE tr_settle_outbox SET leased_until=@exp "
                    "WHERE authorization_id=@aid AND intent_kind='settle'",
                    params={"exp": dt.datetime(2020, 1, 1, tzinfo=dt.UTC), "aid": auth.id},
                    param_types={"exp": pt.TIMESTAMP, "aid": pt.STRING},
                )
            )
            assert outbox.enqueue(valid_row, initial_delay_seconds=0) == ENQ_REFRESHED

            settle_outbox_drain._resolve_row(
                outbox, claimed, ApplyOutcome.ERROR, error_note=error_note, apply_error=apply_error,
            )

            assert alerts == []
            released = outbox.get(auth.id, "settle")
            assert released is not None
            assert released.status == "pending"
            assert released.attempts == 7
            assert getattr(released, field_name) == getattr(valid_row, field_name)
            assert released.last_error == "prior error"
            assert released.lease_owner is None
            expected_gid = generation_id_for_authorization(auth.id)
            bench_id = _benchmark_id(store, auth, _sample_generation(auth))
            assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)

            drained = settle_outbox_drain.drain_settle_outbox(10, settings=cfg)
            assert drained["outcomes"].get(ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE, 0) >= 1
            _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=True)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_priced_delivery_reaching_enqueue_terminal_preserves_winner_refill(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    """Native check: when a zero-priced delivery reaches ENQ_EXISTS_TERMINAL
    after a paymentless worker booked 306, the gateway records a refill note
    at the winner's 306 cost."""
    from trusted_router.services import refill_followups
    from trusted_router.services.settle_outbox_apply import ApplyOutcome
    from trusted_router.storage_gcp_settle_outbox import ENQ_EXISTS_TERMINAL, ENQ_INSERTED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"zreft-{uuid4().hex[:6]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            monkeypatch.setattr(gateway, "_fastpath_client", _front_door_client(306))
            outbox = SpannerSettleOutbox(database, pt)
            assert outbox.enqueue(_native_older_row(auth, rid, 40, 306), initial_delay_seconds=0) == ENQ_INSERTED
            _native_make_due(database, auth.id)
            cands = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
            [claimed] = outbox.claim_candidates(cands, lease_seconds=300)

            owner_follow_ups = refill_followups.RefillFollowUps()
            owner_follow_ups.enable()
            monkeypatch.setattr(refill_followups, "FOLLOW_UPS", owner_follow_ups)

            zero_body = _native_older_body(auth, 0).model_copy(
                update={
                    "actual_input_tokens": 0,
                    "actual_output_tokens": 0,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                    "reasoning_tokens": 0,
                }
            )
            orig_enqueue = SpannerSettleOutbox.enqueue
            orig_note_refill = gateway._note_leased_refill
            seen_enq: list[str] = []
            seen_candidate_cost: list[int] = []
            seen_refill_charges: list[int] = []

            def complete_before_enqueue(self: SpannerSettleOutbox, row: SettleOutboxRow, *args: Any, **kwargs: Any) -> str:
                if row.authorization_id == auth.id:
                    seen_candidate_cost.append(int(row.actual_cost_micro))
                    worker_follow_ups = refill_followups.RefillFollowUps()
                    with pytest.MonkeyPatch.context() as inner:
                        inner.setattr(refill_followups, "FOLLOW_UPS", worker_follow_ups)
                        outcome = settle_outbox_drain.apply_frozen_settle(claimed)
                        assert outcome == ApplyOutcome.SETTLED_NOW
                        settle_outbox_drain._resolve_row(outbox, claimed, outcome, error_note=None)
                    assert worker_follow_ups.pending() == 0
                res = orig_enqueue(self, row, *args, **kwargs)
                if row.authorization_id == auth.id:
                    seen_enq.append(res)
                return res

            def spy_note_refill(authorization: Any, charge: int, **kwargs: Any) -> None:
                if authorization.id == auth.id:
                    seen_refill_charges.append(int(charge))
                orig_note_refill(authorization, charge, **kwargs)

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(SpannerSettleOutbox, "enqueue", complete_before_enqueue)
                patch.setattr(gateway, "_note_leased_refill", spy_note_refill)
                data = gateway._settle_gateway_authorization(zero_body, success=True, settings=cfg)["data"]

            assert seen_enq == [ENQ_EXISTS_TERMINAL]
            assert seen_candidate_cost == [0]
            assert seen_refill_charges == [306]
            assert data["already_settled"] is True
            assert data["disposition"] == "already_finalized"
            assert data["cost_microdollars"] == 306
            assert list(owner_follow_ups._work[auth.workspace_id].unbooked) == [auth.id]
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_native_zero_reap_replacement_owner_preserves_live_lease_and_attempts_on_stale_error(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    """Native check: A claims at 7 attempts, A's lease expires, B reclaims with
    unchanged inputs, A resolves an error: row stays pending at 7 attempts and
    B keeps its live lease."""
    from trusted_router.services.settle_outbox_apply import ApplyOutcome, apply_frozen_settle
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"relown-{uuid4().hex[:6]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox = SpannerSettleOutbox(database, pt)
            assert outbox.enqueue(_native_older_row(auth, rid, 40, 306), initial_delay_seconds=0) == ENQ_INSERTED
            database.run_in_transaction(
                lambda tx: tx.execute_update(
                    "UPDATE tr_settle_outbox SET attempts=7, last_error=@err, "
                    "next_attempt_at=@due WHERE authorization_id=@aid AND intent_kind='settle'",
                    params={"err": "prior error", "due": dt.datetime(2020, 1, 1, tzinfo=dt.UTC), "aid": auth.id},
                    param_types={"err": pt.STRING, "due": pt.TIMESTAMP, "aid": pt.STRING},
                )
            )
            cands_a = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
            [claimed_a] = outbox.claim_candidates(cands_a, lease_seconds=60)
            assert claimed_a.lease_owner is not None
            _mark_zero_reap(database, auth, rid, mark=True)
            alerts: list[Any] = []
            monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(
                    SpannerStore,
                    "get_gateway_authorization",
                    lambda _self, _aid: (_ for _ in ()).throw(RuntimeError("read failure before reclaim")),
                )
                try:
                    apply_frozen_settle(claimed_a)
                    raise AssertionError("expected RuntimeError")
                except RuntimeError as exc:
                    apply_error = exc
                    error_note = f"{type(exc).__name__}: {exc}"

            database.run_in_transaction(
                lambda tx: tx.execute_update(
                    "UPDATE tr_settle_outbox SET leased_until=@exp "
                    "WHERE authorization_id=@aid AND intent_kind='settle'",
                    params={"exp": dt.datetime(2020, 1, 1, tzinfo=dt.UTC), "aid": auth.id},
                    param_types={"exp": pt.TIMESTAMP, "aid": pt.STRING},
                )
            )
            cands_b = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
            [claimed_b] = outbox.claim_candidates(cands_b, lease_seconds=300)
            assert claimed_b.lease_owner is not None
            assert claimed_b.lease_owner != claimed_a.lease_owner

            settle_outbox_drain._resolve_row(
                outbox, claimed_a, ApplyOutcome.ERROR, error_note=error_note, apply_error=apply_error,
            )

            assert alerts == []
            live = outbox.get(auth.id, "settle")
            assert live is not None
            assert live.status == "pending"
            assert live.attempts == 7
            assert live.last_error == "prior error"
            assert live.lease_owner == claimed_b.lease_owner
            assert live.leased_until == claimed_b.leased_until
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize(("field_name", "bad_value"), FROZEN_INTENT_INVALID_INPUTS)
def test_native_zero_reap_usage_only_correction_releases_instead_of_dead_after_invalid_validation(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    field_name: str,
    bad_value: Any,
) -> None:
    """Native check: correcting only a single invalid frozen field after failed
    validation keeps the 7-attempt row pending instead of dead."""
    from dataclasses import replace

    from trusted_router.services.settle_outbox_apply import ApplyOutcome, apply_frozen_settle
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED, ENQ_REFRESHED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = Settings(
            environment="test",
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"iv{field_name[-3:]}-{uuid4().hex[:6]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox = SpannerSettleOutbox(database, pt)
            valid_row = _native_older_row(auth, rid, 40, 306)
            invalid_row = replace(valid_row, **{field_name: bad_value})
            assert outbox.enqueue(invalid_row, initial_delay_seconds=0) == ENQ_INSERTED
            database.run_in_transaction(
                lambda tx: tx.execute_update(
                    "UPDATE tr_settle_outbox SET attempts=7, last_error=@err, "
                    "next_attempt_at=@due WHERE authorization_id=@aid AND intent_kind='settle'",
                    params={"err": "prior error", "due": dt.datetime(2020, 1, 1, tzinfo=dt.UTC), "aid": auth.id},
                    param_types={"err": pt.STRING, "due": pt.TIMESTAMP, "aid": pt.STRING},
                )
            )
            cands = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
            [claimed] = outbox.claim_candidates(cands, lease_seconds=60)
            assert getattr(claimed, field_name) == bad_value
            _mark_zero_reap(database, auth, rid, mark=True)
            alerts: list[Any] = []
            monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))

            outcome = apply_frozen_settle(claimed)
            assert outcome == ApplyOutcome.INVALID_ROW

            database.run_in_transaction(
                lambda tx: tx.execute_update(
                    "UPDATE tr_settle_outbox SET leased_until=@exp "
                    "WHERE authorization_id=@aid AND intent_kind='settle'",
                    params={"exp": dt.datetime(2020, 1, 1, tzinfo=dt.UTC), "aid": auth.id},
                    param_types={"exp": pt.TIMESTAMP, "aid": pt.STRING},
                )
            )
            assert outbox.enqueue(valid_row, initial_delay_seconds=0) == ENQ_REFRESHED

            settle_outbox_drain._resolve_row(outbox, claimed, outcome, error_note=None)

            assert alerts == []
            released = outbox.get(auth.id, "settle")
            assert released is not None
            assert released.status == "pending"
            assert released.attempts == 7
            assert getattr(released, field_name) == getattr(valid_row, field_name)
            assert released.last_error == "prior error"
            assert released.lease_owner is None
            expected_gid = generation_id_for_authorization(auth.id)
            bench_id = _benchmark_id(store, auth, _sample_generation(auth))
            assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)

            drained = settle_outbox_drain.drain_settle_outbox(10, settings=cfg)
            assert drained["outcomes"].get(ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE, 0) >= 1
            _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=True)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize("path", ["legacy_drain", "fast_worker", "async_sync"])
@pytest.mark.parametrize("answer", ["recorded", "timeout"])
@pytest.mark.parametrize("mode", ["race_unrecorded", "race_already_recorded", "control_before_apply"])
def test_native_aged_leased_settle_eighth_attempt_zero_reap_race(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    path: str,
    answer: str,
    mode: str,
) -> None:
    """Native check (round 15 must-fix 1): an 11,000 s eighth-attempt leased
    settle reconciles and marks done when a competing zero-reap refund commits
    during a recorded or ReadTimeout front-door call, when a competing writer
    already recorded the generation, or when the mark is visible beforehand."""
    from tests.test_async_settle_ticket import settings as async_settings
    from trusted_router.services import settle_outbox_worker
    from trusted_router.services.settle_outbox_apply import ApplyOutcome
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = async_settings(
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
            async_settle_handoff_mode="outbox",
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"ag-{path[:2]}{answer[0]}{mode[5:8]}-{uuid4().hex[:6]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            if path == "legacy_drain":
                outbox = SpannerSettleOutbox(database, pt)
                assert outbox.enqueue(_native_older_row(auth, rid, 40, 306), initial_delay_seconds=0) == ENQ_INSERTED
                row = outbox.get(auth.id, "settle")
                assert row is not None
            else:
                outbox, row = _native_seed_async_row(database, store, cfg, auth)
            aged_created = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=11_000)
            database.run_in_transaction(
                lambda tx: tx.execute_update(
                    "UPDATE tr_settle_outbox SET attempts=7, created_at=@created, "
                    "next_attempt_at=@due WHERE authorization_id=@aid AND intent_kind='settle'",
                    params={
                        "created": aged_created,
                        "due": dt.datetime(2020, 1, 1, tzinfo=dt.UTC),
                        "aid": auth.id,
                    },
                    param_types={"created": pt.TIMESTAMP, "due": pt.TIMESTAMP, "aid": pt.STRING},
                )
            )
            alerts: list[Any] = []
            monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))
            seen: list[str] = []
            fired = {"done": False}

            def commit_mark(*, with_generation: bool) -> None:
                _mark_zero_reap(database, auth, rid, mark=True)
                if with_generation:
                    recorded = store.typed_record_zero_reap_settle(
                        auth.id,
                        generation=_sample_generation(auth),
                        mark_intent=None,
                        intent_payload_hash=row.payload_hash if row.async_version == 1 else None,
                        expected_lease_owner=None,
                        now=FIXED_NOW,
                    )
                    assert recorded is not None

            def handle_request(request: httpx.Request) -> httpx.Response:
                seen.append(request.url.path)
                if mode != "control_before_apply" and not fired["done"]:
                    fired["done"] = True
                    commit_mark(with_generation=(mode == "race_already_recorded"))
                if answer == "recorded":
                    return httpx.Response(200, json={"Status": "recorded"})
                raise httpx.ReadTimeout("slow", request=request)

            client = fd.FrontDoorClient(
                lambda _budget: ("10.0.0.1:8080",),
                timeout_seconds=60.0,
                clock=lambda: 0.0,
                transport=httpx.MockTransport(handle_request),
            )
            monkeypatch.setattr(gateway, "_fastpath_client", client)
            if mode == "control_before_apply":
                commit_mark(with_generation=False)

            if path == "legacy_drain":
                drained = settle_outbox_drain.drain_settle_outbox(10, settings=cfg)
                assert drained["outcomes"].get(ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE, 0) >= 1
            elif path == "fast_worker":
                cands = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
                [claimed] = outbox.claim_candidates(cands, lease_seconds=300)
                assert settle_outbox_worker._WORKSPACES.enter(claimed.workspace_id, 1)
                try:
                    _count, worker_outcome, _amt = settle_outbox_worker._apply_claimed(
                        outbox, claimed, (None, None), time.monotonic() + 60.0, None, 0.0, cfg.service_surface,
                    )
                finally:
                    settle_outbox_worker._WORKSPACES.leave(claimed.workspace_id)
                assert worker_outcome == ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE
            else:
                resp = async_settle_handler.finish(row, outbox, surface=cfg.service_surface)
                assert resp.status_code == 200
                view = json.loads(resp.body)["data"]["trusted_router_settlement"]
                assert view["settlement_status"] == "refunded" and view["cost_microdollars"] == 0

            assert alerts == []
            assert seen == ([] if mode == "control_before_apply" else ["/v1/settle"])
            _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=True)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize("state", ["marked_unrecorded", "marked_recorded", "open"])
def test_native_aged_leased_mark_guard_zero_reap_fence(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    state: str,
) -> None:
    """Native check (round 15 must-fix 1): _resolve_row with
    LeasedUndecidedExpiredOutcome checks tr_gateway_authorization inside mark()'s
    transaction, releasing an unrecorded zero-reap settle to pending, marking an
    already-recorded one done, and keeping an open row pending without spending
    an attempt while alerting once."""
    from tests.test_async_settle_ticket import settings as async_settings
    from trusted_router.services.settle_outbox_apply import (
        ApplyOutcome,
        LeasedUndecidedExpiredOutcome,
    )
    from trusted_router.storage_gcp_settle_outbox import ENQ_INSERTED

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = async_settings(
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
            async_settle_handoff_mode="outbox",
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"mg-{state[:4]}{state[-3:]}-{uuid4().hex[:6]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox = SpannerSettleOutbox(database, pt)
            assert outbox.enqueue(_native_older_row(auth, rid, 40, 306), initial_delay_seconds=0) == ENQ_INSERTED
            aged_created = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=11_000)
            database.run_in_transaction(
                lambda tx: tx.execute_update(
                    "UPDATE tr_settle_outbox SET attempts=7, created_at=@created, "
                    "next_attempt_at=@due WHERE authorization_id=@aid AND intent_kind='settle'",
                    params={
                        "created": aged_created,
                        "due": dt.datetime(2020, 1, 1, tzinfo=dt.UTC),
                        "aid": auth.id,
                    },
                    param_types={"created": pt.TIMESTAMP, "due": pt.TIMESTAMP, "aid": pt.STRING},
                )
            )
            cands = [r for r in outbox.due(limit=100) if r.authorization_id == auth.id]
            [claimed] = outbox.claim_candidates(cands, lease_seconds=300)
            if state != "open":
                _mark_zero_reap(database, auth, rid, mark=True)
                if state == "marked_recorded":
                    recorded = store.typed_record_zero_reap_settle(
                        auth.id,
                        generation=_sample_generation(auth),
                        mark_intent=None,
                        now=FIXED_NOW,
                    )
                    assert recorded is not None
            alerts: list[Any] = []
            monkeypatch.setattr(settle_outbox_drain, "ops_alert", lambda *a, **kw: alerts.append((a, kw)))

            settle_outbox_drain._resolve_row(
                outbox,
                claimed,
                LeasedUndecidedExpiredOutcome(ApplyOutcome.ERROR),
                error_note=None,
            )

            live = outbox.get(auth.id, "settle")
            assert live is not None
            expected_gid = generation_id_for_authorization(auth.id)
            bench_id = _benchmark_id(store, auth, _sample_generation(auth))
            if state == "marked_unrecorded":
                assert alerts == []
                assert live.status == "pending"
                assert live.attempts == 7
                assert live.lease_owner is None
                assert live.last_error == "zero-reap reconciliation pending"
                assert live.settle_body is not None
                assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)
                drained = settle_outbox_drain.drain_settle_outbox(10, settings=cfg)
                assert drained["outcomes"].get(ApplyOutcome.ALREADY_SETTLED_WITH_CHARGE, 0) >= 1
                _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=True)
            elif state == "marked_recorded":
                assert alerts == []
                assert live.status == "done"
                assert live.settle_body is None
                _native_assert_recorded_tokens(database, store, auth, output_tokens=40, expect_done=True)
            else:
                assert len(alerts) == 1
                assert alerts[0][1]["fingerprint"] == ["settle-outbox", "undecided-lease"]
                assert alerts[0][0][0].startswith(
                    "ALERT settle outbox leased intent undecided for over three hours "
                )
                assert f"authorization_id={auth.id}" in alerts[0][0][0]
                assert "intent_kind=settle" in alerts[0][0][0]
                assert live.status == "pending"
                assert live.attempts == 7
                assert live.lease_owner is None
                assert live.last_error == "fast path undecided for over three hours"
                assert live.settle_body is not None
                assert live.updated_at is not None and live.next_attempt_at is not None
                updated_dt = dt.datetime.fromisoformat(live.updated_at.replace("Z", "+00:00"))
                next_dt = dt.datetime.fromisoformat(live.next_attempt_at.replace("Z", "+00:00"))
                assert (next_dt - updated_dt).total_seconds() == 300
                assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize("answer", ["recorded", "failed"])
def test_native_finish_failed_zero_reap_reconciliation_resolves_storage_park(
    native_emulator_resources: tuple[Any, str],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    answer: str,
) -> None:
    """Native check (round 15 should-fix 1): failed reconciliation after a
    competing zero-reap refund during a recorded or failed front-door call
    parks the durable intent as 'typed store unavailable' with a 60 s delay
    and keeps the 503 finish_unconfirmed response."""
    from fastapi import HTTPException
    from google.api_core.exceptions import DeadlineExceeded

    from tests.test_async_settle_ticket import settings as async_settings

    database, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        store._generation_records_enabled = True
        cfg = async_settings(
            service_surface="combined",
            settle_outbox_enabled=True,
            settle_outbox_fast_drain_enabled=False,
            async_settle_handoff_mode="outbox",
        )
        store.trust_settings = cfg
        configure_store(store)
        auth, rid = _seed_leased_row(
            database,
            suffix=f"fp-{answer[:3]}-{uuid4().hex[:6]}",
            expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        )
        try:
            outbox, row = _native_seed_async_row(database, store, cfg, auth)
            created_at = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=600)
            database.run_in_transaction(
                lambda tx: tx.execute_update(
                    "UPDATE tr_settle_outbox SET attempts=0, created_at=@created, "
                    "last_error=NULL, lease_owner=NULL, leased_until=NULL "
                    "WHERE authorization_id=@aid AND intent_kind='settle'",
                    params={"created": created_at, "aid": auth.id},
                    param_types={"created": pt.TIMESTAMP, "aid": pt.STRING},
                )
            )
            fired = {"done": False}

            def handle_request(request: httpx.Request) -> httpx.Response:
                if not fired["done"]:
                    fired["done"] = True
                    _mark_zero_reap(database, auth, rid, mark=True)
                return httpx.Response(200, json={"Status": "recorded" if answer == "recorded" else "failed"})

            client = fd.FrontDoorClient(
                lambda _budget: ("10.0.0.1:8080",),
                timeout_seconds=60.0,
                clock=lambda: 0.0,
                transport=httpx.MockTransport(handle_request),
            )
            monkeypatch.setattr(gateway, "_fastpath_client", client)
            before = dt.datetime.now(dt.UTC)
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(
                    SpannerStore,
                    "typed_record_zero_reap_settle",
                    lambda *_a, **_kw: (_ for _ in ()).throw(DeadlineExceeded("transient")),
                )
                with pytest.raises(HTTPException) as caught:
                    async_settle_handler.finish(row, outbox, surface=cfg.service_surface)
            after = dt.datetime.now(dt.UTC)

            assert caught.value.status_code == 503
            assert not isinstance(caught.value, async_settle_handler.SettleFrontDoorFailed)
            live = outbox.get(auth.id, "settle")
            assert live is not None
            assert live.status == "pending"
            assert live.attempts == 0
            assert live.lease_owner is None
            assert live.last_error == "typed store unavailable"
            assert live.next_attempt_at is not None
            due_dt = dt.datetime.fromisoformat(live.next_attempt_at.replace("Z", "+00:00"))
            assert before + dt.timedelta(seconds=55) <= due_dt <= after + dt.timedelta(seconds=65)
            expected_gid = generation_id_for_authorization(auth.id)
            bench_id = _benchmark_id(store, auth, _sample_generation(auth))
            assert _table_counts(database, expected_gid, bench_id) == (0, 0, 0)
        finally:
            _native_cleanup_outbox(database, auth.id)
            configure_store(InMemoryStore())
