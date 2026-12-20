"""Which leased authorizations are marked at admission: those whose settles'
records are the auditor's to write, in place of this process's
(docs/design/fast-admission-terminals.md, section 4.1).

The Go edge marks by the same rule (fastpath/internal/marks, and
EdgePolicy.MarksSettles); whose settles those are is fastpath_shares' to say. The
mark is the row's column lease_mark. It is written once, with the row, and never
changes: whoever reads it knows whose the records are, whatever the settings say
by then.
"""

from __future__ import annotations

import hashlib
import uuid
from typing import TYPE_CHECKING

from trusted_router.services.fastpath_shares import STEP_SETTLES, held_back
from trusted_router.storage_gcp_keys import _gateway_authorization_idempotency_index_id
from trusted_router.storage_gcp_request_records import not_admitted_so

if TYPE_CHECKING:
    from trusted_router.config import Settings
    from trusted_router.storage_models import GatewayAuthorization

# The value of a row's lease_mark whose settle's records the auditor writes.
# The value names every mark that a row has.
SETTLES = "settle"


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


def lease_mark(settings: Settings, authorization: GatewayAuthorization) -> str | None:
    """The mark of an authorization that a lease admitted, or None.

    Only a request that froze its prices on its row is marked, a stream that
    Stage D let in. Its settle on the older wire is priced from the row, so that
    a retry can be, after a deploy that retired its endpoint too. One price is
    the code's: a stream that OpenAI's own endpoint served at its priority tier
    unasked (section 4.2). not_admitted_so, by which each read of a marked row
    goes, leaves out every request whose records have what the full record has
    not: one with a receipt fee, a markup, a video or another price that is not of
    its tokens. It leaves out speech, transcription and fetch, which freeze prices
    for other reasons, and one whose numbers no column holds. A tag that says the request is synthetic changes nothing: a
    customer may set it, and the record says what the settle makes of it. The
    monitor's key and the probes' workspaces are never leased.
    """
    if not settings.fastpath_marks_settles_of(authorization.workspace_id):
        return None
    if held_back(authorization.id, STEP_SETTLES) or not_admitted_so(authorization):
        return None
    return SETTLES


def held_back_of(settings: Settings, authorization: GatewayAuthorization) -> bool:
    """Whether an authorization is of the hundredth that the step leaves with this
    process (section 8.1, "The hundredth"): one that lease_mark would mark but
    for its id. It is asked when the row's settle is written, by the settings of
    then, so a row that was admitted before its workspace was marked, and settles
    after, is one too. It is Python's the same."""
    return (
        settings.fastpath_marks_settles_of(authorization.workspace_id)
        and held_back(authorization.id, STEP_SETTLES)
        and authorization.lease_mark is None
        and not not_admitted_so(authorization)
    )
