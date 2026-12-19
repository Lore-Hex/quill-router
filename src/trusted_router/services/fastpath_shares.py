"""Which share of a hundred an id falls in at a step, and so whose settles are to
be marked (docs/design/fast-admission-terminals.md, sections 4.1 and 8.1).

The Go edge goes by the same rule (fastpath/internal/marks, and
EdgePolicy.MarksSettles), and fastpath/testdata/settle_marks_v1.json holds the
two to it. The settings ask it (config.fastpath_marks_settles_of), and whatever
loads the catalog loads them, the hourly price refresh too: what is imported here
is an input of that refresh (scripts/pricing/refresh_inputs.py), so no module of
the store's is. What marks a row is fastpath_marks.lease_mark.
"""

from __future__ import annotations

import hashlib

# The number of the step that marks settles (section 8).
STEP_SETTLES = 8


def share(value: str, step: int) -> int:
    """Which of a hundred equal shares an id falls in at a step, from 0 to 99.
    Each step has shares of its own, so that a step leaves as it was a
    hundredth of what it would change, and not the hundredth that an earlier
    step left (section 8.1, "The hundredth")."""
    digest = hashlib.sha256(f"{step}:{value}".encode()).digest()
    return int.from_bytes(digest[:8], "big") % 100


def held_back(authorization_id: str, step: int) -> bool:
    """Whether an authorization is one of the hundredth that a step leaves as
    it was. The id is the row's own, not the lease's."""
    return share(authorization_id, step) == 0


def marks_settles_of(workspace_id: str, *, workspaces: frozenset[str], percent: int) -> bool:
    """Whether a workspace's settles are to be marked: it is named, or it is
    one of the percent of all workspaces."""
    return workspace_id in workspaces or share(workspace_id, STEP_SETTLES) < percent
