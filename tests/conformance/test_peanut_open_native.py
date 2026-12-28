"""Native GoogleSQL coverage for a combined reserve, continuation and final charge."""

import pytest
from google.cloud.spanner_v1 import KeySet

from tests.conformance.spanner_emulator import emulator_store
from tests.test_peanut_open import fixture
from trusted_router.provider_contracts import LOCAL_GATEWAY_MODELS, PEANUT_ID, WALNUT_ID
from trusted_router.storage_gcp_counters import CREDIT_BALANCE_TABLE

pytestmark = pytest.mark.xdist_group("conformance-spanner-emulator")


@pytest.mark.parametrize("backend", ["spanner-emulator"])
@pytest.mark.parametrize("model", [PEANUT_ID, WALNUT_ID])
def test_peanut_single_hold_native(backend, native_emulator_resources, model, unique):
    endpoint = LOCAL_GATEWAY_MODELS[model][1]
    db, instance_id = native_emulator_resources
    with emulator_store(instance_id) as store:
        store.request_record_write_mode = "typed"
        _, _, body, call = fixture(model=model, native=(store, db), namespace=unique)
        reply, _ = call("authorize", body)
        assert reply["data"]["stage_d"]["eligible"], reply["data"]["stage_d"]["reason"]
        opening = reply["peanut_open_v1"]
        aid = opening["authorization_id"]
        stored = store.get_gateway_authorization(aid)
        assert stored.heartbeat_seq == 1 and stored.started_at is None
        replay, _ = call("authorize", body)
        assert replay["data"]["idempotent_replay"] and replay["data"]["authorization_id"] == aid
        assert "peanut_open_v1" not in replay
        second, _ = call("heartbeat", dict(
            authorization_id=aid, selected_endpoint_id=endpoint,
            started_at_ms=body["peanut_open_ms"], seq=2, stream=True, elapsed_ms=25,
            usage=dict(opening["usage"], output_tokens=100),
        ))
        assert second["accepted"] and second["seq"] == 2
        assert store.get_gateway_authorization(aid).started_at is not None
        call("settle", dict(authorization_id=aid, selected_endpoint=endpoint, streamed=True,
                            actual_input_tokens=13, actual_output_tokens=100, finish_reason="stop"))
        with db.snapshot() as snapshot:
            rows = list(snapshot.read(CREDIT_BALANCE_TABLE, columns=("reserved", "total_usage"),
                                      keyset=KeySet(keys=[(unique, 0)])))
        assert len(rows) == 1 and tuple(rows[0]) == (0, 1)
