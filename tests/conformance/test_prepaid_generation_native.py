"""record_prepaid_generation on the native emulator, in both record modes.

The parametrized ``store`` backends run with generation records disabled.
Production runs with them enabled: the generation lives in ``tr_generation``
and nothing is written to the legacy entities. These tests drive the real
``SpannerStore`` against the emulator in each mode and count the rows the
calls left behind, so the statements, their order inside one read-write
transaction and the exactly-once answer are checked by GoogleSQL itself.
"""
from __future__ import annotations

import json
import threading
from typing import Any
from uuid import uuid4

import pytest

from tests.conformance.spanner_emulator import emulator_store
from trusted_router.prepaid_usage import POOL_PROVIDER, POOL_PROVIDER_NAME
from trusted_router.storage_gcp_codec import generation_workspace_id
from trusted_router.storage_models import Generation
from trusted_router.types import UsageType

pytestmark = pytest.mark.xdist_group("conformance-spanner-emulator")

MODES = pytest.mark.parametrize(
    "generation_records", [True, False], ids=["generation-records", "legacy-entities"],
)


def _generation(suffix: str, **changes: Any) -> Generation:
    values: dict[str, Any] = {
        "id": f"gen-prepaid-{suffix}",
        "request_id": f"req-prepaid-{suffix}",
        "workspace_id": f"ws-prepaid-{suffix}",
        "key_hash": f"kh-prepaid-{suffix}",
        "model": "openai/gpt-5.4-nano",
        "requested_model": "pool/standard",
        "provider": POOL_PROVIDER,
        "provider_name": POOL_PROVIDER_NAME,
        "app": "conformance",
        "tokens_prompt": 1200,
        "tokens_completion": 340,
        "total_cost_microdollars": 4321,
        "usage_type": UsageType.CREDITS,
        "speed_tokens_per_second": 0.0,
        "finish_reason": "stop",
        "status": "success",
        "streamed": False,
        "usage_estimated": False,
        "created_at": "2026-12-01T10:11:12Z",
    }
    values.update(changes)
    return Generation(**values)


def _left_behind(database: Any, generation: Generation) -> dict[str, Any]:
    """Every row a call for this generation can have written.

    The record and the two legacy entities are read by primary key; the
    Activity outbox rows are found by their event kind and event id.
    """
    from google.cloud.spanner_v1 import KeySet
    from google.cloud.spanner_v1 import param_types as pt

    with database.snapshot(multi_use=True) as snapshot:
        typed = [row[0] for row in snapshot.read(
            table="tr_generation", columns=("payload",), keyset=KeySet(keys=[(generation.id,)]),
        )]
        entities = sorted(row[0] for row in snapshot.read(
            table="tr_entities", columns=("kind",),
            keyset=KeySet(keys=[
                ("generation", generation.id),
                ("generation_by_workspace", generation_workspace_id(generation)),
            ]),
        ))
        outbox = [row[0] for row in snapshot.execute_sql(
            "SELECT payload FROM tr_operational_analytics_outbox "
            "WHERE event_kind='activity' AND event_id=@gid",
            params={"gid": generation.id}, param_types={"gid": pt.STRING},
        )]
    return {
        "typed": [json.loads(payload) for payload in typed],
        "entities": entities,
        "outbox": [json.loads(payload) for payload in outbox],
    }


def _use_mode(store: Any, generation_records: bool) -> None:
    store._generation_records_enabled = generation_records
    store.generation_store._generation_records_enabled = generation_records


@MODES
@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_prepaid_generation_is_recorded_once_natively(
    native_emulator_resources, backend, generation_records,
):
    database, instance_id = native_emulator_resources
    suffix = uuid4().hex
    first = _generation(suffix)
    different = _generation(
        suffix, total_cost_microdollars=999_999, model="other/model",
        provider_name="Acme AI via Pool", tokens_prompt=1, tokens_completion=2,
    )
    with emulator_store(instance_id) as store:
        _use_mode(store, generation_records)
        assert store.record_prepaid_generation(first) is True
        assert store.record_prepaid_generation(different) is False
        assert store.record_prepaid_generation(first) is False
        loaded = store.get_generation(first.id)
    assert loaded == first

    left = _left_behind(database, first)
    if generation_records:
        assert left["entities"] == []
        assert len(left["typed"]) == 1
        assert left["typed"][0]["total_cost_microdollars"] == 4321
        assert left["typed"][0]["model"] == "openai/gpt-5.4-nano"
        assert left["typed"][0]["provider"] == POOL_PROVIDER
    else:
        assert left["typed"] == []
        assert left["entities"] == ["generation", "generation_by_workspace"]
    assert len(left["outbox"]) == 1
    payload = left["outbox"][0]
    assert payload["generation_id"] == first.id
    assert payload["provider"] == POOL_PROVIDER
    assert payload["provider_name"] == POOL_PROVIDER_NAME
    assert payload["model"] == "openai/gpt-5.4-nano"
    assert payload["requested_model"] == "pool/standard"
    assert payload["total_cost_microdollars"] == 4321
    assert payload["created_at"] == "2026-12-01T10:11:12Z"


@MODES
@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_concurrent_first_prepaid_calls_record_once_natively(
    native_emulator_resources, backend, generation_records,
):
    database, instance_id = native_emulator_resources
    suffix = uuid4().hex
    answers: list[Any] = []
    barrier = threading.Barrier(2)

    with emulator_store(instance_id) as store:
        _use_mode(store, generation_records)

        def call(cost: int) -> None:
            try:
                barrier.wait(timeout=60)
                raced = _generation(suffix, total_cost_microdollars=cost)
                answers.append((cost, store.record_prepaid_generation(raced)))
            except BaseException as exc:  # reported by the assertion below
                answers.append((cost, exc))

        threads = [threading.Thread(target=call, args=(cost,)) for cost in (4321, 8765)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=120)
        assert all(not thread.is_alive() for thread in threads)
        loaded = store.get_generation(f"gen-prepaid-{suffix}")
    assert sorted((answer for _cost, answer in answers), key=repr) == [False, True], answers
    assert loaded is not None
    # the stored record is the one the call that answered True carried
    [winning_cost] = [cost for cost, answer in answers if answer is True]
    assert loaded.total_cost_microdollars == winning_cost

    left = _left_behind(database, loaded)
    assert len(left["outbox"]) == 1
    # the queued Activity row is the winner's, the same as the stored record
    assert left["outbox"][0]["total_cost_microdollars"] == loaded.total_cost_microdollars
    assert loaded.total_cost_microdollars in (4321, 8765)
    assert len(left["typed"]) == (1 if generation_records else 0)
    assert left["entities"] == ([] if generation_records else ["generation", "generation_by_workspace"])


@MODES
@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_a_refused_prepaid_generation_leaves_nothing_natively(
    native_emulator_resources, backend, generation_records,
):
    database, instance_id = native_emulator_resources
    refused = _generation(uuid4().hex, total_cost_microdollars=-1)
    with emulator_store(instance_id) as store:
        _use_mode(store, generation_records)
        with pytest.raises(ValueError, match="^prepaid_generation_cost_out_of_range$"):
            store.record_prepaid_generation(refused)
    assert _left_behind(database, refused) == {"typed": [], "entities": [], "outbox": []}


@pytest.mark.parametrize("backend", ["spanner-emulator"])
def test_prepaid_generation_replay_after_cutover_sees_legacy_entity_natively(
    native_emulator_resources, backend,
):
    database, instance_id = native_emulator_resources
    first_suffix = uuid4().hex
    first = _generation(first_suffix)
    different = _generation(
        first_suffix, total_cost_microdollars=999_999, model="other/model",
        provider_name="Acme AI via Pool", tokens_prompt=1, tokens_completion=2,
    )
    second = _generation(uuid4().hex, total_cost_microdollars=7654)
    with emulator_store(instance_id) as store:
        _use_mode(store, False)
        assert store.record_prepaid_generation(first) is True
        _use_mode(store, True)
        assert store.record_prepaid_generation(different) is False
        loaded_first = store.get_generation(first.id)
        assert store.record_prepaid_generation(second) is True
        loaded_second = store.get_generation(second.id)
    assert loaded_first == first
    assert loaded_second == second

    left_first = _left_behind(database, first)
    assert left_first["typed"] == []
    assert left_first["entities"] == ["generation", "generation_by_workspace"]
    assert len(left_first["outbox"]) == 1
    payload = left_first["outbox"][0]
    assert payload["generation_id"] == first.id
    assert payload["provider"] == POOL_PROVIDER
    assert payload["provider_name"] == POOL_PROVIDER_NAME
    assert payload["model"] == "openai/gpt-5.4-nano"
    assert payload["requested_model"] == "pool/standard"
    assert payload["total_cost_microdollars"] == 4321
    assert payload["created_at"] == "2026-12-01T10:11:12Z"

    left_second = _left_behind(database, second)
    assert left_second["entities"] == []
    assert len(left_second["typed"]) == 1
    assert left_second["typed"][0]["total_cost_microdollars"] == 7654
    assert len(left_second["outbox"]) == 1
    assert left_second["outbox"][0]["generation_id"] == second.id
    assert left_second["outbox"][0]["total_cost_microdollars"] == 7654
