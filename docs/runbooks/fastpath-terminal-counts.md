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
included. `more=1` says names remained in the tally after this line was
chosen (a backlog); `more=0` says none remained. Names are written in the
tally's insertion order, not sorted. A name that is counted again during a
write moves to the end of the tally behind older unsent names, so hot kinds
do not starve older ones. Each tally names at most 500 distinct kinds at
once and folds the rest into `other`, so it holds at most 501 entries.

### Output path, budget and guarantee

One daemon thread per process is the only writer. It is started explicitly
at application startup (`shape_counts.start`), never by a request, and
writes to a duplicate of standard error taken once with `os.dup(2)` without
changing its blocking flags. The lines do not pass through `logging`, a
Python buffered stream, or an `atexit` handler, and no import runs on the
writing path. Because they bypass `logging`, they go to Cloud Logging and
not to Axiom or Sentry, and the settle drain worker's scrubbing of unknown
log records does not touch them. Fork is unsupported: the service runs one
process and never forks.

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
  writes at most one line per tally: at most 3 lines, each under 3,500
  encoded bytes, so under 10,500 bytes a minute a process.
- Shutdown asking adds at most 2 extra passes in the life of a process: one
  non-waiting ask before the server drains requests in flight, and one
  waiting ask (at most 0.5 seconds) only after a drain that completed
  cleanly (skipped on forced, cancelled, raised, or incomplete drains).
  That adds at most 6 lines, under 21,000 bytes, once at shutdown.

Counting does no output and starts no thread on a request's thread. The
writer holds no lock a request takes while it validates, formats, or
writes. It adds under 10,500 bytes a minute a process to standard error,
which every request's own log lines already write to synchronously, and at
most 21,000 more at shutdown. That can add to the backpressure on request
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

What the counts are evidence of: a kind seen once in a valid line was sent.
Silence proves nothing by itself. Each of the following is a limit on the
evidence, and a reader watches for it:

- `other`: distinct kinds exceeded 500 in a tally, so later kinds were
  folded into `other` and are not named individually.
- `invalid`: a name failed validation or exceeded one line alone; inspect
  and fix the producer or validator defect.
- `more=1`: names remained in the tally after that line was written (a
  backlog). A full tally of 500 long names takes about 23 healthy minutes
  to drain at about 22 kinds a line.
- Stalled or broken log: a gap in lines, or a malformed or cut line after a
  short write, can mean a backed-up or closed stderr reader rather than a
  quiet minute.
- Killed process: a process killed before a completed drain loses whatever
  counts remained pending in its tallies, which can cover more than one
  minute when a backlog or output stall accumulated.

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
schema allows three: `chat.completions`, `responses` and `decide`.

### `heartbeat_verdicts`

One count for each heartbeat Python answers.

| Name | Meaning |
|---|---|
| `accepted`, `replay` | the row took it, or had it already; the stream is not leased |
| `leased.accepted`, `leased.replay` | the same, and the lease's owner accepted it too |
| `leased.owner_unavailable` | the row took it and no owner answered: a 503 the gateway retries |
| `refused.python.<reason>` | the route or the row's transaction refused it |
| `refused.owner.<reason>` | the row took it and the lease's owner refused it |
| `not_taken.disabled` | heartbeats are off: a 503 before the row is read |
| `not_taken.bad_started_at` | the heartbeat's start time is no time: a 400 |

A request refused for its credentials or its body's form is answered
before the route counts, and is in no line.

The reasons are the ones the gateway is told (`stale_seq`,
`usage_regression` and the rest). An owner's refusal is counted by the
reason Python maps it to, one of three (`stale_seq`, `already_terminal`,
`out_of_cohort`), so `already_terminal` covers both a decided hold and a
deadline that passed.

### `leased_wire`

```text
settle wire=<async-v1|older> age=<live|expired|unknown> seq=<0|1|2-9|10+>
settle_after_close wire=<async-v1|older> age=<live|expired|unknown> seq=<0|1|2-9|10+>
authorize async=<ticket|ticket_ineligible|not_admitted|false_only|replay|no_header>
```

`settle` is counted once for each leased settle the lease let win, where
its records are written: by the request, or by the drain.
`settle_after_close` is a settle whose lease had closed before it asked:
the lease's books already held the outcome (the auditor's reap at the
hold's end of life, or this settle's earlier try), so this terminal did not
win it, and it is no part of the share the edge could answer.

`age` is an estimate of whether a ticket would still have verified when the
settle arrived. It is the hold's age then, by the row's creation time,
against the time a ticket is good for once issued: its life (five minutes)
less the minute its window is backdated by, so four minutes. The arrival is
read before the lease is asked, and for a drain it is when the settle's
intent was written. A settle that came on the older wire with `age=live`
could have carried a ticket; one with `age=expired` could not.

One case the estimate gets wrong, on the late side. With memory handoff
on, the `async-v1` route answers a settle once it holds it in memory, and
its intent is written to the database afterwards: the intent's time is the
write's, not the arrival's. A settle that arrived just inside the ticket's
window and waited in that queue can read `expired`. It makes the share the
edge could answer look smaller than it is, never larger.

`seq` is the last heartbeat on the row the settle read, by class. A
heartbeat written while the settle ran is not in it.

`authorize` is counted once for each leased hold Python's authorize
answered, by what it said of a ticket.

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

## What is never in a line

No authorization, workspace, key, endpoint, model or request id, no count as
a number, and nothing that ties two of a request's lines together. Each
tally's validator is made from the schemas, the wire checks before counting,
and the lists in the module; a line is written from nothing the validator
does not allow, and the tests hold each name to a pattern written out by
hand (`tests/test_shape_counts.py`, `tests/test_leased_wire.py`).
