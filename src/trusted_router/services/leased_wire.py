"""Which wire a leased settle came on, and what its authorize said of a ticket.

Step 1 of docs/design/fast-admission-terminals.md (section 8). Stage B's edge
answers a settle only when it carries a live ticket (section 5.1), so what it
can take is the share of leased settles that came on `async-v1` with one, and
the rest say what to build first. Two kinds are counted in memory and written
once a minute by each process, with the settle and heartbeat kinds
(services/shape_counts.py):

    INFO trusted_router.services.shape_counts metric=leased_wire more=<0|1> counts={"<kind>":<n>,...}

- `settle wire=<async-v1|older> age=<live|expired|unknown> seq=<0|1|2-9|10+|lease>`,
  once for each leased settle the lease let win, where its records are
  written: by the request, or by the drain that writes them for it. A marked
  row's are written by the lease's auditor, so it is counted each time the
  request is told that it won (services/fastpath_marked.py). `age` is an estimate of whether a ticket would still have verified when the
  settle arrived: the hold's age then, by the row's creation time, against
  the time a ticket is good for after it is issued (its life less the
  minute it is backdated by, services/async_settle.py). Real tickets are
  signed with integer-second issuance time (`int(time.time())`), which can
  differ slightly from the row's creation time due to sub-second truncation
  and authorize latency, so near the boundary `live` and `expired` are
  estimates rather than an exact determination of ticket validity. A settle
  the drain finishes is aged by when its intent was written, and with
  memory handoff on that is after the route answered: such a settle can
  read `expired` though it arrived live, biasing the estimated `live` share
  downward. `seq` is the last
  heartbeat on the row this settle read, by class: how long a stream it
  ended, or `lease` for a second-marked row whose heartbeats live in the lease.
  A heartbeat written while the settle ran is not in it.
- `settle_already_decided wire=... age=... seq=...`, the same, for a settle
  whose answer was the authorization's disposition, with a booking, and not a
  win of its own. Most often an earlier try of the same settle won. The lease
  may be closed or still draining. A settle
  that finds the auditor's reap at the hold's end of life records a refund
  or the reap's snapshot, and is in neither count.
- `step=8 admitted=<the UTC hour, as 2026-12-21T14>` in a line of its own
  (`metric=settle_held_back`, the totals from the process's start,
  shape_counts.HELD_BACK), beside `settle`, for one of the hundredth that step
  8 leaves with Python (section 8.1): a row that would have been marked but for
  its id (fastpath_marks.held_back_of). A size's gate counts them, since the
  lease's auditor takes each as it does any other, comparing it unless its
  record came short, and keeps no count of its own of whose they are. The hour is the one in which the request was admitted
  (the row's `created_at`), not the one in which this was written: the lease
  let the settle win after it admitted the request, so one that was admitted
  after a size began is in a window of that size, however long this
  write took (scripts/fastpath/close_off.py). A row with no such time is not
  counted. One counted as `settle_already_decided`
  is not counted, though this write was its row's first: the count is of no more
  than were written. The settle drain's worker, which writes most of them,
  counts by the marks of the router's revision that it was deployed from
  (scripts/deploy/settle_drain_config.py).
- `authorize async=<outcome>`, once for each leased hold Python's authorize
  answered (the edge's own answers are in its minute line's `tickets`, and
  Python's `async_settle_edge_ticket` line says why it declined one the
  edge asked for): `ticket` (issued, eligible), `ticket_ineligible`
  (issued, but admission said not now), `not_admitted` (a snapshot and no
  ticket: admission is off for the workspace, the hold or the region),
  `false_only` (the request's own shape, or no authority to sign),
  `replay`, and `no_header` (the gateway did not ask).

Neither kind carries an authorization, a workspace, a key, or anything the
request sent, and counting one cannot fail its caller.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from typing import Any

from trusted_router.config import Settings
from trusted_router.services import fastpath_marks, shape_counts
from trusted_router.storage_models import GatewayAuthorization

WIRE_ASYNC = "async-v1"
WIRE_OLDER = "older"
HELD_BACK_STEP = "step=8"
HELD_BACK_NOT_STREAMING_STEP = "step=17"


def _instant(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value)  # a trailing Z included
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=dt.UTC)


def ticket_seconds(settings: Settings) -> int:
    """How long after it is issued a ticket verifies: its window is
    backdated whole, so its life less the backdating."""
    from trusted_router.services.async_settle import TICKET_CLOCK_SKEW_ALLOWANCE_SECONDS

    return int(settings.async_settle_ticket_ttl_seconds) - TICKET_CLOCK_SKEW_ALLOWANCE_SECONDS


def ticket_age(
    authorization: GatewayAuthorization, settings: Settings, *, arrived_at: dt.datetime | str | None = None,
) -> str:
    """Whether a ticket issued at the hold's authorize would still have
    verified when its settle arrived: `arrived_at`, read before the settle
    was worked on, or now."""
    created = _instant(authorization.created_at)
    if arrived_at is None:
        arrived: dt.datetime | None = dt.datetime.now(dt.UTC)
    elif isinstance(arrived_at, dt.datetime):
        arrived = arrived_at if arrived_at.tzinfo is not None else arrived_at.replace(tzinfo=dt.UTC)
    else:
        arrived = _instant(arrived_at)
    if created is None or arrived is None:
        return "unknown"
    return "live" if (arrived - created).total_seconds() < ticket_seconds(settings) else "expired"


def heartbeats(seq: int | None) -> str:
    """A stream's last heartbeat sequence, by class."""
    if not seq or seq < 1:
        return "0"
    return "1" if seq == 1 else "2-9" if seq < 10 else "10+"


def held_back_name(admitted: dt.datetime, *, step: str = HELD_BACK_STEP) -> str:
    """The name that a held-back settle is counted under: the step, and the UTC
    hour in which its request was admitted. Of one width, so that the names are
    in the order of their hours."""
    hour = admitted.astimezone(dt.UTC)
    return f"{step} admitted={hour.year:04d}-{hour.month:02d}-{hour.day:02d}T{hour.hour:02d}"


def settled(
    authorization: GatewayAuthorization, *, wire: str, settings: Settings,
    arrived_at: dt.datetime | str | None = None, closed: bool = False,
) -> None:
    """A leased settle, counted where the module's text says: one the lease
    let win, or, `closed`, one whose answer was the authorization's
    disposition and no win of its own. A marked one's records are the
    auditor's to write, and need not be written yet."""
    try:
        if authorization.fastpath_envelope is None:
            return
        age = ticket_age(authorization, settings, arrived_at=arrived_at)
        seq = (
            "lease"
            if fastpath_marks.marks_heartbeats(getattr(authorization, "lease_mark", None))
            else heartbeats(authorization.heartbeat_seq)
        )
        shape_counts.LEASED.add(
            f"{'settle_already_decided' if closed else 'settle'}"
            f" wire={WIRE_ASYNC if wire == WIRE_ASYNC else WIRE_OLDER} age={age}"
            f" seq={seq}"
        )
        if not closed and fastpath_marks.held_back_of(settings, authorization):
            admitted = _instant(authorization.created_at)
            if admitted is not None:
                shape_counts.HELD_BACK.add(held_back_name(admitted))
        elif not closed and fastpath_marks.not_streaming_held_back_of(settings, authorization):
            admitted = _instant(authorization.created_at)
            if admitted is not None:
                shape_counts.HELD_BACK.add(held_back_name(admitted, step=HELD_BACK_NOT_STREAMING_STEP))
    except Exception:  # noqa: BLE001, S110 - a count never fails a settle
        pass


def authorize_outcome(*, header: bool, replay: bool, additions: Mapping[str, Any]) -> str:
    if not header:
        return "no_header"
    if replay:
        return "replay"
    if additions.get("async_eligible") is True:
        return "ticket"
    if "settlement_ticket" in additions:
        return "ticket_ineligible"
    if "billing_snapshot" in additions:
        return "not_admitted"
    return "false_only"


def authorized(
    authorization: GatewayAuthorization, *, header: bool, replay: bool, additions: Mapping[str, Any],
) -> None:
    """A leased hold Python's authorize answered, and what it said of a ticket."""
    try:
        if authorization.fastpath_envelope is None:
            return
        shape_counts.LEASED.add(
            "authorize async=" + authorize_outcome(header=header, replay=replay, additions=additions)
        )
    except Exception:  # noqa: BLE001, S110 - a count never fails an authorize
        pass
