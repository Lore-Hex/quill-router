"""Which leased authorizations are marked at admission: those whose settles'
records are the auditor's to write, in place of this process's, and those whose
stream heartbeats also live in the lease
(docs/design/fast-admission-terminals.md, sections 4.1 and 5.2).

The Go edge marks by the same rule (fastpath/internal/marks,
EdgePolicy.MarksSettles and EdgePolicy.MarksHeartbeats); whose settles and
heartbeats those are is fastpath_shares' to say. The mark is the row's column
lease_mark. It is written once, with the row, and never changes: whoever reads
it knows whose the records and heartbeats are, whatever the settings say by
then.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import re
import uuid
from typing import TYPE_CHECKING, Any

from trusted_router.services.fastpath_shares import (
    STEP_HEARTBEATS,
    STEP_MESSAGES,
    STEP_NOT_STREAMING,
    STEP_SETTLES,
    held_back,
)
from trusted_router.stage_d import MESSAGES_SNAPSHOT_REASON, NOT_STREAMING_SNAPSHOT_REASON
from trusted_router.storage_gcp_keys import _gateway_authorization_idempotency_index_id
from trusted_router.storage_gcp_request_records import not_admitted_so

if TYPE_CHECKING:
    from trusted_router.config import Settings
    from trusted_router.storage_models import GatewayAuthorization

# The value of a row's lease_mark whose settle's records the auditor writes.
# The value names every mark that a row has.
SETTLES = "settle"
# The value of a row's lease_mark whose settle's records the auditor writes and
# whose stream heartbeats live in the lease (section 5.2, step 12).
SETTLES_AND_HEARTBEATS = "settle,hb"
# Margin added to a second-marked hold's end_of_life for its reservation row's
# expires_at (Go: gwauth.heartbeatMarkExpiryMargin).
HEARTBEAT_MARK_EXPIRY_MARGIN_SECONDS = 300


def marks_heartbeats(mark: str | None) -> bool:
    """Whether a row's lease_mark says its stream heartbeats live in the lease."""
    return mark == SETTLES_AND_HEARTBEATS


def reservation_expires_at(
    authorization: GatewayAuthorization, *, default: dt.datetime,
) -> dt.datetime:
    """When a leased authorization's reservation row expires.

    A second-marked stream takes no row heartbeats to push tr_reservation.expires_at
    forward, so its reservation expires at end_of_life (UTC, cut to microseconds)
    plus HEARTBEAT_MARK_EXPIRY_MARGIN_SECONDS from admission. Any other
    authorization keeps the caller's default expiry.
    """
    if not marks_heartbeats(authorization.lease_mark):
        return default
    raw = authorization.fastpath_end_of_life
    if not raw:
        raise ValueError("a second-marked authorization requires fastpath_end_of_life")
    text = raw.replace("Z", "+00:00")
    if "." in text:
        head, _, rest = text.partition(".")
        i = 0
        while i < len(rest) and rest[i].isdigit():
            i += 1
        text = f"{head}.{rest[:min(i, 6)]}{rest[i:]}"
    parsed = dt.datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise ValueError("fastpath_end_of_life must include a timezone offset")
    return parsed.astimezone(dt.UTC) + dt.timedelta(seconds=HEARTBEAT_MARK_EXPIRY_MARGIN_SECONDS)


def new_reservation_id() -> str:
    """The id of the reservation that an authorization is about to write."""
    return str(uuid.uuid4())


def admission(
    *, authorization_id: str, reservation_id: str, workspace_id: str, key_hash: str, idempotency_key: str,
    fingerprint: str, estimate: int,
) -> str:
    """A digest of what an authorization was admitted with that nothing on its
    row can show to be wrong: its own id, its reservation's, the idempotency scope
    and the fingerprint that the reservation has too, and the estimate. The
    lease's owner seals it in the envelope, and a marked row's settle is held to
    it before the lease is asked (section 4.2). Go's is marks.Admission."""
    # No key that was admitted has what cannot be encoded.
    key = idempotency_key.encode(errors="replace").decode()
    scope = _gateway_authorization_idempotency_index_id(workspace_id, key_hash, key)
    said = "\n".join((authorization_id, reservation_id, scope, fingerprint, str(estimate)))
    return hashlib.sha256(said.encode(errors="replace")).hexdigest()


# Leased-snapshot reasons without heartbeats: each maps to its step number
# (services/fastpath_shares) and its Settings coverage method.
_LEASED_SNAPSHOT_STEPS: dict[str, tuple[int, str]] = {
    NOT_STREAMING_SNAPSHOT_REASON: (STEP_NOT_STREAMING, "fastpath_freezes_not_streaming_of"),
    MESSAGES_SNAPSHOT_REASON: (STEP_MESSAGES, "fastpath_freezes_messages_of"),
}


def lease_mark(settings: Settings, authorization: GatewayAuthorization) -> str | None:
    """The mark of an authorization that a lease admitted, or None.

    Only a request that froze its prices on its row is marked: a stream that
    Stage D let in, or a leased request that froze them without heartbeats (the
    last paragraph).
    Its settle on the older wire is priced from the row, so that
    a retry can be, after a deploy that retired its endpoint too. One price is
    the code's: a request that OpenAI's own endpoint served at its priority tier
    unasked (section 4.2). not_admitted_so, by which each read of a marked row
    goes, leaves out every request whose records have what the full record has
    not: one with a receipt fee, a markup, a video or another price that is not of
    its tokens. It leaves out speech, transcription and fetch, which freeze prices
    for other reasons, and one whose numbers no column holds. A tag that says the request is synthetic changes nothing: a
    customer may set it, and the record says what the settle makes of it. The
    monitor's key and the probes' workspaces are never leased.

    A stream gets the second mark only beside the first, when its workspace is
    marked for heartbeats and the authorization is not held back at step 12.

    A leased request that froze its prices without heartbeats
    (NOT_STREAMING_SNAPSHOT_REASON at step 17, MESSAGES_SNAPSHOT_REASON at
    step 15) gets SETTLES alone, never the second mark, when its workspace is
    covered at that step and its id is not held back at that step (it does not
    ask step 8's hundredth).
    """
    if authorization.stage_d_reason == "ok":
        if not settings.fastpath_marks_settles_of(authorization.workspace_id):
            return None
        if held_back(authorization.id, STEP_SETTLES) or not_admitted_so(authorization):
            return None
        if settings.fastpath_marks_heartbeats_of(authorization.workspace_id) and not held_back(
            authorization.id, STEP_HEARTBEATS,
        ):
            return SETTLES_AND_HEARTBEATS
        return SETTLES
    if authorization.stage_d_reason in _LEASED_SNAPSHOT_STEPS:
        step, covers = _LEASED_SNAPSHOT_STEPS[authorization.stage_d_reason]
        if not getattr(settings, covers)(authorization.workspace_id):
            return None
        if held_back(authorization.id, step) or not_admitted_so(authorization):
            return None
        return SETTLES
    return None


def held_back_of(settings: Settings, authorization: GatewayAuthorization) -> int | None:
    """The step whose hundredth an authorization is of, which that step leaves with
    this process (section 8.1, "The hundredth"): one that lease_mark would mark but
    for its id. None for any other. It is asked when the row's settle is written, by
    the settings of then, so a row that was admitted before its workspace was marked,
    and settles after, is one too. It is Python's the same."""
    reason = authorization.stage_d_reason
    if reason == "ok":
        step, covered = STEP_SETTLES, settings.fastpath_marks_settles_of(authorization.workspace_id)
    elif reason in _LEASED_SNAPSHOT_STEPS:
        step, covers = _LEASED_SNAPSHOT_STEPS[reason]
        covered = getattr(settings, covers)(authorization.workspace_id)
    else:
        return None
    if (
        covered
        and held_back(authorization.id, step)
        and authorization.lease_mark is None
        and not not_admitted_so(authorization)
    ):
        return step
    return None


_ADMITTED_AT = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.(\d{1,9}))?(?:Z|[+-]\d{2}:\d{2}(?::\d{2})?)$"
)


def _admitted_at(raw: Any) -> dt.datetime | None:
    """Parse an authorization's RFC 3339 admission timestamp to UTC, or None."""
    if not isinstance(raw, str) or not _ADMITTED_AT.fullmatch(raw):
        return None
    text = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    if "." in text:
        head, _, rest = text.partition(".")
        i = 0
        while i < len(rest) and rest[i].isdigit():
            i += 1
        text = f"{head}.{rest[:min(i, 6)]}{rest[i:]}"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    utc = parsed.astimezone(dt.UTC)
    if utc.year < 1970 or utc.year > 9999:
        return None
    return utc


def heartbeat_held_back_hour(settings: Settings, authorization: GatewayAuthorization) -> str | None:
    """The UTC admission hour ('YYYY-MM-DDTHH') of a leased stream authorization
    in step 12's hundredth, or None when it is not eligible or its admission
    time cannot be read.

    The row itself carries only lease_mark='settle' and created_at, not whether
    its workspace was second-marked at admission. Emitting the admission hour
    lets comparison_day.py --size exclude streams admitted before the size
    began, failing closed when created_at cannot be read."""
    if not (
        settings.fastpath_marked_heartbeats
        and authorization.stage_d_reason == "ok"
        and authorization.fastpath_envelope is not None
        and authorization.lease_mark == SETTLES
        and settings.fastpath_marks_heartbeats_of(authorization.workspace_id)
        and held_back(authorization.id, STEP_HEARTBEATS)
    ):
        return None
    admitted = _admitted_at(authorization.created_at)
    if admitted is None:
        return None
    return f"{admitted.year:04d}-{admitted.month:02d}-{admitted.day:02d}T{admitted.hour:02d}"


def heartbeat_held_back_of(settings: Settings, authorization: GatewayAuthorization) -> bool:
    """Whether a leased stream authorization is of the hundredth that step 12
    leaves on the row path (section 8.1, "The hundredth") and carries a
    readable admission time."""
    return heartbeat_held_back_hour(settings, authorization) is not None
