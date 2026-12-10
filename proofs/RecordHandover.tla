-------------------------- MODULE RecordHandover ---------------------------
(***************************************************************************)
(* One leased request whose settle's records are the auditor's to write,    *)
(* from docs/design/fast-admission-terminals.md sections 4.1 to 4.4: the    *)
(* mark, the settle that asks the lease and writes no intent, the gateway's *)
(* copy and its retries, the edge, the refund's intent and its drain, the   *)
(* reaper, the zero reap and the settle around it, the batch the auditor    *)
(* writes and its quarantine, and the sweep that retires the lease.         *)
(*                                                                          *)
(* This is written before the code. Nothing implements it yet.              *)
(*                                                                          *)
(* The rule being checked: every charge the lease made is recorded, and     *)
(* counted on its key, exactly once, whoever crashes; what is recorded for  *)
(* a settle is the body that won; a settle answered finished is the lease's *)
(* winner, with the winner's facts; and the gateway keeps every terminal    *)
(* until it has a final answer.                                             *)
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
(*   log takes no more rows, and a terminal is told the decision. A closed  *)
(*   lease's record goes once it retires (in the code it may be deleted     *)
(*   seven days later, and reads as pending after; here it reads as pending *)
(*   at once, the harder case); with no winner, it is the only thing that   *)
(*   says the request was released.                                         *)
(*                                                                          *)
(*   The gateway. It sends a settle, with either of two bodies, or a        *)
(*   refund. It holds its copy of each terminal it sent until it has a      *)
(*   final answer, and retries what it holds: a settle is kept nowhere      *)
(*   else. A wire that refuses a settle for good (a ticket signed with a    *)
(*   key Python no longer trusts, or bound to other terms) ends the call    *)
(*   with an error; the gateway parks the settle, and its sweeper replays   *)
(*   the older-wire body, which carries no ticket, with no age limit        *)
(*   (section 4.2).                                                         *)
(*                                                                          *)
(*   Handlers: Python's routes. A handler reads the row, asks the lease,    *)
(*   and then follows the table in section 4.2. A settle that won is        *)
(*   answered finished, with the winner's facts: from its own body if that  *)
(*   is the winner's, else from the winner's record, staged or written;     *)
(*   with neither readable it answers retry. A refund told that the settle  *)
(*   won is told only the outcome. A decision of anything else is written   *)
(*   and said; anything else writes nothing and answers retry. A refund     *)
(*   told anything but a decision keeps today's intent. A terminal that     *)
(*   finds its row written is answered from the row; a settle that finds it *)
(*   records a zero reap first writes its own records at no cost (step 4's  *)
(*   zero-reap settle handlers).                                            *)
(*                                                                          *)
(*   The edge. It answers a settle the lease's owner says won, asking only  *)
(*   the owner, when its own body is the winner's, and writes nothing.      *)
(*   Anything else passes through to Python, unchanged. An edge that stops  *)
(*   answering fails: the gateway's call times out, and the gateway retries *)
(*   through Python.                                                        *)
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
(*   lease remembers, from the record the stager staged; with none staged,  *)
(*   it moves the winner to the quarantine table. Then it marks its pack    *)
(*   done. Two nodes can work one pack at once, so a node's transaction may *)
(*   land after the other has marked the pack done.                         *)
(*                                                                          *)
(*   The repair worker. It writes a quarantined winner once it finds the    *)
(*   winner's record, from the stager or the archive, with the auditor's    *)
(*   guards, and clears it from the table in the same transaction.          *)
(*                                                                          *)
(*   The sweep. It retires a closed lease only when its packs are done and  *)
(*   no open row names it, both checked again in the transaction that       *)
(*   retires it (section 4.1). Every leased row keeps its lease's id from   *)
(*   admission, written by the edge or Python, and the stored generated     *)
(*   column open_lease_id, IF(settled, NULL, lease_id), with its            *)
(*   null-filtered index, finds the open rows that name a lease. So an open *)
(*   row keeps its lease even when the owner crashed before it logged the   *)
(*   hold: no winner names the request, but its row names the lease. With   *)
(*   one request, no open row naming the lease is this row being written,   *)
(*   and Retire reads exactly that.                                         *)
(*                                                                          *)
(* A write is one transaction on the request's rows. It claims them only if *)
(* they are open, and counts the key's usage if it did.                     *)
(*                                                                          *)
(* WHAT IS ABSTRACTED                                                       *)
(*                                                                          *)
(*   - The wires. Both, and the mode that finishes before it answers,       *)
(*     follow one table. A retry prices as its first try did, from the      *)
(*     row's frozen facts (section 4.2). A wire that refuses the settle for *)
(*     good does so between calls, at a fault's cost, and the parked copy's *)
(*     replays are the gateway's retries.                                   *)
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
(*   - The backfill (step 4). It writes the lease's id on open rows         *)
(*     admitted before the column existed, and clears the retirement of a   *)
(*     lease retired but not yet deleted. Such a row carries no mark, since *)
(*     marks begin at step 8, and Python, not the auditor, owns its         *)
(*     winners: a settle of it writes today's intent, which is not this     *)
(*     model's. So the variant with Backfill set is narrowed to the case    *)
(*     the backfill is for: the owner crashed with a hold it never logged,  *)
(*     no terminal arrives, and only the stream's heartbeats, the lease's   *)
(*     closure, the sweep, the backfill and the reaper act. It starts its   *)
(*     row without the lease's id and its owner gone, and checks that a     *)
(*     lease the sweep retired before the backfill named its row is back    *)
(*     before the reaper needs it. A lease deleted first, seven days after  *)
(*     its retirement, is listed for a person by the backfill and is not    *)
(*     modeled. The reaper changes only after the backfill; here it may     *)
(*     look earlier, and a retired lease tells it pending.                  *)
(*                                                                          *)
(*   - Which requests are marked. This one is, and a mark never changes.    *)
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
(*     lease's snapshot from a newer one on the row, and the backfill's     *)
(*     one; with none, in the main, live and three configurations,          *)
(*     heartbeats are not tracked and a reap is at a snapshot or at zero as *)
(*     the lease chooses, as before. A snapshot's charge is not modeled.    *)
(*                                                                          *)
(*   - Time. The reaper may look at any moment, not only once the row has   *)
(*     expired, and a closed lease may retire at any moment once allowed.   *)
(*     The stager stages the winner's record at last; until it does, the    *)
(*     auditor may move the winner to the quarantine table, not only ten    *)
(*     minutes after its pack, at a fault's cost, since the stager or the   *)
(*     topic is behind. Retention may delete the no-cost generation at any  *)
(*     moment while the authorization stays.                                *)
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
(*   - The edge's checks. It takes only a settle it would answer (a live    *)
(*     ticket, an eligible route); passing one through is Python's send. An *)
(*     owner it cannot reach passes through; a past cutoff with the owner   *)
(*     up is a failed call here, at a fault's cost. The gateway's retries   *)
(*     go to Python: one through the edge reaches what the edge's own send  *)
(*     does.                                                                *)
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
(*   A6. The repair worker finds a quarantined winner's record at last: the *)
(*   stager's and the archive's subscriptions keep it 31 days, and two      *)
(*   pages watch them (section 4.3). Mutant the-record-is-never-found.      *)
(*                                                                          *)
(*   A7. The gateway retries what it holds until it has a final answer: the *)
(*   safer copy (step 5), parked when its wire refuses it, and replayed by  *)
(*   the sweeper. Mutants the-gateway-stops-retrying,                       *)
(*   the-gateway-never-parks and the-sweeper-drops-a-parked-copy.           *)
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
(*   ToldTheTruth. Every outcome the gateway is told is what the lease      *)
(*   decided: a settle is answered finished only if it won.                 *)
(*                                                                          *)
(*   WinnersFacts. A settle answered finished states the winner's facts,    *)
(*   never a losing body's.                                                 *)
(*                                                                          *)
(*   KeptIsKept. A gateway told that a terminal is kept can forget it: the  *)
(*   lease has decided, or it is a refund whose intent, pending or dead, is *)
(*   there to make it. Nothing but the gateway's copy keeps a settle.       *)
(*                                                                          *)
(*   HeldUntilAnswered. The gateway drops its copy of a terminal it sent    *)
(*   only once it has a final answer.                                       *)
(*                                                                          *)
(*   DoneIsWritten. The auditor's work is done only once the records are    *)
(*   there, or the winner is in the quarantine table.                       *)
(*                                                                          *)
(*   IntentDoneIsWritten. The refund's intent is done only once the rows    *)
(*   are written, or once a settle won, which the auditor writes.           *)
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
(*   CallsKeepTheirBodies. A call keeps the terminal and body the gateway   *)
(*   sent it, the edge's handed to Python included, and a drain-log row is  *)
(*   the body of the call the front door answered recorded.                 *)
(*                                                                          *)
(*   DoneStaysDone. The auditor never undoes the mark on its pack.          *)
(*                                                                          *)
(*   Recorded, IntentsEnd, AuditorFinishes and AnsweredAtLast. The          *)
(*   request's outcome is recorded at last; an intent that is pending or    *)
(*   dead ends done; the auditor marks a won settle's pack done at last,    *)
(*   which lets its lease retire, and a quarantined winner leaves the       *)
(*   table; and at last the gateway holds nothing, every terminal it sent   *)
(*   answered.                                                              *)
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
    MaxSends,   \* terminals the gateway sends, retries with other bytes included
    MaxFaults,  \* crashes, lost answers, calls that fail, drains that give up, refusals
    Backfill,   \* the row was admitted before it kept its lease's id
    Heartbeats  \* heartbeats Python commits to the row and forwards; 0: not tracked

Terminals == {"settle", "refund"}
Decisions == {"settle", "refund", "reap", "zero"}
Uncharged == {"refund", "zero"}
Ended == {"refund", "reap", "zero"}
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
    named,      \* the row keeps its lease's id, so open_lease_id names the lease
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
    aud,        \* the auditor's pack: "idle", "wrote" or "done"
    quar,       \* the winner is in the quarantine table
    staged,     \* the winner's record is staged
    zerohandlers, \* the router still has step 4's zero-reap settle handlers
    intent,     \* the refund's intent: "none", "pending", "dead" or "done"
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

owner == << seen, hbrow, hblease, decsnap >>
lease == << decided, carried, wincopy, up, closed, retired, rows, named, owner >>
records == << row, rowcopy, usage, recsnap >>
zr == << nocost, fgid, gen >>
audit == << aud, quar, staged >>
procs == << pc, job, copy, ans >>
gateway == << told, toldcopy, held, sent, sends, wire >>

vars == << lease, records, zr, audit, zerohandlers, intent, procs, gateway, faults >>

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

\* The winner's facts are readable to a process: its own body is the
\* winner's, or, for Python, the winner's record is staged or written. The
\* edge reads only the owner.
Readable(p) == copy[p] = wincopy \/ (p # "edge" /\ (staged \/ row = "settle"))

----------------------------------------------------------------------------
(* What starts a process. A written row answers by itself.                  *)

\* Python takes a terminal, a settle with one of its bodies. The gateway now
\* holds it. No terminal arrives in the backfill variant, and a settle its
\* wire refused waits to be parked.
Send(h, t, c) ==
    /\ pc[h] = "idle"
    /\ ~Backfill
    /\ sends < MaxSends
    /\ row = "open"
    /\ t = "settle" => wire # "refused"
    /\ Take(h, t, c)
    /\ sent' = sent \cup {<< t, c >>}
    /\ held' = [held EXCEPT ![t] = TRUE]
    /\ sends' = sends + 1
    /\ UNCHANGED << lease, records, zr, audit, zerohandlers, intent, ans, told, toldcopy, wire, faults >>

\* The edge takes a settle.
EdgeSend(c) ==
    /\ pc["edge"] = "idle"
    /\ ~Backfill
    /\ sends < MaxSends
    /\ row = "open"
    /\ wire # "refused"
    /\ Take("edge", "settle", c)
    /\ sent' = sent \cup {<< "settle", c >>}
    /\ held' = [held EXCEPT !["settle"] = TRUE]
    /\ sends' = sends + 1
    /\ UNCHANGED << lease, records, zr, audit, zerohandlers, intent, ans, told, toldcopy, wire, faults >>

\* The gateway retries a terminal it holds, with a body it sent for it, once
\* no process has it in flight: after a crash. A retry costs nothing against
\* the bound.
Retake(h, t, c) ==
    /\ pc[h] = "idle"
    /\ row = "open"
    /\ held[t]
    /\ << t, c >> \in sent
    /\ t = "settle" => wire # "refused"
    /\ \A g \in Handlers \cup {"edge"} : job[g] # t
    /\ Take(h, t, c)
    /\ UNCHANGED << lease, records, zr, audit, zerohandlers, intent, ans, gateway, faults >>

\* A terminal whose rows are written is answered from them, without the
\* lease: with what was recorded, and for a settle recorded, its facts. A
\* settle that finds a zero reap's mark writes its own records at no cost
\* first, while the router has the handlers that do it; without them it is
\* answered the refund and writes nothing, as today. It is a new send, or a
\* retry of a held copy, and adds nothing to what was sent.
Settled(h, t) ==
    /\ pc[h] = "idle"
    /\ ~Backfill
    /\ row # "open"
    /\ t = "settle" => wire # "refused"
    /\ \/ /\ sends < MaxSends
          /\ sends' = sends + 1
       \/ /\ held[t]
          /\ sends' = sends
    /\ told' = [told EXCEPT ![t] = row]
    /\ toldcopy' = IF row = "settle" THEN rowcopy ELSE toldcopy
    /\ held' = [held EXCEPT ![t] = FALSE]
    /\ IF t = "settle" /\ row = "zero" /\ zerohandlers THEN NoCost ELSE UNCHANGED zr
    /\ UNCHANGED << lease, records, audit, zerohandlers, intent, procs, sent, wire, faults >>

\* The drain asks for the refund's intent.
DrainTake ==
    /\ pc["drain"] = "idle"
    /\ intent = "pending"
    /\ row = "open"
    /\ Take("drain", "refund", "none")
    /\ UNCHANGED << lease, records, zr, audit, zerohandlers, intent, ans, gateway, faults >>

DrainDone ==
    /\ intent = "pending"
    /\ row # "open"
    /\ intent' = "done"
    /\ UNCHANGED << lease, records, zr, audit, zerohandlers, procs, gateway, faults >>

\* A pending or dead intent keeps the reaper off the row: the drain, or a
\* person, owns it.
ReaperTake ==
    /\ pc["reaper"] = "idle"
    /\ row = "open"
    /\ intent \notin Guarding
    /\ Take("reaper", "look", "none")
    /\ UNCHANGED << lease, records, zr, audit, zerohandlers, intent, ans, gateway, faults >>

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
    /\ UNCHANGED << up, closed, retired, rows, named, hbrow, hblease, decsnap, records, zr, audit, zerohandlers, intent, job, copy, gateway, faults >>

\* The owner says what the lease decided, to whoever asks, with the winner's
\* digest and a reap's owner sequence, which says whether it has a snapshot.
\* With the owner gone, only the reaper's look is told until the lease is
\* closed, and a terminal the drain log already has, from the winner the
\* auditor stores; the edge asks only the owner. A retired lease says
\* nothing.
Decided(p) ==
    /\ pc[p] = "ask"
    /\ decided # "none"
    /\ ~retired
    /\ IF p = "edge" THEN up ELSE job[p] = "look" \/ up \/ closed \/ Logged(p)
    /\ Answered(p, decided)
    /\ UNCHANGED << lease, records, zr, audit, zerohandlers, intent, job, copy, gateway, faults >>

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
    /\ UNCHANGED << decided, carried, wincopy, up, closed, retired, named, owner, records, zr, audit, zerohandlers, intent, job, copy, gateway >>

\* The reaper learns that the lease has not decided.
Look ==
    /\ pc["reaper"] = "ask"
    /\ decided = "none"
    /\ Answered("reaper", "none")
    /\ UNCHANGED << lease, records, zr, audit, zerohandlers, intent, job, copy, gateway, faults >>

\* A retired lease's record is gone: whoever asks is told pending.
Gone(p) ==
    /\ pc[p] = "ask"
    /\ retired
    /\ Answered(p, "none")
    /\ UNCHANGED << lease, records, zr, audit, zerohandlers, intent, job, copy, gateway, faults >>

\* No answer: the call never arrived.
Fail(p) ==
    /\ pc[p] = "ask"
    /\ faults < MaxFaults
    /\ Answered(p, "none")
    /\ faults' = faults + 1
    /\ UNCHANGED << lease, records, zr, audit, zerohandlers, intent, job, copy, gateway >>

\* No answer: it arrived, and the answer was lost.
Lose(p) ==
    /\ pc[p] = "asked"
    /\ faults < MaxFaults
    /\ ans' = [ans EXCEPT ![p] = "none"]
    /\ faults' = faults + 1
    /\ UNCHANGED << lease, records, zr, audit, zerohandlers, intent, pc, job, copy, gateway >>

\* A process fails. The gateway still holds what it sent. An edge that stops
\* answering fails here: the gateway's call times out.
Crash(p) ==
    /\ pc[p] # "idle"
    /\ faults < MaxFaults
    /\ Idle(p)
    /\ faults' = faults + 1
    /\ UNCHANGED << lease, records, zr, audit, zerohandlers, intent, gateway >>

----------------------------------------------------------------------------
(* Acting on the answer: section 4.2's table. A final answer ends the       *)
(* gateway's hold on its terminal.                                          *)

\* The settle won: the auditor will write it. A settle's answer states the
\* facts the handler can read: the winner's when they are readable
\* (Readable), else only its own body's. So it is given only once they are
\* readable; until then the settle answers retry. A refund is told only the
\* settle's outcome, and its intent is done.
Won(p) ==
    /\ pc[p] = "asked"
    /\ ans[p] = "settle"
    /\ job[p] = "settle" => Readable(p)
    /\ toldcopy' = IF job[p] # "settle" THEN toldcopy ELSE IF Readable(p) THEN wincopy ELSE copy[p]
    /\ told' = [told EXCEPT ![job[p]] = "settle"]
    /\ held' = [held EXCEPT ![job[p]] = FALSE]
    /\ intent' = IF job[p] = "refund" /\ intent \in Guarding THEN "done" ELSE intent
    /\ Idle(p)
    /\ UNCHANGED << lease, records, zr, audit, zerohandlers, sent, sends, wire, faults >>

\* The lease decided otherwise: Python writes that, and says so. A settle
\* told a zero reap records the refund with the mark and its own records at
\* no cost, in one transaction.
Otherwise(h) ==
    /\ pc[h] = "asked"
    /\ ans[h] \in Ended
    /\ Write(ans[h], "none")
    /\ IF job[h] = "settle" /\ ans[h] = "zero" THEN NoCost ELSE UNCHANGED zr
    /\ told' = [told EXCEPT ![job[h]] = ans[h]]
    /\ held' = [held EXCEPT ![job[h]] = FALSE]
    /\ Idle(h)
    /\ UNCHANGED << lease, audit, zerohandlers, intent, toldcopy, sent, sends, wire, faults >>

\* Anything else, for a settle, or a win whose facts are not readable yet:
\* nothing is written, and the gateway keeps its copy and retries. Its retry
\* reaches Python again, the same body on the same wire, while the row is
\* open; once the row is written, it is answered from the row (Settled).
Retry(h) ==
    /\ pc[h] = "asked"
    /\ job[h] = "settle"
    /\ ans[h] \notin Decisions \/ (ans[h] = "settle" /\ ~Readable(h))
    /\ IF row = "open"
       THEN /\ pc' = [pc EXCEPT ![h] = "ask"]
            /\ ans' = [ans EXCEPT ![h] = "none"]
            /\ UNCHANGED << job, copy >>
       ELSE Idle(h)
    /\ UNCHANGED << lease, records, zr, audit, zerohandlers, intent, gateway, faults >>

\* Anything else, for a refund: today's intent, for the drain. An intent
\* already there is left as it is.
Keep(h) ==
    /\ pc[h] = "asked"
    /\ job[h] = "refund"
    /\ ans[h] \notin Decisions
    /\ intent' = IF intent = "none" THEN "pending" ELSE intent
    /\ told' = [told EXCEPT !["refund"] = "kept"]
    /\ held' = [held EXCEPT !["refund"] = FALSE]
    /\ Idle(h)
    /\ UNCHANGED << lease, records, zr, audit, zerohandlers, toldcopy, sent, sends, wire, faults >>

\* The edge passes through what it does not answer: an owner it cannot
\* reach, no answer, a lease that decided otherwise, or a winner whose body
\* is not the edge's. Python takes the same request, with the same body.
PassThrough(h) ==
    /\ pc[h] = "idle"
    /\ \/ pc["edge"] = "ask" /\ ~up
       \/ pc["edge"] = "asked" /\ (ans["edge"] # "settle" \/ ~Readable("edge"))
    /\ pc' = [pc EXCEPT ![h] = "ask", !["edge"] = "idle"]
    /\ job' = [job EXCEPT ![h] = "settle", !["edge"] = "look"]
    /\ copy' = [copy EXCEPT ![h] = copy["edge"], !["edge"] = "none"]
    /\ ans' = [ans EXCEPT !["edge"] = "none"]
    /\ UNCHANGED << lease, records, zr, audit, zerohandlers, intent, gateway, faults >>

\* The refund lost to a settle: the auditor writes the winner.
DrainWon ==
    /\ pc["drain"] = "asked"
    /\ ans["drain"] = "settle"
    /\ intent' = "done"
    /\ Idle("drain")
    /\ UNCHANGED << lease, records, zr, audit, zerohandlers, gateway, faults >>

DrainOtherwise ==
    /\ pc["drain"] = "asked"
    /\ ans["drain"] \in Ended
    /\ Write(ans["drain"], "none")
    /\ intent' = "done"
    /\ Idle("drain")
    /\ UNCHANGED << lease, zr, audit, zerohandlers, gateway, faults >>

\* Not decided: the intent stays.
DrainLeave ==
    /\ pc["drain"] = "asked"
    /\ ans["drain"] \notin Decisions
    /\ Idle("drain")
    /\ UNCHANGED << lease, records, zr, audit, zerohandlers, intent, gateway, faults >>

\* The drain's call fails once too often, and it gives up: the intent is
\* dead, and still keeps the reaper off.
GiveUp ==
    /\ pc["drain"] = "ask"
    /\ intent = "pending"
    /\ faults < MaxFaults
    /\ intent' = "dead"
    /\ faults' = faults + 1
    /\ Idle("drain")
    /\ UNCHANGED << lease, records, zr, audit, zerohandlers, gateway >>

\* A person puts a dead intent back for the drain (A5).
Requeue ==
    /\ intent = "dead"
    /\ intent' = "pending"
    /\ UNCHANGED << lease, records, zr, audit, zerohandlers, procs, gateway, faults >>

\* The reaper writes what the answer says, a zero reap with its mark, never
\* what the row's heartbeat fields show.
ReaperOtherwise ==
    /\ pc["reaper"] = "asked"
    /\ ans["reaper"] \in Ended
    /\ Write(ans["reaper"], "none")
    /\ Idle("reaper")
    /\ UNCHANGED << lease, zr, audit, zerohandlers, intent, gateway, faults >>

\* Not decided, or a settle the auditor will write: the reaper looks later.
ReaperLeave ==
    /\ pc["reaper"] = "asked"
    /\ ans["reaper"] \notin Ended
    /\ Idle("reaper")
    /\ UNCHANGED << lease, records, zr, audit, zerohandlers, intent, gateway, faults >>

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
    /\ UNCHANGED << carried, wincopy, up, closed, retired, rows, named, hbrow, hblease, records, zr, audit, zerohandlers, intent, procs, gateway, faults >>

\* The owner reads the drain log, at a renewal, and keeps what it found. It
\* ends a request only over a read that found no row (OwnerEnds); a row it
\* found it adopts (TakeRow). Keeping a read that found one lets
\* AdoptsBeforeEnding tell an ending over a row the read found from one over
\* a row logged after the read.
OwnerRead ==
    /\ up
    /\ decided = "none"
    /\ seen' = IF rows = << >> THEN "empty" ELSE "found"
    /\ UNCHANGED << decided, carried, wincopy, up, closed, retired, rows, named, hbrow, hblease, decsnap, records, zr, audit, zerohandlers, intent, procs, gateway, faults >>

\* The owner fails, abruptly: a hold it never logged has no winner.
OwnerGone ==
    /\ up
    /\ up' = FALSE
    /\ seen' = "none"
    /\ UNCHANGED << decided, carried, wincopy, closed, retired, rows, named, hbrow, hblease, decsnap, records, zr, audit, zerohandlers, intent, procs, gateway, faults >>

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
    /\ UNCHANGED << up, closed, retired, rows, named, hbrow, hblease, decsnap, records, zr, audit, zerohandlers, intent, procs, gateway, faults >>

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
    /\ UNCHANGED << carried, wincopy, up, retired, rows, named, seen, hbrow, hblease, records, zr, audit, zerohandlers, intent, procs, gateway, faults >>

\* A lease that has decided closes once its owner is gone.
LeaseClose ==
    /\ ~up
    /\ decided # "none"
    /\ ~closed
    /\ closed' = TRUE
    /\ UNCHANGED << decided, carried, wincopy, up, retired, rows, named, owner, records, zr, audit, zerohandlers, intent, procs, gateway, faults >>

\* The auditor's sweep (section 4.1) retires a closed lease only when its
\* packs are done and no open row names it, both checked again in the
\* transaction that retires it. A leased row names its lease from
\* admission, in open_lease_id while it is open, so the row of a hold the
\* owner never logged keeps its lease too. Here that check is the row's
\* being written, or a row that keeps no lease id yet: the sweep cannot see
\* a row admitted before the column until the backfill names its lease.
Retire ==
    /\ closed
    /\ decided = "settle" => aud = "done"
    /\ named => row # "open"
    /\ retired' = TRUE
    /\ UNCHANGED << decided, carried, wincopy, up, closed, rows, named, owner, records, zr, audit, zerohandlers, intent, procs, gateway, faults >>

\* Step 4's final backfill pass writes the lease's id on an open row admitted
\* before the column, and in the same transaction clears the retirement of
\* a lease retired but not yet deleted.
BackfillRow ==
    /\ ~named
    /\ row = "open"
    /\ named' = TRUE
    /\ retired' = FALSE
    /\ UNCHANGED << decided, carried, wincopy, up, closed, rows, owner, records, zr, audit, zerohandlers, intent, procs, gateway, faults >>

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
    /\ UNCHANGED << lease, records, zr, audit, intent, procs, gateway, faults >>

\* Python commits a heartbeat to the row, then forwards it to the owner, who
\* logs it, or never hears it. Each heartbeat is the next snapshot.
Beat ==
    /\ row = "open"
    /\ decided = "none"
    /\ hbrow = hblease
    /\ hbrow < Heartbeats
    /\ hbrow' = hbrow + 1
    /\ UNCHANGED << decided, carried, wincopy, up, closed, retired, rows, named, seen, hblease, decsnap, records, zr, audit, zerohandlers, intent, procs, gateway, faults >>

Forward ==
    /\ up
    /\ decided = "none"
    /\ hblease < hbrow
    /\ hblease' = hbrow
    /\ UNCHANGED << decided, carried, wincopy, up, closed, retired, rows, named, seen, hbrow, decsnap, records, zr, audit, zerohandlers, intent, procs, gateway, faults >>

\* The settle's wire refuses it for good (a ticket signed with a key Python
\* no longer trusts, or bound to other terms), which costs a fault: its
\* retries end in an error, and only its older-wire copy can reach the
\* lease. It is refused between calls, with none in flight.
Refuse ==
    /\ wire = "live"
    /\ held["settle"]
    /\ \A g \in Handlers \cup {"edge"} : job[g] # "settle"
    /\ faults < MaxFaults
    /\ wire' = "refused"
    /\ faults' = faults + 1
    /\ UNCHANGED << lease, records, zr, audit, zerohandlers, intent, procs, told, toldcopy, held, sent, sends >>

\* The gateway parks the refused settle in its bucket, still holding it, and
\* the sweeper replays its older-wire body with no age limit (section 4.2):
\* the gateway's retries from here on.
Park ==
    /\ wire = "refused"
    /\ wire' = "parked"
    /\ UNCHANGED << lease, records, zr, audit, zerohandlers, intent, procs, told, toldcopy, held, sent, sends, faults >>

\* The stager stages the winner's record, from the record topic.
Stage ==
    /\ decided = "settle"
    /\ ~staged
    /\ staged' = TRUE
    /\ UNCHANGED << lease, records, zr, aud, quar, zerohandlers, intent, procs, gateway, faults >>

\* Retention deletes the no-cost generation, while an unfinished sibling
\* intent keeps the authorization, its finalized_generation_id still set.
GenGone ==
    /\ gen = "kept"
    /\ gen' = "gone"
    /\ UNCHANGED << lease, records, nocost, fgid, audit, zerohandlers, intent, procs, gateway, faults >>

----------------------------------------------------------------------------
(* The auditor. A redelivered record, or another node's crash, writes       *)
(* again. It writes the body the lease remembers.                           *)

\* One transaction of a batch for the winner, on either of two nodes working
\* the pack. With its record staged it claims the rows only if they are open
\* and counts the key's usage if it did, writing the staged record's facts
\* (with none staged it would have no facts to write: "none"); with none staged, which costs a
\* fault, it moves the winner to the quarantine table, unless the row already
\* records it. A node's transaction may land after the other node marked the
\* pack done.
AuditorWrite ==
    /\ decided = "settle"
    /\ carried
    /\ \/ /\ staged
          /\ row' = IF row = "open" THEN "settle" ELSE row
          /\ rowcopy' = IF row = "open" THEN (IF staged THEN wincopy ELSE "none") ELSE rowcopy
          /\ usage' = IF row = "open" THEN usage + 1 ELSE usage
          /\ recsnap' = recsnap
          /\ quar' = quar
          /\ faults' = faults
       \/ /\ ~staged
          /\ faults < MaxFaults
          /\ quar' = IF row = "settle" THEN quar ELSE TRUE
          /\ faults' = faults + 1
          /\ UNCHANGED records
    /\ aud' = IF aud = "done" THEN "done" ELSE "wrote"
    /\ UNCHANGED << lease, zr, staged, zerohandlers, intent, procs, gateway >>

AuditorDone ==
    /\ aud = "wrote"
    /\ aud' = "done"
    /\ UNCHANGED << lease, records, zr, quar, staged, zerohandlers, intent, procs, gateway, faults >>

AuditorCrash ==
    /\ aud = "wrote"
    /\ faults < MaxFaults
    /\ aud' = "idle"
    /\ faults' = faults + 1
    /\ UNCHANGED << lease, records, zr, quar, staged, zerohandlers, intent, procs, gateway >>

\* The repair worker writes a quarantined winner from its record, with the
\* auditor's guards, and clears it from the table in the same transaction.
Repair ==
    /\ quar
    /\ row' = IF row = "open" THEN "settle" ELSE row
    /\ rowcopy' = IF row = "open" THEN wincopy ELSE rowcopy
    /\ usage' = IF row = "open" THEN usage + 1 ELSE usage
    /\ recsnap' = recsnap
    /\ quar' = FALSE
    /\ UNCHANGED << lease, zr, aud, staged, zerohandlers, intent, procs, gateway, faults >>

----------------------------------------------------------------------------

Init ==
    /\ decided = "none"
    /\ carried = FALSE
    /\ wincopy = "none"
    /\ up = ~Backfill
    /\ closed = FALSE
    /\ retired = FALSE
    /\ rows = << >>
    /\ named = ~Backfill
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
    /\ aud = "idle"
    /\ quar = FALSE
    /\ staged = FALSE
    /\ zerohandlers = TRUE
    /\ intent = "none"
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

Asks(p) == Decide(p) \/ Decided(p) \/ Record(p) \/ Gone(p)
Acts(h) == Won(h) \/ Otherwise(h) \/ Retry(h) \/ Keep(h)
DrainActs == DrainWon \/ DrainOtherwise \/ DrainLeave
ReaperActs == ReaperOtherwise \/ ReaperLeave
LeaseEnds == TakeRow \/ OwnerRead \/ \E d \in Ended : OwnerEnds(d) \/ Close(d)

\* The gateway retries a terminal it holds: Python takes it, or answers it
\* from the written row.
Retries(t) ==
    \E h \in Handlers :
        \/ \E c \in Carries(t) : Retake(h, t, c)
        \/ held[t] /\ Settled(h, t)

Next ==
    \/ \E h \in Handlers :
        \/ Acts(h)
        \/ PassThrough(h)
        \/ \E t \in Terminals : Settled(h, t) \/ \E c \in Carries(t) : Send(h, t, c) \/ Retake(h, t, c)
    \/ \E c \in Copies : EdgeSend(c)
    \/ Won("edge")
    \/ \E p \in Procs : Asks(p) \/ Fail(p) \/ Lose(p) \/ Crash(p)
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
    \/ BackfillRow
    \/ DropHandlers
    \/ Beat
    \/ Forward
    \/ Refuse
    \/ Park
    \/ Stage
    \/ GenGone
    \/ AuditorWrite
    \/ AuditorDone
    \/ AuditorCrash
    \/ Repair

\* The gateway may stop sending new terminals, a closed lease never retire,
\* the router keep the zero-reap handlers, a second auditor node never land
\* after the pack is done, Python commit no heartbeat and the owner log
\* none, retention keep the generation, and no fault has to happen. The
\* lease, Python's handlers, the edge, the drain, the person, the reaper,
\* the backfill, the stager, the auditor, the repair worker and the
\* gateway's retries and parking of what it holds keep doing what they can;
\* an edge that stops answering is a crash. Six of these stand for things
\* outside this model: the lease ends and closes, so no unrecovered gap in
\* its log stops it (AuditorCommit); the stager stages the winner's record,
\* which the record topic's consumer receives in time; the auditor writes a
\* won settle; a person resolves a dead intent (A5); the repair worker finds
\* a record (A6); and the gateway retries, parking a refused settle for its
\* sweeper (A7).
Fairness ==
    /\ \A p \in Procs : WF_vars(Asks(p))
    /\ \A h \in Handlers : WF_vars(Acts(h))
    /\ \A t \in Terminals : WF_vars(Retries(t))
    /\ WF_vars(DrainTake)
    /\ WF_vars(DrainDone)
    /\ WF_vars(Requeue)
    /\ WF_vars(DrainActs)
    /\ WF_vars(ReaperTake)
    /\ WF_vars(Look)
    /\ WF_vars(ReaperActs)
    /\ WF_vars(LeaseEnds)
    /\ WF_vars(LeaseClose)
    /\ WF_vars(BackfillRow)
    /\ WF_vars(Park)
    /\ WF_vars(Stage)
    /\ WF_vars(Won("edge"))
    /\ WF_vars(\E h \in Handlers : PassThrough(h))
    /\ WF_vars(aud # "done" /\ AuditorWrite)
    /\ WF_vars(AuditorDone)
    /\ WF_vars(Repair)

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
    /\ named \in BOOLEAN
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
    /\ aud \in {"idle", "wrote", "done"}
    /\ quar \in BOOLEAN
    /\ staged \in BOOLEAN
    /\ zerohandlers \in BOOLEAN
    /\ intent \in {"none", "pending", "dead", "done"}
    /\ pc \in [Procs -> {"idle", "ask", "asked"}]
    /\ job \in [Procs -> Terminals \cup {"look"}]
    /\ copy \in [Procs -> Copies \cup {"none"}]
    /\ ans \in [Procs -> Decisions \cup {"none", "recorded"}]
    /\ told \in [Terminals -> Decisions \cup {"none", "kept"}]
    /\ toldcopy \in Copies \cup {"none"}
    /\ held \in [Terminals -> BOOLEAN]
    /\ sent \in SUBSET Rows
    /\ sends \in 0..MaxSends
    /\ wire \in {"live", "refused", "parked"}
    /\ faults \in 0..MaxFaults

RecordsTheDecision == row # "open" => row = decided

RecordsTheWinner == row = "settle" => rowcopy = wincopy

CountedOnce == usage = IF row \in {"settle", "reap"} THEN 1 ELSE 0

NoCostOnce == nocost <= 1 /\ (nocost = 1 => decided = "zero")

RecordsTheSnapshot == row = "reap" => recsnap = decsnap

ZeroReapKeepsTheSettle == told["settle"] = "zero" => nocost = 1

ToldTheTruth == \A t \in Terminals : told[t] \in Decisions => told[t] = decided

WinnersFacts == told["settle"] = "settle" => toldcopy = wincopy

KeptIsKept ==
    \A t \in Terminals :
        told[t] = "kept" => decided # "none" \/ (t = "refund" /\ intent \in Guarding)

HeldUntilAnswered ==
    \A t \in Terminals :
        (\E c \in Carries(t) : << t, c >> \in sent) /\ ~held[t] => told[t] # "none"

DoneIsWritten == aud = "done" => row = "settle" \/ quar

IntentDoneIsWritten == intent = "done" => row # "open" \/ decided = "settle"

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
        /\ \A h \in Handlers :
               pc[h] = "idle" /\ pc'[h] = "ask" /\ pc["edge"] # "idle" /\ pc'["edge"] = "idle" =>
                   job'[h] = job["edge"] /\ copy'[h] = copy["edge"]
        /\ Len(rows') > Len(rows) =>
               \E p \in Procs :
                   pc[p] = "ask" /\ ans'[p] = "recorded" /\ rows'[Len(rows')] = << job[p], copy[p] >> ]_vars

DoneStaysDone == [][aud = "done" => aud' = "done"]_vars

Recorded == <>(row # "open")

IntentsEnd == intent \in Guarding ~> intent = "done"

AuditorFinishes == decided = "settle" ~> aud = "done" /\ ~quar

AnsweredAtLast == <>[](\A t \in Terminals : ~held[t])

=============================================================================
