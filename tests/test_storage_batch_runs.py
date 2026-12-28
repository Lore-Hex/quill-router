"""Synthetic run transactions over a serializable fake with buffered writes."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import unittest
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Literal, TypeVar

from trusted_router import storage_batch_runs as br
from trusted_router.scopes import BATCH_RESTRICTION, BATCH_SCOPE
from trusted_router.services.batch_runs import Binding, Job, Limits, RunRefused
from trusted_router.storage_codec import json_body
from trusted_router.storage_models import ApiKey, User, Workspace

_T = TypeVar("_T")
_Address = tuple[str, str]
_OWNER = "a" * 64
_BOOT = "b" * 32
_OTHER = "c" * 32
_BINDING = Binding("example", _OWNER, "example-run", 1, 40)
_LIMITS = Limits(200, 3, 100_000)
_MANAGED = br.Shape("warm", "s1", 128, 20, 0, "")
_POOL = br.Shape("hold", "c1", 256, 30, 60, "1.5%")


@dataclass
class _Transaction:
    before: dict[_Address, str]
    reads: set[_Address] = field(default_factory=set)
    writes: dict[_Address, str] = field(default_factory=dict)

    def execute_update(self, sql: str, *, params: dict[str, str], param_types: dict[str, Any]) -> int:
        from google.cloud.spanner_v1 import param_types as pt

        from trusted_router.storage_gcp_counter_dml import entity_insert_statement

        kind, name, body = params["kind"], params["id"], params["body"]
        assert (sql, params, param_types) == entity_insert_statement(pt, kind, name, body)
        assert kind == "batch_run_dispatch"
        address = kind, name
        assert address in self.reads and address not in self.before and address not in self.writes
        self.writes[address] = body
        return 1


class _Store:
    def __init__(self) -> None:
        self.rows: dict[_Address, str] = {}
        self.interleave: Callable[[], object] | None = None
        self.conflicts = 0
        self.reads: set[_Address] = set()
        self.lose_response = False
        self.unavailable: _Address | None = None

    def seed(self, address: _Address, value: Any) -> None:
        self.rows[address] = json_body({"v": 1, "value": asdict(value)})

    def _read_entity_tx(
        self, transaction: _Transaction, kind: str, entity_id: str, cls: type[_T]
    ) -> _T | None:
        address = kind, entity_id
        if address == self.unavailable:
            raise OSError("read unavailable")
        transaction.reads.add(address)
        self.reads.add(address)
        if address not in transaction.before:
            return None
        return cls(**json.loads(transaction.before[address]))

    def _write_entity_tx(
        self, transaction: _Transaction, kind: str, entity_id: str, value: Any
    ) -> None:
        address = kind, entity_id
        assert address in transaction.reads
        assert address not in transaction.writes
        transaction.writes[address] = json_body(value)

    def _run_in_transaction(self, func: Callable[[_Transaction], _T]) -> _T:
        for _ in range(4):
            tx = _Transaction(self.rows.copy())
            result = func(tx)
            if self.interleave:
                task, self.interleave = self.interleave, None
                task()
            if any(tx.before.get(row) != self.rows.get(row) for row in tx.reads):
                self.conflicts += 1
                continue
            self.rows.update(tx.writes)
            if self.lose_response:
                self.lose_response = False
                raise OSError("commit status unavailable")
            return result
        raise OSError("contention")


def _job(
    shape: br.Shape = _MANAGED,
    kind: Literal["managed", "pool"] = "managed",
    count: int = 11,
    suffix: str = "1",
    binding: Binding = _BINDING,
) -> Job:
    # Use complete fixture bytes independently of the arithmetic in the adapter.
    prefix, model = "batch_", "trustedrouter/stand-in-chat"
    if kind == "pool":
        prefix, model = "batch_pool_", "trustedrouter/efficient"
    body: dict[str, Any] = {"endpoint": "/v1/chat/completions", "model": model}
    if kind == "pool":
        body["pool"] = {
            "max_price": shape.max_price,
            "finish_within": f"{shape.finish_seconds}s",
            "on_deadline": "cancel",
            "min_privacy": "open",
        }
    rows = []
    for i in range(count):
        line = (
            f"trload/1 run={binding.run} phase={shape.phase} kind={kind} "
            f"job={shape.job} item={i} pad="
        )
        message = {"role": "user", "content": line.ljust(shape.text_bytes, "x")}
        rows.append({
            "custom_id": f"trload-{shape.job}-{i}",
            "body": {"messages": [message], "max_tokens": shape.max_tokens},
        })
    body["requests"] = rows
    size = len(json.dumps(body, separators=(",", ":")).encode())
    return Job(binding, prefix + suffix * 32, kind, count, size)


def _run_id(binding: Binding) -> str:
    return hashlib.sha256(json_body(binding).encode()).hexdigest()


def _batch(job: Job) -> _Address:
    return "batch_run_admission", _OWNER + ":" + job.batch_id


def _slot(shape: br.Shape, binding: Binding = _BINDING) -> _Address:
    return "batch_run_slot", _run_id(binding) + ":" + shape.job


def _permit(boot: str = _BOOT) -> _Address:
    return "batch_run_permission", _run_id(_BINDING) + ":" + boot


_ASSIGNMENT = ("batch_run_binding", _OWNER)
_POLICY = ("batch_run_owner", _OWNER)
_RUN = ("batch_run", _run_id(_BINDING))


class TestRunTransactions(unittest.TestCase):
    def setUp(self) -> None:
        self.db = _Store()
        self.now = 10
        self.api = br.BatchRuns(self.db, "example", _OWNER, lambda tx: self.now)
        self.job = _job()
        self.pool = _job(_POOL, "pool", 101)
        self.provision()

    def provision(self, limits: Limits = _LIMITS, binding: Binding = _BINDING) -> None:
        owner = binding.api_key_lookup_hash
        # Synthetic durable identity for each active transaction.
        fixture_id = "example-" + owner
        key = ApiKey(
            fixture_id, "", "", owner, "", "", binding.workspace_id, "example-user",
            scopes=[BATCH_SCOPE], batch_restriction=BATCH_RESTRICTION, python_admission_only=True,
            expires_at=dt.datetime.fromtimestamp(binding.work_deadline, dt.UTC).isoformat(),
        )
        workspace = Workspace(binding.workspace_id, "", "example-user", batch_restriction=BATCH_RESTRICTION)
        self.db.rows.update({
            ("api_key_lookup", owner): json_body({"key_id": fixture_id}),
            ("api_key", fixture_id): json_body(key),
            ("workspace", binding.workspace_id): json_body(workspace),
            ("user", "example-user"): json_body(User("example-user", None)),
        })
        assignment = "batch_run_binding", owner
        if assignment not in self.db.rows:
            self.db.seed(assignment, binding)
        # Even a matching role and history cannot reassign the original digest.
        self.db.seed(("batch_run_workspace", binding.workspace_id), br.WorkspaceRole(binding, True))
        identity = json_body([binding.workspace_id, binding.run, binding.generation])
        history = "batch_run_history", hashlib.sha256(identity.encode()).hexdigest()
        self.db.seed(history, br.WorkspaceHistory(binding))
        self.db.seed(("batch_run_owner", owner), br.Policy(binding, 10, 30, limits, 10))
        run = br.RunState(binding, 10, 30, limits, permission_seconds=10)
        self.db.seed(("batch_run", _run_id(binding)), run)
        self.approve(replace(self.job, binding=binding), _MANAGED)
        self.approve(replace(self.pool, binding=binding), _POOL)

    def approve(self, job: Job, shape: br.Shape) -> None:
        self.db.seed(_slot(shape, job.binding), br.Slot(
            job.binding, job.kind, job.quantity, shape, None
        ))

    def counters(self) -> tuple[int, int, int]:
        run = json.loads(self.db.rows[_RUN])["value"]
        return run["accepted_items"], run["outstanding_jobs"], run["outstanding_bytes"]

    def check(
        self,
        job: Job | None = None,
        shape: br.Shape = _MANAGED,
        boot: str = _BOOT,
        seq: int = 1,
        api: br.BatchRuns | None = None,
        lease: int = 40,
        record: Callable[[_Transaction, int], bool] = lambda tx, end: True,
    ) -> int:
        return (api or self.api).authorize(
            job or self.job, shape, boot_id=boot, sequence=seq,
            lease_until=lease, record_grant=record,
        )

    def close(
        self, job: Job | None = None, shape: br.Shape = _MANAGED,
        record: Callable[[_Transaction], bool] = lambda tx: True,
    ) -> br.Admission:
        return self.api.close(job or self.job, shape, record_completion=record)

    def test_exact_lanes_and_recovery(self) -> None:
        self.assertEqual(self.api.classify(), _BINDING)
        for job, shape in ((self.job, _MANAGED), (self.pool, _POOL)):
            receipt = self.api.reserve(job, shape)
            fresh = br.BatchRuns(self.db, "example", _OWNER, lambda tx: self.now)
            self.assertEqual(receipt.reservation.job, job)
            self.assertEqual(receipt.shape, shape)
            self.assertEqual(fresh.reserve(job, shape), receipt)
            self.assertEqual(fresh.lookup(job.batch_id), receipt)
            self.assertNotIn(_OWNER, repr(receipt))
        self.assertEqual(self.counters(), (112, 2, self.job.body_bytes + self.pool.body_bytes))

    def test_shape_grammar_and_frame(self) -> None:
        for changes in (
            {"phase": "Warm"}, {"phase": "a" * 33}, {"job": "s0"}, {"job": "c1234567890"},
            {"text_bytes": 63}, {"text_bytes": (1 << 20) + 1}, {"max_tokens": True},
            {"max_tokens": 1}, {"max_tokens": 1_000_001}, {"finish_seconds": 2_419_201},
        ):
            with self.subTest(changes=changes), self.assertRaises(RunRefused):
                replace(_MANAGED, **changes)
        for price in ("", "0%", "0.00%", "0.001%", "01%", "10000.1%", "9% "):
            shape = replace(_POOL, max_price=price)
            self.assertRaises(RunRefused, shape.check, _job(shape, "pool"))
        for price in ("0.01%", "0.1%", "9999.99%", "10000%", "10000.00%"):
            shape = replace(_POOL, max_price=price)
            shape.check(_job(shape, "pool"))
        short = replace(_POOL, finish_seconds=59)
        self.assertRaises(RunRefused, short.check, _job(short, "pool"))
        for shape in (replace(_MANAGED, finish_seconds=60), replace(_MANAGED, max_price="1%")):
            self.assertRaises(RunRefused, shape.check, _job(shape))
        marker = "trload/1 run=example-run phase=warm kind=managed job=s1 item=10 pad="
        tight = replace(_MANAGED, text_bytes=len(marker))
        self.assertRaises(RunRefused, tight.check, _job(tight))
        for offset in (1, -1):
            changed = replace(self.pool, body_bytes=self.pool.body_bytes + offset)
            self.assertRaises(RunRefused, self.api.reserve, changed, _POOL)
        self.assertEqual(self.counters(), (0, 0, 0))

    def test_approval_is_exact(self) -> None:
        for changes in (
            {"phase": "cool"}, {"job": "s2"}, {"text_bytes": 257}, {"max_tokens": 31},
            {"finish_seconds": 61}, {"max_price": "2.5%"},
        ):
            shape = replace(_POOL, **changes)
            with self.subTest(changes=changes), self.assertRaises(RunRefused):
                self.api.reserve(_job(shape, "pool", 101), shape)
        self.assertRaises(RunRefused, self.api.reserve, _job(count=10), _MANAGED)
        self.db.seed(_slot(_MANAGED), br.Slot(_BINDING, "pool", 11, _MANAGED, None))
        self.assertRaises(RunRefused, self.api.reserve, self.job, _MANAGED)
        self.assertEqual(self.counters(), (0, 0, 0))

    def test_slot_and_batch_are_reciprocal(self) -> None:
        self.api.reserve(self.job, _MANAGED)
        alt = replace(_MANAGED, job="s2")
        self.approve(self.job, alt)
        self.assertRaises(RunRefused, self.api.reserve, self.job, alt)
        self.assertRaises(RunRefused, self.api.reserve, _job(suffix="2"), _MANAGED)
        self.assertRaises(RunRefused, self.close, self.job, alt)
        original = self.db.rows.copy()
        del self.db.rows[_batch(self.job)]
        self.assertRaises(RunRefused, self.api.reserve, self.job, _MANAGED)
        self.db.rows = original
        self.approve(self.job, _MANAGED)
        self.assertRaises(RunRefused, self.api.lookup, self.job.batch_id)
        self.assertRaises(RunRefused, self.api.reserve, self.job, _MANAGED)
        self.assertRaises(RunRefused, self.close)

    def test_owner_and_generation(self) -> None:
        other = br.BatchRuns(self.db, "different", _OWNER, lambda tx: self.now)
        self.assertRaises(RunRefused, other.classify)
        self.assertRaises(RunRefused, other.halt, _BINDING)
        for changed in (
            replace(_BINDING, generation=2), replace(_BINDING, work_deadline=41),
            replace(_BINDING, run="later"),
        ):
            self.assertRaises(RunRefused, self.api.reserve, _job(binding=changed), _MANAGED)
        self.api.reserve(self.job, _MANAGED)
        self.api.issue(_BINDING, _BOOT, 1, 18)
        old = self.db.rows[_POLICY]
        moved = replace(_BINDING, generation=2)
        self.provision(binding=moved)
        self.assertRaises(RunRefused, self.api.classify)
        self.assertRaises(RunRefused, self.api.lookup, self.job.batch_id)
        self.assertRaises(RunRefused, self.api.reserve, _job(binding=moved), _MANAGED)
        self.assertRaises(RunRefused, self.api.reserve, _job(binding=moved, suffix="2"), _MANAGED)
        self.assertRaises(RunRefused, self.api.issue, moved, _BOOT, 1, 19)
        self.assertRaises(RunRefused, self.api.issue, _BINDING, _BOOT, 2, 19)
        self.api.halt(_BINDING)
        self.db.rows[_POLICY] = old
        self.db.seed(("batch_run_workspace", _BINDING.workspace_id), br.WorkspaceRole(_BINDING, True))
        self.assertRaises(RunRefused, self.check)
        self.assertRaises(RunRefused, self.api.classify)
        self.assertFalse(self.api.stop_confirmed(
            _BINDING, stub_closed=True, earliest_boot_time=17
        ))
        self.now = 18
        self.assertTrue(self.api.stop_confirmed(
            _BINDING, stub_closed=True, earliest_boot_time=18
        ))
        later = replace(moved, api_key_lookup_hash="d" * 64, run="later")
        self.provision(binding=later)
        fresh = br.BatchRuns(self.db, "example", later.api_key_lookup_hash, lambda tx: self.now)
        self.assertEqual(fresh.classify(), later)
        self.assertRaises(RunRefused, fresh.lookup, self.job.batch_id)
        self.assertRaises(RunRefused, fresh.reserve, self.job, _MANAGED)
        new = _job(binding=later, suffix="2")
        fresh.reserve(new, _MANAGED)
        self.assertRaises(RunRefused, self.check, new, api=fresh)
        fresh.issue(later, _BOOT, 1, 19)
        self.assertEqual(self.check(new, api=fresh), 19)
        self.assertRaises(RunRefused, self.check, self.job, api=fresh)
        self.assertTrue(self.close().reservation.closed)
        self.assertEqual(self.check(new, api=fresh), 19)
        self.assertEqual(self.counters(), (11, 0, 0))

    def test_serialized_limits(self) -> None:
        total = self.job.body_bytes + self.pool.body_bytes
        for limits in (Limits(111, 2, total), Limits(112, 1, total), Limits(112, 2, total - 1)):
            with self.subTest(limits=limits):
                self.db.rows.clear()
                self.provision(limits)
                before = self.db.conflicts
                self.db.interleave = lambda: self.api.reserve(self.pool, _POOL)
                self.assertRaises(RunRefused, self.api.reserve, self.job, _MANAGED)
                self.assertEqual(self.db.conflicts, before + 1)
                self.assertEqual(self.counters(), (101, 1, self.pool.body_bytes))
                self.assertNotIn(_batch(self.job), self.db.rows)
                self.close(self.pool, _POOL)
                if limits.max_accepted_items == 111:
                    self.assertRaises(RunRefused, self.api.reserve, self.job, _MANAGED)
                else:
                    self.api.reserve(self.job, _MANAGED)
                    self.assertEqual(self.counters(), (112, 1, self.job.body_bytes))

    def test_conflict_resamples_clock(self) -> None:
        def before_retry() -> None:
            self.api.reserve(self.pool, _POOL)
            self.now = 30

        self.db.interleave = before_retry
        self.assertRaises(RunRefused, self.api.reserve, self.job, _MANAGED)
        self.assertEqual(self.db.conflicts, 1)
        self.assertRaises(RunRefused, self.api.reserve, self.pool, _POOL)
        self.assertEqual(self.api.lookup(self.pool.batch_id).reservation.job, self.pool)
        self.now = 40
        self.assertRaises(RunRefused, self.api.lookup, self.pool.batch_id)

    def test_commit_uncertainty_and_idempotent_close(self) -> None:
        self.db.unavailable = _batch(self.job)
        self.assertRaises(OSError, self.api.reserve, self.job, _MANAGED)
        self.assertEqual(self.counters(), (0, 0, 0))
        self.db.unavailable = None
        self.db.lose_response = True
        self.assertRaises(OSError, self.api.reserve, self.job, _MANAGED)
        self.assertEqual(self.counters(), (11, 1, self.job.body_bytes))
        before = self.db.rows.copy()
        self.api.reserve(self.job, _MANAGED)

        def incomplete(tx: _Transaction) -> bool:
            tx.writes[("terminal", self.job.batch_id)] = "complete"
            raise OSError("completion failed")

        self.assertRaises(OSError, self.close, record=incomplete)
        self.assertEqual(self.db.rows, before)
        self.db.lose_response = True
        self.assertRaises(OSError, self.close)
        record = json.loads(self.db.rows[_batch(self.job)])
        self.assertIs(record["value"]["reservation"]["closed"], True)
        self.assertEqual(self.counters(), (11, 0, 0))
        self.assertTrue(self.close().reservation.closed)
        self.assertRaises(RunRefused, self.api.reserve, self.job, _MANAGED)
        self.assertRaises(RunRefused, self.api.lookup, self.job.batch_id)
        self.assertRaises(RunRefused, self.api.reserve, _job(suffix="2"), _MANAGED)

    def test_concurrent_close_and_cleanup(self) -> None:
        self.api.reserve(self.job, _MANAGED)
        self.api.reserve(self.pool, _POOL)
        self.api.halt(_BINDING)
        self.now = 41
        del self.db.rows[_POLICY]
        self.assertRaises(RunRefused, self.api.classify)
        other = br.BatchRuns(self.db, "example", "b" * 64, lambda tx: self.now)
        self.assertRaises(RunRefused, other.halt, _BINDING)
        self.assertNotIn(("batch_run_binding", "b" * 64), self.db.reads)
        self.db.interleave = self.close
        self.assertTrue(self.close().reservation.closed)
        self.assertEqual(self.db.conflicts, 1)
        self.assertEqual(self.counters(), (112, 1, self.pool.body_bytes))
        self.close(self.pool, _POOL)
        self.assertEqual(self.counters(), (112, 0, 0))

    def test_same_slot_conflict(self) -> None:
        self.db.interleave = lambda: self.api.reserve(_job(suffix="2"), _MANAGED)
        self.assertRaises(RunRefused, self.api.reserve, self.job, _MANAGED)
        self.assertEqual(self.db.conflicts, 1)
        self.assertEqual(self.counters(), (11, 1, self.job.body_bytes))

    def test_boot_and_grant_expiry(self) -> None:
        self.api.reserve(self.job, _MANAGED)
        self.api.reserve(self.pool, _POOL)
        self.assertRaises(RunRefused, self.check)
        self.api.issue(_BINDING, _BOOT, 1, 18)
        self.assertEqual(self.check(), 18)
        self.assertEqual(self.check(self.pool, _POOL, lease=15), 15)
        self.assertRaises(RunRefused, self.check, boot=_OTHER)
        self.assertRaises(RunRefused, self.check, lease=253_402_300_800)
        self.assertRaises(RunRefused, self.check, seq=True)
        self.assertRaises(RunRefused, self.check, seq=2)
        self.assertRaises(RunRefused, self.check, shape=replace(_MANAGED, phase="cool"))
        self.assertRaises(RunRefused, self.check, replace(self.job, quantity=10))

        def expired(tx: _Transaction, end: int) -> bool:
            self.fail("expired operation reached grant preparation")

        self.now = 15
        self.assertRaises(RunRefused, self.check, self.pool, _POOL, lease=15, record=expired)
        self.now = 18
        self.assertRaises(RunRefused, self.check, record=expired)
        self.assertRaises(RunRefused, self.api.issue, _BINDING, _BOOT, 2, 20)
        self.assertEqual(self.api.issue(_BINDING, _OTHER, 1, 20).valid_until, 20)
        self.assertEqual(self.check(boot=_OTHER), 20)
        self.assertRaises(RunRefused, self.check)

    def test_permission_sequence_and_hard_bounds(self) -> None:
        for seq, end in ((0, 12), (True, 12), (2, 12), (1, 21), (1, 10), (1, 10.5)):
            self.assertRaises(RunRefused, self.api.issue, _BINDING, _BOOT, seq, end)
        self.assertRaises(RunRefused, self.api.issue, _BINDING, "B" * 32, 1, 18)
        self.now = 32
        self.assertRaises(RunRefused, self.api.issue, _BINDING, _BOOT, 1, 41)
        self.db.lose_response = True
        self.assertRaises(OSError, self.api.issue, _BINDING, _BOOT, 1, 40)
        self.now = 33
        before = self.db.rows.copy()
        self.assertEqual(self.api.issue(_BINDING, _BOOT, 1, 40).issued_at, 32)
        self.assertEqual(self.db.rows, before)
        for seq in (1, 3, 1 << 64):
            self.assertRaises(RunRefused, self.api.issue, _BINDING, _BOOT, seq, 39)
        self.now = 31
        self.assertRaises(RunRefused, self.api.issue, _BINDING, _BOOT, 2, 39)
        self.now = 34
        self.api.issue(_BINDING, _BOOT, 2, 39)
        self.assertRaises(RunRefused, self.api.issue, _BINDING, _BOOT, 1, 40)

    def test_stop_preserves_every_prior_cutoff(self) -> None:
        self.api.reserve(self.job, _MANAGED)
        self.api.issue(_BINDING, _BOOT, 1, 20)
        self.api.issue(_BINDING, _OTHER, 1, 16)
        self.assertEqual(json.loads(self.db.rows[_RUN])["value"]["last_permission_end"], 20)
        self.now = 11
        self.api.issue(_BINDING, _BOOT, 2, 15)
        self.assertEqual(json.loads(self.db.rows[_RUN])["value"]["last_permission_end"], 20)
        self.assertRaises(RunRefused, self.check)
        self.assertEqual(self.check(seq=2), 15)
        self.db.interleave = lambda: self.api.halt(_BINDING)
        self.assertRaises(RunRefused, self.check, seq=2)
        self.assertEqual(self.db.conflicts, 1)
        self.assertRaises(RunRefused, self.api.issue, _BINDING, _BOOT, 2, 15)
        self.assertRaises(RunRefused, self.api.issue, _BINDING, _BOOT, 3, 17)
        self.assertRaises(RunRefused, self.api.reserve, self.pool, _POOL)
        self.now = 50
        for closed, earliest in ((False, 20), (True, None), (True, 19)):
            self.assertFalse(self.api.stop_confirmed(
                _BINDING, stub_closed=closed, earliest_boot_time=earliest
            ))
        self.assertTrue(self.api.stop_confirmed(
            _BINDING, stub_closed=True, earliest_boot_time=20
        ))

    def test_stop_wins_issuance(self) -> None:
        self.db.interleave = lambda: self.api.halt(_BINDING)
        self.assertRaises(RunRefused, self.api.issue, _BINDING, _BOOT, 1, 17)
        self.assertEqual(self.db.conflicts, 1)
        self.assertNotIn(_permit(), self.db.rows)
        self.assertTrue(self.api.stop_confirmed(
            _BINDING, stub_closed=True, earliest_boot_time=None
        ))

    def test_incomplete_and_inconsistent_records(self) -> None:
        self.api.reserve(self.job, _MANAGED)
        self.now = 12
        self.api.issue(_BINDING, _BOOT, 1, 20)
        self.assertEqual(self.check(), 20)
        for address, path, value in (
            (_POLICY, "value.submit_deadline", 29),
            (_POLICY, "value.limits.max_accepted_items", 199),
            (_POLICY, "value.permission_seconds", 11),
            (_POLICY, "value.permission_seconds", 0),
            (_POLICY, "v", True),
            (_RUN, "value.halted", None),
            (_RUN, "value.last_permission_end", 19),
            (_RUN, "value.permission_seconds", 12),
            (_RUN, "value.binding.generation", 2),
            (_RUN, "value.unknown", 1),
            (_slot(_MANAGED), "value.shape.phase", "cool"),
            (_batch(self.job), "value.shape.phase", "cool"),
            (_batch(self.job), "value.reservation.closed", None),
            (_batch(self.job), "value.reservation.job.batch_id", "batch_" + "2" * 32),
            (_permit(), "value.boot_id", _OTHER),
            (_permit(), "value.binding.generation", 2),
            (_permit(), "value.issued_at", 13),
            (_permit(), "value.sequence", True),
        ):
            with self.subTest(address=address, path=path):
                previous = self.db.rows[address]
                data = current = json.loads(previous)
                *fields, last = path.split(".")
                for name in fields:
                    current = current[name]
                if value is None:
                    del current[last]
                else:
                    current[last] = value
                self.db.rows[address] = json_body(data)
                self.assertRaises(RunRefused, self.check)
                self.db.rows[address] = previous
        for raw in ("null", "{}", '{"v":1,"value":null}'):
            self.db.rows[_permit()] = raw
            self.assertRaises(RunRefused, self.api.issue, _BINDING, _BOOT, 1, 18)

    def test_permit_record_bounds(self) -> None:
        self.now = 12
        self.api.reserve(self.job, _MANAGED)
        self.api.issue(_BINDING, _BOOT, 1, 22)
        for start, end in ((9, 16), (10, 21)):
            self.db.seed(_permit(), br.Permission(_BINDING, _BOOT, 1, start, end))
            self.assertRaises(RunRefused, self.check)
        self.assertRaises(RunRefused, br.Permission, _BINDING, _BOOT, 1 << 64, 11, 20)
        self.assertRaises(RunRefused, br.Permission, _BINDING, _BOOT, 1, 11, 11)
        self.assertRaises(
            RunRefused, br.RunState, _BINDING, 10, 30, _LIMITS,
            last_permission_end=10, permission_seconds=10,
        )

    def test_misdirected_records(self) -> None:
        self.api.reserve(self.job, _MANAGED)
        self.api.reserve(self.pool, _POOL)
        self.db.rows[_batch(self.job)] = self.db.rows[_batch(self.pool)]
        self.assertRaises(RunRefused, self.api.lookup, self.job.batch_id)
        wrong = br.RunState(
            replace(_BINDING, generation=2), 10, 30, _LIMITS, permission_seconds=10
        )
        self.db.seed(_RUN, wrong)
        self.assertRaises(RunRefused, self.api.classify)
        self.assertRaises(RunRefused, self.api.halt, _BINDING)

    def test_changed_saved_shape_on_create_replay(self) -> None:
        saved = self.api.reserve(self.job, _MANAGED)
        other = replace(_MANAGED, phase="cool")
        self.db.seed(_batch(self.job), replace(saved, shape=other))
        self.assertRaises(RunRefused, self.api.reserve, self.job, _MANAGED)
        self.assertRaises(RunRefused, self.close)

    def test_issue_wins_before_stop(self) -> None:
        self.db.interleave = lambda: self.api.issue(_BINDING, _BOOT, 1, 19)
        self.api.halt(_BINDING)
        self.assertEqual(self.db.conflicts, 1)
        self.assertFalse(self.api.stop_confirmed(
            _BINDING, stub_closed=True, earliest_boot_time=18
        ))
        self.assertTrue(self.api.stop_confirmed(
            _BINDING, stub_closed=True, earliest_boot_time=19
        ))

    def test_incomplete_identifiers_do_not_reach_storage(self) -> None:
        self.assertRaises(RunRefused, br.BatchRuns, self.db, "example", "a", lambda tx: self.now)
        self.assertRaises(RunRefused, self.api.lookup, "missing")
        self.assertNotIn(("batch_run_admission", _OWNER + ":missing"), self.db.reads)
        self.assertRaises(RunRefused, br.Slot, _BINDING, "pool", True, _POOL, None)
        self.assertRaises(RunRefused, br.Shape, "warm", "s1", 128, 20, 0, None)

    def test_replay_race_and_closure_under_another_grant(self) -> None:
        self.db.interleave = lambda: self.api.reserve(self.job, _MANAGED)
        receipt = self.api.reserve(self.job, _MANAGED)
        self.assertEqual(self.db.conflicts, 1)
        self.assertEqual(self.api.lookup(self.job.batch_id), receipt)
        self.assertEqual(self.counters(), (11, 1, self.job.body_bytes))
        self.api.reserve(self.pool, _POOL)
        self.api.issue(_BINDING, _BOOT, 1, 19)
        self.db.interleave = self.close
        self.assertRaises(RunRefused, self.check)
        self.assertEqual(self.db.conflicts, 2)
        self.assertEqual(self.check(self.pool, _POOL), 19)
        self.assertEqual(self.counters(), (112, 1, self.pool.body_bytes))

    def test_missing_or_changed_assignment(self) -> None:
        self.api.reserve(self.job, _MANAGED)
        self.api.issue(_BINDING, _BOOT, 1, 18)
        del self.db.rows[_ASSIGNMENT]
        self.assertRaises(RunRefused, self.check)
        self.assertRaises(RunRefused, self.api.classify)
        self.assertRaises(RunRefused, self.close)
        self.db.seed(_ASSIGNMENT, replace(_BINDING, run="other"))
        self.assertRaises(RunRefused, self.check)
        self.assertRaises(RunRefused, self.api.reserve, self.pool, _POOL)
        self.assertRaises(RunRefused, self.close)

    def test_clock_reversal(self) -> None:
        self.api.reserve(self.job, _MANAGED)
        self.api.issue(_BINDING, _BOOT, 1, 18)
        for lease, first in ((40, 18), (16, 16)):
            readings = iter((first, first - 1, first - 1))

            def now(tx: _Transaction, samples: Iterator[int] = readings) -> int:
                self.assertIn(_RUN, tx.reads)
                return next(samples)

            api = br.BatchRuns(self.db, "example", _OWNER, now)
            with self.subTest(lease=lease):
                self.assertRaises(RunRefused, self.check, lease=lease, api=api)

    def test_regression_across_conflict(self) -> None:
        self.now = 14

        def competing() -> None:
            self.api.reserve(self.pool, _POOL)
            self.now = 13

        self.db.interleave = competing
        self.assertRaises(RunRefused, self.api.reserve, self.job, _MANAGED)
        self.assertEqual(self.db.conflicts, 1)
        self.assertEqual(self.counters(), (101, 1, self.pool.body_bytes))

    def test_no_mixed_callbacks(self) -> None:
        self.api.reserve(self.job, _MANAGED)
        self.api.reserve(self.pool, _POOL)
        self.api.issue(_BINDING, _BOOT, 1, 18)
        other = br.BatchRuns(self.db, "example", _OWNER, lambda tx: self.now)
        before = self.db.rows.copy()

        def also_authorize(tx: _Transaction) -> bool:
            self.check(api=other)
            return True

        def also_close(tx: _Transaction) -> bool:
            self.close(self.pool, _POOL)
            return True

        def close_after_grant(tx: _Transaction, end: int) -> bool:
            self.close()
            return True

        self.assertRaises(RunRefused, self.close, record=also_authorize)
        self.assertRaises(RunRefused, self.close, record=also_close)
        self.assertRaises(RunRefused, self.check, record=close_after_grant)
        self.assertEqual(self.db.rows, before)
        self.assertEqual(self.check(), 18)

    def test_atomic_external_records(self) -> None:
        self.api.reserve(self.job, _MANAGED)
        self.api.issue(_BINDING, _BOOT, 1, 18)
        grant = ("grant", self.job.batch_id)
        terminal = ("terminal", self.job.batch_id)

        def commit(tx: _Transaction, end: int) -> bool:
            self.assertIn(_permit(), tx.reads)
            tx.writes[grant] = str(end)
            return True

        def delayed(tx: _Transaction, end: int) -> bool:
            commit(tx, end)
            self.now = end
            return True

        def finish(tx: _Transaction) -> bool:
            self.assertEqual(tx.before[grant], "16")
            self.assertNotIn(terminal, tx.before)
            tx.writes[terminal] = "done"
            return True

        self.assertRaises(RunRefused, self.check, lease=15, record=delayed)
        self.assertNotIn(grant, self.db.rows)
        self.assertEqual(self.check(lease=16, record=commit), 16)
        self.assertEqual(self.db.rows[grant], "16")
        self.api.halt(_BINDING)
        self.now = 41
        del self.db.rows[_POLICY]
        self.db.lose_response = True
        self.assertRaises(OSError, self.close, record=finish)
        self.assertEqual(self.db.rows[terminal], "done")
        self.assertTrue(self.close(record=finish).reservation.closed)
        self.assertEqual(self.counters(), (11, 0, 0))

    def test_reconcile_without_dispatch(self) -> None:
        self.api.reserve(self.pool, _POOL)
        self.api.halt(_BINDING)
        self.now = 41
        del self.db.rows[_POLICY]
        self.assertRaises(RunRefused, self.api.lookup, self.pool.batch_id)
        before = self.db.rows.copy()
        history = self.api.reconcile(_BINDING, self.pool.batch_id)
        self.assertEqual(history, br.History(self.pool, _POOL, False))
        self.assertEqual(self.db.rows, before)
        self.assertRaises(RunRefused, self.api.reconcile, _BINDING, self.job.batch_id)
        wrong = replace(_BINDING, generation=2)
        self.assertRaises(RunRefused, self.api.reconcile, wrong, self.pool.batch_id)
        self.close(history.job, history.shape)
        self.assertTrue(self.api.reconcile(_BINDING, self.pool.batch_id).closed)
        self.assertRaises(RunRefused, self.check, self.pool, _POOL)
        self.assertEqual(self.counters(), (101, 0, 0))

    def test_incomplete_callbacks_abort(self) -> None:
        self.api.reserve(self.job, _MANAGED)
        self.api.issue(_BINDING, _BOOT, 1, 18)
        before = self.db.rows.copy()

        def partial(tx: _Transaction) -> bool:
            tx.writes[("unfinished", self.job.batch_id)] = "partial"
            return False

        self.assertRaises(RunRefused, self.check, record=lambda tx, end: partial(tx))
        self.assertRaises(RunRefused, self.close, record=partial)
        self.assertEqual(self.db.rows, before)
        self.assertEqual(self.check(), 18)

    def check_pinned(
        self,
        job: Job | None = None,
        shape: br.Shape = _MANAGED,
        digest: str | None = "1" * 64,
        boot: str = _BOOT,
        seq: int = 1,
        api: br.BatchRuns | None = None,
        lease: int = 40,
        record: Callable[[_Transaction, int], bool] = lambda tx, end: True,
    ) -> int:
        return (api or self.api).authorize(
            job or self.job, shape, boot_id=boot, sequence=seq,
            lease_until=lease, record_grant=record, record_digest=digest,
        )

    def test_pinned_reserve_restart_recovery_and_authorize(self) -> None:
        digest = "1" * 64
        self.assertTrue(issubclass(br.PinnedAdmission, br.Admission))
        self.assertRaises(TypeError, br.PinnedAdmission, br.Reservation(self.job), _MANAGED)
        for bad in ("", "0" * 64, "A" * 64, "1" * 63, "1" * 65, "g" * 64, None, 123, True):
            with self.subTest(bad=bad):
                self.assertRaises(
                    RunRefused, br.PinnedAdmission, br.Reservation(self.job), _MANAGED, bad
                )
                self.assertRaises(
                    RunRefused, self.api.reserve_pinned, self.job, _MANAGED, record_digest=bad
                )
        self.assertRaises(
            RunRefused, br.PinnedAdmission, br.Reservation(self.pool), _POOL, digest
        )

        self.db.lose_response = True
        self.assertRaises(
            OSError, self.api.reserve_pinned, self.job, _MANAGED, record_digest=digest
        )
        self.assertEqual(self.counters(), (11, 1, self.job.body_bytes))
        raw = json.loads(self.db.rows[_batch(self.job)])
        self.assertEqual(raw["v"], 2)
        self.assertRaises(RunRefused, br._Record, **raw)
        self.assertEqual(raw["value"]["record_digest"], digest)
        self.assertRaises(RunRefused, br._decode, br.Admission, raw["value"])

        before = self.db.rows.copy()
        fresh = br.BatchRuns(self.db, "example", _OWNER, lambda tx: self.now)
        receipt = fresh.reserve_pinned(self.job, _MANAGED, record_digest=digest)
        self.assertIs(type(receipt), br.PinnedAdmission)
        self.assertEqual(receipt.reservation.job, self.job)
        self.assertEqual(receipt.shape, _MANAGED)
        self.assertEqual(receipt.record_digest, digest)
        self.assertEqual(self.db.rows, before)
        self.assertEqual(self.counters(), (11, 1, self.job.body_bytes))
        self.assertNotIn(_OWNER, repr(receipt))
        self.assertNotIn(digest, repr(receipt))

        recovered = fresh.recover_pinned(self.job, _MANAGED)
        self.assertEqual(recovered, receipt)
        self.assertIs(type(recovered), br.PinnedAdmission)
        self.assertEqual(self.db.rows, before)
        self.assertEqual(fresh.lookup(self.job.batch_id), receipt)

        self.now = 35
        self.assertEqual(fresh.recover_pinned(self.job, _MANAGED), receipt)
        self.assertRaises(
            RunRefused, fresh.reserve_pinned, self.job, _MANAGED, record_digest=digest
        )
        self.now = 10

        grant = ("grant", self.job.batch_id)

        def stage(tx: _Transaction, end: int) -> bool:
            tx.writes[grant] = str(end)
            return True

        self.assertRaises(RunRefused, self.check_pinned, digest=digest, record=stage)
        self.assertNotIn(grant, self.db.rows)
        self.api.issue(_BINDING, _BOOT, 1, 18)
        self.assertEqual(self.check_pinned(digest=digest, api=fresh, record=stage), 18)
        self.assertEqual(self.db.rows[grant], "18")

        self.now = 40
        self.assertRaises(RunRefused, fresh.recover_pinned, self.job, _MANAGED)
        self.assertRaises(RunRefused, self.check_pinned, digest=digest, api=fresh)

    def test_pinned_crossing_and_pool_refusal(self) -> None:
        digest = "1" * 64
        other_digest = "2" * 64
        self.api.issue(_BINDING, _BOOT, 1, 18)

        def refused(tx: _Transaction, end: int) -> bool:
            self.fail("refused authorization reached grant callback")

        unpinned = self.api.reserve(self.job, _MANAGED)
        self.assertIs(type(unpinned), br.Admission)
        raw = json.loads(self.db.rows[_batch(self.job)])
        self.assertEqual(set(raw["value"]), {"reservation", "shape"})
        self.assertRaises(
            RunRefused, self.api.reserve_pinned, self.job, _MANAGED, record_digest=digest
        )
        self.assertRaises(RunRefused, self.api.recover_pinned, self.job, _MANAGED)
        self.assertRaises(
            RunRefused, self.check_pinned, self.job, _MANAGED, digest, record=refused
        )
        self.assertEqual(self.check(), 18)

        shape2 = replace(_MANAGED, job="s2")
        job2 = _job(shape2, suffix="2")
        self.approve(job2, shape2)
        pinned = self.api.reserve_pinned(job2, shape2, record_digest=digest)
        self.assertIs(type(pinned), br.PinnedAdmission)
        self.assertRaises(RunRefused, self.api.reserve, job2, shape2)
        self.assertRaises(
            RunRefused, self.api.reserve_pinned, job2, shape2, record_digest=other_digest
        )
        self.assertRaises(RunRefused, self.check, job2, shape2, record=refused)
        self.assertRaises(
            RunRefused, self.check_pinned, job2, shape2, None, record=refused
        )
        self.assertRaises(
            RunRefused, self.check_pinned, job2, shape2, other_digest, record=refused
        )
        self.assertEqual(self.check_pinned(job2, shape2, digest), 18)
        self.assertEqual(
            self.counters(), (22, 2, self.job.body_bytes + job2.body_bytes)
        )

        self.assertRaises(
            RunRefused, self.api.reserve_pinned, self.pool, _POOL, record_digest=digest
        )
        self.assertRaises(RunRefused, self.api.recover_pinned, self.pool, _POOL)
        self.assertNotIn(_batch(self.pool), self.db.rows)
        self.api.reserve(self.pool, _POOL)
        self.assertRaises(
            RunRefused, self.api.reserve_pinned, self.pool, _POOL, record_digest=digest
        )
        self.assertRaises(RunRefused, self.api.recover_pinned, self.pool, _POOL)
        self.assertRaises(
            RunRefused, self.check_pinned, self.pool, _POOL, digest, record=refused
        )
        self.assertEqual(self.check(self.pool, _POOL), 18)
        self.assertEqual(
            self.counters(),
            (123, 3, self.job.body_bytes + job2.body_bytes + self.pool.body_bytes),
        )

    def test_pinned_changed_digest_race_and_wrong_work(self) -> None:
        digest_a = "1" * 64
        digest_b = "2" * 64
        self.api.issue(_BINDING, _BOOT, 1, 18)

        def refused(tx: _Transaction, end: int) -> bool:
            self.fail("refused authorization reached grant callback")

        self.db.interleave = lambda: self.api.reserve_pinned(
            self.job, _MANAGED, record_digest=digest_a
        )
        self.assertRaises(
            RunRefused, self.api.reserve_pinned, self.job, _MANAGED, record_digest=digest_b
        )
        self.assertEqual(self.db.conflicts, 1)
        self.assertEqual(self.counters(), (11, 1, self.job.body_bytes))
        self.assertEqual(self.api.recover_pinned(self.job, _MANAGED).record_digest, digest_a)

        shape2 = replace(_MANAGED, job="s2")
        job2 = _job(shape2, suffix="2")
        self.approve(job2, shape2)
        self.db.interleave = lambda: self.api.reserve_pinned(
            job2, shape2, record_digest=digest_a
        )
        raced = self.api.reserve_pinned(job2, shape2, record_digest=digest_a)
        self.assertEqual(self.db.conflicts, 2)
        self.assertEqual(raced.record_digest, digest_a)
        self.assertEqual(self.counters(), (22, 2, self.job.body_bytes + job2.body_bytes))

        for wrong_job, wrong_shape in (
            (replace(self.job, quantity=10), _MANAGED),
            (_job(suffix="9"), _MANAGED),
            (replace(self.job, binding=replace(_BINDING, generation=2)), _MANAGED),
            (self.job, replace(_MANAGED, phase="cool")),
            (self.job, shape2),
            (self.job, _POOL),
        ):
            with self.subTest(job=wrong_job.batch_id, shape=wrong_shape.job):
                self.assertRaises(RunRefused, self.api.recover_pinned, wrong_job, wrong_shape)
                self.assertRaises(
                    RunRefused, self.check_pinned, wrong_job, wrong_shape, digest_a,
                    record=refused,
                )

        for other_api in (
            br.BatchRuns(self.db, "different", _OWNER, lambda tx: self.now),
            br.BatchRuns(self.db, "example", "e" * 64, lambda tx: self.now),
        ):
            self.assertRaises(RunRefused, other_api.recover_pinned, self.job, _MANAGED)
            self.assertRaises(
                RunRefused, self.check_pinned, self.job, _MANAGED, digest_a,
                api=other_api, record=refused,
            )

        for bad in ("", "0" * 64, "A" * 64, "1" * 63, "1" * 65, 123, True):
            with self.subTest(bad=bad):
                self.assertRaises(
                    RunRefused, self.check_pinned, self.job, _MANAGED, bad, record=refused
                )

    def test_pinned_malformed_saved_and_missing_pin(self) -> None:
        digest = "1" * 64
        self.api.reserve_pinned(self.job, _MANAGED, record_digest=digest)
        self.api.reserve(self.pool, _POOL)
        self.api.issue(_BINDING, _BOOT, 1, 18)

        def refused_grant(tx: _Transaction, end: int) -> bool:
            self.fail("malformed record reached grant callback")

        def refused_close(tx: _Transaction) -> bool:
            self.fail("malformed record reached completion callback")

        saved_row = self.db.rows[_batch(self.job)]
        cases: list[tuple[str, str]] = []

        missing_pin = json.loads(saved_row)
        del missing_pin["value"]["record_digest"]
        cases.append(("missing_pin", json_body(missing_pin)))

        for bad in (None, "", "0" * 64, "A" * 64, "1" * 63, "1" * 65, 123, True):
            mutated = json.loads(saved_row)
            mutated["value"]["record_digest"] = bad
            cases.append((f"bad_digest_{bad!r}", json_body(mutated)))

        extra = json.loads(saved_row)
        extra["value"]["extra"] = 1
        cases.append(("extra_field", json_body(extra)))

        partial = json.loads(saved_row)
        del partial["value"]["shape"]
        cases.append(("missing_shape", json_body(partial)))

        for version in (1, 3, True, 2.0):
            wrong_v = json.loads(saved_row)
            wrong_v["v"] = version
            cases.append((f"wrong_v_{version!r}", json_body(wrong_v)))

        for label, raw in cases:
            with self.subTest(case=label):
                self.db.rows[_batch(self.job)] = raw
                self.assertRaises(RunRefused, self.api.recover_pinned, self.job, _MANAGED)
                self.assertRaises(
                    RunRefused, self.api.reserve_pinned, self.job, _MANAGED, record_digest=digest
                )
                self.assertRaises(
                    RunRefused, self.check_pinned, self.job, _MANAGED, digest,
                    record=refused_grant,
                )
                self.assertRaises(RunRefused, self.api.reserve, self.job, _MANAGED)
                self.assertRaises(RunRefused, self.check, record=refused_grant)
                self.assertRaises(RunRefused, self.api.lookup, self.job.batch_id)
                self.assertRaises(RunRefused, self.api.reconcile, _BINDING, self.job.batch_id)
                self.assertRaises(
                    RunRefused, self.close, self.job, _MANAGED, record=refused_close
                )
                self.db.rows[_batch(self.job)] = saved_row

        del self.db.rows[_batch(self.job)]
        self.assertRaises(RunRefused, self.api.recover_pinned, self.job, _MANAGED)
        self.assertRaises(
            RunRefused, self.check_pinned, self.job, _MANAGED, digest, record=refused_grant
        )
        self.db.rows[_batch(self.job)] = saved_row

        pool_saved = self.db.rows[_batch(self.pool)]
        pool_pinned = json.loads(pool_saved)
        pool_pinned["v"] = 2
        pool_pinned["value"]["record_digest"] = digest
        self.db.rows[_batch(self.pool)] = json_body(pool_pinned)
        self.assertRaises(RunRefused, self.api.lookup, self.pool.batch_id)
        self.assertRaises(RunRefused, self.api.reconcile, _BINDING, self.pool.batch_id)
        self.assertRaises(RunRefused, self.check, self.pool, _POOL, record=refused_grant)
        self.assertRaises(RunRefused, self.close, self.pool, _POOL, record=refused_close)
        self.db.rows[_batch(self.pool)] = pool_saved
        self.assertEqual(self.check_pinned(self.job, _MANAGED, digest), 18)

    def test_pinned_close_preserves_pin_and_stopped_refusal(self) -> None:
        digest = "1" * 64
        other_digest = "2" * 64
        shape2 = replace(_MANAGED, job="s2")
        job2 = _job(shape2, suffix="2")
        self.approve(job2, shape2)
        self.api.reserve_pinned(self.job, _MANAGED, record_digest=digest)
        self.api.reserve_pinned(job2, shape2, record_digest=other_digest)
        self.api.issue(_BINDING, _BOOT, 1, 18)

        def refused_grant(tx: _Transaction, end: int) -> bool:
            self.fail("refused authorization reached grant callback")

        def refused_close(tx: _Transaction) -> bool:
            self.fail("replay closure invoked completion callback")

        closed = self.close(self.job, _MANAGED)
        self.assertIs(type(closed), br.PinnedAdmission)
        self.assertTrue(closed.reservation.closed)
        self.assertEqual(closed.record_digest, digest)
        self.assertEqual(
            json.loads(self.db.rows[_batch(self.job)])["value"]["record_digest"], digest
        )
        replayed = self.close(self.job, _MANAGED, record=refused_close)
        self.assertEqual(replayed, closed)
        self.assertIs(type(replayed), br.PinnedAdmission)
        self.assertEqual(self.counters(), (22, 1, job2.body_bytes))
        self.assertRaises(RunRefused, self.api.recover_pinned, self.job, _MANAGED)
        self.assertRaises(
            RunRefused, self.api.reserve_pinned, self.job, _MANAGED, record_digest=digest
        )
        self.assertRaises(
            RunRefused, self.check_pinned, self.job, _MANAGED, digest, record=refused_grant
        )
        self.assertEqual(
            self.api.reconcile(_BINDING, self.job.batch_id),
            br.History(self.job, _MANAGED, True),
        )

        self.api.halt(_BINDING)
        self.assertRaises(RunRefused, self.api.recover_pinned, job2, shape2)
        self.assertRaises(
            RunRefused, self.api.reserve_pinned, job2, shape2, record_digest=other_digest
        )
        self.assertRaises(
            RunRefused, self.check_pinned, job2, shape2, other_digest, record=refused_grant
        )
        self.assertEqual(
            self.api.reconcile(_BINDING, job2.batch_id),
            br.History(job2, shape2, False),
        )

        del self.db.rows[_POLICY]
        self.db.lose_response = True
        self.assertRaises(OSError, self.close, job2, shape2)
        raw2 = json.loads(self.db.rows[_batch(job2)])["value"]
        self.assertIs(raw2["reservation"]["closed"], True)
        self.assertEqual(raw2["record_digest"], other_digest)
        self.assertEqual(self.counters(), (22, 0, 0))
        replayed2 = self.close(job2, shape2, record=refused_close)
        self.assertIs(type(replayed2), br.PinnedAdmission)
        self.assertTrue(replayed2.reservation.closed)
        self.assertEqual(replayed2.record_digest, other_digest)
        self.assertEqual(
            self.api.reconcile(_BINDING, job2.batch_id),
            br.History(job2, shape2, True),
        )
