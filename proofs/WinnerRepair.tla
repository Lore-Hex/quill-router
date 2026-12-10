---------------------------- MODULE WinnerRepair ----------------------------
(***************************************************************************)
(* The auditor's half of one leased request, from                           *)
(* docs/design/fast-admission-terminals.md sections 4.1 and 4.3: the pack   *)
(* the auditor writes on two nodes, the stager that stages the winner's     *)
(* record, the quarantine table and the repair worker, and the sweep that   *)
(* retires the lease, with step 4's backfill; and retention, which deletes  *)
(* the written rows 30 days later, and the person a winner whose rows are   *)
(* gone is quarantined for.                                                 *)
(*                                                                          *)
(* This is written before the code. Nothing implements it yet.              *)
(*                                                                          *)
(* The rule being checked: a settle that won is written at last, with the   *)
(* body the lease remembers, and counted on its key once; the pack is done  *)
(* only once the winner is written or quarantined, and only a winner is     *)
(* quarantined; and the lease is retired only once no open row names it, so *)
(* a writer that must ask it what it decided still can.                     *)
(*                                                                          *)
(* Two other specs cover the rest of the request. RecordHandover checks     *)
(* that every writer records the lease's decision once, with the auditor a  *)
(* writer that writes a won settle at last, which this spec checks.         *)
(* SettleAnswers checks what the gateway is told.                           *)
(*                                                                          *)
(* ACTORS                                                                   *)
(*                                                                          *)
(*   The lease. It decides once: a settle, remembering the body that won,   *)
(*   or anything else (a refund, a release or a reap), which Python, the    *)
(*   drain or the reaper writes. Then it closes.                            *)
(*                                                                          *)
(*   The edge's insert. The edge admits the hold at the lease's owner, then *)
(*   inserts the row naming the lease, a step a paused process may reach    *)
(*   late (section 4.1). Its transaction reads the lease's retirement and   *)
(*   writes the row only if the lease is not retired, so Spanner orders it  *)
(*   with the retiring transaction, which writes that retirement; an insert *)
(*   that finds the lease retired writes nothing, and the edge refunds the  *)
(*   hold and passes the request to Python. A settle follows the insert,    *)
(*   since the gateway is answered only after it. Mutant                    *)
(*   a-late-insert-names-a-retired-lease.                                   *)
(*                                                                          *)
(*   The stager. It stages the winner's record from the record topic,       *)
(*   unless its subscription drops the message first (after 31 days).       *)
(*                                                                          *)
(*   The auditor. It writes the winner, the body the lease remembers, from  *)
(*   the record the stager staged; with none staged, it moves the winner to *)
(*   the quarantine table, and with the rows gone it moves the winner there *)
(*   for a person, whatever its state (section 4.4). A record that does not *)
(*   match its row, or cannot be read, it never writes: it moves the winner *)
(*   there for a person too (section 4.3). Then it marks its pack done.     *)
(*   Every node sweeps every pack not marked done, so two nodes can work    *)
(*   one pack at once: a node's batch is in flight from the moment it takes *)
(*   the pack until its transaction lands, which may be after the other     *)
(*   node marked the pack done, and after retention deleted the rows.       *)
(*                                                                          *)
(*   The repair worker. It writes a quarantined winner once it finds the    *)
(*   winner's record, from the stager or, once the stager's subscription    *)
(*   has dropped it, from the archive, with the auditor's guards, and       *)
(*   clears it from the table in the same transaction. An entry whose rows  *)
(*   are gone, or whose record does not match its row, it leaves for the    *)
(*   person.                                                                *)
(*                                                                          *)
(*   Retention. It deletes the request's rows 30 days after they are        *)
(*   written (B5).                                                          *)
(*                                                                          *)
(*   A person. A winner quarantined with its rows gone pages them (section  *)
(*   4.4), and they clear it: its rows were written before they went, so    *)
(*   there is nothing to write. A winner quarantined with a record that     *)
(*   does not match its row pages them too (section 4.3), and they write it *)
(*   as the lease decided it, with the auditor's guards (B6).               *)
(*                                                                          *)
(*   The reaper. It stands here for every writer of a decision that is not  *)
(*   a settle: it asks the lease about the open row and writes what the     *)
(*   lease says. A retired lease's record is gone, and tells it pending.    *)
(*                                                                          *)
(*   The sweep. It retires a closed lease only when its pack is done and no *)
(*   open row names it, both checked again in the transaction that retires  *)
(*   it (section 4.1). A leased row keeps its lease's id from admission, so *)
(*   the stored column open_lease_id finds the open rows that name a lease. *)
(*                                                                          *)
(*   The backfill (step 4). It writes the lease's id on an open row         *)
(*   admitted before the column existed and, in the same transaction,       *)
(*   clears the retirement of a lease retired but not yet deleted.          *)
(*                                                                          *)
(* A write is one transaction on the request's rows. It claims them only if *)
(* they are open, and counts the key's usage if it did.                     *)
(*                                                                          *)
(* WHAT IS ABSTRACTED                                                       *)
(*                                                                          *)
(*   - How the lease decides, and who writes a decision that is not a       *)
(*     settle: TerminalOrder and RecordHandover. Here a decision is a       *)
(*     settle or "other", and the reaper writes "other".                    *)
(*                                                                          *)
(*   - Amounts. Only a settle is counted on its key here; a reap's charge   *)
(*     is RecordHandover's.                                                 *)
(*                                                                          *)
(*   - The backfill variant. Its row carries no mark, since marks begin at  *)
(*     step 8, and Python owns its winners, so there the lease decides      *)
(*     "other" only. Its row starts without the lease's id. A lease deleted *)
(*     seven days after its retirement, before the backfill named its row,  *)
(*     is listed for a person by the backfill and is not modeled.           *)
(*                                                                          *)
(*   - A record that does not match its row: its lease, authorization,      *)
(*     workspace, key or charge is not that row's, or it cannot be read     *)
(*     (section 4.3). It is one fault, before the winner is written; which  *)
(*     check it fails is not modeled.                                       *)
(*                                                                          *)
(*   - Time. The auditor may quarantine the winner as soon as it reaches    *)
(*     it, not only ten minutes after its pack; a closed lease may retire   *)
(*     at any moment once allowed, before or after the edge's insert;       *)
(*     retention may delete the written rows at any moment.                 *)
(*                                                                          *)
(* ASSUMPTIONS, each with a mutant that widens it (proofs/manifest.toml)    *)
(*                                                                          *)
(*   B1. Every settle of a marked request carries the rows to write         *)
(*   (RecordHandover's A2). Mutant a-settle-without-its-rows.               *)
(*                                                                          *)
(*   B2. The repair worker finds a quarantined winner's record at last: the *)
(*   stager's and the archive's subscriptions keep it 31 days, and two      *)
(*   pages watch them (section 4.3), so it is staged or, once the stager's  *)
(*   subscription has dropped it, in the archive. Mutants                   *)
(*   the-record-is-never-found and the-repair-waits-for-the-stager.         *)
(*                                                                          *)
(*   B3. A decision that is not a settle has a writer that asks the lease   *)
(*   at last: the reaper, as RecordHandover has it. Mutant                  *)
(*   nobody-writes-the-release.                                             *)
(*                                                                          *)
(*   B4. The backfill reaches every open row admitted before the column     *)
(*   (step 4). Mutant the-backfill-never-runs.                              *)
(*                                                                          *)
(*   B5. Retention deletes the request's rows only once they are written:   *)
(*   the table's deletion policy starts 30 days after a settled row's       *)
(*   terminal time (scripts/deploy/migrate_request_retention.sh:81), and    *)
(*   only a writer of the rows starts it. Mutant                            *)
(*   retention-deletes-an-open-row.                                         *)
(*                                                                          *)
(*   B6. A person resolves every winner the repair worker leaves, both of   *)
(*   which page: one quarantined with its rows gone (section 4.4), which    *)
(*   they clear, and one whose record does not match its row (section 4.3), *)
(*   which they write. Mutants nobody-resolves-a-gone-row and               *)
(*   nobody-resolves-a-bad-record.                                          *)
(*                                                                          *)
(*   B7. The lease decides at last: TerminalOrder and LeaseLifecycle, and   *)
(*   for a lease a gap stops, a person. AuditorCommit shows that a draining *)
(*   lease closes unless a gap in its log stops it (DrainingLeaseCloses),   *)
(*   and a lease a gap stops pages (the gap alert,                          *)
(*   docs/runbooks/fastpath-alerts.md), and a person rebuilds it from the   *)
(*   settle log's archive                                                   *)
(*   (docs/design/fast-admission-and-batched-settlement.md section 4.8),    *)
(*   which decides it. Mutant the-lease-never-decides.                      *)
(*                                                                          *)
(* THE CLAIMS                                                               *)
(*                                                                          *)
(*   RecordsTheDecision. What the rows record is what the lease decided.    *)
(*                                                                          *)
(*   RecordsTheWinner. A settle the rows record is the body that won, with  *)
(*   its record's facts: never written from a record that does not match    *)
(*   its row.                                                               *)
(*                                                                          *)
(*   CountedOnce. The key's usage has a written settle once and anything    *)
(*   else never.                                                            *)
(*                                                                          *)
(*   DoneIsWritten. The pack is done only once the winner is written, or in *)
(*   the quarantine table.                                                  *)
(*                                                                          *)
(*   QuarantinedIsWon. Only a settle the lease decided is quarantined,      *)
(*   since the repair worker writes what it finds there as the winner.      *)
(*                                                                          *)
(*   RetiredIsWritten. A retired lease has no open row that names it, a row *)
(*   the edge inserts late included, so no writer that would ask it is told *)
(*   pending.                                                               *)
(*                                                                          *)
(*   RetiredIsDone. A retired lease is closed, and its pack is done if it   *)
(*   decided a settle, so nothing the lease still had to do goes with it.   *)
(*                                                                          *)
(*   GoneWasWritten. A winner quarantined with its rows gone was written    *)
(*   before they went, so the person it pages has nothing to write.         *)
(*                                                                          *)
(*   SkipsWrittenWinner. No node moves to the quarantine table a winner     *)
(*   whose rows are there and already record it (section 4.4).              *)
(*                                                                          *)
(*   DoneStaysDone. The auditor never undoes the mark on its pack.          *)
(*                                                                          *)
(*   Recorded and AuditorFinishes. The request's outcome is recorded at     *)
(*   last, once the edge's insert wrote its row; and a won settle's pack is *)
(*   done at last, which lets its lease retire, and stays done with the     *)
(*   winner out of the quarantine table for good, once every node's batch   *)
(*   has landed: a person clears one quarantined with its rows gone.        *)
(***************************************************************************)

EXTENDS Naturals

CONSTANTS
    MaxFaults,  \* auditor crashes, quarantines and dropped records
    Backfill    \* the row was admitted before it kept its lease's id

\* Two bodies of a settle: its two wires, or a retry with other bytes.
Copies == {"c1", "c2"}

\* The auditor's nodes. Every node sweeps every pack, so two can work one.
Nodes == {"n1", "n2"}

VARIABLES
    decided,    \* what the lease decided: "none", "settle" or "other"
    carried,    \* the terminal that decided carried the rows to write (B1)
    wincopy,    \* the body of the settle that won, or "none"
    closed,     \* the lease is closed
    retired,    \* the closed lease's record is deleted
    named,      \* the row keeps its lease's id, so open_lease_id names the lease
    row,        \* what the request's rows record, "open", or "none" before the edge's insert
    rowcopy,    \* the body of a settle the rows record, or "none"
    usage,      \* times the request was counted on its key
    gone,       \* retention deleted the written rows
    staged,     \* the winner's record is staged
    dropped,    \* the stager's subscription dropped it: never staged, the archive has it
    bad,        \* the winner's record does not match its row, or cannot be read
    node,       \* per auditor node: "idle", "busy" (its transaction in flight) or "wrote"
    done,       \* the pack is marked done
    quar,       \* the winner is in the quarantine table
    faults      \* faults so far

lease == << decided, carried, wincopy, closed, retired, named >>
records == << row, rowcopy, usage, gone >>
audit == << staged, dropped, bad, node, done, quar >>

vars == << lease, records, audit, faults >>

----------------------------------------------------------------------------

\* The lease decides once: a settle with the body that won, or "other".
Decide(d, c) ==
    /\ decided = "none"
    /\ Backfill => d = "other"
    /\ d = "settle" => row # "none"
    /\ decided' = d
    /\ carried' = TRUE
    /\ wincopy' = c
    /\ UNCHANGED << closed, retired, named, records, audit, faults >>

\* A lease that has decided closes.
Close ==
    /\ decided # "none"
    /\ ~closed
    /\ closed' = TRUE
    /\ UNCHANGED << decided, carried, wincopy, retired, named, records, audit, faults >>

\* The stager stages the winner's record, from the record topic, unless its
\* subscription has dropped the message.
Stage ==
    /\ decided = "settle"
    /\ ~staged
    /\ ~dropped
    /\ staged' = TRUE
    /\ UNCHANGED << lease, records, dropped, bad, node, done, quar, faults >>

\* The stager's subscription drops the winner's record, the stager down for
\* its 31 days through both pages, which costs a fault: it is never staged,
\* and the archive, whose subscription keeps it as long, has it (B2).
Drop ==
    /\ decided = "settle"
    /\ ~staged
    /\ ~dropped
    /\ faults < MaxFaults
    /\ dropped' = TRUE
    /\ faults' = faults + 1
    /\ UNCHANGED << lease, records, staged, bad, node, done, quar >>

\* A node takes the pack into a batch. Every node sweeps every pack not
\* marked done, as today, so both nodes can take it, and a node whose batch
\* failed takes it again.
Take(n) ==
    /\ decided = "settle"
    /\ carried
    /\ ~done
    /\ node[n] = "idle"
    /\ node' = [node EXCEPT ![n] = "busy"]
    /\ UNCHANGED << lease, records, staged, dropped, bad, done, quar, faults >>

\* The node's transaction for the winner lands. With its record staged it
\* claims the rows only if they are open and counts the key's usage if it
\* did, writing the staged record's facts (with none staged it would have no
\* facts to write: "none"). With none staged, with the rows gone, or with a
\* record that does not match its row or cannot be read, it moves the winner
\* to the quarantine table, unless the rows are there and already record it:
\* a missing row is quarantined for a person whatever its state, and so is a
\* record that does not match. None staged with the rows there costs a
\* fault, unless the stager's subscription dropped it. It may land after the other node marked the pack
\* done, and after retention deleted the rows.
AuditorWrite(n) ==
    /\ node[n] = "busy"
    /\ \/ /\ staged
          /\ ~gone
          /\ ~bad
          /\ row' = IF row = "open" THEN "settle" ELSE row
          /\ rowcopy' = IF row = "open" THEN (IF staged /\ ~bad THEN wincopy ELSE "none") ELSE rowcopy
          /\ usage' = IF row = "open" THEN usage + 1 ELSE usage
          /\ gone' = gone
          /\ quar' = quar
          /\ faults' = faults
       \/ /\ ~staged \/ gone \/ bad
          /\ dropped \/ gone \/ bad \/ faults < MaxFaults
          /\ quar' = IF row = "settle" /\ ~gone THEN quar ELSE TRUE
          /\ faults' = IF dropped \/ gone \/ bad THEN faults ELSE faults + 1
          /\ UNCHANGED records
    /\ node' = [node EXCEPT ![n] = "wrote"]
    /\ UNCHANGED << lease, staged, dropped, bad, done >>

\* The node marks the pack done, only after its transaction landed.
AuditorDone(n) ==
    /\ node[n] = "wrote"
    /\ done' = TRUE
    /\ node' = [node EXCEPT ![n] = "idle"]
    /\ UNCHANGED << lease, records, staged, dropped, bad, quar, faults >>

\* A node fails, before its transaction lands or before it marks the pack.
\* A pack not marked done is worked again.
AuditorCrash(n) ==
    /\ node[n] # "idle"
    /\ faults < MaxFaults
    /\ node' = [node EXCEPT ![n] = "idle"]
    /\ faults' = faults + 1
    /\ UNCHANGED << lease, records, staged, dropped, bad, done, quar >>

\* The repair worker writes a quarantined winner from its record, with the
\* auditor's guards, and clears it from the table in the same transaction:
\* from the staged record once it arrives or, once the stager's subscription
\* has dropped it, from the archive (B2). An entry whose rows are gone, or
\* whose record does not match its row, it leaves for a person.
Repair ==
    /\ quar
    /\ ~gone
    /\ ~bad
    /\ staged \/ dropped
    /\ row' = IF row = "open" THEN "settle" ELSE row
    /\ rowcopy' = IF row = "open" THEN (IF (staged \/ dropped) /\ ~bad THEN wincopy ELSE "none") ELSE rowcopy
    /\ usage' = IF row = "open" THEN usage + 1 ELSE usage
    /\ quar' = FALSE
    /\ UNCHANGED << lease, gone, staged, dropped, bad, node, done, faults >>

\* The winner's record does not match its row (its lease, authorization,
\* workspace, key or charge is not that row's) or cannot be read: a defect,
\* which costs a fault, before the winner is written.
Spoil ==
    /\ decided = "settle"
    /\ row = "open"
    /\ ~bad
    /\ faults < MaxFaults
    /\ bad' = TRUE
    /\ faults' = faults + 1
    /\ UNCHANGED << lease, records, staged, dropped, node, done, quar >>

\* Retention deletes the written rows, 30 days after they were written (B5).
Expire ==
    /\ row \in {"settle", "other"}
    /\ ~gone
    /\ gone' = TRUE
    /\ UNCHANGED << lease, row, rowcopy, usage, audit, faults >>

\* A person clears a winner quarantined with its rows gone, which pages
\* (B6): the rows were written before they went, so there is nothing to
\* write.
PersonClears ==
    /\ quar
    /\ gone
    /\ quar' = FALSE
    /\ UNCHANGED << lease, records, staged, dropped, bad, node, done, faults >>

\* A person writes a winner quarantined because its record does not match
\* its row, which pages (B6), as the lease decided it, with the auditor's
\* guards, and clears it from the table.
PersonWrites ==
    /\ quar
    /\ bad
    /\ ~gone
    /\ row' = IF row = "open" THEN "settle" ELSE row
    /\ rowcopy' = IF row = "open" THEN wincopy ELSE rowcopy
    /\ usage' = IF row = "open" THEN usage + 1 ELSE usage
    /\ quar' = FALSE
    /\ UNCHANGED << lease, gone, staged, dropped, bad, node, done, faults >>

\* The reaper asks the lease about the open row and writes what it decided,
\* unless that is a settle, which the auditor writes. A retired lease tells
\* it pending, and it writes nothing.
Reap ==
    /\ row = "open"
    /\ decided = "other"
    /\ ~retired
    /\ row' = "other"
    /\ UNCHANGED << lease, rowcopy, usage, gone, audit, faults >>

\* The edge's insert of the row, after the owner admitted its hold, which a
\* paused process may reach at any moment. Its transaction reads the
\* lease's retirement and writes the row only if the lease is not retired
\* (section 4.1); one that finds it retired writes nothing, and the edge
\* refunds the hold and passes the request to Python
\* (fastpath/internal/edge/decide_path.go:650).
Insert ==
    /\ row = "none"
    /\ ~retired
    /\ row' = "open"
    /\ UNCHANGED << lease, rowcopy, usage, gone, audit, faults >>

\* The sweep retires a closed lease only when its pack is done and no open
\* row names it, both checked again in the transaction that retires it. A
\* row that keeps no lease id yet is one the sweep cannot see.
Retire ==
    /\ closed
    /\ ~retired
    /\ decided = "settle" => done
    /\ named => row # "open"
    /\ retired' = TRUE
    /\ UNCHANGED << decided, carried, wincopy, closed, named, records, audit, faults >>

\* Step 4's final backfill pass writes the lease's id on an open row admitted
\* before the column, and in the same transaction clears the retirement of
\* a lease retired but not yet deleted.
BackfillRow ==
    /\ ~named
    /\ row = "open"
    /\ named' = TRUE
    /\ retired' = FALSE
    /\ UNCHANGED << decided, carried, wincopy, closed, records, audit, faults >>

----------------------------------------------------------------------------

Init ==
    /\ decided = "none"
    /\ carried = FALSE
    /\ wincopy = "none"
    /\ closed = FALSE
    /\ retired = FALSE
    /\ named = ~Backfill
    /\ row = IF Backfill THEN "open" ELSE "none"
    /\ rowcopy = "none"
    /\ usage = 0
    /\ gone = FALSE
    /\ staged = FALSE
    /\ dropped = FALSE
    /\ bad = FALSE
    /\ node = [n \in Nodes |-> "idle"]
    /\ done = FALSE
    /\ quar = FALSE
    /\ faults = 0

Decides == (\E c \in Copies : Decide("settle", c)) \/ Decide("other", "none")

Next ==
    \/ Decides
    \/ Insert
    \/ Close
    \/ Stage
    \/ Drop
    \/ \E n \in Nodes : Take(n) \/ AuditorWrite(n) \/ AuditorDone(n) \/ AuditorCrash(n)
    \/ Repair
    \/ Spoil
    \/ Expire
    \/ PersonClears
    \/ PersonWrites
    \/ Reap
    \/ Retire
    \/ BackfillRow

\* A closed lease may never retire, a second node never take the pack,
\* retention never delete the rows, no record fail to match its row, and no
\* fault has to happen. The lease decides and closes, the edge's insert,
\* the stager, the auditor's nodes, the repair worker, the person, the
\* reaper and the backfill keep doing what they can: a pack not marked done
\* is taken, by one node or the other, and a node's batch in flight lands.
\* Five of these stand for things outside this model: the lease decides and
\* closes, a person rebuilding one a gap stops (B7); the stager stages the
\* winner's record, which the record topic's consumer receives in time,
\* unless its subscription drops it first (Drop, which nothing forces and
\* nothing rules out); the repair worker finds a record (B2); a decision
\* that is not a settle has a writer (B3); and a person resolves a winner
\* the repair worker leaves (B6).
Fairness ==
    /\ WF_vars(Decides)
    /\ WF_vars(Insert)
    /\ WF_vars(Close)
    /\ WF_vars(Stage)
    /\ WF_vars(\E n \in Nodes : Take(n))
    /\ \A n \in Nodes : WF_vars(AuditorWrite(n))
    /\ \A n \in Nodes : WF_vars(AuditorDone(n))
    /\ WF_vars(Repair)
    /\ WF_vars(PersonClears)
    /\ WF_vars(PersonWrites)
    /\ WF_vars(Reap)
    /\ WF_vars(BackfillRow)

Spec == Init /\ [][Next]_vars /\ Fairness

----------------------------------------------------------------------------

TypeOK ==
    /\ decided \in {"none", "settle", "other"}
    /\ carried \in BOOLEAN
    /\ wincopy \in Copies \cup {"none"}
    /\ closed \in BOOLEAN
    /\ retired \in BOOLEAN
    /\ named \in BOOLEAN
    /\ row \in {"none", "open", "settle", "other"}
    /\ rowcopy \in Copies \cup {"none"}
    /\ usage \in 0..2
    /\ gone \in BOOLEAN
    /\ staged \in BOOLEAN
    /\ dropped \in BOOLEAN
    /\ bad \in BOOLEAN
    /\ node \in [Nodes -> {"idle", "busy", "wrote"}]
    /\ done \in BOOLEAN
    /\ quar \in BOOLEAN
    /\ faults \in 0..MaxFaults

RecordsTheDecision == row \in {"settle", "other"} => row = decided

RecordsTheWinner == row = "settle" => rowcopy = wincopy

CountedOnce == usage = IF row = "settle" THEN 1 ELSE 0

DoneIsWritten == done => row = "settle" \/ quar

QuarantinedIsWon == quar => decided = "settle"

RetiredIsWritten == retired /\ named => row # "open"

RetiredIsDone == retired => closed /\ (decided = "settle" => done)

GoneWasWritten == quar /\ gone => row = "settle"

SkipsWrittenWinner == [][~quar /\ quar' => row # "settle" \/ gone]_vars

DoneStaysDone == [][done => done']_vars

Recorded == <>[](row # "open")

AuditorFinishes == decided = "settle" ~> [](done /\ ~quar)

=============================================================================
