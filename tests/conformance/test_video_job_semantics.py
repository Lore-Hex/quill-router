"""Behavioural contract for asynchronous video jobs and the gateway reads.

Why this file exists
--------------------
Every enclave dialled the GCP (Spanner) control plane, while the AWS and Azure
control planes run `TR_STORAGE_BACKEND=postgres`. So the Postgres
implementations of these methods had never served a real request, and eleven
of them raised `NotImplementedError` — four reachable from
`/internal/gateway/*` and seven from `/internal/gateway/video/jobs/*`. Cutting
a peer enclave over to its own control plane would have 500'd every one of
those calls, and one of the four fires *after* the credit escrow commits, so
each attempt would have stranded a reservation.

The structural guard in `tests/test_store_protocol_conformance.py` stops a
method from *refusing*. It cannot tell whether the implementation is correct.
These tests do, and because they are written against the `Store` Protocol they
run on every registered backend — so the Postgres implementation is checked
against the same properties as the in-memory reference rather than against a
fake that drifts kinder than production.

Run against a real server-backed Postgres with:

    docker run -d --rm --name tr-conf-pg -e POSTGRES_PASSWORD=conf \\
      -e POSTGRES_DB=trconf -p 55433:5432 postgres:17-alpine
    export TR_CONFORMANCE_POSTGRES_DSN=postgresql://postgres:conf@127.0.0.1:55433/trconf
"""

from __future__ import annotations

import copy
import dataclasses
from collections.abc import Callable
from typing import Any

import pytest

from trusted_router import storage_gcp_video_jobs, storage_video_jobs
from trusted_router.storage_gcp import SpannerStore
from trusted_router.storage_gcp_video_jobs import SpannerVideoJobs
from trusted_router.storage_models import VideoJob
from trusted_router.storage_postgres import PostgresStore
from trusted_router.store_protocol import Store

# NOTE: do NOT re-parametrize `store` here. conftest already parametrizes it
# over _BACKEND_PARAMS, and those params carry the `xdist_group` marks that
# serialize DDL for the server-backed backends. A local
# `pytest.mark.parametrize("store", list(BACKENDS), indirect=True)` overrides
# them with bare names, the marks are lost, and the Spanner PG emulator then
# rejects concurrent schema changes across xdist workers with
# "Schema change operation rejected ... already in progress".


def _job(workspace_id: str, unique: str, *, suffix: str = "") -> VideoJob:
    return VideoJob(
        id=f"job-{unique}{suffix}",
        workspace_id=workspace_id,
        key_hash=f"hash-{unique}",
        authorization_id=f"auth-{unique}{suffix}",
        model="sora-2",
        provider="openai",
        endpoint_id="openai/sora-2",
        provider_model="sora-2",
        quoted_microdollars=1_000_000,
    )


# --------------------------------------------------------------------------
# The four gateway-reachable reads: a miss is a value, never an exception
# --------------------------------------------------------------------------


def test_gateway_reachable_reads_return_a_miss_instead_of_raising(
    store: Store, workspace_id: str, unique: str
) -> None:
    """These four are called during `authorize`. A raise is a 500 on the whole
    request — and `list_broadcast_destinations` is called after the escrow
    commits, so a raise there strands credits with no authorization id
    returned to settle or refund against."""
    assert store.get_custom_model(f"missing-{unique}") is None
    assert store.get_byok_provider(workspace_id, f"missing-{unique}") is None
    assert store.get_generation(f"missing-{unique}") is None
    assert store.list_broadcast_destinations(workspace_id) == []


def test_broadcast_destination_lookup_does_not_leak_across_workspaces(
    store: Store, workspace_id: str, unique: str
) -> None:
    """A workspace id is a LIKE prefix on some backends, and `_` is a
    single-character wildcard there. Unescaped, one tenant's scan can return
    another tenant's rows. Querying a neighbouring id must stay empty."""
    assert store.list_broadcast_destinations(f"{workspace_id}-other") == []
    assert store.list_broadcast_destinations(f"{workspace_id}_x") == []


# --------------------------------------------------------------------------
# Video jobs
# --------------------------------------------------------------------------


def test_prepare_video_job_is_idempotent_per_authorization(
    store: Store, workspace_id: str, unique: str
) -> None:
    """One authorization must map to exactly one job. Creating a second on
    replay would submit the same generation to the provider twice and bill it
    twice."""
    job = _job(workspace_id, unique)
    first, created = store.prepare_video_job(job)
    assert created is True

    replay = _job(workspace_id, unique)
    replay.id = f"different-{unique}"  # same authorization_id, new job id
    second, created_again = store.prepare_video_job(replay)
    assert created_again is False
    assert second.id == first.id


def test_get_video_job_for_key_is_the_tenant_boundary(
    store: Store, workspace_id: str, unique: str
) -> None:
    """The public video endpoints authorise by key hash. A caller who guesses
    a job id must not read it with the wrong key."""
    job, _ = store.prepare_video_job(_job(workspace_id, unique))
    assert store.get_video_job_for_key(job.id, job.key_hash) is not None
    assert store.get_video_job_for_key(job.id, "wrong-hash") is None


def test_token_billed_video_bound_survives_queue_and_replay(
    store: Store, workspace_id: str, unique: str
) -> None:
    job = _job(workspace_id, unique)
    job.quoted_microdollars = 0
    job.output_token_limit = 80_000
    stored, created = store.prepare_video_job(job)
    assert created
    queued = store.mark_video_job_queued(
        job.id, provider_job_id=f"cgt-{unique}", quoted_microdollars=0,
        provider=job.provider, endpoint_id=job.endpoint_id,
        provider_model=job.provider_model, poll_after_seconds=0,
    )
    assert queued is not None and queued.output_token_limit == 80_000
    replay = _job(workspace_id, unique)
    replay.output_token_limit = 1
    again, created = store.prepare_video_job(replay)
    assert not created and again.id == stored.id
    assert again.output_token_limit == 80_000
    assert again.quoted_microdollars == 0


def test_a_job_is_claimed_by_exactly_one_lease_owner(
    store: Store, workspace_id: str, unique: str
) -> None:
    """The property the whole queue rests on. Two pollers claiming the same
    job poll the provider twice and can bill the completion twice."""
    job, _ = store.prepare_video_job(_job(workspace_id, unique))
    store.mark_video_job_queued(
        job.id,
        provider_job_id=f"p-{unique}",
        provider="openai",
        endpoint_id="openai/sora-2",
        provider_model="sora-2",
        quoted_microdollars=1_000_000,
        poll_after_seconds=0,
    )

    incompatible = store.claim_video_jobs(
        lease_owner="legacy", limit=10, lease_seconds=300, excluded_models=frozenset({job.model}),
    )
    assert job.id not in {j.id for j in incompatible}
    first = store.claim_video_jobs(lease_owner="poller-a", limit=10, lease_seconds=300)
    second = store.claim_video_jobs(lease_owner="poller-b", limit=10, lease_seconds=300)

    claimed_once = [j.id for j in first if j.id == job.id]
    claimed_twice = [j.id for j in second if j.id == job.id]
    assert claimed_once == [job.id], "the first poller should have claimed the due job"
    assert claimed_twice == [], "a leased job must not be claimable by a second poller"


def test_terminal_video_job_state_is_immutable(
    store: Store, workspace_id: str, unique: str
) -> None:
    """Once completed, a job must not be reopened — a later poller observing a
    stale provider status could otherwise re-bill or resurrect it."""
    job, _ = store.prepare_video_job(_job(workspace_id, unique))
    store.update_video_job(job.id, status="completed", generation_id=f"gen-{unique}")
    reopened = store.update_video_job(job.id, status="in_progress")
    assert reopened is not None
    assert reopened.status == "completed"


def _touches(store: Store, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What the store locks or writes from here on, as it happens."""
    touched: list[str] = []

    def recorded(
        original: Callable[..., Any], *, when: Callable[..., bool] = lambda **_: True
    ) -> Callable[..., Any]:
        def call(*args: Any, **kwargs: Any) -> Any:
            if when(**kwargs):
                touched.append(original.__name__)
            return original(*args, **kwargs)

        return call

    if isinstance(store, SpannerStore):
        jobs = store.video_job_store
        io = dataclasses.replace(
            jobs._io,
            write_entity_tx=recorded(jobs._io.write_entity_tx),
            delete_entities_tx=recorded(jobs._io.delete_entities_tx),
        )
        monkeypatch.setattr(jobs, "_io", io)
        name = "run_in_transaction_with_retry"  # it takes its locks by reading
        monkeypatch.setattr(
            storage_gcp_video_jobs, name, recorded(getattr(storage_gcp_video_jobs, name))
        )
    if isinstance(store, PostgresStore):
        for name in ("_write_entity_tx", "_delete_entity_tx"):
            monkeypatch.setattr(store, name, recorded(getattr(store, name)))
        locks = recorded(store._read_entity_tx, when=lambda **said: said.get("for_update", False))
        monkeypatch.setattr(store, "_read_entity_tx", locks)
    return touched


_LONG_AGO = "2000-01-01T00:00:00Z"
_SAYS: dict[str, Any] = {"status": "in_progress", "provider_status": "QUEUED"}


@pytest.mark.parametrize(
    ("first", "again", "due", "written"),
    [
        pytest.param({}, {}, False, 1, id="nothing new"),
        pytest.param({}, {"provider_status": "DRAWING"}, False, 2, id="the provider's word is new"),
        pytest.param({}, {"lease_owner": "worker"}, False, 2, id="a worker's"),
        pytest.param({}, {"error": "late"}, False, 2, id="an error is new"),
        pytest.param({"error": "late"}, {}, False, 2, id="an error is over"),
        pytest.param({}, {"generation_id": "gen"}, False, 2, id="a generation is new"),
        pytest.param({}, {"status": "completed"}, False, 2, id="it is done"),
        pytest.param({"status": "pending"}, {}, False, 2, id="it has begun"),
        pytest.param({"status": "pending"}, {"status": "pending"}, False, 2, id="it waits still"),
        pytest.param({}, {}, True, 2, id="it is due"),
    ],
)
def test_a_status_request_that_learns_nothing_new_writes_nothing(
    store: Store,
    workspace_id: str,
    unique: str,
    monkeypatch: pytest.MonkeyPatch,
    first: dict[str, Any],
    again: dict[str, Any],
    due: bool,
    written: int,
) -> None:
    """A caller may ask for one job many times at once. If each locked or wrote
    the job, each would wait for all before it. `attempts` counts the writes."""
    job, _ = store.prepare_video_job(_job(workspace_id, unique))
    updated = store.update_video_job(job.id, **(_SAYS | first))
    assert updated is not None
    assert updated.attempts == 1
    # A job is due from the very moment that its `next_poll_at` names.
    now = updated.next_poll_at if due else _LONG_AGO
    monkeypatch.setattr(storage_video_jobs, "iso_now", lambda: now)
    touched = _touches(store, monkeypatch)
    answered = store.update_video_job(job.id, **(_SAYS | again))
    assert answered is not None
    if written == 1:
        assert touched == []
    kept = store.get_video_job(job.id)
    assert kept is not None
    assert answered.attempts == kept.attempts == written
    assert answered.status == kept.status == (_SAYS | again)["status"]


def test_of_many_who_find_a_job_due_only_the_first_writes_it(
    store: Store, workspace_id: str, unique: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All of them read the job before the first has written it."""
    job, _ = store.prepare_video_job(_job(workspace_id, unique))
    store.update_video_job(job.id, **_SAYS)
    before = copy.deepcopy(store.get_video_job(job.id))
    assert before is not None
    before.next_poll_at = _LONG_AGO
    monkeypatch.setattr(storage_video_jobs, "iso_now", lambda: _LONG_AGO)
    with monkeypatch.context() as reads:
        for owner, name in ((SpannerVideoJobs, "get"), (PostgresStore, "get_video_job")):
            reads.setattr(owner, name, lambda *_: copy.deepcopy(before))
        touched = _touches(store, reads)
        answered = store.update_video_job(job.id, **_SAYS)
    assert answered is not None
    assert answered.attempts == 1
    assert [name for name in touched if "write" in name or "delete" in name] == []


def test_completed_job_accepts_a_missing_generation_link_once(
    store: Store, workspace_id: str, unique: str
) -> None:
    """The one permitted mutation of a terminal job: filling in a generation
    link that concurrent regional settlement left empty. Monotonic — it may
    fill an absent link, never replace a present one."""
    job, _ = store.prepare_video_job(_job(workspace_id, unique))
    store.update_video_job(job.id, status="completed")
    repaired = store.update_video_job(
        job.id, status="completed", generation_id=f"gen-{unique}"
    )
    assert repaired is not None
    assert repaired.generation_id == f"gen-{unique}"

    kept = store.update_video_job(job.id, status="completed", generation_id="other-gen")
    assert kept is not None
    assert kept.generation_id == f"gen-{unique}"


def test_cleaned_job_leaves_the_due_queue(
    store: Store, workspace_id: str, unique: str
) -> None:
    """Cleanup must remove the job from the polling index. A job left in the
    queue is claimed forever, burning poller capacity on every cycle."""
    job, _ = store.prepare_video_job(_job(workspace_id, unique))
    store.update_video_job(job.id, status="completed", poll_after_seconds=0)
    cleaned = store.mark_video_job_cleaned(job.id)
    assert cleaned is not None
    assert cleaned.cleaned_at is not None

    claimed = store.claim_video_jobs(lease_owner="poller-c", limit=50, lease_seconds=300)
    assert job.id not in [j.id for j in claimed]


def test_requeueing_with_a_conflicting_provider_id_is_refused(
    store: Store, workspace_id: str, unique: str
) -> None:
    """Two different provider job ids for one job means one provider
    generation is orphaned and unbilled. Refuse rather than overwrite."""
    job, _ = store.prepare_video_job(_job(workspace_id, unique))
    kwargs = dict(
        provider="openai",
        endpoint_id="openai/sora-2",
        provider_model="sora-2",
        quoted_microdollars=1_000_000,
        poll_after_seconds=30,
    )
    store.mark_video_job_queued(job.id, provider_job_id=f"p-{unique}", **kwargs)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="different provider id"):
        store.mark_video_job_queued(job.id, provider_job_id="other-provider-id", **kwargs)  # type: ignore[arg-type]


def test_missing_video_job_reads_are_none_not_errors(store: Store, unique: str) -> None:
    assert store.get_video_job(f"absent-{unique}") is None
    assert store.get_video_job_for_key(f"absent-{unique}", "any") is None
    assert store.update_video_job(f"absent-{unique}", status="completed") is None
    assert store.mark_video_job_cleaned(f"absent-{unique}") is None
