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

- **Four indexes are ordered by time.** Their newest rows all go to one place, and
  one server takes all the writes of a place, however many nodes there are:

  | Index | Its order | Writes at 5,000 a second |
  |---|---|---|
  | `tr_reservation_by_expiry` | settled, expiry | 5,000 at the authorize, and 5,000 rows moved at the settle |
  | `tr_reservation_by_terminal` | settled, time of the end | 5,000 |
  | `tr_generation_by_terminal_at` | time of the end, with the whole payload | 5,000 |
  | `tr_lease_winners_by_work` | when a pack was finished | about 470 as it is finished |

  The first has two such places, one for the open reservations and one for the
  settled. The last holds the packs that still wait too, about 470 written and 470
  taken out a second, but those lie by workspace and can be spread. Stage 1 shows
  whether any of these places fills its server on the way to 5,000 a second. One
  that does not holds at least the writes that it got in the run, which is what is
  written down: fewer than in the table if the run fell short, and refunds have no
  rows anyway. If one does, it can be that no single index is to blame: Spanner's
  statistics are of splits, with the names of the indexes in each, and one split can
  hold parts of several. Then the run names those that it can be and those that it
  cannot, and what would tell them apart. At which higher rate the others would fill
  it does not show. The settle queue has the known way out: a column that spreads
  the rows over a number of ranges comes first in the index. Each change is one to
  production's schema and is designed and asked for by itself, with what was
  measured. `fast-admission-time-ordered-indexes.md` has the designs, and a fifth
  index, on the settle queue, which this test does not use.
- **Python writes most settles today.** The auditors write a settle's rows only for
  a stream that froze its prices when it was admitted
  (`fast-admission-terminals.md`, 4.1). For a request that does not stream Python
  writes them, one transaction each. The test has no Python and lets the auditors
  write all of them, which is where the design goes once those requests freeze
  their prices too. So it measures that later state. What Python's settles cost at
  such a rate, or how many processes they need, it does not say.
- **Every auditor does the whole fleet's work.** Each node sweeps all packs whose
  work is not done, ticks all leases that drain and retires all that closed. With
  two nodes that costs at most double. With forty, a node added adds nothing. The
  packs' work, which grows with the requests, is being divided by lease.
  Correctness does not rest on the division, since the work can be done twice
  without harm. Ticks and retirement grow with the leases only and stay with every
  auditor. What they cost in ten nodes shows in the processor time by statement.
- **Two workers a node are too few.** In run 20 a transaction that writes a pack's
  records took 23 to 35 ms and one that marks it done 23 to 24 ms. A worker does
  them one after the other, so at best about 20 packs a second, and fewer with a
  real settle's rows. At 5,000 a second over the workspaces of section 4 there are
  about 470 packs a second, and at 20,000 about 1,900. The time is spent waiting
  for the database, so more workers cost the node little, but eight on each of two
  nodes once pushed the database's processor time from 33% to 47% while they
  cleared a backlog. The number becomes a flag. It does not help one busy lease,
  whose packs one worker does in turn.
- **An auditor commits its leases one after another, with a fixed number of
  messages out.** It gives a message back when the commit that has it is done. It
  commits all leases with something new in rounds, and each lease takes several
  calls to the database in turn. A lease without a request has something new as
  well: its owner sends a checkpoint of it at each renewal, about every five
  seconds, and in run 20 one workspace had 13 leases open at the end. So with many
  workspaces a round can take seconds, and 1,000 messages out can then hold a node
  back. An owner that renews its leases reads the drain log of each in turn too. How
  many leases there are at this load nobody has measured, and the plan does not
  guess. The limit becomes a flag, the test's nodes get much room, and the rounds,
  the renewals and the leases in them are measured.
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
  machine type and limits, and with production's start script but for three flags:
  the number of workers, the messages out, and `-compare-records=false`, as there
  is no Python to compare with and the comparison is on by default. They get no
  address for the edge and none for its snapshot, which leaves both off. What
  Python, the gateways and the edge add was measured on real traffic.
- Everything carries an end time of its own: the machines delete themselves after
  a set time, and a scheduled job deletes the Spanner instance, the topics and their
  subscriptions. Deleting only the database would leave the nodes on the bill, and
  the records of stage 2 would cost about $56 a month in a topic that keeps them
  for 31 days. A budget's alert comes hours late and stops nothing.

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
(`store.InsertLeasedAuthorization`). Every one is marked, whether it streams or
not (section 2 says what that stands for), and its settle carries a record with the
lengths of the one in `fastpath/testdata/marked_rows_v1.json` and invented
contents. The mix's refunds, 1.5%, get no rows: Python closes a refund's rows and
is not here, and an open row keeps its lease from retiring.

**Stage 1: what a generation costs, and what a node carries.**

| Run | Rate | Workspaces | Spanner nodes | Go nodes | Before the count | Counted |
|---|---|---|---|---|---|---|
| 0a | 1,000 | 1 | 1 | 2 | 10 min, short | 5 min, short |
| 0b | 1,000 | 1 | 1 | 2 | 10 min, full | 5 min, full |
| 1 | 5,000 | 500 | 3 | 10 | 20 min from 1,000 up, 10 min at 5,000, full | 10 min, full |
| 2 | 5,000 | 500 | 3 | 5 | 5 min from 1,000 up, 5 min at 5,000, full | 10 min, full |

- Runs 0a and 0b differ in the rows alone, so 0b shows what a marked request's rows
  add. Run 0a is close to run 20 and not a repeat of it: the release no longer
  writes empty packs or does the auditors' work twice, and each request holds its
  money two seconds longer (section 5). Run 20's cost is written beside it, and no
  distance between them passes or fails. **Its measured bytes give the price of runs 1
  and 2 before they start, and its processor time the number of Spanner nodes they
  need**: above 28% on its one node, three would be over 45% at 5,000 a second. If
  either comes to more than was agreed, they are asked for again.
- Run 1 has 500 a second for each node, which is what run 20 had. In runs 1 and 2 a
  node has 16 workers and 10,000 messages out, the most that its flag takes, so
  that these two settings are not what stops it. What production's should be comes
  out of what is measured. The ten minutes at the full rate before the count show
  whether it is enough. If the unfinished packs or a subscription still grow at
  their end, the run stops there, says which, and is asked for again with other
  numbers and its price (section 8).
- Run 2 has 1,000 a second for each node, which no run had with every node in
  every role. It shows how
  many nodes stage 2 needs, but only if the nodes were the limit: a run in which
  the database was full first, or in which the commit rounds grew longer than the
  messages out allow, says that instead.

**Stage 2: 20,000 a second for 15 minutes**, after 20 minutes on the way up, over
2,000 workspaces, with ten Spanner nodes, full, and as many Go nodes as run 2 says
that two of three zones need to have. It is asked for with the numbers of stage 1,
and not before. An index that filled its server in stage 1 is changed first. For
the others stage 2 is the first measurement above 5,000 a second, and one of them
may end it.

Half the workspaces of a run get nine tenths of its load, since even load would
hide that leases fill at different times.

## 5. What counts as passed

All machines take their minutes from the same clock, and the counted time is the
same minutes on every one. The plan of a run says beforehand how many generations
each generator starts in each of them. Runs 0a and 0b are judged each by itself. A
number that is missing fails its line. A run that misses a line is written down
with its cause, and is not run again until something was changed.

- **Everything has its time in the plan.** Before a run each generation is given
  the moment at which it starts, and the moment at which its terminal is due: its
  start, the length that the mix gives it, and two seconds, the same two for every
  one from the first to the last. The plan is checked before the run starts: in
  each counted minute at least 99.5% of the rate starts and at least 99.5% of it
  falls due. Nothing that happens in the run moves either moment. So a generation
  that waits for a grant, for its rows or for the generator itself is late, and is
  counted as late.
- **The rate was carried, in every minute.** In each counted minute at least 99.9%
  of the generations planned for it were started in it, and at least 99% of them
  admitted. The plan is the measure and not what the generators that reported had
  scheduled, so one that never starts fails the run, and one that falls behind
  cannot make it good in the next minute. And in each counted minute the terminals
  that fall due, of generations that were admitted, are at least 98.5% of the
  rate. Those of the first minutes started before the count, so a gap in the
  warm-up shows here. Busy answers are under one in 200, as in
  run 20, and other errors under one in 1,000. Of the admitted ones' terminals at
  least 99.9% were first sent within a second of the moment they were due, and at
  least 99% had their final answer within ten.
- **It was finished as fast as it was planned.** This is one measure over the whole
  way, from the moment a terminal is due in the plan to the time at which the
  database says that its pack is finished. An answer can come long before that, and
  a backlog that is looked for between two steps can hide between two others. Every
  admitted generation due in the counted time is finished at most 60 seconds after
  it was due. And at the end of the counted time those that were due and not
  finished are at most five seconds' worth of the rate more than at its start, and
  at least 98.5% of the rate is finished in it. Otherwise a fleet that finishes 98
  of 100 passes as long as the run is short. It is worked out afterwards for every
  generation by its id, so no reading in between can miss one.
- **The money is right.** Before the drain the generators go on asking for every
  terminal until each has its final answer: `recorded` is not one, and one left
  without fails the run. Then, for the whole run and not only the counted time, each
  admitted authorization is compared by its id with the winner that the database
  holds, both ways. What the generator sent, what its final answer said and what the
  database holds are the same kind and the same charge, and for a settle the same
  digest of its record, which is also worked out anew from the body that is stored,
  without an exception. None is missing, none is there twice, and none is there that
  no generator had. The lease's own records of the decision, from which a later
  question is answered when the packs are gone, agree with the winner: a settle has
  exactly one `generation` and one `activity`, and a refund exactly one
  `disposition`. Counts by workspace would let one lost decision and one unexpected
  one hide each other. The booked charges are the sum of the winners', to the
  microdollar, and the audit has no problem and no fault usage.
- **The rows are there.** For every full settle the authorization is settled with
  the winner's charge, and the generation is there once with the same charge. The
  reservation is settled too, with nothing reserved and nothing booked, since the
  lease books the money. No settle is in quarantine and none was passed over.
  Without this line a run could finish every pack and never write a customer's
  settle: the auditor puts one whose rows are missing in quarantine and calls its
  work done.
- **It is fast.** An admitted authorize takes under 5 ms at the median and under
  10 ms for nine in ten, over all generators together, before its rows. This is the
  front door's part of the design's target (section 3 there), which counts the
  gateway's too. How long the rows take is written beside it.
- **What held it, if something did.** The age and number of undelivered messages
  of both subscriptions, the messages out, the number of unfinished packs and the
  times of section 6 say where work waited. They pass or fail nothing by themselves.
  A long round alone does not say why: it can have many leases, a slow database or
  commits that were tried again, and the records are staged by another subscriber
  with transactions of its own. A cause is named only when these numbers show it.
- **The database has room.** High-priority processor time is under 45%, and no
  split is hot in Spanner's split statistics for more than one of their intervals.
  An average hides one full split. The ranges that the four indexes write to are
  followed from one interval to the next, since splits move, and what is written
  down is what section 2 says a run can show.
- **The end is clean.** The generators are done, the nodes are drained in the
  ordinary way, and within ten minutes `WorkspaceStatus.Done()` holds for each
  workspace: no lease open, draining or not retired, no pack pending and no record
  staged. A closed lease alone does not say that.

## 6. What has to be written first

1. **The packs' work divided by lease**, and the auditors' number of workers and the
   messages a subscriber has out as flags (section 2).
2. **The generator.** It takes a share of the rate and of the workspaces, so that
   several machines can work together, gives some workspaces more than others, and
   goes up to its rate over a set time. It makes the plan of section 5 before it
   starts, and writes it down. It can send full generations. It asks for each
   terminal until it has its final answer. It reports each minute what was
   planned, started, admitted, busy and failed, the terminals that were due and
   those first sent within a second of it, and its latencies as counts by step,
   since several machines' percentiles cannot be joined. It writes a file of its
   generations: id, workspace, kind, charge, when it was to start and did, when
   its terminal was due and was first sent, and the time and the text of the last
   answer.
3. **The comparison** of those files with the packs and the rows, by id, sorted on
   both sides, and each pack's time.
4. **The measurements**, one reading a minute, kept with the run: both topics and
   both subscriptions (messages, bytes, age, undelivered, given back, messages out
   for each node). Of the rounds of commits: their time, leases and batches, and how
   many leases had only a checkpoint. The time of an owner's renewal with the drain
   logs that it reads, of the staging, and of each kind of transaction. Packs
   written and finished, and leases open, for each node and for the busiest leases.
   Each Go node's processor time, and how many of its workers are busy. The
   database's processor time by priority and by statement tag, its bytes replicated
   to other regions, and its split statistics.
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
  workspace, which the design has (4.3) and production does not use. Three things
  have to be settled there: what a request is answered when the owners that it may
  ask have no room, what becomes of the money that an owner holds when their number
  falls, and how two owners of one workspace land on two nodes.
- **The comparison of finished packs' records.** It has one owner for the fleet and
  a limit of 200 packs and settles a second together, so at such a load it has to
  read a sample.
- **What Python does**: the settles of requests that do not stream, as long as it
  writes them, and after a settle the follow-ups that it takes from their queue,
  the balancer, the gateways and Python itself at this rate, a second region, and
  a day of it. What a day at 20,000 a second leaves in the database is decided
  when the load is near.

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
| Generations | 15.9 million full, 0.9 million short | $120 to $155 |
| Traffic between zones, storage, logs | | $15 |
| **Together** | | **about $200 to $235** |

The full ones are 0.9 million in run 0b, 9.6 million in run 1 and 5.4 million in
run 2. Run 1 again costs about $100 and run 2 again about $60.

Stage 2 by the same reckoning is about $420 to $500: ten Spanner nodes for two and
a half hours ($103), about 180 machine hours ($45), 31 million generations ($230 to
$290), and the rest. A repeat costs nearly all of that again. How many bytes a
generation writes and how many nodes are needed are guesses until stage 1 has
measured them.
