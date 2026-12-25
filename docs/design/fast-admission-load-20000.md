# The load test of the fast path at 20,000 generations a second

Status: a plan. Nothing of it is built, and each of its two stages starts only
once its cost is agreed. 20,000 a second is what one quadrillion tokens a month
needs on average if a generation has about 19,000 tokens. Smaller ones need more
(`fast-admission-p1-results.md` has the range). The design is
`fast-admission-and-batched-settlement.md`.

## 1. What it answers

The largest run so far (run 20) held 1,000 a second for five minutes with one
workspace, two nodes and one Spanner node. From it, ten Spanner nodes should
carry 21,000 to 28,000 a second. That rests on three things nobody has measured:

1. **Whether the database's writes spread over its nodes.** A lease's rows lie
   together under its workspace, and the records lie by authorization, so both
   should. One index does not: the finished packs are in the order in which they
   were finished (`tr_lease_winners_by_work`), so every node writes at its end.
2. **Whether the fleet's rate grows with its nodes.** Each is a front door, an
   owner, an auditor and a stager at once.
3. **What a generation costs** in database time, log bytes and replicated bytes
   when it comes from many workspaces. Many small leases make many small commits,
   and run 20 had one large lease at a time.

## 2. What is known already to stand in the way

These need no run to be seen, and the first two are settled before the test.

- **Every auditor does the whole fleet's work.** Each node sweeps all packs whose
  work is not done, and ticks all leases that drain. With two nodes that costs at
  most double. With forty, a node added adds nothing. The work has to be divided
  by lease, and correctness does not rest on the division, since the work can be
  done twice without harm.
- **The generator measures too little** (section 6).
- **One workspace has one owner.** The number of shards is one flag for all
  workspaces, and production leaves it at one. An owner takes as many leases as
  it needs, so the limit is what one node carries, and not one lease. The design
  (4.3) splits a busy workspace over several owners. That needs a note and a test
  of its own (section 7).
- **The index of finished packs** takes one write at its end for each pack, which
  is about 1,900 a second here. Stage 1 shows what that costs. If it is too much,
  the index can hold only packs whose work is not done, which is a change of the
  schema and is asked for then.

## 3. Where it runs

In a project of its own, with a database, topics and nodes of its own and nothing
shared with production. The test is meant to find a limit, and customers' requests
share production's ten Spanner nodes.

- The database is a `nam6` instance of production's edition with
  `fastpath/schema/fastpath.sql`. Its size is fixed for a run, since an autoscaler
  that moves in the middle would hide what is measured.
- The nodes run production's release, machine type, start script and limits, with
  the edge and its snapshot off. Those call Python, and no Python, gateway or
  provider takes part. What they add was measured on real traffic.
- Everything carries an end time of its own: the machines delete themselves after
  a set time, and a scheduled job deletes the database. A budget's alert comes
  hours late and stops nothing.

## 4. The runs

Each run warms up for 30 minutes, which count for nothing. A new database has its
rows in one place and spreads them only under load.

**Stage 1: what a generation costs, and what a node carries.**

| Run | Rate | Workspaces | Spanner nodes | Go nodes | Counted time |
|---|---|---|---|---|---|
| 0 | 1,000 | 1 | 1 | 2 | 5 min |
| 1 | 5,000 | 500 | 3 | 10 | 10 min |
| 2 | 5,000 | 500 | 3 | 5, after five were drained | 10 min |

- Run 0 is run 20 again, on the copy. Its database time and commits for each
  generation must be within a fifth of run 20's, and otherwise the copy is not
  like production and nothing else is run until that is understood.
- Run 1 has 500 a second for each node, which is what run 20 had.
- Run 2 follows run 1 without a pause. It has 1,000 a second for each node, which
  no run had with every node in every role. It shows how many nodes stage 2 needs.

**Stage 2: 20,000 a second for 30 minutes**, over 2,000 workspaces, with ten
Spanner nodes and as many Go nodes as run 2 says that two of three zones need to
have. It is asked for with the numbers of stage 1, and not before.

Half the workspaces of a run get nine tenths of its load, since even load would
hide that leases fill at different times.

## 5. What counts as passed

Every number is for the counted time, and each generator reports by minute. A run
that misses one is written down with its cause, and is not run again until
something was changed.

- **The rate was carried.** At least 99.9% of the scheduled generations were
  started, at least 99% of those admitted, and no more than one in 1,000 ended in
  an error other than busy. Busy answers are under one in 200, as in run 20.
- **The money is right.** For each workspace, warm-up included: the admitted
  authorizations that the generators counted are the winners that the database
  holds, by kind, and the generators' charges are the booked ones, to the
  microdollar. The audit has no problem and no fault usage. The audit alone does
  not see an authorization that nobody decided, and the count by kind does. For
  runs 0 and 1 each authorization is compared by its id too.
- **It is fast.** An admitted authorize takes under 5 ms at the median and under
  10 ms for nine in ten, over all generators together. This is the front door's
  part of the design's target (section 3 there), which counts the gateway's too.
- **Nothing piles up.** The oldest undelivered message, the packs whose work is
  not done and the oldest of them are no higher in the last third of the time than
  in the second. A consumer that keeps up with 95% would otherwise pass.
- **The database has room.** High-priority processor time is under 45%, and no
  split is hot in Spanner's split statistics for more than one of their intervals.
  An average hides one full split.
- **The end is clean.** The nodes are drained in the ordinary way, and then every
  lease closes within ten minutes.

## 6. What has to be written first

1. **The auditors' work divided by lease** (section 2).
2. **The generator.** It takes a share of the rate and of the workspaces, so that
   several machines can work together. It gives some workspaces more than others.
   It reports each minute what was scheduled, started, admitted, busy, failed and
   decided by kind, and its latencies as counts by step, since twenty machines'
   percentiles cannot be joined. One command joins the reports and gives the
   verdict of section 5.
3. **The comparison** of those reports with the database, by workspace and kind,
   from the packs.
4. **The workspaces.** A command that writes funded ones into the test's database
   and refuses any other.
5. **A Terraform module for the project**, `infra/fastpath-load/`, with state of
   its own, the end times, and the nodes by count. The start script takes the
   project and the database already. It has to learn to run without the edge, and
   must leave what it renders for production as it is.

None of this touches production but the first, which ships as any release does.

## 7. What it does not answer

- **The loss of a zone.** The generator sends to a fixed list of front doors, so a
  third of its load would go to dead ones for as long as the run lasts. And a
  lease whose owner is gone without a word closes only when its longest hold has
  passed, after 2 hours and 21 minutes. That is a test of its own, at a lower rate
  that costs less, with a generator that follows the living doors as the balancer
  does.
- **One very busy workspace.** It waits for the note on several owners. The first
  candidate for where their number is kept needs no new column: an operator splits
  a busy workspace's credit over several rows already, and the number of those can
  be the number of owners. The note has to show what a small balance does when it
  is split over more leases, that two owners of one workspace land on two nodes,
  and that front doors which see different numbers for a while do no harm.
- **The balancer, the gateways and Python** at this rate, a second region, and a
  day of it. What a day at 20,000 a second leaves in the database is decided when
  the load is near.

## 8. What it costs

By list prices. An hour of an Enterprise Plus node in `nam6` is $4.104, and each
written byte is paid for in five more places at $0.04 per GiB.

| Stage 1 | How much | Cost |
|---|---|---|
| Spanner | 1 node for 2 h and 3 for 3 h | $45 |
| Spanner while it is being built | a tenth of a node for 5 days | $49 |
| Go nodes and generators | about 50 machine hours, at $0.13 to $0.27 | $12 |
| Log, its archive and replicated bytes | about 20 million generations | $30 |
| Traffic between zones, storage, logs | | $15 |
| **Together** | | **about $150** |

Stage 2 by the same reckoning is about $300: ten Spanner nodes for three hours
($123), about 180 machine hours ($45), 72 million generations ($95), and the rest.
How many bytes a generation writes and how many nodes are needed are guesses until
stage 1 has measured them, and either can move this by half. A run that has to be
repeated costs its stage's Spanner hours again.
