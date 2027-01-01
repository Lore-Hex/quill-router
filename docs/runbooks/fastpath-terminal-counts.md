# What production sends: the minute's counts

Step 1 of `docs/design/fast-admission-terminals.md`. Before settles and
heartbeats move to the fast path, each gate runs a generated corpus through
both sides of what it compares (section 8). These counts say what kinds of
request production sends, so the corpus can be checked against them, and how
many leased settles could have been answered by the edge.

Nothing here is an alert. Each line is read when a gate is prepared.

## The control plane's three lines

Each control plane process counts in memory and writes at most one line per
tally once a minute, only when that tally has something counted
(`src/trusted_router/services/shape_counts.py`):

```text
INFO trusted_router.services.shape_counts metric=settle_shapes more=0 counts={"<signature>":<n>,...}
INFO trusted_router.services.shape_counts metric=heartbeat_verdicts more=0 counts={"<verdict>":<n>,...}
INFO trusted_router.services.shape_counts metric=leased_wire more=0 counts={"<kind>":<n>,...}
```

Each line is one whole record strictly under 3,500 encoded bytes, newline
included. `more` describes the selected snapshot: `more=1` means entries
from that snapshot did not fit on this line (a backlog); `more=0` means
every entry in the snapshot fit, though concurrent additions made after the
snapshot can still remain pending in the tally. Names are written in the
tally's insertion order, not sorted. A name that is counted again during a
write moves to the end of the tally behind older unsent names, so hot kinds
do not starve older ones. Each tally names at most 500 distinct kinds at
once and folds the rest into `other`, so it holds at most 501 entries.

### Output path, budget and guarantee

One daemon thread per process is the only writer. It is started explicitly
in the serving lifecycle of surfaces that register a counting path
(`combined`, `internal`, and enabled `settle-drain`) (`shape_counts.start`),
before requests or worker work begin, never by a request and never on
non-counting surfaces or bare module imports. It writes to a duplicate of
standard error taken once with `os.dup(2)` without changing its blocking
flags. The lines do not pass through `logging`, a Python buffered stream,
or an `atexit` handler, and no import runs on the writing path. Because
they bypass `logging`, they go to Cloud Logging and not to Axiom or Sentry,
and the settle drain worker's scrubbing of unknown log records does not
touch them. Fork is unsupported: the service runs one process and never
forks.

Each encoded line is attempted once with a single `os.write` and no loop.
When the whole line is written, its counts are subtracted from the tally.
When `os.write` returns 0 or raises `OSError` (including `BrokenPipeError`),
nothing was written, the counts stay in the tally for a later pass, and
that tally is not retried within the pass. On a positive short write, that
line's counts are retired (lost, never replayed), so counts are at most
once and never doubled.

Fixed output budget per process:

- Ordinary passes run at most once every 60 seconds, scheduled 60 seconds
  after the last pass finished so missed ticks do not accumulate. Each pass
  writes at most one line per tally, and one of each of the two running totals
  (below): at most 5 lines, each under 3,500 encoded bytes, so under 17,500
  bytes a minute a process.
- Shutdown asking adds at most 2 extra passes in the life of a process: one
  non-waiting ask before the server drains requests in flight, and one
  waiting ask (at most 0.5 seconds) only with positive evidence that the
  drain completed cleanly (connections and tasks drained without
  `force_exit` or graceful-timeout cancellation, lifespan shutdown completed
  without failure, and every dedicated settle-drain worker started by the
  process finished). That adds at most 10 lines, under 35,000 bytes, once at
  shutdown. Even a clean drain writes at most two extra lines per tally, so
  a large backlog (such as 500 long signatures) cannot be emptied at exit.

Counting does no output and starts no thread on a request's thread. The
writer holds no lock a request takes while it validates, formats, or
writes. It adds under 17,500 bytes a minute a process to standard error,
which every request's own log lines already write to synchronously, and at
most 35,000 more at shutdown. That can add to the backpressure on request
logging when the log's reader is behind; it is bounded traffic, not
isolation.

A line is written only from names its tally's validator allows (built from
the wires' own schemas and the checks that run before counting) and from
positive whole numbers. A refused name, a non-string name, or an allowed
name too long to fit a line alone is counted as `invalid` and never
written: `invalid` in a line is a defect to report, not a kind of request.

To read them in Cloud Logging:

```text
resource.type="cloud_run_revision"
textPayload:"metric=settle_shapes "
```

### Reading lines and evidence limits

Take each valid line on its own, add counts by name across lines and
processes, and refuse any malformed, truncated, or concatenated line whole.
On a Linux pipe or FIFO, one successful write under 3,500 bytes (below
Linux's 4,096-byte `PIPE_BUF`) is contiguous, though it can land between
fragments of another writer's larger record. On other destinations (a
regular file, a socket, a terminal, macOS pipes) delivery is best effort. A
short write can leave a fragment that spoils the next record until a
newline, which strict whole-line rejection discards.

What the counts are evidence of depends on how they are used (section 8.1
of `docs/design/fast-admission-terminals.md`):

- **Generator coverage (`settle_shapes`, `heartbeat_verdicts`)**: checks the
  union of observed request shapes and heartbeat verdicts across 7 to 30
  days. A kind seen once in a valid line was sent. Silence proves nothing by
  itself.
- **Leased-wire share estimates (`leased_wire`)**: estimates shares of
  leased settles by wire, age, and heartbeat class, and authorize ticket
  outcomes. Output loss, short writes, backlog, or exit with pending counts
  can bias those shares, particularly under overload or long backlogs.
- **Later production comparison gates**: read totals of their own, which count
  each request as it arrives and as it ends, and are written whole each time
  (added in steps 9, 10, and 13; `heartbeat_rules`, below). Step 1's counts by
  kind, each written once, cannot stand in for them.

Each of the following is a limit on the evidence, and a reader watches for
it:

- `other`: distinct kinds exceeded 500 in a tally, so later kinds were
  folded into `other` and are not named individually.
- `invalid`: a name failed validation or exceeded one line alone; inspect
  and fix the producer or validator defect.
- `more=1`: entries from the selected snapshot did not fit on that line (a
  backlog). Concurrent additions made after the snapshot can also remain
  pending even when a line reports `more=0`. A full tally of 500 long names
  takes about 23 healthy minutes to drain at about 22 kinds a line.
- Stalled or broken log: a gap in lines, or a malformed or cut line after a
  short write, can mean a backed-up or closed stderr reader rather than a
  quiet minute.
- Process exit (ordinary or forced): a process loses whatever counts remain
  pending in its tallies when it exits. Even an ordinary exit after a
  completed drain adds at most two extra lines per tally (at most about 44
  long signatures), which cannot empty a large backlog, and a process killed
  or exiting after a failed, cancelled, or incomplete drain skips the
  waiting flush altogether. Lost counts can cover more than one minute when
  a backlog or output stall accumulated.

### The gate's read

A gate reads seven days of `settle_shapes` lines, and thirty days once that
many exist. Heartbeat and leased-wire lines (`heartbeat_verdicts`,
`leased_wire`) are read separately. Run one read per day so each day's file
can be seen whole against its limit (a day has about twelve thousand lines):

```bash
gcloud logging read 'resource.type="cloud_run_revision" AND textPayload:"trusted_router.services.shape_counts metric=settle_shapes" AND timestamp>="2026-12-19T10:30:00Z" AND timestamp<"2026-12-20T10:30:00Z"' --project=quill-cloud-proxy --limit=60000 --format='value(textPayload)' > settle_shapes-2026-12-19.txt
```

Each read must exit 0 and return fewer lines than `--limit`, or that day is
read again with a higher limit.

Check the day files against the corpus:

```bash
uv run python -m tests.terminal_corpus.observed --check settle_shapes-2026-12-19.txt
```

Pass every day's file on the command line. Every non-blank line must be a
valid count line and every daily file must hold at least one valid
`settle_shapes` line, so a file with heartbeat lines alone or a damaged
count prefix is refused. The tool builds both wires' cases and checks each
case's signature, and prints evidence limits without request counts.

Exit codes:

- `0`: every named kind is generated by the corpus and no line counted kinds
  without naming them (`other` or `invalid`). `more=1` is a backlog that
  later lines carry, and does not fail the read.
- `1`: the gate waits. One or more kinds have no case, a listed kind built a
  case with another signature, or a line counted kinds under `other` or
  `invalid` (find its cause above before clearing the gate).
- `2`: an input file cannot be read, holds no valid `settle_shapes` count
  lines, or contains a damaged or non-count line. Standard error prints only
  the file name, line number, and a fixed reason, never any text or count
  from the input.

If `--check` exits 1 because one or more kinds have no case, add the missing
kinds to `tests/terminal_corpus/observed_kinds.txt` and write both checked-in
answer files again:

```bash
uv run python -m tests.terminal_corpus.observed --add settle_shapes-2026-12-19.txt
uv run python -m tests.terminal_corpus.generate_golden
PYTHONPATH=src uv run python -m tests.terminal_corpus.async_v1_answers --write
```

Run the corpus tests and confirm that no prior generated case changed and
that no counts or production data entered the repository:

```bash
uv run python -m pytest -q -n 4 tests/test_terminal_corpus_*.py
```

Finally, run `--check` again over every daily file after regenerating the
answers and passing the corpus tests, because `--add` can succeed while
`other` or `invalid` still fails `--check`:

```bash
uv run python -m tests.terminal_corpus.observed --check settle_shapes-2026-12-19.txt
```

The gate waits until the new kinds and updated answers pass the corpus tests
and that final `--check` over every daily file exits 0.

### `settle_shapes`

One count for each settle or refund Python answers.

The older wire, counted once its authorization is read:

```text
wire=older kind=<settle|refund> again=<0|1> endpoint=<first|other|none> route=<route type> fields=<40 characters> extra=<0|1>
```

- `again`: the row was already settled, so this is a replay.
- `endpoint`: the endpoint the settle names is the one authorized first,
  another, or none was named.
- `fields`: one character for each field of `GatewaySettleRequest`, in the
  schema's order, leaving out the authorization id and the two cache
  affinity fields.
- `extra`: the body carried a field the schema does not name.

A settle the older wire answers 503 because its key already has its limit
of settles in flight is refused before it is tried, and is counted as
itself, with no shape:

```text
wire=older kind=settle admission=limited
```

The gateway retries it, and the retry is counted by its shape. So the
shapes add up to the settles Python tried, and this name to the ones it
turned back first.

`async-v1`, counted once its ticket has verified:

```text
wire=async-v1 kind=<settle|refund> mode=<sync|async> candidates=<1|s> route=<route type> stream=<t|f> raw=<5> usage=<6> charge=<class> observed=<22>
```

- `mode`: the header's. `sync` is the gateway's second try.
- `candidates`: the snapshot has one candidate or several. The snapshot
  lists them by id, so which was authorized first is not known here.

A field's character:

| Character | The field was |
|---|---|
| `-` | not sent |
| `n` | sent as null |
| `t`, `f` | true, false |
| `0`, `1` | the number 0, the number 1 |
| `s`, `m`, `l` | 2 to 999; 1,000 to 99,999; 100,000 and over |
| `p` | sent, and not a whole number: a string, a list, an object, a fraction |

A route type is one of the names listed in `shape_counts.ROUTES`
(`chat.completions`, `responses`, `responses.web_search.planner`,
`batch.native.embeddings` and the rest). A name composed under a family
reads as the family, alone or with a role: `fusion`, `fusion.final` and
`fusion.<role>` read `fusion`, and so `subagent`, `advisor` and `combo`. A
route that names whose it is reads as a fixed word: the selector's route
reads `select`, and a partner's routes read `partner.top_level` and
`partner.internal`, whoever the partner. The field is free text on the
older wire, so any other text reads `other` and is never written. A new
route type reads `other` until it is added to the list. On `async-v1` the
schema allows four: `chat.completions`, `responses`, `messages` and `decide`.

### `heartbeat_verdicts`

One count for each heartbeat Python answers once past body validation and
the initial internal gateway credential check (`gateway.py`).

| Name | Meaning |
|---|---|
| `accepted`, `replay` | the row took it, or had it already; the stream is not leased (200) |
| `leased.accepted`, `leased.replay` | the same, and the lease's owner accepted it too (200) |
| `leased.owner_unavailable` | the row took it and no owner answered: a 503 the gateway retries |
| `refused.python.<reason>` | the route or the row's transaction refused it: `unknown_authorization` (404), `boot_not_accepted` (401, gateway boot authentication failed), `out_of_cohort` (409, typed storage unavailable or transaction rejected), or a transaction reason (`already_terminal`, `stale_seq`, `endpoint_mismatch`, `usage_regression`, `usage_exceeds_cap`, or `other`; 409) |
| `refused.owner.<reason>` | the row took it and the lease's owner refused it (`stale_seq`, `already_terminal`, `out_of_cohort`, `endpoint_mismatch`, `usage_regression`, or `other`; 409) |
| `not_taken.disabled` | heartbeats are off: a 503 before the row is read |
| `not_taken.bad_started_at` | the heartbeat's start time is no time: a 400 after the row and boot-auth checks |
| `not_taken.bad_usage` | a leased heartbeat has a count, or input plus output, above `2^63 - 1`, which the lease's owner could not keep: a 400 after the row and boot-auth checks |

Not counted (in no line): requests rejected by `GatewayHeartbeatRequest`
body validation (400), requests that fail the initial internal gateway
credential check (`require_internal_gateway`, 401/403), and requests
that abort on a storage or unexpected error before a verdict is reached
(`heartbeat_rules`, below, has those as `failed`, but for a stream that no owner
has: its row was read, so it is `not_leased` there whatever came after).
Gateway boot-auth failures on an existing authorization row happen after
the initial credential check and are counted as
`refused.python.boot_not_accepted`.

The reasons are the ones the gateway is told (`stale_seq`,
`usage_regression` and the rest). An owner's refusal is counted by the
reason Python maps it to (`stale_seq`, `already_terminal`,
`out_of_cohort`), so `already_terminal` covers both a decided hold and a
deadline that passed, or, once owners are asked by which rule
(`TR_FASTPATH_HEARTBEAT_RULES`), by that rule: `stale_seq`,
`endpoint_mismatch` or `usage_regression`. For a second-marked stream
(`lease_mark = 'settle,hb'`, step 12), Python skips the row's transaction and
runs its pure checks before forwarding to the owner, so `leased.accepted`,
`leased.replay`, `leased.owner_unavailable`, `refused.python.<reason>` (for
Python's pure checks), and `refused.owner.<reason>` (for owner-enforced rules)
are counted directly without a row write.

### `heartbeat_rules`

While the owner's rules are compared with the row's
(`TR_FASTPATH_HEARTBEAT_RULES`; `docs/design/fast-admission-terminals.md`
sections 5.2 and 8, step 12's gate), each process also writes, once a minute,
what its heartbeats came to since it started. Unlike the lines above, this one is
whole each time, so the next one has what a lost one had. It is no addition to the
one before it. It is written though no heartbeat has come (`totals={}`), by the
processes that take heartbeats: the `internal` service's, and a `combined` one's.
One of those that says nothing was not serving, or what became of it is to be
looked up.

```text
INFO trusted_router.services.shape_counts metric=heartbeat_rules process=<hex> last=<0|1> at_ms=<epoch> totals={"arrived":<n>,"<word>":<n>,...}
```

Once a process has ended at least one compared heartbeat (`same` or `differs`)
for a stream in step 12's hundredth (`fastpath_marks.heartbeat_held_back_hour`),
the line appends a second JSON object on the same line, keyed by end word and
the stream's UTC admission hour (`<word>@YYYY-MM-DDTHH`, keeping the 28 most
recent admission hours):

```text
INFO trusted_router.services.shape_counts metric=heartbeat_rules process=<hex> last=<0|1> at_ms=<epoch> totals={"arrived":<n>,"<word>":<n>,...} held_back={"same@YYYY-MM-DDTHH":<n>,"differs@YYYY-MM-DDTHH":<n>,...}
```

`arrived` counts each heartbeat past the checks that `heartbeat_verdicts` names
first, before anything is decided of it. Each is counted once more as it ends, by
one word, so what `arrived` has above the sum of the others was in flight. One
that fails before it is known what it comes to ends `failed`.

| Word | Meaning |
|---|---|
| `same` | both held one sequence before, and both took it, the owner keeping the counts and the endpoint that the row did, or both refused it by one rule |
| `differs` | both held one sequence before and that is not so, or the owner did not say what it holds in a form that can be read; an error line `fastpath.heartbeat_rules_differ` names the authorization |
| `other_sequence` | the two held another sequence before, so nothing is compared |
| `decided` | the hold had its terminal already |
| `no_verdict` | no owner answered, or one that answered `retry` or that its deadline passed (also for a second-marked stream whose owner returned 503 with no verdict) |
| `not_asked` | Python refused it by a rule that stays Python's (the row transaction or, on a second-marked stream, Python's pure checks before asking the owner) |
| `not_leased` | no owner has the stream, whatever became of the heartbeat |
| `not_taken` | refused before the row's transaction |
| `heartbeat_marked` | the stream carries the second mark (`lease_mark = 'settle,hb'`), Python's pure checks passed, and the lease's owner returned a verdict (accepted or rejected) directly without a row transaction (step 12) |
| `failed` | ended before any of these was known: a read or a transaction that broke |

`held_back` counts only compared ends (`same` and `differs`) of heartbeats
belonging to step 12's hundredth (a leased stream carrying `lease_mark =
'settle'` alone whose workspace is second-marked, whose authorization id is
held back at step 12, and whose `created_at` admission time is readable). Each
key names the end word and UTC admission hour (`<word>@YYYY-MM-DDTHH`). Every
count in `held_back` is also in `totals` (both cumulatively and per step
between lines) and never includes `arrived`.
`scripts/fastpath/comparison_day.py --of heartbeat --size` reads
`heartbeat_marked` from `totals` and `same` plus `differs` from `held_back`
entries whose admission hours start at least 60 seconds after `S` (the clock
error it allows) and before `E`, so with `S` on the hour the first hour it
counts is the next one, to check a step 12 size's thousand owner verdicts and
ten held-back compared (with `--tenth` a hundred and none).

The four from `other_sequence` to `not_asked` are no differences, but step 12's
gate asks what became of the stream of each, so each has a line of its own,
numbered among its process's of that word. A number that is missing is a line that
was lost:

```text
fastpath.heartbeat_rules_apart process=<hex> end=<word> number=<n> authorization_id=<id> seq=<n>
```

`last=1` says that the server had drained, and so that the line has everything. Of a
process whose lines stop without it, or an instance that started and has none, it is
not known how it ended: by force, or drained with its last line lost, or its writer
never started. Cloud Run's log of the instance says which. What reached it after its
last line is not known either way: Cloud Run's log of requests keeps a tenth of the
quick ones that succeed (`infra/logging_sampling.tf`). A day that is to count may have
five such processes, each explained by the instance's log as something that no
heartbeat did (section 8.1 of that design).

### `leased_wire`

```text
settle wire=<async-v1|older> age=<live|expired|unknown> seq=<0|1|2-9|10+|lease>
settle_already_decided wire=<async-v1|older> age=<live|expired|unknown> seq=<0|1|2-9|10+|lease>
authorize async=<ticket|ticket_ineligible|not_admitted|false_only|replay|no_header>
```

`settle` is counted once for each leased settle the lease let win, where
its records are written: by the request, or by the drain. A marked row's
(`docs/design/fast-admission-terminals.md` section 4.2) has its records written
by the lease's auditor, so it is counted each time the request is told that it
won: a retry that comes before the auditor has written them is counted again.
`settle_already_decided` is a settle whose answer was the authorization's
disposition, with a booking, and not a win of its own. Most often an earlier
try of the same settle won. It is no part of the share the edge could
answer. The lease may be closed or still draining. A zero reap
met by a settle is recorded as a refund (not a successful settle) and is not
counted here, nor is a snapshot reap.

A settle of the hundredth that step 8 leaves with Python is counted beside its
`settle`, in a line of another kind (`settle_held_back`, below).

`age` is an estimate of whether a ticket would still have verified when the
settle arrived. `leased_wire.py` compares the hold's elapsed time from the
row's creation time (`authorization.created_at`) to `arrived_at` (read
before the lease is asked, or the settle intent's write time for a drain)
against the nominal post-issuance lifetime (default ticket TTL of five
minutes less the one-minute backdating allowance, so four minutes). Real
tickets in
`async_settle.py` are signed using integer-second issuance time
(`int(time.time())`), which can differ slightly from the row's creation
time due to sub-second truncation and authorize latency between row
creation and signing. Near the four-minute boundary, `age=live` and
`age=expired` are therefore estimates rather than an exact boundary
determination of whether an older-wire settle could have carried a live
ticket.

An additional late-side skew occurs on the drain path when memory handoff
is on: the `async-v1` route answers a settle once it holds it in memory,
and its intent is written to the database afterwards, so the intent's
timestamp is the write time rather than the route arrival time. A settle
that arrived just inside the ticket's window and waited in that queue can
read `expired`, which makes the estimated `live` share look smaller rather
than larger.

`seq` is the last heartbeat on the row the settle read, by class, or `lease`
(`seq=lease`) when the authorization carried the second mark
(`lease_mark = 'settle,hb'`, step 12), because second-marked heartbeats live in
the lease and are not written to the row (their sequence classes are counted on
the nodes' `fastpath owner:` and `fastpath drain_settle_seq:` lines in
`fastpath-alerts.md`). A heartbeat written while the settle ran is not in it.

`authorize` is counted once for each leased hold Python's authorize
answered, by what it said of a ticket.

### `settle_held_back`

While settles can be marked (`TR_FASTPATH_MARKED_SETTLES`), each process also
writes, once a minute, how many settles of a step's hundredth it has written
since it started: a row of a workspace whose settles are marked, which would
have been marked but for its id (`services/fastpath_marks.py`, `held_back_of`).
Each is counted under the UTC hour in which its request was admitted (the row's
`created_at`), whenever its settle is written. As `heartbeat_rules` above, the
line is whole each time and is written though nothing was counted, and `last=1`
says that the server had drained:

```text
INFO trusted_router.services.shape_counts metric=settle_held_back process=<hex> last=<0|1> at_ms=<epoch> totals={"step=8 admitted=2026-12-21T14":<n>,"step=8 admitted=2026-12-21T15":<n>}
```

Step 17's hundredth ("Requests that do not stream" in `fastpath-deploy.md`) is
counted in the same line under names of its own, `step=17 admitted=2026-12-28T14`:
the rows of requests that do not stream, which had their prices frozen and would
have been marked but for their id. Step 15's hundredth ("Claude-style requests
(/v1/messages)" in `fastpath-deploy.md`) is counted in the same line under
`step=15 admitted=2026-12-29T14`, covering both streaming and non-streaming
`/v1/messages` rows.

A process keeps its last 48 names, by the hour that they say, and drops the ones
before: the line stays under its limit however long the process lives. While
requests that do not stream (`TR_FASTPATH_NOT_STREAMING_PERCENT`) or
`/v1/messages` requests (`TR_FASTPATH_MESSAGES_PERCENT`) have a share too,
it keeps 72, which are 36 hours of each when two steps run together or 24 hours
of each when all three do. A size that
lasts longer than that counts too few of its first hours, and never too many. A row
that says no time of admission is counted under no hour.

A row admitted before its workspace was marked, and settled after, is counted
too: Python wrote it the same. One counted as `settle_already_decided` is not
counted, though that write was its row's first. The settle drain's worker writes
most leased settles' records, and counts by the marks of the router's revision
that it was deployed from (`scripts/deploy/settle_drain_config.py`): between a
size's deploy of the routers and of the worker it counts by the list before,
which leaves some out and adds none.

A size of step 8 needs ten of them compared (`fastpath-deploy.md`, "A size has
its numbers"), one of step 17 ten of its own with `--not-streaming`, and one of
step 15 ten of its own with `--messages`: each reads its step's names alone. The comparer's windows are by when a lease's pack was done, and
a settle's row may be written long after that, so the time at which a settle
was counted says nothing of the window that it is in. Its admission does:
a lease lets a settle win only after it admitted the request, so one admitted
after a size began is in a window of that size.
`scripts/fastpath/close_off.py held-back` takes, for each process, its last
line before the size's end, and of it the hours that began ten minutes or more
after the size's start (the ten minutes are for a router's clock) and before
its end. It refuses the read if any line is not whole, if a name is not a
step's and an hour's, or if a process's totals fall, but for the oldest hours,
which a process drops. A settle admitted in the hour in which the size began
is left out: with every line there the sum is of no more than were held back
in that size, never a share. A record that Python sent short was not
compared, and no line says whose it was: it may be one of those, or a settle's
that was not held back. So the sum less every record that Python sent short
(`--short`, the `python_short` of the `windows` command; left at 0 it takes
none off) is the least that were held back and compared, and no count of
them. A
read that lost a line can have
lost the one that shows a total to have fallen, so the reader is run only
after a read that is whole (`fastpath-deploy.md`).

## The edge's line

The edge's decide line already counts tickets it asked for (`asked`,
`late`, `failed`, `declined`, `discarded`, `spliced`, `unspliced`). It now
also counts each answer that went out with no ticket asked for, by why:

| Name | Why |
|---|---|
| `unasked.none` | the request did not ask for `async-v1` |
| `unasked.false_only.<reason>` | the request's own shape rules a ticket out |
| `unasked.snapshot` | the policy has no edge ticket for the workspace |
| `unasked.authorization_id` | the authorization's id cannot be carried by a status URL |

### `edge_heartbeats`

For step 13's heartbeat comparison (`fastpath/internal/edge/heartbeat.go`,
`heartbeat_compare.go`; `docs/design/fast-admission-terminals.md` sections
5.2 and 8), each node writes two lines to `fastpath_journal` once a minute
(and a final pair with `last=1` once every in-flight heartbeat comparison has
ended):

```text
fastpath edge heartbeats: arrived=<n> answered=<n> ends={...} diffs={...} reasons={...}
fastpath edge heartbeats total: metric=edge_heartbeats process=<hex> last=<0|1> at_ms=<epoch> totals={"arrived":<n>,"<word>":<n>,...} held_back={"<word>":<n>,...}
```

As `heartbeat_rules` above, the totals line is whole each time (not an
addition to the line before it) and is written even when no heartbeat arrived
(`totals={}`). `held_back` has the ends of step 14's hundredth, which are in the
totals too, and is `{}` until the edge answers. `arrived` counts each heartbeat entering the edge handler, and
each is counted once more as it ends:

| Word | Meaning |
|---|---|
| `same` | the edge's pre-owner verdict matched Python's (exact refusal status and reason, or accepted with matching `seq`, `cap_micro`, `running_micro`, and clamped running total) |
| `differs` | the edge's pre-owner verdict differed from Python's after row-change reconciliation, or Python's answer could not be parsed; an error line `fastpath.heartbeat_differs` names the authorization and sequence |
| `owner_refused` | Python's refusal carried `X-TR-Heartbeat-Refusal-By: owner`; counted apart and not a difference |
| `owner_retry`, `retry` | Python returned the owner-retry 503 (with or without `X-TR-Heartbeat-Refusal-By: owner`); counted apart |
| `row_changed` | the initial verdict differed, a re-read showed the authorization row changed, and evaluating the fresh row matched Python; counted apart |
| `unanswered` | Python's response did not arrive, was truncated, could not be decoded, or was a non-retry 5xx; counted apart |
| `passed.<reason>` | passed through without comparison (`not_marked`, `body`, `content_type`, `row_canceled`, `row_unread`, `row_unreadable`, `no_snapshot`, `boot_unread`, `boot_unchecked`, `usage_overflow`, or `no_rules`; `passed.no_rules` fails a comparison day). From step 14 on also `boot_missing`, a boot that the edge does not know yet, and `cached_refusal`, one that it would refuse by a row that it has kept |
| `gap.body` | Go rejected the request body while Python accepted with 200; fails a comparison day |
| `failed.<reason>` | comparison failed before an end was known (`panic`, `body`, `busy`); fails a comparison day |
| `unlisted` | an end that the edge's code gave no word, which is a fault of the edge; fails a comparison day, and a size |
| `answered.<reason>`, `asked.<reason>`, `unwritten`, `same.would_pass` | of an edge that answers heartbeats (step 14): it answered (`answered.accepted` for an owner's fresh accept, `answered.replay` when the owner had taken that sequence before, `answered.owner_<rule>` for an owner's refusal, or `answered.<reason>` for a pre-owner refusal), it asked the owner and passed the heartbeat on, its answer could not be written, or the same as Python's where it would have passed the heartbeat on. No edge answers in step 13, so each fails its comparison day. At a size of step 14 each is right but `asked.accepted`, `asked.stale`, `asked.rejected` and `asked.invalid`: a verdict of the owner's that is not as the rules have it, which also has a line of `fastpath.heartbeat_differs` and a class in the minute's `diffs` (`owner_accepted`, `owner_stale`, `owner_rejected`, `owner_invalid`) |

Unlike `heartbeat_rules` and `edge_settles`, `edge_heartbeats` writes no
per-heartbeat apart lines: only differences have a per-request line
(`fastpath.heartbeat_differs`). `scripts/fastpath/comparison_day.py --of edge_heartbeat`
reads those, the `metric=edge_heartbeats` totals lines, and what each process
says it passed (`fastpath edge heartbeat pass total:`).

## What is never in a line

No authorization, workspace, key, endpoint, model, or request id, no
request-level token counts or charges as numbers (signatures record only
size classes; aggregate counts per kind are numeric), and nothing that ties
two of a request's lines together. Each tally's validator is made from the
schemas, the wire checks before counting, and the lists in the module; a
line is written from nothing the validator does not allow, and the tests
hold each name to a pattern written out by hand
(`tests/test_shape_counts.py`, `tests/test_leased_wire.py`). The lines that
`heartbeat_rules` has beside it, `fastpath.heartbeat_rules_apart` and
`fastpath.heartbeat_rules_differ`, and the difference line that
`edge_heartbeats` has beside it, `fastpath.heartbeat_differs`, are ordinary
per-heartbeat logs and name the authorization.
