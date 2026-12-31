#!/usr/bin/env bash
# The fast path's workspace lists, in one file so every deploy that reads
# them reads the same values (docs/design/fast-admission-widening.md section
# 5.7). rollout.sh and the enabler job's script (fastpath_enabler_job.sh)
# source it and render each variable they read into their environment.
# tests/test_fastpath_lists.py holds every script that sources this file to
# these variables. Each is a literal, or a reference to one assigned above it.
#
# TR_FASTPATH_PILOT_WORKSPACES: the pilot's explicit set
# (docs/design/fast-admission-pilot.md), rendered by rollout.sh. Empty since
# WS2 (2026-11-09): rollout.sh sets TR_FASTPATH_PILOT_ALL=true, the settings
# refuse to start in all mode with a workspace here, and the pilot is every
# workspace the switch enables but the exclude list below. With
# TR_FASTPATH_PILOT_ALL=false and this still empty the pilot is nobody; to
# return to an explicit set, name its ids here in that same deploy.
TR_FASTPATH_PILOT_WORKSPACES=""

# TR_FASTPATH_PILOT_EXCLUDE: all mode's exclude list (Settings
# .fastpath_pilot_exclude, at most 64, comma-separated): the workspaces the
# pilot leaves out while TR_FASTPATH_PILOT_ALL is true, published in the edge
# policy and left out by the enabler. It names every async pilot workspace
# outside the overlap list (the settings refuse to start otherwise) and the
# probes' workspaces (section 4(c)): the Stage D probe's and the synthetic
# monitor's, in that order. The async settle pilot's probe workspace was the
# third until 2026-12-25: its probe stopped on 2026-11-30, and it is a test
# workspace now, on the include list below. That probe's code was removed the
# same day.
# A probe's key moves to another workspace only after that one is named here too,
# on every serving revision of every router, and two minutes after the last of
# them: an edge keeps the policy it has until it expires by the edge's own clock,
# 60 s after it was issued by the router's.
# Adding a workspace here stops the pilot for it at the next deploy, whatever
# its switch row says. Workspace ids only; never a key.
TR_FASTPATH_PILOT_EXCLUDE="91d7810e-93b2-4c37-b1bd-ba9227585416,d385c399-b245-4147-a528-0a4f6f170c71"

# TR_FASTPATH_ENABLER_INCLUDE: the enabler's include list (Settings
# .fastpath_enabler_include, at most 32): workspaces exempt from its rank and
# from its bypass exclusion, and from nothing else (section 5.2). The pilot's
# explicit set as it stood when WS2 emptied it, now this list's own literal:
# Joseph's workspace and, on his word (2026-10-16), one customer's; from
# 2026-11-03 also P1's synthetic workspace, his own and outside async settle
# admission, so the edge answers its load tests; and from 2026-12-25 the test
# workspace that sealed batches run in, whose trust tier rests on an identity
# bypass, for the same reason: outside the fast path a batch of its items
# writes one credit row, and the waits on it paged. Since 2026-11-10 async
# admission covers every workspace but rollout.sh's reserved list, which is
# this list less the operator workspace; tests/test_edge_policy_publish.py
# holds the two in step, so a workspace added here goes there too (or on the
# overlap list, to take async settle instead).
TR_FASTPATH_ENABLER_INCLUDE="45819281-0ce9-4811-a0cd-c660ab3a116d,84cbb802-e054-486a-9226-e3cda4a799fb,8b682b96-d8ef-4631-b0ee-bbf41816f1f8,162e441a-5d13-414f-92bd-7c6cd805faa3"

# TR_FASTPATH_SETTLE_MARK_WORKSPACES and TR_FASTPATH_SETTLE_MARK_PERCENT: whose
# settles the lease's auditor records in place of Python (step 8 of
# docs/design/fast-admission-terminals.md; services/fastpath_marks.py): the
# workspaces named, comma-separated, each one that the pilot covers, and a
# percent of all workspaces, by a hash of the id. Rendered by rollout.sh, for
# Python's own admissions and, through the edge policy, for the edge's. All,
# the second size, once the tenth's day was closed off. A hundredth stays with
# Python as the reference. docs/runbooks/fastpath-deploy.md, "Marking
# settles", has the steps, and how to stop: empty and 0 here stop new marks,
# and what is marked stays so.
TR_FASTPATH_SETTLE_MARK_WORKSPACES=""
TR_FASTPATH_SETTLE_MARK_PERCENT="100"

# TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES and TR_FASTPATH_HEARTBEAT_MARK_PERCENT:
# whose leased streams carry the second mark, so their heartbeats live in the
# lease (step 12 of docs/design/fast-admission-terminals.md;
# services/fastpath_marks.py). The workspaces named are comma-separated and
# each is one that the pilot covers and whose settles are marked, and the
# percent is of all workspaces by a hash of the id (requiring settle marks at
# 100). Rendered by rollout.sh, for Python's own admissions and, through the
# edge policy, for the edge's. All workspaces, the last size; a hundredth of
# their streams keep their heartbeats on the row as the reference.
# docs/runbooks/fastpath-deploy.md, "Marking heartbeats", has the steps, and
# how to stop: empty and 0 here stop new second marks, and live second-marked
# streams keep theirs until they end.
TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES=""
TR_FASTPATH_HEARTBEAT_MARK_PERCENT="100"

# TR_FASTPATH_NOT_STREAMING_PERCENT: share of workspaces, by a hash of the id
# at step 17, whose leased non-streaming chat and responses requests freeze
# their candidates' prices on the authorization row and take lease_mark="settle"
# (step 17 of docs/design/fast-admission-not-streaming.md;
# services/fastpath_marks.py). Requires TR_FASTPATH_SETTLE_MARK_PERCENT="100".
# Rendered by rollout.sh and copied by the settle-drain worker. Every workspace,
# the last size of the marks: of its requests that would be marked otherwise, one
# in a hundred has its prices frozen and no mark. The edge answers each marked
# one's settle that comes as async-v1 (TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING in
# rollout.sh), and leaves a hundredth of them to Python and compares it.
# docs/runbooks/fastpath-deploy.md, "Requests that do not stream", has the steps
# and the floors below which no release goes back from here on. 0 here stops new
# freezing and marks, and existing marked rows keep theirs until settled.
TR_FASTPATH_NOT_STREAMING_PERCENT="100"

# TR_FASTPATH_MESSAGES_PERCENT: share of workspaces, by a hash of the id at
# step 15, whose leased /v1/messages requests (streaming and non-streaming)
# freeze their candidates' prices on the authorization row, get tickets when
# asked, and take lease_mark="settle" (step 15 of
# docs/design/fast-admission-messages.md; services/fastpath_marks.py).
# Requires TR_FASTPATH_SETTLE_MARK_PERCENT="100". Rendered by rollout.sh and
# copied by the settle-drain worker. Every workspace, the last size of the marks:
# of its requests that would be marked otherwise, one in a hundred has its prices
# frozen and no mark. The edge answers each marked one's settle that comes as
# async-v1 (TR_FASTPATH_EDGE_SETTLE_MESSAGES in rollout.sh), and leaves a hundredth
# of them to Python and compares it. Step 17's above goes up by its own
# numbers and at its own time: a row says which of the two it is of. A request that
# Python leases itself is frozen and marked as the others are, and gets a ticket
# only for a workspace on TR_ASYNC_SETTLE_FASTPATH_OVERLAP_WORKSPACES.
# docs/runbooks/fastpath-deploy.md, "Claude-style requests (/v1/messages)", has
# the steps and the floors below which no release goes back from here on. 0 here
# stops new freezing and marks, and existing marked rows keep theirs until settled.
TR_FASTPATH_MESSAGES_PERCENT="100"
