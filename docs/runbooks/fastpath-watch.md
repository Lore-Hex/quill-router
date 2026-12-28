# Watching a stage of the fast path, and its baseline

A stage of the fast path's production rollout runs under a watch
(`docs/design/fast-admission-production-rollout.md`, W3). `fastpathwatch`
reads what the stage must not pass and, past any of it, stops the stage:
first the load generator, then the stage's workspace, turned off.

## What it reads

Every `-every` (30 seconds by default) it reads:

- Spanner's high-priority CPU, as production's alarm reads it
  (`scripts/deploy/spanner-alerts/high-priority-cpu.yaml`), the highest over
  the last `-window` (10 minutes);
- each subscription's backlog, its undelivered messages and its oldest
  unacknowledged message's age: the auditor's, the record stager's and the
  two archives', each named in `-subscriptions`;
- the packs whose work has been pending longer than `-overdue`, counted
  across its reads, since a pack carries no time of its own;
- what the stage's workspace has booked since the watch began.

A look's four reads run at once, each given `-timeout` (30 seconds), so a
look takes at most that. A ceiling that any read shows passed stops the
stage at that look, whatever the other reads did. A look with a read that
failed, timed out or found nothing counts as a miss, and `-misses` of them
in a row, 3 by default, stop the stage too: a watch that cannot see does
not let a stage run on. A subscription Monitoring reports nothing for is a
failed read, not an empty backlog.

Monitoring samples Spanner's CPU and the subscriptions' backlogs every
minute and shows a sample up to three minutes later. The watch reads each
series over `-window`, a minute at a time, and takes the highest point of
them all. An aligned point stands at the end of its minute for the samples
within it, so a series whose newest point's minute began more than `-fresh`
(5 minutes) ago, its newest sample that old at most, fails the read,
whatever the others show: a region that has stopped
reporting is not taken to be as it was, and the highest of the rest would
hide it. A series that reported before and is gone fails the read for the
same reason. An answer Monitoring marks as one it could not complete is a
failed read too, whatever points it carries, on any of its pages.

The window must cover what falls between the looks that answer. Those are
at most `-misses` looks apart, a look starts at most the larger of `-every`
and `-timeout` after the last, and a sample shows up to Monitoring's
reporting delay, three minutes, late, or `-fresh` if that is longer, so
`-window` must be at least `-misses` times that larger one, plus the larger
of `-fresh` and three minutes: 6 minutes and 30 seconds at the defaults,
under the default window of 10 minutes. The command refuses a shorter
window, since a breach that came and went between two looks would then be
in neither's window.

## How soon it stops

A look takes at most `-timeout`. Looks start every `-every`, or at once
after a look that took longer, so they start at most the larger of the two
apart: one interval, 30 seconds at the defaults. From what the watch sees
to its decision:

- A ceiling passed in the pending work or the spend, read from the
  database: within an interval and a look, a minute at the defaults.
- A ceiling passed in Spanner's CPU or a backlog: within the same once
  Monitoring shows it, which can be four minutes after it happened: its
  minute's end plus the three minutes it can take to show.
- A source that stops answering: within `-misses` intervals and a look,
  two minutes at the defaults. Monitoring's series stopping takes
  `-fresh` more, five minutes, before its reads fail; a shorter `-fresh`
  would fail healthy reads, since a minute's samples can show three
  minutes after it ended and count a minute older than their point.

Then the stop: the load generator is told at once and stops sending, and
has `-stop-wait`, a minute, to exit; the workspace is turned off after,
its write given 30 seconds. So the workspace is off at most a minute and a
half after the decision, its leases revoked with it.

## Running it

```bash
fastpathwatch -database projects/quill-cloud-proxy/instances/trusted-router-nam6/databases/trusted-router \
  -project quill-cloud-proxy -instance trusted-router-nam6 \
  -subscriptions SETTLE_SUB,STAGER_SUB,SETTLE_ARCHIVE_SUB,RECORDS_ARCHIVE_SUB \
  -workspace WS -max-cpu 0.35 -max-undelivered 1000 -max-oldest 2m \
  -overdue 5m -max-overdue 0 -max-spend LIMIT -stop-pid LOADGEN_PID
```

Each stage's note states its ceilings. A ceiling left at zero bounds
nothing, and a watch with none is refused. The watch exits:

- 3 once it has stopped the stage, printing why as JSON with whether the
  load generator exited and how many of the workspace's leases were
  revoked; the workspace is held, reason `watch`, with the ceilings that
  tripped, so the enabler leaves it off once the watch has exited
  (`docs/design/fast-admission-widening.md` §5.6; `fastpathctl release
  WS` or `enable WS` undoes the hold);
- 0 if it was itself stopped first, having stopped nothing;
- 1 if it cannot watch, or cannot turn the workspace off, which then needs
  `fastpathctl disable WS` by hand; if the stop failed because the
  database lacks the hold tables, this release's `disable` fails the same
  way, and the answer's `fallback` names what still works: the
  `fastpathctl` of a release before holds, or `TR_FASTPATH_PILOT_ENABLED=false`
  (`fastpath-turn-off.md`, "When disable fails");
- 2 for its usage, checked before it opens anything: a ceiling below 0, a
  CPU ceiling past 1 or not a number, `-max-overdue` without `-overdue`, no
  ceiling at all, or an interval, timeout or miss count that is not
  positive.

The load generator is told to stop with SIGTERM, which ends its run, and
has `-stop-wait` (a minute) to exit. The workspace is turned off whether or
not it did; turning off revokes the workspace's leases, and W2's runbook
(`fastpath-turn-off.md`) says what follows.

## Exercising each stop

Before P1's load is raised past its first step, each stop is exercised once,
at the first step's load: the watch is run with one ceiling set below what
the stage already reads, and the load generator must exit and the workspace
must turn off, as the JSON says and `fastpathctl status WS` confirms. Then
the workspace is enabled again and the next ceiling exercised.

- CPU: `-max-cpu 0.01`.
- Backlog: `-max-undelivered` below a backlog made by stopping the stager
  for a minute, or `-max-oldest 1s` while it is stopped.
- Pending work: `-overdue 1s -max-overdue 0` while the pending worker is
  stopped.
- Spend: `-max-spend 1`, once a request has settled.
- A watch that cannot see: `-subscriptions` naming one that does not exist.

## The edge's decide counts (E2's I2 gates)

`fastpathwatch edge` reads instead of watching: the edge's count lines of
a span from the nodes' journal in Cloud Logging, summed, with the figures
the I2 gates of `docs/design/fast-admission-e2-decide.md` (§11) are judged
by. It stops nothing, and needs logging read access only:

```bash
fastpathwatch edge -project quill-cloud-proxy -since 2026-10-24T00:00:00Z
```

It sums the lines of us-central1's nodes, told by their zones. `-region` names
another region, whose nodes have a front door and traffic of their own. `-since`
is the start of the sample the gates read, in RFC 3339, and `-until` is now when
not given. The counts from before a node re-pin or a
route weight change are kept apart and do not count (§11), and `-since`
selects lines by their timestamp while each line carries the period (a
minute) before it, so the period that crosses a change is not the
sample's: on every node, find the first count line that is a full period
after the last change (the node's restart onto the release, or the
weight's apply), from the lines' timestamps per node (the read below, by
`resource_name`), and give `-since` the latest of those. During a rolling
re-pin the nodes still on the old release keep logging until each is
restarted, so the last node's restart is the change. The report's
`periods` then shows every node contributing one line a minute from
`-since` on. The gates are a sample, not a calendar: at least 3,000
comparable requests over at least 24 hours and at least three policy and
two snapshot digests among them, and the ratios and zero counts below.
On a release with G15c the `i3` figures' minimums take the place of the
3,000 (`fast-admission-e2-decide.md`, "With G15c pinned, I3's gate is
I2's"); the span, digest, ratio and zero-count rules stay.

Each minute every node logs one line of its decide path's counts
(`fastpath edge decide: ...`, with `-edge-decide`) and, with
`-edge-decide-shadow`, one of the shadow's counts per routing snapshot and
edge policy and one of the requests it did not follow (`fastpath edge
decide shadow: ...`). Each line counts its minute alone, so the span's
lines, summed, are its counts. It prints JSON:

- `i2`: the gates' figures. `comparable` is `agree_full` plus `differ`, the
  requests whose answers were compared (Go would answer, Python answered a
  200 that is not a replay; a request naming a `cache_affinity_key` is
  compared like any other, since Go decides it in the cold order), and
  `agree_full_ratio` is `agree_full` over it: the 99.5% gate. `cohort_eligible` is every request Go would have
  answered (each counts its decide row's gate) and `cohort_by_class` the
  same requests by class, the comparable ones and the rest the gate
  accounts for (`would_admit_python_refused.*`, `python_error.*`,
  `python_unavailable`, `unread.*`, the scope taken, replays, and
  `passed.inflight.key`, Python's per-key in-flight 429 to a request the
  decide path passed at its own in-flight limit, and
  `inflight_unchecked.*`, the same 429 to a request it passed at any other
  step, or did not decide, and `funding_unchecked.*`, Python's credit 402
  to a workspace whose credit rows, read by the shadow, are unmarked and
  short of the request's hold, and `funding_race.*`, the same 402 to rows
  that covered the hold by the shadow's read but not by the read Python's
  refusal names, and `funding_lag.*`, the same 402 to rows marked in debt
  only since Go read the facts it decided on). Then
  `differ` and `differ_by_field` (every `differ.*` and `row.*` field),
  `differ_affinity_warm` (the differs whose Python 200 is Go's decision
  re-ranked for an endpoint a Python process remembered for the request's
  `cache_affinity_key`, `differ.affinity_warm`: a warm session Go does not
  reproduce, counted in `differ` and against the 99.5% like any differ),
  `differ_estimate` (the `differ.estimate*` fields),
  `row_idempotency_fingerprint` and `fields_other`: a period's fields past
  the line's bound are counted `other`, so a non-zero `fields_other` means
  the two zero gates cannot be read as zero. Then
  `would_admit_python_refused` and its classes; `stale` by cache,
  `followed` (every request the shadow compared) and `stale_rate`; the
  decide path's `unavailable` answers by the insert's gRPC code; and
  `settlement_header_passes` and `settlement_header_pass_share`, the
  results passed `header.settlement_async` (any `X-TR-Settlement-Mode` but
  exactly `async-v1`, `sync` and repeated values included) over `followed`:
  a pass share under one reason, not the async-v1 share of traffic
  (`docs/design/fast-admission-e2-g15-async.md` §5). Lines of a
  release before this one also carried `affinity=` (the requests naming a
  `cache_affinity_key`, then measured apart); the report sums it under
  `decide_shadow.by_name.affinity` and no figure reads it, so read a span
  from the first line of a node on this release.
- `hosted_decide.off`: the hosted answer is composed for comparison, but
  Python answers because the policy does not permit the edge to answer.
- `hosted_decide.async_unknown`: async-v1 hosted decide passes without a
  decision because the policy does not publish Python's decide support.
  This counts as `python_answered_go_passed`, with no difference fields.

  `TR_FASTPATH_EDGE_HOSTED_DECIDE` has three values. Keep `off` until every
  fast-path node reads the new members: neither member is published and the
  policy bytes remain unchanged. Then use `shadow` until agreement: publish
  `async_settle.decide_route: true` when Python's decide setting is on, but
  leave the top-level member absent. Finally use `on`: also publish
  `fastpath_edge_hosted_decide: true`, permitting the hosted answer after the
  remaining gates. With neither member, a hosted request without async-v1
  still composes for the shadow; with async-v1 it passes without a decision.
  In `shadow`, if Python's decide setting is off, the member remains absent
  and async-v1 still passes without a decision. Native decide keeps its
  existing routing; its async shape follows the published `decide_route`.
- `i3`: the I3 gate's figures (`docs/design/fast-admission-e2-g15-async.md`
  §4.4, §6.2), each one number. From G15c the shadow composes every
  request whose `X-TR-Settlement-Mode` is exactly `async-v1` and, while
  the policy's `async_settle.edge_decide` is false, passes it after the
  compose with `async.off` (counted in `decide` beside the decide row's
  gates), so Python answers it and the shadow compares it; with no
  `async_settle` in the policy or no `billing_valid` in the snapshot it
  passes `async.unpublished` before the key is looked up; once the key's
  workspace is known it passes `policy.async_admission` when Python's
  admission covers that workspace (admission on,
  `async_settle.admission_workspaces` absent or naming it, and
  `async_settle.admission_excluded_workspaces`, the fast-path workspaces
  outside `TR_ASYNC_SETTLE_FASTPATH_OVERLAP_WORKSPACES`, not naming it;
  G15 section 4.5). In all mode with an empty
  `TR_ASYNC_SETTLE_PILOT_WORKSPACES` the excluded member is
  `TR_ASYNC_SETTLE_FASTPATH_RESERVED_WORKSPACES` and every other
  workspace's async-v1 authorize passes (the widening's section 9.1);
  these are the deployed pins since 2026-11-10, so `policy.async_admission`
  now counts every such workspace's async-v1 authorizes. With
  `TR_FASTPATH_EDGE_ASYNC_LEASED` true the policy carries
  `async_settle.edge_leased` (G15, "Leased answers"): a covered workspace
  off `async_settle.overlap_workspaces` then goes on, composed as Python's
  answer to a leased authorization, and every later gate passes it with
  its own reason, so `policy.async_admission` shrinks to the overlap
  list's workspaces and its share moves to answered requests and to those
  reasons. Python answers such a request the edge passes with a ticket
  when its own pilot does not lease it; the shadow counts that
  `async_python_admitted` and compares Go's decision with Python's answer
  less its ticket, its status URL and `async_eligible`'s value, so the
  rest of the 200 is still `agree_full` or a `differ` naming the field.
  A workspace the members leave out is composed and
  compared as with admission off, since Python answers it without a
  ticket. Because the admission gate
  needs the key, an async-v1 request whose key the cache cannot answer
  for (cold, stale or missing) now passes `cache.key` or `key.missing`
  rather than `policy.async_admission`, even with the member absent, so
  after this release those reasons grow and `policy.async_admission`
  shrinks by the same requests; neither is answered by the edge. Its line
  carries five maps, each keyed by population first (`plain`, `affinity`
  for a body naming a `cache_affinity_key`, and for `async_seen`
  `unparsed`, a body the edge did not parse): `async_seen` (every such
  request followed, whatever it passed with), `async_compared`
  (`<pop>.agree` or `<pop>.differ`: Go composed it and Python's 200 was
  read, by whether the async members alone matched byte for byte, an
  affinity request's against the candidates its comparison used), `async_fields`
  (`<pop>.differ.async_eligible`, `.differ.billing_snapshot`,
  `.differ.billing_snapshot_hash`, `.differ.async_shape`), `async_shape`
  (Go's composed shape, `snapshot` or `false_only.<reason>`) and
  `async_python_admitted` (Python answered with a ticket, whatever the
  edge did with the request, passed before the compose or composed: its
  admission was on, so the members are not compared and the sample
  restarts). The
  report prints `async_seen` and `async_seen_share` (over `followed`),
  `async_compared` with `async_compared_per_day`, `async_compared_plain`
  with `async_compared_plain_per_day` (the two daily rates, over the span
  from `-since` to `-until`, that project the soak's end),
  `async_compared_plain_agree_ratio`, `async_compared_affinity` and
  `async_compared_affinity_agree_ratio` (each at least 99.5%),
  `async_fields_billing_snapshot_hash` (zero),
  `async_fields_billing_snapshot`, `async_fields_async_eligible` and
  `async_fields_async_shape` (zero beyond the explained price-epoch
  boundary cases), each over both populations, and
  `async_python_admitted` (zero). The I3 bars: `async_compared` at least
  2,000 and `async_compared_plain` at least 250, read with `-since` the
  last node's restart onto G15c as for I2. A line of a release before G15c
  has none of these maps: its figures are zero, and a ratio of nothing is
  `null`.
- `decide_shadow` and `decide`: every count of the lines, summed.
- `periods`: each node's lines that come once a minute, the decide line and
  the shadow's line of the requests it did not follow. A node that ran the
  whole span has one a minute; fewer is a node that was not running, or a
  minute whose line never reached Cloud Logging (a process killed between
  two lines loses its last minute's counts), and the report's counts are
  short by those minutes.

An entry Cloud Logging hands over twice is counted once (by its insert id),
and a count line that does not read fails the report (exit 1) rather than
leaving its counts out. It reads a page of 1,000 entries every 1.1 s, under
the API's 60 reads a minute, and backs off (doubling, six tries) on a 429
or a 5xx: a week of three nodes is about 90 pages. Exit
2 is its usage: `-project` and `-since` (RFC 3339) are needed, `-until` is
now when not given.

The report sums the shadow's lines over their digests and does not print
them. The distinct digests of the span, which the gate counts, are read
from the lines themselves, each line's `snapshot=` and `policy=` (one line
a minute a node for each pair the minute compared under), counted only
among the lines with comparable requests (`agree_full` plus `differ`
above 0): a pair whose lines carried none is no evidence, and a line of a minute with no snapshot or policy held says
`snapshot=none` or `policy=none` and compares nothing. Each dimension is
counted apart, over the report's exact window:

```bash
gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal" AND resource.labels.zone:"us-central1-" AND jsonPayload.MESSAGE:"fastpath edge decide shadow: snapshot=" AND timestamp>="2026-10-24T00:00:00Z" AND timestamp<"2026-10-26T00:00:00Z"' \
  --project=quill-cloud-proxy --format='value(jsonPayload.MESSAGE)' \
  | awk '{ split("", f); for (i = 1; i <= NF; i++) { n = index($i, "="); if (n) f[substr($i, 1, n - 1)] = substr($i, n + 1) }
           if (f["agree_full"] + f["differ"] > 0) { s[f["snapshot"]] += f["agree_full"] + f["differ"]; p[f["policy"]] += f["agree_full"] + f["differ"] } }
         END { for (d in s) print "snapshot", d, s[d]; for (d in p) print "policy", d, p[d] }'
```

It prints each snapshot digest and each policy digest with the comparable
requests compared under it; the gate wants at least two of the first and
three of the second. The `timestamp` bounds are the report's `since` and
`until`.

The lines themselves, to read a minute's by eye:

```bash
gcloud logging read 'logName="projects/quill-cloud-proxy/logs/fastpath_journal" AND jsonPayload.MESSAGE:"fastpath edge decide"' \
  --project=quill-cloud-proxy --freshness=10m --limit=20 \
  --format='table(timestamp,labels."compute.googleapis.com/resource_name",jsonPayload.MESSAGE)'
```

## The baseline

An idle node, with both roles, no workspace enabled and the service's
default intervals, makes these Spanner calls, measured on the emulator by
`TestAnIdleNodesLoadIsTheBaseline` (`fastpath/internal/service`), which
fails if a node makes a call not here or makes one more often than its
ceiling:

| Call | Tag | Measured | Ceiling |
|---|---|---|---|
| The ring row's heartbeat, a statement and its commit | `fastpath-heartbeat` | 1/s each | 1.5/s |
| The members, read | `fastpath-members` | 1/s | 1.5/s |
| The switch, read | `fastpath-switch` | 1/s | 1.5/s |
| The ticker's scan for leases past their expiry | `fastpath-scan-expired` | 1/s | 1.5/s |
| The ticker's scan for leases draining | `fastpath-scan-draining` | 1/s | 1.5/s |
| The pending work's sweep | `fastpath-pending-packs` | 0.2/s | 0.3/s |
| Its scan for retired leases' staged records, at the first sweep and then once a minute | the staging tag | once a minute | 0.06/s |
| The auditor's retirement sweep for closed leases not yet retired, once a minute | `fastpath-scan-unretired` | once a minute | 0.06/s |
| Sessions kept up | | now and then | 0.5/s |

About 6 small calls a second a node, each a point read, a keyed write or
a scan of an index of the service's own, empty until a workspace is
enabled; P0's two nodes, about 12 a second. That is P0's baseline load.
