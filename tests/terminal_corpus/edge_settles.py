"""Turn every async-v1 terminal corpus case into an edge settle vector.

Reuses scripts/fastpath/edge_settle_vectors.py so each case runs through the
same patched Python async_settle_handler.handle harness that builds
fastpath/testdata/edge_settles_v1.json. Every corpus case is either emitted as
an ask or refusal vector or counted under a named left-out reason, so no case
disappears silently.
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from scripts.fastpath import async_settle_vectors, edge_settle_vectors
from tests.terminal_corpus import async_v1
from tests.terminal_corpus.async_v1_fixtures import (
    SUPPORTED_SETTINGS_FIELDS,
    AsyncV1Case,
    make_settings,
)
from trusted_router import billing_snapshot as billing
from trusted_router.async_settle_ticket import verify_lookup_ticket
from trusted_router.catalog_data import Model, ModelEndpoint
from trusted_router.services import async_settle_handler
from trusted_router.stage_d import frozen_pricing_text
from trusted_router.storage_models import GatewayAuthorization, generation_id_for_authorization
from trusted_router.types import UsageType

# Cases whose Settings refuse admission before or after reading the row on a
# policy knob that edge_settles_v1.json's rules object does not carry.
LEFT_OUT_REASONS: frozenset[str] = frozenset({
    "admission_disabled",
    "workspace_not_admitted",
})


class _LeftOutCase(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class CorpusEdgeSettles:
    """Built edge settle vectors and per-reason accounting for the async-v1 corpus."""

    total: int
    vectors: tuple[dict[str, Any], ...]
    ask_count: int
    refusal_counts: dict[str, int]
    left_out: dict[str, tuple[str, ...]]

    @property
    def left_out_counts(self) -> dict[str, int]:
        return {reason: len(tags) for reason, tags in self.left_out.items()}

    @property
    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {"ask": self.ask_count}
        for reason, count in sorted(self.refusal_counts.items()):
            out[f"refusal:{reason}"] = count
        for reason, tags in sorted(self.left_out.items()):
            out[f"left_out:{reason}"] = len(tags)
        return out


def _case_row(
    case: AsyncV1Case,
    parsed: async_settle_handler.Input,
    claims: Any,
) -> dict[str, Any]:
    first = parsed.snapshot.candidates[0]
    req = case.authorization_requirement
    try:
        eval_charge = billing.evaluate(
            parsed.snapshot, parsed.terminal.selected_endpoint, parsed.raw, parsed.observed,
        ).charge_micro
    except (ValueError, OverflowError):
        eval_charge = parsed.terminal.charge_micro
    if req.hold_relation == "under":
        estimated = eval_charge + 1
    elif req.hold_relation == "over":
        estimated = max(eval_charge - 1, 0)
    elif req.hold_relation == "at":
        estimated = eval_charge
    else:
        estimated = max(eval_charge, 1)

    created_dt = dt.datetime.fromtimestamp(async_v1.NOW - req.created_at_offset_seconds, tz=dt.UTC)
    created_at = created_dt.isoformat().replace("+00:00", "Z")
    end_of_life = (created_dt + dt.timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    idem_key = f"idem-{claims.authorization_id}"
    auth = GatewayAuthorization(
        id=claims.authorization_id,
        workspace_id=claims.workspace_id,
        key_hash=claims.key_id,
        model_id=first.model_id,
        provider=first.provider,
        usage_type=UsageType.CREDITS,
        estimated_microdollars=estimated,
        credit_reservation_id=claims.reservation_id,
        created_at=created_at,
        requested_model_id=None,
        candidate_model_ids=[c.model_id for c in parsed.snapshot.candidates],
        region=claims.journal_region,
        endpoint_id=first.endpoint_id,
        candidate_endpoint_ids=[c.endpoint_id for c in parsed.snapshot.candidates],
        idempotency_key=idem_key,
        idempotency_fingerprint=edge_settle_vectors._fingerprint(
            claims.workspace_id, claims.key_id, idem_key, first.model_id,
        ),
        invocation_nonce=claims.invocation_nonce,
        app_id=req.app_id,
        tags=dict(req.tags),
        stage_d_boot_kid=edge_settle_vectors.BOOT_KID,
        stage_d_reason="ok",
        stage_d_prompt_tokens=40,
        stage_d_max_output_tokens=30,
        pricing_snapshot=frozen_pricing_text(parsed.snapshot.model_dump(mode="json")),
        fastpath_envelope=edge_settle_vectors.ENVELOPE,
        fastpath_end_of_life=end_of_life,
        heartbeat_seq=0,
        lease_mark="settle",
        lease_id=edge_settle_vectors.LEASE_ID,
    )
    return edge_settle_vectors._db_row_from_auth(auth)


def _build_one(case: AsyncV1Case) -> dict[str, Any]:
    raw_bytes = case.wire_bytes()
    parsed = async_settle_handler.parse(raw_bytes)
    fx = case.fixture
    rt = fx.build_runtime()
    cfg = make_settings(
        **{name: getattr(fx, name) for name in SUPPORTED_SETTINGS_FIELDS},
        fastpath_full_record=True,
        fastpath_marked_settles=True,
        settle_outbox_enabled=True,
    )
    claims = verify_lookup_ticket(parsed.ticket, rt.ticket_keys, async_v1.NOW)
    db_row = _case_row(case, parsed, claims)
    selected = next(
        (c for c in parsed.snapshot.candidates if c.endpoint_id == parsed.terminal.selected_endpoint),
        None,
    )
    settle_facts = {
        "authorization_id": claims.authorization_id,
        "generation_id": generation_id_for_authorization(claims.authorization_id),
        "workspace_id": claims.workspace_id,
        "key_hash": claims.key_id,
        "reservation_id": claims.reservation_id,
        "invocation_nonce": claims.invocation_nonce,
        "endpoint": selected.endpoint_id if selected is not None else "",
        "model": selected.model_id if selected is not None else "",
        "provider": selected.provider if selected is not None else "",
        "route_type": claims.route_type,
        "streamed": claims.streamed,
        "usage": parsed.terminal.usage.model_dump(),
        "charge": parsed.terminal.charge_micro,
        "payload_hash": billing.canonical_hash(parsed.terminal),
        "expires": int(claims.exp),
    }

    req = case.authorization_requirement
    live_models: dict[str, Model] | None = {} if req.endpoint_lifecycle == "retired" else None
    live_endpoints: dict[str, ModelEndpoint] | None = None
    if req.endpoint_lifecycle == "retired":
        live_endpoints = {}
    elif req.endpoint_lifecycle == "repriced":
        assert req.repriced_prompt_price is not None
        assert req.repriced_completion_price is not None
        live_endpoints = {
            c.endpoint_id: edge_settle_vectors._endpoint(
                c.model_id,
                c.provider,
                prompt_rate=req.repriced_prompt_price,
                completion_rate=req.repriced_completion_price,
            )
            for c in parsed.snapshot.candidates
        }

    def classify_refusal(
        name: str,
        trace: dict[str, Any],
        status_code: int,
        resp_body: dict[str, Any] | None,
        exc: HTTPException | None,
    ) -> tuple[str, str]:
        if (
            status_code == 200
            and isinstance(resp_body, dict)
            and isinstance(resp_body.get("data"), dict)
            and isinstance(resp_body["data"].get("acceptance"), dict)
            and resp_body["data"]["acceptance"].get("status") == "sync_required"
        ):
            sync_reason = resp_body["data"].get("reason")
            if sync_reason == "disabled" and not trace.get("row_read"):
                raise _LeftOutCase("admission_disabled")
            if sync_reason == "not_eligible" and trace.get("row_read"):
                raise _LeftOutCase("workspace_not_admitted")

        stage = edge_settle_vectors._observed_refusal_stage(name, trace, status_code, resp_body)
        owner = edge_settle_vectors._observed_refusal_rule_owner(name, trace, stage)
        if stage == "parse":
            return "body", f"{owner}:parse"
        if stage == "verify":
            assert exc is not None
            reason = async_settle_vectors._classify_verify_failure(
                parsed, rt.ticket_keys, async_v1.NOW, exc,
            )
            return reason, f"{owner}:{reason}"
        if stage == "exclusion":
            return "excluded", f"{owner}:{trace.get('excluded', 'excluded')}"
        if stage == "decide_off":
            return "decide_off", f"{owner}:decide_route_disabled"
        if stage == "price":
            assert exc is not None
            reason = async_settle_vectors._classify_price_failure(parsed, exc)
            return reason, f"{owner}:{reason}"
        if stage == "intent":
            return "body", f"{owner}:intent"
        if stage == "ticket_expired":
            return "ticket_expired", f"{owner}:ticket_expired"
        if stage == "verify_ticket":
            if claims.epoch != rt.epoch:
                reason = "ticket_epoch"
            elif claims.journal_region != rt.effective_journal_region:
                reason = "journal_region"
            else:
                reason = "ticket_audience"
            return reason, f"{owner}:{reason}"
        if stage == "unmarked":
            return "not_marked", f"{owner}:unmarked"
        if stage == "read_row":
            return "not_as_written", f"{owner}:row_not_as_written"
        if stage == "ticketed_row":
            return "not_the_tickets", f"{owner}:ticketed_row"
        if stage == "let_in":
            return "not_let_in", f"{owner}:let_in"
        if stage == "settled":
            return "settled", f"{owner}:settled"
        if stage == "record":
            if status_code == 200:
                return "record_too_large", f"{owner}:record_too_large"
            return "unrecordable", f"{owner}:unrecordable"
        raise AssertionError(f"{name}: unhandled refusal stage {stage!r}")

    return edge_settle_vectors._run_case(
        case.tag,
        db_row=db_row,
        snapshot=parsed.snapshot,
        live_models=live_models,
        live_endpoints=live_endpoints,
        cfg=cfg,
        rt=rt,
        now=async_v1.NOW,
        raw_bytes=raw_bytes,
        settle_facts=settle_facts,
        provider_display="" if selected is None else None,
        classify_refusal=classify_refusal,
    )


def build_vectors(cases: Sequence[AsyncV1Case] | None = None) -> CorpusEdgeSettles:
    """Build edge settle vectors for every case in async_v1.generate_cases()."""
    corpus = tuple(async_v1.generate_cases() if cases is None else cases)
    vectors: list[dict[str, Any]] = []
    ask_count = 0
    refusal_counts: dict[str, int] = {}
    left_out_lists: dict[str, list[str]] = {}

    for case in corpus:
        try:
            vec = _build_one(case)
        except _LeftOutCase as left_out:
            assert left_out.reason in LEFT_OUT_REASONS, (case.tag, left_out.reason)
            left_out_lists.setdefault(left_out.reason, []).append(case.tag)
            continue
        vectors.append(vec)
        if vec["expect"]["ask"] is not None:
            ask_count += 1
        else:
            refusal = vec["expect"]["refusal"]
            assert refusal is not None
            reason = refusal["reason"]
            refusal_counts[reason] = refusal_counts.get(reason, 0) + 1

    built = CorpusEdgeSettles(
        total=len(corpus),
        vectors=tuple(vectors),
        ask_count=ask_count,
        refusal_counts=dict(sorted(refusal_counts.items())),
        left_out={reason: tuple(tags) for reason, tags in sorted(left_out_lists.items())},
    )
    assert_all_accounted_for(corpus, built)
    return built


def assert_all_accounted_for(
    cases: Sequence[AsyncV1Case],
    built: CorpusEdgeSettles,
) -> None:
    """Hold that every corpus case is emitted or counted under a named reason."""
    expected_tags = [case.tag for case in cases]
    assert all(expected_tags), "every corpus case must carry a non-empty tag"
    assert len(expected_tags) == len(set(expected_tags)), "duplicate corpus case tags"
    expected_set = set(expected_tags)

    vector_names = [vec["name"] for vec in built.vectors]
    assert len(vector_names) == len(set(vector_names)), "duplicate vector names"
    vector_set = set(vector_names)

    unknown_reasons = set(built.left_out) - LEFT_OUT_REASONS
    assert not unknown_reasons, f"unknown left-out reasons: {sorted(unknown_reasons)}"
    left_out_names = [tag for tags in built.left_out.values() for tag in tags]
    assert len(left_out_names) == len(set(left_out_names)), "duplicate left-out tags"
    left_out_set = set(left_out_names)

    overlap = vector_set & left_out_set
    assert not overlap, f"cases both emitted and left out: {sorted(overlap)}"
    seen = vector_set | left_out_set
    missing = expected_set - seen
    extra = seen - expected_set
    assert not missing, f"corpus cases missing from vectors and left_out: {sorted(missing)}"
    assert not extra, f"unexpected case names outside corpus: {sorted(extra)}"

    actual_asks = sum(1 for vec in built.vectors if vec["expect"]["ask"] is not None)
    actual_refusals = sum(1 for vec in built.vectors if vec["expect"]["refusal"] is not None)
    assert actual_asks == built.ask_count
    assert actual_refusals == sum(built.refusal_counts.values())
    assert actual_asks + actual_refusals == len(built.vectors)
    assert len(built.vectors) + sum(built.left_out_counts.values()) == len(cases)
    assert built.total == len(cases) == sum(built.counts.values())


def write_vectors(vectors: Sequence[dict[str, Any]], path: Path) -> int:
    """Write vectors in edge_settles_v1.json format and return how many were written."""
    lines = [json.dumps(vec, sort_keys=True, separators=(",", ":")) for vec in vectors]
    path.write_text("[\n" + ",\n".join(lines) + "\n]\n", encoding="utf-8")
    return len(vectors)
