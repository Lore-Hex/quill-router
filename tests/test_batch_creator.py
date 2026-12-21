"""Synthetic tests for atomic restricted managed creation and confirmation."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import unittest
from collections.abc import Callable
from dataclasses import replace
from typing import Any
from unittest.mock import patch

from tests.test_batch_classification import (
    _HISTORY,
    _KEY,
    _LOOKUP,
    _MARKED,
    _ORDINARY,
    _RESERVED,
    _ROLE,
    _USER,
    _WORKSPACE,
    _WS,
)
from tests.test_storage_batch_runs import (
    _ASSIGNMENT,
    _BINDING,
    _BOOT,
    _LIMITS,
    _MANAGED,
    _OTHER,
    _OWNER,
    _POLICY,
    _POOL,
    _batch,
    _job,
    _permit,
    _run_id,
    _slot,
    _Store,
    _Transaction,
)
from trusted_router import sealed_ready
from trusted_router import storage_batch_runs as br
from trusted_router.sealed_budget import Budget, BudgetError
from trusted_router.sealed_ready import ReadyPlan
from trusted_router.services.batch_creator import confirm_admission, reserve_ready
from trusted_router.services.batch_runs import Binding, Job, Limits, RunRefused
from trusted_router.storage_codec import json_body
from trusted_router.storage_models import User

_ACCOUNT = _KEY[1]
_AUTHORITY = "d" * 64
_DIGEST = "1" * 64
_DIGEST_ALT = "2" * 64
_UNIT_MAX = 250


def _ts(seconds: int) -> dt.datetime:
    return dt.datetime.fromtimestamp(seconds, dt.UTC)


def _refs(count: int, prefix: str = "ref") -> tuple[str, ...]:
    return tuple(hashlib.sha256(f"{prefix}-{i}".encode()).hexdigest() for i in range(count))


def _const_resolver(value: Any) -> Callable[[Any, Job, br.Shape, str], Any]:
    def resolve(tx: Any, job: Job, shape: br.Shape, digest: str) -> Any:
        return value

    return resolve


def _const_confirm(value: Any) -> Callable[[_Transaction, ReadyPlan], Any]:
    def hook(tx: _Transaction, plan: ReadyPlan) -> Any:
        return value

    return hook


class _FakeParamTypes:
    STRING = "STRING"
    INT64 = "INT64"
    TIMESTAMP = "TIMESTAMP"
    BOOL = "BOOL"


def _budget_key(budget: Budget) -> tuple[str, str]:
    key = f"{budget.run_id}:{budget.authority}:{budget.owner}:{budget.per_item_maximum}"
    return "tr_sealed_budget", key


def _exposure_key(budget: Budget) -> tuple[str, str]:
    return "tr_sealed_exposure", f"{budget.owner}:{budget.batch}"


def _ready_key(owner: str, batch: str, ref: str) -> tuple[str, str]:
    return "tr_sealed_ready", f"{owner}:{batch}:{ref}"


def _is_utc(value: object) -> bool:
    return (
        isinstance(value, dt.datetime)
        and type(value) is dt.datetime
        and value.tzinfo is not None
        and value.utcoffset() == dt.timedelta(0)
    )


class _FakeSealedReady:
    """Transactional in-memory sealed_ready double sharing _Store rows."""

    def __init__(self, db_now: Callable[[], int], pt: Any) -> None:
        self.db_now = db_now
        self.pt = pt
        self.prepare_calls: list[tuple[ReadyPlan, dt.datetime, dt.datetime]] = []
        self.confirm_calls: list[tuple[ReadyPlan, dt.datetime, dt.datetime]] = []
        self.on_prepare: Callable[[_Transaction, ReadyPlan], None] | None = None
        self.on_confirm: Callable[[_Transaction, ReadyPlan], Any] | None = None

    def seed_budget(
        self,
        db: _Store,
        *,
        run_id: str,
        authority: str = _AUTHORITY,
        owner: str = _OWNER,
        per_item_maximum: int = _UNIT_MAX,
        limit_micro: int = 100_000,
        opens: int = 10,
        expires: int = 40,
        enabled: bool = True,
        held_micro: int = 0,
    ) -> tuple[str, str]:
        address = (
            "tr_sealed_budget",
            f"{run_id}:{authority}:{owner}:{per_item_maximum}",
        )
        db.rows[address] = json_body({
            "run_id": run_id,
            "authority": authority,
            "owner": owner,
            "per_item_maximum": per_item_maximum,
            "limit_micro": limit_micro,
            "held_micro": held_micro,
            "enabled": enabled,
            "opens": opens,
            "expires": expires,
        })
        return address

    def _valid_call(
        self,
        pt: Any,
        plan: ReadyPlan,
        valid_from: dt.datetime,
        valid_until: dt.datetime,
    ) -> bool:
        if pt is not self.pt or type(plan) is not ReadyPlan:
            return False
        if type(plan.budget) is not Budget or not plan.budget.valid():
            return False
        if not 1 <= plan.budget.count <= 60:
            return False
        if plan.budget.count * plan.budget.per_item_maximum > (1 << 53):
            return False
        if type(plan.workspace) is not str or not plan.workspace:
            return False
        if type(plan.account) is not str or not plan.account:
            return False
        if (
            type(plan.references) is not tuple
            or len(plan.references) != plan.budget.count
            or any(type(ref) is not str or not ref for ref in plan.references)
            or len(set(plan.references)) != len(plan.references)
        ):
            return False
        times = (
            plan.allow_from,
            plan.allow_until,
            plan.close_from,
            plan.assignment_until,
            valid_from,
            valid_until,
        )
        if not all(_is_utc(ts) for ts in times):
            return False
        if not plan.allow_from < plan.allow_until <= plan.close_from <= plan.assignment_until:
            return False
        delta = valid_until - valid_from
        if delta <= dt.timedelta(0) or delta > dt.timedelta(seconds=30):
            return False
        db_ts = _ts(self.db_now())
        return valid_from <= db_ts < valid_until and db_ts < plan.allow_until

    def prepare(
        self,
        tx: _Transaction,
        pt: Any,
        *,
        plan: ReadyPlan,
        valid_from: dt.datetime,
        valid_until: dt.datetime,
    ) -> None:
        self.prepare_calls.append((plan, valid_from, valid_until))
        if self.on_prepare is not None:
            self.on_prepare(tx, plan)
        if not self._valid_call(pt, plan, valid_from, valid_until):
            raise BudgetError("invalid sealed ready plan")
        budget = plan.budget
        exposure = budget.count * budget.per_item_maximum
        b_key = _budget_key(budget)
        tx.reads.add(b_key)
        raw_budget = tx.before.get(b_key)
        if raw_budget is None:
            raise BudgetError("missing budget")
        row = json.loads(raw_budget)
        now = self.db_now()
        if (
            row["enabled"] is not True
            or not row["opens"] <= now < row["expires"]
            or row["held_micro"] < 0
            or row["limit_micro"] - row["held_micro"] < exposure
        ):
            raise BudgetError("budget rejected")
        e_key = _exposure_key(budget)
        tx.reads.add(e_key)
        if e_key in tx.before or e_key in tx.writes:
            raise BudgetError("duplicate exposure")
        for ref in plan.references:
            r_key = _ready_key(budget.owner, budget.batch, ref)
            tx.reads.add(r_key)
            if r_key in tx.before or r_key in tx.writes:
                raise BudgetError("duplicate ready position")
        row["held_micro"] += exposure
        tx.writes[b_key] = json_body(row)
        tx.writes[e_key] = json_body({
            "owner": budget.owner,
            "batch": budget.batch,
            "run_id": budget.run_id,
            "authority": budget.authority,
            "count": budget.count,
            "per_item_maximum": budget.per_item_maximum,
        })
        payload = json_body({
            "workspace": plan.workspace,
            "account": plan.account,
            "allow_from": plan.allow_from.isoformat(),
            "allow_until": plan.allow_until.isoformat(),
            "close_from": plan.close_from.isoformat(),
            "assignment_until": plan.assignment_until.isoformat(),
        })
        for ref in plan.references:
            tx.writes[_ready_key(budget.owner, budget.batch, ref)] = payload

    def confirm_ready(
        self,
        tx: _Transaction,
        pt: Any,
        *,
        plan: ReadyPlan,
        valid_from: dt.datetime,
        valid_until: dt.datetime,
    ) -> Any:
        self.confirm_calls.append((plan, valid_from, valid_until))
        if self.on_confirm is not None:
            override = self.on_confirm(tx, plan)
            if override is not None:
                return override
        if not self._valid_call(pt, plan, valid_from, valid_until):
            return False
        budget = plan.budget
        exposure = budget.count * budget.per_item_maximum
        b_key = _budget_key(budget)
        e_key = _exposure_key(budget)
        tx.reads.add(b_key)
        tx.reads.add(e_key)
        raw_budget = tx.before.get(b_key)
        raw_exposure = tx.before.get(e_key)
        if raw_budget is None or raw_exposure is None:
            return False
        row = json.loads(raw_budget)
        now = self.db_now()
        if (
            row["enabled"] is not True
            or not row["opens"] <= now < row["expires"]
            or not exposure <= row["held_micro"] <= row["limit_micro"]
        ):
            return False
        exp = json.loads(raw_exposure)
        expected_exp = {
            "owner": budget.owner,
            "batch": budget.batch,
            "run_id": budget.run_id,
            "authority": budget.authority,
            "count": budget.count,
            "per_item_maximum": budget.per_item_maximum,
        }
        if exp != expected_exp:
            return False
        expected_ready = {
            "workspace": plan.workspace,
            "account": plan.account,
            "allow_from": plan.allow_from.isoformat(),
            "allow_until": plan.allow_until.isoformat(),
            "close_from": plan.close_from.isoformat(),
            "assignment_until": plan.assignment_until.isoformat(),
        }
        for ref in plan.references:
            r_key = _ready_key(budget.owner, budget.batch, ref)
            tx.reads.add(r_key)
            raw_ready = tx.before.get(r_key)
            if raw_ready is None or json.loads(raw_ready) != expected_ready:
                return False
        return True


class TestBatchCreator(unittest.TestCase):
    def setUp(self) -> None:
        self.db = _Store()
        self.now = 10
        self.db_time: int | None = None
        self.pt = _FakeParamTypes()
        self.ready = _FakeSealedReady(
            lambda: self.now if self.db_time is None else self.db_time,
            self.pt,
        )

        def execute(tx, sql, *, params, param_types):
            kind, name = params["kind"], params["id"]
            address = (kind, name)
            assert address in tx.reads and address not in tx.writes
            assert params["body"] and param_types["body"] == self.pt.STRING
            if kind == "batch_run_admission":
                assert sql.startswith("INSERT INTO tr_entities ") and address not in tx.before
                assert json.loads(params["body"])["v"] == 2
            else:
                assert kind in ("batch_run", "batch_run_slot")
                assert sql.startswith("UPDATE tr_entities ") and address in tx.before
                assert json.loads(params["body"])["v"] == 1
            tx.writes[address] = params["body"]
            return self.counts.get(kind, 1)

        self.counts: dict[str, Any] = {}
        dml = patch.object(_Transaction, "execute_update", execute)
        dml.start()
        self.addCleanup(dml.stop)
        p_prepare = patch.object(sealed_ready, "prepare", self.ready.prepare)
        p_confirm = patch.object(sealed_ready, "confirm_ready", self.ready.confirm_ready)
        p_prepare.start()
        p_confirm.start()
        self.addCleanup(p_prepare.stop)
        self.addCleanup(p_confirm.stop)

        self.job = _job()
        self.pool = _job(_POOL, "pool", 11)
        self.api = br.BatchRuns(self.db, _WS[1], _OWNER, lambda tx: self.now)
        self._seed_run()
        self.api.issue(_BINDING, _BOOT, 1, 20)

    def _seed_run(
        self,
        *,
        binding: Binding = _BINDING,
        starts_at: int = 10,
        submit_deadline: int = 30,
        limits: Limits = _LIMITS,
        permission_seconds: int = 10,
        unit_maximum: int = _UNIT_MAX,
        limit_micro: int = 100_000,
    ) -> None:
        owner = binding.api_key_lookup_hash
        expires = _ts(binding.work_deadline).isoformat()
        key = replace(
            _RESERVED,
            lookup_hash=owner,
            workspace_id=binding.workspace_id,
            expires_at=expires,
        )
        ws = replace(_MARKED, id=binding.workspace_id)
        history_id = hashlib.sha256(
            json_body([binding.workspace_id, binding.run, binding.generation]).encode()
        ).hexdigest()
        self.db.rows.update({
            ("api_key_lookup", owner): json_body({"key_id": _ACCOUNT}),
            _KEY: json_body(key),
            ("workspace", binding.workspace_id): json_body(ws),
            _USER: json_body(User(_USER[1], None)),
        })
        self.db.seed(("batch_run_binding", owner), binding)
        self.db.seed(("batch_run_history", history_id), br.WorkspaceHistory(binding))
        self.db.seed(
            ("batch_run_workspace", binding.workspace_id),
            br.WorkspaceRole(binding, True),
        )
        self.db.seed(
            ("batch_run_owner", owner),
            br.Policy(binding, starts_at, submit_deadline, limits, permission_seconds),
        )
        self.db.seed(
            ("batch_run", _run_id(binding)),
            br.RunState(
                binding,
                starts_at,
                submit_deadline,
                limits,
                permission_seconds=permission_seconds,
            ),
        )
        self.approve(replace(self.job, binding=binding), _MANAGED)
        self.ready.seed_budget(
            self.db,
            run_id=_run_id(binding),
            owner=owner,
            per_item_maximum=unit_maximum,
            limit_micro=limit_micro,
            opens=starts_at,
            expires=binding.work_deadline,
        )

    def approve(self, job: Job, shape: br.Shape) -> None:
        self.db.seed(
            _slot(shape, job.binding),
            br.Slot(job.binding, job.kind, job.quantity, shape, None),
        )

    def make_plan(
        self,
        job: Job | None = None,
        *,
        authority: str = _AUTHORITY,
        unit_maximum: int = _UNIT_MAX,
        account: str = _ACCOUNT,
        workspace: str | None = None,
        references: tuple[str, ...] | None = None,
        allow_from: dt.datetime | None = None,
        allow_until: dt.datetime | None = None,
        close_from: dt.datetime | None = None,
        assignment_until: dt.datetime | None = None,
    ) -> ReadyPlan:
        target = job or self.job
        budget = Budget(
            run_id=_run_id(target.binding),
            authority=authority,
            owner=target.binding.api_key_lookup_hash,
            batch=target.batch_id,
            count=target.quantity,
            per_item_maximum=unit_maximum,
        )
        return ReadyPlan(
            budget=budget,
            workspace=target.binding.workspace_id if workspace is None else workspace,
            account=account,
            references=_refs(target.quantity) if references is None else references,
            allow_from=_ts(10) if allow_from is None else allow_from,
            allow_until=_ts(35) if allow_until is None else allow_until,
            close_from=_ts(37) if close_from is None else close_from,
            assignment_until=(
                _ts(target.binding.work_deadline)
                if assignment_until is None
                else assignment_until
            ),
        )

    def resolver(
        self,
        plan: ReadyPlan | None = None,
        *,
        expected_digest: str = _DIGEST,
        calls: list[tuple[Any, Job, br.Shape, str]] | None = None,
    ) -> Callable[[Any, Job, br.Shape, str], ReadyPlan | None]:
        def resolve(tx: Any, job: Job, shape: br.Shape, digest: str) -> ReadyPlan | None:
            if calls is not None:
                calls.append((tx, job, shape, digest))
            if digest != expected_digest:
                return None
            return self.make_plan(job) if plan is None else plan

        return resolve

    def counters(self, binding: Binding = _BINDING) -> tuple[int, int, int]:
        run = json.loads(self.db.rows[("batch_run", _run_id(binding))])["value"]
        return (
            int(run["accepted_items"]),
            int(run["outstanding_jobs"]),
            int(run["outstanding_bytes"]),
        )

    def held_micro(self, budget: Budget) -> int:
        return int(json.loads(self.db.rows[_budget_key(budget)])["held_micro"])

    def test_refuse_before_reading_an_unrelated_permission(self) -> None:
        wrong = replace(self.job, binding=replace(_BINDING, generation=2))
        self.db.unavailable = _permit(_BOOT)
        with self.assertRaisesRegex(RunRefused, "wrong run"):
            reserve_ready(
                self.api, wrong, _MANAGED, record_digest=_DIGEST, boot_id=_BOOT,
                sequence=1, authority=_AUTHORITY, unit_maximum=_UNIT_MAX,
                resolve=self.resolver(self.make_plan()), pt=self.pt,
            )
        self.assertEqual(self.ready.prepare_calls, [])

    def test_refuse_expired_permission_before_resolving(self) -> None:
        self.now = 20
        before = self.db.rows.copy()
        with self.assertRaisesRegex(RunRefused, "permission expired"):
            reserve_ready(
                self.api, self.job, _MANAGED, record_digest=_DIGEST, boot_id=_BOOT,
                sequence=1, authority=_AUTHORITY, unit_maximum=_UNIT_MAX,
                resolve=lambda *_: self.fail("resolver ran with expired permission"), pt=self.pt,
            )
        self.assertEqual(self.db.rows, before)

    def test_permission_issued_at_submission_end_is_read_only(self) -> None:
        from trusted_router.services.batch_creator import _valid_window

        run = br.RunState(_BINDING, 10, 30, _LIMITS, permission_seconds=10)
        permit = br.Permission(_BINDING, _BOOT, 1, 30, 35)
        with self.assertRaisesRegex(RunRefused, "permission expired"):
            _valid_window(run, permit, sequence=1, for_create=True)
        self.assertEqual(_valid_window(run, permit, sequence=1, for_create=False), (30, 35))

    def test_entity_counts_are_exact(self) -> None:
        before = self.db.rows.copy()
        plan = self.make_plan()
        for kind in ("batch_run", "batch_run_slot", "batch_run_admission"):
            for count in (0, 2, True, None):
                with self.subTest(kind=kind, count=count):
                    self.counts = {kind: count}
                    with self.assertRaisesRegex(RunRefused, "admission .* incomplete"):
                        reserve_ready(
                            self.api, self.job, _MANAGED, record_digest=_DIGEST, boot_id=_BOOT,
                            sequence=1, authority=_AUTHORITY, unit_maximum=_UNIT_MAX,
                            resolve=self.resolver(plan), pt=self.pt,
                        )
                    self.assertEqual(self.db.rows, before)

    def test_reserve_ready_and_confirm_round_trip(self) -> None:
        calls: list[tuple[Any, Job, br.Shape, str]] = []
        plan = self.make_plan()
        receipt = reserve_ready(
            self.api,
            self.job,
            _MANAGED,
            record_digest=_DIGEST,
            boot_id=_BOOT,
            sequence=1,
            authority=_AUTHORITY,
            unit_maximum=_UNIT_MAX,
            resolve=self.resolver(plan, calls=calls),
            pt=self.pt,
        )
        self.assertIs(type(receipt), br.PinnedAdmission)
        self.assertEqual(receipt.reservation.job, self.job)
        self.assertEqual(receipt.shape, _MANAGED)
        self.assertEqual(receipt.record_digest, _DIGEST)
        self.assertNotIn(_OWNER, repr(receipt))
        self.assertNotIn(_DIGEST, repr(receipt))
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.counters(), (11, 1, self.job.body_bytes))
        self.assertEqual(self.held_micro(plan.budget), 11 * _UNIT_MAX)
        self.assertEqual(self.ready.prepare_calls, [(plan, _ts(10), _ts(20))])
        raw = json.loads(self.db.rows[_batch(self.job)])
        self.assertEqual(raw["v"], 2)
        self.assertEqual(raw["value"]["record_digest"], _DIGEST)
        for ref in plan.references:
            self.assertIn(_ready_key(_OWNER, self.job.batch_id, ref), self.db.rows)

        snapshot = self.db.rows.copy()
        confirmed = confirm_admission(
            self.api,
            self.job,
            _MANAGED,
            record_digest=_DIGEST,
            boot_id=_BOOT,
            sequence=1,
            authority=_AUTHORITY,
            unit_maximum=_UNIT_MAX,
            resolve=self.resolver(plan),
            pt=self.pt,
        )
        self.assertEqual(confirmed, receipt)
        self.assertEqual(self.db.rows, snapshot)
        self.assertEqual(self.ready.confirm_calls, [(plan, _ts(10), _ts(20))])
        self.assertEqual(self.api.recover_pinned(self.job, _MANAGED), receipt)
        self.assertEqual(self.api.lookup(self.job.batch_id), receipt)

    def test_lost_commit_response_refuses_retry_and_confirms(self) -> None:
        plan = self.make_plan()
        self.db.lose_response = True
        with self.assertRaises(OSError):
            reserve_ready(
                self.api,
                self.job,
                _MANAGED,
                record_digest=_DIGEST,
                boot_id=_BOOT,
                sequence=1,
                authority=_AUTHORITY,
                unit_maximum=_UNIT_MAX,
                resolve=self.resolver(plan),
                pt=self.pt,
            )
        self.assertEqual(self.counters(), (11, 1, self.job.body_bytes))
        self.assertEqual(self.held_micro(plan.budget), 11 * _UNIT_MAX)
        committed = self.db.rows.copy()
        prepare_count = len(self.ready.prepare_calls)

        def fail_resolve(*_: Any) -> ReadyPlan | None:
            self.fail("existing admission must refuse before resolver")

        for digest in (_DIGEST, _DIGEST_ALT):
            with self.subTest(digest=digest), self.assertRaises(RunRefused):
                reserve_ready(
                    self.api,
                    self.job,
                    _MANAGED,
                    record_digest=digest,
                    boot_id=_BOOT,
                    sequence=1,
                    authority=_AUTHORITY,
                    unit_maximum=_UNIT_MAX,
                    resolve=fail_resolve,
                    pt=self.pt,
                )
        self.assertEqual(len(self.ready.prepare_calls), prepare_count)
        self.assertEqual(self.db.rows, committed)

        fresh = br.BatchRuns(self.db, _WS[1], _OWNER, lambda tx: self.now)
        confirmed = confirm_admission(
            fresh,
            self.job,
            _MANAGED,
            record_digest=_DIGEST,
            boot_id=_BOOT,
            sequence=1,
            authority=_AUTHORITY,
            unit_maximum=_UNIT_MAX,
            resolve=self.resolver(plan),
            pt=self.pt,
        )
        self.assertEqual(confirmed.record_digest, _DIGEST)
        self.assertEqual(self.db.rows, committed)

        shape2 = replace(_MANAGED, job="s2")
        job2 = _job(shape2, suffix="2")
        self.approve(job2, shape2)
        plan2 = self.make_plan(job2, references=_refs(job2.quantity, "s2"))
        before_s2 = self.db.rows.copy()

        def fail_prepare(tx: _Transaction, p: ReadyPlan) -> None:
            raise BudgetError("insufficient budget")

        self.ready.on_prepare = fail_prepare
        with self.assertRaises(BudgetError):
            reserve_ready(
                self.api,
                job2,
                shape2,
                record_digest=_DIGEST_ALT,
                boot_id=_BOOT,
                sequence=1,
                authority=_AUTHORITY,
                unit_maximum=_UNIT_MAX,
                resolve=self.resolver(plan2, expected_digest=_DIGEST_ALT),
                pt=self.pt,
            )
        self.ready.on_prepare = None
        self.assertEqual(self.db.rows, before_s2)
        with self.assertRaises(RunRefused):
            confirm_admission(
                self.api,
                job2,
                shape2,
                record_digest=_DIGEST_ALT,
                boot_id=_BOOT,
                sequence=1,
                authority=_AUTHORITY,
                unit_maximum=_UNIT_MAX,
                resolve=self.resolver(plan2, expected_digest=_DIGEST_ALT),
                pt=self.pt,
            )
        second = reserve_ready(
            self.api,
            job2,
            shape2,
            record_digest=_DIGEST_ALT,
            boot_id=_BOOT,
            sequence=1,
            authority=_AUTHORITY,
            unit_maximum=_UNIT_MAX,
            resolve=self.resolver(plan2, expected_digest=_DIGEST_ALT),
            pt=self.pt,
        )
        self.assertEqual(second.record_digest, _DIGEST_ALT)
        self.assertEqual(self.counters(), (22, 2, self.job.body_bytes + job2.body_bytes))

    def test_no_repair_or_upgrade_existing_admissions(self) -> None:
        plan = self.make_plan()
        self.api.reserve(self.job, _MANAGED)
        before = self.db.rows.copy()
        for fn in (reserve_ready, confirm_admission):
            with self.subTest(case="unpinned", fn=fn.__name__), self.assertRaises(RunRefused):
                fn(
                    self.api,
                    self.job,
                    _MANAGED,
                    record_digest=_DIGEST,
                    boot_id=_BOOT,
                    sequence=1,
                    authority=_AUTHORITY,
                    unit_maximum=_UNIT_MAX,
                    resolve=self.resolver(plan),
                    pt=self.pt,
                )
        self.assertEqual(self.db.rows, before)
        self.assertEqual(self.ready.prepare_calls, [])
        self.assertEqual(self.ready.confirm_calls, [])

        shape2 = replace(_MANAGED, job="s2")
        job2 = _job(shape2, suffix="2")
        self.approve(job2, shape2)
        plan2 = self.make_plan(job2, references=_refs(job2.quantity, "s2"))
        self.api.reserve_pinned(job2, shape2, record_digest=_DIGEST)
        before2 = self.db.rows.copy()
        with self.assertRaises(RunRefused):
            reserve_ready(
                self.api,
                job2,
                shape2,
                record_digest=_DIGEST,
                boot_id=_BOOT,
                sequence=1,
                authority=_AUTHORITY,
                unit_maximum=_UNIT_MAX,
                resolve=self.resolver(plan2),
                pt=self.pt,
            )
        self.assertEqual(self.ready.prepare_calls, [])
        with self.assertRaises(RunRefused):
            confirm_admission(
                self.api,
                job2,
                shape2,
                record_digest=_DIGEST,
                boot_id=_BOOT,
                sequence=1,
                authority=_AUTHORITY,
                unit_maximum=_UNIT_MAX,
                resolve=self.resolver(plan2),
                pt=self.pt,
            )
        self.assertEqual(len(self.ready.confirm_calls), 1)
        self.assertEqual(self.db.rows, before2)

        shape3 = replace(_MANAGED, job="s3")
        job3 = _job(shape3, suffix="3")
        self.approve(job3, shape3)
        plan3 = self.make_plan(job3, references=_refs(job3.quantity, "s3"))
        reserve_ready(
            self.api,
            job3,
            shape3,
            record_digest=_DIGEST,
            boot_id=_BOOT,
            sequence=1,
            authority=_AUTHORITY,
            unit_maximum=_UNIT_MAX,
            resolve=self.resolver(plan3),
            pt=self.pt,
        )
        self.api.close(job3, shape3, record_completion=lambda tx: True)
        for fn in (reserve_ready, confirm_admission):
            with self.subTest(case="closed", fn=fn.__name__), self.assertRaises(RunRefused):
                fn(
                    self.api,
                    job3,
                    shape3,
                    record_digest=_DIGEST,
                    boot_id=_BOOT,
                    sequence=1,
                    authority=_AUTHORITY,
                    unit_maximum=_UNIT_MAX,
                    resolve=self.resolver(plan3),
                    pt=self.pt,
                )

        other_job = _job(shape3, suffix="4")
        with self.assertRaises(RunRefused):
            reserve_ready(
                self.api,
                other_job,
                shape3,
                record_digest=_DIGEST,
                boot_id=_BOOT,
                sequence=1,
                authority=_AUTHORITY,
                unit_maximum=_UNIT_MAX,
                resolve=self.resolver(self.make_plan(other_job)),
                pt=self.pt,
            )

        unapproved_shape = replace(_MANAGED, job="s8")
        unapproved_job = _job(unapproved_shape, suffix="8")
        with self.assertRaises(RunRefused):
            reserve_ready(
                self.api,
                unapproved_job,
                unapproved_shape,
                record_digest=_DIGEST,
                boot_id=_BOOT,
                sequence=1,
                authority=_AUTHORITY,
                unit_maximum=_UNIT_MAX,
                resolve=self.resolver(self.make_plan(unapproved_job)),
                pt=self.pt,
            )

    def test_retry_permission_and_deadlines(self) -> None:
        self.now = 29
        self.api.issue(_BINDING, _OTHER, 1, 35)
        plan = self.make_plan(allow_from=_ts(10), allow_until=_ts(36), close_from=_ts(38))
        receipt = reserve_ready(
            self.api,
            self.job,
            _MANAGED,
            record_digest=_DIGEST,
            boot_id=_OTHER,
            sequence=1,
            authority=_AUTHORITY,
            unit_maximum=_UNIT_MAX,
            resolve=self.resolver(plan),
            pt=self.pt,
        )
        self.assertEqual(self.ready.prepare_calls[-1], (plan, _ts(29), _ts(30)))

        self.now = 31
        shape2 = replace(_MANAGED, job="s2")
        job2 = _job(shape2, suffix="2")
        self.approve(job2, shape2)
        with self.assertRaises(RunRefused):
            reserve_ready(
                self.api,
                job2,
                shape2,
                record_digest=_DIGEST_ALT,
                boot_id=_OTHER,
                sequence=1,
                authority=_AUTHORITY,
                unit_maximum=_UNIT_MAX,
                resolve=self.resolver(self.make_plan(job2), expected_digest=_DIGEST_ALT),
                pt=self.pt,
            )

        confirmed = confirm_admission(
            self.api,
            self.job,
            _MANAGED,
            record_digest=_DIGEST,
            boot_id=_OTHER,
            sequence=1,
            authority=_AUTHORITY,
            unit_maximum=_UNIT_MAX,
            resolve=self.resolver(plan),
            pt=self.pt,
        )
        self.assertEqual(confirmed, receipt)
        self.assertEqual(self.ready.confirm_calls[-1], (plan, _ts(29), _ts(35)))

        self.now = 32
        self.api.issue(_BINDING, _OTHER, 2, 39)
        with self.assertRaises(RunRefused):
            confirm_admission(
                self.api,
                self.job,
                _MANAGED,
                record_digest=_DIGEST,
                boot_id=_OTHER,
                sequence=1,
                authority=_AUTHORITY,
                unit_maximum=_UNIT_MAX,
                resolve=self.resolver(plan),
                pt=self.pt,
            )
        self.assertEqual(
            confirm_admission(
                self.api,
                self.job,
                _MANAGED,
                record_digest=_DIGEST,
                boot_id=_OTHER,
                sequence=2,
                authority=_AUTHORITY,
                unit_maximum=_UNIT_MAX,
                resolve=self.resolver(plan),
                pt=self.pt,
            ),
            receipt,
        )
        self.assertEqual(self.ready.confirm_calls[-1], (plan, _ts(32), _ts(39)))

        boot3 = "e" * 32
        self.now = 35
        self.api.issue(_BINDING, boot3, 1, 40)
        self.assertEqual(
            confirm_admission(
                self.api,
                self.job,
                _MANAGED,
                record_digest=_DIGEST,
                boot_id=boot3,
                sequence=1,
                authority=_AUTHORITY,
                unit_maximum=_UNIT_MAX,
                resolve=self.resolver(plan),
                pt=self.pt,
            ),
            receipt,
        )
        self.assertEqual(self.ready.confirm_calls[-1], (plan, _ts(35), _ts(40)))

        self.now = 36
        with self.assertRaises(RunRefused):
            confirm_admission(
                self.api,
                self.job,
                _MANAGED,
                record_digest=_DIGEST,
                boot_id=boot3,
                sequence=1,
                authority=_AUTHORITY,
                unit_maximum=_UNIT_MAX,
                resolve=self.resolver(plan),
                pt=self.pt,
            )

    def test_thirty_second_permission_cap(self) -> None:
        long_binding = replace(_BINDING, work_deadline=120)
        long_job = replace(self.job, binding=long_binding)
        self.db.rows.clear()
        self._seed_run(
            binding=long_binding,
            starts_at=10,
            submit_deadline=100,
            permission_seconds=60,
        )
        self.now = 10
        self.api.issue(long_binding, _BOOT, 1, 70)
        plan = self.make_plan(
            long_job,
            allow_from=_ts(10),
            allow_until=_ts(100),
            close_from=_ts(110),
            assignment_until=_ts(120),
        )
        self.now = 39
        receipt = reserve_ready(
            self.api,
            long_job,
            _MANAGED,
            record_digest=_DIGEST,
            boot_id=_BOOT,
            sequence=1,
            authority=_AUTHORITY,
            unit_maximum=_UNIT_MAX,
            resolve=self.resolver(plan),
            pt=self.pt,
        )
        self.assertEqual(self.ready.prepare_calls[-1], (plan, _ts(10), _ts(40)))

        self.now = 40
        with self.assertRaises(RunRefused):
            confirm_admission(
                self.api,
                long_job,
                _MANAGED,
                record_digest=_DIGEST,
                boot_id=_BOOT,
                sequence=1,
                authority=_AUTHORITY,
                unit_maximum=_UNIT_MAX,
                resolve=self.resolver(plan),
                pt=self.pt,
            )

        self.api.issue(long_binding, _BOOT, 2, 95)
        self.assertEqual(
            confirm_admission(
                self.api,
                long_job,
                _MANAGED,
                record_digest=_DIGEST,
                boot_id=_BOOT,
                sequence=2,
                authority=_AUTHORITY,
                unit_maximum=_UNIT_MAX,
                resolve=self.resolver(plan),
                pt=self.pt,
            ),
            receipt,
        )
        self.assertEqual(self.ready.confirm_calls[-1], (plan, _ts(40), _ts(70)))

    def test_observed_times_before_after_and_clock_regression(self) -> None:
        # Keep the database observation inside the window so the final service clock must refuse.
        self.db_time = 10
        plan = self.make_plan(allow_from=_ts(10), allow_until=_ts(16), close_from=_ts(35))
        before = self.db.rows.copy()

        def expire_during_prepare(tx: _Transaction, p: ReadyPlan) -> None:
            self.now = 20

        self.ready.on_prepare = expire_during_prepare
        with self.assertRaises(RunRefused):
            reserve_ready(
                self.api,
                self.job,
                _MANAGED,
                record_digest=_DIGEST,
                boot_id=_BOOT,
                sequence=1,
                authority=_AUTHORITY,
                unit_maximum=_UNIT_MAX,
                resolve=self.resolver(plan),
                pt=self.pt,
            )
        self.assertEqual(self.db.rows, before)

        self.now = 10

        def cross_allow_until(tx: _Transaction, p: ReadyPlan) -> None:
            self.now = 16

        self.ready.on_prepare = cross_allow_until
        with self.assertRaises(RunRefused):
            reserve_ready(
                self.api,
                self.job,
                _MANAGED,
                record_digest=_DIGEST,
                boot_id=_BOOT,
                sequence=1,
                authority=_AUTHORITY,
                unit_maximum=_UNIT_MAX,
                resolve=self.resolver(plan),
                pt=self.pt,
            )
        self.ready.on_prepare = None
        self.assertEqual(self.db.rows, before)

        self.now = 10
        regressing = iter((12, 11))
        reg_api = br.BatchRuns(self.db, _WS[1], _OWNER, lambda tx: next(regressing))
        with self.assertRaises(RunRefused):
            reserve_ready(
                reg_api,
                self.job,
                _MANAGED,
                record_digest=_DIGEST,
                boot_id=_BOOT,
                sequence=1,
                authority=_AUTHORITY,
                unit_maximum=_UNIT_MAX,
                resolve=self.resolver(plan),
                pt=self.pt,
            )
        self.assertEqual(self.db.rows, before)

        samples = iter((10, 15))
        two_sample_api = br.BatchRuns(self.db, _WS[1], _OWNER, lambda tx: next(samples))
        receipt = reserve_ready(
            two_sample_api,
            self.job,
            _MANAGED,
            record_digest=_DIGEST,
            boot_id=_BOOT,
            sequence=1,
            authority=_AUTHORITY,
            unit_maximum=_UNIT_MAX,
            resolve=self.resolver(plan),
            pt=self.pt,
        )
        self.assertEqual(receipt.record_digest, _DIGEST)

        def expire_during_confirm(tx: _Transaction, p: ReadyPlan) -> Any:
            self.now = 16
            return None

        self.now = 10
        self.ready.on_confirm = expire_during_confirm
        with self.assertRaises(RunRefused):
            confirm_admission(
                self.api,
                self.job,
                _MANAGED,
                record_digest=_DIGEST,
                boot_id=_BOOT,
                sequence=1,
                authority=_AUTHORITY,
                unit_maximum=_UNIT_MAX,
                resolve=self.resolver(plan),
                pt=self.pt,
            )
        self.ready.on_confirm = None

        self.now = 12
        self.api.issue(_BINDING, _OTHER, 1, 20)
        self.now = 11
        with self.assertRaises(RunRefused):
            confirm_admission(
                self.api,
                self.job,
                _MANAGED,
                record_digest=_DIGEST,
                boot_id=_OTHER,
                sequence=1,
                authority=_AUTHORITY,
                unit_maximum=_UNIT_MAX,
                resolve=self.resolver(plan),
                pt=self.pt,
            )

    def test_conflicts_and_independent_revalidation(self) -> None:
        shape2 = replace(_MANAGED, job="s2")
        job2 = _job(shape2, suffix="2")
        self.approve(job2, shape2)
        plan1 = self.make_plan(self.job, references=_refs(self.job.quantity, "s1"))
        plan2 = self.make_plan(job2, references=_refs(job2.quantity, "s2"))

        resolve_calls: list[tuple[Any, Job, br.Shape, str]] = []
        self.db.interleave = lambda: reserve_ready(
            self.api,
            job2,
            shape2,
            record_digest=_DIGEST_ALT,
            boot_id=_BOOT,
            sequence=1,
            authority=_AUTHORITY,
            unit_maximum=_UNIT_MAX,
            resolve=self.resolver(plan2, expected_digest=_DIGEST_ALT),
            pt=self.pt,
        )
        receipt = reserve_ready(
            self.api,
            self.job,
            _MANAGED,
            record_digest=_DIGEST,
            boot_id=_BOOT,
            sequence=1,
            authority=_AUTHORITY,
            unit_maximum=_UNIT_MAX,
            resolve=self.resolver(plan1, calls=resolve_calls),
            pt=self.pt,
        )
        self.assertEqual(receipt.record_digest, _DIGEST)
        self.assertEqual(self.db.conflicts, 1)
        self.assertEqual(len(resolve_calls), 2)
        self.assertEqual(self.counters(), (22, 2, self.job.body_bytes + job2.body_bytes))
        self.assertEqual(self.held_micro(plan1.budget), 22 * _UNIT_MAX)

        shape3 = replace(_MANAGED, job="s3")
        job3 = _job(shape3, suffix="3")
        self.approve(job3, shape3)
        plan3 = self.make_plan(job3, references=_refs(job3.quantity, "s3"))
        self.db.interleave = lambda: reserve_ready(
            self.api,
            job3,
            shape3,
            record_digest=_DIGEST,
            boot_id=_BOOT,
            sequence=1,
            authority=_AUTHORITY,
            unit_maximum=_UNIT_MAX,
            resolve=self.resolver(plan3),
            pt=self.pt,
        )
        with self.assertRaises(RunRefused):
            reserve_ready(
                self.api,
                job3,
                shape3,
                record_digest=_DIGEST,
                boot_id=_BOOT,
                sequence=1,
                authority=_AUTHORITY,
                unit_maximum=_UNIT_MAX,
                resolve=self.resolver(plan3),
                pt=self.pt,
            )
        self.assertEqual(self.db.conflicts, 2)
        self.assertEqual(self.held_micro(plan1.budget), 33 * _UNIT_MAX)

        self.db.interleave = lambda: self.api.close(
            job3, shape3, record_completion=lambda tx: True
        )
        with self.assertRaises(RunRefused):
            confirm_admission(
                self.api,
                job3,
                shape3,
                record_digest=_DIGEST,
                boot_id=_BOOT,
                sequence=1,
                authority=_AUTHORITY,
                unit_maximum=_UNIT_MAX,
                resolve=self.resolver(plan3),
                pt=self.pt,
            )
        self.assertEqual(self.db.conflicts, 3)

        self.db.interleave = lambda: self.api.issue(_BINDING, _BOOT, 2, 20)
        with self.assertRaises(RunRefused):
            confirm_admission(
                self.api,
                self.job,
                _MANAGED,
                record_digest=_DIGEST,
                boot_id=_BOOT,
                sequence=1,
                authority=_AUTHORITY,
                unit_maximum=_UNIT_MAX,
                resolve=self.resolver(plan1),
                pt=self.pt,
            )
        self.assertEqual(self.db.conflicts, 4)

        self.db.interleave = lambda: self.api.halt(_BINDING)
        with self.assertRaises(RunRefused):
            confirm_admission(
                self.api,
                self.job,
                _MANAGED,
                record_digest=_DIGEST,
                boot_id=_BOOT,
                sequence=2,
                authority=_AUTHORITY,
                unit_maximum=_UNIT_MAX,
                resolve=self.resolver(plan1),
                pt=self.pt,
            )
        self.assertEqual(self.db.conflicts, 5)

    def test_identity_conflict_and_account_mismatch(self) -> None:
        plan = self.make_plan()
        base = self.db.rows.copy()
        rotated = replace(_RESERVED, hash="rotated-record")
        disabled_key = json_body(replace(_RESERVED, disabled=True))
        paused_ws = json_body(replace(_MARKED, billing_pause_causes=["manual"]))
        disabled_user = json_body(User(_USER[1], None, disabled=True))
        mutations: tuple[tuple[str, Callable[[], object]], ...] = (
            ("disabled_key", lambda: self.db.rows.update({_KEY: disabled_key})),
            ("paused_ws", lambda: self.db.rows.update({_WS: paused_ws})),
            ("disabled_user", lambda: self.db.rows.update({_USER: disabled_user})),
            (
                "rotated_account",
                lambda: self.db.rows.update({
                    _LOOKUP: json_body({"key_id": "rotated-record"}),
                    ("api_key", "rotated-record"): json_body(rotated),
                }),
            ),
        )
        for label, mutate in mutations:
            with self.subTest(case=label):
                self.db.rows = base.copy()
                self.db.interleave = mutate
                with self.assertRaises(RunRefused):
                    reserve_ready(
                        self.api,
                        self.job,
                        _MANAGED,
                        record_digest=_DIGEST,
                        boot_id=_BOOT,
                        sequence=1,
                        authority=_AUTHORITY,
                        unit_maximum=_UNIT_MAX,
                        resolve=self.resolver(plan),
                        pt=self.pt,
                    )
                self.assertNotIn(_batch(self.job), self.db.rows)

    def test_plan_validation_refusals_and_prestaging(self) -> None:
        base_plan = self.make_plan()
        budget = base_plan.budget
        before = self.db.rows.copy()
        non_utc = dt.timezone(dt.timedelta(hours=1))
        dup_refs = (base_plan.references[0],) * len(base_plan.references)
        bad_plans: list[tuple[str, Any]] = [
            ("none", None),
            ("not_plan", {"plan": True}),
            ("wrong_workspace", replace(base_plan, workspace="other")),
            ("wrong_account", replace(base_plan, account="other-record")),
            ("bad_budget_type", replace(base_plan, budget="bad")),
            ("wrong_run_id", replace(base_plan, budget=replace(budget, run_id="0" * 64))),
            ("wrong_authority", replace(base_plan, budget=replace(budget, authority="e" * 64))),
            ("wrong_owner", replace(base_plan, budget=replace(budget, owner="e" * 64))),
            ("wrong_batch", replace(base_plan, budget=replace(budget, batch="batch_" + "9" * 32))),
            ("wrong_count", replace(base_plan, budget=replace(budget, count=10))),
            (
                "wrong_unit_max",
                replace(base_plan, budget=replace(budget, per_item_maximum=_UNIT_MAX + 1)),
            ),
            ("list_refs", replace(base_plan, references=list(base_plan.references))),
            ("short_refs", replace(base_plan, references=base_plan.references[:-1])),
            ("empty_ref", replace(base_plan, references=("",) + base_plan.references[1:])),
            ("dup_ref", replace(base_plan, references=dup_refs)),
            ("naive_allow_from", replace(base_plan, allow_from=dt.datetime(1970, 1, 1, 0, 0, 10))),
            ("non_utc_allow_until", replace(base_plan, allow_until=_ts(35).astimezone(non_utc))),
            ("allow_from_ge_until", replace(base_plan, allow_from=_ts(20), allow_until=_ts(20))),
            ("close_before_allow", replace(base_plan, allow_until=_ts(35), close_from=_ts(34))),
            (
                "assign_before_close",
                replace(base_plan, close_from=_ts(38), assignment_until=_ts(37)),
            ),
            ("before_run_starts", replace(base_plan, allow_from=_ts(9))),
            ("after_work_deadline", replace(base_plan, assignment_until=_ts(41))),
            ("clock_at_allow_until", replace(base_plan, allow_from=_ts(10), allow_until=_ts(10))),
        ]
        for label, bad_plan in bad_plans:
            with self.subTest(case=label), self.assertRaises(RunRefused):
                reserve_ready(
                    self.api,
                    self.job,
                    _MANAGED,
                    record_digest=_DIGEST,
                    boot_id=_BOOT,
                    sequence=1,
                    authority=_AUTHORITY,
                    unit_maximum=_UNIT_MAX,
                    resolve=_const_resolver(bad_plan),
                    pt=self.pt,
                )
        self.assertEqual(self.ready.prepare_calls, [])
        self.assertEqual(self.db.rows, before)

        shape_one = replace(_MANAGED, job="s7")
        job_one = _job(shape_one, count=1, suffix="7")
        self.approve(job_one, shape_one)
        one_plan = self.make_plan(job_one, unit_maximum=1, references=_refs(1, "only"))
        self.assertTrue(one_plan.valid())
        for field_name in ("count", "per_item_maximum"):
            bool_plan = replace(
                one_plan,
                budget=replace(one_plan.budget, **{field_name: True}),
            )
            with self.subTest(bool_field=field_name), self.assertRaises(RunRefused):
                reserve_ready(
                    self.api,
                    job_one,
                    shape_one,
                    record_digest=_DIGEST,
                    boot_id=_BOOT,
                    sequence=1,
                    authority=_AUTHORITY,
                    unit_maximum=1,
                    resolve=_const_resolver(bool_plan),
                    pt=self.pt,
                )
        self.assertEqual(self.ready.prepare_calls, [])

        future_start = self.make_plan(allow_from=_ts(12), allow_until=_ts(35))
        receipt = reserve_ready(
            self.api,
            self.job,
            _MANAGED,
            record_digest=_DIGEST,
            boot_id=_BOOT,
            sequence=1,
            authority=_AUTHORITY,
            unit_maximum=_UNIT_MAX,
            resolve=self.resolver(future_start),
            pt=self.pt,
        )
        self.assertEqual(receipt.record_digest, _DIGEST)

    def test_input_validation_and_exact_bounds(self) -> None:
        self.db.reads.clear()
        plan = self.make_plan()

        class _SubRuns(br.BatchRuns):
            pass

        sub_runs = _SubRuns(self.db, _WS[1], _OWNER, lambda tx: self.now)
        bad_calls: list[tuple[str, dict[str, Any]]] = [
            ("bad_runs", {"runs": object()}),
            ("sub_runs", {"runs": sub_runs}),
            ("pool_job", {"job": self.pool, "shape": _POOL}),
            ("bad_job", {"job": "not-a-job"}),
            ("bad_shape", {"shape": "not-a-shape"}),
            ("wrong_size", {"job": replace(self.job, body_bytes=self.job.body_bytes + 1)}),
            ("zero_digest", {"record_digest": "0" * 64}),
            ("upper_digest", {"record_digest": "A" * 64}),
            ("short_digest", {"record_digest": "1" * 63}),
            ("bad_boot", {"boot_id": _BOOT.upper()}),
            ("zero_seq", {"sequence": 0}),
            ("bool_seq", {"sequence": True}),
            ("big_seq", {"sequence": 1 << 64}),
            ("bad_authority", {"authority": _AUTHORITY.upper()}),
            ("zero_unit", {"unit_maximum": 0}),
            ("bool_unit", {"unit_maximum": True}),
            ("overflow_total", {"unit_maximum": (1 << 53) // self.job.quantity + 1}),
            ("bad_resolve", {"resolve": None}),
        ]
        for label, overrides in bad_calls:
            kwargs: dict[str, Any] = {
                "runs": self.api,
                "job": self.job,
                "shape": _MANAGED,
                "record_digest": _DIGEST,
                "boot_id": _BOOT,
                "sequence": 1,
                "authority": _AUTHORITY,
                "unit_maximum": _UNIT_MAX,
                "resolve": self.resolver(plan),
                "pt": self.pt,
            } | overrides
            runs_arg = kwargs.pop("runs")
            job_arg = kwargs.pop("job")
            shape_arg = kwargs.pop("shape")
            for fn in (reserve_ready, confirm_admission):
                with self.subTest(case=label, fn=fn.__name__):
                    self.assertRaises(RunRefused, fn, runs_arg, job_arg, shape_arg, **kwargs)
        self.assertEqual(self.db.reads, set())

        shape61 = replace(_MANAGED, job="s61")
        job61 = _job(shape61, count=61, suffix="6")
        self.approve(job61, shape61)
        with self.assertRaises(RunRefused):
            reserve_ready(
                self.api,
                job61,
                shape61,
                record_digest=_DIGEST,
                boot_id=_BOOT,
                sequence=1,
                authority=_AUTHORITY,
                unit_maximum=1,
                resolve=self.resolver(self.make_plan(job61, unit_maximum=1)),
                pt=self.pt,
            )

        shape60 = replace(_MANAGED, job="s60")
        job60 = _job(shape60, count=60, suffix="5")
        self.approve(job60, shape60)
        self.ready.seed_budget(
            self.db,
            run_id=_run_id(_BINDING),
            per_item_maximum=1,
            limit_micro=100,
        )
        plan60 = self.make_plan(job60, unit_maximum=1, references=_refs(60, "m60"))
        self.assertEqual(
            reserve_ready(
                self.api,
                job60,
                shape60,
                record_digest=_DIGEST,
                boot_id=_BOOT,
                sequence=1,
                authority=_AUTHORITY,
                unit_maximum=1,
                resolve=self.resolver(plan60),
                pt=self.pt,
            ).reservation.job,
            job60,
        )

        shape1 = replace(_MANAGED, job="s9")
        job1 = _job(shape1, count=1, suffix="9")
        self.approve(job1, shape1)
        max_unit = 1 << 53
        self.ready.seed_budget(
            self.db,
            run_id=_run_id(_BINDING),
            per_item_maximum=max_unit,
            limit_micro=max_unit,
        )
        plan_max = self.make_plan(job1, unit_maximum=max_unit, references=_refs(1, "max"))
        self.assertEqual(
            reserve_ready(
                self.api,
                job1,
                shape1,
                record_digest=_DIGEST_ALT,
                boot_id=_BOOT,
                sequence=1,
                authority=_AUTHORITY,
                unit_maximum=max_unit,
                resolve=self.resolver(plan_max, expected_digest=_DIGEST_ALT),
                pt=self.pt,
            ).reservation.job,
            job1,
        )

    def test_exceptions_nested_ops_non_bool_confirm_and_no_reclassification(self) -> None:
        plan = self.make_plan()
        before = self.db.rows.copy()

        def boom(*_: Any) -> ReadyPlan | None:
            raise RuntimeError("resolver boom")

        with self.assertRaises(RuntimeError):
            reserve_ready(
                self.api,
                self.job,
                _MANAGED,
                record_digest=_DIGEST,
                boot_id=_BOOT,
                sequence=1,
                authority=_AUTHORITY,
                unit_maximum=_UNIT_MAX,
                resolve=boom,
                pt=self.pt,
            )
        self.assertEqual(self.db.rows, before)

        def nested_in_resolve(tx: Any, j: Job, s: br.Shape, d: str) -> ReadyPlan | None:
            self.api.classify()
            return plan

        with self.assertRaises(RunRefused):
            reserve_ready(
                self.api,
                self.job,
                _MANAGED,
                record_digest=_DIGEST,
                boot_id=_BOOT,
                sequence=1,
                authority=_AUTHORITY,
                unit_maximum=_UNIT_MAX,
                resolve=nested_in_resolve,
                pt=self.pt,
            )
        self.assertEqual(self.db.rows, before)

        self.db_time = 25
        with self.assertRaises(BudgetError):
            reserve_ready(
                self.api,
                self.job,
                _MANAGED,
                record_digest=_DIGEST,
                boot_id=_BOOT,
                sequence=1,
                authority=_AUTHORITY,
                unit_maximum=_UNIT_MAX,
                resolve=self.resolver(plan),
                pt=self.pt,
            )
        self.db_time = None
        self.assertEqual(self.db.rows, before)

        reserve_ready(
            self.api,
            self.job,
            _MANAGED,
            record_digest=_DIGEST,
            boot_id=_BOOT,
            sequence=1,
            authority=_AUTHORITY,
            unit_maximum=_UNIT_MAX,
            resolve=self.resolver(plan),
            pt=self.pt,
        )

        for non_true in (False, 1, "true", [True]):
            self.ready.on_confirm = _const_confirm(non_true)
            with self.subTest(value=non_true), self.assertRaises(RunRefused):
                confirm_admission(
                    self.api,
                    self.job,
                    _MANAGED,
                    record_digest=_DIGEST,
                    boot_id=_BOOT,
                    sequence=1,
                    authority=_AUTHORITY,
                    unit_maximum=_UNIT_MAX,
                    resolve=self.resolver(plan),
                    pt=self.pt,
                )
        self.ready.on_confirm = None

        def confirm_boom(tx: _Transaction, p: ReadyPlan) -> Any:
            raise OSError("spanner read failed")

        self.ready.on_confirm = confirm_boom
        with self.assertRaises(OSError):
            confirm_admission(
                self.api,
                self.job,
                _MANAGED,
                record_digest=_DIGEST,
                boot_id=_BOOT,
                sequence=1,
                authority=_AUTHORITY,
                unit_maximum=_UNIT_MAX,
                resolve=self.resolver(plan),
                pt=self.pt,
            )
        self.ready.on_confirm = None

        def nested_in_confirm(tx: _Transaction, p: ReadyPlan) -> Any:
            self.api.lookup(self.job.batch_id)
            return True

        self.ready.on_confirm = nested_in_confirm
        with self.assertRaises(RunRefused):
            confirm_admission(
                self.api,
                self.job,
                _MANAGED,
                record_digest=_DIGEST,
                boot_id=_BOOT,
                sequence=1,
                authority=_AUTHORITY,
                unit_maximum=_UNIT_MAX,
                resolve=self.resolver(plan),
                pt=self.pt,
            )
        self.ready.on_confirm = None

        wrong_owner = br.BatchRuns(self.db, _WS[1], "e" * 64, lambda tx: self.now)
        wrong_ws = br.BatchRuns(self.db, "different", _OWNER, lambda tx: self.now)
        for bad_api in (wrong_owner, wrong_ws):
            for fn in (reserve_ready, confirm_admission):
                with self.assertRaises(RunRefused):
                    fn(
                        bad_api,
                        self.job,
                        _MANAGED,
                        record_digest=_DIGEST,
                        boot_id=_BOOT,
                        sequence=1,
                        authority=_AUTHORITY,
                        unit_maximum=_UNIT_MAX,
                        resolve=self.resolver(plan),
                        pt=self.pt,
                    )

        self.db.rows[_KEY] = json_body(_ORDINARY)
        self.db.rows[_WS] = json_body(_WORKSPACE)
        for addr in (_ASSIGNMENT, _ROLE, _HISTORY, _POLICY):
            self.db.rows.pop(addr, None)
        for fn in (reserve_ready, confirm_admission):
            with self.subTest(ordinary=fn.__name__), self.assertRaises(RunRefused):
                fn(
                    self.api,
                    self.job,
                    _MANAGED,
                    record_digest=_DIGEST,
                    boot_id=_BOOT,
                    sequence=1,
                    authority=_AUTHORITY,
                    unit_maximum=_UNIT_MAX,
                    resolve=self.resolver(plan),
                    pt=self.pt,
                )
