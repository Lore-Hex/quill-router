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
(* counted on its key, exactly once, whoever crashes, and what is recorded  *)
(* for a settle is the copy that won.                                       *)
(*                                                                          *)
(* ACTORS                                                                   *)
(*                                                                          *)
(*   The lease. It decides the request once: settled, refunded (or          *)
(*   released), or reaped at the last heartbeat's charge. For a settle it   *)
(*   remembers the copy that won. Its owner decides the first terminal it   *)
(*   hears, or ends the request itself. With the owner gone, terminals go   *)
(*   to the drain log, one row per terminal and copy, whose first row       *)
(*   decides; if there is none, the lease closes and decides. Until it is   *)
(*   closed a terminal is recorded there, even once the lease has decided:  *)
(*   only the reaper is told the decision. Once it is closed the drain log  *)
(*   takes no more rows, and a terminal is told the decision.               *)
(*                                                                          *)
(*   Handlers: Python's routes. The gateway sends a settle or a refund,     *)
(*   again and again, and each is handled by one of them. A handler reads   *)
(*   the row, asks the lease, and then follows the table in section 4.2.    *)
(*                                                                          *)
(*   The drain. It asks the lease again for each intent a handler left,     *)
(*   with the copy the intent was first written with. After calls that      *)
(*   keep failing it gives up: the intent is dead, as today.                *)
(*                                                                          *)
(*   A person. The dead-intent alert pages them, and they put a dead        *)
(*   intent back for the drain.                                             *)
(*                                                                          *)
(*   The reaper. It asks the lease what became of a request whose row is    *)
(*   still open and that has no pending or dead intent, which the drain or  *)
(*   a person owns as today, and sends it nothing.                          *)
(*                                                                          *)
(*   The auditor. It writes the records of a settle that won, the copy the  *)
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
(*   - A settle's bytes. Two copies stand for the records of two retries    *)
(*     that differ: a settle carries one, a refund none.                    *)
(*   - Other requests. A batch's rows are written one transaction's worth   *)
(*     at a time, and one request's cannot affect another's.                *)
(*   - Which requests are marked. This one is, and a mark never changes.    *)
(*   - A release is a refund here: neither is charged.                      *)
(*   - Time. The reaper may look at any moment, not only once the row has   *)
(*     expired.                                                             *)
(*   - A write's claims. The authorization's, the reservation's and the     *)
(*     key's usage are one transaction here, as they are in the code; a     *)
(*     write that claimed one row and not the other is not modeled.         *)
(*   - A lagging answer. The lease's answer to a look is "none" only before *)
(*     it decides; an answer of pending after it has decided, before the    *)
(*     auditor's batch commits, is a failed call here, which costs a fault. *)
(*   - A front door that cannot reach a live owner. It records a terminal   *)
(*     in the drain log as it would with the owner gone; that costs a       *)
(*     fault.                                                               *)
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
(*   A4. No drain from before section 4.2 runs beside handlers that ask the *)
(*       lease first. Today's drain leaves a settle undecided when the      *)
(*       lease says a refund won, since the refund's handler wrote its own  *)
(*       intent before it asked. With handlers that ask first, a refund the *)
(*       owner decided may have no intent: its handler crashed after the    *)
(*       answer, or the owner released the request itself. That drain would *)
(*       leave the settle's intent pending forever, keeping the reaper off. *)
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
(*   RecordsTheWinner. A settle the rows record is the copy that won at the *)
(*   lease, not a retry's that lost.                                        *)
(*                                                                          *)
(*   CountedOnce. The key's usage has a charged request once and any other  *)
(*   request never.                                                         *)
(*                                                                          *)
(*   ToldTheTruth. A gateway told that a terminal is finished was told so   *)
(*   of a settle, and that settle won at the lease.                         *)
(*                                                                          *)
(*   KeptIsKept. A gateway told that a terminal is kept can forget it: the  *)
(*   lease has decided, or that terminal's intent, pending or dead, is      *)
(*   there to make it.                                                      *)
(*                                                                          *)
(*   DoneIsWritten. The auditor's work is done only once the records are    *)
(*   there.                                                                 *)
(*                                                                          *)
(*   IntentDoneIsWritten. An intent is done only once the rows are written, *)
(*   or for a settle that won, which the auditor writes.                    *)
(*                                                                          *)
(*   OnlySent. Nothing decides, keeps an intent of, or records in the drain *)
(*   log a terminal the gateway never sent.                                 *)
(*                                                                          *)
(*   Recorded and IntentsEnd. The request's outcome is recorded at last,    *)
(*   and every intent that is pending or dead ends done.                    *)
(*                                                                          *)
(*   AuditorFinishes and DoneStaysDone. The auditor marks a won settle's    *)
(*   work done at last, which lets its lease retire, and never undoes the   *)
(*   mark.                                                                  *)
(*                                                                          *)
(* Two fences keep a won settle from being counted twice: Python does not   *)
(* write a settle the lease says won, and a write claims only open rows.    *)
(* The second is enough for the count: a handler that also writes a won     *)
(* settle, with the winner's copy, breaks nothing (the survivor             *)
(* python-writes-it-too). The first keeps a retry that lost out of the      *)
(* rows: a handler that writes its own copy breaks RecordsTheWinner (the    *)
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
Procs == Handlers \cup {"drain", "reaper"}

\* Two copies of a settle's record: a retry may carry other bytes.
Copies == {"c1", "c2"}

\* What a terminal carries: a settle one of the copies, a refund none.
Carries(t) == IF t = "settle" THEN Copies ELSE {"none"}

\* A drain-log row: a terminal and what it carries.
Rows == UNION {{<< t, c >> : c \in Carries(t)} : t \in Terminals}

\* The intents that keep the reaper off: the code's GUARD_STATUSES.
Guarding == {"pending", "dead"}

VARIABLES
    decided,    \* what the lease decided, or "none"
    carried,    \* the settle that won carried the rows to write (A2)
    wincopy,    \* the copy of the settle that won, or "none"
    up,         \* the lease's owner can be reached
    closed,     \* the lease is closed: its drain log takes no more rows
    rows,       \* the lease's drain log: a terminal and its copy per row
    row,        \* what the request's rows record, or "open"
    rowcopy,    \* the copy of a settle the rows record, or "none"
    usage,      \* times the request was counted on its key
    aud,        \* the auditor's work on it: "idle", "wrote" or "done"
    intent,     \* per terminal: Python's intent, "none", "pending", "dead" or "done"
    icopy,      \* per terminal: the copy its intent was first written with
    pc,         \* per process: "idle", "ask" or "asked"
    job,        \* per process: the terminal it asks for, or "look"
    copy,       \* per process: the copy it asks with, or "none"
    ans,        \* per process: what the lease answered
    told,       \* the terminals the gateway was told are finished
    kept,       \* the terminals the gateway was told are kept
    sent,       \* the terminals the gateway has sent
    sends,      \* terminals sent
    faults      \* faults so far

vars == << decided, carried, wincopy, up, closed, rows, row, rowcopy, usage, aud, intent, icopy, pc, job, copy, ans, told, kept, sent, sends, faults >>

lease == << decided, carried, wincopy, up, closed, rows >>
records == << row, rowcopy, usage >>
intents == << intent, icopy >>
procs == << pc, job, copy, ans >>
gateway == << told, kept, sent >>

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

----------------------------------------------------------------------------
(* What starts a process. A settled row answers by itself.                  *)

\* A settle is sent with one of the copies.
Send(h, t, c) ==
    /\ pc[h] = "idle"
    /\ sends < MaxSends
    /\ row = "open"
    /\ Take(h, t, c)
    /\ sent' = sent \cup {t}
    /\ sends' = sends + 1
    /\ UNCHANGED << lease, records, aud, intents, ans, told, kept, faults >>

\* A terminal whose rows are written is answered from them, without the
\* lease: a settle is finished if a settle was recorded, and anything else is
\* told what was recorded, which the gateway takes as final.
Settled(h, t) ==
    /\ pc[h] = "idle"
    /\ sends < MaxSends
    /\ row # "open"
    /\ told' = IF t = "settle" /\ row = "settle" THEN told \cup {t} ELSE told
    /\ sent' = sent \cup {t}
    /\ sends' = sends + 1
    /\ UNCHANGED << lease, records, aud, intents, procs, kept, faults >>

\* The drain asks with the copy its intent was first written with.
DrainTake(t) ==
    /\ pc["drain"] = "idle"
    /\ intent[t] = "pending"
    /\ row = "open"
    /\ Take("drain", t, icopy[t])
    /\ UNCHANGED << lease, records, aud, intents, ans, gateway, sends, faults >>

DrainDone(t) ==
    /\ intent[t] = "pending"
    /\ row # "open"
    /\ intent' = [intent EXCEPT ![t] = "done"]
    /\ UNCHANGED << lease, records, aud, icopy, procs, gateway, sends, faults >>

\* A pending or dead intent keeps the reaper off the row: the drain, or a
\* person, owns it.
ReaperTake ==
    /\ pc["reaper"] = "idle"
    /\ row = "open"
    /\ \A t \in Terminals : intent[t] \notin Guarding
    /\ Take("reaper", "look", "none")
    /\ UNCHANGED << lease, records, aud, intents, ans, gateway, sends, faults >>

----------------------------------------------------------------------------
(* Asking the lease.                                                        *)

\* The owner decides a terminal, the first it hears, and remembers its copy.
Decide(p) ==
    /\ pc[p] = "ask"
    /\ job[p] \in Terminals
    /\ up
    /\ decided = "none"
    /\ decided' = job[p]
    /\ carried' = TRUE
    /\ wincopy' = copy[p]
    /\ Answered(p, job[p])
    /\ UNCHANGED << up, closed, rows, records, aud, intents, job, copy, gateway, sends, faults >>

\* The owner says what the lease decided, to whoever asks. With the owner
\* gone, only the reaper's look is told until the lease is closed: a terminal
\* is recorded in the drain log.
Decided(p) ==
    /\ pc[p] = "ask"
    /\ decided # "none"
    /\ job[p] = "look" \/ up \/ closed
    /\ Answered(p, decided)
    /\ UNCHANGED << lease, records, aud, intents, job, copy, gateway, sends, faults >>

\* With the owner gone, a terminal goes to the drain log, which does not know
\* what the lease decided, until the lease closes. A front door that cannot
\* reach a live owner does the same, at the cost of a fault. A row is kept
\* once per terminal and copy.
Record(p) ==
    /\ pc[p] = "ask"
    /\ job[p] \in Terminals
    /\ ~closed
    /\ ~up \/ faults < MaxFaults
    /\ rows' = IF Len(rows) < 2 /\ << << job[p], copy[p] >> >> # rows THEN Append(rows, << job[p], copy[p] >>) ELSE rows
    /\ Answered(p, "recorded")
    /\ faults' = IF up THEN faults + 1 ELSE faults
    /\ UNCHANGED << decided, carried, wincopy, up, closed, records, aud, intents, job, copy, gateway, sends >>

\* The reaper learns that the lease has not decided.
Look ==
    /\ pc["reaper"] = "ask"
    /\ decided = "none"
    /\ Answered("reaper", "none")
    /\ UNCHANGED << lease, records, aud, intents, job, copy, gateway, sends, faults >>

\* No answer: the call never arrived.
Fail(p) ==
    /\ pc[p] = "ask"
    /\ faults < MaxFaults
    /\ Answered(p, "none")
    /\ faults' = faults + 1
    /\ UNCHANGED << lease, records, aud, intents, job, copy, gateway, sends >>

\* No answer: it arrived, and the answer was lost.
Lose(p) ==
    /\ pc[p] = "asked"
    /\ faults < MaxFaults
    /\ ans' = [ans EXCEPT ![p] = "none"]
    /\ faults' = faults + 1
    /\ UNCHANGED << lease, records, aud, intents, pc, job, copy, gateway, sends >>

Crash(p) ==
    /\ pc[p] # "idle"
    /\ faults < MaxFaults
    /\ Idle(p)
    /\ faults' = faults + 1
    /\ UNCHANGED << lease, records, aud, intents, gateway, sends >>

----------------------------------------------------------------------------
(* Acting on the answer: section 4.2's table.                               *)

\* The settle won: the auditor will write it.
Won(h) ==
    /\ pc[h] = "asked"
    /\ job[h] = "settle"
    /\ ans[h] = "settle"
    /\ told' = told \cup {job[h]}
    /\ Idle(h)
    /\ UNCHANGED << lease, records, aud, intents, kept, sent, sends, faults >>

\* The lease decided otherwise: Python writes that.
Otherwise(h) ==
    /\ pc[h] = "asked"
    /\ ans[h] \in Ended
    /\ Write(ans[h], "none")
    /\ Idle(h)
    /\ UNCHANGED << lease, aud, intents, gateway, sends, faults >>

\* Anything else: Python keeps an intent for the drain. An intent already
\* there, pending, dead or done, is left as it is, with its copy.
Keep(h) ==
    /\ pc[h] = "asked"
    /\ ans[h] \notin Ended
    /\ << job[h], ans[h] >> # << "settle", "settle" >>
    /\ intent' = [intent EXCEPT ![job[h]] = IF @ = "none" THEN "pending" ELSE @]
    /\ icopy' = [icopy EXCEPT ![job[h]] = IF intent[job[h]] = "none" THEN copy[h] ELSE @]
    /\ kept' = kept \cup {job[h]}
    /\ Idle(h)
    /\ UNCHANGED << lease, records, aud, told, sent, sends, faults >>

DrainWon ==
    /\ pc["drain"] = "asked"
    /\ job["drain"] = "settle"
    /\ ans["drain"] = "settle"
    /\ intent' = [intent EXCEPT ![job["drain"]] = "done"]
    /\ Idle("drain")
    /\ UNCHANGED << lease, records, aud, icopy, gateway, sends, faults >>

DrainOtherwise ==
    /\ pc["drain"] = "asked"
    /\ ans["drain"] \in Ended
    /\ Write(ans["drain"], "none")
    /\ intent' = [intent EXCEPT ![job["drain"]] = "done"]
    /\ Idle("drain")
    /\ UNCHANGED << lease, aud, icopy, gateway, sends, faults >>

\* Not decided, or a refund that lost to a settle: the intent stays.
DrainLeave ==
    /\ pc["drain"] = "asked"
    /\ ans["drain"] \notin Ended
    /\ << job["drain"], ans["drain"] >> # << "settle", "settle" >>
    /\ Idle("drain")
    /\ UNCHANGED << lease, records, aud, intents, gateway, sends, faults >>

\* The drain's call fails once too often, and it gives up: the intent is
\* dead, and still keeps the reaper off.
GiveUp ==
    /\ pc["drain"] = "ask"
    /\ intent[job["drain"]] = "pending"
    /\ faults < MaxFaults
    /\ intent' = [intent EXCEPT ![job["drain"]] = "dead"]
    /\ faults' = faults + 1
    /\ Idle("drain")
    /\ UNCHANGED << lease, records, aud, icopy, gateway, sends >>

\* A person puts a dead intent back for the drain (A5).
Requeue(t) ==
    /\ intent[t] = "dead"
    /\ intent' = [intent EXCEPT ![t] = "pending"]
    /\ UNCHANGED << lease, records, aud, icopy, procs, gateway, sends, faults >>

ReaperOtherwise ==
    /\ pc["reaper"] = "asked"
    /\ ans["reaper"] \in Ended
    /\ Write(ans["reaper"], "none")
    /\ Idle("reaper")
    /\ UNCHANGED << lease, aud, intents, gateway, sends, faults >>

\* Not decided, or a settle the auditor will write: the reaper looks later.
ReaperLeave ==
    /\ pc["reaper"] = "asked"
    /\ ans["reaper"] \notin Ended
    /\ Idle("reaper")
    /\ UNCHANGED << lease, records, aud, intents, gateway, sends, faults >>

----------------------------------------------------------------------------
(* The lease by itself.                                                     *)

OwnerEnds(d) ==
    /\ up
    /\ decided = "none"
    /\ decided' = d
    /\ UNCHANGED << carried, wincopy, up, closed, rows, records, aud, intents, procs, gateway, sends, faults >>

OwnerGone ==
    /\ up
    /\ up' = FALSE
    /\ UNCHANGED << decided, carried, wincopy, closed, rows, records, aud, intents, procs, gateway, sends, faults >>

\* The drain log's first row decides, with its copy.
TakeRow ==
    /\ ~up
    /\ decided = "none"
    /\ rows # << >>
    /\ decided' = Head(rows)[1]
    /\ carried' = TRUE
    /\ wincopy' = Head(rows)[2]
    /\ UNCHANGED << up, closed, rows, records, aud, intents, procs, gateway, sends, faults >>

\* With nothing in the drain log, the lease closes and decides.
Close(d) ==
    /\ ~up
    /\ decided = "none"
    /\ rows = << >>
    /\ decided' = d
    /\ closed' = TRUE
    /\ UNCHANGED << carried, wincopy, up, rows, records, aud, intents, procs, gateway, sends, faults >>

\* A lease that has decided closes once its owner is gone.
LeaseClose ==
    /\ ~up
    /\ decided # "none"
    /\ ~closed
    /\ closed' = TRUE
    /\ UNCHANGED << decided, carried, wincopy, up, rows, records, aud, intents, procs, gateway, sends, faults >>

----------------------------------------------------------------------------
(* The auditor. A redelivered record, or another member's crash, writes     *)
(* again. It writes the copy the lease remembers.                           *)

AuditorWrite ==
    /\ aud # "done"
    /\ decided = "settle"
    /\ carried
    /\ row' = IF row = "open" THEN "settle" ELSE row
    /\ rowcopy' = IF row = "open" THEN wincopy ELSE rowcopy
    /\ usage' = IF row = "open" THEN usage + 1 ELSE usage
    /\ aud' = "wrote"
    /\ UNCHANGED << lease, intents, procs, gateway, sends, faults >>

AuditorDone ==
    /\ aud = "wrote"
    /\ aud' = "done"
    /\ UNCHANGED << lease, records, intents, procs, gateway, sends, faults >>

AuditorCrash ==
    /\ aud = "wrote"
    /\ faults < MaxFaults
    /\ aud' = "idle"
    /\ faults' = faults + 1
    /\ UNCHANGED << lease, records, intents, procs, gateway, sends >>

----------------------------------------------------------------------------

Init ==
    /\ decided = "none"
    /\ carried = FALSE
    /\ wincopy = "none"
    /\ up = TRUE
    /\ closed = FALSE
    /\ rows = << >>
    /\ row = "open"
    /\ rowcopy = "none"
    /\ usage = 0
    /\ aud = "idle"
    /\ intent = [t \in Terminals |-> "none"]
    /\ icopy = [t \in Terminals |-> "none"]
    /\ pc = [p \in Procs |-> "idle"]
    /\ job = [p \in Procs |-> "look"]
    /\ copy = [p \in Procs |-> "none"]
    /\ ans = [p \in Procs |-> "none"]
    /\ told = {}
    /\ kept = {}
    /\ sent = {}
    /\ sends = 0
    /\ faults = 0

Asks(p) == Decide(p) \/ Decided(p) \/ Record(p)
Acts(h) == Won(h) \/ Otherwise(h) \/ Keep(h)
DrainActs == DrainWon \/ DrainOtherwise \/ DrainLeave
ReaperActs == ReaperOtherwise \/ ReaperLeave
LeaseEnds == TakeRow \/ \E d \in Ended : OwnerEnds(d) \/ Close(d)

Next ==
    \/ \E h \in Handlers : Acts(h) \/ \E t \in Terminals : Settled(h, t) \/ \E c \in Carries(t) : Send(h, t, c)
    \/ \E t \in Terminals : DrainTake(t) \/ DrainDone(t) \/ Requeue(t)
    \/ \E p \in Procs : Asks(p) \/ Fail(p) \/ Lose(p) \/ Crash(p)
    \/ DrainActs
    \/ GiveUp
    \/ ReaperTake
    \/ Look
    \/ ReaperActs
    \/ LeaseEnds
    \/ LeaseClose
    \/ OwnerGone
    \/ AuditorWrite
    \/ AuditorDone
    \/ AuditorCrash

\* The gateway may stop sending and no fault has to happen. Everything else
\* that can keep happening does. Three of these stand for things outside this
\* model: the lease ends and closes, so no unrecovered gap in its log stops
\* it (AuditorCommit); the auditor writes a won settle, so the record topic's
\* consumer stages its full record in time; and a person resolves a dead
\* intent (A5).
Fairness ==
    /\ \A p \in Procs : WF_vars(Asks(p))
    /\ \A h \in Handlers : WF_vars(Acts(h))
    /\ \A t \in Terminals : WF_vars(DrainTake(t)) /\ WF_vars(DrainDone(t))
    /\ \A t \in Terminals : WF_vars(Requeue(t))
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
    /\ rows \in UNION {[1..n -> Rows] : n \in 0..2}
    /\ Len(rows) = 2 => rows[1] # rows[2]
    /\ row \in Decisions \cup {"open"}
    /\ rowcopy \in Copies \cup {"none"}
    /\ usage \in 0..2
    /\ aud \in {"idle", "wrote", "done"}
    /\ intent \in [Terminals -> {"none", "pending", "dead", "done"}]
    /\ icopy \in [Terminals -> Copies \cup {"none"}]
    /\ pc \in [Procs -> {"idle", "ask", "asked"}]
    /\ job \in [Procs -> Terminals \cup {"look"}]
    /\ copy \in [Procs -> Copies \cup {"none"}]
    /\ ans \in [Procs -> Decisions \cup {"none", "recorded"}]
    /\ told \in SUBSET Terminals
    /\ kept \in SUBSET Terminals
    /\ sent \in SUBSET Terminals
    /\ sends \in 0..MaxSends
    /\ faults \in 0..MaxFaults

RecordsTheDecision == row # "open" => row = decided

RecordsTheWinner == row = "settle" => rowcopy = wincopy

CountedOnce == usage = IF row \in {"settle", "reap"} THEN 1 ELSE 0

ToldTheTruth == \A t \in told : t = "settle" /\ decided = "settle"

KeptIsKept == \A t \in kept : decided # "none" \/ intent[t] \in Guarding

DoneIsWritten == aud = "done" => row = "settle"

IntentDoneIsWritten ==
    \A t \in Terminals :
        intent[t] = "done" => row # "open" \/ (t = "settle" /\ decided = "settle")

OnlySent ==
    /\ decided = "settle" => "settle" \in sent
    /\ \A t \in Terminals : intent[t] # "none" => t \in sent
    /\ \A i \in 1..Len(rows) : rows[i][1] \in sent

Recorded == <>(row # "open")

IntentsEnd == \A t \in Terminals : intent[t] \in Guarding ~> intent[t] = "done"

AuditorFinishes == decided = "settle" ~> aud = "done"

DoneStaysDone == [][aud = "done" => aud' = "done"]_vars

=============================================================================
