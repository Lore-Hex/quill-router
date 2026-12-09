-------------------------- MODULE RecordHandover ---------------------------
(***************************************************************************)
(* One leased request whose settle's records are the auditor's to write,    *)
(* from docs/design/fast-admission-terminals.md sections 4.2 to 4.4: the    *)
(* mark, the settle that asks the lease and writes no intent, the edge, the *)
(* refund's intent and its drain, the reaper, and the batch the auditor     *)
(* writes.                                                                  *)
(*                                                                          *)
(* This is written before the code. Nothing implements it yet.              *)
(*                                                                          *)
(* The rule being checked: every charge the lease made is recorded, and     *)
(* counted on its key, exactly once, whoever crashes; what is recorded for  *)
(* a settle is the body that won; and a settle answered finished is the     *)
(* lease's winner, with the winner's facts.                                 *)
(*                                                                          *)
(* ACTORS                                                                   *)
(*                                                                          *)
(*   The lease. It decides the request once: settled, refunded (or          *)
(*   released), or reaped at the last heartbeat's charge. For a settle it   *)
(*   remembers the body that won. Its owner decides the first terminal it   *)
(*   hears, or ends the request itself. With the owner gone, terminals go   *)
(*   to the drain log, one row per terminal and body, whose first row       *)
(*   decides; if there is none, the lease closes and decides: an owner that *)
(*   crashed before it logged the hold leaves no winner, and the lease's    *)
(*   closure releases it. Until the lease is closed a terminal is recorded  *)
(*   in the drain log, even once the lease has decided, but one the drain   *)
(*   log already has may be told the decision, which the auditor stores     *)
(*   (step 6); the reaper is told it always. Once closed, the drain log     *)
(*   takes no more rows, and a terminal is told the decision. A closed      *)
(*   lease's record is deleted when it retires; with no winner, it is the   *)
(*   only thing that says the request was released.                         *)
(*                                                                          *)
(*   The gateway. It sends a settle, with either of two bodies, or a        *)
(*   refund, again and again. It keeps its copy of a terminal until it has  *)
(*   a final answer, and retries the rest: a settle is kept nowhere else.   *)
(*                                                                          *)
(*   Handlers: Python's routes. A handler reads the row, asks the lease,    *)
(*   and then follows the table in section 4.2. A settle that won is        *)
(*   answered finished, with the winner's facts; a decision of anything     *)
(*   else is written and said; anything else writes nothing and answers     *)
(*   retry. A refund told anything but a decision keeps today's intent.     *)
(*                                                                          *)
(*   The edge. It answers a settle the lease's owner says won, asking only  *)
(*   the owner, and writes nothing. Anything else passes through to Python, *)
(*   unchanged.                                                             *)
(*                                                                          *)
(*   The drain. It asks the lease again for a refund's intent. After calls  *)
(*   that keep failing it gives up: the intent is dead, as today.           *)
(*                                                                          *)
(*   A person. The dead-intent alert pages them, and they put a dead        *)
(*   intent back for the drain.                                             *)
(*                                                                          *)
(*   The reaper. It asks the lease what became of a request whose row is    *)
(*   still open and that has no pending or dead intent, which the drain or  *)
(*   a person owns as today, and sends it nothing.                          *)
(*                                                                          *)
(*   The auditor. It writes the records of a settle that won, the body the  *)
(*   lease remembers, then marks its work done.                             *)
(*                                                                          *)
(* A write is one transaction on the request's rows. It claims them only if *)
(* they are open, and counts the key's usage if it did.                     *)
(*                                                                          *)
(* WHAT IS ABSTRACTED                                                       *)
(*                                                                          *)
(*   - The wires. Both, and the mode that finishes before it answers,       *)
(*     follow one table.                                                    *)
(*   - Amounts. A request is counted on its key or is not.                  *)
(*   - A settle's bytes. Two bodies stand for one settle on its two wires,  *)
(*     or a retry whose bytes differ: a settle carries one, a refund none.  *)
(*   - Other requests. A batch's rows are written one transaction's worth   *)
(*     at a time, and one request's cannot affect another's.                *)
(*   - Which requests are marked. This one is, and a mark never changes.    *)
(*   - A release is a refund here: neither is charged. A closed lease's     *)
(*     zero reap is a reap.                                                 *)
(*   - Time. The reaper may look at any moment, not only once the row has   *)
(*     expired, and a closed lease may retire at any moment once allowed.   *)
(*   - A write's claims. The authorization's, the reservation's and the     *)
(*     key's usage are one transaction here, as they are in the code; a     *)
(*     write that claimed one row and not the other is not modeled.         *)
(*   - A lagging answer. The lease's answer to a look is "none" only before *)
(*     it decides; an answer of pending after it has decided, before the    *)
(*     auditor's batch commits, is a failed call here, which costs a fault. *)
(*     So is a finished answer whose winner's record is not readable yet,   *)
(*     which answers retry.                                                 *)
(*   - A front door that cannot reach a live owner. It records a terminal   *)
(*     in the drain log as it would with the owner gone; that costs a       *)
(*     fault.                                                               *)
(*   - The edge's checks. It takes only a settle it would answer (a live    *)
(*     ticket, an eligible route); passing one through is Python's send.    *)
(*     An owner it cannot reach passes through; a past cutoff with the      *)
(*     owner up is a failed call here, at a fault's cost.                   *)
(*   - The drain's attempts. The calls that fail before it gives up are one *)
(*     fault. A person resolves a dead intent by putting it back; approving *)
(*     a release, which lets the reaper free the hold, is not modeled.      *)
(*                                                                          *)
(* ASSUMPTIONS, each with a mutant that widens it (proofs/manifest.toml)    *)
(*                                                                          *)
(*   A1. The lease decides once: TerminalOrder's claim. Which terminal it   *)
(*       decides (the owner's first, else the drain log's first row) is     *)
(*       TerminalOrder's too: here any decision is recorded as made, so a   *)
(*       lease taking another row breaks none of these claims. Mutant       *)
(*       the-lease-decides-again.                                           *)
(*                                                                          *)
(*   A2. Every settle of a marked request carries the rows to write, so no  *)
(*       release from before that code answers one. Mutant                  *)
(*       a-settle-without-its-rows.                                         *)
(*                                                                          *)
(*   A3. No reaper from before section 4.4 runs while a marked request is   *)
(*       open. Mutant the-reaper-does-not-ask.                              *)
(*                                                                          *)
(*   A4. No drain from before step 4 runs beside handlers that ask the      *)
(*       lease first. Today's drain leaves a refund undecided when the      *)
(*       lease reaped the request, unless the reap recorded a stream's      *)
(*       snapshot (section 3); here a reap is a reap. With handlers that    *)
(*       ask first, a refund's intent can stand beside a reap the owner     *)
(*       made, and it keeps the reaper off: nobody records the reap.        *)
(*       Mutant an-old-drain-leaves-it.                                     *)
(*                                                                          *)
(*   So Python is rolled back past A2, A3 or A4 only once nothing is marked *)
(*   and the last marked request has ended.                                 *)
(*                                                                          *)
(*   A5. A person resolves every dead intent: the dead-intent alert pages.  *)
(*       Mutant nobody-resolves-a-dead-intent.                              *)
(*                                                                          *)
(* THE CLAIMS                                                               *)
(*                                                                          *)
(*   RecordsTheDecision. What the rows record is what the lease decided.    *)
(*                                                                          *)
(*   RecordsTheWinner. A settle the rows record is the body that won at the *)
(*   lease, not a retry's that lost.                                        *)
(*                                                                          *)
(*   CountedOnce. The key's usage has a charged request once and any other  *)
(*   request never.                                                         *)
(*                                                                          *)
(*   ToldTheTruth. Every outcome the gateway is told is what the lease      *)
(*   decided: a settle is answered finished only if it won.                 *)
(*                                                                          *)
(*   WinnersFacts. An answer that the settle won states the winner's facts, *)
(*   never a losing body's.                                                 *)
(*                                                                          *)
(*   KeptIsKept. A gateway told that a terminal is kept can forget it: the  *)
(*   lease has decided, or it is a refund whose intent, pending or dead, is *)
(*   there to make it. Nothing but the gateway's copy keeps a settle.       *)
(*                                                                          *)
(*   DoneIsWritten. The auditor's work is done only once the records are    *)
(*   there.                                                                 *)
(*                                                                          *)
(*   IntentDoneIsWritten. The refund's intent is done only once the rows    *)
(*   are written, or once a settle won, which the auditor writes.           *)
(*                                                                          *)
(*   OnlySent. Nothing decides a settle, keeps an intent of, or records in  *)
(*   the drain log a body the gateway never sent.                           *)
(*                                                                          *)
(*   RowsStay. A drain-log row keeps the body it was saved with: the log    *)
(*   only appends.                                                          *)
(*                                                                          *)
(*   Recorded and IntentsEnd. The request's outcome is recorded at last,    *)
(*   and an intent that is pending or dead ends done.                       *)
(*                                                                          *)
(*   AuditorFinishes and DoneStaysDone. The auditor marks a won settle's    *)
(*   work done at last, which lets its lease retire, and never undoes the   *)
(*   mark.                                                                  *)
(*                                                                          *)
(* Two fences keep a won settle from being counted twice: Python does not   *)
(* write a settle the lease says won, and a write claims only open rows.    *)
(* The second is enough for the count: a handler that also writes a won     *)
(* settle, with the winner's body, breaks nothing (the survivor             *)
(* python-writes-it-too). The first keeps a retry that lost out of the      *)
(* rows: a handler that writes its own body breaks RecordsTheWinner (the    *)
(* mutant python-writes-its-own-copy).                                      *)
(***************************************************************************)

EXTENDS Naturals, Sequences

CONSTANTS
    Handlers,   \* Python's routes, each with one of the gateway's terminals
    MaxSends,   \* terminals the gateway sends, retries included
    MaxFaults   \* crashes, lost answers, calls that fail and drains that give up

Terminals == {"settle", "refund"}
Decisions == {"settle", "refund", "reap"}
Uncharged == {"refund"}
Ended == {"refund", "reap"}
Procs == Handlers \cup {"edge", "drain", "reaper"}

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
    retired,    \* the closed lease's record is deleted
    rows,       \* the lease's drain log: a terminal and its body per row
    row,        \* what the request's rows record, or "open"
    rowcopy,    \* the body of a settle the rows record, or "none"
    usage,      \* times the request was counted on its key
    aud,        \* the auditor's work on it: "idle", "wrote" or "done"
    intent,     \* the refund's intent: "none", "pending", "dead" or "done"
    pc,         \* per process: "idle", "ask" or "asked"
    job,        \* per process: the terminal it asks for, or "look"
    copy,       \* per process: the body it asks with, or "none"
    ans,        \* per process: what the lease answered
    told,       \* per terminal: the final answer the gateway has, or "none"
    toldcopy,   \* the body whose facts an answer that the settle won stated
    sent,       \* the terminals the gateway has sent, each with its body
    sends,      \* terminals sent
    faults      \* faults so far

vars == << decided, carried, wincopy, up, closed, retired, rows, row, rowcopy, usage, aud, intent, pc, job, copy, ans, told, toldcopy, sent, sends, faults >>

lease == << decided, carried, wincopy, up, closed, retired, rows >>
records == << row, rowcopy, usage >>
procs == << pc, job, copy, ans >>
gateway == << told, toldcopy, sent >>

----------------------------------------------------------------------------

\* One transaction on the rows: it claims them only if they are open.
Write(d, c) ==
    /\ row' = IF row = "open" THEN d ELSE row
    /\ rowcopy' = IF row = "open" THEN c ELSE rowcopy
    /\ usage' = IF row = "open" /\ d \notin Uncharged THEN usage + 1 ELSE usage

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
(* What starts a process. A settled row answers by itself.                  *)

\* Python takes a terminal, a settle with one of its bodies.
Send(h, t, c) ==
    /\ pc[h] = "idle"
    /\ sends < MaxSends
    /\ row = "open"
    /\ Take(h, t, c)
    /\ sent' = sent \cup {<< t, c >>}
    /\ sends' = sends + 1
    /\ UNCHANGED << lease, records, aud, intent, ans, told, toldcopy, faults >>

\* The edge takes a settle.
EdgeSend(c) ==
    /\ pc["edge"] = "idle"
    /\ sends < MaxSends
    /\ row = "open"
    /\ Take("edge", "settle", c)
    /\ sent' = sent \cup {<< "settle", c >>}
    /\ sends' = sends + 1
    /\ UNCHANGED << lease, records, aud, intent, ans, told, toldcopy, faults >>

\* A terminal whose rows are written is answered from them, without the
\* lease: with what was recorded, and for a settle recorded, its facts. It
\* adds nothing to what was sent: nothing acts on the body it carries.
Settled(h, t) ==
    /\ pc[h] = "idle"
    /\ sends < MaxSends
    /\ row # "open"
    /\ told' = [told EXCEPT ![t] = row]
    /\ toldcopy' = IF row = "settle" THEN rowcopy ELSE toldcopy
    /\ sends' = sends + 1
    /\ UNCHANGED << lease, records, aud, intent, procs, sent, faults >>

\* The drain asks for the refund's intent.
DrainTake ==
    /\ pc["drain"] = "idle"
    /\ intent = "pending"
    /\ row = "open"
    /\ Take("drain", "refund", "none")
    /\ UNCHANGED << lease, records, aud, intent, ans, gateway, sends, faults >>

DrainDone ==
    /\ intent = "pending"
    /\ row # "open"
    /\ intent' = "done"
    /\ UNCHANGED << lease, records, aud, procs, gateway, sends, faults >>

\* A pending or dead intent keeps the reaper off the row: the drain, or a
\* person, owns it.
ReaperTake ==
    /\ pc["reaper"] = "idle"
    /\ row = "open"
    /\ intent \notin Guarding
    /\ Take("reaper", "look", "none")
    /\ UNCHANGED << lease, records, aud, intent, ans, gateway, sends, faults >>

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
    /\ Answered(p, job[p])
    /\ UNCHANGED << up, closed, retired, rows, records, aud, intent, job, copy, gateway, sends, faults >>

\* The owner says what the lease decided, to whoever asks, with the winner's
\* digest. With the owner gone, only the reaper's look is told until the
\* lease is closed, and a terminal the drain log already has, from the
\* winner the auditor stores; the edge asks only the owner. A retired lease
\* says nothing.
Decided(p) ==
    /\ pc[p] = "ask"
    /\ decided # "none"
    /\ ~retired
    /\ IF p = "edge" THEN up ELSE job[p] = "look" \/ up \/ closed \/ Logged(p)
    /\ Answered(p, decided)
    /\ UNCHANGED << lease, records, aud, intent, job, copy, gateway, sends, faults >>

\* With the owner gone, a terminal goes to the drain log, which does not know
\* what the lease decided, until the lease closes. A front door that cannot
\* reach a live owner does the same, at the cost of a fault. A row is kept
\* once per terminal and body. The edge never writes the drain log.
Record(p) ==
    /\ pc[p] = "ask"
    /\ p # "edge"
    /\ job[p] \in Terminals
    /\ ~closed
    /\ ~up \/ faults < MaxFaults
    /\ rows' = IF Len(rows) < 2 /\ ~Logged(p) THEN Append(rows, << job[p], copy[p] >>) ELSE rows
    /\ Answered(p, "recorded")
    /\ faults' = IF up THEN faults + 1 ELSE faults
    /\ UNCHANGED << decided, carried, wincopy, up, closed, retired, records, aud, intent, job, copy, gateway, sends >>

\* The reaper learns that the lease has not decided.
Look ==
    /\ pc["reaper"] = "ask"
    /\ decided = "none"
    /\ Answered("reaper", "none")
    /\ UNCHANGED << lease, records, aud, intent, job, copy, gateway, sends, faults >>

\* A retired lease's record is gone: whoever asks is told pending.
Gone(p) ==
    /\ pc[p] = "ask"
    /\ retired
    /\ Answered(p, "none")
    /\ UNCHANGED << lease, records, aud, intent, job, copy, gateway, sends, faults >>

\* No answer: the call never arrived.
Fail(p) ==
    /\ pc[p] = "ask"
    /\ faults < MaxFaults
    /\ Answered(p, "none")
    /\ faults' = faults + 1
    /\ UNCHANGED << lease, records, aud, intent, job, copy, gateway, sends >>

\* No answer: it arrived, and the answer was lost.
Lose(p) ==
    /\ pc[p] = "asked"
    /\ faults < MaxFaults
    /\ ans' = [ans EXCEPT ![p] = "none"]
    /\ faults' = faults + 1
    /\ UNCHANGED << lease, records, aud, intent, pc, job, copy, gateway, sends >>

Crash(p) ==
    /\ pc[p] # "idle"
    /\ faults < MaxFaults
    /\ Idle(p)
    /\ faults' = faults + 1
    /\ UNCHANGED << lease, records, aud, intent, gateway, sends >>

----------------------------------------------------------------------------
(* Acting on the answer: section 4.2's table.                               *)

\* The settle won: the auditor will write it. The answer states the winner's
\* facts, from the body sent if it is the winner, else from the winner's
\* record. A refund is told the settle's outcome, and its intent is done.
Won(p) ==
    /\ pc[p] = "asked"
    /\ ans[p] = "settle"
    /\ told' = [told EXCEPT ![job[p]] = "settle"]
    /\ toldcopy' = wincopy
    /\ intent' = IF job[p] = "refund" /\ intent \in Guarding THEN "done" ELSE intent
    /\ Idle(p)
    /\ UNCHANGED << lease, records, aud, sent, sends, faults >>

\* The lease decided otherwise: Python writes that, and says so.
Otherwise(h) ==
    /\ pc[h] = "asked"
    /\ ans[h] \in Ended
    /\ Write(ans[h], "none")
    /\ told' = [told EXCEPT ![job[h]] = ans[h]]
    /\ Idle(h)
    /\ UNCHANGED << lease, aud, intent, toldcopy, sent, sends, faults >>

\* Anything else, for a settle: nothing is written, and the gateway keeps
\* its copy and retries.
Retry(h) ==
    /\ pc[h] = "asked"
    /\ job[h] = "settle"
    /\ ans[h] \notin Decisions
    /\ Idle(h)
    /\ UNCHANGED << lease, records, aud, intent, gateway, sends, faults >>

\* Anything else, for a refund: today's intent, for the drain. An intent
\* already there is left as it is.
Keep(h) ==
    /\ pc[h] = "asked"
    /\ job[h] = "refund"
    /\ ans[h] \notin Decisions
    /\ intent' = IF intent = "none" THEN "pending" ELSE intent
    /\ told' = [told EXCEPT !["refund"] = "kept"]
    /\ Idle(h)
    /\ UNCHANGED << lease, records, aud, toldcopy, sent, sends, faults >>

\* The edge passes through what it does not answer: an owner it cannot
\* reach, no answer, or a lease that decided otherwise. Python takes the
\* same request, with the same body.
PassThrough(h) ==
    /\ pc[h] = "idle"
    /\ \/ pc["edge"] = "ask" /\ ~up
       \/ pc["edge"] = "asked" /\ ans["edge"] # "settle"
    /\ pc' = [pc EXCEPT ![h] = "ask", !["edge"] = "idle"]
    /\ job' = [job EXCEPT ![h] = "settle", !["edge"] = "look"]
    /\ copy' = [copy EXCEPT ![h] = copy["edge"], !["edge"] = "none"]
    /\ ans' = [ans EXCEPT !["edge"] = "none"]
    /\ UNCHANGED << lease, records, aud, intent, gateway, sends, faults >>

\* The refund lost to a settle: the auditor writes the winner.
DrainWon ==
    /\ pc["drain"] = "asked"
    /\ ans["drain"] = "settle"
    /\ intent' = "done"
    /\ Idle("drain")
    /\ UNCHANGED << lease, records, aud, gateway, sends, faults >>

DrainOtherwise ==
    /\ pc["drain"] = "asked"
    /\ ans["drain"] \in Ended
    /\ Write(ans["drain"], "none")
    /\ intent' = "done"
    /\ Idle("drain")
    /\ UNCHANGED << lease, aud, gateway, sends, faults >>

\* Not decided: the intent stays.
DrainLeave ==
    /\ pc["drain"] = "asked"
    /\ ans["drain"] \notin Decisions
    /\ Idle("drain")
    /\ UNCHANGED << lease, records, aud, intent, gateway, sends, faults >>

\* The drain's call fails once too often, and it gives up: the intent is
\* dead, and still keeps the reaper off.
GiveUp ==
    /\ pc["drain"] = "ask"
    /\ intent = "pending"
    /\ faults < MaxFaults
    /\ intent' = "dead"
    /\ faults' = faults + 1
    /\ Idle("drain")
    /\ UNCHANGED << lease, records, aud, gateway, sends >>

\* A person puts a dead intent back for the drain (A5).
Requeue ==
    /\ intent = "dead"
    /\ intent' = "pending"
    /\ UNCHANGED << lease, records, aud, procs, gateway, sends, faults >>

ReaperOtherwise ==
    /\ pc["reaper"] = "asked"
    /\ ans["reaper"] \in Ended
    /\ Write(ans["reaper"], "none")
    /\ Idle("reaper")
    /\ UNCHANGED << lease, aud, intent, gateway, sends, faults >>

\* Not decided, or a settle the auditor will write: the reaper looks later.
ReaperLeave ==
    /\ pc["reaper"] = "asked"
    /\ ans["reaper"] \notin Ended
    /\ Idle("reaper")
    /\ UNCHANGED << lease, records, aud, intent, gateway, sends, faults >>

----------------------------------------------------------------------------
(* The lease by itself.                                                     *)

OwnerEnds(d) ==
    /\ up
    /\ decided = "none"
    /\ decided' = d
    /\ UNCHANGED << carried, wincopy, up, closed, retired, rows, records, aud, intent, procs, gateway, sends, faults >>

\* The owner fails, abruptly: a hold it never logged has no winner.
OwnerGone ==
    /\ up
    /\ up' = FALSE
    /\ UNCHANGED << decided, carried, wincopy, closed, retired, rows, records, aud, intent, procs, gateway, sends, faults >>

\* The drain log's first row decides, with its body.
TakeRow ==
    /\ ~up
    /\ decided = "none"
    /\ rows # << >>
    /\ decided' = Head(rows)[1]
    /\ carried' = TRUE
    /\ wincopy' = Head(rows)[2]
    /\ UNCHANGED << up, closed, retired, rows, records, aud, intent, procs, gateway, sends, faults >>

\* With nothing in the drain log, the lease closes and decides.
Close(d) ==
    /\ ~up
    /\ decided = "none"
    /\ rows = << >>
    /\ decided' = d
    /\ closed' = TRUE
    /\ UNCHANGED << carried, wincopy, up, retired, rows, records, aud, intent, procs, gateway, sends, faults >>

\* A lease that has decided closes once its owner is gone.
LeaseClose ==
    /\ ~up
    /\ decided # "none"
    /\ ~closed
    /\ closed' = TRUE
    /\ UNCHANGED << decided, carried, wincopy, up, retired, rows, records, aud, intent, procs, gateway, sends, faults >>

\* A closed lease's record is deleted, but only once the row it decided is
\* written: with no winner, nothing else says what it decided.
Retire ==
    /\ closed
    /\ row # "open"
    /\ retired' = TRUE
    /\ UNCHANGED << decided, carried, wincopy, up, closed, rows, records, aud, intent, procs, gateway, sends, faults >>

----------------------------------------------------------------------------
(* The auditor. A redelivered record, or another member's crash, writes     *)
(* again. It writes the body the lease remembers.                           *)

AuditorWrite ==
    /\ aud # "done"
    /\ decided = "settle"
    /\ carried
    /\ row' = IF row = "open" THEN "settle" ELSE row
    /\ rowcopy' = IF row = "open" THEN wincopy ELSE rowcopy
    /\ usage' = IF row = "open" THEN usage + 1 ELSE usage
    /\ aud' = "wrote"
    /\ UNCHANGED << lease, intent, procs, gateway, sends, faults >>

AuditorDone ==
    /\ aud = "wrote"
    /\ aud' = "done"
    /\ UNCHANGED << lease, records, intent, procs, gateway, sends, faults >>

AuditorCrash ==
    /\ aud = "wrote"
    /\ faults < MaxFaults
    /\ aud' = "idle"
    /\ faults' = faults + 1
    /\ UNCHANGED << lease, records, intent, procs, gateway, sends >>

----------------------------------------------------------------------------

Init ==
    /\ decided = "none"
    /\ carried = FALSE
    /\ wincopy = "none"
    /\ up = TRUE
    /\ closed = FALSE
    /\ retired = FALSE
    /\ rows = << >>
    /\ row = "open"
    /\ rowcopy = "none"
    /\ usage = 0
    /\ aud = "idle"
    /\ intent = "none"
    /\ pc = [p \in Procs |-> "idle"]
    /\ job = [p \in Procs |-> "look"]
    /\ copy = [p \in Procs |-> "none"]
    /\ ans = [p \in Procs |-> "none"]
    /\ told = [t \in Terminals |-> "none"]
    /\ toldcopy = "none"
    /\ sent = {}
    /\ sends = 0
    /\ faults = 0

Asks(p) == Decide(p) \/ Decided(p) \/ Record(p)
Acts(h) == Won(h) \/ Otherwise(h) \/ Retry(h) \/ Keep(h)
DrainActs == DrainWon \/ DrainOtherwise \/ DrainLeave
ReaperActs == ReaperOtherwise \/ ReaperLeave
LeaseEnds == TakeRow \/ \E d \in Ended : OwnerEnds(d) \/ Close(d)

Next ==
    \/ \E h \in Handlers : Acts(h) \/ PassThrough(h) \/ \E t \in Terminals : Settled(h, t) \/ \E c \in Carries(t) : Send(h, t, c)
    \/ \E c \in Copies : EdgeSend(c)
    \/ Won("edge")
    \/ \E p \in Procs : Asks(p) \/ Gone(p) \/ Fail(p) \/ Lose(p) \/ Crash(p)
    \/ DrainTake
    \/ DrainDone
    \/ Requeue
    \/ DrainActs
    \/ GiveUp
    \/ ReaperTake
    \/ Look
    \/ ReaperActs
    \/ LeaseEnds
    \/ LeaseClose
    \/ OwnerGone
    \/ Retire
    \/ AuditorWrite
    \/ AuditorDone
    \/ AuditorCrash

\* The gateway may stop sending, the edge stop answering and a closed lease
\* never retire, and no fault has to happen. The lease, Python's handlers,
\* the drain, the person, the reaper and the auditor keep doing what they
\* can. Three of these stand for things outside this model: the lease ends
\* and closes, so no unrecovered gap in its log stops it (AuditorCommit); the
\* auditor writes a won settle, so the record topic's consumer stages its
\* full record in time; and a person resolves a dead intent (A5).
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
    /\ WF_vars(LeaseEnds)
    /\ WF_vars(LeaseClose)
    /\ WF_vars(AuditorWrite)
    /\ WF_vars(AuditorDone)

Spec == Init /\ [][Next]_vars /\ Fairness

----------------------------------------------------------------------------

TypeOK ==
    /\ decided \in Decisions \cup {"none"}
    /\ carried \in BOOLEAN
    /\ wincopy \in Copies \cup {"none"}
    /\ up \in BOOLEAN
    /\ closed \in BOOLEAN
    /\ retired \in BOOLEAN
    /\ rows \in UNION {[1..n -> Rows] : n \in 0..2}
    /\ Len(rows) = 2 => rows[1] # rows[2]
    /\ row \in Decisions \cup {"open"}
    /\ rowcopy \in Copies \cup {"none"}
    /\ usage \in 0..2
    /\ aud \in {"idle", "wrote", "done"}
    /\ intent \in {"none", "pending", "dead", "done"}
    /\ pc \in [Procs -> {"idle", "ask", "asked"}]
    /\ job \in [Procs -> Terminals \cup {"look"}]
    /\ copy \in [Procs -> Copies \cup {"none"}]
    /\ ans \in [Procs -> Decisions \cup {"none", "recorded"}]
    /\ told \in [Terminals -> Decisions \cup {"none", "kept"}]
    /\ toldcopy \in Copies \cup {"none"}
    /\ sent \in SUBSET Rows
    /\ sends \in 0..MaxSends
    /\ faults \in 0..MaxFaults

RecordsTheDecision == row # "open" => row = decided

RecordsTheWinner == row = "settle" => rowcopy = wincopy

CountedOnce == usage = IF row \in {"settle", "reap"} THEN 1 ELSE 0

ToldTheTruth == \A t \in Terminals : told[t] \in Decisions => told[t] = decided

WinnersFacts == (\E t \in Terminals : told[t] = "settle") => toldcopy = wincopy

KeptIsKept ==
    \A t \in Terminals :
        told[t] = "kept" => decided # "none" \/ (t = "refund" /\ intent \in Guarding)

DoneIsWritten == aud = "done" => row = "settle"

IntentDoneIsWritten == intent = "done" => row # "open" \/ decided = "settle"

OnlySent ==
    /\ decided = "settle" => << "settle", wincopy >> \in sent
    /\ intent # "none" => << "refund", "none" >> \in sent
    /\ \A i \in 1..Len(rows) : rows[i] \in sent

RowsStay == [][Len(rows') >= Len(rows) /\ SubSeq(rows', 1, Len(rows)) = rows]_vars

Recorded == <>(row # "open")

IntentsEnd == intent \in Guarding ~> intent = "done"

AuditorFinishes == decided = "settle" ~> aud = "done"

DoneStaysDone == [][aud = "done" => aud' = "done"]_vars

=============================================================================
