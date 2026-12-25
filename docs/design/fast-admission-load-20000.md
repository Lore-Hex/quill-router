# The load test of the fast path at 20,000 generations a second

Status: a plan. Nothing of it is built, and each of its two stages starts only
once its cost is agreed. 20,000 a second is what one quadrillion tokens a month
needs on average if a generation has about 19,000 tokens. Smaller ones need more
(`fast-admission-p1-results.md` has the range). The design is
`fast-admission-and-batched-settlement.md`.

## 1. What it answers

The largest run so far (run 20) held 1,000 a second for five minutes with one
workspace, two nodes and one Spanner node. From it, ten Spanner nodes, which is as
far as production's autoscaler goes, should carry 21,000 to 28,000 a second. That
rests on four things nobody has measured:

1. **What a real settle's rows cost.** The generator sends short records, and the
   auditor writes no rows for them. For a customer's settle it updates the
   authorization and the reservation and inserts the generation. So run 20 measured
   a cheaper settle than production's, and the range above is too high by an
   unknown part.
2. **Whether the database's writes spread over its nodes.** A lease's rows lie
   together under its workspace, and the records lie by authorization, so both
   should. One index does not: the finished packs are in the order in which they
   were finished (`tr_lease_winners_by_work`), so every node writes at its end.
3. **Whether the fleet's rate grows with its nodes.** Each is a front door, an
   owner, an auditor and a stager at once.
4. **What a generation costs** in database time, log bytes and replicated bytes
   when it comes from many workspaces. Many small leases make many small commits.

## 2. What is known already to stand in the way

These need no run to be seen. The first three are settled before the test.

- **Every auditor does the whole fleet's work.** Each node sweeps all packs whose
  work is not done, and ticks all leases that drain. With two nodes that costs at
  most double. With forty, a node added adds nothing. The work has to be divided
  by lease, and correctness does not rest on the division, since the work can be
  done twice without harm.
- **Two workers a node are too few.** Run 20 took 23 to 35 ms to write a pack's
  records and 23 to 24 ms to mark it done, one after the other. So a worker does
  about 20 packs a second and a node about 40. At 5,000 a second over the
  workspaces of section 4 there are about 470 packs a second, and ten nodes would
  fall behind. At 20,000 there are about 1,900. The time is spent waiting for the
  database, so more workers cost little on the node, but eight on each of two
  nodes once pushed the database's processor time from 33% to 47% while they
  cleared a backlog. The number becomes a flag, and the first run finds its value.
- **The generator measures too little, and its settles are too cheap** (section 6).
- **One workspace has one owner.** The number of shards is one flag for all
  workspaces, and production leaves it at one. An owner takes as many leases as
  it needs, so the limit is what one node carries, and not one lease. The design
  (4.3) splits a busy workspace over several owners. That needs a note and a test
  of its own (section 7).
- **The index of finished packs** takes one write at its end for each pack. Stage 1
  shows what that costs. An index of only the packs whose work is not done would
  take none, but the comparison of finished packs' records reads by this one. That
  comparison has one owner for the fleet and a limit of 200 packs and settles a
  second together, so it cannot follow such a load in any case. It has to read a
  sample. Both are changes to ask for then.

## 3. Where it runs

In a project of its own, with a database, topics and nodes of its own and nothing
shared with production. The test is meant to find a limit, and customers' requests
share production's database.

- The database is a `nam6` instance of production's edition with
  `fastpath/schema/fastpath.sql` and the tables that a settle's rows go to. Its
  size is fixed for a run, since an autoscaler that moves in the middle would hide
  what is measured.
- The nodes run one release, which the plan of each stage names, with production's
  machine type, start script and limits. They get no address for the edge and none
  for its snapshot, and the start script then leaves both off. The comparison of
  records is off too, as there is no Python to compare with. What Python, the
  gateways and the edge add was measured on real traffic.
- Everything carries an end time of its own: the machines delete themselves after
  a set time, and a scheduled job deletes the Spanner instance. Deleting only its
  database would leave the nodes on the bill. A budget's alert comes hours late and
  stops nothing.

## 4. The runs

Each run stands alone. It has workspaces of its own and as many Go nodes as it
measures, all of them alive from its start to its end, and the generators know
those and no others. It is drained and found clean (section 5) before the next one
starts. It warms up for 30 minutes, which count for nothing but the money: Spanner
splits rows by size and by load, and a new database has not split yet.

All runs use `load-mix-small.json`, as run 20 did, with 2.9% streams. The mix that
the release packs has 50%. One, five and five generators send them, each with a
machine of its own.

**Stage 1: what a generation costs, and what a node carries.**

| Run | Rate | Workspaces | Spanner nodes | Go nodes | Records | Counted time |
|---|---|---|---|---|---|---|
| 0 | 1,000 | 1 | 1 | 2 | short for 5 min, then full for 5 | 10 min |
| 1 | 5,000 | 500 | 3 | 10 | full | 10 min |
| 2 | 5,000 | 500 | 3 | 5 | full | 10 min |

- Run 0 first repeats run 20. The release is not run 20's, which still wrote empty
  packs and did the auditors' work twice, so its cost is written beside run 20's
  and explained, and no fixed distance between them passes or fails. Its second
  half shows what a settle's rows add.
- Run 1 has 500 a second for each node, which is what run 20 had. Its warm-up
  starts with two workers a node and adds two at a time, until the packs that wait
  no longer grow. The counted time starts after that.
- Run 2 has 1,000 a second for each node, which no run had with every node in every
  role. It shows how many nodes stage 2 needs.

**Stage 2: 20,000 a second for 30 minutes**, over 2,000 workspaces, with ten
Spanner nodes, full records, and as many Go nodes as run 2 says that two of three
zones need to have. It is asked for with the numbers of stage 1, and not before.

Half the workspaces of a run get nine tenths of its load, since even load would
hide that leases fill at different times.

## 5. What counts as passed

All machines take their minutes from the same clock, and the counted time is the
same minutes on every one. The plan of a run says beforehand how many generations
each generator starts in them. A number that is missing fails its line. A run that
misses a line is written down with its cause, and is not run again until something
was changed.

- **The rate was carried.** At least 99.9% of the planned generations were started:
  for run 1, 2,997,000 of 3,000,000. The plan is the measure and not what the
  generators that reported had scheduled, so one that never starts fails the run.
  At least 99% of the planned were admitted. Busy answers are under one in 200, as
  in run 20, and other errors under one in 1,000.
- **It was finished as fast as it was started.** In each of the counted minutes at
  least 99% of the terminals that fell due were answered, and the generators' own
  retry queues are no longer at the end than at the start.
- **The money is right.** Warm-up included, and for every run, each admitted
  authorization is compared by its id with the winner that the database holds, both
  ways: its kind and charge are the ones the generator sent, none is missing, none
  is there twice, and none is there that no generator had. One whose terminal got
  no final answer may also have been refunded by the auditor. Counts by workspace
  would let one lost decision and one unexpected one hide each other. The booked
  charges are the sum of the winners', to the microdollar, and the audit has no
  problem and no fault usage.
- **It is fast.** An admitted authorize takes under 5 ms at the median and under
  10 ms for nine in ten, over all generators together. This is the front door's
  part of the design's target (section 3 there), which counts the gateway's too.
- **Nothing piles up.** The undelivered messages of both subscriptions and the
  oldest of them, the packs whose work is not done and the oldest of them, and the
  staged records are no higher in the last third of the counted time than in the
  first, and never above what one minute brings. Packs are finished as fast as they
  are written.
- **The database has room.** High-priority processor time is under 45%, and no
  split is hot in Spanner's split statistics for more than one of their intervals.
  An average hides one full split.
- **The end is clean.** The generators are done, the nodes are drained in the
  ordinary way, and within ten minutes `WorkspaceStatus.Done()` holds for each
  workspace: no lease open, draining or not retired, no pack pending and no record
  staged. A closed lease alone does not say that.

## 6. What has to be written first

1. **The auditors' work divided by lease**, and their number of workers as a flag
   (section 2).
2. **The generator.** It takes a share of the rate and of the workspaces, so that
   several machines can work together, and gives some workspaces more than others.
   It can send full records, with invented contents. It reports each minute what
   was planned, started, admitted, busy, failed and answered by kind, what waits in
   its retry queue, and its latencies as counts by step, since several machines'
   percentiles cannot be joined. It writes a file of its authorizations: id,
   workspace, kind, charge and the last answer.
3. **The comparison** of those files with the packs, by id, sorted on both sides.
4. **The measurements**, one reading a minute, kept with the run: both topics and
   both subscriptions (messages, bytes, age), the time that a round of commits
   takes, packs written, finished and waiting, the database's processor time by
   priority and by statement tag, its bytes replicated to other regions, and its
   split statistics. `fastpathwatch` gives the highest of the last ten minutes,
   which cannot tell one third of a run from another.
5. **One command** that joins the reports, the comparison and the measurements and
   gives the verdict of section 5, line by line.
6. **The workspaces.** A command that writes funded ones into the test's database
   and refuses any other.
7. **A Terraform module for the project**, `infra/fastpath-load/`, with state of
   its own, the end times, and the nodes by count. It renders the start script
   that production uses.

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
| Spanner | 1 node for 2 h and 3 for 4 h | $57 |
| Spanner while it is being built | a tenth of a node for 5 days | $49 |
| Go nodes and generators | about 60 machine hours, at $0.13 to $0.27 | $15 |
| Log, its archive and replicated bytes | 26.4 million generations | $40 to $80 |
| Traffic between zones, storage, logs | | $15 |
| **Together** | | **about $180 to $220** |

The generations are those of 40, 40 and 40 minutes at 1,000, 5,000 and 5,000 a
second. The lower $40 is for short records, at $1.50 a million. What the rows of
full ones add is a guess, and measuring it is what the stage is for. Run 1 or 2
again costs about $45 to $65.

Stage 2 by the same reckoning is about $300 to $400: ten Spanner nodes for three
hours ($123), about 180 machine hours ($45), 72 million generations ($110 to $220),
and the rest. A repeat costs nearly all of that again. How many bytes a generation
writes and how many nodes are needed are guesses until stage 1 has measured them.
