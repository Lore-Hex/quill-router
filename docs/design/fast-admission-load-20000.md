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

1. **What a real request's rows cost.** The generator sends short records and
   writes no rows at the authorize. In production the authorize inserts an
   authorization and a reservation, and the settle updates both, inserts the
   generation and writes long lease records. So run 20 measured a cheaper request
   than production's, and the range above is too high by an unknown part.
2. **Whether the database's writes spread over its nodes.** A lease's rows lie
   together under its workspace, and the records lie by authorization, so both
   should. Four indexes do not (section 2).
3. **Whether the fleet's rate grows with its nodes.** Each is a front door, an
   owner, an auditor and a stager at once.
4. **What a generation costs** in database time, log bytes and replicated bytes
   when it comes from many workspaces. Many small leases make many small commits.

## 2. What is known already to stand in the way

These need no run to be seen.

- **Four indexes are ordered by time.** Their newest rows all go to one place, so
  one server takes all of an index's writes, however many nodes there are:

  | Index | Its order | Writes at 5,000 a second |
  |---|---|---|
  | `tr_reservation_by_expiry` | settled, expiry | 5,000 at the authorize, and 5,000 rows moved at the settle |
  | `tr_reservation_by_terminal` | settled, time of the end | 5,000 |
  | `tr_generation_by_terminal_at` | time of the end, with the whole payload | 5,000 |
  | `tr_lease_winners_by_work` | when a pack was finished | about 470 |

  Stage 1 shows at which rate each fills its server. The settle queue has the
  known way out: a column that spreads the rows over a number of ranges comes
  first in the index. Each change is one to production's schema and is designed and
  asked for by itself, with those numbers.
- **Every auditor does the whole fleet's work.** Each node sweeps all packs whose
  work is not done, ticks all leases that drain and retires all that closed. With
  two nodes that costs at most double. With forty, a node added adds nothing. The
  work is being divided by lease. Correctness does not rest on the division, since
  the work can be done twice without harm.
- **Two workers a node are too few.** In run 20 a transaction that writes a pack's
  records took 23 to 35 ms and one that marks it done 23 to 24 ms. A worker does
  them one after the other, so at best about 20 packs a second, and fewer with a
  real settle's rows. At 5,000 a second over the workspaces of section 4 there are
  about 470 packs a second, and at 20,000 about 1,900. The time is spent waiting
  for the database, so more workers cost the node little, but eight on each of two
  nodes once pushed the database's processor time from 33% to 47% while they
  cleared a backlog. The number becomes a flag.
- **A subscriber takes 1,000 messages at a time.** It gives them back once a round
  of commits is over, about each second. At 1,000 generations a second for each
  node that limit is close, and packs that do not pile up could then mean that
  their messages do. Section 5 looks at both.
- **One workspace has one owner.** The number of shards is one flag for all
  workspaces, and production leaves it at one. An owner takes as many leases as
  it needs, so the limit is what one node carries, and not one lease (section 7).

## 3. Where it runs

In a project of its own, with a database, topics and nodes of its own and nothing
shared with production. The test is meant to find a limit, and customers' requests
share production's database.

- The database is a `nam6` instance of production's edition. Its schema is made by
  the scripts that made production's, the four indexes of section 2 included, and
  a check compares its tables and indexes with the list that the conformance tests
  keep (`tests/conformance/spanner_ddl.py`). `fastpath/schema/fastpath.sql` alone
  would leave two of the four out. The database's size is fixed for a run, since
  an autoscaler that moves in the middle would hide what is measured.
- The nodes run one release, which the plan of each stage names, with production's
  machine type and limits, and with production's start script but for two flags:
  the number of workers, and `-compare-records=false`, as there is no Python to
  compare with and the comparison is on by default. They get no address for the
  edge and none for its snapshot, which leaves both off. What Python, the gateways
  and the edge add was measured on real traffic.
- Everything carries an end time of its own: the machines delete themselves after
  a set time, and a scheduled job deletes the Spanner instance. Deleting only its
  database would leave the nodes on the bill. A budget's alert comes hours late and
  stops nothing.

## 4. The runs

Each run stands alone. It has workspaces of its own and as many Go nodes as it
measures, all of them alive from its start to its end, and the generators know
those and no others. It is drained and found clean (section 5) before the next one
starts. The time before its counted minutes counts for nothing but the money:
Spanner splits rows by size and by load, and a new database has not split yet.

All runs use `load-mix-small.json`, as run 20 did, with 2.9% streams. The mix that
the release packs has 50%. One, five and five generators send them, each with a
machine of its own.

A **full** generation is one of production's. After the grant the generator inserts
the authorization and the reservation with the function that the edge uses
(`store.InsertLeasedAuthorization`), marked, and its settle carries a record with
the lengths of the one in `fastpath/testdata/marked_rows_v1.json` and invented
contents. The mix's refunds, 1.5%, get no rows: Python closes a refund's rows and
is not here, and an open row keeps its lease from retiring.

**Stage 1: what a generation costs, and what a node carries.**

| Run | Rate | Workspaces | Spanner nodes | Go nodes | Before the count | Counted |
|---|---|---|---|---|---|---|
| 0a | 1,000 | 1 | 1 | 2 | 10 min, short | 5 min, short |
| 0b | 1,000 | 1 | 1 | 2 | 5 min, full | 5 min, full |
| 1 | 5,000 | 500 | 3 | 10 | 20 min from 1,000 up, 10 min at 5,000, full | 10 min, full |
| 2 | 5,000 | 500 | 3 | 5 | 5 min from 1,000 up, 5 min at 5,000, full | 10 min, full |

- Run 0a repeats run 20. The release is not run 20's, which still wrote empty
  packs and did the auditors' work twice, so its cost is written beside run 20's
  and explained, and no fixed distance between them passes or fails. Run 0b shows
  what a real request's rows add. **Its measured bytes give the price of runs 1 and
  2 before they start**, and if that is above what was agreed, they are asked for
  again.
- Run 1 has 500 a second for each node, which is what run 20 had. It starts with
  four workers a node and adds two at a time until the packs that wait no longer
  grow. The counted time starts after that.
- Run 2 has 1,000 a second for each node, which no run had with every node in every
  role. It starts with twice run 1's last number of workers, so with as many in
  all, and adds in the same way. It shows how many nodes stage 2 needs.

**Stage 2: 20,000 a second for 15 minutes**, after 20 minutes on the way up, over
2,000 workspaces, with ten Spanner nodes, full, and as many Go nodes as run 2 says
that two of three zones need to have. It is asked for with the numbers of stage 1,
and not before. If one of the four indexes is full below 20,000 a second, its
change comes first.

Half the workspaces of a run get nine tenths of its load, since even load would
hide that leases fill at different times.

## 5. What counts as passed

All machines take their minutes from the same clock, and the counted time is the
same minutes on every one. The plan of a run says beforehand how many generations
each generator starts in each of them. Runs 0a and 0b are judged each by itself. A
number that is missing fails its line. A run that misses a line is written down
with its cause, and is not run again until something was changed.

- **The rate was carried, in every minute.** In each counted minute at least 99.9%
  of the generations planned for it were started in it, and at least 99% of them
  admitted. The plan is the measure and not what the generators that reported had
  scheduled, so one that never starts fails the run, and one that falls behind
  cannot make it good in the next minute. Busy answers are under one in 200, as in
  run 20, and other errors under one in 1,000.
- **It was finished as fast as it was started.** A terminal belongs to the minute
  in which it fell due. Of each counted minute's, at least 99% had their final
  answer within ten seconds.
- **The money is right.** Before the drain the generators go on asking for every
  terminal until each has its final answer: `recorded` is not one, and one left
  without fails the run. Then, for the whole run and not only the counted time, each
  admitted authorization is compared by its id with the winner that the database
  holds, both ways. The kind and the charge are the ones that the generator sent,
  without an exception. None is missing, none is there twice, and none is there
  that no generator had. Counts by workspace would let one lost decision and one
  unexpected one hide each other. The booked charges are the sum of the winners',
  to the microdollar, and the audit has no problem and no fault usage.
- **The rows are there.** For every full settle the authorization and the
  reservation are settled with the charge, and the generation is there once with
  the same charge. No settle is in quarantine and none was passed over. Without
  this line a run could finish every pack and never write a customer's settle: the
  auditor puts one whose rows are missing in quarantine and calls its work done.
- **It is fast.** An admitted authorize takes under 5 ms at the median and under
  10 ms for nine in ten, over all generators together, before its rows. This is the
  front door's part of the design's target (section 3 there), which counts the
  gateway's too. How long the rows take is written beside it.
- **Nothing piles up.** The generator's file has the time of each terminal's
  answer, and the database the time at which each pack was finished. So for every
  pack with a terminal of the counted time, the one is at most 60 seconds after the
  other, for its oldest terminal. That is worked out afterwards for every pack, and
  no reading between them can miss one. The oldest undelivered message of either
  subscription is never older than 30 seconds in the readings of section 6. If a
  node has its 1,000 messages out for more than one reading in ten, that is written
  down as what held it.
- **The database has room.** High-priority processor time is under 45%, and no
  split is hot in Spanner's split statistics for more than one of their intervals.
  An average hides one full split. What the four indexes' last splits took is
  written down whether they pass or not.
- **The end is clean.** The generators are done, the nodes are drained in the
  ordinary way, and within ten minutes `WorkspaceStatus.Done()` holds for each
  workspace: no lease open, draining or not retired, no pack pending and no record
  staged. A closed lease alone does not say that.

## 6. What has to be written first

1. **The auditors' work divided by lease**, and their number of workers as a flag
   (section 2).
2. **The generator.** It takes a share of the rate and of the workspaces, so that
   several machines can work together, gives some workspaces more than others, and
   goes up to its rate over a set time. It can send full generations. It asks for
   each terminal until it has its final answer. It reports each minute what was
   planned, started, admitted, busy and failed, the terminals by the minute in
   which they fell due, and its latencies as counts by step, since several
   machines' percentiles cannot be joined. It writes a file of its authorizations:
   id, workspace, kind, charge, and the time and the text of the last answer.
3. **The comparison** of those files with the packs and the rows, by id, sorted on
   both sides, and each pack's time.
4. **The measurements**, one reading a minute, kept with the run: both topics and
   both subscriptions (messages, bytes, age, messages out for each node), the time
   that a round of commits takes, packs written and finished, the database's
   processor time by priority and by statement tag, its bytes replicated to other
   regions, and its split statistics.
5. **One command** that joins the reports, the comparison and the measurements and
   gives the verdict of section 5, line by line.
6. **The workspaces.** A command that writes funded ones and their keys into the
   test's database and refuses any other.
7. **A Terraform module for the project**, `infra/fastpath-load/`, with state of
   its own, the end times, and the nodes by count.

All of it is first run whole against the emulator, at ten a second, with each line
of section 5 seen to fail once on a fault made on purpose. None of it touches
production but the first, which ships as any release does.

## 7. What it does not answer

- **The loss of a zone.** The generator sends to a fixed list of front doors, so a
  third of its load would go to dead ones for as long as the run lasts. And a
  lease whose owner is gone without a word closes only when its longest hold has
  passed, after 2 hours and 21 minutes. That is a test of its own, at a lower rate
  that costs less, with a generator that follows the living doors as the balancer
  does.
- **One very busy workspace.** It waits for a note on several owners for one
  workspace, which the design has (4.3) and production does not use. The first
  candidate for where their number is kept needs no new column: an operator splits
  a busy workspace's credit over several rows already, and the number of those can
  be the number of owners. The note has to show what a small balance does when it
  is split over more leases, that two owners of one workspace land on two nodes,
  and that front doors which see different numbers for a while do no harm.
- **The comparison of finished packs' records.** It has one owner for the fleet and
  a limit of 200 packs and settles a second together, so at such a load it has to
  read a sample.
- **What Python does after a settle**, such as the follow-ups that it takes from
  their queue, the balancer, the gateways and Python itself at this rate, a second
  region, and a day of it. What a day at 20,000 a second leaves in the database is
  decided when the load is near.

## 8. What it costs

By list prices. An hour of an Enterprise Plus node in `nam6` is $4.104, and each
written byte is paid for in five more places at $0.04 per GiB. The record of
`marked_rows_v1.json` makes a settle write about 28 KB, which is $5.20 a million
settles in replication. With the authorize's rows, the indexes and the log, a
million full generations come to about $7.50 to $9.50. A million short ones are
$1.50.

| Stage 1 | How much | Cost |
|---|---|---|
| Spanner | 1 node for 1 h and 3 for 3 h | $41 |
| Spanner for the last trial of the tools | a tenth of a node for a day | $10 |
| Go nodes and generators | about 60 machine hours, at $0.13 to $0.27 | $15 |
| Generations | 15.6 million full, 0.9 million short | $120 to $150 |
| Traffic between zones, storage, logs | | $15 |
| **Together** | | **about $200 to $230** |

The full ones are 0.6 million in run 0b, 9.6 million in run 1 and 5.4 million in
run 2. Run 1 again costs about $100 and run 2 again about $60.

Stage 2 by the same reckoning is about $420 to $500: ten Spanner nodes for two and
a half hours ($103), about 180 machine hours ($45), 31 million generations ($230 to
$290), and the rest. A repeat costs nearly all of that again. How many bytes a
generation writes and how many nodes are needed are guesses until stage 1 has
measured them.
