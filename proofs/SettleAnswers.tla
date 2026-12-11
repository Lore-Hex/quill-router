--------------------------- MODULE SettleAnswers ----------------------------
(***************************************************************************)
(* What the gateway is told about one leased request's terminals, and the   *)
(* copy it holds until it has a final answer, from                          *)
(* docs/design/fast-admission-terminals.md section 4.2 and step 5: section  *)
(* 4.2's table of answers, from Python and from the edge, two bodies of one *)
(* settle, the gateway's retries, and a wire that refuses the settle for    *)
(* good, its copy parked and replayed, and the rows that retention deletes  *)
(* 30 days after they are written.                                          *)
(*                                                                          *)
(* This is written before the code. Nothing implements it yet.              *)
(*                                                                          *)
(* The rule being checked: every outcome the gateway is told is what the    *)
(* lease decided, and a settle answered finished is told the winner's       *)
(* facts; only a refund is told it is kept; and the gateway keeps every     *)
(* terminal until it has a final answer, which it has at last; a 404 for    *)
(* rows retention deleted ends only a terminal whose request was recorded.  *)
(*                                                                          *)
(* Two other specs cover the rest of the request. RecordHandover checks     *)
(* that the rows record the lease's decision once, and WinnerRepair that a  *)
(* won settle is written at last. Here both are given: the rows record the  *)
(* decision at last, with the winner's body.                                *)
(*                                                                          *)
(* ACTORS                                                                   *)
(*                                                                          *)
(*   The gateway. It sends a settle, with either of two bodies, or a        *)
(*   refund. It holds its copy of each terminal it sent until it has a      *)
(*   final answer, and retries what it holds once no call of it is in       *)
(*   flight: a settle is kept nowhere else. A wire that refuses the settle  *)
(*   for good (a ticket signed with a key Python no longer trusts, or bound *)
(*   to other terms) ends the call with an error, and so does every later   *)
(*   call that carries it, a retry or the edge's request passed through,    *)
(*   before Python asks the lease; the gateway parks the settle, and its    *)
(*   sweeper replays the older-wire body, which carries no ticket, with no  *)
(*   age limit (section 4.2). A call that finds the rows gone gets a 404,   *)
(*   which ends the gateway's hold: the sweeper files a replay so answered  *)
(*   as dead and replays it no more (classify,                              *)
(*   qcp:enclave-go/internal/settleoutbox/sweeper.go:584).                  *)
(*                                                                          *)
(*   Handlers: Python's routes. A handler asks the lease and follows the    *)
(*   table in section 4.2. A settle that won is answered finished, with the *)
(*   winner's facts: from its own body if that is the winner's, else from   *)
(*   the winner's rows once written, or its record once staged if the       *)
(*   record matches its row; with none of these readable it answers retry.  *)
(*   A refund told that the settle won is told only the outcome. Any other  *)
(*   decision is said. Anything else answers retry for a settle and kept    *)
(*   for a refund, whose intent RecordHandover keeps. A terminal that finds *)
(*   its row written is answered from the row, and one that finds it gone,  *)
(*   deleted by retention, with a 404                                       *)
(*   (src/trusted_router/routes/internal/gateway.py:4433).                  *)
(*                                                                          *)
(*   The edge. It answers a settle the lease's owner says won, asking only  *)
(*   the owner, when its own body is the winner's. Anything else passes     *)
(*   through to Python, unchanged.                                          *)
(*                                                                          *)
(*   The lease. It decides once: a terminal the gateway sent, with its      *)
(*   body, or a reap of its own. It answers a call with its decision, or,   *)
(*   while its owner is gone, with "recorded": the drain log took the       *)
(*   terminal. An owner that is up decides before it answers.               *)
(*                                                                          *)
(* WHAT IS ABSTRACTED                                                       *)
(*                                                                          *)
(*   - How the lease decides, and which call's terminal wins: TerminalOrder *)
(*     and RecordHandover. Here it decides any sent terminal, or a reap, at *)
(*     any moment, and a reap at a snapshot and one at zero are one. Its    *)
(*     closure is not here: a closed lease's drain log takes no more rows,  *)
(*     so it answers its decision, but here it may still answer "recorded"  *)
(*     with its owner gone, the wider case.                                 *)
(*                                                                          *)
(*   - Who writes the rows: RecordHandover and WinnerRepair. Here the rows  *)
(*     record the decision, with the winner's body, at some moment after    *)
(*     the lease decides. The winner's record may be staged first, or never *)
(*     (its subscription may drop it). Retention may delete the written     *)
(*     rows at any moment after (C4).                                       *)
(*                                                                          *)
(*   - A winner's record that does not match its row: its lease,            *)
(*     authorization, workspace, key or charge is not that row's, or it     *)
(*     cannot be read (section 4.3). It is one fault; a settle with another *)
(*     body answers retry until a person writes the rows (WinnerRepair's    *)
(*     B6, here C2).                                                        *)
(*                                                                          *)
(*   - The wires. Both, and the mode that finishes before it answers,       *)
(*     follow one table. A retry prices as its first try did, from the      *)
(*     row's frozen facts (section 4.2). The parked copy's replays are the  *)
(*     gateway's retries.                                                   *)
(*                                                                          *)
(*   - A settle's bytes. Two bodies stand for one settle on its two wires,  *)
(*     or a retry whose bytes differ: a settle carries one, a refund none.  *)
(*                                                                          *)
(*   - The edge's checks. It takes only a settle it would answer (a live    *)
(*     ticket, an eligible route); passing one through is Python's send. An *)
(*     owner it cannot reach passes through. The gateway's retries go to    *)
(*     Python.                                                              *)
(*                                                                          *)
(* ASSUMPTIONS, each with a mutant that widens it (proofs/manifest.toml)    *)
(*                                                                          *)
(*   C1. The lease decides at last: TerminalOrder and LeaseLifecycle, and   *)
(*   for a lease a gap stops, a person. AuditorCommit shows that a draining *)
(*   lease closes unless a gap in its log stops it (DrainingLeaseCloses),   *)
(*   and a lease a gap stops pages (the gap alert,                          *)
(*   docs/runbooks/fastpath-alerts.md), and a person rebuilds it from the   *)
(*   settle log's archive                                                   *)
(*   (docs/design/fast-admission-and-batched-settlement.md section 4.8),    *)
(*   which decides it. Mutant the-lease-never-decides.                      *)
(*                                                                          *)
(*   C2. The rows record the lease's decision at last, a settle with the    *)
(*   winner's body: RecordHandover's Recorded, RecordsTheDecision and       *)
(*   RecordsTheWinner, and WinnerRepair's AuditorFinishes. Mutant           *)
(*   the-row-is-never-written.                                              *)
(*                                                                          *)
(*   C3. The gateway retries what it holds until it has a final answer: the *)
(*   safer copy (step 5), parked when its wire refuses it, and replayed by  *)
(*   the sweeper. Mutants the-gateway-stops-retrying,                       *)
(*   the-gateway-never-parks and the-sweeper-drops-a-parked-copy.           *)
(*                                                                          *)
(*   C4. Retention deletes the request's rows only once they are written:   *)
(*   the table's deletion policy starts 30 days after a settled row's       *)
(*   terminal time (scripts/deploy/migrate_request_retention.sh:81), and    *)
(*   only a writer of the rows starts it (section 4.4). Mutant              *)
(*   retention-deletes-an-open-row.                                         *)
(*                                                                          *)
(* THE CLAIMS                                                               *)
(*                                                                          *)
(*   ToldTheTruth. Every outcome the gateway is told is what the lease      *)
(*   decided: a settle is answered finished only if it won.                 *)
(*                                                                          *)
(*   WinnersFacts. A settle answered finished states the winner's facts,    *)
(*   never a losing body's.                                                 *)
(*                                                                          *)
(*   OnlyARefundIsKept. Only a refund is told it is kept: nothing but the   *)
(*   gateway's copy keeps a settle, so a settle is told the outcome and the *)
(*   winner's facts, or it retries, even once the lease has decided.        *)
(*                                                                          *)
(*   TellsWhatItHeard. A handler the lease told its decision tells the      *)
(*   gateway that decision, or nothing yet: a refund told that the settle   *)
(*   won is told so, never kept.                                            *)
(*                                                                          *)
(*   HeldUntilAnswered. The gateway drops its copy of a terminal it sent    *)
(*   only once it has a final answer.                                       *)
(*                                                                          *)
(*   CallsKeepTheirBodies. A call keeps the terminal and body the gateway   *)
(*   sent it, the edge's handed to Python included.                         *)
(*                                                                          *)
(*   RefusedIsNotAsked. While the refused copy waits to be parked, no       *)
(*   handler's call of the settle waits to ask the lease: the refusal ends  *)
(*   every call that has not asked, and no retry or new call starts on that *)
(*   wire. Once parked, only the sweeper's replays ask.                     *)
(*                                                                          *)
(*   PassesALiveTicket. The edge hands Python a request only while the wire *)
(*   takes its ticket, parked or not.                                       *)
(*                                                                          *)
(*   GoneIsRecorded. A terminal is told its rows are gone, a 404 that ends  *)
(*   the gateway's hold, only once retention deleted them, and they were    *)
(*   written first: a written row answers from the row, never with a 404.   *)
(*                                                                          *)
(*   AnsweredAtLast. At last the gateway holds nothing, every terminal it   *)
(*   sent answered.                                                         *)
(***************************************************************************)

EXTENDS Naturals

CONSTANTS
    Handlers,   \* Python's routes, each with one of the gateway's terminals
    MaxSends,   \* terminals the gateway sends, retries with other bytes included
    MaxFaults   \* crashes, lost answers, calls that fail, refusals

Terminals == {"settle", "refund"}
Decisions == {"settle", "refund", "reap", "zero"}
Ended == {"refund", "reap", "zero"}
Procs == Handlers \cup {"edge"}

\* Two bodies of a settle: its two wires, or a retry with other bytes.
Copies == {"c1", "c2"}

\* What a decision carries: a settle one of the bodies, anything else none.
Carries(d) == IF d = "settle" THEN Copies ELSE {"none"}

\* A terminal and what it carries: what the gateway sends.
Rows == UNION {{<< t, c >> : c \in Carries(t)} : t \in Terminals}

VARIABLES
    decided,    \* what the lease decided, or "none"
    wincopy,    \* the body of the settle that won, or "none"
    up,         \* the lease's owner can be reached
    staged,     \* the winner's record is staged
    bad,        \* the winner's record does not match its row, or cannot be read
    row,        \* what the request's rows record, or "open"
    rowcopy,    \* the body of a settle the rows record, or "none"
    gone,       \* retention deleted the written rows
    pc,         \* per process: "idle", "ask" or "asked"
    job,        \* per process: the terminal it asks for, or "look"
    copy,       \* per process: the body it asks with, or "none"
    ans,        \* per process: what the lease answered
    told,       \* per terminal: the final answer the gateway has, or "none"
    toldcopy,   \* the body whose facts an answer that the settle won stated
    held,       \* per terminal: the gateway still holds its copy
    sent,       \* the terminals the gateway has sent, each with its body
    sends,      \* terminals sent, not counting retries of a held copy
    wire,       \* the settle's wire: "live", "refused", or "parked" for the sweeper
    faults      \* faults so far

lease == << decided, wincopy, up, staged, bad >>
records == << row, rowcopy, gone >>
procs == << pc, job, copy, ans >>
gateway == << told, toldcopy, held, sent, sends, wire >>

vars == << lease, records, procs, gateway, faults >>

----------------------------------------------------------------------------

\* A process that is idle has no job, and no answer until the lease gives one.
Idle(p) ==
    /\ pc' = [pc EXCEPT ![p] = "idle"]
    /\ job' = [job EXCEPT ![p] = "look"]
    /\ copy' = [copy EXCEPT ![p] = "none"]
    /\ ans' = [ans EXCEPT ![p] = "none"]

Answered(p, a) ==
    /\ pc' = [pc EXCEPT ![p] = "asked"]
    /\ ans' = [ans EXCEPT ![p] = a]

Take(p, j, c) ==
    /\ pc' = [pc EXCEPT ![p] = "ask"]
    /\ job' = [job EXCEPT ![p] = j]
    /\ copy' = [copy EXCEPT ![p] = c]

\* The winner's facts are readable to a process: its own body is the
\* winner's, or, for Python, the winner's rows are written, or its record
\* is staged and matches its row. The edge reads only the owner.
Readable(p) == copy[p] = wincopy \/ (p # "edge" /\ ((staged /\ ~bad) \/ (row = "settle" /\ ~gone)))

\* The facts a process states for a settle that won, from what it reads: its
\* own body, the written row, or the staged record, which states none of
\* the winner's facts if it does not match its row; else its own body's.
Facts(p) ==
    IF copy[p] = wincopy THEN copy[p]
    ELSE IF p # "edge" /\ row = "settle" /\ ~gone THEN rowcopy
    ELSE IF p # "edge" /\ staged THEN (IF bad THEN "none" ELSE wincopy)
    ELSE copy[p]

----------------------------------------------------------------------------
(* The gateway's calls. A written row answers by itself.                    *)

\* Python takes a terminal, a settle with one of its bodies. The gateway now
\* holds it. A settle its wire refused waits to be parked.
Send(h, t, c) ==
    /\ pc[h] = "idle"
    /\ sends < MaxSends
    /\ row = "open"
    /\ t = "settle" => wire # "refused"
    /\ Take(h, t, c)
    /\ sent' = sent \cup {<< t, c >>}
    /\ held' = [held EXCEPT ![t] = TRUE]
    /\ sends' = sends + 1
    /\ UNCHANGED << lease, records, ans, told, toldcopy, wire, faults >>

\* The edge takes a settle.
EdgeSend(c) ==
    /\ pc["edge"] = "idle"
    /\ sends < MaxSends
    /\ row = "open"
    /\ wire # "refused"
    /\ Take("edge", "settle", c)
    /\ sent' = sent \cup {<< "settle", c >>}
    /\ held' = [held EXCEPT !["settle"] = TRUE]
    /\ sends' = sends + 1
    /\ UNCHANGED << lease, records, ans, told, toldcopy, wire, faults >>

\* The gateway retries a terminal it holds, with a body it sent for it, once
\* no process has it in flight: after a crash. A retry costs nothing against
\* the bound.
Retake(h, t, c) ==
    /\ pc[h] = "idle"
    /\ row = "open"
    /\ held[t]
    /\ << t, c >> \in sent
    /\ t = "settle" => wire # "refused"
    /\ \A g \in Procs : job[g] # t
    /\ Take(h, t, c)
    /\ UNCHANGED << lease, records, ans, gateway, faults >>

\* A terminal whose rows are written is answered from them, without the
\* lease: with what was recorded, and for a settle recorded, its facts. It
\* is a new send, or a retry of a held copy, and adds nothing to what was
\* sent.
Settled(h, t) ==
    /\ pc[h] = "idle"
    /\ row # "open"
    /\ ~gone
    /\ t = "settle" => wire # "refused"
    /\ \/ /\ sends < MaxSends
          /\ sends' = sends + 1
       \/ /\ held[t]
          /\ sends' = sends
    /\ told' = [told EXCEPT ![t] = row]
    /\ toldcopy' = IF row = "settle" THEN rowcopy ELSE toldcopy
    /\ held' = [held EXCEPT ![t] = FALSE]
    /\ UNCHANGED << lease, records, procs, sent, wire, faults >>

\* A terminal whose rows retention deleted gets a 404, which ends the
\* gateway's hold: the sweeper files a replay so answered as dead. It is a
\* new send, or a retry of a held copy.
Missing(h, t) ==
    /\ pc[h] = "idle"
    /\ gone
    /\ t = "settle" => wire # "refused"
    /\ \/ /\ sends < MaxSends
          /\ sends' = sends + 1
       \/ /\ held[t]
          /\ sends' = sends
    /\ told' = [told EXCEPT ![t] = "gone"]
    /\ held' = [held EXCEPT ![t] = FALSE]
    /\ UNCHANGED << lease, records, procs, toldcopy, sent, wire, faults >>

----------------------------------------------------------------------------
(* The lease.                                                               *)

\* The lease decides once: a terminal the gateway sent, with its body, or a
\* reap of its own, at a snapshot or at zero.
Decide(d, c) ==
    /\ decided = "none"
    /\ d \in Terminals => << d, c >> \in sent
    /\ decided' = d
    /\ wincopy' = IF d = "settle" THEN c ELSE "none"
    /\ UNCHANGED << up, staged, bad, records, procs, gateway, faults >>

\* The owner fails, abruptly.
OwnerGone ==
    /\ up
    /\ up' = FALSE
    /\ UNCHANGED << decided, wincopy, staged, bad, records, procs, gateway, faults >>

\* The stager stages the winner's record.
Stage ==
    /\ decided = "settle"
    /\ ~staged
    /\ staged' = TRUE
    /\ UNCHANGED << decided, wincopy, up, bad, records, procs, gateway, faults >>

\* The winner's record does not match its row (its lease, authorization,
\* workspace, key or charge is not that row's) or cannot be read: a defect,
\* which costs a fault, before the rows are written. WinnerRepair leaves
\* such a winner for a person, who writes its rows (C2).
Spoil ==
    /\ decided = "settle"
    /\ row = "open"
    /\ ~bad
    /\ faults < MaxFaults
    /\ bad' = TRUE
    /\ faults' = faults + 1
    /\ UNCHANGED << decided, wincopy, up, staged, records, procs, gateway >>

\* The rows record the lease's decision, a settle with the winner's body
\* (C2).
WriteRow ==
    /\ decided # "none"
    /\ row = "open"
    /\ row' = decided
    /\ rowcopy' = wincopy
    /\ UNCHANGED << lease, gone, procs, gateway, faults >>

\* Retention deletes the written rows, 30 days after they were written
\* (C4).
Expire ==
    /\ row # "open"
    /\ ~gone
    /\ gone' = TRUE
    /\ UNCHANGED << lease, row, rowcopy, procs, gateway, faults >>

\* The lease answers a call with its decision. The edge asks only the owner.
Decided(p) ==
    /\ pc[p] = "ask"
    /\ decided # "none"
    /\ p = "edge" => up
    /\ Answered(p, decided)
    /\ UNCHANGED << lease, records, job, copy, gateway, faults >>

\* With the owner gone, the drain log takes a terminal, whatever the lease
\* decided. The edge never writes the drain log.
Record(p) ==
    /\ pc[p] = "ask"
    /\ p # "edge"
    /\ ~up
    /\ Answered(p, "recorded")
    /\ UNCHANGED << lease, records, job, copy, gateway, faults >>

\* No answer: the call never arrived.
Fail(p) ==
    /\ pc[p] = "ask"
    /\ faults < MaxFaults
    /\ Answered(p, "none")
    /\ faults' = faults + 1
    /\ UNCHANGED << lease, records, job, copy, gateway >>

\* No answer: it arrived, and the answer was lost.
Lose(p) ==
    /\ pc[p] = "asked"
    /\ faults < MaxFaults
    /\ ans' = [ans EXCEPT ![p] = "none"]
    /\ faults' = faults + 1
    /\ UNCHANGED << lease, records, pc, job, copy, gateway >>

\* A process fails. The gateway still holds what it sent. An edge that stops
\* answering fails here: the gateway's call times out.
Crash(p) ==
    /\ pc[p] # "idle"
    /\ faults < MaxFaults
    /\ Idle(p)
    /\ faults' = faults + 1
    /\ UNCHANGED << lease, records, gateway >>

----------------------------------------------------------------------------
(* Acting on the answer: section 4.2's table. A final answer ends the       *)
(* gateway's hold on its terminal.                                          *)

\* The settle won. A settle's answer states the facts the handler can read
\* (Facts): the winner's when they are readable (Readable), else its own
\* body's or none. So it is given only once they are readable; until then
\* the settle answers retry. A refund is told only the settle's outcome.
Won(p) ==
    /\ pc[p] = "asked"
    /\ ans[p] = "settle"
    /\ job[p] = "settle" => Readable(p)
    /\ toldcopy' = IF job[p] # "settle" THEN toldcopy ELSE Facts(p)
    /\ told' = [told EXCEPT ![job[p]] = "settle"]
    /\ held' = [held EXCEPT ![job[p]] = FALSE]
    /\ Idle(p)
    /\ UNCHANGED << lease, records, sent, sends, wire, faults >>

\* The lease decided otherwise: Python says so.
Otherwise(h) ==
    /\ pc[h] = "asked"
    /\ ans[h] \in Ended
    /\ told' = [told EXCEPT ![job[h]] = ans[h]]
    /\ held' = [held EXCEPT ![job[h]] = FALSE]
    /\ Idle(h)
    /\ UNCHANGED << lease, records, toldcopy, sent, sends, wire, faults >>

\* Anything else, for a settle, or a win whose facts are not readable yet:
\* the gateway keeps its copy and retries. Its retry reaches Python again,
\* the same body on the same wire, while the row is open and the wire takes
\* it, and once the copy is parked, as the sweeper's replay. On a wire that
\* refused it, the retry ends in the error before it asks the lease: the
\* gateway parks the copy, and its replays come later (Retake). Once the
\* row is written, it is answered from the row (Settled).
Retry(h) ==
    /\ pc[h] = "asked"
    /\ job[h] = "settle"
    /\ ans[h] \notin Decisions \/ (ans[h] = "settle" /\ ~Readable(h))
    /\ IF row = "open" /\ wire # "refused"
       THEN /\ pc' = [pc EXCEPT ![h] = "ask"]
            /\ ans' = [ans EXCEPT ![h] = "none"]
            /\ UNCHANGED << job, copy >>
       ELSE Idle(h)
    /\ UNCHANGED << lease, records, gateway, faults >>

\* Anything else, for a refund: kept, by today's intent.
Keep(h) ==
    /\ pc[h] = "asked"
    /\ job[h] = "refund"
    /\ ans[h] \notin Decisions
    /\ told' = [told EXCEPT ![job[h]] = "kept"]
    /\ held' = [held EXCEPT ![job[h]] = FALSE]
    /\ Idle(h)
    /\ UNCHANGED << lease, records, toldcopy, sent, sends, wire, faults >>

\* The edge passes through what it does not answer: an owner it cannot
\* reach, no answer, a lease that decided otherwise, or a winner whose body
\* is not the edge's.
EdgeLets(p) ==
    \/ pc[p] = "ask" /\ ~up
    \/ pc[p] = "asked" /\ (ans[p] # "settle" \/ ~Readable(p))

\* Python takes the same request, with the same body, while the wire takes
\* its ticket.
PassThrough(h) ==
    /\ pc[h] = "idle"
    /\ EdgeLets("edge")
    /\ wire = "live"
    /\ pc' = [pc EXCEPT ![h] = "ask", !["edge"] = "idle"]
    /\ job' = [job EXCEPT ![h] = "settle", !["edge"] = "look"]
    /\ copy' = [copy EXCEPT ![h] = copy["edge"], !["edge"] = "none"]
    /\ ans' = [ans EXCEPT !["edge"] = "none"]
    /\ UNCHANGED << lease, records, gateway, faults >>

\* Once the wire refuses the settle, Python checks the passed-through
\* request's ticket first and ends it in the error, without asking the
\* lease: the edge's call ends, and the gateway still holds its copy, parked
\* or about to be.
PassRefused ==
    /\ EdgeLets("edge")
    /\ wire # "live"
    /\ Idle("edge")
    /\ UNCHANGED << lease, records, gateway, faults >>

\* A handler's call of the settle that has not yet asked the lease.
Unasked(g) == g \in Handlers /\ job[g] = "settle" /\ pc[g] = "ask"

\* The settle's wire refuses it for good, which costs a fault: its retries
\* end in an error, and only its older-wire copy can reach the lease. It may
\* come at any moment the gateway holds the settle. A handler's call that
\* has not yet asked the lease ends in the error, since Python checks the
\* ticket first (section 4.2's refused-then-replayed tests); a call past its
\* ask goes on, and so does the edge's, which reads no ticket.
Refuse ==
    /\ wire = "live"
    /\ held["settle"]
    /\ faults < MaxFaults
    /\ wire' = "refused"
    /\ pc' = [g \in Procs |-> IF Unasked(g) THEN "idle" ELSE pc[g]]
    /\ job' = [g \in Procs |-> IF Unasked(g) THEN "look" ELSE job[g]]
    /\ copy' = [g \in Procs |-> IF Unasked(g) THEN "none" ELSE copy[g]]
    /\ faults' = faults + 1
    /\ UNCHANGED << lease, records, ans, told, toldcopy, held, sent, sends >>

\* The gateway parks the refused settle in its bucket, still holding it, and
\* the sweeper replays its older-wire body with no age limit (section 4.2):
\* the gateway's retries from here on.
Park ==
    /\ wire = "refused"
    /\ wire' = "parked"
    /\ UNCHANGED << lease, records, procs, told, toldcopy, held, sent, sends, faults >>

----------------------------------------------------------------------------

Init ==
    /\ decided = "none"
    /\ wincopy = "none"
    /\ up = TRUE
    /\ staged = FALSE
    /\ bad = FALSE
    /\ row = "open"
    /\ rowcopy = "none"
    /\ gone = FALSE
    /\ pc = [p \in Procs |-> "idle"]
    /\ job = [p \in Procs |-> "look"]
    /\ copy = [p \in Procs |-> "none"]
    /\ ans = [p \in Procs |-> "none"]
    /\ told = [t \in Terminals |-> "none"]
    /\ toldcopy = "none"
    /\ held = [t \in Terminals |-> FALSE]
    /\ sent = {}
    /\ sends = 0
    /\ wire = "live"
    /\ faults = 0

Decides == \E d \in Decisions : \E c \in Carries(d) : Decide(d, c)
Asks(p) == Decided(p) \/ Record(p)
Acts(h) == Won(h) \/ Otherwise(h) \/ Retry(h) \/ Keep(h)

\* The gateway retries a terminal it holds: Python takes it, or answers it
\* from the written row, or with a 404 once retention deleted the rows.
Retries(t) ==
    \E h \in Handlers :
        \/ \E c \in Carries(t) : Retake(h, t, c)
        \/ held[t] /\ (Settled(h, t) \/ Missing(h, t))

Next ==
    \/ \E h \in Handlers :
        \/ Acts(h)
        \/ PassThrough(h)
        \/ \E t \in Terminals : Settled(h, t) \/ Missing(h, t) \/ \E c \in Carries(t) : Send(h, t, c) \/ Retake(h, t, c)
    \/ \E c \in Copies : EdgeSend(c)
    \/ Won("edge")
    \/ \E p \in Procs : Asks(p) \/ Fail(p) \/ Lose(p) \/ Crash(p)
    \/ Decides
    \/ OwnerGone
    \/ Stage
    \/ Spoil
    \/ WriteRow
    \/ Expire
    \/ Refuse
    \/ Park
    \/ PassRefused

\* The gateway may stop sending new terminals, the owner stay up, the
\* stager never stage the record, retention never delete the rows, no
\* record fail to match its row, and no fault has to happen. The lease,
\* Python's handlers, the edge and the gateway's retries and parking of
\* what it holds keep doing what they can; an edge that stops answering is
\* a crash. Three of these stand for things outside this model: the lease
\* decides, a person rebuilding one a gap stops (C1), the rows record the
\* decision (C2), and the gateway retries, parking a refused settle for its
\* sweeper (C3).
Fairness ==
    /\ \A p \in Procs : WF_vars(Asks(p))
    /\ \A h \in Handlers : WF_vars(Acts(h))
    /\ \A t \in Terminals : WF_vars(Retries(t))
    /\ WF_vars(Decides)
    /\ WF_vars(WriteRow)
    /\ WF_vars(Park)
    /\ WF_vars(Won("edge"))
    /\ WF_vars(PassRefused \/ \E h \in Handlers : PassThrough(h))

Spec == Init /\ [][Next]_vars /\ Fairness

----------------------------------------------------------------------------

TypeOK ==
    /\ decided \in Decisions \cup {"none"}
    /\ wincopy \in Copies \cup {"none"}
    /\ up \in BOOLEAN
    /\ staged \in BOOLEAN
    /\ bad \in BOOLEAN
    /\ row \in Decisions \cup {"open"}
    /\ rowcopy \in Copies \cup {"none"}
    /\ gone \in BOOLEAN
    /\ pc \in [Procs -> {"idle", "ask", "asked"}]
    /\ job \in [Procs -> Terminals \cup {"look"}]
    /\ copy \in [Procs -> Copies \cup {"none"}]
    /\ ans \in [Procs -> Decisions \cup {"none", "recorded"}]
    /\ told \in [Terminals -> Decisions \cup {"none", "kept", "gone"}]
    /\ toldcopy \in Copies \cup {"none"}
    /\ held \in [Terminals -> BOOLEAN]
    /\ sent \in SUBSET Rows
    /\ sends \in 0..MaxSends
    /\ wire \in {"live", "refused", "parked"}
    /\ faults \in 0..MaxFaults

ToldTheTruth == \A t \in Terminals : told[t] \in Decisions => told[t] = decided

WinnersFacts == told["settle"] = "settle" => toldcopy = wincopy

OnlyARefundIsKept == \A t \in Terminals : told[t] = "kept" => t = "refund"

TellsWhatItHeard ==
    [][\A h \in Handlers :
          /\ pc[h] = "asked"
          /\ job[h] \in Terminals
          /\ ans[h] \in Decisions
          /\ pc'[h] = "idle"
          /\ faults' = faults
          => \/ told'[job[h]] = ans[h]
             \/ job[h] = "settle" /\ told'[job[h]] = told[job[h]]]_vars

HeldUntilAnswered ==
    \A t \in Terminals :
        (\E c \in Carries(t) : << t, c >> \in sent) /\ ~held[t] => told[t] # "none"

GoneIsRecorded == \A t \in Terminals : told[t] = "gone" => gone /\ row # "open"

RefusedIsNotAsked == wire = "refused" => \A h \in Handlers : ~Unasked(h)

PassesALiveTicket ==
    [][\A h \in Handlers :
          pc[h] = "idle" /\ pc'[h] = "ask" /\ pc["edge"] # "idle" /\ pc'["edge"] = "idle"
              => wire = "live"]_vars

CallsKeepTheirBodies ==
    [][ /\ \A p \in Procs :
               pc[p] # "idle" /\ pc'[p] # "idle" => job'[p] = job[p] /\ copy'[p] = copy[p]
        /\ \A h \in Handlers :
               pc[h] = "idle" /\ pc'[h] = "ask" /\ pc["edge"] # "idle" /\ pc'["edge"] = "idle" =>
                   job'[h] = job["edge"] /\ copy'[h] = copy["edge"] ]_vars

AnsweredAtLast == <>[](\A t \in Terminals : ~held[t])

=============================================================================
