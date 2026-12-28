from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta

import pytest

from trusted_router.design_billing import ENDPOINT, JUICE_V1, MODEL, PROVIDER
from trusted_router.design_jobs import public_id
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
    jobs.reserve(auth)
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
    jobs.reserve(auth)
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


def test_crash_before_dispatch_releases_only_the_undispatched_hold(store, unique, workspace_id, monkeypatch):
    auth = authorization(unique, workspace_id)
    jobs = store.design_jobs
    monkeypatch.setattr(jobs, "_clock", lambda: 100)
    with pytest.raises(ValueError):
        jobs.prepare(auth)
    jobs.reserve(auth)
    monkeypatch.setattr(jobs, "_clock", lambda: 150)
    job = next(j for j in jobs.claim(16) if j.authorization_id == auth.id)
    assert (job.status, job.cost) == ("refund_due", 0)
    assert jobs.prepare(auth) == (job, False)
    jobs.reserve(auth)
    assert jobs.prepare(auth) == (job, False)


def test_typed_hold_creates_recoverable_purchase_without_prepare(store, workspace_id, unique):
    if not hasattr(store, "authorize_gateway_typed"):
        pytest.skip("GCP typed billing only")
    _, key = store.create_api_key(workspace_id=workspace_id, creator_user_id=None, name=unique)
    order = dict(
        workspace_id=workspace_id, key_hash=key.hash, estimate=JUICE_V1.hold,
        additional_cost_reservation_microdollars=JUICE_V1.hold, has_credit_candidate=True,
        reservation_usage_type=UsageType.CREDITS, model_id=MODEL, provider=PROVIDER,
        requested_model_id=MODEL, candidate_model_ids=[MODEL], region="us", endpoint_id=ENDPOINT,
        candidate_endpoint_ids=[ENDPOINT], idempotency_key=unique, idempotency_fingerprint="f" * 64,
        expires_at=datetime.now(UTC) + timedelta(hours=2),
    )
    assert store.credit_workspace_once(workspace_id, JUICE_V1.hold, "design-" + unique)
    outcome, auth = store.authorize_gateway_typed(**order)
    assert auth is not None, outcome
    job = store.design_jobs.owned(public_id(auth.id), workspace_id, key.hash)
    assert job is not None and job.status == "reserved"
    assert store.authorize_gateway_typed(**order)[1].id == auth.id
    assert store.design_jobs.prepare(auth)[1]
    assert not store.design_jobs.prepare(auth)[1]
