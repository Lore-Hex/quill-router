-------------------------- MODULE RecordHandover ---------------------------
(***************************************************************************)
(* One leased request whose settle's records are the auditor's to write,    *)
(* from docs/design/fast-admission-terminals.md sections 4.1 to 4.4: who    *)
(* records the request's outcome, and how many times. The mark, the settle  *)
(* that asks the lease and writes nothing when it won, the refund's intent  *)
(* and its drain, the reaper, the zero reap and the settle around it, and   *)
(* the auditor's write.                                                     *)
(*                                                                          *)
(* This is written before the code. Nothing implements it yet.              *)
(*                                                                          *)
(* The rule being checked: every charge the lease made is recorded, and     *)
(* counted on its key, exactly once, whoever crashes; and what is recorded  *)
(* for a settle is the body that won.                                       *)
(*                                                                          *)
(* Two other specs cover the rest of the request. SettleAnswers checks what *)
(* the gateway is told, the edge's answers included, and that the gateway   *)
(* holds every terminal until it has a final answer. WinnerRepair checks    *)
(* that the auditor writes a won settle at last, through the stager, its    *)
(* quarantine and the repair worker, and that the lease retires only once   *)
(* the row is written. Here both are given (A6).                            *)
(*                                                                          *)
(* ACTORS                                                                   *)
(*                                                                          *)
(*   The lease. It decides the request once: settled, refunded (or          *)
(*   released), reaped at the last snapshot's charge, or reaped at zero.    *)
(*   For a settle it remembers the body that won. Its owner decides the     *)
(*   first terminal it hears, or ends the request itself once its read of   *)
(*   the drain log found no terminal for it. The read and the ending are    *)
(*   separate steps, so a row logged after the read loses to the ending,    *)
(*   which TerminalOrder permits, and is told the decision. At each renewal *)
(*   the owner adopts the drain log's first row, unless it has decided, and *)
(*   publishes it as its own record, so an adopted row is ordered with the  *)
(*   owner's records and a row it has not adopted after them (section 4.5   *)
(*   of fast-admission-and-batched-settlement.md). With the owner gone,     *)
(*   terminals go to the drain log, one row per terminal and body, whose    *)
(*   first row decides; if there is none, the lease closes and decides: an  *)
(*   owner that crashed before it logged the hold leaves no winner, and the *)
(*   lease's closure releases it. Until the lease is closed a terminal is   *)
(*   recorded in the drain log, even once the lease has decided, but one    *)
(*   the drain log already has may be told the decision, which the auditor  *)
(*   stores (step 6); the reaper is told it always. Once closed, the drain  *)
(*   log takes no more rows, and a terminal is told the decision. The lease *)
(*   retires only once the row is written (WinnerRepair), so here it never  *)
(*   does.                                                                  *)
(*                                                                          *)
(*   The gateway. It sends a settle, with either of two bodies, or a        *)
(*   refund, and sends again what it has no final answer for. What it       *)
(*   holds, and when it retries, is SettleAnswers'; here a retry is a send  *)
(*   like any other, within the bound, and it may come at any moment.       *)
(*                                                                          *)
(*   Handlers: Python's routes. A handler asks the lease and follows the    *)
(*   table in section 4.2. A settle that won writes nothing: the auditor    *)
(*   writes it. A refund told that the settle won is told only the outcome, *)
(*   and its intent is done. A decision of anything else is written and     *)
(*   said; anything else writes nothing, and a refund so answered keeps     *)
(*   today's intent. A terminal that finds its row written is answered from *)
(*   the row; a settle that finds it records a zero reap first writes its   *)
(*   own records at no cost (step 4's zero-reap settle handlers).           *)
(*                                                                          *)
(*   The edge writes nothing: it answers only a settle that won, and passes *)
(*   anything else through to Python unchanged. So it is not here;          *)
(*   SettleAnswers has it.                                                  *)
(*                                                                          *)
(*   The drain. It asks the lease again for a refund's intent. After calls  *)
(*   that keep failing it gives up: the intent is dead, as today.           *)
(*                                                                          *)
(*   A person. The dead-intent alert pages them, and they put a dead intent *)
(*   back for the drain.                                                    *)
(*                                                                          *)
(*   The reaper. It asks the lease what became of a request whose row is    *)
(*   still open and that has no pending or dead intent, which the drain or  *)
(*   a person owns as today, and sends it nothing.                          *)
(*                                                                          *)
(*   The auditor. It writes the records of a settle that won, the body the  *)
(*   lease remembers. A redelivered record, or a second node, writes again. *)
(*                                                                          *)
(* A write is one transaction on the request's rows. It claims them only if *)
(* they are open, and counts the key's usage if it did.                     *)
(*                                                                          *)
(* WHAT IS ABSTRACTED                                                       *)
(*                                                                          *)
(*   - The wires. Both, and the mode that finishes before it answers,       *)
(*     follow one table. A retry prices as its first try did, from the      *)
(*     row's frozen facts (section 4.2). A wire that refuses a settle for   *)
(*     good ends calls and writes nothing: SettleAnswers has it.            *)
(*                                                                          *)
(*   - Amounts. A request is counted on its key or is not. The records a    *)
(*     settle writes at no cost beside a zero reap (its generation,         *)
(*     activity row, benchmark sample and the generation's facts on the     *)
(*     row, in one transaction) are counted together.                       *)
(*                                                                          *)
(*   - A settle's bytes. Two bodies stand for one settle on its two wires,  *)
(*     or a retry whose bytes differ: a settle carries one, a refund none.  *)
(*                                                                          *)
(*   - Other requests. A batch's rows are written one transaction's worth   *)
(*     at a time, and one request's cannot affect another's. So the lease's *)
(*     other rows are not here.                                             *)
(*                                                                          *)
(*   - Which requests are marked. This one is, and a mark never changes. A  *)
(*     row admitted before it kept its lease's id, and the backfill that    *)
(*     names it (step 4), are WinnerRepair's.                               *)
(*                                                                          *)
(*   - A release is a refund here: neither is charged. A zero reap is the   *)
(*     refund outcome with the zero-reap mark, zero_reap_at, which every    *)
(*     writer of it stores in the same transaction.                         *)
(*                                                                          *)
(*   - Heartbeats and snapshots. A snapshot is a heartbeat's number, up to  *)
(*     Heartbeats. Python commits a heartbeat to the row before it forwards *)
(*     it, so the row can show one the owner never logged (hbrow, the       *)
(*     row's; hblease, the last the owner logged). A reap is at a snapshot  *)
(*     only if the owner logged one, and every writer records the lease's   *)
(*     snapshot (decsnap), from the answer's owner sequence, never the      *)
(*     row's. The snapshot configuration has two heartbeats, which tell the *)
(*     lease's snapshot from a newer one on the row; with none, in the      *)
(*     main, live and three configurations, heartbeats are not tracked and  *)
(*     a reap is at a snapshot or at zero as the lease chooses. A           *)
(*     snapshot's charge is not modeled.                                    *)
(*                                                                          *)
(*   - Time. The reaper may look at any moment, not only once the row has   *)
(*     expired, and the auditor may write a won settle at any moment once   *)
(*     it won. Retention may delete the no-cost generation at any moment    *)
(*     while the authorization stays.                                       *)
(*                                                                          *)
(*   - A write's claims. The authorization's, the reservation's and the     *)
(*     key's usage are one transaction here, as they are in the code; a     *)
(*     write that claimed one row and not the other is not modeled.         *)
(*                                                                          *)
(*   - A lagging answer. The lease's answer to a look is "none" only before *)
(*     it decides; an answer of pending after it has decided, before the    *)
(*     auditor's batch commits, is a failed call here, which costs a fault. *)
(*                                                                          *)
(*   - A front door that cannot reach a live owner, or is told it is past   *)
(*     its cutoff. It records a terminal in the drain log as it would with  *)
(*     the owner gone; that costs a fault. An owner whose renewal succeeds  *)
(*     again then adopts the row, as one that was never out of reach does;  *)
(*     up only ever turns false here.                                       *)
(*                                                                          *)
(*   - The drain's attempts. The calls that fail before it gives up are one *)
(*     fault. A person resolves a dead intent by putting it back; approving *)
(*     a release, which lets the reaper free the hold, is not modeled.      *)
(*                                                                          *)
(*   - Releases. Only the router's zero-reap settle handlers come and go    *)
(*     here, between calls; A2 to A4 keep everything else this request      *)
(*     needs while it is open.                                              *)
(*                                                                          *)
(* ASSUMPTIONS, each with a mutant that widens it (proofs/manifest.toml)    *)
(*                                                                          *)
(*   A1. The lease decides once: TerminalOrder's claim. Which terminal it   *)
(*   decides (the owner's first, else the drain log's first row) is         *)
(*   TerminalOrder's too (AdoptionKeepsTheWinner among them): here any      *)
(*   decision is recorded as made, and the one ordering this model checks   *)
(*   is that the owner does not end a request over a row it has not adopted *)
(*   (AdoptsBeforeEnding). Mutant the-lease-decides-again.                  *)
(*                                                                          *)
(*   A2. Every settle of a marked request carries the rows to write, so no  *)
(*   release from before that code answers one. Mutant                      *)
(*   a-settle-without-its-rows.                                             *)
(*                                                                          *)
(*   A3. No reaper from before section 4.4 runs while a marked request is   *)
(*   open. Mutant the-reaper-does-not-ask.                                  *)
(*                                                                          *)
(*   A4. No drain from before step 4 runs beside handlers that ask the      *)
(*   lease first. Today's drain leaves a refund undecided when the lease    *)
(*   reaped the request, unless the reap recorded a stream's snapshot       *)
(*   (section 3). With handlers that ask first, a refund's intent can stand *)
(*   beside a reap the owner made, and it keeps the reaper off: nobody      *)
(*   records the reap. Mutant an-old-drain-leaves-it.                       *)
(*                                                                          *)
(*   So Python is rolled back past A2, A3 or A4 only once nothing is marked *)
(*   and the last marked request has ended. Step 4's zero-reap settle       *)
(*   handlers stay longer: a later release deletes them only once the       *)
(*   zero-reap gate finds no row with the mark (DropHandlers).              *)
(*                                                                          *)
(*   A5. A person resolves every dead intent: the dead-intent alert pages.  *)
(*   Mutant nobody-resolves-a-dead-intent.                                  *)
(*                                                                          *)
(*   A6. The auditor writes a won settle at last, with the body the lease   *)
(*   remembers, and the lease retires only once the row is written:         *)
(*   WinnerRepair's AuditorFinishes, RecordsTheWinner and RetiredIsWritten. *)
(*   Mutant the-auditor-never-writes.                                       *)
(*                                                                          *)
(*   A7. The lease ends the request and closes at last. AuditorCommit shows *)
(*   that a draining lease closes unless a gap in its log stops it          *)
(*   (DrainingLeaseCloses), and a lease a gap stops pages (the gap alert,   *)
(*   docs/runbooks/fastpath-alerts.md), and a person rebuilds it from the   *)
(*   settle log's archive                                                   *)
(*   (docs/design/fast-admission-and-batched-settlement.md section 4.8),    *)
(*   which decides it and closes it. Mutant the-lease-never-closes.         *)
(*                                                                          *)
(* THE CLAIMS                                                               *)
(*                                                                          *)
(*   RecordsTheDecision. What the rows record is what the lease decided,    *)
(*   the zero reap's mark included.                                         *)
(*                                                                          *)
(*   RecordsTheWinner. A settle the rows record is the body that won at the *)
(*   lease, not a retry's that lost.                                        *)
(*                                                                          *)
(*   CountedOnce. The key's usage has a charged request once and any other  *)
(*   request never.                                                         *)
(*                                                                          *)
(*   NoCostOnce. A settle's records at no cost are written at most once,    *)
(*   and only beside a zero reap, even once retention deleted their         *)
(*   generation.                                                            *)
(*                                                                          *)
(*   RecordsTheSnapshot. A reap the rows record states the lease's          *)
(*   snapshot, never a newer heartbeat the row shows.                       *)
(*                                                                          *)
(*   ZeroReapKeepsTheSettle. A settle answered with a zero reap's refund    *)
(*   has its records at no cost, whichever came first.                      *)
(*                                                                          *)
(*   KeptIsKept. A refund told it is kept, which the gateway then forgets,  *)
(*   is made: the lease has decided, or its intent, pending or dead, is     *)
(*   there to make it. That only a refund is told it is kept is             *)
(*   SettleAnswers'.                                                        *)
(*                                                                          *)
(*   IntentDoneIsWritten. The refund's intent is done only once the rows    *)
(*   are written, or once a settle won, which the auditor writes.           *)
(*                                                                          *)
(*   TellsWhatItHeard. A handler the lease told its decision tells the      *)
(*   gateway that decision, or nothing yet, never kept: so a refund told    *)
(*   that the settle won ends its intent then (WonEndsTheIntent), not when  *)
(*   the drain asks again.                                                  *)
(*                                                                          *)
(*   WonEndsTheIntent. A refund told that the settle won, before the        *)
(*   auditor writes it, leaves no intent pending or dead.                   *)
(*                                                                          *)
(*   OnlySent. Nothing decides a settle, keeps an intent of, or records in  *)
(*   the drain log a body the gateway never sent.                           *)
(*                                                                          *)
(*   RowsStay. A drain-log row keeps the body it was saved with: the log    *)
(*   only appends.                                                          *)
(*                                                                          *)
(*   AdoptsBeforeEnding. While its owner is up, a lease whose drain log has *)
(*   a terminal decides by a terminal: the log's first row, adopted, or one *)
(*   the owner hears. The owner never reaps or releases the request over a  *)
(*   row its read of the drain log found.                                   *)
(*                                                                          *)
(*   CallsKeepTheirBodies. A call keeps the terminal and body it was given, *)
(*   and a drain-log row is the body of the call the front door answered    *)
(*   recorded.                                                              *)
(*                                                                          *)
(*   Recorded and IntentsEnd. The request's outcome is recorded at last,    *)
(*   and an intent that is pending or dead ends done.                       *)
(*                                                                          *)
(* Two fences keep a won settle from being counted twice: Python does not   *)
(* write a settle the lease says won, and a write claims only open rows.    *)
(* The second is enough for the count: a settle handler that also writes a  *)
(* won settle, with the winner's body, breaks nothing (the survivor         *)
(* python-writes-it-too). The first keeps a retry that lost out of the      *)
(* rows: a handler that writes its own body breaks RecordsTheWinner (the    *)
(* mutant python-writes-its-own-copy).                                      *)
(***************************************************************************)

EXTENDS Naturals, Sequences

CONSTANTS
    Handlers,   \* Python's routes, each with one of the gateway's terminals
    MaxSends,   \* terminals the gateway sends, retries included
    MaxFaults,  \* crashes, lost answers, calls that fail, drains that give up
    Heartbeats  \* heartbeats Python commits to the row and forwards; 0: not tracked

Terminals == {"settle", "refund"}
Decisions == {"settle", "refund", "reap", "zero"}
Uncharged == {"refund", "zero"}
Ended == {"refund", "reap", "zero"}
Procs == Handlers \cup {"drain", "reaper"}

\* Two bodies of a settle: its two wires, or a retry with other bytes.
Copies == {"c1", "c2"}

\* What a terminal carries: a settle one of the bodies, a refund none.
Carries(t) == IF t = "settle" THEN Copies ELSE {"none"}

\* A terminal and what it carries: what the gateway sends, and a drain-log row.
Rows == UNION {{<< t, c >> : c \in Carries(t)} : t \in Terminals}

\* The intents that keep the reaper off: the code's GUARD_STATUSES.
Guarding == {"pending", "dead"}

VARIABLES
    decided,    \* what the lease decided, or "none"
    carried,    \* the settle that won carried the rows to write (A2)
    wincopy,    \* the body of the settle that won, or "none"
    up,         \* the lease's owner can be reached
    closed,     \* the lease is closed: its drain log takes no more rows
    rows,       \* the lease's drain log: a terminal and its body per row
    seen,       \* the owner's last read of the drain log: "empty", "found" a row, or "none" since it decided or failed
    hbrow,      \* heartbeats committed to the request's row
    hblease,    \* the last heartbeat the owner logged: the lease's snapshot
    decsnap,    \* the snapshot a reap was decided at
    row,        \* what the request's rows record, or "open"; "zero" has the mark
    rowcopy,    \* the body of a settle the rows record, or "none"
    usage,      \* times the request was counted on its key
    recsnap,    \* the snapshot the rows record for a reap
    nocost,     \* times a settle's records were written at no cost
    fgid,       \* the authorization's finalized_generation_id is set
    gen,        \* the no-cost generation: "none", "kept" or "gone" (retention)
    zerohandlers, \* the router still has step 4's zero-reap settle handlers
    intent,     \* the refund's intent: "none", "pending", "dead" or "done"
    pc,         \* per process: "idle", "ask" or "asked"
    job,        \* per process: the terminal it asks for, or "look"
    copy,       \* per process: the body it asks with, or "none"
    ans,        \* per process: what the lease answered
    told,       \* per terminal: the last final answer the gateway had, or "none"
    sent,       \* the terminals the gateway has sent, each with its body
    sends,      \* terminals sent
    faults      \* faults so far

owner == << seen, hbrow, hblease, decsnap >>
lease == << decided, carried, wincopy, up, closed, rows, owner >>
records == << row, rowcopy, usage, recsnap >>
zr == << nocost, fgid, gen >>
procs == << pc, job, copy, ans >>
gateway == << told, sent, sends >>

vars == << lease, records, zr, zerohandlers, intent, procs, gateway, faults >>

----------------------------------------------------------------------------

\* One transaction on the rows: it claims them only if they are open. A reap
\* records snapshot s.
WriteSnap(d, c, s) ==
    /\ row' = IF row = "open" THEN d ELSE row
    /\ rowcopy' = IF row = "open" THEN c ELSE rowcopy
    /\ usage' = IF row = "open" /\ d \notin Uncharged THEN usage + 1 ELSE usage
    /\ recsnap' = IF row = "open" /\ d = "reap" THEN s ELSE recsnap

\* A writer of the lease's decision records the lease's snapshot, from the
\* answer's owner sequence.
Write(d, c) == WriteSnap(d, c, decsnap)

\* A settle around a zero reap adds its own records at no cost, under the
\* generation id the authorization fixes, only if the authorization's
\* finalized_generation_id is unset, and sets it in the same transaction
\* (step 4). Not if the generation is absent: retention may delete it while
\* the authorization stays (GenGone). It claims nothing and counts nothing on
\* the key.
NoCost ==
    IF ~fgid
    THEN /\ nocost' = nocost + 1
         /\ fgid' = TRUE
         /\ gen' = "kept"
    ELSE UNCHANGED zr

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

\* The drain log already has the terminal and body a process asks with.
Logged(p) == \E i \in 1..Len(rows) : rows[i] = << job[p], copy[p] >>

----------------------------------------------------------------------------
(* What starts a process. A written row answers by itself.                  *)

\* Python takes a terminal, a settle with one of its bodies: a first send, or
\* the gateway's retry of one it sent, with the same bytes or others.
Send(h, t, c) ==
    /\ pc[h] = "idle"
    /\ sends < MaxSends
    /\ row = "open"
    /\ Take(h, t, c)
    /\ sent' = sent \cup {<< t, c >>}
    /\ sends' = sends + 1
    /\ UNCHANGED << lease, records, zr, zerohandlers, intent, ans, told, faults >>

\* A terminal whose rows are written is answered from them, without the
\* lease, with what was recorded. A settle that finds a zero reap's mark
\* writes its own records at no cost first, while the router has the
\* handlers that do it; without them it is answered the refund and writes
\* nothing, as today. It costs nothing against the bound and adds nothing
\* to what was sent; it moves no process, so any handler may answer it.
Settled(t) ==
    /\ row # "open"
    /\ told' = [told EXCEPT ![t] = row]
    /\ IF t = "settle" /\ row = "zero" /\ zerohandlers THEN NoCost ELSE UNCHANGED zr
    /\ UNCHANGED << lease, records, zerohandlers, intent, procs, sent, sends, faults >>

\* The drain asks for the refund's intent.
DrainTake ==
    /\ pc["drain"] = "idle"
    /\ intent = "pending"
    /\ row = "open"
    /\ Take("drain", "refund", "none")
    /\ UNCHANGED << lease, records, zr, zerohandlers, intent, ans, gateway, faults >>

DrainDone ==
    /\ intent = "pending"
    /\ row # "open"
    /\ intent' = "done"
    /\ UNCHANGED << lease, records, zr, zerohandlers, procs, gateway, faults >>

\* A pending or dead intent keeps the reaper off the row: the drain, or a
\* person, owns it.
ReaperTake ==
    /\ pc["reaper"] = "idle"
    /\ row = "open"
    /\ intent \notin Guarding
    /\ Take("reaper", "look", "none")
    /\ UNCHANGED << lease, records, zr, zerohandlers, intent, ans, gateway, faults >>

----------------------------------------------------------------------------
(* Asking the lease.                                                        *)

\* The owner decides a terminal, the first it hears, and remembers its body.
Decide(p) ==
    /\ pc[p] = "ask"
    /\ job[p] \in Terminals
    /\ up
    /\ decided = "none"
    /\ decided' = job[p]
    /\ carried' = TRUE
    /\ wincopy' = copy[p]
    /\ seen' = "none"
    /\ Answered(p, job[p])
    /\ UNCHANGED << up, closed, rows, hbrow, hblease, decsnap, records, zr, zerohandlers, intent, job, copy, gateway, faults >>

\* The owner says what the lease decided, to whoever asks, with the winner's
\* digest and a reap's owner sequence, which says whether it has a snapshot.
\* With the owner gone, only the reaper's look is told until the lease is
\* closed, and a terminal the drain log already has, from the winner the
\* auditor stores.
Decided(p) ==
    /\ pc[p] = "ask"
    /\ decided # "none"
    /\ job[p] = "look" \/ up \/ closed \/ Logged(p)
    /\ Answered(p, decided)
    /\ UNCHANGED << lease, records, zr, zerohandlers, intent, job, copy, gateway, faults >>

\* With the owner gone, a terminal goes to the drain log, which does not know
\* what the lease decided, until the lease closes. A front door that cannot
\* reach a live owner does the same, at the cost of a fault. A row is kept
\* once per terminal and body.
Record(p) ==
    /\ pc[p] = "ask"
    /\ job[p] \in Terminals
    /\ ~closed
    /\ ~up \/ faults < MaxFaults
    /\ rows' = IF Len(rows) < 2 /\ ~Logged(p) THEN Append(rows, << job[p], copy[p] >>) ELSE rows
    /\ Answered(p, "recorded")
    /\ faults' = IF up THEN faults + 1 ELSE faults
    /\ UNCHANGED << decided, carried, wincopy, up, closed, owner, records, zr, zerohandlers, intent, job, copy, gateway >>

\* The reaper learns that the lease has not decided.
Look ==
    /\ pc["reaper"] = "ask"
    /\ decided = "none"
    /\ Answered("reaper", "none")
    /\ UNCHANGED << lease, records, zr, zerohandlers, intent, job, copy, gateway, faults >>

\* No answer: the call never arrived.
Fail(p) ==
    /\ pc[p] = "ask"
    /\ faults < MaxFaults
    /\ Answered(p, "none")
    /\ faults' = faults + 1
    /\ UNCHANGED << lease, records, zr, zerohandlers, intent, job, copy, gateway >>

\* No answer: it arrived, and the answer was lost.
Lose(p) ==
    /\ pc[p] = "asked"
    /\ faults < MaxFaults
    /\ ans' = [ans EXCEPT ![p] = "none"]
    /\ faults' = faults + 1
    /\ UNCHANGED << lease, records, zr, zerohandlers, intent, pc, job, copy, gateway >>

\* A process fails.
Crash(p) ==
    /\ pc[p] # "idle"
    /\ faults < MaxFaults
    /\ Idle(p)
    /\ faults' = faults + 1
    /\ UNCHANGED << lease, records, zr, zerohandlers, intent, gateway >>

----------------------------------------------------------------------------
(* Acting on the answer: section 4.2's table.                               *)

\* The settle won: the auditor will write it, and Python writes nothing. A
\* refund is told only the settle's outcome, and its intent is done. When a
\* settle is told it won, and with whose facts, is SettleAnswers'.
Won(h) ==
    /\ pc[h] = "asked"
    /\ ans[h] = "settle"
    /\ told' = [told EXCEPT ![job[h]] = "settle"]
    /\ intent' = IF job[h] = "refund" /\ intent \in Guarding THEN "done" ELSE intent
    /\ Idle(h)
    /\ UNCHANGED << lease, records, zr, zerohandlers, sent, sends, faults >>

\* The lease decided otherwise: Python writes that, and says so. A settle
\* told a zero reap records the refund with the mark and its own records at
\* no cost, in one transaction.
Otherwise(h) ==
    /\ pc[h] = "asked"
    /\ ans[h] \in Ended
    /\ Write(ans[h], "none")
    /\ IF job[h] = "settle" /\ ans[h] = "zero" THEN NoCost ELSE UNCHANGED zr
    /\ told' = [told EXCEPT ![job[h]] = ans[h]]
    /\ Idle(h)
    /\ UNCHANGED << lease, zerohandlers, intent, sent, sends, faults >>

\* Anything else, for a settle: nothing is written, and the call ends. The
\* gateway may send it again (Send).
Retry(h) ==
    /\ pc[h] = "asked"
    /\ job[h] = "settle"
    /\ ans[h] \notin Decisions
    /\ Idle(h)
    /\ UNCHANGED << lease, records, zr, zerohandlers, intent, gateway, faults >>

\* Anything else, for a refund: today's intent, for the drain. An intent
\* already there is left as it is.
Keep(h) ==
    /\ pc[h] = "asked"
    /\ job[h] = "refund"
    /\ ans[h] \notin Decisions
    /\ intent' = IF intent = "none" THEN "pending" ELSE intent
    /\ told' = [told EXCEPT ![job[h]] = "kept"]
    /\ Idle(h)
    /\ UNCHANGED << lease, records, zr, zerohandlers, sent, sends, faults >>

\* The refund lost to a settle: the auditor writes the winner.
DrainWon ==
    /\ pc["drain"] = "asked"
    /\ ans["drain"] = "settle"
    /\ intent' = "done"
    /\ Idle("drain")
    /\ UNCHANGED << lease, records, zr, zerohandlers, gateway, faults >>

DrainOtherwise ==
    /\ pc["drain"] = "asked"
    /\ ans["drain"] \in Ended
    /\ Write(ans["drain"], "none")
    /\ intent' = "done"
    /\ Idle("drain")
    /\ UNCHANGED << lease, zr, zerohandlers, gateway, faults >>

\* Not decided: the intent stays.
DrainLeave ==
    /\ pc["drain"] = "asked"
    /\ ans["drain"] \notin Decisions
    /\ Idle("drain")
    /\ UNCHANGED << lease, records, zr, zerohandlers, intent, gateway, faults >>

\* The drain's call fails once too often, and it gives up: the intent is
\* dead, and still keeps the reaper off.
GiveUp ==
    /\ pc["drain"] = "ask"
    /\ intent = "pending"
    /\ faults < MaxFaults
    /\ intent' = "dead"
    /\ faults' = faults + 1
    /\ Idle("drain")
    /\ UNCHANGED << lease, records, zr, zerohandlers, gateway >>

\* A person puts a dead intent back for the drain (A5).
Requeue ==
    /\ intent = "dead"
    /\ intent' = "pending"
    /\ UNCHANGED << lease, records, zr, zerohandlers, procs, gateway, faults >>

\* The reaper writes what the answer says, a zero reap with its mark, never
\* what the row's heartbeat fields show.
ReaperOtherwise ==
    /\ pc["reaper"] = "asked"
    /\ ans["reaper"] \in Ended
    /\ Write(ans["reaper"], "none")
    /\ Idle("reaper")
    /\ UNCHANGED << lease, zr, zerohandlers, intent, gateway, faults >>

\* Not decided, or a settle the auditor will write: the reaper looks later.
ReaperLeave ==
    /\ pc["reaper"] = "asked"
    /\ ans["reaper"] \notin Ended
    /\ Idle("reaper")
    /\ UNCHANGED << lease, records, zr, zerohandlers, intent, gateway, faults >>

\* The auditor writes a won settle's records, the body the lease remembers:
\* one transaction that claims the rows only if they are open and counts
\* the key's usage if it did. A redelivered record, or a second node, writes
\* again. How it comes to write (the staged record, the quarantine and the
\* repair worker) is WinnerRepair's; here it writes at last (A6).
AuditorWrite ==
    /\ decided = "settle"
    /\ carried
    /\ Write("settle", wincopy)
    /\ UNCHANGED << lease, zr, zerohandlers, intent, procs, gateway, faults >>

----------------------------------------------------------------------------
(* The lease by itself.                                                     *)

\* The owner ends a request itself, reaping or releasing it, only once its
\* read of the drain log found no terminal for it, and adopts a row it finds
\* instead (TakeRow): the reaper's backstop (section 4.5 of
\* fast-admission-and-batched-settlement.md). The read is its own step
\* (OwnerRead), so a row logged after it loses to the ending, as
\* TerminalOrder permits. A reap is at the last heartbeat the owner logged;
\* with none logged, at zero.
OwnerEnds(d) ==
    /\ up
    /\ decided = "none"
    /\ seen = "empty"
    /\ d = "reap" => Heartbeats = 0 \/ hblease > 0
    /\ d = "zero" => hblease = 0
    /\ decided' = d
    /\ decsnap' = IF d = "reap" THEN hblease ELSE decsnap
    /\ seen' = "none"
    /\ UNCHANGED << carried, wincopy, up, closed, rows, hbrow, hblease, records, zr, zerohandlers, intent, procs, gateway, faults >>

\* The owner reads the drain log, at a renewal, and keeps what it found. It
\* ends a request only over a read that found no row (OwnerEnds); a row it
\* found it adopts (TakeRow). Keeping a read that found one lets
\* AdoptsBeforeEnding tell an ending over a row the read found from one over
\* a row logged after the read.
OwnerRead ==
    /\ up
    /\ decided = "none"
    /\ seen' = IF rows = << >> THEN "empty" ELSE "found"
    /\ UNCHANGED << decided, carried, wincopy, up, closed, rows, hbrow, hblease, decsnap, records, zr, zerohandlers, intent, procs, gateway, faults >>

\* The owner fails, abruptly: a hold it never logged has no winner.
OwnerGone ==
    /\ up
    /\ up' = FALSE
    /\ seen' = "none"
    /\ UNCHANGED << decided, carried, wincopy, closed, rows, hbrow, hblease, decsnap, records, zr, zerohandlers, intent, procs, gateway, faults >>

\* The drain log's first row decides, with its body, unless the lease has
\* decided: a live owner adopts it at a renewal, as its own record, and with
\* the owner gone the lease takes it. So an adopted row is ordered with the
\* owner's records, and a row the owner has not adopted after them.
TakeRow ==
    /\ decided = "none"
    /\ rows # << >>
    /\ decided' = Head(rows)[1]
    /\ carried' = TRUE
    /\ wincopy' = Head(rows)[2]
    /\ seen' = "none"
    /\ UNCHANGED << up, closed, rows, hbrow, hblease, decsnap, records, zr, zerohandlers, intent, procs, gateway, faults >>

\* With nothing in the drain log, the lease closes and decides: a release,
\* or the auditor's reap, at the last snapshot the owner logged, or at zero
\* with none.
Close(d) ==
    /\ ~up
    /\ decided = "none"
    /\ rows = << >>
    /\ d = "reap" => Heartbeats = 0 \/ hblease > 0
    /\ d = "zero" => hblease = 0
    /\ decided' = d
    /\ decsnap' = IF d = "reap" THEN hblease ELSE decsnap
    /\ closed' = TRUE
    /\ UNCHANGED << carried, wincopy, up, rows, seen, hbrow, hblease, records, zr, zerohandlers, intent, procs, gateway, faults >>

\* A lease that has decided closes once its owner is gone.
LeaseClose ==
    /\ ~up
    /\ decided # "none"
    /\ ~closed
    /\ closed' = TRUE
    /\ UNCHANGED << decided, carried, wincopy, up, rows, owner, records, zr, zerohandlers, intent, procs, gateway, faults >>

\* A later router release deletes step 4's zero-reap settle handlers, once
\* the zero-reap gate finds no row with the mark. The mark's writers go back
\* first, which A3 and A4 allow only once no marked request is open. A
\* release lands between calls.
DropHandlers ==
    /\ zerohandlers
    /\ \A p \in Procs : pc[p] = "idle"
    /\ row # "open"
    /\ row # "zero"
    /\ zerohandlers' = FALSE
    /\ UNCHANGED << lease, records, zr, intent, procs, gateway, faults >>

\* Python commits a heartbeat to the row, then forwards it to the owner, who
\* logs it, or never hears it. Each heartbeat is the next snapshot.
Beat ==
    /\ row = "open"
    /\ decided = "none"
    /\ hbrow = hblease
    /\ hbrow < Heartbeats
    /\ hbrow' = hbrow + 1
    /\ UNCHANGED << decided, carried, wincopy, up, closed, rows, seen, hblease, decsnap, records, zr, zerohandlers, intent, procs, gateway, faults >>

Forward ==
    /\ up
    /\ decided = "none"
    /\ hblease < hbrow
    /\ hblease' = hbrow
    /\ UNCHANGED << decided, carried, wincopy, up, closed, rows, seen, hbrow, decsnap, records, zr, zerohandlers, intent, procs, gateway, faults >>

\* Retention deletes the no-cost generation, while an unfinished sibling
\* intent keeps the authorization, its finalized_generation_id still set.
GenGone ==
    /\ gen = "kept"
    /\ gen' = "gone"
    /\ UNCHANGED << lease, records, nocost, fgid, zerohandlers, intent, procs, gateway, faults >>

----------------------------------------------------------------------------

Init ==
    /\ decided = "none"
    /\ carried = FALSE
    /\ wincopy = "none"
    /\ up = TRUE
    /\ closed = FALSE
    /\ rows = << >>
    /\ seen = "none"
    /\ hbrow = 0
    /\ hblease = 0
    /\ decsnap = 0
    /\ row = "open"
    /\ rowcopy = "none"
    /\ usage = 0
    /\ recsnap = 0
    /\ nocost = 0
    /\ fgid = FALSE
    /\ gen = "none"
    /\ zerohandlers = TRUE
    /\ intent = "none"
    /\ pc = [p \in Procs |-> "idle"]
    /\ job = [p \in Procs |-> "look"]
    /\ copy = [p \in Procs |-> "none"]
    /\ ans = [p \in Procs |-> "none"]
    /\ told = [t \in Terminals |-> "none"]
    /\ sent = {}
    /\ sends = 0
    /\ faults = 0

Asks(p) == Decide(p) \/ Decided(p) \/ Record(p)
Acts(h) == Won(h) \/ Otherwise(h) \/ Retry(h) \/ Keep(h)
DrainActs == DrainWon \/ DrainOtherwise \/ DrainLeave
ReaperActs == ReaperOtherwise \/ ReaperLeave
LeaseEnds == TakeRow \/ OwnerRead \/ \E d \in Ended : OwnerEnds(d) \/ Close(d)

Next ==
    \/ \E h \in Handlers :
        \/ Acts(h)
        \/ \E t \in Terminals : \E c \in Carries(t) : Send(h, t, c)
    \/ \E t \in Terminals : Settled(t)
    \/ \E p \in Procs : Asks(p) \/ Fail(p) \/ Lose(p) \/ Crash(p)
    \/ DrainTake
    \/ DrainDone
    \/ Requeue
    \/ DrainActs
    \/ GiveUp
    \/ ReaperTake
    \/ Look
    \/ ReaperActs
    \/ AuditorWrite
    \/ LeaseEnds
    \/ LeaseClose
    \/ OwnerGone
    \/ DropHandlers
    \/ Beat
    \/ Forward
    \/ GenGone

\* The gateway may stop sending, the router keep the zero-reap handlers,
\* Python commit no heartbeat and the owner log none, retention keep the
\* generation, and no fault has to happen. The lease, Python's handlers,
\* the drain, the person, the reaper and the auditor keep doing what they
\* can. Three of these stand for things outside this model: the lease ends
\* and closes, a person rebuilding one a gap stops (A7); a person resolves
\* a dead intent (A5); and the auditor writes a won settle (A6).
Fairness ==
    /\ \A p \in Procs : WF_vars(Asks(p))
    /\ \A h \in Handlers : WF_vars(Acts(h))
    /\ WF_vars(DrainTake)
    /\ WF_vars(DrainDone)
    /\ WF_vars(Requeue)
    /\ WF_vars(DrainActs)
    /\ WF_vars(ReaperTake)
    /\ WF_vars(Look)
    /\ WF_vars(ReaperActs)
    /\ WF_vars(AuditorWrite)
    /\ WF_vars(LeaseEnds)
    /\ WF_vars(LeaseClose)

Spec == Init /\ [][Next]_vars /\ Fairness

----------------------------------------------------------------------------

TypeOK ==
    /\ decided \in Decisions \cup {"none"}
    /\ carried \in BOOLEAN
    /\ wincopy \in Copies \cup {"none"}
    /\ up \in BOOLEAN
    /\ closed \in BOOLEAN
    /\ rows \in UNION {[1..n -> Rows] : n \in 0..2}
    /\ Len(rows) = 2 => rows[1] # rows[2]
    /\ seen \in {"none", "empty", "found"}
    /\ hbrow \in 0..Heartbeats
    /\ hblease \in 0..Heartbeats
    /\ decsnap \in 0..Heartbeats
    /\ row \in Decisions \cup {"open"}
    /\ rowcopy \in Copies \cup {"none"}
    /\ usage \in 0..2
    /\ recsnap \in 0..Heartbeats
    /\ nocost \in 0..2
    /\ fgid \in BOOLEAN
    /\ gen \in {"none", "kept", "gone"}
    /\ zerohandlers \in BOOLEAN
    /\ intent \in {"none", "pending", "dead", "done"}
    /\ pc \in [Procs -> {"idle", "ask", "asked"}]
    /\ job \in [Procs -> Terminals \cup {"look"}]
    /\ copy \in [Procs -> Copies \cup {"none"}]
    /\ ans \in [Procs -> Decisions \cup {"none", "recorded"}]
    /\ told \in [Terminals -> Decisions \cup {"none", "kept"}]
    /\ sent \in SUBSET Rows
    /\ sends \in 0..MaxSends
    /\ faults \in 0..MaxFaults

RecordsTheDecision == row # "open" => row = decided

RecordsTheWinner == row = "settle" => rowcopy = wincopy

CountedOnce == usage = IF row \in {"settle", "reap"} THEN 1 ELSE 0

NoCostOnce == nocost <= 1 /\ (nocost = 1 => decided = "zero")

RecordsTheSnapshot == row = "reap" => recsnap = decsnap

ZeroReapKeepsTheSettle == told["settle"] = "zero" => nocost = 1

KeptIsKept == told["refund"] = "kept" => decided # "none" \/ intent \in Guarding

IntentDoneIsWritten == intent = "done" => row # "open" \/ decided = "settle"

TellsWhatItHeard ==
    [][\A h \in Handlers :
          /\ pc[h] = "asked"
          /\ job[h] \in Terminals
          /\ ans[h] \in Decisions
          /\ pc'[h] = "idle"
          /\ faults' = faults
          => \/ told'[job[h]] = ans[h]
             \/ job[h] = "settle" /\ told'[job[h]] = told[job[h]]]_vars

WonEndsTheIntent == told["refund"] = "settle" /\ row = "open" => intent \notin Guarding

OnlySent ==
    /\ decided = "settle" => << "settle", wincopy >> \in sent
    /\ intent # "none" => << "refund", "none" >> \in sent
    /\ \A i \in 1..Len(rows) : rows[i] \in sent

RowsStay == [][Len(rows') >= Len(rows) /\ SubSeq(rows', 1, Len(rows)) = rows]_vars

AdoptsBeforeEnding ==
    [][ up /\ decided = "none" /\ decided' # "none" /\ rows # << >> =>
          \/ decided' = Head(rows)[1] /\ wincopy' = Head(rows)[2]
          \/ \E p \in Procs :
                 /\ pc[p] = "ask" /\ pc'[p] = "asked"
                 /\ job[p] = decided' /\ ans'[p] = decided' /\ wincopy' = copy[p]
          \/ seen = "empty" /\ ~carried' ]_vars

CallsKeepTheirBodies ==
    [][ /\ \A p \in Procs :
               pc[p] # "idle" /\ pc'[p] # "idle" => job'[p] = job[p] /\ copy'[p] = copy[p]
        /\ Len(rows') > Len(rows) =>
               \E p \in Procs :
                   pc[p] = "ask" /\ ans'[p] = "recorded" /\ rows'[Len(rows')] = << job[p], copy[p] >> ]_vars

Recorded == <>(row # "open")

IntentsEnd == intent \in Guarding ~> intent = "done"

=============================================================================
