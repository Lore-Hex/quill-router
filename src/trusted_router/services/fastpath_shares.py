"""Which share of a hundred an id falls in at a step, and so whose settles or
heartbeats are to be marked or answered by the edge
(docs/design/fast-admission-terminals.md, sections 4.1, 5.1, 5.2 and 8.1;
docs/design/fast-admission-not-streaming.md, section 4).

The Go edge goes by the same rule (fastpath/internal/marks,
EdgePolicy.MarksSettles, EdgePolicy.MarksHeartbeats,
EdgePolicy.FreezesNotStreaming, EdgePolicy.AnswersSettles
and EdgePolicy.AnswersHeartbeats), and fastpath/testdata/settle_marks_v1.json,
fastpath/testdata/heartbeat_marks_v1.json,
fastpath/testdata/edge_policy_settles_v1.json,
fastpath/testdata/edge_policy_heartbeats_v1.json and
fastpath/testdata/edge_policy_not_streaming_v1.json hold the two to it. The
settings ask it (config.fastpath_marks_settles_of,
config.fastpath_marks_heartbeats_of, config.fastpath_freezes_not_streaming_of,
config.fastpath_answers_settles_of and config.fastpath_answers_heartbeats_of),
and whatever loads the catalog loads them, the hourly price refresh too: what
is imported here is an input of that refresh (scripts/pricing/refresh_inputs.py),
so no module of the store's is. What marks a row is fastpath_marks.lease_mark.
"""

from __future__ import annotations

import hashlib

# The number of the step that marks settles (section 8).
STEP_SETTLES = 8
# The number of the step where the edge answers settles (section 8).
STEP_ANSWERS = 11
# The number of the step that adds the second mark for heartbeats (section 8).
STEP_HEARTBEATS = 12
# The number of the step where the edge answers heartbeats (section 8).
STEP_HEARTBEAT_ANSWERS = 14
# The number of the step that freezes and marks leased /v1/messages requests
# (docs/design/fast-admission-messages.md, section 4).
STEP_MESSAGES = 15
# The number of the step that freezes and marks leased requests that do not
# stream (docs/design/fast-admission-not-streaming.md, section 4).
STEP_NOT_STREAMING = 17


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


def marks_heartbeats_of(workspace_id: str, *, workspaces: frozenset[str], percent: int) -> bool:
    """Whether a workspace's leased streams are to get the second mark: it is
    named, or it is one of the percent of all workspaces at step 12."""
    return workspace_id in workspaces or share(workspace_id, STEP_HEARTBEATS) < percent


def answers_settles_of(workspace_id: str, *, workspaces: frozenset[str], percent: int) -> bool:
    """Whether the edge answers a workspace's settles itself: it is named, or it
    is one of the percent of all workspaces at step 11."""
    return workspace_id in workspaces or share(workspace_id, STEP_ANSWERS) < percent


def answers_heartbeats_of(workspace_id: str, *, workspaces: frozenset[str], percent: int) -> bool:
    """Whether the edge answers a workspace's second-marked heartbeats itself:
    it is named, or it is one of the percent of all workspaces at step 14."""
    return workspace_id in workspaces or share(workspace_id, STEP_HEARTBEAT_ANSWERS) < percent


def freezes_not_streaming_of(workspace_id: str, *, percent: int) -> bool:
    """Whether a workspace's leased requests that do not stream freeze their
    prices and have their settles marked: it is one of the percent of all
    workspaces at step 17."""
    return share(workspace_id, STEP_NOT_STREAMING) < percent


def freezes_messages_of(workspace_id: str, *, percent: int) -> bool:
    """Whether a workspace's leased messages requests freeze their prices and
    have their settles marked: it is one of the percent of all workspaces at
    step 15."""
    return share(workspace_id, STEP_MESSAGES) < percent
