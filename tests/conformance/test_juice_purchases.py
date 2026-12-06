from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace

import pytest

from trusted_router.design_billing import JUICE_V1
from trusted_router.design_jobs import ENDPOINT, MODEL, PROVIDER
from trusted_router.storage_models import GatewayAuthorization
from trusted_router.types import UsageType


def authorization(unique, workspace_id):
    return GatewayAuthorization(
        id="auth_" + unique,
        workspace_id=workspace_id,
        key_hash="key_" + unique,
        idempotency_key="idem_" + unique,
        credit_reservation_id="res_" + unique,
        model_id=MODEL,
        endpoint_id=ENDPOINT,
        provider=PROVIDER,
        usage_type=UsageType.CREDITS,
        estimated_microdollars=JUICE_V1.hold,
        additional_cost_reservation_microdollars=JUICE_V1.hold,
    )


def observation(job, status="completed"):
    return {
        "object": "generation",
        "id": "gen_fixture",
        "client_user_id": job.id,
        "external_reference": job.id,
        "model": "juice-1",
        "status": status,
        "usage": {"prompt_tokens": 10, "completion_tokens": 20, "images_generated": 1},
    }


def test_one_purchase_across_replays_and_isolated_access(store, unique, workspace_id):
    auth = authorization(unique, workspace_id)
    jobs = store.design_jobs
    with ThreadPoolExecutor(max_workers=4) as pool:
        attempts = list(pool.map(lambda _: jobs.prepare(auth), range(4)))
    assert sum(created for _, created in attempts) == 1
    assert len({j.id for j, _ in attempts}) == 1
    job = attempts[0][0]
    assert jobs.owned(job.id, workspace_id, "another-key") is None
    assert jobs.owned(job.id, "other-workspace", auth.key_hash) is None
    assert jobs.owned(job.id, workspace_id, auth.key_hash) == job
    assert store.get_video_job(job.id) is None
    assert not job.provider_id
    pending = jobs.observe(job, observation(job, "processing"))
    with pytest.raises(ValueError):
        jobs.observe(pending, {**observation(job), "id": "gen_different"})
    with pytest.raises(ValueError):
        jobs.observe(pending, {**observation(job), "external_reference": "another-operation"})
    with pytest.raises(ValueError):
        jobs.observe(pending, {**observation(job), "usage": {"prompt_tokens": 10}})
    receipt = jobs.observe(pending, {**observation(job), "artifacts": {"html": "sensitive"}})
    assert receipt.status == "settle_due" and receipt.cost == 480650
    assert "sensitive" not in str(asdict(receipt))
    assert jobs.observe(job, observation(job, "failed")) == receipt
    with pytest.raises(ValueError):
        jobs.finalize(receipt, auth)
    wrong = replace(
        auth, settled=True, finalization_outcome="settled", finalized_cost_microdollars=1
    )
    with pytest.raises(ValueError):
        jobs.finalize(receipt, wrong)
    done = jobs.finalize(receipt, replace(wrong, finalized_cost_microdollars=receipt.cost))
    assert (done.status, done.next_poll) == ("completed", 0)
    assert jobs.prepare(replace(auth, settled=True)) == (done, False)


def test_uncertain_submit_not_released_and_failed_receipt_refunds_only_once(
    store, unique, workspace_id, monkeypatch
):
    auth = authorization(unique, workspace_id)
    jobs = store.design_jobs
    monkeypatch.setattr(jobs, "_clock", lambda: 100)
    job, _ = jobs.prepare(auth)
    monkeypatch.setattr(jobs, "_clock", lambda: 175)
    lease = next(x for x in jobs.claim(16) if x.id == job.id)
    assert (lease.status, lease.provider_id) == ("submitting", "")
    assert job.id not in [j.id for j in jobs.claim(16)]
    assert jobs.prepare(auth) == (lease, False)
    failed = jobs.observe(lease, observation(job, "canceled"))
    assert failed.status == "refund_due" and failed.cost == 0
    refunded = replace(
        auth, settled=True, finalization_outcome="refunded", finalized_cost_microdollars=0
    )
    assert jobs.finalize(failed, refunded).status == "failed"


def test_cannot_dispatch_without_exact_authorization(store, unique, workspace_id):
    auth = authorization(unique, workspace_id)
    for fields in (
        {"estimated_microdollars": 1},
        {"credit_reservation_id": None},
        {"endpoint_id": "other"},
        {"usage_type": UsageType.BYOK},
        {"settled": True},
        {"model_id": "juice-latest"},
    ):
        with pytest.raises(ValueError):
            store.design_jobs.prepare(replace(auth, **fields))
