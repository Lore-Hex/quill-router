"""Synthetic managed frame and per-item request digest tests."""

from __future__ import annotations

import hashlib
import json
import re
import tracemalloc
import unittest
from dataclasses import replace
from typing import Any

from trusted_router.services.batch_classification import Query
from trusted_router.services.batch_frame import _restricted_request_digest, restricted_digest
from trusted_router.services.batch_runs import Binding, Job, RunRefused
from trusted_router.storage_batch_runs import Shape

_OWNER = "1" * 64
_BATCH_ID = "batch_" + "a" * 32
_BOOT_ID = "b" * 32
_NONCE = "c" * 32
_MODEL = "trustedrouter/stand-in-chat"


class _SubBinding(Binding):
    pass


class _SubJob(Job):
    pass


class _SubShape(Shape):
    pass


class _SubQuery(Query):
    pass


class _SubStr(str):
    pass


class _SubInt(int):
    pass


def _create_size(slot: str, quantity: int, text_bytes: int, max_tokens: int) -> int:
    header = (
        '{"endpoint":"/v1/chat/completions",'
        f'"model":"{_MODEL}","requests":['
    )
    item_0 = (
        f'{{"custom_id":"trload-{slot}-0","body":'
        f'{{"messages":[{{"role":"user","content":""}}],"max_tokens":{max_tokens}}}}}'
    )
    extra = sum(max(0, quantity - bound) for bound in (10, 100, 1000, 10000))
    return len(header) + 2 + (quantity - 1) + quantity * (len(item_0) + text_bytes) + extra


def _reference_frame(job: Job, shape: Shape, create: Query) -> bytes:
    model_hash = hashlib.sha256(_MODEL.encode("ascii")).hexdigest()
    header = json.dumps(
        {
            "classification": "restricted",
            "owner": job.binding.api_key_lookup_hash,
            "workspace": job.binding.workspace_id,
            "boot": create.boot_id,
            "nonce": create.nonce,
            "expires": create.expires_at,
            "run": job.binding.run,
            "generation": job.binding.generation,
            "deadline": job.binding.work_deadline,
            "batch": job.batch_id,
            "kind": job.kind,
            "count": job.quantity,
            "endpoint": "/v1/chat/completions",
            "model_sha256": model_hash,
            "shape": {
                "Phase": shape.phase,
                "Job": shape.job,
                "TextBytes": shape.text_bytes,
                "MaxTokens": shape.max_tokens,
                "FinishSeconds": shape.finish_seconds,
                "MaxPrice": shape.max_price,
            },
        },
        separators=(",", ":"),
    ).encode("ascii")
    items: list[str] = []
    for index in range(job.quantity):
        head = (
            f"trload/1 run={job.binding.run} phase={shape.phase} "
            f"kind={job.kind} job={shape.job} item={index} pad="
        )
        content = head + ("x" * (shape.text_bytes - len(head)))
        body = json.dumps(
            {
                "max_tokens": shape.max_tokens,
                "messages": [{"role": "user", "content": content}],
                "model": _MODEL,
            },
            separators=(",", ":"),
        )
        items.append(f'{{"custom_id":"trload-{shape.job}-{index}","body":{body}}}')
    payload = (
        f'{{"api_key_lookup_hash":"{job.binding.api_key_lookup_hash}",'
        f'"requests":[{",".join(items)}]}}'
    ).encode("ascii")
    return b"\x00TRBI\x01" + len(header).to_bytes(2, "big") + header + payload


def _valid_inputs(
    *,
    workspace_id: str = "ws_test/1",
    owner: str = _OWNER,
    run: str = "run-1",
    generation: int = 7,
    work_deadline: int = 1_700_000_900,
    batch_id: str = _BATCH_ID,
    quantity: int = 2,
    phase: str = "steady",
    slot: str = "s1",
    text_bytes: int = 72,
    max_tokens: int = 16,
    boot_id: str = _BOOT_ID,
    nonce: str = _NONCE,
    expires_at: int = 1_700_000_030,
) -> tuple[Job, Shape, Query]:
    binding = Binding(
        workspace_id=workspace_id,
        api_key_lookup_hash=owner,
        run=run,
        generation=generation,
        work_deadline=work_deadline,
    )
    shape = Shape(
        phase=phase,
        job=slot,
        text_bytes=text_bytes,
        max_tokens=max_tokens,
        finish_seconds=0,
        max_price="",
    )
    job = Job(
        binding=binding,
        batch_id=batch_id,
        kind="managed",
        quantity=quantity,
        body_bytes=_create_size(slot, quantity, text_bytes, max_tokens),
    )
    create = Query(
        api_key_lookup_hash=owner,
        boot_id=boot_id,
        expires_at=expires_at,
        nonce=nonce,
        operation="create",
        v=1,
    )
    return job, shape, create


class ManagedRequestDigestTest(unittest.TestCase):
    def test_exact_gateway_wire(self) -> None:
        # Literal managed item from loadrun.TestHarnessBodies.
        job, shape, _ = _valid_inputs(
            run="sample-1", phase="exercise", slot="s8", text_bytes=96, max_tokens=22,
        )
        wire = (
            b'{"max_tokens":22,"messages":[{"role":"user","content":"trload/1 run=sample-1 '
            b'phase=exercise kind=managed job=s8 item=1 pad=xxxxxxxxxxxxxxxxxxxxxxxxxxxx"}],'
            b'"model":"trustedrouter/stand-in-chat","stream":true}'
        )
        expected = hashlib.sha256(wire).hexdigest()
        self.assertEqual(_restricted_request_digest(job, shape, 1), expected)
        self.assertEqual(
            _restricted_request_digest(job, shape, 0),
            hashlib.sha256(wire.replace(b"item=1", b"item=0")).hexdigest(),
        )
        # No permission or identity can be inferred from matching request bytes.
        other, _, _ = _valid_inputs(
            owner="2" * 64, batch_id="batch_" + "b" * 32, generation=17,
            run="sample-1", phase="exercise", slot="s8", text_bytes=96, max_tokens=22,
        )
        self.assertEqual(_restricted_request_digest(other, shape, 1), expected)

    def test_decimal_widths_and_padding_boundaries(self) -> None:
        for quantity, index, size in ((11, 9, 65), (11, 10, 65), (60, 59, 4160), (9, 8, 1 << 20)):
            job, shape, _ = _valid_inputs(quantity=quantity, text_bytes=size, max_tokens=1_000_000)
            head = f"trload/1 run=run-1 phase=steady kind=managed job=s1 item={index} pad="
            body = json.dumps(
                {
                    "max_tokens": 1_000_000,
                    "messages": [{"role": "user", "content": head.ljust(size, "x")}],
                    "model": _MODEL,
                    "stream": True,
                },
                separators=(",", ":"),
            ).encode("ascii")
            self.assertEqual(
                _restricted_request_digest(job, shape, index), hashlib.sha256(body).hexdigest()
            )

    def test_exact_position_and_complete_managed_schedule_required(self) -> None:
        job, shape, _ = _valid_inputs()
        positions: list[Any] = [-1, job.quantity, 1 << 64, True, False, 1.0, "1", None, _SubInt(1)]
        for index in positions:
            with self.assertRaises(RunRefused):
                _restricted_request_digest(job, shape, index)

        # Position zero must also fit a schedule with a valid final marker.
        tight, tight_shape, _ = _valid_inputs(quantity=11, text_bytes=64)
        too_many, _, _ = _valid_inputs(quantity=61)
        zero_owner, _, _ = _valid_inputs(owner="0" * 64)
        for bad_job, bad_shape in (
            (tight, tight_shape),
            (too_many, shape),
            (zero_owner, shape),
            (replace(job, body_bytes=job.body_bytes + 1), shape),
            (replace(job, quantity=10, body_bytes=10 << 20), replace(shape, text_bytes=1 << 20)),
            (replace(job, kind="pool", batch_id="batch_pool_" + "a" * 32), shape),
            (job, replace(shape, finish_seconds=60, max_price="10%")),
            (object.__new__(Job), shape),
            (job, object.__new__(Shape)),
            (replace(job, binding=object.__new__(Binding)), shape),
        ):
            with self.assertRaises(RunRefused):
                _restricted_request_digest(bad_job, bad_shape, 0)


class BatchFrameTest(unittest.TestCase):
    def test_shared_managed_fixture(self) -> None:
        # Same fixture as loadrun.TestJobRecords in the gateway.
        terms = _valid_inputs(
            workspace_id="example", owner="a" * 64, run="sample-1", generation=1, work_deadline=40,
            batch_id="batch_" + "b" * 32, phase="exercise", slot="s8", text_bytes=96,
            max_tokens=22, expires_at=15,
        )
        self.assertEqual(terms[0].body_bytes, 468)
        self.assertEqual(
            restricted_digest(*terms),
            "f750ac164f64a97a0d3ab3b668db9d55f0be542f071aa0e91711c3687073933e",
        )

    def test_exact_literal_wire_frame(self) -> None:
        create_body = (
            b'{"endpoint":"/v1/chat/completions","model":"trustedrouter/stand-in-chat",'
            b'"requests":['
            b'{"custom_id":"trload-s1-0","body":{"messages":[{"role":"user","content":'
            b'"trload/1 run=run-1 phase=steady kind=managed job=s1 item=0 pad=xxxxxxxxx"'
            b'}],"max_tokens":16}},'
            b'{"custom_id":"trload-s1-1","body":{"messages":[{"role":"user","content":'
            b'"trload/1 run=run-1 phase=steady kind=managed job=s1 item=1 pad=xxxxxxxxx"'
            b'}],"max_tokens":16}}'
            b"]}"
        )
        binding = Binding(
            workspace_id="ws_test/1",
            api_key_lookup_hash=_OWNER,
            run="run-1",
            generation=7,
            work_deadline=1_700_000_900,
        )
        shape = Shape(
            phase="steady",
            job="s1",
            text_bytes=72,
            max_tokens=16,
            finish_seconds=0,
            max_price="",
        )
        job = Job(
            binding=binding,
            batch_id=_BATCH_ID,
            kind="managed",
            quantity=2,
            body_bytes=len(create_body),
        )
        create = Query(
            api_key_lookup_hash=_OWNER,
            boot_id=_BOOT_ID,
            expires_at=1_700_000_030,
            nonce=_NONCE,
            operation="create",
            v=1,
        )

        model_sha256 = hashlib.sha256(b"trustedrouter/stand-in-chat").hexdigest()
        expected_header = (
            '{"classification":"restricted",'
            f'"owner":"{_OWNER}",'
            '"workspace":"ws_test/1",'
            f'"boot":"{_BOOT_ID}",'
            f'"nonce":"{_NONCE}",'
            '"expires":1700000030,'
            '"run":"run-1",'
            '"generation":7,'
            '"deadline":1700000900,'
            f'"batch":"{_BATCH_ID}",'
            '"kind":"managed",'
            '"count":2,'
            '"endpoint":"/v1/chat/completions",'
            f'"model_sha256":"{model_sha256}",'
            '"shape":{"Phase":"steady","Job":"s1","TextBytes":72,'
            '"MaxTokens":16,"FinishSeconds":0,"MaxPrice":""}}'
        ).encode("ascii")
        expected_input = (
            f'{{"api_key_lookup_hash":"{_OWNER}","requests":['
            '{"custom_id":"trload-s1-0","body":{"max_tokens":16,'
            '"messages":[{"role":"user","content":'
            '"trload/1 run=run-1 phase=steady kind=managed job=s1 item=0 pad=xxxxxxxxx"}],'
            '"model":"trustedrouter/stand-in-chat"}},'
            '{"custom_id":"trload-s1-1","body":{"max_tokens":16,'
            '"messages":[{"role":"user","content":'
            '"trload/1 run=run-1 phase=steady kind=managed job=s1 item=1 pad=xxxxxxxxx"}],'
            '"model":"trustedrouter/stand-in-chat"}}'
            "]}"
        ).encode("ascii")
        expected_frame = (
            b"\x00TRBI\x01"
            + len(expected_header).to_bytes(2, "big")
            + expected_header
            + expected_input
        )
        expected_digest = hashlib.sha256(expected_frame).hexdigest()

        actual = restricted_digest(job, shape, create)
        self.assertIs(type(actual), str)
        self.assertIsNotNone(re.fullmatch(r"[a-f0-9]{64}", actual))
        self.assertEqual(actual, expected_digest)
        self.assertEqual(restricted_digest(job, shape, create), expected_digest)

        # A new attempt with a fresh nonce or expiry must produce a distinct digest.
        retry_nonce = replace(create, nonce="d" * 32)
        retry_expiry = replace(create, expires_at=create.expires_at + 1)
        self.assertNotEqual(restricted_digest(job, shape, retry_nonce), actual)
        self.assertNotEqual(restricted_digest(job, shape, retry_expiry), actual)

    def test_quantity_and_extreme_valid_boundaries(self) -> None:
        cases: list[dict[str, Any]] = [
            dict(quantity=1, run="a", phase="p", slot="c1", text_bytes=64, max_tokens=2),
            dict(quantity=10, slot="s1", text_bytes=72, max_tokens=16),
            dict(quantity=11, slot="s1", text_bytes=72, max_tokens=16),
            dict(quantity=60, slot="c999999999", text_bytes=96, max_tokens=1_000_000),
            dict(
                workspace_id="A_b.c/d:e@f+g-0" + ("z" * 497),
                run="a" + ("b-" * 19) + "z",
                phase="p" + ("q-" * 15) + "9",
                generation=(1 << 64) - 1,
                work_deadline=253_402_300_799,
                expires_at=253_402_300_799,
                quantity=1,
                slot="s123456789",
                text_bytes=256,
                max_tokens=1_000_000,
            ),
            # Historical metadata: past timestamps down to 2 and equal to deadline are valid.
            dict(quantity=1, work_deadline=2, expires_at=2, text_bytes=64, run="a", phase="b"),
        ]
        for kwargs in cases:
            job, shape, create = _valid_inputs(**kwargs)
            expected = hashlib.sha256(_reference_frame(job, shape, create)).hexdigest()
            self.assertEqual(restricted_digest(job, shape, create), expected)

    def test_marker_space_and_size_boundaries(self) -> None:
        # For run="run-1", phase="steady", slot="s1", item=10 -> marker length is 64.
        marker_10 = "trload/1 run=run-1 phase=steady kind=managed job=s1 item=10 pad="
        job, shape, create = _valid_inputs(quantity=11, text_bytes=len(marker_10) + 1)
        expected = hashlib.sha256(_reference_frame(job, shape, create)).hexdigest()
        self.assertEqual(restricted_digest(job, shape, create), expected)

        # Zero pad bytes on the final item must fail.
        tight_job, tight_shape, tight_create = _valid_inputs(
            quantity=11, text_bytes=len(marker_10)
        )
        with self.assertRaises(RunRefused):
            restricted_digest(tight_job, tight_shape, tight_create)

        # Off-by-one body_bytes must fail.
        for delta in (-1, 1):
            base_job, base_shape, base_create = _valid_inputs()
            bad_job = replace(base_job, body_bytes=base_job.body_bytes + delta)
            with self.assertRaises(RunRefused):
                restricted_digest(bad_job, base_shape, base_create)

        # More than 60 items must fail even when Job accepts up to 50_000.
        over_job, over_shape, over_create = _valid_inputs(quantity=61)
        with self.assertRaises(RunRefused):
            restricted_digest(over_job, over_shape, over_create)

        # 10 items of 1 MiB exceed the 10 MiB createLimit once framing is added.
        base_job, _, big_create = _valid_inputs(quantity=1)
        big_shape = Shape("steady", "s1", 1 << 20, 16, 0, "")
        big_job = Job(base_job.binding, _BATCH_ID, "managed", 10, 10 << 20)
        with self.assertRaises(RunRefused):
            restricted_digest(big_job, big_shape, big_create)

    def test_rejects_unsupported_formats_and_cross_field_mismatches(self) -> None:
        job, shape, create = _valid_inputs()

        # Pool batch and Pool shape terms are unsupported.
        pool_shape = Shape("steady", "s1", 72, 16, 60, "10%")
        pool_job = Job(job.binding, "batch_pool_" + "a" * 32, "pool", 1, 500)
        with self.assertRaises(RunRefused):
            restricted_digest(pool_job, pool_shape, create)
        with self.assertRaises(RunRefused):
            restricted_digest(job, pool_shape, create)
        with self.assertRaises(RunRefused):
            restricted_digest(job, replace(shape, finish_seconds=1), create)
        with self.assertRaises(RunRefused):
            restricted_digest(job, replace(shape, max_price="10%"), create)

        # Only original create operation is allowed.
        with self.assertRaises(RunRefused):
            restricted_digest(job, shape, replace(create, operation="resume"))

        # Owner hash must match between binding and create query.
        other_owner = "2" * 64
        with self.assertRaises(RunRefused):
            restricted_digest(job, shape, replace(create, api_key_lookup_hash=other_owner))

        # Historical query expiry must be >= 2 and <= work_deadline.
        with self.assertRaises(RunRefused):
            restricted_digest(job, shape, replace(create, expires_at=1))
        with self.assertRaises(RunRefused):
            restricted_digest(
                job, shape, replace(create, expires_at=job.binding.work_deadline + 1)
            )

    def test_rejects_wrong_types_subclasses_and_incomplete_objects(self) -> None:
        job, shape, create = _valid_inputs()

        with self.assertRaises(RunRefused):
            restricted_digest(None, shape, create)  # type: ignore[arg-type]
        with self.assertRaises(RunRefused):
            restricted_digest(job, None, create)  # type: ignore[arg-type]
        with self.assertRaises(RunRefused):
            restricted_digest(job, shape, None)  # type: ignore[arg-type]

        sub_binding = _SubBinding(
            job.binding.workspace_id,
            job.binding.api_key_lookup_hash,
            job.binding.run,
            job.binding.generation,
            job.binding.work_deadline,
        )
        sub_job = _SubJob(job.binding, job.batch_id, job.kind, job.quantity, job.body_bytes)
        sub_shape = _SubShape(
            shape.phase, shape.job, shape.text_bytes, shape.max_tokens, 0, ""
        )
        sub_query = _SubQuery(
            create.api_key_lookup_hash,
            create.boot_id,
            create.expires_at,
            create.nonce,
            create.operation,
            create.v,
        )
        with self.assertRaises(RunRefused):
            restricted_digest(replace(job, binding=sub_binding), shape, create)
        with self.assertRaises(RunRefused):
            restricted_digest(sub_job, shape, create)
        with self.assertRaises(RunRefused):
            restricted_digest(job, sub_shape, create)
        with self.assertRaises(RunRefused):
            restricted_digest(job, shape, sub_query)
        with self.assertRaises(RunRefused):
            restricted_digest(object.__new__(Job), shape, create)
        with self.assertRaises(RunRefused):
            restricted_digest(job, object.__new__(Shape), create)
        with self.assertRaises(RunRefused):
            restricted_digest(job, shape, object.__new__(Query))
        with self.assertRaises(RunRefused):
            restricted_digest(replace(job, binding=object.__new__(Binding)), shape, create)

    def test_revalidates_post_init_mutations_and_rejects_bool_as_int(self) -> None:
        binding_mutations: list[tuple[str, object]] = [
            ("workspace_id", ""),
            ("workspace_id", "a" * 513),
            ("workspace_id", "ws\n"),
            ("workspace_id", 'ws"1'),
            ("workspace_id", _SubStr("ws_test/1")),
            ("api_key_lookup_hash", "A" * 64),
            ("api_key_lookup_hash", _SubStr(_OWNER)),
            ("run", "-bad"),
            ("run", "a" * 41),
            ("run", _SubStr("run-1")),
            ("generation", 0),
            ("generation", 1 << 64),
            ("generation", True),
            ("generation", _SubInt(7)),
            ("work_deadline", 1),
            ("work_deadline", 253_402_300_800),
            ("work_deadline", True),
        ]
        for attr, bad_value in binding_mutations:
            job, shape, create = _valid_inputs()
            object.__setattr__(job.binding, attr, bad_value)
            with self.assertRaises(RunRefused):
                restricted_digest(job, shape, create)
            with self.assertRaises(RunRefused):
                _restricted_request_digest(job, shape, 0)

        job_mutations: list[tuple[str, object]] = [
            ("binding", "not-a-binding"),
            ("kind", "pool"),
            ("kind", _SubStr("managed")),
            ("batch_id", "batch_" + "A" * 32),
            ("batch_id", "batch_pool_" + "a" * 32),
            ("batch_id", _SubStr(_BATCH_ID)),
            ("quantity", 0),
            ("quantity", 61),
            ("quantity", True),
            ("quantity", False),
            ("quantity", _SubInt(2)),
            ("body_bytes", 0),
            ("body_bytes", (10 << 20) + 1),
            ("body_bytes", True),
        ]
        for attr, bad_value in job_mutations:
            job, shape, create = _valid_inputs()
            object.__setattr__(job, attr, bad_value)
            with self.assertRaises(RunRefused):
                restricted_digest(job, shape, create)
            with self.assertRaises(RunRefused):
                _restricted_request_digest(job, shape, 0)

        shape_mutations: list[tuple[str, object]] = [
            ("phase", ""),
            ("phase", "-steady"),
            ("phase", "a" * 33),
            ("phase", _SubStr("steady")),
            ("job", "s0"),
            ("job", "x1"),
            ("job", "s1000000000"),
            ("job", _SubStr("s1")),
            ("text_bytes", 63),
            ("text_bytes", (1 << 20) + 1),
            ("text_bytes", True),
            ("max_tokens", 1),
            ("max_tokens", 1_000_001),
            ("max_tokens", True),
            ("finish_seconds", False),
            ("finish_seconds", True),
            ("finish_seconds", -1),
            ("finish_seconds", 1),
            ("max_price", "1%"),
            ("max_price", _SubStr("")),
        ]
        for attr, bad_value in shape_mutations:
            job, shape, create = _valid_inputs()
            object.__setattr__(shape, attr, bad_value)
            with self.assertRaises(RunRefused):
                restricted_digest(job, shape, create)
            with self.assertRaises(RunRefused):
                _restricted_request_digest(job, shape, 0)

        query_mutations: list[tuple[str, object]] = [
            ("v", 0),
            ("v", 2),
            ("v", True),
            ("v", _SubInt(1)),
            ("operation", "resume"),
            ("operation", _SubStr("create")),
            ("api_key_lookup_hash", "1" * 63),
            ("api_key_lookup_hash", _SubStr(_OWNER)),
            ("boot_id", "B" * 32),
            ("boot_id", _SubStr(_BOOT_ID)),
            ("nonce", "C" * 32),
            ("nonce", _SubStr(_NONCE)),
            ("expires_at", 0),
            ("expires_at", 1),
            ("expires_at", 253_402_300_800),
            ("expires_at", True),
        ]
        for attr, bad_value in query_mutations:
            job, shape, create = _valid_inputs()
            object.__setattr__(create, attr, bad_value)
            with self.assertRaises(RunRefused):
                restricted_digest(job, shape, create)

    def test_incremental_hashing_stays_below_single_item_allocation(self) -> None:
        # Verify exact digest at max 1 MiB text_bytes boundary.
        one_job, one_shape, one_create = _valid_inputs(quantity=1, text_bytes=1 << 20)
        one_expected = hashlib.sha256(
            _reference_frame(one_job, one_shape, one_create)
        ).hexdigest()
        self.assertEqual(restricted_digest(one_job, one_shape, one_create), one_expected)

        # Hash a >9 MiB batch without allocating the full payload or even one 1 MiB item.
        large_job, large_shape, large_create = _valid_inputs(quantity=9, text_bytes=1 << 20)
        was_tracing = tracemalloc.is_tracing()
        if not was_tracing:
            tracemalloc.start()
        try:
            # An existing tracer includes allocations from imports and collection.
            baseline, _ = tracemalloc.get_traced_memory()
            tracemalloc.reset_peak()
            digest = restricted_digest(large_job, large_shape, large_create)
            request_digest = _restricted_request_digest(large_job, large_shape, 8)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            if not was_tracing:
                tracemalloc.stop()

        self.assertIsNotNone(re.fullmatch(r"[a-f0-9]{64}", digest))
        self.assertIsNotNone(re.fullmatch(r"[a-f0-9]{64}", request_digest))
        self.assertLess(peak - baseline, large_shape.text_bytes)


if __name__ == "__main__":
    unittest.main()
