"""A leased stream's heartbeat, forwarded to the fast path's front door
(docs/design/fast-admission-streams.md, sections 4.2 to 4.5).

The heartbeat route runs today's transaction on the authorization's row
first, unchanged; this module then sends the accepted heartbeat to a front
door, which hands it to the owner of the lease the envelope names, and reads
the answer as today's heartbeat contract: an accepted heartbeat with the
owner's deadline, a rejection with a reason from the enclave's closed set,
or a retry (503). Which authorizations are leased is the row's to say
(``fastpath_envelope``), never a setting's: a stream admitted under a lease
keeps heartbeating its owner whatever the switches do.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from trusted_router.services import fastpath_frontdoor as frontdoor
from trusted_router.services import shape_counts
from trusted_router.services.fastpath_settle import row_of
from trusted_router.stage_d import billing_pricing_snapshot, parse_pricing_snapshot
from trusted_router.storage_models import GatewayAuthorization

if TYPE_CHECKING:
    from trusted_router.storage_gcp_stage_d import HeartbeatResult

logger = logging.getLogger("trusted_router.fastpath")

BASIS_VERSION = 1
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

# The front door's answers that are rejections, by the reason the enclave
# is told (its closed set, quill-cloud-proxy internal/trustedrouter/
# stage_d.go). deadline_passed is already_terminal: the enclave has no reason
# for it, and a 503 would retry into the same answer (design section 11).
# rejected and invalid mean the owner refused what today's transaction
# accepted, or an envelope whose seal failed: a divergence, counted.
REJECTION_REASONS = {
    frontdoor.STALE: "stale_seq",
    frontdoor.DECIDED: "already_terminal",
    frontdoor.DEADLINE_PASSED: "already_terminal",
    frontdoor.REJECTED: "out_of_cohort",
    frontdoor.INVALID: "out_of_cohort",
}
# Why an owner's refusal ends a stream: by a rule of its own, or by its status.
OWNER_REASONS = frozenset(REJECTION_REASONS.values()) | frontdoor.HOLD_RULES
DIVERGENCES = frozenset({frontdoor.REJECTED, frontdoor.INVALID})


@dataclass(frozen=True)
class Forwarded:
    """What the route answers: the deadline of an accepted heartbeat, or the
    reason of a rejection, or neither (retry, a 503).

    owner_retry is set only when a front door answered `retry` to the send
    and to its resend (answer.resent): the lease's owner did not take the
    heartbeat (unreached, past its cutoff, its lease not yet adopted, or its
    record not acknowledged within the owner wait). An owner refuses a
    heartbeat whose content it cannot take as `rejected` or `stale` before
    it can answer `retry`, so that answer is the owner's state, not this
    request's content. A `retry` with no resend (a budget too short for
    one, which a revision's own setting can cause) leaves it unset, as does
    every other 503: no front door client, no answer in the budget, a basis
    that failed, an unknown status.

    replay is set when the owner accepted the heartbeat and reported holding the
    same sequence before it (`answer.hold.before == seq`).

    answer is the owner's, if one came (compare_owner_rules)."""

    deadline: datetime | None = None
    reason: str | None = None
    owner_retry: bool = False
    replay: bool = False
    answer: frontdoor.HeartbeatAnswer | None = field(default=None, compare=False)

    @property
    def accepted(self) -> bool:
        return self.deadline is not None


def heartbeat_digest(canonical_body: bytes) -> bytes:
    """The heartbeat's hash as the owner takes it: the 32 bytes of the
    SHA-256 whose hex the row stores as heartbeat_hash."""
    return hashlib.sha256(canonical_body).digest()


def usage_total(counts: dict[str, int]) -> int:
    """The owner's scalar usage: input plus output tokens. Today's
    transaction refuses any count below the stored one first, so the sum
    never falls."""
    return int(counts["input_tokens"]) + int(counts["output_tokens"])


def _price_entry(authorization: GatewayAuthorization, endpoint_id: str) -> Any:
    document = billing_pricing_snapshot(authorization)
    if document is None and authorization.pricing_snapshot is not None:
        document = parse_pricing_snapshot(authorization.pricing_snapshot)
    for candidate in (document or {}).get("candidates") or ():
        if isinstance(candidate, dict) and candidate.get("endpoint_id") == endpoint_id:
            return candidate
    return None


def basis(authorization: GatewayAuthorization, *, selected_endpoint_id: str) -> bytes:
    """The reap's basis a hold's first heartbeat carries (design section
    4.5): the authorization's terms a reap needs to build its full record
    from the lease's own records. Canonical JSON, a pure function of the row
    and the first heartbeat's endpoint, so a replay of seq 1 sends the same
    bytes."""
    snapshot = authorization.pricing_snapshot
    document = {
        "v": BASIS_VERSION,
        "authorization_id": authorization.id,
        "workspace_id": authorization.workspace_id,
        "key_hash": authorization.key_hash,
        "model_id": authorization.model_id,
        "provider": authorization.provider,
        "endpoint_id": selected_endpoint_id,
        "price": _price_entry(authorization, selected_endpoint_id),
        "pricing_snapshot_sha256": (
            hashlib.sha256(snapshot.encode("utf-8")).hexdigest() if snapshot is not None else None
        ),
        "receipt_fee_basis_points": int(authorization.receipt_fee_basis_points or 0),
        "app_markup_basis_points": int(authorization.app_markup_basis_points or 0),
        "estimate": int(authorization.estimated_microdollars),
        "stage_d_prompt_tokens": authorization.stage_d_prompt_tokens,
        "stage_d_max_output_tokens": authorization.stage_d_max_output_tokens,
        "boot": base64.b64encode((authorization.stage_d_boot_kid or "").encode("utf-8")).decode("ascii"),
    }
    return json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")


def epoch_millis(value: datetime) -> int:
    """A deadline as the answer's expires_at_ms, floored to the millisecond."""
    return (value - _EPOCH) // timedelta(milliseconds=1)


def forward(
    client: frontdoor.FrontDoorClient | None,
    authorization: GatewayAuthorization,
    *,
    seq: int,
    digest: bytes,
    counts: dict[str, int],
    running: int,
    selected_endpoint_id: str,
    send_fields: bool = False,
    tell: bool = False,
    owner_enforced: bool = False,
) -> Forwarded:
    """Send an accepted heartbeat (a replay too: the owner may not have its
    first attempt) and read the answer. No client, no answer in the budget,
    or `retry` is a retry. The client sends a heartbeat answered `retry` once
    more within the same budget, which the owner takes as a replay
    (FrontDoorClient.heartbeat); an answer to that resend is logged, so the
    streams it kept are counted beside those it did not. `send_fields` sends
    the counts and the endpoint too (Settings.fastpath_heartbeat_fields).
    `tell` asks the owner what it holds too (Settings.fastpath_heartbeat_rules).
    `owner_enforced` marks a second-marked stream where the owner enforces the
    hold rules directly, so a REJECTED answer carrying a hold rule is an
    expected refusal rather than a divergence."""
    if client is None:
        logger.warning("fastpath heartbeat without a front door authorization_id=%s", authorization.id)
        return Forwarded()
    try:
        first_basis = basis(authorization, selected_endpoint_id=selected_endpoint_id) if seq == 1 else None
    except Exception:  # noqa: BLE001 - the row has committed; the enclave retries a 503, never a 500's guess
        logger.exception("fastpath heartbeat basis failed authorization_id=%s seq=%d", authorization.id, seq)
        return Forwarded()
    try:
        answer = client.heartbeat(
            envelope=str(authorization.fastpath_envelope),
            seq=seq,
            digest=digest,
            usage=usage_total(counts),
            running=running,
            basis=first_basis,
            counts=counts if send_fields else None,
            endpoint=selected_endpoint_id if send_fields else None,
            row=row_of(authorization, every=client.names_every_row),
            tell=tell,
        )
    except frontdoor.FrontDoorUnavailable as exc:
        logger.warning(
            "fastpath heartbeat unanswered authorization_id=%s seq=%d why=%s", authorization.id, seq, exc,
        )
        return Forwarded()
    if answer.resent:
        logger.warning(
            "fastpath heartbeat resent authorization_id=%s seq=%d status=%s", authorization.id, seq, answer.status,
        )
    if answer.status == frontdoor.ACCEPTED and answer.deadline is not None:
        return Forwarded(
            deadline=answer.deadline,
            replay=answer.hold is not None and answer.hold.before == seq,
            answer=answer,
        )
    rule = answer.hold.rule if answer.hold is not None else None
    reason = rule or REJECTION_REASONS.get(answer.status)
    expected_refusal = (
        owner_enforced and answer.status == frontdoor.REJECTED and rule in frontdoor.HOLD_RULES
    )
    if answer.status in DIVERGENCES and not expected_refusal:
        logger.error(
            "fastpath.heartbeat_divergence authorization_id=%s seq=%d status=%s",
            authorization.id,
            seq,
            answer.status,
        )
    elif reason is None:
        logger.warning(
            "fastpath heartbeat %s authorization_id=%s seq=%d", answer.status, authorization.id, seq,
        )
    return Forwarded(
        reason=reason,
        owner_retry=answer.status == frontdoor.RETRY and answer.resent,
        answer=answer,
    )


def check(
    client: frontdoor.FrontDoorClient | None,
    authorization: GatewayAuthorization,
    *,
    seq: int,
    digest: bytes,
    counts: dict[str, int],
    selected_endpoint_id: str,
) -> frontdoor.HeartbeatAnswer | None:
    """What the lease's owner would say of a heartbeat that the row refused, or
    None when there is no front door to ask by."""
    if client is None:
        return None
    return client.check_heartbeat(
        envelope=str(authorization.fastpath_envelope),
        seq=seq,
        digest=digest,
        usage=usage_total(counts),
        counts=counts,
        endpoint=selected_endpoint_id,
        row=row_of(authorization, every=client.names_every_row),
    )


def compare_owner_rules(
    result: HeartbeatResult,
    answer: frontdoor.HeartbeatAnswer | None,
    *,
    counts: Mapping[str, int],
) -> str:
    """How the owner's word on a heartbeat is to the row's, one of
    shape_counts.OWNER_RULE_VERDICTS (docs/design/fast-admission-terminals.md
    section 8.1). Only for one that the row accepted, or refused by a rule that
    is the owner's too."""
    if answer is None or answer.status not in {
        frontdoor.ACCEPTED, frontdoor.STALE, frontdoor.REJECTED, frontdoor.INVALID, frontdoor.DECIDED,
    }:
        return "no_verdict"
    if answer.status == frontdoor.DECIDED:
        return "decided"
    hold = answer.hold
    if hold is None:
        return "differs"
    if hold.before != result.held_seq:
        return "other_sequence"
    if result.accepted:
        same = answer.status == frontdoor.ACCEPTED and hold.counts == counts and hold.endpoint == result.held_endpoint
    else:
        same = hold.rule == result.reason
    return "same" if same else "differs"


# What is no comparison of a leased stream's heartbeat. Step 12's gate asks that
# the stream of each ended in its lease's books, and so each has a line.
APART = frozenset({"no_verdict", "decided", "other_sequence", "not_asked"})


def say(level: int, line: str, *args: object) -> None:
    """Log what a comparison has to say, which is never a heartbeat's failure. The
    running totals tell of a line that is missing."""
    try:
        logger.log(level, line, *args)
    except Exception:  # noqa: BLE001, S110
        pass


def ended(compared: shape_counts.Compared, word: str, authorization_id: str, *, seq: int) -> None:
    """Count what a leased stream's heartbeat came to, and name one counted apart,
    with its number among this process's of that word."""
    number = compared.came_to(word)
    if number and word in APART:
        say(
            logging.INFO,
            "fastpath.heartbeat_rules_apart process=%s end=%s number=%d authorization_id=%s seq=%d",
            shape_counts.PROCESS, word, number, authorization_id, seq,
        )


def record_owner_rules(
    compared: shape_counts.Compared,
    authorization_id: str,
    *,
    seq: int,
    result: HeartbeatResult,
    answer: frontdoor.HeartbeatAnswer | None,
    counts: Mapping[str, int],
) -> None:
    """Count how the owner's word was to the row's, and log what differs."""
    word = compare_owner_rules(result, answer, counts=counts)
    ended(compared, word, authorization_id, seq=seq)
    if word == "differs" and answer is not None:
        hold = answer.hold
        say(
            logging.ERROR,
            "fastpath.heartbeat_rules_differ authorization_id=%s seq=%d "
            "row_before=%s owner_before=%s row=%s owner=%s",
            authorization_id,
            seq,
            result.held_seq,
            hold.before if hold is not None else "unsaid",
            "accepted" if result.accepted else result.reason,
            hold.rule if hold is not None and hold.rule is not None else answer.status,
        )
