-------------------------- MODULE RecordHandover ---------------------------
(***************************************************************************)
(* One leased request whose settle's records are the auditor's to write,    *)
(* from docs/design/fast-admission-terminals.md section 4: the mark, the    *)
(* settle that asks the lease first, the drain, the reaper, and the batch   *)
(* the auditor writes.                                                      *)
(*                                                                          *)
(* This is written before the code. Nothing implements it yet.              *)
(*                                                                          *)
(* The rule being checked: every charge the lease made is recorded, and     *)
(* counted on its key, exactly once, whoever crashes.                       *)
(*                                                                          *)
(* ACTORS                                                                   *)
(*                                                                          *)
(*   The lease. It decides the request once: settled, refunded (or          *)
(*   released), or reaped at the last heartbeat's charge. Its owner decides *)
(*   the first terminal it hears, or ends the request itself. With the      *)
(*   owner gone, terminals go to the drain log, whose first row decides; if *)
(*   there is none, the lease closes and decides.                           *)
(*                                                                          *)
(*   Handlers: Python's routes. The gateway sends a settle or a refund,     *)
(*   again and again, and each is handled by one of them. A handler reads   *)
(*   the row, asks the lease, and then follows the table in section 4.2.    *)
(*                                                                          *)
(*   The drain. It asks the lease again for each intent a handler left.     *)
(*                                                                          *)
(*   The reaper. It asks the lease what became of a request whose row is    *)
(*   still open, and sends it nothing.                                      *)
(*                                                                          *)
(*   The auditor. It writes the records of a settle that won, then marks    *)
(*   its work done.                                                         *)
(*                                                                          *)
(* A write is one transaction on the request's rows. It claims them only if *)
(* they are open, and counts the key's usage if it did.                     *)
(*                                                                          *)
(* WHAT IS ABSTRACTED                                                       *)
(*                                                                          *)
(*   - The wires. Both, and the mode that finishes before it answers,       *)
(*     follow one table.                                                    *)
(*   - Amounts. A request is counted on its key or is not.                  *)
(*   - Other requests. A batch's rows are written one transaction's worth   *)
(*     at a time, and one request's cannot affect another's.                *)
(*   - Which requests are marked. This one is, and a mark never changes.    *)
(*   - A release is a refund here: neither is charged.                      *)
(*   - Time. The reaper may look at any moment, not only once the row has   *)
(*     expired.                                                             *)
(*                                                                          *)
(* ASSUMPTIONS, each with a mutant that widens it (proofs/manifest.toml)    *)
(*                                                                          *)
(*   A1. The lease decides once: TerminalOrder's claim. Mutant              *)
(*       the-lease-decides-again.                                           *)
(*                                                                          *)
(*   A2. Every settle of a marked request carries the rows to write, so no  *)
(*       release from before that code answers one. Mutant                  *)
(*       a-settle-without-its-rows.                                         *)
(*                                                                          *)
(*   A3. No reaper from before section 4.4 runs while a marked request is   *)
(*       open. Mutant the-reaper-does-not-ask.                              *)
(*                                                                          *)
(*   So Python is rolled back past either only once nothing is marked and   *)
(*   the last marked request has ended.                                     *)
(*                                                                          *)
(* THE CLAIMS                                                               *)
(*                                                                          *)
(*   RecordsTheDecision. What the rows record is what the lease decided.    *)
(*                                                                          *)
(*   CountedOnce. The key's usage has a charged request once and any other  *)
(*   request never.                                                         *)
(*                                                                          *)
(*   ToldTheTruth. A gateway told that its settle is finished was told so   *)
(*   of one the lease charged.                                              *)
(*                                                                          *)
(*   KeptIsKept. A gateway told that its terminal is kept can forget it:    *)
(*   the lease has decided, or an intent or a drain-log row is there to     *)
(*   make it.                                                               *)
(*                                                                          *)
(*   DoneIsWritten. The auditor's work is done only once the records are    *)
(*   there.                                                                 *)
(*                                                                          *)
(*   Recorded and IntentsEnd. The request's outcome is recorded at last,    *)
(*   and every intent ends.                                                 *)
(*                                                                          *)
(* The lease's one decision and the claim on open rows are two fences on    *)
(* one hole. With the claim in place, a handler that also writes a won      *)
(* settle itself breaks nothing (the survivor python-writes-it-too).        *)
(***************************************************************************)

EXTENDS Naturals, Sequences

CONSTANTS
    Handlers,   \* Python's routes, each with one of the gateway's terminals
    MaxSends,   \* terminals the gateway sends, retries included
    MaxFaults   \* crashes, lost answers and calls that fail, of all actors

Terminals == {"settle", "refund"}
Decisions == {"settle", "refund", "reap"}
Uncharged == {"refund"}
Ended == {"refund", "reap"}
Procs == Handlers \cup {"drain", "reaper"}

VARIABLES
    decided,    \* what the lease decided, or "none"
    carried,    \* the settle that won carried the rows to write (A2)
    up,         \* the lease's owner can be reached
    rows,       \* the lease's drain log
    row,        \* what the request's rows record, or "open"
    usage,      \* times the request was counted on its key
    aud,        \* the auditor's work on it: "idle", "wrote" or "done"
    intent,     \* per terminal: Python's intent, "none", "pending" or "done"
    pc,         \* per process: "idle", "ask" or "asked"
    job,        \* per process: the terminal it asks for, or "look"
    ans,        \* per process: what the lease answered
    told,       \* what the gateway has been told: "finished", "kept"
    sends,      \* terminals sent
    faults      \* faults so far

vars == << decided, carried, up, rows, row, usage, aud, intent, pc, job, ans, told, sends, faults >>

lease == << decided, carried, up, rows >>
records == << row, usage >>
procs == << pc, job, ans >>

----------------------------------------------------------------------------

\* One transaction on the rows: it claims them only if they are open.
Write(d) ==
    /\ row' = IF row = "open" THEN d ELSE row
    /\ usage' = IF row = "open" /\ d \notin Uncharged THEN usage + 1 ELSE usage

\* A process that is idle has no job, and no answer until the lease gives one.
Idle(p) ==
    /\ pc' = [pc EXCEPT ![p] = "idle"]
    /\ job' = [job EXCEPT ![p] = "look"]
    /\ ans' = [ans EXCEPT ![p] = "none"]

Answered(p, a) ==
    /\ pc' = [pc EXCEPT ![p] = "asked"]
    /\ ans' = [ans EXCEPT ![p] = a]

Take(p, j) ==
    /\ pc' = [pc EXCEPT ![p] = "ask"]
    /\ job' = [job EXCEPT ![p] = j]

----------------------------------------------------------------------------
(* What starts a process. A settled row answers by itself.                  *)

Send(h, t) ==
    /\ pc[h] = "idle"
    /\ sends < MaxSends
    /\ row = "open"
    /\ Take(h, t)
    /\ sends' = sends + 1
    /\ UNCHANGED << lease, records, aud, intent, ans, told, faults >>

DrainTake(t) ==
    /\ pc["drain"] = "idle"
    /\ intent[t] = "pending"
    /\ row = "open"
    /\ Take("drain", t)
    /\ UNCHANGED << lease, records, aud, intent, ans, told, sends, faults >>

DrainDone(t) ==
    /\ intent[t] = "pending"
    /\ row # "open"
    /\ intent' = [intent EXCEPT ![t] = "done"]
    /\ UNCHANGED << lease, records, aud, procs, told, sends, faults >>

ReaperTake ==
    /\ pc["reaper"] = "idle"
    /\ row = "open"
    /\ Take("reaper", "look")
    /\ UNCHANGED << lease, records, aud, intent, ans, told, sends, faults >>

----------------------------------------------------------------------------
(* Asking the lease.                                                        *)

\* The owner decides a terminal, the first it hears.
Decide(p) ==
    /\ pc[p] = "ask"
    /\ job[p] \in Terminals
    /\ up
    /\ decided = "none"
    /\ decided' = job[p]
    /\ carried' = TRUE
    /\ Answered(p, job[p])
    /\ UNCHANGED << up, rows, records, aud, intent, job, told, sends, faults >>

\* Whoever asks, the lease says what it decided.
Decided(p) ==
    /\ pc[p] = "ask"
    /\ decided # "none"
    /\ Answered(p, decided)
    /\ UNCHANGED << lease, records, aud, intent, job, told, sends, faults >>

\* With the owner gone, a terminal goes to the drain log, which does not know
\* what the lease decided.
Record(p) ==
    /\ pc[p] = "ask"
    /\ job[p] \in Terminals
    /\ ~up
    /\ rows' = IF Len(rows) < 2 /\ << job[p] >> # rows THEN Append(rows, job[p]) ELSE rows
    /\ Answered(p, "recorded")
    /\ UNCHANGED << decided, carried, up, records, aud, intent, job, told, sends, faults >>

\* The reaper learns that the lease has not decided.
Look ==
    /\ pc["reaper"] = "ask"
    /\ decided = "none"
    /\ Answered("reaper", "none")
    /\ UNCHANGED << lease, records, aud, intent, job, told, sends, faults >>

\* No answer: the call never arrived.
Fail(p) ==
    /\ pc[p] = "ask"
    /\ faults < MaxFaults
    /\ Answered(p, "none")
    /\ faults' = faults + 1
    /\ UNCHANGED << lease, records, aud, intent, job, told, sends >>

\* No answer: it arrived, and the answer was lost.
Lose(p) ==
    /\ pc[p] = "asked"
    /\ faults < MaxFaults
    /\ ans' = [ans EXCEPT ![p] = "none"]
    /\ faults' = faults + 1
    /\ UNCHANGED << lease, records, aud, intent, pc, job, told, sends >>

Crash(p) ==
    /\ pc[p] # "idle"
    /\ faults < MaxFaults
    /\ Idle(p)
    /\ faults' = faults + 1
    /\ UNCHANGED << lease, records, aud, intent, told, sends >>

----------------------------------------------------------------------------
(* Acting on the answer: section 4.2's table.                               *)

\* The settle won: the auditor will write it.
Won(h) ==
    /\ pc[h] = "asked"
    /\ job[h] = "settle"
    /\ ans[h] = "settle"
    /\ told' = told \cup {"finished"}
    /\ Idle(h)
    /\ UNCHANGED << lease, records, aud, intent, sends, faults >>

\* The lease decided otherwise: Python writes that.
Otherwise(h) ==
    /\ pc[h] = "asked"
    /\ ans[h] \in Ended
    /\ Write(ans[h])
    /\ Idle(h)
    /\ UNCHANGED << lease, aud, intent, told, sends, faults >>

\* Anything else: Python keeps an intent for the drain.
Keep(h) ==
    /\ pc[h] = "asked"
    /\ ans[h] \notin Ended
    /\ << job[h], ans[h] >> # << "settle", "settle" >>
    /\ intent' = [intent EXCEPT ![job[h]] = IF @ = "none" THEN "pending" ELSE @]
    /\ told' = told \cup {"kept"}
    /\ Idle(h)
    /\ UNCHANGED << lease, records, aud, sends, faults >>

DrainWon ==
    /\ pc["drain"] = "asked"
    /\ job["drain"] = "settle"
    /\ ans["drain"] = "settle"
    /\ intent' = [intent EXCEPT !["settle"] = "done"]
    /\ Idle("drain")
    /\ UNCHANGED << lease, records, aud, told, sends, faults >>

DrainOtherwise ==
    /\ pc["drain"] = "asked"
    /\ ans["drain"] \in Ended
    /\ Write(ans["drain"])
    /\ intent' = [intent EXCEPT ![job["drain"]] = "done"]
    /\ Idle("drain")
    /\ UNCHANGED << lease, aud, told, sends, faults >>

\* Not decided, or a refund that lost to a settle: the intent stays.
DrainLeave ==
    /\ pc["drain"] = "asked"
    /\ ans["drain"] \notin Ended
    /\ Idle("drain")
    /\ UNCHANGED << lease, records, aud, intent, told, sends, faults >>

ReaperOtherwise ==
    /\ pc["reaper"] = "asked"
    /\ ans["reaper"] \in Ended
    /\ Write(ans["reaper"])
    /\ Idle("reaper")
    /\ UNCHANGED << lease, aud, intent, told, sends, faults >>

\* Not decided, or a settle the auditor will write: the reaper looks later.
ReaperLeave ==
    /\ pc["reaper"] = "asked"
    /\ ans["reaper"] \notin Ended
    /\ Idle("reaper")
    /\ UNCHANGED << lease, records, aud, intent, told, sends, faults >>

----------------------------------------------------------------------------
(* The lease by itself.                                                     *)

OwnerEnds(d) ==
    /\ up
    /\ decided = "none"
    /\ decided' = d
    /\ UNCHANGED << carried, up, rows, records, aud, intent, procs, told, sends, faults >>

OwnerGone ==
    /\ up
    /\ up' = FALSE
    /\ UNCHANGED << decided, carried, rows, records, aud, intent, procs, told, sends, faults >>

\* The drain log's first row decides.
TakeRow ==
    /\ ~up
    /\ decided = "none"
    /\ rows # << >>
    /\ decided' = Head(rows)
    /\ carried' = TRUE
    /\ UNCHANGED << up, rows, records, aud, intent, procs, told, sends, faults >>

Close(d) ==
    /\ ~up
    /\ decided = "none"
    /\ rows = << >>
    /\ decided' = d
    /\ UNCHANGED << carried, up, rows, records, aud, intent, procs, told, sends, faults >>

----------------------------------------------------------------------------
(* The auditor. A redelivered record, or another member's crash, writes     *)
(* again.                                                                   *)

AuditorWrite ==
    /\ aud # "done"
    /\ decided = "settle"
    /\ carried
    /\ row' = IF row = "open" THEN "settle" ELSE row
    /\ usage' = IF row = "open" THEN usage + 1 ELSE usage
    /\ aud' = "wrote"
    /\ UNCHANGED << lease, intent, procs, told, sends, faults >>

AuditorDone ==
    /\ aud = "wrote"
    /\ aud' = "done"
    /\ UNCHANGED << lease, records, intent, procs, told, sends, faults >>

AuditorCrash ==
    /\ aud = "wrote"
    /\ faults < MaxFaults
    /\ aud' = "idle"
    /\ faults' = faults + 1
    /\ UNCHANGED << lease, records, intent, procs, told, sends >>

----------------------------------------------------------------------------

Init ==
    /\ decided = "none"
    /\ carried = FALSE
    /\ up = TRUE
    /\ rows = << >>
    /\ row = "open"
    /\ usage = 0
    /\ aud = "idle"
    /\ intent = [t \in Terminals |-> "none"]
    /\ pc = [p \in Procs |-> "idle"]
    /\ job = [p \in Procs |-> "look"]
    /\ ans = [p \in Procs |-> "none"]
    /\ told = {}
    /\ sends = 0
    /\ faults = 0

Asks(p) == Decide(p) \/ Decided(p) \/ Record(p)
Acts(h) == Won(h) \/ Otherwise(h) \/ Keep(h)
DrainActs == DrainWon \/ DrainOtherwise \/ DrainLeave
ReaperActs == ReaperOtherwise \/ ReaperLeave
LeaseEnds == TakeRow \/ \E d \in Ended : OwnerEnds(d) \/ Close(d)

Next ==
    \/ \E h \in Handlers : Acts(h) \/ \E t \in Terminals : Send(h, t)
    \/ \E t \in Terminals : DrainTake(t) \/ DrainDone(t)
    \/ \E p \in Procs : Asks(p) \/ Fail(p) \/ Lose(p) \/ Crash(p)
    \/ DrainActs
    \/ ReaperTake
    \/ Look
    \/ ReaperActs
    \/ LeaseEnds
    \/ OwnerGone
    \/ AuditorWrite
    \/ AuditorDone
    \/ AuditorCrash

\* The gateway may stop sending and no fault has to happen. Everything else
\* that can keep happening does.
Fairness ==
    /\ \A p \in Procs : WF_vars(Asks(p))
    /\ \A h \in Handlers : WF_vars(Acts(h))
    /\ \A t \in Terminals : WF_vars(DrainTake(t)) /\ WF_vars(DrainDone(t))
    /\ WF_vars(DrainActs)
    /\ WF_vars(ReaperTake)
    /\ WF_vars(Look)
    /\ WF_vars(ReaperActs)
    /\ WF_vars(LeaseEnds)
    /\ WF_vars(AuditorWrite)
    /\ WF_vars(AuditorDone)

Spec == Init /\ [][Next]_vars /\ Fairness

----------------------------------------------------------------------------

TypeOK ==
    /\ decided \in Decisions \cup {"none"}
    /\ carried \in BOOLEAN
    /\ up \in BOOLEAN
    /\ rows \in {<< >>, << "settle" >>, << "refund" >>, << "settle", "refund" >>, << "refund", "settle" >>}
    /\ row \in Decisions \cup {"open"}
    /\ usage \in 0..2
    /\ aud \in {"idle", "wrote", "done"}
    /\ intent \in [Terminals -> {"none", "pending", "done"}]
    /\ pc \in [Procs -> {"idle", "ask", "asked"}]
    /\ job \in [Procs -> Terminals \cup {"look"}]
    /\ ans \in [Procs -> Decisions \cup {"none", "recorded"}]
    /\ told \in SUBSET {"finished", "kept"}
    /\ sends \in 0..MaxSends
    /\ faults \in 0..MaxFaults

RecordsTheDecision == row # "open" => row = decided

CountedOnce == usage = IF row \in {"settle", "reap"} THEN 1 ELSE 0

ToldTheTruth == "finished" \in told => decided = "settle"

KeptIsKept ==
    "kept" \in told =>
        \/ decided # "none"
        \/ rows # << >>
        \/ \E t \in Terminals : intent[t] = "pending"

DoneIsWritten == aud = "done" => row = "settle"

Recorded == <>(row # "open")

IntentsEnd == \A t \in Terminals : intent[t] = "pending" ~> intent[t] = "done"

=============================================================================
