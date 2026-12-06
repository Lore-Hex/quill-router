"""The design job and its due pointer move together in one transaction."""

from __future__ import annotations

from threading import RLock
from typing import TYPE_CHECKING, Any

from trusted_router.design_jobs import DUE_KIND, JOB_KIND, DesignJob, DesignJobs

if TYPE_CHECKING:
    from trusted_router.storage_gcp_io import SpannerIO
    from trusted_router.storage_postgres import PostgresStore


def _pointer(job: DesignJob) -> dict:
    return {"id": job.id, "next_poll": job.next_poll}


def memory_design_jobs() -> DesignJobs:
    rows: dict[str, DesignJob] = {}
    due: dict[str, dict] = {}
    lock = RLock()

    def get(id_: str) -> DesignJob | None:
        with lock:
            return rows.get(id_)

    def pointers(limit: int) -> list[dict]:
        with lock:
            return [dict(due[k]) for k in sorted(due)[:limit]]

    def swap(old: DesignJob | None, new: DesignJob) -> bool:
        with lock:
            if rows.get(new.id) != old:
                return False
            if old and old.due_id:
                due.pop(old.due_id, None)
            if new.due_id:
                due[new.due_id] = _pointer(new)
            rows[new.id] = new
            return True

    return DesignJobs(get, swap, pointers)


def spanner_design_jobs(io: SpannerIO) -> DesignJobs:
    from trusted_router.storage_gcp_io import run_in_transaction_with_retry

    def swap(old: DesignJob | None, new: DesignJob) -> bool:
        def txn(tx: Any) -> bool:
            if io.read_entity_tx(tx, JOB_KIND, new.id, DesignJob) != old:
                return False
            io.write_entity_tx(tx, JOB_KIND, new.id, new)
            if old and old.due_id and old.due_id != new.due_id:
                io.delete_entities_tx(tx, DUE_KIND, [old.due_id])
            if new.due_id:
                io.write_entity_tx(tx, DUE_KIND, new.due_id, _pointer(new))
            return True

        return run_in_transaction_with_retry(io.database, txn)

    return DesignJobs(
        lambda id_: io.read_entity(JOB_KIND, id_, DesignJob),
        swap,
        lambda limit: io.list_entities(DUE_KIND, cls=dict, limit=limit),
    )


def postgres_design_jobs(store: PostgresStore) -> DesignJobs:
    def swap(old: DesignJob | None, new: DesignJob) -> bool:
        def txn(tx: Any) -> bool:
            if old is None:
                if not store._insert_entity_once_tx(tx, JOB_KIND, new.id, new):
                    return False
            else:
                if store._read_entity_tx(tx, JOB_KIND, new.id, DesignJob, for_update=True) != old:
                    return False
                store._write_entity_tx(tx, JOB_KIND, new.id, new)
                if old.due_id and old.due_id != new.due_id:
                    store._delete_entity_tx(tx, DUE_KIND, old.due_id)
            if new.due_id:
                store._write_entity_tx(tx, DUE_KIND, new.due_id, _pointer(new))
            return True

        return store._run_transaction(txn)

    return DesignJobs(
        lambda id_: store._read_entity(JOB_KIND, id_, DesignJob),
        swap,
        lambda limit: store._list_entities(DUE_KIND, dict, limit=limit),
    )
